"""The hosted connector must not keep an oversized MCP POST body in memory.

The process started by ``python -m gosearch_mcp`` accepts any Authorization
value that begins with the bearer prefix and then hands the request to the
Streamable HTTP handler. These tests send that header plus the Accept and
Content-Type values that handler requires, then stream a body large enough
that retaining it is visible in the process RSS.

GET and DELETE on the same path do not read a request body, so they are not
covered here.
"""

from __future__ import annotations

import os
import socket
import subprocess
import time
from pathlib import Path

import pytest

# Large enough that holding it would show up against a cap of a few mebibytes,
# and small enough that the test process itself can stream it.
BODY_BYTES = 24 * 1024 * 1024
# Headroom for a fix that keeps a few mebibytes (a small cap plus a spare
# copy). Retaining this whole body is several times larger.
MAX_RSS_GROWTH = 12 * 1024 * 1024
CHUNK_BYTES = 64 * 1024

REPO_ROOT = Path(__file__).resolve().parents[1]


def _rss_bytes(pid: int) -> int:
    with open(f"/proc/{pid}/status", encoding="ascii") as status:
        for line in status:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    raise RuntimeError(f"VmRSS missing for pid {pid}")


def _listener_pid(port: int) -> int:
    hex_port = f"{port:04X}"
    inodes: set[str] = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        with open(table, encoding="ascii") as handle:
            next(handle)
            for line in handle:
                fields = line.split()
                _address, local_port = fields[1].split(":")
                if local_port.upper() == hex_port and fields[3] == "0A":
                    inodes.add(fields[9])
    if not inodes:
        raise RuntimeError(f"nothing is listening on port {port}")

    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        fd_dir = Path("/proc") / entry / "fd"
        try:
            fds = list(fd_dir.iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            if target.startswith("socket:[") and target[8:-1] in inodes:
                return int(entry)
    raise RuntimeError(f"no process owns the listener on port {port}")


def _read_http_status(sock: socket.socket) -> int | None:
    sock.settimeout(5)
    data = b""
    while b"\r\n" not in data:
        try:
            chunk = sock.recv(4096)
        except (TimeoutError, socket.timeout):
            return None
        if not chunk:
            break
        data += chunk
        if len(data) > 8192:
            break
    line = data.split(b"\r\n", 1)[0]
    parts = line.split()
    if len(parts) < 2 or not parts[1].isdigit():
        return None
    return int(parts[1])


def _health_status(port: int) -> int | None:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
            sock.sendall(
                b"GET /health HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Connection: close\r\n"
                b"\r\n"
            )
            return _read_http_status(sock)
    except OSError:
        return None


@pytest.fixture()
def hosted_server():
    """Start the same module the container runs, bound to a local port."""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    env = os.environ.copy()
    env["MCP_HOST"] = "127.0.0.1"
    env["MCP_PORT"] = str(port)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    python = REPO_ROOT / ".venv" / "bin" / "python"
    proc = subprocess.Popen(
        [str(python), "-m", "gosearch_mcp"],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            output = proc.stdout.read().decode(errors="replace") if proc.stdout else ""
            raise RuntimeError(f"connector exited before listening:\n{output}")
        if _health_status(port) == 200:
            break
        time.sleep(0.1)
    else:
        proc.kill()
        output = proc.stdout.read().decode(errors="replace") if proc.stdout else ""
        raise RuntimeError(f"connector did not serve /health:\n{output}")

    pid = _listener_pid(port)
    baseline = _rss_bytes(pid)
    try:
        yield {"port": port, "pid": pid, "proc": proc, "baseline": baseline}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _post_body(port: int, pid: int, *, chunked: bool, body_size: int) -> tuple[int | None, int]:
    """Stream ``body_size`` bytes. Return (status or None, RSS growth)."""
    before = _rss_bytes(pid)
    peak = before
    headers = [
        "POST /mcp HTTP/1.1",
        f"Host: 127.0.0.1:{port}",
        "Authorization: Bearer placeholder",
        "Accept: application/json, text/event-stream",
        "Content-Type: application/json",
        "Connection: close",
    ]
    if chunked:
        headers.append("Transfer-Encoding: chunked")
    else:
        headers.append(f"Content-Length: {body_size}")

    status: int | None = None
    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    try:
        sock.settimeout(10)
        sock.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
        remaining = body_size
        block = b"A" * CHUNK_BYTES
        while remaining:
            piece = block if remaining >= CHUNK_BYTES else block[:remaining]
            if chunked:
                frame = f"{len(piece):X}\r\n".encode("ascii") + piece + b"\r\n"
            else:
                frame = piece
            try:
                sock.sendall(frame)
            except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
                break
            remaining -= len(piece)
            peak = max(peak, _rss_bytes(pid))
        if chunked and remaining == 0:
            try:
                sock.sendall(b"0\r\n\r\n")
            except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
                pass
        if remaining == 0:
            try:
                status = _read_http_status(sock)
            except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout):
                status = None
        peak = max(peak, _rss_bytes(pid))
    finally:
        sock.close()
    return status, peak - before


def _assert_body_not_retained(server: dict, *, chunked: bool) -> None:
    status, growth = _post_body(
        server["port"],
        server["pid"],
        chunked=chunked,
        body_size=BODY_BYTES,
    )
    assert server["proc"].poll() is None, "connector process exited while reading the body"
    assert _health_status(server["port"]) == 200, "connector stopped answering after the oversized body"

    assert growth <= MAX_RSS_GROWTH, (
        "connector kept the MCP POST body in memory "
        f"(rss grew by {growth} bytes for a {BODY_BYTES}-byte "
        f"{'chunked' if chunked else 'content-length'} body, "
        f"http status {status})"
    )


def test_content_length_post_body_is_not_retained(hosted_server):
    _assert_body_not_retained(hosted_server, chunked=False)


def test_chunked_post_body_is_not_retained(hosted_server):
    _assert_body_not_retained(hosted_server, chunked=True)


def test_small_post_is_still_answered(hosted_server):
    """A body far below any reasonable cap still receives an HTTP response."""
    status, growth = _post_body(
        hosted_server["port"],
        hosted_server["pid"],
        chunked=False,
        body_size=32,
    )
    assert hosted_server["proc"].poll() is None
    assert status is not None and status < 500
    assert growth <= MAX_RSS_GROWTH
    assert _health_status(hosted_server["port"]) == 200
