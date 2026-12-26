# Request retention

Status: proposed design, not implemented. 2026-10-19. Base: `main` at
`a372c303`. Owner: the Azizam owner thread. Three choices in this area are
reserved for the owner. Section 18 lists them with a recommendation for each, apart
from the design. The design works for every answer.

## Sources and how claims are marked

Each design claim names its ground. A claim with no ground says
**UNGROUNDED**.

- **[handoff]**: an internal handoff note on request-body retention. It holds the owner tasks, the owner's reserved decisions and two judged reviews (findings F1-F12, I1-I13).
- **[research]**: an internal research note on class-aware retention contracts (26 products). Claim ids such as GW-L2, PT-W1, L14 and OS1, and recommendation ids R1-R10, refer to that file.
- **[reach]**: an internal research note on administrator content reach across 14 products (2026-10-11), synthesis "Bottom line", "Sharing" and "Support and break-glass".
- **Dnn**: decision records D26-D46 of the engine contract. These records are outside the repo.
- Repo paths with line numbers, at `a372c303`. LiteLLM paths
  (`litellm/proxy/...`) are in the installed 1.86.2 package of the repo
  venv.
- **[survey]**: the repo and LiteLLM surveys made for this design on
  2026-10-19, by read-only subagents. The LiteLLM survey read the
  installed source and ran an in-process canary harness, which now lives
  outside the repo at `~/.tmp/llm-probe`. It read the names of the live
  process's environment variables, not their values.
- **[judge r1]**, **[judge r2]**, **[judge r3]**: the independent reviews
  of this design at `26b4d443`, `da9d3a7b` and `8711a9ec` (Codex
  GPT-6.1-Sol, high effort). Their
  findings are applied in this revision.

## 1. Summary

1. **One contract, four kinds.** Azizam keeps request content under one
   policy contract with one decision function, one write path, one reader
   rule, one erasure machine and one per-request control. The contract has
   four content kinds, and each kind has its own purpose sentence. Members
   see two switches. Library prompts and saved conversations share today's
   switch, unchanged. Request history has its own. The kinds are:
   - Library prompts and saved conversations already exist.
   - Request history and Debug captures are new.

   The default values are bundled registry data, not code constants.
2. **The reader floor is in core.** Only the person who made a request can
   read its content through Azizam. For saved conversations, the reader is
   today's person-and-App scope. Data can narrow that set. Nothing in data
   can widen it. Widening is one marked extension point, and it stays closed
   until the owner decides. A delegated credential (a key or an MCP grant)
   reaches the new controls only with a privacy permission that the person
   grants, so existing keys and grants gain nothing.
3. **LiteLLM keeps no content.** Azizam decides retention before a request
   reaches LiteLLM. The generated LiteLLM config and the launch environment
   turn off every LiteLLM place that can keep content. A test reads the
   generated artifact and fails when a content sink can be on.

   Today this is not true on the live host. LiteLLM there has a database
   and writes spend and error rows. Its default ERROR line printed an
   echoed prompt in a measured test. Slice 3 fixes this. When the gateway
   cannot confirm that a database setting does not override the profile,
   it refuses to route through LiteLLM. Slice 3 ships first among the
   behaviour changes.
4. **Facts about other systems are data.** Provider retention facts are
   provider-catalog data with evidence dates. Engine-kept history is a fact
   on the engine's protocol, definition or record, shown in the ledger and in
   the "never save" disclosure. Azizam adds no purge code.
5. **"Never save" says only what is true.** The copy says what Azizam does
   not write. It also names what Azizam cannot control: swap, hibernation,
   crash dumps, the engine's own history and who can reach the engine's
   port.
6. **One contract, three layers of UI.** Presets, a guided form and full data
   editing all show the same contract.
7. **Debug window.** It is one step from the engine check. It captures the
   opener's own requests to one engine for a limited time, and it follows the
   same reader floor and secrets rules as everything else.
8. **Run again.** It makes a new request through the front door, with that
   request's permissions, cost checks and admission.
9. **Phases.** The build is ten small slices (section 17). Slice 1 changes
   no behaviour. It moves today's defaults into data and proves that every
   decision stays the same.

## 2. What exists today

The repo survey for this design (2026-10-19) found these facts. They are the
baseline that must not change silently.

| Store | Content | Default | Reader | Source |
|---|---|---|---|---|
| `asset_prompts` in `data/media_jobs.db` | Prompt text and original workflow metadata of Library media | kept; `retention_cap=never` | maker only, while unexpired | `gateway/prompt_memory.py:29-45,356,429`; `docs/design/PROMPT_MEMORY.md` |
| `responses` in `data/responses.db` | Full Responses `request_json` and `response_json` | `store` defaults to true when the request has a person | person plus App or credential scope | `proxy.py:26797-26804`; `responses_store.py` |
| Receipts in `data/receipts.db` | Structural facts only; key-name guard | kept forever unless the owner sets 30/90/365 days | audience projections | `gateway/receipts.py:29-77,526`; `gateway/receipt_store.py:52-54,211` |
| Execution spool `data/image_media_jobs/mj_*.json` | Full request body of an async media job | durable until the job ends; memory-only for forget, member-off or kill switch | runtime only | `proxy.py:20277-20419`; `docs/CORE_CONTRACTS.md` "Normal asynchronous jobs" |
| STT workspace `data/stt-spool/` | Uploaded audio and its segments | deleted when the request ends | runtime only | `gateway/stt_chunking.py:251,522,529`; `proxy.py:4751-4759` |
| Multipart spill | Any uploaded part over 1 MiB | a temporary file in the system temp directory, deleted at request end | runtime only | Starlette 0.50.0 `formparsers.py:126,209`; `proxy.py:8441,9045,10211,12374,23255` |
| Engine output files `data/processes/<id>.log` | What an engine the gateway starts prints (mode 0600; at most 64 KiB by default, up to 1 MiB) | on | host only | `gateway/engine_process.py:513-531`; D45 |
| LiteLLM subprocess (1.86.2) | Requests in memory. **On the live host it has a database** (`DATABASE_URL` from `.env.local`; Postgres on loopback), so spend rows and error rows are written. Error rows can hold the text of a provider error that echoes the prompt. At the default log level, its ERROR line printed an echoed prompt to stdout, which goes to the journal (measured). | the generated config sets no content switch; no callbacks, no cache | host only | `gateway/litellm_substrate.py:101-116`; `start.sh:9-12,92-148`; `gateway/provider_sidecar.py` (the child inherits the whole environment); LiteLLM survey for this design, 2026-10-19 |

Today the policy is `prompt_memory.decide` (`gateway/prompt_memory.py:136-159`).
Its defaults are code constants (`prompt_memory.py:29,32-33`). The same values
are repeated in `gateway/settings_api.py:19-24`,
`gateway/me_prompt_memory.py:18-20` and `web/src/lib/prompt-memory.ts`. The
per-request control is `extensions["com.azizam.prompts"].mode = "forget"`
(`prompt_memory.py:68-81`; `docs/EXTENSION_TARGETS.md:13`). Chat Completions,
Anthropic and Ollama requests keep no body today (the repo survey, section 6).
Prompt memory has no MCP or CLI surface.

## 3. The contract (owner tasks 1 and 4)

### 3.1 Four kinds, each with one purpose sentence

A **kind** is a reason Azizam keeps content. Core code defines the set of
kinds, because each kind needs a capture point in code. Data gives each kind
its values. A data file that names an unknown kind fails at startup and in CI,
as an unclassified field does under D28.

| Kind | Purpose (the sentence the UI shows) | Exists today |
|---|---|---|
| `library_prompt` | "Library keeps the words that made each thing you created, so you can find it and make it again." | yes: `asset_prompts` |
| `conversation` | "An app can ask Azizam to keep a conversation so it can continue it later." | yes: Responses `store` |
| `request_history` | "Request history keeps what your apps sent for a short time, so you can check it and run it again." | new |
| `debug_capture` | "A Debug window keeps what went to one engine and what came back while you set it up, then deletes it." | new |

The two existing kinds and the new request history serve different
purposes. That is why their defaults can differ without the simple path lying
about the deep one ([handoff] I1; Identity "Try and Library exist to test and
keep results", `docs/PRODUCT_STRATEGY.md:43`). One contract carries the
different values, so the UI shows one model ([handoff] F2 and I1, first fix).

**Overlap rule.** A media request can create both a Library prompt and a
request-history record. Then the two records link. When the maker deletes a
Library item, its linked request-history records go too. Deleting what you
made deletes every kept copy of the words that made it. This keeps the spirit
of "one prompt write path" (`PROMPT_MEMORY.md` "Code challenges"). A second
copy can exist, but only under the same policy and the same deletion.
UNGROUNDED: whether people expect this cascade. A live check of the Library
delete flow covers it (section 16.3).

### 3.2 Where each value lives

The contract has three layers. Each layer can only narrow the one above it.

1. **Bundled defaults: `registry/retention.yml`.** This is data shipped
   with the gateway. It has a closed schema, `registry/retention.schema.json`,
   and the owner can override every value. It holds each group's default
   and choices, and each kind's purpose, parts and readers. Core code has no default of its own. A missing file
   fails startup ([handoff] I7; `docs/EXTENSION_ARCHITECTURE.md:7-10` "Data
   owns ... policy defaults").
2. **Household policy.** The owner's values, in `admin.db`
   `operator_settings`, key `retention`. Today's `prompt_memory` key moves
   there in slice 1 (section 12). It holds `never_keep` (the kill switch,
   one for all kinds). For each group it holds `default_keep` for new
   members and `retention_cap`. For each kind it holds `readers` and
   `parts`. For `debug_capture` it holds `allowed`.
3. **Member choice.** One row per person and **preference group** in the
   member preference table (today: `prompt_memory_preferences`,
   `gateway/admin_store.py:236`). A row holds:
   - `keep` and `retention`;
   - `parts`, for groups that offer a choice (request history: "also keep
     replies");
   - `readers`, which can only narrow.

   A group is a set of kinds that share one switch. `library_prompt` and
   `conversation` form the group `prompts`, because today one member
   preference governs both. It gates Responses storage (`proxy.py:26725`),
   and turning it off deletes saved conversations (`proxy.py:20114`).
   `request_history` is its own group. `debug_capture` has no member row:
   opening a window is the choice (section 9).

   **New member rows.** The household default applies only when a row is
   created: at rollout, at user creation, or when a new group appears. It is
   never applied later to a person who has a row, so a household change
   never widens an existing member. This is today's rule
   (`PROMPT_MEMORY.md` "The household default affects new members only",
   `CORE_CONTRACTS.md` "Member preferences are saved at rollout and user
   creation").

The shape of `registry/retention.yml` (illustrative values; the
request-history default is the owner's decision 1):

```yaml
format_version: 1
retention_choices:          # shared vocabulary; seconds are data, not code
  never: null
  1_hour: 3600
  1_day: 86400
  7_days: 604800
  30_days: 2592000
  3_months: 7776000
  1_year: 31536000
groups:                     # one member switch per group
  prompts:                  # today's prompt-memory switch, unchanged
    kinds: [library_prompt, conversation]
    default_keep: true                # today's value (prompt_memory.py:33)
    choices: [never, 3_months, 1_year]
    default_retention: never          # today's value
  request_history:
    kinds: [request_history]
    default_keep: false               # OWNER DECISION 1 (section 18); new members only
    choices: [1_day, 7_days, 30_days]
    default_retention: 7_days
    member_parts: [accepted]          # "also keep replies" adds received
kinds:
  library_prompt:
    purpose: Library keeps the words that made each thing you created, so you can find it and make it again.
    parts: {allowed: [accepted], default: [accepted]}
    readers: maker                    # see section 4
  conversation:
    purpose: An app can ask Azizam to keep a conversation so it can continue it later.
    parts: {allowed: [accepted, received], default: [accepted, received]}
    readers: scope                    # today's person + App/credential rule (section 4)
  request_history:
    purpose: Request history keeps what your apps sent for a short time, so you can check it and run it again.
    parts: {allowed: [accepted, received], default: [accepted, received]}
    max_record_bytes: 1048576
    readers: maker
  debug_capture:                      # no group: opening a window is the choice (section 9)
    purpose: A Debug window keeps what went to one engine and what came back while you set it up, then deletes it.
    allowed: true                     # the household may set false
    choices: [1_hour, 1_day, 7_days]
    default_retention: 1_day          # counted from the window's end
    window_choices: [5_minutes, 15_minutes, 1_hour]
    parts: {allowed: [accepted, sent, received], default: [accepted, sent, received]}
    max_record_bytes: 4194304
    readers: maker
widening: none                        # OWNER DECISION 3: the only legal value today
disclosure:
  never_save: retention.never_save    # copy key; text in the UI catalog
  content_private: retention.private  # OWNER DECISION 2 changes this copy
```

The validator (core) refuses these:

- A `readers` value outside the core list, or a value given for a kind it
  is not legal for (section 4). `conversation` takes only `scope`.
- A `parts` default outside `allowed`.
- A kind in two groups, or a grouped kind that also has its own `choices`.
- A `default_retention` outside `choices`.
- A choice name missing from `retention_choices`.
- `widening` other than `none`.

The owner's household policy goes through the same validator. Each refusal
names the rule it broke ([research] R3, last paragraph).

### 3.3 One decision, in a fixed order

`retention.decide(kind, request, now)` replaces `prompt_memory.decide`. It is
a pure function of the request's maker, the request's extension, the
household policy, the member's choice, the bundled defaults and any open
Debug windows. It returns `Decision(kind, keep, reason, kept_until, parts)`.
The order is the order today's code uses (`prompt_memory.py:142-159`), with
two kinds added:

1. Kill switch on: `server_disabled`.
2. The request forgets (`com.azizam.prompts.mode=forget`, or Responses
   `store:false` for `conversation`): `request_forget`.
3. No person: `no_person`. There is no maker to read the content
   (`PROMPT_MEMORY.md` "No-key LAN calls ..."). The one existing exception is
   kept: a no-person Responses request with a stable App or credential scope
   and an explicit `store:true` (`CORE_CONTRACTS.md:620-622`).
4. `debug_capture` only. Keep exactly when the household allows windows
   and an open window has this person as opener and the dispatched engine
   as its engine (reason `debug_window`). Otherwise `no_window`. Steps 5 and
   6 do not apply. The deadline is `min(ends_at, closed_at) + window
   retention`, so closing a window early shortens its records' deadlines.
   `parts` is the window's parts ∩ the household parts ∩ allowed.
5. The member's `keep` for the kind's group is false: `member_disabled`.
   Every person has a row for each group (section 3.2), so there is no
   "no row" case at decision time. A row that is missing because of
   contention during initialization degrades to not keeping, as today
   (`PROMPT_MEMORY.md` "Contention during legacy preference initialization
   degrades to no prompt storage").
6. Otherwise keep. `kept_until` is the request time plus the shorter of the
   member's retention and the household cap. `parts` is the member's parts
   ∩ the household parts ∩ the kind's allowed parts. `readers` is the
   narrower of the member's and the household's value.

**Shared App request history (the one opt-in exception to step 3).** A
service App (a shared key, such as a household LibreChat or a kiosk) has no
person, so its requests are not kept by default. Request history for a
shared App can be turned on. When it is on, its requests and replies are
kept under the App's manager (`apps.owner_user_id`) as `request_history`
rows, and the manager's Request history, Delete my history, byte cap and
maintenance apply to them unchanged.

- **Who turns it on.** The App's manager, through `PATCH /me/api/apps/{id}`
  with `request_history`. The household owner, or an administrator who
  answers for the App, does the same through `PATCH /admin/api/apps/{id}`.
  Each change is audited (`app.request_history`). A personal App has no
  such setting, and the route refuses it.
- **Who reads it.** The manager only. The household owner role and the
  administrators grant no content read of these rows (the owner-role rule
  above). The App's name labels the rows on the manager's Request history page.
- **Default.** Off (`history_keep` 0). The period starts at `7_days`.
- **Period and cap.** The App's period, shortened by the household's
  request history cap. The deadline is the earlier of the two, as for a
  member's own history.
- **Parts.** The kind's default: requests and replies. The manager's own
  parts choice and the manager's own switch do not apply to an App's
  rows. Only the App's setting and its state decide them.
- **Order.** Steps 1 and 2 still run first. The App's setting then takes
  the place of step 3 for the App's requests, and of steps 5 and 6 for
  them. Library prompts and conversations for a service App do not change.
- **Refusals.** `app_off` when the App's request history is off.
  `app_disabled` when the App is disabled, or its manager is disabled,
  removed, or no longer the App's manager. The write re-reads the App, its
  manager and the cutoffs under the household lock before it commits, so a
  change between the decision and the write refuses it, and a refused write
  commits nothing. A kill switch or erasure cutoff set after the decision
  refuses it too.

A decision is made before anything persists. That covers the database, the
execution spool, the STT workspace and anything sent to LiteLLM
(`PROMPT_MEMORY.md` "Code challenges": an off request is memory-only).

### 3.4 One per-request control (stable names)

The control stays `extensions["com.azizam.prompts"]`, and its one value stays
`mode: "forget"`. It now covers all four kinds: nothing about this request is
kept as content. The stable-names rule favours extending the existing control
over adding a second one ([handoff] I8; Identity opinionated item 5,
`PRODUCT_STRATEGY.md:25`).

- **Where it is read.** JSON bodies on every data-plane route, which extends
  today's media, speech and Responses routes (`EXTENSION_TARGETS.md:13`) to
  Chat Completions, completions, embeddings, rerank, and the Anthropic and
  Ollama frontends. Multipart requests use the existing form field
  `extensions[com.azizam.prompts][mode]` (`proxy.py:23260-23265`).
- **New: `X-Azizam-Prompts: forget`.** This is the one new name. It is a
  request header for bodies the gateway does not parse (the native lane). It
  is needed because those bodies cannot carry an extension. It sits in the
  gateway's own `X-Azizam-*` namespace (D45 "Headers"). The gateway strips it
  before dispatch.
- **It only reduces.** A request cannot turn keeping on, lengthen a deadline
  or add parts. Widening comes only from the maker's settings. Otherwise
  anyone who holds a personal key could store content against the maker's
  choice. The research proposal says the same: "per-request/member choices
  can reduce retention" ([research] R5). A `mode: "keep"` value was
  considered and rejected for the same reason.
- **Validation is unchanged.** Any other value is `400 invalid_prompt_mode`
  (`prompt_memory.py:68-81`). The extension never reaches the engine.

### 3.5 What a record can hold: parts and the secret floor

A record holds at most three parts. Each is captured at a boundary that
request-shape receipts already name (`gateway/backends/request_shape.py`:
`accepted`, `backend_egress`, `terminal`):

- `accepted` is the request as the gateway accepted it, after
  authentication and validation and before transforms.
- `sent` is the body the gateway sent to the engine, after transforms, plus
  the destination (D42's `destination`: scheme, host, port and path, with no
  credential). Headers appear as names only. A header that carries a stored
  credential shows as "set from the stored key" with no value.
  - For a local engine behind LiteLLM, `sent` is captured at the gateway's
    internal hop (`/internal/litellm/local/{backend}/v1/...`,
    `proxy.py:29440`). That is the true engine egress.
  - For a remote provider behind LiteLLM, the gateway sees only what it gave
    LiteLLM. The part says so: "before LiteLLM's translation for the
    provider".
- `received` is the reply's status, the allowlisted headers (D45
  "Headers") and the body, up to `max_record_bytes`. A streamed reply is
  assembled up to the same bound.

The secret floor is core code. Data cannot change it ([research] R3; [handoff]
I10):

1. **Content kinds exist only on data-plane routes.** The gateway's own
   security operations have no capture point at all: sign-in, invites,
   resets, keys, secrets, OAuth and MCP grants. This is a structural rule,
   not a list a scanner keeps.
2. **The gateway's own authentication material is never captured.** That is
   the header, query parameter or form field from which `authenticate_request`
   (`proxy.py:2325`) read the key. Request headers are kept only from a fixed
   allowlist of non-credential names (content type, accept, the
   `X-Azizam-*` request controls that carry no credential).
3. **Outbound credentials are never in a part.** `sent` is captured before
   `runtime_secrets` attaches stored credentials (D26, D38, D42: a request is
   built once and credentials are attached at the moment of use).
4. **URLs inside a body keep scheme, host and port, and most of the path.** A
   URL runs from its scheme to the end of its token: the next space, or a scheme
   that follows a delimiter (round 9, R9-1). One with an `@` or `%40` anywhere,
   one that cannot be split into a scheme and a host, or one whose token holds a
   `://` that does not start it, is replaced whole by `[url removed]`. Otherwise
   the query and fragment are
   replaced by `?[removed]` and `#[removed]`, query names included, and a path
   segment named as a credential is replaced by `[removed]` (round 7, R7-1). A
   path segment is also replaced when it holds a colon, or when it is 20 or
   more characters from `[A-Za-z0-9_-]` and holds a letter and a digit (round 8,
   R8-1). Round 9 reads the segment after percent-decoding, with its trailing
   prose punctuation set aside and kept (R9-2, R9-3). That is a shape check on
   URL path segments, not a secret detector, so rule 6 still holds for bodies and
   other text. A signed URL is a bearer
   credential ([research] R6; `PROMPT_MEMORY.md` "OpenAI image URLs are bearer
   capabilities"). The record marks this, so Run again knows the record is
   incomplete.
5. **Large media is not copied.** A `data:` URL, or a base64 string over
   64 KiB, becomes `{"omitted": "media", "media_type": ..., "bytes": N}`.
   Multipart file parts are listed by field name, media type and size only.
   There is no content hash: a hash is derived content ([research]
   "Proposed classification", row "Derived content"). Media that is kept
   lives in Library, under `library_prompt`. A blob store for request inputs
   ([research] R6) is not part of this design. Section 17 lists it as a later
   need.
6. **Pasted secrets cannot be detected.** No rule can prove that a message
   holds no pasted secret. The UI says so, and offers forget and "never
   save" ([research] R3, second paragraph). Azizam ships no regex "secret
   detector", because a detector that misses would be a control that does
   less than it says.
7. **Only containers the gateway parses are captured.** These are JSON
   objects, and multipart forms (their fields and part listing). JSON held in
   a string, including a JSON string literal, is cleaned as JSON within one
   work budget per record (round 6, R6-2). A body the
   gateway does not parse is recorded as
   `{"omitted": "unsupported_container", "media_type": ..., "bytes": N}`:
   a non-JSON native-lane body, raw audio, or any other media type. The
   request itself still runs. This is "unknown shapes fail closed for
   persistent capture, while ordinary authorized inference may still pass
   through" ([research] R2).
8. **A field named as a credential is removed, at any depth.** A field
   whose name has a credential segment gets the value `[removed]`. The
   segments are compared in snake, kebab or camel case, after characters
   that show as nothing (format characters and the other default-ignorable
   code points) are dropped (round 6, R6-4): `secret`,
   `password`, `passwd`, `credential(s)`, `authorization`, `apikey`, or
   the pairs `api_key`, `access_token`, `refresh_token`, `id_token`,
   `auth_token`. A plain `token` segment is not one of them, so
   `max_tokens` is kept. This uses names only, like the D43 registration
   test, and no shape knowledge. It catches a native API that takes its
   key in the body. It cannot catch a credential under a neutral name, so
   such a shape needs the per-field extension below, and the disclosure
   names the limit.

**Classification is per container, not per field.** Rules 1-8 are generic.
They use no knowledge of an API shape, so every JSON or multipart shape,
including one that arrives tomorrow, is covered with no new data. Other
containers are not captured. Field-level selectors
(`retention.drop` JSON pointers on a protocol description, [research] R2)
come when a demonstrated shape needs a field dropped that rule 8 misses.
Building them now would be machinery on speculation (`AGENTS.md:39`). This is a deliberate change from
R2's full classifier, made for simplicity. A reviewer should check it.

### 3.6 Storage and the one write path

- `library_prompt` and `conversation` keep their tables
  (`asset_prompts`, `responses`). Their schemas do not change, and no row
  moves.
- `request_history` and `debug_capture` use one new table, `kept_requests`.
  It is an additive table in `data/media_jobs.db`, beside `asset_prompts`,
  so it inherits that store's lock, quarantine, corruption-only recovery
  and `secure_delete` (`docs/ops/DATA_RETENTION.md`, last sections). There
  is no new database file. More important: a Library deletion already
  commits prompts, hides and job rows together in that database
  (`DATA_RETENTION.md`: "Prompts, hides and job deletions commit together
  in the media-jobs database or not at all"). The cascade to linked
  records (section 3.1) joins the same transaction, so a crash cannot
  leave one half done. For a media request, the request-history record and
  the Library prompt are written in one transaction. Its columns:
  - `record_id`, `request_id`, `kind`, `person_id`, `app_id`
  - `engine_id`, `debug_window_id`
  - `created_at`, `kept_until`
  - `parts_json`, `omissions_json`, `policy_version`
  - `linked_asset_ids`
  - `fact_revisions`: the revision hashes of the facts in force when the
    request was sent (section 6.1)
  - a small structural summary: route, model, status, latency, so that a
    record still reads well after its receipt is pruned
- There is **one writer** for all four kinds, `retention.write(decision,
  ...)`. It extends today's `retention_guard`
  (`prompt_memory.py:162`). In one write transaction it re-reads the kill
  switch, the member's choice and the erasure cutoffs under the
  `admin.db` write lock, and refuses a write that a later setting forbids.
  The existing `prompt_memory.put` and the Responses writes
  (`proxy.py:26875,26960`) call through it. New kinds are written once, at
  the request's end (when the receipt finalizes), so a cancelled or failed
  request writes at most one record and the check is done once, late.
- A write that fails never claims success. The receipt's `retention` field
  (section 13.3) is set from the writer's result, after the commit
  ([research] R1, second paragraph).

## 4. Reader scope (owner task 2)

**The core floor.** Each kind has one scope rule, written once in core:

- **`library_prompt`, `request_history` and `debug_capture`** are always
  written with a person. A write without one is refused (section 3.3, step
  3). Their content is projected only when `record.person_id` is not null
  and equals the viewer's person. A null person never matches a null
  person.
- **`conversation`** keeps today's rule exactly (`_responses_row_visible`,
  `proxy.py:25293`). The row needs a matching person **and** a matching
  immutable App id, or credential hash when there is no App. A no-person
  row is visible only through that App or credential scope. The existing
  tests stay the oracle (`tests/test_prompt_memory_responses.py:209,236`:
  same person and a different App is denied; a scoped no-person row is
  retrievable). The conversation's "maker" is that scope, not a person.

For the person-scoped kinds, the viewer's person comes from one of three
places:

- a browser session or OIDC sign-in;
- a personal App key minted by its owner (`admin_runtime.py:2294`,
  `person_for_app_credential`);
- an MCP grant made by that person (`proxy.py:2413`).

The last two are delegated credentials. For Library prompts, a personal key
reads as it does today. For request history and Debug captures, a
delegated credential reads only with the privacy permission, which the
person grants (section 10).

These have no person and can never read content: the owner role, admin and
automation keys, service Apps (except the manager-read request history a
service App can opt into, section 3.3), keys minted for someone else, trusted
addresses and signed URLs. This is the existing prompt-memory rule, extended
to the new kinds (`CORE_CONTRACTS.md:610` "The owner role grants no prompt
access through these APIs"; `PROMPT_MEMORY.md` viewer table;
`HEADLESS_AND_RESOURCES.md` principle 4: "owners see attribution, never
prompt content"). The check runs in the shared read function, not in each
route. It covers:

- list, search and direct-id reads;
- export;
- Run again;
- MCP results;
- receipts' links to content.

[reach] "Enforce the rule in the shared authorization core" names the same
coverage.

**Data may narrow it.** `readers` takes values from a core list. Each
value is legal only for the kinds named:

- `maker`: the floor, and the most it allows today. For the person-scoped
  kinds.
- `maker_signed_in`: only the maker's browser session; no delegated
  credential can read the content. For the person-scoped kinds.
- `scope`: today's conversation rule (above). For `conversation` only,
  and it is fixed there. It is the reason a saved conversation exists: the
  app that saved it must be able to continue it.

A member's `readers` in the `prompts` group therefore narrows Library
prompts only. Conversations keep `scope`. The guided form says so: "Only
when I am signed in (Library prompts and request history; an app can still
continue a conversation it saved)". No `readers` value ever replaces or
skips the conversation scope check.

A household or member value of `maker_signed_in` is a real narrowing.
Today, sharing a personal key shares the maker's prompts
(`CORE_CONTRACTS.md:601-603`).

**Widening is one marked extension point.** It is the function
`retention.reader_allowed(record, viewer, policy)` together with the data
value `widening`. Today the only legal value is `none`. The validator refuses
anything else, so no control in the UI does nothing. The owner's decision 3 selects
what, if anything, comes next (section 18). Each possible answer is one named
slice with its own code, because a widening rule needs a notice, an audit
trail and a revocation path that do not exist yet. Shipping a data value with
no code behind it would be a control that does nothing. This is the honest
limit of "any answer is a data change".

**Server authority stays visible.** The owner runs the machine and can read
its database files, or sign in as a member through a reset link. The UI says
this in the ledger and in the disclosure, as prompt memory does today
(`PROMPT_MEMORY.md` "The owner can read databases ..."; [reach] "Draft member
copy").

## 5. Where request content can land, and LiteLLM (owner task 3)

### 5.1 The inventory

Every place below is named in the "never save" disclosure and in the canary
test (section 16.2). "Azizam controls" means Azizam's code decides whether
the place gets a copy.

| # | Place | When | Azizam controls | Under forget / never save |
|---|---|---|---|---|
| 1 | `asset_prompts`, `responses`, `kept_requests` | per decision | yes | no write ([research] R4) |
| 2 | Receipts | always | yes | structural only; the guard extends to values (section 13.3) |
| 3 | Execution spool `data/image_media_jobs/` | async media jobs | yes | memory only, as today; the job cannot resume after a restart |
| 4 | STT workspace | long audio | yes | Slice 4 puts relative `spool_dir` values inside the private temp directory (row 5) and refuses relative paths that escape it. An absolute path is the operator's explicit choice and is outside the private-root sweep. **One-time deploy step:** with the old gateway stopped, the operator removes leftover `data/stt-spool/` uploads by hand before starting this version. No migration or compatibility shim is provided. |
| 5 | Multipart spill over 1 MiB | uploads | yes, through the temp directory | slice 4 uses a gateway-private directory (`TMPDIR`, mode 0700, on disk), swept under an exclusive lifetime lock before requests start. Multipart spill closes on success, parse failure, disconnect and cancellation without waiting for garbage collection. The unit deliberately has no `PrivateTmp=yes`. The exceptions and anonymous-buffer class are listed below. A deleted temp file can stay in free disk blocks; the copy says "a temporary file, deleted when the request ends". |
| 6 | Gateway logs (journal) | always | yes | D43/D44: no request or upstream text in logs. The canary test checks the journal capture. |
| 7 | Engine output files `data/processes/<id>.log` | engines the gateway starts | the file, yes; what the engine prints, no | the disclosure names it for every engine whose output file Azizam keeps (section 5.3). `log_max_bytes` is existing record data. |
| 8 | LiteLLM process, its stdout and its database | chat-shaped requests | yes, through the generated config and environment | section 5.2. **Today it is not clean**: error rows and the ERROR log line can hold echoed prompts. |
| 9 | The engine's own history | engine-dependent | no | detect-and-advise (section 6) |
| 10 | Provider retention | remote providers | no | provider fact (section 6) |
| 11 | Swap, hibernation image | any memory | no (host) | the disclosure names it ([research] OS1) |
| 12 | Crash dumps | a crash | partly: the shipped unit | `LimitCORE=0` in the shipped `azizam.service`, for the gateway and its LiteLLM child. It is Azizam's own process, not a change to the owner's system. systemd-coredump host settings remain the owner's ([research] OS2). |
| 13 | Backups, WAL, file-system snapshots | host | no | as today: no forensic erasure promise (`PROMPT_MEMORY.md` "Database deletion uses SQLite secure_delete ...") |

All named temporary files holding request content use the private directory,
including video probing and STT measurement sample preparation. Helpers reject
caller paths that escape their private root or configured STT workspace, including
symlink escapes. Derived STT media stays in the source request's directory.
Measurement reports remain in their durable database; job scratch is private and
removed under the existing worker lease. Cleanup also removes pre-upgrade scratch
beside that database while holding the lease.

Approved exceptions to the private pathname root are:

- Cached assets (`proxy._store_asset_bytes`) stage as `<digest><suffix>.tmp`
  beside the target in `IMAGE_CACHE_DIR`, then replace it atomically on the same
  filesystem. The published asset is a durable artifact. Asset metadata sidecars
  also stage beside their targets as `<digest>.meta.json.tmp` for atomic replacement.
- Provider key creation (`gateway.secret_store.load_or_create_secret_key`) stages
  an owner-only file beside the configured key path, flushes it, then publishes it
  with an atomic same-filesystem hard link. This durable configuration artifact
  must be complete before concurrent callers can load it; staging is removed on exit.
- Retained-media thumbnails stage beside the retained asset for same-filesystem
  atomic replacement.
- Retained-media metadata migration stages already-stripped bytes as
  `.metadata-clean-*` beside the asset for the same atomic-replacement reason.
  Staging permissions are `0600`, regardless of the old asset mode; the replacement
  keeps that private mode. Release note: rewritten retained assets now use `0600`
  instead of preserving an existing `0644` mode. Each migration scan removes orphan staging names under
  its scan lock, including bounded or selected-asset scans. A failed unlink is
  reported as pending. Normal completion and errors unlink the staging file.
- An absolute STT `spool_dir` from validated operator configuration is the
  operator's explicit storage choice (row 4). A caller-supplied helper path does
  not grant this exception: parser workspaces must be strict descendants of that spool root,
  and derived media inside the source request's directory.

The old `cache/media_metadata` directory is legacy request-media scratch, not a
new allocation exception or a durable artifact. `proxy._strip_queued_prompt_files`
passes it to the metadata migration for orphan cleanup. Current metadata helpers
use anonymous buffers; durable cached assets and their sidecars remain in the
configured asset cache as described above.

Anonymous `memfd` media buffers are also approved: they have no filesystem
pathname and write no disk file. They live in RAM and close on scope exit or
process death. `media_metadata` fails closed if memfd allocation is unavailable,
through either its Python or libc path; it has no disk fallback. Host swap and crash policies
still apply to RAM (rows 11-12).

Extension installation clones and lifecycle drop-ins are durable operator-selected
package/configuration artifacts, rather than request-media scratch. Their install
locations and same-directory atomic configuration writes are outside this scratch
contract. Temporary extension review clones use the private process temp directory.

### 5.2 LiteLLM keeps no content

**Owner clarification, 2026-10-20 (slice 3).** LiteLLM is the pinned
execution substrate, not an engine under the knowledge boundary. Its unused
tool-name inventory has no disable switch in 1.86.2. The substrate-owned
launcher therefore suppresses only `_enqueue_tool_registry_upsert`, after
checking the exact package version and function-source fingerprint. A mismatch
fails startup closed and requires re-verification; it never patches the venv.
The canary requires tool names, arguments, descriptions, schemas and results
to appear in no table, write queue, spend index or stdout. Numeric budget
counters and aggregate cost metadata remain and are disclosed by the
`litellm-spend-cost-metadata` retention fact in the ledger and "never save"
text. See [source evidence and the canary](../verification/RETENTION_S3.md).

LiteLLM is Azizam's own execution layer (`PRODUCT_STRATEGY.md:197`). Its
sinks are Azizam's sinks ([handoff] F1 and I4; [research] GW-L9). The policy
runs in the gateway before the request reaches LiteLLM. LiteLLM itself must
keep nothing, whatever the policy says. Then no retention choice depends on
LiteLLM's behaviour. "Forget" has nothing to switch off there, and LiteLLM
needs no per-request flag.

The facts below come from the LiteLLM survey for this design (2026-10-19).
It read the installed source (`litellm[proxy]==1.86.2`, `requirements.txt:11`;
`site-packages` paths are in the survey notes) and ran an in-process canary
harness with no ports and no database. The names of the live process's
environment variables were read; their values were not. Three facts drive the
design:

1. **The live LiteLLM has a database.** `DATABASE_URL` reaches it from
   `.env.local` through `start.sh:9-12`, and the sidecar passes the whole
   environment to the child (`gateway/provider_sidecar.py`). Azizam needs
   that database for LiteLLM virtual keys
   (`docs/LITELLM_SUBSTRATE_DECISION.md` "Current state: key ownership").
   So the design cannot simply remove it. It must turn off the content
   tables inside it. No Azizam code reads LiteLLM's spend logs (grep of
   `gateway/`, `proxy.py` and `web/src`, 2026-10-19).
2. **`turn_off_message_logging` does not stop process logs**, in 1.86.2 or
   by design. The `raw_request` fix is in 1.105.0 ([research] GW-L6,
   GW-L12). In the measured harness, a provider error that echoed the
   request put the canary in 4 stdout lines at the default level. Only
   `LITELLM_LOG=CRITICAL` removed them. `redact_messages_in_exceptions` did
   not.
3. **Database rows can override the YAML.** `LiteLLM_Config` rows apply when
   `store_model_in_db` is true, and the database value of
   `store_model_in_db` can itself force that on ([research] GW-L3).

The generated config (`compile_litellm_substrate_config`,
`gateway/litellm_substrate.py:101-116`) and the child's launch environment
state every switch explicitly, even where the default is already off. A later
upstream default change then cannot turn a sink on.

| LiteLLM sink (1.86.2) | What Azizam sets | Today | Ground |
|---|---|---|---|
| Spend rows: messages, response, `proxy_server_request` | `general_settings.store_prompts_in_spend_logs: false`; `disable_spend_logs: true` (key, user and team spend totals still update, so virtual-key budgets keep working; slice 3 tests this) | unset; spend rows written to the live database | GW-L2, GW-L10; survey |
| Error rows (`metadata.error_information`: provider error text, capped; only the keys `input`, `messages` and `prompt` are redacted) | `general_settings.disable_error_logs: true` | unset; written | GW-L2; survey |
| Database settings that override YAML | `general_settings.store_model_in_db: false`, plus the database-override precondition check below | unset | GW-L3; survey |
| Callbacks (`callbacks`, `success_callback`, `failure_callback`) | `[]` for each | unset (empty); no environment variable enables them in 1.86.2 | GW-L1, GW-L10; survey |
| Key and team callbacks (key `metadata.logging`, team `metadata.logging`, team `callback_settings`) | none set; the precondition check (step 2 below) fails closed on any | not checked today | `litellm/proxy/litellm_pre_call_utils.py:476-547,1722-1733`; [judge r2] |
| Message content in logging objects | `litellm_settings.turn_off_message_logging: true`; `redact_messages_in_exceptions: true`; `redact_user_api_key_info: true` (defence in depth only) | unset | GW-L1, GW-L12 |
| Process stdout and stderr | `LITELLM_LOG=CRITICAL` in the child environment; never `--debug`, `--detailed_debug`, `DEBUG` or `DETAILED_DEBUG` | unset: ERROR lines can carry echoed prompts | GW-L11; survey (measured) |
| Per-request debug and no-log fields (`litellm_request_debug`, `no-log`, `success_callback` in a body) | nothing new: the gateway's body allowlist already drops them (`gateway/backends/llm_execution.py:38-124,245-268`); a test pins it | blocked | survey |
| Response cache and Responses polling cache | `litellm_settings.cache: false`; no `cache_params`; `router_settings.cache_responses: false` | unset (off; `litellm.cache` is `None`, measured) | GW-L8, GW-L10 |
| `.env` auto-load by LiteLLM | `LITELLM_MODE=PRODUCTION` | unset (`DEV` loads a `.env` found by walking up; none exists today) | survey |
| Admin UI and API docs | `DISABLE_ADMIN_UI=true`, `NO_DOCS=true`, `NO_REDOC=true` (LiteLLM's own admin UI files stay mounted on 127.0.0.1 behind the master key) | unset | GW-L3; survey |
| Uploads over 1 MiB | `TMPDIR` set to the gateway's private temp directory (slice 4) | system temp | Starlette `formparsers.py:126,209` |
| Image-URL conversion cache (10 entries, 600 s, memory) and other memory caches | none; disclosed under "memory" | n/a | GW-L7; survey |

**Launch environment.** The child gets an allowlisted environment instead of
the gateway's whole environment. The allowlist holds:

- what LiteLLM needs to run;
- the provider keys the sidecar injects;
- `DATABASE_URL` only while virtual keys need it;
- the values above.

Then a stray `STORE_PROMPTS_IN_SPEND_LOGS`, `LANGFUSE_*`, `OTEL_*`,
`LITELLM_LOG` or `DEBUG` in `.env.local` cannot reach LiteLLM.

**The cost of `LITELLM_LOG=CRITICAL`.** LiteLLM's own error lines leave the
journal. The gateway's own lines stay: the status, error class and origin of
each failure (D43 `describe_*`). So the gateway's log becomes the record of
LiteLLM failures. This is a deliberate trade: the journal is host-only (D45),
but "never save" must also be true there.

**The database overrides are checked, and a failure closes the path.** In
1.86.2, a database can switch content capture back on in two ways. The
first is the config table, which overrides the YAML. The second is per-key
and per-team callbacks, read on each request (step 2 below). The config
table works only one way. At startup, LiteLLM turns `store_model_in_db` on when the env var
`STORE_MODEL_IN_DB` is set, when the YAML sets it, or when the
`LiteLLM_Config` row `general_settings` has `store_model_in_db: true`
(`litellm/proxy/proxy_server.py:7409-7435`). Only then does it merge that
row's settings into the config (`:3624-3630`, `:5542-5575`), and it polls
the row every 30 seconds (`:5631-5675`). That poll is what sets
`store_prompts_in_spend_logs` from the row (`:5411-5425`).

The persisted UI settings sync only a fixed list of runtime flags, and no
content switch is on that list (`:7255-7285`;
`ui_crud_endpoints/proxy_setting_endpoints.py:191-200`). That list does
include `forward_client_headers_to_llm_api`.

The settings API cannot prove the content switches either:
`/config/list` reports only selected general settings, without the two
disable switches. It reads the database row, not the effective values
(`:14252-14275`, [judge r1]). So the gateway checks the precondition
itself:

1. **Environment.** The child's allowlisted environment never carries
   `STORE_MODEL_IN_DB`, and the YAML sets `store_model_in_db: false`.
   Deterministic tests cover both. Steps 2-5 apply to the managed LiteLLM,
   the one `start.sh` starts. Step 6 covers the shipped Compose service,
   and step 7 any other.
2. **Database rows.** It reads these with read-only queries, using the
   `DATABASE_URL` it already has. `start.sh:9-13` exports the sourced
   environment to both the gateway and the sidecar (`start.sh:105-107,173`).
   - The `LiteLLM_Config` rows `general_settings` and `litellm_settings`.
     The precondition fails when `store_model_in_db` or
     `store_prompts_in_spend_logs` is true, or when a `callbacks`,
     `success_callback`, `failure_callback` or `cache` key is present.
   - Key and team logging. LiteLLM 1.86.2 reads callbacks per request from
     a key's `metadata.logging`, a team's `metadata.logging` and a team's
     `callback_settings`. It adds them after the gateway's body allowlist
     (`litellm/proxy/litellm_pre_call_utils.py:476-547,1722-1733`; [judge
     r2]). The precondition fails when any key or team row has a non-empty
     value in one of these. The gateway's own virtual-key create path
     (`gateway/admin_api.py:1126-1167`) already allows only listed fields.
     It also refuses a team that fails the check, and re-runs the check
     after each of its own key writes. The maintenance loop re-runs the
     whole check hourly.
3. **The check is bound to one LiteLLM process.** `start.sh` writes the
   managed LiteLLM's pid file (`AZIZAM_LITELLM_PID_FILE`, default
   `data/litellm.pid`, `start.sh:95`), and its watcher can restart LiteLLM
   on its own (`start.sh:127-144`). The gateway identifies a generation by
   the pid in that file plus the process start time from `/proc`. This is
   the trust rule the repo already uses for state files (commit `b4ecc83d`:
   "trust a state file only when pid, start time, group and command line
   agree"). A passed check belongs to one generation. Before each
   LiteLLM-bound request, the gate compares the current generation with the
   checked one, which costs one `stat` and one small read. On a change, it
   checks again before it routes. A restart with an unchanged config is
   therefore checked again too.
4. **The boundary is exact: content execution only.** Requests to LiteLLM
   are built with `llm_execution.litellm_url` (`gateway/backends/llm_execution.py:210`).
   They have two purposes:
   - **Execution** carries request content, and it is gated. These are the
     chat lanes (`proxy.py:28337`) and the paid-provider leg
     (`gateway/provider_execution.py:555`).
   - **Management** carries no request content, and it is not gated: model
     listing (`proxy.py:24759`) and virtual-key administration
     (`gateway/backends/litellm_admin.py:112,163`).

   So the owner can still list and delete an offending key while execution
   is refused. That is the remedy ([judge r3] finding 2). A structural
   test lists every caller of `litellm_url`. Each caller must be either
   gated execution or a listed management caller, with the reason it
   carries no content. A new caller fails until it is classified. Direct
   engine traffic and the internal hop (LiteLLM calling back into the
   gateway) do not reach LiteLLM's front door, so they are outside the
   gate.
5. **Fail closed for the managed LiteLLM.** Until the check passes for the
   current generation, every request through that gate gets `503
   litellm_content_unverified`. This is a gateway refusal with a plain
   sentence that names the setting and the fix. The engine page shows the
   same attention item. A check that cannot run (for example, the database
   is unreachable) also fails closed. With no database, the database part
   of the check has nothing to read and passes.
6. **The shipped Compose LiteLLM gets the same profile.** `docker-compose.yml`
   is Azizam's own file. Its `litellm` service runs the config the gateway
   generates (`docker-compose.yml:30-52`), and today its environment holds
   only `LITELLM_MASTER_KEY`. So the profile's environment values
   (`LITELLM_LOG=CRITICAL`, `LITELLM_MODE=PRODUCTION`, `DISABLE_ADMIN_UI`,
   `NO_DOCS`, `NO_REDOC`) are added there. A test parses the file and
   asserts that the service environment equals the profile, that there is
   no `DATABASE_URL`, and that the config is the generated one. With no
   database, the database part of the check has nothing to read and passes.
   The pid generation does not apply in a container. The config and the
   environment are static files that the test covers. If the owner adds a
   database to that service, the gateway runs the database check when its
   own environment has the URL. Otherwise it reports the status `unmanaged`
   (step 7).
7. **A LiteLLM that Azizam does not run is disclosed, not refused.** This
   applies to `AZIZAM_MANAGE_LITELLM=false` with an owner-run LiteLLM
   (`start.sh:52`), to a substrate endpoint that is not the managed or the
   Compose one, and to a Compose service whose database the gateway cannot
   see. Its status is `unmanaged`. The ledger and the "never save" text
   move it to "What Azizam cannot control", with one of two sentences:
   - For a LiteLLM that Azizam does not run: "LiteLLM, which runs chat for
     Azizam, is run outside Azizam. Azizam cannot confirm that it keeps
     nothing."
   - For the shipped Compose service with a database the gateway cannot
     see: "Azizam cannot check the database settings of the LiteLLM that
     runs chat for it." The owner may record that they configured it to keep nothing,
   and the ledger shows that as declared by the owner, not observed. This
   is the boundary already used for engines and providers. It is not a
   control that does nothing: the copy changes, and it never claims what
   Azizam cannot see.

This is a deliberate behaviour change. On the live host it could refuse
chat on the first deploy, if such a row exists. So the read-only count in
section 19 runs before slice 3 deploys. The check reads LiteLLM's own table
names. That is allowed: LiteLLM is the pinned, managed substrate, and
`gateway/litellm_substrate.py` already knows it. It is not engine knowledge.
Any LiteLLM upgrade re-verifies these line references (the pin is
hash-locked, `PRODUCT_STRATEGY.md:200-201`).

Limit: a host process holding the LiteLLM master key or direct database
access could change settings in LiteLLM's memory after the check, through
`/config/update`. On this host that is the owner, and Azizam does not call
that route. A test pins that no gateway code calls it.

**What is already stored is unknown.** Rows that LiteLLM wrote to the live
database before slice 3 stay there. Turning switches off does not remove old
rows ([research] GW-L3, "no retroactive cleansing"). How many exist is not
known: counting them needs a read-only query of the live database, which
needs the owner's OK (section 19). Deleting them is the owner's choice, not a
migration step.

**Not request content, but identity leaves the machine.**
`forward_client_headers_to_llm_api: true` (set today for cancel correlation,
`litellm_substrate.py:108-115`) also sends the `x-azizam-app` and
`x-azizam-key-prefix` headers to remote providers (measured). The ledger
names this. Slice 3 proposes sending only `X-Azizam-Request-Id` to LiteLLM,
after it confirms the internal hop needs nothing more.

**Proof.**

1. A config test compiles the config from a fixture registry. It asserts the
   values above and a closed set of allowed keys in `litellm_settings`,
   `general_settings` and `router_settings`. A new sink key fails the test
   until it is classified, in the spirit of D28 and D34.
2. A launch-environment test gives the sidecar's environment builder a
   poisoned environment and asserts that none of those variables reach the
   child: `STORE_PROMPTS_IN_SPEND_LOGS`, `LANGFUSE_PUBLIC_KEY`,
   `OTEL_EXPORTER_OTLP_ENDPOINT`, `LITELLM_LOG=DEBUG`, `DEBUG=1`,
   `DATABASE_HOST`.
3. The in-process canary test is described in section 16.2.
4. The precondition check is tested against a fixture of query results.
   With each overriding row, each key or team logging value, and a failed
   query, chat through LiteLLM is refused with
   `litellm_content_unverified`. With a clean result, chat goes through.
   Generation tests cover:
   - a restart with an unchanged config: checked again before the first
     request;
   - a pid file that does not match the process start time: treated as
     unchecked;
   - a substrate endpoint change and `AZIZAM_MANAGE_LITELLM=false`: status
     `unmanaged`, disclosed, not refused;
   - the paid-provider leg: gated;
   - while execution is refused, listing and deleting a virtual key still
     work;
   - `docker-compose.yml`: the `litellm` service matches the profile.

   A live check runs the check against a scratch LiteLLM database (16.3).
5. The admin preview (`GET /admin/api/operator/litellm-config`, D30) shows
   the content switches and the result of the last precondition check.

### 5.3 "Never save" copy that stays honest

The disclosure is data (`disclosure.never_save`). It is assembled from facts,
not written as one promise. This is the default text with no engine facts
added (draft; the UX review owns the final words):

> Azizam does not save this request in its database or its logs. While the
> request runs, it is in this computer's memory. Long audio, and uploads
> over 1 MB, also pass through temporary files in Azizam's private folder.
> Those files are deleted when the request ends, but the disk can keep
> their old blocks. The computer can copy memory to swap space, to a
> hibernation file or into a crash report.

When the engine is one that Azizam starts and keeps an output file for
(section 5.1, row 7), one line is added:

> <engine> prints to a file that Azizam keeps on this computer (the last
> 64 KB). If <engine> prints what it receives, that file holds it.

Facts are added for the engine and provider the request goes to (section 6):

> ComfyUI, which Azizam reaches at this computer's own address, keeps its
> own history of requests in its memory until it restarts. It drops the
> oldest entry only once it holds more than 10,000. Anything that can reach
> its port can read or clear that history. Azizam does not clear it.

and

> OpenAI keeps prompts and outputs for up to 30 days to check for abuse
> (checked 2026-10-19).

Words such as "only you", "end-to-end" and "erased" never appear unless they
are true ([reach] "Draft member copy"; [handoff] F4).

## 6. Facts about other systems are data (owner tasks 5 and 6)

Both kinds of fact use one schema, `retention_fact`:

```yaml
- id: abuse-monitoring
  holds: prompts and outputs          # plain words; who/what is kept
  where: provider abuse-monitoring store
  how_long: up to 30 days             # or "unknown"; never a guess
  default: on                         # on | off | conditional
  condition: null                     # e.g. "when started with a request-recording setting"
  reach: provider staff on review     # who can read it, as stated by the source
  control: ask the provider for modified abuse monitoring
  evidence_url: https://...
  checked: 2026-10-19                 # the date someone read the source
  confidence: documented              # documented | inferred | unknown
```

### 6.1 Provider retention facts (task 5)

- **Where.** A new optional list `retention_facts` in each
  `providers/catalog/<id>.yml`. The loader in `gateway/provider_catalog.py`
  validates it against the schema above. Today the loader silently ignores
  unknown keys (repo survey, section 9). This key is validated, not ignored.
- **Who updates.** The bundled catalog is updated by a PR, like any catalog
  change. The owner can add, edit or remove facts for a configured provider
  in the provider's settings (DB). The ledger shows the owner's version and
  labels it "set by the owner". A removed bundled fact does not come back
  after an upgrade: an explicit empty list is kept ([research] R2 "No hidden
  vendor defaults that reappear after removal").
- **Staleness.** The ledger shows `checked`. A fact older than a
  data-defined age (`stale_after_days` in `registry/retention.yml`, default
  180) shows "this was last checked on <date>". Azizam never fetches the
  source automatically: no network calls on read ([research] R8 "Viewing the
  ledger must never resend the request").
- **History: immutable revisions.** A fact's revision is a hash of its
  canonical JSON. When a request is sent, each fact in force is appended
  once to an append-only table, `retention_fact_revisions` (revision hash,
  fact JSON, first seen), in `media_jobs.db`. The receipt records the
  revision hashes. The ledger of an old request renders the stored
  revisions, so an edit, a removal or an upgrade cannot rewrite what it
  said ([research] R8 "preserve the evidence date and exact
  route/model/config used"; [judge r1] finding 10). A revision row holds no
  request content, so it has no deadline. A kept record carries the same
  revision hashes (section 3.6), because a record can outlive its receipt
  (receipts can be kept for only 30 days, `gateway/receipt_store.py:52-54`).
  A revision is pruned only when no remaining receipt **and** no remaining
  kept record references it ([judge r2] finding 3).
- **Library prompts and conversations keep their schemas.** They do not
  carry revision references. Their ledger uses the revisions on their
  receipt while the receipt exists. After the owner's receipt setting has
  removed the receipt, the ledger shows today's facts, labelled: "Today's
  facts. The facts in force when this was made are no longer kept: its
  receipt was removed under the receipt-retention setting." This is
  honest and needs no change to the existing tables ([judge r3] finding
  3). Adding references to those tables can come later, if someone needs
  the history.
- **Seed.** The seed comes from the corrected research: PT-O1 for OpenAI,
  GW-O1 to GW-O3 for OpenRouter, PT-A* for Anthropic, PT-G* and PT-VX3 for
  Gemini through the OpenAI-compatible route. PT-VX3 records implicit
  caching on by default for supported Gemini models. Only claims marked
  HIGH are seeded. UNVERIFIED claims are seeded as `how_long: unknown`.

### 6.2 Engine-kept history (task 6)

A `retention_fact` can sit at three data levels. The most specific level
wins:

1. **The protocol description** (`registry/protocols/<id>.yml`), for
   history that comes with the API shape. `node-graph` gets:
   - `holds: submitted graphs, their inputs and outputs`
   - `how_long: in memory until the engine restarts or clears it; the oldest entry is dropped when it holds more than 10,000`
   - `reach: anything that can reach the engine's port; no sign-in in a default install`
   - evidence L13 and L14

   The protocol already names this history (`graph.history`,
   `graph.delete_history`, `registry/protocols/node-graph.yml:22-30`).
2. **The engine definition** (`registry/engine_definitions.json`), for
   history that depends on a server's launch settings. One example is a
   server that records request bodies to temporary files when started with
   a request-recording setting (`default: off`, `condition: ...`;
   [research] addendum, Ollama `OLLAMA_DEBUG_LOG_REQUESTS`). The definition
   is matched by the existing detection rules, which name API shapes, not
   engines (`registry/engine_definitions.json` "notes").
3. **The engine record** (`config.retention_facts` on the service record).
   The owner edits it on the engine page, for example: "I start it with
   request recording on", or "my install has no history". An explicit empty
   list overrides the levels above it.

**Reach is part of the fact.** L14 shows that the history is readable and
clearable by anything that can reach the port. So the ledger joins the fact
with what Azizam already knows about the engine's address, from the engine
check's `is_this_computer` and destination checks
(`gateway/engine_check.py:147,191`):

- "on this computer only" when the address is a loopback address;
- "on your network" otherwise.

The engine's address is something Azizam knows. The engine's bind address is
not. So the text says "Azizam reaches it at <address>", not "only this
computer can reach it". UNGROUNDED: whether loopback-only reach can be
proven from the gateway side. It cannot be proven in general, so it is not
claimed.

**No purge code.** Azizam does not clear engine history. This is
detect-and-advise: Identity "a repairer of broken engines (it detects and
advises)", `PRODUCT_STRATEGY.md:44`; [handoff] I6. The advice is a fact
field, `control`. For example: "The history is cleared when ComfyUI
restarts, or by ComfyUI's own clear-history action. Keep ComfyUI's port
reachable only from this computer." Both facts come from L13 and L14 (an
in-memory dictionary; `POST /history` clears it; the default bind is
127.0.0.1). L13 found no setting that turns history off, so the advice
does not offer one. One existing behaviour is kept and not widened: a
maker's explicit video DELETE also asks the engine to drop that
one job's history entry, through the protocol's declared
`graph.delete_history` operation (`proxy.py:12320-12328`). It is data-driven
(a protocol operation, no engine name) and acts only on the maker's own job.

**The boundary guard stays green.** Facts are data files and DB fields. The
code that reads them names no engine. `tests/test_engine_knowledge_boundary.py`
and its ratchet do not move.

## 7. The ledger: who could see it

The ledger is one read-only view, with no network calls, built from data the
gateway already has ([research] R8). It appears in three places:

- next to each kept record;
- in the settings disclosure;
- in the "never save" text.

It answers, in plain words:

1. **Who can read it in Azizam.** "Only you", made exact per kind while
   `readers` is `maker`:
   - A Library prompt adds "and anyone holding one of your personal App
     keys". That is today's delegation (`CORE_CONTRACTS.md:601-603`).
   - Request history and Debug captures add "and the keys and connected
     apps you gave the privacy permission", when any exist.
   - A conversation says "you, through the app that saved it".
2. **Who runs the machine.** "The owner, <name>, runs this computer and can
   read its files."
3. **Where it went.** The engine or provider, by display name. It shows the
   destination's provider facts and engine facts with their checked dates
   and their reach.
4. **What Azizam keeps.** Each kind kept for this request, with its deadline.
   Omitted parts show with their reason.
5. **What Azizam cannot control.** Rows 9-13 of section 5.1, and an
   unmanaged LiteLLM (section 5.2, step 7).

It distinguishes what Azizam observed ("Azizam sent this to <engine> at
14:02") from what a source declares ("the provider says it keeps prompts for
up to 30 days") and from what is unknown. It never says that a provider
deleted something.

## 8. Layered UX: three views of one contract (owner task 7)

The UI has three layers. Each one reads and writes the same household policy
or member choice object (section 3.2). None has state of its own (Identity,
`PRODUCT_STRATEGY.md:53-56`).

1. **Presets** (registry picks). These are named policy objects in
   `registry/retention.yml` under `presets`:
   - **Keep nothing:** both member switches off (prompts and
     conversations; request history).
   - **Prompts and conversations:** today's behaviour, and the state after
     migration.
   - **Prompts, conversations and 7 days of request history.**

   Picking a preset writes its values. When the stored values match no
   preset, the picker shows **Custom**. The UI never pretends a preset is
   still in force.
2. **Guided form.** One row per preference group: its purpose sentences,
   an on/off switch, the retention choice and, for request history, "also
   keep replies". "Also keep replies" is the member's `parts`. Under each
   row the form shows the ledger preview for a typical request (section 7) and the consequence of the change in plain words. For
   example: "Turning this off deletes 41 kept requests now. This cannot be
   undone." The owner's form adds the kill switch, the caps, the household
   `parts` and `readers`, and "Allow Debug windows". A member's form adds
   "Only when I am signed in" (`readers: maker_signed_in`). It shows the
   owner's caps as limits, not as errors.
3. **Full data editing.** The policy object as YAML or JSON, with the
   schema and the validator's plain refusals. It is the same object the
   REST API returns.

The essential complexity is four kinds × (keep, retention, parts, readers) ×
three layers of authority. The UI hides it this way:

- A member sees two switches. The first is "Remember my prompts and saved
  conversations", today's switch, unchanged. The second is "Request
  history". A saved conversation also needs the app to ask for it
  (`store`). Debug captures exist only inside a window.
- The owner sees one form.
- Only the expert layer shows parts and readers.

## 9. Debug window (owner task 8)

**Purpose.** The owner sets up a new engine or API shape and needs to see
what Azizam sent and what came back (Identity "Can an owner support a new
engine, vendor API or wiring today?", `PRODUCT_STRATEGY.md:50-51`; [handoff]
I9).

**Where.** The engine check result on the Add engine and engine pages has a
button: **Watch the next requests** (`web/src/app/engines/*`). It sits next
to the real test (`gateway/engine_admin.py:1490,1508`). That is one step
from the check.

**What it is.** A row `debug_windows`, with these fields:

- `id`
- `opener_person_id`
- `engine_id`
- `opened_at`, `ends_at`, chosen from `window_choices`
- `parts`, chosen at opening from the allowed parts (default: all three)
- `retention`, chosen from `choices`
- `closed_at`

**Opening a window is the opener's explicit consent to keep content for a
bounded time.** So `debug_capture` has no member switch (section 3.2).
Decision step 4 keeps the opener's own requests to that engine while the
window is open. Steps 1-3 still apply: the kill switch, a forgetting
request and the no-person rule all win over a window. The household can
forbid windows (`kinds.debug_capture.allowed: false`); then opening returns
`403 debug_windows_disabled`.

Each record expires at `min(ends_at, closed_at) + retention`. Closing a
window early shortens its records' deadlines to match. A window can be
closed early. Closing a window or deleting its records uses the normal
erasure path. A request still in flight when its window closes is refused
at write time (section 12).

**Rules (all in core):**

- **Openers.** Only a person with the engine-admin role (owner or
  administrator, the roles that may run the engine check:
  `owner_openapi_routes.json:458-466`) can open a window. The opener must be
  a person. Automation keys have no person and are refused
  (`409 debug_window_needs_person`).
- **Reader floor.** A window captures only requests whose maker is the
  opener: requests from Try, from the opener's personal App keys or from
  their MCP grant. It never captures another member's requests or no-person
  traffic, such as a household LibreChat on a service App. That traffic can
  carry other people's words (section 4). To debug a shared app, the owner
  points it at a personal key for the session. The UI says so in one
  sentence.
  This is the debug window rule only. A shared App's request history is a
  separate opt-in (section 3.3), and debug windows do not use it.
- **Secrets.** Parts follow the secret floor (section 3.5). The `received`
  part of an error reply follows the engine check's existing rule
  (`engine_check.guarded_fetch`, `gateway/engine_check.py:598`; D44
  "Limits"):
  - The owner sees the engine's words, with every spelling of a registered
    secret removed.
  - An administrator whose request went out with the owner's stored key
    sees status and shape only, with the body withheld.
  - Success replies are the trusted engine's product and show as sent
    (D45b).
  - The view is a management output, so it leaves through the one egress
    (D31). Part bodies are a new projection class `MakerContent`. It is
    emitted only to the record's maker after the scope check (section 4)
    and is forbidden for every other audience (D28 default Forbidden).
    `MakerContent` ships with the first content surface, request history
    (slice 5), not with the Debug window.
- **Honesty.** While a window is open, the header of every page the opener
  sees shows "Debug window open for <engine>, 12 minutes left". The receipt
  of each captured request says `retention.kind: debug_capture`.

## 10. Surfaces: REST, MCP and CLI for every control (owner task 8)

Every control is in one support matrix. Supported surfaces get the same
semantic tests. A route inventory test fails when an operation is missing
from the matrix (`HEADLESS_AND_RESOURCES.md` "Support matrix, not a parity
ritual"; Identity item 6).

**Who may use these controls.**

- **A browser session** of the person may use every control in the table
  below. A widening write checks the session is live in its own
  transaction (D41).
- **A delegated credential** (a personal App key or an MCP grant) may use
  the retention, kept-request and Debug-window controls only if it carries
  the **privacy permission**. The person chooses it when minting the key
  (minting already needs a recent sign-in, D36) or on the MCP consent page,
  where it is shown as an extra line: "Read and delete what Azizam keeps
  for you, and change your privacy settings". It defaults to off.
- **Existing keys and grants get no new reach.** The MCP consent page
  promises that an app "can't change your plan, keys, people or settings"
  (`web/src/app/authorize/page.tsx:108`), and grants have only the `mcp`
  and `offline_access` scopes (`gateway/mcp_oauth.py:80-81`). So the
  permission is a new scope, `privacy`, and existing grants do not have
  it. Without the permission, a delegated credential keeps exactly what it
  has today: a personal key can still read the maker's Library prompts
  through the existing routes (`CORE_CONTRACTS.md:601-603`), and every
  credential can use the per-request forget control.
- **Why the permission exists.** Without it, a leaked personal key could
  turn history on, capture the maker's requests from every other device,
  and read them later.
- **Household policy** needs the owner role: a session, an owner automation
  key (as today, `owner_openapi_routes.json:337,341`), or an owner's MCP
  grant with the permission.

| Control | REST | MCP | CLI (Restish over OpenAPI) |
|---|---|---|---|
| Household policy: read, write, preset | `GET/PUT /admin/api/settings/retention` (`If-Match`) | tool `retention`, action `household_get` / `household_set` (owner person) | `restish azizam get-retention-settings` / `put-retention-settings` (owner key) |
| My choices | `GET/PUT /me/api/retention` (session); `GET/PUT /gateway/v1/me/retention` (delegated credential with the privacy permission) | `retention` `mine_get` / `mine_set` | `restish azizam-app get-my-retention` / `put-my-retention` |
| My kept requests: list, read, delete, delete all | `GET /gateway/v1/requests`, `GET /gateway/v1/requests/{id}`, `DELETE ...{id}`, `DELETE /gateway/v1/requests` | tool `requests`, actions `list` / `get` / `delete` / `delete_all` | `restish azizam-app list-requests` etc. |
| Library prompt delete (existing) | `DELETE /me/api/prompt-memory/prompts` becomes `DELETE /gateway/v1/requests?kind=library_prompt` | `requests` `delete_all` with `kind` | same |
| Ledger | `GET /admin/api/me/retention/ledger`; `GET /admin/api/requests/{request_id}/retention/ledger`; `GET /admin/api/settings/retention/ledger` | `requests` `ledger` | owner OpenAPI operation `owner_get_admin_api_requests_request_id_retention_ledger`; admin bearer key |
| Debug window: open, close, list, read | `POST /gateway/v1/debug-windows`, `DELETE .../{id}`, `GET ...`, `GET .../{id}/requests` | tool `debug_window` | `restish azizam-app open-debug-window --engine <name> --minutes 15` |
| Run again | `POST /gateway/v1/requests/{id}/run-again` (with `dry_run`) | `requests` `run_again` | `restish azizam-app run-again <id> [--dry-run]` |
| Forget one request | `extensions["com.azizam.prompts"]`, `X-Azizam-Prompts` | the `run` tool accepts `forget: true` | any HTTP client |
| Provider and engine facts | provider and engine record routes (existing), new field | read through `requests` `ledger` | existing record commands |

The new maker routes are under `/gateway/v1/`, next to receipts
(`gateway/api.py:550,585`). They are part of the OpenAPI document that
Restish reads (`docs/ops/HEADLESS_ACCESS.md`), so a personal key works from
the CLI. Today's `/admin/api/settings/prompt-memory` and
`/me/api/prompt-memory` are replaced, not shimmed. Azizam is unreleased, and
these are Azizam's own routes, not caller contracts. The caller-facing name,
`com.azizam.prompts`, stays. Three MCP tools are added (`retention`,
`requests`, `debug_window`). This is a deliberate change to "no new tools
yet" (`HEADLESS_AND_RESOURCES.md` Release B item 5). Parity for a privacy
control is the demonstrated need. Each tool groups actions instead of having
one tool per endpoint.

## 11. Run again (owner task 9)

UI name: **Run again**. API: `run-again`. Not "replay": in this repo,
"replay" already means request-id idempotent replay of media jobs
(`docs/ops/DATA_RETENTION.md` "Replay window"; `media_jobs.REPLAY_WINDOW_S`).

**Viewing is offline.** Opening a record, the ledger or the editor makes no
call to an engine, fetches no media and runs no graph. Stored content renders
inertly ([research] R7).

**Run again is a new request.** It sends a new request through the front
door's normal path, as the person who clicks it: a new `request_id`, with
`replay_of: <source request_id>` on its receipt. It does not resend stored
bytes past any check:

- **Permissions.** The caller must be able to read the record (section 4),
  and must be allowed the target now, under today's access plan and model
  aliases. Credentials come from current custody. A record never holds any
  (section 3.5).
- **Incomplete records.** A record with omitted media, removed URL parts or
  an expired blob is incomplete. The editor names what is missing and asks
  for it. It never fetches a stored URL again ([research] R6).
- **Cost.** Before sending, the confirm step shows the cost estimate from
  the same estimator dispatch uses (`providers.estimate_request_cost`,
  `gateway/providers.py:862`). Spend caps are enforced by the normal
  reservation (`providers.reserve_provider_spend`, `:414`). An alias that
  now points to a paid model is shown as such. The "never fall back from
  free to paid" rule holds (`PRODUCT_STRATEGY.md` "Architecture decisions").
  Cost unknown under a cap is refused, as today.
- **Scheduler and fair sharing** (Identity item 3). Run again goes through
  the one admission gate as any request (`HEADLESS_AND_RESOURCES.md` Release
  A item 5). It runs at the caller's normal priority. It counts toward the
  caller's concurrency and outstanding-job limits
  (`media_jobs.create(..., outstanding_limits=)`). Engine waking and
  swapping happen in the normal dispatch path (`proxy.ensure_target`,
  `proxy.py:1598`, with the swap lock and drain), so Run again cannot jump
  the queue or unload another person's engine by a path of its own. There
  is no batch run: one record at a time, so history cannot become a bulk
  queue.
- **What the preview can honestly say.** Before confirming, `dry_run`
  shows only facts that exist today, labelled "not reserved":
  1. The admission outcome (allowed, delayed or refused, with its reasons)
     from `advise_resource_admission` (`gateway/resource_admission.py:158`),
     fed by the same inputs the route uses
     (`resource_admission_http.advise_route_admission`). That module "does
     not manage services, queues or workers" (`resource_admission.py:1`),
     so the preview does not claim it does.
  2. The engine's residency as last observed, with its time: "loaded" or
     "not loaded, so it will be started" (`gateway/engine_residency.py`;
     `observed_at` per `HEADLESS_AND_RESOURCES.md` principle 2).
  3. The cost estimate.

  The preview does not predict which other engine a swap would unload. No
  pure planner for that exists: the swap is decided inside `ensure_target`
  at dispatch. A preview of it is the "explain availability" read that
  `HEADLESS_AND_RESOURCES.md` lists under "Later, only on demonstrated
  need". Run again is a reason to build it later, not a reason to promise
  it now. The dispatch rechecks everything, so a state change between
  preview and send gives the real outcome, with its own reason.

- **Output.** Run again is a new request, so its own content follows the
  current policy (section 3.3), not the source record's. Its output is not
  promised to match the original. Engines and models change, and a seed
  does not guarantee the same output ([research] R7).

## 12. Deletion, expiry, late writes and migration

**Deletion and expiry** reuse the prompt-memory machinery, extended to two
more kinds (`PROMPT_MEMORY.md` "Retention and upgrade"):

- the maintenance loop (`proxy.py:20228,20262`);
- durable erasure intents and cutoffs (`admin_store.py:3512-3560`);
- `secure_delete` with a WAL truncate.

The changes:

- **Cutoffs gain a group.** A cutoff row becomes `(person_id, group)`.
  Existing rows become group `prompts`, which covers what they covered
  then: Library prompts, conversations, job hashes and spools. "Delete all"
  and the kill switch cover every group. A Debug window's close is its own
  cutoff, `(person_id, debug_window_id)`.
- **One asset's deletion is fenced too.** Deleting a Library item deletes
  its linked request-history records in the same transaction (section
  3.6). A request-history write for a media request runs in the same
  transaction as its Library prompt write. If the asset is already hidden
  for that person (`media_hidden_assets`), the write is refused. A late
  write therefore cannot bring back a record for an item the maker has
  deleted.
- **Turning a group off records an erasure intent for that group.** It is
  written in the same transaction as the choice, and the group's records are
  deleted, as memory-off does today. A failed intent write returns `503
  retry_required` and leaves the choice unchanged.
- **Shortening a retention shortens existing deadlines. Lengthening never
  extends them.** This is Azizam's own rule (`PROMPT_MEMORY.md:96`). It
  differs on purpose from LibreChat, which "does not rewrite existing
  deadlines" ([handoff] F6). A household cap change is applied by
  `tighten_retention` (`prompt_memory.py:408`), extended by kind.
- **Late writes.** New kinds are written once at the request's end, through
  the one writer that rechecks the setting and the cutoffs under the write
  lock (section 3.6). A request that started before a cutoff cannot write
  after it. A Debug window closed during a request makes that request's
  capture refused.
- **Expired is deleted.** An expired record is deleted by the loop, not
  hidden. Reads also check `kept_until`, so a record past its deadline is
  never shown, even if the loop is late.
- **Removing a member erases every kind.** Disabling a member keeps them
  until their deadlines, as today.

**Migration: no silent change.** Slice 1 is a pure move:

1. `operator_settings.prompt_memory` becomes `operator_settings.retention`.
   - `default_remember` becomes the group default `groups.prompts.default_keep`.
   - `retention_cap` becomes `groups.prompts.retention_cap`.
   - `never_keep` becomes `never_keep`.
   - The revision counter carries over.
2. Each member preference row becomes the row of group `prompts`, with the
   same `remember` and `retention`. One row still governs Library prompts
   and conversations, as today: `prompt_memory.decide` is called for
   Responses (`proxy.py:26725-26736`), and memory-off deletes saved
   conversations (`proxy.py:20114`). Turning it off later still deletes
   both, and an app's `store:true` still needs it on. The test in 16.1.2
   changes the switch after migration, not only once before it.
3. Group `request_history` rows are created at rollout for every existing
   member, with `keep: false`, whatever the household default is. So
   existing members see nothing new kept. If the owner chooses a keep default
   (decision 1), it applies to members created after rollout, and existing
   members get a one-time notice with the switch. Nobody already using
   Azizam starts having request bodies kept without being told.
4. No row in `asset_prompts` or `responses` changes. No `kept_until` moves.
   The proof is the migration test in section 16.1, run on a copy of the
   live `admin.db` and `media_jobs.db`. That is the same rehearsal rule D26
   used.

## 13. How it composes

### 13.1 Sessions and maker identity

The maker is exactly the person `authenticate_request` resolves
(`runtime_auth.RuntimeIdentity.person_id`, repo survey section 13). The
rules are those of prompt memory. Retention adds no new identity rule.

- **A signed-out session cannot widen.** A sign-out that commits before a
  widening write makes the write fail: the D41 pattern, with
  `session_guard.require_live` in the retention writer's transaction. The
  retention settings are not credentials, so D36 step-up is not required
  to change them. Opening a Debug window is not a credential action either.
  UNGROUNDED: whether a Debug window, which lasts at most an hour, should
  need a recent sign-in. Proposed: no, because it widens only to the
  opener's own content.
- **Session-family revocation** (D35, D35b) does not delete content. It ends
  the access path. Open Debug windows of a revoked family close.

### 13.2 Egress rules (D28, D31, D43-D45b)

- Content leaves only through the management egress (D31), as
  `MakerContent` (section 9). The projector builds that class only after
  the kind's scope check (section 4). Every other audience gets Forbidden.
- Parts hold no gateway-attached credential by construction (section 3.5).
  The noninterference property (D32 e) is tested on gateway-composed
  output (section 16.2). The engine's success product is excluded (D45b).
- No engine words reach a non-owner through the Debug window (D45, D44
  "Limits"). Request history keeps `accepted`, the caller's own words, and
  by default `received` too (D50). `received` is the trusted engine's success
  product (D45b), and a member who chose sent-only keeps only `accepted`.
  Error replies keep the gateway's composed error
  (`client_errors`), not the engine's text.
- Logs never carry content (D43/D44). Retention adds no log line with
  record text. Its log lines use fixed event ids and counts.

### 13.3 Receipts

Each receipt gets one structural, client-visible field, `retention`. It is
added to `CLIENT_VISIBLE_FIELDS` (`gateway/receipts.py:29`):

```json
"retention": [
  {"kind": "request_history", "decision": "kept", "reason": "kept",
   "kept_until_ms": 1761523200000, "parts": ["accepted"]},
  {"kind": "library_prompt", "decision": "not_kept", "reason": "request_forget"}
]
```

- `decision` is one of `kept`, `not_kept`, `failed`.
- `reason` comes from the closed set in section 3.3, plus `no_scope`,
  `no_content`, `storage_unavailable`, `erasure_cutoff`, `expired`,
  `write_failed` and `incomplete` for the existing kinds.

A receipt also gets `replay_of` (Run again) and `retention_facts`: the
revision hashes of the facts in force (section 6.1). All values are enums, ids,
counts and times. The receipt never holds content ([research] R1;
`gateway/receipts.py:3-4`).

The receipt store's guard checks key names only (`receipt_store.py:211`;
`redaction.py:163,190`). Slice 2 adds a value check for these fields: each
must be in its enum or be a bounded id.

**Slice 2 as built.** Existing `library_prompt` and `conversation` receipts
include `retention` as a list with at most one entry per kind. The entry has a
closed kind, decision and reason vocabulary. A kept entry also has an actual
`kept_until_ms` (or `null`), captured parts and `limited_by`. The writer sets
the final value after the content write. A refusal or failed write cannot claim
`kept`. The receipt store validates values as well as field names before it
persists them. The current Responses store has no row expiry: its kept
conversation entry therefore reports `kept_until_ms: null` and
`limited_by: "unbounded_store"`, even when the member chose a finite period.
This is the stored fact, not a promise that a later slice has already enforced
that period.

An image media-job submit receipt has no `retention` field: submission only
queues work. The worker's separate receipt reports the content write. Audio
and video job submissions currently create no route receipt. A stored receipt
with a retired retention value remains readable; its invalid entry is omitted
and the read logs one structural warning. Writes still refuse invalid values.
The maker sees the full retention entry. The receipt names its maker when it
is created: the person the request ran as, from the request's own sign-in
(section 13.1). Owning the App a request came through never makes a viewer
the maker. A request that ran as no person has no maker, and its entry shows
`kind` and `decision` to everyone who can open the receipt, the App's owner
included. In the owner's Home, receipt detail and Activity views, another
person's entry contains only `kind` and `decision`; `reason`, deadline, parts
and limit stay with the maker.

## 14. AGENTS.md and the extension rung (owner task 11)

`AGENTS.md:36-40` says: "Do **not** build new plugin machinery on
speculation; building a plugin system is itself the treadmill." The Identity
calls "a reviewed, permissioned extension package" the better rung
(`PRODUCT_STRATEGY.md:47-48`), and that machinery exists
(`docs/EXTENSION_ARCHITECTURE.md` "Implemented Installer Shape"). The two
are compatible: one forbids *new* machinery, the other names the existing
package system as the place for code that data cannot express. The proposed
wording makes that explicit. It replaces the last two sentences of the
"NO →" bullet:

> - NO → it's the bad kind. Cut it, or, if it is genuinely irreducible and
>   worth keeping, put it in a reviewed, permissioned extension package
>   (`docs/EXTENSION_ARCHITECTURE.md`). That package system is the one code
>   rung. For code that must stay in-tree, `register_builtin` in
>   `gateway/transforms.py` is the escape hatch, with a reviewed
>   justification. Do **not** build new plugin machinery: no new loader,
>   hook point or plugin kind until a present, concrete need shows that data
>   and the existing package system cannot express it. Building a plugin
>   system on speculation is itself the treadmill.

This design follows that wording. It needs no extension code: the
classification is generic (section 3.5), and every fact about an engine or
provider is data.

## 15. Rejected alternatives

| Alternative | Why rejected |
|---|---|
| Two stores, two contracts | Two defaults for the same words with no shared model ([handoff] F2, I1). |
| Per-field classifier for every API shape now ([research] R2) | Machinery ahead of need. Generic per-container rules cover every JSON and multipart shape, and other containers are not captured (section 3.5). |
| A per-request `mode: "keep"` | Lets a key holder widen against the maker's choice (section 3.4). |
| Owner-editable reader scope | Crosses "who may do what" ([handoff] I2). |
| Purging engine history from the gateway | Per-engine remediation in code; Identity "detects and advises" ([handoff] I6). |
| Relying on `turn_off_message_logging` | The installed 1.86.2 predates the `raw_request` fix ([research] GW-L12), and the switch does not stop process logs (measured). |
| Removing LiteLLM's database | LiteLLM virtual keys need it (`LITELLM_SUBSTRATE_DECISION.md`). The content tables are turned off instead. Revisit when the virtual-key bypass is retired. |
| A new database file for kept requests | It would split the Library cascade across two stores and add a crash boundary ([judge r1] finding 12). One table in `media_jobs.db` keeps one transaction. |
| A memory-only Debug window | Lost on restart, and it would be a second storage path with its own rules. The one store with a short expiry is simpler. |
| `mlock` for "never save" | Not possible for a Python process as a whole, and hibernation ignores it ([research] OS1). The copy is honest instead. |

## 16. Test plan

The oracles are deterministic tests against the real gateway app, its real
SQLite stores and the pinned LiteLLM, not mocks of them (handoff standard).
Each slice lists its own subset in section 17.

### 16.1 Deterministic oracles

1. **Decision equivalence (slice 1 gate).**
   - Enumerate (kill switch × forget × `store` true/false/absent × person
     present × member keep × member retention × household cap × route
     kind). Assert that `retention.decide` equals today's
     `prompt_memory.decide` and the Responses store rule
     (`proxy.py:26797-26804`) on every case.
   - The old functions are kept in the test as the reference until slice 10.
2. **Migration.**
   - On a fixture and on a copy of the live `admin.db` and `media_jobs.db`:
     every `kept_until` is unchanged.
   - Every member's effective decision for the existing kinds is unchanged.
   - **After** migration, turning the `prompts` switch off blocks both a new
     Library prompt and an app's `store:true`, and deletes saved
     conversations, exactly as before (the existing
     `tests/test_prompt_memory_responses.py` suite runs unchanged).
   - Running the migration twice is a no-op.
   - A partial failure rolls back.
3. **Data, not code.**
   - Deleting `registry/retention.yml` fails startup with a plain message.
   - A grep-based test finds no retention default literal in Python or the
     web source. This is the same ratchet style as the boundary guard.
   - Changing `groups.request_history.default_keep` in the file changes the
     decision for a new member, with no code change.
4. **Reader floor.**
   - A cross-principal matrix of the owner, an administrator, another
     member, the maker's personal key and MCP grant (each with and without
     the privacy permission), a service App key, an automation key, a
     trusted address and a signed URL.
   - Each is checked against every content route and MCP action: list,
     get, search, ledger, export, Run again, Debug window read.
   - Only the maker's session, and the maker's delegated credentials that
     carry the permission, succeed for request history and Debug
     captures. Library prompts keep today's key delegation.
     `readers: maker_signed_in` removes every delegated credential.
   - Ownership is applied before pagination (`HEADLESS_AND_RESOURCES.md`
     Release A item 4).
5. **Widening is closed.** Every `widening` value other than `none` is
   refused by the validator, through REST, MCP and the data file.
6. **Per-request control.**
   - `forget` (body, form field, header) produces no row in any store, on
     every data-plane route.
   - An invalid value returns 400.
   - The extension and the header never reach a fake engine. The existing
     fake-upstream harness asserts the received body and headers.
7. **Late writes and erasure.**
   - A request in flight while the member turns history off, closes a
     Debug window or deletes all, or while the owner enables the kill
     switch: its write is refused.
   - Restart during erasure resumes the intent.
   - Re-enabling does not bring back pre-cutoff rows.
   - Expiry shortens and never lengthens.
   - Deleting a Library item deletes linked records.
8. **Surfaces.**
   - The support-matrix inventory test: every route, MCP action and OpenAPI
     operation is in the matrix of section 10, and every matrix row is
     reachable.
   - The same semantic cases run over REST, MCP and the OpenAPI client.
   - Every retention, kept-request and Debug-window operation through a
     personal key or MCP grant without the privacy permission returns 403
     `privacy_permission_required`. With the permission it succeeds.
   - Existing grants and keys have exactly today's reach after the
     migration.
9. **Receipts.**
   - `retention` is set only after the write commits.
   - A forced writer failure gives `failed`, never `kept`.
   - The value guard refuses free text in the new fields.
10. **Boundary guard.** `tests/test_engine_knowledge_boundary.py` passes,
    and the ratchet baseline does not rise.
11. **Every control does something.** A table test lists every control
    the UI, REST, MCP and the data file expose: each group's `keep`,
    `retention`, `parts` and `readers`; each household value; and each
    window's `parts` and `retention`. For each control, the test flips it
    and asserts a changed decision, capture or authorization. A control
    with no effect fails ("no control that does nothing").
12. **Debug activation.**
    - An open window captures the opener's request to its engine with the
      window's parts. Without a window, nothing is captured.
    - Another person's request, or a request to another engine, is not
      captured.
    - The kill switch, `forget` and `allowed: false` each win over an open
      window.
    - Closing early shortens deadlines to `closed_at + retention`.
    - A request in flight at close is refused at write.
13. **Containers and names.**
    - A non-JSON native-lane body is recorded as `unsupported_container`,
      and the request still succeeds.
    - Fields named `api_key`, `clientSecret` and `x-api-key` at depth 3 are
      removed. `max_tokens` and `top_k` are kept.
14. **Fact revisions.** After a fact is edited, removed, or its catalog is
    upgraded, an old request's ledger renders the revision it was sent
    under. When the receipt is pruned while its kept record survives, the
    record's ledger still renders, and pruning keeps the revision. With
    request history off and the receipt pruned, a Library prompt's ledger
    shows today's facts with the "no longer kept" label.

    Slice 6 freezes facts before dispatch and persists them through the
    receipt lifecycle, including translated Responses, chat, speech,
    transcription, audio and video workers. Fact hashes stay in the admin
    and internal receipt audiences. Ledger reads reuse the receipt's maker
    mask: other administrators see the retention decision, but not its
    reason or deadline. REST requires an admin management credential; MCP
    requires an owner/admin OAuth connection. Personal App keys cannot read
    either ledger surface.

    Expiry commits receipt deletion and its coverage floor first. It then
    releases fact references and destination metadata in batches of at most
    500 sources, outside the receipt write lock. Fact-store corruption or
    lock contention never restores expired receipts. Maintenance sweeps
    orphan receipt sources even when it deletes no new receipts; revisions
    shared with kept records remain. A new unattached snapshot has a short
    300-second grace period so a concurrent receipt commit can finish.
    A writer paused between those commits longer than that can lose optional
    historical evidence; receipt expiry still proceeds. The hourly task
    starts before initial cleanup, and catches cleanup failures on every run.
    Settings return 202 with `cleanup_pending` and the deletion count when
    references need a later sweep. Cleanup receives the fact-store path
    explicitly from the same gateway configuration as the receipt path.

    The gateway injects the configured admin-store loader into lifecycle
    capture. Validated facts and serialized revision hashes are memoised per
    destination and registry/override content generation, with a date key for
    stale-evidence labels. Request persistence uses a zero SQLite busy timeout:
    a busy fact store leaves inference working and labels the ledger "Today's
    facts". Capture and persistence failures log the request ID and a counter.
    Each snapshot writes all destinations in one transaction. Invalid legacy
    facts hide only their own destination's facts. Deleting a service removes
    its owner fact overrides in the same registry transaction. Missing
    historical revisions are labelled "no longer kept". Explicitly empty facts
    and removed destinations keep their captured meaning.

    Seed evidence follows the exact quotes in the research corpus at commit
    `911fa8b`. History-size and clear-history claims cite their separate code
    locations; storage-tier and expiry claims cite each applicable source.
    A reach claim derived from an authentication requirement is marked inferred.
15. **Conversation scope and readers.** The existing Responses scope tests
    pass unchanged. A conversation row with a null person is never readable
    through a person check. A member's `readers: maker_signed_in` in the
    `prompts` group blocks a personal key from reading Library prompts and
    leaves an app's `previous_response_id` working. The bundled
    `registry/retention.yml` passes the validator, and each illegal
    `readers` value fails.

### 16.2 Canary tests across every sink

These follow the D32 canary method. Plant distinct markers through the real
write APIs, then search every sink. Positive controls prove each search can
find a marker.

- **Content canaries.** Markers go in:
  - nested message text;
  - tool arguments and results;
  - a multipart filename and a part over 1 MiB;
  - a URL query in a body;
  - a streamed reply chunk;
  - a malformed body;
  - a cancelled request.
- **Credential canaries.** The caller key, a stored provider key, a stored
  header and URL credentials (D32 a).
- **Runs and allowed places.** Each run asserts where content markers may
  be, by phase and policy. Anything outside its cell fails.

  | Phase | Under forget | Kept |
  |---|---|---|
  | During the request (sampled at a barrier the fake engine holds) | process memory; the gateway's private temp directory (5.1 rows 4-5); the echoing engine's output file (row 7) | the same, plus the execution spool file of an async job (row 3) |
  | After the request ends | the echoing engine's output file only; the private temp directory is empty; no spool file | the kind's table (`kept_requests`, `asset_prompts` or `responses`, WAL included) and the echoing engine's output file only; no spool file |

- **Credential markers** must not appear in any output the gateway
  controls, in any phase:
  - its databases and receipts;
  - its logs and its private temp directory;
  - the `accepted` and `sent` parts and record metadata;
  - management, MCP and CLI outputs;
  - LiteLLM's paths and stdout.

  The fake engines echo content but never echo a credential on success.
  A separate case labelled D45b covers an engine that echoes its own
  credential in a success body. That case asserts only that the gateway
  composed nothing around it.
- **Sinks searched.** Raw bytes, with base64, URL-encoded and JSON-escaped
  forms (`log_scrub.forms`):
  - every file under the test's data, cache and private temp directories;
  - the SQLite files including WAL;
  - the captured gateway stdout and stderr;
  - the receipt rows;
  - the management and MCP responses of a non-maker;
  - LiteLLM's writable paths and captured stdout;
  - the engine output files of a fake engine that echoes its input to
    stdout.
- **The engine output file.** The echoing fake engine's output file holds
  the marker. That positive control is the reason row 7 of section 5.1 is
  disclosed, not claimed clean. The assertion there is that the "never
  save" text for that engine includes the engine-output line. A second
  fake engine that prints nothing leaves no marker.
- **LiteLLM.** The real pinned LiteLLM runs in-process: its proxy app under
  a test client, with the generated config, the allowlisted environment, and
  a private working directory and `TMPDIR`. It needs no ports. A stub
  upstream on an ephemeral loopback port answers 200, or answers 400 and
  echoes the request. The LiteLLM survey built and ran this harness; it is a
  seed for slice 3.
  - The test captures stdout and stderr and every file in those
    directories, and searches them for the canary.
  - It pins the measured results: with `LITELLM_LOG` unset, the echo path
    leaks; with `CRITICAL` and the profile, nothing leaks.
  - With a test database, it also asserts that no spend row and no error
    row is written.
  - Mutation tests prove the check works: `success_callback: ["log_file"]`,
    `cache: true`, `LITELLM_LOG=DEBUG` or `disable_error_logs: false` in the
    fixture must each fail it.
- **Noninterference** (D32 e), scoped to what the gateway composes. Two
  configs that differ only in secret bytes give identical gateway-composed
  output: record metadata, omissions, the `accepted` and `sent` parts,
  ledgers, receipts, and the Debug view's headers and error parts. A
  `received` success body is the trusted engine's product (D45b) and is
  outside this property, because an engine may echo a credential it was
  given.

### 16.3 Live end-to-end checks on this machine

These run against a scratch gateway instance on its own port and data
directory (`scripts/scratch_owner.py`; the fresh-instance harness), never the
live 5000 or 15000 services.

1. **Settings.** A member turns request history on in the browser, sends a
   chat request from a CLI with their personal key, and sees it in history.
   They read the ledger, then turn history off. The record is gone from the
   UI, the REST API and the database file.
2. **Owner and members.** The owner opens a Debug window from the engine
   check of a scratch engine. They send a request from Try, see all three
   parts, see a second member's request not captured, close the window and
   see the records expire.
3. **Run again.** Run again on a kept request to an engine that is asleep.
   The dry run shows the admission outcome and "not loaded, so it will be
   started". Confirm. The new receipt has `replay_of`.
   With a paid alias, a capped plan refuses with the plain reason.
4. **Library delete.** Delete a Library item and confirm that its linked
   request-history record is gone.
5. **Never-save disclosure.** It names ComfyUI history and port reach for a
   node-graph engine, and the provider fact for a remote provider.
6. **Swap and core dumps.** `systemctl --user show` of a scratch unit
   reports `LimitCORE=0`. The swap and hibernation lines appear in the
   disclosure. Their behaviour is a host property and is not tested
   ([research] OS2: "application tests" do not "prove OS erasure").

## 17. Build plan

**Rules for every slice.**

- Each slice ships on its own, passes the gate, and gets an independent
  model review before it merges (handoff standard).
- A control ships with every surface that supports it (REST, MCP and
  CLI). So no slice leaves a surface gap behind.
- A slice's acceptance uses only features shipped by then. The tests of
  section 16 named under a slice run in the part that applies to what
  exists. Slice 10 runs the whole matrix cumulatively.

| # | Slice | Changes behaviour? | Acceptance |
|---|---|---|---|
| 1 | **Contract and data, no behaviour change.** `registry/retention.yml` and its schema, with groups and kinds; `gateway/retention.py` with `decide`, `write`, the validator and the conversation scope rule moved in unchanged; `prompt_memory.decide` and the Responses rule call it; the settings key migration (group `prompts`); remove the three duplicated default copies (Python and web read the data through the settings API). | No | 16.1.1; 16.1.2; 16.1.3, except the new-group case; 16.1.10; 16.1.15; the existing prompt-memory and Responses suites unchanged; live: existing prompt-memory flows unchanged |
| 2 | **Receipts `retention` field** for the existing kinds, with the value guard. | Adds a field | 16.1.9; the client receipt shape snapshot updated deliberately |
| 3 | **LiteLLM keeps no content.** The pinned launcher also suppresses unused tool discovery. See the 5.2 profile: the managed LiteLLM, the shipped Compose service and the `unmanaged` disclosure. | LiteLLM config and environment; LiteLLM errors leave the journal; chat is refused while the precondition fails | 5.2 proofs 1-5; the 16.2 LiteLLM canary and mutation tests; live checks on a scratch instance (below) |
| 4 | **Temporary files.** A gateway-private `TMPDIR` with a lifetime lock; relative STT and video scratch inside it, cancellation-safe conversion workers and deterministic multipart cleanup. Retained-media thumbnails stage beside the retained asset for atomic replacement. | Moves request scratch; operator removes old `data/stt-spool/` uploads by hand with the old gateway stopped, once at deploy | the 16.2 multipart, STT, video and conversion canaries; retained traceback on disconnect/cancellation; cross-process lock and exec checks; directory-swap and path-escape regressions; the STT suite unchanged |
| 5 | **Request history, end to end.** The group, the `kept_requests` table, capture of `accepted` and `received` with the full secret floor (3.5 rules 1-8), the per-request control on every data-plane route, the scope check and the `MakerContent` projection, the privacy permission on keys and MCP grants, and the member and household switches in the existing settings UI as guided-form rows. Surfaces: the maker routes under `/gateway/v1/`, and the MCP `requests` and `retention` tools for history and settings. Deletion, expiry and fences, including the Library cascade. The default comes from data (the owner's decision 1). | New group; off unless data says otherwise | 16.1.3 new-group case; 16.1.4 (history routes); 16.1.5; 16.1.6; 16.1.7; 16.1.8 (history and settings rows); 16.1.11 (history and settings controls); 16.1.13; 16.2 content and credential canaries; live checks 1 and 4 |
| 6 | **Facts and ledger — implemented and corrected after review.** Dated schema and data seeds; cached catalogs; pre-dispatch snapshots for all receipt paths; atomic revision snapshots and independent receipt expiry; admin REST and OAuth MCP ledger; maker-only reason/deadline; assembled paragraph disclosure and human destination names. Fact edit audit/CAS and the UI editor remain for a later slice. | Adds views; no inference failure when facts are unavailable | 16.1.14; real gateway audience/App-key regressions; real local/paid router and audio/video worker snapshots; receipt expiry with corrupt fact stores and batched orphan recovery; adapter traces including chat; schema/date validation; removed/empty facts; no-network reads; retention-ledger Vitest and desktop/mobile Playwright specs. Live check 5 remains for a scratch deployment. |
| 7 | **Debug window.** The windows table; decision step 4; the `sent` part at the internal hop and the egress builder; error-part withholding by role; the engine-page button; the `debug_window` MCP tool and the CLI operations. | New kind | 16.1.4 (Debug reads); 16.1.12; 16.1.11 (window controls); 16.2 with a window open; the administrator on an owner-stored-key withholding case; live check 2 |
| 8 | **Presets and full data editing.** The preset picker with Custom, and the YAML/JSON editor with the validator's refusals. | New UI views | each preset round-trips to its values; an edited value shows Custom; the UX review of the three layers per the design-review gate |
| 9 | **Run again.** The dry-run preview (admission outcome, residency, cost), re-authorization, the incomplete-record editor, `replay_of`, and the REST, MCP and CLI action. | New action | live check 3; access-plan and cap refusals through REST and MCP; a state change between preview and dispatch gives the real outcome |
| 10 | **Cumulative gate.** The full section 16 matrix over all kinds and surfaces. Remove the old `prompt_memory.decide` reference kept for 16.1.1. | No | all of section 16 green |

**Slice 1 as built.** Slice 1 changes no decision. These points are where
the build chose a form that the text above leaves open:

- The slice 1 validator accepts only the reader, parts and group values that
  its existing routes enforce. It refuses `maker_signed_in`, a changed parts
  set and a second or renamed group with a reason naming slice 5. A narrower
  reader value cannot silently leave key-based Library downloads available.
- A stored member period or owner cap keeps its exact meaning while its ID
  exists in `retention_choices`, even if it leaves the group's offered
  `choices`. The settings views mark it "(no longer offered)"; it cannot be
  newly selected; a stored `never` stays no-expiry. If its ID leaves
  `retention_choices`, the shortest finite offered choice applies. One
  normalization (`retention.effective_period`) feeds the settings view,
  request decision, writer, maintenance and startup repair. A file that
  offers only `never` is valid; it fails only when a stored ID was deleted
  and no finite offered choice can replace it, and then the gateway stops at
  startup and names the ID. The account note tells a removed ID (it names the
  fallback) from an ID that still exists but is not offered (it says it still
  applies, or that the gateway limit now applies). On restart, every finite
  effective period shortens saved prompt deadlines where needed, including
  people with saved prompts but no preference row, changed defaults and
  choice durations; earlier deadlines never lengthen. If startup repair
  fails, the gateway logs the failure, the owner's prompt status reports
  `deadline_repair_pending`, and each recurring maintenance pass reruns the
  repair until it succeeds.
  A transient database lock defers the stored-ID check to that repair; it does
  not by itself prove that an ID was deleted.
  The bundled file is pinned for the process lifetime. Startup attempts this
  repair before serving requests under the new contract; a failed attempt is
  visible to the owner and retried by maintenance. Slice 1 refuses a bundled
  `household.never_keep: true`; the owner's setting can erase existing prompts.
- Schema 14 keeps unknown legacy setting fields under `legacy_unclassified`
  in storage. The owner and member settings API projections omit them, in line
  with D34; later settings edits preserve them.

- The household policy is operator setting `retention`. Admin schema 14 moves
  `prompt_memory` to it (`gateway/retention_migration.py`) and an older gateway
  refuses the database, so a rollback cannot read the kill switch as unset. The
  stored shape is `{"never_keep", "groups": {"prompts": {"default_keep",
  "retention_cap"}}}`. The owner screen and `/admin/api/settings/prompt-memory`
  keep their wire names (`default_remember`, `never_keep`, `retention_cap`):
  they are the `prompts` group's view of the setting. `put_operator_setting`
  accepts that view under the key `prompt_memory`.
- The member rows stay in table `prompt_memory_preferences`. In slice 1 the rows
  of that table are the rows of group `prompts`; slice 5 adds the group to the
  table's key when the second group arrives. Cutoff rows get their group in the
  same slice.
- `registry/retention.yml` holds only the kinds that exist. The validator
  refuses a kind that core cannot capture, so `request_history` and
  `debug_capture` join the file in the slice that adds their capture points.
  The file also holds the household cap default (`default_cap`) and the
  kill-switch default (`household.never_keep`), which were code constants.
- Both prompt-memory settings responses gain one key, `contract`: the choices
  (with their lengths, in listing order) and every default of the group. The web
  reads them from there and keeps no copy. Nothing else in either response
  changes.
- `retention.write` takes the kind, the request's time and a `commit` function.
  It runs `commit` under the same lock that `retention_guard` held, for Library
  prompts (`prompt_memory.put`) and for the two Responses writes.

**Slice 4 as built.** Request scratch uses the private directory. Thumbnail
staging is an exception: its source is already retained media, and staging next
to that asset keeps `os.replace` atomic on the same filesystem. Operator-chosen
absolute STT spool paths are also outside the private-root guarantee.

- The directory is `AZIZAM_PRIVATE_TMPDIR`, else `private-tmp` beside the admin
  database (`data/private-tmp` on a normal install). `gateway/private_tmp.py`
  opens it with `O_DIRECTORY|O_NOFOLLOW`, checks ownership and mode through the
  descriptor, refuses tmpfs/ramfs and checks that every ancestor is owned by the
  service user or root and is not group/world writable unless sticky. The sweep
  uses directory-relative operations, so swapping the pathname for a symlink
  cannot delete files outside it. A pathname identity check refuses the swap.
  Checking the full ancestry also prevents another user from replacing a trusted
  parent through a writable grandparent after activation.
  A sweep failure stops startup.
- Before sweeping, startup takes an exclusive `flock` on `.owner.lock` inside
  the directory. `start.sh` and Compose use `python3 -m gateway.private_tmp exec`
  to pass this descriptor through exec; the serving process holds it for its
  whole life. `proxy.py`'s direct launcher also takes the lock in `activate`.
  A second prepare or gateway fails before deleting any scratch. The lock file
  stays in place; the kernel releases ownership when the process exits. The
  exec helper sets `TMPDIR`, `TMP` and `TEMP` before importing the gateway, and
  `activate` sets Python's `tempfile.tempdir` without a second sweep. The app
  lifespan does not change an embedding process's temporary-directory settings.
- Starlette spills an upload part over 1 MiB to an anonymous file in
  `tempfile`'s directory. `gateway/request_forms.py` owns the multipart parser
  before parsing starts and closes its created file handles on every failure,
  including disconnect and cancellation, even while a traceback retains the
  parser. Successful forms close on the request's exit stack. Both video form
  readers use the same helper and also close in their existing `finally` blocks.
  A test refuses new direct multipart `request.form()` calls.
- Video probe workspaces live under `<private>/video_inputs`. Video probing,
  speech conversion, peak normalization and voice sample processing all use one
  cancellation-safe worker helper. Cancellation waits for the thread's cleanup
  before it propagates, including repeated cancellation and worker failure.
- A relative STT `spool_dir` is a name inside the private directory (default
  `stt`; `data/stt-spool` lands at `<private>/data/stt-spool`). Relative paths
  that resolve outside the root are refused. Absolute paths remain the operator's
  choice, outside the startup sweep; the unused `spool_is_private` property is
  removed. Chunking behaviour is unchanged. **One-time deploy step:** stop the
  old gateway and remove its leftover `data/stt-spool/` uploads by hand before
  starting this version. Azizam is unreleased; there is no migration shim.
- The cells of 16.2 for temporary files do not depend on the retention
  decision: a temporary file is never kept, so the "after" cell is the same
  under forget and under kept. `tests/test_retention_temp_canaries.py` checks it
  for a multipart part and for STT audio through success, failure, a cancelled
  request and an upload cut off mid-body. It scans the private directory, the
  process's default temporary directory, the old STT spool and the open and
  deleted files the process still holds.
- The shipped unit has no `PrivateTmp=yes`. A user unit needs unprivileged user
  namespaces for it. Where the host restricts them (Ubuntu with
  `kernel.apparmor_restrict_unprivileged_userns=1`) systemd accepts the line,
  `/tmp` stays shared (checked on systemd 259) and `sudo` stops working in the
  unit, so the line would be a control that does nothing. The private `TMPDIR`
  is the protection. Row 5 claims the private directory, not a private `/tmp`.

**Live checks for slice 3** run on a scratch instance with a scratch
LiteLLM database:

- chat works;
- a virtual key's budget still meters;
- no spend row and no error row is written;
- cancellation still correlates;
- a seeded `store_model_in_db` row makes chat refuse with
  `litellm_content_unverified`;
- a virtual key attached to a team with `metadata.logging` makes chat
  refuse, and a canary sent before the fix reaches no callback;
- killing LiteLLM so the watcher restarts it makes the next request wait
  for a new check.

Slice 3 deploys only after the live read-only count of section 19.

**Later, only on demonstrated need:** field-level selectors on protocol
descriptions; a blob store for request inputs ([research] R6); saved
templates ([research] R5 option 3); the widening slice the owner chooses
(section 18).

**Slice 5a as built.** Server side only. The UI, the privacy permission, the MCP tools and the Library cascade are
slice 5b. These are the readings the build took where the text leaves a form open, or where D50-D52 change the text.

- **Default and upgrade (D50; section 12, item 3).** Request history is a group on by default for a new member
  (`groups.request_history.default_keep: true`, in the data). An existing member gets a row with keep off at the
  schema 17 upgrade, as section 12 requires, so nobody already using Azizam starts keeping bodies. The notice that
  section 12 asks for is UI work.
- **Keys by group (sections 3.2, 12).** `prompt_memory_preferences` and the two erasure tables gain their group in the
  key, and the rows that existed become `prompts`. The prompts code paths default to that group, so they behave as
  before. The slice 1 golden matrix still differs only in its `bogus` period cells.
- **Capture (sections 3.3, 3.6).** A pure ASGI middleware records each data-plane request once, at its end. It
  decides then, because the handler sets the caller's identity during authentication. The write goes through
  `retention.write`, which re-reads the kill switch, the member's choice and the cutoffs under the lock. The receipt's
  `retention` entry is set after the write. A request that never authenticates writes nothing.
- **Forget (section 3.4).** Forget in a JSON body (whatever its Content-Type), in a form field (multipart or
  form-urlencoded), or in `X-Azizam-Prompts` keeps nothing.
  The header is removed before the route runs. A JSON body of known size up to the record limit is read first, so an
  invalid control gets the existing 400 (`invalid_prompt_mode`) before any route runs. A larger or chunked body is not
  refused early; it is still never kept. This is a limit on section 3.4's "refused before dispatch".
- **Unread bodies.** For an authenticated request, the rest of a body the route did not read is drained, for up to 30
  seconds. A body that never completes is not kept (reason `incomplete`).
- **Size (sections 3.5, 3.6).** A JSON body or reply over `max_record_bytes` is omitted as `record_size`, not
  truncated, so a kept record is never partial. Section 3.5 says "up to `max_record_bytes`" for replies; this build
  omits instead.
- **`store: false` (section 3.3, step 2).** This ends the conversation only. Request history keeps by its own switch,
  because section 3.3 lists `store: false` as a forget for `conversation` alone. The Responses test that asserted no
  prompt bytes anywhere now asserts that the bytes sit in the one `kept_requests` row and nowhere else.
- **Readers (section 4; D51, D52).** Content access decides. A personal key reads the rows its own App created,
  without the permission; an MCP grant reads the rows its own connection created; everything else needs the privacy
  permission, which no key or grant carries yet. **Deleting** needs the permission, because section 10 lists deletes
  among the controls. A delegated credential therefore gets `403 privacy_permission_required`. D52 says reads are
  free, and section 10 says controls need the permission; this build reads delete as a control.
- **Member choice (not in the 5a list).** `GET` and `PUT /me/api/retention` let a member turn history off. They are
  session only and hidden from the schema, like the other session routes. Without them a default-on group could not be
  switched off.
- **Fences and expiry (section 12).** Delete all, and turning history off, write a cutoff and an intent in one
  transaction, delete the rows, and clear the intent. Maintenance settles an intent that did not finish, deletes
  expired rows, and covers the household kill switch for this group. A shorter period shortens existing deadlines;
  a longer one never extends them.
- **Not built in 5a.** The Library cascade, and the same transaction for media requests (sections 3.1, 3.6, 12); the
  privacy permission; the MCP tools; the settings UI; the household route for this group; `maker_signed_in`; debug
  captures. `policy_version` records the bundled file's format version, not the household revision.

**Slice 5a review fixes, as built.** The review's probes are `tests/test_review_retention_s5a_probes.py`. Each finding
that they pin now passes with its mark removed. The tests the review did not pin are in
`tests/test_request_history_s5a_review.py`.

- **Secret floor (rules 4, 8 and 9).** One name tokenizer, `request_history.segments`, splits on `-`, `_`, space, `.`,
  `[`, `]` and camel case. A word matches as written, and also without a trailing digit run or one trailing `s`, so
  `secrets`, `password1`, `apiKeys` and `access_tokens` are credential names too, and a credential name removes its
  whole value, however deep. So `headers[Authorization]`, `provider[api_key]` and `auth[password]` are removed. A URL is
  any `scheme://`, in any letter case (`postgres://`, `wss://`, `HTTPS://`), as a whole value or inside a longer string.
  Each one is cleaned by the URL rule of round 7 (R7-1, below). A tool call's
  `arguments` string is parsed and its JSON is cleaned like any JSON. Text that is not JSON is cleaned as text. Two
  other name checks exist and were left alone: `redaction.is_forbidden_key` is an exact-key set for receipts and media
  jobs, and `legacy_credential_rules` tokenizes command-line flags. Neither splits request-history names.
- **Controls (section 3.4).** A multipart `extensions` field is read by `extensions.multipart_extensions`, the routes'
  own parser. The bracket field then overrides it, as in the workflow route. An invalid or unreadable value is a forget,
  and so is a control field sent as a file.
- **Header forget (section 3.4).** `X-Azizam-Prompts: forget` is carried on the request's slot. `retention.decide`
  takes it as `request_forget`. Saved conversations, Library prompts and the job spool all honour it.
- **Unreadable control (review item 5; round 2, R2-1).** A JSON or multipart body that the gateway did not read in full,
  because it was over 1 MiB, was cut short, or did not parse, leaves no row. Its receipt says `not_kept` for
  `incomplete`. Every other body is read for its control the way its route reads it. A route parses a JSON body whatever
  its Content-Type says, and a route that reads a form reads a form-urlencoded body's fields too. So a `text/plain`, a
  form-urlencoded or a Content-Type-less body that carries a JSON or form forget keeps nothing. A body in another
  container that does not parse, and is within 1 MiB, keeps its `unsupported_container` record, as section 3.5 rule 7 and
  `test_without_the_header_a_non_json_body…` require. A body over 1 MiB in such a container leaves no row, since its
  control cannot be read in full. This is our reading of "unparsed body".
- **Parts at write time (round 2, R2-6).** The parts a record keeps are the member's choice read under the household
  lock when the record is written, not the choice made when the request started. A reply the member has stopped keeping
  during the request is not kept, and its omissions are not recorded. The receipt lists the parts that were kept. A
  member whose history is off at write time keeps nothing.
- **Disconnects (section 3.6).** `http.disconnect` is not a complete body. A body cut short before the route ran is
  replayed with `more_body` still set, so the route sees the disconnect. The drain stops at a disconnect.
- **Cost (sections 3.3, 3.6, 12).** The decision is made as soon as the caller is known. A member whose history is off,
  a forget, a request with no person, and the kill switch all skip body parsing, reply buffering, the write lock and
  any write except the receipt entry. A reply is buffered only when it may be kept. One writer thread
  (`request_history_capture.WRITER`) does every write. At most 32 captures hold a body for a write at once. A request
  takes one of those slots only when its decision says keep, and gives it back when its write is done (round 2, R2-4).
  A request that finds no free slot is not captured, and its receipt says `storage_unavailable`. The history writer takes
  the household lock (admin.db) first and opens its short media-jobs transaction inside it, as the Library and Responses
  writers do, so the two databases are waited on in one order (round 2, R2-5). A commit that fails after the media row is
  written reports `write_failed`. The row may then remain, as a Library row can after the same failure.
  - A body forget in an OFF member's request is reported `member_disabled`, because that body is not read. A header
    forget is reported `request_forget`, as before.
  - The Library and Responses writers still take the household lock around their own commit, as on main. Moving them
    is a follow-up.
- **List (sections 4, 10).** The list selects metadata columns only. Two columns are new, `parts_kept` and
  `byte_size`, in `kept_requests` in `media_jobs.db`. A database made before them gains them on connect, and their
  values are derived from the stored parts. A third, `job_id`, names the media job the request created, so that
  person's page finds the words of a job (JOB_TRUTH.md). Pages are keyset pages (created_at, record id), cut in SQL in batches of 100.
  The viewer's own rows are cut from each batch. A malformed cursor is `400 invalid_cursor`. A well-formed cursor
  always pages, including one whose row was deleted. Before this, that cursor was a 400.
- **Byte cap (section 12).** `kinds.request_history.max_bytes_per_person` is 268435456 (256 MiB), in
  `registry/retention.yml`. Each maintenance pass removes a person's oldest records until their stored sizes fit (FIFO).
  Maintenance runs on a timer, so a person can exceed the cap by what is written between passes. A receipt keeps the
  deadline it recorded, so a record can leave before that deadline.
- **Browser session (section 10).** `/gateway/v1/requests` accepts the person's browser session with no Authorization
  header. The key layer skips such a call, and the router reads the session as the viewer. Reads are the person's own
  rows only. Writes (delete one, delete all) need `X-Azizam-User-Action: 1` and the CSRF token, as `PUT
  /me/api/retention` does. A delegated credential's delete is still `403 privacy_permission_required`.
- **Busy store (section 12).** A read or write that the store's lock refuses returns `503 retry_required`, with
  `Retry-After: 1`. Delete all writes its fence first, so a busy fence erases nothing. A row delete that fails after
  the fence returns `202` with `pending: true`. The rows are already hidden, and maintenance deletes them. A turn-off
  whose row delete fails keeps its erasure intent and still succeeds. Maintenance settles that intent. When the rows are
  deleted and only the intent cannot be cleared, delete all returns the real count with `pending: false`, and
  maintenance clears the intent (round 2 nit).
- **Design-owner rulings (review item 13; no change).** A second key of the same App reads that App's rows, as D52's
  "its own App" says. The `connection_id` rule applies to MCP grants only. `store:false` ends the conversation only,
  and history follows the person's switch (section 3.3). The native passthrough lane is not captured in 5a.
  Conflict: section 4 says a delegated credential reads request history only with the privacy permission. D52, of
  2026-10-20, says it reads its own App's rows without one. The build follows D52.
- **Rollback (review item 11).** Schema 17 is not rollback-safe. Take a backup of `admin.db` and `media_jobs.db` before
  deploy.
- **Round 4 fixes, as built (R4-1 to R4-4).** The probes are in `tests/test_request_history_s5a_r4_fixes.py`.
  - **User info and query values (R4-1, superseded by R6-1 and R7-1).** A URL in text runs to the next whitespace, so a quote or sub-delim in its
    user info does not end it. The user info of a URL ends at its last `@`: everything from the scheme to that `@` is
    removed. So a `/`, `?` or `#` in a password is not read as the start of the path. A URL whose path or query holds an
    `@` loses its host too, because a parser cannot tell that case from a password. A closing quote or `>` after a URL
    is not part of it.
  - **Depth and unreadable JSON (R4-2).** JSON nested past `JSON_DEPTH_LIMIT` (64) is omitted. A tool call's
    `arguments` string is replaced by `{"omitted": "json_depth"}`. A body nested that deep is replaced whole. An
    `arguments` string that starts with `{` or `[` but does not parse is replaced by `{"omitted": "unreadable_json"}`.
    A body that the JSON parser cannot read at all still leaves no row, as before. A credential name is NFKC-normalised
    before it is checked.
  - **Cancelled requests (R4-3).** The write is shielded, so cancelling the request does not cancel a queued write. The
    write gives the capture's slot back when it is done. A request cancelled before its decision is recorded as
    `incomplete`.
  - **Body forgets (R4-4).** The body's control is read as soon as the body is complete. A forget, or a control that
    cannot be read in full, gives the slot back at once and stops buffering the reply. The receipt still says why
    nothing was kept.
  - **JSON in any string (R5-1).** A string that starts with `{` or `[` after whitespace, and parses as JSON, is cleaned by the `arguments` path (`_redact_string`) and stored compact, so tool `arguments` are compact too. One that does not parse is cleaned as text, except tool `arguments`, which is still omitted as `unreadable_json`. Past the depth limit it is omitted as `json_depth`.
  - **Format characters in names (R5-2).** `is_credential_name` drops Unicode format characters (category Cf: a zero-width space, a joiner, a word joiner, a byte order mark, a soft hyphen) before the NFKC match, so `pass`, a zero-width space and `word` match. Names without them match as before.
- **Round 6 fixes, as built (R6-1 to R6-4).** The probes are in `tests/test_request_history_s5a_r6_fixes.py`. One round-4 test changed: `test_r4_1_c` now expects `[url removed]` for each of the five URLs it lists, because the round-4 rule they pinned is replaced.
  - **Where the authority ends (R6-1).** The authority ends at the first `/`, `?` or `#`. Only an `@` inside it starts user info, and only one may be there. A query or fragment value that holds an `@` is cleaned by its own rule and never becomes the host: `https://h.test/#token=prefix@SECRET` keeps `https://h.test/`, and `https://h.test/?token=prefix@SECRET` keeps `https://h.test/?token=[removed]`. A URL that cannot be split that way is replaced whole by `[url removed]`, and no suffix of it is kept. That covers an authority with a second `@`; a character outside the RFC 3986 authority set (a backslash, a brace, a space, a non-ASCII letter), with the quote a pasted user info may carry allowed; a port that is not a number up to 65535; and an `@` in the path when the authority has none, because an unencoded delimiter in a password would put one there and the path is kept as written. This replaces the round-4 rule (R4-1), which cut user info at the last `@` anywhere in the URL. Known residual: a password with an unencoded `?` or `#` after digits, such as `https://user:12?SECRET@host`, keeps `user:12`, because up to the delimiter the authority is a valid host and port. The value after the delimiter is still removed. Any URL with an `@` in its path and none in its authority is also replaced whole, as `https://host/@name` is. Both are a decision for the owner: tighten to remove every such authority, or accept the residual.
  - **JSON held in a string literal (R6-2).** A string whose content is a JSON string literal that holds JSON, or another literal, is decoded and cleaned at every wrapper level, and stored as a literal again. A literal around plain text is cleaned as text, as before, and so is a literal around bracketed prose that does not parse. The nested JSON of a record shares one `WorkBudget` between its request body and its reply: decoded text up to `max_record_bytes` (1 MiB), and up to `JSON_NODE_LIMIT` (200,000) values visited. A string spends it when it parses as JSON and is cleaned further (an object, an array, or a literal around one), so plain text costs nothing. A string past the budget is omitted as `{"omitted": "json_budget"}`, and a string past `JSON_DEPTH_LIMIT` is omitted as before. The node limit bounds the work of a body of many small JSON strings, and the micro-benchmark `test_r6_2_j` asserts that counter for a one-mebibyte body, not a time.
  - **Body whole before the caller is known (R6-3).** A body that completes before the route authenticates has its controls read at the first decision, before a slot is taken and before any reply is buffered. A forget takes no slot, and its reply is not held until the write. Before, the controls were read only when the body completed after the decision, so a forget held its slot until the write.
  - **Default-ignorable characters in names (R6-4).** `is_credential_name` drops every Default_Ignorable_Code_Point before the NFKC match: the format characters (category Cf) and the ranges U+034F, U+115F to U+1160, U+17B4 to U+17B5, U+180B to U+180F, U+2065, U+3164, U+FE00 to U+FE0F, U+FFA0, U+FFF0 to U+FFF8 and U+E0000 to U+E0FFF. U+2065 and U+FFF0 to U+FFF8 are unassigned, and the property covers them, so they are dropped too. So `pass` followed by U+034F and `word` matches as `password`.
  - **Round 7 fixes, as built (R7-1 to R7-3).** The probes are in `tests/test_request_history_s5a_r7_fixes.py`. Round 7 replaces the URL rule of rounds 4 and 6, so the round-4, round-6, review and redaction tests that pinned the old output now pin the new one. The pytest count went from 16498 to 16538 collected.
    - **One URL rule (R7-1), in plain words.** A URL starts at a scheme: a letter, then letters, digits, `+`, `.` or `-`, then `://`. It runs to the next space or the next scheme, so `a://x,b://y` is two URLs. A quote, a bracket or an angle bracket does not end it. If it holds `@` or `%40` anywhere, the whole URL becomes `[url removed]`, and that takes the user name, the password and any `@` in the path with it. If it cannot be split into a scheme and a non-empty ASCII host (a port that is not a number up to 65535, an IPv6 bracket that is not closed, no host, a non-ASCII host), the whole URL becomes `[url removed]`. Otherwise the scheme, host, port and path are kept. A path segment whose name is a credential name (rule 8) becomes `[removed]`. A query becomes `?[removed]`, with every name and value gone, and a fragment becomes `#[removed]`. The same rule applies to a URL that is a whole value and to a URL in a longer string. This resolves both residuals in the R6-1 bullet: an `@` anywhere now removes the URL. Round 8 adds a rule for token-shaped path segments (R8-1, below).
    - **It over-redacts by design.** Every query goes, names included, so `?page=2` becomes `?[removed]`. Punctuation written straight after a URL with a query goes with the query: `see https://h.test/a?x=1, then` keeps `see https://h.test/a?[removed] then`. A quote or bracket written straight after such a URL goes too. A URL with no host, such as `file:///etc/x`, is removed.
    - **What the rule does not catch (partly superseded by R8-1).** A secret in a path segment that is not a credential name is kept, such as a bot token in a path or a signed path. Rule 6 forbids a value detector, so no check reads the shape of a path segment. A space inside the user info still ends the URL, so `postgres://u:a b@h` keeps `b@h` as text. The owner decides whether to tighten the path rule, end URLs at punctuation, or accept these two residuals.
    - **Why quotes and brackets do not end a URL.** The brief's rule ended a URL at a quote, `<` or `>`. Then `https://h.test/a?token=abc"SECRET&x=1` kept `SECRET` as text after the quote, and `postgres://user:'SECRET'@db/app` kept it too. Ending the URL there is the leak, so these characters are part of the URL.
    - **Linear scan (R7-1).** The old scan searched for a scheme at every letter, so a long run of letters cost time in proportion to its square: 80 KB took about four seconds. The new scan finds each `://` and walks back over its scheme characters, so each character is read once.
    - **JSON literals cleaned as decoded text (R7-2).** A string literal around plain text had its encoded text cleaned. A URL with escaped slashes (`\u002f`) has no `://` in its encoded text, so it was kept. Now the decoded text is cleaned and the result is stored as a literal again. A decoded `data:` URL is omitted as media.
    - **Budget checked before a parse (R7-3).** A string is checked against the record's byte budget before it is parsed. A string too long for what is left is omitted as `{"omitted": "json_budget"}` and is never parsed. The budget is spent only when a string parses as JSON, so plain text still costs nothing. Known effect: a plain-text string that starts with a bracket or a quote, and is longer than what is left, is omitted rather than kept as text.
  - **Round 8 fix, as built (R8-1).** The probes are in `tests/test_request_history_s5a_r8_fixes.py`. The pytest count went from 16538 to 16553 collected. One predicate, `_is_token_segment`, is used by `_scrub_url`, the one URL function.
    - **Token-shaped path segments (R8-1), in plain words.** A path segment is replaced with `[removed]` when it holds a colon, or when it is 20 or more characters from `[A-Za-z0-9_-]` and holds a letter and a digit. So `/bot123456789:<35 characters>/getMe` becomes `/[removed]/getMe`, and a 32-character webhook token is replaced. A UUID is replaced, and so are most hashes, which hold both letters and digits. A colon also matches a model and method path, such as `gemini-1.5-pro:generateContent`. This over-redacts some IDs on purpose. A segment with any other character, such as a dot, is not a token, however long it is. Short slugs such as `v1` and `chat-completions`, and numeric IDs such as `12345`, are kept.
    - **What round 8 does not catch.** A colon written as `%3A` is not read as a colon. A token with a dot in it, such as a JSON Web Token (three dot-separated parts), is not matched. The rule applies to URL path segments only. A query, a body or text outside a URL is not checked for tokens, so rule 6 still holds for them.
    - **Accepted residuals from round 7.** Round 8 does not change these three, which were accepted. A space inside the user info still ends the URL, so `postgres://u:a b@h` keeps `b@h` as text. Every query name is removed with its value, so `?page=2` becomes `?[removed]`. Punctuation written straight after a URL with a query is removed with the query, so `see https://h.test/a?x=1, then` keeps `see https://h.test/a?[removed] then`.
  - **Round 9 fixes, as built (R9-1 to R9-3).** The probes are in `tests/test_request_history_s5a_r9_fixes.py`. Two round-7 tests changed with R9-1 and were updated in place: `test_r7_1_l` (a URL with a URL in its query is now replaced whole) and `test_r7_1_n` (many `://` in one token are one replacement). The pytest count went from 16553 to 16607 collected. The token rule is in `_url_runs` and `_run_urls`, and the segment rule is in `_scrub_segment`.
    - **Token boundary (R9-1), in plain words.** A scheme begins a new token only at the start of the text, after whitespace, or after one of `, ; ( ) [ ] { } < > " '` and backtick. A `://` that does not begin a token is not read as a scheme, so a query, fragment or path value written before it is not kept as one. A token that holds a `://` that does not begin it is replaced whole by `[url removed]`. A token whose only `://` does not begin it is replaced too, because it cannot be split into a scheme and a host (R7-1). So `https://a.test?token=<secret>://b.test` and `token=<secret>://b.test` both become `[url removed]`. Two URLs joined by a delimiter, such as `https://a.test/x,https://b.test/y`, are still two URLs.
    - **Trailing prose punctuation (R9-2).** Before the token check, a path segment has its trailing closing quote, closing bracket, closing paren, period, comma, semicolon, `!` or `?` set aside. If the rest is a token, it becomes `[removed]` and the punctuation is kept, so `/<token>.` becomes `/[removed].`. A `?` starts the query, so it is never part of a segment, and it is not kept when the query is empty. The `@` and `%40` check on the whole URL still runs first.
    - **Percent-decoding (R9-3).** The colon and token checks read each path segment after `urllib.parse.unquote`, so `%3A` counts as a colon and a fully encoded token is removed. A segment that is kept is kept as written, still encoded. The credential-name check reads the raw segment, as before.
  - **Round 10 fixes, as built (R10-1, R10-2).** The probes are in `tests/test_request_history_s5a_r10_fixes.py`. A scheme of 20 or more characters replaces the whole URL, because such a "scheme" is a value written before `://` (R10-1). A path segment is split at `/ * ~ + ! $ & ' ( ) , ; =` after decoding, and each piece is checked for the token shape on its own, so an encoded slash or a star beside a token does not hide it; a dot does not split, so a dotted file name stays whole (R10-2). The pytest count went from 16607 to 16611.
  - **Round 11 fixes, as built (R11-1, R11-2).** Every character outside `[A-Za-z0-9_.-]` now separates pieces of a decoded path segment, so a token inside encoded brackets is removed; a dot still does not separate (R11-1). Trailing digits in a name are stripped by a backwards scan, as the `\d+$` pattern retried from every digit and cost quadratic time on a long digit run (R11-2). The pytest count went from 16611 to 16613.
    - **What round 9 does not catch.** (1) A secret written straight after a delimiter is read as a scheme, because a delimiter starts a token. `https://a.test/x,<20-character secret>://b.test` keeps the secret, in lower case, as the scheme. Treating a token-shaped scheme (the R8-1 shape) as a value would close this. (2) A segment that decodes to hold a `/`, such as `/<token>%2Fmore`, is checked as one string, so the token is kept. (3) The credential-name check does not decode, so `pass%77ord` is not read as `password`. (4) `*`, `~` and `_` are not prose punctuation here, so `/<token>*` keeps the token.
    - **Consequences to review.** A URL wrapped in markdown emphasis, such as `*https://a.test/x*`, is replaced whole. A `://` with no scheme in prose, such as `Use :// here`, becomes `Use [url removed] here`. A URL with another URL in its query, such as an OAuth `redirect_uri`, loses its host as well as the URL it carries.

**Slice 5b1 as built.** The member's surfaces: the History page, the request history row in Your settings, the one-time notice on Home for a member who predates the feature (D50; section 12, item 3), and one Incognito switch in Try. The readings the build took:

- **The notice (section 12, item 3).** It is due when the member's history row is off and nothing has changed it: `remember` is 0 and `updated_by` is empty, which is what the schema 17 upgrade wrote. A new member's row starts on, so is never told; a member who turned it off wrote `updated_by` and is not told. Turning the switch on or off answers it. Dismissing it ("Not now") writes `request_history_notice_seen` (a row per person, in the admin store), and the choice does not change. `GET /me/api/retention` returns `notice_due`; `POST /me/api/retention/notice-seen` dismisses it, with the same session and write checks as a choice.
- **Parts and periods are data.** `GET /me/api/retention` returns `allowed_parts` and the offered `choices`, and the screens read both. The period words come from the ids (`7_days` reads "7 days"); no screen names a period.
- **App name on each row.** The list names the app a row came through (`app_name`, read from the viewer's own apps); a row with no app shows "Browser".
- **Receipt link on the OpenAI mount (fix).** A chat receipt names the `/v1` route, and a request made through `/openai/v1` is the same route. Before this slice the capture matched the paths exactly, so Try's chat requests kept no receipt id and the detail could not show the receipt's sentence. The match now compares the canonical route.
- **The maker sees the full entry (fix; superseded in round 3 below).** The receipt names no person, so `GET /me/api/receipts/{id}` takes the maker from the App's owner. The maker of a request made through their App sees the reason, deadline, parts and limit of its `request_history` entry; anyone else who can open the receipt sees the kind and the decision, as section 13.3 says.
- **The receipt names its maker (round 3, fix).** The receipt carries `maker_person_id`, the person its request ran as, written when the receipt is created from the request's own sign-in. `GET /me/api/receipts/{id}` gives the full entry only to that person. The App's owner is not the maker of a request made through the App, so a request that ran as no person (a trusted address, a shared key) has no maker, and its entry shows `kind` and `decision` to everyone. A receipt written before this change has no maker, so its full entry now shows `kind` and `decision` to everyone, including the person who made the request.
- **Replies are kept by default (round 3, D50).** `kinds.request_history.parts.default` is `[accepted, received]`. A person with no stored choice keeps the request and what came back. A stored choice wins: a member who chose sent-only keeps sent-only. Every save from the Account screen, and every turn-on from the Home notice, stores the parts the screen shows. So a person who saved before this change holds the old sent-only parts, and keeps them.
- **The account switch shows the owner's switch (round 3).** When the owner has turned request history off for everyone, the account settings say "History is off on this gateway. Nothing new is kept.", as History does. The switch shows off and cannot be turned on, and the replies and period controls say that the owner has turned it off for everyone.
- **Incognito is one switch on every Try tab.** On, the request carries `extensions["com.azizam.prompts"] = {"mode": "forget"}` (in the JSON body, or in the `extensions` form field for transcription). Off, the note says what would be kept, from the member's own choice. A picture, sound or workflow request with prompt keeping off still carries forget, as before: the typed request is what History would keep, so the prompt copy ("Azizam doesn't keep what you type") would be false without it. This is a reading to review; see the open points in the slice report.
- **Not built in 5b1.** The privacy permission, the MCP tools, the Library cascade and debug captures are unchanged from 5a. The notice is not shown to a key session, which has no person to tell.

**Slice 5b1 round 2, as built.** The owner reviewed 5b1 and found the detail drawer showed raw stored JSON with its headers, and was clipped at 1440 px. The readings the round took:

- **The row's preview is kept on the summary (`summary.preview`).** A list row shows what was asked: the first user message, the input, or the prompt, as one line of at most 120 characters, cut when the record is kept from the redacted body. A list still never loads a body. A removed value never shows in it. A record kept before this round has no preview, and its row shows the kind ("Chat", "Picture") in its place.
- **The summary's model reads a multipart form too.** A transcription or an image edit names its model in its form's `model` field, so `summary.model` is set for it.
- **The household switch is on the choice (`household_off`).** `GET /me/api/retention` returns `household_off`: the owner's kill switch (`household.never_keep`), which `decide` reads first for every kind. It is off for everyone whatever a member chose. The Home notice is not offered while it is on, and it stays due for the member, so it comes back if the owner turns history on. History says the owner turned it off, and offers no setting to turn it on. The same switch is Try's "household-off" state, so the two read the same setting.
- **The detail reads by kind.** A conversation (chat, Responses, Messages) is chat bubbles, with each tool call as a labelled line, then the reply. A picture, sound or video is its prompt and main settings as a label and value list, and a link to its Library item when one exists. A transcription is the file's type and size, then the transcript. Embeddings are the input and "N numbers returned". Any other kind is a plain list of its scalar fields. The model's display name is the title, and the time reads "2 minutes ago" with the exact time in the title.
- **The Library item is found by the request, not stored.** No record links to a Library item (`linked_asset_ids` is always empty). The drawer searches the person's own Library by the first 100 characters of the prompt, and takes the item whose `request_id` is this request's. No match, no link.
- **Removed details are one quiet line.** When a kept value holds a removed part, the drawer says "Some details weren’t kept (keys and links are never saved)" once. No `[removed]` marker is shown inline.
- **Raw record under Technical details.** The app, route, status and the record as kept, headers included, sit in a collapsed "Technical details" at the bottom. The default view shows no headers.
- **The drawer's width is forced.** The Sheet's base classes (`w-3/4`, `sm:max-w-sm`) and the screen's own classes are only joined, not merged, so the one that comes later in the stylesheet wins. The history drawer uses the `!` forms (`!w-full sm:!max-w-lg`), as the workflows page does.
- **The forget decision (open point 1) stays.** A picture, sound or workflow request with prompt keeping off still carries forget, so History keeps nothing of the typed request either. The names of the two settings and of "forget" are to be reworked. Try marks the spot with a code comment.

## 18. The owner's three decisions

The design does not depend on any answer. Each answer is a data value plus,
for decision 3, a named slice.

### Decision 1: the default for new request history

- **What each answer sets.**
  - Off: `groups.request_history.default_keep: false`.
  - On: `true`, with `default_retention` as chosen. The rollout then
    snapshots `keep: false` for existing members and shows them a notice
    (section 12).
  - Per route kind: not offered. One switch per group keeps the member's
    model to two switches.
- **Recommendation: off.** Request history stays structural-only until the
  maker turns it on. Reasons:
  1. The client apps keep their own history. Azizam is "not ... a
     replacement for the client apps that call it". Library already keeps
     results (`PRODUCT_STRATEGY.md:42-43`; [handoff] Q2 reason 1).
  2. A pasted secret cannot be detected (section 3.5). Bodies kept by
     default build up exposure on the owner's machine.
  3. Receipts already meet the honesty promise without bodies.
  4. Trust-first gateways and platforms default content capture off:
     OpenRouter (GW-O1), Kong (GW-K1), LiteLLM spend content (GW-L2),
     Bedrock invocation logging (PT-W1) and Vertex request-response logging
     (PT-VX1, PT-VX3). Observability products default it on.
  5. The setup need, seeing bodies, is met by the Debug window one step
     from the engine check (section 9).
- **The best argument against.** A member who wants to see what an app sent
  has to turn history on first. Mitigation: the receipt view links "keep
  requests like this for 7 days" to the member's switch.
- Confidence: moderate, the same as the judge's.

### Decision 2: does the Identity state that members' content is private, and from whom?

- **What each answer sets.** Yes: add one sentence to the Identity, and
  `disclosure.content_private` switches to the stated copy. No: the copy
  stays as today.
- **Recommendation: yes.** Add under opinionated item 1:

  > A person's request content is theirs: Azizam keeps it only as they
  > choose, and no role reads it through Azizam. The owner runs the machine
  > and can read its files, and Azizam says so.

  This states the existing behaviour. It adds no new rule:
  `CORE_CONTRACTS.md:610`, the `PROMPT_MEMORY.md` viewer table and
  `HEADLESS_AND_RESOURCES.md` principle 4 already enforce it. The
  retention design depends on it ([handoff] I3). Writing it down makes a
  future owner-reads-all shortcut a visible Identity change instead of a
  quiet code change. The second clause keeps the server-authority limit
  honest ([reach] "Draft member copy").

### Decision 3: may reader scope ever widen past the maker?

- **What each answer sets.**
  - Never: `widening: none` stays the only legal value. No code.
  - Maker-initiated sharing: `widening: maker_share`, plus the slice
    "Share with owner for help". The maker shares one record with a named
    person, sees it in a sharing list and can revoke it. Shared records
    show the maker a badge ([reach] "Sharing").
  - Disclosed owner access: `widening: disclosed_owner_access`, plus a
    break-glass slice. It needs a reason, a scope, a short expiry, an audit
    record under the real operator's name, and a member notice on request,
    grant and use ([reach] "Support and break-glass").
- **Recommendation: never for the owner role. Allow maker-initiated
  sharing when someone asks for it** (build it then, not now). Sharing
  keeps the maker in control of each disclosure. A standing owner path
  turns "private" into "private unless the owner chooses", and in a
  single-owner household there is no second approver ([reach] "Support and
  break-glass": "A single-owner household cannot have dual approval").

## 19. Open points and ungrounded claims

- UNGROUNDED: people expect deleting a Library item to delete its linked
  request-history records (section 3.1). The live check 16.3.4 and the UX
  review test it.
- UNGROUNDED: the memory cost of a memory-only STT path (section 5.1, row
  4). Measure it before offering it.
- UNGROUNDED: whether a Debug window should need a recent sign-in (section
  13.1). Proposed: no.
- **Needs the owner's OK: a read-only count of what LiteLLM's live database
  already holds.** The spend rows with non-empty `messages` or `response`,
  the rows with an `error_information` message, and the `LiteLLM_Config`
  `general_settings` row. The LiteLLM survey prepared the queries and did
  not connect. Deleting old rows is the owner's choice.
- **Found in passing, outside this design: about 104
  `data/litellm.config.yaml.launch.*` files.** They are on the live host
  (`~/applications/azizam/data`), some with mode 0664. Each holds a
  materialized LiteLLM config, which can carry header or URL credentials.
  That belongs to the secrets train (D30: "written to a restricted file").
  This document does not fix it.
- The LiteLLM line references in section 5.2 are for 1.86.2 in this
  machine's venv. Re-verify them on any upgrade.
- Callback-enabling environment names are not a concern: the survey found
  none in 1.86.2, and the allowlisted child environment would make such a
  list unnecessary anyway.
- Reviewer focus:
  - per-container classification instead of [research] R2's per-field
    registry (section 3.5);
  - the privacy permission on delegated credentials (section 10);
  - the three new MCP tools against `HEADLESS_AND_RESOURCES.md` "No new
    tools yet";
  - LiteLLM failing closed on the database-override precondition (section
    5.2).
