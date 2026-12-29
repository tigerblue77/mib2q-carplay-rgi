#!/bin/bash
# The Java patch must link cleanly against the stock classes of every train that the
# installer accepts: tests/JavaStockLinkageAudit.java checks the member links from the
# patch to the stock classes and back.  The trains and their patch jar come from the
# installer itself, the stock classes from java_stock/trains.txt.  A train without stock
# classes prints SKIP; a train that is missing from trains.txt fails.  The stock classes are a
# jar, or the list of names that scripts/list_stock_names.sh makes from one.
#
#   scripts/audit_java_variants.sh                      # every accepted train
#   scripts/audit_java_variants.sh <train> <jar|list>   # one train, with these stock classes
set -euo pipefail
[ $# -eq 0 ] || [ $# -eq 2 ] || { echo "usage: $0 [train stock]" >&2; exit 2; }
[ $# -eq 0 ] || [ -f "$2" ] || { echo "FAIL no file $2"; exit 1; }
ONE_STOCK=${2:+$(cd "$(dirname "$2")" && pwd)/$(basename "$2")}
PROJECT_DIR=$(cd "$(dirname "$0")/.." && pwd)
. "$PROJECT_DIR/scripts/java_env.sh"; java_need_jcl audit_java_variants
JDK="$JAVA8_HOME"
ASM="$ASM_CP"
STOCK="$PROJECT_DIR/java_stock"
IFS=: read -r -a OSGI <<< "$OSGI_CP"
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
sed -n '/^java_jar()/,/^}/p;/^train_verified()/,/^}/p;/^train_field()/,/^}/p' \
    "$PROJECT_DIR/install_MoreIncredibleBash/mod/custom.sh" > "$T/installer.sh"
. "$T/installer.sh"
TRAINS=$(sed -n '/^train_verified()/,/^}/p' "$T/installer.sh" | grep -oE 'MHI2Q_[A-Z0-9_]+')
[ -n "$TRAINS" ] || { echo "FAIL no train found in train_verified()"; exit 1; }
[ $# -eq 0 ] || TRAINS=$1
"$JDK/bin/javac" -extdirs "" -cp "$ASM" -d "$T" "$PROJECT_DIR/tests/JavaStockLinkageAudit.java" \
    "$PROJECT_DIR/tests/JavaStockCompatibilityAudit.java" \
    "$PROJECT_DIR/tests/StockSignatures.java"
checked=0
for TRAIN in $TRAINS; do
    train_verified || { echo "FAIL $TRAIN: refused by train_verified() in custom.sh"; exit 1; }
    patch=$(java_jar)
    [ -n "$patch" ] || { echo "FAIL $TRAIN: the installer has no Java patch for it"; exit 1; }
    stock=$(awk -v train="$TRAIN" '$1 == train { print $2 }' "$STOCK/trains.txt")
    case "$stock" in
        "") echo "FAIL $TRAIN: not listed in java_stock/trains.txt"; exit 1 ;;
    esac
    path=${ONE_STOCK:-$STOCK/$stock}
    [ "$path" != "$STOCK/-" ] || { echo "SKIP $TRAIN (no stock classes in java_stock/)"; continue; }
    stock=$(basename "$path")
    case "$stock" in
        *.sigs.gz) listed=$(gzip -dc "$path" | sed -n '2s/^# train //p')
                   [ "$listed" = "$TRAIN" ] || { echo "FAIL $TRAIN: $stock is a list of $listed"; exit 1; } ;;
    esac
    "$JDK/bin/java" -Xmx2g -cp "$T:$ASM" JavaStockLinkageAudit \
        "$PROJECT_DIR/build/$patch" "$path" "$JCL_JAR" "${OSGI[@]}" > "$T/out" 2>&1 || {
        echo "FAIL $TRAIN: $patch vs $stock"
        grep -E '^(MISSING|ACCESS|STATIC)' "$T/out" | head -20 || tail -5 "$T/out"
        exit 1
    }
    # The CN jar is built against MU1003 and replaces whole classes, so these must be the
    # same on the other CN trains.
    if [ "$patch" = carplay_hook_cn.jar ] && [ "$stock" != CN_MU1003_lsd.jar ]; then
        "$JDK/bin/java" -cp "$T:$ASM" JavaStockCompatibilityAudit \
            "$STOCK/CN_MU1003_lsd.jar" "$path" "$PROJECT_DIR/build/$patch"
    fi
    echo "$TRAIN: $patch links cleanly against $stock"
    checked=$((checked + 1))
done
echo "Java variants: $checked of $(echo $TRAINS | wc -w | tr -d ' ') accepted trains checked PASS"
