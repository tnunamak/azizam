# Library copies, model-checked

`LibraryCopies.tla` is a small model of one Library file and its copies on external storage
([design](../LIBRARY_STORAGE.md)). It holds the parts where the order of events matters: requests that arrive late, a
crash, the metadata cleaner that replaces bytes, a deletion, and the same content made again.

Run one file (no Java needed):

```
npx -y everystate@0.4.2 -config LibraryCopies.cfg LibraryCopies.tla
```

What is checked:

- `NeverLost`: every item in a Library has one whole copy of its current bytes that Azizam knows of.
- `DeletedStaysDeleted`: a deleted file never comes back to this computer.
- `NothingForgotten`: nothing lies on the storage server that Azizam does not know of, so nothing deleted is left there.

| File | What it shows | Result |
| --- | --- | --- |
| `LibraryCopies.cfg` | the rules as designed: three uploads, two versions of the bytes, made twice | passes, 24930 states |
| `broken-reused-key.cfg` | the object is named after the file, so a late delete removes the new upload | breaks `NeverLost` |
| `broken-free-any-copy.cfg` | freeing the local file because some copy is stored, without comparing the bytes | breaks `NeverLost` |
| `broken-fetch-no-recheck.cfg` | publishing a fetched file without looking again whether it was deleted | breaks `DeletedStaysDeleted` |
| `broken-forget-early.cfg` | forgetting a retired object while its upload can still arrive | breaks `NothingForgotten` |

Each broken file must fail. If one passes, the model no longer looks at that mistake.

Not in the model: a storage server that loses or damages a stored object, a wrong or recreated bucket, a full disk, and
several people who own one file (the sidecar decides when the last claim goes).
