import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from limits import parse_many
from pydantic import AnyHttpUrl, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.request_limits import trusted_proxy_address


class Settings(BaseSettings):
    environment: str = "production"
    database_url: str = "sqlite:///./travel-api.db"
    oidc_issuer_url: str | None = None
    oidc_jwks_url: str | None = None
    oidc_audience: str = "travel-api"
    # Public PKCE client the Home Assistant integration signs in with. It is
    # advertised by GET /api/auth/oidc-config; it carries no secret.
    oidc_home_assistant_client_id: str = "travel-home-assistant"
    # Local-development-only shortcut that skips OIDC/JWKS verification: a
    # request whose bearer token equals this value is the fixed development
    # owner (app.core.auth.DEV_BYPASS_SUBJECT). Empty by default; startup refuses
    # it outside environment == "development". Same contract as the
    # DEV_AUTH_BYPASS_TOKEN of champagnefestival and worktime.
    dev_auth_bypass_token: str = ""
    # The canonical public URL of the MCP endpoint, trailing slash required, for
    # example https://travel.example.test/mcp/ (TRAVEL_MCP_RESOURCE_URL). Setting
    # it, together with oidc_issuer_url, mounts MCP over HTTP. It is advertised
    # verbatim as the protected-resource identifier (RFC 9728/8707) and is the
    # only audience MCP accepts. Ordinary API tokens (oidc_audience) never
    # authenticate MCP and the reverse. Same contract as MCP_RESOURCE_URL in
    # Daynest, Worktime and Champagnefestival.
    mcp_resource_url: str | None = None
    # Retired TRAVEL_MCP_BASE_URL and TRAVEL_MCP_AUDIENCE, read only so startup
    # can refuse a configuration that still uses them. Nothing else reads them.
    retired_mcp_base_url: str | None = Field(
        default=None, validation_alias="TRAVEL_MCP_BASE_URL", exclude=True, repr=False
    )
    retired_mcp_audience: str | None = Field(
        default=None, validation_alias="TRAVEL_MCP_AUDIENCE", exclude=True, repr=False
    )
    # In development a named subject makes stdio integration tests possible
    # without weakening production authentication.
    mcp_development_subject: str | None = None
    # The visitor-facing PWA origin. MCP runs without an HTTP request from
    # which it could otherwise determine where an unlisted visitor URL lives.
    # This points to Vite's default local origin in development; deployment
    # must set it to the public Travel application origin.
    public_app_url: AnyHttpUrl = AnyHttpUrl("http://localhost:5173")
    # Directory holding the built, data-free visitor shells (``frontend/dist``,
    # mounted read-only). ``GET /api/public/trip-shell/{slug}`` serves its
    # ``public.html`` with trip-specific link-preview metadata (#245).
    visitor_shell_dir: str | None = None
    # Explicit per-owner delivery mapping prevents one owner's private task
    # title from being mailed to another owner's address.
    task_alert_recipients: dict[str, str] = Field(default_factory=dict)
    task_alert_smtp_host: str | None = None
    task_alert_smtp_port: int = 587
    task_alert_smtp_username: str | None = None
    task_alert_smtp_password: str | None = None
    task_alert_email_from: str | None = None
    # Keys the one-way verifier stored for each unlisted share-link capability.
    # The raw token is also stored for owner recovery of the share URL. This
    # verifier does not protect against database or backup readers. The default
    # secret is allowed only in development; deployments must override it.
    share_link_secret: str = "development-only-change-me"
    # Path to a file holding the secret (a Docker secret in production), read
    # at startup. An explicit TRAVEL_SHARE_LINK_SECRET takes precedence.
    share_link_secret_file: str | None = None

    # Filesystem root for the local object-storage adapter. Production points
    # this at the backed-up VPS media volume; it is never a path inside Git.
    media_storage_root: str = "./media-storage"
    # Refuses a direct upload or a single provider-imported item larger than
    # this many bytes, before any bytes are written to storage.
    media_max_concurrent_uploads: int = Field(default=3, ge=1)
    media_max_upload_bytes: int = 200 * 1024 * 1024
    media_worker_url: str = ""
    media_worker_token_file: str = "/run/secrets/media_travel_token"
    media_worker_profile: Literal["travel-video-v1"] = "travel-video-v1"
    # The GoPro Cloud beta API is not generally available. The adapter exists
    # behind this flag so the product remains fully usable without it; no
    # code path may require it.
    gopro_cloud_enabled: bool = False
    google_oauth_client_id: str | None = None
    google_oauth_client_secret: str | None = None
    # Fernet key, kept outside Git and shared by every API process.
    provider_secret_key: str | None = None
    google_oauth_redirect_uri: str | None = None
    google_photos_picker_api_base: str = "https://photospicker.googleapis.com/v1"
    gopro_cloud_api_base: str = "https://api.gopro.com/cloud/v1"

    # Place search is owner-only.  The provider is deliberately named rather
    # than hard-coded so a self-hosted or contracted provider can replace
    # Nominatim without changing the HTTP contract.
    osm_place_search_provider: str = "nominatim"
    osm_place_search_api_base: str = "https://nominatim.openstreetmap.org"
    osm_place_search_user_agent: str = "Travel/0.1 (private place search)"
    osm_place_search_timeout_seconds: float = 5.0
    osm_place_search_cache_ttl_seconds: int = 300
    osm_place_search_cache_max_entries: int = 100

    # Base URL of the self-hosted LibreTranslate instance (tjorim/apps#252),
    # reached only over the internal network. Unset disables draft translation.
    # The total deadline covers queue wait, a cold start (about 15-30 s)
    # and every paragraph in the owner's request.
    translation_api_base: str | None = None
    translation_api_key_file: str | None = None
    translation_timeout_seconds: float = Field(default=120.0, gt=0)
    translation_connect_timeout_seconds: float = Field(default=5.0, gt=0)
    # One owner request is sent to the CPU-bound service in requests of about
    # this many characters, one at a time.
    translation_segment_characters: int = 1000

    # Per-client limits on the unauthenticated visitor delivery endpoints (#370), in "limits" notation such as
    # "300/minute" or "30/minute;300/hour". A published trip page fetches its files and map links one by one, so
    # these allow a busy page while still bounding bulk requests; an unlisted link, whose token can be probed,
    # gets the stricter default. Counters are in-process (see app.core.ratelimit).
    rate_limit_enabled: bool = True
    rate_limit_default: str = "300/minute"
    rate_limit_shared: str = "120/minute"
    # The one private address of the reverse proxy whose X-Real-IP names the client and
    # whose X-Forwarded-Proto sets the request scheme (TRAVEL_RATE_LIMIT_TRUSTED_PROXY_IP).
    # Empty keys every client on the socket peer and keeps its scheme.
    rate_limit_trusted_proxy_ip: str = ""

    # Failed bearer-token verifications one client may make on the owner API and the MCP route before it is refused
    # with 429 until the window ends (#46). Counters are in-process (see app.core.authlimit).
    auth_failure_limit: int = Field(default=20, ge=1)
    auth_failure_window_seconds: int = Field(default=60, ge=1)

    model_config = SettingsConfigDict(env_prefix="TRAVEL_", case_sensitive=False)

    @field_validator("rate_limit_default", "rate_limit_shared")
    @classmethod
    def validate_rate_limit_notation(cls, value: str) -> str:
        parse_many(value)
        return value

    @field_validator("rate_limit_trusted_proxy_ip")
    @classmethod
    def validate_trusted_proxy_ip(cls, value: str) -> str:
        return trusted_proxy_address(value)

    @model_validator(mode="before")
    @classmethod
    def load_share_link_secret_from_file(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("share_link_secret_file") and "share_link_secret" not in data:
            path = Path(data["share_link_secret_file"])
            try:
                secret = path.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise ValueError(f"TRAVEL_SHARE_LINK_SECRET_FILE {path} could not be read: {exc.strerror}") from exc
            data = {**data, "share_link_secret": secret}
        return data

    @model_validator(mode="after")
    def validate_no_dev_bypass_outside_development(self) -> Settings:
        if self.dev_auth_bypass_token and self.environment != "development":
            raise ValueError("TRAVEL_DEV_AUTH_BYPASS_TOKEN must not be set outside TRAVEL_ENVIRONMENT=development.")
        if self.provider_secret_key:
            Fernet(self.provider_secret_key.encode())
        return self

    @model_validator(mode="after")
    def validate_share_link_secret_outside_development(self) -> Settings:
        if self.share_link_secret == "development-only-change-me" and self.environment != "development":
            raise ValueError(
                "TRAVEL_SHARE_LINK_SECRET (or TRAVEL_SHARE_LINK_SECRET_FILE) must override the default "
                "outside TRAVEL_ENVIRONMENT=development."
            )
        return self

    @model_validator(mode="after")
    def validate_place_search_contact_outside_development(self) -> Settings:
        if self.environment != "development" and not re.search(
            r"(?:https?://[^\s()]+|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,})", self.osm_place_search_user_agent
        ):
            raise ValueError(
                "TRAVEL_OSM_PLACE_SEARCH_USER_AGENT must identify Travel with a contact email or URL "
                "outside TRAVEL_ENVIRONMENT=development."
            )
        return self

    @field_validator("mcp_resource_url")
    @classmethod
    def validate_mcp_resource_url(cls, value: str | None) -> str | None:
        """Require the canonical public MCP URL, so the audience can be compared byte for byte."""
        if not value:
            return None
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.path != "/mcp/"
            or parts.query
            or parts.fragment
            or parts.username is not None
            or parts.password is not None
            or value != parts.geturl()
        ):
            raise ValueError("TRAVEL_MCP_RESOURCE_URL must be a canonical HTTP(S) URL ending in /mcp/")
        return value

    @model_validator(mode="after")
    def validate_retired_mcp_settings(self) -> Settings:
        """Fail loudly instead of silently unmounting MCP or binding it to another audience."""
        if self.retired_mcp_base_url and not self.mcp_resource_url:
            raise ValueError(
                "TRAVEL_MCP_BASE_URL is no longer read: set TRAVEL_MCP_RESOURCE_URL to the canonical "
                "https://<host>/mcp/ URL."
            )
        if self.retired_mcp_audience:
            raise ValueError(
                "TRAVEL_MCP_AUDIENCE is no longer read: MCP tokens must carry TRAVEL_MCP_RESOURCE_URL as their audience."
            )
        return self

    @model_validator(mode="after")
    def validate_mcp_requires_api_audience(self) -> Settings:
        """Keep MCP and REST tokens apart: an empty or equal TRAVEL_OIDC_AUDIENCE would let one pass for the other."""
        if self.mcp_resource_url and not self.oidc_audience:
            raise ValueError(
                "TRAVEL_OIDC_AUDIENCE must be set when TRAVEL_MCP_RESOURCE_URL is: "
                "without it the REST API accepts MCP tokens."
            )
        if self.mcp_resource_url and self.mcp_resource_url == self.oidc_audience:
            raise ValueError("TRAVEL_OIDC_AUDIENCE must differ from TRAVEL_MCP_RESOURCE_URL.")
        return self


settings = Settings()
