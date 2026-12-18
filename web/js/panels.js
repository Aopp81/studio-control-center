/* Studio Control Center v2 — Status Strip & Sections 1-3 Multi-Select Panels */

import {
  $,
  getLiveSparkOwners,
  isRemoteWorkerView,
  saveCurrentNodeSelection,
  state,
} from "./state.js";
import { escapeHtml } from "./api.js";
import { refreshPromptContext, renderTemplateSelect } from "./composer.js";
import { scheduleAutoPreflight, updateComboBadge } from "./preflight.js";
import { getSelectedWorker, renderClusterOverviewPanel } from "./workers.js";

export function renderStatus(statusObj) {
  if (!statusObj || !statusObj.items) return;
  state.status = statusObj;
  document.querySelectorAll(".status-item").forEach((el) => {
    const key = el.dataset.key;
    const item = statusObj.items[key] || (key === "cluster" ? statusObj.items.glm : null);
    if (!item) return;
    const dot = el.querySelector(".dot");
    const txt = el.querySelector(".status-text");
    dot.className = `dot dot-${item.state || "muted"}`;
    txt.className = `status-text ${item.state || "muted"}`;
    txt.textContent = item.label || "";
    el.title = item.label || "";
  });

  const detIds = Array.isArray(statusObj.detected_model_ids)
    ? statusObj.detected_model_ids
    : statusObj.detected_model_id
      ? [statusObj.detected_model_id]
      : [];

  if (detIds.length) {
    $("modelDetectedBadge").textContent = `Live: ${detIds.join(" + ")}`;
  } else {
    $("modelDetectedBadge").textContent = "";
  }
  updateQuickOpenButtons();

  if (statusObj.auto_select && detIds.length && (state.localConfig || state.config)) {
    const refCfg = state.localConfig || state.config;
    const validModelIds = new Set((refCfg.models || []).map((m) => m.id));
    const filtered = detIds.filter((id) => validModelIds.has(id));
    if (filtered.length) {
      // Auto-select live compute models ONLY for the Primary workstation selection bucket
      const localEnvs = state.nodeSelections.local?.envIds || [];
      const claimedLocalEnvGroups = new Set();
      localEnvs.forEach((eid) => {
        const e = (refCfg.environments || []).find((x) => x.id === eid);
        if (e) getEnvGpuGroups(e).forEach((g) => claimedLocalEnvGroups.add(g));
      });
      const nonConflicting = filtered.filter((mid) => {
        const m = (refCfg.models || []).find((x) => x.id === mid);
        const mg = m?.exclusive_groups || [];
        return !mg.some((g) => claimedLocalEnvGroups.has(g));
      });
      if (nonConflicting.length) {
        if (!state.nodeSelections.local) {
          state.nodeSelections.local = { envIds: [], modelIds: [], ifaceIds: [], projectDir: "" };
        }
        state.nodeSelections.local.modelIds = [...nonConflicting];
        if (!isRemoteWorkerView()) {
          state.selectedModelIds = [...nonConflicting];
          state.selectedModelId = nonConflicting[0] || "";
          renderEnvironments();
          renderModels();
          updateHints();
          refreshPromptContext();
          scheduleAutoPreflight();
        }
      }
    }
  }

  // If currently viewing a secondary worker, refresh its compute sharing/non-usurp badges
  if (isRemoteWorkerView() && state.config) {
    renderEnvironments();
    renderModels();
    updateHints();
  }
  if (state.activeNodeView === "spark_cluster") {
    renderClusterOverviewPanel();
  }
}

export function renderHeader() {
  if (!state.config) return;
  $("clusterTitle").textContent = state.config.cluster_name || "Studio Control Center";
  const node = state.config.node || {};
  const hw = node.hardware || {};
  const hwBits = [hw.gpu, hw.vram_gb ? `${hw.vram_gb} GB VRAM` : "", hw.ram_gb ? `${hw.ram_gb} GB RAM` : ""].filter(Boolean);
  $("nodeSubtitle").textContent = `${node.label || node.node_id || "Local Node"} (${node.os || "os"})${hwBits.length ? " · " + hwBits.join(" · ") : ""}`;
  // Hide cluster-only controls when running a single local workstation without remote SSH hosts or Samba
  const hosts = Object.values(state.config.hosts || {});
  const hasRemoteHosts = hosts.some((h) => Boolean(h?.ssh_alias));
  const hasWorkerHost = Boolean(state.config.hosts?.worker?.ssh_alias);
  const hasClusterModel = (state.config.models || []).some((m) => (m.exclusive_groups || []).length > 1 && m.backend !== "noop");
  const hasSamba = Boolean(state.config.paths?.samba_unc || state.config.paths?.samba_drive);
  const hasBaseline = Boolean(
    (state.config.baseline?.stop_models || []).length ||
    (state.config.baseline?.stop_envs || []).length ||
    state.config.baseline?.stop_imagination
  );
  $("btnShutdown")?.classList.toggle("hidden", !hasRemoteHosts);
  $("btnRestoreBaseline")?.classList.toggle("hidden", !hasRemoteHosts || !hasBaseline);
  $("btnRemount")?.classList.toggle("hidden", !hasSamba);
  document.querySelector('.status-item[data-key="worker"]')?.classList.toggle("hidden", !hasWorkerHost);
  document.querySelector('.status-item[data-key="cluster"]')?.classList.toggle("hidden", !hasClusterModel);
  renderAssistantBadge();
}

export function renderAssistantBadge() {
  const el = $("assistantHeaderBadge");
  if (!el) return;
  if (state.assistantStatus?.active_summary) {
    el.textContent = `Assistant: ${state.assistantStatus.active_summary}`;
    el.title = "Click 'Assistant' in the top bar to switch provider or offline fallback";
  } else if (state.config?.assistant?.provider) {
    el.textContent = `Assistant: ${state.config.assistant.provider}`;
  } else {
    el.textContent = "";
  }
}

export function evaluateEnvGuardrailsUI(selectedEnvs) {
  const warnings = [];
  const mcpApps = selectedEnvs.filter((e) => Boolean(e.opencode_profile));
  const heavyLocal = selectedEnvs.filter(
    (e) => ["3d", "video"].includes(e.category) && !["imagination", "browser"].includes(e.bridge_mode)
  );
  if (mcpApps.length > 2) {
    warnings.push(
      `MCP tool budget warning: ${mcpApps.length} MCP servers ticked (${mcpApps.map((e) => e.label).join(", ")}) can bloat context on local 27B–35B models.`
    );
  }
  if (mcpApps.some((e) => e.app_kind === "unreal") && mcpApps.length > 1) {
    warnings.push("Unreal 5.8 paired with companion MCP: keep Unreal's toolset trimmed to maintain tool accuracy.");
  }
  if (heavyLocal.length >= 2) {
    const vram = state.config?.node?.hardware?.vram_gb || 0;
    const nodeLabel = state.config?.node?.label || "this workstation";
    warnings.push(
      `Local GPU VRAM note: ${heavyLocal.map((e) => e.label).join(" + ")} share ${nodeLabel}'s${vram ? ` ${vram} GB` : ""} GPU VRAM.`
    );
  }
  return { mcpCount: mcpApps.length, warnings };
}

export function updateEnvGuardrailBanner(swapNote = "") {
  const banner = $("envGuardrailBanner");
  if (!banner) return;
  const envs = (state.config?.environments || []).filter((e) => e.enabled !== false);
  const selectedEnvs = state.selectedEnvIds.map((id) => envs.find((e) => e.id === id)).filter(Boolean);
  const g = evaluateEnvGuardrailsUI(selectedEnvs);

  if (g.warnings.length) {
    banner.className = "warn-banner";
    banner.textContent = (swapNote ? `${swapNote} · ` : "") + g.warnings.join(" ");
    return;
  }
  if (selectedEnvs.length > 1) {
    const prim = selectedEnvs[0].label;
    const comps = selectedEnvs.slice(1).map((e) => e.label).join(" + ");
    banner.className = "info-banner";
    banner.textContent =
      (swapNote ? `${swapNote} · ` : "") +
      `Multi-app (${selectedEnvs.length}): Primary = ${prim} · Companion = ${comps} (OpenCode merges only ticked MCPs).`;
    return;
  }
  if (swapNote) {
    banner.className = "info-banner";
    banner.textContent = swapNote;
    return;
  }
  banner.className = "hidden";
  banner.textContent = "";
}

export function getGroupShortName(grp) {
  if (grp === "local_gpu") return "local GPU";
  const hosts = state.config?.hosts || {};
  const hid = String(grp || "").replace(/_gpu$/, "");
  if (hosts[hid]) {
    const h = hosts[hid];
    return h.short_label || h.label || hid;
  }
  return grp;
}

export function getEnvGpuGroups(env) {
  const groups = Array.isArray(env?.exclusive_groups) ? [...env.exclusive_groups] : [];
  if (env?.bridge_mode === "imagination" && !groups.length) {
    groups.push("worker_gpu");
  }
  return groups;
}

export function getClaimedEnvGpuGroups() {
  const envs = state.config?.environments || [];
  const map = new Map();
  (state.selectedEnvIds || []).forEach((eid) => {
    const e = envs.find((x) => x.id === eid);
    if (!e) return;
    getEnvGpuGroups(e).forEach((g) => {
      if (!map.has(g)) map.set(g, e.label);
    });
  });
  return map;
}

export function getClaimedModelGpuGroups() {
  const models = state.config?.models || [];
  const map = new Map();
  (state.selectedModelIds || []).forEach((mid) => {
    const m = models.find((x) => x.id === mid);
    if (!m) return;
    (m.exclusive_groups || []).forEach((g) => {
      if (!map.has(g)) map.set(g, m.label.split("(")[0].trim());
    });
  });
  return map;
}

export function getEnvRemoteStatus(env) {
  if (!isRemoteWorkerView()) return null;
  const isLocalApp = !["imagination", "browser"].includes(env.bridge_mode || "");
  if (isLocalApp && !env.exe) {
    return {
      inhibit: {
        short: "not installed",
        full: `${env.label} has no local executable configured on this worker PC.`,
      },
    };
  }
  const envGroups = getEnvGpuGroups(env);
  if (!envGroups.length) return null;
  const liveOwners = getLiveSparkOwners();
  let allMatchedLive = true;
  for (const grp of envGroups) {
    const owner = liveOwners[grp];
    if (!owner) {
      allMatchedLive = false;
    } else if (owner.kind === "env" && owner.id === env.id) {
      continue;
    } else {
      return {
        inhibit: {
          short: `${getGroupShortName(grp)} busy: ${owner.label}`,
          full: `Secondary worker cannot usurp ${getGroupShortName(grp)}: ${owner.label} is active. Switch compute workloads from the Primary tab.`,
        },
      };
    }
  }
  return allMatchedLive ? { badge: "shared" } : { badge: "free" };
}

export function getModelRemoteStatus(mod) {
  if (!isRemoteWorkerView()) return null;
  if (mod.backend === "noop") return null;
  const modGroups = mod.exclusive_groups || [];
  if (!modGroups.length) return null;
  const liveOwners = getLiveSparkOwners();
  let allMatchedLive = true;
  for (const grp of modGroups) {
    const owner = liveOwners[grp];
    if (!owner) {
      allMatchedLive = false;
    } else if (owner.kind === "model" && owner.id === mod.id) {
      continue;
    } else {
      return {
        inhibit: {
          short: `${getGroupShortName(grp)} busy: ${owner.label}`,
          full: `Secondary worker cannot usurp ${getGroupShortName(grp)}: ${owner.label} is currently active. Share ${owner.label}, pick Keep Current, or use a free compute node — or switch from Primary.`,
        },
      };
    }
  }
  return allMatchedLive ? { badge: "shared" } : { badge: "free" };
}

export function getEnvInhibitInfo(env) {
  const remoteSt = getEnvRemoteStatus(env);
  if (remoteSt?.inhibit) return remoteSt.inhibit;
  if ((state.selectedEnvIds || []).includes(env.id)) return null;
  const envGroups = getEnvGpuGroups(env);
  if (!envGroups.length) return null;
  const modelGroups = getClaimedModelGpuGroups();
  for (const grp of envGroups) {
    if (modelGroups.has(grp)) {
      const owner = modelGroups.get(grp);
      return {
        short: `${getGroupShortName(grp)}: ${owner}`,
        full: `Inhibited: ${getGroupShortName(grp)} (${grp}) is claimed by ${owner}. Untick ${owner} in Section 2 first.`,
      };
    }
  }
  return null;
}

export function getModelInhibitInfo(mod) {
  const remoteSt = getModelRemoteStatus(mod);
  if (remoteSt?.inhibit) return remoteSt.inhibit;
  if ((state.selectedModelIds || []).includes(mod.id)) return null;
  const models = state.config?.models || [];
  const selectedMods = (state.selectedModelIds || [])
    .map((id) => models.find((m) => m.id === id))
    .filter(Boolean);

  // Keep Current (noop) is mutually exclusive with all active models
  const selectedNoop = selectedMods.find((m) => m.backend === "noop");
  if (selectedNoop) {
    return {
      short: "untick Keep Current",
      full: "Inhibited: untick 'Keep Current State' first to select a model.",
    };
  }
  if (mod.backend === "noop" && selectedMods.length > 0) {
    return {
      short: "untick model(s)",
      full: `Inhibited: untick ${selectedMods.map((m) => m.label.split("(")[0].trim()).join(" & ")} first to keep current model state.`,
    };
  }

  const modGroups = mod.exclusive_groups || [];
  // Check against ticked models in Section 2
  const modelGroups = getClaimedModelGpuGroups();
  for (const grp of modGroups) {
    if (modelGroups.has(grp)) {
      const owner = modelGroups.get(grp);
      return {
        short: `${getGroupShortName(grp)}: ${owner}`,
        full: `Inhibited: ${getGroupShortName(grp)} (${grp}) is claimed by ${owner}. Untick ${owner} first.`,
      };
    }
  }

  // Check against ticked environments in Section 1 (e.g. Imagination Studio claims worker_gpu)
  const envGroups = getClaimedEnvGpuGroups();
  for (const grp of modGroups) {
    if (envGroups.has(grp)) {
      const owner = envGroups.get(grp);
      return {
        short: `${getGroupShortName(grp)}: ${owner}`,
        full: `Inhibited: ${getGroupShortName(grp)} (${grp}) is used by ${owner}. Untick ${owner} in Section 1 first.`,
      };
    }
  }
  return null;
}

export function groupModelsByHost(models) {
  const hosts = state.config?.hosts || {};
  const hostEntries = Object.entries(hosts);
  const buckets = new Map();

  const ensureBucket = (key, title) => {
    if (!buckets.has(key)) buckets.set(key, { key, title, items: [] });
    return buckets.get(key);
  };

  // Pre-seed buckets in config host order
  hostEntries.forEach(([hid, h]) => {
    ensureBucket(`host:${hid}`, h.label || hid);
  });

  models.forEach((mod) => {
    const groups = mod.exclusive_groups || [];
    if (mod.backend === "noop") {
      ensureBucket("control", "Session Control").items.push(mod);
    } else if (groups.length > 1) {
      ensureBucket("multi_node", "Multi-Node Cluster (TP=2)").items.push(mod);
    } else if (mod.host_id && hosts[mod.host_id]) {
      ensureBucket(`host:${mod.host_id}`, hosts[mod.host_id].label || mod.host_id).items.push(mod);
    } else if (mod.host_id) {
      ensureBucket(`host:${mod.host_id}`, mod.host_id).items.push(mod);
    } else {
      ensureBucket("other", "Other Models").items.push(mod);
    }
  });

  // Order: configured hosts -> multi_node -> other -> control
  const orderedKeys = [
    ...hostEntries.map(([hid]) => `host:${hid}`),
    ...[...buckets.keys()].filter((k) => k.startsWith("host:") && !hostEntries.some(([hid]) => `host:${hid}` === k)),
    "multi_node",
    "other",
    "control",
  ];
  const result = [];
  const seen = new Set();
  orderedKeys.forEach((k) => {
    if (seen.has(k)) return;
    seen.add(k);
    const b = buckets.get(k);
    if (b && b.items.length) result.push(b);
  });
  return result;
}

export function isSelectionComplete() {
  return (
    (state.selectedEnvIds || []).length > 0 &&
    (state.selectedModelIds || []).length > 0 &&
    (state.selectedIfaceIds || []).length > 0
  );
}

export function getMissingSections() {
  const missing = [];
  if (!(state.selectedEnvIds || []).length) missing.push("1 (App)");
  if (!(state.selectedModelIds || []).length) missing.push("2 (Model)");
  if (!(state.selectedIfaceIds || []).length) missing.push("3 (Interface)");
  return missing;
}

export function getSelectionSignature() {
  const proj = $("projectInput")?.value?.trim() || "";
  return `${(state.selectedEnvIds || []).join("+")}::${(state.selectedModelIds || []).join("+")}::${(state.selectedIfaceIds || []).join("+")}::${proj}`;
}

export function renderEnvironments(swapNote = "") {
  const container = $("envList");
  container.innerHTML = "";
  const envs = (state.config?.environments || []).filter((e) => e.enabled !== false);
  const validIds = new Set(envs.map((e) => e.id));
  state.selectedEnvIds = (state.selectedEnvIds || []).filter((id) => {
    if (!validIds.has(id)) return false;
    const e = envs.find((x) => x.id === id);
    if (e && getEnvRemoteStatus(e)?.inhibit) return false;
    return true;
  });
  state.selectedEnvId = state.selectedEnvIds[0] || "";
  saveCurrentNodeSelection();

  $("envCountBadge").textContent =
    state.selectedEnvIds.length > 0
      ? `${state.selectedEnvIds.length} ticked · ${envs.length} total`
      : `0 ticked · ${envs.length} total`;
  $("btnClearEnvs")?.classList.toggle("hidden", state.selectedEnvIds.length === 0);

  envs.forEach((env) => {
    const selIdx = state.selectedEnvIds.indexOf(env.id);
    const isChecked = selIdx !== -1;
    const isPrimary = selIdx === 0 && state.selectedEnvIds.length > 1;
    const isCompanion = selIdx > 0;
    const remoteSt = getEnvRemoteStatus(env);
    const inhibit = getEnvInhibitInfo(env);

    const card = document.createElement("label");
    card.className = `radio-card${isChecked ? " selected" : ""}${inhibit ? " inhibited" : ""}`;
    if (inhibit) card.title = inhibit.full;
    card.innerHTML = `
      <span class="radio-left">
        <input type="checkbox" name="env" value="${env.id}" ${isChecked ? "checked" : ""} ${inhibit ? "disabled" : ""} />
        <span class="radio-label">${escapeHtml(env.label)}</span>
      </span>
      <span class="badges">
        ${inhibit ? `<span class="badge badge-inhibit" title="${escapeHtml(inhibit.full)}">${escapeHtml(inhibit.short)}</span>` : ""}
        ${!inhibit && remoteSt?.badge === "shared" ? '<span class="badge badge-shared" title="Active on compute host — worker shares this environment without restarting it">shared · live</span>' : ""}
        ${!inhibit && remoteSt?.badge === "free" ? '<span class="badge badge-free" title="Compute host is currently idle — worker may start this">free host</span>' : ""}
        ${isPrimary ? '<span class="badge badge-primary" title="Primary app for Prompt Composer templates">primary</span>' : ""}
        ${isCompanion ? '<button type="button" class="badge badge-companion" data-promote="1" title="Click to make Primary app">companion</button>' : ""}
        ${env.category ? `<span class="badge badge-cat">${escapeHtml(env.category)}</span>` : ""}
        ${env.local_port ? `<span class="badge">:${env.local_port}</span>` : ""}
      </span>
    `;

    const promoteBtn = card.querySelector("[data-promote]");
    if (promoteBtn) {
      promoteBtn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        state.selectedEnvIds = [env.id, ...state.selectedEnvIds.filter((id) => id !== env.id)];
        state.selectedEnvId = env.id;
        renderEnvironments();
        updateHints();
        renderTemplateSelect();
        refreshPromptContext();
        scheduleAutoPreflight();
      });
    }

    card.querySelector("input").addEventListener("change", (ev) => {
      let note = "";
      if (ev.target.checked) {
        if (getEnvInhibitInfo(env)) {
          ev.target.checked = false;
          return;
        }
        // Guardrail: auto-swap if another ticked app shares the same non-browser app_kind or local_port
        const conflicts = state.selectedEnvIds
          .map((id) => envs.find((x) => x.id === id))
          .filter(
            (other) =>
              other &&
              ((env.app_kind && env.app_kind !== "browser" && other.app_kind === env.app_kind) ||
                (env.local_port && other.local_port && Number(env.local_port) === Number(other.local_port)))
          );
        if (conflicts.length) {
          const confIds = new Set(conflicts.map((c) => c.id));
          state.selectedEnvIds = state.selectedEnvIds.filter((id) => !confIds.has(id));
          note = `Replaced ${conflicts.map((c) => c.label).join(", ")} with ${env.label} (shared app/port).`;
        }
        state.selectedEnvIds.push(env.id);
      } else {
        state.selectedEnvIds = state.selectedEnvIds.filter((id) => id !== env.id);
      }
      state.selectedEnvId = state.selectedEnvIds[0] || "";
      renderEnvironments(note);
      renderModels();
      updateHints();
      renderTemplateSelect();
      refreshPromptContext();
      scheduleAutoPreflight();
    });
    container.appendChild(card);
  });

  updateEnvGuardrailBanner(swapNote);
}

export function updateModelGuardrailBanner(note = "") {
  const banner = $("modelGuardrailBanner");
  if (!banner) return;
  const models = state.config?.models || [];
  const selectedMods = (state.selectedModelIds || [])
    .map((id) => models.find((m) => m.id === id))
    .filter(Boolean);

  if (selectedMods.length > 1) {
    const prim = selectedMods[0].label.split("(")[0].trim();
    const comps = selectedMods.slice(1).map((m) => m.label.split("(")[0].trim()).join(" + ");
    banner.className = "info-banner";
    banner.textContent =
      (note ? `${note} · ` : "") +
      `Dual-host (${selectedMods.length}): Primary = ${prim} (OpenCode / Composer) · Companion = ${comps} (both warm up on launch).`;
    return;
  }
  if (note) {
    banner.className = "info-banner";
    banner.textContent = note;
    return;
  }
  banner.className = "hidden";
  banner.textContent = "";
}

export function renderModels(note = "") {
  const container = $("modelList");
  container.innerHTML = "";
  const models = state.config?.models || [];
  const validIds = new Set(models.map((m) => m.id));
  state.selectedModelIds = (state.selectedModelIds || []).filter((id) => {
    if (!validIds.has(id)) return false;
    const m = models.find((x) => x.id === id);
    if (m && getModelRemoteStatus(m)?.inhibit) return false;
    return true;
  });
  state.selectedModelId = state.selectedModelIds[0] || "";
  saveCurrentNodeSelection();

  $("btnClearModels")?.classList.toggle("hidden", state.selectedModelIds.length === 0);

  const grouped = groupModelsByHost(models);
  grouped.forEach((group) => {
    const hdr = document.createElement("div");
    hdr.className = "model-group-header";
    hdr.textContent = group.title;
    container.appendChild(hdr);

    group.items.forEach((mod) => {
      const selIdx = state.selectedModelIds.indexOf(mod.id);
      const isChecked = selIdx !== -1;
      const isPrimary = selIdx === 0 && state.selectedModelIds.length > 1;
      const isCompanion = selIdx > 0;
      const remoteSt = getModelRemoteStatus(mod);
      const inhibit = getModelInhibitInfo(mod);

      const card = document.createElement("label");
      card.className = `radio-card${isChecked ? " selected" : ""}${inhibit ? " inhibited" : ""}`;
      if (inhibit) card.title = inhibit.full;
      card.innerHTML = `
        <span class="radio-left">
          <input type="checkbox" name="model" value="${mod.id}" ${isChecked ? "checked" : ""} ${inhibit ? "disabled" : ""} />
          <span class="radio-label">${escapeHtml(mod.label)}</span>
        </span>
        <span class="badges">
          ${inhibit ? `<span class="badge badge-inhibit" title="${escapeHtml(inhibit.full)}">${escapeHtml(inhibit.short)}</span>` : ""}
          ${!inhibit && remoteSt?.badge === "shared" ? '<span class="badge badge-shared" title="Live on compute host — worker shares concurrent sessions without switching">shared · live</span>' : ""}
          ${!inhibit && remoteSt?.badge === "free" ? '<span class="badge badge-free" title="Compute host is currently idle — worker may start this model">free host</span>' : ""}
          ${isPrimary ? '<span class="badge badge-primary" title="Primary model for OpenCode & Prompt Composer">primary</span>' : ""}
          ${isCompanion ? '<button type="button" class="badge badge-companion" data-promote-model="1" title="Click to make Primary model">companion</button>' : ""}
          <span class="badge badge-backend">${escapeHtml(mod.backend || "custom")}</span>
        </span>
      `;

      const promoteBtn = card.querySelector("[data-promote-model]");
      if (promoteBtn) {
        promoteBtn.addEventListener("click", (e) => {
          e.preventDefault();
          e.stopPropagation();
          state.selectedModelIds = [mod.id, ...state.selectedModelIds.filter((id) => id !== mod.id)];
          state.selectedModelId = mod.id;
          renderModels();
          updateHints();
          refreshPromptContext();
          scheduleAutoPreflight();
        });
      }

      card.querySelector("input").addEventListener("change", (ev) => {
        if (ev.target.checked) {
          if (getModelInhibitInfo(mod)) {
            ev.target.checked = false;
            return;
          }
          state.selectedModelIds.push(mod.id);
        } else {
          state.selectedModelIds = state.selectedModelIds.filter((id) => id !== mod.id);
        }
        state.selectedModelId = state.selectedModelIds[0] || "";
        renderEnvironments();
        renderModels();
        updateHints();
        refreshPromptContext();
        scheduleAutoPreflight();
      });
      container.appendChild(card);
    });
  });

  updateModelGuardrailBanner(note);
}

export function isExclusiveInterface(iface) {
  return Boolean(iface?.exclusive || iface?.id === "app_only");
}

export function updateIfaceGuardrailBanner(note = "") {
  const banner = $("ifaceGuardrailBanner");
  if (!banner) return;
  const ifaces = state.config?.interfaces || [];
  const selectedIfaces = (state.selectedIfaceIds || [])
    .map((id) => ifaces.find((i) => i.id === id))
    .filter(Boolean);

  if (selectedIfaces.length > 1) {
    banner.className = "info-banner";
    banner.textContent =
      (note ? `${note} · ` : "") +
      `Multi-interface (${selectedIfaces.length}): launches ${selectedIfaces.map((i) => i.label).join(" + ")} together.`;
    return;
  }
  if (note) {
    banner.className = "info-banner";
    banner.textContent = note;
    return;
  }
  banner.className = "hidden";
  banner.textContent = "";
}

export function renderInterfaces(note = "") {
  const container = $("ifaceList");
  container.innerHTML = "";
  const ifaces = state.config?.interfaces || [];
  const validIds = new Set(ifaces.map((i) => i.id));
  const remoteWorker = getSelectedWorker();
  const isRemote = Boolean(remoteWorker);
  state.selectedIfaceIds = (state.selectedIfaceIds || []).filter((id) => {
    if (!validIds.has(id)) return false;
    if (isRemote && id === "opencode_tui") return false;
    return true;
  });
  state.selectedIfaceId = state.selectedIfaceIds[0] || "";
  saveCurrentNodeSelection();

  const cntEl = $("ifaceCountBadge");
  if (cntEl) {
    cntEl.textContent =
      state.selectedIfaceIds.length > 0 ? `${state.selectedIfaceIds.length} ticked` : "0 ticked";
  }
  $("btnClearIfaces")?.classList.toggle("hidden", state.selectedIfaceIds.length === 0);

  ifaces.forEach((iface) => {
    const isChecked = state.selectedIfaceIds.includes(iface.id);
    const isExcl = isExclusiveInterface(iface);
    const isLocalOnlyBlocked = isRemote && iface.id === "opencode_tui";
    const ocPort = remoteWorker?.opencode_broker_port || 4196;
    let remoteBadgeHtml = "";
    if (isLocalOnlyBlocked) {
      remoteBadgeHtml =
        '<span class="badge badge-inhibit" title="OpenCode Terminal only runs on the local PC — use OpenCode Web to control this worker from Master">local PC only</span>';
    } else if (isRemote && iface.id === "opencode_web") {
      remoteBadgeHtml = `<span class="badge badge-remote-ui" title="Runs headless on worker and opens in Master browser via SSH broker :${ocPort}">opens on Master :${ocPort}</span>`;
    } else if (isRemote && iface.id === "open_webui") {
      remoteBadgeHtml =
        '<span class="badge badge-remote-ui" title="MCP bridges run on worker; Open WebUI opens in Master browser">opens on Master</span>';
    }

    const pill = document.createElement("label");
    pill.className = `iface-pill${isChecked ? " selected" : ""}${isLocalOnlyBlocked ? " inhibited" : ""}`;
    if (isLocalOnlyBlocked) {
      pill.title = "OpenCode Terminal is local PC only — select OpenCode Web to drive this worker from Master.";
    }
    pill.innerHTML = `
      <input type="checkbox" name="iface" value="${iface.id}" ${isChecked ? "checked" : ""} ${isLocalOnlyBlocked ? "disabled" : ""} />
      <span>${escapeHtml(iface.label)}</span>
      ${remoteBadgeHtml}
      ${isExcl ? '<span class="badge badge-exclusive" title="Unticks other interfaces when selected">exclusive</span>' : ""}
    `;
    pill.querySelector("input").addEventListener("change", (ev) => {
      if (isLocalOnlyBlocked) {
        ev.target.checked = false;
        return;
      }
      let swapNote = "";
      if (ev.target.checked) {
        if (isExcl) {
          const hadOthers = state.selectedIfaceIds.filter((id) => id !== iface.id);
          if (hadOthers.length) {
            swapNote = `Unticked other interface(s) because '${iface.label}' is standalone/exclusive.`;
          }
          state.selectedIfaceIds = [iface.id];
        } else {
          const exclIds = new Set(ifaces.filter((i) => isExclusiveInterface(i)).map((i) => i.id));
          const removedExcl = state.selectedIfaceIds.filter((id) => exclIds.has(id));
          if (removedExcl.length) {
            state.selectedIfaceIds = state.selectedIfaceIds.filter((id) => !exclIds.has(id));
            swapNote = "Unticked 'App + Model + Tunnels Only' to enable AI chat UI(s).";
          }
          if (!state.selectedIfaceIds.includes(iface.id)) {
            state.selectedIfaceIds.push(iface.id);
          }
        }
      } else {
        state.selectedIfaceIds = state.selectedIfaceIds.filter((id) => id !== iface.id);
      }
      state.selectedIfaceId = state.selectedIfaceIds[0] || "";
      renderInterfaces(swapNote);
      updateHints();
      scheduleAutoPreflight();
    });
    container.appendChild(pill);
  });

  updateIfaceGuardrailBanner(note);
}

export function renderProjects(projData) {
  if (!projData) return;
  state.projects = projData.projects || [];
  const dl = $("projectDatalist");
  const sel = $("projectSelect");
  dl.innerHTML = "";
  sel.innerHTML = '<option value="">Discovered Projects…</option>';

  state.projects.forEach((p) => {
    const opt1 = document.createElement("option");
    opt1.value = p;
    dl.appendChild(opt1);

    const opt2 = document.createElement("option");
    opt2.value = p;
    opt2.textContent = p.replace(projData.projects_root, "").replace(/^[\\/]/, "") || p;
    sel.appendChild(opt2);
  });

  if (!$("projectInput").value.trim() && projData.default_project) {
    $("projectInput").value = projData.default_project;
  }
}

export function updateHints() {
  const env = (state.config?.environments || []).find((e) => e.id === state.selectedEnvId);
  const mod = (state.config?.models || []).find((m) => m.id === state.selectedModelId);
  const iface = (state.config?.interfaces || []).find((i) => i.id === state.selectedIfaceId);

  $("envHint").textContent = env?.hint || "Tick one or more creative apps / environments to launch.";
  $("modelNotes").textContent = mod?.notes || "Tick compatible model(s) by host (incompatible GPU options lock until unticked).";
  $("ifaceHelp").textContent = iface?.help || "Tick one or more compatible AI interfaces (or 'App + Model + Tunnels Only').";
  updateComboBadge();
  updateLaunchButtonLabel();
  updateQuickOpenButtons();
}

export function updateQuickOpenButtons() {
  const btn = $("btnOpenImagination");
  if (!btn) return;
  const showImag =
    state.selectedEnvIds.includes("imagination_studio") ||
    state.selectedEnvId === "imagination_studio" ||
    state.status?.worker_state === "imagination" ||
    String(state.status?.items?.worker?.label || "").toLowerCase().includes("imagination");
  btn.classList.toggle("hidden", !showImag);
}

export function setBusy(busy) {
  state.busy = Boolean(busy);
  const btn = $("btnLaunch");
  btn.disabled = state.busy;
  if (state.busy) {
    btn.textContent = "Launching Session…";
  } else {
    updateLaunchButtonLabel();
  }
}

export function updateLaunchButtonLabel() {
  const btn = $("btnLaunch");
  const stopBtn = $("btnStopTunnels");
  const pfTop = $("btnPreflightTop");
  const ready = isSelectionComplete();
  const missing = getMissingSections();

  if (pfTop) {
    pfTop.disabled = !ready;
    pfTop.title = ready
      ? "Run deterministic readiness checks for the active selection"
      : `Tick at least one option in ${missing.join(", ")} to run Preflight`;
  }
  if (!btn || state.busy) return;
  const w = getSelectedWorker();
  if (w) {
    const isOnline = w.runtime?.state === "online";
    const shortName = (w.label || w.id).split("(")[0].trim();
    btn.textContent = isOnline ? `Launch on ${shortName}` : `Wake ${shortName} to Launch`;
    btn.disabled = !isOnline || !ready;
    btn.title = !ready ? `Tick at least one option in ${missing.join(", ")} first` : "";
    if (stopBtn) stopBtn.textContent = `Stop ${shortName} Bridges`;
  } else {
    btn.textContent = "Launch Studio Session";
    btn.disabled = !ready;
    btn.title = !ready ? `Tick at least one option in ${missing.join(", ")} first` : "";
    if (stopBtn) stopBtn.textContent = "Stop Local Tunnels";
  }
}

export function renderAllConfig() {
  renderHeader();
  renderEnvironments();
  renderModels();
  renderInterfaces();
  updateHints();
}
