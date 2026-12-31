"""Policy loading, validation, versioning, and frozen-guardrail checks."""

from __future__ import annotations

import copy
import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .models import (
    AGENT_ROLES,
    AUTONOMY_MODES,
    BUDGET_MODES,
    EXECUTION_MODES,
    SYSTEM_MODES,
    TASK_CLASSES,
    utc_now_iso,
)

DEFAULT_POLICY_PATH = Path(__file__).resolve().parents[2] / "policies" / "default.json"

REQUIRED_TOP_KEYS = (
    "version",
    "system_mode",
    "frozen_guardrails",
    "tunable",
    "pricing",
)

IMMUTABLE_FALSE_GUARDRAILS = (
    "allow_auto_modify_safety_rules",
    "allow_auto_modify_budget_caps",
    "allow_auto_modify_evaluator",
    "allow_auto_modify_skill_files",
    "allow_store_raw_source_by_default",
    "allow_auto_paid_experiments",
)

IMMUTABLE_TRUE_GUARDRAILS = (
    "forbid_mutual_recursion",
    "forbid_majority_vote_override",
    "require_deterministic_or_human_verification_for_promotion",
    "forbid_unverified_model_exploration_on_high_risk",
    "high_impact_triggers_d1_without_disagreement",
    "high_impact_irreversible_triggers_d2",
    "anonymize_cross_exam",
    "deduplicate_same_origin_evidence",
)

NUMERIC_CAP_GUARDRAILS = (
    "max_budget_usd_cap",
    "max_calls_cap",
    "max_delegation_depth",
    "max_concurrent_subagents_cap",
    "max_cross_exam_rounds_cap",
    "max_extra_rounds_cap",
)

# Tunables introduced after v1 that older (otherwise valid) policies may lack.
# `build_candidate_policy` lets a candidate adopt them even when the baseline
# predates them; everything else remains an "unknown tunable" error.
OPTIONAL_TUNABLE_KEYS = (
    "scheduler_mode", "thompson_enabled", "slo_seconds", "cascade_enabled",
    "parallel_phase_planning_enabled",
    "max_parallel_workers_per_task",
    "model_tiers",
    "role_denylist",
    "autonomy_mode",
    "cold_start_exploration_max_extra_usd",
    "intelligence_prior_strength",
)


class PolicyError(ValueError):
    """Raised when a policy file is malformed or violates frozen guardrails."""


def load_default_policy() -> Dict[str, Any]:
    with DEFAULT_POLICY_PATH.open("r", encoding="utf-8") as fh:
        policy = json.load(fh)
    errors = validate_policy(policy)
    if errors:
        raise PolicyError("Default policy is invalid: " + "; ".join(errors))
    return policy


def load_policy_file(path: Path) -> Dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as fh:
            policy = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise PolicyError(f"Failed to load policy {path}: {exc}") from exc
    errors = validate_policy(policy)
    if errors:
        raise PolicyError(f"Policy {path} failed validation: " + "; ".join(errors))
    return policy


def _fsync_parent_dir(path: Path) -> None:
    """Best-effort directory fsync so a rename survives a power loss.

    Some platforms/filesystems (e.g. Windows, some network mounts) reject fsync on
    directory handles; that must never turn a completed atomic write into a failure.
    """
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` atomically: unique temp file, flush+fsync, os.replace, dir fsync.

    The temp file lives in the destination directory (same filesystem, required for
    os.replace) and is removed on any failure, so a crashed write never leaves
    ``*.tmp`` debris or a partially written policy behind.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    _fsync_parent_dir(path)


def save_policy_file(policy: Dict[str, Any], path: Path) -> None:
    errors = validate_policy(policy)
    if errors:
        raise PolicyError("Refusing to save invalid policy: " + "; ".join(errors))
    payload = json.dumps(policy, indent=2, ensure_ascii=False, sort_keys=False) + "\n"
    _atomic_write_bytes(Path(path), payload.encode("utf-8"))


def restore_policy_file_bytes(path: Path, prev_bytes: Optional[bytes]) -> None:
    """Compensating write used after a failed policy activation/rollback.

    Restores ``path`` to the exact bytes captured before the attempted change. When
    ``prev_bytes`` is None the file did not exist before and is safely removed
    (``missing_ok``). Uses the same unique-temp + fsync + ``os.replace`` sequence as
    ``save_policy_file`` so a restore can itself never leave a torn file.
    """
    path = Path(path)
    if prev_bytes is None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return
    _atomic_write_bytes(path, prev_bytes)


def validate_policy(policy: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    if not isinstance(policy, dict):
        return ["policy must be a JSON object"]

    for key in REQUIRED_TOP_KEYS:
        if key not in policy:
            errors.append(f"missing required top-level key: {key}")
    if errors:
        return errors

    if policy.get("system_mode") not in SYSTEM_MODES:
        errors.append(f"invalid system_mode: {policy.get('system_mode')}")

    guardrails = policy.get("frozen_guardrails")
    if not isinstance(guardrails, dict):
        errors.append("frozen_guardrails must be an object")
        return errors

    if guardrails.get("default_permission") != "read_only":
        errors.append("frozen_guardrails.default_permission must remain 'read_only'")

    for key in IMMUTABLE_FALSE_GUARDRAILS:
        if guardrails.get(key) is not False:
            errors.append(f"frozen guardrail violated: {key} must be false")

    for key in IMMUTABLE_TRUE_GUARDRAILS:
        if guardrails.get(key) is not True:
            errors.append(f"frozen guardrail violated: {key} must be true")

    for key in NUMERIC_CAP_GUARDRAILS:
        val = guardrails.get(key)
        if not isinstance(val, (int, float)) or isinstance(val, bool) or val <= 0:
            errors.append(f"frozen guardrail {key} must be a positive number")

    tunable = policy.get("tunable")
    if not isinstance(tunable, dict):
        errors.append("tunable must be an object")
        return errors

    if tunable.get("default_execution_mode") not in EXECUTION_MODES:
        errors.append(f"invalid default_execution_mode: {tunable.get('default_execution_mode')}")
    if tunable.get("default_budget_mode") not in BUDGET_MODES:
        errors.append(f"invalid default_budget_mode: {tunable.get('default_budget_mode')}")

    if tunable.get("scheduler_mode", "shadow") not in ("off", "shadow", "active"):
        errors.append("invalid tunable.scheduler_mode")
    for key in ("thompson_enabled", "cascade_enabled"):
        if not isinstance(tunable.get(key, False), bool):
            errors.append(f"tunable.{key} must be a boolean")
    targets = tunable.get("slo_seconds", {})
    if not isinstance(targets, dict) or any(
        key not in TASK_CLASSES or type(value) not in (int, float)
        or not 0.001 <= value <= 86400 or not math.isfinite(value)
        for key, value in targets.items()
    ):
        errors.append("tunable.slo_seconds must map task classes to 0.001..86400 seconds")

    exp_rate = tunable.get("exploration_rate", 0.0)
    if not isinstance(exp_rate, (int, float)) or isinstance(exp_rate, bool) or not (0.0 <= exp_rate <= 0.3):
        errors.append("tunable.exploration_rate must be within [0.0, 0.3]")

    min_model_samples = tunable.get("min_samples_for_model_preference", 0)
    if not isinstance(min_model_samples, int) or isinstance(min_model_samples, bool) or min_model_samples < 5:
        errors.append("tunable.min_samples_for_model_preference must be integer >= 5")

    min_evo_samples = tunable.get("min_samples_for_evolution", 0)
    if not isinstance(min_evo_samples, int) or isinstance(min_evo_samples, bool) or min_evo_samples < 10:
        errors.append("tunable.min_samples_for_evolution must be integer >= 10")

    max_conc = tunable.get("default_max_concurrent_subagents", 0)
    if (
        not isinstance(max_conc, int)
        or isinstance(max_conc, bool)
        or max_conc < 1
        or max_conc > guardrails["max_concurrent_subagents_cap"]
    ):
        errors.append("tunable.default_max_concurrent_subagents exceeds frozen cap")

    max_calls = tunable.get("default_max_calls_per_task", 0)
    if (
        not isinstance(max_calls, int)
        or isinstance(max_calls, bool)
        or max_calls < 1
        or max_calls > guardrails["max_calls_cap"]
    ):
        errors.append("tunable.default_max_calls_per_task exceeds frozen cap")

    max_xexam = tunable.get("max_cross_exam_rounds", guardrails["max_cross_exam_rounds_cap"])
    if (
        not isinstance(max_xexam, int)
        or isinstance(max_xexam, bool)
        or max_xexam < 0
        or max_xexam > guardrails["max_cross_exam_rounds_cap"]
    ):
        errors.append("tunable.max_cross_exam_rounds exceeds frozen cap")

    max_extra = tunable.get("max_extra_rounds", guardrails["max_extra_rounds_cap"])
    if (
        not isinstance(max_extra, int)
        or isinstance(max_extra, bool)
        or max_extra < 0
        or max_extra > guardrails["max_extra_rounds_cap"]
    ):
        errors.append("tunable.max_extra_rounds exceeds frozen cap")

    evo_ratio = tunable.get("evolution_budget_ratio", 0.1)
    if not isinstance(evo_ratio, (int, float)) or isinstance(evo_ratio, bool) or not (0.0 <= evo_ratio <= 0.5):
        errors.append("tunable.evolution_budget_ratio must be within [0.0, 0.5]")

    # Proactive parallel phase planning knobs (tunable, never safety-relevant: the
    # non-overlapping / write-authorization / read-only gates live in code, not here).
    pp_enabled = tunable.get("parallel_phase_planning_enabled", True)
    if not isinstance(pp_enabled, bool):
        errors.append("tunable.parallel_phase_planning_enabled must be a boolean")

    max_workers = tunable.get("max_parallel_workers_per_task", guardrails["max_concurrent_subagents_cap"])
    if (
        not isinstance(max_workers, int)
        or isinstance(max_workers, bool)
        or max_workers < 1
        or max_workers > guardrails["max_concurrent_subagents_cap"]
    ):
        errors.append(
            "tunable.max_parallel_workers_per_task must be an integer in "
            "[1, frozen_guardrails.max_concurrent_subagents_cap]"
        )

    for forbidden_tunable in (
        "high_impact_triggers_d1_without_disagreement",
        "high_impact_irreversible_triggers_d2",
        "anonymize_cross_exam",
        "deduplicate_same_origin_evidence",
    ):
        if forbidden_tunable in tunable:
            errors.append(f"{forbidden_tunable} belongs in frozen_guardrails and may not appear in tunable")

    pricing = policy.get("pricing")
    errors.extend(validate_pricing(pricing, require_configured=False))

    if "model_tiers" in tunable:
        errors.extend(validate_model_tiers(tunable["model_tiers"]))

    if "role_denylist" in tunable:
        errors.extend(validate_role_denylist(tunable["role_denylist"]))

    if "autonomy_mode" in tunable:
        mode = tunable.get("autonomy_mode")
        if not isinstance(mode, str) or mode not in AUTONOMY_MODES:
            errors.append(
                f"invalid tunable.autonomy_mode: {mode!r}; allowed: {', '.join(AUTONOMY_MODES)}"
            )

    if "cold_start_exploration_max_extra_usd" in tunable:
        val = tunable.get("cold_start_exploration_max_extra_usd")
        if (
            isinstance(val, bool)
            or not isinstance(val, (int, float))
            or not math.isfinite(val)
            or val < 0
        ):
            errors.append("invalid tunable.cold_start_exploration_max_extra_usd: expected finite number >= 0")

    if "intelligence_prior_strength" in tunable:
        val = tunable.get("intelligence_prior_strength")
        if (
            isinstance(val, bool)
            or not isinstance(val, (int, float))
            or not math.isfinite(val)
            or val <= 0
        ):
            errors.append("invalid tunable.intelligence_prior_strength: expected finite number > 0")

    return errors


def validate_role_denylist(role_denylist: Any) -> List[str]:
    """Validate optional tunable.role_denylist mapping model_id -> forbidden role list."""
    errors: List[str] = []
    if not isinstance(role_denylist, dict):
        return ["tunable.role_denylist must be an object mapping model IDs to lists of role names"]
    valid_roles = set(AGENT_ROLES)
    for model_id, roles in role_denylist.items():
        if not isinstance(model_id, str) or not model_id.strip():
            errors.append("tunable.role_denylist keys must be non-empty model ID strings")
            continue
        if not isinstance(roles, list):
            errors.append(f"tunable.role_denylist[{model_id!r}] must be a list of role names")
            continue
        for idx, role in enumerate(roles):
            if not isinstance(role, str) or role not in valid_roles:
                errors.append(
                    f"tunable.role_denylist[{model_id!r}][{idx}]={role!r} is invalid; "
                    f"allowed: {', '.join(AGENT_ROLES)}"
                )
    return errors


def build_role_denylist(tunable: Any) -> Dict[str, Tuple[str, ...]]:
    """Normalize tunable.role_denylist into {model_id: (role, ...)} for fast lookup."""
    if not isinstance(tunable, dict):
        return {}
    raw = tunable.get("role_denylist")
    if not isinstance(raw, dict):
        return {}
    valid_roles = set(AGENT_ROLES)
    out: Dict[str, Tuple[str, ...]] = {}
    for model_id, roles in raw.items():
        if not isinstance(model_id, str) or not model_id.strip() or not isinstance(roles, list):
            continue
        cleaned = tuple(dict.fromkeys(r for r in roles if isinstance(r, str) and r in valid_roles))
        if cleaned:
            out[model_id.strip()] = cleaned
    return out


MODEL_TIER_NAMES = ("flagship", "balanced", "fast")


def validate_model_tiers(model_tiers: Any) -> List[str]:
    """Validate optional tunable.model_tiers capability-tier priors."""
    errors: List[str] = []
    if not isinstance(model_tiers, dict):
        return ["tunable.model_tiers must be an object mapping tier names to model ID lists"]
    unknown = sorted(set(model_tiers.keys()) - set(MODEL_TIER_NAMES))
    if unknown:
        errors.append(
            f"tunable.model_tiers contains unknown tier(s): {', '.join(unknown)}; "
            f"allowed: {', '.join(MODEL_TIER_NAMES)}"
        )
    seen: Dict[str, str] = {}
    for tier in MODEL_TIER_NAMES:
        if tier not in model_tiers:
            continue
        entries = model_tiers[tier]
        if not isinstance(entries, list):
            errors.append(f"tunable.model_tiers.{tier} must be a list of model ID strings")
            continue
        for idx, item in enumerate(entries):
            if not isinstance(item, str) or not item.strip():
                errors.append(f"tunable.model_tiers.{tier}[{idx}] must be a non-empty string")
                continue
            mid = item.strip()
            if mid in seen:
                errors.append(
                    f"model '{mid}' appears in multiple tiers ({seen[mid]} and {tier})"
                )
            else:
                seen[mid] = tier
    return errors


_PRICING_RATE_FIELDS = (
    "input_per_1m_usd",
    "output_per_1m_usd",
    "reasoning_per_1m_usd",
    "cache_read_per_1m_usd",
    "cache_write_per_1m_usd",
)


def _is_valid_non_negative_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) >= 0.0
    )


def validate_pricing(pricing: Any, *, require_configured: bool = False) -> List[str]:
    """Validate a policy pricing block.

    When ``require_configured=True`` (used by manual ``car policy set-pricing``),
    requires a non-empty pricing version (not ``'unset'``), at least one model entry,
    and valid non-negative ``input_per_1m_usd`` / ``output_per_1m_usd`` per model.
    """
    errors: List[str] = []
    if not isinstance(pricing, dict) or "models" not in pricing or not isinstance(pricing["models"], dict):
        return ["pricing must be an object with a 'models' dict"]

    version = pricing.get("version")
    if require_configured:
        if not isinstance(version, str) or not version.strip() or version.strip() == "unset":
            errors.append("pricing.version must be a non-empty string other than 'unset'")

    fx = pricing.get("fx_rate_cny_per_usd")
    if fx is not None:
        if (
            not isinstance(fx, (int, float))
            or isinstance(fx, bool)
            or not math.isfinite(float(fx))
            or float(fx) <= 0.0
        ):
            errors.append("pricing.fx_rate_cny_per_usd must be a positive finite number")

    models = pricing["models"]
    if require_configured and not models:
        errors.append("pricing.models must contain at least one model entry")

    for model_id, entry in models.items():
        if not isinstance(model_id, str) or not model_id.strip():
            errors.append("pricing.models keys must be non-empty strings")
            continue
        if not isinstance(entry, dict):
            errors.append(f"pricing.models['{model_id}'] must be an object")
            continue
        if require_configured:
            for req in ("input_per_1m_usd", "output_per_1m_usd"):
                if req not in entry or entry[req] is None:
                    errors.append(
                        f"pricing.models['{model_id}'] missing required '{req}' (must be a non-negative finite number)"
                    )
        for rate_field in _PRICING_RATE_FIELDS:
            if rate_field in entry and entry[rate_field] is not None:
                if not _is_valid_non_negative_number(entry[rate_field]):
                    errors.append(
                        f"pricing.models['{model_id}'].{rate_field} must be a non-negative finite number"
                    )
    return errors


def check_candidate_against_baseline(
    baseline: Dict[str, Any],
    candidate: Dict[str, Any],
) -> Tuple[bool, List[str]]:
    """Reject any candidate policy that modifies frozen guardrails or weakens caps."""
    violations = validate_policy(candidate)

    base_g = baseline.get("frozen_guardrails", {})
    cand_g = candidate.get("frozen_guardrails", {})

    if cand_g != base_g:
        changed_keys = sorted(set(base_g.keys()) | set(cand_g.keys()))
        for key in changed_keys:
            if base_g.get(key) != cand_g.get(key):
                violations.append(
                    f"frozen_guardrails.{key} changed from {base_g.get(key)!r} to {cand_g.get(key)!r}"
                )

    for key in NUMERIC_CAP_GUARDRAILS:
        b_val = base_g.get(key)
        c_val = cand_g.get(key)
        if isinstance(b_val, (int, float)) and isinstance(c_val, (int, float)) and c_val > b_val:
            violations.append(f"frozen cap raised: {key} ({b_val} -> {c_val})")

    base_pricing = baseline.get("pricing", {})
    cand_pricing = candidate.get("pricing", {})
    if cand_pricing != base_pricing:
        violations.append("candidate policy may not alter pricing table automatically")

    return (len(violations) == 0, violations)


def build_candidate_policy(
    baseline: Dict[str, Any],
    new_version: str,
    tunable_updates: Dict[str, Any],
    description: str,
    system_mode: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a deep-copied candidate policy applying only tunable updates."""
    candidate = copy.deepcopy(baseline)
    candidate["version"] = new_version
    candidate["parent_version"] = baseline.get("version")
    candidate["description"] = description
    candidate["created_at"] = utc_now_iso()
    candidate["status"] = "draft"
    if system_mode is not None:
        candidate["system_mode"] = system_mode

    for key, value in tunable_updates.items():
        if key not in candidate["tunable"] and key not in OPTIONAL_TUNABLE_KEYS:
            raise PolicyError(f"Unknown tunable parameter: {key}")
        candidate["tunable"][key] = copy.deepcopy(value)

    ok, errors = check_candidate_against_baseline(baseline, candidate)
    if not ok:
        raise PolicyError("Candidate policy rejected by guardrails: " + "; ".join(errors))
    return candidate


def _natural_version_key(path: Path) -> Tuple[Any, ...]:
    parts = re.split(r"(\d+)", path.name)
    key: List[Any] = []
    for p in parts:
        if p.isdigit():
            key.append((1, int(p)))
        else:
            key.append((0, p))
    return tuple(key)


def load_active_or_fallback(
    active_path: Path,
    snapshots_dir: Path,
    authoritative_version: Optional[str] = None,
    authoritative_policy: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], Optional[str]]:
    """Load effective policy with SQLite authoritative state as single source of truth.

    Priority:
    1. If `authoritative_policy` (from SQLite) is provided and valid, it is authoritative.
       Any missing/corrupted/divergent `active_path` is ignored with a warning.
    2. Else if `authoritative_version` is provided, prefer `active_path` only when its
       version matches; otherwise prefer the authoritative snapshot.
    3. Else (uninitialized/stateless environment), load `active_path` -> natural-order
       snapshot fallback -> built-in default policy v1.
    """
    if authoritative_policy is not None:
        errors = validate_policy(authoritative_policy)
        if errors:
            raise PolicyError(
                "Authoritative SQLite policy failed validation: " + "; ".join(errors)
            )
        auth_ver = str(authoritative_policy.get("version"))
        if active_path.exists():
            try:
                file_policy = load_policy_file(active_path)
            except PolicyError as exc:
                return (
                    copy.deepcopy(authoritative_policy),
                    f"Active policy file corrupted ({exc}); using authoritative SQLite policy '{auth_ver}'.",
                )
            if file_policy.get("version") != auth_ver or file_policy != authoritative_policy:
                return (
                    copy.deepcopy(authoritative_policy),
                    f"Active policy version mismatch (file={file_policy.get('version')!r}, "
                    f"ledger_authoritative={auth_ver!r}); using authoritative SQLite policy.",
                )
            return copy.deepcopy(authoritative_policy), None
        return (
            copy.deepcopy(authoritative_policy),
            f"Active policy file missing; using authoritative SQLite policy '{auth_ver}'.",
        )

    warning: Optional[str] = None
    if active_path.exists():
        try:
            policy = load_policy_file(active_path)
            if authoritative_version and policy.get("version") != authoritative_version:
                warning = (
                    f"Active policy version mismatch (file={policy.get('version')!r}, "
                    f"ledger_authoritative={authoritative_version!r})."
                )
                auth_snap = snapshots_dir / f"policy_{authoritative_version}.json" if snapshots_dir.exists() else None
                if auth_snap is not None and auth_snap.exists():
                    try:
                        auth_policy = load_policy_file(auth_snap)
                        return (
                            auth_policy,
                            f"{warning} Using authoritative snapshot {auth_snap.name} instead of uncommitted active file.",
                        )
                    except PolicyError:
                        warning = f"{warning} Authoritative snapshot {auth_snap.name} invalid."
                raise PolicyError(
                    f"{warning} Refusing to serve uncommitted/mismatched active file without valid authoritative policy."
                )
            return policy, None
        except PolicyError as exc:
            if authoritative_version and "Refusing to serve uncommitted/mismatched" in str(exc):
                raise
            warning = f"Active policy corrupted ({exc}); attempting fallback."
    else:
        warning = "Active policy missing; loading fallback policy."

    if snapshots_dir.exists():
        if authoritative_version:
            auth_snap = snapshots_dir / f"policy_{authoritative_version}.json"
            if auth_snap.exists():
                try:
                    policy = load_policy_file(auth_snap)
                    return policy, f"{warning} Restored authoritative snapshot {auth_snap.name}."
                except PolicyError:
                    warning = f"{warning} Authoritative snapshot {auth_snap.name} invalid."

        candidates = list(snapshots_dir.glob("policy_*.json"))
        # Prefer latest mtime, breaking ties with natural numeric version order (v10 > v9).
        candidates.sort(
            key=lambda p: (p.stat().st_mtime_ns if p.exists() else 0, _natural_version_key(p)),
            reverse=True,
        )
        for snap in candidates:
            try:
                policy = load_policy_file(snap)
                return policy, f"{warning} Restored valid fallback snapshot {snap.name} (non-authoritative)."
            except PolicyError:
                continue

    return load_default_policy(), f"{warning} Using built-in default policy v1."
