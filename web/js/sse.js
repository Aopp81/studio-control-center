/* Studio Control Center v2 — Server-Sent Events (SSE) Live Stream */

import { $, state } from "./state.js";
import { appendLog, openModal } from "./api.js";
import {
  renderAllConfig,
  renderEnvironments,
  renderModels,
  renderStatus,
  setBusy,
  updateHints,
  updateLaunchButtonLabel,
} from "./panels.js";
import { scheduleAutoPreflight } from "./preflight.js";
import {
  loadRemoteWorkerVirtualUI,
  refreshWorkersOverview,
  renderClusterOverviewPanel,
  renderNodeSwitcher,
  renderWorkerContextBanner,
} from "./workers.js";

export function connectSSE() {
  const ssePill = $("ssePill");
  if (state.eventSource) {
    try {
      state.eventSource.close();
    } catch {}
  }
  const es = new EventSource("/api/events");
  state.eventSource = es;

  es.onopen = () => {
    ssePill.textContent = "● Live";
    ssePill.classList.add("connected");
  };

  es.onerror = () => {
    ssePill.textContent = "● Reconnecting";
    ssePill.classList.remove("connected");
  };

  es.addEventListener("log", (ev) => {
    appendLog(JSON.parse(ev.data));
  });

  es.addEventListener("status", (ev) => {
    renderStatus(JSON.parse(ev.data));
  });

  es.addEventListener("busy", (ev) => {
    const d = JSON.parse(ev.data);
    setBusy(d.busy);
  });

  es.addEventListener("session_updated", (ev) => {
    const d = JSON.parse(ev.data);
    state.activeSession = d.active_session || null;
    if (state.activeNodeView === "spark_cluster") {
      renderClusterOverviewPanel();
    }
  });

  es.addEventListener("model_switched", (ev) => {
    const d = JSON.parse(ev.data);
    const mids = Array.isArray(d.model_ids) ? d.model_ids : d.model_id ? [d.model_id] : [];
    if (mids.length) {
      state.selectedModelIds = mids;
      state.selectedModelId = mids[0] || "";
      renderEnvironments();
      renderModels();
      updateHints();
      scheduleAutoPreflight();
    }
  });

  es.addEventListener("config_updated", (ev) => {
    const d = JSON.parse(ev.data);
    if (d.config) {
      state.localConfig = d.config;
      if (state.activeNodeView === "local" || state.activeNodeView === "spark_cluster") {
        state.config = d.config;
        renderAllConfig();
      }
      refreshWorkersOverview();
    }
  });

  es.addEventListener("worker_status", (ev) => {
    const d = JSON.parse(ev.data);
    if (d.worker_id && d.runtime) {
      const target = (state.workers || []).find((w) => w.id === d.worker_id);
      if (target) {
        const wasOffline = target.runtime?.state !== "online";
        target.runtime = d.runtime;
        renderNodeSwitcher();
        renderWorkerContextBanner();
        updateLaunchButtonLabel();
        if (state.activeNodeView === "spark_cluster") {
          renderClusterOverviewPanel();
        }
        if (wasOffline && d.runtime.state === "online" && state.activeNodeView === `worker:${d.worker_id}`) {
          loadRemoteWorkerVirtualUI(d.worker_id);
        }
      }
    }
  });

  es.addEventListener("sudo_required", (ev) => {
    const d = JSON.parse(ev.data);
    const banner = $("shutdownPromptBanner");
    banner.textContent =
      d.reason === "auth_failed"
        ? `Sudo authentication failed on ${d.host_label}. Re-enter password and retry.`
        : `Passwordless sudo is not enabled on ${d.host_label}. Enter sudo password to complete shutdown.`;
    banner.classList.remove("hidden");
    $("shutdownSudoPw").value = "";
    openModal("modalShutdown");
    $("shutdownSudoPw").focus();
  });
}
