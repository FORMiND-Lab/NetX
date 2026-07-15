#!/usr/bin/env bash
# Fetch the real ICCAD'22 Problem-A example circuits shipped with the
# reference repos (not committed here to keep third-party files out of git).
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p real && cd real
tmp=$(mktemp -d)
git clone --depth 1 https://github.com/LittleBlackCQ/arisca "$tmp/arisca"
git clone --depth 1 https://github.com/LittleBlackCQ/gate-spy "$tmp/gate-spy"
cp "$tmp"/arisca/examples/*.aig .
cp "$tmp"/gate-spy/examples/iccad22_test01.v .
rm -rf "$tmp"
cat > iccad22a_test17.words <<'EOF'
in1:31 in2:32 in3:32 -> out1:33 out2:1 out3:1 out4:33 out5:1 out6:1
EOF
echo "done: $(ls)"
