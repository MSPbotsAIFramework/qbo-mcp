# Copyright 2026 MSPbots.ai
# SPDX-License-Identifier: Apache-2.0
"""A change is sent once, never retried (except 429) and never followed to a redirect; every outcome says what is known."""

import base64
import json
import logging

import httpx
import pytest

from qbo_mcp import api_client
from qbo_mcp.api_client import QboClient, QboCredentials, QboError
from qbo_mcp.server import _credentials_var, create_mcp_server

CREDS = QboCredentials(access_token="tok-SECRET-1", realm_id="123")
BASE = "/v3/company/123/"
MAY_HAVE_RUN = "may already have been carried out"


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def instant(_seconds):
        return None

    monkeypatch.setattr(api_client.asyncio, "sleep", instant)


class Upstream:
    """Mock transport: every request gets the next reply (the last one repeats); callables may raise."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def __call__(self, request):
        self.requests.append(request)
        reply = self.replies[min(len(self.requests), len(self.replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def client(self, **kw):
        return QboClient(CREDS, httpx.AsyncClient(transport=httpx.MockTransport(self), **kw))


def _json(status, data):
    return httpx.Response(status, json=data)


FAULT_400 = {"Fault": {"Error": [{"Message": "Stale Object Error", "Detail": "SyncToken is old", "code": "5010"}], "type": "ValidationFault"}}

UNKNOWN_REPLIES = {
    "timeout": httpx.ReadTimeout("slow"),
    "connect": httpx.ConnectError("down"),
    "remote_closed": httpx.RemoteProtocolError("closed"),
    "500": httpx.Response(500, text="boom"),
    "502": httpx.Response(502),
    "503": httpx.Response(503),
    "408": httpx.Response(408),
    "redirect": httpx.Response(302, headers={"Location": "https://elsewhere.example/invoice"}),
    "redirect_307": httpx.Response(307, headers={"Location": "/v3/company/123/invoice"}),
    "empty_200": httpx.Response(200),
    "empty_204": httpx.Response(204),
    "html_200": httpx.Response(200, text="<html>maintenance</html>"),
}


def _envelope(error: QboError) -> dict:
    return json.loads(error.to_envelope())["error"]


# ---- QboClient.request -------------------------------------------------------------


@pytest.mark.parametrize("name", UNKNOWN_REPLIES)
async def test_unknown_outcome_of_a_write_is_sent_once_and_says_check_first(name):
    up = Upstream(UNKNOWN_REPLIES[name])
    with pytest.raises(QboError) as caught:
        await up.client().post("invoice", {"Line": []})
    assert len(up.requests) == 1
    err = _envelope(caught.value)
    assert MAY_HAVE_RUN in err["message"] and "first" in err["message"]
    assert err["code"] == "upstream_error" and err["retryable"] is False


@pytest.mark.parametrize("name", ["timeout", "connect", "500", "503", "redirect", "empty_200", "html_200"])
@pytest.mark.parametrize("flags", [{"strict_write": True}, {"side_effect": True, "strict_write": True}])
async def test_flags_of_the_generator_are_accepted_and_keep_it_once(name, flags):
    up = Upstream(UNKNOWN_REPLIES[name])
    with pytest.raises(QboError) as caught:
        await up.client().request("POST", "invoice", json_body={"a": 1}, **flags)
    assert len(up.requests) == 1 and _envelope(caught.value)["retryable"] is False


async def test_a_get_that_changes_state_is_a_write():
    up = Upstream(httpx.Response(503))
    with pytest.raises(QboError) as caught:
        await up.client().request("GET", "thing/9/activate", side_effect=True, strict_write=True)
    assert len(up.requests) == 1 and MAY_HAVE_RUN in _envelope(caught.value)["message"]


async def test_redirects_are_never_followed_even_by_a_client_that_follows():
    up = Upstream(httpx.Response(302, headers={"Location": "https://elsewhere.example/x"}), _json(200, {"Invoice": {}}))
    with pytest.raises(QboError) as caught:
        await up.client(follow_redirects=True).post("invoice", {"Line": []})
    assert len(up.requests) == 1
    assert up.requests[0].url.host != "elsewhere.example"
    assert MAY_HAVE_RUN in _envelope(caught.value)["message"]


async def test_429_that_persists_says_not_carried_out_and_is_retryable():
    up = Upstream(httpx.Response(429))
    with pytest.raises(QboError) as caught:
        await up.client().post("invoice", {"Line": []})
    err = _envelope(caught.value)
    assert err["code"] == "rate_limited" and err["retryable"] is True
    assert err["message"].startswith("Not carried out") and "sent again" in err["message"]
    assert len(up.requests) == 1


async def test_429_on_a_write_is_not_retried_but_on_a_read_it_is():
    up = Upstream(httpx.Response(429), _json(200, {"Invoice": {"Id": "1"}}))
    with pytest.raises(QboError):
        await up.client().post("invoice", {"Line": []})
    assert len(up.requests) == 1
    up = Upstream(httpx.Response(429), _json(200, {"CompanyInfo": {}}))
    await up.client().get("companyinfo/123")
    assert len(up.requests) == 2


@pytest.mark.parametrize("status,code", [(400, "invalid_argument"), (403, "unauthorized"), (404, "not_found"), (422, "invalid_argument")])
async def test_other_4xx_give_the_vendors_reason(status, code):
    up = Upstream(_json(status, FAULT_400))
    with pytest.raises(QboError) as caught:
        await up.client().post("invoice", {"Line": []})
    err = _envelope(caught.value)
    assert len(up.requests) == 1
    assert "Stale Object Error" in err["message"] and "5010" in err["message"] and MAY_HAVE_RUN not in err["message"]
    assert err["code"] == code and err["retryable"] is False
    assert caught.value.fault_codes == ("5010",)


async def test_fault_in_a_200_is_a_refusal_with_the_reason():
    up = Upstream(_json(200, FAULT_400))
    with pytest.raises(QboError) as caught:
        await up.client().post("invoice", {"Line": []})
    err = _envelope(caught.value)
    assert "Stale Object Error" in err["message"] and err["retryable"] is False and len(up.requests) == 1


async def test_a_json_answer_is_returned():
    up = Upstream(_json(200, {"Invoice": {"Id": "7"}}))
    assert await up.client().post("invoice", {"Line": []}) == {"Invoice": {"Id": "7"}}


async def test_upload_is_a_write_too():
    for reply in (httpx.ReadTimeout("slow"), httpx.Response(500), httpx.Response(302, headers={"Location": "/x"}), httpx.Response(200, text="ok")):
        up = Upstream(reply)
        with pytest.raises(QboError) as caught:
            await up.client().upload({"FileName": "a"}, "a.txt", "text/plain", b"hi")
        assert len(up.requests) == 1 and MAY_HAVE_RUN in _envelope(caught.value)["message"]
        assert _envelope(caught.value)["retryable"] is False


async def test_reads_keep_their_retries():
    up = Upstream(httpx.Response(503), httpx.Response(503), _json(200, {"CompanyInfo": {}}))
    assert await up.client().get("companyinfo/123") == {"CompanyInfo": {}}
    assert len(up.requests) == 3
    up = Upstream(httpx.Response(503))
    with pytest.raises(QboError) as caught:
        await up.client().get("companyinfo/123")
    err = _envelope(caught.value)
    assert err["retryable"] is True and MAY_HAVE_RUN not in err["message"] and len(up.requests) == 3


@pytest.mark.parametrize("flag", [{"read": True}, {"read_only": True}])
async def test_a_post_that_only_reads_is_retried(flag):
    up = Upstream(httpx.Response(502), _json(200, {"QueryResponse": {}}))
    await up.client().request("POST", "query", content=b"SELECT * FROM Invoice", content_type="application/text", **flag)
    assert len(up.requests) == 2


async def test_query_is_a_read():
    up = Upstream(httpx.ReadTimeout("slow"), _json(200, {"QueryResponse": {}}))
    await up.client().query("SELECT * FROM Invoice")
    assert len(up.requests) == 2


async def test_generator_arguments_are_sent():
    up = Upstream(_json(200, {"ok": 1}))
    client = up.client()
    await client.request("POST", "x", headers={"X-A": "1", "Authorization": "Bearer evil"}, form_body={"k": "v"}, scopes=["s"], op={}, args={})
    req = up.requests[0]
    assert req.headers["X-A"] == "1" and req.headers["Authorization"] == "Bearer tok-SECRET-1"
    assert req.content == b"k=v"
    up = Upstream(_json(200, {"ok": 1}))
    await up.client().request("POST", "x", multipart_body={"a": "b", "c": {"d": 1}})
    assert b'name="a"' in up.requests[0].content and b'{"d": 1}' in up.requests[0].content


# ---- no secret in messages or logs --------------------------------------------------


async def test_the_access_token_never_reaches_an_error_or_a_log(caplog):
    caplog.set_level(logging.DEBUG)
    echo = httpx.Response(400, text="bad header Authorization: Bearer tok-SECRET-1")
    for reply in (echo, httpx.Response(500, text="tok-SECRET-1"), _json(200, {"Fault": {"Error": [{"Message": "tok-SECRET-1"}]}})):
        for method in ("post", "get"):
            up = Upstream(reply)
            with pytest.raises(QboError) as caught:
                await getattr(up.client(), method)("invoice", *([{}] if method == "post" else []))
            assert "tok-SECRET-1" not in caught.value.to_envelope() and "tok-SECRET-1" not in str(caught.value)
    assert "tok-SECRET-1" not in caplog.text


# ---- old tools ---------------------------------------------------------------------


async def _call(monkeypatch, upstream, tool, args):
    http = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    monkeypatch.setattr(api_client, "_get_shared_http_client", lambda: http)
    token = _credentials_var.set(CREDS)
    try:
        content, _ = await create_mcp_server().call_tool(tool, args)
    finally:
        _credentials_var.reset(token)
    return json.loads(content[0].text)


UPLOAD = {"fileName": "r.pdf", "contentType": "application/pdf", "base64Data": base64.b64encode(b"%PDF").decode()}
TOOLS = {
    "create": ("qbo_invoices_create", {"Line": [{"Amount": 1}], "CustomerRef": {"value": "1"}}),
    "update": ("qbo_invoices_update", {"invoiceId": "9", "SyncToken": "0", "Line": [{"Amount": 2}]}),
    "void": ("qbo_invoices_void", {"invoiceId": "9", "SyncToken": "0"}),
    "send": ("qbo_invoices_send", {"invoiceId": "9"}),
    "upload": ("qbo_attachables_upload", UPLOAD),
}


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("name", UNKNOWN_REPLIES)
async def test_old_write_tools_say_check_first_and_are_not_retryable(monkeypatch, tool, name):
    up = Upstream(UNKNOWN_REPLIES[name])
    result = await _call(monkeypatch, up, *TOOLS[tool])
    assert len(up.requests) == 1
    assert MAY_HAVE_RUN in result["error"]["message"] and result["error"]["retryable"] is False


@pytest.mark.parametrize("tool", TOOLS)
async def test_old_write_tools_429_and_4xx(monkeypatch, tool):
    up = Upstream(httpx.Response(429))
    result = await _call(monkeypatch, up, *TOOLS[tool])
    assert result["error"]["code"] == "rate_limited" and result["error"]["retryable"] is True
    assert result["error"]["message"].startswith("Not carried out")
    up = Upstream(_json(400, FAULT_400))
    result = await _call(monkeypatch, up, *TOOLS[tool])
    assert len(up.requests) == 1
    assert "Stale Object Error" in result["error"]["message"] and result["error"]["retryable"] is False


async def test_upload_answer_with_a_fault_inside_is_a_refusal(monkeypatch):
    up = Upstream(_json(200, {"AttachableResponse": [{"Fault": {"Error": [{"Message": "File too odd"}]}}]}))
    result = await _call(monkeypatch, up, *TOOLS["upload"])
    assert "File too odd" in result["error"]["message"] and result["error"]["retryable"] is False


async def test_old_write_tool_success_is_unchanged(monkeypatch):
    up = Upstream(_json(200, {"Invoice": {"Id": "9", "SyncToken": "1"}}))
    assert await _call(monkeypatch, up, *TOOLS["update"]) == {"Id": "9", "SyncToken": "1"}


async def test_old_read_tools_unchanged_on_errors(monkeypatch):
    up = Upstream(httpx.Response(503))
    result = await _call(monkeypatch, up, "qbo_invoices_get", {"invoiceId": "9"})
    assert result["error"]["retryable"] is True and MAY_HAVE_RUN not in result["error"]["message"]
    assert len(up.requests) == 3


async def test_an_unexpected_failure_after_a_write_is_not_retryable(monkeypatch):
    up = Upstream(_json(200, {"Invoice": {"Id": "9"}}))

    def boom(*_a, **_k):
        raise RuntimeError("bug")

    monkeypatch.setattr("qbo_mcp.tools.entities.unwrap", boom)
    result = await _call(monkeypatch, up, *TOOLS["create"])
    assert MAY_HAVE_RUN in result["error"]["message"] and result["error"]["retryable"] is False


async def test_401_on_a_write_says_to_reconnect():
    up = Upstream(_json(401, FAULT_400))
    with pytest.raises(QboError) as caught:
        await up.client().post("invoice", {"Line": []})
    err = _envelope(caught.value)
    assert err["code"] == "unauthorized" and "reconnect" in err["message"] and err["retryable"] is False
    assert len(up.requests) == 1


async def test_long_plain_text_answer_of_a_read_is_kept_whole():
    link = "https://objects.example/file?sig=" + "a" * 5000
    up = Upstream(httpx.Response(200, text=link))
    assert await up.client().get("download/5") == {"raw_response": link}


async def test_download_link_tool_returns_a_long_link_whole_through_the_server():
    from starlette.testclient import TestClient

    from qbo_mcp.__main__ import build_http_app
    from qbo_mcp.tools import explicit

    link = "https://objects.example/file?sig=" + "b" * 5000
    up = Upstream(httpx.Response(200, text=link))
    http = httpx.AsyncClient(transport=httpx.MockTransport(up))
    headers = {"Accept": "application/json, text/event-stream", "X-Qbo-Access-Token": "t", "X-Qbo-Realm-Id": "123", explicit.HEADER: "1"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "qbo_attachable_download_link", "arguments": {"attachable_id": "5"}}}
    mp = pytest.MonkeyPatch()
    mp.setattr(api_client, "_get_shared_http_client", lambda: http)
    try:
        with TestClient(build_http_app(create_mcp_server(check_grant=explicit.opened))) as client:
            r = client.post("/mcp", json=body, headers=headers)
    finally:
        mp.undo()
    assert r.status_code == 200 and link in r.text.replace("\\/", "/")
    assert up.requests[0].url.path == BASE + "download/5"
