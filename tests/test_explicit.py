# Copyright 2026 MSPbots.ai
# SPDX-License-Identifier: Apache-2.0
"""Generated tools shipped switched off, over HTTP as a gateway or the Context Engine calls this server (T-725). Mocked transport only."""
import json

import httpx
import pytest
from starlette.testclient import TestClient

from qbo_mcp.__main__ import build_http_app
from qbo_mcp.server import create_mcp_server
from qbo_mcp.tools import explicit

generated_ops = pytest.importorskip("qbo_mcp.tools.generated_ops")
OPS = generated_ops.OPS

OPEN = {explicit.HEADER: "1"}
CREDS = {"X-Qbo-Access-Token": "tok", "X-Qbo-Realm-Id": "123"}


def _ops(cls):
    return [o["name"] for o in OPS if o["cls"] == cls]


@pytest.fixture(scope="module")
def rpc():
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"QueryResponse": {}})

    from qbo_mcp import api_client

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    mp = pytest.MonkeyPatch()
    mp.setattr(api_client, "_get_shared_http_client", lambda: http)
    with TestClient(build_http_app(create_mcp_server(check_grant=explicit.opened))) as client:

        def call(method, params=None, headers=None):
            r = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                headers={"Accept": "application/json, text/event-stream", **CREDS, **(headers or {})},
            )
            assert r.status_code == 200, r.text
            if r.headers["content-type"].startswith("text/event-stream"):
                data = next(line[5:] for line in r.text.splitlines() if line.startswith("data:"))
                return json.loads(data)["result"]
            return r.json()["result"]

        call.sent = sent
        yield call
    mp.undo()


def tools(result):
    return {t["name"]: t for t in result["tools"]}


ALL = [o["name"] for o in OPS]


def test_listed_only_with_the_header(rpc):
    before = tools(rpc("tools/list"))
    after = tools(rpc("tools/list", headers=OPEN))
    new = set(after) - set(before)
    assert new and new <= set(ALL)
    assert {o["name"] for o in OPS if o["cls"] in ("write", "high_risk", "restricted_read")} - new <= {o["name"] for o in OPS if o.get("g")}
    assert all(after[n]["_meta"][explicit.MARK] is True for n in new)
    assert {n: after[n] for n in before} == before
    assert not set(before) & set(ALL)  # no generated tool of any class is visible without the header
    assert not any(explicit.MARK in (t.get("_meta") or {}) for t in before.values())
    assert not rpc.sent


def test_old_tools_are_all_still_there_without_the_header(rpc):
    from qbo_mcp.tools.navigation import DOMAINS

    names = set(tools(rpc("tools/list")))
    assert {t for tl in DOMAINS.values() for t in tl} <= names and {"qbo_navigate", "qbo_status"} <= names


def test_navigate_lists_no_generated_tool_for_anyone(rpc):
    for headers in (None, OPEN):
        for domain in ("invoices", "customers", "reports", "attachables"):
            res = rpc("tools/call", {"name": "qbo_navigate", "arguments": {"domain": domain}}, headers)
            listed = json.loads(res["content"][0]["text"])["tools"]
            assert not set(listed) & set(ALL) - set(tools(rpc("tools/list")))


@pytest.mark.parametrize("cls", ["read", "restricted_read", "write", "high_risk"])
def test_every_class_is_refused_without_the_header_and_runs_with_it(rpc, cls):
    names = [n for n in _ops(cls) if n in tools(rpc("tools/list", headers=OPEN))][:4]
    for name in names:
        rpc.sent.clear()
        refused = rpc("tools/call", {"name": name, "arguments": {}})
        assert refused["isError"] and "Unknown tool" in refused["content"][0]["text"]
        assert not rpc.sent
        opened = rpc("tools/call", {"name": name, "arguments": {}}, OPEN)
        assert "Unknown tool" not in opened["content"][0]["text"]  # past the gate: it ran, or failed on its own arguments


def test_header_value_must_be_exactly_one(rpc):
    for value in ("0", "true", ""):
        assert set(tools(rpc("tools/list", headers={explicit.HEADER: value}))) == set(tools(rpc("tools/list")))


def test_no_grant_callable_registers_no_generated_tool():
    mcp = create_mcp_server()
    registered = {t.name for t in mcp._tool_manager.list_tools()}
    assert not registered & (set(ALL) - registered_old())


def registered_old():
    from qbo_mcp.tools.navigation import DOMAINS

    return {t for tl in DOMAINS.values() for t in tl} | {"qbo_navigate", "qbo_status"}


def test_no_other_switch_exists():
    import pathlib

    for path in (pathlib.Path(__file__).parent.parent / "src" / "qbo_mcp" / "tools").glob("*.py"):
        assert "os.environ" not in path.read_text() and "getenv" not in path.read_text(), path.name
