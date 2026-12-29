# What a Library page has to read

A person with 30,500 items waits seconds for the next 24. An older picture can jump to the front when its embedded date changes. Changing the maker in an upload's metadata can move it from one person's Library to another. Neither edit has to change the folder timestamp.

## Reproduce

Run `./venv/bin/python -m scripts.perf.library_page --items 5700` and repeat with `--items 30500`. The script creates new temporary stores and files. It calls the listing with a request scope, the same fresh catalog provider as the gateway, direct paths for the fixture's known formats and placeholder links. It excludes HTTP, session validation and signing. The route test in `tests/test_library_perf.py` compares the small fixture through HTTP with this direct call.

The two invented people have 12,000 or 60,000 ordinary and special items between them, plus the few files the list suppresses. The first person's exact listed counts are below. The generator uses one request per ordinary item overall, with multi-file jobs, other receipts and prompts for a third of the files. This keeps unrelated traffic smaller than the general five-year fixture. A shared App belongs to the second person. The first made the same video twice in it. The examples also include a hidden sibling, a deletion that leaves another person's item, an upload with an embedded date, a poster, an input and its output.

## Measurements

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

Another hot run took 150.0, 199.7 and 249.6 ms respectively. These are costs of the current synchronous filesystem interfaces on this machine, not universal lower bounds.

* Paging jobs before reading files misses uploads and can choose the wrong first item. An arbitrary off-page picture can supply the newest date. A poster or input can disappear from the list because of a different entry. Kind alone is usually cheap from the prefix.
* A process cache starts empty. Once populated, folder identity, names and database versions still miss both in-place edits exercised by the test. Per-file validation alone exceeded the budget. A watcher could accelerate some warm reads but cannot cover startup, a replaced directory or lost events without rebuilding. A time limit on cached answers would delay deletions.
* Keep the current access decisions. The job's stamped maker is checked by `_job_in_library`. The upload's recorded or derived makers are checked by `_cache_in_library`. Owning a shared App does not grant its other makers' files. A signed URL and a request-bound builder must never be reused across requests.

## Design to evaluate separately

To move this work off the page, first define how file changes become authoritative. One option is to index **file facts shared across viewers** at ingest, including the digest, file version, embedded date, maker and claim references, and source edges. Keep job-to-file links for every job, including those without a creating receipt. Keep the existing viewer rules, live prompt expiry, winner selection, deletion and hiding checks. Use those facts to select candidates by date and id and hydrate only the requested page. Benchmark the remaining joins, search and facets before committing to a schema.

This needs an explicit contract for external changes. A write must invalidate affected facts before the next read. On an unknown folder version, lost notifications or recovery, revalidate before serving results, accepting a slow read or waiting for startup reconciliation. Otherwise an index can be fast and wrong. No such index or change to the file contract is included here.
