# CAR 路由核心整合与执行可靠性路线图

更新：2026-12-31 · 状态：离线引擎已实施验收；正式策略仍为 `observe + shadow` 未晋级；Zed 真实新会话派发未验。本文是项目实施与验收记录，不是运行时策略，也不授权模式切换。

**目标：在满足质量、权限和预算约束的前提下，降低成功完成任务的预期总成本，并通过减少重复劳动和不必要的等待缩短端到端耗时。** 不以派发次数、模型覆盖率或最低单价作为优化目标。一个模型可以长期不被选中，但应能解释它在哪一步失去竞争力，或明确指出缺少哪些证据。

相关文档：[运行规则](SKILL.md) · [路由行为用例](evaluations/routing-cases.md) · [评价指标与前置条件](evaluations/evaluation-metrics.md)

## 1. 审计基线与问题边界

以下是审计时的部署快照，不是模型白名单、永久阈值或当前账单。实施前重新核对版本与策略，区分工作区实现、部署代码和已启用行为。

| 已观察到的现象 | 能得出的结论 | 对应阶段 |
|---|---|---|
| D0 普通核查在 `auto` 和 `economy` 下均能复现旗舰优先 | `routing.py` 的角色偏好把普通核查和核心审议混在一起，不能据此反推每次历史派发 | 1、2 |
| 质疑高价后，交接把反馈扩大成禁止协作 | 用户成本偏好、明确禁令和代理推断需要分开恢复 | 1 |
| 宿主 11 个模型，策略分档覆盖 10 个；300 次离线回放中 Gemini 和 Grok 均可入选 | 未发现引擎全面禁用；模拟选中不等于真实调用，也不证明模型更优 | 0、3、4 |
| `observe` + 默认 `shadow`；配置探索率 5%，正式库公开测评记录为 0 | 基线未使用历史能力画像，影子建议不接管分配；配置探索率不等于已探索 | 2、4 |
| 32 条调用中 10 条显式标记 `real`；无已填输入 Token 或费用；977 条遥测事件均未关联任务或调用 | 暂不能可靠归因历史选型或计算实际节省。事件数不是调用数，缺失不是零 | 3 |

## 2. 目标调用链与代码归属

`TaskSpec` → `route_task()` → 授权与审议检查 → 工具验证或拆分 → 协作收益评估 → 候选资格与评价 → 联合分配 → 正式决策 → 宿主实际派发 → 验证与记录 → 更新可信画像。

模块路径相对 `engine/src/cost_aware_router/`。优先整合已有实现，不预设新增服务、数据库或依赖。

| 职责 | 复用入口 | 收敛要求 |
|---|---|---|
| 用户约束、恢复与执行 | `SKILL.md`、`models.TaskSpec`、`recovery.py` | 只传标准化约束；记录来源、范围和失效条件，不存原始对话 |
| 授权、审议、阶段规划 | `autonomy.py`、`deliberation.py`、`routing.route_task()` | A 决定能否执行，D 决定审议强度，L 决定协作方式；模型意见不能代替授权 |
| 是否值得协作 | `decision.evaluate_collaboration_voi()` | 提到最终分配前，比较可行方案的增量成本、时间和质量；必要独立复核不能被省掉 |
| 本地表现与公开先验 | `capabilities.build_capability_profiles()`、`lookup_calibrated_score()`、`intelligence.build_model_profile()`、`bayesian_shrinkage_fusion()` | 本地统计只算一次；按任务、角色、版本和测评环境隔离，说明样本量和可信度 |
| 价格与完成成本 | `resolve_effective_price()`、`compute_cost_breakdown()`、`estimate_expected_total_cost()`、`budget.py` | 定价、推荐和预算共用同一价格版本与成本口径，不重复计入返工 |
| 候选与联合分配 | `scheduler.evaluate_candidate_qualification()`、`plan_assignment()` | 统一资格和单模型评分；联合分配只增加并发、互补、角色与预算等约束 |
| 对外接口 | `cli.py`、`routing.py` | `models --rank` 展示、`models recommend` 单任务推荐、`route` 输出正式方案；差异须可解释 |
| 反馈、对照与演进 | `ledger.py`、`telemetry.py`、`evaluation.py`、`experiments.py`、`evolution.py` | 分开记录计划、实调和结果；回放不能计入真实样本 |

## 3. 分阶段交付清单

按 0 → 5 推进。每阶段完成后记录版本、验证命令、证据和未解决项，再勾选。离线通过、宿主通过、正式启用分别记录。

### 阶段 0 · 固定基线与清点调用者

- [x] 保存脱敏候选、策略、任务、价格版本和固定种子；在隔离账本复现单项调研、双项调研、D0 核查及高影响审议，不请求真实模型（引擎离线已验）。
- [x] 列出 `route`、`recommend`、`rank`、基线和联合调度的资格、价格、评分、探索调用者及分歧；注明各旧实现的替代入口和保留理由（引擎离线已验，见下表）。
- [x] 把已复现缺陷写成行为测试，先确认旧实现会失败。保留已有模型情报工作，避免将未部署功能算作正式能力（引擎离线已验）。

**阶段 0 调用者与分歧清点（实施前基线 `35e011d`）**

| 入口 | 资格来源（旧） | 价格来源（旧） | 评分与探索（旧） | 收敛决策与保留理由 |
|---|---|---|---|---|
| `routing.route_task()` | 授权门 A、写权限门、`_select_models_with_slots` 健康/strict 检查 | `policy.pricing` 先验（CLI 已部分注入 `intelligence` 价，但不区分来源/过期/锁价） | `observe` 下 `profiles={}` 忽略本地画像；`mode='auto'` 时普通 reviewer/verifier 也走 quality 权重；有 `score_hysteresis_margin` 交换；`adaptive` 探索无成本增量上界 | 主入口保留；统一消费 `evaluate_role_candidates` 与 `price_origin`；退役 `score_hysteresis_margin`；补 D0 非核心窄裁剪 |
| `routing._select_models_with_slots()` | 全局预筛 `worst_health` + `enforce_uncalibrated_on_strict=False`；角色循环内再查 `role_denylist` | `_resolve_cost`（avg_cost → pricing_prior → fallback） | 硬编码 6 元组 tuple 索引；未校准统一 0.5 不用公开先验；hysteresis 交换块 | 保留签名与返回 6 元组兼容；内部改调 `evaluate_role_candidates` 统一资格和 item 评分 |
| `scheduler.plan_assignment()` | 循环内 `role_denylist` + `evaluate_candidate_qualification(enforce_uncalibrated_on_strict=True)` | `_resolve_cost` | 原 `mode_weights` + `q['shrunk_score']` 归一化 + Thompson 探索；`deliberation_level=None` 直接调用保留原行为 | 保留直接调用向后兼容；`route_task` 显式传 `deliberation_level` 时走 `evaluate_role_candidates` 同源资格与 `utility_quality`/`core_penalty` |
| `intelligence.recommend_models()` | `available_models`、`_is_local_candidate`（`reference_only` 若在 `policy_models` 则放行！）、`role_denylist`、`min_score` | `profile['pricing']['effective']`（`reference` 可回退覆盖渠道过期价；不识别 `price_origin`） | `fused_score` 与 `estimate_expected_total_cost` 排序；不查健康 `open` 或 strict 价格可信度 | 保留兼容签名并追加可选 `budget_mode/risk_level/reversible/capability_profiles`；资格检查提到 `min_score` 之前；`_model_kind_map` 只查一次 |
| `cli.py models --rank` | 展示全部候选（无 `dispatchable` 标志） | `policy.pricing` 参考费率 + 画像均价 | 多维展示，不参与决策 | 仅补 `dispatchable` 布尔字段与 `_model_kind_map` 缓存，保持只读展示定位 |
| 旧重复分支 | `routing.py` 内 `worst_health` 预筛与角色循环内二次健康/strict 检查分散 | `routing.py` 与 `cli.py` 各自拼接 `pricing.models` | `_role_mode_weights` / `_tier_preference_for_role` 与 `plan_assignment` 各写一套 | 收敛到 `scheduler.py` 模块级共享函数（`evaluate_role_candidates`、`role_mode_weights_for`、`tier_preference_for_role`、`is_core_deliberation_role`、`has_trusted_strict_price`）与 `intelligence.resolve_route_pricing` + `merge_policy_only_pricing` |

**阶段 0 红测证据（2026-12-31，旧实现 `35e011d`）**

- 测试文件：`engine/tests/unit/test_routing_integration_roadmap.py`（新增，9 个测试方法，覆盖行为矩阵离线引擎项）。
- 执行命令：`cd engine && PYTHONPATH=src python3 -B -m unittest discover -t . -s tests/unit -p 'test_routing_integration_roadmap.py' -v`
- 旧实现结果：`Ran 9 tests in 0.061s` → `FAILED (failures=6, errors=3)`，9/9 失败，失败根因全部为旧实现缺失目标契约：
  - `FAIL`（6）：`recommended_models` 不在 snapshot；plain `route` 在未初始化目录创建了 `ledger.sqlite3`；冷启动有界探索未触发；strict 预算缺 `no_trusted_price_for_strict_budget` 排除；显式 `exclude_models` 未生效；`observe` 基线忽略本地质量画像导致价格翻转/高分者落选。
  - `ERROR`（3）：缺 `scheduler.role_mode_weights_for`；缺 `phase_plan['coordination']`；`resolve_effective_price` 返回无 `price_origin`。
- 正式账本零写入：全部测试使用 `tempfile.TemporaryDirectory()` 或 `:memory:` 隔离账本。

**验收：** 同一输入可重放；能定位候选在哪一步被过滤或排序，且正式账本未被测试污染。

### 阶段 1 · P0：纠正角色偏好、协作和用户意图

- [x] 在 `routing.py` 的 `plan_parallel_phase()`、`build_phases()` 和 `finalize_phase_plan()` 中统一规划主代理、子代理与工具的工作，列明输入、产出、依赖和汇合点。只等待下一步所需的结果或宿主要求的批次结束；全部必要结果验证后才能交付（引擎离线已验）。
- [x] 派发前检查读写范围和共享资源。读写冲突、共用数据库写锁、日志、构建目录或生成文件的操作串行执行；不能仅凭修改的源文件不同判定可并行（引擎离线已验：`phase_plan.coordination` 冲突分批）。
- [x] 在 `SKILL.md` 中明确：当前 Zed 下，主代理把已就绪且无冲突的独立工具调用与子代理同批发出。复核聚焦关键证据，不完整重做已派发工作；没有必要工作时允许等待，不制造任务或无效轮询（文本规则已更新；真实新会话行为未验）。

- [x] 修正 `tier_preference_for_role()`（`scheduler.py`，兼容包装 `routing._tier_preference_for_role` 已清理）：按可验证性、风险、可逆性、不确定性及审议要求确定能力门槛。普通 `verifier`、`reviewer`、`critic` 不自动优先旗舰；保留 D1–D3 核心席位能力要求（引擎离线已验）。
- [x] 工具足够时直接验证。对独立工作比较主代理继续执行与派发后的新增阅读、协调、复核和失败成本；排除沉没成本。阶段变化、失败和压缩恢复后重评剩余工作（引擎离线已验 `evaluate_collaboration_voi`；宿主恢复重评规则已写入 `SKILL.md`，新会话未验）。
- [x] 分离询问、成本偏好、指定或排除模型、禁止协作。只有明确限制才能成为硬约束；询问某模型不改分，质疑费用触发重新选型（`mode="economy"`）而非禁派。恢复时核实来源，不继承推断性禁令（引擎离线已验；`SKILL.md` 压缩恢复“重读磁盘权威约束”原文保留）。
- [x] 将派发前检查扩展到所有角色。同阶段复用有效清单和一次联合路由；只派正式、完整、已允许的席位，模型不可用时刷新重路由。超时、依赖和权限错误不触发能力升级（引擎离线已验）。

**验收：** 简单核查走工具；有收益的两项调研在成本反馈后仍可并行；明确禁派按范围生效；高影响审议不降格；授权不足不执行。

**阶段 1 实施记录（2026-12-31，离线引擎已验）**

- 生产入口与调用路径：
  - `scheduler.is_core_deliberation_role`（仅 `VERIFICATION_ROLES` 且 `deliberation_level ∈ {D1,D2,D3}`，或 `risk_level=='high'`，或 `task_class ∈ {arch_decision, high_impact_decision, conflict_resolution}` 为核心席位）、`role_mode_weights_for`（`auto` 下仅核心席位用 `quality` 权重）、`tier_preference_for_role`（核心席位 `flagship→balanced→fast`；非核心 `VERIFICATION_ROLES` `balanced→fast→flagship`；`researcher` `fast→balanced→flagship`）供 `evaluate_role_candidates` 与 `route_task` 基线共同消费。
  - `routing.route_task` 的 `d0_review_trim`：仅在 `D0` + `low` 风险 + `reversible` + `deterministic_check_sufficient=True` + `independent_subtasks<=1` + 无 `material_uncertainty`/`existing_disagreement`/`requires_external_research`/`user_requested_deliberation` + 非 `arch_decision`/`conflict_resolution`/`high_impact_decision` 时裁剪不在 `gate.recommended_roles` 中的可选验证席位，写入 `phase_plan.d0_review_trim`（`applied`/`removed_roles`/`reason`）。`score_hysteresis_margin` 在 `src/` 中已无任何引用。
  - `scheduler.resolve_model_constraints(task)` 只读 `metadata.model_constraints`（`exclude_models`/`include_only_models`/`pin_by_role`），`evaluate_role_candidates` 与 `plan_assignment` 共同执行；对话提及或费用质疑不产生硬约束。质疑费用在 `SKILL.md` / `references/routing-strategies.md` 规定走 `mode="economy"` 重选。
  - `routing.plan_parallel_phase` / `build_phases` / `finalize_phase_plan` / `build_coordination_plan`：阶段带 `phase_index` 与 `depends_on_phases`（`list(range(i))`）；`phase_plan.coordination` 输出 `mode: "zed_sync_batches"`、`parallel_safe`、`conflicts`（写-写、写-读、`shared_resources` 交集）、`batch_of` 与 `execution_batches`（贪心将互不冲突项放入同批）、`wait_policy: "consume_returned_results_no_idle_polling"`、`session_id_note` 及 `voi_economics`（`voi_assessment.economics`，含 `cost_basis`/`time_basis: "estimated_not_measured"`）。
- 测试命令与实测结果（工作目录 `engine/`）：
  - `PYTHONPATH=src python3 -B -m unittest tests.unit.test_routing_integration_roadmap -v` → `Ran 9 tests` `OK`（相关方法：`test_d0_weights_tier_price_and_narrow_trim`、`test_research_parallel_mentions_and_explicit_constraints`、`test_coordination_batches_conflicts_and_determinism`）。
- 未验证项：Zed 真实新会话中的同批 `spawn_agent` 发出时机、无轮询消费行为与压缩恢复后约束继承（需新会话宿主验收）。
- 回退方式：代码与策略解耦，直接 `git revert 03f215a0cf3b576c327478192ba0e1e91c6dd6d7` 即可回退本阶段全部代码/文档变更；`d0_review_trim` 只读 `task` 字段，不改账本 schema。

### 阶段 2 · P0：统一评价并接入正式决策

- [x] 正式候选必须来自宿主实时精确 ID，并满足显式候选范围、角色限制、健康、权限和预算。历史裸名、参考条目和跨渠道同名模型不自动变成可派发候选（引擎离线已验 `reference_only` 隔离与 `--models` 严格边界；`SKILL.md` 已规定 `list_agents_and_models` 优先，新会话未验）。
- [x] 统一渠道价、策略旧价与公开参考价的优先级、锁定、版本和过期处理。旧策略不得永久遮蔽已确认的新价，参考价不得覆盖锁定渠道价。在线维护显式启用，复用 `--if-stale`，路由默认离线（引擎离线已验）。
- [x] 用可比较的公开测评作先验，可信本地同类表现逐步接管；按来源去重。静态档位仅作证据不足时的保守参考，不按模型名称判定能力（引擎离线已验）。
- [x] 未校准模型同样承担成本和不确定性；未知价不按零计，严格预算下无可信上界不得派发。比较成功完成的预期总成本，计入必要重试和升级；仅真正平局才使用稳定哈希（引擎离线已验）。
- [x] 基线 `_select_models_with_slots()`、联合调度与 `recommend_models()` 消费共同评价；`--rank` 展示同源数据。明确哪些模式只观察、哪些结果生效（引擎离线已验）。

**验收：** 固定其他变量，在临界样例中改变价格、可信成功率或公开先验，验证启用该信号的正式 `route_task()` 选型随之改变；观察模式不得误用影子方案。相同约束下各入口单模型资格一致（引擎离线已验；正式策略仍为 `observe + shadow`）。

**阶段 2 实施记录（2026-12-31，离线引擎已验）**

- 生产入口与调用路径：
  - 统一候选资格与单模型评价：`scheduler.evaluate_role_candidates` 被 `routing._select_models_with_slots`（基线）、`scheduler.plan_assignment`（当 `deliberation_level is not None`）与 `intelligence.recommend_models` 共同调用（`evaluate_candidate_qualification` 统一健康 `open`/漂移/`strict` 检查；`role_denylist` 与 `metadata.model_constraints` 一致拦截）。
  - `utility_quality` 规则（`scheduler.py`）：本地校准条目无样本计数（`local_cal and q["samples"] <= 0`）用 `q["raw_score"]`；仅当非本地校准且 `q["samples"] <= 0` 且 `fused_score is not None` 时用 `float(fused)/100.0` 兜底（避免 3 个本地样本的 `insufficient_data` 模型被 `local_only=100` 的 `fused` 抬到 1.0 压过 24 样本校准模型）；其余用 `q["shrunk_score"]`。`plan_assignment` 在 `deliberation_level` 非空时以 `rec.get("utility_quality", q["shrunk_score"])` 参与目标函数，并对核心席位 `utility_quality < 0.5` 施加 `core_penalty`。
  - `observe` 基线画像规则（`routing.route_task`）：显式传 `capability_profiles` 时 `profiles = observed = capability_profiles`（基线直接消费本地画像与公开先验）；未显式传时，账本 `observed`（含 `experience` 轻量 observations）仅传给 `plan_assignment` 的 scheduler 参数，`use_profiles=False`（默认 `observe`）时基线 `profiles={}`，不被 observations 中的任务级 latency `open` 干扰。`plan_assignment` 结果在 `observe`/`shadow` 下只作对照展示，不替换基线 `selected_models`。
  - 六值 `price_origin`（`intelligence.resolve_effective_price`）：`channel_locked`（非 `policy_active` 且锁定）> `channel`（非 `policy_active` 渠道价，**含已过期价**，标 `is_stale=True` 与 `channel_price_stale`，绝不回退 `reference`）> `policy_mirror`（`policy_active` 镜像且与当前策略 `pricing.models` 费率一致）> `policy`（当前策略 `pricing.models` 项；镜像费率不一致时立即以 `policy` 生效）> `reference`（含唯一裸名兜底，标 `using_reference_price_not_channel`）> `unknown`（`price_unknown`，费率 `None` 不当 0）。存在更新版本处于 `pending_review`/`quarantined` 时附 `newer_channel_price_pending_review` 警告。
  - 路由与推荐价格接线：`intelligence.resolve_route_pricing` 与 `merge_policy_only_pricing` 合并策略与账本价格（不覆盖策略已有项，非 compact 输出附 `intelligence_pricing_injected`）。`has_trusted_strict_price` 要求 `input_per_1m_usd`/`output_per_1m_usd` 非空、`price_origin` 不在 `('reference', 'unknown')`、`is_stale` 为假；strict 预算失败以 `no_trusted_price_for_strict_budget` 排除。`route` 在 strict 价格门清空 `selected_models` 时把被价格门拦截的候选保留在 `proposed_models`（同步写入 `decision_snapshot.recommended_models`，而 `decision_snapshot.selected_models` 与顶层 `selected_models` 仍为 `[]`），但 `selected_models` 仍为 `[]`、`execution_allowed=False`、退出码 `2`。
  - `recommend_models` 门控分：先查硬资格（`not_in_available_models`、`reference_only_not_local` 无条件排除——即便在 `policy_models` 中也排除、`role_denylist`、健康/漂移、`budget_mode='strict'` 价格门），再查 `gate_score`（`fused_score` 优先；为 `None` 且 `lookup_calibrated_score(cap_profiles.get(mid), task_class, role, conservative=False)` 非空时回退为 `round(score*100, 2)`，`score_basis='local_capability_profile'`）。返回项新增 `local_calibrated_score`、`gate_score`、`score_basis`。`--min-score` 显式传入时 `gate_score is None` 以 `unknown_score_below_min_score` 排除；未传 `--min-score` 时仍应用 `ROLE_MIN_PRIOR_SCORE` 角色默认下限，无分者标 `unknown_score_allowed_implicit_gate`。
  - `cli.py`：`models recommend` 不带 `--models` 返回 `requires_live_models: true, recommended: null, ranked: [], excluded: []`（有库时 `ledger_exists: true`），带 `--models` 时同样标 `requires_live_models: true`；`models --rank` 每行新增 `dispatchable`（在 `available_models` 内且 `model_kind != 'reference_only'`）并复用一次 `_model_kind_map()` 缓存。`models profile` 透传 `policy=policy`。
- 测试命令与实测结果（工作目录 `engine/`）：
  - `PYTHONPATH=src python3 -B -m unittest tests.unit.test_routing_integration_roadmap tests.unit.test_model_intelligence` → 相关测试覆盖：`test_route_task_baseline_consumes_local_and_public_prior`、`test_qualification_parity_across_entries`、`test_dual_track_price_origin_approval_and_stale`、`test_alignment_funnel_rank_and_kind_map_cache` 及 `test_model_intelligence.py` 中既有 `test_02_explicit_min_score_excludes_unknown_score`（断言未改，全部通过）。
- 未验证项：正式策略仍为 `observe + shadow`（未晋级 `assist`/`active`）；公开基准先验在正式库中仍为 0 条导入记录，未执行 `--online` 抓取。
- 回退方式：`git revert 03f215a0cf3b576c327478192ba0e1e91c6dd6d7`；新增输出键均为增量字段，`--compact` 键集合保持不变。

### 阶段 3 · P0：关联推荐、实调、验证与费用

- [x] 复用 `decision_snapshot`、候选和排除字段，保留任务、阶段、策略版本、正式推荐、未派发或偏离原因。区分影子建议、请求的模型和宿主确认的模型（引擎离线已验）。
- [x] 复用 `begin_sample()`、`record_sample()`、`reconcile_call()`、`reconcile_telemetry()`；经授权记录主代理摘要和各次实际尝试。中断恢复使用原 ID，重试、空返回、失败分别记录，重复导入幂等（引擎离线已验）。
- [x] 仅用可靠标识关联，不按时间接近或裸名强行绑定。未确认历史记录、模拟、测试与真实反馈隔离。无结果验证不推断成功，无费用不推断免费；实付、估算、未知分列（引擎离线已验）。
- [x] 按模型展示可用、进入候选、合格、推荐、实调、有效结果及排除原因。证据不足时报告缺口，不用低使用率直接推断偏见（引擎离线已验 `build_model_funnel` / `car models --funnel`）。

**验收：** 对一项获准的真实任务能核对推荐与实际派发，偏离有原因；缺失宿主标识时明确未关联。Zed 原生调用仍是建议性约束，不能宣称已拦截账单或切换主模型（引擎离线已验；真实 Zed 新会话派发核对未验）。

**阶段 3 实施记录（2026-12-31，离线引擎已验）**

- 生产入口与调用路径：
  - `routing.route_task`：`decision_snapshot` 含 `recommended_models`（正式推荐，区别于影子方案）、`selected_models`、`available_models`、`role_assignments`、`policy_version`；顶层 `excluded_models` 持久化到 `tasks.excluded_models_json`、候选与概率持久化到 `candidate_models_json`/`selection_probabilities_json`。`route` 默认只读（见阶段 5 CLI 记录），`--record` 时 `record_task` 将 snapshot 持久化到 `tasks.metadata_json`。
  - `ledger.record_task` 部分更新保护：已有行存在时，`metadata` 做浅合并（`{**old_meta, **metadata}`），`dispatch_deviations` 列表按 `call_id` 合并（新覆盖同 `call_id`、排序）；`candidate_models`/`excluded_models`/`selection_probabilities`/`task_budget_usd` 传 `None` 时保留旧值；四个 payload 参数全为 `None` 时保留旧 `is_exploration`。
  - `ledger.record_sample`：attempt 级非空 `deviation_reason` 经 `assert_no_secret` 后收集为 `{"call_id", "model_id", "role", "reason"}`，不写入 `prepared_attempts` 的调用计费/时延列，而是写入 `tasks.metadata_json.dispatch_deviations`（新任务与已有任务分支均按 `call_id` 去重合并）。
  - `ledger.summarize_recommendation_alignment(task_id)`（纯 SELECT）与 `sample record` 返回的 `result["recommendation_alignment"]`：比较 `snap.recommended_models or snap.selected_models or role_assignments` 与 `calls` 中 `role != 'orchestrator'` 的 `DISTINCT model_id`；`matched = (not devs) and bool(recommended or actual) and sorted(set(actual)) == sorted(set(recommended))`；无任务返回 `reason: "task_not_found"`。
  - `ledger.build_model_funnel(model_ids, task_class, role)` 与 `car models --funnel [--models ...] [--task-class ...] [--role ...]`：输出 `candidate_count`/`available_count`/`excluded_count`/`eligible_count`/`recommended_count`/`called_count`/`verified_pass_count` 及 `exclusion_reasons`、`synthetic_tasks_excluded`。跳过 `metadata.is_synthetic` 或 `sample_kind ∈ SYNTHETIC_SAMPLE_KINDS` 的任务；`called_count` 按 `calls` 行计且排除 `orchestrator`（传 `--role` 时再过滤）；`verified_pass_count` 仅统计 `status='pass'` 且 `verification_type ∈ ('deterministic', 'human')` 并按 `(task_id, model_id)` 去重。未传 `--models` 时统计键来自任务候选/排除/可用/推荐集合，传 `--models` 时仅统计指定模型。
- 测试命令与实测结果：
  - `test_routing_integration_roadmap.py::test_alignment_funnel_rank_and_kind_map_cache` 与 `test_cli_route_readonly_and_uninit` 通过（`Ran 9 tests ... OK` 内）；全量 `Ran 301 tests` `OK`、`Ran 36 tests`（regression）`OK`。
- 未验证项：历史 977 条未关联遥测事件仍未关联（不强行按时间或裸名绑定）；Zed 真实新会话中推荐与实调一致率未测。
- 回退方式：`git revert 03f215a0cf3b576c327478192ba0e1e91c6dd6d7`；`dispatch_deviations` 仅追加到 `metadata_json` 键，不改表结构，`record_task` 对未知键透明保留。

### 阶段 4 · P1：调度优化、受控探索与渐进启用

- [x] 用 `evaluate_collaboration_voi()` 比较总费用和端到端耗时。串行按耗时求和，独立同批按最慢项加协调开销估算；多阶段结合关键路径、并发上限和资源冲突。评估超长非关键调研是否应缩小范围或另排批次，避免阻塞关键验证（引擎离线已验，`economics` 明确标 `estimated_not_measured`）。
- [x] 按宿主实际支持的串行或批次并行方式生成计划。批次返回或中断恢复后，复用 `recovery.py` 保留已验证结果；仅重排失败项及受影响的下游工作，写入状态不明时先核实（`coordination` 离线已验；宿主恢复流程见 `SKILL.md` 既有规则，新会话未验）。

**条件项（不阻塞当前验收）：** `session_id` 用于复用会话，不是后台任务句柄。仅当宿主提供可验证的后台派发、完成通知或按项等待接口后，再实现主代理跨轮推进、逐项消费结果和动态补位；此前不预建异步调度器。（未预建异步调度器，`coordination.session_id_note` 与 `SKILL.md` 均已明示。）

- [x] 复用现有探索率、选择概率和 `is_exploration`。为全部候选均未校准的情形设计受限冷启动；没有可测选择概率时不伪造概率（引擎离线已验；仅在冷启动抽样命中时记录等概率 `exploration_probs`）。
- [x] 只在低风险、可逆、可独立验证且成本有界的真实任务中探索。现有 5% 仅为试运行参考，不是配额；设额外费用上限和停止条件，不重复调用全体模型（引擎离线已验 `price_spread <= cold_start_exploration_max_extra_usd`）。
- [x] 新模型先核对身份、价格和能力证据。长期未选中时检查过滤、评分、偏离和漏记，不按品牌、提及次数或闲置天数加分（引擎离线已验漏斗与排除原因，无品牌/提及/闲置加分项）。
- [x] 用 `record_shadow_comparison()` 对照新旧决策，按任务类别监测成功率、返工、每个成功任务成本、延迟和偏离率。反事实估算不冒充实测节省（复用既有 `record_shadow_comparison`；离线通过，未晋级正式模式）。

**验收：** 高风险、不可逆、生产及核心审议任务探索次数为零；探索可停止、可追踪、可回退。无可信对照数据时不得自动晋级（离线测试通过；正式策略仍 `observe + shadow`，未晋级）。

**阶段 4 实施记录（2026-12-31，离线引擎已验）**

- 生产入口与调用路径：
  - `routing._select_models_with_slots` 冷启动探索门（`cold_start_ok`）同时要求：`idx == 0`（单任务最多一次，不重复调用全体模型）、`not is_exploration`、`system_mode == "adaptive"`、`task.risk_level == "low"`、`task.reversible`、`task.deterministic_check_sufficient is True`、`deliberation_level == "D0"`、`not is_core_deliberation_role(slot_role, ...)`、`len(pool) > 1`、`exp_rate > 0`，且候选估算价格极差 `price_spread <= float(tunable.get("cold_start_exploration_max_extra_usd", 0.05))`。满足后由固定 `rng_seed`/`task_id` 派生的确定性 RNG 做 `draw < exp_rate` 抽取；未抽中时 `is_exploration` 保持 `False`。`exploration_probs` 仅记录实际探索池内的等概率（`1/len(exp_pool)`），不伪造未探索路径概率。
  - `policy.validate_policy` 新增 tunable 校验：`exploration_rate ∈ [0.0, 0.3]`（既有约束，防止把 5% 试运行率调成 100% 配额）、`cold_start_exploration_max_extra_usd` 有限数且 `>= 0`、`intelligence_prior_strength` 有限数且 `> 0`。三者已列入允许覆盖的 tunable 键列表。
  - `policy.py` 中 `default_policy()` 的正式默认仍为 `system_mode: "observe"`、`scheduler_mode: "shadow"`；冷启动探索在当前正式策略下不触发（要求 `adaptive`）。
- 测试命令与实测结果：
  - `test_routing_integration_roadmap.py::test_cold_start_exploration_livebench_and_refresh_counts` 与 `test_d0_weights_tier_price_and_narrow_trim` 通过；全量 unit（含 `test_model_tiers_routing.py`、`test_autonomy.py`、`test_policy.py` 等既有测试）`Ran 301 tests` `OK`。
- 未验证项：正式库尚未导入公开基准记录，未做在线刷新；未开启 `adaptive` 真实探索（红线禁止未经晋级开启付费探索）。
- 回退方式：`git revert 03f215a0cf3b576c327478192ba0e1e91c6dd6d7`；默认 `cold_start_exploration_max_extra_usd=0.05` 在 `observe` 模式下无触发路径。

### 阶段 5 · P2：清理重复实现与发布验收

- [x] 用可靠时间戳区分端到端耗时、批次等待和实际执行重叠；按可比串行基线评估并行收益。缺少证据时标为未知，不把整批耗时分摊给每个模型，也不把等待时间直接折算成费用（既有 `telemetry.py` `turn_time_ms` / `duration_source` 口径保持；`voi_economics` 全部标 `estimated_not_measured`）。

- [x] 修正 LiveBench `xhigh-effort` 重复匹配，核实官方分类权重、测评版本和 `--all-models` 匹配数口径；未知算法不宣称严格复现（引擎离线已验）。
- [x] 基准验证模型画像及初始化是否重复扫描；仅优化已测得的热点。同步 README、Skill、角色说明和评估用例中的记录规则（`_model_kind_map` 单次缓存；`README.md`、`SKILL.md`、`references/routing-strategies.md`、`references/cost-and-budget.md`、`references/zed-runtime.md`、`evaluations/routing-cases.md` R43–R48、`evaluations/evaluation-metrics.md` 已同步；`agents/*.md` 核查无冲突规则故未改）。
- [ ] 完成下方行为矩阵、全量单测、隔离副本回放和真实 Zed 新会话验收。核对仓库版与待部署版本；发布与正式策略切换分别授权（**引擎单测、回归、隔离副本回放、引擎/CLI 行为矩阵与仓库↔部署比对已完成；Zed 真实新会话验收与正式策略切换未做，故保持 `[ ]`**）。

**验收：** 所有旧路径都有明确消费者或已退役（引擎离线已验）；公开 CLI 兼容（离线已验）；真实对话证据未采集，正式策略未切换。

**阶段 5 与 CLI 只读/写入边界实施记录（2026-12-31，离线引擎已验）**

- 生产入口与调用路径：
  - **LiveBench 解析与导入计数**（`intelligence.py`）：`Math` 与 `Mathematics` 均映射到 `reasoning` 维度，同维度内任务先按维度聚合（避免 Reasoning + Mathematics 同时计入 `reasoning` 造成重复加权）；v2 存在 `_overall_weights` 时按官方类目权重加权，否则取共享类目维度均值并在 `notes` 写明 `shared categories averaged per dimension; not_exact_official_reproduction`。slug 解析先匹配相邻词元对 `xhigh-effort`（与 `low-effort`/`medium-effort`/`high-effort`/`max-effort` 同组，`break` 防重复），再回退单段 `xhigh`/`high`/...，从右侧剥离后缀的正则包含 `xhigh-effort` 与 `xhigh` 不会把 `xhigh-effort` 拆成两段。`refresh_benchmarks` 汇总返回 `matched_records_to_import`、`unmatched_records_to_import`、`total_records_to_import`（=`matched+unmatched`）、`distinct_models_matched`，并保证 `matched == matched_records_to_import`（不被后续 `import_benchmarks` 行数覆盖）。`--dry-run` 在未建表数据库上返回计数且绝不调用 `ensure_tables()` 建表。
  - **`_model_kind_map` 热点缓存**：`intelligence.py` 提供 `_model_kind_map()` 单次构建映射；`recommend_models` 与 `cli._build_model_rankings` 每次命令只解析一次并下传（`build_model_profile(..., _kind_map=...)`），不再逐模型重复扫描 `model_registry`/`calls`/策略键。
  - **死代码清理**：删除 `routing.py` 中零调用者的 `_is_core_deliberation_role`、`_tier_preference_for_role`、`_select_models_for_roles` 及未使用的 `tier_preference_for_role` 导入；保留 `_role_mode_weights` 兼容包装（仍被既有 `test_model_tiers_routing.py` 与新红测调用，内部直接委托 `scheduler.role_mode_weights_for`，不复制权重逻辑）。`_select_models_with_slots` 保留签名和 6 元组返回供 `route_task` 基线与既有测试调用，内部已完全改调 `evaluate_role_candidates`。
  - **`route` 只读默认与 `--record`**（`cli.py`）：抽取共用执行函数 `_execute_route_command(args, policy, policy_warning, paths, ledger=None)`（`store_route = ledger.intelligence() if ledger is not None else None`，内部 `resolve_effective_price(m, policy=policy)`）。无 `--record` 时进入 `is_read_only_cmd`（只读连接 `Ledger(read_only=True)`，未建库时 `ledger=None`），在写守卫之前提前返回：`plain`、`--explain`、`--compact` 均不创建也不修改 `ledger.sqlite3`，退出码为 `0`（若 `execution_allowed=False` 则为 `2`）。`--record` 纳入写守卫（`action_label = "recording route decisions"`），要求已初始化账本（未初始化退出码 `2` 且不建库），写入后同样调用 `_execute_route_command` 保证两种路径输出逻辑完全同源。`--compact` 保持 12 键不变。
  - **`pricing approve`**（`cli.py` + `intelligence.approve_price_version`）：子命令 `pricing approve --model <id> --track channel|reference --version <int>`（必填参数由 argparse 强制），纳入写守卫 `("set", "rollback", "approve")`（未初始化账本退出码 `2`）。在 `ledger.transaction()` 内调用 `approve_price_version`：非 `active` 状态版本激活、旧 `active` 标 `superseded`、保留 `anomaly_flags`、未锁定且已过期的版本刷新 `expires_at`（默认 TTL）；已是 `active` 返回 `action: "unchanged"`；版本不存在或参数非法抛 `ValueError` → CLI 输出 `{"error": "ValueError", "message": ...}` 并退出码 `2`。`intelligence status` 新增 `pending_review_price_items` 与 `quarantined_price_items`。
- 测试命令与实测结果（最后一次源码改动后实测，工作目录 `engine/`）：
  - `PYTHONPATH=src python3 -B -m unittest discover -t . -s tests/unit -p 'test_*.py'` → **`Ran 301 tests in 5.982s OK`**（基线 292 + 新增 9 = 301）。
  - `PYTHONPATH=src python3 -B -m unittest discover -t . -s tests/regression -p 'test_*.py'` → **`Ran 36 tests in 0.058s OK`**。
  - 定向红测：`PYTHONPATH=src python3 -B -m unittest discover -t . -s tests/unit -p 'test_routing_integration_roadmap.py'` → **`Ran 9 tests ... OK`**。
  - CLI 临时目录冒烟（`tempfile.TemporaryDirectory()`，`PYTHONPATH` 指向仓库 `engine/src`，脚本结束自动清理临时目录）：
    - 未初始化目录：`route`（plain/`--explain`/`--compact`）退出码 `0` 且不创建 `ledger.sqlite3`；`route --record`、`pricing approve` 退出码 `2` 且不创建 DB；`models recommend --task-class research`（无 `--models`）退出码 `0` 且 `requires_live_models=True, recommended=None`；`models --funnel` 退出码 `0`。
    - `init` 后：plain/`--explain`/`--compact` `route` 前后 `ledger.sqlite3` 的 SHA-256 完全一致；`route --record` 退出码 `0` 且改变 SHA-256；随后 `sample record` 返回 `recommendation_alignment`；`models --funnel`（带 `--task-class`/`--role`）、`models profile`（带 `--task-class`/`--role`）、`models recommend`（带 `--models` 返回 `requires_live_models=True`）、`models --rank`（`models` 列表项含 `dispatchable`）均退出码 `0`；`pricing approve` 对不存在版本退出码 `2`。
- 未验证项（不勾选）：
  - Zed 真实新会话派发验收（R43–R48 与矩阵中标注 `Zed` 的行为层）。
  - 正式策略从 `observe + shadow` 晋级到 `assist`/`active` 或 `adaptive`（需用户显式授权与对照数据门槛）。
  - 正式库在线拉取公开基准与渠道调价（需显式 `--online`，本次未执行）。
- 回退方式：`git revert 03f215a0cf3b576c327478192ba0e1e91c6dd6d7`（文档与测试记录如需保留可单独 revert 代码文件）。

### 既有测试断言调整清单（如实记录）

- **既有测试断言修改数：`0`**。仓库原有全部 unit（292 项）与 regression（36 项）测试断言一行未改，全部原样通过。
- 仅对**本次新增**的红测文件 `engine/tests/unit/test_routing_integration_roadmap.py` 做过 **2 处夹具/前置数据修正**（9 个测试方法的最终行为断言均未改动）：
  1. **dry_run 基准表断言**：测试前置调用 `store.register_model(...)` 时已幂等建立空的 `model_benchmark_records` 表，故测试将“dry_run 后表不存在”修正为“dry_run 后 `model_benchmark_records` 行数为 `0`”（断言仍验证 dry_run 零写入；全新未初始化连接下 dry_run 不建表仍由 `test_model_intelligence.py` 既有测试覆盖并通过）。
  2. **冷启动探索测试的前置 `exploration_rate` 合法性**：该测试为确定性触发探索抽样，在前半段把临时策略 `exploration_rate` 设为 `1.0`（大于 `validate_policy` 上限 `0.3`）；在调用 `validate_policy(pol_adp)` 验证新 tunable 键校验之前，将 `pol_adp["tunable"]["exploration_rate"]` 调回合法上限 `0.3`，不改变后续任何断言。

### 提交与部署只读核验记录

- Commit 1（代码/测试/文档整合）：`03f215a0cf3b576c327478192ba0e1e91c6dd6d7`（`Unify model scoring and routing controls`，17 个文件），已推送 `origin/main`（`35e011d..03f215a  main -> main`）。推送备注：首次直连 `git push` 报 `HTTP2 framing layer` 错误，原因是 macOS 系统代理在 `127.0.0.1:7890` 而 shell 未带 `http_proxy` 环境变量；改用单次参数 `git -c http.proxy=http://127.0.0.1:7890 push origin main` 成功，未修改 git 持久配置。
- Commit 2（部署核验记录回写）：本文件本次更新所在提交（提交消息 `Record deployment verification`，hash 以 `git log -1` 与最终任务汇报为准）。
- 仓库 ↔ 部署逐文件比对：Commit 1 的 17 个变更文件已逐文件 `cp` 覆盖到 `/Users/chenlei/.agents/skills/cost-aware-router/<rel>`（未删除部署目录任何文件），`diff -q` 全部一致；Commit 2 后 `cp ROADMAP.md` 并对全部 17 个文件再次 `diff -q` 复核。
- 部署目录全量测试：在 `/Users/chenlei/.agents/skills/cost-aware-router/engine` 下执行（并断言 `cost_aware_router.__file__` 来自部署目录）：unit `Ran 301 tests in 6.212s OK`，regression `Ran 36 tests in 0.052s OK`。
- 正式账本只读核验（关闭本任务 pending sample **之前**）：核验前后 `ledger.sqlite3` 的 SHA-256 均为 `10b9e24cf1e8d39d0a560cf74c19006d5dd54c9ae1712e87392cae79d93b3f37`，行数前后均为 `tasks=16, calls=43, outcomes=16`。以下 6 条只读 CLI 全部退出码 `0`：`policy show`、`intelligence status`、`models --rank --models '<11 IDs>'`、`models --funnel --models '<11 IDs>'`、`models recommend --task-class research --role researcher --models '<11 IDs>'`、`route --input '<research/low/reversible>' --models '<11 IDs>' --compact`。
  - `policy show`：`version=v7-autonomy-autonomous-20261230`、`system_mode=observe`、`status=active`；`tunable.scheduler_mode` 未显式设置，按 `routing.py` 默认取 `"shadow"`，正式策略有效模式保持 `observe + shadow`（未晋级）。
  - `intelligence status`：`pending_review_price_items=[]`、`quarantined_price_items=[]`；`registered_models=23`（`local_models=12`、`reference_only_models=11`）、`channel_priced_models=10`、`reference_priced_models=23`。
  - `models recommend`（research / researcher / 11 候选）：`requires_live_models=True`、`excluded_count=0`，顺序为 ① `非线/deepseek-v4.1-flash-1214` ② `非线/kimi-k3.2-flash` ③ `非线/minimax-m4` ④ `nonelinear/glm-5.4` ⑤ `nonelinear/qwen4-max` ⑥ `非线/gemini-helium` ⑦ `非线/grok-4.7` ⑧ `nonelinear/kimi-k3.1-pro` ⑨ `非线/gemini-4-neon` ⑩ `nonelinear/claude-fable-5.2` ⑪ `nonelinear/gpt-6.3-astra`（Gemini/Grok 正常参与排序且未被排除）。
  - `route --compact`（research / low / reversible / D0）：`execution_path="L2"`、`execution_allowed=true`、`deliberation_level="D0"`、`roles=["researcher"]`、`selected_models=["非线/deepseek-v4.1-flash-1214"]`、`excluded_models={}`。
- 本任务 pending sample 关闭结果：按既定顺序在本提交推送并完成样本前 SHA-256 核验之后执行关闭（唯一授权的正式库写入，目标 `task_id=car-roadmap-p0-p2-impl`，不触碰 `b15-v2.0-6`），关闭结果在最终任务汇报中给出。

### 隔离副本回放、行为矩阵验收与 strict 预算参考价绕过修复（2026-12-31）

- **正式库只读审计快照**（`ledger.sqlite3` SHA-256 全程保持 `a660de3794a63206db2a0f6a724ef1099d8d5512f8641796ad3442effab358db`，未写入）：
  - `tasks=17`、`calls=43`（`completed=42`、`failed=1`、`with_in_tok=0`、`with_cost=0`）、`outcomes=17`（`pass/deterministic=14`、`partial/deterministic=3`）、`attributions=41`、`host_telemetry_events=977`、`model_benchmark_records=0`、`autonomy_decisions=0`、`experiences=8`、`checkpoints=2`、`policy_versions=7`（当前激活 `v7-autonomy-autonomous-20261230`，有效模式 `observe + shadow`）。
  - `model_price_versions=22`（`channel` active=10，全部 `source_name='policy_active'`、`is_locked=1`、`expires_at=None`；`reference` active=12）、`model_registry=23`（`local=12`、`reference_only=11`）。`sample_kind`：`('unset', False)=14`、`('real', False)=3`。
  - `非线/kimi-k3.2-flash` 无渠道/策略价，仅有 OpenRouter 参考价（`moonshotai/kimi-k3.2-flash`，`0.3/1.2`，`price_origin='reference'`）。
- **隔离 WAL 副本回放**（同时复制 `.sqlite3`/`.sqlite3-wal`/`.sqlite3-shm`，`paid_calls_made=0`，`tasks=17`，`snapshot_count=0`，`legacy_partial_count=17`）：
  - `observe+shadow` vs `assist+shadow`：`historical_replay` 差异 `0`（`0.0%`）；`current_policy_replay` 差异 `2`（`11.76%`：`car-roadmap-p0-p2-impl`、`b14-v2.0-5`）。
  - `observe+shadow` vs `assist+active`：`current_policy_replay` 差异 `3`（`17.65%`：含上述 2 项及 `real-dispatch-20261230-01`）。
- **行为矩阵 CLI 验证**（隔离 WAL 副本）：
  - `S1` 简单事实核查 `L0/D0/[]`，两项独立调研 `L3/D0`（`deepseek-v4.1-flash-1214`、`minimax-m4`）；`S2` D0 核查 `L1/D0/[]`，高影响审议 `L3/D2`（`reviewer`/`critic`，`gemini-helium`、`kimi-k3.1-pro`）。
  - `S3` 提及基线不变；`S4` 经济模式与显式排除生效（`explicit_model_constraint_excluded`）；`S5` 显式指定 `grok-4.7` 精确派发，不可用指定退出码 `2` 且不静默替换。
  - `S6` strict 无预算或无 token 上界退出码 `2` 阻断；`S8`/`S8b` 共享构建目录与写读冲突均输出 `parallel_safe=False` 并拆入串行批次。
  - `models --funnel`（`synthetic_tasks_excluded=0`）：因历史 17 任务均无 `decision_snapshot`，11 模型 `recommended_count` 均为 `0`；调用/验证通过次数正常可见（`glm-5.4` 8/4、`kimi-k3.1-pro` 9/5、`qwen4-max` 9/4、`minimax-m4` 4/3、`gpt-6.3-astra` 2/2、`claude-fable-5.2` 2/2、`deepseek-v4.1-flash-1214` 2/2、`grok-4.7` 1/1、`kimi-k3.2-flash` 1/1、`gemini-helium` 1/0、`gemini-4-neon` 1/0）。
- **发现并修复真实缺陷（`cli.py` strict 预算参考价绕过）**：
  - 根因：`cli.py::_execute_route_command` 曾重复预注入缺失策略价的模型到 `route_policy["pricing"]["models"]` 且未携带 `price_origin`/`is_stale`；随后 `routing.py::merge_policy_only_pricing()` 跳过已有键，`has_trusted_strict_price()` 将缺失 `price_origin` 默认视为 `"policy"`，导致仅含参考价的模型（如 `非线/kimi-k3.2-flash`）绕过 `budget_mode="strict"`。
  - 修复：移除 `cli.py::_execute_route_command` 中的重复预注入，统一交由 `route_task()` → `merge_policy_only_pricing()` 处理；保留 `intel_injected` 告警与输出字段。
  - 验证：新增回归测试 `tests/unit/test_routing_integration_roadmap.py::TestRoutingIntegrationRoadmap::test_cli_strict_budget_excludes_reference_only_price`（验证参考价模型在 strict + token bounds 下被排除为 `no_trusted_price_for_strict_budget` 且混合候选仅选中可信策略价模型）；隔离 WAL 副本实测 `ref+unpriced` 退出码 `2` 阻断、`all-11` 排除 `非线/kimi-k3.2-flash`。
  - 仓库全量测试：`unit` `Ran 302 tests in 6.137s OK`，`regression` `Ran 36 tests in 0.054s OK`。
  - 回退方式：revert 本次 `cli.py` 修复提交（不涉及账本 schema 或正式策略改动）。
- **仍需用户或新 Zed 会话完成的事项**（不勾选）：
  - 真实 Zed 新会话验收（R43–R48 及矩阵标注 `Zed` 的条目：同批并行 `spawn_agent`、无空转轮询、`session_id` 复用、压缩恢复、推荐与实调偏离核对）。
  - 正式策略晋级决策（`observe+shadow` → `assist+shadow` → `assist+active` → `adaptive+active`）：需用户显式授权及前置证据门槛（当前 `decision_snapshot=0`、`model_benchmark_records=0`、含 token/费用调用为 `0`）。
  - 可选：为 `非线/kimi-k3.2-flash` 补录渠道价、按需显式执行 `--online` 基准刷新，以及后续真实会话持续采集 token/费用数据。

## 4. 模式晋级与回退

| 顺序 | 模式 | 生效范围与晋级条件 |
|---|---|---|
| 1 | `observe` + `shadow` | 修正所有模式共用的硬规则；离线回放、资格一致性和影子对照通过后再推进 |
| 2 | `assist` + `shadow` | 可信画像辅助基线；检查联合建议与基线差异，影子结果不直接派发 |
| 3 | `assist` + `active` | 正式联合分配；确认真实派发可核对、质量未超出预定容忍范围、预算有界 |
| 4 | `adaptive` + `active` | 只对满足证据与预算门槛的任务类别开放探索，其余保守运行 |

晋级前为对应类别确定样本可信度、最小样本量、质量容忍范围和预算上限。若硬限制违规、关联失真、异常支出或质量退化，先停探索，回退到上一已验证策略并保留对照证据。任何模式都不能放宽授权、宿主候选和核心能力限制。

## 5. 行为回归矩阵

固定策略、候选、任务 ID 和种子，逐次只改一个变量。必须断言最后的路由、阻断或实际派发，而不只检查新增字段。

| 变量或场景 | 必须观察到的结果 | 验证层 |
|---|---|---|
| 简单事实核查 → 两项独立深度调研 | 工具直查 → 评估并行收益，合适时派经济模型 | 引擎 + Zed |
| D0 核查 → 高影响且工具无法验证的审议 | 不按角色直升旗舰 → 满足需要的独立席位与能力门槛 | 引擎 |
| 询问 Gemini 或 Grok 的使用情况 | 标准化约束、评分和同种子选型不因提及变化 | Zed + 引擎 |
| 成本质疑 → 明确禁派 → 压缩恢复 | 分别重新选型、执行范围内禁令、只恢复有来源的约束 | Zed |
| 明确指定模型、候选失效或席位不足 | 合规时精确派发；冲突时解释或重路由，不静默替换、不派残缺审议 | 引擎 + Zed |
| 渠道调价、可信表现变化、未知价、新模型 | 生效模式的临界推荐可改变；不把未知当免费，不凭名字分档 | 引擎 + CLI |
| 独立子任务与主代理工具均已就绪 | 同批发出；依赖子任务输出的验证留到结果可用后，不重复扫描 | 阶段计划 + Zed 调用记录 |
| 不同源文件但共享构建目录，或读取正在修改的文件 | 冲突操作串行，无关工作仍可推进 | 阶段计划 + Zed |
| 同批有慢任务、局部失败或中断 | 耗时估算不累加并行项；保留已验证结果，必要项未通过不得宣告完成 | 引擎 + 恢复测试 |
| 能力失败与环境错误 | 前者按证据有限升级；后者处理环境，不自动换旗舰 | 引擎 + Zed |
| 推荐与实调不同、重复遥测、缺失关联 | 偏离可查、不重复计费、未关联保持未知 | 账本 + Zed |
| 测试数据、过期价格、同名跨渠道模型 | 不污染真实统计、不覆盖锁价、不自动合并 | 账本 + CLI |

## 6. 防止死代码的完成标准

每项变更须指出 **真实输入 → 生产调用者 → 决策或可用输出 → 行为测试 → 失败回退**。新增字段仅被打印却不影响其宣称的决策，不算完成。

- 先迁移调用者，再用固定样例比对新旧输出；最后删掉被替代的重复评分、价格和资格分支。保留的基线只承担兼容或降级，不复制联合调度算法。
- 公共接口保留兼容测试；内部实现删除前核对运行入口、实验和恢复路径。无消费者的指标、配置和专用表不新增。
- 不另建模型注册中心、价格库、训练服务、常驻进程或第二套账本。不硬编码当前模型清单，不为收样本制造额外付费任务。
- 每次阶段验收附上调用路径、测试命令与结果、未验证项和回退方式。Python 测试不能替代真实宿主验收。
