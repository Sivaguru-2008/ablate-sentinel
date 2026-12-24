"""Stdio <-> HTTP bridge for the Ablate MCP server.

Reads newline-delimited JSON-RPC messages from stdin, POSTs each to
``$ABLATE_URL/mcp`` and writes the response to stdout. Uses only the
standard library so it runs without installing the package's dependencies.

Usage:  ABLATE_URL=https://... python -m ablate_tx.mcp_stdio
"""
from __future__ import annotations

import json
import os
import ssl
import sys
import urllib.error
import urllib.request

DEFAULT_URL = "http://localhost:8000"
TIMEOUT = float(os.environ.get("ABLATE_TIMEOUT", "60"))

# Some Python builds (e.g. MSYS2) ship without a CA store; fall back to
# certifi or a known system bundle. SSL_CERT_FILE still wins if set.
_CA_CANDIDATES = [
    "C:/Sivaguru/usr/ssl/certs/ca-bundle.crt",
    "C:/Program Files/Git/mingw64/etc/ssl/certs/ca-bundle.crt",
    "/etc/ssl/certs/ca-certificates.crt",
]


def _ssl_context() -> ssl.SSLContext:
    if os.environ.get("SSL_CERT_FILE"):
        return ssl.create_default_context()
    try:
        import certifi  # type: ignore

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    ctx = ssl.create_default_context()
    if ctx.cert_store_stats().get("x509_ca", 0) == 0:
        for path in _CA_CANDIDATES:
            if os.path.exists(path):
                ctx.load_verify_locations(cafile=path)
                break
    return ctx


_SSL_CTX = _ssl_context()


def _log(msg: str) -> None:
    print(f"[ablate-stdio] {msg}", file=sys.stderr, flush=True)


def _error(id_, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


class Bridge:
    def __init__(self, base_url: str) -> None:
        self.endpoint = base_url.rstrip("/") + "/mcp"
        self.session_id: str | None = None

    def forward(self, raw: str):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(
            self.endpoint, data=raw.encode("utf-8"), headers=headers, method="POST"
        )
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=_SSL_CTX) as resp:
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self.session_id = sid
            body = resp.read().decode("utf-8").strip()
        if not body or body == "null":
            return None
        return json.loads(body)

    def handle_line(self, line: str):
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return _error(None, -32700, "Parse error")
        # Notifications (no id) get no reply.
        id_ = msg.get("id") if isinstance(msg, dict) else None
        is_notification = isinstance(msg, dict) and "id" not in msg
        try:
            result = self.forward(line)
        except urllib.error.HTTPError as e:
            try:
                result = json.loads(e.read().decode("utf-8"))
            except Exception:
                result = _error(id_, -32603, f"HTTP {e.code} from Ablate server")
        except Exception as e:  # network errors, timeouts
            _log(f"request failed: {e}")
            result = _error(id_, -32603, f"Ablate server unreachable: {e}")
        if is_notification:
            return None
        return result


def main() -> None:
    url = os.environ.get("ABLATE_URL", DEFAULT_URL)
    bridge = Bridge(url)
    _log(f"forwarding to {bridge.endpoint}")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        out = bridge.handle_line(line)
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
