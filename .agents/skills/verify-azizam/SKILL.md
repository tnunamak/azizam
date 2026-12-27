---
name: verify-azizam
description: Drive the actual bare-metal Azizam gateway and its managed local chat sidecar using disposable data and a deterministic loopback OpenAI-compatible engine. Use to verify first setup, answers, records, the console in a browser, and restart behavior.
---

**This recipe checks that the main paths work. It does not replace looking at the page that was changed.** So do both: run the journeys, then open what you changed, at phone and desktop size, and compare it with the version before.

## Launch and doctor

Use a writable checkout, Python 3.12, uv, and Node/npm. Install the pinned closure per the first-run guide:

```sh
uv venv venv --python 3.12
uv pip install --python venv/bin/python --require-hashes -r tests/requirements-hermetic.lock
PATH="$PWD/venv/bin:$PATH" venv/bin/python -m prisma generate --schema venv/lib/python3.12/site-packages/litellm/proxy/schema.prisma
npm ci --prefix web
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py all --evidence-dir artifacts/verify-azizam
```

The harness copies the source, also files that you haven't added to Git yet (no .env, data, cache or operator settings), into a fresh disk directory under the checkout's venv directory, creates a fresh HOME, starts local gateway and managed sidecar subprocesses at ephemeral loopback ports, and drives the documented HTTP setup console and admin/API routes. It starts a simple local HTTP stand-in, not a real model or provider. Each request has a random synthetic question and its own tag. Do not run against a live URL or reuse an existing data directory. 

Three journeys use a real browser: `set-up-in-the-browser`, `work-in-the-browser` and `engine-out-of-use`. They build the console once for each state of its source, in a copy, which takes about two minutes. The builds stay in `venv/console-builds`; delete that folder when you like. Your own `web/out` isn't touched. They need the browser of Playwright (`npx --prefix web playwright install chromium-headless-shell`). Set `VERIFY_BROWSER` to use another installed Chromium. The other journeys need neither.

## Drive

See [the feature map](features/README.md). Each journey has its own command. Allow one to two minutes per fresh instance, more on a slow host; waits are bounded and the harness reports BLOCKED/FAIL with a nonzero exit. No external account or API is required.

## Evidence & cleanup

A line with `KNOWN` names a fault that the gateway has today. It doesn't make the run red. The mark holds the exact wrong answer, so any other wrong answer is a FAIL. A `NOTE` tells you when the fault is gone; take the mark away then.

Browser journeys keep a picture and the text of each page they judge. Retain the actual printed claim lines, commit and numbered per-journey evidence subdirectories. The harness preserves a bounded redacted subprocess-log tail; that log holds no fixture passwords, tokens or session credentials. The pages of the browser journeys do show the invented question and its answer. It stops only its own subprocess groups and mock listener, removes its own disposable source/data tree, and leaves the chosen evidence directory.

When a user journey changes, change its feature file and its claims in the same commit, and break the journey once to see the claim fail.
