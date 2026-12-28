"""Checksums for the installer (CPython + MicroPython; the unit has no sha256sum).

  stage_check.py card MANIFEST DIR    every file listed in MANIFEST ("<sha256>  <path>") is intact
                                      in DIR, so a badly copied card is refused before any change
  stage_check.py staged QUEUE ROOT    every file prepared for the switch is on disk as it was written:
                                      "mv <file> [<origin>]" lines name <file>.carplay-staged, which is
                                      hashed, compared with its origin (a path in ROOT or an
                                      absolute one), synced, read back and hashed again

Exit 0: all good. 1: at least one file differs or cannot be read; its name is printed.
"""
import os
import sys

try:
    import hashlib
except ImportError:
    import uhashlib as hashlib
try:
    import binascii
except ImportError:
    import ubinascii as binascii


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return binascii.hexlify(h.digest()).decode()


def sync():
    if hasattr(os, 'sync'):
        os.sync()
    elif os.system('sync'):
        raise OSError('sync failed')


def differs(path, want):
    try:
        if sha256(path) == want:
            return 0
        print('  CHECKSUM MISMATCH ' + path)
    except OSError:
        print('  CANNOT READ ' + path)
    return 1


def check_card(manifest, directory):
    bad = count = 0
    with open(manifest) as fp:
        for line in fp:
            want, _, name = line.rstrip('\r\n').partition('  ')
            if name:
                count += 1
                bad += differs(directory + '/' + name, want)
    if not count:
        print('  EMPTY ' + manifest)
        return 1
    return 1 if bad else 0


def check_staged(queue, root):
    files = {}
    with open(queue) as fp:
        for line in fp:
            words = line.rstrip('\n').split(' ')
            if words[0] == 'mv':   # the last entry for a file is the one that stays
                files[words[1] + '.carplay-staged'] = words[2] if len(words) > 2 else ''
    sums = {}
    bad = 0
    for path in files:
        try:
            sums[path] = sha256(path)
            origin = files[path]
            if origin:
                bad += differs(path, sha256(origin if origin.startswith('/') else root + '/' + origin))
        except OSError as err:
            print('  CANNOT READ ' + path + ' or its origin: ' + str(err))
            bad += 1
    if bad:
        return 1
    sync()
    for path in sums:
        bad += differs(path, sums[path])
    if not bad:
        print('  %d prepared files written, read back and verified' % len(sums))
    return 1 if bad else 0


def main(argv):
    if len(argv) == 4 and argv[1] == 'card':
        return check_card(argv[2], argv[3])
    if len(argv) == 4 and argv[1] == 'staged':
        return check_staged(argv[2], argv[3])
    print('usage: stage_check.py card MANIFEST DIR | staged QUEUE ROOT')
    return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv))
