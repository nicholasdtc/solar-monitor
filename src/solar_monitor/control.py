"""The only code that writes to the inverter. It can change one TOU period, or one of the few settings in SETTINGS.

A change can set a period's times, days, months, cut-off, power and whether it's on. Never its type
or whether it charges or discharges: those are kept from what the inverter holds.

A setting is a single number in a single register: Backup mode's switch, the two levels the battery
stops discharging at, and the level it stops charging at. set_setting changes one of those the same
careful way, with the steps that only make sense for a period left out.

Protecting the equipment comes first, so every change to a period goes the same way:

1. Read the period again, and stop if it isn't what the person was looking at.
2. Make the new bytes from exactly what was read, with only what was asked for different.
3. Decode them separately, and stop unless every field says what was intended.
4. Read the other periods, and stop if this one would newly overlap one that's on.
5. Log the attempt before sending it, so even a crash leaves a record and the old value for undo.
6. Send the whole period, which is how the library writes one. Not set_operation_mode, which
   overwrites the first period and disables the others.
7. Read it back and compare every byte. A difference is reported, and never retried by itself.

A one-off charge (start_charge, stop_charge) uses the inverter's own fast charge registers, which SEMS+
calls Immediate Charging. The inverter stops it at its stop level but leaves the switch on, so the
collector switches it off (watch_charge): when its time is up, or once the battery has stopped charging.
That stop is the one write retried by itself, at most once a minute, because leaving it on is the risk.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from dataclasses import dataclass

import goodwe
from goodwe.sensor import EcoModeV2

from solar_monitor import db
from solar_monitor.schedule import (
    ALL_MONTHS,
    EVERY_DAY,
    HIGHEST_CUTOFF,
    LOWEST_CUTOFF,
    PERIOD_LAYOUT,
    TIME_PERIODS,
    days_meant,
    decode,
    describe_changes,
    describe_period,
    is_empty,
    months_meant,
    period_bytes,
    read_setting,
)

READ_BACK_TRIES = 4
READ_BACK_WAIT_SECONDS = 1  # The inverter may take a moment to show a change.
LOWEST_PERCENT, HIGHEST_PERCENT = 1, 100
MINUTES_A_DAY = 24 * 60
MINUTES_A_WEEK = 7 * MINUTES_A_DAY


class Refused(Exception):
    """Nothing was sent to the inverter. The message is for the person who asked."""


class Unconfirmed(Exception):
    """Something was sent, and the read-back doesn't show it arrived. The message is for the person who asked."""


@dataclass(frozen=True)
class Wanted:
    """A TOU period as someone asked for it. Its type and direction aren't here, because they never change."""

    on: bool
    start: tuple[int, int]  # Hour and minute.
    end: tuple[int, int]  # The same as the start or earlier means the next day.
    day_bits: int  # Bit 0 is Sunday.
    month_bits: int  # Bit 0 is January.
    cutoff_soc: int
    percent: int


def _out_of_range(wanted: Wanted, held_cutoff: int) -> str | None:
    """What's wrong with the request, if anything. A cut-off that isn't being changed may stay as it is."""
    for hour, minute in (wanted.start, wanted.end):
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return "A time has to be from 00:00 to 23:59"
    if wanted.start == wanted.end:
        return "The start and end can't be the same"
    if not 1 <= wanted.day_bits <= EVERY_DAY:
        return "It has to run on at least one day"
    if not 1 <= wanted.month_bits <= ALL_MONTHS:
        return "It has to run in at least one month"
    if not LOWEST_PERCENT <= wanted.percent <= HIGHEST_PERCENT:
        return f"The power has to be from {LOWEST_PERCENT} to {HIGHEST_PERCENT}%"
    if wanted.cutoff_soc != held_cutoff and not LOWEST_CUTOFF <= wanted.cutoff_soc <= HIGHEST_CUTOFF:
        return f"The cut-off has to be from {LOWEST_CUTOFF} to {HIGHEST_CUTOFF}%"
    return None


def _build(group: EcoModeV2, wanted: Wanted) -> bytes:
    """The period's new bytes. Anything that means the same as before keeps the bytes it had."""
    kind = group.get_schedule_type()
    was_on = group.on_off < 0
    on_off = group.on_off if wanted.on == was_on else (-1 - kind.value if wanted.on else kind.value)
    day_bits = group.day_bits if days_meant(group.day_bits) == wanted.day_bits else wanted.day_bits
    month_bits = group.month_bits if months_meant(group.month_bits) == wanted.month_bits else wanted.month_bits
    if wanted.percent == abs(group.get_power()):
        power = group.power
    else:
        power = kind.encode_power(wanted.percent)  # In the units this type uses.
        power = -power if group.power < 0 else power
    return PERIOD_LAYOUT.pack(*wanted.start, *wanted.end, on_off, day_bits, power, wanted.cutoff_soc, month_bits)


def _double_check(old: bytes, new: bytes, wanted: Wanted) -> None:
    try:
        before, after = decode(old), decode(new)
        good = (
            len(new) == len(old)
            and after.get_schedule_type() == before.get_schedule_type()
            and before.power != 0
            and after.power != 0
            and (after.power < 0) == (before.power < 0)
            and (after.on_off < 0) == wanted.on
            and (after.start_h, after.start_m) == wanted.start
            and (after.end_h, after.end_m) == wanted.end
            and days_meant(after.day_bits) == wanted.day_bits
            and months_meant(after.month_bits) == wanted.month_bits
            and after.soc == wanted.cutoff_soc
            and abs(after.get_power()) == wanted.percent
            and not is_empty(after)
        )
    except ValueError:  # The library won't decode values outside what a period can hold.
        good = False
    if not good:
        raise Refused(f"The new value didn't check out ({old.hex()} to {new.hex()}), so nothing was sent.")


def _minutes(period: EcoModeV2) -> set[int]:
    """The minutes of the week a period covers. One that ends the next day belongs to the day it starts on."""
    begin = period.start_h * 60 + period.start_m
    finish = period.end_h * 60 + period.end_m
    if finish <= begin:
        finish += MINUTES_A_DAY
    days = days_meant(period.day_bits)
    return {
        (day * MINUTES_A_DAY + minute) % MINUTES_A_WEEK
        for day in range(7)
        if days & (1 << day)
        for minute in range(begin, finish)
    }


def _when(period: EcoModeV2) -> tuple[object, ...]:
    """Whether a period is on, and when it runs."""
    return (
        period.on_off < 0,
        period.start_h,
        period.start_m,
        period.end_h,
        period.end_m,
        days_meant(period.day_bits),
        months_meant(period.month_bits),
    )


def _overlaps(period: EcoModeV2, other: EcoModeV2) -> bool:
    shared_months = months_meant(period.month_bits) & months_meant(other.month_bits)
    return bool(shared_months) and bool(_minutes(period) & _minutes(other))


async def _check_overlaps(inverter: goodwe.Inverter, slot: int, old: bytes, new: bytes) -> None:
    """Refuse a change that makes this period overlap another that's on. One that already did may stay so.

    Which of two overlapping periods the inverter follows isn't known, so it's kept from happening.
    """
    before, after = decode(old), decode(new)
    if after.on_off >= 0 or _when(after) == _when(before):  # Off, or on at the same times as before.
        return
    for other_slot in range(1, TIME_PERIODS + 1):
        if other_slot == slot:
            continue
        group = await read_setting(inverter, f"eco_mode_{other_slot}")
        shown = describe_period(other_slot, group)
        if shown["state"] == "unreadable":
            raise Refused(f"Couldn't read programme {other_slot} to check this doesn't overlap it, so nothing was sent.")
        if shown["state"] != "on" or not isinstance(group, EcoModeV2):
            continue
        other = decode(period_bytes(group))  # A copy: the library reuses its object.
        if _overlaps(after, other) and not (before.on_off < 0 and _overlaps(before, other)):
            raise Refused(
                f"This would overlap programme {other_slot} ({shown['start']} to {shown['end']}), which is on, "
                "so nothing was sent."
            )


async def _read_back(inverter: goodwe.Inverter, slot: int, wanted: bytes) -> bytes | None:
    """What the period holds at the last look, or None if that look couldn't read it."""
    held = None
    for _ in range(READ_BACK_TRIES):
        await asyncio.sleep(READ_BACK_WAIT_SECONDS)
        group = await read_setting(inverter, f"eco_mode_{slot}")
        held = period_bytes(group) if isinstance(group, EcoModeV2) else None
        if held == wanted:
            break
    return held


async def send_period(
    inverter: goodwe.Inverter, conn: sqlite3.Connection, slot: int, old: bytes, new: bytes, by: db.Who | None = None
) -> None:
    """Log, send and read back. Raises Unconfirmed unless the inverter ends up holding `new`."""
    write_id = db.add_inverter_write(
        conn, slot, old.hex(), new.hex(), abs(decode(old).get_power()), abs(decode(new).get_power()), by
    )
    failure = ""
    try:
        await inverter.write_setting(f"eco_mode_{slot}", new)
    except Exception as error:  # Only the read-back can tell: a reply can be lost after the write arrived.
        failure = f" Sending it failed with {type(error).__name__}: {error}."

    held = await _read_back(inverter, slot, new)
    if held == new:
        db.finish_inverter_write(conn, write_id, "confirmed", held.hex())
        return
    if held is None:
        db.finish_inverter_write(conn, write_id, "unknown", None)
        raise Unconfirmed(
            f"Couldn't read the programme back, so it isn't known whether the change arrived.{failure} "
            "Check it in SEMS+ before relying on it."
        )
    if held == old:
        db.finish_inverter_write(conn, write_id, "not_applied", held.hex())
        raise Unconfirmed(f"The inverter still holds the old value, so nothing changed.{failure}")
    db.finish_inverter_write(conn, write_id, "mismatch", held.hex())
    raise Unconfirmed(
        f"The inverter holds something other than what was sent: it had {old.hex()}, was sent {new.hex()} "
        f"and now holds {held.hex()}.{failure} Check this programme in SEMS+ before relying on it."
    )


async def set_period(
    inverter: goodwe.Inverter,
    conn: sqlite3.Connection,
    slot: int,
    wanted: Wanted,
    expected: str,
    by: db.Who | None = None,
) -> dict[str, object]:
    """Change one period to what's wanted. `expected` is its bytes in hex, as the person saw them.
    `by` is who asked, for the record."""
    group = await read_setting(inverter, f"eco_mode_{slot}")
    state = describe_period(slot, group)["state"]
    if state == "unreadable":
        raise Refused("Couldn't read this programme from the inverter, so nothing was sent.")
    if state not in ("on", "off") or not isinstance(group, EcoModeV2):
        raise Refused("This one isn't a TOU programme that can be changed from here, so nothing was sent.")
    old = period_bytes(group)
    if old.hex() != expected:
        raise Refused(
            "This programme has changed on the inverter since the page showed it, so nothing was sent. "
            "Check it and try again."
        )
    if group.power == 0:
        raise Refused("This programme's power is 0, which doesn't say whether it charges or discharges, so nothing was sent.")
    problem = _out_of_range(wanted, group.soc)
    if problem:
        raise Refused(f"{problem}, so nothing was sent.")
    new = _build(group, wanted)  # Before any other read: the library reuses `group`.
    if new == old:
        return {"outcome": "unchanged", "changes": []}
    _double_check(old, new, wanted)
    await _check_overlaps(inverter, slot, old, new)
    await send_period(inverter, conn, slot, old, new, by)
    return {"outcome": "confirmed", "changes": describe_changes(old, new)}


@dataclass(frozen=True)
class Setting:
    register: str  # The library's name for it.
    label: str  # How messages name it.


# Everything set_setting may change. Nothing else, so the library's other registers stay out of reach.
SETTINGS = {
    "backup": Setting("backup_mode_enable", "Backup mode"),
    "min_soc": Setting("battery_discharge_depth", "The on-grid floor"),
    "reserve_soc": Setting("battery_discharge_depth_offline", "The power-cut floor"),
    "max_soc": Setting("soc_upper_limit", "The ceiling"),
}
# The one-off charge, SEMS+'s Immediate Charging: a switch, the level the inverter stops it at, and
# its power in % of the inverter's rating. Only start_charge and stop_charge write these, never
# set_setting, so a charge can't be switched on without its checks.
CHARGE_SETTINGS = {
    "charge_on": Setting("fast_charging", "The one-off charge switch"),
    "charge_soc": Setting("fast_charging_soc", "The one-off charge's stop level"),
    "charge_power": Setting("fast_charging_power", "The one-off charge's power"),
}
_REGISTERS = {**SETTINGS, **CHARGE_SETTINGS}
FLOORS = ("min_soc", "reserve_soc")
# The lowest floor this app sets, so the battery is never run flat from here. SEMS+ can still go lower.
LOWEST_FLOOR = 5
HIGHEST_CEILING = 100


async def _read_number(inverter: goodwe.Inverter, name: str) -> int | None:
    """A setting's value, or None unless the inverter gives a whole number that can mean something."""
    value = await read_setting(inverter, _REGISTERS[name].register)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if name == "charge_on":  # 0 is off and 1 on. Anything else (2 has been seen) isn't off.
        return value if value >= 0 else None
    if name == "backup":
        return value if value in (0, 1) else None
    return value if 0 <= value <= 100 else None


async def _setting_problem(inverter: goodwe.Inverter, name: str, value: int) -> str | None:
    """What's wrong with the new value, if anything. The other limits are read again, not taken from the page."""
    if name == "backup":
        return None if value in (0, 1) else "Backup mode can only be on or off"
    if name in FLOORS:
        if value < LOWEST_FLOOR:
            return f"A floor can't be below {LOWEST_FLOOR}% from here"
        ceiling = await _read_number(inverter, "max_soc")
        if ceiling is None:
            return "Couldn't read the ceiling to check the floor stays below it"
        if value >= ceiling:
            return f"A floor has to be below the ceiling, {ceiling}%"
        return None
    if value > HIGHEST_CEILING:
        return f"The ceiling can't be above {HIGHEST_CEILING}%"
    for floor in FLOORS:
        held = await _read_number(inverter, floor)
        if held is None:
            return f"Couldn't read {SETTINGS[floor].label.lower()} to check the ceiling stays above it"
        if value <= held:
            return f"The ceiling has to be above {SETTINGS[floor].label.lower()}, {held}%"
    return None


async def _read_back_number(inverter: goodwe.Inverter, name: str, wanted: int) -> int | None:
    """What the setting holds at the last look, or None if that look couldn't read it."""
    held = None
    for _ in range(READ_BACK_TRIES):
        await asyncio.sleep(READ_BACK_WAIT_SECONDS)
        held = await _read_number(inverter, name)
        if held == wanted:
            break
    return held


async def send_setting(
    inverter: goodwe.Inverter, conn: sqlite3.Connection, name: str, old: int, new: int, by: db.Who | None = None
) -> None:
    """Log, send and read back. Raises Unconfirmed unless the inverter ends up holding `new`."""
    write_id = db.add_setting_write(conn, name, old, new, by)
    failure = ""
    try:
        await inverter.write_setting(_REGISTERS[name].register, new)
    except Exception as error:  # Only the read-back can tell: a reply can be lost after the write arrived.
        failure = f" Sending it failed with {type(error).__name__}: {error}."

    held = await _read_back_number(inverter, name, new)
    if held == new:
        db.finish_setting_write(conn, write_id, "confirmed", held)
        return
    label = _REGISTERS[name].label
    if held is None:
        db.finish_setting_write(conn, write_id, "unknown", None)
        raise Unconfirmed(
            f"Couldn't read {label.lower()} back, so it isn't known whether the change arrived.{failure} "
            "Check it in SEMS+ before relying on it."
        )
    if held == old:
        db.finish_setting_write(conn, write_id, "not_applied", held)
        raise Unconfirmed(f"The inverter still holds the old value, so nothing changed.{failure}")
    db.finish_setting_write(conn, write_id, "mismatch", held)
    raise Unconfirmed(
        f"The inverter holds something other than what was sent: it had {old}, was sent {new} and now holds "
        f"{held}.{failure} Check {label.lower()} in SEMS+ before relying on it."
    )


async def set_setting(
    inverter: goodwe.Inverter,
    conn: sqlite3.Connection,
    name: str,
    value: int,
    expected: int,
    by: db.Who | None = None,
) -> dict[str, object]:
    """Change one setting to `value`. `expected` is what the person saw it hold. `by` is who asked, for the record."""
    if name not in SETTINGS:
        raise KeyError(name)
    label = SETTINGS[name].label
    old = await _read_number(inverter, name)
    if old is None:
        raise Refused(f"Couldn't read {label.lower()} from the inverter, so nothing was sent.")
    if old != expected:
        raise Refused(
            f"{label} has changed on the inverter since the page showed it, so nothing was sent. Check it and try again."
        )
    if value == old:
        return {"outcome": "unchanged", "old": old, "new": value}
    problem = await _setting_problem(inverter, name, value)
    if problem:
        raise Refused(f"{problem}, so nothing was sent.")
    await send_setting(inverter, conn, name, old, value, by)
    return {"outcome": "confirmed", "old": old, "new": value}


# A one-off charge's power, % of the inverter's rating. Below 5% it's too small to tell from the house's
# own draw, which watch_charge needs to do.
CHARGE_LOWEST_PERCENT = 5
CHARGE_LOWEST_MINUTES, CHARGE_HIGHEST_MINUTES = 15, 12 * 60
CHARGING_WATTS = -50  # Battery power above this isn't charging. Negative is charging.
START_GRACE_SECONDS = 120  # How long a charge has to get going before not charging counts.
QUIET_POLLS = 4  # Polls in a row not charging that end a charge.
STOP_RETRY_SECONDS = 60
# How a one-off charge ended.
CHARGE_ENDINGS = {
    "stopped": "Stopped",
    "time": "Time up",
    "target": "Reached its level",
    "idle": "Stopped charging",
    "off": "Switched off elsewhere",
}


async def read_charge(inverter: goodwe.Inverter) -> dict[str, int | None]:
    """The fast charge registers: on (0 is off), the stop level and the power. None for one that can't be read."""
    return {
        "on": await _read_number(inverter, "charge_on"),
        "soc": await _read_number(inverter, "charge_soc"),
        "percent": await _read_number(inverter, "charge_power"),
    }


async def _battery_soc(inverter: goodwe.Inverter) -> int | None:
    try:
        soc = (await inverter.read_runtime_data()).get("battery_soc")
    except Exception:
        return None
    return soc if isinstance(soc, int) and not isinstance(soc, bool) and 0 <= soc <= 100 else None


def _charge_problem(percent: int, target_soc: int, minutes: int) -> str | None:
    if not CHARGE_LOWEST_PERCENT <= percent <= HIGHEST_PERCENT:
        return f"The power has to be from {CHARGE_LOWEST_PERCENT} to {HIGHEST_PERCENT}%"
    if not LOWEST_CUTOFF <= target_soc <= HIGHEST_CUTOFF:
        return f"The stop level has to be from {LOWEST_CUTOFF} to {HIGHEST_CUTOFF}%"
    if not CHARGE_LOWEST_MINUTES <= minutes <= CHARGE_HIGHEST_MINUTES:
        return f"It has to run from {CHARGE_LOWEST_MINUTES} minutes to {CHARGE_HIGHEST_MINUTES // 60} hours"
    return None


async def start_charge(
    inverter: goodwe.Inverter,
    conn: sqlite3.Connection,
    percent: int,
    target_soc: int,
    minutes: int,
    by: db.Who | None = None,
) -> dict[str, object]:
    """Charge the battery from the grid at `percent` of the rating until it's at `target_soc`, for `minutes` at most.

    The power and stop level are written and confirmed first, and the switch only after both are.
    The run is recorded before the switch is sent, so the collector ends it even if the reply is lost.
    """
    problem = _charge_problem(percent, target_soc, minutes)
    if problem:
        raise Refused(f"{problem}, so nothing was sent.")
    held = await read_charge(inverter)
    if held["on"] is None:
        raise Refused("Couldn't read whether a one-off charge is on, so nothing was sent.")
    if held["on"] != 0:
        raise Refused("A one-off charge is already on, so nothing was sent. Stop it first.")
    if held["soc"] is None or held["percent"] is None:
        raise Refused("Couldn't read the one-off charge's settings, so nothing was sent.")
    soc = await _battery_soc(inverter)
    if soc is None:
        raise Refused("Couldn't read the battery's level, so nothing was sent.")
    if target_soc <= soc:
        raise Refused(f"The battery is already at {soc}%, so nothing was sent. Pick a higher stop level.")
    ceiling = await _read_number(inverter, "max_soc")
    if ceiling is None:
        raise Refused("Couldn't read the ceiling to check the stop level is below it, so nothing was sent.")
    if target_soc > ceiling:
        raise Refused(f"The stop level can't be above the ceiling, {ceiling}%, so nothing was sent.")

    db.finish_charge_runs(conn, "off")  # One switched off elsewhere before the collector saw it.
    if held["percent"] != percent:
        await send_setting(inverter, conn, "charge_power", held["percent"], percent, by)
    if held["soc"] != target_soc:
        await send_setting(inverter, conn, "charge_soc", held["soc"], target_soc, by)
    db.add_charge_run(conn, int(time.time()) + minutes * 60, percent, target_soc, by)
    await send_setting(inverter, conn, "charge_on", 0, 1, by)
    return {"outcome": "confirmed", "soc": soc}


async def stop_charge(
    inverter: goodwe.Inverter, conn: sqlite3.Connection, by: db.Who | None = None, how: str = "stopped"
) -> dict[str, object]:
    """Switch the one-off charge off, whoever started it, and end the run on record."""
    on = await _read_number(inverter, "charge_on")
    if on is None:
        raise Refused("Couldn't read whether a one-off charge is on, so nothing was sent.")
    if on == 0:
        db.finish_charge_runs(conn, "off" if how == "stopped" else how)
        return {"outcome": "unchanged"}
    await send_setting(inverter, conn, "charge_on", on, 0, by)
    db.finish_charge_runs(conn, how)
    return {"outcome": "confirmed"}


@dataclass
class ChargeWatch:
    """What watch_charge keeps between polls."""

    held: dict[str, int | None] | None = None  # The registers at the last read.
    read_at: float = 0
    quiet: int = 0  # Polls in a row the battery wasn't charging.
    tried_stop_at: float = 0
    problem: str | None = None  # Why the last stop by the collector failed, until one works.


async def watch_charge(
    inverter: goodwe.Inverter,
    conn: sqlite3.Connection,
    readings: dict[str, object],
    watch: ChargeWatch,
    every: float,
    now: float | None = None,
) -> dict[str, object]:
    """Run each poll. Ends a charge this app started once its time is up or the battery stops charging,
    and returns its state for the page. The registers are read every poll while a charge may be on,
    and every `every` seconds otherwise. A charge started elsewhere is shown, never switched off from here."""
    now = time.time() if now is None else now
    run = db.active_charge_run(conn)
    maybe_on = watch.held is None or watch.held["on"] != 0
    if run is not None or maybe_on or now - watch.read_at >= every:
        watch.held = await read_charge(inverter)
        watch.read_at = now
    if run is None:
        watch.quiet = 0
    elif watch.held["on"] == 0:  # Switched off elsewhere, or the switch never arrived.
        db.finish_charge_runs(conn, "off")
        watch.quiet = 0
    else:
        how = _ending(run, watch, readings, now)
        if how and now - watch.tried_stop_at >= STOP_RETRY_SECONDS:
            watch.tried_stop_at = now
            try:
                await stop_charge(inverter, conn, None, how)
                watch.problem = None
                watch.quiet = 0
            except (Refused, Unconfirmed) as error:
                watch.problem = str(error)
            watch.held = await read_charge(inverter)
    return charge_status(conn, watch)


def charge_status(conn: sqlite3.Connection, watch: ChargeWatch) -> dict[str, object]:
    """What the page shows: the registers as last read, the latest run, and a failed stop."""
    return {
        **(watch.held or {"on": None, "soc": None, "percent": None}),
        "read_at": int(watch.read_at),
        "run": db.active_charge_run(conn) or db.latest_charge_run(conn),
        "problem": watch.problem,
    }


def _ending(run: dict[str, object], watch: ChargeWatch, readings: dict[str, object], now: float) -> str | None:
    """How a running charge should end now, or None to let it run. An unreadable switch never ends one."""
    if watch.held["on"] is None:
        return None
    if now >= run["ends_at"]:
        return "time"
    power = readings.get("pbattery1")
    readable = isinstance(power, (int, float)) and not isinstance(power, bool)
    if readable and now - run["started"] >= START_GRACE_SECONDS and power > CHARGING_WATTS:
        watch.quiet += 1
    else:
        watch.quiet = 0
    if watch.quiet < QUIET_POLLS:
        return None
    soc = readings.get("battery_soc")
    # The level can touch the stop level only briefly before it settles, so a point below counts.
    return "target" if isinstance(soc, int) and soc >= run["target_soc"] - 1 else "idle"
