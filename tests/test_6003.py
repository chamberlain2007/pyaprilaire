"""Synthetic 6003 protocol evidence without hardware access."""

from unittest.mock import AsyncMock

import pytest

from pyaprilaire.client import (
    _AprilaireClientProtocol,
)
from pyaprilaire.const import Action, Attribute, FunctionalDomain, ScheduleEvent
from pyaprilaire.packet import Packet


def wire(body):
    header = bytes([1, 1, len(body) >> 8, len(body) & 255]) + bytes(body)
    return header + bytes([Packet._generate_crc(header)])


def test_extended_identification_keeps_revision_and_model():
    packet = next(
        Packet.parse(wire([3, 8, 2, 2, 0, 0, 0, 0, 1, 1, 66, 2, 2, 2, 28, 4, 14]))
    )
    assert packet.data[Attribute.MODEL_NUMBER] == 28
    assert packet.data[Attribute.HARDWARE_REVISION] == 66
    assert Attribute.CONNECTION_TYPE not in packet.data


def test_zone_system_settings_decode_count_and_limits():
    packet = next(Packet.parse(wire([3, 1, 10, 1, 0, 2, 1, 1, 1, 1, 10, 10, 1, 47])))
    assert packet.data[Attribute.ZONE_COUNT] == 2
    assert packet.data[Attribute.DAT_LOW_LIMIT] == 10
    assert packet.data[Attribute.DAT_HIGH_LIMIT] == 10


@pytest.mark.parametrize(
    ("body", "low", "high"),
    [
        # Screen values: low 3.5 C / high 74 C, low 4 C / high 71 C,
        # low 4 C / high 80 C, low 4 C / high 65 C.
        ([1, 0, 2, 1, 1, 1, 1, 9, 10, 1, 229], 9, 10),
        ([1, 0, 2, 1, 1, 1, 1, 10, 9, 1, 2], 10, 9),
        ([1, 0, 2, 1, 1, 1, 1, 10, 12, 1, 117], 10, 12),
        ([1, 0, 2, 1, 1, 1, 1, 10, 7, 1, 111], 10, 7),
    ],
)
def test_zone_system_settings_dat_limits_follow_screen(body, low, high):
    packet = next(Packet.parse(wire([3, 1, 10, *body])))
    assert packet.data[Attribute.DAT_LOW_LIMIT] == low
    assert packet.data[Attribute.DAT_HIGH_LIMIT] == high
    assert packet.data[Attribute.ZONE_COUNT] == 2


def test_heat_blast_round_trip():
    packet = Packet(
        Action.WRITE, FunctionalDomain.SCHEDULING, 5, data={Attribute.HEAT_BLAST: 1}
    )
    assert packet.serialize()[4:-1] == bytes([1, 3, 5, 1])
    received = next(Packet.parse(wire([3, 3, 5, 1])))
    assert received.data[Attribute.HEAT_BLAST] == 1


@pytest.mark.asyncio
async def test_6003_helpers_queue_expected_protocol_frames():
    protocol = _AprilaireClientProtocol(AsyncMock())
    assert await protocol.read_zone_system_settings() == 1
    assert await protocol.read_heat_blast() == 2
    assert await protocol.set_heat_blast(True) == 3
    assert [protocol.packet_queue.get_nowait().serialize()[4:-1] for _ in range(3)] == [
        bytes([2, 1, 10]),
        bytes([2, 3, 5]),
        bytes([1, 3, 5, 1]),
    ]


def test_heat_blast_cos_decodes():
    received = next(Packet.parse(wire([5, 3, 5, 0])))
    assert received.action == Action.COS
    assert received.data[Attribute.HEAT_BLAST] == 0


# Day 1 as read from a 6003 (model 28)
SCHEDULE_DAY_1 = [
    1,
    0,
    6,
    2,
    21,
    89,
    0,
    8,
    2,
    80,
    93,
    0,
    17,
    2,
    21,
    89,
    0,
    22,
    2,
    80,
    91,
]
SCHEDULE_DAY_1_EVENTS = [
    ScheduleEvent(0, 6, 2, 21.0, 25.5),
    ScheduleEvent(0, 8, 2, 16.5, 29.5),
    ScheduleEvent(0, 17, 2, 21.0, 25.5),
    ScheduleEvent(0, 22, 2, 16.5, 27.5),
]


def test_schedule_day_decodes_day_and_events():
    packet = next(Packet.parse(wire([3, 3, 3, *SCHEDULE_DAY_1])))
    assert packet.data == {
        Attribute.SCHEDULE_DAY: 1,
        Attribute.SCHEDULE_EVENTS: SCHEDULE_DAY_1_EVENTS,
    }


def test_schedule_day_response_serializes_to_captured_bytes():
    packet = Packet(
        Action.READ_RESPONSE,
        FunctionalDomain.SCHEDULING,
        3,
        data={
            Attribute.SCHEDULE_DAY: 1,
            Attribute.SCHEDULE_EVENTS: SCHEDULE_DAY_1_EVENTS,
        },
    )
    assert packet.serialize()[4:-1] == bytes([3, 3, 3, *SCHEDULE_DAY_1])


def test_schedule_day_response_without_events_zero_fills_them():
    packet = Packet(
        Action.READ_RESPONSE,
        FunctionalDomain.SCHEDULING,
        3,
        data={Attribute.SCHEDULE_DAY: 1},
    )
    assert packet.serialize()[4:-1] == bytes([3, 3, 3, 1, *[0] * 20])


def test_schedule_day_write_without_events_is_rejected():
    packet = Packet(
        Action.WRITE, FunctionalDomain.SCHEDULING, 3, data={Attribute.SCHEDULE_DAY: 2}
    )
    with pytest.raises(ValueError, match="schedule_events"):
        packet.serialize()


@pytest.mark.parametrize("count", [0, 3, 5])
def test_schedule_day_with_wrong_event_count_is_rejected(count):
    events = (SCHEDULE_DAY_1_EVENTS * 2)[:count]
    packet = Packet(
        Action.WRITE,
        FunctionalDomain.SCHEDULING,
        3,
        data={Attribute.SCHEDULE_DAY: 1, Attribute.SCHEDULE_EVENTS: events},
    )
    with pytest.raises(ValueError, match=f"needs 4 events, got {count}"):
        packet.serialize()


def test_schedule_day_with_non_list_events_is_rejected():
    packet = Packet(
        Action.WRITE,
        FunctionalDomain.SCHEDULING,
        3,
        data={Attribute.SCHEDULE_DAY: 1, Attribute.SCHEDULE_EVENTS: 1},
    )
    with pytest.raises(ValueError, match="needs a list of 4 events"):
        packet.serialize()


def test_schedule_day_write_without_day_is_rejected():
    packet = Packet(
        Action.WRITE,
        FunctionalDomain.SCHEDULING,
        3,
        data={Attribute.SCHEDULE_EVENTS: SCHEDULE_DAY_1_EVENTS},
    )
    with pytest.raises(ValueError, match="needs schedule_day"):
        packet.serialize()


@pytest.mark.parametrize("bad_event", [(0, 6, 2, 21.0, 25.5), None])
def test_schedule_day_with_non_event_items_is_rejected(bad_event):
    packet = Packet(
        Action.WRITE,
        FunctionalDomain.SCHEDULING,
        3,
        data={
            Attribute.SCHEDULE_DAY: 1,
            Attribute.SCHEDULE_EVENTS: [*SCHEDULE_DAY_1_EVENTS[:3], bad_event],
        },
    )
    with pytest.raises(ValueError, match="needs ScheduleEvent items"):
        packet.serialize()


def test_schedule_day_request_decodes_day_only():
    packet = next(Packet.parse(wire([2, 3, 3, 4])))
    assert packet.data == {Attribute.SCHEDULE_DAY: 4}


def test_truncated_schedule_day_is_not_decoded():
    packet = next(Packet.parse(wire([3, 3, 3, *SCHEDULE_DAY_1[:-1]]), strict=False))
    assert packet.error == "Frame is too short for schedule_events"


@pytest.mark.asyncio
async def test_read_schedule_day_sends_the_day():
    protocol = _AprilaireClientProtocol(AsyncMock())
    assert await protocol.read_schedule_day(3) == 1
    assert protocol.packet_queue.get_nowait().serialize()[4:-1] == bytes([2, 3, 3, 3])
