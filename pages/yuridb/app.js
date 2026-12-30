/* YuriDB AstrBot Plugin Page Frontend (Zero dependencies) */
const PLUGIN_PREFIX = "/api/plug/astrbot_plugin_yuridb/";

function getBridge() {
  return window.AstrBotPluginPage || window.AstrBotPluginView || null;
}

function unwrap(resp) {
  if (resp && typeof resp === "object" && "data" in resp) {
    return resp.data;
  }
  return resp;
}

const API = {
  async get(endpoint) {
    const bridge = getBridge();
    if (bridge && typeof bridge.apiGet === "function") {
      return unwrap(await bridge.apiGet(endpoint));
    }
    const r = await fetch(PLUGIN_PREFIX + endpoint);
    const j = await r.json();
    if (!r.ok) throw new Error(j.message || r.statusText);
    return unwrap(j);
  },
  async post(endpoint, data = {}) {
    const bridge = getBridge();
    if (bridge && typeof bridge.apiPost === "function") {
      return unwrap(await bridge.apiPost(endpoint, data));
    }
    const r = await fetch(PLUGIN_PREFIX + endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
    });
    const j = await r.json();
    if (!r.ok) throw new Error(j.message || r.statusText);
    return unwrap(j);
  },
};

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(window.__toastTimer);
  window.__toastTimer = setTimeout(() => el.classList.remove("show"), 2800);
}

const content = document.getElementById("content");
document.querySelectorAll(".nav-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

async function switchTab(tab) {
  document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  content.innerHTML = `<div class="muted">加载中...</div>`;
  try {
    const fn = {
      overview: renderOverview,
      search: renderSearch,
      aliases: renderAliases,
      access: renderAccess,
      custom: renderCustom,
      settings: renderSettings,
    }[tab] || renderOverview;
    await fn();
  } catch (err) {
    content.innerHTML = `<div class="card"><b>加载失败：</b>${esc(err.message)}</div>`;
  }
}

async function renderOverview() {
  const st = await API.get("status");
  const c = st.db?.counts || {};
  const yp = st.yuripond || {};
  const ypc = yp.counts || {};
  const vec = st.vector || {};
  const emb = st.embedding_provider || {};
  const media = st.db?.by_media_type || {};

  content.innerHTML = `
    <div class="h1">📊 数据库与百合池排雷库总览</div>
    <div class="grid">
      <div class="card"><div class="stat-label">YuriDB 主库</div><div class="stat-val">${st.db_ready ? "✅ 就绪" : "❌ 未就绪"}</div><div class="muted">${c.keep_works ?? 0} 作品 · ${st.db?.file_size_mb ?? "-"} MB</div></div>
      <div class="card"><div class="stat-label">🪷 百合池排雷库 (YuriPond)</div><div class="stat-val">${yp.ready ? `✅ ${ypc.games ?? 0} 部` : "⚠️ 未同步"}</div><div class="muted">${yp.ready ? `全女 ${ypc.all_female} · 官中 ${ypc.has_chinese} · 国产 ${ypc.domestic} (${yp.file_size_mb} MB)` : "点击下方按钮 1 秒同步"}</div></div>
      <div class="card"><div class="stat-label">角色 / CV 档案</div><div class="stat-val">${(c.characters ?? 0) + (ypc.unique_characters ?? 0)}</div><div class="muted">主库 ${c.characters ?? 0} · 百合池 ${ypc.unique_characters ?? 0} 角色 / ${ypc.unique_cvs ?? 0} CV</div></div>
      <div class="card"><div class="stat-label">简称与群控</div><div class="stat-val">${st.aliases_count} 简称</div><div class="muted">补录 ${st.custom_works_count} 条 · 白名单模式：${esc(st.access?.mode || "all")}</div></div>
    </div>
    <div class="card">
      <div class="row" style="justify-content:space-between">
        <div>
          <b>🪷 YuriPond 百合池人工精标排雷库（29 维度）：</b>${yp.ready ? `版本 <code>${esc(yp.source || "-")}</code> · 同步于 ${esc(yp.synced_at || "-")}` : "尚未同步"}<br>
          <span class="muted">向量索引：${vec.ready ? `${vec.count}×${vec.dim} (${vec.file_size_mb} MB)` : "未加载"} · 嵌入模型：${esc(emb.id || "无")}</span>
        </div>
        <div class="row">
          <button class="btn btn-primary" id="btn-sync-yp">🪷 一键同步百合池官网</button>
          <button class="btn" id="btn-reload">🔄 热重载</button>
        </div>
      </div>
      <div style="margin-top:10px">
        ${Object.entries(media).map(([k, v]) => `<span class="badge">${esc(k)}: ${v}</span>`).join("")}
      </div>
    </div>
    <div class="card">
      <b>📤 网页上传更新（支持 yuridb.sqlite.gz / yuridb.sqlite / yuripond.sqlite / embeddings_fp16.npy）</b>
      <div class="row" style="margin-top:10px">
        <input type="file" id="upload-file" accept=".sqlite,.gz,.npy,.json">
        <button class="btn btn-primary" id="btn-upload">上传并热重载</button>
      </div>
      <div class="muted" id="upload-msg">百合池支持上方一键在线同步；主库建议上传 gzip 压缩后的 yuridb.sqlite.gz（约 10 MB）。</div>
    </div>
  `;

  document.getElementById("btn-sync-yp").onclick = async () => {
    const btn = document.getElementById("btn-sync-yp");
    btn.disabled = true;
    btn.textContent = "⏳ 同步中...";
    try {
      const r = await API.post("sync-yuripond");
      toast(`✅ ${r.message} (${r.stats?.elapsed_ms ?? 0} ms)`);
      renderOverview();
    } catch (e) {
      toast(`同步失败：${e.message}`);
      btn.disabled = false;
      btn.textContent = "🪷 一键同步百合池官网";
    }
  };

  document.getElementById("btn-reload").onclick = async () => {
    const r = await API.post("reload");
    toast(`DB: ${r.db_message} | 百合池: ${r.yuripond_message}`);
    renderOverview();
  };

  document.getElementById("btn-upload").onclick = async () => {
    const inp = document.getElementById("upload-file");
    const file = inp.files?.[0];
    if (!file) return toast("请先选择文件");
    const msgEl = document.getElementById("upload-msg");
    msgEl.textContent = `正在读取并上传 ${file.name} (${(file.size / 1048576).toFixed(2)} MB)...`;
    const buf = await file.arrayBuffer();
    let bin = "";
    const bytes = new Uint8Array(buf);
    for (let i = 0; i < bytes.length; i += 0x8000) {
      bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
    }
    const r = await API.post("upload-db", { filename: file.name, content_base64: btoa(bin) });
    msgEl.textContent = `✅ ${r.message}`;
    toast("上传并热重载成功");
    renderOverview();
  };
}

async function renderSearch() {
  content.innerHTML = `
    <div class="h1">🔍 检索、百合池精标排雷与调试台</div>
    <div class="card">
      <div class="row">
        <select id="s-mode">
          <option value="yuripond">🪷 百合池精标排雷 (YuriPond 29维)</option>
          <option value="works">📚 YuriDB 跨媒介多维筛选</option>
          <option value="detail">📖 单作品详情(含简称+排雷卡)</option>
          <option value="characters">👤 角色 / CV / 生日</option>
          <option value="fuzzy">🧪 本地向量模糊寻作(手动调试)</option>
        </select>
        <input id="s-query" placeholder="输入作品名/简称/角色/CV/关键词" style="flex:1;min-width:220px">
        <select id="s-media">
          <option value="">全部媒介</option>
          <option value="anime">动画</option>
          <option value="manga">漫画</option>
          <option value="vn">视觉小说/Gal</option>
          <option value="light_novel">轻小说</option>
          <option value="game">游戏</option>
        </select>
      </div>
      <div class="row" id="yp-opts">
        <label><input type="checkbox" id="yp-fem"> 仅全女</label>
        <label><input type="checkbox" id="yp-cn"> 仅官中</label>
        <label><input type="checkbox" id="yp-dom"> 仅国产</label>
        <label><input type="checkbox" id="yp-free"> 仅免费</label>
        <label><input type="checkbox" id="yp-noctr" checked> 排除争议设定</label>
        <label><input type="checkbox" id="yp-noai" checked> 排除AI绘画/配音</label>
        <select id="yp-nat">
          <option value="">百合性质(不限)</option>
          <option value="爱情">真百(爱情)</option>
          <option value="情感羁绊">轻百(情感羁绊)</option>
          <option value="友情类互动">友情类互动</option>
        </select>
      </div>
      <div class="row">
        <input id="s-tags" placeholder="包含标签(逗号分隔，如 校园,悬疑)" style="flex:1">
        <input id="s-excl" placeholder="排雷标签(逗号分隔，如 BE,NTR,后宫,扶她)" style="flex:1">
        <input id="s-year" type="number" placeholder="年份>=" style="width:100px">
        <input id="s-score" type="number" step="0.1" placeholder="评分>=" style="width:90px">
        <button class="btn btn-primary" id="btn-run-search">检索</button>
      </div>
    </div>
    <div id="search-out"></div>
  `;

  const modeSel = document.getElementById("s-mode");
  const ypOpts = document.getElementById("yp-opts");
  const toggleYp = () => { ypOpts.style.display = modeSel.value === "yuripond" ? "flex" : "none"; };
  modeSel.onchange = toggleYp;
  toggleYp();

  document.getElementById("btn-run-search").onclick = async () => {
    const splitCsv = (v) => v.split(/[,，、\s]+/).map((x) => x.trim()).filter(Boolean);
    const mode = modeSel.value;
    const payload = {
      mode,
      query: document.getElementById("s-query").value.trim(),
      media_type: document.getElementById("s-media").value || null,
      tags: splitCsv(document.getElementById("s-tags").value),
      exclude_tags: splitCsv(document.getElementById("s-excl").value),
      year_min: document.getElementById("s-year").value || null,
      min_score: document.getElementById("s-score").value || null,
    };
    if (mode === "yuripond") {
      if (document.getElementById("yp-fem").checked) payload.female_ratio = ["全女"];
      if (document.getElementById("yp-cn").checked) payload.has_chinese = true;
      if (document.getElementById("yp-dom").checked) payload.region = "国产";
      if (document.getElementById("yp-free").checked) payload.free_only = true;
      payload.exclude_controversial = document.getElementById("yp-noctr").checked;
      payload.exclude_ai = document.getElementById("yp-noai").checked;
      const nat = document.getElementById("yp-nat").value;
      if (nat) payload.yuri_nature = nat;
    }
    const out = document.getElementById("search-out");
    out.innerHTML = `<div class="muted">查询中...</div>`;
    try {
      const r = await API.post("search", payload);
      out.innerHTML = `
        <div class="card">
          <div class="muted" style="margin-bottom:8px">模式：${esc(r.mode)} · 耗时：<b>${r.elapsed_ms} ms</b></div>
          <pre>${esc(JSON.stringify(r.result, null, 2))}</pre>
        </div>
      `;
    } catch (e) {
      out.innerHTML = `<div class="card"><b>查询失败：</b>${esc(e.message)}</div>`;
    }
  };
}

async function renderAliases() {
  const data = await API.get("aliases");
  const items = data.items || [];
  content.innerHTML = `
    <div class="h1">🏷️ 作品简称别名词典（共 ${items.length} 条）</div>
    <div class="card">
      <div class="row">
        <input id="a-key" placeholder="简称（如 周次 / 小蓝鸟 / 魔裁）" style="width:200px">
        <input id="a-val" placeholder="库内对应作品名" style="flex:1;min-width:220px">
        <button class="btn btn-primary" id="btn-add-alias">保存简称</button>
        <button class="btn" id="btn-test-alias">试查命中</button>
      </div>
      <div id="alias-preview" class="muted"></div>
    </div>
    <div class="card">
      <table>
        <thead><tr><th>简称</th><th>目标作品名</th><th>来源</th><th>操作</th></tr></thead>
        <tbody>
          ${items.map((it) => `
            <tr>
              <td><b>${esc(it.alias)}</b></td>
              <td>${esc(it.target)}</td>
              <td><span class="badge ${it.custom ? "badge-ok" : ""}">${it.custom ? "自定义" : "内置"}</span></td>
              <td><button class="btn btn-danger" data-del="${esc(it.alias)}">删除</button></td>
            </tr>
          `).join("")}
        </tbody>
      </table>
    </div>
  `;

  document.getElementById("btn-add-alias").onclick = async () => {
    const alias = document.getElementById("a-key").value.trim();
    const target = document.getElementById("a-val").value.trim();
    if (!alias || !target) return toast("简称和目标作品名不能为空");
    await API.post("aliases/save", { alias, target });
    toast(`已保存简称：${alias}`);
    renderAliases();
  };

  document.getElementById("btn-test-alias").onclick = async () => {
    const q = document.getElementById("a-key").value.trim();
    if (!q) return toast("请输入要试查的简称");
    const r = await API.post("aliases/test", { query: q });
    document.getElementById("alias-preview").innerHTML =
      `解析为：<b>${esc(r.resolved_title)}</b> · 状态：<code>${esc(r.detail?.status || "unknown")}</code>`;
  };

  content.querySelectorAll("[data-del]").forEach((btn) => {
    btn.onclick = async () => {
      await API.post("aliases/delete", { alias: btn.dataset.del });
      toast(`已移除简称：${btn.dataset.del}`);
      renderAliases();
    };
  });
}

async function renderAccess() {
  const acc = await API.get("access");
  content.innerHTML = `
    <div class="h1">🛡️ 群聊白名单与权限控制</div>
    <div class="card">
      <div class="row">
        <label>控制模式：</label>
        <select id="acc-mode">
          <option value="all" ${acc.mode === "all" ? "selected" : ""}>全部群聊允许</option>
          <option value="whitelist" ${acc.mode === "whitelist" ? "selected" : ""}>仅白名单群允许</option>
          <option value="blacklist" ${acc.mode === "blacklist" ? "selected" : ""}>排除黑名单群</option>
        </select>
        <label><input type="checkbox" id="acc-priv" ${acc.allow_private ? "checked" : ""}> 允许私聊</label>
        <label><input type="checkbox" id="acc-cmd" ${acc.scope_commands ? "checked" : ""}> 管控 /yuri 指令</label>
        <label><input type="checkbox" id="acc-llm" ${acc.scope_llm ? "checked" : ""}> 管控 LLM 工具与策略注入</label>
      </div>
      <div class="muted" style="margin-bottom:8px">每行或逗号分隔填写群号（如 123456789）或完整会话 UMO；非白名单群会自动跳过策略注入以省 Token。</div>
      <textarea id="acc-groups" placeholder="123456789">${esc((acc.groups || []).join("\n"))}</textarea>
      <div class="row" style="margin-top:10px">
        <button class="btn btn-primary" id="btn-save-acc">保存白名单设置</button>
      </div>
    </div>
  `;

  document.getElementById("btn-save-acc").onclick = async () => {
    await API.post("access/save", {
      mode: document.getElementById("acc-mode").value,
      groups: document.getElementById("acc-groups").value,
      allow_private: document.getElementById("acc-priv").checked,
      scope_commands: document.getElementById("acc-cmd").checked,
      scope_llm: document.getElementById("acc-llm").checked,
    });
    toast("白名单设置已保存并立即生效");
  };
}

async function renderCustom() {
  const data = await API.get("custom-works");
  const items = data.items || [];
  content.innerHTML = `
    <div class="h1">✍️ 自定义补充条目（共 ${items.length} 条）</div>
    <div class="card">
      <div class="row">
        <input id="cw-title" placeholder="作品中文名（必填）" style="flex:1">
        <input id="cw-orig" placeholder="原名（可选）" style="flex:1">
        <select id="cw-media">
          <option value="anime">动画</option>
          <option value="manga">漫画</option>
          <option value="vn">视觉小说</option>
          <option value="light_novel">轻小说</option>
          <option value="game">游戏</option>
        </select>
      </div>
      <div class="row">
        <input id="cw-year" type="number" placeholder="年份" style="width:90px">
        <input id="cw-score" type="number" step="0.1" placeholder="评分(10分制)" style="width:110px">
        <input id="cw-tags" placeholder="标签（逗号分隔，如 百合,校园,治愈）" style="flex:1">
        <input id="cw-end" placeholder="结局标签（可选，如 Bad Ending(s)）" style="flex:1">
      </div>
      <textarea id="cw-desc" placeholder="作品简介（避免剧透）" style="min-height:70px"></textarea>
      <div class="row" style="margin-top:10px">
        <button class="btn btn-primary" id="btn-save-cw">添加/更新条目</button>
      </div>
    </div>
    <div class="card">
      <table>
        <thead><tr><th>标题</th><th>媒介/年份</th><th>标签</th><th>操作</th></tr></thead>
        <tbody>
          ${items.length ? items.map((w) => `
            <tr>
              <td><b>${esc(w.title)}</b><div class="muted">${esc(w.id)}</div></td>
              <td>${esc(w.media_type)} · ${esc(w.year || "-")}</td>
              <td>${(w.tags || []).map((t) => `<span class="badge">${esc(t)}</span>`).join("")}</td>
              <td><button class="btn btn-danger" data-del-cw="${esc(w.id)}">删除</button></td>
            </tr>
          `).join("") : `<tr><td colspan="4" class="muted">暂无自定义补充条目</td></tr>`}
        </tbody>
      </table>
    </div>
  `;

  document.getElementById("btn-save-cw").onclick = async () => {
    const title = document.getElementById("cw-title").value.trim();
    if (!title) return toast("请输入作品中文名");
    await API.post("custom-works/save", {
      title,
      title_original: document.getElementById("cw-orig").value.trim(),
      media_type: document.getElementById("cw-media").value,
      year: document.getElementById("cw-year").value || null,
      score: document.getElementById("cw-score").value || null,
      tags: document.getElementById("cw-tags").value,
      ending_tags: document.getElementById("cw-end").value,
      description: document.getElementById("cw-desc").value.trim(),
    });
    toast(`已保存补充条目：${title}`);
    renderCustom();
  };

  content.querySelectorAll("[data-del-cw]").forEach((btn) => {
    btn.onclick = async () => {
      await API.post("custom-works/delete", { id: btn.dataset.delCw });
      toast("已删除");
      renderCustom();
    };
  });
}

async function renderSettings() {
  const s = await API.get("settings");
  content.innerHTML = `
    <div class="h1">⚙️ 插件配置与检索策略</div>
    <div class="card">
      <div class="row">
        <label>数据库路径(留空默认)：</label>
        <input id="cfg-db" value="${esc(s.db.path)}" style="flex:1" placeholder="留空默认读取 plugin_data/astrbot_plugin_yuridb/yuridb.sqlite">
      </div>
      <div class="row">
        <label>默认条数：</label><input id="cfg-lim" type="number" value="${s.query.default_limit}" style="width:80px">
        <label>简介截断字数：</label><input id="cfg-mc" type="number" value="${s.query.default_detail_max_chars}" style="width:100px">
        <label><input type="checkbox" id="cfg-nk" ${s.query.include_non_keep ? "checked" : ""}> 包含非 keep 条目</label>
        <label><input type="checkbox" id="cfg-nsfw" ${s.query.filter_extreme_nsfw !== false ? "checked" : ""}> 过滤极端重口 R18</label>
      </div>
      <div class="row">
        <label><input type="checkbox" id="cfg-tools" ${s.strategy.enable_llm_tools ? "checked" : ""}> 启用 LLM 工具</label>
        <label><input type="checkbox" id="cfg-expose-fz" ${s.strategy.expose_fuzzy_tool ? "checked" : ""}> 向 LLM 暴露本地模糊寻作(建议关闭，改走联网)</label>
        <label><input type="checkbox" id="cfg-inj" ${s.strategy.inject_prompt ? "checked" : ""}> 注入精简检索策略</label>
        <label><input type="checkbox" id="cfg-fz" ${s.fuzzy.enable ? "checked" : ""}> 启用手动模糊向量</label>
      </div>
      <div class="row">
        <label>Embedding Provider ID(留空自动选第一个)：</label>
        <input id="cfg-emb" value="${esc(s.fuzzy.embedding_provider_id)}" placeholder="如 openai_embedding" style="width:220px">
      </div>
      <div style="margin-top:12px">
        <b>自定义检索策略提示词（留空使用内置默认策略）：</b>
        <textarea id="cfg-prompt" placeholder="${esc(s.strategy.default_prompt)}">${esc(s.strategy.custom_prompt)}</textarea>
      </div>
      <div class="row" style="margin-top:10px">
        <button class="btn btn-primary" id="btn-save-cfg">保存配置</button>
      </div>
    </div>
  `;

  document.getElementById("btn-save-cfg").onclick = async () => {
    await API.post("settings/save", {
      db: { path: document.getElementById("cfg-db").value },
      query: {
        default_limit: Number(document.getElementById("cfg-lim").value),
        default_detail_max_chars: Number(document.getElementById("cfg-mc").value),
        include_non_keep: document.getElementById("cfg-nk").checked,
        filter_extreme_nsfw: document.getElementById("cfg-nsfw").checked,
      },
      strategy: {
        enable_llm_tools: document.getElementById("cfg-tools").checked,
        expose_fuzzy_tool: document.getElementById("cfg-expose-fz").checked,
        inject_prompt: document.getElementById("cfg-inj").checked,
        custom_prompt: document.getElementById("cfg-prompt").value,
      },
      fuzzy: {
        enable: document.getElementById("cfg-fz").checked,
        embedding_provider_id: document.getElementById("cfg-emb").value,
      },
    });
    toast("配置已保存并立即生效");
  };
}

async function boot() {
  const bridge = getBridge();
  if (bridge && typeof bridge.ready === "function") {
    try {
      await bridge.ready();
    } catch (_) {
      // ignore if ready() is unavailable in standalone preview
    }
  }
  await switchTab("overview");
}

boot();
