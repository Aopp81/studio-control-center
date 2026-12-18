/* Studio Control Center v2 — Modular ES Entry Point */

import { $, state } from "./js/state.js";
import { api, appendLog } from "./js/api.js";
import { renderAllConfig, renderProjects, renderStatus, setBusy } from "./js/panels.js";
import { connectSSE } from "./js/sse.js";
import { initModals } from "./js/modals.js";
import { initComposer, loadPromptStateForProject } from "./js/composer.js";
import { initPreflight } from "./js/preflight.js";
import { initOnboarding } from "./js/onboarding.js";
import { initWorkers, renderClusterOverviewPanel, renderNodeSwitcher } from "./js/workers.js";

async function init() {
  try {
    const snap = await api("/api/state");
    $("versionPill").textContent = `v${snap.version || "2"}`;
    state.localConfig = snap.config;
    state.localProjects = snap.projects;
    state.config = snap.config;
    state.verifiedCombos = snap.verified_combos || {};
    state.assistantStatus = snap.assistant_status || null;
    state.workers = snap.workers || [];
    state.portArbitration = snap.port_arbitration || null;
    state.activeSession = snap.active_session || null;
    renderAllConfig();
    renderNodeSwitcher();
    renderClusterOverviewPanel();
    renderProjects(snap.projects);
    setBusy(snap.busy);
    if (snap.status) renderStatus({ ...snap.status, auto_select: true });
    (snap.logs || []).forEach(appendLog);
    await loadPromptStateForProject();
    connectSSE();
  } catch (err) {
    appendLog({ ts: "UI", msg: `ERROR initializing daemon state: ${err.message}` });
  }
}

initModals();
initComposer();
initPreflight();
initOnboarding();
initWorkers();
init();
