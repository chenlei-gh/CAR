# Native Multi-Agent 集成入口

独立集成 Skill 入口，面向 Zed 原生对话编排多角色协作与本地经验引擎（不做 ACP，不替换 Zed 原生 Agent）。

## 它整合了什么

- `../agents/`：6 个可按需加载、通过 Zed 原生 `spawn_agent` 实例化的角色规范（`orchestrator`、`executor`、`researcher`、`reviewer`、`critic`、`verifier`）。
- `../engine/`：零第三方依赖的 Python 本地确定性经验引擎（SQLite 账本、预算规划、审议协议状态机与校验、动态能力画像、对照实验统计、受控自进化门禁与回滚）。
- 修复后的审议协议：
  - 修复 D0 高影响难回滚任务因“暂无分歧”被提前跳过的漏洞；
  - 修复“无新证据即失败”的共识判定冲突；
  - 行动收敛优先、同源证据去重、匿名交叉审查；
  - 诚实标注原生 Zed 宿主边界（不伪造硬账单或 100% 语义迎合检测）。

## 启用方式

完整安装步骤见根目录 `../README.md` 的「在 Zed 中安装与部署」。常见两种方式：

- **方式 A（推荐，全局单实体目录 + 同级相对软链接）**：
  - 将完整 `cost-aware-router/` 部署到 `~/.agents/skills/cost-aware-router/`；
  - 创建相对软链接 `~/.agents/skills/native-multi-agent -> cost-aware-router/native-multi-agent`；
  - 在已加入 `PATH` 的目录（如 `~/.local/toolchains/bin/car`）创建 `car` 启动脚本，并执行 `car init && car recover` 初始化与校验账本；
  - 在 `~/.config/zed/AGENTS.md` 触发规则中显式写明 `agents/`、`engine/` 真实路径及 `car` 路径，防止宿主按词法路径规范化解析 `../` 时出错。
- **方式 B（并列实体安装 / 项目级安装）**：
  - 不要只单独复制 `native-multi-agent/`；必须保证同级 `agents/` 和 `engine/` 可达。

> 本地引擎 `../engine/` 的架构、CLI 参数与可靠性契约见 `../engine/README.md`。`car` 账本仅严格约束经 CLI/实验运行器处理的受控调用，对 Zed 原生对话直接发起的模型调用仅为建议性约束。
