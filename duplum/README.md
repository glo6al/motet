# Duplum

Duplum is the agent messaging infrastructure being carved out of Motet, step by step, in this repository. This first slice contains request lifecycle rules, transcript primitives, continuation utilities and private-file handling. It uses only the Python standard library and supports Python 3.9 or later.

Duplum is not yet usable without Motet. It does not provide a standalone messaging service or command-line interface in this release. Motet loads the sibling package directly from this checkout; no installation is needed.

Run its isolated tests from the repository root using the command in the CI workflow. They run with only Duplum's source and tests on the project import path, without Motet's source.

The repository's Apache License 2.0 applies; see [LICENSE](LICENSE).
