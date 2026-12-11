# Ideogram 4.6: workflow notes

Workflow `image.generate.ideogram-4.6` (manifest `manifests/workflows/ideogram-4.6.yml`).

Research and provenance notes for owners and maintainers. No screen or API renders this file.

## Notes

- Text to image from the ComfyUI Ideogram 4.6 template: 12 steps, `euler`, `Ideogram4Scheduler` (mu 1.25, std 2.25, alpha 0.25), `BasicGuider` with no negative prompt.
- The magic prompt is always on. `Ideogram46MagicPrompt` expands the prompt into the JSON caption the model reads, using the text encoder with the magic-prompt LoRA. The LoRA is applied to the text encoder only (model strength 0), and the caption is then encoded by the text encoder without the LoRA. The switch node and boolean in the graph keep the template's on/off gate; the boolean is not an input.
- Width and height are two integer nodes that feed the latent, the scheduler and the magic prompt (which uses only their ratio). They are plain inputs instead of the template's `ResolutionSelector`, so the image route's `size` field works as it does for other image workflows. The scheduler needs at least 256 and the latent needs steps of 16.
- `seed` feeds the magic prompt and the sampler noise.
