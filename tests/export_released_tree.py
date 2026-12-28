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


COMMITTED_BYTES = ('-c', 'core.autocrlf=false', '-c', 'core.eol=lf')


def blob_id(content):
    return hashlib.sha1(b'blob %d\0' % len(content) + content).hexdigest()


def committed_blobs():
    """Every regular file of the released commit, with its Git blob ID."""
    listed = subprocess.check_output(['git', 'ls-tree', '-r', '-z', '--full-tree', RELEASE], cwd=ROOT)
    blobs = {}
    for entry in filter(None, listed.split(b'\0')):
        meta, name = entry.split(b'\t', 1)
        mode, kind, oid = meta.decode('ascii').split()
        if kind != 'blob' or mode not in ('100644', '100755'):
            raise ValueError('The released commit holds an unsupported entry.')
        blobs[name.decode('utf-8')] = oid
    return blobs


def export(destination):
    destination = Path(destination).resolve()
    if destination.exists():
        raise ValueError('The released export destination must not exist.')
    actual = subprocess.check_output(['git', 'rev-parse', RELEASE + '^{commit}'],
                                     cwd=ROOT, text=True).strip()
    if actual != RELEASE:
        raise ValueError('The exact released commit is unavailable.')
    # The committed bytes on every system: no line-ending conversion from the
    # checkout's settings (Git for Windows turns core.autocrlf on).
    raw = subprocess.check_output(['git', *COMMITTED_BYTES, 'archive', '--format=tar', RELEASE], cwd=ROOT)
    blobs = committed_blobs()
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
            if blob_id(content) != blobs.get(item.name):
                raise ValueError('The released archive differs from the committed bytes.')
            target.write_bytes(content)
            files[item.name] = hashlib.sha256(content).hexdigest()
    if sorted(files) != sorted(blobs):
        raise ValueError('The released archive does not hold exactly the committed files.')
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
