import { report } from "./ui.js";

let activeMenu = null;

export function closeContextMenu({ restoreFocus = false } = {}) {
  if (!activeMenu) return;
  const { menu, anchor, listeners } = activeMenu;
  listeners.abort();
  menu.remove();
  activeMenu = null;
  if (restoreFocus && anchor.isConnected) anchor.focus({ preventScroll: true });
}

export function showContextMenu(event, anchor, entries, label) {
  if (!entries.length) return;
  event.preventDefault();
  closeContextMenu();
  const menu = document.createElement("div");
  menu.className = "app-context-menu";
  menu.setAttribute("role", "menu");
  menu.setAttribute("aria-label", label);
  const items = entries.map(({ label: title, action }) => {
    const button = document.createElement("button");
    button.type = "button";
    button.tabIndex = -1;
    button.textContent = title;
    button.setAttribute("role", "menuitem");
    button.addEventListener("click", () => {
      closeContextMenu();
      Promise.resolve().then(action).catch(report);
    });
    menu.append(button);
    return button;
  });
  document.body.append(menu);
  const listeners = new AbortController();
  const options = { signal: listeners.signal };
  activeMenu = { menu, anchor, listeners };
  const rect = anchor.getBoundingClientRect();
  const pointer = event.type === "contextmenu" && (event.clientX || event.clientY);
  const margin = 6;
  const x = pointer ? event.clientX : rect.left;
  const y = pointer ? event.clientY : rect.bottom;
  menu.style.left = `${Math.max(margin, Math.min(x, innerWidth - menu.offsetWidth - margin))}px`;
  menu.style.top = `${Math.max(margin, Math.min(y, innerHeight - menu.offsetHeight - margin))}px`;
  menu.addEventListener("keydown", (key) => {
    const index = items.indexOf(document.activeElement);
    const length = items.length;
    const target = { ArrowDown: (index + 1) % length, ArrowUp: (index + length - 1) % length,
      Home: 0, End: length - 1 }[key.key];
    if (target !== undefined) {
      key.preventDefault();
      items[target].focus();
    } else if (key.key === "Escape" || key.key === "Tab") {
      if (key.key === "Escape") key.preventDefault();
      closeContextMenu({ restoreFocus: true });
    }
  }, options);
  document.addEventListener("pointerdown", (pointerDown) => {
    if (!menu.contains(pointerDown.target)) closeContextMenu();
  }, { ...options, capture: true });
  window.addEventListener("resize", () => closeContextMenu(), options);
  window.addEventListener("hashchange", () => closeContextMenu(), options);
  items[0].focus({ preventScroll: true });
}
