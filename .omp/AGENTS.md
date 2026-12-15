# RegisterHub — omp 项目专属上下文

> 本文件由项目 `.omp/` 原生加载，优先级高于仓库根目录 `AGENTS.md`。下方内联导入两份主规范，保持唯一事实来源，勿在此复制或改写正文。

@../AGENTS.md

@../SETUP_FOR_AI.md

## omp 项目配置说明

- 配置边界：`.omp/config.yml` 只在仓库根目录启动的 omp 会话生效；模型与鉴权仍由宿主机全局 agent 目录管理，禁止把凭据、`config.json`、`.env`、`results/` 写入版本库。
- 项目专属技能：`registerhub-dev`（`.omp/skills/registerhub-dev/SKILL.md`）；宿主机用户级 skills 与 context files 均按默认规则一并加载，不做隔离。
- 工作目录：建议始终从仓库根目录启动 omp，确保项目配置、上下文与技能生效。
