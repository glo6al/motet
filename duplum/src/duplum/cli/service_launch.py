"""Launcher prepared for service activation in a later cut."""
import sys

from duplum.service_config import SETUP_UNAVAILABLE, resolve_release


def launch(state, *, min_reader, protocol, runner, os_name=None):
    """Resolve each start and pass an exact argument vector to the fixture runner."""
    release = resolve_release(state, min_reader=min_reader, protocol=protocol, os_name=os_name)
    return runner(release.argv)


def main():
    print(SETUP_UNAVAILABLE, file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
