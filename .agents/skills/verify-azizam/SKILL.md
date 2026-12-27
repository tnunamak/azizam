---
name: verify-azizam
description: Drive the actual bare-metal Azizam gateway and its managed local chat sidecar using disposable data and deterministic loopback stand-in engines. Use to verify first setup, answers, records, media, a connected plan, the console in a browser, and restart behavior.
---

**This recipe checks that the main paths work. It does not replace looking at the page that was changed.** So do both: run the journeys, then open what you changed, at phone and desktop size, and compare it with the version before.

## The rule every step follows

The stand-in engine makes content that is unique to the request and records exactly what it received. Each step compares the exact content back with what the engine made, compares what the engine received with what was asked, then looks for the result again in every place a person would look — Home, Library, Activity, its details, Usage, the receipt's address and the download — and compares the value there too. Then it changes, cancels or deletes the thing and looks again in the same places. One helper does the looking (`scripts/look.py`), one sweep judges every page (`scripts/pages.mjs`), and the stand-ins record what they were asked. A claim that cannot fail is not a claim: lists are compared exactly, with no extra entries, and a count nobody reported must stay missing, never become zero.

The planted data is untidy on purpose: work that waits its turn, work at 40 percent, work done, work failed and work whose state nobody reported; long names of several words; large numbers; a count nobody reported beside one that is really 0; a connected plan answered by a local stand-in, with limits, a reading time and a model list whose order is not alphabetical; and a failed transcription with its own reason.

Pages are judged by element, not by page: the value next to its label, measured widths, and at 390px and desktop width no text cut off, only the chosen tab's panel visible, and lists in the order the address behind the page gave. Every page a person can reach gets the one general sweep. A claim answered by a planted browser reply says so in its name.

## Launch and doctor

Use a writable checkout, Python 3.12, uv, and Node/npm. Install the pinned closure per the first-run guide:

```sh
uv venv venv --python 3.12
uv pip install --python venv/bin/python --require-hashes -r tests/requirements-hermetic.lock
PATH="$PWD/venv/bin:$PATH" venv/bin/python -m prisma generate --schema venv/lib/python3.12/site-packages/litellm/proxy/schema.prisma
npm ci --prefix web
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py all --evidence-dir artifacts/verify-azizam
```

`all` runs the independent journeys side by side, each with its own gateway, at most three at once, and ends in under ten minutes on four cores. One journey alone runs by its name. The harness copies the source, also files that you haven't added to Git yet (no .env, data, cache or operator settings), into a fresh disk directory under the checkout's venv directory, creates a fresh HOME, starts local gateway and managed sidecar subprocesses at ephemeral loopback ports, and drives the documented HTTP setup console and admin/API routes. It starts simple local stand-ins, not a real model or provider. Each request has random synthetic content and its own tag. Do not run against a live URL or reuse an existing data directory. There is no network beyond loopback, no real account and no secret; waits are for a state, with a limit, never a fixed sleep.

Four journeys use a real browser: `set-up-in-the-browser`, `work-in-the-browser`, `engine-out-of-use` and `pages-as-a-person-sees-them`. The last one compares every page with `pages-seen.txt`: when you change a page on purpose, keep the new lines (its feature file says how) and commit them with your change. They build the console once for each state of its source, in a copy, which takes about two minutes. The builds stay in `venv/console-builds`; delete that folder when you like. Your own `web/out` isn't touched. They need the browser of Playwright (`npx --prefix web playwright install chromium-headless-shell`). Set `VERIFY_BROWSER` to use another installed Chromium, or `PLAYWRIGHT_BROWSERS_PATH` to where the browsers already are. The other journeys need neither.

## Drive

See [the feature map](features/README.md). Each journey has its own command. Allow one to two minutes per fresh instance, more on a slow host; waits are bounded and the harness reports BLOCKED/FAIL with a nonzero exit. No external account or API is required.

## Evidence & cleanup

A line with `KNOWN` names a fault that the gateway has today. It doesn't make the run red. The mark holds the exact wrong answer, so any other wrong answer is a FAIL. A `NOTE` tells you when the fault is gone; take the mark away then.

Browser journeys keep a picture and the text of each page they judge. Retain the actual printed claim lines, commit and numbered per-journey evidence subdirectories. The harness preserves a bounded redacted subprocess-log tail; that log holds no fixture passwords, tokens or session credentials. The pages of the browser journeys do show the invented question and its answer. It stops only its own subprocess groups and mock listener, removes its own disposable source/data tree, and leaves the chosen evidence directory.

When a user journey changes, change its feature file and its claims in the same commit, and break the journey once to see the claim fail.

## Without using this computer

`gh workflow run walk.yml --ref <branch>` runs all journeys on GitHub (about nine minutes) and keeps the evidence for three days.

## What a green run means

On 27 December 2026 old faults were put back one at a time. The check found 29 of 30 that its builder knew and 5 of 10 that the
builder had never seen. So green means that nothing known came back. It does not mean that a release has no fault. Every
repaired fault brings its own step into this check, in the same change as the repair.
