# Reasoning levels: every local model says which ones it takes

An app that asks a local model to think a little, a lot or not at all gets that level, or the nearest one the model has,
and the receipt says which. It works the same under every name of the model and in every API. Today a level can be
changed or dropped without a word, and it once worked under one name of a model and not under another.

## What is wrong today

- A model from a connected plan lists its levels (`reasoning_efforts`, filled by `gateway/registry_snapshot.py`). A
  local model lists none, so nobody can see them and nothing can check a request against them.
- The engine decides alone. The live chat engine takes four levels: off, low, high, xhigh. Its own table turns
  `minimal` into off, `medium` into high and `max` into xhigh. Azizam's receipt does not say so.
- "Off" is said in two ways: `reasoning_effort: none` and `chat_template_kwargs.enable_thinking: false`.
- A service's adjustments run before the model name's own (`policy_overlay`). A "-fast" name sets `none` there, so an
  adjustment that depends on the level never sees it. That made the fast names think on 2026-12-27.

## The change

1. **One field.** A local model's record may hold `reasoning_efforts`, the same list of words as a plan's model:
   `["none", "low", "high", "xhigh"]`. It is data, checked against the words of `registry/defaults/reasoning.schema.json`
   plus `max`, and edited where the model's other settings are: on the engine's page, or in the record. A name with `base_model_id` uses its base model's list;
   `current` uses the list of the model that is loaded, and settles nothing when two records of that model disagree. Declare only levels the engine tells apart, and at least one
   besides `none`. The resolved target (`ResolvedRequestTarget`, `gateway/alias_policy.py`) carries the base record's
   list, so no later step has to find the record again from a rewritten model name. A plan's or a paid provider's record
   may hold the same field; the resolver leaves it out there, because only a local model's level is ever settled.
2. **One place.** A request's adjustments run in two phases: the ordinary ones (the service's, the model's, the name's),
   then the final ones, in order. For a model with the field, settling the level is the first final adjustment. So it
   sees what the name asked for, and everything that uses the level comes after it. One function builds the list of
   adjustments for a target; `_prepare_resolved_openai_request` and the background-removal helper both call it. The
   pipeline itself does not change.
   Two older translations turn a level into a token limit by the `reasoning` settings. `reasoning-effort` runs too early
   and removes the level, so saving a model that has the field together with it is refused, with the adjustment to use
   instead. `reasoning-effort-final-chat` runs in the final phase; for a model with the field it keeps the settled level
   and adds the limit (`max` gets the limit of `xhigh`).
3. **The rule** (`settled_effort` in `gateway/reasoning_efforts.py`), only for a model with the field:
   - No level asked: nothing is added; the model's own default counts.
   - A level the model has: it stays.
   - Another known level: the nearest one in the order none, minimal, low, medium, high, xhigh, max. Two equally near:
     the higher one, because less thinking than asked costs right answers. Never `none` unless off was asked.
   - Off, for a model that cannot be off: its lowest level, and the receipt says so.
   - A word that is no level: 400, naming the levels the model has.
   - The level is read and written where the API keeps it: `reasoning_effort`, or `reasoning.effort` in a request that
     goes to the engine as a Responses request.
4. **Off is `reasoning_effort: none`** inside the gateway. `enable_thinking: false` at the door means the same. When a
   request says both off and a level, off wins, as the live engine does now. An Anthropic or Ollama request with
   thinking off is translated to `minimal` today; the gateway already notes that it meant off, and that note makes it
   `none` for a model that has `none`. When off wins, a contrary `enable_thinking: true` is set to false as well.
   A backup step for which the owner set a level uses that level, whatever the app asked, off included. That is the rule
   for backup steps today; it stays.
5. **What a level sends** stays adjustments, as data. An adjustment may say `"phase": "final"`, which built-in ones
   already can: it runs after the level is settled. The thinking limits per level and the engine's off switch go there.
   They run after settling because they stand behind it in the list.
   New chat engines start with `reasoning-effort-final-chat`. Without a list the engine gets the limit and never the
   level, because some engines answer a level their model does not take with an error. The list comes from the server
   where it reports one: a `reasoning_levels` row in `registry/engine_definitions.json` says which answer to read and
   where the levels stand in it, and the check fills them in for a server with one model. Everywhere else the owner
   ticks them. Engines added earlier are not changed.
   Open: a server that reports levels per model, and only to a POST with the model's name, is not read. The check sends
   nothing but GETs and empty POSTs.
6. **What people see.** The model list shows the levels. The receipt has the level asked and the level used, and so do
   two response headers, when they differ, at every API. In a model's own list of routes, only the route that answers
   says it: when the last one fails too, neither names a level. The Models page offers exactly these levels for a backup step.

## Known gap

`current` as one entry of a model's own `routes` list is asked through LiteLLM, and on that way back the gateway no
longer knows that an Anthropic or Ollama app said "off" or that the owner set the step's level. The level itself still
arrives and is settled. A list of backup models does not have this gap: it calls the gateway again with its step noted.

## What does not change

- A model without the field: no new step runs for it.
- Connected plans and paid providers keep their own rule (a level they do not list is refused, a ceiling only lowers).
  Raising a level there would spend someone's money or plan.
- The two paths to a local model stay two.

## Expect it to work because

- **One place is enough:** `_prepare_resolved_openai_request` has three callers: the direct path, the LiteLLM path and
  `model_routes`. Anthropic and Ollama requests become chat requests before it. A Responses request can arrive here
  unchanged, which is why the rule names both places for the level.
- **Twice is safe:** a request may pass the gateway again on its way back from LiteLLM. A settled level is one the model
  has, so it settles to itself, and the adjustments only fill what is absent. A token limit from the first pass stays.
- **The level arrives:** PR #30 makes LiteLLM keep `reasoning_effort` for local models.
- **Likeliest wrong assumption:** that every request for a loaded model finds the right record. `current` resolves to
  whatever is loaded, and the second pass sees the engine's model name, not the app's. The first test is this one.

## Proof

1. For every live record without the field: the bytes the engine receives, before and after, are equal. The live service
   records, without secrets, are the cases.
2. With the field, against a stand-in engine that saves what it gets: every level, no level and `banana`, by every name
   (the model's own, `current`, `default`, their fast names, a list name), over Chat, Responses, Anthropic and Ollama,
   whole and streamed. Every name must give the same bytes for the same level.
3. Requests that say both: off with a level, on with `none`, and off with a backup step that has its own level.
4. After the release, once on the live engine: the prompt's first line per level and name, by its token count and by
   whether it thinks.

## Cost and undo

A change of level makes this engine read the whole chat again, because the level is the first line of its prompt (3.6 s
for 20,000 tokens, 6.7 s for 26,000). Settling reduces that: two words for one level no longer look like a change.
Undo is removing the field from the record.

## Not decided here

Whether plans and paid providers should also give the nearest lower level instead of a refusal. It would be the same
function with a "never higher" switch.
