# VideoForge 部署指南

**架构**（前后端分离部署）：

```
videoforge.vercel.app  ──HTTPS fetch──▶  videoforge-api.fly.dev
   (Vercel 静态前端)                       (Fly.io Docker 后端)
   免费 tiers                              免费 $5 额度/月
```

为什么不能放一起：视频生成任务跑 30 秒-几分钟，Vercel serverless 函数超时；需要 ffmpeg/ImageMagick 系统依赖；需要持久 storage/。

---

## Step 1 — 部署前端到 Vercel（5 分钟，免费，无需信用卡）

### 1.1 注册并连接 GitHub
1. 打开 https://vercel.com → Sign Up → **Continue with GitHub**
2. 授权 Vercel 访问你的 GitHub

### 1.2 导入仓库
1. Dashboard → **Add New... → Project**
2. 找到 `jinguanghui123/videoforge` → **Import**
3. **关键配置**：
   - Framework Preset: **Other**
   - Root Directory: 点 Edit，选 `web`
   - Build Command: 留空（纯静态，无需构建）
   - Output Directory: 留空（默认用 Root Directory）
4. **Deploy** → 等 30 秒
5. 拿到前端域名，形如 `videoforge-xxx.vercel.app`

### 1.3 后续每次 git push 自动重新部署

---

## Step 2 — 部署后端到 Fly.io（15 分钟，需信用卡但免费额度够用）

Fly.io 给新账号免费 $5 额度/月，本项目 RAM 512MB 实例 + 1GB volume 跑原型够用。

### 2.1 注册 + 装 CLI
1. https://fly.io → Sign up → 用 GitHub 登录
2. **要绑信用卡**（不会扣款，只是验证；免费额度内不收费）
3. 本地装 CLI：
   ```bash
   # macOS
   brew install flyctl
   # 或
   curl -L https://fly.io/install.sh | sh
   ```
4. `flyctl auth login` → 浏览器登录

### 2.2 创建 app + 持久 volume
```bash
cd MoneyPrinterTurbo

# 启动 launch 向导（不要立即 deploy，我们先改配置）
flyctl launch --no-deploy --dockerfile Dockerfile.api --name videoforge-api
# 选 region：靠近你目标用户的（美东 mia / 亚太 sin / 东京 nrt）

# 创建 1GB 持久 volume（存 storage/tasks 生成的视频）
flyctl volumes create videoforge_data --region <你选的 region> --size 1

# 配置环境变量（替换成你的真实 key）
flyctl secrets set \
  PADDLE_API_KEY="key_xxxxx" \
  PADDLE_WEBHOOK_SECRET="pdl_ntl_xxxxx" \
  CORS_ALLOWED_ORIGINS="https://videoforge-xxx.vercel.app" \
  MPT_APP_OPENAI_API_KEY="sk-xxxxx" \
  MPT_APP_PEXEL_API_KEY="xxxxx"
```

### 2.3 创建 fly.toml（如果 launch 没自动生成）
```toml
# fly.toml
app = "videoforge-api"
primary_region = "nrt"  # 改成你的 region

[build]
  dockerfile = "Dockerfile.api"

[http_service]
  internal_port = 8080
  force_https = true
  auto_stop_machines = true
  auto_start_machines = true
  min_machines_running = 0  # 空闲时关机省钱（首次启动慢 ~10s）

[[http_service.checks]]
  interval = "30s"
  timeout = "5s"
  grace_period = "10s"
  method = "GET"
  path = "/api/v1/billing/user"
  protocol = "http"

[[mounts]]
  source = "videoforge_data"
  destination = "/MoneyPrinterTurbo/storage"
```

### 2.4 Deploy
```bash
flyctl deploy
# 第一次构建 ~5 分钟（要装 ffmpeg + Python deps）
# 后续构建利用缓存 ~1 分钟

# 验证
curl https://videoforge-api.fly.dev/api/v1/billing/user -X POST
```

---

## Step 3 — 改前端 apiBase 指向真实后端

前端默认 `https://videoforge-api.fly.dev`，改成你实际的后端域名有两种方式：

### 方式 A：直接改代码（推荐生产）
编辑 `web/index.html`，找 `apiBase:` 那一行（约 line 1489），把兜底域名改成你的：
```js
apiBase: (typeof window !== 'undefined' && window.location.hostname === '127.0.0.1')
  ? 'http://127.0.0.1:8080'
  : (window.localStorage.getItem('mpt_api_base') || 'https://你的后端域名'),
```

### 方式 B：用户在浏览器 localStorage 自定义（适合 demo）
打开前端页面，F12 console：
```js
localStorage.setItem('mpt_api_base', 'https://videoforge-api.fly.dev');
location.reload();
```

---

## Step 4 — 配置 Paddle webhook URL

Paddle Dashboard → Developer Tools → Events → Edit endpoint：
- URL: `https://videoforge-api.fly.dev/api/v1/billing/webhook`

---

## 备选方案：Render.com（无需信用卡，但有休眠）

如果不想绑信用卡：

1. https://render.com → Sign up with GitHub
2. New → **Web Service** → 连接 videoforge repo
3. 配置：
   - Name: `videoforge-api`
   - Region: 选最近的
   - Runtime: **Docker**
   - Dockerfile Path: `Dockerfile.api`
   - Instance Type: **Free**（512MB RAM，15 分钟无请求会休眠）
4. Environment 标签页加：
   - `PADDLE_API_KEY`、`PADDLE_WEBHOOK_SECRET`、`CORS_ALLOWED_ORIGINS` 等
5. Create Web Service

**注意**：Render 免费版没有持久磁盘，每次重启 storage/ 会清空（用户已生成的视频丢失）。原型测试可接受，正式上线必须升级到付费 tier 或换 Fly.io。

---

## 备选方案：本地 Mac + cloudflared tunnel（完全免费，给少数人 demo 用）

不部署后端，直接把你的 Mac 当后端：

```bash
# 1. 启动后端（你已经在跑）
# uv run python main.py

# 2. 装 cloudflared
brew install cloudflared

# 3. 暴露 :8080
cloudflared tunnel --url http://127.0.0.1:8080
# 拿到 https://xxx-yyy.trycloudflare.com

# 4. 前端 localStorage 设这个 URL
localStorage.setItem('mpt_api_base', 'https://xxx-yyy.trycloudflare.com');
```

缺点：Mac 关机/睡眠 = 服务挂；URL 每次重启都变；不适合分享给很多人同时测试。

---

## 部署后 checklist

- [ ] 前端能打开（Vercel 域名 https）
- [ ] 浏览器 F12 Network 看请求，没有 CORS 报错
- [ ] 点击"升级套餐"→ 看到 Paddle 真实结账页（如果 Paddle key 已配置）
- [ ] 提交一个测试视频生成任务，能在 storage/tasks/ 看到文件
- [ ] Paddle webhook 测试通过（Dashboard 手动 resend 一个事件）

---

## 常见问题

**Q: 部署后视频生成失败，日志报 ffmpeg not found？**
A: Dockerfile.api 已经装了 ffmpeg。如果用其他平台没装，补一行 `apt-get install -y ffmpeg imagemagick`。

**Q: 前端能打开但所有 API 都 401 / CORS 报错？**
A: `CORS_ALLOWED_ORIGINS` 环境变量没设或设错。要设成前端的完整域名（含 https://），多个用逗号分隔。

**Q: 部署后视频生成卡住 60 秒后失败？**
A: PaaS 平台 HTTP 请求超时。但本项目 API 是异步的（POST /videos 立即返回 task_id，前端轮询状态），不应该卡。如果卡，看后端日志。

**Q: Paddle webhook 收不到？**
A: Paddle Dashboard → Events → 看推送日志，会显示 HTTP 状态码。常见是 URL 填错或后端没起来。
