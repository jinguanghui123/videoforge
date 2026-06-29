# Paddle 接入指南（Sandbox → Live）

Paddle 作为 Merchant of Record（记录商户），替我们处理全球 VAT/GST、信用卡收款、
PayPal、税务合规等。对于没有美国公司主体的独立开发者，这是最快上线路径。

整个接入大约 30 分钟（不含 Paddle 审核时间，sandbox 即时可测）。

---

## Step 1 — 注册 Paddle 沙盒账号

1. 打开 https://sandbox-login.paddle.com/signup
2. 用真实邮箱注册（不需要公司），完成邮箱验证
3. 进 Sandbox Dashboard → 右上角能看见 "Sandbox" 标签，确认在测试环境

> Sandbox 完全独立于 Live：测试信用卡、假货币、webhook 都打到 sandbox 域名。
> 上线前不用做任何数据迁移，只要把 key 换成 live 的、把 `environment` 改成 `"live"`。

## Step 2 — 拿到 API Key + Webhook Secret

### API Key（用来创建交易/订阅）
1. Sandbox Dashboard → **Developer Tools → Authentication**
2. 点击 **New API Key**
3. 描述填 "mpt-backend"，复制 `key_xxxxx` 形式的字符串

### Webhook Secret（用来校验 Paddle 推过来的签名）
1. 同一页 → **Notifications / Events**（左侧菜单叫 "Events"）
2. 点击 **New Endpoint**，URL 暂时填你的生产域名，例如：
   `https://your-domain.com/api/v1/billing/webhook`
3. 创建后会得到一个 **Signing Key**，形如 `pdl_ntl_xxxxx`，复制下来
4. 本地开发时可以把 URL 填一个占位，签名校验只要 secret 对就行

## Step 3 — 创建商品（Product）和价格（Price）

Paddle 的概念层级：**Product → Price**。一个 Product 对应一个产品（例如"视频工厂 PRO"），
一个 Price 对应这个产品的某个币种+周期组合。

### 3.1 创建 2 个 Product
1. Dashboard → **Catalog → Products** → **New Product**
2. 创建两个 Product：
   - **Pro**：名字 "视频工厂 PRO"，tax_modifiers 用默认（让 Paddle 帮你算税）
   - **Team**：名字 "视频工厂 Team"

### 3.2 每个 Product 创建 2 个 Price（USD / 月付 + 年付）
对每个 Product，在 Prices 标签页 **Add Price**，Type 选 **Custom**（不是 Standard），
然后填：
- **Amount**: `29.00` USD（Pro 月付）
- **Billing interval**: `Month`
- **Billing cycle count**: `1`

创建完会得到一个 `pri_xxxxx` 格式的 Price ID。复制下来。

完整需要创建 4 个 Price：
| Price 用途 | Product | Amount | 周期 | 对应后端 PLAN_PRICES 键 |
|---|---|---|---|---|
| Pro 月付 | Pro | 29 USD | month | `pro_monthly.usd` |
| Pro 年付 | Pro | 290 USD | year | `pro_yearly.usd` |
| Team 月付 | Team | 99 USD | month | `team_monthly.usd` |
| Team 年付 | Team | 990 USD | year | `team_yearly.usd` |

> CNY 价格等你接入中国市场再做，先只配 USD。

## Step 4 — 把 Price ID 粘进后端

打开 `app/controllers/v1/billing.py`，找到 `PLAN_PRICES`，把 4 个 `pri_xxx_*` 替换成你刚才
从 Paddle 复制的真实 Price ID：

```python
PLAN_PRICES = {
    "pro_monthly":   {"usd": "pri_real_pro_monthly_id", "cny": "pri_xxx_pmo_cny"},
    "pro_yearly":    {"usd": "pri_real_pro_yearly_id",  "cny": "pri_xxx_pyr_cny"},
    "team_monthly":  {"usd": "pri_real_team_monthly_id","cny": "pri_xxx_tmo_cny"},
    "team_yearly":   {"usd": "pri_real_team_yearly_id", "cny": "pri_xxx_tyr_cny"},
}
```

只要 `usd` 字段是真实 ID、`cny` 字段还保留 `xxx` 占位，USD 结账就能跑通。
（CNY 路径目前不会被触发，因为 `currency = "usd"` 在代码里写死了。）

## Step 5 — 配置 config.toml

```toml
[paddle]
environment = "sandbox"                    # 上线时改成 "live"
api_key = "key_xxxxxx"                     # Step 2 拿到的 API key
webhook_secret = "pdl_ntl_xxxxx"           # Step 2 拿到的 webhook signing key
```

重启后端：`uv run python main.py`

## Step 6 — 端到端验证

### 6.1 测试 checkout 跳转
```bash
curl -X POST http://127.0.0.1:8080/api/v1/billing/checkout \
  -H "Content-Type: application/json" \
  -d '{"user_id":"u_test_001","plan":"pro_monthly"}'
```

期望返回：
```json
{"status":200,"data":{"checkout_url":"https://sandbox-checkout.paddle.com/...","transaction_id":"txn_...","plan":"pro_monthly"}}
```

把 `checkout_url` 在浏览器打开，应该看到 Paddle Sandbox 的结账页。

### 6.2 测试沙盒支付
Sandbox 提供的测试卡（不要用真实卡）：
- 卡号：`4242 4242 4242 4242`（成功）
- 卡号：`4000 0000 0000 0002`（Decline，用来测错误路径）
- 任意未来日期、任意 CVC、任意邮编

### 6.3 测试 webhook
- Paddle Dashboard → **Developer Tools → Events** → 找到你刚发的交易对应的 webhook 事件
- 点 "Resend" 让它再推一次到你的 webhook URL
- 后端日志应该看到：`Paddle webhook: subscription.created for user=u_test_001`
- 查询验证：`curl http://127.0.0.1:8080/api/v1/billing/subscription/u_test_001`，应返回 Pro tier

### 6.4 本地接收 webhook
Paddle 推送 webhook 需要公网可达的 HTTPS URL。本地开发推荐 **ngrok** 或 **cloudflared**：

```bash
# 用 cloudflared 暴露本地 8080
cloudflared tunnel --url http://127.0.0.1:8080
# 拿到形如 https://xxx.trycloudflare.com 的 URL
# 把它填回 Paddle Dashboard → Events → 你的 endpoint URL
```

---

## Step 7 — 上线到生产

Paddle 要求公司或个人完成 KYC（Know Your Customer）审核，预计 1-3 天：
1. Paddle Dashboard → **Settings → Company Information**，提交主体资料
2. 个人主体也可以接，但要提供身份证件 + 银行账户
3. KYC 通过后切到 Live 模式：
   - 注册 https://login.paddle.com（生产登录，不是 sandbox-login）
   - 重复 Step 2-3 拿到 live key 和 live price IDs
   - 把 `config.toml` 的 `environment` 改成 `"live"`，api_key/webhook_secret 换成 live 版本
   - **Price IDs 在 sandbox 和 live 是两套**，sandbox 的 `pri_xxx` 不能在 live 用，必须重新创建

---

## 代码结构（参考用，不用动）

| 文件 | 作用 |
|---|---|
| `app/controllers/v1/billing.py` | 全部 Paddle 接入逻辑，约 290 行 |
| `app/router.py` | 注册 billing router |
| `app/config/config.py` | 把 `config.toml` 的 `[paddle]` 段加载为 `config.paddle` |
| `config.toml` | 真实 key 在这里 |
| `storage/billing/subscriptions.json` | 自动生成，存匿名 user_id → 订阅 映射（单文件够用，规模化前不要换 DB） |

## 关键设计决策

- **匿名 user_id**：前端首次访问调 `POST /billing/user` 拿 `u_xxxx`，存 localStorage。后续所有
  billing 操作都带这个 ID。等接入真实账号系统后再把它换成真实 user_id 即可。
- **Paddle 作为 MoR**：这意味着 Paddle 是法律意义上的卖方，我们只是 Paddle 的"供应商"。
  好处：VAT/GST/税务合规全由 Paddle 处理，我们不用在欧盟注册 VAT。代价：Paddle 抽 5% + $0.50。
- **HMAC-SHA256 验签**：webhook 必须验签，否则任何人都能伪造 `subscription.activated` 事件
  把自己升级成 Team。代码在 `_verify_paddle_signature`。
- **原子文件写**：subscriptions.json 写入用 tmp + os.replace，避免写到一半崩溃留下损坏 JSON。
