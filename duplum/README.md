# Duplum

Duplum is the agent messaging infrastructure being carved out of Motet, step by step, in this repository. This first slice contains request lifecycle rules, transcript primitives, continuation utilities, private-file handling, progress metadata, provider and bounded chat discovery, readiness wording, shared channel checks, Claude reply receipt validation, offline recovery and retired reply-notice compatibility. It uses only the Python standard library and supports Python 3.9 or later.

Duplum is not yet usable without Motet. It does not provide a standalone messaging service or command-line interface in this release. Motet loads the sibling package directly from this checkout; no installation is needed.

Run its isolated tests from the repository root using the command in the CI workflow. They run with only Duplum's source and tests on the project import path, without Motet's source.

The repository's Apache License 2.0 applies; see [LICENSE](LICENSE).

The import fence catches accidental dependencies, including imports inside functions. It is not a sandbox against deliberate dynamic code loading. This first slice uses package-qualified imports.

Packaging uses the long-supported setuptools configuration format in `setup.cfg`, including the SPDX licence identifier and licence/NOTICE files; `pyproject.toml` selects the build backend. The version is defined once in the package and read by the build metadata. Source checkouts require no installation.
