import os
import subprocess
import sys
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from app.core.config import Settings, settings
from app.core.ratelimit import get_client_ip, limiter
from app.db.base import Base
from app.db.session import get_session
from app.main import app

TOKEN = "probe-token-that-must-not-be-echoed"
PROXY = "172.30.52.2"
UNLISTED_PRIVACY = {"cache-control": "no-store, private", "x-robots-tag": "noindex, noarchive"}


engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


def override_session() -> Generator[Session]:
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(autouse=True)
def database() -> Generator[None]:
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    app.dependency_overrides[get_session] = override_session
    yield
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(limiter, "trusted_proxy", PROXY)


@pytest.fixture
def limits(monkeypatch: pytest.MonkeyPatch) -> None:
    limiter.enabled = True
    monkeypatch.setattr(settings, "rate_limit_default", "3/minute")
    monkeypatch.setattr(settings, "rate_limit_shared", "2/minute")


def visitor(host: str = "8.8.8.8", **headers: str) -> TestClient:
    return TestClient(app, client=(host, 50000), headers=headers)


def request_from(host: str | None, **headers: str) -> Request:
    return Request(
        {
            "type": "http",
            "client": (host, 1) if host else None,
            "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
        }
    )


def test_public_routes_share_one_bounded_bucket(limits: None) -> None:
    client = visitor()
    assert client.get("/api/public/trips").status_code == 200
    assert client.get("/api/public/trips/no-trip").status_code == 404
    assert client.get("/api/public/trips/other/files/f1").status_code == 404
    limited = client.get("/api/public/trips/no-trip/navigation/n1")
    assert limited.status_code == 429
    assert limited.json() == {
        "detail": "Too many requests",
        "errors": [{"code": "rate_limited", "params": {}, "path": []}],
    }
    assert limited.headers["cache-control"] == "no-store"
    assert int(limited.headers["retry-after"]) >= 1


def test_shared_link_probes_are_throttled_together_without_echoing_the_token(limits: None) -> None:
    client = visitor()
    assert client.get(f"/api/shared/{TOKEN}").status_code == 404
    assert client.get("/api/shared/another-token/files/f1").status_code == 404
    limited = client.get(f"/api/shared/{TOKEN}/files/f1")
    assert limited.status_code == 429
    assert TOKEN not in limited.text
    assert TOKEN not in str(limited.headers)
    for header, value in UNLISTED_PRIVACY.items():
        assert limited.headers[header] == value
    assert limited.headers["referrer-policy"] == "no-referrer"
    assert int(limited.headers["retry-after"]) >= 1
    # The stricter unlisted bucket is separate from the public one.
    assert client.get("/api/public/trips").status_code == 200


def test_clients_are_counted_separately_by_trusted_proxy_address(limits: None) -> None:
    first = visitor(PROXY, **{"X-Real-IP": "93.184.216.1"})
    second = visitor(PROXY, **{"X-Real-IP": "93.184.216.2"})
    assert [first.get("/api/shared/a").status_code for _ in range(3)] == [404, 404, 429]
    assert second.get("/api/shared/a").status_code == 404


@pytest.mark.parametrize("peer", ["8.8.8.8", "172.30.52.3", "10.0.0.2", "127.0.0.1"])
def test_another_peer_cannot_choose_its_own_bucket(limits: None, peer: str) -> None:
    statuses = [visitor(peer, **{"X-Real-IP": f"93.184.216.{n}"}).get("/api/shared/a").status_code for n in range(3)]
    assert statuses == [404, 404, 429]


def test_owner_routes_are_not_limited(limits: None) -> None:
    client = visitor()
    assert all(client.get("/api/health").status_code in {200, 503} for _ in range(10))


def test_disabled_limiter_never_throttles(limits: None) -> None:
    limiter.enabled = False
    client = visitor()
    assert all(client.get("/api/shared/a").status_code == 404 for _ in range(10))


@pytest.mark.parametrize("peer", [PROXY, f"::ffff:{PROXY}"])
def test_client_ip_from_trusted_proxy_header(peer: str) -> None:
    assert get_client_ip(request_from(peer, **{"X-Real-IP": "93.184.216.9"})) == "93.184.216.9"
    assert get_client_ip(request_from(peer, **{"X-Real-IP": " 93.184.216.9 "})) == "93.184.216.9"


@pytest.mark.parametrize("peer", ["8.8.8.8", "172.30.52.3", "127.0.0.1"])
def test_client_ip_ignores_the_header_from_any_other_peer(peer: str) -> None:
    assert get_client_ip(request_from(peer, **{"X-Real-IP": "93.184.216.9"})) == peer


@pytest.mark.parametrize(
    "value", ["", "not an address", "93.184.216.9, 93.184.216.10", "93.184.216.9:443", "fe80::1%eth0"]
)
def test_client_ip_falls_back_to_the_peer_for_a_malformed_header(value: str) -> None:
    assert get_client_ip(request_from(PROXY, **{"X-Real-IP": value})) == PROXY


def test_client_ip_falls_back_to_the_peer_for_a_missing_or_repeated_header() -> None:
    assert get_client_ip(request_from(PROXY)) == PROXY
    repeated = Request(
        {
            "type": "http",
            "client": (PROXY, 1),
            "headers": [(b"x-real-ip", b"93.184.216.9"), (b"x-real-ip", b"93.184.216.9")],
        }
    )
    assert get_client_ip(repeated) == PROXY


def test_an_empty_setting_keys_on_the_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(limiter, "trusted_proxy", "")
    assert get_client_ip(request_from(PROXY, **{"X-Real-IP": "93.184.216.9"})) == PROXY


def test_every_limiter_trusts_the_configured_proxy() -> None:
    # The limiters are built at import, so a fresh process shows what a configured deployment gets.
    script = (
        "from app.core.ratelimit import limiter\n"
        "from app.routers.live_location import ingestion_limiter\n"
        "from app.routers.routes import track_import_limiter\n"
        "print(limiter.trusted_proxy, ingestion_limiter.trusted_proxy, track_import_limiter.trusted_proxy)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).parents[2],
        env={**os.environ, "TRAVEL_RATE_LIMIT_TRUSTED_PROXY_IP": PROXY},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.split() == [PROXY] * 3


def test_client_ip_is_never_empty() -> None:
    assert get_client_ip(request_from(None)) == "unknown"
    assert get_client_ip(request_from("testclient")) == "testclient"


def test_client_ip_groups_an_ipv6_subscriber_prefix() -> None:
    first = get_client_ip(request_from(PROXY, **{"X-Real-IP": "2001:db8:1:2::1"}))
    second = get_client_ip(request_from(PROXY, **{"X-Real-IP": "2001:db8:1:2:aaaa::9"}))
    assert first == second == "2001:db8:1:2::"
    assert get_client_ip(request_from("2001:db8:5:6::7")) == "2001:db8:5:6::"
    assert get_client_ip(request_from("::ffff:93.184.216.9")) == "93.184.216.9"
    assert get_client_ip(request_from(PROXY, **{"X-Real-IP": "::ffff:93.184.216.9"})) == "93.184.216.9"


@pytest.mark.parametrize(
    ("configured", "stored"),
    [
        ("", ""),
        (PROXY, PROXY),
        (f"::ffff:{PROXY}", PROXY),
        ("FD00:0:0::2", "fd00::2"),
        (f"  {PROXY}\t\n", PROXY),
        (f" ::ffff:{PROXY} ", PROXY),
        (" ", ""),
        (" \t\n", ""),
    ],
)
def test_settings_accept_a_private_proxy_address(configured: str, stored: str) -> None:
    assert Settings(rate_limit_trusted_proxy_ip=configured).rate_limit_trusted_proxy_ip == stored


@pytest.mark.parametrize(
    "value",
    [
        "8.8.8.8",
        "caddy",
        "172.30.52.0/24",
        f"{PROXY} 172.30.52.3",
        "127.0.0.1",
        "::1",
        "0.0.0.0",
        "::",
        "fe80::1%eth0",
        f"::ffff:{PROXY}%eth0",
        " 8.8.8.8 ",
        " 127.0.0.1 ",
        " 0.0.0.0 ",
        f" ::ffff:{PROXY}%eth0 ",
        f"{PROXY}%",
    ],
)
def test_settings_reject_a_proxy_address_that_is_not_one_private_address(value: str) -> None:
    with pytest.raises(ValidationError, match="rate_limit_trusted_proxy_ip"):
        Settings(rate_limit_trusted_proxy_ip=value)


def test_settings_read_the_proxy_address_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRAVEL_RATE_LIMIT_TRUSTED_PROXY_IP", PROXY)
    assert Settings().rate_limit_trusted_proxy_ip == PROXY


@pytest.mark.parametrize("field", ["rate_limit_default", "rate_limit_shared"])
def test_settings_reject_an_unparsable_limit(field: str) -> None:
    with pytest.raises(ValidationError):
        Settings(**{field: "often"})
    assert Settings(**{field: "30/minute;300/hour"})


def test_collection_and_trip_links_share_the_same_probe_bucket(limits: None) -> None:
    client = visitor()
    assert client.get("/api/shared/unknown-token").status_code == 404
    assert client.get("/api/shared/other-token/trips/missing").status_code == 404
    response = client.get("/api/shared/third-token/trips/missing/files/file")
    assert response.status_code == 429
    assert response.headers["cache-control"] == "no-store, private"
    assert response.headers["x-ratelimit-remaining"] == "0"
    assert "third-token" not in response.text
