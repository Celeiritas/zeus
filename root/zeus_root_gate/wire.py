"""Reading one HTTP request strictly and writing one JSON answer (design §16.4 steps 5b to 5d).

Tailscale Serve is the only client, so this understands exactly what it sends: one HTTP/1.x request with a
Content-Length, answered once, then the connection closes. Anything unusual (a bare newline, a folded header, a control
character, a chunked body) is refused, never repaired. Every byte is read under one deadline for the whole request.
"""
import json
import re
import socket
import time

from .refusal import Refused

HEAD_MAX = 32768               # Serve passes the browser's own headers on, cookies of the same host included
BODY_MAX = 16384
HEADERS_MAX = 100
DRAIN_S = 0.5
PATHS = ("begin", "finish", "result", "reach", "history", "enrol")
_REQUEST = re.compile(r"([!#$%&'*+.^_`|~0-9A-Za-z-]{1,32}) ([!-~]{1,2048}) HTTP/1\.[01]")
_HEADER = re.compile(r"([!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}):[ \t]*([^\x00-\x08\x0a-\x1f\x7f]*)")
_LENGTH = re.compile(r"[0-9]{1,10}")
_REASONS = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
            409: "Conflict", 411: "Length Required", 413: "Content Too Large", 415: "Unsupported Media Type",
            429: "Too Many Requests", 500: "Internal Server Error", 503: "Service Unavailable"}


class Gone(Exception):
    """The other end closed, or sent too slowly: nobody is left to answer."""


class Head:
    """The request line and headers: method, target, and every value of a header under its lowercase name."""

    def __init__(self, method, target, headers):
        self.method, self.target, self.headers = method, target, headers

    def all(self, name):
        return self.headers.get(name, [])

    def one(self, name):
        """The value of a header that appears exactly once, else None (missing, or sent twice)."""
        values = self.all(name)
        return values[0] if len(values) == 1 else None


def _receive(conn, n, deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise Gone
    conn.settimeout(left)
    try:
        data = conn.recv(n)
    except OSError:                         # a timeout is one too
        raise Gone from None
    if not data:
        raise Gone
    return data


def read_head(conn, deadline):
    """(Head, the first bytes of the body that came with it)."""
    data = b""
    while True:
        end = data.find(b"\r\n\r\n")
        if end >= 0:
            break
        if len(data) >= HEAD_MAX:
            raise Refused("head")
        data += _receive(conn, HEAD_MAX - len(data), deadline)
    lines = data[:end].decode("latin-1").split("\r\n")
    request = _REQUEST.fullmatch(lines[0])
    if request is None or len(lines) - 1 > HEADERS_MAX:
        raise Refused("head")
    headers = {}
    for line in lines[1:]:
        m = _HEADER.fullmatch(line)
        if m is None:
            raise Refused("head")
        headers.setdefault(m.group(1).lower(), []).append(m.group(2).rstrip(" \t"))
    return Head(request.group(1), request.group(2), headers), data[end + 4:]


def check_method_and_size(head):
    """5b: only POST, only the six paths, and a Content-Length of at most 16 KB. Returns (call, length).

    Serve takes its mount point `/api` off the path before it passes a request on, so `/begin` arrives; `/api/begin`
    is the same call, should a version of Serve leave it on."""
    if head.method != "POST":
        raise Refused("method")
    target = head.target[4:] if head.target.startswith("/api/") else head.target
    if not target.startswith("/") or target[1:] not in PATHS:
        raise Refused("path")
    if head.all("transfer-encoding"):
        raise Refused("chunked")
    length = head.one("content-length")
    if length is None or not _LENGTH.fullmatch(length):
        raise Refused("length")
    if int(length) > BODY_MAX:
        raise Refused("size")
    return target[1:], int(length)


def check_origin(head, origin):
    """5c: only the key page's own requests, decided on the headers alone, before the body is read."""
    if head.one("origin") != origin:
        raise Refused("origin")
    if head.all("sec-fetch-site") not in ([], ["same-origin"]):
        raise Refused("origin")
    kind = head.one("content-type")
    if kind is None or not re.fullmatch(r'application/json(?:[ \t]*;[ \t]*charset="?utf-8"?)?', kind, re.I):
        raise Refused("content-type")


def read_body(conn, first, length, deadline):
    data = first[:length]
    while len(data) < length:
        data += _receive(conn, length - len(data), deadline)
    return data


def answer(conn, status, obj, deadline):
    """One JSON answer with the three headers of 5d and never an Access-Control-* one. A client that went away is
    not an error."""
    body = json.dumps(obj, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
    head = ["HTTP/1.1 %d %s" % (status, _REASONS[status]), "Content-Type: application/json",
            "Cache-Control: no-store", "X-Content-Type-Options: nosniff", "Content-Length: %d" % len(body),
            "Connection: close"] + (["Allow: POST"] if status == 405 else [])
    try:
        conn.settimeout(max(0.1, deadline - time.monotonic()))
        conn.sendall("\r\n".join(head).encode("ascii") + b"\r\n\r\n" + body)
    except OSError:
        pass


def finish(conn):
    """Close politely: a request refused before its body was read still has bytes on the way, and closing on them
    would reset the connection and lose the answer. They are thrown away unread, for half a second and 64 KB at most."""
    try:
        conn.shutdown(socket.SHUT_WR)
        end, left = time.monotonic() + DRAIN_S, 65536
        while left > 0 and time.monotonic() < end:
            conn.settimeout(max(0.01, end - time.monotonic()))
            data = conn.recv(8192)
            if not data:
                break
            left -= len(data)
    except OSError:
        pass
    finally:
        conn.close()
