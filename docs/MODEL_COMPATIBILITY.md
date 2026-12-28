# Model Compatibility Guide

The proxy accepts OpenAI-compatible model names from clients and resolves them
at the protocol boundary. Commodity LLM execution (`chat`, `completions`, and
`embeddings`) is delegated to LiteLLM model groups. Gateway-native media
operations still map OpenAI presets such as `tts-1`, `whisper-1`, or `dall-e-3`
to local TTS, STT, or ComfyUI workflows.

## Runtime Contract

The endpoint defines the operation. For LLM-shaped OpenAI routes, `model` is a
required LiteLLM model group or gateway-declared local role. The gateway may
activate a configured local target before calling LiteLLM, but it does not
forward these routes directly to Kobold or an embeddings server.

Examples (illustrative model names; configure the matching aliases or model catalog first. Bundled aliases such as `default` ship unset and return `alias_not_configured` until configured):

```text
POST /v1/chat/completions      model omitted      -> 400 missing_required_parameter
POST /v1/chat/completions      model=default      -> LiteLLM model group, with optional local target activation
POST /v1/completions           model=default      -> LiteLLM model group, with optional local target activation
POST /v1/embeddings            model=embed-default -> LiteLLM embedding model group
POST /v1/audio/speech          model=tts-1        -> local TTS model
POST /v1/audio/transcriptions  model=whisper-1    -> local STT model
POST /v1/images/generations    model=dall-e-3     -> local image model
POST /v1/images/edits          model=gpt-image-1  -> local image-edit model
```

See [Speech formats](#speech-formats) for buffered and streaming audio contracts.

Known OpenAI model families used on the wrong endpoint fail with a clear error
instead of routing silently:

```text
POST /v1/chat/completions model=dall-e-3 -> 400 invalid_request_error
POST /v1/audio/speech     model=gpt-4o   -> 404 model_not_found
```

Local LLM model names do not bypass LiteLLM, except `current` and `current-fast`,
which go to the engine that is loaded. Operators should expose them as
LiteLLM model groups or gateway local roles. Unknown LLM model names are left to
LiteLLM so non-local LiteLLM providers can still work; unknown media model names
continue to be resolved by the gateway workflow catalog for the relevant media
endpoint.

## Stable aliases (`model_aliases`)

The config section `model_aliases` (`PATCH /admin/api/config/changes`) is the single place that decides what a
convenience model name means, for every API (chat, embeddings, images, image
edits, videos, speech, transcriptions, audio generate). It has two layers:
stable names such as `fast`, `image`, `tts-fast` (which never change
meaning) and ordered globs for OpenAI names (`gpt-4o-mini*` -> `fast`). The
resolver runs before LiteLLM and before the media routes. Full table and
discovery endpoints: `docs/LOCAL_CLIENT_RECIPES.md` ("Model aliases"). The
category heuristics below only decide which OpenAI names are *wrong* for an
endpoint (400); they no longer choose targets for names that `model_aliases`
covers.

### Backup models: a chat name with a list

A chat name may point to a list of two to six models. Azizam asks the first; when it cannot answer, it asks the next.
The owner makes the list under **Backup models** on the Models page, or in the settings:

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

- Every chat API takes the name: Chat Completions, Completions, Responses, Messages and Ollama, streamed or not.
- It moves on when a model is off, unreachable, busy, out of allowance or fails before its first word. It does not when
  the request is wrong, the caller may not use the first model, or part of an answer was already sent. The caller gets
  one model's answer. The conversation itself goes to every model that is tried, and each try can use an allowance.
- Each model is used under the caller's own access plan. A model the caller may not use is passed over. A paid provider
  after the first model also needs "paid fallback" in the access plan.
- `max_plan_use_percent` passes over a connected plan once more than that share of any of its limits is used. It
  reads the last known use: a brake, not a hard cap.
- `reasoning_effort` is the effort for that model; the app's own effort is used where it is absent.
- `move_on_after_seconds` (0.1 to 600) asks the next model when this one has not begun to answer by then. The last
  model has no such limit.
- A decision name (`model_aliases.decisions.stable`) takes such a list too: decision engines, a provider's decision
  model, and `move_on_after_seconds`. See [the design](design/MODEL_FALLBACKS.md#decision-names).
- `cache_life_seconds` is how long a conversation stays with that model after its last request. After that it starts at
  the first model again. It is an hour where it is absent; 0 goes back at the person's next message. A turn with tools ends with the model that began it.
- The reply's `model` and the header `x-azizam-model` say who answered; `x-azizam-fallback` says why the others did not.
  When nobody answers, the caller gets the first model's error with the shortest `Retry-After`.
- An app that asks for one of the models by its own name never moves to another.
- Turn off an app's own fallback or retry list when it uses such a name, or every retry walks the list again.

Design and reasons: `docs/design/MODEL_FALLBACKS.md`.

### Thinking levels of a local model

Apps ask how long a model should think with `reasoning_effort` (Messages and Ollama have words of their own, which
Azizam translates). A local engine may know only some of the levels. Say which ones it tells apart and every app gets
one of them. Tick them under the model on its engine's page (**Thinking levels**), or list them in the model's record:

```json
{"id": "house-model", "reasoning_efforts": ["none", "low", "high", "xhigh"]}
```

- A level the model has is passed on. Another one becomes the nearest; of two equally near, the higher one. Off stays
  off. A model that cannot be off gets its lowest level. A word that is no level is refused, with the list.
- It holds for every name of the model, for `current` while the model is loaded, and in every chat API. An app that
  asks for no level gets the model's own default.
- `/v1/models` shows the list as `reasoning_efforts`, and a list of backup models offers these levels for that model.
- The receipt has the level asked and the level used. When they differ, the answer says so too, in
  `x-azizam-reasoning-effort-asked` and `x-azizam-reasoning-effort-used`.
- An adjustment that depends on the level needs `"phase": "final"`. It then runs after the level is settled, so it also
  sees a level that came from the model's name.
- A new chat engine starts with the adjustment `reasoning-effort-final-chat`, which sets a limit on thinking tokens for
  each level. A model with a list gets the level and the limit; any other model gets the limit alone, because an engine
  may refuse a level its model does not take. The older `reasoning-effort` always removes the level, so a model with a
  list cannot be saved together with it.
- When you add an engine, the check fills in the levels if the server reports them for the one model it serves.
  Otherwise tick them yourself.
- For a model without a list nothing is settled. A connected plan or a paid provider keeps its own rule: a
  level it lacks is refused.

Design and reasons: `docs/design/REASONING_LEVELS.md`.

### An alias and the model behind it

An alias is a name that points at a model (`fast` -> `default-fast`, `decide`
-> engine `decider-2b` -> model `decider-2b-v11`). Every surface treats the two
as one thing with several names:

- **Listing.** Every name a caller can send is one row on the Models page and
  one entry in `/v1/models`. Aliases carry `azizam_alias` and
  `azizam_resolves_to`. A Models row has `same_model_as`: the other listed names
  that reach the same model. A wildcard pattern such as `jev-*` cannot be listed,
  so its row in `model_aliases.<operation>.openai` publishes literal names with
  `names: [...]` (data, not code).
- **Plans.** A plan may grant the alias (it then allows requests made through
  that name) or the model (it then allows every name that reaches it). The plan
  editor offers models and engine slots, not alias names.
- **Categories.** Owner category rules follow the model. A restricted category
  hides the model behind every name for it. Decision, speech and transcription
  requests are judged on the engine slot the name resolves to, like chat.
- **Receipts.** A receipt keeps both names: `requested_model` is what the
  caller sent, `resolved_model` is what ran. The Activity sheet shows a banner
  only when a fallback served the request.

## Speech formats

`POST /v1/audio/speech` and its `/openai/v1` alias accept `mp3` (the default,
matching OpenAI), `wav`, `opus`, `aac`, `flac`, and `pcm`. An omitted or empty
`response_format` returns MP3 bytes with `Content-Type: audio/mpeg`, including
MP3 audio in SSE deltas. Request `wav` explicitly for WAV output.
A configured speech model is required;
the gateway does not install a speech engine.

| Engine capability and request | Delivery | Conversion dependency |
| --- | --- | --- |
| Any engine, no streaming requested, format `wav` | Buffered backend WAV | No format conversion |
| Buffered path, `mp3` (default)/`opus`/`aac`/`flac` (also `pcm` on engines without streaming) | Backend WAV converted after synthesis; PCM is 24 kHz signed 16-bit little-endian mono | Gateway `ffmpeg` and the requested encoder |
| Engine marked `streaming: true`, format `pcm` or `stream_format: "audio"` | Chunked audio in the requested format, sourced from native PCM | Native 24 kHz PCM passes through; other sample rates or formats require `ffmpeg` |
| Engine marked `streaming: true`, `stream_format: "sse"` | Base64 audio delta events and a done event | Streaming path invokes `ffmpeg` before SSE framing |
| Engine without streaming capability, `stream_format: "audio"` or `"sse"` | Buffered synthesis; SSE wraps the completed audio in one delta and a done event | Same conversion rules as buffered output |

For SSE, the audio bytes use the requested `response_format`; select `pcm`
when the client expects PCM deltas. `stream_format` accepts only `audio` or
`sse`. Other values return `400 unsupported_stream_format`; unknown audio
formats return `400 unsupported_response_format`. Buffered conversion failures
return `502` with an API error. Streaming conversion requires the same installed
binary and encoders; failures can occur after response headers have been sent.

Buffered speech backend errors return a JSON OpenAI error envelope instead of
backend text, HTML, or audio-labelled errors. Backend 4xx/5xx statuses are
preserved; other non-success statuses become `502`.

A transcription alias whose engine record declares `response_formats` or `prompt_supported`
([CONFIG.md](CONFIG.md#long-transcription-audio-the-service-records-chunking)) refuses a `response_format` outside the
list (`400 unsupported_response_format`, `param: "response_format"`) and a non-empty `prompt` the engine cannot use
(`400 unsupported_parameter`, `param: "prompt"`) before inference, as OpenAI does for a format its model cannot produce.
A `verbose_json` answer without `segments` is a `502 stt_response_format_not_returned`, never a different shape.

Transcription `stream=true` accepts `json` (the default) and `verbose_json`;
native streaming also accepts `diarized_json`. Other formats, including `text`,
`srt`, and `vtt`, return `400 unsupported_stream_response_format` with
`param: "response_format"` before inference. Buffered streaming requires a
JSON object with a string `text`; invalid backend payloads return
`502 invalid_stt_stream_response`. Native streams retain the request deadline,
cancellation, and response byte limits until the body ends. A stream failure
after headers interrupts the body and records a failed or cancelled receipt.

See [streaming speech recipes](LOCAL_CLIENT_RECIPES.md#model-aliases-stable-names) for client examples.

## Defaults

Defaults are the `model_compatibility` config section. The release ships it neutral
(`registry/defaults/model_compatibility.yml`: no model id). The owner's values are overrides in `admin.db`, edited
through the config API (`/admin/api/config`) and live on the next request. A
`proxy_config.yml` that still holds a `model_compatibility` block stops the start. Remove the block before you start
this release, and set the values through `/admin/api/config`. The section holds:

```yaml
model_compatibility:
  enabled: true
  openai_models_api_url: https://api.openai.com/v1/models
  include_private: false
  defaults:
    speech: mistralai/Voxtral-4B-TTS-2603
    transcriptions: parakeet-tdt-0.6b-v3
    images: krea2-turbo
    image_edits: qwen-image-2.1-edit
  aliases: {}
```

An image edit that names no model uses `defaults.image_edits` when the owner sets it. Otherwise it uses
`images.edits.default_workflow`, which the release sets in `registry/defaults/images.yml`.

The path of the generated OpenAI model list is not a setting: it is the release file
`registry/openai_model_aliases.generated.yml`. A `generated_aliases_file` key in an old startup file is left in the
file and not used.

For chat, completions, and embeddings, LiteLLM is the execution substrate and
its catalog is the source of truth for provider/model-group execution. Gateway
roles may still declare local targets for VRAM-aware activation before LiteLLM
is called, but startup/load is never a hidden fallback after LiteLLM is
unconfigured or disabled.

These routes are mounted as explicit Gateway handlers:

```text
POST /openai/v1/chat/completions
POST /openai/v1/completions
POST /openai/v1/embeddings
POST /v1/chat/completions
POST /v1/completions
POST /v1/embeddings
```

They do not depend on the generic backend-native catch-all. If LiteLLM is not
configured, disabled, or unavailable, they return a protocol-shaped error rather
than falling through to Kobold or the embedding server.

`GET /v1/models` is intentionally stricter than secondary discovery projections:
if LiteLLM is not available, it returns that service's error. If LiteLLM answers
but its list cannot be read, `/v1/models` lists the gateway's own names and says
so in `azizam_catalog_warning`. Anthropic and Ollama model-list projections return valid
empty protocol-shaped lists in that situation so client discovery does not crash
the gateway.

## Dynamic OpenAI Model Discovery

OpenAI's official `GET /v1/models` endpoint returns currently available model
IDs for an API key. The proxy can cache those IDs locally:

```bash
cd /path/to/azizam
OPENAI_MODEL_DISCOVERY_API_KEY='sk-...' ./venv/bin/python proxy.py refresh-openai-models
```

`OPENAI_API_KEY` is also accepted if `OPENAI_MODEL_DISCOVERY_API_KEY` is not set.

The command writes:

```text
registry/openai_model_aliases.generated.yml
```

The generated file stores model IDs and inferred categories. Runtime request
handling reads the local file; it does not call OpenAI or scrape docs while
serving requests.

By default the refresh command excludes private and fine-tuned model IDs from
the cache. Set the entry `/include_private` of the config section
`model_compatibility` to `true` (`PATCH /admin/api/config/changes`) only if you intentionally want account-specific models in the generated alias file.

This is intentional:

- Request behavior stays deterministic and offline.
- A transient OpenAI/docs outage cannot break local inference.
- Operators can review generated aliases before relying on them.

## Classification

The proxy reads three sources, in this order; the first that names the model wins:

1. Manual aliases in the `model_compatibility` section.
2. OpenAI's naming conventions, as rows in `registry/openai_model_families.yml`:
   exact model IDs, then ordered prefix, suffix and contains rules.
3. Generated aliases from `refresh-openai-models`.

A new OpenAI family needs one row in the families file. Manual aliases can be
added when a new model name appears before the families file knows it:

```yaml
model_compatibility:
  aliases:
    gpt-example-next:
      category: chat
    image-example-next:
      category: images
```

Supported categories:

```text
chat
images
speech
transcriptions
embeddings
unknown
```

`unknown` aliases are accepted for the endpoint that received them and mapped to
that operation's local default. Explicit image/audio/embedding names used on the
wrong endpoint are rejected.

## Embeddings

OpenAI embedding model aliases are served through LiteLLM model groups. The
current local default group points at `nomic-embed-text-v1.5`, served by a
dedicated CPU-only llama.cpp embedding backend so it does not claim GPU VRAM
from the LLM, TTS, or ComfyUI budgets.

Use `/v1/embeddings` or `/openai/v1/embeddings` for OpenAI-compatible clients.
Ollama-compatible clients may use `/api/embed`, `/ollama/api/embed`,
`/api/embeddings`, or `/ollama/api/embeddings`.

## Logs And Responses

### Codex Responses compatibility

Codex may include optional hosted tools in its default Responses request. The
gateway reports unsupported optional tool types in the
`x-azizam-omitted-tools` response header and leaves them out of the translated
Chat Completions request. This lets the default Codex client work when hosted
search is unavailable. It does not provide web search; a request that forces a
hosted tool choice still returns `400` because that choice cannot be fulfilled.
The header does not change the existing `400` handling for unsupported
`input_file` content or the `additional_tools` declaration.

Omitted hosted types: `web_search`, `web_search_preview`,
`web_search_2025_06_24`, `web_search_2025_08_25`, `file_search`,
`file_search_preview`, `code_interpreter`, `code_interpreter_preview`,
`computer_use`, `computer_use_preview`, `image_generation`, `mcp`, `shell`,
`local_shell`, and `apply_patch`. A `tool_search` declaration is also omitted
unless its `execution` is `client`. Custom tools named `apply_patch` and
client-executed function, namespace, and search tools remain available.

When the gateway activates a local target before LiteLLM execution, it logs the
requested model and target information:

```text
[proxy] LiteLLM local target activation default -> kobold /models/default.gguf
```

For non-streaming JSON chat responses, LiteLLM owns the returned `model` field.
The gateway adds route receipts and response headers for execution observability
without re-implementing provider-specific response semantics.
