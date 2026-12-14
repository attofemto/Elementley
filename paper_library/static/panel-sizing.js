export function bindPanelSizing({ layout, panel, handle, toggle, key, side, min, max, start, widthProperty, collapsedClass }) {
  const constrain = (value) => Math.round(Math.max(min, Math.min(max, value)));
  let saved;
  try { saved = JSON.parse(localStorage.getItem(key)); } catch {}
  let width = Number.isFinite(saved?.width) ? constrain(saved.width) : null;
  let collapsed = saved?.collapsed === true;
  let drag = null;
  const direction = side === "right" ? -1 : 1;

  const persist = () => {
    try { localStorage.setItem(key, JSON.stringify({ width, collapsed })); } catch {}
  };

  const visibleWidth = () => {
    const measured = panel.getBoundingClientRect().width;
    return constrain(measured || width || start);
  };

  const updateValue = () => handle.setAttribute("aria-valuenow", String(visibleWidth()));

  function applyWidth(value) {
    width = value;
    if (value === null) layout.style.removeProperty(widthProperty);
    else layout.style.setProperty(widthProperty, `${value}px`);
    updateValue();
  }

  function updateVisibility() {
    layout.classList.toggle(collapsedClass, collapsed);
    panel.hidden = collapsed;
    handle.hidden = collapsed;
    toggle.setAttribute("aria-expanded", String(!collapsed));
    const label = collapsed ? toggle.dataset.collapsedLabel : toggle.dataset.expandedLabel;
    if (label) {
      toggle.setAttribute("aria-label", label);
      toggle.title = label;
    }
    updateValue();
  }

  function finishDrag(cancelled) {
    const finished = drag;
    drag = null;
    delete handle.dataset.resizing;
    if (handle.hasPointerCapture(finished.id)) handle.releasePointerCapture(finished.id);
    if (cancelled && width !== finished.original) applyWidth(finished.original);
    else if (!cancelled && width !== finished.original) persist();
  }

  function setCollapsed(value) {
    if (collapsed === value) return;
    if (drag) finishDrag(true);
    collapsed = value;
    updateVisibility();
    persist();
  }

  handle.setAttribute("aria-valuemin", String(min));
  handle.setAttribute("aria-valuemax", String(max));
  if (width !== null) applyWidth(width);
  updateVisibility();
  new ResizeObserver(updateValue).observe(panel);

  toggle.addEventListener("click", () => setCollapsed(!collapsed));
  handle.addEventListener("pointerdown", (event) => {
    if (collapsed || drag || event.button !== 0) return;
    handle.setPointerCapture(event.pointerId);
    drag = { id: event.pointerId, x: event.clientX, start: visibleWidth(), original: width };
    handle.dataset.resizing = "true";
    handle.focus({ preventScroll: true });
    event.preventDefault();
  });
  handle.addEventListener("pointermove", (event) => {
    if (event.pointerId !== drag?.id) return;
    const next = constrain(drag.start + (event.clientX - drag.x) * direction);
    if (next === drag.start && width === drag.original) return;
    if (next !== width) applyWidth(next);
  });
  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
    handle.addEventListener(type, (event) => {
      if (event.pointerId === drag?.id) finishDrag(type !== "pointerup");
    });
  }
  handle.addEventListener("keydown", (event) => {
    if (collapsed || drag) return;
    let next;
    if (event.key === "Home") next = min;
    else if (event.key === "End") next = max;
    else if (event.key === "ArrowLeft") next = visibleWidth() - 12 * direction;
    else if (event.key === "ArrowRight") next = visibleWidth() + 12 * direction;
    else return;
    event.preventDefault();
    next = constrain(next);
    if (next === visibleWidth()) return;
    applyWidth(next);
    persist();
  });

  return { setCollapsed };
}
