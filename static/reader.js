/* 阅读器：单页 / 双页 / 条漫 / 滑动，键盘、手势、进度同步，支持本地与网络源 */
(function () {
  "use strict";

  var reader = document.getElementById("reader");
  var stage = document.getElementById("readerStage");
  var pagesEl = document.getElementById("readerPages");
  var progressEl = document.getElementById("readerProgress");
  var progressFill = document.getElementById("readerProgressFill");
  var netPanel = null;
  var netFill = document.getElementById("readerDlFill");
  var netRdFill = document.getElementById("readerRdFill");
  var netSpeedEl = document.getElementById("readerDlSpeed");
  var netCountEl = null;
  var netRetryBtn = document.getElementById("readerNetRetry");
  var netTitleEl = null;
  var slider = document.getElementById("pageSlider");
  var label = document.getElementById("pageLabel");
  var titleEl = document.getElementById("readerTitle");
  var subEl = document.getElementById("readerSub");
  var modeBtn = document.getElementById("readerMode");
  var modeIcon = document.getElementById("readerModeIcon");
  var modeLabel = document.getElementById("readerModeLabel");
  var fitBtn = document.getElementById("readerFit");
  var fitIcon = document.getElementById("readerFitIcon");
  var fitLabel = document.getElementById("readerFitLabel");

  var MODE_LABEL = { single: "单页模式", double: "双页模式", vertical: "条漫模式", swipe: "滑动模式" };
  var MODE_SHORT = { single: "单页", double: "双页", vertical: "条漫", swipe: "滑动" };
  var MODE_ICON = { single: "#i-single", double: "#i-double", vertical: "#i-strip", swipe: "#i-swipe" };
  var FIT_LABEL = { height: "适应高度", width: "适应宽度", original: "原始尺寸" };
  var FIT_SHORT = { height: "高度", width: "宽度", original: "原始" };
  var FIT_ICON = { height: "#i-expand", width: "#i-fit-width", original: "#i-fit-original" };
  var MODE_ORDER = ["vertical", "double", "swipe"];
  var FIT_ORDER = ["height", "width", "original"];

  var state = {
    kind: "local",
    bookId: 0,
    data: null,
    index: 0,
    mode: "vertical",
    direction: "ltr",
    fit: "height",
    returnHash: "#/home",
    returnScroll: 0,
    remote: null,
    saveTimer: null,
    chromeTimer: null,
    zoom: 1,
    restoring: false,
    scrollLock: 0,
    pendingJump: null,
    jumpUntil: 0,
    pinRaf: 0,
    dragOffset: 0,
    wheelAt: 0,
    wheelAcc: 0,
    wheelTimer: null,
    lastTop: null,
    topPull: 0,
    remoteLoading: false,
    remoteToken: 0,
    pcClickBlock: 0,
    open: false
  };

  /* ---------------- PC 鼠标手势（仅 mouse，触屏/笔不启用）----------------
     1) 按住图片拖动 = 抓手式滚动（条漫、放大后的原图）
     2) 从左侧边缘按住往右拖 = 返回上一页（全面屏返回手势） */
  var PC_EDGE = 18;         // 左边缘感应宽度
  var PC_BACK_DIST = 90;    // 触发返回的右滑距离
  var PC_DRAG_MIN = 4;      // 判定为拖拽的最小位移
  var pcDrag = null;
  var edgeHint = null;

  function pcScrollHost() {
    if (state.mode === "swipe" && state.zoom > 1) {
      var page = pagesEl.querySelector('.swipe-page[data-index="' + state.index + '"]');
      if (page && (page.scrollHeight > page.clientHeight + 2 || page.scrollWidth > page.clientWidth + 2)) return page;
    }
    return stage;
  }

  function ensureEdgeHint() {
    if (edgeHint) return edgeHint;
    edgeHint = document.createElement("div");
    edgeHint.className = "reader-edge-hint";
    edgeHint.innerHTML =
      '<span class="edge-arrow"><svg class="icon"><use href="#i-left"/></svg></span>' +
      '<span class="edge-label">松开返回上一页</span>';
    reader.appendChild(edgeHint);
    return edgeHint;
  }

  function clearPcDrag() {
    pcDrag = null;
    reader.classList.remove("is-dragging");
    if (edgeHint) {
      edgeHint.classList.remove("active", "ready");
      edgeHint.style.width = "";
    }
  }

  function settings() {
    var boot = window.MB && window.MB.state && window.MB.state.boot;
    return (boot && boot.settings) || {};
  }

  function remoteSegments() {
    return (state.remote && state.remote.segments) || [];
  }

  /* 全局页号 -> 所属章节段 */
  function remoteSegAt(index) {
    var segs = remoteSegments();
    for (var i = 0; i < segs.length; i++) {
      var seg = segs[i];
      if (index >= seg.start && index < seg.start + seg.count) return seg;
    }
    return null;
  }

  function remoteTotal() {
    var segs = remoteSegments();
    var n = 0;
    for (var i = 0; i < segs.length; i++) n += segs[i].count || 0;
    return n;
  }

  function pageUrl(index) {
    if (state.kind === "remote" && state.remote) {
      var seg = remoteSegAt(index);
      if (seg && seg.pageUrl) return seg.pageUrl(index - seg.start);
      return state.remote.pageUrl ? state.remote.pageUrl(index) : "";
    }
    return "/api/books/" + state.bookId + "/pages/" + index;
  }

  function total() {
    if (state.kind === "remote" && state.remote) return remoteTotal() || state.remote.pageCount || 0;
    return state.data ? state.data.pageCount : 0;
  }

  /* ---------------- 网络页面加载器：会话缓存 / 并发队列 / 进度统计 / 重试 ---------------- */

  var PLACEHOLDER = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="1200" viewBox="0 0 800 1200"></svg>'
  );

  var net = {
    key: "",
    total: 0,
    pages: [],
    queue: [],
    active: 0,
    /* 浏览器对同源 HTTP/1.1 通常允许 6 个连接；4 个会让大章节明显排队。
       6 个能在不明显增加源站/代理压力的前提下缩短首屏与整章加载时间。 */
    maxActive: 6,
    timeout: 30000,
    done: 0,
    failed: 0,
    maxDone: -1,
    samples: [],
    slow: false,
    slowMs: 8000,
    startedAt: 0,
    lastDoneAt: 0,
    lastUi: 0,
    hydrateToken: 0,
    timer: null,
    hideTimer: null
  };

  /* ---------------- 本地持久化缓存（IndexedDB）----------------
     切换阅读模式或重新打开同一章节时，已加载页面直接从本地读取，
     不再请求远程站点。缓存按 TTL 过期、按总容量做 LRU 淘汰。 */

  var NET_DB = "comicbox-net-cache";
  var NET_DB_VERSION = 1;
  var NET_DB_STORE = "pages";
  var NET_CACHE_TTL = (Number(window.MB_NET_CACHE_DAYS) > 0 ? Number(window.MB_NET_CACHE_DAYS) : 7) * 86400000;
  var NET_CACHE_MAX_BYTES = (Number(window.MB_NET_CACHE_MB) > 0 ? Number(window.MB_NET_CACHE_MB) : 192) * 1024 * 1024;
  var NET_CACHE_SWEEP_MS = 10 * 60 * 1000;

  var netCache = {
    db: null,
    opening: null,
    disabled: false,
    writes: 0,
    sweeping: false,
    lastSweep: 0
  };

  function netCacheOpen() {
    if (netCache.db) return Promise.resolve(netCache.db);
    if (netCache.opening) return netCache.opening;
    if (netCache.disabled || !window.indexedDB) {
      netCache.disabled = true;
      return Promise.resolve(null);
    }
    netCache.opening = new Promise(function (resolve) {
      var req;
      try {
        req = indexedDB.open(NET_DB, NET_DB_VERSION);
      } catch (e) {
        netCache.disabled = true;
        resolve(null);
        return;
      }
      req.onupgradeneeded = function () {
        var db = req.result;
        if (!db.objectStoreNames.contains(NET_DB_STORE)) {
          var store = db.createObjectStore(NET_DB_STORE, { keyPath: "id" });
          store.createIndex("chapter", "chapter", { unique: false });
        }
      };
      req.onsuccess = function () {
        var db = req.result;
        db.onversionchange = function () {
          try { db.close(); } catch (e) {}
          netCache.db = null;
          netCache.opening = null;
        };
        netCache.db = db;
        resolve(db);
      };
      req.onerror = req.onblocked = function () {
        netCache.disabled = true;
        resolve(null);
      };
    });
    return netCache.opening;
  }

  /* 读取某个章节的全部缓存页（过滤过期项） */
  function netCacheGetChapter(key) {
    return netCacheOpen().then(function (db) {
      if (!db) return [];
      return new Promise(function (resolve) {
        var out = [];
        var now = Date.now();
        try {
          var tx = db.transaction(NET_DB_STORE, "readonly");
          var index = tx.objectStore(NET_DB_STORE).index("chapter");
          var req = index.openCursor(IDBKeyRange.only(key));
          req.onsuccess = function () {
            var cur = req.result;
            if (!cur) { resolve(out); return; }
            var val = cur.value;
            if (val && val.blob && val.blob.size && now - (val.savedAt || 0) < NET_CACHE_TTL) {
              out.push(val);
            }
            cur.continue();
          };
          req.onerror = function () { resolve(out); };
        } catch (e) {
          resolve(out);
        }
      });
    }).catch(function () { return []; });
  }

  function netCachePut(key, index, blob, bytes) {
    if (!key || !blob || !blob.size) return;
    netCacheOpen().then(function (db) {
      if (!db) return;
      try {
        var tx = db.transaction(NET_DB_STORE, "readwrite");
        tx.objectStore(NET_DB_STORE).put({
          id: key + "#" + index,
          chapter: key,
          index: index,
          blob: blob,
          bytes: bytes || blob.size,
          savedAt: Date.now()
        });
        tx.oncomplete = function () {
          netCache.writes += 1;
          netCacheSweep(false);
        };
      } catch (e) {}
    }).catch(function () {});
  }

  /* 过期清理 + 超容量按写入时间淘汰到 80% */
  function netCacheSweep(force) {
    var now = Date.now();
    if (netCache.sweeping) return;
    if (!force && now - netCache.lastSweep < NET_CACHE_SWEEP_MS) return;
    netCache.lastSweep = now;
    netCache.sweeping = true;
    netCacheOpen().then(function (db) {
      if (!db) { netCache.sweeping = false; return; }
      var entries = [];
      var total = 0;
      try {
        var tx = db.transaction(NET_DB_STORE, "readwrite");
        var store = tx.objectStore(NET_DB_STORE);
        var req = store.openCursor();
        req.onsuccess = function () {
          var cur = req.result;
          if (!cur) return;
          var val = cur.value || {};
          var size = val.bytes || (val.blob && val.blob.size) || 0;
          if (now - (val.savedAt || 0) > NET_CACHE_TTL) {
            cur.delete();
            cur.continue();
            return;
          }
          entries.push({ id: cur.key, size: size, t: val.savedAt || 0 });
          total += size;
          cur.continue();
        };
        tx.oncomplete = function () {
          netCache.sweeping = false;
          if (total <= NET_CACHE_MAX_BYTES) return;
          entries.sort(function (a, b) { return a.t - b.t; });
          try {
            var tx2 = db.transaction(NET_DB_STORE, "readwrite");
            var store2 = tx2.objectStore(NET_DB_STORE);
            entries.forEach(function (item) {
              if (total <= NET_CACHE_MAX_BYTES * 0.8) return;
              try {
                store2.delete(item.id);
                total -= item.size;
              } catch (e) {}
            });
          } catch (e) {}
        };
        tx.onerror = tx.onabort = function () { netCache.sweeping = false; };
      } catch (e) {
        netCache.sweeping = false;
      }
    }).catch(function () { netCache.sweeping = false; });
  }

  /* 把已加载完成的页面回填到当前阅读会话（优先本地缓存，避免重复下载） */
  function netHydrate() {
    var token = ++net.hydrateToken;
    remoteSegments().forEach(function (seg) {
      var key = seg.cacheKey || net.key;
      if (!key) return;
      netCacheGetChapter(key).then(function (records) {
        if (token !== net.hydrateToken || !records.length) return;
        var hit = 0;
        records.forEach(function (entry) {
          var rec = net.pages[seg.start + Number(entry.index)];
          if (!rec || rec.status === "done") return;
          if (rec.ctrl) {
            try { rec.ctrl.abort(); } catch (e) {}
            rec.ctrl = null;
          }
          if (rec.url) {
            try { URL.revokeObjectURL(rec.url); } catch (e) {}
          }
          rec.status = "done";
          rec.bytes = entry.bytes || entry.blob.size || 0;
          rec.url = URL.createObjectURL(entry.blob);
          net.done += 1;
          if (seg.start + Number(entry.index) > net.maxDone) net.maxDone = seg.start + Number(entry.index);
          hit += 1;
          netClearError(rec);
          rec.nodes.forEach(function (im) {
            im.classList.remove("net-pending");
            im.style.display = "";
            if (im.src !== rec.url) im.src = rec.url;
          });
        });
        if (!hit) return;
        netRemember();
        netUpdatePanel(true);
        netPump();
      });
    });
  }

  /* 原生懒加载完成的页面（无 blob）后台补存，命中 HTTP 缓存时不会产生真实网络请求 */
  function netPersistByFetch(index, rec) {
    var key = (rec && rec.cacheKey) || net.key;
    if (!key) return;
    var pos = rec && rec.segIndex != null ? rec.segIndex : index;
    var url = pageUrl(index);
    fetch(url)
      .then(function (res) {
        if (!res.ok) return null;
        var type = (res.headers.get("content-type") || "").toLowerCase();
        if (type && type.indexOf("image/") !== 0) return null;
        return res.blob();
      })
      .then(function (blob) {
        if (blob && blob.size) netCachePut(key, pos, blob, blob.size);
      })
      .catch(function () {});
  }
  var netStore = {};
  var netStoreOrder = [];
  var NET_STORE_MAX = 2;

  function netKeyOf() {
    var remote = state.remote;
    if (!remote) return "";
    return remote.cacheKey || (remote.progressKey + "|" + remote.pageCount);
  }

  function netEvict(key) {
    var saved = netStore[key];
    if (!saved) return;
    delete netStore[key];
    saved.pages.forEach(function (rec) {
      if (rec && rec.url) {
        try { URL.revokeObjectURL(rec.url); } catch (e) {}
      }
    });
  }

  /* 已下载页面落在当前会话的内存缓存，重复打开 / 切换模式时直接复用 */
  function netRemember() {
    if (!net.key) return;
    netStore[net.key] = {
      total: net.total,
      pages: net.pages,
      segs: remoteSegments().map(function (s) { return s.id + ":" + s.count; })
    };
    if (netStoreOrder.indexOf(net.key) < 0) netStoreOrder.push(net.key);
    while (netStoreOrder.length > NET_STORE_MAX) {
      var oldest = netStoreOrder[0];
      if (oldest === net.key) break;
      netStoreOrder.shift();
      netEvict(oldest);
    }
  }

  function netTagRec(seg, i, rec) {
    rec.segId = seg.id;
    rec.segIndex = i;
    rec.cacheKey = seg.cacheKey;
    return rec;
  }

  function netIdleRec(seg, i) {
    return netTagRec(seg, i, {
      status: "idle", url: "", bytes: 0,
      nodes: [], errorNode: null, tries: 0, startedAt: 0, ctrl: null
    });
  }

  /* 按章节段重建全局页记录（含跨章连续阅读），已加载的 blob 原样保留 */
  function netBuildPages() {
    var oldMap = {};
    (net.pages || []).forEach(function (rec) {
      if (rec && rec.segId != null) oldMap[rec.segId + "#" + rec.segIndex] = rec;
    });
    var list = [];
    remoteSegments().forEach(function (seg) {
      seg.start = list.length;
      for (var i = 0; i < seg.count; i++) {
        var rec = oldMap[seg.id + "#" + i];
        list.push(netTagRec(seg, i, rec || netIdleRec(seg, i)));
      }
    });
    net.pages = list;
    net.total = list.length;
    netReCount();
  }

  function netReCount() {
    var done = 0;
    var failed = 0;
    var maxDone = -1;
    net.pages.forEach(function (rec, i) {
      if (!rec) return;
      if (rec.status === "done") {
        done += 1;
        if (i > maxDone) maxDone = i;
      } else if (rec.status === "error") {
        failed += 1;
      }
    });
    net.done = done;
    net.failed = failed;
    net.maxDone = maxDone;
  }

  function netReset() {
    netRemember();
    net.key = netKeyOf();
    net.queue = [];
    net.active = 0;
    net.samples = [];
    net.slow = false;
    net.startedAt = net.lastDoneAt = performance.now();
    if (netFill) netFill.style.width = "0%";
    if (netSpeedEl) { netSpeedEl.hidden = true; netSpeedEl.textContent = ""; }
    if (netRetryBtn) netRetryBtn.hidden = true;
    var saved = netStore[net.key];
    var segs = remoteSegments();
    var same = saved && saved.segs && saved.segs.join("|") === segs.map(function (s) {
      return s.id + ":" + s.count;
    }).join("|");
    net.pages = [];
    segs.forEach(function (seg) {
      for (var i = 0; i < seg.count; i++) {
        var old = same && saved.pages && saved.pages[seg.start + i];
        if (old && old.status === "done") {
          net.pages.push(netTagRec(seg, i, {
            status: "done", url: old.url || "", bytes: old.bytes || 0,
            nodes: [], errorNode: null, tries: 0, startedAt: 0, ctrl: null
          }));
        } else {
          net.pages.push(netIdleRec(seg, i));
        }
      }
    });
    net.total = net.pages.length;
    netReCount();
    netUpdatePanel(true);
    netHydrate();
  }

  function netUnbindAll() {
    net.pages.forEach(function (rec) {
      if (!rec) return;
      rec.nodes = [];
      rec.errorNode = null;
    });
  }

  function netBind(img, index, native) {
    if (state.kind !== "remote" || !net.pages[index]) {
      img.src = pageUrl(index);
      img.addEventListener("error", fallback);
      return;
    }
    var rec = net.pages[index];
    rec.nodes.push(img);
    if (rec.status === "done") {
      img.src = rec.url || pageUrl(index);
      img.classList.remove("net-pending");
      return;
    }
    img.classList.add("net-pending");
    if (native) {
      /* 条漫：保留浏览器原生懒加载，避免整章一次性占用内存 */
      img.src = pageUrl(index);
      img.addEventListener("load", function () {
        if (rec.status === "done") return;
        netMarkDone(index, rec, netResourceBytes(img.currentSrc || img.src));
      });
      img.addEventListener("error", function () {
        if (rec.status === "done") return;
        netNativeFail(index, rec, img);
      });
      return;
    }
    img.src = PLACEHOLDER;
    if (rec.status === "error") netShowError(rec);
  }

  function netMarkDone(index, rec, bytes, blob) {
    rec.status = "done";
    rec.bytes = bytes || rec.bytes || 0;
    rec.error = "";
    net.done += 1;
    if (index > net.maxDone) net.maxDone = index;
    netClearError(rec);
    rec.nodes.forEach(function (im) {
      im.classList.remove("net-pending");
      im.style.display = "";
      if (rec.url && im.src !== rec.url) im.src = rec.url;
    });
    if (blob) netCachePut(rec.cacheKey || net.key, rec.segIndex != null ? rec.segIndex : index, blob, rec.bytes);
    else netPersistByFetch(index, rec);
    netPushSample(rec.bytes);
    netRemember();
    /* 每完成一页立即刷新黄色下载进度，不等整章下载结束 */
    netUpdatePanel(true);
    netPump();
  }

  function netNativeFail(index, rec, img) {
    rec.tries = (rec.tries || 0) + 1;
    if (rec.tries < 3) {
      var url = pageUrl(index);
      var retryUrl = url + (url.indexOf("?") >= 0 ? "&" : "?") + "r=" + Date.now() + "-" + rec.tries;
      setTimeout(function () {
        if (rec.status === "done" || !pagesEl.contains(img)) return;
        img.classList.add("net-pending");
        img.src = retryUrl;
      }, 700 * rec.tries);
      return;
    }
    rec.status = "error";
    net.failed += 1;
    netShowError(index);
    netUpdatePanel(true);
  }

  function netEnqueue(index) {
    var rec = net.pages[index];
    if (!rec || rec.status !== "idle") return;
    if (rec.retryAt && Date.now() < rec.retryAt) return;
    if (net.queue.indexOf(index) < 0) net.queue.push(index);
    netShowPanel();
    netPump();
  }

  function netPump() {
    if (!net.key || reader.hidden) return;
    while (net.active < net.maxActive && net.queue.length) {
      net.queue.sort(function (a, b) {
        var da = Math.abs(a - state.index);
        var db = Math.abs(b - state.index);
        if (da !== db) return da - db;
        return a - b; /* 距离相同：前面的页优先，避免「后面的先加载」 */
      });
      var index = net.queue.shift();
      var rec = net.pages[index];
      if (!rec || rec.status !== "idle") continue;
      netStart(index, rec);
    }
  }

  /* 记录对象在重建后的全局页数组中的新位置（跨章前插会让页号整体后移） */
  function netIndexOf(rec) {
    return net.pages.indexOf(rec);
  }

  function netStart(index, rec) {
    rec.status = "loading";
    rec.startedAt = performance.now();
    net.active += 1;
    netShowPanel();
    netUpdatePanel();
    var ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    rec.ctrl = ctrl;
    /* 单页超时：站点卡住时不至于永久占着并发槽位，整章一起“假死” */
    var timer = ctrl ? setTimeout(function () {
      if (rec.ctrl !== ctrl) return;
      rec.timedOut = true;
      try { ctrl.abort(); } catch (e) {}
    }, net.timeout) : null;
    var url = pageUrl(index);
    if (rec.bust) {
      url += (url.indexOf("?") >= 0 ? "&" : "?") + "r=" + Date.now();
      rec.bust = false;
    }
    fetch(url, ctrl ? { signal: ctrl.signal } : undefined)
      .then(function (res) {
        if (!res.ok) throw new Error("HTTP " + res.status);
        var type = (res.headers.get("content-type") || "").toLowerCase();
        if (type && type.indexOf("image/") !== 0) throw new Error("响应不是图片");
        return res.blob();
      })
      .then(function (blob) {
        clearTimeout(timer);
        if (rec.status !== "loading") {
          net.active = Math.max(0, net.active - 1);
          return;
        }
        if (!blob || !blob.size) throw new Error("空页面");
        var objectUrl = URL.createObjectURL(blob);
        if (rec.url) {
          try { URL.revokeObjectURL(rec.url); } catch (e) {}
        }
        rec.url = objectUrl;
        rec.ctrl = null;
        net.active = Math.max(0, net.active - 1);
        netMarkDone(netIndexOf(rec), rec, blob.size, blob);
      })
      .catch(function (err) {
        clearTimeout(timer);
        if (rec.ctrl === ctrl) rec.ctrl = null;
        var aborted = err && err.name === "AbortError";
        if (aborted && !rec.timedOut) {
          net.active = Math.max(0, net.active - 1);
          return;
        }
        rec.timedOut = false;
        net.active = Math.max(0, net.active - 1);
        rec.status = "idle";
        rec.tries = (rec.tries || 0) + 1;
        rec.error = aborted ? "加载超时" : ((err && err.message) || "加载失败");
        if (rec.tries < 3) {
          rec.retryAt = Date.now() + 700 * rec.tries;
          setTimeout(function () {
            if (rec.status === "idle") {
              net.queue.push(netIndexOf(rec));
              netPump();
            }
          }, 700 * rec.tries);
        } else {
          rec.status = "error";
          net.failed += 1;
          netShowError(rec);
          netUpdatePanel(true);
        }
        netPump();
      });
  }

  /* 关闭 / 切换章节时中断在途请求：避免关掉阅读器后后台仍在拉图，
     既占服务端线程也拖慢下一次进入 */
  function netAbortPending() {
    net.queue = [];
    (net.pages || []).forEach(function (rec) {
      if (!rec) return;
      if (rec.ctrl) {
        try { rec.ctrl.abort(); } catch (e) {}
        rec.ctrl = null;
      }
      if (rec.status === "loading") rec.status = "idle";
      rec.timedOut = false;
    });
    net.active = 0;
  }

  function netClearError(rec) {
    if (rec.errorNode && rec.errorNode.parentNode) {
      rec.errorNode.parentNode.removeChild(rec.errorNode);
    }
    rec.errorNode = null;
  }

  function netShowError(rec) {
    if (!rec || (rec.errorNode && rec.errorNode.parentNode)) return;
    var index = netIndexOf(rec);
    var box = document.createElement("div");
    box.className = "page-fallback net-error";
    var text = document.createElement("div");
    var seg = remoteSegAt(index);
    text.textContent = "第 " + (seg ? index - seg.start + 1 : index + 1) + " 页加载失败";
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "net-retry-single";
    btn.textContent = "重试此页";
    btn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      netRetry(netIndexOf(rec));
    });
    box.appendChild(text);
    box.appendChild(btn);
    var page = pagesEl.querySelector('.swipe-page[data-index="' + index + '"]');
    var node = rec.nodes.length ? rec.nodes[0] : null;
    if (page) page.appendChild(box);
    else if (node && node.parentNode) node.parentNode.insertBefore(box, node.nextSibling);
    else pagesEl.appendChild(box);
    rec.errorNode = box;
  }

  function netRetry(index) {
    var rec = net.pages[index];
    if (!rec) return;
    if (rec.ctrl) {
      try { rec.ctrl.abort(); } catch (e) {}
      rec.ctrl = null;
    }
    if (rec.status === "loading") net.active = Math.max(0, net.active - 1);
    if (rec.status === "error") net.failed = Math.max(0, net.failed - 1);
    rec.status = "idle";
    rec.tries = 0;
    rec.retryAt = 0;
    rec.bust = true;
    netClearError(rec);
    rec.nodes.forEach(function (im) {
      im.style.display = "";
      im.classList.add("net-pending");
      im.src = PLACEHOLDER;
    });
    net.slow = false;
    netShowPanel();
    netEnqueue(index);
    netUpdatePanel(true);
  }

  function netRetryAll() {
    var targets = [];
    net.pages.forEach(function (rec, index) {
      if (!rec) return;
      if (rec.status !== "done") targets.push(index);
    });
    if (!targets.length) {
      if (window.MB && window.MB.toast) window.MB.toast("所有页面均已加载");
      return;
    }
    net.samples = [];
    net.slow = false;
    net.startedAt = net.lastDoneAt = performance.now();
    targets.forEach(function (index) { netRetry(index); });
    if (window.MB && window.MB.toast) window.MB.toast("正在重新获取 " + targets.length + " 页");
  }

  function netResourceBytes(url) {
    if (!url || !window.performance || !performance.getEntriesByName) return 0;
    try {
      var abs = new URL(url, location.href).href;
      var list = performance.getEntriesByName(abs);
      for (var i = list.length - 1; i >= 0; i--) {
        if (list[i].transferSize > 0) return list[i].transferSize;
      }
    } catch (e) {}
    return 0;
  }

  function netPrefetch(index) {
    if (state.kind !== "remote" || !net.key) return;
    var rec = net.pages[index];
    if (!rec || rec.status !== "idle") return;
    netEnqueue(index);
  }

  /* 只为当前页与相邻页排队 */
  function netPreloadMode() {
    var mode = settings().preloadMode;
    return mode === "window" ? "window" : "all";
  }

  function netEnsureWindow() {
    if (state.kind !== "remote" || !net.key) return;
    var count = total();
    /* 预加载半径：仅相邻模式默认 ±5；整话模式这里只兜底当前页附近 */
    var radius = netPreloadMode() === "window" ? 5 : 1;
    for (var delta = -radius; delta <= radius; delta++) {
      var index = state.index + delta;
      if (index >= 0 && index < count) netPrefetch(index);
    }
  }

  /* 进入章节后一次性排队全部页面，按距离当前页远近优先下载 */
  function netEnqueueAll() {
    if (state.kind !== "remote" || !net.key) return;
    var queued = false;
    for (var i = 0; i < net.total; i++) {
      var rec = net.pages[i];
      if (!rec || rec.status !== "idle") continue;
      if (rec.retryAt && Date.now() < rec.retryAt) continue;
      if (net.queue.indexOf(i) < 0) {
        net.queue.push(i);
        queued = true;
      }
    }
    if (queued) netShowPanel();
    netPump();
  }

  function netRefocus() {
    if (state.kind !== "remote" || !net.key) return;
    netEnsureWindow();
    netPump();
    netUpdatePanel();
  }

  function netPushSample(bytes) {
    net.lastDoneAt = performance.now();
    net.samples.push({ t: net.lastDoneAt, b: bytes || 0 });
    while (net.samples.length > 40) net.samples.shift();
  }

  function netSpeedText() {
    var now = performance.now();
    var bytes = 0;
    var count = 0;
    var first = null;
    net.samples.forEach(function (s) {
      if (now - s.t > 4000) return;
      bytes += s.b;
      count += 1;
      if (first === null) first = s.t;
    });
    if (!count) return net.active > 0 || net.queue.length ? "连接中…" : "—";
    var span = Math.max(0.6, (now - first) / 1000);
    if (bytes > 0) {
      var kb = bytes / 1024 / span;
      return kb >= 1024 ? (kb / 1024).toFixed(1) + " MB/s" : Math.max(1, Math.round(kb)) + " KB/s";
    }
    return (count / span).toFixed(1) + " 页/s";
  }

  /* 下载信息与章节进度条共用一条轨道，采用两种颜色区分（下载进度 / 阅读进度） */
  function netShowPanel() {
    netUpdatePanel(true);
  }

  function netUpdatePanel(force) {
    if (!netFill && !netSpeedEl && !netRetryBtn) return;
    if (state.kind !== "remote" || reader.hidden || !net.key) {
      if (netSpeedEl) netSpeedEl.hidden = true;
      if (netRetryBtn) netRetryBtn.hidden = true;
      return;
    }
    var now = performance.now();
    if (!force && now - net.lastUi < 200) return;
    net.lastUi = now;
    var totalN = net.total;
    var handled = Math.min(totalN, net.done + net.failed);
    /* 黄色条按“已下载到的最高页位置”绘制，与滑动位置对应 */
    var dlPos = net.maxDone >= 0 ? Math.min(totalN, net.maxDone + 1) : 0;
    if (netFill) netFill.style.width = (totalN ? (dlPos / totalN) * 100 : 0).toFixed(1) + "%";
    var busy = net.active > 0 || net.queue.length > 0;
    var loaded = handled >= totalN && !net.failed;
    if (netSpeedEl) {
      if (loaded) {
        netSpeedEl.hidden = true;
      } else {
        netSpeedEl.hidden = false;
        netSpeedEl.textContent = netSpeedText() + "，" + net.done + "/" + totalN +
          (net.failed ? "（" + net.failed + " 失败）" : "");
      }
    }
    if (netRetryBtn) {
      netRetryBtn.hidden = !(net.failed > 0 || net.slow || (busy && now - net.lastDoneAt > net.slowMs));
    }
  }

  function netStartTick() {
    if (net.timer) return;
    net.timer = setInterval(function () {
      if (!state.open || state.kind !== "remote") return;
      var now = performance.now();
      var slow = false;
      net.pages.forEach(function (rec) {
        if (rec && rec.status === "loading" && now - rec.startedAt > net.slowMs) slow = true;
      });
      if ((net.active > 0 || net.queue.length) && now - net.lastDoneAt > net.slowMs) slow = true;
      if (slow !== net.slow) {
        net.slow = slow;
        netUpdatePanel(true);
        return;
      }
      netUpdatePanel();
    }, 500);
  }

  function netStopTick() {
    clearInterval(net.timer);
    net.timer = null;
    clearTimeout(net.hideTimer);
  }

  function applyMode() {
    reader.classList.remove(
      "mode-single", "mode-double", "mode-vertical", "mode-swipe", "rtl",
      "fit-height", "fit-width", "fit-original"
    );
    reader.classList.add("mode-" + state.mode);
    reader.classList.add("fit-" + state.fit);
    if (state.direction === "rtl") reader.classList.add("rtl");
    if (modeBtn) {
      modeBtn.setAttribute("data-mode", state.mode);
      modeBtn.title = "阅读模式：" + MODE_LABEL[state.mode] + "（点击切换）";
      modeBtn.setAttribute("aria-label", modeBtn.title);
    }
    if (modeIcon) modeIcon.setAttribute("href", MODE_ICON[state.mode]);
    if (modeLabel) modeLabel.textContent = MODE_SHORT[state.mode];
    if (fitBtn) {
      fitBtn.setAttribute("data-fit", state.fit);
      fitBtn.title = "页面适配：" + FIT_LABEL[state.fit] + "（点击切换）";
      fitBtn.setAttribute("aria-label", fitBtn.title);
    }
    if (fitIcon) fitIcon.setAttribute("href", FIT_ICON[state.fit]);
    if (fitLabel) fitLabel.textContent = FIT_SHORT[state.fit];
  }

  function setChrome(visible) {
    reader.classList.toggle("chrome-hidden", !visible);
  }

  function scheduleChromeHide() {
    clearTimeout(state.chromeTimer);
    if (state.mode === "vertical") return;
    state.chromeTimer = setTimeout(function () { setChrome(false); }, 2800);
  }

  /* 顶部主动加载上一章：滚轮继续上滑 / 触摸下拉超过阈值才触发，
     避免刚进入某章第一页时自动补载上一章 */
  var topTouchY = null;

  function onTopWheel(ev) {
    if (state.mode !== "vertical" || reader.hidden || state.zoom > 1) return;
    if (state.restoring || Date.now() < state.scrollLock || stage.scrollTop > 0) {
      state.topPull = 0;
      return;
    }
    var d = ev.deltaY;
    if (ev.deltaMode === 1) d *= 16;
    else if (ev.deltaMode === 2) d *= (stage.clientHeight || 800);
    if (d >= 0) { state.topPull = 0; return; }
    state.topPull += -d;
    if (state.topPull >= 140 && remoteNeighbour(-1)) {
      state.topPull = 0;
      remoteExtend(-1);
    }
  }

  function onTopTouchStart(ev) {
    topTouchY = ev.touches && ev.touches.length === 1 ? ev.touches[0].clientY : null;
  }

  function onTopTouchMove(ev) {
    if (state.mode !== "vertical" || reader.hidden || state.zoom > 1 || ev.touches.length !== 1) return;
    if (state.restoring || Date.now() < state.scrollLock || stage.scrollTop > 0) {
      topTouchY = ev.touches[0].clientY;
      state.topPull = 0;
      return;
    }
    if (topTouchY == null) { topTouchY = ev.touches[0].clientY; return; }
    var dy = ev.touches[0].clientY - topTouchY;
    if (dy <= 0) { state.topPull = 0; return; }
    state.topPull = dy;
    if (dy >= 90 && remoteNeighbour(-1)) {
      state.topPull = 0;
      topTouchY = ev.touches[0].clientY;
      remoteExtend(-1);
    }
  }

  function bindScroll() {
    stage.removeEventListener("scroll", onVerticalScroll);
    stage.removeEventListener("wheel", onTopWheel);
    stage.removeEventListener("touchstart", onTopTouchStart);
    stage.removeEventListener("touchmove", onTopTouchMove);
    if (state.mode === "vertical") {
      stage.addEventListener("scroll", onVerticalScroll, { passive: true });
      stage.addEventListener("wheel", onTopWheel, { passive: true });
      stage.addEventListener("touchstart", onTopTouchStart, { passive: true });
      stage.addEventListener("touchmove", onTopTouchMove, { passive: true });
    }
  }

  function resetZoom() {
    state.zoom = 1;
    reader.classList.remove("zoomed");
  }

  /* 双击放大：按 2x 扩展布局（不改 transform，滚动区域仍然完整） */
  function setZoom(zoom, point) {
    var rect = stage.getBoundingClientRect();
    var px = point ? point.x - rect.left : stage.clientWidth / 2;
    var py = point ? point.y - rect.top : stage.clientHeight / 2;
    var ratioX = (stage.scrollLeft + px) / Math.max(1, stage.scrollWidth);
    var ratioY = (stage.scrollTop + py) / Math.max(1, stage.scrollHeight);
    state.zoom = zoom;
    reader.classList.toggle("zoomed", zoom > 1);
    requestAnimationFrame(function () {
      stage.scrollLeft = ratioX * stage.scrollWidth - px;
      stage.scrollTop = ratioY * stage.scrollHeight - py;
    });
  }

  function toggleZoom(x, y) {
    if (!doubleTapEnabled()) return;
    if (state.zoom > 1) { resetZoom(); return; }
    /* 放大到图片原始分辨率（1:1 像素），双击再次还原 */
    setZoom(2, { x: x, y: y });
  }

  function renderPages() {
    clearPcDrag();
    resetZoom();
    applyMode();
    cancelJumpPin();
    netUnbindAll();
    pagesEl.innerHTML = "";
    pagesEl.style.flexDirection = "";
    pagesEl.style.transform = "";
    pagesEl.style.transition = "";
    pagesEl.classList.remove("dragging");
    stage.scrollTop = 0;
    stage.scrollLeft = 0;
    state.lastTop = null;
    state.topPull = 0;
    state.dragOffset = 0;
    /* 条漫模式且需要恢复进度时保持 restoring，直到 restoreVertical 校准完成，
       避免恢复过程中的滚动事件把页码重置为第一页并覆盖进度 */
    state.restoring = state.mode === "vertical" && state.index > 0;
    if (!state.data) return;
    var count = total();
    if (!count) {
      pagesEl.innerHTML = '<div class="page-fallback">没有可显示的页面</div>';
      updateBar();
      return;
    }
    if (state.mode === "vertical") {
      var frag = document.createDocumentFragment();
      for (var i = 0; i < count; i++) {
        var img = document.createElement("img");
        img.loading = "eager";
        img.decoding = "async";
        img.dataset.index = String(i);
        img.alt = "第 " + (i + 1) + " 页";
        netBind(img, i, false);
        frag.appendChild(img);
      }
      pagesEl.appendChild(frag);
      appendNextChapterCard();
      bindScroll();
      if (state.index > 0) {
        state.restoring = true;
        requestAnimationFrame(function () { restoreVertical(state.index); });
      }
    } else if (state.mode === "swipe") {
      bindScroll();
      var order = [];
      for (var s = 0; s < count; s++) order.push(s);
      /* RTL：DOM 反向排列，使第 1 页在最右侧 */
      if (state.direction === "rtl") order.reverse();
      var track = document.createDocumentFragment();
      order.forEach(function (idx) {
        var box = document.createElement("div");
        box.className = "swipe-page";
        box.dataset.index = String(idx);
        var im = document.createElement("img");
        im.loading = Math.abs(idx - state.index) < 3 ? "eager" : "lazy";
        im.decoding = "async";
        im.dataset.index = String(idx);
        im.alt = "第 " + (idx + 1) + " 页";
        netBind(im, idx, false);
        box.appendChild(im);
        track.appendChild(box);
      });
      pagesEl.appendChild(track);
      layoutSwipe(true);
    } else if (state.mode === "double") {
      bindScroll();
      var pairs = state.index % 2 === 0 ? [state.index, state.index + 1] : [state.index - 1, state.index];
      pairs.forEach(function (idx) {
        if (idx < 0 || idx >= count) return;
        var im = document.createElement("img");
        im.alt = "第 " + (idx + 1) + " 页";
        im.decoding = "async";
        im.dataset.index = String(idx);
        netBind(im, idx, false);
        pagesEl.appendChild(im);
      });
      if (state.direction === "rtl") pagesEl.style.flexDirection = "row-reverse";
    } else {
      bindScroll();
      var single = document.createElement("img");
      single.alt = "第 " + (state.index + 1) + " 页";
      single.dataset.index = String(state.index);
      netBind(single, state.index, false);
      pagesEl.appendChild(single);
    }
    updateBar();
    preload();
    if (state.kind === "remote") {
      syncRemoteChrome();
      /* 预加载策略：整话（默认）一次性排入全部页面；仅相邻页模式只加载视口附近。
         整话模式不再受 40 页上限限制，超大章节也按序排入（由 maxActive 并发限速）。 */
      if (netPreloadMode() === "window") {
        netEnsureWindow();
      } else {
        netEnqueueAll();
      }
    }
  }

  /* 条漫恢复进度：图片尚未加载时高度为 0，需要等目标页与上方页加载后反复校准 */
  function restoreVertical(index) {
    var target = pagesEl.querySelector('img[data-index="' + index + '"]');
    if (!target) { state.restoring = false; return; }
    var above = Array.prototype.slice.call(pagesEl.querySelectorAll("img")).filter(function (im) {
      return Number(im.dataset.index) < index;
    });
    var pending = above.filter(function (im) { return !im.complete; });
    var finished = false;
    function pin() {
      if (!pagesEl.contains(target)) return;
      target.scrollIntoView({ block: "start" });
    }
    function done() {
      if (finished) return;
      finished = true;
      pin();
      setTimeout(function () { state.restoring = false; }, 120);
    }
    var remaining = pending.length + (target.complete ? 0 : 1);
    function onLoad() {
      pin();
      remaining -= 1;
      if (remaining <= 0) done();
    }
    if (!target.complete) target.addEventListener("load", onLoad, { once: true });
    pending.forEach(function (im) { im.addEventListener("load", onLoad, { once: true }); });
    pin();
    setTimeout(done, 1200);
  }

  /* ---------------- 滑动模式：水平分页 + 惯性 + 吸附 ---------------- */

  function swipeWidth() {
    return Math.max(1, stage.clientWidth || pagesEl.clientWidth || 1);
  }

  /* RTL 时第 1 页放在最右侧，因此槽位与页码相反 */
  function swipeSlot(index) {
    var count = total();
    return state.direction === "rtl" ? Math.max(0, count - 1 - index) : index;
  }

  function layoutSwipe(instant, offset) {
    if (state.mode !== "swipe") return;
    var x = -swipeSlot(state.index) * swipeWidth() + (offset || 0);
    if (instant) {
      pagesEl.style.transition = "none";
      pagesEl.style.transform = "translate3d(" + x + "px,0,0)";
      void pagesEl.offsetWidth; /* 强制重排，保证下一次切换有动画起点 */
      pagesEl.style.transition = "";
    } else {
      pagesEl.style.transform = "translate3d(" + x + "px,0,0)";
    }
  }

  function snapBack() {
    state.dragOffset = 0;
    pagesEl.classList.remove("dragging");
    layoutSwipe(false);
  }

  function fallback(ev) {
    var img = ev.target;
    /* 源站偶发限流会返回 4xx，单页失败时自动重试，避免整章出现缺页 */
    var tries = Number(img.dataset.retry || 0);
    if (tries < 2) {
      img.dataset.retry = String(tries + 1);
      var src = String(img.currentSrc || img.src || "").replace(/([?&])r=\d+$/, "");
      setTimeout(function () {
        img.src = src + (src.indexOf("?") >= 0 ? "&" : "?") + "r=" + Date.now();
      }, 600 * (tries + 1));
      return;
    }
    img.style.display = "none";
    var host = state.mode === "swipe" && img.closest ? img.closest(".swipe-page") : pagesEl;
    if (host && !host.querySelector(".page-fallback")) {
      var tip = document.createElement("div");
      tip.className = "page-fallback";
      tip.textContent = "这一页加载失败，请检查网络或源配置。";
      host.appendChild(tip);
    }
  }

  function preload() {
    var count = total();
    [-2, -1, 1, 2].forEach(function (delta) {
      var i = state.index + delta;
      if (i < 0 || i >= count) return;
      if (state.kind === "remote") {
        netPrefetch(i);
        return;
      }
      var im = new Image();
      im.src = pageUrl(i);
    });
  }

  function updateBar() {
    var count = total();
    slider.max = String(Math.max(0, count - 1));
    slider.value = String(state.index);
    label.textContent = (state.index + 1) + " / " + Math.max(1, count);
    if (netRdFill) {
      var readPct = count ? ((state.index + 1) / count) * 100 : 0;
      netRdFill.style.width = readPct.toFixed(2) + "%";
    }
    if (progressFill) {
      var pct = count ? ((state.index + 1) / count) * 100 : 0;
      progressFill.style.width = pct.toFixed(2) + "%";
    }
  }

  function saveProgress() {
    if (!state.data || state.restoring) return;
    var page = state.index + 1;
    /* 同步更新内存中的页码，保证本次会话内“继续阅读”不会用到旧进度 */
    if (state.kind !== "remote") state.data.pageNo = page;
    clearTimeout(state.saveTimer);
    state.saveTimer = setTimeout(function () {
      state.saveTimer = null;
      writeProgress(page);
    }, 600);
  }

  function writeProgress(page) {
    if (state.kind === "remote" && state.remote) {
      var seg = remoteSegAt(page - 1) || remoteSegments()[0];
      if (!seg) return;
      var local = page - seg.start;
      try {
        localStorage.setItem(seg.progressKey || state.remote.progressKey, String(local));
      } catch (e) {}
      state.remote.chapterId = seg.id;
      if (typeof state.remote.recordLast === "function") {
        try {
          state.remote.recordLast({ id: seg.id, name: seg.name }, local);
        } catch (e) {}
      }
      return;
    }
    fetch("/api/books/" + state.bookId + "/progress", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ page: page })
    }).catch(function () {});
  }

  function goto(index, fromScroll) {
    var count = total();
    if (!count) return;
    index = Math.max(0, Math.min(count - 1, index));
    if (index === state.index && !fromScroll) {
      updateBar();
      return;
    }
    state.index = index;
    if (state.zoom > 1) resetZoom();
    if (state.kind === "remote") {
      netRefocus();
      syncRemoteChrome();
    }
    if (state.mode === "swipe") {
      layoutSwipe(false);
      updateBar();
      saveProgress();
      preload();
      return;
    }
    if (state.mode === "vertical") {
      var target = pagesEl.querySelector('img[data-index="' + index + '"]');
      if (target && !fromScroll) {
        /* 平滑滚动期间冻结“由滚动位置反推页码”，避免中途经过的页覆盖目标页 */
        state.scrollLock = Date.now() + 900;
        state.pendingJump = index;
        state.jumpUntil = Date.now() + 1800;
        target.scrollIntoView({ block: "start", behavior: "auto" });
        startJumpPin();
      }
      updateBar();
    } else {
      renderPages();
    }
    saveProgress();
  }

  /* 进度条跳页后，图片陆续加载会改变文档高度，导致目标页偏移；短暂钉住目标页位置 */
  function cancelJumpPin() {
    state.pendingJump = null;
    if (state.pinRaf) cancelAnimationFrame(state.pinRaf);
    state.pinRaf = 0;
  }

  function startJumpPin() {
    if (state.pinRaf) return;
    function step() {
      state.pinRaf = 0;
      if (state.pendingJump == null || state.mode !== "vertical" || reader.hidden) return;
      if (Date.now() > state.jumpUntil) {
        state.pendingJump = null;
        return;
      }
      var target = pagesEl.querySelector('img[data-index="' + state.pendingJump + '"]');
      if (!target) {
        state.pendingJump = null;
        return;
      }
      if (Math.abs(target.offsetTop - stage.scrollTop) > 6) {
        stage.scrollTop = target.offsetTop;
      }
      state.scrollLock = Math.max(state.scrollLock, Date.now() + 500);
      state.pinRaf = requestAnimationFrame(step);
    }
    state.pinRaf = requestAnimationFrame(step);
  }

  function next() {
    var step = state.mode === "double" ? 2 : 1;
    if (state.kind === "remote" && state.index + step >= total()) {
      /* 越界时先把下一章并入会话，再继续翻页 */
      remoteExtend(1).then(function (ok) {
        if (ok && state.index + step < total()) goto(state.index + step);
      });
      return;
    }
    goto(state.index + step);
  }
  function prev() {
    var step = state.mode === "double" ? 2 : 1;
    if (state.kind === "remote" && state.index - step < 0) {
      remoteExtend(-1).then(function (ok) {
        if (ok) goto(state.index - step);
      });
      return;
    }
    goto(state.index - step);
  }

  function onVerticalScroll() {
    if (state.restoring || Date.now() < state.scrollLock) return;
    var imgs = pagesEl.querySelectorAll("img");
    if (!imgs.length) return;
    var best = 0;
    var bestDist = Infinity;
    var mid = stage.scrollTop + stage.clientHeight * 0.3;
    imgs.forEach(function (img) {
      var dist = Math.abs(img.offsetTop - mid);
      if (dist < bestDist) { bestDist = dist; best = Number(img.dataset.index); }
    });
    if (best !== state.index) {
      state.index = best;
      updateBar();
      saveProgress();
      if (state.kind === "remote") netRefocus();
    }
    if (state.kind !== "remote") return;
    syncRemoteChrome();
    var top = stage.scrollTop;
    var lastTop = state.lastTop;
    state.lastTop = top;
    if (top > 0) state.topPull = 0;
    var seg = remoteSegAt(state.index);
    if (seg && seg.count) {
      var ratio = (state.index - seg.start + 1) / seg.count;
      if (ratio > 0.6) remotePrefetch(1);
      if (ratio < 0.35) remotePrefetch(-1);
    }
    /* 下滑到底自动接下一章；上一章只在“从下方滚回顶部”时补载，
       刚进入章节停在第一页不会被误触发（另可用顶部下拉手势主动加载） */
    if (top + stage.clientHeight >= stage.scrollHeight - 120 && remoteNeighbour(1)) {
      remoteExtend(1);
    } else if (top <= 0 && lastTop != null && lastTop > 120 && remoteNeighbour(-1)) {
      remoteExtend(-1);
    }
  }

  /* 模式切换：阅读器与设置页双向同步 */
  function setMode(mode, silent) {
    if (MODE_ORDER.indexOf(mode) < 0) return;
    if (mode === state.mode) {
      applyMode();
      return;
    }
    state.mode = mode;
    if (mode === "double") state.index = state.index - (state.index % 2);
    if (mode === "vertical" && state.fit === "height") {
      state.fit = "width";
      persistPreference("pageFit", "width");
    }
    renderPages();
    persistPreference("readingMode", mode);
    if (!silent) window.MB.toast("已切换：" + MODE_LABEL[mode]);
    scheduleChromeHide();
  }

  function setFit(fit) {
    if (FIT_ORDER.indexOf(fit) < 0) return;
    state.fit = fit;
    renderPages();
    persistPreference("pageFit", fit);
    window.MB.toast("页面适配：" + FIT_LABEL[fit]);
  }

  function persistPreference(key, value) {
    var boot = window.MB && window.MB.state && window.MB.state.boot;
    if (boot) {
      boot.settings = boot.settings || {};
      boot.settings[key] = value;
    }
    if (!window.MB || !window.MB.api) return;
    var body = {};
    body[key] = value;
    window.MB.api("/api/settings", { method: "PUT", body: body }).catch(function () {});
  }

  function showReader() {
    if (reader.hidden) {
      var current = location.hash.replace(/^#/, "");
      var isReader = current.indexOf("/read/") === 0 || current.indexOf("/netread") === 0;
      if (isReader) {
        /* 直接以阅读页地址打开（刷新 / 从书签进入）：沿用上次记录的来源页 */
        var saved = savedReturn();
        if (saved && (isReaderHash(state.returnHash) || !state.returnHash || state.returnHash === "#/home")) {
          state.returnHash = saved.hash;
          state.returnScroll = saved.scroll || 0;
        }
      } else {
        state.returnHash = current ? "#" + current : "#/home";
        state.returnScroll = window.scrollY || 0;
        rememberReturn();
      }
    }
    state.open = true;
    reader.hidden = false;
    document.body.classList.add("modal-open");
    document.body.style.overflow = "hidden";
    var prefs = settings();
    /* 滑动模式已合并单页浏览：单页/未配置一律按滑动单页处理 */
    state.mode = MODE_ORDER.indexOf(prefs.readingMode) >= 0 ? prefs.readingMode : "swipe";
    state.direction = prefs.direction === "rtl" ? "rtl" : "ltr";
    state.fit = FIT_ORDER.indexOf(prefs.pageFit) >= 0 ? prefs.pageFit : "width";
    /* 进入阅读时默认收起顶栏与底部操作栏，仅保留最底部进度滑块 */
    setChrome(false);
  }

  function doubleTapEnabled() {
    return settings().doubleTapZoom !== false;
  }

  async function open(bookId, page, reset) {
    if (!bookId) return;
    var previousBook = state.bookId;
    var wasRemote = state.kind === "remote";
    if (wasRemote) {
      netRemember();
      netStopTick();
      net.key = "";
      if (netPanel) netPanel.hidden = true;
    }
    showReader();
    state.kind = "local";
    state.remote = null;
    var needLoad = previousBook !== bookId || wasRemote || !state.data;
    if (needLoad) {
      titleEl.textContent = "加载中…";
      subEl.textContent = "";
      pagesEl.innerHTML = '<div class="page-fallback">正在加载页面…</div>';
      try {
        state.data = await window.MB.api("/api/books/" + bookId + "/pages");
        state.bookId = bookId;
      } catch (err) {
        titleEl.textContent = "无法打开";
        pagesEl.innerHTML = '<div class="page-fallback">无法打开：' + (err.message || "未知错误") + "</div>";
        return;
      }
    }
    var count = total();
    var saved = Number(page || 0);
    if (!saved && !reset) saved = Number(state.data.pageNo || 0);
    state.index = reset ? 0 : Math.max(0, Math.min(count - 1, saved > 0 ? saved - 1 : 0));
    titleEl.textContent = state.data.seriesName || state.data.name || "阅读";
    subEl.textContent = state.data.name + "，" + count + " 页";
    if (reset) resetProgress(bookId);
    renderPages();
    scheduleChromeHide();
  }

  /* 从头阅读：把服务端进度重置为第一页 */
  function resetProgress(bookId) {
    fetch("/api/books/" + bookId + "/progress", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ page: 1 })
    }).catch(function () {});
  }

  /* 网络漫画阅读：页面通过后端代理，进度保存在本地 */
  /* 以已加载章节段的首/尾为基准，取上一章或下一章 */
  function remoteNeighbour(step) {
    var remote = state.remote;
    if (!remote || !remote.chapters || !remote.segments || !remote.segments.length) return null;
    var list = remote.chapters;
    var segs = remote.segments;
    var anchor = step < 0 ? segs[0] : segs[segs.length - 1];
    var idx = -1;
    for (var i = 0; i < list.length; i++) {
      if (String(list[i].id) === String(anchor.id)) { idx = i; break; }
    }
    if (idx < 0) return null;
    var target = idx + step;
    if (target < 0 || target >= list.length) return null;
    return list[target];
  }

  /* 提前解析相邻章节元数据，并缓存首/尾几页，滚到边界时无需再等 */
  var remotePrefetched = {};

  function remotePrefetch(dir) {
    var remote = state.remote;
    if (!remote || !remote.resolveChapter || !remote.chapters || !remote.chapters.length) return;
    remote.prefetch = remote.prefetch || {};
    remote.pending = remote.pending || {};
    if (remote.pending[dir] || remote.prefetch[dir]) return;
    var chapter = remoteNeighbour(dir);
    if (!chapter) return;
    if (remote.segments.some(function (seg) { return String(seg.id) === String(chapter.id); })) return;
    remote.resolveChapter(chapter).then(function (meta) {
      if (state.remote !== remote || !meta || !meta.pageCount) return;
      var current = remoteNeighbour(dir);
      if (!current || String(current.id) !== String(chapter.id)) return;
      remote.prefetch[dir] = meta;
      remotePrefetchPages(meta, dir);
    }).catch(function () {});
  }

  function remotePrefetchPages(meta, dir) {
    if (!meta || !meta.pageCount || !meta.pageUrl || !meta.cacheKey) return;
    var n = Math.min(3, meta.pageCount);
    for (var i = 0; i < n; i++) {
      remotePrefetchPage(meta, dir < 0 ? meta.pageCount - n + i : i);
    }
  }

  function remotePrefetchPage(meta, pos) {
    var key = meta.cacheKey + "#" + pos;
    if (remotePrefetched[key]) return;
    remotePrefetched[key] = true;
    fetch(meta.pageUrl(pos))
      .then(function (res) {
        if (!res.ok) return null;
        var type = (res.headers.get("content-type") || "").toLowerCase();
        return type && type.indexOf("image/") !== 0 ? null : res.blob();
      })
      .then(function (blob) {
        if (blob && blob.size) netCachePut(meta.cacheKey, pos, blob, blob.size);
        else remotePrefetched[key] = false;
      })
      .catch(function () { remotePrefetched[key] = false; });
  }

  /* 把相邻章节并入当前阅读会话：dir=1 追加下一章，dir=-1 前插上一章 */
  function remoteApply(meta, dir) {
    var remote = state.remote;
    if (!remote || !meta || !meta.pageCount) return false;
    var seg = {
      id: meta.chapterId || "",
      name: meta.name || "",
      count: Number(meta.pageCount) || 0,
      start: 0,
      pageUrl: meta.pageUrl,
      cacheKey: meta.cacheKey,
      progressKey: meta.progressKey
    };
    if (!seg.count) return false;
    if (dir < 0) {
      remote.segments.unshift(seg);
      state.index += seg.count;
      state.scrollLock = Date.now() + 500;
    } else {
      remote.segments.push(seg);
    }
    net.hydrateToken += 1;
    net.queue = [];
    netBuildPages();
    renderPages();
    netHydrate();
    netUpdatePanel(true);
    /* 继续预读更远一章 */
    remotePrefetch(dir);
    remotePrefetch(-dir);
    return true;
  }

  function remoteExtend(dir) {
    var remote = state.remote;
    if (!remote || !remote.resolveChapter) return Promise.resolve(false);
    remote.pending = remote.pending || {};
    if (remote.pending[dir]) return remote.pending[dir];
    var chapter = remoteNeighbour(dir);
    if (!chapter) return Promise.resolve(false);
    var pre = remote.prefetch && remote.prefetch[dir];
    if (pre && String(pre.chapterId) === String(chapter.id)) {
      delete remote.prefetch[dir];
      return Promise.resolve(remoteApply(pre, dir));
    }
    var promise = Promise.resolve(remote.resolveChapter(chapter)).then(function (meta) {
      remote.pending[dir] = null;
      return remoteApply(meta, dir);
    }).catch(function () {
      remote.pending[dir] = null;
      return false;
    });
    remote.pending[dir] = promise;
    return promise;
  }

  /* 标题与页码跟随当前所处章节 */
  function syncRemoteChrome() {
    if (state.kind !== "remote" || !state.remote) return;
    var seg = remoteSegAt(state.index);
    if (!seg) return;
    state.remote.chapterId = seg.id;
    var title = seg.name || state.remote.comicTitle || "网络漫画";
    if (titleEl.textContent !== title) titleEl.textContent = title;
    var sub = (state.remote.comicTitle ? state.remote.comicTitle + "，" : "") +
      (state.index - seg.start + 1) + " / " + seg.count;
    if (subEl.textContent !== sub) subEl.textContent = sub;
  }

  function appendNextChapterCard() {
    if (state.kind !== "remote") return;
    if (remoteNeighbour(1)) return; /* 还有下一章：滚动到底自动衔接 */
    var tip = document.createElement("div");
    tip.className = "chapter-next";
    tip.textContent = "已到最后一章";
    pagesEl.appendChild(tip);
  }

  function openRemote(meta) {
    if (!meta) {
      window.MB.toast("没有可阅读的页面", "error");
      return;
    }
    /* 页数未知时立即打开阅读器，后台解析页面列表，避免点章节后干等 */
    if (!meta.pageCount) {
      if (!meta.resolveChapter || !meta.chapter) {
        window.MB.toast("没有可阅读的页面", "error");
        return;
      }
      /* 点击另一章时直接接管上一次未完成的解析，避免“点了没反应” */
      var token = (state.remoteToken || 0) + 1;
      state.remoteToken = token;
      state.remoteLoading = true;
      showReader();
      state.kind = "remote";
      state.remote = null;
      titleEl.textContent = meta.name || meta.title || "网络漫画";
      subEl.textContent = "正在获取章节页面…";
      pagesEl.innerHTML = '<div class="page-fallback">正在解析章节页面…</div>';
      var tip = pagesEl.firstChild;
      var slowTimer = setTimeout(function () {
        if (token !== state.remoteToken || !tip) return;
        tip.textContent = "站点响应较慢，仍在解析章节页面…（可直接关闭阅读器返回）";
      }, 8000);
      meta.resolveChapter(meta.chapter).then(function (real) {
        clearTimeout(slowTimer);
        if (token !== state.remoteToken) return;
        state.remoteLoading = false;
        if (!real || !real.pageCount) {
          var reason = window.__mbPageError || "该章节暂无可用页面";
          pagesEl.innerHTML = '<div class="page-fallback"></div>';
          pagesEl.firstChild.textContent = reason;
          window.MB.toast(reason, "error");
          return;
        }
        openRemote(real);
      }).catch(function (err) {
        clearTimeout(slowTimer);
        if (token !== state.remoteToken) return;
        state.remoteLoading = false;
        pagesEl.innerHTML = '<div class="page-fallback">页面解析失败，请返回重试</div>';
        window.MB.toast((err && err.message) || "页面解析失败", "error");
      });
      return;
    }
    state.remoteLoading = false;
    state.remoteToken = (state.remoteToken || 0) + 1;
    remotePrefetched = {};
    showReader();
    state.kind = "remote";
    state.data = { pageCount: Number(meta.pageCount) };
    var baseCount = Number(meta.pageCount) || 0;
    state.remote = {
      title: meta.name || meta.title || "网络漫画",
      comicTitle: meta.title || "",
      chapterId: meta.chapterId || "",
      pageCount: baseCount,
      pageUrl: meta.pageUrl,
      cacheKey: meta.cacheKey || "",
      progressKey: meta.progressKey || ("mb.net.progress." + (meta.chapterId || "")),
      chapters: meta.chapters || [],
      resolveChapter: meta.resolveChapter || null,
      recordLast: meta.recordLast || null,
      pending: {},
      prefetch: {},
      segments: [{
        id: meta.chapterId || "",
        name: meta.name || meta.title || "网络漫画",
        count: baseCount,
        start: 0,
        pageUrl: meta.pageUrl,
        cacheKey: meta.cacheKey || "",
        progressKey: meta.progressKey || ("mb.net.progress." + (meta.chapterId || ""))
      }]
    };
    if (pendingRemoteChapters) {
      state.remote.chapters = pendingRemoteChapters;
      pendingRemoteChapters = null;
    }
    var saved = Number(meta.page || 0);
    if (!saved) {
      try {
        saved = Number(localStorage.getItem(state.remote.progressKey) || 0);
      } catch (e) {
        saved = 0;
      }
    }
    state.index = Math.max(0, Math.min(total() - 1, saved > 0 ? saved - 1 : 0));
    titleEl.textContent = state.remote.title;
    subEl.textContent = (state.remote.comicTitle ? state.remote.comicTitle + "，" : "") + total() + " 页";
    netReset();
    netCacheSweep(false);
    renderPages();
    netStartTick();
    scheduleChromeHide();
    /* Suwayomi 式预读：进入章节后即解析相邻章并缓存边界页面 */
    remotePrefetch(1);
    remotePrefetch(-1);
  }

  /* 路由后台补齐章节列表后调用：更新相邻章依据并立即预读 */
  var pendingRemoteChapters = null;
  function updateRemoteChapters(list) {
    var remote = state.remote;
    if (!remote) { pendingRemoteChapters = list || []; return; }
    remote.chapters = list || [];
    remote.prefetch = {};
    remotePrefetch(1);
    remotePrefetch(-1);
  }

  function setReturn(hash, scroll) {
    if (hash) state.returnHash = hash;
    state.returnScroll = typeof scroll === "number" && scroll > 0 ? scroll : 0;
    rememberReturn();
  }

  /* 退出位置记忆：刷新页面后仍能回到进入阅读器之前的页面 */
  var RETURN_KEY = "mb.reader.return";

  function rememberReturn() {
    try {
      sessionStorage.setItem(RETURN_KEY, JSON.stringify({
        hash: state.returnHash || "",
        scroll: state.returnScroll || 0
      }));
    } catch (e) {}
  }

  function savedReturn() {
    try {
      var raw = sessionStorage.getItem(RETURN_KEY);
      var data = raw ? JSON.parse(raw) : null;
      if (data && typeof data.hash === "string" && data.hash) return data;
    } catch (e) {}
    return null;
  }

  function isReaderHash(hash) {
    var value = String(hash || "").replace(/^#/, "");
    return value.indexOf("/read/") === 0 || value.indexOf("/netread") === 0;
  }

  /* 关闭阅读器：用 replaceState 退出阅读页，不再额外压入一条历史记录，
     否则浏览器返回键会重新进入阅读器（表现为关不掉、卡住）。 */
  function leaveReaderHash(target) {
    var current = location.hash || "";
    if (current === target) return;
    if (isReaderHash(current)) {
      try {
        history.replaceState(null, "", target);
        window.dispatchEvent(new Event("hashchange"));
        return;
      } catch (e) {}
    }
    location.hash = target;
  }

  function close(silent) {
    if (!state.open && reader.hidden) return;
    clearPcDrag();
    state.remoteLoading = false;
    state.remoteToken = (state.remoteToken || 0) + 1;
    remotePrefetched = {};
    netRemember();
    netStopTick();
    netAbortPending();
    net.hydrateToken += 1;
    if (netPanel) netPanel.hidden = true;
    /* 关闭时立即落盘当前页码，确保“继续阅读”和“已读”标记及时更新 */
    if (state.saveTimer) {
      clearTimeout(state.saveTimer);
      state.saveTimer = null;
    }
    if (!state.restoring) writeProgress(state.index + 1);
    state.open = false;
    reader.hidden = true;
    resetZoom();
    document.body.classList.remove("modal-open");
    document.body.style.overflow = "";
    stage.removeEventListener("scroll", onVerticalScroll);
    if (!silent) {
      var target = state.returnHash || "#/home";
      if (isReaderHash(target)) target = "#/home";
      window.__mbRestoreScroll = state.returnScroll || 0;
      leaveReaderHash(target);
    }
  }

  function bind() {
    document.getElementById("readerClose").addEventListener("click", function () { close(false); });
    document.getElementById("readerBack").addEventListener("click", function () { close(false); });
    document.getElementById("prevPage").addEventListener("click", prev);
    document.getElementById("nextPage").addEventListener("click", next);

    if (modeBtn) {
      modeBtn.addEventListener("click", function () {
        var nextMode = MODE_ORDER[(MODE_ORDER.indexOf(state.mode) + 1) % MODE_ORDER.length];
        setMode(nextMode);
      });
    }

    if (fitBtn) {
      fitBtn.addEventListener("click", function () {
        var nextFit = FIT_ORDER[(FIT_ORDER.indexOf(state.fit) + 1) % FIT_ORDER.length];
        setFit(nextFit);
      });
    }

    slider.addEventListener("input", function (ev) { goto(Number(ev.target.value)); });

    if (netRetryBtn) {
      netRetryBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        netRetryAll();
      });
    }

    document.addEventListener("keydown", function (ev) {
      if (reader.hidden) return;
      if (ev.key === "Escape") { close(false); return; }
      if (ev.key === "ArrowRight" || ev.key === "ArrowDown") { ev.preventDefault(); state.direction === "rtl" ? prev() : next(); }
      if (ev.key === "ArrowLeft" || ev.key === "ArrowUp") { ev.preventDefault(); state.direction === "rtl" ? next() : prev(); }
      if (ev.key === " " || ev.key === "PageDown") { ev.preventDefault(); next(); }
      if (ev.key === "PageUp") { ev.preventDefault(); prev(); }
      if (ev.key === "1") setMode("vertical");
      if (ev.key === "2") setMode("double");
      if (ev.key === "3") setMode("swipe");
      if (ev.key === "f") {
        if (!document.fullscreenElement) document.documentElement.requestFullscreen().catch(function () {});
        else document.exitFullscreen().catch(function () {});
      }
    });

    /* 长按业务逻辑：切换工具栏，不弹出系统菜单 */
    document.addEventListener("longpress", function (ev) {
      if (reader.hidden || (pcDrag && pcDrag.moved)) return;
      var target = ev.detail && ev.detail.target;
      if (!target) return;
      if (target === stage || target === pagesEl || pagesEl.contains(target)) {
        clearTimeout(state.chromeTimer);
        setChrome(reader.classList.contains("chrome-hidden"));
      }
    });

    /* 单击延迟 260ms，用于区分双击放大；双击仅放大/还原，不翻页 */
    var tapTimer = null;
    var lastTapTime = 0;

    function singleTap(x, y) {
      if (state.zoom > 1) return; /* 放大状态下单击仅用于拖动查看 */
      if (state.mode === "vertical") {
        clearTimeout(state.chromeTimer);
        setChrome(reader.classList.contains("chrome-hidden"));
        scheduleChromeHide();
        return;
      }
      var rect = stage.getBoundingClientRect();
      var ratio = (x - rect.left) / rect.width;
      if (ratio < 0.32) { state.direction === "rtl" ? next() : prev(); }
      else if (ratio > 0.68) { state.direction === "rtl" ? prev() : next(); }
      else {
        clearTimeout(state.chromeTimer);
        setChrome(reader.classList.contains("chrome-hidden"));
        scheduleChromeHide();
      }
    }

    stage.addEventListener("click", function (ev) {
      /* PC 抓手拖拽 / 边缘返回手势结束后，抑制随之产生的 click，避免误翻页或误放大 */
      if (Date.now() < (state.pcClickBlock || 0)) return;
      if (state.mode === "swipe" && Date.now() < (state.tapBlock || 0)) return;
      if (!(ev.target.tagName === "IMG" || ev.target === stage || ev.target === pagesEl || ev.target.classList.contains("swipe-page"))) return;
      var now = Date.now();
      if (tapTimer && now - lastTapTime < 340) {
        clearTimeout(tapTimer);
        tapTimer = null;
        lastTapTime = 0;
        if (doubleTapEnabled()) { toggleZoom(ev.clientX, ev.clientY); return; }
        if (state.mode === "swipe") { singleTap(ev.clientX, ev.clientY); return; }
        return;
      }
      lastTapTime = now;
      var x = ev.clientX;
      var y = ev.clientY;
      tapTimer = setTimeout(function () {
        tapTimer = null;
        singleTap(x, y);
      }, 260);
    });

    var touchX = null;
    var touchY = null;
    stage.addEventListener("touchstart", function (ev) {
      if (state.mode === "vertical") cancelJumpPin();
      if (ev.touches.length === 1) {
        touchX = ev.touches[0].clientX;
        touchY = ev.touches[0].clientY;
      }
    }, { passive: true });
    stage.addEventListener("touchend", function (ev) {
      if (touchX == null || state.mode === "vertical" || state.mode === "swipe" || state.zoom > 1) return;
      var dx = ev.changedTouches[0].clientX - touchX;
      var dy = Math.abs(ev.changedTouches[0].clientY - touchY);
      if (Math.abs(dx) > 45 && dy < 60) { dx < 0 ? next() : prev(); }
      touchX = null;
    }, { passive: true });

    /* ---------------- 滑动模式手势：指针拖动（触摸 / 鼠标）+ 滚轮 ---------------- */

    var drag = null;

    function onPointerDown(ev) {
      if (reader.hidden) return;
      if (ev.pointerType === "mouse" && ev.button !== 0) return;
      var rect = stage.getBoundingClientRect();
      var fromLeft = ev.clientX - rect.left;

      /* PC 鼠标：从左侧边缘起手 -> 全面屏返回手势（往右拖返回上一页） */
      if (ev.pointerType === "mouse" && fromLeft >= 0 && fromLeft <= PC_EDGE) {
        pcDrag = {
          id: ev.pointerId, kind: "back", axis: "",
          x0: ev.clientX, y0: ev.clientY,
          top0: 0, left0: 0, host: stage,
          moved: false, ready: false
        };
        var hint = ensureEdgeHint();
        hint.classList.add("active");
        hint.style.width = "0px";
        try { stage.setPointerCapture(ev.pointerId); } catch (e) {}
        return;
      }

      /* PC 鼠标：按住图片拖动 -> 抓手式滚动（条漫 / 放大后的原图） */
      if (ev.pointerType === "mouse" && (state.mode !== "swipe" || state.zoom > 1)) {
        var host = pcScrollHost();
        pcDrag = {
          id: ev.pointerId, kind: "pan", axis: "pan",
          x0: ev.clientX, y0: ev.clientY,
          top0: host.scrollTop, left0: host.scrollLeft, host: host,
          moved: false, ready: false
        };
        try { stage.setPointerCapture(ev.pointerId); } catch (e) {}
        return;
      }

      /* 滑动模式：水平拖拽翻页（触摸 / 鼠标） */
      if (state.mode !== "swipe") return;
      if (state.zoom > 1) return; /* 原始尺寸放大时交给抓手平移 */
      drag = {
        id: ev.pointerId,
        startX: ev.clientX, startY: ev.clientY,
        lastX: ev.clientX, lastT: Date.now(),
        vx: 0, moved: false
      };
      state.dragOffset = 0;
      pagesEl.classList.add("dragging");
    }

    function onPcMove(ev) {
      var d = pcDrag;
      if (!d || ev.pointerId !== d.id) return;
      var dx = ev.clientX - d.x0;
      var dy = ev.clientY - d.y0;
      if (!d.moved && Math.abs(dx) + Math.abs(dy) < PC_DRAG_MIN) return;

      /* 边缘起手先判主方向：垂直下滑改为普通抓手滚动，避免误触发返回 */
      if (d.kind === "back" && !d.axis) {
        if (Math.abs(dx) + Math.abs(dy) < 8) return;
        if (dx > 0 && Math.abs(dx) >= Math.abs(dy) * 0.8) {
          d.axis = "back";
        } else {
          d.kind = "pan";
          d.axis = "pan";
          d.host = pcScrollHost();
          d.top0 = d.host.scrollTop;
          d.left0 = d.host.scrollLeft;
          var h = ensureEdgeHint();
          h.classList.remove("active", "ready");
          h.style.width = "";
        }
      }
      if (!d.moved) {
        d.moved = true;
        cancelJumpPin();
      }

      if (d.kind === "back") {
        var right = Math.max(0, dx);
        var hint = ensureEdgeHint();
        hint.style.width = Math.min(right, window.innerWidth * 0.34) + "px";
        d.ready = right >= PC_BACK_DIST;
        hint.classList.toggle("ready", d.ready);
      } else {
        reader.classList.add("is-dragging");
        d.host.scrollTop = d.top0 - dy;
        d.host.scrollLeft = d.left0 - dx;
      }
      if (ev.cancelable) ev.preventDefault();
    }

    function onPcUp(ev) {
      var d = pcDrag;
      if (!d || ev.pointerId !== d.id) return;
      var goBack = ev.type !== "pointercancel" && d.kind === "back" && d.axis === "back" && d.ready;
      var moved = d.moved;
      clearPcDrag();
      try { stage.releasePointerCapture(ev.pointerId); } catch (e) {}
      /* 拖动结束后屏蔽随后产生的 click，避免误翻页 / 误放大 */
      if (moved) state.pcClickBlock = Date.now() + 350;
      if (goBack) close(false);
    }

    function onPointerMove(ev) {
      if (pcDrag && ev.pointerId === pcDrag.id) { onPcMove(ev); return; }
      if (!drag || ev.pointerId !== drag.id) return;
      var dx = ev.clientX - drag.startX;
      var dy = ev.clientY - drag.startY;
      if (!drag.moved && Math.abs(dx) + Math.abs(dy) < 6) return;
      if (!drag.moved) {
        drag.moved = true;
        try { stage.setPointerCapture(ev.pointerId); } catch (e) {}
      }
      var now = Date.now();
      var dt = Math.max(1, now - drag.lastT);
      drag.vx = (ev.clientX - drag.lastX) / dt * 1000;
      drag.lastX = ev.clientX;
      drag.lastT = now;
      /* 水平优先，垂直拖动同样映射为翻页 */
      var offset = Math.abs(dx) >= Math.abs(dy) ? dx : dy;
      var slot = swipeSlot(state.index);
      var count = total();
      if ((slot <= 0 && offset > 0) || (slot >= count - 1 && offset < 0)) offset *= 0.35;
      state.dragOffset = offset;
      layoutSwipe(false, offset);
      if (ev.cancelable) ev.preventDefault();
    }

    function onPointerUp(ev) {
      if (pcDrag && ev.pointerId === pcDrag.id) { onPcUp(ev); return; }
      if (!drag || ev.pointerId !== drag.id) return;
      var dx = ev.clientX - drag.startX;
      var dy = ev.clientY - drag.startY;
      var vx = drag.vx;
      var moved = drag.moved;
      drag = null;
      pagesEl.classList.remove("dragging");
      state.dragOffset = 0;
      if (!moved || ev.type === "pointercancel") {
        if (moved) snapBack();
        return;
      }
      var horizontal = Math.abs(dx) >= Math.abs(dy);
      var delta = horizontal ? dx : dy;
      var velocity = horizontal ? vx : 0;
      /* 前进方向：LTR 左滑 / RTL 右滑；垂直上滑 */
      var forward = horizontal ? -delta * (state.direction === "rtl" ? -1 : 1) : -delta;
      var threshold = Math.min(110, swipeWidth() * 0.16);
      /* 每次手势只吸附到相邻的完整单页，保证分页对齐可预期 */
      var step = (Math.abs(velocity) > 650 || Math.abs(delta) > threshold) ? (forward > 0 ? 1 : -1) : 0;
      var count = total();
      var target = Math.max(0, Math.min(count - 1, state.index + step));
      if (step && target !== state.index) goto(target);
      else snapBack();
      /* 拖动结束后短暂屏蔽点击，避免误触发单页翻页 */
      state.tapBlock = Date.now() + 260;
    }

    stage.addEventListener("pointerdown", onPointerDown);
    stage.addEventListener("pointermove", onPointerMove);
    stage.addEventListener("pointerup", onPointerUp);
    stage.addEventListener("pointercancel", onPointerUp);
    /* 禁止浏览器把图片拖成幽灵图，保证 PC 抓手拖拽手感 */
    stage.addEventListener("dragstart", function (ev) { ev.preventDefault(); });

    function onWheel(ev) {
      if (state.mode !== "swipe" || reader.hidden) return;
      if (state.zoom > 1) return; /* 放大时允许滚动查看原图细节 */
      ev.preventDefault();
      var dx = ev.deltaX;
      var dy = ev.deltaY;
      var d = Math.abs(dx) > Math.abs(dy) ? dx : dy;
      if (!d) return;
      if (ev.deltaMode === 1) d *= 16;
      else if (ev.deltaMode === 2) d *= (stage.clientHeight || 800);
      var now = Date.now();
      state.wheelAcc += d;
      clearTimeout(state.wheelTimer);
      state.wheelTimer = setTimeout(function () { state.wheelAcc = 0; }, 260);
      if (now < state.wheelAt) return;
      if (Math.abs(state.wheelAcc) < 24) return;
      var step = state.wheelAcc > 0 ? 1 : -1;
      state.wheelAcc = 0;
      state.wheelAt = now + 300;
      var count = total();
      var target = Math.max(0, Math.min(count - 1, state.index + step));
      if (target !== state.index) goto(target);
    }

    stage.addEventListener("wheel", onWheel, { passive: false });
    stage.addEventListener("wheel", function () {
      if (state.mode === "vertical") cancelJumpPin();
    }, { passive: true });

    window.addEventListener("resize", function () {
      if (state.mode === "swipe" && !reader.hidden) layoutSwipe(true);
    });
  }

  window.MBReader = {
    open: open,
    openRemote: openRemote,
    updateRemoteChapters: updateRemoteChapters,
    close: close,
    setMode: setMode,
    setReturn: setReturn,
    isOpen: function () { return state.open; },
    returnScroll: function () { return state.returnScroll || 0; }
  };
  bind();
})();
