"use strict";

// 承载 Unity 实例与网页调度台，三维内容及对局操作继续由 Unity 提供。
(() => {
  const canvas = document.getElementById("unity-canvas");
  const loading = document.getElementById("loading");
  const status = document.getElementById("status");
  const detail = document.getElementById("detail");
  const progress = document.getElementById("progress");
  const restart = document.getElementById("restart");
  const fullscreen = document.getElementById("fullscreen");
  let instance = null;
  let exiting = false;

  /**
   * 用标题栏移动调度台，用右下角调整窗口大小，尺寸始终受沙盘视口约束。
   * @param {HTMLElement} dock 调度台外层窗口。
   */
  function initializeAgentWindow(dock) {
    const player = dock.parentElement;
    const title = dock.querySelector("summary");
    const panel = dock.querySelector("iframe");
    const handle = dock.querySelector("button");
    const margin = 8;
    const preferred = {left: 20, top: null, width: 900, height: null};
    let gesture = null;
    let suppressToggle = false;
    const clamp = (value, min, max) => Math.max(min, Math.min(value, Math.max(min, max)));

    function fitWindow() {
      if (dock.hidden) return;
      const width = player.clientWidth;
      const height = player.clientHeight;
      const maxContentWidth = width - 2 * margin - 2;
      const maxContentHeight = height - 2 * margin - title.offsetHeight - 2;
      const panelWidth = clamp(preferred.width, Math.min(300, maxContentWidth), maxContentWidth);
      const panelHeight = clamp(preferred.height ?? Math.min(height * .65, 640),
        Math.min(185, maxContentHeight), maxContentHeight);
      panel.style.width = panelWidth + "px";
      panel.style.height = panelHeight + "px";
      const dockWidth = dock.open ? panelWidth + 2 : dock.offsetWidth;
      const dockHeight = dock.open ? panelHeight + title.offsetHeight + 2 : dock.offsetHeight;
      dock.style.left = clamp(preferred.left, margin, width - dockWidth - margin) + "px";
      dock.style.top = clamp(preferred.top ?? Math.min(118, height * .22), margin,
        height - dockHeight - margin) + "px";
    }

    function adjust(mode, start, changeX, changeY) {
      if (mode === "move") {
        preferred.left = clamp(start.left + changeX, margin, player.clientWidth - dock.offsetWidth - margin);
        preferred.top = clamp(start.top + changeY, margin, player.clientHeight - dock.offsetHeight - margin);
      } else {
        const maxWidth = player.clientWidth - start.left - margin - 2;
        const maxHeight = player.clientHeight - start.top - margin - title.offsetHeight - 2;
        preferred.left = start.left;
        preferred.top = start.top;
        preferred.width = clamp(start.width + changeX, Math.min(300, maxWidth), maxWidth);
        preferred.height = clamp(start.height + changeY, Math.min(185, maxHeight), maxHeight);
      }
      fitWindow();
    }

    function geometry() {
      return {left: dock.offsetLeft, top: dock.offsetTop, width: panel.offsetWidth, height: panel.offsetHeight};
    }

    for (const [control, mode] of [[title, "move"], [handle, "resize"]]) {
      control.addEventListener("pointerdown", event => {
        if (!event.isPrimary || event.button !== 0 || gesture) return;
        suppressToggle = false;
        gesture = {mode, id: event.pointerId, x: event.clientX, y: event.clientY, start: geometry(), moved: false};
        // iframe 从按下即让出命中测试，拖过其边界时仍由外层处理手势。
        dock.classList.add("is-adjusting");
        control.setPointerCapture(event.pointerId);
      });
    }
    window.addEventListener("pointermove", event => {
      if (gesture?.id !== event.pointerId) return;
      const changeX = event.clientX - gesture.x;
      const changeY = event.clientY - gesture.y;
      if (!gesture.moved && Math.hypot(changeX, changeY) < 4) return;
      gesture.moved = true;
      adjust(gesture.mode, gesture.start, changeX, changeY);
    }, true);

    function finishGesture(event) {
      if (!gesture || (event.type !== "blur" && gesture.id !== event.pointerId)) return;
      suppressToggle = gesture.mode === "move" && gesture.moved;
      gesture = null;
      dock.classList.remove("is-adjusting");
    }
    window.addEventListener("pointerup", finishGesture, true);
    window.addEventListener("pointercancel", finishGesture, true);
    window.addEventListener("blur", finishGesture);

    title.addEventListener("click", event => {
      if (suppressToggle && event.detail > 0) event.preventDefault();
      suppressToggle = false;
    });
    // 窗口控件聚焦时用方向键微调，不把按键交给地图相机。
    for (const type of ["keydown", "keypress", "keyup"]) {
      window.addEventListener(type, event => {
        if (event.target !== title && event.target !== handle) return;
        const arrows = {ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1]};
        const delta = arrows[event.key];
        if (delta && type === "keydown") {
          event.preventDefault();
          const step = event.shiftKey ? 32 : 8;
          adjust(event.target === title ? "move" : "resize", geometry(), delta[0] * step, delta[1] * step);
        }
        event.stopImmediatePropagation();
      }, true);
    }
    dock.addEventListener("toggle", fitWindow);
    window.addEventListener("resize", fitWindow);
    new MutationObserver(fitWindow).observe(dock, {attributes: true, attributeFilter: ["hidden"]});
    new ResizeObserver(fitWindow).observe(player);
  }

  const agentDock = document.getElementById("qiongtu-agent-dock");
  if (agentDock) initializeAgentWindow(agentDock);

  // 在引擎注册键盘监听前，将草稿弹窗内的按键留给浏览器输入法。
  for (const type of ["keydown", "keypress", "keyup"]) {
    window.addEventListener(type, event => {
      if (event.target instanceof Element && event.target.closest("#qiongtu-test-draft")) {
        event.stopImmediatePropagation();
      }
    }, true);
  }

  function showError(message) {
    loading.hidden = false;
    status.textContent = "沙盘未能成功载入";
    detail.textContent = String(message);
    progress.hidden = true;
    restart.hidden = false;
    fullscreen.hidden = true;
  }

  restart.addEventListener("click", () => window.location.reload());
  canvas.addEventListener("contextmenu", event => event.preventDefault());
  canvas.addEventListener("pointerdown", () => canvas.focus());
  canvas.addEventListener("mousedown", event => {
    // 禁止中键自动滚动等浏览器默认手势，实际相机输入仍交给 Unity 处理。
    if (event.button === 1 || event.button === 2) event.preventDefault();
  });
  canvas.addEventListener("wheel", event => event.preventDefault(), { passive: false });
  canvas.addEventListener("dragstart", event => event.preventDefault());
  fullscreen.addEventListener("click", () => {
    if (instance) instance.SetFullscreen(1);
  });

  window.addEventListener("qiongtu-exit", async () => {
    if (!instance || exiting) return;
    exiting = true;
    fullscreen.hidden = true;
    loading.hidden = false;
    status.textContent = "正在退出沙盘…";
    progress.hidden = true;
    try {
      await instance.Quit();
      instance = null;
      canvas.hidden = true;
      if (agentDock) agentDock.hidden = true;
      status.textContent = "已退出当前沙盘";
      detail.textContent = "已保存的浏览器存档会保留；重新进入后，可切换到主持人在存档面板恢复。";
      restart.hidden = false;
    } catch (error) {
      showError("退出未完成，请刷新页面重新进入。" + String(error));
    }
  });

  if (window.location.protocol === "file:") {
    showError("请使用项目中的“打开网页版.cmd”启动，通过本地网页地址访问。");
    return;
  }
  if (!window.WebAssembly) {
    showError("当前浏览器不支持运行所需功能，请使用近期版本的桌面 Edge 或 Chrome。");
    return;
  }
  const config = { ...window.qiongtuBuild, devicePixelRatio: Math.min(window.devicePixelRatio || 1, 2) };
  const loaderUrl = config.loaderUrl;
  delete config.loaderUrl;
  config.showBanner = (message, type) => {
    if (type === "error") showError(message);
    else console.warn(message);
  };
  const loader = document.createElement("script");
  loader.src = loaderUrl;
  loader.onerror = () => showError("无法读取沙盘程序文件，请确认服务目录包含完整的 Web 构建产物。");
  loader.onload = () => {
    createUnityInstance(canvas, config, value => {
      progress.value = value;
      status.textContent = "正在载入三维地图… " + Math.round(value * 100) + "%";
    }).then(player => {
      instance = player;
      loading.hidden = true;
      fullscreen.hidden = false;
      canvas.focus();
    }).catch(showError);
  };
  document.body.appendChild(loader);
})();
