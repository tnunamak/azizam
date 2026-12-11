# audio.generate.ace-music-v1-flash: workflow notes

Workflow `audio.generate.ace-music-v1-flash` (manifest `manifests/workflows/ace-music-v1-flash.yml`).

Research and provenance notes for owners and maintainers. No screen or API renders this file.

## Notes

- One checkpoint file (`checkpoints/ace_music_v1_flash_int8_convrot.safetensors`) holds the model, the text encoder and the audio decoder. The graph loads it with `CheckpointLoaderSimple` and uses its three outputs; there are no separate VAE or text-encoder loaders.
- `duration` is a maximum, capped at 600 s by the ComfyUI nodes. The real length comes from the encoder's `seconds` output, which feeds the empty latent, so the song can end sooner.
- The graph uses the official template's best structure. The ABC score planner (`AceMusicFlashGenerateABC`, plan mode `generate`) writes a score and a plan from the caption, lyrics, duration and seed. Its `abc` and `plan` outputs feed the encoder, which runs in `use supplied plan` mode. The caption, lyrics, duration and seed go to both the planner and the encoder.
- Sampling values are the template's, and they match the node defaults. The sampler is `ab3` with 15 steps, CFG 1, scheduler `simple`, denoise 1, and the negative conditioning is zeroed. The planner uses plan temperature 1.0, top-k 30, top-p 0.9 and no repetition penalty (window 0). The score uses temperature 0.7, top-k 30, top-p 0.9, repetition penalty 1.005 over 100 tokens. The song uses temperature 1.0, top-k 100, top-p 0.95, repetition penalty 1.2 over 50 tokens. Loop depth is 2, and the planner may write up to 8192 tokens.
- Output is FLAC (`SaveAudioAdvanced`, format `flac`), the same container as `audio.generate.ace-step-1.5-xl-turbo`. The template saves MP3 V0 by default; FLAC is kept so the output stays lossless.
- Caption plus lyrics are cut at 4096 characters by the encoder. Empty lyrics make an instrumental.
- Sources: the Comfy-Org template `audio_ace_music_flash.json`, shipped in the ComfyUI templates package (0.11.133). Its notes name the planner-wired graph as the default ("best structure"), and its widget values equal the node defaults. The model card (`Comfy-Org/ACE-Music-V1-Flash`) lists the same template and gives no settings of its own.
