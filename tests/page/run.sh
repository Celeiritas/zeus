#!/bin/bash
# tests/page/run.sh [folder with playwright] - the key page (root/page): its checks in Node, then every screen in Chromium
# with a virtual fingerprint reader, against the real gate and runner on temporary folders, in about a minute. Needs node 22, openssl, Python
# with cryptography ($PYTHON, else python3) and Playwright with Chromium (from the folder given, or a global install).
#   PICTURES=<folder> bash tests/page/run.sh     also saves a picture of every state at 360 and 412 px, light and dark
set -e
R=$(cd "$(dirname "$0")/../.." && pwd)
if [ -n "$1" ]; then PLAYWRIGHT_FROM=$(cd "$1" && pwd); export PLAYWRIGHT_FROM; fi
node --test "$R/tests/page/core.test.mjs"
node --test --test-timeout=180000 "$R/tests/page/page.test.mjs"
