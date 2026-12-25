#!/bin/bash
# tests/page/run.sh [folder with playwright] - the key page (root/page): its checks in Node, then every screen in Chromium
# with a virtual fingerprint reader, against the real gate and runner on temporary folders. Two browsers side by side, half
# of the tests each: about 80 seconds. Needs node 22, openssl, Python with cryptography ($PYTHON, else python3) and
# Playwright with Chromium (from the folder given, or a global install).
#   PICTURES=<folder> bash tests/page/run.sh     also saves a picture of every state at 360 and 412 px, light and dark
set -e
R=$(cd "$(dirname "$0")/../.." && pwd)
if [ -n "$1" ]; then PLAYWRIGHT_FROM=$(cd "$1" && pwd); export PLAYWRIGHT_FROM; fi
node --test "$R/tests/page/core.test.mjs"
HALF=0 node --test --test-timeout=180000 "$R/tests/page/page.test.mjs" & one=$!
HALF=1 node --test --test-timeout=180000 "$R/tests/page/page.test.mjs" & two=$!
bad=0; wait $one || bad=1; wait $two || bad=1
node --test --test-timeout=30000 "$R/tests/page/review.test.mjs" "$R/tests/page/third.test.mjs" || bad=1       # an outside reviewer's, with answers made up in the test
exit $bad
