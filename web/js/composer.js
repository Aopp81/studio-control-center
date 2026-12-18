/* Studio Control Center v2 — Phase 2: Contextual Prompt Composer & Dispatcher */

import { $, state } from "./state.js";
import {
  api,
  appendLog,
  closeModal,
  copyTextToClipboard,
  escapeHtml,
  openModal,
} from "./api.js";

export function getActiveAppKind() {
  const env = (state.config?.environments || []).find((e) => e.id === state.selectedEnvId);
  return env?.app_kind || "general";
}

export function updatePromptMetrics() {
  const body = $("promptBody").value || "";
  const inc = $("chkIncludeContext").checked;
  const hdr = inc ? ($("contextHeaderEditor").value || "") : "";
  const totalChars = body.length + (hdr ? hdr.length + 18 : 0);
  const estTok = Math.ceil(totalChars / 4);
  $("promptMetrics").textContent = `${totalChars.toLocaleString()} chars · ~${estTok.toLocaleString()} tok`;
}

export function renderTemplateSelect() {
  const sel = $("templateSelect");
  const templates = state.prompt.templates || {};
  const kind = getActiveAppKind();
  sel.innerHTML = '<option value="">Starter Templates…</option>';

  const orderedGroups = [];
  if (templates[kind]) orderedGroups.push([kind, `${kind.toUpperCase()} (Active App)`]);
  Object.keys(templates).forEach((k) => {
    if (k !== kind) orderedGroups.push([k, k.toUpperCase()]);
  });

  orderedGroups.forEach(([groupKey, groupLabel]) => {
    const list = templates[groupKey] || [];
    if (!list.length) return;
    const og = document.createElement("optgroup");
    og.label = groupLabel;
    list.forEach((tpl) => {
      const opt = document.createElement("option");
      opt.value = `${groupKey}::${tpl.id}`;
      opt.textContent = tpl.label;
      og.appendChild(opt);
    });
    sel.appendChild(og);
  });
}

export function applyContextInfo(ctx) {
  if (!ctx) return;
  state.prompt.autoContextHeader = ctx.header || "";
  if (!state.prompt.contextCustomized) {
    $("contextHeaderEditor").value = state.prompt.autoContextHeader;
  }
  const pill = $("sceneStatePill");
  const scene = ctx.scene_state || {};
  if (scene.exists) {
    const cleanCheckpoint = (scene.checkpoint || "")
      .replace(/^[`*("'[]+/, "")
      .replace(/[`*)"'\]]+$/, "")
      .split(/[\\/]/)
      .pop();
    pill.textContent = cleanCheckpoint
      ? `SCENE_STATE: ${cleanCheckpoint}`
      : "SCENE_STATE.md loaded";
    pill.title = scene.next_steps?.[0] ? `Next step: ${scene.next_steps[0]}` : scene.path;
    pill.classList.remove("hidden");
  } else {
    pill.classList.add("hidden");
  }
  updatePromptMetrics();
}

export async function refreshPromptContext() {
  try {
    const ctx = await api("/api/prompts/context", {
      method: "POST",
      body: JSON.stringify({
        env_id: state.selectedEnvId,
        env_ids: state.selectedEnvIds,
        model_id: state.selectedModelId,
        model_ids: state.selectedModelIds,
        project_dir: $("projectInput").value.trim(),
      }),
    });
    applyContextInfo(ctx);
  } catch (err) {
    appendLog({ ts: "UI", msg: `Context refresh note: ${err.message}` });
  }
}

export async function loadPromptStateForProject() {
  const proj = $("projectInput").value.trim();
  const qs = new URLSearchParams({
    env_id: state.selectedEnvId || "",
    env_ids: (state.selectedEnvIds || []).join(","),
    model_id: state.selectedModelId || "",
    model_ids: (state.selectedModelIds || []).join(","),
    project_dir: proj,
  });
  try {
    const data = await api(`/api/prompts?${qs.toString()}`);
    state.prompt.storePath = data.store_path || "";
    state.prompt.isProjectLocal = Boolean(data.is_project_local);
    state.prompt.templates = data.templates || {};
    state.prompt.history = data.history || [];
    state.prompt.agyAdapter = data.antigravity_adapter || { available: false };

    const draft = data.draft || {};
    const lsKey = `scc_draft:${proj || "_scratch"}`;
    const localBackup = localStorage.getItem(lsKey);
    const bodyText = draft.body || localBackup || "";
    $("promptBody").value = bodyText;
    $("chkIncludeContext").checked = draft.include_context !== false;

    if (draft.context_override && draft.context_override.trim()) {
      state.prompt.contextCustomized = true;
      $("contextHeaderEditor").value = draft.context_override;
      $("btnResetContext").classList.remove("hidden");
    } else {
      state.prompt.contextCustomized = false;
      $("btnResetContext").classList.add("hidden");
    }

    applyContextInfo(data.context);
    renderTemplateSelect();
    updateHistoryBadge();

    const agyBtn = $("btnDispatchAgyCli");
    agyBtn.title = state.prompt.agyAdapter.agy_cli
      ? `Dispatch via ${state.prompt.agyAdapter.agy_cli}`
      : "agy CLI not on PATH (clicking saves PROMPT.md + copies prompt as fallback)";

    const saveEl = $("promptSaveStatus");
    saveEl.textContent = state.prompt.isProjectLocal ? "Project .studio_prompts.json" : "Scratch Draft";
    saveEl.className = "save-pill saved";
    updatePromptMetrics();
  } catch (err) {
    appendLog({ ts: "UI", msg: `Prompt store note: ${err.message}` });
  }
}

export function updateHistoryBadge() {
  $("btnPromptHistory").textContent = `History (${state.prompt.history.length})`;
}

export function scheduleDraftAutoSave() {
  const proj = $("projectInput").value.trim();
  const body = $("promptBody").value;
  const includeContext = $("chkIncludeContext").checked;
  const contextOverride = state.prompt.contextCustomized ? $("contextHeaderEditor").value : "";

  // Instant browser localStorage backup
  try {
    localStorage.setItem(`scc_draft:${proj || "_scratch"}`, body);
  } catch {}
  updatePromptMetrics();

  const saveEl = $("promptSaveStatus");
  saveEl.textContent = "Saving…";
  saveEl.className = "save-pill saving";

  if (state.prompt.saveTimer) clearTimeout(state.prompt.saveTimer);
  state.prompt.saveTimer = setTimeout(async () => {
    try {
      const res = await api("/api/prompts/draft", {
        method: "PUT",
        body: JSON.stringify({
          project_dir: proj,
          body,
          include_context: includeContext,
          context_override: contextOverride,
        }),
      });
      state.prompt.storePath = res.store_path || state.prompt.storePath;
      state.prompt.isProjectLocal = Boolean(res.is_project_local);
      const t = new Date().toLocaleTimeString([], { hour12: false });
      saveEl.textContent = `Saved ${state.prompt.isProjectLocal ? "to project" : "scratch"} · ${t}`;
      saveEl.className = "save-pill saved";
    } catch (err) {
      saveEl.textContent = "Save failed";
      saveEl.className = "save-pill";
      appendLog({ ts: "UI", msg: `Auto-save warning: ${err.message}` });
    }
  }, 450);
}

export function showDispatchFeedback(msg, isError = false) {
  const el = $("dispatchFeedback");
  el.textContent = msg;
  el.className = isError ? "error-banner" : "success-banner";
  el.classList.remove("hidden");
}

export async function dispatchPrompt(target) {
  const proj = $("projectInput").value.trim();
  const body = ($("promptBody").value || "").trim() || "hello";
  const includeContext = $("chkIncludeContext").checked;
  const contextOverride = state.prompt.contextCustomized ? $("contextHeaderEditor").value : "";

  try {
    const res = await api("/api/prompts/dispatch", {
      method: "POST",
      body: JSON.stringify({
        target,
        env_id: state.selectedEnvId,
        env_ids: state.selectedEnvIds,
        model_id: state.selectedModelId,
        model_ids: state.selectedModelIds,
        project_dir: proj,
        body,
        include_context: includeContext,
        context_override: contextOverride,
      }),
    });
    if (Array.isArray(res.history)) {
      state.prompt.history = res.history;
      updateHistoryBadge();
    }
    let copiedNote = "";
    if (res.copy_to_clipboard && res.full_prompt) {
      const ok = await copyTextToClipboard(res.full_prompt);
      if (!ok) copiedNote = " (clipboard permission denied; use PROMPT.md)";
    }
    showDispatchFeedback((res.message || "Dispatched prompt.") + copiedNote, false);
  } catch (err) {
    showDispatchFeedback(err.message, true);
    appendLog({ ts: "UI", msg: `Dispatch ERROR: ${err.message}` });
  }
}

export function renderHistoryModal() {
  $("historyStorePath").textContent = state.prompt.storePath
    ? `Stored in: ${state.prompt.storePath}`
    : "No prompt history stored yet.";
  const container = $("historyList");
  container.innerHTML = "";
  if (!state.prompt.history.length) {
    container.innerHTML = '<p class="muted-note">No dispatched prompts in this project yet.</p>';
    return;
  }
  state.prompt.history.forEach((item) => {
    const card = document.createElement("div");
    card.className = "history-item";
    const ts = (item.timestamp || "").replace("T", " ").replace("Z", " UTC");
    card.innerHTML = `
      <div class="history-meta">
        <span><strong>${escapeHtml(item.target || "dispatch")}</strong> · ${escapeHtml(item.env_id || "")} · ${escapeHtml(item.model_id || "")}</span>
        <span>${escapeHtml(ts)}</span>
      </div>
      <pre class="history-snippet">${escapeHtml(item.prompt_body || item.full_prompt || "")}</pre>
      <div class="history-actions">
        <button class="btn btn-tiny" data-action="load">Load into Draft</button>
        <button class="btn btn-tiny" data-action="copy">Copy Full Prompt</button>
        <button class="btn btn-tiny" data-action="delete">Delete</button>
      </div>
    `;
    card.querySelector('[data-action="load"]').addEventListener("click", () => {
      $("promptBody").value = item.prompt_body || "";
      $("chkIncludeContext").checked = item.include_context !== false;
      scheduleDraftAutoSave();
      closeModal("modalPromptHistory");
    });
    card.querySelector('[data-action="copy"]').addEventListener("click", async () => {
      await copyTextToClipboard(item.full_prompt || item.prompt_body || "");
      showDispatchFeedback("Copied historical prompt to clipboard.", false);
    });
    card.querySelector('[data-action="delete"]').addEventListener("click", async () => {
      const qs = new URLSearchParams({
        project_dir: $("projectInput").value.trim(),
        id: item.id,
      });
      const res = await api(`/api/prompts/history?${qs.toString()}`, { method: "DELETE" });
      state.prompt.history = res.history || [];
      updateHistoryBadge();
      renderHistoryModal();
    });
    container.appendChild(card);
  });
}

export function initComposer() {
  $("promptBody").addEventListener("input", scheduleDraftAutoSave);

  $("chkIncludeContext").addEventListener("change", scheduleDraftAutoSave);

  $("contextHeaderEditor").addEventListener("input", () => {
    state.prompt.contextCustomized = true;
    $("btnResetContext").classList.remove("hidden");
    scheduleDraftAutoSave();
  });

  $("btnToggleContextPreview").addEventListener("click", () => {
    $("contextPreviewWrap").classList.toggle("hidden");
  });

  $("btnRefreshContext").addEventListener("click", () => {
    state.prompt.contextCustomized = false;
    $("btnResetContext").classList.add("hidden");
    refreshPromptContext();
  });

  $("btnResetContext").addEventListener("click", () => {
    state.prompt.contextCustomized = false;
    $("btnResetContext").classList.add("hidden");
    $("contextHeaderEditor").value = state.prompt.autoContextHeader;
    scheduleDraftAutoSave();
  });

  $("btnInsertTemplate").addEventListener("click", () => {
    const val = $("templateSelect").value;
    if (!val || !val.includes("::")) return;
    const [groupKey, tplId] = val.split("::");
    const tpl = (state.prompt.templates[groupKey] || []).find((t) => t.id === tplId);
    if (!tpl) return;
    const cur = $("promptBody").value.trim();
    $("promptBody").value = cur ? `${cur}\n\n${tpl.body}` : tpl.body;
    scheduleDraftAutoSave();
    $("promptBody").focus();
  });

  $("btnClearPrompt").addEventListener("click", () => {
    $("promptBody").value = "";
    $("dispatchFeedback").classList.add("hidden");
    scheduleDraftAutoSave();
    $("promptBody").focus();
  });

  $("btnPromptHistory").addEventListener("click", () => {
    renderHistoryModal();
    openModal("modalPromptHistory");
  });

  $("btnDispatchAntigravity").addEventListener("click", () => dispatchPrompt("antigravity_prompt_md"));

  $("btnDispatchOpencodeRun").addEventListener("click", () => dispatchPrompt("opencode_run"));

  $("btnDispatchOpencodeWeb").addEventListener("click", () => dispatchPrompt("opencode_web"));

  $("btnDispatchOpenWebUI").addEventListener("click", () => dispatchPrompt("open_webui"));

  $("btnDispatchAgyCli").addEventListener("click", () => dispatchPrompt("agy_cli"));
}
