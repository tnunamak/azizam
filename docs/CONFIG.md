# Configuration reference

All configuration is optional unless stated otherwise. The gateway runs
with default values when these env vars are unset. Some optional path-dependent features are disabled when their paths are not configured. Invalid values can be refused.

## The startup file

`proxy_config.yml` is the startup file. It holds only what the gateway needs before it opens `admin.db`, or what a
running gateway cannot change. The keys are a closed list, `registry/startup.schema.json`, and start-up refuses any
other key. The message names the key and where that setting lives now: a config section in `admin.db`
(`PATCH /admin/api/config/changes`, or the admin UI) or a record of the service registry (Services). Every other setting
is an owner override of a release default in `registry/defaults/`, edited through the config API.

| Key | Type | Env var (overrides the key) | What it controls |
|---|---|---|---|
| `proxy.host` | string |  | Address the gateway binds. Bind 127.0.0.1 unless a proxy or a trusted network needs more. |
| `proxy.port` | integer | `AZIZAM_PORT` | Listener port. |
| `proxy.version` | string/integer |  | Version label that the MCP front door and the config export report. Default 1. |
| `admin.db_path` | string | `AZIZAM_ADMIN_DB` | Path of admin.db, relative to the repository when not absolute. |
| `admin.session_signing_key` | string (secret) | `AZIZAM_ADMIN_SESSION_KEY` | Browser-session signing key, at least 32 bytes. Prefer session_signing_key_env. |
| `admin.session_signing_key_env` | string |  | Name of the environment variable that holds the browser-session signing key. |
| `admin.brand.wordmark` | string | `AZIZAM_WORDMARK` | Optional deployment mark, "name.tld". A generic install shows only the neutral product mark. |
| `admin.oidc.enabled` | boolean |  |  |
| `admin.oidc.display_name` | string | `AZIZAM_ADMIN_OIDC_DISPLAY_NAME` |  |
| `admin.oidc.issuer` | string |  |  |
| `admin.oidc.client_id` | string |  |  |
| `admin.oidc.client_secret` | string (secret) |  |  |
| `admin.oidc.client_secret_env` | string |  |  |
| `admin.oidc.redirect_uri` | string |  |  |
| `admin.oidc.scopes` | string/array |  |  |
| `admin.oidc.admin_emails` | array |  | Addresses that may become the first owner while no owner exists. |
| `admin.oidc.signing_key` | string (secret) |  |  |
| `admin.oidc.signing_key_env` | string |  |  |
| `admin.oidc.authorization_endpoint` | string |  |  |
| `admin.oidc.token_endpoint` | string |  |  |
| `admin.oidc.jwks_uri` | string |  |  |
| `admin.oidc.clock_skew_seconds` | integer |  |  |
| `admin.oidc.groups_claim` | string |  |  |
| `admin.oidc.cookie.name` | string |  |  |
| `admin.oidc.cookie.max_age_seconds` | integer |  |  |
| `admin.oidc.cookie.secure` | boolean |  | false only for a localhost HTTP first run. Set true before the gateway is reached over HTTPS. |
| `admin.oidc.cookie.http_only` | boolean |  |  |
| `admin.oidc.cookie.same_site` | string |  |  |
| `admin.oidc.cookie.path` | string |  |  |
| `admin.oidc.cookie.domain` | string |  |  |
| `auth.public_paths` | array |  | Paths that need no key. Default: /health. |
| `auth.trusted_proxies` | array |  | Proxies whose X-Forwarded-For the gateway honors, as addresses or networks. |
| `auth.setup_allowed_cidrs` | array | `AZIZAM_SETUP_ALLOWED_CIDRS` | Client networks that may claim the first owner account. Loopback is always allowed. |
| `auth.cloudflare_mode` | boolean | `AZIZAM_CF_MODE` | Honor CF-Connecting-IP from verified Cloudflare edge addresses only. |
| `auth.allow_query_param_key` | boolean | `AZIZAM_QUERY_PARAM_KEY` | Accept ?api_key=<key> from clients with no auth header field. |
| `mcp.allowed_origins` | array |  |  |
| `mcp.oauth.enabled` | boolean |  |  |
| `mcp.oauth.access_token_seconds` | integer |  |  |
| `mcp.oauth.refresh_idle_seconds` | integer |  |  |
| `mcp.oauth.refresh_max_seconds` | integer |  |  |
| `mcp.oauth.code_seconds` | integer |  |  |
| `mcp.oauth.request_seconds` | integer |  |  |
| `mcp.oauth.dynamic_client_registration` | boolean |  |  |
| `request_body_limits.json_bytes` | integer | `AZIZAM_REQUEST_BODY_JSON_BYTES` |  |
| `request_body_limits.media_bytes` | integer | `AZIZAM_REQUEST_BODY_MEDIA_BYTES` |  |
| `images.cache_dir` | string |  | Durable media storage for the Library and `response_format: url`. |
| `images.vram_estimates_file` | string |  | Persistent VRAM-per-(workflow,size) measurements. |
| `images.signed_url_secret` | string (secret) |  | HMAC secret for signed media URLs. Empty or unset: generated at first run and kept in <cache_dir>/.url_signing_secret, mode 0600. |
| `images.media_jobs.payload_dir` | string |  | Where queued image job payloads are kept. A storage root. |
| `voices.dir` | string |  | Where custom voices are stored, relative to this file. A storage root. |
| `audio.workflows_dir` | string |  | Directory of the audio workflow graph files. A storage root. |

The checked-in file is a first-run file. It sets `proxy.host` to `127.0.0.1` and `admin.oidc.cookie.secure` to `false`,
so setup works over plain HTTP on this computer, and it names no sign-in provider and no engine. Before you expose the
gateway, set `admin.oidc.cookie.secure: true`, add your reverse proxy's address to `auth.trusted_proxies`, and, if
the owner will claim the first account from another machine, that machine's network to `auth.setup_allowed_cidrs`.
A deployment that kept its own file must carry these keys itself: a file from an earlier release also holds blocks
(`backends`, `model_aliases`, `images.signed_url_ttl`, and so on) that start-up now refuses. Delete each block after
its content is in `admin.db`; the refusal names the section that owns it.

Protected API requests need an App key unless an owner has added the client
address to an App under **Apps & keys → app menu → Trusted addresses**.
Without a key or matching trusted address, the response is `401 key_required`.
A sent key always wins; a placeholder such as `loopback` returns
`401 key_invalid`, even from a trusted address. `X-Forwarded-For` counts only
when the request comes through `auth.trusted_proxies`. Browser sign-in uses
sessions. Authentication cannot be disabled, and there is no global LAN
bypass or unauthenticated Ollama discovery setting.
The gateway refuses to start while `auth.enabled`,
`auth.lan_bypass_enabled`, `auth.lan_bypass_cidrs`, `auth.path_tokens`,
`auth.ollama_compat_discovery` or the env vars `AZIZAM_AUTH_ENABLED`,
`AZIZAM_LAN_BYPASS` and `OLLAMA_COMPAT_DISCOVERY` are set.
Check the effective listener, published ports, trusted proxies and setup networks
before exposing the gateway.

The inventory of every file-borne setting, with its home and how to change it, is generated from the schemas
(`gateway/config_sources.py`). Compose publishes the gateway on host loopback only.

### Removed environment overrides

An environment variable may override a startup key, and it carries secrets. It may not override a setting that lives
in `admin.db`: that would be a second writable home for one value. These variables are no longer read. Each
setting is now an owner override in the section named:

| Removed variable | The setting now lives in |
|---|---|
| `UPSTREAM_READ_TIMEOUT` | section `model_routing`, entry `/upstream_read_timeout` |
| `EMBEDDINGS_TIMEOUT` | the `embeddings` service record (Services) |
| `AZIZAM_MODEL_COMPAT_ENABLED` | section `model_compatibility`, entry `/enabled` |
| `OPENAI_MODEL_ALIASES_FILE` | a release file, `registry/openai_model_aliases.generated.yml`; its path is not a setting |
| `OPENAI_MODEL_DISCOVERY_INCLUDE_PRIVATE` | section `model_compatibility`, entry `/include_private` |
| `IMAGE_MEDIA_JOB_RESUME_ON_START` | section `images`, entry `/media_jobs/resume_on_start` |
| `AZIZAM_PUBLIC_URL` (the gateway's read) | section `instance`, entry `/base_url` (Settings → Instance). `scripts/safe-restart` still reads it from the shell. |
| `AZIZAM_BRAND` (the first-boot seed of the instance name) | section `instance`, entry `/name` |
| `TTS_ENABLED`, `TTS_HOST` (in `azizam.service`; nothing read them) | the `tts` service record |
| `COMFY_ENABLED`, `COMFY_HOST` (no gateway code read them since C9; the old inventory still listed them) | the `comfyui` service record |
| `AZIZAM_USER_SELF_SERVICE`, `AZIZAM_AUTO_CREATE_PERSONAL_APP` (the old inventory listed them; nothing read them) | access plans and the invitation default (Settings → Access plans) |

| Env var | What it controls | Default |
|---|---|---|
| `AZIZAM_PORT` | Listener port; overrides `proxy.port` | `5000` |
| `AZIZAM_SETUP_ALLOWED_CIDRS` | Exact client networks allowed to claim the first password owner; overrides `auth.setup_allowed_cidrs`. Loopback is always allowed. This does not enable anonymous inference access. | loopback only when neither setup setting exists |
| `AZIZAM_DOCKER_SUBNET` | Compose bridge subnet; configure with its gateway to avoid local subnet conflicts. | `172.30.251.0/24` |
| `AZIZAM_DOCKER_GATEWAY` | Compose bridge host address; Compose grants first-owner setup to this exact `/32` peer. Its published port remains loopback-only. | `172.30.251.1` |
| `AZIZAM_REPO_PATH` | Absolute path to the checkout; used by the status endpoint for git-describe and drift checks | Detected from `__file__` at startup |

## Identity provider sign-in

The owner can set **Provider display name** in **Settings → Sign-in**.
It is public text shown as “Continue with {name}”. The `admin.oidc.display_name`
startup setting and the environment variable below use the same validation:
at most 80 characters, no angle brackets, control characters, or line separators.
Leading and trailing spaces are removed. An empty name shows “Continue with
single sign-on”. A saved Settings value overrides the bootstrap name; saving
an empty name clears it even when the environment variable is set.

| Env var | What it controls | Default |
|---|---|---|
| `AZIZAM_ADMIN_OIDC_DISPLAY_NAME` | Public provider name; overrides `admin.oidc.display_name` of the startup file | empty (single sign-on) |
| `AZIZAM_OIDC_CLIENT_SECRET` | Client secret when referenced by `admin.oidc.client_secret_env` | unset |
| `AZIZAM_REMEMBERED_LIST_READS_PER_MINUTE` | Reads of the sign-in page's remembered-people list allowed per minute from one address. An invalid or non-positive value keeps the default. | `60` |
| `AZIZAM_LOGIN_ATTEMPTS_PER_WINDOW` | Password sign-in attempts allowed from one address in 15 minutes, by email or by tile. The 10 attempts per email do not change. An invalid or non-positive value keeps the default and logs one line. | `60` |

## Engine integrations

| Env var | What it controls | Default |
|---|---|---|
| `AZIZAM_COMFY_DIR` | Root directory of a [ComfyUI](https://github.com/comfyanonymous/ComfyUI) installation. Sets the default for `AZIZAM_COMFY_OUTPUT_DIR` and `AZIZAM_COMFY_CUSTOM_NODES_DIR`. | unset (feature off) |
| `AZIZAM_COMFY_OUTPUT_DIR` | ComfyUI output directory (overrides `AZIZAM_COMFY_DIR/output`). Used for recent-renders and disk hot-spot reporting. | `$AZIZAM_COMFY_DIR/output` if `AZIZAM_COMFY_DIR` is set, else disabled |
| `AZIZAM_COMFY_SPILL_OUTPUT_ROOT` | The same ComfyUI output directory, when ComfyUI runs on this machine under the gateway's user. A generated file there is removed once the Library holds the same result; a file that the Library does not hold stays until its result is deleted. After seven days a picture, video or sound that stayed loses the prompt embedded in it; other kinds keep it. See [Data retention](ops/DATA_RETENTION.md). | unset (both copies stay) |
| `AZIZAM_COMFY_CUSTOM_NODES_DIR` | ComfyUI custom_nodes directory (overrides `AZIZAM_COMFY_DIR/custom_nodes`). Used by the status endpoint custom-nodes list. | `$AZIZAM_COMFY_DIR/custom_nodes` if `AZIZAM_COMFY_DIR` is set, else disabled |
| `AZIZAM_SUBSCRIPTION_KINDS_DIR` | A second directory of subscription kind rows (`*.yml`), read after the shipped `providers/subscriptions/` ones. A repeated kind id fails startup. Browser-test fixtures use it for a kind that points at a fake upstream. | unset |
| `AZIZAM_PLAN_RUNNER_HOMES` | The directory that holds the config homes of plans run through a CLI (a kind row with a `runner` section). The Claude plan's home is `<this>/claude-code/owner`; the owner signs in there with the CLI's own login (`CLAUDE_CONFIG_DIR=<home> claude auth login`). The gateway never opens a file in it. | `${XDG_CONFIG_HOME:-~/.config}/azizam` |
| `AZIZAM_PLAN_RUNNER_BIN_DIR` | A directory searched for a runner's executable (the row's `runner.executable`, e.g. `claude`) before `PATH`. | unset (PATH only) |
| `AZIZAM_HOST_MEMORY_MARGIN_GB` | GiB that must stay free for personal requests after a prompt loads model files. Service requests have a separate default reserve. | 12 personal, 20 service |
| `AZIZAM_HOST_MEMORY_WAIT_S` | Seconds a synchronous request waits for host memory before the retryable busy answer. A valid saved memory setting takes precedence over both variables. | 300 |
| `AZIZAM_HOST_MEMORY_MODEL_ROOTS` | Directories that hold the engine's model files, separated by the path separator. The engine directory (`AZIZAM_COMFY_DIR`) adds its models folder and extra model paths. No known root: no prompt waits. | unset |

Host-memory admission is off until the owner enables the saved host-memory setting. These variables supply its defaults; setting them alone does not enable admission.

## Additional operator settings

| Env var | What it controls | Default |
|---|---|---|
| `AZIZAM_RESPONSES_DB` | Responses database path. | repo `data/responses.db` |
| `AZIZAM_METRICS_DB` | Metrics database path. | repo `data/metrics.db` |
| `AZIZAM_RECEIPTS_DB` | Receipts database path. | repo `data/receipts.db` |
| `AZIZAM_MEDIA_JOBS_DB` | Media jobs database path. | repo `data/media_jobs.db` |
| `AZIZAM_ARBITRATION_DB` | Arbitration database path. | repo `data/arbitration.db` |
| `AZIZAM_PROTOCOLS_DIR` | Directory for protocol descriptions. | `protocols` beside admin.db |
| `AZIZAM_DRAIN_RETRY_AFTER_S` | Retry-After seconds during drain; accepts integers 1–3600. | 30 |
| `AZIZAM_ENGINE_CHECK_MAX_CONCURRENT` | Maximum concurrent engine checks. | 2 |
| `AZIZAM_ENGINE_CHECKS_PER_MINUTE` | Engine checks per minute. | 30 |
| `AZIZAM_BASE_URL` | Config CLI URL fallback when `AZIZAM_URL` is unset. | unset |
| `AZIZAM_MEDIA_STAGING_DAYS` | Age in days before old unlocked private staging files qualify for the existing cleanup checks. | 7 |
| `AZIZAM_MEDIA_SPILL_DAYS` | Age in days before completed-run spill files qualify for existing settlement checks. | 7 |

## Status / monitoring

Service records can declare `health_endpoint` and `health_success_path` in
their configuration. The latter is a dot-separated JSON object path: an HTTP
2xx response whose selected value is neither null nor false is positive health
evidence. The path `.` names the whole reply, for a route that answers a bare
JSON string; it also rejects empty text and an empty object. Explicit readiness
failure, starting or busy states take precedence.
For example, a `/system_stats` probe can declare `health_success_path: system`.
An opaque JSON response without such a declaration remains unknown. These
fields are operator-authored registry data and apply after a registry edit;
the startup file holds no service records.

GPU memory and RSS are attributed to services from the same records. A service
owns the processes in its `lifecycle.driver_config.unit` cgroup; a service with
no unit and a local `host`/`port` owns the process listening on that port.
Other processes are reported as `desktop`, and `__unattributed` is device-used
memory minus the sum of the per-process rows. A service can declare
`vram_budget_key` (a variable in the `AZIZAM_GPU_BUDGET_PATH` script, e.g.
`GPU1_LLM`) to be compared with that budget on the status page, using the
memory on the GPU where its process holds the most; a share on another GPU is
shown as spillover with no budget verdict. The sampler
writes the same rows to `metrics.db` as `service_vram_mb` (tags `gpu`,
`service`; slow tier, once a minute). Each 10 s tick it also writes
`vram_free_mb` and `gpu_desktop_alloc_failures` (count of kernel "Failed to
allocate NVKMS memory" lines logged since the last read). The sampler reads the
kernel journal on from a cursor that it commits to `metrics.db` (table
`sampler_state`) in the same transaction as the counts, so failures logged while
the journal was unreadable, a write failed or the gateway was down count once,
on the next tick that reads them. A tick reads at most 2000 journal entries, so
a large backlog is caught up over several ticks. While the journal is unreadable
there is no row and the gateway logs one warning. With no committed cursor
(first run) counting starts at the journal's end. If the committed cursor is no
longer in the journal (rotated away), the gateway logs the gap and restarts at
the journal's end: failures in that gap are not counted, and none are counted
twice.

| Env var | What it controls | Default |
|---|---|---|
| `AZIZAM_GPU_BUDGET_PATH` | Path to a shell script that exports GPU VRAM budget variables (e.g. `GPU0_TOTAL`, `GPU0_DESKTOP`). When unset, budget data is omitted from `/v1/status`. | unset (feature off) |
| `AZIZAM_VRAM_ESTIMATES_PATH` | Path to the persistent VRAM-per-(workflow,size) JSON cache. | `<repo>/cache/vram_estimates.json` |
| `AZIZAM_DRIFT_REPORT_PATH` | Path to the workflow drift status JSON written by `scripts/check_workflow_drift.py`. | `<repo>/cache/drift_status.json` |
| `AZIZAM_PRIVATE_TMPDIR` | The gateway's private temporary directory: multipart spill over 1 MiB, the STT workspace (a relative `chunking.spool_dir`), ffmpeg and ffprobe scratch files, and scratch used through `TMPDIR` by processes the gateway starts. LiteLLM in its own Compose container and engines running elsewhere do not inherit the gateway's `TMPDIR`. Mode 0700, owned by the service user, emptied under a lock at every start; a second gateway on the same directory refuses to start. Must be on disk: the gateway refuses to start when it is on tmpfs or ramfs. Sticky parents are allowed. Other parents must be owned by root or the service user, and writable by no one else (a group with only the owner as member is fine). | `data/private-tmp` beside the admin database; `/var/lib/azizam/private-tmp` in the Docker image, so a bind-mounted `/app/data` owned by a host user still works |
| `AZIZAM_IMAGE_CACHE_DIR` | Redirects only the image-storage figure in monitoring. Generated images use `images.cache_dir`. | `<repo>/cache/images` |

## Media URL inputs

Media inputs accept multipart bytes, asset IDs owned by the calling API key,
data URIs, base64, and HTTP(S) URLs. Filesystem paths are rejected. Gateway
content URLs on the public hosts or configured instance base URL resolve
internally, with signature and ownership checks.
The current request's `Host` and `X-Forwarded-Host` are also recognized so
signed URLs minted on local or unconfigured gateway hostnames can be reused.
Recognizing a host permits only internal content resolution, never a network
fetch to that host.

| Env var | What it controls | Default |
|---|---|---|
| `AZIZAM_MEDIA_FETCH_MAX_BYTES` | Maximum bytes in one URL download. Responses stream under this cap; each redirect is checked. | `268435456` (256 MiB) |
| `AZIZAM_MEDIA_FETCH_ALLOW_PRIVATE_HOSTS` | Comma-separated exact hostnames or IPs that may resolve to RFC 1918 or IPv6 ULA addresses. No wildcards. This does not permit loopback, link-local, or metadata endpoints. | empty |

URL downloads use a 10-second DNS/connect timeout, 30-second read timeout,
60-second total timeout, and at most three redirects. Connections use a checked
IP, the original HTTP Host and TLS hostname, and no environment proxies.
If a checked address cannot connect, the fetch tries the other checked
addresses without resolving the hostname again. IPv6 transition addresses
are checked against their embedded IPv4 destination; IPv6 site-local
addresses are blocked.
Servers must honor `Accept-Encoding: identity` and send uncompressed media.

## LiteLLM sidecar

The chat sidecar runs in one of two launch modes, and the defaults differ:

- **Docker Compose:** LiteLLM runs in its own container. The gateway reaches it
  at `http://litellm:4000`.
- **`start.sh` (bare metal):** the launcher starts LiteLLM on `127.0.0.1:4011`
  and generates any key that you do not set.

| Env var | What it controls | Default |
|---|---|---|
| `AZIZAM_LITELLM_BASE_URL` | URL of the LiteLLM sidecar as seen by the gateway | Compose: `http://litellm:4000`. `start.sh`: `http://127.0.0.1:4011` |
| `AZIZAM_LITELLM_API_KEY` | Shared secret between the gateway and the LiteLLM sidecar. Treat it as a secret. | Compose: `sk-local-litellm`. `start.sh`: generated when unset |
| `LITELLM_MASTER_KEY` | Master key for the sidecar | `start.sh`: the value of `AZIZAM_LITELLM_API_KEY`. Compose: the same shared key |
| `AZIZAM_INTERNAL_LITELLM_KEY` | Internal key used by the gateway for the sidecar. Treat it as a secret. | `start.sh`: generated when unset |
| `AZIZAM_MANAGE_LITELLM` | Use `true` or `false`: the gateway recognizes only literal `true` as managed. Set `false` to stop `start.sh` from starting and watching its own LiteLLM process | `true` |
| `AZIZAM_LITELLM_CONFIG_PATH` | Generated sidecar config file. The gateway writes it and the sidecar reads it. A relative environment override starts at the repository; without one, the LiteLLM service record's `config_path` is relative to the admin database directory. With Compose, use an absolute path in `/app/data`, which both services share. | Compose: `/app/data/litellm.config.yaml`. `start.sh`: `litellm.config.yaml` in the folder of the admin database |
| `AZIZAM_LITELLM_PID_FILE` | PID file for the sidecar that `start.sh` manages | `data/litellm.pid` under the launcher; direct sidecar startup defaults to `litellm.pid` beside the generated config |
| `AZIZAM_LITELLM_RELOAD_INTERVAL` | Seconds between checks of the sidecar config (`start.sh`) | `2` |
| `AZIZAM_PRISMA_PREFLIGHT_TIMEOUT` | Seconds allowed for Prisma checks and client generation (`start.sh`) | `90` |
| `DATABASE_URL` | When set, `start.sh` checks Prisma first, and installs Node for it when none is on `PATH`. | unset |
| `PRISMA_HOME_DIR` | Folder for Prisma's query engine (`start.sh`). Kept in the installation, so that emptying a cache cannot stop chat. | `venv/prisma` |
| `PRISMA_NODEENV_CACHE_DIR` | The Node that Prisma uses when none is on `PATH` (`start.sh`) | `venv/prisma/nodeenv` |

## Launcher and restart script

`start.sh` and `scripts/safe-restart` read these variables. Set them in the
shell, or in `.env.local` for `start.sh`. `start.sh` sources `.env.local` when
the file exists. The file is gitignored.

| Env var | What it controls | Default |
|---|---|---|
| `AZIZAM_CONFIG_PATH` | Startup file that the gateway loads | `proxy_config.yml` |
| `AZIZAM_REQUIREMENTS_FILE` | Requirements file that `start.sh` installs | `requirements.txt` |
| `AZIZAM_REQUIREMENTS_HASHES` | Set to `true` to install with `--require-hashes`. Any other value installs without hash checks. | `false` |
| `AZIZAM_ADMIN_KEY` | Admin key for `safe-restart`. A non-blank value wins over the key file. | unset |
| `AZIZAM_ADMIN_KEY_FILE` | Admin key file for `safe-restart`. Keep it private. | `~/.config/azizam/admin-key` |
| `AZIZAM_URL` | Loopback gateway URL that `safe-restart` controls | `http://127.0.0.1:5000` |
| `AZIZAM_PUBLIC_URL` | Public URL that `safe-restart` checks after a restart. Empty skips the check. | empty (check skipped) |

## Notes

- Relative paths in `proxy_config.yml` (e.g. `cache_dir: cache/images`) are
  resolved relative to the proxy's working directory (the repo root when using
  `start.sh` or the Docker image).
- The startup file may name an environment variable that holds a secret
  (`admin.oidc.client_secret_env`, `admin.session_signing_key_env`). Service records
  reference secrets with the `${env:VAR_NAME}` syntax. See
  [`docs/design/ENGINE_REGISTRY_DESIGN.md`](design/ENGINE_REGISTRY_DESIGN.md)
  for the env-ref convention.
- `chunking.global_concurrency` of a transcription service record is a legacy-named,
  process-local limit. The gateway has no durable multi-worker STT coordinator,
  so each additional Python worker multiplies allowed uploads and reserved disk
  budget.

## Long transcription audio (the service record's `chunking`)

A transcription service that cannot take a long recording in one request sets these in the `chunking` block of its service record. Every
key is optional; a key left out takes its value from the bundled data file `registry/stt_chunking_defaults.yml`, and the
engine page shows which values came from there (`stt_chunking.from_bundled_defaults`).

| Key | Meaning |
|---|---|
| `threshold_seconds` | Files longer than this are cut. A declared `max_segment_seconds` also forces cutting above its limit. |
| `target_seconds` | Distance between cuts. |
| `search_seconds` | The cut goes to the quietest 20 ms frame within this many seconds of each target, subject to the hard maximum. |
| `max_segment_seconds` | The longest piece sent to the engine. No planned piece is longer. At least `target_seconds`. |
| `native_long_audio_offline` | `true` when the engine takes long offline transcription audio whole. |
| `native_long_audio_streaming` | `true` when the engine takes long streaming transcription audio whole. |

A silence that is long for a piece (a fifth of `target_seconds`, at least 3 seconds) gets a piece of its own, because an engine can lose
speech that is only a small part of a piece. This holds for a recording below `threshold_seconds` too. Nothing is left out. An engine that
charges, or that sets `native_long_audio_offline`, keeps the usual cuts.

An engine that reads only WAV declares `upload_format: wav16k` in its service record, beside `chunking`. The gateway then
turns every upload (MP3, M4A, OGG, FLAC, WebM) into a 16 kHz mono WAV before it sends it. Left out, or `as_sent`, the file goes to the
engine as it came. The owner sets it on the engine's page ("Convert recordings to WAV first"). An entry written by hand
under `model_aliases.transcriptions.engines` may state it too.

The same block also declares what the engine does with a request option:

| Key | Meaning |
|---|---|
| `response_formats` | The `response_format` values the engine produces, as a list such as `[json, text]`. The route answers any other value with HTTP 400 `unsupported_response_format` (`param: response_format`) naming the formats the model takes, and sends nothing to the engine. When the name has several engines, the request goes on to the next one the caller may use that lists the format; the 400 comes only when none does. Left out: no format is refused. |
| `prompt_supported` | `false` when the engine has no prompt input. A non-empty `prompt` is then a 400 `unsupported_parameter` (`param: prompt`); an empty one is not an error. Left out: a prompt is passed on as before. |

A record that declares nothing still has one backstop: when `response_format=verbose_json` was asked and the engine's reply
has no `segments`, the route answers 502 `stt_response_format_not_returned` instead of passing on a different shape. A
malformed declaration is a 503 `stt_configuration_invalid`. `GET /gateway/v1/capabilities` lists these values on each
transcription alias row (see [Local client recipes](LOCAL_CLIENT_RECIPES.md#model-aliases-stable-names)).

An uncut file above a maximum declared on the record is refused unless its request mode declares native long audio
(HTTP 422 or 502, code `stt_audio_cannot_be_split`). A record without a declared maximum sends an uncut file whole;
the engine page marks this as no measured limit and offers the measure action.

Only `response_format=json` and `verbose_json` requests are cut: the pieces' replies are JSON objects the gateway can merge.
A `verbose_json` reply keeps its segments: each segment (and word) time moves by the piece's start in the source, segment
ids are renumbered in order, `duration` is the whole source's and `language` is the first piece's. A piece reply without
`segments` fails the request. `text`, `srt` and `vtt`, `timestamp_granularities`, `include`, `chunking_strategy`, streaming
and more than one file keep a long file from being cut; the refusal names the option, the file's length when known, and the
declared maximum.

Pieces do not overlap and the texts are joined as they come. The silence keys (`silence_noise_db`,
`silence_min_seconds`, `silence_search_seconds`) are no longer read. The default-only upgrade removes the old
`silence_search_seconds` field when it still holds the seeded value. The measure action finds good values for an engine
(`scripts/stt-seam-check`, `scripts/stt_seam_check/README.md`).

## Request body limits

Backend requests forward only `Content-Type`, `Accept`, and `User-Agent` from
clients, with `Accept-Encoding: identity`. Configure any backend-specific
headers and authentication through downstream `headers` or backend
`auth_inject` rules. Gateway cookies, CSRF tokens, internal headers and
credentials in query parameters are not forwarded to inference backends.
Native provider paths containing dot segments, encoded delimiters, backslashes
or double slashes return HTTP 400 before policy evaluation or forwarding.

The gateway checks `Content-Length` before routing and counts incoming body
chunks before passing them to a parser. Requests over the selected limit return
HTTP 413 with the OpenAI error code `request_too_large`. Chat authentication runs
before JSON body reads. A declared oversized body may receive 413 before auth.

| Env var | Config field | Default |
|---|---|---|
| `AZIZAM_REQUEST_BODY_JSON_BYTES` | `request_body_limits.json_bytes` | 33,554,432 bytes (32 MiB) |
| `AZIZAM_REQUEST_BODY_MEDIA_BYTES` | `request_body_limits.media_bytes` | 537,919,488 bytes (513 MiB) |

Environment values override the startup file. Both must be positive byte counts;
changes apply when the gateway starts. Image, audio, video, asset upload, gateway media,
workflow and identity routes, and `/sdapi/v1` use the media limit. `/openai/v1`
media aliases use the same limit. The member adapter upload route has its own limit (the
owner's adapter cap plus multipart framing). Other routes use the JSON limit, regardless
of the supplied `Content-Type`. The media default leaves 1 MiB of multipart
overhead above STT's existing 512 MiB file limit. Route-specific file and field
limits still apply.

`request_body_limits.json_bytes` is the cap on an inline image: a `data:` URI in a chat `image_url` part counts toward it,
and base64 makes the picture a third larger than the file. To send a larger image, upload it with `POST /v1/assets`
(multipart, media limit, images only, at most `AZIZAM_MEDIA_FETCH_MAX_BYTES`, 256 MiB by default) and put the returned id in
`image_url.url`. The chat body then holds only the id. See "Recipe: send a large image to a vision model" in
`LOCAL_CLIENT_RECIPES.md`.

## Logical model routes and connection discovery

A base model may declare an ordered `routes` list of exact
`{id, service_id, model_id}` edges. The edge id is a route pin. An ordinary
`/v1/models` listing publishes the logical model and separately named aliases;
route pins remain callable and inspectable by their explicit ids, but are not
ordinary list entries. Target records can set `execution_only: true` to keep
execution targets out of public lookup and discovery.

A local engine can list additional inference fields in its service record, for
example `config.extra_request_fields: [engine_sampling_mode]`. These names
let a client supply values when its request selects that engine. An unpinned
model name with multiple serving engines does not pick up any one engine's
extra fields. The gateway reserves routing, credential and transport fields.

Connection services declare `config.credential_source` with `kind: connection`
(or `cli-session`) and an exact `connection_id`, plus `config.request_protocol`
and the separate billing fact `config.billing_mode`. Both the person's and the
App's access plan must grant that connection. `can_use: all` and `paid_providers`
do not grant it. Static-key paid routes retain their provider grants and spend
limits. A paid fallback also requires `provider_fallback` in both plans.

The snapshot derives model rows from each connection's cached discovery; it
stores no second model list in the registry. Each derived row has one self-route
pin, `<service_id>/<exact_discovered_model_id>`. A refresh changes the next
snapshot; a disconnect retains the models and makes the connection route
unavailable. Owner-authored rows win whole. If another service or an exact alias
already owns a discovered public id, the derived target is execution-only: its
plan pin remains usable, but it claims no new ordinary public name and joins no
owner route group. An OpenAI-name glob cannot take over a compiled group or pin.
To combine services for one logical model, the owner first declares target rows
in each service’s `config.models`, then declares exact route edges;
discovery never infers cross-provider model equivalence.

The catalog includes a logical model if at least one route is authorized. Its
`azizam_routes` contains only authorized route facts: pin, service id, protocol,
billing mode and local readiness. It contains no credential reference or account
identity. Model capability guarantees are the intersection of eligible routes.
A disconnected first edge does not hide an authorized later edge. Catalog
readiness is local evidence, never a provider probe or a permission grant.
