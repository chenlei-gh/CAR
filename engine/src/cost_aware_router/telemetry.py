"""Privacy-safe parser and reconciler for local Zed agent telemetry logs.

Only allow-listed structural metadata and numeric usage fields are extracted.
Prompt text, message bodies, code snippets, tool payloads, and credentials are
never read or stored.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .models import utc_now_iso

ALLOWED_EVENT_TYPES = (
    "Agent Thread Completion",
    "Agent Thread Completion Usage Updated",
    "Agent Turn Completed",
    "Subagent Started",
    "Subagent Completed",
    "Agent Compaction Completed",
)

_ALLOWED_EVENT_SET = frozenset(ALLOWED_EVENT_TYPES)


def default_zed_telemetry_path() -> Path:
    """Return the default local Zed telemetry.log path for the current platform."""
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Logs" / "Zed" / "telemetry.log"
    if sys.platform == "win32":
        return home / "AppData" / "Local" / "Zed" / "logs" / "telemetry.log"
    return home / ".local" / "share" / "zed" / "logs" / "telemetry.log"


def _opt_str(value: Any, max_len: int = 200) -> Optional[str]:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s or len(s) > max_len:
        return None
    return s


def _opt_nonneg_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _opt_bool_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return 1 if value else 0
    return None


def _compute_session_anchor(lines: Sequence[str], source_name: str) -> str:
    """Compute a stable fingerprint for a telemetry log session without storing content."""
    h = hashlib.sha256()
    h.update(source_name.encode("utf-8", errors="replace"))
    for line in lines[:5]:
        h.update(b"\n")
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict):
            et = str(obj.get("event_type") or "")
            ms = obj.get("milliseconds_since_first_event")
            ep = obj.get("event_properties") if isinstance(obj.get("event_properties"), dict) else {}
            es = str(ep.get("event_source") or "")
            tid = str(ep.get("thread_id") or ep.get("session") or "")
            h.update(f"{et}|{ms}|{es}|{tid}".encode("utf-8", errors="replace"))
    return h.hexdigest()[:16]


def _make_event_key(session_anchor: str, line_no: int, record: Dict[str, Any]) -> str:
    payload = "|".join(
        str(record.get(k) if record.get(k) is not None else "")
        for k in (
            "event_type",
            "thread_id",
            "parent_thread_id",
            "prompt_id",
            "model",
            "model_provider",
            "attempt",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
            "turn_time_ms",
            "status",
            "depth",
            "is_resumed",
        )
    )
    raw = f"{session_anchor}|{line_no}|{payload}"
    return "ztel_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:28]


def parse_zed_telemetry_log(path: Path) -> Dict[str, Any]:
    """Parse allow-listed structural events from a local Zed telemetry.log file.

    Returns a dict with ``events`` (list of sanitized row dicts), ``session_anchor``,
    ``total_lines``, ``ignored_events``, and ``malformed_lines``.
    Never derives per-completion latency from ``milliseconds_since_first_event`` because
    that counter resets across flush batches. Never fabricates ``cost_usd``.
    """
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(f"Telemetry log not found: {target}")
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    session_anchor = _compute_session_anchor(lines, target.name)
    now = utc_now_iso()

    events: List[Dict[str, Any]] = []
    ignored_events = 0
    malformed_lines = 0

    for line_no, raw_line in enumerate(lines, 1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            malformed_lines += 1
            continue
        if not isinstance(obj, dict):
            malformed_lines += 1
            continue
        event_type = obj.get("event_type")
        if event_type not in _ALLOWED_EVENT_SET:
            ignored_events += 1
            continue
        ep = obj.get("event_properties")
        if not isinstance(ep, dict):
            malformed_lines += 1
            continue

        # Normalize identifiers across Zed's thread_id vs session conventions.
        if event_type in ("Subagent Started", "Subagent Completed"):
            thread_id = _opt_str(ep.get("subagent_session"))
            parent_thread_id = _opt_str(ep.get("session"))
        elif event_type == "Agent Turn Completed":
            thread_id = _opt_str(ep.get("session"))
            parent_thread_id = _opt_str(ep.get("parent_session_id"))
        else:
            thread_id = _opt_str(ep.get("thread_id"))
            parent_thread_id = _opt_str(ep.get("parent_thread_id"))

        model = _opt_str(ep.get("model"))
        model_provider = _opt_str(ep.get("model_provider"))
        # Preserve Zed's exact model ID verbatim only when Zed emits a qualified provider/model
        # (Agent Turn Completed has no separate model_provider). Never silently merge aliases.
        canonical_model_id: Optional[str] = None
        if event_type == "Agent Turn Completed" and model and "/" in model:
            canonical_model_id = model

        record: Dict[str, Any] = {
            "source": "zed_telemetry_log",
            "event_type": event_type,
            "thread_id": thread_id,
            "parent_thread_id": parent_thread_id,
            "prompt_id": _opt_str(ep.get("prompt_id")),
            "model": model,
            "model_provider": model_provider,
            "canonical_model_id": canonical_model_id,
            "attempt": _opt_nonneg_int(ep.get("attempt")),
            "input_tokens": _opt_nonneg_int(ep.get("input_tokens")),
            "output_tokens": _opt_nonneg_int(ep.get("output_tokens")),
            "cache_read_tokens": _opt_nonneg_int(ep.get("cache_read_input_tokens")),
            "cache_creation_tokens": _opt_nonneg_int(ep.get("cache_creation_input_tokens")),
            "turn_time_ms": _opt_nonneg_int(ep.get("turn_time_ms")),
            "status": _opt_str(ep.get("status"), 64),
            "depth": _opt_nonneg_int(ep.get("depth")),
            "is_resumed": _opt_bool_int(ep.get("is_resumed")),
            "cost_usd": None,
            "session_anchor": session_anchor,
            "line_no": line_no,
            "imported_at": now,
        }
        record["event_key"] = _make_event_key(session_anchor, line_no, record)
        events.append(record)

    return {
        "source_path": str(target),
        "session_anchor": session_anchor,
        "total_lines": len(lines),
        "events_parsed": len(events),
        "ignored_events": ignored_events,
        "malformed_lines": malformed_lines,
        "events": events,
    }


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except Exception:
        return default


def summarize_telemetry_rows(
    rows: Sequence[Any],
    *,
    linked_thread_ids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Aggregate imported Zed telemetry rows with completion-segment usage deduplication.

    Zed emits multiple ``Agent Thread Completion Usage Updated`` events per completion
    (typically an initial all-zero placeholder followed by final token counts). We group
    usage updates into the active ``(session_anchor, thread_id, prompt_id)`` segment opened
    by each ``Agent Thread Completion`` event and take the maximum per-field token count
    within that segment so streaming updates are never double-counted.
    """
    ordered = sorted(
        rows,
        key=lambda r: (
            str(_row_get(r, "session_anchor") or ""),
            int(_row_get(r, "line_no") or 0),
            str(_row_get(r, "event_key") or ""),
        ),
    )

    completions = 0
    usage_events = 0
    turns = 0
    timed_turns = 0
    subagent_started = 0
    subagent_completed = 0
    compactions = 0

    unique_threads: Set[str] = set()
    unique_subagent_threads: Set[str] = set()
    parent_by_thread: Dict[str, str] = {}
    models_observed: Set[str] = set()
    canonical_models_observed: Set[str] = set()
    turn_times_by_thread: Dict[str, List[int]] = {}

    # Active completion segment state per (session_anchor, thread_id, prompt_id)
    seg_seq: Dict[Tuple[str, str, str], int] = {}
    segments: Dict[Tuple[str, str, str, int], Dict[str, Any]] = {}
    # Per-thread token totals after segment deduplication
    thread_usage: Dict[str, Dict[str, int]] = {}
    thread_models: Dict[str, Set[str]] = {}
    thread_linked_tasks: Dict[str, Set[str]] = {}
    linked_events = 0

    for row in ordered:
        et = str(_row_get(row, "event_type") or "")
        sa = str(_row_get(row, "session_anchor") or "")
        tid = _row_get(row, "thread_id")
        ptid = _row_get(row, "parent_thread_id")
        pid = str(_row_get(row, "prompt_id") or "")
        model = _row_get(row, "model")
        provider = _row_get(row, "model_provider")
        canon = _row_get(row, "canonical_model_id")
        ltask = _row_get(row, "linked_task_id")

        if ltask:
            linked_events += 1
            if tid:
                thread_linked_tasks.setdefault(str(tid), set()).add(str(ltask))

        if tid:
            unique_threads.add(str(tid))
            if ptid:
                parent_by_thread[str(tid)] = str(ptid)
                unique_subagent_threads.add(str(tid))
        if model:
            label = f"{provider}/{model}" if provider and "/" not in str(model) else str(model)
            models_observed.add(label)
            if tid:
                thread_models.setdefault(str(tid), set()).add(canon or label)
        if canon:
            canonical_models_observed.add(str(canon))

        if et == "Agent Thread Completion":
            completions += 1
            skey = (sa, str(tid or ""), pid)
            seq = seg_seq.get(skey, 0) + 1
            seg_seq[skey] = seq
            segments[(sa, str(tid or ""), pid, seq)] = {
                "thread_id": str(tid or ""),
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
                "has_usage": False,
                "model": canon or model,
                "model_provider": provider,
            }
        elif et == "Agent Thread Completion Usage Updated":
            usage_events += 1
            skey = (sa, str(tid or ""), pid)
            seq = seg_seq.get(skey, 0)
            seg_key = (sa, str(tid or ""), pid, seq)
            seg = segments.setdefault(
                seg_key,
                {
                    "thread_id": str(tid or ""),
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_creation_tokens": 0,
                    "has_usage": False,
                    "model": canon or model,
                    "model_provider": provider,
                },
            )
            seg["has_usage"] = True
            for f in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"):
                val = _opt_nonneg_int(_row_get(row, f))
                if val is not None and val > seg[f]:
                    seg[f] = val
        elif et == "Agent Turn Completed":
            turns += 1
            tms = _opt_nonneg_int(_row_get(row, "turn_time_ms"))
            if tms is not None:
                timed_turns += 1
                if tid:
                    turn_times_by_thread.setdefault(str(tid), []).append(tms)
        elif et == "Subagent Started":
            subagent_started += 1
            if tid:
                unique_subagent_threads.add(str(tid))
        elif et == "Subagent Completed":
            subagent_completed += 1
            if tid:
                unique_subagent_threads.add(str(tid))
        elif et == "Agent Compaction Completed":
            compactions += 1

    total_in = total_out = total_cr = total_cc = 0
    completions_with_usage = 0
    for seg in segments.values():
        if not seg["has_usage"]:
            continue
        completions_with_usage += 1
        total_in += seg["input_tokens"]
        total_out += seg["output_tokens"]
        total_cr += seg["cache_read_tokens"]
        total_cc += seg["cache_creation_tokens"]
        tid = seg["thread_id"]
        if tid:
            u = thread_usage.setdefault(
                tid,
                {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_creation_tokens": 0,
                    "completions_with_usage": 0,
                },
            )
            u["input_tokens"] += seg["input_tokens"]
            u["output_tokens"] += seg["output_tokens"]
            u["cache_read_tokens"] += seg["cache_read_tokens"]
            u["cache_creation_tokens"] += seg["cache_creation_tokens"]
            u["completions_with_usage"] += 1

    all_linked_threads: Set[str] = set(thread_linked_tasks.keys())
    if linked_thread_ids:
        all_linked_threads.update(str(t) for t in linked_thread_ids if t)

    matched_threads = sorted(unique_threads & all_linked_threads)
    unmatched_threads = sorted(unique_threads - all_linked_threads)
    matched_subagents = sorted(unique_subagent_threads & all_linked_threads)
    unmatched_subagents = sorted(unique_subagent_threads - all_linked_threads)

    thread_summaries: List[Dict[str, Any]] = []
    for tid in sorted(unique_threads):
        u = thread_usage.get(tid, {})
        times = turn_times_by_thread.get(tid, [])
        thread_summaries.append(
            {
                "thread_id": tid,
                "parent_thread_id": parent_by_thread.get(tid),
                "is_subagent": tid in unique_subagent_threads,
                "linked": tid in all_linked_threads,
                "linked_task_ids": sorted(thread_linked_tasks.get(tid, set())),
                "models": sorted(thread_models.get(tid, set())),
                "input_tokens": u.get("input_tokens", 0) if u else None,
                "output_tokens": u.get("output_tokens", 0) if u else None,
                "cache_read_tokens": u.get("cache_read_tokens", 0) if u else None,
                "cache_creation_tokens": u.get("cache_creation_tokens", 0) if u else None,
                "completions_with_usage": u.get("completions_with_usage", 0),
                "turn_count": len(times),
                "turn_time_ms_total": sum(times) if times else None,
            }
        )

    return {
        "total_events": len(rows),
        "completions": completions,
        "usage_events": usage_events,
        "completions_with_usage": completions_with_usage,
        "turns": turns,
        "timed_turns_count": timed_turns,
        "subagent_started": subagent_started,
        "subagent_completed": subagent_completed,
        "compactions": compactions,
        "unique_threads": len(unique_threads),
        "unique_subagent_threads": len(unique_subagent_threads),
        "linked_events": linked_events,
        "matched_threads_count": len(matched_threads),
        "unmatched_threads_count": len(unmatched_threads),
        "unmatched_threads": unmatched_threads,
        "matched_subagent_threads_count": len(matched_subagents),
        "unmatched_subagent_threads_count": len(unmatched_subagents),
        "thread_coverage": (
            round(len(matched_threads) / len(unique_threads), 4) if unique_threads else None
        ),
        "subagent_coverage": (
            round(len(matched_subagents) / len(unique_subagent_threads), 4)
            if unique_subagent_threads
            else None
        ),
        "models_observed": sorted(models_observed),
        "canonical_models_observed": sorted(canonical_models_observed),
        "token_totals": {
            "input_tokens": total_in,
            "output_tokens": total_out,
            "cache_read_tokens": total_cr,
            "cache_creation_tokens": total_cc,
        },
        "cost_available": False,
        "per_completion_latency_available": False,
        "turn_time_ms_available": timed_turns > 0,
        "threads": thread_summaries,
    }
