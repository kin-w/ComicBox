/* 主题：立即应用 + 圆形扩散切换（View Transitions，降级为变量过渡） */
(function () {
  var KEY = "comicbox.theme";
  var mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function mode() {
    try { return localStorage.getItem(KEY) || "system"; } catch (e) { return "system"; }
  }
  function resolved(m) {
    if (m === "dark" || m === "light") return m;
    return mq && mq.matches ? "dark" : "light";
  }
  function apply(m) {
    var theme = resolved(m);
    var root = document.documentElement;
    root.dataset.theme = theme;
    root.dataset.themeMode = m;
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", theme === "dark" ? "#0b0c12" : "#f5f5fa");
  }

  apply(mode());
  if (mq && mq.addEventListener) {
    mq.addEventListener("change", function () { if (mode() === "system") apply("system"); });
  }

  function set(m, evt) {
    var next = resolved(m);
    var commit = function () {
      try { localStorage.setItem(KEY, m); } catch (e) {}
      apply(m);
    };
    var x = evt && typeof evt.clientX === "number" ? evt.clientX : window.innerWidth / 2;
    var y = evt && typeof evt.clientY === "number" ? evt.clientY : 64;
    if (!document.startViewTransition) {
      var root = document.documentElement;
      root.classList.add("theme-anim");
      commit();
      setTimeout(function () { root.classList.remove("theme-anim"); }, 380);
      return;
    }
    var radius = Math.hypot(Math.max(x, window.innerWidth - x), Math.max(y, window.innerHeight - y));
    var transition = document.startViewTransition(commit);
    transition.ready.then(function () {
      if (next === resolved(mode())) {
        document.documentElement.animate(
          { clipPath: ["circle(0px at " + x + "px " + y + "px)", "circle(" + radius + "px at " + x + "px " + y + "px)"] },
          { duration: 560, easing: "cubic-bezier(.22,1,.36,1)", pseudoElement: "::view-transition-new(root)" }
        );
      }
    }).catch(function () {});
  }

  window.MBTheme = {
    mode: mode,
    resolved: function () { return resolved(mode()); },
    set: set,
    applyMode: function (m) {
      try { localStorage.setItem(KEY, m); } catch (e) {}
      apply(m);
    },
    toggle: function (evt) { set(resolved(mode()) === "dark" ? "light" : "dark", evt); }
  };
})();
