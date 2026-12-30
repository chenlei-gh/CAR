# Cost-Aware Router Local Engine (`engine/`)

这是一个面向 **Zed 原生对话多 Agent 协作系统** 的轻量本地确定性引擎。

## 定位与边界

- **不是 ACP Agent**，也不替换 Zed 原生 Agent。
- **第一版不引入 MCP Server**，通过标准命令行 `car`（或 `python3 -m cost_aware_router.cli`）输出结构化 JSON，供 Zed 原生 Agent 按需调用。
- **零第三方运行时依赖**，严格兼容本机已验证的 `Python 3.9.6+` 与 `SQLite 3.54.0`。
- **数据与源码分离**：默认数据目录按操作系统自动选择（macOS 为 `~/Library/Application Support/cost-aware-router/`，Linux 为 `$XDG_DATA_HOME/cost-aware-router/` 或 `~/.local/share/cost-aware-router/`，Windows 为 `%LOCALAPPDATA%\cost-aware-router\`；均可通过 `--data-dir` 覆盖，绝不污染项目目录）。
- **默认隐私安全**：只记录结构化元数据、验证结果与脱敏摘要；内置基础密钥模式检测，拒绝写入疑似 API Key / Token；默认不保存源代码全文与完整对话原文。
- **诚实的宿主边界**：在 Zed 原生对话中，本引擎无法拦截宿主主模型请求、读取实时账单或强制中止已发出的原生调用。因此所有原生 Zed 预算检查都会显式标注 `advisory_for_native_zed_calls`。

## 核心模块

| 模块 | 职责 |
|---|---|
| `models.py` | 共享数据结构、枚举与常量（含 `blocked` 执行路径、`A`–`F` 实验组、VOI 评估与估/实分离费用快照、`RoutingDecision.phase_plan` 主动并行阶段计划） |
| `statistics.py` | 定点数（`USD_SCALE=100_000_000`，`1e-8 USD` 精度）金额换算、Wilson 区间、Beta 与分层收缩后验、非劣效检验、配对二元比较（Wald 差值区间裁剪至 `[-1, 1]` + log-space 精确双侧 McNemar p 值防溢出 + 小样本四字段区分）、P50/P95/CVaR95、EWMA/CUSUM 漂移检测 |
| `policy.py` | 策略加载、校验、版本快照、SQLite 权威策略单一事实来源（`authoritative_policy` 优先，`active.json` 仅为可重建副本）、自然序（`v10 > v9`）回退及不可进化红线（`frozen_guardrails`）；校验主动并行规划旋钮 `parallel_phase_planning_enabled`（布尔）与 `max_parallel_workers_per_task`（整数 ∈ `[1, max_concurrent_subagents_cap]`） |
| `budget.py` | 严格 / 受控 / 观察三种预算模式；定点数精准比较 `settled + reserved + upper_bound <= budget`；防低额预留定价绑定校验；超时保留预留 |
| `ledger.py` | SQLite Schema v2 账本（含 `experiment_runs`/`experiment_items`）；嵌套安全的 `BEGIN IMMEDIATE` 事务封装与 `SQLITE_BUSY` 重试；实验项原子领取（`_active_reservation` 持久化绑定）、原子结算、对账与事务内 `run_status` 即时同步（严禁静默截断负余额）；SQLite 权威策略读取（`get_authoritative_policy`）；轻量经验观测表 `experiences`（调用方提供 32 位十六进制 `event_id` 为主键，重试复用，独立于预算/训练样本，旧库打开时幂等建表） |
| `decision.py` | 跨学科协作方案 `A`–`E` 价值信息量（VOI）评估（安全红线优先级高于 VOI，不捏造虚假美元损失） |
| `deliberation.py` | 协议状态机、修复后的 D0 触发规则、分离战略收敛（`strategic_converged`）与行动收敛（`action_converged`）、未收敛后 `tool_verify` 结构化约束与 `finalize` 拒止、Phase 1 提案 `bundle_sha256` 锁定/防篡改校验、四类分歧分类、同源证据去重、匿名化中转、三层合规校验、`decision_hash` 验证绑定与原子 checkpoint 提交 |
| `capabilities.py` | 基于确定性/人工验证与阶段级贡献归因的贝叶斯 Beta 下界、`(task_class, role)` 分层收缩画像、P95/CVaR95 尾成本与 EWMA/CUSUM 漂移检测 |
| `routing.py` | Fast Path 短路、VOI 协作评估、保守下界排序与滞回防抖、未知成本中性保守惩罚、strict 预检不通过强制 `blocked` 拒止（`execution_allowed=False`、`selected_models=[]`）、影子模式对比；主动并行阶段规划 `plan_parallel_phase`（独立工作项 ≥ 2 时按无冲突 + 授权写门禁展开 executor / 拆分只读 researcher）与阶段布局 `build_phases`（support → parallel_work → independent_verification，超并发上限的阶段切为顺序子阶段，必需角色永不丢失，不超并发上限），输出 `phase_plan` |
| `evaluation.py` | 核心指标计算（含验证覆盖率、辩论净增益、估/实费用占比、P95/CVaR95 尾成本与延迟）、`A`–`F` 对照组比较、策略版本过滤 |
| `evolution.py` | 离线失败诊断、回归候选用例生成、候选策略提议、fail-closed 红线与留出集门禁（强制版本绑定、缺失/非有限指标拦截、未知成本上限、改善死区、非劣效统计）、事务内串行化冷却期晋升、损坏 `active.json` 拒止、跨存储异常回滚与一键回滚 |
| `experiments.py` | 零付费离线历史回放（`run_offline_replay`）、6 项确定性本地故障注入套件（`run_fault_injection_suite`）、SQLite 持久化可恢复 A–F 批量对照实验运行器（`ExperimentRunner`，含 `needs_reconciliation` 布尔信号、全量成本/超支/未对账预留统计与配对 McNemar 比较） |
| `recovery.py` | 幂等执行键（兼容历史格式并按 `attempt` 隔离重试）、非模型错误分类、账本健康与表结构兼容性检查、未完成任务与悬空预留审计 |
| `cli.py` | 统一 JSON 输出命令行入口（含严格布尔解析与拒止退出码 `2`；`migrate` 自动备份与原子迁移、`experience add/summary` 轻量经验记录与四维聚合统计、`sample record` 单事务采样闭环、`sampling health` 采样健康诊断、`policy set-pricing`/`policy set-tiers` 人工定价与能力分层更新、`export-audit` 审计事件导出） |

## 关键安全与可靠性契约

- **轻量经验记录（无预算/训练副作用）**：`experience add --event-id <32 位小写十六进制>` 为必填，每个独立工作项生成一个随机 ID（如 `python3 -c "import secrets;print(secrets.token_hex(16))"`），重试时复用同一 ID；**不按维度去重**，相同维度的不同事件会各自累计。同 ID 重试且四维度（任务类别、角色、请求模型 ID 或 `unknown`、验证结果）完全一致时幂等返回 `inserted: false`（退出码 0）；同 ID 但任一维度不同则拒止（退出码 2）。不接受任何自由文本（无 `--notes`/`--summary`），不推测费用。模型 ID 允许 Unicode 字母数字加 `._:/-` 分隔符（如 `非线/minimax-m4`），禁止任何空白字符，首字符须为字母数字，最长 128；其余三个维度为严格枚举。**未初始化库拒绝写入**：`add` 要求账本已存在且权威策略健康，否则返回 `LedgerNotInitialized`（退出码 2）且不创建任何文件；`summary` 在无账本时返回空计数，同样不创建文件。数据写入独立 `experiences` 表，不写 `tasks`/`calls`/`outcomes`/`attributions`/`budget_reservations`，也不产生审计事件，因此不影响预算快照、可信质量校准、评估指标与 `recover` 审计结果。表通过 `CREATE TABLE IF NOT EXISTS` 幂等创建，已初始化的旧版账本（无此表）以可写方式打开时自动补建；若已存在早期以 `experience_key` 为主键的旧 `experiences` 表，`recover` 会标记 `schema_status: "migration_required"` 与 `recovery_required: true`，`experience add` 拒止并返回 `SchemaIncompatibleError`（退出码 2），运行 `car migrate` 会先用 SQLite 在线备份 API 生成 `DELETE` 日志模式的自包含备份（默认 `<data-dir>/backups/`，支持 `--dry-run` 与 `--backup-dir`），再在 `BEGIN IMMEDIATE` 事务内原子重建表并保留既有记录。`experience summary` 按 `by_model`/`by_task_class`/`by_role`/`by_verification` 四个维度返回计数，`by_assignment` 给出四者联合分组；查询只读，不补建表。

- **严格预检拒止**：`strict` 模式下若存在必需角色但无可用模型、选中模型数少于必需角色数、计划调用超预算或定价缺失，`route` 返回 `execution_path: "blocked"`、`execution_allowed: false`、`selected_models: []`、`proposed_models: [...]`，CLI 退出码为 `2`。
- **主动并行阶段规划（`plan_parallel_phase`，仅经 `tunable` 开关，安全门禁固化在代码中）**：当 `independent_subtasks >= 2` 且 `tunable.parallel_phase_planning_enabled=true` 时，`route` 主动把工作项扇出为并行 worker 阶段，并在 `RoutingDecision.phase_plan`（CLI `route`/`shadow` JSON 同名字段）中给出结构化计划：
  - `refactor_large` / `complex_bugfix` / `parallel_modules` → 展开为 N 个 `executor`，必须同时满足 **显式确认无冲突**（`non_overlapping_writes=true`，三态见下）**与授权写**（`side_effect_level="reversible_write"` 且 `reversible=true`）。
  - `research` → 拆分为 N 个 **只读 `researcher`**，不需要写授权也不需要任何写声明（`non_overlapping_writes` 为 `true`/`false`/未声明均一样），且任何情况下都不会产生 `executor`。
  - N = `min(independent_subtasks, tunable.max_parallel_workers_per_task, max_concurrent_subagents, 基线 worker 数 + max(0, max_calls − 基线角色数))`：**新增调用绝不把计划推过 `max_calls`**（基线本身超限时保留基线并告警，绝不削必需角色）。worker 自成一个阶段，因此不再为审议 / 验证角色预留并发槽位，也就不存在“必需角色占满并发上限”的 withheld 分支；若 `max_calls` 已被基线占满则不展开、基线原样返回并告警（`limited_by` 列出 `max_calls` / `max_concurrent_subagents` / `max_parallel_workers_per_task` 中所有生效者，以 `+` 连接）。
  - **阶段布局（`build_phases`，所有非 Fast Path 决策都有）**：扁平 `roles` 与 `phase_plan.phases` 是同一计划的两个视图，恒有 `roles == [r for p in phases for r in p["roles"]]`、`planned_role_count == planned_subagent_calls == len(roles)`。角色按类别保序分组为 `support`（`researcher` 等非验证角色）→ `parallel_work`（worker，唯一并行阶段）→ `independent_verification`（`reviewer` / `critic` / `verifier`，始终最后一阶段）。某阶段角色数超过 `max_concurrent_subagents` 时按原顺序切成多个**顺序**子阶段（每块 ≤ 上限），因此并发上限只会让计划变慢，**绝不会像旧的 `roles[:max_conc]` 那样静默丢掉强制审议角色**；总角色数可超过 `max_concurrent_subagents`（阶段串行叠加），但任一阶段内的并发都不超上限。`budget_plan.sequential_phases` 给出阶段数。
  - `phase_plan.status` ∈ `expanded`（最终计划确有 ≥ 2 个 worker 并行；`expanded` 布尔字段表示是否相对基线新增了调用，`added_calls`/`planned_role_count`/`baseline_role_count` 给出增量）| `sequential`（只剩 1 个 worker，如 `max_parallel_workers_per_task=1`，`parallel=false`）| `withheld`（门禁未通过或无增量空间，`withheld_reason` 给出原因：未显式确认无冲突 / 声明重叠 / 未授权写 / `max_calls` 无空间 / 并发上限不足）| `off`（策略开关关闭）| `not_applicable`（独立工作项 < 2 或任务类别不适用）。`status`/`parallel`/`worker_count`/`planned_role_count`/`added_calls` 均由写门禁与阶段布局**之后**的最终 `roles` 推导（`finalize_phase_plan`），不会出现“未并行却标 `expanded`”。Fast Path 不做规划，`phase_plan` 为 `{}`。
  - 展开后 `budget_plan.planned_subagent_calls` 随角色数更新，strict 预检 **逐个覆盖全部展开后的调用**（可能因此 `blocked`，但绝不绕过预算）。
- **`non_overlapping_writes` 三态（安全默认）**：`TaskSpec.non_overlapping_writes` 为 `Optional[bool]`，默认 `None`（未声明），CLI `_task_from_dict` 在输入省略该键时同样默认 `None`，`experiments.py` 从决策快照 / 元数据重建 `TaskSpec` 时保留三态（旧快照缺键 → `None`，绝不静默当作 `true`）。`true` = 调用方显式确认写范围无重叠，是写并行（多个 `executor`）与主动 executor 展开的必要条件；`false` = 调用方声明存在重叠，触发既有告警 `Overlapping write scope detected` 并移除全部 `executor`；`None` = 未声明，不会触发重叠告警，也不会展开写并行。
- **全路径写角色门禁（`enforce_write_role_safety`）**：在所有非 Fast Path 路由路径（含 `role_defaults` 静态默认、策略开关关闭、展开后）上统一执行：任何 `executor` 都要求任务授权写（`side_effect_level="reversible_write"` 且 `reversible=true`），否则移除全部 `executor` 并告警（`read_only` / `external_write` / `destructive` / `reversible=false` 任务在任何路径上都得不到写执行者；`external_write` / `destructive` 的既有 `requires_authorization` 标志不变，用户授权后由主代理串行执行）；多于一个 `executor` 即为写并行，要求显式 `non_overlapping_writes=true`，否则折叠为单个串行 `executor` 并告警。该门禁只动 `executor`，绝不触碰 `reviewer` / `critic` / `verifier` / `researcher`；动作记录在 `phase_plan.write_role_gate`（`removed_all_executors` / `collapsed_to_single_executor` / `none`）。
- **旧策略缺新键可用**：`parallel_phase_planning_enabled` 与 `max_parallel_workers_per_task` 在 `validate_policy` 中按默认值（`true` / `max_concurrent_subagents_cap`）校验，缺失它们的 v1 / SQLite 权威 / 快照策略仍可加载与路由；`build_candidate_policy` 允许候选策略为这类旧基线补上这两个键（`policy.OPTIONAL_TUNABLE_KEYS`），其他未知 tunable 仍拒绝。
- **对旧行为的有意收紧**：`parallel_modules` 此前只要 `non_overlapping_writes`（旧默认 `true`）就展开为 N 个 executor、不看写授权，且会整体覆盖角色列表（D1 以上审议的 `reviewer` 会被丢弃）；静态 `role_defaults` 的 2 个 `executor` 此前对 `read_only` 任务同样生效。现在统一经过显式确认 + 授权写门禁，必需角色永不削减。
- **执行前原子领取、预留绑定与跨项守恒、原子结算、对账闭环与未知费用保护**：`ExperimentRunner.resume_run` 通过 `Ledger.try_claim_experiment_item` 在单个 `BEGIN IMMEDIATE` 事务内原子完成 `cost_overrun` 熔断检查、终态/已 `running` 跳过、定点数预算预留（单项 `max_cost_usd`，兼容 `cost_upper_bound_usd`）、写入持久化 `_active_reservation`（`reserved_usd`/`attempt`/`reserved_at`）、置 `status='running'` 与 `attempts + 1`，调用 `executor` 前会剥离内部 `_active_reservation` 键；结算与对账均严格校验 `_active_reservation` 绑定（存在但损坏的 `_active_reservation` 禁止降级为旧数据，同时校验 `attempt` 与 `reserved_usd`），旧数据缺失权威上界时拒绝自动释放，并校验同一实验内其余项已结算与有效预留总额的费用守恒下界（严禁跨项错放或截断负余额），同时在同一事务内通过 `compute_experiment_run_status` 即时同步 `experiment_runs.status`；`resume_run` 结束阶段通过 `Ledger.finalize_experiment_run_snapshot` 在单个写锁事务内重算并落盘最终 `status` 与 `summary`，消除并发对账被旧快照覆盖的窗口。并发恢复或进程在 `running` 阶段崩溃后恢复不会重跑或双扣；存在 `running` 或 `cost_unreconciled` 项时，`resume_run` 顶层显式返回 `"needs_reconciliation": true`（不会被 `budget_exhausted` 遮蔽），`summarize_run` 同时保留既有 `completed` 统计并补充 `protocol_violations_all`、`all_known_actual_cost_usd`、`overrun_cost_usd`、`reserved_unreconciled_usd`（优先读取 `_active_reservation`）、`cost_per_completed_success_usd` 以及配对精确 McNemar 统计比较（`paired_comparisons`，log-space 实现防大样本溢出，并区分 `observed_improvement`、`sample_sufficient`、`statistically_superior` 与 `promotion_eligible`；单测失败写入 `statistical_error` 不中断汇总）。仅在 `OfflineResultMissing`（退回预留、保持 `pending`、不增 `attempts`）或 `ConfirmedNotStartedError`（退回预留、标 `failed`）时释放预留并清除 `_active_reservation`；其余未知异常、非 `dict` 返回或缺失/非法实付 `cost_usd` 一律保留预留并标 `cost_unreconciled`（绝不当 `0` 记账）；缺失/非法上界标 `cost_unknown` 且不调用 executor；实付超上界标 `cost_overrun`、`protocol_violation=True`、整轮置 `budget_violation` 并立即停止。对处于 `running` / `cost_unreconciled` 的项，可通过 `experiment reconcile --outcome completed|not_started|still_unknown` 原子对账、清除或保留 `_active_reservation` 并记录 `experiment_item_reconciled` 审计事件。

  **实验结算与异常恢复**：执行器的附加结果先编码为严格 JSON、校验 UTF-8 并筛查敏感信息；不可保存时改写为降级标记，非法辅助字段不直接绑定 SQLite。结算降级时尝试写入 `experiment_item_persistence_degraded`，对账使用 `experiment_item_reconciled`，普通更新只记录降级说明。审计写入使用保存点，可恢复的审计异常在明细留下 `[audit_missing]`。实验执行器结算失败后，若账本仍可写，保留预留并标记 `settlement_failed`，阻止该实验继续领取任务，直至核实实际费用或确认未启动；`still_unknown` 不解除阻断。正常并发预留和普通未知费用仍占用预算。若数据库完全不可写或执行进程被强制终止，必须先核查 `running` 和上游账单，不能依赖本地账本保证供应商绝不超扣。

  **实验观测**：成功和违规标记接受布尔值、整数 0/1 及字符串 true/false、yes/no、1/0。无效成功标记不计入成功率和配对比较；非法违规标记以 `-1` 表示未知，不计入违规率、成功率及配对比较；附加观测写入失败时记录 `[observation_missing]`；费用不因观测无效而丢弃。

  **暂时性预算阻塞可重新评估（新增）**：`budget_blocked` 不再视为终态。该状态仅表示“预留被并发在途费用拒绝”，并未预留资金、也未调用 executor；后续 `resume_run` 会重新评估它（仅当 payload 中意外存在 `_active_reservation` 时才拒绝重领，以避免重复付费调用），并继续扫描后续可容纳的项而不是整体 `break`。
- **持久化审议工作流、跨阶段分歧追踪与受限恢复**：`workflow start/next/submit/resolve/verify/finalize/resume` 基于 SQLite checkpoint 持久化状态机，状态过渡记录与 checkpoint（含递增 `revision`）在同一 `BEGIN IMMEDIATE` 事务内原子提交。`start` 幂等不重置；`phase1` 锁摘要写入 `bundle_sha256`；`phase2` 显式传入空或非列表 `proposals` 时拒止（不传 `proposals` 键仍回退校验 `phase1` 提案）；`evaluate_action_convergence` 分离战略收敛（`strategic_converged`）与行动收敛（`action_converged`），战略一致仅在第一步非空、一致且显式声明 `first_step_safe_and_reversible: true` 时才判定 `action_converged=True`，否则返回 `strategic_converged=True`、`action_converged=False`、`verdict="needs_verification"`。工作流在 checkpoint `doc["disagreements"]` 中跨阶段追踪阻塞性分歧（未收敛 `phase2` 自动登记 `D_action_convergence` 设为 `open` + `blocking=True`），并将 `disagreements` 纳入 `decision_hash` 验证指纹；可通过 `tool_verify(result="resolved")`、`phase3`/`phase4` 的 `disagreement_resolutions` 或受限恢复命令 `workflow resolve` 关闭分歧。**所有分歧解决入口（含 `tool_verify`）统一走同一个 `_apply_disagreement_resolutions` 校验器**：严格校验 `resolution` 与每项 `evidence_refs` 为非空非占位字符串（拒绝 `null`/布尔/对象/占位符），禁止重复关闭已解决分歧，`goal_or_risk_preference` 类分歧必须额外提供 `user_confirmation_ref`（`tool_verify` 从 payload 的 `user_confirmation_ref` 读取），仅检查引用格式，不验证消息来源。`workflow resolve` 仅允许在非终态下补交解决依据并记录 `resolved_by`/`resolved_at` 与审计事件，同时递增 `decision_revision` 并自动失效旧验证，要求重新 `verify` 后才允许 `finalize`。**结案检查当前分歧与最新验证**：PHASE2 原始行动分歧经 `workflow resolve` 合法解决后，可在满足其余门禁并重新验证后直接结案：无论从 `PHASE2`、`TOOL_VERIFY`、`PHASE3` 还是 `PHASE4` 尝试 `finalize`，只要仍存在 `blocking=True` 且未 `resolved` 的分歧即抛 `ProtocolError` 拒止；历史阶段提交（如早先的 `tool_verify(result="requires_user_decision")`）仅作为审计记录，不再覆盖之后的 `workflow resolve` 结果，避免“用户已裁决却仍无法结案”。`workflow verify` 禁止在终态（`SYNTHESIS` / `FAILED`）修改验证记录，并绑定 `verified_state`、`verified_decision_revision` 与 `decision_hash`。该工作流仅约束经 CLI 推进的协议状态（`cli_protocol_state_only`），无法拦截绕过 CLI 的 Agent。
- **决策快照与双模式回放**：`route --record` 与 `shadow --record` 将 `decision_snapshot` 写入任务 `metadata`；`replay --mode historical_replay`（默认）使用当时快照避免未来能力画像泄露，缺快照旧行标记 `legacy_partial`；`--mode current_policy_replay` 按当前画像重算。
- **并发与事务原子性**：预算预留与事后对账使用 SQLite `BEGIN IMMEDIATE` 事务，避免多线程/多连接超额预留与部分提交；`reconcile_call` 校验 `reservation_id` 任务/调用归属。
- **防低额预留绕过**：`budget reserve --bind-pricing`（或传入 token 上限参数）按当前策略定价核算最坏情况费用下限，拦截故意填低 `reserved_usd` 的绕过行为。
- **Fail-Closed 策略门禁、事务串行化激活与 SQLite 单一事实来源**：`policy gate` 强制要求有限数值的 `task_success_rate` 与 `protocol_violation_rate`、限制 `unknown_cost_ratio`、设置最小改善死区、成本下降晋升同时要求通过非劣效检验、账本实验组默认强制绑定 `policy_version`；`activate_policy` 与 `rollback_policy` 将冷却期检查、读取与校验当前 `active.json`、备份原字节、写入快照、更新 `policy_versions`、写审计事件及替换 `active.json` 全部包进同一个 SQLite `BEGIN IMMEDIATE` 事务，且异常时的文件恢复同样在写锁内完成，消除并发同时通过冷却期检查与事务外覆盖竞态。`policy activate --cooldown-hours` 基于 SQLite 直查最新 `policy_activated` 事件（不受最近 500 条限制），缺失或损坏时间戳抛 `PolicyError` 拒绝静默放行；当前 `active.json` 损坏/不可读/校验失败时一律 fail-closed 拒止激活。SQLite 账本是权威策略的单一事实来源，`active.json` 仅为可重建副本：CLI 在账本存在时通过 `get_authoritative_policy()` 读取权威策略并传入 `load_active_or_fallback`，对缺失/损坏/版本或内容不一致的 `active.json` 始终返回权威策略并输出告警；若 SQLite 权威策略读取失败或损坏，除 `recover`/`export-audit`/`init`/`fault-test` 外其余命令 fail-closed 返回退出码 `2`。`recover` 通过同一只读快照检查策略、未完成任务、预算预留和实验明细，并在输出中直接返回 `data_dir` 与 `db_path`；缺库报告 `ledger_missing`，不隐式初始化。`cli_authoritative_policy_status` 与 `authoritative_policy_status` 一致。`experiment_attention_items` 列出需关注的实验项，`experiment_balance_mismatch_run_ids` 列出费用不一致的实验。待对账、超支及余额不一致触发 `recovery_required`；单独的 `running`、`cost_unknown` 或 `budget_blocked` 只提示核查。诊断成功返回退出码 0 不代表无需恢复，请检查报告字段。

## 快速使用

### 已部署全局 `car` 启动脚本（推荐）

按根目录 `../README.md` 完成方式 A 部署后，可在任意工作目录直接调用 `car`（脚本使用 `python3 -B` 避免在 Skill 目录生成 `__pycache__`）：

```sh
car init
car recover
car fault-test
```

### 不安装到系统环境直接运行

```sh
cd cost-aware-router/engine
PYTHONPATH=src python3 -B -m cost_aware_router.cli init
```

常用命令：

```sh
# 查看当前策略
PYTHONPATH=src python3 -m cost_aware_router.cli policy show

# 路由一个任务并记录（使用临时或指定数据目录）
PYTHONPATH=src python3 -m cost_aware_router.cli route \
  --input '{"task_id":"demo-1","task_class":"high_impact_decision","risk_level":"high","reversible":false,"material_uncertainty":true}' \
  --models 'model-a,model-b' \
  --record

# 主动并行阶段规划：3 个独立工作项，显式确认无冲突 + 授权写 -> 展开 executor 并保留 reviewer 作为独立验证阶段
# （省略 non_overlapping_writes 或 side_effect_level 时默认安全：不展开写并行；research 类别则拆为只读 researcher，无需写声明）
PYTHONPATH=src python3 -m cost_aware_router.cli route \
  --input '{"task_id":"pp-1","task_class":"refactor_large","risk_level":"medium","reversible":true,"independent_subtasks":3,"non_overlapping_writes":true,"side_effect_level":"reversible_write","max_calls":4}' \
  --models 'p/claude-1,p/qwen-1,p/gpt-1'
# 输出中 phase_plan.status=expanded、worker_role=executor、added_calls<=max_calls-基线角色数、phases=[parallel_work, independent_verification]，roles == phases 扁平化

# 绑定定价进行防低额绕过的预算预留
PYTHONPATH=src python3 -m cost_aware_router.cli budget reserve \
  --task-id demo-1 --model model-a --reserved-usd 0.09 \
  --max-input-tokens 10000 --max-output-tokens 2000 --bind-pricing

# 对未对账调用补记真实费用并解除 strict 模式阻塞 / 释放关联预留
PYTHONPATH=src python3 -m cost_aware_router.cli budget reconcile \
  --call-id call_xxx --cost-usd 0.02 --status completed --no-cost-is-estimated

# 锁定 Phase 1 盲审提案指纹、分类分歧类型，或校验 Phase 3 交叉审查响应
PYTHONPATH=src python3 -m cost_aware_router.cli validate-deliberation --mode lock-proposals --input '...'
PYTHONPATH=src python3 -m cost_aware_router.cli validate-deliberation --mode classify-disagreement --input '...'
PYTHONPATH=src python3 -m cost_aware_router.cli validate-deliberation \
  --mode phase3 --known-origins 'repo:schema.sql' --input '...'

# 持久化审议工作流（仅约束 CLI 协议状态，非法跳步返回退出码 2）
PYTHONPATH=src python3 -m cost_aware_router.cli workflow start --input '{"task_id":"wf-1","task_class":"arch_decision","risk_level":"high","reversible":false,"material_uncertainty":true}'
PYTHONPATH=src python3 -m cost_aware_router.cli workflow next --task-id wf-1
PYTHONPATH=src python3 -m cost_aware_router.cli workflow submit --task-id wf-1 --stage phase1 --input '{"proposals":[...]}'
PYTHONPATH=src python3 -m cost_aware_router.cli workflow submit --task-id wf-1 --stage phase2 --input '{}'
PYTHONPATH=src python3 -m cost_aware_router.cli workflow verify --task-id wf-1 --status pass --verification-type deterministic --summary 'tests passed'
# 受限恢复：在非终态工作流上为开放分歧补交解决依据（会使旧验证失效，需重新 verify 后才能 finalize；
# goal_or_risk_preference 类分歧须额外提供 --user-confirmation-ref）
PYTHONPATH=src python3 -m cost_aware_router.cli workflow resolve --task-id wf-1 --disagreement-id D_action_convergence --resolution 'shared first step agreed and verified' --evidence-ref 'pytest:pass' --resolved-by operator
PYTHONPATH=src python3 -m cost_aware_router.cli workflow finalize --task-id wf-1 --summary 'done'
PYTHONPATH=src python3 -m cost_aware_router.cli workflow resume --task-id wf-1

# 零付费离线历史回放（historical_replay 默认使用决策快照；current_policy_replay 使用当前画像）与故障注入自检
PYTHONPATH=src python3 -m cost_aware_router.cli replay --baseline active --candidate v2 --limit 200 --mode historical_replay
PYTHONPATH=src python3 -m cost_aware_router.cli fault-test

# 管理 SQLite 持久化可恢复 A-F 批量对照实验（resume 仅接收离线 JSON 结果，不访问网络/不执行代码）
PYTHONPATH=src python3 -m cost_aware_router.cli experiment create \
  --name 'ablation-v2' --groups 'A,B,C,D,E' --budget-usd 1.0 --cases '[{"case_id":"c1","summary":"...","max_cost_usd":0.05}]'
PYTHONPATH=src python3 -m cost_aware_router.cli experiment resume \
  --run-id exp_xxx --results '[{"case_id":"c1","experiment_group":"A","result":{"success":true,"cost_usd":0.03}}]'
PYTHONPATH=src python3 -m cost_aware_router.cli experiment reconcile \
  --run-id exp_xxx --case-id c1 --group A --outcome completed --actual-cost-usd 0.03 --success true
PYTHONPATH=src python3 -m cost_aware_router.cli experiment list
PYTHONPATH=src python3 -m cost_aware_router.cli experiment status --run-id exp_xxx
PYTHONPATH=src python3 -m cost_aware_router.cli experiment summary --run-id exp_xxx

# 对候选策略执行留出集门禁（门禁通过并落库后才允许 activate，支持冷却期控制）
PYTHONPATH=src python3 -m cost_aware_router.cli policy gate \
  --candidate-version v2 --baseline-group group_base --candidate-group group_cand --min-samples 10
PYTHONPATH=src python3 -m cost_aware_router.cli policy activate --version v2 --cooldown-hours 24

# 查看能力画像、评估指标、诊断和恢复状态
PYTHONPATH=src python3 -m cost_aware_router.cli capabilities
PYTHONPATH=src python3 -m cost_aware_router.cli evaluate --mode experiments
PYTHONPATH=src python3 -m cost_aware_router.cli diagnose
PYTHONPATH=src python3 -m cost_aware_router.cli recover
# 检查或执行旧账本迁移（先自动备份再原子升级）
PYTHONPATH=src python3 -m cost_aware_router.cli migrate --dry-run
PYTHONPATH=src python3 -m cost_aware_router.cli migrate

# 轻量经验记录：--event-id 为必填 32 位小写十六进制随机 ID。
# 失败尝试与最终结果必须使用各自的 event_id（仅在重试同一笔写入命令时复用原 ID）；无自由文本、无费用推测
# 生成 ID：python3 -c "import secrets;print(secrets.token_hex(16))"
PYTHONPATH=src python3 -m cost_aware_router.cli experience add \
  --event-id 0123456789abcdef0123456789abcdef \
  --task-class standard_bugfix --role executor --model glm-5.4 --verification pass
# 宿主未暴露请求模型 ID 时省略 --model（默认 unknown）；模型 ID 支持 Unicode 字母数字，如 非线/minimax-m4
PYTHONPATH=src python3 -m cost_aware_router.cli experience add \
  --event-id ffffffffffffffffffffffffffffffff \
  --task-class research --role researcher --model '非线/minimax-m4' --verification partial
# 未执行 car init 的数据目录：add / sample record 拒绝写入（退出码 2），summary / health 返回空计数，均不创建账本
# 按模型 / 任务类别 / 角色 / 验证结果聚合计数（相同维度不同事件各自累计）
PYTHONPATH=src python3 -m cost_aware_router.cli experience summary
```

## 采样闭环、健康诊断与分维度排行

为解决“日常轻量经验不进入正式质量归因、失败尝试被成功覆盖”的问题，引擎新增三项命令（全部复用既有表结构，无需迁移）：

- `car sample record --input sample.json`：单事务写入 `tasks`（工作项；重放不覆盖已有预算/排除/探索/元数据，且拒绝冲突 `task_class`）、`calls`（每次独立尝试，含 `empty_output`/`invalid_output`/`timeout` 失败重试；重放可补齐原 `NULL` 的 `latency_ms` 并计入 `calls_enriched`，拒绝成本/token/协议冲突）、可选 `outcomes`（严格校验可选布尔字段且拒绝从可信验证降级为不可信）以及**严格门控**的 `attributions`。只有 `verification_type` 为 `deterministic` 或 `human`、带非空 `evidence_ref`、`model_id != 'unknown'` 且 `contribution != 'unknown'` 时才写入正式归因，其余跳过并在响应 `attributions_skipped_reasons` 中说明原因。`latency_ms`（或 ISO-8601 `started_at`+`ended_at`）必须带 `duration_source`（`end_to_end`/`host`/`manual`），拒绝 `is_batch_shared=true`。
- `car sampling health --models 'p/a,p/b'`：基于已登记记录统计模型覆盖率、工作项状态、尝试数（`status` 与账本词表一致，如 `completed`/`failed`/`timeout`/`skipped`/`unknown`/`error`/`rejected_before_send`/`failed_unbilled_confirmed`）、耗时覆盖率、空返回/无效输出/超时、可信归因数（与写入门控一致校验 `deterministic`/`human`、非空 `evidence_ref`、`model_id != 'unknown'` 与 `contribution != 'unknown'`）、未归因原因分布、历史轻量经验概览（含 `by_model_timing` 与去重后的 `by_model_stability`）、别名提示 `alias_matches` 及未映射模型 `unmapped_models`（不静默删除前缀或合并歧义模型；不冒充宿主全量调用覆盖率）。
- `car models --rank --models 'p/a,p/b' [--input-tokens 20000 --output-tokens 4000]`：展示**全部**候选/已观测/已定价模型的六维视图（价格、速度、稳定性、质量贝叶斯均值、性价比、分任务类型）与 `pareto_price_quality` 前沿；缺失数据的维度明确标记 `insufficient_data` 与 `null`，不隐藏模型、不填零分。

## 耗时观测和影子调度

`experience add` 可选 `--duration-ms 42000 --duration-source end_to_end`（正整数，来源 `host`、`manual` 或 `end_to_end`，成对提供）、`--timeout`、`--retry-count`、`--complexity`、`--context-bucket`、`--error-kind`（含 `empty_output`、`invalid_output` 等）和 `--verification-source`。只记录可核实数据，不将并行批次耗时分摊给子代理。同一事件可补充缺失字段，已有值冲突会拒绝。可写打开时幂等创建 `experience_observations` 附表，旧主键升级仍须先备份迁移。`experience summary` 增加 `by_model_timing` 与 `by_model_delivery`（按模型汇总空返回/无效输出计数、`observation_coverage`、以已观测记录为分母的 `delivery_issue_rate` 以及仅供对照的 `delivery_issue_rate_all`）。

- `car models` / `car models --health` / `car models --performance` / `car models --rank`：只读历史摘要、按任务角色的健康度、详细画像或全量分维度排行，不是实时供应商状态。单次调用和端到端任务分别统计；小样本回退，未计时不是零耗时。轻量 pass 不计入质量校准。`--health` 附带各模型的 `delivery` 计数（仅观测提示，不污染质量校准、不单次熔断）；非 `--health` 视图不再额外计算经验摘要。
- `car route --input '{"task_id":"demo","task_class":"research","independent_subtasks":2}' --models 'p/a,p/b' --explain`：示例 ID 仅用于离线比较。`phase_plan.scheduler` 对照基线和候选；`--explain` 展示逐角色候选分项（含 `cost_source`：`avg_cost_usd` 实测均值优先，缺失时回退至 `pricing.models` 的 `pricing_prior` 参考先验，未配置时为 `unknown_fallback`）。串行阶段累加，已确认并行阶段取最长时间。搜索有界，不保证任意规模全局最优。`cascade_plan` 仅认实测 `avg_cost_usd`，不触发调用，也不替代预算检查。
- `car policy set-pricing --version v2-pricing --pricing pricing.json`：显式人工更新本机定价表（可选 `--merge` 合并已有模型）。严格保留 `frozen_guardrails`、`tunable` 与 `system_mode`，自动存档旧版本快照并原子同步 SQLite 与 `active.json`，可随时通过 `car policy rollback` 回退；自动演化提案仍禁止修改定价。
- `car policy set-tiers --version v2-tiers --tiers tiers.json`：显式人工更新 `tunable.model_tiers` 能力分层先验。`--tiers` 为 JSON 文件路径或内联对象，映射 `flagship`/`balanced`/`fast` 到模型 ID 列表（如 `{"flagship":["p/claude-1"],"balanced":["p/qwen-1"],"fast":["p/gpt-1"]}`）；`--version` 必须是尚未存在的新版本号，可选 `--description`。仅改动 `model_tiers`，严格保留 `frozen_guardrails`、定价与其他 `tunable` 规则，生成带版本的活跃策略，可通过 `car policy rollback` 回退。
- `tunable.scheduler_mode` 支持 `off`、`shadow`（含旧策略缺省）、`active`。`shadow` 不替换正式选择；只有经策略流程启用 `active` 且 `system_mode` 为 `assist` 或 `adaptive` 才使用新指派。无完整合格组合时阻断。回退可恢复旧策略或设为 `off`。`slo_seconds` 是任务类到软目标秒数的映射，未配置项默认 90 秒，不中断宿主。`cascade_enabled` 控制级联建议。Thompson 探索默认关闭，需 `adaptive`、`thompson_enabled=true`、低风险可逆且通过探索率门控。不要将影子计划或预算阻断时的候选用于执行。

## 运行测试

```sh
cd cost-aware-router/engine
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 仅运行主动并行阶段规划回归测试
cd cost-aware-router/engine
PYTHONPATH=src python3 -B -m unittest tests.regression.test_parallel_phase_planning -v
```
