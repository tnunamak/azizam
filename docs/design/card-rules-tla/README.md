# The card rule, model-checked

`CardRules.tla` is a small model of `gateway/card_rules.py`: who may start work on one graphics card, who waits, and who is
asked to give memory back. It holds the parts where the order of events matters. Amounts are small whole numbers.

Run one file (no Java needed):

```
npx -y everystate@0.4.2 -config CardRules.cfg CardRules.tla
```

What is checked:

- `NoShortage`: the engines that work never need more memory than the card has.
- `WorkIsHeld`: an engine that works has a holding, also after a restart.
- `NoGhost`: a request that is gone holds no place and no holding.
- `NeverUnloadedAtWork`: no engine is unloaded while it works.
- `WaitEnds` (in `CardRules-waits-end.cfg`): a request that waits gets an answer.

| File | What it shows | Result |
| --- | --- | --- |
| `CardRules.cfg` | the rule as built, four requests | passes, 7,485,946 states |
| `CardRules-waits-end.cfg` | every wait ends, two requests | passes, 49,765 states |
| `CardRules-waits-end-one-engine.cfg` | the same for a large and a small job of one engine | passes, 100,072 states |
| `CardRules-broken-small-join.cfg` | a large job joining a holding that was granted for a small one | breaks `NoShortage` |
| `CardRules-broken-reading-order.cfg` | reading free memory before the processes | breaks `NoShortage` |
| `CardRules-broken-ended-uncounted.cfg` | forgetting an engine that worked during a reading | breaks `NoShortage` |
| `CardRules-broken-carried-join.cfg` | joining work that was never checked, after a restart or a switch-on | breaks `NoShortage` |
| `CardRules-broken-unload-unseen.cfg` | an unload during a reading that the reading does not learn of | breaks `NoShortage` |
| `CardRules-broken-restart.cfg` | not counting an engine's own queue as work after a restart | breaks `WorkIsHeld` |
| `CardRules-broken-held-asked.cfg` | asking an engine that has a holding for its memory | breaks `NeverUnloadedAtWork` |

Each broken file must fail. If one passes, the model no longer looks at that mistake.

Not in the model: an engine that empties itself in the 2 ms a reading takes, programs outside the gateway, and an engine that
takes more than its record states. `tests/test_card_rules.py` checks the code against the same cases.
