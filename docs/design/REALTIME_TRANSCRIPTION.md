# Realtime transcription (OpenAI Realtime GA, transcription sessions)

Status: design, 2026-12-15. Nothing here is built yet. Owner of the seam: the
gateway thread that owns `gateway/stt_chunking.py`.

## What a user gets

A dictation app that speaks the OpenAI Realtime transcription protocol (OpenWhispr
is the first; RikkaHub on Android is a second) points at the gateway and shows the
words while the person speaks. When they stop, the final text arrives in well under
a second. The same key, the same model names and the same activity feed as the rest
of the API apply. No new engine is needed: the Nemotron streaming engine that runs
today already accepts live audio.

## Summary

The gateway answers `GET /v1/realtime?intent=transcription` itself. A session
adapter in the gateway owns the protocol: session state, the audio buffer, the turn
modes (manual commit and `server_vad`), item ids, events, errors, limits and
receipts. Under it, one engine-agnostic **live transcription adapter** per protocol
shape talks to the engine. Three shapes exist, each a reviewed adapter selected by
data on the service record, the same way `chunked-stt` is selected today:

| Shape (adapter id) | Engine side | Who speaks it today | Partials while speaking |
|---|---|---|---|
| `live-pcm-sse` | one HTTP/1.1 request per turn: raw PCM body sent chunked as it arrives; SSE `transcript.text.delta` / `.partial` / `.done` back | audio.cpp `POST /v1/audio/transcriptions/live` (present in the installed engine binary) | yes, from cache-aware models (Nemotron 3.5 streaming) |
| `realtime-ws` | the same OpenAI GA transcription protocol over WebSocket; the gateway relays and normalizes | OpenAI, LocalAI, asr-forge, speaches (and anything that copies OpenAI) | as the upstream sends them |
| `segmented-batch` (floor) | VAD cuts the turn into segments; each closed segment is sent once to `POST /v1/audio/transcriptions` through the existing `chunked-stt` adapter (`SttUpload`) | every batch STT engine (Parakeet, Canary, Whisper servers) | at each pause, not during continuous speech |

The relay to the speech-to-speech sibling service keeps every other `/v1/realtime`
connection. Slice 1 builds the session adapter and the `live-pcm-sse` adapter against
a fake engine that speaks that shape, and replays OpenWhispr's exact event sequences
in both turn modes. It needs no GPU.

## Sources read

World research is in the divan research corpus, topic `local-ai-gateway`, entry "As
of Dec 2026 OpenAI Realtime GA transcription is a small WebSocket event contract and
local ASR servers expose live audio through about six incompatible wire shapes"
(every source, quote, per-server table and negative result).
The facts this design rests on:

- OpenAI GA transcription session: guide, client-events and server-events reference
  (`developers.openai.com`, `.md` pages, accessed 2026-12-15). Copied sequences are in
  `tests/fixtures/realtime_transcription/ga_event_sequences.json`.
- OpenWhispr v1.12.6 `src/helpers/openaiRealtimeStreaming.js` (read in full), issue
  #3346 and its open PR #3347, which adds the custom URL (`http(s)://host/v1` ->
  `ws(s)://host/v1/realtime?intent=transcription`) and routes a Custom-tab model to
  realtime when a toggle is on or the model id ends in `-realtime`.
- audio.cpp `app/server/api.md` (live route, partial event, live limits) and the local
  binary (`strings` shows `/v1/audio/transcriptions/live` and `live_ingest`; no
  inference was run).
- In-repo: `gateway/realtime_proxy.py`, `proxy.py` `_handle_realtime` and
  `proxy_stt_request`, `gateway/stt_chunking.py`, `gateway/engine_protocol/reviewed.py`,
  `registry/protocols/chunked-stt.yml`, `registry/protocol_frontends.yml`,
  `docs/design/ENGINE_PROTOCOL_EXECUTOR.md` ("translation between WebSocket protocols
  ... need[s] a reviewed adapter"), `AGENTS.md` (engine-knowledge boundary).

## 1. Protocol contract

### 1.1 Endpoints

| Endpoint | Behaviour |
|---|---|
| `GET /v1/realtime?intent=transcription` and `/openai/v1/realtime?intent=transcription` (WebSocket) | Native transcription session (this design). |
| `GET /v1/realtime` with any other or no `intent` | Unchanged relay to the speech-to-speech service. |
| `POST /v1/audio/transcriptions` | Unchanged batch path; also the floor the `segmented-batch` shape calls. |
| `GET /v1/models` | Unchanged route. Two data rows are added to the OpenAI model alias table: `gpt-live-transcribe` and `gpt-transcribe` (category `transcriptions`), so clients can pick them. |

A `model` query parameter is ignored for transcription sessions (OpenAI: "omit
`model` from the URL"); the session's model comes from `session.update`.

### 1.2 Auth

Same as the relay, at the handshake, before `accept()`:

- `Authorization: Bearer <key>`, or the browser form: subprotocol
  `openai-insecure-api-key.<key>` (moved into a synthetic Authorization header, as
  `_handle_realtime` does today). If the client offers `realtime`, the server selects
  it; the key entry is never echoed.
- Route policy: the key must pass `/v1/audio/transcriptions` only. (The relay needs
  transcription, chat and speech; a dictation key needs only transcription.)
- Refusals are HTTP answers on the upgrade (`send_denial_response`): 401 for no or bad
  key, 403 for policy. These are the shapes SDKs and curl can read.
- Model-level policy (`_apply_selected_stt_policy`) runs at each `session.update`
  that names a model, because the model is not known at the handshake. A refusal is an
  `error` event (`code: model_not_allowed`); the session stays open with its previous
  model.

### 1.3 Client events accepted

| Event | Effect | Reply |
|---|---|---|
| `session.update` with `session.type: "transcription"` | Validates the whole update, then applies only the fields present (OpenAI's merge rule; `null` clears `turn_detection`). | `session.updated` with the full effective session, or one `error` with the client `event_id` and nothing changed. |
| `input_audio_buffer.append` `{audio}` | Base64 PCM appended to the open turn (opens one if none). At most 15 MiB per event (OpenAI's limit); in practice about 12 MiB of PCM, because the server closes a frame over 16 MiB with 1009 (see §8). | None on success. `error` (`param: audio`) for bad base64, an odd byte count, or too large. |
| `input_audio_buffer.commit` | Ends the open turn (manual mode, or a final commit in `server_vad` mode). | `input_audio_buffer.committed`, later the item's terminal event. `error` `input_audio_buffer_commit_empty` when under 100 ms is buffered. |
| `input_audio_buffer.clear` | Drops the open turn's audio and cancels its engine request. | `input_audio_buffer.cleared` (also when already empty). |
| `conversation.item.delete` `{item_id}` | Forgets a settled item (OpenWhispr prunes old items). | `conversation.item.deleted`, or `error` `item_delete_invalid_item_id`. |
| `transcription_session.update` (beta name) | Not in slice 1. Refused with `error` `invalid_event` naming `session.update`. | |
| Anything else (`response.create`, `conversation.item.create`, ...) | Not part of a transcription session. | `error` `invalid_event`; session stays open. |
| Non-JSON text, binary frames | | `error` `invalid_event`. |

`session.update` fields and what the gateway does with them:

| Field | Accepted values | Gateway behaviour |
|---|---|---|
| `session.type` | `"transcription"` | Anything else is refused (`param: session.type`). |
| `audio.input.format` | `{type: "audio/pcm", rate}` | GA allows only 24000. The gateway also accepts 16000 and 48000 (a superset; it resamples), and echoes what it got. `audio/pcmu`, `audio/pcma` refused in slice 1. |
| `audio.input.transcription.model` | any model id the gateway resolves (`resolve_model_for_operation("transcriptions", id)`) | Selects service, engine and shape (section 3). Unknown: `model_not_found`. |
| `.language` / `.languages` | ISO codes | One language is passed to the engine; several (or none) means no pin. Both present is refused, as OpenAI says "Don't send both". |
| `.prompt` | string | Passed to the engine (query `prompt` for `live-pcm-sse`, form field for batch). |
| `.keywords`, `.delay` | | Accepted, echoed, not acted on in slice 1 (recorded as ignored inputs on the receipt). |
| `audio.input.turn_detection` | `null`, or `{type: "server_vad", threshold, prefix_padding_ms, silence_duration_ms}` | `null` = manual mode. `server_vad` = gateway VAD (section 4). The gateway accepts `server_vad` for every model (OpenAI refuses it for `gpt-live-transcribe`; being more lenient breaks no client). `semantic_vad` is refused with `param: ...turn_detection.type`. Defaults: threshold 0.5, prefix 300 ms, silence 500 ms. `create_response`, `interrupt_response`, `idle_timeout_ms` are accepted and ignored (VAD guide: "In transcription sessions, VAD only controls how audio is chunked"). |
| `audio.input.noise_reduction` | | Accepted, echoed, ignored. |
| `include` | `["item.input_audio_transcription.logprobs"]` | Accepted; `logprobs` is omitted when the engine gives none. OpenWhispr handles a missing value. |

A change of model or format while a turn is open applies from the next turn (the
open turn keeps its engine request). This is the behaviour speaches documents.

Default turn mode. OpenAI: "Models that support VAD default to `server_vad`, while
`gpt-live-transcribe` and `gpt-realtime-whisper` require turn detection to be
omitted or set to `null`." So a client that names a model and never sets
`turn_detection` gets that model's default. The default is data on the alias row
(`realtime_turn_detection: server_vad | none`, absent = `server_vad`); the
`gpt-live-transcribe` and `gpt-realtime-whisper` rows set `none`. No model name is
tested in code.

### 1.4 Server events sent

All carry a fresh `event_id`.

| Event | When | Fields |
|---|---|---|
| `session.created` | Right after `accept()`, before reading any client event. | `session`: `{type: "transcription", object: "realtime.transcription_session", id: "sess_...", expires_at, audio.input: {format: {type: "audio/pcm", rate: 24000}, transcription: {model: <route default>}, turn_detection: <that model's default, see 1.3>, noise_reduction: null}, include: null}` |
| `session.updated` | After each valid `session.update`. | Same object, effective values. |
| `input_audio_buffer.speech_started` | `server_vad`: VAD onset. | `item_id`, `audio_start_ms` (session audio clock, includes `prefix_padding_ms`). |
| `input_audio_buffer.speech_stopped` | `server_vad`: `silence_duration_ms` of silence after speech. Not sent for an item the client committed by hand during speech. | `item_id`, `audio_end_ms` (includes the silence). |
| `input_audio_buffer.committed` | Manual commit, or VAD stop. Always before the item's terminal event. | `item_id`, `previous_item_id` (previous committed item or `null`). |
| `input_audio_buffer.cleared` | After `clear`. | |
| `conversation.item.input_audio_transcription.delta` | Stable new text for an item. May arrive before that item's `committed` (as `gpt-live-transcribe` does; the guide's sample buffers them by `item_id`). | `item_id`, `content_index: 0`, `delta`. |
| `conversation.item.input_audio_transcription.completed` | Final text of a committed item. | `item_id`, `content_index: 0`, `transcript`, `usage: {type: "duration", seconds}`. |
| `conversation.item.input_audio_transcription.failed` | The engine could not produce the item. | `item_id`, `content_index: 0`, `error: {type: "transcription_error", code, message, param: null}`. |
| `conversation.item.deleted` | After a valid delete. | `item_id` |
| `error` | Client mistakes, refusals, session end. | `error: {type, code, message, param, event_id}` as in `realtime_proxy.error_event`. |

`conversation.item.added` / `.done` are not sent in slice 1. The reference says
`committed` is followed by an item event, but whether OpenAI sends one in a
transcription session is not documented and no client we read uses it. Slice 6
records one real OpenAI session (an owner-run step with an OpenAI key) and adds the
events if OpenAI sends them.

Ordering rules the tests enforce:

1. `session.created` is first.
2. Each committed `item_id` gets exactly one terminal event (`completed` or
   `failed`), after its `committed`.
3. For an engine that sends only settled text, the concatenation of an item's deltas
   equals its `completed` transcript (after whitespace normalization; rotated pieces
   join with one space). For an engine that sends revisable text, a mismatch is
   allowed and counted on the receipt (`revisions`). See section 5.
4. Terminal events of different items may arrive out of order (OpenAI: "Ordering
   between completion events from different speech turns isn't guaranteed"); the
   gateway sends them in commit order anyway, because a turn's engine request ends
   before the next turn's request starts on a single-stream engine.

### 1.5 The two turn modes

**Manual (`turn_detection: null`).** The first `append` after the session starts or
after a commit opens an item (allocates `item_id`) and opens its engine request
(streaming shapes) on the first audio frame. Audio streams to the engine as it
arrives; deltas flow back with that `item_id`. `commit` sends `committed`, ends the
engine request (`live-pcm-sse`: the terminating chunk), waits for the engine's final,
and sends `completed`. OpenWhispr uses this for `gpt-live-transcribe*` ids: one
item per dictation, socket closed after the final (30 s client timeout).

**`server_vad`.** The VAD (section 4) runs on every appended frame. On onset the
gateway allocates `item_id`, sends `speech_started`, opens the engine request and
sends it the `prefix_padding_ms` of audio before onset plus everything after. After
`silence_duration_ms` of silence it sends `speech_stopped`, `committed`, ends the
engine request and sends `completed`. A manual `commit` is still accepted:

- during speech: the open item is committed at once (no `speech_stopped` for it), so
  the last words are not lost when the user stops mid-sentence;
- after VAD already committed, with under 100 ms of new audio:
  `input_audio_buffer_commit_empty` (OpenWhispr treats this as settled);
- with 100 ms or more of new audio that the VAD saw as silence: `committed`, then
  `completed` with `transcript: ""` and no engine call (silence is never sent to an
  engine, which would only hallucinate a line).

OpenWhispr uses this mode for other model ids, with `threshold 0.6, silence 600 ms,
prefix 500 ms`, and waits at most 3 s after its final commit for every pending item.

### 1.6 Close and failure behaviour

| Situation | Gateway action |
|---|---|
| Client closes or disconnects | Abort open engine requests without the end-of-body marker (audio.cpp treats a cut body as an error, never as a final). Session receipt `cancelled`, open-item turn receipt `cancelled`. |
| Engine fails mid-item | `failed` for that item (message names no engine, host or path). If no delta was sent yet and the tier has a next engine, replay the item's buffered audio once to it (`segmented-batch`), record the fallback; only then fail. Session stays open. |
| Engine busy (single-stream engine already holding a live request) | New item goes to the tier's next engine via `segmented-batch`, fallback reason `live_capacity`. |
| Model has no service now (disabled, unbound remote, readiness failed) | `error` on `session.update` (`code: model_unavailable`) or `failed` on the item. |
| Session reaches 60 min (OpenAI's cap) | The open item is committed and settles (bounded 5 s, then `failed` with `engine_timeout`), then `error` `code: session_expired`, then close 1000. The error comes last because OpenWhispr reconnects on this code, and would lose text sent after it. |
| No client event for 15 min | As above without the error: the open item settles or fails, then close 1000, reason `idle`. Longer than OpenWhispr's 5-minute warm-socket window. Pings do not count: uvicorn answers them itself and the application never sees one. |
| Gateway shutdown or drain | `error` `code: server_shutting_down`, close 1001. |
| Internal error | `error` `server_error`, close 1011 (the relay's rule). |

Pings: WebSocket control frames. uvicorn answers pings itself and sends its own every
20 s (`ws_ping_interval=20`, `ws_ping_timeout=20` in uvicorn 0.33.0, the version in
the gateway venv). OpenWhispr pings every 15 s and drops the socket on a missed pong.
No JSON-level ping exists in the GA protocol.

### 1.7 Timeouts

| Timeout | Value | Why |
|---|---|---|
| Handshake to `session.created` | immediate | OpenWhispr waits 15 s for setup; RikkaHub similar. |
| Final after commit (gateway budget, then `failed`) | 25 s | Under OpenWhispr's 30 s for live models; long dictations on a slow engine need it. Its legacy-model wait is 3 s, which the streaming shape meets by about 10x (section 9). |
| Engine request idle (no audio) | none of its own | The gateway closes the engine request at commit or VAD stop, so the engine's 30 s idle limit never fires while a warm socket idles. A manual-mode client that stops appending for 20 s mid-item gets the same rotation as row 18: the engine request is finished and a new one opens on the next audio, same `item_id`. |
| Per-item audio | 600 s by default, data on the record (`live_transcription.max_request_seconds`). At the cap the gateway rotates the engine request at a quiet frame and keeps the same `item_id` (one item may span several engine requests). Matches audio.cpp `total_timeout_ms` 600 s. |
| Session | 60 min | OpenAI's cap; OpenWhispr pre-empts at 55 min. |
| Idle socket | 15 min | Longer than OpenWhispr's 5-minute warm socket. |

## 2. Session adapter

### 2.1 Placement

- `proxy.py` `_handle_realtime`: after the existing key handling, if
  `query_params["intent"] == "transcription"`, call
  `_handle_realtime_transcription(websocket, offered)`; else the relay as today.
  The frontend row in `registry/protocol_frontends.yml` stays as it is (the table
  keys on path and method, not on query).
- `gateway/realtime_transcription.py` (new): the session state machine. It imports no
  `proxy` symbols; proxy passes in callables for auth-free things it owns: model
  resolution, policy, admission, the adapter lookup, receipt owners. The same split
  `realtime_proxy.py` has.
- `gateway/engine_protocol/live_stt.py` (new): the reviewed adapters `live-pcm-sse`
  and `realtime-ws`, plus the floor `segmented-batch` that wraps `chunked-stt`.
  Descriptions `registry/protocols/live-pcm-sse.yml`, `realtime-ws.yml`,
  `segmented-batch.yml` (data). Only `segmented-batch` lists
  `serves: [transcriptions.live]`, so it answers for any record that names no live
  protocol.

### 2.2 The adapter interface (op `stt.live`)

```python
class LiveTurn(Protocol):
    async def send(self, pcm: bytes) -> None        # mono s16le at the record's input rate
    async def finish(self) -> None                  # end of audio for this item
    async def abort(self) -> None                   # cut: no final may be produced
    def events(self) -> AsyncIterator[LiveEvent]    # Delta(text) | Partial(text) | Final(text) | Failure(code)

adapter.invoke(conn, "stt.live", LiveTurnRequest(model, language, prompt, input_rate, deadline_at, ...)) -> LiveTurn
```

Core owns everything else: VAD, item ids, event translation, stabilization, receipts,
limits. An adapter owns one engine wire and maps its failures to the existing `Stt*`
error classes. One `LiveTurn` per item, or per piece when an item is rotated
(rows 18 and the 20 s idle rule); core joins the pieces' finals, with one space, into
the item's `completed` transcript.

### 2.3 States and transitions

Session states: `OPEN` (accepted, `session.created` sent) -> `CLOSING` -> `CLOSED`.
Configuration can change at any time in `OPEN`. Per session there is at most one
**open item**; any number of **settling items** (committed, waiting for their
final).

Open-item states: `NONE` -> `COLLECTING` (manual: audio arriving; or VAD: speech) ->
committed (moves to the settling set) -> `NONE`. In `server_vad` mode `NONE` has a
sub-state `LISTENING` (VAD running, pre-roll ring of `prefix_padding_ms` kept).

Settling item states: `COMMITTED` -> `DONE` (completed or failed sent) -> forgotten
after `conversation.item.delete` or when more than 64 settled items are kept.

| # | State (open item) | Event | Guard | Actions | Next |
|---|---|---|---|---|---|
| 1 | any | connect accepted | | send `session.created` | NONE |
| 2 | any | `session.update` | valid | apply, send `session.updated` | same |
| 3 | any | `session.update` | invalid | send `error` (client event_id) | same |
| 4 | NONE, manual | append | audio ok | new `item_id`, open engine turn, send audio | COLLECTING |
| 5 | COLLECTING, manual | append | audio ok | send audio; deltas flow as they come | COLLECTING |
| 6 | COLLECTING | commit | >= 100 ms buffered | send `committed`; `turn.finish()`; item -> settling | NONE |
| 7 | NONE or COLLECTING | commit | < 100 ms buffered | send `error input_audio_buffer_commit_empty` | same |
| 8 | NONE/LISTENING, vad | append | VAD onset | new `item_id`, send `speech_started`, open engine turn, send pre-roll + frame | COLLECTING |
| 9 | LISTENING, vad | append | no onset | keep pre-roll ring; count silent audio | LISTENING |
| 10 | COLLECTING, vad | append | silence >= silence_duration_ms | send `speech_stopped`, `committed`; `turn.finish()`; item -> settling | LISTENING |
| 11 | COLLECTING, vad | commit | | send `committed` (no `speech_stopped`); `turn.finish()`; item -> settling | LISTENING |
| 12 | LISTENING, vad | commit | >= 100 ms silent audio since last commit | send `committed`, `completed ""` (no engine call) | LISTENING |
| 13 | COLLECTING | clear | | `turn.abort()`, drop audio, send `cleared` | NONE/LISTENING |
| 14 | settling item | engine Delta / stable Partial | | send `delta` | same |
| 15 | settling item | engine Final | | send `completed` with usage | DONE |
| 16 | settling or COLLECTING item | engine Failure | no delta sent, tier has next engine | replay buffered audio once via `segmented-batch` | same |
| 17 | settling or COLLECTING item | engine Failure | otherwise | send `failed` (if committed; else on its commit) | DONE |
| 18 | COLLECTING | append | item audio reaches `max_request_seconds` | rotate engine turn at the quietest recent frame, same `item_id` | COLLECTING |
| 19 | any | client disconnect | | abort all turns, finish receipts `cancelled` | CLOSED |
| 20 | any | 60 min / 15 min idle / shutdown | | section 1.6 | CLOSING |

Engine events for the open (not yet committed) item are handled as in rows 14 and
17, with `failed` sent only once the item is committed (an item the client never
commits is abandoned silently, as OpenAI does after `clear`).

### 2.4 Audio path inside the gateway

append -> base64 decode -> validate (even length) -> session clock += samples ->
VAD (if `server_vad`, or always for `segmented-batch`) -> resample to the record's
`input_rate` (`live_transcription.input_rate`, default 16000) -> current item's
`LiveTurn.send` and the item's bounded replay buffer.

The replay buffer holds the current item's audio at the engine rate (32 kB/s at
16 kHz) until its final, capped at `max_request_seconds`. It exists only for row 16.
It is dropped when the item settles. Audio is never written to disk and never
stored in receipts.

## 3. Backend strategy: data, not code

### 3.1 The tension and the answer

`AGENTS.md` forbids per-engine code: no class or branch per engine. A local
streaming engine therefore cannot get its own Python class. The answer is the
mechanism the gateway already has for this exact problem: **reviewed adapters, one
per wire shape, selected by data** (`gateway/engine_protocol/reviewed.py`). The
executor doc already says WebSocket translation needs a reviewed adapter rather than
an `http-v1` description. The test from `AGENTS.md`, "could an operator have
configured this themselves through the same interface?", passes: an operator picks a
shape and fills a record; no engine name appears in code.

A shape earns a reviewed adapter only when it is an engine-independent wire
contract. The bar: it is OpenAI's own contract, or two or more independent servers
speak it. Section 3.4 lists what fails that bar today.

### 3.2 Record data

On the service record (`config`), one new block, all fields optional:

```yaml
live_transcription:
  protocol: live-pcm-sse        # description id; absent = segmented-batch (floor)
  path: /v1/audio/transcriptions/live
  model: nemotron-3.5-asr-streaming-0.6b-stream   # engine model id for live use
  input_rate: 16000             # rate the engine wants; the gateway resamples
  max_sessions: 1               # live requests the engine serves at once
  max_request_seconds: 600
  query: {}                     # extra fixed query params, as data
```

`model` can also come from the alias's existing `engine_spec.stream_model` (the same
"one weight file served in two modes" data that `stream=true` uses today), so the
Nemotron record needs no duplicate.

Selection, per item: resolve the model to an alias and service (existing
`resolve_model_for_operation`); `adapter_for_backend(record, "transcriptions.live")`;
the record's `live_transcription.protocol` names the description, else the floor
`segmented-batch` answers. The tier's fallback list (`stt-fast`: Nemotron, then
Parakeet) is reused as is.

### 3.3 The three shapes

**`live-pcm-sse`.** Request:
`POST {base}{path}?model=..&sample_rate=..&channels=1&sample_format=s16le&language=..&prompt=..`
with `Transfer-Encoding: chunked`, `Expect:` suppressed, one chunk per appended frame,
the terminating chunk on `finish()`, a cut connection on `abort()`. Response: SSE
`data:` lines; `transcript.text.delta` -> `Delta`, `transcript.text.partial` ->
`Partial` (replace semantics: "Replace the displayed provisional transcript. Do not
append to finalized deltas."), `transcript.text.done` -> `Final(text)`, `error` ->
`Failure`, `[DONE]` ends. HTTP status before the stream maps through the existing
STT error table. The engine holds its model lock for the whole request, hence
`max_sessions: 1` and closing the request at every commit.

*Transport (settled in slice 1, 2026-12-15).* The shape needs full duplex: read deltas
while the chunked body is still being sent. A loopback experiment against a real local
HTTP/1.1 server (the fake engine, which answers its first delta after 12,800 body
bytes; the client sends ten 6,400-byte chunks 50 ms apart) gave: **httpx 0.28.1 cannot**
(httpcore writes the whole body before it reads, so the first delta was seen only after
all ten chunks were sent); **aiohttp 3.14.1 can** (first delta after two chunks), but it
is not a declared gateway dependency; **an h11 0.16.0 client on asyncio streams can**
(first delta after two chunks) and uses only declared dependencies (httpx needs h11).
The adapter therefore speaks HTTP/1.1 itself with h11. It keeps its own sockets, like the
node-graph adapter, so it serves local engines only (a connection marked remote is
refused) and it counts each open request on `engine_egress.count_request`, so an engine
unload waits for a dictation and a request waits for an unload. The permanent evidence is
`tests/test_live_pcm_sse.py::FullDuplexTests`.

**`realtime-ws`.** The gateway opens a WS to `{base}/v1/realtime?intent=transcription`
with the record's credential, sends `session.update` with the engine model id, and
relays `append`/`commit`/`clear` per item. Server events are re-keyed (upstream item
ids -> gateway item ids), sanitized (upstream error text is not forwarded), and fed
to the same core translation. Remote engines go through the existing egress rules
(`refuse_unbound`, `engine_egress`). Slice 6.

**`segmented-batch` (floor).** The gateway VAD cuts the item at pauses of at least
`segment_silence_ms` (default 300 ms, data) or at `max_segment_s` (default 8 s, data)
at the quietest frame (the `stt_chunking` quietest-frame rule). Each closed segment
becomes one 16 kHz WAV `SttUpload` through `chunked-stt`, transcribed once. Each
segment's text is one `Delta`. On `finish()`, the tail segment is sent; `Final` is
the join. Every audio sample is in exactly one request: no duplicate inference. Seams
cost accuracy: on real dictation, chunked Parakeet seams cost about 2 percentage
points WER and quietest-frame cuts halve that (divan
`chunked-parakeet-seams-cost-about-2-pp...`).

### 3.4 Shapes not supported, and why

| Server | Its wire | Status |
|---|---|---|
| vLLM `/v1/realtime` (Voxtral Mini 4B Realtime, Qwen3-ASR realtime) | OpenAI-like but not GA: flat `session.update {model}`, `commit` starts decoding, `commit {final: true}` ends it, `transcription.delta` / `transcription.done`, no item ids, 16 kHz | One server family. Candidate fourth shape if the owner runs vLLM ASR. |
| NVIDIA Speech NIM (Riva) `/v1/realtime?intent=transcription` | OpenAI **beta** names (`transcription_session.update`, `pcm16`, `input_audio_buffer.done`) plus NVIDIA blocks; ephemeral token in subprotocol `realtime-token.<v>` | OpenAI's own beta contract; a later `realtime-ws` option (`dialect: beta`) if a NIM is deployed. |
| NeMo-Speech.cpp `/v1/audio/transcriptions/realtime` | "project-specific event protocol": OpenAI event names, flat session fields (`sample_rate`), binary or base64 frames | One server. |
| WhisperLive | own WS: JSON options, then float32 frames, `END_OF_AUDIO`, `segments` with `completed` | One server; re-decodes a sliding window. |
| sherpa-onnx `streaming_server.py` | own WS: float32 frames, `"Done"`, JSON `{text, segment}` | One server. |
| whisper.cpp server | `/inference` batch only | `segmented-batch` covers it. |

An operator who needs one of these runs a translating sidecar or asks for a shape;
the gateway does not grow per-engine code.

## 4. VAD

**Choice: Silero VAD v6 (MIT, ONNX, about 2 MB) on `onnxruntime` CPU, one
single-threaded session per gateway process, a state per stream.** Reasons:

- Prior art: speaches, asr-forge and audio.cpp all ship Silero (speaches passes
  OpenAI's `threshold`, `silence_duration_ms` and `prefix_padding_ms` straight into it). Its output is
  a speech probability, which maps 1:1 onto OpenAI's `threshold` (0 to 1, default
  0.5). WebRTC VAD has only aggressiveness 0-3 and would need an invented mapping.
- Cost: "One audio chunk (30+ ms) takes less than 1ms to be processed on a single CPU
  thread" (Silero README). At 16 kHz a window is 512 samples = 32 ms, so 31.25 calls
  per second per stream: at most 3.1 percent of one core per stream (claimed; slice 3
  measures it). 8 streams: at most 25 percent of one core.
- New dependencies: `onnxruntime` and `numpy` (neither is in the gateway venv today),
  plus `soxr` for streaming resampling (24 kHz -> 16 kHz). Imported lazily, only when a
  session needs VAD or resampling. Calls run off the event loop (one worker thread per
  process, batched per append), because a 1 ms synchronous call 31 times a second per
  stream would stall the loop.
- Slice 1 uses a VAD seam with a scripted fake (the test says where speech is), so the
  state machine is tested without the model.

Rules: onset when probability >= `threshold` for 2 consecutive windows (64 ms);
offset when probability < `threshold - 0.15` (Silero's `neg_threshold` default) for
`silence_duration_ms`. `audio_start_ms = onset - prefix_padding_ms` (clamped at the
last commit); `audio_end_ms = last speech + silence_duration_ms`, both on the session
clock (milliseconds of audio the client appended, at the client's rate). OpenWhispr
converts `audio_end_ms` back to bytes to know what was committed, so the clock must be
exact.

## 5. Hypothesis stabilization

Engines send two kinds of text:

1. **Settled text** (`transcript.text.delta` from audio.cpp, vLLM deltas, a
   `realtime-ws` upstream's deltas, `segmented-batch` segments). It is append-only.
   Forward at once as a `delta`. No added latency.
2. **Revisable text** (`transcript.text.partial`, replace semantics). Use **local
   agreement**: keep the last two partials of the item; the stable part is their
   longest common prefix cut back to a word boundary; send as a `delta` only the part
   of it beyond what was already sent. A word is also stable when it has not changed
   for 600 ms (data, `stabilize_after_ms`), so a slow speaker still sees progress.
   This is the LocalAgreement-2 policy of Whisper-Streaming (Macháček et al., 2023,
   arXiv 2307.14743: "Whisper-Streaming uses local agreement policy with
   self-adaptive latency to enable streaming transcription").

At `Final`, `completed.transcript` is the engine's final text. If it disagrees with
already-sent deltas (rare with rule 2), the final wins: OpenWhispr's live mode and the
OpenAI guide both take `completed.transcript` as the result, and its legacy mode
resets its partial on `completed`. The receipt counts such disagreements
(`realtime.revisions`), so a bad stabilizer setting shows up.

The gateway never re-transcribes accumulated audio to make partials. Each audio
sample reaches an engine once (twice only on the row-16 failure replay).

## 6. Coexistence with the relay

- Routing is on the query: `intent=transcription` -> native; everything else -> relay,
  byte for byte as today (`tests/test_realtime_proxy.py` stays green unchanged).
- The relay's 503 "Realtime is not configured" applies only to the relay; a gateway
  with no speech-to-speech service still serves transcription sessions.
- Behaviour change: before this, `intent=transcription` went to the relay. The
  sibling service's own transcription intent is not used by any client we know; its
  STT slot calls the gateway's batch route, which is unchanged.
- Policy differs on purpose: relay needs transcription + chat + speech; the native
  session needs transcription only.

## 7. Receipts

One **session receipt** and one **turn receipt** per committed item.

Session receipt: `protocol: openai.realtime`, `intent: realtime.session` (the existing
intent of the frontend row), `path`, `stream: true`, caller fields as the relay
fills them, `metadata.realtime = {kind: "transcription", turn_mode, input_rate,
items_committed, items_failed, items_abandoned, audio_bytes_in, audio_seconds_in,
close_code, close_reason, revisions}`, `latency_ms` = session duration, status
`succeeded` on a clean close, `cancelled` on client disconnect with an open item,
`failed` on 1011.

Turn receipt: `protocol: openai.audio`, `intent: audio.transcriptions` (so plans,
categories and Usage count it like any transcription), `parent_request_id` = session
receipt id, `requested_model` / `resolved_model`, `backend`, `stream: true`,
`accepted_inputs` (`audio`, `language`, `prompt`; never values), `ignored_inputs`
(`keywords`, `delay`, `noise_reduction`), `fallback_reasons`, `started_at_ms` (first
audio sent to the engine), `first_output_at_ms` (first delta), `finished_at_ms`
(terminal event), `usage: {type: "duration", seconds}` (the item's audio),
`metadata.realtime = {item_id, shape, engine_requests, audio_bytes,
commit_to_final_ms, first_delta_ms}`. No audio and no transcript text, the same rule
as `_record_stt_input_shape` ("never caller values").

Admission: each turn passes `_dispatch_admission_response` for
`audio.transcriptions` on its service before its engine request opens; a refusal
fails the item (or falls back, row 16).

## 8. Limits and concurrency

| Limit | Default | Where |
|---|---|---|
| Live requests per engine | `max_sessions` on the record (1 for audio.cpp: it holds the model lock for the request) | data |
| Native transcription sessions, gateway-wide | 16 | gateway setting |
| Sessions per key | 4 | gateway setting |
| Append size | 15 MiB per event (OpenAI), checked by the session. The real inbound limit is lower: the server's WebSocket frame limit (uvicorn `ws_max_size`, 16 MiB by default, shared with the relay and left as it is) closes a bigger frame with 1009 and no error event, so one append holds about 12 MiB of PCM (16 MiB of base64 text less the JSON). 32 MiB is the relay's *upstream* limit (`MAX_FRAME_BYTES`), not this one | code constant; server setting |
| Item audio | 600 s, rotation beyond (row 18) | data |
| Replay buffer | item audio at 16 kHz: 32 kB/s, at most 19.2 MB per session | derived |
| Session length | 60 min | constant |

A single-stream engine serving a dictation blocks that engine's batch requests for
the length of the turn (they wait the engine's `busy_timeout_ms`). Closing the engine
request at every commit keeps the block to speaking time. If this hurts, the operator
runs a second engine process for batch; the tier list already expresses that.

## 9. Latency budget

Terms. `F` = client frame (OpenWhispr's capture size is not fixed in the code read;
the OpenAI sample sends 200 ms; assume 100 ms). `C` = engine chunk (Nemotron 3.5
supports 80/160/320/560/1120 ms; the audio.cpp default is not documented; assume
160 ms). Engine compute: measured 0.2-0.35x real time on whole files through the
`-stream` model (divan), so 32-56 ms per 160 ms chunk. Loopback hops: under 5 ms each.
Encoding: 24 kHz s16 mono is 48 kB/s, 64 kB/s as base64: negligible.

**Streaming shape (`live-pcm-sse`, Nemotron).**

| Step | Average | Worst |
|---|---|---|
| Wait for the frame holding the word's end (F/2, F) | 50 | 100 |
| WS hop, base64 decode, resample, chunked write | 5 | 10 |
| Chunk fill (C/2, C) | 80 | 160 |
| Model right context (cache-aware lookahead, up to one chunk) | 80 | 160 |
| Compute for one chunk | 45 | 56 |
| SSE read, stabilizer (settled text: 0), WS send | 5 | 10 |
| **First partial after the first word ends** | **265 ms** | **496 ms** |

Measured from speech onset, add the first word itself (about 250-400 ms of speech).
Updates arrive once per engine chunk while words come: every `C` = 160 ms, inside the
100-300 ms target. Final after a manual commit: hop 5 + last partial chunk and right
context decoded at once (about 2 x 56) + hop 5 = **about 120 ms**, plus any backlog;
backlog is zero while the engine runs faster than real time (0.2-0.35x). In
`server_vad` mode a turn's final arrives `silence_duration_ms` (500, OpenWhispr 600)
+ up to 32 ms + about 120 ms after the speaker stops; that hangover is the protocol's,
not the engine's. OpenWhispr's cold-start burst (up to 3 s sent at once after
`session.updated`) is processed at 0.35x real time, so on that first dictation the
first partial can be up to about 1 s late.

`C` is the lever and it is engine data, not gateway code: at `C` = 560 ms the worst
first partial is about 1.3 s.

**Floor shape (`segmented-batch`).** First text = first pause of
`segment_silence_ms` (300) + batch latency (Nemotron offline 0.19 s, Parakeet 0.32 s
for short clips through the gateway, divan) = **0.5-0.65 s after the speaker's first
pause**; during unbroken speech nothing until the `max_segment_s` cut (8 s). Final
after commit: batch latency of the tail (at most 8 s of audio) = **0.2-0.35 s**.
This is the honest fallback: final under 500 ms holds; first partial under 500 ms
does not.

**`realtime-ws` upstream.** Upstream latency plus one hop (loopback or LAN: under
5 ms; WAN to a hosted API: its round trip).

**Throughput floor.** One stream costs the gateway at most about 5 percent of a core
(VAD 3.1 percent claimed, decode and resample well under 1 percent). The engine side
is the limit: one live request per audio.cpp process.

## 10. Build slices

Every slice lands with its tests green on the hermetic gate, and the engine-knowledge
ratchet (`tests/test_engine_knowledge_boundary.py`) unchanged: no engine name in any
new Python.

**Slice 1: session core, `live-pcm-sse` adapter, fake engine (no GPU).**
Build: `gateway/realtime_transcription.py`; `live_stt.py` with `live-pcm-sse`; the
description YAML; the `intent` branch in `_handle_realtime`; receipts; a fake engine
(`tests/support/fake_upstream/live_engine.py`: a real local HTTP/1.1 server that reads a chunked
PCM body and writes scripted SSE deltas keyed to received byte offsets, with modes
`settled`, `partials`, `fail_after_first_delta`, `slow`); a VAD seam with a scripted
fake; a scripted WS client that replays `ga_event_sequences.json`.
Red tests first:
- every sequence A-L in the fixture passes, including OpenWhispr's live and legacy
  sequences (C, D) with its timeouts (30 s / 3 s) as ceilings;
- the fake engine sees one request per item, its body bytes equal the item's audio
  resampled once, a terminating chunk on commit, a cut (no terminator) on clear and on
  disconnect;
- no engine request is open while a warm socket idles;
- each committed item has exactly one terminal event (property test over random
  append/commit/clear/disconnect interleavings);
- relay tests unchanged and green; a key with only transcription policy works here
  and is still a 403 on the relay;
- receipts: one session receipt, one turn receipt per committed item with
  `parent_request_id`, no audio or text in either (canary test);
- the ratchet count does not rise.

*Slice 1 as built (2026-12-15).* Rows 1-15, 17 and 18 of the state machine, plus the 20 s
idle rotation of 1.7, are built; row 16 (replay through `segmented-batch`) waits for slice 4
and the shutdown part of row 20 for slice 7 (its 60 min and 15 min limits are built: `SessionDeps.session_seconds` and `idle_close_s`). Differences from the text above:
the model alias row's `realtime_turn_detection: none` is read from the engine row of
`model_aliases.transcriptions.engines` (that is what the alias resolution carries), so
`gpt-live-transcribe` in slice 2 is an engine row naming the Nemotron service; a model whose
service has no `live_transcription.protocol` is refused with `model_unavailable` until the
floor shape exists; `server_vad` is refused with `server_vad_unavailable`, and every model
defaults to manual commit, until slice 3 supplies a detector (the seam, `Vad`, is in
`gateway/realtime_transcription.py`; a test supplies a scripted one); the 24 kHz to 16 kHz
resampler is linear interpolation without an anti-alias filter (`gateway/pcm_resample.py`);
revisable `partial` events are ignored until slice 5; `max_sessions` and the session caps
of section 8 are not enforced yet; rotation at the request cap cuts at the next frame, not at
the quietest recent frame.

**Slice 2: the real engine as data.** A record diff only: `live_transcription` on the
Nemotron service, alias rows `gpt-live-transcribe` -> `stt-fast` and
`gpt-transcribe` -> `stt-quality`. One measured run in an owner-approved GPU window:
a recorded speech file paced at real time through the gateway (`scripts/perf`),
reporting first-delta, update interval and commit-to-final. Red tests: the derived
alias table golden; a data-only diff check (no `.py` changes).

*Slice 2 as built (2026-12-15).* The release defaults name no engine and no service, so the slice has no shipped
seed to edit: its data is an owner edit, `tests/fixtures/realtime/slice2_owner_edit.yml`, in the way of
`live_like_alias_edit.yml`. The owner applies it with the service registry (`live_transcription` on `stt-nemotron`:
`live-pcm-sse`, `/v1/audio/transcriptions/live`, model `nemotron-3.5-asr-streaming-0.6b-stream`, 16 kHz,
`max_sessions: 1`) and the config API (the two names below). Differences from the text above: `gpt-live-transcribe` is
an engine row on `stt-nemotron` (with `realtime_turn_detection: none`), not a name for the `stt-fast` tier. A name in both
`stable` and `engines` resolves through `stable`, which would lose the row's `realtime_turn_detection`, and a live
request must not fall back to Parakeet, which cannot stream. `gpt-transcribe` is an OpenAI pattern to `stt-quality`,
placed before `*transcribe*`; a `stable` row cannot hold a tier name (the rule wants an engine list). The red tests are
`tests/test_realtime_slice2_data.py` and its golden of the transcription alias table; the data-only check reads the
git log for the commits that carry the trailer `Slice: realtime-transcription-2` and skips where there is no history
(the hermetic sandbox). Nothing was applied to the live gateway.

*Measured run (2026-12-15).* The adapter was driven straight at the live engine (`127.0.0.1:8012`, no gateway): a 47 s
public-domain LibriVox recording (Gettysburg Address, with its spoken intro) at 24 kHz s16 mono, resampled to 16 kHz by
`gateway/pcm_resample.py`, sent in 30 ms chunks paced at real time, then `finish()`. Three runs: first delta 781, 812 and
811 ms after the first audio byte; update interval inside continuous speech 331, 330 and 350 ms median and 678, 694 and
696 ms p90; end of audio (0.44 s after the last word) to the final text 263, 236 and 356 ms; the final text differs from
the engine's batch transcript of the same file by 1.1 percent of words (one: "Four" against "for"). The engine streams
deltas as it goes. The first delta and the update interval do not meet the 0.5 s and 100-300 ms targets: the median
delta spacing is about 330 ms, which fits a 320 ms decode step, not the 160 ms the budget in section 9 assumed. The
engine's chunk size is not in its config file or `--help`; 320 ms is inferred from the spacing and unverified. The
final-within-0.5-s target held in all three runs.

**Slice 3: Silero VAD and resampling.** `onnxruntime`, `numpy`, `soxr` as lazily
imported dependencies; VAD state per stream; CPU budget test in `scripts/perf` (ceiling
5 percent of a core per stream, from the 3.1 percent claim times about 1.5). Red tests:
a committed speech WAV fixture with known speech bounds gives `speech_started` and
`speech_stopped` within one window of them; `audio_*_ms` round-trip to the client's
byte counts at 24 kHz and 16 kHz.

**Slice 4: `segmented-batch` floor and tier fallback.** Red tests: each sample in
exactly one batch request (fake batch engine counts bytes); busy streaming engine ->
fallback with `live_capacity` reason; failure before any delta -> one replay; seams at
quietest frames.

**Slice 5: stabilizer for revisable partials.** Red tests: a sent delta is never
withdrawn; for scripted partial streams whose final extends the agreed text, the
deltas join to the final; a final that rewrites sent text is still sent whole in
`completed` and counted in `revisions`; the 600 ms age rule.

**Slice 6: `realtime-ws` shape.** Upstream GA relay with item re-keying and error
sanitizing; egress rules for remote upstreams; record one real OpenAI transcription
session (owner step, an OpenAI key, a few cents) into a replay fixture and settle the
`conversation.item.added/done` question. Red tests: replay of the recorded session;
remote refusal without a binding.

**Slice 7: hardening and docs.** Shutdown drain, per-key
caps, `LOCAL_CLIENT_RECIPES.md` (OpenWhispr Custom endpoint with PR #3347, RikkaHub),
public discovery entry. Red tests for each limit.

## 11. Conformance test plan

The fixture `tests/fixtures/realtime_transcription/ga_event_sequences.json` holds 12
sequences, with the source of each:

| Id | What it covers |
|---|---|
| A | The guide's manual-commit session (gpt-live-transcribe), its delta and completed examples. |
| B | The reference's `server_vad` events, with `audio_start_ms`/`audio_end_ms` arithmetic. |
| C | OpenWhispr live-model dictation: cold-start burst, paced audio, one commit, 30 s wait, close. |
| D | OpenWhispr legacy-model dictation: its VAD settings, a VAD turn, then a manual commit during speech. |
| E | Empty and short commits: code `input_audio_buffer_commit_empty`, message "buffer too small", event_id echo. |
| F | `clear` mid-turn and on an empty buffer. |
| G | Invalid JSON, missing type, conversation events, bad rate, both language fields, unknown model, bad base64. |
| H | Client disconnect mid-turn: engine request cut, receipt `cancelled`, no leaked task. |
| I | Engine failure after a delta: `failed` with a clean message, session stays open. |
| J | Pings during a warm idle socket; no engine request held while idle. |
| K | `conversation.item.delete` of a settled and an unknown item. |
| L | Subprotocol key, 401/403 before upgrade, relay unaffected. |

The harness checks order with `*` meaning zero or more deltas, the per-sequence
`checks`, and the `global_invariants` over every session. Timing checks use the
fake engine and a monotonic fake clock where the sequence says `_fast_clock`, so the
suite stays fast. A second pass of the same harness runs against the real engine in
slice 2 (owner window) and against a recorded OpenAI session in slice 6; the
expectations stay the same, which is the point of the fixture.

## 12. Open decisions for the owner

1. **Model ids for clients.** Recommendation: add `gpt-live-transcribe` -> `stt-fast`
   (streaming Nemotron, manual commit in OpenWhispr) and `gpt-transcribe` ->
   `stt-quality`; also let the existing `nemotron-streaming` id work. OpenWhispr's
   Custom tab (PR #3347) will send whatever model the user types; `-realtime` suffixed
   ids switch it to realtime, so documenting `gpt-live-transcribe` gives the better
   mode (manual commit, 30 s wait) without the toggle question.
2. **New Python dependencies** (`onnxruntime`, `numpy`, `soxr`, about 40 MB installed,
   lazily imported) for Silero VAD and resampling. Recommendation: accept; the pure
   Python alternative is an energy VAD whose `threshold` cannot mean what OpenAI's
   means.
3. **OpenWhispr build.** Released v1.12.6 cannot reach a custom realtime URL; PR
   #3347 (open since 2026-11-20) adds it. Recommendation: test with a build of that PR
   branch, and use RikkaHub (custom URL today) as the second real client.

## Expect it to work because

**End to end.** A dictation app opens the WS with its key; the gateway checks the key
and transcription policy before the upgrade, sends `session.created`, applies the
GA `session.update`, and maps the model through the alias table that already maps
`gpt-4o-mini-transcribe` to the Nemotron streaming engine. Each item opens one
chunked HTTP request to that engine's live route, which the installed binary has
(`strings` shows `/v1/audio/transcriptions/live` and `live_ingest`) and which the
running unit already serves a `mode: "streaming"` model for
(`nemotron-3.5-asr-streaming-0.6b-stream` in the engine's model config).
Its SSE deltas are settled text, so they pass straight through as GA deltas. Commit
ends the request and the engine's `transcript.text.done` becomes `completed`. The
event contract is small (5 client events, 11 server events) and fully specified in
the fixture from the OpenAI reference and OpenWhispr's source, including the parts
OpenWhispr is strict about (commit ack before terminal, empty-commit code,
`audio_end_ms` as bytes, 3 s and 30 s waits). Engine choice stays data: three
reviewed adapters, chosen by the record, in the mechanism `chunked-stt` already uses.

**Likeliest-wrong assumption.** That the reachable local streaming engine meets
"first partial under 500 ms" through this generic shape. Existence and protocol are
settled by evidence: the binary has the live route, the unit serves a streaming model,
the API doc says "Cache-aware streaming models such as `voxtral_realtime` and
`nemotron_asr` emit deltas throughout the utterance". What is not settled is the
engine chunk size audio.cpp uses for Nemotron (undocumented; the model allows 80 to
1120 ms) and the real per-chunk compute under live pacing. The budget holds at
`C` <= 160 ms and fails at 560 ms (about 1.3 s worst case). The installed binary
also predates the `transcript.text.partial` event (no such string in it), which is
harmless: Nemotron's deltas are settled text. The evidence that settles it is the
slice 2 measured run (one recorded file paced at real time; first-delta, interval and
commit-to-final), which needs a GPU window, so it is not run here. If the measured
first partial is too slow and the chunk size cannot be lowered in engine config, the
honest numbers are those of the `segmented-batch` floor: first text 0.5-0.65 s after
the speaker's first pause (nothing during unbroken speech up to 8 s), final 0.2-0.35 s
after stop.

**Second risk.** OpenWhispr cannot reach a custom realtime URL in a released build
(PR #3347 is open). The protocol work does not depend on it; RikkaHub and the OpenAI
SDKs can test the same endpoint today.

**Confidence: 75.** 90 that slice 1 passes the fixture as designed (the contract is
small, fully specified, and every engine-side behaviour is under a fake). 75 that the
real Nemotron path meets the under-500 ms first-partial target once measured. 95
that the final-under-500 ms target holds on either shape.
