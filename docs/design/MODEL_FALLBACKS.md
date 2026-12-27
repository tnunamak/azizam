# Backup models: one name, an ordered list of chat models

An app asks for one model name. When the first model behind that name cannot answer, Azizam asks the next one, in the
order the owner chose, and says which model answered. Example: a local model first, then a model from a connected plan,
then a model from another plan.

Status: design. Owner of the code: `gateway/model_fallbacks.py`.

## What the owner sets

A chat name in `model_aliases.chat.stable` points to one target today. It may also be a list of two to six steps:

```yaml
model_aliases:
  chat:
    stable:
      assistant:
        - current
        - model: claude-sonnet-5-6
          max_plan_use_percent: 80
        - model: gpt-6-luna
          reasoning_effort: max
```

A step is a chat model name, or an object:

| Field | Meaning |
| --- | --- |
| `model` | Any name `/v1/chat/completions` accepts, except another list. |
| `reasoning_effort` | The effort for this step. It replaces what the app asked, because one app setting cannot fit every model. |
| `max_plan_use_percent` | Skip this step when the connected plan behind it has used more than this share of any current limit. It keeps the rest for the owner's own work. It reads the plan's last known use, so it is a brake, not a hard cap: requests at the same moment can pass it together, and a plan with no reading yet is asked. |
| `cache_life_seconds` | How long a conversation stays with this step after its last request. An hour where it is absent; 0 goes back to step 1 at the next message. A short time never ends a turn: that waits an hour. |

| `move_on_after_seconds` | 0.1 to 600. Ask the next model when this one has not begun to answer by then. For a stream that is the first piece of the answer; for a reply in one piece it is the whole reply, so leave room for a long one. The last model has no next one, so its limit is not used. Absent: the model's normal time limit. |

Speech names already take a list, so the shape is not new. The list is the owner's setting (admin.db, config API, one
home). An OpenAI-name pattern may point to such a name.

**Names stay separate.** A name with a list is a new promise: "somebody answers". An app that asks for `current` still
gets the local model or an error. No list is made or changed by the gateway itself, so private local chat never goes to
a cloud model unless the owner wrote that step and the app asks for that name.

This is different from [model routes](../REMOTE_PROVIDERS.md): routes are several ways to reach the
*same* model. A step may itself be a model with routes; the routes are tried inside the step.

## What one request does

1. Take the steps in order. A new conversation starts at step 1. A conversation another step answered stays there (see
   [Staying with a model](#staying-with-a-model)).
2. Run the step through the same handler as a direct request for that model. Sign-in, access plans, spending limits,
   transforms, receipts and error shapes are the ones that model already has.
3. If the step answers, return it. If it fails in a way the table allows, go to the next step.
4. If no step answers, return the **first** step's error, with the shortest `Retry-After` any step gave.

### When it moves on

| First step's result | Next |
| --- | --- |
| Engine off, paused, stopped, not reachable, not loaded | move on |
| Its model is gone or not set up (`model_not_found`, `model_not_deployed`, `alias_not_configured`, …) | move on |
| Plan or provider is out of allowance, busy or signed out; 429; 5xx; 529; time-out | move on |
| The stream ends or reports an error before the first piece of the answer | move on |
| 400-class: the request itself is wrong | return it |
| 401 or 403: this app or person may not use the model | return it |
| The app hung up (499) | stop |
| An error inside a stream, before the first piece | read like the same error with a status |
| The request continues something kept by one provider (`previous_response_id`, encrypted reasoning, a provider's file id) | return the first result, whatever it is |
| A refusal written by the model | it is an answer |

For the second and later steps every failure except a hang-up moves on: a later model may not take pictures, or this
many tokens, or this app may not use it. Those are reasons to skip it, not the app's mistake. Access is never widened: an
app reaches a step only if its own access plan reaches that model. A paid provider after step 1 also needs "paid
fallback" in the access plan, as routes do. The place in the list counts, not when the step is asked: a conversation
that stays with a paid step 2 still needs the right, and step 1 never does.

**Nothing runs twice.** A chat request makes text and tool *calls*; the app runs the tools. Azizam sends the next step
only when no part of the answer has reached the app. After the first text or tool-call piece is sent, a failure is the
failure of that stream. Two models' output is never joined.

### Staying with a model

A plan counts text it still has in its prompt cache at about a tenth of new text. When a long conversation moves to
another model, the new model reads all of it as new; when it moves back, so does the first one. So a conversation is
kept with the step that answered it, in memory, per caller and list name:

| Next request of the conversation | Starts at |
| --- | --- |
| Continues a turn (a tool result) | the step that answered, also when its plan passed `max_plan_use_percent` meanwhile |
| A new message, within an hour (or the step's `cache_life_seconds`) | the step that answered |
| A new message, and an earlier step is a local model that nobody saw fail for 10 minutes | that local model: going back costs nothing |
| After that time without a request, or after the app shortened the conversation to less than half | step 1: the cache is gone |
| Carries something only the last model can continue | the step that answered |

When the kept step fails, the list is asked from step 1. The receipt and `x-azizam-fallback` say `conversation_kept` for
steps that were not asked. A conversation is known by `prompt_cache_key`, or by its start up to the first user message.
A gateway restart forgets the places; the next request then starts at step 1.

An hour is the cache life of a Claude plan. ChatGPT plans promise 30 minutes; staying a little longer costs nothing there,
because the other model would have to read everything too.

**Held start of a stream.** To see an error that comes right after "200 OK", Azizam holds the events that carry no
answer (role, created, ping) until the first real piece, an error or 20 seconds, whichever is first. After 20
seconds they are sent and the step is final.

**Time.** A stopped engine is known at once, so moving on costs milliseconds. A step that accepts the request and then
says nothing uses its normal time limit, unless its step has `move_on_after_seconds`. Then the step is stopped like a
request whose app hung up, the reason is `deadline_exceeded`, and the next one is asked. A request that only one model
can continue is never cut short.

A paid provider may charge for a request that was cut short, so one question can then cost twice. For a decision, the
cut-short request stays in the spending records as "needs reconciliation" under the same request id; the receipt shows
the cost of the answer only and names the model that was left.

## Decision names

A decision name (`model_aliases.decisions.stable`) has always taken a list of decision engines. It may now also hold a
provider's decision model and a time limit per entry, so each owner chooses the order, for example the graphics card,
then the processor, then a provider:

```yaml
model_aliases:
  decisions:
    stable:
      decide:
        - model: on-the-card
          move_on_after_seconds: 2
        - on-the-processor
        - some-provider/decision-model
```

- A list that holds only engine ids works as before: the decision runtime walks it and shares one time limit.
- Any other list is walked one request at a time (`decision_routing.ask_in_order`), by the same rule as a chat list. An
  engine whose start takes longer than its limit goes on starting, so a later request finds it ready.
- A provider's model after step 1 needs "paid fallback" in the access plan. Without it the step is passed over.
- `x-azizam-fallback` and the receipt say which entries did not answer and why.

## What the app and the owner see

- `model` in the reply is the model that answered.
- `x-azizam-model`: the step that answered. `x-azizam-fallback`: `current->claude-sonnet-5-6 (backend_unavailable)`.
  Both are absent for a name without a list, except the existing uses of the second. A model the caller's access plan
  does not reach is written "another model"; the receipt has every name.
- Each step keeps its own receipt, marked with the asked name, the step number and why the earlier ones did not answer,
  so Activity reads "asked for assistant; current was off; claude-sonnet-5-6 answered".
- `/v1/models` lists the name. It is available when any step is; its context window is the smallest known one. A
  model from a plan states no size there, so a request that fills the window can still be too long for that step; the
  refusal is then the answer. It says which models are behind it.
- **Models → Backup models** (owner): make a name, pick models from the list, order them, set effort and the plan limit,
  and check each step with a small tool-call request before an app depends on it. Under each list: how many answers each
  model gave in the last 7 days, counted from the receipts (`GET /admin/api/activity/backup-models`, owner only).

An app that has its own retry or fallback list should use one of the two layers, not both. Point the app at the name and
leave its own list empty; otherwise each app retry walks the whole list again.

## Decisions and what they were weighed against

| Decision | Instead of | Why |
| --- | --- | --- |
| In the gateway | Each app's own list | Apps differ in triggers and most cannot see why a model is down; one list serves every app and one page shows it. |
| A new name | Automatic backup for existing names | Different models differ in privacy, cost and quality. The app must opt in by name. |
| Stay with the model that answered while its cache is warm | Start at step 1 every time (the first version) | Starting over is cheap in time but not in plan use: with two plans, each move makes a plan read the whole conversation as new text. |
| Go back to a local model early, after 10 quiet minutes | Stay on the plan for as long as the conversation goes on | Local answers cost no plan, and a new message is a clean point to change. The wait keeps an engine that comes and goes from pulling conversations back and forth. |
| Return the first error if all fail | Return the last | The first step is what the owner cares about; "plan limit reached" from step 3 would send them to the wrong place. A first step whose stream only stopped is told as a 502 error, never as an empty answer. |
| Fields a model cannot take are refused by that step | Drop them silently | The step's normal rules already say what is dropped and list it. |
| No joining of a broken stream | Continue from the text so far | Tool-call pieces and reasoning cannot be continued by another model. |
| Per-step effort | One effort for all | Efforts have different names and meaning per model. |

Not in this version: moving on for "too many tokens" at step 1, choosing by price or
speed, lists for pictures or video. The list shape leaves room for each.

## How it is built

- `gateway/stable_aliases.py`: a chat list is valid with two to six steps; each step's `model` is not itself a list,
  directly or through another name; unknown fields and unknown efforts are refused at save. `fallback_steps(cfg, name)`
  gives the steps, after the OpenAI patterns.
- `gateway/model_fallbacks.py`: the table above as data, the hold of a stream's start, and `answer(request, steps, handler,
  surface)`. It knows no engine and no provider.
- `proxy.py`: the chat, completions, Responses, Messages and Ollama chat entry points call `answer` when the asked name
  has a list. A step is a copy of the request with the model (and effort) replaced and its own request state; the state
  of the step that answers is copied back. The internal hop from Messages or Ollama to chat carries a concrete
  model, so a list is walked once, at the edge.
- Receipts read the asked name and step from a context variable, like the run tag.

## Expect it to work because

- **Every step is a request that works today.** The list only picks the name and calls the same handler, so tool calls,
  streaming and access are the parts already in use. Nothing new translates between models.
- **The likeliest wrong assumption was that a failure can be seen before anything is sent.** The chat handlers wait for
  the engine's or plan's status line before they make a response, and LiteLLM errors arrive as a status. Plans that
  start a stream first are covered by the held start.
- **The second was that plan models take an agent's tool requests.** A tool call was asked of a Claude plan model and of
  a ChatGPT plan model at `max` effort through the running gateway: both returned a correct call, in 1.4 s and 2.4 s.
- **Foreign history** (a conversation begun by another model) uses plain messages, tool calls and tool results. Each
  route already drops or refuses reasoning it cannot verify. This is the part to prove with a real mixed conversation.

## Tests

One table test per row of "when it moves on", per entry point; a stream that fails before and after its first piece;
access that is narrower than the list; paid step without paid fallback; all steps fail; hang-up during step 1; plan above
its limit and a limit that has since reset; a list inside a list refused; the name in `/v1/models`; receipts of both
steps. Then live: a list whose first step is a switched-off service, then one whose first two are.
