/* Studio Control Center v2 — HTTP API Client, Activity Log, Clipboard & Modal Utilities */

import { $ } from "./state.js";

export async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const text = await res.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { raw: text };
  }
  if (!res.ok) {
    const msg = data.error || (Array.isArray(data.errors) ? data.errors.join("; ") : `HTTP ${res.status}`);
    throw new Error(msg);
  }
  return data;
}

export function appendLog(entry) {
  const consoleEl = $("logConsole");
  const line = document.createElement("div");
  line.className = "log-line";
  const msg = String(entry.msg || "");
  let cls = "";
  if (msg.includes("ERROR") || msg.includes("failed")) cls = "log-err";
  else if (msg.includes("WARNING") || msg.includes("Note:")) cls = "log-warn";
  else if (msg.includes("NOW READY") || msg.includes("200 OK") || msg.includes("READY")) cls = "log-ok";
  else if (msg.startsWith("TIP:")) cls = "log-tip";

  const tsSpan = document.createElement("span");
  tsSpan.className = "log-ts";
  tsSpan.textContent = `[${entry.ts || "--:--:--"}]`;

  const msgSpan = document.createElement("span");
  if (cls) msgSpan.className = cls;
  const urlRe = /(https?:\/\/[^\s)<>"]+)/g;
  let lastIdx = 0;
  let match;
  while ((match = urlRe.exec(msg)) !== null) {
    if (match.index > lastIdx) {
      msgSpan.appendChild(document.createTextNode(msg.slice(lastIdx, match.index)));
    }
    const a = document.createElement("a");
    a.href = match[1];
    a.target = "_blank";
    a.rel = "noopener";
    a.className = "log-link";
    a.textContent = match[1];
    const targetUrl = match[1];
    a.addEventListener("click", (e) => {
      e.preventDefault();
      api("/api/open-url", { method: "POST", body: JSON.stringify({ url: targetUrl }) }).catch(() => {
        window.open(targetUrl, "_blank", "noopener");
      });
    });
    msgSpan.appendChild(a);
    lastIdx = match.index + match[1].length;
  }
  if (lastIdx < msg.length) {
    msgSpan.appendChild(document.createTextNode(msg.slice(lastIdx)));
  }

  line.appendChild(tsSpan);
  line.appendChild(msgSpan);
  consoleEl.appendChild(line);
  consoleEl.scrollTop = consoleEl.scrollHeight;
}

export function escapeHtml(str) {
  return String(str)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

export function openModal(id) {
  $(id).classList.remove("hidden");
}

export function closeModal(id) {
  $(id).classList.add("hidden");
}

export async function copyTextToClipboard(text) {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {}
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
    return true;
  } catch {
    return false;
  }
}
