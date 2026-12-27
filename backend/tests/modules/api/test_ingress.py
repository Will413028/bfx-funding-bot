"""The web API's ingress checks (9d-5): Host allowlist, same-origin JSON for writes, a CSP
that renders nothing on every response, and no pages.

What a regression would do: let another site's page write with the operator's identity, or
let a browser render or store an API answer.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bfx_funding_bot.core.auth import LOGIN_HEADER
from bfx_funding_bot.core.log_format import JsonFormatter
from bfx_funding_bot.modules.api import ingress
from bfx_funding_bot.modules.api.ingress import install_ingress
from tests.ingress_support import (
    ALLOWED_HOST,
    attach_ingress,
)

ORIGIN = f"https://{ALLOWED_HOST}"

@pytest.fixture
def client() -> TestClient:
    app = attach_ingress(FastAPI())

    @app.post("/api/v1/thing")
    async def thing() -> dict[str, str]:
        return {"ok": "yes"}

    @app.delete("/api/v1/thing")
    async def drop_thing() -> dict[str, str]:
        return {"dropped": "yes"}

    @app.get("/api/v1/getonly")
    async def getonly() -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    install_ingress(app)
    return TestClient(app, base_url=f"https://{ALLOWED_HOST}")


def _post(client: TestClient, path: str = "/api/v1/thing", **headers: str):
    base = {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"}
    base.update({k.replace("_", "-"): v for k, v in headers.items()})
    return client.post(path, content=b"{}", headers={k: v for k, v in base.items() if v != ""})


def test_a_same_origin_json_post_reaches_the_handler(client: TestClient) -> None:
    response = _post(client)
    assert response.status_code == 200 and response.json() == {"ok": "yes"}
    assert response.headers["content-security-policy"] == ingress.API_CSP  # an API answer
    assert response.headers["x-frame-options"] == "DENY"


def test_a_host_outside_the_allowlist_is_refused(client: TestClient) -> None:
    response = client.get("/api/v1/getonly", headers={"Host": "evil.example"})
    assert response.status_code == 400 and response.json()["detail"] == "host_not_allowed"


def test_the_probes_answer_any_host(client: TestClient) -> None:
    """bfx-deploy probes 127.0.0.1:8000 from inside the container."""
    assert client.get("/health", headers={"Host": "127.0.0.1:8000"}).status_code == 200


@pytest.mark.parametrize("headers", [
    pytest.param({"Sec_Fetch_Site": "cross-site"}, id="sec-fetch-site-cross-site"),
    pytest.param({"Sec_Fetch_Site": "same-site"}, id="sec-fetch-site-same-site"),
    pytest.param({"Origin": "https://evil.example"}, id="foreign-origin"),
    pytest.param({"Origin": f"http://{ALLOWED_HOST}"}, id="plain-http-origin"),
    pytest.param({"Origin": ""}, id="no-origin"),
])
def test_a_cross_site_post_is_refused(client: TestClient, headers: dict[str, str]) -> None:
    response = _post(client, **headers)
    assert response.status_code == 403 and response.json()["detail"] == "cross_site_refused"


@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded",
                                          "multipart/form-data; boundary=x", ""])
def test_a_post_without_json_is_refused(client: TestClient, content_type: str) -> None:
    response = _post(client, Content_Type=content_type)
    assert response.status_code == 415 and response.json()["detail"] == "json_required"


def test_api_answers_render_nothing_and_are_never_stored(client: TestClient) -> None:
    for response in (client.get("/api/v1/getonly"), _post(client), client.get("/api/v1/nope")):
        assert response.headers["content-security-policy"] == ingress.API_CSP
        assert response.headers.get_list("cache-control") == ["no-store"]


def test_an_api_handlers_own_cache_header_is_replaced() -> None:
    app = attach_ingress(FastAPI())

    @app.get("/api/v1/cached")
    async def cached() -> Any:
        from fastapi.responses import JSONResponse
        return JSONResponse({}, headers={"Cache-Control": "public, max-age=3600"})

    install_ingress(app)
    response = TestClient(app, base_url=f"https://{ALLOWED_HOST}").get("/api/v1/cached")
    assert response.headers.get_list("cache-control") == ["no-store"]


def test_a_bodiless_same_origin_delete_needs_no_content_type(client: TestClient) -> None:
    """A DELETE carries no body and so no Content-Type; the Origin check guards it."""
    response = client.delete("/api/v1/thing", headers={"Origin": ORIGIN})
    assert response.status_code == 200 and response.json() == {"dropped": "yes"}


def test_a_delete_with_a_non_json_body_is_refused(client: TestClient) -> None:
    response = client.request("DELETE", "/api/v1/thing", content=b"a=1",
                              headers={"Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded"})
    assert response.status_code == 415


def test_a_bodiless_cross_site_delete_is_refused(client: TestClient) -> None:
    assert client.delete("/api/v1/thing", headers={"Origin": "https://evil.example"}).status_code == 403


def test_there_are_no_pages(client: TestClient) -> None:
    for path in ("/", "/en/overview/"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 404 and response.headers["content-type"] == "application/json"
        assert response.headers["content-security-policy"] == ingress.API_CSP


def test_an_unknown_api_path_answers_json(client: TestClient) -> None:
    response = client.get("/api/v1/nope")
    assert response.status_code == 404 and response.json() == {"detail": "not_found"}


def test_a_known_api_path_with_another_method_answers_405(client: TestClient) -> None:
    """The fallback must not turn a wrong method on a real route into 404."""
    response = _post(client, "/api/v1/getonly")
    assert response.status_code == 405 and response.json() == {"detail": "method_not_allowed"}


# ------------------------------------------------------- security log (9j)


@pytest.mark.parametrize(("send", "status", "reason", "header", "value"), [
    pytest.param(lambda c: c.get("/api/v1/getonly", headers={"Host": "evil.example\r\nX: y",
                                                           LOGIN_HEADER: "will@github"}),
                 400, "host_not_allowed", "host", "evil.example\r\nX: y", id="host"),
    pytest.param(lambda c: _post(c, Sec_Fetch_Site="cross-site", **{LOGIN_HEADER: "will@github"}),
                 403, "cross_site_refused", "sec-fetch-site", "cross-site", id="sec-fetch-site"),
    pytest.param(lambda c: _post(c, Origin="https://evil.example", **{LOGIN_HEADER: "will@github"}),
                 403, "cross_site_refused", "origin", "https://evil.example", id="origin"),
    pytest.param(lambda c: _post(c, Content_Type="text/plain", **{LOGIN_HEADER: "will@github"}),
                 415, "json_required", "content-type", "text/plain", id="content-type"),
])
def test_each_refusal_is_logged_with_the_header_that_failed_and_the_login(
    client: TestClient, caplog: pytest.LogCaptureFixture,
    send: Callable[[TestClient], Any], status: int, reason: str, header: str, value: str,
) -> None:
    with caplog.at_level(logging.WARNING, logger="bfx.security"):
        response = send(client)

    assert response.status_code == status
    [record] = [r for r in caplog.records if r.name == "bfx.security"]
    assert (record.event, record.reason, record.status) == ("request_rejected", reason, status)
    assert (record.header, record.value, record.login) == (header, value, "will@github")
    line = JsonFormatter("webapi").format(record)
    assert line.splitlines() == [line]


def test_an_accepted_request_logs_no_refusal(
    client: TestClient, caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="bfx.security"):
        assert _post(client).status_code == 200

    assert [r for r in caplog.records if r.name == "bfx.security"] == []
