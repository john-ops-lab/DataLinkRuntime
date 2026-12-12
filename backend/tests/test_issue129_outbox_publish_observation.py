"""Application-side witnesses for a confirm-mode HA Relay publication."""

import hashlib
import json
import logging
import re
from dataclasses import replace
from unittest.mock import Mock
from uuid import UUID

import pika
import pytest
from pika.adapters.select_connection import SelectConnection
from pika.adapters.utils.nbio_interface import AbstractIOServices

from dlr.common.config import settings
from dlr.control.services import outbox


@pytest.fixture
def dispatch():
    mid = UUID("c0f482ec-7e67-4192-a411-7c4740f29772")
    return outbox.LeasedOutbox(
        id=UUID("a6f54f60-38ca-4785-b420-0dabaa9b647a"),
        execution_id=19,
        message_id=mid,
        routing_key="worker.4",
        payload_json={
            "schema_version": 1,
            "message_id": str(mid),
            "execution_id": 19,
            "dispatch_generation": 3,
            "adapter_id": 6,
            "language": "python",
            "resource_class": "standard",
            "target_worker_id": 4,
        },
        lease_attempt=7,
    )


@pytest.fixture
def ha(monkeypatch, caplog):
    monkeypatch.setattr(settings, "control_ha_slot", "b")
    monkeypatch.setattr(outbox, "_schedule_confirm_deadline", lambda *_: None)
    caplog.set_level(logging.INFO, logger="dlr.control.outbox.publish")


def events(caplog):
    return [
        json.loads(r.getMessage().removeprefix("outbox_publish "))
        for r in caplog.records
        if r.name == "dlr.control.outbox.publish" and r.getMessage().startswith("outbox_publish ")
    ]


@pytest.mark.parametrize(
    ("outcome", "expected", "error"),
    [
        ("success", "confirm_returned", None),
        ("disconnect", "no_confirm_return", "publish_timeout_or_connection"),
        ("nack", "broker_nack", "publisher_nack"),
        ("return", "mandatory_return", "mandatory_return"),
        ("close_lost", "confirm_returned", "publish_timeout_or_connection"),
    ],
)
def test_observes_only_the_synchronous_publish_outcome(
    ha, dispatch, caplog, outcome, expected, error
):
    channel = Mock(channel_number=3, is_open=True)
    connection = Mock(is_open=True)
    connection.channel.return_value = channel
    relay = outbox.RelayPublisher(lambda: connection)
    relay.connection({4})
    persistent = outcome != "close_lost"
    fields = {
        "slot": "b",
        "outbox_id": str(dispatch.id),
        "execution_id": 19,
        "dispatch_generation": 3,
        "message_id": str(dispatch.message_id),
        "lease_attempt": 7,
        "channel": 3,
        "relay_connection": relay.connection_serial if persistent else None,
        "expected_publish_seq": 1,
    }

    def publish(**kwargs):
        assert events(caplog) == [{**fields, "event": "basic_publish_entered"}]
        assert kwargs["properties"].headers == {"x-dlr-publish-attempt": 7}
        if outcome == "disconnect":
            raise pika.exceptions.StreamLostError("private transport detail")
        if outcome == "nack":
            raise pika.exceptions.NackError([])
        if outcome == "return":
            raise pika.exceptions.UnroutableError([])

    channel.basic_publish.side_effect = publish
    if outcome == "close_lost":
        channel.close.side_effect = pika.exceptions.StreamLostError("private close detail")
    try:
        if error is None:
            outbox._publish_row(connection, dispatch, publisher=relay)
        else:
            with pytest.raises(outbox.OutboxPublishError) as caught:
                outbox._publish_row(connection, dispatch, publisher=relay if persistent else None)
            assert caught.value.code == error
        assert events(caplog) == [
            {**fields, "event": "basic_publish_entered"},
            {**fields, "event": expected},
        ]
    finally:
        relay.close()


@pytest.mark.parametrize("case", ["before_publish", "invalid_body", "non_ha"])
def test_no_ha_publish_event_before_method_or_outside_ha(ha, dispatch, caplog, monkeypatch, case):
    channel = Mock(channel_number=3)
    connection = Mock(is_open=True)
    connection.channel.return_value = channel
    if case == "before_publish":
        channel.confirm_delivery.side_effect = pika.exceptions.StreamLostError("setup failed")
        with pytest.raises(outbox.OutboxPublishError):
            outbox._publish_row(connection, dispatch)
        channel.basic_publish.assert_not_called()
    elif case == "invalid_body":
        with pytest.raises(ValueError):
            outbox._publish_row(connection, replace(dispatch, payload_json={}))
        channel.basic_publish.assert_not_called()
    else:
        monkeypatch.setattr(settings, "control_ha_slot", None)
        outbox._publish_row(connection, dispatch)
        assert channel.basic_publish.call_args.kwargs["properties"].headers is None
    assert events(caplog) == []


def test_retry_keeps_original_message_and_records_the_actual_relay_connection(ha, dispatch, caplog):
    def connection():
        result = Mock(is_open=True)
        result.channel.return_value = Mock(channel_number=1)
        return result

    factory = Mock(side_effect=[connection(), connection()])
    relay = outbox.RelayPublisher(factory)
    try:
        first = relay.connection({4})
        first.channel.return_value.basic_publish.side_effect = pika.exceptions.StreamLostError()
        with pytest.raises(outbox.OutboxPublishError):
            outbox._publish_row(first, dispatch, publisher=relay)
        relay.close()
        second = relay.connection({4})
        outbox._publish_row(second, replace(dispatch, lease_attempt=8), publisher=relay)
        attempts = events(caplog)
        assert [e["event"] for e in attempts] == [
            "basic_publish_entered",
            "no_confirm_return",
            "basic_publish_entered",
            "confirm_returned",
        ]
        assert [e["lease_attempt"] for e in attempts] == [7, 7, 8, 8]
        assert [e["expected_publish_seq"] for e in attempts] == [1, 1, 1, 1]
        assert {e["message_id"] for e in attempts} == {str(dispatch.message_id)}
        lifetimes = [e["relay_connection"] for e in attempts]
        assert lifetimes[0] == lifetimes[1] != lifetimes[2] == lifetimes[3]
    finally:
        relay.close()


@pytest.mark.parametrize("configured_name", [None, "operator-selected/private-value"])
def test_ha_handshake_name_and_expected_sequence_follow_real_relay_scopes(
    ha, dispatch, monkeypatch, caplog, configured_name
):
    properties = {"custom_field": "private-property"}
    if configured_name is not None:
        properties["connection_name"] = configured_name
    connections = []

    def factory(params):
        conn = Mock(is_open=True)
        conn._impl.params = params
        conn.channel.side_effect = [Mock(channel_number=2), Mock(channel_number=3)]
        connections.append(conn)
        return conn

    monkeypatch.setattr(
        outbox.rabbitmq,
        "connection_parameters",
        lambda: pika.ConnectionParameters(client_properties=properties),
    )
    monkeypatch.setattr(pika, "BlockingConnection", factory)
    relay = outbox.RelayPublisher(outbox._connect_relay)
    try:
        first = relay.connection({4})
        outbox._publish_row(first, dispatch, publisher=relay)
        with caplog.at_level(logging.WARNING, logger="dlr.control.outbox.publish"):
            outbox._publish_row(first, dispatch, publisher=relay)
        outbox._publish_row(first, dispatch, publisher=relay)
        # A different, freshly confirm-selected channel has its own sequence.
        relay.channel.close()
        relay.channel = None
        outbox._publish_row(first, dispatch, publisher=relay)
        relay.close()
        second = relay.connection({4})
        outbox._publish_row(second, dispatch, publisher=relay)
    finally:
        relay.close()
    handshake = [c._impl.params.client_properties for c in connections]
    assert len(handshake) == 2
    assert all(p["custom_field"] == "private-property" for p in handshake)
    expected = [1, 3, 1, 1]
    for phase in ("basic_publish_entered", "confirm_returned"):
        attempts = [e for e in events(caplog) if e["event"] == phase]
        assert [e["expected_publish_seq"] for e in attempts] == expected
        assert [e["channel"] for e in attempts] == [2, 2, 3, 2]
        if configured_name is None:
            n1, n2 = (p["connection_name"] for p in handshake)
            assert n1 != n2 and all(re.fullmatch(r"dlr-ha-relay-[0-9a-f]{32}", n) for n in (n1, n2))
            assert [e["connection_name"] for e in attempts] == [n1, n1, n1, n2]
            assert "connection_name" not in properties
        else:
            assert all(p["connection_name"] == configured_name for p in handshake)
            assert not any("connection_name" in e for e in attempts)
            digest = hashlib.sha256(configured_name.encode()).hexdigest()
            assert all(e["configured_connection_name_sha256"] == digest for e in attempts)
            assert configured_name not in caplog.text
    assert "private-property" not in caplog.text


def test_non_ha_relay_uses_original_connection_factory(monkeypatch):
    monkeypatch.setattr(settings, "control_ha_slot", None)
    original = Mock()
    monkeypatch.setattr(outbox.rabbitmq, "connect", original)
    assert outbox._connect_relay() is original.return_value
    original.assert_called_once_with()


def native_adapter():
    # External workflow + inert IO services: real Pika state machine and close callbacks, no socket.
    native = SelectConnection(
        parameters=pika.ConnectionParameters(
            client_properties={"connection_name": "dlr-ha-relay-" + "a" * 32}
        ),
        custom_ioloop=Mock(spec=AbstractIOServices),
        internal_connection_workflow=False,
    )
    native._opened = True
    native._set_connection_state(native.CONNECTION_OPEN)
    connection = Mock(is_open=True)
    connection._impl = native
    connection.channel.return_value = Mock(channel_number=1)
    return connection, native


def receive_events(caplog):
    return [
        json.loads(record.getMessage().removeprefix("outbox_receive "))
        for record in caplog.records
        if record.name == "dlr.control.outbox.publish"
        and record.getMessage().startswith("outbox_receive ")
    ]


@pytest.mark.parametrize("increment", [(0, 0), (21, 1)])
def test_receive_counts_terminate_before_reset_even_when_publish_raises(
    ha, dispatch, caplog, increment
):
    connection, native = native_adapter()
    native.bytes_received, native.frames_received = 900, 10
    relay = outbox.RelayPublisher(lambda: connection)
    error = pika.exceptions.StreamLostError("private termination detail")

    def interrupted(**_):
        # Both polling orders are possible. Counter increments model unrelated or relevant
        # complete input without constructing any frame or interpreting what it contained.
        native.bytes_received += increment[0]
        native.frames_received += increment[1]
        native._on_stream_terminated(error)
        assert (native.bytes_received, native.frames_received) == (0, 0)
        raise error

    connection.channel.return_value.basic_publish.side_effect = interrupted
    try:
        with pytest.raises(outbox.OutboxPublishError) as caught:
            outbox._publish_row(relay.connection({4}), dispatch, publisher=relay)
        assert caught.value.code == "publish_timeout_or_connection"
        entry, closed = receive_events(caplog)
        assert [e["event"] for e in events(caplog)] == [
            "basic_publish_entered",
            "no_confirm_return",
        ]
        assert entry["event"] == "publish_entry" and closed["event"] == "connection_terminated"
        assert (entry["bytes_received"], entry["frames_received"]) == (900, 10)
        assert (closed["bytes_received"], closed["frames_received"]) == (
            900 + increment[0],
            10 + increment[1],
        )
        for key in ("slot", "connection_name", "relay_connection", "receive_lifetime"):
            assert entry[key] == closed[key]
        assert re.fullmatch(r"[0-9a-f]{32}", entry["receive_lifetime"])
        assert entry["lease_attempt"] == dispatch.lease_attempt and entry["outbox_id"] == str(
            dispatch.id
        )
        assert entry["channel"] == entry["expected_publish_seq"] == 1
        assert 0 < entry["monotonic_ns"] <= closed["monotonic_ns"]
        assert "outbox_id" not in closed and "private termination detail" not in str(
            [entry, closed]
        )
    finally:
        relay.close()


def test_successive_publishes_and_reopened_native_adapter_have_one_close_observer(
    ha, dispatch, caplog, monkeypatch
):
    connection, native = native_adapter()
    add = Mock(wraps=native.add_on_close_callback)
    monkeypatch.setattr(native, "add_on_close_callback", add)
    relay = outbox.RelayPublisher(lambda: connection)
    try:
        first = relay.connection({4})
        outbox._publish_row(first, dispatch, publisher=relay)
        outbox._publish_row(first, replace(dispatch, lease_attempt=8), publisher=relay)
        assert [e["event"] for e in receive_events(caplog)] == ["publish_entry", "publish_entry"]
        native._on_stream_terminated(pika.exceptions.ConnectionClosedByClient(200, ""))
        relay.close()
        # An external factory reusing the reset adapter must get a different physical lifetime.
        native._opened = True
        native._set_connection_state(native.CONNECTION_OPEN)
        second = relay.connection({4})
        outbox._publish_row(second, dispatch, publisher=relay)
        native._on_stream_terminated(pika.exceptions.ConnectionClosedByClient(200, ""))
        a, b, close1, c, close2 = receive_events(caplog)
        assert (
            a["expected_publish_seq"] == c["expected_publish_seq"] == 1
            and b["expected_publish_seq"] == 2
        )
        assert a["receive_lifetime"] == b["receive_lifetime"] == close1["receive_lifetime"]
        assert c["receive_lifetime"] == close2["receive_lifetime"] != a["receive_lifetime"]
        assert a["relay_connection"] != c["relay_connection"]
        assert all(e["event"] == "confirm_returned" for e in events(caplog)[1::2])
        add.assert_called_once()
    finally:
        relay.close()


@pytest.mark.parametrize("unavailable", ["bad_counter", "close_observer"])
def test_missing_native_observation_preserves_normal_publication(
    ha, dispatch, caplog, monkeypatch, unavailable
):
    connection, native = native_adapter()
    if unavailable == "bad_counter":
        native.frames_received = True
    else:
        monkeypatch.setattr(native, "add_on_close_callback", Mock(side_effect=ValueError))
    outbox._publish_row(connection, dispatch)
    assert not receive_events(caplog)
    assert [e["event"] for e in events(caplog)] == ["basic_publish_entered", "confirm_returned"]


def test_delayed_termination_of_previous_connection_keeps_successors_counters(ha, dispatch, caplog):
    first, prev = native_adapter()
    second, next_impl = native_adapter()
    relay = outbox.RelayPublisher(Mock(side_effect=[first, second]))
    try:
        prev.bytes_received, prev.frames_received = 300, 4
        outbox._publish_row(relay.connection({4}), dispatch, publisher=relay)
        relay.close()
        next_impl.bytes_received, next_impl.frames_received = 640, 8
        outbox._publish_row(
            relay.connection({4}), replace(dispatch, lease_attempt=8), publisher=relay
        )
        prev._on_stream_terminated(pika.exceptions.StreamLostError())
        next_impl._on_stream_terminated(pika.exceptions.ConnectionClosedByClient(200, ""))
        a, b, a_end, b_end = receive_events(caplog)
        assert a["receive_lifetime"] == a_end["receive_lifetime"] != b["receive_lifetime"]
        assert b["receive_lifetime"] == b_end["receive_lifetime"]
        assert [e["lease_attempt"] for e in (a, b)] == [7, 8]
        assert [e["relay_connection"] for e in (a_end, b_end)] == [
            a["relay_connection"],
            b["relay_connection"],
        ]
        assert [(e["bytes_received"], e["frames_received"]) for e in (a_end, b_end)] == [
            (300, 4),
            (640, 8),
        ]
    finally:
        relay.close()
