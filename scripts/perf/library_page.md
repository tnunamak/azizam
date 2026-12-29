# What a Library page has to read

Opening another page reuses the metadata of unchanged files. The gateway still checks each file version on every use and decides what the signed-in person can see on each request. A change of maker, a picture with a new date and a deletion all affect the next page.

## Warm pages

Run `./venv/bin/python -m scripts.perf.library_page --items 566` and repeat with 1000, 5700 and 30500. The script makes a temporary family and calls the listing in a request scope. It uses the gateway's catalog, direct paths for the fixture's known formats and placeholder links. Times exclude fixture creation, HTTP, session validation and signing. The route test in `tests/test_library_perf.py` compares the small fixture through HTTP with this direct call.

In the three job-heavy fixtures the first person has the listed count below. The other has a separate history of 1,000, 6,300 or 29,500 ordinary files. There are multi-file jobs, unrelated receipts and prompts for a third of the files. In a shared App owned by the second person, the first made the same video twice. The examples also include a hidden sibling, a deletion that leaves another person's item, an upload with an embedded date, a poster, an input and its output.

The 566-item fixture has 5,016 media files and their sidecars. Of those, 4,507 came from an API without a job, including 141 files with a nonstandard suffix. The viewer passes the initial owner-key check on 4,000 files with no recorded maker. The receipt names another person for all 4,000. The other 507 API files name the viewer as maker.

For the comparison below, I alternated the original listing at `d287ed726` with the new listing at `e897c27f6` on the same files and checked the complete responses for equality. I used each revision's gateway filename and sidecar functions instead of the fixture shortcuts. The original gateway builds a catalog provider on each call. A caller that keeps the original provider between requests can get much faster single-item reads than that baseline. The table shows median wall times in milliseconds on one Linux host with CPython 3.12. I ran three warm pairs in the API case, nine pairs at 1,000 and 5,700, and one complete pair at 30,500. I primed both versions first except at 30,500, where I primed the new reader.

| Work | Before | After | Speedup |
|---|---:|---:|---:|
| 566, page outside a request | 3,450 | 292 | 11.81× |
| 566, page in a GET request scope | 989 | 259 | 3.81× |
| 566, one upload outside a request | 203 | 8.7 | 23.3× |
| 566, one upload in a GET request scope | 208 | 3.4 | 61.9× |
| 1,000, page in a GET request scope | 206 | 69 | 2.97× |
| 5,700, page in a GET request scope | 1,228 | 434 | 2.83× |
| 30,500, page in a GET request scope | 22,240 | 4,027 | 5.52× |

The 30,500-item timing was especially sensitive to disk load. CPU times were 10,765 and 2,610 ms. The first pair finished before the sandbox timeout. A second run reached its time limit before completing another pair, so this row is a single observation.

A GET already shared one receipt connection. Outside a request, the number of receipt connections fell from 4,508 to three. In both modes the 4,508 receipt queries became 11. One query loads job receipts, eight read just App and maker on candidates without a recorded maker, and two load the 507 full API receipts that passed. A cached picture's embedded request id still takes precedence over its sidecar. A new grant is checked again with the full receipt. The first traced GET in a fresh process took 569 ms. The warm unscoped page ranged from 212 to 323 ms.

The unscoped API listing beat the 5× goal. A GET gained less because it already shared a connection. The two job-heavy targets fell just short of 3×. In an earlier probe at 5,700 items, projecting fewer job receipt fields saved about 8 ms and source labels took about 4 ms in all, so neither justified a separate code path.

## File versions and memory

* The gateway saves claims, makers, grants and origins through `proxy._write_asset_metadata`. The same writer handles removal of a claim during deletion and cleanup of input assets. Engines supply the media bytes to the gateway. No engine in this tree writes an asset sidecar. The ownership migration, both UI seeders and the verification script also write through the private I/O helpers. They create a temporary file in the same directory and replace the old file. Both history generators create new files exclusively.
* A hit requires the same path, device, inode, size, modification time and change time, down to the filesystem's timestamp resolution. Replacing a file changes its inode even if the writer preserves length and timestamps. For an in-place edit, change time also covers a restored modification time. In a local probe, 500 consecutive equal-length edits changed the version every time, and 500 atomic replacements changed inode every time. An external in-place writer that leaves **all** fields unchanged within one clock tick cannot be detected this way. Use atomic replacement.
* The process keeps parsed file contents only. Readers that edit metadata get independent copies. The catalog reads selected fields to skip unrelated files. The job maker check (`_job_in_library`), cache maker check (`_cache_in_library`) and receipt access check (`_label_receipt`) still decide each request. The process remembers no viewer decisions, pages or signed links.
* With 60,004 sidecars and 21,166 pictures from the large fixture, the memory charged was 71.35 MB and 19.39 MB respectively. The limits are 96 MiB and 64 MiB per process. The charge counts the parsed trees, paths, versions and an allowance for dictionary entries. Process RSS also includes allocator overhead and other data. Each insertion evicts only as many old entries as needed. A single oversized record is read without keeping it. Cold reads and working sets that exceed the budgets can take longer.

## Original cost breakdown

These measurements predate the change. They explain why the earlier target of 100 ms at 30,500 items requires a different file update contract. The page still checks files across the Library. There is no stored index.

Milliseconds on Linux, CPython 3.12, local disk, 28 December 2026. The one-minute load average was 28–32. Fixture creation and the large runs were split across processes to stay within the test sandbox limits. These are individual observations on invented data. Use the script for comparisons on the same host. The general history benchmark's 424 and 2,130 ms are from a different setup.

| Uninstrumented listing | 5,700 | 30,500 |
|---|---:|---:|
| First page in process | 1,573 | 15,231 |
| Same page again | 1,208 | 6,554 |
| Next page by cursor | 1,144 | 6,020 |

First reads depend heavily on filesystem cache state. The large first read above followed the file probes. A separate first read took 26,410 ms. Repeat and next-page CPU times were 1,183 and 1,105 ms at 5,700, 6,478 and 5,996 ms at 30,500.

The following separate warm pass times each operation excluding timed children. Timers add overhead. Sort includes the catalog and facet sorts. The last row replays the inline facet calculation separately and overlaps the page time.

| Work | 5,700 | 30,500 |
|---|---:|---:|
| Jobs excluding JSON decoding | 129.34 | 88.54 |
| Job JSON | 18.91 | 63.99 |
| Receipts excluding JSON decoding | 45.31 | 273.87 |
| Receipt JSON | 34.08 | 74.43 |
| Scope and receipt join | 23.18 | 63.67 |
| Prompts | 8.95 | 21.42 |
| Deletion audit | 0.21 | 0.17 |
| Hidden pairs | 0.05 | 0.05 |
| Catalog scan including metadata | 571.24 | 2,711.14 |
| Subsequent metadata reads | 174.95 | 759.72 |
| Paths | 10.81 | 50.04 |
| File versions and embedded tags | 113.87 | 1,520.25 |
| Source labels | 6.55 | 28.08 |
| Remaining entry work | 100.16 | 455.98 |
| Sort | 5.33 | 35.65 |
| Poster and input exclusion | 0.56 | 3.36 |
| Filters | 16.00 | 75.80 |
| Build 24 items | 1.79 | 1.95 |
| Rest of page including facets | 7.16 | 21.66 |
| Facets replay | 0.7 | 3.6 |

## Why the two shortcuts miss 100 ms

Give the reader all paths in advance, an open directory descriptor and hot filesystem caches. Read at most 4 KiB per file with no parsing, SQLite, sorting or response building. Separately, try one stat per file as if every entry were already in memory. These probes use only the viewer's ordinary job pictures and the metadata files outside that viewer's ordinary job set. They exclude audio and video file checks. The large probe covered 21,162 pictures and 29,507 metadata files.

| File work alone | 5,700 | 30,500 |
|---|---:|---:|
| Read pictures | 27.8 | 150.7 |
| Read other metadata | 46.0 | 199.6 |
| Check both sets by stat alone | 58.2 | 262.3 |

Another hot run took 150.0, 199.7 and 249.6 ms respectively. These costs depend on the host and filesystem.

* Paging jobs before reading files misses uploads and can choose the wrong first item. An arbitrary off-page picture can supply the newest date. A poster or input can disappear from the list because of a different entry. Kind alone is usually cheap from the prefix.
* A process cache starts empty. Once populated, folder identity, names and database versions still miss both in-place edits exercised by the test. Per-file validation alone exceeded the budget. A watcher could accelerate some warm reads but cannot cover startup, a replaced directory or lost events without rebuilding. A time limit on cached answers would delay deletions.
* Keep the current access decisions. The job's stamped maker is checked by `_job_in_library`. The upload's recorded or derived makers are checked by `_cache_in_library`. Owning a shared App does not grant its other makers' files. A signed URL and a request-bound builder must never be reused across requests.
