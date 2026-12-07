"""Secure broker API transport through an SSH SOCKS5 tunnel.

The tunnel is opt-in. When enabled, Upstox and Kite API REST calls use the
local SOCKS5 proxy; Telegram, news feeds and other traffic remain direct.
SSH host-key checking is strict and requires an explicit known_hosts entry.
"""
from __future__ import annotations

import atexit
import base64
import logging
import os
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import requests

LOG = logging.getLogger("finandata.upstox_transport")

ENABLED = os.getenv("UPSTOX_SSH_TUNNEL_ENABLED", "false").strip().lower() == "true"
HOST = os.getenv("UPSTOX_SSH_HOST", "54.191.31.96").strip()
USER = os.getenv("UPSTOX_SSH_USER", "finandata-proxy").strip()
PORT = int(os.getenv("UPSTOX_SSH_PORT", "22"))
LOCAL_PORT = int(os.getenv("UPSTOX_SSH_LOCAL_PORT", "1080"))
WEB_REVERSE_ENABLED = os.getenv("FINANDATA_WEB_REVERSE_TUNNEL_ENABLED", "false").strip().lower() == "true"
WEB_REVERSE_REMOTE_PORT = int(os.getenv("FINANDATA_WEB_REVERSE_REMOTE_PORT", "18080"))
WEB_REVERSE_LOCAL_PORT = int(os.getenv("FINANDATA_WEB_REVERSE_LOCAL_PORT", os.getenv("PORT", "10000")))
CONNECT_TIMEOUT = int(os.getenv("UPSTOX_SSH_CONNECT_TIMEOUT", "15"))

_PROCESS: subprocess.Popen | None = None
_TEMP_DIR: tempfile.TemporaryDirectory | None = None
_PROXY_URL = f"socks5h://127.0.0.1:{LOCAL_PORT}"
_PROXIES = {"http": _PROXY_URL, "https": _PROXY_URL}


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise RuntimeError("SOCKS5 proxy closed the connection during handshake")
        data.extend(chunk)
    return bytes(data)


def _socks_connect_test(host: str, port: int = 443, timeout: float = 5.0) -> None:
    """Perform a SOCKS5 CONNECT handshake, preserving remote DNS resolution."""
    with socket.create_connection(("127.0.0.1", LOCAL_PORT), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(b"\x05\x01\x00")
        greeting = _recv_exact(sock, 2)
        if greeting != b"\x05\x00":
            raise RuntimeError(f"SOCKS5 proxy greeting failed: {greeting!r}")
        host_bytes = host.encode("idna")
        if len(host_bytes) > 255:
            raise RuntimeError("SOCKS destination hostname is too long")
        request = b"\x05\x01\x00\x03" + bytes([len(host_bytes)]) + host_bytes + port.to_bytes(2, "big")
        sock.sendall(request)
        head = _recv_exact(sock, 4)
        if len(head) != 4 or head[0] != 5:
            raise RuntimeError(f"SOCKS5 CONNECT response malformed: {head!r}")
        if head[1] != 0:
            reasons = {1: "general failure", 2: "connection not allowed", 3: "network unreachable",
                       4: "host unreachable", 5: "connection refused", 6: "TTL expired",
                       7: "command unsupported", 8: "address type unsupported"}
            raise RuntimeError(f"SOCKS5 CONNECT to {host}:{port} failed: {reasons.get(head[1], head[1])}")
        atyp = head[3]
        if atyp == 1:
            _recv_exact(sock, 4)
        elif atyp == 3:
            n = _recv_exact(sock, 1)
            _recv_exact(sock, n[0])
        elif atyp == 4:
            _recv_exact(sock, 16)
        _recv_exact(sock, 2)


def web_reverse_forward_spec() -> str | None:
    """Return the loopback-only SSH -R mapping when the web gateway is enabled."""
    if not WEB_REVERSE_ENABLED:
        return None
    return f"127.0.0.1:{WEB_REVERSE_REMOTE_PORT}:127.0.0.1:{WEB_REVERSE_LOCAL_PORT}"


def start_tunnel() -> None:
    """Start and verify the SSH tunnel. Raises if enabled but not secure/ready."""
    global _PROCESS, _TEMP_DIR
    if WEB_REVERSE_ENABLED and not ENABLED:
        raise RuntimeError("Finandata web reverse tunnel requires UPSTOX_SSH_TUNNEL_ENABLED=true")
    if not ENABLED:
        LOG.info("Upstox SSH tunnel disabled; Upstox requests will use direct transport")
        return
    if _PROCESS is not None and _PROCESS.poll() is None:
        return

    ssh = shutil.which("ssh")
    if not ssh:
        raise RuntimeError("UPSTOX SSH tunnel is enabled but the ssh client is not installed")

    key_b64 = os.getenv("UPSTOX_SSH_PRIVATE_KEY_B64", "").strip()
    known_hosts = os.getenv("UPSTOX_SSH_KNOWN_HOSTS", "").strip()
    if not key_b64 or not known_hosts:
        raise RuntimeError("Tunnel enabled but UPSTOX_SSH_PRIVATE_KEY_B64 or UPSTOX_SSH_KNOWN_HOSTS is missing")
    if not HOST or not USER:
        raise RuntimeError("UPSTOX_SSH_HOST and UPSTOX_SSH_USER must be configured")

    try:
        private_key = base64.b64decode(key_b64, validate=True)
    except Exception as exc:
        raise RuntimeError("UPSTOX_SSH_PRIVATE_KEY_B64 is not valid base64") from exc
    if not private_key.startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----"):
        raise RuntimeError("Decoded SSH private key is not an OpenSSH private key")

    _TEMP_DIR = tempfile.TemporaryDirectory(prefix="finandata-upstox-ssh-")
    key_path = Path(_TEMP_DIR.name) / "id_ed25519"
    known_hosts_path = Path(_TEMP_DIR.name) / "known_hosts"
    key_path.write_bytes(private_key)
    key_path.chmod(0o600)
    # Require the exact static-IP host entry; do not accept an empty or wildcard-only file.
    if not any(line.strip() and not line.lstrip().startswith("#") for line in known_hosts.splitlines()):
        raise RuntimeError("UPSTOX_SSH_KNOWN_HOSTS contains no usable host-key entry")
    known_hosts_path.write_text(known_hosts.rstrip() + "\n", encoding="utf-8")
    known_hosts_path.chmod(0o600)

    cmd = [
        ssh, "-N", "-D", f"127.0.0.1:{LOCAL_PORT}",
        "-i", str(key_path), "-p", str(PORT),
        "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={known_hosts_path}",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", f"ConnectTimeout={CONNECT_TIMEOUT}",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-o", "TCPKeepAlive=yes",
        f"{USER}@{HOST}",
    ]
    if WEB_REVERSE_ENABLED:
        # Keep the remote listener on Lightsail loopback only. Nginx on the same
        # host can reach it; the public internet cannot. SSHD PermitListen must
        # restrict this exact address and port.
        cmd[1:1] = ["-R", web_reverse_forward_spec()]
        LOG.info("Finandata web reverse tunnel requested: Lightsail 127.0.0.1:%s -> Render 127.0.0.1:%s",
                 WEB_REVERSE_REMOTE_PORT, WEB_REVERSE_LOCAL_PORT)
    _PROCESS = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)

    deadline = time.monotonic() + CONNECT_TIMEOUT + 10
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if _PROCESS.poll() is not None:
            err = ""
            if _PROCESS.stderr:
                err = _PROCESS.stderr.read()[-1500:]
            raise RuntimeError(f"Upstox SSH tunnel exited during startup: {err.strip() or _PROCESS.returncode}")
        try:
            _socks_connect_test("api.upstox.com")
            _socks_connect_test("api-hft.upstox.com")
            check_urls = ["https://api.upstox.com/", "https://api-hft.upstox.com/"]
            if os.getenv("ZERODHA_STATIC_IP_CONFIRMED", "false").lower() == "true":
                _socks_connect_test("api.kite.trade")
                check_urls.append("https://api.kite.trade/")
            # TLS verification and HTTP response validate the full requests/PySocks path.
            for url in check_urls:
                response = requests.get(url, proxies=_PROXIES, timeout=10)
                LOG.info("Upstox tunnel endpoint check %s returned HTTP %s", url, response.status_code)
            LOG.info("Upstox SSH SOCKS tunnel is ready via %s", HOST)
            if WEB_REVERSE_ENABLED:
                LOG.info("Finandata web reverse tunnel is active on Lightsail loopback port %s", WEB_REVERSE_REMOTE_PORT)
            return
        except Exception as exc:
            last_error = exc
            time.sleep(0.5)
    stop_tunnel()
    raise RuntimeError(f"Upstox SSH tunnel did not become ready: {last_error}")


def request(method: str, url: str, **kwargs: Any) -> requests.Response:
    """Make broker API requests through the restricted SOCKS tunnel when enabled."""
    if ENABLED:
        if _PROCESS is None or _PROCESS.poll() is not None:
            raise RuntimeError("Upstox SSH tunnel is enabled but is not running; refusing direct API fallback")
        kwargs["proxies"] = _PROXIES
    return requests.request(method, url, **kwargs)


def websocket_proxy_kwargs() -> dict[str, Any]:
    """Proxy Upstox portfolio WebSocket traffic through the same restricted tunnel."""
    if not ENABLED:
        return {}
    if _PROCESS is None or _PROCESS.poll() is not None:
        raise RuntimeError("Upstox SSH tunnel is not running; refusing direct WebSocket fallback")
    return {"http_proxy_host": "127.0.0.1", "http_proxy_port": LOCAL_PORT,
            "proxy_type": "socks5h", "http_no_proxy": []}


def stop_tunnel() -> None:
    global _PROCESS, _TEMP_DIR
    if _PROCESS is not None:
        try:
            _PROCESS.terminate()
            _PROCESS.wait(timeout=5)
        except Exception:
            try:
                _PROCESS.kill()
            except Exception:
                pass
        _PROCESS = None
    if _TEMP_DIR is not None:
        _TEMP_DIR.cleanup()
        _TEMP_DIR = None


atexit.register(stop_tunnel)
