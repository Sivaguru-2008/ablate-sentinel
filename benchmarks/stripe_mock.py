"""Loopback-only Stripe subset for offline contract checks."""

import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def start_mock_stripe_server() -> tuple[ThreadingHTTPServer, dict[str, Any]]:
    """Local HTTP server implementing the subset of Stripe used by the verification run."""
    state: dict[str, Any] = {
        "refunds": [],
        "payments": {},
        "refund_posts": [],
        "idem_cache": {},
        "seq": 0,
        "new_refund_status": "succeeded",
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
            if parsed.path.startswith("/v1/payment_intents/"):
                pi = parsed.path.split("/")[-1]
                self._send_json(200, state["payments"][pi])
                return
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
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8")
            form = urllib.parse.parse_qs(body)
            if self.path == "/v1/payment_intents":
                required = {
                    "payment_method": ["pm_card_visa"],
                    "confirm": ["true"],
                    "allowed_payment_method_types[]": ["card"],
                    "currency": ["usd"],
                    "amount": ["10000"],
                }
                if any(form.get(k) != v for k, v in required.items()):
                    self._send_json(400, {})
                    return
                pi = f"pi_mock_{len(state['payments']) + 1}"
                payment = {
                    "id": pi,
                    "object": "payment_intent",
                    "livemode": False,
                    "status": "succeeded",
                    "amount": 10000,
                    "amount_received": 10000,
                    "currency": "usd",
                    "client_secret": "must-never-be-exported",
                    "metadata": {"ablate_verification": form["metadata[ablate_verification]"][0]},
                }
                state["payments"][pi] = payment
                self._send_json(200, payment)
                return
            if self.path != "/v1/refunds":
                self._send_json(404, {})
                return
            pi = form["payment_intent"][0]
            amount = int(form["amount"][0])
            idem_key = self.headers.get("Idempotency-Key")
            with lock:
                state["refund_posts"].append((pi, amount, idem_key))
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
                    "status": state["new_refund_status"],
                    "created": int(time.time()),
                    "metadata": {
                        "ablate_operation_id": form.get("metadata[ablate_operation_id]", [None])[0],
                    },
                }
                state["refunds"].append(refund)
                if idem_key:
                    state["idem_cache"][idem_key] = refund
            self._send_json(200, refund)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state
