#!/bin/bash
# tests/units/tailscale.sh <tailscaled> - can a normal user get a real tailscaled to open the gate's socket for them?
# (docs/design.md §16.9.) In a network of its own, without a login: tailscaled runs as root, `nobody` tries the socket
# file directly, through tailscaled's `dial` in every spelling, and by changing Serve. A listener on 127.0.0.1 stands
# beside it for comparison: what the gate used before. Exit 1 when one try reaches the socket. Needs root and the
# program (built from source, or the distribution's); tests/run.sh does not run it.
set -e
[ "$(id -u)" = 0 ] && [ -x "$1" ] || { echo "usage: sudo bash tests/units/tailscale.sh <tailscaled>" >&2; exit 2; }
exec unshare --net --pid --fork --kill-child --mount-proc /usr/bin/python3 -I "$(dirname "$0")/tailscale.py" "$(realpath "$1")"
