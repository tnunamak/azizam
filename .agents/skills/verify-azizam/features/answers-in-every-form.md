# Answers in every form

A program can send a request to the real local gateway and get back the
engine's whole answer in its own protocol. A deterministic stand-in makes
content that is unique to each request and records exactly what it
received: synthetic text, token counts, output-limit endings, function
calls, refusal, reasoning and deliberately incomplete streams.

Run:
```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py answers-in-every-form --evidence-dir artifacts/verify-azizam
```

Claims include plain and streamed text and aliases for Chat Completions,
Responses, Anthropic Messages and Ollama chat/generate; terminal framing,
usage, output limits and upstream errors; multi-turn context and system
instructions; one and two function calls including an empty argument object;
a returned tool result; structured output, reasoning and refusal; and a
truncated upstream stream that does not falsely signal a successful answer.
An answer that only mentions the words for thinking, in any form, whole or
streamed, arrives whole and uncut; a leading thinking block is taken out
of the answer and named as reasoning in both forms. Messages and Ollama
callers opt in to see the thinking. An answer cut by the length limit
inside a tool call keeps the words already written and the complete first
call, and the end is named as the limit. A second Responses turn that
names the first answer by its item number reaches the engine word for
word, and an unknown item number is refused by name with nothing sent to
the engine. The list of models holds exactly the models this gateway
offers, no extra entry. One answer is then looked for in Activity, Usage,
the receipt's address and the app's request list, and every place must
name the same model, app, counts and cost.
All claims are attempted after setup. A red claim shows what was
expected and what came. All texts are invented. The engine gets every
request exactly once, also when it fails, hangs up or breaks off.

## Known limit on whole answers

An app can still receive a partial answer as complete if the engine returns
a whole JSON reply with a null finish reason. Keep the five `unfinished-whole`
checks. The walk sends that null and sees `stop`, `end_turn` or `completed`.

The gateway requires a finish reason on a whole chat choice in
`gateway/engine_protocol/public_shape.py`. On routes through the router,
the pinned library's `convert_dict_to_response.py` uses `finish_details`
or `stop` when the reason is null. Its `Choices` constructor in `types/utils.py`
also defaults a null reason to `stop`. This loses the distinction before
the public chat route and its translators read the answer. The local
lifecycle hop can see the original JSON, but direct deployments send the
router straight to the engine (`gateway/litellm_substrate.py`). A check
on that hop alone would miss those deployments. Rejecting `stop` at the
public route would reject complete replies too.

This is HTTP and synthetic-engine evidence, not SDK interoperability, model
quality, hosted tools, billing, media, or a live service. Hosted tools and
vendor-specific optional fields are not covered here.
