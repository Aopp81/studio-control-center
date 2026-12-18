/* Studio Control Center v2 — Phase 3: Preflight Doctor & Auto-Preflight */

import { $, state } from "./state.js";
import {
  api,
  appendLog,
  closeModal,
  escapeHtml,
  openModal,
} from "./api.js";
import {
  getMissingSections,
  getSelectionSignature,
  isSelectionComplete,
  renderEnvironments,
  renderModels,
  updateHints,
} from "./panels.js";
import { dispatchPrompt, scheduleDraftAutoSave, showDispatchFeedback } from "./composer.js";

export function getCurrentComboKey() {
  const eKey = (state.selectedEnvIds || []).join("+") || state.selectedEnvId;
  const mKey = (state.selectedModelIds || []).join("+") || state.selectedModelId;
  const iKey = (state.selectedIfaceIds || []).join("+") || state.selectedIfaceId;
  return `${eKey}::${mKey}::${iKey}`;
}

export function cancelAutoPreflight() {
  if (state.autoPreflightTimer) {
    clearTimeout(state.autoPreflightTimer);
    state.autoPreflightTimer = null;
  }
  if (state.preflightAbort) {
    try {
      state.preflightAbort.abort();
    } catch {}
    state.preflightAbort = null;
  }
  state.preflightInFlight = false;
}

export function scheduleAutoPreflight() {
  cancelAutoPreflight();
  state.preflightSeq += 1;
  const seq = state.preflightSeq;

  if (!isSelectionComplete()) {
    state.lastAutoPreflightSig = "";
    updateComboBadge();
    return;
  }

  const sig = getSelectionSignature();
  if (sig === state.lastAutoPreflightSig && state.lastPreflight) {
    updateComboBadge();
    return;
  }

  // Debounce 850ms so rapid checkbox clicking never spams SSH probes
  state.preflightInFlight = true;
  updateComboBadge();

  state.autoPreflightTimer = setTimeout(async () => {
    state.autoPreflightTimer = null;
    if (seq !== state.preflightSeq || !isSelectionComplete()) return;
    const ctrl = new AbortController();
    state.preflightAbort = ctrl;
    try {
      const data = await api("/api/preflight/check", {
        method: "POST",
        signal: ctrl.signal,
        body: JSON.stringify({
          env_id: state.selectedEnvId,
          env_ids: state.selectedEnvIds,
          model_id: state.selectedModelId,
          model_ids: state.selectedModelIds,
          iface_id: state.selectedIfaceId,
          iface_ids: state.selectedIfaceIds,
          project_dir: $("projectInput").value.trim(),
          quiet: true,
        }),
      });
      if (seq !== state.preflightSeq) return;
      state.preflightInFlight = false;
      state.preflightAbort = null;
      state.lastAutoPreflightSig = sig;
      state.lastPreflight = data;
      if (data.verified_combos) {
        state.verifiedCombos = data.verified_combos;
      }
      updateComboBadge();
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (seq !== state.preflightSeq) return;
      state.preflightInFlight = false;
      state.preflightAbort = null;
      updateComboBadge();
    }
  }, 850);
}

export function updateComboBadge() {
  const btn = $("btnComboBadge");
  if (!btn) return;

  if (!isSelectionComplete()) {
    const missing = getMissingSections();
    btn.disabled = true;
    btn.className = "combo-pill combo-unverified";
    btn.textContent = "○ Tick Sections 1, 2 & 3";
    btn.title = `Preflight activates once all 3 sections have a tick. Missing: ${missing.join(", ")}`;
    return;
  }

  btn.disabled = false;
  if (state.preflightInFlight) {
    btn.className = "combo-pill combo-checking";
    btn.textContent = "⟳ Checking Preflight…";
    btn.title = "Auto-running deterministic preflight for your selected combination (click to open details)";
    return;
  }

  const eIds = state.selectedEnvIds || [];
  const mIds = state.selectedModelIds || [];
  const iIds = state.selectedIfaceIds || [];
  const entries = [];
  eIds.forEach((eid) => {
    mIds.forEach((mid) => {
      iIds.forEach((iid) => {
        entries.push(state.verifiedCombos?.[`${eid}::${mid}::${iid}`]);
      });
    });
  });

  if (entries.length === 1) {
    const entry = entries[0];
    const key = getCurrentComboKey();
    if (!entry) {
      btn.className = "combo-pill combo-unverified";
      btn.textContent = "○ Unverified Combo";
      btn.title = `No preflight cached for ${key}. Click to run Preflight Doctor.`;
      return;
    }
    if (entry.status === "pass") {
      btn.className = "combo-pill combo-pass";
      btn.textContent = "✓ Combo Verified";
    } else if (entry.status === "warn") {
      const wc = (entry.warning_ids || []).length;
      btn.className = "combo-pill combo-warn";
      btn.textContent = `⚠ ${wc || 1} Warning${wc === 1 ? "" : "s"}`;
    } else {
      const fc = (entry.failing_ids || []).length;
      btn.className = "combo-pill combo-fail";
      btn.textContent = `✕ ${fc || 1} Check${fc === 1 ? "" : "s"} Failed`;
    }
    btn.title = `${entry.summary || entry.status} (${entry.verified_at || ""}) — click to inspect`;
    return;
  }

  // Multi-select rollup across all (env x model x iface) cached entries
  const failCount = entries.filter((e) => e && e.status === "fail").length;
  const warnCount = entries.filter((e) => e && e.status === "warn").length;
  const passCount = entries.filter((e) => e && e.status === "pass").length;
  if (failCount > 0) {
    btn.className = "combo-pill combo-fail";
    btn.textContent = `✕ ${failCount}/${entries.length} Failed`;
  } else if (warnCount > 0) {
    btn.className = "combo-pill combo-warn";
    btn.textContent = `⚠ ${warnCount}/${entries.length} Warnings`;
  } else if (passCount === entries.length) {
    btn.className = "combo-pill combo-pass";
    btn.textContent = `✓ ${passCount} Combos Verified`;
  } else {
    btn.className = "combo-pill combo-unverified";
    btn.textContent = `○ ${passCount}/${entries.length} Verified`;
  }
  btn.title = `Multi-select preflight rollup (${eIds.length} app × ${mIds.length} model × ${iIds.length} UI) — click to inspect`;
}

export function showPreflightTab(tabName) {
  document.querySelectorAll("[data-pftab]").forEach((b) => {
    b.classList.toggle("active", b.dataset.pftab === tabName);
  });
  $("pfTabChecks").classList.toggle("hidden", tabName !== "checks");
  $("pfTabMatrix").classList.toggle("hidden", tabName !== "matrix");
  if (tabName === "matrix") renderPreflightMatrix();
}

export function renderPreflightMatrix() {
  const container = $("pfMatrixList");
  container.innerHTML = "";
  const entries = Object.values(state.verifiedCombos || {});
  if (!entries.length) {
    container.innerHTML = '<p class="muted-note">No combos checked yet. Run Preflight Doctor to populate verified_combos.json.</p>';
    return;
  }
  entries.sort((a, b) => String(b.verified_at || "").localeCompare(String(a.verified_at || "")));
  entries.forEach((e) => {
    const row = document.createElement("div");
    row.className = `pf-row pf-${e.status || "warn"}`;
    row.innerHTML = `
      <div class="pf-row-top">
        <span class="pf-row-left">
          <span class="pf-status-tag pf-status-${e.status || "warn"}">${escapeHtml(e.status || "unknown")}</span>
          <span>${escapeHtml(e.env_id)} × ${escapeHtml(e.model_id)} × ${escapeHtml(e.iface_id)}</span>
        </span>
        <span class="muted-note">${escapeHtml((e.verified_at || "").replace("T", " ").replace("Z", " UTC"))}</span>
      </div>
      <div class="pf-detail">${escapeHtml(e.summary || "")}</div>
    `;
    container.appendChild(row);
  });
}

export function renderPreflightReport(data) {
  state.lastPreflight = data;
  if (data.verified_combos) {
    state.verifiedCombos = data.verified_combos;
    updateComboBadge();
  }
  const rep = data.report;
  $("preflightComboTitle").textContent = `${rep.env_label} × ${rep.model_label} × ${rep.iface_label || rep.iface_id}`;

  const banner = $("pfSummaryBanner");
  const checks = rep.checks || [];
  const fails = checks.filter((c) => c.status === "fail").length;
  const warns = checks.filter((c) => c.status === "warn").length;
  const passes = checks.filter((c) => c.status === "pass").length;

  if (rep.overall_status === "pass") {
    banner.className = "success-banner";
    banner.textContent = `ALL CLEAR — ${passes}/${checks.length} deterministic checks passed!`;
  } else if (rep.overall_status === "warn") {
    banner.className = "warn-banner";
    banner.textContent = `READY WITH WARNINGS — ${passes} passed, ${warns} warning(s).`;
  } else {
    banner.className = "error-banner";
    banner.textContent = `SETUP NEEDED — ${fails} failed, ${warns} warning(s), ${passes} passed.`;
  }

  const list = $("pfChecksList");
  list.innerHTML = "";
  checks.forEach((c) => {
    const row = document.createElement("div");
    row.className = `pf-row pf-${c.status}`;
    row.innerHTML = `
      <div class="pf-row-top">
        <span class="pf-row-left">
          <span class="pf-status-tag pf-status-${c.status}">${escapeHtml(c.status)}</span>
          <span>${escapeHtml(c.label)}</span>
          <span class="badge">${escapeHtml(c.category)}</span>
        </span>
        ${c.auto_fix_id && c.status !== "pass" ? `<button class="btn btn-tiny" data-autofix="${escapeHtml(c.auto_fix_id)}">Safe Auto-Fix</button>` : ""}
      </div>
      <div class="pf-detail">${escapeHtml(c.detail)}</div>
      ${c.remediation_hint ? `<div class="pf-hint">→ ${escapeHtml(c.remediation_hint)}</div>` : ""}
    `;
    const fixBtn = row.querySelector("[data-autofix]");
    if (fixBtn) {
      fixBtn.addEventListener("click", () => runSafeAutoFix(fixBtn.dataset.autofix));
    }
    list.appendChild(row);
  });

  const aiBox = $("pfAiBox");
  if (data.ai_remediation_prompt && rep.overall_status !== "pass") {
    aiBox.classList.remove("hidden");
  } else {
    aiBox.classList.add("hidden");
  }
}

export async function runPreflightDoctor(openDialog = true, { forceFresh = false } = {}) {
  if (!isSelectionComplete()) {
    appendLog({ ts: "UI", msg: `Note: Tick at least one option in ${getMissingSections().join(", ")} to run Preflight.` });
    return;
  }

  const sig = getSelectionSignature();
  if (openDialog && !forceFresh && state.lastPreflight && state.lastAutoPreflightSig === sig && !state.preflightInFlight) {
    showPreflightTab("checks");
    $("pfFeedback").classList.add("hidden");
    renderPreflightReport(state.lastPreflight);
    openModal("modalPreflight");
    return;
  }

  cancelAutoPreflight();
  state.preflightSeq += 1;
  const seq = state.preflightSeq;

  if (openDialog) {
    showPreflightTab("checks");
    $("pfFeedback").classList.add("hidden");
    $("pfSummaryBanner").className = "warn-banner";
    $("pfSummaryBanner").textContent = "Running deterministic preflight checks (SSH, ports, MCP binaries, UFW rules, project scaffold)…";
    $("pfChecksList").innerHTML = "";
    $("pfAiBox").classList.add("hidden");
    openModal("modalPreflight");
  }
  try {
    const data = await api("/api/preflight/check", {
      method: "POST",
      body: JSON.stringify({
        env_id: state.selectedEnvId,
        env_ids: state.selectedEnvIds,
        model_id: state.selectedModelId,
        model_ids: state.selectedModelIds,
        iface_id: state.selectedIfaceId,
        iface_ids: state.selectedIfaceIds,
        project_dir: $("projectInput").value.trim(),
      }),
    });
    if (seq !== state.preflightSeq) return;
    state.lastAutoPreflightSig = sig;
    renderPreflightReport(data);
  } catch (err) {
    $("pfSummaryBanner").className = "error-banner";
    $("pfSummaryBanner").textContent = `Preflight error: ${err.message}`;
  }
}

export async function runSafeAutoFix(fixId) {
  const fb = $("pfFeedback");
  fb.classList.add("hidden");
  try {
    const res = await api("/api/preflight/autofix", {
      method: "POST",
      body: JSON.stringify({
        fix_id: fixId,
        env_id: state.selectedEnvId,
        env_ids: state.selectedEnvIds,
        model_id: state.selectedModelId,
        model_ids: state.selectedModelIds,
        iface_id: state.selectedIfaceId,
        iface_ids: state.selectedIfaceIds,
        project_dir: $("projectInput").value.trim(),
      }),
    });
    if (res.switched_model_id) {
      state.selectedModelIds = [res.switched_model_id];
      state.selectedModelId = res.switched_model_id;
      renderEnvironments();
      renderModels();
      updateHints();
    }
    state.lastAutoPreflightSig = getSelectionSignature();
    fb.textContent = res.message || "Safe auto-fix applied.";
    fb.className = "success-banner";
    fb.classList.remove("hidden");
    renderPreflightReport(res);
  } catch (err) {
    fb.textContent = `Auto-fix error: ${err.message}`;
    fb.className = "error-banner";
    fb.classList.remove("hidden");
  }
}

export function initPreflight() {
  document.querySelectorAll("[data-pftab]").forEach((b) => {
    b.addEventListener("click", () => showPreflightTab(b.dataset.pftab));
  });

  $("btnPreflightTop").addEventListener("click", () => runPreflightDoctor(true, { forceFresh: false }));

  $("btnComboBadge").addEventListener("click", () => runPreflightDoctor(true, { forceFresh: false }));

  $("btnRerunPreflight").addEventListener("click", () => runPreflightDoctor(true, { forceFresh: true }));

  $("btnMarkVerified").addEventListener("click", async () => {
    try {
      const res = await api("/api/preflight/verify", {
        method: "POST",
        body: JSON.stringify({
          env_id: state.selectedEnvId,
          env_ids: state.selectedEnvIds,
          model_id: state.selectedModelId,
          model_ids: state.selectedModelIds,
          iface_id: state.selectedIfaceId,
          iface_ids: state.selectedIfaceIds,
          note: "Verified live in Studio",
        }),
      });
      state.verifiedCombos = res.verified_combos || state.verifiedCombos;
      updateComboBadge();
      renderPreflightMatrix();
      const fb = $("pfFeedback");
      fb.textContent = `Marked ${getCurrentComboKey()} as verified in verified_combos.json.`;
      fb.className = "success-banner";
      fb.classList.remove("hidden");
    } catch (err) {
      appendLog({ ts: "UI", msg: `ERROR marking verified: ${err.message}` });
    }
  });

  $("btnPfLoadComposer").addEventListener("click", () => {
    const promptText = state.lastPreflight?.ai_remediation_prompt || "";
    if (!promptText) return;
    $("promptBody").value = promptText;
    $("chkIncludeContext").checked = false; // Preflight prompt already embeds complete hardware/combo diagnostics
    scheduleDraftAutoSave();
    closeModal("modalPreflight");
    $("composerPanel").scrollIntoView({ behavior: "smooth", block: "center" });
    showDispatchFeedback("Loaded safety-guarded AI setup prompt into Composer — choose Antigravity, OpenCode, or Open WebUI to run.", false);
  });

  $("btnPfCopyAntigravity").addEventListener("click", async () => {
    const promptText = state.lastPreflight?.ai_remediation_prompt || "";
    if (!promptText) return;
    $("promptBody").value = promptText;
    $("chkIncludeContext").checked = false;
    closeModal("modalPreflight");
    await dispatchPrompt("antigravity_prompt_md");
  });
}
