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

The reserve is now **three times the archive cap free beyond the database**:
3 GiB at the default cap. That covers a full rollback journal, a disk-backed
VACUUM copy and temporary sorting/FTS work, with headroom over the observed
1,883.9 MiB extra use at 957.9 MiB. SQLite's temporary-file volume must also
have twice the archive cap free; this matters when it differs from the archive
volume. A measured shortage refuses room-making before expiry or planning,
and the reserve is checked again between transactions. If disk space becomes
short after a committed chunk, that chunk remains committed and no further
history is dropped. Free-space checks cannot reserve space against other
processes. The existing unknown-free-space fallback is retained.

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
the workspace. For example, the seed command is:

```sh
python3 scripts/benchmark_memory.py seed archive/memory-benchmark/seed --events 640000 --words 5
```

Copy the seed database into a fresh private directory for each operation,
preserving mode 0600 on the database and 0700 on its directory. Run `drop`,
`cleanup`, `search` and `query` separately, passing that directory as the second
argument. Use `--module-dir archive/memory-benchmark/before` for the saved
baseline and `--module-dir src` for the working tree. Do not run other tests
concurrently with measurements. Generated fixtures and raw logs belong under
ignored `archive/`, not in the publication set.

The requested eight-module unittest command ran **242 tests**: 213 passed,
six platform-specific tests were skipped, and 23 errors occurred, with no
assertion failures. Sixteen errors were local socket-bind refusals. Two
evaluation tests rejected temporary output inside their repository. Five
later tests encountered a mock left installed by the socket-denied
`OfficerMemoryTests.setUp` (also exercised by its mutation test).

The five contaminated tests passed in a fresh process. The two evaluation
tests passed unchanged in a copied harness inside the workspace, with its
temporary output outside that copied repository but still inside the
workspace. Across these runs: **220 passed, six skipped, sixteen socket-blocked**.
No existing assertions were relaxed. Mutation targets were updated to the new
implementations, with stronger assertions that low-disk refusal precedes expiry.
Nine new tests cover bounded/deadline reads, canonical receipt inputs, SQL batch
equivalence, targeted FTS deletion, raw-file erasure, reader access between
chunks, expiry, and reserve checks.

The socket-blocked tests were:

- `test_deck_log_integration.IntegrationTests.test_http_auth_strict_filters_delete_and_deterministic_reads`
- `test_officer_history.HistoryTests.test_backend_ask_restart_http_read_zero_actions`
- `test_officer_memory.OfficerMemoryTests.test_ambiguity_invalid_filters_and_bounded_private_projection`
- `test_officer_memory.OfficerMemoryTests.test_calendar_uses_local_dates_across_year_and_offset_boundary`
- `test_officer_memory.OfficerMemoryTests.test_coverage_is_consistently_newest_first_and_recent_is_sent`
- `test_officer_memory.OfficerMemoryTests.test_disabled_missing_archive_is_distinct_from_storage_failure`
- `test_officer_memory.OfficerMemoryTests.test_http_authentication_precedes_dispatch_or_history`
- `test_officer_memory.OfficerMemoryTests.test_http_off_paused_no_match_and_unavailable_status`
- `test_officer_memory.OfficerMemoryTests.test_http_ordinary_question_dispatches_then_reads_restarted_archive`
- `test_officer_memory.OfficerMemoryTests.test_past_day_coverage_does_not_assign_current_recording_gaps`
- `test_officer_memory.OfficerMemoryTests.test_unadvertised_history_send_control_or_mutation_tools_cannot_act`
- `test_officer_capabilities.OfficerCapabilityTests.test_delayed_http_response_holds_no_archive_gate_during_network_wait`
- `test_officer_capabilities.OfficerCapabilityTests.test_http_publication_revalidates_after_model_return`
- `test_officer_capabilities.OfficerCapabilityTests.test_http_validation_filters_deleted_answer_and_requires_auth`
- `test_officer_capabilities.OfficerCapabilityTests.test_legacy_plain_answer_has_signed_lineage_and_deleted_arrival_is_filtered`
- `test_officer_capabilities.OfficerCapabilityTests.test_source_erasure_before_source_publication_permit_returns_409`

Review should focus on the new committed-chunk concurrency boundary, large
multi-projection records, and FTS merge performance on the older SQLite builds
supported by Motet. The measurements cover one macOS SQLite build and fictional
content. An independent agent review could not run because the local subagent
service failed to initialize; this working tree still needs that review.
