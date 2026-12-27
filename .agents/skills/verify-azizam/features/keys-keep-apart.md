# Keys keep apart

## Sub-features

- Missing/invalid keys refuse as documented.
- Two independent fixture apps have distinct activity attribution; the owner sees the right source.
- Revoke one fixture key; the other still works.

## How to get to it (user POV)

In Apps & keys, create the second App, mint its key and test both. Activity filters by App. Revoke the second key.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py keys-keep-apart --evidence-dir artifacts/verify-azizam
```

The harness creates two disposable Apps using the local owner. It matches each tagged request to the corresponding activity row, verifies source-filtered successful request counts, and tests the documented key refusal after revocation.

## Gotchas

No real account/key/authorization setting changes. This qualifies request attribution and per-App activity counts, not billing or token accounting.
