"""Tests for the carFridge (Zeekr X, serviceId ZAE) refrigeration box."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import HomeAssistantError

from custom_components.zeekr_ev.climate import ZeekrRefrigerationBoxClimate
from custom_components.zeekr_ev.const import (
    CAR_FRIDGE_SETTLE_SECONDS,
    VTM_COOL_MAX_TEMP,
)
from custom_components.zeekr_ev.coordinator import (
    MAX_PROBE_FAILURES,
    _cacheable_vtm_status,
    _merge_vtm_off_status,
    get_vtm_setting,
    normalize_car_fridge_status,
)
from custom_components.zeekr_ev.entity import setup_refrigeration_box_discovery

from .test_climate import DummyHass, MockCoordinator
from .test_coordinator import _coordinator_with_vehicle, _vehicle_with_journey_log


def _car_fridge_raw(active="1", model="1", temp="4", current="3"):
    """A raw /status/carFridge payload, as captured from an MY26 Zeekr X."""
    return {
        "activeStatus": active,
        "currentTemperature": current,
        "fridgeModel": {
            "model": model,
            "setting": [
                {
                    "model": model,
                    "temp": temp,
                    "operation": active,
                }
            ],
        },
    }


def _empty_vtm(active="1"):
    """What /status/vtm returns on a Zeekr X."""
    return {
        "activeStatus": active,
        "currentTemperature": "",
        "vtmTsActive": "",
        "vtmModel": {"setting": []},
    }


# --------------------------------------------------------------------------
# Normalising and validating the payload
# --------------------------------------------------------------------------


def test_normalize_car_fridge_status():
    status = normalize_car_fridge_status(_car_fridge_raw(model="0", temp="40"))

    assert status["carFridge"] is True
    assert status["activeStatus"] == "1"
    assert status["currentTemperature"] == "3"
    assert status["vtmModel"]["setting"] == [{"model": "0", "temp": "40"}]
    assert get_vtm_setting(status) == {"model": "0", "temp": "40"}


UNUSABLE_CAR_FRIDGE_VALUES: list[Any] = [
    None,
    [],
    {},
    {"fridgeModel": None},
    {"fridgeModel": {"setting": []}},
]


@pytest.mark.parametrize("value", UNUSABLE_CAR_FRIDGE_VALUES)
def test_normalize_car_fridge_status_rejects_unusable(value: Any):
    assert normalize_car_fridge_status(value) is None


@pytest.mark.parametrize(
    "temp,model,usable",
    [
        ("-6", "1", True),  # coolest the app allows
        ("-7", "1", False),
        ("20", "1", True),
        ("21", "1", False),
        ("35", "0", True),
        ("50", "0", True),
        ("51", "0", False),
        ("4", "2", False),  # unknown model
        ("4", None, False),
        (True, "1", False),
    ],
)
def test_car_fridge_setting_validation(temp, model, usable):
    raw = _car_fridge_raw(temp=temp)
    raw["fridgeModel"]["setting"][0]["model"] = model
    status = normalize_car_fridge_status(raw)
    assert (get_vtm_setting(status) is not None) is usable


def test_car_fridge_needs_no_duration_but_vtm_still_does():
    assert get_vtm_setting(normalize_car_fridge_status(_car_fridge_raw())) is not None
    vtm = {
        "activeStatus": "1",
        "vtmTsActive": "false",
        "vtmModel": {"setting": [{"temp": "3"}]},
    }
    assert get_vtm_setting(vtm) is None


def test_car_fridge_cool_floor_is_minus_six_not_minus_fifteen():
    vtm = {
        "activeStatus": "1",
        "vtmTsActive": "false",
        "vtmModel": {"setting": [{"temp": "-10", "duration": "60"}]},
    }
    assert get_vtm_setting(vtm) is not None
    assert (
        get_vtm_setting(normalize_car_fridge_status(_car_fridge_raw(temp="-10")))
        is None
    )


def test_car_fridge_cache_keeps_model_and_flag_but_no_duration():
    status = normalize_car_fridge_status(_car_fridge_raw(model="0", temp="45"))
    cached = _cacheable_vtm_status(status)

    assert cached == {
        "activeStatus": "0",
        "vtmTsActive": "false",
        "carFridge": True,
        "vtmModel": {"setting": [{"model": "0", "temp": "45"}]},
    }
    # An off response with a usable setting is passed through untouched.
    off = normalize_car_fridge_status(_car_fridge_raw(active="0"))
    assert _merge_vtm_off_status(off, cached) is off


# --------------------------------------------------------------------------
# Coordinator discovery
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("vtm_active", ["1", "0"])
async def test_car_fridge_is_discovered_when_vtm_is_empty(vtm_active):
    vehicle = _vehicle_with_journey_log()
    vehicle.get_vtm_status = MagicMock(return_value=_empty_vtm(vtm_active))
    vehicle.get_car_fridge_status = MagicMock(return_value=_car_fridge_raw())
    coordinator = _coordinator_with_vehicle(vehicle)

    try:
        _, first = await coordinator._async_update_vehicle(vehicle)
        _, second = await coordinator._async_update_vehicle(vehicle)

        assert first["vtmStatus"]["carFridge"] is True
        assert second["vtmStatus"]["carFridge"] is True
        assert "VIN1" in coordinator._car_fridge_vins
        # Once identified, only carFridge is polled.
        assert vehicle.get_vtm_status.call_count == 1
        assert vehicle.get_car_fridge_status.call_count == 2
    finally:
        if coordinator._unsub_reset:
            coordinator._unsub_reset()


@pytest.mark.asyncio
async def test_car_fridge_off_state_is_still_usable():
    vehicle = _vehicle_with_journey_log()
    vehicle.get_vtm_status = MagicMock(return_value=_empty_vtm("0"))
    vehicle.get_car_fridge_status = MagicMock(
        return_value=_car_fridge_raw(active="0", model="0", temp="50")
    )
    coordinator = _coordinator_with_vehicle(vehicle)

    try:
        _, data = await coordinator._async_update_vehicle(vehicle)

        assert data["vtmStatus"]["activeStatus"] == "0"
        assert data["vtmStatus"]["vtmModel"]["setting"][0]["temp"] == "50"
    finally:
        if coordinator._unsub_reset:
            coordinator._unsub_reset()


@pytest.mark.asyncio
async def test_car_without_any_fridge_stops_probing_car_fridge():
    vehicle = _vehicle_with_journey_log()
    vehicle.get_vtm_status = MagicMock(return_value=_empty_vtm("0"))
    vehicle.get_car_fridge_status = MagicMock(return_value={})
    coordinator = _coordinator_with_vehicle(vehicle)

    try:
        results = [
            await coordinator._async_update_vehicle(vehicle) for _ in range(6)
        ]

        assert all("vtmStatus" not in data for _, data in results)
        assert vehicle.get_car_fridge_status.call_count == 3
        assert "VIN1" not in coordinator._car_fridge_vins
    finally:
        if coordinator._unsub_reset:
            coordinator._unsub_reset()


@pytest.mark.asyncio
async def test_car_fridge_probe_error_is_retried_not_counted():
    vehicle = _vehicle_with_journey_log()
    vehicle.get_vtm_status = MagicMock(return_value=_empty_vtm("1"))
    vehicle.get_car_fridge_status = MagicMock(
        side_effect=[RuntimeError("offline")] * 5 + [_car_fridge_raw()]
    )
    coordinator = _coordinator_with_vehicle(vehicle)

    try:
        for _ in range(5):
            await coordinator._async_update_vehicle(vehicle)
        _, data = await coordinator._async_update_vehicle(vehicle)

        assert data["vtmStatus"]["carFridge"] is True
    finally:
        if coordinator._unsub_reset:
            coordinator._unsub_reset()


@pytest.mark.asyncio
async def test_car_fridge_permanent_errors_stop_probing():
    """success: false on every call must not make us probe forever."""
    vehicle = _vehicle_with_journey_log()
    vehicle.get_vtm_status = MagicMock(return_value=_empty_vtm("0"))
    vehicle.get_car_fridge_status = MagicMock(side_effect=RuntimeError("failed"))
    coordinator = _coordinator_with_vehicle(vehicle)

    try:
        for _ in range(25):
            await coordinator._async_update_vehicle(vehicle)

        assert vehicle.get_car_fridge_status.call_count == MAX_PROBE_FAILURES
        assert "VIN1" not in coordinator._car_fridge_vins
    finally:
        if coordinator._unsub_reset:
            coordinator._unsub_reset()


@pytest.mark.asyncio
async def test_car_fridge_failure_count_resets_on_success():
    vehicle = _vehicle_with_journey_log()
    vehicle.get_vtm_status = MagicMock(return_value=_empty_vtm("0"))
    answers = ([RuntimeError("x")] * (MAX_PROBE_FAILURES - 1) + [{}]) * 2
    vehicle.get_car_fridge_status = MagicMock(
        side_effect=answers + [_car_fridge_raw()]
    )
    coordinator = _coordinator_with_vehicle(vehicle)

    try:
        for _ in range(len(answers)):
            await coordinator._async_update_vehicle(vehicle)
        _, data = await coordinator._async_update_vehicle(vehicle)

        assert data["vtmStatus"]["carFridge"] is True
    finally:
        if coordinator._unsub_reset:
            coordinator._unsub_reset()


@pytest.mark.asyncio
async def test_vtm_permanent_errors_stop_polling_during_discovery():
    vehicle = _vehicle_with_journey_log()
    vehicle.get_vtm_status = MagicMock(side_effect=RuntimeError("failed"))
    vehicle.get_car_fridge_status = MagicMock()
    coordinator = _coordinator_with_vehicle(vehicle)

    try:
        for _ in range(25):
            await coordinator._async_update_vehicle(vehicle)

        assert vehicle.get_vtm_status.call_count == MAX_PROBE_FAILURES
        assert coordinator._vtm_support["VIN1"] is False
    finally:
        if coordinator._unsub_reset:
            coordinator._unsub_reset()


@pytest.mark.asyncio
async def test_vtm_cars_never_touch_car_fridge():
    vehicle = _vehicle_with_journey_log()
    vehicle.get_vtm_status = MagicMock(
        return_value={
            "activeStatus": "1",
            "currentTemperature": "2.0",
            "vtmTsActive": "false",
            "vtmModel": {"setting": [{"temp": "3.0", "duration": "1440"}]},
        }
    )
    vehicle.get_car_fridge_status = MagicMock()
    coordinator = _coordinator_with_vehicle(vehicle)

    try:
        await coordinator._async_update_vehicle(vehicle)
        await coordinator._async_update_vehicle(vehicle)

        vehicle.get_car_fridge_status.assert_not_called()
        assert not coordinator._car_fridge_vins
    finally:
        if coordinator._unsub_reset:
            coordinator._unsub_reset()


@pytest.mark.asyncio
async def test_car_fridge_flag_is_restored_after_restart():
    vehicle = _vehicle_with_journey_log()
    vehicle.get_vtm_status = MagicMock()
    vehicle.get_car_fridge_status = MagicMock(
        return_value=_car_fridge_raw(active="0")
    )
    coordinator = _coordinator_with_vehicle(vehicle)
    cached = _cacheable_vtm_status(normalize_car_fridge_status(_car_fridge_raw()))
    coordinator._vtm_store.async_load.return_value = {"VIN1": cached}

    try:
        await coordinator.async_init_stats()

        assert "VIN1" in coordinator._car_fridge_vins
        await coordinator._async_update_vehicle(vehicle)
        vehicle.get_vtm_status.assert_not_called()
        vehicle.get_car_fridge_status.assert_called_once()
    finally:
        if coordinator._unsub_reset:
            coordinator._unsub_reset()


# --------------------------------------------------------------------------
# Entities
# --------------------------------------------------------------------------


def _car_fridge_climate(raw=None):
    vin = "VIN1"
    raw = raw or _car_fridge_raw()
    coordinator = MockCoordinator(
        {vin: {"vtmStatus": normalize_car_fridge_status(raw)}}
    )
    vehicle = MagicMock()
    vehicle.get_car_fridge_status.return_value = raw
    vehicle.do_remote_control.return_value = True
    coordinator.vehicles[vin] = vehicle
    climate = ZeekrRefrigerationBoxClimate(coordinator, vin)
    climate.hass = DummyHass()
    climate.hass.async_create_task = MagicMock()
    climate.async_write_ha_state = MagicMock()
    return climate, coordinator, vehicle


def _close_tasks(climate):
    for call in climate.hass.async_create_task.call_args_list:
        call.args[0].close()


def test_car_fridge_climate_properties():
    climate, coordinator, _ = _car_fridge_climate()

    assert climate.available
    assert climate.hvac_mode == HVACMode.COOL
    assert climate.native_current_temperature == 3.0
    assert climate.native_target_temperature == 4.0
    assert climate.min_temp == -6
    assert climate.max_temp == VTM_COOL_MAX_TEMP

    coordinator.data["VIN1"]["vtmStatus"] = normalize_car_fridge_status(
        _car_fridge_raw(model="0", temp="45")
    )
    assert climate.hvac_mode == HVACMode.HEAT
    assert climate.min_temp == 35
    assert climate.max_temp == 50

    coordinator.data["VIN1"]["vtmStatus"]["activeStatus"] = "0"
    assert climate.hvac_mode == HVACMode.OFF


@pytest.mark.asyncio
async def test_car_fridge_sends_the_app_payloads():
    """Payloads match what the official app sends (captured with mitmproxy)."""
    climate, coordinator, vehicle = _car_fridge_climate(
        _car_fridge_raw(active="0", model="1", temp="1")
    )

    # Off -> cool 4 C
    await climate.async_set_hvac_mode(HVACMode.COOL)
    assert vehicle.do_remote_control.call_args.args == (
        "start",
        "ZAE",
        {
            "serviceParameters": [
                {"key": "zae.model", "value": "1"},
                {"key": "temp", "value": "1"},
            ]
        },
    )
    assert climate.hvac_mode == HVACMode.COOL

    # Change setpoint while running
    vehicle.get_car_fridge_status.return_value = _car_fridge_raw(temp="1")
    await climate.async_set_temperature(temperature=2)
    assert vehicle.do_remote_control.call_args.args[2]["serviceParameters"] == [
        {"key": "zae.model", "value": "1"},
        {"key": "temp", "value": "2"},
    ]

    # Cool -> heat uses the explicit heat model and the default heat target
    vehicle.get_car_fridge_status.return_value = _car_fridge_raw(temp="2")
    await climate.async_set_hvac_mode(HVACMode.HEAT)
    assert vehicle.do_remote_control.call_args.args[2]["serviceParameters"] == [
        {"key": "zae.model", "value": "0"},
        {"key": "temp", "value": "50"},
    ]
    assert climate.hvac_mode == HVACMode.HEAT

    # Stop sends the model only, with no temp
    vehicle.get_car_fridge_status.return_value = _car_fridge_raw(
        model="0", temp="50"
    )
    await climate.async_turn_off()
    assert vehicle.do_remote_control.call_args.args == (
        "stop",
        "ZAE",
        {"serviceParameters": [{"key": "zae.model", "value": "0"}]},
    )
    assert coordinator.data["VIN1"]["vtmStatus"]["activeStatus"] == "0"
    assert climate.hvac_mode == HVACMode.OFF

    vehicle.get_vtm_status.assert_not_called()
    _close_tasks(climate)


@pytest.mark.asyncio
async def test_car_fridge_waits_longer_for_the_car_to_confirm(monkeypatch):
    """A start from off can take 15-20 s or more to appear, so hold the state."""
    now = 1000.0
    monkeypatch.setattr("custom_components.zeekr_ev.entity.monotonic", lambda: now)
    climate, coordinator, _ = _car_fridge_climate(
        _car_fridge_raw(active="0", model="1", temp="4")
    )

    await climate.async_turn_on()

    assert coordinator._vtm_pending["VIN1"]["activeStatus"] == (
        "1",
        now + CAR_FRIDGE_SETTLE_SECONDS,
    )
    assert coordinator._vtm_pending["VIN1"]["model"][0] == "1"
    assert CAR_FRIDGE_SETTLE_SECONDS >= 60
    _close_tasks(climate)


@pytest.mark.asyncio
async def test_car_fridge_rejects_failed_command():
    climate, coordinator, vehicle = _car_fridge_climate(
        _car_fridge_raw(active="0")
    )
    vehicle.do_remote_control.return_value = False

    with pytest.raises(HomeAssistantError, match="command failed"):
        await climate.async_turn_on()

    assert coordinator.data["VIN1"]["vtmStatus"]["activeStatus"] == "0"
    assert not coordinator._vtm_pending
    _close_tasks(climate)


@pytest.mark.asyncio
@pytest.mark.parametrize("temperature", [-7, 21, 34])
async def test_car_fridge_rejects_out_of_range_cooling_target(temperature):
    climate, _, vehicle = _car_fridge_climate()

    with pytest.raises(HomeAssistantError, match="Temperature must be between"):
        await climate.async_set_temperature(temperature=temperature)

    vehicle.do_remote_control.assert_not_called()


@pytest.mark.asyncio
async def test_car_fridge_accepts_minus_six():
    climate, _, vehicle = _car_fridge_climate()

    await climate.async_set_temperature(temperature=-6)

    assert vehicle.do_remote_control.call_args.args[2]["serviceParameters"] == [
        {"key": "zae.model", "value": "1"},
        {"key": "temp", "value": "-6"},
    ]
    _close_tasks(climate)


def test_timer_entity_is_skipped_for_car_fridge_but_climate_is_added():
    coordinator = MockCoordinator(
        {
            "X": {"vtmStatus": normalize_car_fridge_status(_car_fridge_raw())},
            "SEVEN": {
                "vtmStatus": {
                    "activeStatus": "1",
                    "currentTemperature": "2.0",
                    "vtmTsActive": "false",
                    "vtmModel": {"setting": [{"temp": "3", "duration": "300"}]},
                }
            },
        }
    )

    def discover(requires_duration):
        entities = []
        setup_refrigeration_box_discovery(
            coordinator,
            MagicMock(),
            MagicMock(),
            entities,
            lambda coord, vin: SimpleNamespace(vin=vin),
            requires_duration=requires_duration,
        )
        return [entity.vin for entity in entities]

    assert discover(requires_duration=False) == ["X", "SEVEN"]
    assert discover(requires_duration=True) == ["SEVEN"]
