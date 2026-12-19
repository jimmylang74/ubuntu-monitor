/* 定时电源页：RTC 定时开机 + 自维护定时器关机 + 立即关机。 */

import { formatClock, formatDateTime, text } from "../core.js";

const REFRESH_MS = 10_000;

const ALARM_STATE_TEXT = {
  set: "已设置到 RTC ✓",
  stale: "闹钟已失效（等待重设）",
  mismatch: "与配置不一致（等待重设）",
  disabled: "已停用",
  unavailable: "本机无可用 RTC",
  error: "设置失败， see below",
  unknown: "未知",
};

// Text colour per alarm state, mirroring the alarm pill scheme: "set" is the
// healthy green state; transitional ones read as a warning; hard failures as
// danger.
const ALARM_STATE_CLASS = {
  set: "text--ok",
  stale: "text--warn",
  mismatch: "text--warn",
  disabled: "text--muted",
  unavailable: "text--danger",
  error: "text--danger",
};

const state = {
  payload: null,
  loaded: false,
  dirty: new Set(),
  timer: null,
  busy: false,
};

/* ------------------------------------------------------------------ helpers */

function $(id) {
  return document.getElementById(id);
}

function alertError(message) {
  const box = $("schedule-alert");
  if (!box) return;
  if (message) {
    box.hidden = false;
    box.textContent = message;
  } else {
    box.hidden = true;
    box.textContent = "";
  }
}

async function apiSend(method, path, body = null) {
  const options = { method, headers: { Accept: "application/json" } };
  if (body !== null) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  let payload = null;
  try {
    payload = await response.json();
  } catch {
    /* non-JSON error page */
  }
  if (!response.ok) {
    const detail = payload && payload.detail ? payload.detail : `HTTP ${response.status}`;
    throw new Error(String(detail));
  }
  return payload;
}

function setBusy(button, busy, busyText = "处理中…") {
  if (!button) return;
  if (busy) {
    button.dataset.originalLabel = button.textContent;
    button.disabled = true;
    button.textContent = busyText;
  } else {
    button.disabled = false;
    if (button.dataset.originalLabel) button.textContent = button.dataset.originalLabel;
  }
}

function markDirty(id) {
  state.dirty.add(id);
}

function toLocalInputValue(value) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`;
}

/* ------------------------------------------------------------------ render */

function renderStatus(payload) {
  state.payload = payload;
  const settings = payload.settings || {};
  const rtc = payload.rtc || {};
  const helper = payload.helper || {};

  // Pills
  const helperPill = $("helper-pill");
  if (helperPill) {
    if (helper.ok === true) {
      helperPill.textContent = "Helper 可用";
      helperPill.className = "pill pill--ok";
    } else if (helper.ok === false) {
      helperPill.textContent = "Helper 不可用";
      helperPill.className = "pill pill--error";
    } else {
      helperPill.textContent = "Helper 未探测";
      helperPill.className = "pill pill--muted";
    }
  }

  const alarmPill = $("alarm-pill");
  if (alarmPill) {
    const alarmState = rtc.alarm_state;
    const map = {
      set: ["RTC 已设置", "pill--ok"],
      stale: ["RTC 待重设", "pill--warn"],
      mismatch: ["RTC 待重设", "pill--warn"],
      disabled: ["定时开机停用", "pill--muted"],
      unavailable: ["无 RTC", "pill--error"],
      error: ["RTC 设置失败", "pill--error"],
    };
    const [label, className] = map[alarmState] || ["RTC —", "pill--muted"];
    alarmPill.textContent = label;
    alarmPill.className = className;
  }

  // Wakeup card status
  const alarmStateEl = $("wakeup-alarm-state");
  text(alarmStateEl, ALARM_STATE_TEXT[rtc.alarm_state] || rtc.alarm_state || "—");
  if (alarmStateEl) alarmStateEl.className = ALARM_STATE_CLASS[rtc.alarm_state] || "";
  text($("wakeup-alarm-now"), rtc.wakealarm_at ? formatDateTime(rtc.wakealarm_at) : "无闹钟");
  text($("wakeup-next"), rtc.next_wakeup_at ? formatDateTime(rtc.next_wakeup_at) : "—");

  // Shutdown card status
  const nextShutdown = payload.next_shutdown_at
    ? formatDateTime(payload.next_shutdown_at)
    : "—";
  const shutdownNextEl = $("shutdown-next");
  text(shutdownNextEl, nextShutdown);
  if (shutdownNextEl) shutdownNextEl.className = payload.next_shutdown_at ? "text--danger" : "";
  const once = settings.shutdown_once_at;
  text(
    $("shutdown-once-state"),
    once ? `${formatDateTime(once)}（一次性）` : "未设置",
  );
  const onceClear = $("shutdown-once-clear");
  if (onceClear) onceClear.disabled = !once || state.busy;

  // Explanatory fields
  text($("rtc-device"), rtc.device || "—");
  text($("helper-path"), helper.path || "—");
  text($("schedule-timezone"), payload.timezone || "—");

  const lastCheck = payload.last_check_at ? formatClock(payload.last_check_at) : "—";
  text(
    $("schedule-meta"),
    `时区 ${payload.timezone || "—"} · 上次校验 ${lastCheck}${
      payload.enabled ? "" : " · 功能已被配置停用（power_schedule.enabled=false）"
    }`,
  );

  alertError(payload.last_error || null);
}

function fillInputs(payload) {
  const settings = payload?.settings || {};
  const fields = {
    "wakeup-enabled": settings.wakeup_enabled,
    "wakeup-time": settings.wakeup_time,
    "shutdown-enabled": settings.shutdown_enabled,
    "shutdown-time": settings.shutdown_time,
  };
  for (const [id, value] of Object.entries(fields)) {
    const element = $(id);
    if (!element) continue;
    if (state.dirty.has(id) || document.activeElement === element) continue;
    if (element.type === "checkbox") element.checked = Boolean(value);
    else if (value) element.value = String(value);
  }
  const onceInput = $("shutdown-once-at");
  if (onceInput && !state.dirty.has("shutdown-once-at")) {
    onceInput.value = toLocalInputValue(settings.shutdown_once_at);
  }
}

function refreshInputs(payload) {
  fillInputs(payload);
}

/* ------------------------------------------------------------------ actions */

async function refresh(silent = true) {
  try {
    const payload = await apiSend("GET", "/api/v1/power-schedule");
    state.payload = payload;
    renderStatus(payload);
    fillInputs(payload);
    state.loaded = true;
  } catch (error) {
    if (!state.loaded) {
      text($("schedule-meta"), `状态不可用：${error.message}`);
      alertError(`无法读取定时电源状态：${error.message}`);
    }
  }
}

async function saveChanges(button, stateElement, changes, { confirmText = null } = {}) {
  if (state.busy) return;
  if (confirmText && !window.confirm(confirmText)) return;
  state.busy = true;
  setBusy(button, true);
  text(stateElement, "");
  try {
    const payload = await apiSend("PUT", "/api/v1/power-schedule", changes);
    state.dirty.clear();
    renderStatus(payload);
    fillInputs(payload);
    text(stateElement, `已保存 ${formatClock(new Date())}`);
  } catch (error) {
    text(stateElement, `保存失败：${error.message}`);
    alertError(error.message);
  } finally {
    state.busy = false;
    setBusy(button, false);
  }
}

function init() {
  for (const id of ["wakeup-enabled", "wakeup-time", "shutdown-enabled", "shutdown-time"]) {
    const element = $(id);
    if (element) element.addEventListener("input", () => markDirty(id));
  }
  const onceInput = $("shutdown-once-at");
  if (onceInput) onceInput.addEventListener("input", () => markDirty("shutdown-once-at"));

  $("wakeup-save")?.addEventListener("click", (event) => {
    const settings = state.payload?.settings || {};
    const changes = {};
    const enabled = $("wakeup-enabled");
    const time = $("wakeup-time");
    if (enabled && state.dirty.has("wakeup-enabled")) changes.wakeup_enabled = enabled.checked;
    if (time && state.dirty.has("wakeup-time") && time.value) changes.wakeup_time = time.value;
    if (!Object.keys(changes).length) {
      text($("wakeup-save-state"), "没有需要保存的修改");
      return;
    }
    if (changes.wakeup_enabled === true && !changes.wakeup_time && settings.wakeup_time) {
      changes.wakeup_time = settings.wakeup_time;
    }
    saveChanges(event.currentTarget, $("wakeup-save-state"), changes);
  });

  $("shutdown-save")?.addEventListener("click", (event) => {
    const changes = {};
    const enabled = $("shutdown-enabled");
    const time = $("shutdown-time");
    if (enabled && state.dirty.has("shutdown-enabled")) changes.shutdown_enabled = enabled.checked;
    if (time && state.dirty.has("shutdown-time") && time.value) changes.shutdown_time = time.value;
    if (!Object.keys(changes).length) {
      text($("shutdown-save-state"), "没有需要保存的修改");
      return;
    }
    saveChanges(event.currentTarget, $("shutdown-save-state"), changes);
  });

  $("shutdown-cancel")?.addEventListener("click", (event) => {
    saveChanges(
      event.currentTarget,
      $("shutdown-save-state"),
      { shutdown_enabled: false, shutdown_once_at: null },
      { confirmText: "确定取消自动关机吗？将同时清除待执行的临时关机。" },
    );
  });

  $("shutdown-once-set")?.addEventListener("click", (event) => {
    const input = $("shutdown-once-at");
    if (!input || !input.value) {
      text($("shutdown-once-state"), "请先选择临时关机时间");
      return;
    }
    const when = new Date(input.value);
    if (Number.isNaN(when.getTime()) || when.getTime() <= Date.now()) {
      text($("shutdown-once-state"), "临时关机时间必须晚于当前时间");
      return;
    }
    state.dirty.delete("shutdown-once-at");
    saveChanges(event.currentTarget, $("shutdown-once-state"), {
      shutdown_once_at: input.value,
    });
  });

  $("shutdown-once-clear")?.addEventListener("click", (event) => {
    state.dirty.delete("shutdown-once-at");
    saveChanges(event.currentTarget, $("shutdown-once-state"), { shutdown_once_at: null });
  });

  $("shutdown-now")?.addEventListener("click", async (event) => {
    if (state.busy) return;
    if (!window.confirm("确定要立即关机吗？机器将马上断电关闭。")) return;
    state.busy = true;
    const button = event.currentTarget;
    setBusy(button, true, "发送中…");
    text($("shutdown-now-state"), "");
    try {
      await apiSend("POST", "/api/v1/power-schedule/shutdown-now");
      text($("shutdown-now-state"), "关机指令已发送，机器即将关闭…");
      button.disabled = true;
      // The server is going down; stop refreshing so the page keeps its state.
      if (state.timer) {
        window.clearInterval(state.timer);
        state.timer = null;
      }
    } catch (error) {
      text($("shutdown-now-state"), `关机失败：${error.message}`);
      alertError(error.message);
    } finally {
      state.busy = false;
      setBusy(button, false);
    }
  });

  refresh({ silent: false });
  state.timer = window.setInterval(() => {
    if (document.visibilityState === "visible" && !state.busy) refresh();
  }, REFRESH_MS);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") refresh();
  });
}

init();