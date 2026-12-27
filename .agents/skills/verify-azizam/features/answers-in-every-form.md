# Answers in every form

A program can send a request to the real local gateway and get back the
engine's whole answer in its own protocol. A deterministic stand-in emits
synthetic text, token counts, output-limit endings, function calls, refusal,
reasoning and deliberately incomplete streams.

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
All claims are attempted after setup. A red claim shows what was
expected and what came. All texts are invented.

This is HTTP and synthetic-engine evidence, not SDK interoperability, model
quality, hosted tools, billing, media, or a live service. Stateful stored
Responses and all vendor-specific optional fields are not covered here.
