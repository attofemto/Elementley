export const byId = (id) => document.getElementById(id);
export const escape = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[char]));
export const routeId = (value) => encodeURIComponent(value);

export const metadataFields = [
  ["title", "Title"], ["authors", "Authors"], ["year", "Year"], ["publication", "Publication"],
  ["publication_short", "Short publication name"],
  ["doi", "DOI"], ["tags", "Tags"], ["abstract", "Abstract"], ["citation_key", "Citation key"],
];

export async function api(path, { method = "GET", body, signal, keepalive } = {}) {
  const headers = { Accept: "application/json" };
  if (method !== "GET") headers["X-Paper-Library"] = "1";
  if (body !== undefined && !(body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const response = await fetch(`/api/v1${path}`, { method, headers, body, signal, keepalive, cache: "no-store" });
  if (response.status === 204) return null;
  const raw = await response.text();
  let payload;
  try { payload = JSON.parse(raw); } catch { payload = { detail: raw }; }
  if (response.ok) return payload;
  const detail = payload.detail ?? payload.error;
  const message = Array.isArray(detail)
    ? detail.map((item) => `${item.loc?.slice(1).join(".") || "Request"} ${item.msg || "is invalid"}`).join("\n")
    : typeof detail === "object" && detail ? detail.message || JSON.stringify(detail) : detail;
  const error = new Error(message || `Request failed (${response.status}).`);
  error.status = response.status;
  error.detail = detail;
  throw error;
}

let toastTimer;
export function toast(message, error = false) {
  const notice = byId("toast");
  notice.textContent = message;
  notice.classList.toggle("error-toast", error);
  notice.hidden = false;
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => { notice.hidden = true; }, error ? 8500 : 3600);
}

export function report(error) { toast(error instanceof Error ? error.message : String(error), true); }

export function dialog(title, content) {
  const panel = byId("dialog");
  byId("dialog-title").textContent = title;
  const inner = byId("dialog-content");
  inner.innerHTML = content;
  if (!panel.open) panel.showModal();
  (inner.querySelector("[autofocus]") || inner.querySelector("input, textarea, select, button"))?.focus();
  return inner;
}

export function closeDialog() { byId("dialog").close(); }

export const actions = (submitLabel) => `<div class="button-row"><button type="button" class="button quiet" data-cancel>Cancel</button><button type="submit" class="button dark">${escape(submitLabel)}</button></div>`;

export function listenForm(form, fn) {
  form.querySelector("[data-cancel]")?.addEventListener("click", closeDialog);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const submit = event.submitter || form.querySelector('button[type="submit"]');
    if (submit?.disabled) return;
    if (submit) submit.disabled = true;
    form.querySelector("[data-form-error]")?.remove();
    try { await fn(new FormData(form)); }
    catch (error) {
      const notice = document.createElement("p");
      notice.dataset.formError = "";
      notice.className = "error small";
      notice.setAttribute("role", "alert");
      notice.textContent = error instanceof Error ? error.message : String(error);
      form.append(notice);
    }
    finally { if (submit) submit.disabled = false; }
  });
}

export function field(label, name, value = "", extra = "") {
  return `<label>${escape(label)}<input name="${escape(name)}" value="${escape(value)}" ${extra}></label>`;
}

export function num(value) { return Number.isFinite(Number(value)) ? Number(value) : 0; }
