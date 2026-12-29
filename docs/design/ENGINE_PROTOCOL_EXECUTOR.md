# Engine protocol descriptions, the http-v1 executor and the adapter interface

Status: implemented on `engine/w4-executor`, reviewed fixes on `engine/w4-executor-fix` (engine contract v2.1, section 4). W6b moved the in-tree graph, speech and transcription clients behind reviewed adapters.
Code: `gateway/engine_protocol/`. Data: `registry/protocols/`.
Tests: `tests/test_engine_protocol_*.py`, `tests/test_node_graph_adapter.py`, `tests/test_tts_adapter_seam.py`, `tests/test_adapter_differential*.py`.

This document says what the code does. The reasons are in the engine
contract (section 4) and in an internal research note on request shapes (about 24 fixed data primitives).

## What it is

A **protocol description** is a data file. It says how Azizam talks to one kind
of engine: which requests it sends, how it builds each body, how it reads each
answer. A new engine that speaks HTTP in a shape the grammar covers needs a
description and an engine record. It needs no code and no release.

| Part | Where |
|---|---|
| Description files | `registry/protocols/<id>.yml` (file name = `id`) |
| JSON Schema (closed: unknown keys fail) | `registry/protocols/protocol.schema.json` |
| Loader and validator | `gateway/engine_protocol/description.py` |
| Mapping language | `mapping.py`, `pointer.py` |
| Framing (SSE, NDJSON, multipart) | `framing.py` |
| Executor `http-v1` | `executor.py`, `transport.py`, `assets.py` |
| Adapter interface, registry, record reader | `adapter.py` |
| Generic adapter (description + executor) | `http_adapter.py` |
| Selecting a reviewed adapter from a record | `reviewed.py` |
| httpx boundary shared by the reviewed adapters | `httpx_wire.py` |
| Reviewed adapter `node-graph` (graph engine client) | `node_graph.py`, `node_info.py`, `node_ui_graph.py`, `node_catalog.py`, `node_validation.py` |
| Reviewed adapter `inline-tts` (speech client) | `inline_tts.py` |
| Reviewed adapter `chunked-stt` (transcription client) | `chunked_stt.py` |

The seed `openai-compatible.yml` describes the operations Azizam sends to an
engine that serves the OpenAI-shaped API: `models`, `chat`, `embeddings`,
`speech`, `transcribe`. LiteLLM still executes chat. The seed stays on its existing execution path. Public execution requires the
record opt-in described below. Operator descriptions also load from
`<admin-state-directory>/protocols`, or `AZIZAM_PROTOCOLS_DIR`; user files
replace seeds by id. The owner may also store a description in `admin.db` with `PUT /admin/api/engine-protocols/{id}`
(`gateway/protocol_description_store.py`); the loader merges those rows last. Validate a file with
`python -m gateway.engine_protocol.description path/to/id.yml`. An invalid
file disables only that description. The [operator guide](../guides/ADD_HTTP_ENGINE_AS_DATA.md)
includes persistent Docker storage and stored-key setup.

## Public dispatch (W6a)

Set `config.connection.dispatch: protocol` on a stored engine record, name an
`http-v1` description in `connection.protocol`, and declare `config.offerings`.
Top-level contract blocks are also read. Without that flag the runtime uses
its existing dispatch, even when the description says `http-v1`. Seeded
engines remain unchanged.

The fixed operation names served are `chat` (JSON and streams), `models`,
`embeddings`, `images` (sync binary/mapped base64 or submit/poll/fetch), and
buffered `speech` when declared. They reach the public OpenAI routes;
frontend aliases use the same handlers. The offering's upstream id becomes
`/body/model` and `/params/model`; `/params/offering` carries its public id.
`/params/request_id` and `/params/created` provide a unique gateway-generated
response id and Unix timestamp, constant across that response's stream chunks.
An unsupported task is refused before upstream I/O. Inventory lists only
configured offerings present in the mapped answer. Streaming responses are
framed as OpenAI SSE, including multiline raw events and the final `[DONE]`.
A malformed first event returns a typed 502 before SSE headers are sent.
A later broken event produces a typed error event and a failed receipt.
Mapped chat and embedding responses must match the public OpenAI shape. A
complete (non-streamed) chat answer needs at least one choice and a non-null
finish reason; a streamed chunk may leave the reason null until it is done.
Chat applies the existing extension validator and records stream, output limit
and request-shape metadata. Embeddings use the existing dimensions validation,
truncation and normalization rules.

A chat receipt the executor owns matches the legacy route's for the same stream
request: the same stages (`accepted`, `outer_egress`, `backend_egress`,
`terminal`), the same terminal reason (`completed`, or `failed` on a stream
error), the same egress status, and the same request-shape keys, `body_bytes`
included. It differs in two documented ways. The executor adds `engine_id`,
`offering_id` and `upstream_id` where the legacy route writes `service_id`, and
it writes its own `execution_backend` value. `tests/test_engine_protocol_round3.py`
pins both sets of keys.

Model discovery runs engines concurrently with 1 second per engine and a
1.5-second total network budget. Valid lists are cached for 15 seconds per engine
configuration (up to 256 entries). A failed engine is left out and reported on
Status; it cannot remove models from the engines that answered.

Executor saves require loopback addresses and refuse paid or remote markers
until this path enforces paid-provider access and spend (D24). Unknown placement
is refused without a DNS lookup. The existing provider route remains available.

Core keeps policy, admission, receipts, owner-scoped asset storage, image-job
state and replay. The queued image API uses the same dispatch. A saved upstream
job id is polled on a retry; an ambiguous submit is never blindly repeated.
Startup keeps the existing policy of failing uncertain running jobs. Queued
protocol jobs can resume independently of unrelated engines. Switch-mode
requests use W2's lock, drain, verification and final-byte lease. HTTP
observations compile into bounded executor operations; `{op: name}` can also
select the `value` field from a declared operation. No-switch permissions are
checked while the selection lock is held.

Text completions, transcription and graph clients keep their current dispatch;
their clients are reviewed adapters (below), not `http-v1` descriptions.
The [worked example](../guides/ADD_HTTP_ENGINE_AS_DATA.md) uses only test data;
no production module names the fictional engine.

## The grammar (`executor: http-v1`, protocol_version 1)

A description has `id`, `executor`, `operations`, and optionally `title`,
`auth`, `errors`, `notes`. Each **operation** has a `class` (`inventory`,
`generate` or `control`) and either a `request` (with an optional `response`)
or a `job`.

**Request.** `method` (GET, POST, PUT, PATCH, DELETE); `path`, a relative
template that starts with `/` and holds `{name}` placeholders (values are
percent-encoded; no host, query, fragment, `..` or backslash is allowed in the
template. Each placeholder must be a single segment: slash, backslash, percent,
semicolon, control characters (including NUL), Unicode dot look-alikes that
NFKC-normalize to dots, lone surrogates, and NFKC-normalized `.` or `..` are refused with a
mapping error for caller-supplied values. Upstream-returned job ids and asset
handles may contain percent and semicolon; the executor encodes them as literal
path values. Other segment defenses still apply. Slash-containing
organization/model IDs belong in query or body fields);
`query`, a list of `{name, from, default}`; `headers`, constant non-credential
headers; `body`.

**Body.** `encoding: none | json | multipart`.
- `json`: `base: empty | passthrough` and `map`, a list of rules. Without a
  `map`, the base is `passthrough`; with one, it is `empty`.
- `multipart`: `parts`, each `{name, kind: field | json | file, from, required,
  default}`. A `file` part reads `/files/<name>`, a canonical asset.

**File inputs.** An operation may declare `files: {<name>: {accepts: [<media type>...], required}}`: the named
inputs a caller of the public job route may bind. `accepts` lists exact types (`image/png`) or a whole top-level
type (`image/*`). The description is checked both ways: a job operation's submit part that reads `/files/<name>`
needs a declaration (a caller could never bind it), a declared name needs a part that reads it (a bound file would be
accepted and dropped), and a part the engine needs makes the input `required: true`. Only the submit request carries
files. The caller sends `"files": {"<name>": {"asset_id": "<id>"}}` with the job; `gateway/declared_job_files.py` resolves
each asset through the media input resolver (the caller's read check, the measured type, a lease held by the job) and
refuses at submit, before a job exists, with one of `files_not_accepted`, `unknown_file_input`, `invalid_files`,
`missing_file_input`, `file_asset_not_found` (an unknown asset and one the caller may not read, in the same words),
`file_type_not_accepted`, `file_disclosure_refused` and `files_too_large` (the description's `max_upload_bytes`). A
remote engine takes no files yet.

**Mapping language.** Eleven rules, each an object with exactly one key:

| Rule | Does |
|---|---|
| `copy {from, to}` | copy a value; an absent source is skipped |
| `rename {from, to}` | move a place inside the output |
| `set {to, value}` | write a constant |
| `default {to, value}` | write a constant if the place is absent |
| `drop {path}` | remove a place |
| `enum {from, to, table, unmapped}` | map by table; `unmapped` is `pass`, `drop` or `error` |
| `clamp {path, min, max}` | limit a number |
| `stringify {from, to}` | put compact JSON inside a string |
| `size {from, width, height}` | read an OpenAI `WIDTHxHEIGHT` string into two integers; `auto` or absent writes nothing; any other value is a 400 naming the field |
| `when {if, then, else}` | run rules if a condition holds; `if` is `{path, present \| equals \| in}` |
| `each {from, to, map}` | map every element of one selected list into an object |

There are no expressions, functions or side effects. `each` is the only
iteration: it maps a selected list under the shared count, depth and time
budgets. Other rules run in order. A pointer cannot create a list: a numeric
segment must index an existing list, built with `each` or a constant skeleton.
Source pointers start with `/body`, `/params` or `/files` in a request map;
`/body`, `/status`, `/headers`, `/params` or `/event` in a response map.

**Response.** `framing: json | sse | ndjson | binary | none`; `select`, named
pointers (a `*` segment walks every item of a list); `map`, rules that build the
canonical answer from `/body`; `terminal` for streams (`sentinel`, `event`, or
`path` with `equals`); `stream`, an alternative streamed framing chosen by a
condition on the request (the same 200 is JSON or SSE by `body.stream`).

**Job** (the one async pattern). `submit {request, id}`; `poll {request, status
{path, states}, error, assets, interval_s, max_wait_s}`; `fetch {request}`
(called once, or once per selected asset when the path uses `{asset}`);
`cancel {request}`. `states` maps the engine's words to `pending`, `running`,
`succeeded`, `failed` or `cancelled`. An unmapped word is an error, not a guess.

**Auth.** `auth.inference` and `auth.control`: `bearer`, `header`, `query` or
`none`. The secret comes from the engine record, never from the description. A
credential is sent only to the origin of the connection address. A credential
the protocol does not use is never sent.

**Validation.** `description.parse_description` lists every problem with its
place (`operations.chat.request.body.map[2].copy`). It refuses: unknown keys;
a key that names code (`class_name`, `script`, `expression`, `python`, `eval`
…); repeated YAML keys; credential-like header names; paths that could leave
the engine; malformed pointers; unknown rules; more than 64 rules in a map;
`when` and `each` nested deeper than 3; constants over 16 KiB; and combinations the
grammar forbids (a GET with a body, a poll path without `{id}`).

**Budgets** (`budgets.py`). Checked on every call: request body 8 MiB, upload
64 MiB, buffered answer 16 MiB, saved asset 256 MiB, one event 1 MiB, one
stream 64 MiB, JSON depth 32, selected values 10 000, assets per job 64,
same-origin redirects 3, mapping time 0.5 s, all assets of one `fetch_assets`
call 512 MiB. The connection adds connect, first-byte and total timeouts.
Depth is checked first and without recursion, on the request body and params
before any rule runs, on every JSON answer, job step and stream event that is
parsed. A deeper value is `BudgetExceeded(max_json_depth)`, never a
`RecursionError`. `mapping_s` is checked between rules and iterations (inside `when` and `each` too), so a
slow map stops while it runs. A stream's total time is checked at each chunk;
a stalled stream ends at the first-byte timeout.

### Bounded list mapping (`each`)

```yaml
- each:
    from: /body/models
    to: /data
    map:
      - copy: {from: /item/name, to: /id}
      - copy: {from: /index, to: /index}
```

`from` selects one list. Each element runs `map` into a new object, and `to`
receives the resulting list in order. `/item` and zero-based `/index` are
lexical roots inside the nested map; existing roots remain available. Nested
`each` restores the outer item and index when it finishes. A missing source
skips the rule, an empty list produces an empty list, and a non-list fails.
No filter, join, expression or other iteration is allowed. Nested `when` and
`each` share the depth limit; their rules share the compile-time count.
Iterations share `max_selected` across the whole invocation, including nested
maps. The mapping deadline is shared. JSON depth and request/response byte
budgets apply to the assembled result as it grows. The result owns its mutable
containers so later writes cannot change the input.

## The executor

```python
executor = HttpV1Executor(description, transport=..., assets=...)
await executor.invoke(conn, CanonicalRequest(op="chat", body={...}))   # Reply | StreamReply
await executor.submit(conn, request) -> JobRef
await executor.poll(conn, ref)       -> JobStatus
await executor.wait(conn, ref)       -> JobStatus     # polls every interval_s, gives up after max_wait_s
await executor.cancel(conn, ref)     # polls first; a job that already ended is left alone
await executor.fetch_assets(conn, ref, status) -> tuple[AssetRef, ...]
await executor.preview(conn, request) -> {method, url, headers (key masked), body}
```

- A redirect to another origin raises `RedirectRefused` before anything is sent
  to it. A same-origin redirect is followed up to the budget.
- A non-2xx answer raises `UpstreamError` with the description's advice row.
  Error text never holds a credential.
- Answers are requested uncompressed; a compressed answer is refused.
- `wait` polls every `interval_s` and raises `BudgetExceeded(max_wait_s)` when
  the job has not ended after `max_wait_s`; the limit also cuts a poll that
  hangs. Transport failures and HTTP 5xx are retried at the declared interval,
  bounded by that same deadline; HTTP 4xx, DNS, TLS and blocked-address failures,
  and malformed statuses are not retried. A deadline error includes the last
  scrubbed failure. The schema requires `interval_s >= 0.5`; no shipped
  description needs a lower interval.
  No poll starts at or after the deadline. `cancel` skips its request only when
  a poll positively reports succeeded, failed or cancelled. Poll failures,
  including unmapped states and 404, still lead to the cancel request with its
  own total timeout. A cancel response of 404, 409 or 410 means the job already
  ended; repeated cancellation succeeds. Caller cancellation still propagates. `wait` is an executor method, not
  part of the adapter interface: core keeps the durable job state and may poll
  on its own clock.
- All reads of one `fetch_assets` call share one total deadline and one size
  cap, and the cap holds whatever the asset store does with its `max_bytes`.
- A saved asset's type is not the engine's claim. `assets.served_media_type`
  allows image, audio and video types only (no HTML, SVG, script or text). The
  claimed type must be on that list, and the first bytes must show the same kind
  of file; the sniffed type is saved when the label and bytes differ. Bytes with
  no signature are saved only as `application/octet-stream` or `audio/pcm`, and
  markup is refused. Anything else is `MalformedResponse` and nothing is saved.
- A key sent as query auth (or any credential) is redacted from every error
  text, preview, answer header and job failure reason, in the raw, percent-encoded
  and JSON-escaped spellings. Errors leave with no chained cause that holds the
  URL. `transport.py` also keeps URL queries out of the `httpx` request log.
  Every non-empty credential is scrubbed, including one-to-three-character
  secrets; this deliberately favors secrecy even when ordinary error text is
  masked. Error bodies are scrubbed before the 64 KiB diagnostic cap, with
  bounded credential-length lookahead and trailing partial credential prefixes
  removed at the cut. The message excerpt is capped at 160 characters after
  scrubbing, without splitting UTF-8 or retaining a partial credential prefix.
  Successful response bodies are returned as the engine sent them.
- An unmapped stream is relayed as raw bytes without a JSON parse. A mapped
  stream yields dicts. SSE and NDJSON retain mutable buffers and scan offsets;
  only new bytes and the SSE delimiter overlap are scanned. SSE normalizes line
  endings only in new chunks and retains a split CR. The regression feeds a
  1 MiB event one byte at a time and bounds counted scan work linearly rather
  than relying on wall-clock speed.
- The transport (`HttpxTransport`) reuses the address checks of
  `gateway/engine_check.py`: one lookup, every address checked, only checked
  addresses dialled, link-local and cloud-settings addresses refused, the
  gateway's own ports on this computer refused.

## The adapter interface (version 1)

`health`, `inventory`, `invoke(conn, op, request)`, and for jobs `submit`,
`poll`, `events`, `cancel`, `recover`, `fetch_assets`. Results are typed
references: `Reply`, `StreamReply`, `JobRef`, `JobStatus`, `JobEvent`,
`AssetRef`, `Health`, `Inventory` (`types.py`). Core owns the durable job state
(idempotency keys, retry boundaries, event order, asset lifetime, receipts); an
adapter keeps nothing core cannot rebuild from a `JobRef`. A part an adapter
does not implement raises `UnsupportedByAdapter`.

`AdapterRegistry.adapter_for(protocol_id)` returns a `HttpV1Adapter` for an
`http-v1` description. For `executor: adapter:<id>` it needs a registered,
reviewed factory; an unregistered id or a different interface version is refused
by name. `connection_from_record` reads the `connection` block of an engine
record (contract section 2) into a `Connection`, looking secrets up by
reference.

### Reviewed in-tree adapters

An adapter description (`executor: adapter:<id>`) lists operation names only; the
adapter owns every request. Three optional description keys serve adapters:
`serves` (capability tokens for which the adapter answers when a record names no
protocol), `label` (how caller-facing messages name the engine) and `binding`
(the key under a workflow manifest's `bindings` that holds this engine's graph).
All three are data, and `serves` is refused on an `http-v1` description.

**How a record selects an adapter.** `reviewed.adapter_for_backend(record,
capability)`: the record's `protocol` (or `connection.protocol`) names a
description; when it is an adapter description the factory registered under its
id builds the adapter. Otherwise the adapter whose description lists
`capability` in `serves` answers, so records stored before the key existed need
no change. The shipped descriptions are the floor: when the active registry
(shipped files plus the operator directory) holds no adapter for the capability,
the shipped one answers, so a broken operator file cannot take the media routes
away. A package adapter registers a factory with `reviewed.register(id, factory)`.

All three adapters send the call the gateway always made: the same URL, headers,
body bytes, keyword arguments and timeouts, so the wire is unchanged and the
older tests, which fake `httpx.AsyncClient`, still see the same calls. A failure
to get an answer is a `TransportFailure` (`timeout`, `unreachable` or
`aborted`, with the original text); a non-success answer a graph job asks for is
an `UpstreamError`. A reply is a `WireReply`: a `Reply` that also answers
`json()` (raising a parse error where it is asked for, as the response did),
`text` and `raw`.

**`inline-tts` (speech).** `speech.synthesize` (one buffered POST),
`speech.stream` (the same POST, streamed), `speech.voice_check` and
`speech.design` (JSON bodies serialized by httpx). `proxy.py` still decides the
engine, voice, headers and audio conversion. `health` is unknown (the lifecycle
driver observes readiness); inventory and jobs are unsupported.

**`node-graph` (graph engine).** One session per client (`adapter.attach(conn,
client)` wraps a client the caller holds; `adapter.open(conn)` makes one). Session
methods: `submit`, `history`, `history_page`, `queue`, `view`, `view_stream`,
`upload`, `cancel`, `delete_history`, `stats`, `free`, `object_info`. The
interface maps onto them:
- `health`: system stats. `inventory`: the node classes.
- `submit`: post the finished payload; the `JobRef` holds the prompt id. A refusal
  is an `UpstreamError` carrying the engine's text; a missing id is
  `MalformedResponse`.
- `poll`: one history read, mapped to `JobState`: not there yet is `pending`, an
  execution error is `failed` with a short safe summary, `completed` is
  `succeeded` with one handle per output file. Core decides whether to look
  again after a `TransportFailure` or `UpstreamError`.
- `events` and `watch`: the push channel as decoded frames and typed `JobEvent`s.
  Core keeps the reconnect loop and the progress records.
- `cancel`, `recover` (history, then queue; `None` when neither knows the
  prompt), `fetch_outputs` (bytes, a file that cannot be read is skipped) and
  `fetch_assets` (into the media store, with the served-type check).
Pure readers of the engine's answers live here too: `execution_error_message`,
`history_state`, `queue_position`, `queue_prompt_ids`, `first_video_output`,
`first_audio_output`, `build_submit_payload`. Node-class inspection (a cached
`object_info` lookup), the UI-graph derivation, the workflow catalog check and
the graph validator (the missing-node report) are adapter modules too.
Image generation, image edit and variations, video, audio and the manifest
workflow run reach the engine only through these methods. The image round is
written on `submit`, `poll`, `cancel` and `fetch_outputs`; the other flows keep
their own cadence and branching on the session methods, because their old
requests differ in timing and error handling and the slice preserves them.

**`chunked-stt` (transcription).** `stt.transcribe` and `stt.translate` take a
typed `SttRun` (the parsed uploads, the form fields, the execution limits and
core's cleanup owner, cancellation waiters, deadline and hooks) or an `SttUpload`
(one buffered post of audio core holds in memory). The adapter owns the client,
WAV preparation at the protocol's rate and channel count, the chunk plan, the chunk posts and their merge
(`stt_chunking.execute_chunking`), the bounded read, the event-stream relay and
the mapping of httpx errors to the `Stt*` failures. It registers what it opens on
core's cleanup owner under the names and in the order core always used. Core
keeps admission, the resource gate, receipts, the deadline and the response
shaping.

For a service that needs stereo at 24 kHz, copy the shipped `chunked-stt`
description, give it a unique `id` and matching `executor: adapter:<id>`,
omit `serves` so it cannot become the default, and set
`normalized_wav: {sample_rate: 24000, channels: 2}`. Set the service's
`protocol` or `connection.protocol` to that id. The loader accepts integer
rates from 8000 through 48000 Hz and one or two channels. This setting applies
to generated PCM16 pieces and uploads converted with `upload_format: wav16k`.
Without it, pieces retain the source rate and channels. Converted uploads
and pieces from sources above the format limits use 16000 Hz mono. Unconverted
whole uploads keep their original format. The private signal used to find
quiet cuts stays at 16 kHz mono.

A long recording is still one request, so `submit`, `poll` and the other job
methods raise `UnsupportedByAdapter` for the speech and transcription adapters.

**Not behind an adapter.** The host-process VRAM probe, the status page's own
reads of the engine, the long-video graph builders that carry graph node names,
and the capability tables that key on the backend id. `docs/design/ENGINE_CONTRACT.md`
section 4 lists them with the ratchet counts.

## What `http-v1` does not cover

Request signing (for example AWS SigV4); results held in the caller's own
object storage; binary-tail framings; translation between WebSocket protocols;
engines whose HTTP surface is user code. These need a reviewed adapter. A
description cannot name code, and the loader refuses any key that does.

## Overhead

Measured by `scripts/bench_engine_protocol.py` (best of 9 runs; the host was
loaded, so trust ratios, not microseconds). The "hand-written" side is a Python
function written for the same mapping.

| Case | Executor | Hand-written | Ratio |
|---|---|---|---|
| 5 rules over a passthrough copy, vs a hand-written function that copies as the executor does | ~2.2 µs | ~0.9 µs | ~2.4x |
| The same 5 rules, vs a hand-written function that shares containers | ~2.4 µs | ~0.3 µs | ~7x |
| Request map for a 20-message chat, with the JSON write that follows | ~9.6 µs | ~7.9 µs | ~1.2x |
| One SSE event, decoded, parsed and mapped | ~4.1 µs | ~1.7 µs | ~2.5x |
| One SSE event relayed unparsed | ~0.8 µs | ~0.09 µs | ~8x (under 1 µs absolute) |
| Whole `invoke` (event loop, mapping, JSON write and parse, stub transport) | ~153 µs | ~64 µs | ~2.4x |

The isolated map step is above the 3x aim only against a hand-written function
that does less work (it shares containers and skips the defensive copy). Where
the comparison includes the work every request needs anyway (JSON write, parse)
the ratio is 1.2x to 2.5x. The absolute cost is a few microseconds per request
and per streamed event.

## Fixtures

- `tests/fixtures/engine_protocol/acme/`: a made-up second engine (custom paths,
  nested answer, NDJSON stream, header key, multipart upload, submit-poll-fetch
  job) as `acme.yml` plus `engine.json`, with golden request and response bytes
  in `golden/` (`AZIZAM_UPDATE_GOLDEN=1` rewrites them for review).
  `test_adding_the_second_engine_changed_no_gateway_code` fails if any gateway
  module names it.
- `tests/fixtures/engine_protocol/negative/`: invalid grammar and static-budget
  files with the message each must produce (`expectations.json`), and
  `runtime.yml` for budgets exceeded and a cross-origin redirect.

### W6a connection and invocation measurement

The W6a hermetic run adds per-request connection and adapter construction to
the non-streaming fake-upstream comparison. It measured 137.485 µs versus
66.284 µs for the direct mapping path, 2.07x and 0.071 ms extra. The executor
alone measured 100.230 µs versus 62.142 µs, 1.61x. The request map plus JSON
write measured 9.052 µs versus 7.137 µs, 1.27x; five rules with equal defensive
copying measured 2.99x. These include the applicable work for the roughly 3x
mapping-cost target. Isolated response-only mapping was 12.63x a function that
shares containers; the SSE decode/map case was 3.10x. These are separate costs,
not evidence that every isolated primitive is below 3x. No real network,
provider inference, admission database or public-handler latency is measured
by this microbenchmark.

### W6a Round 2 bounded iteration measurement

`scripts/bench_engine_protocol.py --each --json` compares `each` with a
hand-written mapper that enforces the same iteration, depth, deadline, byte and
ownership checks, including the final JSON write. For 1, 32 and 256 scalar
items, the measured ratios were 1.11x, 1.14x and 1.20x. The 256-item case took
911 µs versus 761 µs. Mutable-item cases measured 0.91x and 1.12x; the result
below 1 is timing noise, not evidence of a speed advantage.

The two implementations share safety helpers, which account for much of their
cost. A separate comparison with a bare hand-written mapper plus JSON, without
those checks, measured 4.92x, 11.94x and 13.84x. The 0.91x to 1.20x figures
measured `each` against a mapper that shares its size and check helpers, so
they compared the code with itself and are withdrawn as evidence of the roughly
3x aim. The [Round 2 evidence](../verification/ENGINE_W6A_ROUND2.md) records
both baselines and the limits of the measurement.

### W6a Round 3 absolute `each` measurement

Round 3 measures absolute milliseconds against a bare comprehension that shares
no helpers: `scripts/bench_engine_protocol.py --each-absolute`. Embeddings are
lists of 768-float vectors; model lists are objects with a name, size and
digest. The timed applies run with the budgets raised, so the time is the
mapping's own. The last column is what the default budgets do with the same
input. The run was on a shared host at load 25 to 36 (48 is the ceiling).

| Case | Bare | `each` | Added | Ratio | Default budgets |
|---|---|---|---|---|---|
| 1,000 model items | 0.070 ms | 3.585 ms | 3.515 ms | 51x | ok |
| 10,000 model items | 0.801 ms | 37.800 ms | 36.998 ms | 47x | ok |
| 1,000 embeddings (768 floats) | 0.064 ms | 576.853 ms | 576.789 ms | about 9,000x | refused: `mapping_s` |
| 10,000 embeddings (768 floats) | 0.807 ms | 6504.803 ms | 6503.996 ms | about 8,000x | refused: `mapping_s` |

A bare comprehension that also copies each vector (`list(v)`) is 9.2 ms for
1,000 embeddings and 81.2 ms for 10,000. Against that baseline `each` is 64x
and 78x. The D23 bound, 5 ms added for 10,000 items, is not met in any case.

Where the time goes, from a profile of the 10,000-model case: exact JSON sizing
of each mapped item about 36%, the depth walk about 28%, and one deadline check
per step about 18%. Exact byte accounting of float vectors costs about 0.35 µs
per float, which no per-item change removes. Meeting the bound needs a change
to how the byte budget is computed, such as a sound bound from the source size,
which is a budget decision. Narrowing `each` to list items that are already
OpenAI-shaped (the D23 fallback) is the other option. Decision D23b ships
`each` with these figures: model lists of realistic size and embedding requests
with a few vectors stay well inside the default budgets (one 768-float vector
costs about 0.6 ms), while large embedding batches are refused by the mapping
time budget. The next change computes sizes once per response, so copying a
subtree costs a constant amount against the byte budget; its target is 1,000
embeddings within 10 ms of a bare copy.
