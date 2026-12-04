"""The request scheme comes from X-Forwarded-Proto, but only from the trusted proxy."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from app.core.config import settings
from app.core.forwarded_proto import ForwardedProtoMiddleware
from app.main import app
from app.mcp import create_mcp_http_app, mount_mcp

PROXY = "172.30.52.2"
HTTPS = [("X-Forwarded-Proto", "https")]


def _seen_by_app(headers, *, peer=PROXY, trusted_proxy=PROXY, url="http://localhost"):
    async def echo(scope, receive, send):
        request = Request(scope)
        seen = {"scheme": scope["scheme"], "client": scope["client"][0], "host": request.url.netloc}
        await JSONResponse(seen)(scope, receive, send)

    wrapped = ForwardedProtoMiddleware(echo, trusted_proxy=trusted_proxy)
    return TestClient(wrapped, base_url=url, client=(peer, 1)).get("/", headers=headers).json()


@pytest.mark.parametrize("peer", [PROXY, f"::ffff:{PROXY}"])
def test_trusted_proxy_sets_only_the_scheme(peer: str) -> None:
    headers = [*HTTPS, ("X-Forwarded-For", "1.1.1.1"), ("X-Real-IP", "1.1.1.1"), ("X-Forwarded-Host", "evil.test")]
    assert _seen_by_app(headers, peer=peer) == {"scheme": "https", "client": peer, "host": "localhost"}


def test_trusted_proxy_can_report_plain_http() -> None:
    assert _seen_by_app([("X-Forwarded-Proto", "http")], url="https://localhost")["scheme"] == "http"


@pytest.mark.parametrize("peer", ["172.30.52.3", "172.30.52.130", "127.0.0.1", "8.8.8.8", "testclient"])
def test_another_peer_cannot_choose_the_scheme(peer: str) -> None:
    assert _seen_by_app(HTTPS, peer=peer)["scheme"] == "http"
    assert _seen_by_app([("X-Forwarded-Proto", "http")], peer=peer, url="https://localhost")["scheme"] == "https"


@pytest.mark.parametrize("peer", [PROXY, "127.0.0.1", ""])
def test_empty_setting_trusts_nobody(peer: str) -> None:
    assert _seen_by_app(HTTPS, peer=peer, trusted_proxy="")["scheme"] == "http"


@pytest.mark.parametrize(
    "values",
    [(), ("https", "https"), ("https", "http"), ("https, http",), ("HTTPS",), ("wss",), ("javascript",), ("",)],
)
def test_proxy_must_send_exactly_one_known_scheme(values: tuple[str, ...]) -> None:
    assert _seen_by_app([("X-Forwarded-Proto", value) for value in values])["scheme"] == "http"


def _proxied_client(application: FastAPI, peer: str) -> TestClient:
    return TestClient(application, base_url="http://localhost", client=(peer, 1), headers=dict(HTTPS))


@pytest.mark.parametrize(("peer", "scheme"), [(PROXY, "https"), ("172.30.52.130", "http")])
def test_the_application_redirects_with_the_scheme_the_proxy_reports(
    monkeypatch: pytest.MonkeyPatch, peer: str, scheme: str
) -> None:
    entry = next(item for item in app.user_middleware if item.cls is ForwardedProtoMiddleware)
    monkeypatch.setitem(entry.kwargs, "trusted_proxy", PROXY)
    monkeypatch.setattr(app, "middleware_stack", None)  # rebuilt with the setting above

    redirect = _proxied_client(app, peer).get(
        "/api/health/", headers={"X-Forwarded-Host": "evil.test"}, follow_redirects=False
    )

    assert redirect.status_code == 307
    assert redirect.headers["location"] == f"{scheme}://localhost/api/health"


def test_the_application_is_built_with_the_configured_proxy() -> None:
    # The middleware is registered at import, so a fresh process shows what a configured deployment gets.
    script = (
        "from app.core.forwarded_proto import ForwardedProtoMiddleware\n"
        "from app.main import app\n"
        "print(next(m for m in app.user_middleware if m.cls is ForwardedProtoMiddleware).kwargs['trusted_proxy'])\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).parents[2],
        env={**os.environ, "TRAVEL_RATE_LIMIT_TRUSTED_PROXY_IP": PROXY},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == PROXY


@pytest.mark.parametrize(("peer", "scheme"), [(PROXY, "https"), ("172.30.52.130", "http")])
def test_the_mcp_mount_redirects_with_the_scheme_the_proxy_reports(
    monkeypatch: pytest.MonkeyPatch, peer: str, scheme: str
) -> None:
    monkeypatch.setattr(settings, "oidc_issuer_url", "https://identity.example.test/realms/travel")
    monkeypatch.setattr(settings, "mcp_resource_url", "https://travel.example.test/mcp/")
    server, mcp_app = create_mcp_http_app()
    application = FastAPI()
    mount_mcp(application, server, mcp_app)
    application.add_middleware(ForwardedProtoMiddleware, trusted_proxy=PROXY)

    redirect = _proxied_client(application, peer).get("/mcp", follow_redirects=False)

    assert redirect.status_code == 307
    assert redirect.headers["location"] == f"{scheme}://localhost/mcp/"


def test_a_mounted_app_and_generated_urls_use_the_forwarded_scheme() -> None:
    mounted = FastAPI()

    @mounted.get("/item", name="item")
    def item(request: Request) -> str:
        return str(request.url_for("item"))

    outer = FastAPI()
    outer.mount("/sub", mounted)
    outer.add_middleware(ForwardedProtoMiddleware, trusted_proxy=PROXY)
    client = _proxied_client(outer, PROXY)

    redirect = client.get("/sub/item/", follow_redirects=False)

    assert redirect.headers["location"] == "https://localhost/sub/item"
    assert client.get("/sub/item").json() == "https://localhost/sub/item"
