/* Studio Control Center v2 — Shared Reactive State & Compute Ownership Helpers */

import { getSelectedWorker } from "./workers.js";

export const state = {
  config: null,
  status: null,
  projects: [],
  selectedEnvId: "",
  selectedEnvIds: [],
  selectedModelId: "",
  selectedModelIds: [],
  selectedIfaceId: "",
  selectedIfaceIds: [],
  busy: false,
  rawConfig: { cluster: null, node: null, cluster_path: "", node_path: "" },
  activeConfigTab: "cluster",
  prompt: {
    storePath: "",
    isProjectLocal: false,
    templates: {},
    history: [],
    autoContextHeader: "",
    contextCustomized: false,
    saveTimer: null,
    agyAdapter: { available: false, agy_cli: "", sdk_installed: false },
  },
  verifiedCombos: {},
  lastPreflight: null,
  preflightSeq: 0,
  autoPreflightTimer: null,
  preflightAbort: null,
  lastAutoPreflightSig: "",
  preflightInFlight: false,
  assistantStatus: null,
  onboarding: {
    meta: null,
    activeTab: "wizard",
    activeWizKind: "model",
    lastHfReport: null,
    lastGithubReport: null,
    lastHandoffPrompt: "",
  },
  localConfig: null,
  localProjects: null,
  workers: [],
  portArbitration: null,
  activeNodeView: "local", // "local" | "spark_cluster" | "worker:<id>"
  remoteWorkerState: null,
  activeSession: null,
  nodeSelections: {
    local: { envIds: [], modelIds: [], ifaceIds: [], projectDir: "" },
  },
};

export function getSelectionBucketKey(viewKey = state.activeNodeView) {
  return viewKey && viewKey.startsWith("worker:") ? viewKey : "local";
}

export function saveCurrentNodeSelection(viewKey = state.activeNodeView) {
  const key = getSelectionBucketKey(viewKey);
  state.nodeSelections[key] = {
    envIds: [...(state.selectedEnvIds || [])],
    modelIds: [...(state.selectedModelIds || [])],
    ifaceIds: [...(state.selectedIfaceIds || [])],
    projectDir: $("projectInput")?.value?.trim() || state.nodeSelections[key]?.projectDir || "",
  };
}

export function loadNodeSelection(viewKey = state.activeNodeView) {
  const key = getSelectionBucketKey(viewKey);
  const saved = state.nodeSelections[key] || { envIds: [], modelIds: [], ifaceIds: [], projectDir: "" };
  state.selectedEnvIds = [...(saved.envIds || [])];
  state.selectedEnvId = state.selectedEnvIds[0] || "";
  state.selectedModelIds = [...(saved.modelIds || [])];
  state.selectedModelId = state.selectedModelIds[0] || "";
  state.selectedIfaceIds = [...(saved.ifaceIds || [])];
  state.selectedIfaceId = state.selectedIfaceIds[0] || "";
  if (saved.projectDir && $("projectInput")) {
    $("projectInput").value = saved.projectDir;
  }
}

export function isRemoteWorkerView() {
  return Boolean(getSelectedWorker());
}

export function getLiveSparkOwners() {
  const st = state.status || {};
  if (st.live_group_owners && typeof st.live_group_owners === "object" && Object.keys(st.live_group_owners).length > 0) {
    return { ...st.live_group_owners };
  }
  const leadState = st.lead_state || "unknown";
  const workerState = st.worker_state || "unknown";
  const clusterMid = st.cluster_model_id || "";
  const cfg = state.localConfig || state.config || {};
  const models = cfg.models || [];
  const envs = cfg.environments || [];

  const shortMod = (mid, fallback) => {
    const m = models.find((x) => x.id === mid);
    return m ? String(m.label || fallback).split("(")[0].trim() : fallback;
  };

  const owners = {};
  if (clusterMid && (leadState === "cluster" || workerState === "cluster")) {
    const cmod = models.find((x) => x.id === clusterMid);
    const groups = cmod?.exclusive_groups?.length ? cmod.exclusive_groups : ["lead_gpu", "worker_gpu"];
    const lbl = shortMod(clusterMid, clusterMid);
    groups.forEach((g) => {
      owners[g] = { id: clusterMid, kind: "model", label: lbl, live: true };
    });
    return owners;
  }

  const matchState = (stateVal, hostId, defaultGrp) => {
    if (!stateVal || ["unknown", "idle", "offline", "cluster"].includes(stateVal)) return;
    const mod = models.find(
      (m) => m.backend !== "noop" && (m.id === stateVal || (m.host_id === hostId && String(m.id || "").startsWith(stateVal)))
    );
    if (mod) {
      const grps = mod.exclusive_groups?.length ? mod.exclusive_groups : [defaultGrp];
      const lbl = shortMod(mod.id, mod.id);
      grps.forEach((g) => {
        owners[g] = { id: mod.id, kind: "model", label: lbl, live: true };
      });
      return;
    }
    const env = envs.find(
      (e) => e.id === stateVal || String(e.id || "").startsWith(stateVal) || (e.host_id === hostId && e.bridge_mode === stateVal)
    );
    if (env) {
      const grps = env.exclusive_groups?.length ? env.exclusive_groups : [defaultGrp];
      grps.forEach((g) => {
        owners[g] = { id: env.id, kind: "env", label: env.label || env.id, live: true };
      });
    }
  };

  matchState(leadState, "lead", "lead_gpu");
  matchState(workerState, "worker", "worker_gpu");
  return owners;
}

export const $ = (id) => document.getElementById(id);
