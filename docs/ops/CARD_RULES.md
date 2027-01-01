# The check before work starts on a graphics card

One check decides whether an engine may start work on a graphics card, whichever way the work comes in. The code is
`gateway/card_rules.py`; its plan comes from the service records (`gateway/card_plan.py`).

The owner's setting `resource_admission` → `card_rules.enabled` gives it authority. It is **off** by default: then the check only
watches. It works out what it would decide, records it, and changes nothing.

## The rule

1. A request to an engine that is already at work joins it, unless its kind of job takes more than the work under way.
2. Any other request needs room: what its engine must still take, beside what every other engine at work there may still take,
   must fit in the free memory. An engine that has its memory already needs no more, so it passes.
3. Without room, idle engines are asked to give their memory back: only when that is enough, and as few as possible.
4. Otherwise the request waits its turn for a bounded time, then gets one clear answer. A caller with another way to do the
   work, such as a decision with a backup model, gets that answer at once and unloads nothing.

An engine is held from its first request until its last answer ends. An engine that answers before its work ends (its protocol
file names a queue in `card_use`) is held until that queue is empty. While an engine is held, nothing in the gateway unloads it.

A job is held from before its submit until its end, so a job that is refused has sent nothing. A whole recording is held as one
piece of work, although it is sent in parts. A long spoken answer that is sent in several requests is held request by request.

## Switching it on and off

| `card_rules` | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | the check decides; off, it only watches |
| `engines` | none | a list of services: the check decides for these only, and watches the others. Without it, it decides for every engine |
| `wait_s` | `120` | the longest time that a request waits; an unload that has begun may add up to 30 seconds |
| `job_wait_s` | `1800` | the longest time that a job waits |

1. Read the record first (below). Every engine on the card needs a card and an amount, or it stays unknown.
2. `GET /admin/api/config/sections/resource_admission` shows the section and its revision.
3. `PATCH /admin/api/config/changes` with an owner key switches it on. `?dry_run=1` shows the change and saves nothing.

```json
{"items": [{"section": "resource_admission", "pointer": "/card_rules/enabled", "op": "set", "value": true}],
 "if_match": {"resource_admission": "<revision>"}, "note": "The card check decides"}
```

Start with the engine whose requests fail for lack of memory: set `/card_rules/engines` to its service in the same change. Its
requests then wait, or ask idle engines to leave, while every other engine works as before.

To undo it, send the same with `false`, or `POST /admin/api/config/changes/{change_id}/revert` with the same `if_match`. Both need
the revision of that moment, apply at once and need no restart. Requests that wait at that moment go on as if there was no check.

## What a caller sees while it is on

- **Room:** nothing changes.
- **No room now:** the request waits. A job says that it waits for the graphics card. A caller that leaves, or a job that is
  cancelled, gives up its place.
- **No room in time:** `503`, code `resource_unavailable`, with `Retry-After`. Nothing was sent to the engine.
- **More than the card has:** the same code at once, without `Retry-After`, as waiting does not help.
- **A decision with a backup model** goes to the backup at once. It does not unload anything, so a decision model that a picture
  put out stays out until the card has room for it.

## What a record must state

| Field | Meaning |
| --- | --- |
| `resources.gpu.devices` | the cards the engine uses, for example `[0]` |
| `resources.vram_gb_estimate` | the most memory it holds, in GiB; a pool's `resource_capacity.max_claim_bytes` counts too |
| `resources.job_vram_gb` | optional: what one kind of job takes, in GiB, by its workflow, for example `{"my-song-workflow": 7}`. Every other job and request counts with the amount above |
| `residency.unload` | how to free its memory, for an engine that may be asked to leave |

Choose the amounts so that the engines which must stay loaded fit beside the largest one: for each card, the largest amount plus
the amounts of the always-warm engines should stay below its memory. If they do not fit, every large job asks the warm engines
to leave.

A record that states no card is not checked. A record that states a card and no amount is *unknown*: its work passes as before,
and other engines cannot prove that they have room beside it while it works. Nothing is guessed. The report lists both.

## Reading the record

```
./venv/bin/python -m gateway.card_report
```

It opens the ledger read-only (`AZIZAM_ARBITRATION_DB`, else `data/arbitration.db`). Counts are written every 30 seconds and kept
for 30 days. They hold engine names, amounts and times; nothing about a request or a person.

- `engines` shows each engine's stated need beside `peak_mb`, the most it was seen to hold. Use the peak to fill in a record.
- `not_covered` lists services with the reason.
- `decisions` counts outcomes by day. With authority: `passed`, `joined`, `made_room` (idle engines
  in `asked` gave way), `waited`, `sent_elsewhere`, `refused`, `cancelled`. While it watches: `would_pass`, `would_ask`,
  `would_wait`, `would_send_elsewhere`, `would_refuse`. `why` says the reason, and `max_short_mb` how much was missing.
- `waits` lists the requests that were held up, or would have been, by the UTC hour. `beside` names the engines at work on the
  card, each with the MB its work stated, so a song and a picture of one engine are two rows; `all` is work that stated nothing,
  `ended` is work that had just finished.

## Every way in

Checked in the code on 2026-12-23. "Hook" is the send hook of `gateway/engine_egress.py`, which every HTTP client of the gateway
goes through (`tests/test_engine_egress_choke_point.py` fails for one that does not).

| Way in | Where the check is | Notes |
| --- | --- | --- |
| Pictures, edits, videos, music and sound effects on the graph engine | hook, at the engine's submit path | the engine answers at once, so its own queue says when it is done |
| The graph engine's own `/prompt` and `/api/prompt`, through the gateway | hook, same path | the same engine and the same queue |
| 3D and other posted-file jobs | hook | their pool limit (`MESH_LEASES`) stays as an extra limit |
| Transcription, translation | hook | |
| Live transcription | `count_request`, as it has a socket of its own | |
| Speech | hook | |
| Decisions | hook | |
| Realtime sessions relayed to a service | around the websocket in `proxy.py` | held for the whole session |
| Chat, completions, embeddings, rerank through the gateway's own hop | hook | on another card they are in another line |
| Raw passthrough to an engine | hook | a job-style engine other than the graph engine is held only until it answers |
| Starting, switching or swapping an engine | around `_ensure_target` | a start takes memory too |

Not covered, and why:

- **A model the model router calls at its own address** (a record without `gateway_lifecycle`). That request never passes the
  gateway's client. The report lists such a service when it is on a card. Setting `gateway_lifecycle` brings it back.
- **A record that states no card, or no amount.** See above.
- **An amount over several cards.** The record does not say how much goes on each, so it counts as unknown.
- **Programs outside the gateway**, including somebody who uses an engine's own page. Their memory is seen in the free figure, but
  they may take more at any moment.
- **An engine that takes more than its record states.**
- **A card that the driver library cannot read** (not NVIDIA, or per-process memory not reported). Work passes, as unknown.
- **After a gateway restart**, an engine without its own queue that still works on a request from before. Its memory is seen, but
  what it may still take is not. A job that the gateway resumes is held again.
- **A job whose end is not known**, for example when the connection to an engine without its own queue broke. The gateway lets go
  of the engine, which may still work. Its memory is seen.
- **An engine that gives its memory back by itself.** For up to 5 seconds the check may still count that memory as held.

Work that is under way when the check is switched on is counted, as the check also counts while it watches.
