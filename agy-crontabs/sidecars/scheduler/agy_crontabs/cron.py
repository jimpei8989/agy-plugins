"""Pure-Python 5-field cron parser and DST-aware next-run calculator (stdlib zoneinfo)."""

from __future__ import annotations

import calendar
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_TZ_PREFIX_RE = re.compile(r"^(?:CRON_TZ|TZ)=(\S+)$")

_MACROS: dict[str, str] = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}

_MONTH_NAMES: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}

_DOW_NAMES: dict[str, int] = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}


def resolve_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ValueError(f"unknown IANA timezone {name!r}") from exc


def host_timezone_name() -> str:
    """Best-effort IANA name of the host timezone."""
    env_tz = os.environ.get("TZ", "").strip().lstrip(":")
    if env_tz:
        try:
            ZoneInfo(env_tz)
            return env_tz
        except Exception:
            pass
    try:
        target = os.path.realpath("/etc/localtime")
        marker = "zoneinfo/"
        if marker in target:
            candidate = target.split(marker, 1)[1]
            ZoneInfo(candidate)
            return candidate
    except Exception:
        pass
    try:
        with open("/etc/timezone", "r", encoding="utf-8") as fh:
            candidate = fh.read().strip()
        if candidate:
            ZoneInfo(candidate)
            return candidate
    except Exception:
        pass
    return "UTC"


def host_timezone() -> tzinfo:
    name = host_timezone_name()
    try:
        return ZoneInfo(name)
    except Exception:
        return datetime.now().astimezone().tzinfo or timezone.utc


def _replace_names(token: str, names: dict[str, int]) -> str:
    low = token.lower()
    for word, num in names.items():
        low = re.sub(rf"\b{word}\b", str(num), low)
    return low


def _parse_field(
    token: str,
    min_val: int,
    max_val: int,
    names: dict[str, int] | None = None,
    sunday_seven: bool = False,
) -> tuple[frozenset[int], bool]:
    """Parse one cron field. Returns ``(values, is_wildcard)``."""
    raw = token.strip()
    if not raw:
        raise ValueError("empty cron field")
    is_wildcard = raw == "*"
    norm = _replace_names(raw, names) if names else raw
    upper_bound = 7 if sunday_seven else max_val
    result: set[int] = set()

    for part in norm.split(","):
        if not part:
            raise ValueError(f"empty list segment in cron field {token!r}")
        step = 1
        if "/" in part:
            base, step_str = part.split("/", 1)
            if not step_str.isdigit() or int(step_str) <= 0:
                raise ValueError(f"invalid step {step_str!r} in cron field {token!r}")
            step = int(step_str)
        else:
            base = part

        if base == "*":
            lo, hi = min_val, max_val
        elif "-" in base:
            lo_str, hi_str = base.split("-", 1)
            if not (lo_str.isdigit() and hi_str.isdigit()):
                raise ValueError(f"invalid range {base!r} in cron field {token!r}")
            lo, hi = int(lo_str), int(hi_str)
            if lo < min_val or hi > upper_bound or lo > hi:
                raise ValueError(f"range {base!r} out of bounds [{min_val}..{upper_bound}]")
        else:
            if not base.isdigit():
                raise ValueError(f"invalid value {base!r} in cron field {token!r}")
            val = int(base)
            if val < min_val or val > upper_bound:
                raise ValueError(f"value {val} out of bounds [{min_val}..{upper_bound}]")
            if "/" in part:
                lo, hi = val, max_val
            else:
                lo, hi = val, val

        for v in range(lo, hi + 1, step):
            result.add(0 if (sunday_seven and v == 7) else v)

    if not result:
        raise ValueError(f"cron field {token!r} matched no values")
    return frozenset(result), is_wildcard


def _cron_dow(year: int, month: int, day: int) -> int:
    # Python calendar.weekday: Mon=0..Sun=6 -> Cron: Sun=0, Mon=1..Sat=6
    return (calendar.weekday(year, month, day) + 1) % 7


def _wall_time_exists(year: int, month: int, day: int, hour: int, minute: int, tz: tzinfo) -> datetime | None:
    """Return aware datetime if wall time exists in ``tz`` (skipping spring-forward gaps)."""
    dt = datetime(year, month, day, hour, minute, 0, 0, tzinfo=tz, fold=0)
    roundtrip = dt.astimezone(timezone.utc).astimezone(tz)
    if (
        roundtrip.year == year
        and roundtrip.month == month
        and roundtrip.day == day
        and roundtrip.hour == hour
        and roundtrip.minute == minute
    ):
        return dt
    return None


@dataclass(frozen=True)
class CronSpec:
    raw: str
    expr: str
    tz: tzinfo
    tz_name: str
    explicit_tz: bool
    minutes: frozenset[int]
    hours: frozenset[int]
    doms: frozenset[int]
    months: frozenset[int]
    dows: frozenset[int]
    dom_star: bool
    dow_star: bool

    def _day_matches(self, year: int, month: int, day: int) -> bool:
        dom_ok = day in self.doms
        dow_ok = _cron_dow(year, month, day) in self.dows
        if self.dom_star and self.dow_star:
            return True
        if self.dom_star:
            return dow_ok
        if self.dow_star:
            return dom_ok
        # Standard Vixie cron union rule when both DOM and DOW are explicitly restricted.
        return dom_ok or dow_ok

    def next_after(self, after: datetime) -> datetime:
        """Compute the earliest matching instant strictly after ``after``."""
        base = after if after.tzinfo is not None else after.replace(tzinfo=timezone.utc)
        local = base.astimezone(self.tz).replace(second=0, microsecond=0) + timedelta(minutes=1)

        sorted_months = sorted(self.months)
        sorted_hours = sorted(self.hours)
        sorted_minutes = sorted(self.minutes)

        year, month, day, hour, minute = local.year, local.month, local.day, local.hour, local.minute
        max_year = year + 8  # Covers leap-year Feb 29 cycles with margin.

        while year <= max_year:
            if month not in self.months:
                nxt_months = [m for m in sorted_months if m > month]
                if nxt_months:
                    month = nxt_months[0]
                else:
                    year += 1
                    month = sorted_months[0]
                day, hour, minute = 1, 0, 0
                continue

            days_in_month = calendar.monthrange(year, month)[1]
            if day > days_in_month or not self._day_matches(year, month, day):
                day += 1
                hour, minute = 0, 0
                if day > days_in_month:
                    day = 1
                    month += 1
                    if month > 12:
                        month = 1
                        year += 1
                continue

            if hour not in self.hours:
                nxt_hours = [h for h in sorted_hours if h > hour]
                if nxt_hours:
                    hour = nxt_hours[0]
                    minute = 0
                else:
                    day += 1
                    hour, minute = 0, 0
                continue

            if minute not in self.minutes:
                nxt_mins = [m for m in sorted_minutes if m > minute]
                if nxt_mins:
                    minute = nxt_mins[0]
                else:
                    hour += 1
                    minute = 0
                    if hour > 23:
                        day += 1
                        hour = 0
                continue

            candidate = _wall_time_exists(year, month, day, hour, minute, self.tz)
            if candidate is not None and candidate > base:
                return candidate

            # Non-existent DST gap minute (or ambiguous fold boundary before base): step 1 minute.
            minute += 1
            if minute > 59:
                minute = 0
                hour += 1
                if hour > 23:
                    hour = 0
                    day += 1

        raise ValueError(f"cron expression {self.raw!r} produced no match within 8 years")


def parse_cron(cron: str, default_tz: str | None = None) -> CronSpec:
    """Parse ``[CRON_TZ=<IANA>|TZ=<IANA>] <5-field cron | @macro>``."""
    tokens = (cron or "").strip().split()
    tz_name: str | None = None
    while tokens:
        m = _TZ_PREFIX_RE.match(tokens[0])
        if not m:
            break
        tz_name = m.group(1)
        tokens = tokens[1:]

    if not tokens:
        raise ValueError("empty cron expression")

    if tokens[0].startswith("@"):
        if len(tokens) != 1 or tokens[0].lower() not in _MACROS:
            raise ValueError(f"unknown cron macro {' '.join(tokens)!r}")
        expr = _MACROS[tokens[0].lower()]
        fields = expr.split()
    else:
        if len(tokens) != 5:
            raise ValueError(f"cron must have 5 fields (min hour dom month dow), got {len(tokens)}")
        fields = tokens
        expr = " ".join(fields)

    minutes, _ = _parse_field(fields[0], 0, 59)
    hours, _ = _parse_field(fields[1], 0, 23)
    doms, dom_star = _parse_field(fields[2], 1, 31)
    months, _ = _parse_field(fields[3], 1, 12, names=_MONTH_NAMES)
    dows, dow_star = _parse_field(fields[4], 0, 6, names=_DOW_NAMES, sunday_seven=True)

    explicit = tz_name is not None
    if tz_name:
        tz: tzinfo = resolve_zone(tz_name)
    elif default_tz:
        tz = resolve_zone(default_tz)
        tz_name = default_tz
    else:
        tz_name = host_timezone_name()
        tz = host_timezone()

    return CronSpec(
        raw=cron.strip(),
        expr=expr,
        tz=tz,
        tz_name=tz_name,
        explicit_tz=explicit,
        minutes=minutes,
        hours=hours,
        doms=doms,
        months=months,
        dows=dows,
        dom_star=dom_star,
        dow_star=dow_star,
    )
