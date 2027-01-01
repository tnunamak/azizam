# The Library on external storage

Status: built, 2026-12-31.

A person can let Azizam keep the Library's files on storage of their own, such as a NAS or an S3-compatible service.
Every new song, picture, video and 3D file is made on this computer first, and then copied there. This computer then keeps
only the files that were used last. Older files come back when somebody opens them.

The owner asked for it on 2026-12-31: "azizam library should probably support external storage too. not sure if we
should use OpenDAL or some kind of general interface", and "make sure it's best in class". About keeping a copy in both places: "A second copy? Why isn't there only one..."

## 1. The promise

1. Every item in a Library has at least one whole, checked copy that Azizam knows of.
2. Making things never waits for the storage. If it is off, new files wait here and are copied later.
3. If a file is only on the storage and the storage does not answer, Azizam says that. It never says that the file is gone.
4. A deleted file is deleted in both places.
5. The files can always come back to this computer.

Azizam does not promise that this is a backup. Most files are only on the storage, and the screen says so and asks for a
backup of it. Two Azizam installations cannot share one Library folder on the storage.

## 2. What others do

Full reports: team research corpus, `research/media-storage/` (five entries, 2026-12-31).

| Lesson | From |
|---|---|
| Record the place per file, not in one global setting. A global switch makes old files unreadable. | PeerTube, GitLab, n8n; against: Dify, Nextcloud's warning on existing installs |
| Copy, prove, change the record, and remove the source last. | PeerTube move jobs, Ente replication, PostHog |
| Do not remove unknown objects by yourself. | Gitea issue 36227: a repair command deleted all attachments |
| Files that are not uploaded yet are not cache. | JuiceFS keeps them in a separate folder; Nextcloud desktop issue 11792 shows the loss |
| Engines and ffmpeg need real local files. | Immich stays with real paths for this reason |
| S3-compatible servers differ. Test the behavior you need. | Garage 2.2 accepts `If-None-Match: *` and ignores it (measured here) |

**Library choice: a small interface of our own, with boto3 under it.** boto3 is already installed through LiteLLM.
OpenDAL (24 MB wheel, dozens of services) and obstore (6 MB) solve a problem that we do not have: many storage
protocols. If a second protocol is ever needed, obstore replaces one file.

## 3. Facts that shaped the design

- One real Library: 5,581 files, 44 GB, about 16 GB more a week. 94% of it is FLAC songs (median 22 MB). The largest
  file is 52 MB.
- A file's name is not always the hash of its bytes. The metadata cleaner replaced the bytes of 122 of these files in
  place (`gateway/prompt_metadata_migration.py:92-130`). The public id stays; the real hash is recorded separately.
- The content route reads the whole file into memory and removes metadata again for each request (`proxy.py:29955`).
  There is no true streaming today, not even from the local disk.
- "The file is not in the folder" means "the file is gone" in many places. The worst is
  `POST /media/remove-missing` (`gateway/me_media.py:485`): it would delete the Library entry of each file that is
  only on the storage. Section 6 lists them.
- `private_io.atomic_write_bytes` does not fsync (`gateway/private_io.py:111`).

## 4. The parts

| Part | What it does | Knows about |
|---|---|---|
| `gateway/library_store.py` | Moves bytes to and from one S3-compatible bucket. Typed errors. | boto3, nothing of the Library |
| `gateway/library_copies.py` | The record of every copy: one table in its own `library_copies.db`, beside the job database, and the only functions that change it. | SQLite, no network |
| `gateway/library_files.py` | The one place that answers "is this file kept, how large is it, give me the real file". Fetches it back when needed. | the two above, the folder |
| `gateway/library_sync.py` | One background thread: copies new files, proves them, removes retired copies, writes the manifest, frees files. | all of the above |

### 4.1 `library_store.py`

```python
class StoreError(Exception):        # .code: unreachable | refused | no_bucket | full | too_large | wrong_bytes | not_there | other
@dataclass(frozen=True)
class Stat:       size: int; sha256: str | None

class LibraryStore(Protocol):
    def put(self, key: str, source: Path, *, sha256: str, size: int) -> None: ...
    def stat(self, key: str) -> Stat | None: ...        # None only for a definite "no such object"
    def fetch(self, key: str, target: BinaryIO) -> str: ...  # streams to target, returns the SHA-256 of what arrived
    def delete(self, key: str) -> None: ...             # an object that is not there is success
    def read_text(self, key: str) -> str | None: ...    # the two small control files
    def write_text(self, key: str, text: str) -> None: ...
    def check(self) -> bool: ...                         # whether the storage refuses wrong bytes itself
```

One PUT per file, streamed from disk, up to 5 GB. A larger file stays here and the screen says so. Every call has a
connect and a read timeout. Path-style addresses. `request_checksum_calculation="when_required"`, plus an explicit
`ChecksumSHA256` on each PUT.

`check()` writes a small object, reads it back, reads a range, sends one with a wrong SHA-256, and deletes them.
It answers true only if the wrong one was refused (`checks_bytes` below).

Object names below the owner's folder: `files/<32 random hex><suffix>`, `library.json` (the Library's id) and
`manifest.json`. The names say nothing about the content.

### 4.2 `library_copies.py`

The table is in a file of its own, not in the job database. The sweep of old inputs holds a write transaction on the
job database while it deletes files, and each delete must change this table: in one file, the delete would wait for
itself. Locks are always taken in this order: a transaction on the job database, the Library lock, a transaction here.

```sql
CREATE TABLE library_copies (
  key          TEXT PRIMARY KEY,   -- new for every upload, written before anything is sent
  library_id   TEXT NOT NULL,      -- which storage, from its library.json
  name         TEXT NOT NULL,      -- the file name in the folder: <public digest><suffix>
  sha256       TEXT NOT NULL,      -- of the real bytes
  size         INTEGER NOT NULL,
  modified_ns  INTEGER NOT NULL,   -- the file's time, given back to it when it is fetched
  clean_version INTEGER NOT NULL,  -- the metadata cleaner's version that passed these bytes
  state        TEXT NOT NULL CHECK (state IN ('sending', 'stored', 'retiring')),
  created_at   REAL NOT NULL,
  proven_at    REAL,               -- the storage confirmed the bytes
  last_sent_at REAL,               -- a request may still arrive for a while after this
  tries INTEGER NOT NULL DEFAULT 0, next_try_at REAL NOT NULL DEFAULT 0, error TEXT
);
CREATE INDEX library_copies_name ON library_copies(name, state);
```

Whether a file is on this computer is not in the table. The folder is the only truth for that. "Kept only on the
storage" = a `stored` row of the connected Library and no local file. Rows of another storage say nothing about this one.

The transitions are those of the [model](library-storage-tla/README.md), with the same names:

- **PlanUpload**: a file here without a `sending` or `stored` row for its present hash gets a row and a new key.
- **Prove**: the storage reports the same size and SHA-256 (or the whole object was read back and hashed, when
  `checks_bytes` is false). The row becomes `stored` and older rows of that name become `retiring`, in one transaction.
- **GiveUpUpload**: other bytes are in the folder now, so the row becomes `retiring`. A file that is *missing* is no reason:
  the Library retires the rows of what it deletes, so a disk failed or the folder is not mounted. The thread then looks
  whether the upload arrived after all, for 24 hours, because that can be the only copy left.
- **Delete**: when the last claim on a file goes, all its rows become `retiring` in the database first. Then the local
  file and the sidecar go.
- **Forget**: a `retiring` row leaves the table when the storage says "not there" and its last upload attempt is more
  than 24 hours old, and the manifest there is without it. A late upload can then not leave a deleted file behind, and
  the next start does not take the manifest for newer than this table.

### 4.3 `library_files.py`

```python
def stat(path) -> Kept | None                # size and time, here or on the storage; None: kept nowhere
def kept(path) -> bool
def here(path: Path) -> Path                 # the same path, after the file was fetched if it was away
def read(path: Path) -> bytes                # the same, and its bytes
def names(folder, listed) -> frozenset[str]  # the names in the folder and those on the storage
def stored_name(folder, digest) -> str | None
def let_go(path: Path) -> None               # before a delete: the stored copies go too
```

`path` is the file's place in the folder, as `asset_cache_path` returns it: for a file that is away, the record gives the
ending. With no storage connected, each function says what the folder alone says. `here` and `read` can take seconds, so
they never run on the event loop. A file that cannot be opened raises `FileAway`, whose sentence reaches the person in an
answer, in a job that fails, and in a tool. `here` also notes that the file is used, so that it is not freed for a day.

Fetching back: one fetch per file however many ask; to a temporary name in the same folder; the free space is checked
first; size and SHA-256 must match the row; under the Library lock it looks again that the row is still `stored` and
then renames. If the storage does not answer: `library_storage_unreachable`, 503, "Your storage does not answer, so this
file cannot be opened now. It is still in your Library."

A storage that is switched off must not hold up the rest of Azizam. When no connection could be made, readers get that
answer at once for the next 30 seconds; one slow or broken answer does not count. The copier and a restore always try.
Previews are made on three threads of their own, for a page asks for dozens, and each can have to wait for its file.

If the storage says "no such object": first read `library.json`. If its id is not ours or is missing, this is the wrong
place, and nothing is concluded about any file. Otherwise the item says "Your storage no longer has this file." Its
entry stays, and only the owner can remove it.

### 4.4 Which files are copied

Every stored media file and uploaded model file, after the metadata cleaner passed its present bytes at the present version
(the cleaner's own table says so). So no copy ever holds a prompt. Sidecars and thumbnails are not copied one by one and
are never freed: they are 1.2 MB and 5 MB.

What cannot be copied stays here and is counted for the screen (`Held`): a file above 5 GB, and a file that the cleaner
cannot read. The second kind is tried again after an hour.

### 4.5 The manifest, and a new computer

After changes, at most every five minutes, the thread writes `manifest.json`: for each stored file its name, key, hash,
size, and its sidecar. It holds no prompts and no keys. A retired copy is taken out of the manifest before it is deleted.
Only when the storage refuses the new manifest (it is full), the delete goes first, for that makes the room. Until the
manifest is written, a restore would name that file as lost.

A step of a pass that fails does not stop the steps after it: on a full storage, deletes and freeing go on.

A start of the gateway that cannot read which storage is connected fails, before anything looks at Library files. If it
went on, every file that is away would look deleted.

`python -m gateway.library_restore --address … --bucket … [--folder …] [--region …] [--give-to EMAIL]` on a new
installation reads the manifest, writes the sidecars and the table rows, takes over the Library id, and checks that the
storage has every file, byte for byte: by the storage's own checksum, or by reading the file when it reports none. With `--everything-here` it brings them all to this computer and keeps them there. It names each file
that is not in the Library again and can be run again. A file that is there already with other bytes gets
the name `before-restore-…` beside the restored one; in its place, the copier would take it for the newer version and retire
the good copy. Those files are renamed, and the sidecars and rows written, after nothing can refuse the place any more
and before it counts as connected. So a place that is refused changes nothing. A restore that breaks off later (the disk is
full, the power fails) can leave renamed files and sidecars; it loses nothing on the storage, a gateway can start after it,
and the next run names every file it put beside.

The list can be five minutes behind the table, and the table can come from an old backup. A key that the table does not
know proves that the table is the older one, and the listed copy counts. A key that it does know proves that the table was
there when that copy was made, so what it says since (replaced, deleted) stands.

A sidecar that is missing or damaged here stays in the list with its key; it is never given to a newer copy of that name,
because the same content can be deleted and made again by another person. A damaged entry of the list is skipped by the copier and by the restore alike, and the copier
keeps such a list under another name before it writes a new one. When a gateway starts and the list names objects its table
does not know (the databases are lost, or from an older backup), it changes nothing there and asks for a restore. `--give-to` names the person who gets the files of
people with no account there, also when an earlier run left them without one. The list comes from outside: it is checked
before anything is connected, and the cleaner of the new installation looks at every file again. A delete reaches the storage with the next pass, within about 30 seconds when the storage
is on. If the computer dies before that, the restore brings the deleted file back; nothing can record it there while the
storage is off, so the command says so. Without the databases, prompts, jobs and accounts
are not restored, and the command says so. An installation that finds another Library's `library.json` refuses to use the
place; only the restore takes it over. Connecting reads that file before it writes anything there. A new address, bucket or
folder is refused while a file that is only on the present storage is not at the new place too. Each such file is
proven there as after an upload.

## 5. One copy, and where it is

The storage is the Library's home. This computer holds what is not there yet, and up to N GB of the files that were used
last. The owner sets N, or "Everything". A storage that is connected for the first time starts with 10 GB.

**Freeing** (`LibrarySync._free`, `LibraryFiles.free`) is the last step of a pass. While the files here are more than N GB,
the one that was not used for longest goes, if all of this holds:
- It was not used for 24 hours. A use is a call of `here` or `read`; after a restart of the gateway, the time since when
  its bytes are in the folder counts. So a reader has a day between asking for the path and opening it.
- Its row is `stored` and is about the bytes that are here. The manifest lists it, so a new computer can find it.
- The whole stored copy was just read back and has the row's hash. What is here is not hashed again: if the disk damaged it
  without changing its size and time, the stored copy is the good one.
- Under the Library lock, the file, its row, the connection and the last use are still the same.

Uploaded model files always stay and do not count: engines read them from the folder themselves. Sidecars stay too.

**A copy that is not whole** is found at that moment, while the file is still here. The same bytes are sent again to the
same key, and an hour later the file is looked at again.

**Everything** brings all files back, and then the storage can be disconnected. That is refused while a file is only
there. A lock (`LibraryFiles.staying`) keeps a file from being freed between that check and the end of the connection.

**A new version of the metadata cleaner** has to see every file. Files that are away come back a minute's work at a time,
are cleaned and copied, and are the first to go again, also when the cleaner wrote them anew. While the files here are more
than 1 GB over the owner's limit, or the disk is nearly full, no more come.

**Rollback.** A build without `gateway/library_files.py` takes a file that is away for a missing one. So
`scripts/rollback_readiness.py` refuses such a target while a file is only on the storage.

**Not built:** moving to another storage with progress and cancel (today: choose Everything, disconnect, connect the other
one); reserving disk space over several fetches at once; proving copies again from time to time.

## 6. Places that read "not in the folder" as "gone"

Each one asks `library_files` instead.

| Place | Today, for a file that is only on the storage |
|---|---|
| `gateway/me_media.py:485-632, 666-712` | "Remove missing" deletes the entry and its job |
| `gateway/me_media.py:868-904, 1477-1498` | the item disappears from the Library |
| `gateway/me_media.py:1595-1650` | "Asset file is missing or expired" |
| `gateway/me_media.py:910-967`, `gateway/media_input_assets.py:97-109` | a delete leaves the stored copy behind |
| `gateway/media_input_assets.py:53-95` | input refused; the claim check says "no claim" |
| `gateway/thumbnails.py:54-82` | no preview, although the preview file is here |
| `gateway/generated_media_retention.py:521-562` | takes a file that is away for a deleted one, so an engine's original can be removed |
| `gateway/adapter_upload.py:345-386, 563-698` | an uploaded model disappears from the pick-lists |
| `gateway/prompt_metadata_migration.py:183-269` | cleaning is reported complete while a stored copy was not looked at |
| `gateway/output_availability.py` | a job says that its result is gone |
| `gateway/engine_protocol/media.py` | an engine does not get its input file |
| `proxy.py`: 26 uses of `asset_cache_path` | 404, or a size of 0 |

**How we know that none was missed:** existing Library, media, input and job tests run a second time with every file only on
a storage: `scripts/run-hermetic-pytest.sh -p tests.support.library_away tests/test_me_media.py …`. The plugin moves the
files away before each request, and fails a test in which a file is fetched on the event loop. A test that looks in the
folder itself fails there for that reason only, so its result is read, not counted. The faults it found have tests of
their own in `tests/test_library_files_away.py`.

"Remove missing" still refuses to run when the folder holds no media at all, whatever the storage holds: that is how an
unmounted disk looks.

## 7. The screen

Settings > Library > **Where files are kept**.

- "This computer: 10 GB, 1,204 files. Keeps the files you used last. The others open from your storage." With the choice
  "Up to 10 GB" … "Everything".
- "Your storage: all files are there: 5,581 files, 44 GB" / "3 GB still to copy" / "does not answer since 2:10 PM. New files
  are safe here."
- "4,377 files are only on this storage, so make sure it has a backup. To disconnect it, first keep everything on this
  computer." / "… are still coming back to this computer."
- **Connect storage**: Address, Bucket, Folder, Access key, Secret key, and **Test and connect**. "Works with
  S3-compatible storage such as Garage, SeaweedFS, Backblaze B2, Cloudflare R2 and Amazon S3."
- Each failure is its own sentence: no answer at this address; the keys were refused; there is no such bucket; this place
  belongs to another Azizam; the storage is full.

The keys live in the encrypted secret store. The screen uses `GET`, `PUT`, `PATCH` and
`DELETE /admin/api/operator/library-storage`;
only the owner may, a change needs a recent sign-in, and a restore is a command (P21).

## 8. Expect it to work because

- **The rules hold in every order of steps.** The model covers late requests, crashes, cleaning, deletion and re-making:
  24,930 states, no violation. Four likely shortcuts each fail in it.
- **The likeliest wrong assumption was tested on a real server.** Garage 2.2 refuses a PUT with a wrong SHA-256 and reports
  the right one afterwards. A server that does not is detected by `check()`, and its copies are read back.
- **Fetching whole files is fast enough for these sizes.** A 22 MB song needs about 0.3 s on a healthy home network.
- **The one step that cannot be undone, the unlink, comes after the whole stored copy was read back.** Each thing that can
  happen during that reading has a test.

## 9. What was argued and rejected

Three models answered alone and then attacked one proposal (2026-12-31).

| Rejected | Why |
|---|---|
| The object is named after the file's hash | A late delete removes a newer upload. Shown by the model. |
| Owners and makers move into the table now | A different change. Sidecars stay small, local and in the manifest. |
| One row per file name | A cleaned file has two versions for a while. One row per upload covers it. |
| Two copies of everything, here and on the storage | The disk of this computer fills up all the same, and a NAS has its own backup. |
| Signed direct links from the storage | The access check, metadata modes and the phone's network all need Azizam in between. |
| Automatic removal of unknown objects | Gitea 36227. The table already knows every object that Azizam wrote. |

**Still disagreed:** one member wants to stream ranges straight from the storage. The others prefer to fetch
the whole file. Decision: fetch the whole file, and measure. If a song takes longer than two seconds to start in one of
twenty plays on a healthy network, streaming is added inside `library_files.py`.

## 10. Tests

1. `library_copies.py` against the model: random orders of the same steps, on real SQLite, with the three invariants.
2. Kill the process at each step of storing, proving, deleting and fetching. Restart. Check the invariants.
3. A test storage that is slow, off, full, refuses keys, loses an object, ignores wrong hashes, or is an empty new bucket.
4. The "away" run of the existing tests (section 6), and the permanent tests of what it found.
5. Restore on an empty installation.
6. Garage itself, with files whose name and hash differ.
