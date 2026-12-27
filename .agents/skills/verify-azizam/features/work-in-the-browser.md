# Work in the browser

## Sub-features

- Home shows unfinished work with its reason and the next step.
- The Library shows a finished video with its remarks and details.
- Activity names each request and each change that the owner made.
- Every page of the console opens without missing values and fits a phone.
- Try waits through a short outage and shows a finished picture.
- Try tells why a video failed and if another try can help.

## How to get to it (user POV)

Use the console for a few days, then open **Home**, **Library**, **Activity** and **Try**.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py work-in-the-browser --evidence-dir artifacts/verify-azizam
```

`add_work.py` writes finished and failed work into the throwaway gateway's own store, through the gateway's own code. The changes of the owner go through the real admin routes. For the picture and the failed videos, the browser gets a planted reply from the engine side.

## Gotchas

No picture or video engine runs. The walk proves what the console does with a reply, not that an engine sends it. Each part goes on after a red claim, so read all red claims.
