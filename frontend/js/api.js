// Typed Fetch API client + robust POST SSE ReadableStream parser.

export class ApiError extends Error {
  constructor(message, status, code = null, details = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

async function parseJsonSafe(response) {
  const text = await response.text();
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return { raw: text };
  }
}

async function requestJson(url, options = {}) {
  const resp = await fetch(url, options);
  const data = await parseJsonSafe(resp);
  if (!resp.ok) {
    const errObj = data && data.error ? data.error : null;
    const msg =
      (errObj && errObj.message) ||
      (data && data.detail && typeof data.detail === "string" ? data.detail : null) ||
      `请求失败（HTTP ${resp.status}）`;
    throw new ApiError(msg, resp.status, errObj ? errObj.code : null, errObj ? errObj.details : null);
  }
  return data;
}

export async function fetchHealth() {
  return requestJson("/health");
}

export async function listDocuments({ status = "", docCategory = "", limit = 100 } = {}) {
  const params = new URLSearchParams();
  if (status) params.set("status", status);
  if (docCategory) params.set("doc_category", docCategory);
  params.set("limit", String(limit));
  return requestJson(`/api/v1/documents?${params.toString()}`);
}

export async function uploadDocument(file, docCategory) {
  const form = new FormData();
  form.append("file", file);
  form.append("doc_category", docCategory);
  return requestJson("/api/v1/documents/upload", {
    method: "POST",
    body: form,
  });
}

export async function retryDocument(docId) {
  return requestJson(`/api/v1/documents/${encodeURIComponent(docId)}/retry`, {
    method: "POST",
  });
}

export async function indexDocument(docId) {
  return requestJson(`/api/v1/documents/${encodeURIComponent(docId)}/index`, {
    method: "POST",
  });
}

export async function deleteDocument(docId) {
  return requestJson(`/api/v1/documents/${encodeURIComponent(docId)}`, {
    method: "DELETE",
  });
}

export async function getDocumentLineage(docId) {
  return requestJson(`/api/v1/documents/${encodeURIComponent(docId)}/lineage`);
}

export async function getDocumentAudits(docId) {
  return requestJson(`/api/v1/documents/${encodeURIComponent(docId)}/audits`);
}

export async function listReviews({ status = "OPEN", triggerTier = "", limit = 100 } = {}) {
  const params = new URLSearchParams();
  if (status) params.set("status", status);
  if (triggerTier) params.set("trigger_tier", triggerTier);
  params.set("limit", String(limit));
  return requestJson(`/api/v1/reviews?${params.toString()}`);
}

export async function getReviewDetail(reviewId) {
  return requestJson(`/api/v1/reviews/${encodeURIComponent(reviewId)}`);
}

export async function resolveReview(reviewId, { resolvedValue, reviewerNote, operator }) {
  return requestJson(`/api/v1/reviews/${encodeURIComponent(reviewId)}/resolve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      resolved_value: resolvedValue,
      reviewer_note: reviewerNote || null,
      operator,
    }),
  });
}

export async function rejectReview(reviewId, { reviewerNote, operator }) {
  return requestJson(`/api/v1/reviews/${encodeURIComponent(reviewId)}/reject`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      reviewer_note: reviewerNote || null,
      operator,
    }),
  });
}

export async function listTraces({ limit = 30 } = {}) {
  return requestJson(`/api/v1/traces?limit=${limit}`);
}

export async function getTrace(traceId) {
  return requestJson(`/api/v1/traces/${encodeURIComponent(traceId)}`);
}

export function getPageImageUrl(docId, pageNum) {
  return `/api/v1/documents/${encodeURIComponent(docId)}/pages/${encodeURIComponent(pageNum)}/image`;
}

/**
 * Consume POST /api/v1/chat/stream SSE events via fetch + ReadableStream.
 * Safely buffers partial UTF-8 chunks and partial lines across network frames.
 */
export async function streamChat(payload, { signal, onEvent }) {
  const resp = await fetch("/api/v1/chat/stream", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal,
  });

  if (!resp.ok) {
    const data = await parseJsonSafe(resp);
    const errObj = data && data.error ? data.error : null;
    const msg = (errObj && errObj.message) || `问答流请求失败（HTTP ${resp.status}）`;
    throw new ApiError(msg, resp.status, errObj ? errObj.code : null, errObj ? errObj.details : null);
  }

  if (!resp.body) {
    throw new ApiError("浏览器不支持 ReadableStream 流式响应", 500);
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let receivedDone = false;
  let receivedError = false;

  const dispatchBlock = (rawBlock) => {
    const trimmed = rawBlock.trim();
    if (!trimmed) return;
    let eventName = "message";
    const dataLines = [];
    for (const rawLine of trimmed.split(/\r?\n/)) {
      if (rawLine.startsWith("event:")) {
        eventName = rawLine.slice(6).trim();
      } else if (rawLine.startsWith("data:")) {
        dataLines.push(rawLine.slice(5).trim());
      }
    }
    if (eventName === "done") {
      receivedDone = true;
    } else if (eventName === "error") {
      receivedError = true;
    }
    if (!dataLines.length) {
      if (eventName === "done") {
        onEvent(eventName, {});
      }
      return;
    }
    const joined = dataLines.join("\n");
    try {
      const parsed = JSON.parse(joined);
      onEvent(eventName, parsed);
    } catch {
      onEvent(eventName, { raw: joined });
    }
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    // Normalize CRLF to LF before splitting SSE blocks
    const normalized = buffer.replace(/\r\n/g, "\n");
    const blocks = normalized.split("\n\n");
    buffer = blocks.pop() || "";
    for (const block of blocks) {
      dispatchBlock(block);
    }
  }

  buffer += decoder.decode();
  if (buffer.trim()) {
    dispatchBlock(buffer);
  }

  return { receivedDone, receivedError };
}
