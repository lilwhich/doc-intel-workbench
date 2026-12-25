// Safe DOM construction utilities — strict XSS defense, zero raw innerHTML for dynamic data.

/**
 * Create a DOM element with attributes, classes, and text/node children safely.
 * @param {string} tag
 * @param {Record<string, any>} [attrs]
 * @param {Array<Node | string | number | null | undefined>} [children]
 * @returns {HTMLElement}
 */
export function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, val] of Object.entries(attrs || {})) {
    if (val === null || val === undefined || val === false) continue;
    if (key === "className") {
      node.className = String(val);
    } else if (key === "text") {
      node.textContent = String(val);
    } else if (key === "dataset" && typeof val === "object") {
      for (const [dk, dv] of Object.entries(val)) {
        if (dv !== undefined && dv !== null) {
          node.dataset[dk] = String(dv);
        }
      }
    } else if (key.startsWith("on") && typeof val === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), val);
    } else if (key === "disabled" || key === "hidden" || key === "open" || key === "selected") {
      node[key] = Boolean(val);
    } else {
      node.setAttribute(key, String(val));
    }
  }
  const list = Array.isArray(children) ? children : [children];
  for (const child of list) {
    if (child === null || child === undefined || child === false) continue;
    if (child instanceof Node) {
      node.appendChild(child);
    } else {
      node.appendChild(document.createTextNode(String(child)));
    }
  }
  return node;
}

export function clear(container) {
  while (container.firstChild) {
    container.removeChild(container.firstChild);
  }
}

export function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

export function formatMs(ms) {
  if (ms === null || ms === undefined) return "—";
  const n = Number(ms);
  if (!Number.isFinite(n)) return "—";
  if (n >= 1000) return `${(n / 1000).toFixed(2)}s`;
  return `${Math.round(n)}ms`;
}

export function formatTime(isoStr) {
  if (!isoStr) return "—";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return String(isoStr);
  const pad = (x) => String(x).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function statusBadgeClass(status) {
  const s = String(status || "").toUpperCase();
  if (
    s === "INDEXED" ||
    s === "AUTO_APPROVED" ||
    s === "MANUALLY_APPROVED" ||
    s === "RESOLVED" ||
    s === "SUCCESS" ||
    s === "RAG_ONLY" ||
    s === "SQL_ONLY"
  ) {
    return "status-badge is-ok";
  }
  if (s === "HYBRID_AGENT" || s === "EXTRACTED" || s === "PARSED" || s === "INDEXING") {
    return "status-badge is-accent";
  }
  if (
    s === "NEEDS_REVIEW" ||
    s === "PENDING_REVIEW" ||
    s === "OPEN" ||
    s === "WARNING" ||
    s === "REFUSED" ||
    s === "TIER2_GROUNDING" ||
    s === "TIER3_OCR_OR_CONSISTENCY"
  ) {
    return "status-badge is-warn";
  }
  if (
    s === "FAILED" ||
    s === "ERROR" ||
    s === "BLOCKED" ||
    s === "REJECTED" ||
    s === "TIER1_RULE"
  ) {
    return "status-badge is-err";
  }
  return "status-badge";
}

export function showToast(message, variant = "default") {
  const host = document.getElementById("toast-container");
  if (!host) return;
  const cls = variant === "err" ? "toast is-err" : variant === "ok" ? "toast is-ok" : "toast";
  const node = el("div", { className: cls, text: message });
  host.appendChild(node);
  window.setTimeout(() => {
    if (node.parentNode === host) {
      host.removeChild(node);
    }
  }, 3600);
}
