# The way back to the released version

This is the contract a records file must meet after being folded back, so that
the released version, 0.6.8 (commit `86e51dd266cd477db656cff76f1ff9d74f27d730`),
opens it, keeps working, and never delivers a message twice or takes an old ID
as new. The same contract as data, with each rule's direct test, is
[`tests/fixtures/duplum_downgrade_contract.json`](../tests/fixtures/duplum_downgrade_contract.json).

It was established by running the unmodified released code, not by reading it
(`tests/test_duplum_downgrade_contract.py`). The helper that writes and checks
the archive, `tests/downgrade_archive.py`, is test code. A default store's
schema does not change (tested).

## What the new ledger holds

Three tables bind IDs:

- `owner_admissions`: an owner send that was accepted, or refused at admission.
- `owner_refusals`: each refusal profile, including refusals of an ID that
  belongs to another operation (an agents' request, an attachment) and so has
  no admission row.
- `owner_historical_bindings`: past-only records for owner rows that existed
  before admission identities did. They grant nothing: the admission call
  refuses them (build 2's rule, tested there), and here a restored historical
  binding never answers as an admission (tested).

Beside them, `owner_record_identity` keeps each accepted send's admission-time
identity, which today's bridge needs to read or update that record. A bound ID
is any ID in any of these four.

## What a folded-back file contains

- One sealed archive row, `duplum_downgrade_archive`, holding every row of the
  three tables and of `owner_record_identity` exactly, the list of bound IDs,
  and for each ID the route that covers it. Historical records and identities
  are kept as their exact stored text.
- No rows in the three binding tables or in `owner_record_identity`. While the
  file is back, the bindings live only in the archive; the released version
  never maintains those tables.
- For every bound ID, exactly one of:
  - an `expired_controls` entry the fold-back wrote (it owns it);
  - an entry the fold-back wrote for an ID from which the released version may
    write that same entry itself while back: an ID with a `controls` row. The
    release writes its expired list in one place only, its control retention,
    which expires `controls` rows; it is also the only place a `controls` row is
    deleted (a test scans the exported release for every such statement, and
    another shows it by running it). Such an entry is never owned;
  - an `expired_controls` entry that was already there (relied on, never owned);
  - no entry, because the released attachment guard refused one with its own
    message, `owner request storage protection conflict`, and the released
    guard's own predicate is true for that ID: an `owner_attachment_links` or
    `owner_attachment_outcomes` row names it. The released version's own
    attachment protection then covers it.

If any ID would be covered by none of these, the fold-back refuses.

Folding back is one transaction. Each ID is first put to the released guard
with every attempt undone; then every entry, every ownership mark, the archive
and the clearing of the ledger are written at once. One transaction is
possible because the probes come first, so the guard never refuses inside it;
if it did, everything would be undone and the fold-back refused. Ending the
process before any statement leaves every row as it was, and a re-run then
finishes correctly (tested by stopping before each statement in turn).

## What the released version does with it

Shown for every ID in every fixture. Each fixture runs in a plain store and
again with the attachment guard installed from the start, except the three
that install the guard themselves part-way through (`attachment`,
`burned_prefix`, `mixed_late_guard`), which run once. `bound_live_control` (an
accepted, pruned ID that today's host later took as a live control) can only
be written on macOS, where live controls exist:

- It opens the file with its own start-up checks passing, shows the rows still
  kept, and takes new sends with new IDs, an agents' request with its answer,
  and an attachment admission.
- Repeating a bound ID through any route it offers (the page's send action, the
  retry action with a genuinely resendable message waiting, a direct
  resubmission, or the same ID as a live control) changes no row of any table
  and starts no provider program. The waiting message is still offered
  afterwards, and the same message retried under a fresh ID does reach the
  release's resend branch. The answer is:
  - expiry-covered: 409, "This control request has expired and cannot be
    replayed. Issue a new explicit request; nothing was sent."
  - expiry-covered, but held because its stored body cannot be classified:
    503, "The stored owner request could not be safely classified. Owner
    messaging recovery is required." The release checks the hold first; the
    expired entry is still there if the body later clears.
  - covered by the attachment protection: 409, "That identifier is protected
    by owner attachment storage."
  - The retry route gives the same words without an HTTP status.
- It never offers a bound ID's own message for resending: every relay decision
  is fenced to the boot of the process that wrote it, and the release always
  starts after the fold-back. With that fence forced to match, it would offer
  only messages that were never sent (refused as not submitted), and resend
  their words once under the new request's ID, never writing the bound ID.
- Its own retention removes old rows but never the archive or an expired entry.
- Without coverage (the ledger simply discarded), the same harness sees the
  release send a pruned or refused owner ID again as a new message, and take
  foreign IDs into new ask and control records. That is what this contract
  prevents.

This is the replay limit: while back, repeating an action on a message from
before the fold-back gets one of the three refusals above ("expired", "could
not be safely classified" or "protected by owner attachment storage"), not its
receipt.

## Going forward again

- The archive must match its seal, the anchor and cohort the caller kept, and
  its own content rules, and every recorded route must still hold. Otherwise
  the move is refused and nothing changes: every row of every table is
  compared before and after each refusal.
- The three tables end with exactly the archived rows. A row written to them
  while back refuses the move.
- Historical bindings come back as the same text in their own table, never as
  admissions.
- Identity companions come back exactly, so today's bridge reads every kept
  accepted record again. Where the release's own opener marked a row still
  sending as interrupted, the record is still valid.
- Only the expired entries the fold-back owns are removed. Earlier entries,
  entries for IDs the release could expire itself, and entries the release
  wrote while back, stay. For an ID that was a live control at fold-back, the
  release's own retention expires it while back, and after going forward
  today's code refuses it through every route and executes nothing.
- Going forward is one transaction. Ending the process before any of its
  statements, or a fault forced at a late step (removing an owned entry, or
  dropping the archive, the very last step), leaves the archive, the bindings
  and the expired entries as they were, and the move then goes through. Back, forward and back again gives equal bindings and
  equal coverage.

## Rules

Each rule has one direct test in `ContractRuleTests`.

| Rule | Plain sentence |
| --- | --- |
| archive-every-binding | The archive holds every row of all three binding tables exactly. |
| cover-every-id | Every bound ID gets exactly one coverage route. |
| native-only-when-protected | The native route is taken only when the released predicate is true for that ID. |
| native-only-on-the-guard-message | Any refusal other than the released guard's own stops the fold-back, even for a protected ID. |
| owned-entries-only | An entry that was already there is recorded as earlier, never as the fold-back's own. |
| recheck-expiry | A check refuses when a recorded expired entry has gone. |
| recheck-native | A check refuses when a native-covered ID has lost the release's protection. |
| seal-anchor-cohort | A check needs the body to match its seal, the caller's anchor and the caller's cohort. |
| ids-complete | The archived ID list equals the IDs of the archived rows. |
| snapshot-digest | The archived rows match their recorded digest. |
| release-held-not-owned | An ID with a record from which the release may write its own expired entry (a `controls` row) is never owned by the fold-back. |
| identities-kept | Identity companions are archived and restored exactly. |
| fold-back-is-one-transaction | Folding back writes everything in one transaction; a stop before any statement changes nothing. |
| row-shape | Every archived admission has its five fields, its outcome among them, and every identity companion is an ID with its stored text. |
| refused-has-its-profile | A refused admission has its refusal profile for the same hash. |
| accepted-has-no-profile | An accepted admission has no refusal profile for the same hash. |
| historical-record-valid | A historical record is past-only, names its own row's ID and matches its own stored text's hash. |
| no-live-ledger-while-back | While back, the binding tables and identity companions hold no rows. |
| restore-exactly | Going forward, the binding tables end with exactly the archived rows. |
| forward-is-one-transaction | A refusal or a fault at any step of going forward, the last included, changes nothing. |
| remove-only-owned | Going forward removes only the entries the fold-back created. |
| historical-stays-historical | Historical bindings come back as historical, never as admissions. |
| retire-on-forward | Going forward drops the archive, so back, forward, back gives equal results. |
| one-archive-at-a-time | A fold-back is refused while an archive is already there. |

The fixture walk is checked for completeness by running the product: every
write to the three tables and to `owner_record_identity` made by product code
while its own test files for these modules run, however the SQL is written,
and every refusal it builds, must also be made by the walk (`GeneratorTests`).
A write is known by the product function and line that make it. When that
function is a named storage operation (a module named `*_records.py`, or
`storage_access.py`), the first product function outside that module that
called it is part of the key too, so two callers of one operation are two
sites (a removal proof adds an unwalked second caller and must be caught).
A product function that only reads one of these tables must be listed
as a read site, and a listed read site that no longer names one fails the
check.

## Not tested here

These are true of this build but no test in this tree fails if they stop being
true:

- The helper is test code, not the fold-back command; nothing here runs in
  daily use. The fold-back command comes later and will be built to this
  contract and tested against the same harness.
- The helper restores binding metadata and identity companions only.
  Rebuilding delivery rows and revision reconciliation belong to the offline
  fold-back and the mover.
- The checks catch damage and inconsistency. A wrong archive that is
  consistent with itself and resealed by whatever wrote it (rows left out, an
  accepted binding rewritten as refused) passes; only a correct fold-back
  command prevents that.
- This helper does not require a quiet store. Rows still in flight at
  fold-back are fixtures here (`inflight_unlaunched`, `inflight_launched`) and
  held: the release marks them interrupted when it opens the file and starts
  nothing. The fold-back command must still run only on a quiet store, judged
  by the quiet check from the second records-move build (`duplum.move_preflight`),
  as the records-move proposal requires.
- A seal beside its body detects damage. It does not stop someone who replaces
  both the archive and the anchor the caller kept.
- Each rule was shown to matter by taking it out of a copy of the helper and
  running its direct test (`tests/downgrade_removal_proofs.py`, run by hand,
  not in CI).
- The released tree is never added to the repository: the workflow exports it
  into the runner's temporary folder.
- What the writer completeness check cannot see:
  - a writer in a branch that no product test or fixture runs, inside a
    function that is already walked;
  - a table name assembled from split strings, or taken from a module on the
    read-site list without being spelled out, in code no test runs;
  - a writer added inside a function listed as a read site, if no test runs it;
  - identical source text twice in one function (the same key);
  - two callers of a named storage operation kept in a module not named
    `*_records.py` or `storage_access.py` (only the operation is the key);
  - a writer that runs only in a subprocess that a product test file starts;
  - a connection on which the recorder's authorizer was never installed (one
    not opened through `sqlite3.connect`).

## How the tests reach the released code

The tests export commit `86e51dd` with `git archive` into a temporary folder
outside the tree, check every file against a manifest, and run it in a child
process (`python -I -S -B`) whose import path holds only that export. In CI the
workflow fetches that one commit by its hash and exports it into the runner's
temporary folder before the suite runs.
