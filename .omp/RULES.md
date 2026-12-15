# RegisterHub 高压红线（常驻）

1. **沙盒边界**：只读写本仓库 `RegisterHub` 内文件；禁止读取宿主机其他本地目录或私有历史项目；`config.json`、`.env`、`results/`、`results/accounts.txt` 绝不进版本库，不在回复中回显完整 Key/密码。
2. **默认单并发**：用户未明确要求并发时，禁止 `-c N`、多线程/多进程批量；仅当单路连续成功 ≥ 3 个号且等信/等页耗时占比 > 50% 时，主动询问一次是否开启多通道并发，由用户拍板。
3. **三级选型**：纯协议优先 ➔ 无头浏览器次之 ➔ 遇 Turnstile/reCAPTCHA 才混合取票（浏览器只负责取票，提交/收信/提 Key 回纯协议）。
4. **浏览器纪律**：只清理自己创建的子进程或 Playwright page；禁止全局 `EnumWindows` / `SetForegroundWindow` / 按进程名通杀 `chrome.exe`；使用 `channel="chrome"` + `ignore_default_args=["--enable-automation"]` + `--disable-blink-features=AutomationControlled`；不硬编码 UA，不篡改 `plugins`/WebGL，webdriver 为布尔 `false`；高风控优先外部 CDP。
5. **假成功零容忍**：成功必须有独立二次校验（Cookie/URL/Key 形状、真实工作区而非 Waitlist/邀请码页）；不把 5 分钟一次性 Ticket 当持久凭据；空产出即失败；显式等待替代盲目 `sleep`。
6. **Windows 批处理**：所有 `.bat` / `.cmd` 强制 CRLF + `chcp 65001 >nul`。
7. **失败四象限归因**：收不到码=IP/域名软限流；提示已存在/不支持=账号硬错换新号；人机盾卡死=指纹/IP 不自洽；提 Key 失败=账号已建好，标产物待提取，不注销账号、不拉黑 IP。
8. **验收与汇报**：窄改动跑对应测试；环境/发布级改动运行 `pytest tests/` 与 `python main.py demo`；仅在探测结束/卡点/凭据落盘/用户询问时按五段式高信号格式汇报。
