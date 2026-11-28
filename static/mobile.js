/* 移动端长按治理：屏蔽系统菜单 / 选中 / 图片保存，同时保留滚动与点击 */
(function () {
  "use strict";

  var LONG_PRESS_MS = 520;
  var MOVE_TOLERANCE = 10;
  var timer = null;
  var startX = 0;
  var startY = 0;
  var startTarget = null;
  var suppressClickUntil = 0;

  function isEditable(node) {
    if (!node || node.nodeType !== 1) return false;
    if (node.isContentEditable) return true;
    var tag = node.tagName;
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
  }

  function editableAncestor(node) {
    while (node && node.nodeType === 1) {
      if (isEditable(node)) return node;
      node = node.parentNode;
    }
    return null;
  }

  function cancel() {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
    startTarget = null;
  }

  /* 1. 系统上下文菜单（Android Chrome / 微信 / 桌面右键） */
  document.addEventListener(
    "contextmenu",
    function (ev) {
      if (editableAncestor(ev.target)) return; // 输入框保留粘贴菜单
      ev.preventDefault();
    },
    { capture: true }
  );

  /* 2. 文本选中与拖拽（iOS 放大镜、Android 选择手柄） */
  document.addEventListener(
    "selectstart",
    function (ev) {
      if (editableAncestor(ev.target)) return;
      ev.preventDefault();
    },
    { capture: true }
  );

  document.addEventListener(
    "dragstart",
    function (ev) {
      if (editableAncestor(ev.target)) return;
      ev.preventDefault();
    },
    { capture: true }
  );

  /* 3. iOS 图片/链接长按预览（callout）由 CSS 的 -webkit-touch-callout 处理 */

  /* 4. 长按识别：只在未滑动时触发业务自定义事件，不阻断原生滚动 */
  document.addEventListener(
    "touchstart",
    function (ev) {
      if (ev.touches.length !== 1) {
        cancel();
        return;
      }
      if (editableAncestor(ev.target)) {
        cancel();
        return;
      }
      startX = ev.touches[0].clientX;
      startY = ev.touches[0].clientY;
      startTarget = ev.target;
      cancelTimerOnly();
      timer = setTimeout(function () {
        timer = null;
        var target = startTarget;
        if (!target || !document.body.contains(target)) return;
        suppressClickUntil = Date.now() + 1000;
        var event = new CustomEvent("longpress", {
          bubbles: true,
          cancelable: true,
          detail: { x: startX, y: startY, target: target }
        });
        target.dispatchEvent(event);
      }, LONG_PRESS_MS);
    },
    { passive: true }
  );

  function cancelTimerOnly() {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
  }

  document.addEventListener(
    "touchmove",
    function (ev) {
      if (!timer) return;
      if (ev.touches.length !== 1) {
        cancel();
        return;
      }
      var dx = ev.touches[0].clientX - startX;
      var dy = ev.touches[0].clientY - startY;
      if (dx * dx + dy * dy > MOVE_TOLERANCE * MOVE_TOLERANCE) cancel();
    },
    { passive: true }
  );

  document.addEventListener("touchend", cancelTimerOnly, { passive: true });
  document.addEventListener("touchcancel", cancel, { passive: true });

  /* 5. 长按后抑制随后的 click，避免误触翻页/打开漫画 */
  document.addEventListener(
    "click",
    function (ev) {
      if (Date.now() < suppressClickUntil) {
        suppressClickUntil = 0;
        ev.preventDefault();
        ev.stopPropagation();
      }
    },
    { capture: true }
  );

  /* 6. 可复用的业务扩展入口：MBLongPress.on(el, handler) */
  window.MBLongPress = {
    on: function (el, handler) {
      if (!el) return function () {};
      var listener = function (ev) {
        handler(ev);
        ev.preventDefault();
      };
      el.addEventListener("longpress", listener);
      return function () { el.removeEventListener("longpress", listener); };
    },
    threshold: LONG_PRESS_MS
  };
})();
