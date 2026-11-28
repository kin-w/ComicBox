/* 漫匣 ComicBox — 前端主逻辑（原生 JS，无构建步骤） */
(function () {
  "use strict";

  var $ = function (sel, root) { return (root || document).querySelector(sel); };
  var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };

  var state = {
    boot: null,
    libraryView: { q: "", lib: 0, status: "all", sort: "name", page: 1, size: 60, items: [], total: 0, loading: false },
    favFilter: "all",
    favItems: null,   /* 收藏页列表缓存：切换分类时复用，不重复请求 */
    photoCache: null,  /* 写真页列表缓存：阅读器返回时秒开，不重复请求/不闪骨架屏 */
    scanTimers: {},
    prevRoute: "#/home"
  };

  /* 网络源健康检测缓存（模块级），供网络源页漫画卡片的源名称旁显示状态点 */
  var netHealthCache = {};

  /* 路由渲染令牌：每次路由变化自增；异步渲染在 await 后比对，过期则放弃写 DOM，
     避免「章节列表还在加载时点返回，加载完成后又把页面顶回详情页、导致返不回去」 */
  var routeSeq = 0;

  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch];
    });
  }

  function fmtNum(n) {
    n = Number(n || 0);
    var lg = (window.MBLang && MBLang.lang()) || "zh-CN";
    if (lg.indexOf("zh") === 0) {
      if (n >= 10000) return (n / 10000).toFixed(1).replace(/\.0$/, "") + (lg === "zh-CN" ? " 万" : " 萬");
      return String(n);
    }
    if (n >= 1000000) return (n / 1000000).toFixed(1).replace(/\.0$/, "") + "M";
    if (n >= 1000) return (n / 1000).toFixed(1).replace(/\.0$/, "") + "k";
    return String(n);
  }

  function fmtBytes(n) {
    n = Number(n || 0);
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1).replace(/\.0$/, "") + " KB";
    if (n < 1024 * 1024 * 1024) return (n / 1024 / 1024).toFixed(1).replace(/\.0$/, "") + " MB";
    return (n / 1024 / 1024 / 1024).toFixed(2).replace(/\.00$/, "") + " GB";
  }

  function unitOf(type) {
    return type === "photo" ? "套" : "话";
  }

  function fmtDate(ts) {    if (!ts) return "";
    var d = new Date(ts * 1000);
    var diff = (Date.now() - d.getTime()) / 1000;
    if (diff < 60) return "刚刚";
    if (diff < 3600) return Math.floor(diff / 60) + " 分钟前";
    if (diff < 86400) return Math.floor(diff / 3600) + " 小时前";
    if (diff < 86400 * 7) return Math.floor(diff / 86400) + " 天前";
    return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
  }

  /* 书库 options 可能是 JSON 字符串（数据库原样返回），统一解析成对象 */
  function libOptions(lib) {
    var raw = lib && lib.options;
    if (!raw) return {};
    if (typeof raw === "string") {
      try { return JSON.parse(raw) || {}; } catch (e) { return {}; }
    }
    return typeof raw === "object" ? raw : {};
  }

  function toast(message, type) {
    var wrap = $("#toastWrap");
    var cls = "toast" + (type === "error" ? " error" : "");
    /* 连着点收藏时复用最后一个同类型提示，避免一串 toast 同时动画 */
    var node = wrap.lastElementChild;
    if (!node || node.className !== cls) {
      node = document.createElement("div");
      node.className = cls;
      wrap.appendChild(node);
    }
    node.textContent = message;
    if (node._mbTimer) clearTimeout(node._mbTimer);
    node.style.transition = "";
    node.style.opacity = "";
    node.style.transform = "";
    node._mbTimer = setTimeout(function () {
      node.style.transition = "opacity .28s var(--ease), transform .28s var(--ease)";
      node.style.opacity = "0";
      node.style.transform = "translateY(8px)";
      node._mbTimer = setTimeout(function () { node.remove(); }, 300);
    }, type === "error" ? 3600 : 1600);
  }

  async function api(path, options) {
    options = options || {};
    var init = { method: options.method || "GET", headers: {} };
    if (options.body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }
    var timer = null;
    if (options.timeout > 0 && typeof AbortController !== "undefined") {
      var ctrl = new AbortController();
      init.signal = ctrl.signal;
      timer = setTimeout(function () { ctrl.abort(); }, options.timeout);
    }
    var res;
    try {
      res = await fetch(path, init);
    } catch (err) {
      clearTimeout(timer);
      if (err && err.name === "AbortError") throw new Error("请求超时，站点响应过慢");
      throw err;
    }
    clearTimeout(timer);
    if (res.status === 401) {
      location.href = "/login";
      throw new Error("未登录");
    }
    var data = null;
    var type = res.headers.get("content-type") || "";
    if (type.indexOf("application/json") >= 0) data = await res.json();
    if (!res.ok) {
      throw new Error((data && (data.detail || data.message)) || ("请求失败 " + res.status));
    }
    return data;
  }

  /* 目录升降序偏好写入配置，下次打开保持一致 */
  function saveChapterSort(asc) {
    var dir = asc ? "asc" : "desc";
    if (state.boot) {
      state.boot.settings = state.boot.settings || {};
      state.boot.settings.chapterSort = dir;
    }
    api("/api/settings", { method: "PUT", body: { chapterSort: dir } }).catch(function () {});
  }

  function chapterSortAsc() {
    return !(state.boot && state.boot.settings && state.boot.settings.chapterSort === "desc");
  }

  /* 升序 / 降序按钮内容：只保留方向图标，文字交给 title/aria-label */
  function sortBtnHTML(asc) {
    return '<svg class="icon"><use href="#i-sort-' + (asc ? "asc" : "desc") + '"/></svg>';
  }

  /* ------------------------------------------------------------ 路由 ---- */

  /* 进入阅读器前的页面地址，关闭/返回时据此回到原位置 */
  var lastPageHash = "#/home";

  function parseHash() {
    var raw = location.hash.replace(/^#/, "") || "/home";
    var idx = raw.indexOf("?");
    var path = idx >= 0 ? raw.slice(0, idx) : raw;
    var query = new URLSearchParams(idx >= 0 ? raw.slice(idx + 1) : "");
    return { parts: path.split("/").filter(Boolean), query: query, raw: raw };
  }

  function setNav(name) {
    $$("[data-nav]").forEach(function (el) {
      el.classList.toggle("active", el.getAttribute("data-nav") === name);
    });
  }

  async function route() {
    var parsed = parseHash();
    var parts = parsed.parts;
    var view = $("#view");
    routeSeq++; /* 路由变化：让此前所有未完成的异步渲染失效 */
    closeCtxMenu(); /* 右键菜单不随页面切换残留 */

    if (parts[0] === "read") {
      var reset = parsed.query.get("reset") === "1";
      if (window.MBReader) {
        if (!window.MBReader.isOpen()) window.MBReader.setReturn(lastPageHash, window.scrollY);
        window.MBReader.open(Number(parts[1]), Number(parsed.query.get("page") || 0), reset);
      }
      return;
    }

    if (parts[0] === "netread") {
      var q = parsed.query;
      var source = q.get("source") || "";
      var chapterId = q.get("chapter") || "";
      var comicId = q.get("comic") || "";
      var order = Number(q.get("order") || 0);
      var comicTitle = q.get("title") || "网络漫画";
      var chapterName = q.get("name") || "网络漫画";
      var count = Number(q.get("count") || 0);
      /* 章节列表不阻塞进入：命中缓存直接用，否则后台补齐 */
      state.netChapters = state.netChapters || {};
      var cacheKey = source + "|" + comicId;
      var chapters = state.netChapters[cacheKey] || [];
      chapters.forEach(function (ch) { if (!ch.pageCount) ch.pageCount = netStoredCount(source, ch.id); });
      if (!chapters.length) {
        netChapterList(source, comicId).then(function (list) {
          list.forEach(function (ch) { if (!ch.pageCount) ch.pageCount = netStoredCount(source, ch.id); });
          if (window.MBReader && window.MBReader.updateRemoteChapters) window.MBReader.updateRemoteChapters(list);
        });
      }
      /* 页数未知时先用本地记录，仍未知则交给阅读器异步解析 */
      if (!count) count = netStoredCount(source, chapterId);
      try {
        localStorage.setItem("mb.net.last." + source + "." + comicId, JSON.stringify({
          chapter: chapterId,
          name: chapterName,
          page: Number(q.get("page") || 0)
        }));
      } catch (e) {}
      if (window.MBReader) {
        if (!window.MBReader.isOpen()) {
          /* 关闭阅读器要回到「刚才那部漫画」的详情页：首页 / 刷新后进入 / 上次
             停留的阅读页都不算有效来源，统一兜底到本作的详情页，避免莫名其妙
             退回到网络源首页。 */
          var back = lastPageHash || "";
          var invalid = !back || back === "#/home" || back === "#/network" ||
            back.indexOf("/netread") === 0 || back.indexOf("/read/") === 0;
          if (invalid) {
            var backParams = new URLSearchParams({ source: source, id: comicId });
            if (comicTitle) backParams.set("t", comicTitle);
            back = "#/network/series?" + backParams.toString();
          }
          window.MBReader.setReturn(back, window.scrollY);
        }
        window.MBReader.openRemote(netReaderMeta(source, comicId, comicTitle, chapters, {
          id: chapterId,
          name: chapterName,
          order: order,
          pageCount: count
        }, Number(q.get("page") || 0)));
      }
      return;
    }

    if (window.MBReader) {
      /* 浏览器返回键直接退出阅读器时，同样记录原页面滚动位置 */
      if (window.MBReader.isOpen && window.MBReader.isOpen()) {
        window.__mbRestoreScroll = window.MBReader.returnScroll();
      }
      window.MBReader.close(true);
    }

    if (!state.boot) {
      view.innerHTML = homeSkeleton();
      return;
    }

    try {
      if (parts.length === 0 || parts[0] === "home") {
        setNav("home");
        await renderHome(view);
      } else if (parts[0] === "library") {
        var libId = Number(parsed.query.get("lib") || 0);
        var libHit = libId ? (state.boot.libraries || []).filter(function (l) { return l.id === libId; })[0] : null;
        if (libHit && libHit.type === "photo") {
          /* 写真书库交给写真页，书库页不展示 photo 类型 */
          var keepQ = parsed.query.get("q") || "";
          location.hash = "#/photo?lib=" + libId + (keepQ ? "&q=" + encodeURIComponent(keepQ) : "");
          return;
        }
        setNav("library");
        state.libraryView.q = parsed.query.get("q") || "";
        state.libraryView.lib = Number(parsed.query.get("lib") || 0);
        state.libraryView.status = parsed.query.get("status") || "all";
        state.libraryView.sort = parsed.query.get("sort") || "name";
        state.libraryView.page = 1;
        $("#globalSearch").value = state.libraryView.q;
        await renderLibrary(view, false);
      } else if (parts[0] === "recent") {
        setNav("recent");
        await renderRecent(view);
      } else if (parts[0] === "photo") {
        setNav("photo");
        await renderPhoto(view, parsed.query);
      } else if (parts[0] === "favorites") {
        setNav("favorites");
        await renderFavorites(view);
      } else if (parts[0] === "network") {
        setNav("network");
        if (parts[1] === "settings") {
          await renderNetworkSettings(view);
        } else if (parts[1] === "series") {
          await renderNetSeries(view, parsed.query);
        } else {
          if (parsed.query.get("q") != null) $("#globalSearch").value = parsed.query.get("q") || "";
          await renderNetwork(view, parsed.query);
        }
      } else if (parts[0] === "series") {
        setNav("library");
        await renderSeries(view, Number(parts[1]));
      } else if (parts[0] === "admin") {
        setNav("admin");
        await renderAdmin(view);
      } else if (parts[0] === "downloads") {
        setNav("downloads");
        renderDownloads(view);
      } else if (parts[0] === "settings") {
        setNav("settings");
        await renderSettings(view);
      } else {
        setNav("home");
        await renderHome(view);
      }
    } catch (err) {
      view.innerHTML = emptyState("出现错误", err.message || "加载失败", "重试", "location.reload()");
    }
    lastPageHash = location.hash || "#/home";
    /* 页面渲染完成后再做一次语言替换：模板里是中文原文，词典按文本节点匹配 */
    if (window.MBLang) {
      MBLang.localize(view);
      MBLang.localize($(".topbar"));
      MBLang.localize($(".sidebar-foot"));
    }
    var restore = window.__mbRestoreScroll;
    window.__mbRestoreScroll = null;
    window.scrollTo({ top: restore == null ? 0 : restore, behavior: "instant" in window ? "instant" : "auto" });
  }

  /* ------------------------------------------------------------ 组件 ---- */

  /* 收藏：统一键 `kind:ref`（网络 source|id，本地系列 id），星标遍布各卡片。
     点击先改界面（本地索引 + 星标 + 收藏页就地撤卡），再落库；失败回滚，不阻塞手感。 */
  var favPending = Object.create(null);

  function favStore() {
    if (!state.boot) return { keys: [], map: Object.create(null), count: 0 };
    var fav = state.boot.favorites;
    if (!fav) fav = state.boot.favorites = { keys: [], count: 0 };
    if (!fav.map) {
      fav.map = Object.create(null);
      (fav.keys || []).forEach(function (k) { fav.map[k] = 1; });
    }
    if (!fav.keys) fav.keys = [];
    return fav;
  }

  function isFav(kind, ref) {
    return !!favStore().map[kind + ":" + String(ref)];
  }

  /* 本地增删收藏键（不发请求），返回是否真的发生变化 */
  function favApply(kind, ref, on) {
    var fav = favStore();
    var key = kind + ":" + String(ref);
    var has = !!fav.map[key];
    on = !!on;
    if (on === has) return false;
    if (on) {
      fav.map[key] = 1;
      fav.keys.push(key);
    } else {
      delete fav.map[key];
      var i = fav.keys.indexOf(key);
      if (i >= 0) fav.keys.splice(i, 1);
    }
    fav.count = fav.keys.length;
    return true;
  }

  function favBtnHTML(kind, ref, extraAttrs) {
    var on = isFav(kind, ref);
    return '<button type="button" class="fav-btn' + (on ? " on" : "") + '"' +
      ' data-fav-kind="' + esc(kind) + '" data-fav-ref="' + esc(ref) + '"' + (extraAttrs || "") +
      ' aria-label="' + (on ? "取消收藏" : "收藏") + '" title="' + (on ? "取消收藏" : "收藏") + '">' +
      '<svg class="icon"><use href="#i-star"/></svg></button>';
  }

  function netFavAttrs(item) {
    return ' data-fav-source="' + esc(item.source) + '" data-fav-id="' + esc(item.id) + '"' +
      ' data-fav-title="' + esc(item.title || "") + '" data-fav-cover="' + esc(item.cover || "") + '"' +
      ' data-fav-author="' + esc(item.author || "") + '" data-fav-genre="' + esc(item.genre || "") + '"';
  }

  /* 同一张卡可能在页面里出现多次（首页各板块），一次点击同步所有同键星标；
     用属性选择器定位，避免每次点击都扫一遍全页按钮 */
  function syncFavButtons(kind, ref, on, animate) {
    var list;
    if (window.CSS && CSS.escape) {
      list = document.querySelectorAll('.fav-btn[data-fav-kind="' + CSS.escape(kind) +
        '"][data-fav-ref="' + CSS.escape(String(ref)) + '"]');
    } else {
      list = $$(".fav-btn");
    }
    for (var i = 0; i < list.length; i++) {
      var btn = list[i];
      btn.classList.toggle("on", !!on);
      btn.title = on ? "取消收藏" : "收藏";
      btn.setAttribute("aria-label", btn.title);
      if (animate && i === 0) {
        btn.classList.remove("pop");
        void btn.offsetWidth;   /* 重排一次，让缩放动画可以重复播放 */
        btn.classList.add("pop");
      }
    }
  }

  /* 收藏页里取消收藏：卡片就地淡出移除，不重新拉接口、不整页重建。
     同时同步列表缓存，否则切换「全部 / 本地 / 网络」时它会又冒出来。 */
  function detachFavCard(btn) {
    if (location.hash.indexOf("#/favorites") !== 0) return null;
    var card = btn.closest ? btn.closest(".series-card, .net-card") : null;
    if (!card || !card.parentNode) return null;

    var kind = btn.getAttribute("data-fav-kind");
    var ref = String(btn.getAttribute("data-fav-ref"));
    var cache = state.favItems;
    var cached = null;
    var cachedAt = -1;
    if (cache && cache.items) {
      for (var i = 0; i < cache.items.length; i++) {
        if (cache.items[i].kind === kind && String(cache.items[i].ref) === ref) {
          cached = cache.items.splice(i, 1)[0];
          cachedAt = i;
          break;
        }
      }
      if (cached && cache.counts) {
        cache.counts.all = cache.items.length;
        if (kind === "network" && cache.counts.network > 0) cache.counts.network--;
        if (kind === "series" && cache.counts.series > 0) cache.counts.series--;
      }
    }

    var parent = card.parentNode;
    var after = card.nextSibling;
    card.style.transition = "opacity .16s var(--ease), transform .16s var(--ease)";
    card.style.opacity = "0";
    card.style.transform = "scale(.96)";
    card.style.pointerEvents = "none";
    var timer = setTimeout(function () {
      if (card.parentNode) card.parentNode.removeChild(card);
      fillFavEmpty();
    }, 170);
    return {
      restore: function () {
        clearTimeout(timer);
        card.style.opacity = "";
        card.style.transform = "";
        card.style.pointerEvents = "";
        card.style.transition = "";
        if (!card.parentNode) parent.insertBefore(card, after || null);
        var empty = parent.querySelector ? parent.querySelector(".empty") : null;
        if (empty) empty.remove();
        if (cached && cache && cache.items) {
          cache.items.splice(Math.min(cachedAt, cache.items.length), 0, cached);
          if (cache.counts) {
            cache.counts.all = cache.items.length;
            if (kind === "network") cache.counts.network++;
            if (kind === "series") cache.counts.series++;
          }
        }
      }
    };
  }

  function fillFavEmpty() {
    var grid = $("#favGrid");
    if (!grid || grid.querySelector(".series-card, .net-card")) return;
    grid.innerHTML = emptyState("这个分类还没有内容", "换个分类看看，或在列表里点星标收藏。");
  }

  function favCounts() {
    var keys = favStore().keys || [];
    var out = { all: keys.length, series: 0, network: 0 };
    for (var i = 0; i < keys.length; i++) {
      if (keys[i].indexOf("series:") === 0) out.series++;
      else if (keys[i].indexOf("network:") === 0) out.network++;
    }
    return out;
  }

  function updateFavTabCounts() {
    var tabs = $$("#favTabs [data-tab]");
    if (!tabs.length) return;
    var c = favCounts();
    tabs.forEach(function (t) {
      var num = t.querySelector(".chip-num");
      if (num) num.textContent = fmtNum(c[t.getAttribute("data-tab")] || 0);
    });
  }

  function favBody(btn, kind, ref) {
    var body = { kind: kind, ref: ref };
    if (kind === "network") {
      body.payload = {
        source: btn.getAttribute("data-fav-source") || "",
        id: btn.getAttribute("data-fav-id") || "",
        title: btn.getAttribute("data-fav-title") || "",
        cover: btn.getAttribute("data-fav-cover") || "",
        author: btn.getAttribute("data-fav-author") || "",
        genre: btn.getAttribute("data-fav-genre") || ""
      };
      body.title = body.payload.title;
      body.subtitle = body.payload.author;
      body.cover = body.payload.cover;
    } else {
      body.title = btn.getAttribute("data-fav-title") || "";
    }
    return body;
  }

  async function toggleFavorite(btn) {
    var kind = btn.getAttribute("data-fav-kind");
    var ref = btn.getAttribute("data-fav-ref");
    var key = kind + ":" + String(ref);
    if (favPending[key]) return;   /* 同一项请求还没回来，忽略连点 */

    favPending[key] = 1;
    var next = !isFav(kind, ref);
    var body = favBody(btn, kind, ref);

    /* 1) 先让界面响应：星标立即切换，收藏页把卡片撤掉 */
    favApply(kind, ref, next);
    syncFavButtons(kind, ref, next, true);
    var leaving = next ? null : detachFavCard(btn);
    updateFavTabCounts();

    /* 2) 再落库，失败回滚 */
    try {
      var res = await api("/api/favorites/toggle", { method: "POST", body: body });
      if (!!res.favorited !== next) {
        favApply(kind, ref, !!res.favorited);
        syncFavButtons(kind, ref, !!res.favorited);
        if (!res.favorited && !leaving) leaving = detachFavCard(btn);
        updateFavTabCounts();
      }
      toast(next ? "已加入收藏" : "已取消收藏");
    } catch (err) {
      favApply(kind, ref, !next);
      syncFavButtons(kind, ref, !next, true);
      if (leaving) leaving.restore();
      updateFavTabCounts();
      toast(err.message, "error");
    } finally {
      delete favPending[key];
    }
  }

  async function toggleSeriesFavorite(series) {
    var ref = String(series.id);
    var key = "series:" + ref;
    if (favPending[key]) return;
    favPending[key] = 1;
    var next = !isFav("series", ref);
    favApply("series", ref, next);
    syncFavButtons("series", ref, next, true);
    var leaving = null;
    if (!next) {
      var cardBtn = document.querySelector('.series-card[data-series="' + ref + '"] .fav-btn');
      if (cardBtn) leaving = detachFavCard(cardBtn);
    }
    updateFavTabCounts();
    try {
      await api("/api/favorites/toggle", {
        method: "POST",
        body: { kind: "series", ref: ref, title: series.name || "" }
      });
      toast(next ? "已加入收藏" : "已取消收藏");
    } catch (err) {
      favApply("series", ref, !next);
      syncFavButtons("series", ref, !next, true);
      if (leaving) leaving.restore();
      updateFavTabCounts();
      toast(err.message, "error");
    } finally {
      delete favPending[key];
    }
  }

  function seriesCard(series, index) {
    var progress = Math.round((series.progress || 0) * 100);
    var letter = esc((series.name || "?").trim().charAt(0) || "?");
    return (
      '<a class="series-card" href="#/series/' + series.id + '" data-series="' + series.id + '" style="animation-delay:' + Math.min(index || 0, 12) * 22 + 'ms">' +
        '<div class="cover">' +
          '<div class="ph">' + letter + "</div>" +
          '<img src="/api/series/' + series.id + '/cover?w=420&v=' + (series.updated || 0) + '" alt="" loading="lazy" onerror="this.style.display=\'none\'">' +
          '<span class="count">' + (series.book_count || 0) + " " + unitOf(series.library_type) + "</span>" +
          (progress >= 100 ? '<span class="badge-done">已读完</span>' : "") +
          favBtnHTML("series", series.id, ' data-fav-title="' + esc(series.name || "") + '"') +
          '<div class="veil"><span class="btn-play"><svg class="icon"><use href="#i-play"/></svg></span></div>' +
        "</div>" +
        '<div class="body">' +
          "<h3>" + esc(series.name) + "</h3>" +
          '<div class="sub">' + esc(series.writer || series.library_name || "") + '<span class="sep"></span>' + fmtNum(series.page_count) + " 页</div>" +
          '<div class="progress-line"><i style="width:' + Math.min(100, progress) + '%"></i></div>' +
        "</div>" +
      "</a>"
    );
  }

  function emptyState(title, desc, actionLabel, action) {
    return (
      '<div class="empty">' +
        '<div class="emoji"><svg class="icon"><use href="#i-book"/></svg></div>' +
        "<h3>" + esc(title) + "</h3><p>" + esc(desc) + "</p>" +
        (actionLabel ? '<button class="btn primary" onclick="' + action + '">' + esc(actionLabel) + "</button>" : "") +
      "</div>"
    );
  }

  function homeSkeleton() {
    var cards = "";
    for (var i = 0; i < 6; i++) cards += '<div class="skeleton skeleton-card"></div>';
    return '<div class="skeleton" style="height:190px;border-radius:28px"></div><div class="grid" style="margin-top:24px">' + cards + "</div>";
  }

  function greeting() {
    var h = new Date().getHours();
    if (h < 6) return "夜深了";
    if (h < 11) return "早上好";
    if (h < 14) return "中午好";
    if (h < 18) return "下午好";
    return "晚上好";
  }

  /* ------------------------------------------------------------ 首页 ---- */

  async function renderHome(view) {
    var data = await api("/api/bootstrap");
    state.boot = data;
    var home = data.home;
    var stats = home.stats;
    var done = stats.books ? Math.round((stats.finished / stats.books) * 100) : 0;

    var statItems = [
      { value: stats.series, label: "系列" },
      { value: stats.books, label: "单行本" },
      { value: stats.finished, label: "已读完" },
      { value: stats.libraries, label: "书库" }
    ];
    var html = "";
    html +=
      '<section class="hero">' +
        '<div class="hero-copy">' +
          "<h1>" + greeting() + "，<span class=\"grad\">继续你的故事</span></h1>" +
          "<p>本地漫画与写真统一管理，扫描即入库，阅读进度自动同步。</p>" +
          '<div class="stat-row">' +
            statItems.map(function (item) {
              return '<div class="stat">' +
                "<strong>" + fmtNum(item.value) + "</strong>" +
                '<span class="stat-label">' + item.label + "</span>" +
              "</div>";
            }).join("") +
          "</div>" +
        "</div>" +
        '<div class="hero-side">' +
          '<div class="ov-card">' +
            '<div class="ov-head"><span>阅读完成度</span><strong>' + done + '%</strong></div>' +
            '<div class="progress-line"><i style="width:' + done + '%"></i></div>' +
            '<p class="ov-note">' + fmtNum(stats.finished) + " / " + fmtNum(stats.books) + " 本已读完</p>" +
          "</div>" +
          (data.libraries.length
            ? '<div class="ov-card lib-mini">' +
                '<div class="ov-head"><span>书库</span><a class="link" href="#/admin">管理</a></div>' +
                data.libraries.map(function (lib) {
                  return '<a class="mini-row" href="' + libraryHref(lib) + '">' +
                    '<span class="mini-dot"></span>' +
                    "<strong>" + esc(lib.name) + "</strong>" +
                    '<span class="mini-count">' + fmtNum(lib.series_count) + " 个系列" + "</span>" +
                  "</a>";
                }).join("") +
              "</div>"
            : '<div class="ov-card"><div class="ov-head"><span>书库</span></div>' +
                '<p class="ov-note">还没有添加书库</p>' +
                '<a class="btn sm primary" href="#/admin" style="margin-top:10px">添加书库</a></div>') +
        "</div>" +
      "</section>";

    if (!data.libraries.length) {
      html += emptyState("搭建你的第一个书库", "把漫画目录挂载进容器（如 /comic）、写真放 /photo，然后在「书库管理」里添加并扫描。", "前往添加书库", "location.hash='#/admin'");
      view.innerHTML = html;
      return;
    }

    var prefs = data.settings || {};
    if (prefs.homeContinue !== false && home.continueReading.length) {
      html += '<section class="section"><div class="section-head"><h2>继续阅读</h2><span class="hint">按最近阅读排序</span></div><div class="rail">';
      home.continueReading.forEach(function (item) {
        html +=
          '<a class="continue-card" href="#/read/' + item.bookId + "?page=" + item.page + '">' +
            '<img src="/api/books/' + item.bookId + '/thumb?w=200" alt="" loading="lazy" onerror="this.style.visibility=\'hidden\'">' +
            '<div class="meta"><strong>' + esc(item.seriesName) + "</strong><span>" + esc(item.bookName) + "</span>" +
              '<div class="badges"><span class="badge accent">第 ' + item.page + " / " + item.pageCount + " 页</span></div>" +
              '<div class="progress-line"><i style="width:' + Math.round(item.progress * 100) + '%"></i></div>' +
            "</div>" +
          "</a>";
      });
      html += "</div></section>";
    }

    if (prefs.homeRecent !== false) {
    html += '<section class="section"><div class="section-head"><h2>最近添加</h2><span class="hint">' + fmtNum(stats.series) + ' 个系列</span><a class="link" href="#/recent">查看全部</a></div>';
    if (home.recentlyAdded.length) {
      html += '<div class="grid">' + home.recentlyAdded.map(seriesCard).join("") + "</div>";
    } else {
      html += emptyState("书架还是空的", "书库已创建，扫描完成后系列会出现在这里。", "打开书库管理", "location.hash='#/admin'");
    }
    html += "</section>";
    }

    if (prefs.homeReading !== false && home.reading.length) {
      html += '<section class="section"><div class="section-head"><h2>在读系列</h2></div><div class="grid">' + home.reading.map(seriesCard).join("") + "</div></section>";
    }

    view.innerHTML = html;
    updateStorageChip(data.libraries);
  }

  /* 书库该去哪个页面：写真类型走写真页，其它走书库页 */
  function libraryHref(lib) {
    if (!lib) return "#/library";
    return (lib.type === "photo" ? "#/photo?lib=" : "#/library?lib=") + lib.id;
  }

  function updateStorageChip(libraries) {
    var text = $("#storageText");
    var chip = $("#storageChip");
    if (!text || !chip) return;
    var scanning = libraries.some(function (lib) { return lib.scanning; });
    chip.classList.toggle("busy", scanning);
    text.innerHTML = scanning
      ? "正在建立索引…"
      : libraries.length + ' 个书库<span class="sep"></span>' + libraries.reduce(function (n, lib) { return n + (lib.series_count || 0); }, 0) + " 个系列";
  }

  /* ------------------------------------------------------------ 书库 ---- */

  async function renderLibrary(view, append) {
    var s = state.libraryView;
    if (s.loading) return;
    s.loading = true;
    if (!append) {
      view.innerHTML = libraryShell() + '<div class="grid" id="libraryGrid">' + new Array(8).join('<div class="skeleton skeleton-card"></div>') + "</div>";
      bindLibraryToolbar();
    }
    try {
      var params = new URLSearchParams({ q: s.q, sort: s.sort, status: s.status, page: String(s.page), size: String(s.size), excludeLibType: "photo" });
      if (s.lib) params.set("library", String(s.lib));
      var data = await api("/api/series?" + params.toString());
      s.items = append ? s.items.concat(data.items) : data.items;
      s.total = data.total;
      renderLibraryGrid();
    } finally {
      s.loading = false;
    }
  }

  function libraryShell() {
    var libs = (state.boot.libraries || []).filter(function (lib) { return lib.type !== "photo"; });
    var options = '<option value="0">全部书库</option>' + libs.map(function (lib) {
      return '<option value="' + lib.id + '">' + esc(lib.name) + "</option>";
    }).join("");
    return (
      '<div class="page-head"><div><h1>我的书库</h1><p class="sub" id="libCount">正在统计…</p></div><div class="spacer"></div>' +
        '<select class="select" id="libSelect">' + options + "</select>" +
        '<select class="select" id="sortSelect">' +
          '<option value="name">按名称</option><option value="recent">按更新时间</option>' +
          '<option value="added">按添加时间</option><option value="books">按数量</option><option value="reading">按阅读时间</option>' +
        "</select>" +
      "</div>" +
      '<div class="chip-row" id="statusChips">' +
        '<button class="chip" data-status="all">全部</button>' +
        '<button class="chip" data-status="reading">在读</button>' +
        '<button class="chip" data-status="unread">未读</button>' +
        '<button class="chip" data-status="read">已读完</button>' +
      "</div>"
    );
  }

  function bindLibraryToolbar() {
    var s = state.libraryView;
    $("#libSelect").value = String(s.lib || 0);
    $("#sortSelect").value = s.sort;
    $$("#statusChips .chip").forEach(function (chip) {
      chip.classList.toggle("active", chip.getAttribute("data-status") === s.status);
      chip.addEventListener("click", function () {
        s.status = chip.getAttribute("data-status");
        s.page = 1;
        $$("#statusChips .chip").forEach(function (c) { c.classList.remove("active"); });
        chip.classList.add("active");
        renderLibrary($("#view"), false);
      });
    });
    $("#libSelect").addEventListener("change", function (ev) {
      s.lib = Number(ev.target.value);
      s.page = 1;
      renderLibrary($("#view"), false);
    });
    $("#sortSelect").addEventListener("change", function (ev) {
      s.sort = ev.target.value;
      s.page = 1;
      renderLibrary($("#view"), false);
    });
  }

  function renderLibraryGrid() {
    var s = state.libraryView;
    var count = $("#libCount");
    if (count) count.innerHTML = "共 " + fmtNum(s.total) + " 个系列" + (s.q ? '<span class="sep"></span>搜索“' + esc(s.q) + '”' : "");
    var grid = $("#libraryGrid");
    if (!grid) return;
    if (!s.items.length) {
      grid.outerHTML = "<div id='libraryGrid'>" + emptyState(
        s.q ? "没有匹配的系列" : "这个书库还没有内容",
        s.q ? "换个关键词试试，支持系列名、作者、标签。" : "在「书库管理」里添加目录并扫描，或检查文件命名与格式是否被支持。",
        s.q ? "清空搜索" : "前往书库管理",
        s.q ? "document.getElementById('globalSearch').value='';location.hash='#/library'" : "location.hash='#/admin'"
      ) + "</div>";
      return;
    }
    var html = s.items.map(seriesCard).join("");
    if (s.items.length < s.total) {
      html += '<div style="grid-column:1/-1;display:flex;justify-content:center;padding:18px"><button class="btn" id="loadMore">加载更多（' + s.items.length + " / " + s.total + "）</button></div>";
    }
    grid.innerHTML = html;
    var more = $("#loadMore");
    if (more) {
      more.addEventListener("click", function () {
        s.page += 1;
        more.textContent = "加载中…";
        renderLibrary($("#view"), true);
      });
    }
  }

  /* ------------------------------------------------------------ 写真 ---- */

  async function renderPhoto(view, query) {
    var mySeq = routeSeq;
    var libId = Number((query && query.get("lib")) || 0);
    var q = String((query && query.get("q")) || "").trim();
    var libHit = libId ? (state.boot && state.boot.libraries || []).filter(function (l) { return l.id === libId; })[0] : null;
    if (!libHit || libHit.type !== "photo") libId = 0;
    view.innerHTML =
      '<div class="page-head"><div><h1>写真</h1><p class="sub" id="photoCount">正在统计…</p></div>' +
        '<div class="spacer"></div>' +
        '<button class="btn sm" id="photoHiddenBtn" hidden><svg class="icon"><use href="#i-trash"/></svg>已移除 <span id="photoHiddenNum">0</span></button>' +
      "</div>" +
      (libId || q
        ? '<div class="chip-row" id="photoLibFilter">' +
          (libId
            ? '<a class="chip active" href="#/photo' + (q ? "?q=" + encodeURIComponent(q) : "") + '" title="点击查看全部写真">' +
              esc(libHit.name) + '<span class="chip-x">×</span></a>'
            : "") +
          (q
            ? '<a class="chip" href="#/photo' + (libId ? "?lib=" + libId : "") + '" title="清除搜索">搜索“' +
              esc(q) + '”<span class="chip-x">×</span></a>'
            : "") +
          "</div>"
        : "") +
      '<div class="grid" id="photoGrid">' + new Array(8).join('<div class="skeleton skeleton-card"></div>') + "</div>";
    var grid = document.getElementById("photoGrid");
    loadPhotoHidden();
    var photoKey = libId + "|" + q;
    var pc = state.photoCache;
    if (pc && pc.key === photoKey && pc.html && Date.now() - pc.at < 60000) {
      grid.innerHTML = pc.html;
      var pcCount = document.getElementById("photoCount");
      if (pcCount) pcCount.innerHTML = pc.countText || "";
      if (pc.items && pc.items.length) bindSeriesContext(pc.items);
      return;
    }
    try {
      var params = new URLSearchParams({ libType: "photo", sort: "added", size: "200" });
      if (libId) params.set("library", String(libId));
      if (q) params.set("q", q);
      var data = await api("/api/series?" + params.toString());
      if (mySeq !== routeSeq) return;
      if (!data.items.length) {
        var emptyHtml = q
          ? emptyState("没有匹配的写真", "「" + q + "」暂时没有找到写真，换个关键词试试。", "清除搜索", "location.hash='#/photo" + (libId ? "?lib=" + libId : "") + "'")
          : libId
            ? emptyState("这个书库还没有写真", "「" + libHit.name + "」扫描完成后，识别到的写真系列会出现在这里。", "查看全部写真", "location.hash='#/photo'")
            : emptyState(
                "还没有写真",
                "在「书库管理」中添加写真目录，书库类型选择「写真」，即可按出镜人物自动归档。",
                "前往添加书库",
                "location.hash='#/admin'"
              );
        grid.outerHTML = "<div id='photoGrid'>" + emptyHtml + "</div>";
        var empty = document.getElementById("photoCount");
        if (empty) empty.textContent = q ? "没有匹配结果" : (libId ? libHit.name + " · 写真书库" : "按出镜人物归档的写真套图");
        return;
      }
      var countText = "共 " + fmtNum(data.total) + ' 位出镜人物<span class="sep"></span>' + fmtNum(data.items.reduce(function (n, s) { return n + (s.book_count || 0); }, 0)) + " 套写真";
      document.getElementById("photoCount").innerHTML = countText;
      var photoHtml = data.items.map(seriesCard).join("");
      grid.innerHTML = photoHtml;
      bindSeriesContext(data.items);
      state.photoCache = { key: photoKey, at: Date.now(), html: photoHtml, countText: countText, items: data.items };
    } catch (err) {
      grid.innerHTML = emptyState("无法加载写真", err.message || "请稍后重试");
    }
  }

  /* ------------------------------------------------------------ 收藏 ---- */

  async function renderFavorites(view, keepFilter) {
    var mySeq = routeSeq;
    var filter = keepFilter && state.favFilter ? state.favFilter : "all";
    state.favFilter = filter;
    /* 切换「全部 / 本地 / 网络」时复用已加载的列表，不再请求接口 */
    var data;
    if (keepFilter && state.favItems) {
      data = state.favItems;
    } else {
      data = await api("/api/favorites");
      if (mySeq !== routeSeq) return;
      state.favItems = data;
    }
    var items = data.items || [];
    var counts = data.counts || { all: items.length, series: 0, network: 0 };

    var html = '<div class="page-head"><div><h1>收藏</h1>' +
      '<p class="sub">想追的网络漫画和本地系列都在这里，换设备也不会丢</p></div></div>';

    if (!items.length) {
      html += emptyState(
        "还没有收藏",
        "网络漫画卡片右上角的星标可以加入收藏，本地系列同样支持，收藏后会集中显示在这里。",
        "去网络页看看",
        "location.hash='#/network'"
      );
      view.innerHTML = html;
      return;
    }

    var tabs = [["all", "全部", counts.all], ["series", "本地", counts.series], ["network", "网络", counts.network]];
    html += '<div class="chip-row fav-tabs" id="favTabs">' + tabs.map(function (t) {
      return '<button type="button" class="chip' + (filter === t[0] ? " active" : "") + '" data-tab="' + t[0] + '">' +
        esc(t[1]) + '<span class="chip-num">' + fmtNum(t[2]) + "</span></button>";
    }).join("") + "</div>";

    var shown = filter === "all" ? items : items.filter(function (i) { return i.kind === filter; });
    html += '<div class="grid" id="favGrid">' + (shown.length
      ? shown.map(function (item, index) {
          if (item.kind === "network") {
            return netCard({
              source: item.source,
              id: item.comicId,
              title: item.title,
              cover: item.cover,
              author: item.author,
              genre: item.genre
            }, index);
          }
          return seriesCard({
            id: item.seriesId,
            name: item.title,
            book_count: item.bookCount,
            page_count: item.pageCount || 0,
            writer: typeLabel(item.libraryType),
            library_type: item.libraryType,
            updated: item.updated,
            progress: item.progress
          }, index);
        }).join("")
      : emptyState("这个分类还没有内容", "换个分类看看，或在列表里点星标收藏。")) + "</div>";

    view.innerHTML = html;
    $$("#favTabs [data-tab]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        state.favFilter = btn.getAttribute("data-tab");
        renderFavorites(view, true);
      });
    });
  }

  /* -------------------------------------------------- 封面右键菜单 ---- */

  var ctxMenuNode = null;

  function closeCtxMenu() {
    if (ctxMenuNode) {
      ctxMenuNode.remove();
      ctxMenuNode = null;
    }
  }

  document.addEventListener("click", closeCtxMenu);
  document.addEventListener("scroll", closeCtxMenu, true);
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") closeCtxMenu();
  });

  /* 星标按钮：捕获阶段拦截，避免点收藏时把卡片链接一起触发 */
  document.addEventListener("click", function (ev) {
    var btn = ev.target && ev.target.closest ? ev.target.closest(".fav-btn") : null;
    if (!btn) return;
    ev.preventDefault();
    ev.stopPropagation();
    if (!btn.disabled) toggleFavorite(btn);
  }, true);

  function openCtxMenu(ev, items) {
    ev.preventDefault();
    closeCtxMenu();
    var menu = document.createElement("div");
    menu.className = "ctx-menu";
    menu.innerHTML = items.map(function (it, i) {
      if (it.sep) return "<hr>";
      return '<button type="button" data-i="' + i + '"' + (it.danger ? ' class="danger"' : "") + ">" +
        (it.icon ? '<svg class="icon"><use href="#' + it.icon + '"/></svg>' : "") + esc(it.label) + "</button>";
    }).join("");
    document.body.appendChild(menu);
    var box = menu.getBoundingClientRect();
    menu.style.left = Math.min(ev.clientX, window.innerWidth - box.width - 8) + "px";
    menu.style.top = Math.min(ev.clientY, window.innerHeight - box.height - 8) + "px";
    menu.addEventListener("click", function (e) {
      var btn = e.target.closest("button[data-i]");
      if (!btn) return;
      e.stopPropagation();
      var item = items[Number(btn.getAttribute("data-i"))];
      closeCtxMenu();
      if (item && item.onClick) item.onClick();
    });
    ctxMenuNode = menu;
  }

  /* 写真页卡片右键：编辑信息 / 移除写真（只隐藏索引，不动磁盘文件） */
  function bindSeriesContext(items) {
    var byId = {};
    items.forEach(function (s) { byId[s.id] = s; });
    $$("#photoGrid .series-card[data-series]").forEach(function (card) {
      card.addEventListener("contextmenu", function (ev) {
        var id = Number(card.getAttribute("data-series"));
        var series = byId[id] || { id: id, name: "" };
        openCtxMenu(ev, [
          {
            label: isFav("series", id) ? "取消收藏" : "收藏",
            icon: "i-star",
            onClick: function () { toggleSeriesFavorite(series); }
          },
          { label: "编辑信息", icon: "i-pages", onClick: function () { editSeriesById(series); } },
          { sep: true },
          { label: "移除写真", icon: "i-trash", danger: true, onClick: function () { removeSeriesById(series); } }
        ]);
      });
    });
  }

  async function editSeriesById(series) {
    try {
      var info = await api("/api/series/" + series.id + "/info");
      openSeriesEditor(series, info, info.kind === "photo" || series.library_type === "photo");
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function removeSeriesById(series) {
    openModal(
      "<h3>移除写真</h3>" +
      '<p class="modal-sub">从漫匣移除「' + esc(series.name || "") + "」。只删除索引记录，不会删除磁盘上的任何图片或视频，之后可在「已移除」里恢复。</p>" +
      '<div class="modal-actions"><button class="btn" data-close="1">取消</button>' +
        '<button class="btn danger" id="seriesRemove">确认移除</button></div>'
    );
    $("#seriesRemove").addEventListener("click", async function () {
      try {
        await api("/api/series/" + series.id, { method: "DELETE" });
        closeModal();
        toast("已移除，可在「已移除」中恢复");
        state.boot = await api("/api/bootstrap");
        route();
      } catch (err) {
        toast(err.message, "error");
      }
    });
  }

  async function loadPhotoHidden() {
    var btn = document.getElementById("photoHiddenBtn");
    if (!btn) return;
    try {
      var data = await api("/api/hidden-series?libType=photo");
      if (!data.items || !data.items.length) return;
      var num = document.getElementById("photoHiddenNum");
      if (num) num.textContent = data.items.length;
      btn.hidden = false;
      btn.addEventListener("click", function () { openHiddenList(data.items); });
    } catch (err) { /* 忽略：不影响主列表 */ }
  }

  function openHiddenList(items) {
    openModal(
      "<h3>已移除的写真</h3>" +
      '<p class="modal-sub">这些目录仍在磁盘上，恢复后会重新出现在写真页。</p>' +
      '<div class="hidden-list">' + items.map(function (s) {
        return '<div class="hidden-row"><div class="hidden-name"><strong>' + esc(s.name) + "</strong>" +
          "<span>共 " + (s.book_count || 0) + ' 套<span class="sep"></span>' + fmtNum(s.page_count) + " 页</span></div>" +
          '<button class="btn sm" data-restore="' + s.id + '"><svg class="icon"><use href="#i-restart"/></svg>恢复</button></div>';
      }).join("") + "</div>" +
      '<div class="modal-actions"><button class="btn" data-close="1">关闭</button></div>'
    );
    $$("[data-restore]").forEach(function (btn) {
      btn.addEventListener("click", async function () {
        btn.disabled = true;
        try {
          await api("/api/series/" + btn.getAttribute("data-restore") + "/restore", { method: "POST" });
          toast("已恢复");
          closeModal();
          state.boot = await api("/api/bootstrap");
          route();
        } catch (err) {
          btn.disabled = false;
          toast(err.message, "error");
        }
      });
    });
  }

  /* ------------------------------------------------------------ 系列 ---- */

  async function renderSeries(view, id) {
    var mySeq = routeSeq; /* 供 await 后判断是否已离开该页 */
    var results = await Promise.all([
      api("/api/series/" + id),
      api("/api/series/" + id + "/info").catch(function () { return {}; })
    ]);
    if (mySeq !== routeSeq) return; /* 加载期间已返回/切页，放弃渲染 */
    var series = results[0];
    var info = results[1] || {};
    var isPhoto = series.library_type === "photo";
    var people = Array.isArray(info.people) ? info.people.filter(Boolean) : [];
    var tags = Array.isArray(info.tags) ? info.tags.filter(Boolean) : [];
    if (info.description) series.summary = info.description;
    if (info.author && !isPhoto) series.writer = info.author;
    if (isPhoto ? tags.length : info.genre) series.genre = isPhoto ? tags.join("、") : info.genre;
    var books = series.books || [];
    var firstUnread = books.filter(function (b) { return !b.finished; })[0] || books[0] || null;
    var backHref = isPhoto ? "#/photo" : "#/library";
    var backLabel = isPhoto ? "返回写真" : "返回书库";
    var continueHref = firstUnread ? "#/read/" + firstUnread.id + "?page=" + (firstUnread.page_no || 0) : backHref;
    // 写真系列从「写真」入口进入，导航高亮与返回目标都应对应「写真」，而非「书库」
    setNav(isPhoto ? "photo" : "library");

    var html =
      '<a class="back-link net-back-fixed" href="' + backHref + '"><svg class="icon"><use href="#i-left"/></svg>' + backLabel + "</a>" +
      '<section class="series-hero">' +
        '<div class="poster"><img src="/api/series/' + series.id + '/cover?w=600&v=' + (series.updated || 0) + '" alt="" onerror="this.style.display=\'none\'"></div>' +
        '<div class="info">' +
          "<h1>" + esc(series.name) + "</h1>" +
          '<div class="chip-row">' +
            '<span class="badge accent">' + esc(series.library_name) + "</span>" +
            '<span class="badge">' + (series.book_count || 0) + " " + unitOf(series.library_type) + "</span>" +
            '<span class="badge">' + fmtNum(series.page_count) + " 页</span>" +
            (series.progress >= 1 ? '<span class="badge mint">已读完</span>' : series.progress > 0 ? '<span class="badge amber">阅读 ' + Math.round(series.progress * 100) + "%</span>" : '<span class="badge">未开始</span>') +
          "</div>" +
          (series.summary ? '<p class="desc">' + esc(series.summary) + "</p>" : "") +
          (series.remark ? '<p class="series-remark">' + esc(series.remark) + "</p>" : "") +
          '<div class="meta-grid">' +
            (isPhoto && people.length ? "<div>人物<strong>" + esc(people.slice(0, 4).join("、") + (people.length > 4 ? " 等 " + people.length + " 位" : "")) + "</strong></div>" : "") +
            (isPhoto && info.studio ? "<div>发行<strong>" + esc(info.studio) + "</strong></div>" : "") +
            (isPhoto && info.date ? "<div>时间<strong>" + esc(info.date) + "</strong></div>" : "") +
            (!isPhoto && series.writer ? '<div>作者<strong><a class="link" href="#/library?q=' + encodeURIComponent(series.writer) + '">' + esc(series.writer) + "</a></strong></div>" : "") +
            (series.genre ? "<div>类型<strong>" + esc(series.genre) + "</strong></div>" : "") +
            (series.year ? "<div>年份<strong>" + esc(series.year) + "</strong></div>" : "") +
            "<div>更新<strong>" + fmtDate(series.updated) + "</strong></div>" +
          "</div>" +
          '<div class="series-actions">' +
            '<a class="btn primary" href="' + continueHref + '"><svg class="icon"><use href="#i-play"/></svg>' + (series.progress > 0 ? "继续阅读" : "开始阅读") + "</a>" +
            (books[0] ? '<a class="btn" href="#/read/' + books[0].id + '?reset=1"><svg class="icon"><use href="#i-restart"/></svg>从头阅读</a>' : "") +
            '<button class="btn" id="rescanBtn"><svg class="icon"><use href="#i-refresh"/></svg>重新扫描</button>' +
            '<button class="btn" id="editSeriesBtn"><svg class="icon"><use href="#i-pages"/></svg>编辑信息</button>' +
          "</div>" +
        "</div>" +
      "</section>" +
      '<div class="chapter-toolbar">' +
        '<div class="tabs"><button class="active">' + (isPhoto ? "写真目录" : "章节") + '<span class="sep"></span>' + books.length + "</button></div>" +
        '<div class="chapter-tools"><button type="button" class="btn ghost sm" id="localSort" title="切换升序 / 降序" aria-label="切换升序 / 降序">' + sortBtnHTML(chapterSortAsc()) + "</button></div>" +
      "</div>";

    if (isPhoto && books.length) {
      // 出镜人物筛选标签（按站点归档后，人物作为系列内的筛选维度）
      var modelSet = [];
      books.forEach(function (b) {
        var m = (b.metadata || {}).models;
        if (Array.isArray(m)) m.forEach(function (x) { if (x && modelSet.indexOf(x) < 0) modelSet.push(x); });
      });
      if (modelSet.length > 1) {
        html += '<div class="chip-row photo-filters" id="photoFilters">' +
          '<button class="chip active" data-model="">全部</button>' +
          modelSet.map(function (m) {
            return '<button class="chip" data-model="' + esc(m) + '">' + esc(m) + "</button>";
          }).join("") +
          '<button class="chip photo-filters-toggle" id="photoFiltersToggle" type="button" style="display:none">展开</button>' +
          "</div>";
      }
    }

    if (!books.length) {
      html += emptyState("没有可阅读的章节", "文件可能未被识别，请检查命名与格式。");
    } else {
      html += isPhoto
        ? '<div class="grid photo-grid" id="localChapters"></div>'
        : '<div class="chapter-list" id="localChapters"></div>';
    }

    view.innerHTML = html;

    var bookAsc = chapterSortAsc();
    var photoModelFilter = "";
    function photoCard(book, index) {
      var pct = Math.round((book.progress || 0) * 100);
      var meta = book.metadata || {};
      var models = (Array.isArray(meta.models) ? meta.models : []).filter(Boolean);
      var code = String(book.chapter || "").trim();
      var date = String(meta.date || "").slice(0, 10);
      var title = meta.title || book.displayLabel || book.name || "未命名";
      var model = models.join("、");
      var pages = Number(book.page_count || 0);
      var videos = Number(meta.videos || 0);
      /* 顶部只保留图片数 / 视频数两枚小胶囊，靠右；目录大小不上封面 */
      var chips =
        (pages ? '<span class="pstat"><svg class="icon"><use href="#i-image"/></svg>' + pages + "P</span>" : "") +
        (videos ? '<span class="pstat video"><svg class="icon"><use href="#i-video"/></svg>' + videos + "V</span>" : "");
      var chipsHtml = chips ? '<span class="pstats-nums">' + chips + "</span>" : "";
      var hover = [code ? "No." + code : "", model, date, book.size > 0 ? fmtBytes(book.size) : ""].filter(Boolean).join(" / ");
      return (
        '<a class="photo-card' + (book.finished ? " done" : "") + '" href="#/read/' + book.id + "?page=" + (book.page_no || 0) + '" data-series="' + book.series_id + '" data-book="' + book.id + '" style="animation-delay:' + Math.min(index || 0, 12) * 18 + 'ms">' +
          '<div class="cover">' +
            '<div class="ph">' + esc(code || "?") + "</div>" +
            '<img src="/api/books/' + book.id + '/thumb?w=400" alt="" loading="lazy" onerror="this.style.display=\'none\'">' +
            '<div class="shade"></div>' +
            (chipsHtml ? '<div class="pstats">' + chipsHtml + "</div>" : "") +
            (date ? '<div class="ptime">' + esc(date) + "</div>" : "") +
            (book.finished ? '<span class="badge-done">已读完</span>' : "") +
            '<div class="pinfo">' +
              "<strong>" + esc(title) + "</strong>" +
              (hover ? "<span>" + esc(hover) + "</span>" : "") +
            "</div>" +
            (pct > 0 ? '<div class="progress-line"><i style="width:' + Math.min(100, pct) + '%"></i></div>' : "") +
          "</div>" +
          '<div class="body">' +
            '<strong class="pcode">' + esc(code ? "No." + code : title) + "</strong>" +
            (model ? '<span class="pmodel">' + esc(model) + "</span>" : "") +
          "</div>" +
        "</a>"
      );
    }
    function paintBooks() {
      var box = document.getElementById("localChapters");
      if (!box) return;
      var list = books.slice().sort(function (a, b) {
        return (Number(a.chapter || a.volume || 0) - Number(b.chapter || b.volume || 0)) * (bookAsc ? 1 : -1);
      });
      if (isPhoto) {
        if (photoModelFilter) {
          list = list.filter(function (b) {
            var m = (b.metadata || {}).models;
            return Array.isArray(m) && m.indexOf(photoModelFilter) >= 0;
          });
        }
        box.innerHTML = list.map(photoCard).join("");
        return;
      }
      box.innerHTML = list.map(function (book) {
        var pct = Math.round((book.progress || 0) * 100);
        var meta = book.metadata || {};
        var isPhoto = meta.genre === "写真";
        var noLabel = book.is_special
          ? "SP"
          : isPhoto
            ? (meta.date ? meta.date.slice(5).replace("-", ".") : "写真")
            : (book.chapter ? "#" + book.chapter : book.volume ? "V" + book.volume : "1");
        var SEP = '<span class="sep"></span>';
        var sub = fmtNum(book.page_count) + " 页" + SEP + esc((book.format || "").toUpperCase()) +
          (isPhoto && (meta.publisher || meta.date)
            ? SEP + esc([meta.publisher, meta.date].filter(Boolean).join(" / "))
            : "") +
          (meta.error ? SEP + "读取异常" : "");
        return (
          '<a class="chapter' + (book.finished ? " done" : "") + '" href="#/read/' + book.id + "?page=" + (book.page_no || 0) + '">' +
            '<div class="no">' + esc(noLabel) + "</div>" +
            '<div class="info"><strong>' + esc(book.displayLabel || book.name) + "</strong>" +
              "<span>" + sub + "</span></div>" +
            '<div class="bar"><div class="progress-line"><i style="width:' + Math.min(100, pct) + '%"></i></div><small>' + (book.finished ? "已读完" : pct + "%") + "</small></div>" +
            '<span class="go"><svg class="icon"><use href="#i-right"/></svg></span>' +
          "</a>"
        );
      }).join("");
    }
    paintBooks();
    var localSort = document.getElementById("localSort");
    if (localSort) {
      localSort.innerHTML = sortBtnHTML(bookAsc);
      localSort.addEventListener("click", function () {
        bookAsc = !bookAsc;
        localSort.innerHTML = sortBtnHTML(bookAsc);
        saveChapterSort(bookAsc);
        paintBooks();
      });
    }

    var photoFilters = document.getElementById("photoFilters");
    if (photoFilters) {
      photoFilters.addEventListener("click", function (ev) {
        var chip = ev.target.closest(".chip");
        if (!chip || !chip.hasAttribute("data-model")) return;
        photoModelFilter = chip.getAttribute("data-model") || "";
        photoFilters.querySelectorAll(".chip[data-model]").forEach(function (c) {
          c.classList.toggle("active", c === chip);
        });
        paintBooks();
      });
      setupPhotoFiltersCollapse();
    }

    var rescan = $("#rescanBtn");
    if (rescan) {
      rescan.addEventListener("click", async function () {
        try {
          await api("/api/libraries/" + series.library_id + "/scan", { method: "POST" });
          toast("已开始扫描，完成后自动刷新");
          pollScan(series.library_id, function () { route(); });
        } catch (err) { toast(err.message, "error"); }
      });
    }

    var editSeries = $("#editSeriesBtn");
    if (editSeries) {
      editSeries.addEventListener("click", function () { openSeriesEditor(series, info, isPhoto); });
    }
  }

  /* 编辑书本信息：写入系列目录下的 info.json，并同步漫匣展示名称 / 备注 */
  function openSeriesEditor(series, info, isPhoto) {
    info = info || {};
    var people = Array.isArray(info.people) ? info.people.join(", ") : "";
    var tags = Array.isArray(info.tags) ? info.tags.join(", ") : (info.genre || "");
    var extra = info.extra && Object.keys(info.extra).length ? JSON.stringify(info.extra, null, 2) : "";
    var metaField = function (id, label, value, hint, sample) {
      return '<div class="field"><label>' + label + "</label>" +
        '<input class="input" id="' + id + '" value="' + esc(value || "") + '"' +
        (sample ? ' placeholder="' + esc(sample) + '"' : "") + ">" +
        (hint ? '<span class="hint">' + hint + "</span>" : "") + "</div>";
    };
    /* 写明写入位置：写真系列写工作室目录，而不是第一套图 */
    var target = info.dir ? info.dir + "/info.json" : "系列目录下的 info.json";
    openModal(
      '<h3>编辑信息<span class="sep"></span>' + esc(series.name || "") + "</h3>" +
      '<p class="modal-sub">写入 <code class="path-chip">' + esc(target) + "</code>；兼容网络源与本地源，并同步漫匣显示的名称、备注与简介。</p>" +
      '<div class="info-edit-grid" style="margin-top:16px">' +
        metaField("infoTitle", "书名", info.title || series.name, "与原始名称不同时会作为显示名称", isPhoto ? "例如：秀人网 / 七喜 夏日清纯写真" : "例如：海贼王") +
        metaField("infoRemark", "备注", series.remark, "", "例如：待整理 / 已看过") +
        (isPhoto
          ? metaField("infoPeople", "人物（逗号分隔）", people, "", "例如：西希白兔、陆萱萱")
          : metaField("infoAuthor", "作者", info.author, "", "例如：尾田荣一郎")) +
        (isPhoto
          ? metaField("infoStudio", "发行 / 厂牌", info.studio, "", "例如：XIUREN秀人网")
          : metaField("infoStatus", "状态", info.status, "", "例如：连载中 / 已完结")) +
        (isPhoto
          ? metaField("infoDate", "拍摄时间", info.date, "", "例如：2018-01-19")
          : metaField("infoPublished", "发布日期", info.published, "", "例如：2024-05")) +
        (isPhoto
          ? metaField("infoTags", "标签（逗号分隔）", tags, "", "例如：泳装、室内")
          : metaField("infoGenre", "题材 / 类型", info.genre || "", "", "例如：热血、冒险")) +
        metaField("infoCover", "封面文件名", info.cover, "相对 info.json 所在目录，可写 ../ 指向子目录里的图", "例如：cover.jpg") +
        metaField("infoSource", "来源", info.source, "", "例如：xiuren / local") +
        metaField("infoComicId", "来源 ID / 地址", info.comicId, "", "例如：12345 或 https://站点/作品页") +
        metaField("infoCoverUrl", "远程封面地址", info.coverUrl, "", "例如：https://站点/cover.jpg") +
      "</div>" +
      '<div class="field"><label>简介</label><textarea class="input" id="infoDesc" rows="3" placeholder="例如：2018 年冬季室内棚拍，共 50 张">' + esc(info.description || "") + "</textarea></div>" +
      '<div class="field"><label>其他信息（JSON，可选）</label><textarea class="input" id="infoExtra" rows="3" spellcheck="false" style="font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px" placeholder="{' + '&quot;key&quot;: &quot;value&quot;' + '}">' + esc(extra) + "</textarea></div>" +
      '<div class="modal-actions"><button class="btn" data-close="1">取消</button>' +
        '<button class="btn primary" id="seriesSave">保存</button></div>'
    );
    $("#seriesSave").addEventListener("click", async function () {
      var extraValue = {};
      var rawExtra = $("#infoExtra").value.trim();
      if (rawExtra) {
        try {
          extraValue = JSON.parse(rawExtra);
          if (!extraValue || typeof extraValue !== "object" || Array.isArray(extraValue)) throw new Error("bad");
        } catch (e) {
          toast("其他信息需要是 JSON 对象", "error");
          return;
        }
      }
      var payload = {
        title: $("#infoTitle").value.trim(),
        remark: $("#infoRemark").value.trim(),
        description: $("#infoDesc").value.trim(),
        cover: $("#infoCover").value.trim(),
        source: $("#infoSource").value.trim(),
        comicId: $("#infoComicId").value.trim(),
        coverUrl: $("#infoCoverUrl").value.trim(),
        extra: extraValue,
        kind: isPhoto ? "photo" : "comic"
      };
      if (isPhoto) {
        payload.people = $("#infoPeople").value.split(/[,，]/).map(function (s) { return s.trim(); }).filter(Boolean);
        payload.studio = $("#infoStudio").value.trim();
        payload.date = $("#infoDate").value.trim();
        payload.tags = $("#infoTags").value.split(/[,，]/).map(function (s) { return s.trim(); }).filter(Boolean);
      } else {
        payload.author = $("#infoAuthor").value.trim();
        payload.status = $("#infoStatus").value.trim();
        payload.published = $("#infoPublished").value.trim();
        payload.genre = $("#infoGenre").value.trim();
        payload.tags = payload.genre ? payload.genre.split(/[,，、]/).map(function (s) { return s.trim(); }).filter(Boolean) : [];
      }
      try {
        await api("/api/series/" + series.id + "/info", { method: "PUT", body: payload });
        closeModal();
        toast("书本信息已保存到 info.json");
        state.boot = await api("/api/bootstrap");
        route();
      } catch (err) {
        toast(err.message, "error");
      }
    });
  }

  /* ------------------------------------------------------------ 网络漫画 -- */

  state.network = { source: "", q: "", items: [], sources: [], filters: {}, cache: {}, categories: {}, categoryLoaded: {} };

  async function renderNetwork(view, query) {
    var mySeq = routeSeq;
    if (query && query.get("source")) state.network.source = query.get("source");
    state.network.q = (query && query.get("q")) || "";
    var wantTag = (query && query.get("tag")) || "";
    var data = await api("/api/network/sources");
    if (mySeq !== routeSeq) return; /* 加载期间已切页 */
    var sources = data.items || [];
    state.network.sources = sources;
    if (state.network.source !== "all" && !sources.some(function (s) { return s.id === state.network.source; })) {
      state.network.source = sources.length ? sources[0].id : "";
    }
    /* 从详情页点类型标签进来：能在该源的分类里找到同名项就按分类筛，否则退化成关键词搜索 */
    if (wantTag) {
      var tagHit = netTagTarget(state.network.source, wantTag);
      if (tagHit) {
        state.network.filters = {};
        state.network.filters[tagHit.key] = tagHit.value;
        state.network.q = "";
      } else {
        state.network.filters = {};
        state.network.q = wantTag;
      }
    }
    var active = state.network.source === "all"
      ? { id: "all", name: "全部网络", kind: "all" }
      : (sources.filter(function (s) { return s.id === state.network.source; })[0] || {});

    if (!sources.length) {
      view.innerHTML =
        '<div class="page-head"><div><h1>网络源</h1><p class="sub">搜索并阅读第三方站点漫画，规则源可在网络源设置中管理</p></div></div>' +
        emptyState("还没有网络源", "把规则 JSON 放进 rules 文件夹后，这里会自动显示可用的源。", "网络源设置", "location.hash='#/network/settings'");
      return;
    }

    view.innerHTML =
      '<div class="page-head"><div><h1>网络源</h1><p class="sub">搜索并阅读第三方站点漫画，规则源可在网络源设置中管理</p></div><div class="spacer"></div>' +
        '<button class="btn ghost" id="netRefresh" type="button"><svg class="icon"><use href="#i-refresh"/></svg>刷新</button>' +
        '<a class="btn" href="#/network/settings"><svg class="icon"><use href="#i-settings"/></svg>网络源设置</a></div>' +
      '<div class="net-toolbar">' +
        '<div class="chip-row net-sources" id="netSources">' +
          '<button class="chip' + (active.id === "all" ? " active" : "") + '" data-source="all">' +
            '<svg class="icon"><use href="#i-grid"/></svg>全部</button>' +
          sources.map(function (s) {
            return '<button class="chip' + (s.id === active.id ? " active" : "") + '" data-source="' + esc(s.id) + '">' +
              netSourceLogoHtml(s) + esc(s.name) + "</button>";
          }).join("") +
          '<button class="chip net-sources-toggle" id="netSourcesToggle" type="button" style="display:none">展开</button>' +
        "</div>" +
      "</div>" +
      '<div id="netMetaWrap">' + netSourceIntro(active, sources) + "</div>" +
      '<div class="net-status" id="netStatus" hidden></div>' +
      '<div class="grid net-grid" id="netGrid"></div>';

    $$("#netSources .chip").forEach(function (chip) {
      if (chip.classList.contains("net-sources-toggle")) return;
      chip.addEventListener("click", function () {
        selectNetSource(chip.getAttribute("data-source"));
        syncNetUrl();
        loadNetItems();
      });
    });
    /* 移动端源项折叠：默认两行，点击展开/收起 */
    setupNetSourcesCollapse();
    /* 不等待列表加载完成：慢站点会在后台逐个补上，工具栏先可交互 */
    loadNetItems();
    /* 后台探测各源连通性，完成后把状态点补到漫画卡片源名称旁 */
    refreshNetHealth().then(function () {
      applyNetHealthDots($("#netGrid"));
    });
    bindNetFilters();
    bindNetSitePick();
    loadNetCategories(active.id);
    /* 顶部搜索框是唯一搜索入口：同步关键词、范围下拉与当前激活源 */
    $("#globalSearch").value = state.network.q || "";
    updateSearchScope(sources);
    syncScopeToActive(active.id);
    var refreshBtn = $("#netRefresh");
    if (refreshBtn) {
      refreshBtn.addEventListener("click", function () {
        loadNetItems(true);
      });
    }
  }

  /* 移动端：源项 chips 默认折叠两行，点击「展开/收起」切换 */
  /* 写真「模特」筛选：默认两行，超出的标签直接隐藏，「展开 / 收起」接在第二行末尾 */
  var photoFiltersResizeBound = false;
  function setupPhotoFiltersCollapse() {
    var wrap = document.getElementById("photoFilters");
    var toggle = document.getElementById("photoFiltersToggle");
    if (!wrap || !toggle) return;
    var expanded = false;

    function list() {
      return Array.prototype.slice.call(wrap.querySelectorAll(".chip[data-model]"));
    }

    function layout() {
      var chips = list();
      if (!chips.length) { toggle.style.display = "none"; return; }
      chips.forEach(function (c) { c.classList.remove("fold-hide"); });
      toggle.style.display = "";

      if (expanded) {
        toggle.textContent = "收起";
        return;
      }

      var rowTop = chips[0].offsetTop;
      var row2Top = null;
      for (var i = 0; i < chips.length; i++) {
        if (chips[i].offsetTop > rowTop + 1) { row2Top = chips[i].offsetTop; break; }
      }
      if (row2Top === null) {   // 只有一行：不需要折叠
        toggle.style.display = "none";
        return;
      }

      // 第三行及以后全部隐藏
      var hidden = 0;
      chips.forEach(function (c) {
        if (c.offsetTop > row2Top + 1) { c.classList.add("fold-hide"); hidden++; }
      });
      // 第二行放不下开关时，从行尾逐个腾位置
      var guard = chips.length + 2;
      while (toggle.offsetTop > row2Top + 1 && guard-- > 0) {
        var rowTwo = chips.filter(function (c) {
          return !c.classList.contains("fold-hide") && c.offsetTop <= row2Top + 1;
        });
        if (!rowTwo.length) break;
        rowTwo[rowTwo.length - 1].classList.add("fold-hide");
        hidden++;
      }
      if (!hidden) { toggle.style.display = "none"; return; }
      toggle.textContent = "展开";
    }

    toggle.addEventListener("click", function (ev) {
      ev.preventDefault();
      ev.stopPropagation();
      expanded = !expanded;
      layout();
    });
    layout();
    requestAnimationFrame(layout);
    /* 只在首次绑定一个全局监听，避免每次进详情页都叠加（旧节点已卸载） */
    wrap.__foldLayout = layout;
    if (!photoFiltersResizeBound) {
      photoFiltersResizeBound = true;
      window.addEventListener("resize", function () {
        var el = document.getElementById("photoFilters");
        if (el && el.__foldLayout) el.__foldLayout();
      });
    }
  }

  function setupNetSourcesCollapse() {
    var wrap = $("#netSources");
    var toggle = $("#netSourcesToggle");
    if (!wrap || !toggle) return;
    var expanded = !!(state.network && state.network.sourcesExpanded);
    function measure() {
      // 仅窄屏（≤560px）才折叠；一行放不下时才显示开关
      if (window.innerWidth > 560) {
        wrap.classList.remove("collapsed");
        toggle.style.display = "none";
        return;
      }
      var chip = wrap.querySelector('.chip[data-source]');
      if (!chip) { toggle.style.display = "none"; return; }
      var chipH = chip.offsetHeight + 8; // chip 高 + gap
      // 临时让开关脱离布局流再量高度，避免开关自身撑高导致误判行数
      toggle.style.position = "absolute";
      var rows = Math.ceil(wrap.scrollHeight / chipH);
      toggle.style.position = "";
      if (rows <= 2) {
        wrap.classList.remove("collapsed");
        toggle.style.display = "none";
        return;
      }
      toggle.style.display = "";
      if (expanded) {
        wrap.classList.remove("collapsed");
        toggle.textContent = "收起";
      } else {
        wrap.classList.add("collapsed");
        toggle.textContent = "展开";
      }
    }
    toggle.addEventListener("click", function (ev) {
      ev.preventDefault();
      ev.stopPropagation();
      expanded = !expanded;
      if (state.network) state.network.sourcesExpanded = expanded;
      wrap.classList.toggle("collapsed", !expanded);
      toggle.textContent = expanded ? "收起" : "展开";
    });
    measure();
    window.addEventListener("resize", measure);
  }

  /* 切换激活的网络源：同步 chip、说明横幅、筛选项与顶部搜索范围 */
  function selectNetSource(id) {
    state.network.source = id || "all";
    state.network.filters = {};
    var sources = state.network.sources || [];
    $$("#netSources .chip").forEach(function (chip) {
      chip.classList.toggle("active", chip.getAttribute("data-source") === state.network.source);
    });
    var picked = state.network.source === "all"
      ? { id: "all", name: "全部网络", kind: "all" }
      : (sources.filter(function (s) { return s.id === state.network.source; })[0] || {});
    var wrap = $("#netMetaWrap");
    if (wrap) {
      wrap.innerHTML = netSourceIntro(picked, sources);
      bindNetFilters();
      bindNetSitePick();
      loadNetCategories(state.network.source);
    }
    syncScopeToActive(state.network.source);
  }

  /* 网络源页地址与当前源 / 关键词保持一致（不触发路由重绘） */
  function syncNetUrl() {
    var src = state.network.source || "all";
    var url = "#/network?source=" + encodeURIComponent(src) +
      (state.network.q ? "&q=" + encodeURIComponent(state.network.q) : "");
    if (location.hash !== url) history.replaceState(null, "", url);
  }

  /* 源图标：规则源若配置 meta.logo，经后端代理后以圆形徽标展示；本地图标直接引用 */
  function netLogoUrl(src) {
    if (!src || !src.logo) return "";
    var logo = String(src.logo);
    if (logo.charAt(0) === "/") return logo;
    return "/api/network/cover?source=" + encodeURIComponent(src.id) + "&u=" + encodeURIComponent(logo);
  }

  function netSourceLogoHtml(src) {
    var logo = netLogoUrl(src);
    if (!logo) return "";
    return '<span class="net-chip-logo' + (src.official ? " official" : "") + '">' +
      '<img src="' + esc(logo) + '" alt="" loading="lazy" onerror="this.parentNode.style.display=\'none\'"></span>';
  }

  /* 站点地址的短标签：去掉协议与路径，只留域名 */
  function siteLabel(url) {
    return String(url || "").replace(/^https?:\/\//i, "").replace(/\/.*$/, "");
  }

  /* 源横幅里的「站点」下拉：切换镜像站，无需进设置页 */
  /* 重建源说明横幅 + 筛选条：切换源 / 切换分类后统一刷新 */
  function refreshNetMeta() {
    var picked = (state.network.sources || []).filter(function (s) { return s.id === state.network.source; })[0] || {};
    var wrap = $("#netMetaWrap");
    if (!wrap) return;
    wrap.innerHTML = netSourceIntro(picked, state.network.sources);
    bindNetFilters();
    bindNetSitePick();
    loadNetCategories(state.network.source);
  }

  function bindNetSitePick() {
    var pick = $("#netSitePick");
    if (!pick) return;
    pick.addEventListener("change", async function () {
      var target = pick.value;
      pick.disabled = true;
      try {
        await api("/api/network/site", {
          method: "POST",
          body: { source: state.network.source, url: target }
        });
        var data = await api("/api/network/sources");
        state.network.sources = data.items || [];
        state.network.cache = {};
        refreshNetMeta();
        toast("已切换到 " + siteLabel(target));
        loadNetItems(true);
      } catch (err) {
        toast(err.message, "error");
        pick.disabled = false;
      }
    });
  }

  /* 源说明横幅 + 筛选项（切换源时同步刷新） */
  function netSourceIntro(src, sources) {
    var banner = "";
    if (src.kind === "all") {
      banner = '<div class="scan-banner" style="background:var(--accent-soft);color:var(--accent)">'
        + "正在搜索全部网络源，点击上方源可切换到单个站点。</div>";
    } else if (src.kind === "rule") {
      var logo = netLogoUrl(src);
      var sites = (Array.isArray(src.sites) ? src.sites : []).filter(Boolean);
      var sitePick = sites.length > 1
        ? '<label class="net-site-pick" title="切换该源使用的网站（镜像站）">' +
            '<select class="select" id="netSitePick">' +
              sites.map(function (u) {
                return '<option value="' + esc(u) + '"' + (u === src.url ? " selected" : "") + ">" +
                  esc(siteLabel(u)) + "</option>";
              }).join("") +
            "</select></label>"
        : "";
      banner = '<div class="net-source-banner">' +
        '<span class="net-logo-ring' + (src.official ? " official" : "") + '">' +
          '<span class="net-logo-fallback">' + esc((src.name || "?").charAt(0)) + "</span>" +
          (logo ? '<img class="net-logo" src="' + esc(logo) + '" alt="" onerror="this.style.display=\'none\'">' : "") +
        "</span>" +
        '<div class="net-source-copy"><strong>' + esc(src.name || "") +
          (src.official ? '<span class="badge accent">官方</span>' : "") +
          (src.version ? '<span class="badge">v' + esc(src.version) + "</span>" : "") +
          "</strong>" +
        "</div>" +
        sitePick +
        (src.site ? '<a class="btn sm" href="' + esc(src.site) + '" target="_blank" rel="noopener">访问 ↗</a>' : "") +
        "</div>";
    } else if (!(sources || []).length) {
      banner = '<div class="scan-banner" style="background:var(--amber-soft);color:var(--amber)">还没有网络源，把规则 JSON 放进 rules 文件夹即可自动加载。</div>';
    }
    return banner + netCategoryBar(src) + netFilterBar(src);
  }

  /* 动态分类栏（categoryApi 源）：渲染占位容器，分类列表由 loadNetCategories 异步填充 */
  function netCategoryBar(src) {
    if (!(src && src.supportsCategories)) return "";
    return '<div class="net-meta" id="netCategoryWrap" data-cat-src="' + esc(src.id) + '">' +
      '<div class="meta-line"><span class="meta-label">分类</span>' +
      '<div class="chip-row" id="netCategoryRow"><span class="chip ghost">加载中…</span></div>' +
      "</div></div>";
  }

  /* 拉取并渲染某源的动态分类，点击分类浏览该分类漫画 */
  async function loadNetCategories(sourceId) {
    if (!sourceId || sourceId === "all") return;
    var wrap = $("#netCategoryWrap");
    if (!wrap) return;
    var src = (state.network.sources || []).filter(function (s) { return s.id === sourceId; })[0] || {};
    if (!src.supportsCategories) return;
    var row = $("#netCategoryRow");
    if (!row) return;
    if (state.network.categoryLoaded[sourceId]) {
      renderNetCategories(sourceId, state.network.categories[sourceId] || []);
      return;
    }
    try {
      var data = await api("/api/network/categories?source=" + encodeURIComponent(sourceId), { timeout: 15000 });
      if (!(data.items && data.items.length)) {
        row.innerHTML = '<span class="chip ghost">暂无分类</span>';
        return;
      }
      state.network.categories[sourceId] = data.items;
      state.network.categoryLoaded[sourceId] = true;
      renderNetCategories(sourceId, data.items);
    } catch (err) {
      row.innerHTML = '<span class="chip ghost">分类加载失败</span>';
    }
  }

  /* 渲染分类 chips 并绑定点击：点击后按 category 筛选该源列表 */
  function renderNetCategories(sourceId, items) {
    var row = $("#netCategoryRow");
    if (!row) return;
    var activeCat = (state.network.filters || {}).category || "";
    var html = items.map(function (c) {
      var id = String(c.id || "").trim();
      var name = String(c.name || "").trim();
      if (!id || !name) return "";
      return '<button type="button" class="chip' + (id === activeCat ? " active" : "") +
        '" data-cat="' + esc(id) + '" title="' + esc(name) + (c.count != null ? "（" + c.count + "）" : "") + '">' +
        esc(name) + "</button>";
    }).join("");
    row.innerHTML = html || '<span class="chip ghost">暂无分类</span>';
    row.querySelectorAll(".chip[data-cat]").forEach(function (chip) {
      chip.addEventListener("click", function () {
        var id = chip.getAttribute("data-cat") || "";
        if (id === state.network.filters.category) {
          delete state.network.filters.category;
        } else {
          state.network.filters.category = id;
        }
        state.network.q = "";
        $("#globalSearch").value = "";
        refreshNetMeta();
        syncNetUrl();
        loadNetItems(true);
      });
    });
  }

  /* 详情页的类型/题材标签 → 该源的分类筛选项；找不到同名项时返回 null（退化为关键词搜索） */
  function netTagTarget(sourceId, tag) {
    var needle = String(tag || "").trim();
    if (!needle || sourceId === "all") return null;
    var src = (state.network.sources || []).filter(function (s) { return s.id === sourceId; })[0];
    var groups = (src && src.filters) || [];
    for (var i = 0; i < groups.length; i++) {
      var options = (groups[i] && groups[i].options) || [];
      for (var j = 0; j < options.length; j++) {
        var label = String(options[j].label || "").trim();
        var value = optionValue(options[j]);
        if (!value) continue;
        if (label === needle || value === needle) {
          return { key: groups[i].key, value: value, label: label };
        }
      }
    }
    return null;
  }

  /* 把「恋爱、古风、少女」拆成可点击的分类标签，点击回到网络页按该分类检索 */
  function netTagLinks(sourceId, value) {
    var tags = String(value || "").split(/[、,，\/|]+/).map(function (s) { return s.trim(); }).filter(Boolean);
    return tags.slice(0, 4).map(function (tag) {
      var href = "#/network?source=" + encodeURIComponent(sourceId) + "&tag=" + encodeURIComponent(tag);
      return '<a class="badge tag" href="' + esc(href) + '" title="按「' + esc(tag) + '」分类浏览">' + esc(tag) + "</a>";
    }).join("");
  }

  function optionValue(opt) {    if (!opt) return "";
    if (opt.value !== undefined && opt.value !== null) return String(opt.value);
    return String(opt.path || "");
  }

  /* 可点击筛选项：优先使用规则源 filters 配置，无配置时退回静态元数据 */
  function netFilterBar(src) {
    var groups = (src && src.filters) || [];
    if (!groups.length) return netMetaCloud(src && src.meta, src);
    var current = state.network.filters || {};
    var multi = !!src.multiFilters;
    var html = groups.map(function (group) {
      var key = group && group.key;
      var options = (group && group.options) || [];
      if (!key || !options.length) return "";
      var rawValue = current[key] == null ? "" : String(current[key]);
      var activeSet = {};
      if (multi && rawValue) {
        rawValue.split(",").forEach(function (v) { if (v) activeSet[v] = 1; });
      }
      var activeValue = multi ? "" : (current[key] == null ? optionValue(options[0]) : rawValue);
      return '<div class="meta-line"><span class="meta-label">' + esc(group.label || "") + "</span>" +
        '<div class="chip-row" data-filter="' + esc(key) + '">' + options.map(function (opt) {
          var value = optionValue(opt);
          var on = multi
            ? (value ? !!activeSet[value] : !rawValue)
            : value === activeValue;
          return '<button type="button" class="chip' + (on ? " active" : "") +
            '" data-value="' + esc(value) + '" data-path="' + (opt.path ? "1" : "") + '">' +
            esc(opt.label || "") + "</button>";
        }).join("") + "</div></div>";
    }).filter(Boolean).join("");
    return html ? '<div class="net-meta">' + html + "</div>" : "";
  }

  function currentFilterGroup(key) {
    var picked = (state.network.sources || []).filter(function (s) { return s.id === state.network.source; })[0] || {};
    var groups = picked.filters || [];
    for (var i = 0; i < groups.length; i++) {
      if (groups[i] && groups[i].key === key) return groups[i];
    }
    return null;
  }

  function bindNetFilters() {
    var wrap = $("#netMetaWrap");
    if (!wrap || !state.network.filters) return;
    $$('.chip-row[data-filter]', wrap).forEach(function (row) {
      var key = row.getAttribute("data-filter");
      $$(".chip", row).forEach(function (chip) {
        chip.addEventListener("click", function () {
          var value = chip.getAttribute("data-value") || "";
          var isPath = chip.getAttribute("data-path") === "1";
          var group = currentFilterGroup(key);
          var first = group && group.options && group.options.length ? optionValue(group.options[0]) : "";
          var picked = (state.network.sources || []).filter(function (s) { return s.id === state.network.source; })[0] || {};
          if (picked.multiFilters) {
            /* 支持多选的源（如知音漫客）：同组内可同时选中多个，点「全部」清空该组 */
            if (value === first) {
              delete state.network.filters[key];
            } else {
              var selected = {};
              String(state.network.filters[key] || "").split(",").forEach(function (v) {
                if (v) selected[v] = 1;
              });
              if (selected[value]) delete selected[value];
              else selected[value] = 1;
              var values = Object.keys(selected);
              if (values.length) state.network.filters[key] = values.join(",");
              else delete state.network.filters[key];
            }
          } else {
            if (isPath && value !== first && !picked.combineFilters) {
              /* 整路径筛选（如古古分类页）同一时间只允许一个；支持组合的源除外 */
              Object.keys(state.network.filters).forEach(function (k) {
                if (k !== key) delete state.network.filters[k];
              });
            }
            if (value === first) delete state.network.filters[key];
            else state.network.filters[key] = value;
          }
          wrap.innerHTML = netSourceIntro(picked, state.network.sources);
          bindNetFilters();
          bindNetSitePick();
          loadNetItems();
        });
      });
    });
  }

  /* 当前筛选项拼成 query（多个筛选组互斥，故直接用键值对） */
  function netFilterQuery() {
    var pairs = [];
    Object.keys(state.network.filters || {}).forEach(function (key) {
      var value = state.network.filters[key];
      if (value) pairs.push(encodeURIComponent(key) + "=" + encodeURIComponent(value));
    });
    return pairs.join("&");
  }

  function netSearchUrl(sourceId) {
    var params = new URLSearchParams({ source: sourceId, q: state.network.q || "" });
    var pairs = netFilterQuery();
    if (pairs) params.set("filters", pairs);
    return "/api/network/search?" + params.toString();
  }

  /* 「全部」模式：每个源单独并发请求，哪个站点先返回就先显示哪批结果，
     慢站点只影响它自己，不再拖住整页；已加载过的源下次直接用缓存。 */
  async function loadNetItemsEach(grid, cacheKey, force, mySeq) {
    var status = $("#netStatus");
    var sources = (state.network.sources || []).filter(function (s) { return s.id && s.id !== "all"; });
    var total = sources.length;
    var done = 0;
    var failed = [];

    function placed() { return grid.querySelectorAll(".net-card").length; }

    function setStatus(text) {
      if (!status) return;
      status.textContent = text || "";
      status.hidden = !text;
    }

    function paintProgress() {
      if (mySeq !== routeSeq) return;
      var shown = placed();
      if (done < total) {
        setStatus("正在加载 " + done + "/" + total + " 个源… 已显示 " + shown + " 部" +
          (failed.length ? "（" + failed.length + " 个源暂不可用）" : ""));
        return;
      }
      if (!shown) return;
      var msg = "已加载 " + total + " 个源，共 " + shown + " 部";
      if (failed.length) {
        msg += "（" + failed.length + " 个源响应超时或失败：" +
          failed.slice(0, 3).map(function (f) { return f.name; }).join("、") +
          (failed.length > 3 ? " 等" : "") + "）";
      }
      setStatus(msg);
    }

    function appendSource(html) {
      if (!html) return;
      var holder = document.createElement("div");
      holder.innerHTML = html;
      while (holder.firstChild) grid.appendChild(holder.firstChild);
      applyNetHealthDots(grid);
    }

    grid.innerHTML = "";
    var pending = [];
    sources.forEach(function (s) {
      var key = cacheKey + "||" + s.id;
      if (!force && typeof state.network.cache[key] === "string") {
        appendSource(state.network.cache[key]);
      } else {
        pending.push(s);
      }
    });
    if (!placed()) grid.innerHTML = new Array(6).join('<div class="skeleton skeleton-card"></div>');
    done = total - pending.length; /* 命中缓存的源也算已完成 */
    paintProgress();
    if (!pending.length) { done = total; paintProgress(); return; }

    await Promise.all(pending.map(function (s) {
      return api(netSearchUrl(s.id), { timeout: 15000 }).then(function (data) {
        done += 1;
        var html = (data.items || []).map(netCard).join("");
        state.network.cache[cacheKey + "||" + s.id] = html;
        if (mySeq !== routeSeq) return;
        /* 首批结果到达时把骨架屏清掉，之后逐源追加 */
        if (!grid.querySelector(".net-card")) grid.innerHTML = "";
        appendSource(html);
        paintProgress();
      }).catch(function (err) {
        done += 1;
        failed.push({
          id: s.id,
          name: s.name || s.id,
          reason: (err && err.message) || "请求失败"
        });
        if (mySeq !== routeSeq) return;
        paintProgress();
      });
    }));

    if (mySeq !== routeSeq) return;
    if (!placed()) {
      grid.innerHTML = emptyState(
        state.network.q ? "没有找到相关漫画" : "各源暂无可显示的内容",
        state.network.q ? "换个关键词，或只选单个漫画源再搜。" : (failed.length ? "多数站点连接超时，可到网络源设置检查站点或代理。" : "检查网络源配置，或换一个源试试。"),
        "网络源设置",
        "location.hash='#/network/settings'"
      );
      setStatus("");
    }
  }

  async function loadNetItems(force) {
    var grid = $("#netGrid");
    if (!grid) return;
    var mySeq = routeSeq;
    state.network.cache = state.network.cache || {};
    var cacheKey = [state.network.source, state.network.q || "", netFilterQuery()].join("|");
    if (state.network.source === "all") {
      await loadNetItemsEach(grid, cacheKey, force, mySeq);
      return;
    }
    if (!force && state.network.cache[cacheKey]) {
      /* 同源同条件下的列表直接复用，返回主页不再重新请求 */
      grid.innerHTML = state.network.cache[cacheKey];
      applyNetHealthDots(grid);
      return;
    }
    if (force) delete state.network.cache[cacheKey];
    grid.innerHTML = new Array(6).join('<div class="skeleton skeleton-card"></div>');
    try {
      var data = await api(netSearchUrl(state.network.source), { timeout: 20000 });
      if (mySeq !== routeSeq) return;
      if (!data.items.length) {
        grid.innerHTML = emptyState(
          state.network.q ? "没有找到相关漫画" : "该源暂无内容",
          state.network.q ? "换个关键词，或切换其它漫画源。" : "检查网络源配置，或换一个源试试。",
          "网络源设置",
          "location.hash='#/network/settings'"
        );
        return;
      }
      var html = data.items.map(netCard).join("");
      state.network.cache[cacheKey] = html;
      grid.innerHTML = html;
      applyNetHealthDots(grid);
    } catch (err) {
      if (mySeq !== routeSeq) return;
      grid.innerHTML = emptyState("无法加载网络漫画", err.message || "请检查网络源配置", "网络源设置", "location.hash='#/network/settings'");
    }
  }

  function netSourceName(id) {
    var hit = (state.network.sources || []).filter(function (s) { return s.id === id; })[0];
    if (!hit) return id;
    return hit.name;
  }

  /* 源状态点：网络源页漫画卡片的源名称旁显示连通/延迟状态（复用健康检测缓存） */
  function netHealthDotFor(id) {
    var h = netHealthCache[id];
    if (!h) return "";
    var cls;
    if (!h.ok) cls = "bad";
    else if (h.ms >= 800) cls = "warn";
    else cls = "good";
    var text = h.ok ? ("延迟 " + h.ms + "ms（" + (h.ms >= 800 ? "较慢" : "连通良好") + "）") : ("连接失败：" + (h.error || "未知错误"));
    return '<span class="net-dot ' + cls + '" title="' + esc(text) + '" aria-label="' + esc(text) + '"></span>';
  }

  /* 拉取一次健康检测并写入全局缓存（供网络源页状态点使用） */
  async function refreshNetHealth() {
    try {
      var data = await api("/api/network/health");
      var map = {};
      (data.items || []).forEach(function (item) { map[item.id] = item; });
      netHealthCache = map;
    } catch (err) {
      /* 检测失败保持原缓存 */
    }
    return netHealthCache;
  }

  /* 把健康检测结果补到网络源页已渲染的漫画卡片源名称旁（不重拉数据） */
  function applyNetHealthDots(root) {
    $$(".src-tag[data-source]", root || document).forEach(function (tag) {
      var id = tag.getAttribute("data-source");
      if (!id) return;
      var h = netHealthCache[id];
      var existing = tag.querySelector(".net-dot");
      if (!h) { if (existing) existing.remove(); return; }
      var cls;
      if (!h.ok) cls = "bad";
      else if (h.ms >= 800) cls = "warn";
      else cls = "good";
      var text = h.ok ? ("延迟 " + h.ms + "ms（" + (h.ms >= 800 ? "较慢" : "连通良好") + "）") : ("连接失败：" + (h.error || "未知错误"));
      if (existing) {
        existing.className = "net-dot " + cls;
        existing.title = text;
        existing.setAttribute("aria-label", text);
      } else {
        tag.insertAdjacentHTML("beforeend", '<span class="net-dot ' + cls + '" title="' + esc(text) + '" aria-label="' + esc(text) + '"></span>');
      }
    });
  }

  /* 源元数据：优先使用站点筛选项 groups（属性/进度/标签/题材/地区…），兼容旧字段 */
  function netMetaCloud(meta, src) {
    if (!meta) return "";
    var groups = meta.groups;
    var list = [];
    if (groups && groups.length) {
      list = groups.map(function (g) { return [g.values || [], g.label || ""]; });
    } else {
      list = [["regions", "地区"], ["statuses", "状态"], ["categories", "分类"], ["types", "类型"]].map(function (pair) {
        return [(meta[pair[0]] || []), pair[1]];
      });
    }
    var sourceId = (src && src.id) || (state.network && state.network.source) || "";
    var html = list.map(function (pair) {
      var values = pair[0] || [];
      if (!values.length) return "";
      return '<div class="meta-line"><span class="meta-label">' + esc(pair[1]) + "</span>" +
        '<div class="chip-row">' + values.map(function (v) {
          /* 无 filters 配置的源：分类/标签退化为「按关键词搜索」的可点击链接 */
          if (sourceId && sourceId !== "all") {
            var href = "#/network?source=" + encodeURIComponent(sourceId) + "&tag=" + encodeURIComponent(v);
            return '<a class="chip tag" href="' + esc(href) + '" title="按「' + esc(v) + '」浏览">' + esc(v) + "</a>";
          }
          return '<span class="chip static">' + esc(v) + "</span>";
        }).join("") + "</div></div>";
    }).filter(Boolean).join("");
    return html ? '<div class="net-meta">' + html + "</div>" : "";
  }

  /* 章节收费/免费标签：金币锁 / 免（参考站点角标） */
  function chAccessTag(access) {
    if (access === "paid") {
      return '<span class="ch-tag paid" title="收费章节"><svg class="icon"><use href="#i-lock"/></svg></span>';
    }
    if (access === "free") {
      return '<span class="ch-tag free" title="免费章节">免</span>';
    }
    return "";
  }

  function netCard(item, index) {
    var params = new URLSearchParams({
      source: item.source,
      id: item.id,
      t: item.title || "",
      c: item.cover || ""
    });
    return (
      '<a class="net-card" href="#/network/series?' + params.toString() + '">' +
        '<div class="cover"><div class="ph">' + esc((item.title || "?").charAt(0)) + "</div>" +
          (item.cover ? '<img src="' + esc(item.cover) + '" alt="" loading="lazy" onerror="this.style.display=\'none\'">' : "") +
          '<span class="src-tag" data-source="' + esc(item.source) + '">' + esc(item.sourceName || netSourceName(item.source)) + netHealthDotFor(item.source) + "</span>" +
          favBtnHTML("network", item.source + "|" + item.id, netFavAttrs(item)) +
        "</div>" +
        "<strong>" + esc(item.title) + "</strong>" +
        "<span>" + esc(item.author || item.genre || "") + "</span>" +
      "</a>"
    );
  }

  /* -------- 章节多选：长按进入，点击 / 滑动切换，点击空白取消 -------- */

  var netSelect = { mode: false, ids: {}, comic: null, chapters: [] };
  var netSelectBound = false;

  function netSelectBoundOnce() {
    if (netSelectBound) return;
    netSelectBound = true;
    document.addEventListener("click", function (ev) {
      if (!netSelect.mode) return;
      var target = ev.target;
      if (target && target.closest && (target.closest(".chapter") ||
          target.closest(".chapter-select-bar") || target.closest(".modal"))) return;
      netSelectExit();
    });
    document.addEventListener("touchmove", function (ev) {
      if (!netSelect.mode || !ev.touches.length) return;
      var node = document.elementFromPoint(ev.touches[0].clientX, ev.touches[0].clientY);
      var link = node && node.closest ? node.closest("#netChapters .chapter") : null;
      if (!link) return;
      var cid = String(link.getAttribute("data-chapter"));
      if (netSelect.ids[cid]) return;
      netSelect.ids[cid] = true;
      link.classList.add("sel");
      netSelectPaint();
    }, { passive: true });
  }

  function netSelectPaint() {
    var count = Object.keys(netSelect.ids).length;
    $$("#netChapters .chapter").forEach(function (el) {
      el.classList.toggle("sel", !!netSelect.ids[String(el.getAttribute("data-chapter"))]);
    });
    var bar = document.getElementById("chapterSelectBar");
    if (bar) {
      var label = bar.querySelector("strong");
      if (label) label.textContent = "已选 " + count + " 章";
      var btn = bar.querySelector('[data-act="download"]');
      if (btn) btn.disabled = count === 0;
    }
  }

  function netSelectEnter(comic, chapters, chapterId) {
    netSelect.mode = true;
    netSelect.comic = comic;
    netSelect.chapters = chapters;
    netSelect.ids = {};
    if (chapterId != null) netSelect.ids[String(chapterId)] = true;
    var box = document.getElementById("netChapters");
    if (box && !document.getElementById("chapterSelectBar")) {
      var bar = document.createElement("div");
      bar.className = "chapter-select-bar";
      bar.id = "chapterSelectBar";
      bar.innerHTML = "<strong>已选 0 章</strong><span class=\"spacer\"></span>" +
        '<button type="button" class="btn primary sm" data-act="download">下载选中</button>' +
        '<button type="button" class="btn ghost sm" data-act="cancel">取消</button>';
      box.insertAdjacentElement("afterend", bar);
      bar.querySelector('[data-act="download"]').addEventListener("click", function () {
        var picked = netSelect.chapters.filter(function (ch) {
          return netSelect.ids[String(ch.id)];
        });
        if (!picked.length) return;
        openNetDownloadDialog(netSelect.comic, picked);
      });
      bar.querySelector('[data-act="cancel"]').addEventListener("click", netSelectExit);
    }
    netSelectPaint();
  }

  function netSelectExit() {
    if (!netSelect.mode) return;
    netSelect.mode = false;
    netSelect.ids = {};
    var bar = document.getElementById("chapterSelectBar");
    if (bar) bar.remove();
    $$("#netChapters .chapter.sel").forEach(function (el) { el.classList.remove("sel"); });
  }

  function netSelectToggle(chapterId) {
    var cid = String(chapterId);
    if (netSelect.ids[cid]) delete netSelect.ids[cid];
    else netSelect.ids[cid] = true;
    netSelectPaint();
  }

  /* -------- 下载：选择书库与文件夹，后台任务轮询 -------- */

  function padSelectOptions(allowNone, defaultValue) {
    var out = '<option value="0"' + (defaultValue === 0 ? " selected" : "") + ">自动</option>";
    for (var i = 1; i <= 6; i++) out += '<option value="' + i + '">' + i + " 位</option>";
    if (allowNone) out += '<option value="-1"' + (defaultValue === -1 ? " selected" : "") + ">不编号</option>";
    return out;
  }

  function openNetDownloadDialog(comic, chapters) {
    var libs = ((state.boot && state.boot.libraries) || []).filter(function (lib) {
      return lib.type === "comic" || lib.type === "western";
    });
    var roots = (state.boot && state.boot.roots) || [];
    if (!libs.length && !roots.length) {
      toast("没有可用的下载目录，请先在设置中添加漫画根目录或书库", "error");
      return;
    }
    /* 默认保存到漫画根目录（写真目录除外）：文件跟漫画放一起，清空配置重新部署后仍能识别为已下载 */
    var photoPaths = {};
    ((state.boot && state.boot.libraries) || []).forEach(function (lib) {
      if (lib.type === "photo") photoPaths[lib.path] = true;
    });
    var defaultRoot = "";
    roots.forEach(function (path) {
      if (!defaultRoot && !photoPaths[path]) defaultRoot = path;
    });
    if (!defaultRoot) defaultRoot = roots[0] || "";
    var options = "";
    if (roots.length) {
      options += '<optgroup label="直接下载到漫画目录">' + roots.map(function (path) {
        return '<option value="root:' + esc(path) + '"' + (path === defaultRoot ? " selected" : "") + ">" + esc(path) +
          (path === defaultRoot ? "（默认）" : "") + "</option>";
      }).join("") + "</optgroup>";
    }
    if (libs.length) {
      options += '<optgroup label="书库">' + libs.map(function (lib) {
        return '<option value="lib:' + lib.id + '">' + esc(lib.name) + "（" + esc(lib.path) + "）</option>";
      }).join("") + "</optgroup>";
    }
    var sourceName = netSourceName(comic.source);
    openModal(
      "<h3>下载漫画</h3>" +
      '<p class="modal-sub">《' + esc(comic.title || "") + "》共 " + chapters.length +
        " 个章节，默认保存到漫画目录，不需要先建书库；重新部署后靠目录里的记录识别为已下载。</p>" +
      '<div class="field" style="margin-top:16px"><label>保存位置</label>' +
        '<select class="input" id="dlDest">' + options + "</select></div>" +
      '<div class="field"><label>作品文件夹名</label>' +
        '<input class="input" id="dlFolder" value="' + esc(comic.title || "") + '" maxlength="120" placeholder="例如：海贼王"></div>' +
      '<div class="dl-grid">' +
        '<div class="field"><label>章节序号位数</label><select class="input" id="dlChapterPad">' +
          padSelectOptions(true, -1) + "</select></div>" +
        '<div class="field"><label>图片序号位数</label><select class="input" id="dlPagePad">' +
          padSelectOptions(false, 0) + "</select></div>" +
      "</div>" +
      '<p class="modal-sub" id="dlPreview" style="margin-top:0"></p>' +
      '<div class="modal-actions"><button class="btn" data-close="1">取消</button>' +
        '<button class="btn primary" id="dlStart">开始下载</button></div>'
    );

    function refreshPreview() {
      var dest = $("#dlDest").value || "";
      var folder = ($("#dlFolder").value || "").trim() || "作品名";
      var base = dest.indexOf("root:") === 0 ? dest.slice(5) : "";
      if (dest.indexOf("lib:") === 0) {
        var lib = libs.filter(function (it) { return "lib:" + it.id === dest; })[0];
        base = lib ? lib.path : "书库路径";
      }
      var chPad = Number($("#dlChapterPad").value || 0);
      var chWidth = chPad > 0 ? chPad : Math.max(2, String(chapters.length).length);
      var pgPad = Number($("#dlPagePad").value || 0);
      var pgSample = (pgPad > 0 ? "1".padStart(pgPad, "0") : "0001") + ".webp";
      var prefix = base + "/" + (dest.indexOf("root:") === 0 ? sourceName + "/" : "");
      var chSample = chPad < 0 ? "章节名" : "0001".slice(-chWidth) + " 章节名";
      $("#dlPreview").textContent = "保存结构：" + prefix + folder + "/" + chSample + "/" + pgSample;
    }
    ["#dlDest", "#dlFolder", "#dlChapterPad", "#dlPagePad"].forEach(function (sel) {
      var el = $(sel);
      if (el) {
        el.addEventListener("change", refreshPreview);
        el.addEventListener("input", refreshPreview);
      }
    });
    refreshPreview();

    $("#dlStart").addEventListener("click", async function () {
      var btn = $("#dlStart");
      var folder = ($("#dlFolder").value || "").trim();
      if (!folder) { toast("请填写作品文件夹名", "error"); return; }
      var dest = $("#dlDest").value || "";
      var isRoot = dest.indexOf("root:") === 0;
      btn.disabled = true;
      btn.textContent = "正在创建任务…";
      try {
        var job = await api("/api/network/download", {
          method: "POST",
          body: {
            source: comic.source,
            comic: comic.id,
            title: comic.title || folder,
            folder: folder,
            libraryId: isRoot ? 0 : Number(dest.slice(4)),
            rootPath: isRoot ? dest.slice(5) : "",
            chapterPad: Number($("#dlChapterPad").value || 0),
            pagePad: Number($("#dlPagePad").value || 0),
            chapters: chapters.map(function (ch) {
              return { id: ch.id, name: ch.name, order: ch.order || 0, pageCount: ch.pageCount || 0 };
            })
          }
        });
        closeModal();
        netSelectExit();
        var added = Number(job.added || chapters.length);
        toast((added < chapters.length
          ? "已加入下载队列，新增 " + added + " 章"
          : "已开始下载 " + added + " 章") + "，进度见「下载」");
        dlFetch();
      } catch (err) {
        btn.disabled = false;
        btn.textContent = "开始下载";
        toast(err.message, "error");
      }
    });
  }

  /* 已下载章节缓存与回调：下载完成后刷新详情页图标 */
  var netDownloadedCache = {};
  var netDownloadedHooks = {};

  /* -------- 下载中心：导航角标 + 下载页实时进度 -------- */

  var dlJobs = [];          /* 后端返回的全部任务（进行中 + 最近完成） */
  var dlKnown = {};         /* jobId -> 上一次状态，用于检测完成并刷新已下载标记 */
  var dlTimer = null;
  var dlFetching = false;
  var dlView = null;        /* 当前下载页容器，离开页面后不再写 DOM */

  function dlActiveCount() {
    return dlJobs.filter(function (job) { return job.state === "running"; }).length;
  }

  function dlBadgePaint() {
    var count = dlActiveCount();
    $$("[data-dl-badge]").forEach(function (el) {
      el.textContent = count > 99 ? "99+" : String(count);
      el.hidden = count <= 0;
    });
  }

  function dlSchedule() {
    if (dlTimer) clearTimeout(dlTimer);
    var busy = dlActiveCount() > 0;
    dlTimer = setTimeout(dlFetch, busy ? 1000 : 6000);
  }

  async function dlFetch() {
    if (dlFetching) return;
    dlFetching = true;
    dlTimer = null;
    try {
      var data = await api("/api/network/downloads");
      dlJobs = (data && data.jobs) || [];
      dlJobs.forEach(function (job) {
        var prev = dlKnown[job.id];
        if (prev === "running" && job.state === "done") {
          var hook = netDownloadedHooks[(job.source || "") + "|" + (job.comicId || "")];
          if (hook) hook();
        }
        dlKnown[job.id] = job.state;
      });
      dlBadgePaint();
      if (dlView && document.body.contains(dlView) && location.hash.indexOf("#/downloads") === 0) {
        dlPaint();
      }
    } catch (err) {
      /* 离线或接口报错时静默重试，不打断当前页面 */
    } finally {
      dlFetching = false;
      dlSchedule();
    }
  }

  function dlPercent(job) {
    if (job.state === "done") return 100;
    var chTotal = Number(job.chaptersTotal) || 0;
    var chDone = Number(job.chaptersDone) || 0;
    var curTotal = Number(job.chapterPagesTotal) || 0;
    var curDone = Number(job.chapterPagesDone) || 0;
    var curFrac = curTotal ? Math.min(1, curDone / curTotal) : 0;
    return chTotal ? Math.min(99, Math.round((chDone + curFrac) / chTotal * 100)) : 0;
  }

  function dlCardNode(job) {
    var card = document.createElement("article");
    card.className = "dl-card";
    card.setAttribute("data-job", job.id);
    card.innerHTML =
      '<div class="dl-card-top">' +
        '<span class="dl-source"></span>' +
        '<strong class="dl-card-title"></strong>' +
        '<span class="dl-chapter"></span>' +
        '<span class="dl-pages"></span>' +
        '<span class="dl-pct"></span>' +
      "</div>" +
      '<div class="dl-track"><i></i></div>' +
      '<div class="dl-card-foot"><span class="dl-detail"></span><span class="dl-state"></span></div>';
    return card;
  }

  function dlCardPaint(card, job) {
    var pct = dlPercent(job);
    card.className = "dl-card " + (job.state === "done" ? "done" : (job.state === "error" ? "error" : "running"));
    card.querySelector(".dl-source").textContent = job.sourceName || job.source || "网络源";
    var titleEl = card.querySelector(".dl-card-title");
    titleEl.textContent = job.title || job.folder || "漫画";
    titleEl.title = titleEl.textContent;
    var chapterEl = card.querySelector(".dl-chapter");
    var pagesEl = card.querySelector(".dl-pages");
    if (job.state === "running") {
      chapterEl.textContent = job.current || "准备中…";
      var curTotal = Number(job.chapterPagesTotal) || 0;
      var curDone = Number(job.chapterPagesDone) || 0;
      pagesEl.textContent = curTotal ? (curDone + " / " + curTotal) : "—";
      pagesEl.title = "正在下载页数 / 总页数";
    } else if (job.state === "error") {
      chapterEl.textContent = job.error || "下载失败";
      pagesEl.textContent = "—";
      pagesEl.title = "";
    } else {
      chapterEl.textContent = "全部章节已完成";
      pagesEl.textContent = (Number(job.pagesDone) || 0) + " 页";
      pagesEl.title = "";
    }
    chapterEl.title = chapterEl.textContent;
    card.querySelector(".dl-pct").textContent = pct + "%";
    card.querySelector(".dl-track i").style.width = pct + "%";
    card.querySelector(".dl-detail").textContent =
      "已完成 " + (Number(job.chaptersDone) || 0) + " / " + (Number(job.chaptersTotal) || 0) + " 章 · " +
      (Number(job.pagesDone) || 0) + " 页";
    card.querySelector(".dl-state").textContent =
      job.state === "done" ? "已完成" : (job.state === "error" ? "失败" : "下载中");
  }

  function dlPaint() {
    var list = document.getElementById("dlList");
    if (!list) return;
    var active = 0, finished = 0, failed = 0;
    dlJobs.forEach(function (job) {
      if (job.state === "running") active++;
      else if (job.state === "error") failed++;
      else finished++;
    });
    var summary = document.getElementById("dlSummary");
    if (summary) {
      summary.innerHTML =
        '<span class="chip static">下载中 ' + active + "</span>" +
        '<span class="chip static">已完成 ' + finished + "</span>" +
        (failed ? '<span class="chip static">失败 ' + failed + "</span>" : "");
      if (window.MBLang) MBLang.localize(summary);
    }
    if (!dlJobs.length) {
      if (!list.querySelector(".empty")) {
        list.innerHTML = emptyState(
          "暂无下载任务",
          "在网络漫画详情页选择章节或整本下载后，可以看到来源、章节与实时页数进度。",
          "去网络页看看",
          "location.hash='#/network'"
        );
      }
      return;
    }
    var empty = list.querySelector(".empty");
    if (empty) empty.remove();
    var ordered = dlJobs.slice().sort(function (a, b) {
      var rank = function (job) { return job.state === "running" ? 0 : (job.state === "error" ? 1 : 2); };
      return rank(a) - rank(b) || (Number(b.started) || 0) - (Number(a.started) || 0);
    });
    var keep = {};
    ordered.forEach(function (job, index) {
      keep[job.id] = true;
      var card = list.querySelector('[data-job="' + job.id + '"]');
      if (!card) {
        card = dlCardNode(job);
        list.insertBefore(card, list.children[index] || null);
      }
      dlCardPaint(card, job);
    });
    $$(".dl-card", list).forEach(function (card) {
      if (!keep[card.getAttribute("data-job")]) card.remove();
    });
  }

  function renderDownloads(view) {
    dlView = view;
    view.innerHTML =
      '<div class="page-head"><div><h1>下载任务</h1>' +
        '<p class="sub">网络漫画的下载进度实时显示在这里，完成后自动入库并可在书库中阅读。</p></div>' +
        '<div class="dl-summary" id="dlSummary"></div>' +
      "</div>" +
      '<div class="dl-list" id="dlList"></div>';
    dlPaint();
    dlBadgePaint();
    dlFetch();
  }

  async function renderNetSeries(view, query) {
    var mySeq = routeSeq; /* 记录本次渲染所属的路由序号 */
    var source = query.get("source") || "";
    var id = query.get("id") || "";
    var quickTitle = query.get("t") || "";
    var quickCover = query.get("c") || "";
    var sourceName = netSourceName(source);
    /* 先用列表页带过来的标题/封面占位，详情与章节在后台加载，避免整页白等 */
    view.innerHTML =
      '<a class="back-link net-back-fixed" href="#/network"><svg class="icon"><use href="#i-left"/></svg>返回网络源</a>' +
      '<section class="series-hero net-hero">' +
        '<div class="poster">' +
          (quickCover ? '<img src="' + esc(quickCover) + '" alt="" onerror="this.style.display=\'none\'">' : "") +
        "</div>" +
        '<div class="info"><h1>' + esc(quickTitle || "正在加载…") + "</h1>" +
          '<div class="chip-row"><a class="badge accent" href="#/network?source=' + encodeURIComponent(source) + '">' + esc(sourceName) + "</a></div>" +
          '<p class="desc">正在读取章节列表…</p>' +
        "</div>" +
      "</section>";
    var params = new URLSearchParams({ source: source, id: id });
    var data;
    try {
      data = await api("/api/network/detail?" + params.toString());
    } catch (err) {
      if (mySeq !== routeSeq) return; /* 已离开该页，忽略本次错误 */
      view.innerHTML = '<a class="back-link net-back-fixed" href="#/network"><svg class="icon"><use href="#i-left"/></svg>返回网络源</a>' +
        emptyState("无法打开该漫画", err.message || "请检查网络源配置", "前往设置", "location.hash='#/settings'");
      return;
    }
    /* 关键：加载期间用户已返回/切页，放弃渲染，避免把当前页面强行顶回详情页 */
    if (mySeq !== routeSeq) return;
    netSelectExit();
    var comic = data.comic;
    var chapters = data.chapters || [];
    /* 服务器未返回章节（接口受限/超时）时，回退到本地缓存的章节目录 */
    if (!chapters.length) {
      var localCh = netChaptersLocalGet(source, id);
      if (localCh) chapters = localCh;
    }

    state.netChapters = state.netChapters || {};
    var chapterList = chapters.map(function (ch) {
      return { id: ch.id, name: ch.name, order: ch.order, pageCount: ch.pageCount || 0 };
    });
    state.netChapters[source + "|" + comic.id] = chapterList;
    netChaptersLocalSet(source, comic.id, chapterList);

    /* 继续观看：优先上次进入的章节，其次任意有阅读进度的章节 */
    var lastInfo = null;
    try { lastInfo = JSON.parse(localStorage.getItem("mb.net.last." + source + "." + comic.id) || "null"); } catch (e) {}
    var continueChapter = null;
    if (lastInfo && lastInfo.chapter) {
      chapters.forEach(function (ch) { if (String(ch.id) === String(lastInfo.chapter)) continueChapter = ch; });
    }
    if (!continueChapter) {
      chapters.some(function (ch) {
        var saved = 0;
        try { saved = Number(localStorage.getItem("mb.net." + source + "." + ch.id) || 0); } catch (e) {}
        if (saved > 0) { continueChapter = ch; return true; }
        return false;
      });
    }
    var continuePage = 0;
    if (continueChapter) {
      try { continuePage = Number(localStorage.getItem("mb.net." + source + "." + continueChapter.id) || 0); } catch (e) {}
    }

    function readHref(ch, count, page) {
      var params = new URLSearchParams({
        source: source,
        comic: comic.id,
        chapter: ch.id,
        order: String(ch.order),
        count: String(count || ch.pageCount || 0),
        name: ch.name,
        title: comic.title
      });
      if (page > 0) params.set("page", String(page));
      return "#/netread?" + params.toString();
    }

    var html =
      '<a class="back-link net-back-fixed" href="#/network"><svg class="icon"><use href="#i-left"/></svg>返回网络源</a>' +
      '<section class="series-hero net-hero">' +
        '<div class="poster" id="netPoster">' +
          (comic.cover ? '<img id="netCoverImg" src="' + esc(comic.cover) + '" alt="" onerror="this.style.display=\'none\'">' : "") +
          '<div class="cover-loading" id="coverLoading" hidden><div class="cover-bar"><i></i></div><span class="cover-pct">0%</span></div>' +
          '<button type="button" class="cover-retry btn sm" id="coverRetry" hidden>重新获取封面</button>' +
        "</div>" +
        '<div class="info"><h1>' + esc(comic.title) + "</h1>" +
          '<div class="chip-row"><a class="badge accent" href="#/network?source=' + encodeURIComponent(comic.source || source) + '">' + esc(sourceName) + "</a>" +
            (comic.status ? '<span class="badge mint">' + esc(comic.status) + "</span>" : "") +
            '<span class="badge">' + chapters.length + " 话</span>" +
            (comic.genre ? netTagLinks(comic.source || source, comic.genre) : "") +
            (comic.region ? netTagLinks(comic.source || source, comic.region) : "") +
            (comic.category && comic.category !== comic.genre ? netTagLinks(comic.source || source, comic.category) : "") +
            (comic.type ? netTagLinks(comic.source || source, comic.type) : "") +
          "</div>" +
          (comic.description ? '<p class="desc">' + esc(comic.description) + "</p>" : "") +
          '<div class="meta-grid">' +
            (comic.author ? '<div>作者<strong><a class="link" href="#/network?source=' + encodeURIComponent(comic.source || source) + "&q=" + encodeURIComponent(comic.author) + '">' + esc(comic.author) + "</a></strong></div>" : "") +
            (comic.region ? "<div>地区<strong>" + netTagLinks(comic.source || source, comic.region) + "</strong></div>" : "") +
            (comic.category ? "<div>分类<strong>" + netTagLinks(comic.source || source, comic.category) + "</strong></div>" : "") +
            (comic.type ? "<div>类型<strong>" + netTagLinks(comic.source || source, comic.type) + "</strong></div>" : "") +
            (comic.updated ? "<div>更新<strong>" + esc(comic.updated) + "</strong></div>" : "") +
            (comic.published ? "<div>发布<strong>" + esc(comic.published) + "</strong></div>" : "") +
            '<div>来源<strong><a class="link" href="#/network?source=' + encodeURIComponent(comic.source || source) + '">' + esc(sourceName) + "</a></strong></div>" +
          "</div>" +
          '<div class="series-links">' +
            '<button type="button" class="btn sm" id="netDownloadAll"><svg class="icon"><use href="#i-download"/></svg>下载整本</button>' +
            (/^https?:\/\//i.test(comic.id || "")
              ? '<a class="btn sm" href="' + esc(comic.id) + '" target="_blank" rel="noopener">' +
                  '<svg class="icon"><use href="#i-globe"/></svg>访问 ↗</a>'
              : "") +
          "</div>" +
        "</div>" +
      "</section>" +
      '<div class="chapter-toolbar">' +
        '<div class="tabs"><button class="active">章节<span class="sep"></span>' + chapters.length + "</button></div>" +
        '<div class="chapter-tools">' +
          (continueChapter ? '<button type="button" class="btn primary sm" id="netContinue">继续观看' + (continuePage > 0 ? "（第 " + continuePage + " 页）" : "") + "</button>" : "") +
          '<button type="button" class="btn ghost sm" id="netSort" title="切换升序 / 降序" aria-label="切换升序 / 降序">' + sortBtnHTML(chapterSortAsc()) + "</button>" +
          '<button type="button" class="btn ghost sm" id="netDetailRefresh" title="重新获取详情与章节"><svg class="icon"><use href="#i-refresh"/></svg></button>' +
        "</div>" +
      "</div>";

    if (!chapters.length) {
      html += emptyState("没有章节", "该漫画暂无可阅读章节，或源未返回章节数据。");
    } else {
      html += '<div class="chapter-list" id="netChapters"></div>';
    }
    view.innerHTML = html;
    netSelectBoundOnce();
    bindNetCover(comic);
    /* 详情/章节默认缓存数小时，目录有更新时用这个按钮强制重取 */
    var detailRefresh = $("#netDetailRefresh");
    if (detailRefresh) {
      detailRefresh.addEventListener("click", async function () {
        if (detailRefresh.classList.contains("busy")) return;
        detailRefresh.classList.add("busy");
        try {
          await api("/api/network/detail?" + new URLSearchParams({ source: source, id: id, refresh: "1" }).toString(), { timeout: 30000 });
          location.reload();
        } catch (err) {
          detailRefresh.classList.remove("busy");
          toast(err.message || "刷新失败", "error");
        }
      });
    }

    var sortAsc = chapterSortAsc();
    var dlKey = source + "|" + comic.id;
    var dlInfo = netDownloadedCache[dlKey];
    if (!dlInfo) dlInfo = netDownloadedCache[dlKey] = { ids: {}, loaded: false };

    /* 章节角标：优先从「第N话」这类标题提取，避免把 slug 当成序号显示成 6-185079-4 */
    function chapterBadge(ch) {
      var m = String(ch.name || "").match(/第\s*(\d+(?:\.\d+)?)\s*[话話集章回节節卷]/);
      if (m) return m[1];
      var num = String(ch.number == null ? "" : ch.number).trim();
      if (/^\d+(?:\.\d+)?$/.test(num)) return num;
      /* 快看等站点用「1.01 穿越成丑女」这种标题，开头的编号就是章节号 */
      var lead = String(ch.name || "").match(/^(\d+(?:\.\d+)?)(?=[\s.、:：]|$)/);
      if (lead) return lead[1];
      return "CH";
    }

    function chapterItem(ch) {
      var count = ch.pageCount || netStoredCount(source, ch.id);
      var known = count > 0;
      var readPage = 0;
      try { readPage = Number(localStorage.getItem("mb.net." + source + "." + ch.id) || 0); } catch (e) {}
      var opened = readPage > 0;
      /* 只有读到最后一页才算“全部读完”，中途离开显示“未全部读完” */
      var finished = opened && known && readPage >= count;
      var stateCls = finished ? "read" : opened ? "partial" : "unread";
      var stateText = finished ? "全部读完" : opened ? "未全部读完" : "未读";
      var status = finished
        ? "全部读完，共 " + count + " 页"
        : opened
          ? "未全部读完，已读第 " + Math.min(readPage, known ? count : readPage) + (known ? " / " + count : "") + " 页"
          : (known ? "未读，共 " + count + " 页" : "未读，点击加载页面");
      var downloaded = !!dlInfo.ids[String(ch.id)];
      return (
        '<a class="chapter net ' + stateCls + '" href="' + esc(readHref(ch, count)) + '" data-chapter="' + esc(ch.id) + '" data-order="' + ch.order +
          '" data-count="' + (known ? count : 0) + '" data-name="' + esc(ch.name) + '">' +
          '<div class="no">' + esc(chapterBadge(ch)) + "</div>" +
          '<div class="info"><strong><span class="ch-name">' + esc(ch.name) + "</span>" + chAccessTag(ch.access) +
            '<em class="ch-state">' + stateText + "</em></strong><span>" + status + "</span></div>" +
          (downloaded
            ? '<span class="chapter-dl done" title="已下载" aria-label="已下载"><svg class="icon"><use href="#i-check"/></svg></span>'
            : '<span class="chapter-dl" role="button" tabindex="0" title="下载本章" aria-label="下载本章"><svg class="icon"><use href="#i-download"/></svg></span>') +
          '<span class="go"><svg class="icon"><use href="#i-right"/></svg></span>' +
        "</a>"
      );
    }

    /* 页数未知也直接进入阅读器，由阅读器异步解析章节页面 */
    function bindChapters() {
      $$("#netChapters .chapter").forEach(function (link) {
        link.addEventListener("click", async function (ev) {
          var dl = ev.target.closest ? ev.target.closest(".chapter-dl") : null;
          if (dl) {
            ev.preventDefault();
            ev.stopPropagation();
            if (dl.classList.contains("done")) return;
            var target = chapters.filter(function (ch) {
              return String(ch.id) === String(link.getAttribute("data-chapter"));
            })[0];
            if (target) openNetDownloadDialog(comic, [target]);
            return;
          }
          if (netSelect.mode) {
            ev.preventDefault();
            netSelectToggle(link.getAttribute("data-chapter"));
          }
        });
        if (window.MBLongPress) {
          window.MBLongPress.on(link, function () {
            netSelectEnter(comic, chapters, link.getAttribute("data-chapter"));
          });
        }
      });
    }

    function paintChapters() {
      var box = document.getElementById("netChapters");
      if (!box) return;
      var list = chapters.slice().sort(function (a, b) {
        return (Number(a.order || 0) - Number(b.order || 0)) * (sortAsc ? 1 : -1);
      });
      box.innerHTML = list.map(chapterItem).join("");
      bindChapters();
      if (netSelect.mode) netSelectPaint();
      syncDownloadAll();
    }

    /* 已下载状态：后端记录每个成功下完的章节 */
    function syncDownloadAll() {
      var btn = document.getElementById("netDownloadAll");
      if (!btn) return;
      var all = chapters.length > 0 && chapters.every(function (ch) { return dlInfo.ids[String(ch.id)]; });
      btn.classList.toggle("done", all);
      btn.disabled = all;
      btn.innerHTML = all
        ? '<svg class="icon"><use href="#i-check"/></svg>已下载'
        : '<svg class="icon"><use href="#i-download"/></svg>下载整本';
    }

    function refreshDownloaded() {
      api("/api/network/downloaded?" + new URLSearchParams({ source: source, comic: comic.id }).toString())
        .then(function (res) {
          var ids = {};
          ((res && res.chapters) || []).forEach(function (id) { ids[String(id)] = true; });
          dlInfo.ids = ids;
          dlInfo.loaded = true;
          paintChapters();
        })
        .catch(function () {});
    }
    netDownloadedHooks[dlKey] = refreshDownloaded;

    paintChapters();
    refreshDownloaded();

    var sortBtn = document.getElementById("netSort");
    if (sortBtn) {
      sortBtn.innerHTML = sortBtnHTML(sortAsc);
      sortBtn.addEventListener("click", function () {
        sortAsc = !sortAsc;
        sortBtn.innerHTML = sortBtnHTML(sortAsc);
        saveChapterSort(sortAsc);
        paintChapters();
      });
    }

    var contBtn = document.getElementById("netContinue");
    if (contBtn && continueChapter) {
      contBtn.addEventListener("click", async function () {
        /* 首次解析页数可能较慢：按钮进入加载态，避免点了没反应 */
        if (contBtn.dataset.busy === "1") return;
        contBtn.dataset.busy = "1";
        var label = contBtn.innerHTML;
        if (!continueChapter.pageCount) {
          contBtn.classList.add("busy");
          contBtn.innerHTML = "正在解析章节…";
          try {
            var res = await api("/api/network/pages?" + new URLSearchParams({
              source: source,
              comic: comic.id,
              chapter: continueChapter.id,
              order: String(continueChapter.order || 0)
            }).toString(), { timeout: 45000 });
            continueChapter.pageCount = Number((res && res.count) || 0);
            window.__mbPageError = "";
          } catch (e) {
            window.__mbPageError = (e && e.message) || "";
          }
          contBtn.classList.remove("busy");
          contBtn.innerHTML = label;
        }
        contBtn.dataset.busy = "";
        if (continueChapter.pageCount > 0) {
          location.hash = readHref(continueChapter, continueChapter.pageCount, continuePage);
        } else {
          toast(window.__mbPageError || "该章节暂无可用页面", "error");
        }
      });
    }

    var dlAll = document.getElementById("netDownloadAll");
    if (dlAll) {
      dlAll.addEventListener("click", function () {
        if (!chapters.length) { toast("没有可下载的章节", "error"); return; }
        /* 只补下未完成的章节，已下载的不重复下载 */
        var missing = chapters.filter(function (ch) { return !dlInfo.ids[String(ch.id)]; });
        if (!missing.length) { toast("全部章节已下载"); return; }
        openNetDownloadDialog(comic, missing);
      });
    }
  }

  /* 网络源封面：失败显示重试，获取中显示进度与速率，完成后只保留封面 */
  function fetchNetCover(url, onProgress) {
    return new Promise(function (resolve, reject) {
      var xhr = new XMLHttpRequest();
      xhr.open("GET", url, true);
      xhr.responseType = "blob";
      xhr.onprogress = function (ev) { onProgress(ev.loaded, ev.total || 0); };
      xhr.onload = function () {
        if (xhr.status >= 200 && xhr.status < 300) resolve(xhr.response);
        else reject(new Error("HTTP " + xhr.status));
      };
      xhr.onerror = function () { reject(new Error("网络错误")); };
      xhr.send();
    });
  }

  function bindNetCover(comic) {
    var poster = $("#netPoster");
    var btn = $("#coverRetry");
    var box = $("#coverLoading");
    if (!poster || !btn) return;
    var img = $("#netCoverImg");
    var bar = box ? box.querySelector("i") : null;
    var label = box ? box.querySelector(".cover-pct") : null;
    var url = (comic && comic.cover) || "";
    var busy = false;

    function showRetry(show) { btn.hidden = !show; }

    function setProgress(loaded, total, started) {
      if (!box) return;
      box.hidden = false;
      var pct = total > 0 ? Math.min(100, Math.round(loaded / total * 100)) : 0;
      if (bar) bar.style.width = pct + "%";
      var secs = Math.max(0.25, (Date.now() - started) / 1000);
      var speed = loaded / secs / 1024;
      if (label) {
        label.textContent = pct + "%，" +
          (speed >= 1024 ? (speed / 1024).toFixed(1) + " MB/s" : Math.max(1, Math.round(speed)) + " KB/s");
      }
    }

    function done(blob) {
      if (box) box.hidden = true;
      showRetry(false);
      if (!img) {
        img = document.createElement("img");
        img.id = "netCoverImg";
        img.alt = "";
        poster.insertBefore(img, poster.firstChild);
      }
      if (img.dataset.obj) { URL.revokeObjectURL(img.dataset.obj); }
      var obj = URL.createObjectURL(blob);
      img.dataset.obj = obj;
      img.style.display = "";
      img.src = obj;
    }

    function retry() {
      if (!url || busy) return;
      busy = true;
      showRetry(false);
      var target = url + (url.indexOf("?") >= 0 ? "&" : "?") + "retry=1&_t=" + Date.now();
      var started = Date.now();
      setProgress(0, 0, started);
      fetchNetCover(target, function (loaded, total) { setProgress(loaded, total, started); })
        .then(function (blob) { busy = false; done(blob); })
        .catch(function () { busy = false; if (box) box.hidden = true; showRetry(true); toast("封面获取失败，请稍后重试", "error"); });
    }

    if (img) img.addEventListener("error", function () { showRetry(true); });
    else showRetry(!!url);
    btn.addEventListener("click", retry);
  }

  /* ------------------------------------------------------------ 网络阅读元数据 ---- */

  function netChaptersLocalKey(source, comicId) {
    return "mb.net.chapters." + source + "." + comicId;
  }

  function netChaptersLocalGet(source, comicId) {
    try {
      var raw = localStorage.getItem(netChaptersLocalKey(source, comicId));
      if (!raw) return null;
      var list = JSON.parse(raw);
      return Array.isArray(list) && list.length ? list : null;
    } catch (e) { return null; }
  }

  function netChaptersLocalSet(source, comicId, list) {
    try {
      if (list && list.length) {
        localStorage.setItem(netChaptersLocalKey(source, comicId), JSON.stringify(list));
      }
    } catch (e) {}
  }

  async function netChapterList(source, comicId) {
    var key = source + "|" + comicId;
    state.netChapters = state.netChapters || {};
    if (state.netChapters[key]) return state.netChapters[key];
    /* 优先用本地缓存的章节列表，进入详情/阅读器时立即渲染，后台再向服务器刷新 */
    var local = netChaptersLocalGet(source, comicId);
    try {
      var data = await api("/api/network/detail?" + new URLSearchParams({ source: source, id: comicId }).toString(), { timeout: 30000 });
      var list = (data.chapters || []).map(function (ch) {
        return { id: ch.id, name: ch.name, order: ch.order, pageCount: ch.pageCount || 0 };
      });
      if (list.length) {
        state.netChapters[key] = list;
        netChaptersLocalSet(source, comicId, list);
        return list;
      }
      /* 服务器无章节时退回本地缓存 */
      if (local) { state.netChapters[key] = local; return local; }
      return [];
    } catch (e) {
      if (local) { state.netChapters[key] = local; return local; }
      return [];
    }
  }

  function netStoredCount(source, id) {
    /* 历史版本可能把腾讯预览图（1 页）当成总页数写进本地，1 视为未知，下次重新解析 */
    try {
      var n = Number(localStorage.getItem("mb.net.count." + source + "." + id) || 0);
      return n > 1 ? n : 0;
    } catch (e) { return 0; }
  }

  function netSaveCount(source, id, count) {
    count = Number(count || 0);
    if (count > 1) {
      try { localStorage.setItem("mb.net.count." + source + "." + id, String(count)); } catch (e) {}
    }
  }

  async function netResolveCount(source, comicId, chapterId, order) {
    try {
      var res = await api("/api/network/pages?" + new URLSearchParams({
        source: source,
        comic: comicId,
        chapter: chapterId,
        order: String(order || 0)
      }).toString(), { timeout: 45000 });
      var n = Number((res && res.count) || 0);
      netSaveCount(source, chapterId, n);
      window.__mbPageError = "";
      return n;
    } catch (e) {
      /* 记下服务端给出的具体原因（付费/签名受限等），供阅读器提示用户 */
      window.__mbPageError = (e && e.message) || "";
      return 0;
    }
  }

  function netReaderMeta(source, comicId, comicTitle, chapters, ch, page) {
    var count = Number(ch.pageCount || 0);
    var chapter = { id: ch.id, name: ch.name, order: Number(ch.order || 0), pageCount: count };

    function pageUrlFor(target, index) {
      return "/api/network/page?source=" + encodeURIComponent(source) +
        "&comic=" + encodeURIComponent(comicId) +
        "&chapter=" + encodeURIComponent(target.id) +
        "&order=" + encodeURIComponent(String(target.order || 0)) +
        "&n=" + index;
    }

    return {
      title: comicTitle,
      name: ch.name,
      pageCount: count,
      page: page,
      chapterId: ch.id,
      chapter: chapter,
      chapters: chapters,
      progressKey: "mb.net." + source + "." + ch.id,
      cacheKey: [source, comicId, ch.id, ch.order, count].join("|"),
      pageUrl: function (index) { return pageUrlFor(chapter, index); },
      resolveChapter: function (target) {
        var known = Number(target.pageCount || 0);
        var ready = known > 0 ? Promise.resolve(known) : netResolveCount(source, comicId, target.id, target.order);
        return ready.then(function (n) {
          if (!n) return null;
          target.pageCount = n;
          netSaveCount(source, target.id, n);
          return netReaderMeta(source, comicId, comicTitle, chapters, {
            id: target.id,
            name: target.name,
            order: target.order,
            pageCount: n
          }, 0);
        });
      },
      /* 连续阅读跨章时，记录当前实际所在章节，供详情页「继续观看」定位 */
      recordLast: function (target, page) {
        try {
          localStorage.setItem("mb.net.last." + source + "." + comicId, JSON.stringify({
            chapter: target.id,
            name: target.name,
            page: Number(page) || 0
          }));
        } catch (e) {}
      }
    };
  }

  /* ------------------------------------------------------------ 最近 ---- */

  async function renderRecent(view) {
    var data = await api("/api/series?sort=added&size=100");
    var html = '<div class="page-head"><div><h1>最近添加</h1><p class="sub">按入库时间排序，共 ' + fmtNum(data.total) + " 个系列</p></div></div>";
    if (!data.items.length) {
      html += emptyState("还没有新内容", "扫描书库后，新识别到的系列会出现在这里。", "前往书库管理", "location.hash='#/admin'");
    } else {
      html += '<div class="grid">' + data.items.map(seriesCard).join("") + "</div>";
    }
    view.innerHTML = html;
  }

  /* ------------------------------------------------------------ 管理 ---- */

  async function renderAdmin(view) {
    var libs = state.boot.libraries;
    var html = '<div class="admin-page">' +
      '<div class="page-head"><div><h1>书库管理</h1><p class="sub">挂载宿主机漫画目录，添加后自动建立索引</p></div><div class="spacer"></div>' +
      '<button class="btn primary" id="addLibraryBtn"><svg class="icon"><use href="#i-plus"/></svg>添加书库</button></div>';

    html += '<div class="panel"><div class="panel-head"><h3>已配置的书库</h3><span class="spacer"></span><button class="btn sm" id="scanAllBtn"><svg class="icon"><use href="#i-refresh"/></svg>全部扫描</button></div>';
    if (!libs.length) {
      html += '<p style="color:var(--text-3);font-size:13.5px;padding:10px 2px">还没有书库。点击右上角「添加书库」，选择容器内挂载的目录。</p>';
    } else {
      html += libs.map(function (lib) {
        var note = libOptions(lib).note || "";
        return (
          '<div class="lib-row" data-open="' + lib.id + '" title="打开「' + esc(lib.name) + '」">' +
            '<div class="lib-icon" data-type="' + esc(lib.type) + '"><svg class="icon"><use href="#' + libIcon(lib.type) + '"/></svg></div>' +
            '<div class="lib-main">' +
              '<div class="lib-title"><strong>' + esc(lib.name) + '</strong><span class="badge ' + typeTone(lib.type) + '">' + esc(typeLabel(lib.type)) + "</span></div>" +
              '<span class="lib-path">' + esc(lib.path) + "</span>" +
              (note ? '<span class="lib-note">备注：' + esc(note) + "</span>" : "") + "</div>" +
            '<div class="lib-status" id="scanStatus-' + lib.id + '">' + (lib.last_scan ? "上次扫描 " + fmtDate(lib.last_scan) : "尚未扫描") + "</div>" +
            '<div class="lib-actions">' +
              '<button class="btn sm" data-scan="' + lib.id + '"><svg class="icon"><use href="#i-refresh"/></svg>扫描</button>' +
              '<button class="btn sm ghost" data-edit="' + lib.id + '">设置</button>' +
              '<button class="btn sm danger" data-del="' + lib.id + '"><svg class="icon"><use href="#i-trash"/></svg></button>' +
            "</div>" +
          "</div>"
        );
      }).join("");
    }
    html += "</div>";

    html += '<div class="panel"><div class="panel-head"><h3>支持的文件格式与目录规则</h3></div>' +
      '<div class="format-list">' +
        formatRow("压缩包", "CBZ / ZIP / CBR / RAR / CB7 / 7Z / CBT / TAR.GZ") +
        formatRow("电子书", "PDF / EPUB") +
        formatRow("图片目录", "JPG / PNG / WEBP / GIF / AVIF / BMP，按自然顺序排序") +
        formatRow("命名识别", "Vol.1 / 第1卷 / v01 / 第1话 / Ch.001 / #001 / Season 01 / 番外") +
        formatRow("元数据", "ComicInfo.xml（系列、卷、话、作者、简介、标签）") +
        formatRow("封面", "cover / folder / poster / 封面 侧车图片") +
      "</div>" +
    "</div>";

    html += '</div>'; // .admin-page

    view.innerHTML = html;
    updateStorageChip(libs);

    $("#addLibraryBtn").addEventListener("click", openAddLibrary);
    var scanAll = $("#scanAllBtn");
    if (scanAll) {
      scanAll.addEventListener("click", function () {
        libs.forEach(function (lib) {
          api("/api/libraries/" + lib.id + "/scan", { method: "POST" })
            .then(function () { pollScan(lib.id); })
            .catch(function (err) { toast(err.message, "error"); });
        });
      });
    }
    $$("[data-scan]").forEach(function (btn) {
      btn.addEventListener("click", async function () {
        var id = Number(btn.getAttribute("data-scan"));
        btn.disabled = true;
        try {
          await api("/api/libraries/" + id + "/scan", { method: "POST" });
          toast("扫描已开始");
          pollScan(id);
        } catch (err) {
          toast(err.message, "error");
        } finally {
          setTimeout(function () { btn.disabled = false; }, 1200);
        }
      });
    });
    $$("[data-del]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var id = Number(btn.getAttribute("data-del"));
        var lib = libs.filter(function (l) { return l.id === id; })[0];
        openModal(
          "<h3>删除书库</h3><p class=\"modal-sub\">将移除「" + esc(lib ? lib.name : "") + "」的索引记录，不会删除磁盘上的文件。</p>" +
          '<div class="modal-actions"><button class="btn" data-close="1">取消</button><button class="btn danger" id="confirmDel">确认删除</button></div>'
        );
        $("#confirmDel").addEventListener("click", async function () {
          await api("/api/libraries/" + id, { method: "DELETE" });
          closeModal();
          toast("已删除书库");
          state.boot = await api("/api/bootstrap");
          renderAdmin($("#view"));
        });
      });
    });
    $$("[data-edit]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var id = Number(btn.getAttribute("data-edit"));
        var lib = libs.filter(function (l) { return l.id === id; })[0];
        openLibrarySettings(lib);
      });
    });
    /* 点书库整行按类型进入对应页面：写真 → 写真页，其它 → 书库页 */
    $$(".lib-row[data-open]").forEach(function (row) {
      row.addEventListener("click", function (ev) {
        if (ev.target.closest("button, a")) return;
        var id = Number(row.getAttribute("data-open"));
        var lib = libs.filter(function (l) { return l.id === id; })[0];
        location.hash = libraryHref(lib);
      });
    });
    libs.forEach(function (lib) {
      api("/api/libraries/" + lib.id + "/scan").then(function (st) {
        if (st && st.status === "scanning") pollScan(lib.id);
      }).catch(function () {});
    });
  }

  var LIB_TYPES = [
    { value: "comic", label: "漫画（日漫/国漫，按卷话解析）" },
    { value: "western", label: "美漫（按 Volume/Issue 解析）" },
    { value: "book", label: "书籍（PDF/EPUB 为主）" },
    { value: "image", label: "图片（纯图片目录）" },
    { value: "photo", label: "写真（按站点 / 日期 / 编号解析）" }
  ];

  function typeLabel(type) {
    return { comic: "漫画", western: "美漫", book: "书籍", image: "图片", photo: "写真" }[type] || type;
  }

  function libIcon(type) {
    return {
      comic: "i-lib-comic",
      western: "i-lib-western",
      book: "i-book",
      image: "i-image",
      photo: "i-photo"
    }[type] || "i-folder";
  }

  function typeTone(type) {
    return { comic: "accent", western: "amber", book: "mint", image: "violet", photo: "pink" }[type] || "";
  }

  function formatRow(title, desc) {
    return '<div class="format-row"><strong>' + esc(title) + "</strong><span>" + esc(desc) + "</span></div>";
  }

  function openLibrarySettings(lib) {
    var options = libOptions(lib);
    openModal(
      '<div class="modal-scroll">' +
        "<h3>书库设置<span class=\"sep\"></span>" + esc(lib.name) + "</h3>" +
        '<p class="modal-sub">' + esc(lib.path) + "</p>" +
        '<div class="field" style="margin-top:18px"><label>书库名称</label><input class="input" id="libName" value="' + esc(lib.name) + '" placeholder="例如：我的漫画"></div>' +
        '<div class="field"><label>备注（可选）</label><input class="input" id="libNote" placeholder="例如：主藏 / 移动硬盘备份 / 朋友共享" value="' + esc(options.note || "") + '">' +
          '<span class="hint">显示在书库列表中，方便区分同名或相似目录。</span></div>' +
        '<div class="field"><label>书库类型</label><select class="input" id="libType">' +
          LIB_TYPES.map(function (t) {
            return '<option value="' + t.value + '"' + (lib.type === t.value ? " selected" : "") + ">" + t.label + "</option>";
          }).join("") +
        "</select>" +
          '<span class="hint">类型决定目录如何拆成系列与章节。改动后会清空该库的索引并自动重新扫描，阅读进度也会重置。</span></div>' +
        '<div class="field"><label>单行本目录（可选）</label><input class="input" id="oneshotDir" placeholder="例如 oneshots" value="' + esc(options.oneshotDir || "") + '">' +
          '<span class="hint">该目录下的每个文件都会被识别为独立系列。</span></div>' +
      "</div>" +
      '<div class="modal-actions"><button class="btn" data-close="1">取消</button><button class="btn primary" id="saveLib">保存</button></div>',
      "inner"
    );
    $("#saveLib").addEventListener("click", async function () {
      var nextType = $("#libType").value;
      var typeChanged = nextType !== lib.type;
      try {
        await api("/api/libraries/" + lib.id, {
          method: "PATCH",
          body: {
            name: $("#libName").value.trim() || lib.name,
            type: nextType,
            options: Object.assign({}, options, {
              oneshotDir: $("#oneshotDir").value.trim(),
              note: $("#libNote").value.trim()
            })
          }
        });
        closeModal();
        state.boot = await api("/api/bootstrap");
        renderAdmin($("#view"));
        if (typeChanged) {
          toast("类型已改为" + typeLabel(nextType) + "，正在重建索引");
          pollScan(lib.id, function () {
            api("/api/bootstrap").then(function (b) { state.boot = b; });
          });
        } else {
          toast("设置已保存");
        }
      } catch (err) { toast(err.message, "error"); }
    });
  }

  /* ------------------------------------------------------- 添加书库 ---- */

  async function openAddLibrary() {
    var roots = (state.boot.roots || []);
    var browsePath = roots[0] || "";
    openModal(
      '<div class="modal-scroll">' +
        "<h3>添加书库</h3>" +
        '<p class="modal-sub">可填写服务器上任意可访问的目录；Docker 部署时请确保该目录已挂载进容器</p>' +
        '<div class="field" style="margin-top:18px"><label>书库名称</label><input class="input" id="newLibName" placeholder="例如 我的漫画"></div>' +
        '<div class="field"><label>目录路径</label><input class="input" id="newLibPath" value="' + esc(browsePath) + '" placeholder="/comic、/photo 或 D:\\Comics"></div>' +
        '<div class="field"><label>书库类型</label>' +
          '<div class="segmented lib-type-seg" id="newLibType">' +
            LIB_TYPES.map(function (t, i) {
              return '<button type="button" data-value="' + t.value + '" class="' + (i === 0 ? "active" : "") + '" title="' + esc(t.label) + '">' + esc(typeLabel(t.value)) + "</button>";
            }).join("") +
          "</div>" +
          '<span class="field-hint">' + esc((LIB_TYPES[0] || {}).label || "") + '</span>' +
        "</div>" +
        '<div class="field"><label>快速选择</label><div class="chip-row root-chips" id="rootChips">' +
          roots.map(function (r) { return '<button class="chip" data-root="' + esc(r) + '"><span class="chip-label">' + esc(r) + "</span></button>"; }).join("") +
          '<button class="chip" id="browseBtn"><svg class="icon" style="width:14px;height:14px"><use href="#i-folder"/></svg>浏览目录</button>' +
        "</div></div>" +
        '<div id="pathBrowserWrap"></div>' +
      "</div>" +
      '<div class="modal-actions"><button class="btn" data-close="1">取消</button><button class="btn primary" id="createLib">添加并扫描</button></div>',
      "wide inner"
    );

    $$("#rootChips [data-root]").forEach(function (chip) {
      chip.addEventListener("click", function () {
        $("#newLibPath").value = chip.getAttribute("data-root");
        /* 快速选择是明确的目录切换意图：强制按目录名重新推断类型，
           不受之前手动改过下拉框的影响 */
        typeTouched = false;
        inferLibType(chip.getAttribute("data-root"));
        /* 同时同步书库名称：路径末段作为默认名（如 /photo → photo） */
        var seg = String(chip.getAttribute("data-root") || "").replace(/[\\\/]+$/, "").split(/[\\\/]/).pop();
        if (seg && !$("#newLibName").value.trim()) $("#newLibName").value = seg;
      });
    });
    $("#browseBtn").addEventListener("click", function () {
      renderPathBrowser($("#pathBrowserWrap"), $("#newLibPath").value);
    });

    /* 按目录名自动推断书库类型：photo/写真 → 写真，comic → 漫画，western → 美漫。
       用户手动改过类型后不再自动覆盖。 */
    var typeTouched = false;
    function libTypeValue() {
      var el = $("#newLibType .active");
      return el ? el.getAttribute("data-value") : "comic";
    }
    function setLibType(value) {
      $$("#newLibType button").forEach(function (b) {
        b.classList.toggle("active", b.getAttribute("data-value") === value);
      });
      var t = LIB_TYPES.filter(function (x) { return x.value === value; })[0];
      var hint = $("#newLibType").nextElementSibling;
      if (hint && t) hint.textContent = t.label;
    }
    $$("#newLibType button").forEach(function (b) {
      b.addEventListener("click", function () {
        typeTouched = true;
        setLibType(b.getAttribute("data-value"));
      });
    });
    function inferLibType(path, force) {
      if (typeTouched && !force) return;
      var p = String(path || "").toLowerCase();
      if (/写真|photo|gravure|photoset/.test(p)) setLibType("photo");
      else if (/漫画|comic/.test(p)) setLibType("comic");
      else if (/美漫|western/.test(p)) setLibType("western");
      else if (/book|epub|pdf|书籍/.test(p)) setLibType("book");
    }
    $("#newLibPath").addEventListener("input", function () { inferLibType(this.value); });
    inferLibType($("#newLibPath").value);
    $("#createLib").addEventListener("click", async function () {
      var path = $("#newLibPath").value.trim();
      if (!path) { toast("请填写目录路径", "error"); return; }
      var btn = $("#createLib");
      btn.disabled = true;
      try {
        var res = await api("/api/libraries", {
          method: "POST",
          body: { name: $("#newLibName").value.trim(), path: path, type: libTypeValue() }
        });
        closeModal();
        toast("书库已添加，正在扫描");
        state.boot = await api("/api/bootstrap");
        pollScan(res.library.id, function () {
          api("/api/bootstrap").then(function (b) { state.boot = b; });
        });
        location.hash = "#/admin";
        route();
      } catch (err) {
        toast(err.message, "error");
        btn.disabled = false;
      }
    });
  }

  async function renderPathBrowser(container, path) {
    container.innerHTML = '<div class="path-browser"><div class="path-crumbs">加载中…</div></div>';
    try {
      var data = await api("/api/paths/list?path=" + encodeURIComponent(path || ""));
      var dirs = data.dirs.map(function (d) {
        return '<div class="path-item" data-dir="' + esc(d.path) + '"><svg class="icon"><use href="#i-folder"/></svg><span>' + esc(d.name) + "</span></div>";
      }).join("");
      container.innerHTML =
        '<div class="path-browser">' +
          '<div class="path-crumbs"><span>' + esc(data.path) + "</span></div>" +
          '<div class="path-list">' +
            (data.parent ? '<div class="path-item" data-dir="' + esc(data.parent) + '"><svg class="icon back"><use href="#i-left"/></svg><span>返回上一级</span></div>' : "") +
            (dirs || '<div class="path-empty">没有子目录</div>') +
          "</div>" +
          '<div style="padding:10px 12px;border-top:1px solid var(--line);display:flex;gap:8px;justify-content:flex-end">' +
            '<button class="btn sm primary" id="pickPath">使用此目录</button>' +
          "</div>" +
        "</div>";
      $$("[data-dir]", container).forEach(function (item) {
        item.addEventListener("click", function () { renderPathBrowser(container, item.getAttribute("data-dir")); });
      });
      $("#pickPath", container).addEventListener("click", function () {
        $("#newLibPath").value = data.path;
        toast("已选择目录");
      });
    } catch (err) {
      container.innerHTML = '<div class="path-browser"><div class="path-empty">' + esc(err.message) + "</div></div>";
    }
  }

  /* ------------------------------------------------------------ 设置 ---- */

  async function renderSettings(view) {
    var settings = await api("/api/settings");
    var themeMode = (window.MBTheme && window.MBTheme.mode()) || settings.theme || "system";
    var proxyCfg = settings.proxy || { enabled: false, protocol: "http", host: "", port: 0, username: "", password: "", link: "" };

    function seg(name, value, items) {
      return '<div class="segmented" data-seg="' + name + '">' + items.map(function (item) {
        return '<button data-value="' + item.value + '" class="' + (value === item.value ? "active" : "") + '">' +
          (item.icon ? '<svg class="icon"><use href="#' + item.icon + '"/></svg>' : "") + item.label + "</button>";
      }).join("") + "</div>";
    }

    view.innerHTML =
      '<div class="page-head"><div><h1>设置</h1><p class="sub">阅读偏好保存在服务端，换设备也能保持一致</p></div></div>' +
      '<div class="panel"><div class="panel-head"><h3>外观</h3></div>' +
        '<div class="setting-row"><div class="label"><strong>主题</strong><span>切换动画使用 View Transitions 圆形扩散</span></div>' +
          seg("theme", themeMode, [
            { value: "light", label: "明亮", icon: "i-sun" },
            { value: "dark", label: "暗黑", icon: "i-moon" },
            { value: "system", label: "跟随系统" }
          ]) +
        "</div>" +
        '<div class="setting-row"><div class="label"><strong>语言</strong><span>切换后页面会重新加载</span></div>' +
          '<div class="lang-pick">' +
            '<select class="input" id="langSelect">' +
              (window.MBLang ? MBLang.LANGS : [{ code: "zh-CN", label: "简体中文" }]).map(function (l) {
                return '<option value="' + l.code + '"' + (window.MBLang && MBLang.lang() === l.code ? " selected" : "") + ">" + l.label + "</option>";
              }).join("") +
            "</select>" +
          "</div>" +
        "</div>" +
      "</div>" +
      '<div class="panel"><div class="panel-head"><h3>阅读</h3></div>' +
        '<div class="setting-row"><div class="label"><strong>默认阅读模式</strong><span>滑动模式已合并单页浏览</span></div>' +
          seg("readingMode", settings.readingMode === "single" ? "swipe" : settings.readingMode, [
            { value: "vertical", label: "条漫", icon: "i-strip" },
            { value: "double", label: "双页", icon: "i-double" },
            { value: "swipe", label: "滑动", icon: "i-swipe" }
          ]) +
        "</div>" +
        '<div class="setting-row"><div class="label"><strong>翻页方向</strong><span>日漫通常为从右往左</span></div>' +
          seg("direction", settings.direction, [
            { value: "ltr", label: "从左到右" },
            { value: "rtl", label: "从右到左" }
          ]) +
        "</div>" +
        '<div class="setting-row"><div class="label"><strong>页面铺满</strong><span>条漫 / 双页模式下的缩放策略</span></div>' +
          seg("pageFit", settings.pageFit, [
            { value: "height", label: "适应高度" },
            { value: "width", label: "适应宽度" },
            { value: "original", label: "原始尺寸" }
          ]) +
        "</div>" +
        '<div class="setting-row"><div class="label"><strong>双击缩放</strong><span>开启后双击图片，在「原始尺寸放大」与「常规显示」之间切换</span></div>' +
          '<button class="switch ' + (settings.doubleTapZoom !== false ? "on" : "") + '" id="doubleTapZoom"></button>' +
        "</div>" +
        '<div class="setting-row"><div class="label"><strong>预加载</strong><span>「整话全部」进入章节后按顺序加载所有图片；「仅相邻页」只加载当前页前后几张，省内存与流量</span></div>' +
          seg("preloadMode", settings.preloadMode === "window" ? "window" : "all", [
            { value: "all", label: "整话全部" },
            { value: "window", label: "仅相邻页" }
          ]) +
        "</div>" +
      "</div>" +
      '<div class="panel"><div class="panel-head"><h3>首页</h3></div>' +
        '<div class="setting-row"><div class="label"><strong>继续阅读</strong><span>首页展示最近阅读的进度卡片</span></div>' +
          '<button class="switch ' + (settings.homeContinue !== false ? "on" : "") + '" data-home="homeContinue"></button></div>' +
        '<div class="setting-row"><div class="label"><strong>最近添加</strong><span>首页展示最新加入书库的系列</span></div>' +
          '<button class="switch ' + (settings.homeRecent !== false ? "on" : "") + '" data-home="homeRecent"></button></div>' +
        '<div class="setting-row"><div class="label"><strong>在读系列</strong><span>首页展示正在追更的系列</span></div>' +
          '<button class="switch ' + (settings.homeReading !== false ? "on" : "") + '" data-home="homeReading"></button></div>' +
      "</div>" +
      '<div class="panel"><div class="panel-head"><h3>扫描</h3></div>' +
        '<div class="setting-row"><div class="label"><strong>启动时自动扫描</strong><span>容器启动后自动刷新所有书库索引</span></div>' +
          '<button class="switch ' + (settings.scanOnStart ? "on" : "") + '" id="scanOnStart"></button>' +
        "</div>" +
        '<div class="setting-row"><div class="label"><strong>排除目录</strong><span>逗号分隔，匹配目录名时跳过</span></div>' +
          '<input class="input" id="excludeDirs" style="max-width:360px" value="' + esc((settings.excludeDirs || []).join(", ")) + '" placeholder="例如：@eaDir, #recycle, 待整理">' +
        "</div>" +
        '<div class="setting-row"><div class="label"><strong>保存</strong><span>修改后需点击保存生效</span></div>' +
          '<button class="btn primary" id="saveSettings">保存设置</button>' +
        "</div>" +
      "</div>" +
      '<div class="panel"><div class="panel-head"><h3>书库识别规则</h3>' +
        '<span class="panel-hint">每行一个正则，匹配目录名；留空使用内置默认。修改后重新扫描书库生效。</span></div>' +
        '<div class="setting-row"><div class="label"><strong>章节目录</strong><span>命中即视为章节 / 卷目录，归入上级系列</span></div>' +
          '<textarea class="input" id="ruleChapterFolders" rows="4" spellcheck="false" placeholder="例如：第1话 / ch.001 / 第2卷" style="max-width:460px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px">' + esc(settings.ruleChapterFolders || "") + "</textarea></div>" +
        '<div class="setting-row"><div class="label"><strong>卷目录</strong><span>Vol.1 / 第1卷 / v01 / Season 01 等</span></div>' +
          '<textarea class="input" id="ruleVolumeFolders" rows="4" spellcheck="false" placeholder="例如：Vol.1 / v01 / Season 01" style="max-width:460px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px">' + esc(settings.ruleVolumeFolders || "") + "</textarea></div>" +
        '<div class="setting-row"><div class="label"><strong>封面文件名</strong><span>逗号分隔，不含扩展名，如 cover, folder, 封面</span></div>' +
          '<input class="input" id="ruleCoverNames" style="max-width:360px" value="' + esc(settings.ruleCoverNames || "") + '" placeholder="例如：cover, folder, 封面">' +
        "</div>" +
      "</div>" +
      '<div class="panel"><div class="panel-head"><h3>写真识别规则</h3>' +
        '<span class="panel-hint">预留捕获组：站点第 1/2 组、日期第 1~3 组（年月日）、编号第 1 组。修改后重新扫描写真书库生效。</span></div>' +
        '<div class="setting-row"><div class="label"><strong>站点 / 厂牌</strong><span>匹配开头方括号，如 [XIUREN秀人网]</span></div>' +
          '<input class="input" id="rulePhotoStudio" style="max-width:460px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px" value="' + esc(settings.rulePhotoStudio || "") + '" placeholder="例如：[XIUREN秀人网]">' +
        "</div>" +
        '<div class="setting-row"><div class="label"><strong>日期</strong><span>2018.01.19 / 2018-01-19 / 2018年1月19日</span></div>' +
          '<input class="input" id="rulePhotoDate" style="max-width:460px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px" value="' + esc(settings.rulePhotoDate || "") + '" placeholder="例如：2018.01.19 / 2018-01-19">' +
        "</div>" +
        '<div class="setting-row"><div class="label"><strong>编号</strong><span>No.0903 中的编号</span></div>' +
          '<input class="input" id="rulePhotoNo" style="max-width:460px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px" value="' + esc(settings.rulePhotoNo || "") + '" placeholder="例如：No.0903">' +
        "</div>" +
        '<div class="setting-row"><div class="label"><strong>人物分隔符</strong><span>同时出现多位出镜人物时的分隔方式</span></div>' +
          '<input class="input" id="rulePhotoSplit" style="max-width:460px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px" value="' + esc(settings.rulePhotoSplit || "") + '" placeholder="例如：&">' +
        "</div>" +
        '<div class="setting-row"><div class="label"><strong>尾部标签</strong><span>从人物名中剔除的套图 / 画质标签</span></div>' +
          '<input class="input" id="rulePhotoTags" style="max-width:460px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px" value="' + esc(settings.rulePhotoTags || "") + '" placeholder="例如：[68P-113MB] / [2V]">' +
        "</div>" +
      "</div>" +
      '<div class="panel"><div class="panel-head"><h3>网络代理</h3>' +
        '<span class="panel-hint">用于访问网络漫画源；支持 HTTP / HTTPS / SOCKS5 / VMESS。默认关闭。单源可在「网络源设置」里单独覆盖。</span></div>' +
        '<div class="setting-row"><div class="label"><strong>启用代理</strong><span>开启后所有网络源请求走此代理（未单独配置的源）</span></div>' +
          '<button class="switch ' + (proxyCfg.enabled ? "on" : "") + '" id="proxyEnabled"></button></div>' +
        '<div class="setting-row"><div class="label"><strong>协议</strong><span>代理协议类型</span></div>' +
          '<select class="input" id="proxyProtocol" style="max-width:180px">' +
            ['http','https','socks5','vmess'].map(function(p){ return '<option value="'+p+'"'+(proxyCfg.protocol===p?' selected':'')+'>'+p.toUpperCase()+'</option>'; }).join("") +
          '</select></div>' +
        '<div class="setting-row proxy-fields"><div class="label"><strong>服务器</strong><span>代理地址（VMESS 用 vmess:// 链接，忽略地址/端口）</span></div>' +
          '<input class="input" id="proxyHost" style="max-width:220px" value="' + esc(proxyCfg.host || "") + '" placeholder="127.0.0.1">' +
          '<input class="input" id="proxyPort" style="max-width:90px" type="number" value="' + (proxyCfg.port || "") + '" placeholder="端口">' +
        "</div>" +
        '<div class="setting-row proxy-fields"><div class="label"><strong>账号 / 密码</strong><span>可选，认证信息</span></div>' +
          '<input class="input" id="proxyUsername" style="max-width:180px" value="' + esc(proxyCfg.username || "") + '" placeholder="用户名">' +
          '<input class="input" id="proxyPassword" style="max-width:180px" type="password" value="' + esc(proxyCfg.password || "") + '" placeholder="密码">' +
        "</div>" +
        '<div class="setting-row proxy-vmess"><div class="label"><strong>VMESS 链接</strong><span>vmess:// 开头的完整链接（需服务器安装 xray/v2ray 核心）</span></div>' +
          '<input class="input" id="proxyLink" style="max-width:460px" value="' + esc(proxyCfg.link || "") + '" placeholder="vmess://...">' +
        "</div>" +
        '<div class="setting-row"><div class="label"><strong>测速 / 连通性</strong><span>用当前填写的代理配置访问目标地址，测试延迟与可用性</span></div>' +
          '<div class="proxy-test-box"><button class="btn sm" id="proxyTestBtn"><svg class="icon"><use href="#i-refresh"/></svg>测速</button>' +
          '<span class="proxy-test-result" id="proxyTestResult" hidden></span></div>' +
        "</div>" +
      "</div>" +
      '<div class="panel"><div class="panel-head"><h3>缓存</h3>' +
        '<span class="panel-hint">封面、缩略图与网络图片缓存，清理后会按需重新生成。</span></div>' +
        '<div class="setting-row"><div class="label"><strong>占用空间</strong><span id="cacheDetail">正在统计…</span></div>' +
          '<div class="cache-actions"><strong id="cacheSize">--</strong>' +
            '<button class="btn sm" id="clearCacheBtn"><svg class="icon"><use href="#i-trash"/></svg>清理缓存</button>' +
          "</div>" +
        "</div>" +
      "</div>" +
      '<div class="panel"><div class="panel-head"><h3>关于</h3><span class="spacer"></span><span class="badge accent">v1.0.0</span></div>' +
        '<div class="about-card">' +
          '<div class="about-brand">' +
            '<img class="about-logo" src="/static/logo.svg" alt="">' +
            '<div><strong>漫匣 ComicBox</strong><span>自托管漫画与写真阅读器</span></div>' +
          "</div>" +
          '<p class="about-desc">把漫画、写真的目录挂到本机或容器里，扫描后自动拆成系列与章节：封面自动生成，阅读进度随时接着看，网络源上的内容也能直接下载入库。索引和封面都保存在自己的磁盘上，不经过任何外部服务。</p>' +
          '<div class="about-tags">' +
            '<span class="badge">本地优先</span>' +
            '<span class="badge">自动识别章节</span>' +
            '<span class="badge">阅读进度同步</span>' +
            '<span class="badge">网络源下载</span>' +
          "</div>" +
        "</div>" +
      "</div>";

    var draft = {
      theme: themeMode,
      readingMode: settings.readingMode === "single" ? "swipe" : settings.readingMode,
      direction: settings.direction,
      pageFit: settings.pageFit,
      doubleTapZoom: settings.doubleTapZoom !== false,
      preloadMode: settings.preloadMode === "window" ? "window" : "all"
    };

    $$("[data-seg]").forEach(function (segEl) {
      var key = segEl.getAttribute("data-seg");
      $$("button", segEl).forEach(function (btn) {
        btn.addEventListener("click", function () {
          $$("button", segEl).forEach(function (b) { b.classList.remove("active"); });
          btn.classList.add("active");
          draft[key] = btn.getAttribute("data-value");
          if (key === "theme") {
            if (window.MBTheme) window.MBTheme.set(draft.theme, { clientX: btn.getBoundingClientRect().left, clientY: btn.getBoundingClientRect().top });
            api("/api/settings", { method: "PUT", body: { theme: draft.theme } }).catch(function () {});
          } else {
            // 阅读偏好即时保存，保证设置页与阅读器双向同步
            var body = {};
            body[key] = draft[key];
            api("/api/settings", { method: "PUT", body: body }).then(function () {
              if (!state.boot) return;
              state.boot.settings = state.boot.settings || {};
              state.boot.settings[key] = draft[key];
            }).catch(function () {});
          }
        });
      });
    });

    var scanSwitch = $("#scanOnStart");
    scanSwitch.addEventListener("click", function () { scanSwitch.classList.toggle("on"); });

    /* 缓存占用与清理 */
    function paintCache(info) {
      var sizeEl = $("#cacheSize");
      var detailEl = $("#cacheDetail");
      if (!sizeEl || !detailEl) return;
      sizeEl.textContent = fmtBytes(info.total || 0);
      detailEl.innerHTML = (info.parts || []).map(function (p) {
        return p.label + " " + fmtBytes(p.bytes);
      }).join('<span class="sep"></span>') || "暂无缓存";
    }
    function loadCacheInfo() {
      api("/api/cache").then(paintCache).catch(function () {
        var sizeEl = $("#cacheSize");
        var detailEl = $("#cacheDetail");
        if (sizeEl) sizeEl.textContent = "--";
        if (detailEl) detailEl.textContent = "统计失败";
      });
    }
    loadCacheInfo();
    var clearBtn = $("#clearCacheBtn");
    if (clearBtn) {
      clearBtn.addEventListener("click", async function () {
        clearBtn.disabled = true;
        try {
          var info = await api("/api/cache/clear", { method: "POST" });
          paintCache(info);
          toast("缓存已清理");
        } catch (err) {
          toast(err.message || "清理失败", "error");
        } finally {
          clearBtn.disabled = false;
        }
      });
    }

    var tapSwitch = $("#doubleTapZoom");
    tapSwitch.addEventListener("click", function () {
      tapSwitch.classList.toggle("on");
      draft.doubleTapZoom = tapSwitch.classList.contains("on");
      api("/api/settings", { method: "PUT", body: { doubleTapZoom: draft.doubleTapZoom } }).then(function () {
        if (!state.boot) return;
        state.boot.settings = state.boot.settings || {};
        state.boot.settings.doubleTapZoom = draft.doubleTapZoom;
      }).catch(function () {});
    });

    /* 首页区块显示开关：即时保存 */
    $$("[data-home]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        btn.classList.toggle("on");
        var key = btn.getAttribute("data-home");
        var val = btn.classList.contains("on");
        var body = {};
        body[key] = val;
        api("/api/settings", { method: "PUT", body: body }).then(function () {
          if (!state.boot) return;
          state.boot.settings = state.boot.settings || {};
          state.boot.settings[key] = val;
        }).catch(function () {});
      });
    });


    /* 语言：切换后写本地与服务端，然后整页重载以重新渲染全部文案 */
    var langSelect = $("#langSelect");
    if (langSelect && window.MBLang) {
      langSelect.addEventListener("change", function () {
        var code = langSelect.value;
        try { localStorage.setItem("comicbox.locale", code); } catch (e) { /* 隐私模式 */ }
        api("/api/settings", { method: "PUT", body: { locale: code } })
          .then(function (res) {
            /* 后端把语言包复制到 data/language/<code>.json，重载后提示一次路径 */
            if (res && res._localeExport && res._localeExport.exported) {
              try { localStorage.setItem("mb.lang.exported", code); } catch (e) { /* 隐私模式 */ }
            }
          })
          .catch(function () {})
          .finally(function () { location.reload(); });
      });
    }


    $("#saveSettings").addEventListener("click", async function () {
      var btn = this;
      if (btn.classList.contains("busy")) return;
      btn.classList.add("busy");
      var label = btn.textContent;
      btn.textContent = "保存中…";
      try {
        await api("/api/settings", {
          method: "PUT",
          body: {
            theme: draft.theme,
            readingMode: draft.readingMode,
            direction: draft.direction,
            pageFit: draft.pageFit,
            doubleTapZoom: draft.doubleTapZoom,
            preloadMode: draft.preloadMode,
            scanOnStart: scanSwitch.classList.contains("on"),
            excludeDirs: $("#excludeDirs").value.split(",").map(function (s) { return s.trim(); }).filter(Boolean),
            ruleChapterFolders: $("#ruleChapterFolders").value.trim(),
            ruleVolumeFolders: $("#ruleVolumeFolders").value.trim(),
            ruleCoverNames: $("#ruleCoverNames").value.trim(),
            rulePhotoStudio: $("#rulePhotoStudio").value.trim(),
            rulePhotoDate: $("#rulePhotoDate").value.trim(),
            rulePhotoNo: $("#rulePhotoNo").value.trim(),
            rulePhotoSplit: $("#rulePhotoSplit").value.trim(),
            rulePhotoTags: $("#rulePhotoTags").value.trim(),
            proxy: Object.assign(
              { enabled: $("#proxyEnabled").classList.contains("on") },
              readProxyForm()
            )
          }
        });
        toast("设置已保存，重新扫描书库后识别规则生效");
      } catch (err) {
        toast("保存失败：" + (err && err.message ? err.message : err), "error");
      } finally {
        btn.classList.remove("busy");
        btn.textContent = label;
      }
    });

    /* 读取全局代理表单（测速与保存共用） */
    function readProxyForm() {
      return {
        protocol: $("#proxyProtocol").value,
        host: $("#proxyHost").value.trim(),
        port: parseInt($("#proxyPort").value, 10) || 0,
        username: $("#proxyUsername").value.trim(),
        password: $("#proxyPassword").value.trim(),
        link: $("#proxyLink").value.trim()
      };
    }

    /* 代理面板：协议切换时切换显示字段 */
    var proxyEnabledEl = $("#proxyEnabled");
    if (proxyEnabledEl) proxyEnabledEl.addEventListener("click", function () { proxyEnabledEl.classList.toggle("on"); });
    function syncProxyFields() {
      var proto = $("#proxyProtocol").value;
      var isVmess = proto === "vmess";
      $$(".proxy-fields").forEach(function (el) { el.style.display = isVmess ? "none" : ""; });
      $$(".proxy-vmess").forEach(function (el) { el.style.display = isVmess ? "" : "none"; });
    }
    var proxyProtoEl = $("#proxyProtocol");
    if (proxyProtoEl) {
      proxyProtoEl.addEventListener("change", syncProxyFields);
      syncProxyFields();
    }

    /* 全局代理测速 */
    var proxyTestBtn = $("#proxyTestBtn");
    if (proxyTestBtn) {
      proxyTestBtn.addEventListener("click", async function () {
        var cfg = readProxyForm();
        if (cfg.protocol !== "vmess" && (!cfg.host || !cfg.port)) {
          toast("请先填写服务器地址和端口", "error");
          return;
        }
        if (cfg.protocol === "vmess" && !cfg.link) {
          toast("请先填写 VMESS 链接", "error");
          return;
        }
        var box = $("#proxyTestResult");
        var btn = this;
        btn.classList.add("busy");
        btn.disabled = true;
        if (box) { box.hidden = false; box.className = "proxy-test-result"; box.textContent = "正在测试…"; }
        try {
          var res = await api("/api/network/proxy/test", { method: "POST", body: cfg });
          if (box) {
            box.hidden = false;
            if (!res.ok) {
              box.className = "proxy-test-result bad";
              box.textContent = "连接失败：" + (res.error || "未知错误");
            } else {
              box.className = "proxy-test-result " + (res.ms >= 800 ? "warn" : "good");
              box.textContent = "连通正常，延迟 " + res.ms + "ms" + (res.ms >= 800 ? "（较慢）" : "");
            }
          }
        } catch (err) {
          if (box) { box.hidden = false; box.className = "proxy-test-result bad"; box.textContent = "测速失败：" + err.message; }
        } finally {
          btn.classList.remove("busy");
          btn.disabled = false;
        }
      });
    }
  }

  /* ------------------------------------------------------- 网络源设置 ---- */

  async function renderNetworkSettings(view) {
    view.innerHTML =
      '<a class="back-link net-back-fixed" href="#/network"><svg class="icon"><use href="#i-left"/></svg>返回网络源</a>' +
      '<div class="page-head"><div><h1>网络源设置</h1><p class="sub">拖动站点卡片调整顺序；把源拖进「需要代理」框会自动开启代理，并统一使用模块代理设置</p></div></div>' +
      '<div class="panel net-group" data-group="direct"><div class="panel-head"><h3>不需要代理</h3>' +
        '<span class="panel-hint">拖到这里的源会关闭代理；组内顺序即网络漫画中的显示顺序。</span></div>' +
        '<div class="net-rule-grid" id="netRuleListDirect" data-group="direct">' +
          new Array(6).join('<div class="skeleton skeleton-card"></div>') +
        '</div>' +
      '</div>' +
      '<div class="panel net-group net-group-proxy" data-group="proxy"><div class="panel-head"><h3>需要代理</h3>' +
        '<button type="button" class="btn sm" id="netGroupProxy" title="为整个需要代理模块设置代理">代理设置</button>' +
        '<span class="panel-hint">把源拖进这个框会自动开代理；本模块统一使用「代理设置」。</span></div>' +
        '<div class="net-rule-grid" id="netRuleListProxy" data-group="proxy">' +
          new Array(3).join('<div class="skeleton skeleton-card"></div>') +
        '</div>' +
      "</div>";

    /* ---- 自定义源网格（编辑 / 启停 / 健康点 / 分组排序）---- */
    var netRules = [];
    var netHealth = {};
    var dragRuleId = "";
    var touchDragState = null;
    var DEFAULT_PROXY_IDS = ["8comic", "dumanwu", "jmcomic", "hitomi", "komiic",
      "mojoin", "webtoons", "wnacg"];
    var storedGroups = (state.boot && state.boot.settings && state.boot.settings.networkGroups) || {};
    var netGroups = {
      direct: Array.isArray(storedGroups.direct) ? storedGroups.direct.slice() : [],
      proxy: Array.isArray(storedGroups.proxy) ? storedGroups.proxy.slice() : DEFAULT_PROXY_IDS.slice()
    };
    var groupProxyBtn = $("#netGroupProxy");
    if (groupProxyBtn) {
      groupProxyBtn.addEventListener("click", function () {
        openSourceProxyEditor(null, true);
      });
    }

    /* 图标以规则 JSON 的 meta.logo 为准；仅当它是旧站点的 /favicon.ico
       而 baseUrl 已切换到其它站点时，才改用新站点的 favicon。 */
    function staleFavicon(logo, base) {
      if (!logo || !base || !/\/favicon\.ico(\?.*)?$/i.test(logo)) return false;
      try {
        return new URL(logo).host.toLowerCase() !== new URL(base).host.toLowerCase();
      } catch (e) {
        return false;
      }
    }

    function ruleLogo(rule) {
      var meta = (rule && rule.meta) || {};
      var logo = meta.logo;
      if (staleFavicon(logo, rule && rule.baseUrl)) logo = "";
      if (!logo && rule && rule.baseUrl) logo = String(rule.baseUrl).replace(/\/+$/, "") + "/favicon.ico";
      return logo ? netLogoUrl({ id: rule.id, logo: logo }) : "";
    }

    function ruleLogoHtml(rule, big) {
      var meta = (rule && rule.meta) || {};
      var logo = ruleLogo(rule);
      return '<span class="net-logo-ring' + (meta.official ? " official" : "") + (big ? " big" : "") + '">' +
        '<span class="net-logo-fallback">' + esc((rule.name || rule.id || "?").charAt(0)) + "</span>" +
        (logo ? '<img class="net-logo" src="' + esc(logo) + '" alt="" onerror="this.style.display=\'none\'">' : "") +
        "</span>";
    }

    /* 状态点信息：优先看启停，再看健康检测结果；点按即可查看（移动端无 hover） */
    function healthInfo(rule) {
      if (rule.enabled === false) return { cls: "off", text: "已停用" };
      var h = netHealth[rule.id];
      if (!h) return { cls: "", text: "正在检测连通性…" };
      var baseNow = String(rule.baseUrl || "").replace(/\/+$/, "");
      var siteNow = String(h.site || "").replace(/\/+$/, "");
      /* 主站故障时后端会自动切到镜像，这里把实际使用的站点提示出来 */
      var alt = h.ok && siteNow && baseNow && siteNow !== baseNow
        ? "，已切换镜像 " + siteNow.replace(/^https?:\/\//, "")
        : "";
      if (!h.ok) return { cls: "bad", text: "连接失败：" + (h.error || "未知错误") };
      var slow = h.ms >= 800;
      return { cls: slow ? "warn" : "good", text: "延迟 " + h.ms + "ms（" + (slow ? "较慢" : "连通良好") + alt + "）" };
    }

    function healthDot(rule) {
      var info = healthInfo(rule);
      return '<button type="button" class="net-dot ' + info.cls + '" data-health="' + esc(rule.id) +
        '" aria-label="' + esc(info.text) + '" title="' + esc(info.text) + '"></button>';
    }

    /* 健康检测就绪后，只原地更新状态点 class / 提示，不重绘整张卡片，
       避免覆盖用户正在拖拽的临时排序或闪烁 */
    function refreshHealthDots() {
      $$(".net-rule-card .net-dot").forEach(function (dot) {
        var id = dot.getAttribute("data-health");
        var rule = ruleById(id);
        if (!rule) return;
        var info = healthInfo(rule);
        dot.className = "net-dot " + info.cls;
        dot.setAttribute("aria-label", info.text);
        dot.setAttribute("title", info.text);
      });
      /* 镜像切换提示：健康检测后 baseUrl 行可能从主站变成镜像地址，原地更新 */
      $$(".net-rule-card").forEach(function (card) {
        var id = card.getAttribute("data-rule");
        var rule = ruleById(id);
        if (!rule) return;
        var h = netHealth[id] || {};
        var baseNow = String(rule.baseUrl || "").replace(/\/+$/, "");
        var siteNow = String(h.site || "").replace(/\/+$/, "");
        var switched = h.ok && siteNow && baseNow && siteNow !== baseNow;
        var urlEl = card.querySelector(".net-rule-url");
        if (!urlEl) return;
        var displayUrl = switched ? siteNow : String(rule.baseUrl || "");
        var tag = urlEl.querySelector(".net-mirror-tag");
        if (switched && !tag) {
          var em = document.createElement("em");
          em.className = "net-mirror-tag";
          em.textContent = "镜像";
          urlEl.appendChild(em);
        }
        if (urlEl.childNodes.length && urlEl.childNodes[0].nodeType === 3) {
          urlEl.replaceChild(document.createTextNode(displayUrl), urlEl.childNodes[0]);
        }
        urlEl.setAttribute("title", switched ? "主站故障，实际使用 " + siteNow : displayUrl);
      });
    }

    function ruleById(id) {
      return netRules.filter(function (r) { return r.id === id; })[0];
    }

    function normalizeGroups() {
      var seen = {};
      ["direct", "proxy"].forEach(function (group) {
        netGroups[group] = (netGroups[group] || []).filter(function (id) {
          if (seen[id] || !ruleById(id)) return false;
          seen[id] = true;
          return true;
        });
      });
      netRules.forEach(function (rule) {
        if (!seen[rule.id]) {
          seen[rule.id] = true;
          netGroups.direct.push(rule.id);
        }
      });
    }

    function placeInGroup(id, group, index) {
      ["direct", "proxy"].forEach(function (g) {
        netGroups[g] = netGroups[g].filter(function (item) { return item !== id; });
      });
      var list = netGroups[group] || (netGroups[group] = []);
      var at = typeof index === "number" ? Math.max(0, Math.min(index, list.length)) : list.length;
      list.splice(at, 0, id);
    }

    async function persistGroups(silent) {
      var payload = { direct: netGroups.direct.slice(), proxy: netGroups.proxy.slice() };
      if (state.boot) {
        state.boot.settings = state.boot.settings || {};
        state.boot.settings.networkGroups = payload;
      }
      try {
        await api("/api/settings", { method: "PUT", body: { networkGroups: payload }, timeout: 20000 });
        if (state.network) {
          state.network.cache = {};
          api("/api/network/sources").then(function (data) {
            state.network.sources = data.items || [];
          }).catch(function () {});
        }
        if (!silent) toast("源顺序已保存");
        return true;
      } catch (err) {
        toast("保存源顺序失败：" + (err && err.message ? err.message : err), "error");
        return false;
      }
    }

    async function saveProxyEntries(silent) {
      if (state.boot) {
        state.boot.settings = state.boot.settings || {};
        state.boot.settings.sourceProxy = sourceProxy;
      }
      try {
        await api("/api/settings", { method: "PUT", body: { sourceProxy: sourceProxy }, timeout: 20000 });
        if (!silent) toast("代理设置已保存");
        return true;
      } catch (err) {
        toast("代理设置保存失败：" + (err && err.message ? err.message : err), "error");
        return false;
      }
    }

    function enableProxyFor(id) {
      sourceProxy = sourceProxy || {};
      var entry = sourceProxy[id] || defaultProxy();
      entry.enabled = true;
      if (!entry.host || !entry.port) {
        // 优先复用「需要代理」模块已有的统一代理配置，其次才回退到全局代理
        var peerEntry = null;
        (netGroups.proxy || []).some(function (pid) {
          if (pid === id) return false;
          var e = sourceProxy[pid];
          if (e && e.host && e.port) { peerEntry = e; return true; }
          return false;
        });
        var globalProxy = (state.boot && state.boot.settings && state.boot.settings.proxy) || {};
        var sourceCfg = peerEntry || (globalProxy.host && globalProxy.port ? globalProxy : null);
        if (sourceCfg) {
          entry.protocol = sourceCfg.protocol || entry.protocol;
          entry.host = sourceCfg.host;
          entry.port = sourceCfg.port;
          entry.username = sourceCfg.username || "";
          entry.password = sourceCfg.password || "";
          entry.link = sourceCfg.link || "";
        }
      }
      sourceProxy[id] = entry;
      saveProxyEntries(true);
      if (entry.protocol !== "vmess" && (!entry.host || !entry.port)) {
        toast("已移入「需要代理」，请先设置模块代理", "error");
        setTimeout(function () { openSourceProxyEditor(null, true); }, 200);
      }
    }

    function disableProxyFor(id) {
      sourceProxy = sourceProxy || {};
      var entry = sourceProxy[id] || defaultProxy();
      entry.enabled = false;
      sourceProxy[id] = entry;
      saveProxyEntries(true);
    }

    function moveRuleToGroup(id, group, index, silent) {
      placeInGroup(id, group, index);
      if (group === "proxy") enableProxyFor(id); else disableProxyFor(id);
      renderNetRuleList();
      persistGroups(silent !== false);
    }

    function ensureProxyGroupEnabled() {
      sourceProxy = sourceProxy || {};
      var changed = false;
      netGroups.proxy.forEach(function (id) {
        var entry = sourceProxy[id] || defaultProxy();
        if (!entry.enabled) {
          entry.enabled = true;
          changed = true;
        }
        sourceProxy[id] = entry;
      });
      if (changed) saveProxyEntries(true);
    }

    function bindDropZone(wrap, group) {
      if (wrap.__dropBound) return;
      wrap.__dropBound = true;
      wrap.addEventListener("dragover", function (ev) {
        ev.preventDefault();
        if (ev.dataTransfer) ev.dataTransfer.dropEffect = "move";
        wrap.classList.add("drag-over");
      });
      wrap.addEventListener("dragleave", function (ev) {
        if (!wrap.contains(ev.relatedTarget)) wrap.classList.remove("drag-over");
      });
      wrap.addEventListener("drop", function (ev) {
        ev.preventDefault();
        wrap.classList.remove("drag-over");
        var id = dragRuleId || (ev.dataTransfer && ev.dataTransfer.getData("text/plain"));
        if (!id || !ruleById(id)) return;
        var cards = Array.prototype.slice.call(wrap.querySelectorAll(".net-rule-card"))
          .filter(function (card) { return card.getAttribute("data-rule") !== id; });
        var target = ev.target && ev.target.closest ? ev.target.closest(".net-rule-card") : null;
        var index = cards.length;
        if (target && target.getAttribute("data-rule") !== id) {
          index = cards.indexOf(target);
          if (index < 0) index = cards.length;
          else {
            var rect = target.getBoundingClientRect();
            if (ev.clientY > rect.top + rect.height / 2) index += 1;
          }
        }
        moveRuleToGroup(id, group, index, true);
      });
    }

    function bindTouchDrag(card) {
      card.addEventListener("pointerdown", function (ev) {
        if (ev.pointerType === "mouse" || (ev.button != null && ev.button !== 0)) return;
        if (ev.target && ev.target.closest && ev.target.closest("button,a,input,select,textarea")) return;
        var id = card.getAttribute("data-rule") || "";
        if (!id) return;
        var startX = ev.clientX, startY = ev.clientY;
        var pointerId = ev.pointerId;
        var timer = 0, active = false, ghost = null, moved = false;
        var lastGrid = null, lastX = 0, lastY = 0, scrollFrame = 0;

        function setDropGrid(grid) {
          $$(".net-rule-grid.drag-over").forEach(function (el) { el.classList.remove("drag-over"); });
          lastGrid = grid || null;
          if (lastGrid) lastGrid.classList.add("drag-over");
        }
        function moveGhost(x, y) {
          if (!ghost) return;
          ghost.style.left = (x - card.offsetWidth / 2) + "px";
          ghost.style.top = (y - 28) + "px";
        }
        function gridAt(x, y) {
          var node = document.elementFromPoint(x, y);
          return node && node.closest ? node.closest(".net-rule-grid") : null;
        }
        function blockScroll(e) {
          if (active) e.preventDefault();
        }
        function cleanup() {
          clearTimeout(timer);
          active = false;
          dragRuleId = "";
          if (scrollFrame) { cancelAnimationFrame(scrollFrame); scrollFrame = 0; }
          card.classList.remove("dragging");
          card.style.touchAction = "";
          if (ghost && ghost.parentNode) ghost.parentNode.removeChild(ghost);
          ghost = null;
          lastGrid = null;
          touchDragState = null;
          document.body.classList.remove("net-touch-dragging");
          setDropGrid(null);
          document.removeEventListener("touchmove", blockScroll);
          card.removeEventListener("pointermove", onMove);
          card.removeEventListener("pointerup", onUp);
          card.removeEventListener("pointercancel", cleanup);
        }
        function autoScroll() {
          if (!active) return;
          var edge = 72;
          var speed = 0;
          if (lastY < edge) speed = -Math.max(4, (edge - lastY) / 3);
          else if (lastY > window.innerHeight - edge) speed = Math.max(4, (lastY - (window.innerHeight - edge)) / 3);
          if (speed) {
            window.scrollBy(0, speed);
            var grid = gridAt(lastX, lastY);
            if (grid !== lastGrid) setDropGrid(grid);
          }
          scrollFrame = requestAnimationFrame(autoScroll);
        }

        function begin() {
          active = true;
          dragRuleId = id;
          touchDragState = { id: id, grid: null };
          var rect0 = card.getBoundingClientRect();
          lastX = rect0.left + rect0.width / 2;
          lastY = rect0.top + 40;
          card.classList.add("dragging");
          card.style.touchAction = "none";
          var rect = card.getBoundingClientRect();
          ghost = card.cloneNode(true);
          ghost.className = card.className.replace(/\bdragging\b/g, "") + " net-touch-ghost";
          ghost.removeAttribute("draggable");
          ghost.style.width = rect.width + "px";
          ghost.style.height = rect.height + "px";
          ghost.style.left = rect.left + "px";
          ghost.style.top = rect.top + "px";
          document.body.appendChild(ghost);
          document.body.classList.add("net-touch-dragging");
          document.addEventListener("touchmove", blockScroll, { passive: false });
          scrollFrame = requestAnimationFrame(autoScroll);
          if (navigator.vibrate) { try { navigator.vibrate(8); } catch (e) {} }
        }
        function onMove(e) {
          if (!active) {
            if (Math.hypot(e.clientX - startX, e.clientY - startY) > 10) cleanup();
            return;
          }
          e.preventDefault();
          moved = true;
          lastX = e.clientX;
          lastY = e.clientY;
          moveGhost(e.clientX, e.clientY);
          var grid = gridAt(e.clientX, e.clientY);
          if (grid !== lastGrid) setDropGrid(grid);
        }
        function onUp(e) {
          if (!active) { cleanup(); return; }
          if (!moved) { cleanup(); return; }
          var grid = gridAt(e.clientX, e.clientY) || lastGrid;
          if (grid) {
            var group = grid.getAttribute("data-group") || "direct";
            var cards = Array.prototype.slice.call(grid.querySelectorAll(".net-rule-card"))
              .filter(function (item) { return item.getAttribute("data-rule") !== id; });
            var target = document.elementFromPoint(e.clientX, e.clientY);
            target = target && target.closest ? target.closest(".net-rule-card") : null;
            if (target && target.getAttribute("data-rule") === id) target = null;
            var index = cards.length;
            if (target) {
              index = cards.indexOf(target);
              if (index < 0) index = cards.length;
              else {
                var rect = target.getBoundingClientRect();
                if (e.clientY > rect.top + rect.height / 2) index += 1;
              }
            }
            cleanup();
            moveRuleToGroup(id, group, index, true);
            return;
          }
          cleanup();
        }

        timer = setTimeout(begin, 260);
        try { card.setPointerCapture(pointerId); } catch (e) {}
        card.addEventListener("pointermove", onMove);
        card.addEventListener("pointerup", onUp);
        card.addEventListener("pointercancel", cleanup);
      });
    }

    function bindRuleCardActions(wrap) {
      $$("[data-visit]", wrap).forEach(function (btn) {
        btn.addEventListener("click", function () {
          var id = btn.getAttribute("data-visit");
          var rule = ruleById(id);
          if (!rule || !rule.baseUrl) { toast("该源没有配置网站地址", "error"); return; }
          window.open(rule.baseUrl, "_blank", "noopener");
        });
      });
      $$("[data-edit]", wrap).forEach(function (btn) {
        btn.addEventListener("click", function () {
          var rule = ruleById(btn.getAttribute("data-edit"));
          if (rule) openRuleEditor(rule);
        });
      });
      $$("[data-login]", wrap).forEach(function (btn) {
        btn.addEventListener("click", function () {
          var rule = ruleById(btn.getAttribute("data-login"));
          if (rule) openSourceAccountEditor(rule);
        });
      });
      $$("[data-toggle]", wrap).forEach(function (btn) {
        btn.addEventListener("click", async function () {
          var id = btn.getAttribute("data-toggle");
          netRules.forEach(function (r) {
            if (r.id === id) r.enabled = r.enabled === false;
          });
          if (await persistNetRules()) {
            renderNetRuleList();
            loadNetHealth();
          }
        });
      });
      $$("[data-health]", wrap).forEach(function (btn) {
        btn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          var rule = ruleById(btn.getAttribute("data-health"));
          if (!rule) return;
          var info = healthInfo(rule);
          toast(rule.name ? rule.name + "：" + info.text : info.text, info.cls === "bad" ? "error" : undefined);
          if (!info.cls) loadNetHealth();
        });
      });
      $$(".net-rule-card", wrap).forEach(function (card) {
        bindTouchDrag(card);
        card.addEventListener("dragstart", function (ev) {
          dragRuleId = card.getAttribute("data-rule") || "";
          card.classList.add("dragging");
          if (ev.dataTransfer) {
            ev.dataTransfer.effectAllowed = "move";
            ev.dataTransfer.setData("text/plain", dragRuleId);
          }
        });
        card.addEventListener("dragend", function () {
          dragRuleId = "";
          card.classList.remove("dragging");
          $$(".net-rule-grid.drag-over").forEach(function (el) { el.classList.remove("drag-over"); });
        });
      });
    }

    function ruleCardHtml(rule) {
      var meta = rule.meta || {};
      var off = rule.enabled === false;
      var h = netHealth[rule.id] || {};
      var baseNow = String(rule.baseUrl || "").replace(/\/+$/, "");
      var siteNow = String(h.site || "").replace(/\/+$/, "");
      var switched = h.ok && siteNow && baseNow && siteNow !== baseNow;
      var displayUrl = switched ? siteNow : String(rule.baseUrl || "");
      var urlTitle = switched ? "主站故障，实际使用 " + siteNow : displayUrl;
      var group = netGroups.proxy.indexOf(rule.id) >= 0 ? "proxy" : "direct";
      return '<div class="net-rule-card' + (off ? " off" : "") + '" data-rule="' + esc(rule.id) +
        '" data-group="' + group + '" draggable="true">' +
        '<div class="net-rule-top">' +
          '<span class="net-drag-handle" title="拖动调整顺序" aria-hidden="true">⋮⋮</span>' +
          ruleLogoHtml(rule, true) +
          '<div class="net-rule-info"><strong>' + esc(rule.name || rule.id) +
            (meta.official ? '<span class="badge accent">官方</span>' : "") +
            (rule.version ? '<span class="badge">v' + esc(rule.version) + "</span>" : "") +
            "</strong>" +
            '<span class="net-rule-url" title="' + esc(urlTitle) + '">' + esc(displayUrl) +
            (switched ? '<em class="net-mirror-tag">镜像</em>' : "") +
            "</span></div>" +
          healthDot(rule) +
        "</div>" +
        '<div class="net-rule-actions">' +
          '<button type="button" class="btn sm" data-visit="' + esc(rule.id) + '">访问</button>' +
          '<button type="button" class="btn sm" data-edit="' + esc(rule.id) + '">编辑</button>' +
          (rule.login ? '<button type="button" class="btn sm" data-login="' + esc(rule.id) + '">登录</button>' : "") +
          '<button type="button" class="btn sm" data-toggle="' + esc(rule.id) + '">' + (off ? "启用" : "停用") + "</button>" +
        "</div>" +
      "</div>";
    }

    function renderGroup(wrap, group) {
      if (!wrap) return;
      var html = (netGroups[group] || []).map(function (id) {
        var rule = ruleById(id);
        return rule ? ruleCardHtml(rule) : "";
      }).join("");
      wrap.innerHTML = html || '<div class="net-rule-empty">' + (group === "proxy" ? "把需要代理的源拖到这里" : "把不需要代理的源拖到这里") + "</div>";
      bindRuleCardActions(wrap);
      bindDropZone(wrap, group);
    }

    function renderNetRuleList() {
      renderGroup($("#netRuleListDirect"), "direct");
      renderGroup($("#netRuleListProxy"), "proxy");
    }

    async function persistNetRules() {
      try {
        await api("/api/settings", { method: "PUT", body: { networkRules: netRules } });
        if (state.boot) {
          state.boot.settings = state.boot.settings || {};
          state.boot.settings.networkRules = netRules.slice();
        }
        if (state.network) state.network.cache = {};
        /* 启停 / 新增源后立即刷新顶部搜索范围，保证筛选里能看到新启用的源 */
        updateSearchScope();
        toast("网络源已保存");
        return true;
      } catch (err) {
        toast(err.message, "error");
        return false;
      }
    }

    async function loadNetHealth() {
      try {
        var data = await api("/api/network/health");
        netHealth = {};
        (data.items || []).forEach(function (item) { netHealth[item.id] = item; });
      } catch (err) {
        netHealth = {};
      }
      /* 同步到模块级缓存，供网络源页漫画卡片显示状态点 */
      netHealthCache = netHealth;
      refreshHealthDots();
    }

    function openRuleEditor(rule) {
      var sites = (Array.isArray(rule.sites) ? rule.sites : [])
        .map(function (s) { return String(s || "").trim(); })
        .filter(Boolean);
      if (rule.baseUrl && sites.indexOf(rule.baseUrl) < 0) sites.unshift(rule.baseUrl);
      if (!sites.length) sites.push("");

      function siteOptions(current) {
        var list = sites.slice();
        if (current && list.indexOf(current) < 0) list.unshift(current);
        return list.map(function (s) {
          return '<option value="' + esc(s) + '"' + (s === current ? " selected" : "") + ">" + esc(s) + "</option>";
        }).join("");
      }

      var meta = rule.meta && typeof rule.meta === "object" ? rule.meta : {};

      openModal(
        '<div class="modal-head"><h3>编辑规则源</h3>' +
          '<p class="modal-sub">常用参数可直接填写，修改会同步到下方 JSON；切换网站时 baseUrl、站点列表与 favicon 图标自动跟随。</p></div>' +
        '<div class="modal-scroll">' +
          '<div class="rule-form">' +
            '<div class="rule-grid">' +
              '<div class="field"><label>名称</label>' +
                '<input class="input" id="rfName" value="' + esc(rule.name || "") + '" placeholder="例如：包子漫画"></div>' +
              '<div class="field"><label>来源 ID</label>' +
                '<input class="input" id="rfId" value="' + esc(rule.id || "") + '" spellcheck="false" placeholder="英文 / 数字"></div>' +
            "</div>" +
            '<div class="rule-grid">' +
              '<div class="field"><label>版本</label>' +
                '<input class="input" id="rfVersion" value="' + esc(rule.version == null ? "" : rule.version) + '" placeholder="1.0.0"></div>' +
              '<div class="field"><label>状态</label><div class="rule-checks">' +
                '<label class="rule-check"><input type="checkbox" id="rfEnabled"' + (rule.enabled === false ? "" : " checked") + '><span>启用</span></label>' +
                '<label class="rule-check"><input type="checkbox" id="rfOfficial"' + (meta.official ? " checked" : "") + '><span>官方源</span></label>' +
              "</div></div>" +
            "</div>" +
            '<div class="field"><label>网站地址</label><div class="rule-site-row">' +
              '<select class="select" id="ruleSitePick">' + siteOptions(rule.baseUrl || sites[0]) + "</select>" +
              '<input class="input" id="ruleSite" type="url" spellcheck="false" placeholder="https://example.com" value="' +
                esc(rule.baseUrl || sites[0] || "") + '"></div></div>' +
            '<div class="field"><label>站点列表 <em class="hint">每行一个，用于「切换网站」下拉</em></label>' +
              '<textarea class="input rule-lines" id="rfSites" rows="2" spellcheck="false">' +
                esc(sites.filter(Boolean).join("\n")) + "</textarea></div>" +
            '<div class="field"><label>图标 <em class="hint">留空则用当前站点 /favicon.ico</em></label>' +
              '<div class="rule-logo-row">' +
                '<span class="rule-logo-preview"><img id="rfLogoImg" alt="" onerror="this.style.display=\'none\'"></span>' +
                '<input class="input" id="rfLogo" spellcheck="false" placeholder="https://站点/static/icon.png" value="' +
                  esc(meta.logo || "") + '"></div></div>' +
          "</div>" +
          '<details class="rule-json-wrap"><summary>完整 JSON（可手动编辑）</summary>' +
            '<textarea class="input rule-json" id="ruleJson" spellcheck="false">' +
              esc(JSON.stringify(rule, null, 2)) + "</textarea></details>" +
        "</div>" +
        '<div class="modal-actions"><button class="btn" data-close="1">取消</button>' +
          '<button class="btn primary" id="ruleSave">确定保存</button></div>',
        "wide inner"
      );

      var syncing = false;

      function normSite(value) { return String(value || "").trim().replace(/\/+$/, ""); }

      function readJson() {
        try {
          var parsed = JSON.parse($("#ruleJson").value);
          return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
        } catch (err) {
          return null;
        }
      }

      /* 图标：留空用站点 favicon；旧站点 favicon 自动换成当前站点 */
      function logoFor(site, logo) {
        var value = String(logo || "").trim();
        if (value && /\/favicon\.ico(\?.*)?$/i.test(value) && site && staleFavicon(value, site)) value = "";
        if (!value && site) value = site + "/favicon.ico";
        return value;
      }

      function refreshLogo() {
        var img = $("#rfLogoImg");
        if (!img) return;
        var src = logoFor(normSite($("#ruleSite").value), $("#rfLogo").value);
        if (!src) {
          img.removeAttribute("src");
          img.style.display = "none";
          return;
        }
        img.style.display = "";
        img.src = src;
      }

      function rebuildSiteOptions(current) {
        var pick = $("#ruleSitePick");
        if (!pick) return;
        var list = String($("#rfSites").value || "").split(/\s*\n\s*/).map(normSite).filter(Boolean);
        if (current && list.indexOf(current) < 0) list.unshift(current);
        pick.innerHTML = list.map(function (s) {
          return '<option value="' + esc(s) + '"' + (s === current ? " selected" : "") + ">" + esc(s) + "</option>";
        }).join("");
      }

      /* 表单 → JSON */
      function applyForm() {
        if (syncing) return null;
        var parsed = readJson();
        if (!parsed) return null;
        var site = normSite($("#ruleSite").value);
        var id = String($("#rfId").value || "").trim();
        if (id) parsed.id = id;
        parsed.name = String($("#rfName").value || "").trim();
        var version = String($("#rfVersion").value || "").trim();
        if (version) {
          parsed.version = typeof parsed.version === "number" && /^\d+$/.test(version) ? Number(version) : version;
        } else {
          delete parsed.version;
        }
        parsed.enabled = $("#rfEnabled").checked;

        var list = String($("#rfSites").value || "").split(/\s*\n\s*/).map(normSite).filter(Boolean);
        if (site) {
          parsed.baseUrl = site;
          if (list.indexOf(site) < 0) list.unshift(site);
        } else if (parsed.baseUrl) {
          parsed.baseUrl = normSite(parsed.baseUrl);
          if (list.indexOf(parsed.baseUrl) < 0) list.unshift(parsed.baseUrl);
        }
        var uniq = [];
        list.forEach(function (s) { if (uniq.indexOf(s) < 0) uniq.push(s); });
        parsed.sites = uniq;

        var fields = parsed.meta && typeof parsed.meta === "object" && !Array.isArray(parsed.meta)
          ? parsed.meta
          : (parsed.meta = {});
        var logo = String($("#rfLogo").value || "").trim();
        if (logo && /\/favicon\.ico(\?.*)?$/i.test(logo) && site && staleFavicon(logo, site)) {
          logo = site + "/favicon.ico";
          $("#rfLogo").value = logo;
        }
        if (logo) fields.logo = logo; else delete fields.logo;
        if ($("#rfOfficial").checked) fields.official = true; else delete fields.official;
        if (site) fields.site = site;

        $("#ruleJson").value = JSON.stringify(parsed, null, 2);
        return parsed;
      }

      /* JSON → 表单（手动改 JSON 时同步回控件） */
      function syncFormFromJson() {
        var parsed = readJson();
        if (!parsed) return;
        syncing = true;
        $("#rfName").value = parsed.name || "";
        $("#rfId").value = parsed.id || "";
        $("#rfVersion").value = parsed.version == null ? "" : parsed.version;
        $("#rfEnabled").checked = parsed.enabled !== false;
        var fields = parsed.meta && typeof parsed.meta === "object" ? parsed.meta : {};
        $("#rfOfficial").checked = !!fields.official;
        $("#rfLogo").value = fields.logo || "";
        var base = normSite(parsed.baseUrl || "");
        $("#ruleSite").value = base;
        $("#rfSites").value = (Array.isArray(parsed.sites) ? parsed.sites : [])
          .map(normSite).filter(Boolean).join("\n");
        rebuildSiteOptions(base);
        syncing = false;
        refreshLogo();
      }

      var jsonTimer = 0;
      $("#ruleJson").addEventListener("input", function () {
        clearTimeout(jsonTimer);
        jsonTimer = setTimeout(syncFormFromJson, 350);
      });

      ["#rfName", "#rfId", "#rfVersion", "#rfSites"].forEach(function (sel) {
        $(sel).addEventListener("input", function () {
          if (sel === "#rfSites") rebuildSiteOptions(normSite($("#ruleSite").value));
          applyForm();
        });
      });
      $("#rfLogo").addEventListener("input", function () {
        applyForm();
        refreshLogo();
      });
      $("#rfEnabled").addEventListener("change", applyForm);
      $("#rfOfficial").addEventListener("change", applyForm);

      $("#ruleSitePick").addEventListener("change", function () {
        if (!this.value) return;
        $("#ruleSite").value = this.value;
        applyForm();
        refreshLogo();
      });
      $("#ruleSite").addEventListener("input", function () {
        applyForm();
        refreshLogo();
      });

      refreshLogo();

      $("#ruleSave").addEventListener("click", async function () {
        var parsed = applyForm();
        if (!parsed) {
          toast("JSON 解析失败，请检查下方 JSON", "error");
          return;
        }
        if (!/^https?:\/\//i.test(normSite(parsed.baseUrl))) {
          toast("请填写以 http:// 或 https:// 开头的网站地址", "error");
          return;
        }
        if (!parsed.id) {
          toast("规则必须包含 id", "error");
          return;
        }
        var idx = -1;
        netRules.some(function (r, i) { if (r.id === parsed.id) { idx = i; return true; } return false; });
        if (idx >= 0) netRules[idx] = parsed; else netRules.push(parsed);
        if (await persistNetRules()) {
          closeModal();
          renderNetRuleList();
          loadNetHealth();
        }
      });
    }

    /* ---- 站点账号（如 Komiic）---- */
    var siteAccounts = (state.boot && state.boot.settings && state.boot.settings.siteAccounts) || {};

    function openSourceAccountEditor(rule) {
      var cur = siteAccounts[rule.id] || {};
      openModal(
        '<div class="modal-head"><h3>账号设置<span class="sep"></span>' + esc(rule.name || rule.id) + '</h3>' +
          '<p class="modal-sub">账号仅保存在本机 data/settings.json；规则文件和代码里不包含任何登录凭据。</p></div>' +
        '<div class="modal-scroll">' +
          '<div class="field"><label>账号 / 邮箱</label>' +
            '<input class="input" id="saUsername" spellcheck="false" autocomplete="username" placeholder="邮箱或账号" value="' + esc(cur.username || "") + '"></div>' +
          '<div class="field"><label>密码</label>' +
            '<input class="input" id="saPassword" type="password" autocomplete="current-password" placeholder="密码" value="' + esc(cur.password || "") + '"></div>' +
          '<div class="proxy-test-result" id="saResult" hidden></div>' +
        "</div>" +
        '<div class="modal-actions">' +
          '<button class="btn ghost" data-close>取消</button>' +
          '<button class="btn" id="saTest">测试登录</button>' +
          '<button class="btn primary" id="saSave">保存</button>' +
        "</div>",
        "inner"
      );

      function snapshot() {
        return {
          username: ($("#saUsername") || {}).value ? $("#saUsername").value.trim() : "",
          password: ($("#saPassword") || {}).value || ""
        };
      }
      async function saveAccount(showToast) {
        var entry = snapshot();
        if (!entry.username || !entry.password) {
          toast("请填写账号和密码", "error");
          return null;
        }
        siteAccounts[rule.id] = entry;
        if (state.boot) {
          state.boot.settings = state.boot.settings || {};
          state.boot.settings.siteAccounts = siteAccounts;
        }
        try {
          await api("/api/settings", { method: "PUT", body: { siteAccounts: siteAccounts }, timeout: 20000 });
          if (showToast !== false) toast("账号已保存");
          return entry;
        } catch (err) {
          toast("账号保存失败：" + (err && err.message ? err.message : err), "error");
          return null;
        }
      }
      var saveBtn = $("#saSave");
      if (saveBtn) saveBtn.addEventListener("click", async function () {
        var ok = await saveAccount(true);
        if (ok) closeModal();
      });
      var testBtn = $("#saTest");
      if (testBtn) testBtn.addEventListener("click", async function () {
        var box = $("#saResult");
        var entry = await saveAccount(false);
        if (!entry) return;
        testBtn.classList.add("busy");
        testBtn.textContent = "登录中…";
        if (box) { box.hidden = false; box.className = "proxy-test-result"; box.innerHTML = "正在登录…"; }
        try {
          await api("/api/network/login/" + encodeURIComponent(rule.id), { method: "POST", timeout: 30000 });
          if (box) { box.className = "proxy-test-result good"; box.innerHTML = "登录成功"; }
          toast("登录成功");
        } catch (err) {
          if (box) { box.className = "proxy-test-result bad"; box.innerHTML = "登录失败：" + esc(err.message || err); }
          toast("登录失败", "error");
        } finally {
          testBtn.classList.remove("busy");
          testBtn.textContent = "测试登录";
        }
      });
    }

    /* ---- 单源独立代理 ---- */
    var sourceProxy = (state.boot && state.boot.settings && state.boot.settings.sourceProxy) || {};

    function defaultProxy() {
      return { enabled: false, protocol: "http", host: "", port: 0, username: "", password: "", link: "" };
    }

    function openSourceProxyEditor(rule, groupMode) {
      var targets = groupMode
        ? netGroups.proxy.map(function (id) { return ruleById(id); }).filter(Boolean)
        : [rule].filter(Boolean);
      if (!targets.length) {
        toast(groupMode ? "先把需要代理的源拖入模块" : "未找到源", "error");
        return;
      }
      var first = targets[0];
      var cur = (sourceProxy && sourceProxy[first.id]) || defaultProxy();
      if (groupMode) cur = Object.assign({}, cur, { enabled: true });
      var proto = cur.protocol || "http";
      var isVmess = proto === "vmess";
      var modalTitle = groupMode ? "需要代理模块" : (first.name || first.id);
      var modalSub = groupMode
        ? "以下代理会应用到「需要代理」模块内的全部 " + targets.length + " 个源。"
        : "仅对该源生效；留空开关则回退到全局代理，全局也关则直连。";
      openModal(
        '<div class="modal-head"><h3>代理设置<span class="sep"></span>' + esc(modalTitle) + '</h3>' +
          '<p class="modal-sub">' + esc(modalSub) + '</p></div>' +
        '<div class="modal-scroll">' +
          '<div class="proxy-toggle-row">' +
            '<div class="proxy-toggle-label"><strong>' + (groupMode ? "启用模块代理" : "启用独立代理") + '</strong><span>' + (groupMode ? "关闭后模块内所有源都会走全局代理或直连" : "关闭时该源使用全局代理或直连") + '</span></div>' +
            '<div class="switch' + (cur.enabled ? " on" : "") + '" id="spEnabled" role="switch" aria-checked="' + (cur.enabled ? "true" : "false") + '"></div>' +
          '</div>' +
          '<div class="field"><label>协议</label>' +
            '<select class="input" id="spProtocol">' +
              ["http", "https", "socks5", "vmess"].map(function (p) {
                return '<option value="' + p + '"' + (proto === p ? " selected" : "") + ">" + p.toUpperCase() + "</option>";
              }).join("") + "</select></div>" +
          '<div class="proxy-grid sp-fields">' +
            '<div class="field"><label>服务器地址</label>' +
              '<input class="input" id="spHost" spellcheck="false" placeholder="127.0.0.1" value="' + esc(cur.host || "") + '"></div>' +
            '<div class="field"><label>端口</label>' +
              '<input class="input" id="spPort" type="number" placeholder="1080" value="' + (cur.port || "") + '"></div>' +
          '</div>' +
          '<div class="proxy-grid sp-fields">' +
            '<div class="field"><label>用户名（可选）</label>' +
              '<input class="input" id="spUsername" spellcheck="false" placeholder="用户名" value="' + esc(cur.username || "") + '"></div>' +
            '<div class="field"><label>密码（可选）</label>' +
              '<input class="input" id="spPassword" type="password" placeholder="密码" value="' + esc(cur.password || "") + '"></div>' +
          '</div>' +
          '<div class="field sp-vmess"><label>VMESS 链接</label>' +
            '<input class="input" id="spLink" spellcheck="false" placeholder="vmess://..." value="' + esc(cur.link || "") + '"></div>' +
          '<div class="proxy-test-result" id="spTestResult" hidden></div>' +
        "</div>" +
        '<div class="modal-actions">' +
          '<button class="btn ghost" data-close>取消</button>' +
          '<button class="btn" id="spTest">测速</button>' +
          '<button class="btn primary" id="spSave">保存</button>' +
        "</div>",
        "inner"
      );

      var spProtocolEl = $("#spProtocol");
      var spEnabled = $("#spEnabled");

      function syncSpFields() {
        var vm = spProtocolEl && spProtocolEl.value === "vmess";
        $$(".sp-fields").forEach(function (el) { el.style.display = vm ? "none" : ""; });
        $$(".sp-vmess").forEach(function (el) { el.style.display = vm ? "" : "none"; });
      }
      if (spProtocolEl) spProtocolEl.addEventListener("change", syncSpFields);
      syncSpFields();

      if (spEnabled) spEnabled.addEventListener("click", function () {
        spEnabled.classList.toggle("on");
        spEnabled.setAttribute("aria-checked", spEnabled.classList.contains("on") ? "true" : "false");
      });

      /* 读取表单字段（元素缺失时返回空串，避免抛错中断后续逻辑） */
      function spVal(sel) {
        var el = $(sel);
        return el && typeof el.value === "string" ? el.value : "";
      }

      /* 收集当前表单里的代理配置（未保存也能测） */
      function spCurrentConfig() {
        return {
          protocol: spVal("#spProtocol") || "http",
          host: spVal("#spHost").trim(),
          port: parseInt(spVal("#spPort"), 10) || 0,
          username: spVal("#spUsername").trim(),
          password: spVal("#spPassword").trim(),
          link: spVal("#spLink").trim()
        };
      }

      /* 测速：把结果渲染到弹窗内的状态区 */
      function spRenderTest(res) {
        var box = $("#spTestResult");
        if (!box) return;
        box.hidden = false;
        if (!res.ok) {
          box.className = "proxy-test-result bad";
          box.innerHTML = '<svg class="icon"><use href="#i-x"/></svg><span>连接失败：' + esc(res.error || "未知错误") + "</span>";
          return;
        }
        var slow = res.ms >= 800;
        box.className = "proxy-test-result " + (slow ? "warn" : "good");
        box.innerHTML = '<svg class="icon"><use href="#i-check"/></svg><span>连通正常，延迟 ' + res.ms + "ms" +
          (slow ? "（较慢）" : "") + "</span>";
      }

      var spTestBtn = $("#spTest");
      if (spTestBtn) spTestBtn.addEventListener("click", async function () {
        var cfg = spCurrentConfig();
        if (cfg.protocol !== "vmess" && (!cfg.host || !cfg.port)) {
          toast("请先填写服务器地址和端口", "error");
          return;
        }
        if (cfg.protocol === "vmess" && !cfg.link) {
          toast("请先填写 VMESS 链接", "error");
          return;
        }
        var btn = this;
        btn.classList.add("busy");
        btn.textContent = "测速中…";
        var box = $("#spTestResult");
        if (box) { box.hidden = false; box.className = "proxy-test-result"; box.innerHTML = "正在测试代理连通性…"; }
        try {
          var res = await api("/api/network/proxy/test", { method: "POST", body: cfg });
          spRenderTest(res);
        } catch (err) {
          if (box) { box.hidden = false; box.className = "proxy-test-result bad"; box.innerHTML = "测速失败：" + esc(err.message); }
        } finally {
          btn.classList.remove("busy");
          btn.textContent = "测速";
        }
      });

      var spSaveBtn = $("#spSave");
      if (spSaveBtn) spSaveBtn.addEventListener("click", function () {
        var entry = Object.assign(
          { enabled: !!(spEnabled && spEnabled.classList.contains("on")) },
          spCurrentConfig()
        );
        var ids = groupMode ? netGroups.proxy.slice() : [first.id];
        ids.forEach(function (id) { sourceProxy[id] = Object.assign({}, entry); });
        if (state.boot) {
          state.boot.settings = state.boot.settings || {};
          state.boot.settings.sourceProxy = sourceProxy;
        }
        if (!groupMode) {
          /* 单源开关与分组保持一致；模块模式不移动整组，只统一改代理 */
          placeInGroup(first.id, entry.enabled ? "proxy" : "direct");
          persistGroups(true);
        }
        renderNetRuleList();
        /* 先立即提示并关闭，避免大配置写盘慢时界面像卡住；落盘失败再单独报错 */
        toast(groupMode ? "已保存需要代理模块的代理设置" : "已保存 " + (first.name || first.id) + " 的代理设置");
        closeModal();
        api("/api/settings", { method: "PUT", body: { sourceProxy: sourceProxy }, timeout: 20000 })
          .catch(function (err) {
            toast("代理设置保存到服务器失败：" + (err && err.message ? err.message : err), "error");
          });
      });
    }

    async function loadNetRuleState() {
      try {
        netRules = (await api("/api/network/rules")).items || [];
      } catch (err) {
        var savedRules = (state.boot && state.boot.settings && state.boot.settings.networkRules) || [];
        netRules = Array.isArray(savedRules) ? savedRules.slice() : [];
      }
      normalizeGroups();
      ensureProxyGroupEnabled();
      renderNetRuleList();
      /* 健康检测耗时长（代理源可到 15s），延迟 300ms 后台触发，先让卡片可见；
         结果就绪后只更新状态点，不整卡重绘，避免闪烁 */
      setTimeout(loadNetHealth, 300);
    }

    loadNetRuleState();
  }

  /* ------------------------------------------------------------ 弹窗 ---- */

  function openModal(html, size) {
    var root = $("#modalRoot");
    var tokens = String(size || "").split(/\s+/).filter(Boolean);
    var inner = tokens.indexOf("inner") >= 0;
    $("#modalBody").className = "modal" +
      (tokens.indexOf("wide") >= 0 ? " wide" : "") +
      (inner ? " has-inner" : "");
    var wrapped = inner && html.indexOf('class="modal-scroll"') < 0;
    $("#modalBody").innerHTML = wrapped ? '<div class="modal-scroll">' + html + "</div>" : html;
    root.hidden = false;
    document.body.classList.add("modal-open");
    $$("[data-close]", root).forEach(function (el) {
      el.addEventListener("click", closeModal);
    });
  }

  function closeModal() {
    $("#modalRoot").hidden = true;
    $("#modalBody").innerHTML = "";
    document.body.classList.remove("modal-open");
  }

  /* ------------------------------------------------------------ 扫描轮询 -- */

  function pollScan(libraryId, onDone) {
    if (state.scanTimers[libraryId]) return;
    var chip = $("#storageText");
    if (chip) chip.textContent = "正在建立索引…";
    var chipWrap = $("#storageChip");
    if (chipWrap) chipWrap.classList.add("busy");

    state.scanTimers[libraryId] = setInterval(async function () {
      try {
        var st = await api("/api/libraries/" + libraryId + "/scan");
        var target = $("#scanStatus-" + libraryId);
        if (target) {
          if (st.status === "scanning") {
            target.textContent = "扫描中 " + st.series + " 系列，" + st.books + " 本";
          } else if (st.status === "done") {
            target.textContent = "完成，" + st.series + " 系列 / " + st.books + " 本";
          } else if (st.status === "error") {
            target.textContent = "扫描失败";
          }
        }
        if (st.status === "done" || st.status === "error" || st.status === "idle") {
          clearInterval(state.scanTimers[libraryId]);
          delete state.scanTimers[libraryId];
          if (chipWrap) chipWrap.classList.remove("busy");
          if (st.status === "done") {
            toast("扫描完成：" + st.series + " 个系列，" + st.books + " 本");
            state.boot = await api("/api/bootstrap");
            if (onDone) onDone();
          } else if (st.status === "error") {
            toast("扫描失败：" + (st.errors[0] || "未知错误"), "error");
          }
        }
      } catch (err) {
        clearInterval(state.scanTimers[libraryId]);
        delete state.scanTimers[libraryId];
      }
    }, 1600);
  }

  /* ------------------------------------------------------------ 启动 ---- */

  /* 顶部搜索范围：全部网络 / 本地书库 / 各规则源 / 各书库文件夹 */
  function searchScopePlaceholder(scope) {
    var sel = $("#searchScope");
    if (scope === "local") return "搜索本地书库…";
    if (scope.indexOf("lib:") === 0) {
      var opt = sel && sel.selectedOptions && sel.selectedOptions[0];
      return "在「" + (opt ? opt.textContent : "书库") + "」中搜索…";
    }
    if (scope.indexOf("net:") === 0) {
      var opt2 = sel && sel.selectedOptions && sel.selectedOptions[0];
      return "搜索「" + (opt2 ? opt2.textContent : "网络源") + "」…";
    }
    return "搜索全部网络漫画…";
  }

  /* 顶部搜索范围跟随当前页面的网络源 */
  function syncScopeToActive(id) {
    var sel = $("#searchScope");
    if (!sel) return;
    var want = id && id !== "all" ? "net:" + id : "all";
    var matched = false;
    Array.prototype.forEach.call(sel.options, function (opt) {
      if (opt.value === want) matched = true;
    });
    sel.value = matched ? want : "all";
    $("#globalSearch").setAttribute("placeholder", searchScopePlaceholder(sel.value));
  }

  async function updateSearchScope(known) {
    var sel = $("#searchScope");
    if (!sel) return;
    var current = sel.value || "all";
    var sources = [];
    if (Array.isArray(known)) {
      sources = known.filter(function (s) { return s.kind === "rule"; });
    } else {
      try {
        var data = await api("/api/network/sources");
        state.network.sources = data.items || [];
        sources = state.network.sources.filter(function (s) { return s.kind === "rule"; });
      } catch (err) {}
    }
    var html = '<option value="all">全部网络</option><option value="local">本地书库</option>';
    if (sources.length) {
      html += '<optgroup label="网络源">' + sources.map(function (s) {
        return '<option value="net:' + esc(s.id) + '">' + esc(s.name) + "</option>";
      }).join("") + "</optgroup>";
    }
    var libs = (state.boot && state.boot.libraries) || [];
    if (libs.length) {
      html += '<optgroup label="书库文件夹">' + libs.map(function (lib) {
        return '<option value="lib:' + lib.id + '">' + esc(lib.name) + "</option>";
      }).join("") + "</optgroup>";
    }
    sel.innerHTML = html;
    if (current && sel.querySelector('option[value="' + current + '"]')) sel.value = current;
    var searchInput = $("#globalSearch");
    searchInput.setAttribute("placeholder", searchScopePlaceholder(sel.value));
    if (window.MBLang) {
      MBLang.localize(searchInput);
      MBLang.localize(sel);
    }
  }

  function runGlobalSearch(value) {
    var sel = $("#searchScope");
    var scope = (sel && sel.value) || "all";
    var v = (value || "").trim();
    if (!v) return;
    if (scope.indexOf("net:") === 0) {
      state.network.source = scope.slice(4);
      state.network.q = v;
      location.hash = "#/network?source=" + encodeURIComponent(scope.slice(4)) + "&q=" + encodeURIComponent(v);
    } else if (scope.indexOf("lib:") === 0) {
      location.hash = "#/library?q=" + encodeURIComponent(v) + "&lib=" + encodeURIComponent(scope.slice(4));
    } else if (scope === "local") {
      location.hash = "#/library?q=" + encodeURIComponent(v);
    } else {
      state.network.source = "all";
      state.network.q = v;
      location.hash = "#/network?source=all&q=" + encodeURIComponent(v);
    }
  }

  function bindGlobal() {
    $("#themeBtn").addEventListener("click", function (ev) { window.MBTheme.toggle(ev); });
    $("#menuBtn").addEventListener("click", function () { location.hash = "#/library"; });

    var scopeSel = $("#searchScope");
    if (scopeSel) {
      scopeSel.addEventListener("change", function () {
        var scope = scopeSel.value;
        $("#globalSearch").setAttribute("placeholder", searchScopePlaceholder(scope));
        var v = ($("#globalSearch").value || "").trim();
        if (parseHash().parts[0] === "network") {
          if (scope === "all" || scope.indexOf("net:") === 0) {
            /* 在网络源页切换范围 = 切换源并重查 */
            var src = scope === "all" ? "all" : scope.slice(4);
            state.network.q = v;
            selectNetSource(src);
            syncNetUrl();
            loadNetItems();
            return;
          }
          location.hash = v
            ? (scope.indexOf("lib:") === 0
              ? "#/library?q=" + encodeURIComponent(v) + "&lib=" + encodeURIComponent(scope.slice(4))
              : "#/library?q=" + encodeURIComponent(v))
            : "#/library";
          return;
        }
        if (v) runGlobalSearch(v);
      });
    }

    var searchTimer = null;
    $("#globalSearch").addEventListener("input", function (ev) {
      var value = ev.target.value.trim();
      clearTimeout(searchTimer);
      searchTimer = setTimeout(function () {
        var scope = (scopeSel && scopeSel.value) || "all";
        var parts = parseHash().parts;
        var onLibrary = parts[0] === "library";
        var onNetwork = parts[0] === "network";
        var localScope = scope === "local" || scope.indexOf("lib:") === 0;
        if (onLibrary && localScope) {
          state.libraryView.q = value;
          state.libraryView.page = 1;
          if (scope.indexOf("lib:") === 0) state.libraryView.lib = Number(scope.slice(4));
          renderLibrary($("#view"), false);
          return;
        }
        if (onNetwork && !localScope) {
          /* 网络源页：直接按当前源与关键词重查，不重绘页面，避免打断输入 */
          var src = scope === "all" ? "all" : scope.slice(4);
          state.network.q = value;
          if (state.network.source !== src) selectNetSource(src);
          syncNetUrl();
          loadNetItems();
          return;
        }
        if (value) runGlobalSearch(value);
      }, 320);
    });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "/" && document.activeElement.tagName !== "INPUT" && document.activeElement.tagName !== "TEXTAREA" && !$("#reader") .offsetParent) {
        ev.preventDefault();
        $("#globalSearch").focus();
      }
      if (ev.key === "Escape") closeModal();
    });
    $("#modalRoot").addEventListener("click", function (ev) {
      if (ev.target.getAttribute("data-close")) closeModal();
    });
  }

  /* ------------------------------------------------ 自定义下拉 ---- */

  /* 原生 select 的弹出列表无法套用页面样式，这里包一层与控件完全一致的下拉菜单 */
  function closeSelectMenus(except) {
    $$(".mb-select.open").forEach(function (wrap) {
      if (wrap === except) return;
      wrap.classList.remove("open");
      var menu = wrap.querySelector(".mb-select-menu");
      if (menu) menu.hidden = true;
    });
  }

  function enhanceSelect(sel) {
    if (!sel || sel.dataset.mbSelect || sel.multiple || Number(sel.size) > 1) return;
    sel.dataset.mbSelect = "1";
    var wrap = document.createElement("div");
    wrap.className = "mb-select " + (sel.className || "");
    sel.className = "mb-select-native";

    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "mb-select-btn";
    btn.setAttribute("aria-haspopup", "listbox");
    btn.innerHTML = '<span class="mb-select-label"></span><svg class="icon"><use href="#i-chevron-down"/></svg>';

    var menu = document.createElement("div");
    menu.className = "mb-select-menu";
    menu.setAttribute("role", "listbox");
    menu.hidden = true;

    sel.parentNode.insertBefore(wrap, sel);
    wrap.appendChild(sel);
    wrap.appendChild(btn);
    wrap.appendChild(menu);

    function syncLabel() {
      var label = btn.querySelector(".mb-select-label");
      var opt = sel.options[sel.selectedIndex];
      label.textContent = opt ? opt.textContent.trim() : "";
      btn.title = sel.title || label.textContent;
      btn.disabled = sel.disabled;
    }

    function buildMenu() {
      menu.innerHTML = Array.prototype.map.call(sel.options, function (opt, i) {
        return '<button type="button" class="mb-select-item' + (i === sel.selectedIndex ? " active" : "") +
          '" role="option" data-i="' + i + '"' + (opt.disabled ? " disabled" : "") + ">" +
          esc(opt.textContent.trim()) + "</button>";
      }).join("");
    }

    btn.addEventListener("click", function (ev) {
      ev.preventDefault();
      ev.stopPropagation();
      if (sel.disabled) return;
      var willOpen = !wrap.classList.contains("open");
      closeSelectMenus(wrap);
      if (!willOpen) {
        wrap.classList.remove("open");
        menu.hidden = true;
        return;
      }
      buildMenu();
      menu.hidden = false;
      wrap.classList.add("open");
      var active = menu.querySelector(".mb-select-item.active");
      if (active && active.scrollIntoView) active.scrollIntoView({ block: "nearest" });
    });

    menu.addEventListener("click", function (ev) {
      ev.stopPropagation();
      var item = ev.target.closest ? ev.target.closest(".mb-select-item") : null;
      if (!item || item.disabled) return;
      sel.selectedIndex = Number(item.getAttribute("data-i"));
      syncLabel();
      wrap.classList.remove("open");
      menu.hidden = true;
      sel.dispatchEvent(new Event("change", { bubbles: true }));
    });

    /* 控件内边距区域同样可以点开 */
    wrap.addEventListener("click", function (ev) {
      if (ev.target === btn || (ev.target.closest && ev.target.closest(".mb-select-btn"))) return;
      if (ev.target.closest && ev.target.closest(".mb-select-menu")) return;
      btn.click();
    });

    sel.addEventListener("change", syncLabel);
    syncLabel();
  }

  function enhanceSelects(root) {
    if (!root || !root.querySelectorAll) return;
    if (root.tagName === "SELECT") enhanceSelect(root);
    root.querySelectorAll("select").forEach(enhanceSelect);
  }

  /* DOM 变化时在下一帧统一执行一次回调（合并同一帧内的多次变更） */
  function observeDom(onChange) {
    if (typeof MutationObserver === "undefined") return;
    var pending = false;
    new MutationObserver(function () {
      if (pending) return;
      pending = true;
      requestAnimationFrame(function () {
        pending = false;
        onChange();
      });
    }).observe(document.body, { childList: true, subtree: true });
  }

  function watchSelects() {
    enhanceSelects(document);
    observeDom(function () { enhanceSelects(document); });
    document.addEventListener("click", function () { closeSelectMenus(); });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") closeSelectMenus();
    });
  }

  /* ------------------------------------------------ 悬停提示 ---- */

  /* 为所有交互元素补齐原生 title（悬停说明）：aria-label > 所在字段标签 > 可见文字 */
  var TIP_SELECTOR = "button, a[href], [role='button'], input, select, textarea";
  function fillTips(root) {
    if (!root || !root.querySelectorAll) return;
    root.querySelectorAll(TIP_SELECTOR).forEach(function (el) {
      if (el.title) return;
      var tag = el.tagName;
      var form = tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA";
      var tip = el.getAttribute("data-tip") || el.getAttribute("aria-label") || "";
      if (!tip && form) {
        var field = el.closest ? el.closest(".field, .form-row, .setting") : null;
        var lab = field ? field.querySelector("label") : null;
        if (!lab && el.parentElement && el.parentElement.tagName === "LABEL") lab = el.parentElement;
        if (lab) tip = (lab.textContent || "").replace(/\s+/g, " ").trim();
        if (!tip && tag === "INPUT") tip = el.placeholder || "";
        if (!tip && tag === "SELECT" && el.options && el.selectedIndex >= 0) {
          tip = "当前：" + el.options[el.selectedIndex].textContent.trim();
        }
      }
      if (!tip && !form) {
        var txt = (el.textContent || "").replace(/\s+/g, " ").trim();
        if (txt && txt.length <= 24) tip = txt;
      }
      if (!tip) {
        var head = el.querySelector("strong, h1, h2, h3, .name");
        if (head) tip = (head.textContent || "").replace(/\s+/g, " ").trim().slice(0, 40);
      }
      if (tip) {
        el.title = tip;
        if (tag === "SELECT" && el.closest) {
          var wrap = el.closest(".mb-select");
          var btn = wrap ? wrap.querySelector(".mb-select-btn") : null;
          if (btn) btn.title = tip;
        }
      }
    });
  }
  function watchTips() {
    fillTips(document);
    observeDom(function () { fillTips(document); });
  }

  async function boot() {
    bindGlobal();
    watchTips();
    watchSelects();
    var data = null;
    try {
      data = await api("/api/bootstrap");
      state.boot = data;
      updateStorageChip(data.libraries);
    } catch (err) {
      toast(err.message, "error");
    }
    if (window.MBLang) {
      /* 本地手动选过语言就以本地为准，否则跟随服务端保存的 locale */
      var manual = "";
      try { manual = localStorage.getItem("comicbox.locale") || ""; } catch (e) {}
      await MBLang.init({ locale: manual ? "" : (data && data.settings && data.settings.locale) });
      MBLang.observe();
    }
    /* 刚切换过语言：告诉用户语言包已落到 data/language，可直接改译文 */
    var exportedLang = "";
    try {
      exportedLang = localStorage.getItem("mb.lang.exported") || "";
      if (exportedLang) localStorage.removeItem("mb.lang.exported");
    } catch (e) { /* 隐私模式 */ }
    if (exportedLang) {
      setTimeout(function () {
        toast("语言包已复制到 data/language/" + exportedLang + ".json，可直接修改译文");
      }, 800);
    }
    var stored = null;
    try { stored = localStorage.getItem("comicbox.theme"); } catch (e) {}
    if (!stored && state.boot && state.boot.settings && state.boot.settings.theme && window.MBTheme) {
      window.MBTheme.applyMode(state.boot.settings.theme);
    }
    updateSearchScope();
    route();
    dlFetch(); /* 启动下载任务轮询：导航角标在任意页面都实时更新 */
  }

  window.addEventListener("hashchange", route);
  window.MB = { toast: toast, api: api, state: state, route: route };
  boot();
})();
