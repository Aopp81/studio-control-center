/* Studio Control Center v2 — Phase 4: Hybrid Onboarding, HF Inspector & Pluggable Assistant */

import { $, state } from "./state.js";
import {
  api,
  appendLog,
  closeModal,
  escapeHtml,
  openModal,
} from "./api.js";
import { renderAllConfig, renderAssistantBadge } from "./panels.js";
import { dispatchPrompt, scheduleDraftAutoSave, showDispatchFeedback } from "./composer.js";

export function showOnboardingTab(tabName) {
  state.onboarding.activeTab = tabName;
  document.querySelectorAll("[data-obtab]").forEach((b) => {
    b.classList.toggle("active", b.dataset.obtab === tabName);
  });
  $("obTabWizard").classList.toggle("hidden", tabName !== "wizard");
  $("obTabHf").classList.toggle("hidden", tabName !== "hf");
  $("obTabHandoff").classList.toggle("hidden", tabName !== "handoff");
  $("obTabCatalog").classList.toggle("hidden", tabName !== "catalog");
  if (tabName === "catalog") renderStarterCatalog();
  if (tabName === "handoff") renderHandoffAttachments();
}

export function showWizardKind(kind) {
  state.onboarding.activeWizKind = kind;
  document.querySelectorAll("[data-wizkind]").forEach((b) => {
    b.classList.toggle("active", b.dataset.wizkind === kind);
  });
  $("wizFormModel").classList.toggle("hidden", kind !== "model");
  $("wizFormEnv").classList.toggle("hidden", kind !== "environment");
  $("wizFormIface").classList.toggle("hidden", kind !== "interface");
  clearWizardMessages();
}

export function clearWizardMessages() {
  $("wizError").classList.add("hidden");
  $("wizWarn").classList.add("hidden");
  $("wizSuccess").classList.add("hidden");
  $("wizPreview").classList.add("hidden");
}

export function updateBackendFieldVisibility() {
  const backends = state.onboarding.meta?.backends || [];
  const chosenId = $("wizModBackend").value;
  const info = backends.find((b) => b.id === chosenId);
  $("wizBackendDesc").textContent = info ? info.description : "";
  const activeFields = new Set(info?.fields || []);
  document.querySelectorAll("#wizModAdapterFields [data-afield]").forEach((el) => {
    const f = el.dataset.afield;
    el.classList.toggle("hidden", activeFields.size > 0 && !activeFields.has(f));
  });
  if (activeFields.size === 0) {
    document.querySelectorAll("#wizModAdapterFields [data-afield]").forEach((el) => el.classList.add("hidden"));
  }
}

export function renderUsedPortsHint(usedPorts) {
  if (!usedPorts) return;
  const locals = [...new Set((usedPorts.local || []).map((p) => p.port))].sort((a, b) => a - b);
  $("wizUsedPortsHint").textContent = locals.length ? `Used local ports: ${locals.map((p) => `:${p}`).join(", ")}` : "";
}

export async function openOnboardingModal(tabName = "wizard", wizKind = "model") {
  clearWizardMessages();
  try {
    const meta = await api("/api/onboarding/meta");
    state.onboarding.meta = meta;
    if (meta.assistant_status) {
      state.assistantStatus = meta.assistant_status;
      renderAssistantBadge();
    }

    const sel = $("wizModBackend");
    const prevVal = sel.value;
    sel.innerHTML = "";
    (meta.backends || []).forEach((b) => {
      const opt = document.createElement("option");
      opt.value = b.id;
      opt.textContent = b.label;
      sel.appendChild(opt);
    });
    if (prevVal && (meta.backends || []).some((b) => b.id === prevVal)) sel.value = prevVal;
    updateBackendFieldVisibility();

    const dl = $("wizHostDatalist");
    dl.innerHTML = "";
    (meta.hosts || []).forEach((h) => {
      const opt = document.createElement("option");
      opt.value = h;
      dl.appendChild(opt);
    });
    if (!$("wizModHost").value.trim() && meta.hosts?.length) {
      $("wizModHost").value = meta.hosts[0];
    }
    renderUsedPortsHint(meta.used_ports);
  } catch (err) {
    appendLog({ ts: "UI", msg: `Onboarding meta note: ${err.message}` });
  }
  showWizardKind(wizKind);
  showOnboardingTab(tabName);
  openModal("modalOnboarding");
}

export function collectWizardPayload() {
  const kind = state.onboarding.activeWizKind;
  if (kind === "model") {
    return {
      id: $("wizModId").value.trim(),
      label: $("wizModLabel").value.trim(),
      backend: $("wizModBackend").value,
      host_id: $("wizModHost").value.trim(),
      exclusive_groups: $("wizModGroups").value.trim(),
      health_url: $("wizModHealth").value.trim(),
      tunnel_local_port: Number($("wizModTunnelLocal").value || 0),
      tunnel_remote_port: Number($("wizModTunnelRemote").value || 0),
      opencode_model: $("wizModOcModel").value.trim(),
      openwebui_preset_suffix: $("wizModOwuiSuffix").value.trim(),
      llama_swap_model: $("wizAfLlamaSwap").value.trim(),
      container_name: $("wizAfContainer").value.trim(),
      start_cmd: $("wizAfStartCmd").value.trim(),
      stop_cmd: $("wizAfStopCmd").value.trim(),
      base_url: $("wizAfBaseUrl").value.trim(),
      ollama_model: $("wizAfOllamaModel").value.trim(),
      model_name: $("wizAfModelName").value.trim(),
      member_model_ids: $("wizAfMembers").value.trim(),
      poll_timeout_secs: $("wizAfPollTimeout").value.trim(),
      notes: $("wizModNotes").value.trim(),
      hf_repo: $("wizModHfRepo").value.trim(),
    };
  }
  if (kind === "environment") {
    return {
      id: $("wizEnvId").value.trim(),
      label: $("wizEnvLabel").value.trim(),
      category: $("wizEnvCategory").value,
      app_kind: $("wizEnvAppKind").value.trim(),
      bridge_mode: $("wizEnvBridgeMode").value,
      process_name: $("wizEnvProcName").value.trim(),
      local_port: Number($("wizEnvLocalPort").value || 0),
      remote_port: Number($("wizEnvRemotePort").value || 0),
      opencode_profile: $("wizEnvOcProfile").value.trim(),
      exe: $("wizEnvExe").value.trim(),
      mcpo_cmd: $("wizEnvMcpoCmd").value.trim(),
      url: $("wizEnvUrl").value.trim(),
      hint: $("wizEnvHint").value.trim(),
    };
  }
  return {
    id: $("wizIfaceId").value.trim(),
    label: $("wizIfaceLabel").value.trim(),
    help: $("wizIfaceHelp").value.trim(),
  };
}

export function prefillModelWizard(prefill) {
  if (!prefill) return;
  showWizardKind("model");
  showOnboardingTab("wizard");
  $("wizModId").value = prefill.id || "";
  $("wizModLabel").value = prefill.label || "";
  if (prefill.backend) $("wizModBackend").value = prefill.backend;
  updateBackendFieldVisibility();
  $("wizModHost").value = prefill.host_id || "lead";
  $("wizModGroups").value = Array.isArray(prefill.exclusive_groups)
    ? prefill.exclusive_groups.join(", ")
    : (prefill.exclusive_groups || "");
  $("wizModHealth").value = prefill.health_url || "";
  $("wizModTunnelLocal").value = prefill.tunnel_local_port || 0;
  $("wizModTunnelRemote").value = prefill.tunnel_remote_port || 0;
  $("wizModOcModel").value = prefill.opencode_model || "";
  $("wizModOwuiSuffix").value = prefill.openwebui_preset_suffix || "";
  const ac = prefill.adapter_config || {};
  $("wizAfLlamaSwap").value = ac.llama_swap_model || "";
  $("wizAfContainer").value = ac.container_name || "";
  $("wizAfStartCmd").value = ac.start_cmd || "";
  $("wizAfStopCmd").value = ac.stop_cmd || "";
  $("wizAfBaseUrl").value = ac.base_url || "";
  $("wizAfOllamaModel").value = ac.ollama_model || "";
  $("wizAfModelName").value = ac.model_name || "";
  $("wizAfMembers").value = Array.isArray(ac.member_model_ids) ? ac.member_model_ids.join(", ") : "";
  $("wizAfPollTimeout").value = ac.poll_timeout_secs || "";
  $("wizModNotes").value = prefill.notes || "";
  $("wizModHfRepo").value = prefill.hf_repo || "";
}

export function renderHfReport(rep) {
  state.onboarding.lastHfReport = rep;
  const fp = rep.footprint || {};
  const arch = rep.architecture || {};
  const caps = rep.capabilities || {};

  const capBadges = [];
  if (caps.vision) capBadges.push('<span class="badge badge-cat">Vision</span>');
  if (caps.tool_calling) capBadges.push('<span class="badge badge-backend">Tools</span>');
  if (caps.reasoning) capBadges.push('<span class="badge">Reasoning</span>');
  if (caps.moe) capBadges.push('<span class="badge">MoE</span>');
  if (rep.gated) capBadges.push('<span class="badge">Gated</span>');

  const ctxStr = arch.max_context
    ? (arch.max_context >= 1024 ? `${Math.round(arch.max_context / 1024)}K` : String(arch.max_context))
    : "unknown";
  const moeStr = arch.is_moe && arch.num_experts
    ? `${arch.num_experts} experts (${arch.active_experts || "?"} active)`
    : (arch.is_moe ? "MoE" : "Dense");

  $("hfSummaryCard").innerHTML = `
    <div class="hf-summary-top">
      <a class="hf-repo-link" href="${escapeHtml(rep.url)}" target="_blank" rel="noopener">${escapeHtml(rep.repo_id)}</a>
      <div class="badges">${capBadges.join("")}</div>
    </div>
    <div class="hf-stats-grid">
      <div class="hf-stat-box">
        <div class="hf-stat-label">Weight Footprint</div>
        <div class="hf-stat-val">${fp.weights_gb ? `${fp.weights_gb} GB` : "Unknown"}</div>
      </div>
      <div class="hf-stat-box">
        <div class="hf-stat-label">Est. Runtime (w/ KV)</div>
        <div class="hf-stat-val">${fp.total_required_gb ? `~${fp.total_required_gb} GB` : "Unknown"}</div>
      </div>
      <div class="hf-stat-box">
        <div class="hf-stat-label">Quantization</div>
        <div class="hf-stat-val">${escapeHtml(arch.quantization || "Unknown")}</div>
      </div>
      <div class="hf-stat-box">
        <div class="hf-stat-label">Architecture / Context</div>
        <div class="hf-stat-val">${escapeHtml(arch.model_type || "unknown")} · ${escapeHtml(ctxStr)} · ${escapeHtml(moeStr)}</div>
      </div>
    </div>
    <div class="muted-note">
      License: ${escapeHtml(rep.license || "unspecified")} · Params: ${fp.total_params_b ? `${fp.total_params_b}B` : "n/a"} · Likes: ${(rep.likes || 0).toLocaleString()} · Downloads: ${(rep.downloads || 0).toLocaleString()}
    </div>
  `;

  $("hfFootprintSource").textContent = fp.source ? `Source: ${fp.source}` : "";

  const fitGrid = $("hfFitMatrix");
  fitGrid.innerHTML = "";
  (rep.fit_matrix || []).forEach((n) => {
    const card = document.createElement("div");
    card.className = `fit-card fit-${n.fit}`;
    const fitLabel = n.fit === "optimal" ? "OPTIMAL FIT" : n.fit === "tight" ? "TIGHT FIT" : n.fit === "no_fit" ? "TOO LARGE" : "UNKNOWN";
    card.innerHTML = `
      <div class="fit-card-top">
        <span>${escapeHtml(n.label)}</span>
        <span class="fit-tag fit-tag-${n.fit}">${fitLabel}</span>
      </div>
      <div class="muted-note">Usable budget: ~${n.usable_gb} GB · Backend: <code>${escapeHtml(n.recommended_backend)}</code>${n.configured ? "" : " · (profile)"}</div>
      <div class="pf-detail">${escapeHtml(n.note)}</div>
    `;
    fitGrid.appendChild(card);
  });

  const ggufs = fp.gguf_variants || [];
  if (ggufs.length) {
    $("hfGgufWrap").classList.remove("hidden");
    $("hfGgufList").innerHTML = ggufs
      .map((g) => `<span class="badge">${escapeHtml(g.name)} (${g.size_gb} GB)</span>`)
      .join("");
  } else {
    $("hfGgufWrap").classList.add("hidden");
  }

  $("hfResultWrap").classList.remove("hidden");
}

export async function runHfInspect(repoOverride = "") {
  const repoId = (repoOverride || $("hfRepoInput").value).trim();
  if (!repoId) return;
  $("hfRepoInput").value = repoId;
  $("hfError").classList.add("hidden");
  $("hfResultWrap").classList.add("hidden");
  $("hfLoading").classList.remove("hidden");
  try {
    const rep = await api("/api/onboarding/hf/inspect", {
      method: "POST",
      body: JSON.stringify({ repo_id: repoId }),
    });
    renderHfReport(rep);
  } catch (err) {
    $("hfError").textContent = err.message;
    $("hfError").classList.remove("hidden");
  } finally {
    $("hfLoading").classList.add("hidden");
  }
}

export function renderHandoffAttachments() {
  const bar = $("handoffAttachedBar");
  const chips = [];
  if (state.onboarding.lastHfReport) {
    const r = state.onboarding.lastHfReport;
    chips.push(`<span class="badge badge-backend">HF Attached: ${escapeHtml(r.repo_id)} (~${r.footprint?.total_required_gb || "?"} GB)</span>`);
  }
  if (state.onboarding.lastGithubReport) {
    const g = state.onboarding.lastGithubReport;
    chips.push(`<span class="badge badge-cat">GitHub Attached: ${escapeHtml(g.repo)} (${escapeHtml(g.language || "repo")})</span>`);
  }
  if (chips.length) {
    bar.innerHTML = chips.join("");
    bar.classList.remove("hidden");
  } else {
    bar.classList.add("hidden");
  }
}

export async function generateTier2Handoff() {
  $("handoffError").classList.add("hidden");
  try {
    const res = await api("/api/onboarding/ai-handoff", {
      method: "POST",
      body: JSON.stringify({
        goal_kind: $("handoffGoalKind").value,
        user_notes: $("handoffNotes").value.trim(),
        hf_report: state.onboarding.lastHfReport,
        github_report: state.onboarding.lastGithubReport,
      }),
    });
    state.onboarding.lastHandoffPrompt = res.prompt || "";
    $("handoffPromptPreview").value = state.onboarding.lastHandoffPrompt;
    $("handoffPromptPreview").classList.remove("hidden");
    $("btnHandoffToComposer").classList.remove("hidden");
    $("btnHandoffAntigravity").classList.remove("hidden");
  } catch (err) {
    $("handoffError").textContent = err.message;
    $("handoffError").classList.remove("hidden");
  }
}

export function renderStarterCatalog() {
  const grid = $("starterCatalogList");
  const catalog = state.onboarding.meta?.starter_catalog || [];
  grid.innerHTML = "";
  catalog.forEach((item) => {
    const card = document.createElement("div");
    card.className = "catalog-card";
    const caps = (item.capabilities || []).map((c) => `<span class="badge badge-cat">${escapeHtml(c)}</span>`).join("");
    card.innerHTML = `
      <div class="pf-row-top">
        <span class="badge badge-backend">${escapeHtml(item.tier_label)}</span>
        <span class="muted-note">~${item.est_vram_gb} GB</span>
      </div>
      <h4>${escapeHtml(item.title)}</h4>
      <div class="muted-note">${escapeHtml(item.description)}</div>
      <div class="badges">${caps}</div>
      <div class="catalog-actions">
        ${item.hf_repo ? `<button class="btn btn-tiny" data-cat-hf="${escapeHtml(item.hf_repo)}">Inspect on HF</button>` : ""}
        <button class="btn btn-accent btn-tiny" data-cat-prefill="${escapeHtml(item.id)}">Pre-fill Add Wizard</button>
      </div>
    `;
    const hfBtn = card.querySelector("[data-cat-hf]");
    if (hfBtn) {
      hfBtn.addEventListener("click", () => {
        showOnboardingTab("hf");
        runHfInspect(hfBtn.dataset.catHf);
      });
    }
    card.querySelector("[data-cat-prefill]").addEventListener("click", () => {
      prefillModelWizard(item.wizard_prefill);
    });
    grid.appendChild(card);
  });
}

export function updateAssistantCloudSectionVisibility() {
  const needsCloud = $("asstProvider").value === "cloud_api" || $("asstOfflineFallback").value === "cloud_api";
  $("asstCloudSection").classList.toggle("cloud-dimmed", !needsCloud);
}

export async function openAssistantModal() {
  $("asstError").classList.add("hidden");
  $("asstSuccess").classList.add("hidden");
  try {
    const data = await api("/api/assistant/settings");
    state.assistantStatus = data;
    renderAssistantBadge();
    const s = data.settings || {};

    $("assistantStatusBanner").textContent = data.active_summary || "Assistant configured.";
    $("assistantStatusBanner").className = data.sparks_online || s.provider !== "active_studio_model" ? "success-banner" : "warn-banner";

    const mSel = $("asstStudioModel");
    mSel.innerHTML = "";
    (state.config?.models || [])
      .filter((m) => m.backend !== "noop")
      .forEach((m) => {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = m.label;
        mSel.appendChild(opt);
      });

    $("asstProvider").value = s.provider || "active_studio_model";
    $("asstDispatch").value = s.preferred_dispatch || "composer";
    if (s.studio_model_id) mSel.value = s.studio_model_id;
    $("asstOfflineFallback").value = s.fallback_when_offline || "antigravity";
    $("asstCloudPreset").value = s.cloud_preset || "antigravity";
    $("asstCloudModel").value = s.cloud_model || "";
    $("asstCloudBaseUrl").value = s.cloud_base_url || "";
    $("asstCloudKeyEnv").value = s.cloud_api_key_env || "";
    $("asstKeyEnvStatus").textContent = s.cloud_api_key_env
      ? (data.cloud_api_key_env_present
          ? `Environment variable '${s.cloud_api_key_env}' is set in the current OS session.`
          : `Environment variable '${s.cloud_api_key_env}' is not currently set in this session.`)
      : "Zero secrets stored on disk: specify an env var name (e.g. GEMINI_API_KEY) when using a Cloud API.";
    updateAssistantCloudSectionVisibility();
    openModal("modalAssistant");
  } catch (err) {
    appendLog({ ts: "UI", msg: `ERROR loading assistant settings: ${err.message}` });
  }
}

export function initOnboarding() {
  document.querySelectorAll("[data-obtab]").forEach((b) => {
    b.addEventListener("click", () => showOnboardingTab(b.dataset.obtab));
  });

  document.querySelectorAll("[data-wizkind]").forEach((b) => {
    b.addEventListener("click", () => showWizardKind(b.dataset.wizkind));
  });

  $("wizModBackend").addEventListener("change", () => {
    updateBackendFieldVisibility();
    const backends = state.onboarding.meta?.backends || [];
    const info = backends.find((b) => b.id === $("wizModBackend").value);
    if (info?.default_health && !$("wizModHealth").value.trim()) {
      $("wizModHealth").placeholder = info.default_health;
    }
  });

  $("btnWizValidate").addEventListener("click", async () => {
    clearWizardMessages();
    try {
      const res = await api("/api/onboarding/wizard/validate", {
        method: "POST",
        body: JSON.stringify({
          kind: state.onboarding.activeWizKind,
          payload: collectWizardPayload(),
          allow_update: $("wizAllowUpdate").checked,
        }),
      });
      if (!res.valid) {
        $("wizError").textContent = (res.errors || []).join(" · ");
        $("wizError").classList.remove("hidden");
      } else {
        $("wizSuccess").textContent = "Schema valid & zero port collisions! Review JSON below and click Save to Studio Config.";
        $("wizSuccess").classList.remove("hidden");
      }
      if (res.warnings?.length) {
        $("wizWarn").textContent = res.warnings.join(" · ");
        $("wizWarn").classList.remove("hidden");
      }
      $("wizPreview").textContent = JSON.stringify(res.entry, null, 2);
      $("wizPreview").classList.remove("hidden");
    } catch (err) {
      $("wizError").textContent = err.message;
      $("wizError").classList.remove("hidden");
    }
  });

  $("btnWizApply").addEventListener("click", async () => {
    clearWizardMessages();
    try {
      const res = await api("/api/onboarding/wizard/apply", {
        method: "POST",
        body: JSON.stringify({
          kind: state.onboarding.activeWizKind,
          payload: collectWizardPayload(),
          allow_update: $("wizAllowUpdate").checked,
        }),
      });
      state.config = res.config;
      renderAllConfig();
      if (res.used_ports) renderUsedPortsHint(res.used_ports);
      $("wizSuccess").textContent = `Saved ${res.kind} '${res.entry.label}' (${res.entry.id}) to Studio Control Center config!`;
      $("wizSuccess").classList.remove("hidden");
      if (res.warnings?.length) {
        $("wizWarn").textContent = res.warnings.join(" · ");
        $("wizWarn").classList.remove("hidden");
      }
    } catch (err) {
      $("wizError").textContent = err.message;
      $("wizError").classList.remove("hidden");
    }
  });

  $("btnInspectHf").addEventListener("click", () => runHfInspect());

  $("hfRepoInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") runHfInspect();
  });

  document.querySelectorAll("[data-hfexample]").forEach((btn) => {
    btn.addEventListener("click", () => runHfInspect(btn.dataset.hfexample));
  });

  $("btnHfToWizard").addEventListener("click", () => {
    const prefill = state.onboarding.lastHfReport?.wizard_prefill;
    if (prefill) prefillModelWizard(prefill);
  });

  $("btnHfToHandoff").addEventListener("click", () => {
    $("handoffGoalKind").value = "model";
    showOnboardingTab("handoff");
    generateTier2Handoff();
  });

  $("btnInspectGh").addEventListener("click", async () => {
    $("handoffError").classList.add("hidden");
    const repo = $("ghRepoInput").value.trim();
    if (!repo) return;
    try {
      const rep = await api("/api/onboarding/github/inspect", {
        method: "POST",
        body: JSON.stringify({ repo }),
      });
      state.onboarding.lastGithubReport = rep;
      $("handoffGoalKind").value = "environment";
      renderHandoffAttachments();
    } catch (err) {
      $("handoffError").textContent = err.message;
      $("handoffError").classList.remove("hidden");
    }
  });

  $("btnGenerateHandoff").addEventListener("click", generateTier2Handoff);

  $("btnHandoffToComposer").addEventListener("click", () => {
    const txt = $("handoffPromptPreview").value || state.onboarding.lastHandoffPrompt;
    if (!txt) return;
    $("promptBody").value = txt;
    $("chkIncludeContext").checked = false;
    scheduleDraftAutoSave();
    closeModal("modalOnboarding");
    $("composerPanel").scrollIntoView({ behavior: "smooth", block: "center" });
    showDispatchFeedback("Loaded Tier 2 AI Integration prompt into Composer — dispatch to Antigravity, OpenCode, or Open WebUI.", false);
  });

  $("btnHandoffAntigravity").addEventListener("click", async () => {
    const txt = $("handoffPromptPreview").value || state.onboarding.lastHandoffPrompt;
    if (!txt) return;
    $("promptBody").value = txt;
    $("chkIncludeContext").checked = false;
    closeModal("modalOnboarding");
    await dispatchPrompt("antigravity_prompt_md");
  });

  $("btnValidatePatch").addEventListener("click", async () => {
    $("patchError").classList.add("hidden");
    $("patchSuccess").classList.add("hidden");
    $("patchPreview").classList.add("hidden");
    try {
      const res = await api("/api/onboarding/patch/validate", {
        method: "POST",
        body: JSON.stringify({
          raw_text: $("aiPatchInput").value,
          allow_update: $("patchAllowUpdate").checked,
        }),
      });
      if (!res.valid) {
        $("patchError").textContent = (res.errors || []).join(" · ");
        $("patchError").classList.remove("hidden");
      } else {
        $("patchSuccess").textContent = `Patch valid: +${res.models.length} model(s), +${res.environments.length} environment(s), +${res.interfaces.length} interface(s).`;
        $("patchSuccess").classList.remove("hidden");
      }
      $("patchPreview").textContent = JSON.stringify(
        { models: res.models, environments: res.environments, interfaces: res.interfaces, warnings: res.warnings },
        null,
        2
      );
      $("patchPreview").classList.remove("hidden");
    } catch (err) {
      $("patchError").textContent = err.message;
      $("patchError").classList.remove("hidden");
    }
  });

  $("btnApplyPatch").addEventListener("click", async () => {
    $("patchError").classList.add("hidden");
    $("patchSuccess").classList.add("hidden");
    try {
      const res = await api("/api/onboarding/patch/apply", {
        method: "POST",
        body: JSON.stringify({
          raw_text: $("aiPatchInput").value,
          allow_update: $("patchAllowUpdate").checked,
        }),
      });
      state.config = res.config;
      renderAllConfig();
      $("patchSuccess").textContent = `Applied patch: models=[${res.added_models.join(", ")}], environments=[${res.added_environments.join(", ")}], interfaces=[${res.added_interfaces.join(", ")}].`;
      $("patchSuccess").classList.remove("hidden");
    } catch (err) {
      $("patchError").textContent = err.message;
      $("patchError").classList.remove("hidden");
    }
  });

  $("asstProvider").addEventListener("change", updateAssistantCloudSectionVisibility);

  $("asstOfflineFallback").addEventListener("change", updateAssistantCloudSectionVisibility);

  $("btnSaveAssistant").addEventListener("click", async () => {
    $("asstError").classList.add("hidden");
    $("asstSuccess").classList.add("hidden");
    try {
      const res = await api("/api/assistant/settings", {
        method: "PUT",
        body: JSON.stringify({
          provider: $("asstProvider").value,
          preferred_dispatch: $("asstDispatch").value,
          studio_model_id: $("asstStudioModel").value,
          fallback_when_offline: $("asstOfflineFallback").value,
          cloud_preset: $("asstCloudPreset").value,
          cloud_model: $("asstCloudModel").value.trim(),
          cloud_base_url: $("asstCloudBaseUrl").value.trim(),
          cloud_api_key_env: $("asstCloudKeyEnv").value.trim(),
        }),
      });
      state.config = res.config;
      state.assistantStatus = res.assistant_status;
      renderAssistantBadge();
      $("assistantStatusBanner").textContent = res.assistant_status.active_summary;
      $("asstSuccess").textContent = "Saved Control Center Assistant settings to node_config.json.";
      $("asstSuccess").classList.remove("hidden");
    } catch (err) {
      $("asstError").textContent = err.message;
      $("asstError").classList.remove("hidden");
    }
  });

  $("btnOpenCatalogFromAsst").addEventListener("click", () => {
    closeModal("modalAssistant");
    openOnboardingModal("catalog", "model");
  });

  $("btnOnboardingTop").addEventListener("click", () => openOnboardingModal("wizard", "model"));

  $("btnAssistantTop").addEventListener("click", openAssistantModal);

  $("btnQuickAddEnv").addEventListener("click", () => openOnboardingModal("wizard", "environment"));

  $("btnQuickAddModel").addEventListener("click", () => openOnboardingModal("wizard", "model"));

  $("btnQuickInspectHf").addEventListener("click", () => openOnboardingModal("hf", "model"));

  $("btnQuickAddIface").addEventListener("click", () => openOnboardingModal("wizard", "interface"));
}
