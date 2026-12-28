# The way back to the released version

This is the contract a records file must meet after being folded back, so that
the released version, 0.6.8 (commit `86e51dd266cd477db656cff76f1ff9d74f27d730`),
opens it, keeps working, and never delivers a message twice or takes an old ID
as new. The same contract as data, with each rule's direct test, is
[`tests/fixtures/duplum_downgrade_contract.json`](../tests/fixtures/duplum_downgrade_contract.json).

It was established by running the unmodified released code, not by reading it
(`tests/test_duplum_downgrade_contract.py`). The helper that writes and checks
the archive, `tests/downgrade_archive.py`, is test code: it is not the
fold-back command, which comes later and will be built to this contract and
tested against the same harness. Nothing here runs in daily use, and a default
store's schema does not change.

## What the new ledger holds

Three tables bind IDs:

- `owner_admissions`: an owner send that was accepted, or refused at admission.
- `owner_refusals`: each refusal profile, including refusals of an ID that
  belongs to another operation (an agents' request, an attachment) and so has
  no admission row.
- `owner_historical_bindings`: past-only records for owner rows that existed
  before admission identities did. They can never accept, deliver or refresh a
  deadline.

A bound ID is any ID in any of the three.

## What a folded-back file contains

- One sealed archive row, `duplum_downgrade_archive`, holding every row of the
  three tables exactly, the list of bound IDs, and for each ID the route that
  covers it. Historical records are kept as their exact stored text.
- No rows in the three binding tables or in `owner_record_identity`. While the
  file is back, the bindings live only in the archive; the released version
  never maintains those tables.
- For every bound ID, exactly one of:
  - an `expired_controls` entry the fold-back wrote (it owns it);
  - an `expired_controls` entry that was already there (relied on, never owned);
  - no entry, because the released attachment guard refused one with its own
    message, `owner request storage protection conflict`, and the released
    guard's own predicate is true for that ID: an `owner_attachment_links` or
    `owner_attachment_outcomes` row names it. The released version's own
    attachment protection then covers it.

If any ID would be covered by none of these, the fold-back refuses.

## What the released version does with it

Shown on Python 3.14 and 3.9, for every ID in every fixture, in a plain store
and in one with the attachment guard installed:

- It opens the file with its own start-up checks passing, shows the rows still
  kept, and takes new sends with new IDs, an agents' request with its answer,
  and an attachment admission.
- Repeating a bound ID through any route it offers (the page's send action, the
  retry action, a direct resubmission, or the same ID as a live control)
  changes no row of any table and starts no provider program. The answer is:
  - expiry-covered: 409, "This control request has expired and cannot be
    replayed. Issue a new explicit request; nothing was sent."
  - expiry-covered, but held because its stored body cannot be classified:
    503, "The stored owner request could not be safely classified. Owner
    messaging recovery is required." The release checks the hold first; the
    expired entry is still there if the body later clears.
  - covered by the attachment protection: 409, "That identifier is protected
    by owner attachment storage."
  - The retry route gives the same words without an HTTP status.
- Its own retention removes old rows but never the archive or an expired entry.
- Without coverage (the ledger simply discarded), the same harness sees the
  release send a pruned or refused owner ID again as a new message, and take
  foreign IDs into new ask and control records. That is what this contract
  prevents.

This is the replay limit: while back, repeating an action on a message from
before the fold-back gets "expired", not its receipt.

## Going forward again

- The archive must match its seal, the anchor and cohort the caller kept, and
  its own content rules, and every recorded route must still hold. Otherwise
  nothing moves.
- The three tables end with exactly the archived rows. A row written to them
  while back refuses the move.
- Historical bindings come back as the same text in their own table, never as
  admissions.
- Only the expired entries the fold-back wrote are removed. Earlier entries,
  and entries the release wrote while back, stay.
- The archive is dropped in the same transaction, so back, forward and back
  again gives equal bindings and equal coverage.

## Rules

Each rule has one direct test in `ContractRuleTests`, and each was taken out of
a copy of the helper to show that its test then fails.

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
| row-shape | Every archived admission has its five fields, its outcome among them. |
| outcome-matches-profile | A refused admission has its refusal profile for the same hash, and an accepted one has none. |
| historical-record-valid | A historical record is past-only, names its own ID and matches its own hash. |
| no-live-ledger-while-back | While back, the binding tables and identity companions hold no rows. |
| restore-exactly | Going forward, the binding tables end with exactly the archived rows. |
| remove-only-owned | Going forward removes only the entries the fold-back created. |
| historical-stays-historical | Historical bindings come back as historical, never as admissions. |
| retire-on-forward | Going forward drops the archive, so back, forward, back gives equal results. |
| one-archive-at-a-time | A fold-back is refused while an archive is already there. |

## Limits

- The helper restores binding metadata only. Rebuilding delivery rows and
  identity companions, revision reconciliation and crash recovery belong to the
  offline fold-back and the mover.
- Each expired entry is written in its own transaction, because the released
  guard rolls back the whole transaction when it refuses. A fold-back stopped
  part-way can leave entries it wrote; the fold-back command owns that recovery.
- A seal beside its body detects damage. It does not stop someone who replaces
  both the archive and the anchor the caller kept.

## How the tests reach the released code

The tests export commit `86e51dd` with `git archive` into a temporary folder
outside the tree, check every file against a manifest, and run it in a child
process (`python -I -S -B`) whose import path holds only that export. In CI the
workflow fetches that one commit by its hash and exports it into the runner's
temporary folder before the suite runs; the released tree is never added to the
repository.
