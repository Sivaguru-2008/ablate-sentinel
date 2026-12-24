"""End-to-end HTTP tests for the Ablate Sentinel Live Security Command Center."""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ablate.sentinel_server import SentinelRuntime, make_handler


def _http_json(url: str, *, method: str = "GET", body: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


def test_command_center_end_to_end(tmp_path: Path) -> None:
    runtime = SentinelRuntime(tmp_path / "cc_test.db")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(runtime))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        health = _http_json(f"{base}/health")
        assert health["status"] == "ok"
        assert health["receipt_integrity_valid"] is True

        # Demo 1: Lost response + drifted retry
        d1 = _http_json(f"{base}/api/demo/run", method="POST", body={"scenario": "lost_response_drift"})
        assert d1["unprotected"]["duplicate"] is True
        assert d1["protected"]["duplicate"] is False
        assert d1["protected"]["decision"] == "BLOCKED_RESOURCE_LOCK"
        assert d1["protected"]["receipt_verified"] is True

        # Demo 2: Lost response + exact retry
        d2 = _http_json(f"{base}/api/demo/run", method="POST", body={"scenario": "lost_response_exact"})
        assert d2["unprotected"]["duplicate"] is True
        assert d2["protected"]["duplicate"] is False
        assert d2["protected"]["decision"] == "SUPPRESSED_RECONCILED"
        assert d2["protected"]["receipt_verified"] is True

        # Demo 3: High value hold -> operator approves in queue
        d3 = _http_json(f"{base}/api/demo/run", method="POST", body={"scenario": "high_value_hold"})
        assert d3["protected"]["decision"] == "HOLD"

        state = _http_json(f"{base}/api/state")
        assert state["receipt_integrity"]["valid"] is True
        assert state["counts"]["total_receipts"] == 3
        assert state["counts"]["pending_approvals"] == 1
        assert state["counts"]["active_locks"] >= 1

        apr_id = state["approvals"][0]["id"]
        dec = _http_json(
            f"{base}/api/approvals/{apr_id}/approve",
            method="POST",
            body={"approver": "cto@sentinel"},
        )
        assert dec["status"] == "APPROVED"

        lock_key = state["resource_locks"][0]["resource_key"]
        rel = _http_json(f"{base}/api/locks/release", method="POST", body={"resource_key": lock_key})
        assert rel["released"] is True
    finally:
        server.shutdown()
        server.server_close()
        runtime.close()
