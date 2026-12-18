"""Phase 3: Deterministic Preflight Doctor, verified_combos.json cache,
safe deterministic auto-fixes, and gated AI-Assisted Setup prompt generation.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .adapters import find_conflicting_models
from .probes import http_status, is_tcp_open, ssh_run


def make_combo_key(env_id: str, model_id: str, iface_id: str) -> str:
    return f"{env_id}::{model_id}::{iface_id}"


class VerifiedComboStore:
    """Caches verification outcomes per (Environment x Model x Interface) combo."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()

    def _read_raw(self) -> dict[str, Any]:
        with self._lock:
            if self.path.exists():
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and isinstance(data.get("combos"), dict):
                        return data
                except (OSError, json.JSONDecodeError):
                    pass
            return {"schema_version": 1, "combos": {}}

    def _write_raw(self, data: dict[str, Any]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            text = json.dumps(data, indent=2) + "\n"
            tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                tmp.write_text(text, encoding="utf-8")
                tmp.replace(self.path)
            except OSError:
                self.path.write_text(text, encoding="utf-8")
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass

    def get_all(self) -> dict[str, Any]:
        return copy.deepcopy(self._read_raw()["combos"])

    def get(self, combo_key: str) -> dict[str, Any] | None:
        return copy.deepcopy(self._read_raw()["combos"].get(combo_key))

    def record(self, report: dict[str, Any], *, manual_note: str = "") -> dict[str, Any]:
        data = self._read_raw()
        key = report["combo_key"]
        checks = report.get("checks", [])
        failing = [c["id"] for c in checks if c["status"] == "fail"]
        warnings = [c["id"] for c in checks if c["status"] == "warn"]
        passed = sum(1 for c in checks if c["status"] == "pass")
        entry = {
            "combo_key": key,
            "env_id": report.get("env_id", ""),
            "model_id": report.get("model_id", ""),
            "iface_id": report.get("iface_id", ""),
            "status": report.get("overall_status", "unknown"),
            "verified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "summary": f"{passed}/{len(checks)} checks passed" + (f" ({len(failing)} failed, {len(warnings)} warnings)" if (failing or warnings) else ""),
            "failing_ids": failing,
            "warning_ids": warnings,
            "manual_note": manual_note,
        }
        data["combos"][key] = entry
        self._write_raw(data)
        return entry

    def mark_verified(self, env_id: str, model_id: str, iface_id: str, note: str = "Manually verified in studio") -> dict[str, Any]:
        data = self._read_raw()
        key = make_combo_key(env_id, model_id, iface_id)
        entry = {
            "combo_key": key,
            "env_id": env_id,
            "model_id": model_id,
            "iface_id": iface_id,
            "status": "pass",
            "verified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "summary": note or "Verified",
            "failing_ids": [],
            "warning_ids": [],
            "manual_note": note,
        }
        data["combos"][key] = entry
        self._write_raw(data)
        return entry


def _which_any(names: list[str], extra_paths: list[str] | None = None) -> str:
    for p in extra_paths or []:
        if p and os.path.exists(p):
            return p
    for n in names:
        hit = shutil.which(n)
        if hit:
            return hit
    home = Path.home()
    for d in (home / ".local" / "bin", home / "AppData" / "Local" / "Python" / "bin"):
        for n in names:
            cand = d / n
            if cand.exists():
                return str(cand)
    return ""


def run_preflight_checks(
    cfg: dict[str, Any],
    *,
    env_id: str,
    model_id: str,
    iface_id: str,
    project_dir: str = "",
    primary_opencode_model: str | None = None,
    tcp_check: Callable[[str, int, float], bool] = is_tcp_open,
    http_check: Callable[[str, float], int] = http_status,
    ssh_exec: Callable[[str, str, int], tuple[int, str]] = ssh_run,
    which_fn: Callable[[list[str], list[str] | None], str] = _which_any,
) -> dict[str, Any]:
    """Run deterministic preflight checks for a specific (Environment x Model x Interface) combo."""
    env = next((e for e in cfg.get("environments", []) if e["id"] == env_id), None)
    mod = next((m for m in cfg.get("models", []) if m["id"] == model_id), None)
    if not env:
        raise ValueError(f"Unknown environment: {env_id}")
    if not mod:
        raise ValueError(f"Unknown model: {model_id}")

    hosts = cfg.get("hosts", {})
    lead = hosts.get("lead") or (next(iter(hosts.values())) if hosts else {})
    worker = hosts.get("worker")
    paths = cfg.get("paths", {})
    urls = cfg.get("urls", {})
    ports_cfg = cfg.get("node", {}).get("ports", {})

    checks: list[dict[str, Any]] = []

    def add_check(
        cid: str,
        category: str,
        label: str,
        status: str,
        detail: str,
        *,
        auto_fix_id: str = "",
        remediation_hint: str = "",
    ) -> None:
        checks.append({
            "id": cid,
            "category": category,
            "label": label,
            "status": status,
            "detail": detail,
            "auto_fix_id": auto_fix_id,
            "remediation_hint": remediation_hint,
        })

    # 1. Mutual-exclusion conflict check
    env_groups = set(env.get("exclusive_groups") or [])
    mod_groups = set(mod.get("exclusive_groups") or [])
    if env_groups and (env_groups & mod_groups):
        fb_id = env.get("fallback_model_id", "")
        add_check(
            "exclusive_group_conflict",
            "conflicts",
            "GPU / Node Mutual Exclusion",
            "warn",
            f"'{env['label']}' and '{mod['label']}' both claim {', '.join(sorted(env_groups & mod_groups))}.",
            auto_fix_id="switch_compatible_model" if fb_id else "",
            remediation_hint=(
                f"Switch model to '{fb_id}' (Control Center will also auto-fallback on launch)."
                if fb_id
                else "Choose a model that runs on a non-conflicting host."
            ),
        )
    else:
        add_check(
            "exclusive_group_conflict",
            "conflicts",
            "GPU / Node Mutual Exclusion",
            "pass",
            "No resource group conflicts between selected environment and model.",
        )

    # 2. Local Desktop App Executable check
    exe = env.get("exe", "")
    if env.get("bridge_mode") not in ("imagination", "browser"):
        if exe and os.path.exists(exe):
            add_check("app_exe", "app", f"{env['label']} Executable", "pass", f"Found at {exe}")
        elif exe:
            add_check(
                "app_exe",
                "app",
                f"{env['label']} Executable",
                "fail",
                f"Configured path not found: {exe}",
                remediation_hint="Update the local path in node_config.json (Edit Config -> Auto-Discover Local Paths).",
            )
        else:
            add_check(
                "app_exe",
                "app",
                f"{env['label']} Executable",
                "warn",
                "No local executable configured in node_config.json.",
                remediation_hint="Run Auto-Discover Local Paths in Edit Config if the app is installed on this PC.",
            )

    # 3. Local CLI Toolchain (Python, uvx, opencode)
    add_check("tool_python", "tools", "Python Runtime", "pass", f"Running Python {sys.version.split()[0]}")

    needs_uvx = iface_id == "open_webui" and env.get("bridge_mode") == "mcpo"
    if needs_uvx or env.get("bridge_mode") == "mcpo":
        uvx_hit = which_fn(["uvx.exe", "uvx"], None)
        if uvx_hit:
            add_check("tool_uvx", "tools", "uv / uvx Toolchain", "pass", f"Found at {uvx_hit}")
        else:
            add_check(
                "tool_uvx",
                "tools",
                "uv / uvx Toolchain",
                "fail" if needs_uvx else "warn",
                "uvx not found on PATH (needed for MCPO Open WebUI bridges).",
                remediation_hint="Install uv (https://docs.astral.sh/uv/) and ensure ~/.local/bin is on PATH.",
            )

    if iface_id in ("opencode_web", "opencode_tui"):
        oc_hit = which_fn(["opencode.cmd", "opencode", "opencode.exe"], None)
        if oc_hit:
            add_check("tool_opencode", "tools", "OpenCode CLI", "pass", f"Found at {oc_hit}")
        else:
            add_check(
                "tool_opencode",
                "tools",
                "OpenCode CLI",
                "fail",
                "opencode / opencode.cmd not found on PATH.",
                remediation_hint="Install OpenCode and ensure its bin directory is on PATH.",
            )

    # 4. App-Specific MCP Binary / Endpoint checks
    app_kind = env.get("app_kind", "")
    if app_kind == "blender":
        hit = which_fn(["blender-mcp.exe", "blender-mcp"], [paths.get("blender_mcp_exe", "")])
        if hit:
            add_check(
                "mcp_binary",
                "mcp",
                "Blender MCP Server Binary",
                "pass",
                f"Found at {hit} (remember: enable BlenderMCP on :9876 in Blender's N sidebar).",
            )
        else:
            add_check(
                "mcp_binary",
                "mcp",
                "Blender MCP Server Binary",
                "fail",
                "blender-mcp binary not found locally.",
                remediation_hint='Install official Blender Lab blender-mcp (`uv tool install --force "git+https://projects.blender.org/lab/blender_mcp.git@2cea8d5#subdirectory=mcp"`) or set paths.blender_mcp_exe in node_config.json.',
            )
    elif app_kind == "reaper":
        hit = which_fn(["reaper-mcp-server.exe", "reaper-mcp-server"], [paths.get("reaper_mcp_exe", "")])
        if hit:
            add_check("mcp_binary", "mcp", "REAPER MCP Server Binary", "pass", f"Found at {hit}")
        else:
            add_check(
                "mcp_binary",
                "mcp",
                "REAPER MCP Server Binary",
                "fail",
                "reaper-mcp-server binary not found locally.",
                remediation_hint="Install reaper-mcp-server or update paths.reaper_mcp_exe in node_config.json.",
            )
    elif app_kind == "davinci":
        hit = which_fn(["unofficial-davinci-mcp.exe", "unofficial-davinci-mcp"], [paths.get("davinci_mcp_exe", "")])
        if hit:
            add_check(
                "mcp_binary",
                "mcp",
                "DaVinci Resolve MCP Binary",
                "pass",
                f"Found at {hit} (Free Edition uses FCPXML/EDL/LUT interchange; Studio enables live scripting API).",
            )
        else:
            add_check(
                "mcp_binary",
                "mcp",
                "DaVinci Resolve MCP Binary",
                "fail",
                "unofficial-davinci-mcp binary not found locally.",
                remediation_hint="Install unofficial-davinci-mcp or set paths.davinci_mcp_exe in node_config.json.",
            )
    elif app_kind == "unreal":
        ue_port = int(env.get("local_port", 8000) or 8000)
        ue_open = tcp_check("127.0.0.1", ue_port, 0.5)
        if ue_open:
            add_check(
                "unreal_mcp_live",
                "mcp",
                f"Unreal 5.8 Built-in MCP (:{ue_port})",
                "pass",
                f"Listening on http://127.0.0.1:{ue_port}/mcp (verify trimmed toolset per Unreal_5.8_MCP_Toolset_Trimming.md).",
            )
        else:
            add_check(
                "unreal_mcp_live",
                "mcp",
                f"Unreal 5.8 Built-in MCP (:{ue_port})",
                "warn",
                f"Port :{ue_port} is not listening yet (normal before launching UnrealEditor.exe).",
                remediation_hint="Launch Unreal 5.8 and ensure Auto Start MCP Server is enabled in Editor Preferences.",
            )

    # 5. Remote SSH + Docker + GPU checks (only for hosts involved in this combo)
    needs_lead_ssh = bool(lead.get("ssh_alias")) and (
        mod.get("host_id") == "lead"
        or mod.get("backend") in ("llama_swap", "vllm_docker", "dual_composite")
        or iface_id == "open_webui"
        or env.get("bridge_mode") == "imagination"
    )
    needs_worker_ssh = bool(worker and worker.get("ssh_alias")) and (
        mod.get("host_id") == "worker"
        or "worker_gpu" in (mod.get("exclusive_groups") or [])
        or env.get("bridge_mode") == "imagination"
    )

    lead_ssh_ok = False
    if needs_lead_ssh:
        alias = lead["ssh_alias"]
        rc, out = ssh_exec(
            alias,
            "echo SSH_OK; docker info >/dev/null 2>&1 && echo DOCKER_OK || echo DOCKER_ERR; "
            "nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -n 1 || true",
            5,
        )
        if rc == 0 and "SSH_OK" in out:
            lead_ssh_ok = True
            gpu_line = [ln.strip() for ln in out.splitlines() if ln.strip() and not ln.startswith(("SSH_", "DOCKER_"))]
            gpu_str = gpu_line[0] if gpu_line else "GPU check skipped"
            if "DOCKER_OK" in out:
                add_check("ssh_lead", "ssh", f"SSH + Docker ({lead.get('label', alias)})", "pass", f"Passwordless SSH & Docker OK ({gpu_str})")
            else:
                add_check(
                    "ssh_lead",
                    "ssh",
                    f"SSH + Docker ({lead.get('label', alias)})",
                    "fail",
                    "SSH connected, but `docker info` failed.",
                    remediation_hint=f"Check Docker daemon status and user group permissions on {alias}.",
                )
        else:
            add_check(
                "ssh_lead",
                "ssh",
                f"SSH + Docker ({lead.get('label', alias)})",
                "fail",
                f"Passwordless SSH failed for {alias}: {out or 'unreachable'}",
                remediation_hint=f"Verify {alias} is powered on and ~/.ssh/config key auth works (`ssh -o BatchMode=yes {alias} true`).",
            )

    if needs_worker_ssh and worker:
        alias = worker["ssh_alias"]
        rc, out = ssh_exec(
            alias,
            "echo SSH_OK; docker info >/dev/null 2>&1 && echo DOCKER_OK || echo DOCKER_ERR; "
            "nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -n 1 || true",
            5,
        )
        if rc == 0 and "SSH_OK" in out:
            gpu_line = [ln.strip() for ln in out.splitlines() if ln.strip() and not ln.startswith(("SSH_", "DOCKER_"))]
            gpu_str = gpu_line[0] if gpu_line else "GPU check skipped"
            if "DOCKER_OK" in out:
                add_check("ssh_worker", "ssh", f"SSH + Docker ({worker.get('label', alias)})", "pass", f"Passwordless SSH & Docker OK ({gpu_str})")
            else:
                add_check(
                    "ssh_worker",
                    "ssh",
                    f"SSH + Docker ({worker.get('label', alias)})",
                    "fail",
                    "SSH connected, but `docker info` failed.",
                    remediation_hint=f"Check Docker daemon status on {alias}.",
                )
        else:
            add_check(
                "ssh_worker",
                "ssh",
                f"SSH + Docker ({worker.get('label', alias)})",
                "fail",
                f"Passwordless SSH failed for {alias}: {out or 'unreachable'}",
                remediation_hint=f"Verify {alias} is powered on and reachable via BatchMode SSH.",
            )

    # 6. Local Port & Stale Tunnel checks
    glm_port = 8010
    if mod.get("id") != "glm53_tp2" and mod.get("backend") != "noop" and tcp_check("127.0.0.1", glm_port, 0.3):
        add_check(
            "stale_glm_tunnel",
            "ports",
            f"Stale GLM Tunnel (:{glm_port})",
            "warn",
            f"Local :{glm_port} tunnel is still open even though '{mod['label']}' is selected.",
            auto_fix_id="close_stale_glm_tunnel",
            remediation_hint="Close the stale :8010 tunnel so clients do not route to a stopped GLM container.",
        )

    if iface_id == "opencode_web":
        oc_port = int(ports_cfg.get("opencode_web_port", 4096) or 4096)
        oc_up = tcp_check("127.0.0.1", oc_port, 0.3)
        add_check(
            "port_opencode_web",
            "ports",
            f"OpenCode Web Port (:{oc_port})",
            "pass",
            f"OpenCode Web is already listening on :{oc_port}." if oc_up else f"Port :{oc_port} is free and ready for OpenCode Web.",
        )

    if iface_id == "open_webui" and env.get("bridge_mode") == "mcpo":
        lport = int(env.get("local_port", 0) or 0)
        if lport:
            up = tcp_check("127.0.0.1", lport, 0.3)
            add_check(
                f"port_mcpo_{lport}",
                "ports",
                f"Local MCPO Bridge (:{lport})",
                "pass" if up else "warn",
                f"MCPO bridge for {env['label']} is listening on 127.0.0.1:{lport}."
                if up
                else f"MCPO bridge on :{lport} is not running yet.",
                auto_fix_id="" if up else "start_mcpo_bridges",
                remediation_hint="" if up else "Click Auto-Fix or Launch Studio Session to start MCPO + reverse tunnel.",
            )

    # 7. docker0 UFW Rules & Open WebUI Checks on Lead Host
    if iface_id == "open_webui" or (mod.get("tunnel_remote_port") and iface_id == "open_webui"):
        owui_url = urls.get("open_webui", "")
        if owui_url:
            ow_code = http_check(owui_url, 2.5)
            if ow_code in (200, 302):
                add_check("owui_reachable", "firewall", "Open WebUI Reachability", "pass", f"Reachable at {owui_url} (HTTP {ow_code})")
            else:
                add_check(
                    "owui_reachable",
                    "firewall",
                    "Open WebUI Reachability",
                    "fail",
                    f"Open WebUI did not respond cleanly at {owui_url} (HTTP {ow_code}).",
                    remediation_hint="Verify Open WebUI container is running on your lead compute host.",
                )

    required_ufw_ports: list[tuple[int, str]] = []
    if iface_id == "open_webui":
        rport = int(env.get("effective_remote_port", env.get("remote_port", 0)) or 0)
        if rport and env.get("bridge_mode") in ("mcpo", "streamable_http"):
            required_ufw_ports.append((rport, f"{env['label']} MCPO/MCP bridge"))
        t_rport = int(mod.get("tunnel_remote_port", 0) or 0)
        if t_rport:
            required_ufw_ports.append((t_rport, f"{mod['label']} endpoint"))

    if required_ufw_ports and lead_ssh_ok:
        alias = lead["ssh_alias"]
        # Read-only UFW rule inspection (never mutates UFW)
        ufw_cmd = (
            "if sudo -n ufw status 2>/dev/null; then "
            "  echo UFW_SOURCE:SUDO; "
            "elif [ -r /etc/ufw/user.rules ]; then "
            "  cat /etc/ufw/user.rules; echo UFW_SOURCE:FILE; "
            "else "
            "  echo UFW_SOURCE:NEEDS_SUDO; "
            "fi"
        )
        _, ufw_out = ssh_exec(alias, ufw_cmd, 5)
        ufw_inactive = "Status: inactive" in ufw_out
        ufw_unreadable = "UFW_SOURCE:NEEDS_SUDO" in ufw_out

        for port_num, purpose in required_ufw_ports:
            cid = f"ufw_docker0_{port_num}"
            cmd_hint = f"sudo ufw allow in on docker0 from 172.17.0.0/16 to 172.17.0.1 port {port_num} proto tcp"
            if ufw_inactive:
                add_check(cid, "firewall", f"Lead docker0 UFW (:{port_num})", "pass", f"UFW is inactive on {alias}; :{port_num} allowed.")
            elif ufw_unreadable:
                add_check(
                    cid,
                    "firewall",
                    f"Lead docker0 UFW (:{port_num})",
                    "warn",
                    f"Could not inspect UFW rules without sudo on {alias} for {purpose} (:{port_num}).",
                    remediation_hint=f"Verify on {alias} (`sudo ufw status`) and if missing run: `{cmd_hint}`",
                )
            else:
                # Match either ufw status line or iptables user.rules line mentioning port & docker0
                has_rule = (
                    (f"{port_num}/tcp" in ufw_out and "docker0" in ufw_out)
                    or (f"--dport {port_num}" in ufw_out and "docker0" in ufw_out)
                    or (f" {port_num} " in ufw_out and "docker0" in ufw_out)
                )
                if has_rule:
                    add_check(cid, "firewall", f"Lead docker0 UFW (:{port_num})", "pass", f"docker0 rule for :{port_num} ({purpose}) is present.")
                else:
                    add_check(
                        cid,
                        "firewall",
                        f"Lead docker0 UFW (:{port_num})",
                        "fail",
                        f"Missing docker0 UFW rule on {alias} for :{port_num} ({purpose}) — Open WebUI container cannot reach 172.17.0.1:{port_num}.",
                        remediation_hint=f"Run on {alias} (after backing up `/etc/ufw/user.rules`): `{cmd_hint}`",
                    )

        # Open WebUI tool server / preset binding check (read-only sqlite inspection if accessible)
        if env.get("bridge_mode") in ("mcpo", "streamable_http") and env.get("effective_remote_port"):
            rport = int(env.get("effective_remote_port", env.get("remote_port", 0)) or 0)
            preset_hint = mod.get("openwebui_preset_suffix", "")
            ow_check_cmd = (
                "docker exec open-webui python3 -c \""
                "import sqlite3, json; "
                "c=sqlite3.connect('/app/backend/data/webui.db'); "
                "rows=c.execute('SELECT data FROM config').fetchall(); "
                "txt=' '.join(str(r[0]) for r in rows); "
                f"print('TOOL_PORT_OK' if ':{rport}' in txt else 'TOOL_PORT_MISSING'); "
                "mrows=c.execute('SELECT id, name FROM model').fetchall(); "
                "mtxt=' '.join(f'{a} {b}' for a,b in mrows).lower(); "
                f"print('PRESET_OK' if ('{env['app_kind'].lower()}' in mtxt and '{preset_hint.split('/')[0].strip().lower()}' in mtxt) else 'PRESET_MISSING')"
                "\" 2>/dev/null || echo OWUI_DB_SKIP"
            )
            _, db_out = ssh_exec(alias, ow_check_cmd, 6)
            if "TOOL_PORT_OK" in db_out:
                add_check(
                    "owui_tool_binding",
                    "firewall",
                    f"Open WebUI Tool Server (:{rport})",
                    "pass",
                    f"Open WebUI config references tool server port :{rport}.",
                )
            elif "TOOL_PORT_MISSING" in db_out:
                add_check(
                    "owui_tool_binding",
                    "firewall",
                    f"Open WebUI Tool Server (:{rport})",
                    "fail",
                    f"Open WebUI does not have a tool server configured for http://172.17.0.1:{rport}.",
                    remediation_hint=f"Add OpenAPI tool server `http://172.17.0.1:{rport}` in Open WebUI Admin Settings -> External Tools, and bind it to a `{mod.get('openwebui_preset_suffix', '')}` preset for {env['label']}.",
                )
            else:
                add_check(
                    "owui_tool_binding",
                    "firewall",
                    f"Open WebUI Tool Server (:{rport})",
                    "warn",
                    f"Could not inspect Open WebUI DB directly; verify `http://172.17.0.1:{rport}` is registered in Open WebUI External Tools.",
                )

    # 8. Project Folder & OpenCode Scaffolding check
    if iface_id in ("opencode_web", "opencode_tui"):
        if not project_dir.strip():
            add_check(
                "project_scaffold",
                "project",
                "Project Folder & OpenCode Harness",
                "fail",
                "No Project Folder selected.",
                remediation_hint="Select an existing project folder or click '+ New Project' first.",
            )
        else:
            pdir = Path(project_dir.strip())
            if not pdir.exists():
                add_check(
                    "project_scaffold",
                    "project",
                    "Project Folder & OpenCode Harness",
                    "warn",
                    f"Project folder does not exist yet: {pdir}",
                    auto_fix_id="scaffold_project",
                    remediation_hint="Click Safe Auto-Fix to create & scaffold AGENTS.md, SCENE_STATE.md, and opencode.json.",
                )
            else:
                oc_path = pdir / "opencode.json"
                expected_model = (
                    primary_opencode_model
                    if primary_opencode_model is not None
                    else mod.get("opencode_model", "")
                )
                expected_mcp = env.get("app_kind", "") if env.get("opencode_profile") else ""
                issues: list[str] = []
                if not (pdir / "AGENTS.md").exists():
                    issues.append("missing AGENTS.md")
                if not (pdir / "SCENE_STATE.md").exists():
                    issues.append("missing SCENE_STATE.md")
                if not oc_path.exists():
                    issues.append("missing opencode.json")
                else:
                    try:
                        oc_data = json.loads(oc_path.read_text(encoding="utf-8"))
                        if expected_model and oc_data.get("model") != expected_model:
                            issues.append(f"opencode.json model is '{oc_data.get('model')}' (expected '{expected_model}')")
                        servers = oc_data.get("mcp", {}).get("servers", {})
                        if expected_mcp and expected_mcp in servers and servers[expected_mcp].get("disabled", False):
                            issues.append(f"MCP server '{expected_mcp}' is disabled in opencode.json")
                    except Exception:
                        issues.append("opencode.json is unreadable")

                if issues:
                    add_check(
                        "project_scaffold",
                        "project",
                        "Project Folder & OpenCode Harness",
                        "warn",
                        f"Needs sync: {', '.join(issues)}.",
                        auto_fix_id="scaffold_project",
                        remediation_hint="Click Safe Auto-Fix to sync opencode.json & missing harness files cleanly.",
                    )
                else:
                    add_check(
                        "project_scaffold",
                        "project",
                        "Project Folder & OpenCode Harness",
                        "pass",
                        f"AGENTS.md, SCENE_STATE.md, and opencode.json match {env['label']} + {expected_model or 'current model'}.",
                    )

    # Compute overall status
    statuses = [c["status"] for c in checks]
    if "fail" in statuses:
        overall = "fail"
    elif "warn" in statuses:
        overall = "warn"
    else:
        overall = "pass"

    safe_fixes = [
        {"fix_id": c["auto_fix_id"], "check_id": c["id"], "label": c["label"]}
        for c in checks
        if c.get("auto_fix_id") and c["status"] in ("warn", "fail")
    ]

    return {
        "combo_key": make_combo_key(env_id, model_id, iface_id),
        "env_id": env_id,
        "env_label": env["label"],
        "model_id": model_id,
        "model_label": mod["label"],
        "iface_id": iface_id,
        "project_dir": project_dir,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "overall_status": overall,
        "checks": checks,
        "safe_auto_fixes": safe_fixes,
    }


def evaluate_multi_app_guardrails(cfg: dict[str, Any], env_ids: list[str]) -> dict[str, Any]:
    """Evaluate multi-app selection guardrails: same-app/port conflicts, MCP tool budget, and local VRAM contention."""
    all_envs = {e["id"]: e for e in cfg.get("environments", [])}
    selected = [all_envs[eid] for eid in env_ids if eid in all_envs]
    errors: list[str] = []
    warnings: list[str] = []

    seen_kinds: dict[str, str] = {}
    seen_ports: dict[int, str] = {}
    mcp_apps: list[dict[str, Any]] = []
    heavy_local_gpu_apps: list[dict[str, Any]] = []

    for env in selected:
        kind = (env.get("app_kind") or "").lower()
        if kind and kind != "browser":
            if kind in seen_kinds:
                errors.append(f"'{env['label']}' conflicts with '{seen_kinds[kind]}' (same app kind '{kind}').")
            else:
                seen_kinds[kind] = env["label"]
        lport = int(env.get("local_port", 0) or 0)
        if lport:
            if lport in seen_ports:
                errors.append(f"'{env['label']}' and '{seen_ports[lport]}' collide on local port :{lport}.")
            else:
                seen_ports[lport] = env["label"]
        if env.get("opencode_profile"):
            mcp_apps.append(env)
        if env.get("category") in ("3d", "video") and env.get("bridge_mode") not in ("imagination", "browser"):
            heavy_local_gpu_apps.append(env)

    if len(mcp_apps) > 2:
        warnings.append(
            f"MCP Tool Budget: {len(mcp_apps)} MCP apps selected ({', '.join(e['label'] for e in mcp_apps)}). "
            "Loading 3+ MCP servers increases context usage and can reduce tool accuracy on local 27B-35B models."
        )
    if any(e.get("app_kind") == "unreal" for e in mcp_apps) and len(mcp_apps) > 1:
        warnings.append(
            "Unreal 5.8 paired with companion MCP: keep Unreal's toolset trimmed (Unreal_5.8_MCP_Toolset_Trimming.md) to avoid tool-schema bloat."
        )
    if len(heavy_local_gpu_apps) >= 2:
        vram = cfg.get("node", {}).get("hardware", {}).get("vram_gb", 32)
        warnings.append(
            f"Local GPU VRAM Note: running {' + '.join(e['label'] for e in heavy_local_gpu_apps)} simultaneously shares your local {vram} GB VRAM."
        )

    status = "fail" if errors else ("warn" if warnings else "pass")
    return {
        "status": status,
        "selected_count": len(selected),
        "mcp_count": len(mcp_apps),
        "errors": errors,
        "warnings": warnings,
    }


def evaluate_selection_guardrails(
    cfg: dict[str, Any],
    env_ids: list[str],
    model_ids: list[str],
    iface_ids: list[str],
) -> dict[str, Any]:
    """Evaluate cross-section compatibility guardrails across Sections 1 (envs), 2 (models), and 3 (interfaces)."""
    env_guard = evaluate_multi_app_guardrails(cfg, env_ids)
    errors: list[str] = list(env_guard["errors"])
    warnings: list[str] = list(env_guard["warnings"])

    all_envs = {e["id"]: e for e in cfg.get("environments", [])}
    all_models = {m["id"]: m for m in cfg.get("models", [])}
    all_ifaces = {i["id"]: i for i in cfg.get("interfaces", [])}

    selected_envs = [all_envs[eid] for eid in env_ids if eid in all_envs]
    selected_models = [all_models[mid] for mid in model_ids if mid in all_models]
    selected_ifaces = [all_ifaces[iid] for iid in iface_ids if iid in all_ifaces]

    # Section 2: Model mutual exclusion (noop vs active models; overlapping GPU groups)
    if len(selected_models) > 1:
        noops = [m for m in selected_models if m.get("backend") == "noop"]
        if noops:
            errors.append(f"'{noops[0]['label']}' cannot be combined with other models.")

    claimed_model_groups: dict[str, str] = {}
    for mod in selected_models:
        for grp in mod.get("exclusive_groups") or []:
            if grp in claimed_model_groups:
                errors.append(
                    f"'{mod['label']}' conflicts with '{claimed_model_groups[grp]}' (both require '{grp}')."
                )
            else:
                claimed_model_groups[grp] = mod["label"]

    # Cross-section Section 1 <-> Section 2: Environment GPU groups vs Model GPU groups
    for env in selected_envs:
        env_groups = set(env.get("exclusive_groups") or [])
        if env.get("bridge_mode") == "imagination" and not env_groups:
            env_groups.add("worker_gpu")
        for grp in sorted(env_groups):
            if grp in claimed_model_groups:
                errors.append(
                    f"'{env['label']}' conflicts with '{claimed_model_groups[grp]}' (both claim '{grp}')."
                )

    # Section 3: Interface mutual exclusion (exclusive interfaces like app_only)
    if len(selected_ifaces) > 1:
        excl = [i for i in selected_ifaces if i.get("exclusive") or i.get("id") == "app_only"]
        if excl:
            errors.append(f"'{excl[0]['label']}' cannot be combined with other AI interfaces.")

    status = "fail" if errors else ("warn" if warnings else "pass")
    return {
        "status": status,
        "errors": errors,
        "warnings": warnings,
        "env_guard": env_guard,
    }


def build_ai_remediation_prompt(report: dict[str, Any], cfg: dict[str, Any]) -> str:
    """Generate a tightly scoped, safety-guarded AI Assistant diagnostic & setup prompt."""
    today = time.strftime("%Y-%m-%d")
    failing = [c for c in report.get("checks", []) if c["status"] == "fail"]
    warnings = [c for c in report.get("checks", []) if c["status"] == "warn"]
    node = cfg.get("node", {})
    hw = node.get("hardware", {})
    hosts = cfg.get("hosts", {})
    assistant = cfg.get("assistant") or {}

    lines: list[str] = [
        f"# Studio Control Center — Guided Setup / Fix Request ({report.get('env_label')} × {report.get('model_label')} × {report.get('iface_id')})",
        "",
        "## Target Combination & Hardware Context",
        f"- **Combo Key:** `{report.get('combo_key')}`",
        f"- **Environment:** {report.get('env_label')} (`{report.get('env_id')}`)",
        f"- **AI Model:** {report.get('model_label')} (`{report.get('model_id')}`)",
        f"- **Interface:** `{report.get('iface_id')}`",
        f"- **Local Node:** {node.get('label', node.get('node_id', 'local'))} ({node.get('os', '')}; GPU: {hw.get('gpu', 'unknown')}, VRAM: {hw.get('vram_gb', '?')} GB)",
    ]
    if assistant.get("provider"):
        lines.append(
            f"- **Control Center Assistant:** `{assistant.get('provider')}` "
            f"(Studio model: `{assistant.get('studio_model_id', '')}`, offline fallback: `{assistant.get('fallback_when_offline', 'antigravity')}`)"
        )
    if report.get("project_dir"):
        lines.append(f"- **Project Folder:** `{report['project_dir']}`")
    for hid, h in hosts.items():
        if h.get("ssh_alias"):
            lines.append(f"- **Compute Host `{hid}`:** {h.get('label', hid)} (`ssh {h['ssh_alias']}`, IP `{h.get('ip', '')}`)")

    lines.append("")
    lines.append("## Failing Preflight Checks")
    if failing:
        for c in failing:
            lines.append(f"- **[FAIL] {c['label']} (`{c['id']}`):** {c['detail']}")
            if c.get("remediation_hint"):
                lines.append(f"  - *Suggested direction:* {c['remediation_hint']}")
    else:
        lines.append("- None (only warnings listed below).")

    if warnings:
        lines.append("")
        lines.append("## Preflight Warnings")
        for c in warnings:
            lines.append(f"- **[WARN] {c['label']} (`{c['id']}`):** {c['detail']}")
            if c.get("remediation_hint"):
                lines.append(f"  - *Suggested direction:* {c['remediation_hint']}")

    lines.extend([
        "",
        "## Mandatory Safety Guardrails",
        "1. **Ask for explicit human confirmation** before mutating `ufw` firewall rules, Open WebUI's `webui.db`, or `llama-swap/config.yaml`.",
        f"2. **Create a mandatory `.bak-{today}` backup** immediately before modifying any of those files (e.g. `cp -a ~/llama-swap/config.yaml ~/llama-swap/config.yaml.bak-{today}`, `sudo cp -a /etc/ufw/user.rules /etc/ufw/user.rules.bak-{today}`, or copying `webui.db` to `webui.db.bak-{today}`).",
        "3. **Never write or print raw API keys, tokens, or passwords** into config files, scripts, or logs.",
        "4. After applying the approved fixes, verify each failing check deterministically so Studio Control Center's Preflight Doctor reports **PASS** for this combo.",
        "",
        "## Requested Action",
        "Inspect the failing/warning checks above, propose the minimal exact commands or config edits needed to wire up this combination cleanly, confirm before mutating any protected system file, and verify end-to-end readiness.",
    ])
    return "\n".join(lines) + "\n"
