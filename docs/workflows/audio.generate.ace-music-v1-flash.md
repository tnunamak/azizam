# audio.generate.ace-music-v1-flash: workflow notes

Workflow `audio.generate.ace-music-v1-flash` (manifest `manifests/workflows/ace-music-v1-flash.yml`).

Research and provenance notes for owners and maintainers. No screen or API renders this file.

## Notes

- One checkpoint file (`checkpoints/ace_music_v1_flash_int8_convrot.safetensors`) holds the model, the text encoder and the audio decoder. The graph loads it with `CheckpointLoaderSimple` and uses its three outputs; there are no separate VAE or text-encoder loaders.
- `duration` is a maximum, capped at 600 s by the ComfyUI nodes. The real length comes from the encoder's `seconds` output, which feeds the empty latent, so the song can end sooner.
- The official template also wires an optional ABC score planner (`AceMusicFlashGenerateABC`) into the encoder. This graph leaves it out. The encoder then writes its own plan and runs without a score (`use_abc` false), the template's fastest mode. Add the planner node back to trade time for a stronger song structure.
- Sampler `ab3`, 15 steps, CFG 1, scheduler `simple`; negative conditioning is zeroed.
- Output is FLAC (`SaveAudioAdvanced`, format `flac`), the same container as `audio.generate.ace-step-1.5-xl-turbo`.
- Caption plus lyrics are cut at 4096 characters by the encoder. Empty lyrics make an instrumental.
