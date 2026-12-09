#!/usr/bin/env python3
"""Install, inspect or remove the separately authorized message helper."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import antigravity_messages_install as installer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('install', 'status', 'remove'))
    parser.add_argument('--port', type=int, default=8793)
    args = parser.parse_args()
    try:
        home = Path.home()
        result = (installer.install(home, Path(__file__).resolve().parents[1], args.port) if args.action == 'install'
                  else installer.local_state(home) if args.action == 'status' else installer.remove(home))
    except (OSError, ValueError):
        print(json.dumps({'installed': False, 'error': 'Messaging setup is unavailable.'}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
