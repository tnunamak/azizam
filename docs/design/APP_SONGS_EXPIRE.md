# Songs that an app made expire by themselves

Status: design. Not built. It ships switched off; the owner switches it on per app.

## What people notice

An app can make hundreds of songs a day, and nothing ever removes them, so the disk fills. The owner can now say for an app:
"Remove its songs after 7 days, unless they are kept." Before it is switched on, the page says how many songs and how much space that is now,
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
- Nobody marked it to keep, nobody shared it, and no job, lease or pending marker holds it (`media_input_leases`).
- It is older than the period, counted from the newest of: each owner's `claims` time, the file's own time, the end of its creating jobs.

The rule is per app and off for every app, because people also make songs through apps that do not say who asked.

## Keep

`keep` belongs to one owner, beside the time in that owner's `claims` entry of the sidecar. One owner's mark never speaks for another, and
any mark of any owner keeps the file. Today `asset_claims.record` rebuilds an owner's entry from time and name, which would lose the mark each time
the same bytes are stored again; it must carry `keep` over, and only an explicit "do not keep" may clear it. A `keep` value that is not
true or false counts as kept.

- An app: `"keep": true` in the request that makes the song, or `PUT /v1/assets/{id}/keep` with `{"keep": true}` later. Same access rule
  as `DELETE /v1/assets/{id}`: only an owner. The answer and `GET /gateway/v1/assets/{id}` say `keep` and `expires_at` (null: never).
- A person who may see the song in the Library: the **Keep** button, the same store.
- The same bytes made again: the owner's mark stays, and the time starts again.

An app learns the rule without being told: every answer that names a song says when it goes.

## Removing

A pass runs once a day at a quiet hour, at most 200 songs, so a wrong setting is noticed before it has done much. The Library folder must be
the recorded one before the pass and before each song (`_require_media_folder`, which never adopts a folder). A folder that is missing, empty or
another one ends the pass. **A drive that is away never makes an entry look missing, and never makes one expire.**

For one song:

1. **Intend.** In one write transaction of the jobs database: no lease, ingest marker or unfinished job holds the file, and the rule is on and past its
   24 hours. Then write a row in `asset_expiry` (asset id, the newest store time that was judged, state `removing`). From here
   on a new lease on this file is refused as "not there" by the same transaction rule that `discard_unheld` relies on.
2. **Decide again and remove.** Under `CACHE_MUTATION_LOCK`: read the sidecar and the rule again. If a mark, an owner, a maker or a newer store time has appeared,
   remove nothing and delete the row. Otherwise remove through `me_media.remove_asset` for exactly the owners just read, inside the same hold of
   the lock, with the actor "Azizam" and the reason "expired" in the audit list.
3. **Finish.** Delete the words and request history linked to the file (`prompt_memory.delete_asset`, safe to repeat), then set the row to `done`.

The order "database first, then the file lock" is the one the input leases already use. The transaction of step 1 is committed before the lock is
taken, because the removal opens its own transaction on the same database.

After a stop, the next start takes each row that says `removing` and repeats step 2 and 3. Both can be repeated: a file that is already gone
only needs step 3; a file that was made again has a newer store time, so its row is dropped and it stays. Rows that are `done` are
deleted after 30 days; until then they are what the owner's page counts.

## Settings

`library.app_expiry`: `{app_id: {"days": 7, "since": <time it was switched on or shortened>}}`. No entry means never. In the page of the app
under **Apps & keys**, in the admin API and in the CLI. Allowed: 1 to 365 days.

Not part of this: pictures, videos, 3D files, a size limit, moving files to another drive. A size limit is left out on purpose: with it, one busy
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

First the decision and the dry run (`gateway/app_expiry.py`: pure function over facts, plus the readers), then keep, then the removal, then the page. The
dry run on the real Library is compared with the count by hand before the removal code is merged.
