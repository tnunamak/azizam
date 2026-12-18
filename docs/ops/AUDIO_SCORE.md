# Compose before recording

Use the same App key, model and POST /v1/audio/generate. Ordinary requests still receive audio. For a synchronous composition preview send the exact request header `Accept: application/vnd.azizam.preview+json`. No recording runs in this mode.

```json
{"model":"ace-music-v1-flash","tags":"Disco, dry vocal, 118 BPM","lyrics":"[Chorus]\nI came here for you\nI'm staying for the drummer","duration":45,"seed":74563}
```

The JSON response contains `seed`, `duration`, and `inputs` with two strings, `plan` (YAML) and `abc` (ABC notation). Check that the requested tempo, meter, key, language and instrumentation agree across all three descriptions. The model can contradict its own plan. Keep the original preview. A short token limit can yield an empty score.

1. To record, keep the request, pin the returned seed and duration, put the returned inputs under `extensions["com.azizam.workflow"]` and remove the preview header.
2. To change lyrics under the same score, replace the lyric text and keep both inputs. This rerenders the full song. Voices, timing and accompaniment may change.
3. To compose around a different plan, send only `plan` in the extension and request another preview. Match the top-level duration. Use a flat YAML mapping. The engine uses fields such as `bpm`, `caption`, `duration`, `keyscale`, `timesignature` and `language`. Invalid plan syntax may fail in the engine.
4. An omitted score asks for composition. An explicit empty `abc` disables the score. Supply both fields to bypass the composer entirely. With only a score, the engine still generates a plan.
5. Use the ordinary audio request for queued jobs. The preview header belongs to the synchronous route only.

## Optional controls

All live under the same extension. The workflow catalog publishes ranges and types. Omit controls to use the graph defaults.

- The top-level seed drives composition and also supplies the defaults for `music_seed` (music tokens) and `render_seed` (diffusion).
- Each of `plan_`, `abc_` and `music_` takes `temperature`, `top_k`, `top_p`, `repetition_penalty` and `penalty_window`. Remove composition settings when passing a finished score and plan. The server refuses plan sampling with a supplied plan. Preview skips the music and diffusion stages.
- `composition_depth` and `music_depth` control passes per token. `max_abc_tokens` limits composed notation.
- `steps`, `cfg`, `denoise`, `sampler_name` and `scheduler` control diffusion. The available choices are experimental. Steps are capped at 100 and guidance at 30. Neither a higher setting nor a longer score guarantees an improvement.
- Output stays native FLAC. The installed workflow has no section inpainting, voice lock, reference audio input or guaranteed note-for-note edit.

## Binding behavior

The operator declares preview_nodes, preview_inputs, preview_type, preview_slot and preview_key. Each preview input reads its first mapped destination after compilation. Only an operator-declared upstream link or literal string can reach the text output. The caller cannot select history, nodes or paths. The normal admission and job lifecycle apply. The gateway accepts one bounded text value per field and returns no raw history. Engine history can retain inputs and output, as for other graph submissions.

A mapping can select a dynamic option with option and sub_input. The binder removes the previous branch widgets and writes the new child under the selector. A first mapping can name a fallback_input. The compiler copies the explicit or resolved source value when the destination is omitted and validates both.
