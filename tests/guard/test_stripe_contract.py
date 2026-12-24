"""Phase 3 Stripe integration contract tests (clearly labelled offline mock Stripe)
plus opt-in live Stripe Test Mode test when `STRIPE_TEST_KEY` is set.
"""

from __future__ import annotations

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from ablate.guard.integrations.stripe_adapter import (
    StripeClient,
    StripeSafetyError,
    detect_stripe_test_key,
    run_stripe_refund_scenario,
)


def _start_mock_stripe_server() -> tuple[ThreadingHTTPServer, dict[str, Any]]:
    """Local HTTP server implementing the exact Stripe `/v1/refunds` REST contract."""
    state: dict[str, Any] = {
        "refunds": [],
        "idem_cache": {},
        "seq": 0,
    }
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/v1/refunds":
                qs = urllib.parse.parse_qs(parsed.query)
                pi = qs.get("payment_intent", [None])[0]
                with lock:
                    matches = [
                        r for r in state["refunds"] if pi is None or r["payment_intent"] == pi
                    ]
                self._send_json(200, {"object": "list", "data": matches, "has_more": False})
                return
            self._send_json(404, {"error": {"message": "not found"}})

        def do_POST(self) -> None:
            if self.path != "/v1/refunds":
                self._send_json(404, {"error": {"message": "not found"}})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8")
            form = urllib.parse.parse_qs(body)
            pi = form["payment_intent"][0]
            amount = int(form["amount"][0])
            idem_key = self.headers.get("Idempotency-Key")
            with lock:
                if idem_key and idem_key in state["idem_cache"]:
                    self._send_json(200, state["idem_cache"][idem_key])
                    return
                state["seq"] += 1
                refund = {
                    "id": f"re_contract_{state['seq']:04d}",
                    "object": "refund",
                    "payment_intent": pi,
                    "amount": amount,
                    "currency": "usd",
                    "status": "succeeded",
                    "created": 1700000000,
                }
                state["refunds"].append(refund)
                if idem_key:
                    state["idem_cache"][idem_key] = refund
            self._send_json(200, refund)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state


def test_stripe_adapter_rejects_live_key_by_default() -> None:
    with pytest.raises(StripeSafetyError):
        StripeClient(api_key="sk_live_should_never_be_allowed")


async def test_stripe_contract_unprotected_duplicates_vs_sentinel_reconciles() -> None:
    """Offline contract test: identical refund scenario with lost response."""
    # Unprotected control
    srv_unprot, _ = _start_mock_stripe_server()
    try:
        base_unprot = f"http://127.0.0.1:{srv_unprot.server_port}"
        unprot_client = StripeClient(api_key="sk_test_contract_only", base_url=base_unprot)
        unprot_res = await run_stripe_refund_scenario(
            client=unprot_client,
            payment_intent_id="pi_contract_001",
            amount_cents=15000,
            protected=False,
            mode_label="contract_test_mock_stripe",
        )
    finally:
        srv_unprot.shutdown()
        srv_unprot.server_close()

    assert unprot_res["duplicate_occurred"] is True
    assert unprot_res["refund_count"] == 2
    assert unprot_res["total_refunded_cents"] == 30000

    # Protected with Ablate Sentinel
    srv_prot, _ = _start_mock_stripe_server()
    try:
        base_prot = f"http://127.0.0.1:{srv_prot.server_port}"
        prot_client = StripeClient(api_key="sk_test_contract_only", base_url=base_prot)
        prot_res = await run_stripe_refund_scenario(
            client=prot_client,
            payment_intent_id="pi_contract_001",
            amount_cents=15000,
            protected=True,
            mode_label="contract_test_mock_stripe",
        )
    finally:
        srv_prot.shutdown()
        srv_prot.server_close()

    assert prot_res["duplicate_occurred"] is False
    assert prot_res["refund_count"] == 1
    assert prot_res["total_refunded_cents"] == 15000
    assert prot_res["decision"] == "SUPPRESSED_RECONCILED"
    assert prot_res["receipt_verified"] is True
    assert prot_res["receipt"]["evidence_hash"] is not None


@pytest.mark.skipif(detect_stripe_test_key() is None, reason="STRIPE_TEST_KEY not set")
async def test_stripe_live_test_mode_smoke() -> None:
    """Opt-in live Stripe Test Mode connectivity check."""
    key = detect_stripe_test_key()
    assert key is not None
    client = StripeClient(api_key=key)
    res = client.list_refunds("pi_nonexistent_smoke_check", limit=1)
    assert "data" in res
