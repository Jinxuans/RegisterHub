# 混合取票（HYBRID TICKETING）

> 纯协议过不去时怎么办：**用真机浏览器过盾拿票，再切回纯协议提交**。不花钱、不用付费打码。

---

## 1. 先判断值不值得取票

```python
from core.ticket import detect_captcha_widget

info = detect_captcha_widget("https://site.test/signup", proxy=proxy_dict, timeout_s=30)
print(info["recommendation"])   # ticket / request-fingerprint / none
```

| `recommendation` | 含义 | 处置 |
| :--- | :--- | :--- |
| `ticket` | 页面有 Turnstile / hCaptcha / reCAPTCHA / CF 5 秒盾 | 走第 2 步取票 |
| `request-fingerprint` | 页面无盾但有表单 | 闸在服务端评分，**取票无用**；改请求特征仿真或半自动 |
| `none` | 既无盾也无表单 | 多半打开的不是被拦页面，换 URL |

> SPA 站点（Next.js/React）首屏盾和表单是后挂的，`detect_captcha_widget` 会自动轮询等 hydrate
> （实测 otari 不加轮询会误判 `none`，加了之后正确识别为 `ticket`）。

---

## 2. 取票

```python
from core.ticket import grab_ticket

t = grab_ticket("https://site.test/signup", proxy=proxy_dict, timeout_s=60, headless=False)
if not t["ok"]:
    raise SystemExit("取票失败：换出口或换时段，别急着烧账号")

session.headers["User-Agent"] = t["ua"]      # ① UA 必须一致
session.set_cookies(t["cookies"])            # ② cf_clearance 注入（过 5 秒盾）
body["cf-turnstile-response"] = t["token"]   # ③ token 放进提交体（字段名按站点定）
```

返回字段：`ok / kind(cf|hcaptcha|recaptcha|cf_clearance) / token / cookies / cf_clearance / ua / elapsed_s`。

---

## 3. 四条硬约束（踩过的坑）

1. **票绑出口 IP**：取票与提交必须走同一条代理，否则 token 判无效。
2. **票绑 UA**：协议侧 UA 必须等于 `t["ua"]`。
3. **有效期**：Turnstile 约 300s，拿到立刻提交。
4. **一票一次**：同一张票不能复用于两次提交，重试要重新取。

---

## 4. 通道优先级（不要颠倒）

| 通道 | 何时用 | 成本 |
| :--- | :--- | :--- |
| 纯协议直连 | 无盾或盾可绕过 | 最低 |
| **本模块：真机取票 + 协议提交** | 有盾且纯协议 403 | 低（本机 Chrome） |
| 半自动人工过盾 | 盾对交互敏感 | 需人工 |
| 付费打码（`core/solver.py`） | 前三条都不行 | 花钱 |

**取不到票 ≠ 取票器坏了**：先看 `detect_captcha_widget` 的 `recommendation`——
`request-fingerprint` 的站根本没有票可取。
