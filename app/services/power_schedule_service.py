"""Scheduled power on/off driven by an in-process timer (no system cron).

Two mechanisms, one service:

* **Wake alarm watchdog** — the machine is off most nights, so power-on can
  only be triggered by the RTC hardware alarm (``/sys/class/rtc/*/wakealarm``).
  Every ``check_interval`` seconds the alarm is compared with the next
  configured wakeup time; a missing, stale or mismatched alarm is re-armed
  through the root helper.  The kernel consumes an alarm once it fires, so
  this loop also re-arms tomorrow's alarm automatically.
* **Shutdown timer** — while the service runs, a fast tick compares the wall
  clock with the configured shutdown time (recurring daily, or a one-off
  override).  When due, the root helper executes the shutdown command.  A
  missed occurrence (service was down at the target) is skipped, never fired
  late after a restart; a *failed* command is retried until it succeeds or the
  user changes/cancels the schedule.

All privileged actions go through ``sudo -n <helper>`` (scoped NOPASSWD
sudoers rule, same pattern as the RAPL helper).  Without the helper the
feature degrades to a visible warning instead of crashing.

User-facing settings are persisted in the ``settings`` table (JSON); the
service keeps an in-memory copy so scheduling keeps working while the
database is degraded.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Awaitable, Callable

from app.config import AppConfig
from app.database.database import AppDatabase, DatabaseUnavailable
from app.timeutil import resolve_timezone

logger = logging.getLogger(__name__)

SETTING_KEY = "power_schedule"
COMPONENT = "power-schedule"
TIME_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
HELPER_TIMEOUT_S = 15.0
# A shutdown command failure is retried at most this often until it succeeds
# or the user cancels/changes the schedule.
SHUTDOWN_RETRY_S = 60.0

CommandRunner = Callable[[list[str]], Awaitable[tuple[bool, str]]]
AlarmReader = Callable[[], int | None]


class ScheduleError(ValueError):
    """User input that cannot be applied (surfaced as HTTP 400)."""


@dataclass(slots=True)
class ScheduleSettings:
    wakeup_enabled: bool = True
    wakeup_time: str = "06:00"
    shutdown_enabled: bool = True
    shutdown_time: str = "22:00"
    # One-off shutdown override; replaces the recurring schedule while set.
    shutdown_once_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "wakeup_enabled": self.wakeup_enabled,
            "wakeup_time": self.wakeup_time,
            "shutdown_enabled": self.shutdown_enabled,
            "shutdown_time": self.shutdown_time,
            "shutdown_once_at": (
                self.shutdown_once_at.isoformat() if self.shutdown_once_at else None
            ),
        }

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> "ScheduleSettings":
        return ScheduleSettings(
            wakeup_enabled=bool(raw.get("wakeup_enabled", True)),
            wakeup_time=_parse_time(raw.get("wakeup_time", "06:00"), "wakeup_time"),
            shutdown_enabled=bool(raw.get("shutdown_enabled", True)),
            shutdown_time=_parse_time(raw.get("shutdown_time", "22:00"), "shutdown_time"),
            shutdown_once_at=_parse_optional_dt(raw.get("shutdown_once_at")),
        )


def _parse_time(value: Any, name: str) -> str:
    text = str(value or "").strip()
    if not TIME_PATTERN.match(text):
        raise ScheduleError(f"{name} must be HH:MM (00:00-23:59), got {value!r}")
    return text


def _parse_optional_dt(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise ScheduleError(f"shutdown_once_at is not a valid ISO datetime: {value!r}") from exc
    if parsed.tzinfo is None:
        # Naive datetimes are wall-clock times in the server timezone.
        parsed = parsed.astimezone()
    return parsed


def _time_parts(value: str) -> tuple[int, int]:
    hour, minute = value.split(":")
    return int(hour), int(minute)


@dataclass(slots=True)
class _State:
    settings: ScheduleSettings = field(default_factory=ScheduleSettings)
    loaded: bool = False
    helper_ok: bool | None = None
    helper_error: str | None = None
    last_error: str | None = None
    last_check_at: datetime | None = None
    alarm_state: str = "unknown"  # set | stale | disabled | unavailable | error | unknown


async def _default_command_runner(command: list[str]) -> tuple[bool, str]:
    """Run a privileged helper command non-interactively; never raises."""
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return False, str(exc)
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=HELPER_TIMEOUT_S
        )
    except TimeoutError:
        process.kill()
        return False, f"helper timed out after {HELPER_TIMEOUT_S:.0f}s"
    output = (stdout or b"").decode(errors="replace").strip()
    error = (stderr or b"").decode(errors="replace").strip()
    if process.returncode == 0:
        return True, output or error
    return False, error or f"helper exited with code {process.returncode}"


class PowerScheduleService:
    def __init__(
        self,
        cfg: AppConfig,
        database: AppDatabase,
        *,
        now: Callable[[], datetime] | None = None,
        command_runner: CommandRunner | None = None,
        alarm_reader: AlarmReader | None = None,
    ) -> None:
        self.cfg = cfg
        self.database = database
        self._now = now or (lambda: datetime.now(UTC))
        self._run_command = command_runner or _default_command_runner
        self._read_alarm = alarm_reader or self._default_alarm_reader
        self._state = _State()
        self._task: asyncio.Task[None] | None = None
        self._last_rtc_check: datetime | None = None
        self._previous_tick: datetime | None = None
        self._shutdown_retry_at: datetime | None = None
        self._recurring_pending: datetime | None = None
        self._shutting_down = False

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        self.ensure_loaded()
        await self._clear_stale_one_off()
        if not self.cfg.power_schedule.enabled:
            logger.info("power schedule disabled by configuration")
            return
        await self._probe_helper()
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="power-schedule")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    async def _run(self) -> None:
        tick = max(1.0, self.cfg.power_schedule.shutdown_tick)
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the loop must survive any failure
                logger.exception("power schedule tick failed")
            await asyncio.sleep(tick)

    async def _clear_stale_one_off(self) -> None:
        """A one-off whose moment passed while the service was down is stale.

        Firing it after an unrelated restart would shut the machine down
        unexpectedly, so it is cleared instead (the recurring plan is intact).
        """
        settings = self.settings
        once = settings.shutdown_once_at
        if once is None or once > self._now():
            return
        logger.warning("power schedule: clearing stale one-off shutdown %s", once.isoformat())
        await self.update({"shutdown_once_at": None})
        self._log_event("warning", f"stale one-off shutdown {once.isoformat()} cleared at startup")

    # ------------------------------------------------------------------ settings

    def ensure_loaded(self) -> ScheduleSettings:
        """Load persisted settings once; fall back to defaults when degraded."""
        if self._state.loaded:
            return self._state.settings
        self._state.loaded = True
        try:
            raw = self.database.read_setting(SETTING_KEY)
        except DatabaseUnavailable as exc:
            logger.warning("power schedule: database unavailable, using defaults: %s", exc)
            self._state.last_error = f"database unavailable: {exc}"
            return self._state.settings
        if raw:
            try:
                self._state.settings = ScheduleSettings.from_dict(json.loads(raw))
            except (ValueError, TypeError) as exc:
                logger.error("power schedule: stored settings unreadable (%s), using defaults", exc)
                self._state.last_error = f"stored settings unreadable: {exc}"
        return self._state.settings

    @property
    def settings(self) -> ScheduleSettings:
        return self.ensure_loaded()

    async def update(self, changes: dict[str, Any]) -> ScheduleSettings:
        """Validate, persist and apply a settings update immediately.

        ``changes`` must contain only the keys the caller wants to modify; a
        ``None`` value explicitly clears the field (e.g. cancel one-off).
        """
        current = self.ensure_loaded()
        data = current.to_dict()
        for key, value in changes.items():
            if key in data:
                data[key] = value
        candidate = ScheduleSettings.from_dict(data)

        now = self._now()
        if candidate.shutdown_once_at is not None and candidate.shutdown_once_at <= now:
            raise ScheduleError("shutdown_once_at must be in the future")
        if (
            candidate.shutdown_once_at is not None
            and candidate.shutdown_once_at > now + timedelta(days=366)
        ):
            raise ScheduleError("shutdown_once_at must be within one year")

        try:
            self.database.write_setting(SETTING_KEY, json.dumps(candidate.to_dict()))
        except DatabaseUnavailable as exc:
            # Keep serving with the in-memory copy, but make it visible.
            self._state.last_error = f"settings not persisted: {exc}"
            logger.warning("power schedule: could not persist settings: %s", exc)
        else:
            self._state.last_error = None

        self._state.settings = candidate
        # Any schedule change invalidates a failed-shutdown retry cycle.
        self._recurring_pending = None
        self._shutdown_retry_at = None

        if not self.cfg.power_schedule.enabled:
            return candidate
        wakeup_changed = {"wakeup_enabled", "wakeup_time"} & set(changes)
        if candidate.wakeup_enabled:
            if wakeup_changed:
                # Re-arm immediately so a time change takes effect at once.
                await self._ensure_wakeup_alarm(now, force=True)
        else:
            await self._clear_wakeup_alarm()
        return candidate

    async def cancel_shutdown(self) -> ScheduleSettings:
        """Disable automatic shutdown and drop any pending one-off."""
        return await self.update({"shutdown_enabled": False, "shutdown_once_at": None})

    # ------------------------------------------------------------------ status

    def status(self) -> dict[str, Any]:
        settings = self.ensure_loaded()
        now = self._now()
        tz = self._timezone()
        wakealarm = self._read_alarm()
        next_wakeup = self._next_wakeup(now, settings)
        next_shutdown = self._next_shutdown(now, settings)

        if not self.cfg.power_schedule.enabled or not settings.wakeup_enabled:
            alarm_state = "disabled"
        elif wakealarm is None:
            alarm_state = "unavailable"
        elif wakealarm <= 0 or wakealarm <= int(now.timestamp()):
            alarm_state = "stale"
        elif (
            next_wakeup is not None
            and abs(wakealarm - int(next_wakeup.timestamp()))
            <= self.cfg.power_schedule.alarm_tolerance_s
        ):
            alarm_state = "set"
        else:
            alarm_state = "mismatch"

        return {
            "settings": settings.to_dict(),
            "defaults": ScheduleSettings().to_dict(),
            "enabled": self.cfg.power_schedule.enabled,
            "timezone": str(tz),
            "rtc": {
                "device": self.cfg.power_schedule.rtc_device,
                "wakealarm": wakealarm,
                "wakealarm_at": (
                    datetime.fromtimestamp(wakealarm, UTC).isoformat()
                    if wakealarm and wakealarm > 0
                    else None
                ),
                "next_wakeup_at": next_wakeup.isoformat() if next_wakeup else None,
                "alarm_state": alarm_state,
            },
            "next_shutdown_at": next_shutdown.isoformat() if next_shutdown else None,
            "helper": {
                "path": self.cfg.power_schedule.helper,
                "ok": self._state.helper_ok,
                "error": self._state.helper_error,
            },
            "last_error": self._state.last_error,
            "last_check_at": (
                self._state.last_check_at.isoformat() if self._state.last_check_at else None
            ),
            "shutting_down": self._shutting_down,
        }

    # ------------------------------------------------------------------ ticking

    async def tick(self) -> None:
        """One scheduling pass; called every ``shutdown_tick`` seconds."""
        now = self._now()
        settings = self.ensure_loaded()
        previous = self._previous_tick or now
        self._previous_tick = now
        if not self.cfg.power_schedule.enabled:
            return

        check_interval = max(5.0, self.cfg.power_schedule.check_interval)
        if (
            self._last_rtc_check is None
            or (now - self._last_rtc_check).total_seconds() >= check_interval
        ):
            self._last_rtc_check = now
            self._state.last_check_at = now
            await self._check_wakeup(now, settings)
        await self._check_shutdown(now, settings, previous)

    def _timezone(self):
        try:
            return resolve_timezone(self.cfg.server.timezone)
        except ValueError:
            return UTC

    def _next_wakeup(self, now: datetime, settings: ScheduleSettings) -> datetime | None:
        """Next future wakeup target (today if still ahead, else tomorrow)."""
        if not settings.wakeup_enabled:
            return None
        hour, minute = _time_parts(settings.wakeup_time)
        local = now.astimezone(self._timezone())
        candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= local:
            candidate += timedelta(days=1)
        return candidate

    def _today_shutdown_target(self, at: datetime, settings: ScheduleSettings) -> datetime | None:
        """The recurring shutdown target on ``at``'s local day (may be past)."""
        if not settings.shutdown_enabled:
            return None
        hour, minute = _time_parts(settings.shutdown_time)
        local = at.astimezone(self._timezone())
        return local.replace(hour=hour, minute=minute, second=0, microsecond=0)

    def _next_shutdown(self, now: datetime, settings: ScheduleSettings) -> datetime | None:
        """Next shutdown moment for display: one-off override, or the next
        future recurring occurrence."""
        if not settings.shutdown_enabled:
            return None
        if settings.shutdown_once_at is not None:
            return settings.shutdown_once_at
        target = self._today_shutdown_target(now, settings)
        if target is None:
            return None
        if target > now:
            return target
        return target + timedelta(days=1)

    # ------------------------------------------------------------------ wake alarm

    def _default_alarm_reader(self) -> int | None:
        """Read the RTC wakealarm (world-readable); None when unavailable.

        The kernel exposes an *empty* file when no alarm is armed, so empty
        content means "no alarm" (0), not an error.
        """
        path = f"/sys/class/rtc/{self._rtc_name()}/wakealarm"
        try:
            with open(path, "r", encoding="ascii") as handle:
                content = handle.read().strip()
        except OSError:
            return None
        if not content:
            return 0
        try:
            return int(content)
        except ValueError:
            return None

    async def _check_wakeup(self, now: datetime, settings: ScheduleSettings) -> None:
        if not settings.wakeup_enabled:
            await self._clear_wakeup_alarm()
            return
        await self._ensure_wakeup_alarm(now, settings=settings)

    async def _ensure_wakeup_alarm(
        self, now: datetime, settings: ScheduleSettings | None = None, *, force: bool = False
    ) -> None:
        settings = settings or self.settings
        target = self._next_wakeup(now, settings)
        if target is None:
            return
        target_epoch = int(target.timestamp())

        alarm = self._read_alarm()
        if alarm is None:
            self._state.alarm_state = "unavailable"
            self._set_error("RTC wakealarm not readable; scheduled power-on unavailable")
            return

        tolerance = self.cfg.power_schedule.alarm_tolerance_s
        if not force and alarm > int(now.timestamp()) and abs(alarm - target_epoch) <= tolerance:
            self._state.alarm_state = "set"
            self._state.last_error = None
            return

        ok, output = await self._run_helper("set", str(target_epoch), self._rtc_name())
        if ok:
            self._state.alarm_state = "set"
            self._state.last_error = None
            logger.info("power schedule: RTC wake alarm set to %s", target.isoformat())
            self._log_event(
                "info", f"RTC wake alarm set to {target.isoformat()} ({output or 'ok'})"
            )
        else:
            self._state.alarm_state = "error"
            self._state.helper_ok = False
            self._state.helper_error = output
            self._set_error(f"could not set RTC wake alarm: {output}")
            logger.error("power schedule: failed to set wake alarm: %s", output)

    async def _clear_wakeup_alarm(self) -> None:
        """Remove any alarm while scheduled power-on is disabled (idempotent)."""
        alarm = self._read_alarm()
        if alarm is None:
            self._state.alarm_state = "unavailable"
            return
        if alarm <= 0:
            self._state.alarm_state = "disabled"
            return
        ok, output = await self._run_helper("clear", self._rtc_name())
        if ok:
            self._state.alarm_state = "disabled"
            self._state.last_error = None
            logger.info("power schedule: RTC wake alarm cleared (power-on disabled)")
            self._log_event("info", "RTC wake alarm cleared (power-on disabled)")
        else:
            self._set_error(f"could not clear RTC wake alarm: {output}")

    # ------------------------------------------------------------------ shutdown

    async def _check_shutdown(
        self, now: datetime, settings: ScheduleSettings, previous: datetime
    ) -> None:
        if self._shutting_down:
            return
        if not settings.shutdown_enabled:
            self._recurring_pending = None
            return

        due: datetime | None = None
        one_off = settings.shutdown_once_at
        if one_off is not None:
            if now >= one_off:
                due = one_off
        else:
            self._drop_stale_pending(now)
            if self._recurring_pending is not None:
                # Previous attempt failed; keep retrying until it succeeds.
                due = self._recurring_pending
            else:
                target = self._today_shutdown_target(previous, settings)
                if target is not None and previous < target <= now:
                    due = target
                    self._recurring_pending = target

        if due is None:
            return
        if self._shutdown_retry_at is not None and now < self._shutdown_retry_at:
            return
        await self._execute_shutdown(now, settings, due)

    def _drop_stale_pending(self, now: datetime) -> None:
        """A failed shutdown must not leak into another local day."""
        pending = self._recurring_pending
        if pending is None:
            return
        tz = self._timezone()
        if pending.astimezone(tz).date() < now.astimezone(tz).date():
            self._recurring_pending = None

    async def _execute_shutdown(
        self, now: datetime, settings: ScheduleSettings, due: datetime
    ) -> None:
        self._shutting_down = True
        self._state.last_error = None
        label = due.isoformat()
        logger.warning("power schedule: executing scheduled shutdown at %s", label)
        self._log_event("info", f"scheduled shutdown due at {label}, executing")

        # Clear a consumed one-off *before* issuing the command: the process
        # may be killed by systemd during poweroff and never run again, and a
        # leftover one-off would shut the machine down again after the next
        # manual power-on.
        if settings.shutdown_once_at is not None:
            try:
                cleared = ScheduleSettings.from_dict(
                    {**settings.to_dict(), "shutdown_once_at": None}
                )
                self.database.write_setting(SETTING_KEY, json.dumps(cleared.to_dict()))
                self._state.settings = cleared
            except DatabaseUnavailable as exc:
                logger.warning("power schedule: could not clear one-off shutdown: %s", exc)

        ok, output = await self._run_helper("poweroff")
        if ok:
            self._recurring_pending = None
            self._log_event("info", f"shutdown command issued ({output or 'ok'})")
            # The machine is going down; keep _shutting_down so status stays
            # honest if the command returned but poweroff is still in flight.
            return

        self._shutting_down = False
        self._shutdown_retry_at = now + timedelta(seconds=SHUTDOWN_RETRY_S)
        self._state.helper_ok = False
        self._state.helper_error = output
        self._set_error(f"scheduled shutdown failed: {output}")
        logger.error("power schedule: shutdown command failed: %s", output)

    async def shutdown_now(self) -> tuple[bool, str]:
        """Manual 'power off immediately' from the web UI."""
        if self._shutting_down:
            return True, "shutdown already in progress"
        self._shutting_down = True
        self._log_event("info", "manual shutdown requested from web UI")
        ok, output = await self._run_helper("poweroff")
        if ok:
            self._log_event("info", f"manual shutdown command issued ({output or 'ok'})")
        else:
            self._shutting_down = False
            self._state.helper_ok = False
            self._state.helper_error = output
            self._set_error(f"manual shutdown failed: {output}")
            logger.error("power schedule: manual shutdown failed: %s", output)
        return ok, output

    # ------------------------------------------------------------------ helper

    def _rtc_name(self) -> str:
        """Device name (rtc0) derived from the configured device path."""
        return self.cfg.power_schedule.rtc_device.rsplit("/", 1)[-1] or "rtc0"

    async def _run_helper(self, *args: str) -> tuple[bool, str]:
        return await self._run_command(["sudo", "-n", self.cfg.power_schedule.helper, *args])

    async def _probe_helper(self) -> None:
        ok, output = await self._run_helper("check", self._rtc_name())
        self._state.helper_ok = ok
        self._state.helper_error = None if ok else output
        if not ok:
            self._set_error(f"power helper unavailable: {output}")
            logger.warning("power schedule: helper check failed: %s", output)

    # ------------------------------------------------------------------ misc

    def _set_error(self, message: str) -> None:
        self._state.last_error = message

    def _log_event(self, level: str, message: str) -> None:
        try:
            self.database.write_event(level, COMPONENT, message)
        except DatabaseUnavailable:
            pass