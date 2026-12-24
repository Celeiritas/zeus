"""Who is asking: the process at the other end (design §16.4 step 5a), and the device and login (5f).

**5a has two layers.** The gate's socket is a file that only root can open (its unit), and the gate asks the kernel who
connected. Tailscale Serve is root and may; a program of the normal user may not. Nor can it ask tailscaled to do it:
tailscaled opens connections for local programs by address and port only, never to a socket file, and only root can point
Serve at one (tested with 1.96.4 and 1.104.0, tests/units/tailscale.sh; a port on 127.0.0.1 did not pass that test).
"""
import ipaddress
import re
import socket
import struct
import threading
import time
from typing import NamedTuple

from zeus_root import canon, config
from zeus_root.serve import TAILSCALE

from .refusal import Refused

COMMAND_S = 5                  # one question to tailscaled
OWN_KEEP_S = 60                # how long the server's own addresses are remembered
_NAME = re.compile(r"[A-Za-z0-9-]{1,63}")   # one part of a DNS name


class Caller(NamedTuple):
    login: str
    node: str                  # the device's name, for people
    node_id: str               # Tailscale's stable node id, what every check compares
    ip: str

    def seen(self):
        return {"login": self.login, "node": self.node, "node_id": self.node_id, "ip": self.ip}


# --- 5a: the process at the other end ------------------------------------------------------------------------------

def peer_uid(conn):
    """The account that connected, as the kernel noted it at that moment (SO_PEERCRED): nothing the other end does later
    changes it. None when it cannot be read."""
    try:
        return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
    except (OSError, struct.error):
        return None


# --- 5f: the device and the login ----------------------------------------------------------------------------------

def _plain(ip):
    """An address in one form: ::ffff:a.b.c.d is a.b.c.d."""
    return getattr(ip, "ipv4_mapped", None) or ip


def kernel_addresses(ctx):
    """Every address of this server that the kernel knows, from /proc/net (no network access is needed to read it)."""
    found, last = set(), None
    with open(ctx.proc / "net" / "fib_trie", encoding="ascii") as f:
        for line in f:
            m = re.fullmatch(r"\s*\|-- ([0-9.]+)\s*", line)
            if m:
                last = m.group(1)
            elif last and re.fullmatch(r"\s*/32 host LOCAL\s*", line):
                found.add(ipaddress.ip_address(last))
    try:
        with open(ctx.proc / "net" / "if_inet6", encoding="ascii") as f:
            found.update(ipaddress.ip_address(int(line.split()[0], 16).to_bytes(16, "big")) for line in f if line.strip())
    except FileNotFoundError:          # IPv6 is switched off
        pass
    return found


class Who:
    """Asks tailscaled one question at a time and remembers the server's own addresses for a minute."""

    def __init__(self, ctx):
        self.ctx, self._own, self._until = ctx, frozenset(), 0.0
        self._lock = threading.Lock()

    def _ask(self, *args):
        if not self._lock.acquire(timeout=2 * COMMAND_S):
            raise Refused("identity")
        try:
            res = self.ctx.cmd([TAILSCALE, *args], COMMAND_S)
        finally:
            self._lock.release()
        if res.code != 0:
            raise Refused("identity")
        return res.out

    def own_addresses(self):
        """The server's own addresses: what the kernel has and what Tailscale says, so a way of running tailscaled
        that gives the kernel no Tailscale address is covered too. Either one unreadable refuses."""
        if time.monotonic() >= self._until:
            try:
                kernel = kernel_addresses(self.ctx)
                tailscale = {ipaddress.ip_address(x) for x in self._ask("ip").split()}
            except (OSError, ValueError, IndexError):
                raise Refused("identity") from None
            if ipaddress.ip_address("127.0.0.1") not in kernel or not tailscale:
                raise Refused("identity")
            self._own, self._until = frozenset(map(_plain, kernel | tailscale)), time.monotonic() + OWN_KEEP_S
        return self._own

    def caller(self, head):
        """Exactly one login, exactly one address that is not the server's own, and a device at that address whose
        user is that login. A missing header refuses; the address's range never decides."""
        login, forwarded = head.one("tailscale-user-login"), head.one("x-forwarded-for")
        if login is None or not config.LOGIN_RE.fullmatch(login) or forwarded is None:
            raise Refused("identity")
        if head.all("tailscale-funnel-request"):
            raise Refused("identity")
        try:
            ip = _plain(ipaddress.ip_address(forwarded))
        except ValueError:                             # no address, or more than one
            raise Refused("identity") from None
        if ip.is_loopback or ip.is_unspecified or getattr(ip, "scope_id", None) or ip in self.own_addresses():
            raise Refused("identity")
        node, node_id = self._device(str(ip), login)
        return Caller(login, node, node_id, str(ip))

    def _device(self, ip, login):
        try:
            who = canon.strict_loads(self._ask("whois", "--json", ip).encode("utf-8"))
            device, user = who["Node"], who["UserProfile"]
            node_id, name, owner = device["StableID"], device.get("ComputedName") or device["Name"], user["LoginName"]
            tags = device.get("Tags")
        except (canon.Malformed, KeyError, TypeError, AttributeError, UnicodeEncodeError):
            raise Refused("identity") from None
        if tags or owner != login or not isinstance(node_id, str) or not config.NODE_ID_RE.fullmatch(node_id):
            raise Refused("identity")
        name = name.split(".")[0] if isinstance(name, str) else ""
        if not _NAME.fullmatch(name):
            raise Refused("identity")
        return name, node_id
