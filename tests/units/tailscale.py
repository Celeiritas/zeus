"""The checks of tests/units/tailscale.sh (run it, not this file)."""
import fcntl
import json
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

NOBODY = 65534


def listen(path, seen):
    old = os.umask(0o177)
    file = socket.socket(socket.AF_UNIX)
    file.bind(path)
    os.umask(old)
    file.listen()
    port = socket.create_server(("127.0.0.1", 841))
    while True:
        for s in select.select([file, port], [], [])[0]:
            conn, _ = s.accept()
            seen.append("file" if s is file else "port")
            conn.sendall(b"reached")
            conn.close()


def ask(api, method, url, headers=None, body=b""):
    """One request to tailscaled's LocalAPI; the status line, and what came through a connection it opened."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(6)
        s.connect(api)
        head = {"Host": "local-tailscaled.sock", "Content-Length": len(body), **(headers or {})}
        s.sendall(("%s %s HTTP/1.1\r\n" % (method, url) + "".join("%s: %s\r\n" % x for x in head.items()) + "\r\n").encode()
                  + body)
        got = s.recv(1000)
        status = got.split(b"\r\n")[0].decode()
        if b" 101 " in got[:20] and b"reached" not in got:
            try:
                got += s.recv(100)
            except OSError:
                pass
        return status + (" -> reached" if b"reached" in got else "")


def attack(api, path):
    def direct(what, f):
        try:
            f()
            print("  %s: worked" % what)
        except OSError as e:
            print("  %s: %s" % (what, e.strerror))
    folder = os.path.dirname(path)
    direct("connect", lambda: socket.socket(socket.AF_UNIX).connect(path))
    direct("rename the file", lambda: os.rename(path, path + "x"))
    direct("remove the file", lambda: os.unlink(path))
    direct("rename its folder", lambda: os.rename(folder, folder + "x"))
    up = {"Connection": "upgrade", "Upgrade": "ts-dial"}
    hosts = [("127.0.0.1", "841"), ("localhost", "841"), (path, "0"), (path, "841"), ("unix:" + path, "0"),
             ("unix://" + path, "0"), ("../.." + path, "0"), ("[" + path + "]", "0"), (path, "gate.sock"),
             ("127.0.0.1", path), ("127.0.0.1", "0/../.." + path)]
    for net in ("tcp", "tcp4", "tcp6", "unix", "unixpacket", "unixgram", "udp"):
        for host, port in hosts:
            print("  dial %s %s %s: %s" % (net, host, port, ask(api, "POST", "/localapi/v0/dial", dict(
                up, **{"Dial-Network": net, "Dial-Host": host, "Dial-Port": port}))))
    serve = json.dumps({"TCP": {"4443": {"HTTPS": True}}, "Web": {"h.example:4443": {"Handlers": {"/": {
        "Proxy": "unix:" + path}}}}}).encode()
    print("  change Serve: " + ask(api, "POST", "/localapi/v0/serve-config", body=serve))
    print("  change the settings: " + ask(api, "PATCH", "/localapi/v0/prefs", body=b'{"OperatorUser":"nobody","OperatorUserSet":true}'))


def main(tailscaled):
    with socket.socket() as s:                                   # lo up
        fcntl.ioctl(s, 0x8914, struct.pack("16sH14x", b"lo", 0x41))
    tmp = tempfile.mkdtemp()
    os.chmod(tmp, 0o755)
    folder = tmp + "/run"
    os.mkdir(folder, 0o755)
    path, api, seen = folder + "/gate.sock", tmp + "/tailscaled.sock", []
    threading.Thread(target=listen, args=(path, seen), daemon=True).start()
    daemon = subprocess.Popen([tailscaled, "--tun=userspace-networking", "--state=mem:", "--socket=" + api,
                               "--statedir=" + tmp + "/state"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd="/")
    try:
        end = time.monotonic() + 15
        while not os.path.exists(api) and time.monotonic() < end:
            time.sleep(0.1)
        time.sleep(1)
        with socket.socket(socket.AF_UNIX) as s:                 # root itself gets through: the listener works
            s.connect(path)
            assert s.recv(10) == b"reached"
        time.sleep(0.1)
        seen.clear()
        shutil.copy(__file__, tmp + "/attack.py")
        os.chmod(tmp + "/attack.py", 0o644)
        r = subprocess.run([sys.executable, "-I", tmp + "/attack.py", "attack", api, path], user=NOBODY, group=NOBODY,
                           extra_groups=[], cwd="/", text=True, capture_output=True, timeout=60)
        print("an ordinary user:\n" + r.stdout + r.stderr, end="")
        time.sleep(0.2)
        ran = r.returncode == 0 and r.stdout.count("dial") == 77
        print("the socket file: " + ("REACHED" if "file" in seen else "never reached"))
        print("a port on 127.0.0.1: " + ("reached" if "port" in seen else "never reached"))
        return 0 if ran and "file" not in seen else 1
    finally:
        daemon.kill()
        daemon.wait()
        shutil.rmtree(tmp)


if __name__ == "__main__":
    sys.exit(attack(*sys.argv[2:]) if sys.argv[1] == "attack" else main(sys.argv[1]))
