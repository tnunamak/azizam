# First start and first answer

## Sub-features

- Fresh owner, runtime app key and local engine through documented setup routes.
- Correct per-question answer, engine upstream alias and public model name.

## How to get to it (user POV)

Open the setup console, create a local owner, mint a runtime key, register an engine and send a chat request from a client.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py first-start-and-first-answer --evidence-dir artifacts/verify-azizam
```

A local HTTP server returns a deterministic answer derived from each random fixture question. Inspect the actual public response, the upstream request received by the stand-in, and the authenticated model listing.

## Gotchas

The sidecar uses the gateway-generated config. The local engine is not a real model, and the server-rendered console does not test browser rendering.
