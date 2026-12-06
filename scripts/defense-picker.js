(() => {
  if (window.__musicScopeDefensePicker) return;
  window.__musicScopeDefensePicker = true;

  const sourceSelector = "[data-defense-source]";
  const controlSelector = [
    "button", "a[href]", "input", "select", "textarea", "label", "summary",
    "[role='button']", "[role='link']", "[role='tab']", "[role='menuitem']",
    "[role='checkbox']", "[role='switch']", "[role='slider']",
  ].join(",");

  let ui;
  let selection;
  let selectedLocation;
  let messageVersion = 0;
  let pointer;

  function createUI() {
    const host = document.createElement("div");
    const root = host.attachShadow({ mode: "open" });
    root.innerHTML = `
      <style>
        :host { all: initial; position: fixed; inset: 0; z-index: 2147483647; pointer-events: none; }
        [hidden] { display: none !important; }
        .surface { position: absolute; inset: 0; cursor: crosshair; pointer-events: auto; }
        .highlight { position: fixed; box-sizing: border-box; border: 2px solid #60a5fa; background: #60a5fa24; }
        .hint, .panel { position: absolute; right: 16px; bottom: 16px; box-sizing: border-box;
          border: 1px solid #334155; border-radius: 10px; background: #0f172a; color: #f8fafc;
          font: 13px/1.5 system-ui, sans-serif; box-shadow: 0 8px 30px #0004; padding: 10px 12px; }
        .panel { pointer-events: auto; width: min(440px, calc(100vw - 32px)); }
        .heading, .actions { display: flex; align-items: center; gap: 6px; }
        .heading { justify-content: space-between; }
        .actions { flex-wrap: wrap; margin-top: 8px; }
        code { display: block; margin-top: 4px; color: #bfdbfe; overflow-wrap: anywhere; user-select: text; }
        button { cursor: pointer; border: 1px solid #475569; border-radius: 5px; background: #1e293b;
          color: #f8fafc; font: inherit; padding: 3px 8px; }
        button:hover { background: #334155; }
        button:focus-visible { outline: 2px solid #93c5fd; outline-offset: 2px; }
        .shortcut, .status { color: #cbd5e1; font-size: 12px; margin: 6px 0 0; }
      </style>
      <div class="surface" hidden></div>
      <div class="highlight" aria-hidden="true" hidden></div>
      <div class="hint" role="status" hidden>定位模式 · 点击页面元素 · Esc 退出</div>
      <section class="panel" aria-label="答辩代码定位" hidden>
        <div class="heading"><strong>代码定位</strong><button type="button" id="close" aria-label="关闭代码定位">×</button></div>
        <code id="source-location"></code>
        <code id="handler-location" hidden></code>
        <div class="actions">
          <button type="button" id="open-source">打开页面代码</button>
          <button type="button" id="open-handler" hidden>打开交互代码</button>
          <button type="button" id="copy" title="复制最近打开的位置">复制位置</button>
        </div>
        <p class="status" role="status"></p>
        <p class="shortcut">⌥⇧I 再次定位 · Shift 点击直达交互代码 · Esc 关闭</p>
      </section>`;

    const surface = root.querySelector(".surface");
    surface.addEventListener("pointermove", (event) => {
      pointer = { x: event.clientX, y: event.clientY };
      updateHighlight();
    });
    surface.addEventListener("pointerleave", () => {
      pointer = null;
      updateHighlight();
    });
    surface.addEventListener("click", selectTarget);
    surface.addEventListener("contextmenu", (event) => event.preventDefault());
    root.querySelector("#close").addEventListener("click", dismiss);
    root.querySelector("#open-source").addEventListener("click", () => void openLocation(selection.source));
    const openHandler = root.querySelector("#open-handler");
    openHandler.addEventListener("click", () => void openLocation(selection.handler));
    root.querySelector("#copy").addEventListener("click", () => void copyLocation());
    document.body.append(host);

    return {
      host, surface, openHandler,
      highlight: root.querySelector(".highlight"),
      hint: root.querySelector(".hint"),
      panel: root.querySelector(".panel"),
      source: root.querySelector("#source-location"),
      handler: root.querySelector("#handler-location"),
      status: root.querySelector(".status"),
    };
  }

  function targetAt(x, y) {
    const element = document.elementsFromPoint(x, y).find((item) => item !== ui.host);
    if (!element) return null;
    const control = element.closest(controlSelector);
    const marker = control?.closest(sourceSelector) ?? element.closest(sourceSelector);
    const source = marker?.getAttribute("data-defense-source");
    if (!source) return null;
    const form = control?.matches("button[type='submit'], input[type='submit']") ? control.form : null;
    const handlerMarker = marker.hasAttribute("data-defense-handler") ? marker : form;
    return {
      element: control ?? marker,
      source,
      handler: handlerMarker?.getAttribute("data-defense-handler"),
      handlerName: handlerMarker?.getAttribute("data-defense-handler-name"),
    };
  }

  function updateHighlight() {
    if (!ui || ui.surface.hidden) return;
    const target = pointer && targetAt(pointer.x, pointer.y);
    ui.highlight.hidden = !target;
    if (!target) return;
    const { left, top, width, height } = target.element.getBoundingClientRect();
    Object.assign(ui.highlight.style, {
      left: `${left}px`, top: `${top}px`, width: `${width}px`, height: `${height}px`,
    });
  }

  function dismiss() {
    if (!ui) return;
    ui.surface.hidden = true;
    ui.highlight.hidden = true;
    ui.hint.hidden = true;
    ui.panel.hidden = true;
    pointer = null;
    selection = null;
    messageVersion += 1;
  }

  function selectTarget(event) {
    event.preventDefault();
    event.stopPropagation();
    const target = targetAt(event.clientX, event.clientY);
    if (!target) {
      ui.hint.textContent = "此处没有源码位置 · 请点附近的页面元素 · Esc 退出";
      return;
    }

    dismiss();
    selection = target;
    ui.source.textContent = target.source;
    ui.handler.hidden = !target.handler;
    ui.openHandler.hidden = !target.handler;
    ui.handler.textContent = [target.handlerName, target.handler].filter(Boolean).join(" · ");
    ui.panel.hidden = false;
    void openLocation((event.shiftKey && target.handler) || target.source);
  }

  async function openLocation(location) {
    selectedLocation = location;
    const version = ++messageVersion;
    ui.status.textContent = "正在打开编辑器…";
    try {
      const response = await fetch("/__defense_open_source", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ location }),
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      if (version === messageVersion) ui.status.textContent = "已发送编辑器定位请求。";
    } catch {
      if (version === messageVersion) ui.status.textContent = "无法打开编辑器。可复制位置，在编辑器里手动跳转。";
    }
  }

  async function copyLocation() {
    const version = ++messageVersion;
    try {
      await navigator.clipboard.writeText(selectedLocation);
      if (version === messageVersion) ui.status.textContent = "已复制文件路径和行号。";
    } catch {
      if (version === messageVersion) ui.status.textContent = "可在上方选中位置并手动复制。";
    }
  }

  window.addEventListener("keydown", (event) => {
    if (event.altKey && event.shiftKey && !event.metaKey && !event.ctrlKey && event.code === "KeyI") {
      event.preventDefault();
      event.stopImmediatePropagation();
      if (event.repeat) return;
      ui ??= createUI();
      const wasPicking = !ui.surface.hidden;
      dismiss();
      if (!wasPicking) {
        ui.hint.textContent = "定位模式 · 点击页面元素 · Esc 退出";
        ui.surface.hidden = false;
        ui.hint.hidden = false;
      }
    } else if (event.key === "Escape" && ui && (!ui.surface.hidden || !ui.panel.hidden)) {
      event.preventDefault();
      event.stopImmediatePropagation();
      dismiss();
    }
  }, true);
  window.addEventListener("resize", updateHighlight);
  window.addEventListener("scroll", updateHighlight, true);
})();
