# Travel application backend

The backend exposes the Travel application through FastAPI and an
owner-authenticated MCP server. MCP tools use the application's typed owner
handlers and storage services; they do not read the static archive's JSON,
documents, or protected files directly.

## Setup

Requirements: [uv](https://docs.astral.sh/uv/) (it installs the Python version from `.python-version`).

```bash
cd backend
uv sync --all-groups --locked   # creates .venv with the runtime and dev dependencies
```

Configuration comes from `TRAVEL_*` environment variables (see [Configuration](#configuration)). The video work needs
`ffmpeg`/`ffprobe`; CI installs the pinned binaries named in the `Dockerfile`.

## Run

With `TRAVEL_ENVIRONMENT=development` and no `TRAVEL_DATABASE_URL` the backend uses a SQLite file, `travel-api.db`,
built from the models instead of the migrations:

```bash
export TRAVEL_ENVIRONMENT=development
export TRAVEL_DEV_AUTH_BYPASS_TOKEN=dev   # any string; send it as `Authorization: Bearer dev`
uv run python -m app.db.dev_schema           # create the tables (--reset rebuilds the file after a model change)
uv run uvicorn app.main:app --reload
```

For PostgreSQL, Keycloak and Caddy start the local stack from the repository root with `docker compose up`.

## Test

```bash
uv run pytest
uv run pytest --cov    # what CI runs: fails below the `fail_under` coverage floor in pyproject.toml
```

Most of the suite uses SQLite and needs no services. The `*_postgres.py` tests skip unless a PostgreSQL database is
configured, and the media tests need `ffmpeg` on `PATH`. `tests/test_openapi_snapshot.py` fails when
`../frontend/openapi.json` is stale (see [API contract](#api-contract)).

The tests mirror `app/` (`tests/routers`, `tests/services`, `tests/core`, `tests/db`, `tests/middleware`, `tests/schemas`,
`tests/mcp`); migration, golden-file and cross-cutting tests stay at the top of `tests/`. The package layout of `app/` and
where new code goes are described in [docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md#backend-backendapp).

## Lint and type-check

```bash
uv run ruff check .
uv run ruff format --check .     # `uv run ruff format .` to rewrite
uv run ty check .
```

## Migrations

Alembic revisions live in `alembic/versions/`; never edit an applied revision. Production runs on PostgreSQL, so verify
schema changes there rather than on the SQLite development database:

```bash
# Local migration checks use development mode, as CI does. Production supplies its secret.
export TRAVEL_ENVIRONMENT=development
export TRAVEL_DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/travel
uv run alembic upgrade head      # apply migrations
uv run alembic check             # fail when the models and migrations disagree
uv run alembic downgrade base    # the cycle CI runs against PostgreSQL
uv run alembic revision --autogenerate -m "describe the change"
```

See [Deployment and rollback](#deployment-and-rollback) for how production upgrades run.

## API contract

The response models are the source of truth for the frontend's API types:

```bash
uv run python -m app.openapi_export   # writes ../frontend/openapi.json (run `pnpm api:generate` in frontend/ for the types)
```

See "API contract" in the repository's [AGENTS.md](../AGENTS.md) for the full workflow. The route reference and the
behaviour behind each group of routes follow in [API reference](#api-reference).

## API reference

Owner-only translation drafts use the configured private
`TRAVEL_TRANSLATION_API_BASE`. In production,
`TRAVEL_TRANSLATION_API_KEY_FILE=/run/secrets/translation_travel_token` supplies
the native JSON `api_key`; an unreadable/invalid configured file fails closed.
Local unauthenticated engines may omit the file setting. Connection timeout is
five seconds (`TRAVEL_TRANSLATION_CONNECT_TIMEOUT_SECONDS`); the 120-second default
`TRAVEL_TRANSLATION_TIMEOUT_SECONDS` covers queue wait and all paragraph requests.
The caller disables ambient proxies, redirects and automatic retries. Fixed
`translation_failed code=…` logs and INFO `translation_completed duration_ms=…`
timing contain no content, credentials or URLs. Coordinate caller release with
Apps before activating required engine keys; publication rules are unaffected.

Application routes use the unversioned `/api` prefix. Owner routes require a
bearer token whose validated OpenID Connect `sub` matches the trip owner:

| Method | Route | Purpose |
|---|---|---|
| `GET`, `POST` | `/trips` | List the caller's trips (newest first, at most 100 per page: `limit`, `offset`, `q`) as summaries with no embedded record, or create a private trip. |
| `GET`, `PATCH`, `DELETE` | `/trips/{trip_id}` | Read, edit, or remove an owned trip. The response holds the trip's own fields and cover, not its records. |
| `GET` | `/trips/{trip_id}/travel-updates` | List the trip's reisupdates in chronological order (`q`, `limit`, `offset`); `latest=N` returns only the newest N, still oldest first. |
| `GET` | `/trips/{trip_id}/overview` | Owner-only review: counts per kind, visibility per kind, what the public page and each draft or active link receive, and warnings (an active audience receiving nothing, shared trip dates, planning words such as "concept" in a visible label, records without a map point because their area is not shared, undated visits duplicating dated ones). |
| `GET`, `POST` | `/trips/{trip_id}/visits` | List or add a visit (a stop): an area, or a location in one (`area_id` or `location`), with optional days (`starts_on`, `ends_on`), local times (`start_time`, `end_time`), kind (free or work), an owner-only `status` (`idea`, `planned` — the default — or `confirmed`; never shared, so planning state stays out of titles and area labels), private `notes` and a `summary` for visitors. Times stay private unless `share_time` is set, and are then shared only with full dates. |
| `GET`, `PATCH`, `DELETE` | `/trips/{trip_id}/visits/{visit_id}` | Read, edit or remove a visit. Visits are listed by day, then time, then creation (undated last). |
| `POST` | `/trips/{trip_id}/travel-updates` | Add a reisupdate, the one record for something that happened. Its private part (`private_notes`, the `location`, attached `media_asset_ids`) is never shared; its shared part (title, `body`, date, area) reaches visitors only as its `visibility` allows: `private` (the default), `everyone` or `custom`. |
| `PATCH`, `DELETE` | `/trips/{trip_id}/travel-updates/{update_id}` | Edit or remove a reisupdate. Leaving `custom` or deleting it withdraws it from every live scope. |
| `PUT` | `/trips/{trip_id}/visibility/{kind}/{record_id}` | Choose `private`, `everyone` or `custom` for any shareable record (area or location, stage, route, stay, reisupdate, approved photo copy). The reason is returned when a record cannot be shared yet. |
| `PATCH` | `/trips/{trip_id}/locations/{location_id}` | Give a location its public name and area, and choose whether its address is shared; a location cannot be shared without a public name. Moving a location to another area moves the route ends and visits at it along. |
| `GET`, `POST` | `/trips/{trip_id}/areas` | List or save areas: cities and regions, private until shared. |
| `PATCH`, `DELETE` | `/trips/{trip_id}/areas/{area_id}` | Edit an area (for example its time zone) or remove one nothing uses. |
| `GET`, `POST` | `/trips/{trip_id}/routes` | List or add a route: how the trip gets from one area to another, by a travel mode (flight, train, bus, ferry, car, bike, walk or other). Only the mode and the two areas (`departure_area_id`, `arrival_area_id`, or an area implied by a `departure_location`/`arrival_location`) are required; exact locations, a schedule, carrier/booking details, attached documents and a drawn GeoJSON `geometry` are optional. The application takes no recorded GPS data. |
| `GET`, `PATCH`, `DELETE` | `/trips/{trip_id}/routes/{route_id}` | Read, edit or remove a route. |
| `GET`, `POST` | `/trips/{trip_id}/stays` | List or add an owner-only stay: its nights, city/area and, once chosen, the accommodation. |
| `GET`, `PATCH`, `DELETE` | `/trips/{trip_id}/stays/{stay_id}` | Read, edit or remove a stay. |
| `GET`, `POST` | `/trips/{trip_id}/trip-tasks` | List or add an owner-only booking/preparation task with optional HTTPS links. |
| `GET`, `PATCH`, `DELETE` | `/trips/{trip_id}/trip-tasks/{task_id}` | Read, complete/reopen, edit or remove a task. |
| `POST` | `/trips/{trip_id}/places/search` | Owner-only OSM search; returns attribution and a selected-result snapshot. |
| `POST` | `/trips/{trip_id}/places/reverse` | Owner-only, explicit coordinate-to-place suggestion; never writes a place. |
| `GET`, `POST` | `/trips/{trip_id}/locations` | List or save owner-only locations. |
| `GET` | `/trips/{trip_id}/locations/{location_id}/navigation` | Generate an owner-authorized exact Google Maps destination for a location. |
| `PUT` | `/trips/{trip_id}/public-projection` | Replace the trip's public scope; live immediately if already published. |
| `POST` | `/trips/{trip_id}/public-projection/preview` | Render the current scope for owner review (`no-store`), no gate. |
| `POST` | `/trips/{trip_id}/public-projection/publish` | Start serving the trip publicly at its current scope. |
| `POST` | `/trips/{trip_id}/public-projection/unpublish` | Stop serving the trip publicly. |
| `GET` | `/trips/{trip_id}/public-projection` | Read the current scope and publish state. |
| `POST`, `GET` | `/trips/{trip_id}/share-links` | Create or list named unlisted share links. |
| `GET`, `PATCH` | `/trips/{trip_id}/share-links/{link_id}` | Read, or edit a link's label/scope (draft or active; live once active). |
| `POST` | `/trips/{trip_id}/share-links/{link_id}/preview` | Render a link's current scope for owner review, no gate. |
| `POST` | `/trips/{trip_id}/share-links/{link_id}/activate` | Mint the capability token for a draft link (returned once). |
| `POST` | `/trips/{trip_id}/share-links/{link_id}/revoke` | Immediately invalidate an active link's token. |
| `POST` | `/trips/{trip_id}/share-links/{link_id}/rotate` | Revoke the current token and issue a fresh one for the same scope. |
| `GET` | `/public/trips/{slug}` | Anonymous: read the trip's current public scope, rendered live. |
| `GET` | `/shared/{token}` | Anonymous: exchange a valid, unexpired, non-revoked capability for its current scope, rendered live. |
| `GET` | `/public/trips/{slug}/navigation/{local_id}` | Redirect a selected public projection navigation marker to Google Maps. |
| `GET` | `/shared/{token}/navigation/{local_id}` | Redirect a selected unlisted projection navigation marker to Google Maps. |
| `POST` | `/trips/{trip_id}/media/uploads` | Direct device upload (multipart); the durable fallback path, always available. |
| `GET` | `/trips/{trip_id}/media` | List the trip's owner-only media assets. |
| `POST` | `/trips/{trip_id}/media/travel-update-candidates` | Calculate transient travel-update-review groups for media explicitly selected by the owner; never writes canonical data. |
| `GET`, `DELETE` | `/trips/{trip_id}/media/{media_id}` | Read or soft-delete a media asset. |
| `GET` | `/trips/{trip_id}/media/{media_id}/original` | Owner-only, `no-store` original file delivery. |
| `POST`, `GET` | `/trips/{trip_id}/media/{media_id}/derivatives` | Generate or list stripped/resized derivatives for share/static-export/owner-preview. |
| `DELETE` | `/trips/{trip_id}/media/{media_id}/derivatives/{derivative_id}` | Permanently remove a generated derivative and withdraw it from every live share scope. |
| `POST` | `/trips/{trip_id}/media/{media_id}/derivatives/{derivative_id}/approve` | Owner review sign-off; only an approved derivative may ever be referenced by a share scope. |
| `GET` | `/trips/{trip_id}/media/{media_id}/derivatives/{derivative_id}/file` | Owner-only, `no-store` derivative file delivery. |
| `POST`, `GET` | `/documents/uploads`, `/documents` | Upload (optionally filed under `trip_id`) and list the owner's documents (`trip_id` or `unfiled` filters). Documents have no share scope or visitor representation. |
| `GET`, `PATCH`, `DELETE` | `/documents/{document_id}` | Read, edit (title, kind, filing under a trip) or permanently delete a document and its stored file. |
| `GET` | `/documents/{document_id}/original` | Owner-only, `no-store` original file delivery. |
| `POST`, `GET`, `PATCH`, `DELETE` | `/trips/{trip_id}/documents...`, `/library/documents...` | Deprecated aliases of `/documents`, kept for one release (the first fixes the trip, the second calls `trip_id` `linked_trip_id`); the same service answers. |
| `POST` | `/trips/{trip_id}/media/imports/{provider}/sessions` | Start a Google Photos Picker or GoPro Cloud selection session. |
| `POST` | `/trips/{trip_id}/media/imports/{provider}/sessions/{session_id}/complete` | Import every item the owner selected; safe to retry after a partial failure. |
| `GET` | `/provider-tokens` | Owner-only non-secret status. Google Photos is available only when OAuth credentials, redirect URI and encryption key are configured; GoPro Cloud remains unavailable pending its beta OAuth contract. |
| `POST` | `/provider-tokens/google_photos_picker/oauth/start`, `/provider-tokens/google_photos_picker/oauth/complete` | Start Google consent and exchange the returned code, with owner-bound one-time state and PKCE. |
| `DELETE` | `/provider-tokens/{provider}` | Disconnect. Google OAuth disconnect also revokes its refresh token at Google. |

Trip tasks accept an optional `remind_at` timestamp. `due_date` only sorts
tasks. A scheduled worker creates owner-only inbox items at
`GET /trips/{trip_id}/task-alerts`; the owner can mark one read with
`PATCH /trips/{trip_id}/task-alerts/{alert_id}/read`. Run the worker with
`uv run python -m app.task_alerts` from `backend/`. It is safe to run repeatedly;
the VPS scheduler is tracked in [apps#230](https://github.com/tjorim/apps/issues/230).

The same worker sends each new inbox alert by email when SMTP and a recipient
are configured. Set `TRAVEL_TASK_ALERT_SMTP_HOST`,
`TRAVEL_TASK_ALERT_EMAIL_FROM`, and `TRAVEL_TASK_ALERT_RECIPIENTS` (a JSON
mapping from authenticated owner subject to email address). Optional settings
are `TRAVEL_TASK_ALERT_SMTP_PORT`, `TRAVEL_TASK_ALERT_SMTP_USERNAME`, and
`TRAVEL_TASK_ALERT_SMTP_PASSWORD`. STARTTLS is required. Email delivery is
recorded and retried up to five times; if SMTP succeeds but the database
commit fails, a retry may send a duplicate. No email is sent for an owner
without a configured address.

Travelers check ticket availability and make bookings themselves. A task
reminder never claims that tickets are available or makes a booking.
### Nights, local times and trip dates

A stay is the set of nights slept at one accommodation: `check_in_date` is
the first night and `check_out_date` the departure morning, so it covers
every night from check-in up to, but not including, check-out. Both dates and
the optional `check_in_time`/`check_out_time` are local to the stay. Every
stay has an `area` and, once an accommodation is chosen, a `location` in it.
While the accommodation is still being chosen, send only `area_id`: the stay is
filed under that area alone and no location (placeholder or otherwise) is
created, `location` is `null` in every response and the export, and
`property_name` stays empty. A `location` settles the area; an `area_id` sent
with it must be that location's own (`that_location_is_not_in_the_chosen_area`).
Setting `location` to `null` later returns a stay to its area; `area_id` alone
moves the stay and keeps its location only when it is already in that area.

A route's day comes first: `departs_on` is the local departure day, in the
departure time zone, and can be set on its own ("on 5 December, no train yet").
A route's optional schedule is stored as UTC instants plus each end's IANA time
zone, and comes as a pair: both times or neither, and only with a day. With a
departure time, `departs_on` is derived from it (in the departure zone, else the
departure area's, else UTC) and a different day is refused; clearing the times
keeps the day. Send `departs_at`/`arrives_at` without an offset together with
`departure_timezone`/`arrival_timezone` to enter local wall-clock times such
as "AMS 10:40 → TPE 06:25 the next day"; a time with an explicit offset is
used as-is. Responses always carry the UTC offset.
Visitors read a route's day at the audience's date setting, like every other date
([#262](../docs/decisions/36-privacy-sharing-offline-policy.md#routes-follow-the-audiences-date-setting-262)):
`departs_on` is delivered as `YYYY-MM-DD`, `YYYY-MM` or `YYYY` with a `date_precision`, the
departure and arrival times only to an audience that reads days, and an audience without a setting keeps
the full day.

An area (city or region) can carry an IANA `timezone`; edit it with
`PATCH /trips/{trip_id}/areas/{area_id}`. Stays inherit it through
their location's area, so the owner PWA can tell where the plan puts the owner
at any moment and show the live local time there, daylight saving included.
The zone is owner-only and never part of a shared projection.

A trip's `starts_on`/`ends_on` are owner-only local dates. A share scope can
include them with `trip.dates` set to `day`, `month` or `year`; the
projection then truncates both dates to that precision. An audience can also cap
every date it shows with `defaults.date_precision` in its scope, and a visit, stay or update's
own `share_date_precision` (`null` follows the audience) can only make a date coarser:
the coarser value always wins, with `month` when neither is set (see
`docs/domain-model.md`). `POST /trips/{trip_id}/date-precision/follow-audience` (MCP
`follow_audience_date_precision`) sets visits' and stays' own value to `null` in bulk,
previewing first which live audiences would read finer dates.

A hidden link or collection member starts from the public baseline (every record set to
`everyone`) and can leave individual `everyone` records out of it with `exclude` in its share scope
(`{"kind", "id"}` entries, next to the `custom` `items`). It is optional and additive: a scope stored
without it delivers exactly what it did before, a save that leaves it out keeps the stored list, and
`[]` or `null` clears it. Excluding a record also hides, for that audience only, everything that
depends on it: an area hides the locations in it and the visits, stays, routes and updates that use
it; a location hides what uses it; an update hides its photos; an excluded cover photo leaves the
audience without a cover. `POST /trips/{trip_id}/share-scope/exclusion-review` (MCP
`preview_share_link_exclusions`) lists the records an audience may exclude and what each exclusion
also hides, storing nothing; the link and collection member responses carry the same `exclusions`
summary, and the overview reports `excluded` and `excluded_also_hides` per link. The public view
refuses `exclude` (422 `scope_exclusion_not_allowed`). Removing an exclusion from an active link or
collection member shows its visitors more, so the save is refused with 409
`exclusion_widening_needs_acknowledgement` until `confirm_widening` is sent (a field of the
share-link update, a query parameter of `PUT /collections/{id}/members/{member_id}`, an MCP
argument). The change is audited with record ids and counts only.

A sharing preset (`story_only`, `story_and_route`, `planned_trip`, [#241](../docs/decisions/241-sharing-presets.md))
is a template over those same mechanisms for one audience (the public view, a hidden link or a collection
member): `GET /trips/{trip_id}/sharing-presets` lists the definitions, `POST …/preset/review` reviews one without
storing anything and `POST …/preset` applies a reviewed one (`fingerprint`, `confirm_widening`, `If-Match`; 409
`preset_preview_is_stale`, `preset_too_large` and `preset_widening_needs_acknowledgement`). MCP: `list_sharing_presets`
and `preview_sharing_preset` (read) and `apply_sharing_preset` (write, `confirm`) call the same handlers. A preset
writes no `everyone`, changes no other audience and adds no field to any allowlist; see
[the domain model](../docs/domain-model.md#sharing-presets).

`GET /api/health/liveness` answers `{"status": "alive"}` without touching a dependency. `GET /api/health/readiness` answers
`{"status": "ready"}`, or 503 `{"status": "not_ready"}` when the database or the OIDC signing keys are unreachable. `GET /api/health`
reports the version and commit, links both probes and checks database connectivity (503 when it is unavailable, which the image's
`HEALTHCHECK` relies on). Every response carries an `X-Request-ID` (the caller's own when it is a short token of letters, digits and
`._:-`, else a new UUID) and each request logs one JSON line on `travel.access` with `request_id`, `method`, `route` (the route
template, never the raw path), `status_code` and `latency_ms`. `GET /api/auth/oidc-config` is unauthenticated, like Worktime's and Champagnefestival's. It returns the issuer,
authorization, token and end-session URLs from the provider's `/.well-known/openid-configuration` (cached per
issuer, failures not cached) plus the public Home Assistant client ID. It returns 503 when `TRAVEL_OIDC_ISSUER_URL`
is unset (`oidc_validation_is_not_configured`) or discovery fails (`oidc_discovery_failed`). FastAPI publishes the full
OpenAPI description at `/openapi.json` and interactive development docs at
`/docs`; production routing may choose not to expose the latter.

Ownership is an API boundary, not a client convention: a non-owner receives
`404` for an owned resource. Browser delivery uses only the scoped
public/unlisted projection routes above, per
[#42](https://github.com/tjorim/travel-private/issues/42).
The live browser route and request sequence are defined in
[the browser contract](../docs/decisions/103-live-browser-route-contract.md).

### Scoped public and unlisted publication links

A public or unlisted view never serializes a full trip: it always renders
live from current trip data, filtered to an explicit scope (which route
stages and other items, and title/summary fields the owner selected; a reisupdate's own visibility decides who receives it). Both the scope
and the content it selects are live — an owner can add, remove, or edit the
underlying items at any time, public or already-shared-and-active alike, and
visitors see the change on their next request with no separate republish
step. What *is* gated, and requires a deliberate owner action, is only
whether a page is being served at all: `publish`/`unpublish` for the public
view, and `activate`/`revoke`/`rotate` for a named unlisted link, since those
are the actions that turn access on or off rather than adjust what an
already-granted audience sees. A named unlisted link additionally gets a
256-bit capability token (`secrets.token_urlsafe(32)`) minted at `activate`;
only a keyed HMAC-SHA256 verifier is stored, the raw token is returned once
(at activation or rotation), and it must be handled like a credential (never
logged, analytics-tracked, or placed in page markup). Revoking or rotating a
link, or its expiry (1-90 days, default 30; an owner can explicitly choose no
expiry), is enforced on every
`/shared/{token}` request — there is no separate cache to invalidate because
delivery always re-checks live link state, and the response headers
(`Cache-Control: no-store, private`, `X-Robots-Tag: noindex, noarchive`,
`Referrer-Policy: no-referrer`) apply identically to a valid, expired,
revoked, or unknown token so a probe cannot be distinguished by caching or
indexing behavior.
Public projection responses also use `Cache-Control: no-store` so the next
browser load checks the current publication state and scope.

### Failed authentication limit

A client that sends 20 bearer tokens that fail verification within 60 seconds
(`TRAVEL_AUTH_FAILURE_LIMIT`, `TRAVEL_AUTH_FAILURE_WINDOW_SECONDS`) is refused
with `429`, `rate_limited` and `Retry-After` on the owner API and the MCP route
until its window ends, before its token is parsed. Successful requests, missing
tokens and identity-provider outages never count. The client key, worker-local
counters and bounded memory are described in
[ADR 46](../docs/decisions/46-failed-authentication-limit.md) (#46).

### Visitor rate limits

The anonymous delivery routes are rate limited per client with FastAPI dependencies and `limits`
(`app/core/ratelimit.py`, #189). All `/public/*` routes share one counter
(`TRAVEL_RATE_LIMIT_DEFAULT`) and all `/shared/{token}*` routes another, with a
stricter limit (`TRAVEL_RATE_LIMIT_SHARED`), so probing different tokens, files
or navigation targets counts together. Owner routes are not limited. A throttled
request gets `429`, the `rate_limited` error descriptor, `Retry-After` and the
same privacy headers as that route's `404`; the response never contains the
slug or token. Explicit JSON, redirect, file and error responses also retain
`X-RateLimit-Limit`, `X-RateLimit-Remaining` and `X-RateLimit-Reset`. Multiple
windows report the longest exhausted retry time.

The client is the socket peer. Only when that peer is exactly
`TRAVEL_RATE_LIMIT_TRUSTED_PROXY_IP` (the Caddy container's fixed address) and
sends one well-formed `X-Real-IP` value is that value used instead, so no other
peer, private or public, can choose its own counter. IPv4-mapped IPv6 forms are
compared and counted as IPv4, and IPv6 clients are counted per /64. Behind a
proxy both halves are needed: the proxy sets `X-Real-IP` to the client address
on every proxied route (see [`Caddyfile.example`](../Caddyfile.example)) and
the setting names the proxy; otherwise every visitor shares the proxy's
address. The server must keep the socket peer, so run uvicorn with
`--no-proxy-headers`, as `backend/Dockerfile` does.

The same peer, and only it, also sets the request scheme: when it sends
`X-Forwarded-Proto` exactly once, as `http` or `https`, slash redirects and any
generated URL use that scheme (`app/core/forwarded_proto.py`, #497). The client
address and host are not taken from forwarding headers, and this works with rate
limiting switched off. Without the setting a proxy that terminates TLS leaves
those URLs on `http://`. Caddy's `reverse_proxy` sends the header itself.

Counters are held in process memory. Each uvicorn worker would keep its own, so
the effective limit is multiplied by the worker count and a restart clears
them. `backend/Dockerfile` runs one worker; running more requires moving the
counters to shared storage first.

### Private place search and navigation

`POST /trips/{trip_id}/places/search` and the explicit coordinate-to-place
`POST /trips/{trip_id}/places/reverse` are owner-only and default to the
Nominatim OpenStreetMap search backend. Each returns a selectable result with
OpenStreetMap
attribution, a durable OSM `(element type, element ID)` reference, and the
owner-selected display snapshot; Nominatim's result-local `place_id` is never
stored as an application identifier. Saving the selected result creates an
owner-only location, including its canonical OSM URL, address, coordinates and viewport.
Existing OSM references receive their URL when the location migration runs.
Nominatim requests prefer English names for both search and reverse lookup;
when an English name is unavailable, Nominatim uses the available OSM name.
A reverse lookup is only a suggestion: it does not create or attach a place. It
is intended for an owner-confirmed media-EXIF suggestion flow (#52), never for
automatic capture or canonical writes.

A reisupdate can explicitly reference up to twelve owner-only `media_asset_ids`.
These attachments are private editing context, distinct from share
derivatives: they cannot be put in a public or unlisted scope. An owner
may use an attached photo's capture time as a date suggestion or send its GPS
to the explicit reverse endpoint, then choose a returned place before saving
the reisupdate. Neither action creates or changes a reisupdate or location
on its own.

`POST /trips/{trip_id}/media/travel-update-candidates` adds a separate review
step for a set of media the owner selected. It calculates, but does not
persist, candidate travel updates using a two-hour window anchored at each
group’s first capture time. GPS readings within 500 m share an explicit
option; readings outside that threshold remain separate choices, and media
with no capture time or GPS is omitted rather than guessed into a travel
update. The response is owner-only and cannot be referenced from a share
scope. Choosing a candidate can only prefill a local reisupdate draft or
explicitly attach the selected private media to an existing reisupdate.
Looking up its GPS still requires the owner to invoke the normal
reverse-geocode endpoint and select the result.

Search text can itself be sensitive. The service sends it only to the
configured provider over HTTPS; it does not log it and keeps results only in a
bounded in-process TTL cache. It intentionally has no database-backed cache,
so restarting the app drops cached confidential queries. The provider registry
is replaceable through `TRAVEL_OSM_PLACE_SEARCH_PROVIDER`; deployments that
need a self-hosted or contracted provider register its factory without changing
the API response contract. Configure a provider-specific user agent and abide
by that provider's acceptable-use and retention terms.

An owner can receive an exact Google Maps destination from the owner route.
Public and unlisted projections instead contain only opaque, projection-local
`navigation` markers. An area marker redirects to a textual city-level
target. A location marker exists only when a scope item explicitly grants
`{"kind":"location", "id":"…", "fields":["navigation"]}`; its
OSM ID, address, coordinates, viewport, display snapshot and Google URL never
appear in the projection. The server resolves that marker and emits the Google
redirect only after checking the public surface or unlisted capability. A
missing, revoked, expired or out-of-scope marker is `404`.

### Media ingestion

Every imported or uploaded file goes through the same copy-verify-record
pipeline (`app/services/media/ingest.py`) regardless of source: bytes are hashed,
written to Travel-controlled object storage (`app/services/storage.py`; a local
filesystem adapter in dev/test, the backed-up VPS media volume in
production), and re-read to verify the checksum before a `MediaAsset` row
ever references them. A provider URL or a device's local file handle is
never the servable reference — `file_url` in every response is always an
owner-authenticated delivery route.

- **Direct device upload** (`POST .../media/uploads`) is the durable
  fallback: it needs neither Google nor GoPro and copies the uploaded bytes
  straight into storage.
- **Google Photos Picker import** starts a session
  (`POST .../media/imports/google_photos_picker/sessions`) that returns a
  `picker_uri` for the owner to open and select items in Google's own UI,
  then `.../sessions/{id}/complete` copies only what was selected. It
  requires a Google connection from **Instellingen**. Encrypted access and
  refresh tokens live in `provider_secrets` and are never returned by an API.
  Access tokens are refreshed before use, including during long imports.
- **GoPro Cloud import** uses the identical session/complete flow behind
  GoPro's beta OAuth setup; while that API contract is unavailable (the
  default), starting a session returns `409` and the rest of the product —
  direct upload included — stays fully functional.

Completing an import session is safe to call more than once: each selected
item gets its own `ImportRecord` keyed on
`(trip_id, provider, provider_item_id)`, so a retry after a partial failure
only reattempts the items that failed and never creates a duplicate
`MediaAsset` for one that already succeeded. Uploading or importing
identical bytes a second time for the same trip is likewise a no-op:
`StoredObject` dedups on `(trip_id, sha256)`. An `ImportSession`'s
`expires_at` (set from the provider's own session response) is enforced on
`complete`, not just displayed: a session completed after that instant is
transitioned to `expired` and rejected with `409`, the same way an expired
share link is rejected in `/shared/{token}`.

Originals and their raw EXIF/XMP/IPTC are owner-only, and are never modified
on ingest: the stored original keeps every embedded tag byte-for-byte. At
the same time, `direct_upload`/`complete_import_session` best-effort-parse
each photo's EXIF (`app/services/media/ingest.py:extract_exif_metadata`) and keep
both: `MediaAsset.captured_at` and a small convenience subset in
`raw_metadata.exif` (camera make/model, decimal-degree GPS) so the owner API
response can pre-fill a reisupdate's date or suggest a place without any client
needing to parse the file itself — a provider's own capture-time metadata
(e.g. Google's `createTime`) is used only as a fallback when a photo has no
usable EXIF `DateTimeOriginal`. An EXIF time is the camera's wall clock and is
kept as written (`captured_local`), never converted to an instant; see
`docs/decisions/297-exif-capture-time.md`. This is a read, never a strip: nothing here
touches the file, and the extracted fields only ever appear on owner-only
routes.

A `MediaDerivative` is generated only on explicit owner request
(`POST .../media/{media_id}/derivatives`) — never automatically on
import/upload — by re-encoding the image with Pillow: reopening and saving
without passing an `exif=`/`icc_profile=` argument is what strips metadata,
since Pillow never carries it over implicitly. This is the one copy that
actually loses EXIF, because it's the one a public/unlisted viewer could
reach. A fresh derivative starts `review_state=pending`; only an owner
`.../approve` moves it to `approved`, which is the state a future
share-scope item must reference (`#38`) before it can ever be projected to
a public or unlisted audience.

Deleting a media asset (`DELETE .../media/{media_id}`) is a soft delete: it
disappears from owner queries immediately, matching the 30-day recoverable-
deletion policy. `app/services/media/ingest.py:purge_deleted_media` hard-deletes
media past that window and reclaims any of their stored objects nothing
else still references (dedup-safe); wiring it to a scheduled job is v2
infrastructure work, not part of this application-only issue.

### Connecting the Google Photos Picker provider

In a Google Cloud project, enable the Google Photos Picker API and register a
web OAuth client with `TRAVEL_GOOGLE_OAUTH_REDIRECT_URI` as an authorized
redirect URI. Set its client ID and secret in the server environment, plus a
Fernet key generated with `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`.
Keep that key outside Git and back it up with the database: losing it makes
existing connections unreadable. The redirect URI must be the public
`/admin/settings` page, for example `https://travel.example/admin/settings`.
The owner then selects **Verbinden met Google** in Instellingen. The server
requests only the Picker scope and offline access, and stores the returned
refresh token encrypted. Revocation calls Google's token endpoint before
removing the local credential; if Google cannot confirm it, the connection
remains visible so the owner can retry.

GoPro Cloud remains hidden until its beta OAuth/token contract is available;
`TRAVEL_GOPRO_CLOUD_ENABLED` alone does not expose it.
Production credential injection and key backup are tracked in
[tjorim/apps#240](https://github.com/tjorim/apps/issues/240).

## Video processing

Video derivatives are encoded by the private apps media worker (`travel-video-v1`);
the API image has no encoder. The adapter uses a database outbox and a separately
supervised `python -m app.media.worker` dispatcher; it never polls inside a request.
Without a configured worker a new video derivative stays `processing`.
See [configuration, retry/privacy and rollback](../docs/media-worker.md) and
[the configuration example](media-worker.env.example). Migration 011 is required;
VPS activation is tracked in [apps#275](https://github.com/tjorim/apps/issues/275).

## Configuration

| Variable | Purpose |
|---|---|
| `TRAVEL_DATABASE_URL` | SQLAlchemy URL; PostgreSQL in production. |
| `TRAVEL_OIDC_ISSUER_URL` | Required issuer for production bearer-token validation. |
| `TRAVEL_OIDC_JWKS_URL` | Required JWKS endpoint for production bearer-token validation. |
| `TRAVEL_OIDC_AUDIENCE` | Expected API audience; defaults to `travel-api`. Required, and different from the MCP URL, when `TRAVEL_MCP_RESOURCE_URL` is set. |
| `TRAVEL_OIDC_HOME_ASSISTANT_CLIENT_ID` | Public PKCE client ID the Home Assistant integration signs in with; defaults to `travel-home-assistant`. |
| `TRAVEL_MCP_RESOURCE_URL` | Canonical public MCP URL, trailing slash required (for example `https://travel.example.test/mcp/`); advertised as the protected resource and the only audience MCP accepts. Requires a non-empty `TRAVEL_OIDC_AUDIENCE` that differs from it. Unset for local stdio use. Replaces `TRAVEL_MCP_BASE_URL` and `TRAVEL_MCP_AUDIENCE`: startup fails if either is still set (the old URL only while the new one is empty). |
| `TRAVEL_MCP_DEVELOPMENT_SUBJECT` | Local-test/stdio owner subject; honored only when `TRAVEL_ENVIRONMENT=development`, never in production. |
| `TRAVEL_PUBLIC_APP_URL` | Visitor-facing Travel PWA origin used by MCP to return a complete `/share/<capability>` URL; defaults to `http://localhost:5173` for local Vite development. Set this to the deployed Travel origin in production. |
| `TRAVEL_SHARE_LINK_SECRET`, `TRAVEL_SHARE_LINK_SECRET_FILE` | Keys the one-way verifier stored for each unlisted share-link token. The public default is rejected unless `TRAVEL_ENVIRONMENT=development`; set a stable non-default secret in production, either directly or as the path of a file (such as a Docker secret) that holds it. A direct `TRAVEL_SHARE_LINK_SECRET` wins over the file. The raw token is also stored for owner recovery, so database and backup readers can recover it; see [ADR 20](../docs/decisions/20-share-link-token-storage.md). |
| `TRAVEL_RATE_LIMIT_ENABLED` | Per-client limits on the anonymous `/public/*` and `/shared/*` routes and on failed owner/MCP authentication (default `true`). See "Visitor rate limits". |
| `TRAVEL_RATE_LIMIT_DEFAULT` | Limit shared by all `/public/*` routes of one client, in `limits` notation (default `300/minute`; `30/minute;300/hour` combines windows). |
| `TRAVEL_RATE_LIMIT_SHARED` | Stricter limit shared by all `/shared/{token}*` routes of one client (default `120/minute`), which bounds probing of unlisted tokens. |
| `TRAVEL_RATE_LIMIT_TRUSTED_PROXY_IP` | The one private IP address of the reverse proxy whose `X-Real-IP` names the client and whose `X-Forwarded-Proto` sets the request scheme, such as Caddy's fixed container address. Empty (default) keys on the socket peer and keeps its scheme. Surrounding whitespace is ignored, so a blank value counts as empty. Startup rejects anything else: a hostname, a network, or a public, loopback or unspecified address. |
| `TRAVEL_AUTH_FAILURE_LIMIT` | Failed bearer-token verifications one client may make per window on the owner API and MCP route before a `429` (default `20`). Also disabled by `TRAVEL_RATE_LIMIT_ENABLED=false`. See "Failed authentication limit". |
| `TRAVEL_AUTH_FAILURE_WINDOW_SECONDS` | Length of that window, and the longest a throttled client waits (default `60`). |
| `TRAVEL_MEDIA_STORAGE_ROOT` | Filesystem root for the local object-storage adapter; production points this at the backed-up VPS media volume, never Git. |
| `TRAVEL_MEDIA_MAX_UPLOAD_BYTES` | Refuses a direct upload or a single imported item larger than this (default 200 MiB). |
| `TRAVEL_GOOGLE_OAUTH_CLIENT_ID`, `TRAVEL_GOOGLE_OAUTH_CLIENT_SECRET` | Google web OAuth credentials for Photos Picker. Both required for availability. |
| `TRAVEL_GOOGLE_OAUTH_REDIRECT_URI` | Public `/admin/settings` URI registered with Google. Required for availability. |
| `TRAVEL_PROVIDER_SECRET_KEY` | Fernet key encrypting owner credentials in PostgreSQL. Required for availability; back up securely. |
| `TRAVEL_GOPRO_CLOUD_ENABLED` | Legacy beta adapter switch; GoPro remains hidden until its OAuth contract is implemented. |
| `TRAVEL_GOOGLE_PHOTOS_PICKER_API_BASE`, `TRAVEL_GOPRO_CLOUD_API_BASE` | Provider API base URLs; overridable for testing against a sandbox. |
| `TRAVEL_OSM_PLACE_SEARCH_PROVIDER` | Registered owner-only place-search provider; defaults to `nominatim`. |
| `TRAVEL_OSM_PLACE_SEARCH_API_BASE`, `TRAVEL_OSM_PLACE_SEARCH_USER_AGENT` | Nominatim-compatible provider URL and required identifying user agent. |
| `TRAVEL_OSM_PLACE_SEARCH_TIMEOUT_SECONDS`, `TRAVEL_OSM_PLACE_SEARCH_CACHE_TTL_SECONDS`, `TRAVEL_OSM_PLACE_SEARCH_CACHE_MAX_ENTRIES` | Provider timeout and bounded in-memory confidential-query cache controls. |

`TRAVEL_DEV_AUTH_BYPASS_TOKEN` is a local-development shortcut that skips OIDC
verification: a request whose bearer token equals it acts as the fixed
`dev-bypass-user` owner. Startup refuses it unless
`TRAVEL_ENVIRONMENT=development`. It is the same contract as champagnefestival's
and worktime's `DEV_AUTH_BYPASS_TOKEN`.

To find out why a slow route is slow, profile it locally with Python 3.15's sampling
profiler; see [docs/profiling.md](../docs/profiling.md).

### Owner MCP server

Local stdio is deliberately development-only: set a development subject for
an integration test or local owner workflow:

```bash
TRAVEL_ENVIRONMENT=development TRAVEL_MCP_DEVELOPMENT_SUBJECT=owner-local \
  uv run python -m app.mcp_server
```

The server exposes task-specific tools for all owner resources, including
private media imports and derivatives, owner-only document uploads, previews, publication and
share-link lifecycle. `get_trip_overview` checks a trip in one read (the
`/overview` route above), `batch_create` adds many visits, stays, routes,
reisupdates and tasks all-or-nothing, `list_travel_updates` reads a trip's
reisupdates (the trip itself no longer embeds them), and `list_areas`, `list_locations`,
`list_visits`, `list_stays` and `list_routes` return compact rows (ids and
labels) unless `compact=false`; `list_areas` also takes a `query` to find an
area by name. Audience changes, capability activation/rotation and
deletion require `confirm=true`; a raw share capability is returned only by
activation or rotation, together with its complete visitor `share_url`, and is
never stored in the MCP audit table.

Clients list only `whoami`, `list_trips`, `get_trip_overview`,
`search_tools` and `call_tool`. `search_tools(query)` ranks the full catalogue
with BM25 over tool names and descriptions (English or Dutch owner vocabulary,
such as "merge duplicate locations" or "verblijf toevoegen") and returns up to
five tools, each with its `input_schema`, `effect` and `requires_confirmation`;
`call_tool(name, arguments)` runs one with the same validation, audit and
confirmation rules as a direct call, and the audit row names the inner action.
Search depends on the docstrings, so a new tool's description should name the
task it serves; the tests check a table of real phrasings and that every tool
is found by its own name. See
[`docs/decisions/196-layered-mcp-tool-discovery.md`](../docs/decisions/196-layered-mcp-tool-discovery.md).
`/api/mcp/capabilities` lists the full catalogue and the listed surface as
`visible_tools`.

To turn a pasted or attached booking confirmation into a draft stay or route with your
assistant, follow [docs/booking-confirmation-recipe.md](../docs/booking-confirmation-recipe.md).

The local
MCP server is mounted by FastAPI at `/mcp` only when both
`TRAVEL_MCP_RESOURCE_URL` and `TRAVEL_OIDC_ISSUER_URL` are configured. It accepts
only Keycloak tokens whose audience is the MCP resource, never the API token;
see [`docs/decisions/336-mcp-resource-audience.md`](../docs/decisions/336-mcp-resource-audience.md)
for the contract and reconnect steps. Caddy routing, production Keycloak
configuration and endpoint exposure remain `tjorim/apps#226` and
`tjorim/apps#265` work.

### Deployment and rollback

GitHub Actions runs the checks above, including the upgrade/downgrade cycle
against PostgreSQL, on changes to `backend/` and on every push to `main`.
The initial migration can be reversed with `uv run alembic downgrade base`.
The central upgrade (`scripts/upgrade-apps.sh travel` in the `apps`
repository) runs `alembic upgrade head` without a separate pre-migration dump;
the latest encrypted Restic snapshot covers the database and media together
(apps#220). Rollback is: stop `travel-api`, restore the database and media from
that snapshot using the `apps` recovery guide, then deploy the previous API
image. Never run `alembic downgrade base` against a database with content.

## Pydantic boundary conventions

External typed write payloads reject unknown fields so misspelled or stale keys
produce a validation error instead of a successful write that drops data. This
includes nested typed write records. Keep arbitrary JSON fields (preferences,
provider data, and versioned import documents) open according to their own
contracts; do not apply a request base to response models or identity-provider
claims. Clients must send the documented request fields rather than spread an
entire response object into a write.

Use `ConfigDict` for model configuration and `SettingsConfigDict` for
`BaseSettings`. Keep environment prefixes, settings sources, and initialization
behavior specific to each application. A dependency upgrade does not require
switching settings caching APIs.

Reuse constrained `Annotated` value types when fields have the same contract.
Concrete schemas own defaults, nullability, and field descriptions. Preserve the
difference between omitted fields and explicit `null` on partial updates. Use
`EmailStr` for user-entered email addresses, while retaining stored response and
identity-provider claim formats. Declare Pydantic directly when importing it and
request its `email` extra only when email validation is used.

These conventions change validation before a write is executed; they do not
change retry, ownership, or transaction semantics.
