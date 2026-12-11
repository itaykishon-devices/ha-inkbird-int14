"""Probe entity IDs follow a profile's probe names; unique IDs never change."""

from __future__ import annotations

import importlib.util
from pathlib import Path

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "inkbird_int14"
ADDRESS = "AA:BB:CC:DD:EE:FF"
NAMES = {1: "Probe B1", 2: "Probe B2", 3: "Probe W"}


def _cleanup():
    spec = importlib.util.spec_from_file_location("int33_entity_cleanup", COMPONENT / "entity_cleanup.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_probe_entities_move_to_their_names() -> None:
    entries = [
        ("sensor.kitchen_inkbird_5_probe_1_food_1_temperature", f"{ADDRESS}_probe_1_food_1_temp"),
        ("sensor.kitchen_inkbird_5_probe_2_ambient_temperature", f"{ADDRESS}_probe_2_ambient_temp"),
        ("sensor.kitchen_inkbird_5_probe_3_battery", f"{ADDRESS}_probe_3_battery"),
        ("binary_sensor.kitchen_inkbird_5_probe_1_battery_report_suspect", f"{ADDRESS}_probe_1_battery_report_suspect"),
    ]
    assert _cleanup().probe_entity_id_renames(entries, ADDRESS, NAMES) == [
        ("sensor.kitchen_inkbird_5_probe_1_food_1_temperature", "sensor.kitchen_inkbird_5_probe_b1_food_1_temperature"),
        ("sensor.kitchen_inkbird_5_probe_2_ambient_temperature", "sensor.kitchen_inkbird_5_probe_b2_ambient_temperature"),
        ("sensor.kitchen_inkbird_5_probe_3_battery", "sensor.kitchen_inkbird_5_probe_w_battery"),
        (
            "binary_sensor.kitchen_inkbird_5_probe_1_battery_report_suspect",
            "binary_sensor.kitchen_inkbird_5_probe_b1_battery_report_suspect",
        ),
    ]


def test_migration_is_idempotent_and_leaves_other_entities() -> None:
    entries = [
        ("sensor.kitchen_inkbird_5_probe_b1_food_1_temperature", f"{ADDRESS}_probe_1_food_1_temp"),
        ("sensor.kitchen_inkbird_int_33_bw_physical_probe_count_2", f"{ADDRESS}_physical_probe_count"),
        ("sensor.kitchen_inkbird_5_base_temperature", f"{ADDRESS}_base_temp"),
        ("sensor.other_probe_1_food_1", "11:22:33:44:55:66_probe_1_food_1_temp"),
    ]
    assert _cleanup().probe_entity_id_renames(entries, ADDRESS, NAMES) == []


def test_probe_10_is_not_mistaken_for_probe_1() -> None:
    entries = [("sensor.x_probe_10_battery", f"{ADDRESS}_probe_1_battery")]
    assert _cleanup().probe_entity_id_renames(entries, ADDRESS, NAMES) == []


def test_unique_id_casing_does_not_matter() -> None:
    entries = [("sensor.x_probe_3_battery", f"{ADDRESS.lower()}_probe_3_battery")]
    assert _cleanup().probe_entity_id_renames(entries, ADDRESS, NAMES) == [("sensor.x_probe_3_battery", "sensor.x_probe_w_battery")]
