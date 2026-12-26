# video.generate.minimax-h3-keyframes-sound: workflow notes

Manifest `manifests/workflows/video-minimax-h3-keyframes-sound.yml`. It is `video.generate.minimax-h3-keyframes` with the sound
given instead of made: the picture moves to it.

- The sound is encoded by the model's own sound VAE, held with a noise mask of 0, and put in the place of the empty sound beside
  the picture. ComfyUI's `LTXVConcatAVLatent` does that for this model too. The finished file carries the sound that was given.
- People who publish sung videos with this model use the same technique, with clips of 5 to 7.5 seconds.
- Without a written licence the model may not be used, nor its videos shown, in the USA, the EU, the UK or South Korea.
- `docs/design/LONG_VIDEO_RECIPES.md` uses it for each part of a longer voice or song.

**Not yet run on a graphics card.** The graph was checked against the node definitions of the installed ComfyUI (`9cdcb79fe`), not
by making a clip.
