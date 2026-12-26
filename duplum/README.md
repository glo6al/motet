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
- **Its own licence and notice.** Apache License 2.0; see [LICENSE](LICENSE) and [NOTICE](NOTICE).

## Not yet

Running Duplum needs Motet. There is no standalone messaging service in this release. The bridge setup, status and repair commands live in `src/duplum/cli/`; their existing script paths still work. Motet loads the package straight from this folder, so there is nothing to install.

## For builders

Run its isolated tests from the repository root using the command in the CI workflow. They run with only Duplum's source and tests on the project import path, without Motet's source.

<details>
<summary>What Duplum contains</summary>

Duplum contains request lifecycle rules, transcript primitives, continuation utilities, private-file handling, progress metadata, provider and bounded chat discovery, readiness wording, shared channel checks, Claude reply receipt validation, offline recovery, Codex delivery and reply capture, and retired reply-notice compatibility. It also contains the bridge's request record and reply handling (`peer_bridge.py`), the shared Antigravity inbox (`peer_inbox.py`), admission of ordinary owner messages (`owner_admission.py`) and the contract with the host app (`host.py`). The Python package uses only the standard library and supports Python 3.9 or later. The MCP connector, its fixtures and Node tests live in `connector/`, with its own pinned SDK dependency.

</details>

<details>
<summary>The import fence</summary>

The import fence catches accidental dependencies, including imports inside functions. It is not a sandbox against deliberate dynamic code loading. Duplum uses package-qualified imports.

</details>

<details>
<summary>Packaging</summary>

Packaging uses the long-supported setuptools configuration format in `setup.cfg`, including the SPDX licence identifier and licence/NOTICE files; `pyproject.toml` selects the build backend. The version is defined once in the package and read by the build metadata. Source checkouts require no installation.

</details>
