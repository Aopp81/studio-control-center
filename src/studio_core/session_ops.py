"""Session launching, multi-app/model/interface resolution, project scaffolding, and labeled browser tabs."""

from __future__ import annotations

import base64
import json
import os
import shlex
import shutil
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from .adapters import find_conflicting_models, get_adapter
from .preflight import evaluate_selection_guardrails
from .probes import is_process_running, is_tcp_open
from .process_ops import DETACHED_GUI_FLAGS, NEW_CONSOLE_FLAGS, _gui_startupinfo

PROFILE_MAP = {
    "blender": "opencode.blender.json",
    "unreal": "opencode.unreal.json",
    "reaper": "opencode.reaper.json",
    "imagination": "opencode.imagination.json",
    "davinci": "opencode.davinci.json",
}


class SessionOpsMixin:
    """Project provisioning, multi-select session launching, and labeled browser tab URL builders."""

    def list_projects(self) -> dict[str, Any]:
        cfg = self.store.effective()
        root_str = cfg.get("paths", {}).get("projects_root", "")
        root_dir = Path(root_str) if root_str else Path.home()
        candidates: list[str] = []
        root_exists = root_dir.exists()
        if root_exists:
            try:
                for p in sorted(root_dir.iterdir()):
                    if not p.is_dir() or p.name.startswith("_"):
                        continue
                    candidates.append(str(p))
                    for sub in sorted(p.iterdir()):
                        if sub.is_dir() and (sub / "opencode.json").exists():
                            candidates.append(str(sub))
                        elif sub.is_dir():
                            for sub2 in sorted(sub.iterdir()):
                                if sub2.is_dir() and (sub2 / "opencode.json").exists():
                                    candidates.append(str(sub2))
            except OSError:
                pass
        preferred = next((c for c in candidates if c.lower().endswith("\\test") or c.lower().endswith("/test")), candidates[0] if candidates else "")
        return {
            "projects_root": str(root_dir),
            "root_exists": root_exists,
            "projects": candidates,
            "default_project": preferred,
        }

    def provision_project(
        self,
        proj_dir: Path,
        profile_name: str,
        model_id: str,
        project_name: str,
        *,
        extra_profiles: list[str] | None = None,
    ) -> None:
        cfg = self.store.effective()
        template_dir = Path(cfg.get("paths", {}).get("template_dir", ""))
        proj_dir.mkdir(parents=True, exist_ok=True)
        for sub in ("scripts", "checkpoints", "exports"):
            (proj_dir / sub).mkdir(exist_ok=True)

        if template_dir.exists():
            agents_dst = proj_dir / "AGENTS.md"
            if not agents_dst.exists() and (template_dir / "AGENTS.md").exists():
                # Use copyfile (not copy2) to avoid WinError 50 on Windows -> Samba shares
                shutil.copyfile(template_dir / "AGENTS.md", agents_dst)

            state_dst = proj_dir / "SCENE_STATE.md"
            if not state_dst.exists() and (template_dir / "SCENE_STATE.template.md").exists():
                txt = (template_dir / "SCENE_STATE.template.md").read_text(encoding="utf-8")
                txt = txt.replace("<Project / Asset Name>", project_name).replace("<project>", project_name)
                state_dst.write_text(txt, encoding="utf-8")

            profile_list = [p for p in [profile_name, *(extra_profiles or [])] if p and (template_dir / p).exists()]
            if profile_list:
                base_cfg = json.loads((template_dir / profile_list[0]).read_text(encoding="utf-8"))
                if len(profile_list) > 1:
                    merged_servers = dict(base_cfg.get("mcp", {}).get("servers", {}))
                    enabled_keys = {
                        k for k, v in merged_servers.items() if isinstance(v, dict) and not v.get("disabled", False)
                    }
                    for extra_p in profile_list[1:]:
                        extra_cfg = json.loads((template_dir / extra_p).read_text(encoding="utf-8"))
                        for k, v in extra_cfg.get("mcp", {}).get("servers", {}).items():
                            if not isinstance(v, dict):
                                continue
                            if k not in merged_servers:
                                merged_servers[k] = dict(v)
                            if not v.get("disabled", False):
                                enabled_keys.add(k)
                    for k, v in merged_servers.items():
                        if isinstance(v, dict):
                            v["disabled"] = k not in enabled_keys
                    base_cfg.setdefault("mcp", {})["servers"] = merged_servers
                if model_id:
                    base_cfg["model"] = model_id
                (proj_dir / "opencode.json").write_text(json.dumps(base_cfg, indent=2) + "\n", encoding="utf-8")

    def create_project(self, name: str, app_kind: str, model_id: str = "") -> dict[str, Any]:
        clean = name.strip()
        if not clean or clean in (".", ".."):
            raise ValueError("Project name cannot be empty or '.' / '..'.")
        if any(ch in '<>:"/\\|?*' for ch in clean):
            raise ValueError("Project name contains invalid filesystem characters.")
        cfg = self.store.effective()
        projects_root = Path(cfg.get("paths", {}).get("projects_root", ""))
        if not projects_root.exists():
            raise ValueError(f"Projects root does not exist or is disconnected: {projects_root}")
        proj_dir = projects_root / clean
        profile = PROFILE_MAP.get(app_kind, "opencode.blender.json")

        opencode_model = ""
        if model_id:
            mod = next((m for m in cfg.get("models", []) if m["id"] == model_id), None)
            if mod:
                opencode_model = mod.get("opencode_model", "")

        self.provision_project(proj_dir, profile, opencode_model, clean)
        self.log(f"Created project at {proj_dir} ({app_kind} profile).")
        return {"project_path": str(proj_dir), "app_kind": app_kind, "profile": profile}

    def _resolve_selected_envs(self, cfg: dict[str, Any], env_id: str, env_ids: list[str] | None = None) -> list[dict[str, Any]]:
        all_envs = {e["id"]: e for e in cfg.get("environments", [])}
        raw_ids = [str(x).strip() for x in (env_ids or []) if str(x).strip()]
        if not raw_ids and env_id:
            raw_ids = [env_id]
        ordered: list[dict[str, Any]] = []
        seen: set[str] = set()
        for eid in raw_ids:
            if eid in seen:
                continue
            if eid not in all_envs:
                raise ValueError(f"Unknown environment: {eid}")
            seen.add(eid)
            ordered.append(all_envs[eid])
        return ordered

    def _resolve_selected_models(
        self,
        cfg: dict[str, Any],
        model_id: str,
        model_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        all_models = {m["id"]: m for m in cfg.get("models", [])}
        raw_ids = [str(x).strip() for x in (model_ids or []) if str(x).strip()]
        if not raw_ids and model_id:
            raw_ids = [model_id]
        ordered: list[dict[str, Any]] = []
        seen: set[str] = set()
        for mid in raw_ids:
            if mid in seen:
                continue
            if mid not in all_models:
                raise ValueError(f"Unknown model: {mid}")
            seen.add(mid)
            ordered.append(all_models[mid])
        return ordered

    def _resolve_selected_ifaces(
        self,
        cfg: dict[str, Any],
        iface_id: str,
        iface_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        all_ifaces = {i["id"]: i for i in cfg.get("interfaces", [])}
        raw_ids = [str(x).strip() for x in (iface_ids or []) if str(x).strip()]
        if not raw_ids and iface_id:
            raw_ids = [iface_id]
        ordered: list[dict[str, Any]] = []
        seen: set[str] = set()
        for iid in raw_ids:
            if iid in seen:
                continue
            if iid not in all_ifaces:
                raise ValueError(f"Unknown interface: {iid}")
            seen.add(iid)
            ordered.append(all_ifaces[iid])
        return ordered

    def launch_session(
        self,
        env_id: str,
        model_id: str,
        iface_id: str,
        project_dir: str,
        *,
        env_ids: list[str] | None = None,
        model_ids: list[str] | None = None,
        iface_ids: list[str] | None = None,
        open_browser: bool = True,
        skip_model_switch: bool = False,
        skip_model_ids: list[str] | None = None,
        skip_env_start_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        cfg = self.store.effective()
        try:
            selected_envs = self._resolve_selected_envs(cfg, env_id, env_ids)
            selected_models = self._resolve_selected_models(cfg, model_id, model_ids)
            selected_ifaces = self._resolve_selected_ifaces(cfg, iface_id, iface_ids)
        except ValueError as exc:
            return {"started": False, "error": str(exc)}
        if not selected_envs:
            return {"started": False, "error": "Select at least one environment (Section 1) to launch."}
        if not selected_models:
            return {"started": False, "error": "Select at least one AI model / backend (Section 2) to launch."}
        if not selected_ifaces:
            return {"started": False, "error": "Select at least one AI interface (Section 3) to launch."}

        guard = evaluate_selection_guardrails(
            cfg,
            [e["id"] for e in selected_envs],
            [m["id"] for m in selected_models],
            [i["id"] for i in selected_ifaces],
        )
        if guard["errors"]:
            return {"started": False, "error": "; ".join(guard["errors"])}

        skip_mod_set = {str(x).strip() for x in (skip_model_ids or []) if str(x).strip()}
        skip_env_set = {str(x).strip() for x in (skip_env_start_ids or []) if str(x).strip()}

        with self._lock:
            if self._busy:
                return {"started": False, "error": "Another operation is currently in progress."}
            self._busy = True
            launch_start_seq = self._log_seq
        self._emit("busy", {"busy": True})

        def _ensure_model_tunnel_only(m_obj: dict[str, Any]) -> None:
            lport = int(m_obj.get("tunnel_local_port", 0) or 0)
            rport = int(m_obj.get("tunnel_remote_port", 0) or 0)
            if lport and rport and not is_tcp_open("127.0.0.1", lport, 0.4):
                host = self.get_host(m_obj.get("host_id", "lead"))
                h_ssh = host.get("ssh_alias", "")
                if h_ssh:
                    ssh_bin = "ssh.exe" if os.name == "nt" else "ssh"
                    self.spawn_detached(
                        f"{m_obj['label']} Tunnel (:{lport})",
                        [
                            ssh_bin, "-N", "-L", f"127.0.0.1:{lport}:127.0.0.1:{rport}",
                            "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30",
                            "-o", "ServerAliveCountMax=3", "-o", "ExitOnForwardFailure=yes",
                            "--",
                            h_ssh,
                        ],
                    )
                    time.sleep(1.0)

        def _set_active_session(sess: dict[str, Any] | None) -> None:
            with self._lock:
                self._active_session = sess
            self._emit("session_updated", {"active_session": sess})

        def worker() -> None:
            try:
                lead = self.get_host("lead")
                worker_host = self.get_host("worker")
                lead_ssh = lead.get("ssh_alias", "")
                worker_ssh = worker_host.get("ssh_alias", "")
                urls = cfg.get("urls", {})
                opened_session_urls: list[dict[str, str]] = []
                launch_errors: list[str] = []

                primary_mod = selected_models[0]
                iface_id_list = [i["id"] for i in selected_ifaces]
                if len(selected_envs) > 1:
                    self.log(f"Launching multi-app session: {' + '.join(e['label'] for e in selected_envs)}")
                if len(selected_models) > 1:
                    self.log(f"Launching multi-model session: {' + '.join(m['label'] for m in selected_models)}")
                if len(selected_ifaces) > 1:
                    self.log(f"Launching multi-interface session: {' + '.join(i['label'] for i in selected_ifaces)}")
                for w_msg in guard.get("warnings", []):
                    self.log(f"Note: {w_msg}")

                # 1. Collect combined environment GPU groups (only for envs we are actually starting)
                imag_env = next((e for e in selected_envs if e.get("bridge_mode") == "imagination"), None)
                combined_env_groups: set[str] = set()
                for e_obj in selected_envs:
                    if e_obj["id"] in skip_env_set:
                        continue
                    combined_env_groups.update(e_obj.get("exclusive_groups") or [])
                if imag_env and imag_env["id"] not in skip_env_set and not combined_env_groups:
                    combined_env_groups.add("worker_gpu")

                # 2. Prepare all selected AI models (unless sharing already-live models)
                selected_mod_id_set = {m["id"] for m in selected_models}
                models_to_prepare = (
                    []
                    if skip_model_switch
                    else [m for m in selected_models if m["id"] not in skip_mod_set]
                )
                models_shared = [
                    m for m in selected_models
                    if m.get("backend") != "noop" and m not in models_to_prepare
                ]
                if models_shared:
                    self.log(
                        f"Sharing active compute model(s) without switching: "
                        f"{', '.join(m['label'] for m in models_shared)}"
                    )
                    for m_obj in models_shared:
                        _ensure_model_tunnel_only(m_obj)

                if combined_env_groups and not skip_model_switch:
                    for conf in find_conflicting_models(
                        list(combined_env_groups),
                        cfg["models"],
                        exclude_ids=selected_mod_id_set,
                    ):
                        if conf.get("backend") == "vllm_docker":
                            get_adapter("vllm_docker").stop_if_running(self, conf)

                for m_obj in models_to_prepare:
                    if m_obj.get("backend") == "noop":
                        continue
                    adapter = get_adapter(m_obj.get("backend", "noop"))
                    if not adapter._stop_conflicting_workloads(self, m_obj, exclude_ids=selected_mod_id_set):
                        return

                for m_obj in models_to_prepare:
                    adapter = get_adapter(m_obj.get("backend", "noop"))
                    if not adapter.ensure_ready(self, m_obj, skip_conflict_stop=True):
                        return

                # 3. Launch every selected environment
                opened_any_browser = False
                local_node_tag = self._short_node_tag(
                    cfg.get("node", {}).get("label") or cfg.get("node", {}).get("node_id") or "Primary"
                )
                tab_model_label = self._short_models_label(selected_models)
                tab_app_label = self._short_envs_label(selected_envs)
                for env in selected_envs:
                    bmode = env.get("bridge_mode", "")
                    if bmode == "imagination":
                        imag_already_live = env["id"] in skip_env_set
                        if not imag_already_live:
                            cx7_proxy = lead.get("cx7_proxy_script", "")
                            if lead_ssh and cx7_proxy:
                                self.log("Ensuring lead host interconnect LLM proxy (:8081) is running...")
                                self.ssh_run(
                                    lead_ssh,
                                    "ss -tln 2>/dev/null | grep -q ':8081 ' || "
                                    f"(mkdir -p ~/.local/state/llama-swap-cx7-proxy && "
                                    f"setsid -f python3 {cx7_proxy} >> ~/.local/state/llama-swap-cx7-proxy/proxy.log 2>&1 </dev/null)",
                                )

                            self.log(f"Starting {env['label']} on remote compute host...")
                            start_script = env.get("start_script", "")
                            if not start_script:
                                self.log(f"ERROR: No start_script configured for {env['label']}.")
                                return
                            rc, out_im = self.ssh_run(worker_ssh, start_script, timeout=30)
                            if rc != 0:
                                self.log(f"ERROR starting {env['label']}: {out_im}")
                                return
                        else:
                            self.log(f"Sharing already-running {env['label']} on remote compute host.")

                        lport = int(env.get("local_port", 7870) or 7870)
                        rport = int(env.get("remote_port", 7870) or 7870)
                        imag_url = urls.get("imagination", f"http://127.0.0.1:{lport}")
                        if open_browser:
                            if not is_tcp_open("127.0.0.1", lport, 0.4):
                                ssh_bin = "ssh.exe" if os.name == "nt" else "ssh"
                                self.spawn_detached(
                                    f"Imagination Studio Tunnel (:{lport})",
                                    [
                                        ssh_bin, "-N", "-L", f"127.0.0.1:{lport}:127.0.0.1:{rport}",
                                        "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30",
                                        "-o", "ServerAliveCountMax=3", "-o", "ExitOnForwardFailure=yes",
                                        "--",
                                        worker_ssh,
                                    ],
                                )
                                time.sleep(1.5)

                            if self.http_status(imag_url, timeout=2.0) in (200, 302):
                                self.log(f"{env['label']} is READY on {imag_url}.")
                            else:
                                self.log(f"Imagination Studio starting; polling :{lport} in background...")
                                self.poll_health_bg("Imagination Studio", imag_url, 180, interval=5, ok_codes=(200, 302))
                            self._open_browser_url(imag_url)
                            self.log(f"Opened Imagination Studio -> {imag_url}")
                            opened_session_urls.append({"label": "Imagination (:7870)", "url": imag_url})
                            opened_any_browser = True
                        else:
                            self.log(f"Imagination Studio ready -> {imag_url} (remote headless launch; browser opens on Master).")

                    elif bmode == "browser":
                        url = urls.get(env.get("url_key", "openhands"), urls.get("openhands", ""))
                        if url and url.startswith(("http://", "https://")):
                            if open_browser:
                                if opened_any_browser:
                                    time.sleep(0.8)
                                open_url = self._build_labeled_tab_url(
                                    url,
                                    node_tag=local_node_tag,
                                    model_label=tab_model_label,
                                    app_label=env["label"],
                                    iface_label="Web",
                                )
                                self._open_browser_url(open_url)
                                self.log(f"Opened {env['label']} -> {url}")
                                opened_session_urls.append({"label": env["label"], "url": open_url})
                                opened_any_browser = True
                            else:
                                self.log(f"{env['label']} ready -> {url} (remote headless launch; browser opens on Master).")

                    else:
                        exe = env.get("exe", "")
                        proc_name = env.get("process_name", "")
                        if exe:
                            if not os.path.exists(exe):
                                msg_nf = f"App executable not found at {exe}"
                                self.log(f"ERROR: {msg_nf}")
                                launch_errors.append(msg_nf)
                            elif proc_name and is_process_running(proc_name):
                                self.log(f"{env['label']} is already running.")
                            else:
                                self.log(f"Launching {env['label']}...")
                                if os.name == "nt":
                                    subprocess.Popen(
                                        [exe],
                                        stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL,
                                        creationflags=DETACHED_GUI_FLAGS,
                                        startupinfo=_gui_startupinfo(),
                                    )
                                else:
                                    subprocess.Popen(
                                        [exe],
                                        stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL,
                                        start_new_session=True,
                                    )
                                if env.get("hint"):
                                    self.log(f"TIP: {env['hint']}")

                # 4. Interface launch (supports 1 or more compatible interfaces!)
                profiles = [e.get("opencode_profile", "") for e in selected_envs if e.get("opencode_profile")]
                primary_profile = profiles[0] if profiles else ""
                extra_profiles = profiles[1:] if len(profiles) > 1 else []

                wants_opencode = any(iid in ("opencode_web", "opencode_tui") for iid in iface_id_list)
                proj_path: Path | None = None
                if wants_opencode:
                    if not project_dir.strip():
                        self.log("ERROR: Select or create a Project Folder first.")
                        return
                    proj_path = Path(project_dir.strip())
                    self.provision_project(
                        proj_path,
                        primary_profile,
                        primary_mod.get("opencode_model", ""),
                        proj_path.name,
                        extra_profiles=extra_profiles,
                    )
                    if extra_profiles:
                        self.log(f"Synced merged multi-app OpenCode MCP config ({len(profiles)} apps) in {proj_path}")
                    else:
                        self.log(f"Synced OpenCode project config in {proj_path}")

                for iid in iface_id_list:
                    if iid == "opencode_web" and proj_path is not None:
                        if opened_any_browser and open_browser:
                            time.sleep(0.8)
                        port = int(cfg.get("node", {}).get("ports", {}).get("opencode_web_port", 4096) or 4096)
                        oc_ready = self.tcp_open("127.0.0.1", port, timeout=0.3)
                        if not oc_ready:
                            oc_env = self._build_opencode_env()
                            oc_args = (
                                ["cmd.exe", "/c", "opencode.cmd", "serve", "--hostname", "127.0.0.1", "--port", str(port)]
                                if os.name == "nt"
                                else ["opencode", "serve", "--hostname", "127.0.0.1", "--port", str(port)]
                            )
                            oc_ready, oc_err = self._start_and_verify_opencode_serve(
                                f"OpenCode Web ({proj_path.name})",
                                oc_args,
                                port=port,
                                cwd=str(proj_path),
                                env=oc_env,
                            )
                            if not oc_ready:
                                err_txt = f"OpenCode Web (`opencode serve`) failed to bind 127.0.0.1:{port}: {oc_err}"
                                self.log(f"ERROR: {err_txt}")
                                launch_errors.append(err_txt)
                                continue
                        else:
                            self.log(f"Reusing running OpenCode Web server on :{port}.")
                        slug = base64.urlsafe_b64encode(str(proj_path).encode("utf-8")).decode("ascii").rstrip("=")
                        url = f"http://127.0.0.1:{port}/{slug}/"
                        if open_browser:
                            open_url = self._build_labeled_tab_url(
                                url,
                                node_tag=local_node_tag,
                                model_label=tab_model_label,
                                app_label=tab_app_label,
                                iface_label="OpenCode",
                            )
                            self._open_browser_url(open_url)
                            self.log(f"Opened OpenCode Web UI -> {url}")
                            opened_session_urls.append({"label": f"OpenCode (:{port})", "url": open_url})
                            opened_any_browser = True
                        else:
                            self.log(f"OpenCode Web server ready on :{port} -> {url} (remote headless launch; browser opens on Master).")

                    elif iid == "opencode_tui" and proj_path is not None:
                        oc_env = self._build_opencode_env()
                        model_flag = f"-m {primary_mod['opencode_model']}" if primary_mod.get("opencode_model") else ""
                        self.log(f"Opening OpenCode Terminal in {proj_path}...")
                        if os.name == "nt":
                            subprocess.Popen(
                                ["powershell.exe", "-NoExit", "-Command", f"Set-Location '{proj_path}'; opencode.cmd {model_flag}".strip()],
                                env=oc_env,
                                creationflags=NEW_CONSOLE_FLAGS,
                                startupinfo=_gui_startupinfo(),
                            )
                        else:
                            subprocess.Popen(
                                ["sh", "-c", f"cd {shlex.quote(str(proj_path))} && opencode {model_flag}"],
                                env=oc_env,
                                start_new_session=True,
                            )

                    elif iid == "open_webui":
                        if opened_any_browser and open_browser:
                            time.sleep(0.8)
                        if not self.agent_mode:
                            master_id = cfg.get("node", {}).get("node_id", "local")
                            lease = self.port_arbitrator.get_lease(cfg)
                            if lease.get("primary_owner_node_id") != master_id:
                                self.acquire_bridge_lease(master_id)
                        needs_local_mcpo = any(e.get("bridge_mode") in ("mcpo", "streamable_http") for e in selected_envs)
                        if needs_local_mcpo:
                            self._ensure_owui_bridges()
                        elif imag_env:
                            self.log(f"Open WebUI connects directly to {imag_env['label']} remote MCP — no local mcpo tunnel needed.")
                        else:
                            self.log("No local mcpo tunnel needed for browser environment(s).")
                        owui_url = urls.get("open_webui", "")
                        if owui_url and owui_url.startswith(("http://", "https://")):
                            if open_browser:
                                open_url = self._build_labeled_tab_url(
                                    owui_url,
                                    node_tag=local_node_tag,
                                    model_label=tab_model_label,
                                    app_label=tab_app_label,
                                    iface_label="Open WebUI",
                                )
                                self._open_browser_url(open_url)
                                self.log(f"Opened Open WebUI -> {owui_url}")
                                opened_session_urls.append({"label": "Open WebUI", "url": open_url})
                                opened_any_browser = True
                            else:
                                self.log(f"Open WebUI bridges ready (remote headless launch; browser opens on Master -> {owui_url}).")
                        presets = [m["openwebui_preset_suffix"] for m in selected_models if m.get("openwebui_preset_suffix")]
                        if presets:
                            app_names = " + ".join(e["label"] for e in selected_envs)
                            self.log(f"Select preset in Open WebUI (e.g. matching {' / '.join(presets)} for {app_names}).")

                    else:
                        self.log("App(s) + AI model ready (no AI UI opened).")

                _set_active_session({
                    "env_ids": [e["id"] for e in selected_envs],
                    "env_labels": [e["label"] for e in selected_envs],
                    "model_ids": [m["id"] for m in selected_models],
                    "model_labels": [self._short_models_label([m]) or m["label"] for m in selected_models],
                    "iface_ids": [i["id"] for i in selected_ifaces],
                    "iface_labels": [i["label"].split("(")[0].strip() for i in selected_ifaces],
                    "project_dir": project_dir.strip(),
                    "started_at": time.strftime("%H:%M:%S"),
                    "urls": opened_session_urls,
                    "errors": launch_errors,
                })
            except Exception as exc:
                self.log(f"ERROR during launch: {exc}")
            finally:
                self._set_busy(False)
                self.refresh_status()

        threading.Thread(target=worker, daemon=True).start()
        return {
            "started": True,
            "log_seq": launch_start_seq,
            "env_ids": [e["id"] for e in selected_envs],
            "model_ids": [m["id"] for m in selected_models],
            "iface_ids": [i["id"] for i in selected_ifaces],
        }

    @staticmethod
    def _short_node_tag(raw_label: str) -> str:
        text = str(raw_label or "").strip()
        if not text:
            return "Primary"
        head = text.split("(")[0].strip()
        for tok in head.split():
            up = tok.upper()
            if len(up) <= 6 and up[:2] == "PC" and up[2:].isdigit():
                return up
        return head[:16] or "Studio"

    @staticmethod
    def _short_models_label(models: list[dict[str, Any]]) -> str:
        names: list[str] = []
        for m in models:
            if not m:
                continue
            if m.get("backend") == "noop":
                names.append("Active Model")
            else:
                short = str(m.get("label") or m.get("id") or "").split("(")[0].strip()
                # Compact common suffixes like "FP8", "NVFP4" for cleaner tab titles
                short = short.replace(" FP8", "").replace(" NVFP4", "").replace("-A3B", "").strip()
                if short:
                    names.append(short)
        return " + ".join(names)

    @staticmethod
    def _short_envs_label(envs: list[dict[str, Any]]) -> str:
        return " + ".join(str(e.get("label") or e.get("id") or "").strip() for e in envs if e)

    def _build_labeled_tab_url(
        self,
        target_url: str,
        *,
        node_tag: str,
        model_label: str = "",
        app_label: str = "",
        iface_label: str = "",
    ) -> str:
        """Wrap frameable studio web UIs in Master's /tab.html so browser tabs show '<Node> - <Model> - <App>'."""
        if not target_url or self.agent_mode or not self.daemon_port:
            return target_url
        params: dict[str, str] = {"url": target_url, "node": node_tag or "Primary"}
        if model_label:
            params["model"] = model_label
        if app_label:
            params["app"] = app_label
        if iface_label:
            params["iface"] = iface_label
        return f"http://127.0.0.1:{self.daemon_port}/tab.html?{urllib.parse.urlencode(params)}"
