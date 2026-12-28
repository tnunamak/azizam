# Operator guide

Use this guide to run Azizam for yourself, family, friends,
or local apps. The gateway gives clients one endpoint and one key while you
control engines, providers, people, access plans, and spend.

## Start a new gateway

For a new computer, follow [the first-run prerequisites](../FIRST_RUN_SETUP.md#docker-compose-quick-start). For the Docker Compose path, run this inside the cloned repository:

```bash
docker compose up -d
```

Wait for `docker compose ps` to show the gateway as healthy before opening:

```text
http://127.0.0.1:5000/setup/
```

`/setup/` creates or claims the first owner account. Open **Apps & keys** and choose **New app**. Choose who the app acts as (**You** or **A service**); **Create app and key** stays off until you do. To add a key to an existing app, open its menu and choose **Create key** (**Create another key** if the app has a key). Save the runtime key when it appears. It starts with `opk_` and is shown once. Use it in clients, and keep admin keys for administration.

Compose starts:

- `gateway`, the public API and UI on port 5000;
- `litellm`, the managed LiteLLM sidecar for chat-shaped execution.

Compose stores runtime state in the `gateway-data` Docker volume at
`/app/data`, and generated media and the download-link signing key in the
`gateway-cache` volume at `/app/cache`. If you want host files instead of a named volume, follow the
volume example in [First-run setup](../FIRST_RUN_SETUP.md).

## What lives where

The gateway has two main configuration areas.

Bootstrap configuration lives in files, env vars, or Docker secrets. Use it
for listener settings, TLS shape, session signing secrets, initial service
seed input, model directories, and provider secret references. A bootstrap
change can need a restart.

Runtime product state lives in `admin.db` and is edited through the dashboard
and `/admin/api/*`. This includes owners, admins, people, Apps, App keys,
access plans, identity-to-plan mappings, role and model grants, admission
caps, OIDC settings, and the service/provider registry. These changes apply
live unless the UI or API says otherwise.

`proxy_config.yml` may not hold engines or providers: the gateway refuses to
start with a `backends` or `providers` block. The DB/UI service registry is the
source of truth for non-managed services and providers.
The managed LiteLLM substrate is the exception: the gateway owns its endpoint
and protocol fields.

## Add local engines

1. Open **Gateway → Engines** and choose **Add engine**.
2. Choose the server kind and type the address as the gateway sees it.
3. Select **Continue**, then tick the abilities you want.
4. Keep or rename the model names the dialog found.
5. Name the engine and select **Add engine**.

When the gateway runs in Docker and an engine runs on the host, the engine
must listen on an address that the containers can reach. Compose maps
`host.docker.internal` to the host gateway on Linux, for both the `gateway`
container that checks the address and the `litellm` container that sends chat
requests. An engine bound only to host `127.0.0.1`, or a container published
only on `127.0.0.1`, answers "Connection refused" from inside the containers.
See [Connect an engine by where it runs](../FIRST_RUN_SETUP.md#connect-an-engine-by-where-it-runs).

Engine-specific behavior belongs in service data, not gateway code. Use
service records, model mappings, and configured transforms rather than code
branches for an engine.

### Add a workflow engine Azizam starts

Only the owner can do this.

1. Open **Settings → Engine folders**. Type the full path of each folder
   that engines may run from and press **Add folder**. Azizam saves the
   folder's actual location, even if the path you type goes through a
   symbolic link.
   Azizam refuses the whole computer as a folder. Removing a folder stops
   new engines from being saved from it. It does not change an engine you
   already saved. To stop one of those, remove the engine or turn off
   **Computer commands** in Settings.
2. Open **Engines → Add engine** and choose the workflow engine. If you have
   not added a folder yet, the dialog says so and links to **Engine
   folders**. Type the install folder, the one that holds `main.py`. Azizam
   fills in a free port, and you can change it. Azizam looks for Python in
   `.venv` first, then in `venv`, inside that folder. Before you save, a
   preview shows the exact command, the working folder and the port. When a
   value is wrong, the dialog says why next to that field.
3. Turn on **Settings → Computer commands**. Without it Azizam starts no
   engine, and the dialog says so.
4. Saving does not start the engine. Azizam starts it for the first picture,
   video or song, and waits up to two minutes for it to respond to a health
   check. If a program
   already answers on that port, Azizam uses it and starts no second copy.
   Azizam lists which of
   the bundled workflows the engine can run. For a workflow that needs a
   missing node or model file, it lists what is missing. Workflows you add
   yourself are not checked here.
5. Azizam sends each kind of work, such as pictures, video, or sound, to
   one engine. If another engine already handles that work, **Add engine**
   shows which engine will keep it or take it. Azizam saves only after
   you confirm.

### Add a workflow engine that already runs

Use this when Azizam runs in Docker, or when something else starts the engine.
Azizam in a container cannot start a program on the computer around it.

1. Open **Engines → Add engine** and choose the workflow engine.
2. Under **Who starts it?**, choose **It already runs, at an address**.
3. Type the address. Without Docker that is, for example,
   `http://127.0.0.1:8188`. When Azizam runs in Docker, use
   `http://host.docker.internal:8188`, and start ComfyUI with
   `--listen 0.0.0.0`. Then close that port to other computers in your
   firewall: ComfyUI asks for no key.
   [Connect an engine by where it runs](../FIRST_RUN_SETUP.md#connect-an-engine-by-where-it-runs)
   has the firewall rule.
4. Select **Continue**. Azizam reads the engine's nodes and shows what it can do.

The engine must be on the computer that runs Azizam. You cannot add one on
another computer here: for this kind of engine, Azizam does not yet have the
network protection that it uses for other engines on your network. Azizam does
not start or stop an engine added this way.

## Add remote providers

Remote providers are paid or externally hosted backends. They are service
registry records with provider-shaped config.

Open **Gateway → Providers → Add provider** at `/providers/`. Select a
preset or generic endpoint, enter a write-only key or an environment-variable
name, and run **Check provider connection**. Choose models, review prices, set caps, and
select allowed access plans before saving. The page also supports provider
configuration changes and reports enabled state, reachability, key state,
and spend totals.

UI-entered keys are encrypted in `admin.db`; service records contain only
credential references. Environment references leave the value in the gateway
service environment. Neither mode exposes the full key through the admin API.
See [Remote providers: key custody and threat model](../REMOTE_PROVIDERS.md#key-custody-and-threat-model)
for storage, backup, and security limits.

Provider records remain service-registry data (`kind: provider`). Automation
can also use the provider admin API. See [Remote providers](../REMOTE_PROVIDERS.md)
for the current workflow and record fields.

Provider cap and allowed-plan state is implemented by the admin provider API:

| Action | Endpoint |
| --- | --- |
| Create a provider | `POST /admin/api/providers` |
| List providers | `GET /admin/api/providers` |
| Inspect a provider | `GET /admin/api/providers/{provider}` |
| Set or remove provider caps | `PUT` or `DELETE /admin/api/providers/{provider}/caps` |
| Set allowed plans | `PUT /admin/api/providers/{provider}/allowed-plans` |
| Set or remove global caps | `PUT` or `DELETE /admin/api/providers/-/global-caps` |

See [Remote providers](../REMOTE_PROVIDERS.md) for the request model and
ledger behavior.

## Control paid access

Paid remote execution requires all of these facts:

1. The provider is configured and enabled.
2. The provider credential is available from its encrypted secret or referenced environment variable.
3. The requested model or alias names that provider.
4. The caller's access plan allows that provider and model.
5. Spend caps and request estimates permit the call.

The gateway does not fall back from local to paid remote execution on its own.
A paid fallback also needs explicit access-plan permission.

Provider calls reserve spend before dispatch. Settled spend is recorded in the
`provider_spend` ledger. If cost cannot be bounded while a cap applies, the
gateway fails closed before making the provider call.

Use provider-side limits as a second guard when the provider supports them.
For example, set an OpenRouter key credit limit that matches the gateway cap.

## Manage people and access plans

Open **Gateway**, then **People** (`/people/`).

Use the People tab to:

- view accounts;
- change a person's access plan;
- disable or enable access;
- create a password reset link for a built-in account;
- remove a person.

An invite needs an access plan, so create one first. Then use the Invites tab to:

- choose **Invite someone** to create a single-use invite link;
- in that dialog, choose the person's **Access plan**;
- set **Email (optional)** to restrict who can accept it, or tick
  **Allow anyone with the link to create an account and receive an API key**.
  **Create invite link** stays off until you do one of the two;
- choose **Link expires after**: 1 day, 7 days, or 30 days;
- copy a pending invite link again. If it starts with `http://127.0.0.1`,
  replace that part with an address the person can reach;
- revoke a pending invite.

Invite links look like `/invite/#token=...` and password reset links like
`/sign-in/#reset=...`. Links copied from an earlier release that served the app
under `/ui` stop working after the move to `/`. Copy pending invites again and
reissue pending resets, then tell the household that bookmarks to `/ui/...`
pages no longer work: the app is now at the site root, for example `/library/`.

Use the Access plans tab to:

- create and edit plans;
- restrict capabilities, model locations, models, protocols, workflows, and
  engines;
- allow selected remote providers;
- set remote spend limits;
- test access before assigning a plan.

When an invitee accepts a link, the gateway assigns the chosen access plan,
creates a personal App and key, consumes the invitation, and records an audit
event. The new key is shown once.

Disabling a person revokes their keys and browser sessions and disables their
Apps. Enabling the person allows fresh sign-in and new keys, but old revoked
keys stay revoked.

## Manage apps and keys

Members can manage their own app keys at `/apps/` when their account allows
it. Owners can also manage runtime access from the admin surfaces.

Use one App key per app. This keeps rotation and revocation small. App keys
start with `opk_` and authenticate runtime requests.

Admin keys start with `oak_` and belong in admin and recovery paths; keep them out of client apps.

## Back up the gateway

Back up the runtime state directory. In the default local layout, that is
`data/` next to `proxy.py`. In Docker Compose, it is the `gateway-data` volume
mounted at `/app/data`. Also back up the `gateway-cache` volume at `/app/cache`
(generated media and the download-link signing key).

Make a consistent snapshot. Quiesce writes first, or use a SQLite backup method
that includes committed data from the write-ahead log (WAL). Do not copy only a
live `.db` file while a `-wal` file can contain committed data.

At minimum, preserve:

- `admin.db` and `provider-secrets.key` in the same directory, if UI-entered
  provider keys are used; see [key custody](../REMOTE_PROVIDERS.md#key-custody-and-threat-model);
- `admin_session_key`, if the gateway generated one;
- response, receipt, metrics, and media job databases if you need that history;
- generated media and voice data that your deployment uses;
- any external secret store or env file that holds provider keys.

The service-registry export at `GET /admin/api/config/export` is read-only. It
does not restore a gateway. Full provisioning bundles, full restore, and
file-wins reconciliation are deferred. Treat `admin.db` and the runtime data
directory as the backup artifact for the current implementation.

## Upgrade and restart

Before an upgrade, back up the runtime state directory and review the release
notes or diff for changes to config, database state, provider behavior, and UI.
Build and deploy the Python gateway and the web UI together so the static UI
matches the JSON APIs it calls. If a reverse proxy checks gateway health, point
it at `GET /health` (see [Reverse proxy](../REVERSE_PROXY.md)), not `HEAD /admin`
or `HEAD /`.

For Docker Compose deployments, preserve the data volume. Do not remove it with
`docker compose down -v` unless you intentionally want to delete gateway state.
Pull or rebuild the image as required by your deployment, then start the stack
again with the same data volume.

For a running local service managed by systemd, restart the gateway only with
the `scripts/safe-restart` procedure. Use the dry-run mode described there
when you need to see in-flight work. A bare `systemctl --user restart azizam` bypasses that procedure. It can cut
streaming replies and synchronous media calls that are still running. See
[Safe restart](../ops/SAFE_RESTART.md).

After the upgrade, verify `/health`, sign in to the UI, check service/provider
status, and run at least one representative app request with an `opk_...` key.

Some changes do not need a restart, such as People, Apps, access plans,
OIDC settings edited in the dashboard, non-managed service records, provider
enablement, and admission caps. Bootstrap changes such as listener, TLS,
session key, env secrets, or deployment shape can need a restart.

## Troubleshooting

### `/setup/` says an owner already exists

Sign in with the owner account. If you lost the browser session or OIDC is
down, use the recovery admin-key path documented in
[First-run setup](../FIRST_RUN_SETUP.md).

### A client cannot authenticate

Check that the client uses an `opk_...` runtime key. Admin keys are rejected by
runtime client routes.

### A local engine is unreachable

Confirm that the gateway can reach the service base URL. In Docker, use a
host address that the container can reach. Check the service health endpoint
and model mapping.

### When the graphics card is busy

Photo to 3D uses a graphics card pool that runs one job at a time. If a job
already holds the pool, the gateway refuses the new request. It never takes
the pool away from a running job.

If the pool is free but the job needs more free memory than is available,
including the pool's safety reserve, the gateway asks the route once to
release idle models. ComfyUI frees models only when its queue is empty. If
the route freed memory, the gateway checks again.

If memory is still short, another service may be holding it. For example, an
audio server may keep its model loaded if idle unloading is off. In either
case, the retry hint is 30 seconds. It is not an estimate of when the card
will be free.

### A model is blocked

Inspect the caller's access plan. It can restrict capabilities, locations,
models, protocols, workflows, engines, and remote providers.

### A provider is missing its key

Replace the write-only key in Providers, or set the referenced variable in the
gateway service environment and restart through the documented procedure.
Check the saved endpoint and run **Check provider connection**. See
[key custody](../REMOTE_PROVIDERS.md#key-custody-and-threat-model) for encrypted
key storage and environment references.

### A paid request is denied

Check provider enablement, provider key state, allowed plans, request estimate,
daily or monthly caps, and unresolved provider-spend reservations. Unknown cost
can block a capped request.

### Usage says `Not measured yet`

Some monthly usage values are intentionally null until a complete measurement source exists, so this text means unknown usage rather than zero.

### A link or asset is visible without a key

Generated asset URLs can be signed capability URLs. Anyone with the signed URL
can fetch the asset until it expires.

## Further reading

| Task | Guide |
| --- | --- |
| Start and configure an instance | [First-run setup](../FIRST_RUN_SETUP.md), [configuration ownership](../CONFIG_SOURCE_OF_TRUTH.md) |
| Manage accounts | [People and built-in accounts](../PEOPLE_AND_ACCOUNTS.md) |
| Connect providers and clients | [Remote providers](../REMOTE_PROVIDERS.md), [client recipes](../LOCAL_CLIENT_RECIPES.md) |
| Check API and engine boundaries | [Public API support matrix](../SUPPORT_MATRIX.md), [engine knowledge boundary](../design/ENGINE_KNOWLEDGE_BOUNDARY.md) |
| Restart safely | [Safe restart](../ops/SAFE_RESTART.md) |
