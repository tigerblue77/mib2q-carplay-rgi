#!/usr/bin/env python3
"""Sign the install package, and check one that was downloaded.

  release_signature.py sign MOD_DIR KEY       sign mod/carplay/manifest.sha256 with an SSH key
  release_signature.py verify ZIP|MOD_DIR     check the signature, then every file against the manifest

prepare_install.sh signs when CARPLAY_SIGN_KEY names the key. It is an Ed25519 key of ssh-keygen (a
passphrase and ssh-agent work as usual), whose public half is in deploy/release/allowed_signers. The
private key never goes in the repository or on GitHub: whoever has it can sign an install package.
"""
import argparse
import hashlib
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

NAMESPACE = 'mib2q-carplay-release'
SIGNERS = Path(__file__).resolve().parents[1] / 'deploy/release/allowed_signers'
MANIFEST = 'carplay/manifest.sha256'
SIGNATURE = MANIFEST + '.sig'


class Refused(Exception):
    """The package must not be used; the message says why."""


def ssh_keygen(*args, **options):
    try:
        return subprocess.run(['ssh-keygen', '-Y', *map(str, args)], check=False, **options)
    except FileNotFoundError:
        raise Refused('ssh-keygen not found: install OpenSSH 8.1 or newer') from None


def check_signature(manifest: bytes, signature: bytes, signers: Path) -> None:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'signature'
        path.write_bytes(signature)
        result = ssh_keygen('verify', '-f', signers, '-I', 'release', '-n', NAMESPACE, '-s', path,
                            input=manifest, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if result.returncode:
        raise Refused('not signed by a key of ' + signers.name + ': '
                      + result.stderr.decode(errors='replace').strip())


def read_package(path: Path) -> dict:
    """The files below mod/, by their name in the manifest."""
    if path.is_dir():
        return {p.relative_to(path).as_posix(): p.read_bytes() for p in path.rglob('*') if p.is_file()}
    files = {}
    with zipfile.ZipFile(path) as package:
        for entry in package.infolist():
            if entry.is_dir():
                continue
            top, _, name = entry.filename.partition('/')
            if top != 'mod' or name in files:
                raise Refused('unexpected file ' + entry.filename)
            files[name] = package.read(entry)
    return files


def verify(path: Path, signers: Path) -> str:
    files = read_package(path)
    if MANIFEST not in files or SIGNATURE not in files:
        raise Refused('the package has no signature')
    manifest = files.pop(MANIFEST)
    check_signature(manifest, files.pop(SIGNATURE), signers)
    for line in manifest.decode().splitlines():
        want, _, name = line.partition('  ')
        if name not in files:
            raise Refused('missing file ' + name)
        if hashlib.sha256(files.pop(name)).hexdigest() != want:
            raise Refused('changed file ' + name)
    if files:
        raise Refused('file that is not in the manifest: ' + sorted(files)[0])
    return '%d files' % len(manifest.splitlines())


def sign(mod: Path, key: Path, signers: Path) -> str:
    if '(dirty)' in (mod / 'carplay/build_info.txt').read_text():
        raise Refused('built from uncommitted changes, not signed')
    (mod / SIGNATURE).unlink(missing_ok=True)
    if ssh_keygen('sign', '-f', key, '-n', NAMESPACE, mod / MANIFEST).returncode:
        raise Refused('ssh-keygen could not sign')
    return verify(mod, signers)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--signers', type=Path, default=SIGNERS, help='default: deploy/release/allowed_signers')
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('sign')
    command.add_argument('package', type=Path)
    command.add_argument('key', type=Path)
    command = commands.add_parser('verify')
    command.add_argument('package', type=Path)
    args = parser.parse_args()
    try:
        if args.command == 'sign':
            print('Signed and verified: ' + sign(args.package, args.key, args.signers))
        else:
            print('OK, signed release: ' + verify(args.package, args.signers))
    except (Refused, OSError, zipfile.BadZipFile) as error:
        print('REFUSED: %s' % error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
