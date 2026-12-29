# Capability Profile Reference

Use this guide only when comparing models or deciding whether the current agent has sufficient capability for a task. **Never evaluate all 18 dimensions by default** — activate only the dimensions relevant to the current task.

## Five Categories, 18 Capability Dimensions

### 1. Cognition
| Dimension | What to assess |
|---|---|
| `reasoning` | Multi-step logic, constraint satisfaction, edge-case analysis. |
| `planning` | Decomposing work into coherent, bounded, dependency-aware steps. |
| `instruction_following` | Respecting explicit user rules, style constraints, scope limits, and prohibitions. |
| `ambiguity_handling` | Recognizing missing requirements and asking focused questions instead of guessing. |
| `uncertainty_calibration` | Distinguishing verified facts from inferences; admitting unknowns instead of fabricating. |

### 2. Coding
| Dimension | What to assess |
|---|---|
| `code_generation` | Writing clean, idiomatic, working code for bounded specs. |
| `code_understanding` | Reading unfamiliar repos, tracing call graphs, and cross-file dependencies. |
| `debugging` | Isolating root causes from symptoms, reproducing issues, avoiding guesswork patches. |
| `architecture` | System design, interface boundaries, modularity, and long-term trade-offs. |
| `refactoring` | Behavior-preserving restructuring and safe migrations across files. |

### 3. Execution
| Dimension | What to assess |
|---|---|
| `tool_use` | Selecting appropriate tools and calling them with valid schemas. |
| `agentic_reliability` | Completing multi-step loops without drifting, looping, expanding scope, or skipping verification. |
| `structured_output` | Strictly producing valid JSON, YAML, schemas, or required formats. |

### 4. Context & Modality
| Dimension | What to assess |
|---|---|
| `long_context` | Accurate extraction and synthesis across large inputs. |
| `context_retention` | Keeping earlier decisions, rejected options, and constraints intact across turns. |
| `multimodal` | Accurately interpreting images, screenshots, diagrams, or formatted documents. |

### 5. Quality
| Dimension | What to assess |
|---|---|
| `verification` | Designing objective checks, running tests, and validating claims against evidence. |
| `review` | Finding real defects, omissions, and regressions independently. |

## High-Impact Gating Capabilities

Treat these as **gates**, not mere bonus scores, when the task requires them:

- **`instruction_following`:** A strong coder that ignores user rules (e.g. scope limits, no auto-commit, language rules, shell restrictions) is unsuitable for constraint-heavy execution.
- **`agentic_reliability`:** Single-shot quality does not imply stability over 20+ tool calls. Watch for repetition loops, lost goals, premature completion, and unverified claims.
- **`uncertainty_calibration`:** Critical when API versions, dependencies, docs, or runtime state may be stale or missing.
- **Effective context (not advertised window):** Separate:
  - `advertised_context`: provider marketing/spec window.
  - `available_context`: practical limit exposed by the current host/session.
  - `effective_context`: scale at which the model reliably uses information.
  - `retrieval_accuracy`: finding specific facts inside long context.
  - `context_retention`: keeping constraints across multi-turn execution.
  Never infer the last three from the advertised window size.

## Dynamic Domain Tags

Attach lightweight domain tags on demand rather than maintaining a rigid exhaustive list, e.g.:
`frontend`, `backend`, `database`, `devops`, `distributed-systems`, `data-analysis`, `technical-writing`, `research`, `mathematics`, `translation`, `ui-design`.

## Evidence Levels

Label every capability claim:

| Level | Meaning |
|---|---|
| `measured` | Backed by repeatable task outcomes under comparable conditions. |
| `observed` | Seen in real work in this environment, not controlled testing. |
| `declared` | From provider or host documentation only. |
| `unknown` | No reliable evidence. |

Never convert provider marketing claims or model self-ratings into `measured` scores.

## Operational Metadata (Track Separately)

- Inventory state: `available` / `configured_unverified` / `unavailable` / `unknown`
- Context limits (`advertised` vs `available` vs observed effective limit)
- Latency / speed tier, if known
- Billing schedule (only if verified; see `cost-and-budget.md`)
- Tool permissions, data boundaries, and supported modalities

## Session-Scoped Capability Record Template

Keep records concise and time-bounded (in-session by default; cross-session persistence requires explicit user opt-in and must exclude sensitive content):

```yaml
model_id:
provider:
model_version:
runtime:
task_type:
active_dimensions: []
evidence_level: observed | measured | declared | unknown
successful_outcomes: 0
failed_outcomes: 0
observations: []
limitations: []
last_observed:
```

Do not treat old observations as permanent truth; model versions, hosts, and tools change.

## Lightweight Capability Checks

Run a check **only** when the result can actually change the routing decision. Never run broad benchmarks by default or spend meaningful budget without permission.

- `planning`: short plan with dependencies and stop conditions.
- `code_generation` / `debugging`: small real task with an objective acceptance test.
- `reasoning`: constrained problem with a checkable answer.
- `tool_use`: harmless read-only call matching the real schema.
- `verification` / `review`: catch a known defect or verify a concrete claim against sources.

Keep prompts, context, tools, and acceptance criteria identical when comparing models.
