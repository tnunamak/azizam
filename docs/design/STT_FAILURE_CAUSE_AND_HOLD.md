# Long transcriptions: say why they failed, and never lose the audio

Status: slices 0 to 2, 5 (memory) and, since 2026-12-22, 3 and 4 are built. Owner: thread 1f333961 (owns the long-audio STT seam).
Trigger: The owner's 17.5-minute OpenWhispr dictation on 2026-12-01 (request
`req_d5bb3ba1301d4a44a0a3eb4e77a35163`) failed after 3.4 s. Nothing said why,
and the audio was gone 3 s later. The owner recovered the first 8:47 from a memory
dump. The rest is lost.

## 0. In product words

If a long dictation fails on the server's side, the person loses it. Nothing
tells them, or the owner, what broke. The request page says "Try again", but
there is nothing to try again with, because Azizam deleted the recording the
moment it failed. After this change:

- A failed transcription says what failed, in words the person can act on.
- A gateway bug that can make a request fail at random, by closing a file
  in the middle of a recording, is fixed for every helper program the
  gateway runs.
- A short engine hiccup in the middle of a long recording no longer fails
  the whole request: Azizam retries the one piece.
- If it still fails, Azizam keeps the recording for a few days, only for the
  person who made it. "Try again" on the request page then really runs it
  again, with no re-recording and nothing re-sent from the app.

## 1. What happened, and what the code did

Facts (receipt, `media_jobs.db`, journal, kernel log; read-only):

| Fact | Source |
|---|---|
| 17,025,471 B `audio/webm`, OpenWhispr App key, person `usr_69f2…`, fields prompt/model/language/file | receipt `accepted_inputs`, kept request `kr_7d2e…` |
| Accepted 11:52:36.465 CST, finished 3,364 ms later, `stt-nemotron`, `attempts_started: 3`, `chunked: false`, 502 `stt_chunk_attempt_failed` | receipt |
| Live record: threshold 110 s, target 60 s, max 64 segments; so about 18 segments | `admin.db` service registry |
| Gateway journal: nothing for this request; engine: two "CUDA graph warmup complete" lines at 11:52:39 (it logs these for many requests) | `journalctl --user` |
| Kernel: memcg OOM kills only inside a test cgroup at 11:51:59 and 11:52:05; no kernel lines 11:52:20-11:53:30; swap 0 of 16 GB free at 11:52:30 | `journalctl -k` |

What the code did:

1. **The cause was swallowed.** `gateway/stt_chunking.py` wraps the chunk
   loop in two catch-alls. An `SttSetupFailure` from `extract_segment` after
   progress (:1645), and *any* other exception from `post_file` (:1661), both
   become `SttChunkAttemptError`. `proxy.py:6467` answers that with a fixed
   sentence, logs nothing, and writes nothing about the original exception.
   Typed backend errors (timeout, unavailable, connection lost) escape first,
   so the real cause was something else (section 2).
2. **The receipt misstated the run.** `chunked` is `outcome.mode ==
   "chunked"`, so any failed run reads "not chunked", although this one was
   cut into about 18 pieces and failed on the third.
3. **The audio was deleted on failure, by design.** The body sits in
   `data/stt-spool` only for the life of the request (`_ReplayableBody`, an
   unlinked temp file; the parsed upload is in a request workspace). The
   request's cleanup owner removes both when the request ends, success or
   failure. Request history (`kept_requests`) keeps metadata only: its record
   cap is 1 MB, and its secret floor omits media (`REQUEST_RETENTION.md`
   3.5).
4. **"Try again" was untrue.** The request page shows "We couldn't tell where
   this stopped. Try again." for every Failed receipt
   (`web/src/app/activity/requests.tsx:208`). It has no way to try again, and
   it does not check whether anything is left to try with. The receipt's
   `replay_reserved_disk_mb` is unrelated: it is disk held for an internal
   fallback copy of the body, which is also deleted at the end.
5. **No memory guard.** The STT gate admits on disk and concurrency only. Under
   memory pressure it starts a run that may fail midway.

## 2. Root cause of this failure

**Verdict: a real defect, and the leading candidate, but not proven to be
this failure.** A stray file-descriptor close in the gateway's own
child-process helper, under uvloop, is reproduced three times
independently (the replay lane, me, and the design reviewer: 14 victim errors
and one spawn error in 600 uvloop spawns, none on asyncio). The reviewer puts
99 on the defect and 35 on it being this incident's cause; I put about 40.
The cause of this one request cannot be settled after the fact, because the
request logged nothing (gap 1). Slice 1 makes the next one name itself.

The mechanism (read in uvloop 0.21.0 source, `uvloop/handles/handle.pyx`
`UVSocketHandle._close`, and in `gateway/off_loop_spawn.py:_reader`):

1. `off_loop_spawn.start` spawns ffmpeg with `subprocess.Popen` on a worker
   thread, then hands `popen.stdout` and `popen.stderr` to
   `loop.connect_read_pipe`.
2. uvloop attaches the Python file object to its pipe handle. When the
   handle closes, libuv closes the fd, and then uvloop calls
   `fileobj.close()` on the same file object. Its own comment says that close
   "will raise an EBADF because libuv has already closed the underlying FD".
   uvloop detaches socket objects to avoid this, but not files.
3. Between the two closes, another thread can open a file and receive the
   same fd number. Thread churn is normal here: the spawn pool opens the next
   child's pipes, the exit-waiter threads run, `asyncio.to_thread` work runs.
   The second close then closes **that** file, silently.
4. In a chunk run the next file opened is often the piece's upload handle
   (`_RunWire.post_file`, `path.open("rb")`). If it is closed under httpx,
   reading the body raises a raw `OSError(EBADF)`. That is not an httpx
   transport error, so `_backend_errors` does not map it, and the chunk loop's
   catch-all turns it into `SttChunkAttemptError`. The engine never sees the
   request.

Evidence:

| Test | Result |
|---|---|
| Race harness, real `off_loop_spawn`, 300 spawns with other threads opening files (`~/.tmp/stt-rootcause-1201/fdrace2.py`), run by the replay lane | uvloop: 11 victim `EBADF` + 1 spawn `EBADF`; plain asyncio: 0 (two runs) |
| Same harness rerun by me against the live checkout's code | uvloop: 2 and 1 victims in two runs of 300; asyncio: 0 |
| Injected stray close of the piece-3 upload handle, real `execute_chunking`, live engine | attempts 1-3 start; `SttChunkAttemptError` within 2 ms; engine sees no request 3: the same shape as the receipt |
| The gateway runs uvloop | the process maps `uvloop` |
| Failure rate | about 1 chunk-attempt failure in 410 chunk attempts in the receipt history; earlier ones on 10-29 (3) and 11-13, all OpenWhispr |

Against it:
- An injected stray close also makes the later cleanup of that handle fail and
  print "STT cleanup failed … OSError", and the journal has no such line for
  this request. A further reuse of the number would hide it, but that is a
  second coincidence.
- The upload handle is opened on the loop thread, synchronously. The stray
  close needs an open between libuv's close and uvloop's `fileobj.close()`,
  which other threads give most easily. The reviewer did see victims on the
  loop thread too, so this narrows the window; it does not close it.
- Other routes to the same error remain: an extraction failure before piece
  4 with three sends counted (`:1645`), and a raw `OSError` during multipart
  seek or read.

Upstream: uvloop PR #764 (duplicate the fd inside uvloop's adoption) is
open, and v0.23.0 still adopts the original fd (`uvloop/loop.pyx`
`connect_read_pipe`). So no upgrade fixes it.

Ruled out (replay lane, real code, live engine and a fault-injecting fake
engine):

- **The audio itself.** The recovered 8:47 replays cleanly with no prompt, a
  2 KB prompt and an 8 KB prompt (9 pieces each), and a 17.5-minute
  concatenation replays cleanly (18 pieces, 6.4 s).
- **Engine resets, truncated bodies, timeouts and HTTP errors.** These map to
  typed errors with other codes.
- **GPU admission and unload/transition refusals.** The live egress
  projection, rebuilt with the real `project()` on the live registry, has no
  admission bundle and no transition domain for 127.0.0.1:8012.
- **Too many open files.** The gateway had 56 fds against a limit of 65535.

Still possible (about 15): ffmpeg dying while cutting the next piece. A
confined-memory replay shows that an OOM-killed ffmpeg gives the same error
code. But the gateway's cgroup shows `oom_kill 0`, and the kernel and
earlyoom logs are clean.

**Why this matters beyond transcription.** `off_loop_spawn` starts every
child process the gateway runs. A stray close can hit any file another thread
has just opened, including a database file, and a write after reuse can land
in the wrong file. Fixing the race (slice 0) comes before everything else (done on main, 2c8b21e1c).

## 3. Prior art (what leading systems do)

Research note (primary vendor docs, quoted, confidence 78/100): divan
`local-speech-models/batch-speech-to-text-apis-make-the-caller-keep-the-input-report-failure-as-one-job-level-cause-field-and-return-no-partial-transcript-for-a-failed-long-job.md`
(commit 5d65aafb).

| Service | Cause field | Retryable signal | Keeps the input for retry? | Retention | Partial result |
|---|---|---|---|---|---|
| AWS Transcribe | `FailureReason` (fixed strings) | prose, HTTP status | no, caller's S3 | job record 90 days | none |
| Google STT v2 | `google.rpc.Status` per operation and per file | status code | no, caller's GCS | not stated | per-file progress and error |
| Azure batch | `error.code` + `innerError.code`, per-file report | `Retry-After`, codes | no, caller's blob | `timeToLiveHours` 6 h-31 days; failed jobs on the same clock | per-file counts |
| Deepgram | `err_code`, `err_msg`, `request_id` | 429 only | not stated | opt-out limits it to processing | none |
| AssemblyAI | `status: error` + free text | prose | uploads 24-48 h | transcripts 30 days, TTL to 1 h | none |
| OpenAI | `error.code/type/param` | 429/5xx + `Retry-After` | no (synchronous) | zero-retention eligible | none |
| Rev.ai | `failure` enum + `failure_detail` | not stated | media kept with the job | not stated | none |
| Speechmatics | `rejected` + `errors[]` | not stated | yes, 7 days | 7 days then expired | none |

What this design takes from it:

1. **Everyone names the cause in a closed field plus words** (AWS
   `FailureReason`, Rev.ai `failure` enum, Azure codes). Azizam's cause enum
   and data sentences (4.1) follow that. **No one exposes a retryable flag**;
   callers infer it from status and `Retry-After`. Azizam adds `retryable`
   because it owns both ends (the gateway and the request page) and a person,
   not a program, reads it.
2. **The big services make the caller keep the input.** Batch APIs read from
   the caller's bucket; a retry is a new job against the caller's copy. The
   two that keep audio do so briefly (AssemblyAI 24-48 h, Speechmatics 7
   days). Azizam is different in one way that matters: its apps, like
   OpenWhispr, often keep nothing, and a dictation cannot be spoken again. So
   a short, capped, maker-only hold is justified, and 7 days sits inside the
   industry range.
3. **Failed jobs expire on the same clock as successful ones, and every
   service has a delete call** (Azure states it). The hold has an expiry and a
   Discard action.
4. **No service returns partial text for a failed file or resumes from the
   last good piece.** Google and Azure report per file within a batch.
   Resume is therefore beyond the prior art, and the design does not do it
   (section 5).

Already in divan (not redone): S3 multipart, tus and GCS resumable uploads
keep an incomplete upload until an explicit abort or an expiry, and the
client resumes by asking the server what it holds
(`web-standards-protocols/s3-multipart-tus-and-gcs-resumable-uploads-…`).
Public write APIs scope idempotency keys to an account and keep them for a
finite window (`api-contract-design/public-write-apis-scope-idempotency-keys-…`).

## 4. Design

One idea carries the whole design: **a long transcription is a small durable
run.** Bytes that reached Azizam stay until the run succeeds, the person
discards them, or they expire. Every failure has one named cause.

### 4.1 Every failure names its cause

A closed set of causes, defined in core (`gateway/stt_failure.py`), with the
words in data (`config/stt_failure_causes.yaml`, one row per cause: the person
sentence, the owner sentence, retryable, keep-the-audio).

| Cause | Typical origin | Retry inside the request? | Keep the audio? |
|---|---|---|---|
| `engine_unavailable` | connect refused | yes | yes |
| `engine_connection_lost` | engine died mid-request | yes | yes |
| `engine_timeout` | no reply within the backend timeout | yes, once | yes |
| `engine_refused` | engine HTTP error; its status and a bounded code are recorded | 5xx yes, 4xx no | 5xx yes |
| `engine_not_admitted` | GPU admission or unload/transition lease refused the send | yes, after the wait the lease names | yes |
| `low_memory` | spawn `ENOMEM`/`EAGAIN`, `MemoryError`, ffmpeg killed by signal, or memory PSI over the stop line | no (sending again under pressure makes it worse; memory admission owns the wait) | yes |
| `disk_full` | `ENOSPC`, spool admission | no | yes if already on disk |
| `media_tool_failed` | ffmpeg/ffprobe exit code at a named stage | no | yes |
| `invalid_audio` | the caller's file is not audio | no | no (client error) |
| `no_speech` | the engine refused audio in which it detected no speech | no | yes, under the person's history settings |
| `too_long` / `too_many_segments` | limits | no | no |
| `response_too_large` | engine reply over the bound | no | yes |
| `merge_failed` | a piece's reply cannot be merged | no | yes |
| `deadline` | the request's total deadline | no | yes |
| `cancelled` | the client went away | no | yes (the person did not ask to discard it) |
| `internal_error` | anything not above: a bug | no | yes |

Each failure records **where**: the stage (`receive`, `probe`, `decode`,
`plan`, `extract`, `send`, `read`, `merge`, `cleanup`) and the piece
(`piece 3 of 18`). It records **progress**: pieces done, and the audio they
cover. For `internal_error` it records the exception class and the innermost
`file:line`, never the exception text (it can quote a path or a key; this is
the rule `proxy.py:6497` already follows).

Rules that make this hold, not hope:

- **No silent catch-all.** The two catch-alls in the chunk loop go. Each
  raise site in the STT path raises a typed failure that carries its cause.
  One last handler remains at the route edge, because a bug can raise
  anything. It maps to `internal_error`, logs one line, and files an
  incident row (the existing problem-report path), so a bug is never quiet.
- **Fault injection is the proof; a lint only guards the pattern.** An AST
  check cannot prove which exceptions reach the edge through callbacks and
  async iterators (review finding). So the proof is fault injection through
  the real dispatch and stream consumption, one case per cause and stage
  (section 7). A small lint forbids the specific pattern `except Exception:
  raise <typed>` without a cause. A mutant that reintroduces the old
  catch-all must fail the fault-injection suite, not only the lint.
- **Existing API codes are preserved.** `stt_chunk_attempt_failed`,
  `stt_proxy_error` and the rest keep their HTTP status and `code`; the cause
  is added beside them. Malformed or oversized uploads, the concurrency
  gate, model or configuration refusals, split incompatibility, media-tool
  timeouts, invalid backend payloads, cleanup and interruption each get a
  cause too (review finding: the first table missed some).
- **Streams.** Chunking never streams (`stt_chunking.py:1338`). On the
  native streaming path, a failure after the response headers are sent is
  recorded on the receipt and sent as an SSE error event only where the
  protocol has one.
- **The receipt states facts, not a guess.** `metadata.stt` becomes:
  `plan: {pieces, target_s}` (absent when no plan was made), `progress:
  {pieces_done, seconds_done}`, `failure: {cause, stage, piece, retryable,
  detail}` and `kept: {until, bytes}` or `kept: {reason_not_kept}`. The
  misleading `chunked` flag is removed; `mode` keeps its outcome meaning.
- **The person's words come from the cause, not the status code.** The
  request page reads `failure.cause` and shows the data row's sentence, for
  example: "The speech engine stopped answering after 2 of 18 parts (2:00 of
  17:31). Your recording is kept until Dec 8. Try again." The generic
  "We couldn't tell where this stopped" stays only for receipts with no
  `failure` record (older receipts, a crash).
- **The API error body carries it too.** The 5xx JSON keeps the OpenAI error
  shape and adds `cause`, `stage`, `piece`, `retryable`, and, when kept,
  `kept_until` and the request id to run again. An app that shows only its
  own message loses nothing; an app that reads it can say more.

### 4.2 Retry one piece, not the whole recording

A piece is a pure function of its audio. The merge is positional: each
validated piece reply, with its full `verbose_json` and original offsets, is
committed to its slot once (`merge_transcription_payloads`,
`stt_chunking.py`). Each piece gets at most 3 tries, with at most 6 retries
across the recording. The waits are 1 s and 12 s. For an unpriced engine
that answers 429 or 503, a valid `Retry-After` sets the wait instead. If it
cannot fit before the deadline, the caller gets the refusal. Cancellation
and the request deadline apply throughout. A failure
**before** the send (the file, the admission, a refused connection) is
always safe to retry. A failure **after** the body was sent is ambiguous: the
engine may have done the work. On a local engine that costs only time; on a
paid engine it can cost money twice, so a record that declares a price
retries only pre-send failures. Only after that does the request fail. Each
retry is counted on the receipt (`progress.retries`). This alone would have
saved the 17.5-minute dictation if its cause was transient.

`low_memory` waits for memory PSI some avg10 to fall below the resume line
(section 4.5) before the retry, bounded by the deadline.

### 4.3 Keep the recording when the server fails (the failure hold)

**As built (2026-12-22), smaller than the text below.** There is no new retention kind, table or setting. The recording is
an attachment of the request's own history record (`gateway/held_recordings.py`): a hard link to the upload in
`data/held-recordings/<record id>`, made before the request's workspace is removed. The history decision decides about it,
the record's reader check guards it, and it goes when the record goes: deleted, expired, erased or tightened. Its own
period (7 days) and limits (2 GB a person, 10 GB in all) are data in `registry/retention.yml`; the causes that keep nothing
are data in `registry/stt_failure_causes.yml`. An engine that is down before the upload is read keeps it too: the upload is
received for that purpose. Not kept: a request the client cancelled or gave up on (history keeps no record of it), a request
with no person, and one with more than one file. Run again is `POST /gateway/v1/requests/{record_id}/run-again`, and the
recording can be downloaded from `.../recording`.

When a run ends with a cause whose row says "keep the audio", Azizam moves
the already-spooled upload into a **failure hold** instead of deleting it.
Moving is a rename on the same filesystem (`data/stt-spool` to
`data/stt-held`), so it is cheap and needs no copy.

It is a new retention kind, `failed_upload`, under the one contract in
`REQUEST_RETENTION.md`:

- **Purpose sentence:** "When a recording fails on Azizam's side, Azizam keeps
  it for a few days so you can try again without recording it again."
- **Decision order is the existing one** (`retention.decide`): the household
  kill switch, the request's own forget (`X-Azizam-Prompts: forget`), no
  person, the member's switch, then the period. **A no-person request (a
  shared App) is never held**: its audio can be anyone's, and `decide`
  grants the App exception only to request history. `retention.write`
  routes unknown kinds through conversation logic today, so the kind gets
  its own capture and deletion paths.
- **Default: the owner's decision (section 8).** My recommendation is on, 7
  days, for the maker's own recordings: a failure the person never asked for
  should not cost them their recording. The reviewer recommends off until a
  member opts in to keeping audio, because no kind keeps audio today. Both
  are defensible. The household can always turn it off or shorten it.
- **Who can read it: the maker only** (section 4 of `REQUEST_RETENTION.md`).
  The owner sees that a recording is held, its size and its expiry, never the
  audio. Automation without a person cannot read it.
- **What is kept:** the audio file, its media type, the request's form fields
  minus credentials (the same secret floor), and the text of the pieces that
  succeeded. Nothing else.
- **Budget:** a per-person cap (default 2 GB) and a household cap (default
  10 GB), both below the spool's free-space floor. A hold that would pass a
  cap is not made; the receipt says "Not kept: the space for failed
  recordings is full" and the owner sees it. Azizam never evicts a held
  recording to make room. Expiry and the person's own discard are the only
  ways out. (Evicting someone's only copy silently is the failure this design
  exists to stop.)
- **Expiry and deletion** use the existing paths: the expiry sweep, the
  person's "Discard" on the request, account erasure and the erasure
  cutoffs. A successful run again deletes the hold.
- **Ownership moves to the final request owner.** The route's cleanup
  deletes the upload before outer handlers run, and the dispatcher may still
  try another engine with the same upload (`proxy.py:5915`). So the parsed
  upload bundle (all file parts in order, plus the allowlisted fields) moves
  to the dispatcher's owner before the route cleanup, and the hold is
  published once, only on the request's terminal failure. The disk
  accounting moves with it. The hold quota is reserved atomically before the
  move. The held directory must be on the spool's device (checked at
  startup; a configured spool on another device disables holds, and the
  receipt says so).
- **Crash safety, honestly scoped.** The hold row is written first (state
  `moving`), then the rename and a directory fsync, then the row becomes
  `held`, after the retention decision is checked again. A startup sweep
  reconciles both paths for `moving` rows. Erasure intents stay until the
  file is unlinked. **A gateway restart in the middle of a run is not
  recovered by this design:** startup removes the spool
  (`gateway/private_tmp.py:219`), and recovering it needs a durable
  accepted-upload manifest written before execution. That is a later,
  separate change, and the page must not promise it.

### 4.4 Run again, for real

"Run again" already exists as a contract (`REQUEST_RETENTION.md` section 11:
a new request, as the person who clicks it, through the normal front door,
with `replay_of`). It cannot run a media request today because the record has
no media. The hold supplies it:

- `POST /gateway/v1/requests/{request_id}/run-again` (and the button on the
  request page, an MCP tool and a CLI command, per the headless-first rule)
  sends the held audio and fields as a new transcription. It answers with the
  transcript, synchronously, as the original route would, and links the two
  receipts.
- **The whole recording runs again; no resume.** Cut after review: kept
  text alone loses timestamps and usage, and matching model names do not
  prove the same execution, so a resumed transcript could silently mix two
  runs. Running again takes about 20 s on the local engine. The hold keeps
  only the audio and the allowlisted fields.
- **The page offers it only when it is true.** The "Try again" action shows
  only while a hold exists and has not expired. Otherwise the page says which
  is the case: "The recording was not kept (household setting)", "…expired
  on Dec 8", or "…your app may still have a copy".
- OpenWhispr and other apps need no change. An app that wants to can read
  `kept_until` from the error and call run-again itself.

### 4.5 Under memory pressure, wait or refuse clearly

- **At admission**, before the multipart peek and the expensive decode: if memory PSI some avg10 is over
  the stop line, answer 503 `low_memory` with `Retry-After`, before the
  client spends time uploading. (A long dictation app that does not retry
  still has its audio; OpenWhispr now keeps 90 days.)
- **During a run**, before each piece: if PSI is over the stop line, pause
  until it falls below the resume line, bounded by the deadline. If the
  deadline comes first, fail with `low_memory` and hold the audio.
- Stop and resume lines are data (`stt.memory_pressure: {stop: 40, resume:
  15}` PSI avg10), defaulting to the host's existing pause rule. The receipt
  records the observed PSI. The errno and the child's signal are kept as
  separate facts: only `ENOMEM`, `MemoryError`, or a child killed by
  `SIGKILL` while PSI was over the stop line read as `low_memory`. `EAGAIN`
  or a signal alone stay what they are (review finding).

### 4.6 Declare the engine's limit

The Nemotron engine fails over 360 s (measured: 360 s returns 200, 420 s
returns 500 "encoder relative position frames exceed maximum"). The record
declares `max_segment_seconds: 360`, and the planner already enforces a
declared maximum (`config.max_segment_declared`). The limit is checked at
the boundary in each mode (chunked, whole file, native streaming,
`stt_chunking.py:1376`), because the measurement was offline WAV only. The target stays 60 s. A
record without the field keeps today's behaviour. This is data, not code
(no engine knowledge in core).

## 5. What I would change about the request

1. **Retry inside the request matters more than the hold.** Most mid-run
   engine failures are transient. Retrying one piece fixes them with no
   person action. The hold is the safety net for the rest.
2. **The client should own its recordings.** Every batch STT service in the
   prior art makes the caller keep the input (section 3). Azizam's hold is a
   short safety net for apps that do not, not an archive. That is why it is
   capped, maker-only and 7 days, and why "your app may still have a copy" is
   part of the page.
3. **Resume is cut.** No service in the prior art does it, review found it
   unsound (text loses timestamps and usage; a model name does not prove the
   same execution), and running the whole recording again takes about 20 s.
4. **"No catch-all" cannot be literal.** A bug can raise anything. The honest
   rule is: no *silent* catch-all, and a CI oracle that keeps known failures
   typed.

## 6. Expect it to work because

- **The audio is already on disk when the failure happens.** Both copies (the
  raw body and the parsed upload) live in `data/stt-spool` for the whole
  request, on the reserved filesystem. Keeping it is a rename on the same
  device plus one row, not a new copy or a new store. So the hold cannot make
  a failing request fail harder or use memory.
- **Retention is solved once already.** The hold is one more kind under
  `retention.decide` and the existing writer, expiry sweep, reader scope and
  erasure, so it inherits their tests and guarantees instead of inventing
  privacy rules.
- **Retrying a piece is safe** because a transcription piece has no side
  effects and the merge is positional (`merge_transcription_payloads`), so a
  retried piece lands in its own slot.
- **The cause proof is mechanical.** Fault injection through the real
  dispatch, with the old catch-all as a mutant, makes "no silent catch-all" a
  test, not a review promise.
- **The fd fix removes the hazard rather than narrowing it.** If no child
  pipe is adopted by the loop, no code path closes a pipe fd twice, on
  either loop.

**Likeliest-wrong assumption:** that the spooled upload is still a complete,
readable file at the moment of failure (not an unlinked temp file whose only
handle closes with the request). Settled by reading the code: the multipart
parser writes each file part to a **named** file in the request workspace
(`tempfile.NamedTemporaryFile(..., dir=workspace, delete=False)`,
`gateway/stt_chunking.py:547`), and `source_path(upload)` returns that path
(`:2002`). Only the raw body copy for fallback (`_ReplayableBody`) is an
unlinked `TemporaryFile`. So the design holds the parsed upload. A test still
fails a run at every stage (probe, decode, piece 1, piece N, merge) and
checks that the held file's hash equals the uploaded file's. A second
assumption, that a retry would have saved this request, holds for the leading
cause in section 2: a retried piece opens its file again, so a stray close of
the old handle does not repeat.

## 7. Test plan

Deterministic, hermetic (no engine, no GPU):

1. **Cause per stage.** A fake engine and fault injection at every stage and
   piece (connect refused, reset, timeout, 500, 400, oversize reply, bad JSON,
   ffmpeg exit 1, ffmpeg killed, spawn `ENOMEM`, `ENOSPC`, an unknown
   exception). Each asserts the cause, stage, piece, receipt fields, error
   body and the person sentence. Mutants: restore either catch-all; swap two
   causes; drop the `piece` field.
2. **Pattern lint** against an untyped catch-all (section 4.1), with the
   catch-all mutant; the fault-injection suite above is the real proof.
3. **Retry.** Piece 3 of 18 fails once with a retryable cause: the request
   succeeds, the text equals the no-fault text, and `progress.retries == 1`. A
   non-retryable cause fails at once. The retry budget per run is enforced.
4. **Hold.** For every "keep" cause: the held file's hash equals the upload's,
   the row's expiry follows the decision, and the maker can run again while
   another person, the owner and a no-person key cannot. For each decision
   refusal (kill switch, forget header, member off, cap full) nothing is
   kept, and the receipt names the reason. Crash between row and rename, and
   after rename, both reconcile at startup.
5. **Run again.** The held audio runs as a new request with `replay_of`,
   through today's authorization, admission and cost checks; another person,
   the owner and a no-person key are refused.
6. **Memory.** PSI over the stop line at admission gives 503 `low_memory` with
   `Retry-After`; a pause during a run resumes; the deadline during a pause
   fails with `low_memory` and holds.
7. **UI.** The request page shows the cause sentence and the "Try again"
   action only when a hold exists; each not-kept reason has its own words.

Live (once, to confirm, after the hermetic suite passes): replay the
recovered 8:47 part through the deployed gateway with the engine stopped
mid-run, and check retry, cause, hold and run-again end to end.

## 8. Decisions for the owner

1. **Default for the failure hold:** on, 7 days, maker-only (my
   recommendation), or off until a member turns it on (the reviewer's).
2. **Caps:** 2 GB per person and 10 GB per household (recommended).

## 9. Build slices

0. **The fd race, and a request that always lets go of its helper.** Settled on
   main (2c8b21e1c) while this design was being built: under uvloop the loop
   gets its own duplicate of each pipe's fd, in an object whose `close()` does
   nothing, and the gateway closes the child's file once. That fix is kept.
   An earlier draft of this slice had a different answer (the loop never
   adopts a pipe: one owner per pipe, `add_reader` and `add_writer`, or
   worker threads); it is not built, because main's fix does the same job
   with less code and is proven live. What this slice adds on top of main's
   fix: `Child.close()` (the request lets go of the pipes whatever a
   descendant does with its end), a start that is cancelled or fails part way
   cleans up from the spawn's own thread, and a started child that loses a
   tie with cancellation is killed and closed, not dropped. Proof: the race
   harness runs as a test on both loops (0 victims in 150 spawns under
   churn; it passes on main's fix), and deterministic tests for each of the
   additions fail on main without them.
1. Causes: the cause module, typed raise sites, receipt fields, error body,
   the pattern lint, fault injection through dispatch, the person sentences. No behaviour change beyond words.
2. Retry one piece.
3. Failure hold, the `failed_upload` kind (own capture and deletion), the ownership move, the sweep, the caps.
4. Run again for STT (API, MCP, CLI, button), whole recording only.
5. Memory admission and pause; the Nemotron limit as data.

Each slice lands with its tests and a non-maker review before the next.
