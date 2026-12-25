"""End-to-end HTTP + security tests for the Ablate Sentinel Live Security Command Center."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ablate.sentinel_server import SentinelRuntime, make_handler


def _http_req(
    url: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    token: str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_command_center_end_to_end_and_security(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.delenv("ABLATE_RECEIPT_SECRET", raising=False)
    op_token = "test-operator-token-xyz-123"
    runtime = SentinelRuntime(tmp_path / "cc_test.db", operator_token=op_token)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(runtime))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        st, health = _http_req(f"{base}/health")
        assert st == 200 and health["status"] == "ok"

        # Demo 1: Lost response + drifted retry
        st, d1 = _http_req(
            f"{base}/api/demo/run", method="POST", body={"scenario": "lost_response_drift"}
        )
        assert st == 200
        assert d1["unprotected"]["duplicate"] is True
        assert d1["protected"]["duplicate"] is False
        assert d1["protected"]["decision"] == "BLOCKED_RESOURCE_LOCK"

        # Demo 2: Lost response + exact retry
        st, d2 = _http_req(
            f"{base}/api/demo/run", method="POST", body={"scenario": "lost_response_exact"}
        )
        assert st == 200
        assert d2["unprotected"]["duplicate"] is True
        assert d2["protected"]["duplicate"] is False
        assert d2["protected"]["decision"] == "SUPPRESSED_RECONCILED"

        # Demo 3: High value hold -> operator approves in queue
        st, d3 = _http_req(
            f"{base}/api/demo/run", method="POST", body={"scenario": "high_value_hold"}
        )
        assert st == 200 and d3["protected"]["decision"] == "HOLD"

        st, state = _http_req(f"{base}/api/state")
        assert st == 200
        assert state["receipt_integrity"]["valid"] is True
        assert state["receipt_integrity"]["integrity_mode"] == "UNKEYED_SHA256_CHECKSUM"
        assert state["receipt_integrity"]["authenticated"] is False
        assert state["counts"]["total_receipts"] == 3
        assert state["counts"]["pending_approvals"] == 1
        assert state["counts"]["active_locks"] >= 1

        apr_id = state["approvals"][0]["id"]
        lock_key = state["resource_locks"][0]["resource_key"]

        # Unauthorized approval MUST return 401
        st, err = _http_req(
            f"{base}/api/approvals/{apr_id}/approve", method="POST", body={"approver": "attacker"}
        )
        assert st == 401 and err["error"] == "unauthorized"

        # Wrong Bearer token MUST return 401
        st, _ = _http_req(
            f"{base}/api/approvals/{apr_id}/approve",
            method="POST",
            body={"approver": "attacker"},
            token="wrong-token",
        )
        assert st == 401

        # Authorized approval succeeds (200)
        st, dec = _http_req(
            f"{base}/api/approvals/{apr_id}/approve",
            method="POST",
            body={"approver": "cto@sentinel"},
            token=op_token,
        )
        assert st == 200 and dec["status"] == "APPROVED"

        # Replay of already-decided approval MUST return 409 Conflict
        st, replay = _http_req(
            f"{base}/api/approvals/{apr_id}/approve",
            method="POST",
            body={"approver": "cto@sentinel"},
            token=op_token,
        )
        assert st == 409 and replay["error"] == "approval_already_decided"

        # Unauthenticated lock release MUST return 401
        st, _ = _http_req(
            f"{base}/api/locks/release", method="POST", body={"resource_key": lock_key}
        )
        assert st == 401

        # Authorized lock release without emergency_override/reason MUST return 400
        st, bad = _http_req(
            f"{base}/api/locks/release",
            method="POST",
            body={"resource_key": lock_key, "reason": "short"},
            token=op_token,
        )
        assert st == 400 and bad["error"] == "emergency_override_required"

        # Authorized emergency lock release succeeds and writes audit receipt
        st, rel = _http_req(
            f"{base}/api/locks/release",
            method="POST",
            body={
                "resource_key": lock_key,
                "emergency_override": True,
                "reason": "Verified manually in Stripe dashboard that only 1 refund exists",
                "operator": "cto@sentinel",
            },
            token=op_token,
        )
        assert st == 200 and rel["released"] is True and rel["receipt_id"].startswith("rcpt_")
    finally:
        server.shutdown()
        server.server_close()
        runtime.close()
