"""Linux IO timing excludes local startup while retaining the outer deadline."""

import os
import signal
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch
from uuid import uuid4

from dlr.worker import claim_http_v4
from dlr.worker.claim_heartbeat_observation_v4 import (
    ClaimHeartbeatObservation,
    current_claim_heartbeat,
)


@unittest.skipUnless(
    sys.platform.startswith("linux")
    and hasattr(os, "pidfd_open")
    and hasattr(signal, "pidfd_send_signal"),
    "requires Linux supervised HTTP IO",
)
class RequestTimingTests(unittest.TestCase):
    def test_finalize_request_id_reaches_the_actual_http_peer(self):
        received = []
        request_id = uuid4().hex

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                received.append(self.headers.get_all("X-DLR-Claim-Request-Id"))
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(claim_http_v4, "parse_untrusted_proof", return_value=object()):
                    result = claim_http_v4.request_proof(
                        url=f"http://127.0.0.1:{server.server_port}/api/workers/1/v4/claim/finalize",
                        credential="fixture",
                        instance=str(uuid4()),
                        generation=1,
                        body="",
                        instance_proof="fixture",
                        attempt_proof=None,
                        timeout_seconds=5,
                        response_limit_bytes=8192,
                        _test_only_plaintext_loopback=True,
                        _claim_proposal="p" * 43,
                        _claim_confirm_until_ns=time.time_ns() + 5_000_000_000,
                        _claim_request_id=request_id,
                    )
            finally:
                server.shutdown()
                thread.join(timeout=2)
        self.assertEqual((result.state, result.status), ("response", 503))
        self.assertEqual(received, [[request_id]])

    def test_real_io_interval_excludes_spawn_and_expired_deadline_sends_nothing(self):
        self._check_child_timing(False)

    def test_claim_heartbeat_child_timing_does_not_supply_authority(self):
        self._check_child_timing(True)

    def _check_child_timing(self, heartbeat):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                requests.append(True)
                time.sleep(0.12)
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original_spawn = claim_http_v4._spawn_until

        def delayed_spawn(*args, **kwargs):
            time.sleep(0.25)
            return original_spawn(*args, **kwargs)

        path = "/api/workers/1/v4/proof-heartbeat" if heartbeat else "/proof"
        kwargs = {
            "url": f"http://127.0.0.1:{server.server_port}{path}",
            "credential": "test-only",
            "instance": "test-only",
            "generation": None,
            "body": "{}",
            "timeout_seconds": 3.0,
            "_proof_request": True,
            "_collect_request_timing": not heartbeat,
            "_test_only_plaintext_loopback": True,
            "_response_limit_bytes": 8192,
        }
        sample = ClaimHeartbeatObservation()
        token = current_claim_heartbeat.set(sample if heartbeat else None)
        try:
            started = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
            with patch.object(claim_http_v4, "_spawn_until", delayed_spawn):
                result = claim_http_v4.request_claim(**kwargs)
            finished = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
            self.assertEqual((result.state, result.status, result.body), ("response", 200, b"{}"))
            if heartbeat:
                self.assertEqual(sample.transport_calls, 1)
                before, http, after = sample.transport_ms[0]
                self.assertGreaterEqual(before, 240)
                self.assertGreaterEqual(http, 100)
                self.assertGreaterEqual(after, 0)
                self.assertIsNone(result.request_interval_ns)
            else:
                self.assertIsNotNone(result.request_interval_ns)
                sent, received = result.request_interval_ns
                self.assertLessEqual(started, sent)
                self.assertLessEqual(received, finished)
                self.assertGreaterEqual(received - sent, 100_000_000)
                self.assertGreaterEqual((finished - started) - (received - sent), 240_000_000)
            self.assertFalse(claim_http_v4._unresolved)
            expired = claim_http_v4.request_claim(
                **kwargs, _absolute_deadline=claim_http_v4._clock() - 0.1
            )
            self.assertNotEqual(expired.state, "response")
            self.assertEqual(len(requests), 1)
        finally:
            current_claim_heartbeat.reset(token)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
