/* Studio Control Center v2 — Core Controls, Folder Browser, Config/Bundle/Shutdown & Help Modals */

import { $, saveCurrentNodeSelection, state } from "./state.js";
import {
  api,
  appendLog,
  closeModal,
  escapeHtml,
  openModal,
} from "./api.js";
import {
  getMissingSections,
  isSelectionComplete,
  renderAllConfig,
  renderEnvironments,
  renderInterfaces,
  renderModels,
  renderProjects,
  updateHints,
} from "./panels.js";
import { loadPromptStateForProject, refreshPromptContext, renderTemplateSelect } from "./composer.js";
import { scheduleAutoPreflight } from "./preflight.js";
import { getSelectedWorker } from "./workers.js";

let fbState = { path: "", parent: "", projectsRoot: "", selectedPath: "" };

export async function loadFolderBrowser(dirPath = "") {
  $("fbError").classList.add("hidden");
  $("fbList").innerHTML = '<div class="muted-note" style="padding:8px">Loading…</div>';
  try {
    const qs = dirPath ? `?path=${encodeURIComponent(dirPath)}` : "";
    const data = await api(`/api/fs/list${qs}`);
    fbState.path = data.path || "";
    fbState.parent = data.parent || "";
    fbState.projectsRoot = data.projects_root || "";
    fbState.selectedPath = fbState.path;
    $("fbCurrentPath").textContent = fbState.path;
    $("btnFbUp").disabled = !fbState.parent;

    const drivesWrap = $("fbDrives");
    drivesWrap.innerHTML = "";
    (data.drives || []).forEach((drv) => {
      const b = document.createElement("button");
      b.className = "btn btn-tiny";
      b.textContent = drv.replace(/\\$/, "");
      b.addEventListener("click", () => loadFolderBrowser(drv));
      drivesWrap.appendChild(b);
    });

    if (data.error) {
      $("fbError").textContent = data.error;
      $("fbError").classList.remove("hidden");
    }

    const list = $("fbList");
    list.innerHTML = "";
    const entries = data.entries || [];
    if (!entries.length) {
      list.innerHTML = '<div class="muted-note" style="padding:8px">No subfolders here — click "Select This Folder" to use this directory.</div>';
      return;
    }
    entries.forEach((item) => {
      const row = document.createElement("button");
      row.type = "button";
      row.className = "fb-row";
      row.innerHTML = `
        <span>📁 ${escapeHtml(item.name)}</span>
        <span class="badges">
          ${item.has_opencode ? '<span class="badge badge-backend">opencode.json</span>' : ""}
          ${item.has_scene_state ? '<span class="badge badge-cat">SCENE_STATE</span>' : ""}
        </span>
      `;
      row.addEventListener("click", () => {
        list.querySelectorAll(".fb-row").forEach((r) => r.classList.remove("selected"));
        row.classList.add("selected");
        fbState.selectedPath = item.path;
        $("fbCurrentPath").textContent = item.path;
      });
      row.addEventListener("dblclick", () => loadFolderBrowser(item.path));
      list.appendChild(row);
    });
  } catch (err) {
    $("fbError").textContent = err.message;
    $("fbError").classList.remove("hidden");
  }
}

export function showConfigTab(tab) {
  state.activeConfigTab = tab;
  document.querySelectorAll("[data-tab]").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tab);
  });
  const isCluster = tab === "cluster";
  $("configFilePath").textContent = isCluster
    ? `File: ${state.rawConfig.cluster_path}`
    : `File: ${state.rawConfig.node_path}`;
  $("configEditor").value = JSON.stringify(
    isCluster ? state.rawConfig.cluster : state.rawConfig.node,
    null,
    2
  );
  $("configError").classList.add("hidden");
  $("configSuccess").classList.add("hidden");
}

export function showHelpTab(tabName) {
  document.querySelectorAll("[data-helptab]").forEach((b) => {
    b.classList.toggle("active", b.dataset.helptab === tabName);
  });
  $("helpTabStart").classList.toggle("hidden", tabName !== "start");
  $("helpTabComposer").classList.toggle("hidden", tabName !== "composer");
  $("helpTabDoctor").classList.toggle("hidden", tabName !== "doctor");
  $("helpTabOnboarding").classList.toggle("hidden", tabName !== "onboarding");
  $("helpTabWorkers").classList.toggle("hidden", tabName !== "workers");
  $("helpTabSafety").classList.toggle("hidden", tabName !== "safety");
}

export function initModals() {
  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => closeModal(btn.dataset.close));
  });

  document.querySelectorAll(".modal-backdrop").forEach((bd) => {
    const dlg = bd.querySelector(".modal");
    if (dlg) {
      dlg.setAttribute("role", "dialog");
      dlg.setAttribute("aria-modal", "true");
    }
    bd.addEventListener("click", (e) => {
      if (e.target === bd) bd.classList.add("hidden");
    });
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      document.querySelectorAll(".modal-backdrop:not(.hidden)").forEach((bd) => bd.classList.add("hidden"));
      $("toolsMenu")?.classList.add("hidden");
      $("btnToolsMenu")?.setAttribute("aria-expanded", "false");
    }
  });

  $("btnToolsMenu").addEventListener("click", (e) => {
    e.stopPropagation();
    const menu = $("toolsMenu");
    const willOpen = menu.classList.contains("hidden");
    menu.classList.toggle("hidden", !willOpen);
    $("btnToolsMenu").setAttribute("aria-expanded", String(willOpen));
  });

  document.addEventListener("click", (e) => {
    if (!$("toolsMenuWrap")?.contains(e.target)) {
      $("toolsMenu")?.classList.add("hidden");
      $("btnToolsMenu")?.setAttribute("aria-expanded", "false");
    }
  });

  document.querySelectorAll("#toolsMenu .dropdown-item").forEach((item) => {
    item.addEventListener("click", () => {
      $("toolsMenu").classList.add("hidden");
      $("btnToolsMenu").setAttribute("aria-expanded", "false");
    });
  });

  $("projectSelect").addEventListener("change", (e) => {
    if (e.target.value) {
      $("projectInput").value = e.target.value;
      saveCurrentNodeSelection();
      loadPromptStateForProject();
      scheduleAutoPreflight();
    }
  });

  $("projectInput").addEventListener("change", () => {
    saveCurrentNodeSelection();
    loadPromptStateForProject();
    scheduleAutoPreflight();
  });

  $("btnClearEnvs")?.addEventListener("click", () => {
    state.selectedEnvIds = [];
    state.selectedEnvId = "";
    renderEnvironments();
    renderModels();
    updateHints();
    renderTemplateSelect();
    refreshPromptContext();
    scheduleAutoPreflight();
  });

  $("btnClearModels")?.addEventListener("click", () => {
    state.selectedModelIds = [];
    state.selectedModelId = "";
    renderEnvironments();
    renderModels();
    updateHints();
    refreshPromptContext();
    scheduleAutoPreflight();
  });

  $("btnClearIfaces")?.addEventListener("click", () => {
    state.selectedIfaceIds = [];
    state.selectedIfaceId = "";
    renderInterfaces();
    updateHints();
    scheduleAutoPreflight();
  });

  $("btnRefresh").addEventListener("click", () => {
    api("/api/status/refresh", { method: "POST", body: JSON.stringify({ auto_select: false }) }).catch(
      (err) => appendLog({ ts: "UI", msg: `ERROR: ${err.message}` })
    );
  });

  $("btnRemount").addEventListener("click", () => {
    api("/api/samba/remount", { method: "POST", body: "{}" }).catch((err) =>
      appendLog({ ts: "UI", msg: `ERROR: ${err.message}` })
    );
  });

  $("btnReloadConfig").addEventListener("click", async () => {
    try {
      const data = await api("/api/config/reload", { method: "POST", body: "{}" });
      state.config = data.config;
      renderAllConfig();
      renderProjects(data.projects);
    } catch (err) {
      appendLog({ ts: "UI", msg: `ERROR reloading config: ${err.message}` });
    }
  });

  $("btnRestartDaemon")?.addEventListener("click", async () => {
    try {
      appendLog({ ts: "UI", msg: "Restarting Studio Control Center daemon…" });
      const pill = $("ssePill");
      if (pill) {
        pill.textContent = "● Restarting…";
        pill.classList.remove("connected");
      }
      // Close SSE stream first so the browser doesn't hold a socket open during port handoff
      if (state.eventSource) {
        try {
          state.eventSource.close();
        } catch {}
        state.eventSource = null;
      }
      await api("/api/daemon/restart", { method: "POST", body: "{}" });
      setTimeout(async () => {
        for (let i = 0; i < 35; i++) {
          await new Promise((r) => setTimeout(r, 400));
          try {
            const res = await fetch("/api/health", { cache: "no-store" });
            if (res.ok) {
              window.location.reload();
              return;
            }
          } catch {}
        }
        appendLog({ ts: "UI", msg: "WARNING: Daemon restart timed out — reopen from your Desktop shortcut." });
      }, 650);
    } catch (err) {
      appendLog({ ts: "UI", msg: `ERROR restarting daemon: ${err.message}` });
    }
  });

  $("btnBrowse").addEventListener("click", () => {
    const cur = $("projectInput").value.trim();
    openModal("modalFolderBrowser");
    loadFolderBrowser(cur);
  });

  $("btnFbUp").addEventListener("click", () => {
    if (fbState.parent) loadFolderBrowser(fbState.parent);
  });

  $("btnFbRoot").addEventListener("click", () => {
    loadFolderBrowser(fbState.projectsRoot || "");
  });

  $("btnFbSelect").addEventListener("click", () => {
    const chosen = fbState.selectedPath || fbState.path;
    if (chosen) {
      $("projectInput").value = chosen;
      loadPromptStateForProject();
      scheduleAutoPreflight();
    }
    closeModal("modalFolderBrowser");
  });

  $("btnFbNative").addEventListener("click", async () => {
    try {
      const res = await api("/api/projects/browse", { method: "POST", body: "{}" });
      if (res.path) {
        $("projectInput").value = res.path;
        closeModal("modalFolderBrowser");
        loadPromptStateForProject();
        scheduleAutoPreflight();
      }
    } catch (err) {
      $("fbError").textContent = err.message;
      $("fbError").classList.remove("hidden");
    }
  });

  $("btnLaunch").addEventListener("click", async () => {
    if (!isSelectionComplete()) {
      appendLog({ ts: "UI", msg: `WARNING: Tick at least one option in ${getMissingSections().join(", ")} before launching.` });
      return;
    }
    const activeWorker = getSelectedWorker();
    const payload = {
      env_id: state.selectedEnvId,
      env_ids: state.selectedEnvIds,
      model_id: state.selectedModelId,
      model_ids: state.selectedModelIds,
      iface_id: state.selectedIfaceId,
      iface_ids: state.selectedIfaceIds,
      project_dir: $("projectInput").value.trim(),
    };
    try {
      if (activeWorker) {
        await api(`/api/workers/${encodeURIComponent(activeWorker.id)}/launch`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
        return;
      }
      await api("/api/session/launch", {
        method: "POST",
        body: JSON.stringify(payload),
      });
    } catch (err) {
      appendLog({ ts: "UI", msg: `ERROR: ${err.message}` });
    }
  });

  $("btnOpenWebUI").addEventListener("click", () => {
    const url = state.config?.urls?.open_webui;
    if (!url) return;
    api("/api/open-url", { method: "POST", body: JSON.stringify({ url }) }).catch((err) =>
      appendLog({ ts: "UI", msg: `ERROR: ${err.message}` })
    );
  });

  $("btnOpenImagination").addEventListener("click", () => {
    const url = state.config?.urls?.imagination || "http://127.0.0.1:7870";
    api("/api/open-url", { method: "POST", body: JSON.stringify({ url }) }).catch((err) =>
      appendLog({ ts: "UI", msg: `ERROR: ${err.message}` })
    );
  });

  $("btnStopTunnels").addEventListener("click", () => {
    const activeWorker = getSelectedWorker();
    const endpoint = activeWorker
      ? `/api/workers/${encodeURIComponent(activeWorker.id)}/stop`
      : "/api/tunnels/stop";
    api(endpoint, { method: "POST", body: "{}" }).catch((err) =>
      appendLog({ ts: "UI", msg: `ERROR: ${err.message}` })
    );
  });

  $("btnRestoreBaseline").addEventListener("click", () => {
    api("/api/baseline/restore", { method: "POST", body: "{}" }).catch((err) =>
      appendLog({ ts: "UI", msg: `ERROR: ${err.message}` })
    );
  });

  $("btnClearLog").addEventListener("click", () => {
    $("logConsole").innerHTML = "";
  });

  $("btnNewProject").addEventListener("click", () => {
    const env = (state.config?.environments || []).find((e) => e.id === state.selectedEnvId);
    const kind = env?.app_kind && ["blender", "unreal", "reaper", "davinci", "imagination"].includes(env.app_kind)
      ? env.app_kind
      : "blender";
    $("newProjApp").value = kind;
    $("newProjName").value = "";
    $("newProjError").classList.add("hidden");
    const root = state.config?.paths?.projects_root || "";
    $("newProjPreview").innerHTML = `Creates under <code>${escapeHtml(root)}\\&lt;ProjectName&gt;</code> with <code>AGENTS.md</code>, <code>SCENE_STATE.md</code>, <code>opencode.json</code>, <code>scripts/</code>, <code>checkpoints/</code>, <code>exports/</code>.`;
    openModal("modalNewProject");
    $("newProjName").focus();
  });

  $("btnCreateProjSubmit").addEventListener("click", async () => {
    const errEl = $("newProjError");
    errEl.classList.add("hidden");
    try {
      const res = await api("/api/projects", {
        method: "POST",
        body: JSON.stringify({
          name: $("newProjName").value.trim(),
          app_kind: $("newProjApp").value,
          model_id: state.selectedModelId,
        }),
      });
      renderProjects(res.projects);
      $("projectInput").value = res.project_path;
      closeModal("modalNewProject");
      loadPromptStateForProject();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  document.querySelectorAll("[data-tab]").forEach((btn) => {
    btn.addEventListener("click", () => showConfigTab(btn.dataset.tab));
  });

  $("btnEditConfig").addEventListener("click", async () => {
    try {
      state.rawConfig = await api("/api/config/raw");
      showConfigTab("cluster");
      openModal("modalConfig");
    } catch (err) {
      appendLog({ ts: "UI", msg: `ERROR loading raw config: ${err.message}` });
    }
  });

  $("btnRunDiscovery").addEventListener("click", async () => {
    const errEl = $("configError");
    const okEl = $("configSuccess");
    errEl.classList.add("hidden");
    okEl.classList.add("hidden");
    try {
      const res = await api("/api/config/discover", { method: "POST", body: JSON.stringify({ apply: false }) });
      state.rawConfig.node = res.node_config;
      showConfigTab("node");
      const appCount = Object.keys(res.report.found_apps || {}).length;
      const sshCount = (res.report.ssh_hosts || []).length;
      okEl.textContent = `Discovery complete: found ${appCount} local app(s) and ${sshCount} SSH host alias(es). Review and click Validate & Save.`;
      okEl.classList.remove("hidden");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  $("btnSaveConfig").addEventListener("click", async () => {
    const errEl = $("configError");
    const okEl = $("configSuccess");
    errEl.classList.add("hidden");
    okEl.classList.add("hidden");
    let parsed;
    try {
      parsed = JSON.parse($("configEditor").value);
    } catch (err) {
      errEl.textContent = `JSON syntax error: ${err.message}`;
      errEl.classList.remove("hidden");
      return;
    }
    const endpoint = state.activeConfigTab === "cluster" ? "/api/config/cluster" : "/api/config/node";
    try {
      const res = await api(endpoint, { method: "PUT", body: JSON.stringify(parsed) });
      if (state.activeConfigTab === "cluster") state.rawConfig.cluster = parsed;
      else state.rawConfig.node = parsed;
      state.config = res.config;
      renderAllConfig();
      if (res.projects) renderProjects(res.projects);
      okEl.textContent = `Saved ${state.activeConfigTab}_config.json successfully.`;
      okEl.classList.remove("hidden");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  $("btnBundle").addEventListener("click", () => {
    $("bundleError").classList.add("hidden");
    $("bundleReport").classList.add("hidden");
    $("importFileInput").value = "";
    openModal("modalBundle");
  });

  $("btnExportBundle").addEventListener("click", () => {
    window.location.href = "/api/bundle/export";
  });

  $("btnImportBundle").addEventListener("click", async () => {
    const errEl = $("bundleError");
    const repEl = $("bundleReport");
    errEl.classList.add("hidden");
    repEl.classList.add("hidden");

    const file = $("importFileInput").files[0];
    if (!file) {
      errEl.textContent = "Choose a portable studio .zip bundle first.";
      errEl.classList.remove("hidden");
      return;
    }
    try {
      const buf = await file.arrayBuffer();
      const applyNode = $("importApplyNode").checked ? "1" : "0";
      const res = await fetch(`/api/bundle/import?apply_discovered_node=${applyNode}`, {
        method: "POST",
        headers: { "Content-Type": "application/zip" },
        body: buf,
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      state.config = data.config;
      renderAllConfig();
      renderProjects(data.projects);
      repEl.textContent = JSON.stringify(data.result, null, 2);
      repEl.classList.remove("hidden");
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  $("btnShutdown").addEventListener("click", () => {
    $("shutdownPromptBanner").classList.add("hidden");
    $("shutdownSudoPw").value = "";
    openModal("modalShutdown");
  });

  $("btnConfirmShutdown").addEventListener("click", async () => {
    const pw = $("shutdownSudoPw").value;
    $("shutdownSudoPw").value = "";
    closeModal("modalShutdown");
    try {
      await api("/api/cluster/shutdown", {
        method: "POST",
        body: JSON.stringify({ sudo_password: pw || null }),
      });
    } catch (err) {
      appendLog({ ts: "UI", msg: `ERROR: ${err.message}` });
    }
  });

  document.querySelectorAll("[data-helptab]").forEach((b) => {
    b.addEventListener("click", () => showHelpTab(b.dataset.helptab));
  });

  $("btnHelpTop").addEventListener("click", () => {
    showHelpTab("start");
    openModal("modalHelp");
  });
}
