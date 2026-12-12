"""Bound optional stale-delivery lookups to one clean redelivery and its original receiver."""

import json
import math
import os
import signal
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Lock, Thread
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from dlr.common.dispatch_protocol import DispatchMessage
from dlr.worker import claim_disposition_v4 as disposition
from dlr.worker import claim_http_v4, claim_preparation_v4, consumer_v4
from dlr.worker.lease_session_v4 import WorkerLeaseError, WorkerLeaseSession


@pytest.fixture
def message():
    return DispatchMessage(
        message_id=uuid4(),
        execution_id=7,
        dispatch_generation=2,
        adapter_id=1,
        language="python",
        resource_class="standard",
        target_worker_id=3,
    )


def answer(message):
    return dict(
        message_id=str(message.message_id),
        execution_id=message.execution_id,
        dispatch_generation=message.dispatch_generation,
        decision="ACK_NOOP",
        reason="stale_generation",
    )


def lease(clock):
    identity, instance = uuid4(), uuid4()
    claims = SimpleNamespace(
        worker_id=3, worker_identity_id=identity, instance_id=instance, generation=4
    )
    node = SimpleNamespace(
        _worker_id=3,
        _identity_id=identity,
        _instance_id=instance,
        _claims=claims,
        _timeout=9.0,
        _proof="fixture",
        _credential="fixture",
        _lock=Lock(),
        _lost=Event(),
        _base_url="https://control.invalid",
        _test_only_plaintext_loopback=False,
        _same_process=lambda: True,
        _body=WorkerLeaseSession._body,
        _active_deadline=lambda: clock() + 15,
    )

    def before(deadline):
        now = clock()
        if node._lost.is_set() or now >= deadline:
            raise WorkerLeaseError("expired")
        return now

    node._require_before = before
    node._die = node._lost.set
    return node


def consumer(node):
    obj = consumer_v4.FixedWorkerConsumer(
        broker_file=None,
        lease=node,
        root_lock=None,
        runtime_root=None,
        attempt_journal_root=None,
        sandbox_config=None,
        budget=SimpleNamespace(
            snapshot=lambda: dict(accounting_state="unflagged", active_reservations=0)
        ),
        receive_limits=None,
        child_address_space_bytes=1,
        wire_budget=1,
        result_wire_budget=1,
        stop=Event(),
    )
    obj._preparer.prepare = Mock(
        return_value=claim_preparation_v4.ClaimPreparation(
            "blocked", "claim_preparation_unavailable", retry_disposition=True
        )
    )
    return obj


@pytest.mark.parametrize("first_result", ["old_node", "no_verdict", "network", "bad_body"])
def test_first_delivery_and_retries_alternate_without_starving_claim(
    monkeypatch, message, first_result
):
    def now():
        return 100.0

    monkeypatch.setattr(claim_http_v4, "_clock", now)
    obj = consumer(lease(now))
    mapping = {
        "old_node": claim_http_v4.ClaimHTTPResult("response", 404),
        "no_verdict": claim_http_v4.ClaimHTTPResult("response", 204),
        "network": claim_http_v4.ClaimHTTPResult("unknown"),
        "bad_body": claim_http_v4.ClaimHTTPResult("response", 200, b"{}"),
    }
    transport = Mock(
        side_effect=[
            mapping[first_result],
            claim_http_v4.ClaimHTTPResult("response", 200, json.dumps(answer(message)).encode()),
        ]
    )
    monkeypatch.setattr(claim_http_v4, "request_proof", transport)
    body = message.model_dump_json().encode()
    confirmed = Event()

    def deliver(again=True):
        return obj._execute(body, claim_confirmed=confirmed, redelivered=again)

    assert deliver(False) == "retry" and not transport.called
    assert deliver() == "retry" and transport.call_count == 1
    assert deliver() == "retry" and obj._preparer.prepare.call_count == 2
    receipt = deliver()
    assert isinstance(receipt, disposition.StaleDispatchReceipt)
    assert not confirmed.is_set()
    for call in transport.call_args_list:
        kw = call.kwargs
        assert kw["url"].endswith("/api/workers/3/v4/claim/disposition")
        assert json.loads(kw["body"]) == json.loads(body)
        assert kw["_absolute_deadline"] == math.nextafter(105.0, -math.inf) and kw[
            "_cancellation_events"
        ] == (
            obj._lease._lost,
            obj._stop,
        )
    assert receipt.is_current(obj._lease, obj._stop)


@pytest.mark.parametrize(
    "change",
    [
        {"message_id": "other"},
        {"execution_id": 8},
        {"execution_id": True},
        {"dispatch_generation": 1},
        {"decision": "EXECUTE"},
        {"reason": "complete"},
        {"extra": 1},
    ],
)
def test_only_the_exact_stale_decision_is_evidence(monkeypatch, message, change):
    def clock():
        return 100.0

    monkeypatch.setattr(claim_http_v4, "_clock", clock)
    response = json.dumps(answer(message) | change).encode()
    monkeypatch.setattr(
        claim_http_v4,
        "request_proof",
        lambda **_: claim_http_v4.ClaimHTTPResult("response", 200, response),
    )
    assert disposition.lookup(lease(clock), message, Event()) is None


@pytest.mark.parametrize(
    "state", ["other_dispatch", "fresh", "poisoned", "retained", "no_evidence"]
)
def test_only_clean_same_broker_redelivery_can_lookup(monkeypatch, message, state):
    obj = consumer(lease(lambda: 100.0))
    body = message.model_dump_json().encode()
    if state == "no_evidence":
        obj._preparer.prepare.return_value = claim_preparation_v4.ClaimPreparation(
            "blocked", "claim_preparation_unavailable"
        )
    assert obj._execute(body, claim_confirmed=Event()) == "retry"
    if state == "poisoned":
        obj._preparer._poisoned = True
    if state == "retained":
        obj._preparer._retained.append(object())
    if state == "other_dispatch":
        body = message.model_copy(update={"adapter_id": 9}).model_dump_json().encode()
    probe = Mock()
    monkeypatch.setattr(disposition, "lookup", probe)
    outcome = obj._execute(body, claim_confirmed=Event(), redelivered=state != "fresh")
    assert outcome == ("unknown" if state in {"poisoned", "retained"} else "retry")
    probe.assert_not_called()


@pytest.mark.parametrize("edge", ["stop", "new_instance", "deadline", "unreaped"])
def test_fence_stop_and_unreaped_io_never_ack(monkeypatch, message, edge):
    current = [100.0]

    def clock():
        return current[0]

    monkeypatch.setattr(claim_http_v4, "_clock", clock)
    obj = consumer(lease(clock))
    obj._lease._active_deadline = lambda: 102.0
    res = (
        claim_http_v4.ClaimHTTPResult("io_unknown")
        if edge == "unreaped"
        else claim_http_v4.ClaimHTTPResult("response", 200, json.dumps(answer(message)).encode())
    )
    transport = Mock(return_value=res)
    monkeypatch.setattr(claim_http_v4, "request_proof", transport)
    body = message.model_dump_json().encode()
    assert obj._execute(body, claim_confirmed=Event()) == "retry"
    receipt = obj._execute(body, claim_confirmed=Event(), redelivered=True)
    assert transport.call_args.kwargs["_absolute_deadline"] == math.nextafter(102.0, -math.inf)
    if edge == "unreaped":
        assert receipt == "unknown" and obj._lease._lost.is_set()
        return
    if edge == "stop":
        obj._stop.set()
    elif edge == "new_instance":
        obj._lease._claims.generation += 1
    else:
        current[0] = 102.0
    assert not receipt.is_current(obj._lease, obj._stop)


@pytest.mark.parametrize(
    ("boot", "local", "lease_remaining", "expires_first"),
    [(20.0, 80_000.0, 2.0, "lease"), (80_000.0, 20.0, 15.0, "transport")],
)
def test_disposition_separates_clock_domains_and_never_revives(
    monkeypatch, message, boot, local, lease_remaining, expires_first
):
    boot_now, local_now = [boot], [local]
    monkeypatch.setattr(claim_http_v4, "_clock", lambda: boot_now[0])
    node = lease(lambda: local_now[0])
    active = [local + lease_remaining]
    node._active_deadline = lambda: active[0]
    send = Mock(
        return_value=claim_http_v4.ClaimHTTPResult(
            "response", 200, json.dumps(answer(message)).encode()
        )
    )
    monkeypatch.setattr(claim_http_v4, "request_proof", send)
    receipt = disposition.lookup(node, message, Event())
    assert receipt is not None and receipt.is_current(node, Event())
    bound = min(5.0, lease_remaining)
    assert boot + bound - 1e-8 < send.call_args.kwargs["_absolute_deadline"] < boot + bound
    assert local + bound - 1e-8 < receipt.cutoff <= local + bound
    assert bound - 1e-8 < send.call_args.kwargs["timeout_seconds"] <= bound
    active[0] += 30  # Even a later verified successor cannot reopen the original readback.
    if expires_first == "lease":
        local_now[0] = local + bound
    else:
        boot_now[0] = boot + bound
    assert not receipt.is_current(node, Event())


def test_disposition_preflight_spending_five_seconds_sends_nothing(monkeypatch, message):
    boot = [9.0]
    monkeypatch.setattr(claim_http_v4, "_clock", lambda: boot[0])
    node = lease(lambda: 90_000.0)

    def check(_deadline):
        boot[0] += 5
        return 90_000.0

    node._require_before = check
    send = Mock()
    monkeypatch.setattr(claim_http_v4, "request_proof", send)
    assert disposition.lookup(node, message, Event()) is None
    send.assert_not_called()


@pytest.mark.parametrize("outcome", ["available", "replacement", "stopped", "expired"])
def test_contended_readback_keeps_its_original_io_deadline(monkeypatch, message, outcome):
    boot = [100.0]
    monkeypatch.setattr(claim_http_v4, "_clock", lambda: boot[0])
    node = lease(lambda: boot[0] + 2000)
    stop = Event()
    old_lock = node._lock
    old_lock.acquire()
    guard = Mock()
    guard.release.side_effect = old_lock.release

    def acquire(*, blocking=True, timeout=None):
        if not blocking:
            return old_lock.acquire(blocking=False)
        assert 0 < timeout <= 0.05
        # Model the owner finishing an in-flight renewal during this wait,
        # or the waiter only getting CPU again after its original cutoff.
        boot[0] += 5 if outcome == "expired" else 0.03
        if outcome == "stopped":
            stop.set()
        if outcome == "replacement":
            node._proof = "verified-successor"
        old_lock.release()
        return old_lock.acquire(blocking=False)

    guard.acquire.side_effect = acquire
    node._lock = guard

    def exchange(**kw):
        assert not old_lock.locked()
        assert math.isclose(kw["_absolute_deadline"], 105.0)
        assert kw["timeout_seconds"] < 4.98
        assert kw["instance_proof"] == node._proof
        return claim_http_v4.ClaimHTTPResult("response", 200, json.dumps(answer(message)).encode())

    send = Mock(side_effect=exchange)
    monkeypatch.setattr(claim_http_v4, "request_proof", send)
    result = disposition.lookup(node, message, stop)
    assert not old_lock.locked()
    if outcome in {"available", "replacement"}:
        assert isinstance(result, disposition.StaleDispatchReceipt)
        send.assert_called_once()
        assert result.is_current(node, stop)
    else:
        assert result is None
        send.assert_not_called()


@pytest.mark.skipif(
    not (
        sys.platform.startswith("linux")
        and hasattr(os, "pidfd_open")
        and hasattr(signal, "pidfd_send_signal")
    ),
    reason="Linux supervised child",
)
def test_linux_supervised_disposition_posts_one_original_dispatch(monkeypatch, message):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            received.append(
                (self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            )
            payload = json.dumps(answer(message)).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    node = lease(claim_http_v4._clock)
    node._test_only_plaintext_loopback = True
    monkeypatch.setattr(claim_http_v4, "parse_untrusted_proof", lambda _: object())
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        node._base_url = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            receipt = disposition.lookup(node, message, Event())
            assert isinstance(receipt, disposition.StaleDispatchReceipt)
            assert received == [
                ("/api/workers/3/v4/claim/disposition", message.model_dump(mode="json"))
            ]
            assert not claim_http_v4._unresolved
        finally:
            server.shutdown()
            thread.join(timeout=2)


@pytest.mark.parametrize("origin", ["active", "different_channel", "closed"])
def test_receipt_settles_only_original_open_channel_and_tag(monkeypatch, message, origin):
    obj = consumer(lease(lambda: 100.0))
    monkeypatch.setattr(claim_http_v4, "_clock", lambda: 100.0)
    monkeypatch.setattr(
        claim_http_v4,
        "request_proof",
        lambda **_: claim_http_v4.ClaimHTTPResult(
            "response", 200, json.dumps(answer(message)).encode()
        ),
    )
    monkeypatch.setattr(obj._stop, "wait", lambda _timeout: False)
    config = SimpleNamespace(queue="test", connection_parameters=lambda: None)
    monkeypatch.setattr(
        consumer_v4.broker_config_v4.BrokerConfigV4, "from_private_file", lambda *_, **__: config
    )
    events = []

    class Channel:
        def __init__(self, tag, again):
            self.tag = tag
            self.again = again
            self.is_open = not (again and origin == "closed")
            self.delivered = False

        def channel(self):
            return self

        def basic_qos(self, *, prefetch_count):
            assert prefetch_count == 1

        def basic_consume(self, *, on_message_callback, **kwargs):
            self.callback = on_message_callback

        def process_data_events(self, **kwargs):
            if not self.delivered:
                self.delivered = True
                self.callback(
                    object() if self.again and origin == "different_channel" else self,
                    SimpleNamespace(delivery_tag=self.tag, redelivered=self.again),
                    None,
                    message.model_dump_json().encode(),
                )

        def basic_nack(self, *, delivery_tag, requeue):
            events.append(("nack", delivery_tag, requeue))

        def basic_ack(self, *, delivery_tag):
            events.append(("ack", delivery_tag))
            obj._stop.set()

        def close(self):
            if self.again:
                obj._stop.set()

    channels = iter([Channel(6, False), Channel(17, True)])
    monkeypatch.setattr(consumer_v4.pika, "BlockingConnection", lambda _: next(channels))
    obj.run()
    assert events == (
        [("nack", 6, True), ("ack", 17)] if origin == "active" else [("nack", 6, True)]
    )


@pytest.mark.parametrize("failure", [None, "ack", "qos", "closed", "different_envelope"])
def test_manual_ack_witness_requires_same_delivery_and_qos_ok(
    monkeypatch, message, caplog, failure
):
    """A new consumer can reuse delivery tag 1. Separate callbacks can carry one message ID."""
    import re

    import pika

    obj = consumer(lease(lambda: 100.0))
    obj._preparer.prepare.return_value = claim_preparation_v4.ClaimPreparation(
        "decision", "already_finished", decision="ACK_NOOP"
    )
    config = SimpleNamespace(queue="q", connection_parameters=lambda: None)
    monkeypatch.setattr(
        consumer_v4.broker_config_v4.BrokerConfigV4, "from_private_file", lambda *_, **__: config
    )
    monkeypatch.setattr(obj._stop, "wait", lambda _delay: False)
    transcript = []

    class ConsumerChannel:
        channel_number = 1

        def __init__(self, sequence, tags):
            self.sequence = sequence
            self.consumer_tag = f"ctag1.{sequence:032x}"
            self.consumer_tags = [self.consumer_tag]
            self.tags = iter(tags)
            self.waiting = False
            self.is_open = True

        def channel(self):
            return self

        def basic_consume(self, *, queue, on_message_callback, auto_ack):
            assert queue == "q" and auto_ack is False
            self.receive = on_message_callback
            return self.consumer_tag

        def process_data_events(self, *, time_limit):
            if self.waiting:
                return
            tag = next(self.tags, None)
            if tag is None:
                if self.sequence == 2:
                    obj._stop.set()
                raise pika.exceptions.StreamLostError()
            self.waiting = True
            method = pika.spec.Basic.Deliver(
                consumer_tag=self.consumer_tag, delivery_tag=tag, redelivered=(self.sequence == 2)
            )
            mid = (
                uuid4()
                if self.sequence == 1 and failure == "different_envelope"
                else message.message_id
            )
            # No HA header on the next delivery in this channel. On the new channel
            # tag 1 is reused, including with invalid input from an unrelated sender.
            headers: dict[str, object] = {"never_log": "private-value"}
            if self.sequence == 1 and tag == 1:
                headers["x-dlr-publish-attempt"] = 4
            elif self.sequence == 2:
                headers["x-dlr-publish-attempt"] = {
                    None: pika.compat.long(5),
                    "ack": "private-header-value",
                    "qos": True,
                    "closed": 0,
                    "different_envelope": -1,
                }[failure]
            props = pika.BasicProperties(message_id=str(mid), headers=headers)
            self.receive(self, method, props, message.model_dump_json().encode())

        def basic_ack(self, *, delivery_tag):
            transcript.append((self.sequence, "ack", delivery_tag))
            if self.sequence == 1 and failure == "ack":
                raise pika.exceptions.StreamLostError()

        def basic_qos(self, *, prefetch_count):
            assert prefetch_count == 1
            if self.waiting:
                transcript.append((self.sequence, "qos"))
                if self.sequence == 1 and failure == "qos":
                    raise pika.exceptions.StreamLostError()
                if self.sequence == 1 and failure == "closed":
                    self.is_open = False
                self.waiting = False

        def close(self):
            self.is_open = False

    first = ConsumerChannel(1, [1, 2] if failure is None else [1])
    second = ConsumerChannel(2, [1])
    connections = iter((first, second))
    monkeypatch.setattr(consumer_v4.pika, "BlockingConnection", lambda _: next(connections))
    obj.run()
    events = [
        dict(re.findall(r"([a-z_]+)=(\S+)", r.getMessage()))
        for r in caplog.records
        if "fixed Worker Broker delivery:" in r.getMessage()
    ]
    assert all("private-value" not in r.getMessage() for r in caplog.records)
    for record in caplog.records:
        line = record.getMessage()
        assert "private-header-value" not in line
        prefix, marker, body = line.partition("fixed Worker Broker delivery: ")
        if marker:
            fields = dict(re.findall(r"([a-z_]+)=(\S+)", body))
            expected_prefix = ""
            if fields["consumer_tag"] == first.consumer_tag and fields["delivery_tag"] == "1":
                expected_prefix = "publish_attempt=4 "
            elif fields["consumer_tag"] == second.consumer_tag and failure is None:
                expected_prefix = "publish_attempt=5 "
            assert prefix == expected_prefix
            assert body.endswith(" dispatch_generation=" + fields["dispatch_generation"])
            assert "publish_attempt" not in body
    assert not obj.failed.is_set()
    identities = {
        (e["consumer_tag"], e["delivery_tag"]) for e in events if e["event"] == "delivered"
    }
    expected = {(first.consumer_tag, "1"), (second.consumer_tag, "1")}
    if failure is None:
        expected.add((first.consumer_tag, "2"))
    assert identities == expected
    positive = [e for e in events if e["event"] == "manual_ack_qos_ok"]
    assert [(e["consumer_tag"], e["delivery_tag"]) for e in positive] == (
        [(first.consumer_tag, "1"), (first.consumer_tag, "2"), (second.consumer_tag, "1")]
        if failure is None
        else [(second.consumer_tag, "1")]
    )
    assert all(
        e["channel"] == "1"
        and e["message_id"] == str(message.message_id)
        and e["execution_id"] == str(message.execution_id)
        and e["dispatch_generation"] == str(message.dispatch_generation)
        and e["instance_id"] == str(obj._lease._instance_id)
        and e["redelivered"] == str(e["consumer_tag"] == second.consumer_tag)
        and e["connection_generation"] == ("2" if e["consumer_tag"] == second.consumer_tag else "1")
        for e in positive
    )
    assert [
        e["consumer_tag"] for e in events if e["event"] == "manual_ack_returned_qos_unknown"
    ] == ([first.consumer_tag] if failure == "qos" else [])
    assert transcript.count((1, "qos")) == (2 if failure is None else int(failure != "ack"))
    assert transcript[-2:] == [(2, "ack", 1), (2, "qos")]
