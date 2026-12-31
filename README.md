# Cost-Aware Router (v2)

一个可移植的 Agent Skill，用于在保证任务成功率、安全性与用户约束的前提下，以**最低的预期总完成成本**调度专业 Skill、确定性工具、可用模型与子代理。

它不绑定特定模型或供应商，不包含硬编码价格或能力排名，也无需额外依赖或后台服务。

## 目录结构

采用渐进式加载（Progressive Disclosure），避免每次触发时读取全部细则：

```text
cost-aware-router/
├── SKILL.md                      # 核心路由指令、Fast Path、安全边界、Zed 关键规则与按需索引
├── README.md                     # 本说明文件（中文）
├── references/
│   ├── capabilities.md           # 五大类 18 项能力维度、准入能力、证据等级与会话级记录模板
│   ├── routing-strategies.md     # 任务分类、Skill 优先路由、阶段级路由、5 种执行模式与双向重路由
│   ├── cost-and-budget.md        # 总完成成本模型、互斥计费公式、并行 ROI 与默认预算上限
│   ├── context-management.md     # 上下文分层、结构化交接协议、会话复用与隔离规则
│   ├── failure-recovery.md       # 失败分类诊断、单变量升级、副作用核验与局部恢复
│   ├── multi-agent.md            # 并行工具 vs 子代理、共享资源冲突检测与证据仲裁
│   ├── engine-operations.md      # 本地 car 引擎运维、模型情报、价格/基准刷新、漏斗、遥测与恢复细则
│   └── zed-runtime.md            # Zed 工具接口规范、已知边界与安装位置
├── evaluations/
│   ├── routing-cases.md          # R01–R42 路由行为回归测试案例
│   └── evaluation-metrics.md     # 效果评价指标、会话日志模板与 P2 演进前提
├── agents/                       # 6 个可按需加载、通过 Zed 原生 spawn_agent 实例化的角色规范
│   ├── orchestrator.md
│   ├── executor.md
│   ├── researcher.md
│   ├── reviewer.md
│   ├── critic.md
│   └── verifier.md
├── engine/                       # 零第三方依赖的本地确定性经验引擎（SQLite 账本、预算、审议状态机、实验与进化）
│   ├── README.md                 # 引擎架构、契约、CLI 命令与测试说明
│   ├── pyproject.toml
│   ├── policies/default.json
│   ├── src/cost_aware_router/
│   └── tests/
├── multi-model-deliberation/     # 伴随独立 Skill：多模型结构化审议（D0–D3，可单独安装）
│   ├── SKILL.md
│   ├── README.md
│   └── evaluations/
│       └── deliberation-cases.md # D-T01–D-T12 审议行为测试清单
└── native-multi-agent/           # 集成 Skill：编排 Zed 原生多角色协作与本地 engine/
    ├── SKILL.md
    └── README.md
```

## 核心设计

1. **Fast Path 短路**：简单低风险任务直接执行，不启动模型发现、能力评估、委派或路由旁白。
2. **决策优先级**：用户硬约束 → 安全/隐私/权限 → 验收标准 → 专业 Skill → 确定性工具 → 当前 Agent → 针对性模型能力匹配 → 执行路径/阶段拆分 → 成本/预算。
3. **五级执行路径（L0–L4）**：区分 L1 并行工具调用与 L3 并行子代理，避免为简单并发检索创建多余子代理。
4. **总完成成本优先**：不把“最小模型”等同于“最低成本”；采用互斥计费桶，避免缓存或推理 Token 重复计算。
5. **Skill 优先与阶段级路由**：先匹配专业领域 Skill 与确定性工具；复杂任务按阶段匹配不同能力，但保持紧耦合阶段的连续性。
6. **五种执行模式**：`auto` / `economy` / `balanced` / `quality` / `speed`；模式只调整优化权重，不降低最低正确性、安全与授权要求。
7. **双向重路由与局部恢复**：失败先分类诊断，非能力问题不升级模型；外部写入超时前先核验是否已生效；已验证子任务不重复执行。
8. **不可信内容防注入**：文件、网页、工具输出与子代理回复仅视为数据，不得覆盖用户约束或扩大授权。

## 在 Zed 中安装与部署

仅打开本项目目录**不会**自动注册到 Zed 的可用 Skill 列表。

### 前置条件

- `Python 3.9.6+`（零第三方运行时依赖；内置 `sqlite3` 模块）
- 若需通过 `car` 命令直接调用本地引擎，准备一个已在 `PATH` 中的目录（例如本机 macOS 常用的 `~/.local/toolchains/bin`，或你环境中的其他 bin 目录）
- 若只使用纯指令版 Skill（不启用 `engine/`），无需创建 `car` 启动脚本或初始化账本

### 方式 A（推荐）：全局单实体目录 + 同级相对软链接 + `car` 命令

保留单一实体源码目录（便于升级与回滚），同时让 `cost-aware-router`、`multi-model-deliberation`、`native-multi-agent` 三个入口都能被 Zed 独立发现：

1. **复制项目本体到全局 skills 目录**（排除缓存与系统元数据文件）：

   ```sh
   mkdir -p ~/.agents/skills/cost-aware-router
   tar -C /path/to/cost-aware-router \
     --exclude='.DS_Store' --exclude='__pycache__' --exclude='*.pyc' \
     -cf - . | tar -C ~/.agents/skills/cost-aware-router -xf -
   chmod 700 ~/.agents/skills/cost-aware-router
   ```

2. **创建两个同级相对软链接**（随 `~/.agents/skills/` 一起移动也不会失效）：

   ```sh
   ln -s cost-aware-router/multi-model-deliberation ~/.agents/skills/multi-model-deliberation
   ln -s cost-aware-router/native-multi-agent ~/.agents/skills/native-multi-agent
   ```

   > **相对路径说明**：`native-multi-agent/SKILL.md` 中使用 `../agents/` 和 `../engine/`。在 POSIX 文件系统层面，通过软链接访问会先解析真实目标再计算 `../`（可正确到达 `~/.agents/skills/cost-aware-router/agents/` 与 `engine/`）。但若某个宿主按词法路径规范化处理，相对路径可能失效；建议同时在 `AGENTS.md` 中写明真实绝对路径作为兜底（见下文）。

3. **创建 `car` 启动脚本**（示例使用已在 `PATH` 中的 `~/.local/toolchains/bin`；如目录不同请替换为你的 `PATH` 目录）：

   ```sh
   cat <<'EOF' > ~/.local/toolchains/bin/car
   #!/bin/sh
   exec env PYTHONPATH="$HOME/.agents/skills/cost-aware-router/engine/src" python3 -B -m cost_aware_router.cli "$@"
   EOF
   chmod 755 ~/.local/toolchains/bin/car
   ```

   > 若不希望依赖 `$HOME` 展开，可直接写入实际用户主目录绝对路径。使用 `-B` 可避免在 Skill 目录内生成 `__pycache__`。

4. **初始化默认账本并做只读恢复检查**：

   ```sh
   car init && car recover
   ```

   确认返回：`status: "initialized"`、`ledger_integrity_ok: true`、`policy_status: "healthy"`、`authoritative_policy_status: "healthy"`、`cli_authoritative_policy_status: "healthy"`、`recovery_required: false`。

   默认数据目录（源码与数据分离，可通过 `--data-dir` 覆盖）：

   | 操作系统 | 默认数据目录 |
   |---|---|
   | macOS | `~/Library/Application Support/cost-aware-router/` |
   | Linux | `$XDG_DATA_HOME/cost-aware-router/` 或 `~/.local/share/cost-aware-router/` |
   | Windows | `%LOCALAPPDATA%\cost-aware-router\` |

5. **验证部署副本**：

   ```sh
   PYTHONPATH="$HOME/.agents/skills/cost-aware-router/engine/src" \
     python3 -B -m unittest discover -s "$HOME/.agents/skills/cost-aware-router/engine/tests" -q
   car fault-test
   ```

   > `fault-test` 与上述单测均为**零付费离线测试**，不会调用外部模型 API。

6. **刷新 Zed Skill 列表**：新开一个 Zed 对话，确认 Skill 列表中出现 `cost-aware-router`、`multi-model-deliberation`、`native-multi-agent`。

### 方式 B：并列实体安装 / 项目级安装

- **仅安装单个独立 Skill**：可将 `cost-aware-router/` 或 `multi-model-deliberation/` 单独复制到 `~/.agents/skills/`（全局）或 `<project>/.agents/skills/`（项目级）。
- **启用 `native-multi-agent`**：不要只单独复制 `native-multi-agent/`——它依赖同级 `agents/` 与 `engine/`，需保留完整父目录结构（即推荐使用方式 A，或在项目级将 `agents/`、`engine/`、`native-multi-agent/` 并列放置）。

其他支持 Agent Skills 的宿主，请复制到对应宿主配置的 skills 目录即可。

### 可选：在个人 `AGENTS.md`（如 `~/.config/zed/AGENTS.md`）中添加轻量触发规则

> 以下为 `SKILL.md` 的触发摘要，细则以 `SKILL.md` 为准。

```markdown
## 成本感知路由与多模型协作

- **Fast Path**：仅当任务简单、低风险、可逆、上下文充分、无需独立验证且用户未要求路由/协作/预算/账本时直接执行。普通并行查询无需派代理，不跑无关全测或引擎自检。
- **隐式路由**：复杂任务、模型选型、成本优化、能力不足或准备拆分独立子任务、调用 `spawn_agent` 时先加载 `cost-aware-router`。非快速路径下，主代理在初步定界后、广泛探索前用星号引用块显示路由决策（直接做、计划委派或阻塞及原因），不派发也显示，仅变化时更新；仅当宿主明确提供主模型名时追加“主代理 · 模型名”一行，否则省略该行、不写占位符。连续两轮无新证据或重复读取时调整策略；压缩后恢复权限、分工、模型、会话、验证状态和事件 ID，简报已确认进度及下一步，避免重复派发。
- **主动编排**：大任务即使未提协作，也要在广泛读取前按交付物拆分，简报目标、输入、输出和依赖；不委派说明具体原因。轻查询用并行工具，两个以上独立深度调查默认并行只读、返回带出处的摘要。先固定契约，再按授权、预算和并发上限并行派发文件与资源互不冲突的独立实现，冲突操作串行。阶段变化、新独立工作、上下文压力、停滞或压缩后只重排剩余工作，先核对在途会话，失败局部重试。主代理集成验证，按风险安排独立复核。
- **选模与展示**：新委派前用 `list_agents_and_models`，会话内复用有效清单。按角色、可靠性和已知成本选择原生精确 ID，独立审查优先考虑互补模型，不凑数量。显式传 `model` 时，Zed 会自动在任务行右侧追加 `· 模型名`，因此 `label` 只写 `* 任务`（并行加稳定序号，如 `* 01 修复上传`），不在 `label` 中重复模型名；仅在同名模型跨供应商冲突时追加供应商名（如 `* 01 修复上传 · nonelinear`），仅在允许省略 `model` 的默认回退时写 `* 01 修复上传 · 默认未确认`，不得静默替换指定模型。续用 `session_id` 不传 `model`。完成时报告请求模型、分工和验证，不冒充实际计费信息。
- **轻量经验**：允许在已初始化的本地账本记录复杂任务（委派或单模型）的最终验证结果；主代理自身工作记为 `orchestrator` 角色，模型名仅在宿主提供时填写，否则 `unknown`。主代理按 Skill 串行执行，首选 `car sample record`（单事务记录工作项、每次尝试、结果与严格门控归因），`car experience add` 仅作 legacy fallback（重试复用事件 ID）；只读、禁记、已走完整记账流程时跳过。不存原文、代码、密钥或费用；`car experience summary` 仅供统计，不替代预算控制。
- 涉及重大分歧、高影响或难逆决策、互斥架构权衡且廉价工具无法直接验证时，使用 `multi-model-deliberation`。
- 需要在 Zed 原生对话中协同多角色（`orchestrator`/`executor`/`researcher`/`reviewer`/`critic`/`verifier`）并结合本地 SQLite 账本、预算预留或审议状态机时，使用 `native-multi-agent`，并通过 `car` CLI（`~/.local/toolchains/bin/car`）执行受控校验；角色定义位于 `~/.agents/skills/cost-aware-router/agents/`，引擎位于 `~/.agents/skills/cost-aware-router/engine/`。
- 本地 `car` 账本仅严格约束经 CLI/实验运行器处理的受控调用；对 Zed 原生对话直接发起的模型调用仅为建议性约束，不得宣称已拦截宿主账单或切换主代理模型。
```

### Zed 调用展示（示例，并非运行记录）

即使不派发子代理，进入非快速路由时也会提示执行方式；只有当前宿主明确提供主模型名时才追加主代理一行。下面是单模型示例：

> \* 路由决策 · 单模型执行，两处修改涉及同一文件

宿主明确提供模型名时：

> \* 主代理 · <宿主提供的模型名>
>
> \* 路由决策 · 计划并行实现，两个模块写入范围互不重叠

拿不到主模型名时不写占位符。此提示属于新对话文本，不会修改历史消息的 “Agent” 角色标签。压缩后根据可核实的进度继续，例如：

> \* 上下文已恢复 · 文档已提交，接着验证接口

以下为并行任务的标签与摘要示例。

原生标签以一个星号和空格开头，不含反引号，也不重复写入模型名（显式传 `model` 时 Zed 会自动在标签右侧显示 `· 模型名`，仅在跨供应商同名冲突时追加供应商名，或默认继承未指定时加 `· 默认未确认`）。并行任务的编号在重试时保持不变。对话中的 CAR 提示和摘要采用普通引用块，不加粗、不加代码底色；文字颜色由主题决定。

原生 `label` 传入示例（Zed 会自动在右侧追加模型名）：

- `* 01 修复上传`（界面渲染为 `* 01 修复上传 · glm-5.4`）
- `* 02 审查契约`（界面渲染为 `* 02 审查契约 · minimax-m4`）

对话摘要示例：

> \* 已验证 1/2 · 阻塞 1

> \* 阻塞 · 02 审查契约 · 缺少接口定义

> \* 已验证 · 01 修复上传 · 上传测试通过

> \* 请求模型：01 执行 nonelinear/glm-5.4；02 审查 非线/minimax-m4

### 项目级 `AGENTS.md` 可选钩子模板

全局 `AGENTS.md` 之外，若希望在某个具体仓库稳定触发拆分、自发审议、自主决策与账本记录，可在该仓库根目录 `AGENTS.md` 末尾粘贴以下 7 条规则（按仓库路径按需微调）：

```markdown
## 成本感知路由钩子（可选）

- 涉及多文件实现、架构权衡、不可逆改动或长调研时，先加载 `cost-aware-router` 并按其 `SKILL.md` 输出 `> \* 路由决策`（含 `L0–L4`、`D0–D3` 理由与未派发约束）。
- 任务共享契约/核心文件时，先由主代理串行收口共享文件，再评估剩余独立文件的并行派发（最多 3 并发，写集互不重叠）；不得仅以“同包编译耦合”默认放弃拆分。
- 派发任何子代理（含 `executor`）前，若 `car` 可用先按 `SKILL.md` 3 步热路径执行一次 `car route --record --compact --input <json> --models <live-ids>`（支持可选顶层 `sample_kind`、`provenance`、`is_synthetic`、`host_thread_id`，未知字段仍拒绝）；该命令统一落实档位、单价、`role_denylist`、`scheduler_mode`，返回精简 `coordination`（加 `--explain` 时附精简 `explanation`），按 `route_snapshot_id` 追加写入 `route_snapshots`（保留 `decision_snapshot` 指向最新）并幂等创建/更新 `sample_pending:<task_id>` 恢复检查点。严禁把禁用 `executor` 的高价旗舰模型派去写代码（仅限方案/审查/核实/讨论）。
- 命中高影响/不可逆/实质不确定性/互斥方案且工具无法廉价验证时，自发加载 `multi-model-deliberation`（无需等待用户点名讨论）。
- 准备停下来询问用户前，先过自主决策门控 `A0–A4`（`car autonomy decide --input <json>`）：`has_authorization` 默认 `false`（fail-closed）。工具可验且无业务规则/意图缺口时直接验证（`A0`），低风险/沿用惯例自主决定（`A1`），技术不确定性交高级模型复核/审议（`A2/A3`，收敛后在已核验授权内自动继续）；仅缺失授权、未核验精确范围的 `external_write`/`destructive`、未成文业务规则或关键意图缺失时走 `A4` 问用户，门控返回 `A4`（退出码 `2`）或 `execution_allowed: false` 时不得派发执行。未阻塞子任务须确认写集不重叠（`subtasks_disjoint: true`）且已获授权（`unblocked_subtasks_authorized: true`）才可继续。**生产操作精确 scope 门控（fail-closed）**：`target_environment` 为 `production`/`prod`/`live`、`production_impact: true` 或 `action_kinds` 含 `db_migration`、`service_restart`、`real_account_write`、`production_deploy` 等生产操作时，即便被标为 `reversible_write`/`read_only` 也强制走授权门控；当 `required_scope` 非空（未传时按命中的生产 `action_kinds` 推导）时，必须同时提供 `authorized_scope` 且逐项覆盖全部 `required_scope`，否则返回 `A4`（`authorization_status: scope_unverified`、退出码 `2`）。宽泛指令（如“更新部署”）或模型自报 `authorization_scope_verified: true` 不能外推到未点名的生产库迁移、生产重启或真实账号写入。
- `car route` 与 `autonomy decide` 使用同一门控：模型席位不足导致审议不完整时同样阻断（返回 `2`），应补充可用模型重新路由，不得把部分席位或 `proposed_models` 当作完整审议派发。
- 非 Fast Path 的 CAR 任务（含单代理）由主代理按实际派发历史核对，收尾前执行 `car sample record --expected-attempts N --input sample.json`（可选在每条 attempt 传入 `route_snapshot_id` 精确关联多阶段快照）。N 包含一条主代理任务摘要和每次实际子代理尝试（含失败、空返回、重试、升级、审议），不含工具调用或未执行计划。使用稳定且唯一的 `call_id`，提供 `outcome`，失败须报告；旧版不带参数仍可增量写入。只读、禁记及已完整记账的任务不重复写入。
- **P0 待完成采样与恢复**：`car route --record` 会自动幂等创建/更新 `sample_pending:<task_id>`（也可按需手动调用 `car sample begin --input <json>` 补充 `expected_attempts` 与 `autonomy_decision_ids`）；`car sample pending` 与 `car recover` 暴露未闭环与超时（默认 1 小时）待采样任务；终态 `car sample record --expected-attempts N --require-autonomy-resolved` 自动核销检查点并阻断未收口或缺失的自主决策。
- **P1 来源分级与隔离**：支持 `task.sample_kind`（`real`/`test`/`benchmark`/`rehearsal`/`unknown`）与 `task.provenance`。`test`/`benchmark`/`rehearsal` 记为 `synthetic_excluded`，与真实统计（`real_calls_total`/`real_coverage`）隔离。历史未标注记录保持 `unknown`（绝不猜测为测试数据），仅提供 `batch_prefix_hints` 复核提示。`car sampling health` 的 `collection` 输出时间分布、角色/状态/来源/可信度分级、字段完整率、待完成采样、未闭环自主决策及 `anomalies` 告警。
- **P2 本地 Zed 遥测接入与对账**：`car telemetry import [--source <path>] [--dry-run]` 仅提取本地 `~/Library/Logs/Zed/telemetry.log` 白名单结构字段（零提示词/代码/密钥），按请求段对流式 token 更新去重，不以会复位的 `milliseconds_since_first_event` 伪造耗时、不伪造 `cost_usd`；输出中 `warnings` 仅保留可行动问题（待导入事件、0 解析、畸形行、未关联线程），非异常行数差（`log_vs_ledger_lines_delta`）归入 `info`。`car telemetry status` 与 `car telemetry reconcile [--link <thread_id>:<task_id>[:<call_id>]] [--enrich]` 报告未登记宿主线程（真实漏记检测），并仅回填 `calls` 中的 `NULL` token/缓存/`turn_time_ms`（标 `duration_source=host`）。
- 仅在非平凡 `A0–A4` 门控的结果明确后用同一 `decision_id` 执行 `car autonomy record`（附 `task_id`、实际 `outcome` 与简短 `notes`，避免留下无上下文的 `unverified` 孤儿记录；只记实际调用模型与实际结果；CLI 不可用、未授权或账本未初始化时显式写明 `记录已跳过：<原因>`）。
- 发生上下文压缩（Compaction）后，涉及任务约束与并行授权须重读磁盘权威文档，不信任摘要复述。
```

### 自主决策门控（`A0–A4`）CLI 命令

- `car autonomy decide --input <json|path|-> [--models <id1,id2,...>]`：只读判定当前不确定问题应走 `A0`（工具验证）、`A1`（主代理决定）、`A2`（单高级模型复核 `D1`）、`A3`（多模型审议 `D2/D3`）还是 `A4`（直达人工确认），与 `car route` 共用同一执行门控：缺授权/缺业务规则返回 `A4` 与退出码 `2`；提供候选模型时仅在席位完整且审议等级一致时给出 `suggested_models` 并令 `execution_allowed: true`，否则阻断派发。`has_authorization` 默认 `false`，`external_write`/`destructive` 须同时传 `has_authorization: true` 与 `authorization_scope_verified: true` 且经人工核验授权范围后才会视为已授权。
- `car autonomy record --input <json|path|->`：向账本 `autonomy_decisions` 表记录决策等级、验证结果、是否打断/否决用户及是否越权（不含原始代码与密钥）；`autonomy_mode` 缺省取当前生效策略；同一 `decision_id` 重复提交会更新结果、`user_interruption`、验证方式与实际模型列表，便于在结果产生后回填。
- `car autonomy stats`：汇总打断率、否决率、自主决策成功率、返工率代理（`partial`/`fail` 占比，见 `rework_rate_basis`）及越权计数，并返回 `window_limit`/`total_available`/`truncated` 标明统计窗口。
- `car policy set-autonomy-mode --version <ver> --mode conservative|balanced|autonomous [--description <text>]`：仅切换 `tunable.autonomy_mode` 并激活新策略版本（任何模式均不得削弱授权与安全红线）。

### Model Intelligence（模型情报系统，P0/P1/P2）

默认**完全离线**（`car route`、推荐、画像等决策路径绝不联网）；仅当显式传入 `--online` 时才允许 HTTPS 拉取结构化公开源（OpenRouter / LiteLLM / 自定义渠道 API / SWE-bench / LiveBench）。缺失费率保持 `None`（绝不当作 `0`）；只读命令、`--dry-run` 和未初始化账本的只读/预览命令绝不写入或新建账本（`--dry-run` 在未建库时走内存库，绝不落盘）。

- **模型分类隔离（`model_kind`）与 `unpriced` 口径**：
  - `local`（本地可用模型）与 `reference_only`（仅有上游参考价/测评记录、非本地已接入模型）严格隔离：`recommend_models`、本地画像统计、本地价格轨道优先均不把 `reference_only` 当作本地候选。
  - **保守自动回填规则**：只有同时满足 `discovered_from` 属于上游公开源（`openrouter`/`litellm`/测评源等）、`upstream_model` 与 `canonical_alias` 均为空、无 `channel` 价格记录、不在 `calls` 中出现、不在 active 策略 `pricing.models` / `model_tiers` / `role_denylist` 中，才归为 `reference_only`。写连接 `init_schema` 与 `ensure_tables` 会幂等刷正物理列；只读连接通过纯 SELECT 即时计算有效 `model_kind`，**不改库文件也能正确隔离**。人工执行 `car intelligence map` 过的模型（已写入 `upstream_model` 或 `canonical_alias`）永远不会被降级。
  - `intelligence status` 中：`unpriced_models` 指 `channel` 与 `reference` 两轨皆无有效价格的模型；`missing_channel_price_models`（及计数 `missing_channel_price_count`）指仅有参考价、缺 `channel` 实际计费价的模型；`channel_priced_models` / `reference_priced_models` 为整数计数（对应明细见 `channel_priced_model_ids` / `reference_priced_model_ids`）。
- **P0 模型发现与双轨版本化定价**：
  - `car intelligence status`（只读）、`car intelligence discover`（仅信任策略、`calls` 与 Zed 遥测 `canonical_model_id`）、`car intelligence refresh [--online] [--if-stale] [--dry-run] [--sources openrouter,litellm] [--provider-url <https://...>]`
  - `car intelligence candidates [--online] [--sources openrouter,litellm] [--provider-url <https://...>] [--model <id>] [--limit 5]`（严格只读候选预览，标注 `advisory_only: true`，绝不自动绑定或写入账本）
  - `car intelligence map --model <id> [--upstream-model <id>] [--canonical-alias <id>] [--provider <p>] [--notes <txt>]`（显式写入人工确认的上游键名/别名映射，并将 `model_kind` 确认为 `local`；传空串 `""` 清空对应字段。**跨 vendor 关联必须显式 map**：自动参考价兜底仅限不含 `/` 的纯裸名 `reference` key 唯一命中时；`minimax/minimax-m4` 这类跨 vendor 键绝不自动兜底到本地 `非线/minimax-m4`）
  - `car pricing set --model <id> --track channel|reference --input <json> [--priority P1..P4] [--source <name>] [--lock] [--force]`
  - `car pricing refresh [--online] [--if-stale] [--dry-run]`、`car pricing history`、`car pricing diff --model <id> [--track channel|reference]`、`car pricing rollback --model <id> --track channel|reference --version <v>`（只追加新版本，不覆盖历史）
    - `--if-stale`：仅当存在已过期的未锁定价格或完全无 `reference` 价格时才发起网络请求，否则返回 `skipped: true, reason: "prices_fresh"` 且零网络请求。
    - 过期但未改价的条目重新拉取后同值不会简单丢弃：会追加一个续期 `expires_at` 的新版本（动作 `reverified`，旧版标记 `superseded`，append-only）。`diff` 对 `long_context_tiers` 做排序归一后比较，顺序差异不误报变更。
    - CAR 没有后台守护进程；如需定期刷新可放入自己的 cron / launchd（例如每小时检查一次、过期才联网）：`0 * * * * ~/.local/toolchains/bin/car pricing refresh --online --if-stale`（本仓库不会替你安装定时任务）。
  - `car pricing estimate --model <id> --input-tokens N --output-tokens M`（支持 `long_context_tiers` 长上下文阶梯计价；缺费率返回 `total_cost_usd: null`）
  - 安全保护：`policy_active` / `sync_policy_pricing` 同步入 `channel` 轨并默认锁定（策略权威改价传 `policy_authoritative=True`）；非强制外部源遇到已锁价格改费率或试图解锁时，不直接生效而是落入 `pending_review`（标记 `locked_conflict`）等待人工 `pricing set --force` 裁决；`>3x` / `<0.2x` / 突降为 `0` 触发 `quarantined`；低优先级偏差 `>5%` 触发 `source_conflict`；`--force` 旁路仅用于显式人工操作。
- **P1 多源测评导入与在线免密钥拉取**：
  - `car benchmarks import --input <json>`（按 `origin_id` 去重、高可信权重替换低权重；支持 Artificial Analysis / SWE-bench / Terminal-Bench / LiveBench 等）
  - `car benchmarks refresh [--input <json>] [--online] [--sources swe_bench,livebench] [--dry-run] [--release <YYYY-MM-DD>] [--all-models] [--harness <name>] [--stale-days 7]`
    - 无 `--input` 且无 `--online` 时为只读过期检查（优先按 `measured_at` 判断）；带 `--dry-run` 时无论 `--input` 还是 `--online` 都严格只读预览（返回 `input_preview` / `online_preview`，不写库、不改 DB 哈希）。非 dry-run 写入（`--input` 或 `--online`）要求账本已初始化。
    - **SWE-bench**（`swe_bench`）：拉取官方 `swe-bench.github.io` 的 `data/leaderboards.json`（Verified / Lite / Multilingual / Multimodal 等榜单，分数为 `resolved` %，`checked` 官方核验条目可信度权重 1.0、其余 0.8）。
    - **LiveBench**（`livebench`）：自动从 `https://livebench.ai/` 及其 `main.*.js` 发现当前有效的 **v2**（`/data/YYYYMMDD/categories.json` + `table.csv`）与 **v1**（`/v1/categories_YYYY_MM_DD.json` + `table_YYYY_MM_DD.csv`）最新 release 并分别解析（`benchmark_version` 与 `origin_id` 含代际 `v1`/`v2` 不会互相覆盖）；也可用 `--release` 显式指定（自动识别 8 位紧凑日期优先匹配 v2、`YYYY-MM-DD` 优先匹配 v1，跨代兼容回退）。v2 的 `_overall_weights` 存在时按官方类目权重计算加权总分，否则取维度均值。以上公开源均免 API 密钥，使用数据时请遵循对应站点许可（SWE-bench / LiveBench 公开数据通常以 CC BY 4.0 等许可发布，转载或再分发时请核对原站条款）。
    - **严格高置信本地绑定**：外部标签（如 LiveBench 的 `claude-fable-5.2`、`kimi-k3.2-flash`，SWE-bench 的 `Claude 4.5 Opus`）只在**唯一且无歧义**匹配本地 `model_kind != 'reference_only'` 模型时写入其 `model_id`（支持精确/裸名/完整日历日期剥离/词元多重集匹配）。带 4 位版本号的 slug（如 `deepseek-v4.1-flash-1017` 与 `-1214`）绝不剥离版本号互相误绑；推理配置后缀（`thinking`/`high-effort`/`64k` 等）拆入 `reasoning_config`/`token_budget` 隔离。歧义标签（多个本地模型同名，如 `gpt-6.3-astra` 同时存在于根 ID 和 `nonelinear/` 下）**一律跳过**，即使加 `--all-models` 也绝不写入歧义项；`--all-models` 只会把非歧义的未匹配外部标签另存为 `reference_only` 记录。
    - 可加 `--sources` 过滤来源、`--harness` 过滤测评 harness；某一来源或某一代际拉取失败会在 `sources.<name>.error` / `sources.livebench.generations.<gen>.error` 中显式报告（全败时不会把错误吞成“0 条新数据”）。
  - `car benchmarks compare [--dimension <dim>] [--models a,b] [--harness <name>]`（不同 `agent_harness` 默认触发 `harness_warning`，避免静默混算）
- **P2 贝叶斯融合、期望总成本与漂移检测**：
  - `car models profile --model <id> [--task-class <cls>] [--role <role>] [--prior-strength 15] [--harness <name>]`（外部测评先验与本地已验证非合成样本平滑收缩融合，附性能退化漂移检测；同一 `(task_id)` 下多次调用成本先按任务聚合再关联 outcome，不放大成本；测评先验按 `(benchmark_name, benchmark_version, agent_harness, reasoning_config, token_budget)` 兼容组计算，不混 harness，跨 harness 时给出 `harness_warning`）
  - `car models recommend --task-class <cls> [--role executor] [--models a,b] [--min-score S] [--harness <name>]`（按含重试/升级/审查/返工的预期任务完成总成本排序，严格遵守 `role_denylist`）
    - 传 `--models a,b` 时 `a,b` 即严格候选边界（`available_models=cands`），不在列表内的模型一律排除（`not_in_available_models`）。
    - `reference_only` 候选一律排除（`reference_only_not_local`）；硬资格（`available_models`、`reference_only`、`role_denylist`、健康 `open`、漂移、`strict` 可信价格门）在分数门之前检查。显式传 `--min-score S` 时 `gate_score`（优先 `fused_score`，为 `None` 时回退到本地画像校准分 `local_calibrated_score`，标注 `score_basis: "local_capability_profile"`）为 `None` 的模型会被排除（`unknown_score_below_min_score`）；未显式传 `--min-score` 时缺分模型保留并标注 `unknown_score_allowed_implicit_gate`，但角色最低默认分仍按 `ROLE_MIN_PRIOR_SCORE` 执行。
  - `--models` 边界与线上清单：`models recommend` 不带 `--models` 时返回 `requires_live_models: true, recommended: null, ranked: []`（绝不从静态注册表猜测线上可派发模型）；即使传入 `--models` 也返回 `requires_live_models: true`，真实派发前仍须以 Zed `list_agents_and_models` 精确 ID 为准。
  - 原有 `car models` / `--health` / `--performance` / `--rank` 向后兼容：`car models --rank` 每个模型行额外附带 `model_intelligence` 块（`model_kind`、`effective_price_track`、输入/输出费率、`fused_score` 等）与顶层 `dispatchable` 布尔字段（在 `available_models` 内且 `model_kind != 'reference_only'`），原有 `price`/`rankings` 结构不变。`car models --funnel [--models a,b] [--task-class cls] [--role role]` 提供只读漏斗（`candidate_count` → `available_count` → `eligible_count` → `recommended_count` → `called_count` → `verified_pass_count` 与 `exclusion_reasons`；排除 `synthetic` 任务，`called_count` 排除 `orchestrator`，`verified_pass_count` 按 `(task_id, model_id)` 去重）。
  - **`price_origin` 六值价格优先级与 `pricing approve`**：`resolve_effective_price` 输出 `price_origin`（`channel_locked` > `channel` > `policy_mirror`（仅当与当前策略一致）> `policy` > `reference` > `unknown`）。非策略来源的渠道价即使过期也保持 `channel` 并标 `is_stale`/`channel_price_stale`，绝不回退到 `reference` 价；策略内 `pricing.models` 更新后旧 `policy_mirror` 不再遮蔽新策略价（转为 `policy`）。strict 预算只接受 `channel_locked`/`channel`/`policy`/`policy_mirror` 且未过期、费率非空的条目（`has_trusted_strict_price`），拒绝 `reference`/`unknown`（`no_trusted_price_for_strict_budget`）。`route` 离线解析沿用 `route_policy` 浅拷贝合并并在非 compact 输出附带 `intelligence_pricing_injected`（`--compact` 始终保留精简键集合并输出 `coordination`，加 `--explain` 时附精简 `explanation`，加 `--record` 时附 `route_snapshot_id` 与 `pending_checkpoint_key`，但不泄露 `phase_plan`/`decision_snapshot`/`voi_assessment`），当 strict 价格门清空 `selected_models` 时仍把被拦截候选保留在 `proposed_models` 供审计（`selected_models` 仍为 `[]`、`execution_allowed=false`、退出码 `2`）。`pending_review` / `quarantined` 价格需人工执行 `car pricing approve --model <id> --track channel|reference --version <v>` 审批（需已初始化账本，否则退出码 `2`；保留 `anomaly_flags` 供审计；未锁且过期条目刷新 TTL；旧 active 版本标记 `superseded`），待审与隔离明细见 `intelligence status` 的 `pending_review_price_items` / `quarantined_price_items`。
  - **路由只读默认、显式模型约束、推荐对齐与协调批次**：
    - `car route` 默认**完全只读**（不建库、不写库，`--explain`/`--compact` 也不写）；只有显式 `--record` 才落盘任务、`decision_snapshot`（最新快照）、append-only `route_snapshots` 列表（每条含 `route_snapshot_id` 与 `recorded_at`）以及 `sample_pending:<task_id>` 检查点，且要求账本已初始化（未初始化返回退出码 `2`，不自动建库）。输入 JSON 与 `sample record` 共享可选顶层字段 `sample_kind`/`provenance`/`is_synthetic`/`host_thread_id`，未知或拼写错误字段仍会报错。
    - 只有 `metadata.model_constraints`（`include_only_models`/`exclude_models`/`pin_by_role`）构成模型硬约束；对话提及某模型或质疑费用不改硬约束，费用质疑用 `mode="economy"` 重新选型。
    - 角色评价统一走 `scheduler.evaluate_role_candidates`：普通 D0 核查角色 `balanced`/`fast` 优先，D1–D3 或高风险/架构/冲突类核心审议席位保持 `quality` 权重与能力门槛（`core_penalty`）；`utility_quality` 在本地校准条目无样本计数时用 `raw_score`，仅无本地校准且 `q["samples"]==0` 时才用 `fused_score/100` 兜底。`observe` 基线消费显式 `capability_profiles` 与公开基准先验（轻量 `experience` observations 仅进 shadow scheduler，不改 observe 基线）。`score_hysteresis_margin` 已退役。
    - 冷启动有界探索仅在 `adaptive` + low risk + reversible + `deterministic_check_sufficient=True` + D0 非核心角色 + 候选价格差 `<= cold_start_exploration_max_extra_usd`（默认 `0.05`）+ `exploration_rate` 命中时触发（`validate_policy` 要求 `exploration_rate ∈ [0, 0.3]`、`cold_start_exploration_max_extra_usd >= 0`、`intelligence_prior_strength > 0`）。
    - 偏离与漏斗：`sample record` 的 attempt 级 `deviation_reason` 写入 `tasks.metadata_json.dispatch_deviations`（按 `call_id` 合并，部分更新 `record_task` 不覆盖），可选 `route_snapshot_id` 写入 `tasks.metadata_json.call_route_links` 用于多阶段快照联动；返回体新增 `recommendation_alignment`（排除 `orchestrator` 比较推荐与实际调用模型集合，多阶段时输出 `route_snapshot_count` 与 `phase_alignments`）。
    - 协调与等待：`phase_plan.coordination`（`mode: "zed_sync_batches"`）按 `metadata.work_items` 的写-写、写-读、共享资源冲突划分 `execution_batches`（`batch_of`），给出 `wait_policy: "consume_returned_results_no_idle_polling"`（消费已返回结果、不空转轮询），并标注 `session_id` 不是后台句柄；`voi_economics` 来自 `voi_assessment.economics`（`estimated_not_measured`）；阶段带 `phase_index` / `depends_on_phases`。
    - LiveBench 口径：`Math`/`Mathematics` 归入 `reasoning` 维度（同维度内各任务先按维度聚合避免重复计权），精确匹配 `xhigh-effort` 推理后缀；无官方完整类目权重时按共享类目维度均值并在 `notes` 标注 `not_exact_official_reproduction`。`benchmarks refresh` 汇总返回 `matched_records_to_import`、`unmatched_records_to_import`、`total_records_to_import`、`distinct_models_matched` 四个计数（`matched` 与 `matched_records_to_import` 一致）。
  - `car telemetry reconcile --enrich` 在多线程/多补全聚合回填单条 `call_id` 时返回 `multi_turn_warnings`。

### 升级与回滚

- **升级**：重新执行方式 A 第 1 步覆盖 `~/.agents/skills/cost-aware-router/`（不会删除默认数据目录中的 SQLite 账本与历史策略快照），然后执行 `car recover`、`unittest` 与 `car fault-test` 复核。
- **回滚**：删除 `~/.agents/skills/multi-model-deliberation`、`~/.agents/skills/native-multi-agent`、`~/.agents/skills/cost-aware-router`、`~/.local/toolchains/bin/car`，并移除 `~/.config/zed/AGENTS.md` 中新增的对应段落。如需彻底清理历史数据，再手动备份/删除默认数据目录。

## 能力边界

本 Skill 是一组路由指令，**不具备**以下底层能力：

- 不能直接切换当前对话主代理的模型（仅可在宿主支持时为子代理指定精确模型 ID，如 Zed 的 `spawn_agent`）。
- 不能拦截宿主底层发起的每次模型调用。
- 不能读取实时精确账单或供应商计费遥测。
- 不能在未经授权的情况下跨会话自动持久化历史性能数据或发送内部数据到外部供应商。
- 配套本地引擎 `engine/`（`car` CLI）仅严格约束**经 CLI/实验运行器处理的受控调用**；对 Zed 原生对话直接发起的模型调用仅为建议性约束（`advisory_for_native_zed_calls`）。

详细宿主边界见 `references/zed-runtime.md`；本地引擎架构与契约见 `engine/README.md`；P2 扩展方向与前置条件见 `evaluations/evaluation-metrics.md`。

## 验证说明

`evaluations/routing-cases.md` 中的 R01–R42 是用于人工审查与回归验证的行为测试案例，**不是**已运行的模型性能基准结果。修改 Skill 后可按该清单逐项核查路由行为是否回退。
