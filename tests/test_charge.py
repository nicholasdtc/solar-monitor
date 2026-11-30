"""A one-off charge from the grid: the checks before anything is sent, the order of the writes, the
collector ending it when it's due, the web routes and the page."""

import asyncio
import time

import httpx
import pytest

from solar_monitor import api, auth, config, control, db
from solar_monitor.api import create_app
from solar_monitor.auth import LoginRequired
from solar_monitor.collector import Collector

# As the inverter held them after the live tests: off, stop level 71, power 20%; the ceiling 90%.
HELD = {
    "fast_charging": 0,
    "fast_charging_soc": 71,
    "fast_charging_power": 20,
    "soc_upper_limit": 90,
    "battery_discharge_depth": 20,
    "battery_discharge_depth_offline": 20,
    "backup_mode_enable": 0,
}


class ChargeInverter:
    def __init__(self, soc=60, **held):
        self.held = {**HELD, **held}
        self.runtime = {"battery_soc": soc, "pbattery1": 300}
        self.writes = []
        self.unreadable = set()
        self.ignores = set()  # Registers whose writes don't arrive.
        self.runtime_fails = False

    async def read_setting(self, name):
        if name in self.unreadable or name not in self.held:
            raise ValueError(name)
        return self.held[name]

    async def write_setting(self, name, value):
        self.writes.append((name, value))
        if name not in self.ignores:
            self.held[name] = value

    async def read_runtime_data(self):
        if self.runtime_fails:
            raise TimeoutError
        return dict(self.runtime)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(control, "READ_BACK_WAIT_SECONDS", 0)


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "test.db")
    yield connection
    connection.close()


@pytest.fixture
def inverter():
    return ChargeInverter()


def start(inverter, conn, percent=40, target=80, minutes=120):
    return asyncio.run(control.start_charge(inverter, conn, percent, target, minutes, (1, "user")))


def log(conn):
    rows = conn.execute("SELECT setting, old_value, new_value, outcome, username FROM setting_writes ORDER BY id")
    return [tuple(row) for row in rows]


# Starting.


def test_a_start_writes_the_power_then_the_stop_level_then_the_switch(inverter, conn):
    assert start(inverter, conn)["outcome"] == "confirmed"
    assert inverter.writes == [("fast_charging_power", 40), ("fast_charging_soc", 80), ("fast_charging", 1)]
    assert log(conn) == [
        ("charge_power", 20, 40, "confirmed", "user"),
        ("charge_soc", 71, 80, "confirmed", "user"),
        ("charge_on", 0, 1, "confirmed", "user"),
    ]
    run = db.active_charge_run(conn)
    assert (run["percent"], run["target_soc"], run["username"]) == (40, 80, "user")
    assert run["ends_at"] - run["started"] == 120 * 60


def test_a_value_already_held_is_not_written_again(inverter, conn):
    start(inverter, conn, percent=20, target=71)
    assert inverter.writes == [("fast_charging", 1)]


@pytest.mark.parametrize(
    "percent, target, minutes, why",
    [
        (0, 80, 120, "power has to be from 5"),
        (4, 80, 120, "power has to be from 5"),
        (101, 80, 120, "power has to be from 5"),
        (40, 0, 120, "stop level has to be from 10"),
        (40, 9, 120, "stop level has to be from 10"),
        (40, 101, 120, "stop level has to be from 10"),
        (40, 80, 0, "15 minutes to 12 hours"),
        (40, 80, 721, "15 minutes to 12 hours"),
    ],
)
def test_out_of_range_sends_and_logs_nothing(inverter, conn, percent, target, minutes, why):
    with pytest.raises(control.Refused, match=why):
        start(inverter, conn, percent, target, minutes)
    assert inverter.writes == [] and log(conn) == [] and db.latest_charge_run(conn) is None


@pytest.mark.parametrize("on", [1, 2])
def test_a_charge_already_on_is_refused(inverter, conn, on):
    inverter.held["fast_charging"] = on
    with pytest.raises(control.Refused, match="already on"):
        start(inverter, conn)
    assert inverter.writes == []


@pytest.mark.parametrize("register", ["fast_charging", "fast_charging_soc", "fast_charging_power", "soc_upper_limit"])
def test_an_unreadable_register_sends_nothing(inverter, conn, register):
    inverter.unreadable.add(register)
    with pytest.raises(control.Refused, match="Couldn't read"):
        start(inverter, conn)
    assert inverter.writes == []


def test_an_unreadable_battery_level_sends_nothing(inverter, conn):
    inverter.runtime_fails = True
    with pytest.raises(control.Refused, match="battery's level"):
        start(inverter, conn)
    assert inverter.writes == []


@pytest.mark.parametrize("target", [60, 50])
def test_a_stop_level_not_above_the_battery_is_refused(inverter, conn, target):
    with pytest.raises(control.Refused, match="already at 60%"):
        start(inverter, conn, target=target)
    assert inverter.writes == []


def test_a_stop_level_above_the_ceiling_is_refused(inverter, conn):
    with pytest.raises(control.Refused, match="above the ceiling, 90%"):
        start(inverter, conn, target=95)
    assert inverter.writes == []


@pytest.mark.parametrize("register", ["fast_charging_power", "fast_charging_soc"])
def test_the_switch_is_never_sent_after_an_unconfirmed_write(inverter, conn, register):
    inverter.ignores.add(register)
    with pytest.raises(control.Unconfirmed):
        start(inverter, conn)
    assert ("fast_charging", 1) not in inverter.writes
    assert inverter.held["fast_charging"] == 0
    assert db.latest_charge_run(conn) is None


def test_the_run_is_on_record_before_the_switch_is_sent(inverter, conn):
    inverter.ignores.add("fast_charging")
    with pytest.raises(control.Unconfirmed):
        start(inverter, conn)
    assert db.active_charge_run(conn) is not None  # So the collector ends it if the switch did arrive.


# Stopping.


def test_a_stop_switches_it_off_and_ends_the_run(inverter, conn):
    start(inverter, conn)
    assert asyncio.run(control.stop_charge(inverter, conn, (1, "user")))["outcome"] == "confirmed"
    assert inverter.held["fast_charging"] == 0
    assert log(conn)[-1] == ("charge_on", 1, 0, "confirmed", "user")
    assert db.latest_charge_run(conn)["how"] == "stopped"


def test_a_stop_also_switches_off_one_started_elsewhere(inverter, conn):
    inverter.held["fast_charging"] = 2
    asyncio.run(control.stop_charge(inverter, conn))
    assert inverter.writes == [("fast_charging", 0)]


def test_a_stop_when_off_sends_nothing(inverter, conn):
    assert asyncio.run(control.stop_charge(inverter, conn))["outcome"] == "unchanged"
    assert inverter.writes == []


def test_a_stop_that_cant_read_the_switch_sends_nothing(inverter, conn):
    inverter.unreadable.add("fast_charging")
    with pytest.raises(control.Refused):
        asyncio.run(control.stop_charge(inverter, conn))
    assert inverter.writes == []


def test_the_charge_settings_cant_be_changed_one_by_one(inverter, conn):
    with pytest.raises(KeyError):
        asyncio.run(control.set_setting(inverter, conn, "charge_on", 1, 0))
    assert inverter.writes == []


# The collector ending it.


def watch(inverter, conn, state, now, every=300):
    return asyncio.run(control.watch_charge(inverter, conn, inverter.runtime, state, every, now))


def started(inverter, conn, **kwargs):
    start(inverter, conn, **kwargs)
    inverter.writes.clear()
    inverter.runtime["pbattery1"] = -2000
    return db.active_charge_run(conn)


def test_it_is_switched_off_when_its_time_is_up(inverter, conn):
    run = started(inverter, conn)
    state = control.ChargeWatch()
    watch(inverter, conn, state, run["ends_at"] - 1)
    assert inverter.writes == []
    status = watch(inverter, conn, state, run["ends_at"])
    assert inverter.writes == [("fast_charging", 0)]
    assert status["on"] == 0 and status["run"]["how"] == "time"
    assert log(conn)[-1] == ("charge_on", 1, 0, "confirmed", None)


def test_time_up_during_a_restart_is_caught_on_the_first_poll(inverter, conn):
    run = started(inverter, conn)
    watch(inverter, conn, control.ChargeWatch(), run["ends_at"] + 3600)  # A new collector knows nothing.
    assert inverter.writes == [("fast_charging", 0)]


def test_it_is_switched_off_once_the_inverter_stops_it_at_its_level(inverter, conn):
    run = started(inverter, conn)
    state = control.ChargeWatch()
    now = run["started"] + control.START_GRACE_SECONDS
    inverter.runtime.update(pbattery1=250, battery_soc=79)  # Covering the house again, just below the level.
    for poll in range(control.QUIET_POLLS - 1):
        watch(inverter, conn, state, now + poll * 15)
    assert inverter.writes == []
    status = watch(inverter, conn, state, now + 60)
    assert inverter.writes == [("fast_charging", 0)]
    assert status["run"]["how"] == "target"


def test_not_charging_well_below_its_level_ends_it_too(inverter, conn):
    run = started(inverter, conn)
    state = control.ChargeWatch()
    inverter.runtime.update(pbattery1=0, battery_soc=62)
    for poll in range(control.QUIET_POLLS):
        status = watch(inverter, conn, state, run["started"] + control.START_GRACE_SECONDS + poll * 15)
    assert status["run"]["how"] == "idle"


def test_not_charging_just_after_the_start_is_given_time(inverter, conn):
    run = started(inverter, conn)
    state = control.ChargeWatch()
    inverter.runtime["pbattery1"] = 0
    for poll in range(6):
        watch(inverter, conn, state, run["started"] + poll * 15)
    assert inverter.writes == []


def test_one_charging_poll_starts_the_count_again(inverter, conn):
    run = started(inverter, conn)
    state = control.ChargeWatch()
    now = run["started"] + control.START_GRACE_SECONDS
    for poll, power in enumerate([0, 0, 0, -900, 0, 0, 0]):
        inverter.runtime["pbattery1"] = power
        watch(inverter, conn, state, now + poll * 15)
    assert inverter.writes == []


def test_an_unreadable_switch_never_ends_a_charge(inverter, conn):
    run = started(inverter, conn)
    inverter.unreadable.add("fast_charging")
    status = watch(inverter, conn, control.ChargeWatch(), run["ends_at"] + 60)
    assert inverter.writes == []
    assert status["on"] is None and status["run"]["ended"] is None


def test_unreadable_battery_power_doesnt_count_as_not_charging(inverter, conn):
    run = started(inverter, conn)
    state = control.ChargeWatch()
    inverter.runtime["pbattery1"] = None
    for poll in range(6):
        watch(inverter, conn, state, run["started"] + control.START_GRACE_SECONDS + poll * 15)
    assert inverter.writes == []


def test_switched_off_elsewhere_ends_the_run_without_a_write(inverter, conn):
    started(inverter, conn)
    inverter.held["fast_charging"] = 0
    status = watch(inverter, conn, control.ChargeWatch(), db.active_charge_run(conn)["started"] + 30)
    assert inverter.writes == []
    assert status["run"]["how"] == "off"


def test_a_failed_stop_is_tried_again_once_a_minute(inverter, conn):
    run = started(inverter, conn)
    inverter.ignores.add("fast_charging")
    state = control.ChargeWatch()
    status = watch(inverter, conn, state, run["ends_at"])
    assert "still holds the old value" in status["problem"] and status["run"]["ended"] is None
    watch(inverter, conn, state, run["ends_at"] + 15)
    assert inverter.writes == [("fast_charging", 0)]
    inverter.ignores.clear()
    status = watch(inverter, conn, state, run["ends_at"] + 60)
    assert inverter.writes == [("fast_charging", 0)] * 2
    assert status["problem"] is None and status["run"]["how"] == "time"


def test_a_charge_started_elsewhere_is_shown_and_never_switched_off(inverter, conn):
    inverter.held["fast_charging"] = 1
    inverter.runtime["pbattery1"] = 0
    state = control.ChargeWatch()
    for poll in range(10):
        status = watch(inverter, conn, state, 1_000_000 + poll * 15)
    assert inverter.writes == []
    assert status["on"] == 1 and status["run"] is None


def test_the_registers_are_read_less_often_while_off(inverter, conn):
    state = control.ChargeWatch()
    watch(inverter, conn, state, 1000)
    inverter.held["fast_charging"] = 1  # Started in SEMS+.
    assert watch(inverter, conn, state, 1015)["on"] == 0
    assert watch(inverter, conn, state, 1300)["on"] == 1


# The collector, the routes and the page.


@pytest.fixture
def collector(conn):
    app_collector = Collector("test", 0, conn)
    app_collector.inverter = ChargeInverter()
    return app_collector


def request(collector, method, body=None, base_url="http://127.0.0.1:8000", app=None):
    async def go():
        transport = httpx.ASGITransport(app=app or create_app(collector))
        async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
            if method == "PUT":
                return await client.put("/api/charge", json=body)
            if method == "DELETE":
                return await client.delete("/api/charge")
            return await client.get(body)
    return asyncio.run(go())


@pytest.fixture
def on_this_machine(monkeypatch):
    monkeypatch.setattr(config, "load_dotenv", lambda *_: None)
    for name in ("BIND_HOST", "DASHBOARD_USER", "DASHBOARD_PASSWORD"):
        monkeypatch.delenv(name, raising=False)


def test_a_start_and_stop_through_the_routes_show_in_latest(collector, on_this_machine):
    response = request(collector, "PUT", {"percent": 40, "target_soc": 80, "minutes": 60})
    assert response.status_code == 200
    charge = request(collector, "GET", "/api/latest").json()["charge"]
    assert charge["on"] == 1 and charge["soc"] == 80 and charge["percent"] == 40
    assert charge["run"]["target_soc"] == 80 and charge["run"]["ended"] is None
    assert request(collector, "DELETE").status_code == 200
    charge = request(collector, "GET", "/api/latest").json()["charge"]
    assert charge["on"] == 0 and charge["run"]["how"] == "stopped"


def test_a_refused_start_is_a_409_with_a_reason(collector, on_this_machine):
    response = request(collector, "PUT", {"percent": 0, "target_soc": 80, "minutes": 60})
    assert response.status_code == 422  # Below what the route takes at all.
    response = request(collector, "PUT", {"percent": 3, "target_soc": 80, "minutes": 60})
    assert response.status_code == 409 and "power has to be from 5" in response.json()["detail"]
    assert collector.inverter.writes == []


@pytest.mark.parametrize("body", [{"percent": "40", "target_soc": 80, "minutes": 60}, {"percent": 40.0, "target_soc": 80, "minutes": 60}, {"percent": 40, "target_soc": 80}])
def test_only_whole_numbers_are_taken(collector, on_this_machine, body):
    assert request(collector, "PUT", body).status_code == 422
    assert collector.inverter.writes == []


def test_an_unconfirmed_start_is_a_502(collector, on_this_machine):
    collector.inverter.ignores.add("fast_charging_soc")
    response = request(collector, "PUT", {"percent": 40, "target_soc": 80, "minutes": 60})
    assert response.status_code == 502
    assert ("fast_charging", 1) not in collector.inverter.writes


def test_a_start_with_no_connection_is_refused(collector, on_this_machine):
    collector.inverter = None
    assert request(collector, "PUT", {"percent": 40, "target_soc": 80, "minutes": 60}).status_code == 409


def test_another_name_cannot_start_or_stop_one(collector, on_this_machine):
    elsewhere = "http://elsewhere.example:8000"
    assert request(collector, "PUT", {"percent": 40, "target_soc": 80, "minutes": 60}, elsewhere).status_code == 403
    collector.inverter.held["fast_charging"] = 1
    assert request(collector, "DELETE", base_url=elsewhere).status_code == 403
    assert collector.inverter.writes == []


@pytest.mark.parametrize("permissions, allowed", [(["schedule"], False), (["schedule", "edit"], False), (["inverter"], True)])
def test_starting_one_needs_write_to_inverter(collector, monkeypatch, permissions, allowed):
    monkeypatch.setattr(config, "load_dotenv", lambda *_: None)
    monkeypatch.setenv("BIND_HOST", "0.0.0.0")
    db.add_user(collector.conn, "user", auth.hash_password("a long password"), False, permissions)
    app = create_app(collector)
    app.add_middleware(LoginRequired, conn=collector.conn, open_without_accounts=False)

    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://solar.lan:8000") as client:
            await client.post("/login", data={"username": "user", "password": "a long password"})
            started = await client.put("/api/charge", json={"percent": 40, "target_soc": 80, "minutes": 60})
            stopped = await client.delete("/api/charge")
        return started, stopped

    started_response, stopped_response = asyncio.run(go())
    assert (started_response.status_code == 200) is allowed
    assert (stopped_response.status_code == 200) is allowed
    if not allowed:
        assert collector.inverter.writes == []
    else:
        assert [w["username"] for w in db.list_setting_writes(collector.conn)][0] == "user"


def test_the_collector_watch_failing_never_costs_the_connection(collector, monkeypatch):
    async def broken(*_):
        raise RuntimeError("disk")

    monkeypatch.setattr(control, "watch_charge", broken)
    asyncio.run(collector._watch_charge({}))
    assert collector.inverter is not None


def test_the_charge_limit_follows_a_charge_that_is_on(collector, on_this_machine):
    collector.latest["battery_limits"] = {"min_soc": 20, "reserve_soc": 20, "max_soc": 90}
    collector.latest["readings"] = [{"id": "battery_soc", "value": 60}, {"id": "pbattery1", "value": -2000}]
    collector.latest["charge"] = {"on": 1, "soc": 80, "percent": 40}
    collector.buffer.append(db.Sample(int(time.time()), {"pbattery1": -2000, "battery_soc": 60}))
    estimate = request(collector, "GET", "/api/latest").json()["battery_estimate"]
    assert estimate["state"] == "charging"
    assert estimate["limit_soc"] == 80 and estimate["limit_from"] == {"source": "charge"}


@pytest.mark.parametrize(
    "setting, old, new, summary",
    [
        ("charge_on", 0, 1, "One-off charge switch off → on"),
        ("charge_soc", 71, 80, "One-off charge's stop level 71% → 80%"),
        ("charge_power", 20, 40, "One-off charge's power 20% → 40%"),
    ],
)
def test_the_history_names_the_charge_writes(setting, old, new, summary):
    assert api._history_summary({"source": "setting", "setting": setting, "old": old, "new": new}) == summary


def test_the_page_has_the_charge_now_tab(collector, on_this_machine):
    page = request(collector, "GET", "/").text
    tab = page.split('id="view-battery-charge"', 1)[1].split("</section>", 1)[0]
    for part in ("charge-form", "charge-percent", "charge-target", "charge-minutes", "charge-preview", "charge-send", "charge-result", "charge-stop"):
        assert f'id="{part}"' in tab
    assert 'id="dash-charge"' in page
