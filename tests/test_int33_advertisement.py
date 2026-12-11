"""INT-33-BW advertisement decoding and runtime handling.

Payloads are real captures from an INT-33-BW station, as Home Assistant stores
them (the first two manufacturer-data bytes are its company-ID key). Only the
embedded station address has been replaced with AA:BB:CC:DD:EE:FF.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import logging
import runpy
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "inkbird_int14"
ADDRESS = "AA:BB:CC:DD:EE:FF"
COMPANY_ID = 0xDB1B
_HEADER = bytes.fromhex("c369") + bytes.fromhex("ffeeddccbbaa")

# Probe 1, room temperature: Internal 76.17 °F, Food 76.18/76.17/76.25/76.28 °F, Ambient 75.8 °F.
PROBE_1_ROOM = _HEADER + bytes.fromhex("01" + "c11dc21dc11dc91dcc1d" + "f602" + "64" + "3844")
# Probe 2, charging in the station; broadcast unchanged for 161 s.
PROBE_2_DOCKED = _HEADER + bytes.fromhex("02" + "011e0f1e1d1e291e011e" + "0303" + "64" + "3944")
# Probe 1 held in a hand; the station showed 28.2 °C.
PROBE_1_HELD = _HEADER + bytes.fromhex("01" + "b21fe01fb21fde1f1721" + "0c03" + "64" + "3844")
# White mini, broadcast in slot 4: three food points, Food 4 and Ambient absent.
MINI_SLOT_4 = _HEADER + bytes.fromhex("04" + "a01ebd1eb01ea01efe7f" + "fe7f" + "64" + "3854")

# FF01 read over GATT: both long probes, the mini, then the station temperature (82.1 °F).
GATT_FF01 = bytes.fromhex("be1ec91ee01ed71ebe1e2c031b821e891e821e9b1e851e0d031be81efa1ef41ee81e1c3503")
# 2A19 read over GATT: station, then probes 1-3.
GATT_2A19 = bytes.fromhex("63646464")


def _protocol():
    spec = importlib.util.spec_from_file_location("int33_protocol", COMPONENT / "protocol.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _c(f_tenths: int) -> float:
    return round((f_tenths / 10 - 32) / 1.8, 2)


def test_held_probe_decodes_to_the_station_reading() -> None:
    parsed = _protocol().parse_int33_advertisement(PROBE_1_HELD, ADDRESS)
    (probe,) = parsed["probes"]
    assert probe["probe"] == 1
    assert probe["internal_f_hundredths"] == 8114
    assert probe["food_f_hundredths"] == [8160, 8114, 8158, 8471]
    assert [_c(value) for value in probe["food_f_tenths"]] == [27.56, 27.28, 27.56, 29.28]
    assert _c(probe["ambient_f_tenths"]) == 25.56
    assert probe["status"] == 100
    assert parsed["trailer_hex"] == "3844"


def test_internal_is_the_coldest_food_point_in_every_capture() -> None:
    protocol = _protocol()
    for payload in (PROBE_1_ROOM, PROBE_2_DOCKED, PROBE_1_HELD, MINI_SLOT_4):
        (probe,) = protocol.parse_int33_advertisement(payload, ADDRESS)["probes"]
        assert probe["internal_f_hundredths"] == min(value for value in probe["food_f_hundredths"] if value is not None)


def test_probe_number_comes_from_the_payload() -> None:
    (probe,) = _protocol().parse_int33_advertisement(PROBE_2_DOCKED, ADDRESS)["probes"]
    assert probe["probe"] == 2
    assert probe["food_f_hundredths"] == [7695, 7709, 7721, 7681]
    assert probe["ambient_f_tenths"] == 771


def test_mini_in_slot_4_is_probe_3_with_three_food_points() -> None:
    (probe,) = _protocol().parse_int33_advertisement(MINI_SLOT_4, ADDRESS)["probes"]
    assert probe["probe"] == 3
    assert probe["slot"] == 4
    assert probe["food_f_tenths"] == [787, 786, 784, None]
    assert probe["ambient_f_tenths"] is None


def test_redacted_hex_drops_the_station_address() -> None:
    parsed = _protocol().parse_int33_advertisement(PROBE_1_ROOM, ADDRESS)
    assert "ffeeddccbbaa" not in parsed["redacted_hex"]
    assert parsed["redacted_hex"] == "c369" + "00" * 6 + PROBE_1_ROOM[8:].hex()


def test_rejects_other_stations_lengths_and_probe_numbers() -> None:
    protocol = _protocol()
    assert protocol.parse_int33_advertisement(PROBE_1_ROOM, "AA:BB:CC:DD:EE:00") is None
    assert protocol.parse_int33_advertisement(PROBE_1_ROOM, "not-an-address") is None
    assert protocol.parse_int33_advertisement(PROBE_1_ROOM[:-1], ADDRESS) is None
    assert protocol.parse_int33_advertisement(PROBE_1_ROOM + b"\x00", ADDRESS) is None
    for probe in (0, 3, 5, 0xFF):
        payload = PROBE_1_ROOM[:8] + bytes([probe]) + PROBE_1_ROOM[9:]
        assert protocol.parse_int33_advertisement(payload, ADDRESS) is None


def test_find_matches_by_content_not_by_company_id() -> None:
    protocol = _protocol()
    found = protocol.find_int33_advertisement({0x004C: b"\x12\x02\x00\x01", 0x1234: PROBE_1_ROOM}, ADDRESS)
    assert found["company_id"] == 0x1234
    assert found["probes"][0]["probe"] == 1
    assert protocol.find_int33_advertisement({COMPANY_ID: PROBE_1_ROOM}, "AA:BB:CC:DD:EE:00") is None
    assert protocol.find_int33_advertisement({}, ADDRESS) is None


def _runtime(monkeypatch, transport_mode="BLE only"):
    spec = importlib.util.spec_from_file_location("int33_models", COMPONENT / "models.py")
    models = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, models)
    spec.loader.exec_module(models)

    registered = {}
    bluetooth = ModuleType("homeassistant.components.bluetooth")
    bluetooth.BluetoothCallbackMatcher = lambda **kwargs: kwargs
    bluetooth.BluetoothScanningMode = SimpleNamespace(PASSIVE="passive", ACTIVE="active")
    bluetooth.async_last_service_info = Mock(return_value=None)

    def register_callback(hass, callback, matcher, mode):
        registered["advertisement"] = (callback, matcher, mode)
        return registered.setdefault("unsub_advertisement", Mock())

    def track_unavailable(hass, callback, address, connectable):
        registered["unavailable"] = (callback, address, connectable)
        return registered.setdefault("unsub_unavailable", Mock())

    bluetooth.async_register_callback = register_callback
    bluetooth.async_track_unavailable = track_unavailable
    components = ModuleType("homeassistant.components")
    components.bluetooth = bluetooth
    for name, module in {
        "homeassistant": ModuleType("homeassistant"),
        "homeassistant.components": components,
        "homeassistant.components.bluetooth": bluetooth,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)

    namespace = runpy.run_path(str(COMPONENT / "const.py"))
    namespace.update(vars(models))
    namespace.update(runpy.run_path(str(COMPONENT / "protocol.py")))
    namespace.update(
        asyncio=asyncio,
        time=time,
        logging=logging,
        BleakClient=Mock(),
        BLEDevice=Mock(return_value=object()),
        establish_connection=AsyncMock(),
    )
    tree = ast.parse((COMPONENT / "runtime.py").read_text(encoding="utf-8"))
    tree.body = [node for node in tree.body if not isinstance(node, (ast.Import, ast.ImportFrom))]
    tree.body.insert(0, ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0))
    exec(compile(ast.fix_missing_locations(tree), str(COMPONENT / "runtime.py"), "exec"), namespace)
    runtime = namespace["Int14Runtime"](SimpleNamespace(), ADDRESS, transport_mode, model="int33_bw")
    return runtime, registered, bluetooth


def _info(payload, rssi=-56):
    return SimpleNamespace(manufacturer_data={COMPANY_ID: payload}, rssi=rssi)


def test_listener_scans_actively_and_only_for_the_station(monkeypatch) -> None:
    runtime, registered, _ = _runtime(monkeypatch)
    runtime._start_advertisement_listener()
    _, matcher, mode = registered["advertisement"]
    assert matcher == {"address": ADDRESS, "connectable": False}
    assert mode == "active"  # The temperatures are in the scan response.
    assert registered["unavailable"][1:] == (ADDRESS, False)
    assert runtime.ble_enabled is True  # The GATT loop runs alongside the listener.


def test_advertisements_fill_each_probe_and_set_the_transport(monkeypatch) -> None:
    runtime, registered, _ = _runtime(monkeypatch)
    updates = []
    runtime.add_listener(lambda: updates.append(1))
    runtime._start_advertisement_listener()
    callback = registered["advertisement"][0]

    callback(_info(PROBE_1_HELD), None)
    callback(_info(MINI_SLOT_4), None)
    callback(_info(PROBE_2_DOCKED, rssi=-62), None)

    data = runtime.data
    assert [data[f"probe_1_food_{index}_f_tenths"] for index in range(1, 5)] == [816, 811, 816, 847]
    assert data["probe_1_ambient_f_tenths"] == 780
    assert [data[f"probe_2_food_{index}_f_tenths"] for index in range(1, 5)] == [770, 771, 772, 768]
    assert data["probe_2_ambient_f_tenths"] == 771
    assert [data[f"probe_3_food_{index}_f_tenths"] for index in range(1, 4)] == [787, 786, 784]
    assert data["ble_advertisement_rssi"] == -62
    assert data["ble_advertisement_count"] == 3
    assert data["last_transport"] == "ble_advertisement_int33"
    assert data["active_transport"] == "ble_advertisement"
    assert "ffeeddccbbaa" not in data["probe_1_advertisement_hex"]
    assert "ffeeddccbbaa" not in data["last_raw_hex"]
    assert data["base_temp_f_tenths"] is None
    assert len(updates) >= 2


def test_cached_advertisement_is_applied_at_start(monkeypatch) -> None:
    runtime, _, bluetooth = _runtime(monkeypatch)
    bluetooth.async_last_service_info.return_value = _info(PROBE_1_ROOM)
    runtime._start_advertisement_listener()
    assert runtime.data["probe_1_food_1_f_tenths"] == 762


def test_ignores_other_stations_and_respects_transport_mode(monkeypatch) -> None:
    runtime, registered, _ = _runtime(monkeypatch)
    runtime._start_advertisement_listener()
    callback = registered["advertisement"][0]
    foreign = PROBE_1_HELD[:2] + bytes.fromhex("00eeddccbbaa") + PROBE_1_HELD[8:]
    callback(_info(foreign), None)
    assert "probe_1_food_1_f_tenths" not in runtime.data

    asyncio.run(runtime.set_transport_mode("Wi-Fi LAN only"))
    callback(_info(PROBE_1_HELD), None)
    assert "probe_1_food_1_f_tenths" not in runtime.data
    assert runtime.data["ble_advertisement_enabled"] is False


def test_unavailable_station_clears_readings(monkeypatch) -> None:
    runtime, registered, _ = _runtime(monkeypatch)
    runtime._start_advertisement_listener()
    registered["advertisement"][0](_info(PROBE_1_HELD), None)
    registered["unavailable"][0](SimpleNamespace(address=ADDRESS))
    assert all(runtime.data[f"probe_1_food_{index}_f_tenths"] is None for index in range(1, 5))
    assert runtime.data["probe_1_ambient_f_tenths"] is None
    assert runtime.data["active_transport"] != "ble_advertisement"


def test_stop_unsubscribes_both_callbacks(monkeypatch) -> None:
    runtime, registered, _ = _runtime(monkeypatch)
    runtime._start_advertisement_listener()
    asyncio.run(runtime.stop())
    registered["unsub_advertisement"].assert_called_once_with()
    registered["unsub_unavailable"].assert_called_once_with()


def test_gatt_live_value_decodes_all_probes_and_the_station() -> None:
    parsed = _protocol().parse_int33_live_payload(GATT_FF01)
    probe_1, probe_2, mini = parsed["probes"]
    assert probe_1["internal_f_hundredths"] == 7870
    assert probe_1["food_f_hundredths"] == [7881, 7904, 7895, 7870]
    assert probe_1["ambient_f_tenths"] == 812
    assert probe_2["food_f_hundredths"] == [7817, 7810, 7835, 7813]
    assert probe_2["ambient_f_tenths"] == 781
    assert mini["probe"] == 3
    assert mini["food_f_hundredths"] == [7930, 7924, 7912, None]
    assert mini["ambient_f_tenths"] is None
    assert [probe["status"] for probe in parsed["probes"]] == [0x1B, 0x1B, 0x1C]
    for probe in parsed["probes"]:
        present = [value for value in probe["food_f_hundredths"] if value is not None]
        assert probe["internal_f_hundredths"] == min(present)
    assert parsed["base_temp_f_tenths"] == 821
    assert _protocol().parse_int33_live_payload(GATT_FF01[:-1]) is None


def test_gatt_notifications_set_probes_station_and_batteries(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)
    runtime._notification("0000ff01-0000-1000-8000-00805f9b34fb", bytearray(GATT_FF01))
    runtime._notification("00002a19-0000-1000-8000-00805f9b34fb", bytearray(GATT_2A19))
    data = runtime.data
    assert [data[f"probe_1_food_{index}_f_tenths"] for index in range(1, 5)] == [788, 790, 790, 787]
    assert [data[f"probe_3_food_{index}_f_tenths"] for index in range(1, 4)] == [793, 792, 791]
    assert data["probe_2_ambient_f_tenths"] == 781
    assert data["base_temp_f_tenths"] == 821
    assert data["last_transport"] == "raw_2a19_int33"
    assert data["base_power"] == 99
    assert [data[f"probe_{index}_battery"] for index in range(1, 4)] == [100, 100, 100]


def test_auth_shaped_data_never_triggers_a_write(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)
    # hass is a bare namespace: scheduling an auth response would raise.
    runtime._notification("0000ff01-0000-1000-8000-00805f9b34fb", bytearray(bytes.fromhex("07fb") + GATT_FF01[2:]))
    runtime._notification("0000ff03-0000-1000-8000-00805f9b34fb", bytearray(bytes.fromhex("02fc00")))
    assert "ble_auth_ok" not in runtime.data


def test_advertisements_keep_the_gatt_station_temperature(monkeypatch) -> None:
    runtime, registered, _ = _runtime(monkeypatch)
    runtime._start_advertisement_listener()
    runtime._notification("0000ff01-0000-1000-8000-00805f9b34fb", bytearray(GATT_FF01))
    registered["advertisement"][0](_info(PROBE_1_HELD), None)
    assert runtime.data["base_temp_f_tenths"] == 821
    assert runtime.data["probe_1_food_1_f_tenths"] == 816


def test_readings_survive_lost_advertisements_while_connected(monkeypatch) -> None:
    runtime, registered, _ = _runtime(monkeypatch)
    runtime._start_advertisement_listener()
    runtime._notification("0000ff01-0000-1000-8000-00805f9b34fb", bytearray(GATT_FF01))
    lost = registered["unavailable"][0]
    runtime.data["ble_connected"] = True
    lost(None)
    assert runtime.data["probe_1_food_1_f_tenths"] == 788
    runtime.data["ble_connected"] = False
    lost(None)
    assert runtime.data["probe_1_food_1_f_tenths"] is None


def test_unseen_station_is_not_connected_to(monkeypatch) -> None:
    runtime, _, bluetooth = _runtime(monkeypatch)
    bluetooth.async_ble_device_from_address = Mock(return_value=None)
    namespace = runtime._connect.__globals__
    try:
        asyncio.run(runtime._connect())
    except namespace["BleStationNotVisible"]:
        pass
    else:
        raise AssertionError("an unseen station must not be connected to")
    namespace["establish_connection"].assert_not_awaited()
    assert runtime.data["ble_last_connect_error"] == "device_not_seen"


def test_held_connection_reads_live_each_poll_and_batteries_once_a_minute(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)
    runtime.ble_poll_seconds = 1
    namespace = runtime._listen.__globals__
    clock = {"now": 0.0}
    reads = []

    async def fake_sleep(seconds):
        clock["now"] += seconds
        if clock["now"] >= 125:
            client.is_connected = False

    async def read(client_, uuids):
        reads.append((clock["now"], uuids))

    client = SimpleNamespace(is_connected=True)
    monkeypatch.setattr(runtime, "_read_values", read)
    monkeypatch.setitem(namespace, "asyncio", SimpleNamespace(sleep=fake_sleep))
    monkeypatch.setitem(namespace, "time", SimpleNamespace(monotonic=lambda: clock["now"], time=time.time))
    asyncio.run(runtime._listen(client))
    live = "0000ff01-0000-1000-8000-00805f9b34fb"
    battery = "00002a19-0000-1000-8000-00805f9b34fb"
    assert len(reads) == 124
    assert all(uuids[0] == live for _, uuids in reads)
    assert [now for now, uuids in reads if battery in uuids] == [60, 120]


def test_poll_interval_can_be_one_second(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)
    namespace = runtime._listen.__globals__
    held = namespace["Int14Runtime"](SimpleNamespace(), ADDRESS, "BLE only", model="int33_bw", ble_poll_seconds=1)
    assert held.ble_poll_seconds == 1
    assert runtime.profile.continuous_gatt_polling is True


def test_dropped_connection_clears_readings_unless_broadcasts_are_current(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)
    runtime._notification("0000ff01-0000-1000-8000-00805f9b34fb", bytearray(GATT_FF01))
    runtime._set_ble_connected(True)
    runtime.data["ble_advertisement_last_epoch_s"] = int(time.time())
    runtime._set_ble_connected(False)
    assert runtime.data["probe_1_food_1_f_tenths"] == 788

    runtime._set_ble_connected(True)
    runtime.data["ble_advertisement_last_epoch_s"] = None
    runtime._set_ble_connected(False)
    assert runtime.data["probe_1_food_1_f_tenths"] is None


def test_connection_count_and_duration_are_recorded(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)
    runtime._set_ble_connected(True)
    runtime._set_ble_connected(True)
    runtime._set_ble_connected(False)
    assert runtime.data["ble_connection_count"] == 1
    assert runtime.data["ble_last_session_seconds"] >= 0


def test_an_outage_warns_once_and_logs_recovery(monkeypatch, caplog) -> None:
    runtime, _, _ = _runtime(monkeypatch)
    logger_name = runtime._note_ble_failure.__globals__["_LOGGER"].name
    runtime.data["ble_connected"] = True
    with caplog.at_level(logging.DEBUG, logger=logger_name):
        for _ in range(5):
            runtime._note_ble_failure(TimeoutError("timed out"))
        runtime._note_ble_success()
    records = [record for record in caplog.records if record.name == logger_name]
    levels = [record.levelno for record in records]
    assert levels.count(logging.WARNING) == 1
    assert levels.count(logging.DEBUG) == 4
    assert records[-1].levelno == logging.INFO
    assert "after 5 failed attempts" in records[-1].getMessage()
    assert runtime.data["ble_connected"] is False
    assert runtime.data["ble_consecutive_failures"] == 0


def test_station_drop_reconnects_after_one_second(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)
    assert runtime._ble_reconnect_delay_seconds == 1


def test_ble_connected_stays_on_through_a_quick_reconnect(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)

    async def scenario():
        runtime._set_ble_connected(True)
        runtime._set_ble_connected(False)
        assert runtime.data["ble_connected"] is True
        assert runtime.data["ble_connection_count"] == 1
        assert runtime.data["ble_last_disconnected_epoch_s"] is not None
        runtime._set_ble_connected(True)
        assert runtime._ble_link_down_handle is None
        assert runtime.data["ble_connected"] is True
        assert runtime.data["ble_connection_count"] == 2

    asyncio.run(scenario())


def test_ble_connected_turns_off_when_no_reconnect_follows(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)

    async def scenario():
        runtime._set_ble_connected(True)
        runtime._set_ble_connected(False)
        handle = runtime._ble_link_down_handle
        assert handle is not None
        handle.cancel()
        runtime._ble_link_down()
        assert runtime.data["ble_connected"] is False

    asyncio.run(scenario())


def test_failed_reconnect_ends_the_grace_period_at_once(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)

    async def scenario():
        runtime._set_ble_connected(True)
        runtime._set_ble_connected(False)
        runtime._note_ble_failure(TimeoutError("timed out"))
        assert runtime._ble_link_down_handle is None
        assert runtime.data["ble_connected"] is False

    asyncio.run(scenario())


def test_stop_reports_disconnected_at_once(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)

    async def scenario():
        runtime._set_ble_connected(True)
        await runtime.stop()
        assert runtime.data["ble_connected"] is False
        assert runtime._ble_link_down_handle is None

    asyncio.run(scenario())


def test_login_test_is_offered_and_holds_long_enough(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)
    profile = runtime.profile
    assert profile.supports_authenticated_ble_diagnostics is True
    assert profile.authenticated_ble_diagnostic_auth_only is True
    assert profile.ble_diagnostic_hold_seconds == 45


def test_login_test_sends_only_the_handshake(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)
    runtime._listen.__globals__.update(runpy.run_path(str(COMPONENT / "auth.py")))
    sent = []

    async def write(client, payload, label):
        sent.append((label, payload.hex()))
        return True

    monkeypatch.setattr(runtime, "_write_ble_diagnostic_command", write)
    challenge, ack = asyncio.Event(), asyncio.Event()
    challenge.set()
    ack.set()
    runtime.data["ble_debug_auth_ok"] = True
    asyncio.run(runtime._run_authenticated_ble_diagnostic(object(), auth_challenge_event=challenge, auth_ack_event=ack))
    assert sent == [("auth_challenge_request", "01fb")]


def test_other_profiles_keep_their_snapshot_queries(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)
    namespace = runtime._listen.__globals__
    namespace.update(runpy.run_path(str(COMPONENT / "auth.py")))
    int14s = namespace["Int14Runtime"](SimpleNamespace(), ADDRESS, "BLE only", model="int14s_bw")
    assert int14s.profile.authenticated_ble_diagnostic_auth_only is False
    assert int14s.profile.ble_diagnostic_hold_seconds == 0
    sent = []

    async def write(client, payload, label):
        sent.append(label)
        return True

    async def no_sleep(seconds):
        return None

    monkeypatch.setattr(int14s, "_write_ble_diagnostic_command", write)
    monkeypatch.setitem(namespace, "asyncio", SimpleNamespace(sleep=no_sleep, wait_for=asyncio.wait_for, Event=asyncio.Event))
    challenge, ack = asyncio.Event(), asyncio.Event()
    challenge.set()
    ack.set()
    int14s.data["ble_debug_auth_ok"] = True
    asyncio.run(int14s._run_authenticated_ble_diagnostic(object(), auth_challenge_event=challenge, auth_ack_event=ack))
    assert sent[0] == "auth_challenge_request"
    assert any(label.startswith("snapshot_query_") for label in sent)


FF02 = SimpleNamespace(uuid="0000ff02-0000-1000-8000-00805f9b34fb")
FF01 = SimpleNamespace(uuid="0000ff01-0000-1000-8000-00805f9b34fb")


class _LoginStation:
    """A client that answers the login the way the INT-33-BW did on hardware."""

    def __init__(self, runtime, *, answers=True):
        self.runtime = runtime
        self.answers = answers
        self.is_connected = True
        self.writes = []

    async def write_gatt_char(self, uuid, payload, response=True):
        self.writes.append(bytes(payload).hex())
        if not self.answers:
            return
        if bytes(payload) == bytes.fromhex("01fb"):
            asyncio.get_running_loop().call_soon(self.runtime._notification, FF02, bytearray.fromhex("07fbe87d4ef04209"))
        elif bytes(payload)[1:2] == b"\xfc":
            asyncio.get_running_loop().call_soon(self.runtime._notification, FF02, bytearray.fromhex("02fc00"))


def _login_runtime(monkeypatch):
    runtime, _, _ = _runtime(monkeypatch)
    runtime._listen.__globals__.update(runpy.run_path(str(COMPONENT / "auth.py")))
    runtime.hass = SimpleNamespace(async_create_task=lambda coro: asyncio.ensure_future(coro))
    return runtime


def test_int33_logs_in_on_connect(monkeypatch) -> None:
    runtime = _login_runtime(monkeypatch)
    assert runtime.profile.ble_login_on_connect is True

    async def scenario():
        client = _LoginStation(runtime)
        runtime._client = client
        await runtime._request_auth(client)
        await asyncio.sleep(0)
        return client

    client = asyncio.run(scenario())
    assert client.writes[0] == "01fb"
    assert len(client.writes) == 2 and client.writes[1][:4] == "08fc"
    assert runtime.data["ble_auth_ok"] is True
    assert runtime.data["last_ble_auth_error"] is None


def test_int33_keeps_reading_when_the_login_gets_no_answer(monkeypatch) -> None:
    runtime = _login_runtime(monkeypatch)
    runtime._listen.__globals__["AUTH_TIMEOUT_SECONDS"] = 0.05

    async def scenario():
        client = _LoginStation(runtime, answers=False)
        runtime._client = client
        await runtime._request_auth(client)  # Must return, not raise.
        return client

    client = asyncio.run(scenario())
    assert client.writes == ["01fb"]
    assert runtime.data["ble_auth_ok"] is False
    assert runtime.data["last_ble_auth_error"] == "auth_ack_timeout"


def test_int33_ignores_login_prefixes_outside_ff02(monkeypatch) -> None:
    runtime = _login_runtime(monkeypatch)
    sent = []
    runtime.hass = SimpleNamespace(async_create_task=lambda coro: sent.append(coro) or coro.close())
    runtime._notification(FF01, bytearray(bytes.fromhex("07fb") + bytes(35)))
    assert sent == []
    assert "ble_auth_ok" not in runtime.data or runtime.data["ble_auth_ok"] is not True


def test_other_gatt_poll_profiles_still_skip_the_login(monkeypatch) -> None:
    runtime, _, _ = _runtime(monkeypatch)
    namespace = runtime._listen.__globals__
    int12e = namespace["Int14Runtime"](SimpleNamespace(), ADDRESS, "BLE only", model="int12e_bw")
    assert int12e.profile.ble_auth_mode == namespace["AUTH_MODE_GATT_POLL"]
    client = _LoginStation(int12e)
    asyncio.run(int12e._request_auth(client))
    assert client.writes == []
    assert int12e.data["ble_auth_ok"] is True
