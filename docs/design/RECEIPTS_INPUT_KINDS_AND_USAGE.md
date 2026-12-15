# Receipts: input kinds and token usage

## What the owner sees

A chat receipt now says what the request carried (how many text, picture, audio, video and file parts, with the size of
inline pictures) and how many tokens the engine counted. One call finds "requests with pictures to model X in the last
14 days":

    GET /gateway/v1/receipts?input_kind=image&model=X&since_s=1209600

## Expect it to work because

The gateway already holds the parsed JSON body when it routes a request, so counting content parts by their declared
`type` is a pure read that needs no engine knowledge. OpenAI's part types and `usage` object are the contract every
client and LiteLLM/Langfuse use. Usage is read from the reply by shape only.

Root cause of the missing usage (settled by red tests before the build): local chat never read usage at all. Both
`test_plain_receipt_carries_the_upstream_usage` and the stream test failed with `usage` null while the fake upstream sent
totals. Paid-provider and plan routes already filled `usage` (they ask for `include_usage` and read the body); that is
the 12 of 200. So "the gateway does not ask on streams" was only half of it: the plain path dropped usage too.

## Field shapes

`input_parts` (new receipt field, client-visible like `usage`; `None` when the route does not read parts):

    {"counts": {"text": 2, "image": 1},               # only kinds present; kinds: text image audio video file other
     "media": [{"kind": "image", "bytes": 48213, "width": 640, "height": 480}]}   # inline data only, at most 16

Never content, never a URL. A remote image URL counts as an image and adds no `media` entry. `other` counts part types
outside the closed vocabulary. `accepted_inputs` is unchanged: it holds workflow wire-field names.

`usage` is OpenAI's shape, ints only, unknown keys dropped:

    {"prompt_tokens", "completion_tokens", "total_tokens",
     "prompt_tokens_details": {"cached_tokens", "audio_tokens", "image_tokens"},
     "completion_tokens_details": {"reasoning_tokens", "audio_tokens", "image_tokens"}}

Responses and Messages names (`input_tokens`, `output_tokens`, `cache_read_input_tokens`) are read into the same shape.
No usage reported, or only zeros: `usage` stays unset. Unknown is never zero.

Paid-provider and plan routes keep their existing `{input_tokens, output_tokens, ...}` usage; the plan token totals read
that shape. The two shapes differ by route until those writers move to the OpenAI shape.

## Where each is captured

* `input_parts`: when the receipt is opened, from the client's own body (route dispatcher, Responses outer receipt,
  chat forwarder, direct paid route); a routed request counts once. Media entries stop being read at 16.
* `usage` is the engine's word, read at the inner hop (`_forward_internal_litellm_local_upstream`), which talks to the
  engine directly. Plain: the JSON `usage`. Stream: `UsageTap` passes the bytes through and keeps the last usage seen. The
  hop finds the waiting receipt by the gateway request id LiteLLM forwards (`receipt_telemetry.expect_engine_usage` /
  `report_engine_usage`); a Responses request's chat hop also reports to the Responses receipt. The LiteLLM reply is
  never read for usage: with `include_usage` LiteLLM writes its own last chunk, and for a silent engine it estimates
  (measured with the pinned 1.86.2: 8 and 2 for an engine that sent none). If the engine reported nothing, `usage` is
  unset.
* The stream ask: a streamed chat (`/v1/chat/completions` only) gets `stream_options.include_usage = true` when the client set no `include_usage`
  (`_with_usage_ask`), only on a route edge that runs on the local executor (`route_step(...).kind == "local"`, surface
  chat; plan and paid edges and every Responses request keep their own handling) or, off the route path, only for a model
  that resolves to a local group. It is added before the service-record transforms run, so a service whose `drop-params`
  names `stream_options` removes it and nothing is hidden. The outer reply is hidden only when the ask was sent:
  non-zero `usage` is removed from every chunk and a chunk left with no choices, or only empty deltas and no finish
  reason, is dropped. Null or all-zero usage on a chunk with choices (LiteLLM stamps zeros on text-completion chunks of an
  unasked stream) passes byte for byte. A client that asked itself gets every byte.
* The engine hop reports each total the moment its tap reads it, not when the stream closes, so the receipt holds it
  before the outer stream settles and stores the receipt.

## Queries

`recent(input_kind=, model=)` in `gateway/receipt_store.py`, behind `GET /gateway/v1/receipts?input_kind=&model=`
next to the existing `since_s` and `app_profile`. `input_kind` keeps receipts whose `input_parts.counts[kind] > 0`;
`model` matches `requested_model` or `resolved_model`. No schema change: receipts are one JSON column, so rows written
before this change simply have no `input_parts` and never match an `input_kind` filter.

## Likeliest-wrong assumption

That every OpenAI-shaped engine honours `include_usage`. An engine that does not leaves `usage` unset (tested at the
engine hop). `tests/test_receipt_usage_through_litellm.py` drives the real pinned LiteLLM in process against a fake
engine (reports usage / silent, chat and completions streams) and compares the client's stream with a run without the
ask. Not proven against a real engine, and not through the gateway's full outer hop with a running LiteLLM proxy.

Known: a client that did not ask for usage no longer sees an upstream usage chunk it did not ask for (OpenAI's contract).

## Known gaps

* A LiteLLM-side alias for a local deployment does not match `_configured_litellm_local_model_target`, so a stream to
  it gets no ask and its receipt has no usage (unless the engine sends totals unasked: the engine hop records those).
* `/v1/completions` is never asked: with no `stream_options` LiteLLM stamps all-zero usage on every chunk and with the
  ask it does not, so asking would change the app's bytes. Its receipt has usage only when the engine sends it unasked.
