/* Studio Control Center v2 — Phase 5: Multi-PC Workers, Node Switcher, Fleet Matrix & Port Arbitration */

import {
  $,
  getLiveSparkOwners,
  loadNodeSelection,
  saveCurrentNodeSelection,
  state,
} from "./state.js";
import {
  api,
  appendLog,
  copyTextToClipboard,
  escapeHtml,
  openModal,
} from "./api.js";
import { renderAllConfig, renderProjects, updateLaunchButtonLabel } from "./panels.js";
import { refreshPromptContext } from "./composer.js";

export function getSelectedWorker() {
  if (!state.activeNodeView.startsWith("worker:")) return null;
  const wid = state.activeNodeView.slice("worker:".length);
  return (state.workers || []).find((w) => w.id === wid) || null;
}

export function renderPortArbBadge() {
  const btn = $("btnPortArbBadge");
  if (!btn) return;
  const pa = state.portArbitration;
  if (!pa) {
    btn.textContent = "Ports: local (:8005–:8008)";
    btn.className = "port-arb-pill";
    return;
  }
  const owner = pa.lease?.primary_owner_label || pa.lease?.primary_owner_node_id || "Master";
  if (!pa.healthy) {
    btn.textContent = `⚠ Port Overlap (${pa.conflicts.length})`;
    btn.className = "port-arb-pill conflict";
  } else {
    btn.textContent = `OWUI Lease: ${owner}`;
    btn.className = "port-arb-pill";
  }
}

export function renderNodeSwitcher() {
  const wrap = $("nodeSwitcherPills");
  if (!wrap || !state.localConfig) return;
  wrap.innerHTML = "";

  const node = state.localConfig.node || {};
  const hw = node.hardware || {};
  const gpuShort = hw.gpu ? hw.gpu.replace("NVIDIA ", "") : "Local";

  // 1. Local Master Pill (Primary)
  const masterBtn = document.createElement("button");
  masterBtn.className = `node-pill${state.activeNodeView === "local" ? " active" : ""}`;
  masterBtn.innerHTML = `
    <span class="dot dot-ok"></span>
    <span>${escapeHtml(node.label || "Primary")} (${escapeHtml(gpuShort)})</span>
    <span class="node-pill-state">Master</span>
  `;
  masterBtn.addEventListener("click", () => selectNodeView("local"));
  wrap.appendChild(masterBtn);

  // 2. Remote Worker Pills
  (state.workers || []).forEach((w) => {
    const viewKey = `worker:${w.id}`;
    const st = w.runtime?.state || "offline";
    const dotCls = st === "online" ? "dot-ok" : st === "waking" ? "dot-warn" : st === "auth_error" ? "dot-err" : "dot-muted";
    const stText = st === "online" ? "Online" : st === "waking" ? "Waking…" : st === "auth_error" ? "Auth Err" : "Offline / Wake";
    const btn = document.createElement("button");
    btn.className = `node-pill${state.activeNodeView === viewKey ? " active" : ""}`;
    btn.innerHTML = `
      <span class="dot ${dotCls}"></span>
      <span>${escapeHtml(w.label)}</span>
      <span class="node-pill-state">${stText}</span>
    `;
    btn.addEventListener("click", () => selectNodeView(viewKey));
    wrap.appendChild(btn);
  });

  // 3. Compute Cluster Overview Pill
  const hosts = Object.values(state.localConfig.hosts || {});
  if (hosts.length) {
    const sparkBtn = document.createElement("button");
    sparkBtn.className = `node-pill${state.activeNodeView === "spark_cluster" ? " active" : ""}`;
    const leadSt = state.status?.items?.lead?.state || "muted";
    sparkBtn.innerHTML = `
      <span class="dot dot-${leadSt}"></span>
      <span>Compute Cluster (${hosts.length} nodes)</span>
    `;
    sparkBtn.addEventListener("click", () => selectNodeView("spark_cluster"));
    wrap.appendChild(sparkBtn);
  }

  renderPortArbBadge();
}

export function renderClusterOverviewPanel() {
  const panel = $("clusterOverviewPanel");
  const wsControls = $("workstationControls");
  if (!panel) return;

  const isClusterView = state.activeNodeView === "spark_cluster";
  panel.classList.toggle("hidden", !isClusterView);
  if (wsControls) wsControls.classList.toggle("hidden", isClusterView);
  if (!isClusterView) {
    panel.innerHTML = "";
    return;
  }

  const cfg = state.localConfig || state.config || {};
  const hostsMap = cfg.hosts || {};
  const hostEntries = Object.entries(hostsMap);
  const totalMem = hostEntries.reduce((acc, [, h]) => acc + (Number(h.memory_gb) || 0), 0);
  const liveOwners = getLiveSparkOwners();
  const statusItems = state.status?.items || {};

  // 1. Compute host cards
  const sparkCardsHtml = hostEntries
    .map(([hid, h]) => {
      const grp = `${hid}_gpu`;
      const owner = liveOwners[grp] || null;
      const stItem = statusItems[hid] || { label: `${h.label || hid}: unknown`, state: "muted" };
      const dotCls = `dot-${stItem.state || "muted"}`;
      const availBadge = owner
        ? `<span class="badge badge-shared" title="Busy with ${escapeHtml(owner.label)} — shared multi-access for workers">Active · Shared</span>`
        : stItem.state === "err"
          ? `<span class="badge badge-inhibit">Unreachable</span>`
          : `<span class="badge badge-free" title="Compute host is idle — available for any workstation">Free Host</span>`;
      return `
        <div class="spark-node-card">
          <div class="spark-node-top">
            <span class="spark-node-name">
              <span class="dot ${dotCls}"></span>
              <span>${escapeHtml(h.label || hid)}</span>
            </span>
            <span class="badges">
              ${availBadge}
              ${h.memory_gb ? `<span class="badge badge-backend">${escapeHtml(h.memory_gb)} GB</span>` : ""}
            </span>
          </div>
          <div class="spark-workload-line">${escapeHtml(stItem.label || "Checking…")}</div>
          <div class="muted-note">
            SSH: <code>${escapeHtml(h.ssh_alias || "n/a")}</code> ·
            LAN: <code>${escapeHtml(h.ip || "n/a")}</code>${h.cx7_ip ? ` · Interconnect: <code>${escapeHtml(h.cx7_ip)}</code>` : ""}
          </div>
        </div>
      `;
    })
    .join("");

  // Helper to format apps/models/interfaces for a workstation row
  const envsById = new Map((cfg.environments || []).map((e) => [e.id, e]));
  const modsById = new Map((cfg.models || []).map((m) => [m.id, m]));
  const ifacesById = new Map((cfg.interfaces || []).map((i) => [i.id, i]));

  function formatSessionRow(sess, stagedSel, liveBridgesLabel, owuiPortsText, ocPortLabel) {
    const hasLive = Boolean(sess && ((sess.env_labels || []).length || (sess.model_labels || []).length));
    const appText = hasLive
      ? (sess.env_labels || []).join(" + ")
      : (stagedSel?.envIds || []).map((id) => envsById.get(id)?.label || id).join(" + ");
    const modText = hasLive
      ? (sess.model_labels || []).join(" + ")
      : (stagedSel?.modelIds || []).map((id) => (modsById.get(id)?.label || id).split("(")[0].trim()).join(" + ");
    const ifaceText = hasLive
      ? (sess.iface_labels || []).join(" + ")
      : (stagedSel?.ifaceIds || []).map((id) => (ifacesById.get(id)?.label || id).split("(")[0].trim()).join(" + ");

    const appCell = hasLive
      ? `<div class="fleet-cell-stack">
           <div class="fleet-pill-row"><span class="badge badge-live">RUNNING</span><strong>${escapeHtml(appText || "—")}</strong></div>
           ${sess.project_dir ? `<div class="muted-note"><code>${escapeHtml(sess.project_dir.split(/[\\/]/).pop() || sess.project_dir)}</code> · ${escapeHtml(sess.started_at || "")}</div>` : ""}
         </div>`
      : appText
        ? `<div class="fleet-pill-row"><span class="badge badge-staged">STAGED</span><span>${escapeHtml(appText)}</span></div>`
        : `<span class="muted-note">Idle</span>`;

    const modCell = hasLive
      ? `<div class="fleet-cell-stack">
           <strong>${escapeHtml(modText || "—")}</strong>
           ${(sess.shared_live_models || []).length ? '<span class="badge badge-shared">shared · live</span>' : ""}
         </div>`
      : modText
        ? `<span class="muted-note">${escapeHtml(modText)}</span>`
        : `<span class="muted-note">—</span>`;

    const reopenBtns = (sess?.urls || [])
      .map(
        (u, idx) =>
          `<button class="btn btn-tiny btn-accent" data-reopen-url="${escapeHtml(u.url)}" title="Re-open ${escapeHtml(u.label)} in browser">${escapeHtml(u.label)} ↗</button>`
      )
      .join("");

    const ifaceCell = `
      <div class="fleet-cell-stack">
        <div>${ifaceText ? escapeHtml(ifaceText) : '<span class="muted-note">No active UI</span>'}</div>
        <div class="muted-note">${escapeHtml(liveBridgesLabel || "Local: none")} · OWUI: <code>${escapeHtml(owuiPortsText)}</code>${ocPortLabel ? ` · OC: <code>${escapeHtml(ocPortLabel)}</code>` : ""}</div>
        ${reopenBtns ? `<div class="fleet-pill-row">${reopenBtns}</div>` : ""}
      </div>
    `;
    return { appCell, modCell, ifaceCell };
  }

  // 2. Local Primary workstation row
  const localNode = cfg.node || {};
  const localHw = localNode.hardware || {};
  const localGpu = localHw.gpu ? `${localHw.gpu.replace("NVIDIA ", "")}${localHw.vram_gb ? ` (${localHw.vram_gb} GB)` : ""}` : "Local Workstation";
  const localBridges = statusItems.bridges?.label || "Local: none";
  const localOcPort = localNode.ports?.opencode_web_port || 4096;
  const localRow = formatSessionRow(
    state.activeSession,
    state.nodeSelections?.local,
    localBridges,
    ":8005–:8008",
    `:${localOcPort}`
  );

  const pc1Html = `
    <tr>
      <td>
        <div class="fleet-node-cell">
          <div class="fleet-node-title">
            <span class="dot dot-ok"></span>
            <span>${escapeHtml(localNode.label || "Primary Master")}</span>
            <span class="badge badge-primary">Master</span>
          </div>
          <div class="muted-note">${escapeHtml(localGpu)}</div>
        </div>
      </td>
      <td>${localRow.appCell}</td>
      <td>${localRow.modCell}</td>
      <td>${localRow.ifaceCell}</td>
      <td>
        <div class="fleet-row-actions">
          <button class="btn btn-tiny" data-fleet-goto="local">Open Primary Tab</button>
          <button class="btn btn-subtle btn-tiny" id="btnFleetStopLocal" title="Close Primary tunnels, MCPO bridges & OpenCode Web (keeps worker brokers alive)">Stop Connections</button>
        </div>
      </td>
    </tr>
  `;

  // 3. Remote Worker rows
  const workerRowsHtml = (state.workers || [])
    .map((w) => {
      const rt = w.runtime || {};
      const st = rt.state || "offline";
      const isOnline = st === "online";
      const dotCls = isOnline ? "dot-ok" : st === "waking" ? "dot-warn" : st === "auth_error" ? "dot-err" : "dot-muted";
      const stBadge = isOnline
        ? '<span class="badge badge-live">Online</span>'
        : st === "waking"
          ? '<span class="badge badge-inhibit">Waking…</span>'
          : st === "auth_error"
            ? '<span class="badge badge-inhibit">Auth Err</span>'
            : '<span class="badge badge-staged">Offline</span>';
      const hw = w.hardware || {};
      const gpuText = hw.gpu ? `${hw.gpu.replace("NVIDIA ", "")}${hw.vram_gb ? ` (${hw.vram_gb} GB)` : ""}` : "Worker PC";
      const off = w.bridge_arbitration === "shared_primary" ? 0 : Number(w.reverse_tunnel_offset || 100);
      const owuiRange = off === 0 ? ":8005–:8008 (shared)" : `:${8005 + off}–:${8008 + off}`;
      const ocPort = w.opencode_broker_port || 4196;
      const wBridges = rt.status?.status?.items?.bridges?.label || (isOnline ? "Worker ready" : "Offline");
      const wRow = formatSessionRow(
        rt.active_session,
        state.nodeSelections?.[`worker:${w.id}`],
        wBridges,
        owuiRange,
        `:${ocPort}→:4096`
      );
      return `
        <tr>
          <td>
            <div class="fleet-node-cell">
              <div class="fleet-node-title">
                <span class="dot ${dotCls}"></span>
                <span>${escapeHtml(w.label || w.id)}</span>
                ${stBadge}
              </div>
              <div class="muted-note">${escapeHtml(gpuText)}</div>
            </div>
          </td>
          <td>${wRow.appCell}</td>
          <td>${wRow.modCell}</td>
          <td>${wRow.ifaceCell}</td>
          <td>
            <div class="fleet-row-actions">
              <button class="btn btn-tiny" data-fleet-goto="worker:${escapeHtml(w.id)}">Open Tab</button>
              ${
                isOnline
                  ? `<button class="btn btn-subtle btn-tiny" data-fleet-stop-wk="${escapeHtml(w.id)}">Stop Connections</button>
                     <button class="btn btn-subtle btn-tiny" data-fleet-disc-wk="${escapeHtml(w.id)}" title="Close Master broker tunnel without stopping the worker agent">Disconnect</button>
                     <button class="btn btn-subtle btn-tiny" data-fleet-sleep-wk="${escapeHtml(w.id)}">Sleep</button>
                     <button class="btn btn-danger-soft btn-tiny" data-fleet-shut-wk="${escapeHtml(w.id)}">Shutdown</button>`
                  : `<button class="btn btn-accent btn-tiny" data-fleet-probe-wk="${escapeHtml(w.id)}">Probe</button>
                     <button class="btn btn-launch btn-tiny" data-fleet-wake-wk="${escapeHtml(w.id)}">Wake (WoL)</button>`
              }
            </div>
          </td>
        </tr>
      `;
    })
    .join("");

  panel.innerHTML = `
    <div class="fleet-header">
      <div class="fleet-title-group">
        <h3>Compute Cluster &amp; Studio Fleet Overview</h3>
        <span class="badge badge-cat">${totalMem} GB Total Unified Memory</span>
        <span class="muted-note">Live compute &amp; workstation matrix</span>
      </div>
      <div class="fleet-actions">
        <button class="btn btn-subtle btn-tiny" id="btnFleetRefresh">Refresh All</button>
        <button class="btn btn-danger-soft btn-tiny" id="btnFleetStopAll" title="Stop tunnels, MCPO bridges & OpenCode Web on Primary and every online worker PC">Stop All Connections (Primary + Workers)</button>
        <button class="btn btn-danger-soft btn-tiny" id="btnFleetBaseline">Restore Baseline</button>
        <button class="btn btn-danger btn-tiny" id="btnFleetShutdownSparks">Shutdown Cluster</button>
        <button class="btn btn-tiny" id="btnFleetBackLocal">Back to Primary</button>
      </div>
    </div>

    <div class="fleet-section-label">1. Compute Cluster Nodes (Primary-Owned Resources)</div>
    <div class="spark-matrix-grid">${sparkCardsHtml}</div>

    <div class="fleet-section-label">2. Studio Workstations &amp; Active Sessions Matrix</div>
    <div class="fleet-table-wrap">
      <table class="fleet-table">
        <thead>
          <tr>
            <th>Workstation</th>
            <th>Environment / App</th>
            <th>AI Model(s)</th>
            <th>Interface, Live Ports &amp; Tabs</th>
            <th style="text-align:right">Quick Controls</th>
          </tr>
        </thead>
        <tbody>
          ${pc1Html}
          ${workerRowsHtml}
        </tbody>
      </table>
    </div>
  `;

  // Wire fleet actions
  panel.querySelector("#btnFleetRefresh")?.addEventListener("click", () => {
    $("btnRefresh").click();
    refreshWorkersOverview();
  });
  panel.querySelector("#btnFleetBackLocal")?.addEventListener("click", () => selectNodeView("local"));
  panel.querySelector("#btnFleetBaseline")?.addEventListener("click", () => $("btnRestoreBaseline").click());
  panel.querySelector("#btnFleetShutdownSparks")?.addEventListener("click", () => $("btnShutdown").click());
  panel.querySelector("#btnFleetStopLocal")?.addEventListener("click", () => {
    api("/api/tunnels/stop", { method: "POST", body: "{}" })
      .then(() => {
        state.activeSession = null;
        renderClusterOverviewPanel();
      })
      .catch((err) => appendLog({ ts: "UI", msg: `ERROR: ${err.message}` }));
  });
  panel.querySelector("#btnFleetStopAll")?.addEventListener("click", async () => {
    try {
      const res = await api("/api/fleet/stop-all", { method: "POST", body: "{}" });
      state.activeSession = null;
      if (res.workers) state.workers = res.workers;
      renderNodeSwitcher();
      renderClusterOverviewPanel();
    } catch (err) {
      appendLog({ ts: "UI", msg: `Stop All ERROR: ${err.message}` });
    }
  });

  panel.querySelectorAll("[data-fleet-goto]").forEach((btn) => {
    btn.addEventListener("click", () => selectNodeView(btn.dataset.fleetGoto));
  });
  panel.querySelectorAll("[data-reopen-url]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const u = btn.dataset.reopenUrl;
      if (u) {
        api("/api/open-url", { method: "POST", body: JSON.stringify({ url: u }) }).catch(() => window.open(u, "_blank"));
      }
    });
  });
  panel.querySelectorAll("[data-fleet-stop-wk]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const wid = btn.dataset.fleetStopWk;
      api(`/api/workers/${encodeURIComponent(wid)}/stop`, { method: "POST", body: "{}" })
        .then(() => refreshWorkersOverview().then(renderClusterOverviewPanel))
        .catch((err) => appendLog({ ts: "UI", msg: `Worker stop ERROR: ${err.message}` }));
    });
  });
  panel.querySelectorAll("[data-fleet-disc-wk]").forEach((btn) => {
    btn.addEventListener("click", () => disconnectWorkerById(btn.dataset.fleetDiscWk).then(renderClusterOverviewPanel));
  });
  panel.querySelectorAll("[data-fleet-probe-wk]").forEach((btn) => {
    btn.addEventListener("click", () => probeWorkerById(btn.dataset.fleetProbeWk).then(renderClusterOverviewPanel));
  });
  panel.querySelectorAll("[data-fleet-wake-wk]").forEach((btn) => {
    btn.addEventListener("click", () => wakeWorkerById(btn.dataset.fleetWakeWk).then(renderClusterOverviewPanel));
  });
  panel.querySelectorAll("[data-fleet-sleep-wk]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const w = (state.workers || []).find((x) => x.id === btn.dataset.fleetSleepWk);
      if (w) sendWorkerPower(w, "sleep").then(renderClusterOverviewPanel);
    });
  });
  panel.querySelectorAll("[data-fleet-shut-wk]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const w = (state.workers || []).find((x) => x.id === btn.dataset.fleetShutWk);
      if (w) sendWorkerPower(w, "shutdown").then(renderClusterOverviewPanel);
    });
  });
}

export function renderWorkerContextBanner() {
  const banner = $("workerContextBanner");
  if (!banner) return;

  if (state.activeNodeView === "local" || state.activeNodeView === "spark_cluster") {
    banner.classList.add("hidden");
    banner.innerHTML = "";
    return;
  }

  const w = getSelectedWorker();
  if (!w) {
    banner.classList.add("hidden");
    return;
  }

  const st = w.runtime?.state || "offline";
  const tagCls = st === "online" ? "pf-status-pass" : st === "waking" ? "pf-status-warn" : "pf-status-fail";
  const hw = w.hardware || {};
  const hwText = [hw.gpu, hw.vram_gb ? `${hw.vram_gb} GB VRAM` : "", hw.cpu, hw.ram_gb ? `${hw.ram_gb} GB RAM` : "", hw.storage]
    .filter(Boolean)
    .join(" · ");
  const transportStr =
    w.transport === "ssh_broker"
      ? `SSH Broker via ${w.broker_ssh_alias} (:${w.broker_remote_port} · zero inbound LAN)`
      : `${w.transport.toUpperCase()}: ${w.endpoint_url || "unset"}`;
  const portRange =
    w.bridge_arbitration === "shared_primary"
      ? "Shared Primary Lease (:8005–:8008)"
      : `Dedicated Offset +${w.reverse_tunnel_offset} (:${8005 + (w.reverse_tunnel_offset || 0)}–:${8008 + (w.reverse_tunnel_offset || 0)})`;
  const rolesHtml = (w.offload_roles || []).map((r) => `<span class="badge">${escapeHtml(r)}</span>`).join("");

  banner.innerHTML = `
    <div class="worker-banner-top">
      <div>
        <div class="worker-banner-title">
          <h3>Virtual Remote UI: ${escapeHtml(w.label)}</h3>
          <span class="pf-status-tag ${tagCls}">${escapeHtml(st.toUpperCase())}</span>
          <span class="badge badge-backend">${escapeHtml(w.os || "windows")}</span>
        </div>
        <div class="muted-note">${escapeHtml(hwText || "Worker workstation")}</div>
        <div class="muted-note">Transport: <code>${escapeHtml(transportStr)}</code> · OWUI Bridges: <code>${escapeHtml(portRange)}</code>${w.wol?.mac ? ` · WoL MAC: <code>${escapeHtml(w.wol.mac)}</code>` : " · WoL MAC not set"}</div>
        ${w.runtime?.last_error ? `<div class="pf-hint">Note: ${escapeHtml(w.runtime.last_error)}</div>` : ""}
      </div>
      <div class="worker-banner-actions">
        <button class="btn btn-launch btn-tiny" id="btnWkWake">Wake PC (WoL)</button>
        <button class="btn btn-accent btn-tiny" id="btnWkProbe">Probe Now</button>
        <button class="btn btn-subtle btn-tiny" id="btnWkDisconnect" ${st !== "online" && st !== "auth_error" ? "disabled" : ""} title="Close Master broker tunnel and switch back to Primary (leaves worker running)">Disconnect</button>
        <button class="btn btn-subtle btn-tiny" id="btnWkStop" ${st !== "online" ? "disabled" : ""}>Stop Bridges</button>
        <button class="btn btn-subtle btn-tiny" id="btnWkSleep" ${st !== "online" ? "disabled" : ""}>Sleep PC</button>
        <button class="btn btn-danger-soft btn-tiny" id="btnWkShutdown" ${st !== "online" ? "disabled" : ""}>Shutdown PC</button>
        <button class="btn btn-tiny" id="btnWkEdit">Edit / --agent Setup</button>
        <button class="btn btn-tiny" id="btnWkBackLocal">Back to Primary</button>
      </div>
    </div>
    ${rolesHtml ? `<div class="worker-roles">${rolesHtml}</div>` : ""}
    ${
      st === "auth_error"
        ? `<div class="error-banner">Authentication failed for <strong>${escapeHtml(w.label)}</strong>: ${escapeHtml(w.runtime?.last_error || "invalid or missing token")}. Verify <code>${escapeHtml(w.token_env || "STUDIO_WORKER_TOKEN")}</code> matches on both Master and Worker.</div>`
        : st !== "online"
          ? `<div class="warn-banner">Worker <strong>${escapeHtml(w.label)}</strong> is currently offline/asleep. Click <strong>Wake PC (WoL)</strong> to boot it and auto-connect, or click <strong>Edit / --agent Setup</strong> for the worker launch command.</div>`
          : `<div class="success-banner">Connected to live <strong>${escapeHtml(w.label)}</strong>! Apps &amp; MCP bridges run on this worker; browser UIs (OpenCode Web <code>:${escapeHtml(w.opencode_broker_port || 4196)}</code>, Open WebUI) open here on Master. Busy compute hosts are shared (not usurped).</div>`
    }
  `;
  banner.classList.remove("hidden");

  banner.querySelector("#btnWkWake")?.addEventListener("click", () => wakeWorkerById(w.id));
  banner.querySelector("#btnWkProbe")?.addEventListener("click", () => probeWorkerById(w.id));
  banner.querySelector("#btnWkDisconnect")?.addEventListener("click", () => disconnectWorkerById(w.id));
  banner.querySelector("#btnWkBackLocal")?.addEventListener("click", () => selectNodeView("local"));
  banner.querySelector("#btnWkStop")?.addEventListener("click", () => {
    api(`/api/workers/${encodeURIComponent(w.id)}/stop`, { method: "POST", body: "{}" }).catch((err) =>
      appendLog({ ts: "UI", msg: `Worker stop ERROR: ${err.message}` })
    );
  });
  banner.querySelector("#btnWkSleep")?.addEventListener("click", () => sendWorkerPower(w, "sleep"));
  banner.querySelector("#btnWkShutdown")?.addEventListener("click", () => sendWorkerPower(w, "shutdown"));
  banner.querySelector("#btnWkEdit")?.addEventListener("click", () => openWorkersModal("profiles", w.id));
}

export async function selectNodeView(viewKey) {
  // Save the departing tab's independent Sections 1–3 & project selection
  saveCurrentNodeSelection(state.activeNodeView);
  state.activeNodeView = viewKey;
  loadNodeSelection(viewKey);
  renderNodeSwitcher();

  if (viewKey === "local" || viewKey === "spark_cluster") {
    state.remoteWorkerState = null;
    if (state.localConfig) {
      state.config = state.localConfig;
      renderAllConfig();
    }
    if (state.localProjects) renderProjects(state.localProjects);
    renderWorkerContextBanner();
    renderClusterOverviewPanel();
    updateLaunchButtonLabel();
    refreshPromptContext();
    return;
  }

  const wid = viewKey.slice("worker:".length);
  // Immediately render with independent worker selection (no bleed from Primary)
  if (state.config) renderAllConfig();
  renderWorkerContextBanner();
  renderClusterOverviewPanel();
  updateLaunchButtonLabel();
  await loadRemoteWorkerVirtualUI(wid);
}

export async function loadRemoteWorkerVirtualUI(workerId) {
  try {
    const res = await api(`/api/workers/${encodeURIComponent(workerId)}/state`);
    if (res.online && res.state) {
      state.remoteWorkerState = res.state;
      const target = (state.workers || []).find((w) => w.id === workerId);
      if (target) target.runtime = { ...(target.runtime || {}), state: "online", last_error: "" };
      if (res.state.config) {
        state.config = res.state.config;
        renderAllConfig();
      }
      if (res.state.projects) renderProjects(res.state.projects);
    } else {
      state.remoteWorkerState = null;
      const target = (state.workers || []).find((w) => w.id === workerId);
      if (target) target.runtime = { ...(target.runtime || {}), state: "offline", last_error: res.error || "" };
    }
  } catch (err) {
    appendLog({ ts: "UI", msg: `Worker state note: ${err.message}` });
  }
  renderNodeSwitcher();
  renderWorkerContextBanner();
  updateLaunchButtonLabel();
}

export async function refreshWorkersOverview() {
  try {
    const data = await api("/api/workers");
    state.workers = data.workers || [];
    state.portArbitration = data.port_arbitration || null;
    renderNodeSwitcher();
    renderWorkerContextBanner();
  } catch (err) {
    appendLog({ ts: "UI", msg: `Workers refresh note: ${err.message}` });
  }
}

export async function probeWorkerById(workerId) {
  try {
    const data = await api(`/api/workers/${encodeURIComponent(workerId)}/probe`, {
      method: "POST",
      body: JSON.stringify({ open_broker: true }),
    });
    state.workers = data.workers || state.workers;
    state.portArbitration = data.port_arbitration || state.portArbitration;
    renderNodeSwitcher();
    renderWorkerContextBanner();
    updateLaunchButtonLabel();
    if (data.ok && state.activeNodeView === `worker:${workerId}`) {
      await loadRemoteWorkerVirtualUI(workerId);
    }
  } catch (err) {
    appendLog({ ts: "UI", msg: `Probe worker ERROR: ${err.message}` });
  }
}

export async function disconnectWorkerById(workerId) {
  try {
    const data = await api(`/api/workers/${encodeURIComponent(workerId)}/disconnect`, {
      method: "POST",
      body: "{}",
    });
    state.workers = data.workers || state.workers;
    state.portArbitration = data.port_arbitration || state.portArbitration;
    if (state.activeNodeView === `worker:${workerId}`) {
      await selectNodeView("local");
    } else {
      renderNodeSwitcher();
      renderWorkerContextBanner();
      updateLaunchButtonLabel();
    }
  } catch (err) {
    appendLog({ ts: "UI", msg: `Disconnect worker ERROR: ${err.message}` });
  }
}

export async function wakeWorkerById(workerId) {
  try {
    const data = await api(`/api/workers/${encodeURIComponent(workerId)}/wake`, {
      method: "POST",
      body: JSON.stringify({ poll_secs: 120 }),
    });
    state.workers = data.workers || state.workers;
    renderNodeSwitcher();
    renderWorkerContextBanner();
  } catch (err) {
    appendLog({ ts: "UI", msg: `Wake-on-LAN ERROR: ${err.message}` });
    openWorkersModal("profiles", workerId);
  }
}

export async function sendWorkerPower(worker, action) {
  if (!window.confirm(`Send graceful '${action.toUpperCase()}' command to ${worker.label}?`)) return;
  try {
    const data = await api(`/api/workers/${encodeURIComponent(worker.id)}/power`, {
      method: "POST",
      body: JSON.stringify({ action }),
    });
    state.workers = data.workers || state.workers;
    renderNodeSwitcher();
    renderWorkerContextBanner();
    updateLaunchButtonLabel();
  } catch (err) {
    appendLog({ ts: "UI", msg: `Worker ${action} ERROR: ${err.message}` });
  }
}

export function showWorkersTab(tabName) {
  document.querySelectorAll("[data-wtab]").forEach((b) => {
    b.classList.toggle("active", b.dataset.wtab === tabName);
  });
  $("wTabProfiles").classList.toggle("hidden", tabName !== "profiles");
  $("wTabAgentCmd").classList.toggle("hidden", tabName !== "agentcmd");
  $("wTabPorts").classList.toggle("hidden", tabName !== "ports");
  if (tabName === "ports") renderPortArbTab();
  if (tabName === "agentcmd") renderAgentCmdTab();
}

export function updateWorkerTransportFields() {
  const t = $("wkTransport").value;
  $("wkEndpointWrap").classList.toggle("hidden", t === "ssh_broker");
  $("wkBrokerAliasWrap").classList.toggle("hidden", t !== "ssh_broker");
  $("wkBrokerPortsWrap").classList.toggle("hidden", t !== "ssh_broker");
}

export function populateWorkerForm(w) {
  $("wkError").classList.add("hidden");
  $("wkWarn").classList.add("hidden");
  $("wkSuccess").classList.add("hidden");
  if (!w) {
    $("wkId").value = "";
    $("wkLabel").value = "";
    $("wkTransport").value = "ssh_broker";
    $("wkTokenEnv").value = "STUDIO_WORKER_TOKEN";
    $("wkEndpointUrl").value = "";
    $("wkBrokerAlias").value = state.localConfig?.hosts?.lead?.ssh_alias || "";
    $("wkBrokerPort").value = 8775;
    $("wkAgentPort").value = 8766;
    $("wkBridgeArb").value = "dedicated_offset";
    $("wkPortOffset").value = 100;
    $("wkWolMac").value = "";
    $("wkWolBroadcast").value = "255.255.255.255";
    $("wkWolRelay").value = "";
    $("wkGpu").value = "";
    $("wkVram").value = 12;
    $("wkCpu").value = "";
    $("wkRam").value = 64;
    $("wkOs").value = "windows";
    $("wkStorage").value = "";
    $("wkRoles").value = "";
    $("wkNotes").value = "";
    $("wkTokenEnvHint").textContent = "Zero secrets stored on disk: set the env var on both Master & Worker.";
  } else {
    $("wkId").value = w.id || "";
    $("wkLabel").value = w.label || "";
    $("wkTransport").value = w.transport || "ssh_broker";
    $("wkTokenEnv").value = w.token_env || "STUDIO_WORKER_TOKEN";
    $("wkEndpointUrl").value = w.endpoint_url || "";
    $("wkBrokerAlias").value = w.broker_ssh_alias || state.localConfig?.hosts?.lead?.ssh_alias || "";
    $("wkBrokerPort").value = w.broker_remote_port || 8775;
    $("wkAgentPort").value = w.agent_port || 8766;
    $("wkBridgeArb").value = w.bridge_arbitration || "dedicated_offset";
    $("wkPortOffset").value = w.reverse_tunnel_offset ?? 100;
    $("wkWolMac").value = w.wol?.mac || "";
    $("wkWolBroadcast").value = w.wol?.broadcast || "255.255.255.255";
    $("wkWolRelay").value = w.wol?.relay_host_id || "";
    $("wkGpu").value = w.hardware?.gpu || "";
    $("wkVram").value = w.hardware?.vram_gb || 0;
    $("wkCpu").value = w.hardware?.cpu || "";
    $("wkRam").value = w.hardware?.ram_gb || 0;
    $("wkOs").value = w.os || "windows";
    $("wkStorage").value = w.hardware?.storage || "";
    $("wkRoles").value = (w.offload_roles || []).join(", ");
    $("wkNotes").value = w.notes || "";
    $("wkTokenEnvHint").textContent = w.token_env_present
      ? `Env var '${w.token_env}' is set on this Master session.`
      : `Env var '${w.token_env}' is not currently set on Master (set it before connecting to authenticated workers).`;
  }
  updateWorkerTransportFields();
}

export function renderWorkerEditSelect(selectedId = "") {
  const sel = $("workerEditSelect");
  sel.innerHTML = '<option value="__new__">+ New Worker Profile…</option>';
  (state.workers || []).forEach((w) => {
    const opt = document.createElement("option");
    opt.value = w.id;
    opt.textContent = `${w.label} (${w.id})`;
    sel.appendChild(opt);
  });
  if (selectedId && (state.workers || []).some((w) => w.id === selectedId)) {
    sel.value = selectedId;
    populateWorkerForm(state.workers.find((w) => w.id === selectedId));
  } else if (state.workers.length) {
    sel.value = state.workers[0].id;
    populateWorkerForm(state.workers[0]);
  } else {
    sel.value = "__new__";
    populateWorkerForm(null);
  }
}

export function renderAgentCmdTab() {
  const selId = $("workerEditSelect").value;
  const w = (state.workers || []).find((x) => x.id === selId) || state.workers[0];
  if (!w || !w.setup_commands) {
    $("wkCmdWin").value = "Save a worker profile first to generate its --agent launch command.";
    $("wkCmdPosix").value = "";
    $("wkCmdMasterEnv").value = "";
    return;
  }
  $("wkCmdWin").value = w.setup_commands.windows_powershell || "";
  $("wkCmdPosix").value = w.setup_commands.posix_bash || "";
  $("wkCmdMasterEnv").value = w.setup_commands.master_env_hint || "";
}

export function renderPortArbTab() {
  const pa = state.portArbitration;
  const summary = $("portArbSummary");
  const list = $("portArbList");
  list.innerHTML = "";
  if (!pa) return;

  if (pa.healthy) {
    summary.className = "success-banner";
    summary.textContent = `Conflict-free! Active primary Open WebUI lease (:8005–:8008): ${pa.lease?.primary_owner_label || pa.lease?.primary_owner_node_id}.`;
  } else {
    summary.className = "error-banner";
    summary.textContent = pa.conflicts.map((c) => c.message).join(" · ");
  }

  (pa.nodes || []).forEach((n) => {
    const row = document.createElement("div");
    row.className = `pf-row ${n.owns_primary_lease ? "pf-pass" : ""}`;
    row.innerHTML = `
      <div class="pf-row-top">
        <span class="pf-row-left">
          <span class="badge badge-backend">${escapeHtml(n.role)}</span>
          <span>${escapeHtml(n.label)}</span>
          ${n.owns_primary_lease ? '<span class="pf-status-tag pf-status-pass">Primary Lease Owner</span>' : ""}
        </span>
        <button class="btn btn-tiny" data-lease-node="${escapeHtml(n.node_id)}" ${n.owns_primary_lease ? "disabled" : ""}>
          Assign Primary Lease (:8005–:8008)
        </button>
      </div>
      <div class="pf-detail">Mode: <code>${escapeHtml(n.arbitration)}</code> · Offset: <code>+${n.offset}</code> · Remote Ports: <code>${n.ports.map((p) => `:${p}`).join(", ")}</code></div>
    `;
    const btn = row.querySelector("[data-lease-node]");
    if (btn) {
      btn.addEventListener("click", async () => {
        try {
          const res = await api("/api/ports/lease", {
            method: "POST",
            body: JSON.stringify({ node_id: n.node_id }),
          });
          state.portArbitration = res.port_arbitration;
          renderPortArbBadge();
          renderPortArbTab();
        } catch (err) {
          appendLog({ ts: "UI", msg: `Port lease ERROR: ${err.message}` });
        }
      });
    }
    list.appendChild(row);
  });
}

export async function openWorkersModal(tabName = "profiles", workerId = "") {
  await refreshWorkersOverview();
  renderWorkerEditSelect(workerId);
  showWorkersTab(tabName);
  openModal("modalWorkers");
}

export function initWorkers() {
  document.querySelectorAll("[data-wtab]").forEach((b) => {
    b.addEventListener("click", () => showWorkersTab(b.dataset.wtab));
  });

  $("wkTransport").addEventListener("change", updateWorkerTransportFields);

  $("workerEditSelect").addEventListener("change", () => {
    const val = $("workerEditSelect").value;
    if (val === "__new__") populateWorkerForm(null);
    else populateWorkerForm((state.workers || []).find((w) => w.id === val) || null);
    renderAgentCmdTab();
  });

  $("btnWorkerNew").addEventListener("click", () => {
    $("workerEditSelect").value = "__new__";
    populateWorkerForm(null);
  });

  $("btnWorkerProbeInModal").addEventListener("click", async () => {
    const wid = $("wkId").value.trim();
    if (!wid) return;
    await probeWorkerById(wid);
    const w = (state.workers || []).find((x) => x.id === wid);
    if (w) {
      $("wkSuccess").textContent = `Probe result for ${w.label}: ${(w.runtime?.state || "offline").toUpperCase()}${w.runtime?.last_error ? ` (${w.runtime.last_error})` : ""}`;
      $("wkSuccess").classList.remove("hidden");
    }
  });

  $("btnSaveWorker").addEventListener("click", async () => {
    $("wkError").classList.add("hidden");
    $("wkWarn").classList.add("hidden");
    $("wkSuccess").classList.add("hidden");
    const brokerPort = Number($("wkBrokerPort").value || 8775);
    const payload = {
      id: $("wkId").value.trim(),
      label: $("wkLabel").value.trim(),
      os: $("wkOs").value || "windows",
      transport: $("wkTransport").value,
      token_env: $("wkTokenEnv").value.trim() || "STUDIO_WORKER_TOKEN",
      endpoint_url: $("wkEndpointUrl").value.trim(),
      broker_ssh_alias: $("wkBrokerAlias").value.trim(),
      broker_remote_port: brokerPort,
      broker_local_port: brokerPort,
      agent_port: Number($("wkAgentPort").value || 8766),
      bridge_arbitration: $("wkBridgeArb").value,
      reverse_tunnel_offset: Number($("wkPortOffset").value || 0),
      hardware: {
        gpu: $("wkGpu").value.trim(),
        vram_gb: Number($("wkVram").value || 0),
        cpu: $("wkCpu").value.trim(),
        ram_gb: Number($("wkRam").value || 0),
        storage: $("wkStorage").value.trim(),
      },
      wol: {
        mac: $("wkWolMac").value.trim(),
        broadcast: $("wkWolBroadcast").value.trim() || "255.255.255.255",
        port: 9,
        relay_host_id: $("wkWolRelay").value.trim(),
      },
      offload_roles: $("wkRoles").value.trim(),
      notes: $("wkNotes").value.trim(),
    };
    try {
      const res = await api("/api/workers", {
        method: "POST",
        body: JSON.stringify({ worker: payload, allow_update: true }),
      });
      state.localConfig = res.config;
      state.workers = res.workers || [];
      state.portArbitration = res.port_arbitration || null;
      renderNodeSwitcher();
      renderWorkerEditSelect(res.entry.id);
      renderAgentCmdTab();
      $("wkSuccess").textContent = `Saved worker '${res.entry.label}' to cluster_config.json.`;
      $("wkSuccess").classList.remove("hidden");
      if (res.warnings?.length) {
        $("wkWarn").textContent = res.warnings.join(" · ");
        $("wkWarn").classList.remove("hidden");
      }
    } catch (err) {
      $("wkError").textContent = err.message;
      $("wkError").classList.remove("hidden");
    }
  });

  $("btnWorkerDelete").addEventListener("click", async () => {
    const wid = $("workerEditSelect").value;
    if (!wid || wid === "__new__") return;
    if (!window.confirm(`Remove worker profile '${wid}' from cluster_config.json?`)) return;
    try {
      const res = await api(`/api/workers/${encodeURIComponent(wid)}`, { method: "DELETE" });
      state.localConfig = res.config;
      state.workers = res.workers || [];
      state.portArbitration = res.port_arbitration || null;
      if (state.activeNodeView === `worker:${wid}`) selectNodeView("local");
      renderNodeSwitcher();
      renderWorkerEditSelect();
    } catch (err) {
      $("wkError").textContent = err.message;
      $("wkError").classList.remove("hidden");
    }
  });

  $("btnCopyWinAgentCmd").addEventListener("click", async () => {
    await copyTextToClipboard($("wkCmdWin").value);
    $("wkCmdFeedback").textContent = "Copied Windows PowerShell --agent command to clipboard.";
    $("wkCmdFeedback").classList.remove("hidden");
  });

  $("btnCopyPosixAgentCmd").addEventListener("click", async () => {
    await copyTextToClipboard($("wkCmdPosix").value);
    $("wkCmdFeedback").textContent = "Copied Linux/macOS Bash --agent command to clipboard.";
    $("wkCmdFeedback").classList.remove("hidden");
  });

  $("btnManageWorkers").addEventListener("click", () => openWorkersModal("profiles"));

  $("btnPortArbBadge").addEventListener("click", () => openWorkersModal("ports"));
}
