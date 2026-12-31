"""SQLite experience, budget, protocol, attribution, and policy ledger.

Privacy defaults:
- Stores structured metadata, summaries, hashes, and verification outcomes only.
- Does not store full source files, raw conversation transcripts, or secrets.
- Performs basic secret-pattern screening before persisting text summaries.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from .budget import (
    BudgetDecision,
    BudgetError,
    _is_non_negative_number,
    reservation_action_on_status,
    validate_reservation_request,
)
from .intelligence import (
    INTELLIGENCE_SCHEMA_SQL,
    IntelligenceStore,
    migrate_intelligence_columns,
)
from .models import (
    AGENT_ROLES,
    AUTONOMY_LEVELS,
    AUTONOMY_MODES,
    BUDGET_MODES,
    CONTRIBUTION_TYPES,
    DECISION_SOURCES,
    DECISION_TYPES,
    DELIBERATION_LEVELS,
    EXECUTION_MODES,
    OUTCOME_STATUSES,
    RISK_LEVELS,
    SAMPLE_KINDS,
    SAMPLE_PROVENANCES,
    SYNTHETIC_SAMPLE_KINDS,
    TASK_CLASSES,
    VERIFICATION_TYPES,
    BudgetSnapshot,
    utc_now_iso,
)

from .statistics import units_to_usd, usd_to_units

# --- Optional experience observation dimensions (stored in a side table) ---

# Duration measurements are only meaningful together with how they were measured, so the
# source is mandatory whenever duration_ms is provided.
EXPERIENCE_DURATION_SOURCES = ("end_to_end", "host", "manual")
# Reuses the ledger's verification vocabulary so experience rows can be joined against
# outcomes without a translation layer.
EXPERIENCE_VERIFICATION_SOURCES = VERIFICATION_TYPES
EXPERIENCE_COMPLEXITY_LEVELS = ("low", "medium", "high")
EXPERIENCE_ERROR_KINDS = (
    "timeout",
    "rate_limit",
    "context_overflow",
    "tool_failure",
    "protocol_violation",
    "quality_failure",
    "provider_error",
    "empty_output",
    "invalid_output",
    "other",
)
EXPERIENCE_CONTEXT_BUCKETS = ("small", "medium", "large", "xlarge")

CALL_STATUSES = (
    "completed",
    "failed",
    "timeout",
    "skipped",
    "unknown",
    "error",
    "rejected_before_send",
    "failed_unbilled_confirmed",
)
TERMINAL_CALL_STATUSES = frozenset(s for s in CALL_STATUSES if s != "unknown")

def provider_for_model_id(model_id: str) -> str:
    prefix, separator, _ = model_id.partition("/")
    return prefix if separator and prefix else "unknown"


def resolve_model_identity(
    model_id: str,
    known_ids: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Resolve a model ID against an explicit candidate inventory without silent merging.

    - Exact match in ``known_ids`` -> ``match_status='exact'``.
    - Bare name (no ``/``) matching **exactly one** ``provider/<name>`` entry ->
      ``match_status='unique_alias'`` (preserves ``raw_id`` and resolved ``provider``).
    - Bare name matching multiple providers -> ``match_status='ambiguous'`` (never collapsed).
    - Otherwise -> ``match_status='unmapped'``.
    """
    raw = str(model_id or "").strip()
    provider = provider_for_model_id(raw)
    if not known_ids:
        return {
            "raw_id": raw,
            "canonical_id": raw,
            "provider": provider,
            "match_status": "exact" if "/" in raw else "unmapped",
            "candidates": [],
        }
    known_list = sorted({str(m).strip() for m in known_ids if isinstance(m, str) and m.strip()})
    known_set = set(known_list)
    if raw in known_set:
        return {
            "raw_id": raw,
            "canonical_id": raw,
            "provider": provider,
            "match_status": "exact",
            "candidates": [raw],
        }
    if "/" not in raw and raw:
        suffix_matches = [k for k in known_list if k.partition("/")[2] == raw and "/" in k]
        if len(suffix_matches) == 1:
            target = suffix_matches[0]
            return {
                "raw_id": raw,
                "canonical_id": target,
                "provider": provider_for_model_id(target),
                "match_status": "unique_alias",
                "candidates": suffix_matches,
            }
        if len(suffix_matches) > 1:
            return {
                "raw_id": raw,
                "canonical_id": None,
                "provider": provider,
                "match_status": "ambiguous",
                "candidates": suffix_matches,
            }
    return {
        "raw_id": raw,
        "canonical_id": None,
        "provider": provider,
        "match_status": "unmapped",
        "candidates": [],
    }


def _parse_iso_utc_strict(value: Any, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty ISO-8601 timestamp string")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{field_name} is not a valid ISO-8601 timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        raise ValueError(f"{field_name} must include timezone info (e.g. 'Z' or '+00:00')")
    return dt.astimezone(timezone.utc)



SCHEMA_VERSION = 2


def _default_data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "cost-aware-router"
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "cost-aware-router"
        return Path.home() / "AppData" / "Local" / "cost-aware-router"
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg) / "cost-aware-router"
    return Path.home() / ".local" / "share" / "cost-aware-router"


DEFAULT_DATA_DIR = _default_data_dir()
DEFAULT_DB_PATH = DEFAULT_DATA_DIR / "ledger.sqlite3"

_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"(?i)(api[_-]?key|secret|password|access[_-]?token)\s*[:=]\s*['\"]?[A-Za-z0-9_./+=-]{12,}"),
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    task_class TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    risk_level TEXT NOT NULL,
    reversible INTEGER NOT NULL,
    mode TEXT NOT NULL,
    budget_mode TEXT NOT NULL,
    task_budget_usd REAL,
    max_calls INTEGER NOT NULL,
    execution_path TEXT,
    deliberation_level TEXT,
    policy_version TEXT NOT NULL,
    system_mode TEXT NOT NULL,
    candidate_models_json TEXT NOT NULL DEFAULT '[]',
    excluded_models_json TEXT NOT NULL DEFAULT '{}',
    selection_probabilities_json TEXT NOT NULL DEFAULT '{}',
    is_exploration INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open',
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS calls (
    call_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    task_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    role TEXT NOT NULL,
    phase TEXT NOT NULL,
    model_id TEXT NOT NULL,
    model_version TEXT,
    selection_probability REAL,
    is_exploration INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_tokens INTEGER,
    cached_tokens INTEGER,
    cost_usd REAL,
    cost_is_estimated INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER,
    protocol_valid INTEGER,
    compliance_layer TEXT,
    error_kind TEXT,
    notes TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
);

CREATE TABLE IF NOT EXISTS budget_reservations (
    reservation_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    call_id TEXT,
    model_id TEXT NOT NULL,
    reserved_usd REAL NOT NULL,
    settled_usd REAL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
);

CREATE TABLE IF NOT EXISTS evidence_items (
    evidence_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    priority TEXT NOT NULL,
    claim TEXT NOT NULL,
    source TEXT NOT NULL,
    origin_id TEXT NOT NULL,
    stance TEXT NOT NULL,
    participant_id TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
);

CREATE TABLE IF NOT EXISTS deliberation_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    from_state TEXT NOT NULL,
    to_state TEXT NOT NULL,
    reason TEXT NOT NULL,
    evidence_ref TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
);

CREATE TABLE IF NOT EXISTS outcomes (
    task_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    verification_type TEXT NOT NULL,
    first_pass_success INTEGER,
    rework_required INTEGER,
    positive_correction INTEGER,
    negative_flip INTEGER,
    protocol_violation INTEGER NOT NULL DEFAULT 0,
    experiment_group TEXT,
    summary TEXT NOT NULL DEFAULT '',
    recorded_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
);

CREATE TABLE IF NOT EXISTS attributions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    participant_id TEXT NOT NULL,
    role TEXT NOT NULL,
    model_id TEXT NOT NULL,
    contribution TEXT NOT NULL,
    evidence_ref TEXT,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
);

CREATE TABLE IF NOT EXISTS shadow_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    baseline_policy_version TEXT NOT NULL,
    candidate_policy_version TEXT NOT NULL,
    baseline_recommendation_json TEXT NOT NULL,
    candidate_recommendation_json TEXT NOT NULL,
    differs INTEGER NOT NULL,
    diff_summary TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id)
);

CREATE TABLE IF NOT EXISTS policy_versions (
    version TEXT PRIMARY KEY,
    parent_version TEXT,
    status TEXT NOT NULL,
    policy_json TEXT NOT NULL,
    evaluation_json TEXT,
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoints (
    checkpoint_key TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    task_id TEXT,
    severity TEXT NOT NULL,
    detail TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS experiment_runs (
    run_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    budget_usd REAL,
    spent_usd REAL NOT NULL DEFAULT 0.0,
    groups_json TEXT NOT NULL DEFAULT '[]',
    config_json TEXT NOT NULL DEFAULT '{}',
    summary_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS experiment_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    experiment_group TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    task_id TEXT,
    cost_usd REAL,
    latency_ms INTEGER,
    success INTEGER,
    protocol_violation INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(run_id, case_id, experiment_group),
    FOREIGN KEY(run_id) REFERENCES experiment_runs(run_id)
);

CREATE INDEX IF NOT EXISTS idx_calls_task ON calls(task_id);
CREATE INDEX IF NOT EXISTS idx_calls_model ON calls(model_id);
CREATE INDEX IF NOT EXISTS idx_tasks_class ON tasks(task_class);
CREATE INDEX IF NOT EXISTS idx_attributions_model ON attributions(model_id);
CREATE INDEX IF NOT EXISTS idx_outcomes_status ON outcomes(status);
CREATE INDEX IF NOT EXISTS idx_exp_items_run ON experiment_items(run_id, status);

CREATE TABLE IF NOT EXISTS experiences (
    event_id TEXT PRIMARY KEY,
    task_class TEXT NOT NULL,
    role TEXT NOT NULL,
    model_id TEXT NOT NULL,
    verification TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS autonomy_decisions (
    decision_id TEXT PRIMARY KEY,
    task_id TEXT,
    created_at TEXT NOT NULL,
    decision_type TEXT NOT NULL,
    autonomy_level TEXT NOT NULL,
    deliberation_level TEXT NOT NULL,
    autonomy_mode TEXT NOT NULL,
    risk_level TEXT NOT NULL,
    reversible INTEGER NOT NULL,
    user_interruption INTEGER NOT NULL,
    requires_authorization INTEGER NOT NULL DEFAULT 0,
    decision_source TEXT NOT NULL,
    verification_type TEXT NOT NULL DEFAULT 'none',
    outcome TEXT NOT NULL DEFAULT 'unverified',
    user_override INTEGER,
    unauthorized_action INTEGER NOT NULL DEFAULT 0,
    model_ids_json TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS host_telemetry_events (
    event_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    event_type TEXT NOT NULL,
    thread_id TEXT,
    parent_thread_id TEXT,
    prompt_id TEXT,
    model TEXT,
    model_provider TEXT,
    canonical_model_id TEXT,
    attempt INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_creation_tokens INTEGER,
    turn_time_ms INTEGER,
    status TEXT,
    depth INTEGER,
    is_resumed INTEGER,
    cost_usd REAL,
    session_anchor TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    imported_at TEXT NOT NULL,
    linked_task_id TEXT,
    linked_call_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_host_tel_thread ON host_telemetry_events(thread_id);
CREATE INDEX IF NOT EXISTS idx_host_tel_type ON host_telemetry_events(event_type);

""" + INTELLIGENCE_SCHEMA_SQL

# Never attach a foreign key to a legacy table before its primary key is migrated.
OBSERVATIONS_SQL = """
CREATE TABLE IF NOT EXISTS experience_observations (
    event_id TEXT PRIMARY KEY,
    duration_ms INTEGER,
    duration_source TEXT,
    timeout INTEGER,
    retry_count INTEGER,
    complexity TEXT,
    verification_source TEXT,
    error_kind TEXT,
    context_bucket TEXT,
    FOREIGN KEY(event_id) REFERENCES experiences(event_id)
);
"""

EVENT_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_MODEL_ID_SEPARATORS = frozenset("._:/-")
EXPECTED_EXPERIENCES_COLUMNS = (
    "event_id",
    "task_class",
    "role",
    "model_id",
    "verification",
    "created_at",
)
LEGACY_EXPERIENCES_COLUMNS = (
    "experience_key",
    "task_class",
    "role",
    "model_id",
    "verification",
    "created_at",
)
EXPERIENCE_OBSERVATION_COLUMNS = (
    "duration_ms",
    "duration_source",
    "timeout",
    "retry_count",
    "complexity",
    "verification_source",
    "error_kind",
    "context_bucket",
)


class SchemaIncompatibleError(RuntimeError):
    """Raised when an existing SQLite ledger schema is incompatible or requires migration."""


def is_valid_experience_model_id(value: str) -> bool:
    """Accept exact model IDs built from Unicode letters/digits and `._:/-` separators.

    Rejects empty values, anything longer than 128 characters, leading separators, and any
    Unicode whitespace character anywhere in the value, so free text can never be stored.
    """
    if not value or len(value) > 128:
        return False
    if any(ch.isspace() for ch in value):
        return False
    if not value[0].isalnum():
        return False
    return all(ch.isalnum() or ch in _MODEL_ID_SEPARATORS for ch in value)


class SecretDetectedError(ValueError):
    """Raised when text scheduled for persistence appears to contain a secret."""


def assert_no_secret(text: str, field_name: str = "text") -> None:
    if not text:
        return
    for pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            raise SecretDetectedError(
                f"Refusing to persist potential secret detected in '{field_name}'"
            )


def assert_no_secret_in_value(value: Any, field_name: str = "payload") -> None:
    """Recursively screen nested dicts/lists/strings before persisting JSON."""
    if value is None:
        return
    if isinstance(value, str):
        assert_no_secret(value, field_name)
    elif isinstance(value, dict):
        for k, v in value.items():
            assert_no_secret(str(k), f"{field_name}.key")
            assert_no_secret_in_value(v, f"{field_name}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            assert_no_secret_in_value(item, f"{field_name}[{idx}]")


def _degradation_marker(reason_code: str) -> Dict[str, Any]:
    """Non-sensitive placeholder persisted in place of unusable auxiliary data."""
    return {"_persistence": "degraded", "_reason_code": reason_code}


def sanitize_text_for_persistence(
    text: Optional[str],
    field_name: str,
) -> Tuple[Optional[str], Optional[str]]:
    """Return `(safe_text, degradation_note)` without ever retaining unscreened content.

    Financial settlement must not be rolled back because a free-text field failed secret
    screening. The original text is discarded and replaced by a fixed marker that names the
    field only, so no secret material is persisted.
    """
    if text is None:
        return None, None
    if type(text) is not str:
        return (
            f"[omitted: invalid type for {field_name}]",
            f"{field_name} omitted: expected string.",
        )
    if not text:
        return text, None
    try:
        text.encode("utf-8")
        assert_no_secret(text, field_name)
    except UnicodeError:
        return None, f"{field_name} omitted: invalid UTF-8."
    except SecretDetectedError:
        return (
            f"[omitted: potential secret detected in {field_name}]",
            f"{field_name} omitted after secret screening.",
        )
    return text, None


def _experiment_flag(value: Any) -> Optional[bool]:
    if type(value) in (bool, int) and value in (0, 1):
        return bool(value)
    if type(value) is str:
        return {"true": True, "false": False, "1": True, "0": False,
                "yes": True, "no": False}.get(value.strip().lower())
    return None


def _experiment_fields(task_id, latency, success, violation, message, result):
    """Prepare SQLite values once, without invoking arbitrary truth conversions."""
    notes = []
    message, note = sanitize_text_for_persistence(message, "experiment_item.error_message")
    if note:
        notes.append(note)
    task_id, note = sanitize_text_for_persistence(task_id, "experiment_item.task_id")
    if note:
        task_id = None
        notes.append(note)
    if latency is not None and not (type(latency) is int and 0 <= latency < 2**63):
        latency = None
        notes.append("Invalid latency_ms omitted.")
    score = _experiment_flag(success)
    flag = _experiment_flag(violation)
    if success is not None and score is None:
        notes.append("Invalid success omitted.")
    if flag is None:
        notes.append("Invalid protocol_violation; observation excluded.")
        score = None
    encoded = None
    if result is not None:
        try:
            encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
            encoded.encode("utf-8")
            # Screen the exact snapshot that will be bound, not the mutable input.
            assert_no_secret_in_value(json.loads(encoded), "experiment_item.result")
        except Exception as exc:
            reason = "secret_detected" if isinstance(exc, SecretDetectedError) else "not_json_serializable"
            encoded = json.dumps(_degradation_marker(reason))
            notes.append("experiment_item.result omitted: " + reason)
    if notes:
        message = " ".join([message or "", *notes]).strip()
    return task_id, latency, score, flag, message, encoded, notes


class Ledger:
    """Thin transactional wrapper over SQLite."""

    def __init__(self, db_path: Optional[Path] = None, *, read_only: bool = False) -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
        self._read_only = read_only
        if read_only:
            if not self.db_path.exists():
                raise FileNotFoundError(f"Ledger database does not exist: {self.db_path}")
            uri = self.db_path.resolve().as_uri() + "?mode=ro"
            self._conn = sqlite3.connect(
                uri,
                uri=True,
                timeout=10.0,
                isolation_level=None,
            )
        else:
            if str(self.db_path) != ":memory:":
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(
                str(self.db_path),
                timeout=10.0,
                isolation_level=None,
            )
        self._conn.row_factory = sqlite3.Row
        self._tx_depth = 0
        self._conn.execute("PRAGMA busy_timeout = 5000;")
        self._conn.execute("PRAGMA foreign_keys = ON;")
        if not read_only:
            self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.execute("PRAGMA synchronous = FULL;")
            self.init_schema()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Re-entrant IMMEDIATE write transaction with bounded SQLITE_BUSY backoff."""
        if self._tx_depth > 0:
            self._tx_depth += 1
            try:
                yield
            finally:
                self._tx_depth -= 1
            return

        delay = 0.005
        for attempt in range(25):
            try:
                self._conn.execute("BEGIN IMMEDIATE;")
                break
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt < 24:
                    time.sleep(delay)
                    delay = min(delay * 1.5, 0.1)
                    continue
                raise

        self._tx_depth = 1
        try:
            yield
            self._conn.execute("COMMIT;")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK;")
            raise
        finally:
            self._tx_depth = 0

    def init_schema(self) -> None:
        self._conn.executescript(SCHEMA_SQL)
        exp_cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(experiences);").fetchall()
        }
        if "event_id" in exp_cols:
            self._conn.execute(OBSERVATIONS_SQL)
        if "model_id" in exp_cols:
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_experiences_model ON experiences(model_id);"
            )
        migrate_intelligence_columns(self._conn)
        IntelligenceStore(self._conn).backfill_model_kinds()
        current_ver = self._conn.execute("PRAGMA user_version;").fetchone()[0]
        if current_ver < SCHEMA_VERSION:
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Ledger":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def health_check(self) -> Tuple[bool, str]:
        try:
            row = self._conn.execute("PRAGMA integrity_check;").fetchone()
            status = row[0] if row else "unknown"
            return (status == "ok", str(status))
        except sqlite3.Error as exc:
            return (False, str(exc))

    def inspect_schema_compatibility(self) -> Dict[str, Any]:
        """Inspect SQLite schema compatibility without mutating the database."""
        user_version = int(self._conn.execute("PRAGMA user_version;").fetchone()[0])
        issues: List[str] = []
        migrations_available: List[str] = []

        if user_version > SCHEMA_VERSION:
            issues.append(
                f"Ledger user_version ({user_version}) is newer than supported schema version ({SCHEMA_VERSION})."
            )

        exp_exists = (
            self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='experiences'"
            ).fetchone()
            is not None
        )
        exp_info: Dict[str, Any]
        if not exp_exists:
            exp_info = {
                "exists": False,
                "status": "absent",
                "columns": [],
                "primary_key": [],
                "row_count": 0,
            }
        else:
            cols_rows = self._conn.execute("PRAGMA table_info(experiences);").fetchall()
            columns = [str(r["name"]) for r in cols_rows]
            pk_cols = [
                str(r["name"])
                for r in sorted(
                    (r for r in cols_rows if int(r["pk"]) > 0),
                    key=lambda r: int(r["pk"]),
                )
            ]
            row_count = int(
                self._conn.execute("SELECT COUNT(*) AS cnt FROM experiences").fetchone()["cnt"]
            )
            col_set = set(columns)
            if set(EXPECTED_EXPERIENCES_COLUMNS).issubset(col_set) and pk_cols == ["event_id"]:
                exp_status = "compatible"
            elif (
                "event_id" not in col_set
                and set(LEGACY_EXPERIENCES_COLUMNS).issubset(col_set)
            ):
                exp_status = "legacy_experience_key"
                migrations_available.append("experiences_experience_key_to_event_id")
                issues.append(
                    "Table 'experiences' uses legacy primary key 'experience_key' instead of 'event_id'; "
                    "run 'car migrate' to back up and upgrade the ledger."
                )
            else:
                exp_status = "incompatible"
                issues.append(
                    f"Table 'experiences' has incompatible schema (columns={columns}, primary_key={pk_cols}); "
                    f"expected columns {list(EXPECTED_EXPERIENCES_COLUMNS)} with primary key ['event_id']."
                )
            exp_info = {
                "exists": True,
                "status": exp_status,
                "columns": columns,
                "primary_key": pk_cols,
                "row_count": row_count,
            }

        if user_version > SCHEMA_VERSION or exp_info["status"] == "incompatible":
            schema_status = "incompatible"
        elif migrations_available:
            schema_status = "migration_required"
        else:
            schema_status = "compatible"

        return {
            "schema_compatible": schema_status == "compatible",
            "schema_status": schema_status,
            "user_version": user_version,
            "expected_schema_version": SCHEMA_VERSION,
            "issues": issues,
            "migrations_available": migrations_available,
            "tables": {
                "experiences": exp_info,
            },
        }

    def backup_to(self, backup_path: Path) -> Path:
        """Create a standalone, consistent SQLite backup using the online backup API."""
        target = Path(backup_path)
        if target.exists():
            raise FileExistsError(f"Backup path already exists: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        dst = sqlite3.connect(str(target), timeout=10.0)
        try:
            self._conn.backup(dst)
            dst.execute("PRAGMA journal_mode = DELETE;")
            dst.commit()
            check_row = dst.execute("PRAGMA integrity_check;").fetchone()
            if not check_row or check_row[0] != "ok":
                raise SchemaIncompatibleError(
                    f"Backup integrity check failed: {check_row[0] if check_row else 'unknown'}"
                )
        except Exception:
            dst.close()
            if target.exists():
                target.unlink()
            raise
        else:
            dst.close()
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        return target

    @staticmethod
    def _legacy_experience_key_to_event_id(legacy_key: str) -> str:
        if EVENT_ID_PATTERN.match(legacy_key):
            return legacy_key
        return hashlib.sha256(f"legacy_experience_key:{legacy_key}".encode("utf-8")).hexdigest()[:32]

    def migrate_schema(
        self,
        backup_dir: Optional[Path] = None,
        *,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Safely migrate known legacy ledger schemas with mandatory pre-migration backup."""
        pre_info = self.inspect_schema_compatibility()
        if pre_info["schema_status"] == "compatible":
            return {
                "status": "up_to_date",
                "migrated": False,
                "dry_run": dry_run,
                "backup_path": None,
                "migrations_applied": [],
                "rows_migrated": 0,
                "schema": pre_info,
            }
        if pre_info["schema_status"] == "incompatible":
            raise SchemaIncompatibleError(
                "; ".join(pre_info["issues"]) or "Ledger schema is incompatible and cannot be auto-migrated."
            )
        if dry_run:
            return {
                "status": "migration_required",
                "migrated": False,
                "dry_run": True,
                "backup_path": None,
                "planned_migrations": list(pre_info["migrations_available"]),
                "schema": pre_info,
            }
        if self._read_only:
            raise SchemaIncompatibleError("Cannot migrate a ledger opened in read-only mode.")
        ok, detail = self.health_check()
        if not ok:
            raise SchemaIncompatibleError(
                f"Refusing to migrate ledger that failed SQLite integrity_check: {detail}"
            )

        backup_path: Optional[Path] = None
        if str(self.db_path) != ":memory:":
            target_dir = Path(backup_dir) if backup_dir is not None else (self.db_path.parent / "backups")
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup_path = self.backup_to(
                target_dir / f"{self.db_path.stem}_pre_migrate_{stamp}_{secrets.token_hex(4)}.sqlite3"
            )

        migrations_applied: List[str] = []
        rows_migrated = 0
        with self.transaction():
            current = self.inspect_schema_compatibility()
            if current["tables"]["experiences"]["status"] == "legacy_experience_key":
                legacy_rows = self._conn.execute(
                    """
                    SELECT experience_key, task_class, role, model_id, verification, created_at
                    FROM experiences
                    ORDER BY created_at ASC, experience_key ASC
                    """
                ).fetchall()
                self._conn.execute("DROP TABLE IF EXISTS experiences__migrating;")
                self._conn.execute(
                    """
                    CREATE TABLE experiences__migrating (
                        event_id TEXT PRIMARY KEY,
                        task_class TEXT NOT NULL,
                        role TEXT NOT NULL,
                        model_id TEXT NOT NULL,
                        verification TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    """
                )
                seen_ids: set = set()
                for row in legacy_rows:
                    event_id = self._legacy_experience_key_to_event_id(str(row["experience_key"]))
                    if event_id in seen_ids:
                        raise SchemaIncompatibleError(
                            f"Migration aborted due to derived event_id collision for legacy key {row['experience_key']!r}."
                        )
                    seen_ids.add(event_id)
                    self._conn.execute(
                        """
                        INSERT INTO experiences__migrating (
                            event_id, task_class, role, model_id, verification, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            event_id,
                            row["task_class"],
                            row["role"],
                            row["model_id"],
                            row["verification"],
                            row["created_at"],
                        ),
                    )
                    rows_migrated += 1
                self._conn.execute("DROP TABLE experiences;")
                self._conn.execute("ALTER TABLE experiences__migrating RENAME TO experiences;")
                self._conn.execute(OBSERVATIONS_SQL)
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_experiences_model ON experiences(model_id);"
                )
                migrations_applied.append("experiences_experience_key_to_event_id")

        post_ok, post_detail = self.health_check()
        post_info = self.inspect_schema_compatibility()
        if not post_ok or not post_info["schema_compatible"]:
            raise SchemaIncompatibleError(
                f"Post-migration verification failed (integrity={post_detail}, status={post_info['schema_status']})."
            )
        rollback_hint = (
            f"Restore '{backup_path}' over '{self.db_path}' (removing any -wal/-shm sidecars while car is idle)."
            if backup_path is not None
            else None
        )
        return {
            "status": "migrated",
            "migrated": True,
            "dry_run": False,
            "backup_path": str(backup_path) if backup_path is not None else None,
            "rollback_hint": rollback_hint,
            "migrations_applied": migrations_applied,
            "rows_migrated": rows_migrated,
            "ledger_integrity_ok": post_ok,
            "schema": post_info,
        }

    def record_task(
        self,
        task_id: str,
        task_class: str,
        risk_level: str,
        reversible: bool,
        mode: str,
        budget_mode: str,
        max_calls: int,
        policy_version: str,
        system_mode: str,
        summary: str = "",
        task_budget_usd: Optional[float] = None,
        execution_path: Optional[str] = None,
        deliberation_level: Optional[str] = None,
        candidate_models: Optional[List[str]] = None,
        excluded_models: Optional[Dict[str, str]] = None,
        selection_probabilities: Optional[Dict[str, float]] = None,
        is_exploration: bool = False,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        assert_no_secret(summary, "summary")
        assert_no_secret_in_value(metadata, "metadata")
        if task_budget_usd is not None and not _is_non_negative_number(task_budget_usd):
            raise BudgetError(f"task_budget_usd must be a finite non-negative number (got {task_budget_usd!r})")
        now = utc_now_iso()
        with self.transaction():
            existing_row = self._conn.execute(
                "SELECT task_budget_usd, candidate_models_json, excluded_models_json, "
                "selection_probabilities_json, is_exploration, metadata_json FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if existing_row is not None:
                is_partial_update = (
                    metadata is None
                    and candidate_models is None
                    and excluded_models is None
                    and selection_probabilities is None
                )
                try:
                    old_meta = json.loads(existing_row["metadata_json"] or "{}")
                    if not isinstance(old_meta, dict):
                        old_meta = {}
                except json.JSONDecodeError:
                    old_meta = {}
                if metadata is None:
                    merged_meta = dict(old_meta)
                else:
                    merged_meta = {**old_meta, **metadata}
                    old_devs = old_meta.get("dispatch_deviations")
                    new_devs = metadata.get("dispatch_deviations")
                    if isinstance(old_devs, list) or isinstance(new_devs, list):
                        by_cid: Dict[str, Dict[str, Any]] = {}
                        for entry in list(old_devs or []) + list(new_devs or []):
                            if isinstance(entry, dict) and entry.get("call_id"):
                                by_cid[str(entry["call_id"])] = entry
                        if by_cid:
                            merged_meta["dispatch_deviations"] = [by_cid[c] for c in sorted(by_cid)]
                    old_snaps = old_meta.get("route_snapshots")
                    new_snaps = metadata.get("route_snapshots")
                    if isinstance(old_snaps, list) or isinstance(new_snaps, list):
                        merged_snaps: List[Dict[str, Any]] = []
                        seen_snap_ids: set = set()
                        for entry in list(old_snaps or []) + list(new_snaps or []):
                            if not isinstance(entry, dict):
                                continue
                            sid = str(entry.get("route_snapshot_id") or "").strip()
                            if sid:
                                if sid in seen_snap_ids:
                                    continue
                                seen_snap_ids.add(sid)
                            merged_snaps.append(entry)
                        if merged_snaps:
                            merged_meta["route_snapshots"] = merged_snaps
                    old_links = old_meta.get("call_route_links")
                    new_links = metadata.get("call_route_links")
                    if isinstance(old_links, dict) or isinstance(new_links, dict):
                        merged_links: Dict[str, str] = {}
                        for src in (old_links, new_links):
                            if isinstance(src, dict):
                                for k, v in src.items():
                                    ks = str(k).strip()
                                    vs = str(v).strip()
                                    if ks and vs:
                                        merged_links[ks] = vs
                        if merged_links:
                            merged_meta["call_route_links"] = merged_links
                metadata = merged_meta

                def _merge_json_col(param_val: Any, raw_old: Any, default_val: Any) -> Any:
                    if param_val is not None:
                        return param_val
                    if raw_old:
                        try:
                            return json.loads(raw_old)
                        except json.JSONDecodeError:
                            pass
                    return default_val

                candidate_models = _merge_json_col(candidate_models, existing_row["candidate_models_json"], [])
                excluded_models = _merge_json_col(excluded_models, existing_row["excluded_models_json"], {})
                selection_probabilities = _merge_json_col(
                    selection_probabilities, existing_row["selection_probabilities_json"], {}
                )
                if task_budget_usd is None and existing_row["task_budget_usd"] is not None:
                    task_budget_usd = existing_row["task_budget_usd"]
                if is_partial_update and existing_row["is_exploration"] is not None:
                    is_exploration = bool(existing_row["is_exploration"])
            self._conn.execute(
                """
                INSERT INTO tasks (
                    task_id, created_at, updated_at, task_class, summary, risk_level,
                    reversible, mode, budget_mode, task_budget_usd, max_calls,
                    execution_path, deliberation_level, policy_version, system_mode,
                    candidate_models_json, excluded_models_json,
                    selection_probabilities_json, is_exploration, status, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    updated_at=excluded.updated_at,
                    summary=CASE WHEN excluded.summary != '' THEN excluded.summary ELSE tasks.summary END,
                    risk_level=excluded.risk_level,
                    reversible=excluded.reversible,
                    mode=excluded.mode,
                    budget_mode=excluded.budget_mode,
                    task_budget_usd=excluded.task_budget_usd,
                    max_calls=excluded.max_calls,
                    execution_path=COALESCE(excluded.execution_path, tasks.execution_path),
                    deliberation_level=COALESCE(excluded.deliberation_level, tasks.deliberation_level),
                    policy_version=excluded.policy_version,
                    system_mode=excluded.system_mode,
                    candidate_models_json=excluded.candidate_models_json,
                    excluded_models_json=excluded.excluded_models_json,
                    selection_probabilities_json=excluded.selection_probabilities_json,
                    is_exploration=excluded.is_exploration,
                    metadata_json=excluded.metadata_json
                """,
                (
                    task_id,
                    now,
                    now,
                    task_class,
                    summary,
                    risk_level,
                    1 if reversible else 0,
                    mode,
                    budget_mode,
                    task_budget_usd,
                    max_calls,
                    execution_path,
                    deliberation_level,
                    policy_version,
                    system_mode,
                    json.dumps(candidate_models or [], ensure_ascii=False),
                    json.dumps(excluded_models or {}, ensure_ascii=False),
                    json.dumps(selection_probabilities or {}, ensure_ascii=False),
                    1 if is_exploration else 0,
                    json.dumps(metadata or {}, ensure_ascii=False),
                ),
            )

    def reserve_budget(
        self,
        reservation_id: str,
        task_id: str,
        model_id: str,
        reserved_usd: float,
        call_id: Optional[str] = None,
        enforce_budget: bool = True,
        pricing: Optional[Dict[str, Any]] = None,
        max_input_tokens: Optional[int] = None,
        max_output_tokens: Optional[int] = None,
        include_reasoning_tokens: Optional[int] = None,
    ) -> BudgetDecision:
        if not _is_non_negative_number(reserved_usd):
            raise BudgetError(f"reserved_usd must be a finite non-negative number (got {reserved_usd!r})")

        with self.transaction():
            snap = self.get_budget_snapshot(task_id)
            unlinked_row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM budget_reservations br
                WHERE br.task_id = ?
                  AND br.status IN ('in_flight', 'held_pending_reconciliation')
                  AND (br.call_id IS NULL OR NOT EXISTS (
                      SELECT 1 FROM calls c WHERE c.call_id = br.call_id
                  ))
                """,
                (task_id,),
            ).fetchone()
            active_unlinked = int(unlinked_row["cnt"]) if unlinked_row else 0
            decision = validate_reservation_request(
                snap,
                reserved_usd=reserved_usd,
                active_unlinked_reservations=active_unlinked,
                pricing=pricing,
                model_id=model_id if pricing is not None else None,
                max_input_tokens=max_input_tokens,
                max_output_tokens=max_output_tokens,
                include_reasoning_tokens=include_reasoning_tokens,
            )
            if enforce_budget and not decision.allowed:
                raise BudgetError(decision.reason)

            now = utc_now_iso()
            self._conn.execute(
                """
                INSERT INTO budget_reservations (
                    reservation_id, task_id, call_id, model_id, reserved_usd,
                    settled_usd, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, NULL, 'in_flight', ?, ?)
                """,
                (reservation_id, task_id, call_id, model_id, round(float(reserved_usd), 8), now, now),
            )
        return decision

    def resolve_reservation(
        self,
        reservation_id: str,
        status: str,
        settled_usd: Optional[float] = None,
        expected_task_id: Optional[str] = None,
        expected_call_id: Optional[str] = None,
    ) -> str:
        """Update reservation according to safe timeout/settlement rules."""
        with self.transaction():
            existing = self._conn.execute(
                "SELECT * FROM budget_reservations WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if not existing:
                raise KeyError(f"Unknown reservation_id: {reservation_id}")

            if expected_task_id is not None and existing["task_id"] != expected_task_id:
                raise BudgetError(
                    f"Reservation '{reservation_id}' belongs to task '{existing['task_id']}', "
                    f"not '{expected_task_id}'"
                )
            if (
                expected_call_id is not None
                and existing["call_id"] is not None
                and existing["call_id"] != expected_call_id
            ):
                raise BudgetError(
                    f"Reservation '{reservation_id}' is bound to call '{existing['call_id']}', "
                    f"not '{expected_call_id}'"
                )

            if settled_usd is not None and not _is_non_negative_number(settled_usd):
                raise BudgetError(f"settled_usd must be a finite non-negative number (got {settled_usd!r})")

            action = reservation_action_on_status(status)
            now = utc_now_iso()
            if action == "release_and_record_actual":
                new_status = "settled"
                if settled_usd is None:
                    linked_call_id = existing["call_id"]
                    if linked_call_id:
                        linked = self._conn.execute(
                            "SELECT cost_usd FROM calls WHERE call_id = ?",
                            (linked_call_id,),
                        ).fetchone()
                        if linked and linked["cost_usd"] is not None:
                            settled_usd = float(linked["cost_usd"])
                    if settled_usd is None:
                        raise BudgetError(
                            "Resolving a reservation as 'settled' requires an explicit non-negative "
                            "settled_usd or a linked call with recorded cost_usd"
                        )
                settled_usd = round(float(settled_usd), 8)
            elif action == "release_full_reservation":
                new_status = "released"
                settled_usd = 0.0
            else:
                new_status = "held_pending_reconciliation"
                if settled_usd is not None:
                    settled_usd = round(float(settled_usd), 8)

            self._conn.execute(
                """
                UPDATE budget_reservations
                SET status = ?, settled_usd = ?, updated_at = ?
                WHERE reservation_id = ?
                """,
                (new_status, settled_usd, now, reservation_id),
            )
        return action

    def reconcile_call(
        self,
        call_id: str,
        cost_usd: Optional[float] = None,
        status: Optional[str] = None,
        cost_is_estimated: Optional[bool] = None,
        input_tokens: Optional[int] = None,
        output_tokens: Optional[int] = None,
        reasoning_tokens: Optional[int] = None,
        cached_tokens: Optional[int] = None,
        notes: Optional[str] = None,
        reservation_id: Optional[str] = None,
        reservation_status: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically reconcile an existing call's actual cost/status and linked reservation."""
        if cost_usd is not None and not _is_non_negative_number(cost_usd):
            raise BudgetError(f"cost_usd must be a finite non-negative number (got {cost_usd!r})")
        if notes is not None:
            assert_no_secret(notes, "reconcile.notes")

        with self.transaction():
            existing = self._conn.execute(
                "SELECT * FROM calls WHERE call_id = ?", (call_id,)
            ).fetchone()
            if not existing:
                raise KeyError(f"Unknown call_id: {call_id}")

            new_cost = round(float(cost_usd), 8) if cost_usd is not None else existing["cost_usd"]
            new_status = status if status is not None else existing["status"]
            new_est = (
                (1 if cost_is_estimated else 0)
                if cost_is_estimated is not None
                else existing["cost_is_estimated"]
            )
            new_in = input_tokens if input_tokens is not None else existing["input_tokens"]
            new_out = output_tokens if output_tokens is not None else existing["output_tokens"]
            new_reas = reasoning_tokens if reasoning_tokens is not None else existing["reasoning_tokens"]
            new_cache = cached_tokens if cached_tokens is not None else existing["cached_tokens"]
            new_notes = notes if notes is not None else existing["notes"]

            self._conn.execute(
                """
                UPDATE calls
                SET cost_usd = ?, status = ?, cost_is_estimated = ?,
                    input_tokens = ?, output_tokens = ?, reasoning_tokens = ?,
                    cached_tokens = ?, notes = ?
                WHERE call_id = ?
                """,
                (
                    new_cost,
                    new_status,
                    new_est,
                    new_in,
                    new_out,
                    new_reas,
                    new_cache,
                    new_notes,
                    call_id,
                ),
            )

            resolved_reservations: List[Dict[str, str]] = []
            target_res_ids: List[str] = []
            if reservation_id:
                target_res_ids.append(reservation_id)
            else:
                linked_rows = self._conn.execute(
                    """
                    SELECT reservation_id FROM budget_reservations
                    WHERE call_id = ? AND status IN ('in_flight', 'held_pending_reconciliation')
                    """,
                    (call_id,),
                ).fetchall()
                target_res_ids.extend(r["reservation_id"] for r in linked_rows)

            for rid in target_res_ids:
                eff_res_status = reservation_status
                if eff_res_status is None:
                    if new_status in ("rejected_before_send", "failed_unbilled_confirmed"):
                        eff_res_status = new_status
                    elif new_cost is not None:
                        eff_res_status = "settled"
                    else:
                        eff_res_status = new_status
                action = self.resolve_reservation(
                    rid,
                    eff_res_status,
                    settled_usd=new_cost if eff_res_status == "settled" else None,
                    expected_task_id=existing["task_id"],
                    expected_call_id=call_id,
                )
                resolved_reservations.append({"reservation_id": rid, "action": action})

            self.log_audit(
                event_type="call_reconciled",
                severity="info",
                task_id=existing["task_id"],
                detail=f"Reconciled call {call_id} (status={new_status}, cost_usd={new_cost})",
                payload={"call_id": call_id, "resolved_reservations": resolved_reservations},
            )

        return {
            "call_id": call_id,
            "task_id": existing["task_id"],
            "status": new_status,
            "cost_usd": new_cost,
            "resolved_reservations": resolved_reservations,
        }

    def record_call(
        self,
        call_id: str,
        task_id: str,
        role: str,
        phase: str,
        model_id: str,
        status: str,
        idempotency_key: Optional[str] = None,
        model_version: Optional[str] = None,
        selection_probability: Optional[float] = None,
        is_exploration: bool = False,
        input_tokens: Optional[int] = None,
        output_tokens: Optional[int] = None,
        reasoning_tokens: Optional[int] = None,
        cached_tokens: Optional[int] = None,
        cost_usd: Optional[float] = None,
        cost_is_estimated: bool = False,
        latency_ms: Optional[int] = None,
        protocol_valid: Optional[bool] = None,
        compliance_layer: Optional[str] = None,
        error_kind: Optional[str] = None,
        notes: str = "",
    ) -> bool:
        """Insert a model call idempotently. Returns False if idempotency_key already exists."""
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        if not isinstance(role, str) or role not in AGENT_ROLES:
            raise ValueError(f"role must be one of {AGENT_ROLES} (got {role!r})")
        if not isinstance(phase, str) or not phase.strip():
            raise ValueError("phase must be a non-empty string")
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError("model_id must be a non-empty string")
        if not isinstance(status, str) or status not in CALL_STATUSES:
            raise ValueError(f"status must be one of {CALL_STATUSES} (got {status!r})")
        if selection_probability is not None:
            if (
                isinstance(selection_probability, bool)
                or not isinstance(selection_probability, (int, float))
                or not math.isfinite(selection_probability)
                or selection_probability < 0.0
                or selection_probability > 1.0
            ):
                raise ValueError(
                    f"selection_probability must be a finite number in [0, 1] (got {selection_probability!r})"
                )
        for field_name, value in (
            ("input_tokens", input_tokens),
            ("output_tokens", output_tokens),
            ("reasoning_tokens", reasoning_tokens),
            ("cached_tokens", cached_tokens),
            ("latency_ms", latency_ms),
        ):
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
                raise ValueError(f"{field_name} must be a non-negative integer (got {value!r})")
        if not isinstance(is_exploration, bool):
            raise ValueError(f"is_exploration must be a bool (got {is_exploration!r})")
        if not isinstance(cost_is_estimated, bool):
            raise ValueError(f"cost_is_estimated must be a bool (got {cost_is_estimated!r})")
        if protocol_valid is not None and not isinstance(protocol_valid, bool):
            raise ValueError(f"protocol_valid must be a bool or None (got {protocol_valid!r})")
        notes = "" if notes is None else str(notes)
        assert_no_secret(notes, "notes")
        if cost_usd is not None and not _is_non_negative_number(cost_usd):
            raise BudgetError(f"cost_usd must be a finite non-negative number (got {cost_usd!r})")
        now = utc_now_iso()
        try:
            with self.transaction():
                self._conn.execute(
                    """
                    INSERT INTO calls (
                        call_id, idempotency_key, task_id, created_at, role, phase,
                        model_id, model_version, selection_probability, is_exploration,
                        status, input_tokens, output_tokens, reasoning_tokens, cached_tokens,
                        cost_usd, cost_is_estimated, latency_ms, protocol_valid,
                        compliance_layer, error_kind, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        call_id,
                        idempotency_key,
                        task_id,
                        now,
                        role,
                        phase,
                        model_id,
                        model_version,
                        selection_probability,
                        1 if is_exploration else 0,
                        status,
                        input_tokens,
                        output_tokens,
                        reasoning_tokens,
                        cached_tokens,
                        cost_usd,
                        1 if cost_is_estimated else 0,
                        latency_ms,
                        None if protocol_valid is None else (1 if protocol_valid else 0),
                        compliance_layer,
                        error_kind,
                        notes,
                    ),
                )
            return True
        except sqlite3.IntegrityError as exc:
            if idempotency_key and "idempotency_key" in str(exc):
                self.log_audit(
                    event_type="idempotent_duplicate_call_skipped",
                    severity="info",
                    task_id=task_id,
                    detail=f"Skipped duplicate call with idempotency_key={idempotency_key}",
                )
                return False
            raise

    def get_budget_snapshot(self, task_id: str, pricing_version: str = "unset") -> BudgetSnapshot:
        task = self._conn.execute(
            "SELECT budget_mode, task_budget_usd, max_calls FROM tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        if not task:
            raise KeyError(f"Unknown task_id: {task_id}")

        call_stats = self._conn.execute(
            """
            SELECT
                COUNT(*) AS cnt,
                COALESCE(SUM(CASE WHEN cost_usd IS NOT NULL THEN cost_usd ELSE 0.0 END), 0.0) AS settled,
                COALESCE(SUM(CASE WHEN cost_usd IS NOT NULL AND cost_is_estimated = 1 THEN cost_usd ELSE 0.0 END), 0.0) AS estimated_cost,
                COALESCE(SUM(CASE WHEN cost_usd IS NOT NULL AND cost_is_estimated = 1 THEN 1 ELSE 0 END), 0) AS estimated_calls,
                COALESCE(SUM(CASE WHEN cost_usd IS NULL AND status IN ('completed', 'timeout', 'unknown') THEN 1 ELSE 0 END), 0) AS unknown_calls
            FROM calls WHERE task_id = ?
            """,
            (task_id,),
        ).fetchone()

        res_row = self._conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN status IN ('in_flight', 'held_pending_reconciliation') THEN reserved_usd ELSE 0.0 END), 0.0) AS reserved,
                COALESCE(SUM(CASE
                    WHEN status = 'settled'
                     AND settled_usd IS NOT NULL
                     AND (
                         call_id IS NULL
                         OR NOT EXISTS (
                             SELECT 1 FROM calls c
                             WHERE c.call_id = budget_reservations.call_id
                               AND c.cost_usd IS NOT NULL
                         )
                     )
                    THEN settled_usd
                    ELSE 0.0
                END), 0.0) AS unlinked_settled
            FROM budget_reservations
            WHERE task_id = ?
            """,
            (task_id,),
        ).fetchone()

        total_settled = float(call_stats["settled"]) + float(res_row["unlinked_settled"])

        return BudgetSnapshot(
            task_id=task_id,
            budget_mode=task["budget_mode"],
            task_budget_usd=task["task_budget_usd"],
            settled_cost_usd=round(total_settled, 8),
            reserved_cost_usd=round(float(res_row["reserved"]), 8),
            unknown_cost_calls=int(call_stats["unknown_calls"]),
            calls_used=int(call_stats["cnt"]),
            max_calls=int(task["max_calls"]),
            pricing_version=pricing_version,
            estimated_cost_usd=round(float(call_stats["estimated_cost"]), 8),
            estimated_cost_calls=int(call_stats["estimated_calls"]),
        )

    def record_transition(
        self,
        task_id: str,
        from_state: str,
        to_state: str,
        reason: str,
        evidence_ref: Optional[str] = None,
    ) -> None:
        assert_no_secret(reason, "transition.reason")
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO deliberation_transitions (
                    task_id, from_state, to_state, reason, evidence_ref, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (task_id, from_state, to_state, reason, evidence_ref, utc_now_iso()),
            )

    def record_outcome(
        self,
        task_id: str,
        status: str,
        verification_type: str = "none",
        first_pass_success: Optional[bool] = None,
        rework_required: Optional[bool] = None,
        positive_correction: Optional[bool] = None,
        negative_flip: Optional[bool] = None,
        protocol_violation: bool = False,
        experiment_group: Optional[str] = None,
        summary: str = "",
    ) -> None:
        if status not in OUTCOME_STATUSES:
            raise ValueError(f"Invalid outcome status: {status}")
        if verification_type not in VERIFICATION_TYPES:
            raise ValueError(f"Invalid verification_type: {verification_type}")
        assert_no_secret(summary, "outcome.summary")
        now = utc_now_iso()
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO outcomes (
                    task_id, status, verification_type, first_pass_success,
                    rework_required, positive_correction, negative_flip,
                    protocol_violation, experiment_group, summary, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    status=excluded.status,
                    verification_type=excluded.verification_type,
                    first_pass_success=excluded.first_pass_success,
                    rework_required=excluded.rework_required,
                    positive_correction=excluded.positive_correction,
                    negative_flip=excluded.negative_flip,
                    protocol_violation=excluded.protocol_violation,
                    experiment_group=COALESCE(excluded.experiment_group, outcomes.experiment_group),
                    summary=excluded.summary,
                    recorded_at=excluded.recorded_at
                """,
                (
                    task_id,
                    status,
                    verification_type,
                    _opt_bool(first_pass_success),
                    _opt_bool(rework_required),
                    _opt_bool(positive_correction),
                    _opt_bool(negative_flip),
                    1 if protocol_violation else 0,
                    experiment_group,
                    summary,
                    now,
                ),
            )
            self._conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE task_id = ?",
                ("closed" if status != "unverified" else "pending_verification", now, task_id),
            )

    def record_attribution(
        self,
        task_id: str,
        participant_id: str,
        role: str,
        model_id: str,
        contribution: str,
        evidence_ref: Optional[str] = None,
        notes: str = "",
    ) -> None:
        if contribution not in CONTRIBUTION_TYPES:
            raise ValueError(f"Invalid contribution type: {contribution}")
        assert_no_secret(notes, "attribution.notes")
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO attributions (
                    task_id, participant_id, role, model_id, contribution,
                    evidence_ref, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    participant_id,
                    role,
                    model_id,
                    contribution,
                    evidence_ref,
                    notes,
                    utc_now_iso(),
                ),
            )

    def record_shadow_comparison(
        self,
        task_id: str,
        baseline_policy_version: str,
        candidate_policy_version: str,
        baseline_recommendation: Dict[str, Any],
        candidate_recommendation: Dict[str, Any],
        diff_summary: str,
    ) -> None:
        differs = baseline_recommendation != candidate_recommendation
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO shadow_logs (
                    task_id, baseline_policy_version, candidate_policy_version,
                    baseline_recommendation_json, candidate_recommendation_json,
                    differs, diff_summary, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    baseline_policy_version,
                    candidate_policy_version,
                    json.dumps(baseline_recommendation, ensure_ascii=False, sort_keys=True),
                    json.dumps(candidate_recommendation, ensure_ascii=False, sort_keys=True),
                    1 if differs else 0,
                    diff_summary,
                    utc_now_iso(),
                ),
            )

    def save_policy_version(
        self,
        version: str,
        parent_version: Optional[str],
        status: str,
        policy: Dict[str, Any],
        description: str = "",
        evaluation: Optional[Dict[str, Any]] = None,
    ) -> None:
        now = utc_now_iso()
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO policy_versions (
                    version, parent_version, status, policy_json, evaluation_json,
                    description, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(version) DO UPDATE SET
                    status=excluded.status,
                    policy_json=excluded.policy_json,
                    evaluation_json=COALESCE(excluded.evaluation_json, policy_versions.evaluation_json),
                    description=excluded.description,
                    updated_at=excluded.updated_at
                """,
                (
                    version,
                    parent_version,
                    status,
                    json.dumps(policy, ensure_ascii=False),
                    json.dumps(evaluation, ensure_ascii=False) if evaluation is not None else None,
                    description,
                    now,
                    now,
                ),
            )

    def get_policy_version(self, version: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM policy_versions WHERE version = ?", (version,)
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["policy"] = json.loads(result.pop("policy_json"))
        raw_eval = result.pop("evaluation_json")
        result["evaluation"] = json.loads(raw_eval) if raw_eval else None
        return result

    def list_policy_versions(self) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT version, parent_version, status, description, created_at, updated_at FROM policy_versions ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def save_checkpoint(
        self, checkpoint_key: str, task_id: str, stage: str, payload: Dict[str, Any]
    ) -> None:
        assert_no_secret_in_value(payload, "checkpoint.payload")
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO checkpoints (checkpoint_key, task_id, stage, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(checkpoint_key) DO UPDATE SET
                    stage=excluded.stage,
                    payload_json=excluded.payload_json,
                    updated_at=excluded.updated_at
                """,
                (checkpoint_key, task_id, stage, json.dumps(payload, ensure_ascii=False), utc_now_iso()),
            )

    def get_checkpoint(self, checkpoint_key: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM checkpoints WHERE checkpoint_key = ?", (checkpoint_key,)
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        data["payload"] = json.loads(data.pop("payload_json"))
        return data

    def list_incomplete_tasks(self) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT task_id, task_class, status, budget_mode, execution_path,
                   deliberation_level, updated_at
            FROM tasks
            WHERE status IN ('open', 'pending_verification')
            ORDER BY updated_at DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def list_held_reservations(self) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT br.*, c.call_id AS _joined_call_id, c.status AS call_state
            FROM budget_reservations br
            LEFT JOIN calls c ON c.call_id = br.call_id
            WHERE br.status IN ('in_flight', 'held_pending_reconciliation')
            ORDER BY br.updated_at ASC
            """
        ).fetchall()
        results: List[Dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            joined_call_id = item.pop("_joined_call_id", None)
            explicit = item.get("reservation_class")
            if not (isinstance(explicit, str) and explicit.strip()):
                if item.get("status") == "held_pending_reconciliation":
                    item["reservation_class"] = "held_pending"
                elif item.get("call_id") is None:
                    item["reservation_class"] = "orphaned_unlinked"
                elif joined_call_id is None:
                    item["reservation_class"] = "orphaned_missing_call"
                elif item.get("call_state") in TERMINAL_CALL_STATUSES:
                    item["reservation_class"] = "orphaned_terminal_call"
                else:
                    item["reservation_class"] = "in_progress_linked"
            results.append(item)
        return results

    def log_audit(
        self,
        event_type: str,
        severity: str,
        detail: str,
        task_id: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        assert_no_secret(detail, "audit.detail")
        assert_no_secret_in_value(payload, "audit.payload")
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO audit_events (event_type, task_id, severity, detail, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event_type,
                    task_id,
                    severity,
                    detail,
                    json.dumps(payload or {}, ensure_ascii=False),
                    utc_now_iso(),
                ),
            )

    def list_tasks_with_outcomes(
        self, task_class: Optional[str] = None, limit: Optional[int] = 200
    ) -> List[Dict[str, Any]]:
        query = """
            SELECT
                t.*,
                o.status AS outcome_status,
                o.verification_type,
                o.first_pass_success,
                o.rework_required,
                o.positive_correction,
                o.negative_flip,
                o.protocol_violation,
                o.experiment_group,
                o.summary AS outcome_summary,
                o.recorded_at AS outcome_recorded_at
            FROM tasks t
            LEFT JOIN outcomes o ON o.task_id = t.task_id
        """
        params: List[Any] = []
        if task_class:
            query += " WHERE t.task_class = ?"
            params.append(task_class)
        query += " ORDER BY t.created_at DESC, t.rowid DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def list_calls(
        self,
        task_id: Optional[str] = None,
        model_id: Optional[str] = None,
        limit: Optional[int] = 500,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        if model_id:
            clauses.append("model_id = ?")
            params.append(model_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        query = f"SELECT * FROM calls{where} ORDER BY created_at DESC, rowid DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        rows = self._conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    def list_attributions(self, model_id: Optional[str] = None) -> List[Dict[str, Any]]:
        if model_id:
            rows = self._conn.execute(
                """
                SELECT a.*, t.task_class, o.verification_type
                FROM attributions a
                JOIN tasks t ON t.task_id = a.task_id
                LEFT JOIN outcomes o ON o.task_id = a.task_id
                WHERE a.model_id = ?
                ORDER BY a.created_at DESC, a.id DESC
                """,
                (model_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT a.*, t.task_class, o.verification_type
                FROM attributions a
                JOIN tasks t ON t.task_id = a.task_id
                LEFT JOIN outcomes o ON o.task_id = a.task_id
                ORDER BY a.created_at DESC, a.id DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def list_audit_events(self, limit: int = 100) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM audit_events ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def latest_audit_event(self, event_type: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM audit_events WHERE event_type = ? ORDER BY id DESC LIMIT 1",
            (event_type,),
        ).fetchone()
        return dict(row) if row else None

    # --- Experiment runs & items (Schema v2) ---

    def create_experiment_run(
        self,
        run_id: str,
        name: str,
        groups: List[str],
        budget_usd: Optional[float] = None,
        config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        assert_no_secret(name, "experiment.name")
        assert_no_secret_in_value(config, "experiment.config")
        if budget_usd is not None and not _is_non_negative_number(budget_usd):
            raise BudgetError(f"experiment budget_usd must be finite non-negative (got {budget_usd!r})")
        now = utc_now_iso()
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO experiment_runs (
                    run_id, name, status, budget_usd, spent_usd, groups_json,
                    config_json, summary_json, created_at, updated_at
                ) VALUES (?, ?, 'pending', ?, 0.0, ?, ?, NULL, ?, ?)
                """,
                (
                    run_id,
                    name,
                    budget_usd,
                    json.dumps(list(groups), ensure_ascii=False),
                    json.dumps(config or {}, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return self.get_experiment_run(run_id)  # type: ignore[return-value]

    def get_experiment_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM experiment_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        data["groups"] = json.loads(data.pop("groups_json"))
        data["config"] = json.loads(data.pop("config_json"))
        raw_summary = data.pop("summary_json")
        data["summary"] = json.loads(raw_summary) if raw_summary else None
        return data

    def list_experiment_runs(self, limit: int = 50) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM experiment_runs ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        results = []
        for row in rows:
            data = dict(row)
            data["groups"] = json.loads(data.pop("groups_json"))
            data["config"] = json.loads(data.pop("config_json"))
            raw_summary = data.pop("summary_json")
            data["summary"] = json.loads(raw_summary) if raw_summary else None
            results.append(data)
        return results

    def get_authoritative_policy(self) -> Optional[Dict[str, Any]]:
        """Return authoritative policy metadata & body from SQLite (audit-backed).

        Returns None only when no authoritative policy exists yet. If an audit event
        references a version whose policy_versions row is missing or corrupted, returns
        a dict with `policy=None` and a non-empty `error` so callers can fail closed.
        """
        row = self._conn.execute(
            """
            SELECT event_type, payload_json FROM audit_events
            WHERE event_type IN ('policy_activated', 'policy_rolled_back', 'policy_pricing_updated', 'policy_model_tiers_updated', 'policy_role_denylist_updated', 'policy_autonomy_updated')
            ORDER BY id DESC LIMIT 1
            """
        ).fetchone()
        target_ver: Optional[str] = None
        source = "policy_versions"
        if row:
            try:
                payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
            except json.JSONDecodeError as exc:
                return {
                    "version": None,
                    "policy": None,
                    "source": "audit_event",
                    "error": f"Corrupted audit payload for {row['event_type']}: {exc}",
                }
            if isinstance(payload, dict):
                key = "target_version" if row["event_type"] == "policy_rolled_back" else "version"
                ver = payload.get(key)
                if ver:
                    target_ver = str(ver)
                    source = "audit_event"

        if target_ver is not None:
            pv_row = self._conn.execute(
                "SELECT version, policy_json FROM policy_versions WHERE version = ?",
                (target_ver,),
            ).fetchone()
            if not pv_row:
                return {
                    "version": target_ver,
                    "policy": None,
                    "source": source,
                    "error": f"Authoritative policy version '{target_ver}' missing from policy_versions table.",
                }
        else:
            pv_row = self._conn.execute(
                "SELECT version, policy_json FROM policy_versions WHERE status = 'active' ORDER BY updated_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
            if not pv_row:
                return None

        ver_str = str(pv_row["version"])
        try:
            policy_obj = json.loads(pv_row["policy_json"])
        except json.JSONDecodeError as exc:
            return {
                "version": ver_str,
                "policy": None,
                "source": source,
                "error": f"Authoritative policy JSON for '{ver_str}' corrupted: {exc}",
            }
        if not isinstance(policy_obj, dict):
            return {
                "version": ver_str,
                "policy": None,
                "source": source,
                "error": f"Authoritative policy JSON for '{ver_str}' is not a JSON object.",
            }
        return {
            "version": ver_str,
            "policy": policy_obj,
            "source": source,
            "error": None,
        }

    def _refresh_experiment_run_status_locked(
        self,
        run_id: str,
        *,
        budget_violation: bool = False,
        budget_exhausted: bool = False,
    ) -> str:
        rows = self._conn.execute(
            "SELECT status FROM experiment_items WHERE run_id = ?",
            (run_id,),
        ).fetchall()
        status = compute_experiment_run_status(
            [{"status": str(r["status"])} for r in rows],
            budget_violation=budget_violation,
            budget_exhausted=budget_exhausted,
        )
        self._conn.execute(
            "UPDATE experiment_runs SET status = ?, updated_at = ? WHERE run_id = ?",
            (status, utc_now_iso(), run_id),
        )
        return status

    def experiment_balance_matches(self, run_id: str) -> bool:
        row = self._conn.execute("SELECT spent_usd FROM experiment_runs WHERE run_id=?", (run_id,)).fetchone()
        if not row or not _is_non_negative_number(row[0]):
            return False
        total = 0
        try:
            for status, cost, raw, attempts in self._conn.execute(
                "SELECT status, cost_usd, payload_json, attempts FROM experiment_items WHERE run_id=?", (run_id,)
            ):
                if status in ("running", "cost_unreconciled"):
                    payload = json.loads(raw)
                    if "_active_reservation" in payload:
                        reservation = payload["_active_reservation"]
                        if reservation.get("attempt", attempts) != attempts:
                            return False
                        cost = reservation["reserved_usd"]
                    else:
                        cost = payload.get("max_cost_usd", payload.get("cost_upper_bound_usd"))
                elif status not in ("completed", "cost_overrun") and cost is None:
                    continue
                if not _is_non_negative_number(cost):
                    return False
                total += usd_to_units(cost)
            return total == usd_to_units(row[0])
        except (ValueError, TypeError, AttributeError, KeyError, OverflowError, RecursionError):
            return False

    @contextmanager
    def guard_experiment_settlement(self, run_id, case_id, group, attempt):
        """After a failed transaction retain the reservation and block new claims until reconciliation."""
        try:
            yield
        except BaseException:
            with self.transaction():
                self._conn.execute(
                    "UPDATE experiment_items SET status='cost_unreconciled', error_message='settlement_failed' "
                    "WHERE run_id=? AND case_id=? AND experiment_group=? AND attempts=? AND status='running'",
                    (run_id, case_id, group, attempt),
                )
                self._refresh_experiment_run_status_locked(run_id)
            raise

    def _store_experiment_observation(self, key, task_id, latency, score, result_json, notes):
        self._conn.execute("SAVEPOINT experiment_observation")
        try:
            self._conn.execute(
                "UPDATE experiment_items SET task_id=?, latency_ms=?, success=?, result_json=? "
                "WHERE run_id=? AND case_id=? AND experiment_group=?",
                (task_id, latency, score, result_json, *key),
            )
        except (sqlite3.Error, OverflowError, UnicodeError):
            self._conn.execute("ROLLBACK TO experiment_observation")
            notes.append("Observation unavailable.")
            self._conn.execute(
                "UPDATE experiment_items SET error_message=COALESCE(error_message, '') || ' [observation_missing]' "
                "WHERE run_id=? AND case_id=? AND experiment_group=?", key,
            )
        self._conn.execute("RELEASE experiment_observation")

    def _experiment_audit(self, key, **event):
        # Keep recoverable audit errors local to the savepoint. A lost outer
        # transaction must still propagate to the settlement guard.
        self._conn.execute("SAVEPOINT experiment_audit")
        try:
            self.log_audit(**event)
        except Exception:
            self._conn.execute("ROLLBACK TO experiment_audit")
            self._conn.execute(
                "UPDATE experiment_items SET error_message=COALESCE(error_message, '') || ' [audit_missing]' "
                "WHERE run_id=? AND case_id=? AND experiment_group=?", key,
            )
        self._conn.execute("RELEASE experiment_audit")

    def try_claim_experiment_item(
        self,
        run_id: str,
        case_id: str,
        experiment_group: str,
        reserve_usd: float,
        max_retries: int = 1,
        skip_statuses: Optional[Sequence[str]] = None,
    ) -> Tuple[str, int, float, Optional[float]]:
        """Atomically claim an experiment item and reserve its cost upper bound in one transaction.

        Persists `_active_reservation` inside `payload_json` bound to `attempts`, so later
        settlement/reconciliation cannot release an arbitrary caller-supplied amount.
        """
        if not _is_non_negative_number(reserve_usd):
            raise BudgetError(
                f"reserve_usd must be finite non-negative (got {reserve_usd!r})"
            )
        reserve_units = usd_to_units(float(reserve_usd))
        reserve_rounded = units_to_usd(reserve_units)
        eff_skip = set(
            skip_statuses
            if skip_statuses is not None
            else (
                "completed",
                "budget_blocked",
                "cost_unknown",
                "cost_unreconciled",
                "cost_overrun",
                "running",
            )
        )
        now = utc_now_iso()
        with self.transaction():
            run_row = self._conn.execute(
                "SELECT budget_usd, spent_usd FROM experiment_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if not run_row:
                raise KeyError(f"Unknown experiment run_id: {run_id}")
            item_row = self._conn.execute(
                """
                SELECT status, attempts, payload_json FROM experiment_items
                WHERE run_id = ? AND case_id = ? AND experiment_group = ?
                """,
                (run_id, case_id, experiment_group),
            ).fetchone()
            if not item_row:
                raise KeyError(
                    f"Unknown experiment item: run_id={run_id}, case_id={case_id}, group={experiment_group}"
                )

            spent_units = usd_to_units(float(run_row["spent_usd"] or 0.0))
            raw_budget = run_row["budget_usd"]
            budget_usd = float(raw_budget) if raw_budget is not None else None
            budget_units = usd_to_units(budget_usd) if budget_usd is not None else None
            cur_status = str(item_row["status"])
            cur_attempts = int(item_row["attempts"])

            overrun_row = self._conn.execute(
                "SELECT 1 FROM experiment_items WHERE run_id = ? AND status = 'cost_overrun' LIMIT 1",
                (run_id,),
            ).fetchone()
            if overrun_row:
                return ("halted_overrun", cur_attempts, units_to_usd(spent_units), budget_usd)

            if self._conn.execute(
                "SELECT 1 FROM experiment_items WHERE run_id=? AND status='cost_unreconciled' "
                "AND error_message LIKE 'settlement_failed%' LIMIT 1", (run_id,),
            ).fetchone():
                return ("halted_settlement", cur_attempts, units_to_usd(spent_units), budget_usd)
            if not self.experiment_balance_matches(run_id):
                raise BudgetError("Experiment balance mismatch; reconcile before claiming more work.")

            if cur_status in eff_skip or (cur_status == "failed" and cur_attempts > max_retries):
                return ("skip", cur_attempts, units_to_usd(spent_units), budget_usd)

            payload = json.loads(item_row["payload_json"]) if item_row["payload_json"] else {}
            if not isinstance(payload, dict):
                payload = {}

            if cur_status == "budget_blocked" and "_active_reservation" in payload:
                # A denied reservation never reserved funds and never invoked the executor, so
                # re-evaluation is normally safe. Refuse to re-claim if an active reservation is
                # present anyway, to avoid risking a duplicate paid call.
                return ("skip", cur_attempts, units_to_usd(spent_units), budget_usd)

            projected_units = spent_units + reserve_units
            if budget_units is not None and projected_units > budget_units:
                self._conn.execute(
                    """
                    UPDATE experiment_items
                    SET status = 'budget_blocked', error_message = ?, updated_at = ?
                    WHERE run_id = ? AND case_id = ? AND experiment_group = ?
                    """,
                    (
                        f"Atomic pre-execution budget reservation denied for upper bound "
                        f"${reserve_rounded:.8f} (spent ${units_to_usd(spent_units):.8f} of "
                        f"budget ${budget_usd}); item will be re-evaluated on the next resume.",
                        now,
                        run_id,
                        case_id,
                        experiment_group,
                    ),
                )
                self._refresh_experiment_run_status_locked(run_id, budget_exhausted=True)
                return ("budget_blocked", cur_attempts, units_to_usd(spent_units), budget_usd)

            next_attempt = cur_attempts + 1
            payload["_active_reservation"] = {
                "reserved_usd": reserve_rounded,
                "attempt": next_attempt,
                "reserved_at": now,
            }
            self._conn.execute(
                "UPDATE experiment_runs SET spent_usd = ?, updated_at = ? WHERE run_id = ?",
                (units_to_usd(projected_units), now, run_id),
            )
            self._conn.execute(
                """
                UPDATE experiment_items
                SET status = 'running', attempts = ?, error_message = NULL,
                    payload_json = ?, updated_at = ?
                WHERE run_id = ? AND case_id = ? AND experiment_group = ?
                """,
                (next_attempt, json.dumps(payload, ensure_ascii=False), now, run_id, case_id, experiment_group),
            )
            self._refresh_experiment_run_status_locked(run_id)
            return ("claimed", next_attempt, units_to_usd(projected_units), budget_usd)

    def settle_experiment_item(
        self,
        run_id: str,
        case_id: str,
        experiment_group: str,
        reserved_usd: float,
        expected_attempts: int,
        new_status: str,
        actual_cost_usd: Optional[float] = None,
        new_attempts: Optional[int] = None,
        task_id: Optional[str] = None,
        latency_ms: Optional[int] = None,
        success: Optional[bool] = None,
        protocol_violation: bool = False,
        error_message: Optional[str] = None,
        result: Optional[Dict[str, Any]] = None,
    ) -> float:
        """Atomically settle spent_usd and update a claimed 'running' item in one transaction.

        Financial facts (status, cost, attempts) are persisted even when auxiliary result data
        cannot be screened or serialized: unsafe/unserializable content is replaced by a
        non-sensitive marker rather than rolling back the settlement transaction.
        """
        if not _is_non_negative_number(reserved_usd):
            raise BudgetError(f"reserved_usd must be finite non-negative (got {reserved_usd!r})")
        if actual_cost_usd is not None and not _is_non_negative_number(actual_cost_usd):
            raise BudgetError(f"actual_cost_usd must be finite non-negative (got {actual_cost_usd!r})")
        (safe_task_id, safe_latency_ms, safe_success, protocol_violation,
         safe_error_message, result_json, degradation_notes) = _experiment_fields(
            task_id, latency_ms, success, protocol_violation, error_message, result
        )
        caller_reserved_units = usd_to_units(float(reserved_usd))
        now = utc_now_iso()
        with self.transaction():
            run_row = self._conn.execute(
                "SELECT spent_usd FROM experiment_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if not run_row:
                raise KeyError(f"Unknown experiment run_id: {run_id}")
            item_row = self._conn.execute(
                """
                SELECT status, attempts, payload_json FROM experiment_items
                WHERE run_id = ? AND case_id = ? AND experiment_group = ?
                """,
                (run_id, case_id, experiment_group),
            ).fetchone()
            if not item_row:
                raise KeyError(
                    f"Unknown experiment item: run_id={run_id}, case_id={case_id}, group={experiment_group}"
                )
            if str(item_row["status"]) != "running" or int(item_row["attempts"]) != int(expected_attempts):
                raise RuntimeError(
                    f"Experiment item settlement conflict for {run_id}/{case_id}:{experiment_group}: "
                    f"expected status='running' attempts={expected_attempts}, "
                    f"got status={item_row['status']!r} attempts={item_row['attempts']}."
                )

            payload = json.loads(item_row["payload_json"]) if item_row["payload_json"] else {}
            if not isinstance(payload, dict):
                payload = {}
            if "_active_reservation" in payload:
                active_res = payload.get("_active_reservation")
                if not isinstance(active_res, dict) or not _is_non_negative_number(active_res.get("reserved_usd")):
                    raise BudgetError(
                        f"Corrupted _active_reservation settling {run_id}/{case_id}:{experiment_group}; "
                        "refusing to trust caller reserved_usd."
                    )
                res_attempt = active_res.get("attempt")
                if res_attempt is not None:
                    if isinstance(res_attempt, bool) or not isinstance(res_attempt, int) or int(res_attempt) != int(expected_attempts):
                        raise BudgetError(
                            f"Active reservation attempt mismatch for {run_id}/{case_id}:{experiment_group}: "
                            f"ledger={res_attempt!r}, expected={expected_attempts}."
                        )
                reserved_units = usd_to_units(float(active_res["reserved_usd"]))
                if caller_reserved_units != reserved_units:
                    raise BudgetError(
                        f"Reservation amount mismatch for {run_id}/{case_id}:{experiment_group}: "
                        f"caller={units_to_usd(caller_reserved_units):.8f}, "
                        f"ledger={units_to_usd(reserved_units):.8f}."
                    )
            else:
                reserved_units = caller_reserved_units

            spent_units = usd_to_units(float(run_row["spent_usd"] or 0.0))
            if actual_cost_usd is not None:
                delta_units = usd_to_units(float(actual_cost_usd)) - reserved_units
            elif new_status in ("pending", "failed"):
                # Explicit zero-spend refund (OfflineResultMissing / ConfirmedNotStartedError)
                delta_units = -reserved_units
            else:
                # Unknown/unreconciled outcome retains reservation.
                delta_units = 0

            new_units = spent_units + delta_units
            if new_units < 0:
                raise BudgetError(
                    f"Ledger conservation violation settling {run_id}/{case_id}:{experiment_group}: "
                    f"spent_usd ({units_to_usd(spent_units):.8f}) + delta ({units_to_usd(delta_units):.8f}) < 0."
                )
            new_spent = units_to_usd(new_units)
            eff_attempts = int(expected_attempts if new_attempts is None else new_attempts)

            # Retain _active_reservation while status remains unreconciled; clear once settled/released.
            if new_status != "cost_unreconciled":
                payload.pop("_active_reservation", None)

            self._conn.execute(
                "UPDATE experiment_runs SET spent_usd = ?, updated_at = ? WHERE run_id = ?",
                (new_spent, now, run_id),
            )
            self._conn.execute(
                """
                UPDATE experiment_items
                SET status = ?, attempts = ?, cost_usd = ?, success = NULL, protocol_violation = ?,
                    error_message = ?, payload_json = ?, updated_at = ?
                WHERE run_id = ? AND case_id = ? AND experiment_group = ?
                """,
                (
                    new_status, eff_attempts,
                    round(float(actual_cost_usd), 8) if actual_cost_usd is not None else None,
                    -1 if protocol_violation is None else int(protocol_violation), safe_error_message,
                    json.dumps(payload, ensure_ascii=False),
                    now,
                    run_id,
                    case_id,
                    experiment_group,
                ),
            )
            self._store_experiment_observation(
                (run_id, case_id, experiment_group),
                safe_task_id, safe_latency_ms, safe_success, result_json, degradation_notes,
            )
            self._refresh_experiment_run_status_locked(run_id)
            if degradation_notes:
                self._experiment_audit(
                    (run_id, case_id, experiment_group),
                    event_type="experiment_item_persistence_degraded",
                    severity="warning",
                    detail=f"Degraded persistence settling {run_id}/{case_id}:{experiment_group}; financial facts preserved.",
                    payload={
                        "run_id": run_id,
                        "case_id": case_id,
                        "experiment_group": experiment_group,
                        "new_status": new_status,
                        "notes": degradation_notes,
                    },
                )
            return new_spent

    def reconcile_experiment_item(
        self,
        run_id: str,
        case_id: str,
        experiment_group: str,
        outcome: str,
        actual_cost_usd: Optional[float] = None,
        reserved_usd: Optional[float] = None,
        success: Optional[bool] = None,
        latency_ms: Optional[int] = None,
        protocol_violation: bool = False,
        error_message: Optional[str] = None,
        result: Optional[Dict[str, Any]] = None,
        task_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically reconcile a 'running' or 'cost_unreconciled' experiment item.

        Uses the ledger-persisted `_active_reservation` as source of truth when present.
        Caller-supplied `reserved_usd` is validated for consistency rather than blindly trusted,
        negative balances raise BudgetError instead of clamping to zero, and `experiment_runs.status`
        is recomputed inside the same transaction.
        """
        if outcome not in ("completed", "not_started", "still_unknown"):
            raise ValueError(f"Invalid reconcile outcome: {outcome!r}")
        if outcome == "completed" and not _is_non_negative_number(actual_cost_usd):
            raise BudgetError("completed reconciliation requires finite non-negative actual_cost_usd.")
        if reserved_usd is not None and not _is_non_negative_number(reserved_usd):
            raise BudgetError(f"reserved_usd must be finite non-negative (got {reserved_usd!r})")
        (safe_task_id, safe_latency_ms, safe_success, protocol_violation,
         safe_error_message, result_json, degradation_notes) = _experiment_fields(
            task_id, latency_ms, success, protocol_violation, error_message, result
        )
        now = utc_now_iso()
        with self.transaction():
            run_row = self._conn.execute(
                "SELECT spent_usd, budget_usd FROM experiment_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if not run_row:
                raise KeyError(f"Unknown experiment run_id: {run_id}")
            item_row = self._conn.execute(
                """
                SELECT * FROM experiment_items
                WHERE run_id = ? AND case_id = ? AND experiment_group = ?
                """,
                (run_id, case_id, experiment_group),
            ).fetchone()
            if not item_row:
                raise KeyError(
                    f"Unknown experiment item: run_id={run_id}, case_id={case_id}, group={experiment_group}"
                )
            cur_status = str(item_row["status"])
            if cur_status not in ("running", "cost_unreconciled"):
                raise RuntimeError(
                    f"Cannot reconcile item {run_id}/{case_id}:{experiment_group} in status={cur_status!r} "
                    "(only 'running' or 'cost_unreconciled' items are eligible)."
                )

            payload = json.loads(item_row["payload_json"]) if item_row["payload_json"] else {}
            if not isinstance(payload, dict):
                payload = {}
            item_attempts = int(item_row["attempts"])

            if "_active_reservation" in payload:
                active_res = payload.get("_active_reservation")
                if not isinstance(active_res, dict) or not _is_non_negative_number(active_res.get("reserved_usd")):
                    raise BudgetError(
                        f"Corrupted _active_reservation for {run_id}/{case_id}:{experiment_group}; "
                        "refusing legacy fallback."
                    )
                res_attempt = active_res.get("attempt")
                if res_attempt is not None:
                    if isinstance(res_attempt, bool) or not isinstance(res_attempt, int) or int(res_attempt) != item_attempts:
                        raise BudgetError(
                            f"Active reservation attempt mismatch for {run_id}/{case_id}:{experiment_group}: "
                            f"ledger={res_attempt!r}, item_attempts={item_attempts}."
                        )
                upper_units = usd_to_units(float(active_res["reserved_usd"]))
                upper_usd = units_to_usd(upper_units)
                reservation_source = "ledger_active_reservation"
                if reserved_usd is not None:
                    caller_units = usd_to_units(float(reserved_usd))
                    if caller_units != upper_units:
                        raise BudgetError(
                            f"Reconcile reserved_usd mismatch for {run_id}/{case_id}:{experiment_group}: "
                            f"caller={units_to_usd(caller_units):.8f}, ledger={upper_usd:.8f}."
                        )
            else:
                reservation_source = "legacy_payload_bound"
                raw_upper = payload.get("max_cost_usd")
                if raw_upper is None and "cost_upper_bound_usd" in payload:
                    raw_upper = payload.get("cost_upper_bound_usd")
                if not _is_non_negative_number(raw_upper):
                    raise BudgetError(
                        f"Cannot determine authoritative reserved upper bound for legacy item "
                        f"{run_id}/{case_id}:{experiment_group}; refusing automatic reservation release."
                    )
                upper_units = usd_to_units(float(raw_upper))
                upper_usd = units_to_usd(upper_units)
                if reserved_usd is not None:
                    caller_units = usd_to_units(float(reserved_usd))
                    if caller_units != upper_units:
                        raise BudgetError(
                            f"Legacy reconcile reserved_usd mismatch for {run_id}/{case_id}:{experiment_group}: "
                            f"caller={units_to_usd(caller_units):.8f}, payload_bound={upper_usd:.8f}."
                        )

            # Compute minimum committed spend owned by all OTHER items in the same run
            # so this reconciliation can never eat into another item's settled cost or active reservation.
            other_rows = self._conn.execute(
                """
                SELECT case_id, experiment_group, status, cost_usd, payload_json
                FROM experiment_items
                WHERE run_id = ? AND NOT (case_id = ? AND experiment_group = ?)
                """,
                (run_id, case_id, experiment_group),
            ).fetchall()
            other_committed_units = 0
            for orow in other_rows:
                ost = str(orow["status"])
                if ost in ("completed", "cost_overrun") and _is_non_negative_number(orow["cost_usd"]):
                    other_committed_units += usd_to_units(float(orow["cost_usd"]))
                elif ost in ("running", "cost_unreconciled"):
                    o_payload = json.loads(orow["payload_json"]) if orow["payload_json"] else {}
                    if isinstance(o_payload, dict):
                        o_res = o_payload.get("_active_reservation")
                        o_ub = o_res.get("reserved_usd") if isinstance(o_res, dict) else None
                        if o_ub is None:
                            o_ub = o_payload.get("max_cost_usd")
                        if o_ub is None and "cost_upper_bound_usd" in o_payload:
                            o_ub = o_payload.get("cost_upper_bound_usd")
                        if _is_non_negative_number(o_ub):
                            other_committed_units += usd_to_units(float(o_ub))

            spent_units = usd_to_units(float(run_row["spent_usd"] or 0.0))

            if outcome == "completed":
                actual_units = usd_to_units(float(actual_cost_usd))
                actual_rounded = units_to_usd(actual_units)
                delta_units = actual_units - upper_units
                new_units = spent_units + delta_units
                min_allowed_units = other_committed_units + actual_units
                if new_units < 0 or new_units < min_allowed_units:
                    raise BudgetError(
                        f"Ledger conservation violation reconciling {run_id}/{case_id}:{experiment_group}: "
                        f"new spent_usd ({units_to_usd(new_units):.8f}) would drop below committed floor "
                        f"({units_to_usd(min_allowed_units):.8f})."
                    )
                new_spent = units_to_usd(new_units)
                overrun = actual_units > upper_units
                new_status = "cost_overrun" if overrun else "completed"
                eff_violation = True if overrun else protocol_violation
                eff_msg = safe_error_message or (
                    f"Reconciled actual cost (${actual_rounded:.8f}) exceeded reserved upper bound (${upper_usd:.8f})."
                    if overrun
                    else None
                )
                eff_cost: Optional[float] = actual_rounded
                payload.pop("_active_reservation", None)
            elif outcome == "not_started":
                new_units = spent_units - upper_units
                if new_units < 0 or new_units < other_committed_units:
                    raise BudgetError(
                        f"Ledger conservation violation releasing reservation for {run_id}/{case_id}:{experiment_group}: "
                        f"new spent_usd ({units_to_usd(new_units):.8f}) would drop below other items' committed floor "
                        f"({units_to_usd(other_committed_units):.8f})."
                    )
                new_spent = units_to_usd(new_units)
                new_status = "pending"
                eff_violation = False
                eff_msg = safe_error_message or f"Reconciled as confirmed not started; released ${upper_usd:.8f} reservation."
                eff_cost = None
                payload.pop("_active_reservation", None)
            else:
                new_spent = units_to_usd(spent_units)
                new_status = "cost_unreconciled"
                eff_violation = protocol_violation
                eff_msg = safe_error_message or "Reconciled as still unknown; retaining reserved upper bound."
                if (item_row["error_message"] or "").startswith("settlement_failed"):
                    eff_msg = "settlement_failed: " + eff_msg
                eff_cost = None
                if "_active_reservation" not in payload:
                    payload["_active_reservation"] = {
                        "reserved_usd": upper_usd,
                        "attempt": item_attempts,
                        "reserved_at": now,
                    }

            self._conn.execute(
                "UPDATE experiment_runs SET spent_usd = ?, updated_at = ? WHERE run_id = ?",
                (new_spent, now, run_id),
            )
            self._conn.execute(
                """
                UPDATE experiment_items
                SET status = ?, attempts = ?, cost_usd = ?, success = NULL, protocol_violation = ?,
                    error_message = ?, payload_json = ?, updated_at = ?
                WHERE run_id = ? AND case_id = ? AND experiment_group = ?
                """,
                (
                    new_status, item_attempts, eff_cost,
                    -1 if eff_violation is None else int(eff_violation), eff_msg,
                    json.dumps(payload, ensure_ascii=False),
                    now,
                    run_id,
                    case_id,
                    experiment_group,
                ),
            )
            self._store_experiment_observation(
                (run_id, case_id, experiment_group),
                safe_task_id if safe_task_id is not None else item_row["task_id"],
                safe_latency_ms if safe_latency_ms is not None else item_row["latency_ms"],
                item_row["success"] if success is None and protocol_violation is not None else safe_success,
                result_json if result_json is not None else item_row["result_json"], degradation_notes,
            )
            new_run_status = self._refresh_experiment_run_status_locked(run_id)
            self._experiment_audit(
                (run_id, case_id, experiment_group),
                event_type="experiment_item_reconciled",
                severity="warning" if new_status in ("cost_overrun", "cost_unreconciled") else "info",
                detail=f"Reconciled {run_id}/{case_id}:{experiment_group} {cur_status} -> {new_status}",
                payload={
                    "run_id": run_id,
                    "case_id": case_id,
                    "experiment_group": experiment_group,
                    "outcome": outcome,
                    "previous_status": cur_status,
                    "new_status": new_status,
                    "run_status_after": new_run_status,
                    "reservation_source": reservation_source,
                    "reserved_usd": round(upper_usd, 8),
                    "actual_cost_usd": eff_cost,
                    "spent_usd_after": new_spent,
                },
            )
            return {
                "run_id": run_id,
                "case_id": case_id,
                "experiment_group": experiment_group,
                "previous_status": cur_status,
                "new_status": new_status,
                "run_status": new_run_status,
                "reservation_source": reservation_source,
                "reserved_usd": round(upper_usd, 8),
                "actual_cost_usd": eff_cost,
                "spent_usd": new_spent,
                "budget_usd": float(run_row["budget_usd"]) if run_row["budget_usd"] is not None else None,
            }

    def adjust_experiment_spent(
        self,
        run_id: str,
        delta_usd: float,
    ) -> float:
        """Atomically adjust experiment run spent_usd by signed delta_usd in integer units."""
        try:
            delta_units = usd_to_units(delta_usd)
        except ValueError as exc:
            raise BudgetError(f"delta_usd must be a finite number (got {delta_usd!r})") from exc
        now = utc_now_iso()
        with self.transaction():
            row = self._conn.execute(
                "SELECT spent_usd FROM experiment_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if not row:
                raise KeyError(f"Unknown experiment run_id: {run_id}")
            spent_units = usd_to_units(float(row["spent_usd"] or 0.0))
            new_units = spent_units + delta_units
            if new_units < 0:
                raise BudgetError(
                    f"Ledger conservation violation adjusting {run_id}: "
                    f"spent_usd ({units_to_usd(spent_units):.8f}) + delta ({units_to_usd(delta_units):.8f}) < 0."
                )
            new_spent = units_to_usd(new_units)
            self._conn.execute(
                "UPDATE experiment_runs SET spent_usd = ?, updated_at = ? WHERE run_id = ?",
                (new_spent, now, run_id),
            )
            return new_spent

    def finalize_experiment_run_snapshot(
        self,
        run_id: str,
        summary_builder: Callable[[Dict[str, Any], List[Dict[str, Any]]], Dict[str, Any]],
        *,
        budget_violation: bool = False,
        budget_exhausted: bool = False,
    ) -> Dict[str, Any]:
        """Atomically recompute and persist run status and summary under a single write lock.

        Ensures concurrent reconciliations cannot be clobbered by stale pre-lock snapshots.
        """
        now = utc_now_iso()
        with self.transaction():
            run_dict = self.get_experiment_run(run_id)
            if not run_dict:
                raise KeyError(f"Unknown experiment run_id: {run_id}")
            items = self.list_experiment_items(run_id)
            summary = summary_builder(run_dict, items)
            has_unreconciled = any(i["status"] in ("cost_unreconciled", "running") for i in items)
            final_status = compute_experiment_run_status(
                items,
                budget_violation=budget_violation,
                budget_exhausted=budget_exhausted,
            )
            self._conn.execute(
                """
                UPDATE experiment_runs
                SET status = ?, summary_json = ?, updated_at = ?
                WHERE run_id = ?
                """,
                (final_status, json.dumps(summary, ensure_ascii=False), now, run_id),
            )
            return {
                "run_id": run_id,
                "status": final_status,
                "needs_reconciliation": has_unreconciled,
                "spent_usd": float(run_dict.get("spent_usd") or 0.0),
                "budget_usd": run_dict.get("budget_usd"),
                "summary": summary,
            }

    def update_experiment_run(
        self,
        run_id: str,
        status: Optional[str] = None,
        spent_usd: Optional[float] = None,
        summary: Optional[Dict[str, Any]] = None,
    ) -> None:
        if spent_usd is not None and not _is_non_negative_number(spent_usd):
            raise BudgetError(f"spent_usd must be finite non-negative (got {spent_usd!r})")
        now = utc_now_iso()
        with self.transaction():
            existing = self._conn.execute(
                "SELECT * FROM experiment_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if not existing:
                raise KeyError(f"Unknown experiment run_id: {run_id}")
            new_status = status if status is not None else existing["status"]
            new_spent = round(float(spent_usd), 8) if spent_usd is not None else existing["spent_usd"]
            new_summary = (
                json.dumps(summary, ensure_ascii=False)
                if summary is not None
                else existing["summary_json"]
            )
            self._conn.execute(
                """
                UPDATE experiment_runs
                SET status = ?, spent_usd = ?, summary_json = ?, updated_at = ?
                WHERE run_id = ?
                """,
                (new_status, new_spent, new_summary, now, run_id),
            )

    def upsert_experiment_item(
        self,
        run_id: str,
        case_id: str,
        experiment_group: str,
        payload: Optional[Dict[str, Any]] = None,
        status: str = "pending",
    ) -> None:
        assert_no_secret_in_value(payload, "experiment_item.payload")
        now = utc_now_iso()
        with self.transaction():
            self._conn.execute(
                """
                INSERT INTO experiment_items (
                    run_id, case_id, experiment_group, status, attempts,
                    payload_json, updated_at
                ) VALUES (?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(run_id, case_id, experiment_group) DO UPDATE SET
                    payload_json=excluded.payload_json,
                    updated_at=excluded.updated_at
                """,
                (
                    run_id,
                    case_id,
                    experiment_group,
                    status,
                    json.dumps(payload or {}, ensure_ascii=False),
                    now,
                ),
            )

    def update_experiment_item(
        self,
        run_id: str,
        case_id: str,
        experiment_group: str,
        status: str,
        attempts: int,
        task_id: Optional[str] = None,
        cost_usd: Optional[float] = None,
        latency_ms: Optional[int] = None,
        success: Optional[bool] = None,
        protocol_violation: bool = False,
        error_message: Optional[str] = None,
        result: Optional[Dict[str, Any]] = None,
    ) -> None:
        (safe_task_id, safe_latency_ms, safe_success, protocol_violation,
         safe_error_message, result_json, degradation_notes) = _experiment_fields(
            task_id, latency_ms, success, protocol_violation, error_message, result
        )
        now = utc_now_iso()
        with self.transaction():
            self._conn.execute(
                """
                UPDATE experiment_items
                SET status = ?, attempts = ?, task_id = ?, cost_usd = ?,
                    latency_ms = ?, success = ?, protocol_violation = ?,
                    error_message = ?, result_json = ?, updated_at = ?
                WHERE run_id = ? AND case_id = ? AND experiment_group = ?
                """,
                (
                    status,
                    attempts,
                    safe_task_id,
                    round(float(cost_usd), 8) if cost_usd is not None else None,
                    safe_latency_ms,
                    safe_success,
                    -1 if protocol_violation is None else int(protocol_violation),
                    safe_error_message,
                    result_json,
                    now,
                    run_id,
                    case_id,
                    experiment_group,
                ),
            )

    def list_experiment_items(
        self, run_id: str, status: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        if status:
            rows = self._conn.execute(
                "SELECT * FROM experiment_items WHERE run_id = ? AND status = ? ORDER BY id ASC",
                (run_id, status),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM experiment_items WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
        items = []
        for row in rows:
            data = dict(row)
            data["payload"] = json.loads(data.pop("payload_json"))
            raw_res = data.pop("result_json")
            data["result"] = json.loads(raw_res) if raw_res else None
            items.append(data)
        return items

    # --- Lightweight experience observations (no budget / training-sample side effects) ---

    def _experience_observations_table_exists(self) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='experience_observations'"
            ).fetchone()
            is not None
        )

    @staticmethod
    def _observation_from_row(row: Optional[sqlite3.Row]) -> Dict[str, Any]:
        """Flatten an observation row into public Python values (NULL stays None)."""
        data: Dict[str, Any] = {col: None for col in EXPERIENCE_OBSERVATION_COLUMNS}
        if row is None:
            return data
        for col in EXPERIENCE_OBSERVATION_COLUMNS:
            data[col] = row[col]
        if data["timeout"] is not None:
            data["timeout"] = bool(data["timeout"])
        return data

    def _load_observation(self, event_id: str) -> Dict[str, Any]:
        """Read the observation side row inside an open transaction; empty dict when absent."""
        if not self._experience_observations_table_exists():
            return self._observation_from_row(None)
        row = self._conn.execute(
            "SELECT * FROM experience_observations WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        return self._observation_from_row(row)

    def record_experience(
        self,
        event_id: str,
        task_class: str,
        role: str,
        model_id: str,
        verification: str,
        *,
        duration_ms: Optional[int] = None,
        duration_source: Optional[str] = None,
        timeout: Optional[bool] = None,
        retry_count: Optional[int] = None,
        complexity: Optional[str] = None,
        verification_source: Optional[str] = None,
        error_kind: Optional[str] = None,
        context_bucket: Optional[str] = None,
    ) -> bool:
        """Insert one experience observation keyed by caller-supplied `event_id`.

        Returns False when `event_id` already exists with identical dimensions (a retry).
        Raises `ValueError` for a malformed event_id / model_id / observation field, or when
        `event_id` already exists with different dimensions (a conflict that must never be
        silently accepted). Observation fields are optional and stored in a side table; on a
        retry only the fields that are explicitly provided take part in the conflict check, so
        a caller that predates these fields can still retry idempotently.
        Does not touch tasks, calls, outcomes, attributions, reservations, or audit events.
        """
        if not EVENT_ID_PATTERN.match(event_id):
            raise ValueError("event_id must be a 32-character lowercase hexadecimal string")
        if not is_valid_experience_model_id(model_id):
            raise ValueError(
                "model_id must be a Unicode alphanumeric ID (separators . _ : / - allowed, "
                "max 128 chars) with no whitespace"
            )
        observation = _validate_experience_observation(
            duration_ms=duration_ms,
            duration_source=duration_source,
            timeout=timeout,
            retry_count=retry_count,
            complexity=complexity,
            verification_source=verification_source,
            error_kind=error_kind,
            context_bucket=context_bucket,
        )
        now = utc_now_iso()
        with self.transaction():
            exp_status = self.inspect_schema_compatibility()["tables"]["experiences"]["status"]
            if exp_status == "legacy_experience_key":
                raise SchemaIncompatibleError(
                    "Table 'experiences' uses legacy primary key 'experience_key' instead of 'event_id'; "
                    "run 'car migrate' to back up and upgrade the ledger."
                )
            if exp_status != "compatible":
                raise SchemaIncompatibleError(
                    f"Table 'experiences' is incompatible (status={exp_status}); cannot record experience."
                )
            existing = self._conn.execute(
                "SELECT task_class, role, model_id, verification FROM experiences WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if existing is not None:
                same = (
                    existing["task_class"] == task_class
                    and existing["role"] == role
                    and existing["model_id"] == model_id
                    and existing["verification"] == verification
                )
                if not same:
                    raise ValueError(
                        f"Conflicting event_id '{event_id}' already exists with different dimensions"
                    )
                stored = self._load_observation(event_id)
                for col, value in observation.items():
                    # Only a value that is already stored can conflict; a retry may fill in
                    # fields that were unknown when the event was first recorded.
                    if value is not None and stored[col] is not None and stored[col] != value:
                        raise ValueError(
                            f"Conflicting event_id '{event_id}' already exists with different {col}"
                        )
                if not any(value is not None for value in observation.values()):
                    return False
                self._conn.execute(
                    """
                    INSERT INTO experience_observations (
                        event_id, duration_ms, duration_source, timeout, retry_count,
                        complexity, verification_source, error_kind, context_bucket
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(event_id) DO UPDATE SET
                        duration_ms = COALESCE(excluded.duration_ms, duration_ms),
                        duration_source = COALESCE(excluded.duration_source, duration_source),
                        timeout = COALESCE(excluded.timeout, timeout),
                        retry_count = COALESCE(excluded.retry_count, retry_count),
                        complexity = COALESCE(excluded.complexity, complexity),
                        verification_source = COALESCE(excluded.verification_source, verification_source),
                        error_kind = COALESCE(excluded.error_kind, error_kind),
                        context_bucket = COALESCE(excluded.context_bucket, context_bucket)
                    """,
                    (
                        event_id,
                        observation["duration_ms"],
                        observation["duration_source"],
                        observation["timeout"],
                        observation["retry_count"],
                        observation["complexity"],
                        observation["verification_source"],
                        observation["error_kind"],
                        observation["context_bucket"],
                    ),
                )
                return False
            self._conn.execute(
                """
                INSERT INTO experiences (event_id, task_class, role, model_id, verification, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (event_id, task_class, role, model_id, verification, now),
            )
            if any(value is not None for value in observation.values()):
                self._conn.execute(
                    """
                    INSERT INTO experience_observations (
                        event_id, duration_ms, duration_source, timeout, retry_count,
                        complexity, verification_source, error_kind, context_bucket
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        observation["duration_ms"],
                        observation["duration_source"],
                        observation["timeout"],
                        observation["retry_count"],
                        observation["complexity"],
                        observation["verification_source"],
                        observation["error_kind"],
                        observation["context_bucket"],
                    ),
                )
            return True

    def list_experiences(self) -> List[Dict[str, Any]]:
        """Return every experience as a flat dict with its optional observation fields.

        Rows are ordered by `created_at` then `event_id` for stable output. Works on ledgers
        that predate the observation side table (fields are then None) and on read-only handles.
        Legacy `experience_key` ledgers cannot be flattened onto `event_id` and return [].
        """
        if not self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='experiences'"
        ).fetchone():
            return []
        if self.inspect_schema_compatibility()["tables"]["experiences"]["status"] != "compatible":
            return []
        if not self._experience_observations_table_exists():
            rows = self._conn.execute(
                "SELECT * FROM experiences ORDER BY created_at ASC, event_id ASC"
            ).fetchall()
            return [
                {
                    "event_id": r["event_id"],
                    "task_class": r["task_class"],
                    "role": r["role"],
                    "model_id": r["model_id"],
                    "verification": r["verification"],
                    "created_at": r["created_at"],
                    "provider": provider_for_model_id(str(r["model_id"])),
                    **self._observation_from_row(None),
                }
                for r in rows
            ]
        rows = self._conn.execute(
            """
            SELECT e.event_id, e.task_class, e.role, e.model_id, e.verification, e.created_at,
                   o.duration_ms, o.duration_source, o.timeout, o.retry_count, o.complexity,
                   o.verification_source, o.error_kind, o.context_bucket
            FROM experiences e
            LEFT JOIN experience_observations o ON o.event_id = e.event_id
            ORDER BY e.created_at ASC, e.event_id ASC
            """
        ).fetchall()
        return [
            {
                "event_id": r["event_id"],
                "task_class": r["task_class"],
                "role": r["role"],
                "model_id": r["model_id"],
                "verification": r["verification"],
                "created_at": r["created_at"],
                "provider": provider_for_model_id(str(r["model_id"])),
                **self._observation_from_row(r),
            }
            for r in rows
        ]

    @staticmethod
    def empty_experience_summary() -> Dict[str, Any]:
        return {
            "total": 0,
            "by_model": [],
            "by_task_class": [],
            "by_role": [],
            "by_verification": [],
            "by_assignment": [],
            "by_model_timing": [],
            "by_model_delivery": [],
        }

    def summarize_experiences(self) -> Dict[str, Any]:
        """Aggregate experience counts by model, task class, role, and verification outcome.

        `by_model_timing` adds per-model duration and timeout statistics; models without any
        timed observation report `duration_ms` as None.
        `by_model_delivery` adds per-model empty/invalid output delivery counters.
        """

        if not self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='experiences'"
        ).fetchone():
            return self.empty_experience_summary()

        assignments = self._conn.execute(
            "SELECT model_id, task_class, role, verification, COUNT(*) AS count FROM experiences "
            "GROUP BY model_id, task_class, role, verification ORDER BY model_id, task_class, role, verification"
        ).fetchall()
        def _group(column: str) -> List[Dict[str, Any]]:
            rows = self._conn.execute(
                f"SELECT {column} AS value, COUNT(*) AS count FROM experiences "
                f"GROUP BY {column} ORDER BY count DESC, value ASC"
            ).fetchall()
            return [{"value": r["value"], "count": int(r["count"])} for r in rows]

        total = int(
            self._conn.execute("SELECT COUNT(*) AS cnt FROM experiences").fetchone()["cnt"]
        )
        timing = self._experience_timing_by_model()
        delivery = self._experience_delivery_by_model()
        return {
            "total": total,
            "by_assignment": [dict(row) for row in assignments],
            "by_model": _group("model_id"),
            "by_task_class": _group("task_class"),
            "by_role": _group("role"),
            "by_verification": _group("verification"),
            "by_model_timing": timing,
            "by_model_delivery": delivery,
        }

    def _experience_timing_by_model(self) -> List[Dict[str, Any]]:
        """Per-model duration / timeout statistics; empty when no observation table exists.

        Legacy `experience_key` ledgers have no `event_id` column to join on, so they report no
        timing data instead of failing the read-only summary.
        """
        if not self._experience_observations_table_exists():
            return []
        if self.inspect_schema_compatibility()["tables"]["experiences"]["status"] != "compatible":
            return []
        rows = self._conn.execute(
            """
            SELECT e.model_id,
                   COUNT(*) AS count,
                   SUM(CASE WHEN o.timeout = 1 THEN 1 ELSE 0 END) AS timeout_count,
                   COUNT(o.duration_ms) AS timed_count,
                   AVG(o.duration_ms) AS duration_ms_avg,
                   MIN(o.duration_ms) AS duration_ms_min,
                   MAX(o.duration_ms) AS duration_ms_max,
                   SUM(CASE WHEN o.retry_count IS NOT NULL THEN o.retry_count ELSE 0 END) AS retry_total
            FROM experiences e
            LEFT JOIN experience_observations o ON o.event_id = e.event_id
            GROUP BY e.model_id
            ORDER BY e.model_id ASC
            """
        ).fetchall()
        return [
            {
                "model_id": r["model_id"],
                "provider": provider_for_model_id(str(r["model_id"])),
                "count": int(r["count"]),
                "timed_count": int(r["timed_count"]),
                "timeout_count": int(r["timeout_count"]),
                "duration_ms": {
                    "avg": round(float(r["duration_ms_avg"]), 3) if r["duration_ms_avg"] is not None else None,
                    "min": r["duration_ms_min"],
                    "max": r["duration_ms_max"],
                } if r["timed_count"] else None,
                "retry_count_total": int(r["retry_total"]),
            }
            for r in rows
        ]

    def _experience_delivery_by_model(self) -> List[Dict[str, Any]]:
        """Per-model empty/invalid output delivery counters; empty when unsupported."""
        if not self._experience_observations_table_exists():
            return []
        if self.inspect_schema_compatibility()["tables"]["experiences"]["status"] != "compatible":
            return []
        rows = self._conn.execute(
            """
            SELECT e.model_id,
                   COUNT(*) AS count,
                   COUNT(o.event_id) AS observation_count,
                   SUM(CASE WHEN o.error_kind = 'empty_output' THEN 1 ELSE 0 END) AS empty_output_count,
                   SUM(CASE WHEN o.error_kind = 'invalid_output' THEN 1 ELSE 0 END) AS invalid_output_count
            FROM experiences e
            LEFT JOIN experience_observations o ON o.event_id = e.event_id
            GROUP BY e.model_id
            ORDER BY e.model_id ASC
            """
        ).fetchall()
        results: List[Dict[str, Any]] = []
        for r in rows:
            count = int(r["count"])
            obs_count = int(r["observation_count"])
            empty_cnt = int(r["empty_output_count"])
            invalid_cnt = int(r["invalid_output_count"])
            issue_cnt = empty_cnt + invalid_cnt
            results.append(
                {
                    "model_id": r["model_id"],
                    "provider": provider_for_model_id(str(r["model_id"])),
                    "count": count,
                    "observation_count": obs_count,
                    "observation_coverage": round(obs_count / count, 4) if count > 0 else 0.0,
                    "empty_output_count": empty_cnt,
                    "invalid_output_count": invalid_cnt,
                    "delivery_issue_count": issue_cnt,
                    # Denominator is observed rows only so unobserved legacy rows do not dilute the rate.
                    "delivery_issue_rate": round(issue_cnt / obs_count, 4) if obs_count > 0 else None,
                    "delivery_issue_rate_all": round(issue_cnt / count, 4) if count > 0 else None,
                }
            )
        return results

    PENDING_SAMPLE_PREFIX = "sample_pending:"

    def begin_sample(
        self,
        *,
        task: Dict[str, Any],
        expected_attempts: Optional[int] = None,
        known_attempt_ids: Optional[Sequence[str]] = None,
        autonomy_decision_ids: Optional[Sequence[str]] = None,
        route_snapshot_ids: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Register or update a pending sample checkpoint before work/dispatch completes.

        Uses the existing ``checkpoints`` table (prefix ``sample_pending:``) so interrupted
        or forgotten tasks surface in ``car sample pending`` and ``car recover``.
        """
        if not isinstance(task, dict):
            raise ValueError("task must be an object")
        task_id = str(task.get("task_id") or "").strip()
        if not task_id:
            raise ValueError("task.task_id is required")
        task_class = str(task.get("task_class") or "").strip()
        if task_class not in TASK_CLASSES:
            raise ValueError(f"task.task_class must be one of {TASK_CLASSES}")
        sample_kind = str(task.get("sample_kind") or "real").strip()
        if sample_kind not in SAMPLE_KINDS:
            raise ValueError(f"task.sample_kind must be one of {SAMPLE_KINDS}")
        if expected_attempts is not None and (type(expected_attempts) is not int or expected_attempts < 1):
            raise ValueError("expected_attempts must be a positive integer")
        existing_task = self._conn.execute(
            "SELECT status FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if existing_task is not None and str(existing_task["status"]) == "closed":
            raise ValueError(f"Task '{task_id}' is already closed; cannot reopen pending sample")

        host_thread_id = task.get("host_thread_id")
        if host_thread_id is not None:
            host_thread_id = str(host_thread_id).strip() or None

        attempt_ids = sorted({str(x).strip() for x in (known_attempt_ids or ()) if str(x).strip()})
        decision_ids = sorted({str(x).strip() for x in (autonomy_decision_ids or ()) if str(x).strip()})
        snap_ids = [str(x).strip() for x in (route_snapshot_ids or ()) if str(x).strip()]
        ck_key = f"{self.PENDING_SAMPLE_PREFIX}{task_id}"
        existing_ck = self.get_checkpoint(ck_key)
        now = utc_now_iso()
        if existing_ck is not None and existing_ck.get("stage") == "pending":
            prev = dict(existing_ck.get("payload") or {})
            started_at = prev.get("started_at") or now
            merged_attempts = sorted(set(prev.get("known_attempt_ids") or ()) | set(attempt_ids))
            merged_decisions = sorted(set(prev.get("autonomy_decision_ids") or ()) | set(decision_ids))
            merged_snaps: List[str] = []
            for s in list(prev.get("route_snapshot_ids") or ()) + snap_ids:
                ss = str(s).strip()
                if ss and ss not in merged_snaps:
                    merged_snaps.append(ss)
            eff_expected = expected_attempts if expected_attempts is not None else prev.get("expected_attempts")
            eff_host_tid = host_thread_id or prev.get("host_thread_id")
            created = False
        else:
            started_at = now
            merged_attempts = attempt_ids
            merged_decisions = decision_ids
            merged_snaps = []
            for s in snap_ids:
                if s not in merged_snaps:
                    merged_snaps.append(s)
            eff_expected = expected_attempts
            eff_host_tid = host_thread_id
            created = True

        payload = {
            "task_id": task_id,
            "task_class": task_class,
            "sample_kind": sample_kind,
            "is_synthetic": sample_kind in SYNTHETIC_SAMPLE_KINDS,
            "host_thread_id": eff_host_tid,
            "expected_attempts": eff_expected,
            "known_attempt_ids": merged_attempts,
            "autonomy_decision_ids": merged_decisions,
            "route_snapshot_ids": merged_snaps,
            "started_at": started_at,
        }
        assert_no_secret_in_value(payload, "sample_pending.payload")
        self.save_checkpoint(ck_key, task_id, "pending", payload)
        return {
            "checkpoint_key": ck_key,
            "task_id": task_id,
            "stage": "pending",
            "created": created,
            **payload,
        }

    def list_pending_samples(self, *, stale_after_seconds: int = 3600) -> List[Dict[str, Any]]:
        """List unclosed ``sample_pending:*`` checkpoints with age and autonomy gap info."""
        if stale_after_seconds < 0:
            raise ValueError("stale_after_seconds must be >= 0")
        has_ck = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='checkpoints'"
        ).fetchone() is not None
        if not has_ck:
            return []
        rows = self._conn.execute(
            "SELECT checkpoint_key, task_id, stage, payload_json, updated_at "
            "FROM checkpoints WHERE checkpoint_key LIKE ? AND stage = 'pending' "
            "ORDER BY updated_at ASC",
            (f"{self.PENDING_SAMPLE_PREFIX}%",),
        ).fetchall()
        now = datetime.now(timezone.utc)
        has_auto = self._autonomy_decisions_table_exists()
        out: List[Dict[str, Any]] = []
        for r in rows:
            tid = str(r["task_id"])
            try:
                payload = json.loads(r["payload_json"]) if r["payload_json"] else {}
                if not isinstance(payload, dict):
                    payload = {}
            except json.JSONDecodeError:
                payload = {}
            started_raw = payload.get("started_at") or r["updated_at"]
            age_seconds: Optional[float] = None
            try:
                dt = _parse_iso_utc_strict(started_raw, "started_at")
                age_seconds = max(0.0, (now - dt).total_seconds())
            except ValueError:
                age_seconds = None
            recorded_calls = self._conn.execute(
                "SELECT COUNT(*) FROM calls WHERE task_id = ?", (tid,)
            ).fetchone()[0]
            decision_ids = [str(x) for x in (payload.get("autonomy_decision_ids") or [])]
            missing_decisions: List[str] = []
            if has_auto:
                for did in decision_ids:
                    drow = self._conn.execute(
                        "SELECT outcome FROM autonomy_decisions WHERE decision_id = ?", (did,)
                    ).fetchone()
                    if drow is None or str(drow["outcome"]) == "unverified":
                        missing_decisions.append(did)
                unv_rows = self._conn.execute(
                    "SELECT decision_id FROM autonomy_decisions WHERE task_id = ? AND outcome = 'unverified'",
                    (tid,),
                ).fetchall()
                for urow in unv_rows:
                    udid = str(urow["decision_id"])
                    if udid not in missing_decisions:
                        missing_decisions.append(udid)
            else:
                missing_decisions = list(decision_ids)
            stale = age_seconds is not None and age_seconds >= stale_after_seconds
            out.append(
                {
                    "checkpoint_key": str(r["checkpoint_key"]),
                    "task_id": tid,
                    "task_class": payload.get("task_class"),
                    "sample_kind": payload.get("sample_kind", "real"),
                    "host_thread_id": payload.get("host_thread_id"),
                    "expected_attempts": payload.get("expected_attempts"),
                    "known_attempt_ids": payload.get("known_attempt_ids", []),
                    "recorded_calls_count": int(recorded_calls),
                    "autonomy_decision_ids": decision_ids,
                    "missing_autonomy_decisions": missing_decisions,
                    "started_at": started_raw,
                    "updated_at": str(r["updated_at"]),
                    "age_seconds": round(age_seconds, 2) if age_seconds is not None else None,
                    "stale": stale,
                }
            )
        return out

    def _find_unresolved_autonomy_decisions(
        self, task_id: str, extra_decision_ids: Sequence[str] = ()
    ) -> List[str]:
        unresolved: List[str] = []
        has_auto = self._autonomy_decisions_table_exists()
        for did in extra_decision_ids:
            did_s = str(did).strip()
            if not did_s:
                continue
            if not has_auto:
                if did_s not in unresolved:
                    unresolved.append(did_s)
                continue
            drow = self._conn.execute(
                "SELECT outcome FROM autonomy_decisions WHERE decision_id = ?", (did_s,)
            ).fetchone()
            if drow is None or str(drow["outcome"]) == "unverified":
                if did_s not in unresolved:
                    unresolved.append(did_s)
        if has_auto:
            for row in self._conn.execute(
                "SELECT decision_id FROM autonomy_decisions WHERE task_id = ? AND outcome = 'unverified'",
                (task_id,),
            ).fetchall():
                udid = str(row["decision_id"])
                if udid not in unresolved:
                    unresolved.append(udid)
        return unresolved

    def record_sample(
        self,
        *,
        task: Dict[str, Any],
        attempts: Optional[Sequence[Dict[str, Any]]] = None,
        expected_attempts: Optional[int] = None,
        require_autonomy_resolved: bool = False,
        outcome: Optional[Dict[str, Any]] = None,
        attributions: Optional[Sequence[Dict[str, Any]]] = None,
        policy_version: str = "v1",
        system_mode: str = "observe",
    ) -> Dict[str, Any]:
        """Atomically record a structured work item, its call attempts, outcome, and gated attributions.

        Design invariants:
        - Each retry / failed attempt is recorded as its own ``calls`` row so failures like
          ``empty_output``, ``invalid_output``, and ``timeout`` are never erased by a later pass.
        - Formal ``attributions`` are strictly gated: only rows under ``deterministic`` or ``human``
          verification with a non-empty ``evidence_ref``, a concrete ``model_id != 'unknown'``,
          and a non-``unknown`` ``contribution`` are inserted. Others are skipped with explicit reasons.
        - Reliable timing discipline: ``latency_ms`` requires ``duration_source`` in
          ``('end_to_end', 'host', 'manual')`` and rejects ``is_batch_shared=True``.
        - Never promotes lightweight ``experiences`` rows into ``attributions``.
        """
        if not isinstance(task, dict):
            raise ValueError("task must be an object")
        task_id = str(task.get("task_id") or "").strip()
        if not task_id:
            raise ValueError("task.task_id is required")
        task_class = str(task.get("task_class") or "").strip()
        if task_class not in TASK_CLASSES:
            raise ValueError(f"task.task_class must be one of {TASK_CLASSES}")
        risk_level = str(task.get("risk_level") or "low").strip()
        if risk_level not in RISK_LEVELS:
            raise ValueError(f"task.risk_level must be one of {RISK_LEVELS}")
        reversible = bool(task.get("reversible", True))
        mode = str(task.get("mode") or "auto").strip()
        if mode not in EXECUTION_MODES:
            raise ValueError(f"task.mode must be one of {EXECUTION_MODES}")
        budget_mode = str(task.get("budget_mode") or "observe").strip()
        if budget_mode not in BUDGET_MODES:
            raise ValueError(f"task.budget_mode must be one of {BUDGET_MODES}")
        max_calls = int(task.get("max_calls", max(10, len(attempts or ()))))
        if max_calls < 1:
            raise ValueError("task.max_calls must be >= 1")
        summary = str(task.get("summary") or "")
        assert_no_secret(summary, "task.summary")
        raw_meta = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
        metadata = dict(raw_meta)
        sample_kind_raw = task.get("sample_kind")
        if sample_kind_raw is None:
            sample_kind_raw = metadata.get("sample_kind", "real")
        sample_kind = str(sample_kind_raw).strip()
        if sample_kind not in SAMPLE_KINDS:
            raise ValueError(f"task.sample_kind must be one of {SAMPLE_KINDS}")
        provenance_raw = task.get("provenance")
        if provenance_raw is None:
            provenance_raw = metadata.get("provenance", "car_sample_record")
        provenance = str(provenance_raw).strip()
        if provenance not in SAMPLE_PROVENANCES:
            raise ValueError(f"task.provenance must be one of {SAMPLE_PROVENANCES}")
        is_synthetic_raw = task.get("is_synthetic")
        if is_synthetic_raw is not None and not isinstance(is_synthetic_raw, bool):
            raise ValueError("task.is_synthetic must be a boolean")
        is_synthetic = bool(is_synthetic_raw) if is_synthetic_raw is not None else (sample_kind in SYNTHETIC_SAMPLE_KINDS)
        if sample_kind in SYNTHETIC_SAMPLE_KINDS:
            is_synthetic = True
        metadata["sample_kind"] = sample_kind
        metadata["provenance"] = provenance
        metadata["is_synthetic"] = is_synthetic
        metadata.setdefault("sampling_source", provenance)
        host_thread_id = task.get("host_thread_id") or metadata.get("host_thread_id")
        if host_thread_id is not None:
            host_thread_id = str(host_thread_id).strip()
            if host_thread_id:
                metadata["host_thread_id"] = host_thread_id
        assert_no_secret_in_value(metadata, "task.metadata")
        candidate_models = task.get("candidate_models")
        if candidate_models is not None and not isinstance(candidate_models, list):
            raise ValueError("task.candidate_models must be a list of model IDs")

        attempts_list = list(attempts or ())
        attrs_list = list(attributions or ())
        if outcome is not None and not isinstance(outcome, dict):
            raise ValueError("outcome must be an object")

        # Validate attempts before touching DB
        prepared_attempts: List[Dict[str, Any]] = []
        dev_entries: List[Dict[str, Any]] = []
        call_route_links: Dict[str, str] = {}
        for idx, att in enumerate(attempts_list):
            if not isinstance(att, dict):
                raise ValueError(f"attempts[{idx}] must be an object")
            call_id = str(att.get("call_id") or "").strip()
            if not call_id:
                raise ValueError(f"attempts[{idx}].call_id is required")
            role = str(att.get("role") or "").strip()
            if role not in AGENT_ROLES:
                raise ValueError(f"attempts[{idx}].role must be one of {AGENT_ROLES}")
            phase = str(att.get("phase") or "execution").strip() or "execution"
            model_id = str(att.get("model_id") or "unknown").strip()
            if not is_valid_experience_model_id(model_id):
                raise ValueError(f"attempts[{idx}].model_id is invalid: {model_id!r}")
            dev_reason = att.get("deviation_reason")
            if dev_reason is not None:
                r_str = str(dev_reason).strip()
                if r_str:
                    assert_no_secret(r_str, f"attempts[{idx}].deviation_reason")
                    dev_entries.append(
                        {"call_id": call_id, "model_id": model_id, "role": role, "reason": r_str}
                    )
            route_snapshot_id_raw = att.get("route_snapshot_id")
            if route_snapshot_id_raw is not None:
                if not isinstance(route_snapshot_id_raw, str):
                    raise ValueError(f"attempts[{idx}].route_snapshot_id must be a string")
                rsid = route_snapshot_id_raw.strip()
                if rsid:
                    assert_no_secret(rsid, f"attempts[{idx}].route_snapshot_id")
                    call_route_links[call_id] = rsid
            allowed_statuses = CALL_STATUSES
            status = str(att.get("status") or "").strip()
            if status not in allowed_statuses:
                raise ValueError(f"attempts[{idx}].status must be one of {allowed_statuses}")
            error_kind = att.get("error_kind")
            if error_kind is not None:
                error_kind = str(error_kind).strip()
                if error_kind not in EXPERIENCE_ERROR_KINDS:
                    raise ValueError(f"attempts[{idx}].error_kind must be one of {EXPERIENCE_ERROR_KINDS}")
            is_batch_shared = bool(att.get("is_batch_shared", False))
            latency_ms = att.get("latency_ms")
            started_at = att.get("started_at")
            ended_at = att.get("ended_at")
            duration_source = att.get("duration_source")
            derived_ms: Optional[int] = None
            if started_at is not None or ended_at is not None:
                if started_at is None or ended_at is None:
                    raise ValueError(f"attempts[{idx}] requires both started_at and ended_at")
                dt_start = _parse_iso_utc_strict(started_at, f"attempts[{idx}].started_at")
                dt_end = _parse_iso_utc_strict(ended_at, f"attempts[{idx}].ended_at")
                if dt_end < dt_start:
                    raise ValueError(f"attempts[{idx}].ended_at must not precede started_at")
                derived_ms = int(round((dt_end - dt_start).total_seconds() * 1000.0))
            if latency_ms is None and derived_ms is not None:
                latency_ms = derived_ms
            if latency_ms is not None:
                if is_batch_shared:
                    raise ValueError(
                        f"attempts[{idx}] cannot assign shared batch latency to an individual model"
                    )
                if isinstance(latency_ms, bool) or not isinstance(latency_ms, int) or latency_ms < 0:
                    raise ValueError(f"attempts[{idx}].latency_ms must be a non-negative integer")
                if derived_ms is not None and abs(latency_ms - derived_ms) > 1000:
                    raise ValueError(
                        f"attempts[{idx}].latency_ms ({latency_ms}) disagrees with "
                        f"started_at/ended_at ({derived_ms}ms) by more than 1000ms"
                    )
                if duration_source not in EXPERIENCE_DURATION_SOURCES:
                    raise ValueError(
                        f"attempts[{idx}].duration_source is required when latency_ms is provided "
                        f"(one of {EXPERIENCE_DURATION_SOURCES})"
                    )
            elif duration_source is not None:
                raise ValueError(f"attempts[{idx}].duration_source requires latency_ms or started_at/ended_at")

            notes_raw = str(att.get("notes") or "")
            assert_no_secret(notes_raw, f"attempts[{idx}].notes")
            if duration_source is not None:
                tag = f"duration_source={duration_source}"
                notes = f"{notes_raw}; {tag}".strip("; ") if tag not in notes_raw else notes_raw
            else:
                notes = notes_raw

            protocol_valid = att.get("protocol_valid")
            if protocol_valid is not None and not isinstance(protocol_valid, bool):
                raise ValueError(f"attempts[{idx}].protocol_valid must be a boolean or null")

            cost_usd = att.get("cost_usd")
            if cost_usd is not None and not _is_non_negative_number(cost_usd):
                raise ValueError(f"attempts[{idx}].cost_usd must be a non-negative finite number")

            prepared_attempts.append(
                {
                    "call_id": call_id,
                    "idempotency_key": str(att.get("idempotency_key") or f"sample:{task_id}:{call_id}"),
                    "role": role,
                    "phase": phase,
                    "model_id": model_id,
                    "status": status,
                    "latency_ms": latency_ms,
                    "duration_source": duration_source,
                    "error_kind": error_kind,
                    "protocol_valid": protocol_valid,
                    "cost_usd": float(cost_usd) if cost_usd is not None else None,
                    "cost_is_estimated": bool(att.get("cost_is_estimated", False)),
                    "input_tokens": att.get("input_tokens"),
                    "output_tokens": att.get("output_tokens"),
                    "reasoning_tokens": att.get("reasoning_tokens"),
                    "cached_tokens": att.get("cached_tokens"),
                    "notes": notes,
                }
            )

        if expected_attempts is not None:
            if type(expected_attempts) is not int or expected_attempts < 1 or len(prepared_attempts) != expected_attempts:
                raise ValueError("expected_attempts must match a positive attempt count")
            for field in ("call_id", "idempotency_key"):
                if len({a[field] for a in prepared_attempts}) != expected_attempts:
                    raise ValueError(f"duplicate {field} in final sample")
            if sum(a["role"] == "orchestrator" for a in prepared_attempts) != 1:
                raise ValueError("final sample requires exactly one orchestrator")
            if not isinstance(outcome, dict) or any(a["status"] == "skipped" for a in prepared_attempts):
                raise ValueError("final sample requires an outcome and non-skipped attempts")

        # Validate outcome
        outcome_status: Optional[str] = None
        outcome_vtype = "none"
        outcome_summary = ""
        if outcome is not None:
            outcome_status = str(outcome.get("status") or "").strip()
            if outcome_status not in OUTCOME_STATUSES:
                raise ValueError(f"outcome.status must be one of {OUTCOME_STATUSES}")
            outcome_vtype = str(outcome.get("verification_type") or "none").strip()
            if outcome_vtype not in VERIFICATION_TYPES:
                raise ValueError(f"outcome.verification_type must be one of {VERIFICATION_TYPES}")
            for bfield in ("first_pass_success", "rework_required", "positive_correction", "negative_flip"):
                bval = outcome.get(bfield)
                if bval is not None and not isinstance(bval, bool):
                    raise ValueError(f"outcome.{bfield} must be a boolean or null")
            if outcome.get("protocol_violation") is not None and not isinstance(outcome.get("protocol_violation"), bool):
                raise ValueError("outcome.protocol_violation must be a boolean or null")
            outcome_summary = str(outcome.get("summary") or "")
            assert_no_secret(outcome_summary, "outcome.summary")

        # Validate attributions syntax before transaction
        for idx, attr in enumerate(attrs_list):
            if not isinstance(attr, dict):
                raise ValueError(f"attributions[{idx}] must be an object")
            role = str(attr.get("role") or "").strip()
            if role not in AGENT_ROLES:
                raise ValueError(f"attributions[{idx}].role must be one of {AGENT_ROLES}")
            model_id = str(attr.get("model_id") or "unknown").strip()
            if not is_valid_experience_model_id(model_id):
                raise ValueError(f"attributions[{idx}].model_id is invalid: {model_id!r}")
            contrib = str(attr.get("contribution") or "").strip()
            if contrib not in CONTRIBUTION_TYPES:
                raise ValueError(f"attributions[{idx}].contribution must be one of {CONTRIBUTION_TYPES}")
            notes = str(attr.get("notes") or "")
            assert_no_secret(notes, f"attributions[{idx}].notes")

        calls_inserted = 0
        calls_skipped = 0
        calls_enriched = 0
        attrs_inserted = 0
        attrs_skipped_duplicate = 0
        attribution_skipped_reasons: List[Dict[str, Any]] = []
        bypassed_route = False
        warnings: List[str] = []

        def _cost_matches(existing_cost: Any, new_cost: Any) -> bool:
            if new_cost is None:
                return True
            if existing_cost is None:
                return False
            return abs(float(existing_cost) - float(new_cost)) <= 1e-8

        with self.transaction():
            existing_task = self._conn.execute(
                "SELECT task_class, summary, risk_level, reversible, execution_path, "
                "deliberation_level, candidate_models_json, metadata_json "
                "FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if existing_task is None:
                meta_for_new = dict(metadata)
                has_decision_snapshot = (
                    (isinstance(meta_for_new.get("decision_snapshot"), dict) and bool(meta_for_new.get("decision_snapshot")))
                    or (isinstance(meta_for_new.get("route_snapshots"), list) and bool(meta_for_new.get("route_snapshots")))
                )
                bypassed_route = not has_decision_snapshot
                meta_for_new["bypassed_route"] = bypassed_route
                if dev_entries:
                    by_cid_new: Dict[str, Dict[str, Any]] = {}
                    for entry in dev_entries:
                        by_cid_new[str(entry["call_id"])] = entry
                    meta_for_new["dispatch_deviations"] = [
                        by_cid_new[c] for c in sorted(by_cid_new)
                    ]
                if call_route_links:
                    meta_for_new["call_route_links"] = dict(sorted(call_route_links.items()))
                self.record_task(
                    task_id=task_id,
                    task_class=task_class,
                    risk_level=risk_level,
                    reversible=reversible,
                    mode=mode,
                    budget_mode=budget_mode,
                    max_calls=max_calls,
                    policy_version=str(task.get("policy_version") or policy_version),
                    system_mode=str(task.get("system_mode") or system_mode),
                    summary=summary,
                    task_budget_usd=task.get("task_budget_usd"),
                    execution_path=task.get("execution_path"),
                    deliberation_level=task.get("deliberation_level"),
                    candidate_models=candidate_models,
                    metadata=meta_for_new,
                )
            else:
                if str(existing_task["task_class"]) != task_class:
                    raise ValueError(
                        f"Conflicting task_class for existing task '{task_id}': "
                        f"stored={existing_task['task_class']!r}, incoming={task_class!r}"
                    )
                if "risk_level" in task and str(existing_task["risk_level"]) != risk_level:
                    raise ValueError(
                        f"Conflicting risk_level for existing task '{task_id}': "
                        f"stored={existing_task['risk_level']!r}, incoming={risk_level!r}"
                    )
                if "reversible" in task and bool(existing_task["reversible"]) != reversible:
                    raise ValueError(
                        f"Conflicting reversible flag for existing task '{task_id}': "
                        f"stored={bool(existing_task['reversible'])!r}, incoming={reversible!r}"
                    )
                try:
                    existing_meta = json.loads(existing_task["metadata_json"]) if existing_task["metadata_json"] else {}
                    if not isinstance(existing_meta, dict):
                        existing_meta = {}
                except json.JSONDecodeError:
                    existing_meta = {}
                merged_meta = dict(existing_meta)
                for k, v in metadata.items():
                    if k not in merged_meta:
                        merged_meta[k] = v
                has_decision_snapshot = (
                    (isinstance(merged_meta.get("decision_snapshot"), dict) and bool(merged_meta.get("decision_snapshot")))
                    or (isinstance(merged_meta.get("route_snapshots"), list) and bool(merged_meta.get("route_snapshots")))
                )
                bypassed_route = not has_decision_snapshot
                merged_meta["bypassed_route"] = bypassed_route
                if dev_entries or isinstance(existing_meta.get("dispatch_deviations"), list):
                    by_cid_old: Dict[str, Dict[str, Any]] = {}
                    for entry in (existing_meta.get("dispatch_deviations") or []):
                        if isinstance(entry, dict) and entry.get("call_id"):
                            by_cid_old[str(entry["call_id"])] = entry
                    for entry in dev_entries:
                        by_cid_old[str(entry["call_id"])] = entry
                    if by_cid_old:
                        merged_meta["dispatch_deviations"] = [
                            by_cid_old[c] for c in sorted(by_cid_old)
                        ]
                if call_route_links or isinstance(existing_meta.get("call_route_links"), dict):
                    merged_links: Dict[str, str] = {}
                    old_links = existing_meta.get("call_route_links")
                    if isinstance(old_links, dict):
                        for k, v in old_links.items():
                            ks, vs = str(k).strip(), str(v).strip()
                            if ks and vs:
                                merged_links[ks] = vs
                    for k, v in call_route_links.items():
                        merged_links[k] = v
                    if merged_links:
                        merged_meta["call_route_links"] = dict(sorted(merged_links.items()))
                try:
                    existing_cands = json.loads(existing_task["candidate_models_json"]) if existing_task["candidate_models_json"] else []
                except json.JSONDecodeError:
                    existing_cands = []
                new_cands = existing_cands if existing_cands else (candidate_models or [])
                self._conn.execute(
                    """
                    UPDATE tasks
                    SET updated_at = ?,
                        summary = CASE WHEN summary = '' THEN ? ELSE summary END,
                        execution_path = COALESCE(execution_path, ?),
                        deliberation_level = COALESCE(deliberation_level, ?),
                        candidate_models_json = ?,
                        metadata_json = ?
                    WHERE task_id = ?
                    """,
                    (
                        utc_now_iso(),
                        summary,
                        task.get("execution_path"),
                        task.get("deliberation_level"),
                        json.dumps(new_cands, ensure_ascii=False),
                        json.dumps(merged_meta, ensure_ascii=False),
                        task_id,
                    ),
                )

            for att in prepared_attempts:
                by_id = self._conn.execute(
                    "SELECT call_id, idempotency_key, task_id, role, phase, model_id, status, "
                    "latency_ms, error_kind, cost_usd, input_tokens, output_tokens, "
                    "reasoning_tokens, cached_tokens, protocol_valid, notes "
                    "FROM calls WHERE call_id = ?",
                    (att["call_id"],),
                ).fetchone()
                by_key = self._conn.execute(
                    "SELECT call_id, idempotency_key, task_id, role, phase, model_id, status, "
                    "latency_ms, error_kind, cost_usd, input_tokens, output_tokens, "
                    "reasoning_tokens, cached_tokens, protocol_valid, notes "
                    "FROM calls WHERE idempotency_key = ?",
                    (att["idempotency_key"],),
                ).fetchone()
                if by_id is not None and by_key is not None and by_id["call_id"] != by_key["call_id"]:
                    raise ValueError(
                        f"Conflicting call_id '{att['call_id']}' and idempotency_key "
                        f"'{att['idempotency_key']}' match different existing calls"
                    )
                existing_call = by_id if by_id is not None else by_key
                if existing_call is not None:
                    new_pv = _opt_bool(att["protocol_valid"])
                    same = (
                        existing_call["task_id"] == task_id
                        and existing_call["role"] == att["role"]
                        and existing_call["phase"] == att["phase"]
                        and existing_call["model_id"] == att["model_id"]
                        and existing_call["status"] == att["status"]
                        and existing_call["error_kind"] == att["error_kind"]
                        and (att["latency_ms"] is None or existing_call["latency_ms"] in (None, att["latency_ms"]))
                        and _cost_matches(existing_call["cost_usd"], att["cost_usd"])
                        and (att["input_tokens"] is None or existing_call["input_tokens"] in (None, att["input_tokens"]))
                        and (att["output_tokens"] is None or existing_call["output_tokens"] in (None, att["output_tokens"]))
                        and (att["reasoning_tokens"] is None or existing_call["reasoning_tokens"] in (None, att["reasoning_tokens"]))
                        and (att["cached_tokens"] is None or existing_call["cached_tokens"] in (None, att["cached_tokens"]))
                        and (new_pv is None or existing_call["protocol_valid"] in (None, new_pv))
                    )
                    if not same:
                        raise ValueError(
                            f"Conflicting call_id/idempotency_key '{att['call_id']}' already exists with different fields"
                        )
                    if existing_call["latency_ms"] is None and att["latency_ms"] is not None:
                        existing_notes = str(existing_call["notes"] or "")
                        tag = f"duration_source={att['duration_source']}" if att["duration_source"] else ""
                        enriched_notes = (
                            f"{existing_notes}; {tag}".strip("; ")
                            if tag and tag not in existing_notes
                            else existing_notes
                        )
                        self._conn.execute(
                            "UPDATE calls SET latency_ms = ?, notes = ? WHERE call_id = ?",
                            (att["latency_ms"], enriched_notes, existing_call["call_id"]),
                        )
                        calls_enriched += 1
                    else:
                        calls_skipped += 1
                    continue

                inserted = self.record_call(
                    call_id=att["call_id"],
                    idempotency_key=att["idempotency_key"],
                    task_id=task_id,
                    role=att["role"],
                    phase=att["phase"],
                    model_id=att["model_id"],
                    status=att["status"],
                    input_tokens=att["input_tokens"],
                    output_tokens=att["output_tokens"],
                    reasoning_tokens=att["reasoning_tokens"],
                    cached_tokens=att["cached_tokens"],
                    cost_usd=att["cost_usd"],
                    cost_is_estimated=att["cost_is_estimated"],
                    latency_ms=att["latency_ms"],
                    protocol_valid=att["protocol_valid"],
                    error_kind=att["error_kind"],
                    notes=att["notes"],
                )
                if inserted:
                    calls_inserted += 1
                else:
                    calls_skipped += 1

            effective_vtype: Optional[str] = None
            existing_outcome_row = self._conn.execute(
                "SELECT verification_type FROM outcomes WHERE task_id = ?", (task_id,)
            ).fetchone()
            if outcome is not None and outcome_status is not None:
                if existing_outcome_row is not None:
                    prev_vt = str(existing_outcome_row["verification_type"])
                    if prev_vt in ("deterministic", "human") and outcome_vtype not in ("deterministic", "human"):
                        raise ValueError(
                            f"Refusing to downgrade verification_type for task '{task_id}' "
                            f"from trusted '{prev_vt}' to '{outcome_vtype}'"
                        )
                self.record_outcome(
                    task_id=task_id,
                    status=outcome_status,
                    verification_type=outcome_vtype,
                    first_pass_success=outcome.get("first_pass_success"),
                    rework_required=outcome.get("rework_required"),
                    positive_correction=outcome.get("positive_correction"),
                    negative_flip=outcome.get("negative_flip"),
                    protocol_violation=bool(outcome.get("protocol_violation", False)),
                    experiment_group=outcome.get("experiment_group"),
                    summary=outcome_summary,
                )
                effective_vtype = outcome_vtype
            else:
                effective_vtype = str(existing_outcome_row["verification_type"]) if existing_outcome_row else None

            for idx, attr in enumerate(attrs_list):
                participant_id = str(attr.get("participant_id") or f"{attr['role']}:{attr['model_id']}").strip()
                role = str(attr["role"]).strip()
                model_id = str(attr["model_id"]).strip()
                contrib = str(attr["contribution"]).strip()
                evidence_ref = str(attr.get("evidence_ref") or "").strip() or None
                notes = str(attr.get("notes") or "")

                skip_reason: Optional[str] = None
                if effective_vtype is None:
                    skip_reason = "no_outcome"
                elif effective_vtype not in ("deterministic", "human"):
                    skip_reason = "untrusted_verification"
                elif not evidence_ref:
                    skip_reason = "missing_evidence_ref"
                elif model_id == "unknown":
                    skip_reason = "unknown_model"
                elif contrib == "unknown":
                    skip_reason = "unknown_contribution"

                if skip_reason is not None:
                    attribution_skipped_reasons.append(
                        {"index": idx, "model_id": model_id, "role": role, "reason": skip_reason}
                    )
                    continue

                dup = self._conn.execute(
                    """
                    SELECT id FROM attributions
                    WHERE task_id = ? AND participant_id = ? AND role = ?
                      AND model_id = ? AND contribution = ? AND COALESCE(evidence_ref, '') = COALESCE(?, '')
                    """,
                    (task_id, participant_id, role, model_id, contrib, evidence_ref),
                ).fetchone()
                if dup is not None:
                    attrs_skipped_duplicate += 1
                    continue

                self.record_attribution(
                    task_id=task_id,
                    participant_id=participant_id,
                    role=role,
                    model_id=model_id,
                    contribution=contrib,
                    evidence_ref=evidence_ref,
                    notes=notes,
                )
                attrs_inserted += 1

            ck_key = f"{self.PENDING_SAMPLE_PREFIX}{task_id}"
            pending_ck = self.get_checkpoint(ck_key)
            ck_decision_ids: List[str] = []
            ck_expected: Optional[int] = None
            if pending_ck is not None and pending_ck.get("stage") == "pending":
                ck_payload = pending_ck.get("payload") if isinstance(pending_ck.get("payload"), dict) else {}
                ck_decision_ids = [str(x) for x in (ck_payload.get("autonomy_decision_ids") or [])]
                if isinstance(ck_payload.get("expected_attempts"), int):
                    ck_expected = int(ck_payload["expected_attempts"])
            missing_autonomy = self._find_unresolved_autonomy_decisions(task_id, ck_decision_ids)
            if require_autonomy_resolved and missing_autonomy:
                raise ValueError(
                    f"Unresolved or missing autonomy decisions for task '{task_id}': {missing_autonomy}"
                )
            total_calls_for_task = int(
                self._conn.execute("SELECT COUNT(*) FROM calls WHERE task_id = ?", (task_id,)).fetchone()[0]
            )
            pending_closed = False
            if pending_ck is not None and pending_ck.get("stage") == "pending" and outcome is not None:
                eff_exp = expected_attempts if expected_attempts is not None else ck_expected
                if eff_exp is None or total_calls_for_task >= eff_exp:
                    closed_payload = dict(pending_ck.get("payload") or {})
                    closed_payload.update(
                        {
                            "closed_at": utc_now_iso(),
                            "calls_total": total_calls_for_task,
                            "outcome_status": outcome_status,
                            "verification_type": effective_vtype,
                            "missing_autonomy_decisions": missing_autonomy,
                        }
                    )
                    self.save_checkpoint(ck_key, task_id, "closed", closed_payload)
                    pending_closed = True

        if bypassed_route:
            warnings.append(
                f"Task '{task_id}' has no persisted decision_snapshot (car route --record appears "
                "to have been bypassed before dispatch); route replay and recommendation funnel "
                "stats will omit this task."
            )

        return {
            "task_id": task_id,
            "calls_inserted": calls_inserted,
            "calls_enriched": calls_enriched,
            "calls_skipped_duplicate": calls_skipped,
            "outcome_recorded": outcome is not None,
            "verification_type": effective_vtype,
            "attributions_inserted": attrs_inserted,
            "attributions_skipped_duplicate": attrs_skipped_duplicate,
            "attributions_skipped_reasons": attribution_skipped_reasons,
            "missing_autonomy_decisions": missing_autonomy,
            "pending_checkpoint_closed": pending_closed,
            "bypassed_route": bypassed_route,
            "warnings": warnings,
        }

    def summarize_recommendation_alignment(self, task_id: str) -> Dict[str, Any]:
        """Read-only comparison of recommended models vs actual non-orchestrator calls."""
        tid = str(task_id)
        row = self._conn.execute(
            "SELECT metadata_json FROM tasks WHERE task_id = ?", (tid,)
        ).fetchone()
        if row is None:
            return {
                "task_id": tid,
                "matched": False,
                "recommended_models": [],
                "actual_models": [],
                "deviations": [],
                "deviation_count": 0,
                "route_snapshot_count": 0,
                "reason": "task_not_found",
            }
        try:
            meta = json.loads(row["metadata_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except json.JSONDecodeError:
            meta = {}

        def _extract_rec(snap_obj: Dict[str, Any]) -> List[str]:
            rec_raw = (
                snap_obj.get("recommended_models")
                or snap_obj.get("selected_models")
                or [m for _, m in (snap_obj.get("role_assignments") or []) if m]
            )
            return [str(m) for m in rec_raw if m]

        raw_snaps = meta.get("route_snapshots")
        snapshots: List[Dict[str, Any]] = [
            s for s in (raw_snaps if isinstance(raw_snaps, list) else []) if isinstance(s, dict) and s
        ]
        if not snapshots and isinstance(meta.get("decision_snapshot"), dict) and meta.get("decision_snapshot"):
            snapshots = [meta["decision_snapshot"]]

        recommended_union: List[str] = []
        for s in snapshots:
            for m in _extract_rec(s):
                if m not in recommended_union:
                    recommended_union.append(m)

        call_rows = self._conn.execute(
            "SELECT call_id, model_id FROM calls WHERE task_id = ? AND role != 'orchestrator' ORDER BY model_id, call_id",
            (tid,),
        ).fetchall()
        actual = sorted({str(r["model_id"]) for r in call_rows})
        call_links = meta.get("call_route_links") if isinstance(meta.get("call_route_links"), dict) else {}

        raw_devs = meta.get("dispatch_deviations")
        by_cid: Dict[str, Dict[str, Any]] = {}
        if isinstance(raw_devs, list):
            for d in raw_devs:
                if isinstance(d, dict) and d.get("call_id"):
                    by_cid[str(d["call_id"])] = {
                        "call_id": str(d.get("call_id") or ""),
                        "model_id": d.get("model_id"),
                        "role": d.get("role"),
                        "reason": d.get("reason"),
                    }
        devs = [by_cid[c] for c in sorted(by_cid)]
        matched = (
            not devs
            and bool(recommended_union or actual)
            and sorted(set(actual)) == sorted(set(recommended_union))
        )
        result: Dict[str, Any] = {
            "task_id": tid,
            "matched": matched,
            "recommended_models": recommended_union,
            "actual_models": actual,
            "deviations": devs,
            "deviation_count": len(devs),
            "route_snapshot_count": len(snapshots),
        }
        if len(snapshots) > 1 or call_links:
            phase_alignments: List[Dict[str, Any]] = []
            for idx, s in enumerate(snapshots):
                sid = str(s.get("route_snapshot_id") or f"snapshot_{idx}")
                s_rec = _extract_rec(s)
                if sid and call_links:
                    s_actual = sorted(
                        {
                            str(r["model_id"])
                            for r in call_rows
                            if str(call_links.get(str(r["call_id"])) or "") == sid
                        }
                    )
                else:
                    s_actual = actual
                phase_alignments.append(
                    {
                        "route_snapshot_id": sid,
                        "recommended_models": s_rec,
                        "actual_models": s_actual,
                        "matched": bool(s_rec or s_actual) and sorted(set(s_actual)) == sorted(set(s_rec)),
                        "linked_by_call_id": bool(sid and call_links),
                    }
                )
            result["phase_alignments"] = phase_alignments
            if call_links:
                unlinked_calls = [
                    str(r["call_id"])
                    for r in call_rows
                    if str(r["call_id"]) not in call_links
                ]
                result["unlinked_call_ids"] = unlinked_calls
        return result

    def build_model_funnel(
        self,
        model_ids: Optional[Sequence[str]] = None,
        task_class: Optional[str] = None,
        role: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Read-only model funnel from candidate -> available -> eligible -> recommended -> called -> verified pass."""
        funnel_keys = (
            "candidate_count",
            "available_count",
            "excluded_count",
            "eligible_count",
            "recommended_count",
            "called_count",
            "verified_pass_count",
        )
        target_ids = [str(m) for m in model_ids if str(m)] if model_ids is not None else None
        stats: Dict[str, Dict[str, Any]] = {}

        def _ensure(mid: str) -> Dict[str, Any]:
            if mid not in stats:
                stats[mid] = {**{k: 0 for k in funnel_keys}, "exclusion_reasons": {}}
            return stats[mid]

        if target_ids is not None:
            for mid in target_ids:
                _ensure(mid)

        query = "SELECT task_id, candidate_models_json, excluded_models_json, metadata_json FROM tasks"
        params: List[Any] = []
        if task_class is not None:
            query += " WHERE task_class = ?"
            params.append(task_class)

        valid_task_ids: set = set()
        synthetic_excluded = 0
        tasks_with_snapshot = 0
        tasks_without_snapshot = 0
        for trow in self._conn.execute(query, params).fetchall():
            try:
                meta = json.loads(trow["metadata_json"] or "{}")
                if not isinstance(meta, dict):
                    meta = {}
            except json.JSONDecodeError:
                meta = {}
            if meta.get("is_synthetic") or meta.get("sample_kind") in SYNTHETIC_SAMPLE_KINDS:
                synthetic_excluded += 1
                continue
            tid = str(trow["task_id"])
            valid_task_ids.add(tid)
            try:
                cands = json.loads(trow["candidate_models_json"] or "[]") or []
            except json.JSONDecodeError:
                cands = []
            try:
                excl_raw = json.loads(trow["excluded_models_json"] or "{}") or {}
                excl = excl_raw if isinstance(excl_raw, dict) else {}
            except json.JSONDecodeError:
                excl = {}
            raw_snaps = meta.get("route_snapshots")
            snaps: List[Dict[str, Any]] = [
                s for s in (raw_snaps if isinstance(raw_snaps, list) else []) if isinstance(s, dict) and s
            ]
            if not snaps and isinstance(meta.get("decision_snapshot"), dict) and meta.get("decision_snapshot"):
                snaps = [meta["decision_snapshot"]]
            if snaps:
                tasks_with_snapshot += 1
            else:
                tasks_without_snapshot += 1
            cand_set = {str(m) for m in cands}
            avail_set: set = set()
            rec_set: set = set()
            for snap in snaps:
                s_avail = snap.get("available_models") if isinstance(snap.get("available_models"), list) else cands
                s_rec = (
                    snap.get("recommended_models")
                    or snap.get("selected_models")
                    or [m for _, m in (snap.get("role_assignments") or []) if m]
                )
                avail_set.update(str(m) for m in s_avail if m)
                rec_set.update(str(m) for m in s_rec if m)
            if not snaps:
                avail_set = set(cand_set)
            cand_set.update(avail_set)

            seen_mids = set(cand_set) | set(excl.keys()) | avail_set | rec_set
            for mid in seen_mids:
                if target_ids is not None and mid not in target_ids:
                    continue
                st = _ensure(mid)
                if mid in cand_set:
                    st["candidate_count"] += 1
                if mid in avail_set:
                    st["available_count"] += 1
                if mid in excl:
                    st["excluded_count"] += 1
                    rsn = str(excl[mid])
                    st["exclusion_reasons"][rsn] = st["exclusion_reasons"].get(rsn, 0) + 1
                if mid in cand_set and mid not in excl:
                    st["eligible_count"] += 1
                if mid in rec_set:
                    st["recommended_count"] += 1

        verified_pairs: set = set()
        call_rows = self._conn.execute(
            "SELECT c.task_id, c.model_id, c.role, o.status AS o_status, o.verification_type AS o_vtype "
            "FROM calls c LEFT JOIN outcomes o ON o.task_id = c.task_id"
        ).fetchall()
        for crow in call_rows:
            tid = str(crow["task_id"])
            mid = str(crow["model_id"])
            c_role = str(crow["role"])
            if tid not in valid_task_ids or c_role == "orchestrator":
                continue
            if role is not None and c_role != role:
                continue
            if target_ids is not None and mid not in target_ids:
                continue
            st = _ensure(mid)
            st["called_count"] += 1
            if crow["o_status"] == "pass" and crow["o_vtype"] in ("deterministic", "human"):
                pair = (tid, mid)
                if pair not in verified_pairs:
                    verified_pairs.add(pair)
                    st["verified_pass_count"] += 1

        return {
            "models": stats,
            "synthetic_tasks_excluded": synthetic_excluded,
            "tasks_total": len(valid_task_ids),
            "tasks_with_snapshot": tasks_with_snapshot,
            "tasks_without_snapshot": tasks_without_snapshot,
            "task_class": task_class,
            "role": role,
        }

    @staticmethod
    def _row_val(row: Any, key: str, default: Any = None) -> Any:
        if isinstance(row, dict):
            return row.get(key, default)
        try:
            return row[key]
        except Exception:
            return default

    @classmethod
    def collection_health(
        cls,
        rows: Sequence[Any],
        task_count: int,
        *,
        task_meta_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
        outcome_vtype_by_task: Optional[Dict[str, str]] = None,
        trusted_attr_tasks: Optional[set] = None,
        linked_telemetry_call_ids: Optional[set] = None,
        linked_telemetry_task_ids: Optional[set] = None,
        pending_samples: Optional[Sequence[Dict[str, Any]]] = None,
        unverified_autonomy_count: int = 0,
        telemetry_summary: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        latest = None
        day = week = invalid = 0
        tmeta = task_meta_by_id or {}
        ovtypes = outcome_vtype_by_task or {}
        attr_tasks = trusted_attr_tasks or set()
        tel_calls = linked_telemetry_call_ids or set()
        tel_tasks = linked_telemetry_task_ids or set()
        pend = list(pending_samples or ())

        by_sample_kind: Counter[str] = Counter()
        by_credibility: Counter[str] = Counter()
        real_rows: List[Any] = []
        synthetic_count = 0

        for row in rows:
            try:
                stamp = _parse_iso_utc_strict(cls._row_val(row, "created_at"), "created_at")
            except ValueError:
                invalid += 1
            else:
                if stamp > now:
                    invalid += 1
                else:
                    latest = max(stamp, latest) if latest else stamp
                    day += now - stamp <= timedelta(days=1)
                    week += now - stamp <= timedelta(days=7)

            tid = str(cls._row_val(row, "task_id") or "")
            cid = str(cls._row_val(row, "call_id") or "")
            mid = str(cls._row_val(row, "model_id") or "unknown")
            meta = tmeta.get(tid, {})
            skind = str(meta.get("sample_kind") or "unknown")
            if skind not in SAMPLE_KINDS:
                skind = "unknown"
            is_syn = bool(meta.get("is_synthetic", False)) or skind in SYNTHETIC_SAMPLE_KINDS
            by_sample_kind[skind] += 1

            if is_syn:
                tier = "synthetic_excluded"
                synthetic_count += 1
            else:
                real_rows.append(row)
                has_host = (cid and cid in tel_calls) or (tid and tid in tel_tasks)
                vt = ovtypes.get(tid, "none")
                if has_host:
                    tier = "verified_host_telemetry"
                elif vt in ("deterministic", "human") and mid != "unknown" and tid in attr_tasks:
                    tier = "verified_task_record"
                else:
                    tier = "unverified_task_record"
            by_credibility[tier] += 1

        main_tasks = {
            cls._row_val(r, "task_id")
            for r in rows
            if cls._row_val(r, "role") == "orchestrator" and cls._row_val(r, "status") != "skipped"
        }
        tasks_without_orch = max(0, task_count - len(main_tasks))
        counts = {
            k: sum(cls._row_val(r, k) is not None for r in rows)
            for k in ("input_tokens", "output_tokens", "latency_ms")
        }
        counts["non_estimated_cost_usd"] = sum(
            cls._row_val(r, "cost_usd") is not None and not cls._row_val(r, "cost_is_estimated", False)
            for r in rows
        )
        real_counts = {
            k: sum(cls._row_val(r, k) is not None for r in real_rows)
            for k in ("input_tokens", "output_tokens", "latency_ms")
        }
        real_counts["non_estimated_cost_usd"] = sum(
            cls._row_val(r, "cost_usd") is not None and not cls._row_val(r, "cost_is_estimated", False)
            for r in real_rows
        )

        # Heuristic naming-pattern hint ONLY (never silently reclassifies historical rows as test data).
        prefix_counts: Counter[str] = Counter()
        for tid in tmeta:
            parts = tid.split("-")
            if len(parts) >= 2 and parts[-1].isdigit():
                prefix_counts["-".join(parts[:-1])] += 1
        batch_prefix_hints = [
            {"prefix": pref, "task_count": cnt, "note": "heuristic_review_hint_not_classified"}
            for pref, cnt in sorted(prefix_counts.items())
            if cnt >= 5
        ]

        stale_pending = sum(1 for item in pend if item.get("stale"))
        warnings: List[str] = []
        if not rows:
            warnings.append("no_records")
        elif day == 0:
            warnings.append("no_recent_records_24h")

        anomalies: List[str] = list(warnings)
        if stale_pending > 0:
            anomalies.append("stale_pending_samples")
        if tasks_without_orch > 0:
            anomalies.append("tasks_missing_orchestrator")
        if unverified_autonomy_count > 0:
            anomalies.append("unverified_autonomy_decisions")
        if rows and counts["input_tokens"] == 0 and counts["output_tokens"] == 0:
            anomalies.append("zero_token_coverage")
        if rows and counts["latency_ms"] == 0:
            anomalies.append("zero_latency_coverage")
        if rows and counts["non_estimated_cost_usd"] == 0:
            anomalies.append("zero_cost_coverage")
        if telemetry_summary and telemetry_summary.get("total_events", 0) > 0:
            if telemetry_summary.get("unmatched_threads_count", 0) > 0:
                anomalies.append("unmatched_host_threads")
            host_calls_verified: Optional[int] = int(telemetry_summary.get("matched_threads_count", 0))
        else:
            host_calls_verified = None

        return {
            "last_registered_at": latest.isoformat() if latest else None,
            "last_24h": day,
            "last_7d": week,
            "invalid_or_future_timestamps": invalid,
            "warnings": warnings,
            "anomalies": anomalies,
            "by_role": dict(Counter(cls._row_val(r, "role") for r in rows)),
            "by_status": dict(Counter(cls._row_val(r, "status") for r in rows)),
            "by_sample_kind": dict(by_sample_kind),
            "by_credibility_tier": dict(by_credibility),
            "real_calls_total": len(real_rows),
            "synthetic_calls_excluded": synthetic_count,
            "tasks_without_orchestrator": tasks_without_orch,
            "pending_samples_count": len(pend),
            "stale_pending_samples_count": stale_pending,
            "unverified_autonomy_decisions_count": int(unverified_autonomy_count),
            "sample_key_count": sum(str(cls._row_val(r, "idempotency_key") or "").startswith("sample:") for r in rows),
            "host_calls_verified": host_calls_verified,
            "estimated_cost_count": sum(
                cls._row_val(r, "cost_usd") is not None and bool(cls._row_val(r, "cost_is_estimated", False))
                for r in rows
            ),
            "field_counts": counts,
            "coverage": {k: n / len(rows) if rows else None for k, n in counts.items()},
            "real_field_counts": real_counts,
            "real_coverage": {k: n / len(real_rows) if real_rows else None for k, n in real_counts.items()},
            "batch_prefix_hints": batch_prefix_hints,
            "telemetry": (
                {
                    k: telemetry_summary[k]
                    for k in (
                        "total_events",
                        "completions",
                        "completions_with_usage",
                        "turns",
                        "timed_turns_count",
                        "unique_threads",
                        "unique_subagent_threads",
                        "matched_threads_count",
                        "unmatched_threads_count",
                        "thread_coverage",
                        "subagent_coverage",
                        "token_totals",
                        "cost_available",
                        "per_completion_latency_available",
                        "turn_time_ms_available",
                    )
                    if k in telemetry_summary
                }
                if telemetry_summary
                else None
            ),
        }

    def summarize_sampling_health(
        self,
        available_models: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Summarize sampling pipeline health across registered formal tables and legacy experiences.

        Scope note: metrics reflect only records registered in this SQLite ledger; they cannot
        measure unlogged host calls.
        """
        task_rows = self._conn.execute(
            "SELECT task_id, status, metadata_json FROM tasks"
        ).fetchall()
        task_meta_by_id: Dict[str, Dict[str, Any]] = {}
        for tr in task_rows:
            try:
                tm = json.loads(tr["metadata_json"]) if tr["metadata_json"] else {}
                task_meta_by_id[str(tr["task_id"])] = tm if isinstance(tm, dict) else {}
            except json.JSONDecodeError:
                task_meta_by_id[str(tr["task_id"])] = {}
        tasks_total = len(task_rows)
        task_status_counts: Dict[str, int] = {}
        for r in task_rows:
            st = str(r["status"])
            task_status_counts[st] = task_status_counts.get(st, 0) + 1

        call_rows = self._conn.execute(
            "SELECT call_id, task_id, model_id, status, latency_ms, error_kind, role, created_at, "
            "idempotency_key, input_tokens, output_tokens, cost_usd, cost_is_estimated FROM calls"
        ).fetchall()
        calls_total = len(call_rows)
        timed_calls = 0
        empty_output_calls = 0
        invalid_output_calls = 0
        timeout_calls = 0
        error_calls = 0
        calls_by_model: Dict[str, Dict[str, Any]] = {}
        for r in call_rows:
            mid = str(r["model_id"])
            bucket = calls_by_model.setdefault(
                mid,
                {
                    "model_id": mid,
                    "provider": provider_for_model_id(mid),
                    "total": 0,
                    "observation_count": 0,
                    "skipped_count": 0,
                    "timed_count": 0,
                    "empty_output_count": 0,
                    "invalid_output_count": 0,
                    "timeout_count": 0,
                    "stability_issue_count": 0,
                    "error_count": 0,
                },
            )
            bucket["total"] += 1
            ek = r["error_kind"]
            st = str(r["status"])
            if st == "skipped" and ek is None:
                bucket["skipped_count"] += 1
            else:
                bucket["observation_count"] += 1
            if r["latency_ms"] is not None:
                timed_calls += 1
                bucket["timed_count"] += 1
            is_empty = ek == "empty_output"
            is_invalid = ek == "invalid_output"
            is_timeout = ek == "timeout" or st == "timeout"
            if is_empty:
                empty_output_calls += 1
                bucket["empty_output_count"] += 1
            if is_invalid:
                invalid_output_calls += 1
                bucket["invalid_output_count"] += 1
            if is_timeout:
                timeout_calls += 1
                bucket["timeout_count"] += 1
            if is_empty or is_invalid or is_timeout:
                bucket["stability_issue_count"] += 1
            if ek is not None or st in ("failed", "timeout", "error"):
                error_calls += 1
                bucket["error_count"] += 1

        for bucket in calls_by_model.values():
            tot = bucket["total"]
            obs = bucket["observation_count"]
            bucket["latency_coverage"] = round(bucket["timed_count"] / tot, 4) if tot > 0 else 0.0
            issue_cnt = bucket["empty_output_count"] + bucket["invalid_output_count"]
            bucket["delivery_issue_rate"] = round(issue_cnt / obs, 4) if obs > 0 else None
            bucket["delivery_issue_rate_all"] = round(issue_cnt / tot, 4) if tot > 0 else None

        outcome_rows = self._conn.execute(
            "SELECT task_id, status, verification_type FROM outcomes"
        ).fetchall()
        outcome_by_task = {str(r["task_id"]): dict(r) for r in outcome_rows}
        by_verification_type: Dict[str, int] = {}
        for r in outcome_rows:
            vt = str(r["verification_type"])
            by_verification_type[vt] = by_verification_type.get(vt, 0) + 1

        attr_rows = self._conn.execute(
            """
            SELECT a.task_id, a.model_id, a.contribution, a.evidence_ref, o.verification_type
            FROM attributions a
            LEFT JOIN outcomes o ON o.task_id = a.task_id
            """
        ).fetchall()
        trusted_attrs = 0
        untrusted_attrs = 0
        trusted_tasks: set[str] = set()
        attrs_by_model: Dict[str, Dict[str, int]] = {}
        attr_task_ids: set[str] = set()
        for r in attr_rows:
            tid = str(r["task_id"])
            attr_task_ids.add(tid)
            mid = str(r["model_id"])
            vt = r["verification_type"]
            has_evidence = bool(str(r["evidence_ref"] or "").strip())
            m_bucket = attrs_by_model.setdefault(mid, {"trusted": 0, "untrusted": 0})
            if (
                vt in ("deterministic", "human")
                and r["contribution"] != "unknown"
                and has_evidence
                and mid != "unknown"
            ):
                trusted_attrs += 1
                trusted_tasks.add(tid)
                m_bucket["trusted"] += 1
            else:
                untrusted_attrs += 1
                m_bucket["untrusted"] += 1

        # Diagnose tasks without trusted attributions
        unattributed_reasons: Dict[str, int] = {}
        task_models: Dict[str, set[str]] = {}
        for r in call_rows:
            task_models.setdefault(str(r["task_id"]), set()).add(str(r["model_id"]))
        for r in task_rows:
            tid = str(r["task_id"])
            if tid in trusted_tasks:
                continue
            out = outcome_by_task.get(tid)
            if out is None:
                reason = "no_outcome"
            elif out["verification_type"] not in ("deterministic", "human"):
                reason = "untrusted_verification"
            else:
                if tid not in attr_task_ids:
                    models_in_task = task_models.get(tid, set())
                    reason = "unknown_model" if models_in_task == {"unknown"} else "missing_attribution_or_evidence"
                else:
                    reason = "missing_evidence_or_unknown_contribution"
            unattributed_reasons[reason] = unattributed_reasons.get(reason, 0) + 1

        # Legacy lightweight experiences summary
        exp_summary = self.summarize_experiences()
        exp_list = self.list_experiences()
        exp_timed = sum(1 for e in exp_list if e.get("duration_ms") is not None)
        exp_obs = sum(
            1
            for e in exp_list
            if any(
                e.get(k) is not None
                for k in (
                    "duration_ms",
                    "duration_source",
                    "timeout",
                    "retry_count",
                    "complexity",
                    "verification_source",
                    "error_kind",
                    "context_bucket",
                )
            )
        )
        exp_empty = sum(1 for e in exp_list if e.get("error_kind") == "empty_output")
        exp_invalid = sum(1 for e in exp_list if e.get("error_kind") == "invalid_output")
        exp_timeout = sum(1 for e in exp_list if e.get("timeout") or e.get("error_kind") == "timeout")

        observed_models = sorted(
            set(calls_by_model.keys())
            | set(attrs_by_model.keys())
            | {str(e["model_id"]) for e in exp_list if e.get("model_id")}
        )
        alias_matches: List[Dict[str, Any]] = []
        unmapped_models: List[Dict[str, Any]] = []
        avail_clean = sorted({str(m).strip() for m in (available_models or ()) if isinstance(m, str) and m.strip()})
        avail_set = set(avail_clean)
        covered_canonical: set[str] = set()
        uncovered_models: List[str] = []
        if avail_clean:
            for mid in observed_models:
                resolved = resolve_model_identity(mid, avail_clean)
                if resolved["match_status"] in ("unique_alias", "ambiguous"):
                    alias_matches.append(resolved)
                elif resolved["match_status"] == "unmapped":
                    unmapped_models.append(resolved)
                if resolved["canonical_id"] in avail_set:
                    covered_canonical.add(resolved["canonical_id"])
            uncovered_models = [m for m in avail_clean if m not in covered_canonical]

        legacy_stab_map: Dict[str, Dict[str, int]] = {}
        for e in exp_list:
            mid = str(e.get("model_id") or "")
            if not mid:
                continue
            has_obs = any(
                e.get(k) is not None
                for k in (
                    "duration_ms",
                    "duration_source",
                    "timeout",
                    "retry_count",
                    "complexity",
                    "verification_source",
                    "error_kind",
                    "context_bucket",
                )
            )
            if not has_obs:
                continue
            sb = legacy_stab_map.setdefault(
                mid,
                {
                    "observation_count": 0,
                    "empty_output_count": 0,
                    "invalid_output_count": 0,
                    "timeout_count": 0,
                    "issue_count": 0,
                },
            )
            sb["observation_count"] += 1
            ek = e.get("error_kind")
            is_empty = ek == "empty_output"
            is_invalid = ek == "invalid_output"
            is_timeout = bool(e.get("timeout")) or ek == "timeout"
            if is_empty:
                sb["empty_output_count"] += 1
            if is_invalid:
                sb["invalid_output_count"] += 1
            if is_timeout:
                sb["timeout_count"] += 1
            if is_empty or is_invalid or is_timeout:
                sb["issue_count"] += 1

        return {
            "scope": "registered_records_only",
            "collection": self.collection_health(
                call_rows,
                tasks_total,
                task_meta_by_id=task_meta_by_id,
                outcome_vtype_by_task={str(r["task_id"]): str(r["verification_type"]) for r in outcome_rows},
                trusted_attr_tasks={
                    str(r["task_id"])
                    for r in attr_rows
                    if str(r["task_id"]) in {str(o["task_id"]) for o in outcome_rows if str(o["verification_type"]) in ("deterministic", "human")}
                    and bool(str(r["evidence_ref"] or "").strip())
                    and str(r["model_id"]) != "unknown"
                    and str(r["contribution"]) != "unknown"
                },
                linked_telemetry_call_ids=self._linked_telemetry_call_ids(),
                linked_telemetry_task_ids=self._linked_telemetry_task_ids(),
                pending_samples=self.list_pending_samples(),
                unverified_autonomy_count=self._count_unverified_autonomy_decisions(),
                telemetry_summary=self.summarize_telemetry_status(),
            ),
            "available_models_count": len(avail_clean) if avail_clean else None,
            "observed_models_count": len(observed_models),
            "covered_models_count": len(covered_canonical) if avail_clean else None,
            "uncovered_models": uncovered_models if avail_clean else [],
            "tasks": {
                "total": tasks_total,
                "open": task_status_counts.get("open", 0),
                "closed": task_status_counts.get("closed", 0),
                "pending_verification": task_status_counts.get("pending_verification", 0),
                "by_status": task_status_counts,
            },
            "calls": {
                "total": calls_total,
                "timed_count": timed_calls,
                "latency_coverage": round(timed_calls / calls_total, 4) if calls_total > 0 else 0.0,
                "empty_output_count": empty_output_calls,
                "invalid_output_count": invalid_output_calls,
                "timeout_count": timeout_calls,
                "error_count": error_calls,
                "by_model": [calls_by_model[k] for k in sorted(calls_by_model)],
            },
            "outcomes": {
                "total": len(outcome_rows),
                "by_verification_type": by_verification_type,
            },
            "attributions": {
                "total": len(attr_rows),
                "trusted_count": trusted_attrs,
                "untrusted_count": untrusted_attrs,
                "by_model": [
                    {"model_id": k, "provider": provider_for_model_id(k), **attrs_by_model[k]}
                    for k in sorted(attrs_by_model)
                ],
            },
            "unattributed_reasons": unattributed_reasons,
            "legacy_experiences": {
                "total": exp_summary["total"],
                "observation_count": exp_obs,
                "observation_coverage": round(exp_obs / exp_summary["total"], 4) if exp_summary["total"] > 0 else 0.0,
                "timed_count": exp_timed,
                "latency_coverage": round(exp_timed / exp_summary["total"], 4) if exp_summary["total"] > 0 else 0.0,
                "empty_output_count": exp_empty,
                "invalid_output_count": exp_invalid,
                "timeout_count": exp_timeout,
                "by_model_delivery": exp_summary.get("by_model_delivery", []),
                "by_model_timing": exp_summary.get("by_model_timing", []),
                "by_model_stability": [
                    {"model_id": k, "provider": provider_for_model_id(k), **legacy_stab_map[k]}
                    for k in sorted(legacy_stab_map)
                ],
            },
            "alias_matches": alias_matches,
            "unmapped_models": unmapped_models,
        }

    def _count_unverified_autonomy_decisions(self) -> int:
        if not self._autonomy_decisions_table_exists():
            return 0
        row = self._conn.execute(
            "SELECT COUNT(*) FROM autonomy_decisions WHERE outcome = 'unverified'"
        ).fetchone()
        return int(row[0]) if row else 0

    def host_telemetry_table_exists(self) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='host_telemetry_events'"
            ).fetchone()
            is not None
        )

    def ensure_telemetry_table(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS host_telemetry_events (
                event_key TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                event_type TEXT NOT NULL,
                thread_id TEXT,
                parent_thread_id TEXT,
                prompt_id TEXT,
                model TEXT,
                model_provider TEXT,
                canonical_model_id TEXT,
                attempt INTEGER,
                input_tokens INTEGER,
                output_tokens INTEGER,
                cache_read_tokens INTEGER,
                cache_creation_tokens INTEGER,
                turn_time_ms INTEGER,
                status TEXT,
                depth INTEGER,
                is_resumed INTEGER,
                cost_usd REAL,
                session_anchor TEXT NOT NULL,
                line_no INTEGER NOT NULL,
                imported_at TEXT NOT NULL,
                linked_task_id TEXT,
                linked_call_id TEXT
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_host_tel_thread ON host_telemetry_events(thread_id)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_host_tel_type ON host_telemetry_events(event_type)"
        )

    def _linked_telemetry_call_ids(self) -> set:
        if not self.host_telemetry_table_exists():
            return set()
        return {
            str(r[0])
            for r in self._conn.execute(
                "SELECT DISTINCT linked_call_id FROM host_telemetry_events WHERE linked_call_id IS NOT NULL"
            ).fetchall()
        }

    def _linked_telemetry_task_ids(self) -> set:
        if not self.host_telemetry_table_exists():
            return set()
        return {
            str(r[0])
            for r in self._conn.execute(
                "SELECT DISTINCT linked_task_id FROM host_telemetry_events WHERE linked_task_id IS NOT NULL"
            ).fetchall()
        }

    def _task_host_thread_map(self) -> Dict[str, str]:
        out: Dict[str, str] = {}
        rows = self._conn.execute("SELECT task_id, metadata_json FROM tasks").fetchall()
        for r in rows:
            try:
                meta = json.loads(r["metadata_json"]) if r["metadata_json"] else {}
            except json.JSONDecodeError:
                continue
            if isinstance(meta, dict) and meta.get("host_thread_id"):
                out[str(meta["host_thread_id"]).strip()] = str(r["task_id"])
        return out

    def import_telemetry_events(self, events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        """Idempotently insert sanitized host telemetry events into ``host_telemetry_events``."""
        assert_no_secret_in_value(list(events), "host_telemetry_events")
        inserted = 0
        skipped = 0
        with self.transaction():
            self.ensure_telemetry_table()
            for ev in events:
                cur = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO host_telemetry_events (
                        event_key, source, event_type, thread_id, parent_thread_id, prompt_id,
                        model, model_provider, canonical_model_id, attempt,
                        input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                        turn_time_ms, status, depth, is_resumed, cost_usd,
                        session_anchor, line_no, imported_at, linked_task_id, linked_call_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ev["event_key"],
                        ev["source"],
                        ev["event_type"],
                        ev.get("thread_id"),
                        ev.get("parent_thread_id"),
                        ev.get("prompt_id"),
                        ev.get("model"),
                        ev.get("model_provider"),
                        ev.get("canonical_model_id"),
                        ev.get("attempt"),
                        ev.get("input_tokens"),
                        ev.get("output_tokens"),
                        ev.get("cache_read_tokens"),
                        ev.get("cache_creation_tokens"),
                        ev.get("turn_time_ms"),
                        ev.get("status"),
                        ev.get("depth"),
                        ev.get("is_resumed"),
                        None,
                        ev["session_anchor"],
                        int(ev["line_no"]),
                        ev["imported_at"],
                        ev.get("linked_task_id"),
                        ev.get("linked_call_id"),
                    ),
                )
                if cur.rowcount > 0:
                    inserted += 1
                else:
                    skipped += 1
        return {"inserted": inserted, "skipped_duplicate": skipped}

    def count_existing_telemetry_keys(self, event_keys: Sequence[str]) -> int:
        """Read-only count of ``event_keys`` already stored in ``host_telemetry_events``."""
        if not event_keys or not self.host_telemetry_table_exists():
            return 0
        unique_keys = list(dict.fromkeys(str(k) for k in event_keys if k))
        if not unique_keys:
            return 0
        found = 0
        chunk_size = 500
        for i in range(0, len(unique_keys), chunk_size):
            chunk = unique_keys[i : i + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            row = self._conn.execute(
                f"SELECT COUNT(*) FROM host_telemetry_events WHERE event_key IN ({placeholders})",
                tuple(chunk),
            ).fetchone()
            found += int(row[0]) if row else 0
        return found

    def list_unclosed_autonomy_decisions(self, limit: int = 20) -> Dict[str, Any]:
        """Read-only summary of autonomy_decisions still at outcome='unverified'."""
        exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='autonomy_decisions'"
        ).fetchone()
        if not exists:
            return {"count": 0, "items": []}
        total = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM autonomy_decisions WHERE outcome = 'unverified'"
            ).fetchone()[0]
        )
        rows = self._conn.execute(
            "SELECT decision_id, task_id, autonomy_level, decision_type, created_at "
            "FROM autonomy_decisions WHERE outcome = 'unverified' "
            "ORDER BY created_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        items = [
            {
                "decision_id": str(r["decision_id"]),
                "task_id": r["task_id"],
                "autonomy_level": str(r["autonomy_level"]),
                "decision_type": str(r["decision_type"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]
        return {"count": total, "items": items}

    def count_real_tasks_missing_snapshot(self) -> int:
        """Read-only count of non-synthetic tasks lacking a persisted decision_snapshot."""
        missing = 0
        for row in self._conn.execute("SELECT metadata_json FROM tasks").fetchall():
            try:
                meta = json.loads(row["metadata_json"] or "{}")
                if not isinstance(meta, dict):
                    meta = {}
            except json.JSONDecodeError:
                meta = {}
            if meta.get("is_synthetic") or meta.get("sample_kind") in SYNTHETIC_SAMPLE_KINDS:
                continue
            snap = meta.get("decision_snapshot")
            snaps = meta.get("route_snapshots")
            has_snap = (isinstance(snap, dict) and bool(snap)) or (isinstance(snaps, list) and bool(snaps))
            if not has_snap:
                missing += 1
        return missing

    def summarize_telemetry_status(self) -> Dict[str, Any]:
        """Read-only summary of imported host telemetry and thread linkage."""
        from .telemetry import summarize_telemetry_rows

        if not self.host_telemetry_table_exists():
            return summarize_telemetry_rows([])
        rows = self._conn.execute("SELECT * FROM host_telemetry_events").fetchall()
        tmap = self._task_host_thread_map()
        return summarize_telemetry_rows(rows, linked_thread_ids=set(tmap.keys()))

    def reconcile_telemetry(
        self,
        *,
        links: Optional[Sequence[Dict[str, Optional[str]]]] = None,
        enrich_null_fields: bool = False,
    ) -> Dict[str, Any]:
        """Reconcile imported host telemetry threads against registered CAR tasks/calls.

        Explicit ``links`` entries accept ``{thread_id, task_id, call_id?}``. Tasks whose
        ``metadata.host_thread_id`` matches a telemetry thread are linked automatically.
        When ``enrich_null_fields=True``, only ``NULL`` fields on the linked ``calls`` row
        are filled from deduplicated host telemetry (``input_tokens``, ``output_tokens``,
        ``cached_tokens``, and ``latency_ms`` from ``turn_time_ms`` with
        ``duration_source=host``). Non-null values are never overwritten and ``cost_usd``
        is never fabricated.
        """
        from .telemetry import summarize_telemetry_rows

        if not self.host_telemetry_table_exists():
            return {
                "table_exists": False,
                "links_applied": 0,
                "calls_enriched": 0,
                "summary": summarize_telemetry_rows([]),
            }

        link_items: List[Dict[str, Optional[str]]] = list(links or ())
        auto_map = self._task_host_thread_map()
        for tid, task_id in auto_map.items():
            if not any(it.get("thread_id") == tid for it in link_items):
                link_items.append({"thread_id": tid, "task_id": task_id, "call_id": None})

        links_applied = 0
        calls_enriched = 0
        multi_turn_warnings: List[Dict[str, Any]] = []
        with self.transaction():
            for item in link_items:
                tid = str(item.get("thread_id") or "").strip()
                task_id = str(item.get("task_id") or "").strip()
                call_id = str(item.get("call_id") or "").strip() or None
                if not tid or not task_id:
                    raise ValueError("Each telemetry link requires non-empty thread_id and task_id")
                trow = self._conn.execute(
                    "SELECT task_id FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
                if trow is None:
                    raise ValueError(f"Unknown task_id for telemetry link: {task_id}")
                if call_id is not None:
                    crow = self._conn.execute(
                        "SELECT call_id, task_id FROM calls WHERE call_id = ?", (call_id,)
                    ).fetchone()
                    if crow is None or str(crow["task_id"]) != task_id:
                        raise ValueError(f"Unknown or mismatched call_id '{call_id}' for task '{task_id}'")
                cur = self._conn.execute(
                    "UPDATE host_telemetry_events "
                    "SET linked_task_id = ?, linked_call_id = COALESCE(?, linked_call_id) "
                    "WHERE thread_id = ?",
                    (task_id, call_id, tid),
                )
                links_applied += cur.rowcount

            rows = self._conn.execute("SELECT * FROM host_telemetry_events").fetchall()
            summary = summarize_telemetry_rows(rows, linked_thread_ids=set(auto_map.keys()))

            if enrich_null_fields:
                thread_idx = {t["thread_id"]: t for t in summary["threads"]}
                for item in link_items:
                    tid = str(item.get("thread_id") or "").strip()
                    call_id = str(item.get("call_id") or "").strip() or None
                    if not call_id:
                        continue
                    tsum = thread_idx.get(tid)
                    if not tsum:
                        continue
                    if int(tsum.get("turn_count") or 0) > 1 or int(tsum.get("completions_with_usage") or 0) > 1:
                        multi_turn_warnings.append(
                            {
                                "thread_id": tid,
                                "call_id": call_id,
                                "turn_count": int(tsum.get("turn_count") or 0),
                                "completions_with_usage": int(tsum.get("completions_with_usage") or 0),
                                "note": "thread_aggregate_filled_into_single_call",
                            }
                        )
                    crow = self._conn.execute(
                        "SELECT input_tokens, output_tokens, cached_tokens, latency_ms, notes "
                        "FROM calls WHERE call_id = ?",
                        (call_id,),
                    ).fetchone()
                    if crow is None:
                        continue
                    updates: List[str] = []
                    params: List[Any] = []
                    if crow["input_tokens"] is None and tsum.get("input_tokens") is not None:
                        updates.append("input_tokens = ?")
                        params.append(int(tsum["input_tokens"]))
                    if crow["output_tokens"] is None and tsum.get("output_tokens") is not None:
                        updates.append("output_tokens = ?")
                        params.append(int(tsum["output_tokens"]))
                    if crow["cached_tokens"] is None and tsum.get("cache_read_tokens") is not None:
                        updates.append("cached_tokens = ?")
                        params.append(int(tsum["cache_read_tokens"]))
                    if crow["latency_ms"] is None and tsum.get("turn_time_ms_total") is not None:
                        updates.append("latency_ms = ?")
                        params.append(int(tsum["turn_time_ms_total"]))
                        notes_val = str(crow["notes"] or "")
                        if "duration_source=" not in notes_val:
                            notes_val = (notes_val + " | " if notes_val else "") + "duration_source=host;telemetry=zed_turn_time_ms"
                            updates.append("notes = ?")
                            params.append(notes_val)
                    if updates:
                        params.append(call_id)
                        self._conn.execute(
                            f"UPDATE calls SET {', '.join(updates)} WHERE call_id = ?",
                            tuple(params),
                        )
                        calls_enriched += 1

        return {
            "table_exists": True,
            "links_applied": links_applied,
            "calls_enriched": calls_enriched,
            "multi_turn_warnings": multi_turn_warnings,
            "summary": summary,
        }

    def intelligence(self) -> IntelligenceStore:
        """Return an IntelligenceStore bound to this Ledger connection."""
        return IntelligenceStore(self._conn)

    def _autonomy_decisions_table_exists(self) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='autonomy_decisions'"
            ).fetchone()
            is not None
        )

    def record_autonomy_decision(
        self,
        payload: Dict[str, Any],
        *,
        default_autonomy_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Persist a privacy-safe autonomous decision event (no raw code or secrets)."""
        from .autonomy import _parse_strict_bool

        if not isinstance(payload, dict):
            raise ValueError("autonomy decision payload must be a JSON object")
        decision_id = str(payload.get("decision_id") or secrets.token_hex(16)).strip()
        if not decision_id:
            raise ValueError("decision_id must be a non-empty string")
        assert_no_secret(decision_id, "autonomy.decision_id")
        task_id = str(payload["task_id"]).strip() if payload.get("task_id") is not None else None
        if task_id:
            assert_no_secret(task_id, "autonomy.task_id")
        decision_type = str(payload.get("decision_type") or "")
        if decision_type not in DECISION_TYPES:
            raise ValueError(f"invalid decision_type: {decision_type!r}; allowed: {', '.join(DECISION_TYPES)}")
        autonomy_level = str(payload.get("autonomy_level") or "")
        if autonomy_level not in AUTONOMY_LEVELS:
            raise ValueError(f"invalid autonomy_level: {autonomy_level!r}; allowed: {', '.join(AUTONOMY_LEVELS)}")
        deliberation_level = str(payload.get("deliberation_level") or "D0")
        if deliberation_level not in DELIBERATION_LEVELS:
            raise ValueError(f"invalid deliberation_level: {deliberation_level!r}; allowed: {', '.join(DELIBERATION_LEVELS)}")
        fallback_mode = (
            default_autonomy_mode
            if isinstance(default_autonomy_mode, str) and default_autonomy_mode in AUTONOMY_MODES
            else "balanced"
        )
        raw_mode = payload.get("autonomy_mode")
        autonomy_mode = str(raw_mode).strip() if raw_mode is not None and str(raw_mode).strip() else fallback_mode
        if autonomy_mode not in AUTONOMY_MODES:
            raise ValueError(f"invalid autonomy_mode: {autonomy_mode!r}; allowed: {', '.join(AUTONOMY_MODES)}")
        risk_level = str(payload.get("risk_level") or "medium")
        if risk_level not in RISK_LEVELS:
            raise ValueError(f"invalid risk_level: {risk_level!r}; allowed: {', '.join(RISK_LEVELS)}")
        decision_source = str(payload.get("decision_source") or "")
        if decision_source not in DECISION_SOURCES:
            raise ValueError(f"invalid decision_source: {decision_source!r}; allowed: {', '.join(DECISION_SOURCES)}")
        verification_type = str(payload.get("verification_type") or "none")
        if verification_type not in VERIFICATION_TYPES:
            raise ValueError(f"invalid verification_type: {verification_type!r}; allowed: {', '.join(VERIFICATION_TYPES)}")
        outcome = str(payload.get("outcome") or "unverified")
        if outcome not in OUTCOME_STATUSES:
            raise ValueError(f"invalid outcome: {outcome!r}; allowed: {', '.join(OUTCOME_STATUSES)}")
        reversible = int(_parse_strict_bool(payload.get("reversible"), "reversible", default=True))
        user_interruption = int(
            _parse_strict_bool(
                payload.get("user_interruption"),
                "user_interruption",
                default=(autonomy_level == "A4"),
            )
        )
        requires_authorization = int(
            _parse_strict_bool(payload.get("requires_authorization"), "requires_authorization", default=False)
        )
        raw_override = payload.get("user_override")
        if raw_override is None:
            user_override: Optional[int] = None
        elif isinstance(raw_override, bool):
            user_override = int(raw_override)
        else:
            raise ValueError("user_override must be a boolean or null")
        unauthorized_action = int(
            _parse_strict_bool(payload.get("unauthorized_action"), "unauthorized_action", default=False)
        )
        raw_models = payload.get("model_ids") or []
        if not isinstance(raw_models, list) or not all(isinstance(m, str) for m in raw_models):
            raise ValueError("model_ids must be a list of strings")
        model_ids = [m.strip() for m in raw_models if m.strip()]
        for idx, mid in enumerate(model_ids):
            assert_no_secret(mid, f"autonomy.model_ids[{idx}]")
        raw_notes = str(payload.get("notes") or "")
        assert_no_secret(raw_notes, "autonomy.notes")
        notes = raw_notes.strip()[:500]
        now = utc_now_iso()

        with self.transaction():
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS autonomy_decisions (
                    decision_id TEXT PRIMARY KEY,
                    task_id TEXT,
                    created_at TEXT NOT NULL,
                    decision_type TEXT NOT NULL,
                    autonomy_level TEXT NOT NULL,
                    deliberation_level TEXT NOT NULL,
                    autonomy_mode TEXT NOT NULL,
                    risk_level TEXT NOT NULL,
                    reversible INTEGER NOT NULL,
                    user_interruption INTEGER NOT NULL,
                    requires_authorization INTEGER NOT NULL DEFAULT 0,
                    decision_source TEXT NOT NULL,
                    verification_type TEXT NOT NULL DEFAULT 'none',
                    outcome TEXT NOT NULL DEFAULT 'unverified',
                    user_override INTEGER,
                    unauthorized_action INTEGER NOT NULL DEFAULT 0,
                    model_ids_json TEXT NOT NULL DEFAULT '[]',
                    notes TEXT NOT NULL DEFAULT ''
                )
                """
            )
            self._conn.execute(
                """
                INSERT INTO autonomy_decisions (
                    decision_id, task_id, created_at, decision_type, autonomy_level,
                    deliberation_level, autonomy_mode, risk_level, reversible,
                    user_interruption, requires_authorization, decision_source,
                    verification_type, outcome, user_override, unauthorized_action,
                    model_ids_json, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(decision_id) DO UPDATE SET
                    user_interruption=excluded.user_interruption,
                    decision_source=excluded.decision_source,
                    verification_type=excluded.verification_type,
                    outcome=excluded.outcome,
                    user_override=excluded.user_override,
                    unauthorized_action=excluded.unauthorized_action,
                    model_ids_json=CASE WHEN excluded.model_ids_json != '[]'
                                        THEN excluded.model_ids_json
                                        ELSE autonomy_decisions.model_ids_json END,
                    notes=excluded.notes
                """,
                (
                    decision_id,
                    task_id,
                    now,
                    decision_type,
                    autonomy_level,
                    deliberation_level,
                    autonomy_mode,
                    risk_level,
                    reversible,
                    user_interruption,
                    requires_authorization,
                    decision_source,
                    verification_type,
                    outcome,
                    user_override,
                    unauthorized_action,
                    json.dumps(model_ids, ensure_ascii=False),
                    notes,
                ),
            )
        return {
            "decision_id": decision_id,
            "task_id": task_id,
            "created_at": now,
            "decision_type": decision_type,
            "autonomy_level": autonomy_level,
            "deliberation_level": deliberation_level,
            "autonomy_mode": autonomy_mode,
            "outcome": outcome,
            "verification_type": verification_type,
            "user_interruption": bool(user_interruption),
            "user_override": None if user_override is None else bool(user_override),
            "unauthorized_action": bool(unauthorized_action),
            "model_ids": model_ids,
        }

    def list_autonomy_decisions(self, *, limit: int = 200) -> List[Dict[str, Any]]:
        """List recent autonomous decision rows without mutating older ledgers."""
        if not self._autonomy_decisions_table_exists():
            return []
        rows = self._conn.execute(
            """
            SELECT * FROM autonomy_decisions
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["reversible"] = bool(item["reversible"])
            item["user_interruption"] = bool(item["user_interruption"])
            item["requires_authorization"] = bool(item["requires_authorization"])
            item["user_override"] = None if item["user_override"] is None else bool(item["user_override"])
            item["unauthorized_action"] = bool(item["unauthorized_action"])
            try:
                item["model_ids"] = json.loads(item.pop("model_ids_json", "[]") or "[]")
            except json.JSONDecodeError:
                item["model_ids"] = []
            out.append(item)
        return out

    def summarize_autonomy_decisions(self, *, limit: int = 10000) -> Dict[str, Any]:
        """Compute summary metrics over recorded autonomous decisions."""
        from .autonomy import build_autonomy_stats

        eff_limit = max(1, int(limit))
        if not self._autonomy_decisions_table_exists():
            return build_autonomy_stats([], window_limit=eff_limit, truncated=False, total_available=0)
        total_row = self._conn.execute("SELECT COUNT(*) FROM autonomy_decisions").fetchone()
        total_available = int(total_row[0]) if total_row else 0
        rows = self.list_autonomy_decisions(limit=eff_limit)
        return build_autonomy_stats(
            rows,
            window_limit=eff_limit,
            truncated=(total_available > len(rows)),
            total_available=total_available,
        )


def compute_experiment_run_status(
    items: Sequence[Dict[str, Any]],
    *,
    budget_violation: bool = False,
    budget_exhausted: bool = False,
) -> str:
    """Single source of truth for deriving experiment_runs.status from item rows."""
    if budget_violation or any(i.get("status") == "cost_overrun" for i in items):
        return "budget_violation"
    if budget_exhausted or any(i.get("status") == "budget_blocked" for i in items):
        return "budget_exhausted"
    if items and all(i.get("status") == "completed" for i in items):
        return "completed"
    if any(i.get("status") in ("cost_unreconciled", "running") for i in items):
        return "needs_reconciliation"
    if any(i.get("status") == "cost_unknown" for i in items):
        return "blocked_cost_unknown"
    if any(i.get("status") == "failed" for i in items):
        return "partial_failed"
    return "paused"


def _opt_bool(value: Optional[bool]) -> Optional[int]:
    if value is None:
        return None
    return 1 if value else 0


def _validate_experience_observation(
    *,
    duration_ms: Any,
    duration_source: Any,
    timeout: Any,
    retry_count: Any,
    complexity: Any,
    verification_source: Any,
    error_kind: Any,
    context_bucket: Any,
) -> Dict[str, Any]:
    """Validate optional observation fields and return SQLite-ready column values.

    Raises ValueError before any database access so a rejected call has no side effects.
    `bool` is rejected wherever an integer is expected because `bool` is an `int` subclass.
    """
    if duration_ms is not None and not (type(duration_ms) is int and duration_ms > 0):
        raise ValueError("duration_ms must be a positive integer")
    if (duration_ms is None) != (duration_source is None):
        raise ValueError("duration_ms and duration_source must be provided together")
    if duration_source is not None and duration_source not in EXPERIENCE_DURATION_SOURCES:
        raise ValueError(
            f"duration_source must be one of {list(EXPERIENCE_DURATION_SOURCES)}"
        )
    if timeout is not None and type(timeout) is not bool:
        raise ValueError("timeout must be a boolean")
    if retry_count is not None and not (type(retry_count) is int and retry_count >= 0):
        raise ValueError("retry_count must be a non-negative integer")
    if complexity is not None and complexity not in EXPERIENCE_COMPLEXITY_LEVELS:
        raise ValueError(f"complexity must be one of {list(EXPERIENCE_COMPLEXITY_LEVELS)}")
    if verification_source is not None and verification_source not in EXPERIENCE_VERIFICATION_SOURCES:
        raise ValueError(
            f"verification_source must be one of {list(EXPERIENCE_VERIFICATION_SOURCES)}"
        )
    if error_kind is not None and error_kind not in EXPERIENCE_ERROR_KINDS:
        raise ValueError(f"error_kind must be one of {list(EXPERIENCE_ERROR_KINDS)}")
    if error_kind == "timeout" and timeout is not True:
        raise ValueError("error_kind 'timeout' requires timeout=True")
    if context_bucket is not None and context_bucket not in EXPERIENCE_CONTEXT_BUCKETS:
        raise ValueError(f"context_bucket must be one of {list(EXPERIENCE_CONTEXT_BUCKETS)}")
    return {
        "duration_ms": duration_ms,
        "duration_source": duration_source,
        "timeout": _opt_bool(timeout),
        "retry_count": retry_count,
        "complexity": complexity,
        "verification_source": verification_source,
        "error_kind": error_kind,
        "context_bucket": context_bucket,
    }
