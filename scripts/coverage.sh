#!/usr/bin/env bash
# Line coverage of the C, C++ and Java code by the host tests, and the source files that no
# test compiles or loads at all.
#   scripts/coverage.sh [test_all.sh group ...]     default: hook renderers java wireless
# Writes build/coverage/summary.md and build/coverage/lines.json. Needs clang with its
# llvm-profdata and llvm-cov (LLVM_BIN to choose), a JDK 8, and downloads JaCoCo once.
# Shell, Python and Rust are not measured.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
[ "$#" -gt 0 ] || set -- hook renderers java wireless

OUT="$ROOT/build/coverage"
rm -rf "$OUT/work"
mkdir -p "$OUT/work/bin" "$OUT/work/objects" "$OUT/work/raw" "$OUT/work/classes"

CLANG=$(command -v clang)
CLANGXX=$(command -v clang++)
LLVM_BIN=${LLVM_BIN:-$(dirname "$(readlink -f "$CLANG")")}

# Every compiler name the tests use goes through a wrapper that adds the instrumentation and
# keeps a copy of what was linked, because the tests delete their binaries.
for tool in cc gcc clang c++ g++ clang++; do
    case "$tool" in *++) real=$CLANGXX ;; *) real=$CLANG ;; esac
    cat > "$OUT/work/bin/$tool" <<EOF
#!/usr/bin/env bash
for arg in "\$@"; do
    # Other targets and freestanding code have no profile runtime.
    case "\$arg" in -target|--target=*|-nostdlib|-ffreestanding|--analyze|-E|-print-*|--version)
        exec "$real" "\$@" ;;
    esac
done
"$real" "\$@" -fprofile-instr-generate -fcoverage-mapping \\
    -mllvm -runtime-counter-relocation -Wno-unused-command-line-argument || exit
output=a.out; previous=
for arg in "\$@"; do
    [ "\$previous" != -o ] || output=\$arg
    [ "\$arg" != -c ] || exit 0
    previous=\$arg
done
[ ! -f "\$output" ] || cp "\$output" "$OUT/work/objects/\$\$-\${output##*/}"
EOF
    chmod +x "$OUT/work/bin/$tool"
done
export PATH="$OUT/work/bin:$PATH"
# %c keeps the counters in the file while the program runs, so that a child that ends with
# _exit() or a signal counts too.
export LLVM_PROFILE_FILE="$OUT/work/raw/%c%m.profraw"

JACOCO=0.8.16
fetch() {
    [ -f "$OUT/$1" ] || curl -sSfL --retry 5 -o "$OUT/$1" "https://repo1.maven.org/maven2/org/jacoco/$2"
    echo "$3  $OUT/$1" | sha256sum -c --quiet
}
fetch agent.jar "org.jacoco.agent/$JACOCO/org.jacoco.agent-$JACOCO-runtime.jar" 37ae2f374ad77e85c59c6e5b46565226c3ac3cb460ac19de0bcb844ac2f43e33
fetch cli.jar "org.jacoco.cli/$JACOCO/org.jacoco.cli-$JACOCO-nodeps.jar" 1f2a806225623fbd9f53d1ee0e42a6975323de0adebe01c12fc464ed147d756a
export JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:-} -javaagent:$OUT/agent.jar=destfile=$OUT/work/java.exec,append=true,classdumpdir=$OUT/work/classes,includes=com.luka.*:de.*"

# make would keep the objects of an earlier build, without the instrumentation.
make -s -C apac_decoder clean

status=0
bash scripts/test_all.sh --fast "$@" || status=$?
unset JAVA_TOOL_OPTIONS

LLVM_BIN="$LLVM_BIN" python3 scripts/coverage_report.py "$OUT"
[ "$status" -eq 0 ] || echo "WARNING: some tests failed, the coverage is incomplete" >&2
exit "$status"
