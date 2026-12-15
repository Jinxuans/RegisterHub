---
name: registerhub-dev
description: RegisterHub 仓库开发、站点适配器编写、测试与离线靶场验收的专属工作流（协议优先、默认单并发、真实凭据落盘校验）
---

# RegisterHub 开发与验收工作流

## 适用场景

在 RegisterHub 仓库内实现或修复站点适配器、核心模块（`core/`）、Web 工作台（`web/`）或 AI Agent 能力时使用。

## 执行步骤

1. **读规范与现状**：以 `.omp/AGENTS.md` 内联的 `AGENTS.md`、`SETUP_FOR_AI.md` 为准；再读涉及的 `core/` 模块、`sites/_template.py` 与最近提交，不臆测接口。
2. **站点接入**：
   - 先读 `skills/site-onboarding.md` 与 `core/adapter.py`；
   - 探针/抓包临时脚本只放 `scratch/`（已 gitignore）；
   - 按「协议优先 ➔ 无头优先 ➔ 混合取票」选型，适配器写入 `sites/<name>.py`；
   - 用 `python main.py --run <site>` 单线程实跑 1 个号，独立校验 `results/accounts.txt` 中凭据形状，禁止 `"Active"` 之类假占位符。
3. **失败诊断**：按 `skills/failure-diagnosis.md` 四象限归因；先修根因再复测，不靠重试掩盖问题。
4. **验收**：
   - 窄改动：只跑覆盖改动的 `tests/test_*.py` 或对应 CLI 子命令；
   - 环境/发布级改动：运行 `pytest tests/` 与 `python main.py demo`（离线 Base64 靶场）；
   - Windows `.bat` / `.cmd` 必须是 CRLF 且包含 `chcp 65001 >nul`。
5. **收尾**：删除临时探针；确认工作区不含 `config.json`、`.env`、`results/` 等未跟踪敏感或运行产物；按 `AGENTS.md` 五段式高信号格式汇报。
