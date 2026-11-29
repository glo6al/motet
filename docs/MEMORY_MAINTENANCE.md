# Memory maintenance measurements

Measured locally on macOS with Python 3.14.6 and SQLite 3.53.2. The fictional
fixture contains 640,000 events and source records in a 957.9 MiB database,
under the production 1 GiB / 800,000-event limits. Every measurement starts
in a new process with a fresh copy of that same fixture. No provider calls
or real conversation data are involved.

| Operation | Before time | After time | Before peak RSS | After peak RSS | Before longest lock hold | After longest lock hold |
|---|---:|---:|---:|---:|---:|---:|
| Room drop, 28,875 records | 11.215 s | 8.473 s | 1,467.1 MiB | 48.1 MiB | 11.215 s | 1.429 s |
| Owner deletion and cleanup | 5.363 s | 9.307 s | 1,435.0 MiB | 43.2 MiB | 5.363 s | 9.307 s |
| Unscoped `evidence_rows` | 2.099 s | 0.334 s | 523.8 MiB | 128.7 MiB | 2.065 s | 0.300 s |
| Unscoped evidence query | 2.106 s | 0.454 s | 485.8 MiB | 140.6 MiB | 2.063 s | 0.306 s |

The owner-deletion measurement uses the public `delete(chat_id=...)` API to
remove one fictional event; this still rebuilds and compacts the entire
surviving archive. It does not measure the additional cost of deleting a large
scope through the existing foreign-key cascade. Room-drop timing covers
`_make_room` under the writer's recursive lock, including planning and commits.
The updated drop yielded that lock at ten boundaries (eleven measured holds).
RSS after the drop fell from 1,353.1 MiB to 29.6 MiB; after owner cleanup it
fell from 1,435.0 MiB to 32.0 MiB. Initial RSS was approximately 34 MiB.

Both original unscoped reads returned zero rows with `query_deadline`.
The updated low-level read returned 50,000 candidates; the evidence query
returned 20 excerpts. Both report `complete=False` and
`query_work_exhausted`, and population totals remain unknown. The work
allowance in this measurement is 800,000; the independent candidate cap is
50,000. A request with a smaller work allowance stops at that allowance.
The existing test requiring complete counts for exactly 50,000 events passes.

| Operation | Before peak disk, including DB | After peak disk, including DB | After additional disk beyond DB |
|---|---:|---:|---:|
| Room drop | 1,854.9 MiB | 1,145.5 MiB | 187.5 MiB |
| Owner deletion and cleanup | 1,907.5 MiB | 2,841.8 MiB | 1,883.9 MiB |
| Either unscoped read | 957.9 MiB | 957.9 MiB | 0 MiB |

Disk measurements sample allocated blocks every 10 ms, including open,
unlinked SQLite temporary files through their file descriptors. Counting only
the archive directory would miss VACUUM's temporary copy. RSS uses macOS
process resident size and the process high-water mark. These are observed
peaks on this fixture, not universal latency or disk-use guarantees.

Cleanup for owner deletion, exclusions and ordinary retention requires **three
times the actual archive size free beyond the database**, measured as SQLite's
`page_count * page_size` before compaction, including free pages. SQLite's
temporary-file volume must also have twice that size free. These multiples
cover a full rollback journal, a disk-backed VACUUM copy and temporary
sorting/FTS work, with headroom over the observed 1,883.9 MiB extra use at
957.9 MiB. Small archives therefore need proportionally less free space.
A reserve refusal rolls back an owner deletion and reports
`storage_full_or_unavailable`; exclusions check before committing policy or
cleanup intent, so a refused change leaves the stored settings unchanged.

Room drops retain the fixed reserve based on the archive cap: three times the
cap free on the archive volume (3 GiB at the default cap), and twice the cap
on SQLite's temporary-file volume. A measured shortage refuses room-making
before expiry or planning, and the reserve is checked again between
transactions. If disk space becomes short after a committed chunk, that chunk
remains committed and no further history is dropped. Free-space checks cannot
reserve space against other processes. The existing unknown-free-space
fallback is retained.

Room-making uses `temp_store=FILE`, SQL grouping instead of an archive-sized
Python Counter, and a temporary on-disk map from selected records to event and
FTS row IDs. Up to 4,096 source records are removed per transaction. Targeted
FTS deletes keep search results consistent; an FTS `optimize` merge removes
obsolete segment terms before each commit, and core `secure_delete=ON` wipes
retired pages. No room chunk rebuilds the whole FTS table or runs VACUUM.
Freed pages are reused within `max_page_count`, so the database need not shrink.
The full-scale validation found no missing or extra FTS IDs, passed FTS's
integrity check, and found the erased unique token absent from the raw file.

The writer releases its recursive lock only between committed chunks.
Configuration, activation and owner deletion wait on the same lock's condition
until room-making finishes; there is no second lock-order requirement for
callers already holding the archive lock. Read-only calls can enter between
chunks. During an interrupted expiry phase, evidence reads refuse the archive
until its expired records are removed. Startup remains synchronous, before the
writer is running. Owner deletion, exclusions and ordinary retention cleanup
retain the full FTS rebuild/VACUUM path and its file-erasure guarantee, now
using disk-backed temporary storage; their long lock hold remains a limitation.

Evidence reads stream an explicit projection in newest source-time order,
preserve already-read rows on a deadline, and stop at the request or candidate
bound. Metadata reads omit prose and internal fields. Full records retain all
canonical fields because signed receipts depend on them, including
`record_key` and `slot`. Partial reads carry the current erasure generation.
The existing `required_work` field is `None` when a bounded stream cannot know
the exact total. Large scopes may now return partial counts even when their
work allowance is large; this is disclosed rather than presented as a total.

Reproduce with `scripts/benchmark_memory.py`. Before editing code, save the
baseline `src/deck_log.py` and `src/officer_evidence.py` into an ignored local
directory. Set both `TMPDIR` and `SQLITE_TMPDIR` to a private directory inside
the workspace. Set `BENCHMARK_DIR` to your ignored local measurement directory.
For example, the seed command is:

```sh
python3 scripts/benchmark_memory.py seed "$BENCHMARK_DIR/seed" --events 640000 --words 5
```

Copy the seed database into a fresh private directory for each operation,
preserving mode 0600 on the database and 0700 on its directory. Run `drop`,
`cleanup`, `search` and `query` separately, passing that directory as the second
argument. Use `--module-dir "$BENCHMARK_DIR/before"` for the saved baseline and
`--module-dir src` for the working tree. Do not run other tests concurrently
with measurements. Keep generated fixtures and raw logs in the ignored local
measurement directory, outside the publication set.
