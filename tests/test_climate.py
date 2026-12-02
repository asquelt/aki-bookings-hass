"""Climate before a session: when to heat or cool, and switching it off again when nobody comes."""
from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import async_capture_events, async_fire_time_changed

from custom_components.aki_bookings.planner import parse_bookings, precondition_booking, precondition_mode

from .conftest import LOCK, NOW, booking

KLIMA = "climate.klima"
THERMO = "sensor.temperatura_studio_temperatura"
OPTIONS = {"dry_run": True, "climate_enabled": True, "climate_entity": KLIMA}
SENSOR = "sensor.rezerwacje_studia_climate_before_session"
START = NOW + timedelta(minutes=40)


def test_heat_below_cool_above_nothing_in_between():
    assert precondition_mode(18.9, 19, 24) == "heat"
    assert precondition_mode(19, 19, 24) is None and precondition_mode(24, 19, 24) is None
    assert precondition_mode(24.1, 19, 24) == "cool"


def test_only_a_confirmed_booking_about_to_start_counts():
    bookings, _ = parse_bookings([booking(start=START), booking("ZZ99ZZ", NOW + timedelta(minutes=20), code="b", status="cancelled")])
    lead = timedelta(minutes=30)
    ref = lambda **kw: getattr(precondition_booking(bookings, NOW + timedelta(**kw), lead), "ref", None)  # noqa: E731
    assert ref(minutes=9) is None  # 31 minutes to go; the cancelled one never counts
    assert ref(minutes=10) == "AB12CD" and ref(minutes=39) == "AB12CD"
    assert ref(minutes=40) is None  # the session has begun


class FakeThermostat:
    def __init__(self, hass: HomeAssistant, room: float) -> None:
        self.hass = hass
        self.calls: list[tuple] = []
        self.fail = 0
        self.attrs = {"hvac_modes": ["off", "auto", "cool", "dry", "heat", "fan_only"], "current_temperature": 20.0}
        hass.states.async_set(KLIMA, "off", self.attrs)
        hass.states.async_set(THERMO, str(room))
        hass.services.async_register("climate", "set_hvac_mode", self._mode)
        hass.services.async_register("climate", "set_temperature", self._temperature)

    async def _mode(self, call: ServiceCall) -> None:
        if self.fail:
            self.fail -= 1
            raise HomeAssistantError("thermostat offline")
        self.calls.append(("mode", call.data["hvac_mode"]))
        self.hass.states.async_set(KLIMA, call.data["hvac_mode"], self.attrs)

    async def _temperature(self, call: ServiceCall) -> None:
        self.calls.append(("target", call.data["temperature"]))


@pytest.fixture(autouse=True)
def _time(freezer):
    freezer.move_to(NOW)


async def start(hass, entry, options=OPTIONS):
    hass.config_entries.async_update_entry(entry, options=options)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data.climate


async def minutes(hass, freezer, count):
    for _ in range(count):
        freezer.tick(timedelta(minutes=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_cold_room_is_heated_half_an_hour_before_and_switched_off_when_nobody_comes(hass, entry, lock, feed, freezer):
    klima = FakeThermostat(hass, 17.5)
    feed.set([booking(start=START)])
    started, stopped = async_capture_events(hass, "aki_bookings_climate_started"), async_capture_events(hass, "aki_bookings_climate_stopped")
    manager = await start(hass, entry)
    await minutes(hass, freezer, 9)
    assert klima.calls == [] and hass.states.get(SENSOR).state == "idle"
    await minutes(hass, freezer, 2)
    assert klima.calls == [("mode", "heat"), ("target", 24.0)]
    assert started[0].data == {"booking_id": "id-AB12CD", "ref": "AB12CD", "mode": "heat", "temperature": 17.5, "target": 24.0}
    state = hass.states.get(SENSOR)
    assert state.state == "heat" and state.attributes["temperature"] == 17.5 and state.attributes["temperature_sensor"] == THERMO

    hass.states.async_set(THERMO, "30")  # whatever happens later, the decision is not taken twice
    await minutes(hass, freezer, 58)
    assert len(klima.calls) == 2 and not stopped  # 29 minutes into the session: still waiting for the client
    await minutes(hass, freezer, 2)
    assert klima.calls[-1] == ("mode", "off") and stopped[0].data["reason"] == "no_show" and stopped[0].data["ref"] == "AB12CD"
    assert manager.last["outcome"] == "no_show"
    await minutes(hass, freezer, 30)
    assert len(klima.calls) == 3


async def test_warm_room_is_cooled_and_stays_on_when_the_door_was_opened(hass, entry, lock, feed, freezer):
    klima = FakeThermostat(hass, 26)
    feed.set([booking(start=START)])
    stopped = async_capture_events(hass, "aki_bookings_climate_stopped")
    manager = await start(hass, entry)
    await minutes(hass, freezer, 11)
    assert klima.calls == [("mode", "cool"), ("target", 20.0)]
    await minutes(hass, freezer, 25)
    hass.states.async_set(LOCK, "unlocked")
    await hass.async_block_till_done(wait_background_tasks=True)
    hass.states.async_set(LOCK, "locked")
    await minutes(hass, freezer, 90)
    assert len(klima.calls) == 2 and not stopped and manager.decided["id-AB12CD"]["outcome"] == "arrived"


async def test_a_comfortable_room_is_left_alone(hass, entry, lock, feed, freezer):
    klima = FakeThermostat(hass, 21)
    feed.set([booking(start=START)])
    manager = await start(hass, entry)
    await minutes(hass, freezer, 80)
    assert klima.calls == [] and manager.last["state"] == "not_needed" and manager.last["temperature"] == 21.0


async def test_a_cancelled_booking_switches_it_off_at_once_but_not_a_thermostat_changed_by_hand(hass, entry, lock, feed, freezer):
    klima = FakeThermostat(hass, 15)
    feed.set([booking(start=START)])
    stopped = async_capture_events(hass, "aki_bookings_climate_stopped")
    manager = await start(hass, entry)
    await minutes(hass, freezer, 11)
    feed.set([booking(start=START, status="cancelled")])
    await entry.runtime_data.async_refresh()
    await minutes(hass, freezer, 1)
    assert klima.calls[-1] == ("mode", "off") and stopped[0].data["reason"] == "cancelled"

    feed.set([booking("ZZ99ZZ", NOW + timedelta(minutes=52), code="b")])
    await entry.runtime_data.async_refresh()
    await minutes(hass, freezer, 12)
    assert klima.calls[-2:] == [("mode", "heat"), ("target", 24.0)]
    hass.states.async_set(KLIMA, "fan_only", klima.attrs)  # the operator looked in and set it otherwise
    await minutes(hass, freezer, 70)
    assert klima.calls[-1] == ("target", 24.0) and len(stopped) == 1 and manager.decided["id-ZZ99ZZ"]["outcome"] == "changed_by_hand"


async def test_it_waits_for_the_session_in_progress_and_retries_a_thermostat_that_refuses(hass, entry, lock, feed, freezer):
    klima = FakeThermostat(hass, 12)
    feed.set([booking(hours=1), booking("ZZ99ZZ", NOW + timedelta(minutes=75), code="b")])
    failed = async_capture_events(hass, "aki_bookings_climate_failed")
    manager = await start(hass, entry)
    await minutes(hass, freezer, 59)
    assert klima.calls == [] and manager.decided["id-ZZ99ZZ"]["waiting"] == "a session is in progress"
    klima.fail = 2
    await minutes(hass, freezer, 4)
    assert klima.calls == [("mode", "heat"), ("target", 24.0)] and manager.decided["id-ZZ99ZZ"]["tries"] == 3 and not failed

    hass.states.async_set(KLIMA, "unavailable")
    feed.set([booking("CC33CC", NOW + timedelta(hours=5), code="c")])
    await entry.runtime_data.async_refresh()
    await minutes(hass, freezer, 5 * 60 - 60)
    assert failed[-1].data["ref"] == "CC33CC" and failed[-1].data["error"] == "the thermostat is unavailable"
    assert manager.last["state"] == "missed"


async def test_switched_off_it_touches_nothing_and_the_options_are_checked(hass, entry, lock, feed, freezer):
    klima = FakeThermostat(hass, 10)
    feed.set([booking(start=START)])
    manager = await start(hass, entry, {"dry_run": True})
    await minutes(hass, freezer, 45)
    assert klima.calls == [] and manager.decided == {} and hass.states.get(SENSOR).state == "idle"

    async def submit(**data):
        base = {"climate_enabled": True, "climate_entity": KLIMA, "climate_lead_minutes": 30.0, "climate_heat_below": 19.0, "climate_heat_target": 24.0,
                "climate_cool_above": 24.0, "climate_cool_target": 20.0, "climate_no_show_minutes": 30.0}
        menu = await hass.config_entries.options.async_init(entry.entry_id)
        form = await hass.config_entries.options.async_configure(menu["flow_id"], {"next_step_id": "climate"})
        return await hass.config_entries.options.async_configure(form["flow_id"], {k: v for k, v in {**base, **data}.items() if v is not None})

    assert (await submit(climate_entity=None))["errors"] == {"climate_entity": "thermostat_missing"}
    assert (await submit(climate_heat_below=25.0))["errors"] == {"climate_cool_above": "thresholds_overlap"}
    await submit(climate_heat_below=18.5, climate_heat_target=27.0, climate_sensor=None)  # a target above the cooling threshold is the operator's call
    await hass.async_block_till_done()
    options = entry.options
    assert options["climate_heat_below"] == 18.5 and options["climate_heat_target"] == 27.0 and options["climate_lead_minutes"] == 30 and options["dry_run"] is True
    assert options["climate_sensor"] == "" and entry.runtime_data.climate.sensor_id is None  # emptied: the thermostat's own reading
