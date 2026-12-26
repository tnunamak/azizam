# What a person sees of work in progress

Somebody who makes a picture, a video or a song always sees what happens to it. This page says which states a job can
be in, what the page shows in each, and where each fact lives. A fact has one home; a screen reads it and never keeps a
second answer.

## States

The gateway's job record says the state. `web/src/components/jobs/job-view.ts` turns it into one of five words, and
every screen (Try, Home, Library, the notice) reads a job through it.

| State | The record | The page shows |
|---|---|---|
| waiting | `queued`, or `running` with no start seen | "Waiting its turn", its place if known, no bar, Cancel |
| being made | `running` with `making_started_at` | the time so far, the usual time if known, a percentage only from the engine, Cancel |
| ready | `succeeded` | the result |
| failed | `failed` | the reason, "Try again" with the person's words, Dismiss; it stays for seven days |
| canceled | `canceled` | that it was canceled, "Make it again" |

"Stopping" is a job whose cancel was asked for and which has not ended.

## Where each fact lives

| Fact | Home | Not |
|---|---|---|
| state, reason, start, end | the job record (`gateway/media_jobs.py`, read by `gateway/job_times.py`) | receipts, the page |
| what was asked for | the person's request history (`kept_requests`) | the job record: it never holds words |
| the photo that was sent | the browser tab that sent it | the gateway does not keep it |
| how long it usually takes | the workflow's `typical_seconds`; without one, its own last runs | a list in code |
| what it makes ("music", not only "audio") | the workflow's `capability` | the job's intent, which says only the kind of file |
| until when chat is paused | the running mode (`gateway/engine_modes.py`) | a guess from the time already off |

## Words of a job, on every device

Request history already keeps what a person sent for seven days, for that person only, "so you can check it and run it
again". What was missing is the way from a job to its record. The job store tells the open request which job it
created (`request_history_slot.observe_job`), and the record is written with that `job_id`. The person's job list then
carries `history_id`, and the page reads the record through the existing route with its existing checks.

So nothing new is kept: history that is off, a request with "forget", an expired or a deleted record give no
`history_id`, and the page says nothing about words it does not have. The tab that sent the work still knows its words
and its photo first, because history can be off and never holds the photo.

"Try again" from the tab that sent the work sends it again. From any other device it fills in the form and waits for
Run: the photo may be missing, and a removed link or key must be typed again.

## Cancel, from every screen

The page cancels with the person's own sign-in (`POST /me/api/jobs/{job_id}/cancel`), not with the key of Try. The
rule is the one that lets the person read the job: the maker stamped on it. So work that another app or an assistant
started for a person can be canceled by that person, and nobody else's can. A job that has already ended answers 409,
and the page then shows how it ended.

## Usual time

`typical_seconds` in a workflow is the owner's word and wins. Without it, the usual time is the median of the last
twenty finished runs of that workflow, from the engine's start to the end. It is told only when there are at least
three runs and the middle half of them lies within a factor of two. A workflow whose runs differ more (a long video of
10 or of 60 seconds) gets no number, because any number would be wrong for most of them.

## Expect it to work because:

The likeliest wrong assumption is that a job can be matched to its history record. Matching by receipt id does not
hold: history takes the receipt whose path is the request's route, while songs, declared operations and workflow runs
give their jobs request ids of their own. So the design does not match afterwards. Every route makes its job with one
function, `media_jobs.create`, inside the request that history is capturing, and the capture is already carried by a
context variable that the receipt store uses in the same way. One call there covers every route, also later ones;
`tests/test_job_history_link.py` sends a real request to the song, picture and video routes and checks the job it names.

The second assumption is that a kept request can fill in the form again. Try reads and writes each field through one
pair of functions (`readWorkflowInputValue`, `setWorkflowInputValue`), so a sent body is read with the first and
written with the second; a form's text fields are turned back into numbers and switches by the type of the input.
