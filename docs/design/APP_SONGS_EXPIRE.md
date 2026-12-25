# Songs that an app made: a lasting ID, a confirmed "keep", and an end for the rest

Status: design. The decision, the readers and the pass exist with tests and are connected to nothing. Step 1 is useful without the rest, also if
nothing ever expires. Expiry ships switched off; the owner switches it on per app.

## Step 1: a lasting ID and a confirmed "keep"

An app that makes a song gets the sound and nothing else. It cannot name that song later, ask for it again or say "keep this one". An app that
saves a smaller copy and drops the original may leave the only lossless copy here without knowing it. After this step it can say "keep"
while it makes the song, and it is told whether that worked.

**The ID.** `POST /v1/audio/generate` stores the song before it answers, but the answer does not name it. It gets the header `x-asset-id`,
as the 3D routes have. An app cannot work the ID out from the file: the stored copy and the delivered copy carry different notes about their origin, so their
bytes differ. The ID lasts as long as the file, and never comes to mean another file, because it is made from the content. A queued job already
names it in its result (`asset_id`).

**The mark.** Each owner has one of three states for a file:

| State | Set by | Meaning |
|---|---|---|
| kept | `"keep": true` | Azizam never removes it by itself. The owner can still delete it. |
| thrown away | `"keep": false` | May go, if the owner of this installation switched expiry on for the app. |
| unmarked | nothing said | Stays, unless the owner of this installation chose otherwise for this app. |

- **While it is made:** `"keep": true` in the body of `/v1/audio/generate` or of a media job. The mark is written together with the owner, so there is no
  moment in which the song is stored and unprotected, and a lost answer does not lose the protection. A value that is not true or false is a 400 before any work.
- **Later:** `PUT /v1/assets/{id}/keep` with `{"keep": true}`. Same access rule as `DELETE /v1/assets/{id}`: only an owner, and the same 404 for a file that is
  unknown, gone or not theirs.
- **Read it:** `GET /gateway/v1/assets/{id}` says `keep` (true, false or null: unmarked) for the caller, and `expires_at` (null: never).

**Confirmed means read back.** The answer says `x-asset-keep: true` (`"keep": true` for the PUT and in a job's result) only after the mark was written to the disk and read
from the file again. `_write_asset_metadata` hides a failed write today, and the write does not wait for the disk; the mark needs a write that does
both. If the mark cannot be confirmed, a song that is ready is still delivered, without that header, and the PUT answers 503 `keep_not_saved`.
The app then asks again. A repeated PUT changes nothing.

**For an app that drops its original:** send `"keep": true`, save the ID, and drop the original only after `x-asset-keep: true`. No header means not confirmed.

Tests for this step: the ID in the header opens the same sound; the mark is there when the answer is lost; a full disk and a failed write
never give a confirmation; the same bytes stored again keep the mark; one owner cannot set or see the mark of another; an unknown value is refused.

## What people notice

An app can make hundreds of songs a day, and nothing ever removes them, so the disk fills. The owner can now say for an app:
"Remove the songs it threw away after 7 days." Before it is switched on, the page says how many songs and how much space that is now,
and shows the songs. Nothing goes in the first 24 hours after switching on or after shortening the period.

A song that will go shows "Goes on 1 January" and a **Keep** button in the Library. After that day it is gone like any
deleted item: file, words and Library entry; its request stays in the activity list without them, as after any delete. An app that asks for it hears
the same 404 as for any deleted file: a special answer would tell a stranger that the file once existed. A song that a person made never expires.

## What expires

Every line must hold. Anything unknown, missing or unreadable means: it stays.

- It is audio, and it is the result of a job or request (an uploaded file is not).
- Every owner in its sidecar is an app with this rule switched on. A person's key, a personal app, the Try app or an owner we
  cannot name keeps it. With several apps the longest period counts.
- No person made it, by the same answer the Library uses: `content_makers.row_makers` over the sidecar, the creating job and its receipt.
  No creating record found means the maker is unknown, so it stays. (Measured on a real Library of 1,747 songs: the creating job names the app
  and no person for every song of the service apps that fill it, also for those stored before `claims` existed.)
- Every owner threw it away (`"keep": false`). For an app that only makes test files and cannot say so, the owner can choose that its unmarked files go too
  (`"unmarked": "expire"`). Without that choice an unmarked file stays.
- Nobody marked it to keep, nobody shared it, and no job, lease or pending marker holds it (`media_input_leases`).
- It is older than the period, counted from the newest of: each owner's `claims` time, the file's own time, the end of its creating jobs.

The rule is per app and off for every app, because people also make songs through apps that do not say who asked. An app without a rule never loses a file
by this, whatever its marks say. That is the setting for an app whose files are somebody's work.

**Duplicates** are not a reason yet. The same bytes are already one file. Two files with the same sound but different notes would need proof that the decoded
sound is equal, and that the one that stays is marked to keep. Until that is built, a duplicate is judged like any other file.

## How the mark is stored

`keep` belongs to one owner, beside the time in that owner's `claims` entry of the sidecar. One owner's mark never speaks for another, and
any mark of any owner keeps the file. Today `asset_claims.record` rebuilds an owner's entry from time and name, which would lose the mark each time
the same bytes are stored again; it must carry `keep` over, and only an explicit "do not keep" may clear it. A `keep` value that is not
true or false counts as kept.

- An app: as in step 1.
- A person who may see the song in the Library: the **Keep** button, the same store.
- The same bytes made again: the owner's mark stays, and the time starts again.

An app learns the rule without being told: every answer that names a song says when it goes.

## Removing

A pass runs once a day at a quiet hour, at most 200 songs, so a wrong setting is noticed before it has done much. The Library folder must be
the recorded one before the pass and before each song (`_require_media_folder`, which never adopts a folder). A folder that is missing, empty or
another one ends the pass. **A drive that is away never makes an entry look missing, and never makes one expire.**

For one song (`gateway/app_expiry_pass.py`):

1. **Intend.** Commit a row in `asset_expiry` (asset id, size, state `removing`).
2. **Decide again and remove**, in one write transaction on the jobs database and under `CACHE_MUTATION_LOCK`: read the facts and the rule again. If the song
   no longer expires, drop the row and remove nothing. Otherwise remove the file, then its sidecar and thumbnail. A new hold on a file needs the same write lock,
   so it lands before the decision, which sees it, or after the file is gone. This is the pattern of `MediaInputLedger.discard_unheld`, and holds need no new rule.
3. **Finish.** Delete the words and request history linked to the file (`prompt_memory.delete_asset`), write the audit line, set the row to `done`.

A person's own delete takes the file lock first and the database second. The pass holds the database first, so it never waits for the file lock:
if the lock is taken it lets go of the database and tries again for a few seconds, and otherwise leaves the song for the next day.

After a stop, the next pass takes each row that says `removing` and repeats steps 2 and 3. A file that is already gone only needs the rest; one that was
made again or saved stays, and its row is dropped. Rows that are `done` are deleted after 30 days; until then they are what the owner's page counts.

### What the code that connects the pass must guarantee

Each line needs a test before the setting can be switched on.

- **One at a time.** Only the gateway process runs the pass, and only one pass runs. The gateway already holds a lock for its whole life
  (`gateway/private_tmp.py`), so a lock inside the process is enough. No command removes songs.
- **The clock.** A clock that jumped forward must not age songs. The pass runs at the earliest an hour after the start, and only if the wall clock and
  the monotonic clock have moved by the same time since then (within 5 minutes). Otherwise the hour starts again.
- **Keep is true when we say so.** The mark is written under `CACHE_MUTATION_LOCK` and read back; `_write_asset_metadata` hides a failed write, so
  without the read a full disk would answer "kept" for a song that then goes. The write also reaches the disk before the answer (`fsync` of the file and its
  folder): a power cut must not bring back an older "do not keep".
- **The remover** deletes the file first, then thumbnail and sidecar, raises on any failure, and never writes to the jobs database.
  It is not the Library's `conservative_asset_deleter`, which does.
- **The folder** check is `_require_media_folder` against the recorded folder. It never adopts one.
- **`since`** is set by the server when the rule is switched on or shortened, never taken from the request.
- **An app that changes** its kind or its rule is read again for each song; the pass keeps no copy.

## Settings

`library.app_expiry`: `{app_id: {"days": 7, "since": <time it was switched on or shortened>, "unmarked": "keep"}}`. No entry means never.
`unmarked` is `keep` (default) or `expire`; changing it to `expire` sets `since` again. In the page of the app
under **Apps & keys**, in the admin API and in the CLI. Allowed: 1 to 365 days.

Pictures, videos and 3D files follow the same rules and get the same ID and mark. They come after songs, each with its own count by hand on a real Library, because
nearly all of the space is songs. Not part of this: a size limit, moving files to another drive. A size limit is left out on purpose: with it, one busy
app would push out the songs of a quiet one.

## Proof before it is switched on

1. For each line of "What expires": a test in which only that line fails, and the song stays.
2. Keep pressed, a share made, a job started or the same song made again between choosing and removing: the song stays.
3. Folder away, empty or replaced: nothing is removed and no entry changes.
4. The pass is killed after each step and between the file, the words and the row; the next start ends in a clean state.
5. A dry run on the real Library (reads only) names the same songs as a count made by hand.

## Expect it to work because

It adds a decision, not a new way to delete: the file, words and claims go through the path that people's own deletes use and that is already
tested for shared files. The likeliest wrong assumption is that a stored song tells us whether a person made it. Where it does not, the
song stays, and the rule is off for every app until the owner has looked at the list.

## Order of building

1. The lasting ID and the confirmed mark (step 1). It removes nothing and can go live alone.
2. The decision and the dry run (`gateway/app_expiry.py`, `gateway/app_expiry_facts.py`; built). The dry run on the real Library equals the count by hand.
3. The Keep button in the Library.
4. The removal (`gateway/app_expiry_pass.py`; built, not connected), then the page.
5. The other kinds of media.
