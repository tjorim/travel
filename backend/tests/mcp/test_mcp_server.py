import asyncio
import base64
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server import http as fastmcp_http
from fastmcp.server.auth.providers.jwt import RSAKeyPair
from fastmcp.tools.base import Tool
from fastmcp.utilities.json_schema import dereference_refs
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware
from pydantic import ValidationError
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as app_main
from app import schemas
from app.core.authlimit import failed_authentication
from app.core.config import Settings, settings
from app.core.ratelimit import limiter
from app.db.base import Base
from app.mcp import (
    MCP_TOOL_CAPABILITIES,
    BatchCreate,
    OutageAwareJWTVerifier,
    ResponseValidationError,
    ToolFailureMiddleware,
    TravelMcpBackend,
    _unauthorized_reason,
    create_mcp_http_app,
    create_mcp_server,
    mcp_http_enabled,
    mount_mcp,
)
from app.mcp import core as mcp_core
from app.mcp.core import BinaryUpload
from app.mcp.server import MCP_MAX_REQUEST_BODY_BYTES, TravelStreamableHTTPSessionManager
from app.models import (
    AuditEvent,
    AuditEventKind,
    DocumentAsset,
    DocumentKind,
    ObjectState,
    OwnerActivityEvent,
    StoredObject,
    TravelUpdate,
    Trip,
    Visibility,
)
from app.services import trips as trips_service
from app.services.storage import LocalObjectStorage
from app.services.task_alerts import process_due_task_alerts

engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


@event.listens_for(engine, "connect")
def enable_foreign_keys(dbapi_connection: object, _: object) -> None:
    dbapi_connection.execute("PRAGMA foreign_keys=ON")


def setup_function() -> None:
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> TravelMcpBackend:
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "mcp_development_subject", "owner-1")
    return TravelMcpBackend(TestingSessionLocal)


def test_owner_tools_use_application_validation_and_audit_each_result(backend: TravelMcpBackend) -> None:
    trip = backend.create_trip(schemas.TripCreate(title="Exampleland 2054", summary="Private"))

    with pytest.raises(ValueError, match="confirm=true"):
        backend.delete_trip(trip["id"])

    with TestingSessionLocal() as session:
        events = list(session.scalars(select(OwnerActivityEvent).order_by(OwnerActivityEvent.occurred_at)))
        assert [(event.action, event.result) for event in events] == [
            ("trip.create", "succeeded"),
            ("trip.delete", "rejected"),
        ]
        assert events[-1].owner_subject == "owner-1"
        assert events[-1].resource_id == trip["id"]
        assert "payload" not in events[-1].details


def test_delete_trip_retains_success_and_rejection_audits(backend: TravelMcpBackend) -> None:
    trip_id = backend.create_trip(schemas.TripCreate(title="Disposable"))["id"]

    assert backend.delete_trip(trip_id, confirm=True) == {"status": "deleted"}
    with pytest.raises(ValueError, match="Trip not found"):
        backend.delete_trip(trip_id, confirm=True)

    with TestingSessionLocal() as session:
        assert session.get(Trip, trip_id) is None
        events = list(
            session.scalars(
                select(OwnerActivityEvent)
                .where(OwnerActivityEvent.action == "trip.delete")
                .order_by(OwnerActivityEvent.occurred_at, OwnerActivityEvent.id)
            )
        )
        assert sorted((event.result, event.trip_id) for event in events) == [
            ("rejected", trip_id),
            ("succeeded", trip_id),
        ]


def test_committed_delete_is_reported_successful_if_audit_write_fails(
    backend: TravelMcpBackend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trip_id = backend.create_trip(schemas.TripCreate(title="Disposable"))["id"]

    def fail_audit(*_: object, **__: object) -> None:
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(backend, "_audit", fail_audit)
    assert backend.delete_trip(trip_id, confirm=True) == {"status": "deleted"}
    with pytest.raises(ValueError, match="Trip not found"):
        backend.delete_trip(trip_id, confirm=True)
    with TestingSessionLocal() as session:
        assert session.get(Trip, trip_id) is None


def test_mcp_cannot_cross_owner_boundary(backend: TravelMcpBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    trip = backend.create_trip(schemas.TripCreate(title="Exampleland 2054"))
    monkeypatch.setattr(settings, "mcp_development_subject", "owner-2")

    with pytest.raises(ValueError, match="Trip not found"):
        backend.get_trip(trip["id"])

    with TestingSessionLocal() as session:
        rejected = session.scalar(
            select(OwnerActivityEvent).where(
                OwnerActivityEvent.owner_subject == "owner-2", OwnerActivityEvent.action == "trip.get"
            )
        )
        assert rejected is not None
        assert rejected.result == "rejected"


def _registered_tools(server: FastMCP) -> dict[str, Tool]:
    """The full catalogue, including the tools only reachable through search_tools and call_tool."""

    async def catalogue() -> dict[str, Tool]:
        tools = {name: await server.get_tool(name) for name in MCP_TOOL_CAPABILITIES}
        return {name: tool for name, tool in tools.items() if tool is not None}

    return asyncio.run(catalogue())


def test_registered_tools_cover_owner_resource_families(backend: TravelMcpBackend) -> None:
    registered = set(_registered_tools(create_mcp_server(TestingSessionLocal)))
    assert {
        "create_trip",
        "save_location",
        "save_area",
        "create_visit",
        "create_travel_update",
        "create_stay",
        "get_stay",
        "update_travel_update",
        "delete_travel_update",
        "set_visibility",
        "update_location",
        "create_route",
        "get_route",
        "upload_document",
        "get_document",
        "upload_media",
        "get_media",
        "create_media_derivative",
        "preview_public_projection",
        "preview_public_navigation",
        "inspect_public_preview_file",
        "activate_share_link",
        "preview_share_navigation",
        "inspect_share_preview_file",
    } <= registered
    assert not any("sql" in tool or "filesystem" in tool or "http" in tool for tool in registered)


def test_fastmcp_invokes_a_typed_tool_against_the_real_owner_handler(backend: TravelMcpBackend) -> None:
    async def create_through_protocol() -> object:
        return await create_mcp_server(TestingSessionLocal).call_tool(
            "create_trip", {"payload": {"title": "Protocol trip"}}
        )

    result = asyncio.run(create_through_protocol())
    assert not result.is_error
    assert result.structured_content["title"] == "Protocol trip"
    assert result.structured_content["owner_subject"] == "owner-1"


def test_mcp_can_schedule_and_read_a_task_alert(backend: TravelMcpBackend) -> None:
    trip_id = backend.create_trip(schemas.TripCreate(title="Exampleland 2054"))["id"]
    task = backend.create_trip_task(
        trip_id,
        schemas.TripTaskCreate(
            title="Check train tickets",
            remind_at=datetime(2054, 11, 1, 8, tzinfo=UTC),
        ),
    )
    with TestingSessionLocal() as session:
        assert process_due_task_alerts(session, datetime(2054, 11, 1, 9, tzinfo=UTC)) == 1
    alerts = backend.list_task_alerts(trip_id)
    assert len(alerts) == 1
    assert alerts[0]["task_id"] == task["id"]
    assert backend.mark_task_alert_read(trip_id, alerts[0]["id"])["read_at"] is not None


def test_mcp_share_activation_and_rotation_return_complete_visitor_urls(
    backend: TravelMcpBackend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "public_app_url", "https://travel.example.test/")
    trip = backend.create_trip(schemas.TripCreate(title="Shareable"))
    link = backend.create_share_link(trip["id"], schemas.ShareLinkCreate(label="Family"), confirm=True)

    activated = backend.activate_share_link(trip["id"], link["id"], schemas.ShareLinkActivateRequest(), confirm=True)
    assert activated["share_url"] == f"https://travel.example.test/share/{activated['token']}"

    rotated = backend.rotate_share_link(trip["id"], link["id"], schemas.ShareLinkActivateRequest(), confirm=True)
    assert rotated["share_url"] == f"https://travel.example.test/share/{rotated['token']}"


@pytest.mark.parametrize("lifecycle", ["draft", "active", "revoked", "rotated"])
def test_mcp_share_metadata_never_returns_capabilities(backend: TravelMcpBackend, lifecycle: str) -> None:
    from app.services.sharing import publication as publication_service

    trip_id = backend.create_trip(schemas.TripCreate(title="Share metadata"))["id"]
    created = backend.create_share_link(trip_id, schemas.ShareLinkCreate(label="Family"), confirm=True)
    link_id = created["id"]
    responses = [created]
    tokens = []
    if lifecycle != "draft":
        activated = backend.activate_share_link(trip_id, link_id, schemas.ShareLinkActivateRequest(), confirm=True)
        tokens.append(activated["token"])
    if lifecycle == "revoked":
        responses.append(backend.revoke_share_link(trip_id, link_id, confirm=True))
    if lifecycle == "rotated":
        rotated = backend.rotate_share_link(trip_id, link_id, schemas.ShareLinkActivateRequest(), confirm=True)
        assert rotated["token"] != tokens[0]
        tokens.append(rotated["token"])
        responses.append(backend.get_share_link(trip_id, link_id))
        link_id = rotated["id"]

    responses.extend(backend.list_share_links(trip_id))
    responses.append(backend.get_share_link(trip_id, link_id))
    if lifecycle != "revoked":
        responses.append(
            backend.update_share_link(trip_id, link_id, schemas.ShareLinkUpdate(label="Friends"), confirm=True)
        )
    assert all(response["id"] and response["scope"] is not None for response in responses)
    responses.append(backend.get_trip_overview(trip_id))
    responses.append(backend.preview_share_link(trip_id, link_id))

    def assert_no_capabilities(value: object) -> None:
        if isinstance(value, dict):
            assert "token" not in value
            assert "share_url" not in value
            for nested in value.values():
                assert_no_capabilities(nested)
        elif isinstance(value, list):
            for nested in value:
                assert_no_capabilities(nested)

    assert_no_capabilities(responses)
    serialized = json.dumps(responses)
    assert all(token not in serialized for token in tokens)

    # The same owner REST handler/model still supplies the PWA's reusable URL secret.
    with TestingSessionLocal() as session:
        rest_links = [
            schemas.ShareLinkResponse.model_validate(link).model_dump()
            for link in publication_service.list_share_links(session, "owner-1", trip_id)
        ]
    assert all("token" in link for link in rest_links)
    if lifecycle in {"active", "rotated"}:
        assert next(link for link in rest_links if link["id"] == link_id)["token"] == tokens[-1]


def test_mcp_revokes_an_active_share_link(backend: TravelMcpBackend) -> None:
    trip = backend.create_trip(schemas.TripCreate(title="Shareable"))
    link = backend.create_share_link(trip["id"], schemas.ShareLinkCreate(label="Family"), confirm=True)
    backend.activate_share_link(trip["id"], link["id"], schemas.ShareLinkActivateRequest(), confirm=True)

    revoked = backend.revoke_share_link(trip["id"], link["id"], reason="Sent to the wrong person", confirm=True)

    assert revoked["state"] == "revoked"


def test_mcp_preview_file_and_derivative_tools_reach_their_handlers(backend: TravelMcpBackend) -> None:
    trip = backend.create_trip(schemas.TripCreate(title="Previews"))
    link = backend.create_share_link(trip["id"], schemas.ShareLinkCreate(label="Family"), confirm=True)

    # A signature mismatch would surface as a TypeError; reaching the handler is a clean "not found" refusal.
    with pytest.raises(ValueError, match="File not found"):
        backend.inspect_public_preview_file(trip["id"], "missing")
    with pytest.raises(ValueError, match="File not found"):
        backend.inspect_share_preview_file(trip["id"], link["id"], "missing")
    with pytest.raises(ValueError, match="not found"):
        backend.create_media_derivative(trip["id"], "missing", schemas.MediaDerivativeCreate())


def test_http_mcp_factory_requires_oidc_and_builds_a_stateless_app(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "mcp_resource_url", None)
    monkeypatch.setattr(settings, "oidc_issuer_url", None)
    assert not mcp_http_enabled()
    with pytest.raises(RuntimeError, match="MCP HTTP requires"):
        create_mcp_http_app(TestingSessionLocal)

    monkeypatch.setattr(settings, "mcp_resource_url", "https://mcp.example.test/mcp/")
    monkeypatch.setattr(settings, "oidc_issuer_url", "https://identity.example.test/realms/travel")
    assert mcp_http_enabled()
    server, http_app = create_mcp_http_app(TestingSessionLocal)
    assert server.name == "travel"
    assert http_app is not None


def test_http_mcp_logs_why_a_request_was_refused_without_the_token(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "mcp_resource_url", "https://mcp.example.test/mcp/")
    monkeypatch.setattr(settings, "oidc_issuer_url", "https://identity.example.test/realms/travel")
    _, http_app = create_mcp_http_app(TestingSessionLocal)
    client = TestClient(http_app)
    with caplog.at_level(logging.WARNING, logger="app.mcp_server"):
        assert client.post("/", json={}).status_code == 401
        assert client.post("/", json={}, headers={"Authorization": "Basic SECRET-CREDENTIAL"}).status_code == 401
    assert "MCP POST / rejected with 401: no Authorization header" in caplog.text
    assert "rejected with 401: Authorization header is not a Bearer token" in caplog.text
    assert "SECRET-CREDENTIAL" not in caplog.text


ISSUER = "https://identity.example.test/realms/travel"
MCP_URL = "https://travel.example.test/mcp/"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
WHOAMI_CALL = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "whoami", "arguments": {}}}


@pytest.fixture
def mcp_resource(monkeypatch: pytest.MonkeyPatch) -> tuple[FastAPI, RSAKeyPair]:
    """The production mount: Keycloak-verified MCP below ``/mcp`` of the real FastAPI app shape."""
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "oidc_audience", "travel-api")
    monkeypatch.setattr(settings, "oidc_issuer_url", ISSUER)
    monkeypatch.setattr(settings, "mcp_resource_url", MCP_URL)
    server, http_app = create_mcp_http_app(TestingSessionLocal)
    pair = RSAKeyPair.generate()
    # Only the key lookup is replaced; issuer, audience, expiry and scope checks are the production verifier's.
    server.auth.token_verifier.public_key = pair.public_key
    application = FastAPI(lifespan=http_app.lifespan)
    application.state.mcp_server = server
    mount_mcp(application, server, http_app)
    return application, pair


def _bearer(pair: RSAKeyPair, **claims: object) -> dict[str, str]:
    options = {"subject": "owner-9", "issuer": ISSUER, "audience": MCP_URL, "scopes": ["openid"]} | claims
    return {"Authorization": f"Bearer {pair.create_token(**options)}", **MCP_HEADERS}


def test_mcp_publishes_its_canonical_resource_and_keycloak_as_the_authorization_server(
    mcp_resource: tuple[FastAPI, RSAKeyPair],
) -> None:
    application, _ = mcp_resource
    with TestClient(application, base_url="https://travel.example.test") as client:
        metadata = client.get("/.well-known/oauth-protected-resource/mcp/", follow_redirects=False)
        # A proxy that strips the trailing slash, or a client deriving the path from /mcp, gets the same document.
        stripped = client.get("/.well-known/oauth-protected-resource/mcp", follow_redirects=False)
        challenge = client.post("/mcp", json=WHOAMI_CALL, headers=MCP_HEADERS, follow_redirects=True)

    assert metadata.status_code == stripped.status_code == 200
    assert metadata.json() == stripped.json()
    assert metadata.json()["resource"] == MCP_URL
    assert metadata.json()["authorization_servers"] == [ISSUER]
    assert challenge.status_code == 401
    assert (
        'resource_metadata="https://travel.example.test/.well-known/oauth-protected-resource/mcp/"'
        in challenge.headers["www-authenticate"]
    )


def test_mcp_tool_call_with_the_dedicated_audience_acts_as_the_token_subject(
    mcp_resource: tuple[FastAPI, RSAKeyPair],
) -> None:
    application, pair = mcp_resource
    with TestClient(application, base_url="https://travel.example.test") as client:
        called = client.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(pair))
        # Keycloak may list several audiences; the MCP resource being one of them is enough.
        listed = client.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(pair, audience=["account", MCP_URL]))

    assert called.status_code == listed.status_code == 200
    assert '"subject":"owner-9"' in called.text.replace('\\"', '"').replace(" ", "")


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param({"audience": "travel-api"}, id="api-audience-only"),
        pytest.param({"audience": "https://worktime.example.test/mcp/"}, id="another-mcp-resource"),
        pytest.param({"audience": MCP_URL.rstrip("/")}, id="resource-without-trailing-slash"),
        pytest.param({"audience": ["travel-api", "account"]}, id="audience-list-without-mcp"),
        pytest.param({"audience": None}, id="no-audience"),
        pytest.param({"issuer": "https://identity.example.test/realms/other"}, id="wrong-issuer"),
        pytest.param({"expires_in_seconds": -60}, id="expired"),
        pytest.param({"scopes": ["profile"]}, id="missing-openid-scope"),
    ],
)
def test_mcp_rejects_signed_tokens_that_are_not_for_this_resource(
    mcp_resource: tuple[FastAPI, RSAKeyPair], claims: dict[str, object]
) -> None:
    application, pair = mcp_resource
    with TestClient(application, base_url="https://travel.example.test") as client:
        refused = client.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(pair, **claims))

    assert refused.status_code == 401
    assert "owner-9" not in refused.text


def test_mcp_rejects_a_token_signed_by_another_key(mcp_resource: tuple[FastAPI, RSAKeyPair]) -> None:
    application, _ = mcp_resource
    with TestClient(application, base_url="https://travel.example.test") as client:
        refused = client.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(RSAKeyPair.generate()))

    assert refused.status_code == 401


def _result(response: httpx2.Response) -> dict[str, Any]:
    """The JSON-RPC message of a tool-call response, whether it came as plain JSON or as one SSE event."""
    text = response.text
    data = next((line[6:] for line in text.splitlines() if line.startswith("data: ")), text)
    return json.loads(data)


def _call(name: str, arguments: dict[str, Any], request_id: int = 1) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def test_mcp_http_stores_a_base64_upload_that_fits_the_request_limit(
    mcp_resource: tuple[FastAPI, RSAKeyPair], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(mcp_core, "get_storage", lambda: LocalObjectStorage(root=str(tmp_path)))
    application, pair = mcp_resource
    data = b"synthetic booking confirmation" * 90_000  # about 2.6 MiB, 3.5 MiB once encoded
    upload = {"filename": "big.txt", "content_type": "text/plain", "data_base64": base64.b64encode(data).decode()}
    with TestClient(application, base_url="https://travel.example.test") as client:
        headers = _bearer(pair)
        trip = _result(client.post("/mcp/", json=_call("create_trip", {"payload": {"title": "Big"}}), headers=headers))
        trip_id = trip["result"]["structuredContent"]["id"]
        stored = client.post(
            "/mcp/",
            json=_call(
                "upload_document", {"trip_id": trip_id, "title": "Big", "document_kind": "other", "file": upload}
            ),
            headers=headers,
        )

    assert stored.status_code == 200
    assert not _result(stored)["result"].get("isError"), stored.text[:300]
    with TestingSessionLocal() as session:
        [document] = session.scalars(select(DocumentAsset))
        assert document.title == "Big"
    assert any(path.is_file() for path in tmp_path.rglob("*"))


def test_mcp_http_refuses_an_oversized_declared_body_before_reading_or_authenticating_it(
    mcp_resource: tuple[FastAPI, RSAKeyPair],
) -> None:
    application, _ = mcp_resource
    body = b"x" * (MCP_MAX_REQUEST_BODY_BYTES + 1)
    with TestClient(application, base_url="https://travel.example.test") as client:
        refused = client.post("/mcp/", content=body, headers=MCP_HEADERS)

    # 413, not the 401 an unauthenticated request would otherwise get: nothing was read or verified.
    assert refused.status_code == 413
    assert refused.json()["errors"] == [
        {"code": "mcp_request_too_large", "params": {"limit": MCP_MAX_REQUEST_BODY_BYTES}, "path": []}
    ]
    assert "multipart" in refused.json()["detail"]


def test_mcp_http_refuses_an_oversized_streamed_body_as_it_arrives(mcp_resource: tuple[FastAPI, RSAKeyPair]) -> None:
    application, pair = mcp_resource
    chunk = b"x" * (1024 * 1024)

    def chunks(total: int):  # no Content-Length, so only the transport's own counting can stop it
        for _ in range(total // len(chunk)):
            yield chunk
        yield b"x" * (total % len(chunk))

    with TestClient(application, base_url="https://travel.example.test") as client:
        # The SDK's own limit is what stops this one: it must be the raised one, not its 4 MiB default, in both directions.
        within = client.post("/mcp/", content=chunks(MCP_MAX_REQUEST_BODY_BYTES), headers=_bearer(pair))
        over = client.post("/mcp/", content=chunks(MCP_MAX_REQUEST_BODY_BYTES + 1), headers=_bearer(pair))

    assert within.status_code != 413  # read in full, then refused as something other than a JSON-RPC message
    assert over.status_code == 413


def test_mcp_http_accepts_a_declared_body_up_to_the_request_limit(mcp_resource: tuple[FastAPI, RSAKeyPair]) -> None:
    application, pair = mcp_resource
    with TestClient(application, base_url="https://travel.example.test") as client:
        headers = _bearer(pair)
        within = client.post("/mcp/", content=b"x" * MCP_MAX_REQUEST_BODY_BYTES, headers=headers)
        over = client.post("/mcp/", content=b"x" * (MCP_MAX_REQUEST_BODY_BYTES + 1), headers=headers)

    # The body passed both limits and failed only as a JSON-RPC message; one byte more is the 413 of ``RequestBodyCap``.
    assert within.status_code != 413
    assert over.status_code == 413
    assert over.json()["errors"][0]["code"] == "mcp_request_too_large"


def test_the_session_manager_applies_the_request_limit_instead_of_the_sdk_default() -> None:
    # FastMCP builds its session manager without ``max_request_body_size``; if an upgrade renames what we override,
    # or stops building it by the name ``app.mcp.server`` replaces, the SDK's 4 MiB default returns and this fails.
    assert MCP_MAX_REQUEST_BODY_BYTES > DEFAULT_MAX_REQUEST_BODY_SIZE
    assert fastmcp_http.FastMCPStreamableHTTPSessionManager is TravelStreamableHTTPSessionManager
    manager = TravelStreamableHTTPSessionManager(app=FastMCP("limits")._mcp_server)
    assert manager.max_request_body_size == MCP_MAX_REQUEST_BODY_BYTES
    assert isinstance(manager.asgi_app, RequestBodyLimitMiddleware)
    assert manager.asgi_app.max_body_size == MCP_MAX_REQUEST_BODY_BYTES


def test_the_upload_schema_states_the_request_limit() -> None:
    description = BinaryUpload.model_json_schema()["properties"]["data_base64"]["description"]
    assert f"{MCP_MAX_REQUEST_BODY_BYTES // 1024 // 1024} MiB" in description


MCP_LIMIT = 3


@pytest.fixture
def mcp_limited(
    mcp_resource: tuple[FastAPI, RSAKeyPair], monkeypatch: pytest.MonkeyPatch
) -> tuple[FastAPI, RSAKeyPair]:
    failed_authentication.enabled = True
    monkeypatch.setattr(settings, "auth_failure_limit", MCP_LIMIT)
    monkeypatch.setattr(settings, "auth_failure_window_seconds", 60)
    return mcp_resource


def _mcp_client(application: FastAPI, host: str = "8.8.8.8", **headers: str) -> TestClient:
    return TestClient(application, base_url="https://travel.example.test", client=(host, 50000), headers=headers)


def _forge_until_limited(visitor: TestClient) -> None:
    for _ in range(MCP_LIMIT):
        assert visitor.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(RSAKeyPair.generate())).status_code == 401


def test_mcp_refuses_a_client_after_repeated_forged_tokens_without_echoing_a_token(
    mcp_limited: tuple[FastAPI, RSAKeyPair],
) -> None:
    application, pair = mcp_limited
    with _mcp_client(application) as visitor:
        _forge_until_limited(visitor)
        headers = _bearer(pair)
        limited = visitor.post("/mcp/", json=WHOAMI_CALL, headers=headers)

    assert limited.status_code == 429
    assert 1 <= int(limited.headers["retry-after"]) <= 60
    assert limited.headers["cache-control"] == "no-store"
    assert limited.json()["errors"] == [{"code": "rate_limited", "params": {}, "path": []}]
    assert headers["Authorization"].removeprefix("Bearer ") not in limited.text


def test_mcp_counts_expired_and_wrong_audience_tokens_but_not_successes_or_missing_headers(
    mcp_limited: tuple[FastAPI, RSAKeyPair],
) -> None:
    application, pair = mcp_limited
    with _mcp_client(application) as visitor:
        for _ in range(MCP_LIMIT * 3):
            assert visitor.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(pair)).status_code == 200
            assert visitor.post("/mcp/", json=WHOAMI_CALL, headers=MCP_HEADERS).status_code == 401
        assert visitor.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(pair, expires_in_seconds=-60)).status_code == 401
        assert visitor.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(pair, audience="travel-api")).status_code == 401
        assert visitor.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(RSAKeyPair.generate())).status_code == 401
        assert visitor.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(pair)).status_code == 429


def test_mcp_identity_provider_outage_is_never_counted(
    mcp_limited: tuple[FastAPI, RSAKeyPair],
) -> None:
    application, pair = mcp_limited
    verifier = _mcp_verifier(application)
    verifier.public_key = None
    verifier.jwks_uri = f"{ISSUER}/protocol/openid-connect/certs"
    verifier._http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(_unreachable))
    with _mcp_client(application) as visitor:
        for _ in range(MCP_LIMIT * 3):
            # The first request reaches the dead endpoint; the rest hit the refresh cool-down that follows it.
            assert visitor.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(pair)).status_code == 401
        verifier.public_key = pair.public_key
        assert visitor.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(pair)).status_code == 200


def _unreachable(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("synthetic outage", request=request)


def _mcp_verifier(application: FastAPI) -> OutageAwareJWTVerifier:
    verifier = application.state.mcp_server.auth.token_verifier
    assert isinstance(verifier, OutageAwareJWTVerifier)
    return verifier


def test_mcp_clients_are_counted_by_trusted_proxy_address_and_ipv6_prefix(
    mcp_limited: tuple[FastAPI, RSAKeyPair], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(limiter, "trusted_proxy", "10.0.0.2")
    application, _ = mcp_limited
    with _mcp_client(application, "10.0.0.2", **{"X-Real-IP": "198.51.100.7"}) as proxied:
        _forge_until_limited(proxied)
        assert proxied.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(RSAKeyPair.generate())).status_code == 429
    with _mcp_client(application, "10.0.0.2", **{"X-Real-IP": "198.51.100.8"}) as other:
        assert other.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(RSAKeyPair.generate())).status_code == 401
    # Another private peer's X-Real-IP is ignored, so it cannot name another bucket.
    with _mcp_client(application, "10.0.0.3", **{"X-Real-IP": "198.51.100.8"}) as neighbour:
        _forge_until_limited(neighbour)
    with _mcp_client(application, "10.0.0.3", **{"X-Real-IP": "198.51.100.9"}) as spoofing:
        assert spoofing.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(RSAKeyPair.generate())).status_code == 429
    with _mcp_client(application, "2001:db8:1:2::1") as subscriber:
        _forge_until_limited(subscriber)
    with _mcp_client(application, "2001:db8:1:2:ffff::9") as same_prefix:
        assert same_prefix.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(RSAKeyPair.generate())).status_code == 429
    with _mcp_client(application, "2001:db8:1:3::1") as other_prefix:
        assert other_prefix.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(RSAKeyPair.generate())).status_code == 401


def test_mcp_client_recovers_when_its_window_ends(
    mcp_limited: tuple[FastAPI, RSAKeyPair], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr("app.core.authlimit.time.monotonic", lambda: now[0])
    application, pair = mcp_limited
    with _mcp_client(application) as visitor:
        _forge_until_limited(visitor)
        assert visitor.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(pair)).status_code == 429
        now[0] += 61
        assert visitor.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(pair)).status_code == 200


def test_a_rejected_mcp_token_leaves_no_audit_row(mcp_resource: tuple[FastAPI, RSAKeyPair]) -> None:
    application, pair = mcp_resource
    with TestClient(application, base_url="https://travel.example.test") as client:
        assert client.post("/mcp/", json=WHOAMI_CALL, headers=_bearer(pair, audience="travel-api")).status_code == 401
        trips = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_trips", "arguments": {}}}
        assert client.post("/mcp/", json=trips, headers=_bearer(pair)).status_code == 200

    with TestingSessionLocal() as session:
        assert {event.owner_subject for event in session.scalars(select(OwnerActivityEvent))} == {"owner-9"}


def test_mcp_resource_url_is_canonical_and_never_the_api_audience() -> None:
    assert Settings(mcp_resource_url=MCP_URL, oidc_audience="travel-api").mcp_resource_url == MCP_URL
    assert Settings().mcp_resource_url is None
    with pytest.raises(ValidationError, match="TRAVEL_OIDC_AUDIENCE must be set when TRAVEL_MCP_RESOURCE_URL is"):
        Settings(mcp_resource_url=MCP_URL, oidc_audience="")
    with pytest.raises(ValidationError, match="TRAVEL_OIDC_AUDIENCE must differ"):
        Settings(mcp_resource_url=MCP_URL, oidc_audience=MCP_URL)


@pytest.mark.parametrize(
    "url",
    [
        "travel",
        "https://travel.example.test/mcp",
        "https://travel.example.test/mcp/?unexpected=true",
        "https://travel.example.test/mcp/#fragment",
        "https://user@travel.example.test/mcp/",
        "ftp://travel.example.test/mcp/",
        "https://travel.example.test/other/",
    ],
)
def test_mcp_resource_url_requires_canonical_endpoint(url: str) -> None:
    with pytest.raises(ValidationError, match="TRAVEL_MCP_RESOURCE_URL must be a canonical"):
        Settings(mcp_resource_url=url)


def test_retired_mcp_settings_fail_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRAVEL_MCP_RESOURCE_URL", raising=False)
    monkeypatch.setenv("TRAVEL_MCP_BASE_URL", "https://travel.example.test/mcp")
    with pytest.raises(ValidationError, match="TRAVEL_MCP_BASE_URL is no longer read"):
        Settings()
    assert Settings(mcp_resource_url=MCP_URL).mcp_resource_url == MCP_URL
    monkeypatch.delenv("TRAVEL_MCP_BASE_URL")

    monkeypatch.setenv("TRAVEL_MCP_AUDIENCE", "travel-mcp")
    with pytest.raises(ValidationError, match="TRAVEL_MCP_AUDIENCE is no longer read"):
        Settings(mcp_resource_url=MCP_URL)


def test_unauthorized_reason_names_unverified_claims_but_never_the_token() -> None:
    def segment(value: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    token = ".".join(
        [
            segment({"alg": "RS256", "kid": "key-1"}),
            segment({"iss": "https://identity.example.test/realms/travel", "aud": "travel", "azp": "claude", "exp": 1}),
            "SECRET-SIGNATURE",
        ]
    )
    reason = _unauthorized_reason(f"Bearer {token}")
    assert "kid='key-1'" in reason and "azp='claude'" in reason and "aud='travel'" in reason
    assert "expires_in=-" in reason
    assert token not in reason and "SECRET-SIGNATURE" not in reason
    assert _unauthorized_reason("Bearer not-a-jwt") == "bearer token is not a JWT (1 segments)"
    assert _unauthorized_reason("Bearer a.%%%.c") == "bearer token has an undecodable JWT header or payload"


def test_travel_update_tools_use_the_owner_handlers_and_require_confirmation_to_delete(
    backend: TravelMcpBackend,
) -> None:
    trip = backend.create_trip(schemas.TripCreate(title="Updates"))
    created = backend.create_travel_update(
        trip["id"], schemas.TravelUpdateCreate(occurred_at="2054-04-04T10:00:00Z", title="Arrival", body="We landed.")
    )
    assert created["visibility"] == "private"
    assert "travel_updates" not in backend.get_trip(trip["id"])
    for title, at in [("Later", "2054-04-06T10:00:00Z"), ("Earlier", "2054-04-02T10:00:00Z")]:
        backend.create_travel_update(trip["id"], schemas.TravelUpdateCreate(occurred_at=at, title=title))
    assert [row["title"] for row in backend.list_travel_updates(trip["id"])] == ["Earlier", "Arrival", "Later"]
    assert [row["title"] for row in backend.list_travel_updates(trip["id"], latest=2)] == ["Arrival", "Later"]
    assert [row["title"] for row in backend.list_travel_updates(trip["id"], query="earl")] == ["Earlier"]
    edited = backend.update_travel_update(trip["id"], created["id"], schemas.TravelUpdatePatch(visibility="everyone"))
    assert edited["visibility"] == "everyone"
    with pytest.raises(ValueError, match="confirm=true"):
        backend.delete_travel_update(trip["id"], created["id"])
    assert backend.delete_travel_update(trip["id"], created["id"], confirm=True) == {"status": "deleted"}


def test_set_visibility_tool_needs_confirmation_and_uses_the_owner_rules(backend: TravelMcpBackend) -> None:
    trip = backend.create_trip(schemas.TripCreate(title="Sharing"))
    location = backend.save_location(trip["id"], schemas.LocationInput(display_name="Hotel, 1 Main Street"))
    with pytest.raises(ValueError, match="confirm=true"):
        backend.set_visibility(trip["id"], "location", location["id"], "everyone")
    # A location cannot be shared without a public name, whoever asks.
    with pytest.raises(ValueError, match="public name"):
        backend.set_visibility(trip["id"], "location", location["id"], "everyone", confirm=True)
    backend.update_location(trip["id"], location["id"], schemas.LocationUpdate(label="Riverside lookout"))
    assert backend.set_visibility(trip["id"], "location", location["id"], "everyone", confirm=True) == {
        "visibility": "everyone"
    }
    assert backend.list_locations(trip["id"])[0]["visibility"] == "everyone"


def test_alternative_group_tools_share_the_api_handlers_and_ask_for_confirmation(backend: TravelMcpBackend) -> None:
    trip = backend.create_trip(schemas.TripCreate(title="Alternatives"))
    area = backend.save_area(trip["id"], schemas.AreaInput(label="Tainan", country_code="TW"))
    stays = [
        backend.create_stay(
            trip["id"],
            schemas.StayCreate(
                area_id=area["id"], check_in_date=start, check_out_date=end, status="idea", property_name=name
            ),
        )
        for name, start, end in (("Hotel A", "2054-04-01", "2054-04-04"), ("Hotel B", "2054-04-02", "2054-04-05"))
    ]
    (suggestion,) = backend.suggest_alternative_groups(trip["id"])
    assert sorted(suggestion["member_ids"]) == sorted(stay["id"] for stay in stays)
    assert backend.list_alternative_groups(trip["id"]) == []  # a suggestion stores nothing
    group = backend.create_alternative_group(
        trip["id"],
        schemas.AlternativeGroupCreate(kind="stay", member_ids=suggestion["member_ids"], label="Tainan nights"),
    )
    assert group["label"] == "Tainan nights" and group["chosen_id"] is None
    (listed,) = backend.list_alternative_groups(trip["id"])
    assert {member["stay"]["property_name"] for member in listed["members"]} == {"Hotel A", "Hotel B"}
    assert "booking_reference" not in listed["members"][0]["stay"]  # compact rows
    assert "booking_reference" in backend.get_alternative_group(trip["id"], group["id"])["members"][0]["stay"]

    choice = schemas.AlternativeChoose(member_id=stays[1]["id"])
    with pytest.raises(ValueError, match="confirm=true"):
        backend.choose_alternative(trip["id"], group["id"], choice)
    assert {item["status"] for item in backend.list_stays(trip["id"])} == {"idea"}
    result = backend.choose_alternative(trip["id"], group["id"], choice, confirm=True)
    assert result["chosen_id"] == stays[1]["id"] and result["cancelled_ids"] == [stays[0]["id"]]
    assert {item["id"]: item["status"] for item in backend.list_stays(trip["id"])} == {
        stays[0]["id"]: "cancelled",
        stays[1]["id"]: "planned",
    }
    with pytest.raises(ValueError, match="confirm=true"):
        backend.undo_alternative_choice(trip["id"], group["id"], result["event_id"])
    undone = backend.undo_alternative_choice(trip["id"], group["id"], result["event_id"], confirm=True)
    assert undone["chosen_id"] is None
    assert {item["status"] for item in backend.list_stays(trip["id"])} == {"idea"}
    with pytest.raises(ValueError, match="confirm=true"):
        backend.delete_alternative_group(trip["id"], group["id"])
    assert backend.delete_alternative_group(trip["id"], group["id"], confirm=True) == {"status": "deleted"}
    assert len(backend.list_stays(trip["id"])) == 2
    for name in ("choose_alternative", "undo_alternative_choice", "delete_alternative_group"):
        assert MCP_TOOL_CAPABILITIES[name] == {"effect": "write", "requires_confirmation": True}
    for name in ("list_alternative_groups", "get_alternative_group", "suggest_alternative_groups"):
        assert MCP_TOOL_CAPABILITIES[name]["effect"] == "read"


def _protocol_client(factory: sessionmaker = TestingSessionLocal) -> Client:
    return Client(create_mcp_server(factory))


def test_parallel_list_calls_all_succeed_and_are_each_audited(
    backend: TravelMcpBackend, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    file_engine = create_engine(f"sqlite:///{tmp_path / 'mcp.db'}", connect_args={"timeout": 30})
    Base.metadata.create_all(file_engine)
    factory = sessionmaker(bind=file_engine, autocommit=False, autoflush=False)
    tools = [
        "list_locations",
        "list_areas",
        "list_documents",
        "list_media",
        "list_share_links",
        "list_stays",
        "list_routes",
        "list_trip_tasks",
        "list_visits",
    ]

    async def run() -> list[object]:
        async with _protocol_client(factory) as client:
            trip_id = (await client.call_tool("create_trip", {"payload": {"title": "Parallel"}})).structured_content[
                "id"
            ]
            return await asyncio.gather(
                *(
                    client.call_tool(tools[index % len(tools)], {"trip_id": trip_id}, raise_on_error=False)
                    for index in range(45)
                ),
                return_exceptions=True,
            )

    results = asyncio.run(run())
    assert [result for result in results if isinstance(result, Exception) or result.is_error] == []
    with factory() as session:
        events = list(session.scalars(select(OwnerActivityEvent)))
    assert sorted(event.result for event in events) == ["succeeded"] * 46
    assert all(event.details.get("request_id") for event in events)


@pytest.mark.parametrize("proxied", [False, True])
def test_response_validation_failure_is_a_correlated_tool_error_audited_once(
    backend: TravelMcpBackend, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, proxied: bool
) -> None:
    async def run() -> object:
        async with _protocol_client() as client:
            trip_id = (await client.call_tool("create_trip", {"payload": {"title": "Broken"}})).structured_content["id"]
            monkeypatch.setattr(trips_service, "get_trip", lambda *_: {"id": trip_id, "title": "SECRET-PRIVATE-NOTE"})
            if proxied:
                return await client.call_tool(
                    "call_tool", {"name": "get_trip", "arguments": {"trip_id": trip_id}}, raise_on_error=False
                )
            return await client.call_tool("get_trip", {"trip_id": trip_id}, raise_on_error=False)

    with caplog.at_level(logging.INFO):
        result = asyncio.run(run())

    assert result.is_error
    message = result.content[0].text
    assert "get_trip failed validation" in message and "Reference:" in message
    with TestingSessionLocal() as session:
        rejected = list(session.scalars(select(OwnerActivityEvent).where(OwnerActivityEvent.result == "rejected")))
    assert len(rejected) == 1
    assert rejected[0].action == "trip.get"
    assert rejected[0].details["request_id"] in message
    assert "SECRET-PRIVATE-NOTE" not in json.dumps(rejected[0].details) + caplog.text + message


def test_invalid_arguments_are_audited_without_the_payload(
    backend: TravelMcpBackend, caplog: pytest.LogCaptureFixture
) -> None:
    arguments = {"payload": {"title": "Exampleland", "starts_on": "SECRET-DATE"}}

    async def run() -> list[object]:
        async with _protocol_client() as client:
            direct = await client.call_tool("create_trip", arguments, raise_on_error=False)
            proxied = await client.call_tool(
                "call_tool", {"name": "create_trip", "arguments": arguments}, raise_on_error=False
            )
            return [direct, proxied]

    with caplog.at_level(logging.INFO):
        results = asyncio.run(run())
    for result in results:
        assert result.is_error
        message = result.content[0].text
        assert "payload.starts_on" in message and "Reference:" in message
        assert "SECRET-DATE" not in message and "input_value" not in message
    with TestingSessionLocal() as session:
        events = list(session.scalars(select(OwnerActivityEvent)))
    assert [(event.action, event.result, event.resource_type) for event in events] == [
        ("create_trip", "rejected", "tool_invocation")
    ] * 2
    assert "SECRET-DATE" not in json.dumps([event.details for event in events]) + caplog.text


def test_an_unknown_field_is_a_rejection_naming_it_and_the_value_is_not_audited(
    backend: TravelMcpBackend, caplog: pytest.LogCaptureFixture
) -> None:
    async def run() -> object:
        async with _protocol_client() as client:
            trip_id = (await client.call_tool("create_trip", {"payload": {"title": "Exampleland"}})).structured_content[
                "id"
            ]
            area = await client.call_tool("save_area", {"trip_id": trip_id, "payload": {"label": "Taipei"}})
            visit = await client.call_tool(
                "create_visit", {"trip_id": trip_id, "payload": {"area_id": area.structured_content["id"]}}
            )
            return await client.call_tool(
                "update_visit",
                {
                    "trip_id": trip_id,
                    "visit_id": visit.structured_content["id"],
                    "payload": {"title": "Temple", "state": "SECRET-STATE"},
                },
                raise_on_error=False,
            )

    with caplog.at_level(logging.INFO):
        result = asyncio.run(run())

    assert result.is_error
    assert "payload.state:extra_forbidden" in result.content[0].text
    assert "SECRET-STATE" not in result.content[0].text
    with TestingSessionLocal() as session:
        rejected = session.scalars(select(OwnerActivityEvent).where(OwnerActivityEvent.result == "rejected")).one()
    assert (rejected.action, rejected.resource_type) == ("update_visit", "tool_invocation")
    assert rejected.details["error"] == "Validation failed (payload.state:extra_forbidden)"
    assert "SECRET-STATE" not in json.dumps(rejected.details) + caplog.text


def test_unknown_tools_are_not_audited_and_keep_their_specific_error(backend: TravelMcpBackend) -> None:
    async def run() -> object:
        async with _protocol_client() as client:
            return await client.call_tool("no_such_tool", {}, raise_on_error=False)

    result = asyncio.run(run())
    assert result.is_error and "Unknown tool" in result.content[0].text
    with TestingSessionLocal() as session:
        assert list(session.scalars(select(OwnerActivityEvent))) == []


def test_tool_errors_carry_the_reference_that_is_in_the_audit_row(backend: TravelMcpBackend) -> None:
    async def run() -> object:
        async with _protocol_client() as client:
            return await client.call_tool("get_trip", {"trip_id": "missing"}, raise_on_error=False)

    result = asyncio.run(run())
    assert result.is_error and "Trip not found" in result.content[0].text
    with TestingSessionLocal() as session:
        rejected = session.scalars(select(OwnerActivityEvent)).one()
    assert (rejected.action, rejected.result) == ("trip.get", "rejected")
    assert f"Reference: {rejected.details['request_id']}" in result.content[0].text


def test_an_unexpected_exception_type_becomes_a_correlated_tool_error(backend: TravelMcpBackend) -> None:
    middleware = ToolFailureMiddleware(backend)
    context = SimpleNamespace(message=SimpleNamespace(name="list_trips", arguments={}))

    async def fail(_: object) -> None:
        raise RuntimeError("SECRET")

    with pytest.raises(ToolError, match=r"list_trips hit an unexpected RuntimeError\. Reference: None") as raised:
        asyncio.run(middleware.on_call_tool(context, fail))
    assert "SECRET" not in str(raised.value)
    with TestingSessionLocal() as session:
        assert session.scalars(select(OwnerActivityEvent)).one().resource_type == "tool_invocation"


def test_capability_manifest_covers_every_registered_tool_with_consistent_annotations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = create_mcp_server(TestingSessionLocal)
    registered = _registered_tools(server)
    monkeypatch.setattr(app_main, "_mcp_app", object())
    monkeypatch.setattr(app_main, "_mcp", SimpleNamespace(version="test"))

    manifest = app_main.mcp_capabilities()

    assert manifest["contract_version"] == 1
    assert manifest["enabled"] is True
    assert manifest["mount_path"] == "/mcp"
    tools = manifest["tools"]
    assert [tool["name"] for tool in tools] == sorted(registered)
    assert set(registered) == set(MCP_TOOL_CAPABILITIES)
    assert manifest["visible_tools"] == ["whoami", "list_trips", "get_trip_overview", "search_tools", "call_tool"]
    for tool in tools:
        assert set(tool) == {"name", "effect", "requires_confirmation", "access"}
        assert tool["effect"] in {"read", "write"}
        assert isinstance(tool["requires_confirmation"], bool)
        assert tool["access"] == {}
        annotations = registered[tool["name"]].annotations
        assert annotations is not None
        assert annotations.read_only_hint is (tool["effect"] == "read")
        assert annotations.destructive_hint is not None
        assert annotations.idempotent_hint is not None
        assert annotations.open_world_hint is not None


def test_capability_manifest_reports_contract_version_when_mcp_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_main, "_mcp_app", None)
    monkeypatch.setattr(app_main, "_mcp", None)

    assert app_main.mcp_capabilities() == {
        "contract_version": 1,
        "enabled": False,
        "mount_path": "/mcp",
        "version": None,
        "tools": [],
        "visible_tools": [],
        "resources": [],
        "prompts": [],
    }


def test_write_tool_destructive_hints_reflect_overwrites() -> None:
    from app.mcp import _ADDITIVE_WRITE_TOOLS, _tool_annotations

    write_tools = {name for name, cap in MCP_TOOL_CAPABILITIES.items() if cap["effect"] == "write"}
    assert write_tools >= _ADDITIVE_WRITE_TOOLS
    for name in write_tools:
        destructive = _tool_annotations(name).destructive_hint
        if name.startswith(("delete_", "update_", "revoke_", "unpublish_")):
            assert destructive is True, name
        if name.startswith("create_"):
            assert destructive is False, name
    # Overwrite/revoke tools whose names carry no destructive prefix.
    assert _tool_annotations("set_public_projection_scope").destructive_hint is True
    assert _tool_annotations("rotate_share_link").destructive_hint is True
    # Additive state advances stay non-destructive.
    assert _tool_annotations("activate_share_link").destructive_hint is False
    assert _tool_annotations("save_location").destructive_hint is False
    # Reads are never destructive, and no write tool is advertised as idempotent.
    assert _tool_annotations("get_trip").destructive_hint is False
    assert all(_tool_annotations(n).idempotent_hint is False for n in write_tools)


def test_preview_file_inspection_tools_are_read_only() -> None:
    from app.mcp import _tool_annotations

    for name in ("inspect_public_preview_file", "inspect_share_preview_file"):
        assert MCP_TOOL_CAPABILITIES[name]["effect"] == "read", name
        annotations = _tool_annotations(name)
        assert annotations.read_only_hint is True, name
        assert annotations.destructive_hint is False, name


def test_external_provider_tools_are_open_world() -> None:
    from app.mcp import _tool_annotations

    for name in (
        "search_places",
        "reverse_geocode_place",
        "start_media_import_session",
        "complete_media_import_session",
    ):
        assert _tool_annotations(name).open_world_hint is True, name
    assert _tool_annotations("list_trips").open_world_hint is False


def test_list_tools_are_compact_by_default_and_areas_can_be_found_by_name(backend: TravelMcpBackend) -> None:
    trip = backend.create_trip(schemas.TripCreate(title="Compact"))
    taipei = backend.save_area(
        trip["id"], schemas.AreaInput(label="Taipei", country_code="TW", latitude=25.03, longitude=121.56)
    )
    tainan = backend.save_area(trip["id"], schemas.AreaInput(label="Tainan · concept", country_code="TW"))
    backend.create_route(
        trip["id"],
        schemas.RouteCreate(
            mode="flight",
            departure_location=schemas.LocationInput(display_name="Taoyuan Airport", area_id=taipei["id"]),
            arrival_area_id=taipei["id"],
            notes="Seat 12A",
        ),
    )
    backend.create_stay(
        trip["id"], schemas.StayCreate(area_id=taipei["id"], check_in_date="2054-11-17", check_out_date="2054-11-18")
    )

    idea = backend.create_stay(
        trip["id"],
        schemas.StayCreate(
            area_id=taipei["id"], check_in_date="2054-11-17", check_out_date="2054-11-18", status="idea"
        ),
    )
    assert idea["status"] == "idea"
    assert backend.update_stay(trip["id"], idea["id"], schemas.StayUpdate(status="planned"))["status"] == "planned"
    assert backend.update_stay(trip["id"], idea["id"], schemas.StayUpdate(status="idea"))["status"] == "idea"
    assert backend.get_stay(trip["id"], idea["id"])["status"] == "idea"
    assert sorted(stay["status"] for stay in backend.list_stays(trip["id"])) == ["idea", "planned"]
    backend.delete_stay(trip["id"], idea["id"], confirm=True)

    candidate = backend.create_route(
        trip["id"],
        schemas.RouteCreate(mode="train", status="idea", departure_area_id=taipei["id"], arrival_area_id=tainan["id"]),
    )
    assert candidate["status"] == "idea"
    updated = backend.update_route(trip["id"], candidate["id"], schemas.RouteUpdate(status="planned"))
    assert updated["status"] == "planned"
    assert backend.get_route(trip["id"], candidate["id"])["status"] == "planned"
    backend.delete_route(trip["id"], candidate["id"], confirm=True)

    (route,) = backend.list_routes(trip["id"])
    assert route["departure_area"] == {"id": taipei["id"], "label": "Taipei"}
    assert route["departure_location_id"] and route["arrival_location_id"] is None
    assert "notes" not in route and "geometry" not in route and route["has_geometry"] is False
    (stay,) = backend.list_stays(trip["id"])
    assert stay["area"] == {"id": taipei["id"], "label": "Taipei"} and "contact_details" not in stay
    assert "viewport_north" not in backend.list_locations(trip["id"])[0]
    # The full records remain one argument away.
    assert backend.list_routes(trip["id"], compact=False)[0]["notes"] == "Seat 12A"
    assert backend.list_stays(trip["id"], compact=False)[0]["area"]["id"] == taipei["id"]
    assert backend.list_stays(trip["id"], compact=False)[0]["location"] is None
    assert stay["location_id"] is None

    assert [area["label"] for area in backend.list_areas(trip["id"], query="TAIN")] == ["Tainan · concept"]
    assert backend.list_areas(trip["id"], query="Taipei") == [
        {
            "id": taipei["id"],
            "label": "Taipei",
            "local_name": None,
            "country_code": "TW",
            "region": None,
            "timezone": None,
            "visibility": "private",
        }
    ]


def test_batch_create_adds_everything_or_nothing(backend: TravelMcpBackend) -> None:
    from app.mcp import BatchCreate

    trip = backend.create_trip(schemas.TripCreate(title="Batch"))
    taipei = backend.save_area(trip["id"], schemas.AreaInput(label="Taipei"))
    tainan = backend.save_area(trip["id"], schemas.AreaInput(label="Tainan"))
    batch = BatchCreate(
        visits=[schemas.VisitCreate(area_id=tainan["id"], title="Old town", starts_on="2054-12-01")],
        stays=[
            schemas.StayCreate(
                area_id=tainan["id"], check_in_date="2054-12-01", check_out_date="2054-12-03", status="idea"
            )
        ],
        routes=[schemas.RouteCreate(mode="train", departure_area_id=taipei["id"], arrival_area_id=tainan["id"])] * 2,
        travel_updates=[
            schemas.TravelUpdateCreate(occurred_at="2054-12-01T12:00:00Z", title="Arrived", area_id=tainan["id"])
        ],
        trip_tasks=[schemas.TripTaskCreate(title="Book the hotel")],
    )
    created = backend.batch_create(trip["id"], batch)
    assert {field: len(rows) for field, rows in created.items()} == {
        "visits": 1,
        "stays": 1,
        "routes": 2,
        "travel_updates": 1,
        "trip_tasks": 1,
    }
    assert created["routes"][0]["arrival_area"]["label"] == "Tainan"
    assert backend.list_stays(trip["id"])[0]["status"] == "idea"
    assert created["trip_tasks"][0]["title"] == "Book the hotel"

    # One refused record keeps the whole batch out, and the error names it.
    refused = BatchCreate(
        visits=[schemas.VisitCreate(area_id=taipei["id"], title="Should not stay")],
        routes=[schemas.RouteCreate(mode="train", departure_area_id=taipei["id"], arrival_area_id="unknown-area")],
    )
    with pytest.raises(ValueError, match=r"routes\[0\].*Nothing was created"):
        backend.batch_create(trip["id"], refused)
    assert len(backend.list_visits(trip["id"])) == 1
    assert len(backend.list_routes(trip["id"])) == 2
    with TestingSessionLocal() as session:
        results = [
            event.result
            for event in session.scalars(
                select(OwnerActivityEvent).where(OwnerActivityEvent.action == "trip.batch_create")
            )
        ]
    assert sorted(results) == ["rejected", "succeeded"]


def test_batch_created_visits_are_listed_by_day_then_time_then_creation(backend: TravelMcpBackend) -> None:
    from app.mcp import BatchCreate

    trip = backend.create_trip(schemas.TripCreate(title="Batch order"))
    area = backend.save_area(trip["id"], schemas.AreaInput(label="Tainan"))
    drafts = [
        ("Idea", {}),
        ("Late", {"starts_on": "2054-12-01", "start_time": "20:00"}),
        ("Tie one", {"starts_on": "2054-12-01"}),
        ("Early", {"starts_on": "2054-12-01", "start_time": "09:00"}),
        ("Tie two", {"starts_on": "2054-12-01"}),
        ("Tie three", {"starts_on": "2054-12-01"}),
    ]
    batch = BatchCreate(
        visits=[schemas.VisitCreate(area_id=area["id"], title=title, **fields) for title, fields in drafts]
    )
    created = backend.batch_create(trip["id"], batch)
    assert all("position" not in row for row in created["visits"])
    assert [row["title"] for row in backend.list_visits(trip["id"])] == [
        "Early",
        "Late",
        "Tie one",
        "Tie two",
        "Tie three",
        "Idea",
    ]


def test_route_tools_refuse_a_route_between_the_same_place(backend: TravelMcpBackend) -> None:
    trip = backend.create_trip(schemas.TripCreate(title="Same place"))
    taipei = backend.save_area(trip["id"], schemas.AreaInput(label="Taipei"))
    tainan = backend.save_area(trip["id"], schemas.AreaInput(label="Tainan"))

    with pytest.raises(ValueError, match="departure and arrival are the same"):
        backend.create_route(
            trip["id"], schemas.RouteCreate(mode="train", departure_area_id=taipei["id"], arrival_area_id=taipei["id"])
        )
    route = backend.create_route(
        trip["id"], schemas.RouteCreate(mode="train", departure_area_id=taipei["id"], arrival_area_id=tainan["id"])
    )
    with pytest.raises(ValueError, match="departure and arrival are the same"):
        backend.update_route(trip["id"], route["id"], schemas.RouteUpdate(arrival_area_id=taipei["id"]))
    assert backend.list_routes(trip["id"])[0]["arrival_area"]["id"] == tainan["id"]


def test_trip_overview_counts_records_and_flags_what_an_audience_would_miss_or_leak(backend: TravelMcpBackend) -> None:
    trip = backend.create_trip(schemas.TripCreate(title="Overview", starts_on="2054-11-16", ends_on="2054-12-10"))
    chiayi = backend.save_area(
        trip["id"], schemas.AreaInput(label="Chiayi City · concept", latitude=23.48, longitude=120.45)
    )
    dated = backend.create_visit(
        trip["id"], schemas.VisitCreate(area_id=chiayi["id"], title="Night market", starts_on="2054-12-02")
    )
    undated = backend.create_visit(trip["id"], schemas.VisitCreate(area_id=chiayi["id"], title="Old plan"))
    backend.create_stay(
        trip["id"], schemas.StayCreate(area_id=chiayi["id"], check_in_date="2054-12-02", check_out_date="2054-12-03")
    )
    tainan = backend.save_area(trip["id"], schemas.AreaInput(label="Tainan"))
    day_only = backend.create_route(
        trip["id"],
        schemas.RouteCreate(
            mode="train", departure_area_id=chiayi["id"], arrival_area_id=tainan["id"], departs_on="2054-12-05"
        ),
    )
    backend.create_route(
        trip["id"], schemas.RouteCreate(mode="train", departure_area_id=tainan["id"], arrival_area_id=chiayi["id"])
    )
    backend.set_visibility(trip["id"], "visit", dated["id"], "everyone", confirm=True)
    backend.set_public_projection_scope(trip["id"], schemas.ShareScopeInput(trip={"dates": "month"}), confirm=True)
    backend.publish_public_projection(trip["id"], confirm=True)
    link = backend.create_share_link(
        trip["id"], schemas.ShareLinkCreate(label="Family", scope={"trip": {"title": True}}), confirm=True
    )
    backend.update_visit(trip["id"], dated["id"], schemas.VisitUpdate())

    overview = backend.get_trip_overview(trip["id"])
    assert overview["counts"]["visits"] == 2 and overview["counts"]["visits_undated"] == 1
    assert overview["counts"]["routes"] == 2 and overview["counts"]["routes_undated"] == 1
    listed = backend.list_routes(trip["id"])
    assert [(row["id"], row["departs_on"], row["departs_at"]) for row in listed][0] == (
        day_only["id"],
        "2054-12-05",
        None,
    )
    assert overview["counts"]["stays"] == 1 and overview["counts"]["locations"] == 0
    assert overview["visibility"]["visit"] == {"everyone": 1, "private": 1}
    public, family = overview["audiences"]
    assert (public["kind"], public["state"], public["live"], public["dates_precision"]) == (
        "public",
        "published",
        True,
        "month",
    )
    assert public["delivered"]["visits"] == 1 and public["without_map_point"]["visits"] == 1
    assert (family["label"], family["state"], family["live"]) == ("Family", "draft", False)

    codes = {(warning["code"], warning["audience"], warning["severity"]) for warning in overview["warnings"]}
    assert ("trip_dates_shared", "public", "info") in codes
    assert ("planning_marker_visible", "public", "warning") in codes  # the area label rides along on the shared visit
    assert ("map_point_withheld", "public", "warning") in codes
    assert ("undated_visit_duplicates_dated", None, "info") in codes
    assert not any(code == "live_audience_receives_nothing" for code, _, _ in codes)
    assert next(w for w in overview["warnings"] if w["code"] == "undated_visit_duplicates_dated")["id"] == undated["id"]

    # An active link that selects nothing is flagged, not silently empty.
    backend.activate_share_link(trip["id"], link["id"], schemas.ShareLinkActivateRequest(), confirm=True)
    backend.set_visibility(trip["id"], "visit", dated["id"], "private", confirm=True)
    warnings = backend.get_trip_overview(trip["id"])["warnings"]
    empty = {warning["audience"] for warning in warnings if warning["code"] == "live_audience_receives_nothing"}
    assert empty == {"public", "Family"}
    assert not any(warning["code"] == "planning_marker_visible" for warning in warnings)


def test_duplicates_merge_and_unused_areas_and_locations_delete_over_mcp(backend: TravelMcpBackend) -> None:
    trip_id = backend.create_trip(schemas.TripCreate(title="Tidy"))["id"]
    keep = backend.save_location(trip_id, schemas.LocationInput(display_name="TPE Airport", locality="Taoyuan"))
    duplicate = backend.save_location(trip_id, schemas.LocationInput(display_name="Taoyuan airport"))
    backend.create_stay(
        trip_id,
        schemas.StayCreate(
            location=schemas.LocationInput(existing_location_id=duplicate["id"]),
            check_in_date="2054-04-01",
            check_out_date="2054-04-02",
        ),
    )
    unassigned = duplicate["area_id"]

    with pytest.raises(ValueError, match="confirm=true"):
        backend.delete_location(trip_id, duplicate["id"])
    with pytest.raises(ValueError, match="1 verblijf"):
        backend.delete_location(trip_id, duplicate["id"], confirm=True)
    with pytest.raises(ValueError, match="1 locatie"):
        backend.delete_area(trip_id, unassigned, confirm=True)

    preview = backend.merge_locations(trip_id, keep["id"], [duplicate["id"]])
    assert preview["applied"] is False and preview["duplicates"][0]["stays"] == 1
    assert len(backend.list_locations(trip_id)) == 2

    merged = backend.merge_locations(trip_id, keep["id"], [duplicate["id"]], confirm=True)
    assert merged["applied"] is True
    assert [location["id"] for location in backend.list_locations(trip_id)] == [keep["id"]]
    assert backend.list_stays(trip_id)[0]["location_id"] == keep["id"]
    with pytest.raises(ValueError, match="confirm=true"):
        backend.delete_area(trip_id, unassigned)
    assert backend.delete_area(trip_id, unassigned, confirm=True) == {"status": "deleted"}

    with TestingSessionLocal() as session:
        actions = [
            event.action
            for event in session.scalars(select(OwnerActivityEvent).order_by(OwnerActivityEvent.occurred_at))
        ]
    assert "location.merge_preview" in actions and "location.merge" in actions and "area.delete" in actions
    assert MCP_TOOL_CAPABILITIES["merge_locations"] == {"effect": "write", "requires_confirmation": True}


def test_duplicate_areas_merge_over_mcp(backend: TravelMcpBackend) -> None:
    trip_id = backend.create_trip(schemas.TripCreate(title="Areas"))["id"]
    keep = backend.save_area(trip_id, schemas.AreaInput(label="Taipei"))
    duplicate = backend.save_area(trip_id, schemas.AreaInput(label="Taipei City"))
    backend.save_location(trip_id, schemas.LocationInput(display_name="Hotel", area_id=duplicate["id"]))

    preview = backend.merge_areas(trip_id, keep["id"], [duplicate["id"]])
    assert preview["applied"] is False and preview["duplicates"][0]["locations"] == 1
    assert len(backend.list_areas(trip_id)) == 2
    with pytest.raises(ValueError, match="keep_id"):
        backend.merge_areas(trip_id, keep["id"], [keep["id"]], confirm=True)

    assert backend.merge_areas(trip_id, keep["id"], [duplicate["id"]], confirm=True)["applied"] is True
    assert [area["id"] for area in backend.list_areas(trip_id)] == [keep["id"]]
    assert backend.list_locations(trip_id)[0]["area_id"] == keep["id"]
    assert MCP_TOOL_CAPABILITIES["merge_areas"] == {"effect": "write", "requires_confirmation": True}


def _published_trip_with_private_duplicates(backend: TravelMcpBackend) -> dict[str, Any]:
    """A published trip whose stay sits at a private inn and at a private area, next to a shared hotel and area."""
    trip_id = backend.create_trip(schemas.TripCreate(title="Widening"))["id"]
    keep_area = backend.save_area(trip_id, schemas.AreaInput(label="Bay Town", latitude=52.2, longitude=4.2))
    duplicate_area = backend.save_area(trip_id, schemas.AreaInput(label="Bay Town City", latitude=52.3, longitude=4.3))
    hotel = backend.save_location(
        trip_id,
        schemas.LocationInput(
            label="Public Hotel", display_name="Public Hotel", area_id=keep_area["id"], latitude=52.2, longitude=4.2
        ),
    )
    inn = backend.save_location(
        trip_id,
        schemas.LocationInput(label="Private Inn", display_name="Private Inn", area_id=duplicate_area["id"]),
    )
    stay = backend.create_stay(
        trip_id,
        schemas.StayCreate(
            location=schemas.LocationInput(existing_location_id=inn["id"]),
            check_in_date="2054-11-01",
            check_out_date="2054-11-03",
        ),
    )
    for kind, record in (("location", hotel), ("area", keep_area), ("stay", stay)):
        backend.set_visibility(trip_id, kind, record["id"], "everyone", confirm=True)
    backend.publish_public_projection(trip_id, confirm=True)
    return {"trip": trip_id, "hotel": hotel, "inn": inn, "keep_area": keep_area, "duplicate_area": duplicate_area}


def test_merge_locations_over_mcp_refuses_unacknowledged_widening_with_the_structured_review(
    backend: TravelMcpBackend,
) -> None:
    ids = _published_trip_with_private_duplicates(backend)
    trip_id, hotel, inn = ids["trip"], ids["hotel"], ids["inn"]

    preview = backend.merge_locations(trip_id, hotel["id"], [inn["id"]])
    assert preview["duplicates"][0]["widened"] == [
        {"audience": "public", "label": None, "stays": 1, "visits": 0, "routes": 0, "travel_updates": 0}
    ]
    with pytest.raises(ValueError, match="merge_widening_needs_acknowledgement") as refused:
        backend.merge_locations(trip_id, hotel["id"], [inn["id"]], confirm=True)
    review = json.loads(str(refused.value))
    assert review["code"] == "merge_widening_needs_acknowledgement"
    assert review["duplicates"][0]["id"] == inn["id"] and review["duplicates"][0]["widened"][0]["stays"] == 1
    assert len(backend.list_locations(trip_id)) == 2

    merged = backend.merge_locations(trip_id, hotel["id"], [inn["id"]], confirm=True, confirm_widening=True)
    assert merged["applied"] is True and backend.list_stays(trip_id)[0]["location_id"] == hotel["id"]
    with TestingSessionLocal() as session:
        rejected = [
            e
            for e in session.scalars(select(OwnerActivityEvent))
            if e.action == "location.merge" and e.result == "rejected"
        ]
    # The tool's own rejection audit keeps the code, never the names the review quotes.
    assert [event.details["error"] for event in rejected] == ["merge_widening_needs_acknowledgement"]


def test_merge_areas_over_mcp_refuses_unacknowledged_widening_with_the_structured_review(
    backend: TravelMcpBackend,
) -> None:
    ids = _published_trip_with_private_duplicates(backend)
    trip_id, keep, duplicate = ids["trip"], ids["keep_area"], ids["duplicate_area"]

    preview = backend.merge_areas(trip_id, keep["id"], [duplicate["id"]])
    assert preview["duplicates"][0]["widened"][0]["audience"] == "public"
    assert preview["duplicates"][0]["widened"][0]["stays"] == 1
    with pytest.raises(ValueError, match="merge_widening_needs_acknowledgement") as refused:
        backend.merge_areas(trip_id, keep["id"], [duplicate["id"]], confirm=True)
    assert json.loads(str(refused.value))["duplicates"][0]["id"] == duplicate["id"]
    assert len(backend.list_areas(trip_id)) == 2

    assert backend.merge_areas(trip_id, keep["id"], [duplicate["id"]], confirm=True, confirm_widening=True)["applied"]
    assert [area["id"] for area in backend.list_areas(trip_id)] == [keep["id"]]


def test_mcp_reads_and_writes_markdown_source_without_rendered_html(backend: TravelMcpBackend) -> None:
    trip = backend.create_trip(schemas.TripCreate(title="Exampleland 2054", summary="**Two** weeks"))
    assert trip["summary"] == "**Two** weeks"
    assert "summary_html" not in trip
    task = backend.create_trip_task(
        trip["id"], schemas.TripTaskCreate(title="Pack", notes="- [ ] socks\n- [ ] adapter")
    )
    assert "notes_html" not in task
    # A Markdown task list is display-only: it never creates trip tasks.
    assert [item["id"] for item in backend.list_trip_tasks(trip["id"])] == [task["id"]]
    assert all(not key.endswith("_html") for key in backend.get_trip(trip["id"]))
    assert schemas.TripTaskCreate.model_json_schema()["properties"]["notes"]["description"].startswith("Markdown")


def _audit_rows(*actions: str) -> list[tuple[str, str, str | None, str | None, str]]:
    query = select(OwnerActivityEvent).order_by(OwnerActivityEvent.action)
    if actions:
        query = query.where(OwnerActivityEvent.action.in_(actions))
    with TestingSessionLocal() as session:
        return [(e.action, e.resource_type, e.resource_id, e.trip_id, e.result) for e in session.scalars(query)]


def test_clients_list_only_the_entry_tools_and_the_search_and_call_proxies(backend: TravelMcpBackend) -> None:
    async def run() -> set[str]:
        async with _protocol_client() as client:
            return {tool.name for tool in await client.list_tools()}

    assert asyncio.run(run()) == {"whoami", "list_trips", "get_trip_overview", "search_tools", "call_tool"}


SEARCH_QUERIES = {
    "merge duplicate locations": {"merge_locations"},
    "locaties samenvoegen": {"merge_locations"},
    "delete area": {"delete_area"},
    "add a hotel stay": {"create_stay"},
    "verblijf toevoegen": {"create_stay"},
    "create several visits at once": {"batch_create"},
    "who can see this record": {"set_visibility"},
    "zichtbaarheid": {"set_visibility"},
    "preview what the share link shows": {"preview_share_link", "inspect_share_preview_file"},
    "what would a collection member show of a trip that has not started yet": {
        "preview_collection_member_future_disclosure"
    },
    "publish the trip publicly": {"preview_public_projection", "publish_public_projection"},
    "import photos from google": {"start_media_import_session"},
    "reisupdate schrijven": {"create_travel_update"},
    "list the travel updates of a trip": {"list_travel_updates"},
    "emergency numbers": {"list_emergency_info"},
    "apply a sharing preset to a hidden link": {"apply_sharing_preset"},
    "review what a sharing preset would change": {"preview_sharing_preset"},
    "which sharing presets exist": {"list_sharing_presets"},
    "noodnummers": {"list_emergency_info"},
    "tasks due this week": {"list_trip_tasks", "list_task_alerts"},
}


@pytest.mark.parametrize(("query", "expected"), SEARCH_QUERIES.items())
def test_search_finds_the_tool_for_a_task_in_english_and_dutch(
    backend: TravelMcpBackend, query: str, expected: set[str]
) -> None:
    async def run() -> list[str]:
        async with _protocol_client() as client:
            found = await client.call_tool("search_tools", {"query": query})
            return [tool["name"] for tool in found.structured_content["result"]]

    names = asyncio.run(run())
    assert len(names) <= 5
    assert expected <= set(names)


def test_every_hidden_tool_is_found_by_its_own_name(backend: TravelMcpBackend) -> None:
    async def run() -> dict[str, list[str]]:
        async with _protocol_client() as client:
            missed = {}
            for name in MCP_TOOL_CAPABILITIES:
                found = await client.call_tool("search_tools", {"query": name.replace("_", " ")})
                names = [tool["name"] for tool in found.structured_content["result"]]
                if name not in names and name not in {"whoami", "list_trips", "get_trip_overview"}:
                    missed[name] = names
            return missed

    assert asyncio.run(run()) == {}


def test_search_results_carry_the_callable_schema_and_capabilities(backend: TravelMcpBackend) -> None:
    server = create_mcp_server(TestingSessionLocal)
    registered = _registered_tools(server)

    async def run() -> list[dict[str, object]]:
        async with Client(server) as client:
            found = await client.call_tool("search_tools", {"query": "delete share link visit location"})
            return found.structured_content["result"]

    results = asyncio.run(run())
    assert results
    for result in results:
        name = result["name"]
        assert set(result) == {"name", "description", "input_schema", "effect", "requires_confirmation"}
        # The same self-contained schema a direct tools/list would send.
        assert result["input_schema"] == dereference_refs(registered[name].parameters)
        assert result["description"] == registered[name].description
        assert result["effect"] == MCP_TOOL_CAPABILITIES[name]["effect"]
        assert result["requires_confirmation"] == MCP_TOOL_CAPABILITIES[name]["requires_confirmation"]
    assert any(result["requires_confirmation"] for result in results)


def test_a_write_through_call_tool_is_audited_like_a_direct_call(backend: TravelMcpBackend) -> None:
    trip_id = backend.create_trip(schemas.TripCreate(title="Exampleland"))["id"]
    area = backend.save_area(trip_id, schemas.AreaInput(label="Taipei"))
    visit_id = backend.create_visit(trip_id, schemas.VisitCreate(area_id=area["id"]))["id"]
    arguments = {"trip_id": trip_id, "visit_id": visit_id, "payload": {"title": "Temple"}}

    async def run() -> None:
        async with _protocol_client() as client:
            await client.call_tool("update_visit", arguments)
            proxied = await client.call_tool("call_tool", {"name": "update_visit", "arguments": arguments})
            assert proxied.structured_content["title"] == "Temple"

    asyncio.run(run())
    direct, proxied = _audit_rows("visit.update")
    assert direct == proxied == ("visit.update", "visit", visit_id, trip_id, "succeeded")


def test_a_rejection_through_call_tool_is_audited_once_under_the_inner_tool(
    backend: TravelMcpBackend, caplog: pytest.LogCaptureFixture
) -> None:
    trip_id = backend.create_trip(schemas.TripCreate(title="Exampleland"))["id"]
    area = backend.save_area(trip_id, schemas.AreaInput(label="Taipei"))
    visit_id = backend.create_visit(trip_id, schemas.VisitCreate(area_id=area["id"]))["id"]

    async def run() -> tuple[object, object]:
        async with _protocol_client() as client:
            invalid = await client.call_tool(
                "call_tool",
                {
                    "name": "update_visit",
                    "arguments": {"trip_id": trip_id, "visit_id": visit_id, "payload": {"state": "SECRET-STATE"}},
                },
                raise_on_error=False,
            )
            unconfirmed = await client.call_tool(
                "call_tool",
                {"name": "delete_visit", "arguments": {"trip_id": trip_id, "visit_id": visit_id}},
                raise_on_error=False,
            )
            return invalid, unconfirmed

    with caplog.at_level(logging.INFO):
        invalid, unconfirmed = asyncio.run(run())

    assert invalid.is_error and "payload.state" in invalid.content[0].text
    assert unconfirmed.is_error and "confirm=true" in unconfirmed.content[0].text
    assert invalid.content[0].text.count("Reference:") == unconfirmed.content[0].text.count("Reference:") == 1
    assert _audit_rows("call_tool", "update_visit", "delete_visit", "visit.update", "visit.delete") == [
        ("update_visit", "tool_invocation", None, trip_id, "rejected"),
        ("visit.delete", "visit", visit_id, trip_id, "rejected"),
    ]
    with TestingSessionLocal() as session:
        details = [event.details for event in session.scalars(select(OwnerActivityEvent))]
    assert "SECRET-STATE" not in json.dumps(details) + caplog.text
    assert backend.get_visit(trip_id, visit_id)["id"] == visit_id


def test_call_tool_names_an_unknown_tool_clearly_and_logs_it(
    backend: TravelMcpBackend, caplog: pytest.LogCaptureFixture
) -> None:
    async def run() -> object:
        async with _protocol_client() as client:
            return await client.call_tool("call_tool", {"name": "drop_database", "arguments": {}}, raise_on_error=False)

    with caplog.at_level(logging.WARNING, logger="app.mcp_server"):
        result = asyncio.run(run())

    message = result.content[0].text
    assert result.is_error and "Unknown tool: 'drop_database'" in message and "search_tools" in message
    assert "call_tool named an unknown tool" in caplog.text and "drop_database" in caplog.text
    assert _audit_rows() == []


def test_a_full_owner_session_works_through_search_and_call_tool(backend: TravelMcpBackend) -> None:
    async def run() -> None:
        async with _protocol_client() as client:

            async def call(name: str, **arguments: object) -> object:
                found = await client.call_tool("search_tools", {"query": name.replace("_", " ")})
                assert name in [tool["name"] for tool in found.structured_content["result"]]
                return (await client.call_tool("call_tool", {"name": name, "arguments": arguments})).structured_content

            trip_id = (await call("create_trip", payload={"title": "Exampleland"}))["id"]
            trips = (await client.call_tool("list_trips", {})).structured_content["result"]
            assert [trip["id"] for trip in trips] == [trip_id]
            assert (await client.call_tool("get_trip_overview", {"trip_id": trip_id})).structured_content

            keep = await call("save_location", trip_id=trip_id, payload={"display_name": "TPE Airport"})
            duplicate = await call("save_location", trip_id=trip_id, payload={"display_name": "Taoyuan airport"})
            visit = await call(
                "create_visit", trip_id=trip_id, payload={"location": {"existing_location_id": duplicate["id"]}}
            )
            await call("update_visit", trip_id=trip_id, visit_id=visit["id"], payload={"title": "Arrival"})

            preview = await call(
                "merge_locations", trip_id=trip_id, keep_id=keep["id"], duplicate_ids=[duplicate["id"]]
            )
            assert preview["applied"] is False
            merged = await call(
                "merge_locations", trip_id=trip_id, keep_id=keep["id"], duplicate_ids=[duplicate["id"]], confirm=True
            )
            assert merged["applied"] is True
            assert (await call("get_visit", trip_id=trip_id, visit_id=visit["id"]))["location"]["id"] == keep["id"]

            link = await call("create_share_link", trip_id=trip_id, payload={"label": "Family"}, confirm=True)
            assert await call("preview_share_link", trip_id=trip_id, link_id=link["id"])

    asyncio.run(run())
    actions = [row[0] for row in _audit_rows()]
    assert {"location.merge_preview", "location.merge", "visit.update", "share_link.preview"} <= set(actions)


def test_update_location_refuses_an_unacknowledged_visitor_change_with_a_json_review(
    backend: TravelMcpBackend,
) -> None:
    trip = backend.create_trip(schemas.TripCreate(title="Sharing"))
    location = backend.save_location(
        trip["id"], schemas.LocationInput(label="Longshan", display_name="Longshan", locality="Taipei")
    )
    backend.set_visibility(trip["id"], "location", location["id"], "everyone", confirm=True)
    backend.publish_public_projection(trip["id"], confirm=True)

    with pytest.raises(ValueError) as refused:
        backend.update_location(trip["id"], location["id"], schemas.LocationUpdate(locality="Elsewhere"))
    review = json.loads(str(refused.value))
    assert review["code"] == "visitor_visible_change_needs_acknowledgement"
    assert review["changes"] == [
        {
            "field": "locality",
            "before": "Taipei",
            "after": "Elsewhere",
            "audiences": [{"id": "public", "label": None}],
        }
    ]
    # The rejection audit keeps the code, never the owner's text.
    with TestingSessionLocal() as session:
        rejected = session.scalars(
            select(OwnerActivityEvent).where(
                OwnerActivityEvent.action == "location.update", OwnerActivityEvent.result == "rejected"
            )
        ).one()
        assert rejected.details == {"error": "visitor_visible_change_needs_acknowledgement"}

    updated = backend.update_location(
        trip["id"], location["id"], schemas.LocationUpdate(locality="Elsewhere", acknowledge_visitor_changes=True)
    )
    assert updated["locality"] == "Elsewhere"
    assert any(event["kind"] == "location.update" for event in backend.list_trip_audit_events(trip["id"]))


def test_update_location_geocodes_in_place_through_the_mcp_tool(backend: TravelMcpBackend) -> None:
    trip = backend.create_trip(schemas.TripCreate(title="Geocoding"))
    location = backend.save_location(trip["id"], schemas.LocationInput(label="Longshan", display_name="Longshan"))
    updated = backend.update_location(
        trip["id"],
        location["id"],
        schemas.LocationUpdate(
            latitude=25.0352844, longitude=121.4995813, osm_element_type="node", osm_element_id="3639530981"
        ),
    )
    assert updated["id"] == location["id"] and updated["latitude"] == 25.0352844
    assert updated["osm_url"] == "https://www.openstreetmap.org/node/3639530981"
    with pytest.raises(ValueError, match="latitude"):
        backend.update_location(trip["id"], location["id"], schemas.LocationUpdate(longitude=1.0))


def _second_stay_at(backend: TravelMcpBackend, trip_id: str, location_id: str) -> dict[str, Any]:
    stay = backend.create_stay(
        trip_id,
        schemas.StayCreate(
            location=schemas.LocationInput(existing_location_id=location_id),
            check_in_date="2054-11-05",
            check_out_date="2054-11-06",
        ),
    )
    backend.set_visibility(trip_id, "stay", stay["id"], "everyone", confirm=True)
    return stay


def test_merge_locations_over_mcp_makes_chosen_records_private_and_asks_about_the_rest(
    backend: TravelMcpBackend,
) -> None:
    ids = _published_trip_with_private_duplicates(backend)
    trip_id, hotel, inn = ids["trip"], ids["hotel"], ids["inn"]
    first, second = backend.list_stays(trip_id)[0], _second_stay_at(backend, trip_id, inn["id"])
    choose_first = [schemas.MergeRecordRef(kind="stay", id=first["id"])]

    preview = backend.merge_locations(trip_id, hotel["id"], [inn["id"]])
    assert {(r["kind"], r["id"]) for r in preview["duplicates"][0]["widened_records"]} == {
        ("stay", first["id"]),
        ("stay", second["id"]),
    }
    chosen = backend.merge_locations(trip_id, hotel["id"], [inn["id"]], make_private=choose_first)["duplicates"][0]
    assert chosen["widened"][0]["stays"] == 1
    assert [r["make_private"] for r in chosen["widened_records"] if r["id"] == first["id"]] == [True]

    # Hiding one stay still leaves the other widened: it needs the acknowledgement.
    with pytest.raises(ValueError, match="merge_widening_needs_acknowledgement") as refused:
        backend.merge_locations(trip_id, hotel["id"], [inn["id"]], confirm=True, make_private=choose_first)
    assert json.loads(str(refused.value))["duplicates"][0]["widened"][0]["stays"] == 1
    assert {s["id"]: s["visibility"] for s in backend.list_stays(trip_id)} == {
        first["id"]: "everyone",
        second["id"]: "everyone",
    }

    merged = backend.merge_locations(
        trip_id, hotel["id"], [inn["id"]], confirm=True, confirm_widening=True, make_private=choose_first
    )
    assert merged["applied"] is True
    assert {s["id"]: s["visibility"] for s in backend.list_stays(trip_id)} == {
        first["id"]: "private",
        second["id"]: "everyone",
    }
    with TestingSessionLocal() as session:
        (event,) = session.scalars(select(AuditEvent).where(AuditEvent.kind == AuditEventKind.LOCATION_MERGE))
    assert event.details["made_private"] == [{"kind": "stay", "id": first["id"]}]
    assert "label" not in str(event.details)


def test_merge_locations_over_mcp_needs_no_acknowledgement_when_every_record_is_chosen(
    backend: TravelMcpBackend,
) -> None:
    ids = _published_trip_with_private_duplicates(backend)
    trip_id, hotel, inn = ids["trip"], ids["hotel"], ids["inn"]
    (stay,) = backend.list_stays(trip_id)
    merged = backend.merge_locations(
        trip_id,
        hotel["id"],
        [inn["id"]],
        confirm=True,
        make_private=[schemas.MergeRecordRef(kind="stay", id=stay["id"])],
    )
    assert merged["applied"] is True and merged["duplicates"][0]["widened"] == []
    assert backend.list_stays(trip_id)[0]["visibility"] == "private"


def test_merge_locations_over_mcp_refuses_a_choice_the_preview_does_not_list(backend: TravelMcpBackend) -> None:
    ids = _published_trip_with_private_duplicates(backend)
    trip_id, hotel, inn = ids["trip"], ids["hotel"], ids["inn"]
    (stay,) = backend.list_stays(trip_id)
    stale = [schemas.MergeRecordRef(kind="visit", id=stay["id"])]
    for confirm in (False, True):
        with pytest.raises(ValueError, match="merge_private_choice_is_stale") as refused:
            backend.merge_locations(trip_id, hotel["id"], [inn["id"]], confirm=confirm, make_private=stale)
        assert json.loads(str(refused.value))["records"] == [{"kind": "visit", "id": stay["id"]}]
    assert len(backend.list_locations(trip_id)) == 2 and backend.list_stays(trip_id)[0]["visibility"] == "everyone"


def test_merge_areas_over_mcp_makes_chosen_records_private(backend: TravelMcpBackend) -> None:
    ids = _published_trip_with_private_duplicates(backend)
    trip_id, keep, duplicate = ids["trip"], ids["keep_area"], ids["duplicate_area"]
    (stay,) = backend.list_stays(trip_id)
    choice = [schemas.MergeRecordRef(kind="stay", id=stay["id"])]

    preview = backend.merge_areas(trip_id, keep["id"], [duplicate["id"]], make_private=choice)
    assert preview["duplicates"][0]["widened"] == []
    assert preview["duplicates"][0]["widened_records"][0]["make_private"] is True
    with pytest.raises(ValueError, match="merge_private_choice_is_stale"):
        backend.merge_areas(
            trip_id, keep["id"], [duplicate["id"]], make_private=[schemas.MergeRecordRef(kind="stay", id="nope")]
        )
    assert backend.list_stays(trip_id)[0]["visibility"] == "everyone"

    assert backend.merge_areas(trip_id, keep["id"], [duplicate["id"]], confirm=True, make_private=choice)["applied"]
    assert backend.list_stays(trip_id)[0]["visibility"] == "private"
    with TestingSessionLocal() as session:
        (event,) = session.scalars(select(AuditEvent).where(AuditEvent.kind == AuditEventKind.AREA_MERGE))
    assert event.details["made_private"] == [{"kind": "stay", "id": stay["id"]}]


def test_committed_create_survives_audit_outage_without_logging_payload(
    backend: TravelMcpBackend, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail_audit(*args: object, **kwargs: object) -> None:
        raise RuntimeError("synthetic-secret-payload")

    monkeypatch.setattr(backend, "_audit", fail_audit)
    with caplog.at_level(logging.ERROR):
        trip = backend.create_trip(schemas.TripCreate(title="Synthetic private title"))
    with TestingSessionLocal() as session:
        assert session.get(Trip, trip["id"]).title == "Synthetic private title"
        assert list(session.scalars(select(OwnerActivityEvent))) == []
    assert "MCP audit write failed for trip.create" in caplog.text
    assert "RuntimeError" in caplog.text
    assert "synthetic-secret-payload" not in caplog.text
    assert "Synthetic private title" not in caplog.text


def test_mcp_collection_tools_mirror_the_link_tools_and_hide_the_token(
    backend: TravelMcpBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "public_app_url", "https://travel.example.test/")
    trip = backend.create_trip(schemas.TripCreate(title="Collected"))
    created = backend.create_collection(schemas.CollectionCreate(label="Family"), confirm=True)
    assert "token" not in created
    added = backend.add_collection_member(
        created["id"], schemas.CollectionMemberCreate(trip_id=trip["id"]), confirm=True
    )
    member_id = added["members"][0]["id"]
    assert backend.preview_collection_member(created["id"], member_id)["title"] == "Collected"
    changed = backend.update_collection_member(
        created["id"], member_id, schemas.ShareScopeInput(trip=schemas.ShareScopeTripInput(title=False)), confirm=True
    )
    assert changed["members"][0]["scope"]["trip"]["title"] is False

    activated = backend.activate_collection(created["id"], schemas.ShareLinkActivateRequest(), confirm=True)
    assert activated["share_url"].startswith("https://travel.example.test/share/")
    token = activated["share_url"].rsplit("/", 1)[1]
    rotated = backend.rotate_collection(created["id"], schemas.ShareLinkActivateRequest(), confirm=True)
    assert rotated["share_url"] != activated["share_url"]
    for response in (backend.get_collection(created["id"]), *backend.list_collections()):
        assert "token" not in response and token not in json.dumps(response)
    with pytest.raises(ValueError):
        backend.revoke_collection(created["id"])  # needs confirmation
    assert backend.revoke_collection(created["id"], reason="Done", confirm=True)["state"] == "revoked"
    assert backend.remove_collection_member.__name__ == "remove_collection_member"


def test_audience_date_precision_is_set_and_followed_over_mcp_like_the_application(backend: TravelMcpBackend) -> None:
    trip_id = backend.create_trip(schemas.TripCreate(title="Precision"))["id"]
    area = backend.save_area(trip_id, schemas.AreaInput(label="Taipei", latitude=25.03, longitude=121.56))
    visit = backend.create_visit(
        trip_id, schemas.VisitCreate(area_id=area["id"], starts_on="2054-04-04", share_date_precision="month")
    )
    stay = backend.create_stay(
        trip_id, schemas.StayCreate(area_id=area["id"], check_in_date="2054-04-01", check_out_date="2054-04-05")
    )
    # A new record follows the audience; the compact list shows it, and an explicit value stays.
    assert stay["share_date_precision"] is None
    assert {row["id"]: row["share_date_precision"] for row in backend.list_visits(trip_id)} == {visit["id"]: "month"}
    assert backend.update_visit(trip_id, visit["id"], schemas.VisitUpdate(title="Market"))["share_date_precision"] == (
        "month"
    )
    for kind, record in (("visit", visit), ("stay", stay)):
        backend.set_visibility(trip_id, kind, record["id"], "everyone", confirm=True)

    # The audience setting goes through the same scope handling: a new public view reads by month.
    assert backend.get_public_projection_status(trip_id)["scope"]["defaults"] == {"date_precision": "month"}
    scope = schemas.ShareScopeInput(defaults=schemas.ShareScopeDefaultsInput(date_precision="day"))
    backend.set_public_projection_scope(trip_id, scope, confirm=True)
    backend.publish_public_projection(trip_id, confirm=True)
    preview = backend.preview_public_projection(trip_id)
    assert (preview["visits"][0]["starts_on"], preview["stays"][0]["starts_on"]) == ("2054-04", "2054-04-01")
    link = backend.create_share_link(trip_id, schemas.ShareLinkCreate(label="Family"), confirm=True)
    assert link["scope"]["defaults"] == {"date_precision": "month"}

    review = backend.follow_audience_date_precision(trip_id)
    assert review["applied"] is False and review["changed"] == {"visits": 1, "stays": 0}
    assert review["audiences"][0]["audience"] == "public" and review["audiences"][0]["widened"]["visits"] == 1
    with pytest.raises(ValueError, match="precision_widening_needs_acknowledgement") as refused:
        backend.follow_audience_date_precision(trip_id, confirm=True)
    assert json.loads(str(refused.value))["audiences"][0]["audience"] == "public"
    assert backend.get_visit(trip_id, visit["id"])["share_date_precision"] == "month"

    applied = backend.follow_audience_date_precision(trip_id, kinds=["visit"], confirm=True, confirm_widening=True)
    assert applied["applied"] is True
    assert backend.get_visit(trip_id, visit["id"])["share_date_precision"] is None
    assert backend.preview_public_projection(trip_id)["visits"][0]["starts_on"] == "2054-04-04"
    assert MCP_TOOL_CAPABILITIES["follow_audience_date_precision"] == {"effect": "write", "requires_confirmation": True}
    with TestingSessionLocal() as session:
        kinds = [event.kind for event in session.scalars(select(AuditEvent))]
        assert AuditEventKind.PRECISION_FOLLOW_AUDIENCE in kinds


def test_sharing_presets_are_reviewed_over_mcp_without_storing_anything(backend: TravelMcpBackend) -> None:
    trip_id = backend.create_trip(schemas.TripCreate(title="Presets"))["id"]
    area = backend.save_area(trip_id, schemas.AreaInput(label="Taipei", latitude=25.03, longitude=121.56))
    update = backend.create_travel_update(
        trip_id,
        schemas.TravelUpdateCreate(
            occurred_at=datetime(2054, 4, 4, 10, tzinfo=UTC), title="Arrived", body="Safe words.", area_id=area["id"]
        ),
    )
    visit = backend.create_visit(trip_id, schemas.VisitCreate(area_id=area["id"], title="Night market"))
    backend.set_visibility(trip_id, "visit", visit["id"], "everyone", confirm=True)
    link = backend.create_share_link(trip_id, schemas.ShareLinkCreate(label="Friends"), confirm=True)
    with TestingSessionLocal() as session:
        audited = len(list(session.scalars(select(AuditEvent))))

    # Both are read tools: no confirmation, and the manifest says so.
    for name in ("list_sharing_presets", "preview_sharing_preset"):
        assert MCP_TOOL_CAPABILITIES[name] == {"effect": "read", "requires_confirmation": False}
    catalog = backend.list_sharing_presets(trip_id)
    assert [item["id"] for item in catalog["presets"]] == ["story_only", "story_and_route", "planned_trip"]

    review = backend.preview_sharing_preset(trip_id, "story_only", audience=f"link:{link['id']}")
    assert review["applicable"] is True and review["audience"]["kind"] == "link"
    assert [(item["action"], item["id"]) for item in review["changes"]] == [
        ("promote", update["id"]),
        ("exclude", visit["id"]),
    ]
    assert review["comparison"]["added"] == {"travel_update": 1} and review["comparison"]["removed"] == {"visit": 1}
    assert review["requires_acknowledgement"] is False
    # The same review as the application API gives, through the shared handler.
    public = backend.preview_sharing_preset(trip_id, "story_only")
    assert public["audience"]["id"] == "public" and public["changes"][0]["action"] == "promote"
    assert {item["reason"] for item in public["left_as_is"]} == {"everyone_on_public_view"}

    with pytest.raises(ValueError, match="not found"):
        backend.preview_sharing_preset(trip_id, "story_only", audience="link:missing")
    with pytest.raises(ResponseValidationError, match="preset:literal_error"):
        backend.preview_sharing_preset(trip_id, "everything")

    # Nothing was stored: the update is still private, the link unchanged and no audit event was recorded.
    with TestingSessionLocal() as session:
        stored = session.get(TravelUpdate, update["id"])
        assert stored is not None and stored.visibility == Visibility.PRIVATE
    assert backend.get_share_link(trip_id, link["id"])["scope"] == link["scope"]
    with TestingSessionLocal() as session:
        assert len(list(session.scalars(select(AuditEvent)))) == audited


def test_a_sharing_preset_is_applied_over_mcp_with_the_same_rules_as_the_application(backend: TravelMcpBackend) -> None:
    trip_id = backend.create_trip(schemas.TripCreate(title="Presets"))["id"]
    area = backend.save_area(trip_id, schemas.AreaInput(label="Taipei", latitude=25.03, longitude=121.56))
    update = backend.create_travel_update(
        trip_id,
        schemas.TravelUpdateCreate(
            occurred_at=datetime(2054, 4, 4, 10, tzinfo=UTC), title="Arrived", body="Safe words.", area_id=area["id"]
        ),
    )
    link = backend.create_share_link(trip_id, schemas.ShareLinkCreate(label="Friends"), confirm=True)
    backend.activate_share_link(trip_id, link["id"], schemas.ShareLinkActivateRequest(), confirm=True)
    audience = f"link:{link['id']}"

    # A write tool: it needs the owner's confirmation, and the manifest says so.
    assert MCP_TOOL_CAPABILITIES["apply_sharing_preset"] == {"effect": "write", "requires_confirmation": True}
    review = backend.preview_sharing_preset(trip_id, "story_only", audience=audience)
    assert review["requires_acknowledgement"] is True
    with pytest.raises(ValueError, match="confirm"):
        backend.apply_sharing_preset(trip_id, "story_only", review["fingerprint"], audience=audience)
    with TestingSessionLocal() as session:
        assert session.get(TravelUpdate, update["id"]).visibility == Visibility.PRIVATE

    # The active link would newly receive the update: the same refusal as the application API, with the review.
    with pytest.raises(ValueError, match="preset_widening_needs_acknowledgement") as refused:
        backend.apply_sharing_preset(trip_id, "story_only", review["fingerprint"], audience=audience, confirm=True)
    assert json.loads(str(refused.value))["counts"] == {"travel_update": 1}
    with pytest.raises(ValueError, match="preset_preview_is_stale") as stale:
        backend.apply_sharing_preset(trip_id, "story_only", "0" * 16, audience=audience, confirm=True)
    assert json.loads(str(stale.value))["review"]["fingerprint"] == review["fingerprint"]

    result = backend.apply_sharing_preset(
        trip_id, "story_only", review["fingerprint"], audience=audience, confirm=True, confirm_widening=True
    )
    assert result["applied"] is True and result["review"]["preset"] == "story_only"
    # Custom for this link only (never everyone), labelled, and the link is shown without its capability token.
    with TestingSessionLocal() as session:
        assert session.get(TravelUpdate, update["id"]).visibility == Visibility.CUSTOM
    assert result["audience"]["applied_preset"] == "story_only" and "token" not in result["audience"]
    assert result["audience"]["preset_exceptions"]["count"] == 0
    assert backend.get_share_link(trip_id, link["id"])["applied_preset"] == "story_only"
    again = backend.preview_sharing_preset(trip_id, "story_only", audience=audience)
    unchanged = backend.apply_sharing_preset(
        trip_id, "story_only", again["fingerprint"], audience=audience, confirm=True
    )
    assert unchanged["applied"] is False
    with TestingSessionLocal() as session:
        (event,) = session.scalars(select(AuditEvent).where(AuditEvent.kind == AuditEventKind.SHARE_LINK_PRESET_APPLY))
        assert event.details["widening_acknowledged"] is True and "Arrived" not in json.dumps(event.details)

    created = backend.create_share_link(
        trip_id, schemas.ShareLinkCreate(label="Family", preset="story_only"), confirm=True
    )
    assert (
        created["applied_preset"] == "story_only" and created["scope"]["items"] == result["audience"]["scope"]["items"]
    )


def test_link_exclusions_work_over_mcp_like_the_application(backend: TravelMcpBackend) -> None:
    trip_id = backend.create_trip(schemas.TripCreate(title="Exclusions"))["id"]
    area = backend.save_area(trip_id, schemas.AreaInput(label="Taipei", latitude=25.03, longitude=121.56))
    visit = backend.create_visit(trip_id, schemas.VisitCreate(area_id=area["id"], title="Night market"))
    other = backend.create_visit(trip_id, schemas.VisitCreate(area_id=area["id"], title="Temple"))
    for record in (visit, other):
        backend.set_visibility(trip_id, "visit", record["id"], "everyone", confirm=True)
    backend.set_visibility(trip_id, "area", area["id"], "everyone", confirm=True)

    # The review is a read tool and stores nothing; it names what an excluded area also hides.
    assert MCP_TOOL_CAPABILITIES["preview_share_link_exclusions"] == {"effect": "read", "requires_confirmation": False}
    exclude = [schemas.ShareScopeItemInput(kind="area", id=area["id"])]
    review = backend.preview_share_link_exclusions(trip_id, exclude=exclude)
    assert {(item["kind"], item["id"]) for item in review["baseline"]} >= {("area", area["id"]), ("visit", visit["id"])}
    assert review["excluded"][0]["hides"] == {"visit": 2}
    assert review["also_hidden"] == {"visit": 2}

    link = backend.create_share_link(
        trip_id, schemas.ShareLinkCreate(label="Friends", scope=schemas.ShareScopeInput(exclude=exclude)), confirm=True
    )
    assert link["scope"]["exclude"] == [{"kind": "area", "id": area["id"]}]
    assert link["exclusions"]["excluded"][0]["hides"] == {"visit": 2}
    assert "token" not in link
    assert backend.preview_share_link(trip_id, link["id"])["visits"] == []
    backend.activate_share_link(trip_id, link["id"], schemas.ShareLinkActivateRequest(), confirm=True)

    # Removing the exclusion from a live link is refused until the owner has accepted what it shows.
    clear = schemas.ShareLinkUpdate(scope=schemas.ShareScopeInput(exclude=[]))
    with pytest.raises(ValueError, match="exclusion_widening_needs_acknowledgement") as refused:
        backend.update_share_link(trip_id, link["id"], clear, confirm=True)
    assert json.loads(str(refused.value))["counts"] == {"area": 1, "visit": 2}
    assert backend.get_share_link(trip_id, link["id"])["scope"]["exclude"] == link["scope"]["exclude"]
    accepted = schemas.ShareLinkUpdate(scope=schemas.ShareScopeInput(exclude=[]), confirm_widening=True)
    updated = backend.update_share_link(trip_id, link["id"], accepted, confirm=True)
    assert "exclude" not in updated["scope"] and updated["exclusions"]["excluded"] == []
    assert len(backend.preview_share_link(trip_id, link["id"])["visits"]) == 2
    with TestingSessionLocal() as session:
        event = session.scalars(
            select(AuditEvent).where(AuditEvent.kind == AuditEventKind.SHARE_LINK_SCOPE_CHANGE)
        ).one()
    assert event.details["exclusions"]["widened"] == {"area": 1, "visit": 2}

    # The public view is the baseline and takes no exclusions.
    with pytest.raises(ValueError, match="public view is the baseline"):
        backend.set_public_projection_scope(trip_id, schemas.ShareScopeInput(exclude=exclude), confirm=True)

    # A collection member uses the same scope and the same confirmation.
    collection = backend.create_collection(schemas.CollectionCreate(label="Family"), confirm=True)
    member = backend.add_collection_member(
        collection["id"],
        schemas.CollectionMemberCreate(trip_id=trip_id, scope=schemas.ShareScopeInput(exclude=exclude)),
        confirm=True,
    )["members"][0]
    assert member["exclusions"]["also_hidden"] == {"visit": 2}
    backend.activate_collection(collection["id"], schemas.ShareLinkActivateRequest(), confirm=True)
    with pytest.raises(ValueError, match="exclusion_widening_needs_acknowledgement"):
        backend.update_collection_member(
            collection["id"], member["id"], schemas.ShareScopeInput(exclude=[]), confirm=True
        )
    cleared = backend.update_collection_member(
        collection["id"], member["id"], schemas.ShareScopeInput(exclude=[]), confirm=True, confirm_widening=True
    )
    assert cleared["members"][0]["exclusions"]["excluded"] == []


def _document(trip_id: str, title: str) -> str:
    """A stored trip document, as the upload tool leaves it."""
    with TestingSessionLocal() as session:
        stored = StoredObject(
            owner_subject="owner-1",
            object_key=f"documents/{title}",
            sha256=title.encode().hex().ljust(64, "0"),
            byte_size=10,
            content_type="text/plain",
            state=ObjectState.AVAILABLE,
        )
        session.add(stored)
        session.flush()
        asset = DocumentAsset(
            owner_subject="owner-1",
            trip_id=trip_id,
            original_object_id=stored.id,
            document_kind=DocumentKind.BOOKING,
            title=title,
        )
        session.add(asset)
        session.commit()
        return asset.id


def test_stay_tools_attach_documents_through_the_shared_handlers(backend: TravelMcpBackend) -> None:
    trip = backend.create_trip(schemas.TripCreate(title="Exampleland 2054"))
    other = backend.create_trip(schemas.TripCreate(title="Elsewhere 2054"))
    area = backend.save_area(trip["id"], schemas.AreaInput(label="Taipei"))
    confirmation, voucher = _document(trip["id"], "confirmation"), _document(trip["id"], "voucher")
    foreign = _document(other["id"], "foreign")

    stay = backend.create_stay(
        trip["id"],
        schemas.StayCreate(
            area_id=area["id"],
            check_in_date="2054-11-17",
            check_out_date="2054-11-18",
            document_asset_ids=[confirmation],
        ),
    )
    assert stay["document_asset_ids"] == [confirmation]
    assert backend.get_stay(trip["id"], stay["id"])["document_asset_ids"] == [confirmation]
    assert backend.list_stays(trip["id"], compact=False)[0]["document_asset_ids"] == [confirmation]
    assert "document_asset_ids" not in backend.list_stays(trip["id"])[0]  # compact rows stay small, like routes

    kept = backend.update_stay(trip["id"], stay["id"], schemas.StayUpdate(notes="Quiet room"))
    assert kept["document_asset_ids"] == [confirmation]
    both = backend.update_stay(trip["id"], stay["id"], schemas.StayUpdate(document_asset_ids=[confirmation, voucher]))
    assert sorted(both["document_asset_ids"]) == sorted([confirmation, voucher])
    assert (
        backend.update_stay(trip["id"], stay["id"], schemas.StayUpdate(document_asset_ids=[]))["document_asset_ids"]
        == []
    )

    # The application's ownership check applies: another trip's document is refused and nothing is stored.
    with pytest.raises(Exception, match="unavailable"):
        backend.update_stay(trip["id"], stay["id"], schemas.StayUpdate(document_asset_ids=[foreign]))
    assert backend.get_stay(trip["id"], stay["id"])["document_asset_ids"] == []

    batch = backend.batch_create(
        trip["id"],
        BatchCreate(
            stays=[
                schemas.StayCreate(
                    area_id=area["id"],
                    check_in_date="2054-11-18",
                    check_out_date="2054-11-19",
                    document_asset_ids=[voucher],
                )
            ]
        ),
    )
    assert batch["stays"][0]["id"]
    assert [row["document_asset_ids"] for row in backend.list_stays(trip["id"], compact=False)].count([voucher]) == 1
