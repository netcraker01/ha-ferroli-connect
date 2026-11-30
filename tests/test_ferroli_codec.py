"""Standard-library codec checks with fixed vectors derived from source semantics."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "custom_components" / "ferroli_connect"))
from codec import (parse_packet, query_packet, relay_command,
                   relay_is_open, target_temperature,
                   decode_boiler_telemetry, decode_thermostat_telemetry,
                   parse_thermostat_points, parse_boiler_error,
                   parse_boiler_points,
                   thermostat_manual_temperature_flag, thermostat_mode_command,
                   thermostat_temperature_command)


def test_relay_vectors():
    # header(type=2, info=19, id=1, ver=1, wifi=0, appms=0, tz=12)
    prefix = bytes.fromhex("0002130101") + bytes(16) + bytes.fromhex("0c")
    assert relay_command(True, timestamp_ms=0, timezone_offset_hours=12) == prefix + bytes.fromhex(
        "202400045555aaaa2011000102")
    assert relay_command(False, timestamp_ms=0, timezone_offset_hours=12) == prefix + bytes.fromhex(
        "202400045555aaaa2011000101")


def test_query_packet_vector():
    # Full BoilerActivity.initData() APK chain; type 1 query includes duplicate
    # 0x200B TLVs for heating target and max setting, both encoded as zero.
    packet = query_packet(msg_id=7, timestamp_ms=0, timezone_offset_hours=12)
    assert packet == bytes.fromhex(
        "0001130701" + "00" * 16 + "0c"
        "200000020000"
        "200b00020000"
        "2007000100"
        "2008000100"
        "200b00020000"
        "200200020000"
        "200300020000"
        "2009000100"
        "200a000100"
        "2022000101"
        "2018000100"
        "201b000101"
        "201a000100"
        "2020000101"
        "200e000100"
        "200d000100"
        "201c000100"
        "201e000100"
        "201d000100"
        "200f000100"
        "2019000100"
        "2023000100"
        "202700020000"
        "202800020000"
        "200c00020000"
        "2025000100"
        "202600020000"
        "2004000100"
        "202400045555aaaa"
    )
    assert int.from_bytes(packet[:2], "big") == 1
    assert packet.count(bytes.fromhex("200b00020000")) == 2


def test_boiler_points_and_error_vectors():
    state = parse_boiler_points({
        "points": {
            "2000": "01F4",
            "2019": "12",
            "2018": "01",
            "200E": "0001",
            "200D": "0002",
        }
    })
    assert state["current_temperature"] == 50.0
    assert state["water_pressure"] == 1.8
    assert state["winter_summer_mode"] == 1
    assert state["device_error_raw"] == "0x0001"
    assert state["boiler_error_code"] == "A01"
    assert parse_boiler_error("0x0000")["display"] == "0"


def test_malformed_tlvs_and_ranges():
    for malformed in (b"", bytes.fromhex("0002130101") + bytes(16),
                      bytes.fromhex("0002130101") + bytes(16) + bytes.fromhex("0c20000002ff")):
        try:
            parse_packet(malformed)
        except ValueError:
            pass
        else:
            raise AssertionError("malformed packet accepted")


def test_info_length_controls_tlv_offset():
    standard = relay_command(True, timestamp_ms=0, timezone_offset_hours=12)
    extended = standard[:2] + bytes((20,)) + standard[3:22] + b"\x00" + standard[22:]
    assert parse_packet(extended)[1][0x2011] == b"\x02"


def test_binary_telemetry_vector():
    response = bytes.fromhex(
        "0003130101" + "00" * 16 + "0c"
        "202400045555aaaa2011000102"
        "200b00020226"
        "2000000201f4"
        "200800011e2007000155"
    )
    assert decode_boiler_telemetry(response) == {
        "relay_open": True, "target_temperature": 55.0,
        "heating_water_target_temperature": 55.0,
        "current_temperature": 50, "min_temperature": 30, "max_temperature": 85,
    }
    try:
        decode_boiler_telemetry(response[:1] + b"\x02" + response[2:])
    except ValueError:
        pass
    else:
        raise AssertionError("control packet accepted as telemetry")


def test_unsolicited_telemetry_4100_vectors():
    heating = bytes.fromhex(
        "1004130764000001a1dfdab1f0000001a1dfd86ae3182"
        "00000020127202400045555aaaa"
    )
    dhw = bytes.fromhex(
        "1004130364000001a1dfd8dd30000001a1dfd86ae31a2"
        "0020002011d202400045555aaaa"
    )
    relay = bytes.fromhex(
        "1004130964000001a1dfdac960000001a1dfd86ae3182"
        "011000101202400045555aaaa"
    )
    modulation = bytes.fromhex(
        "1004130f64000001a2198920f8000001a2198824c81b2"
        "0000002021e2002000201af202300011e202400045555aaaa"
    )

    assert decode_boiler_telemetry(heating)["current_temperature"] == 29.5
    assert decode_boiler_telemetry(dhw)["dhw_current_temperature"] == 28.5
    assert decode_boiler_telemetry(relay)["relay_open"] is False
    assert decode_boiler_telemetry(modulation)["heating_modulation"] == 30

    thermostat_push = bytes.fromhex(
        "1004130764000001a1dfdab1f0000001a1dfd86ae31"
        "1700000020127202400045555aaaa"
    )
    try:
        decode_boiler_telemetry(thermostat_push)
    except ValueError:
        pass
    else:
        raise AssertionError("non-boiler 4100 push accepted as telemetry")


def test_heating_active_flag_values_and_validation():
    def response(payload):
        return (bytes.fromhex("0003130101") + bytes(16) + bytes.fromhex("0c") +
                bytes.fromhex("20200001") + payload)

    assert decode_boiler_telemetry(response(b"\x00"))["heating_active"] is True
    assert decode_boiler_telemetry(response(b"\x01"))["heating_active"] is False
    for payload in (b"\x02", b"", b"\x00\x01"):
        try:
            decode_boiler_telemetry(response(payload))
        except ValueError:
            pass
        else:
            raise AssertionError("invalid heating-active flag accepted")


def test_heating_active_reporter_vectors():
    heating_on = bytes.fromhex(
        "1004131664000001a1fefe2170000001a1fefd1f6d12"
        "0017000400ffff00100900010020140001022020000100"
        "202400045555aaaa"
    )
    heating_off = bytes.fromhex(
        "1004131564000001a1feffdec0000001a1fefd1f6d12"
        "0017000400ffff00100900010420000002024720020002"
        "01ec201100010120140001082020000101202400045555aaaa"
    )

    assert decode_boiler_telemetry(heating_on)["heating_active"] is True
    assert decode_boiler_telemetry(heating_off)["heating_active"] is False


def test_heating_and_dhw_water_temperatures_preserve_tenths():
    response = bytes.fromhex(
        "0003130101" + "00" * 16 + "0c"
        "2000000201fe"  # heating water: 51.0 C
        "200b000200d7"  # heating target: 21.5 C
        "20020002019c"  # DHW water: 41.2 C
        "2003000200b9"  # DHW target: 18.5 C
    )
    state = decode_boiler_telemetry(response)
    assert state["current_temperature"] == 51.0
    assert state["target_temperature"] == 21.5
    assert state["dhw_current_temperature"] == 41.2
    assert state["dhw_target_temperature"] == 18.5
    for flag in (0x2000, 0x2002, 0x2003):
        malformed = (bytes.fromhex("0003130101") + bytes(16) + b"\x0c" +
                     flag.to_bytes(2, "big") + b"\x00\x01\x01")
        try:
            decode_boiler_telemetry(malformed)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid-length water TLV accepted")


def test_heating_modulation_percentage_vectors():
    response = (bytes.fromhex("0003130101") + bytes(16) + b"\x0c" +
                bytes.fromhex("202300011e"))
    assert decode_boiler_telemetry(response)["heating_modulation"] == 30
    for payload in (b"", b"\x01\x02", b"\x65"):
        malformed = (bytes.fromhex("0003130101") + bytes(16) + b"\x0c" +
                     bytes.fromhex("2023") + len(payload).to_bytes(2, "big") + payload)
        try:
            decode_boiler_telemetry(malformed)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid heating modulation accepted")


def test_thermostat_point_hex_vectors_and_invalid_values():
    assert parse_thermostat_points({"1000": "010a", "1001": "00d7"}) == {
        "room_temperature": 26.6, "room_base_target_temperature": 21.5}
    assert parse_thermostat_points({"1000": "0000", "1001": "0064"}) == {
        "room_temperature": 0.0, "room_base_target_temperature": 10.0}
    assert parse_thermostat_points({"1000": "xyz!", "1001": "00"}) == {}
    assert parse_thermostat_points({"1000": "0 01"}) == {}
    assert parse_thermostat_points({"1000": "03e9"}) == {}
    assert parse_thermostat_points(None) == {}
    manual = parse_thermostat_points({"100F": "01", "1010": "00d7", "1001": "0078"})
    assert manual["room_target_temperature"] == 21.5
    assert manual["room_base_target_temperature"] == 12.0
    override = parse_thermostat_points({"100F": "00", "1016": "01", "1017": "00d7"})
    assert override["room_target_temperature"] == 21.5
    standby = parse_thermostat_points({"1000": "010a", "1001": "0078", "100F": "04",
                                       "1010": "00d2", "1016": "00", "1017": "00d7"})
    assert standby["room_override_target_temperature"] == 21.5
    assert "room_target_temperature" not in standby
    assert "room_override_target_temperature" not in parse_thermostat_points(
        {"1017": "bad!"})
    assert "room_target_temperature" not in parse_thermostat_points(
        {"100F": "04", "1016": "01", "1017": "00d7"})
    assert "room_target_temperature" not in parse_thermostat_points(
        {"100F": "00", "1016": "00", "1001": "0078"})
    assert "room_target_temperature" not in parse_thermostat_points(
        {"100F": "01", "1010": "bad!"})


def test_thermostat_firmware_profiles_and_unknown_fallback():
    legacy = {"child_devices": [{"version": "0000002e"}]}
    alternate = {"child_devices": [{"version": "0000001f"}]}
    unknown = {"child_devices": [{"version": "future"}]}
    assert thermostat_manual_temperature_flag(legacy) == 0x1010
    assert thermostat_manual_temperature_flag(alternate) == 0x1004
    assert thermostat_manual_temperature_flag(unknown) == 0x1010
    assert parse_thermostat_points(
        {"100F": "01", "1004": "00d2", "1001": "0078"},
        manual_temp_flag=0x1004)["room_target_temperature"] == 21.0


def test_issue_5_thermostat_packets_decode_by_sdid():
    device = {"child_devices": [
        {"sdid": "04d71b55", "version": "0000002e"},
        {"sdid": "07155df8", "version": "0000002e"},
    ]}
    mode_packet = bytes.fromhex(
        "0003132564000001a22d07bea0000001a22d07c8de1f"
        "0017000407155df8100f000101")
    target_packet = bytes.fromhex(
        "0003132664000001a22d07d9f8000001a22d07e5291f"
        "0017000404d71b551010000200c8")

    assert decode_thermostat_telemetry(mode_packet, device) == (
        "07155df8", {"room_mode": 1})
    assert decode_thermostat_telemetry(target_packet, device) == (
        "04d71b55", {"room_manual_target_temperature": 20.0})


def test_room_thermostat_control_vectors_and_validation():
    prefix = bytes.fromhex("0002130101") + bytes(16) + bytes.fromhex("0c")
    assert thermostat_temperature_command("1234abcd", 21.5, timestamp_ms=0) == prefix + bytes.fromhex(
        "1010000200d7001700041234abcd")  # SDK ThermostatID2 flag is decimal 23.
    assert thermostat_temperature_command(
        "1234abcd", 21.5, manual_temp_flag=0x1004, timestamp_ms=0
    ) == prefix + bytes.fromhex("1004000200d7001700041234abcd")
    for value in (4.9, 35.1, float("nan"), float("inf"), 21.55):
        try:
            thermostat_temperature_command("1234abcd", value, timestamp_ms=0)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid thermostat target accepted")
    assert thermostat_mode_command("1234abcd", 1, timestamp_ms=0) == prefix + bytes.fromhex(
        "100f000101001700041234abcd")
    assert thermostat_mode_command("1234abcd", 4, timestamp_ms=0) == prefix + bytes.fromhex(
        "100f000104001700041234abcd")
    for mode in (0, 2, 3, 5):
        try:
            thermostat_mode_command("1234abcd", mode, timestamp_ms=0)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid thermostat mode accepted")


if __name__ == "__main__":
    test_relay_vectors()
    test_query_packet_vector()
    test_malformed_tlvs_and_ranges()
    test_info_length_controls_tlv_offset()
    test_binary_telemetry_vector()
    test_heating_active_flag_values_and_validation()
    test_heating_and_dhw_water_temperatures_preserve_tenths()
    test_thermostat_point_hex_vectors_and_invalid_values()
    print("Ferroli codec checks passed")
