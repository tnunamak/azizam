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

* `input_parts`: when the receipt is opened, from the body (`_forward_litellm_proxy_request`, the Responses outer
  receipt, the route dispatcher, the direct paid route). Reader: `gateway/receipt_telemetry.py`.
* `usage`, plain reply: from the JSON `usage` of a 2xx reply, before any gateway repair.
* `usage`, stream: the outbound body gets `stream_options.include_usage = true` when the client did not set it
  (`with_usage_requested`). `UsageTap` wraps the upstream byte stream, parses whole SSE events, keeps the last usage it
  sees and, when the gateway made the ask, removes what the ask added: the usage-only chunk (empty `choices`), `usage` on
  a chunk with choices, and `"usage": null`. A client that set `include_usage` itself sees every byte. The receipt is
  settled when the wrapped stream ends or closes, before the lifecycle owner finalizes it.
* `/v1/responses`: the outer receipt takes usage from the chat usage the translator saw (not the translated Responses
  usage, which fills gaps with zeros).

## Queries

`recent(input_kind=, model=)` in `gateway/receipt_store.py`, behind `GET /gateway/v1/receipts?input_kind=&model=`
next to the existing `since_s` and `app_profile`. `input_kind` keeps receipts whose `input_parts.counts[kind] > 0`;
`model` matches `requested_model` or `resolved_model`. No schema change: receipts are one JSON column, so rows written
before this change simply have no `input_parts` and never match an `input_kind` filter.

## Likeliest-wrong assumption

That every OpenAI-shaped engine honours `include_usage` and puts usage in a final chunk. Handled both ways: usage on a
chunk with choices is read too, and an engine that never sends it leaves `usage` unset (tested:
`test_an_upstream_that_ignores_the_ask_leaves_usage_unknown_not_zero`). Not proven against any real engine: the tests use
the fake upstream only.

A second change to know: an upstream that sends a usage chunk on its own, though the client did not ask, no longer has
that chunk reach a client that did not ask. That is what OpenAI's contract says a client sees.
