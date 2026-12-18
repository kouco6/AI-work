"""业务流程定时触发器的配置校验、下一次运行时间与标题模板计算。"""

from __future__ import annotations

import calendar
from datetime import datetime, timedelta
from typing import Any

DEFAULT_TZ_OFFSET_MINUTES = 480
SCHEDULE_MODES = {"minutes", "hourly", "daily", "weekly", "monthly", "once"}
WEEKDAY_LABELS = {1: "周一", 2: "周二", 3: "周三", 4: "周四", 5: "周五", 6: "周六", 7: "周日"}


def _as_int(value: Any, label: str, lo: int, hi: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} 必须是整数")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 必须是整数") from exc
    if parsed < lo or parsed > hi:
        raise ValueError(f"{label} 需在 {lo} 到 {hi} 之间")
    return parsed


def _parse_hhmm(value: Any) -> tuple[int, int]:
    if not isinstance(value, str) or ":" not in value.strip():
        raise ValueError("执行时间格式应为 HH:MM")
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError("执行时间格式应为 HH:MM")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError as exc:
        raise ValueError("执行时间格式应为 HH:MM") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("执行时间需在 00:00 到 23:59 之间")
    return hour, minute


def _parse_local_datetime(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} 不能为空")
    raw = value.strip()
    try:
        if len(raw) == 16:
            return datetime.strptime(raw, "%Y-%m-%dT%H:%M")
        return datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError as exc:
        raise ValueError(f"{label} 格式应为 YYYY-MM-DDTHH:MM") from exc


def tz_offset_minutes(config: dict[str, Any]) -> int:
    raw = config.get("timezone_offset_minutes")
    if raw in (None, ""):
        return DEFAULT_TZ_OFFSET_MINUTES
    return _as_int(raw, "时区偏移(分钟)", -720, 840)


def legacy_interval_seconds(config: dict[str, Any]) -> int:
    raw = config.get("interval_seconds")
    if raw in (None, "", 0):
        minutes = config.get("interval_minutes")
        if minutes in (None, "", 0):
            return 0
        try:
            return max(0, int(float(minutes) * 60))
        except (TypeError, ValueError):
            return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def validate_schedule_config(config: dict[str, Any]) -> None:
    if not isinstance(config, dict):
        raise ValueError("触发配置必须是对象")
    mode = config.get("schedule_mode")
    if not mode:
        if legacy_interval_seconds(config) <= 0:
            raise ValueError("请选择调度频率（如每天、每周或每 N 分钟）")
        return
    if mode not in SCHEDULE_MODES:
        raise ValueError(f"不支持的定时模式: {mode}")
    tz_offset_minutes(config)
    start_at = config.get("start_at")
    if start_at not in (None, ""):
        _parse_local_datetime(start_at, "开始生效时间")
    if mode == "minutes":
        _as_int(config.get("minute_interval", 30), "间隔分钟数", 1, 10080)
    elif mode == "hourly":
        _as_int(config.get("minute", 0), "每小时第几分钟", 0, 59)
    elif mode in {"daily", "weekly", "monthly"}:
        _parse_hhmm(config.get("time_of_day", "09:00"))
        if mode == "weekly":
            weekdays = config.get("weekdays")
            if not isinstance(weekdays, list) or not weekdays:
                raise ValueError("每周触发至少选择一天")
            for item in weekdays:
                _as_int(item, "星期", 1, 7)
        if mode == "monthly":
            _as_int(config.get("day_of_month", 1), "每月几号", 1, 31)
    elif mode == "once":
        _parse_local_datetime(config.get("run_at"), "仅一次执行时间")


def compute_next_run(config: dict[str, Any], *, now: datetime) -> datetime | None:
    """按配置计算严格晚于 now 的下一次 UTC 运行时间；仅一次已过期返回 None。"""
    validate_schedule_config(config)
    mode = config.get("schedule_mode")
    if not mode:
        interval = legacy_interval_seconds(config)
        return now + timedelta(seconds=interval) if interval > 0 else None

    offset = timedelta(minutes=tz_offset_minutes(config))
    local_now = now + offset
    start_local = (
        _parse_local_datetime(config.get("start_at"), "开始生效时间")
        if config.get("start_at") not in (None, "")
        else None
    )

    if mode == "once":
        run_local = _parse_local_datetime(config.get("run_at"), "仅一次执行时间")
        run_utc = run_local - offset
        return run_utc if run_utc > now else None

    if mode == "minutes":
        interval = _as_int(config.get("minute_interval", 30), "间隔分钟数", 1, 10080)
        step = timedelta(minutes=interval)
        if start_local is not None and start_local > local_now:
            next_local = start_local
        elif start_local is not None:
            elapsed = local_now - start_local
            steps = int(elapsed.total_seconds() // step.total_seconds()) + 1
            next_local = start_local + step * steps
        else:
            next_local = local_now + step
        return next_local - offset

    if mode == "hourly":
        minute = _as_int(config.get("minute", 0), "每小时第几分钟", 0, 59)
        candidate = local_now.replace(minute=minute, second=0, microsecond=0)
        if candidate <= local_now:
            candidate += timedelta(hours=1)
        while start_local is not None and candidate < start_local:
            candidate += timedelta(hours=1)
        return candidate - offset

    hour, minute = _parse_hhmm(config.get("time_of_day", "09:00"))

    if mode == "daily":
        candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= local_now:
            candidate += timedelta(days=1)
        while start_local is not None and candidate < start_local:
            candidate += timedelta(days=1)
        return candidate - offset

    if mode == "weekly":
        weekdays = {_as_int(item, "星期", 1, 7) for item in config.get("weekdays") or []}
        search_start = local_now.date()
        if start_local is not None and start_local.date() > search_start:
            search_start = start_local.date()
        for offset_days in range(0, 14):
            day = search_start + timedelta(days=offset_days)
            if day.isoweekday() not in weekdays:
                continue
            candidate = datetime(day.year, day.month, day.day, hour, minute)
            if candidate <= local_now:
                continue
            if start_local is not None and candidate < start_local:
                continue
            return candidate - offset
        return None

    if mode == "monthly":
        day_of_month = _as_int(config.get("day_of_month", 1), "每月几号", 1, 31)
        base_local = local_now
        if start_local is not None and start_local > base_local:
            base_local = start_local
        for month_offset in range(0, 25):
            index = base_local.year * 12 + (base_local.month - 1) + month_offset
            year, month = divmod(index, 12)
            month += 1
            if day_of_month > calendar.monthrange(year, month)[1]:
                continue
            candidate = datetime(year, month, day_of_month, hour, minute)
            if candidate <= local_now:
                continue
            if start_local is not None and candidate < start_local:
                continue
            return candidate - offset
        return None

    return None


def expand_title_template(
    template: str | None, *, now: datetime, config: dict[str, Any]
) -> str | None:
    if not isinstance(template, str) or not template.strip():
        return None
    try:
        offset = timedelta(minutes=tz_offset_minutes(config))
    except ValueError:
        offset = timedelta(minutes=DEFAULT_TZ_OFFSET_MINUTES)
    local_now = now + offset
    replacements = {
        "{date}": local_now.strftime("%Y-%m-%d"),
        "{time}": local_now.strftime("%H:%M"),
        "{datetime}": local_now.strftime("%Y-%m-%d %H:%M"),
        "{year}": local_now.strftime("%Y"),
        "{month}": local_now.strftime("%m"),
        "{day}": local_now.strftime("%d"),
        "{weekday}": WEEKDAY_LABELS.get(local_now.isoweekday(), ""),
    }
    result = template
    for key, value in replacements.items():
        result = result.replace(key, value)
    return result[:500]


def default_form_values(config: dict[str, Any]) -> dict[str, Any]:
    form = config.get("form")
    return dict(form) if isinstance(form, dict) else {}


def missing_required_defaults(definition: Any, config: dict[str, Any]) -> list[str]:
    form = default_form_values(config)
    return [
        field.label or field.key
        for field in getattr(definition, "start_form", []) or []
        if field.required and form.get(field.key) in (None, "", [])
    ]
