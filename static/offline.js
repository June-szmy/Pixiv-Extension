/* 离线版 Pixiv 前端控制器（独立模块） */
(function (global) {
  "use strict";

  const SORT_PREF_KEY = "piext_offline_sort";
  const VALID_SORTS = new Set(["created", "downloaded", "bookmark", "pages"]);
  const VALID_ORDERS = new Set(["asc", "desc"]);
  const VALID_ARTIST_SORTS = new Set(["works", "recent", "name"]);

  function readStoredSortPrefs() {
    try {
      const raw = JSON.parse(global.localStorage.getItem(SORT_PREF_KEY) || "null");
      if (!raw || typeof raw !== "object") return {};
      const out = {};
      if (VALID_SORTS.has(raw.sort)) out.sort = raw.sort;
      if (VALID_ORDERS.has(raw.order)) out.order = raw.order;
      if (VALID_ARTIST_SORTS.has(raw.artistSort)) out.artistSort = raw.artistSort;
      if (VALID_ORDERS.has(raw.artistOrder)) out.artistOrder = raw.artistOrder;
      return out;
    } catch (_) {
      return {}; /* 坏数据或无痕模式禁存，忽略 */
    }
  }

  function loadSortPrefs() {
    return Object.assign(
      { sort: "created", order: "desc", artistSort: "works", artistOrder: "desc" },
      readStoredSortPrefs(),
    );
  }

  function saveSortPrefs() {
    try {
      global.localStorage.setItem(SORT_PREF_KEY, JSON.stringify({
        sort: STATE.sort,
        order: STATE.order,
        artistSort: STATE.artistSort,
        artistOrder: STATE.artistOrder,
      }));
    } catch (_) { /* 无痕模式存不了，忽略 */ }
  }

  const initSort = loadSortPrefs();

  const STATE = {
    mounted: false,
    root: null,
    standalone: false,
    route: { view: "works", param: "" },
    prevListHash: "#lib/works",
    scrollMap: {},
    pageMap: {},

    // 全局筛选与分页状态（从详情返回时保留；排序偏好持久化到 localStorage）
    q: "",
    r18: "all",      // all | safe | r18 | r18g
    ai: "all",       // all | no | only
    wtype: "all",    // all | illust | ugoira
    status: "all",   // all | ok | deleted
    missing: "all",  // all | only
    sort: initSort.sort,
    order: initSort.order,
    page: 1,
    pageSize: 48,

    // 数据缓存
    feed: null,
    artists: [],
    artistSort: initSort.artistSort,
    artistOrder: initSort.artistOrder,
    artistStatus: "all",
    artistHero: null,
    artistTags: [],
    artistTagFilter: "",
    tagsList: [],
    tagsTotal: 0,
    tag2: "",

    // 详情页状态
    workData: null,
    workExpanded: false,
    workDescExpanded: false,
    workUseSauce: false,
    busy: "",

    // 维护工具 / 迁移 / 补详情 / 管理增强
    migPlan: null,
    migHistory: [],
    migOverrides: {},
    enrich: { running: false, paused: false, done: 0, total: 0, remaining: 0 },
    enrichTimer: null,
    enrichExt: {
      running: false, stop_requested: false, done: 0, total: 0,
      ok_count: 0, not_found_count: 0, failed_count: 0, remaining: 0,
      current_pid: 0, error: "",
    },
    enrichExtTimer: null,
    enrichExtLoaded: false,
    enrichExtIncludeChecked: false,
    enrichExtOnlyDead: true,
    enrichExtUseSauce: false,
    dlSettings: null,
    dlTask: null,
    dlBannerHidden: false,
    dlTimer: null,
    activeDlModalTimer: null,
    cacheBust: 0,
    batchMode: false,
    selectedPids: new Set(),
    trashStats: { files: 0, bytes: 0 },

    // 全屏图片查看器状态（与详情页 DOM 完全分离）
    lb: null,

    // 独立外站离线图库状态（与 Pixiv 图库完全隔离）
    booruLib: {
      stats: null,
      site: "",
      rating: "",
      tag: "",
      q: "",
      sort: "newest",
      page: 1,
      perPage: 48,
      data: null,
      scanning: false,
    },
  };

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }

  function fmtBytes(n) {
    n = Number(n || 0);
    if (n >= 1024 ** 3) return (n / 1024 ** 3).toFixed(2) + " GB";
    if (n >= 1024 ** 2) return (n / 1024 ** 2).toFixed(1) + " MB";
    if (n >= 1024) return Math.round(n / 1024) + " KB";
    return n + " B";
  }

  function fmtDate(ts) {
    if (!ts) return "—";
    const d = new Date(Number(ts) * 1000);
    const pad = (x) => String(x).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function dlFileUrl(path) {
    return "/api/download/file?path=" + encodeURIComponent(path) + (STATE.cacheBust ? "&v=" + STATE.cacheBust : "");
  }

  function thumbUrl(pid, page) {
    return `/api/library/thumb?pid=${encodeURIComponent(pid)}&p=${encodeURIComponent(page || 0)}` + (STATE.cacheBust ? "&v=" + STATE.cacheBust : "");
  }

  function showToast(msg, bad) {
    if (typeof global.toast === "function") {
      global.toast(msg, bad);
      return;
    }
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = msg;
    el.className = "ox-toast show" + (bad ? " bad" : "");
    clearTimeout(el._t);
    el._t = setTimeout(() => { el.className = "ox-toast"; }, 2600);
  }

  async function api(path, opts) {
    if (typeof global.api === "function") {
      return await global.api(path, opts);
    }
    const r = await fetch("/api" + path, Object.assign({
      headers: { "Content-Type": "application/json" },
    }, opts || {}));
    if (r.status === 401) {
      location.reload();
      throw new Error("未登录");
    }
    const text = await r.text();
    let j;
    try { j = text ? JSON.parse(text) : {}; }
    catch (_) { j = { error: `HTTP ${r.status}` }; }
    if (!r.ok) throw new Error(j.error || ("HTTP " + r.status));
    return j;
  }

  function linkifySafe(text) {
    const raw = String(text || "");
    const re = /(https?:\/\/[^\s<>"'()]+)/g;
    let out = "";
    let last = 0;
    let m;
    while ((m = re.exec(raw)) !== null) {
      out += esc(raw.slice(last, m.index));
      const url = m[1];
      out += `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(url)}</a>`;
      last = m.index + url.length;
    }
    out += esc(raw.slice(last));
    return out;
  }

  /* ---------------- Hash 路由解析 ---------------- */
  function parseHash(h) {
    const raw = String(h || location.hash || "").trim();
    if (!raw.startsWith("#lib")) return { view: "works", param: "" };
    const rest = raw.replace(/^#lib\/?/, "");
    if (!rest || rest === "works") return { view: "works", param: "" };
    if (rest === "artists") return { view: "artists", param: "" };
    if (rest === "tags") return { view: "tags", param: "" };
    if (rest === "tools") return { view: "tools", param: "" };
    if (rest === "booru") return { view: "booru", param: "" };
    if (rest.startsWith("artist/")) {
      const rawParam = rest.slice("artist/".length);
      try { return { view: "artist", param: decodeURIComponent(rawParam) }; }
      catch (_) { return { view: "artist", param: rawParam }; }
    }
    if (rest.startsWith("tag/")) {
      const rawParam = rest.slice("tag/".length);
      try { return { view: "tag", param: decodeURIComponent(rawParam) }; }
      catch (_) { return { view: "tag", param: rawParam }; }
    }
    if (rest.startsWith("work/")) {
      const pid = rest.slice("work/".length).replace(/[^\d]/g, "");
      if (pid) return { view: "work", param: pid };
    }
    return { view: "works", param: "" };
  }

  function buildHash(view, param) {
    if (view === "artist") return "#lib/artist/" + encodeURIComponent(param || "");
    if (view === "tag") return "#lib/tag/" + encodeURIComponent(param || "");
    if (view === "work") return "#lib/work/" + encodeURIComponent(param || "");
    return "#lib/" + (view || "works");
  }

  function goHash(hash, { replace = false } = {}) {
    const cur = location.hash || "#lib/works";
    if (STATE.route.view !== "work" && hash.startsWith("#lib/work/")) {
      STATE.prevListHash = cur.startsWith("#lib") && !cur.startsWith("#lib/work/")
        ? cur : buildHash(STATE.route.view, STATE.route.param);
      STATE.scrollMap[STATE.prevListHash] = window.scrollY || 0;
      STATE.pageMap[STATE.prevListHash] = STATE.page;
    } else if (STATE.route.view !== "work") {
      STATE.scrollMap[cur] = window.scrollY || 0;
      STATE.pageMap[cur] = STATE.page;
    }
    if (cur === hash) {
      handleRouteChange();
      return;
    }
    if (replace) {
      history.replaceState(null, "", hash);
      handleRouteChange();
    } else {
      location.hash = hash;
    }
  }

  function buildFeedQuery(extra = {}) {
    const params = new URLSearchParams();
    const q = extra.q !== undefined ? extra.q : STATE.q;
    const folder = extra.folder !== undefined ? extra.folder : "";
    const tag = extra.tag !== undefined ? extra.tag : "";
    const tag2 = extra.tag2 !== undefined ? extra.tag2 : "";
    if (folder) params.set("folder", folder);
    if (tag) params.set("tag", tag);
    if (tag2) params.set("tag2", tag2);
    if (q) params.set("q", q);
    if (STATE.r18 !== "all") params.set("r18", STATE.r18);
    if (STATE.ai !== "all") params.set("ai", STATE.ai);
    if (STATE.wtype !== "all") params.set("type", STATE.wtype);
    if (STATE.status !== "all") params.set("status", STATE.status);
    if (STATE.missing !== "all") params.set("missing", STATE.missing);
    params.set("sort", STATE.sort);
    params.set("order", STATE.order);
    params.set("page", String(STATE.page));
    params.set("page_size", String(STATE.pageSize));
    return params.toString();
  }

  /* ---------------- 数据加载 ---------------- */
  async function loadCurrentRoute() {
    if (STATE.dlTask) {
      await syncDlTaskBanner({ renderNow: false });
    }
    const r = STATE.route;
    if (r.view === "works") {
      STATE.feed = await api("/library/feed?" + buildFeedQuery());
    } else if (r.view === "artists") {
      const qs = new URLSearchParams();
      if (STATE.q) qs.set("q", STATE.q);
      if (STATE.artistStatus !== "all") qs.set("status", STATE.artistStatus);
      qs.set("sort", STATE.artistSort);
      qs.set("order", STATE.artistOrder);
      const res = await api("/library/artists?" + qs.toString());
      STATE.artists = res.items || [];
    } else if (r.view === "artist") {
      const folder = r.param;
      const [feedRes, artRes, tagRes] = await Promise.all([
        api("/library/feed?" + buildFeedQuery({ folder, tag: STATE.artistTagFilter })),
        api("/library/artists?q=" + encodeURIComponent(folder)),
        api(`/library/tags?folder=${encodeURIComponent(folder)}&limit=30`),
      ]);
      STATE.feed = feedRes;
      STATE.artistHero = (artRes.items || []).find((a) => a.folder === folder) || {
        folder, uid: /^\d+$/.test(folder) ? Number(folder) : null, name: "",
        status: "ok", skip_migrate: false, works: feedRes.total || 0, pages: 0, previews: [],
      };
      STATE.artistTags = tagRes.items || [];
    } else if (r.view === "tags") {
      const qs = new URLSearchParams({ limit: "200" });
      if (STATE.q) qs.set("q", STATE.q);
      const res = await api("/library/tags?" + qs.toString());
      STATE.tagsList = res.items || [];
      STATE.tagsTotal = res.total || 0;
    } else if (r.view === "tag") {
      const [feedRes, tagRes] = await Promise.all([
        api("/library/feed?" + buildFeedQuery({ tag: r.param, tag2: STATE.tag2 })),
        api("/library/tags?limit=40"),
      ]);
      STATE.feed = feedRes;
      STATE.tagsList = tagRes.items || [];
    } else if (r.view === "work") {
      STATE.workExpanded = false;
      STATE.workDescExpanded = false;
      STATE.workUseSauce = false;
      const [workRes, extSt] = await Promise.all([
        api(`/library/work?pid=${encodeURIComponent(r.param)}`),
        api("/library/enrich_ext/status").catch(() => null),
      ]);
      STATE.workData = workRes;
      if (extSt) {
        STATE.enrichExt = extSt;
        STATE.enrichExtLoaded = true;
        if (extSt.running) startEnrichExtPolling();
      }
    } else if (r.view === "tools") {
      const [st, extSt, hist, tr] = await Promise.all([
        api("/library/enrich/status"),
        api("/library/enrich_ext/status").catch(() => null),
        api("/library/migrations"),
        api("/library/trash").catch(() => ({ files: 0, bytes: 0 })),
      ]);
      STATE.enrich = st;
      if (extSt) {
        STATE.enrichExt = extSt;
        STATE.enrichExtLoaded = true;
        if (extSt.running) startEnrichExtPolling();
      }
      STATE.migHistory = hist.items || [];
      STATE.trashStats = tr;
      if (st.running) startEnrichPolling();
    } else if (r.view === "booru") {
      await loadBooruLibData();
      return;
    }
    if (!STATE.enrichExtLoaded) {
      STATE.enrichExtLoaded = true;
      api("/library/enrich_ext/status").then((extSt) => {
        if (!extSt) return;
        STATE.enrichExt = extSt;
        if (extSt.running) startEnrichExtPolling();
        if (STATE.mounted && STATE.route.view !== "work" && !isUserBusy(STATE.root)) render();
      }).catch(() => {});
    }
  }

  async function handleRouteChange() {
    if (!STATE.mounted || !STATE.root) return;
    const prevView = STATE.route.view;
    const prevParam = STATE.route.param;
    STATE.route = parseHash(location.hash);
    const targetHash = location.hash || buildHash(STATE.route.view, STATE.route.param);
    if (STATE.route.view !== "artist") STATE.artistTagFilter = "";
    if (STATE.route.view !== "tag") STATE.tag2 = "";
    if (STATE.route.view !== prevView || STATE.route.param !== prevParam) {
      STATE.selectedPids.clear();
      if (STATE.route.view === "work" || STATE.route.view === "artists" || STATE.route.view === "tags" || STATE.route.view === "tools") {
        STATE.batchMode = false;
      }
    }
    if (prevView === "work" && STATE.route.view !== "work") {
      if (STATE.pageMap[targetHash] != null) {
        STATE.page = STATE.pageMap[targetHash];
      }
    } else if (prevView !== STATE.route.view || prevParam !== STATE.route.param) {
      STATE.page = 1;
      if (STATE.route.view === "artist" && prevView === "artist") STATE.artistTagFilter = "";
      if (STATE.route.view === "tag" && prevView === "tag") STATE.tag2 = "";
    }
    try {
      await loadCurrentRoute();
    } catch (e) {
      showToast("加载失败：" + e.message, true);
    }
    render();
    if (STATE.route.view === "work") {
      window.scrollTo(0, 0);
    } else if (STATE.scrollMap[targetHash] != null) {
      const y = STATE.scrollMap[targetHash];
      requestAnimationFrame(() => window.scrollTo(0, y));
    }
  }

  /* ---------------- 公共渲染碎片 ---------------- */
  function workBadgesHtml(w) {
    const out = [];
    const xr = Number(w.xrestrict || 0);
    if (xr === 2) out.push('<span class="ox-badge r18">R-18G</span>');
    else if (xr >= 1) out.push('<span class="ox-badge r18">R18</span>');
    if (Number(w.ai_type || 0) >= 2) out.push('<span class="ox-badge ai">AI</span>');
    if (Number(w.illust_type || 0) === 2) out.push('<span class="ox-badge ugoira">动图</span>');
    if (w.source_status === "deleted") out.push('<span class="ox-badge deleted">原站已删</span>');
    else if (w.source_status === "private") out.push('<span class="ox-badge deleted">非公开</span>');
    if (Number(w.page_count || 0) > Number(w.ok_pages ?? w.page_count ?? 0)) {
      const miss = Number(w.page_count) - Number(w.ok_pages || 0);
      out.push(`<span class="ox-badge miss">缺${miss}页</span>`);
    }
    return out.join("");
  }

  function renderModeSwitcher(isBooru) {
    return `
      <div class="ox-mode-switcher">
        <div class="ox-mode-pills">
          <button type="button" class="ox-mode-pill ${!isBooru ? "on" : ""}" data-act="nav" data-hash="#lib/works">Pixiv 图库</button>
          <button type="button" class="ox-mode-pill ${isBooru ? "on" : ""}" data-act="nav" data-hash="#lib/booru">外站图库</button>
        </div>
        ${isBooru ? `<span class="ox-mode-hint">独立外站离线图库（与 Pixiv 归档完全隔离）</span>` : ""}
      </div>`;
  }

  function renderTopbar() {
    const v = STATE.route.view;
    if (v === "work") return "";
    if (v === "booru") {
      return `
        <div class="ox-topbar">
          ${renderModeSwitcher(true)}
          ${renderBooruLibTopControls()}
        </div>`;
    }
    const showFilter = (v === "works" || v === "artist" || v === "tag");
    const activeTab = (v === "artist") ? "artists" : (v === "tag" ? "tags" : v);
    const chip = (cls, val, cur, attr, label) =>
      `<button type="button" class="ox-chip ${cls} ${cur === val ? "on" : ""}" data-act="${attr}" data-val="${val}">${label}</button>`;

    return `
      <div class="ox-topbar">
        ${renderModeSwitcher(false)}
        <div class="ox-navrow">
          <div class="ox-tabs">
            <button type="button" class="ox-tab ${activeTab === "works" ? "on" : ""}" data-act="nav" data-hash="#lib/works">全部作品</button>
            <button type="button" class="ox-tab ${activeTab === "artists" ? "on" : ""}" data-act="nav" data-hash="#lib/artists">画师</button>
            <button type="button" class="ox-tab ${activeTab === "tags" ? "on" : ""}" data-act="nav" data-hash="#lib/tags">标签云</button>
            <button type="button" class="ox-tab ${activeTab === "tools" ? "on" : ""}" data-act="nav" data-hash="#lib/tools">维护工具</button>
          </div>
          ${v !== "tools" ? `
          <div class="ox-searchbox">
            <input id="ox_q" type="text" placeholder="${v === "artists" ? "搜画师名 / uid / 目录" : (v === "tags" ? "过滤标签名" : "搜标题 / 标签 / 画师 / pid")}" value="${esc(STATE.q)}">
            <button type="button" class="ox-btn sm primary" data-act="search">搜索</button>
            ${STATE.q ? `<button type="button" class="ox-btn sm" data-act="clear-q">清除</button>` : ""}
          </div>` : `<div style="flex:1"></div>`}
          ${STATE.standalone
            ? `<a class="ox-btn sm" href="/#lib">管理后台 ↗</a>`
            : `<a class="ox-btn sm" href="/offline${esc(location.hash && location.hash.startsWith("#lib") ? location.hash : "#lib/works")}" target="_blank" rel="noopener">独立全屏逛库 ↗</a>`}
          ${STATE.enrichExt && STATE.enrichExt.running ? `
            <span class="ox-ext-pill" title="正在从外部图库批量补全绝版作品元数据">
              <span>外站补全 ${STATE.enrichExt.done || 0}/${STATE.enrichExt.total || 0}</span>
              <button type="button" class="ox-btn sm danger" data-act="enrich-ext-stop">停止</button>
            </span>` : `
            <button type="button" class="ox-btn sm ext-highlight" data-act="enrich-ext-start" data-source="topbar"
                    title="从已启用的外部图库（如 Danbooru）批量补全绝版/已删作品元数据">
              外站补全绝版${STATE.enrichExt && Number(STATE.enrichExt.remaining || 0) > 0 ? ` (${STATE.enrichExt.remaining})` : ""}
            </button>`}
          <button type="button" class="ox-btn sm" data-act="open-active-dl">正在下载的任务</button>
        </div>
        ${showFilter ? `
        <div class="ox-filterbar">
          <div class="ox-chips">
            ${chip("", "all", STATE.r18, "f-r18", "全部")}
            ${chip("", "safe", STATE.r18, "f-r18", "全年龄")}
            ${chip("r18", "r18", STATE.r18, "f-r18", "R18")}
            <button type="button" class="ox-chip ai ${STATE.ai === "only" ? "on" : ""}" data-act="f-ai-only">仅看 AI</button>
            <button type="button" class="ox-chip ${STATE.ai === "no" ? "on" : ""}" data-act="f-ai-no">排除 AI</button>
            <button type="button" class="ox-chip ugoira ${STATE.wtype === "ugoira" ? "on" : ""}" data-act="f-ugoira">动图</button>
            <button type="button" class="ox-chip ${STATE.missing === "only" ? "on" : ""}" data-act="f-missing">仅看缺页</button>
            <button type="button" class="ox-chip del ${STATE.status === "deleted" ? "on" : ""}" data-act="f-deleted">原站已删(绝版)</button>
            ${hasActiveFilters() ? `<button type="button" class="ox-btn sm ghost" data-act="reset-filters">重置筛选</button>` : ""}
          </div>
          <div class="ox-sort-row">
            <button type="button" class="ox-btn sm ${STATE.batchMode ? "primary" : ""}" data-act="toggle-batch">${STATE.batchMode ? "退出批量" : "批量管理"}</button>
            <span>排序</span>
            <select class="ox-select" id="ox_sort">
              <option value="created" ${STATE.sort === "created" ? "selected" : ""}>发布时间</option>
              <option value="downloaded" ${STATE.sort === "downloaded" ? "selected" : ""}>下载时间</option>
              <option value="bookmark" ${STATE.sort === "bookmark" ? "selected" : ""}>收藏数</option>
              <option value="pages" ${STATE.sort === "pages" ? "selected" : ""}>页数</option>
            </select>
            <button type="button" class="ox-btn sm" data-act="toggle-order" title="切换升序 / 降序">${STATE.order === "asc" ? "↑ 升序" : "↓ 降序"}</button>
          </div>
        </div>` : ""}
      </div>`;
  }

  function hasActiveFilters() {
    return STATE.r18 !== "all" || STATE.ai !== "all" || STATE.wtype !== "all"
      || STATE.status !== "all" || STATE.missing !== "all";
  }

  function renderWorksGrid(feedData, showArtist = true) {
    const items = (feedData && feedData.items) || [];
    if (!items.length) {
      return `<div class="ox-empty">没有符合条件的作品${STATE.q || hasActiveFilters() ? "，试试放宽搜索或筛选条件" : "，先去「维护工具」点扫描回填"}</div>`;
    }
    const batchBar = STATE.batchMode ? `
      <div class="ox-batch-bar">
        <strong style="font-size:13px">已选 ${STATE.selectedPids.size} 个作品</strong>
        <button type="button" class="ox-btn sm" data-act="batch-select-page">全选本页</button>
        <button type="button" class="ox-btn sm" data-act="batch-clear">取消选择</button>
        <div style="flex:1"></div>
        <button type="button" class="ox-btn sm" ${STATE.selectedPids.size ? "" : "disabled"} data-act="batch-tags-modal">批量加/删标签</button>
        <button type="button" class="ox-btn sm" ${STATE.selectedPids.size ? "" : "disabled"} data-act="batch-flags-modal">批量设分级/AI</button>
        <button type="button" class="ox-btn sm danger" ${STATE.selectedPids.size ? "" : "disabled"} data-act="batch-del-modal">批量删除</button>
        <button type="button" class="ox-btn sm" data-act="toggle-batch">退出</button>
      </div>` : "";
    const cards = items.map((w) => {
      const pc = Number(w.page_count || w.ok_pages || 1);
      const artistLabel = w.artist_name || (w.uid ? `uid ${w.uid}` : w.folder);
      const sel = STATE.batchMode && STATE.selectedPids.has(Number(w.pid));
      const clickAct = STATE.batchMode ? "toggle-select" : "open-work";
      return `
        <article class="ox-card ${sel ? "selected" : ""}" data-pid="${w.pid}">
          <div class="ox-thumb-wrap" data-act="${clickAct}" data-pid="${w.pid}">
            <img src="${thumbUrl(w.pid, w.cover_page || 0)}" alt="${esc(w.title || String(w.pid))}" loading="lazy" decoding="async">
            ${STATE.batchMode ? `<div class="ox-select-box">${sel ? "✓" : ""}</div>` : ""}
            <div class="ox-badges-tl" ${STATE.batchMode ? 'style="left:38px"' : ""}>${workBadgesHtml(w)}</div>
            ${pc > 1 ? `<div class="ox-pages-pill">❐ ${pc}</div>` : ""}
          </div>
          <div class="ox-card-body">
            <div class="ox-card-title" data-act="${clickAct}" data-pid="${w.pid}" title="${esc(w.title || "")}">${esc(w.title || `作品 ${w.pid}`)}</div>
            <div class="ox-card-sub">
              ${showArtist
                ? `<span class="ox-card-artist" data-act="open-artist" data-folder="${esc(w.folder)}" title="${esc(artistLabel)}">${esc(artistLabel)}${w.artist_status === "deleted" ? " (已注销)" : ""}</span>`
                : `<span>pid ${w.pid}</span>`}
              ${w.bookmark_count ? `<span>★ ${w.bookmark_count}</span>` : ""}
            </div>
          </div>
        </article>`;
    }).join("");

    const total = Number(feedData.total || 0);
    const pages = Number(feedData.pages || 1);
    const cur = Number(feedData.page || 1);
    return `
      ${batchBar}
      <div style="font-size:12.5px;color:#6b7280;margin:0 2px 10px">共 ${total} 个作品</div>
      <div class="ox-grid">${cards}</div>
      ${pages > 1 ? `
      <div class="ox-pager">
        <button type="button" class="ox-btn sm" ${cur <= 1 ? "disabled" : ""} data-act="page" data-page="${cur - 1}">上一页</button>
        <span style="font-size:13px;color:#6b7280">第 ${cur} / ${pages} 页</span>
        <button type="button" class="ox-btn sm" ${cur >= pages ? "disabled" : ""} data-act="page" data-page="${cur + 1}">下一页</button>
        <span class="ox-pager-jump">
          <span>跳至</span>
          <input type="number" id="ox_page_jump" class="ox-pager-input" min="1" max="${pages}" value="${cur}" data-max="${pages}" aria-label="跳转页码">
          <span>页</span>
          <button type="button" class="ox-btn sm" data-act="page-jump" data-max="${pages}">跳转</button>
        </span>
      </div>` : ""}`;
  }

  function fmtBytes(n) {
    const v = Number(n || 0);
    if (v < 1024) return v + " B";
    if (v < 1048576) return (v / 1024).toFixed(1) + " KB";
    return (v / 1048576).toFixed(2) + " MB";
  }

  function fmtTaskByteProg(t) {
    const got = Number(t.cur_bytes || 0);
    const tot = Number(t.cur_total_bytes || 0);
    if (!t.cur_file && got <= 0 && tot <= 0) return "";
    return tot > 0 ? `${fmtBytes(got)} / ${fmtBytes(tot)}` : `${fmtBytes(got)} / 未知`;
  }

  function renderArtistDlBanner(filterUid) {
    const t = STATE.dlTask;
    if (!t || STATE.dlBannerHidden || t.status === "cancelled") return "";
    if (filterUid && String(t.uid || t.target || "") !== String(filterUid)) return "";
    const isActive = isDlActiveStatus(t.status);
    let badge = '<span class="ox-badge ai">下载中</span>';
    let cls = "";
    if (isActive && t.cancel_requested) badge = '<span class="ox-badge r18">取消中…</span>';
    else if (t.status === "pending") badge = '<span class="ox-badge soft">排队中</span>';
    else if (t.status === "paused") badge = '<span class="ox-badge paused">已暂停</span>';
    else if (t.status === "done") { badge = '<span class="ox-badge ugoira">完成</span>'; cls = "done"; }
    else if (t.status === "cancelled") badge = '<span class="ox-badge soft">已取消</span>';
    else if (t.status === "error") { badge = '<span class="ox-badge r18">失败</span>'; cls = "err"; }
    const prog = Number(t.total || 0) > 1
      ? `<span class="muted">${Number(t.done || 0)}/${t.total}</span>`
      : (t.file_count ? `<span class="muted">${t.file_count} 个文件</span>` : "");
    const byteProg = isActive ? fmtTaskByteProg(t) : "";
    const byteSpan = byteProg ? `<span class="muted" title="${esc(t.cur_file || "")}">${byteProg}</span>` : "";
    const skipTag = t.skipped ? `<span class="ox-badge soft">跳过 ${t.skipped}</span>` : "";
    const pauseBtn = (isActive && !t.cancel_requested)
      ? `<button type="button" class="ox-btn sm" data-act="dl-task-pause" data-id="${t.id}" data-paused="${t.status === "paused" ? "0" : "1"}">${t.status === "paused" ? "继续" : "暂停"}</button>`
      : "";
    const cancelBtn = isActive
      ? (t.cancel_requested
          ? `<button type="button" class="ox-btn sm" disabled>取消中…</button>`
          : `<button type="button" class="ox-btn sm" data-act="dl-task-cancel" data-id="${t.id}" title="下完当前图片后取消后续下载">取消</button>`)
      : "";
    const goDl = !STATE.standalone
      ? `<button type="button" class="ox-btn sm" data-act="go-downloader">前往下载器</button>`
      : `<a class="ox-btn sm" href="/#download">前往下载器 ↗</a>`;
    return `
      <div class="ox-dl-banner ${cls}">
        <div class="ox-dl-banner-info">
          ${badge}
          <strong>画师 ${esc(t.uid || t.target || "")}</strong>
          ${prog}
          ${byteSpan}
          ${skipTag}
          <span class="ox-dl-banner-msg">${esc(t.message || "—")}</span>
        </div>
        <div class="ox-dl-banner-acts">
          ${pauseBtn}
          ${cancelBtn}
          ${goDl}
          <button type="button" class="ox-btn sm ghost" data-act="dl-banner-close" title="收起提示（可在顶部「正在下载的任务」重新查看）">✕</button>
        </div>
      </div>`;
  }

  function renderArtistsView() {
    const items = STATE.artists || [];
    const bar = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:12px">
        <div class="ox-chips">
          <button type="button" class="ox-chip ${STATE.artistStatus === "all" ? "on" : ""}" data-act="art-status" data-val="all">全部画师 (${items.length})</button>
          <button type="button" class="ox-chip ${STATE.artistStatus === "ok" ? "on" : ""}" data-act="art-status" data-val="ok">正常</button>
          <button type="button" class="ox-chip del ${STATE.artistStatus === "deleted" ? "on" : ""}" data-act="art-status" data-val="deleted">已注销 / 绝版</button>
        </div>
        <div class="ox-sort-row">
          <button type="button" class="ox-btn sm primary" data-act="dl-artist-modal">按画师 ID 下载</button>
          <span>排序</span>
          <select class="ox-select" id="ox_art_sort">
            <option value="works" ${STATE.artistSort === "works" ? "selected" : ""}>作品数</option>
            <option value="recent" ${STATE.artistSort === "recent" ? "selected" : ""}>最近入库</option>
            <option value="name" ${STATE.artistSort === "name" ? "selected" : ""}>画师名称</option>
          </select>
          <button type="button" class="ox-btn sm" data-act="toggle-art-order" title="切换升序 / 降序">${STATE.artistOrder === "asc" ? "↑ 升序" : "↓ 降序"}</button>
        </div>
      </div>`;
    const banner = renderArtistDlBanner("");
    if (!items.length) {
      return bar + banner + `<div class="ox-empty">没有找到画师</div>`;
    }
    const cards = items.map((a) => {
      const pvs = a.previews || [];
      let collage = "";
      if (pvs.length <= 1) {
        const pv = pvs[0];
        collage = `<div class="ox-collage one">${pv
          ? `<img src="${thumbUrl(pv.pid, pv.cover_page)}" loading="lazy" decoding="async">`
          : `<div class="ox-collage-empty">暂无封面</div>`}</div>`;
      } else {
        const slots = [];
        for (let i = 0; i < 4; i++) {
          const pv = pvs[i];
          slots.push(pv
            ? `<img src="${thumbUrl(pv.pid, pv.cover_page)}" loading="lazy" decoding="async">`
            : `<div class="ox-collage-empty"></div>`);
        }
        collage = `<div class="ox-collage">${slots.join("")}</div>`;
      }
      return `
        <div class="ox-artist-card" data-act="open-artist" data-folder="${esc(a.folder)}">
          ${collage}
          <div class="ox-artist-meta">
            <div class="ox-artist-name">
              <span>${esc(a.name || a.folder)}</span>
              ${a.status === "deleted" ? `<span class="ox-badge deleted">已注销</span>` : ""}
              ${a.skip_migrate ? `<span class="ox-badge soft">保持原目录</span>` : ""}
            </div>
            <div class="ox-artist-stat">${a.uid ? `uid ${a.uid}` : `目录 ${esc(a.folder)}`} · ${a.works} 作品 · ${a.pages} 页</div>
          </div>
        </div>`;
    }).join("");
    return bar + banner + `<div class="ox-artist-grid">${cards}</div>`;
  }

  function renderArtistPage() {
    const a = STATE.artistHero || { folder: STATE.route.param, previews: [] };
    const bg = (a.previews && a.previews[0])
      ? `background-image:url('${thumbUrl(a.previews[0].pid, a.previews[0].cover_page)}')` : "";
    const tagChips = (STATE.artistTags || []).map((t) =>
      `<button type="button" class="ox-tag-chip ${STATE.artistTagFilter === t.tag ? "on" : ""}" data-act="artist-tag" data-tag="${esc(t.tag)}">${esc(t.tag)} <span class="cnt">${t.count}</span></button>`
    ).join("");

    return `
      <div class="ox-artist-hero">
        <div class="ox-hero-bg" style="${bg}"></div>
        <div class="ox-hero-body">
          <div>
            <div style="margin-bottom:6px">
              <button type="button" class="ox-btn sm" data-act="nav" data-hash="#lib/artists">← 全部画师</button>
            </div>
            <div class="ox-hero-title">
              <span>${esc(a.name || a.folder)}</span>
              ${a.status === "deleted" ? `<span class="ox-badge deleted">已注销</span>` : ""}
              ${a.skip_migrate ? `<span class="ox-badge soft">绝版保留原目录</span>` : ""}
            </div>
            <div style="font-size:13px;color:#6b7280;margin-top:4px">
              ${a.uid ? `uid ${a.uid}` : `目录 ${esc(a.folder)}`} · ${a.works || 0} 个作品 · ${a.pages || 0} 页
            </div>
          </div>
          <div class="ox-action-row">
            <button type="button" class="ox-btn sm primary" data-act="dl-artist-modal" data-uid="${esc(a.uid || "")}" data-name="${esc(a.name || a.folder)}" data-folder="${esc(a.folder)}" data-status="${esc(a.status || "ok")}">按画师 ID 下载</button>
            <button type="button" class="ox-btn sm" data-act="open-folder-artist" data-folder="${esc(a.folder)}" data-uid="${esc(a.uid || "")}">打开文件夹</button>
            <button type="button" class="ox-btn sm" data-act="reload-folder" data-folder="${esc(a.folder)}" ${STATE.busy === "reload-folder" ? "disabled" : ""}>${STATE.busy === "reload-folder" ? "扫描中…" : "重扫该画师"}</button>
            <button type="button" class="ox-btn sm" data-act="edit-artist-modal">编辑画师信息</button>
            <button type="button" class="ox-btn sm" data-act="enrich-folder" data-folder="${esc(a.folder)}">补齐该画师详情</button>
            <button type="button" class="ox-btn sm danger" data-act="del-artist-modal" data-folder="${esc(a.folder)}">删除该画师</button>
          </div>
        </div>
        ${tagChips ? `
        <div class="ox-hero-tags">
          <span style="font-size:12px;color:#6b7280;margin-right:4px">画师标签：</span>
          ${STATE.artistTagFilter ? `<button type="button" class="ox-chip" data-act="artist-tag" data-tag="">全部</button>` : ""}
          ${tagChips}
        </div>` : ""}
      </div>
      ${renderArtistDlBanner(a.uid ? String(a.uid) : "")}
      ${renderWorksGrid(STATE.feed, false)}`;
  }

  function renderTagsCloudView() {
    const items = STATE.tagsList || [];
    if (!items.length) {
      return `<div class="ox-empty">还没有标签索引，请先执行「扫描回填」或「补详情」</div>`;
    }
    const chips = items.map((t) =>
      `<button type="button" class="ox-tag-chip" data-act="open-tag" data-tag="${esc(t.tag)}"># ${esc(t.tag)} <span class="cnt">${t.count}</span></button>`
    ).join("");
    return `
      <div style="font-size:12.5px;color:#6b7280;margin:0 2px 10px">共 ${STATE.tagsTotal} 个标签（按本地作品数倒序展示前 ${items.length} 个）</div>
      <div class="ox-tagcloud">${chips}</div>`;
  }

  function renderTagAggregatePage() {
    const tag = STATE.route.param;
    const extraChips = (STATE.tagsList || [])
      .filter((t) => t.tag !== tag)
      .slice(0, 20)
      .map((t) =>
        `<button type="button" class="ox-tag-chip ${STATE.tag2 === t.tag ? "on" : ""}" data-act="set-tag2" data-tag="${esc(t.tag)}">+ ${esc(t.tag)}</button>`
      ).join("");
    return `
      <div class="ox-tag-banner">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <button type="button" class="ox-btn sm" data-act="nav" data-hash="#lib/tags">← 标签云</button>
          <strong style="font-size:16px"># ${esc(tag)}</strong>
          ${STATE.tag2 ? `<span class="ox-badge manual">叠加标签：${esc(STATE.tag2)} <span style="cursor:pointer;margin-left:4px" data-act="set-tag2" data-tag="">✕</span></span>` : ""}
        </div>
        ${extraChips ? `
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
          <span style="font-size:12px;color:#6b7280">叠加第二标签：</span>
          ${extraChips}
        </div>` : ""}
      </div>
      ${renderWorksGrid(STATE.feed, true)}`;
  }

  /* ---------------- 外站补全：SauceNAO 兜底选项 ---------------- */
  function extSauceQuota(st) {
    const fmt = (v) => {
      if (v === null || v === undefined || v === "") return "—";
      const n = Number(v);
      return Number.isFinite(n) ? String(n) : "—";
    };
    const used = st ? fmt(st.sauce_used_today) : "—";
    const limit = st ? fmt(st.sauce_daily_limit) : "—";
    return { used, limit, text: `SauceNAO 当日配额：已用 ${used} / 上限 ${limit}` };
  }

  function extSauceOptionHtml(id, checked, st) {
    // 只有后端明确告知不可用（未启用、无 Key 或日上限为 0）才禁用；状态未加载时不禁用，避免误伤
    const disabledByLimit = !!st && Number(st.sauce_daily_limit) === 0;
    const unavailable = (!!st && st.sauce_available === false) || disabledByLimit;
    const warnText = disabledByLimit
      ? "SauceNAO 不可用：每日兜底上限为 0（已在设置中禁用 L3 兜底）"
      : "SauceNAO 不可用：请先在设置页「以图搜图」开启并配置 API Key";
    const quota = extSauceQuota(st);
    const tip = "只有 Pixiv ID 与本地 MD5 都没命中时才会调用 SauceNAO；真实请求每成功一次消耗 1 次日配额，命中缓存不重复消耗。";
    return `
      <div class="ox-sauce-opt${unavailable ? " unavailable" : ""}">
        <label class="ox-sauce-check" for="${id}" title="${esc(tip)}">
          <input type="checkbox" id="${id}" ${checked && !unavailable ? "checked" : ""} ${unavailable ? "disabled" : ""}>
          <span>未命中时启用 SauceNAO 识图兜底（消耗日配额）</span>
        </label>
        <span class="ox-sauce-quota" title="外站补全兜底专用日配额（默认低于账户上限，给群里 #搜图 留余量）">${esc(quota.text)}</span>
        ${unavailable ? `<div class="ox-sauce-warn">${esc(warnText)}</div>` : ""}
      </div>`;
  }

  /* ---------------- 作品详情页 ---------------- */
  function renderWorkDetail() {
    const data = STATE.workData;
    if (!data || !data.work) {
      return `<div class="ox-empty">库里没有这个作品 <div style="margin-top:10px"><button type="button" class="ox-btn sm" data-act="back-list">返回列表</button></div></div>`;
    }
    const w = data.work;
    const imgs = (data.images || []).filter((i) => !i.missing);
    const artist = data.artist || {};
    const artistLabel = artist.name || (w.uid ? `uid ${w.uid}` : w.folder);
    const declaredPages = Math.max(Number(w.page_count || 0), imgs.length);
    const missingPages = w.missing_pages || [];

    // 默认展示：单图或动图展示全部；多页超过 1 张时默认先看首图 + 展开瀑布流按钮
    const visibleImgs = (imgs.length > 1 && !STATE.workExpanded) ? imgs.slice(0, 1) : imgs;
    const totalBytes = imgs.reduce((acc, i) => acc + Number(i.bytes || 0), 0);
    const firstDim = imgs[0] && imgs[0].width ? `${imgs[0].width} × ${imgs[0].height}` : "未知";
    const sizeLabels = Array.from(new Set(imgs.map((i) => i.size).filter(Boolean))).join(" / ") || "original";

    const siteNameMap = { danbooru: "Danbooru", yandere: "Yande.re", konachan: "Konachan", gelbooru: "Gelbooru", rule34: "Rule34", safebooru: "Safebooru", saucenao: "SauceNAO", pixiv: "Pixiv" };

    const imagesHtml = visibleImgs.map((img, idx) => {
      const realIdx = imgs.indexOf(img);
      const dim = img.width ? `${img.width}×${img.height}` : "";
      const srcSite = String(img.source_site || "pixiv").toLowerCase();
      const isExtImg = srcSite && srcSite !== "pixiv";
      const srcLabel = isExtImg ? `${siteNameMap[srcSite] || img.source_site} 镜像` : "";
      const smallWarn = Number(img.bytes || 0) <= 4096
        ? `<span class="ox-art-warn" title="此文件体积过小，可能下载损坏；可点「重新下载」或「外站补图」">文件过小(可能损坏)</span>` : "";
      const srcBadge = isExtImg
        ? `<span class="ox-art-src-badge" title="${esc(img.source_url || srcLabel)}">${esc(srcLabel)}</span>` : "";
      const capRow = (smallWarn || srcBadge)
        ? `<div class="ox-art-cap-row">${srcBadge}${smallWarn}</div>` : "";
      const hoverTitle = `P${img.page + 1}${dim ? " · " + dim : ""} · ${fmtBytes(img.bytes)}${srcLabel ? " · " + srcLabel : ""}（点击全屏看图）`;
      return `
        <div class="ox-art-item" id="ox-p-${realIdx}">
          <img src="${dlFileUrl(img.abs || img.file)}" data-act="open-lb" data-idx="${realIdx}"
               loading="${idx === 0 ? "eager" : "lazy"}" decoding="async" title="${esc(hoverTitle)}">
          ${capRow}
        </div>`;
    }).join("");

    const anchorsHtml = (imgs.length > 1 && STATE.workExpanded)
      ? `<div class="ox-jump-bubble" aria-label="跳页导航">
          <div class="ox-jump-head">
            <span>跳页</span>
            <span style="font-size:11.5px;font-weight:400;color:#9aa1ab">${imgs.length} 页</span>
          </div>
          <div class="ox-jump-grid">
            ${imgs.map((im, i) => `<button type="button" class="ox-btn sm" data-act="jump-page" data-idx="${i}">P${im.page + 1}</button>`).join("")}
          </div>
         </div>` : "";

    const descText = String(w.description || "").trim();
    const longDesc = descText.length > 260 || descText.split("\n").length > 5;
    const tagDetails = Array.isArray(data.tag_details) ? data.tag_details
      : (Array.isArray(w.tag_details) ? w.tag_details : []);
    const extRefs = Array.isArray(data.external_refs) ? data.external_refs
      : (Array.isArray(w.external_refs) ? w.external_refs : []);
    const isDeadWork = (w.source_status === "deleted" || w.source_status === "private");

    const siteShort = { danbooru: "Dan", yandere: "Yande", konachan: "Kona", gelbooru: "Gel", rule34: "R34", safebooru: "Safe" };
    const matchMethodLabel = { pixiv_id: "Pixiv ID", md5: "MD5", phash: "pHash", saucenao: "SauceNAO", source_url: "Source URL" };
    const catLabel = { artist: "画师", character: "角色", copyright: "作品", meta: "元标签", general: "" };

    let tagsHtml = "";
    if (tagDetails.length) {
      tagsHtml = tagDetails.map((td) => {
        const t = String(td.tag || "");
        if (!t) return "";
        const src = String(td.source || "pixiv").toLowerCase();
        const cat = String(td.category || "general").toLowerCase();
        const isExt = src && src !== "pixiv";
        const catCls = ["artist", "character", "copyright", "meta"].includes(cat) ? `cat-${cat}` : "";
        const zhRaw = String(td.zh_name || "").trim();
        const zhShort = zhRaw ? zhRaw.split("|")[0].trim() : "";
        const srcBadge = isExt
          ? `<span class="ox-tag-src" title="来源：${esc(siteNameMap[src] || src)}${catLabel[cat] ? " · " + catLabel[cat] : ""}">${esc(siteShort[src] || src)}</span>`
          : "";
        const titleTxt = `${t}${zhRaw ? ` / ${zhRaw}` : ""}${isExt ? `（${siteNameMap[src] || src}${catLabel[cat] ? " / " + catLabel[cat] : ""}）` : ""}`;
        const labelHtml = zhShort
          ? `# ${esc(zhShort)} <span class="ox-tag-en">${esc(t)}</span>`
          : `# ${esc(t)}`;
        return `<button type="button" class="ox-tag-chip ${isExt ? "ext" : ""} ${catCls}" data-act="open-tag" data-tag="${esc(t)}" title="${esc(titleTxt)}">${labelHtml}${srcBadge}</button>`;
      }).join("");
    } else {
      tagsHtml = (w.tags || []).map((t) =>
        `<button type="button" class="ox-tag-chip" data-act="open-tag" data-tag="${esc(t)}"># ${esc(t)}</button>`
      ).join("");
    }

    const extRefsHtml = extRefs.length ? `
      <div class="ox-ext-refs">
        <div class="ox-ext-refs-head">
          <span>外站来源关联（${extRefs.length}）</span>
          ${w.ext_status ? `<span class="ox-badge soft">${esc(w.ext_status === "ok" ? "已补全" : w.ext_status)}</span>` : ""}
        </div>
        <div class="ox-ext-ref-list">
          ${extRefs.map((ref) => {
            const siteKey = String(ref.site || "").toLowerCase();
            const sLabel = siteNameMap[siteKey] || ref.site || "外站";
            const extId = String(ref.external_id || "");
            const rawUrl = String(ref.external_url || "").trim();
            const safeHref = /^https?:\/\//i.test(rawUrl) ? rawUrl : "";
            const methodKey = String(ref.match_method || "").toLowerCase();
            const method = matchMethodLabel[methodKey] || String(ref.match_method || "");
            const rawMeta = (ref.raw_meta && typeof ref.raw_meta === "object") ? ref.raw_meta : {};
            const metaTips = [];
            const phashDist = rawMeta.phash_distance;
            const sauceSim = rawMeta.sauce_similarity;
            if (phashDist !== null && phashDist !== undefined && phashDist !== "") {
              metaTips.push(`pHash 距离 ${phashDist}`);
            }
            if (sauceSim !== null && sauceSim !== undefined && sauceSim !== "") {
              metaTips.push(`SauceNAO 相似度 ${sauceSim}%`);
            }
            const metaTip = metaTips.join(" · ");
            const methodCls = methodKey === "saucenao" ? " saucenao" : (methodKey === "phash" ? " phash" : "");
            const pageTag = (ref.page !== null && ref.page !== undefined && ref.page !== "")
              ? `P${Number(ref.page) + 1}` : "全作";
            return `
              <div class="ox-ext-ref-item">
                <span class="ox-badge soft">${esc(sLabel)}</span>
                ${safeHref
                  ? `<a class="ox-ext-ref-link" href="${esc(safeHref)}" target="_blank" rel="noopener noreferrer">#${esc(extId)} ↗</a>`
                  : `<span class="ox-ext-ref-id">#${esc(extId)}</span>`}
                <span class="ox-ext-ref-meta"${!method && metaTip ? ` title="${esc(metaTip)}"` : ""}>${esc(pageTag)}</span>
                ${method ? `<span class="ox-match-badge${methodCls}"${metaTip ? ` title="${esc(metaTip)}"` : ""}>${esc(method)}</span>` : ""}
              </div>`;
          }).join("")}
        </div>
      </div>` : "";

    const sibHtml = (data.siblings || []).map((s) => `
      <div class="ox-sib-item ${s.pid === w.pid ? "cur" : ""}" data-act="open-work" data-pid="${s.pid}" title="${esc(s.title || `pid ${s.pid}`)}">
        <img src="${thumbUrl(s.pid, s.cover_page || 0)}" loading="lazy" decoding="async">
        ${Number(s.page_count || 0) > 1 ? `<div class="ox-pages-pill" style="top:4px;right:4px;padding:1px 5px;font-size:10px">${s.page_count}</div>` : ""}
      </div>`).join("");

    const bgArt = imgs[0] ? `background-image:url('${thumbUrl(w.pid, imgs[0].page)}')` : "";

    return `
      <div class="ox-detail-bar">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <button type="button" class="ox-btn sm" data-act="back-list">← 返回列表</button>
          <span style="font-size:13px;color:#6b7280">
            <span style="cursor:pointer;text-decoration:underline" data-act="open-artist" data-folder="${esc(w.folder)}">${esc(artistLabel)}</span>
            / pid ${w.pid}
          </span>
        </div>
        <div class="ox-desktop-hint" style="font-size:12px;color:#6b7280">点击图片进全屏缩放看图器</div>
      </div>

      <div class="ox-detail-layout">
        <div class="ox-detail-main">
          <div class="ox-stage-card">
            <div class="ox-stage-toolbar">
              <div class="ox-badge-row">
                ${workBadgesHtml(w)}
                <span class="ox-badge soft">${esc(sizeLabels)}</span>
                ${w.meta_source === "manual" ? `<span class="ox-badge manual">手工编辑</span>` : ""}
                ${w.meta_source === "local" ? `<span class="ox-badge soft">本地抢救</span>` : ""}
              </div>
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;min-width:0">
                ${imgs.length > 1 ? `
                <button type="button" class="ox-btn sm" data-act="toggle-expand">
                  ${STATE.workExpanded ? "仅看首图" : `查看全部 ${imgs.length} 页`}
                </button>` : ""}
                <button type="button" class="ox-btn sm primary" data-act="open-lb" data-idx="0">全屏看图</button>
              </div>
            </div>

            ${missingPages.length ? `
            <div class="ox-missing-box" style="margin-bottom:12px">
              <span>本地缺少 ${missingPages.length} 页（页码：${missingPages.slice(0, 12).map((p) => "P" + (p + 1)).join(", ")}${missingPages.length > 12 ? "…" : ""}）</span>
              <span style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap">
              ${isDeadWork
                ? `<span style="font-size:12px">原站已失效</span>
                   <button type="button" class="ox-btn sm ext-fill" data-act="fill-ext-work" data-pid="${w.pid}" ${STATE.busy === "fill-ext" ? "disabled" : ""}>
                     ${STATE.busy === "fill-ext" ? "外站补图中…" : "外站补图"}
                   </button>`
                : `<button type="button" class="ox-btn sm primary" data-act="fill-work" data-pid="${w.pid}">补下缺失页</button>
                   ${extRefs.length ? `<button type="button" class="ox-btn sm ext-fill" data-act="fill-ext-work" data-pid="${w.pid}" ${STATE.busy === "fill-ext" ? "disabled" : ""}>
                     ${STATE.busy === "fill-ext" ? "外站补图中…" : "外站补图"}
                   </button>` : ""}`}
              </span>
            </div>` : ""}

            ${imgs.length
              ? `<div class="ox-art-list">${imagesHtml}</div>`
              : `<div class="ox-empty">该作品在磁盘上暂无可用图片</div>`}

            ${imgs.length > 1 ? `
            <div class="ox-expand-bar">
              <button type="button" class="ox-btn ${STATE.workExpanded ? "" : "primary"}" data-act="toggle-expand">
                ${STATE.workExpanded ? "收起，仅看首图" : `展开查看全部 ${imgs.length} 页`}
              </button>
            </div>` : ""}
          </div>

          <div class="ox-info-card">
            <h1 class="ox-work-title">${esc(w.title || `（无标题 · pid ${w.pid}）`)}</h1>
            ${descText ? `
            <div>
              <div class="ox-desc ${longDesc && !STATE.workDescExpanded ? "collapsed" : ""}">${linkifySafe(descText)}</div>
              ${longDesc ? `<button type="button" class="ox-btn sm ghost" style="margin-top:4px" data-act="toggle-desc">${STATE.workDescExpanded ? "收起简介" : "展开全部简介"}</button>` : ""}
            </div>` : `<div style="font-size:13px;color:#9aa1ab">暂无作品简介（可点「刷新详情」或「编辑本地信息」补充）</div>`}

            <div class="ox-badge-row">
              ${tagsHtml || `<span style="font-size:12.5px;color:#9aa1ab">暂无标签</span>`}
            </div>
            ${extRefsHtml}

            <div class="ox-stats-grid">
              <span>发布：<strong>${fmtDate(w.created_at)}</strong></span>
              <span>入库：<strong>${fmtDate(w.downloaded_at)}</strong></span>
              <span>收藏：<strong>${w.bookmark_count || 0}</strong></span>
              <span>点赞：<strong>${w.like_count || 0}</strong></span>
              <span>浏览：<strong>${w.view_count || 0}</strong></span>
              <span>页数：<strong>${imgs.length} / ${declaredPages}</strong></span>
              <span>首图尺寸：<strong>${esc(firstDim)}</strong></span>
              <span>总大小：<strong>${fmtBytes(totalBytes)}</strong></span>
            </div>
            ${imgs[0] ? `<div style="font-size:12px;color:#6b7280;font-family:Consolas,monospace;word-break:break-all">路径：${esc(imgs[0].abs || imgs[0].file)}</div>` : ""}

            <div class="ox-sauce-box">
              <div class="ox-sauce-box-title">SauceNAO 识图兜底<span>默认关闭 · 仅在 Pixiv ID 与本地 MD5 均未命中时触发</span></div>
              ${extSauceOptionHtml("ox_work_sauce", STATE.workUseSauce, STATE.enrichExt)}
            </div>

            <div class="ox-action-row">
              <button type="button" class="ox-btn sm" data-act="open-folder-work" data-pid="${w.pid}">打开所在文件夹</button>
              <a class="ox-btn sm ${w.source_status === "deleted" || w.source_status === "private" ? "muted-link" : ""}"
                 href="https://www.pixiv.net/artworks/${w.pid}" target="_blank" rel="noopener noreferrer">
                 Pixiv 原站 ↗${w.source_status === "deleted" ? " (已删)" : ""}
              </a>
              <a class="ox-btn sm" href="https://ascii2d.net/" target="_blank" rel="noopener noreferrer"
                 title="只跳转 ASCII2D 首页手动上传图片，本站不会自动向 ASCII2D 发请求（其 CF Turnstile 不适合自动批处理）">
                ASCII2D 手动识图 ↗
              </a>
              <button type="button" class="ox-btn sm" data-act="reload-work" data-pid="${w.pid}" ${STATE.busy === "reload" ? "disabled" : ""} title="重扫硬盘上该作品的图片并清缩略图缓存（替换重下新命名的图片）">
                ${STATE.busy === "reload" ? "加载中…" : "重新加载本地文件"}
              </button>
              <button type="button" class="ox-btn sm" data-act="redownload-work" data-pid="${w.pid}" ${STATE.busy === "redownload" || w.source_status === "deleted" || w.source_status === "private" ? "disabled" : ""}>
                ${STATE.busy === "redownload" ? "下载中…" : "重新下载"}
              </button>
              <button type="button" class="ox-btn sm" data-act="refresh-work" data-pid="${w.pid}" ${STATE.busy === "refresh" ? "disabled" : ""}>
                ${STATE.busy === "refresh" ? "刷新中…" : "刷新详情"}
              </button>
              <button type="button" class="ox-btn sm ${isDeadWork ? "ext-highlight" : ""}" data-act="enrich-ext-work" data-pid="${w.pid}" ${STATE.busy === "enrich-ext" ? "disabled" : ""}
                      title="通过已启用的外部图库（Danbooru / Yande.re / Rule34 等）按 Pixiv ID / 本地 MD5 补全标签、分级与画师信息；均未命中且勾选下方 SauceNAO 兜底时再尝试识图">
                ${STATE.busy === "enrich-ext" ? "外站补全中…" : (isDeadWork ? "外站补全（绝版推荐）" : "外站补全")}
              </button>
              ${(isDeadWork || extRefs.length > 0) ? `
              <button type="button" class="ox-btn sm ext-fill" data-act="fill-ext-work" data-pid="${w.pid}" ${STATE.busy === "fill-ext" ? "disabled" : ""}
                      title="从已关联或可查到的外部图库下载缺失页/损坏页镜像原图（不覆盖本地健康原图）">
                ${STATE.busy === "fill-ext" ? "外站补图中…" : "外站补图"}
              </button>` : ""}
              <button type="button" class="ox-btn sm primary" data-act="edit-work-modal">编辑本地信息</button>
              <button type="button" class="ox-btn sm danger" data-act="del-work-modal" data-pid="${w.pid}">删除作品</button>
            </div>
          </div>
        </div>

        <div class="ox-side-col">
          <div class="ox-side-card" role="complementary">
            <div class="ox-side-artist" data-act="open-artist" data-folder="${esc(w.folder)}">
              <div style="height:56px;border-radius:8px;margin-bottom:10px;background:#e2e8f0;background-size:cover;background-position:center;${bgArt}"></div>
              <div style="font-weight:700;font-size:15px;display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                <span>${esc(artistLabel)}</span>
                ${artist.status === "deleted" ? `<span class="ox-badge deleted">已注销</span>` : ""}
              </div>
              <div style="font-size:12.5px;color:#6b7280;margin-top:4px">
                ${artist.uid ? `uid ${artist.uid}` : `目录 ${esc(w.folder)}`} · ${artist.works || 1} 作品 · ${artist.pages || declaredPages} 页
              </div>
            </div>

            <div class="ox-sibling-nav">
              <button type="button" class="ox-btn sm" ${data.prev_pid ? "" : "disabled"} data-act="open-work" data-pid="${data.prev_pid || ""}">← 上一篇</button>
              <button type="button" class="ox-btn sm" ${data.next_pid ? "" : "disabled"} data-act="open-work" data-pid="${data.next_pid || ""}">下一篇 →</button>
            </div>

            ${sibHtml ? `
            <div>
              <div style="font-size:12.5px;color:#6b7280;margin-bottom:8px">同画师相邻作品</div>
              <div class="ox-sib-grid">${sibHtml}</div>
            </div>` : ""}

            <button type="button" class="ox-btn sm" data-act="open-artist" data-folder="${esc(w.folder)}">查看该画师全部作品</button>
          </div>
          ${anchorsHtml}
        </div>
      </div>`;
  }

  /* ---------------- 维护工具 & 迁移预演 ---------------- */
  function renderMigPanel() {
    const p = STATE.migPlan;
    if (!p) return "";
    const sum = p.summary || {};
    const srcLabel = { digit: "已是uid", cache: "作品缓存", name: "画师名", manual: "人工指定" };
    const actLabel = { self: "不动", rename: "改名", merge: "合并" };
    const todoItems = (p.items || []).filter((x) => x.action !== "self");
    const rows = todoItems.map((x) => `
      <tr>
        <td>${esc(x.from)}</td>
        <td style="font-family:Consolas,monospace">→ ${esc(x.target)}${x.artist_name ? ` <span style="color:#6b7280">(${esc(x.artist_name)})</span>` : ""}</td>
        <td>${actLabel[x.action] || esc(x.action)}</td>
        <td>${srcLabel[x.source] || esc(x.source)}</td>
        <td>${x.files} 文件${x.subdirs ? ` / ${x.subdirs} 子目录` : ""} · ${fmtBytes(x.bytes)}</td>
        <td>${x.conflicts ? `<span style="color:#c57600">${x.conflicts} 重名(_dup)</span>` : `<span style="color:#6b7280">无</span>`}</td>
      </tr>`).join("");

    const unres = (p.unresolved || []).map((u) => `
      <li style="margin-bottom:6px">
        <b>${esc(u.from)}</b>（${u.files} 文件 / 识别出 ${u.pids || 0} 个作品${u.known ? `，已知 ${u.known}` : ""}）—
        <span style="color:#6b7280">${esc(u.reason || "暂无对应 uid")}</span>
        <span style="display:inline-flex;flex-wrap:wrap;min-width:0;gap:6px;margin-left:8px;vertical-align:middle">
          <input type="text" class="ox-ov-uid" data-folder="${esc(u.from)}" placeholder="手动 uid"
                 value="${esc(STATE.migOverrides[u.from] || "")}" style="width:96px;padding:2px 6px;font-size:12px;border:1px solid #d1d5db;border-radius:6px">
          <button type="button" class="ox-btn sm" data-act="mig-set-uid" data-folder="${esc(u.from)}">指定并重演</button>
          <button type="button" class="ox-btn sm" data-act="mig-keep" data-folder="${esc(u.from)}">保持原目录(绝版)</button>
        </span>
      </li>`).join("");

    const kept = (p.kept || []).map((k) => `
      <li><b>${esc(k.from)}</b>（${k.files} 文件）— 已标为绝版保留，不再提醒
        <button type="button" class="ox-btn sm ghost" data-act="mig-unkeep" data-folder="${esc(k.from)}">取消保留</button>
      </li>`).join("");

    const amb = (p.ambiguous || []).map((a) => `
      <li><b>${esc(a.from)}</b>（${a.files} 文件）— 候选 uid：${(a.candidates || []).join(" / ")}${a.reason ? `（${esc(a.reason)}）` : ""}</li>`).join("");

    const canRun = (sum.rename || 0) + (sum.merge || 0) > 0;
    return `
      <div class="ox-panel" style="background:#fafbfc">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px">
          <b style="font-size:14px">迁移预演结果</b>
          <span style="font-size:12.5px;color:#6b7280">
            共 ${sum.dirs || 0} 目录 · 可改名 ${sum.rename || 0} · 需合并 ${sum.merge || 0} · 已是uid ${sum.self || 0} · 已保留 ${sum.kept || 0} · 认不出 ${sum.unresolved || 0} · 冲突 ${sum.ambiguous || 0}
            ${canRun ? ` · 待搬 ${sum.files || 0} 文件（${fmtBytes(sum.bytes)}）` : ""}
          </span>
          <div style="flex:1"></div>
          ${(sum.unresolved || 0) > 0 ? `<button type="button" class="ox-btn sm" data-act="mig-identify-preview">快速识别画师并重演</button>` : ""}
          ${canRun ? `<button type="button" class="ox-btn sm primary" data-act="mig-run">确认执行迁移</button>` : ""}
          <button type="button" class="ox-btn sm" data-act="mig-close">收起</button>
        </div>
        ${rows ? `<div class="ox-tablewrap"><table class="tbl" style="width:100%;font-size:12.5px">
          <thead><tr><th>原目录</th><th>目标 uid</th><th>动作</th><th>依据</th><th>规模</th><th>重名</th></tr></thead>
          <tbody>${rows}</tbody></table></div>` : `<div style="font-size:12.5px;color:#6b7280">当前没有需要改名或合并的目录。</div>`}
        ${unres ? `<div style="margin-top:10px;font-size:12.5px"><b>以下 ${p.unresolved.length} 个目录暂认不出（可手动指定 uid 或标为绝版保持原目录）：</b><ul style="margin:6px 0 0 18px;line-height:1.8">${unres}</ul></div>` : ""}
        ${kept ? `<div style="margin-top:10px;font-size:12.5px;color:#475569"><b>已确认保留原目录（${p.kept.length} 个绝版归档）：</b><ul style="margin:6px 0 0 18px;line-height:1.7">${kept}</ul></div>` : ""}
        ${amb ? `<div style="margin-top:10px;font-size:12.5px;color:#b85b00"><b>以下 ${p.ambiguous.length} 个目录有重名/多画师混合：</b><ul style="margin:6px 0 0 18px;line-height:1.7">${amb}</ul></div>` : ""}
      </div>`;
  }

  function renderToolsView() {
    const e = STATE.enrich || {};
    const ex = STATE.enrichExt || {};
    const pct = e.total ? Math.min(100, Math.round((e.done / e.total) * 100)) : 0;
    const extPct = ex.total ? Math.min(100, Math.round((ex.done / ex.total) * 100)) : 0;
    const lastHist = (STATE.migHistory || [])[0];
    return `
      <div class="ox-tools-grid">
        <div class="ox-panel">
          <h4>本地索引与离线抢救</h4>
          <div style="font-size:12.5px;color:#6b7280;margin-bottom:10px">
            扫描下载目录并清理已删残留；离线从旧带标题文件名与伴生 <code>-简介.txt</code> 提取标题、简介与图片尺寸（完全不联网）。
          </div>
          <div class="ox-action-row">
            <button type="button" class="ox-btn sm primary" data-act="tool-scan" ${STATE.busy === "scan" ? "disabled" : ""}>${STATE.busy === "scan" ? "扫描中…" : "扫描回填"}</button>
            <button type="button" class="ox-btn sm" data-act="tool-rescue" ${STATE.busy === "rescue" ? "disabled" : ""}>${STATE.busy === "rescue" ? "抢救中…" : "本地元数据抢救"}</button>
            <button type="button" class="ox-btn sm" data-act="open-folder-root">打开下载根目录</button>
          </div>
        </div>

        <div class="ox-panel">
          <h4>在线补详情（自动止损 404）</h4>
          <div style="font-size:12.5px;color:#6b7280;margin-bottom:8px">
            当前缺元数据：<b>${e.remaining ?? "—"}</b> 条。确认 404 / 非公开的作品会自动标为绝版留存，后续不再重复请求。
          </div>
          ${e.running ? `
          <div class="ox-progress"><div style="width:${pct}%"></div></div>
          <div style="font-size:12px;color:#475569;margin-bottom:8px">
            ${e.paused ? "已暂停" : "进行中"}：${e.done}/${e.total}（成功 ${e.ok_count || 0} · 绝版404 ${e.deleted_count || 0} · 临时失败 ${e.failed_count || 0}）
          </div>` : ""}
          ${e.error ? `<div style="font-size:12px;color:#dc2626;margin-bottom:8px">${esc(e.error)}</div>` : ""}
          <div class="ox-action-row">
            ${!e.running ? `
              <button type="button" class="ox-btn sm" data-act="enrich-start" data-mode="identify">快速识别画师</button>
              <button type="button" class="ox-btn sm primary" data-act="enrich-start" data-mode="full" data-limit="300">补详情 (300条)</button>
              <button type="button" class="ox-btn sm" data-act="enrich-start" data-mode="full" data-limit="0">全量补齐</button>
            ` : `
              <button type="button" class="ox-btn sm" data-act="enrich-ctrl" data-ctrl="${e.paused ? "resume" : "pause"}">${e.paused ? "继续" : "暂停"}</button>
              <button type="button" class="ox-btn sm" data-act="enrich-ctrl" data-ctrl="stop">停止</button>
            `}
          </div>
        </div>

        <div class="ox-panel">
          <h4>外站补全绝版（Booru）</h4>
          <div style="font-size:12.5px;color:#6b7280;margin-bottom:8px">
            待补绝版作品：<b>${ex.remaining ?? "—"}</b> 篇。通过 Danbooru 等已启用外部图库按 Pixiv ID 与本地 MD5 补齐标签、分级、画师与简介（绝不覆盖手工编辑与本地抢救标题）。下方 SauceNAO 兜底默认关闭，只在 Pixiv ID 与 MD5 都未命中时才额外识图，并消耗 SauceNAO 日配额。
          </div>
          ${ex.running ? `
          <div class="ox-progress"><div style="width:${extPct}%"></div></div>
          <div style="font-size:12px;color:#475569;margin-bottom:8px">
            进行中${ex.current_pid ? `（pid ${ex.current_pid}）` : ""}：${ex.done}/${ex.total}（命中 ${ex.ok_count || 0} · 未找到 ${ex.not_found_count || 0} · 失败 ${ex.failed_count || 0}）
          </div>
          <div class="ox-sauce-taskline">当前任务 SauceNAO 兜底：<b>${ex.use_saucenao ? "已启用" : "未启用"}</b> · ${esc(extSauceQuota(ex).text)}</div>` : `
          <div style="display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:#475569;margin-bottom:10px">
            <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer">
              <input type="checkbox" id="ox_ext_recheck" ${STATE.enrichExtIncludeChecked ? "checked" : ""}> 重查已尝试过的作品
            </label>
            <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer">
              <input type="checkbox" id="ox_ext_all" ${STATE.enrichExtOnlyDead ? "" : "checked"}> 包含非绝版作品
            </label>
          </div>
          <div class="ox-sauce-box">
            ${extSauceOptionHtml("ox_ext_sauce", STATE.enrichExtUseSauce, ex)}
          </div>`}
          ${ex.error ? `<div style="font-size:12px;color:#dc2626;margin-bottom:8px">${esc(ex.error)}</div>` : ""}
          <div class="ox-action-row">
            ${!ex.running ? `
              <button type="button" class="ox-btn sm ext-highlight" data-act="enrich-ext-start" data-source="tools">开始外站补全绝版</button>
            ` : `
              <button type="button" class="ox-btn sm danger" data-act="enrich-ext-stop">停止外站补全</button>
            `}
          </div>
        </div>
      </div>

      <div class="ox-panel">
        <h4>本地回收站（<code>.trash</code>）</h4>
        <div style="font-size:12.5px;color:#6b7280;margin-bottom:10px">
          从图库移入回收站的文件暂存在 <code>pathHome/.trash</code>（扫描会自动跳过）：当前共 <b>${STATE.trashStats.files || 0}</b> 个文件 · <b>${fmtBytes(STATE.trashStats.bytes || 0)}</b>
        </div>
        <div class="ox-action-row">
          <button type="button" class="ox-btn sm" data-act="open-folder-trash">打开回收站文件夹</button>
          <button type="button" class="ox-btn sm danger" data-act="empty-trash" ${(STATE.trashStats.files || 0) ? "" : "disabled"}>清空回收站</button>
        </div>
      </div>

      <div class="ox-panel">
        <h4>旧画师目录迁移到 uid 目录</h4>
        <div style="font-size:12.5px;color:#6b7280;margin-bottom:10px">
          对查不到 uid 的彻底删号画师，请在预演面板中点「保持原目录(绝版)」，切勿合并进同一个目录。
        </div>
        <div class="ox-action-row">
          <button type="button" class="ox-btn sm primary" data-act="mig-preview">迁移预演</button>
          <button type="button" class="ox-btn sm" data-act="mig-run">直接执行迁移</button>
          <button type="button" class="ox-btn sm" data-act="mig-rollback" ${lastHist || (STATE.migPlan && STATE.migPlan.plan) ? "" : "disabled"}>
            回滚上次迁移${lastHist ? ` (${esc(lastHist.stamp)})` : ""}
          </button>
        </div>
      </div>
      ${renderMigPanel()}`;
  }

  /* ---------------- 模态框：编辑作品 / 画师 ---------------- */
  function openWorkEditModal() {
    const w = STATE.workData && STATE.workData.work;
    if (!w) return;
    closeModals();
    const mask = document.createElement("div");
    mask.className = "ox-modal-mask";
    mask.id = "ox-modal-mask";
    mask.innerHTML = `
      <div class="ox-modal">
        <h3>编辑本地作品信息（pid ${w.pid}）</h3>
        <div class="ox-form-row">
          <label>作品标题</label>
          <input type="text" id="ox_ew_title" value="${esc(w.title || "")}">
        </div>
        <div class="ox-form-row">
          <label>标签（逗号或空格分隔）</label>
          <input type="text" id="ox_ew_tags" value="${esc((w.tags || []).join(", "))}">
        </div>
        <div class="ox-form-grid-3">
          <div class="ox-form-row">
            <label>分级</label>
            <select id="ox_ew_xr">
              <option value="0" ${Number(w.xrestrict || 0) === 0 ? "selected" : ""}>全年龄</option>
              <option value="1" ${Number(w.xrestrict || 0) === 1 ? "selected" : ""}>R18</option>
              <option value="2" ${Number(w.xrestrict || 0) === 2 ? "selected" : ""}>R-18G</option>
            </select>
          </div>
          <div class="ox-form-row">
            <label>AI 标记</label>
            <select id="ox_ew_ai">
              <option value="1" ${Number(w.ai_type || 0) <= 1 ? "selected" : ""}>非 AI</option>
              <option value="2" ${Number(w.ai_type || 0) >= 2 ? "selected" : ""}>AI 生成</option>
            </select>
          </div>
          <div class="ox-form-row">
            <label>原站状态</label>
            <select id="ox_ew_st">
              <option value="unknown" ${w.source_status === "unknown" ? "selected" : ""}>未知</option>
              <option value="ok" ${w.source_status === "ok" ? "selected" : ""}>正常</option>
              <option value="deleted" ${w.source_status === "deleted" ? "selected" : ""}>原站已删(绝版)</option>
              <option value="private" ${w.source_status === "private" ? "selected" : ""}>非公开</option>
            </select>
          </div>
        </div>
        <div class="ox-form-row">
          <label>作品简介</label>
          <textarea id="ox_ew_desc" rows="5">${esc(w.description || "")}</textarea>
        </div>
        <div style="font-size:12px;color:#6b7280;margin-bottom:12px">
          保存后将标为 <code>manual</code>，后续自动补详情不会覆盖你的修改。
        </div>
        <div style="display:flex;justify-content:flex-end;gap:8px">
          <button type="button" class="ox-btn" id="ox_modal_cancel">取消</button>
          <button type="button" class="ox-btn primary" id="ox_ew_save">保存</button>
        </div>
      </div>`;
    document.body.appendChild(mask);
    mask.addEventListener("click", (ev) => { if (ev.target === mask) closeModals(); });
    document.getElementById("ox_modal_cancel").onclick = closeModals;
    document.getElementById("ox_ew_save").onclick = async () => {
      const tagsRaw = document.getElementById("ox_ew_tags").value;
      const tags = tagsRaw.split(/[,，\n]+/).map((s) => s.trim()).filter(Boolean);
      const body = {
        title: document.getElementById("ox_ew_title").value,
        tags,
        xrestrict: Number(document.getElementById("ox_ew_xr").value),
        ai_type: Number(document.getElementById("ox_ew_ai").value),
        source_status: document.getElementById("ox_ew_st").value,
        description: document.getElementById("ox_ew_desc").value,
      };
      try {
        const res = await api(`/library/work/${w.pid}`, {
          method: "PATCH",
          body: JSON.stringify(body),
        });
        STATE.workData = {
          work: res.work, images: res.images, artist: res.artist,
          prev_pid: res.prev_pid, next_pid: res.next_pid, siblings: res.siblings,
        };
        closeModals();
        render();
        showToast("已保存本地信息（手工修改受保护）");
      } catch (e) { showToast("保存失败：" + e.message, true); }
    };
  }

  function openArtistEditModal() {
    const a = STATE.artistHero;
    if (!a) return;
    closeModals();
    const mask = document.createElement("div");
    mask.className = "ox-modal-mask";
    mask.id = "ox-modal-mask";
    mask.innerHTML = `
      <div class="ox-modal">
        <h3>编辑画师信息（目录：${esc(a.folder)}）</h3>
        <div class="ox-form-row">
          <label>画师显示名称 / 备注名</label>
          <input type="text" id="ox_ea_name" value="${esc(a.name || "")}">
        </div>
        <div class="ox-form-row">
          <label>账号状态</label>
          <select id="ox_ea_status">
            <option value="ok" ${a.status !== "deleted" ? "selected" : ""}>正常</option>
            <option value="deleted" ${a.status === "deleted" ? "selected" : ""}>已注销（绝版画师）</option>
          </select>
        </div>
        <div class="ox-form-row">
          <label style="display:flex;align-items:center;gap:8px;cursor:pointer">
            <input type="checkbox" id="ox_ea_skip" ${a.skip_migrate ? "checked" : ""}>
            <span>保持原目录（迁移预演不再提示未知 uid）</span>
          </label>
        </div>
        <div style="display:flex;justify-content:flex-end;gap:8px">
          <button type="button" class="ox-btn" id="ox_modal_cancel">取消</button>
          <button type="button" class="ox-btn primary" id="ox_ea_save">保存</button>
        </div>
      </div>`;
    document.body.appendChild(mask);
    mask.addEventListener("click", (ev) => { if (ev.target === mask) closeModals(); });
    document.getElementById("ox_modal_cancel").onclick = closeModals;
    document.getElementById("ox_ea_save").onclick = async () => {
      try {
        const res = await api("/library/artist/meta", {
          method: "POST",
          body: JSON.stringify({
            folder: a.folder,
            name: document.getElementById("ox_ea_name").value,
            status: document.getElementById("ox_ea_status").value,
            skip_migrate: document.getElementById("ox_ea_skip").checked,
          }),
        });
        STATE.artistHero = Object.assign({}, STATE.artistHero, res.artist, {
          skip_migrate: !!res.artist.skip_migrate,
        });
        closeModals();
        render();
        showToast("画师信息已保存");
      } catch (e) { showToast("保存失败：" + e.message, true); }
    };
  }

  function closeModals() {
    if (STATE.activeDlModalTimer) {
      clearInterval(STATE.activeDlModalTimer);
      STATE.activeDlModalTimer = null;
    }
    const el = document.getElementById("ox-modal-mask");
    if (el) el.remove();
  }

  function openDeleteConfirmModal({ title, desc, onConfirm }) {
    closeModals();
    const mask = document.createElement("div");
    mask.className = "ox-modal-mask";
    mask.id = "ox-modal-mask";
    mask.innerHTML = `
      <div class="ox-modal">
        <h3>${esc(title)}</h3>
        <div style="font-size:13px;color:#475569;margin-bottom:14px;line-height:1.6">${esc(desc)}</div>
        <div class="ox-form-row">
          <label>处理方式</label>
          <select id="ox_del_mode">
            <option value="trash">移入本地回收站（pathHome/.trash，可手动找回）</option>
            <option value="delete">彻底删除磁盘文件与库记录（不可恢复）</option>
            <option value="db_only">仅从本地浏览库移除记录（保留磁盘文件）</option>
          </select>
        </div>
        <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:16px">
          <button type="button" class="ox-btn" id="ox_modal_cancel">取消</button>
          <button type="button" class="ox-btn danger" id="ox_del_ok">确认删除</button>
        </div>
      </div>`;
    document.body.appendChild(mask);
    mask.addEventListener("click", (ev) => { if (ev.target === mask) closeModals(); });
    document.getElementById("ox_modal_cancel").onclick = closeModals;
    document.getElementById("ox_del_ok").onclick = async () => {
      const mode = document.getElementById("ox_del_mode").value;
      closeModals();
      await onConfirm(mode);
    };
  }

  function openBatchTagsModal() {
    const pids = Array.from(STATE.selectedPids);
    if (!pids.length) return;
    closeModals();
    const mask = document.createElement("div");
    mask.className = "ox-modal-mask";
    mask.id = "ox-modal-mask";
    mask.innerHTML = `
      <div class="ox-modal">
        <h3>批量增删标签（已选 ${pids.length} 个作品）</h3>
        <div class="ox-form-row">
          <label>要添加的标签（逗号分隔）</label>
          <input type="text" id="ox_bt_add" placeholder="例如：白タイツ, 精选">
        </div>
        <div class="ox-form-row">
          <label>要移除的标签（逗号分隔）</label>
          <input type="text" id="ox_bt_rem" placeholder="留空表示不移除">
        </div>
        <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:14px">
          <button type="button" class="ox-btn" id="ox_modal_cancel">取消</button>
          <button type="button" class="ox-btn primary" id="ox_bt_save">应用</button>
        </div>
      </div>`;
    document.body.appendChild(mask);
    mask.addEventListener("click", (ev) => { if (ev.target === mask) closeModals(); });
    document.getElementById("ox_modal_cancel").onclick = closeModals;
    document.getElementById("ox_bt_save").onclick = async () => {
      const splitTags = (s) => s.split(/[,，\n]+/).map((x) => x.trim()).filter(Boolean);
      const add = splitTags(document.getElementById("ox_bt_add").value);
      const rem = splitTags(document.getElementById("ox_bt_rem").value);
      try {
        if (add.length) await api("/library/batch", { method: "POST", body: JSON.stringify({ action: "add_tags", pids, tags: add }) });
        if (rem.length) await api("/library/batch", { method: "POST", body: JSON.stringify({ action: "remove_tags", pids, tags: rem }) });
        closeModals();
        await reloadAndRender();
        showToast(`已更新 ${pids.length} 个作品标签`);
      } catch (e) { showToast("批量更新失败：" + e.message, true); }
    };
  }

  function openBatchFlagsModal() {
    const pids = Array.from(STATE.selectedPids);
    if (!pids.length) return;
    closeModals();
    const mask = document.createElement("div");
    mask.className = "ox-modal-mask";
    mask.id = "ox-modal-mask";
    mask.innerHTML = `
      <div class="ox-modal">
        <h3>批量设置分级与状态（已选 ${pids.length} 个作品）</h3>
        <div class="ox-form-row">
          <label>分级</label>
          <select id="ox_bf_xr">
            <option value="">不修改</option>
            <option value="0">全年龄</option>
            <option value="1">R18</option>
            <option value="2">R-18G</option>
          </select>
        </div>
        <div class="ox-form-row">
          <label>AI 标记</label>
          <select id="ox_bf_ai">
            <option value="">不修改</option>
            <option value="1">非 AI</option>
            <option value="2">AI 生成</option>
          </select>
        </div>
        <div class="ox-form-row">
          <label>原站状态</label>
          <select id="ox_bf_st">
            <option value="">不修改</option>
            <option value="ok">正常</option>
            <option value="deleted">原站已删(绝版)</option>
            <option value="private">非公开</option>
          </select>
        </div>
        <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:14px">
          <button type="button" class="ox-btn" id="ox_modal_cancel">取消</button>
          <button type="button" class="ox-btn primary" id="ox_bf_save">应用</button>
        </div>
      </div>`;
    document.body.appendChild(mask);
    mask.addEventListener("click", (ev) => { if (ev.target === mask) closeModals(); });
    document.getElementById("ox_modal_cancel").onclick = closeModals;
    document.getElementById("ox_bf_save").onclick = async () => {
      const payload = { action: "set_flags", pids };
      const xr = document.getElementById("ox_bf_xr").value;
      const ai = document.getElementById("ox_bf_ai").value;
      const st = document.getElementById("ox_bf_st").value;
      if (xr !== "") payload.xrestrict = Number(xr);
      if (ai !== "") payload.ai_type = Number(ai);
      if (st !== "") payload.source_status = st;
      try {
        await api("/library/batch", { method: "POST", body: JSON.stringify(payload) });
        closeModals();
        await reloadAndRender();
        showToast(`已更新 ${pids.length} 个作品标记`);
      } catch (e) { showToast("批量更新失败：" + e.message, true); }
    };
  }

  async function ensureDlSettings() {
    if (STATE.dlSettings) return STATE.dlSettings;
    try {
      STATE.dlSettings = await api("/download/settings");
    } catch (_) {
      STATE.dlSettings = { preview: true, size: "original" };
    }
    return STATE.dlSettings;
  }

  function isUserBusy(container) {
    const sel = window.getSelection && window.getSelection();
    if (sel && !sel.isCollapsed && String(sel).trim().length > 0) {
      if (!container || !sel.anchorNode || container.contains(sel.anchorNode)) return true;
    }
    const ae = document.activeElement;
    if (ae && container && container.contains(ae) && /^(INPUT|TEXTAREA|SELECT)$/.test(ae.tagName)) {
      return true;
    }
    return false;
  }

  function isDlActiveStatus(st) {
    return st === "running" || st === "pending" || st === "paused";
  }

  function clearDlTaskState() {
    if (STATE.dlTimer) {
      clearInterval(STATE.dlTimer);
      STATE.dlTimer = null;
    }
    STATE.dlTask = null;
    STATE.dlBannerHidden = false;
  }

  async function syncDlTaskBanner({ renderNow = true } = {}) {
    if (!STATE.dlTask) return;
    const prev = STATE.dlTask;
    try {
      const res = await api("/download/tasks");
      const hit = (res.items || []).find((x) => Number(x.id) === Number(prev.id));
      if (!hit || hit.status === "cancelled") {
        clearDlTaskState();
        if (renderNow) render();
        return;
      }
      STATE.dlTask = Object.assign({ uid: String(prev.uid || hit.target || "") }, hit);
      if (isDlActiveStatus(hit.status)) {
        if (!STATE.dlTimer && STATE.mounted) {
          startUserDlPolling(hit.id, STATE.dlTask.uid);
        }
      } else if (STATE.dlTimer) {
        clearInterval(STATE.dlTimer);
        STATE.dlTimer = null;
      }
      if (renderNow) render();
    } catch (_) {}
  }

  function startUserDlPolling(taskId, uid) {
    if (STATE.dlTimer) {
      clearInterval(STATE.dlTimer);
      STATE.dlTimer = null;
    }
    let lastSig = "";
    STATE.dlTimer = setInterval(async () => {
      if (!STATE.mounted) {
        clearInterval(STATE.dlTimer);
        STATE.dlTimer = null;
        return;
      }
      try {
        const res = await api("/download/tasks");
        const found = (res.items || []).find((x) => Number(x.id) === Number(taskId));
        if (!found) {
          clearDlTaskState();
          render();
          return;
        }
        if (found.status === "cancelled") {
          clearDlTaskState();
          STATE.cacheBust = Date.now();
          if (typeof global.loadDownloads === "function") {
            global.loadDownloads().catch(() => {});
          }
          showToast(found.message || "已取消下载", false);
          if (STATE.route.view === "artists" || STATE.route.view === "artist") {
            await reloadAndRender();
          } else {
            render();
          }
          return;
        }
        STATE.dlTask = Object.assign({ uid: String(uid) }, found);
        const sig = JSON.stringify([
          found.status, found.done, found.total,
          found.skipped, found.file_count, found.message,
          found.cancel_requested, found.cur_file, found.cur_bytes, found.cur_total_bytes,
        ]);
        if (isDlActiveStatus(found.status)) {
          if (sig !== lastSig && !STATE.dlBannerHidden && !isUserBusy(STATE.root)) {
            lastSig = sig;
            render();
          }
          return;
        }
        clearInterval(STATE.dlTimer);
        STATE.dlTimer = null;
        STATE.cacheBust = Date.now();
        if (typeof global.loadDownloads === "function") {
          global.loadDownloads().catch(() => {});
        }
        showToast(
          found.message || (found.status === "done" ? "画师下载完成" : "画师下载失败"),
          found.status === "error"
        );
        if (STATE.route.view === "artists" || STATE.route.view === "artist") {
          await reloadAndRender();
        } else {
          render();
        }
      } catch (_) {}
    }, 1500);
  }

  async function openArtistDownloadModal({ uid = "", name = "", folder = "", status = "ok" } = {}) {
    const cfg = await ensureDlSettings();
    const curSize = cfg.size || "original";
    const curPrev = cfg.preview !== false;
    closeModals();
    const mask = document.createElement("div");
    mask.className = "ox-modal-mask";
    mask.id = "ox-modal-mask";
    const titleHint = name ? `（${esc(name)}）` : (folder ? `（${esc(folder)}）` : "");
    mask.innerHTML = `
      <div class="ox-modal ox-dl-modal">
        <h3>按画师 ID 下载${titleHint}</h3>
        ${status === "deleted"
          ? `<div style="font-size:12.5px;color:#b45309;background:#fef3c7;border:1px solid #fde68a;border-radius:8px;padding:8px 10px;margin-bottom:12px">该画师已标为已注销，若原站已删号可能无法拉取。</div>`
          : ""}
        <div class="ox-form-grid-2">
          <div class="ox-form-row">
            <label>画师 ID</label>
            <input type="number" id="ox_dl_uid" value="${esc(uid || "")}" placeholder="画师 ID，如 12345678">
          </div>
          <div class="ox-form-row">
            <label>最近几个（留空 = 全部）</label>
            <input type="number" id="ox_dl_limit" min="1" placeholder="留空 = 全部">
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:16px;flex-wrap:wrap;margin-bottom:12px">
          <div class="ox-form-row" style="margin-bottom:0;min-width:150px">
            <label>下载尺寸</label>
            <select id="ox_dl_size">
              <option value="original" ${curSize === "original" ? "selected" : ""}>原始尺寸</option>
              <option value="regular" ${curSize === "regular" ? "selected" : ""}>1200 宽</option>
              <option value="small" ${curSize === "small" ? "selected" : ""}>540 宽</option>
            </select>
          </div>
          <label class="ox-dl-prev-check" style="display:flex;align-items:center;gap:7px;cursor:pointer;font-size:13px;margin-top:16px">
            <input type="checkbox" id="ox_dl_prev" ${curPrev ? "checked" : ""}>
            <span>预览图</span>
          </label>
        </div>
        <div style="font-size:12px;color:#6b7280;margin-bottom:10px">
          本地已经有的作品会自动跳过（旧名目录也算），只补没下过的。
        </div>
        <div id="ox_dl_peek"></div>
        <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:14px">
          <button type="button" class="ox-btn" id="ox_modal_cancel">取消</button>
          <button type="button" class="ox-btn" id="ox_dl_peek_btn">预览</button>
          <button type="button" class="ox-btn primary" id="ox_dl_start_btn">开始下载</button>
        </div>
      </div>`;
    document.body.appendChild(mask);
    mask.addEventListener("click", (ev) => { if (ev.target === mask) closeModals(); });
    document.getElementById("ox_modal_cancel").onclick = closeModals;

    const uidEl = document.getElementById("ox_dl_uid");
    const limitEl = document.getElementById("ox_dl_limit");
    const sizeEl = document.getElementById("ox_dl_size");
    const prevEl = document.getElementById("ox_dl_prev");
    const peekBox = document.getElementById("ox_dl_peek");
    const peekBtn = document.getElementById("ox_dl_peek_btn");
    const startBtn = document.getElementById("ox_dl_start_btn");

    sizeEl.addEventListener("change", async () => {
      try {
        await api("/download/settings", { method: "POST", body: JSON.stringify({ size: sizeEl.value }) });
        STATE.dlSettings = Object.assign({}, STATE.dlSettings, { size: sizeEl.value });
        if (global.S && typeof global.S === "object") {
          global.S.dlSettings = Object.assign({}, global.S.dlSettings, { size: sizeEl.value });
        }
        showToast("默认尺寸已保存：" + sizeEl.value);
      } catch (e) { showToast("保存失败：" + e.message, true); }
    });

    prevEl.addEventListener("change", async () => {
      try {
        const val = !!prevEl.checked;
        await api("/download/settings", { method: "POST", body: JSON.stringify({ preview: val }) });
        STATE.dlSettings = Object.assign({}, STATE.dlSettings, { preview: val });
        if (global.S && typeof global.S === "object") {
          global.S.dlSettings = Object.assign({}, global.S.dlSettings, { preview: val });
        }
      } catch (e) { showToast("保存失败：" + e.message, true); }
    });

    async function doPeek() {
      const raw = String(uidEl.value || "").trim();
      if (!/^\d+$/.test(raw)) return showToast("画师 ID 要是数字", true);
      peekBtn.disabled = true;
      peekBox.innerHTML = '<div style="font-size:12.5px;color:#6b7280;padding:6px 0">取预览中…</div>';
      try {
        const r = await api(`/download/userpeek?uid=${encodeURIComponent(raw)}&limit=12`);
        const cards = (r.items || []).map((it) => `
          <div class="ox-dl-peek-card" title="${esc(it.title || "")}">
            ${it.thumb ? `
            <div class="ox-dl-peek-thumb">
              <img src="${esc(it.thumb)}" loading="lazy" alt="">
              ${it.is_ugoira ? `<span class="ox-badge ugoira" style="position:absolute;top:4px;left:4px">动图</span>` : ""}
              ${Number(it.page_count || 1) > 1 ? `<span class="ox-pages-pill" style="top:4px;right:4px;padding:1px 6px;font-size:10.5px">${it.page_count}</span>` : ""}
            </div>` : ""}
            <div class="ox-dl-peek-title">${esc(it.title || `pid ${it.pid}`)}</div>
            <div style="font-size:11px;color:#6b7280">pid ${it.pid}${!it.thumb && it.is_ugoira ? " · 动图" : ""}</div>
          </div>`).join("");
        peekBox.innerHTML = `
          <div style="font-size:12.5px;color:#374151;margin-top:4px">
            <strong>${esc(r.user_name || `uid ${r.uid}`)}</strong> · 共 ${r.total || 0} 个作品（预览最近 ${r.count || 0} 个${r.preview === false ? " · 预览图已关闭" : ""}）
          </div>
          <div class="ox-dl-peek-grid">${cards || '<div style="font-size:12.5px;color:#6b7280">没有作品</div>'}</div>`;
      } catch (e) {
        peekBox.innerHTML = `<div style="font-size:12.5px;color:#dc2626;padding:6px 0">${esc(e.message)}</div>`;
      } finally {
        peekBtn.disabled = false;
      }
    }

    async function doStart() {
      const raw = String(uidEl.value || "").trim();
      if (!/^\d+$/.test(raw)) return showToast("画师 ID 要是数字", true);
      const lim = String(limitEl.value || "").trim();
      const body = { kind: "user", uid: raw, size: sizeEl.value };
      if (lim !== "") {
        if (!/^\d+$/.test(lim) || Number(lim) <= 0) {
          return showToast("作品数要么留空，要么填正整数", true);
        }
        body.limit = Number(lim);
      }
      startBtn.disabled = true;
      try {
        const r = await api("/download", { method: "POST", body: JSON.stringify(body) });
        showToast(`任务 #${r.task.id} 已开始`);
        STATE.dlBannerHidden = false;
        STATE.dlTask = Object.assign({ uid: raw }, r.task);
        closeModals();
        if (typeof global.loadDownloads === "function") {
          global.loadDownloads().catch(() => {});
        }
        render();
        startUserDlPolling(r.task.id, raw);
      } catch (e) {
        showToast("发起失败：" + e.message, true);
      } finally {
        startBtn.disabled = false;
      }
    }

    peekBtn.onclick = doPeek;
    startBtn.onclick = doStart;
    [uidEl, limitEl].forEach((inp) => {
      inp.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") { ev.preventDefault(); doStart(); }
      });
    });
    if (!uidEl.value) uidEl.focus();
  }

  async function openActiveDownloadsModal() {
    let items = [];
    try {
      const res = await api("/download/tasks");
      items = res.items || [];
    } catch (e) {
      showToast("获取任务失败：" + e.message, true);
      return;
    }
    const active = items.filter((t) => isDlActiveStatus(t.status));
    if (!active.length) {
      if (STATE.dlTask) {
        const hit = items.find((x) => Number(x.id) === Number(STATE.dlTask.id));
        if (!hit || hit.status === "cancelled") {
          clearDlTaskState();
        } else {
          if (STATE.dlTimer) {
            clearInterval(STATE.dlTimer);
            STATE.dlTimer = null;
          }
          STATE.dlTask = Object.assign({ uid: STATE.dlTask.uid }, hit);
        }
        render();
      }
      showToast("没有正在下载中的任务");
      return;
    }

    // 同步当前画师任务横幅
    const userTask = active.find((t) => t.kind === "user");
    if (userTask) {
      STATE.dlTask = Object.assign({ uid: String(userTask.target) }, userTask);
      STATE.dlBannerHidden = false;
      if (!STATE.dlTimer) {
        startUserDlPolling(userTask.id, String(userTask.target));
      }
    }

    closeModals();
    const mask = document.createElement("div");
    mask.className = "ox-modal-mask";
    mask.id = "ox-modal-mask";
    mask.innerHTML = `
      <div class="ox-modal ox-dl-modal">
        <h3>正在下载的任务</h3>
        <div class="ox-dl-task-list" id="ox_active_dl_list"></div>
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
          ${!STATE.standalone
            ? `<button type="button" class="ox-btn" id="ox_active_dl_go">前往下载器</button>`
            : `<a class="ox-btn" href="/#download">前往下载器 ↗</a>`}
          <button type="button" class="ox-btn primary" id="ox_modal_cancel">关闭</button>
        </div>
      </div>`;
    document.body.appendChild(mask);
    mask.addEventListener("click", (ev) => { if (ev.target === mask) closeModals(); });
    document.getElementById("ox_modal_cancel").onclick = closeModals;
    const goBtn = document.getElementById("ox_active_dl_go");
    if (goBtn) {
      goBtn.onclick = () => {
        closeModals();
        if (typeof global.goWebPage === "function") global.goWebPage("download");
        else location.href = "/#download";
      };
    }

    function renderRows(list) {
      const box = document.getElementById("ox_active_dl_list");
      if (!box) return;
      if (!list.length) {
        box.innerHTML = `<div style="font-size:13px;color:#6b7280;padding:12px 0">当前任务已全部完成</div>`;
        return;
      }
      box.innerHTML = list.map((t) => {
        let badge = '<span class="ox-badge ai">下载中</span>';
        if (t.cancel_requested) badge = '<span class="ox-badge r18">取消中…</span>';
        else if (t.status === "pending") badge = '<span class="ox-badge soft">排队中</span>';
        else if (t.status === "paused") badge = '<span class="ox-badge paused">已暂停</span>';
        const kindLabel = t.kind === "pid" ? "作品" : "画师";
        const prog = Number(t.total || 0) > 1
          ? `<span class="muted">${Number(t.done || 0)}/${t.total}</span>`
          : (t.file_count ? `<span class="muted">${t.file_count} 个文件</span>` : "");
        const byteProg = fmtTaskByteProg(t);
        const byteSpan = byteProg ? `<span class="muted" title="${esc(t.cur_file || "")}">${byteProg}</span>` : "";
        const skipTag = t.skipped ? `<span class="ox-badge soft">跳过 ${t.skipped}</span>` : "";
        const btns = t.cancel_requested
          ? `<button type="button" class="ox-btn sm" disabled>下完当前图后停止…</button>`
          : `<button type="button" class="ox-btn sm ox-mdl-pause" data-id="${t.id}" data-paused="${t.status === "paused" ? "0" : "1"}">${t.status === "paused" ? "继续下载" : "暂停下载"}</button>`
            + `<button type="button" class="ox-btn sm ox-mdl-cancel" data-id="${t.id}" title="下完当前图片后取消后续下载">取消下载</button>`;
        return `
          <div class="ox-dl-task-row">
            <div class="ox-dl-task-meta">
              <div class="ox-dl-task-top">
                <span class="muted">#${t.id}</span>
                <span class="ox-badge soft">${kindLabel} ${esc(t.target)}</span>
                ${badge} ${prog} ${byteSpan} ${skipTag}
              </div>
              <div class="ox-dl-task-msg">${esc(t.message || "—")}</div>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;flex-shrink:0">${btns}</div>
          </div>`;
      }).join("");
    }

    let lastModalSig = "";

    async function refreshRows(force = false) {
      const box = document.getElementById("ox_active_dl_list");
      if (!box) return;
      try {
        const res = await api("/download/tasks");
        const curActive = (res.items || []).filter((t) => isDlActiveStatus(t.status));
        const modalSig = JSON.stringify(curActive.map((t) => [
          t.id, t.status, t.done, t.total, t.skipped, t.file_count, t.message,
          t.cancel_requested, t.cur_file, t.cur_bytes, t.cur_total_bytes,
        ]));
        if (force || (modalSig !== lastModalSig && !isUserBusy(box))) {
          lastModalSig = modalSig;
          renderRows(curActive);
        }
        if (STATE.dlTask) {
          const hit = (res.items || []).find((x) => Number(x.id) === Number(STATE.dlTask.id));
          if (!hit || hit.status === "cancelled") {
            clearDlTaskState();
            render();
          } else {
            const bSig = JSON.stringify([
              hit.status, hit.done, hit.total, hit.skipped, hit.file_count, hit.message,
              hit.cancel_requested, hit.cur_file, hit.cur_bytes, hit.cur_total_bytes,
            ]);
            const prevSig = STATE.dlTask._bSig || "";
            STATE.dlTask = Object.assign({ uid: STATE.dlTask.uid, _bSig: prevSig }, hit);
            if (!isDlActiveStatus(hit.status) && STATE.dlTimer) {
              clearInterval(STATE.dlTimer);
              STATE.dlTimer = null;
            }
            if (bSig !== prevSig && !STATE.dlBannerHidden && !isUserBusy(STATE.root)) {
              STATE.dlTask._bSig = bSig;
              render();
            }
          }
        }
        if (!curActive.length && STATE.activeDlModalTimer) {
          clearInterval(STATE.activeDlModalTimer);
          STATE.activeDlModalTimer = null;
          STATE.cacheBust = Date.now();
          if (STATE.route.view === "artists" || STATE.route.view === "artist") {
            reloadAndRender();
          }
        }
      } catch (_) {}
    }

    renderRows(active);
    lastModalSig = JSON.stringify(active.map((t) => [
      t.id, t.status, t.done, t.total, t.skipped, t.file_count, t.message,
      t.cancel_requested, t.cur_file, t.cur_bytes, t.cur_total_bytes,
    ]));
    const listEl = document.getElementById("ox_active_dl_list");
    listEl.addEventListener("click", async (ev) => {
      const pauseBtn = ev.target.closest(".ox-mdl-pause");
      if (pauseBtn) {
        const tid = pauseBtn.dataset.id;
        const wantPause = pauseBtn.dataset.paused === "1";
        pauseBtn.disabled = true;
        try {
          await api(`/download/tasks/${tid}/pause`, {
            method: "POST",
            body: JSON.stringify({ paused: wantPause }),
          });
          showToast(wantPause ? "已暂停下载" : "已继续下载");
          await refreshRows(true);
        } catch (e) {
          showToast("操作失败：" + e.message, true);
          pauseBtn.disabled = false;
        }
        return;
      }
      const cancelBtn = ev.target.closest(".ox-mdl-cancel");
      if (cancelBtn) {
        const tid = cancelBtn.dataset.id;
        cancelBtn.disabled = true;
        try {
          await api(`/download/tasks/${tid}/cancel`, { method: "POST", body: "{}" });
          showToast("已请求取消：当前图片下完后停止后续下载");
          await refreshRows(true);
        } catch (e) {
          showToast("取消失败：" + e.message, true);
          cancelBtn.disabled = false;
        }
      }
    });

    STATE.activeDlModalTimer = setInterval(() => refreshRows(false), 1500);
  }

  async function waitDownloadAndReload(taskId, pid) {
    for (let i = 0; i < 90; i++) {
      await new Promise((r) => setTimeout(r, 1200));
      try {
        const t = await api("/download/tasks");
        const found = (t.items || []).find((x) => Number(x.id) === Number(taskId));
        if (!found || found.status !== "running") {
          const r = await api(`/library/work/${pid}/reload`, { method: "POST", body: "{}" });
          STATE.cacheBust = Date.now();
          if (STATE.route.view === "work" && String(STATE.route.param) === String(pid)) {
            STATE.workData = {
              work: r.work, images: r.images, artist: r.artist,
              prev_pid: r.prev_pid, next_pid: r.next_pid, siblings: r.siblings,
            };
          }
          STATE.busy = "";
          render();
          showToast(found && found.status === "error" ? (found.message || "下载失败") : "重新下载并刷新完成");
          return;
        }
      } catch (_) { break; }
    }
    STATE.busy = "";
    render();
  }

  /* ---------------- 全屏图片查看器（独立于详情页 DOM） ---------------- */
  function openLightbox(idx) {
    const data = STATE.workData;
    if (!data) return;
    const imgs = (data.images || []).filter((i) => !i.missing);
    if (!imgs.length) return;
    const i = Math.max(0, Math.min(imgs.length - 1, Number(idx || 0)));

    closeLightbox();
    STATE.lb = {
      work: data.work,
      imgs,
      idx: i,
      fitMode: true,
      scale: 1,
      fitScale: 1,
      tx: 0,
      ty: 0,
      dragging: false,
      startX: 0,
      startY: 0,
      idleTimer: null,
    };

    const el = document.createElement("div");
    el.id = "ox-lightbox";
    el.innerHTML = `
      <div class="ox-lb-hud ox-lb-top">
        <div style="font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:45vw" id="ox_lb_title"></div>
        <span style="font-size:12.5px;color:#cbd5e1" id="ox_lb_meta"></span>
        <div style="flex:1"></div>
        <button type="button" class="ox-lb-btn" id="ox_lb_mode">1:1 原图</button>
        <button type="button" class="ox-lb-btn" id="ox_lb_close">关闭 (Esc)</button>
      </div>
      <div class="ox-lb-canvas" id="ox_lb_canvas">
        <img class="ox-lb-img" id="ox_lb_img" alt="">
        ${imgs.length > 1 ? `<button type="button" class="ox-lb-arrow prev ox-lb-hud" id="ox_lb_prev">‹</button>
          <button type="button" class="ox-lb-arrow next ox-lb-hud" id="ox_lb_next">›</button>` : ""}
      </div>
      ${imgs.length > 1 ? `
      <div class="ox-lb-hud ox-lb-thumbs" id="ox_lb_thumbs">
        ${imgs.map((im, k) => `
          <div class="ox-lb-thumb ${k === i ? "on" : ""}" data-lb-idx="${k}">
            <img src="${thumbUrl(data.work.pid, im.page)}" loading="lazy">
          </div>`).join("")}
      </div>` : ""}`;
    document.body.appendChild(el);

    const canvas = document.getElementById("ox_lb_canvas");
    const imgEl = document.getElementById("ox_lb_img");

    function wakeHud() {
      el.classList.remove("ox-hud-idle");
      clearTimeout(STATE.lb.idleTimer);
      STATE.lb.idleTimer = setTimeout(() => {
        if (STATE.lb && !STATE.lb.dragging) el.classList.add("ox-hud-idle");
      }, 2200);
    }

    function computeFitScale() {
      const cw = Math.max(200, canvas.clientWidth - 28);
      const ch = Math.max(200, canvas.clientHeight - 28);
      const nw = imgEl.naturalWidth || 1000;
      const nh = imgEl.naturalHeight || 1000;
      return Math.min(cw / nw, ch / nh, 1);
    }

    function applyTransform() {
      if (!STATE.lb) return;
      imgEl.style.transform = `translate3d(${STATE.lb.tx}px, ${STATE.lb.ty}px, 0) scale(${STATE.lb.scale})`;
      const btn = document.getElementById("ox_lb_mode");
      if (btn) {
        const pct = Math.round(STATE.lb.scale * 100);
        btn.textContent = STATE.lb.fitMode ? `1:1 原图 (${pct}%)` : `适应窗口 (${pct}%)`;
      }
    }

    function showPage(newIdx) {
      if (!STATE.lb) return;
      const lb = STATE.lb;
      lb.idx = (newIdx + lb.imgs.length) % lb.imgs.length;
      const cur = lb.imgs[lb.idx];
      lb.fitMode = true;
      lb.tx = 0;
      lb.ty = 0;

      document.getElementById("ox_lb_title").textContent = lb.work.title || `pid ${lb.work.pid}`;
      const dim = cur.width ? ` · ${cur.width}×${cur.height}` : "";
      const lbSrc = String(cur.source_site || "pixiv").toLowerCase();
      const lbSrcMap = { danbooru: "Danbooru", yandere: "Yande.re", konachan: "Konachan", gelbooru: "Gelbooru", rule34: "Rule34", safebooru: "Safebooru" };
      const lbSrcTxt = (lbSrc && lbSrc !== "pixiv") ? ` · ${lbSrcMap[lbSrc] || cur.source_site} 镜像` : "";
      document.getElementById("ox_lb_meta").textContent = `${lb.idx + 1} / ${lb.imgs.length}${dim} · ${fmtBytes(cur.bytes)}${lbSrcTxt}`;
      el.querySelectorAll(".ox-lb-thumb").forEach((t) => {
        t.classList.toggle("on", Number(t.dataset.lbIdx) === lb.idx);
      });
      const activeThumb = el.querySelector(".ox-lb-thumb.on");
      if (activeThumb) activeThumb.scrollIntoView({ behavior: "smooth", inline: "center", block: "nearest" });

      imgEl.onload = () => {
        if (!STATE.lb) return;
        STATE.lb.fitScale = computeFitScale();
        STATE.lb.scale = STATE.lb.fitMode ? STATE.lb.fitScale : 1;
        applyTransform();
      };
      imgEl.src = dlFileUrl(cur.abs || cur.file);
      wakeHud();
    }

    function toggleMode() {
      if (!STATE.lb) return;
      STATE.lb.fitScale = computeFitScale();
      STATE.lb.fitMode = !STATE.lb.fitMode;
      STATE.lb.scale = STATE.lb.fitMode ? STATE.lb.fitScale : 1;
      STATE.lb.tx = 0;
      STATE.lb.ty = 0;
      applyTransform();
      wakeHud();
    }

    canvas.addEventListener("wheel", (ev) => {
      if (!STATE.lb) return;
      ev.preventDefault();
      const factor = ev.deltaY < 0 ? 1.14 : 0.88;
      const next = Math.max(0.25, Math.min(4, STATE.lb.scale * factor));
      STATE.lb.fitMode = false;
      STATE.lb.scale = next;
      applyTransform();
      wakeHud();
    }, { passive: false });

    canvas.addEventListener("mousedown", (ev) => {
      if (!STATE.lb || ev.button !== 0 || ev.target.closest("button")) return;
      STATE.lb.dragging = true;
      STATE.lb.moved = false;
      STATE.lb.startX = ev.clientX - STATE.lb.tx;
      STATE.lb.startY = ev.clientY - STATE.lb.ty;
      canvas.classList.add("dragging");
      wakeHud();
    });

    canvas.addEventListener("dblclick", (ev) => {
      if (ev.target.closest("button")) return;
      toggleMode();
    });

    const onMove = (ev) => {
      if (!STATE.lb) return;
      wakeHud();
      if (!STATE.lb.dragging) return;
      STATE.lb.moved = true;
      STATE.lb.tx = ev.clientX - STATE.lb.startX;
      STATE.lb.ty = ev.clientY - STATE.lb.startY;
      applyTransform();
    };
    const onUp = () => {
      if (!STATE.lb) return;
      STATE.lb.dragging = false;
      canvas.classList.remove("dragging");
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);

    const touch = {
      mode: "none",
      startX: 0,
      startY: 0,
      lastX: 0,
      lastY: 0,
      origTx: 0,
      origTy: 0,
      moved: false,
      startDist: 0,
      startScale: 1,
      lastTapTime: 0,
      lastTapX: 0,
      lastTapY: 0,
      tapTimer: null,
    };

    canvas.addEventListener("touchstart", (ev) => {
      if (!STATE.lb || ev.target.closest("button, .ox-lb-thumbs, .ox-lb-top")) return;
      const lb = STATE.lb;
      const base = lb.fitScale || 1;
      const relScale = lb.scale / base;
      if (ev.touches.length === 2) {
        ev.preventDefault();
        clearTimeout(touch.tapTimer);
        touch.tapTimer = null;
        touch.mode = "pinch";
        touch.moved = true;
        lb.dragging = true;
        const dx = ev.touches[0].clientX - ev.touches[1].clientX;
        const dy = ev.touches[0].clientY - ev.touches[1].clientY;
        touch.startDist = Math.hypot(dx, dy) || 1;
        touch.startScale = lb.scale;
      } else if (ev.touches.length === 1) {
        ev.preventDefault();
        const t = ev.touches[0];
        touch.startX = touch.lastX = t.clientX;
        touch.startY = touch.lastY = t.clientY;
        touch.origTx = lb.tx;
        touch.origTy = lb.ty;
        touch.moved = false;
        touch.mode = relScale > 1.05 ? "pan" : "swipe";
        lb.dragging = touch.mode === "pan";
      }
    }, { passive: false });

    canvas.addEventListener("touchmove", (ev) => {
      if (!STATE.lb || touch.mode === "none") return;
      const lb = STATE.lb;
      const base = lb.fitScale || 1;
      if (touch.mode === "pinch" && ev.touches.length >= 2) {
        ev.preventDefault();
        const dx = ev.touches[0].clientX - ev.touches[1].clientX;
        const dy = ev.touches[0].clientY - ev.touches[1].clientY;
        const dist = Math.hypot(dx, dy) || 1;
        const next = Math.max(base, Math.min(base * 5, touch.startScale * (dist / touch.startDist)));
        lb.scale = next;
        lb.fitMode = (next / base) <= 1.02;
        if (lb.fitMode) {
          lb.tx = 0;
          lb.ty = 0;
        }
        applyTransform();
      } else if (ev.touches.length === 1 && (touch.mode === "pan" || touch.mode === "swipe")) {
        ev.preventDefault();
        const t = ev.touches[0];
        const dx = t.clientX - touch.startX;
        const dy = t.clientY - touch.startY;
        touch.lastX = t.clientX;
        touch.lastY = t.clientY;
        if (Math.hypot(dx, dy) > 8) touch.moved = true;
        if (touch.mode === "pan") {
          lb.tx = touch.origTx + dx;
          lb.ty = touch.origTy + dy;
          applyTransform();
        }
      }
    }, { passive: false });

    canvas.addEventListener("touchend", (ev) => {
      if (!STATE.lb) return;
      const lb = STATE.lb;
      const base = lb.fitScale || 1;
      if (ev.touches.length > 0) {
        if (touch.mode === "pinch" && ev.touches.length === 1) {
          touch.mode = "none";
          lb.dragging = false;
        }
        return;
      }
      const prevMode = touch.mode;
      touch.mode = "none";
      lb.dragging = false;
      if (prevMode === "swipe") {
        const dx = touch.lastX - touch.startX;
        const dy = touch.lastY - touch.startY;
        const relScale = lb.scale / base;
        if (relScale <= 1.05 && Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 1.3) {
          if (lb.imgs.length > 1) showPage(lb.idx + (dx < 0 ? 1 : -1));
          return;
        }
      }
      if (!touch.moved && (prevMode === "pan" || prevMode === "swipe")) {
        const now = Date.now();
        const isDoubleTap = (now - touch.lastTapTime) < 280
          && Math.hypot(touch.startX - touch.lastTapX, touch.startY - touch.lastTapY) < 36;
        if (isDoubleTap) {
          clearTimeout(touch.tapTimer);
          touch.tapTimer = null;
          touch.lastTapTime = 0;
          const relScale = lb.scale / base;
          if (relScale > 1.05) {
            lb.fitMode = true;
            lb.scale = base;
            lb.tx = 0;
            lb.ty = 0;
          } else {
            lb.fitMode = false;
            lb.scale = base * 2.2;
            lb.tx = 0;
            lb.ty = 0;
          }
          applyTransform();
        } else {
          touch.lastTapTime = now;
          touch.lastTapX = touch.startX;
          touch.lastTapY = touch.startY;
          clearTimeout(touch.tapTimer);
          touch.tapTimer = setTimeout(() => {
            touch.tapTimer = null;
            if (!STATE.lb) return;
            const hidden = el.classList.toggle("ox-lb-hud-hidden");
            if (!hidden) wakeHud();
          }, 260);
        }
      }
    }, { passive: false });

    canvas.addEventListener("touchcancel", () => {
      touch.mode = "none";
      if (STATE.lb) STATE.lb.dragging = false;
      clearTimeout(touch.tapTimer);
      touch.tapTimer = null;
    });

    STATE.lb.cleanup = () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      clearTimeout(touch.tapTimer);
      clearTimeout(STATE.lb && STATE.lb.idleTimer);
    };

    document.getElementById("ox_lb_close").onclick = closeLightbox;
    document.getElementById("ox_lb_mode").onclick = toggleMode;
    const prevBtn = document.getElementById("ox_lb_prev");
    const nextBtn = document.getElementById("ox_lb_next");
    if (prevBtn) prevBtn.onclick = () => showPage(STATE.lb.idx - 1);
    if (nextBtn) nextBtn.onclick = () => showPage(STATE.lb.idx + 1);
    const thumbs = document.getElementById("ox_lb_thumbs");
    if (thumbs) {
      thumbs.addEventListener("click", (ev) => {
        const t = ev.target.closest(".ox-lb-thumb");
        if (t) showPage(Number(t.dataset.lbIdx));
      });
    }
    STATE.lb.step = (d) => showPage(STATE.lb.idx + d);
    showPage(i);
  }

  function closeLightbox() {
    if (STATE.lb && STATE.lb.cleanup) STATE.lb.cleanup();
    STATE.lb = null;
    const el = document.getElementById("ox-lightbox");
    if (el) el.remove();
  }

  /* ---------------- 独立外站离线图库（/api/booru_lib/*） ---------------- */
  function safeHttpUrl(raw) {
    const s = String(raw || "").trim();
    return /^https?:\/\//i.test(s) ? s : "";
  }

  function booruSiteLabel(site) {
    const bl = STATE.booruLib;
    const map = (bl.stats && bl.stats.site_labels) || {
      danbooru: "Danbooru", yandere: "Yande.re", konachan: "Konachan",
      gelbooru: "Gelbooru", rule34: "Rule34.xxx", safebooru: "Safebooru",
    };
    const k = String(site || "").toLowerCase();
    return map[k] || site || "外站";
  }

  function booruRatingText(r) {
    const k = String(r || "").toLowerCase();
    if (k === "e") return "R18";
    if (k === "q") return "存疑";
    if (k === "s") return "敏感";
    return "安全";
  }

  async function loadBooruLibData() {
    const bl = STATE.booruLib;
    const qs = new URLSearchParams();
    if (bl.site) qs.set("site", bl.site);
    if (bl.rating) qs.set("rating", bl.rating);
    if (bl.tag) qs.set("tag", bl.tag);
    if (bl.q) qs.set("q", bl.q);
    qs.set("sort", bl.sort || "newest");
    qs.set("page", String(bl.page || 1));
    qs.set("per_page", String(bl.perPage || 48));
    const [stats, works] = await Promise.all([
      api("/booru_lib/stats"),
      api("/booru_lib/works?" + qs.toString()),
    ]);
    bl.stats = stats;
    bl.data = works;
  }

  function renderBooruLibTopControls() {
    const bl = STATE.booruLib;
    const st = bl.stats || {};
    const bySite = st.by_site || {};
    const siteLabels = st.site_labels || {
      danbooru: "Danbooru", yandere: "Yande.re", konachan: "Konachan",
      gelbooru: "Gelbooru", rule34: "Rule34.xxx", safebooru: "Safebooru",
    };
    const siteOpts = Object.keys(siteLabels).map((sk) => {
      const cnt = Number(bySite[sk] || 0);
      return `<option value="${esc(sk)}" ${bl.site === sk ? "selected" : ""}>${esc(siteLabels[sk])}${cnt ? ` (${cnt})` : ""}</option>`;
    }).join("");

    return `
      <div class="ox-navrow">
        <select class="ox-select" id="ox_bl_site">
          <option value="" ${!bl.site ? "selected" : ""}>全部站点 (${Number(st.total || 0)})</option>
          ${siteOpts}
        </select>
        <select class="ox-select" id="ox_bl_rating">
          <option value="" ${!bl.rating ? "selected" : ""}>全部分级</option>
          <option value="g" ${bl.rating === "g" ? "selected" : ""}>安全 (g)</option>
          <option value="s" ${bl.rating === "s" ? "selected" : ""}>敏感 (s)</option>
          <option value="q" ${bl.rating === "q" ? "selected" : ""}>存疑 (q)</option>
          <option value="e" ${bl.rating === "e" ? "selected" : ""}>R18 (e)</option>
        </select>
        <div class="ox-searchbox">
          <input id="ox_bl_q" type="text" placeholder="搜画师 / 标签 / 帖子 ID / 来源" value="${esc(bl.q || "")}">
          <button type="button" class="ox-btn sm primary" data-act="booru-search">搜索</button>
          ${bl.q || bl.tag ? `<button type="button" class="ox-btn sm" data-act="booru-clear">清除</button>` : ""}
        </div>
        <div class="ox-sort-row">
          <span>排序</span>
          <select class="ox-select" id="ox_bl_sort">
            <option value="newest" ${bl.sort === "newest" ? "selected" : ""}>最新入库</option>
            <option value="score" ${bl.sort === "score" ? "selected" : ""}>评分最高</option>
            <option value="oldest" ${bl.sort === "oldest" ? "selected" : ""}>最早入库</option>
          </select>
          <button type="button" class="ox-btn sm" data-act="booru-scan" ${bl.scanning ? "disabled" : ""}>
            ${bl.scanning ? "扫描中…" : "扫描缺失"}
          </button>
        </div>
      </div>
      <div class="ox-bl-meta-bar">
        <span>共 <b>${Number(st.total || 0)}</b> 张外站作品 · 占用 <b>${fmtBytes(st.total_bytes || 0)}</b>${Number(st.missing || 0) > 0 ? ` · <span style="color:#dc2626">缺失 ${st.missing} 张</span>` : ""}</span>
        ${bl.tag ? `<span class="ox-badge manual">标签筛选：${esc(bl.tag)} <span style="cursor:pointer;margin-left:4px" data-act="booru-clear-tag">✕</span></span>` : ""}
      </div>`;
  }

  function renderBooruLibView() {
    const bl = STATE.booruLib;
    const data = bl.data || { total: 0, page: 1, per_page: bl.perPage, items: [] };
    const items = Array.isArray(data.items) ? data.items : [];
    if (!items.length) {
      return `<div class="ox-empty">外站离线图库暂无符合条件的作品（可在「外部图库 → 多站检索」中一键收藏）</div>`;
    }
    const cards = items.map((w) => {
      const thumb = `/api/booru_lib/img/${encodeURIComponent(w.id)}?thumb=1`;
      const ratingCls = w.rating === "e" ? "r18" : (w.rating === "q" ? "miss" : "soft");
      const dim = (w.width && w.height) ? `${w.width}×${w.height}` : "";
      return `
        <div class="ox-bl-card" data-act="booru-open-work" data-id="${w.id}">
          <div class="ox-bl-thumb">
            <img src="${esc(thumb)}" loading="lazy" decoding="async" alt="">
            <div class="ox-bl-badges">
              <span class="ox-badge soft">${esc(booruSiteLabel(w.site))}</span>
              <span class="ox-badge ${ratingCls}">${esc(booruRatingText(w.rating))}</span>
            </div>
            ${w.missing ? `<span class="ox-badge miss" style="position:absolute;bottom:6px;right:6px">文件缺失</span>` : ""}
          </div>
          <div class="ox-bl-info">
            <div class="ox-bl-title" title="${esc(w.artist || `${w.site} #${w.post_id}`)}">${esc(w.artist || `#${w.post_id}`)}</div>
            <div class="ox-bl-sub">
              <span>★ ${Number(w.score || 0)}</span>
              <span>${esc(dim || fmtBytes(w.bytes || 0))}</span>
            </div>
          </div>
        </div>`;
    }).join("");

    const total = Number(data.total || 0);
    const page = Number(data.page || bl.page || 1);
    const perPage = Number(data.per_page || bl.perPage || 48);
    const maxPage = Math.max(1, Math.ceil(total / perPage));

    return `
      <div class="ox-bl-grid">${cards}</div>
      ${maxPage > 1 ? `
      <div class="ox-pager">
        <button type="button" class="ox-btn sm" data-act="booru-page" data-page="${Math.max(1, page - 1)}" ${page <= 1 ? "disabled" : ""}>← 上一页</button>
        <span style="font-size:13px;color:#6b7280">第 ${page} / ${maxPage} 页（共 ${total} 条）</span>
        <button type="button" class="ox-btn sm" data-act="booru-page" data-page="${Math.min(maxPage, page + 1)}" ${page >= maxPage ? "disabled" : ""}>下一页 →</button>
      </div>` : ""}`;
  }

  async function openBooruLibDetailModal(workId) {
    let res;
    try {
      res = await api(`/booru_lib/work/${encodeURIComponent(workId)}`);
    } catch (e) {
      showToast("读取外站作品详情失败：" + e.message, true);
      return;
    }
    const w = res && res.work;
    if (!w) return;
    closeModals();

    const imgUrl = `/api/booru_lib/img/${encodeURIComponent(w.id)}`;
    const postHref = safeHttpUrl(w.post_url);
    const srcHref = safeHttpUrl(w.source_url);
    const pixivHref = w.pixiv_id ? `https://www.pixiv.net/artworks/${encodeURIComponent(w.pixiv_id)}` : "";
    const tagDetails = Array.isArray(w.tag_details) ? w.tag_details : [];
    const catOrder = ["artist", "copyright", "character", "general", "meta"];
    const catNames = { artist: "画师", copyright: "作品", character: "角色", general: "通用", meta: "元标签" };
    const grouped = {};
    for (const td of tagDetails) {
      const cat = String(td.category || "general").toLowerCase();
      if (!grouped[cat]) grouped[cat] = [];
      grouped[cat].push(td);
    }
    const tagsHtml = catOrder.map((cat) => {
      const arr = grouped[cat] || [];
      if (!arr.length) return "";
      const catCls = ["artist", "character", "copyright", "meta"].includes(cat) ? `cat-${cat}` : "";
      return `
        <div style="margin-bottom:8px">
          <div style="font-size:11.5px;color:#6b7280;margin-bottom:4px">${esc(catNames[cat] || cat)}</div>
          <div style="display:flex;flex-wrap:wrap;gap:5px">
            ${arr.map((td) => {
              const t = String(td.tag || "");
              const zhRaw = String(td.zh_name || "").trim();
              const zhShort = zhRaw ? zhRaw.split("|")[0].trim() : "";
              const label = zhShort ? `${zhShort} (${t})` : t;
              return `<button type="button" class="ox-tag-chip ${catCls}" data-bl-tag="${esc(t)}" title="${esc(t)}${zhRaw ? " / " + esc(zhRaw) : ""}">${esc(label)}</button>`;
            }).join("")}
          </div>
        </div>`;
    }).join("");

    const mask = document.createElement("div");
    mask.id = "ox-modal-mask";
    mask.className = "ox-modal-mask";
    mask.innerHTML = `
      <div class="ox-modal ox-bl-modal">
        <div class="ox-bl-modal-img">
          <img src="${esc(imgUrl)}" alt="">
        </div>
        <div class="ox-bl-modal-side">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
            <div style="font-weight:700;font-size:15px">${esc(booruSiteLabel(w.site))} #${esc(w.post_id)}</div>
            <button type="button" class="ox-btn sm" id="ox_bl_mclose">关闭</button>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;font-size:12.5px">
            <span class="ox-badge ${w.rating === "e" ? "r18" : "soft"}">${esc(booruRatingText(w.rating))}</span>
            <span class="ox-badge soft">★ ${Number(w.score || 0)}</span>
            ${(w.width && w.height) ? `<span class="ox-badge soft">${w.width}×${w.height}</span>` : ""}
            <span class="ox-badge soft">${fmtBytes(w.bytes || 0)}</span>
          </div>
          <div style="font-size:12.5px;color:#4b5563;line-height:1.7">
            <div>画师：<b>${esc(w.artist || "未知")}</b></div>
            <div>入库时间：${esc(fmtDate(w.downloaded_at))}</div>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:6px">
            ${postHref ? `<a class="ox-btn sm" href="${esc(postHref)}" target="_blank" rel="noopener noreferrer">原站帖子 ↗</a>` : ""}
            ${pixivHref ? `<a class="ox-btn sm" href="${esc(pixivHref)}" target="_blank" rel="noopener noreferrer">Pixiv #${esc(w.pixiv_id)} ↗</a>` : ""}
            ${srcHref && srcHref !== pixivHref ? `<a class="ox-btn sm" href="${esc(srcHref)}" target="_blank" rel="noopener noreferrer">来源链接 ↗</a>` : ""}
          </div>
          <div style="border-top:1px solid var(--ox-line-soft);padding-top:10px;flex:1;overflow-y:auto">
            ${tagsHtml || `<div style="font-size:12.5px;color:#9aa1ab">暂无标签</div>`}
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;border-top:1px solid var(--ox-line-soft);padding-top:10px">
            <button type="button" class="ox-btn sm" id="ox_bl_del_db">删除记录</button>
            <button type="button" class="ox-btn sm danger" id="ox_bl_del_file">删除记录和文件</button>
          </div>
        </div>
      </div>`;
    mask.addEventListener("click", (ev) => {
      if (ev.target === mask) { closeModals(); return; }
      const tagBtn = ev.target.closest("[data-bl-tag]");
      if (tagBtn) {
        STATE.booruLib.tag = tagBtn.dataset.blTag || "";
        STATE.booruLib.page = 1;
        closeModals();
        reloadAndRender();
      }
    });
    document.body.appendChild(mask);
    document.getElementById("ox_bl_mclose").onclick = closeModals;
    document.getElementById("ox_bl_del_db").onclick = () => deleteBooruLibWork(w.id, false);
    document.getElementById("ox_bl_del_file").onclick = () => deleteBooruLibWork(w.id, true);
  }

  async function deleteBooruLibWork(workId, deleteFile) {
    const msg = deleteFile
      ? "确定删除该外站作品记录并永久删除本地图片文件吗？"
      : "确定仅删除该外站作品的数据库记录（保留本地文件）吗？";
    if (!confirm(msg)) return;
    try {
      await api(`/booru_lib/work/${encodeURIComponent(workId)}${deleteFile ? "?delete_file=1" : ""}`, {
        method: "DELETE",
      });
      closeModals();
      showToast(deleteFile ? "已删除记录与本地文件" : "已删除记录");
      await reloadAndRender();
    } catch (e) {
      showToast("删除失败：" + e.message, true);
    }
  }

  async function scanBooruLibMissing() {
    if (STATE.booruLib.scanning) return;
    STATE.booruLib.scanning = true;
    render();
    try {
      const r = await api("/booru_lib/scan", { method: "POST" });
      showToast(`外站库扫描完成：检查 ${r.checked || 0} 条，缺失 ${r.missing || 0} 条，恢复 ${r.restored || 0} 条`);
      await loadBooruLibData();
    } catch (e) {
      showToast("扫描失败：" + e.message, true);
    } finally {
      STATE.booruLib.scanning = false;
      render();
    }
  }

  /* ---------------- 事件处理与动作调度 ---------------- */
  async function reloadAndRender() {
    await loadCurrentRoute();
    render();
  }

  async function jumpToPage(maxPages) {
    const input = document.getElementById("ox_page_jump");
    if (!input) return;
    const max = Math.max(1, Number(maxPages || input.dataset.max || 1));
    const raw = String(input.value || "").trim();
    const target = parseInt(raw, 10);
    if (!/^\d+$/.test(raw) || Number.isNaN(target) || target < 1 || target > max) {
      showToast(`请输入 1 ~ ${max} 的页码`, true);
      input.focus();
      input.select();
      return;
    }
    if (target === STATE.page) return;
    STATE.page = target;
    await reloadAndRender();
    window.scrollTo(0, 0);
  }

  function startEnrichExtPolling() {
    if (STATE.enrichExtTimer) return;
    let lastSig = "";
    STATE.enrichExtTimer = setInterval(async () => {
      if (!STATE.mounted) {
        clearInterval(STATE.enrichExtTimer);
        STATE.enrichExtTimer = null;
        return;
      }
      try {
        const st = await api("/library/enrich_ext/status");
        STATE.enrichExt = st;
        const sig = JSON.stringify([
          st.running, st.done, st.total, st.ok_count,
          st.not_found_count, st.failed_count, st.remaining, st.current_pid, st.error,
          st.use_saucenao, st.sauce_available, st.sauce_used_today, st.sauce_daily_limit,
        ]);
        if (!st.running) {
          clearInterval(STATE.enrichExtTimer);
          STATE.enrichExtTimer = null;
          showToast(
            `外站补全结束：${st.done}/${st.total}（命中 ${st.ok_count || 0} · 未找到 ${st.not_found_count || 0} · 失败 ${st.failed_count || 0}）`
          );
          if (!isUserBusy(STATE.root)) {
            await reloadAndRender();
          }
          return;
        }
        if (sig !== lastSig && !isUserBusy(STATE.root)) {
          lastSig = sig;
          render();
        }
      } catch (_) {}
    }, 1500);
  }

  function startEnrichPolling() {
    if (STATE.enrichTimer) return;
    let lastEnrichSig = "";
    STATE.enrichTimer = setInterval(async () => {
      if (!STATE.mounted || STATE.route.view !== "tools") {
        clearInterval(STATE.enrichTimer);
        STATE.enrichTimer = null;
        return;
      }
      try {
        const st = await api("/library/enrich/status");
        STATE.enrich = st;
        const sig = JSON.stringify([
          st.running, st.paused, st.done, st.total,
          st.deleted_count, st.remaining, st.error,
        ]);
        if (!st.running) {
          clearInterval(STATE.enrichTimer);
          STATE.enrichTimer = null;
          showToast(`补详情完成（${st.done}/${st.total}，绝版404 ${st.deleted_count || 0}）`);
          if (!isUserBusy(STATE.root)) render();
          return;
        }
        if (sig !== lastEnrichSig && !isUserBusy(STATE.root)) {
          lastEnrichSig = sig;
          render();
        }
      } catch (_) {}
    }, 1400);
  }

  function collectOverridesFromDom() {
    if (!STATE.root) return;
    STATE.root.querySelectorAll(".ox-ov-uid").forEach((inp) => {
      const f = inp.dataset.folder;
      const v = inp.value.trim();
      if (v && /^\d+$/.test(v)) STATE.migOverrides[f] = Number(v);
      else delete STATE.migOverrides[f];
    });
  }

  async function runMigrate(dry) {
    if (!dry && !confirm("真迁移会按预演结果把旧画师目录改名/合并到 uid 目录（支持按日志回滚）。继续？")) return;
    collectOverridesFromDom();
    STATE.busy = "migrate";
    render();
    try {
      const r = await api("/library/migrate", {
        method: "POST",
        body: JSON.stringify({ dry_run: !!dry, overrides: STATE.migOverrides }),
      });
      if (dry) {
        STATE.migPlan = r;
        const s = r.summary || {};
        showToast(`预演完成：改名 ${s.rename || 0}，合并 ${s.merge || 0}，保留 ${s.kept || 0}，未知 ${s.unresolved || 0}`);
      } else {
        STATE.migPlan = null;
        showToast(`迁移完成：搬 ${r.moved} 个文件，重名 ${r.dup} 个`);
        STATE.migHistory = (await api("/library/migrations")).items || [];
      }
    } catch (e) { showToast("迁移失败：" + e.message, true); }
    finally { STATE.busy = ""; render(); }
  }

  async function onRootClick(ev) {
    const actEl = ev.target.closest("[data-act]");
    if (!actEl) return;
    const act = actEl.dataset.act;

    if (act === "nav") {
      goHash(actEl.dataset.hash);
    } else if (act === "booru-search") {
      STATE.booruLib.q = String(document.getElementById("ox_bl_q")?.value || "").trim();
      STATE.booruLib.page = 1;
      await reloadAndRender();
    } else if (act === "booru-clear") {
      STATE.booruLib.q = "";
      STATE.booruLib.tag = "";
      STATE.booruLib.page = 1;
      await reloadAndRender();
    } else if (act === "booru-clear-tag") {
      STATE.booruLib.tag = "";
      STATE.booruLib.page = 1;
      await reloadAndRender();
    } else if (act === "booru-page") {
      STATE.booruLib.page = Math.max(1, Number(actEl.dataset.page || 1));
      await reloadAndRender();
      window.scrollTo(0, 0);
    } else if (act === "booru-open-work") {
      const wid = actEl.dataset.id;
      if (wid) await openBooruLibDetailModal(wid);
    } else if (act === "booru-scan") {
      await scanBooruLibMissing();
    } else if (act === "open-work") {
      const pid = actEl.dataset.pid;
      if (pid) goHash("#lib/work/" + pid);
    } else if (act === "open-artist") {
      goHash("#lib/artist/" + encodeURIComponent(actEl.dataset.folder || ""));
    } else if (act === "open-tag") {
      goHash("#lib/tag/" + encodeURIComponent(actEl.dataset.tag || ""));
    } else if (act === "back-list") {
      const target = (STATE.prevListHash && STATE.prevListHash.startsWith("#lib") && !STATE.prevListHash.startsWith("#lib/work/"))
        ? STATE.prevListHash : "#lib/works";
      goHash(target);
    } else if (act === "search") {
      STATE.q = String(document.getElementById("ox_q")?.value || "").trim();
      STATE.page = 1;
      await reloadAndRender();
    } else if (act === "clear-q") {
      STATE.q = "";
      STATE.page = 1;
      await reloadAndRender();
    } else if (act === "f-r18") {
      const val = actEl.dataset.val;
      STATE.r18 = (STATE.r18 === val && val !== "all") ? "all" : val;
      STATE.page = 1;
      await reloadAndRender();
    } else if (act === "f-ai-only") {
      STATE.ai = STATE.ai === "only" ? "all" : "only";
      STATE.page = 1;
      await reloadAndRender();
    } else if (act === "f-ai-no") {
      STATE.ai = STATE.ai === "no" ? "all" : "no";
      STATE.page = 1;
      await reloadAndRender();
    } else if (act === "f-ugoira") {
      STATE.wtype = STATE.wtype === "ugoira" ? "all" : "ugoira";
      STATE.page = 1;
      await reloadAndRender();
    } else if (act === "f-missing") {
      STATE.missing = STATE.missing === "only" ? "all" : "only";
      STATE.page = 1;
      await reloadAndRender();
    } else if (act === "f-deleted") {
      STATE.status = STATE.status === "deleted" ? "all" : "deleted";
      STATE.page = 1;
      await reloadAndRender();
    } else if (act === "reset-filters") {
      STATE.r18 = "all"; STATE.ai = "all"; STATE.wtype = "all";
      STATE.status = "all"; STATE.missing = "all"; STATE.page = 1;
      await reloadAndRender();
    } else if (act === "page") {
      STATE.page = Math.max(1, Number(actEl.dataset.page || 1));
      await reloadAndRender();
      window.scrollTo(0, 0);
    } else if (act === "page-jump") {
      await jumpToPage(Number(actEl.dataset.max || 1));
    } else if (act === "art-status") {
      STATE.artistStatus = actEl.dataset.val || "all";
      await reloadAndRender();
    } else if (act === "artist-tag") {
      const t = actEl.dataset.tag || "";
      STATE.artistTagFilter = STATE.artistTagFilter === t ? "" : t;
      STATE.page = 1;
      await reloadAndRender();
    } else if (act === "set-tag2") {
      const t = actEl.dataset.tag || "";
      STATE.tag2 = STATE.tag2 === t ? "" : t;
      STATE.page = 1;
      await reloadAndRender();
    } else if (act === "toggle-expand") {
      STATE.workExpanded = !STATE.workExpanded;
      render();
      if (!STATE.workExpanded) {
        const el = document.querySelector(".ox-stage-card");
        if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    } else if (act === "toggle-desc") {
      STATE.workDescExpanded = !STATE.workDescExpanded;
      render();
    } else if (act === "jump-page") {
      const el = document.getElementById("ox-p-" + actEl.dataset.idx);
      if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
    } else if (act === "back-top") {
      window.scrollTo({ top: 0, behavior: "smooth" });
    } else if (act === "open-lb") {
      openLightbox(Number(actEl.dataset.idx || 0));
    } else if (act === "edit-work-modal") {
      openWorkEditModal();
    } else if (act === "edit-artist-modal") {
      openArtistEditModal();
    } else if (act === "open-folder-work") {
      try {
        const r = await api("/download/open", { method: "POST", body: JSON.stringify({ kind: "work", pid: Number(actEl.dataset.pid) }) });
        showToast("已打开：" + r.path);
      } catch (e) { showToast("打不开：" + e.message, true); }
    } else if (act === "open-folder-artist") {
      try {
        const r = await api("/download/open", { method: "POST", body: JSON.stringify({ kind: "artist", folder: actEl.dataset.folder, uid: actEl.dataset.uid }) });
        showToast("已打开：" + r.path);
      } catch (e) { showToast("打不开：" + e.message, true); }
    } else if (act === "open-folder-root") {
      try {
        const r = await api("/download/open", { method: "POST", body: JSON.stringify({ kind: "root" }) });
        showToast("已打开：" + r.path);
      } catch (e) { showToast("打不开：" + e.message, true); }
    } else if (act === "refresh-work") {
      STATE.busy = "refresh"; render();
      try {
        const r = await api(`/library/work/${actEl.dataset.pid}/refresh`, { method: "POST", body: "{}" });
        STATE.workData = {
          work: r.work, images: r.images, artist: r.artist,
          prev_pid: r.prev_pid, next_pid: r.next_pid, siblings: r.siblings,
          external_refs: r.external_refs, tag_details: r.tag_details,
        };
        showToast(r.deleted ? "原站已删除/非公开，已标为绝版本地留存" : "详情已刷新");
      } catch (e) { showToast("刷新失败：" + e.message, true); }
      finally { STATE.busy = ""; render(); }
    } else if (act === "enrich-ext-work") {
      const workSauceEl = document.getElementById("ox_work_sauce");
      const sauceUnavailable = !!(STATE.enrichExt && STATE.enrichExt.sauce_available === false);
      const useSauce = !sauceUnavailable && (workSauceEl ? !!workSauceEl.checked : !!STATE.workUseSauce);
      STATE.workUseSauce = useSauce;
      STATE.busy = "enrich-ext"; render();
      try {
        const r = await api(`/library/work/${actEl.dataset.pid}/enrich_ext`, {
          method: "POST",
          body: JSON.stringify({ use_saucenao: useSauce }),
        });
        if (r.work) {
          STATE.workData = {
            work: r.work, images: r.images, artist: r.artist,
            prev_pid: r.prev_pid, next_pid: r.next_pid, siblings: r.siblings,
            external_refs: r.external_refs, tag_details: r.tag_details,
          };
        }
        if (r.sauce && typeof r.sauce === "object") {
          const saucePatch = {};
          if (r.sauce.used_today !== null && r.sauce.used_today !== undefined) {
            saucePatch.sauce_used_today = Number(r.sauce.used_today);
          }
          if (r.sauce.daily_limit !== null && r.sauce.daily_limit !== undefined) {
            saucePatch.sauce_daily_limit = Number(r.sauce.daily_limit);
          }
          if (Object.keys(saucePatch).length) {
            STATE.enrichExt = Object.assign({}, STATE.enrichExt || {}, saucePatch);
          }
        }
        if (r.status === "ok") {
          let sauceNote = "";
          if (r.sauce && r.sauce.status === "ok") {
            sauceNote = r.sauce.cached
              ? "；SauceNAO 兜底命中（复用缓存，不重复消耗配额）"
              : "；SauceNAO 兜底命中";
          }
          const siteText = r.primary_site ? `（${r.primary_site}）` : "";
          showToast(
            `外站补全成功${siteText}：新增标签 ${r.added_tags || 0}，更新 ${(r.updated_fields || []).length} 项，关联 ${r.refs_count || 0} 条${sauceNote}`
          );
        } else if (r.status === "not_found") {
          const sauceReason = r.sauce && r.sauce.reason ? String(r.sauce.reason).trim() : "";
          const errText = (r.errors || [])[0] || "";
          let msg = "外部图库未找到该作品记录";
          if (useSauce) {
            const detail = sauceReason || errText;
            if (detail) msg += `（SauceNAO：${detail}）`;
            else if (r.sauce && r.sauce.status === "ok") msg += "（SauceNAO 未命中可用来源）";
          }
          showToast(msg, true);
        } else {
          const err = (r.errors || [])[0] || (r.sauce && r.sauce.reason) || r.status || "未知错误";
          showToast("外站查询异常：" + err, true);
        }
      } catch (e) { showToast("外站补全失败：" + e.message, true); }
      finally { STATE.busy = ""; render(); }
    } else if (act === "enrich-ext-start") {
      const fromTools = actEl.dataset.source === "tools";
      const includeChecked = fromTools
        ? !!document.getElementById("ox_ext_recheck")?.checked
        : false;
      const onlyDead = fromTools
        ? !document.getElementById("ox_ext_all")?.checked
        : true;
      const sauceEl = fromTools ? document.getElementById("ox_ext_sauce") : null;
      const sauceUnavailable = !!(STATE.enrichExt && STATE.enrichExt.sauce_available === false);
      const useSauce = fromTools && !sauceUnavailable
        ? (sauceEl ? !!sauceEl.checked : !!STATE.enrichExtUseSauce)
        : false;
      STATE.enrichExtIncludeChecked = includeChecked;
      STATE.enrichExtOnlyDead = onlyDead;
      STATE.enrichExtUseSauce = useSauce;
      try {
        const r = await api("/library/enrich_ext/start", {
          method: "POST",
          body: JSON.stringify({
            include_checked: includeChecked, only_dead: onlyDead, force: false,
            use_saucenao: useSauce,
          }),
        });
        STATE.enrichExt = Object.assign({}, STATE.enrichExt || {}, r);
        if (r.running && !r.already_running && r.use_saucenao === undefined) {
          STATE.enrichExt.use_saucenao = useSauce;
        }
        render();
        if (r.running) {
          startEnrichExtPolling();
          showToast(r.already_running
            ? "外站补全任务已在运行中"
            : ("已启动外站补全绝版任务" + (useSauce ? "（启用 SauceNAO 兜底）" : "")));
        } else {
          showToast("当前没有待外站补全的绝版作品");
        }
      } catch (e) { showToast("启动外站补全失败：" + e.message, true); }
    } else if (act === "enrich-ext-stop") {
      try {
        const st = await api("/library/enrich_ext/stop", { method: "POST", body: "{}" });
        STATE.enrichExt = Object.assign({}, STATE.enrichExt || {}, st);
        showToast("已请求停止外站补全");
        render();
      } catch (e) { showToast("停止失败：" + e.message, true); }
    } else if (act === "fill-ext-work") {
      const pid = actEl.dataset.pid;
      STATE.busy = "fill-ext"; render();
      try {
        const r = await api(`/library/work/${pid}/fill_ext`, { method: "POST", body: "{}" });
        STATE.cacheBust = Date.now();
        if (r.work && r.work.work) {
          STATE.workData = r.work;
        } else if (r.work) {
          STATE.workData = Object.assign({}, STATE.workData, r.work);
        }
        const nFilled = (r.filled_pages || []).length;
        const nSkip = (r.skipped_pages || []).length;
        const nFail = (r.failed_pages || []).length;
        if (nFilled > 0) {
          showToast(`外站补图完成：成功补下 ${nFilled} 页${nSkip ? `，跳过健康页 ${nSkip} 页` : ""}${nFail ? `，失败 ${nFail} 页` : ""}`);
        } else if (nFail > 0) {
          showToast(`外站补图失败（${nFail} 页）：${(r.failed_pages[0] && r.failed_pages[0].error) || "请稍后重试"}`, true);
        } else if (nSkip > 0) {
          showToast(`本地已有健康原图（跳过 ${nSkip} 页），无需覆盖`);
        } else {
          showToast("外站暂无可补的缺失页或备份图");
        }
      } catch (e) { showToast("外站补图失败：" + e.message, true); }
      finally { STATE.busy = ""; render(); }
    } else if (act === "fill-work") {
      try {
        const r = await api(`/library/work/${actEl.dataset.pid}/fill`, { method: "POST", body: "{}" });
        showToast(r.already_running ? "补页任务已在运行中" : `已启动补页任务 #${r.task.id}`);
        waitDownloadAndReload(r.task.id, actEl.dataset.pid);
      } catch (e) { showToast("补页失败：" + e.message, true); }
    } else if (act === "redownload-work") {
      const pid = actEl.dataset.pid;
      if (!confirm("重新从 Pixiv 下载该作品并覆盖本地文件？")) return;
      STATE.busy = "redownload"; render();
      try {
        const r = await api(`/library/work/${pid}/fill`, { method: "POST", body: JSON.stringify({ force: true }) });
        showToast(`已开始重新下载（任务 #${r.task.id}）`);
        waitDownloadAndReload(r.task.id, pid);
      } catch (e) { STATE.busy = ""; render(); showToast("重新下载失败：" + e.message, true); }
    } else if (act === "reload-work") {
      const pid = actEl.dataset.pid;
      STATE.busy = "reload"; render();
      try {
        const r = await api(`/library/work/${pid}/reload`, { method: "POST", body: "{}" });
        STATE.cacheBust = Date.now();
        STATE.workData = {
          work: r.work, images: r.images, artist: r.artist,
          prev_pid: r.prev_pid, next_pid: r.next_pid, siblings: r.siblings,
        };
        showToast(`重新加载完成：发现 ${r.pages} 页本地图片`);
      } catch (e) { showToast("重新加载失败：" + e.message, true); }
      finally { STATE.busy = ""; render(); }
    } else if (act === "reload-folder") {
      const folder = actEl.dataset.folder;
      STATE.busy = "reload-folder"; render();
      try {
        const r = await api("/library/folder/reload", { method: "POST", body: JSON.stringify({ folder }) });
        STATE.cacheBust = Date.now();
        await reloadAndRender();
        showToast(`重扫完成：${r.works} 个作品，更新 ${r.updated_images} 张图`);
      } catch (e) { showToast("重扫失败：" + e.message, true); }
      finally { STATE.busy = ""; render(); }
    } else if (act === "del-page") {
      const pid = actEl.dataset.pid;
      const page = Number(actEl.dataset.page || 0);
      if (!confirm(`确定将第 P${page + 1} 页移入本地回收站（.trash）？`)) return;
      try {
        const r = await api(`/library/work/${pid}/page/${page}?mode=trash`, { method: "DELETE" });
        STATE.cacheBust = Date.now();
        if (r.work_removed) {
          showToast("已删除最后一页，作品已清理");
          const target = (STATE.prevListHash && STATE.prevListHash.startsWith("#lib") && !STATE.prevListHash.startsWith("#lib/work/"))
            ? STATE.prevListHash : "#lib/works";
          goHash(target);
        } else {
          STATE.workData = {
            work: r.work, images: r.images, artist: r.artist,
            prev_pid: r.prev_pid, next_pid: r.next_pid, siblings: r.siblings,
          };
          render();
          showToast(`已删除第 P${page + 1} 页`);
        }
      } catch (e) { showToast("删页失败：" + e.message, true); }
    } else if (act === "del-work-modal") {
      const pid = actEl.dataset.pid;
      openDeleteConfirmModal({
        title: `删除作品 pid ${pid}`,
        desc: "将清理该作品在库里的索引与缩略图缓存，并按以下方式处理本地图片与伴生简介文件：",
        onConfirm: async (mode) => {
          try {
            await api(`/library/work/${pid}?mode=${encodeURIComponent(mode)}`, { method: "DELETE" });
            STATE.cacheBust = Date.now();
            showToast("作品已删除");
            const target = (STATE.prevListHash && STATE.prevListHash.startsWith("#lib") && !STATE.prevListHash.startsWith("#lib/work/"))
              ? STATE.prevListHash : "#lib/works";
            goHash(target);
          } catch (e) { showToast("删除失败：" + e.message, true); }
        },
      });
    } else if (act === "del-artist-modal") {
      const folder = actEl.dataset.folder;
      openDeleteConfirmModal({
        title: `删除画师目录「${folder}」`,
        desc: "将删除该画师目录及库内关联的所有作品记录：",
        onConfirm: async (mode) => {
          try {
            const r = await api(`/library/artist?folder=${encodeURIComponent(folder)}&mode=${encodeURIComponent(mode)}`, { method: "DELETE" });
            STATE.cacheBust = Date.now();
            showToast(`已删除画师（清理 ${r.works_removed} 个作品）`);
            goHash("#lib/artists");
          } catch (e) { showToast("删除画师失败：" + e.message, true); }
        },
      });
    } else if (act === "toggle-order") {
      STATE.order = STATE.order === "asc" ? "desc" : "asc";
      STATE.page = 1;
      saveSortPrefs();
      await reloadAndRender();
    } else if (act === "toggle-art-order") {
      STATE.artistOrder = STATE.artistOrder === "asc" ? "desc" : "asc";
      saveSortPrefs();
      await reloadAndRender();
    } else if (act === "toggle-batch") {
      STATE.batchMode = !STATE.batchMode;
      STATE.selectedPids.clear();
      render();
    } else if (act === "toggle-select") {
      const pid = Number(actEl.dataset.pid);
      if (STATE.selectedPids.has(pid)) STATE.selectedPids.delete(pid);
      else STATE.selectedPids.add(pid);
      render();
    } else if (act === "batch-select-page") {
      ((STATE.feed && STATE.feed.items) || []).forEach((w) => STATE.selectedPids.add(Number(w.pid)));
      render();
    } else if (act === "batch-clear") {
      STATE.selectedPids.clear();
      render();
    } else if (act === "batch-tags-modal") {
      openBatchTagsModal();
    } else if (act === "batch-flags-modal") {
      openBatchFlagsModal();
    } else if (act === "batch-del-modal") {
      const pids = Array.from(STATE.selectedPids);
      openDeleteConfirmModal({
        title: `批量删除 ${pids.length} 个作品`,
        desc: "将把选中的作品从库中删除，并按下方选项处理磁盘文件：",
        onConfirm: async (mode) => {
          try {
            const r = await api("/library/batch", {
              method: "POST",
              body: JSON.stringify({ action: "delete", pids, mode }),
            });
            STATE.selectedPids.clear();
            STATE.cacheBust = Date.now();
            await reloadAndRender();
            showToast(`已删除 ${r.works_removed} 个作品`);
          } catch (e) { showToast("批量删除失败：" + e.message, true); }
        },
      });
    } else if (act === "open-folder-trash") {
      try {
        const r = await api("/download/open", { method: "POST", body: JSON.stringify({ kind: "trash" }) });
        showToast("已打开：" + r.path);
      } catch (e) { showToast("打不开：" + e.message, true); }
    } else if (act === "empty-trash") {
      if (!confirm(`确认彻底清空回收站里的 ${STATE.trashStats.files} 个文件（${fmtBytes(STATE.trashStats.bytes)}）？此操作不可恢复！`)) return;
      try {
        const r = await api("/library/trash/empty", { method: "POST", body: "{}" });
        STATE.trashStats = { files: 0, bytes: 0 };
        render();
        showToast(`回收站已清空（删除 ${r.files} 个文件）`);
      } catch (e) { showToast("清空失败：" + e.message, true); }
    } else if (act === "tool-scan") {
      STATE.busy = "scan"; render();
      try {
        const r = await api("/library/scan", { method: "POST", body: "{}" });
        STATE.enrich.remaining = r.remaining ?? STATE.enrich.remaining;
        showToast(`扫描完成：${r.artists} 画师 / ${r.works} 作品 / ${r.images} 图`);
      } catch (e) { showToast("扫描失败：" + e.message, true); }
      finally { STATE.busy = ""; render(); }
    } else if (act === "tool-rescue") {
      STATE.busy = "rescue"; render();
      try {
        const r = await api("/library/rescue", { method: "POST", body: "{}" });
        STATE.enrich.remaining = r.remaining ?? STATE.enrich.remaining;
        showToast(`抢救完成：标题 +${r.titles}，简介 +${r.descriptions}，尺寸 +${r.sized_images}`);
      } catch (e) { showToast("抢救失败：" + e.message, true); }
      finally { STATE.busy = ""; render(); }
    } else if (act === "enrich-start") {
      try {
        const r = await api("/library/enrich", {
          method: "POST",
          body: JSON.stringify({ mode: actEl.dataset.mode || "full", limit: Number(actEl.dataset.limit ?? 300) }),
        });
        STATE.enrich = r;
        render();
        startEnrichPolling();
      } catch (e) { showToast("启动失败：" + e.message, true); }
    } else if (act === "enrich-folder") {
      try {
        await api("/library/enrich", {
          method: "POST",
          body: JSON.stringify({ mode: "full", limit: 500, folder: actEl.dataset.folder || "" }),
        });
        showToast("已启动该画师补详情，可在「维护工具」查看进度");
      } catch (e) { showToast("启动失败：" + e.message, true); }
    } else if (act === "enrich-ctrl") {
      try {
        STATE.enrich = await api("/library/enrich", {
          method: "POST",
          body: JSON.stringify({ action: actEl.dataset.ctrl }),
        });
        render();
      } catch (e) { showToast("操作失败：" + e.message, true); }
    } else if (act === "mig-preview") {
      await runMigrate(true);
    } else if (act === "mig-run") {
      await runMigrate(false);
    } else if (act === "mig-close") {
      STATE.migPlan = null; render();
    } else if (act === "mig-identify-preview") {
      await api("/library/enrich", { method: "POST", body: JSON.stringify({ mode: "identify" }) });
      STATE.route = { view: "tools", param: "" };
      await reloadAndRender();
      startEnrichPolling();
      showToast("已启动快速识别画师，完成后可再点迁移预演");
    } else if (act === "mig-set-uid") {
      const f = actEl.dataset.folder;
      collectOverridesFromDom();
      if (!STATE.migOverrides[f]) return showToast("请输入数字 uid", true);
      await runMigrate(true);
    } else if (act === "mig-keep" || act === "mig-unkeep") {
      const f = actEl.dataset.folder;
      const keep = (act === "mig-keep");
      await api("/library/artist/meta", {
        method: "POST",
        body: JSON.stringify({ folder: f, skip_migrate: keep, status: keep ? "deleted" : "ok" }),
      });
      await runMigrate(true);
    } else if (act === "mig-rollback") {
      const latest = (STATE.migHistory || [])[0];
      const plan = (STATE.migPlan && STATE.migPlan.plan) || (latest && latest.path);
      if (!plan) return showToast("没有可回滚记录", true);
      if (!confirm(`按日志回滚迁移？\n${latest ? latest.file : plan}`)) return;
      const r = await api("/library/migrate", { method: "POST", body: JSON.stringify({ rollback: plan }) });
      STATE.migPlan = null;
      showToast(`回滚完成：搬回 ${r.moved} 个文件`);
      STATE.migHistory = (await api("/library/migrations")).items || [];
      render();
    } else if (act === "dl-artist-modal") {
      await openArtistDownloadModal({
        uid: actEl.dataset.uid || "",
        name: actEl.dataset.name || "",
        folder: actEl.dataset.folder || "",
        status: actEl.dataset.status || "ok",
      });
    } else if (act === "open-active-dl") {
      await openActiveDownloadsModal();
    } else if (act === "dl-task-pause") {
      const tid = actEl.dataset.id;
      const wantPause = actEl.dataset.paused === "1";
      try {
        const r = await api(`/download/tasks/${tid}/pause`, {
          method: "POST",
          body: JSON.stringify({ paused: wantPause }),
        });
        if (STATE.dlTask && String(STATE.dlTask.id) === String(tid) && r.task) {
          STATE.dlTask = Object.assign({ uid: STATE.dlTask.uid }, r.task);
        }
        showToast(wantPause ? "已暂停下载" : "已继续下载");
        render();
      } catch (e) { showToast("操作失败：" + e.message, true); }
    } else if (act === "dl-task-cancel") {
      const tid = actEl.dataset.id;
      try {
        const r = await api(`/download/tasks/${tid}/cancel`, {
          method: "POST",
          body: "{}",
        });
        if (STATE.dlTask && String(STATE.dlTask.id) === String(tid) && r.task) {
          if (r.task.status === "cancelled") {
            clearDlTaskState();
          } else {
            STATE.dlTask = Object.assign({ uid: STATE.dlTask.uid }, r.task);
            if (!STATE.dlTimer) {
              startUserDlPolling(r.task.id, STATE.dlTask.uid);
            }
          }
        }
        showToast("已请求取消：当前图片下完后停止后续下载");
        render();
      } catch (e) {
        showToast("取消失败：" + e.message, true);
        await syncDlTaskBanner({ renderNow: true });
      }
    } else if (act === "dl-banner-close") {
      STATE.dlBannerHidden = true;
      if (STATE.dlTask && STATE.dlTask.status !== "running" && STATE.dlTask.status !== "pending" && STATE.dlTask.status !== "paused") {
        if (STATE.dlTimer) {
          clearInterval(STATE.dlTimer);
          STATE.dlTimer = null;
        }
        STATE.dlTask = null;
      }
      render();
    } else if (act === "go-downloader") {
      if (typeof global.goWebPage === "function") {
        global.goWebPage("download");
      } else {
        location.href = "/#download";
      }
    }
  }

  async function onRootChange(ev) {
    if (ev.target.id === "ox_ext_sauce") {
      STATE.enrichExtUseSauce = !!ev.target.checked;
    } else if (ev.target.id === "ox_work_sauce") {
      STATE.workUseSauce = !!ev.target.checked;
    } else if (ev.target.id === "ox_ext_recheck") {
      STATE.enrichExtIncludeChecked = !!ev.target.checked;
    } else if (ev.target.id === "ox_ext_all") {
      STATE.enrichExtOnlyDead = !ev.target.checked;
    } else if (ev.target.id === "ox_sort") {
      STATE.sort = VALID_SORTS.has(ev.target.value) ? ev.target.value : "created";
      STATE.page = 1;
      saveSortPrefs();
      await reloadAndRender();
    } else if (ev.target.id === "ox_art_sort") {
      STATE.artistSort = VALID_ARTIST_SORTS.has(ev.target.value) ? ev.target.value : "works";
      STATE.artistOrder = STATE.artistSort === "name" ? "asc" : "desc";
      saveSortPrefs();
      await reloadAndRender();
    } else if (ev.target.id === "ox_bl_site") {
      STATE.booruLib.site = ev.target.value || "";
      STATE.booruLib.page = 1;
      await reloadAndRender();
    } else if (ev.target.id === "ox_bl_rating") {
      STATE.booruLib.rating = ev.target.value || "";
      STATE.booruLib.page = 1;
      await reloadAndRender();
    } else if (ev.target.id === "ox_bl_sort") {
      STATE.booruLib.sort = ev.target.value || "newest";
      STATE.booruLib.page = 1;
      await reloadAndRender();
    }
  }

  function onRootKeyDown(ev) {
    if (ev.target.id === "ox_q" && ev.key === "Enter") {
      STATE.q = ev.target.value.trim();
      STATE.page = 1;
      reloadAndRender();
    } else if (ev.target.id === "ox_bl_q" && ev.key === "Enter") {
      STATE.booruLib.q = ev.target.value.trim();
      STATE.booruLib.page = 1;
      reloadAndRender();
    } else if (ev.target.id === "ox_page_jump" && ev.key === "Enter") {
      ev.preventDefault();
      jumpToPage(Number(ev.target.dataset.max || 1));
    }
  }

  function onGlobalKeyDown(ev) {
    if (STATE.lb) {
      if (ev.key === "Escape") { closeLightbox(); ev.preventDefault(); }
      else if (ev.key === "ArrowLeft") { STATE.lb.step(-1); ev.preventDefault(); }
      else if (ev.key === "ArrowRight") { STATE.lb.step(1); ev.preventDefault(); }
      return;
    }
    if (ev.key === "Escape" && document.getElementById("ox-modal-mask")) {
      closeModals();
    }
  }

  function updateBackTopBtn() {
    if (!STATE.mounted || !STATE.root) return;
    const btn = STATE.root.querySelector(".ox-back-top");
    if (!btn) return;
    btn.classList.toggle("show", (window.scrollY || 0) > 360);
  }

  function render() {
    if (!STATE.mounted || !STATE.root) return;
    let body = "";
    const v = STATE.route.view;
    if (v === "works") body = renderWorksGrid(STATE.feed, true);
    else if (v === "artists") body = renderArtistsView();
    else if (v === "artist") body = renderArtistPage();
    else if (v === "tags") body = renderTagsCloudView();
    else if (v === "tag") body = renderTagAggregatePage();
    else if (v === "work") body = renderWorkDetail();
    else if (v === "tools") body = renderToolsView();
    else if (v === "booru") body = renderBooruLibView();
    const backTopHtml = `<button type="button" class="ox-back-top" data-act="back-top" title="回到顶部" aria-label="回到顶部">
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 15l-6-6-6 6"/></svg>
    </button>`;
    STATE.root.innerHTML = `<div class="ox-wrap">${renderTopbar()}${body}${backTopHtml}</div>`;
    updateBackTopBtn();
  }

  function bindGlobalEvents() {
    if (STATE._boundGlobal) return;
    STATE._boundGlobal = true;
    window.addEventListener("hashchange", () => {
      if (location.hash.startsWith("#lib") && !STATE.mounted && typeof global.onEnterOfflineHash === "function") {
        global.onEnterOfflineHash();
        return;
      }
      if (STATE.mounted && location.hash.startsWith("#lib")) {
        handleRouteChange();
      }
    });
    window.addEventListener("scroll", updateBackTopBtn, { passive: true });
    document.addEventListener("keydown", onGlobalKeyDown);
  }

  function mount(rootEl, opts = {}) {
    if (!rootEl) return;
    bindGlobalEvents();
    const sameRoot = (STATE.root === rootEl && STATE.mounted);
    if (!STATE.mounted) {
      Object.assign(STATE, readStoredSortPrefs());
    }
    STATE.root = rootEl;
    STATE.standalone = !!opts.standalone;
    if (!rootEl._oxBound) {
      rootEl._oxBound = true;
      rootEl.addEventListener("click", onRootClick);
      rootEl.addEventListener("change", onRootChange);
      rootEl.addEventListener("keydown", onRootKeyDown);
    }
    STATE.mounted = true;
    if (!location.hash.startsWith("#lib")) {
      history.replaceState(null, "", buildHash(STATE.route.view, STATE.route.param));
    }
    if (!sameRoot || !STATE.feed) {
      handleRouteChange();
    } else {
      if (STATE.dlTask) syncDlTaskBanner({ renderNow: true });
      return;
    }
  }

  function unmount() {
    STATE.mounted = false;
    STATE.root = null;
    closeLightbox();
    closeModals();
    if (STATE.enrichTimer) {
      clearInterval(STATE.enrichTimer);
      STATE.enrichTimer = null;
    }
    if (STATE.enrichExtTimer) {
      clearInterval(STATE.enrichExtTimer);
      STATE.enrichExtTimer = null;
    }
    if (STATE.dlTimer) {
      clearInterval(STATE.dlTimer);
      STATE.dlTimer = null;
    }
    if (STATE.activeDlModalTimer) {
      clearInterval(STATE.activeDlModalTimer);
      STATE.activeDlModalTimer = null;
    }
  }

  global.OfflinePixiv = {
    mount,
    unmount,
    renderMigPanel,
    closeLightbox,
  };
})(window);
