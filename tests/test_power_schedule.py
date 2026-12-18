"""Scheduled power on/off: watchdog, shutdown timer, validation and API."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.config import (
    AppConfig,
    DatabaseConfig,
    PowerScheduleConfig,
    ServerConfig,
)
from app.database.database import AppDatabase
from app.main import create_app
from app.services.power_schedule_service import (
    ScheduleError,
    ScheduleSettings,
    PowerScheduleService,
)

TZ = ZoneInfo("UTC")


class FakeHelper:
    """Records ``sudo -n <helper> ...`` invocations; never touches the system."""

    def __init__(self, fail: bool = False) -> None:
        self.calls: list[list[str]] = []
        self.fail = fail

    async def __call__(self, command: list[str]) -> tuple[bool, str]:
        self.calls.append(list(command))
        if self.fail:
            return False, "sudo: a password is required"
        return True, "ok"

    def subcommands(self) -> list[tuple[str, ...]]:
        # command layout: ["sudo", "-n", helper, *args]
        return [tuple(call[3:]) for call in self.calls]


class FakeAlarm:
    def __init__(self, value: int | None = 0) -> None:
        self.value = value

    def __call__(self) -> int | None:
        return self.value


def make_service(
    tmp_path: Path,
    *,
    now_value: datetime,
    helper: FakeHelper | None = None,
    alarm: FakeAlarm | None = None,
    enabled: bool = True,
    **cfg_overrides: Any,
) -> tuple[PowerScheduleService, AppDatabase, FakeHelper, FakeAlarm]:
    holder = {"now": now_value}
    cfg = AppConfig(
        database=DatabaseConfig(path=str(tmp_path / "sched.db")),
        server=ServerConfig(timezone="UTC"),
        power_schedule=PowerScheduleConfig(
            enabled=enabled, check_interval=120.0, shutdown_tick=10.0
        ),
        **cfg_overrides,
    )
    database = AppDatabase(cfg.database, cfg.database_path)
    helper = helper if helper is not None else FakeHelper()
    alarm = alarm if alarm is not None else FakeAlarm(0)
    service = PowerScheduleService(
        cfg,
        database,
        now=lambda: holder["now"],
        command_runner=helper,
        alarm_reader=alarm,
    )
    service._holder = holder  # type: ignore[attr-defined]
    return service, database, helper, alarm


def advance(service: PowerScheduleService, seconds: float) -> datetime:
    holder = service._holder  # type: ignore[attr-defined]
    holder["now"] = holder["now"] + timedelta(seconds=seconds)
    return holder["now"]


# ------------------------------------------------------------------ settings model


def test_default_settings_are_six_and_twenty_two() -> None:
    settings = ScheduleSettings()
    assert (settings.wakeup_enabled, settings.wakeup_time) == (True, "06:00")
    assert (settings.shutdown_enabled, settings.shutdown_time) == (True, "22:00")
    assert settings.shutdown_once_at is None


def test_invalid_time_rejected() -> None:
    with pytest.raises(ScheduleError):
        ScheduleSettings.from_dict({"wakeup_time": "25:00"})
    with pytest.raises(ScheduleError):
        ScheduleSettings.from_dict({"shutdown_time": "22:60"})


# ------------------------------------------------------------------ persistence


async def test_settings_round_trip_through_database(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 12, 0, tzinfo=TZ)
    service, database, _, _ = make_service(tmp_path, now_value=base)
    service.ensure_loaded()
    assert service.settings.wakeup_time == "06:00"

    await service.update({"wakeup_time": "07:15"})
    raw = database.read_setting("power_schedule")
    assert raw is not None
    stored = json.loads(raw)
    assert stored["wakeup_time"] == "07:15"

    # A fresh service instance reads the persisted settings back.
    again, _, _, _ = make_service(tmp_path, now_value=base)
    again.ensure_loaded()
    assert again.settings.wakeup_time == "07:15"


async def test_update_rejects_past_one_off(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 12, 0, tzinfo=TZ)
    service, _, _, _ = make_service(tmp_path, now_value=base)
    with pytest.raises(ScheduleError):
        await service.update({"shutdown_once_at": (base - timedelta(hours=1)).isoformat()})


async def test_cancel_shutdown_disables_and_clears_one_off(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 12, 0, tzinfo=TZ)
    service, _, _, _ = make_service(tmp_path, now_value=base)
    await service.update({"shutdown_once_at": (base + timedelta(hours=5)).isoformat()})
    assert service.settings.shutdown_once_at is not None

    await service.cancel_shutdown()
    settings = service.settings
    assert settings.shutdown_enabled is False
    assert settings.shutdown_once_at is None


# ------------------------------------------------------------------ wake watchdog


async def test_watchdog_arms_missing_alarm(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 12, 0, tzinfo=TZ)  # noon: next 06:00 is tomorrow
    alarm = FakeAlarm(0)
    helper = FakeHelper()
    service, _, _, _ = make_service(tmp_path, now_value=base, helper=helper, alarm=alarm)
    await service.tick()

    sets = [args for args in helper.subcommands() if args[0] == "set"]
    assert len(sets) == 1
    epoch = int(sets[0][1])
    expected = int(datetime(2026, 6, 2, 6, 0, tzinfo=TZ).timestamp())
    assert epoch == expected


async def test_watchdog_skips_when_alarm_matches(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 5, 0, tzinfo=TZ)  # before 06:00: target is today
    target = int(datetime(2026, 6, 1, 6, 0, tzinfo=TZ).timestamp())
    alarm = FakeAlarm(target)
    helper = FakeHelper()
    service, _, _, _ = make_service(tmp_path, now_value=base, helper=helper, alarm=alarm)
    await service.tick()
    assert helper.subcommands() == []


async def test_watchdog_rearms_stale_and_mismatched_alarm(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 12, 0, tzinfo=TZ)
    expected = int(datetime(2026, 6, 2, 6, 0, tzinfo=TZ).timestamp())

    # Stale: alarm in the past (kernel consumed it after a wake).
    alarm = FakeAlarm(expected - 86_400)
    helper = FakeHelper()
    service, _, _, _ = make_service(tmp_path, now_value=base, helper=helper, alarm=alarm)
    await service.tick()
    assert helper.subcommands() == [("set", str(expected), "rtc0")]

    # Mismatch: alarm set for the wrong time.
    alarm2 = FakeAlarm(expected - 3600)
    helper2 = FakeHelper()
    service2, _, _, _ = make_service(
        tmp_path / "b", now_value=base, helper=helper2, alarm=alarm2
    )
    await service2.tick()
    assert helper2.subcommands() == [("set", str(expected), "rtc0")]


async def test_watchdog_tolerates_small_rounding(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 5, 0, tzinfo=TZ)
    target = int(datetime(2026, 6, 1, 6, 0, tzinfo=TZ).timestamp())
    alarm = FakeAlarm(target + 1)  # observed +/-1s skew between kernel and us
    helper = FakeHelper()
    service, _, _, _ = make_service(tmp_path, now_value=base, helper=helper, alarm=alarm)
    await service.tick()
    assert helper.subcommands() == []


async def test_watchdog_clears_alarm_when_wakeup_disabled(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 12, 0, tzinfo=TZ)
    alarm = FakeAlarm(1_790_000_000)
    helper = FakeHelper()
    service, _, _, _ = make_service(tmp_path, now_value=base, helper=helper, alarm=alarm)
    await service.update({"wakeup_enabled": False})
    helper.calls.clear()
    await service.tick()
    assert helper.subcommands() == [("clear", "rtc0")]

    # Already clear -> no further helper calls.
    alarm.value = 0
    helper.calls.clear()
    await service.tick()
    assert helper.subcommands() == []


async def test_update_rearms_alarm_immediately(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 5, 0, tzinfo=TZ)
    target = int(datetime(2026, 6, 1, 6, 0, tzinfo=TZ).timestamp())
    alarm = FakeAlarm(target)
    helper = FakeHelper()
    service, _, _, _ = make_service(tmp_path, now_value=base, helper=helper, alarm=alarm)
    await service.update({"wakeup_time": "08:30"})
    expected = int(datetime(2026, 6, 1, 8, 30, tzinfo=TZ).timestamp())
    assert helper.subcommands() == [("set", str(expected), "rtc0")]


async def test_watchdog_unavailable_rtc_reports_error(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 12, 0, tzinfo=TZ)
    helper = FakeHelper()
    service, _, _, _ = make_service(
        tmp_path, now_value=base, helper=helper, alarm=FakeAlarm(None)
    )
    await service.tick()
    assert helper.subcommands() == []
    assert service.status()["rtc"]["alarm_state"] == "unavailable"
    assert service.status()["last_error"]


# ------------------------------------------------------------------ shutdown timer


async def test_shutdown_fires_when_target_crossed(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 21, 59, 50, tzinfo=TZ)
    helper = FakeHelper()
    service, _, _, _ = make_service(tmp_path, now_value=base, helper=helper)
    await service.tick()  # previous tick recorded, target not reached yet
    assert ("poweroff",) not in helper.subcommands()

    advance(service, 20)  # now 22:00:10 -> crossed 22:00
    await service.tick()
    assert helper.subcommands().count(("poweroff",)) == 1


async def test_shutdown_not_fired_when_missed_during_downtime(tmp_path: Path) -> None:
    # Service (re)starts after the shutdown target: nothing to replay.
    base = datetime(2026, 6, 1, 23, 0, tzinfo=TZ)
    helper = FakeHelper()
    service, _, _, _ = make_service(tmp_path, now_value=base, helper=helper)
    await service.tick()
    advance(service, 3600)
    await service.tick()
    assert ("poweroff",) not in helper.subcommands()


async def test_shutdown_disabled_never_fires(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 21, 59, 50, tzinfo=TZ)
    helper = FakeHelper()
    service, _, _, _ = make_service(tmp_path, now_value=base, helper=helper)
    await service.update({"shutdown_enabled": False})
    advance(service, 20)
    await service.tick()
    assert ("poweroff",) not in helper.subcommands()


async def test_one_off_shutdown_fires_and_is_cleared(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 21, 0, tzinfo=TZ)
    once = base + timedelta(hours=2)  # 23:00
    helper = FakeHelper()
    service, database, _, _ = make_service(tmp_path, now_value=base, helper=helper)
    await service.update({"shutdown_once_at": once.isoformat()})

    await service.tick()
    assert ("poweroff",) not in helper.subcommands()  # not due yet

    advance(service, 2 * 3600 + 10)  # 23:00:10
    await service.tick()
    assert helper.subcommands().count(("poweroff",)) == 1
    # The one-off was cleared before the command so a reboot cannot replay it.
    stored = json.loads(database.read_setting("power_schedule"))
    assert stored["shutdown_once_at"] is None


async def test_stale_one_off_cleared_at_startup(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 21, 0, tzinfo=TZ)
    once = base + timedelta(hours=1)
    helper = FakeHelper()
    service, database, _, _ = make_service(tmp_path, now_value=base, helper=helper)
    await service.update({"shutdown_once_at": once.isoformat()})

    # Machine reboots hours later; the one-off moment passed while down.
    holder = service._holder  # type: ignore[attr-defined]
    holder["now"] = once + timedelta(hours=2)
    await service.start()
    try:
        assert service.settings.shutdown_once_at is None
        stored = json.loads(database.read_setting("power_schedule"))
        assert stored["shutdown_once_at"] is None
    finally:
        await service.stop()


async def test_shutdown_failure_is_retried(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 21, 59, 50, tzinfo=TZ)
    helper = FakeHelper(fail=True)
    service, _, _, _ = make_service(tmp_path, now_value=base, helper=helper)
    await service.tick()
    advance(service, 20)
    await service.tick()
    assert helper.subcommands().count(("poweroff",)) == 1

    # Within the retry window: no additional attempt.
    advance(service, 10)
    await service.tick()
    assert helper.subcommands().count(("poweroff",)) == 1

    # After the retry window: tries again.
    advance(service, 60)
    await service.tick()
    assert helper.subcommands().count(("poweroff",)) == 2
    assert service.status()["last_error"]


# ------------------------------------------------------------------ status / master switch


async def test_status_reports_rtc_and_targets(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 12, 0, tzinfo=TZ)
    alarm = FakeAlarm(int(datetime(2026, 6, 2, 6, 0, tzinfo=TZ).timestamp()))
    service, _, _, _ = make_service(tmp_path, now_value=base, alarm=alarm)
    status = service.status()
    assert status["rtc"]["alarm_state"] == "set"
    assert status["rtc"]["next_wakeup_at"] == "2026-06-02T06:00:00+00:00"
    assert status["next_shutdown_at"] == "2026-06-01T22:00:00+00:00"
    assert status["settings"]["wakeup_time"] == "06:00"


async def test_master_switch_disables_all_actions(tmp_path: Path) -> None:
    base = datetime(2026, 6, 1, 21, 59, 50, tzinfo=TZ)
    helper = FakeHelper()
    service, _, _, _ = make_service(
        tmp_path, now_value=base, helper=helper, enabled=False
    )
    await service.tick()
    advance(service, 20)
    await service.tick()
    assert helper.subcommands() == []
    assert service.status()["enabled"] is False


# ------------------------------------------------------------------ REST API


@pytest.fixture
def schedule_client(tmp_path: Path):
    cfg = AppConfig(
        database=DatabaseConfig(path=str(tmp_path / "sched-api.db")),
        server=ServerConfig(timezone="UTC"),
        # Master switch off: API tests must never invoke sudo or touch RTC.
        power_schedule=PowerScheduleConfig(enabled=False),
    )
    app = create_app(cfg, start_background=False)
    with TestClient(app) as client:
        # Hermetic RTC: never read (or arm) the real sysfs node in tests.
        app.state.runtime.schedule._read_alarm = lambda: 0
        yield client, app.state.runtime


def test_api_get_power_schedule(schedule_client) -> None:
    http, _ = schedule_client
    response = http.get("/api/v1/power-schedule")
    assert response.status_code == 200
    payload = response.json()
    assert payload["settings"]["wakeup_time"] == "06:00"
    assert payload["settings"]["shutdown_time"] == "22:00"
    assert payload["enabled"] is False


def test_api_put_power_schedule(schedule_client) -> None:
    http, _ = schedule_client
    response = http.put(
        "/api/v1/power-schedule",
        json={"wakeup_time": "05:45", "shutdown_time": "23:15"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["settings"]["wakeup_time"] == "05:45"
    assert payload["settings"]["shutdown_time"] == "23:15"

    again = http.get("/api/v1/power-schedule").json()
    assert again["settings"]["wakeup_time"] == "05:45"


def test_api_put_rejects_invalid_time(schedule_client) -> None:
    http, _ = schedule_client
    response = http.put("/api/v1/power-schedule", json={"wakeup_time": "99:99"})
    assert response.status_code == 400


def test_api_put_rejects_past_one_off(schedule_client) -> None:
    http, _ = schedule_client
    response = http.put(
        "/api/v1/power-schedule",
        json={"shutdown_once_at": "2020-01-01T00:00:00+00:00"},
    )
    assert response.status_code == 400


def test_api_shutdown_now_uses_helper(schedule_client, monkeypatch) -> None:
    http, runtime = schedule_client
    calls: list[list[str]] = []

    async def fake_runner(command: list[str]) -> tuple[bool, str]:
        calls.append(command)
        return True, "poweroff requested"

    monkeypatch.setattr(runtime.schedule, "_run_command", fake_runner)
    response = http.post("/api/v1/power-schedule/shutdown-now")
    assert response.status_code == 200
    assert calls and calls[0][0] == "sudo"
    assert response.json()["ok"] is True


def test_api_shutdown_now_reports_helper_failure(schedule_client, monkeypatch) -> None:
    http, runtime = schedule_client

    async def fake_runner(command: list[str]) -> tuple[bool, str]:
        return False, "sudo: a password is required"

    monkeypatch.setattr(runtime.schedule, "_run_command", fake_runner)
    response = http.post("/api/v1/power-schedule/shutdown-now")
    assert response.status_code == 502
    assert "password" in response.json()["detail"]