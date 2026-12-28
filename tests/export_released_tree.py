"""Export the pinned released test oracle from local Git objects; never fetch."""
import argparse
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import subprocess
import tarfile

RELEASE = '86e51dd266cd477db656cff76f1ff9d74f27d730'
ROOT = Path(__file__).resolve().parents[1]


def export(destination):
    destination = Path(destination).resolve()
    if destination.exists():
        raise ValueError('The released export destination must not exist.')
    actual = subprocess.check_output(['git', 'rev-parse', RELEASE + '^{commit}'],
                                     cwd=ROOT, text=True).strip()
    if actual != RELEASE:
        raise ValueError('The exact released commit is unavailable.')
    raw = subprocess.check_output(['git', 'archive', '--format=tar', RELEASE], cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        members = archive.getmembers()
        for item in members:
            name = PurePosixPath(item.name)
            if (name.is_absolute() or '..' in name.parts or '\\' in item.name
                    or not (item.isdir() or item.isfile())):
                raise ValueError('The released archive contains an unsupported path.')
        destination.mkdir(parents=True)
        files = {}
        for item in members:
            target = destination.joinpath(*PurePosixPath(item.name).parts)
            if item.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            content = archive.extractfile(item).read()
            target.write_bytes(content)
            files[item.name] = hashlib.sha256(content).hexdigest()
    manifest = dict(commit=RELEASE, files=files)
    Path(str(destination) + '.manifest.json').write_text(
        json.dumps(manifest, sort_keys=True, indent=2) + '\n', encoding='utf-8')
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination')
    args = parser.parse_args()
    manifest = export(args.destination)
    print('Exported', manifest['commit'], 'with', len(manifest['files']), 'files.')


if __name__ == '__main__':
    main()
