#!/usr/bin/env bash
# Run a command with sh, ksh and mksh replaced by the unit's shell version, PD KSH v5.2.14.
#
#   scripts/unit_shell.sh bash scripts/test_install_dio.sh
#   scripts/unit_shell.sh --build        # only build it
#
# QNX 6.5's /bin/sh is a build of this source. mksh, ksh93, dash and later pdksh packages accept
# code that it refuses, such as $((0x10)). It is built once, into build/unit-shell, from the
# original release (public domain); the first run needs network access. This is the shell only:
# the commands, /tmp and the file systems are the PC's. A script started as /bin/sh, for
# instance through its #! line, still gets the PC's shell.
#
# The build steps come from mib2h-cluster-map (tests/unit_sim/Dockerfile), whose
# docs/Unit-shell.md lists the measured differences: https://github.com/mib2h/mib2h-cluster-map
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
DIR=$ROOT/build/unit-shell
VERSION='@(#)PD KSH v5.2.14 99/07/13.2'
SHA256=ab15bcdd50f291edc632bca351b2edce5405d4f2ce3854d3d548d721ab9bbfa6
URL=https://archive.debian.org/debian/pool/main/p/pdksh/pdksh_5.2.14.orig.tar.gz

ready() { [ -x "$DIR/bin/sh" ] && [ "$("$DIR/bin/sh" -c 'echo "$KSH_VERSION"' 2>/dev/null)" = "$VERSION" ]; }

build() (
    mkdir -p "$ROOT/build"
    T=$(mktemp -d "$ROOT/build/unit-shell.XXXXXX"); trap 'rm -rf "$T"' EXIT
    curl -fsSL --retry 3 -o "$T/src.tar.gz" "$URL"
    [ "$(python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$T/src.tar.gz")" = "$SHA256" ] ||
        { echo "wrong checksum: $URL" >&2; exit 1; }
    mkdir "$T/src" "$T/bin"
    tar -xzf "$T/src.tar.gz" -C "$T/src" --strip-components=1
    cd "$T/src"
    # Current sort and cpp: the old key syntax is gone, and cpp would split the signal list with
    # line markers unless told not to (-P).
    sed 's/sort +2n +0n/sort -k3n -k1n/' siglist.sh > siglist.new && cat siglist.new > siglist.sh
    CC=${CC:-cc}; export CC CFLAGS="-O1 -std=gnu89 -w"
    { ./configure && make CPP="$CC -E -P" ksh; } > "$T/log" 2>&1 || { tail -n 30 "$T/log" >&2; exit 1; }
    for name in sh ksh mksh; do cp ksh "$T/bin/$name"; done
    rm -rf "$DIR"; mkdir "$DIR"; mv "$T/bin" "$DIR/bin"
)

ready || build
ready || { echo "the built shell does not report $VERSION" >&2; exit 1; }
[ "${1:-}" != --build ] || exit 0
[ $# -gt 0 ] || { echo "usage: $0 --build | command [arg ...]" >&2; exit 2; }
# the installer tests try every shell of the PC unless told which one to use
CARPLAY_TEST_SHELLS=$DIR/bin/sh PATH=$DIR/bin:$PATH exec "$@"
