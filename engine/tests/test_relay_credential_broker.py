import http.client
import http.server
import concurrent.futures
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import factory


class RelayCredentialBrokerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.received = {}
        received = self.received

        class Upstream(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _format, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                received.update({
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "body": self.rfile.read(length),
                })
                payloads = (b'data: {"type":"one"}\n\n', b'data: [DONE]\n\n')
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(sum(map(len, payloads))))
                self.end_headers()
                for payload in payloads:
                    self.wfile.write(payload)
                    self.wfile.flush()

        self.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        self.upstream.daemon_threads = True
        self.upstream_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.upstream_thread.start()
        self.upstream_url = f"http://127.0.0.1:{self.upstream.server_address[1]}/v1"

    def tearDown(self) -> None:
        self.upstream.shutdown()
        self.upstream.server_close()
        self.upstream_thread.join(timeout=5)

    def test_end_to_end_replaces_authorization_path_and_streams_response(self) -> None:
        broker = factory.RelayCredentialBroker(
            self.upstream_url,
            "real-host-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=0,
        ).start()
        try:
            port = int(broker.base_url.split(":")[2].split("/")[0])
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            client.request(
                "POST",
                "/relay/responses?stream=true",
                body=b'{"model":"example"}',
                headers={
                    "Authorization": "Bearer " + broker.client_credential,
                    "Content-Type": "application/json",
                },
            )
            response = client.getresponse()
            body = response.read()
            client.close()
        finally:
            proof = broker.close()

        self.assertEqual(200, response.status)
        self.assertEqual(b'data: {"type":"one"}\n\ndata: [DONE]\n\n', body)
        self.assertEqual("/v1/responses?stream=true", self.received["path"])
        self.assertEqual("Bearer real-host-secret", self.received["authorization"])
        self.assertNotIn(b"real-host-secret", self.received["body"])
        self.assertTrue(proof["closed"])
        self.assertFalse(proof["credential_forwarded_to_codex"])
        self.assertEqual(1, proof["request_count"])
        self.assertEqual(1, proof["unique_request_count"])
        self.assertEqual(1, proof["response_count"])
        self.assertEqual(1, proof["cooldown_completion_count"])
        self.assertEqual(0, proof["extra_request_rejection_count"])
        self.assertNotIn("secret", str(proof).lower())

    def test_abrupt_upstream_close_is_counted_and_broker_closes(self) -> None:
        self.upstream.shutdown()
        self.upstream.server_close()
        self.upstream_thread.join(timeout=5)

        class Broken(http.server.BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                return

            def do_POST(self):
                self.connection.close()

        self.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Broken)
        self.upstream.daemon_threads = True
        self.upstream_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.upstream_thread.start()
        url = f"http://127.0.0.1:{self.upstream.server_address[1]}/v1"
        broker = factory.RelayCredentialBroker(
            url,
            "real-host-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=0,
        ).start()
        try:
            port = int(broker.base_url.split(":")[2].split("/")[0])
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            client.request(
                "POST",
                "/relay/responses",
                body=b"{}",
                headers={"Authorization": "Bearer " + broker.client_credential},
            )
            response = client.getresponse()
            response.read()
            client.close()
        finally:
            proof = broker.close()

        self.assertEqual(502, response.status)
        self.assertEqual(1, proof["failure_count"])
        self.assertTrue(proof["closed"])

    def test_command_template_hides_dynamic_port_and_environment_rejects_real_key(self) -> None:
        defaults = {
            "transport": "relay",
            "relay_provider": {
                "id": "super_relay",
                "name": "OpenAI",
                "base_url": "https://relay.invalid/v1",
                "env_key": "SUPER_RELAY_KEY",
                "request_max_retries": 0,
                "stream_max_retries": 0,
            },
        }
        prepared = factory.codex_transport_args(defaults)
        executing = factory.codex_transport_args(
            defaults, relay_base_url="http://127.0.0.1:43891/relay"
        )
        prepared_command = ["codex", *prepared, "exec", "--output-last-message", "x", "prompt"]
        executing_command = ["codex", *executing, "exec", "--output-last-message", "x", "prompt"]
        self.assertEqual(
            factory.task_command_template(prepared_command),
            factory.task_command_template(executing_command),
        )
        rendered = "\n".join(prepared)
        self.assertIn(factory.RELAY_BROKER_BASE_URL_PLACEHOLDER, rendered)
        self.assertNotIn("relay.invalid", rendered)
        with (
            mock.patch.dict(factory.os.environ, {"SUPER_RELAY_KEY": "real-host-secret"}, clear=True),
            self.assertRaisesRegex(factory.FactoryError, "禁止进入 Codex"),
        ):
            factory.codex_host_environment(defaults, include_provider_credential=True)

    def test_broker_default_uses_fail_closed_configured_interval(self) -> None:
        with mock.patch.object(factory, "relay_request_interval_seconds", return_value=20):
            broker = factory.RelayCredentialBroker(
                self.upstream_url,
                "real-host-secret",
                allow_insecure_upstream=True,
            )
        self.assertEqual(20, broker.attestation()["request_interval_seconds"])

    def test_context_manager_closes_broker_when_controller_body_raises(self) -> None:
        broker = factory.RelayCredentialBroker(
            self.upstream_url,
            "real-host-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=0,
        )
        with self.assertRaisesRegex(RuntimeError, "synthetic process failure"):
            with broker:
                self.assertIn("127.0.0.1", broker.base_url)
                raise RuntimeError("synthetic process failure")
        proof = broker.attestation()
        self.assertTrue(proof["closed"])
        self.assertIsNotNone(proof["stopped_at"])

    def test_loopback_request_without_one_time_client_credential_is_rejected(self) -> None:
        broker = factory.RelayCredentialBroker(
            self.upstream_url,
            "real-host-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=0,
        ).start()
        try:
            port = int(broker.base_url.split(":")[2].split("/")[0])
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            client.request(
                "POST",
                "/relay/responses",
                body=b"{}",
                headers={"Authorization": "Bearer wrong-client-token"},
            )
            response = client.getresponse()
            response.read()
            client.close()
        finally:
            proof = broker.close()
        self.assertEqual(401, response.status)
        self.assertEqual({}, self.received)
        self.assertEqual(0, proof["request_count"])

    def test_duplicate_authenticated_request_is_rejected_without_upstream_forward(self) -> None:
        broker = factory.RelayCredentialBroker(
            self.upstream_url,
            "real-host-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=0,
        ).start()
        authorization = "Bearer " + broker.client_credential
        try:
            port = int(broker.base_url.split(":")[2].split("/")[0])
            first = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            first.request("POST", "/relay/responses", body=b"{}", headers={"Authorization": authorization})
            first_response = first.getresponse()
            first_response.read()
            first.close()
            second = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            second.request("POST", "/relay/responses", body=b"{}", headers={"Authorization": authorization})
            second_response = second.getresponse()
            second_response.read()
            second.close()
        finally:
            proof = broker.close()
        self.assertEqual(200, first_response.status)
        self.assertEqual(409, second_response.status)
        self.assertEqual(1, proof["request_count"])
        self.assertEqual(1, proof["unique_request_count"])
        self.assertEqual(1, proof["response_count"])
        self.assertEqual(1, proof["failure_count"])
        self.assertEqual(1, proof["extra_request_rejection_count"])

    def test_distinct_sequential_requests_are_forwarded_within_bound(self) -> None:
        broker = factory.RelayCredentialBroker(
            self.upstream_url,
            "real-host-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=0,
        ).start()
        authorization = "Bearer " + broker.client_credential
        try:
            port = int(broker.base_url.split(":")[2].split("/")[0])
            statuses = []
            for body in (b'{"step":1}', b'{"step":2}'):
                client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                client.request("POST", "/relay/responses", body=body, headers={"Authorization": authorization})
                response = client.getresponse()
                response.read()
                statuses.append(response.status)
                client.close()
        finally:
            proof = broker.close()
        self.assertEqual([200, 200], statuses)
        self.assertEqual(2, proof["request_count"])
        self.assertEqual(2, proof["unique_request_count"])
        self.assertEqual(2, proof["response_count"])
        self.assertEqual(0, proof["failure_count"])
        self.assertEqual(2, proof["pacing_reservation_count"])

    def test_distinct_overlapping_requests_are_forwarded_in_fifo_order(self) -> None:
        self.upstream.shutdown()
        self.upstream.server_close()
        self.upstream_thread.join(timeout=5)
        first_started = threading.Event()
        release_first = threading.Event()
        second_started = threading.Event()
        received: list[bytes] = []

        class BlockingUpstream(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _format, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                received.append(body)
                if body == b'{"step":1}':
                    first_started.set()
                    release_first.wait(timeout=5)
                else:
                    second_started.set()
                payload = b'data: [DONE]\n\n'
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()

        self.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), BlockingUpstream)
        self.upstream.daemon_threads = True
        self.upstream_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.upstream_thread.start()
        url = f"http://127.0.0.1:{self.upstream.server_address[1]}/v1"
        broker = factory.RelayCredentialBroker(
            url,
            "real-host-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=0,
        ).start()
        authorization = "Bearer " + broker.client_credential
        port = int(broker.base_url.split(":")[2].split("/")[0])

        def request(body: bytes) -> int:
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                client.request(
                    "POST",
                    "/relay/responses",
                    body=body,
                    headers={"Authorization": authorization},
                )
                response = client.getresponse()
                response.read()
                return response.status
            finally:
                client.close()

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(request, b'{"step":1}')
                self.assertTrue(first_started.wait(timeout=2))
                second = executor.submit(request, b'{"step":2}')
                self.assertFalse(second_started.wait(timeout=0.2))
                release_first.set()
                statuses = [first.result(timeout=5), second.result(timeout=5)]
        finally:
            release_first.set()
            proof = broker.close()

        self.assertEqual([200, 200], statuses)
        self.assertEqual([b'{"step":1}', b'{"step":2}'], received)
        self.assertEqual(2, proof["request_count"])
        self.assertEqual(2, proof["unique_request_count"])
        self.assertEqual(2, proof["response_count"])
        self.assertEqual(0, proof["failure_count"])
        self.assertEqual(0, proof["extra_request_rejection_count"])

    def test_fifo_handoff_records_completion_cooldown_before_next_pacing(self) -> None:
        now = [100.0]
        completion_deadline = [0.0]
        waits: list[float] = []
        second_started = threading.Event()
        second_claimed = threading.Event()

        def clock() -> float:
            return now[0]

        def reserve_request(current: float, _interval: float) -> float:
            return current

        def read_completion_deadline() -> float:
            return completion_deadline[0]

        def extend_cooldown(finished_at: float, interval: float) -> float:
            completion_deadline[0] = finished_at + interval
            return completion_deadline[0]

        def sleep(seconds: float) -> None:
            waits.append(seconds)
            now[0] += seconds

        broker = factory.RelayCredentialBroker(
            self.upstream_url,
            "real-host-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=120,
            clock=clock,
            sleep=sleep,
            reserve_request=reserve_request,
            read_completion_deadline=read_completion_deadline,
            extend_cooldown=extend_cooldown,
        )
        self.assertIsNone(broker._claim_request("first"))

        def claim_second() -> None:
            second_started.set()
            broker._claim_request("second")
            second_claimed.set()

        thread = threading.Thread(target=claim_second, daemon=True)
        thread.start()
        self.assertTrue(second_started.wait(timeout=1))
        self.assertFalse(second_claimed.wait(timeout=0.05))
        broker._complete_upstream_request()
        broker._finish_request()
        self.assertTrue(second_claimed.wait(timeout=1))
        broker._pace_upstream_request()
        broker._finish_request()
        thread.join(timeout=1)

        self.assertEqual([120.0], waits)
        self.assertEqual(2, broker.attestation()["request_count"])
        self.assertEqual(1, broker.attestation()["pacing_reservation_count"])
        self.assertEqual(1, broker.attestation()["cooldown_completion_count"])
        self.assertEqual(0, broker.attestation()["extra_request_rejection_count"])

    def test_third_overlapping_request_is_rejected_when_handoff_slot_is_full(self) -> None:
        broker = factory.RelayCredentialBroker(
            self.upstream_url,
            "real-host-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=0,
        )
        self.assertIsNone(broker._claim_request("first"))
        second_claimed = threading.Event()

        def claim_second() -> None:
            broker._claim_request("second")
            second_claimed.set()

        thread = threading.Thread(target=claim_second, daemon=True)
        thread.start()
        deadline = time.monotonic() + 1
        while broker._queued_request_digest != "second" and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertEqual("second", broker._queued_request_digest)
        self.assertEqual(
            "concurrent upstream request queue full",
            broker._claim_request("third"),
        )
        broker._finish_request()
        self.assertTrue(second_claimed.wait(timeout=1))
        broker._finish_request()
        thread.join(timeout=1)

        proof = broker.attestation()
        self.assertEqual(2, proof["request_count"])
        self.assertEqual(1, proof["extra_request_rejection_count"])
        self.assertEqual(1, proof["queue_overflow_rejection_count"])

    def test_close_cancels_waiter_and_does_not_deadlock(self) -> None:
        broker = factory.RelayCredentialBroker(
            self.upstream_url,
            "real-host-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=0,
        )
        self.assertIsNone(broker._claim_request("first"))
        waiter_result: list[str | None] = []
        close_result: list[dict] = []

        waiter = threading.Thread(
            target=lambda: waiter_result.append(broker._claim_request("second")),
            daemon=True,
        )
        waiter.start()
        deadline = time.monotonic() + 1
        while broker._queued_request_digest != "second" and time.monotonic() < deadline:
            time.sleep(0.005)
        closer = threading.Thread(target=lambda: close_result.append(broker.close()), daemon=True)
        closer.start()
        waiter.join(timeout=1)
        self.assertFalse(waiter.is_alive())
        self.assertEqual([factory.RELAY_BROKER_QUEUED_REQUEST_CANCELLED], waiter_result)
        broker._finish_request()
        closer.join(timeout=1)
        self.assertFalse(closer.is_alive())
        self.assertTrue(close_result[0]["closed"])
        self.assertEqual(1, close_result[0]["queued_cancellation_count"])

    def test_pacer_waits_only_between_requests_in_the_same_broker(self) -> None:
        now = [100.0]
        waits: list[float] = []

        def clock() -> float:
            return now[0]

        def sleep(seconds: float) -> None:
            waits.append(seconds)
            now[0] += seconds

        broker = factory.RelayCredentialBroker(
            self.upstream_url,
            "real-host-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=120,
            clock=clock,
            sleep=sleep,
        )
        broker._pace_upstream_request()
        now[0] = 110.0
        broker._complete_upstream_request()
        broker._pace_upstream_request()
        proof = broker.attestation()

        self.assertEqual([120.0], waits)
        self.assertEqual(120, proof["request_interval_seconds"])
        self.assertEqual(2, proof["pacing_reservation_count"])
        self.assertEqual(1, proof["paced_wait_count"])
        self.assertEqual(120.0, proof["paced_wait_seconds"])
        self.assertEqual(1, proof["cooldown_completion_count"])

    def test_independent_brokers_never_share_a_pacing_queue(self) -> None:
        now = [100.0]
        first_waits: list[float] = []
        second_waits: list[float] = []

        def clock() -> float:
            return now[0]

        def make_sleep(waits: list[float]):
            def sleep(seconds: float) -> None:
                waits.append(seconds)
                now[0] += seconds
            return sleep

        first = factory.RelayCredentialBroker(
            self.upstream_url,
            "first-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=120,
            clock=clock,
            sleep=make_sleep(first_waits),
        )
        second = factory.RelayCredentialBroker(
            self.upstream_url,
            "second-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=120,
            clock=clock,
            sleep=make_sleep(second_waits),
        )

        first._pace_upstream_request()
        first._complete_upstream_request()
        second._pace_upstream_request()

        self.assertEqual([], first_waits)
        self.assertEqual([], second_waits)
        self.assertEqual(1, first.attestation()["pacing_reservation_count"])
        self.assertEqual(1, second.attestation()["pacing_reservation_count"])

    def test_pacing_stops_promptly_when_the_client_disconnects(self) -> None:
        now = [100.0]
        waits: list[float] = []

        def clock() -> float:
            return now[0]

        def sleep(seconds: float) -> None:
            waits.append(seconds)
            now[0] += seconds

        broker = factory.RelayCredentialBroker(
            self.upstream_url,
            "real-host-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=120,
            clock=clock,
            sleep=sleep,
            reserve_request=lambda _now, _interval: 220.0,
            read_completion_deadline=lambda: 0.0,
        )

        with self.assertRaisesRegex(factory.FactoryError, "客户端.*断开"):
            broker._pace_upstream_request(client_cancelled=lambda: bool(waits))

        self.assertEqual([0.1], waits)
        self.assertEqual(0.1, broker.attestation()["paced_wait_seconds"])

    def test_pacing_stops_promptly_when_the_broker_closes(self) -> None:
        now = [100.0]
        waits: list[float] = []

        def clock() -> float:
            return now[0]

        broker = factory.RelayCredentialBroker(
            self.upstream_url,
            "real-host-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=120,
            clock=clock,
            sleep=lambda seconds: (waits.append(seconds), now.__setitem__(0, now[0] + seconds)),
            reserve_request=lambda _now, _interval: 220.0,
            read_completion_deadline=lambda: 0.0,
        )
        broker._closing = True

        with self.assertRaisesRegex(factory.FactoryError, "关闭"):
            broker._pace_upstream_request()

        self.assertEqual([], waits)

    def test_sixty_fifth_unique_request_is_rejected_locally(self) -> None:
        broker = factory.RelayCredentialBroker(
            self.upstream_url,
            "real-host-secret",
            allow_insecure_upstream=True,
            request_interval_seconds=0,
        ).start()
        authorization = "Bearer " + broker.client_credential
        statuses = []
        try:
            port = int(broker.base_url.split(":")[2].split("/")[0])
            for index in range(factory.RELAY_BROKER_MAX_REQUESTS + 1):
                client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                client.request(
                    "POST",
                    "/relay/responses",
                    body=("{\"step\":%d}" % index).encode(),
                    headers={"Authorization": authorization},
                )
                response = client.getresponse()
                response.read()
                statuses.append(response.status)
                client.close()
        finally:
            proof = broker.close()
        self.assertEqual([200] * factory.RELAY_BROKER_MAX_REQUESTS + [409], statuses)
        self.assertEqual(factory.RELAY_BROKER_MAX_REQUESTS, proof["request_count"])
        self.assertEqual(factory.RELAY_BROKER_MAX_REQUESTS, proof["unique_request_count"])
        self.assertEqual(1, proof["extra_request_rejection_count"])

    def test_real_credential_absence_check_allows_only_unrelated_client_token(self) -> None:
        factory.require_real_relay_credential_absent_from_codex(
            ["codex", "--config", "base_url=http://127.0.0.1:1234/relay"],
            {"SUPER_RELAY_KEY": "broker-client-fake"},
            "real-host-secret",
        )
        with self.assertRaisesRegex(factory.FactoryError, "argv 或环境"):
            factory.require_real_relay_credential_absent_from_codex(
                ["codex"], {"SUPER_RELAY_KEY": "real-host-secret"}, "real-host-secret"
            )


if __name__ == "__main__":
    unittest.main()
