#!/bin/bash
# scripts/build-root.sh [folder] - build the two root-side programs as one file each (Python zipapps): zeus-root and
# zeus-root-gate, into dist/ or the folder given. The gate's file also holds zeus_root, whose pure checks it uses;
# zeus-root's file never holds the gate. Nothing is installed: that is the installer's work (Z5, root/README.md).
set -e
R=$(cd "$(dirname "$0")/.." && pwd); OUT=${1:-$R/dist}; mkdir -p "$OUT"
PY=${PYTHON:-python3}
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
one() {   # one <file> <package with main()> <package...>
  local name=$1 main=$2; shift 2; mkdir -p "$T/$name"
  for p in "$@"; do cp -r "$R/root/$p" "$T/$name/$p"; done
  find "$T/$name" -name __pycache__ -type d -exec rm -rf {} +
  printf 'import sys\n\nfrom %s\n\nsys.exit(main(%s))\n' "$main" "$ARGS" > "$T/$name/__main__.py"
  "$PY" -m zipapp "$T/$name" -o "$OUT/$name" -p "/usr/bin/python3 -I"
  chmod 755 "$OUT/$name"
}
ARGS='sys.argv[1:]' one zeus-root 'zeus_root.cli import main' zeus_root
ARGS='' one zeus-root-gate 'zeus_root_gate.__main__ import main' zeus_root zeus_root_gate
echo "built $OUT/zeus-root and $OUT/zeus-root-gate"
