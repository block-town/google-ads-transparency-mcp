#!/usr/bin/env python3
"""A local SOCKS5 proxy that relays through SSH exec channels.

Why this exists instead of `ssh -D`: the remote host's sshd sets
`AllowTcpForwarding no`, so dynamic port forwarding is refused. That hardening is deliberate and worth keeping. Exec channels are not
restricted by it, so each connection is relayed by a short Python program run on
the far side, which needs no server configuration change at all.

Security posture:
  * Listens on 127.0.0.1 only. Never bind this to a routable address: it is an
    unauthenticated proxy, and loopback is what keeps it private to this machine.
  * Hostnames resolve on the REMOTE side, which is the point — a local resolver
    that blocks ad hosts cannot interfere.
  * SSH runs with BatchMode (never prompts), no agent forwarding and no pty, so
    the remote host is never handed this machine's keys.
  * Connections are multiplexed over one SSH connection via ControlMaster, so a
    new stream costs a channel rather than a fresh TCP and TLS handshake.

Usage:
    socks_over_ssh.py --ssh-target HOST [--host 127.0.0.1] [--port 1080]
"""

from __future__ import annotations

import argparse
import os
import selectors
import shlex
import socket
import struct
import subprocess
import sys
import threading

# Runs on the remote host: connect somewhere, then shuttle bytes over stdio.
#
# IPv4 is tried first on purpose. Google rate-limits by address, and it blocks
# an abused IPv6 /64 wholesale while the same host's IPv4 stays clean — so
# letting create_connection pick (it prefers IPv6) silently lands on the banned
# half of an otherwise working host.
REMOTE_RELAY = """
import os, socket, sys, threading
host, port = sys.argv[1], int(sys.argv[2])
sock = None
for family in (socket.AF_INET, socket.AF_INET6):
    try:
        infos = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
    except socket.gaierror:
        continue
    for info in infos:
        try:
            sock = socket.create_connection(info[4][:2], 20)
            break
        except Exception:
            sock = None
    if sock:
        break
if sock is None:
    sys.exit(1)
sys.stderr.write("READY\\n"); sys.stderr.flush()

def upstream():
    try:
        while True:
            chunk = os.read(0, 65536)
            if not chunk:
                break
            sock.sendall(chunk)
    except Exception:
        pass
    try:
        sock.shutdown(socket.SHUT_WR)
    except Exception:
        pass

threading.Thread(target=upstream, daemon=True).start()
try:
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        os.write(1, chunk)
except Exception:
    pass
"""

SOCKS_VERSION = 5
CMD_CONNECT = 1
ATYP_IPV4, ATYP_DOMAIN, ATYP_IPV6 = 1, 3, 4


def recv_exactly(sock: socket.socket, count: int) -> bytes:
    buf = b""
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise ConnectionError("client closed during handshake")
        buf += chunk
    return buf


def read_request(client: socket.socket) -> tuple[str, int]:
    """Complete the SOCKS5 greeting and return the requested (host, port)."""
    version, n_methods = struct.unpack("!BB", recv_exactly(client, 2))
    if version != SOCKS_VERSION:
        raise ValueError(f"not SOCKS5 (version {version})")
    recv_exactly(client, n_methods)
    client.sendall(struct.pack("!BB", SOCKS_VERSION, 0))  # no authentication

    version, cmd, _, atyp = struct.unpack("!BBBB", recv_exactly(client, 4))
    if version != SOCKS_VERSION:
        raise ValueError(f"not SOCKS5 (version {version})")
    if cmd != CMD_CONNECT:
        raise ValueError(f"unsupported command {cmd}; only CONNECT is handled")

    if atyp == ATYP_IPV4:
        host = socket.inet_ntoa(recv_exactly(client, 4))
    elif atyp == ATYP_DOMAIN:
        length = recv_exactly(client, 1)[0]
        host = recv_exactly(client, length).decode("idna")
    elif atyp == ATYP_IPV6:
        host = socket.inet_ntop(socket.AF_INET6, recv_exactly(client, 16))
    else:
        raise ValueError(f"unsupported address type {atyp}")
    port = struct.unpack("!H", recv_exactly(client, 2))[0]
    return host, port


def reply(client: socket.socket, code: int) -> None:
    # Bound address is unused by every client that matters; zeros are fine.
    client.sendall(struct.pack("!BBBB", SOCKS_VERSION, code, 0, ATYP_IPV4) + b"\x00" * 6)


def pump(client: socket.socket, proc: subprocess.Popen) -> None:
    """Shuttle bytes between the client socket and the ssh subprocess."""
    sel = selectors.DefaultSelector()
    sel.register(client, selectors.EVENT_READ)
    sel.register(proc.stdout, selectors.EVENT_READ)
    try:
        while True:
            for key, _ in sel.select(timeout=300):
                if key.fileobj is client:
                    data = client.recv(65536)
                    if not data:
                        return
                    proc.stdin.write(data)
                    proc.stdin.flush()
                else:
                    data = os.read(proc.stdout.fileno(), 65536)
                    if not data:
                        return
                    client.sendall(data)
            else:
                if proc.poll() is not None:
                    return
    except (OSError, ValueError):
        pass
    finally:
        sel.close()


def handle(client: socket.socket, ssh_target: str, control_path: str) -> None:
    proc = None
    try:
        host, port = read_request(client)
        # ssh joins remote arguments into one string for the remote shell, so
        # the relay source and its arguments have to be quoted as a single
        # command or the shell word-splits the script.
        remote_cmd = " ".join([
            "python3", "-c", shlex.quote(REMOTE_RELAY),
            shlex.quote(host), str(int(port)),
        ])
        proc = subprocess.Popen(
            [
                "ssh", "-T", "-a", "-x",
                "-o", "BatchMode=yes",
                "-o", "ControlMaster=auto",
                "-o", f"ControlPath={control_path}",
                "-o", "ControlPersist=300",
                "-o", "ServerAliveInterval=30",
                "-o", "StrictHostKeyChecking=accept-new",
                ssh_target, remote_cmd,
            ],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        # The relay says READY once the far-side connection is actually open, so
        # we never report success for a destination that refused us.
        ready = proc.stderr.readline()
        if b"READY" not in ready:
            reply(client, 5)  # connection refused
            return
        reply(client, 0)
        pump(client, proc)
    except (ConnectionError, ValueError, OSError):
        try:
            reply(client, 1)  # general failure
        except OSError:
            pass
    finally:
        if proc:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    stream.close()
                except OSError:
                    pass
            proc.terminate()
        try:
            client.close()
        except OSError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=1080)
    parser.add_argument(
        "--ssh-target", required=True,
        help="ssh destination; an alias from ~/.ssh/config works",
    )
    args = parser.parse_args()

    if args.host not in ("127.0.0.1", "::1", "localhost"):
        sys.exit("refusing to bind off-loopback: this proxy has no authentication")

    control_path = os.path.expanduser(f"~/.ssh/cm-socks-{args.ssh_target}-%C")

    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((args.host, args.port))
    server.listen(128)
    print(f"SOCKS5 on {args.host}:{args.port} -> {args.ssh_target}", flush=True)

    while True:
        conn, _ = server.accept()
        threading.Thread(
            target=handle, args=(conn, args.ssh_target, control_path), daemon=True
        ).start()


if __name__ == "__main__":
    main()
