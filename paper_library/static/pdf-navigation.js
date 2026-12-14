export function pdfLocation(context, scroll) {
  return {
    page: context.page, scale: context.scale,
    top: scroll.scrollTop, left: scroll.scrollLeft,
  };
}

export function restorePdfLocation(location) {
  return ({ scroll, viewport }) => {
    const ratio = viewport.scale / location.scale;
    scroll.scrollTop = location.top * ratio;
    scroll.scrollLeft = location.left * ratio;
  };
}

function scrollPane(scroll) {
  const bounds = scroll.getBoundingClientRect();
  return {
    left: bounds.left + scroll.clientLeft, top: bounds.top + scroll.clientTop,
    width: scroll.clientWidth, height: scroll.clientHeight,
  };
}

export function preservePdfAnchor({ viewport, scroll, sheet }) {
  const bounds = sheet.getBoundingClientRect();
  const pane = scrollPane(scroll);
  const visibleMidpoint = (offset, available, size) => {
    const clamp = (point) => Math.min(size, Math.max(0, point));
    return (clamp(offset) + clamp(offset + available)) / 2;
  };
  const point = viewport.convertToPdfPoint(
    visibleMidpoint(pane.left - bounds.left, pane.width, viewport.width),
    visibleMidpoint(pane.top - bounds.top, pane.height, viewport.height),
  );
  return ({ viewport, scroll, sheet }) => {
    const bounds = sheet.getBoundingClientRect();
    const pane = scrollPane(scroll);
    const [x, y] = viewport.convertToViewportPoint(...point);
    scroll.scrollLeft += bounds.left + x - (pane.left + pane.width / 2);
    scroll.scrollTop += bounds.top + y - (pane.top + pane.height / 2);
  };
}

export async function resolvePdfDestination(document, destination) {
  const resolved = typeof destination === "string" ? await document.getDestination(destination) : destination;
  if (!Array.isArray(resolved)) return null;
  const [reference, mode, ...coordinates] = resolved;
  let page = reference;
  if (Number.isInteger(reference?.num) && Number.isInteger(reference?.gen)) page = await document.getPageIndex(reference);
  if (!Number.isInteger(page) || page < 0 || page >= document.numPages) return null;
  return { page, mode: mode?.name, coordinates };
}

export function scrollToPdfDestination(destination) {
  const { mode, coordinates } = destination;
  return ({ viewport, scroll, sheet, pageRelative = false }) => {
    const [first, second, right, top] = coordinates;
    let left;
    let upper;
    if (mode === "XYZ") [left, upper] = [first, second];
    else if (mode === "FitH" || mode === "FitBH") upper = first;
    else if (mode === "FitV" || mode === "FitBV") left = first;
    let x = 0;
    let y = 0;
    if (mode === "FitR" && [first, second, right, top].every(Number.isFinite)) {
      const [x0, y0] = viewport.convertToViewportPoint(first, second);
      const [x1, y1] = viewport.convertToViewportPoint(right, top);
      [x, y] = [Math.min(x0, x1), Math.min(y0, y1)];
    } else if (Number.isFinite(left) || Number.isFinite(upper)) {
      const [minX, , , maxY] = viewport.viewBox;
      [x, y] = viewport.convertToViewportPoint(Number.isFinite(left) ? left : minX, Number.isFinite(upper) ? upper : maxY);
    }
    const pageBounds = sheet.getBoundingClientRect();
    const scrollBounds = scroll.getBoundingClientRect();
    const pageLeft = pageBounds.left - scrollBounds.left - scroll.clientLeft + scroll.scrollLeft;
    const pageTop = pageBounds.top - scrollBounds.top - scroll.clientTop + scroll.scrollTop;
    scroll.scrollLeft = x > 0 || pageRelative ? Math.max(0, pageLeft + Math.min(x, viewport.width) - 14) : 0;
    scroll.scrollTop = y > 0 || pageRelative ? Math.max(0, pageTop + Math.min(y, viewport.height) - 14) : 0;
  };
}

function viewportLinkRect(annotation, viewport) {
  if (!Array.isArray(annotation.rect) || annotation.rect.length !== 4 || !annotation.rect.every(Number.isFinite)) return null;
  const [pdfLeft, pdfBottom, pdfRight, pdfTop] = annotation.rect;
  const [x0, y0] = viewport.convertToViewportPoint(pdfLeft, pdfBottom);
  const [x1, y1] = viewport.convertToViewportPoint(pdfRight, pdfTop);
  const left = Math.max(0, Math.min(x0, x1));
  const right = Math.min(viewport.width, Math.max(x0, x1));
  const top = Math.max(0, Math.min(y0, y1));
  const bottom = Math.min(viewport.height, Math.max(y0, y1));
  return right > left && bottom > top ? { left, right, top, bottom } : null;
}

export function displayPdfLinks(sheet, viewport, annotations, follow) {
  const links = [];
  const layer = document.createElement("div");
  layer.className = "pdf-links";
  for (const annotation of annotations) {
    const destination = annotation.dest;
    if (annotation.subtype !== "Link" || !(Array.isArray(destination) || typeof destination === "string")) continue;
    const rect = viewportLinkRect(annotation, viewport);
    if (!rect) continue;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "pdf-link";
    button.setAttribute("role", "link");
    button.setAttribute("aria-label", `PDF link ${links.length + 1}`);
    Object.assign(button.style, {
      left: `${rect.left}px`, top: `${rect.top}px`,
      width: `${rect.right - rect.left}px`, height: `${rect.bottom - rect.top}px`,
    });
    button.addEventListener("click", () => follow(destination));
    layer.append(button);
    links.push({ ...rect, destination });
  }
  if (links.length) sheet.append(layer);
  return links;
}

export function pdfLinkAt(links, sheet, event) {
  if (!links.length) return undefined;
  const { left, top } = sheet.getBoundingClientRect();
  const x = event.clientX - left;
  const y = event.clientY - top;
  return links.find((link) => x >= link.left && x <= link.right && y >= link.top && y <= link.bottom);
}

export function pdfOutlineTree(items, follow) {
  const root = document.createElement("ul");
  root.className = "pdf-outline-list";
  const branches = [{ list: root, items }];
  while (branches.length) {
    const branch = branches.pop();
    for (const item of branch.items) {
      const entry = document.createElement("li");
      const row = document.createElement("div");
      row.className = "pdf-outline-row";
      entry.append(row);
      const title = item.title.trim() || "Untitled section";
      if (item.items.length) {
        const children = document.createElement("ul");
        children.className = "pdf-outline-list";
        const toggle = document.createElement("button");
        toggle.type = "button";
        toggle.className = "pdf-outline-toggle";
        const setExpanded = (expanded) => {
          children.hidden = !expanded;
          toggle.textContent = expanded ? "▾" : "▸";
          toggle.setAttribute("aria-expanded", String(expanded));
          toggle.setAttribute("aria-label", `${expanded ? "Collapse" : "Expand"} ${title}`);
        };
        setExpanded(!(item.count < 0));
        toggle.addEventListener("click", () => setExpanded(children.hidden));
        row.append(toggle);
        entry.append(children);
        branches.push({ list: children, items: item.items });
      }
      const hasDestination = Boolean(item.dest) && (typeof item.dest === "string" || Array.isArray(item.dest));
      const label = document.createElement(hasDestination ? "button" : "span");
      label.className = "pdf-outline-title";
      label.textContent = title;
      if (hasDestination) {
        label.type = "button";
        label.addEventListener("click", () => follow(item.dest));
      }
      row.append(label);
      branch.list.append(entry);
    }
  }
  return root;
}
