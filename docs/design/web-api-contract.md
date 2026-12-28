# Web API contract — all eight admin surfaces

The binding JSON contract the React client (`web/`, per
`WEB_UI_STEERING.md`) uses to render all admin surfaces. It supersedes earlier
seven-surface and backend-specific UI descriptions.

---

## Global conventions

- **Base path**: `/admin/api`. All requests are same-origin; the browser's
  session cookie is the credential (`fetch(..., { credentials: "same-origin" })`).
- **Timestamps** are epoch **seconds** as integers (`created_at`,
  `last_used_at`, `revoked_at`, `disabled_at`, `expires_at`, `last_login_at`),
  or `null` when unset. Render via `<RelativeTime>` only.
- **IDs** are prefixed strings: `usr_…`, `app_…`, `cred_…`, `svc_…`,
  `aud_…`. Render via `<EntityRef>` only; access-plan IDs are opaque.
- **No raw key material** ever appears in list/read responses. The one-time
  full key appears exactly once, in the `201` response of a mint call, under
  `credential.api_key`.
- **Principals are distinct.** A person is a human/OIDC identity. A service
  principal is automation. Do not count, label, or resolve one as the other.

## Error envelope (every endpoint)

Non-2xx responses are JSON:

```json
{ "error": { "code": "app_not_found", "message": "app 'app_x' not found" } }
```

Statuses used: `400` (validation: `invalid_app`, `invalid_credential`,
`invalid_access_plan`, `invalid_operator_override`,
`invalid_oidc_config`, `invalid_service`, `invalid_service_registry`,
`invalid_extension_package_source`, `invalid_extension_package`, `invalid_json`),
`401 admin_unauthenticated`, `403` (`admin_forbidden`,
`admin_csrf_required`, `admin_action_header_required`,
`admin_role_forbidden`, `service_not_editable`),
`404` (`app_not_found`, `credential_not_found`, `access_plan_not_found`),
`409` (`access_plan_name_conflict`, `access_plan_in_use`, `service_conflict`,
`extension_package_conflict`),
`503 probe_unavailable`.

## CSRF recipe (writes from a cookie session)

Reads (`GET`) need only the session cookie. Every mutation (`POST`/`PATCH`/
`PUT`/`DELETE`) from a cookie session must send **both** headers:

```
x-azizam-admin-action: 1
x-azizam-csrf: <csrf_token from GET /admin/api/session>
```

Server behavior (see `_require_admin`): when the session carries a CSRF token
(it always does for real sessions), `x-azizam-csrf` must match or the write
fails `403 admin_csrf_required` — the action header alone is not enough.
Bearer-key (`Authorization: Bearer oak_…`) callers need neither header. Wire
both into the single `adminFetch` in `web/src/lib/api.ts`.

## Canonical admin navigation contract

The React client has exactly these shared link helpers:

- `adminStatusHref(serviceId?)` links to diagnosis. With an ID it focuses that
  service on Status; without one it opens Status.
- `adminServiceHref(serviceId)` links to the Services configuration surface.
- `adminTargetHref(targetKind, targetId)` is the one configuration-target
  mapping. Its `service` mapping is `adminServiceHref`, not
  `adminStatusHref`.

The canonical target identity is exactly `target_kind` + `target_id`; an
optional `target_name` is display-only. API payloads must not add `entity_*`
duplicates or another target identity. A compatibility `href`, if present,
must equal `adminTargetHref(target_kind, target_id)` exactly. A system advisory
has neither target fields nor `href`.

For the canonical `service` query parameter, the client matches the exact
stable `service.id` only. It does not normalize, or match, a display name or
stored configuration name. A server migration may emit a separately named
legacy parameter if compatibility is required; it must not overload the
canonical target parameter.

Historical: earlier releases redirected `/admin/status` to `/ui/admin/status/`
with the query string preserved. Both routes are gone. The Status page is now
`/status/` (for example, `/status/?service=svc_1`), and `/admin/<section>`
browser aliases no longer exist. The JSON routes under `/admin/api/*` are
unchanged.

---

## Surface 0 — Bootstrap (all surfaces)

### GET /admin/api/session

Bootstrap call: actor identity + CSRF token as JSON (the server-rendered admin
embeds these in HTML; this is the JS-client equivalent).

```json
{
  "actor": {
    "subject": "usr_1a2b…",
    "email": "owner@example.com",
    "roles": ["owner"],
    "csrf_token": "tok…"
  }
}
```

`csrf_token` is `""` for bearer-key callers (no CSRF needed). Fetch once on
app load; refetch after a `403 admin_csrf_required` (session rolled).

---

## Surface 1 — Status

### GET /admin/api/status

The single current health projection for Status, Overview, Services, shell
status, and current advisories. Do not merge this response with a stale
registry-only count or make a second all-clear calculation in the client.

```json
{
  "status": {
    "…": "raw cached status fields",
    "current_health": {
      "state": "ok" | "warn" | "bad" | "unavailable" | "empty" | "inactive",
      "tone": "ok" | "warn" | "bad" | "neutral",
      "label": "Operational",
      "detail": "Current configured-service health is normal.",
      "observation_available": true,
      "incomplete": {
        "observations": ["service display name"],
        "routing": ["service display name"]
      },
      "signals": [ {
        "source": "api" | "host" | "…",
        "tone": "warn" | "bad",
        "reasons": ["producer-authored reason"]
      } ],
      "services": [ {
        "service_id": "svc_…",
        "name": "Text generation",
        "configured": true,
        "enabled": true,
        "role": "required" | "optional" | "standby",
        "routable": true | null,
        "observation": "up" | "degraded" | "down" | "standby_stopped" | "disabled" | "kept_off" | "unavailable",
        "tone": "ok" | "warn" | "bad" | "neutral",
        "last_error": null
      } ]
    }
  }
}
```

`state: "ok"` is the only green state. `unavailable` means current observation
could not be obtained and must stay visibly distinct from a green status and
from an empty configured-service list; it is never converted to an empty
advisory list or an all-clear. `empty` is "No services configured"; `inactive`
is a neutral state when all configured services are disabled or stopped in
standby. `configured`, `enabled`, role, observation, and routability answer
different questions and remain separate fields. A stopped standby service and
a disabled service are not represented as a required-service failure.
`signals` preserves independent producer facts (for example API or host
health) as structured data. Legacy raw aggregate banners do not override the
more-specific service reduction and are never parsed for source meaning.
`routable: true` currently means only that the registry has a non-empty model
mapping, which declares a mapped model route. `routable: null` means the
projection has no global routing fact. Empty and absent `config.models` are
both `null`; a capability list or `native_passthrough` flag is also `null`
until a producer supplies a comprehensive route-family fact with all dispatch
prerequisites. The projection does not emit `false` until a producer supplies
a comprehensive fact covering every supported route family.
`incomplete` is optional coverage detail: `observations` identifies services
without a current live observation and `routing` identifies live-up services
without a global route fact. It never reduces a simultaneous known `warn` or
`bad` aggregate; that severity remains authoritative while the incomplete fact
and detail stay visible.

## Surface 2 — Overview

### GET /admin/api/overview

Single fetch that backs the entire Overview page. Returns:

- `actor` — subject/email/roles (**no** `csrf_token`; use `/session` for that).
- `counts` — quiet stat strip numbers.
- `current_health` — the exact current health projection from Status (not a second
  summary calculation).
- `attention` — the "things that want a look" list (single source:
  `derive_admin_attention`).
- `access_model` — vocabulary reference (nouns, relationships).

The page also calls `GET /audit?limit=3` for the 3-row recent audit teaser;
that is a separate fetch, not embedded in the overview response.

```json
{
  "actor": {
    "subject": "usr_…",
    "email": "admin@example.com",
    "roles": ["owner"]
  },
  "counts": {
    "users": 4,
    "service_principals": 1,
    "apps": 7,
    "access_plans": 3,
    "credentials": 12,
    "active_credentials": 9,
    "services_total": 3,
    "services_enabled": 2
  },
  "attention": [
    {
      "kind": "app",
      "severity": "problem",
      "title": "brother-laptop is disabled",
      "detail": "Re-enable it or remove it.",
      "target_kind": "app",
      "target_id": "app_…",
      "target_name": "brother-laptop",
      "href": "/admin/apps?app=app_…"
    }
  ],
  "current_health": { "…": "exact GET /admin/api/status.current_health shape" },
  "access_model": { "nouns": ["user", "app", "access_plan", "key", "admin_role"], "..." : "..." }
}
```

`attention` item shape:
- `kind` — advisory category, such as `"app"`, `"service"`, or `"system"`.
- `severity` — `"problem"` (broken, needs fixing) | `"attention"` (works but
  incomplete). Items sorted problems-first.
- `title` — plain-language one-liner for the row.
- `detail` — one sentence of guidance.
- `target_kind` + `target_id` — the only canonical object target. They are
  present together or both absent.
- `target_name` — optional display-only text. It never identifies or routes an
  object.
- `href` — compatibility field only. When a target exists it is exactly the
  result of `adminTargetHref(target_kind, target_id)`; clients may recompute
  it. It is absent when the tuple is absent.

A system advisory is not an object link: it has no target tuple, no
`target_name`, and no `href`. The client must not invent a section link for it.

`counts.users` counts human/OIDC identities only; `counts.service_principals`
counts automation only. `counts.services_total` and `counts.services_enabled`
are configuration facts, not live-health claims. Current health language comes
only from `current_health`.

---

## Surface 3 — Services

### GET /admin/api/operator/service-registry

```json
{
  "service_registry": {
    "schema_version": 1,
    "services": {
      "text-service": {
        "id": "text-service",
        "name": "Text service",
        "kind": "provider",
        "source": "provisioned" | "ui",
        "enabled": true,
        "capabilities": ["vision"],
        "config": { "host": "127.0.0.1", "port": 5050, "base_url": "http://127.0.0.1:5050/v1" }
      }
    },
    "protocol_frontends": { "…": { "id": "…", "name": "…", "protocol": "…", "routes": [], "intents": [], "canonical": true } },
    "workflows": { "…": { "…": "…" } },
    "capabilities": { "…": { "…": "…" } }
  }
}
```

`source` is provenance (history), not permission. A record may expose
`editable: false` only when the API also supplies the generic derived-field
reason. The UI renders that reason and must not infer it from an ID, kind, or
engine name. Config-imported rows removed through the API are not re-imported:
the registry is the source of truth after its initial seed.

**`models` field** in `config`: list of `{ model_group, upstream_model }`
deployment mappings. It makes a service's public model names routable and
round-trips through PATCH without a client-side provider branch.

### Add engine: definitions, check, test, who can use the models, engine view

The engine preset list is gone. Engine kinds are data in
`registry/engine_definitions.json`, validated against
`registry/engine_definitions.schema.json` at load (gateway/engine_admin.py).

- `GET /admin/api/engine-definitions` → `{format_version, definitions, real_tests}`.
  Each definition has `definition`, `definition_version`, `title`, `example`,
  `summary`, `flow` (`detect`), `steps`, the curated `fields` list,
  `check_rows`, `check_request` and `capabilities`. Version 1 offers only what
  the gateway routes to an added engine: chat and embeddings, and only fields
  the running gateway reads (tests/test_engine_definitions.py lists each one
  with its reader).
- `POST /admin/api/engines/check` `{definition, values, service_id?}` → `{check}`:
  findings (`{code, severity, field, title, what, why, fix, keep_off, action?, details}`),
  capabilities with a level (`likely`, `possible`, `against`, `none`,
  `needs_key`) and the evidence, models, `suggested_name`. Persists nothing. A
  stored key is sent only to the address it was stored for.
- `POST /admin/api/engines/test` `{definition, values, capability, model?}`
  → `{test}`: one tiny real request from the gateway's computer.
- `POST /admin/api/engines/access` `{capabilities, models}` → `{access}`: who
  could use these model names, from the stored access plans, evaluated the way
  every request is (deny by default). A `models` item is a public name, or
  `{name, capabilities}` when the check found the work that model does (a plan
  for chat then does not count for an embedding model). `access` holds `plans`
  (each with `id`, `name`, `models` it includes, `why`, `people`, `apps` (not
  counting disabled apps), `link`), `you`, `not_included`, `category_rules`,
  `category_rules_unreadable`, `unreadable_plans`, one `sentence` and `link` to
  the access plans. A plan counts only the plan itself: an app also needs its
  person's plan to allow the request. It saves nothing.
- `GET /admin/api/engines/{service_id}` → `{engine}`: the record as typed values,
  key state (never the key), capabilities, models, tests, last check, other
  settings, the stored record with credential references shown as `configured` and secret
  values as `[redacted]`, `access` for
  its turned-on models (as above), `editable`, and the Connection facts below.
  `editable` is false only for a record the gateway derives itself; an edit
  that names a definition then answers 403 `service_not_editable`, and the page
  shows the settings read-only with the gateway's reason. An engine reached
  through the gateway's start-and-stop hop is editable like any other.
  Older records retain their original probe URLs and keyless headers until
  creation or a Connection edit/recheck sets `config.probe_with_inference_connection`
  to true. Then readiness and resource probes use the saved inference connection,
  with its origin-bound key when available. A name, Enabled or unchanged-echo
  save preserves the old probe mode. An operator can also set this flag through
  the registry API. Inference still refuses an unavailable configured key;
  health and resource probes proceed without it.
  Connection facts the page shows as the gateway states them:
  - `request_path.url` and `credential_destination` (or `key.origin`). The page
    compares their origins, with default ports dropped (`:80` for http, `:443`
    for https). When they differ it shows "No key is sent: the key belongs to X
    but this engine's address is Y".
  - `reply_timeout`: `{seconds, source}`. `seconds` is a number, or `null` for a
    direct record with no saved timeout (the page shows the `source` alone and
    invents no number). `values.reply_timeout_s` is the effective number, or
    `""` when absent; saving it unchanged keeps it absent.
  - `values.concurrency_limit`: how many chats the gateway sends to the engine at
    once, a whole number from 1 to 64 (1 when none is saved). It is used only when
    `request_path.mode` is `gateway_lifecycle`; the page hides it otherwise, and a
    save that changes it there answers 400.
  - `stt_chunking`: `null` for a record with no `chunking` settings, else the long-audio numbers in force
    (`cut_files_longer_than_seconds`, `target_seconds`, `search_seconds`, `max_segment_seconds`,
    `native_long_audio_offline`, `native_long_audio_streaming`, `enabled`),
    `from_bundled_defaults` (the keys the record does not save; their values come
    from `registry/stt_chunking_defaults.yml`) and a `note`; or `{invalid}` when the settings do not load.
    The page shows it read-only under "Long recordings".
  - `attention`: `[{code, message}]`, for example `engine_credential_unavailable`
    ("Key not available: ENV_NAME is not set"). The page shows each message as
    an alert on Connection.
  - `values.headers`: `[{name, value}]`. A header the gateway blocks comes back
    as `{name, value: "[redacted]", secret: true, not_sent: true}`. The page
    shows it as Not sent, cannot edit the hidden value, can remove it, and sends
    the flags back unchanged on save.

### POST /admin/api/operator/services  (add service)

A body that names a `definition` is an Add engine create: `{definition, name,
values, capabilities?, models?, tests?, acknowledge_warnings?, disabled?}`. The
gateway re-runs the check and refuses on an error (422 `engine_check_failed`),
on a warning not acknowledged (409 `engine_check_warnings`) and on an address
already in use (409 `engine_duplicate`). `disabled` saves it turned off without
a check. A body without `definition` writes a raw record, as below; `preset` is
refused.

Request (raw record):
```json
{
  "name": "Text generation",
  "protocol": "openai-compatible",
  "base_url": "http://192.0.2.5:8000/api",
  "api_key_env": "TEXT_SERVICE_API_KEY",
  "capabilities": ["chat.completions"],
  "models": [
    { "public": "llama-3-8b", "upstream": "Meta-Llama-3-8B-Instruct" }
  ]
}
```

Rules: `name` required; `base_url` OR `host` required; `api_key` (inline
secret) is rejected — use `api_key_env` (env-var name) instead. `models` is
optional — a list of `{ "public": "…", "upstream": "…" }` mappings (also
accepts `model_group`/`upstream_model` keys); stored as
`config.models = [{ model_group, upstream_model }]`.

`201` → `{ "service_registry": { …same shape as GET… } }`

`409 service_conflict` if a service with this id (normalised from `name`)
already exists.

### PATCH /admin/api/operator/services/{service_id}  (edit service)

Request: same fields as POST (partial ok; `name` defaults to `service_id` when
omitted). `base_url`/`host` are optional for metadata-only edits. A record the
API marks non-editable may accept only its declared editable fields. Accepts a
`models` list with the same shape as POST.

Full field list accepted by PATCH (all optional in partial edits):

**Connection**: `name`, `base_url` (or `host`+`port`+`base_path`),
`api_key_env` (env var name only, never a key value), `protocol` (an opaque
service-record value), `health_endpoint`, `timeout` (integer seconds).

**Routing**: `capabilities` (list of strings; canonical values: `chat`,
`completions`, `vision`, `embeddings`, `image`, `audio`, `speech`,
`generations`, `videos`), `native_passthrough` (boolean), `models` (list of `{ public, upstream }`
mappings, same shape as POST).

**Admission / Advanced**: `role` (`"required"`, `"optional"`, `"standby"`),
`priority` (integer, lower = preferred, default 100), `note` (string),
`resources` (object: `gpu_required` bool, `max_parallel` int, `vram_gb_estimate`
number, `duration_class` `"interactive"|"batch"`).

**Top-level**: `enabled` (boolean).

**Additional service config** is opaque record data. The server validates and
round-trips it without asking the browser to inspect the operator filesystem or
derive a selector. A UI can render explicit values and server-supplied choice
sets, but cannot manufacture engine/protocol-specific controls.

**Honesty law H1 (preserve mechanism)**: `AdminSQLiteStore.update_service`
starts its merge base from ALL keys in the existing `config` dict (not a
hand-listed whitelist). It then overlays the caller-supplied form fields.
`service_form_to_raw` explicitly handles known fields and passes any remaining
unknown keys through verbatim (see `_FORM_CONSUMED_KEYS`). This means any
config key ever written to the DB — including future protocol fields and
extension-added keys — survives a partial PATCH by default, with zero per-field
maintenance.

Unknown config keys in the existing record are **never dropped** by a partial
PATCH.

`200` → `{ "service_registry": { … } }`

`403 service_not_editable` only when a request changes a field that the API
marks derived/non-editable.

### DELETE /admin/api/operator/services/{service_id}  (remove service)

`200` → `{ "service_registry": { … } }`; `403 service_not_editable` only for
a record the API marks non-removable; `404` after second delete.

Config-imported rows show a provenance-aware confirmation: "imported from your
config file; your YAML is not modified and will not re-import it".

### POST /admin/api/operator/services/{service_id}/enabled  (toggle enabled)

Request: `{ "enabled": true | false }`.

`200` → `{ "service_registry": { … } }`. Works on both `provisioned` and `ui`
sources (toggle is not a content edit).

### POST /admin/api/operator/services/test  (test connection)

Request: same shape as add/edit form (base_url or host). Not persisted.

`200` → `{ "probe": { "ok": true | false, "status": 200 | null, "error": "", "url": "http://…" } }`

`503 probe_unavailable` when the process was not started with a probe injected.

### POST /admin/api/operator/services/detect-models  (detect models)

Request: same shape as test. Not persisted.

`200` → `{ "detected": { "ok": true, "models": ["gpt-4o", "gpt-4-turbo"], "error": "" } }`

`models` is empty and `ok` is false when the host is unreachable.

Model detection is advisory only. A failed or incomplete probe must remain an
honest failed/incomplete state; the client must not replace it with browser
filesystem inspection or invent a provider-specific selector.

### GET /admin/api/operator/litellm-config

`200` → `{ "litellm_config": { "model_list": [ { "model_name": "…", "litellm_params": { "api_base": "…", "api_key": "os.environ/KEY_NAME" } } ], "general_settings": { "…": "…" } } }`

This is a derived runtime artifact. Secrets appear as `os.environ/…`
references, never as values. If exposed, render it as generic read-only
diagnostic data; it is not a named-engine configuration surface.

---

## Surface 4 — Apps & keys

### GET /admin/api/apps

Returns `200` → `{ "apps": [ …store app records… ] }`.

The access-plans migration removed `apps.default_profile_id` and
`apps.owner_service_account_id`. Do not use the old profile/fallback payload
or derive profile usage counts from it. The router's `access_model_summary`
states that each app has an accountable person and one assignment: an access
plan or the same plan as its person. It runs only what both plans allow.

UNVERIFIED: the complete app record and assignment-write schemas require the
store implementation; the router passes these records through.

### POST /admin/api/apps  (create app)

The router requires a non-empty string `name` and passes the JSON body to
`store.create_app`. `201` → `{ "app": { … } }`; `400 invalid_app`
for an invalid name or a store validation error. Do not send legacy
`profile_id` fields based on the retired profile contract.

### PATCH /admin/api/apps/{app_id}  (edit app)

The router validates `name` when supplied and passes the JSON body to
`store.update_app`. `200` → `{ "app": { … } }`;
`400 invalid_app` (no name), `400 app_name_too_long` / `app_name_not_allowed`, `409 app_name_taken` /
`app_name_reserved`, `404 app_not_found`, `403 app_outranks_you`, `401 login_required` (a browser sign-in that
ended before the write). A `name` is trimmed, 1 to 80 characters, with no control or hidden characters. The audit
event `app.update` carries `name` and `previous_name`. Assignment-write fields are
UNVERIFIED here; `default_profile_id` is not a current database column.

A person's own app: `PATCH /me/api/apps/{app_id}` with `{ "name" }` → `200` `{ "app": { … } }` (the same shape
as `POST /me/api/apps`); `404 app_not_found` for an app that is not theirs (never `403`), `403 app_disabled`.

### DELETE /admin/api/apps/{app_id}  (disable — one-way soft delete)

`200` → `{ "app": { …, "disabled_at": 1765… } }`; `404 app_not_found`.

### POST /admin/api/apps/{app_id}/enable  (re-enable — undo for disable)

Clears `disabled_at`. Idempotent: enabling an already-active app returns `200`
with the unchanged record. This is the smallest honest undo for the optimistic
disable flow (toast + "Undo" action). No request body needed.

`200` → `{ "app": { …, "disabled_at": null } }`; `404 app_not_found`.
Requires admin auth + CSRF (write).

### GET /admin/api/credentials

Flat list of every credential — app keys **and** admin automation keys —
scrubbed of key material. The client groups it: rows with
`subject_kind === "app"` belong to the app keys table (group by `app_id`);
rows with `subject_kind === "service_account"` are the admin automation keys
subsection. There is no per-app keys endpoint; this is intentional (one fetch,
client-side grouping).

```json
{ "credentials": [ {
  "id": "cred_…",
  "subject_kind": "app" | "service_account" | "user",
  "subject_id": "app_… | svc_… | usr_…",
  "app_id": "app_…" | null,
  "prefix": "opk_AbC123…",
  "display_name": "first key",
  "scopes": [],
  "created_at": 1765…,
  "expires_at": null,
  "revoked_at": 1765… | null,
  "last_used_at": 1765… | null
} ] }
```

- `prefix` = first 18 chars of the full key (`opk_` app keys, `oak_` admin
  keys) — render via `<SecretMask>`.
- `last_used_at` is real data (touched on data-plane auth, write-coarsened);
  `null` = never used.
- Status badge: `revoked_at` set → revoked; else active.

### POST /admin/api/apps/{app_id}/keys  (mint key)

The router passes the JSON body to `store.create_credential`; its complete
input schema is UNVERIFIED here. Keys carry no plan of their own
(`access_model_summary`); the migration removed `credentials.profile_id`.
Do not offer a per-key profile selector.

`201` → `{ "credential": { …credential fields above…, "api_key": "opk_<full key>" } }`

`api_key` is **reveal-once**: show in the reveal dialog, never log, never
refetchable. `404 app_not_found`, `400 invalid_credential`.

### PATCH /admin/api/apps/{app_id}/keys/{credential_id}  (rename key)

Request: `{ "display_name": "required, trimmed, 1–80 characters, no control or hidden characters" }`.
`200` → `{ "credential": { …credential fields above, no secret… } }`. Only the label changes: the key, its hash and
its app stay, so this is not a credential change and asks for no step-up. Authorization is that of renaming the
key's app (`403 app_outranks_you` for an administrator on an app that answers to the owner). `404 app_not_found`,
`404 credential_not_found` (missing, revoked, expired, on another app, or not an app key), `400
key_label_required` / `key_label_too_long` / `key_label_not_allowed`, `409 key_label_taken` (another active key of
the same app has the label), `401 login_required`. Audit event `credential.rename` with `previous_name`.

A person's own key: `PATCH /me/api/credentials/{credential_id}` with `{ "display_name" }` → `200`
`{ "credential": { … } }`; `404 credential_not_found` for any key that is not theirs or not active.

### POST /admin/api/admin-keys  (admin automation key)

Request: `{ "name": "required", "role": "admin" | "owner" }`. Minting `owner`
requires the caller to hold `owner` (else `403 admin_role_forbidden`). The key
works only while the person who minted it still holds a role that permits it.

`201` → `{ "credential": { …, "api_key": "oak_<full key>", "role": "admin", "service_account": "<name>" } }`

### DELETE /admin/api/credentials/{credential_id}  (revoke)

`200` → `{ "credential": { …, "revoked_at": 1765… } }`; `404
credential_not_found`. (`POST /admin/api/credentials/{id}/revoke` is an
equivalent legacy alias; the React client uses the DELETE form.) Revocation is
idempotent: revoking an already-revoked key returns `200`.

---

## Surface 5 — Access plans

The schema-7 migration in `gateway/access_plan_migration.py` drops the
`profiles` and `runtime_profile_mappings` tables and deletes the
`user_access_defaults` operator setting. There is no profile compatibility
layer. The following routes are registered in `gateway/admin_api.py`.

### GET /admin/api/access-plans

`200` → `{ "access_plans": [ …store plan records… ] }`.

### GET /admin/api/access-plans/editor

Returns the contract from `admin_catalog.access_plan_editor_contract`.
A failed projection returns `503 access_plan_editor_unavailable`, with
message `Access plan choices could not be read.`. The full editor and plan
record schemas are UNVERIFIED from this router alone; do not reuse the
retired policy-editor shape or its mapping-source descriptors.

### POST /admin/api/access-plans

Passes the JSON body to `store.create_access_plan`.
`201` → `{ "access_plan": { …store plan record… } }`;
`400 invalid_access_plan`, `409 access_plan_name_conflict`.

### GET /admin/api/access-plans/{plan_id}

`200` → `{ "access_plan": { …store plan record… } }`;
`404 access_plan_not_found`.

### PUT /admin/api/access-plans/{plan_id}

Passes the JSON body to `store.update_access_plan`.
`200` → `{ "access_plan": { …store plan record… } }`;
`400 invalid_access_plan`, `404 access_plan_not_found`,
`409 access_plan_name_conflict`. The method is PUT, not the retired profile
PATCH route. Complete write-body semantics are UNVERIFIED here.

### DELETE /admin/api/access-plans/{plan_id}

`200` → `{ "access_plan": { …store plan record… } }`;
`404 access_plan_not_found`, `409 access_plan_in_use`.

### POST /admin/api/access/check

Request: `{ "app": "<app ID>", "request": { … } }` evaluates the app's
two plans as the runtime does; `{ "plan": "<plan ID>", "request": { … } }`
evaluates that plan on both sides.
`200` → `{ "plan_ids": [ … ], "decision": { … } }`.

### POST /admin/api/access/preview

Request: `{ "plan": "<plan ID>" }` or `{ "app": "<app ID>" }`.
Returns `plan_ids` plus the injected preview's `summary`
(`usable`, `total`, `blocked`, `unknown`), `groups` (the same counts per group)
and `entries`. An entry's `state` is `allowed`, `partial`, `blocked` or
`unknown`. `unknown` is a cannot-tell: the answer depends on something the check
could not read (the category rules, or a provider's setup). The gateway refuses
such an item too, so it is never counted as usable.

Each entry carries `rule`, the rule that decided it, allowed or not:
`{ code, kind, id, name, plain_reason }`. Branch on `code`, never on the sentence.
`kind` (`plan`, `category`, `provider`) says what to edit; `id` and `name` are
that plan's or category's. `plain_reason` is the rule in plain English and never
holds an internal id. Codes: `plan.none`, `plan.capability_not_granted`,
`plan.item_not_listed`, `plan.direct_engine_not_granted`,
`plan.provider_not_granted`, `plan.fallback_not_granted`, `plan.allows_all`,
`plan.lists_item`, `plan.allows`, `category.hidden`, `category.no_grant`,
`category.not_allowed`, `category.rules_unavailable`,
`provider.config_unavailable`. `reason` repeats the sentence for a row that is not
allowed. `points_to` names the model an alias reaches. `kinds` lists each kind of
work when an entry is allowed for some and not others, or the kinds differ.

The owner gets the full rule. An administrator gets the same list without the
id and name of a restricted category (only the owner may open Categories).
None of this reaches a data-plane caller: a refused request keeps its one
generic sentence.

A missing or failed preview returns `503 access_preview_unavailable`.

The router no longer registers `/admin/api/profiles` (including item routes),
`/admin/api/policy/editor`, or `/admin/api/policy/simulate`. The access-plan
routes above are not aliases accepting the old profile payloads.

---

## Surface 6 — Users

### GET /admin/api/users

```json
{ "users": [ {
  "id": "usr_…",
  "issuer": "https://accounts.google.com",
  "subject": "oidc-sub-string",
  "email": "owner@example.com",
  "display_name": "Owner" | null,
  "name": "Owner" | null,
  "created_at": 1765…,
  "last_login_at": 1765… | null,
  "roles": ["owner"]
} ] }
```

`name` mirrors `display_name`. This endpoint contains **people only**: owner
cell text is `display_name ?? email`, with `usr_…` as the quiet copyable detail.
No user CRUD — identities come from the sign-in provider; say so in the
empty/explainer copy. It must never contain an admin key, CLI identity, or
service principal.

**Apps count** for the Users table is client-side: count `GET /admin/api/apps`
rows where `owner_user_id === user.id`.

### Removed user-access defaults and identity mappings

`GET /admin/api/operator/overrides` still exists, but the migration deletes
the `user_access_defaults` setting. Do not render a defaults form from the
retired payload. The router does not register
`PUT /admin/api/operator/user-access-defaults` or the former
GET/POST/DELETE `/admin/api/runtime-profile-mappings` routes.

OIDC group-to-access-plan auto-assignment is **not built** on this router
surface. Configuring a groups claim does not establish an access-plan mapping.
UNVERIFIED: persistence in `user_identity_claims` and whether any other
module reads those claims require source outside this review's two files.

---

## Surface 7 — Audit

### GET /admin/api/audit

Reverse-chronological list of audit events with server-side filtering and
keyset cursor pagination. The 200-row truncation ceiling is **gone**: paginate
with `next_cursor` to reach arbitrarily old events for any filter.

**Query parameters** (all optional):

| Param | Type | Description |
|---|---|---|
| `limit` | int | Page size. Default 50, max 200 per page. |
| `actor_id` | string | Exact match on `actor_id` (e.g. `usr_…`, `svc_…`, `"cli"`). |
| `action_prefix` | string | Prefix match on `action` (e.g. `"service."`, `"app."`). Commas separate several prefixes. |
| `before` | string | Keyset cursor from a prior `next_cursor`; encoded as `"<created_at>:<id>"`. Fetches the next page older than that position. |

**Response**:

```json
{
  "records": [ {
    "id": "aud_…",
    "created_at": 1765…,
    "actor_kind": "admin" | "user" | "service_account" | "system" | "cli" | null,
    "actor_label": "Owner" | "release-bot" | "System" | "Unknown principal",
    "actor_id": "usr_… | svc_… | cli",
    "action": "app.create",
    "target_kind": "app" | "profile" | "credential" | "operator_setting" | "service" | "extension_package" | "runtime_profile_mapping" | null,
    "target_id": "app_… | prof_… | …",
    "metadata": { "name": "brother-laptop", "kind": "service" } | null
  } ],
  "next_cursor": "<created_at>:<id>" | null
}
```

Field notes:
- Legacy `profile` / `runtime_profile_mapping` targets and profile,
  mapping, or user-default actions below describe historical audit records,
  not current writable resources or routes.
- `action` is the raw event-type string (`"app.create"`, `"app.disable"`,
  `"app.enable"`, `"credential.create"`, `"credential.revoke"`,
  `"profile.create"`, `"profile.update"`, `"profile.delete"`,
  `"admin_key.create"`,
  `"runtime_profile_mapping.create"`, `"runtime_profile_mapping.disable"`,
  `"operator.user_access_defaults.update"`,
  `"operator.service_availability.update"`,
  `"operator.media_job_admission.update"`,
  `"operator.service_registry.update"`,
  `"operator.service.added"`, `"operator.service.updated"`,
  `"operator.service.removed"`, `"operator.service.toggled"`,
  `"operator.extension_package.enable"`,
  `"operator.oidc_provider_config.update"`).
  Map to sentence-case human phrases client-side; display the raw value as
  `micro` mono detail.
- `actor_kind` and `actor_label` are authoritative server facts. The gateway
  obtains them from the authenticated principal record when it writes an
  event, then resolves the display label through that recorded kind. Clients
  must not infer a kind or label from `actor_id` prefixes. `"system"` and
  `"cli"` render as `"System"`.
- `metadata` is a bounded safe-detail projection, not the stored free-form
  event payload. The API permits only its documented non-secret field
  vocabulary, limits keys/list items/string length, and drops unknown nested
  objects at this trust boundary. Clients may copy or render this response,
  but must not fetch or reconstruct raw event metadata.
- Results are sorted newest-first (`created_at DESC`).
- `next_cursor` is `null` exactly when no more rows exist **for the current
  filter set** — the UI may display "End of audit log" (or "No more matching
  events" under an active filter). A non-null cursor is opaque; pass it
  verbatim as the `before` param on the next fetch.
- Filter chips in the UI drive the **server** query, not a client-side slice.
  `actor_id` + `action_prefix` work across the entire log, not just the first
  200 rows.

`GET /admin/api/audit-events` is a canonical noun-based alias for the same
endpoint; the React client should prefer `/audit`.

---

## Surface 8 — Settings

The identity provider connection is read and written only through the Sign-in
routes below (`GET` and `PUT /admin/api/signin`). It has no route of its own.
`client_secret` is write-only: the snapshot says only whether one is saved
(`client_secret_saved`), and a save that leaves the secret blank keeps the
stored one. A save that changes the connection while the provider is on must
carry a passed test sign-in.

### Sign-in rules and the Sign-in page (`/admin/api/signin*`)

Who may sign in, and what they get, is a set of rules (`gateway/signin_rules.py`).
The Settings > Sign-in page reads and writes them through these routes; an
administrator may `GET /admin/api/signin`, and every other route is owner-only
(`403 owner_required`). Types: `web/src/lib/signin-api.ts`.

| Route | What it does |
|---|---|
| `GET /admin/api/signin` | One snapshot: the two sign-in switches, the provider connection (no secret), the rules, values past sign-ins carried, plans, and a revision |
| `POST /admin/api/signin/preview` | `{proposal, test_id}` → who changes (by name), settings, blockers, who each rule matches, and the test verdict. Same evaluator as sign-in |
| `PUT /admin/api/signin` | Save the proposal with `If-Match`; `keep_admin_keys` and `save_for_later`. `409` for `last_sign_in_method`, `test_required`, `incomplete_rule`, `owner_needs_password` |
| `POST /admin/api/signin/discover` | `{address}` → the endpoints found at the provider address |
| `POST /admin/api/signin/test` | Start a test sign-in for the connection as typed; `GET …/test/{id}/start` opens it in a pop-up; `GET …/test/{id}` polls; `DELETE …/test/{id}` cancels |
| `POST /admin/api/signin/link-owner` | Link the provider identity from a passed test to the owner account |
| `POST /admin/api/signin/notice/dismiss` | Dismiss the one-time note from the upgrade |
| `POST /admin/api/signin/owner-password` | Set the owner's own password |

`PUT /admin/api/signin` is one SQLite transaction: the rules, the switches, the connection (and its secret),
and every grant removed, session ended and key revoked for the people they touch commit together or not at
all. What a rollback cannot undo (a person's MCP connections) runs after the commit. A save that moves the
provider to another host, or to other endpoints, must carry the client secret typed again
(`409 connection_incomplete`; the preview names it as the `secret_needed` blocker), so a saved secret goes only
to the host it was entered for. A save that changes the issuer of a live provider ends the sessions of
everyone linked to the old issuer (not the owner) and pauses their personal keys until they sign in again;
`issuer_change.signed_out` in the preview counts them.

### GET /admin/api/extensions

```json
{
  "extension_packages": {
    "packages": {
      "demo-package": {
        "id": "demo-package",
        "version": "0.1.0",
        "source": { "type": "local_directory", "path": "/extensions/demo" },
        "enabled": true,
        "enabled_at": 1765…
      }
    }
  }
}
```

### POST /admin/api/extensions/validate  (validate before enable)

Request: `{ "source": { "type": "local_directory" | "git", "path": "…" | "url": "…", "ref": "…?" } }`

`200` → `{ "review": { "ok": true | false, "package": { "id": "…", "version": "…" }, "errors": [], "warnings": [], "requires_code_trust": false, "resolved_source": { … }, "package_hash": "sha256…", "object_counts": { "services": 1, "protocol_frontends": 0, "capabilities": 0, "workflows": 0 } } }`

### POST /admin/api/extensions/enable  (install extension)

Request: `{ "source": { … }, "review": { "resolved_source": { "resolved_ref": "git-sha" } } }`.
`review.resolved_source.resolved_ref` pins the exact git SHA from the prior
validate call to prevent TOCTOU.

`200` → `{ "extension_package": { … }, "review": { … }, "service_registry": { … }, "extension_packages": { … } }`

`400 invalid_extension_package` if the package fails validation.
`409 extension_package_conflict` if the package's services conflict with
existing registry entries.

### DELETE /admin/api/extensions/{package_id}?mode=remove|disable  (remove or disable a package)

`mode` is `remove` (default) or `disable`; any other value is `422` from validation.
An optional `If-Match: "os-N"` names the registry generation the page read. A stale
value is `412 generation_mismatch`; a request without the header uses the current
generation.

`200` → `{ "extension_package": { … } | null, "extension_packages": { … }, "service_registry": { … }, "operator_settings_generation": N, "affected_records": [ { "kind", "id", "action" } ] }`,
with `ETag: "os-N"` and `Cache-Control: no-store` (the headers a projected response may carry).
The whole answer is projected (decision D28): `service_registry` as `GET /operator/service-registry`
shows it, `extension_package` and `extension_packages` with each source URL in public form beside
`url_entries` (credentials are configured entries, never values), `review` on enable, and
`affected_records`.

`404 extension_package_not_found` for an unknown id.
`409 extension_package_referenced` (`remove` only) when an access plan still names a record the
package would remove; the message names the plan. `409 extension_package_conflict` when
reinstalling later finds a record an operator kept.

The `installed_records` in `extension_packages` are keyed digests (`{ "kind", "id", "mac" }`
per record; `mac` is `null` for a record an operator had changed before the proofs were made again)
with `installed_records_version: 3`, never record copies.

### GET /admin/api/operator/overrides  (media-job-admission section)

Same endpoint as Users surface. The Settings surface reads
`overrides.media_job_admission`:

```json
{
  "disabled_intents": ["video.generate"],
  "disabled_resource_classes": ["gpu"],
  "reserved_tokens": ["gpu"],
  "max_queue_depth": 5,
  "retry_after_seconds": 30
}
```

### PUT /admin/api/operator/media-job-admission  (save media admission)

Request: any subset of `{ "disabled_intents": [], "disabled_resource_classes": [], "reserved_tokens": [], "max_queue_depth": null | int≥0, "retry_after_seconds": null | int≥0 }`.

`200` → `{ "media_job_admission": { …same shape… } }`

### /admin/api/engine-modes  (modes: engines kept out of use for a while)

A mode is a name, the engines it keeps out of use, and the reason people and apps are told. It lies over the settings of
each engine and never changes them. While it runs, its engines take no new work, finish what they do and are stopped once.
Nothing ends a mode but the owner. An admin may read; only the owner may write. `If-Match` with `revision` is optional.

| Call | Body | Does |
|---|---|---|
| `GET /admin/api/engine-modes` | | read the modes and the running one |
| `POST /admin/api/engine-modes` | `{ "name", "engines": ["<service_id>"], "reason"? }` | make a mode (`201`) |
| `PUT /admin/api/engine-modes/{mode_id}` | the same | change it; a running mode takes the change at once |
| `DELETE /admin/api/engine-modes/{mode_id}` | | delete it (`409 mode_running` while it runs) |
| `POST /admin/api/engine-modes/{mode_id}/start` | `{ "ends_at"?: Unix seconds }` | start it in place of the running one; `ends_at` is what people and apps are told and what their wait follows; it ends nothing by itself |
| `POST /admin/api/engine-modes/normal` | | go back to normal; engines start again when they are asked for |

Every call answers `{ "modes": [{ "id", "name", "engines", "reason" }], "running": null | { "id", "name", "sentence",
"started_at", "ends_at", "engines": [{ "id", "state", "at"?, "work"?, "why"? }] }, "revision" }`. `sentence` is what a refused
request is told. An engine's `state` is `finishing`, `stopping`, `off`, `not_managed` (Azizam cannot stop it; it only gets no
work), `still_running` (it did not stop; `why` says what is known), `running_again` (something else started it), `already_off`
(it was out of use before) or `missing` (removed from the gateway).

### PUT /admin/api/operator/service-availability  (service status override)

Request: `{ "overrides": { "<service_id>": { "state": "available" | "degraded" | "draining" | "maintenance" | "disabled", "reason": "…?", "retry_after_seconds": null | int≥0 } } }`

Setting `state: "available"` with no `reason` clears any existing override for
that service (idempotent clear).

`200` → `{ "service_availability": { "<service_id>": { "state": "…", "reason": null, "retry_after_seconds": null } } }`

---

## Member surfaces (`/me/api`)

The member Home and Status pages read the signed-in person's own view. The
fields below are additive; the payloads keep every earlier field.

### Availability evidence (`availability.evidence`)

Every capability `availability` object carries `evidence`, an allowlisted
summary of the fact behind the state. All times are epoch seconds. A time is
absent when it is not known; the gateway never substitutes the current time.

| Field | Meaning |
|---|---|
| `source` | Where the fact came from: `health` (health probe), `status` (status grid), `lifecycle`, `request` (a recent request receipt), `registry`, `capability`. |
| `kind` | Optional qualifier, for example `no_response` (the check got no usable answer), `disabled`, `unconfigured`. |
| `receipt_status` | For `source: "request"`, the terminal status of that request. |
| `observed_at_s` | When the check or request behind this evidence happened. A failed check is observed at its attempt time, so read it together with `kind` and `last_success_at_s`. Absent when nothing was checked (for example, a service without a health endpoint). |
| `last_attempt_at_s` | The latest check or proven request from this source. Equal to `observed_at_s` today; kept separate so that clients do not have to infer it. |
| `last_success_at_s` | The latest successful check or request from this source that the gateway knows of. Health checks remember it for the life of the gateway process; request evidence looks back over the recent-evidence window (15 minutes). Absent means no success is known, not that none happened. |

A placeholder for an unmeasured service (`status: "unknown"`, no time) never
hides a timed observation from another source.

### GET /me/api/status — capability evidence

Each `capabilities[]` row carries `availability: { "evidence": { … } }`, the
same allowlisted evidence object as the matching `/me/api/home` capability
(fields above). The older top-level `observed_at_s` stays for compatibility.

### Busy versus failing

`status: "busy"` means a status or health check reported the service busy or
degraded and no recent request proves it is failing. When a request to the
service failed with a server error (HTTP 5xx, a timeout, or a disconnect) in
the recent-evidence window (15 minutes) and no later request succeeded, the
capability projects `status: "unavailable"`, `available: false`, with
`evidence.source: "request"`, even if a newer check says busy or degraded.
This projection is for presentation only; routing and fallback do not read it.

### Gateway owner (`gateway` on /me/api/home and /me/api/status)

```json
{ "gateway": { "owner_name": "Sam" | null } }
```

`owner_name` is the display name of the earliest active owner (role `owner`,
not revoked) that has one. It is `null` when no owner has a display name; the
client supplies its own wording ("the gateway owner"). No `owner_contact` is
published: the store has no contact field, and the owner's sign-in email is an
identity, not a contact the owner chose to share.

### Receipts — `refusal` (client, admin and internal audiences)

A receipt for a request that a spending limit refused carries:

```json
{ "refusal": { "code": "budget_exceeded",
               "limit": { "period": "daily" | "monthly" | "request",
                          "scope": "person" | "app" | "provider" | "global" } | null } }
```

- `code` is the error code the caller received: `budget_exceeded`, or
  `provider_needs_reconciliation` when an open charge without a known highest
  cost blocks paid requests.
- `limit` names the limit that refused the request. `plan` is the caller's
  access plan (profile) cap, `provider` a cap on the provider (registry or
  owner setting), `global` the owner's gateway-wide cap. `request` is the
  plan's per-request cap. `limit` is `null` when no single limit applies (for
  example, the price is unknown while a cap is set).
- A chat request for a model whose every route needs a subscription or
  provider that the access plans do not grant carries
  `{ "code": "not_in_access_plan", "limit": null, "side": "person" | "app" }`.
  `side` is `app` when the person's own plan holds a route and the app's plan
  does not, so the owner knows which plan to change; otherwise `person`. The
  receipt's `status` is `rejected`.
- The field holds codes only: no amounts, provider names, plan names or other
  people's usage. It is absent on receipts that were not refused by a spending
  limit or an access plan.
  Clients must use it instead of matching warning or error text.
- Written today by paid chat/embeddings execution and the paid OpenAI-style
  `/v1/decisions` path. The TypeSafe `/v1/decisions` receipts (a separate
  receipt type) carry `error_code: "budget_exceeded"` but no `limit`.

### Plan spend (member response; admin plan fields UNVERIFIED)

The former admin profiles endpoint is removed. The current access-plan list
passes store records through; the presence and shape of `plan_spend` on
those records are UNVERIFIED from `gateway/admin_api.py` alone. The member
description below was not revalidated in this scoped admin-route review.

```json
{ "plan_spend": [
  { "period": "daily", "window": "rolling_24h",
    "spent_usd": "0.300000000" | null, "cap_usd": "1",
    "resets_at": 1765… | null },
  { "period": "monthly", "window": "calendar_month_utc",
    "spent_usd": "0.300000000" | null, "cap_usd": "8",
    "resets_at": 1767… }
] }
```

- One entry per period for which the plan has a cap
  (`remote.budget_usd_per_day`, `remote.budget_usd_per_month`). A plan without
  caps has `[]`. `plan_spend` is `null` when the plan itself cannot be loaded.
- The numbers are the cap barrier's own accounting (the provider spend
  ledger): the daily window is the rolling last 24 hours, the monthly window
  is the UTC calendar month, and reserved (in-flight), settled and unreconciled
  charges all count. USD values are decimal strings.
- `spent_usd` is `null`, with `unknown_reason`, when the spend is not known:
  `ledger_unavailable` (no ledger wired or it cannot be read) or
  `needs_reconciliation` (the plan has an open charge whose highest cost is not
  known; paid requests are refused until an owner settles it). An open charge
  whose highest cost is known counts at that amount. It is never reported as `0` in
  these cases. A ledger file that does not exist yet means no paid request has
  reserved spend, which the barrier also counts as `0`.
- Like the barrier, a `reserved` charge that has expired, has no owning
  process generation, or belongs to another process generation counts as an
  open charge, under the same rule.
- `resets_at` (epoch seconds): for `monthly`, the start of the next UTC month.
  For `daily`, the rolling window has no single reset; this is when the oldest
  counted charge leaves the window and the spend first drops. Always `null`
  when the spend is unknown; for `daily` also `null` when no charge is counted.
- On `/me/api/home` this is the member's own plan (the plan their keys
  inherit). The spend is the plan's total across everyone on it, because the
  caps are shared; it names no person and no request.
- Provider and global caps (owner settings) also refuse requests; they are not
  part of `plan_spend`. A refused receipt names the limit (see `refusal`).

### Accepted limits of these member facts

- **Shared plan totals.** `plan_spend` on `/me/api/home` shows the plan's
  total spend and the daily `resets_at` (the time of the plan's oldest charge
  in the last 24 hours, plus 24 hours). On a plan with very few members this
  hints at when and how much others on the same plan spent. This is accepted:
  the caps are shared, and a member cannot understand a refusal without the
  shared total. No person, request or provider is named.
- **`/v1/decisions` (TypeSafe) refusals.** Those receipts are a separate type
  and carry `error_code: "budget_exceeded"` without `refusal.limit`.
- **Health endpoints that answer 404/405** project `status: "unknown"` with
  `evidence.kind: "no_response"` (unchanged earlier behavior): the gateway
  cannot tell a missing health route from a down service.
- **Same-second evidence.** When two sources observed a service in the same
  second, a check that saw it ready wins over a busy/degraded row; otherwise
  the source merged last wins.
