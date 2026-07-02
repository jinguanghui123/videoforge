/**
 * VideoForge Mock Backend.
 *
 * Activated by loading this script BEFORE the Alpine app initializes.
 * The page should load it conditionally when URL contains ?mock=1.
 *
 * Strategy: monkey-patch window.fetch. All API calls return canned JSON
 * + a few simulated async states (video generation goes 0% → 100% over ~20s).
 * Mock state persists in localStorage so generated videos survive reload.
 *
 * Static media (mp4 / mp3 / thumbnails) uses public sample URLs so the
 * download button and audio preview actually work.
 */

(function () {
  if (window.__MOCK_ACTIVE__) return;
  window.__MOCK_ACTIVE__ = true;

  const originalFetch = window.fetch;

  // ---------- Persistent state ----------
  const LS_KEY = "mpt_mock_state_v1";
  const SAMPLE_VIDEOS = [
    "https://storage.googleapis.com/gtv-videos-bucket/sample/BigBuckBunny.mp4",
    "https://storage.googleapis.com/gtv-videos-bucket/sample/ElephantsDream.mp4",
    "https://storage.googleapis.com/gtv-videos-bucket/sample/ForBiggerBlazes.mp4",
    "https://storage.googleapis.com/gtv-videos-bucket/sample/ForBiggerEscapes.mp4",
    "https://storage.googleapis.com/gtv-videos-bucket/sample/ForBiggerFun.mp4",
    "https://storage.googleapis.com/gtv-videos-bucket/sample/ForBiggerJoyrides.mp4",
  ];
  const SAMPLE_AUDIO = [
    "https://storage.googleapis.com/gtv-videos-bucket/sample/BigBuckBunny.mp4",
    "https://storage.googleapis.com/gtv-videos-bucket/sample/ElephantsDream.mp4",
  ];

  function defaultState() {
    return {
      user_id: "u_mock_" + Math.random().toString(36).slice(2, 14),
      tasks: {},            // task_id -> task object
      taskProgress: {},     // task_id -> 0..100 (advances on each poll)
      storyboard: {},       // task_id -> { segments: [...], rewritten: "..." }
      history: [],
      bgmPlayedCount: 0,
      createdAt: Date.now(),
    };
  }

  function loadState() {
    try {
      const raw = localStorage.getItem(LS_KEY);
      if (raw) return Object.assign(defaultState(), JSON.parse(raw));
    } catch (e) {}
    return defaultState();
  }

  function saveState() {
    try { localStorage.setItem(LS_KEY, JSON.stringify(state)); } catch (e) {}
  }

  const state = loadState();
  saveState();

  // ---------- Helpers ----------
  function resp(data, status = 200) {
    return new Response(JSON.stringify({ status, data }), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  }

  function errResp(status, message) {
    return new Response(JSON.stringify({ status, message }), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  }

  function delay(ms) {
    return new Promise((r) => setTimeout(r, ms));
  }

  // Pick a sample video based on subject hash so it's stable per task
  function pickVideo(subject) {
    let h = 0;
    for (let i = 0; i < (subject || "").length; i++) h = (h * 31 + subject.charCodeAt(i)) | 0;
    return SAMPLE_VIDEOS[Math.abs(h) % SAMPLE_VIDEOS.length];
  }

  function thumbFor(taskId) {
    return `https://picsum.photos/seed/${taskId}/360/640`;
  }

  // Parse path + method out of the incoming URL
  function parseRequest(url, opts) {
    let u = String(url);
    // strip apiBase prefix (whatever it is)
    const m = u.match(/\/api\/v1\/.*$/);
    const path = m ? m[0] : u;
    const method = ((opts && opts.method) || "GET").toUpperCase();
    let body = null;
    if (opts && opts.body) {
      try { body = JSON.parse(opts.body); } catch (e) { body = opts.body; }
    }
    return { path, method, body };
  }

  // ---------- Mock handlers ----------
  async function handle(req) {
    const { path, method, body } = req;

    // ===== Billing =====
    if (path === "/api/v1/billing/user" && method === "POST") {
      return resp({ user_id: state.user_id, created_at: (state.createdAt / 1000) | 0 });
    }

    const subMatch = path.match(/^\/api\/v1\/billing\/subscription\/(.+)$/);
    if (subMatch && method === "GET") {
      // free tier by default in mock
      return resp({
        tier: "free",
        monthly_quota: 3,
        max_resolution: "720p",
        status: "active",
      });
    }

    if (path === "/api/v1/billing/checkout" && method === "POST") {
      // Mock checkout — redirect to a fake Paddle-like page
      const plan = body?.plan || "pro_monthly";
      const fakeUrl = `https://sandbox-checkout.paddle.com/mock/${plan}?user=${state.user_id}`;
      return resp({
        checkout_url: fakeUrl,
        transaction_id: "txn_mock_" + Math.random().toString(36).slice(2, 10),
        plan,
      });
    }

    if (path === "/api/v1/billing/webhook" && method === "POST") {
      return resp({ processed: true, event: "mock" });
    }

    // ===== BGM library =====
    if (path === "/api/v1/storyboard/bgm-library" && method === "GET") {
      return resp({
        items: [
          { id: "bgm_01", title: "阳光早晨",   category: "活力",   duration: 32, url: SAMPLE_AUDIO[0] },
          { id: "bgm_02", title: "城市黄昏",   category: "电影感", duration: 45, url: SAMPLE_AUDIO[1] },
          { id: "bgm_03", title: "深夜电台",   category: "氛围",   duration: 38, url: SAMPLE_AUDIO[0] },
          { id: "bgm_04", title: "周末计划",   category: "活力",   duration: 28, url: SAMPLE_AUDIO[1] },
          { id: "bgm_05", title: "海岸线",     category: "律动",   duration: 41, url: SAMPLE_AUDIO[0] },
          { id: "bgm_06", title: "雨夜思考",   category: "氛围",   duration: 52, url: SAMPLE_AUDIO[1] },
          { id: "bgm_07", title: "霓虹未来",   category: "电影感", duration: 35, url: SAMPLE_AUDIO[0] },
          { id: "bgm_08", title: "暖光咖啡馆", category: "轻柔",   duration: 47, url: SAMPLE_AUDIO[1] },
          { id: "bgm_09", title: "心跳节拍",   category: "律动",   duration: 30, url: SAMPLE_AUDIO[0] },
          { id: "bgm_10", title: "宁静的星空", category: "轻柔",   duration: 56, url: SAMPLE_AUDIO[1] },
        ],
      });
    }

    // ===== Storyboard: rewrite =====
    if (path === "/api/v1/storyboard/rewrite" && method === "POST") {
      const src = body?.text || "";
      const lines = src.split(/\n+/).filter(Boolean);
      const rewritten = lines.map((line, i) =>
        i === 0 ? `🔥 ${line}` : `→ ${line}`
      ).join("\n");
      await delay(800);
      return resp({ text: rewritten || "🔥 这是 mock 改写后的文案", original: src });
    }

    // ===== Storyboard: split =====
    if (path === "/api/v1/storyboard/split" && method === "POST") {
      const src = body?.text || body?.content || "这是一个示例文案";
      const sentences = src.split(/[。！？\n.!?]+/).filter(s => s.trim().length > 0);
      const segments = (sentences.length ? sentences : ["示例片段"]).map((s, i) => ({
        index: i,
        text: s.trim(),
        duration: 3 + Math.floor(Math.random() * 4),
        suggested_keyword: s.trim().slice(0, 8),
      }));
      await delay(600);
      return resp({ segments });
    }

    // ===== Storyboard: get segments =====
    const segMatch = path.match(/^\/api\/v1\/storyboard\/([^/]+)\/segments$/);
    if (segMatch && method === "GET") {
      const tid = segMatch[1];
      const sb = state.storyboard[tid] || { segments: [] };
      return resp({ task_id: tid, segments: sb.segments });
    }

    // ===== Storyboard: search materials =====
    if (path === "/api/v1/storyboard/search-materials" && method === "POST") {
      const q = body?.query || body?.keyword || "demo";
      const items = Array.from({ length: 8 }, (_, i) => ({
        id: `m_${i}`,
        type: "video",
        url: SAMPLE_VIDEOS[i % SAMPLE_VIDEOS.length],
        preview: `https://picsum.photos/seed/${encodeURIComponent(q)}_${i}/240/320`,
        width: 1080,
        height: 1920,
        duration: 5 + Math.floor(Math.random() * 10),
      }));
      await delay(700);
      return resp({ items, total: items.length });
    }

    // ===== Storyboard: history =====
    if (path.startsWith("/api/v1/storyboard/history") && method === "GET") {
      return resp({
        items: state.history.slice().reverse().slice(0, 50),
      });
    }

    // ===== Storyboard: stats =====
    if (path === "/api/v1/storyboard/stats" && method === "GET") {
      const today = state.history.filter(h => {
        const ageH = (Date.now() - (h.created_at * 1000)) / 3600000;
        return ageH < 24;
      }).length;
      return resp({
        total: state.history.length,
        today,
        avgDuration: state.history.length
          ? Math.round(state.history.reduce((s, h) => s + (h.duration || 0), 0) / state.history.length)
          : 0,
        storageUsedMb: state.history.length * 8,
      });
    }

    // ===== Storyboard: remix (quick regen) =====
    const remixMatch = path.match(/^\/api\/v1\/storyboard\/([^/]+)\/remix$/);
    if (remixMatch && method === "POST") {
      const sourceTid = remixMatch[1];
      const source = state.tasks[sourceTid];
      const newTid = "mock_" + Math.random().toString(36).slice(2, 12);
      const task = {
        task_id: newTid,
        state: -1,  // processing
        progress: 0,
        subject: (source?.subject || "remix") + " (重生成版)",
        created_at: Date.now() / 1000 | 0,
      };
      state.tasks[newTid] = task;
      state.taskProgress[newTid] = 0;
      saveState();
      return resp({ task_id: newTid, source_task_id: sourceTid });
    }

    // ===== Videos: create =====
    if (path === "/api/v1/videos" && method === "POST") {
      const subject = body?.subject || body?.video_subject || body?.title || "未命名视频";
      const tid = "mock_" + Math.random().toString(36).slice(2, 12);
      const task = {
        task_id: tid,
        state: -1,
        progress: 0,
        subject,
        created_at: Date.now() / 1000 | 0,
        duration: body?.video_duration || 30,
        resolution: body?.resolution || "1080p",
      };
      state.tasks[tid] = task;
      state.taskProgress[tid] = 0;
      saveState();
      return resp({ task_id: tid, state: -1 });
    }

    // ===== Tasks: poll status =====
    const taskMatch = path.match(/^\/api\/v1\/tasks\/(.+)$/);
    if (taskMatch && method === "GET") {
      const tid = taskMatch[1];
      const task = state.tasks[tid];
      if (!task) return errResp(404, "task not found");

      // Advance progress on each poll
      state.taskProgress[tid] = (state.taskProgress[tid] || 0) + 25 + Math.floor(Math.random() * 20);

      if (state.taskProgress[tid] >= 100) {
        // Finalize
        task.state = 4;  // success
        task.progress = 100;
        task.video_url = pickVideo(task.subject);
        task.thumbnail = thumbFor(tid);

        // Move to history if not already
        if (!state.history.find(h => h.task_id === tid)) {
          state.history.push({
            task_id: tid,
            subject: task.subject,
            state: 4,
            created_at: task.created_at,
            duration: task.duration,
            resolution: task.resolution,
            video_url: task.video_url,
            thumbnail: task.thumbnail,
          });
        }
      } else {
        task.state = -1;
        task.progress = state.taskProgress[tid];
      }
      saveState();
      return resp(task);
    }

    // ===== Tasks: specific storyboard final video / thumbnail =====
    const videoMatch = path.match(/^\/api\/v1\/storyboard\/([^/]+)\/(final|video|thumbnail)$/);
    if (videoMatch) {
      const tid = videoMatch[1];
      const kind = videoMatch[2];
      const task = state.tasks[tid];
      if (!task) return errResp(404, "task not found");
      if (kind === "thumbnail") {
        return resp({ url: thumbFor(tid) });
      }
      return resp({ url: task.video_url || pickVideo(task.subject) });
    }

    // ===== Unknown — return mock empty so frontend doesn't crash =====
    console.warn("[mock] unhandled API:", method, path);
    return resp(null, 200);
  }

  // ---------- Patch fetch ----------
  window.fetch = async function (url, opts) {
    const req = parseRequest(url, opts);
    // Only intercept /api/v1/ — let everything else (CDN, static) pass through
    if (!req.path.startsWith("/api/v1/")) {
      return originalFetch.call(this, url, opts);
    }
    // Simulate realistic latency
    await delay(200 + Math.random() * 400);
    try {
      const r = await handle(req);
      return r;
    } catch (e) {
      console.error("[mock] handler error:", e);
      return errResp(500, "mock handler error: " + e.message);
    }
  };

  console.info("%c[VideoForge Mock] Active",
    "color:#8b5cf6;font-weight:bold;font-size:13px");
  console.info("  user_id:", state.user_id);
  console.info("  history:", state.history.length, "videos");
  console.info("  To reset: localStorage.removeItem('" + LS_KEY + "') then reload");
})();
