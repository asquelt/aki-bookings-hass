"""Warm or cool the studio before a session.

Some time before a confirmed booking starts (30 minutes by default) the room temperature is read
once: below the heating threshold the thermostat is put to heat, above the cooling threshold to
cool, each with its own target. In between nothing is touched. The decision is made once per
booking, so whatever the operator sets by hand afterwards stays.

What was switched on is switched off again when nobody comes: the door lock was not opened (and
recording mode not switched on) until some time after the start, or the booking was cancelled.
The lock is the witness because the room's presence sensors are without power while the studio
is closed. A thermostat somebody has changed by hand since is left alone.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import iso
from .const import (
    CONF_LOCK,
    DEFAULT_CLIMATE_LEAD,
    DEFAULT_CLIMATE_NO_SHOW,
    DEFAULT_CLIMATE_SENSOR,
    DEFAULT_COOL_ABOVE,
    DEFAULT_COOL_TARGET,
    DEFAULT_GUARD,
    DEFAULT_HEAT_BELOW,
    DEFAULT_HEAT_TARGET,
    DOMAIN,
    EVENT_CLIMATE_FAILED,
    EVENT_CLIMATE_STARTED,
    EVENT_CLIMATE_STOPPED,
    OPT_CLIMATE_ENABLED,
    OPT_CLIMATE_ENTITY,
    OPT_CLIMATE_LEAD,
    OPT_CLIMATE_NO_SHOW,
    OPT_CLIMATE_SENSOR,
    OPT_COOL_ABOVE,
    OPT_COOL_TARGET,
    OPT_GUARD,
    OPT_HEAT_BELOW,
    OPT_HEAT_TARGET,
)
from .planner import COOL, HEAT, parse_dt, precondition_booking, precondition_mode

_LOGGER = logging.getLogger(__name__)

TICK = timedelta(seconds=60)
MAX_TRIES = 3  # thermostat calls per booking; then the operator is told
KEEP = timedelta(days=1)  # how long a finished decision stays in the store

WAITING, NOT_NEEDED, FAILED, MISSED, SKIPPED = "waiting", "not_needed", "failed", "missed", "skipped"
BUSY = "a session is in progress"
ARRIVED, NO_SHOW, CANCELLED, CHANGED, UNKNOWN = "arrived", "no_show", "cancelled", "changed_by_hand", "unknown"
DOOR_OPEN = ("unlocked", "unlocking", "open", "opening")


class ClimateManager:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, coordinator) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.climate")
        self.decided: dict[str, dict] = {}  # booking id -> what was decided for it (or what it waits for)
        self.last: dict | None = None  # the latest finished decision, for the sensor
        self._lock = asyncio.Lock()
        self._unsubs: list[CALLBACK_TYPE] = []

    # ---- options ------------------------------------------------------------------------------

    def _opt(self, key: str, default: float) -> float:
        value = self.entry.options.get(key)
        return float(default if value is None else value)

    @property
    def enabled(self) -> bool:
        return bool(self.entry.options.get(OPT_CLIMATE_ENABLED, False)) and bool(self.entity_id)

    @property
    def entity_id(self) -> str | None:
        return self.entry.options.get(OPT_CLIMATE_ENTITY) or None

    @property
    def sensor_id(self) -> str | None:
        """The room thermometer. An emptied option, or a default that does not exist here, means the thermostat's own reading."""
        if OPT_CLIMATE_SENSOR in self.entry.options:
            return self.entry.options[OPT_CLIMATE_SENSOR] or None
        return DEFAULT_CLIMATE_SENSOR if self.hass.states.get(DEFAULT_CLIMATE_SENSOR) is not None else None

    @property
    def lead(self) -> timedelta:
        return timedelta(minutes=self._opt(OPT_CLIMATE_LEAD, DEFAULT_CLIMATE_LEAD))

    @property
    def no_show(self) -> timedelta | None:
        minutes = self._opt(OPT_CLIMATE_NO_SHOW, DEFAULT_CLIMATE_NO_SHOW)
        return timedelta(minutes=minutes) if minutes > 0 else None

    @property
    def _witnesses(self) -> list[str]:
        """Entities that show somebody is in: the door lock and recording mode."""
        return [e for e in (self.entry.data.get(CONF_LOCK), self.entry.options.get(OPT_GUARD, DEFAULT_GUARD)) if e]

    @property
    def settings(self) -> dict[str, float]:
        return {
            "heat_below": self._opt(OPT_HEAT_BELOW, DEFAULT_HEAT_BELOW),
            "heat_target": self._opt(OPT_HEAT_TARGET, DEFAULT_HEAT_TARGET),
            "cool_above": self._opt(OPT_COOL_ABOVE, DEFAULT_COOL_ABOVE),
            "cool_target": self._opt(OPT_COOL_TARGET, DEFAULT_COOL_TARGET),
        }

    # ---- lifecycle ----------------------------------------------------------------------------

    async def async_start(self) -> None:
        data = await self._store.async_load() or {}
        self.decided, self.last = data.get("decided") or {}, data.get("last")
        if not self.enabled:
            return
        self._unsubs.append(async_track_time_interval(self.hass, self._wake, TICK))
        self._unsubs.append(self.coordinator.async_add_listener(self._wake))  # a booking appeared or moved
        self._unsubs.append(async_track_state_change_event(self.hass, self._witnesses, self._witness_changed))

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    @callback
    def _wake(self, _now: datetime | None = None) -> None:
        if self.enabled and not self._lock.locked() and self.pending(dt_util.utcnow()):
            self.entry.async_create_background_task(self.hass, self.async_run(), f"{DOMAIN} climate")

    def _someone_in(self) -> bool:
        lock, guard = self.entry.data.get(CONF_LOCK), self.entry.options.get(OPT_GUARD, DEFAULT_GUARD)
        return self._state(lock) in DOOR_OPEN or (bool(guard) and self._state(guard) == "on")

    def _state(self, entity_id: str | None) -> str | None:
        state = self.hass.states.get(entity_id) if entity_id else None
        return state.state if state else None

    @callback
    def _witness_changed(self, _event: Event) -> None:
        """The door was opened or a take started: whoever we warmed the room for is here."""
        if not self._someone_in():
            return
        watched = [rec for rec in self.decided.values() if rec.get("watch")]
        for rec in watched:
            rec.update(watch=False, outcome=ARRIVED)
        if watched:
            self.entry.async_create_background_task(self.hass, self._save(), f"{DOMAIN} climate save")

    async def _save(self) -> None:
        await self._store.async_save({"decided": self.decided, "last": self.last})

    # ---- views --------------------------------------------------------------------------------

    def _wanted(self, now: datetime):
        return precondition_booking(self.coordinator.bookings, now, self.lead)

    def record(self, now: datetime) -> dict | None:
        """The decision for the booking that is about to start, if there is one."""
        wanted = self._wanted(now)
        return self.decided.get(wanted.id) if wanted else None

    def pending(self, now: datetime) -> bool:
        wanted = self._wanted(now)
        if wanted and self.decided.get(wanted.id, {}).get("state", WAITING) == WAITING:
            return True
        return any(rec.get("watch") or self._over(rec, now) for rec in self.decided.values())

    @staticmethod
    def _over(rec: dict, now: datetime) -> bool:
        """Still waiting although the session has begun, or finished long enough ago to forget."""
        start = parse_dt(rec["start"])
        return (rec["state"] == WAITING and start <= now) or start + KEEP <= now

    # ---- the loop -----------------------------------------------------------------------------

    async def async_run(self) -> None:
        async with self._lock:
            before = repr((self.decided, self.last))
            try:
                await self._step(dt_util.utcnow())
            except Exception:  # noqa: BLE001 - one bad pass must not stop the loop
                _LOGGER.exception("Climate pass failed")
            if repr((self.decided, self.last)) != before:
                await self._save()
                self.coordinator.async_update_listeners()

    async def _step(self, now: datetime) -> None:
        for booking_id, rec in list(self.decided.items()):
            booking = self.coordinator.booking(booking_id)
            if rec["state"] == WAITING and (booking is None or not booking.confirmed):
                del self.decided[booking_id]  # cancelled before anything was done
            elif rec["state"] == WAITING and parse_dt(rec["start"]) <= now:
                # The window passed without a decision. Another client being in is no fault.
                if rec.get("waiting") == BUSY:
                    self._finish(rec, now, SKIPPED)
                else:
                    self._finish(rec, now, MISSED, error=rec.get("waiting") or rec.get("error") or "no decision before the session began")
                    self._fire(EVENT_CLIMATE_FAILED, rec, error=rec["error"])
                    _LOGGER.warning("Studio climate was not prepared for booking %s: %s", rec["ref"], rec["error"])
            elif parse_dt(rec["start"]) + KEEP <= now:
                del self.decided[booking_id]

        for rec in [r for r in self.decided.values() if r.get("watch")]:
            await self._watch(rec, now)

        wanted = self._wanted(now)
        if wanted is None:
            return
        rec = self.decided.get(wanted.id)
        if rec is None:
            rec = self.decided[wanted.id] = {"booking_id": wanted.id, "ref": wanted.ref, "state": WAITING, "tries": 0}
        rec["start"] = iso(wanted.start)  # follows a booking that was moved
        if rec["state"] != WAITING:
            return

        rec["waiting"] = self._blocked()
        if rec["waiting"]:
            return
        temperature = self._temperature()
        settings = self.settings
        mode = precondition_mode(temperature, settings["heat_below"], settings["cool_above"])
        if mode is None:
            self._finish(rec, now, NOT_NEEDED, temperature=temperature)
            _LOGGER.info("Studio is at %.1f° before booking %s: nothing to do", temperature, wanted.ref)
            return
        target = settings["heat_target"] if mode == HEAT else settings["cool_target"]
        rec["tries"] += 1
        try:
            await self._set(mode, target)
        except Exception as err:  # noqa: BLE001 - refused by the thermostat, integration down
            rec["error"] = str(err) or type(err).__name__
            _LOGGER.warning("Thermostat not set for booking %s (attempt %d): %s", wanted.ref, rec["tries"], rec["error"])
            if rec["tries"] >= MAX_TRIES:
                self._finish(rec, now, FAILED, error=rec["error"], temperature=temperature, mode=mode, target=target)
                self._fire(EVENT_CLIMATE_FAILED, rec, mode=mode, temperature=temperature, target=target, error=rec["error"])
            return
        self._finish(rec, now, mode, temperature=temperature, mode=mode, target=target)
        if self.no_show is not None:
            rec.update({"watch": True} if not self._someone_in() else {"watch": False, "outcome": ARRIVED})
        self._fire(EVENT_CLIMATE_STARTED, rec, mode=mode, temperature=temperature, target=target)
        _LOGGER.info("Studio is at %.1f° before booking %s: %s to %.1f°", temperature, wanted.ref, mode, target)

    async def _watch(self, rec: dict, now: datetime) -> None:
        """We switched the thermostat on for this booking: switch it off again if nobody comes."""
        booking = self.coordinator.booking(rec["booking_id"])
        grace = self.no_show
        if grace is None:
            rec.update(watch=False)
            return
        if self._someone_in():
            rec.update(watch=False, outcome=ARRIVED)
            return
        if booking is None or not booking.confirmed:
            reason = CANCELLED
        else:
            rec["start"] = iso(booking.start)
            if now < booking.start + grace:
                return
            if self._state(self.entry.data.get(CONF_LOCK)) in (None, "unavailable", "unknown"):
                # Without the lock we cannot tell. Look again until the session is over, then leave it.
                if now >= booking.end:
                    rec.update(watch=False, outcome=UNKNOWN)
                return
            reason = NO_SHOW
        thermostat = self._state(self.entity_id)
        if thermostat != rec["mode"]:
            if thermostat in (None, "unavailable", "unknown") and (booking is None or now < booking.end):
                return  # look again when it is back
            rec.update(watch=False, outcome=CHANGED)  # somebody set it otherwise: theirs now
            return
        rec["off_tries"] = rec.get("off_tries", 0) + 1
        try:
            await self.hass.services.async_call("climate", "set_hvac_mode", {"entity_id": self.entity_id, "hvac_mode": "off"}, blocking=True)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Thermostat not switched off after booking %s (%s, attempt %d): %s", rec["ref"], reason, rec["off_tries"], err)
            if rec["off_tries"] >= MAX_TRIES:
                rec.update(watch=False, outcome=FAILED, error=str(err) or type(err).__name__)
                self.last = dict(rec)
                self._fire(EVENT_CLIMATE_FAILED, rec, mode="off", error=rec["error"])
            return
        rec.update(watch=False, outcome=reason, stopped_at=iso(now))
        self.last = dict(rec)
        self._fire(EVENT_CLIMATE_STOPPED, rec, reason=reason, mode=rec["mode"])
        _LOGGER.info("Thermostat switched off: booking %s, %s", rec["ref"], reason)

    def _finish(self, rec: dict, now: datetime, state: str, **extra: Any) -> None:
        rec.update(state=state, at=iso(now), waiting=None, error=None)
        rec.update(extra)
        self.last = dict(rec)

    def _fire(self, event: str, rec: dict, **extra: Any) -> None:
        self.hass.bus.async_fire(event, {"booking_id": rec["booking_id"], "ref": rec["ref"], **extra})

    # ---- the room -----------------------------------------------------------------------------

    def _blocked(self) -> str | None:
        """Why no decision can be made right now."""
        if self.coordinator.current is not None:
            return BUSY  # whoever is in has the thermostat; we look again when they are done
        thermostat = self.hass.states.get(self.entity_id)
        if thermostat is None or thermostat.state in ("unavailable", "unknown"):
            return "the thermostat is unavailable"
        if self._temperature() is None:
            return "no temperature reading"
        return None

    def _temperature(self) -> float | None:
        sensor = self.sensor_id
        if sensor:
            state = self.hass.states.get(sensor)
            value = state.state if state else None
        else:
            state = self.hass.states.get(self.entity_id)
            value = state.attributes.get("current_temperature") if state else None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    async def _set(self, mode: str, target: float) -> None:
        modes = self.hass.states.get(self.entity_id).attributes.get("hvac_modes") or []
        if mode not in modes:
            raise ValueError(f"the thermostat has no {mode} mode")
        call = self.hass.services.async_call
        await call("climate", "set_hvac_mode", {"entity_id": self.entity_id, "hvac_mode": mode}, blocking=True)
        await call("climate", "set_temperature", {"entity_id": self.entity_id, "temperature": target}, blocking=True)
