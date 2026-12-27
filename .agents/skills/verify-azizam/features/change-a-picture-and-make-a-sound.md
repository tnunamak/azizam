# Change a picture and make a sound

A program sends a picture with words, a mask or nothing, and gets a changed picture; or it describes a sound and gets the file.

## Sub-features

- A change with words, a change inside a mask (outside it the picture stays as it was), a variation without words, two results at once, and a result that becomes the next starting picture.
- The engine gets exactly the picture and the words that were sent; the program gets the picture that the engine made, as an address or in the answer itself.
- A phone photo whose orientation mark says to turn it reaches the engine standing upright, or with its mark kept for the engine to turn it — never lying on its side with the mark lost.
- A file that is no picture, a file that is too large and an impossible size are refused with the name of the wrong field, and nothing reaches the engine.
- A sound effect asked for with no model name comes back as a sound effect, never a song: the engine is given the sound-effect workflow itself, with the words, the length and the seed that were asked for, and the file is the exact sound the engine made.
- Activity names the model, engine and app, and no invented cost. Library has every result, under the request that made it, and gives the same file again. The sound is also looked for in Usage, the receipt's address and the app's request list, and every place names the same request, model and app.

## How to get to it (user POV)

`/openai/v1/images/edits`, `/openai/v1/images/variations` and `/openai/v1/audio/generate` with an App key. The person opens Library.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py change-a-picture-and-make-a-sound --evidence-dir artifacts/verify-azizam
```

The stand-in engine takes real uploads and workflow graphs, records exactly what it received, and answers with plain pictures of one color each and a second of silence.

## Gotchas and limits

An uploaded picture isn't linked to the result it came from: Library knows a source only when it is named by its number. How good a picture or a sound is, and 3D models, are outside this journey.
