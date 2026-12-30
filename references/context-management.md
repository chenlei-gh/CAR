# Context Management Reference

Use this guide for large contexts, multi-turn tasks, subagent handoffs, or deciding whether to reuse or isolate a subagent session.

## 1. Context Lifecycle Tiers

Classify context before passing, compressing, or pruning:

| Tier | Examples | Handling Rule |
|---|---|---|
| **Must preserve** | User constraints, safety rules, privacy boundaries, acceptance criteria, explicit prohibitions | Never compress away or drop. |
| **Currently valid** | Relevant file paths, active interfaces, confirmed facts, current design decisions, rejected options | Keep compact and exact. |
| **Re-fetchable** | Raw file dumps, verbose search outputs, full build/test logs | Reference by path/command; re-read only what is needed. |
| **Stale / invalidated** | Superseded drafts, outdated assumptions, pre-edit file contents | Do not pass forward as current fact. |

Do not let compression erase uncertainty, known failures, rejected options, or safety constraints.

**Compaction rule:** Treat constraint/prohibition/policy restatements inside a compaction summary as potentially stale paraphrases. After compaction, re-read the authoritative on-disk docs/configs before deciding dispatch, parallelism, or prohibitions.

## 2. Structured Subagent Handoff Brief

Do **not** blindly forward the entire conversation history. Provide a compact brief containing only what the subtask needs:

```yaml
objective: <one clear deliverable>
scope: <files/modules included and explicitly excluded>
constraints: <hard user/safety/style rules>
relevant_files: <exact project-relative paths>
confirmed_facts: <verified findings with citations>
decisions: <already settled choices>
rejected_options: <approaches already ruled out and why>
known_failures: <errors already encountered>
acceptance_criteria: <objective checks for done>
allowed_actions: <read_only / reversible_write / etc.>
expected_output: <concise format, requiring path/line/test/URL citations>
```

Why `rejected_options` and `known_failures` matter: they prevent subagents from wasting calls repeating dead ends or re-investigating settled facts.

Avoid sending the same huge raw context to multiple parallel subagents; summarize shared background once and point each agent to its own slice.

## 3. Session Reuse vs Isolation

Context reuse and context isolation are equally important. Reuse a subagent session only when its existing context remains helpful and valid.

| Situation | Reuse existing session? | Reason |
|---|---|---|
| Follow-up edit on the same module | **Yes** | Preserves module understanding and avoids re-reading. |
| Continuing root-cause investigation of same bug | **Yes** | Keeps confirmed evidence and ruled-out hypotheses. |
| Adding tests right after implementation | **Conditional** | Reuse for speed if context is clean; isolate if independent test thinking matters. |
| Independent code/security review | **No** | Needs fresh context free from confirmation bias. |
| Major changes invalidated earlier file state | **Refresh first** | Explicitly tell the agent what changed, or start fresh if mostly obsolete. |
| Agent stuck in looping/flawed reasoning | **No** | Fresh session avoids anchoring on bad assumptions. |
| Unrelated new subtask | **No** | Avoids irrelevant token baggage and cross-task confusion. |

## 4. Citation & Output Discipline

Ask subagents to:
- Return concise, structured results (not raw transcripts).
- Cite exact file paths, line ranges, test names, commands, or URLs for factual claims.
- Explicitly flag assumptions, unknowns, and unverified steps.
