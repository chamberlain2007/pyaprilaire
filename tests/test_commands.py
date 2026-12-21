import pytest

from pyaprilaire.cli import commands as commands_module
from pyaprilaire.cli.commands import (
    CommandParameter,
    MappingField,
    build_field_packet,
    build_packet,
    discover_client_commands,
    find_command,
    has_payload,
    known_attributes,
    mapping_fields,
    parse_enum,
    parse_hex_bytes,
)
from pyaprilaire.const import Action, Attribute, FunctionalDomain
from pyaprilaire.packet import ValueType


@pytest.fixture
def commands():
    return discover_client_commands()


def test_discover_includes_client_functions(commands):
    names = [command.name for command in commands]

    assert "read_control" in names
    assert "update_setpoint" in names
    assert "set_written_outdoor_temperature_value" in names


def test_discover_excludes_connection_management(commands):
    names = [command.name for command in commands]

    for name in (
        "connection_made",
        "start_listen",
        "start_listen_once",
        "stop_listen",
        "test_connection",
        "wait_for_response",
        "data_received",
    ):
        assert name not in names


def test_discover_resolves_parameters(commands):
    command = find_command("update_setpoint", commands)

    assert [parameter.name for parameter in command.parameters] == [
        "cool_setpoint",
        "heat_setpoint",
    ]
    assert all(parameter.annotation is float for parameter in command.parameters)
    assert all(parameter.required for parameter in command.parameters)
    assert command.signature == (
        "update_setpoint(cool_setpoint: float, heat_setpoint: float)"
    )
    assert command.description == "Send a request to update the setpoint"


def test_find_command_missing(commands):
    assert find_command("not_a_command", commands) is None


def test_parse_arguments(commands):
    command = find_command("update_setpoint", commands)

    assert command.parse_arguments(["22.5", "19"]) == [22.5, 19.0]


def test_parse_arguments_accepts_hex(commands):
    command = find_command("update_mode", commands)

    assert command.parse_arguments(["0x03"]) == [3]


def test_parse_arguments_requires_value(commands):
    command = find_command("update_mode", commands)

    with pytest.raises(ValueError, match="A value is required for mode"):
        command.parse_arguments([])


def test_parse_arguments_rejects_bad_value(commands):
    command = find_command("update_mode", commands)

    with pytest.raises(ValueError, match="mode must be an integer"):
        command.parse_arguments(["cool"])


def test_parse_arguments_rejects_extra_values(commands):
    command = find_command("update_mode", commands)

    with pytest.raises(ValueError, match="takes at most 1 argument"):
        command.parse_arguments(["1", "2"])


def test_parse_hex_bytes():
    expected = bytes([1, 2, 10, 255])

    assert parse_hex_bytes("01 02 0a ff") == expected
    assert parse_hex_bytes("01020aff") == expected
    assert parse_hex_bytes("0102 0aFF") == expected
    assert parse_hex_bytes("  01   02 0a ff  ") == expected


def test_parse_hex_bytes_rejects_anything_but_hex():
    with pytest.raises(ValueError, match="'z' is not a hex digit"):
        parse_hex_bytes("zz")

    # Separators and prefixes are not hex, so they are rejected rather than
    # guessed at
    with pytest.raises(ValueError, match="',' is not a hex digit"):
        parse_hex_bytes("01,02")

    with pytest.raises(ValueError, match="'x' is not a hex digit"):
        parse_hex_bytes("0x01 0x02")


def test_parse_hex_bytes_rejects_half_a_byte():
    with pytest.raises(ValueError, match="3 hex digits is not a whole number"):
        parse_hex_bytes("01 2")


def test_parse_hex_bytes_rejects_nothing():
    with pytest.raises(ValueError, match="No bytes were provided"):
        parse_hex_bytes("   ")


def test_mapping_fields():
    fields = mapping_fields(Action.WRITE, FunctionalDomain.CONTROL, 1)

    assert [field.name for field in fields] == [
        "mode",
        "fan_mode",
        "heat_setpoint",
        "cool_setpoint",
    ]


def test_mapping_fields_excludes_padding():
    names = [
        field.name
        for field in mapping_fields(Action.READ_RESPONSE, FunctionalDomain.SETUP, 1)
    ]

    assert names[:2] == ["temperature_scale", "control_setup"]
    assert "None" not in names


def test_mapping_fields_unknown():
    assert mapping_fields(Action.WRITE, FunctionalDomain.CONTROL, 99) == []


def test_known_attributes():
    assert known_attributes(Action.READ_REQUEST, FunctionalDomain.CONTROL) == [
        1,
        3,
        4,
        5,
        6,
        7,
    ]


def test_has_payload():
    assert has_payload(Action.WRITE)
    assert not has_payload(Action.READ_REQUEST)


def test_build_packet_leaves_missing_fields_null():
    packet = build_packet(
        Action.WRITE, FunctionalDomain.CONTROL, 1, ["mode=3", "cool_setpoint=24.5"]
    )

    assert packet.data == {
        "mode": 3,
        "fan_mode": None,
        "heat_setpoint": None,
        "cool_setpoint": 24.5,
    }


def test_build_packet_rejects_unknown_field():
    with pytest.raises(ValueError, match="'nope' is not a field"):
        build_packet(Action.WRITE, FunctionalDomain.CONTROL, 1, ["nope=1"])


def test_build_packet_rejects_non_pair():
    with pytest.raises(ValueError, match="is not a name=value pair"):
        build_packet(Action.WRITE, FunctionalDomain.CONTROL, 1, ["mode=1", "fan"])


def test_build_packet_from_fields():
    packet = build_packet(
        Action.WRITE, FunctionalDomain.CONTROL, 1, ["mode=3", "cool_setpoint=24.5"]
    )

    assert packet.data[Attribute.MODE] == 3
    assert packet.serialize()[4:7] == bytes([Action.WRITE, FunctionalDomain.CONTROL, 1])


def test_build_packet_from_payload():
    packet = build_packet(Action.WRITE, FunctionalDomain.CONTROL, 99, ["01 02"])

    assert packet.raw_data == [1, 2]
    assert packet.serialize().endswith(bytes([1, 2, packet.serialize()[-1]]))


def test_build_packet_without_payload():
    packet = build_packet(Action.READ_REQUEST, FunctionalDomain.SENSORS, 2)

    assert packet.raw_data is None
    assert packet.data == {}


def test_build_packet_requires_payload_for_unknown_write():
    with pytest.raises(ValueError, match="has no known fields"):
        build_packet(Action.WRITE, FunctionalDomain.CONTROL, 99)


def test_build_packet_rejects_fields_for_unknown_packet():
    with pytest.raises(ValueError, match="has no known fields"):
        build_packet(Action.WRITE, FunctionalDomain.CONTROL, 99, ["mode=1"])


def test_parse_enum():
    assert parse_enum(Action, "write") is Action.WRITE
    assert parse_enum(Action, "1") is Action.WRITE
    assert parse_enum(FunctionalDomain, "0x02") is FunctionalDomain.CONTROL


def test_parse_enum_rejects_unknown():
    with pytest.raises(ValueError, match="expected one of"):
        parse_enum(Action, "nope")


def test_build_field_packet():
    packet = build_field_packet(
        Action.WRITE,
        FunctionalDomain.CONTROL,
        1,
        {"mode": "3", "fan_mode": "2", "heat_setpoint": "20", "cool_setpoint": "25"},
    )

    assert packet.data[Attribute.MODE] == 3
    assert packet.data[Attribute.COOL_SETPOINT] == 25


def test_build_field_packet_leaves_missing_fields_null():
    packet = build_field_packet(
        Action.WRITE, FunctionalDomain.CONTROL, 1, {"mode": "3"}
    )

    assert packet.data[Attribute.MODE] == 3
    assert packet.data[Attribute.FAN_MODE] is None


def test_build_field_packet_rejects_a_bad_value():
    with pytest.raises(ValueError, match="mode must be an integer"):
        build_field_packet(Action.WRITE, FunctionalDomain.CONTROL, 1, {"mode": "cool"})


def test_build_field_packet_requires_known_fields():
    with pytest.raises(ValueError, match="has no known fields"):
        build_field_packet(Action.WRITE, FunctionalDomain.CONTROL, 99, {})


def test_parameter_display_with_a_default():
    parameter = CommandParameter("mode", int, default=3)

    assert not parameter.required
    assert parameter.display == "mode: int = 3"
    assert parameter.parse("") == 3


def test_parameter_without_an_annotation():
    parameter = CommandParameter("name")

    assert parameter.type_name == "any"
    assert parameter.parse("anything") == "anything"


def test_parameter_parses_a_boolean():
    parameter = CommandParameter("enabled", bool)

    assert parameter.parse("yes") is True
    assert parameter.parse("off") is False

    with pytest.raises(ValueError, match="must be true or false"):
        parameter.parse("maybe")


def test_parameter_rejects_a_bad_number():
    parameter = CommandParameter("setpoint", float)

    with pytest.raises(ValueError, match="setpoint must be a number"):
        parameter.parse("warm")


def test_an_optional_parameter_is_parsed_as_its_type(commands):
    command = find_command("read_mac_address_and_wait", commands)

    (timeout,) = command.parameters

    assert timeout.annotation is int
    assert not timeout.required
    assert command.parse_arguments(["5"]) == [5]
    assert command.parse_arguments([]) == [None]


def test_parameters_that_are_not_a_single_type():
    def method(self, value: int | str, other): ...

    value, other = commands_module._describe_command("method", method).parameters

    assert value.annotation == int | str
    assert value.type_name == "int | str"
    assert other.annotation is None


def test_mapping_field_parses_text():
    field = MappingField("name", ValueType.TEXT)

    assert field.parse(" Living Room ") == "Living Room"
    assert field.parse("") is None


def test_mapping_field_parses_a_mac_address():
    field = MappingField("mac_address", ValueType.MAC_ADDRESS)

    assert field.parse("01 02 03 04 05 06") == [1, 2, 3, 4, 5, 6]


def test_mapping_field_parses_a_temperature():
    field = MappingField("heat_setpoint", ValueType.TEMPERATURE)

    assert field.parse("21.5") == 21.5

    with pytest.raises(ValueError, match="heat_setpoint must be a number"):
        field.parse("warm")


def test_mapping_field_rejects_a_bad_integer():
    field = MappingField("mode", ValueType.INTEGER)

    assert field.parse("") is None

    with pytest.raises(ValueError, match="mode must be an integer"):
        field.parse("cool")


def test_mapping_field_rejects_typed_schedule_events():
    field = MappingField("schedule_events", ValueType.SCHEDULE_EVENTS)

    assert field.parse("") is None
    with pytest.raises(ValueError, match="cannot be entered from the CLI"):
        field.parse("1")


def test_mapping_fields_for_an_unknown_domain():
    assert mapping_fields(Action.WRITE, FunctionalDomain.ALERTS, 1) == []
