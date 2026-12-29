#!/bin/bash
# A list of names (tests/StockSignatures.java) must give the Java checks the same answer as the
# stock jar it was made from. MU1301 against both patches: the CN one links, the US one does not,
# and both forms must name the same broken links. Then lists that have to be refused.
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/java_env.sh; java_need_jcl test_stock_signatures
STOCK=java_stock/CN_MU1301_lsd.jar; TRAIN=MHI2Q_CN_AUG22_P1301
[ -f build/carplay_hook.jar ] && [ -f build/carplay_hook_cn.jar ] || bash scripts/build_java.sh > /dev/null
IFS=: read -r -a OSGI <<< "$OSGI_CP"
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
LIST=$T/names.sigs.gz
fail() { echo "FAIL $1"; exit 1; }
java8() { "$JAVA8_HOME/bin/java" -Xmx1500m -cp "$T:$ASM_CP" "$@"; }
# links <stock> <patch>: the broken links, without the calling method, which a list does not hold
links() {
    java8 JavaStockLinkageAudit "build/$2" "$1" "$JCL_JAR" "${OSGI[@]}" > "$T/out" 2> "$T/err" || true
    grep -q '^JavaStockLinkageAudit: ' "$T/out" || { cat "$T/err"; fail "no result for $1 and $2"; }
    sed -nE '/^(MISSING|ACCESS|STATIC) /{ s/ STOCK ([^ .]+)\.[^ ]+ -> / STOCK \1 -> /; p; }' "$T/out" | sort -u
}
"$JAVA8_HOME/bin/javac" -extdirs "" -cp "$ASM_CP" -d "$T" tests/StockSignatures.java \
    tests/JavaStockLinkageAudit.java tests/JavaStockCompatibilityAudit.java
java8 StockSignatures "$STOCK" "$TRAIN" "$LIST" > /dev/null

links "$LIST" carplay_hook_cn.jar > "$T/clean"
[ ! -s "$T/clean" ] || fail "the CN patch does not link against the list: $(head -1 "$T/clean")"
links "$STOCK" carplay_hook.jar > "$T/jar"
links "$LIST" carplay_hook.jar > "$T/list"
for kind in PATCH STOCK; do grep -q "^MISSING $kind" "$T/jar" || fail "the US patch no longer breaks a $kind link on CN"; done
cmp "$T/jar" "$T/list" || fail "the list and the jar give different links"

java8 JavaStockCompatibilityAudit "$STOCK" "$LIST" build/carplay_hook_cn.jar > /dev/null || fail "the list differs from its own jar"
! java8 JavaStockCompatibilityAudit java_stock/US_MU1316_lsd.jar "$LIST" build/carplay_hook.jar > /dev/null 2>&1 ||
    fail "US and CN stock classes compare equal"

# Only names: no line but the four kinds, and none of the text that the stock classes hold
gzip -dc "$LIST" > "$T/text"
! sed '1,2d;$d' "$T/text" | grep -qvE '^(C [0-9]+( [^ ]+){4}|[FM] [0-9]+( [^ ]+){2}|R [si][mf]( [^ ]+){3})$' || fail "unexpected line in the list"

refused() { ! java8 JavaStockLinkageAudit build/carplay_hook_cn.jar "$2" "$JCL_JAR" > /dev/null 2>&1 || fail "accepted: $1"; }
sed '$d' "$T/text" | gzip > "$T/cut.sigs.gz"; refused "a list without its end" "$T/cut.sigs.gz"
sed '0,/^C .*de\/audi/{/^C .*de\/audi/d;}' "$T/text" | gzip > "$T/short.sigs.gz"; refused "a list with a missing class" "$T/short.sigs.gz"
! bash scripts/audit_java_variants.sh MHI2Q_CN_AUG22_P1002 "$LIST" > /dev/null 2>&1 || fail "accepted: the list of another train"
echo "Stock names: same $(wc -l < "$T/jar" | tr -d ' ') broken links as the jar, bad lists refused PASS"
