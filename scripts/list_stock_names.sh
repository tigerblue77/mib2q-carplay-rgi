#!/bin/bash
# Make the list of names of a train's stock HMI classes, then check the Java patch against it.
#
#   scripts/list_stock_names.sh <lsd.jxe | converted jar> <train>
#   scripts/list_stock_names.sh lsd.jxe MHI2Q_ER_AUG22_P5152     ->  build/MHI2Q_ER_AUG22_P5152.sigs.gz
#
# For the owner of a unit whose train has no stock classes in java_stock/. The list holds the
# names and signatures of the classes, fields and methods, which class uses which member, and a
# hash of each class; no code, text, image or setting of the firmware. tests/StockSignatures.java
# describes the format, and `gzip -dc` shows it. It is what the Java checks need, so the list can
# be shared and the firmware file stays with its owner.
#
# lsd.jxe is /ifs/lsd.jxe on the unit. Needs a jxe2jar checkout (JXE2JAR, see java_env.sh), which
# brings its own JDK 8 for Linux x64 and Apple silicon. How to send the list: java_stock/README.md.
set -euo pipefail
[ $# -eq 2 ] && [ -f "$1" ] || { echo "usage: $0 <lsd.jxe | converted jar> <train>" >&2; exit 2; }
INPUT=$(cd "$(dirname "$1")" && pwd)/$(basename "$1"); TRAIN=$2
cd "$(dirname "$0")/.."
. scripts/java_env.sh
[ -f "$JCL_JAR" ] || { echo "ERROR: set JXE2JAR to a checkout of https://github.com/luka-dev/jxe2jar" >&2; exit 1; }
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
case "$INPUT" in
    *.jar) JAR=$INPUT ;;
    *)  echo "Converting $(basename "$INPUT"), this can take several minutes"
        JAR=$T/lsd.jar
        python3 "$JXE2JAR/src/jxe2jar.py" "$INPUT" "$JAR" > "$T/log" 2>&1 || { tail -5 "$T/log" >&2; exit 1; } ;;
esac
mkdir -p build
"$JAVA8_HOME/bin/javac" -extdirs "" -cp "$ASM_CP" -d "$T" tests/StockSignatures.java tests/JavaStockLinkageAudit.java
"$JAVA8_HOME/bin/java" -Xmx2g -cp "$T:$ASM_CP" StockSignatures "$JAR" "$TRAIN" "build/$TRAIN.sigs.gz"
bash scripts/build_java.sh > "$T/log" 2>&1 || { tail -5 "$T/log" >&2; exit 1; }
bash scripts/audit_java_variants.sh "$TRAIN" "build/$TRAIN.sigs.gz"
