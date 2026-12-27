# A connected plan

A person connects a plan they already pay for, and its models, limits and counts are read truly: in the provider's own order, with the reading time, and with a count nobody reported shown as missing rather than zero.

## Sub-features

- Before connecting, the plan is listed by its long name, and a limit nobody has read yet is missing, not zero.
- Connecting finishes, and the models are exactly the provider's list in the provider's order — not alphabetical, no hidden model, no duplicate, no extra entry.
- A request through the plan gets the exact answer the provider made for that request, and the provider received the exact question that was asked.
- The limits are read exactly from the provider's answer: percent used and window length for each window.
- The counts are read exactly: requests, tokens sent and tokens received, with large numbers kept whole. A cache count the provider never reported stays absent, never zero.
- After disconnecting, the models stay listed but say they are unavailable, and asking again is refused.

## How to get to it (user POV)

Open **Providers**, connect the plan, then ask one of its models from an app. Read the limits and counts on the Providers page.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py a-connected-plan --evidence-dir artifacts/verify-azizam
```

No real provider or account: the plan kind is data the journey writes into its scratch directory, pointing at a local stand-in that speaks TLS on loopback with a throwaway certificate only this gateway is told to trust. The stand-in records exactly what it received and makes each answer unique to its request. There is no network beyond loopback.

## Gotchas and limits

The stand-in cannot take a shipped plan's name, so it connects under its own long name; the sign-in, model list, limits and counts follow the same paths a shipped plan uses. Limits are read from the provider's answer, so they appear only after a request through the plan.
