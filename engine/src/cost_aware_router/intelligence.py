"""Model Intelligence engine (P0 pricing, P1 benchmarks, P2 fusion & cost optimization).

Design invariants:
- Stdlib-only (no external network SDKs or third-party dependencies).
- Zero fabricated prices or benchmark scores: missing values remain ``None`` (unknown),
  never coerced to ``0``.
- Dual-track pricing: ``channel`` (actual billing/user-supplied/provider API) is kept
  separate from ``reference`` (official vendor list / OpenRouter / LiteLLM / web research).
- Immutable append-only price version history: updates never overwrite old versions;
  rollback appends a new version copying the target snapshot.
- Locked prices are never auto-overwritten; sudden jumps, sudden zeros, and lower-priority
  conflicts are quarantined or marked ``pending_review``.
- Benchmark records preserve ``agent_harness``, ``benchmark_version``, ``measured_at``,
  and ``origin_id`` so citations are deduplicated and incompatible harnesses are never
  silently averaged together.
- Capability fusion blends external benchmark priors with verified, non-synthetic local
  outcomes using smooth Bayesian shrinkage (no abrupt step jumps).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import csv
import copy
import hashlib
import io
import json
import math
import re
import sqlite3
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .models import (
    EVIDENCE_PRIORITIES,
    EVIDENCE_PRIORITY_RANK,
    SYNTHETIC_SAMPLE_KINDS,
    utc_now_iso,
)

PRICE_TRACKS = ("channel", "reference")
PRICE_STATUSES = ("active", "superseded", "pending_review", "quarantined", "rolled_back")
MODEL_STATUSES = ("discovered", "active", "deprecated", "unmapped")
MODEL_KINDS = ("local", "reference_only")
LOCAL_DISCOVERY_SOURCES = (
    "policy_pricing",
    "policy_tiers",
    "ledger_calls",
    "zed_telemetry",
    "manual",
    "pricing_set",
    "provider_api",
)
REFERENCE_ONLY_DISCOVERY_SOURCES = (
    "openrouter",
    "litellm",
    "artificial_analysis",
    "swe_bench",
    "terminal_bench",
    "livebench",
    "arena",
    "aider",
    "livecodebench",
    "bfcl",
    "web_research",
)
ONLINE_BENCHMARK_SOURCES = ("swe_bench", "livebench")
SWE_BENCH_LEADERBOARDS_URL = (
    "https://raw.githubusercontent.com/swe-bench/swe-bench.github.io/master/data/leaderboards.json"
)
LIVEBENCH_BASE_URL = "https://livebench.ai"
LIVEBENCH_CATEGORY_DIMENSIONS: Dict[str, str] = {
    "Reasoning": "reasoning",
    "Coding": "coding",
    "Agentic Coding": "tool_use",
    "Mathematics": "reasoning",
    "Language": "instruction_following",
    "Instruction Following": "instruction_following",
    "Math": "reasoning",
    "IF": "instruction_following",
    "Data Analysis": "reasoning",
    "Long Agentic": "tool_use",
    "Browser": "tool_use",
    "Research": "reasoning",
    "Design": "coding",
}
BENCHMARK_SOURCES = (
    "artificial_analysis",
    "swe_bench",
    "terminal_bench",
    "livebench",
    "arena",
    "aider",
    "livecodebench",
    "bfcl",
    "manual",
    "web_research",
)
BENCHMARK_DIMENSIONS = (
    "overall",
    "reasoning",
    "architecture",
    "coding",
    "bugfix",
    "review",
    "tool_use",
    "long_context",
    "chinese",
    "instruction_following",
    "factuality",
    "speed",
)
SCORE_SCALES = ("0_100", "0_1", "elo", "tok_per_sec", "ms")

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
LITELLM_PRICING_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)
DEFAULT_PRICE_TTL_HOURS = 24
DEFAULT_BENCHMARK_STALE_DAYS = 7
MAX_FETCH_BYTES = 16 * 1024 * 1024
DEFAULT_FETCH_TIMEOUT_SECONDS = 15

PRICE_RATE_FIELDS = (
    "input_per_1m_usd",
    "output_per_1m_usd",
    "cache_read_per_1m_usd",
    "cache_write_per_1m_usd",
    "reasoning_per_1m_usd",
)

# Maps CAR task_class to the benchmark dimensions most relevant for routing.
TASK_CLASS_DIMENSIONS: Dict[str, Tuple[str, ...]] = {
    "simple_qa": ("overall", "factuality", "instruction_following"),
    "simple_edit": ("coding", "instruction_following", "speed"),
    "standard_bugfix": ("bugfix", "coding", "tool_use"),
    "complex_bugfix": ("bugfix", "reasoning", "coding", "tool_use"),
    "refactor_large": ("coding", "architecture", "long_context"),
    "arch_decision": ("architecture", "reasoning", "factuality"),
    "research": ("reasoning", "factuality", "long_context"),
    "high_impact_decision": ("reasoning", "architecture", "factuality", "review"),
    "parallel_modules": ("coding", "tool_use", "speed"),
    "conflict_resolution": ("reasoning", "review", "factuality"),
}

# Default capability gate floors (0-100 normalized scale) for high-stakes roles/tasks.
ROLE_MIN_PRIOR_SCORE: Dict[str, float] = {
    "reviewer": 70.0,
    "critic": 70.0,
    "verifier": 65.0,
    "executor": 45.0,
    "researcher": 50.0,
    "orchestrator": 65.0,
}

INTELLIGENCE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS model_registry (
    model_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL DEFAULT 'unknown',
    upstream_model TEXT,
    canonical_alias TEXT,
    model_kind TEXT NOT NULL DEFAULT 'local',
    status TEXT NOT NULL DEFAULT 'discovered',
    discovered_from TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS model_price_versions (
    price_id TEXT PRIMARY KEY,
    model_id TEXT NOT NULL,
    track TEXT NOT NULL,
    version INTEGER NOT NULL,
    source_priority TEXT NOT NULL,
    source_name TEXT NOT NULL,
    source_url TEXT,
    currency TEXT NOT NULL DEFAULT 'USD',
    fx_rate_cny_per_usd REAL,
    input_per_1m_usd REAL,
    output_per_1m_usd REAL,
    cache_read_per_1m_usd REAL,
    cache_write_per_1m_usd REAL,
    reasoning_per_1m_usd REAL,
    long_context_tiers_json TEXT,
    raw_payload_json TEXT,
    fetched_at TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    expires_at TEXT,
    is_locked INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    anomaly_flags_json TEXT NOT NULL DEFAULT '[]',
    prev_price_id TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_price_ver_unique
    ON model_price_versions(model_id, track, version);
CREATE INDEX IF NOT EXISTS idx_price_ver_lookup
    ON model_price_versions(model_id, track, status);

CREATE TABLE IF NOT EXISTS model_benchmark_records (
    record_id TEXT PRIMARY KEY,
    model_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    benchmark_name TEXT NOT NULL,
    benchmark_version TEXT NOT NULL DEFAULT '',
    dimension TEXT NOT NULL,
    score REAL NOT NULL,
    score_scale TEXT NOT NULL DEFAULT '0_100',
    agent_harness TEXT,
    reasoning_config TEXT,
    token_budget TEXT,
    origin_id TEXT NOT NULL,
    source_url TEXT,
    measured_at TEXT,
    fetched_at TEXT NOT NULL,
    credibility_weight REAL NOT NULL DEFAULT 1.0,
    status TEXT NOT NULL DEFAULT 'active',
    notes TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_bench_model_dim
    ON model_benchmark_records(model_id, dimension, status);
CREATE INDEX IF NOT EXISTS idx_bench_origin
    ON model_benchmark_records(origin_id, benchmark_name, model_id);
"""


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return False
    for r in rows:
        name = r["name"] if isinstance(r, sqlite3.Row) else r[1]
        if str(name) == column:
            return True
    return False


def migrate_intelligence_columns(conn: sqlite3.Connection) -> bool:
    """Idempotently add new intelligence columns without implicit commits.

    Uses plain ``execute`` (never ``executescript``) so an enclosing transaction is
    preserved. Indexes on newly added columns are created only after ``ALTER TABLE``.
    Returns ``True`` only when ``model_kind`` was added by this call.
    """
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_registry'"
    ).fetchone()
    if has_table is None:
        return False
    added_kind = False
    if not _column_exists(conn, "model_registry", "model_kind"):
        conn.execute(
            "ALTER TABLE model_registry ADD COLUMN model_kind TEXT NOT NULL DEFAULT 'local'"
        )
        added_kind = True
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_model_registry_kind ON model_registry(model_kind)"
    )
    return added_kind


def _opt_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            num = float(s)
        except ValueError:
            return None
    elif isinstance(value, (int, float)):
        num = float(value)
    else:
        return None
    if not math.isfinite(num):
        return None
    return num


def _opt_nonneg_float(value: Any) -> Optional[float]:
    num = _opt_float(value)
    if num is None or num < 0:
        return None
    return round(num, 8)


def _opt_str(value: Any, max_len: int = 256) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    return s[:max_len]


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts or not isinstance(ts, str):
        return None
    raw = ts.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _split_provider_model(model_id: str) -> Tuple[str, str]:
    raw = str(model_id or "").strip()
    if "/" in raw:
        prov, name = raw.split("/", 1)
        return prov.strip() or "unknown", name.strip() or raw
    return "unknown", raw


_KNOWN_CHANNEL_PREFIXES = ("nonelinear/", "非线/")
_DATE_SUFFIX_RE = re.compile(r"[-_](?:\d{8}|\d{4})$")
_CALENDAR_DATE_SUFFIX_RE = re.compile(r"[-_](?:\d{4}-\d{2}-\d{2}|\d{8})$")
_TOKEN_SPLIT_RE = re.compile(r"[-_/:.\s]+")


def _strip_channel_and_provider(model_id: str) -> str:
    s = str(model_id or "").strip().lower()
    for pfx in _KNOWN_CHANNEL_PREFIXES:
        if s.startswith(pfx):
            s = s[len(pfx):]
            break
    if "/" in s:
        s = s.rsplit("/", 1)[-1]
    return s.strip()


def _strip_date_suffix(name: str) -> str:
    return _DATE_SUFFIX_RE.sub("", name).strip()


def _model_tokens(name: str) -> set:
    return {tok for tok in _TOKEN_SPLIT_RE.split(name) if len(tok) >= 2}


def suggest_upstream_candidates(
    model_id: str,
    upstream_entries: Sequence[Dict[str, Any]],
    *,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """Suggest read-only upstream price key candidates using deterministic rules.

    This helper is strictly advisory and never writes or binds mappings.
    """
    raw_mid = str(model_id or "").strip()
    if not raw_mid or limit <= 0:
        return []
    mid_low = raw_mid.lower()
    mid_bare = _strip_channel_and_provider(raw_mid)
    mid_stem = _strip_date_suffix(mid_bare)
    mid_tokens = _model_tokens(mid_stem)

    best_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for entry in upstream_entries:
        if not isinstance(entry, dict):
            continue
        cand_id = str(entry.get("model_id") or "").strip()
        if not cand_id:
            continue
        src = str(entry.get("source_name") or "unknown").strip()
        cand_low = cand_id.lower()
        cand_bare = _strip_channel_and_provider(cand_id)
        cand_stem = _strip_date_suffix(cand_bare)

        score = 0
        reason = ""
        if mid_low == cand_low:
            score, reason = 100, "exact"
        elif mid_bare and mid_bare == cand_bare:
            score, reason = 95, "bare_name_exact"
        elif mid_stem and mid_stem == cand_stem:
            score, reason = 85, "date_stripped_exact"
        elif len(mid_stem) >= 4 and len(cand_stem) >= 4 and (
            (cand_stem.startswith(mid_stem) and (len(cand_stem) == len(mid_stem) or cand_stem[len(mid_stem)] in "-_.:"))
            or (mid_stem.startswith(cand_stem) and (len(mid_stem) == len(cand_stem) or mid_stem[len(cand_stem)] in "-_.:"))
        ):
            score, reason = 70, "family_prefix"
        elif len(mid_tokens) >= 2:
            cand_tokens = _model_tokens(cand_stem)
            if len(cand_tokens) >= 2:
                inter = len(mid_tokens & cand_tokens)
                union = len(mid_tokens | cand_tokens)
                if inter >= 2 and union > 0 and (inter / union) >= 0.5:
                    score, reason = 50, "token_overlap"

        if score <= 0:
            continue
        key = (src, cand_id)
        prev = best_by_key.get(key)
        if prev is None or score > prev["score"]:
            best_by_key[key] = {
                "model_id": cand_id,
                "source_name": src,
                "match_reason": reason,
                "score": score,
                "input_per_1m_usd": entry.get("input_per_1m_usd"),
                "output_per_1m_usd": entry.get("output_per_1m_usd"),
            }

    ranked = sorted(
        best_by_key.values(),
        key=lambda item: (-item["score"], item["model_id"], item["source_name"]),
    )
    return ranked[: max(1, int(limit))]


def _make_price_id(model_id: str, track: str, version: int, source_name: str, fetched_at: str) -> str:
    h = hashlib.sha256(f"{model_id}|{track}|{version}|{source_name}|{fetched_at}".encode("utf-8"))
    return f"pv_{h.hexdigest()[:16]}"


def _make_benchmark_id(
    model_id: str,
    source_name: str,
    benchmark_name: str,
    benchmark_version: str,
    dimension: str,
    agent_harness: Optional[str],
    origin_id: str,
) -> str:
    key = "|".join(
        [
            model_id,
            source_name,
            benchmark_name,
            benchmark_version or "",
            dimension,
            agent_harness or "",
            origin_id,
        ]
    )
    return f"bm_{hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]}"


def fetch_json_url(
    url: str,
    *,
    timeout_seconds: int = DEFAULT_FETCH_TIMEOUT_SECONDS,
    max_bytes: int = MAX_FETCH_BYTES,
) -> Any:
    """Fetch JSON over HTTPS with strict timeout and byte limit (no credentials sent)."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Only https:// URLs are permitted for intelligence fetch: {url!r}")
    if not parsed.netloc:
        raise ValueError(f"Invalid URL host: {url!r}")
    req = Request(url, headers={"User-Agent": "cost-aware-router/1.0", "Accept": "application/json"})
    with urlopen(req, timeout=timeout_seconds) as resp:  # nosec B310 (https validated above)
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"Response from {url!r} exceeded max size ({max_bytes} bytes)")
    return json.loads(data.decode("utf-8"))


def fetch_text_url(
    url: str,
    *,
    timeout_seconds: int = DEFAULT_FETCH_TIMEOUT_SECONDS,
    max_bytes: int = MAX_FETCH_BYTES,
) -> str:
    """Fetch plain text/CSV/HTML/JS over HTTPS with strict timeout and byte limit."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Only https:// URLs are permitted for intelligence fetch: {url!r}")
    if not parsed.netloc:
        raise ValueError(f"Invalid URL host: {url!r}")
    req = Request(url, headers={"User-Agent": "cost-aware-router/1.0", "Accept": "text/*,application/json,*/*"})
    with urlopen(req, timeout=timeout_seconds) as resp:  # nosec B310 (https validated above)
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"Response from {url!r} exceeded max size ({max_bytes} bytes)")
    return data.decode("utf-8")


def _label_tokens(value: str) -> Tuple[str, ...]:
    return tuple(sorted(re.findall(r"[a-z]+|\d+", str(value or "").lower())))


def _parse_livebench_model_label(raw: str) -> Tuple[str, Optional[str], Optional[str]]:
    """Split LiveBench model slug into (base_label, reasoning_config, token_budget)."""
    s = str(raw or "").strip()
    if not s:
        return "", None, None
    token_budget: Optional[str] = None
    tb_m = re.search(r"-(\d+k(?:-int)?)(?=-|$)", s, flags=re.IGNORECASE)
    if tb_m:
        token_budget = tb_m.group(1).lower()

    reason_parts: List[str] = []
    if "non-thinking" in s or "nothink" in s:
        reason_parts.append("non-thinking")
    elif "thinking" in s or "reasoning" in s:
        reason_parts.append("thinking")
    toks = s.split("-")
    for i in range(len(toks) - 1):
        pair = f"{toks[i]}-{toks[i + 1]}".lower()
        if pair in ("low-effort", "medium-effort", "high-effort", "max-effort", "xhigh-effort"):
            reason_parts.append(pair)
            break
    if not reason_parts:
        for short_eff in ("xhigh", "high", "medium", "low"):
            if re.search(rf"-{short_eff}(?=-|$)", s):
                reason_parts.append(short_eff)
                break

    # Strip known reasoning/budget suffixes from the right to obtain base model slug.
    base = re.sub(
        r"(?:-(?:thinking|non-thinking|nothink|reasoning|auto|low-effort|medium-effort|high-effort|max-effort|xhigh-effort|xhigh|high|medium|low|\d+k(?:-int)?))+.*$",
        "",
        s,
        flags=re.IGNORECASE,
    )
    # Only strip full calendar dates here; 4-digit build/version tags such as
    # ``deepseek-v4.1-flash-1017`` must be preserved to avoid cross-version binding.
    base = _CALENDAR_DATE_SUFFIX_RE.sub("", base).strip("-_")
    r_cfg = "-".join(reason_parts) if reason_parts else None
    return base, r_cfg, token_budget


def parse_swe_bench_leaderboards(
    payload: Any,
    *,
    source_url: str = SWE_BENCH_LEADERBOARDS_URL,
    boards: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Parse official SWE-bench ``leaderboards.json`` into benchmark evidence.

    Records carry ``model_label`` (external label, not yet bound to a local model ID)
    so callers can apply high-confidence, non-ambiguous local matching.
    """
    boards_list = payload.get("leaderboards") if isinstance(payload, dict) else None
    if not isinstance(boards_list, list):
        raise ValueError("SWE-bench payload must be an object with a 'leaderboards' list")
    wanted_boards = {b.strip() for b in boards} if boards else None
    out: List[Dict[str, Any]] = []
    for board in boards_list:
        if not isinstance(board, dict):
            continue
        lb_name = str(board.get("name") or "").strip()
        if not lb_name or (wanted_boards is not None and lb_name not in wanted_boards):
            continue
        results = board.get("results")
        if not isinstance(results, list):
            continue
        bench_name = f"SWE-bench {lb_name}"[:128]
        for item in results:
            if not isinstance(item, dict):
                continue
            resolved = _opt_float(item.get("resolved"))
            if resolved is None or resolved < 0 or resolved > 100:
                continue
            label = _opt_str(item.get("model_display"), 200) or _opt_str(item.get("model"), 200)
            name = _opt_str(item.get("name"), 256) or ""
            if not label:
                # Fallback: try "Agent + Model" suffix when model_display is absent.
                if " + " in name:
                    label = name.split(" + ")[-1].strip()
            if not label:
                continue
            agent = _opt_str(item.get("agent"), 128)
            date_raw = _opt_str(item.get("date"), 32) or ""
            measured_at = f"{date_raw}T00:00:00Z" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_raw) else (date_raw or None)
            bver = date_raw
            folder = _opt_str(item.get("folder"), 200) or ""
            oid_raw = f"swe_bench|{lb_name}|{bver}|{folder or name}|{label}|{agent or ''}"
            origin_id = (
                oid_raw if len(oid_raw) <= 120
                else "swe:" + hashlib.sha256(oid_raw.encode("utf-8")).hexdigest()[:24]
            )
            checked = bool(item.get("checked"))
            inst_cost = _opt_nonneg_float(item.get("instance_cost"))
            notes_parts = []
            if inst_cost is not None:
                notes_parts.append(f"instance_cost_usd={inst_cost}")
            if checked:
                notes_parts.append("official_checked=true")
            out.append(
                {
                    "model_label": label,
                    "source_name": "swe_bench",
                    "benchmark_name": bench_name,
                    "benchmark_version": bver,
                    "dimension": "bugfix",
                    "score": round(resolved, 4),
                    "score_scale": "0_100",
                    "agent_harness": agent,
                    "origin_id": origin_id,
                    "source_url": source_url,
                    "measured_at": measured_at,
                    "credibility_weight": 1.0 if checked else 0.8,
                    "notes": ", ".join(notes_parts),
                }
            )
    return out


def parse_livebench_release(
    categories: Any,
    table_csv: str,
    *,
    release: str = "",
    gen: str = "v1",
) -> List[Dict[str, Any]]:
    """Parse LiveBench ``categories`` JSON + ``table`` CSV into dimension records."""
    if gen not in ("v1", "v2"):
        raise ValueError("gen must be 'v1' or 'v2'")
    if not isinstance(categories, dict):
        raise ValueError("LiveBench categories payload must be a JSON object")
    if not isinstance(table_csv, str) or not table_csv.strip():
        raise ValueError("LiveBench table CSV must be non-empty text")
    reader = csv.DictReader(io.StringIO(table_csv))
    cols = list(reader.fieldnames or [])
    if not cols:
        raise ValueError("LiveBench CSV has no header")
    model_col = "model" if "model" in cols else cols[0]
    version = release.strip()
    if gen == "v2":
        compact = version.replace("-", "")
        source_url = f"{LIVEBENCH_BASE_URL}/data/{compact}/table.csv" if compact else f"{LIVEBENCH_BASE_URL}/"
    else:
        source_url = (
            f"{LIVEBENCH_BASE_URL}/v1/table_{version.replace('-', '_')}.csv"
            if version
            else f"{LIVEBENCH_BASE_URL}/"
        )

    # Group task columns by mapped dimension so categories sharing a dimension
    # (e.g. Reasoning + Mathematics -> reasoning) average their tasks together.
    dim_cols: Dict[str, List[str]] = {}
    for cat, cat_cols in categories.items():
        dim = LIVEBENCH_CATEGORY_DIMENSIONS.get(str(cat))
        if not dim or not isinstance(cat_cols, list):
            continue
        bucket = dim_cols.setdefault(dim, [])
        for c in cat_cols:
            if isinstance(c, str) and c in cols and c not in bucket:
                bucket.append(c)

    weights = categories.get("_overall_weights") if isinstance(categories.get("_overall_weights"), dict) else None
    out: List[Dict[str, Any]] = []
    for row in reader:
        raw_label = str(row.get(model_col) or "").strip()
        if not raw_label:
            continue
        base_label, r_cfg, t_budget = _parse_livebench_model_label(raw_label)
        if not base_label:
            continue
        dims_avg: Dict[str, float] = {}
        cat_avg: Dict[str, float] = {}
        for cat, cat_cols in categories.items():
            if not isinstance(cat_cols, list):
                continue
            vals = [v for v in (_opt_float(row.get(c)) for c in cat_cols if isinstance(c, str)) if v is not None]
            if vals:
                cat_avg[str(cat)] = round(sum(vals) / len(vals), 4)
        for dim, task_cols in sorted(dim_cols.items()):
            vals = [_opt_float(row.get(c)) for c in task_cols]
            vals_clean = [v for v in vals if v is not None]
            if not vals_clean:
                continue
            score = round(sum(vals_clean) / len(vals_clean), 4)
            dims_avg[dim] = score
            oid = f"livebench|{gen}|{version}|{dim}|{base_label}|{r_cfg or ''}|{t_budget or ''}"
            out.append(
                {
                    "model_label": base_label,
                    "source_name": "livebench",
                    "benchmark_name": f"LiveBench {dim}"[:128],
                    "benchmark_version": version,
                    "dimension": dim,
                    "score": score,
                    "score_scale": "0_100",
                    "agent_harness": None,
                    "reasoning_config": r_cfg,
                    "token_budget": t_budget,
                    "origin_id": oid[:128],
                    "source_url": source_url,
                    "measured_at": f"{version}T00:00:00Z" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", version) else None,
                    "credibility_weight": 0.9,
                    "notes": f"raw_label={raw_label}",
                }
            )
        if dims_avg:
            weighted_parts = [
                (cat_avg[cat], _opt_float(weights.get(cat)))
                for cat in cat_avg
                if weights and (_opt_float(weights.get(cat)) or 0.0) > 0
            ]
            if weights and weighted_parts:
                w_sum = sum(w for _, w in weighted_parts if w is not None)
                overall = round(sum(s * float(w) for s, w in weighted_parts if w is not None) / w_sum, 4)
            else:
                overall = round(sum(dims_avg.values()) / len(dims_avg), 4)
            oid = f"livebench|{gen}|{version}|overall|{base_label}|{r_cfg or ''}|{t_budget or ''}"
            out.append(
                {
                    "model_label": base_label,
                    "source_name": "livebench",
                    "benchmark_name": "LiveBench Overall",
                    "benchmark_version": version,
                    "dimension": "overall",
                    "score": overall,
                    "score_scale": "0_100",
                    "agent_harness": None,
                    "reasoning_config": r_cfg,
                    "token_budget": t_budget,
                    "origin_id": oid[:128],
                    "source_url": source_url,
                    "measured_at": f"{version}T00:00:00Z" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", version) else None,
                    "credibility_weight": 0.9,
                    "notes": (
                        f"raw_label={raw_label}; overall={overall}; "
                        "shared categories averaged per dimension; not_exact_official_reproduction"
                    ),
                }
            )
    return out


def _match_label_to_local_models(
    label: str,
    local_lookup: Dict[str, set],
) -> Tuple[Optional[str], str]:
    """Resolve an external label to a local model ID only on a unique high-confidence match."""
    raw = str(label or "").strip()
    if not raw:
        return None, "unmatched"
    low = raw.lower()
    bare = _strip_channel_and_provider(low)
    stem = _CALENDAR_DATE_SUFFIX_RE.sub("", bare)
    toks = _label_tokens(raw)

    for key in (low, bare):
        if key and key in local_lookup:
            hits = local_lookup[key]
            if len(hits) == 1:
                return next(iter(hits)), "exact_or_bare"
            return None, "ambiguous"
    # Only calendar dates are stripped for fuzzy binding; numeric build suffixes
    # (e.g. -1017 vs -1214) must match exactly via the keys above.
    if stem and stem != bare and stem in local_lookup:
        hits = local_lookup[stem]
        if len(hits) == 1:
            return next(iter(hits)), "date_stripped"
        return None, "ambiguous"
    if len(toks) >= 2:
        tkey = "\x1f".join(toks)
        hits = local_lookup.get(f"tok:{tkey}", set())
        if len(hits) == 1:
            return next(iter(hits)), "token_multiset"
        if len(hits) > 1:
            return None, "ambiguous"
    return None, "unmatched"


def _build_local_label_lookup(
    local_ids: Iterable[str],
    registry_rows: Sequence[Dict[str, Any]],
) -> Dict[str, set]:
    lookup: Dict[str, set] = {}

    def _add(key: str, mid: str) -> None:
        if not key:
            return
        lookup.setdefault(key, set()).add(mid)

    reg_by_id = {str(r["model_id"]): r for r in registry_rows}
    for mid in sorted(set(local_ids)):
        reg = reg_by_id.get(mid) or {}
        aliases = [mid]
        for f in ("upstream_model", "canonical_alias"):
            if reg.get(f):
                aliases.append(str(reg[f]))
        for alias in aliases:
            low = alias.lower()
            bare = _strip_channel_and_provider(low)
            stem = _CALENDAR_DATE_SUFFIX_RE.sub("", bare)
            _add(low, mid)
            _add(bare, mid)
            if stem and stem != bare:
                _add(stem, mid)
            toks = _label_tokens(alias)
            if len(toks) >= 2:
                _add("tok:" + "\x1f".join(toks), mid)
    return lookup


def parse_openrouter_models(payload: Any, *, source_url: str = OPENROUTER_MODELS_URL) -> List[Dict[str, Any]]:
    """Parse OpenRouter ``/api/v1/models`` JSON into normalized reference price records.

    OpenRouter reports prices per token as decimal strings. ``"-1"`` indicates a dynamic
    router sentinel with no fixed price and is skipped. Missing fields remain ``None``.
    """
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ValueError("OpenRouter payload must be an object with a 'data' list")

    now = utc_now_iso()
    out: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = _opt_str(item.get("id"))
        pricing = item.get("pricing")
        if not model_id or not isinstance(pricing, dict):
            continue

        def _per_1m(field: str) -> Optional[float]:
            val = _opt_float(pricing.get(field))
            if val is None or val < 0:
                # "-1" means dynamic/unknown router price — never treat as zero or negative.
                return None
            return round(val * 1_000_000.0, 6)

        in_rate = _per_1m("prompt")
        out_rate = _per_1m("completion")
        # Skip dynamic routers or completely unpriced models where both core rates are missing.
        if in_rate is None and out_rate is None:
            continue
        out.append(
            {
                "model_id": model_id,
                "track": "reference",
                "source_priority": "P4",
                "source_name": "openrouter",
                "source_url": source_url,
                "currency": "USD",
                "input_per_1m_usd": in_rate,
                "output_per_1m_usd": out_rate,
                "cache_read_per_1m_usd": _per_1m("input_cache_read"),
                "cache_write_per_1m_usd": _per_1m("input_cache_write"),
                "reasoning_per_1m_usd": _per_1m("internal_reasoning"),
                "long_context_tiers": [],
                "raw_payload": {
                    "context_length": item.get("context_length"),
                    "raw_prompt_per_token": _opt_str(pricing.get("prompt"), 64),
                    "raw_completion_per_token": _opt_str(pricing.get("completion"), 64),
                },
                "fetched_at": now,
                "effective_at": now,
            }
        )
    return out


def parse_litellm_pricing(payload: Any, *, source_url: str = LITELLM_PRICING_URL) -> List[Dict[str, Any]]:
    """Parse LiteLLM ``model_prices_and_context_window.json`` into reference price records."""
    if not isinstance(payload, dict):
        raise ValueError("LiteLLM payload must be a JSON object keyed by model name")

    now = utc_now_iso()
    out: List[Dict[str, Any]] = []
    for model_id, entry in payload.items():
        if not isinstance(model_id, str) or model_id == "sample_spec" or not isinstance(entry, dict):
            continue

        def _per_1m(field: str) -> Optional[float]:
            val = _opt_float(entry.get(field))
            if val is None or val < 0:
                return None
            return round(val * 1_000_000.0, 6)

        in_rate = _per_1m("input_cost_per_token")
        out_rate = _per_1m("output_cost_per_token")
        if in_rate is None and out_rate is None:
            continue

        tiers: List[Dict[str, Any]] = []
        in_200k = _per_1m("input_cost_per_token_above_200k_tokens")
        out_200k = _per_1m("output_cost_per_token_above_200k_tokens")
        if in_200k is not None or out_200k is not None:
            tiers.append(
                {
                    "threshold_tokens": 200_000,
                    "input_per_1m_usd": in_200k,
                    "output_per_1m_usd": out_200k,
                    "cache_read_per_1m_usd": _per_1m("cache_read_input_token_cost_above_200k_tokens"),
                    "cache_write_per_1m_usd": _per_1m("cache_creation_input_token_cost_above_200k_tokens"),
                }
            )

        out.append(
            {
                "model_id": model_id.strip(),
                "track": "reference",
                "source_priority": "P4",
                "source_name": "litellm",
                "source_url": source_url,
                "currency": "USD",
                "input_per_1m_usd": in_rate,
                "output_per_1m_usd": out_rate,
                "cache_read_per_1m_usd": _per_1m("cache_read_input_token_cost"),
                "cache_write_per_1m_usd": _per_1m("cache_creation_input_token_cost"),
                "reasoning_per_1m_usd": _per_1m("output_cost_per_reasoning_token"),
                "long_context_tiers": tiers,
                "raw_payload": {
                    "litellm_provider": _opt_str(entry.get("litellm_provider"), 64),
                    "max_input_tokens": entry.get("max_input_tokens"),
                    "max_output_tokens": entry.get("max_output_tokens"),
                },
                "fetched_at": now,
                "effective_at": now,
            }
        )
    return out


def parse_provider_pricing(
    payload: Any,
    *,
    source_name: str = "provider_api",
    source_url: Optional[str] = None,
    source_priority: str = "P1",
) -> List[Dict[str, Any]]:
    """Parse a normalized custom provider pricing response (list or ``{models: ...}``)."""
    if source_priority not in EVIDENCE_PRIORITIES:
        raise ValueError(f"Invalid source_priority: {source_priority!r}")
    now = utc_now_iso()
    rows: List[Tuple[str, Dict[str, Any]]] = []
    if isinstance(payload, dict) and isinstance(payload.get("models"), dict):
        rows = [(str(k), v) for k, v in payload["models"].items() if isinstance(v, dict)]
    elif isinstance(payload, dict) and isinstance(payload.get("models"), list):
        rows = [
            (str(v.get("model_id") or v.get("id") or ""), v)
            for v in payload["models"]
            if isinstance(v, dict)
        ]
    elif isinstance(payload, list):
        rows = [
            (str(v.get("model_id") or v.get("id") or ""), v)
            for v in payload
            if isinstance(v, dict)
        ]
    else:
        raise ValueError("Provider pricing payload must be a list or an object with 'models'")

    out: List[Dict[str, Any]] = []
    for mid, entry in rows:
        model_id = mid.strip()
        if not model_id:
            continue
        rec: Dict[str, Any] = {
            "model_id": model_id,
            "track": str(entry.get("track") or "channel").strip(),
            "source_priority": source_priority,
            "source_name": source_name,
            "source_url": source_url,
            "currency": _opt_str(entry.get("currency"), 16) or "USD",
            "fx_rate_cny_per_usd": _opt_nonneg_float(entry.get("fx_rate_cny_per_usd")),
            "long_context_tiers": entry.get("long_context_tiers")
            if isinstance(entry.get("long_context_tiers"), list)
            else [],
            "raw_payload": {
                k: entry[k]
                for k in ("raw_currency", "raw_input_per_1m", "raw_output_per_1m", "raw_cache_read_per_1m", "multiplier", "notes")
                if k in entry
            },
            "fetched_at": now,
            "effective_at": _opt_str(entry.get("effective_at"), 64) or now,
        }
        for f in PRICE_RATE_FIELDS:
            rec[f] = _opt_nonneg_float(entry.get(f))
        out.append(rec)
    return out


def compute_cost_breakdown(
    price_entry: Optional[Dict[str, Any]],
    *,
    input_tokens: Optional[int] = None,
    output_tokens: Optional[int] = None,
    cache_read_tokens: Optional[int] = None,
    cache_write_tokens: Optional[int] = None,
    reasoning_tokens: Optional[int] = None,
) -> Dict[str, Any]:
    """Compute a deterministic USD cost breakdown from a price entry.

    Applies matching long-context tier rates when total prompt context crosses
    ``threshold_tokens``. Never coerces missing rates to ``0``: if any nonzero
    token bucket lacks a configured rate, returns ``total_cost_usd=None`` and
    lists the missing fields.
    """
    if not isinstance(price_entry, dict):
        return {
            "total_cost_usd": None,
            "cost_available": False,
            "missing_rates": ["price_entry"],
            "tier_applied": None,
            "breakdown_usd": {},
        }

    in_tok = max(0, int(input_tokens or 0))
    out_tok = max(0, int(output_tokens or 0))
    cr_tok = max(0, int(cache_read_tokens or 0))
    cw_tok = max(0, int(cache_write_tokens or 0))
    rs_tok = max(0, int(reasoning_tokens or 0))

    effective: Dict[str, Optional[float]] = {f: _opt_nonneg_float(price_entry.get(f)) for f in PRICE_RATE_FIELDS}
    prompt_context_tokens = in_tok + cr_tok + cw_tok
    tier_applied: Optional[int] = None
    tiers = price_entry.get("long_context_tiers") or []
    if isinstance(tiers, list) and prompt_context_tokens > 0:
        matching = [
            t for t in tiers
            if isinstance(t, dict)
            and isinstance(t.get("threshold_tokens"), (int, float))
            and prompt_context_tokens >= int(t["threshold_tokens"])
        ]
        if matching:
            chosen = max(matching, key=lambda t: int(t["threshold_tokens"]))
            tier_applied = int(chosen["threshold_tokens"])
            for f in PRICE_RATE_FIELDS:
                if f in chosen and chosen[f] is not None:
                    val = _opt_nonneg_float(chosen[f])
                    if val is not None:
                        effective[f] = val

    # Reasoning tokens default to output rate only when output rate exists (standard billing).
    if effective["reasoning_per_1m_usd"] is None and effective["output_per_1m_usd"] is not None:
        effective["reasoning_per_1m_usd"] = effective["output_per_1m_usd"]

    missing: List[str] = []
    breakdown: Dict[str, Optional[float]] = {}

    buckets = (
        ("input", in_tok, "input_per_1m_usd"),
        ("output", out_tok, "output_per_1m_usd"),
        ("cache_read", cr_tok, "cache_read_per_1m_usd"),
        ("cache_write", cw_tok, "cache_write_per_1m_usd"),
        ("reasoning", rs_tok, "reasoning_per_1m_usd"),
    )
    total = 0.0
    for name, toks, rate_key in buckets:
        if toks == 0:
            breakdown[name] = 0.0
            continue
        rate = effective.get(rate_key)
        if rate is None:
            missing.append(rate_key)
            breakdown[name] = None
        else:
            cost = round((toks * rate) / 1_000_000.0, 8)
            breakdown[name] = cost
            total += cost

    if missing:
        return {
            "total_cost_usd": None,
            "cost_available": False,
            "missing_rates": missing,
            "tier_applied": tier_applied,
            "breakdown_usd": breakdown,
            "prompt_context_tokens": prompt_context_tokens,
        }
    return {
        "total_cost_usd": round(total, 8),
        "cost_available": True,
        "missing_rates": [],
        "tier_applied": tier_applied,
        "breakdown_usd": breakdown,
        "prompt_context_tokens": prompt_context_tokens,
    }


def diff_price_entries(old: Optional[Dict[str, Any]], new: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Compare two price records field-by-field with absolute and relative deltas."""
    changes: Dict[str, Dict[str, Any]] = {}
    for f in PRICE_RATE_FIELDS:
        ov = _opt_nonneg_float(old.get(f)) if isinstance(old, dict) else None
        nv = _opt_nonneg_float(new.get(f)) if isinstance(new, dict) else None
        if ov == nv:
            continue
        delta = round(nv - ov, 8) if (ov is not None and nv is not None) else None
        pct = round(((nv - ov) / ov) * 100.0, 2) if (ov is not None and nv is not None and ov > 0) else None
        changes[f] = {"old": ov, "new": nv, "delta_usd_per_1m": delta, "pct_change": pct}
    old_tiers = _normalize_tiers(old.get("long_context_tiers")) if isinstance(old, dict) else []
    new_tiers = _normalize_tiers(new.get("long_context_tiers")) if isinstance(new, dict) else []
    if old_tiers != new_tiers:
        changes["long_context_tiers"] = {"old": old_tiers, "new": new_tiers}
    return {
        "has_changes": bool(changes),
        "changes": changes,
        "old_version": old.get("version") if isinstance(old, dict) else None,
        "new_version": new.get("version") if isinstance(new, dict) else None,
        "old_source": old.get("source_name") if isinstance(old, dict) else None,
        "new_source": new.get("source_name") if isinstance(new, dict) else None,
    }


def normalize_benchmark_score(score: float, scale: str) -> Optional[float]:
    """Normalize supported quality score scales onto ``[0, 100]``.

    Returns ``None`` for throughput/latency scales (``tok_per_sec``, ``ms``) that must
    not be blended into quality indices without a separate reference baseline.
    """
    if not math.isfinite(score):
        return None
    if scale == "0_100":
        return max(0.0, min(100.0, float(score)))
    if scale == "0_1":
        return max(0.0, min(100.0, float(score) * 100.0))
    if scale == "elo":
        # Smooth linear mapping of typical arena Elo [1000..1500] -> [0..100]
        return max(0.0, min(100.0, ((float(score) - 1000.0) / 500.0) * 100.0))
    return None


def bayesian_shrinkage_fusion(
    *,
    prior_score: Optional[float],
    local_success_rate: Optional[float],
    local_effective_n: float,
    prior_strength: float = 15.0,
) -> Dict[str, Any]:
    """Smoothly fuse an external benchmark prior (0-100) with local verified outcomes (0-1).

    Uses conjugate Beta/shrinkage weighting:
        w_local = n_eff / (n_eff + prior_strength)
        w_prior = prior_strength / (n_eff + prior_strength)
    No abrupt step jumps at arbitrary sample counts.
    """
    if prior_strength <= 0:
        raise ValueError("prior_strength must be > 0")
    n_eff = max(0.0, float(local_effective_n))
    local_100 = (
        max(0.0, min(100.0, float(local_success_rate) * 100.0))
        if local_success_rate is not None and math.isfinite(local_success_rate)
        else None
    )
    prior_100 = (
        max(0.0, min(100.0, float(prior_score)))
        if prior_score is not None and math.isfinite(prior_score)
        else None
    )

    if prior_100 is not None and local_100 is not None and n_eff > 0:
        w_local = n_eff / (n_eff + prior_strength)
        w_prior = 1.0 - w_local
        fused = (w_prior * prior_100) + (w_local * local_100)
        return {
            "fused_score": round(fused, 2),
            "prior_weight": round(w_prior, 4),
            "local_weight": round(w_local, 4),
            "basis": "fused",
        }
    if local_100 is not None and n_eff > 0:
        return {
            "fused_score": round(local_100, 2),
            "prior_weight": 0.0,
            "local_weight": 1.0,
            "basis": "local_only",
        }
    if prior_100 is not None:
        return {
            "fused_score": round(prior_100, 2),
            "prior_weight": 1.0,
            "local_weight": 0.0,
            "basis": "prior_only",
        }
    return {
        "fused_score": None,
        "prior_weight": 0.0,
        "local_weight": 0.0,
        "basis": "unknown",
    }


def estimate_expected_total_cost(
    *,
    single_call_cost_usd: Optional[float],
    first_pass_success_prob: Optional[float],
    retry_cost_usd: Optional[float] = None,
    escalation_cost_usd: float = 0.0,
    escalation_prob: Optional[float] = None,
    review_cost_usd: float = 0.0,
    rework_cost_usd: float = 0.0,
    rework_prob: Optional[float] = None,
) -> Dict[str, Any]:
    """Estimate expected total completion cost including retries, escalation, review, rework.

    When ``retry_cost_usd`` is omitted and no explicit escalation path is provided,
    uses geometric expected attempts ``single_call_cost_usd / max(p, 0.05)`` so a
    cheap low-reliability model is properly penalized against a pricier reliable model.
    Returns ``expected_total_cost_usd=None`` when ``single_call_cost_usd`` is unknown.
    """
    if single_call_cost_usd is None or not math.isfinite(single_call_cost_usd) or single_call_cost_usd < 0:
        return {
            "expected_total_cost_usd": None,
            "cost_available": False,
            "components_usd": {},
            "effective_success_prob": None,
        }
    if first_pass_success_prob is None or not math.isfinite(first_pass_success_prob):
        p = 0.5
        p_source = "uninformed_default"
    else:
        p = max(0.05, min(0.999, float(first_pass_success_prob)))
        p_source = "provided"

    fail_p = 1.0 - p
    esc_p = fail_p if escalation_prob is None else max(0.0, min(1.0, float(escalation_prob)))
    rew_p = 0.0 if rework_prob is None else max(0.0, min(1.0, float(rework_prob)))

    if retry_cost_usd is None and escalation_cost_usd == 0.0:
        # Geometric series expectation under independent retries: c / p = c + ((1-p)/p)*c
        init_cost = float(single_call_cost_usd)
        exp_retry = (fail_p / p) * float(single_call_cost_usd)
        exp_esc = 0.0
    else:
        init_cost = float(single_call_cost_usd)
        exp_retry = fail_p * max(0.0, float(retry_cost_usd or 0.0))
        exp_esc = esc_p * max(0.0, float(escalation_cost_usd))

    exp_review = max(0.0, float(review_cost_usd))
    exp_rework = rew_p * max(0.0, float(rework_cost_usd))
    total = init_cost + exp_retry + exp_esc + exp_review + exp_rework
    return {
        "expected_total_cost_usd": round(total, 8),
        "cost_available": True,
        "effective_success_prob": round(p, 4),
        "success_prob_source": p_source,
        "components_usd": {
            "initial": round(init_cost, 8),
            "expected_retry": round(exp_retry, 8),
            "expected_escalation": round(exp_esc, 8),
            "review": round(exp_review, 8),
            "expected_rework": round(exp_rework, 8),
        },
    }


def detect_model_drift(
    outcomes: Sequence[bool],
    *,
    window_size: int = 10,
    drop_threshold: float = 0.25,
) -> Dict[str, Any]:
    """Compare recent verified outcome pass rate against historical baseline."""
    if int(window_size) < 1:
        raise ValueError("window_size must be >= 1")
    window_size = int(window_size)
    n = len(outcomes)
    if n < max(4, window_size * 2):
        return {
            "drift_detected": False,
            "sample_count": n,
            "baseline_rate": None,
            "recent_rate": None,
            "drop": None,
            "status": "insufficient_data",
        }
    recent = outcomes[-window_size:]
    baseline = outcomes[:-window_size]
    b_rate = sum(1 for x in baseline if x) / len(baseline)
    r_rate = sum(1 for x in recent if x) / len(recent)
    drop = b_rate - r_rate
    return {
        "drift_detected": drop >= drop_threshold,
        "sample_count": n,
        "baseline_rate": round(b_rate, 4),
        "recent_rate": round(r_rate, 4),
        "drop": round(drop, 4),
        "status": "drift_detected" if drop >= drop_threshold else "stable",
    }


def _normalize_tiers(tiers: Any) -> List[Dict[str, Any]]:
    if not isinstance(tiers, list):
        return []
    norm: List[Dict[str, Any]] = []
    for t in tiers:
        if not isinstance(t, dict):
            continue
        th = _opt_float(t.get("threshold_tokens"))
        item: Dict[str, Any] = {"threshold_tokens": int(th) if th is not None else None}
        for f in PRICE_RATE_FIELDS:
            item[f] = _opt_nonneg_float(t.get(f))
        norm.append(item)
    norm.sort(key=lambda x: (
        x["threshold_tokens"] is None,
        x["threshold_tokens"] or 0,
        json.dumps(x, sort_keys=True, ensure_ascii=False),
    ))
    return norm


def _row_to_price_dict(row: sqlite3.Row) -> Dict[str, Any]:
    tiers = []
    if row["long_context_tiers_json"]:
        try:
            tiers = json.loads(row["long_context_tiers_json"])
        except json.JSONDecodeError:
            tiers = []
    raw_payload = {}
    if row["raw_payload_json"]:
        try:
            raw_payload = json.loads(row["raw_payload_json"])
        except json.JSONDecodeError:
            raw_payload = {}
    flags = []
    if row["anomaly_flags_json"]:
        try:
            flags = json.loads(row["anomaly_flags_json"])
        except json.JSONDecodeError:
            flags = []
    return {
        "price_id": row["price_id"],
        "model_id": row["model_id"],
        "track": row["track"],
        "version": int(row["version"]),
        "source_priority": row["source_priority"],
        "source_name": row["source_name"],
        "source_url": row["source_url"],
        "currency": row["currency"],
        "fx_rate_cny_per_usd": row["fx_rate_cny_per_usd"],
        "input_per_1m_usd": row["input_per_1m_usd"],
        "output_per_1m_usd": row["output_per_1m_usd"],
        "cache_read_per_1m_usd": row["cache_read_per_1m_usd"],
        "cache_write_per_1m_usd": row["cache_write_per_1m_usd"],
        "reasoning_per_1m_usd": row["reasoning_per_1m_usd"],
        "long_context_tiers": tiers,
        "raw_payload": raw_payload,
        "fetched_at": row["fetched_at"],
        "last_verified_at": row["fetched_at"],
        "effective_at": row["effective_at"],
        "expires_at": row["expires_at"],
        "is_locked": bool(row["is_locked"]),
        "status": row["status"],
        "anomaly_flags": flags,
        "prev_price_id": row["prev_price_id"],
    }


def merge_policy_only_pricing(
    policy: Dict[str, Any],
    resolved_map: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """Overlay resolved effective prices for routing without mutating policy or pricing.version.

    Existing policy pricing entries are never downgraded to reference prices.
    """
    out = copy.deepcopy(policy) if isinstance(policy, dict) else {}
    pricing_out = out.setdefault("pricing", {})
    if not isinstance(pricing_out, dict):
        pricing_out = {}
        out["pricing"] = pricing_out
    models_out = pricing_out.get("models")
    if not isinstance(models_out, dict):
        models_out = {}
        pricing_out["models"] = models_out

    for mid, res in (resolved_map or {}).items():
        if not isinstance(res, dict):
            continue
        eff = res.get("effective")
        if not isinstance(eff, dict):
            continue
        if eff.get("input_per_1m_usd") is None or eff.get("output_per_1m_usd") is None:
            continue
        origin = str(res.get("price_origin") or "unknown")
        if mid in models_out and origin == "reference":
            continue
        merged = dict(models_out.get(mid)) if isinstance(models_out.get(mid), dict) else {}
        for f in PRICE_RATE_FIELDS:
            if eff.get(f) is not None:
                merged[f] = eff.get(f)
        merged["source"] = eff.get("source_name") or eff.get("source") or "model_intelligence"
        merged["price_origin"] = origin
        merged["is_stale"] = bool(res.get("is_stale", False))
        merged["version"] = eff.get("version")
        models_out[mid] = merged
    return out


class IntelligenceStore:
    """SQLite-backed Model Intelligence store operating on a CAR Ledger connection."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def _table_exists(self, name: str) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone()
            is not None
        )

    def tables_status(self) -> Dict[str, bool]:
        return {
            "model_registry": self._table_exists("model_registry"),
            "model_price_versions": self._table_exists("model_price_versions"),
            "model_benchmark_records": self._table_exists("model_benchmark_records"),
        }

    def ensure_tables(self, *, policy: Optional[Dict[str, Any]] = None) -> None:
        # Execute statements individually instead of executescript() so an enclosing
        # SQLite transaction is never implicitly committed.
        for stmt in INTELLIGENCE_SCHEMA_SQL.split(";"):
            sql = stmt.strip()
            if sql:
                self._conn.execute(sql)
        migrate_intelligence_columns(self._conn)
        self.backfill_model_kinds(policy=policy)

    def _has_model_kind(self) -> bool:
        return self._table_exists("model_registry") and _column_exists(
            self._conn, "model_registry", "model_kind"
        )

    def _collect_local_model_signals(self, policy: Optional[Dict[str, Any]] = None) -> set:
        """Collect model IDs that have strong local usage/ownership signals (read-only)."""
        local_ids: set = set()
        if self._table_exists("model_registry"):
            local_srcs_sql = ",".join("?" for _ in LOCAL_DISCOVERY_SOURCES)
            for r in self._conn.execute(
                f"SELECT model_id FROM model_registry WHERE discovered_from IN ({local_srcs_sql})",
                tuple(LOCAL_DISCOVERY_SOURCES),
            ).fetchall():
                local_ids.add(str(r[0]))
        if self._table_exists("model_price_versions"):
            for r in self._conn.execute(
                "SELECT DISTINCT model_id FROM model_price_versions WHERE track = 'channel'"
            ).fetchall():
                local_ids.add(str(r[0]))
        if self._table_exists("calls"):
            for r in self._conn.execute(
                "SELECT DISTINCT model_id FROM calls WHERE model_id IS NOT NULL"
            ).fetchall():
                mid = str(r[0]).strip()
                if mid and mid != "unknown":
                    local_ids.add(mid)

        policies: List[Dict[str, Any]] = []
        if isinstance(policy, dict):
            policies.append(policy)
        if self._table_exists("policy_versions"):
            try:
                for r in self._conn.execute(
                    "SELECT policy_json FROM policy_versions WHERE status = 'active'"
                ).fetchall():
                    raw_pj = r["policy_json"] if isinstance(r, sqlite3.Row) else r[0]
                    try:
                        pj = json.loads(raw_pj)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if isinstance(pj, dict):
                        policies.append(pj)
            except sqlite3.Error:
                pass
        for pol in policies:
            pr = pol.get("pricing") if isinstance(pol.get("pricing"), dict) else {}
            pm = pr.get("models")
            if isinstance(pm, dict):
                for mid in pm.keys():
                    if str(mid).strip():
                        local_ids.add(str(mid).strip())
            tun = pol.get("tunable") if isinstance(pol.get("tunable"), dict) else {}
            mt = tun.get("model_tiers")
            for members in mt.values() if isinstance(mt, dict) else []:
                if isinstance(members, list):
                    for mid in members:
                        if str(mid).strip():
                            local_ids.add(str(mid).strip())
            rd = tun.get("role_denylist")
            if isinstance(rd, dict):
                for mid in rd.keys():
                    if str(mid).strip():
                        local_ids.add(str(mid).strip())
        return local_ids

    def _effective_kind_for_row(self, row: Any, local_ids: set) -> str:
        """Compute effective model_kind for a registry row without writing to SQLite.

        Rows discovered purely from upstream price/benchmark sources with no local
        signals and no human-confirmed mapping are treated as ``reference_only``
        even before a write migration persists ``model_kind``.
        """
        d = dict(row)
        raw_kind = d.get("model_kind")
        stored = raw_kind if isinstance(raw_kind, str) and raw_kind in MODEL_KINDS else "local"
        if d.get("discovered_from") in REFERENCE_ONLY_DISCOVERY_SOURCES:
            if d.get("upstream_model") or d.get("canonical_alias"):
                return "local"
            if str(d["model_id"]) in local_ids:
                return "local"
            return "reference_only"
        return stored

    def backfill_model_kinds(self, *, policy: Optional[Dict[str, Any]] = None) -> int:
        """Persist ``model_kind`` using conservative local vs reference signals (write only)."""
        if not self._has_model_kind():
            return 0
        local_ids = self._collect_local_model_signals(policy)
        rows = self._conn.execute(
            "SELECT model_id, discovered_from, upstream_model, canonical_alias, model_kind FROM model_registry"
        ).fetchall()
        to_local: List[str] = []
        to_ref: List[str] = []
        for row in rows:
            cur_kind = row["model_kind"] if row["model_kind"] in MODEL_KINDS else "local"
            eff_kind = self._effective_kind_for_row(row, local_ids)
            if eff_kind == cur_kind:
                continue
            if eff_kind == "local":
                to_local.append(str(row["model_id"]))
            else:
                to_ref.append(str(row["model_id"]))
        changed = 0
        for kind, ids in (("local", to_local), ("reference_only", to_ref)):
            if ids:
                placeholders = ",".join("?" for _ in ids)
                cur = self._conn.execute(
                    f"UPDATE model_registry SET model_kind = ? WHERE model_id IN ({placeholders})",
                    (kind, *sorted(ids)),
                )
                changed += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        return changed

    # ------------------------------------------------------------------
    # P0: Model Registry & Auto-Discovery
    # ------------------------------------------------------------------

    def register_model(
        self,
        model_id: str,
        *,
        discovered_from: str = "manual",
        provider: Optional[str] = None,
        upstream_model: Optional[str] = None,
        canonical_alias: Optional[str] = None,
        status: Optional[str] = None,
        notes: str = "",
        model_kind: Optional[str] = None,
    ) -> Dict[str, Any]:
        mid = str(model_id or "").strip()
        if not mid:
            raise ValueError("model_id is required")
        if status is not None and status not in MODEL_STATUSES:
            raise ValueError(f"status must be one of {MODEL_STATUSES}")
        if model_kind is not None and model_kind not in MODEL_KINDS:
            raise ValueError(f"model_kind must be one of {MODEL_KINDS}")
        inferred_prov, _ = _split_provider_model(mid)
        prov = _opt_str(provider, 64) or inferred_prov
        now = utc_now_iso()
        self.ensure_tables()
        has_kind = self._has_model_kind()
        existing = self._conn.execute(
            "SELECT * FROM model_registry WHERE model_id = ?", (mid,)
        ).fetchone()
        if existing is None:
            eff_status = status or "discovered"
            eff_kind = model_kind or (
                "reference_only" if discovered_from in REFERENCE_ONLY_DISCOVERY_SOURCES else "local"
            )
            if has_kind:
                self._conn.execute(
                    """
                    INSERT INTO model_registry (
                        model_id, provider, upstream_model, canonical_alias, model_kind,
                        status, discovered_from, first_seen_at, last_seen_at, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mid,
                        prov,
                        _opt_str(upstream_model),
                        _opt_str(canonical_alias),
                        eff_kind,
                        eff_status,
                        discovered_from,
                        now,
                        now,
                        str(notes or "")[:500],
                    ),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO model_registry (
                        model_id, provider, upstream_model, canonical_alias,
                        status, discovered_from, first_seen_at, last_seen_at, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mid,
                        prov,
                        _opt_str(upstream_model),
                        _opt_str(canonical_alias),
                        eff_status,
                        discovered_from,
                        now,
                        now,
                        str(notes or "")[:500],
                    ),
                )
            created = True
        else:
            eff_prov = _opt_str(provider, 64) or (
                prov if existing["provider"] == "unknown" else existing["provider"]
            )
            eff_up = _opt_str(upstream_model) if upstream_model is not None else existing["upstream_model"]
            eff_alias = _opt_str(canonical_alias) if canonical_alias is not None else existing["canonical_alias"]
            eff_status = status if status is not None else existing["status"]
            eff_notes = str(notes)[:500] if notes else existing["notes"]
            prev_kind = existing["model_kind"] if has_kind else "local"
            if model_kind is not None:
                eff_kind = model_kind
            elif discovered_from in LOCAL_DISCOVERY_SOURCES:
                eff_kind = "local"
            else:
                eff_kind = prev_kind or "local"
            if has_kind:
                self._conn.execute(
                    """
                    UPDATE model_registry
                    SET provider = ?, upstream_model = ?, canonical_alias = ?, model_kind = ?,
                        status = ?, last_seen_at = ?, notes = ?
                    WHERE model_id = ?
                    """,
                    (eff_prov, eff_up, eff_alias, eff_kind, eff_status, now, eff_notes, mid),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE model_registry
                    SET provider = ?, upstream_model = ?, canonical_alias = ?,
                        status = ?, last_seen_at = ?, notes = ?
                    WHERE model_id = ?
                    """,
                    (eff_prov, eff_up, eff_alias, eff_status, now, eff_notes, mid),
                )
            created = False
        row = self._conn.execute("SELECT * FROM model_registry WHERE model_id = ?", (mid,)).fetchone()
        out = {"created": created, **dict(row)}
        out.setdefault("model_kind", "local")
        return out

    def _model_kind_map(self) -> Dict[str, str]:
        if not self._table_exists("model_registry"):
            return {}
        local_ids = self._collect_local_model_signals()
        rows = self._conn.execute(
            "SELECT model_id, discovered_from, upstream_model, canonical_alias"
            + (", model_kind" if self._has_model_kind() else "")
            + " FROM model_registry"
        ).fetchall()
        return {str(r["model_id"]): self._effective_kind_for_row(r, local_ids) for r in rows}

    def set_model_mapping(
        self,
        model_id: str,
        *,
        upstream_model: Optional[str] = None,
        canonical_alias: Optional[str] = None,
        provider: Optional[str] = None,
        notes: str = "",
    ) -> Dict[str, Any]:
        """Explicitly set or clear human-confirmed upstream/alias mapping for a model.

        Pass ``None`` to preserve an existing field value, or ``""`` to clear it.
        """
        from .ledger import assert_no_secret_in_value

        for field_name, val in (
            ("model_id", model_id),
            ("upstream_model", upstream_model),
            ("canonical_alias", canonical_alias),
            ("provider", provider),
            ("notes", notes),
        ):
            if val is not None:
                assert_no_secret_in_value(val, field_name)
        return self.register_model(
            model_id,
            discovered_from="manual",
            upstream_model=upstream_model,
            canonical_alias=canonical_alias,
            provider=provider,
            notes=notes,
            model_kind="local",
        )

    def list_models(self) -> List[Dict[str, Any]]:
        if not self._table_exists("model_registry"):
            return []
        local_ids = self._collect_local_model_signals()
        rows = self._conn.execute("SELECT * FROM model_registry ORDER BY model_id ASC").fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["model_kind"] = self._effective_kind_for_row(d, local_ids)
            out.append(d)
        return out

    def discover_models(self, *, policy: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Discover models across active policy, ledger calls, and imported Zed telemetry."""
        self.ensure_tables()
        seen: Dict[str, Tuple[str, Optional[str]]] = {}

        if isinstance(policy, dict):
            pricing_models = (policy.get("pricing") or {}).get("models") or {}
            if isinstance(pricing_models, dict):
                for mid in pricing_models:
                    if str(mid).strip():
                        seen.setdefault(str(mid).strip(), ("policy_pricing", None))
            tunable = policy.get("tunable") or {}
            tiers = tunable.get("model_tiers") or {}
            if isinstance(tiers, dict):
                for members in tiers.values():
                    if isinstance(members, list):
                        for mid in members:
                            if str(mid).strip():
                                seen.setdefault(str(mid).strip(), ("policy_tiers", None))
            denylist = tunable.get("role_denylist") or {}
            if isinstance(denylist, dict):
                for mid in denylist:
                    if str(mid).strip():
                        seen.setdefault(str(mid).strip(), ("policy_tiers", None))

        if self._table_exists("calls"):
            for r in self._conn.execute("SELECT DISTINCT model_id FROM calls").fetchall():
                mid = str(r["model_id"] or "").strip()
                if mid and mid != "unknown":
                    seen.setdefault(mid, ("ledger_calls", None))

        if self._table_exists("host_telemetry_events"):
            # Only trust canonical provider/model identifiers emitted by Zed turns,
            # so non-canonical labels (e.g. openai/kimi-k3.1-pro) are not misregistered.
            for r in self._conn.execute(
                "SELECT DISTINCT canonical_model_id FROM host_telemetry_events "
                "WHERE canonical_model_id IS NOT NULL AND canonical_model_id != ''"
            ).fetchall():
                mid = str(r[0]).strip()
                if mid:
                    seen.setdefault(mid, ("zed_telemetry", None))

        newly_discovered: List[str] = []
        updated_existing: List[str] = []
        pricing_set = set(
            ((policy.get("pricing") or {}).get("models") or {}).keys()
            if isinstance(policy, dict)
            else ()
        )
        self.backfill_model_kinds(policy=policy)
        pre_existing = {m["model_id"] for m in self.list_models()}
        newly_discovered: List[str] = []
        updated_existing: List[str] = []
        unpriced: List[str] = []
        missing_channel_price: List[str] = []
        channel_priced: List[str] = []
        reference_priced: List[str] = []
        for mid, (src, prov) in sorted(seen.items()):
            eff = self.resolve_effective_price(mid)
            has_channel = mid in pricing_set or eff["channel"] is not None
            self.register_model(
                mid,
                discovered_from=src,
                provider=prov,
                status="active" if has_channel else "discovered",
                model_kind="local",
            )
            if mid in pre_existing:
                updated_existing.append(mid)
            else:
                newly_discovered.append(mid)
            if has_channel:
                channel_priced.append(mid)
            if eff["reference"] is not None:
                reference_priced.append(mid)
            if not has_channel and eff["reference"] is None:
                unpriced.append(mid)
            if not has_channel:
                missing_channel_price.append(mid)
        return {
            "total_seen": len(seen),
            "newly_discovered_count": len(newly_discovered),
            "newly_discovered": newly_discovered,
            "updated_existing_count": len(updated_existing),
            "updated_existing": updated_existing,
            "unpriced_models": unpriced,
            "missing_channel_price_models": missing_channel_price,
            "missing_channel_price_count": len(missing_channel_price),
            "channel_priced_models": len(channel_priced),
            "reference_priced_models": len(reference_priced),
            "channel_priced_model_ids": channel_priced,
            "reference_priced_model_ids": reference_priced,
        }

    # ------------------------------------------------------------------
    # P0: Dual-Track Versioned Pricing with Anomaly/Conflict/Lock Guards
    # ------------------------------------------------------------------

    def get_active_price(self, model_id: str, track: str) -> Optional[Dict[str, Any]]:
        if not self._table_exists("model_price_versions"):
            return None
        row = self._conn.execute(
            "SELECT * FROM model_price_versions "
            "WHERE model_id = ? AND track = ? AND status = 'active' "
            "ORDER BY version DESC LIMIT 1",
            (model_id, track),
        ).fetchone()
        return _row_to_price_dict(row) if row is not None else None

    def _next_price_version(self, model_id: str, track: str) -> int:
        row = self._conn.execute(
            "SELECT MAX(version) FROM model_price_versions WHERE model_id = ? AND track = ?",
            (model_id, track),
        ).fetchone()
        return int(row[0] or 0) + 1

    def record_price_version(
        self,
        *,
        model_id: str,
        track: str,
        source_priority: str,
        source_name: str,
        input_per_1m_usd: Optional[float] = None,
        output_per_1m_usd: Optional[float] = None,
        cache_read_per_1m_usd: Optional[float] = None,
        cache_write_per_1m_usd: Optional[float] = None,
        reasoning_per_1m_usd: Optional[float] = None,
        long_context_tiers: Optional[Sequence[Dict[str, Any]]] = None,
        raw_payload: Optional[Dict[str, Any]] = None,
        currency: str = "USD",
        fx_rate_cny_per_usd: Optional[float] = None,
        source_url: Optional[str] = None,
        effective_at: Optional[str] = None,
        ttl_hours: Optional[int] = DEFAULT_PRICE_TTL_HOURS,
        is_locked: bool = False,
        force: bool = False,
        policy_authoritative: bool = False,
        jump_ratio_high: float = 3.0,
        jump_ratio_low: float = 0.2,
    ) -> Dict[str, Any]:
        """Append a versioned price record with lock, jump, sudden-zero, and conflict guards."""
        mid = str(model_id or "").strip()
        if not mid:
            raise ValueError("model_id is required")
        if track not in PRICE_TRACKS:
            raise ValueError(f"track must be one of {PRICE_TRACKS}")
        if source_priority not in EVIDENCE_PRIORITIES:
            raise ValueError(f"source_priority must be one of {EVIDENCE_PRIORITIES}")
        src_name = str(source_name or "").strip()
        if not src_name:
            raise ValueError("source_name is required")

        rates = {
            "input_per_1m_usd": _opt_nonneg_float(input_per_1m_usd),
            "output_per_1m_usd": _opt_nonneg_float(output_per_1m_usd),
            "cache_read_per_1m_usd": _opt_nonneg_float(cache_read_per_1m_usd),
            "cache_write_per_1m_usd": _opt_nonneg_float(cache_write_per_1m_usd),
            "reasoning_per_1m_usd": _opt_nonneg_float(reasoning_per_1m_usd),
        }
        tiers_list = list(long_context_tiers or ())
        raw_dict = dict(raw_payload or {})
        from .ledger import assert_no_secret_in_value
        assert_no_secret_in_value({"raw": raw_dict, "source_url": source_url}, "model_price_versions")

        self.ensure_tables()
        current = self.get_active_price(mid, track)
        now = utc_now_iso()
        now_dt = _parse_iso(now) or datetime.now(timezone.utc)
        eff_at = _opt_str(effective_at, 64) or now
        exp_at = (
            None
            if (is_locked or ttl_hours is None or ttl_hours <= 0)
            else (now_dt + timedelta(hours=int(ttl_hours))).isoformat().replace("+00:00", "Z")
        )

        same_rates = False
        same_tiers = False
        reverified = False
        # Skip exact duplicate writes from the same source with no lock state change,
        # unless the active record's TTL has already expired (append-only re-verification).
        if current is not None and not force:
            same_rates = all(current.get(f) == rates[f] for f in PRICE_RATE_FIELDS)
            same_tiers = _normalize_tiers(current.get("long_context_tiers")) == _normalize_tiers(tiers_list)
            if same_rates and same_tiers and current["source_name"] == src_name and current["is_locked"] == bool(is_locked):
                exp_dt = _parse_iso(current.get("expires_at"))
                if exp_dt is None or now_dt < exp_dt:
                    return {"action": "unchanged", "record": current, "anomaly_flags": []}
                reverified = True

        anomaly_flags: List[str] = []
        status = "active"
        if current is not None and not force:
            if current["is_locked"] and not policy_authoritative and (
                (not is_locked) or not (same_rates and same_tiers)
            ):
                anomaly_flags.append("locked_conflict")
                status = "pending_review"
            else:
                cur_rank = EVIDENCE_PRIORITY_RANK.get(current["source_priority"], 99)
                new_rank = EVIDENCE_PRIORITY_RANK.get(source_priority, 99)
                # Detect sudden zero or extreme rate jumps on core input/output rates.
                for core in ("input_per_1m_usd", "output_per_1m_usd"):
                    ov = current.get(core)
                    nv = rates[core]
                    if ov is not None and ov > 0 and nv is not None:
                        if nv == 0.0:
                            anomaly_flags.append(f"sudden_zero:{core}")
                        elif nv / ov > jump_ratio_high:
                            anomaly_flags.append(f"jump_high:{core}")
                        elif nv / ov < jump_ratio_low:
                            anomaly_flags.append(f"jump_low:{core}")
                if any(f.startswith(("sudden_zero", "jump_high", "jump_low")) for f in anomaly_flags):
                    status = "quarantined"
                elif new_rank > cur_rank:
                    # Lower-priority source conflicting (>5% delta) with authoritative active price.
                    conflict = False
                    for core in ("input_per_1m_usd", "output_per_1m_usd"):
                        ov = current.get(core)
                        nv = rates[core]
                        if ov is not None and nv is not None and ov > 0:
                            if abs(nv - ov) / ov > 0.05:
                                conflict = True
                    if conflict:
                        anomaly_flags.append("source_conflict")
                        status = "pending_review"

        version = self._next_price_version(mid, track)
        price_id = _make_price_id(mid, track, version, src_name, now)
        prev_id = current["price_id"] if current is not None else None

        if status == "active" and current is not None:
            self._conn.execute(
                "UPDATE model_price_versions SET status = 'superseded' WHERE price_id = ?",
                (current["price_id"],),
            )

        self._conn.execute(
            """
            INSERT INTO model_price_versions (
                price_id, model_id, track, version, source_priority, source_name, source_url,
                currency, fx_rate_cny_per_usd,
                input_per_1m_usd, output_per_1m_usd, cache_read_per_1m_usd,
                cache_write_per_1m_usd, reasoning_per_1m_usd,
                long_context_tiers_json, raw_payload_json,
                fetched_at, effective_at, expires_at, is_locked,
                status, anomaly_flags_json, prev_price_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                price_id,
                mid,
                track,
                version,
                source_priority,
                src_name,
                _opt_str(source_url, 500),
                _opt_str(currency, 16) or "USD",
                _opt_nonneg_float(fx_rate_cny_per_usd),
                rates["input_per_1m_usd"],
                rates["output_per_1m_usd"],
                rates["cache_read_per_1m_usd"],
                rates["cache_write_per_1m_usd"],
                rates["reasoning_per_1m_usd"],
                json.dumps(tiers_list, ensure_ascii=False),
                json.dumps(raw_dict, ensure_ascii=False),
                now,
                eff_at,
                exp_at,
                1 if is_locked else 0,
                status,
                json.dumps(anomaly_flags, ensure_ascii=False),
                prev_id,
            ),
        )
        # Ensure model exists in registry; never downgrade an existing model_kind.
        if not self._conn.execute("SELECT 1 FROM model_registry WHERE model_id = ?", (mid,)).fetchone():
            default_kind = (
                "local"
                if (track == "channel" or src_name in LOCAL_DISCOVERY_SOURCES)
                else "reference_only"
            )
            self.register_model(
                mid,
                discovered_from=src_name,
                status="active" if track == "channel" else "discovered",
                model_kind=default_kind,
            )

        row = self._conn.execute("SELECT * FROM model_price_versions WHERE price_id = ?", (price_id,)).fetchone()
        action = "reverified" if (status == "active" and reverified) else (
            "activated" if status == "active" else status
        )
        return {
            "action": action,
            "record": _row_to_price_dict(row),
            "anomaly_flags": anomaly_flags,
        }

    def sync_policy_pricing(self, policy: Dict[str, Any], *, lock: bool = True) -> Dict[str, Any]:
        """Seed/sync active policy ``pricing.models`` into ``channel`` track (P2 priority)."""
        pricing = policy.get("pricing") if isinstance(policy, dict) else None
        models = pricing.get("models") if isinstance(pricing, dict) else None
        if not isinstance(models, dict) or not models:
            return {"synced": 0, "activated": 0, "unchanged": 0, "flagged": 0}
        eff_at = _opt_str(pricing.get("updated_at"), 64) or utc_now_iso()
        fx = _opt_nonneg_float(pricing.get("fx_rate_cny_per_usd"))
        activated = unchanged = flagged = 0
        for mid, entry in sorted(models.items()):
            if not isinstance(entry, dict):
                continue
            raw_meta = {
                k: entry[k]
                for k in ("raw_currency", "raw_input_per_1m", "raw_output_per_1m", "raw_cache_read_per_1m", "raw_cache_write_per_1m")
                if k in entry
            }
            if pricing.get("version"):
                raw_meta["policy_pricing_version"] = pricing.get("version")
            res = self.record_price_version(
                model_id=str(mid),
                track="channel",
                source_priority="P2",
                source_name="policy_active",
                input_per_1m_usd=entry.get("input_per_1m_usd"),
                output_per_1m_usd=entry.get("output_per_1m_usd"),
                cache_read_per_1m_usd=entry.get("cache_read_per_1m_usd"),
                cache_write_per_1m_usd=entry.get("cache_write_per_1m_usd"),
                reasoning_per_1m_usd=entry.get("reasoning_per_1m_usd"),
                long_context_tiers=entry.get("long_context_tiers")
                if isinstance(entry.get("long_context_tiers"), list)
                else None,
                raw_payload=raw_meta,
                currency=str(pricing.get("currency") or "USD"),
                fx_rate_cny_per_usd=fx,
                effective_at=eff_at,
                ttl_hours=None if lock else DEFAULT_PRICE_TTL_HOURS,
                is_locked=lock,
                policy_authoritative=True,
            )
            if res["action"] == "activated":
                activated += 1
            elif res["action"] == "unchanged":
                unchanged += 1
            else:
                flagged += 1
        return {
            "synced": len(models),
            "activated": activated,
            "unchanged": unchanged,
            "flagged": flagged,
        }

    def resolve_effective_price(
        self,
        model_id: str,
        policy: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Resolve dual-track pricing with explicit ``price_origin`` precedence.

        Precedence: locked/manual channel > non-policy_active channel (even if stale) >
        policy mirror (unless policy moved on) > current policy entry > reference > unknown.
        """
        mid = str(model_id or "").strip()
        channel = self.get_active_price(mid, "channel")
        reference = self.get_active_price(mid, "reference")
        # Check explicit upstream_model alias for reference pricing lookup only.
        if reference is None and self._table_exists("model_registry"):
            reg = self._conn.execute(
                "SELECT upstream_model, canonical_alias FROM model_registry WHERE model_id = ?", (mid,)
            ).fetchone()
            if reg is not None:
                for target in (reg["upstream_model"], reg["canonical_alias"]):
                    if target:
                        reference = self.get_active_price(str(target), "reference")
                        if reference is not None:
                            break

        bare_fallback_used: Optional[str] = None
        if reference is None and "/" in mid and self._table_exists("model_price_versions"):
            _, bare = _split_provider_model(mid)
            bare_low = bare.lower()
            ref_models = [
                str(r[0])
                for r in self._conn.execute(
                    "SELECT DISTINCT model_id FROM model_price_versions "
                    "WHERE track = 'reference' AND status = 'active'"
                ).fetchall()
            ]
            matches = sorted(
                {
                    cand for cand in ref_models
                    if "/" not in cand and cand.lower() == bare_low
                }
            )
            if len(matches) == 1:
                reference = self.get_active_price(matches[0], "reference")
                if reference is not None:
                    bare_fallback_used = matches[0]

        now = datetime.now(timezone.utc)

        def _is_stale(rec: Optional[Dict[str, Any]]) -> bool:
            if rec is None or not rec.get("expires_at"):
                return False
            dt = _parse_iso(rec["expires_at"])
            return dt is not None and now >= dt

        pol_entry: Optional[Dict[str, Any]] = None
        if isinstance(policy, dict):
            cand_entry = ((policy.get("pricing") or {}).get("models") or {}).get(mid)
            if (
                isinstance(cand_entry, dict)
                and cand_entry.get("input_per_1m_usd") is not None
                and cand_entry.get("output_per_1m_usd") is not None
            ):
                pol_entry = cand_entry

        def _policy_entry_dict(entry: Dict[str, Any]) -> Dict[str, Any]:
            out = dict(entry)
            out.update({
                "model_id": mid,
                "track": "channel",
                "source_name": entry.get("source") or "policy",
                "is_locked": False,
                "status": "active",
            })
            return out

        warnings: List[str] = []
        channel_is_policy = channel is not None and channel.get("source_name") == "policy_active"
        if (
            channel is not None
            and channel.get("is_locked")
            and not channel_is_policy
        ):
            price_origin = "channel_locked"
            effective = channel
            effective_track = "channel"
            is_stale = _is_stale(channel)
            if is_stale:
                warnings.append("channel_price_stale")
        elif channel is not None and not channel_is_policy:
            price_origin = "channel"
            effective = channel
            effective_track = "channel"
            is_stale = _is_stale(channel)
            if is_stale:
                warnings.append("channel_price_stale")
        elif channel is not None and channel_is_policy:
            mirror_differs = (
                pol_entry is not None
                and (
                    pol_entry.get("input_per_1m_usd") != channel.get("input_per_1m_usd")
                    or pol_entry.get("output_per_1m_usd") != channel.get("output_per_1m_usd")
                )
            )
            if mirror_differs:
                price_origin = "policy"
                effective = _policy_entry_dict(pol_entry)
                effective_track = "channel"
                is_stale = _is_stale(effective)
                if is_stale:
                    warnings.append("policy_price_stale")
            else:
                price_origin = "policy_mirror"
                effective = channel
                effective_track = "channel"
                is_stale = _is_stale(channel)
                if is_stale:
                    warnings.append("channel_price_stale")
        elif pol_entry is not None:
            price_origin = "policy"
            effective = _policy_entry_dict(pol_entry)
            effective_track = "channel"
            is_stale = _is_stale(effective)
            if is_stale:
                warnings.append("policy_price_stale")
        elif reference is not None:
            price_origin = "reference"
            effective = reference
            effective_track = "reference"
            is_stale = _is_stale(reference)
            warnings.append("using_reference_price_not_channel")
            if bare_fallback_used is not None:
                warnings.append(f"bare_name_reference_fallback:{bare_fallback_used}")
            if is_stale:
                warnings.append("reference_price_stale")
        else:
            price_origin = "unknown"
            effective = None
            effective_track = "unknown"
            is_stale = False
            warnings.append("price_unknown")

        if self._table_exists("model_price_versions"):
            cur_ver = int(channel.get("version") or 0) if channel is not None else 0
            pending_newer = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM model_price_versions "
                    "WHERE model_id = ? AND track = 'channel' "
                    "AND status IN ('pending_review', 'quarantined') AND version > ?",
                    (mid, cur_ver),
                ).fetchone()[0]
            )
            if pending_newer > 0:
                warnings.append("newer_channel_price_pending_review")

        return {
            "model_id": mid,
            "effective_track": effective_track,
            "price_origin": price_origin,
            "is_unknown": effective is None,
            "is_stale": is_stale,
            "effective": effective,
            "channel": channel,
            "reference": reference,
            "warnings": warnings,
        }

    def resolve_route_pricing(
        self,
        model_ids: Sequence[str],
        policy: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Resolve pricing for a route's candidate models (pure SELECT, no table creation)."""
        return {
            str(mid): self.resolve_effective_price(str(mid), policy=policy)
            for mid in dict.fromkeys(model_ids)
        }

    def list_price_history(
        self,
        *,
        model_id: Optional[str] = None,
        track: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        if not self._table_exists("model_price_versions"):
            return []
        clauses: List[str] = []
        params: List[Any] = []
        if model_id:
            clauses.append("model_id = ?")
            params.append(model_id)
        if track:
            if track not in PRICE_TRACKS:
                raise ValueError(f"track must be one of {PRICE_TRACKS}")
            clauses.append("track = ?")
            params.append(track)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(500, int(limit))))
        rows = self._conn.execute(
            f"SELECT * FROM model_price_versions {where} ORDER BY model_id ASC, track ASC, version DESC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [_row_to_price_dict(r) for r in rows]

    def diff_prices(
        self,
        *,
        model_id: str,
        track: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Diff latest two versions on a track, or diff active ``channel`` vs ``reference``."""
        if track is None:
            eff = self.resolve_effective_price(model_id)
            ch = eff["channel"]
            ref = eff["reference"]
            out: Dict[str, Any] = {
                "mode": "channel_vs_reference",
                "model_id": model_id,
                **diff_price_entries(ref, ch),
            }
            if ref is not None and ref.get("model_id") and ref.get("model_id") != model_id:
                out["reference_model_id"] = ref["model_id"]
            return out
        hist = self.list_price_history(model_id=model_id, track=track, limit=2)
        if not hist:
            return {"mode": "version_diff", "model_id": model_id, "track": track, "has_changes": False, "changes": {}}
        new = hist[0]
        old = hist[1] if len(hist) > 1 else None
        return {"mode": "version_diff", "model_id": model_id, "track": track, **diff_price_entries(old, new)}

    def rollback_price_version(self, *, model_id: str, track: str, target_version: int) -> Dict[str, Any]:
        """Append a new active version restoring the exact rates from ``target_version``."""
        if track not in PRICE_TRACKS:
            raise ValueError(f"track must be one of {PRICE_TRACKS}")
        if not self._table_exists("model_price_versions"):
            raise ValueError(f"No price history found for {model_id} ({track})")
        row = self._conn.execute(
            "SELECT * FROM model_price_versions WHERE model_id = ? AND track = ? AND version = ?",
            (model_id, track, int(target_version)),
        ).fetchone()
        if row is None:
            raise ValueError(f"Price version {target_version} not found for {model_id} ({track})")
        snap = _row_to_price_dict(row)
        raw = dict(snap.get("raw_payload") or {})
        raw["rollback_from_version"] = int(target_version)
        res = self.record_price_version(
            model_id=model_id,
            track=track,
            source_priority=snap["source_priority"],
            source_name=f"rollback:{snap['source_name']}",
            input_per_1m_usd=snap["input_per_1m_usd"],
            output_per_1m_usd=snap["output_per_1m_usd"],
            cache_read_per_1m_usd=snap["cache_read_per_1m_usd"],
            cache_write_per_1m_usd=snap["cache_write_per_1m_usd"],
            reasoning_per_1m_usd=snap["reasoning_per_1m_usd"],
            long_context_tiers=snap["long_context_tiers"],
            raw_payload=raw,
            currency=snap["currency"],
            fx_rate_cny_per_usd=snap["fx_rate_cny_per_usd"],
            source_url=snap["source_url"],
            is_locked=snap["is_locked"],
            force=True,
        )
        return res

    def approve_price_version(self, *, model_id: str, track: str, version: int) -> Dict[str, Any]:
        """Activate a pending_review/quarantined price version in-place (caller owns transaction).

        Anomaly flags are retained on the approved record for auditability.
        """
        if track not in PRICE_TRACKS:
            raise ValueError(f"track must be one of {PRICE_TRACKS}")
        if not self._table_exists("model_price_versions"):
            raise ValueError("model_price_versions table does not exist")
        row = self._conn.execute(
            "SELECT * FROM model_price_versions WHERE model_id = ? AND track = ? AND version = ?",
            (str(model_id), track, int(version)),
        ).fetchone()
        if row is None:
            raise ValueError(f"Price version {version} not found for {model_id} ({track})")
        if row["status"] == "active":
            return {
                "action": "unchanged",
                "record": _row_to_price_dict(row),
                "previous_active_version": int(version),
            }

        active_row = self._conn.execute(
            "SELECT * FROM model_price_versions WHERE model_id = ? AND track = ? AND status = 'active' "
            "ORDER BY version DESC LIMIT 1",
            (str(model_id), track),
        ).fetchone()
        previous_active_version: Optional[int] = None
        if active_row is not None:
            previous_active_version = int(active_row["version"])
            self._conn.execute(
                "UPDATE model_price_versions SET status = 'superseded' "
                "WHERE model_id = ? AND track = ? AND status = 'active'",
                (str(model_id), track),
            )

        now_dt = datetime.now(timezone.utc)
        if not row["is_locked"]:
            exp_dt = _parse_iso(row["expires_at"]) if row["expires_at"] else None
            if exp_dt is None or now_dt >= exp_dt:
                new_exp = (now_dt + timedelta(hours=DEFAULT_PRICE_TTL_HOURS)).isoformat().replace("+00:00", "Z")
                self._conn.execute(
                    "UPDATE model_price_versions SET expires_at = ? WHERE price_id = ?",
                    (new_exp, row["price_id"]),
                )
        self._conn.execute(
            "UPDATE model_price_versions SET status = 'active' WHERE price_id = ?",
            (row["price_id"],),
        )
        updated = self._conn.execute(
            "SELECT * FROM model_price_versions WHERE price_id = ?",
            (row["price_id"],),
        ).fetchone()
        return {
            "action": "activated",
            "record": _row_to_price_dict(updated),
            "previous_active_version": previous_active_version,
        }

    def _collect_known_price_keys(self, policy: Optional[Dict[str, Any]] = None) -> Tuple[set, set, set]:
        """Return ``(known_keys, local_ids, local_bare_names)`` shared by dry-run and write runs."""
        known: set = set()
        local_ids: set = set()
        local_bare: set = set()
        for m in self.list_models():
            if m.get("model_kind") == "reference_only":
                continue
            mid = str(m["model_id"])
            local_ids.add(mid)
            _, bare = _split_provider_model(mid)
            if bare:
                local_bare.add(bare.lower())
            known.add(mid)
            if bare:
                known.add(bare)
            for f in ("upstream_model", "canonical_alias"):
                v = m.get(f)
                if v:
                    known.add(str(v))
                    _, vb = _split_provider_model(str(v))
                    if vb:
                        known.add(vb)
        if isinstance(policy, dict):
            p_models = (policy.get("pricing") or {}).get("models")
            if isinstance(p_models, dict):
                for mid in p_models.keys():
                    s = str(mid).strip()
                    if not s:
                        continue
                    known.add(s)
                    local_ids.add(s)
                    _, up = _split_provider_model(s)
                    if up:
                        known.add(up)
                        local_bare.add(up.lower())
            tun = policy.get("tunable") or {}
            tiers = tun.get("model_tiers") or {}
            if isinstance(tiers, dict):
                for members in tiers.values():
                    if isinstance(members, list):
                        for mid in members:
                            s = str(mid).strip()
                            if s:
                                known.add(s)
                                local_ids.add(s)
                                local_bare.add(_split_provider_model(s)[1].lower())
        return known, local_ids, local_bare

    def _has_stale_pricing(self, policy: Optional[Dict[str, Any]] = None) -> bool:
        """True if any unlocked active price is expired, or no reference price exists yet."""
        now = datetime.now(timezone.utc)
        if not self._table_exists("model_price_versions"):
            return True
        rows = self._conn.execute(
            "SELECT track, expires_at, is_locked FROM model_price_versions WHERE status = 'active'"
        ).fetchall()
        has_reference = False
        for r in rows:
            track = str(r["track"])
            if track == "reference":
                has_reference = True
            if bool(r["is_locked"]):
                continue
            exp_dt = _parse_iso(r["expires_at"])
            if exp_dt is None or now >= exp_dt:
                return True
        return not has_reference

    def refresh_pricing(
        self,
        *,
        policy: Optional[Dict[str, Any]] = None,
        sources: Sequence[str] = ("openrouter", "litellm"),
        provider_url: Optional[str] = None,
        provider_name: str = "provider_api",
        online: bool = False,
        dry_run: bool = False,
        force: bool = False,
        filter_to_known: bool = True,
        if_stale: bool = False,
        fetcher: Optional[Callable[[str], Any]] = None,
    ) -> Dict[str, Any]:
        """Refresh pricing from policy, optional public sources, and custom provider API."""
        if not dry_run:
            self.ensure_tables()
        fetch = fetcher or fetch_json_url
        summary: Dict[str, Any] = {
            "online": online,
            "dry_run": dry_run,
            "if_stale": bool(if_stale),
            "skipped": False,
            "policy_sync": None,
            "discovered": None,
            "sources": {},
        }
        if if_stale and online and not self._has_stale_pricing(policy):
            summary["skipped"] = True
            summary["reason"] = "prices_fresh"
            return summary

        if isinstance(policy, dict) and not dry_run:
            summary["policy_sync"] = self.sync_policy_pricing(policy)
            summary["discovered"] = self.discover_models(policy=policy)

        known_ids: set = set()
        local_bare: set = set()
        if filter_to_known:
            known_ids, _local_ids, local_bare = self._collect_known_price_keys(policy)

        def _matches_known(r: Dict[str, Any]) -> bool:
            if not filter_to_known:
                return True
            mid = str(r.get("model_id") or "")
            if mid in known_ids:
                return True
            # Only un-prefixed reference keys (no '/') resolve via bare-name fallback;
            # cross-vendor keys require explicit mapping (upstream_model/canonical_alias).
            if r.get("track") == "reference" and "/" not in mid and mid.lower() in local_bare:
                return True
            return False

        def _ingest(name: str, records: List[Dict[str, Any]]) -> Dict[str, Any]:
            matched = [r for r in records if _matches_known(r)]
            counts = {
                "parsed": len(records),
                "matched": len(matched),
                "activated": 0,
                "reverified": 0,
                "unchanged": 0,
                "flagged": 0,
            }
            if dry_run:
                counts["sample_models"] = [r["model_id"] for r in matched[:10]]
                return counts
            for r in matched:
                res = self.record_price_version(
                    model_id=r["model_id"],
                    track=r["track"],
                    source_priority=r["source_priority"],
                    source_name=r["source_name"],
                    source_url=r.get("source_url"),
                    currency=r.get("currency") or "USD",
                    fx_rate_cny_per_usd=r.get("fx_rate_cny_per_usd"),
                    input_per_1m_usd=r.get("input_per_1m_usd"),
                    output_per_1m_usd=r.get("output_per_1m_usd"),
                    cache_read_per_1m_usd=r.get("cache_read_per_1m_usd"),
                    cache_write_per_1m_usd=r.get("cache_write_per_1m_usd"),
                    reasoning_per_1m_usd=r.get("reasoning_per_1m_usd"),
                    long_context_tiers=r.get("long_context_tiers"),
                    raw_payload=r.get("raw_payload"),
                    effective_at=r.get("effective_at"),
                    force=force,
                )
                act = res["action"]
                if act == "activated":
                    counts["activated"] += 1
                elif act == "reverified":
                    counts["reverified"] += 1
                elif act == "unchanged":
                    counts["unchanged"] += 1
                else:
                    counts["flagged"] += 1
            return counts

        if not online:
            summary["note"] = "offline_mode: pass --online to query HTTPS structured price sources"
            return summary

        for src in sources:
            s = src.strip().lower()
            try:
                if s == "openrouter":
                    raw = fetch(OPENROUTER_MODELS_URL)
                    summary["sources"]["openrouter"] = _ingest("openrouter", parse_openrouter_models(raw))
                elif s == "litellm":
                    raw = fetch(LITELLM_PRICING_URL)
                    summary["sources"]["litellm"] = _ingest("litellm", parse_litellm_pricing(raw))
                else:
                    summary["sources"][s] = {"error": f"Unknown pricing source: {s}"}
            except Exception as exc:
                summary["sources"][s] = {"error": f"{type(exc).__name__}: {exc}"}

        if provider_url:
            try:
                raw = fetch(provider_url)
                recs = parse_provider_pricing(raw, source_name=provider_name, source_url=provider_url)
                summary["sources"][provider_name] = _ingest(provider_name, recs)
            except Exception as exc:
                summary["sources"][provider_name] = {"error": f"{type(exc).__name__}: {exc}"}

        return summary

    def preview_upstream_candidates(
        self,
        *,
        policy: Optional[Dict[str, Any]] = None,
        models: Optional[Sequence[str]] = None,
        sources: Sequence[str] = ("openrouter", "litellm"),
        provider_url: Optional[str] = None,
        provider_name: str = "provider_api",
        online: bool = False,
        limit_per_model: int = 5,
        fetcher: Optional[Callable[[str], Any]] = None,
    ) -> Dict[str, Any]:
        """Strictly read-only preview of candidate upstream pricing keys per model.

        Never calls ``ensure_tables()``, never writes mappings, and never mutates the ledger.
        """
        fetch = fetcher or fetch_json_url
        reg_by_id: Dict[str, Dict[str, Any]] = {m["model_id"]: m for m in self.list_models()}

        target_ids: List[str] = []
        seen_ids: set = set()
        if models:
            for m in models:
                mid = str(m or "").strip()
                if mid and mid not in seen_ids:
                    target_ids.append(mid)
                    seen_ids.add(mid)
        else:
            for mid in sorted(reg_by_id.keys()):
                if mid not in seen_ids:
                    target_ids.append(mid)
                    seen_ids.add(mid)
            if isinstance(policy, dict):
                p_models = (policy.get("pricing") or {}).get("models")
                if isinstance(p_models, dict):
                    for mid in sorted(str(k).strip() for k in p_models.keys()):
                        if mid and mid not in seen_ids:
                            target_ids.append(mid)
                            seen_ids.add(mid)

        source_status: Dict[str, Any] = {}
        upstream_entries: List[Dict[str, Any]] = []
        if online:
            for src in sources:
                s = src.strip().lower()
                try:
                    if s == "openrouter":
                        raw = fetch(OPENROUTER_MODELS_URL)
                        recs = parse_openrouter_models(raw)
                        upstream_entries.extend(recs)
                        source_status["openrouter"] = {"parsed": len(recs)}
                    elif s == "litellm":
                        raw = fetch(LITELLM_PRICING_URL)
                        recs = parse_litellm_pricing(raw)
                        upstream_entries.extend(recs)
                        source_status["litellm"] = {"parsed": len(recs)}
                    else:
                        source_status[s] = {"error": f"Unknown pricing source: {s}"}
                except Exception as exc:
                    source_status[s] = {"error": f"{type(exc).__name__}: {exc}"}

            if provider_url:
                try:
                    raw = fetch(provider_url)
                    recs = parse_provider_pricing(raw, source_name=provider_name, source_url=provider_url)
                    upstream_entries.extend(recs)
                    source_status[provider_name] = {"parsed": len(recs)}
                except Exception as exc:
                    source_status[provider_name] = {"error": f"{type(exc).__name__}: {exc}"}

        items: List[Dict[str, Any]] = []
        for mid in target_ids:
            reg = reg_by_id.get(mid) or {}
            eff = self.resolve_effective_price(mid)
            cands = (
                suggest_upstream_candidates(mid, upstream_entries, limit=limit_per_model)
                if online
                else []
            )
            items.append(
                {
                    "model_id": mid,
                    "provider": reg.get("provider") or _split_provider_model(mid)[0],
                    "upstream_model": reg.get("upstream_model"),
                    "canonical_alias": reg.get("canonical_alias"),
                    "has_channel_price": eff["channel"] is not None,
                    "has_reference_price": eff["reference"] is not None,
                    "reference_model_id": (
                        eff["reference"]["model_id"] if eff["reference"] is not None else None
                    ),
                    "candidates": cands,
                }
            )

        out: Dict[str, Any] = {
            "online": online,
            "advisory_only": True,
            "sources": source_status,
            "models": items,
        }
        if not online:
            out["note"] = (
                "offline_mode: pass --online to query HTTPS structured price sources "
                "for read-only candidate preview"
            )
        return out

    # ------------------------------------------------------------------
    # P1: Multi-Source Benchmark Store (Deduplicated & Harness-Isolated)
    # ------------------------------------------------------------------

    def import_benchmarks(self, records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        """Import structured benchmark records with ``origin_id`` deduplication."""
        self.ensure_tables()
        inserted = skipped_dup = superseded = 0
        now = utc_now_iso()
        for raw in records:
            if not isinstance(raw, dict):
                raise ValueError("Each benchmark record must be a JSON object")
            model_id = _opt_str(raw.get("model_id"))
            source_name = _opt_str(raw.get("source_name"), 64)
            benchmark_name = _opt_str(raw.get("benchmark_name"), 128)
            dimension = _opt_str(raw.get("dimension"), 64)
            score = _opt_float(raw.get("score"))
            scale = _opt_str(raw.get("score_scale"), 32) or "0_100"
            if not model_id or not source_name or not benchmark_name or not dimension or score is None:
                raise ValueError(
                    "Benchmark record requires model_id, source_name, benchmark_name, dimension, numeric score"
                )
            if source_name not in BENCHMARK_SOURCES:
                raise ValueError(f"source_name must be one of {BENCHMARK_SOURCES}")
            if dimension not in BENCHMARK_DIMENSIONS:
                raise ValueError(f"dimension must be one of {BENCHMARK_DIMENSIONS}")
            if scale not in SCORE_SCALES:
                raise ValueError(f"score_scale must be one of {SCORE_SCALES}")

            bver = _opt_str(raw.get("benchmark_version"), 64) or ""
            harness = _opt_str(raw.get("agent_harness"), 128)
            r_cfg = _opt_str(raw.get("reasoning_config"), 64)
            t_budget = _opt_str(raw.get("token_budget"), 64)
            origin_id = _opt_str(raw.get("origin_id"), 128) or f"{source_name}:{benchmark_name}:{bver}:{model_id}:{harness or 'default'}"
            source_url = _opt_str(raw.get("source_url"), 500)
            measured_at = _opt_str(raw.get("measured_at"), 64)
            weight = _opt_nonneg_float(raw.get("credibility_weight"))
            eff_weight = weight if (weight is not None and weight > 0) else 1.0
            notes = str(raw.get("notes") or "")[:500]
            from .ledger import assert_no_secret_in_value
            assert_no_secret_in_value({"source_url": source_url, "notes": notes}, "model_benchmark_records")

            rid = _make_benchmark_id(model_id, source_name, benchmark_name, bver, dimension, harness, origin_id)
            exists = self._conn.execute(
                "SELECT 1 FROM model_benchmark_records WHERE record_id = ?", (rid,)
            ).fetchone()
            if exists is not None:
                skipped_dup += 1
                continue

            # Deduplicate identical underlying evidence cited by another mirror/source.
            same_origin = self._conn.execute(
                "SELECT record_id, credibility_weight FROM model_benchmark_records "
                "WHERE model_id = ? AND benchmark_name = ? AND dimension = ? AND origin_id = ? "
                "AND COALESCE(agent_harness, '') = ? AND status = 'active'",
                (model_id, benchmark_name, dimension, origin_id, harness or ""),
            ).fetchone()
            status = "active"
            if same_origin is not None:
                if eff_weight > float(same_origin["credibility_weight"]):
                    self._conn.execute(
                        "UPDATE model_benchmark_records SET status = 'duplicate_ignored' WHERE record_id = ?",
                        (same_origin["record_id"],),
                    )
                    superseded += 1
                else:
                    status = "duplicate_ignored"
                    skipped_dup += 1

            self._conn.execute(
                """
                INSERT INTO model_benchmark_records (
                    record_id, model_id, source_name, benchmark_name, benchmark_version,
                    dimension, score, score_scale, agent_harness, reasoning_config,
                    token_budget, origin_id, source_url, measured_at, fetched_at,
                    credibility_weight, status, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rid,
                    model_id,
                    source_name,
                    benchmark_name,
                    bver,
                    dimension,
                    score,
                    scale,
                    harness,
                    r_cfg,
                    t_budget,
                    origin_id,
                    source_url,
                    measured_at,
                    now,
                    eff_weight,
                    status,
                    notes,
                ),
            )
            if status == "active":
                inserted += 1
            if not self._conn.execute("SELECT 1 FROM model_registry WHERE model_id = ?", (model_id,)).fetchone():
                self.register_model(
                    model_id,
                    discovered_from=source_name,
                    model_kind="local" if source_name == "manual" else "reference_only",
                )
        return {
            "inserted": inserted,
            "skipped_duplicate": skipped_dup,
            "superseded_lower_weight": superseded,
        }

    def _livebench_urls(self, release: str, gen: str) -> Tuple[str, str]:
        rel = str(release or "").strip()
        if gen == "v2":
            compact = rel.replace("-", "")
            return (
                f"{LIVEBENCH_BASE_URL}/data/{compact}/categories.json",
                f"{LIVEBENCH_BASE_URL}/data/{compact}/table.csv",
            )
        stamp = rel.replace("-", "_")
        return (
            f"{LIVEBENCH_BASE_URL}/v1/categories_{stamp}.json",
            f"{LIVEBENCH_BASE_URL}/v1/table_{stamp}.csv",
        )

    def _discover_livebench_releases(
        self,
        fetch_text: Callable[[str], str],
        *,
        explicit_release: Optional[str] = None,
    ) -> Dict[str, Optional[str]]:
        """Discover newest valid release date for each LiveBench generation (v1, v2)."""
        out: Dict[str, Optional[str]] = {"v1": None, "v2": None}
        if explicit_release and str(explicit_release).strip():
            raw_rel = str(explicit_release).strip()
            compact_pref = bool(re.fullmatch(r"\d{8}", raw_rel))
            if re.fullmatch(r"\d{4}[-_]\d{2}[-_]\d{2}", raw_rel):
                dashed = raw_rel.replace("_", "-")
            elif re.fullmatch(r"\d{8}", raw_rel):
                dashed = f"{raw_rel[:4]}-{raw_rel[4:6]}-{raw_rel[6:8]}"
            else:
                raise ValueError("LiveBench release must be YYYY-MM-DD or YYYYMMDD")
            for gen in (("v2", "v1") if compact_pref else ("v1", "v2")):
                cat_url, csv_url = self._livebench_urls(dashed, gen)
                try:
                    fetch_text(cat_url)
                    fetch_text(csv_url)
                except Exception:
                    continue
                return {gen: dashed}
            raise ValueError(f"LiveBench release {dashed} not found in v1 or v2")

        v1_dates: List[str] = []
        v2_dates: List[str] = []
        html = fetch_text(f"{LIVEBENCH_BASE_URL}/")
        v1_dates.extend(re.findall(r"categories_(\d{4}_\d{2}_\d{2})\.json", html or ""))
        v1_dates[:] = [d.replace("_", "-") for d in v1_dates]
        for d8 in re.findall(r"/data/(\d{8})/", html or ""):
            v2_dates.append(f"{d8[:4]}-{d8[4:6]}-{d8[6:8]}")
        js_paths = sorted(set(re.findall(r"[a-zA-Z0-9_./-]*main\.[a-zA-Z0-9_-]+\.js", html or "")))
        for p in js_paths[:3]:
            clean_p = p[2:] if p.startswith("./") else p
            url = clean_p if clean_p.startswith("https://") else f"{LIVEBENCH_BASE_URL}/{clean_p.lstrip('/')}"
            if not url.startswith("https://"):
                continue
            try:
                js_text = fetch_text(url)
            except Exception:
                continue
            for arr in re.findall(r'\[(?:\s*"(?:\d{4}-\d{2}-\d{2}|\d{8})"\s*,?\s*)+\]', js_text or ""):
                v1_dates.extend(re.findall(r'"(\d{4}-\d{2}-\d{2})"', arr))
                for d8 in re.findall(r'"(\d{8})"', arr):
                    v2_dates.append(f"{d8[:4]}-{d8[4:6]}-{d8[6:8]}")

        for gen, pool in (("v2", v2_dates), ("v1", v1_dates)):
            ordered = sorted(set(pool), reverse=True)
            for d in ordered[:6]:
                cat_url, csv_url = self._livebench_urls(d, gen)
                try:
                    fetch_text(cat_url)
                    fetch_text(csv_url)
                except Exception:
                    continue
                out[gen] = d
                break
        return out

    def refresh_benchmarks(
        self,
        *,
        policy: Optional[Dict[str, Any]] = None,
        online: bool = False,
        sources: Sequence[str] = ONLINE_BENCHMARK_SOURCES,
        dry_run: bool = False,
        release: Optional[str] = None,
        filter_to_known: bool = True,
        harness: Optional[str] = None,
        stale_days: int = DEFAULT_BENCHMARK_STALE_DAYS,
        fetcher: Optional[Callable[[str], Any]] = None,
        text_fetcher: Optional[Callable[[str], str]] = None,
    ) -> Dict[str, Any]:
        """Refresh benchmark records from online public sources with strict local matching.

        External model labels are attached to a local ``model_id`` only when the match
        is unique and high-confidence. Ambiguous labels are always skipped. With
        ``filter_to_known=False`` (``--all-models``), unmatched (non-ambiguous) labels
        may be stored under their own label ID as ``model_kind='reference_only'``.
        """
        summary: Dict[str, Any] = {
            "online": online,
            "dry_run": dry_run,
            "filter_to_known": bool(filter_to_known),
            "release": release or None,
            "sources": {},
            "parsed": 0,
            "matched": 0,
            "skipped_unmatched": 0,
            "skipped_ambiguous": 0,
            "skipped_harness": 0,
            "unmatched_samples": [],
            "sample_matches": [],
            "matched_records_to_import": 0,
            "unmatched_records_to_import": 0,
            "total_records_to_import": 0,
            "distinct_models_matched": 0,
        }
        if not online:
            summary["staleness"] = self.benchmark_staleness(stale_days=stale_days)
            summary["note"] = "offline_mode: pass --online to query HTTPS benchmark sources"
            return summary

        fetch_json = fetcher or fetch_json_url
        if text_fetcher is not None:
            fetch_text = text_fetcher
        elif fetcher is not None:
            def fetch_text(url: str) -> str:
                out = fetcher(url)
                return out if isinstance(out, str) else json.dumps(out)
        else:
            fetch_text = fetch_text_url

        raw_parsed: List[Dict[str, Any]] = []
        for src in sources:
            s = str(src or "").strip().lower()
            if not s:
                continue
            try:
                if s == "swe_bench":
                    payload = fetch_json(SWE_BENCH_LEADERBOARDS_URL)
                    recs = parse_swe_bench_leaderboards(payload)
                    summary["sources"][s] = {"parsed": len(recs)}
                    raw_parsed.extend(recs)
                elif s == "livebench":
                    rel_map = self._discover_livebench_releases(fetch_text, explicit_release=release)
                    gens_found = [(g, rel_map[g]) for g in ("v2", "v1") if rel_map.get(g)]
                    per_gen: Dict[str, Any] = {}
                    for gen, rel in gens_found:
                        try:
                            cat_url, csv_url = self._livebench_urls(str(rel), gen)
                            cats_raw = fetch_json(cat_url)
                            cats = json.loads(cats_raw) if isinstance(cats_raw, str) else cats_raw
                            csv_text = fetch_text(csv_url)
                            recs = parse_livebench_release(cats, csv_text, release=str(rel), gen=gen)
                            per_gen[gen] = {"release": rel, "parsed": len(recs)}
                            summary["release"] = summary["release"] or rel
                            raw_parsed.extend(recs)
                        except Exception as exc:
                            per_gen[gen] = {"release": rel, "parsed": 0, "error": f"{type(exc).__name__}: {exc}"}
                    live_summary: Dict[str, Any] = {
                        "parsed": sum(v.get("parsed", 0) for v in per_gen.values()),
                        "generations": per_gen,
                    }
                    failed_gens = [f"{g}: {per_gen[g]['error']}" for g in per_gen if "error" in per_gen[g]]
                    if not gens_found or (failed_gens and all("error" in v for v in per_gen.values())):
                        live_summary["error"] = (
                            "; ".join(failed_gens)
                            or "Could not discover a LiveBench release date for v1 or v2"
                        )
                    summary["sources"][s] = live_summary
                else:
                    summary["sources"][s] = {"error": f"Unsupported online benchmark source: {s}"}
            except Exception as exc:
                summary["sources"][s] = {"error": f"{type(exc).__name__}: {exc}"}

        summary["parsed"] = len(raw_parsed)

        registry_rows = self.list_models()
        local_ids = {
            str(r["model_id"]) for r in registry_rows if r.get("model_kind") != "reference_only"
        }
        if isinstance(policy, dict):
            for mid in ((policy.get("pricing") or {}).get("models") or {}).keys():
                if str(mid).strip():
                    local_ids.add(str(mid).strip())
            tiers = (policy.get("tunable") or {}).get("model_tiers") or {}
            if isinstance(tiers, dict):
                for members in tiers.values():
                    if isinstance(members, list):
                        for mid in members:
                            if str(mid).strip():
                                local_ids.add(str(mid).strip())
        lookup = _build_local_label_lookup(local_ids, registry_rows)

        to_import: List[Dict[str, Any]] = []
        matched_rows: List[Dict[str, Any]] = []
        unmatched_rows: List[Dict[str, Any]] = []
        unmatched_labels: Dict[str, Dict[str, Any]] = {}
        ambiguous_labels: set = set()
        for rec in raw_parsed:
            label = str(rec.get("model_label") or "")
            if harness is not None and (rec.get("agent_harness") or "") != harness:
                summary["skipped_harness"] += 1
                continue
            mid, reason = _match_label_to_local_models(label, lookup)
            if mid is not None:
                row = {k: v for k, v in rec.items() if k != "model_label"}
                row["model_id"] = mid
                row["notes"] = (str(row.get("notes") or "") + f", matched_label={label}").strip(", ")[:500]
                to_import.append(row)
                matched_rows.append(row)
                pair = (label, mid)
                seen_pairs = {(s["label"], s["model_id"]) for s in summary["sample_matches"]}
                if pair not in seen_pairs and len(summary["sample_matches"]) < 20:
                    summary["sample_matches"].append({"label": label, "model_id": mid, "match": reason})
            elif reason == "ambiguous":
                summary["skipped_ambiguous"] += 1
                ambiguous_labels.add(label)
            else:
                summary["skipped_unmatched"] += 1
                if label not in unmatched_labels:
                    unmatched_labels[label] = {
                        "label": label,
                        "benchmark_name": rec.get("benchmark_name"),
                        "score": rec.get("score"),
                    }
                if not filter_to_known and label not in ambiguous_labels:
                    row = {k: v for k, v in rec.items() if k != "model_label"}
                    row["model_id"] = label
                    to_import.append(row)
                    unmatched_rows.append(row)

        summary["matched"] = len(matched_rows)
        summary["distinct_unmatched_labels"] = len(unmatched_labels)
        summary["unmatched_samples"] = list(unmatched_labels.values())[:10]
        summary["matched_records_to_import"] = len(matched_rows)
        summary["unmatched_records_to_import"] = len(unmatched_rows)
        summary["total_records_to_import"] = len(matched_rows) + len(unmatched_rows)
        summary["distinct_models_matched"] = len({str(r["model_id"]) for r in matched_rows})

        if dry_run:
            return summary

        self.ensure_tables()
        imp = self.import_benchmarks(to_import)
        summary.update(imp)
        summary["matched"] = len(matched_rows)
        summary["staleness"] = self.benchmark_staleness(stale_days=stale_days)
        return summary

    def compare_benchmarks(
        self,
        *,
        dimension: Optional[str] = None,
        models: Optional[Sequence[str]] = None,
        harness: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Compare active benchmark records without silently mixing incompatible harnesses."""
        if not self._table_exists("model_benchmark_records"):
            return {"count": 0, "harnesses_seen": [], "harness_warning": False, "rankings": []}
        clauses = ["status = 'active'"]
        params: List[Any] = []
        if dimension:
            if dimension not in BENCHMARK_DIMENSIONS:
                raise ValueError(f"dimension must be one of {BENCHMARK_DIMENSIONS}")
            clauses.append("dimension = ?")
            params.append(dimension)
        if models:
            m_clean = [str(m).strip() for m in models if str(m).strip()]
            if m_clean:
                placeholders = ", ".join("?" for _ in m_clean)
                clauses.append(f"model_id IN ({placeholders})")
                params.extend(m_clean)
        if harness is not None:
            clauses.append("COALESCE(agent_harness, '') = ?")
            params.append(harness)

        rows = self._conn.execute(
            f"SELECT * FROM model_benchmark_records WHERE {' AND '.join(clauses)} ORDER BY model_id ASC",
            tuple(params),
        ).fetchall()

        harnesses_seen = sorted({str(r["agent_harness"]) for r in rows if r["agent_harness"]})
        harness_warning = harness is None and len(harnesses_seen) > 1

        by_model: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            norm = normalize_benchmark_score(float(r["score"]), str(r["score_scale"]))
            if norm is None:
                continue
            by_model.setdefault(str(r["model_id"]), []).append(
                {
                    "source_name": r["source_name"],
                    "benchmark_name": r["benchmark_name"],
                    "benchmark_version": r["benchmark_version"],
                    "dimension": r["dimension"],
                    "raw_score": r["score"],
                    "score_scale": r["score_scale"],
                    "normalized_score": round(norm, 2),
                    "agent_harness": r["agent_harness"],
                    "weight": float(r["credibility_weight"]),
                    "measured_at": r["measured_at"],
                }
            )

        rankings = []
        for mid, items in by_model.items():
            total_w = sum(it["weight"] for it in items)
            avg = sum(it["normalized_score"] * it["weight"] for it in items) / total_w if total_w > 0 else None
            rankings.append(
                {
                    "model_id": mid,
                    "weighted_score": round(avg, 2) if avg is not None else None,
                    "evidence_count": len(items),
                    "records": items,
                }
            )
        rankings.sort(key=lambda x: (x["weighted_score"] is None, -(x["weighted_score"] or 0.0), x["model_id"]))
        return {
            "dimension": dimension or "all",
            "harness_filter": harness,
            "harnesses_seen": harnesses_seen,
            "harness_warning": harness_warning,
            "count": len(rankings),
            "rankings": rankings,
        }

    def benchmark_staleness(self, *, stale_days: int = DEFAULT_BENCHMARK_STALE_DAYS) -> Dict[str, Any]:
        if not self._table_exists("model_benchmark_records"):
            return {"total_active": 0, "stale_count": 0, "stale_sources": [], "latest_fetched_at": None}
        rows = self._conn.execute(
            "SELECT source_name, MAX(COALESCE(measured_at, fetched_at)) AS latest FROM model_benchmark_records "
            "WHERE status = 'active' GROUP BY source_name"
        ).fetchall()
        now = datetime.now(timezone.utc)
        stale_sources: List[str] = []
        latest_all: Optional[str] = None
        for r in rows:
            ts = str(r["latest"])
            if latest_all is None or ts > latest_all:
                latest_all = ts
            dt = _parse_iso(ts)
            if dt is not None and (now - dt).total_seconds() >= stale_days * 86400:
                stale_sources.append(str(r["source_name"]))
        total_active = self._conn.execute(
            "SELECT COUNT(*) FROM model_benchmark_records WHERE status = 'active'"
        ).fetchone()[0]
        return {
            "total_active": int(total_active),
            "stale_days_threshold": stale_days,
            "stale_count": len(stale_sources),
            "stale_sources": sorted(stale_sources),
            "latest_fetched_at": latest_all,
        }

    # ------------------------------------------------------------------
    # P2: Smooth Bayesian Fusion, Drift Detection & Cost-Optimal Ranking
    # ------------------------------------------------------------------

    def _local_verified_stats(
        self,
        model_id: str,
        *,
        task_class: Optional[str] = None,
        role: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Collect verified, non-synthetic local task outcomes deduplicated by ``task_id``.

        A single task may issue multiple calls to the same model (multi-phase,
        multi-role, or retries); its outcome counts once toward ``effective_n``.
        Retry/rework signals come from ``outcomes.first_pass_success`` and
        ``outcomes.rework_required``, never from raw call-count > 1.
        """
        base_empty = {
            "effective_n": 0,
            "pass_count": 0,
            "success_rate": None,
            "first_pass_rate": None,
            "first_pass_n": 0,
            "rework_rate": None,
            "rework_n": 0,
            "total_known_cost_usd": None,
            "avg_task_cost_usd": None,
            "cost_known_tasks": 0,
            "estimated_cost_tasks": 0,
            "unknown_cost_tasks": 0,
            "cost_basis": "per_task_deduplicated_calls_cost_usd",
            "retry_basis": "outcomes.first_pass_success_and_rework_required",
            "drift": detect_model_drift([]),
        }
        if not (self._table_exists("calls") and self._table_exists("tasks") and self._table_exists("outcomes")):
            return base_empty

        call_filters = ["model_id = ?"]
        params: List[Any] = [model_id]
        if role:
            call_filters.append("role = ?")
            params.append(role)

        outer_filters = [
            "o.verification_type IN ('deterministic', 'human')",
            "o.status IN ('pass', 'partial', 'fail')",
        ]
        if task_class:
            outer_filters.append("t.task_class = ?")
            params.append(task_class)

        rows = self._conn.execute(
            f"""
            SELECT t.task_id, t.metadata_json,
                   o.status AS outcome_status,
                   o.first_pass_success AS first_pass_success,
                   o.rework_required AS rework_required,
                   COALESCE(o.recorded_at, c_agg.first_call_at, t.created_at) AS sort_ts,
                   c_agg.sum_cost AS sum_cost,
                   c_agg.known_cost_calls AS known_cost_calls,
                   c_agg.unknown_cost_calls AS unknown_cost_calls,
                   c_agg.estimated_cost_calls AS estimated_cost_calls,
                   c_agg.completed_calls AS completed_calls
            FROM tasks t
            JOIN outcomes o ON o.task_id = t.task_id
            JOIN (
                SELECT task_id,
                       MIN(created_at) AS first_call_at,
                       SUM(cost_usd) AS sum_cost,
                       COUNT(cost_usd) AS known_cost_calls,
                       SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unknown_cost_calls,
                       SUM(CASE WHEN cost_is_estimated = 1 AND cost_usd IS NOT NULL THEN 1 ELSE 0 END) AS estimated_cost_calls,
                       SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_calls
                FROM calls
                WHERE {' AND '.join(call_filters)}
                GROUP BY task_id
            ) c_agg ON c_agg.task_id = t.task_id
            WHERE {' AND '.join(outer_filters)}
            ORDER BY sort_ts ASC
            """,
            tuple(params),
        ).fetchall()

        bools: List[bool] = []
        fp_bools: List[bool] = []
        rw_bools: List[bool] = []
        known_cost_sum = 0.0
        cost_known_tasks = 0
        estimated_cost_tasks = 0
        unknown_cost_tasks = 0
        for r in rows:
            try:
                meta = json.loads(r["metadata_json"]) if r["metadata_json"] else {}
            except json.JSONDecodeError:
                meta = {}
            if isinstance(meta, dict):
                if meta.get("is_synthetic") is True or str(meta.get("sample_kind") or "") in SYNTHETIC_SAMPLE_KINDS:
                    continue
            bools.append(str(r["outcome_status"]) == "pass")
            if r["first_pass_success"] is not None:
                fp_bools.append(bool(r["first_pass_success"]))
            if r["rework_required"] is not None:
                rw_bools.append(bool(r["rework_required"]))
            if r["sum_cost"] is not None and int(r["known_cost_calls"] or 0) > 0:
                known_cost_sum += float(r["sum_cost"])
                cost_known_tasks += 1
            else:
                unknown_cost_tasks += 1
            if int(r["estimated_cost_calls"] or 0) > 0:
                estimated_cost_tasks += 1

        n = len(bools)
        pass_count = sum(1 for x in bools if x)
        rate = (pass_count / n) if n > 0 else None
        fp_rate = (sum(1 for x in fp_bools if x) / len(fp_bools)) if fp_bools else None
        rw_rate = (sum(1 for x in rw_bools if x) / len(rw_bools)) if rw_bools else None
        out = dict(base_empty)
        out.update(
            {
                "effective_n": n,
                "pass_count": pass_count,
                "success_rate": round(rate, 4) if rate is not None else None,
                "first_pass_rate": round(fp_rate, 4) if fp_rate is not None else None,
                "first_pass_n": len(fp_bools),
                "rework_rate": round(rw_rate, 4) if rw_rate is not None else None,
                "rework_n": len(rw_bools),
                "total_known_cost_usd": round(known_cost_sum, 8) if cost_known_tasks > 0 else None,
                "avg_task_cost_usd": (
                    round(known_cost_sum / cost_known_tasks, 8) if cost_known_tasks > 0 else None
                ),
                "cost_known_tasks": cost_known_tasks,
                "estimated_cost_tasks": estimated_cost_tasks,
                "unknown_cost_tasks": unknown_cost_tasks,
                "drift": detect_model_drift(bools),
            }
        )
        return out

    def _benchmark_prior_for_model(
        self,
        model_id: str,
        *,
        task_class: Optional[str] = None,
        harness: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Compute normalized dimension priors without mixing incompatible harnesses.

        Within each dimension, records are grouped into compatibility buckets keyed
        by ``(benchmark_name, benchmark_version, agent_harness, reasoning_config,
        token_budget)``. Only the single strongest compatibility group (largest
        credibility weight sum, deterministic tie-break) contributes to that
        dimension's prior; excluded groups are reported transparently.
        """
        empty = {
            "prior_score": None,
            "dimensions": {},
            "evidence_count": 0,
            "harness_filter": harness,
            "harnesses_seen": [],
            "harness_warning": False,
            "excluded_incompatible_records": 0,
            "compatibility_groups_used": [],
        }
        if not self._table_exists("model_benchmark_records"):
            return empty
        target_ids = [model_id]
        if self._table_exists("model_registry"):
            reg = self._conn.execute(
                "SELECT upstream_model, canonical_alias FROM model_registry WHERE model_id = ?", (model_id,)
            ).fetchone()
            if reg is not None:
                for t in (reg["upstream_model"], reg["canonical_alias"]):
                    if t and str(t) not in target_ids:
                        target_ids.append(str(t))
        placeholders = ", ".join("?" for _ in target_ids)
        clauses = [f"model_id IN ({placeholders})", "status = 'active'"]
        params: List[Any] = list(target_ids)
        if harness is not None:
            clauses.append("COALESCE(agent_harness, '') = ?")
            params.append(harness)
        rows = self._conn.execute(
            f"SELECT dimension, benchmark_name, benchmark_version, score, score_scale, "
            f"credibility_weight, agent_harness, reasoning_config, token_budget "
            f"FROM model_benchmark_records WHERE {' AND '.join(clauses)}",
            tuple(params),
        ).fetchall()

        # Collect harnesses across all active records for this model (before harness filter)
        # so harness_warning truthfully reflects that multiple harnesses exist in storage.
        all_h_rows = self._conn.execute(
            f"SELECT DISTINCT agent_harness FROM model_benchmark_records "
            f"WHERE model_id IN ({placeholders}) AND status = 'active' AND agent_harness IS NOT NULL AND agent_harness != ''",
            tuple(target_ids),
        ).fetchall()
        harnesses_seen = sorted({str(r[0]) for r in all_h_rows})

        by_dim_groups: Dict[str, Dict[Tuple[str, str, str, str, str], Tuple[float, float, int]]] = {}
        for r in rows:
            norm = normalize_benchmark_score(float(r["score"]), str(r["score_scale"]))
            if norm is None:
                continue
            w = float(r["credibility_weight"])
            dim = str(r["dimension"])
            gkey = (
                str(r["benchmark_name"]),
                str(r["benchmark_version"] or ""),
                str(r["agent_harness"] or ""),
                str(r["reasoning_config"] or ""),
                str(r["token_budget"] or ""),
            )
            groups = by_dim_groups.setdefault(dim, {})
            num, den, cnt = groups.get(gkey, (0.0, 0.0, 0))
            groups[gkey] = (num + norm * w, den + w, cnt + 1)

        dims: Dict[str, float] = {}
        ev_count = 0
        excluded_count = 0
        groups_used: List[Dict[str, Any]] = []
        for dim, groups in sorted(by_dim_groups.items()):
            # Pick dominant compatibility group: max total weight, then most records,
            # then lexicographically smallest key for determinism.
            ordered = sorted(
                groups.items(),
                key=lambda kv: (-kv[1][1], -kv[1][2], kv[0]),
            )
            best_key, (num, den, cnt) = ordered[0]
            if den <= 0:
                continue
            dims[dim] = round(num / den, 2)
            ev_count += cnt
            groups_used.append(
                {
                    "dimension": dim,
                    "benchmark_name": best_key[0],
                    "benchmark_version": best_key[1],
                    "agent_harness": best_key[2] or None,
                    "reasoning_config": best_key[3] or None,
                    "token_budget": best_key[4] or None,
                    "records_used": cnt,
                }
            )
            for _, (_, oden, ocnt) in ordered[1:]:
                _ = oden
                excluded_count += ocnt

        if not dims:
            out = dict(empty)
            out["harnesses_seen"] = harnesses_seen
            out["harness_warning"] = harness is None and len(harnesses_seen) > 1
            out["excluded_incompatible_records"] = excluded_count
            return out
        wanted = TASK_CLASS_DIMENSIONS.get(task_class or "", ("overall",))
        hits = [dims[d] for d in wanted if d in dims]
        prior = (sum(hits) / len(hits)) if hits else (sum(dims.values()) / len(dims))
        out = dict(empty)
        out.update(
            {
                "prior_score": round(prior, 2),
                "dimensions": dims,
                "evidence_count": ev_count,
                "harnesses_seen": harnesses_seen,
                "harness_warning": harness is None and len(harnesses_seen) > 1,
                "excluded_incompatible_records": excluded_count,
                "compatibility_groups_used": groups_used,
            }
        )
        return out

    def build_model_profile(
        self,
        model_id: str,
        *,
        task_class: Optional[str] = None,
        role: Optional[str] = None,
        prior_strength: float = 15.0,
        harness: Optional[str] = None,
        policy: Optional[Dict[str, Any]] = None,
        _kind_map: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        mid = str(model_id or "").strip()
        pricing = self.resolve_effective_price(mid, policy=policy)
        prior_info = self._benchmark_prior_for_model(mid, task_class=task_class, harness=harness)
        local_info = self._local_verified_stats(mid, task_class=task_class, role=role)
        fusion = bayesian_shrinkage_fusion(
            prior_score=prior_info["prior_score"],
            local_success_rate=local_info["success_rate"],
            local_effective_n=local_info["effective_n"],
            prior_strength=prior_strength,
        )
        reg = None
        if self._table_exists("model_registry"):
            row = self._conn.execute("SELECT * FROM model_registry WHERE model_id = ?", (mid,)).fetchone()
            if row is not None:
                reg = dict(row)
                reg["model_kind"] = (_kind_map if _kind_map is not None else self._model_kind_map()).get(
                    mid, reg.get("model_kind") or "local"
                )
        return {
            "model_id": mid,
            "registry": reg,
            "task_class": task_class,
            "role": role,
            "pricing": pricing,
            "benchmarks": prior_info,
            "local_verified": local_info,
            "fusion": fusion,
        }

    def recommend_models(
        self,
        *,
        task_class: str,
        role: str = "executor",
        candidates: Optional[Sequence[str]] = None,
        policy: Optional[Dict[str, Any]] = None,
        mode: str = "auto",
        est_input_tokens: int = 20_000,
        est_output_tokens: int = 4_000,
        min_score: Optional[float] = None,
        prior_strength: float = 15.0,
        available_models: Optional[Sequence[str]] = None,
        harness: Optional[str] = None,
        budget_mode: str = "controlled",
        risk_level: str = "low",
        reversible: bool = True,
        capability_profiles: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Rank candidate models by expected total completion cost subject to capability gates.

        Candidate scope rules:
        - ``available_models`` (e.g. Zed ``list_agents_and_models`` live IDs) strictly
          bounds the candidate set when provided.
        - ``model_kind='reference_only'`` registry entries are always excluded from
          default candidates and from explicit ``candidates`` lists.
        - Explicit ``min_score`` excludes unknown-score models (``fused=None``).
        """
        avail_set = (
            {str(m).strip() for m in available_models if str(m).strip()}
            if available_models is not None
            else None
        )
        kind_map = self._model_kind_map()
        policy_models = (
            ((policy.get("pricing") or {}).get("models") or {}).keys()
            if isinstance(policy, dict)
            else ()
        )

        def _is_local_candidate(mid: str) -> bool:
            return kind_map.get(mid) != "reference_only"

        if candidates:
            raw_cands = [str(m).strip() for m in candidates if str(m).strip()]
        else:
            seen_default: set = set()
            raw_cands = []
            default_pool = [m["model_id"] for m in self.list_models() if m.get("model_kind") != "reference_only"]
            default_pool.extend(str(m) for m in policy_models if str(m).strip())
            for mid in default_pool:
                if mid not in seen_default and _is_local_candidate(mid):
                    seen_default.add(mid)
                    raw_cands.append(mid)

        denylist = ((policy.get("tunable") or {}).get("role_denylist") or {}) if isinstance(policy, dict) else {}
        explicit_min = min_score is not None
        eff_min = ROLE_MIN_PRIOR_SCORE.get(role, 0.0) if min_score is None else float(min_score)

        from .scheduler import _resolve_latency, evaluate_candidate_qualification, has_trusted_strict_price

        cap_profiles: Dict[str, Any] = capability_profiles or {}
        strict_risk = risk_level == "high" or not reversible
        strict_context = "high_risk" if risk_level == "high" else "irreversible"

        eligible: List[Dict[str, Any]] = []
        excluded: List[Dict[str, Any]] = []
        seen_cands: set = set()
        for mid in raw_cands:
            if mid in seen_cands:
                continue
            seen_cands.add(mid)
            if avail_set is not None and mid not in avail_set:
                excluded.append({"model_id": mid, "reason": "not_in_available_models"})
                continue
            if not _is_local_candidate(mid):
                excluded.append({"model_id": mid, "reason": "reference_only_not_local"})
                continue
            denied_roles = denylist.get(mid) or []
            if role in denied_roles:
                excluded.append({"model_id": mid, "reason": f"role_denylist:{role}"})
                continue
            profile = self.build_model_profile(
                mid,
                task_class=task_class,
                role=role,
                prior_strength=prior_strength,
                harness=harness,
                policy=policy,
                _kind_map=kind_map,
            )
            lat_health = _resolve_latency(cap_profiles.get(mid), task_class, role)["health"]
            qual_reason = evaluate_candidate_qualification(
                latency_health=lat_health,
                drift_detected=bool(profile["local_verified"]["drift"]["drift_detected"]),
                uncalibrated=False,
                strict=strict_risk,
                strict_context=strict_context,
                enforce_uncalibrated_on_strict=False,
            )
            if qual_reason is not None:
                excluded.append({"model_id": mid, "reason": qual_reason})
                continue
            if budget_mode == "strict":
                p_eff_rec = profile["pricing"].get("effective") or {}
                chk_price = {
                    **(p_eff_rec if isinstance(p_eff_rec, dict) else {}),
                    "price_origin": profile["pricing"].get("price_origin", "unknown"),
                    "is_stale": profile["pricing"].get("is_stale", False),
                }
                if not has_trusted_strict_price(chk_price):
                    excluded.append({"model_id": mid, "reason": "no_trusted_price_for_strict_budget"})
                    continue
            fused = profile["fusion"]["fused_score"]
            from .capabilities import lookup_calibrated_score

            local_cal_score = lookup_calibrated_score(
                cap_profiles.get(mid), task_class=task_class, role=role, conservative=False
            )
            gate_score: Optional[float] = fused
            score_basis = profile["fusion"]["basis"]
            if gate_score is None and local_cal_score is not None:
                gate_score = round(float(local_cal_score) * 100.0, 2)
                score_basis = "local_capability_profile"
            gate_status = "pass"
            if explicit_min and gate_score is None:
                excluded.append(
                    {
                        "model_id": mid,
                        "reason": "unknown_score_below_min_score",
                        "capability_gate_status": "unknown_score_excluded",
                    }
                )
                continue
            if gate_score is not None and gate_score < eff_min:
                gate_status = "below_min_score"
                excluded.append(
                    {
                        "model_id": mid,
                        "reason": f"below_min_score:{gate_score}<{eff_min}",
                        "capability_gate_status": gate_status,
                    }
                )
                continue
            price_rec = profile["pricing"]["effective"]
            cost_bd = compute_cost_breakdown(
                price_rec,
                input_tokens=est_input_tokens,
                output_tokens=est_output_tokens,
            )
            p_eff = (fused / 100.0) if fused is not None else (
                float(local_cal_score) if local_cal_score is not None else None
            )
            exp_cost = estimate_expected_total_cost(
                single_call_cost_usd=cost_bd["total_cost_usd"],
                first_pass_success_prob=p_eff,
            )
            if gate_score is None:
                gate_status = "unknown_score_allowed_implicit_gate"
            eligible.append(
                {
                    "model_id": mid,
                    "fused_score": fused,
                    "local_calibrated_score": local_cal_score,
                    "gate_score": gate_score,
                    "score_basis": score_basis,
                    "capability_gate_status": gate_status,
                    "effective_price_track": profile["pricing"]["effective_track"],
                    "input_per_1m_usd": (price_rec or {}).get("input_per_1m_usd") if isinstance(price_rec, dict) else None,
                    "output_per_1m_usd": (price_rec or {}).get("output_per_1m_usd") if isinstance(price_rec, dict) else None,
                    "single_call_cost_usd": cost_bd["total_cost_usd"],
                    "expected_total_cost_usd": exp_cost["expected_total_cost_usd"],
                    "effective_success_prob": exp_cost["effective_success_prob"],
                    "local_success_rate": profile["local_verified"]["success_rate"],
                    "local_effective_n": profile["local_verified"]["effective_n"],
                    "benchmark_harness_warning": profile["benchmarks"]["harness_warning"],
                    "drift_detected": profile["local_verified"]["drift"]["drift_detected"],
                    "warnings": list(profile["pricing"]["warnings"])
                    + (["benchmark_harness_warning"] if profile["benchmarks"]["harness_warning"] else []),
                }
            )

        if mode == "quality":
            eligible.sort(
                key=lambda x: (
                    x["drift_detected"],
                    x["fused_score"] is None,
                    -(x["fused_score"] or 0.0),
                    x["expected_total_cost_usd"] is None,
                    x["expected_total_cost_usd"] or 0.0,
                    x["model_id"],
                )
            )
        else:
            eligible.sort(
                key=lambda x: (
                    x["drift_detected"],
                    x["expected_total_cost_usd"] is None,
                    x["expected_total_cost_usd"] or 0.0,
                    x["fused_score"] is None,
                    -(x["fused_score"] or 0.0),
                    x["model_id"],
                )
            )

        return {
            "task_class": task_class,
            "role": role,
            "mode": mode,
            "min_score_applied": eff_min,
            "min_score_explicit": explicit_min,
            "harness_filter": harness,
            "available_models_filter": sorted(avail_set) if avail_set is not None else None,
            "est_input_tokens": est_input_tokens,
            "est_output_tokens": est_output_tokens,
            "recommended": eligible[0]["model_id"] if eligible else None,
            "ranked": eligible,
            "excluded": excluded,
        }

    def intelligence_status(self) -> Dict[str, Any]:
        """Read-only overview of model discovery, dual-track pricing, and benchmark health."""
        tstat = self.tables_status()
        models = self.list_models()
        now = datetime.now(timezone.utc)

        locked_count = 0
        pending_review_count = 0
        quarantined_count = 0
        stale_price_models: List[str] = []
        channel_priced_list: List[str] = []
        reference_priced_list: List[str] = []
        unpriced_models: List[str] = []
        missing_channel_price_models: List[str] = []

        if tstat["model_price_versions"]:
            locked_count = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM model_price_versions WHERE status='active' AND is_locked=1"
                ).fetchone()[0]
            )
            pending_review_count = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM model_price_versions WHERE status='pending_review'"
                ).fetchone()[0]
            )
            quarantined_count = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM model_price_versions WHERE status='quarantined'"
                ).fetchone()[0]
            )

        local_total = 0
        reference_only_total = 0
        for m in models:
            mid = m["model_id"]
            if m.get("model_kind") == "reference_only":
                reference_only_total += 1
            else:
                local_total += 1
            rp = self.resolve_effective_price(mid)
            if rp["channel"] is not None:
                channel_priced_list.append(mid)
            if rp["reference"] is not None:
                reference_priced_list.append(mid)
            if rp["is_unknown"]:
                unpriced_models.append(mid)
            if rp["channel"] is None:
                missing_channel_price_models.append(mid)
            if rp["is_stale"]:
                stale_price_models.append(mid)

        pending_review_items: List[Dict[str, Any]] = []
        quarantined_items: List[Dict[str, Any]] = []
        if tstat["model_price_versions"]:
            for st_label, bucket in (
                ("pending_review", pending_review_items),
                ("quarantined", quarantined_items),
            ):
                rows = self._conn.execute(
                    "SELECT * FROM model_price_versions WHERE status = ? "
                    "ORDER BY model_id ASC, version DESC",
                    (st_label,),
                ).fetchall()
                for r in rows:
                    rec = _row_to_price_dict(r)
                    bucket.append({
                        "model_id": rec["model_id"],
                        "track": rec["track"],
                        "version": rec["version"],
                        "source_name": rec["source_name"],
                        "input_per_1m_usd": rec["input_per_1m_usd"],
                        "output_per_1m_usd": rec["output_per_1m_usd"],
                        "anomaly_flags": rec["anomaly_flags"],
                    })

        bench_status = self.benchmark_staleness()
        return {
            "pending_review_price_items": pending_review_items,
            "quarantined_price_items": quarantined_items,
            "tables": tstat,
            "registered_models": len(models),
            "local_models": local_total,
            "reference_only_models": reference_only_total,
            "channel_priced_models": len(channel_priced_list),
            "reference_priced_models": len(reference_priced_list),
            "channel_priced_model_ids": channel_priced_list,
            "reference_priced_model_ids": reference_priced_list,
            "unpriced_models": unpriced_models,
            "missing_channel_price_models": missing_channel_price_models,
            "missing_channel_price_count": len(missing_channel_price_models),
            "locked_active_prices": locked_count,
            "pending_review_prices": pending_review_count,
            "quarantined_prices": quarantined_count,
            "stale_price_models": stale_price_models,
            "benchmarks": bench_status,
            "checked_at": now.isoformat().replace("+00:00", "Z"),
        }
