/* miair-new 管理界面逻辑（无框架，纯 DOM） */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const state = {
  me: null,
  page: "speakers",
  speakers: [],
  devices: [],
  xiaomi: { logged_in: false },
  airplay: new Set(),
  dlna: { enabled: false, devices: [], port: 0, error: "" },
  dlnaMap: {},
  settings: null,
  signature: "",
  pollTimer: null,
  qrTimer: null,
};

/* ---------------- 基础设施 ---------------- */

async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: {} };
  if (opts.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.body);
  }
  const res = await fetch(path, init);
  let data = {};
  try { data = await res.json(); } catch (_) { /* 空响应 */ }
  if (res.status === 401 && !path.includes("/auth/login")) {
    showLogin();
    throw new Error("登录已过期，请重新登录");
  }
  if (!res.ok) throw new Error(data.detail || `请求失败 (${res.status})`);
  return data;
}

function escapeHtml(text) {
  return String(text ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

function toast(msg, type = "info", ms = 2600) {
  const host = $("#toast-host");
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = msg;
  host.appendChild(el);
  setTimeout(() => el.remove(), ms);
}

/* ---------------- 主题 ---------------- */

function applyTheme(name) {
  document.documentElement.dataset.theme = name;
  localStorage.setItem("miair-theme", name);
  $("#btn-theme").textContent = name === "dark" ? "☀ 亮色" : "◐ 暗色";
}

(function initTheme() {
  const saved = localStorage.getItem("miair-theme");
  const sysDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  applyTheme(saved || (sysDark ? "dark" : "light"));
})();

$("#btn-theme").addEventListener("click", () => {
  applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
});

/* ---------------- 登录 ---------------- */

function showLogin() {
  $("#shell").hidden = true;
  $("#login").hidden = false;
  state.me = null;
  if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
}

function showApp() {
  $("#login").hidden = true;
  $("#shell").hidden = false;
  $("#who").textContent = state.me ? state.me.username : "—";
  $("#acct-user").value = state.me ? state.me.username : "";
  refreshAll();
  if (!state.pollTimer) state.pollTimer = setInterval(pollLive, 2000);
}

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("#login-btn");
  btn.disabled = true;
  $("#login-err").textContent = "";
  try {
    const r = await api("/api/auth/login", {
      method: "POST",
      body: { username: $("#login-user").value.trim(), password: $("#login-pass").value },
    });
    state.me = { username: r.username };
    $("#login-pass").value = "";
    showApp();
  } catch (err) {
    $("#login-err").textContent = err.message;
  } finally {
    btn.disabled = false;
  }
});

$("#btn-logout").addEventListener("click", async () => {
  try { await api("/api/auth/logout", { method: "POST" }); } catch (_) { /* 忽略 */ }
  showLogin();
});

/* ---------------- 页面切换 ---------------- */

const PAGE_TITLE = { speakers: "音箱", xiaomi: "小米账号", settings: "设置", account: "账号安全", system: "系统状态" };
const PAGES = ["speakers", "xiaomi", "settings", "account", "system"];

function goPage(name) {
  state.page = name;
  $$("#menu button").forEach((b) => b.classList.toggle("active", b.dataset.page === name));
  PAGES.forEach((p) => {
    $(`#page-${p}`).hidden = p !== name;
  });
  $("#page-title").textContent = PAGE_TITLE[name] || "";
  $("#sider").classList.remove("open");
  if (name === "xiaomi") loadXiaomi();
  if (name === "settings") loadSettings();
  if (name === "system") { loadSystem(); loadLogs(); }
}

$$("#menu button").forEach((btn) => {
  btn.addEventListener("click", () => goPage(btn.dataset.page));
});
$("#btn-menu").addEventListener("click", () => $("#sider").classList.toggle("open"));

/* ---------------- 数据 ---------------- */

async function refreshAll() {
  try {
    // 先把音箱列表、AirPlay、DLNA 三份数据都拿到再渲染，
    // 否则卡片会先用上一轮（或空的）状态画一遍，要等下一次轮询才纠正。
    const [sp] = await Promise.all([
      api("/api/speakers"),
      loadAirplay(),
      loadDlna(),
    ]);
    state.speakers = sp.speakers || [];
    $("#stream-base").textContent = `段服务 ${sp.stream_base || ""}`;
    $("#foot-host").textContent = (sp.stream_base || "").replace(/^https?:\/\//, "").split("/")[0];
    renderSpeakers();
  } catch (err) {
    console.warn(err);
  }
  await loadXiaomi();
}

async function loadDlna() {
  try {
    const r = await api("/api/dlna");
    state.dlna = r;
    state.dlnaMap = {};
    (r.devices || []).forEach((d) => { state.dlnaMap[d.speaker_id] = d; });
  } catch (_) { /* 忽略 */ }
}

async function loadAirplay() {
  try {
    const r = await api("/api/airplay");
    state.airplay = new Set((r.receivers || []).filter((x) => x.running).map((x) => x.speaker_id));
  } catch (_) { /* 忽略 */ }
}

async function loadXiaomi() {
  try {
    state.xiaomi = await api("/api/xiaomi/status");
  } catch (_) { /* 忽略 */ }
  const logged = state.xiaomi.logged_in;
  const badge = $("#mi-badge");
  badge.textContent = logged ? "已登录" : "未登录";
  badge.className = logged ? "tag on" : "tag";
  $("#mi-status").textContent = logged
    ? `已登录${state.xiaomi.user_id ? " · userId " + state.xiaomi.user_id : ""}`
    : "未登录";
  $("#mi-status").className = logged ? "ok-text" : "hint";
  if (logged) loadDevices();
  else {
    $("#devices-hint").textContent = "需要先登录小米账号才能读取设备";
    $("#device-list").innerHTML = "";
  }
}

async function loadDevices() {
  $("#devices-hint").textContent = "正在读取小米账号下的设备…";
  try {
    const r = await api("/api/xiaomi/devices");
    state.devices = r.devices || [];
    renderDevices();
    return state.devices;
  } catch (err) {
    $("#devices-hint").textContent = err.message;
    return [];
  }
}

/* ---------------- 音箱卡片 ---------------- */

function fmtPos(sec) {
  if (!sec || sec < 0.05) return "0.0s";
  const m = Math.floor(sec / 60);
  const s = sec - m * 60;
  return m ? `${m}:${String(Math.floor(s)).padStart(2, "0")}` : `${sec.toFixed(1)}s`;
}

function tagFor(sess) {
  if (!sess) return { cls: "tag", text: "空闲", tip: "" };
  if (sess.interrupting) {
    return {
      cls: "tag paused",
      text: "被打断·等续播",
      tip: "小爱在播报或响闹钟，播完会自动从断点接上（可在设置里关掉）",
    };
  }
  if (sess.paused) {
    // native = 音箱自己停在原地，继续时原位接上；stop = 已停音箱，继续时重推一段
    const n = sess.interrupts ? `（本次已续播 ${sess.interrupts} 次）` : "";
    return sess.pause_mode === "stop"
      ? { cls: "tag paused", text: "已暂停·待重推", tip: `音箱不支持原生暂停，恢复时会从暂停点重推一段${n}` }
      : { cls: "tag paused", text: "已暂停", tip: `音箱已原地停住，继续时从这个位置接着放${n}` };
  }
  if (sess.state === "playing" || sess.state === "running") return { cls: "tag playing", text: "播放中", tip: "" };
  if (sess.state === "finished") return { cls: "tag", text: "已结束", tip: "" };
  if (sess.state === "stopped") return { cls: "tag", text: "已停止", tip: "" };
  return { cls: "tag", text: sess.state || "空闲", tip: "" };
}

function renderSpeakers() {
  const wrap = $("#speaker-cards");
  const sig = state.speakers.map((s) => s.id + "|" + s.name + "|" + (s.play_api || "")).join(",");
  if (sig !== state.signature) {
    state.signature = sig;
    wrap.innerHTML = state.speakers.length
      ? state.speakers.map((sp) => `
        <article class="card hoverable speaker" data-id="${escapeHtml(sp.id)}">
          <div class="card-title">
            <div>
              <h3>${escapeHtml(sp.name)}</h3>
              <p class="sub">${escapeHtml(sp.hardware || "未知型号")} · 每段 ${escapeHtml(String(sp.chunk_seconds || 20))}s</p>
            </div>
            <span class="tag">空闲</span>
          </div>

          <div class="svc">
            <div class="svc-row">
              <div class="svc-label">
                <span class="svc-name">AirPlay</span>
                <span class="hint">iPhone / Mac 隔空播放</span>
              </div>
              <div class="svc-right">
                <span class="svc-state ap">未开启</span>
                <button class="switch ap-switch" type="button" role="switch" aria-checked="false" title="开启后手机隔空播放里会出现这台音箱"><i></i></button>
              </div>
            </div>
            <div class="svc-row">
              <div class="svc-label">
                <span class="svc-name">DLNA</span>
                <span class="hint">音乐 App 的「投放到设备」</span>
              </div>
              <div class="svc-right">
                <span class="svc-state dlna">未广播</span>
                <button class="switch dlna-switch" type="button" role="switch" aria-checked="false" title="开启后 DLNA 控制点能发现这台音箱"><i></i></button>
              </div>
            </div>
          </div>

          <div class="metrics">
            <div class="metric"><div class="k">本段进度</div><div class="v pos">—</div></div>
            <div class="metric"><div class="k">已推分片</div><div class="v seg">0</div></div>
          </div>
          <div class="vol">
            <span class="hint">音量</span>
            <input type="range" min="0" max="100" value="0" class="vol-range">
            <span class="num vol-num">—</span>
          </div>
          <div class="row">
            <button class="btn sm act-test">测试音</button>
            <button class="btn sm act-pause" disabled>暂停</button>
            <button class="btn sm act-resume" disabled>继续</button>
            <button class="btn sm act-stop" disabled>停止</button>
          </div>
          <details class="more">
            <summary>更多设置</summary>
            <div class="inner">
              <div class="row two">
                <label class="field"><span>显示名称</span>
                  <input type="text" class="spk-name" value="${escapeHtml(sp.name)}" maxlength="40">
                </label>
                <label class="field"><span>每段时长（秒）</span>
                  <input type="number" class="spk-chunk" min="5" max="60" value="${escapeHtml(String(sp.chunk_seconds || 20))}">
                </label>
              </div>
              <div class="row two">
                <label class="field"><span>播放接口</span>
                  <select class="play-api">
                    <option value="music"${sp.play_api === "music" ? " selected" : ""}>player_play_music</option>
                    <option value="url"${sp.play_api === "url" ? " selected" : ""}>player_play_url（兼容）</option>
                  </select>
                </label>
                <label class="field"><span>DLNA 描述地址</span>
                  <div class="toolbar" style="flex-wrap:nowrap">
                    <input type="text" class="desc-url mono" readonly placeholder="（DLNA 关闭时没有）">
                    <button class="btn sm act-copy" type="button">复制</button>
                  </div>
                </label>
              </div>
              <div class="row">
                <button class="btn sm primary act-save">保存设置</button>
                <button class="btn sm danger act-del">删除音箱</button>
              </div>
              <div class="row">
                <input type="url" class="play-url" placeholder="调试：音频直链或本地路径，回车即播">
              </div>
              <p class="err-text card-msg"></p>
            </div>
          </details>
        </article>`).join("")
      : `<div class="empty">还没有音箱。登录小米账号后，在下面「添加音箱」里选一台。</div>`;
    bindSpeakerCards();
  }
  applyLive();
}

function applyLive() {
  state.speakers.forEach((sp) => {
    const card = document.querySelector(`.speaker[data-id="${sp.id}"]`);
    if (!card) return;
    const sess = sp.session;
    const t = tagFor(sess);
    const tag = $(".tag", card);
    tag.className = t.cls;
    tag.textContent = t.text;
    tag.title = t.tip || "";

    $(".pos", card).textContent = sess ? fmtPos(sess.position) : "—";
    $(".seg", card).textContent = sess ? String(sess.segments_pushed || 0) : "0";

    // ---- AirPlay：开关反映「此刻真的有接收器在跑」，文字说明「为什么没在跑」
    const apOn = state.airplay.has(sp.id);
    const apSwitch = $(".ap-switch", card);
    apSwitch.setAttribute("aria-checked", String(apOn));
    const apWanted = Number(sp.airplay_enabled) === 1;
    const apEl = $(".ap", card);
    apEl.textContent = apOn ? "已开启" : (apWanted ? "未运行" : "已关闭");
    apEl.className = "svc-state ap" + (apOn ? " on" : "");

    // ---- DLNA：有 renderer 就是真的在广播；数据库里的开关表示「希望开着」
    const dev = state.dlnaMap[sp.id];
    const dlnaOn = !!dev;
    const dlnaSwitch = $(".dlna-switch", card);
    dlnaSwitch.setAttribute("aria-checked", String(dlnaOn));
    const dlnaGlobalOff = !!state.dlna && state.dlna.enabled === false;
    dlnaSwitch.disabled = dlnaGlobalOff;
    const dlnaEl = $(".dlna", card);
    if (dlnaGlobalOff) {
      dlnaEl.textContent = "总开关已关";
    } else if (dev) {
      const label = { PLAYING: "播放中", PAUSED_PLAYBACK: "已暂停", STOPPED: "空闲" }[dev.state];
      dlnaEl.textContent = label ? `已广播·${label}` : "已广播";
    } else {
      dlnaEl.textContent = Number(sp.dlna_enabled) === 1 ? "广播中…" : "已关闭";
    }
    dlnaEl.className = "svc-state dlna" + (dlnaOn ? " on" : "");
    dlnaSwitch.title = dlnaGlobalOff
      ? "DLNA 总开关在「设置」里关着，先打开它"
      : (dlnaOn ? "关闭后控制点里就看不到这台音箱" : "开启后 DLNA 控制点能发现这台音箱");

    const descBox = $(".desc-url", card);
    if (descBox) {
      const url = dev ? dev.desc_url : "";
      if (descBox.value !== url) descBox.value = url;
      descBox.placeholder = url ? "" : "（DLNA 关闭时没有）";
    }

    const isPcm = !!(sess && (sess.kind === "pcm" || sess.kind === "dlna"));
    const pauseBtn = $(".act-pause", card);
    const resumeBtn = $(".act-resume", card);
    pauseBtn.disabled = !(isPcm && !sess.paused);
    resumeBtn.disabled = !(isPcm && sess.paused);
    pauseBtn.classList.toggle("primary", isPcm && !sess.paused);
    resumeBtn.classList.toggle("primary", isPcm && sess.paused);
    $(".act-stop", card).disabled = !sess;
  });
}

function bindSpeakerCards() {
  $$(".speaker").forEach((card) => {
    const id = card.dataset.id;
    const msg = $(".card-msg", card);
    const run = async (fn, label) => {
      msg.textContent = "";
      try {
        const r = await fn();
        if (r && r.session && r.session.paused) toast("已暂停，点「继续」接着放", "info");
        else if (label) toast(`${label}成功`, "ok");
      } catch (err) {
        msg.textContent = `${label}：${err.message}`;
        toast(`${label}失败：${err.message}`, "err", 4000);
      }
      await refreshAll();
    };

    $(".act-test", card).addEventListener("click", () =>
      run(() => api(`/api/speakers/${id}/test`, { method: "POST" }), "测试音"));
    $(".act-pause", card).addEventListener("click", () =>
      run(() => api(`/api/speakers/${id}/pause`, { method: "POST" }), "暂停"));
    $(".act-resume", card).addEventListener("click", () =>
      run(() => api(`/api/speakers/${id}/resume`, { method: "POST" }), "继续"));
    $(".act-stop", card).addEventListener("click", () =>
      run(() => api(`/api/speakers/${id}/stop`, { method: "POST" }), "停止"));

    $(".act-del", card).addEventListener("click", () => {
      if (!confirm("确定删除这个音箱？它的 AirPlay 接收器也会一起关掉。")) return;
      run(() => api(`/api/speakers/${id}`, { method: "DELETE" }), "删除");
    });

    // ---- 两个服务开关（和播放控制分开：开关决定「存不存在」，按钮决定「放不放」）
    const toggleService = async (svc, turnOn) => {
      const btn = $(svc === "airplay" ? ".ap-switch" : ".dlna-switch", card);
      const label = svc === "airplay" ? "AirPlay" : "DLNA";
      btn.disabled = true;
      msg.textContent = "";
      try {
        if (svc === "airplay") {
          await api(`/api/speakers/${id}/airplay`, { method: "POST", body: { enabled: turnOn } });
          toast(turnOn ? "AirPlay 已开启，手机隔空播放里应该能看到它了" : "AirPlay 已关闭", "ok", 4000);
        } else {
          await api(`/api/speakers/${id}/dlna`, { method: "POST", body: { enabled: turnOn } });
          toast(turnOn ? "DLNA 已开启，控制点刷新一下就能看到" : "DLNA 已关闭，控制点里会消失", "ok", 4000);
        }
      } catch (err) {
        msg.textContent = `${label}：${err.message}`;
        toast(`${label}：${err.message}`, "err", 5000);
      } finally {
        btn.disabled = false;
        await refreshAll();
      }
    };

    $(".ap-switch", card).addEventListener("click", () =>
      toggleService("airplay", !state.airplay.has(id)));

    $(".dlna-switch", card).addEventListener("click", () => {
      const on = !!state.dlnaMap[id];
      if (on && !confirm("关闭 DLNA 后，正在投放的音乐会停下，控制点里也会消失。继续？")) return;
      toggleService("dlna", !on);
    });

    $(".act-save", card).addEventListener("click", () => {
      const name = $(".spk-name", card).value.trim();
      const chunk = Number($(".spk-chunk", card).value);
      if (!name) { msg.textContent = "名称不能为空"; return; }
      if (!(chunk >= 5 && chunk <= 60)) { msg.textContent = "每段时长要在 5~60 秒之间"; return; }
      state.signature = "";   // 名称 / 每段时长变了，卡片要重画
      run(() => api(`/api/speakers/${id}`, {
        method: "PATCH",
        body: { name, chunk_seconds: chunk, play_api: $(".play-api", card).value },
      }), "保存");
    });

    const descBox = $(".desc-url", card);
    descBox.addEventListener("click", () => descBox.select());
    $(".act-copy", card).addEventListener("click", async () => {
      const url = descBox.value;
      if (!url) { toast("这台音箱的 DLNA 还没开启", "info"); return; }
      try {
        await navigator.clipboard.writeText(url);
        toast("DLNA 描述地址已复制，可手动添加到控制点", "ok");
      } catch (_) {
        descBox.select();
        toast("复制失败，已选中地址，请手动复制", "info", 4000);
      }
    });

    $(".play-url", card).addEventListener("keydown", (e) => {
      if (e.key !== "Enter") return;
      const url = e.target.value.trim();
      if (!url) return;
      run(() => api(`/api/speakers/${id}/play`, { method: "POST", body: { url } }), "播放");
    });

    const range = $(".vol-range", card);
    const num = $(".vol-num", card);
    api(`/api/speakers/${id}/volume`)
      .then((r) => { range.value = r.volume; num.textContent = r.volume; })
      .catch(() => { num.textContent = "—"; });
    range.addEventListener("change", async () => {
      num.textContent = range.value;
      try {
        await api(`/api/speakers/${id}/volume`, { method: "POST", body: { volume: Number(range.value) } });
      } catch (err) {
        msg.textContent = `音量：${err.message}`;
      }
    });
  });
}

async function pollLive() {
  if (document.hidden) return;
  try {
    const sp = await api("/api/speakers");
    state.speakers = sp.speakers || [];
    renderSpeakers();
  } catch (_) { /* 忽略轮询失败 */ }
  if (state.page === "system") loadLogs();
}

/* ---------------- 设备添加 ---------------- */

function renderDevices() {
  const added = new Set(state.speakers.map((s) => s.device_id));
  const rows = state.devices.filter((d) => !added.has(d.device_id));
  $("#devices-hint").textContent = rows.length
    ? "选择一台添加到上面"
    : (state.devices.length ? "小米账号下的音箱都已经添加过了" : "没有发现音箱");
  $("#device-list").innerHTML = rows.map((d) => `
    <div class="device-row">
      <div>
        <div class="name">${escapeHtml(d.name)}</div>
        <div class="meta">${escapeHtml(d.hardware || "")} ${escapeHtml(d.model || "")}</div>
      </div>
      <button class="btn sm primary" data-device="${escapeHtml(d.device_id)}">添加</button>
    </div>`).join("");
  $$("#device-list button").forEach((btn) => {
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      try {
        await api("/api/speakers", { method: "POST", body: { device_id: btn.dataset.device } });
        state.signature = "";
        toast("音箱已添加", "ok");
        await refreshAll();
      } catch (err) {
        toast(err.message, "err", 4000);
        btn.disabled = false;
      }
    });
  });
}

$("#btn-refresh").addEventListener("click", async () => {
  state.signature = "";
  await refreshAll();
  toast("已刷新", "ok", 1200);
});
$("#btn-reload-devices").addEventListener("click", loadDevices);

/* ---------------- 小米登录 ---------------- */

$("#mi-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("#mi-btn");
  btn.disabled = true;
  $("#mi-err").textContent = "";
  try {
    await api("/api/xiaomi/login", {
      method: "POST",
      body: { username: $("#mi-user").value.trim(), password: $("#mi-pass").value },
    });
    $("#mi-pass").value = "";
    toast("小米账号登录成功", "ok");
    await loadXiaomi();
  } catch (err) {
    $("#mi-err").textContent = err.message;
  } finally {
    btn.disabled = false;
  }
});

$("#btn-mi-logout").addEventListener("click", async () => {
  try { await api("/api/xiaomi/logout", { method: "POST" }); } catch (_) { /* 忽略 */ }
  toast("已退出小米账号", "ok");
  await loadXiaomi();
});

$("#btn-qr").addEventListener("click", async () => {
  clearTimeout(state.qrTimer);
  $("#qr-wrap").hidden = false;
  $("#qr-fallback").hidden = true;
  $("#qr-img").hidden = false;
  $("#qr-state").textContent = "正在获取二维码…";
  $("#qr-img").removeAttribute("src");
  const btn = $("#btn-qr");
  btn.disabled = true;
  try {
    const r = await api("/api/xiaomi/qr/start", { method: "POST" });
    $("#qr-img").src = `/api/xiaomi/qr/image?sid=${encodeURIComponent(r.sid)}`;
    $("#qr-state").textContent = "请用米家 App 扫描";
    pollQr(r.sid);
  } catch (err) {
    $("#qr-state").textContent = err.message;
  } finally {
    btn.disabled = false;
  }
});

$("#qr-img").addEventListener("error", () => {
  $("#qr-img").hidden = true;
  $("#qr-fallback").hidden = false;
});

function pollQr(sid) {
  const next = async () => {
    try {
      const r = await api("/api/xiaomi/qr/poll", { method: "POST", body: { sid } });
      if (r.state === "confirmed") {
        $("#qr-wrap").hidden = true;
        toast("扫码登录成功", "ok");
        await loadXiaomi();
        return;
      }
      $("#qr-state").textContent = r.message || r.state;
      if (r.state === "expired" || r.state === "failed") return;
    } catch (err) {
      $("#qr-state").textContent = err.message;
      return;
    }
    state.qrTimer = setTimeout(next, 400);
  };
  next();
}

/* ---------------- 账号安全 ---------------- */

$("#acct-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("#acct-btn");
  btn.disabled = true;
  $("#acct-err").textContent = "";
  $("#acct-ok").textContent = "";
  try {
    const r = await api("/api/auth/account", {
      method: "POST",
      body: {
        username: $("#acct-user").value.trim(),
        old_password: $("#acct-old").value,
        new_password: $("#acct-new").value,
      },
    });
    state.me = { username: r.username };
    $("#who").textContent = r.username;
    $("#acct-old").value = "";
    $("#acct-new").value = "";
    $("#acct-ok").textContent = "已保存，其它设备上的登录已失效。";
    toast("账号已更新", "ok");
  } catch (err) {
    $("#acct-err").textContent = err.message;
  } finally {
    btn.disabled = false;
  }
});

/* ---------------- 设置 ---------------- */

const SCOPE_LABEL = { live: "立即生效", session: "新的播放生效", restart: "重启后生效" };

async function loadSettings() {
  $("#settings-err").textContent = "";
  try {
    state.settings = await api("/api/settings");
  } catch (err) {
    $("#settings-groups").innerHTML =
      `<div class="card"><span class="err-text">读取设置失败：${escapeHtml(err.message)}</span></div>`;
    return;
  }
  renderSettings();
}

function renderSettingField(f) {
  const v = state.settings.values[f.key];
  const scope = `<em class="scope ${f.scope}">${SCOPE_LABEL[f.scope] || ""}</em>`;
  if (f.type === "bool") {
    return `<div class="field-row">
      <div class="field-label">
        <span class="field-title"><b>${escapeHtml(f.label)}</b>${scope}</span>
        <span class="hint">${escapeHtml(f.help || "")}</span>
      </div>
      <button class="switch" type="button" role="switch" data-key="${f.key}"
              aria-checked="${v ? "true" : "false"}"><i></i></button>
    </div>`;
  }
  let input;
  if (f.type === "select") {
    input = `<select data-key="${f.key}">${(f.options || []).map((o) =>
      `<option value="${o}"${o === v ? " selected" : ""}>${o}</option>`).join("")}</select>`;
  } else {
    const type = f.type === "text" ? "text" : "number";
    const attrs = [
      f.min !== undefined ? `min="${f.min}"` : "",
      f.max !== undefined ? `max="${f.max}"` : "",
      f.step !== undefined ? `step="${f.step}"` : "",
    ].filter(Boolean).join(" ");
    input = `<input type="${type}" data-key="${f.key}" value="${escapeHtml(String(v ?? ""))}" ${attrs}
             placeholder="${escapeHtml(f.placeholder || "")}">`;
  }
  return `<label class="field">
      <span>${escapeHtml(f.label)}${scope}</span>
      ${input}
      <span class="hint">${escapeHtml(f.help || "")}</span>
    </label>`;
}

function renderSettings() {
  const s = state.settings;
  const groups = s.groups && s.groups.length
    ? s.groups
    : Array.from(new Set((s.fields || []).map((f) => f.group)));
  const html = groups.map((g) => {
    const fields = (s.fields || []).filter((f) => f.group === g);
    if (!fields.length) return "";
    // 开关项做成整行列表（一行一个，说明放得下），其余做成两列表单。
    // 混在同一个 grid 里会让开关和输入框互相挤，之前就是这么难看的。
    const bools = fields.filter((f) => f.type === "bool");
    const others = fields.filter((f) => f.type !== "bool");
    return `<div class="card hoverable">
      <div class="card-title"><div><h3>${escapeHtml(g)}</h3></div></div>
      ${bools.length ? `<div class="switch-list">${bools.map(renderSettingField).join("")}</div>` : ""}
      ${others.length ? `<div class="settings-form">${others.map(renderSettingField).join("")}</div>` : ""}
    </div>`;
  }).join("");
  $("#settings-groups").innerHTML = html || `<div class="card"><span class="hint">没有可改的项</span></div>`;

  bindSuffixPreview();

  $$("#settings-groups .switch").forEach((btn) => {
    btn.addEventListener("click", () => {
      const on = btn.getAttribute("aria-checked") !== "true";
      btn.setAttribute("aria-checked", String(on));
    });
  });

  const ro = s.readonly || {};
  const rows = [
    ["当前对外地址", ro.public_host_running || "自动探测"],
    ["段文件地址", ro.stream_base || "—"],
    ["端口", `网页 ${ro.web_port} · 段文件 ${ro.stream_port}`],
    ["DLNA / SSDP 端口", `${ro.dlna_port} / ${ro.ssdp_port}`],
    ["版本", ro.version || "—"],
  ];
  $("#settings-ro").innerHTML = rows.map(([k, v]) =>
    `<span class="k">${escapeHtml(k)}</span><span class="v mono">${escapeHtml(String(v))}</span>`).join("");

  $("#settings-ok").textContent = s.restart_needed
    ? "有改动需要重启容器后才生效（标记为「重启后生效」的项）。"
    : "";
}

/* 「DLNA 名称后缀」下面挂一行实时预览：填了会变成什么名字、是不是单独一台。
   这个字段最容易让人误会——改完控制点里没动静，其实是对方按 UDN 缓存了旧记录。 */
function bindSuffixPreview() {
  const input = $('#settings-groups input[data-key="dlna_name_suffix"]');
  if (!input) return;
  const field = input.closest(".field");
  if (!field) return;
  const box = document.createElement("span");
  box.className = "hint suffix-preview";
  field.appendChild(box);
  const update = () => {
    const label = (input.value || "").trim();
    const base = (state.speakers[0] && state.speakers[0].name) || "客厅音响";
    if (!label) {
      box.textContent = `留空 → 控制点里就是「${base}」，和 AirPlay 同名，播放器（如 Music Assistant）会合成一台。`;
      return;
    }
    const sep = " -_·([/|".includes(label[0]) ? "" : " ";
    box.textContent =
      `保存后控制点里显示「${base}${sep}${label}」，是一台独立设备；AirPlay 那台仍叫「${base}」，`
      + "两边就分开了（会换新 UDN，旧记录自动下线）。";
  };
  input.addEventListener("input", update);
  update();
}

function collectSettings() {
  const out = {};
  (state.settings.fields || []).forEach((f) => {
    if (f.type === "bool") {
      const btn = $(`#settings-groups .switch[data-key="${f.key}"]`);
      out[f.key] = btn ? btn.getAttribute("aria-checked") === "true" : false;
      return;
    }
    const el = $(`#settings-groups [data-key="${f.key}"]`);
    if (!el) return;
    // select（MP3 码率）的值是 "160k" 这种字符串，千万别 Number()：
    // Number("160k") 是 NaN，JSON 里变成 null，后端就报「只能是 96k / 128k …」。
    if (f.type === "select" || f.type === "text") {
      out[f.key] = el.value.trim();
      return;
    }
    // 数字框留空就当作「不改」，否则 Number("") = 0 会被后端判成越界
    if (String(el.value).trim() === "") return;
    out[f.key] = Number(el.value);
  });
  return out;
}

$("#btn-settings-save").addEventListener("click", async () => {
  const btn = $("#btn-settings-save");
  btn.disabled = true;
  $("#settings-err").textContent = "";
  $("#settings-ok").textContent = "";
  try {
    const r = await api("/api/settings", { method: "PUT", body: { values: collectSettings() } });
    state.settings = r;
    renderSettings();
    const n = (r.changed || []).length;
    toast(n ? `已保存 ${n} 项设置` : "没有改动", n ? "ok" : "info");
    if (r.changed && (r.changed.includes("dlna_enabled") || r.changed.includes("airplay_enabled")
        || r.changed.includes("dlna_name_suffix"))) {
      await refreshAll();
    }
    if (r.restart_needed) $("#settings-ok").textContent = "已保存。标记「重启后生效」的项需要重启容器。";
    else $("#settings-ok").textContent = "已保存，立即生效。";
  } catch (err) {
    $("#settings-err").textContent = err.message;
    toast(err.message, "err", 5000);
  } finally {
    btn.disabled = false;
  }
});

$("#btn-settings-reset").addEventListener("click", async () => {
  if (!confirm("把所有网页设置恢复成 compose / 默认值？账号密码和音箱不受影响。")) return;
  try {
    const r = await api("/api/settings", { method: "DELETE" });
    state.settings = r;
    renderSettings();
    toast("已恢复默认", "ok");
    await refreshAll();
  } catch (err) {
    $("#settings-err").textContent = err.message;
  }
});

/* ---------------- 系统状态 ---------------- */

async function loadSystem() {
  const kv = $("#sys-kv");
  kv.innerHTML = `<span class="k">加载中…</span><span class="v"></span>`;
  try {
    const s = await api("/api/system");
    const rows = [
      ["版本", s.version],
      ["本机地址", s.public_host],
      ["段文件服务", s.stream_base],
      ["端口", `网页 ${s.ports.web} · 段文件 ${s.ports.stream}`],
      ["ffmpeg", s.ffmpeg.found ? s.ffmpeg.path : "未找到（无法编码，请检查镜像）"],
      ["AirPlay 总开关", s.airplay_enabled === false ? "已关闭（网页设置）" : "开启"],
      ["DLNA", s.dlna && s.dlna.enabled
        ? `运行中 · 端口 ${s.dlna.port} · ${(s.dlna.devices || []).length} 台设备 · 收到 ${s.dlna.ssdp.searches} 次搜索`
          + (s.dlna.retired ? ` · 已下线 ${s.dlna.retired} 台` : "")
        : (s.dlna && s.dlna.error ? s.dlna.error : "已关闭（网页设置或 MIAIR_DLNA=0）")],
      ["SSDP", s.dlna && s.dlna.ssdp ? (s.dlna.ssdp.ok ? `监听 ${s.dlna.ssdp_port}` : "未监听（控制点无法自动发现）") : "—"],
      // 列出本机正在通告的设备名和 UDN：和探针结果对一下，多出来的那台就不是本机发的
      ["广播中的设备", (s.dlna && s.dlna.devices && s.dlna.devices.length)
        ? s.dlna.devices.map((d) => `${d.friendly_name}（${String(d.udn).slice(0, 9)}…）`).join("、")
        : "（无）"],
      ["shairport-sync", s.airplay.found ? s.airplay.binary : "未安装（AirPlay 不可用）"],
      ["stdout 后端", s.airplay.stdout_backend ? "可用" : "不可用"],
      ["运行中的接收器", String(s.airplay.running)],
      ["小米账号", s.xiaomi.logged_in ? "已登录" : (s.xiaomi.has_token ? "有凭据但未生效" : "未登录")],
      ["打断续播", s.interrupt
        ? (s.interrupt.enabled
          ? `开启（每 ${s.interrupt.poll_sec}s 问一次，等 ${s.interrupt.wait_sec}s 后续播，最多 ${s.interrupt.retries} 次）`
          : "已关闭（MIAIR_INTERRUPT_RESUME=0）")
        : "—"],
      ["已添加音箱", String(s.speakers)],
    ];
    kv.innerHTML = rows.map(([k, v]) => `<span class="k">${escapeHtml(k)}</span><span class="v">${escapeHtml(v)}</span>`).join("");
    const notes = [];
    if (!s.ffmpeg.found) notes.push("· 找不到 ffmpeg：所有播放都会失败，容器镜像里应自带。");
    if (s.airplay.hint) notes.push(`· ${s.airplay.hint}`);
    // shairport 反复重启时，把后端记下的真正原因带出来（端口被占 / avahi 没起 / 缺 stdout）
    const apErrs = [];
    (s.airplay.receivers || []).forEach((r) => {
      if (r && r.error && !apErrs.some((x) => x.error === r.error)) {
        apErrs.push({ name: r.name, error: r.error });
      }
    });
    apErrs.forEach((x) => notes.push(`· AirPlay「${x.name}」异常：${x.error}`));
    if (!s.airplay.stdout_backend && s.airplay.found) {
      notes.push("· 现在没有可用的 AirPlay 通道，只能用网页「播放」推直链。");
    }
    if (s.dlna && s.dlna.enabled !== false && s.dlna.ssdp && !s.dlna.ssdp.ok) {
      notes.push("· DLNA 的 SSDP 没起来：1900 端口可能被其它 UPnP 服务占用，控制点将搜不到设备（可用描述地址手动添加）。");
    }
    if (s.dlna && s.dlna.error) notes.push(`· DLNA: ${s.dlna.error}`);
    if (s.dlna && s.dlna.enabled && s.dlna.retired) {
      notes.push(`· 有 ${s.dlna.retired} 台设备已经关掉广播。控制点（Music Assistant / Windows）如果还显示它们，`
        + "点右上「清空旧设备」重发一遍下线通知，或等 max-age（10 分钟）自然过期。"
        + "\n  看名字也能分辨：还写着旧名字「miair-new / miair-new」的是控制点缓存的老记录，删掉重新搜一次即可。");
    }
    if (s.settings && s.settings.restart_needed) {
      notes.push("· 「设置」里有需要重启容器才生效的改动（比如对外地址）。");
    }
    const box = $("#sys-notes");
    box.hidden = notes.length === 0;
    box.textContent = notes.join("\n");
  } catch (err) {
    kv.innerHTML = `<span class="k">读取失败</span><span class="v">${escapeHtml(err.message)}</span>`;
  }
}

$("#btn-sys-refresh").addEventListener("click", loadSystem);

$("#btn-sys-byebye").addEventListener("click", async () => {
  const btn = $("#btn-sys-byebye");
  btn.disabled = true;
  try {
    const r = await api("/api/dlna/byebye", { method: "POST" });
    toast(r.retired
      ? `已对 ${r.retired} 台下线设备重发通知，控制点几秒内会刷掉它们`
      : "没有已下线的设备需要清理", r.retired ? "ok" : "info", 5000);
    await loadSystem();
  } catch (err) {
    toast(err.message, "err", 5000);
  } finally {
    btn.disabled = false;
  }
});

/* ---------------- 运行日志 ---------------- */

async function loadLogs() {
  const box = $("#sys-log");
  const level = $("#log-level").value;
  try {
    const r = await api(`/api/system/logs?limit=300${level ? `&level=${encodeURIComponent(level)}` : ""}`);
    const lines = r.lines || [];
    const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 24;
    box.textContent = lines.length ? lines.join("\n") : "（还没有日志）";
    // 只在用户本来就贴着底部时自动跟随，否则翻历史时会被一直拽回去
    if (atBottom) box.scrollTop = box.scrollHeight;
  } catch (err) {
    box.textContent = `读取日志失败：${err.message}`;
  }
}

$("#btn-log-refresh").addEventListener("click", loadLogs);
$("#log-level").addEventListener("change", loadLogs);

/* ---------------- 启动 ---------------- */

(async function boot() {
  try {
    const me = await api("/api/auth/me");
    if (me.authenticated) {
      state.me = { username: me.username };
      showApp();
    } else {
      showLogin();
    }
  } catch (_) {
    showLogin();
  }
})();
