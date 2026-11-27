"""State persistence, per-run Markdown logging, and scheduled summary window checks."""

from __future__ import annotations

import datetime
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from config import TriageConfig


@dataclass
class TriagedItemRecord:
    message_id: str
    thread_id: str
    rule_id: str
    rule_name: str
    subject: str
    sender: str
    received: str
    status: str  # "success" | "failed" | "timeout" | "dry_run"
    tagged: bool
    summary: str
    actions: list[str] = field(default_factory=list)
    conversation_id: str | None = None
    match_reasons: list[str] = field(default_factory=list)
    follow_up_needed: bool = False
    error: str = ""


@dataclass
class RunLogData:
    run_id: str
    started_at: datetime.datetime
    lookback: str
    window_start_label: str
    scanned_count: int
    matched_count: int
    succeeded_count: int
    failed_count: int
    skipped_count: int
    dry_run: bool = False
    items: list[TriagedItemRecord] = field(default_factory=list)
    unmatched_brief: list[dict[str, str]] = field(default_factory=list)


def state_dir(root: Path) -> Path:
    return root / ".state"


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_state(root: Path) -> dict[str, Any]:
    return _read_json(state_dir(root) / "state.json", {})


def save_state(root: Path, state: dict[str, Any]) -> None:
    _write_json_atomic(state_dir(root) / "state.json", state)


def load_failures(root: Path) -> dict[str, dict[str, Any]]:
    data = _read_json(state_dir(root) / "failures.json", {})
    return data if isinstance(data, dict) else {}


def save_failures(root: Path, failures: dict[str, dict[str, Any]]) -> None:
    _write_json_atomic(state_dir(root) / "failures.json", failures)


def load_in_flight(root: Path, *, now_epoch: float | None = None) -> dict[str, dict[str, Any]]:
    """Return active (non-expired) in-flight message leases keyed by `<msg_id>::<rule_id>`."""
    raw = _read_json(state_dir(root) / "in_flight.json", {})
    if not isinstance(raw, dict):
        return {}
    now = now_epoch if now_epoch is not None else datetime.datetime.now(datetime.timezone.utc).timestamp()
    active: dict[str, dict[str, Any]] = {}
    for key, val in raw.items():
        if isinstance(val, dict) and float(val.get("expires_at", 0)) > now:
            active[key] = val
    return active


def save_in_flight(root: Path, leases: dict[str, dict[str, Any]]) -> None:
    _write_json_atomic(state_dir(root) / "in_flight.json", leases)


def claim_in_flight(
    root: Path,
    keys: list[str],
    *,
    run_id: str,
    ttl_seconds: int,
    now_epoch: float | None = None,
) -> tuple[list[str], list[str]]:
    """Atomically claim non-overlapping in-flight leases. Returns (claimed, already_active)."""
    now = now_epoch if now_epoch is not None else datetime.datetime.now(datetime.timezone.utc).timestamp()
    active = load_in_flight(root, now_epoch=now)
    claimed: list[str] = []
    skipped: list[str] = []
    for k in keys:
        if k in active:
            skipped.append(k)
        else:
            active[k] = {"run_id": run_id, "claimed_at": now, "expires_at": now + ttl_seconds}
            claimed.append(k)
    save_in_flight(root, active)
    return claimed, skipped


def release_in_flight(
    root: Path,
    keys: list[str],
    *,
    run_id: str | None = None,
    now_epoch: float | None = None,
) -> None:
    active = load_in_flight(root, now_epoch=now_epoch)
    changed = False
    for k in keys:
        entry = active.get(k)
        if entry is not None and (run_id is None or entry.get("run_id") == run_id):
            active.pop(k, None)
            changed = True
    if changed:
        save_in_flight(root, active)


def log_path_for(root: Path, dt: datetime.datetime) -> Path:
    date_dir = dt.strftime("%Y-%m-%d")
    stamp = dt.strftime("%Y-%m-%d_%H-%M-%S")
    return root / "logs" / date_dir / f"{stamp}.md"


def summary_path_for(root: Path, dt: datetime.datetime) -> Path:
    stamp = dt.strftime("%Y-%m-%d_%H-%M-%S")
    return root / "summaries" / f"{stamp}.md"


def render_run_log(run: RunLogData) -> str:
    mode_tag = " *(Dry Run)*" if run.dry_run else ""
    header_ts = run.started_at.strftime("%Y-%m-%d %H:%M:%S (%Z)")
    triaged_line = (
        f"`{run.matched_count} / {run.scanned_count}` emails matched (dry run)"
        if run.dry_run
        else f"`{run.succeeded_count} / {run.scanned_count}` emails triaged"
    )
    lines = [
        f"# Gmail Triage Run — {header_ts}{mode_tag}",
        "",
        f"- **Run ID**: `{run.run_id}`",
        f"- **Triaged**: {triaged_line}",
        f"- **Lookback**: `{run.lookback}` (since `{run.window_start_label}`)",
        (
            f"- **Counts**: Scanned `{run.scanned_count}` untriaged | "
            f"Matched `{run.matched_count}` | Succeeded `{run.succeeded_count}` | "
            f"Failed `{run.failed_count}` | Skipped `{run.skipped_count}`"
        ),
        "",
    ]

    if not run.items:
        lines.extend(
            [
                "## Result",
                "",
                "No emails matched any enabled triage rules.",
                "",
            ]
        )
    else:
        lines.extend(["## Triaged Messages", ""])
        for idx, item in enumerate(run.items, start=1):
            lines.append(f"### {idx}. [{item.rule_id}] {item.subject or '(no subject)'}")
            lines.append(
                f"- **Message ID**: `{item.message_id}` | **From**: {item.sender} | **Received**: {item.received}"
            )
            tag_text = "tagged" if item.tagged else "not tagged"
            lines.append(f"- **Status**: `{item.status}` | **Label**: {tag_text}")
            if item.match_reasons:
                lines.append(f"- **Matched**: `{', '.join(item.match_reasons)}`")
            if item.conversation_id:
                lines.append(
                    f"- **Worker**: [triage: {item.rule_id}](conversation://{item.conversation_id})"
                )
            if item.follow_up_needed:
                lines.append("- **Follow-up Needed**: Yes")
            lines.append(f"- **Summary**: {item.summary}")
            if item.actions:
                lines.append("- **Actions**:")
                for act in item.actions:
                    lines.append(f"  - {act}")
            if item.error:
                lines.append(f"- **Error**: `{item.error}`")
            lines.append("")

    if run.unmatched_brief:
        lines.extend(["## Unmatched Emails (FYI)", ""])
        for u in run.unmatched_brief:
            lines.append(
                f"- `{u.get('received', '')}` — **{u.get('subject', '(no subject)')}** (From: {u.get('sender', '')})"
            )
        lines.append("")

    return "\n".join(lines)


def write_run_log(root: Path, run: RunLogData) -> Path:
    path = log_path_for(root, run.started_at)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_run_log(run), encoding="utf-8")
    return path


def _parse_iso(ts: str | None, tz: ZoneInfo) -> datetime.datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.astimezone(tz)
    except ValueError:
        return None


def compute_latest_schedule_slot(
    schedule_times: list[str], now_local: datetime.datetime
) -> datetime.datetime | None:
    """Return the most recent scheduled slot <= now_local."""
    if not schedule_times:
        return None
    tz = now_local.tzinfo
    candidates: list[datetime.datetime] = []
    for day_offset in (-1, 0):
        day = (now_local + datetime.timedelta(days=day_offset)).date()
        for hhmm in schedule_times:
            hh_str, mm_str = hhmm.split(":")
            slot = datetime.datetime(
                day.year, day.month, day.day, int(hh_str), int(mm_str), 0, tzinfo=tz
            )
            if slot <= now_local:
                candidates.append(slot)
    return max(candidates) if candidates else None


def compute_next_schedule_slot(
    schedule_times: list[str], now_local: datetime.datetime
) -> datetime.datetime | None:
    """Return the earliest scheduled slot strictly after now_local."""
    if not schedule_times:
        return None
    tz = now_local.tzinfo
    candidates: list[datetime.datetime] = []
    for day_offset in (0, 1):
        day = (now_local + datetime.timedelta(days=day_offset)).date()
        for hhmm in schedule_times:
            hh_str, mm_str = hhmm.split(":")
            slot = datetime.datetime(
                day.year, day.month, day.day, int(hh_str), int(mm_str), 0, tzinfo=tz
            )
            if slot > now_local:
                candidates.append(slot)
    return min(candidates) if candidates else None


def collect_logs_since(
    root: Path, since_dt: datetime.datetime | None, tz: ZoneInfo
) -> list[Path]:
    """Return sorted triage log files whose timestamp is strictly after `since_dt`."""
    logs_root = root / "logs"
    if not logs_root.is_dir():
        return []
    found: list[tuple[datetime.datetime, Path]] = []
    for md_file in sorted(logs_root.glob("????-??-??/????-??-??_??-??-??.md")):
        stem = md_file.stem
        try:
            file_dt = datetime.datetime.strptime(stem, "%Y-%m-%d_%H-%M-%S").replace(tzinfo=tz)
        except ValueError:
            continue
        if since_dt is None or file_dt > since_dt:
            found.append((file_dt, md_file))
    found.sort(key=lambda pair: pair[0])
    return [p for _, p in found]


def evaluate_summary_due(
    cfg: TriageConfig,
    state: dict[str, Any],
    *,
    now: datetime.datetime | None = None,
    force: bool = False,
    init_baseline_if_missing: bool = True,
) -> dict[str, Any]:
    """Check whether a scheduled summary digest is due and gather logs in its window."""
    tz = ZoneInfo(cfg.summary.timezone)
    now_local = (now.astimezone(tz) if now else datetime.datetime.now(tz))

    if not cfg.summary.enabled and not force:
        return {"due": False, "reason": "summary disabled"}

    last_slot = _parse_iso(state.get("last_summary_slot"), tz)
    last_at = _parse_iso(state.get("last_summary_at"), tz)
    next_slot = compute_next_schedule_slot(cfg.summary.schedule_times, now_local)

    # Mode 1: Clock-based schedule_times (e.g. ["09:00", "21:00"])
    if cfg.summary.schedule_times:
        latest_slot = compute_latest_schedule_slot(cfg.summary.schedule_times, now_local)
        if latest_slot is None:
            return {"due": False, "reason": "no schedule_times matched"}

        if last_slot is None and not force:
            if init_baseline_if_missing:
                state["last_summary_slot"] = latest_slot.isoformat()
                save_state(cfg.root, state)
            return {
                "due": False,
                "reason": "initialized summary baseline to latest slot; will trigger at next scheduled time",
                "baseline_slot": latest_slot.isoformat(),
                "next_slot": next_slot.isoformat() if next_slot else None,
            }

        is_due = force or (last_slot is not None and latest_slot > last_slot)
        since_dt = last_at or last_slot
        log_files = collect_logs_since(cfg.root, since_dt, tz)
        if is_due and not log_files and not cfg.summary.notify_empty and not force:
            # Advance slot silently when notify_empty is false
            state["last_summary_slot"] = latest_slot.isoformat()
            state["last_summary_at"] = now_local.isoformat()
            save_state(cfg.root, state)
            return {
                "due": False,
                "reason": "slot reached with no logs and notify_empty=false",
                "slot": latest_slot.isoformat(),
                "next_slot": next_slot.isoformat() if next_slot else None,
            }

        return {
            "due": is_due,
            "slot": latest_slot.isoformat(),
            "window_start": since_dt.isoformat() if since_dt else None,
            "window_end": now_local.isoformat(),
            "next_slot": next_slot.isoformat() if next_slot else None,
            "log_files": [str(p) for p in log_files],
            "delivery": cfg.summary.delivery,
            "to": cfg.summary.to,
            "subject_prefix": cfg.summary.subject_prefix,
            "summary_output_path": str(summary_path_for(cfg.root, now_local)),
        }

    # Mode 2: Rolling interval_hours
    interval_hours = cfg.summary.interval_hours or 6.0
    if last_at is None and not force:
        if init_baseline_if_missing:
            state["last_summary_at"] = now_local.isoformat()
            state["last_summary_slot"] = now_local.isoformat()
            save_state(cfg.root, state)
        return {
            "due": False,
            "reason": "initialized interval baseline; will trigger after interval_hours",
            "interval_hours": interval_hours,
        }

    elapsed = (now_local - last_at).total_seconds() if last_at else float("inf")
    is_due = force or elapsed >= interval_hours * 3600.0
    log_files = collect_logs_since(cfg.root, last_at, tz)
    if is_due and not log_files and not cfg.summary.notify_empty and not force:
        state["last_summary_at"] = now_local.isoformat()
        state["last_summary_slot"] = now_local.isoformat()
        save_state(cfg.root, state)
        return {"due": False, "reason": "interval reached with no logs and notify_empty=false"}

    return {
        "due": is_due,
        "slot": now_local.isoformat(),
        "window_start": last_at.isoformat() if last_at else None,
        "window_end": now_local.isoformat(),
        "log_files": [str(p) for p in log_files],
        "delivery": cfg.summary.delivery,
        "to": cfg.summary.to,
        "subject_prefix": cfg.summary.subject_prefix,
        "summary_output_path": str(summary_path_for(cfg.root, now_local)),
    }
