# First-Run Setup

The first-run contract is web-first. A new self-hoster should be able to:

1. Start the gateway with near-zero `.env`.
2. Open `/setup/` in a browser.
3. Claim or create the first local owner.
4. Let the app seed sane defaults, then create the first App and its `opk_...`
   runtime key in **Apps & keys**.
5. Manage the service/provider registry, OIDC, users, Apps, Profiles, keys,
   limits, and service availability from the web app (`/settings/`,
   `/people/`, `/apps/`, `/engines/`, `/providers/`).

`/setup/` is intentionally small. It does not configure backends, edit OIDC, or
create policy abstractions, and it does not create keys. It only answers:
"Can this browser administer the gateway?" The first `opk_...` key comes from
**Apps & keys**.

The server-rendered operator setup console (the old `/setup?operator=1`) is at
`/setup/console`. The setup forms post to `/setup/claim`, `/setup/local-owner`,
`/setup/local-login` and `/setup/first-app`.

## Docker Compose Quick Start

The fastest path for a self-hosted deployment. Install Git, curl, Docker
Engine and the Compose plugin. Check `docker info` and `docker compose version`
before continuing. The first build needs internet access and free disk space.

```bash
git clone https://github.com/tnunamak/azizam.git
cd azizam
docker compose up -d
```

If you already cloned the repository, skip the clone and enter the existing
folder. Run the Compose command again there.

Wait until `docker compose ps` shows the gateway as healthy.

Then open `http://127.0.0.1:5000/setup/` to claim the first owner account.
Then create an app and its runtime key in **Apps & keys**. No `.env` file is
required.

Docker Compose starts two containers:

- `gateway`, the public API and admin UI on port 5000;
- `litellm`, the managed LiteLLM sidecar that executes chat-shaped requests.

`AZIZAM_LITELLM_BASE_URL` is the URL of that sidecar as seen by the
gateway container. Compose defaults to `http://litellm:4000` when the variable
is unset; a value in `.env` can override it. Do not use this
variable for Ollama, llama.cpp, vLLM, or another user engine.
Add user engines in Gateway → Engines instead.

Compose publishes the gateway as `127.0.0.1:${AZIZAM_PORT-5000}:5000`
and starts from the tracked `proxy_config.yml`. That file is the startup file of
a fresh install, and it holds only startup keys:

- `proxy.host: 127.0.0.1`, so bare Python stays local by default;
- `admin.oidc.cookie.secure: false`, so localhost HTTP setup clients can store
  the browser admin session cookie;
- no sign-in provider and no engine records. Engines, aliases and every other
  setting live in the admin database and are added in the web app.

Compose overrides only the container listener with
`python3 -m uvicorn proxy:server_app --host 0.0.0.0 --port 5000`, then publishes that
container port only on host loopback.

`cookie.secure: false` is only for localhost HTTP first-run. Before exposing
the gateway over HTTPS, set `admin.oidc.cookie.secure: true` in
`proxy_config.yml`, then run `docker compose up -d --build`. The image copies that
file in at build time, and no environment variable overrides this setting.
Then publish the gateway behind TLS.

On Linux, Compose also maps `host.docker.internal` to `host-gateway` for the
`gateway` and `litellm` containers. Docker Desktop (Mac, Windows) provides that name itself.
The engine must still listen on an address reachable from the container. If a local engine only binds to `127.0.0.1` on the host, either
start it on `0.0.0.0` for local setup or use another host address the container
can reach. Binding to `0.0.0.0` exposes the engine to your whole network; restrict
its port with your firewall so only the `gateway` and `litellm` containers can reach it;
chat calls leave from `litellm`.

To override the port, store paths, or session key, copy `.env.example` to
`.env` and uncomment the relevant lines before starting:

```bash
cp .env.example .env   # then edit as needed
docker compose up -d
```

Persistent state (SQLite databases, session keys) is stored in the
`gateway-data` Docker volume, which maps to `/app/data` inside the container.
Generated media and the download-link signing key are in the `gateway-cache`
volume, which maps to `/app/cache`.
Store paths can be overridden via env vars (`AZIZAM_ADMIN_DB`,
`AZIZAM_RESPONSES_DB`, `AZIZAM_METRICS_DB`, `AZIZAM_RECEIPTS_DB`,
`AZIZAM_MEDIA_JOBS_DB`) — see `.env.example` for the full list.
To use a host directory instead of the `gateway-data` volume, change
`gateway-data:/app/data` to `./data:/app/data` in `docker-compose.yml`, in both
places: the `gateway` service and the `litellm` service. Chat reads a settings
file that the gateway writes there, so with only one of them changed chat does
not start. Leave the other volume lines as they are.

The LiteLLM sidecar image is pinned to the same LiteLLM version used by the
Python dependency lock: `ghcr.io/berriai/litellm:1.86.2` at digest
`sha256:cae1ac3492d6d0bea69c26f4485381624e073eb753f3534ae7703a4204a4ce6b`.
The gateway Docker image, native quickstart, and CI install Python packages
from the existing `tests/requirements-hermetic.lock` with hash verification.
That reviewed closure includes test tooling; no package versions are upgraded
for first-run. The Docker installer is uv 0.12.21, pinned by image digest.

## Bare-metal install (no Docker)

Use this path when you cannot or do not want to run Docker. The steps were
written for one Linux computer with GNU coreutils. Other systems are not
tested here.

Install these first:

- **uv**, a Python installer. See the
  [uv installation guide](https://docs.astral.sh/uv/getting-started/installation/).
  `start.sh` uses uv to create a Python 3.12 environment, so uv must be able
  to find or download Python 3.12.
- **Node.js 22** with `npm`. The Docker build uses Node 22.
- **sha256sum** and **timeout**. `start.sh` calls both. Check them with
  `command -v sha256sum timeout`.
- **Git** and **curl**, used to get the code and check the gateway below.

Then follow these steps. Each step has one command or one action.

1. Get the code and enter its folder:

   ```bash
   git clone https://github.com/tnunamak/azizam.git
   cd azizam
   ```

2. Build the web interface. Pages such as `/setup/` come from this build.
   Without it, those pages answer `503`.

   ```bash
   npm --prefix web ci
   npm --prefix web run build
   ```

3. Start the gateway. Leave this terminal open:

   ```bash
   AZIZAM_REQUIREMENTS_FILE=tests/requirements-hermetic.lock \
   AZIZAM_REQUIREMENTS_HASHES=true \
   ./start.sh
   ```

   The first start creates `venv/` and installs the pinned Python packages.
   This can take several minutes. `start.sh` also starts the LiteLLM chat
   sidecar on `127.0.0.1:4011`.

   The tracked `proxy_config.yml` makes the gateway listen only on this
   computer, and only this computer may claim the owner account. To claim it
   from another machine, add that machine's network to
   `auth.setup_allowed_cidrs` (or set `AZIZAM_SETUP_ALLOWED_CIDRS`) before the
   first start.

4. Check that the gateway answers. In a second terminal:

   ```bash
   curl -i http://127.0.0.1:5000/health
   ```

   The first line of the reply should be `HTTP/1.1 200 OK`.

5. Create the owner account. Open `http://127.0.0.1:5000/setup/`. In
   **Email or username**, enter an email address. Then enter a password, and
   the password again.

6. Add an engine. Go to [Connect an engine by where it runs](#connect-an-engine-by-where-it-runs).

To stop the gateway, press Ctrl+C in the terminal that runs `start.sh`.
To restart after a config change, press Ctrl+C and run the `start.sh` command again. If you run the gateway as a systemd user unit named `azizam` (see `azizam.service`), use `scripts/safe-restart`; it needs an admin key.
See [docs/ops/SAFE_RESTART.md](ops/SAFE_RESTART.md). Do not restart the systemd unit with a plain `systemctl` command.

## First answer with Ollama

For a computer without a chat engine, use the [Ollama Linux installation guide](https://docs.ollama.com/linux) and its [local quickstart](https://docs.ollama.com/quickstart).
The quickstart uses `gemma4:e2b`: allow about 7.2 GB for the model download,
plus room for Ollama itself. Ollama recommends 8 GB of available graphics
memory; with less, it can use system RAM, but may be slower. Follow the
local quickstart until the model answers in Ollama itself.

In Azizam, choose **Server with its own model list**. If Azizam runs in Docker
on the same computer, the address is `http://host.docker.internal:11434`;
without Docker it is `http://127.0.0.1:11434`. Before connecting, follow the
matching listener and firewall instructions [below](#connect-an-engine-by-where-it-runs).
The **Continue** step should find the downloaded model. Keep its name, finish
adding the engine, and then try asking a question on **Home**.

## First picture with ComfyUI

Install ComfyUI on the same computer using its [system requirements and installation guide](https://docs.comfy.org/installation/system_requirements).
The [first image tutorial](https://docs.comfy.org/get_started/first_generation)
shows how to place a checkpoint in the model folder and make a picture in
ComfyUI itself. That checks ComfyUI, not whether Azizam's bundled workflows
support that checkpoint. Consult [the operator guide](guides/OPERATOR.md#add-a-workflow-engine-that-already-runs)
for the Azizam connection: choose **Workflow image engine** and **It already runs, at an address**.
For same-computer Docker, the address is `http://host.docker.internal:8188`;
without Docker it is `http://127.0.0.1:8188`. Follow the operator guide's
listener and firewall requirements. Azizam lists the workflows it can run
and identifies missing nodes or models. Once Images is available on Home,
choose **Images**, describe a picture and press **Make**.

## Connect an engine by where it runs

The address you type in **Add engine** is the address the **gateway** uses.
It is not the address your browser uses. Find where the gateway runs and where
the engine runs. Then use the matching section below. For an engine that the
Add engine dialog does not list, see
[Add an HTTP engine as data](guides/ADD_HTTP_ENGINE_AS_DATA.md).

Two settings matter:

- **Address:** the URL the gateway calls. Keep `/v1` for OpenAI-compatible
  servers such as llama.cpp, vLLM and LM Studio. Leave `/v1` off for Ollama.
- **Listener:** the network address the engine accepts connections on. An
  engine that listens only on `127.0.0.1` accepts calls from its own computer
  only. On Linux, a Docker container cannot reach it. Docker Desktop is the
  exception, as the Compose section below explains.

### Engine on the same computer, gateway running bare metal

- Address: `http://127.0.0.1:8080/v1`. For Ollama, use `http://127.0.0.1:11434`.
- Listener: the default loopback listener is fine.
- Reachability check, run on the same computer:

  ```bash
  curl -i http://127.0.0.1:8080/v1/models
  ```

  Any HTTP status, including `401`, means the engine answered. "Connection
  refused" means nothing listens on that port.

### Engine on the same computer, gateway in Docker Compose

Inside the gateway container, `127.0.0.1` means the container itself. Use the
name `host.docker.internal` instead.

- Address: `http://host.docker.internal:8080/v1`. For Ollama, use
  `http://host.docker.internal:11434`. Compose maps this name on Linux, in
  both the container that checks the address and the one that sends chat.
  Docker Desktop provides it too.
- Listener: start the engine so it accepts connections on all interfaces, not
  only loopback. Examples: llama.cpp `llama-server --host 0.0.0.0 --port 8080`,
  vLLM `--host 0.0.0.0`, ComfyUI `--listen 0.0.0.0`, LM Studio **Serve on Local Network**, Ollama
  `OLLAMA_HOST=0.0.0.0:11434`. If Ollama runs as a service, run
  `sudo systemctl edit ollama`, add `Environment="OLLAMA_HOST=0.0.0.0:11434"`
  under the `[Service]` line, then restart it. Check your engine's
  documentation for its flag names.

  The engine must accept connections from the Compose network. Compose creates
  that network's bridge address only when `docker compose up` runs, so the
  engine cannot bind to that address beforehand. On Linux, bind to `0.0.0.0`.
  On Docker Desktop, `host.docker.internal` reaches the host's loopback address,
  so a loopback-only engine may already answer. The check below shows which
  case applies to you.
- Firewall: allow only the Compose network to reach the engine port. By default
  that network is `172.30.251.0/24` (`AZIZAM_DOCKER_SUBNET`). On Linux, for
  ufw:

  ```bash
  sudo ufw allow from 172.30.251.0/24 to any port 8080 proto tcp
  ```

  Use your own subnet if you changed `AZIZAM_DOCKER_SUBNET`.

  ufw ignores rules until it is enabled. Run `sudo ufw status`. If it says
  `inactive`, the engine port is open to your whole network. Enable ufw first
  (allow SSH before you do, with `sudo ufw allow OpenSSH`), or set an API key
  on the engine.
- Reachability check, run from the gateway container:

  ```bash
  docker compose exec gateway python3 -c "import urllib.request as r; r.urlopen('http://host.docker.internal:8080/v1/models', timeout=5)"
  ```

  No output means the engine answered with a 2xx status. Any `HTTPError` also
  means that the engine answered, so the path works; code `401` or `403` says
  that it needs a key. A timeout or `Connection refused` error means the listener or the
  firewall still blocks the path.
- If Docker says `Pool overlaps with other one on this address space` when
  Compose starts, set both `AZIZAM_DOCKER_SUBNET` and `AZIZAM_DOCKER_GATEWAY`
  (the first address in that subnet) to unused values. Write them in `.env`, or
  the next start uses the old ones. Use the new subnet in the firewall rule.
  To see the subnets already in use, run
  `docker network inspect --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' $(docker network ls -q)`.

### Engine in its own Docker container on the same computer

A container published only on loopback, such as `-p 127.0.0.1:11434:11434`,
answers "Connection refused" from the gateway's containers. Publish it on the
host's Docker bridge address instead. On Linux, `ip addr show docker0` shows
that address, and `host.docker.internal` resolves to it.

- Run the engine with `-p <docker0-address>:11434:11434`, using the address
  from `ip addr show docker0`.
- Address in **Add engine**: `http://host.docker.internal:11434`.
- Do not publish on all interfaces (`-p 11434:11434`) to make this work.
  Docker opens published ports past ufw, so that exposes the engine to your
  network.

### Engine on another computer on your network

- Address: the other computer's LAN address, for example
  `http://192.0.2.50:8080/v1`. On that computer, run `ip addr` to find it.
  Do not use `127.0.0.1`, `localhost` or `host.docker.internal`. Those names
  point to the gateway's own computer.
- Listener: bind to `0.0.0.0` or the LAN address, not only `127.0.0.1`. Use the
  flags from the Docker section above, such as `--host 0.0.0.0` for llama.cpp
  or vLLM, LM Studio **Serve on Local Network**, or `OLLAMA_HOST=0.0.0.0:11434`
  for Ollama.
- Firewall on the engine's computer: allow only the gateway computer. On Linux,
  for ufw, where `192.0.2.10` is the gateway computer's LAN address:

  ```bash
  sudo ufw allow from 192.0.2.10 to any port 8080 proto tcp
  ```

  A gateway in Docker sends traffic with its host's LAN address, so use the
  host address here.

  ufw ignores rules until it is enabled. Run `sudo ufw status`. If it says
  `inactive`, the engine port is open to your whole network. Enable ufw first
  (allow SSH before you do, with `sudo ufw allow OpenSSH`), or set an API key
  on the engine.
- Reachability check. For bare metal, run this on the gateway computer:

  ```bash
  curl -i http://192.0.2.50:8080/v1/models
  ```

  For Compose, run this from the gateway container:

  ```bash
  docker compose exec gateway python3 -c "import urllib.request as r; r.urlopen('http://192.0.2.50:8080/v1/models', timeout=5)"
  ```

  Read the result the same way as in the Docker section.

### Open WebUI or another client

A client connects to the gateway, not to an engine. Use your App key and the
`/openai/v1` path. Choose the row that matches your setup.

- **Same computer, client run directly on the host** (gateway bare metal or
  Compose). Base URL: `http://127.0.0.1:5000/openai/v1`. Check the gateway
  with `curl -i http://127.0.0.1:5000/health`.
- **Same computer, Open WebUI in a Docker container.** Compose publishes the
  gateway only on the host's loopback address, so a container cannot reach it
  through `host.docker.internal`. Run Open WebUI with host networking. Add
  `--network host -e PORT=3000` to your usual Open WebUI `docker run` command.
  Host networking shares the host's ports. Open WebUI would otherwise take port
  8080, which the engine examples above use. Open http://localhost:3000. Use the
  base URL `http://127.0.0.1:5000/openai/v1`. If another program uses port 3000,
  choose another `PORT`.
- **Another device on your network.** The gateway's loopback address is not
  reachable from that device. Put an HTTPS reverse proxy on the gateway
  computer that forwards to `http://127.0.0.1:5000`. See
  [reverse proxy setup](REVERSE_PROXY.md). Before you use HTTPS, set
  `admin.oidc.cookie.secure: true` in `proxy_config.yml`. With Compose, then run
  `docker compose up -d --build`. On bare metal, stop it with
  Ctrl+C and run `./start.sh` again, or use `scripts/safe-restart` if it runs as the
  `azizam` systemd user unit. This step makes the gateway reachable beyond your computer, so read the security
  section of the [README](../README.md#security-model) first. Then use the base
  URL `https://your-gateway-name/openai/v1`. Check it from the other device
  with `curl -i https://your-gateway-name/health`.

In Open WebUI, go to **Settings → Connections → OpenAI**. Paste the base URL.
In the API key field, paste the `opk_...` value itself. Do not type the text
`$AZIZAM_API_KEY`. Then refresh the model list.

## Short Path

If you just want a working gateway, in order:

1. Get the code and start the service with Docker Compose:

   ```bash
   git clone https://github.com/tnunamak/azizam.git
   cd azizam
   docker compose up -d
   ```
   Wait until `docker compose ps` shows the gateway as healthy.

   For bare metal, follow [Bare-metal install](#bare-metal-install-no-docker).

2. Open `http://127.0.0.1:5000/setup/`.
3. Claim or create the first owner (see [Setup States](#setup-states)).
4. Open **Apps & keys**, choose **New app**, and save the first `opk_...`
   runtime key it shows. Configure your client against `/openai/v1`.
5. Add an engine from Gateway → Engines (`/engines/`). Choose the address for
   your layout in [Connect an engine by where it runs](#connect-an-engine-by-where-it-runs).
   For the test below, set the public model name to `my-llama`. For example,
   it can map to the upstream model
   `TheBloke_Llama-3-8B`.
6. Test chat with the minted key:

   ```bash
   curl -s http://127.0.0.1:5000/v1/chat/completions \
        -H "Authorization: Bearer opk_YOUR_KEY_HERE" \
        -H "Content-Type: application/json" \
        -d '{"model":"my-llama","messages":[{"role":"user","content":"Hello"}]}'
   ```

Everything else — Profiles, identity/Profile mappings, role/model bindings,
service/provider records, admission caps, OIDC details, additional Apps and
keys — is work in the web app. Restart is only required for deployment
bootstrap changes such as listener/TLS settings or secret/env changes.

For headless automation, first fetch the current service-registry generation,
then post the service with `If-Match`:

```bash
etag="$(
  curl -si http://127.0.0.1:5000/admin/api/operator/service-registry \
       -H "Authorization: Bearer oak_YOUR_ADMIN_KEY_HERE" \
  | awk 'BEGIN{IGNORECASE=1} /^etag:/ {gsub("\r",""); print $2}'
)"

curl -s -X POST http://127.0.0.1:5000/admin/api/operator/services \
     -H "Authorization: Bearer oak_YOUR_ADMIN_KEY_HERE" \
     -H "If-Match: ${etag}" \
     -H "Content-Type: application/json" \
     -d '{
       "definition": "openai-compatible",
       "name": "Local chat engine",
       "values": {"address": "http://host.docker.internal:8080/v1"},
       "capabilities": ["chat"],
       "models": [{"id": "TheBloke_Llama-3-8B", "public_name": "my-llama"}]
     }'
```

For a gateway running without Docker and an engine on the same computer,
use `http://127.0.0.1:8080/v1` as the address in this example.

This is the same path the Add engine dialog takes. `GET /admin/api/engine-definitions`
lists the kinds of server and their fields. The gateway checks the server
before it saves: an error (unreachable, key refused) answers 422 with the
check; a warning answers 409 until you send `"acknowledge_warnings": true`;
`"disabled": true` saves the engine turned off without a check. To see the
check without saving, `POST /admin/api/engines/check` with the same
`definition` and `values`.

The Add engine dialog has no health endpoint field because the check stores
the path it read as the engine's health endpoint. An engine whose server
lists no models can be added after the owner accepts the warning, and models
can then be added by name.

A key goes in `values.api_key` (owner only). The gateway stores it encrypted,
binds it to that address and never returns it. `values.api_key_env` names a
server environment variable instead. `values.headers` rows are sent with every
request to the engine and saved as plain text, so a key never goes there.

Before you add it, `POST /admin/api/engines/access` with
`{"capabilities": ["chat"], "models": ["my-llama"]}` says which access plans
will let people and apps use those model names. New models follow the plans
that exist: a plan that allows all chat models includes them at once; a plan
that lists models does not.

The executable first-run check is `scripts/e2e/fresh_instance.sh`. It uses only
HTTP APIs:

1. `GET /setup/` confirms the local-owner form exists.
2. `POST /setup/local-owner` creates the first owner and browser session.
3. `GET /admin/api/session` reads the signed-in actor and CSRF token.
4. `POST /setup/first-app` mints the first `opk_...` runtime key.
5. `GET /admin/api/operator/service-registry` reads the registry `ETag`.
6. `POST /admin/api/operator/services` registers the fake OpenAI-compatible
   engine as a raw record (`protocol: openai-compatible`) with `If-Match`,
   `health_endpoint: /v1/models`, and a model mapping.
7. `POST /openai/v1/chat/completions` verifies unauthenticated 401 first, then
   authenticated chat success.

Both variants use `venv/bin/python` in the repository by default. Prepare
that environment first, or set `FRESH_INSTANCE_PYTHON` to a Python environment
that holds the gateway's dependencies and the test dependencies. The native
variant starts the gateway with it. Git must be installed.

Run the native variant with:

```bash
scripts/e2e/fresh_instance.sh
```

Run the Compose variant, when Docker is available, with:

```bash
scripts/e2e/fresh_instance.sh --compose
```

## Startup File

Before opening the page, the service needs only the things required to start
safely. They are the keys of `registry/startup.schema.json`, held in
`proxy_config.yml`:

- listener host/port (`proxy`),
- `admin.db_path`, the settings database (`AZIZAM_ADMIN_DB` comes first), and
  `admin.brand`,
- optional `admin.session_signing_key` (or
  `AZIZAM_ADMIN_SESSION_KEY`) when you want to externalize the browser
  session secret. If omitted, the gateway creates a persistent
  `data/admin_session_key` file next to `admin.db`,
- optional `admin.oidc` issuer/client/trust configuration when you
  want OIDC before the first local owner login. Otherwise configure OIDC from
  the web app after setup,
- login boot rules (`auth.trusted_proxies`, `auth.setup_allowed_cidrs`),
- folders for the image cache, voices and audio workflows, and the image URL
  signing secret,
- `mcp` (allowed origins and sign-in) and the largest request bodies
  (`request_body_limits`).

Start-up refuses any other key and names where that setting lives now, so an
old `backends:` or `model_aliases:` block never looks live. Engines and
providers are records of the service registry; every other setting is a config
section in `admin.db`, edited in the web app or with `PATCH
/admin/api/config/changes`. Release defaults ship read-only in
`registry/defaults/`. After the first start, every non-managed registry service
can be edited, enabled or disabled, and removed in the web app regardless of its
`source`; source is provenance, not permission. The managed LiteLLM substrate
separately locks its endpoint/protocol fields and removal, while allowing its
name, enabled state, and note to be changed. Dashboard/API state is
authoritative. See [CONFIG_SOURCE_OF_TRUTH.md](CONFIG_SOURCE_OF_TRUTH.md) and
[CONFIG.md](CONFIG.md).

If no `db_path` is set, the gateway uses `data/admin.db` next to `proxy.py`.
That directory is host-local runtime state — gitignored, but durable across
restarts. For container deployments, mount a volume at the same path so the
owner row, Apps, and Profiles survive `docker compose down`.

## Setup States

### OIDC Configured, No Owner

`/setup/` shows one primary action: sign in with OIDC.

The first allowed OIDC login becomes `owner` when no owner/admin exists yet.
After the callback, the browser lands back on `/setup/` and shows the
signed-in account. Create the first key in **Apps & keys**.

### No OIDC, No Owner

`/setup/` shows a short local owner form: email, password, confirmation. That
creates a local `owner` user, stores a password verifier in `admin.db`, issues
the browser admin session, and redirects back to `/setup/`.

The host-side `generate-admin-key owner-cli` command remains in a recovery
disclosure on the page. It is not the happy path.

An `opk_...` key is a runtime App key and is rejected here with a clear error.
It should be used in OpenAI/Ollama/Anthropic clients, not to administer the
gateway.

### Signed-In Owner/Admin

`/setup/` asks the owner to sign in. The first key comes from **Apps & keys**.
The server-rendered setup console at `/setup/console` shows:

- links to the account portal, admin dashboard, and operator status;
- a "Mint a key from the console" card that creates or reuses the signed-in
  user's Personal App and mints an `opk_...` key shown once;
- the OpenAI-compatible base URL for new clients: `/openai/v1`;
- a small setup doctor for owner/admin state, browser session, runtime key
  presence, config source-of-truth, gateway health, and backend reachability.

If self-service Apps are deliberately disabled, the setup key action falls
back to creating an admin-owned service App/key instead of bypassing that
policy.

### Owner Exists, Viewer Not Signed In

`/setup/` remains a thin handoff page:

- unsigned operators with OIDC configured can sign in;
- unsigned operators without OIDC can sign in with the local owner account;
- an existing `oak_...` admin key can still open a browser admin session from
  the recovery disclosure;
- no runtime secrets, backend details, or admin-only setup doctor are shown.

## Recovery And Automation

`generate-admin-key` remains the recovery/headless path. It is useful when:

- OIDC is down or misconfigured,
- the operator is installing over SSH,
- an existing browser session was lost,
- a previously claimed owner needs to be re-issued from the host.

Admin keys are never runtime keys. Use `oak_...` only for
`/admin/api/*`, `/status/raw`, `/v1/status`, or `/setup/claim`.

## What Lives Where After First Run

| Concern                                             | Edited via       | Restart? |
|-----------------------------------------------------|------------------|----------|
| Listener, session signing key, login boot rules     | `proxy_config.yml` / env / generated `data/admin_session_key` | yes for explicit changes, with `scripts/safe-restart` |
| OIDC provider settings                              | the web app (optional first-boot fallback in `proxy_config.yml`) | no |
| Service/provider registry                           | the web app; `source` (`ui`, `provisioned`, `builtin`, `discovered`) is provenance | no for non-managed records |
| Storage roots, secret references                    | `proxy_config.yml` / env / Docker secrets | yes |
| Owner/admin roles, Apps, Profiles, App API keys     | `/setup/`, `/apps/`, `/people/`           | no  |
| Identity → Profile mappings, role/model bindings    | the web app                                 | no  |
| Admission caps, throttles, runtime routing toggles  | the web app                                 | no  |
| Provider/service enablement                         | the web app for every non-managed registry record; LiteLLM remains a managed substrate | no  |
| Service-registry export                             | Authenticated `GET /admin/api/config/export`; read-only download of service records | no |

First-run does not require the shipped export. `GET /admin/api/config/export?format=v1`
also exports the settings, and `POST /admin/api/config/import` puts such a file
back; it can show first what would change (`dry_run`). A file that the gateway
follows by itself remains out of scope. Default Profiles and user-access defaults are seeded into `admin.db`
on startup; once seeded, dashboard state is authoritative.

## What Not To Build Here

Do not turn `/setup/` into a second dashboard or YAML editor:

- no backend-specific wizards,
- no Profile picker before the first App key,
- no duplicate policy editor,
- no separate "setup mode" flag.

The state is derived from durable facts: owner/admin roles, OIDC availability,
browser session validity, active App keys, and cached gateway/backend health.
