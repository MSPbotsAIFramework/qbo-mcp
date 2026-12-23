"""Hooks for the generated QuickBooks tools (see generated.py and generated_ops.py).

- guard: the query tools. A query is built here from whitelisted fields only (no free-form query text, so a filter or sort can never
  reach a withheld field), run, and answered page by page. Pass it to generated.register(guard=...).
- shape: every other answer. Keeps SyncToken (which the generic trimmer would take for a secret) and trims the rest like the template.
  Pass it to generated.register(shape=...).
- reject: local refusal of changes that are malformed or that QuickBooks would read differently from what was meant (a full update that
  blanks fields, a delete that carries a whole record, a query or an unknown entity inside a batch).
"""
import json
import re
from typing import Any

from . import generated_ops as _ops

# A change tool must be sent once: the client is asked not to retry and to treat an unreadable answer as "result unknown".
WRITE_KWARGS = {"strict_write": True}
READ_POST_KWARGS = {"read_only": True}
EMPTY_WRITE_UNKNOWN = True
# The answer of this tool is a pre-signed link: it is returned whole, and says so.
SECRET_TOOLS = {"qbo_attachable_download_link": "[the link is a temporary pre-signed URL: anyone who has it can fetch the file until it expires]"}
# Keys the generic trimmer must not take for a secret (SyncToken is needed for every update). Honoured by shape() below.
KEEP_KEYS = ("SyncToken",)

_MARK = "Sync_Ver_9f3a"
PAGE_MAX = 50
_BUDGET = 20000  # characters of one answer page (the template cuts at 24000)

_BY_NAME = {op["name"]: op for op in _ops.OPS}


def _human(entity: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", " ", entity).lower()


def _effects() -> dict[str, str]:
    out: dict[str, str] = {}
    for op in _ops.OPS:
        kind, ent = op.get("kind"), op.get("entity") or ""
        w = _human(ent)
        if op["name"] == "qbo_batch":
            out[op["name"]] = ("Creates, changes or deletes many records in one request; the items are independent and may partly fail. "
                               "Deleted transactions cannot be restored.")
        elif kind == "delete":
            out[op["name"]] = f"Deletes the {w} for good: QuickBooks has no way to restore a deleted record through the API."
        elif kind == "void":
            out[op["name"]] = f"Voids the {w}: the record stays but its amounts are set to zero. This cannot be undone."
        elif kind == "update" and op["cls"] == "write":
            out[op["name"]] = f"Changes the fields sent on the {w}; the old values are overwritten (QuickBooks keeps them only in its audit log)."
        elif kind == "create" and op["cls"] == "write":
            out[op["name"]] = f"Adds a new {w}; it can be removed or deactivated afterwards (deleting is only possible for transactions)."
        elif kind == "send":
            out[op["name"]] = "Sends an email to the customer; an email that went out cannot be recalled."
    return out


EFFECTS = _effects()
OVERWRITES = frozenset(op["name"] for op in _ops.OPS if op.get("kind") == "update")
ADDITIVE = frozenset(op["name"] for op in _ops.OPS if op.get("kind") in ("create", "send"))

# ---------------------------------------------------------------- shared helpers


def _gen():
    from . import generated  # imported late: generated.py imports this module

    return generated


def _protect(o: Any) -> Any:
    if isinstance(o, dict):
        return {(_MARK if k == "SyncToken" else k): _protect(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_protect(v) for v in o]
    return o


def _restore(text: str) -> str:
    return text.replace(_MARK, "SyncToken")


_CUT = {"qbo_cdc": "use a later changedSince or fewer entities",
        "report": "narrow the date range, use fewer filters or a coarser summarize_column_by"}


def shape(op: dict, kw: dict, data: Any) -> str | None:
    """Answer text for a successful call: the template's trimming, with SyncToken kept."""
    if op["name"] in SECRET_TOOLS or not isinstance(data, (dict, list)):
        return None
    params = frozenset(p["py"] for p in op["params"])
    text = _restore(_gen().render(_protect(data), params))
    note = _CUT.get(op["name"] if op["name"] == "qbo_cdc" else op.get("kind"))
    return text.replace(_gen()._more_hint(params), note) if note else text


def _err(code: str, msg: str, retryable: bool = False) -> str:
    return _gen().error_envelope(code, msg, retryable)


# ---------------------------------------------------------------- query tools

_SYM = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_.]*)\s*(<=|>=|=|<|>)\s*(.+?)\s*$")
_WORD = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_.]*)\s+(like|in)\s+(.+?)\s*$", re.IGNORECASE)
_NUM = re.compile(r"^-?\d+(\.\d+)?$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(T[0-9:.+\-Z]+)?$")
_REF = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_MAX_FILTERS = 10


def _lit(v: str) -> str:
    return "'" + v.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1]
    return v


def _value(field: str, kind: str, raw: str) -> str:
    v = _unquote(raw)
    if not v or len(v) > 200 or any(ord(c) < 32 for c in v):
        raise ValueError(f"Bad value for {field}.")
    if kind == "bool":
        if v.lower() not in ("true", "false"):
            raise ValueError(f"{field} takes true or false.")
        return v.lower()
    if kind == "num" and not _NUM.match(v):
        raise ValueError(f"{field} takes a number.")
    if kind == "date" and not _DATE.match(v):
        raise ValueError(f"{field} takes a date (YYYY-MM-DD).")
    if kind == "ref" and not _REF.match(v):
        raise ValueError(f"{field} takes a record id.")
    return _lit(v)


def build_query(op: dict, args: dict) -> tuple[str, int, int]:
    """(statement, first, size) for a query tool from its arguments; ValueError for anything outside the whitelist."""
    spec = _ops.QUERY_SPECS[op["name"]]
    fields: dict[str, str] = spec["fields"]
    by_lower = {k.lower(): k for k in fields}
    conds = []
    filters = args.get("filters") or []
    if len(filters) > _MAX_FILTERS:
        raise ValueError(f"At most {_MAX_FILTERS} filters.")
    for f in filters:
        text = str(f)
        m = _SYM.match(text) or _WORD.match(text)
        if not m:
            raise ValueError(f"Filter {text!r} must look like 'Field op value' (op: = < > <= >= LIKE IN).")
        name, sym, raw = m.group(1), m.group(2).upper(), m.group(3)
        field = by_lower.get(name.lower())
        if field is None:
            raise ValueError(f"Filter field {name!r} is not available on this tool. Allowed: {', '.join(fields) or 'none'}.")
        kind = fields[field]
        if sym == "LIKE":
            if kind != "str":
                raise ValueError(f"LIKE works on text fields only ({field} is not one).")
            conds.append(f"{field} LIKE {_lit(_unquote(raw))}")
        elif sym == "IN":
            items = [x for x in (s.strip() for s in raw.strip().strip("()").split(",")) if x]
            if not items or len(items) > 50:
                raise ValueError("IN takes 1 to 50 comma separated values.")
            conds.append(f"{field} IN ({', '.join(_value(field, kind, x) for x in items)})")
        else:
            if sym != "=" and kind in ("bool", "ref"):
                raise ValueError(f"{field} supports = only.")
            conds.append(f"{field} {sym} {_value(field, kind, raw)}")
    order = args.get("order_by")
    desc = " DESC" if args.get("descending") else ""
    if order:
        field = by_lower.get(str(order).lower())
        if field is None or order not in (next((p.get("enum") for p in op["params"] if p["py"] == "order_by"), None) or ()):
            raise ValueError(f"order_by {order!r} is not available on this tool.")
        order_sql = f"ORDERBY {field}{desc}" + ("" if field == "Id" else f", Id{desc}")
    else:
        order_sql = f"ORDERBY Id{desc}" if spec["fields"] else ""
    try:
        first = 1 if args.get("startPosition") is None else int(args["startPosition"])
        size = PAGE_MAX if args.get("maxResults") is None else int(args["maxResults"])
    except (TypeError, ValueError) as exc:
        raise ValueError("startPosition and maxResults must be whole numbers.") from exc
    if first < 1 or not 1 <= size <= PAGE_MAX:
        raise ValueError(f"startPosition must be 1 or more and maxResults between 1 and {PAGE_MAX}.")
    sql = f"SELECT * FROM {spec['entity']}"
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    if order_sql:
        sql += " " + order_sql
    return f"{sql} STARTPOSITION {first} MAXRESULTS {size}", first, size


def _page(entity: str, items: list, first: int, size: int, params: frozenset) -> str:
    gen = _gen()
    hint = gen._more_hint(params)
    kept, used = [], 0
    for item in items:
        text = _restore(json.dumps(gen.slim(_protect(item), hint=hint), ensure_ascii=False, separators=(",", ":")))
        if kept and used + len(text) > _BUDGET:
            break
        kept.append(json.loads(text))
        used += len(text) + 1
    more = len(items) >= size or len(kept) < len(items)
    out: dict[str, Any] = {"items": kept, "count": len(kept), "startPosition": first, "maxResults": size, "has_more": more}
    if more:
        out["next_startPosition"] = first + len(kept)
        out["note"] = f"More records may follow: call again with startPosition={first + len(kept)}."
    out = {"entity": entity, **out}
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def _octet_stream(client: Any) -> None:
    """Send emails go out as an empty POST with Content-Type application/octet-stream, as QuickBooks expects."""
    if getattr(client, "_send_wrapped", False):
        return
    inner = client.request

    async def request(method, path, *a, **kw):
        if str(path).rstrip("/").endswith("/send") and kw.get("json_body") is None:
            kw.setdefault("content", b"")
            kw.setdefault("content_type", "application/octet-stream")
        return await inner(method, path, *a, **kw)

    client.request = request
    client._send_wrapped = True


async def guard(op: dict, args: dict, client: Any) -> str | None:
    """Runs the query tools itself (see module doc); returns None for every other tool."""
    if op.get("kind") == "send":
        _octet_stream(client)
        return None
    if op.get("kind") != "query":
        return None
    if getattr(client, "header_error", None):
        return _err("invalid_argument", str(client.header_error))
    try:
        sql, first, size = build_query(op, args)
    except ValueError as exc:
        return _err("invalid_argument", str(exc))
    try:
        payload = await client.query(sql) or {}
    except Exception as exc:  # noqa: BLE001 - the client's errors carry the vendor reason and status
        envelope = getattr(exc, "to_envelope", None)
        if callable(envelope):
            return envelope()
        return _err("upstream_error", "Network error calling the vendor API.", True)
    entity = _ops.QUERY_SPECS[op["name"]]["entity"]
    response = payload.get("QueryResponse") if isinstance(payload, dict) else None
    response = response if isinstance(response, dict) else {}
    items = response.get(entity)
    if not isinstance(items, list):
        items = next((v for v in response.values() if isinstance(v, list)), [])
    return _page(entity, [i for i in items if isinstance(i, dict)], first, size, frozenset(p["py"] for p in op["params"]))


# ---------------------------------------------------------------- local refusals for changes

_ID = re.compile(r"^[A-Za-z0-9-]{1,32}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_BATCH_MAX = 30


def _record_ref(rec: Any, what: str) -> str | None:
    if not isinstance(rec, dict):
        return f"{what} must be a JSON object."
    if not _ID.match(str(rec.get("Id", ""))):
        return f"{what} needs the record's Id."
    if rec.get("SyncToken") in (None, "") or isinstance(rec.get("SyncToken"), (dict, list, bool)):
        return f"{what} needs the record's current SyncToken (read the record first)."
    return None


def _check(kind: str, rec: Any, what: str) -> str | None:
    if kind == "create":
        if not isinstance(rec, dict) or not rec:
            return f"{what} must be a non-empty JSON object."
        if "Id" in rec or "SyncToken" in rec or "sparse" in rec:
            return f"{what} is a new record: remove Id, SyncToken and sparse (use the update tool to change a record)."
        return None
    bad = _record_ref(rec, what)
    if bad:
        return bad
    if kind == "delete":
        if set(rec) != {"Id", "SyncToken"}:
            return f"{what} must contain exactly Id and SyncToken."
    elif kind == "void":
        if not set(rec) <= {"Id", "SyncToken", "sparse"}:
            return f"{what} must contain only Id, SyncToken and sparse."
    elif kind == "update":
        if rec.get("sparse") is not True:
            return f"{what} must have \"sparse\": true, otherwise QuickBooks would blank every field that is not sent."
        if not set(rec) - {"Id", "SyncToken", "sparse"}:
            return f"{what} has no field to change."
    return None


_BATCH_ENTITIES = {k: {op["entity"] for op in _ops.OPS if op.get("kind") == k and op.get("entity") and op["entity"] != "TaxService"}
                   for k in ("create", "update", "delete")}


def reject(op: dict, args: dict) -> str | None:
    kind = op.get("kind")
    rid = args.get("requestid")
    if rid is not None and not (isinstance(rid, str) and 1 <= len(rid) <= 50):
        return "requestid must be 1 to 50 characters."
    if kind == "send":
        to = args.get("sendTo")
        if to is not None and not _EMAIL.match(str(to).strip()):
            return f"sendTo must be an email address (got {to!r})."
        return None
    body = args.get("body")
    if kind in ("create", "update", "delete", "void"):
        return _check(kind, body, "The body")
    if kind == "batch":
        if not isinstance(body, dict) or set(body) != {"BatchItemRequest"} or not isinstance(body["BatchItemRequest"], list):
            return "The body must be {\"BatchItemRequest\": [...]} and nothing else."
        items = body["BatchItemRequest"]
        if not 1 <= len(items) <= _BATCH_MAX:
            return f"A batch holds 1 to {_BATCH_MAX} items."
        for n, item in enumerate(items, 1):
            label = f"Batch item {n}"
            if not isinstance(item, dict):
                return f"{label} must be a JSON object."
            if "Query" in item or str(item.get("operation", "")).lower() == "query":
                return f"{label}: queries are not allowed in a batch; use the query tools."
            action = str(item.get("operation", "")).lower()
            if action not in _BATCH_ENTITIES:
                return f"{label}: operation must be create, update or delete."
            entities = [k for k in item if k not in ("bId", "operation")]
            if len(entities) != 1:
                return f"{label} must carry exactly one record (the entity name as key) next to bId and operation."
            if entities[0] not in _BATCH_ENTITIES[action]:
                return f"{label}: {entities[0]!r} cannot be used with {action} in a batch."
            bad = _check(action, item[entities[0]], f"{label} ({entities[0]})")
            if bad:
                return bad
        return None
    return None
