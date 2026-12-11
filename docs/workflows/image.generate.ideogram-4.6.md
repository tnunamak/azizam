# Ideogram 4.6: workflow notes

Workflow `image.generate.ideogram-4.6` (manifest `manifests/workflows/ideogram-4.6.yml`).

Research and provenance notes for owners and maintainers. No screen or API renders this file.

## Notes

- Text to image from the ComfyUI Ideogram 4.6 template: 12 steps, `euler`, `Ideogram4Scheduler` (mu 1.25, std 2.25, alpha 0.25), `BasicGuider` with no negative prompt. The Ideogram 4.6 dev model card says the model runs in 12 steps without classifier-free guidance, with one sampler preset, `V4_6_TURBO_12`.
- The magic prompt is always on. `Ideogram46MagicPrompt` expands the prompt into the JSON caption the model reads, using the text encoder with the magic-prompt LoRA. The LoRA is applied to the text encoder only (model strength 0), and the caption is then encoded by the text encoder without the LoRA. The switch node and boolean in the graph keep the template's on/off gate; the boolean is not an input. The dev card calls the LoRA route the default and the preferred way to make magic prompts.
- Default size is 1184 x 1760: 2:3 portrait at about 2 megapixels, in multiples of 32. That is the template's `ResolutionSelector` output for 2:3, 2 MP and multiple 32 (`comfy_extras/nodes_resolution.py`). The gateway takes plain integers, so the defaults are written in the manifest and in the graph's two integer nodes. The scheduler needs at least 256, and the latent takes steps of 16.
- Width and height are two integer nodes that feed the latent, the scheduler and the magic prompt (which uses only their ratio). They are plain inputs instead of the template's `ResolutionSelector`, so the image route's `size` field works as it does for other image workflows.
- `seed` feeds the magic prompt and the sampler noise.
- Weights are the int8 pair (`ideogram_4.6_int8_convrot` and `qwen3vl_8b_int8_convrot`), which the Comfy-Org card gives as the 24 GB pair. Its bf16 pair is for 80 GB cards.
- Sources: the Comfy-Org template `image_ideogram_4_6_text_to_image.json` (ComfyUI templates 0.11.133); the `Ideogram4Scheduler` tooltips (12 steps, mu 1.25, std 2.25, alpha 0.25 for 4.6); the Ideogram 4.6 dev card; and the Comfy-Org `Ideogram-4.6-dev-Comfy` card.
