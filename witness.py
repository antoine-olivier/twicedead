#!/usr/bin/env python3
"""
Out-of-band Witness Machine (O) running on a private Virtax Network.
Physically isolated from writer and recovery worker disks.
Thread-safe ledger of ACKed SQLite transactions for durability verification.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ACKS: dict[int, dict] = {}
ACKS_LOCK = threading.Lock()


class WitnessHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _send(self, code: int, obj: dict):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            with ACKS_LOCK:
                count = len(ACKS)
            self._send(200, {"ok": True, "acked_count": count})
            return
        if self.path == "/truth":
            with ACKS_LOCK:
                snap = list(ACKS.values())
            self._send(200, {"acked_count": len(snap), "acks": snap})
            return
        self._send(404, {"error": "not_found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

        if self.path == "/reset":
            with ACKS_LOCK:
                ACKS.clear()
            self._send(200, {"ok": True})
            return

        if self.path == "/ack":
            tx_id = int(body["tx_id"])
            with ACKS_LOCK:
                ACKS[tx_id] = {
                    "tx_id": tx_id,
                    "payload_sha256": body["payload_sha256"],
                    "amount": int(body["amount"]),
                }
                count = len(ACKS)
            self._send(200, {"ok": True, "acked_count": count})
            return

        if self.path == "/verify":
            observed = {int(r["tx_id"]): r for r in body.get("rows", [])}
            missing = []
            corrupted = []
            with ACKS_LOCK:
                expected_items = list(ACKS.items())
            for tx_id, exp in expected_items:
                got = observed.get(tx_id)
                if got is None:
                    missing.append(tx_id)
                elif (
                    got.get("payload_sha256") != exp["payload_sha256"]
                    or int(got.get("amount", -1)) != exp["amount"]
                ):
                    corrupted.append(tx_id)
            ok = len(missing) == 0 and len(corrupted) == 0
            self._send(
                200,
                {
                    "ok": ok,
                    "expected_count": len(expected_items),
                    "observed_count": len(observed),
                    "missing_tx_ids": missing,
                    "corrupted_tx_ids": corrupted,
                },
            )
            return

        self._send(404, {"error": "not_found"})


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", 8080), WitnessHandler)
    print("Witness O listening on 0.0.0.0:8080", flush=True)
    srv.serve_forever()
