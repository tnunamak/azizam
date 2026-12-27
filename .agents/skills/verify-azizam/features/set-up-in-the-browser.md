# Set up in the browser

## Sub-features

- A new owner makes an account and is led to the page Engines.
- An engine is found, tested, named and added without a file or a command.
- The first chat gives the engine's answer, and its record opens from there.

## How to get to it (user POV)

Open the address of a new gateway. Create the owner account, choose **Add an engine**, then ask something on the page **Try**.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py set-up-in-the-browser --evidence-dir artifacts/verify-azizam
```

A real browser presses each button. The engine is a stand-in that returns an answer made from the question, so an answer from anywhere else fails.

## Gotchas

The stand-in only says "bad request" to an empty question. The console then asks for a real test, and the walk presses that button. An engine that explains the refusal is ticked without a test.
