# A second person

The owner invites somebody. That person signs in, gets a key and an app of their own, and works beside the owner without seeing the owner's requests. They forget the password, go on leave, come back, and are removed in the end.

## Sub-features

- An invitation names the email and the plan, works once and brings a first key.
- Own apps, own keys and an own list of requests. A request of somebody else is not found. The owner's pages stay closed.
- A wrong password is refused. A link from the owner sets a new one, once, and the keys go on working.
- On leave: no key and no sign-in work, and the owner's go on. Back again: the apps are still there, and a new key works.
- Gone: no key, no sign-in, no name in the list.

## How to get to it (user POV)

People and the invitation page in the console; Apps and Activity as the invited person; the sign-in page.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py a-second-person --evidence-dir artifacts/verify-azizam
```

## Gotchas and limits

- Uses the addresses that the pages use, each person with their own cookies. It doesn't open the pages.
- Sign-in with another service needs an account there. Sign-in rules and plans with limits: no journey yet.
