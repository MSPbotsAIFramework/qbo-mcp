# Copyright 2026 MSPbots.ai
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Offline tests of the generated QuickBooks tools (generated_ops.py + generated_notes.py): table shape, gating, withheld fields,
request paths and bodies of the change tools, query building, batch refusals. httpx.MockTransport; no network, no credentials."""

import asyncio
import json
import re
from collections import Counter

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from qbo_mcp.api_client import QboClient, QboCredentials
from qbo_mcp.tools import entities, expenses, extras, generated as G, generated_notes as N, generated_ops as O, navigation, reports

OPS = O.OPS
BY = {o["name"]: o for o in OPS}
WITHHELD = ("ssn", "taxidentifier", "primarytaxidentifier", "secondarytaxidentifier", "banknum", "bankaccountnumber", "costrate", "hourlyrate",
            "billrate", "purchasecost", "avgcost", "creditchargeinfo")


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def _fast(*a, **k):
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast)


class Mock:
    def __init__(self, responder=None):
        self.calls = []
        self.responder = responder or (lambda n, r: (200, {"ok": 1}))

        def handler(request):
            self.calls.append(request)
            status, body = self.responder(len(self.calls), request)
            if isinstance(body, str):
                return httpx.Response(status, text=body)
            return httpx.Response(status, json=body, headers={"Retry-After": "0"})

        self.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def client(self):
        return QboClient(QboCredentials("tok_test", "123"), http_client=self.http)


_STATE = {"client": lambda: None, "grant": lambda n: True}
_APP = FastMCP("t")
G.register(_APP, lambda: _STATE["client"](), check_grant=lambda n: _STATE["grant"](n), guard=N.guard, shape=N.shape)


def _app(factory, grant=lambda n: True):
    _STATE["client"], _STATE["grant"] = factory, grant
    return _APP


async def _call(m, name, args, grant=lambda n: True):
    res = await _app(m.client, grant).call_tool(name, args)
    content = getattr(res, "content", None) or (res[0] if isinstance(res, tuple) else res)
    return "\n".join(getattr(c, "text", str(c)) for c in content)


def _q(req):
    return dict(req.url.params)


# ---------------------------------------------------------------- the table


def test_counts_per_class():
    c = Counter(o["cls"] for o in OPS)
    assert c == {"read": 90, "restricted_read": 4, "write": 62, "high_risk": 21}
    assert sum(1 for o in OPS if o.get("kind") == "delete") == 16
    assert sum(1 for o in OPS if o.get("kind") == "void") == 4
    assert [o["name"] for o in OPS if o["cls"] == "high_risk" and o.get("kind") not in ("delete", "void")] == ["qbo_batch"]
    assert set(N.SECRET_TOOLS) == {"qbo_attachable_download_link"}  # a pre-signed link; no password or key is returned
    assert not O.NEVER_SERVED and not G.NEVER_SERVED


def test_names_unique_and_valid():
    names = [o["name"] for o in OPS]
    assert len(names) == len(set(names))
    assert all(re.fullmatch(r"qbo_[a-z0-9_]{3,55}", n) for n in names)
    for o in OPS:
        assert o["cls"] in G.SERVED and o["method"] in ("GET", "POST")
        pys = [p["py"] for p in o["params"]]
        assert len(pys) == len(set(pys)) and "body" not in pys and "confirm" not in pys


def test_no_old_name_collision():
    old = FastMCP("old")
    for module in (navigation, entities, extras, expenses, reports):
        module.register(old, lambda: None)
    old_names = {t.name for t in asyncio.run(old.list_tools())}
    assert old_names and not old_names & set(BY)
    assert "qbo_company_info_get" in old_names and "qbo_company_info_get" not in BY


def test_every_tool_gated_and_annotated():
    tools = {t.name: t for t in asyncio.run(_APP.list_tools())}
    assert set(tools) == set(BY)
    for name, op in BY.items():
        t = tools[name]
        assert t.meta["requiresExplicitGrant"] is True and t.meta["tags"] == ["generated", op["cls"]]
        assert "[not yet tested with a live account]" in t.description
        assert "confirm" not in t.inputSchema.get("properties", {})
        a = t.annotations
        if op["cls"] in ("read", "restricted_read"):
            assert a.readOnlyHint is True and a.destructiveHint is False
        else:
            assert a.readOnlyHint is False
            assert a.destructiveHint is (op["cls"] == "high_risk" or op.get("kind") == "update")
        if op.get("kind") in ("delete", "void") or name == "qbo_batch":
            assert "cannot" in t.description or "for good" in t.description
        if name in N.SECRET_TOOLS:
            assert t.description.startswith("Returns a password / secret in plain text.")


def test_tools_refuse_without_grant():
    m = Mock()
    out = json.loads(asyncio.run(_call(m, "qbo_invoice_get", {"invoice_id": "5"}, grant=lambda n: False)))
    assert out["error"]["code"] == "unauthorized" and not m.calls


def test_registrar_needs_grant_and_guard():
    app = FastMCP("x")
    G.register(app, lambda: None)  # no check_grant: nothing is registered
    assert asyncio.run(app.list_tools()) == []
    app = FastMCP("y")
    G.register(app, lambda: None, check_grant=lambda n: True)  # no guard: the query tools (which need it) are left out
    names = {t.name for t in asyncio.run(app.list_tools())}
    assert "qbo_invoice_get" in names and "qbo_invoice_query" not in names


def test_withheld_fields_not_in_any_parameter():
    for o in OPS:
        for p in o["params"]:
            text = " ".join([p["py"], p["wire"], p["desc"], *map(str, p.get("enum") or ())]).lower()
            assert not any(w in text for w in WITHHELD), (o["name"], p["py"])
        b = o["body"]
        if b:
            assert not any(w in b["desc"].lower() for w in WITHHELD), o["name"]
    for name, spec in O.QUERY_SPECS.items():
        assert not any(f.lower().replace(".", "") in WITHHELD for f in spec["fields"]), name
        order = next((p["enum"] for p in BY[name]["params"] if p["py"] == "order_by"), [])
        assert not any(f.lower() in WITHHELD for f in order)


def test_query_fields_cover_expected_entities():
    assert "DisplayName" in O.QUERY_SPECS["qbo_customer_query"]["fields"]
    assert "TxnDate" in O.QUERY_SPECS["qbo_invoice_query"]["fields"]
    assert "MetaData.LastUpdatedTime" in O.QUERY_SPECS["qbo_invoice_query"]["fields"]
    assert "Balance" in O.QUERY_SPECS["qbo_invoice_query"]["fields"]


# ---------------------------------------------------------------- reads and reports


async def test_get_path():
    m = Mock(lambda n, r: (200, {"Invoice": {"Id": "9", "SyncToken": "3", "DocNumber": "1001"}}))
    out = json.loads(await _call(m, "qbo_invoice_get", {"invoice_id": "9"}))
    req = m.calls[0]
    assert req.method == "GET" and req.url.path == "/v3/company/123/invoice/9"
    assert out["Invoice"]["SyncToken"] == "3"  # needed for every update; the template's secret-key rule would drop it


async def test_get_bad_id_not_sent():
    m = Mock()
    out = json.loads(await _call(m, "qbo_invoice_get", {"invoice_id": "../company"}))
    assert out["error"]["code"] == "invalid_argument" and not m.calls


async def test_preferences_get_and_report():
    m = Mock(lambda n, r: (200, {"Header": {"ReportName": "ProfitAndLoss"}, "Rows": {"Row": []}}))
    await _call(m, "qbo_report_profit_and_loss", {"start_date": "2026-01-01", "end_date": "2026-01-31", "class_ids": "1,2"})
    req = m.calls[0]
    assert req.method == "GET" and req.url.path == "/v3/company/123/reports/ProfitAndLoss"
    assert _q(req)["start_date"] == "2026-01-01" and _q(req)["class"] == "1,2"
    m = Mock(lambda n, r: (200, {"Preferences": {"Id": "1"}}))
    await _call(m, "qbo_preferences_get", {})
    assert m.calls[0].url.path == "/v3/company/123/preferences"


def test_all_sdk_reports_present():
    sdk = ["ProfitAndLoss", "BalanceSheet", "CashFlow", "CustomerIncome", "AgedReceivables", "AgedPayables", "CustomerBalance", "CustomerSales",
           "ItemSales", "DepartmentSales", "ClassSales", "TrialBalance", "TrialBalanceFR", "VendorBalance", "VendorExpenses",
           "InventoryValuationSummary", "BAS", "VendorBalanceDetail", "GeneralLedger", "GeneralLedgerFR", "AgedPayableDetail"]
    paths = {o["path"] for o in OPS if o.get("kind") == "report"}
    assert {f"/reports/{r}" for r in sdk} <= paths


async def test_cdc_request_and_slimming():
    payload = {"CDCResponse": [{"QueryResponse": [{"Employee": [{"Id": "1", "SSN": "123-45-6789", "BillRate": 90, "GivenName": "Ann"}]}]}]}
    m = Mock(lambda n, r: (200, payload))
    out = await _call(m, "qbo_cdc", {"entities": ["Employee", "Customer"], "changedSince": "2026-01-01T00:00:00Z"})
    req = m.calls[0]
    assert req.method == "GET" and req.url.path == "/v3/company/123/cdc"
    assert _q(req)["entities"] == "Employee,Customer" and _q(req)["changedSince"] == "2026-01-01T00:00:00Z"
    assert "Ann" in out and "123-45-6789" not in out and "BillRate" not in out


async def test_download_link_not_cut():
    link = "https://files.example.com/" + "a" * 900
    m = Mock(lambda n, r: (200, link))
    out = await _call(m, "qbo_attachable_download_link", {"attachable_id": "4"})
    assert m.calls[0].url.path == "/v3/company/123/download/4"
    assert link in out


# ---------------------------------------------------------------- queries


async def test_query_builds_from_whitelist():
    rows = [{"Id": str(i), "DisplayName": f"c{i}", "SyncToken": "0", "TaxIdentifier": "99-9999999"} for i in range(3)]
    m = Mock(lambda n, r: (200, {"QueryResponse": {"Customer": rows, "startPosition": 1, "maxResults": 3}}))
    out = json.loads(await _call(m, "qbo_customer_query", {"filters": ["DisplayName LIKE %smith%", "Active = true", "Balance >= 10.5"],
                                                           "order_by": "DisplayName", "maxResults": 3}))
    req = m.calls[0]
    sql = req.content.decode()
    assert req.method == "POST" and req.url.path == "/v3/company/123/query"
    assert sql == ("SELECT * FROM Customer WHERE DisplayName LIKE '%smith%' AND Active = true AND Balance >= '10.5' "
                   "ORDERBY DisplayName, Id STARTPOSITION 1 MAXRESULTS 3")
    assert out["count"] == 3 and out["has_more"] is True and out["next_startPosition"] == 4
    assert out["items"][0]["SyncToken"] == "0" and "TaxIdentifier" not in json.dumps(out)


async def test_query_last_page_has_no_more():
    m = Mock(lambda n, r: (200, {"QueryResponse": {"Invoice": [{"Id": "1"}]}}))
    out = json.loads(await _call(m, "qbo_invoice_query", {"maxResults": 10, "startPosition": 21}))
    assert out["has_more"] is False and "next_startPosition" not in out
    assert m.calls[0].content.decode() == "SELECT * FROM Invoice ORDERBY Id STARTPOSITION 21 MAXRESULTS 10"


async def test_query_big_page_is_cut_with_resume_position():
    rows = [{"Id": str(i), "PrivateNote": "x" * 590, "Line": [{"Description": "y" * 590} for _ in range(10)]} for i in range(50)]
    m = Mock(lambda n, r: (200, {"QueryResponse": {"Invoice": rows}}))
    out = json.loads(await _call(m, "qbo_invoice_query", {"startPosition": 101}))
    assert 0 < out["count"] < 50 and out["has_more"] is True and out["next_startPosition"] == 101 + out["count"]
    assert "startPosition=" in out["note"]


@pytest.mark.parametrize("flt", [
    "SSN = 123", "TaxIdentifier LIKE %9%", "PrimaryTaxIdentifier = 1", "BankNum = 1", "HourlyRate > 5", "BillRate > 5", "PurchaseCost < 1",
    "1 = 1", "DisplayName", "Active > true", "Balance LIKE %1%", "Balance = abc", "Id IN ()",
])
async def test_query_refuses_other_filters(flt):
    m = Mock()
    out = json.loads(await _call(m, "qbo_vendor_query", {"filters": [flt]}))
    assert out["error"]["code"] == "invalid_argument" and not m.calls


async def test_query_withheld_order_and_injection_refused():
    m = Mock()
    with pytest.raises(Exception):
        await _call(m, "qbo_employee_query", {"order_by": "SSN"})  # not in the enum
    assert BY["qbo_employee_query"]["cls"] == "restricted_read"
    assert json.loads(await _call(m, "qbo_employee_query", {"maxResults": 500}))["error"]["code"] == "invalid_argument"


async def test_query_quotes_values():
    m = Mock(lambda n, r: (200, {"QueryResponse": {}}))
    await _call(m, "qbo_customer_query", {"filters": ["DisplayName = O'Brien \\ x"]})
    assert m.calls[0].content.decode().startswith("SELECT * FROM Customer WHERE DisplayName = 'O\\'Brien \\\\ x' ")


async def test_query_injection_stays_a_literal():
    m = Mock(lambda n, r: (200, {"QueryResponse": {}}))
    await _call(m, "qbo_customer_query", {"filters": ["DisplayName = 'a' OR 1 = 1", "Id = 1'; select * from Employee"]})
    sql = m.calls[0].content.decode()
    assert sql.startswith("SELECT * FROM Customer WHERE DisplayName = '\\'a\\' OR 1 = 1' AND Id = '1\\'; select * from Employee' ")


async def test_query_error_is_envelope():
    m = Mock(lambda n, r: (400, {"Fault": {"Error": [{"Message": "Bad", "Detail": "d", "code": "4000"}], "type": "ValidationFault"}}))
    out = json.loads(await _call(m, "qbo_invoice_query", {}))
    assert out["error"]["code"] == "invalid_argument"


async def test_tax_classification_query():
    m = Mock(lambda n, r: (200, {"QueryResponse": {"TaxClassification": [{"Id": "A"}]}}))
    out = json.loads(await _call(m, "qbo_tax_classification_query", {}))
    assert m.calls[0].content.decode() == "SELECT * FROM TaxClassification STARTPOSITION 1 MAXRESULTS 50" and out["count"] == 1


# ---------------------------------------------------------------- changes


async def test_delete_path_and_body():
    m = Mock(lambda n, r: (200, {"Invoice": {"Id": "9", "status": "Deleted"}}))
    body = {"Id": "9", "SyncToken": "2"}
    out = json.loads(await _call(m, "qbo_invoice_delete", {"operation": "delete", "body": body}))
    req = m.calls[0]
    assert req.method == "POST" and req.url.path == "/v3/company/123/invoice" and _q(req)["operation"] == "delete"
    assert json.loads(req.content) == body and out["Invoice"]["status"] == "Deleted"
    assert len(m.calls) == 1


@pytest.mark.parametrize("body", [{"Id": "9"}, {"Id": "9", "SyncToken": "2", "TotalAmt": 1}, {"SyncToken": "1"}, {"Id": "a/b", "SyncToken": "1"}, []])
async def test_delete_refuses_bad_bodies(body):
    m = Mock()
    out = json.loads(await _call(m, "qbo_bill_delete", {"operation": "delete", "body": body}))
    assert out["error"]["code"] == "invalid_argument" and not m.calls


async def test_delete_needs_the_operation():
    m = Mock()
    with pytest.raises(Exception):
        await _call(m, "qbo_bill_delete", {"body": {"Id": "9", "SyncToken": "2"}})
    with pytest.raises(Exception):
        await _call(m, "qbo_bill_delete", {"operation": "update", "body": {"Id": "9", "SyncToken": "2"}})
    assert not m.calls


def test_only_transactions_can_be_deleted():
    deletable = {o["entity"] for o in OPS if o.get("kind") == "delete"}
    assert "Invoice" in deletable and "Attachable" in deletable
    assert not deletable & {"Customer", "Vendor", "Account", "Item", "Employee", "Class", "Term"}


async def test_void_styles():
    m = Mock(lambda n, r: (200, {"Invoice": {"Id": "9"}}))
    body = {"Id": "9", "SyncToken": "2", "sparse": True}
    await _call(m, "qbo_invoice_void", {"operation": "void", "body": body})
    assert _q(m.calls[0]) == {"minorversion": "75", "operation": "void"} and json.loads(m.calls[0].content) == body
    m = Mock(lambda n, r: (200, {"Payment": {"Id": "9"}}))
    await _call(m, "qbo_payment_void", {"operation": "update", "include": "void", "body": body})
    assert m.calls[0].url.path == "/v3/company/123/payment"
    assert _q(m.calls[0])["operation"] == "update" and _q(m.calls[0])["include"] == "void"


async def test_send_path():
    m = Mock(lambda n, r: (200, {"Invoice": {"Id": "9", "EmailStatus": "EmailSent"}}))
    await _call(m, "qbo_invoice_send", {"invoice_id": "9", "sendTo": "a@example.com"})
    req = m.calls[0]
    assert req.method == "POST" and req.url.path == "/v3/company/123/invoice/9/send" and _q(req)["sendTo"] == "a@example.com"
    assert req.content == b"" and req.headers["content-type"] == "application/octet-stream"
    for name, ident in (("qbo_estimate_send", "estimate_id"), ("qbo_sales_receipt_send", "sales_receipt_id")):
        m = Mock(lambda n, r: (200, {"X": {"Id": "9"}}))
        await _call(m, name, {ident: "9"})
        assert m.calls[0].headers["content-type"] == "application/octet-stream" and m.calls[0].content == b""
    m = Mock()
    out = json.loads(await _call(m, "qbo_invoice_send", {"invoice_id": "9", "sendTo": "not-an-email"}))
    assert out["error"]["code"] == "invalid_argument" and not m.calls


async def test_update_must_be_sparse():
    m = Mock(lambda n, r: (200, {"Customer": {"Id": "5", "SyncToken": "1", "DisplayName": "B"}}))
    good = {"Id": "5", "SyncToken": "0", "sparse": True, "DisplayName": "B"}
    out = json.loads(await _call(m, "qbo_customer_update", {"body": good}))
    assert m.calls[0].url.path == "/v3/company/123/customer" and json.loads(m.calls[0].content) == good and out["Customer"]["SyncToken"] == "1"
    for bad in ({"Id": "5", "SyncToken": "0", "DisplayName": "B"}, {"Id": "5", "sparse": True, "DisplayName": "B"},
                {"Id": "5", "SyncToken": "0", "sparse": True}, {"SyncToken": "0", "sparse": True, "DisplayName": "B"}):
        m2 = Mock()
        out = json.loads(await _call(m2, "qbo_customer_update", {"body": bad}))
        assert out["error"]["code"] == "invalid_argument" and not m2.calls


async def test_create_and_requestid():
    m = Mock(lambda n, r: (200, {"Customer": {"Id": "7"}}))
    await _call(m, "qbo_customer_create", {"body": {"DisplayName": "New"}, "requestid": "abc123"})
    req = m.calls[0]
    assert req.method == "POST" and req.url.path == "/v3/company/123/customer" and _q(req)["requestid"] == "abc123"
    assert json.loads(req.content) == {"DisplayName": "New"}
    m = Mock()
    out = json.loads(await _call(m, "qbo_customer_create", {"body": {"Id": "7", "SyncToken": "0", "DisplayName": "x"}}))
    assert out["error"]["code"] == "invalid_argument" and not m.calls


async def test_preferences_update_and_tax_service():
    m = Mock(lambda n, r: (200, {"Preferences": {"Id": "1"}}))
    await _call(m, "qbo_preferences_update", {"body": {"Id": "1", "SyncToken": "4", "sparse": True, "SalesFormsPrefs": {"AllowDiscount": True}}})
    assert m.calls[0].url.path == "/v3/company/123/preferences"
    m = Mock(lambda n, r: (200, {"TaxCode": "NEW"}))
    await _call(m, "qbo_taxservice_create_tax_code", {"body": {"TaxCode": "X", "TaxRateDetails": []}})
    assert m.calls[0].url.path == "/v3/company/123/taxservice/taxcode"


async def test_write_responses_are_slimmed():
    m = Mock(lambda n, r: (200, {"Vendor": {"Id": "1", "SyncToken": "0", "TaxIdentifier": "11-1111111", "AcctNum": "1", "VendorBankAccountDetail": {"BankAccountNumber": "9"}}}))
    out = await _call(m, "qbo_vendor_create", {"body": {"DisplayName": "V"}})
    assert "11-1111111" not in out and "BankAccountNumber" not in out and '"SyncToken":"0"' in out


@pytest.mark.parametrize("status,known", [(500, "unknown"), (302, "unknown"), (408, "unknown"), (200, "empty"), (429, "not_run"), (400, "refused")])
async def test_write_outcomes(status, known):
    def responder(n, r):
        if status == 400:
            return 400, {"Fault": {"Error": [{"Message": "Duplicate Name Exists Error", "code": "6240"}]}}
        return status, ("" if known == "empty" else {"x": 1}) if known != "not_run" else {"x": 1}

    m = Mock(responder)
    out = json.loads(await _call(m, "qbo_customer_create", {"body": {"DisplayName": "x"}}))
    err = out["error"]
    if known in ("unknown", "empty"):
        assert "may already have been carried out" in err["message"] and err["retryable"] is False
        assert len(m.calls) == 1
    elif known == "not_run":
        assert err["retryable"] is True and "Nothing was changed" in err["message"]
    else:
        assert "Duplicate Name" in err["message"] and err["retryable"] is False and len(m.calls) == 1


async def test_write_non_json_200_is_unknown():
    m = Mock(lambda n, r: (200, "<html>ok</html>"))
    out = json.loads(await _call(m, "qbo_customer_create", {"body": {"DisplayName": "x"}}))
    assert "may already have been carried out" in out["error"]["message"] and out["error"]["retryable"] is False


# ---------------------------------------------------------------- batch


def _item(op, ent, rec, bid="1"):
    return {"bId": bid, "operation": op, ent: rec}


async def test_batch_ok_and_slimmed():
    payload = {"BatchItemResponse": [{"bId": "1", "Customer": {"Id": "1", "TaxIdentifier": "11-1111111", "SyncToken": "0"}}]}
    m = Mock(lambda n, r: (200, payload))
    body = {"BatchItemRequest": [_item("create", "Customer", {"DisplayName": "A"}),
                                 _item("update", "Invoice", {"Id": "2", "SyncToken": "1", "sparse": True, "DocNumber": "9"}, "2"),
                                 _item("delete", "Bill", {"Id": "3", "SyncToken": "0"}, "3")]}
    out = await _call(m, "qbo_batch", {"body": body})
    req = m.calls[0]
    assert req.method == "POST" and req.url.path == "/v3/company/123/batch" and json.loads(req.content) == body
    assert "11-1111111" not in out and "SyncToken" in out


@pytest.mark.parametrize("body", [
    {"BatchItemRequest": [{"bId": "1", "Query": "select * from Customer"}]},
    {"BatchItemRequest": [{"bId": "1", "operation": "query", "Query": "select * from Customer"}]},
    {"BatchItemRequest": [{"bId": "1", "operation": "QUERY", "Customer": {}}]},
    {"BatchItemRequest": [{"bId": "1", "operation": "create", "Customer": {"DisplayName": "a"}, "Query": "select * from Vendor"}]},
    {"BatchItemRequest": [_item("delete", "Customer", {"Id": "1", "SyncToken": "0"})]},  # lists cannot be deleted
    {"BatchItemRequest": [_item("void", "Invoice", {"Id": "1", "SyncToken": "0"})]},
    {"BatchItemRequest": [_item("update", "Customer", {"Id": "1", "SyncToken": "0", "DisplayName": "x"})]},  # not sparse
    {"BatchItemRequest": [_item("delete", "Invoice", {"Id": "1", "SyncToken": "0", "TotalAmt": 1})]},
    {"BatchItemRequest": [_item("create", "NoSuchEntity", {"a": 1})]},
    {"BatchItemRequest": [_item("create", "Customer", {"DisplayName": "a"}, str(i)) for i in range(31)]},
    {"BatchItemRequest": []},
    {"BatchItemRequest": [{"bId": "1", "operation": "create"}]},
    {"BatchItemRequest": [_item("create", "Customer", {"DisplayName": "a"})], "Other": 1},
    {"Query": "select * from Customer"},
])
async def test_batch_refusals(body):
    m = Mock()
    out = json.loads(await _call(m, "qbo_batch", {"body": body}))
    assert out["error"]["code"] == "invalid_argument" and not m.calls


# ---------------------------------------------------------------- the template's own rule about SyncToken


def test_template_would_drop_sync_token_without_shape():
    """Documents why shape() exists: generated.slim treats any key with the word Token as a secret."""
    assert "SyncToken" not in G.slim({"Id": "1", "SyncToken": "3"})
    assert N.shape(BY["qbo_invoice_get"], {}, {"Invoice": {"SyncToken": "3"}}) == '{"Invoice":{"SyncToken":"3"}}'


@pytest.mark.parametrize("args", [{"maxResults": 0}, {"startPosition": 0}, {"maxResults": -1}])
async def test_query_refuses_zero_paging(args):
    m = Mock()
    out = json.loads(await _call(m, "qbo_invoice_query", args))
    assert out["error"]["code"] == "invalid_argument" and not m.calls


def test_file_links_withheld_everywhere():
    for f in ("ThumbnailFileAccessUri", "ThumbnailTempDownloadUri", "TempDownloadUri", "FileAccessUri", "InvoiceLink"):
        assert f in O.DROP_FIELDS
    blob = json.dumps(O.OPS) + json.dumps(O.QUERY_SPECS)
    assert "Thumbnail" not in blob and "TempDownloadUri" not in blob and "InvoiceLink" not in blob


async def test_attachable_answers_lose_links():
    row = {"Id": "1", "FileName": "a.pdf", "TempDownloadUri": "https://x/1", "ThumbnailTempDownloadUri": "https://x/2",
           "ThumbnailFileAccessUri": "/v3/x", "FileAccessUri": "/v3/y"}
    m = Mock(lambda n, r: (200, {"QueryResponse": {"Attachable": [row]}, "CDCResponse": [{"QueryResponse": [{"Attachable": [row]}]}]}))
    for name, args in (("qbo_attachable_query", {}), ("qbo_cdc", {"entities": ["Attachable"], "changedSince": "2026-01-01"})):
        out = await _call(m, name, args)
        assert "a.pdf" in out and "Thumbnail" not in out and "x/1" not in out and "FileAccessUri" not in out
    bad = json.loads(await _call(m, "qbo_attachable_query", {"filters": ["ThumbnailTempDownloadUri = x"]}))
    assert bad["error"]["code"] == "invalid_argument"


async def test_cut_hints_for_cdc_and_reports():
    rows = [{"Id": str(i)} for i in range(60)]
    m = Mock(lambda n, r: (200, {"CDCResponse": [{"QueryResponse": [{"Customer": rows}]}], "Rows": {"Row": rows}}))
    out = await _call(m, "qbo_cdc", {"entities": ["Customer"], "changedSince": "2026-01-01"})
    assert "later changedSince" in out and "no paging parameter" not in out
    out = await _call(m, "qbo_report_profit_and_loss", {})
    assert "narrow the date range" in out and "no paging parameter" not in out
