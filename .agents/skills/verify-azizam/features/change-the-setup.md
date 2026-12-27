# Change the setup

The owner adds, renames, switches off and removes engines, and closes a workflow, while a program goes on working.

## Sub-features

- An address can be tried first: one that answers, and one where nobody is. Trying adds nothing.
- A second engine answers beside the first one, and both are in the list of models.
- A save from a page that somebody else has changed in the meantime is refused with a reason, and changes nothing.
- A renamed model answers under its new name; the old name is unknown and gone from the list.
- An engine that is switched off isn't offered and says why it doesn't answer; the other one goes on. Switched on, it answers again.
- A closed workflow says that it is closed, and nothing reaches the engine. Opened, it works again.
- A removed engine is gone, the other one works, and the finished requests stay in Activity.

## How to get to it (user POV)

Console: Engines, Models and Workflows.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py change-the-setup --evidence-dir artifacts/verify-azizam
```

The journey sends what the console sends, with the version of the page that the owner looked at.

## Gotchas and limits

A change to a chat engine counts once the chat sidecar has started again. `start.sh` sees the change and does that by itself, a few seconds later; the journey does it by hand, so it doesn't prove that `start.sh` notices. How the pages look is outside this journey.
