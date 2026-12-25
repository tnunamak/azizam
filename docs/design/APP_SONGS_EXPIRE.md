# Songs that an app made expire by themselves

Status: design. Not built. It ships switched off; the owner switches it on per app.

## What people notice

An app can make hundreds of songs a day, and nothing ever removes them, so the disk fills. The owner can now say for an app:
"Remove its songs after 7 days, unless they are kept." Before it is switched on, the page says how many songs and how much space that is now,
and shows the songs. Nothing goes in the first 24 hours after switching on or after shortening the period.

A song that will go shows "Goes on 1 January" and a **Keep** button in the Library. After that day it is gone like any
deleted item: file, words, thumbnail and Library entry. An app that asks for it hears 404 `asset_expired`: "This song was removed after 7 days, as set
for this app." A song that a person made never expires.

## What expires

Every line must hold. Anything unknown, missing or unreadable means: it stays.

- It is audio, and it is the result of a job or request (an uploaded file is not).
- Every owner in its sidecar is an app with this rule switched on. A person's key, a personal app, the Try app or an owner we
  cannot name keeps it. With several apps the longest period counts.
- No person made it, by the same answer the Library uses: `content_makers.row_makers` over the sidecar, the creating job and its receipt.
  No creating record found means the maker is unknown, so it stays.
- Nobody marked it to keep, nobody shared it, and no job, lease or pending marker holds it (`media_input_leases`).
- It is older than the period, counted from the newest time an owner stored it (`claims`, else the file's own time, whichever is newer).

The rule is per app and off for every app, because people also make songs through apps that do not say who asked.

## Keep

`keep` belongs to one owner, beside the time in that owner's `claims` entry of the sidecar. One owner's mark never speaks for another, and
any mark of any owner keeps the file.

- An app: `"keep": true` in the request that makes the song, or `PUT /v1/assets/{id}/keep` with `{"keep": true}` later. Same access rule
  as `DELETE /v1/assets/{id}`: only an owner. The answer and `GET /gateway/v1/assets/{id}` say `keep` and `expires_at` (null: never).
- A person who may see the song in the Library: the **Keep** button, the same store.
- The same bytes made again: the owner's mark stays, and the time starts again.

An app learns the rule without being told: every answer that names a song says when it goes.

## Removing

A pass runs once a day at a quiet hour and handles one song at a time:

1. The Library folder must be confirmed (`media_folder_state`). A folder that is missing, empty or another one ends the pass. **A drive that is
   away never makes an entry look missing, and never makes one expire.**
2. Under `CACHE_MUTATION_LOCK`, read the sidecar, the claims, the leases and the rule **again** and decide again.
3. Remove by the one path that every delete takes (`me_media.remove_asset`), released for all the owners that were just checked, with the actor
   "Azizam" and the reason "expired" in the audit list. There is no second way to delete a file.

At most 200 songs in one pass, so a wrong setting is noticed before it has done much; the page then says how many wait for tomorrow. The
owner sees the last pass: when, how many, how much space.

A stop at any point leaves whole songs: each is removed or not. The next pass decides from the files again; nothing is remembered in memory.
A song whose file went but whose words did not (a crash between them) is finished by the same path, because it runs for entries whose file is gone and
whose expiry is on record.

## Settings

`library.app_expiry`: `{app_id: {"days": 7, "since": <time it was switched on or shortened>}}`. No entry means never. In the page of the app
under **Apps & keys**, in the admin API and in the CLI. Allowed: 1 to 365 days.

Not part of this: pictures, videos, 3D files, a size limit, moving files to another drive. A size limit is left out on purpose: with it, one busy
app would push out the songs of a quiet one.

## Proof before it is switched on

1. For each line of "What expires": a test in which only that line fails, and the song stays.
2. Keep pressed, a share made, a job started or the same song made again between choosing and removing: the song stays.
3. Folder away, empty or replaced: nothing is removed and no entry changes.
4. The pass is killed after each step; the next one ends in a clean state.
5. A dry run on the real Library (reads only) names the same songs as a count made by hand.

## Expect it to work because

It adds a decision, not a new way to delete: the file, words and claims go through the path that people's own deletes use and that is already
tested for shared files. The likeliest wrong assumption is that a stored song tells us whether a person made it. Where it does not, the
song stays, and the rule is off for every app until the owner has looked at the list.
