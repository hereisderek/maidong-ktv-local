const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => document.querySelectorAll(selector);
const uiState = {
  page: 1, query: "", searchMode: "song", busy: false,
  hotPage: 1, hotPageSize: 10, hotBusy: false,
  localPage: 1, localQuery: "", localBusy: false, localLoaded: false,
  visible: true, connected: false, eqEnabled: false,
  equalizer: null, searchAbort: null, searchKey: ""
};

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"
  }[char]));
}

function setConnected(connected) {
  uiState.connected = connected;
  $("#offline").classList.toggle("hidden", connected);
  // 明示這支手機控制的是哪一台播放端。優先顯示播放端自己回報的區網位址，
  // 避免用到 localhost 這類手機根本連不上的位址。
  const target = playerInfo && playerInfo.address
    ? `${playerInfo.host} · ${playerInfo.address}:${playerInfo.port}`
    : location.host;
  $("#connection").innerHTML = connected
    ? `<span></span>已连接 ${escapeHtml(target)}`
    : "<span></span>正在连接麦动 KTV…";
}

/** 問播放端「你是哪一台」：拿到 hostname 與手機該連的區網位址。 */
let playerInfo = null;
async function loadPlayerInfo() {
  try {
    const response = await fetch("/api/v1/server", { cache: "no-store" });
    const info = await response.json();
    if (info && info.ok) playerInfo = info;
  } catch (_) { /* 舊版伺服器沒有這支 API，退回顯示連線位址 */ }
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    cache: "no-store",
    headers: { "Content-Type": "application/json" },
    ...options
  });
  const data = await response.json();
  if (!response.ok || data.ok === false) throw new Error(data.error || "操作失败");
  setConnected(true);
  return data;
}

function toast(text) {
  const element = $("#toast");
  element.textContent = text;
  element.classList.add("show");
  window.setTimeout(() => element.classList.remove("show"), 1600);
}

function songRow(song, queue = false, current = false, index = 0, ranking = false, deletable = false) {
  const number = current ? "♪" : String(index + 1).padStart(2, "0");
  const actions = queue && !current
    ? '<button class="top">置顶</button><button class="delete" aria-label="删除">×</button>'
    : !queue ? '<button class="order">点歌</button>' + (deletable ? '<button class="delete del-local" aria-label="删除">×</button>' : "") : "";
  return `<div class="song${ranking && index < 3 ? " podium" : ""}" data-id="${escapeHtml(song.id)}">
    <div class="song-index">${number}</div>
    <div class="info">${current ? '<span class="playing">正在播放</span>' : ""}<b>${escapeHtml(song.title)}</b><p>${escapeHtml(song.singer)}${song.language ? " · " + escapeHtml(song.language) : ""}</p></div>
    ${actions}
  </div>`;
}

function openPage(name) {
  $$("nav button,.page").forEach((element) => element.classList.remove("active"));
  $(`nav button[data-page="${name}"]`)?.classList.add("active");
  $("#" + name)?.classList.add("active");
  if (name === "queue") loadQueue();
  if (name === "search") updateCloudVisibility();
  if (name === "local" && !uiState.localLoaded) { uiState.localLoaded = true; loadLocal(true); }
  if (name === "search" && !$("#hotList").children.length) loadHot(1);
  if (name === "youtube") loadYoutubeStatus();
}

async function refresh() {
  try {
    const data = await api("/api/v1/state");
    const current = data.current || {};
    const count = data.queueSize || 0;
    $("#nowTitle").textContent = current.title || "暂无歌曲";
    $("#nowSinger").textContent = current.singer || "请先点一首喜欢的歌";
    $("#queueBadge b").textContent = count;
    $("#navCount").textContent = count;
    $("#navCount").classList.toggle("hidden", count === 0);
    $("#playButton span:last-child").textContent = data.playing ? "暂停" : "继续";
    $("#playButton").dataset.action = data.playing ? "pause" : "resume";
    $("#playButton .control-icon").textContent = data.playing ? "Ⅱ" : "▶";
    $("#musicVolume").value = data.musicVolume ?? 85;
    $("#micVolume").value = data.micVolume ?? 70;
    $("#musicValue").textContent = data.musicVolume ?? 85;
    // 麦克风音量由功放/混音器硬件调节(滑杆已禁用), 仅保留显示值。
    const micHw = $("#micValue");
    if (micHw) micHw.textContent = data.micVolume ?? 70;
    $("#original").classList.toggle("active", data.vocalMode === "original");
    $("#accompany").classList.toggle("active", data.vocalMode !== "original");
    $("#nextSong").textContent = data.next?.title || "队列为空";
    // 「已點」/「本地」頁開著時，清單要跟著變動自動重載（不然只有切頁那一刻才載入一次）
    const queueSignature = `${data.current?.id || ""}|${count}`;
    if (queueSignature !== uiState.queueSignature) {
      uiState.queueSignature = queueSignature;
      if ($("#queue")?.classList.contains("active")) loadQueue();
      // 本地頁：歌播完/被切掉後，「已点」按鈕要恢復成「点歌」
      if ($("#local")?.classList.contains("active")) loadLocal(true);
    }
    // 均衡器卡片默认收起: 收起时跳过 DOM 更新(避免每秒轮询重绘), 展开时再渲染一次。
    uiState.equalizer = data.equalizer;
    if (!$("#eqBody")?.classList.contains("hidden")) renderEqualizer(data.equalizer);
  } catch (_) {
    setConnected(false);
  }
}

// ─── 均衡器（与设备端 KtvEqualizer 同步，频段由设备真实能力决定）───
function renderEqualizer(eq) {
  if (!eq) return;
  uiState.eqEnabled = !!eq.enabled;
  const state = $("#eqState");
  if (state) state.textContent = eq.enabled ? (eq.preset || "自定义") : "已关闭";
  const toggle = $("#eqToggle");
  if (toggle) {
    toggle.textContent = eq.enabled ? "关闭均衡器" : "开启均衡器";
    toggle.classList.toggle("active", !!eq.enabled);
  }
  const hint = $("#eqHint");
  if (hint) {
    hint.textContent = eq.globalMix
      ? "当前作用于全局混音（会影响本机所有声音）"
      : "均衡器作用于本机播放输出，不改动系统音量";
  }
  const bands = Array.isArray(eq.bands) ? eq.bands : [];
  const container = $("#eqBands");
  if (container && container.childElementCount !== bands.length) {
    container.innerHTML = bands.map((band, index) => `<div class="eq-band"><span>${escapeHtml(band.label)}Hz</span><b><em id="eqValue${index}">${Number(band.level).toFixed(1)}</em>dB</b><input id="eqBand${index}" type="range" min="${eq.minDb}" max="${eq.maxDb}" step="1" value="${band.level}"></div>`).join("");
    bands.forEach((band, index) => {
      const input = $("#eqBand" + index);
      if (!input) return;
      attachThumbOnlyDrag(input);
      input.addEventListener("input", () => {
        const value = $("#eqValue" + index);
        if (value) value.textContent = Number(input.value).toFixed(1);
      });
      input.addEventListener("change", () => updateEqualizer({ levels: currentEqLevels() }));
    });
  } else if (container) {
    bands.forEach((band, index) => {
      const input = $("#eqBand" + index);
      // 正在拖动的那根滑杆不要被轮询覆盖。
      if (input && document.activeElement !== input) input.value = band.level;
      const value = $("#eqValue" + index);
      if (value) value.textContent = Number(band.level).toFixed(1);
    });
  }
  const presets = Array.isArray(eq.presets) ? eq.presets : [];
  const presetBox = $("#eqPresets");
  if (presetBox && presetBox.childElementCount !== presets.length) {
    presetBox.innerHTML = presets.map((name) => `<button type="button" class="eq-preset" data-preset="${escapeHtml(name)}">${escapeHtml(name)}</button>`).join("");
    presetBox.querySelectorAll(".eq-preset").forEach((button) => {
      button.addEventListener("click", () => updateEqualizer({ preset: button.dataset.preset }));
    });
  }
  presetBox?.querySelectorAll(".eq-preset").forEach((button) => {
    button.classList.toggle("active", button.dataset.preset === eq.preset);
  });
}

function currentEqLevels() {
  return Array.from($$("#eqBands input[type=range]")).map((input) => Number(input.value));
}

/**
 * 触控优化：滑块必须按住「控件点（滑块）」才能拖动，点轨道空白处不跳变数值。
 *
 * `<input type="range">` 默认点轨道任意位置都会跳值并开始拖动；这里在指针按下时先做
 * 命中判断 —— 命中滑块才放行浏览器原生拖动，否则 preventDefault 拦掉这次手势。
 * 只有粘性标记滑块处于按下状态时才放行，手指移出轨道仍可继续拖动（由原生处理）。
 */
function attachThumbOnlyDrag(input) {
  if (!input || input.dataset.thumbOnly === "1") return;
  input.dataset.thumbOnly = "1";
  const blocked = (event) => {
    const rect = input.getBoundingClientRect();
    const point = event.touches && event.touches.length ? event.touches[0] : event;
    const x = point.clientX;
    const y = point.clientY;
    // 粗略还原轨道几何：控件左右各留半个滑块宽度。
    const thumb = 32;
    const trackLeft = rect.left + thumb / 2;
    const trackRight = rect.right - thumb / 2;
    const span = trackRight - trackLeft;
    if (span <= 0 || y < rect.top - thumb || y > rect.bottom + thumb) return true;
    const min = Number(input.min || 0);
    const max = Number(input.max || 100);
    const ratio = (Number(input.value) - min) / (max - min || 1);
    const thumbX = trackLeft + ratio * span;
    // 命中滑块（含手指触控容差）→ 放行拖动；否则拦掉，避免点轨道跳值。
    return Math.abs(x - thumbX) > Math.max(thumb, 26);
  };
  const guard = (event) => { if (blocked(event)) event.preventDefault(); };
  input.addEventListener("pointerdown", guard, { passive: false });
  input.addEventListener("touchstart", guard, { passive: false });
  input.addEventListener("mousedown", guard);
}

async function updateEqualizer(values) {
  try {
    await api("/api/v1/player/equalizer", { method: "PATCH", body: JSON.stringify(values) });
    await refresh();
  } catch (error) { toast(error.message); }
}

async function playerAction(action) {
  try {
    await api("/api/v1/player/actions", { method: "POST", body: JSON.stringify({ action }) });
    await refresh();
  } catch (error) { toast(error.message); }
}

async function updateAudio(values) {
  try {
    await api("/api/v1/player/audio", { method: "PATCH", body: JSON.stringify(values) });
    await refresh();
  } catch (error) { toast(error.message); }
}

async function search(reset = true) {
  if (reset) {
    const nextQuery = $("#query").value.trim();
    if (!nextQuery) {
      toast(`请输入${uiState.searchMode === "singer" ? "歌手" : "歌曲"}名称`);
      $("#query").focus();
    updateCloudVisibility();
      return;
    }
    // 同一关键词+同一搜索方式且结果已渲染 → 不重复请求设备(设备端也要查 1GB 曲库)。
    const key = `${uiState.searchMode}|${nextQuery}`;
    if (key === uiState.searchKey && $("#results").childElementCount) {
      $("#searchResultBlock").scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    uiState.page = 1;
    uiState.query = nextQuery;
    uiState.searchKey = key;
    $("#results").innerHTML = "";
    $("#searchResultBlock").classList.remove("hidden");
    $("#resultTitle").textContent = uiState.searchMode === "singer" ? "歌手搜索结果" : "歌曲搜索结果";
    $("#resultSummary").textContent = `正在搜索“${uiState.query}”`;
    $("#more").classList.add("hidden");
    if (uiState.searchAbort) uiState.searchAbort.abort();
    uiState.searchAbort = new AbortController();
  }
  const signal = uiState.searchAbort ? uiState.searchAbort.signal : undefined;
  const requestedPage = uiState.page;
  uiState.busy = true;
  try {
    const data = await api(`/api/v1/songs?q=${encodeURIComponent(uiState.query)}&type=${uiState.searchMode}&scope=all&page=${requestedPage}&pageSize=20`, { signal });
    const rows = (data.songs || []).map((song, index) => songRow(song, false, false, (requestedPage - 1) * 20 + index)).join("");
    if (rows) $("#results").insertAdjacentHTML("beforeend", rows);
    else if (reset) $("#results").innerHTML = '<div class="empty">没有找到相关歌曲<br><small>请更换关键词后重试</small></div>';
    $("#resultSummary").textContent = `“${uiState.query}”${data.hasMore ? "，还有更多" : ""}`;
    $("#more").classList.toggle("hidden", !data.hasMore);
    uiState.page = requestedPage + 1;
    // 预热下一页: 设备端会把它缓存下来, 用户点「更多」时基本瞬时。
    if (requestedPage === 1 && data.hasMore) {
      window.setTimeout(() => {
        api(`/api/v1/songs?q=${encodeURIComponent(uiState.query)}&type=${uiState.searchMode}&scope=all&page=2&pageSize=20`)
          .catch(() => {});
      }, 500);
    }
  } catch (error) {
    // 被下一次搜索取消属于正常情况, 不弹提示。
    if (error && error.name !== "AbortError") toast(error.message);
  } finally { uiState.busy = false; }
}

async function loadLocal(reset = true) {
  if (uiState.localBusy) return;
  if (reset) {
    uiState.localPage = 1;
    uiState.localQuery = $("#localQuery").value.trim();
    $("#localResults").innerHTML = "";
    $("#localMore").classList.add("hidden");
    $("#localCountLabel").textContent = "正在加载…";
  }
  const page = uiState.localPage;
  uiState.localBusy = true;
  try {
    const q = uiState.localQuery ? `&q=${encodeURIComponent(uiState.localQuery)}` : "";
    const data = await api(`/api/v1/songs?scope=local${q}&type=song&page=${page}&pageSize=20`);
    const rows = (data.songs || []).map((song, index) => songRow(song, false, false, (page - 1) * 20 + index, false, true)).join("");
    if (rows) $("#localResults").insertAdjacentHTML("beforeend", rows);
    else if (reset) {
      // 主要就是 songs\（程式資料夾下）；其他 libraryRoots 有設定時才附註
      const songsDir = data.songsDir || "songs";
      const others = (Array.isArray(data.roots) ? data.roots : []).filter((root) => root !== data.songsDir);
      const otherText = others.length
        ? `<br><small>其他曲庫位置（config.json 的 libraryRoots）：<br>${others.map((root) => `<code>${escapeHtml(root)}</code>`).join("<br>")}</small>`
        : "";
      $("#localResults").innerHTML = `<div class="empty">本地还没有歌曲<br><small>把 .mp4 影片放進 <b>songs</b> 資料夾：<br><code>${escapeHtml(songsDir)}</code>${otherText}<br>放好後按下面的按鈕</small><button id="rescanLocal" class="more" style="margin-top:14px">重新扫描曲库</button></div>`;
      $("#rescanLocal")?.addEventListener("click", async (event) => {
        const btn = event.currentTarget;
        btn.disabled = true;
        btn.textContent = "扫描中…";
        try {
          await api("/api/v1/library/rescan", { method: "POST" });
          toast("已重新扫描");
          loadLocal(true);
        } catch (error) {
          btn.disabled = false;
          btn.textContent = "重新扫描曲库";
          toast(error.message);
        }
      });
    }
    if (typeof data.localCount === "number") {
      $("#localCountLabel").textContent = `${data.localCount} 首`;
    }
    $("#localMore").classList.toggle("hidden", !data.hasMore);
    uiState.localPage = page + 1;
  } catch (error) {
    toast(error.message);
    if (reset) $("#localCountLabel").textContent = "加载失败";
  } finally { uiState.localBusy = false; }
}

async function loadHot(page) {
  if (uiState.hotBusy || page < 1) return;
  uiState.hotBusy = true;
  $("#hotPrev").disabled = true;
  $("#hotNext").disabled = true;
  $("#hotSummary").textContent = "正在加载…";
  try {
    const data = await api(`/api/v1/hot?page=${page}&pageSize=${uiState.hotPageSize}`);
    uiState.hotPage = data.page || page;
    const songs = data.songs || [];
    $("#hotList").innerHTML = songs.map((song, index) =>
      songRow(song, false, false, (uiState.hotPage - 1) * uiState.hotPageSize + index, true)
    ).join("") || '<div class="empty compact">暂无热歌排行</div>';
    $("#hotPage").textContent = `第 ${uiState.hotPage} 页`;
    $("#hotSummary").textContent = songs.length ? `第 ${(uiState.hotPage - 1) * uiState.hotPageSize + 1}-${(uiState.hotPage - 1) * uiState.hotPageSize + songs.length} 名` : "暂无数据";
    $("#hotPrev").disabled = !data.hasPrevious;
    $("#hotNext").disabled = !data.hasMore;
    if (page > 1) $("#hot").scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (error) {
    $("#hotList").innerHTML = '<div class="empty compact">热歌排行加载失败</div>';
    $("#hotSummary").textContent = "请点击翻页重试";
    $("#hotPrev").disabled = uiState.hotPage <= 1;
    $("#hotNext").disabled = false;
    toast(error.message);
  } finally { uiState.hotBusy = false; }
}

async function loadQueue() {
  try {
    const data = await api("/api/v1/queue");
    const queue = data.queue || [];
    $("#queueCount").textContent = `${queue.length} 首`;
    $("#queueList").innerHTML = queue.map((song, index) => songRow(song, true, index === 0, index)).join("") || '<div class="empty">还没有点歌<br><small>去曲库选一首喜欢的歌吧</small></div>';
  } catch (error) { toast(error.message); }
}

// ─── 云端曲库浏览：分类 → 歌手 → 歌曲 ───
// 音乐库（data\muse.db）由 cloud 模块提供，伺服器没这个档案时整块会显示不可用。
const cloudState = {
  catsLoaded: false, view: "cats", sort: "hot", area: "", type: "", label: "",
  singerId: "", singerName: "", page: 1, total: 0,
};

function updateCloudVisibility() {
  const block = $("#cloudBlock");
  if (!block) return;
  const singerMode = uiState.searchMode === "singer";
  block.classList.toggle("hidden", !singerMode);
  // 歌手模式只顯示分類＋歌手清單，熱歌排行收起來（歌曲模式才顯示）
  const hot = $("#hot");
  if (hot) hot.classList.toggle("hidden", singerMode);
  if (singerMode) loadCloudCategories();
}

async function loadCloudCategories() {
  if (cloudState.catsLoaded) return;
  const box = $("#cloudCats");
  if (!box) return;
  try {
    const data = await api("/api/v1/cloud/categories");
    if (!data.ok) throw new Error(data.error || "unavailable");
    cloudState.catsLoaded = true;
    $("#cloudSummary").textContent = `${data.categories.length} 个分类`;
    box.innerHTML = data.categories.map((c) =>
      `<button type="button" class="cloud-cat" data-area="${escapeHtml(c.area)}" data-type="${escapeHtml(c.type)}" data-label="${escapeHtml(c.label)}">${escapeHtml(c.label)}<i>${c.count}</i></button>`,
    ).join("");
  } catch (_) {
    box.innerHTML = '<p class="cloud-empty">云端曲库不可用（需要 data/muse.db）</p>';
  }
}

function renderCloudPager() {
  const pages = Math.max(1, Math.ceil(cloudState.total / 30));
  $("#cloudPage").textContent = `第 ${cloudState.page} / ${pages} 页`;
  $("#cloudPrev").disabled = cloudState.page <= 1;
  $("#cloudNext").disabled = cloudState.page >= pages;
}

async function loadCloudSingers(area, type, label, page = 1, keyword = cloudState.keyword || "") {
  try {
    const data = await api(`/api/v1/cloud/singers?area=${encodeURIComponent(area)}&type=${encodeURIComponent(type)}&sort=${cloudState.sort}&page=${page}&q=${encodeURIComponent(keyword || "")}`);
    if (!data.ok) throw new Error(data.error || "unavailable");
    if (data.sort !== cloudState.sort) {
      // 統計檔還沒好時後端會退回熱度
      cloudState.sort = data.sort;
      $$("#cloudSort button").forEach((item) => item.classList.toggle("active", item.dataset.sort === data.sort));
      if (!data.countsReady) toast("歌曲数统计中，暂用热度排序");
    }
    cloudState.view = "singers";
    cloudState.area = area; cloudState.type = type; cloudState.label = label;
    cloudState.page = data.page; cloudState.total = data.total;
    $("#cloudPanel").classList.remove("hidden");
    cloudState.keyword = keyword || "";
    $("#cloudPanelTitle").textContent = `${label || "全部"}${cloudState.keyword ? " · " + cloudState.keyword : ""} · 歌手 ${data.total}`;
    $("#cloudSort").classList.remove("hidden");
    renderCloudPager();
    $("#cloudList").innerHTML = data.singers.map((s) =>
      `<div class="song cloud-singer" data-singer-id="${escapeHtml(s.id)}" data-singer-name="${escapeHtml(s.name)}">
        <div class="song-index">♪</div>
        <div class="info"><b>${escapeHtml(s.name)}</b><p>${escapeHtml([s.area, s.type].filter(Boolean).join(" · "))}${s.song_count ? " · " + s.song_count + " 首" : ""}</p></div>
        <button class="order">看歌曲</button>
      </div>`).join("") || '<p class="cloud-empty">没有歌手</p>';
  } catch (error) { toast(error.message); }
}

function cloudTurnPage(delta) {
  const page = cloudState.page + delta;
  if (page < 1) return;
  if (cloudState.view === "singers") loadCloudSingers(cloudState.area, cloudState.type, cloudState.label, page);
  else if (cloudState.view === "songs") loadCloudSongs(cloudState.singerId, cloudState.singerName, page);
}

$("#cloudCats")?.addEventListener("click", (event) => {
  const button = event.target.closest(".cloud-cat");
  if (!button) return;
  loadCloudSingers(button.dataset.area || "", button.dataset.type || "", button.dataset.label || "", 1);
});
$("#cloudList")?.addEventListener("click", (event) => {
  const orderButton = event.target.closest(".cloud-order");
  if (orderButton) { orderCloudSong(orderButton); return; }
  const row = event.target.closest(".cloud-singer");
  if (!row) return;
  loadCloudSongs(row.dataset.singerId, row.dataset.singerName, 1);
});
const pendingCloudOrders = new Map();   // songId -> jobId

async function pollCloudJobs() {
  if (!pendingCloudOrders.size) return;
  try {
    const data = await api("/api/v1/cloud/jobs");
    for (const job of data.jobs || []) {
      if (!pendingCloudOrders.has(job.songId)) continue;
      const button = [...document.querySelectorAll(".cloud-order")]
        .find((item) => item.dataset.songId === job.songId);
      if (job.status === "done") {
        pendingCloudOrders.delete(job.songId);
        if (button) { button.textContent = "已点"; button.disabled = true; }
        toast(`${job.title} 已加入歌单`);
        refresh();
      } else if (job.status === "failed") {
        pendingCloudOrders.delete(job.songId);
        if (button) { button.textContent = "重试"; button.disabled = false; }
        toast(`下载失败：${job.error || "未知错误"}`);
      } else if (button) {
        button.textContent = job.progress ? `${job.progress}%` : "下载中";
      }
    }
  } catch (_) { /* 忽略，下一輪再試 */ }
  window.setTimeout(pollCloudJobs, 1500);
}

async function orderCloudSong(button) {
  const songId = button.dataset.songId;
  if (!songId || pendingCloudOrders.has(songId)) return;
  button.disabled = true;
  button.textContent = "…";
  try {
    const data = await api(`/api/v1/cloud/songs/${encodeURIComponent(songId)}/order`, { method: "POST" });
    if (!data.ok) throw new Error(data.error || "下单失败");
    pendingCloudOrders.set(songId, data.job?.id || "job");
    button.textContent = "下载中";
    toast("开始下载，抓好会自动加入歌单");
    pollCloudJobs();
  } catch (error) {
    button.disabled = false;
    button.textContent = "点歌";
    toast(error.message);
  }
}
$("#cloudSort")?.addEventListener("click", (event) => {
  const button = event.target.closest("button[data-sort]");
  if (!button) return;
  cloudState.sort = button.dataset.sort || "hot";
  $$("#cloudSort button").forEach((item) => item.classList.toggle("active", item === button));
  loadCloudSingers(cloudState.area, cloudState.type, cloudState.label, 1);
});
$("#cloudPrev")?.addEventListener("click", () => cloudTurnPage(-1));
$("#cloudNext")?.addEventListener("click", () => cloudTurnPage(1));
async function loadCloudSongs(singerId, name, page = 1) {
  try {
    const data = await api(`/api/v1/cloud/singers/${encodeURIComponent(singerId)}/songs?page=${page}`);
    if (!data.ok) throw new Error(data.error || "unavailable");
    cloudState.view = "songs";
    cloudState.singerId = singerId; cloudState.singerName = name;
    cloudState.page = data.page; cloudState.total = data.total;
    $("#cloudPanel").classList.remove("hidden");
    $("#cloudPanelTitle").textContent = `${name} · 云端歌曲 ${data.total}`;
    $("#cloudSort").classList.add("hidden");
    renderCloudPager();
    $("#cloudList").innerHTML = data.songs.map((s) =>
      `<div class="song cloud-song-row">
        <div class="song-index">♪</div>
        <div class="info"><b>${escapeHtml(s.name)}</b><p>${escapeHtml(s.singer_names || name)}${s.lang ? " · " + escapeHtml(s.lang) : ""}</p></div>
        <button class="order cloud-order" data-song-id="${escapeHtml(s.id)}" data-song-title="${escapeHtml(s.name)}">点歌</button>
      </div>`).join("") || '<p class="cloud-empty">这位歌手在云端没有歌曲</p>';
  } catch (error) { toast(error.message); }
}


document.addEventListener("click", async (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  if (button.dataset.page) openPage(button.dataset.page);
  if (button.dataset.action) playerAction(button.dataset.action);
  if (button.dataset.vocal) updateAudio({ vocalMode: button.dataset.vocal });
  if (button.dataset.searchMode) {
    uiState.searchMode = button.dataset.searchMode;
    $$('[data-search-mode]').forEach((item) => item.classList.toggle("active", item === button));
    $("#query").placeholder = uiState.searchMode === "singer" ? "输入歌手名或拼音" : "输入歌曲名或拼音";
    $("#query").value = "";
    $("#results").innerHTML = "";
    $("#searchResultBlock").classList.add("hidden");
    $("#more").classList.add("hidden");
    $("#query").focus();
    updateCloudVisibility();
  }
  if (button.classList.contains("del-local")) {
    event.preventDefault();
    const row = button.closest(".song");
    if (!row) return;
    // 兩段式確認：第一次點變「確定?」，3 秒內再點才真的刪。
    // 不用 window.confirm —— 有些手機瀏覽器/內嵌 WebView 會靜默封鎖它（按了完全沒反應）。
    if (!button.dataset.armed) {
      button.dataset.armed = "1";
      button.textContent = "確定?";
      button.classList.add("armed");
      window.setTimeout(() => {
        if (!button.isConnected || !button.dataset.armed) return;
        button.dataset.armed = "";
        button.textContent = "×";
        button.classList.remove("armed");
      }, 3000);
      return;
    }
    button.dataset.armed = "";
    button.textContent = "…";
    button.classList.remove("armed");
    try {
      await api("/api/v1/songs/" + encodeURIComponent(row.dataset.id), { method: "DELETE" });
      row.remove();
      toast("已删除");
      refresh();
    } catch (error) {
      button.textContent = "×";
      toast(error.message);
    }
    return;
  }
  const row = button.closest(".song");
  if (row && button.classList.contains("order")) {
    try {
      await api("/api/v1/queue", { method: "POST", body: JSON.stringify({ songId: row.dataset.id }) });
      button.textContent = "已点"; button.disabled = true; toast("已加入歌单"); refresh();
    } catch (error) { toast(error.message); }
  }
  if (row && button.classList.contains("top")) {
    try {
      await api("/api/v1/queue/" + encodeURIComponent(row.dataset.id), { method: "PATCH", body: "{}" });
      toast("已置顶为下一首"); loadQueue();
    } catch (error) { toast(error.message); }
  }
  if (row && button.classList.contains("delete")) {
    try {
      await api("/api/v1/queue/" + encodeURIComponent(row.dataset.id), { method: "DELETE" });
      toast("已从歌单移除"); loadQueue(); refresh();
    } catch (error) { toast(error.message); }
  }
});

$("#searchForm").addEventListener("submit", (event) => {
  event.preventDefault();
  // 歌手模式：搜的是雲端曲庫的歌手（有選分類就只搜該分類）
  if (uiState.searchMode === "singer") {
    loadCloudSingers(cloudState.area, cloudState.type, cloudState.label, 1, $("#query").value.trim());
    return;
  }
  search();
});
$("#more").addEventListener("click", () => search(false));
$("#hotPrev").addEventListener("click", () => loadHot(uiState.hotPage - 1));
$("#hotNext").addEventListener("click", () => loadHot(uiState.hotPage + 1));
// 本地歌曲頁: 列出 / 搜尋已推到電視的檔案
$("#localForm").addEventListener("submit", (event) => { event.preventDefault(); loadLocal(true); });
$("#localMore").addEventListener("click", () => loadLocal(false));
// 音乐音量可调; 麦克风音量由功放硬件控制, 不再向设备发送无效果请求。
attachThumbOnlyDrag($("#musicVolume"));
$("#musicVolume").addEventListener("input", (event) => { $("#musicValue").textContent = event.target.value; });
$("#musicVolume").addEventListener("change", (event) => updateAudio({ musicVolume: Number(event.target.value) }));
// 均衡器入口(与设备端弹窗等价): 开关 / 恢复标准
$("#eqToggle")?.addEventListener("click", () => updateEqualizer({ enabled: !uiState.eqEnabled }));
$("#eqReset")?.addEventListener("click", () => updateEqualizer({ preset: "标准" }));
// 均衡器文字栏作为折叠按钮: 默认收起; 展开后在同一次页面会话内保持, 重新加载页面回到收起态。
$("#eqCollapse")?.addEventListener("click", () => {
  const body = $("#eqBody");
  if (!body) return;
  const collapsed = body.classList.toggle("hidden");
  $("#eqCollapse").setAttribute("aria-expanded", collapsed ? "false" : "true");
  // 展开时补一次渲染(收起期间轮询跳过了 EQ 的 DOM 更新)。
  if (!collapsed) renderEqualizer(uiState.equalizer);
});
document.addEventListener("visibilitychange", () => { uiState.visible = !document.hidden; if (uiState.visible) refresh(); });
// 搜索进行中暂停状态轮询: 避免与设备端 1GB 曲库查询抢 I/O。
window.setInterval(() => { if (uiState.visible && !uiState.busy) refresh(); }, 1000);
// 「已點」頁開著時，每 3 秒也重抓一次清單（涵蓋置顶/重排這類不改變數量的操作）
window.setInterval(() => {
  if (!uiState.visible) return;
  if ($("#queue")?.classList.contains("active")) loadQueue();
}, 3000);
refresh();
loadHot(1);
// 深連結：?page=local / queue / search 直接開那一頁（也方便用瀏覽器檢查）
try {
  const wantPage = new URLSearchParams(location.search).get("page");
  if (wantPage && ["remote", "search", "local", "queue"].includes(wantPage)) openPage(wantPage);
} catch (_) {}
loadPlayerInfo();












// ─── 云点播（YouTube 数据源，可开关）───
const ytState = { enabled: false, available: true, loaded: false, busy: false };
const pendingYtOrders = new Map();   // videoId -> true

function fmtDuration(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  const m = Math.floor(s / 60);
  return `${m}:${String(s % 60).padStart(2, "0")}`;
}

function renderYoutubeState() {
  const toggle = $("#ytToggle");
  toggle.setAttribute("aria-checked", ytState.enabled ? "true" : "false");
  $("#ytBody").classList.toggle("hidden", !ytState.enabled);
  $("#ytSummary").textContent = ytState.enabled ? "已开启" : "已关闭";
  $("#ytHint").textContent = !ytState.enabled ? "开启后可搜索 YouTube 并点播"
    : ytState.available ? "搜到的歌曲会先下载到电脑，再自动加入歌单"
    : "未找到 yt-dlp，请放到 yt-dlp\\yt-dlp.exe";
}

async function loadYoutubeStatus() {
  try {
    const data = await api("/api/v1/youtube/status");
    ytState.enabled = !!data.enabled;
    ytState.available = data.available !== false;
    ytState.loaded = true;
    renderYoutubeState();
  } catch (error) { toast(error.message); }
}

$("#ytToggle").addEventListener("click", async () => {
  const toggle = $("#ytToggle");
  toggle.disabled = true;
  try {
    const data = await api("/api/v1/youtube/enabled", { method: "POST", body: JSON.stringify({ enabled: !ytState.enabled }) });
    ytState.enabled = !!data.enabled;
    ytState.available = data.available !== false;
    renderYoutubeState();
    toast(ytState.enabled ? "YouTube 云点播已开启" : "YouTube 云点播已关闭");
  } catch (error) { toast(error.message); }
  toggle.disabled = false;
});

async function searchYoutube() {
  const query = $("#ytQuery").value.trim();
  if (!query || ytState.busy) return;
  ytState.busy = true;
  $("#ytCount").textContent = "搜索中…";
  $("#ytResults").innerHTML = "";
  try {
    const data = await api(`/api/v1/youtube/search?q=${encodeURIComponent(query)}`);
    const songs = data.songs || [];
    $("#ytCount").textContent = songs.length ? `${songs.length} 个结果` : "";
    $("#ytResults").innerHTML = songs.map((song) =>
      `<div class="song yt-song" data-video-id="${escapeHtml(song.id)}" data-title="${escapeHtml(song.title)}" data-channel="${escapeHtml(song.channel)}">
        <img class="yt-thumb" loading="lazy" alt="" src="${escapeHtml(song.thumbnail)}">
        <div class="info"><b>${escapeHtml(song.title)}</b><p>${escapeHtml(song.channel)}${song.duration ? " · " + fmtDuration(song.duration) : ""}</p></div>
        <button class="order yt-order">点歌</button>
      </div>`).join("") || '<p class="yt-note">没有找到相关视频</p>';
  } catch (error) {
    $("#ytCount").textContent = "";
    $("#ytResults").innerHTML = `<p class="yt-note">${escapeHtml(error.message)}</p>`;
    // 在别的设备上被关掉了：同步开关状态
    if (/已关闭/.test(error.message)) loadYoutubeStatus();
  }
  ytState.busy = false;
}
$("#ytForm").addEventListener("submit", (event) => { event.preventDefault(); searchYoutube(); });

$("#ytResults").addEventListener("click", async (event) => {
  const button = event.target.closest(".yt-order");
  if (!button) return;
  const row = button.closest(".yt-song");
  const videoId = row.dataset.videoId;
  if (pendingYtOrders.has(videoId)) return;
  button.disabled = true;
  button.textContent = "…";
  try {
    await api("/api/v1/youtube/order", { method: "POST", body: JSON.stringify({ id: videoId, title: row.dataset.title, channel: row.dataset.channel }) });
    pendingYtOrders.set(videoId, true);
    button.textContent = "下载中";
    toast("开始下载，抓好会自动加入歌单");
    pollYoutubeJobs();
  } catch (error) {
    button.disabled = false;
    button.textContent = "点歌";
    toast(error.message);
  }
});

let ytPolling = false;
async function pollYoutubeJobs() {
  if (ytPolling || !pendingYtOrders.size) return;
  ytPolling = true;
  try {
    while (pendingYtOrders.size) {
      const data = await api("/api/v1/youtube/jobs");
      for (const job of data.jobs || []) {
        if (!pendingYtOrders.has(job.videoId)) continue;
        const button = [...document.querySelectorAll(".yt-song")]
          .find((row) => row.dataset.videoId === job.videoId)?.querySelector(".yt-order");
        if (job.status === "done") {
          pendingYtOrders.delete(job.videoId);
          if (button) { button.textContent = "已点"; button.disabled = true; }
          toast(`${job.title} 已加入歌单`);
          refresh();
        } else if (job.status === "failed") {
          pendingYtOrders.delete(job.videoId);
          if (button) { button.textContent = "重试"; button.disabled = false; }
          toast(`下载失败：${job.error || "未知错误"}`);
        } else if (button) {
          button.textContent = job.progress ? `${job.progress}%` : "下载中";
        }
      }
      await new Promise((resolve) => window.setTimeout(resolve, 1500));
    }
  } catch (_) { /* 下一次點歌會再啟動輪詢 */ }
  ytPolling = false;
}
