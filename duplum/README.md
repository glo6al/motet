# Duplum

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../docs/media/two-voices-dark.svg">
    <img src="../docs/media/two-voices-light.svg" width="740" alt="A short score for two voices, joined by a bracket at the left. The upper line is named Duplum: three notes, labelled Claude Code, Codex and Antigravity, joined under one beam. The lower line is named Motet: one long held note beneath them.">
  </picture>
</p>
<p align="center"><sub><b>Two voices.</b> Motet conducts. Duplum carries.</sub></p>

Duplum is the MCP bridge between your agents. When a Claude Code chat asks a Codex chat a question, Duplum carries the question across and files the answer against it. It connects eligible Claude Code, Codex and Antigravity chats; which routes work on which computer is in [Motet's README](../README.md#claude-and-codex-on-speaking-terms).

It is its own project, living in this repository beside [Motet](../README.md), not yet something you can run on its own.

*In a medieval motet, the duplum is the second voice, written above the first.*

## What is here

- **Its own source and tests,** in [`src/`](src/) and [`tests/`](tests/).
- **Only the Python standard library.** Python 3.9 or later.
- **Its own modules.** It imports nothing from Motet. The tests run with only Duplum's source and tests on the import path, without Motet's source.
- **Antigravity message delivery and helper installation.** Existing installed helper paths stay unchanged.
- **Claude message delivery.** Existing plugin hooks and installed paths stay unchanged.
- **Its own licence and notice.** Apache License 2.0; see [LICENSE](LICENSE) and [NOTICE](NOTICE).

## Not yet

Daily use still needs Motet. A bounded test-window start can now serve one explicitly pinned Codex chat using separate private records and a loopback listener. The bridge setup, status and repair commands live in `src/duplum/cli/`; their existing script paths still work. Motet loads the package straight from this folder, so there is nothing to install.

## Isolated proof window

This is a test start, not a production hand-over. Prepare the connector libraries first, stop the host app yourself and confirm that it is down. Supply its actual state folder and installed port: the command holds the existing messaging lock and refuses if anything is listening on that port. It does not identify or stop the host process.

Use canonical absolute paths. Initialize a new or empty private proof folder **before** running the offline setup command:

```sh
python3 -c 'import sys; sys.path.insert(0, "duplum/src"); from duplum.alone import initialize; initialize(sys.argv[1])' "$PROOF_STATE"
python3 duplum/src/duplum/cli/watch_peer.py --state-dir "$PROOF_STATE" --port "$PROOF_PORT" init --providers codex --allow-project "$PROJECT"
python3 duplum/src/duplum/cli/serve.py --test-window --state-dir "$PROOF_STATE" --port "$PROOF_PORT" --chat "$CHAT" --project "$PROJECT" --host-state "$HOST_STATE" --host-port "$HOST_PORT" --minutes 20
```

`CHAT` is the exact `x:<uuid>` of the fresh test chat, and `PROJECT` is its exact canonical folder. Use the exported `duplum/connector/peer.mjs` for the temporary connection. The default window is twenty minutes and cannot be extended beyond twenty. At the deadline, interrupt or terminate signal, admission and new launches stop; handlers are closed and the worker finishes before the records and locks close. No installed connection is changed.

Keep the proof folder until uncertain outcomes are understood; never repeat an uncertain send under a new ID. After the window, restart the host app and confirm its messaging line is on. Codex receiving needs a Mac; the automated Linux round trip uses a stand-in, and Windows proves private storage, discovery and refusal without launching Codex.

## For builders

Run its isolated tests from the repository root using the command in the CI workflow. They run with only Duplum's source and tests on the project import path, without Motet's source.

The restore crash tests use 17 child processes by default: two complete event
censuses, 10 explicitly named representative crash points, two batch verifiers
and three directory-flush retry checks. Each crashed operation has its own
single-thread child. Each batch verifier starts fresh from the crashed
operations and checks every independent fixture; it does not start fresh for
each fixture. The same original-byte, backup-byte, lock, gate and privacy
assertions apply in both modes. Each batch has a 30-second deadline, one live
child at a time and no grandchildren.

Before landing a restore change, explicitly set the test-only environment
variable `DUPLUM_RESTORE_FULL_MATRIX=1` and run `test_restore_engine_crashes.py`
with the same isolated test command. This keeps every instrumented cut: 521
restore points with both resume and undo continuations, plus 430 undo points.
That is 1,472 independent crash cases and 2,949 children in total, including
two census children and three retry children. Every full case uses fresh
operation and recovery processes within one 30-second deadline. The full
matrix is off by default, and a changed census fails until the stated counts
are updated. This switch is read only by tests; it cannot enable the dormant
restore command.

<details>
<summary>What Duplum contains</summary>

Duplum contains request lifecycle rules, transcript primitives, continuation utilities, private-file handling, progress metadata, provider and bounded chat discovery, readiness wording, shared channel checks, Claude reply receipt validation, offline recovery, Codex and Claude delivery and reply capture, and retired reply-notice compatibility. It also contains the bridge's request record and reply handling (`peer_bridge.py`), the shared Antigravity inbox (`peer_inbox.py`), admission of ordinary owner messages (`owner_admission.py`) and the contract with the host app (`host.py`). The Python package uses only the standard library and supports Python 3.9 or later. The MCP connector, its fixtures and Node tests live in `connector/`, with its own pinned SDK dependency.

</details>

<details>
<summary>The import fence</summary>

The import fence catches accidental dependencies, including imports inside functions. It is not a sandbox against deliberate dynamic code loading. Duplum uses package-qualified imports.

</details>

<details>
<summary>Packaging</summary>

Packaging uses the long-supported setuptools configuration format in `setup.cfg`, including the SPDX licence identifier and licence/NOTICE files; `pyproject.toml` selects the build backend. The version is defined once in the package and read by the build metadata. Source checkouts require no installation.

</details>
