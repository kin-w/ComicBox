/* 漫匣 ComicBox — 界面多语言
   语言包是 language 文件夹里的独立 JSON（与 rules 规则源同样可直接编辑）：
     data/language/*.json 优先，其次项目 language/*.json
   词典以简体中文原文为键，简体中文为内置默认语言：源码里的中文原文即界面文案，
   语言包只提供「中文 → 目标语言」的映射，缺失的条目自动回退中文。 */
(function () {
  "use strict";

  var DEFAULT_CODE = "zh-CN";
  var STORAGE_KEY = "comicbox.locale";

  var LANGS = [];       /* [{ code, label, htmlLang, order }]，由 /api/languages 填充 */
  var dict = {};        /* 中文原文 -> 译文 */
  var rules = [];       /* [[RegExp, 替换串], ...] 处理带变量的句子 */
  var lang = "";
  var ready = null;     /* init() 的 Promise，重复调用返回同一个 */

  var SKIP_TAGS = { SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEXTAREA: 1 };
  var CJK = /[\u4e00-\u9fff]/;

  var ALIAS = {
    "zh": "zh-CN", "zh-cn": "zh-CN", "zh-hans": "zh-CN", "zh-sg": "zh-CN", "zh-my": "zh-CN",
    "zh-tw": "zh-TW", "zh-hant": "zh-TW",
    "zh-hk": "zh-HK", "zh-mo": "zh-HK"
  };

  function known(code) {
    for (var i = 0; i < LANGS.length; i++) {
      if (LANGS[i].code.toLowerCase() === code.toLowerCase()) return LANGS[i].code;
    }
    return "";
  }

  /* 把各种写法（zh-HK / en-US / EN）收敛到语言包里的 code */
  function normalize(code) {
    var raw = String(code || "").trim();
    if (!raw) return "";
    var hit = known(raw);
    if (hit) return hit;
    var low = raw.toLowerCase();
    if (ALIAS[low]) return known(ALIAS[low]) || ALIAS[low];
    var head = low.split(/[-_]/)[0];
    if (ALIAS[head]) return known(ALIAS[head]) || ALIAS[head];
    hit = known(head);
    if (hit) return hit;
    for (var i = 0; i < LANGS.length; i++) {
      if (LANGS[i].code.toLowerCase().split("-")[0] === head) return LANGS[i].code;
    }
    return "";
  }

  function stored() {
    try { return localStorage.getItem(STORAGE_KEY) || ""; } catch (e) { return ""; }
  }

  function detected() {
    return (navigator.languages && navigator.languages[0]) || navigator.language || "";
  }

  /* 选择顺序：本地选择 → 服务端设置（由 app.js 传入） → 浏览器语言 → 默认 */
  function pick(serverLocale) {
    var code = normalize(stored()) || normalize(serverLocale) || normalize(detected());
    return code || DEFAULT_CODE;
  }

  /* 规则匹配：先翻译捕获组里的中文（「当前：全部书库」「上次扫描 3 分钟前」这类拼接），再按 $1 $2 替换 */
  function applyRule(rule, text, depth) {
    var m = rule[0].exec(text);
    if (!m) return null;
    var out = rule[1];
    for (var gi = m.length - 1; gi >= 1; gi--) {
      var raw = m[gi];
      var hit = raw;
      if (Object.prototype.hasOwnProperty.call(dict, raw)) {
        hit = dict[raw];
      } else if (depth < 2) {
        var nested = lookup(raw, depth + 1);
        if (nested != null) hit = nested;
      }
      out = out.split("$" + gi).join(hit);
    }
    return out;
  }

  function lookup(text, depth) {
    if (Object.prototype.hasOwnProperty.call(dict, text)) return dict[text];
    for (var i = 0; i < rules.length; i++) {
      var out = applyRule(rules[i], text, depth || 0);
      if (out != null) return out;
    }
    return null;
  }

  function translate(text) {
    if (!text || !CJK.test(text)) return null;
    if (!lang || lang === DEFAULT_CODE) return null;
    if (!Object.keys(dict).length && !rules.length) return null;
    var lead = text.match(/^\s*/)[0];
    var tail = text.match(/\s*$/)[0];
    var core = text.slice(lead.length, text.length - tail.length);
    if (!core) return null;
    var out = lookup(core);
    if (out == null) return null;
    return lead + out + tail;
  }

  /* t("共 {n} 个系列", { n: 3 }) —— 模板里带变量的句子，走词典或规则后再插值 */
  function t(text, vars) {
    var out = translate(text);
    if (out == null) out = text;
    if (vars) {
      out = out.replace(/\{(\w+)\}/g, function (all, key) {
        return vars[key] != null ? String(vars[key]) : all;
      });
    }
    return out;
  }

  function localizeText(node) {
    var out = translate(node.nodeValue);
    if (out != null && out !== node.nodeValue) node.nodeValue = out;
  }

  function localizeAttrs(root) {
    if (!root.querySelectorAll) return;
    var els = [];
    if (root.nodeType === 1) els.push(root);
    var found = root.querySelectorAll("[title],[placeholder],[aria-label]");
    for (var i = 0; i < found.length; i++) els.push(found[i]);
    els.forEach(function (el) {
      ["title", "placeholder", "aria-label"].forEach(function (attr) {
        var raw = el.getAttribute(attr);
        if (!raw) return;
        var out = translate(raw);
        if (out != null && out !== raw) el.setAttribute(attr, out);
      });
    });
  }

  function localize(root) {
    if (!root || !lang || lang === DEFAULT_CODE) return;
    if (root.nodeType === 3) { localizeText(root); return; }
    if (root.nodeType !== 1 && root.nodeType !== 9) return;
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode: function (node) {
        var parent = node.parentNode;
        if (!parent || SKIP_TAGS[parent.nodeName]) return NodeFilter.FILTER_REJECT;
        if (!node.nodeValue || !CJK.test(node.nodeValue)) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      }
    });
    var node;
    while ((node = walker.nextNode())) localizeText(node);
    localizeAttrs(root);
  }

  /* 动态插入的内容（弹窗、toast、追加卡片）自动补翻 */
  function observe() {
    if (!window.MutationObserver || !lang || lang === DEFAULT_CODE) return;
    var pending = [];
    var scheduled = false;
    function flush() {
      scheduled = false;
      var nodes = pending;
      pending = [];
      nodes.forEach(function (node) {
        if (node.isConnected) localize(node);
      });
    }
    var observer = new MutationObserver(function (mutations) {
      if (!lang || lang === DEFAULT_CODE) return;
      mutations.forEach(function (m) {
        Array.prototype.forEach.call(m.addedNodes || [], function (node) {
          if (node.nodeType === 1 || node.nodeType === 3) pending.push(node);
        });
      });
      if (!pending.length || scheduled) return;
      scheduled = true;
      requestAnimationFrame(flush);
    });
    observer.observe(document.body, { childList: true, subtree: true });
  }

  function htmlLangOf(code) {
    var hit = LANGS.filter(function (l) { return l.code === code; })[0];
    return hit && hit.htmlLang ? hit.htmlLang : code;
  }

  function applyDocument() {
    document.documentElement.setAttribute("lang", htmlLangOf(lang || DEFAULT_CODE));
    if (!lang || lang === DEFAULT_CODE) return;
    localize(document.body);
    var out = translate(document.title);
    if (out) document.title = out;
  }

  function getJSON(url) {
    return fetch(url, { headers: { Accept: "application/json" }, credentials: "same-origin" })
      .then(function (res) { return res.ok ? res.json() : null; })
      .catch(function () { return null; });
  }

  /* 列表保持同一个数组引用，app.js 里缓存的 MBLang.LANGS 才能实时生效 */
  function setLangs(list) {
    LANGS.length = 0;
    (list || []).forEach(function (item) { LANGS.push(item); });
  }

  /* 加载某个语言的 JSON：strings 进词典，rules 编译成正则 */
  function loadPack(code) {
    var target = normalize(code) || DEFAULT_CODE;
    return getJSON("/api/languages/" + encodeURIComponent(target)).then(function (data) {
      if (!data) {
        /* 语言包缺失：回退到内置简体中文 */
        lang = DEFAULT_CODE;
        dict = {};
        rules = [];
        applyDocument();
        return lang;
      }
      lang = known(data.code) || data.code;
      dict = data.strings || {};
      var list = (data.rules || []).map(function (pair) {
        try { return [new RegExp(pair[0]), pair[1]]; } catch (e) { return null; }
      }).filter(Boolean);
      /* 带固定前缀的规则优先（「扫描中 3 系列，12 本」不能被「(.+) 本」抢走） */
      var fixed = [], wild = [];
      list.forEach(function (r) {
        (r[0].source.indexOf("^(.+)") === 0 ? wild : fixed).push(r);
      });
      rules = fixed.concat(wild);
      applyDocument();
      return lang;
    });
  }

  /* boot 里 await 一次：拿到语言列表 + 当前语言包，再渲染页面 */
  function init(opts) {
    if (ready) return ready;
    lang = DEFAULT_CODE; /* 加载完成前保持中文原文 */
    ready = getJSON("/api/languages")
      .then(function (data) {
        if (data && data.languages && data.languages.length) setLangs(data.languages);
        if (data && data.default) DEFAULT_CODE = data.default;
        if (!LANGS.length) setLangs([{ code: DEFAULT_CODE, label: "简体中文", htmlLang: "zh-CN", order: 0 }]);
        return loadPack(pick(opts && opts.locale));
      })
      .catch(function () {
        if (!LANGS.length) setLangs([{ code: DEFAULT_CODE, label: "简体中文", htmlLang: "zh-CN", order: 0 }]);
        return lang;
      });
    return ready;
  }

  function setLang(code, opts) {
    var next = normalize(code) || DEFAULT_CODE;
    try { localStorage.setItem(STORAGE_KEY, next); } catch (e) { /* 隐私模式忽略 */ }
    if (opts && opts.silent) { lang = next; return ready || Promise.resolve(next); }
    if (opts && opts.reload === false) return loadPack(next);
    /* 已翻译过的文本无法还原，最稳妥的方式是重载页面 */
    location.reload();
    return ready || Promise.resolve(next);
  }

  function current() { return lang || DEFAULT_CODE; }

  function label(code) {
    var found = LANGS.filter(function (l) { return l.code === code; })[0];
    return found ? found.label : code;
  }

  function languages() { return LANGS; }

  lang = normalize(stored()) || "";

  window.MBLang = {
    LANGS: LANGS,
    languages: languages,
    init: init,
    loadPack: loadPack,
    t: t,
    translate: translate,
    localize: localize,
    applyDocument: applyDocument,
    observe: observe,
    setLang: setLang,
    lang: current,
    label: label
  };
})();
