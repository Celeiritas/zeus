"""Who is asking: the process at the other end (design §16.4 step 5a), and the device and login (5f).

**What 5a can and cannot tell.** The other end must be a root process, because Tailscale Serve is one. A program of the
normal user that connects by itself is refused. But tailscaled also opens connections for local programs (`tailscale
nc`, the LocalAPI's `dial`), and those are root's too: such a program can then write any header, the phone's address
included (tested with tailscaled 1.96.4; since 1.98 only a host name whose DNS answer changes can still do it). No
check in this file can tell the two apart. What that program gets is in root/README.md, "What stays open".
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
_ESTABLISHED = 1
_NAME = re.compile(r"[A-Za-z0-9-]{1,63}")   # one part of a DNS name


class Caller(NamedTuple):
    login: str
    node: str                  # the device's name, for people
    node_id: str               # Tailscale's stable node id, what every check compares
    ip: str

    def seen(self):
        return {"login": self.login, "node": self.node, "node_id": self.node_id, "ip": self.ip}


# --- 5a: the process at the other end ------------------------------------------------------------------------------

def _hex4(ip):
    return "%08X" % struct.unpack("=I", socket.inet_aton(ip))[0]


def _hex6(ip):                 # the same address as an IPv6 socket shows it (::ffff:a.b.c.d)
    return "0000000000000000%08X%s" % (struct.unpack("=I", b"\0\0\xff\xff")[0], _hex4(ip))


def peer_uid(ctx, conn):
    """The account of the process that holds the other end of a loopback connection, or None when that cannot be said.

    Only a socket that is established and still held by a process counts (state 01, an inode): the kernel shows uid 0
    for one whose process closed it, so without this anybody could send a request, close, and pass for root. After the
    look our own end must still be established: then the row was our caller's, and not that of a later connection that
    took over the same port."""
    try:
        (peer, pport), (ours, oport) = conn.getpeername(), conn.getsockname()
    except (OSError, ValueError):
        return None
    uid = None
    for name, to_hex in (("tcp", _hex4), ("tcp6", _hex6)):
        want = [("%s:%04X" % (to_hex(peer), pport)).encode(), ("%s:%04X" % (to_hex(ours), oport)).encode()]
        try:
            with open(ctx.proc / "net" / name, "rb") as f:
                for line in f:
                    row = line.split()
                    if len(row) > 9 and row[1:3] == want:
                        if row[3] == b"01" and row[9] != b"0":
                            uid = int(row[7])
                        break
        except (OSError, ValueError):
            continue
        if uid is not None:
            break
    try:
        if conn.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 1)[0] != _ESTABLISHED:
            return None
    except (OSError, IndexError):
        return None
    return uid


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
