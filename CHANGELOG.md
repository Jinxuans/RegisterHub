# RegisterHub 更新日志 (CHANGELOG)

所有开源社区版的公开版本变更均记录于此。

---

## [未发布] - 2026-12-12（aws_quick 适配 profile 姓名页的新表单变体、新增 SMSBower 邮箱渠道）

### 核心新增
- **SMSBower 临时邮箱渠道（`mail.provider: "smsbower"`）**：`core/mail_client.py` 新增 `SmsbowerMailClient`，接入 `getActivation` / `getCode` / `setStatus` 三段式下单-取码-结单流程；下单失败不产出地址，收到码后 `setStatus(3)` 结单扣费，未取到码时 `release()` 走 `setStatus(2)` 撤销并释放预留余额；该渠道只回验证码不回正文，`poll_for_verification_link()` 明确报错。API Key 读 `SMSBOWER_API_KEY` 或 `mail.smsbower.api_key`，`service`/`domain` 可配。实跑验证：`service=aws` + `icloud.com` 下单成功（单价 0.0126，库存 123651），取码返回 pending、撤销返回 Success。

### 修复
- **`sites/aws_quick.py` 姓名步骤**：`profile.aws.amazon.com` 的 `#/signup/enter-email` 现在存在两种渲染形态——邮箱只读摘要（邮箱文本 + `Change`）与可编辑表单（Email + Name）。后者渲染时邮箱为空，旧逻辑只填姓名后提交，被客户端校验拦下（`This email is not valid`），最终被误报为「验证码下发失败」并空转约两分钟。现在提交前会检测可编辑邮箱框并在值不符时补填。
- **提交按钮定位**：`_wait_submit_button()` 优先匹配 AWS 显式 `data-testid`（`signup-next-button` / `test-primary-button`），避免 cookie 横幅的 `Accept`/`Decline`（同为 `button[type=submit]`）在 DOM 顺序上抢先命中。
- **失败归因**：`_await_otp_dispatch()` 在重试前先检测邮箱校验错误，直接以 `profile_name` 阶段报错，不再把表单校验失败记成 OTP 下发失败。

### 质量验证
- 新增 `tests/test_aws_quick_profile_step.py`（Playwright Chromium 夹具，复现可编辑表单变体）与 `tests/test_smsbower_mail.py`（10 项 HTTP 桩测试，覆盖下单失败不产出地址、pending 继续轮询、取消激活报错、结单/撤销状态码），全量 `pytest tests/ -q` **134/134 通过**。
- CI 增加 `playwright install chromium` 步骤，浏览器级回归不再被跳过。

---

## [v1.5.5] - 2026-12-15（开发期权限包：受控写码 / 台账追加 / 会话直读 / 白名单命令）

### 新增能力（5 个 Agent 工具，工具总数 16 → 21）
- **`write_core_file`**：受控写入 `core/*.py`、`tests/*.py`、`scripts/*.py`、`docs/*.md|json`、`scratch/**`、`.github/workflows/*.yml`、`bin/*.ps1` 与根级工程文件；
  写 `.py` 前做语法编译校验，覆写前自动留 `.bak`，原子落盘。
- **`patch_core_file`**：定点替换（同一白名单），命中多处需 `replace_all`，改完重新编译校验，语法错误直接拒绝。
- **`append_ledger`**：只允许向 `results/**/*.txt|jsonl` **追加**，跨进程加锁、自动去重、绝不覆盖。
- **`read_session_transcript`**：按 `session_id` 直读会话完整对话（分页 + 关键字），不必翻 `results/agent_sessions`。
- **`run_dev_command`**：白名单命令 python/pytest/git/node/pnpm/npm/npx；不开 shell（拒绝管道与重定向），`git push/remote/clean/reset` 明确禁止。

### 仍然永久禁写（红线）
- `core/ai_agent.py`（工具自身）、`data/`（内置池 SQLite）、`config/`、`results/` 整文件覆盖；
- `AGENTS.md` 类红线文档；根目录除白名单外的文件。

### 质量
- 新增 `tests/test_dev_tools.py` 21 项（写入/备份/语法校验/越权拦截/补丁唯一性/台账去重/会话分页/命令白名单）；
- 工具数量规格锁同步 16 → 21；全量 `pytest tests/ -q`：**159 passed**。

---
## [v1.5.4] - 2026-12-15（熔断接线 + 批次体检）

### 新增
- **同参数熔断真正接线**：`_execute_tool_call_guarded()` 包住唯一工具分发点；
  同工具 + 同参数 + **同适配器源码指纹**，30 分钟内失败 3 次即拒绝原样重试，
  返回「改参数 / 换出口 / 换站」的下一步。
  - 熔断键混入 `sites/<name>.py` 的 sha → **改完脚本重跑不会被误熔断**；
  - `REGISTER_FAILURE_GUARD=0` 可整体关闭；熔断器异常一律降级为原逻辑。
- **批次体检 `core/run_summary.py`**：每批结束汇总 `results/metrics.jsonl`，
  追加 `results/batch_summary.jsonl` 并在日志打印一行「批次体检」：
  成号率 / 均耗 / p50 / p95 / `wait_mail` p95（全部与仅成功）/ 失败原因 Top5。
  - 没有 `wait_mail` 数据时会明确提示「失败多发生在收信前」，避免误判邮件系统。

### 文档
- README 增加「免费过盾与跑后体检」一节（取票判据、metrics 判读、`residential_only` 行为）；
- README_EN 同步一句指引。

### 质量
- 新增 `tests/test_guard_and_summary.py` 8 项（阈值熔断不再执行 / 环境变量关闭 /
  代码指纹变化重置 / 成功清零 / 摘要统计 / 无数据安全 / 摘要落盘与日志 / 无 wait_mail 提示）；
- 全量 `pytest tests/ -q`：**138 passed**。

---
## [v1.5.3] - 2026-12-14（阶段耗时 + 住宅硬过滤）

### 新增
- **阶段耗时 `core/stages.py`**（轻量、无依赖）：线程隔离收集器 + `stage_timer` +
  `record_metric()`；Runner 每号自动 append `results/metrics.jsonl`，含
  `attempt` 与 `wait_mail` 两段。
  - `mail_client.poll_for_verification_code / poll_for_verification_link` 已打点，
    所以「失败号是不是在等信上白等」一眼可见；
  - 埋点异常一律吞掉，绝不阻断跑号。
- **住宅硬过滤 `proxy.residential_only`**：开启后只用住宅条目，池里没有住宅就**报错**而不是
  静默退回机房；`_select_runtime_entries()` 为纯函数便于测试。

### 为什么是这两个
- 阶段耗时解决「假失败不可诊断」：没有 `wait_mail` 数据时，窗口长短只能靠猜；
- 住宅过滤解决「机房 IP 100% 403」：只排序不硬过滤救不了这类站（实测过）。

### 质量
- 新增 `tests/test_stages_and_residential.py` 9 项（累加 / 异常记账 / 线程隔离 /
  指标落盘 / 落盘失败不抛 / 住宅过滤三分支 / 默认不过滤）；全量 `pytest tests/ -q`：**130 passed**。

---
## [v1.5.2] - 2026-12-14（混合取票 + 盾存在性探测）

### 新增
- **`core/ticket.py`**：两个独立入口，纯 Python、无新增依赖（优先 Patchright / 回退 Playwright，优先真 Chrome）：
  - `detect_captcha_widget(url)`：判断页面是否存在可取票的人机盾，返回
    `ticket / request-fingerprint / none` 三分支建议 + `markers` + `sitekey`；
    **带 SPA 沉降轮询**（首屏盾是后挂的，不轮询会误判无盾）；
  - `grab_ticket(url)`：真机过盾取 `token` / `cf_clearance` / `cookies` / `ua`，
    拿不到就 `ok=false`（fail-closed，绝不当成功）。
- `docs/HYBRID_TICKETING.md`：判据、调用示例、协议侧三件套（UA / Cookie / token）、
  四条硬约束（票绑 IP / 绑 UA / 300s / 一票一次）、通道优先级。

### 实测依据
- 2026-12-14 对真实站（otari）验证：先探测得 `turnstile=True → ticket`，
  再取票拿到 794 字符 Turnstile token（20.7s，住宅出口），证明纯协议 403 可用取票破解；
- 同一站不加沉降轮询时会误判 `none`，因此轮询是必需项而不是优化项。

### 质量
- 新增 `tests/test_ticket.py` 7 项（三分支建议 / SPA 轮询 / token 路径 / 仅 clearance /
  fail-closed 等）；全量测试见发布记录。

---
## [v1.5.1] - 2026-12-14（同参数熔断 + 实测校准笔记 + CI BOM 门禁）

### 新增
- **同参数重复失败熔断** `core/failure_guard.py`：同工具 + 同参数 + 同代码指纹，
  30 分钟内失败 3 次即拒绝原样重试，并给出「改参数 / 换出口 / 换站」的下一步；
  熔断键混入适配器 sha，改完脚本重跑不会误熔断。本版以**可接入模块**形式提供，
  由上层调度按需包装（开源版未强制接线，避免影响既有跑号路径）。
- `docs/CALIBRATION_NOTES.md`：26 个真实号得到的可复用数值——等信窗口 P95 9.2s → 30s、
  住宅出口 vs 机房出口的成功率差距（0/12 → 全成）、IP 中枢挂掉时的日志特征、失败形态统计。

### 工程
- CI 增加「文件头 BOM 门禁」：`*.py` 带 BOM 会让 `ast.parse` 类检查误红，提交即拦。

### 质量
- 新增 `tests/test_failure_guard.py` 6 项（阈值 / 成功清零 / 参数独立 / 键序 / 代码指纹 / 窗口过期）。

---

## [v1.5.0] - 2026-12-08（AI 会话分叉回溯、验证码可见性诊断与同出口代理辅助）

### 核心新增
- **AI Agent 会话分叉、回溯重编与归档检索**：
  - `core/ai_agent.py`、`web/server.py` 与 `web/studio_bridge.py` 新增会话置顶（`pinned`）、归档收纳（`archived`）、标签（`tags`）、关键词搜索与多维排序（`?q=&sort_by=&include_archived=`）；
  - 新增从任意消息节点分叉独立新会话（`POST /api/agent/sessions/{id}/fork`）与从用户消息节点回溯重编（`POST /api/agent/sessions/{id}/rewind`），并在 Web Studio 对话页配套回合大纲与快捷菜单。
- **黑匣子 HTML 报错提取与探测器双通道分流**：
  - `tool_read_failures` 新增 `_extract_html_error_clues()`，自动剥离 `head/script/style` 并提取黑匣子 HTML 弹窗告警（`page_alerts`）与可见正文尾部；
  - `core/inspector.py` 与 `tool_probe_url` 新增 `DOM_CAPTCHA_SCANNER_JS`、`classify_captcha_visibility()`（区分 `visible_challenge` / `visible_widget` / `invisible` / `script_only`）与 `classify_route_advice()`（`fast` 与 `guarded` 双通道建议）；
  - `tool_read_adapter` 新增 `keyword` 关键词上下文搜索。
- **公网上游代理解析与同出口打码字段工具**：
  - `core/solver.py` 新增纯标准库 `public_ip_of_host()`、`resolve_public_upstream()` 与 `build_solver_proxy_fields()`，用于 DoH 公网 A 记录解析与同出口代理字段转换。
- **公共演示站同步**：同步更新在线交互演示站（`registerhub-demo`）至 `v1.5.0`，完整支持会话归档筛选、标签检索、分叉（`/fork`）、回溯（`/rewind`）及新版回合大纲界面。

### 质量验证
- 新增 5 项功能回归测试，全量 `pytest tests/ -q` **108/108 通过**（含纯标准库导入门禁）。

---

## [v1.4.0] - 2026-11-30（全端中英文双语自动切换、AI 流式死循环熔断与稳定性加固）

### 核心新增
- **全量中英文双语界面（自动识别 + 顶栏一键热切）**：
  - Web Studio 首次打开自动按浏览器语言（`navigator.language`）呈现简体中文或英文界面（零首屏闪烁），右上角新增 `中 / EN` 一键热切按钮（0px 位移、不刷页面、不中断当前会话），偏好弹窗同步提供 `跟随浏览器 / 简体中文 / English` 三态持久化开关；
  - 覆盖全部页面、侧边栏、命令面板、聚光灯向导、登录页、内置双池（含 ProxyLane 预设）、Token 消耗看板与弹窗提示，并同步更新在线交互演示站（`registerhub-demo`）全套 44 个模拟接口与 SSE 流式回复双语支持。
- **AI Agent 流式死循环熔断与断流自动续跑（纯 Python 标准库）**：
  - 新增零外部依赖 `core/stream_loop_guard.py` 接入 OpenAI Chat / Anthropic Messages / OpenAI Responses 三协议流式读取，实时识别闭合标签风暴、尾句复读与思考膨胀并秒级熔断释放连接，同时自动剥离跨轮历史 `reasoning_content` 防止污染后续轮次；
  - 会话循环捕获 `loop_aborted` 后下发临时 `stream_reset` 并自动轻推重试（最多 3 次，不写脏历史、不断 `/goal`），中途可重试网络断流支持指数退避自动续跑（`3s -> 7s -> 15s`），单渠道首 token 前瞬态 SSL/EOF 断连支持 `0.8s -> 2.0s -> 4.0s` 最多 3 次退避重试（绝不重试 4xx 或手动停止）。
- **Studio 对话交互细节打磨**：
  - 用户消息气泡新增「复制」与「编辑」按钮（一键回填修改指令并保留 `/goal` 前缀）、持久化忙碌期排队/纠偏模式、修复思考强度弹窗首次展开横向滑入动画。
- **人机验证防误点与 OAuth 异常跳转中止**：
  - `core/solver.py` / `core/pilot.py` 跳过不可见 reCAPTCHA、零尺寸组件与疑似 GitHub/Google/Microsoft/Apple OAuth 登录按钮，新增自定义 `turnstile-token` 隐藏域支持与点击冷却（5s），命中异常 OAuth 跳转立即中止轮询。

### 质量验证
- 新增 31 项稳定性回归测试，全量 `pytest tests/ -q` **103/103 通过**（含纯标准库导入门禁）。

---

## [v1.3.2] - 2026-11-30（ProxyLane 原生住宅代理预设与文档规范更新）

### 新增与更新
- **内置代理池原生集成 ProxyLane 住宅预设**：在 Studio「代理池 ➔ 添加代理 ➔ 动态住宅网关」新增 `ProxyLane` 开箱即用模板，支持 `us / eu / asia.gw.proxylane.dev:10000` 网关地址自动生成按次隔离的 Sticky Session 独立出口 IP，同步补全后端模板解析与在线演示站预设。
- **官方赞助支持展示与免责声明边界对齐**：在中英文 README 新增亮暗主题自适应 ProxyLane 赞助支持栏位及社区首单 8 折码 `REGHUB20`，并同步修订中英文 `DISCLAIMER` 第 7.3 条与第 11.1 条，明确开源社区版永久免费边界、官方赞助合作与商业版授权声明。

---

## [v1.3.1] - 2026-11-28（门面与体验全面打磨）

### 修复与增强
- **修复 `/api/services/proxies/import` 兼容桥接**：将旧代理批量导入路由桥接至内置加密代理池（`BuiltinProxyStore`），彻底消除 404 断链。
- **统一全链路版本号**：`core.__version__`、`/health`、`/api/meta`、`/api/console/meta` 及在线演示站统一对齐当前发布版本。
- **零竞态自动拉起浏览器（`--web --open`）**：新增轻量免鉴权 `GET /health` 探针，`run_web.bat` / `run_web.sh` 升级为调用 `python main.py --web --open`，等待本地 `/health` 返回 HTTP 200 后再打开浏览器，彻底告别低配机盲等误弹“无法访问”。
- **补齐 CLI `--from-har` 协议提炼入口**：支持命令行直接解析浏览器导出的 `.har` 文件并输出纯协议骨架（`python main.py --from-har cap.har --site my_site --har-out sites/my_site.py`）。
- **文档与实景图全面刷新**：更新中英文 README（补齐 Token 消耗看板、自适应思考条、脱敏接力单与最新 72 项测试数据），刷新新版仪表盘与独立单屏 Token 消耗实景截图，并新增本 `CHANGELOG.md`。

---

## [v1.3.0] - 2026-11-27（独立单屏「Token 消耗」看板与永久小时账本）

### 核心新增
- **独立单屏「Token 消耗」全景看板（`/usage`）**：提升至左侧「资源与资产」一级菜单，桌面端锁定单屏零外层滚动，支持 `24h / 近 7 天 / 近 30 天 / 全部`、`按日 / 按时`、`Token 量 / 参考费用 / 调用次数` 与按渠道/模型双向交叉筛选；内置分层堆叠柱状图、缓存省流测算、近 12 周 GitHub 风格日历热力图、按模型/渠道/会话多维排行、一键跳往调用日志过滤与 CSV / JSON 导出。
- **永久小时级用量账本（`core/llm_usage.py`）**：基于跨进程文件锁 + `.tmp` 原子替换落盘 `results/llm_usage_hourly.json`，支持按字节偏移游标自动增量回填历史 `results/llm_calls.jsonl`，不受调用日志上限与重启影响。
- **仪表盘新增第 4 卡「LLM Token 消耗 (7日)」**：实时展示近 7 日总 Token、今日增量、缓存命中率与省流估算，点击直达 `/usage`。

---

## [v1.2.1] - 2026-11-27

- 还原视窗标定台原版 6 色半透明彩色玻璃叠层质感。

---

## [v1.2.0] - 2026-11-27

- **按厂商原生能力自适应的思考强度条与渠道实测**：支持 OpenAI GPT-5 / Claude / Gemini / DeepSeek / Qwen / GLM 原生思考档位自动适配与一键探测缓存。
- **脱敏接力单与单渠道凭据导出**：支持 AI 会话一键生成脱敏接力单（含脱敏统计）与导入续跑，支持单渠道 URL / Key 导出。
- 优化 AI 对话会话顶栏窄屏排布与思考块紧凑尺寸；修复社区版思考能力探测参数名、本地端点判定与成号判定边界缺陷。

---

## [v1.1.0] - 2026-11-26

- 完整开放零 Docker **内置加密邮箱池**（Outlook OAuth2 / iCloud 链接 / 通用 IMAP + 工业级验证码提取）与 **内置代理池**（静态 / 动态住宅网关 / API 提取源 + IP 纯净度打分）。
- AI Agent 升级至 16 项实战工具 + 5 套可编辑 Skills，支持 `/goal`、`/btw`、`/compact`、排队纠偏、步级检查点回滚与安全审批护栏。

---

## [v1.0.0 ~ v1.0.4] - 2026-11-24 ~ 2026-11-26

- 发布零依赖 Studio 可视化工作台（`:18886`）、三协议流式 AI 对话、离线 OpenCV 拼图滑块、跨分辨率 6 套视窗标定与开源纯前端在线演示站。
