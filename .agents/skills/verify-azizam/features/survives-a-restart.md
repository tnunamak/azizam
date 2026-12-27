# Survives a restart

## Sub-features

- Old key reaches the same engine after restart.
- The same owner and App remain; the engine record and earlier request remain.

## How to get to it (user POV)

Stop a bare local gateway with Ctrl-C and start it again with its same persistent data. Use the old runtime key and read Activity.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py survives-a-restart --evidence-dir artifacts/verify-azizam
```

The harness stops only the two local processes it started, uses the same disposable state folder, and confirms the previous request still appears after a new successful response.

## Gotchas

This does not restart an installed systemd service, exercise an upgrade or test abrupt power loss.
