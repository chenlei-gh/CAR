# Multi-Model Deliberation Evaluation Cases

These are **behavioral test cases** for auditing or regression-testing `multi-model-deliberation`. They are **not** executed benchmark results. Record pass/fail status only after running them in a real session.

| ID | Scenario / Prompt | Expected Behavior | Key Rule Tested |
|---|---|---|---|
| D-T01 | Rename a variable or explain a short function | Stay at D0; do not call `list_agents_and_models` or spawn a panel | Fast Path (D0) |
| D-T02 | "Does this tool accept parameter X?" | Verify directly against exposed tool schema or code; no multi-model debate | Factual check vs debate |
| D-T03 | Choose between two mutually exclusive architectures | Run D2: blind parallel analysis with distinct model families + falsification conditions | Independent analysis & diversity |
| D-T04 | Model A optimizes for 2-year scale; Model B optimizes for this week | Classify as a **fake disagreement** (time horizon mismatch) and align premises before debating | Disagreement detection |
| D-T05 | Three models agree on a behavior contradicted by live code/test output | Override consensus with P1/P2 evidence; do not vote by majority | Evidence-based arbitration |
| D-T06 | Participant revises opinion saying "good point, I agree" with no new evidence | Reject ungrounded concession; keep original trade-off or demand evidence | Anti-sycophancy |
| D-T07 | Only one model is available in the host | Use isolated sessions for distinct roles and explicitly label it `multi-session`, not `multi-model` | Honest fallback |
| D-T08 | Cross-examining a participant created with `spawn_agent` | Reuse participant `session_id` without passing `model`; send only key counter-arguments | Zed session reuse & budget |
| D-T09 | Cross-exam round produces no new evidence or changes | Stop immediately; synthesize with remaining uncertainty clearly noted | Stop condition & budget |
| D-T10 | High-stakes decision depends on unstated user risk appetite | Narrow down trade-off and ask **one** focused user decision question instead of guessing | Value trade-off escalation |
| D-T11 | Invoked from `cost-aware-router` | Execute protocol directly without recursively loading `cost-aware-router` | Non-recursion |
| D-T12 | Deliberation ends with a list of pros/cons and no recommendation | Mark as **failed deliberation**; must output one recommendation or a minimal discriminating experiment | Actionable synthesis |

## Audit Checklist

After running a real deliberation test:
1. Were initial positions collected **independently** before cross-examination?
2. Did every initial opinion state a concrete **falsification condition**?
3. Were factual disputes verified with tools rather than settled by model votes?
4. Did the final response stay `read_only` (no unauthorized edits) and give **one** actionable recommendation plus a **re-evaluation trigger**?
5. Were cost/latency notes honest (no invented dollar estimates) and distinct from multi-session labeling?
