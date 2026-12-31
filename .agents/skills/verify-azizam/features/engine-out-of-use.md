# An engine is out of use for a while

## Sub-features

- A request during the pause is told the reason and the planned end.
- Home, Status and Models show the pause.
- Requests work again after the owner ends it.

## How to get to it (user POV)

Make a mode on the page **Engines**, for example for a film evening, and start it with an end time at which it goes back to normal by itself. Without that, people are told no time.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py engine-out-of-use --evidence-dir artifacts/verify-azizam
```

## Gotchas

The owner ends the pause. The walk doesn't wait for the planned end.
