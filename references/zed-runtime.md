# Zed Runtime Integration Reference

Use this guide when running inside Zed. Keep other skills/references host-agnostic; fall back to generic routing rules whenever these host tools are absent.

## 1. Exposed Tool Capabilities in Zed

When the following tools are present in the current session, use them directly instead of guessing:

| Tool / Parameter | Purpose | Rule |
|---|---|---|
| `list_agents_and_models` | Discover agents and models actually selectable right now | Discover before fresh delegation or explicit selection; reuse valid session inventory. Skip on Fast Path. |
| `spawn_agent` | Create a native Zed subagent | Prefer over inventing external orchestration. Pass complete self-contained context. |
| `spawn_agent.model` | Select a specific subagent model | Pass only an exact `models[].id` from the native agent entry where `is_native` is `true`. Pin even a selected default; see fallback below. |
| `spawn_agent.session_id` | Continue an existing subagent session | Reuse for related follow-ups while context stays valid. **Never combine `session_id` with `model`.** |
| Parallel native tool calls | Concurrent reads/searches/checks | Prefer over spawning subagents for independent lookups or deterministic operations. |

## 2. Discovery Order (Cross-Host + Zed)

1. `list_agents_and_models` (or equivalent host-provided runtime API).
2. Explicit model/agent settings exposed in the current session.
3. Provider model-list endpoints **only** when credentials, endpoint, and authorization are explicitly available.
4. User-maintained registry as a fallback.
5. Ask the user only for a missing detail that actually blocks the decision.

Do not inspect arbitrary files, environment variables, credentials, or hidden application state. Do not assume a model is callable merely because its name appeared in a config file or earlier conversation.

Cache discovery only for the current session; recheck after availability failures or configuration changes.

## 3. Known Zed Host Boundaries

Do **not** promise or imply capabilities that this skill cannot perform in Zed:

- **Cannot switch the parent agent's active model** directly unless the host exposes a control to do so. Recommend a model and let the user switch if needed.
- **Cannot intercept every underlying model request** made by the host.
- **Cannot read live exact billing telemetry** or guaranteed per-call token invoices from inside the skill.
- **Cannot automatically persist cross-session model profiles** unless explicitly configured and authorized by the user.
- **Cannot override parent model inheritance or configured subagent defaults** beyond the documented `spawn_agent` parameters.
- **ACP / external agents** are separate runtimes with their own model selection, authentication, tools, and permissions; never assume one is installed or authorized.

## 4. Exact-ID & Fallback Discipline

- Never invent, normalize, or paraphrase a model ID. Copy the exact string returned by `list_agents_and_models`.
- If a user requests a specific model that is absent or unsupported for native `spawn_agent`, mark it `unavailable` (or `unknown` if the listing is incomplete), explain clearly, and do **not** silently substitute another model.
- Only omit `model` to inherit the user's configured default when no specific override was requested and fallback is allowed.

For fresh delegation, discover once per valid session inventory, compare role fit and pin the exact native ID. Use static `* 任务` labels (batch: `* 01 任务`, stable across retries). Do not repeat the model name inside `label` when passing `model` explicitly—Zed already appends `· <model>`; add only the provider suffix on cross-provider name collisions, or `· 默认未确认` when `model` is omitted for allowed fallback. Use plain Markdown blockquotes for CAR chat only, escaping the leading asterisk; no bold or code styling. Recap blockers first, verification in words, role and exact requested ID once; never shorten call IDs. On resume reuse the prior label identity, never pass `model` with `session_id`.

Before broad exploration on non-Fast-Path work, the parent posts one `路由决策` notice (direct, planned delegation or blocked, with reason), even with zero children. Add a `主代理 · <name>` line only when the host explicitly supplies the active model name; never print a placeholder or discover models just for the notice.

## 5. Skill Installation Locations in Zed

- **Global (available in all projects):** `~/.agents/skills/cost-aware-router/SKILL.md`
  - Recommended companion entries via sibling relative symlinks: `~/.agents/skills/multi-model-deliberation -> cost-aware-router/multi-model-deliberation` and `~/.agents/skills/native-multi-agent -> cost-aware-router/native-multi-agent`.
  - When using `native-multi-agent`, keep real paths (`~/.agents/skills/cost-aware-router/agents/`, `~/.agents/skills/cost-aware-router/engine/`, and the `car` launcher in `PATH`) explicitly noted in personal `AGENTS.md` in case a host normalizes `../` lexically across symlinks.
- **Project-local (shared via repo):** `<project>/.agents/skills/cost-aware-router/SKILL.md` (keep sibling `agents/` and `engine/` reachable if also installing `native-multi-agent`).

See `README.md` for full setup, `car` launcher creation, initialization, verification, upgrade, and rollback steps. Opening the `cost-aware-router/` folder directly as a standalone workspace does **not** automatically register it in Zed's active skill catalog unless placed under one of the two locations above.
