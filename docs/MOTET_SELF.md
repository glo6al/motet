# Managing Motet's self

Motet uses a confirmed snapshot of its private instructions. Your editable working files are separate from that snapshot. A change Motet commits through the server can affect its next question while your own files stay untouched.

The owner command is `python scripts/motet_self.py`, run from the checkout. It never calls a model or restarts Motet. The private files and records live under `~/.live-room/motet-self/`; the release templates remain in `motet/`.

## See what is active

```sh
python scripts/motet_self.py check
python scripts/motet_self.py history
python scripts/motet_self.py history SOUL.md
python scripts/motet_self.py show SOUL.md 2
```

`check` describes disk eligibility, differing working copies, saved sync folders and unfinished changes. It does not claim to know which generation a running Motet has pinned; ask the running app for that. `history` includes Motet-authored changes as well as the owner's recorded file versions. `show FILE VERSION` writes the exact bytes of one recorded file version, with no added newline.

A valid server save named by the checkpoint but still missing its commit marker is reported as saved and awaiting completion at the next start. It is different from an orphan save above the checkpoint, which is left out. Reading check or history does not finish either one. If the Motet-change history is unavailable, the CLI still shows readable per-file versions and reports the unavailable section separately.

These three commands are read-only. They do not take writer locks, settle an interrupted change, activate a setting or create a copy. A diagnostic is information, not a repair or a confirmation.

## Copy active text beside your files

```sh
python scripts/motet_self.py sync
python scripts/motet_self.py sync --confirm PREVIEW_ID
```

Replace `PREVIEW_ID` with the complete ID from a fresh preview of the same command. The preview lists differing files and the full output path. If nothing differs, it says there is nothing to copy and offers no confirmation. Confirmation rechecks the generation, exact digests, working-copy observations and unused folder before it writes.

Copies go to `.history/sync/<G>/`, preserving names such as `SOUL.md` and `skills/handover.md`. A later export of the same generation uses `<G>-2`, `<G>-3` and so on. Existing files and folders are never overwritten. If the preview becomes stale, review a new preview before confirming.

**Sync never updates your working files.** It does not replace, rename over, delete or recreate them, including a working file you have removed. It does not scan, activate, append per-file versions or restart Motet. Read the exported copies and manually copy the parts you want into your working files. Run `scan` afterward if you want that edit recorded.

An interrupted export can leave a partial folder. Completed copies remain, recognized temporary copies are cleaned by later reconciliation, and the next export uses another unused folder. Sync folders are kept until you remove them. Install, scan and the active roster ignore their contents.

Check also reports unknown ordinary entries inside the sync directory, such as `.DS_Store` or a folder named `2 copy`, and leaves them alone. They do not by themselves make the installed self unreadable. Links and special files are refused rather than followed.

## Record your own edit, then activate it

```sh
python scripts/motet_self.py scan
python scripts/motet_self.py activate SOUL.md=2
python scripts/motet_self.py activate SOUL.md=2 --confirm PREVIEW_ID
```

Edit the working file first. `scan` records changed working bytes in immutable per-file history; it does not make those bytes active. `activate` takes explicitly named recorded versions, such as `2`, `v2` or `V2`. There is no implicit latest version. Unnamed files retain their existing active text and ownership. An unscanned edit or pending working-history journal must be settled by scan before activation can use it.

Per-file versions and whole-self generations are different numbers. `SOUL.md=2` means that file's recorded version 2; it does not select server generation 2. A display label such as “generation 8 (Motet)” identifies active text in a file actually changed by that verified server record. Unchanged files do not inherit the label just because they share its manifest. This adds no other `FILE=N` input format.

## Install, refresh and repair

```sh
python scripts/motet_self.py install --from motet/
python scripts/motet_self.py install --from motet/ --confirm PREVIEW_ID

python scripts/motet_self.py repair --to 1
python scripts/motet_self.py repair --to 1 --confirm PREVIEW_ID
```

Install accepts this release's exact current template roster and bytes. The first installation creates missing working files only when the self folder is genuinely absent; an existing first-cutover folder must match the checked templates and recorded history. Later install refreshes update the active snapshot without overwriting or recreating existing working files.

A refresh refuses a file whose active text contains an unshipped owner or Motet change. Review and Undo the Motet change before trying a template refresh; do not discard that refusal or edit immutable records. An owner-edited working or recorded copy can also stop refresh. Only install can add a file to the active roster.

Repair validates one complete saved manifest and its sealed text, then publishes it as a new generation. It does not fetch text from your current working files. Repair can recover an unreadable checkpoint when its chosen target remains intact; use `check` to inspect candidates. A template refresh has no invented per-file version to activate for rollback: use whole-manifest repair.

Install, activate and repair always preview before confirmation. A changed observation invalidates the old ID. Confirmation takes both writer locks, runs activation reconciliation, rebuilds the preview and publishes only if it still matches. Every confirmed generation has its own notes-ownership record. Numbers already used by manifests or change, commit, ownership and reserved write-through records are never reused, so gaps are normal. Write-through itself is not enabled.

## When changes take effect

**Command-line activation waits for restart.** A confirmed install, activate or repair prints “Restart Motet to apply.” No command performs that restart. A running Motet retains its confirmed instructions and reports the waiting generation; self writes wait until restart resolves that difference.

**Server changes use the next question.** A staged proposal makes no change during the model call. Only after the answer passes its publication checks can the server durably commit a direct change or admit an owner-approval card. A successful server change pins verified text in the same process. It still leaves your working copies untouched. Rules and other gated changes need the owner's explicit Apply; loading a skill cannot change its tool permissions.

A failed optional change store or recovery keeps previously confirmed instructions available for ordinary answers and Tell dispatch, with an unavailable notice and no self-write capability. A genuinely unreadable installed instruction bundle still suspends stage answers rather than silently using different rules.

If the final disk flush is not confirmed, the CLI exits with code 3 and reports that durability is unknown. Run `check` and follow its recovery guidance. Do not interpret an uncertain result as permission to repeat a write with an old preview ID.

## Keep the two histories distinct

Per-file history records the owner's working-copy versions as `v<N>` entries. Motet's server changes have separate generation records: `g<N>` describes a change, `c<N>` proves its committed outcome, and `o<N>` records notes ownership. These records do not become synthetic owner versions. Copying exported text into a working file and running scan creates an owner-recorded version in the normal way.

History and diagnostics report missing or damaged records. They never invent a successful outcome, repair records silently, or activate text. Keep immutable records intact; use checked backups or explicit repair guidance when a record cannot be read.
