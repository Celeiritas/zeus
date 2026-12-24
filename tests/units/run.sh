#!/bin/bash
# tests/units/run.sh - run root/units/ for real: a throwaway systemd in its own namespaces (processes, mounts, network,
# cgroups) on a copy-on-write /usr, with the gate, the runner, the timers and a pretend Tailscale. Needs Linux, root,
# systemd, and /usr/bin/python3 with cryptography; about half a minute. Nothing outside a temporary folder changes.
#   sudo bash tests/units/run.sh            every check (tests/units/checks.py), exit 1 when one fails
#   sudo bash tests/units/run.sh --idle     and wait for the gate's idle exit (two minutes more)
# tests/run.sh does not run it, because it needs root. What it cannot show is in root/README.md.
set -e
R=$(cd "$(dirname "$0")/../.." && pwd)
[ "$(id -u)" = 0 ] || { echo "tests/units/run.sh: needs root" >&2; exit 2; }
if [ "$1" != --inside ]; then
  D=$(mktemp -d); mkdir "$D/ns" "$D/out"; : > "$D/out/log"
  unshare --fork --kill-child --pid --mount --uts --ipc --net --cgroup --propagation private \
    bash "$0" --inside "$D" "$1" > "$D/out/systemd.log" 2>&1 &
  P=$!; trap 'kill -9 $P 2>/dev/null || true; wait $P 2>/dev/null || true; rm -rf --one-file-system "$D"' EXIT
  LIMIT=$([ "$1" = --idle ] && echo 330 || echo 150)
  until [ -e "$D/out/done" ]; do
    sleep 0.2
    if ! kill -0 $P 2>/dev/null || [ $SECONDS -ge "$LIMIT" ]; then
      cat "$D/out/log" "$D/out/systemd.log"; echo "tests/units/run.sh: no verdict"; exit 1
    fi
  done
  cat "$D/out/log"; [ "$(cat "$D/out/done")" = 0 ] || { grep -aE 'zeus|probe|checks' "$D/out/systemd.log" | tail -40; exit 1; }
  exit 0
fi
OUT=$2/out; D=$2/ns; S=$D/root; mount -t tmpfs tmpfs "$D"; mkdir -p "$S" "$D/up" "$D/work"
mount --bind "$S" "$S"                                  # systemd wants its root to be a mount
mkdir -p "$S"/{usr,etc/systemd/system,etc/sysusers.d,etc/tmpfiles.d,etc/zeus-root,run,tmp,var/lib,var/log,proc,sys,dev,root,home/user,repo,out}
chmod 1777 "$S/tmp"; chmod 755 "$D"; mount --bind "$OUT" "$S/out"
for d in bin sbin lib lib64; do [ -L /$d ] && cp -a /$d "$S/$d"; done
mount -t overlay overlay -o "lowerdir=/usr,upperdir=$D/up,workdir=$D/work" "$S/usr"
mount --bind "$R" "$S/repo"; mount -o remount,ro,bind "$S/repo"
cp /etc/ld.so.cache "$S/etc/"; [ ! -d /etc/alternatives ] || cp -a /etc/alternatives "$S/etc/"; : > "$S/etc/machine-id"; echo unit-test > "$S/etc/hostname"
printf 'root:x:0:0::/root:/bin/sh\nuser:x:1000:1000::/home/user:/bin/sh\nnobody:x:65534:65534::/:/usr/sbin/nologin\n' > "$S/etc/passwd"
printf 'root:x:0:\nuser:x:1000:\nnogroup:x:65534:\n' > "$S/etc/group"
printf 'passwd: files\ngroup: files\n' > "$S/etc/nsswitch.conf"
mount -t proc proc "$S/proc"; mount -t sysfs sysfs "$S/sys"; mount -t cgroup2 cgroup2 "$S/sys/fs/cgroup"
mount -o remount,bind,ro "$S/proc/sys" 2>/dev/null || { mount --bind "$S/proc/sys" "$S/proc/sys"; mount -o remount,bind,ro "$S/proc/sys"; }
mount -t tmpfs -o mode=755 tmpfs "$S/run"; mount -t tmpfs -o mode=755 tmpfs "$S/dev"
for n in null zero full random urandom tty; do : > "$S/dev/$n"; mount --bind /dev/$n "$S/dev/$n"; done
ln -s /proc/self/fd "$S/dev/fd"; ln -s pts/ptmx "$S/dev/ptmx"; mkdir -m 1777 "$S/dev/shm"; : > "$S/dev/console"; mount --bind "$OUT/systemd.log" "$S/dev/console"
PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 "$R/tests/units/checks.py" prepare "$S"
cat > "$S/etc/systemd/system/default.target" <<U
[Unit]
Requires=basic.target zeus-root-gate.socket zeus-root-run.path
Wants=zeus-root-boot.service tailscaled.service checks.service
After=basic.target
U
echo "$3" > "$S/etc/checks-args"
export container=zeus-unit-test
exec chroot "$S" /usr/lib/systemd/systemd --system --log-target=console --log-level=notice --show-status=no
