# Local decisions

`POST /v1/systemone` and `POST /typesafe/v1/systemone` accept the TypeSafe
System One request contract: `model`, `state`, and a map of typed `questions`.
Choice returns an option and its distribution. Score returns the expected
level (0 through the final level index), legend, distribution and confidence.
Noul returns P(yes). Questions are evaluated independently against shared state.

Use `decide` for the default local model, `decide-quality` for the larger local
model with a free fallback to `decide`, or `jev-*` for the default local alias.
`jev-latest` and `jev-preview` are listed (they are the `names:` of the `jev-*`
pattern in `model_aliases.decisions.openai`); any other `jev-*` name also works.
They run the local `decide` engine, not TypeSafe's hosted model of the same
name. A provider-qualified `typesafe/*` name selects the configured paid TypeSafe
provider. Unprefixed `jev-*` names stay local; an unavailable local engine does
not trigger a paid fallback.

Access is decided on the engine slot a name reaches (`decider-2b`, `decider-4b`),
the same way chat decides it on the model: a plan or category that names the slot
covers `decide`, `jev-*`, the slot's own name and its pinned model name
(`decider-2b-v11`). A plan may also list an alias such as `decide`, which then
covers requests made through that name only.

The official TypeSafe SDK uses `TYPESAFE_BASE_URL=http://HOST/typesafe` and the
gateway App key as `TYPESAFE_API_KEY`. `GET /typesafe/v1/models` returns TypeSafe's
`models` array. Root `/v1/models` retains OpenAI's `object: list, data` contract.
Authenticated decision models and capabilities are filtered by access-plan
protocol, intent, model, backend and capability-tag rules. Restricted existing plans need an
explicit `typesafe` protocol and `decision.systemone` intent grant.

`POST /v1/decisions` returns an OpenAI-shaped 501 with code
`decisions_backend_unavailable`. The route forwards the original JSON request bytes when an enabled OpenAI
provider declares the `decisions` capability. It uses paid admission and
receipts, without a local translator.

## Engine deployment

Install the separate engine environment and the unit examples in
`docs/ops/decider.service` and `docs/ops/decider-quality.service`. Those examples
use deployment-specific model and llama-server paths; adjust them before use.
Do not enable the on-demand units at boot. The gateway's systemd lifecycle driver
starts the selected unit when a request arrives. Both units default to CPU and
exit after 600 seconds idle. The quality engine is opt-in.

The deployment variables are `LLAMA_SERVER`, `DECIDER_MODEL`, `DECIDER_MODEL_ID` (required: the engine has no built-in model name; both example units set it),
`DECIDER_PORT`, `DECIDER_LLAMA_PORT`, `DECIDER_THREADS`, `DECIDER_CTX`,
`DECIDER_PLACEMENT=cpu|cuda:N`, `DECIDER_RESIDENCY=resident|on_demand`,
`DECIDER_CACHE_RAM`, `DECIDER_IDLE_EXIT_S`, and `DECIDER_STARTUP_TIMEOUT_S`.
`DECIDER_CACHE_RAM` limits the main memory that the engine uses for old prompts, in MiB (default 256; 0 keeps none).
Placement and residency are configuration inputs. CUDA startup failure falls
back to the same model on CPU. The default listener pairs are 8023/8024 and
8025/8026; keep those independent from other engine listeners.

The gateway has bootstrap service rows in `proxy_config.yml`. After the service
registry has imported its seeds, the registry remains authoritative. Existing
instances need the two decision service records added through the admin service
API/UI, with systemd lifecycle units and `/health` checks. Do not modify an
existing database through this lane. No database schema migration is required.

Set service models to `decider-2b-v11` and `decider-4b-v2.1` and capabilities to
`decisions`. The alias engine specs identify those service IDs and upstream
models. Placement metadata must agree with the unit's configuration; runtime
`engine` is learned from health and response headers, never inferred from a
requested placement. Cold services report placement as unknown until observed.

## Any System One server

A model that comes with its own System One server can be a decision engine too.
`engines/systemone_front.py` starts that server when it is needed and stands in
front of it. `docs/ops/systemone-front.service` is an example unit.

The server must listen on 127.0.0.1, answer `GET /health` with
`{"status": "ok", "model": NAME}`, and answer `POST /v1/systemone`.

- One request runs at a time. `--max-concurrent` (5) is how many may run or
  wait; the next one gets a 529 and may try again.
- `--min-free-gpu-mib` is the memory the card must have free. With less, the
  front ends with an error and the next engine of the name answers. Keep
  `Type=notify` in the unit: without it the gateway waits for a front that has
  already ended, up to its share of the time.
- `--idle-exit-s` (600) is how long it stays without a request.
- `--placement` is `cpu` or `cuda:N`, counted as `nvidia-smi` does. There is no
  second try on the processor.
- `--request-timeout-s` (15) is the longest time for one request.

A 3D job that needs room, or a picture that ran out of card memory, can ask an
idle engine for its memory. For that, the service record names the card in
`resources.gpu.devices` and an operation in `residency.unload`; the operation is
`POST /unload`. The picture engine's own record must name its card in
`resources.gpu.devices` too. A front that is answering refuses with a 409.

## Receipts and limits

Response headers include `x-azizam-request-id`, `x-azizam-backend`,
`x-azizam-remote`, `x-azizam-cost-usd`, and the observed `x-azizam-engine`.
Local cost is zero. When a list asked a paid model first and another model
answered, the headers and the receipt give the cost of the whole request:
`x-azizam-remote` is `1`, `x-azizam-provider` names the provider that charges, and
the cost is `unknown` while its bill is open. Receipt views expose the question count, actual CPU/GPU
engine, latency, requested model, resolved model, and local cost without state
or question text. The App owns the persisted receipt. Failures also get receipts.

The local routing deadline is the first engine's configured `timeout`, or 15
seconds, across lifecycle startup and free fallback attempts. An engine that
does not start leaves an equal share of that time to each engine after it. Starting/unavailable engines return 529 with Retry-After;
the TypeSafe SDK can retry. Invalid requests return 422 before dispatch.
The model context is configured to 4096 tokens; engine tokenization must reject
an oversized prompt before inference. Local discovery advertises at most 4096
state tokens as an upper bound; question and rubric overhead reduce the usable
state budget within that context. A wider context requires an explicit operator
configuration change. There is no streaming or packed dependent-row
mode in the gateway contract.

System One validation failures use TypeSafe's `detail` array with `loc`, `msg`
and `type`. Nullable instructions and Noul descriptions follow the pinned
official OpenAPI schema in `tests/fixtures/typesafe_openapi.json`. Score accepts
one to ten rubric levels locally. OpenAI Decisions retains its own error shape.

The gateway propagates its remaining deadline to the engine. Lock admission,
prefix preparation and every scoring row share that budget. Client disconnects
cancel dispatch and close active upstream requests; expired work stops before
another row starts. Engine deadline failures produce retryable 529 responses
through the gateway.

Startup rejects occupied child ports and verifies the listener's owned PID and
model identity. Health becomes unhealthy when the owned llama-server child exits,
and the wrapper exits with failure so the configured service restart policy can
recover it. Operator-requested graceful shutdown exits successfully.

## Paid provider deployment

Set `TYPESAFE_API_KEY` in the gateway process environment or deployment secret
store. Registry records contain the variable name, never its value. Add the
TypeSafe service through the admin service API/UI; the registry is authoritative:

```yaml
id: typesafe
kind: provider
enabled: true
capabilities: [typesafe-systemone]
config:
  provider_id: typesafe
  provider_type: paid-remote
  base_url: https://api.typesafe.ai
  api_key_env: TYPESAFE_API_KEY
  concurrency_limit: 2
  models:
    - model_group: typesafe/jev-latest
      upstream_model: jev-latest
      max_state_tokens: 8192       # optional, an example: use the limit the provider states
      release_date: "2026-01-31"   # optional, an example: YYYY-MM-DD
```

A model shows the input limit and release date that its record states, from the
provider's own documentation. Without them the listing has no `max_state_tokens`
and an empty `release_date`, which the TypeSafe shape requires as a field.
`PUT /admin/api/providers/{id}/models` accepts both; a body that does not name
them keeps the stored values, and `null` removes them.

Add the operator's current contracted token rates to the record's `price`
configuration before granting a capped plan. The provider module rejects unknown
estimates when any App, provider or global cap requires a bound. Grant the App
access plan the TypeSafe protocol, `decision.systemone` intent, applicable model,
backend and capability tags, plus `remote.providers: [typesafe]`. Set its
per-request, daily and monthly caps through the access plan and Providers admin
controls. Paid calls require an App credential; delegated or legacy credentials
cannot authorize them.

`GET /typesafe/v1/models` includes permitted configured TypeSafe model records.
Discovery reads registry metadata and key availability without calling vendors.
Actual settlement uses the provider hook's reported or computed final cost;
missing final cost stays unknown. Unknown paid cost appears as `unknown` in the
response header and `null` in the receipt, and its reservation remains held.
Ambiguous failures and cancellation also retain reservations because they do
not establish that billing stopped. Spending limits count such an open charge
as described in [Unknown provider charges](PROVIDER_RECONCILIATION.md). It does
not use up the provider's concurrency limit.

### A hosted step inside a decision list

A decision list may ask a provider between two engines of this computer. The
list walks on when an engine is still starting, and the start goes on meanwhile:

```yaml
model_aliases:
  decisions:
    stable:
      decide-balanced:
        - {model: <gpu engine>, move_on_after_seconds: 1.2}
        - {model: <provider>/<model>, move_on_after_seconds: 2}
        - <cpu engine>
```

A step at a provider is asked only for an App whose access plan lists that
provider and allows paid fallback. Without them the list goes on to the next
step. Lists work at `/v1/systemone` and `/typesafe/v1/systemone`, not at
`/v1/decisions`.

If the provider must handle every request in a certain way, for example keep
nothing, put the fields it documents for that in the record's `request_fields`:

```yaml
config:
  protocol: typesafe-systemone
  request_fields: {provider: {zdr: true, data_collection: deny}}   # an example: use the provider's own fields
  price: {models: {<provider>/<model>: {input_usd_per_million_tokens: "0", output_usd_per_million_tokens: "0"}}}
  spend_caps_usd: {daily: 0, monthly: 0}
```

The gateway adds these fields to every request to that provider, after what the
App sent, so no App can change them. It cannot check that the provider keeps its
promise. Because other routes do not add the fields, such a provider may have
`typesafe-systemone` as its only protocol and capability; the save is refused
otherwise, and the other routes refuse the provider.

With a limit of $0 only a model passes whose own entry under `price.models`
states an input and an output price of exactly 0, and no other kind of price. If
such a request ends without an answer, or the answer names no cost, it is settled
at $0. If the provider reports a charge for it, that charge counts, and the limit
stops the next request. A cost that cannot be read waits for the owner.

A second record for the same provider needs a `provider_id` of its own; the save
is refused otherwise. It can use the stored key of the first: name the same
`api_key_secret_id` in the service record, as the owner. Removing one of them on
the Providers page keeps the key while the other names it. Removing a record as a
plain service (`DELETE /admin/api/operator/services/{id}`) never deletes the key.

For OpenAI forwarding, add an enabled `openai` provider record with an
OpenAI-compatible protocol and the explicit `decisions` capability, and set its
configured key environment variable. The Decisions schema has no local cost
bound: opaque requests with any spend cap fail closed before dispatch. Explicitly
permitted uncapped requests can forward and settle a reported final cost. Do
not infer Decisions support from a chat provider alone. Without the configured
capability, `/v1/decisions` remains 501.

No schema migration is required. The paid provider module creates its spend
ledger beside the admin database. After configuring records and environment,
restart the gateway only with `scripts/safe-restart`; this lane does not deploy
or restart live services.
