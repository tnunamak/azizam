# Media jobs from request to file

## Sub-features

- A picture, speech, a transcript and music asked for directly come back in the same answer: the exact bytes the engine made, the engine's exact transcript of that recording, and the exact words and model the engine received.
- When the speech engine refuses a recording because it detected no speech, the caller and Activity get the same explanation in the gateway's own words.
- A picture asked for as a job is accepted with the job's location, its card reaches succeeded with progress 100 and one picture asset, its events are listed, and the content document's signed URL serves the picture without an API key. The same picture is then looked for in Activity, Usage, the receipt's address, the job card, the Library and the download, and every place names the same request, model, app and file.
- A video asked for as a job at 720x1280 returns a video object, the engine is asked for that shape on its grid, its card reaches completed with progress 100 and a completion time, and its content is a film of exactly that size. Deleting the video with its key takes it out of the Library and its addresses stop serving it.
- A job the engine holds is shown as running, with no invented progress, and its content answers not-ready. A job that waits behind it is canceled at once. The running one says that the cancellation was asked for, keeps the engine until the engine is done, and then ends as canceled with no file.
- A job that fails for good ends failed with a caller-safe error sentence and typed error code, category and retryable facts, no assets and no echo of the request words; its content answers with a conflict. A job that meets an engine in the middle of its restart succeeds on its second try, and its card shows both attempts.
- The signed-in person's Library lists exactly their own made items, each belonging to the request that made it, one item's detail ties back to its job and carries the kept prompt and metadata note, and a download gives the same file. Their Jobs list shows the succeeded, canceled and failed cards without internal workflow or backend fields, one job opens by id, and a job that is not theirs answers not found.
- The whole journey finishes within about a hundred and fifty seconds.

## How to get to it (user POV)

Ask for a picture, speech, a transcript, music or a video from an app, or make one while signed in. Watch the job in Jobs while it waits and runs, open the finished file from the job or from the Library, and read the failure or cancellation on the card when it does not finish.

## Driving it with the harness

```sh
venv/bin/python .agents/skills/verify-azizam/scripts/verify.py media-jobs-from-request-to-file --evidence-dir artifacts/verify-azizam
```

The harness registers two synthetic loopback engines through the operator API: a node-graph engine answering the graph routes (prompt, history, queue, view, upload, system stats) and a voice engine answering speech and transcription. The stand-in records every graph, upload and request it receives and the exact bytes it made, so each claim compares the exact content back, not only its kind or size. What each route answers for each behaviour — finish, hold, fail for good — is one table in `scripts/media.py` that the stand-in engine asks. Every claim is reported, also after the first red one; a red claim prints what was expected and what was seen, with synthetic request words and keys redacted. Waits are for a state, with a limit; there is no network beyond loopback, no real provider, model or GPU.

## Gotchas

- Library items and job cards have no remarks or comments field in the product. The nearest caller-visible notes are the kept prompt, the derived title, the fixed metadata note and the request-history link, so the journey claims those and the absence of a remarks field rather than inventing one.
- Progress is claimed only where the product promises it: 100 on a finished card, and no invented number while a job waits. Engine-reported intermediate percentages depend on the engine's progress channel, which the HTTP stand-in does not drive.
- The gateway looks into a finished film, so the stand-in makes a real one of two seconds, at the size the graph asked for, with `ffmpeg`; without it the journey reports BLOCKED. The film is claimed by its exact size, because the gateway may re-wrap the file on the way out.
- This is not browser or visual proof, and it does not judge model quality, billing, or a deployed service.
