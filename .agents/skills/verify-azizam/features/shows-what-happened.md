# Shows what happened

## Sub-features

- The activity row matches the tagged app, public model, LiteLLM backend and the engine's exact 3 input / 5 output / 8 total tokens.
- The same request, looked for everywhere a person would look, agrees: Activity, Usage, the receipt by its link (the app's address and the person's) and the app's request list and detail all name the same model, app, counts, and the cost of a free local request — local, with no charge recorded, never a charge nobody recorded.
- A rejected engine request returns an error and is recorded as failed.
- Synthetic message contents and app key are absent from activity and process logs.

## How to get to it (user POV)

Open Activity after a request. Read its outcome, model, source and usage. The technical backend is the execution substrate, not always the registered engine's friendly name.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py shows-what-happened --evidence-dir artifacts/verify-azizam
```

The HTTP engine is registered with gateway_lifecycle=true, the documented local-hop path that transmits engine-reported usage to the outer receipt. The harness supplies a fresh internal service key like start.sh. It independently checks the actual upstream model and request received by the stub, exact receipt token amounts, one failure and absence of synthetic question/key values.

## Gotchas

The direct sidecar route without gateway_lifecycle returned client usage but an intentionally unknown receipt amount; see docs/guides/ADD_HTTP_ENGINE_AS_DATA.md. Do not treat unknown as zero or claim amounts from a direct path. The activity receipt reports the LiteLLM backend, not the friendly logical service label; the actual engine identity is separately checked at the local HTTP boundary. This is not a broad privacy or real provider billing audit.
