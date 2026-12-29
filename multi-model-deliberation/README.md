# Multi-Model Deliberation (v1)

一个独立、可移植的 Agent Skill，用于在存在**实质分歧、互斥方案或高影响/难回滚决策**时，组织多个模型进行结构化审议，收敛出**一条有证据、有边界、可验证、可执行的建议**。

它不绑定特定模型、供应商、价格或能力排名，也无需外部服务或脚本。

## 目录结构

```text
multi-model-deliberation/
├── SKILL.md                           # 英文核心指令：D0–D3、五阶段协议、P0–P6 证据裁决与输出契约
├── README.md                          # 本说明文件（中文）
└── evaluations/
    └── deliberation-cases.md          # D-T01–D-T12 行为测试清单（未实测）
```

## 核心流程

1. **D0 快速短路**：日常修改、工具可直接验证的事实问题、低风险任务直接跳过。
2. **Phase 1 — 独立分析（Blind Review）**：参与者彼此不可见地并行作答，必须给出可推翻条件（什么证据会改变结论）。
3. **Phase 2 — 分歧提取**：区分假分歧（时间尺度/前提不同）、事实分歧（直接工具核实）、分析假设分歧与价值权衡分歧。
4. **Phase 3 — 交叉质疑（默认最多 1 轮）**：只传递对方最强反驳与新事实；禁止无证据迎合、强行唱反调或迷信模型声望。
5. **Phase 4 — 证据裁决**：按 `P0`（用户约束/安全）→ `P1`（可复现执行/测试）→ `P2`（当前代码/工具契约）→ `P3`（匹配版本文档）→ `P4`（可核查推导）→ `P5`（工程判断）→ `P6`（未验证模型观点）裁决，不搞多数投票。
6. **Phase 5 — 决策收敛**：输出**唯一推荐方案**、放弃替代方案的原因、第一步动作、验收标准、重评触发条件与遗留不确定性。

## 审议等级（D0–D3）

与 `cost-aware-router` 的执行路径（L0–L4）正交：

- `D0`：单模型直接处理（默认）
- `D1`：宿主 + 1 个独立审查者
- `D2`：宿主（主持/裁决）+ 2 个独立参与者
- `D3`：D2 + 最多 1 轮额外核验/质疑（高影响、难回滚决策）

## 在 Zed 中安装

可单独使用，也可与 `cost-aware-router` 配合使用。完整部署步骤见上级 `../README.md` 的「在 Zed 中安装与部署」。

- **方式 A（推荐，随 `cost-aware-router` 一起全局安装）**：保持完整目录位于 `~/.agents/skills/cost-aware-router/`，然后创建同级相对软链接：

  ```sh
  ln -s cost-aware-router/multi-model-deliberation ~/.agents/skills/multi-model-deliberation
  ```

- **方式 B（单独复制安装）**：复制到以下任一位置即可被 Zed 发现：
  - **全局安装**：`~/.agents/skills/multi-model-deliberation/`
  - **项目级安装**：`<project>/.agents/skills/multi-model-deliberation/`

配合 `cost-aware-router` 使用时，建议将两个入口并列注册到同一 skills 目录下。

## 已知边界

- **预算为建议性上限（advisory）**：Skill 无法强行拦截宿主计费，默认最多 3 名参与者、1 轮交叉审查、无新证据即停。
- **无子代理直接互聊**：Zed 中由主 Agent 作为主持人中转结构化简报，并通过 `session_id` 复用原会话做交叉审查（不可同时传 `model`）。
- **单模型回退必须如实标注**：宿主仅有一个可用模型时，可采用多独立会话+不同角色，但必须标注为 `multi-session`，不得冒充 `multi-model`。
- **禁止互相递归**：被 `cost-aware-router` 调用时，不得再反向调用 `cost-aware-router`。
- **默认只读**：审议阶段默认不修改文件、不执行破坏性操作或外部写入。
- **验证说明**：`evaluations/deliberation-cases.md` 中的 D-T01–D-T12 为行为审查清单，尚未在真实多模型会话中执行基准测试。
