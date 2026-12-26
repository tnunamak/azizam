# video.generate.ltx-2.5-keyframes-sound: workflow notes

Manifest `manifests/workflows/video-ltx-2.5-keyframes-sound.yml`. It is `video.generate.ltx-2.5-keyframes` with the sound given
instead of made: the picture moves to it.

- The sound is encoded by the model's own sound VAE and held with a noise mask of 0, so the model reads it and does not change
  it. The finished file carries the sound that was given.
- A sound longer than the clip is cut at the clip's end. After a shorter one the clip goes on in silence, with free movement.
  A clip of 3 to 6 seconds is meant: the lips drift in longer ones.
- `docs/design/LONG_VIDEO_RECIPES.md` uses it for each part of a longer voice or song.

**Not yet run on a graphics card.** The graph was checked against the node definitions of the installed ComfyUI (`9cdcb79fe`), not
by making a clip. The technique is in the maker's own workflow for the version before 2.5. The first run must show that the lips
follow the sound.
