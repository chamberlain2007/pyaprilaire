import asyncio
import logging
import tracemalloc
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

from pyaprilaire.client import (
    _CONNECT_READ,
    COS_SUBSCRIPTIONS,
    COS_SUBSCRIPTIONS_READ_TIMEOUT,
    DEFAULT_COS_SUBSCRIPTIONS,
    MAX_FRAME_LENGTH,
    THERMOSTAT_NAME_ATTRIBUTES,
    AprilaireClient,
    AprilaireResponseError,
    ConnectionLostError,
    NackError,
    ResponseTimeoutError,
    UnsupportedAttributeError,
    UnsupportedThermostatNameError,
    _AprilaireClientProtocol,
)
from pyaprilaire.const import Action, Attribute, FunctionalDomain, NackStatus
from pyaprilaire.packet import Packet

tracemalloc.start()


@pytest.fixture
def protocol(event_loop):
    data_received_callback = AsyncMock()
    reconnect_action = AsyncMock()

    return _AprilaireClientProtocol(data_received_callback, reconnect_action)


@pytest.fixture
def client(event_loop, protocol):
    data_received_callback = Mock()

    client = AprilaireClient(None, None, data_received_callback, 10, 10)

    client.protocol = protocol

    return client


def test_protocol_connection_made(protocol: _AprilaireClientProtocol):
    protocol._queue_loop = AsyncMock()
    protocol.connected_action = AsyncMock()

    protocol.connection_made(None)

    assert protocol._queue_loop.call_count == 1
    assert protocol.connected_action.call_count == 1


def test_protocol_connection_made_without_connected_action(
    protocol: _AprilaireClientProtocol,
):
    # The `protocol` fixture omits connected_action, so connecting must
    # still start the queue loop rather than raising.
    protocol._queue_loop = AsyncMock()

    assert protocol.connected_action is None

    protocol.connection_made(None)

    assert protocol._queue_loop.call_count == 1


async def test_protocol_queue_loop(protocol: _AprilaireClientProtocol):
    await protocol.read_control()
    await protocol.read_scheduling()

    sleep_mock = AsyncMock()
    protocol.transport = Mock(asyncio.Transport)

    with patch("asyncio.sleep", new=sleep_mock):
        await protocol._queue_loop(loop_count=1)

    assert sleep_mock.call_count == 1
    assert protocol.transport.write.call_count == 2


async def test_protocol_queue_loop_continues_after_serialize_error(
    protocol: _AprilaireClientProtocol,
):
    """A packet that fails to serialize should be dropped, not kill the loop"""

    # A wrong-typed value makes serialize() raise a TypeError. Note this
    # deliberately does not use a *missing* value: an absent field is a
    # legal partial write per spec section G ("when NULL is written the
    # corresponding value will not be modified"), and is serialized as a
    # null byte rather than raising. Only a genuinely malformed value
    # exercises the failure path this test is about.
    bad_packet = Packet(
        Action.WRITE,
        FunctionalDomain.CONTROL,
        3,
        data={Attribute.DEHUMIDIFICATION_SETPOINT: "not-an-integer"},
    )

    await protocol._send_packet(bad_packet)

    sleep_mock = AsyncMock()
    protocol.transport = Mock(asyncio.Transport)

    with patch("asyncio.sleep", new=sleep_mock):
        await protocol._queue_loop(loop_count=1)

    # The loop kept running (no exception escaped) and the bad packet was
    # dropped rather than written
    assert sleep_mock.call_count == 1
    assert protocol.transport.write.call_count == 0

    # A subsequently queued, valid packet is still sent on a later tick
    await protocol.set_hold(0)

    with patch("asyncio.sleep", new=sleep_mock):
        await protocol._queue_loop(loop_count=1)

    assert sleep_mock.call_count == 2
    assert protocol.transport.write.call_count == 1


def test_protocol_data_received(protocol: _AprilaireClientProtocol):
    protocol.data_received(bytes([1, 1, 0, 7, 3, 2, 1, 1, 2, 10, 20, 107]))

    assert protocol.data_received_callback.call_count == 1

    functional_domain, attribute, data, sequence = (
        protocol.data_received_callback.call_args[0]
    )

    assert functional_domain == FunctionalDomain.CONTROL
    assert attribute == 1
    assert data == {
        Attribute.MODE: 1,
        Attribute.FAN_MODE: 2,
        Attribute.HEAT_SETPOINT: 10,
        Attribute.COOL_SETPOINT: 20,
    }
    assert sequence == 1


def test_protocol_data_received_nack(protocol: _AprilaireClientProtocol):
    # CRC must be valid (0x63): NACK frames now have their CRC verified
    # like any other frame, so a frame with a bad CRC is silently dropped
    # before ever reaching the NackPacket branch this test exercises.
    protocol.data_received(bytes([1, 1, 0, 2, 6, 1, 0x63]))

    assert protocol.data_received_callback.call_count == 0


def test_protocol_data_received_error(protocol: _AprilaireClientProtocol):
    protocol.data_received(bytes([1, 1, 0, 4, 3, 7, 8, 2, 149]))

    assert protocol.data_received_callback.call_count == 1

    functional_domain, attribute, data, sequence = (
        protocol.data_received_callback.call_args[0]
    )

    assert functional_domain == FunctionalDomain.STATUS
    assert attribute == 8
    assert data == {
        "error": 2,
    }
    assert sequence == 1


def test_protocol_data_received_parse_exception_does_not_propagate(
    protocol: _AprilaireClientProtocol,
):
    # Regression guard: asyncio's transport treats any exception escaping
    # data_received as fatal and closes the connection, so a failure while
    # buffering/parsing must be logged and swallowed, not raised.
    with patch.object(protocol, "_parse_received_data", side_effect=ValueError("boom")):
        protocol.data_received(bytes([1, 1, 0, 7, 3, 2, 1, 1, 2, 10, 20, 107]))

    assert protocol.data_received_callback.call_count == 0


def test_protocol_data_received_byte_at_a_time(protocol: _AprilaireClientProtocol):
    # Regression test: a partial frame used to raise IndexError out of
    # Packet.parse, which asyncio's transport treats as fatal and closes the
    # connection. Feeding the frame in one-byte chunks - the worst case for
    # TCP segmentation - must still parse it correctly with no exception.
    frame = bytes([1, 1, 0, 7, 3, 2, 1, 1, 2, 10, 20, 107])

    for byte in frame[:-1]:
        protocol.data_received(bytes([byte]))

    assert protocol.data_received_callback.call_count == 0

    protocol.data_received(bytes([frame[-1]]))

    assert protocol.data_received_callback.call_count == 1

    functional_domain, attribute, data, sequence = (
        protocol.data_received_callback.call_args[0]
    )

    assert functional_domain == FunctionalDomain.CONTROL
    assert attribute == 1
    assert data == {
        Attribute.MODE: 1,
        Attribute.FAN_MODE: 2,
        Attribute.HEAT_SETPOINT: 10,
        Attribute.COOL_SETPOINT: 20,
    }
    assert sequence == 1


@pytest.mark.parametrize("split_index", range(1, 12))
def test_protocol_data_received_split_at_every_boundary(
    protocol: _AprilaireClientProtocol, split_index: int
):
    frame = bytes([1, 1, 0, 7, 3, 2, 1, 1, 2, 10, 20, 107])

    protocol.data_received(frame[:split_index])

    assert protocol.data_received_callback.call_count == 0

    protocol.data_received(frame[split_index:])

    assert protocol.data_received_callback.call_count == 1

    functional_domain, attribute, data, sequence = (
        protocol.data_received_callback.call_args[0]
    )

    assert functional_domain == FunctionalDomain.CONTROL
    assert attribute == 1
    assert data == {
        Attribute.MODE: 1,
        Attribute.FAN_MODE: 2,
        Attribute.HEAT_SETPOINT: 10,
        Attribute.COOL_SETPOINT: 20,
    }
    assert sequence == 1


def test_protocol_data_received_two_frames_coalesced(
    protocol: _AprilaireClientProtocol,
):
    # One TCP read can carry several frames - this already worked before the
    # reassembly buffer was added, and must keep working.
    frame = bytes([1, 1, 0, 7, 3, 2, 1, 1, 2, 10, 20, 107])

    protocol.data_received(frame + frame)

    assert protocol.data_received_callback.call_count == 2


def test_protocol_data_received_split_frame_followed_by_complete_frame(
    protocol: _AprilaireClientProtocol,
):
    frame = bytes([1, 1, 0, 7, 3, 2, 1, 1, 2, 10, 20, 107])

    # First chunk: the tail end of one frame, split mid-frame, plus a second,
    # fully complete frame right behind it in the same read.
    protocol.data_received(frame[:5])

    assert protocol.data_received_callback.call_count == 0

    protocol.data_received(frame[5:] + frame)

    assert protocol.data_received_callback.call_count == 2

    for call_args in protocol.data_received_callback.call_args_list:
        functional_domain, attribute, data, sequence = call_args[0]

        assert functional_domain == FunctionalDomain.CONTROL
        assert attribute == 1
        assert data == {
            Attribute.MODE: 1,
            Attribute.FAN_MODE: 2,
            Attribute.HEAT_SETPOINT: 10,
            Attribute.COOL_SETPOINT: 20,
        }
        assert sequence == 1


_CONTROL_FRAME = bytes([1, 1, 0, 7, 3, 2, 1, 1, 2, 10, 20, 107])


def _assert_control_frames(protocol: _AprilaireClientProtocol, count: int):
    assert (
        protocol.data_received_callback.call_args_list
        == [
            call(
                FunctionalDomain.CONTROL,
                1,
                {
                    Attribute.MODE: 1,
                    Attribute.FAN_MODE: 2,
                    Attribute.HEAT_SETPOINT: 10,
                    Attribute.COOL_SETPOINT: 20,
                },
                1,
            )
        ]
        * count
    )


@pytest.mark.parametrize(
    ("corrupt", "delivered"),
    [
        pytest.param(lambda f: f[:2] + bytes([f[2] ^ 0x40]) + f[3:], 3, id="length"),
        # The corrupted frame itself is intact after the stray byte.
        pytest.param(lambda f: b"\x00" + f, 4, id="stray_byte"),
        pytest.param(lambda f: f[:4] + f[5:], 3, id="dropped_byte"),
        pytest.param(lambda f: f[:6] + bytes([f[6] ^ 0xFF]) + f[7:], 3, id="payload"),
        pytest.param(lambda f: f[:-1] + bytes([f[-1] ^ 0xFF]), 3, id="crc"),
        pytest.param(lambda f: bytes(5) + f, 4, id="zero_run"),
    ],
)
def test_protocol_data_received_resyncs_after_corruption(
    protocol: _AprilaireClientProtocol, corrupt, delivered: int
):
    protocol.data_received(corrupt(_CONTROL_FRAME))
    protocol.data_received(_CONTROL_FRAME * 3)

    _assert_control_frames(protocol, delivered)
    assert protocol._receive_buffer == bytearray()
    assert not protocol._resyncing


def test_protocol_data_received_resyncs_across_reads(
    protocol: _AprilaireClientProtocol,
):
    protocol.data_received(b"\x00" + _CONTROL_FRAME[:6])

    assert protocol.data_received_callback.call_count == 0

    protocol.data_received(_CONTROL_FRAME[6:])
    protocol.data_received(_CONTROL_FRAME)

    _assert_control_frames(protocol, 2)
    assert protocol._receive_buffer == bytearray()


def test_protocol_data_received_resync_skips_to_next_valid_frame(
    protocol: _AprilaireClientProtocol,
):
    nack = [1, 1, 0, 2, 6, 7]
    bad_nack = bytes(nack + [Packet._generate_crc(nack) ^ 0xFF])
    # After the bad CRC, this claims a 200-byte payload that never arrives.
    false_header = bytes([1, 1, 0, 200])

    protocol.data_received(bad_nack + false_header)

    assert protocol._resyncing
    assert protocol.data_received_callback.call_count == 0

    protocol.data_received(_CONTROL_FRAME)

    assert protocol.data_received_callback.call_count == 1
    assert protocol._receive_buffer == bytearray()
    assert not protocol._resyncing


def test_protocol_data_received_bad_crc_drops_one_frame(
    protocol: _AprilaireClientProtocol, caplog
):
    bad = _CONTROL_FRAME[:6] + bytes([_CONTROL_FRAME[6] ^ 0xFF]) + _CONTROL_FRAME[7:]

    with caplog.at_level(logging.DEBUG, logger="pyaprilaire.client"):
        protocol.data_received(bad + _CONTROL_FRAME * 2)

    _assert_control_frames(protocol, 2)
    assert not protocol._resyncing
    assert "Resynced after skipping 12 bytes" in caplog.text


def test_protocol_data_received_bad_cnt_keeps_following_frames(
    protocol: _AprilaireClientProtocol,
):
    # CNT corrupted from 7 to 23 spans the sensor frame and lands on the
    # next control header, so trusting it would drop the sensor frame.
    bad = _CONTROL_FRAME[:3] + bytes([23]) + _CONTROL_FRAME[4:]
    sensor = [1, 1, 0, 11, Action.COS, FunctionalDomain.SENSORS, 2]
    sensor += [0, 22, 0, 0, 0, 40, 0, 0]
    sensor_frame = bytes(sensor + [Packet._generate_crc(sensor)])

    protocol.data_received(bad + sensor_frame + _CONTROL_FRAME * 2)

    calls = protocol.data_received_callback.call_args_list

    assert len(calls) == 3
    assert calls[0][0][:2] == (FunctionalDomain.SENSORS, 2)
    assert calls[1:] == [calls[1]] * 2
    assert calls[1][0][:2] == (FunctionalDomain.CONTROL, 1)
    assert protocol._receive_buffer == bytearray()
    assert not protocol._resyncing


def test_protocol_data_received_raised_cnt_waits_then_resyncs(
    protocol: _AprilaireClientProtocol,
):
    # CNT corrupted from 7 to 135 holds delivery until 140 bytes arrive.
    bad = _CONTROL_FRAME[:3] + bytes([135]) + _CONTROL_FRAME[4:]

    protocol.data_received(bad)

    for _ in range(10):
        protocol.data_received(_CONTROL_FRAME)

    assert protocol.data_received_callback.call_count == 0
    assert not protocol._resyncing

    protocol.data_received(_CONTROL_FRAME)

    _assert_control_frames(protocol, 11)
    assert protocol._receive_buffer == bytearray()
    assert not protocol._resyncing


def test_protocol_data_received_resync_ignores_undecodable_frame(
    protocol: _AprilaireClientProtocol,
):
    # A CRC-valid frame with an unknown action can't end a resync.
    unknown = [1, 1, 0, 3, 0x7F, 2, 1]
    unknown_frame = bytes(unknown + [Packet._generate_crc(unknown)])

    protocol.data_received(b"\xff" * 4 + unknown_frame + _CONTROL_FRAME)

    _assert_control_frames(protocol, 1)
    assert not protocol._resyncing


def test_protocol_data_received_resync_logs(protocol: _AprilaireClientProtocol, caplog):
    with caplog.at_level(logging.DEBUG, logger="pyaprilaire.client"):
        protocol.data_received(b"\xff" * 3 + _CONTROL_FRAME)

    assert "isn't a valid frame" in caplog.text
    assert "Resynced after skipping 3 bytes" in caplog.text


def test_protocol_data_received_split_frame_waits_without_resync(
    protocol: _AprilaireClientProtocol,
):
    # A clean stream never resyncs, so a frame split across reads is
    # delivered whole rather than scanned for frames inside it.
    for index in range(len(_CONTROL_FRAME)):
        protocol.data_received(_CONTROL_FRAME[index : index + 1])

    assert protocol.data_received_callback.call_count == 1
    assert not protocol._resyncing


def test_protocol_connection_made_clears_resync(
    protocol: _AprilaireClientProtocol,
):
    protocol._queue_loop = AsyncMock()
    protocol.data_received(bytes([1, 1, 0xFF, 0xFF]))

    assert protocol._resyncing

    protocol.connection_made(None)

    assert not protocol._resyncing


def test_protocol_data_received_never_completing_frame_capped(
    protocol: _AprilaireClientProtocol,
):
    # A peer that claims a huge frame (CNT close to its 65535 max) but never
    # finishes sending it must not be allowed to grow the receive buffer
    # without bound, and no exception should reach the caller.
    header = bytes([1, 1, 0xFF, 0xFF])  # REV, SEQ, CNT=65535
    chunk = bytes([0xAA]) * 4096

    for _ in range(20):
        protocol.data_received(header + chunk)

        assert len(protocol._receive_buffer) <= MAX_FRAME_LENGTH

    assert protocol.data_received_callback.call_count == 0


def test_protocol_connection_made_resets_receive_buffer(
    protocol: _AprilaireClientProtocol,
):
    protocol._queue_loop = AsyncMock()
    protocol.connected_action = AsyncMock()

    protocol._receive_buffer.extend(b"\x01\x01\x00")

    protocol.connection_made(None)

    assert protocol._receive_buffer == bytearray()


def test_protocol_connection_lost_resets_receive_buffer(
    protocol: _AprilaireClientProtocol,
):
    protocol._receive_buffer.extend(b"\x01\x01\x00")

    protocol.connection_lost(None)

    assert protocol._receive_buffer == bytearray()


def test_protocol_mode_re_read(protocol: _AprilaireClientProtocol):
    protocol.read_control = AsyncMock()

    protocol.data_received(bytes([1, 1, 0, 7, 5, 2, 1, 1, 2, 10, 20, 127]))

    assert protocol.read_control.call_count == 1


def test_protocol_connection_lost_without_reconnect_action():
    # reconnect_action is optional in the same way connected_action is -
    # losing the connection without one must still notify the callback
    # rather than raising.
    protocol = _AprilaireClientProtocol(AsyncMock())

    assert protocol.reconnect_action is None

    protocol.connection_lost(None)

    assert protocol.data_received_callback.call_count == 1


def test_protocol_connection_lost(protocol: _AprilaireClientProtocol):
    protocol.connection_lost(None)

    assert protocol.data_received_callback.call_count == 1

    functional_domain, attribute, data, sequence = (
        protocol.data_received_callback.call_args[0]
    )

    assert functional_domain == FunctionalDomain.NONE
    assert attribute == 0
    assert data == {
        "available": False,
    }
    assert sequence is None


async def test_protocol_connection_lost_stops_connection_tasks(
    protocol: _AprilaireClientProtocol,
):
    connected = asyncio.Event()

    async def connected_action():
        connected.set()
        await asyncio.Event().wait()

    protocol.connected_action = connected_action

    protocol.connection_made(Mock(asyncio.Transport))
    await connected.wait()

    tasks = set(protocol._connection_tasks)
    assert len(tasks) == 2

    protocol.connection_lost(None)
    await asyncio.gather(*tasks, return_exceptions=True)

    assert all(task.cancelled() for task in tasks)
    assert not protocol._connection_tasks
    assert protocol.data_received_callback.call_count == 1
    assert protocol.reconnect_action.call_count == 1


async def test_protocol_reconnects_leave_no_queue_loops(
    protocol: _AprilaireClientProtocol,
):
    def queue_loops():
        return [
            task
            for task in asyncio.all_tasks()
            if (coro := task.get_coro()) is not None
            and coro.__qualname__.endswith("_queue_loop")
        ]

    for _ in range(3):
        protocol.connection_made(Mock(asyncio.Transport))
        await asyncio.sleep(0)
        protocol.connection_lost(None)
        await asyncio.sleep(0)

    assert not queue_loops()


async def test_protocol_connection_task_failure_is_logged(
    protocol: _AprilaireClientProtocol, caplog
):
    async def connected_action():
        raise RuntimeError("boom")

    protocol._queue_loop = AsyncMock()
    protocol.connected_action = connected_action

    with caplog.at_level(logging.ERROR, logger="pyaprilaire.client"):
        protocol.connection_made(Mock(asyncio.Transport))
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    assert "Connection task failed" in caplog.text
    assert "boom" in caplog.text
    assert not protocol._connection_tasks


async def test_protocol_connection_lost_cancels_nack_retry(
    protocol: _AprilaireClientProtocol,
):
    packet = Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 1)
    await protocol._send_packet(packet)
    protocol.packet_queue.get_nowait()

    protocol.data_received(
        _nack_frame(packet.sequence, int(NackStatus.BUFFER_FULL_OR_DEVICE_BUSY))
    )

    (retry,) = protocol._connection_tasks

    protocol.connection_lost(None)
    await asyncio.gather(retry, return_exceptions=True)

    assert retry.cancelled()
    assert protocol.packet_queue.empty()


def test_protocol_get_sequence(protocol: _AprilaireClientProtocol):
    sequence = protocol._get_sequence()
    assert sequence == 1

    sequence = protocol._get_sequence()
    assert sequence == 2

    protocol.sequence = 127
    sequence = protocol._get_sequence()
    assert sequence == 0

    sequence = protocol._get_sequence()
    assert sequence == 1


async def test_protocol_send_packet(protocol: _AprilaireClientProtocol):
    protocol.packet_queue.put = AsyncMock()
    protocol.packet_queue.put_nowait = Mock()

    original_packet = Packet(
        Action.WRITE,
        FunctionalDomain.CONTROL,
        1,
        data={
            Attribute.MODE: 1,
            Attribute.FAN_MODE: 0,
            Attribute.HEAT_SETPOINT: 0,
            Attribute.COOL_SETPOINT: 0,
        },
    )

    await protocol._send_packet(original_packet)

    assert protocol.packet_queue.put.call_count == 1

    sent_packet = protocol.packet_queue.put.call_args[0][0]

    assert original_packet == sent_packet


def assertPacketQueueContains(protocol: _AprilaireClientProtocol, packet: Packet):
    queue_items = list(protocol.packet_queue._queue)

    assert any(qp == packet for qp in queue_items)


async def test_protocol_read_sensors(protocol: _AprilaireClientProtocol):
    await protocol.read_sensors()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.SENSORS, 2)
    )


async def test_protocol_read_sensor_values(protocol: _AprilaireClientProtocol):
    await protocol.read_sensor_values()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.SENSORS, 1)
    )


async def test_protocol_read_written_outdoor_temperature(
    protocol: _AprilaireClientProtocol,
):
    await protocol.read_written_outdoor_temperature()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.SENSORS, 4)
    )


async def test_protocol_read_control(protocol: _AprilaireClientProtocol):
    await protocol.read_control()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 1)
    )


async def test_protocol_read_scheduling(protocol: _AprilaireClientProtocol):
    await protocol.read_scheduling()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.SCHEDULING, 4)
    )


async def test_protocol_update_mode(protocol: _AprilaireClientProtocol):
    await protocol.update_mode(1)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.CONTROL,
            1,
            data={
                Attribute.MODE: 1,
                Attribute.FAN_MODE: 0,
                Attribute.HEAT_SETPOINT: 0,
                Attribute.COOL_SETPOINT: 0,
            },
        ),
    )


async def test_protocol_update_fan_mode(protocol: _AprilaireClientProtocol):
    await protocol.update_fan_mode(1)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.CONTROL,
            1,
            data={
                Attribute.MODE: 0,
                Attribute.FAN_MODE: 1,
                Attribute.HEAT_SETPOINT: 0,
                Attribute.COOL_SETPOINT: 0,
            },
        ),
    )


async def test_protocol_update_setpoint(protocol: _AprilaireClientProtocol):
    await protocol.update_setpoint(10, 20)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.CONTROL,
            1,
            data={
                Attribute.MODE: 0,
                Attribute.FAN_MODE: 0,
                Attribute.HEAT_SETPOINT: 20,
                Attribute.COOL_SETPOINT: 10,
            },
        ),
    )


async def test_protocol_set_hold(protocol: _AprilaireClientProtocol):
    await protocol.set_hold(1)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.SCHEDULING,
            4,
            data={
                Attribute.HOLD: 1,
            },
        ),
    )


async def test_protocol_sync(protocol: _AprilaireClientProtocol):
    await protocol.sync()

    # One byte only: real thermostats NACK the spec's 2-byte (Reserved) form.
    packet = protocol.packet_queue.get_nowait()
    payload = packet.serialize()[4:-1]
    assert list(payload) == [int(Action.WRITE), int(FunctionalDomain.STATUS), 2, 1]


def _expected_cos_raw_data(overrides: dict[Attribute, int] | None = None) -> list[int]:
    desired = dict(DEFAULT_COS_SUBSCRIPTIONS)

    if overrides:
        desired.update(overrides)

    return [
        0 if attribute is None else desired[attribute]
        for attribute, _ in COS_SUBSCRIPTIONS
    ]


async def test_protocol_read_cos_subscriptions(protocol: _AprilaireClientProtocol):
    sequence = await protocol.read_cos_subscriptions()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.STATUS, 1)
    )

    # The sequence number must come back so the caller can correlate the
    # response to this exact request (spec section F notes 2-3) rather than
    # to an unsolicited STATUS/1 COS.
    assert sequence == list(protocol.packet_queue._queue)[0].sequence


async def test_protocol_write_cos_subscriptions(protocol: _AprilaireClientProtocol):
    await protocol.write_cos_subscriptions(dict(DEFAULT_COS_SUBSCRIPTIONS))

    queue_items = list(protocol.packet_queue._queue)

    assert len(queue_items) == 1

    packet = queue_items[0]

    assert packet.action == Action.WRITE
    assert packet.functional_domain == FunctionalDomain.STATUS
    assert packet.attribute == 1
    assert len(packet.raw_data) == 29
    assert packet.raw_data == _expected_cos_raw_data()


async def test_protocol_write_cos_subscriptions_reserved_byte_is_placeholder_zero(
    protocol: _AprilaireClientProtocol,
):
    await protocol.write_cos_subscriptions(dict(DEFAULT_COS_SUBSCRIPTIONS))

    queue_items = list(protocol.packet_queue._queue)

    assert queue_items[0].raw_data[21] == 0


def test_cos_subscriptions_is_29_bytes_in_spec_order():
    assert len(COS_SUBSCRIPTIONS) == 29
    assert COS_SUBSCRIPTIONS[21][0] is None


def test_cos_subscriptions_previously_disabled_dependent_channels_now_enabled():
    # These channels back library functionality and used to be written as
    # disabled unconditionally on every connect - see PR description.
    for attribute in (
        Attribute.COS_SERVICE_REMINDERS_STATUS,  # spec J.18
        Attribute.COS_ALERTS_STATUS,  # spec J.19
        Attribute.COS_ALERTS_SETTINGS,  # spec J.19
        Attribute.COS_OVER_THE_AIR_ODT_UPDATE_TIMEOUT,  # spec J.15
    ):
        assert DEFAULT_COS_SUBSCRIPTIONS[attribute] == 1


def test_cos_subscriptions_enable_heat_blast():
    # SCHEDULING 5 is mapped, so a COS for it decodes to `Attribute.HEAT_BLAST`
    # and keeps consumers current without polling.
    assert DEFAULT_COS_SUBSCRIPTIONS[Attribute.COS_HEAT_BLAST] == 1


def test_cos_subscriptions_keep_every_channel_0_9_1_requested():
    for attribute in (
        Attribute.COS_INSTALLER_THERMOSTAT_SETTINGS,  # only source of SETUP 1
        Attribute.COS_THERMOSTAT_SETPOINT_AND_MODE_SETTINGS,
        Attribute.COS_DEHUMIDIFICATION_SETPOINT,
        Attribute.COS_HUMIDIFICATION_SETPOINT,
        Attribute.COS_FRESH_AIR_SETTING,
        Attribute.COS_AIR_CLEANING_SETTINGS,
        Attribute.COS_THERMOSTAT_IAQ_AVAILABLE,
        Attribute.COS_AWAY_SETTINGS,
        Attribute.COS_SCHEDULE_HOLD,
        Attribute.COS_THERMOSTAT_LOCATION_AND_NAME,
        Attribute.COS_CONTROLLING_SENSOR_VALUES,
        Attribute.COS_THERMOSTAT_STATUS,
        Attribute.COS_IAQ_STATUS,
        Attribute.COS_MODEL_AND_REVISION,  # only source of IDENTIFICATION 1
    ):
        assert DEFAULT_COS_SUBSCRIPTIONS[attribute] == 1


async def test_protocol_read_mac_address(protocol: _AprilaireClientProtocol):
    await protocol.read_mac_address()

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.READ_REQUEST,
            FunctionalDomain.IDENTIFICATION,
            2,
        ),
    )


async def test_protocol_read_thermostat_name(protocol: _AprilaireClientProtocol):
    await protocol.read_thermostat_name()

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.READ_REQUEST,
            FunctionalDomain.IDENTIFICATION,
            5,
        ),
    )


def test_protocol_empty_packet_queue(protocol: _AprilaireClientProtocol):
    protocol.packet_queue.put_nowait({})
    protocol.packet_queue.put_nowait({})

    assert protocol.packet_queue.qsize() == 2

    protocol._empty_packet_queue()

    assert protocol.packet_queue.qsize() == 0


def test_protocol_empty_packet_queue_error(protocol: _AprilaireClientProtocol):
    protocol.packet_queue.get_nowait = Mock(side_effect=Exception)

    protocol.packet_queue.put_nowait({})
    protocol.packet_queue.put_nowait({})

    assert protocol.packet_queue.qsize() == 2

    protocol._empty_packet_queue()

    assert protocol.packet_queue.qsize() == 2


def test_client_create_protocol(client: AprilaireClient):
    protocol = client.create_protocol()

    assert isinstance(protocol, _AprilaireClientProtocol)


async def test_client_data_received(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    functional_domain = FunctionalDomain.CONTROL
    attribute = 1
    data = {"testKey": "testValue"}

    loop = asyncio.get_event_loop()
    future = loop.create_future()

    future_key = (functional_domain, attribute)

    # No expected sequence recorded - falls back to matching by
    # (functional_domain, attribute) alone, same as before sequence
    # tracking existed.
    client.futures.setdefault(future_key, []).append((future, None))

    await client.data_received(functional_domain, attribute, data)

    assert client.data_received_callback.call_count == 1
    assert client.data_received_callback.call_args[0][0] == data

    assert future.result() == data
    assert client.futures == {}


async def test_client_data_received_empty(client: AprilaireClient):
    await client.data_received(None, None, None)


async def test_client_data_received_state_error(client: AprilaireClient):
    functional_domain = FunctionalDomain.CONTROL
    attribute = 1

    loop = asyncio.get_event_loop()
    future = loop.create_future()

    future_key = (functional_domain, attribute)

    client.futures.setdefault(future_key, []).append((future, None))

    future.set_result({})

    await client.data_received(functional_domain, attribute, {})


def test_client_state_changed(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    client.connected = True
    client.stopped = True
    client.reconnecting = True

    client.state_changed()

    assert client.data_received_callback.call_count == 1
    assert client.data_received_callback.call_args[0][0] == {
        Attribute.CONNECTED: True,
        Attribute.STOPPED: True,
        Attribute.RECONNECTING: True,
    }


async def test_client_read_sensors(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.read_sensors()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.SENSORS, 2)
    )


async def test_client_read_sensor_values(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.read_sensor_values()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.SENSORS, 1)
    )


async def test_client_read_written_outdoor_temperature(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.read_written_outdoor_temperature()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.SENSORS, 4)
    )


async def test_client_read_control(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.read_control()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 1)
    )


async def test_client_read_scheduling(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.read_scheduling()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.SCHEDULING, 4)
    )


async def test_client_update_mode(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.update_mode(1)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.CONTROL,
            1,
            data={
                Attribute.MODE: 1,
                Attribute.FAN_MODE: 0,
                Attribute.HEAT_SETPOINT: 0,
                Attribute.COOL_SETPOINT: 0,
            },
        ),
    )


async def test_client_update_fan_mode(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.update_fan_mode(1)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.CONTROL,
            1,
            data={
                Attribute.MODE: 0,
                Attribute.FAN_MODE: 1,
                Attribute.HEAT_SETPOINT: 0,
                Attribute.COOL_SETPOINT: 0,
            },
        ),
    )


async def test_client_update_setpoint(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.update_setpoint(10, 20)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.CONTROL,
            1,
            data={
                Attribute.MODE: 0,
                Attribute.FAN_MODE: 0,
                Attribute.HEAT_SETPOINT: 20,
                Attribute.COOL_SETPOINT: 10,
            },
        ),
    )


async def test_client_set_hold(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.set_hold(1)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.SCHEDULING,
            4,
            data={
                Attribute.HOLD: 1,
            },
        ),
    )


async def test_client_set_heat_blast(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.set_heat_blast(True)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.SCHEDULING,
            5,
            data={Attribute.HEAT_BLAST: 1},
        ),
    )


async def test_client_set_dehumidification_setpoint(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.set_dehumidification_setpoint(50)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.CONTROL,
            3,
            data={
                Attribute.DEHUMIDIFICATION_SETPOINT: 50,
            },
        ),
    )


async def test_client_set_humidification_setpoint(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.set_humidification_setpoint(50)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.CONTROL,
            4,
            data={
                Attribute.HUMIDIFICATION_SETPOINT: 50,
            },
        ),
    )


async def test_client_set_fresh_air(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.set_fresh_air(1, 3)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.CONTROL,
            5,
            data={
                Attribute.FRESH_AIR_MODE: 1,
                Attribute.FRESH_AIR_EVENT: 3,
            },
        ),
    )


async def test_client_set_air_cleaning(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.set_air_cleaning(1, 3)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.CONTROL,
            6,
            data={
                Attribute.AIR_CLEANING_MODE: 1,
                Attribute.AIR_CLEANING_EVENT: 3,
            },
        ),
    )


async def test_client_sync(client: AprilaireClient, protocol: _AprilaireClientProtocol):
    await client.sync()

    packet = protocol.packet_queue.get_nowait()
    assert packet.raw_data == [1]


def _cos_read_timeout() -> ResponseTimeoutError:
    """The timeout `configure_cos`'s read raises when the thermostat doesn't
    answer, which is what sends it down the write-unconditionally path."""
    return ResponseTimeoutError(
        FunctionalDomain.STATUS, 1, COS_SUBSCRIPTIONS_READ_TIMEOUT
    )


async def test_client_configure_cos_reads_before_writing(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    client.wait_for_response = AsyncMock(side_effect=_cos_read_timeout())

    await client.configure_cos()

    queue_items = list(protocol.packet_queue._queue)

    assert len(queue_items) == 2

    assert queue_items[0].action == Action.READ_REQUEST
    assert queue_items[0].functional_domain == FunctionalDomain.STATUS
    assert queue_items[0].attribute == 1

    assert queue_items[1].action == Action.WRITE
    assert queue_items[1].functional_domain == FunctionalDomain.STATUS
    assert queue_items[1].attribute == 1
    assert queue_items[1].raw_data == _expected_cos_raw_data()

    # The wait must be correlated to the read's own sequence number, so an
    # unsolicited STATUS/1 COS can't be mistaken for its response.
    client.wait_for_response.assert_called_once_with(
        FunctionalDomain.STATUS,
        1,
        COS_SUBSCRIPTIONS_READ_TIMEOUT,
        sequence=queue_items[0].sequence,
    )


async def test_client_configure_cos_skips_write_when_matching(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    # The thermostat already reports exactly the desired mask (e.g. it's
    # still at its factory default, per spec 7.1's "Default settings are in
    # bold") - no write should be issued.
    client.wait_for_response = AsyncMock(return_value=dict(DEFAULT_COS_SUBSCRIPTIONS))

    await client.configure_cos()

    queue_items = list(protocol.packet_queue._queue)

    assert len(queue_items) == 1
    assert queue_items[0].action == Action.READ_REQUEST


async def test_client_configure_cos_writes_when_mismatched(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    current = dict(DEFAULT_COS_SUBSCRIPTIONS)
    current[Attribute.COS_DEHUMIDIFICATION_SETPOINT] = 0

    client.wait_for_response = AsyncMock(return_value=current)

    await client.configure_cos()

    queue_items = list(protocol.packet_queue._queue)

    assert len(queue_items) == 2

    write_packet = queue_items[1]

    assert write_packet.action == Action.WRITE
    assert len(write_packet.raw_data) == 29
    assert write_packet.raw_data == _expected_cos_raw_data()


async def test_client_configure_cos_reserved_byte_never_forced(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    # The real parser (packet.py) drops the Reserved byte 21 entirely, so a
    # read response never carries a key for it - that must not be treated
    # as a mismatch that triggers a write.
    current = dict(DEFAULT_COS_SUBSCRIPTIONS)

    assert None not in current

    client.wait_for_response = AsyncMock(return_value=current)

    await client.configure_cos()

    queue_items = list(protocol.packet_queue._queue)

    assert len(queue_items) == 1


async def test_client_configure_cos_overrides(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    client.wait_for_response = AsyncMock(side_effect=_cos_read_timeout())

    await client.configure_cos(overrides={Attribute.COS_DEHUMIDIFICATION_SETPOINT: 0})

    queue_items = list(protocol.packet_queue._queue)

    assert queue_items[1].raw_data == _expected_cos_raw_data(
        {Attribute.COS_DEHUMIDIFICATION_SETPOINT: 0}
    )


async def test_client_configure_cos_overrides_ignore_unmapped_attributes(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    # An override for something outside the COS mask (or the Reserved byte,
    # which has no Attribute) is silently ignored rather than raising.
    client.wait_for_response = AsyncMock(side_effect=_cos_read_timeout())

    await client.configure_cos(overrides={Attribute.MODE: 5})

    queue_items = list(protocol.packet_queue._queue)

    assert queue_items[1].raw_data == _expected_cos_raw_data()


async def test_client_read_cos_subscriptions(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.read_cos_subscriptions()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.STATUS, 1)
    )


async def test_client_read_cos_subscriptions_and_wait(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    client.wait_for_response = AsyncMock(return_value={Attribute.COS_IAQ_STATUS: 1})

    result = await client.read_cos_subscriptions_and_wait(1)

    queue_items = list(protocol.packet_queue._queue)

    assert result == {Attribute.COS_IAQ_STATUS: 1}
    client.wait_for_response.assert_called_once_with(
        FunctionalDomain.STATUS, 1, 1, sequence=queue_items[0].sequence
    )


async def test_client_create_protocol_wires_connection_made(client: AprilaireClient):
    # The protocol only knows how to send and receive packets; which
    # requests a fresh connection should make is the client's business.
    client.connection_made = AsyncMock()
    client.protocol = client.create_protocol()

    await client.protocol.connected_action()

    client.connection_made.assert_awaited_once()


async def test_client_connection_made_updates_status(client: AprilaireClient):
    client._update_status = AsyncMock()

    await client.connection_made()

    assert client._update_status.call_count == 1


def test_client_connected_attribute_not_shadowed_by_a_method(
    client: AprilaireClient,
):
    # `SocketClient.__init__` sets `self.connected` as a bool, so the
    # connect hook must not be named `connected` - it would be shadowed on
    # every instance and, being falsy, silently skipped by the protocol's
    # `if self.connected_action:` check.
    assert client.connected is False
    assert callable(client.connection_made)


async def test_client_update_status(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    client.wait_for_response = AsyncMock(side_effect=_cos_read_timeout())

    sleep_mock = AsyncMock()

    with patch("asyncio.sleep", new=sleep_mock):
        await client._update_status()

    # mac_address, thermostat_status, iaq_status, control,
    # thermostat_iaq_available, sensors, sensor_values,
    # written_outdoor_temperature, thermostat_name, scheduling,
    # configure_cos (a read, then a write because the read timed out,
    # leaving the current mask unknown), dehumidification_setpoint,
    # humidification_setpoint,
    # sync.
    assert protocol.packet_queue.qsize() == 15
    assert sleep_mock.call_count == 1


async def test_client_read_mac_address(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.read_mac_address()

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.READ_REQUEST,
            FunctionalDomain.IDENTIFICATION,
            2,
        ),
    )


async def test_client_read_thermostat_name(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.read_thermostat_name()

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.READ_REQUEST,
            FunctionalDomain.IDENTIFICATION,
            5,
        ),
    )


async def test_client_set_written_outdoor_temperature_value(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.set_written_outdoor_temperature_value(10)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.SENSORS,
            4,
            data={Attribute.OUTDOOR_SENSOR_STATUS: 0, Attribute.OUTDOOR_SENSOR: 10},
        ),
    )

    # The write is followed by a read, so a caller learns what the
    # thermostat actually stored rather than assuming the write took.
    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.SENSORS, 4)
    )


async def test_client_set_written_outdoor_temperature_value_half_degree(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    """A half degree must reach the packet intact. Rounding belongs to
    `Packet._encode_temperature`, so this setter must not quantize on its
    own - doing so is what would make it disagree with `update_setpoint`
    about a value like 21.3."""

    await client.set_written_outdoor_temperature_value(21.5)

    assertPacketQueueContains(
        protocol,
        Packet(
            Action.WRITE,
            FunctionalDomain.SENSORS,
            4,
            data={Attribute.OUTDOOR_SENSOR_STATUS: 0, Attribute.OUTDOOR_SENSOR: 21.5},
        ),
    )


async def test_client_read_thermostat_iaq_available(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.read_thermostat_iaq_available()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 7)
    )


async def test_client_read_thermostat_status(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.read_thermostat_status()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.STATUS, 6)
    )


async def test_client_read_iaq_status(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await client.read_iaq_status()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.STATUS, 7)
    )


@pytest.mark.parametrize(
    "method_name,functional_domain,attribute,expected_packet",
    [
        (
            "read_sensors_and_wait",
            FunctionalDomain.SENSORS,
            2,
            Packet(Action.READ_REQUEST, FunctionalDomain.SENSORS, 2),
        ),
        (
            "read_sensor_values_and_wait",
            FunctionalDomain.SENSORS,
            1,
            Packet(Action.READ_REQUEST, FunctionalDomain.SENSORS, 1),
        ),
        (
            "read_written_outdoor_temperature_and_wait",
            FunctionalDomain.SENSORS,
            4,
            Packet(Action.READ_REQUEST, FunctionalDomain.SENSORS, 4),
        ),
        (
            "read_control_and_wait",
            FunctionalDomain.CONTROL,
            1,
            Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 1),
        ),
        (
            "read_scheduling_and_wait",
            FunctionalDomain.SCHEDULING,
            4,
            Packet(Action.READ_REQUEST, FunctionalDomain.SCHEDULING, 4),
        ),
        (
            "read_mac_address_and_wait",
            FunctionalDomain.IDENTIFICATION,
            2,
            Packet(Action.READ_REQUEST, FunctionalDomain.IDENTIFICATION, 2),
        ),
        (
            "read_thermostat_name_and_wait",
            FunctionalDomain.IDENTIFICATION,
            5,
            Packet(Action.READ_REQUEST, FunctionalDomain.IDENTIFICATION, 5),
        ),
        (
            "read_thermostat_iaq_available_and_wait",
            FunctionalDomain.CONTROL,
            7,
            Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 7),
        ),
        (
            "read_thermostat_status_and_wait",
            FunctionalDomain.STATUS,
            6,
            Packet(Action.READ_REQUEST, FunctionalDomain.STATUS, 6),
        ),
        (
            "read_iaq_status_and_wait",
            FunctionalDomain.STATUS,
            7,
            Packet(Action.READ_REQUEST, FunctionalDomain.STATUS, 7),
        ),
        (
            "read_zone_system_settings_and_wait",
            FunctionalDomain.SETUP,
            10,
            Packet(Action.READ_REQUEST, FunctionalDomain.SETUP, 10),
        ),
        (
            "read_heat_blast_and_wait",
            FunctionalDomain.SCHEDULING,
            5,
            Packet(Action.READ_REQUEST, FunctionalDomain.SCHEDULING, 5),
        ),
    ],
)
async def test_client_read_and_wait_sends_request_and_waits_on_its_own_sequence(
    client: AprilaireClient,
    protocol: _AprilaireClientProtocol,
    method_name: str,
    functional_domain: FunctionalDomain,
    attribute: int,
    expected_packet: Packet,
):
    """Each `read_*_and_wait` method must send its request, then wait pinned
    to the exact sequence number that specific send used."""

    wait_for_response_mock = AsyncMock(return_value={"result": "ok"})
    client.wait_for_response = wait_for_response_mock

    result = await getattr(client, method_name)(5)

    assertPacketQueueContains(protocol, expected_packet)

    # First (and only) send from this fixture's fresh protocol, so it used
    # sequence 1 (`_get_sequence` starts at 0 and pre-increments).
    wait_for_response_mock.assert_called_once_with(
        functional_domain, attribute, 5, sequence=1
    )
    assert result == {"result": "ok"}


async def test_client_read_schedule_day_and_wait_sends_the_day(
    client: AprilaireClient,
    protocol: _AprilaireClientProtocol,
):
    """`read_schedule_day_and_wait` must send the day with its request, then
    wait pinned to that request's sequence number."""

    wait_for_response_mock = AsyncMock(return_value={"result": "ok"})
    client.wait_for_response = wait_for_response_mock

    result = await client.read_schedule_day_and_wait(2, 5)

    sent = protocol.packet_queue.get_nowait()
    assert sent.serialize()[4:-1] == bytes([2, 3, 3, 2])

    wait_for_response_mock.assert_called_once_with(
        FunctionalDomain.SCHEDULING, 3, 5, sequence=1
    )
    assert result == {"result": "ok"}


async def test_client_read_mac_address_and_wait_pins_to_its_own_sequence(
    client: AprilaireClient,
):
    """Regression test for the actual race: a second, unrelated call to
    read_mac_address() landing between this call's send and its wait (e.g.
    from a concurrent task) must not change which sequence this wait ends
    up pinned to - it must stay pinned to the sequence its own send
    returned, not whatever the most recent send happened to be."""

    real_read_mac_address = client.read_mac_address
    interleaved_sequence = None

    async def read_mac_address_then_interleave():
        nonlocal interleaved_sequence
        sequence = await real_read_mac_address()
        # Simulates a second, concurrent caller sending the same request
        # before this call gets to wait on its own.
        interleaved_sequence = await real_read_mac_address()
        return sequence

    client.read_mac_address = read_mac_address_then_interleave

    wait_for_response_mock = AsyncMock(return_value={"result": "ok"})
    client.wait_for_response = wait_for_response_mock

    await client.read_mac_address_and_wait(5)

    # The interleaved call really did get a different sequence...
    assert interleaved_sequence == 2
    # ...but this call's wait is still pinned to its own (the first) one.
    wait_for_response_mock.assert_called_once_with(
        FunctionalDomain.IDENTIFICATION, 2, 5, sequence=1
    )


async def test_client_wait_for_response_success(client: AprilaireClient):
    wait_for_mock = AsyncMock(return_value=True)

    with patch("asyncio.wait_for", new=wait_for_mock):
        wait_for_response_result = await client.wait_for_response(
            FunctionalDomain.CONTROL, 1, 1
        )

    assert wait_for_response_result


async def test_client_wait_for_response_timeout(client: AprilaireClient):
    """A wait that times out raises `ResponseTimeoutError` rather than
    returning `None`: a caller that forgets to check a return value would
    otherwise carry on as though the missing response were data."""

    wait_for_mock = AsyncMock(side_effect=TimeoutError)

    with patch("asyncio.wait_for", new=wait_for_mock):
        with pytest.raises(ResponseTimeoutError) as exc_info:
            await client.wait_for_response(FunctionalDomain.CONTROL, 1, 1)

    # The error carries what timed out, so a caller (or a log line) doesn't
    # have to reconstruct it from the call site.
    assert exc_info.value.functional_domain == FunctionalDomain.CONTROL
    assert exc_info.value.attribute == 1
    assert exc_info.value.timeout == 1


def test_response_timeout_error_hierarchy():
    """Both failure modes share a base, so a caller that only needs to know
    no data arrived can catch one type, while a caller that cares whether
    retrying is worthwhile can still tell them apart."""

    timeout_error = ResponseTimeoutError(FunctionalDomain.CONTROL, 1, 5)
    nack_error = NackError(NackStatus.VALUE_OUT_OF_RANGE, 0x10)

    assert isinstance(timeout_error, AprilaireResponseError)
    assert isinstance(nack_error, AprilaireResponseError)

    assert not isinstance(timeout_error, NackError)
    assert not isinstance(nack_error, ResponseTimeoutError)

    # Not a `TimeoutError`, and so not an `OSError` - see the class docstring.
    assert not isinstance(timeout_error, TimeoutError)

    assert "CONTROL" in str(timeout_error)
    assert "5" in str(timeout_error)


# --- Regression tests for the sequence-correlation defects described in
# spec section F notes 2-3 and section H.4: responses (including COS) are
# now correlated back to the specific request that caused them via
# sequence number, rather than only by (functional_domain, attribute). See
# `AprilaireClient.data_received` and `wait_for_response`.


async def test_client_wait_for_response_explicit_sequence_pins_wait(
    client: AprilaireClient,
):
    """An explicit `sequence` argument pins the wait to that exact sequence
    number - this is what lets `read_mac_address_and_wait` and its
    siblings correlate a wait back to the specific request their own send
    just made, rather than to any response for the same
    (functional_domain, attribute)."""

    captured_entries = []

    async def fake_wait_for(future, timeout):
        captured_entries.extend(client.futures[(FunctionalDomain.CONTROL, 1)])
        return "unused"

    with patch("asyncio.wait_for", new=fake_wait_for):
        result = await client.wait_for_response(
            FunctionalDomain.CONTROL, 1, 1, sequence=42
        )

    assert result == "unused"
    assert captured_entries == [(captured_entries[0][0], 42)]


async def test_client_wait_for_response_default_sequence_is_unpinned(
    client: AprilaireClient,
):
    """Omitting `sequence` (the default) resolves on the next response for
    this (functional_domain, attribute) regardless of which request caused
    it, including an unsolicited COS - the caller is explicitly asking to
    observe the key, not correlate a specific request's answer."""

    captured_entries = []

    async def fake_wait_for(future, timeout):
        captured_entries.extend(client.futures[(FunctionalDomain.CONTROL, 1)])
        return "unused"

    with patch("asyncio.wait_for", new=fake_wait_for):
        await client.wait_for_response(FunctionalDomain.CONTROL, 1, 1)

    assert captured_entries == [(captured_entries[0][0], None)]


async def test_client_data_received_unsolicited_cos_does_not_resolve_pending_read(
    client: AprilaireClient,
):
    """Failure mode 1: an unsolicited COS carrying a different sequence
    number than the read request must NOT resolve that read's future, even
    though it shares the same (functional_domain, attribute) - see spec
    section H.4 ("COS Actions are asynchronous events, a COS transaction
    may happen in parallel with a Write, Read request action happening in
    the other direction")."""

    functional_domain = FunctionalDomain.CONTROL
    attribute = 3  # Dehumidification setpoint

    future = asyncio.get_event_loop().create_future()

    future_key = (functional_domain, attribute)
    request_sequence = 5

    client.futures[future_key] = [(future, request_sequence)]

    # An unsolicited COS carrying the pre-write value, with a sequence
    # number that belongs to the thermostat (spec section F note 1: device
    # sequence numbers are 128-255) rather than to our request.
    stale_cos_data = {Attribute.DEHUMIDIFICATION_SETPOINT: 40}
    await client.data_received(functional_domain, attribute, stale_cos_data, 200)

    assert not future.done()
    assert client.futures[future_key] == [(future, request_sequence)]

    # The actual Read Response, carrying the same sequence number as the
    # request (spec section F note 2), does resolve it.
    fresh_data = {Attribute.DEHUMIDIFICATION_SETPOINT: 50}
    await client.data_received(
        functional_domain, attribute, fresh_data, request_sequence
    )

    assert future.done()
    assert future.result() == fresh_data
    assert client.futures == {}


async def test_client_data_received_concurrent_duplicate_requests_resolved_independently(
    client: AprilaireClient,
):
    """Failure mode 2: two concurrent waiters on the same
    (functional_domain, attribute), pinned to different request sequence
    numbers, must each only be resolved by the response matching their own
    sequence number - not both by whichever response arrives first."""

    functional_domain = FunctionalDomain.CONTROL
    attribute = 3

    first_future = asyncio.get_event_loop().create_future()
    second_future = asyncio.get_event_loop().create_future()

    future_key = (functional_domain, attribute)
    client.futures[future_key] = [(first_future, 5), (second_future, 6)]

    await client.data_received(functional_domain, attribute, {"value": 60}, 6)

    assert second_future.done()
    assert second_future.result() == {"value": 60}
    assert not first_future.done()
    assert client.futures[future_key] == [(first_future, 5)]

    await client.data_received(functional_domain, attribute, {"value": 55}, 5)

    assert first_future.done()
    assert first_future.result() == {"value": 55}
    assert client.futures == {}


async def test_client_wait_for_response_cleanup_survives_already_removed_entry(
    client: AprilaireClient,
):
    """When a response resolves one of several concurrent waiters on the
    same key, `data_received` replaces `self.futures[future_key]` with a
    new list containing only the still-unresolved entries. The resolved
    waiter's own `finally` cleanup then finds its entry missing from that
    (different) list object - `list.remove` raising ValueError there must
    be swallowed, not propagated."""

    functional_domain = FunctionalDomain.CONTROL
    attribute = 3
    future_key = (functional_domain, attribute)

    first_task = asyncio.ensure_future(
        client.wait_for_response(functional_domain, attribute, 1, sequence=5)
    )
    await asyncio.sleep(0)  # let it register its (future, 5) entry

    second_task = asyncio.ensure_future(
        client.wait_for_response(functional_domain, attribute, 1, sequence=6)
    )
    await asyncio.sleep(0)  # let it register its (future, 6) entry

    # Resolves only the second waiter; futures[future_key] is rebuilt as a
    # new list containing just the first (still-pending) entry.
    await client.data_received(functional_domain, attribute, {"value": 60}, 6)

    # The second waiter's finally block must not raise even though its own
    # entry is no longer in the list it finds at futures[future_key], and
    # the still-pending first entry must be untouched.
    assert await second_task == {"value": 60}
    assert len(client.futures[future_key]) == 1
    assert client.futures[future_key][0][1] == 5

    first_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_task


async def test_client_wait_for_response_timeout_removes_future(
    client: AprilaireClient,
):
    """Failure mode 4: a timed-out wait must not leave a stale entry behind
    in `self.futures` - `asyncio.wait_for` cancels the future, but nothing
    previously removed the corresponding list entry."""

    with pytest.raises(ResponseTimeoutError):
        await client.wait_for_response(FunctionalDomain.CONTROL, 1, 0.01)

    assert client.futures == {}


async def test_client_wait_for_response_timeout_removes_only_its_own_entry(
    client: AprilaireClient,
):
    """The leak fix must remove only the timed-out entry, leaving sibling
    waiters on the same key (and other keys) untouched."""

    sibling_future = asyncio.get_event_loop().create_future()
    future_key = (FunctionalDomain.CONTROL, 1)
    client.futures[future_key] = [(sibling_future, None)]

    with pytest.raises(ResponseTimeoutError):
        await client.wait_for_response(FunctionalDomain.CONTROL, 1, 0.01)

    assert client.futures == {future_key: [(sibling_future, None)]}


async def test_client_reconnect_with_delay(client: AprilaireClient):
    reconnect_mock = AsyncMock()

    with patch("pyaprilaire.socket_client.SocketClient._reconnect", new=reconnect_mock):
        await client._reconnect_with_delay()

        assert reconnect_mock.call_count == 1
        assert reconnect_mock.call_args[0][0] == client.retry_connection_interval


async def test_client_protocol_talks_to_client_only_while_current(
    client: AprilaireClient,
):
    client.stopped = False
    current = client.create_protocol()
    stale = client.create_protocol()
    client.protocol = current
    client.data_received = AsyncMock()
    client.connection_made = AsyncMock()
    client._reconnect_with_delay = AsyncMock()

    for protocol in (stale, current):
        await protocol.data_received_callback(
            FunctionalDomain.NONE, 0, {Attribute.AVAILABLE: False}, None
        )
        await protocol.connected_action()
        await protocol.reconnect_action()

    client.data_received.assert_awaited_once()
    client.connection_made.assert_awaited_once()
    client._reconnect_with_delay.assert_awaited_once()


async def test_client_protocol_does_not_reconnect_after_stop(
    client: AprilaireClient,
):
    client.protocol = client.create_protocol()
    client.stopped = True
    client._reconnect_with_delay = AsyncMock()

    await client.protocol.reconnect_action()

    client._reconnect_with_delay.assert_not_awaited()


async def test_test_connection(client: AprilaireClient):
    reconnect_once_mock = AsyncMock()

    client.read_mac_address_and_wait = AsyncMock(
        return_value={Attribute.MAC_ADDRESS: "1:2:3:4:5:6"}
    )

    with patch(
        "pyaprilaire.socket_client.SocketClient._reconnect_once",
        new=reconnect_once_mock,
    ):
        await client.test_connection()

        assert reconnect_once_mock.call_count == 1
        assert client.read_mac_address_and_wait.call_args == call(5)


async def test_test_connection_stops_listening_on_timeout(client: AprilaireClient):
    """The single connection slot must also be released when the thermostat
    accepts the connection but never answers the identification read -
    `wait_for_response` raises `ResponseTimeoutError` there, and (like the
    NACK case below) it must reach the caller with the connection closed."""

    reconnect_once_mock = AsyncMock()
    timeout_error = ResponseTimeoutError(FunctionalDomain.IDENTIFICATION, 2, 5)

    client.read_mac_address = AsyncMock()
    client.wait_for_response = AsyncMock(side_effect=timeout_error)
    client.stop_listen = Mock()

    with patch(
        "pyaprilaire.socket_client.SocketClient._reconnect_once",
        new=reconnect_once_mock,
    ):
        with pytest.raises(ResponseTimeoutError) as exc_info:
            await client.test_connection()

    assert exc_info.value is timeout_error
    assert client.stop_listen.call_count == 1


async def test_test_connection_stops_listening_on_nack_error(client: AprilaireClient):
    """The device only accepts one home-automation connection at a time (see
    the README), so `test_connection` must not leak the connection when the
    identification read is terminally NACKed: `stop_listen()` must still run
    even though `wait_for_response` now raises `NackError` instead of
    returning, and that error must still reach the caller."""

    reconnect_once_mock = AsyncMock()
    nack_error = NackError(NackStatus.VALUE_OUT_OF_RANGE, 0x10)

    client.read_mac_address = AsyncMock()
    client.wait_for_response = AsyncMock(side_effect=nack_error)
    client.stop_listen = Mock()

    with patch(
        "pyaprilaire.socket_client.SocketClient._reconnect_once",
        new=reconnect_once_mock,
    ):
        with pytest.raises(NackError) as exc_info:
            await client.test_connection()

    assert exc_info.value is nack_error
    assert client.stop_listen.call_count == 1


# --- Regression/coverage tests for the spec section H.5 NACK status table
# and retry policy: a NACK is no longer just a log line - its status code is
# decoded (`NackStatus`), the three retryable codes are retried per the
# spec's "Action in Case of NACK" column (reusing the original request's
# sequence number, per section F note 3), and a terminal NACK fails the
# pending `wait_for_response` future promptly via `NackError` instead of
# leaving the caller to wait out its timeout. See
# `_AprilaireClientProtocol._handle_nack` / `_retry_packet` and
# `AprilaireClient.data_received` / `wait_for_response`.


def _nack_frame(sequence: int, status: int) -> bytes:
    """Build a CRC-valid NACK frame carrying `status` at the position spec
    section G calls FUNCTIONAL DOMAIN / STATUS CODE, and `sequence` in the
    frame header (spec section F notes 2-3)."""
    frame = [1, sequence, 0, 2, 6, status]
    frame.append(Packet._generate_crc(frame))
    return bytes(frame)


@pytest.mark.parametrize(
    "status",
    [
        NackStatus.GENERIC_ERROR,
        NackStatus.BUFFER_FULL_OR_DEVICE_BUSY,
        NackStatus.TIMED_OUT_WAITING_FOR_RESPONSE,
    ],
)
async def test_protocol_nack_retryable_status_retries_exactly_twice_then_stops(
    protocol: _AprilaireClientProtocol, status: NackStatus
):
    """Spec section H.5: these three status codes are retried "2 additional
    times ... and then clear[ed] from the queue" - a third NACK for the same
    request must stop retrying and drop the in-flight record."""

    protocol._retry_packet = AsyncMock()

    original_packet = Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 1)
    await protocol._send_packet(original_packet)
    sequence = original_packet.sequence

    protocol.data_received(_nack_frame(sequence, int(status)))
    assert protocol._retry_packet.call_count == 1
    assert protocol._retry_packet.call_args[0][0] is original_packet
    assert protocol._in_flight_requests[sequence] == (original_packet, 1, False)

    protocol.data_received(_nack_frame(sequence, int(status)))
    assert protocol._retry_packet.call_count == 2
    assert protocol._in_flight_requests[sequence] == (original_packet, 2, False)

    # Third NACK: the retry budget (2 additional attempts) is exhausted, so
    # no further retry is scheduled and the record is cleared.
    protocol.data_received(_nack_frame(sequence, int(status)))
    assert protocol._retry_packet.call_count == 2
    assert sequence not in protocol._in_flight_requests


@pytest.mark.parametrize(
    "status",
    [
        NackStatus.UNKNOWN_ATTRIBUTE,
        NackStatus.WRITES_NOT_ACCEPTED_IN_CURRENT_APPLICATION_MODE,
        NackStatus.VALUE_OUT_OF_RANGE,
    ],
)
async def test_protocol_nack_terminal_status_does_not_retry(
    protocol: _AprilaireClientProtocol, status: NackStatus
):
    """Spec section H.5: every status code other than the three retryable
    ones has an action of just "Clear the transaction from the queue" - no
    retry at all, not even once."""

    protocol._retry_packet = AsyncMock()

    original_packet = Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 1)
    await protocol._send_packet(original_packet)
    sequence = original_packet.sequence

    protocol.data_received(_nack_frame(sequence, int(status)))

    assert protocol._retry_packet.call_count == 0
    assert sequence not in protocol._in_flight_requests


async def test_protocol_nack_unknown_status_treated_as_terminal(
    protocol: _AprilaireClientProtocol,
):
    """A status code this client doesn't recognize (not defined in
    `NackStatus`) must not be assumed retryable - only the three codes spec
    section H.5 explicitly calls out are retried."""

    protocol._retry_packet = AsyncMock()

    original_packet = Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 1)
    await protocol._send_packet(original_packet)
    sequence = original_packet.sequence

    # 0x0D is not one of spec section H.5's defined status codes.
    protocol.data_received(_nack_frame(sequence, 0x0D))

    assert protocol._retry_packet.call_count == 0
    assert sequence not in protocol._in_flight_requests


async def test_protocol_retry_packet_reuses_sequence_and_delay_in_range(
    protocol: _AprilaireClientProtocol,
):
    """Spec section F note 3: "Retries of a packet will use the same
    sequence number as the initial packet" - `_retry_packet` must re-queue
    the exact same packet object (so its `.sequence` is untouched) rather
    than allocating a new one, after spec section H.5's "0.5 to 1 second
    delay between retries"."""

    sleep_mock = AsyncMock()
    protocol.packet_queue.put = AsyncMock()

    packet = Packet(Action.WRITE, FunctionalDomain.CONTROL, 1, sequence=42)

    with patch("asyncio.sleep", new=sleep_mock):
        await protocol._retry_packet(packet)

    assert sleep_mock.call_count == 1
    (delay,) = sleep_mock.call_args[0]
    assert 0.5 <= delay <= 1.0

    protocol.packet_queue.put.assert_awaited_once_with(packet)
    assert packet.sequence == 42


async def test_protocol_nack_in_flight_record_cleared_on_success(
    protocol: _AprilaireClientProtocol,
):
    """A genuine (non-NACK) response for a sequence number must clear that
    sequence's in-flight record - otherwise a late, spurious NACK reusing
    the same sequence number (after it wraps around) could be mistaken for
    belonging to the completed request."""

    original_packet = Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 1)
    await protocol._send_packet(original_packet)
    sequence = original_packet.sequence

    assert sequence in protocol._in_flight_requests

    # A Control/1 Read Response, carrying the same sequence as the request.
    frame = [1, sequence, 0, 7, 3, 2, 1, 1, 2, 10, 20]
    frame.append(Packet._generate_crc(frame))
    protocol.data_received(bytes(frame))

    assert sequence not in protocol._in_flight_requests


async def test_protocol_in_flight_requests_bounded_by_sequence_wraparound(
    protocol: _AprilaireClientProtocol,
):
    """`_in_flight_requests` must not grow without bound: since sequence
    numbers cycle through 0-127 (`_get_sequence`), sending a new request
    eventually overwrites whatever was previously recorded for that
    sequence number, capping the dict at 128 entries regardless of how many
    requests are sent."""

    for _ in range(300):
        await protocol._send_packet(
            Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 1)
        )

    size_after_wraparound = len(protocol._in_flight_requests)
    assert size_after_wraparound <= 128

    for _ in range(50):
        await protocol._send_packet(
            Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 1)
        )

    assert len(protocol._in_flight_requests) == size_after_wraparound


async def test_protocol_nack_terminal_invokes_callback_with_nack_error(
    protocol: _AprilaireClientProtocol,
):
    """A terminal NACK must report a `NackError` back through
    `data_received_callback`, carrying the (functional_domain, attribute,
    sequence) of the request it failed, so `AprilaireClient.data_received`
    can fail the matching `wait_for_response` future."""

    original_packet = Packet(
        Action.WRITE,
        FunctionalDomain.CONTROL,
        1,
        data={
            Attribute.MODE: 0,
            Attribute.FAN_MODE: 0,
            Attribute.HEAT_SETPOINT: 70,
            Attribute.COOL_SETPOINT: 0,
        },
    )
    await protocol._send_packet(original_packet)
    sequence = original_packet.sequence

    protocol.data_received(_nack_frame(sequence, int(NackStatus.VALUE_OUT_OF_RANGE)))

    assert protocol.data_received_callback.call_count == 1

    functional_domain, attribute, data, callback_sequence = (
        protocol.data_received_callback.call_args[0]
    )

    assert functional_domain == FunctionalDomain.CONTROL
    assert attribute == 1
    assert isinstance(data, NackError)
    assert data.status == NackStatus.VALUE_OUT_OF_RANGE
    assert callback_sequence == sequence


async def test_protocol_nack_retrying_does_not_invoke_callback(
    protocol: _AprilaireClientProtocol,
):
    """While a NACK is still being retried, the request has not failed yet
    - the callback (and therefore the pending future) must not be
    touched."""

    protocol._retry_packet = AsyncMock()

    original_packet = Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 1)
    await protocol._send_packet(original_packet)
    sequence = original_packet.sequence

    protocol.data_received(
        _nack_frame(sequence, int(NackStatus.BUFFER_FULL_OR_DEVICE_BUSY))
    )

    assert protocol.data_received_callback.call_count == 0


async def test_client_wait_for_response_raises_nack_error_on_terminal_nack(
    client: AprilaireClient,
):
    """A terminal NACK must fail the pending `wait_for_response` future
    promptly via `NackError`, rather than leaving the caller to wait out its
    full timeout only to receive an unexplained `None` (failure mode 3)."""

    functional_domain = FunctionalDomain.CONTROL
    attribute = 1

    wait_task = asyncio.ensure_future(
        client.wait_for_response(functional_domain, attribute, 5)
    )
    await asyncio.sleep(0)  # let wait_for_response register its future

    nack_error = NackError(NackStatus.VALUE_OUT_OF_RANGE, 0x10)
    await client.data_received(functional_domain, attribute, nack_error, None)

    with pytest.raises(NackError) as exc_info:
        await asyncio.wait_for(wait_task, 1)

    assert exc_info.value is nack_error
    assert client.futures == {}


async def test_client_data_received_nack_error_not_passed_to_user_callback(
    client: AprilaireClient,
):
    """`NackError` is an internal signal for resolving `wait_for_response`
    futures - it must never reach the user-supplied `data_received_callback`
    as if it were response data."""

    nack_error = NackError(NackStatus.VALUE_OUT_OF_RANGE, 0x10)

    await client.data_received(FunctionalDomain.CONTROL, 1, nack_error, None)

    client.data_received_callback.assert_not_called()


# Model-dependent attributes: not every thermostat has RAT/LAT sensors
# (spec 5.1) or accepts a written outdoor temperature (spec 5.4). One that
# doesn't answers with a NACK, and `AprilaireClient` is expected to remember
# that rather than re-ask on every hourly reconnect, and to tell the
# consuming application so it can hide the corresponding entities. See
# `UNSUPPORTED_NACK_STATUSES` / `AVAILABILITY_ATTRIBUTES` in client.py.


@pytest.mark.parametrize(
    "status",
    [
        NackStatus.UNKNOWN_FUNCTIONAL_DOMAIN,
        NackStatus.UNKNOWN_ATTRIBUTE,
        NackStatus.UNSUPPORTED_MODEL,
    ],
)
async def test_client_unsupported_nack_stops_further_requests(
    client: AprilaireClient,
    protocol: _AprilaireClientProtocol,
    status: NackStatus,
):
    await client.data_received(
        FunctionalDomain.SENSORS, 1, NackError(status, int(status)), 1
    )

    assert not client.is_attribute_supported(FunctionalDomain.SENSORS, 1)

    with pytest.raises(UnsupportedAttributeError) as exc_info:
        await client.read_sensor_values()

    # The replayed refusal carries the status of the NACK that proved it,
    # so a caller can't tell it apart from the device answering again...
    assert exc_info.value.status == status
    # ...except that nothing was actually sent.
    assert protocol.packet_queue.qsize() == 0


@pytest.mark.parametrize(
    "status",
    [
        # Explicitly temporary - the attribute may well work later.
        NackStatus.ATTRIBUTE_NOT_AVAILABLE_TRY_LATER,
        # About this request's data, not about the attribute existing.
        NackStatus.VALUE_OUT_OF_RANGE,
        # Direction-specific: a write refused as read-only says nothing
        # about whether the attribute can be read.
        NackStatus.ATTRIBUTE_READ_ONLY,
    ],
)
async def test_client_other_nacks_do_not_mark_attribute_unsupported(
    client: AprilaireClient,
    protocol: _AprilaireClientProtocol,
    status: NackStatus,
):
    await client.data_received(
        FunctionalDomain.SENSORS, 1, NackError(status, int(status)), 1
    )

    assert client.is_attribute_supported(FunctionalDomain.SENSORS, 1)

    await client.read_sensor_values()

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.SENSORS, 1)
    )
    client.data_received_callback.assert_not_called()


async def test_client_discovering_nack_raises_unsupported_attribute_error(
    client: AprilaireClient,
):
    """The NACK that discovers an attribute is missing must fail the
    pending wait with the same type as every cached refusal after it -
    otherwise `except UnsupportedAttributeError` silently misses the one
    call that found out."""

    sequence = await client.read_sensor_values()

    async def nack_it():
        await client.data_received(
            FunctionalDomain.SENSORS,
            1,
            NackError(NackStatus.UNSUPPORTED_MODEL, 0x0A),
            sequence,
        )

    asyncio.ensure_future(nack_it())

    with pytest.raises(UnsupportedAttributeError) as exc_info:
        await client.wait_for_response(
            FunctionalDomain.SENSORS, 1, 5, sequence=sequence
        )

    assert exc_info.value.status == NackStatus.UNSUPPORTED_MODEL

    # And the cache holds the same type, so it is what a later call raises
    # as well.
    assert isinstance(
        client.unsupported_attributes[(FunctionalDomain.SENSORS, 1)],
        UnsupportedAttributeError,
    )


async def test_client_discovering_nack_of_other_status_stays_a_nack_error(
    client: AprilaireClient,
):
    """Only the statuses that prove the attribute missing get upgraded; an
    ordinary terminal NACK is still reported as-is, by identity."""

    nack_error = NackError(NackStatus.VALUE_OUT_OF_RANGE, 0x10)

    sequence = await client.read_sensor_values()

    async def nack_it():
        await client.data_received(FunctionalDomain.SENSORS, 1, nack_error, sequence)

    asyncio.ensure_future(nack_it())

    with pytest.raises(NackError) as exc_info:
        await client.wait_for_response(
            FunctionalDomain.SENSORS, 1, 5, sequence=sequence
        )

    assert exc_info.value is nack_error


async def test_client_unsupported_attribute_error_is_a_nack_error(
    client: AprilaireClient,
):
    """Callers already handling `NackError` need no changes: a replayed
    refusal is the same failure, just without the round trip."""

    await client.data_received(
        FunctionalDomain.SENSORS,
        1,
        NackError(NackStatus.UNSUPPORTED_MODEL, 0x0A),
        1,
    )

    with pytest.raises(NackError):
        await client.read_sensor_values()


async def test_client_unsupported_nack_reports_availability_once(
    client: AprilaireClient,
):
    for _ in range(2):
        await client.data_received(
            FunctionalDomain.SENSORS,
            1,
            NackError(NackStatus.UNSUPPORTED_MODEL, 0x0A),
            1,
        )

    # Reported on the change, not on every NACK for the same attribute.
    client.data_received_callback.assert_called_once_with(
        {Attribute.SENSOR_VALUES_AVAILABLE: False}
    )


async def test_client_response_reports_availability_once(client: AprilaireClient):
    data = {Attribute.RAT_SENSOR_VALUE: 22.5}

    for _ in range(2):
        await client.data_received(FunctionalDomain.SENSORS, 1, data, 1)

    # The availability report accompanies the first response only; the data
    # itself is passed on every time.
    assert client.data_received_callback.call_args_list == [
        call({Attribute.SENSOR_VALUES_AVAILABLE: True}),
        call(data),
        call(data),
    ]


async def test_client_write_gated_by_the_same_cache_as_the_read(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    """A device that has no written outdoor temperature attribute has none
    to write to either, so a NACK from a read must also stop writes - and
    vice versa."""

    await client.data_received(
        FunctionalDomain.SENSORS,
        4,
        NackError(NackStatus.UNSUPPORTED_MODEL, 0x0A),
        1,
    )

    with pytest.raises(UnsupportedAttributeError):
        await client.set_written_outdoor_temperature_value(21.5)

    assert protocol.packet_queue.qsize() == 0

    client.data_received_callback.assert_called_once_with(
        {Attribute.WRITTEN_OUTDOOR_TEMPERATURE_AVAILABLE: False}
    )


async def test_client_update_status_skips_unsupported_attributes(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    """An unsupported model must neither be re-probed on each reconnect nor
    have the rest of its bootstrap aborted by the resulting raise."""

    client.wait_for_response = AsyncMock(return_value=None)

    for attribute in (1, 4):
        await client.data_received(
            FunctionalDomain.SENSORS,
            attribute,
            NackError(NackStatus.UNSUPPORTED_MODEL, 0x0A),
            1,
        )

    with patch("asyncio.sleep", new=AsyncMock()):
        await client._update_status()

    # The same 13 requests as before these two reads were added.
    assert protocol.packet_queue.qsize() == 13


async def test_client_unsupported_attributes_survive_a_reconnect(
    client: AprilaireClient,
):
    """The cache has to outlive the protocol, since `SocketClient` builds a
    fresh one for every connection - including the hourly reconnect this
    exists to stop re-probing."""

    await client.data_received(
        FunctionalDomain.SENSORS,
        1,
        NackError(NackStatus.UNSUPPORTED_MODEL, 0x0A),
        1,
    )

    client.protocol = client.create_protocol()

    assert not client.is_attribute_supported(FunctionalDomain.SENSORS, 1)


def _queued_packets(protocol: _AprilaireClientProtocol) -> list[Packet]:
    return list(protocol.packet_queue._queue)


async def _nack_thermostat_name_attribute(
    client: AprilaireClient, attribute: int, sequence: int = 1
):
    await client.data_received(
        FunctionalDomain.IDENTIFICATION,
        attribute,
        NackError(NackStatus.UNKNOWN_ATTRIBUTE, int(NackStatus.UNKNOWN_ATTRIBUTE)),
        sequence,
    )


async def test_protocol_read_thermostat_name_from_attribute_4(
    protocol: _AprilaireClientProtocol,
):
    await protocol.read_thermostat_name(4)

    assertPacketQueueContains(
        protocol, Packet(Action.READ_REQUEST, FunctionalDomain.IDENTIFICATION, 4)
    )


async def test_client_thermostat_name_nack_reads_attribute_4(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    """The 6003 NACKs IDENTIFICATION 5 as an unknown attribute and serves
    the location and name on attribute 4, so that NACK sends the read of 4."""

    await _nack_thermostat_name_attribute(client, 5)
    await asyncio.sleep(0)

    assert _queued_packets(protocol) == [
        Packet(Action.READ_REQUEST, FunctionalDomain.IDENTIFICATION, 4)
    ]

    await _nack_thermostat_name_attribute(client, 5)
    await asyncio.sleep(0)

    assert protocol.packet_queue.qsize() == 1


async def test_client_thermostat_name_nack_resolves_waiters_without_fallback(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    """With 4 already refused there is no fallback to send, and the NACK of
    5 must still fail every wait on it."""

    await _nack_thermostat_name_attribute(client, 4)

    wait = asyncio.ensure_future(
        client.wait_for_response(FunctionalDomain.IDENTIFICATION, 5, 1)
    )
    await asyncio.sleep(0)

    await _nack_thermostat_name_attribute(client, 5)
    await asyncio.sleep(0)

    with pytest.raises(UnsupportedAttributeError):
        await wait

    assert protocol.packet_queue.qsize() == 0


async def test_client_read_thermostat_name_uses_attribute_4_after_nack(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await _nack_thermostat_name_attribute(client, 5)
    await asyncio.sleep(0)
    protocol._empty_packet_queue()

    await client.read_thermostat_name()

    assert _queued_packets(protocol) == [
        Packet(Action.READ_REQUEST, FunctionalDomain.IDENTIFICATION, 4)
    ]


async def test_client_is_thermostat_name_supported(client: AprilaireClient):
    assert client.is_thermostat_name_supported()

    await _nack_thermostat_name_attribute(client, 5)

    assert client.is_thermostat_name_supported()

    await _nack_thermostat_name_attribute(client, 4)

    assert not client.is_thermostat_name_supported()


async def test_client_read_thermostat_name_raises_once_both_attributes_nacked(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await _nack_thermostat_name_attribute(client, 5)
    await _nack_thermostat_name_attribute(client, 4)
    await asyncio.sleep(0)
    protocol._empty_packet_queue()

    with pytest.raises(UnsupportedThermostatNameError) as exc_info:
        await client.read_thermostat_name()

    assert exc_info.value.status == NackStatus.UNKNOWN_ATTRIBUTE
    assert isinstance(exc_info.value, UnsupportedAttributeError)
    assert protocol.packet_queue.qsize() == 0


async def _next_queued_packet(protocol: _AprilaireClientProtocol) -> Packet:
    while protocol.packet_queue.qsize() < 1:
        await asyncio.sleep(0)

    return protocol.packet_queue.get_nowait()


async def _nack_packet(client: AprilaireClient, packet: Packet):
    await client.data_received(
        packet.functional_domain,
        packet.attribute,
        NackError(NackStatus.UNKNOWN_ATTRIBUTE, int(NackStatus.UNKNOWN_ATTRIBUTE)),
        packet.sequence,
    )


async def test_client_read_thermostat_name_and_wait_falls_back_to_attribute_4(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    name_data = {Attribute.LOCATION: "T3M3B5", Attribute.NAME: "Whole Home"}

    async def answer():
        first_request = await _next_queued_packet(protocol)

        assert first_request == Packet(
            Action.READ_REQUEST, FunctionalDomain.IDENTIFICATION, 5
        )

        await _nack_packet(client, first_request)

        fallback_request = await _next_queued_packet(protocol)

        assert fallback_request == Packet(
            Action.READ_REQUEST, FunctionalDomain.IDENTIFICATION, 4
        )

        await client.data_received(
            FunctionalDomain.IDENTIFICATION, 4, name_data, fallback_request.sequence
        )

    answer_task = asyncio.ensure_future(answer())

    assert await client.read_thermostat_name_and_wait(5) == name_data

    await answer_task
    await asyncio.sleep(0)

    # The waiter sent the read of 4 itself, so the NACK handler sent none.
    assert protocol.packet_queue.qsize() == 0


async def test_client_read_thermostat_name_and_wait_after_concurrent_nack(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    """A NACK of 5 that arrives after another request already proved 5
    unsupported still sends this caller's own read of 4."""

    name_data = {Attribute.LOCATION: "T3M3B5", Attribute.NAME: "Whole Home"}

    async def answer():
        first_request = await _next_queued_packet(protocol)

        await _nack_thermostat_name_attribute(
            client, 5, sequence=first_request.sequence + 1
        )
        await asyncio.sleep(0)
        protocol._empty_packet_queue()

        await _nack_packet(client, first_request)

        fallback_request = await _next_queued_packet(protocol)

        assert fallback_request.attribute == 4

        await client.data_received(
            FunctionalDomain.IDENTIFICATION, 4, name_data, fallback_request.sequence
        )

    answer_task = asyncio.ensure_future(answer())

    assert await client.read_thermostat_name_and_wait(5) == name_data

    await answer_task


async def test_client_read_thermostat_name_and_wait_raises_once_both_nacked(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    async def answer():
        for _ in THERMOSTAT_NAME_ATTRIBUTES:
            await _nack_packet(client, await _next_queued_packet(protocol))

    answer_task = asyncio.ensure_future(answer())

    with pytest.raises(UnsupportedThermostatNameError):
        await client.read_thermostat_name_and_wait(5)

    await answer_task
    await asyncio.sleep(0)

    assert protocol.packet_queue.qsize() == 0


async def test_client_read_thermostat_name_and_wait_shares_one_timeout(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    timeout = 0.2

    async def answer():
        await asyncio.sleep(timeout / 2)
        await _nack_packet(client, await _next_queued_packet(protocol))

    answer_task = asyncio.ensure_future(answer())

    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(ResponseTimeoutError) as exc_info:
        await client.read_thermostat_name_and_wait(timeout)

    await answer_task

    assert exc_info.value.attribute == 4
    assert loop.time() - started < timeout * 1.5


async def test_client_update_status_reads_thermostat_name_from_attribute_4(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    client.wait_for_response = AsyncMock(return_value=None)

    await _nack_thermostat_name_attribute(client, 5)
    protocol._empty_packet_queue()

    with patch("asyncio.sleep", new=AsyncMock()):
        await client._update_status()

    identification_reads = [
        packet.attribute
        for packet in _queued_packets(protocol)
        if packet.functional_domain == FunctionalDomain.IDENTIFICATION
    ]

    assert identification_reads == [2, 4]


async def test_client_update_status_skips_thermostat_name_once_both_nacked(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    client.wait_for_response = AsyncMock(return_value=None)

    await _nack_thermostat_name_attribute(client, 5)
    await _nack_thermostat_name_attribute(client, 4)
    protocol._empty_packet_queue()

    with patch("asyncio.sleep", new=AsyncMock()):
        await client._update_status()

    identification_reads = [
        packet.attribute
        for packet in _queued_packets(protocol)
        if packet.functional_domain == FunctionalDomain.IDENTIFICATION
    ]

    assert identification_reads == [2]


async def test_reconnect_with_delay_logs_connection_lost(
    client: AprilaireClient, caplog
):
    with (
        patch("pyaprilaire.socket_client.SocketClient._reconnect", new=AsyncMock()),
        caplog.at_level(logging.INFO, logger="pyaprilaire.client"),
    ):
        await client._reconnect_with_delay()

    assert "AprilAire connection lost" in caplog.text


async def test_reconnect_with_delay_silent_for_auto_reconnect(
    client: AprilaireClient, caplog
):
    client.auto_reconnecting = True

    with (
        patch("pyaprilaire.socket_client.SocketClient._reconnect", new=AsyncMock()),
        caplog.at_level(logging.INFO, logger="pyaprilaire.client"),
    ):
        await client._reconnect_with_delay()

    assert "AprilAire connection lost" not in caplog.text


async def _send_connect_read(
    protocol: _AprilaireClientProtocol, functional_domain, attribute: int
) -> Packet:
    packet = Packet(Action.READ_REQUEST, functional_domain, attribute)
    token = _CONNECT_READ.set(True)
    try:
        await protocol._send_packet(packet)
    finally:
        _CONNECT_READ.reset(token)
    return packet


def _nack_record(caplog):
    (record,) = [r for r in caplog.records if "Received NACK" in r.message]
    return record


@pytest.mark.parametrize(
    ("functional_domain", "attribute"),
    [
        (FunctionalDomain.CONTROL, 3),
        (FunctionalDomain.CONTROL, 4),
        (FunctionalDomain.SENSORS, 1),
        (FunctionalDomain.SENSORS, 4),
        (FunctionalDomain.IDENTIFICATION, 4),
        (FunctionalDomain.IDENTIFICATION, 5),
    ],
)
@pytest.mark.parametrize(
    "status",
    [NackStatus.UNKNOWN_ATTRIBUTE, NackStatus.ATTRIBUTE_NOT_AVAILABLE_TRY_LATER],
)
async def test_protocol_optional_connect_read_nack_logged_as_warning(
    protocol: _AprilaireClientProtocol,
    caplog,
    functional_domain,
    attribute: int,
    status: NackStatus,
):
    packet = await _send_connect_read(protocol, functional_domain, attribute)

    with caplog.at_level(logging.DEBUG, logger="pyaprilaire.client"):
        protocol.data_received(_nack_frame(packet.sequence, int(status)))

    record = _nack_record(caplog)
    assert record.levelno == logging.WARNING
    assert (
        record.message == f"Received NACK: {status.name} for {functional_domain.name} "
        f"{attribute}, sequence={packet.sequence}"
    )


@pytest.mark.parametrize(
    "status",
    [NackStatus.UNKNOWN_ATTRIBUTE, NackStatus.ATTRIBUTE_NOT_AVAILABLE_TRY_LATER],
)
async def test_protocol_essential_connect_read_nack_logged_as_error(
    protocol: _AprilaireClientProtocol, caplog, status: NackStatus
):
    packet = await _send_connect_read(protocol, FunctionalDomain.CONTROL, 1)

    with caplog.at_level(logging.DEBUG, logger="pyaprilaire.client"):
        protocol.data_received(_nack_frame(packet.sequence, int(status)))

    record = _nack_record(caplog)
    assert record.levelno == logging.ERROR
    assert "CONTROL 1" in record.message


@pytest.mark.parametrize("connect_read", [True, False])
async def test_protocol_nack_retry_log_level(
    protocol: _AprilaireClientProtocol, caplog, connect_read: bool
):
    protocol._retry_packet = AsyncMock()
    attribute = (FunctionalDomain.CONTROL, 1)

    if connect_read:
        packet = await _send_connect_read(protocol, *attribute)
    else:
        packet = Packet(Action.READ_REQUEST, *attribute)
        await protocol._send_packet(packet)

    with caplog.at_level(logging.DEBUG, logger="pyaprilaire.client"):
        protocol.data_received(
            _nack_frame(packet.sequence, int(NackStatus.BUFFER_FULL_OR_DEVICE_BUSY))
        )

    record = _nack_record(caplog)
    assert record.levelno == (logging.WARNING if connect_read else logging.ERROR)
    assert "CONTROL 1" in record.message
    assert "retrying (1/2)" in record.message
    assert protocol._in_flight_requests[packet.sequence] == (packet, 1, connect_read)


@pytest.mark.parametrize(
    "status",
    [NackStatus.UNKNOWN_ATTRIBUTE, NackStatus.ATTRIBUTE_NOT_AVAILABLE_TRY_LATER],
)
async def test_protocol_caller_read_nack_logged_as_error(
    protocol: _AprilaireClientProtocol, caplog, status: NackStatus
):
    packet = Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 3)
    await protocol._send_packet(packet)

    with caplog.at_level(logging.DEBUG, logger="pyaprilaire.client"):
        protocol.data_received(_nack_frame(packet.sequence, int(status)))

    assert _nack_record(caplog).levelno == logging.ERROR


async def test_protocol_reused_sequence_drops_connect_read_mark(
    protocol: _AprilaireClientProtocol, caplog
):
    packet = await _send_connect_read(protocol, FunctionalDomain.CONTROL, 3)

    # Cycle the sequence numbers so a caller's request reuses this one.
    protocol.sequence = packet.sequence - 1
    caller_packet = Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 3)
    await protocol._send_packet(caller_packet)
    assert caller_packet.sequence == packet.sequence

    with caplog.at_level(logging.DEBUG, logger="pyaprilaire.client"):
        protocol.data_received(
            _nack_frame(caller_packet.sequence, int(NackStatus.UNKNOWN_ATTRIBUTE))
        )

    assert _nack_record(caplog).levelno == logging.ERROR


async def test_client_update_status_marks_only_its_own_reads(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    with patch("asyncio.sleep", new=AsyncMock()):
        await client._update_status()

    entries = protocol._in_flight_requests.values()
    assert any(packet.action == Action.READ_REQUEST for packet, _, _ in entries)
    assert all(
        connect_read == (packet.action == Action.READ_REQUEST)
        for packet, _, connect_read in entries
    )
    assert _CONNECT_READ.get() is False

    await client.read_dehumidification_setpoint()
    assert protocol._in_flight_requests[protocol.sequence][2] is False


async def test_client_thermostat_name_fallback_is_connect_read(
    client: AprilaireClient, protocol: _AprilaireClientProtocol
):
    await _nack_thermostat_name_attribute(client, 5)
    await asyncio.sleep(0)

    packet, _, connect_read = protocol._in_flight_requests[protocol.sequence]
    assert (packet.functional_domain, packet.attribute) == (
        FunctionalDomain.IDENTIFICATION,
        4,
    )
    assert connect_read
    assert _CONNECT_READ.get() is False


async def test_protocol_connect_read_nack_still_reaches_callback(
    protocol: _AprilaireClientProtocol,
):
    packet = await _send_connect_read(protocol, FunctionalDomain.CONTROL, 3)

    protocol.data_received(
        _nack_frame(packet.sequence, int(NackStatus.UNKNOWN_ATTRIBUTE))
    )
    await asyncio.sleep(0)

    protocol.data_received_callback.assert_awaited_once()
    domain, attribute, error, sequence = protocol.data_received_callback.await_args.args
    assert (domain, attribute, sequence) == (
        FunctionalDomain.CONTROL,
        3,
        packet.sequence,
    )
    assert isinstance(error, NackError)
    assert error.status == NackStatus.UNKNOWN_ATTRIBUTE


async def test_protocol_connect_write_nack_logged_as_error(
    protocol: _AprilaireClientProtocol, caplog
):
    packet = Packet(
        Action.WRITE,
        FunctionalDomain.CONTROL,
        3,
        data={Attribute.MODE: 1},
    )
    token = _CONNECT_READ.set(True)
    try:
        await protocol._send_packet(packet)
    finally:
        _CONNECT_READ.reset(token)

    with caplog.at_level(logging.DEBUG, logger="pyaprilaire.client"):
        protocol.data_received(
            _nack_frame(packet.sequence, int(NackStatus.UNKNOWN_ATTRIBUTE))
        )

    assert _nack_record(caplog).levelno == logging.ERROR


async def test_protocol_untracked_nack_logged_as_error(
    protocol: _AprilaireClientProtocol, caplog
):
    with caplog.at_level(logging.DEBUG, logger="pyaprilaire.client"):
        protocol.data_received(_nack_frame(42, int(NackStatus.UNKNOWN_ATTRIBUTE)))

    record = _nack_record(caplog)
    assert record.levelno == logging.ERROR
    assert record.message == "Received NACK: UNKNOWN_ATTRIBUTE, sequence=42"


async def test_client_unsupported_attribute_not_warned(client: AprilaireClient, caplog):
    with caplog.at_level(logging.DEBUG, logger="pyaprilaire.client"):
        await client.data_received(
            FunctionalDomain.SENSORS,
            1,
            NackError(NackStatus.UNSUPPORTED_MODEL, 0x0A),
            1,
        )

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_protocol_nack_without_callback_is_logged(caplog):
    protocol = _AprilaireClientProtocol(None)
    packet = Packet(Action.READ_REQUEST, FunctionalDomain.CONTROL, 1)
    await protocol._send_packet(packet)

    with caplog.at_level(logging.DEBUG, logger="pyaprilaire.client"):
        protocol.data_received(
            _nack_frame(packet.sequence, int(NackStatus.UNKNOWN_ATTRIBUTE))
        )

    assert _nack_record(caplog).levelno == logging.ERROR
    assert packet.sequence not in protocol._in_flight_requests


def _connect_client(client: AprilaireClient) -> _AprilaireClientProtocol:
    """Give `client` a current protocol with a live transport"""
    protocol = client.create_protocol()
    protocol.transport = Mock()
    client.protocol = protocol
    client.stopped = False
    client.connected = True
    return protocol


async def _start_wait(client: AprilaireClient, timeout: int | None):
    task = asyncio.ensure_future(client.read_control_and_wait(timeout))
    await asyncio.sleep(0)
    assert client.futures
    return task


@pytest.mark.parametrize("timeout", [60, None])
async def test_client_connection_lost_fails_pending_waits(
    client: AprilaireClient, timeout: int | None
):
    protocol = _connect_client(client)
    client._reconnect_with_delay = AsyncMock()
    task = await _start_wait(client, timeout)

    protocol.connection_lost(None)

    with pytest.raises(ConnectionLostError):
        await asyncio.wait_for(task, 1)

    assert client.futures == {}


@pytest.mark.parametrize("timeout", [60, None])
async def test_client_stop_listen_fails_pending_waits(
    client: AprilaireClient, timeout: int | None
):
    _connect_client(client)
    task = await _start_wait(client, timeout)

    client.stop_listen()

    with pytest.raises(ConnectionLostError):
        await asyncio.wait_for(task, 1)

    assert client.futures == {}


async def test_client_stop_listen_fails_waits_without_connection(
    client: AprilaireClient,
):
    _connect_client(client).transport = None
    task = await _start_wait(client, 60)

    client.stop_listen()

    with pytest.raises(ConnectionLostError):
        await asyncio.wait_for(task, 1)


async def test_client_disconnect_fails_waits_of_live_connection(
    client: AprilaireClient,
):
    # A periodic or one-shot reconnect drops the connection through here.
    _connect_client(client)
    task = await _start_wait(client, 60)

    client._disconnect()

    with pytest.raises(ConnectionLostError):
        await asyncio.wait_for(task, 1)


async def test_client_wait_after_connection_lost_keeps_waiting(
    client: AprilaireClient,
):
    # A wait started during the reconnect backoff behaves as before.
    protocol = _connect_client(client)
    client._reconnect_with_delay = AsyncMock()
    protocol.connection_lost(None)
    task = await _start_wait(client, 60)

    client._disconnect()
    await asyncio.sleep(0)

    assert not task.done()
    task.cancel()


async def test_client_stale_connection_lost_keeps_current_waits(
    client: AprilaireClient,
):
    stale = _connect_client(client)
    _connect_client(client)
    task = await _start_wait(client, 60)

    stale.connection_lost(None)
    await asyncio.sleep(0)

    assert not task.done()
    task.cancel()


async def test_client_old_wait_not_resolved_on_new_connection(
    client: AprilaireClient,
):
    protocol = _connect_client(client)
    client._reconnect_with_delay = AsyncMock()
    task = await _start_wait(client, 60)
    sequence = protocol.sequence

    protocol.connection_lost(None)
    _connect_client(client)

    # A response on the new connection reusing the old sequence number.
    await client.data_received(
        FunctionalDomain.CONTROL, 1, {Attribute.MODE: 1}, sequence
    )

    with pytest.raises(ConnectionLostError):
        await asyncio.wait_for(task, 1)


def test_connection_lost_error_is_response_error():
    assert issubclass(ConnectionLostError, AprilaireResponseError)
    assert not issubclass(ConnectionLostError, ResponseTimeoutError)


async def test_client_stop_listen_during_startup_logs_no_error(
    client: AprilaireClient, caplog, monkeypatch
):
    # Stopping while `_update_status` waits in `configure_cos` fails that
    # wait; the startup task must end quietly rather than log an error.
    sleep = asyncio.sleep

    async def no_delay(_delay, *args, **kwargs):
        await sleep(0)

    monkeypatch.setattr(asyncio, "sleep", no_delay)

    protocol = _connect_client(client)

    with caplog.at_level(logging.ERROR, logger="pyaprilaire.client"):
        protocol.connection_made(Mock(asyncio.Transport))
        tasks = set(protocol._connection_tasks)

        async def cos_read_pending():
            while (FunctionalDomain.STATUS, 1) not in client.futures:
                await sleep(0)

        await asyncio.wait_for(cos_read_pending(), 1)

        client.stop_listen()
        # A real transport reports `connection_lost` on a later loop turn.
        await sleep(0)
        protocol.connection_lost(None)
        await asyncio.gather(*tasks, return_exceptions=True)

    assert "Connection task failed" not in caplog.text
    assert not protocol._connection_tasks
