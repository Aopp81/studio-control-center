"""OS-independent local and remote status probes for Studio Control Center v2."""

from __future__ import annotations

import os
import shlex
import socket
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any, Callable

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def is_tcp_open(host: str, port: int, timeout: float = 0.6) -> bool:
    if not host or not port:
        return False
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_status(url: str, timeout: float = 2.0) -> int:
    if not url:
        return 0
    try:
        req = urllib.request.Request(url, method="GET")
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200))
    except urllib.error.HTTPError as e:
        return int(e.code)
    except Exception:
        return 0


def is_process_running(exe_name: str) -> bool:
    if not exe_name:
        return False
    try:
        if os.name == "nt":
            out = subprocess.check_output(
                ["tasklist", "/FI", f"IMAGENAME eq {exe_name}", "/NH"],
                text=True,
                creationflags=NO_WINDOW,
            )
            return exe_name.lower() in out.lower()
        res = subprocess.run(
            ["pgrep", "-fi", exe_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return res.returncode == 0
    except Exception:
        return False


def find_free_port(preferred: int = 8765) -> int:
    if preferred and not is_tcp_open("127.0.0.1", preferred, timeout=0.2):
        return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def ssh_run(host: str, cmd: str, timeout: int = 10) -> tuple[int, str]:
    if not host or host.startswith("-"):
        return 1, "Missing or invalid SSH host alias"
    try:
        res = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}", "--", host, cmd],
            text=True,
            capture_output=True,
            creationflags=NO_WINDOW,
            timeout=max(timeout + 15, 25),
        )
        return res.returncode, (res.stdout + "\n" + res.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, f"SSH command timed out on {host}"
    except OSError as exc:
        return 1, str(exc)


def probe_studio_status(
    cfg: dict[str, Any],
    *,
    tcp_check: Callable[[str, int, float], bool] = is_tcp_open,
    http_check: Callable[[str, float], int] = http_status,
    ssh_exec: Callable[[str, str, int], tuple[int, str]] = ssh_run,
) -> dict[str, Any]:
    """Probe live storage, local tunnels/bridges, and remote compute hosts."""
    hosts = cfg.get("hosts", {})
    lead = hosts.get("lead") or (next(iter(hosts.values())) if hosts else {})
    worker = hosts.get("worker")
    paths = cfg.get("paths", {})
    ports_cfg = cfg.get("node", {}).get("ports", {})

    lead_ssh = lead.get("ssh_alias", "")
    lead_ip = lead.get("ip", "")
    samba_port = int(lead.get("samba_port", 445) or 0)
    z_root = paths.get("projects_root", "")
    samba_drive = paths.get("samba_drive", "")

    # 1. Shared storage / projects root probe (live TCP + path exists avoids stale SMB cache)
    if samba_drive and lead_ip and samba_port:
        z_ok = tcp_check(lead_ip, samba_port, 0.6) and bool(z_root) and os.path.exists(z_root)
        z_label = f"{samba_drive} Share: {'MOUNTED' if z_ok else 'DISCONNECTED'}"
    else:
        z_ok = bool(z_root) and os.path.exists(z_root)
        z_label = f"Projects Root: {'READY' if z_ok else 'MISSING'}"

    items: dict[str, dict[str, str]] = {
        "zdrive": {
            "label": z_label,
            "state": "ok" if z_ok else "err",
        }
    }

    # 2. Identify multi-host / clustered models (spanning >1 exclusive GPU group)
    cluster_models = [
        m
        for m in cfg.get("models", [])
        if len(m.get("exclusive_groups") or []) > 1 and m.get("backend") != "noop"
    ]

    def _short_model_name(mod: dict[str, Any]) -> str:
        raw = str(mod.get("label") or mod.get("id") or "Cluster Model")
        return raw.split("(")[0].strip() or str(mod.get("id", "Cluster Model"))

    def _container_of(mod: dict[str, Any]) -> str:
        return str((mod.get("adapter_config") or {}).get("container_name") or "").strip()

    # Probe local tunnels for clustered models
    cluster_local_probes: dict[str, tuple[int, bool, int]] = {}
    for cm in cluster_models:
        lport = int(cm.get("tunnel_local_port", 0) or 0)
        hurl = str(cm.get("health_url") or "") or (f"http://127.0.0.1:{lport}/health" if lport else "")
        tun_open = tcp_check("127.0.0.1", lport, 0.5) if lport else False
        code = http_check(hurl, 2.0) if (tun_open and hurl) else 0
        cluster_local_probes[cm["id"]] = (lport, tun_open, code)

    # 3. Local bridges & OpenCode Web probe (derived dynamically from configured environments)
    oc_port = int(ports_cfg.get("opencode_web_port", 4096) or 4096)
    probe_ports: list[tuple[str, int]] = []
    seen_probe_ports: set[int] = set()
    for env_item in cfg.get("environments", []):
        if not env_item.get("enabled", True):
            continue
        bmode = str(env_item.get("bridge_mode", "") or "")
        lport = int(env_item.get("local_port", 0) or 0)
        if bmode in ("mcpo", "streamable_http") and lport > 0 and lport not in seen_probe_ports:
            seen_probe_ports.add(lport)
            if bmode == "streamable_http":
                ak = str(env_item.get("app_kind", "") or env_item.get("id", "HTTP")).upper()[:6]
                tag = f"{ak}:{lport}"
            else:
                tag = str(lport)
            probe_ports.append((tag, lport))
    if oc_port > 0 and oc_port not in seen_probe_ports:
        probe_ports.append((f"OC:{oc_port}", oc_port))
    active_b = [tag for tag, p in probe_ports if tcp_check("127.0.0.1", p, 0.4)]
    items["bridges"] = {
        "label": f"Local: {', '.join(active_b) if active_b else 'none'}",
        "state": "ok" if active_b else "muted",
    }

    # 4. Generic host probing helpers (model- and host-agnostic)
    all_models = [m for m in cfg.get("models", []) if m.get("backend") != "noop"]
    all_envs = list(cfg.get("environments", []))

    def _short_host_tag(host_id: str, host_obj: dict[str, Any]) -> str:
        return str(host_obj.get("short_label") or host_obj.get("label") or host_id).strip()

    def _find_running_cluster_model(probe_out: str) -> dict[str, Any] | None:
        for cm in cluster_models:
            cname = _container_of(cm)
            if cname and f"CTR:{cname}" in probe_out:
                return cm
        return None

    def _is_cluster_remote_ready(cm: dict[str, Any], probe_out: str) -> bool:
        rport = int(cm.get("tunnel_remote_port", 0) or cm.get("tunnel_local_port", 0) or 0)
        if rport and f"CL_HTTP:{rport}:200" in probe_out:
            return True
        if rport == 8010 and "GLM_HTTP:200" in probe_out:
            return True
        return False

    def _build_ssh_probe_cmd(
        host_id: str,
        host_obj: dict[str, Any],
        host_models: list[dict[str, Any]],
        host_envs: list[dict[str, Any]],
        *,
        include_cluster_ports: bool = False,
    ) -> str:
        parts = ["docker ps --format 'CTR:{{.Names}}';"]
        if include_cluster_ports:
            remote_cluster_ports = sorted({
                int(cm.get("tunnel_remote_port", 0) or cm.get("tunnel_local_port", 0) or 0)
                for cm in cluster_models
                if int(cm.get("tunnel_remote_port", 0) or cm.get("tunnel_local_port", 0) or 0) > 0
            })
            for rp in remote_cluster_ports:
                parts.append(
                    f"curl -s -o /dev/null -w 'CL_HTTP:{rp}:%{{http_code}}\\n' --max-time 2 http://127.0.0.1:{rp}/health;"
                )

        has_ls = bool(host_obj.get("llama_swap_config")) or any(
            m.get("backend") == "llama_swap" for m in host_models
        )
        if has_ls:
            ls_cfg = str(host_obj.get("llama_swap_config") or "~/llama-swap/config.yaml").strip()
            ls_port = int(host_obj.get("llama_swap_port", 8080) or 8080)
            parts.append(
                f"KEY=$(awk '/^  - \"/{{gsub(/\"/,\"\",$2); print $2; exit}}' {ls_cfg} 2>/dev/null || true); "
                f"HDR=(); [ -n \"$KEY\" ] && HDR=(-H \"Authorization: Bearer $KEY\"); "
                f"curl -s --max-time 2 \"${{HDR[@]}}\" http://127.0.0.1:{ls_port}/running "
                "| python3 -c \"import sys,json; "
                "d=json.load(sys.stdin); "
                "[print(f'LS:{r.get(\\\"model\\\",\\\"\\\")}:{r.get(\\\"state\\\",\\\"\\\")}') for r in d.get('running',[])]\" "
                "2>/dev/null || true;"
            )

        for env_item in host_envs:
            eid = str(env_item.get("id", ""))
            proc_pat = str(env_item.get("probe_process") or "").strip()
            if proc_pat:
                parts.append(
                    f"pgrep -f {shlex.quote(proc_pat)} >/dev/null && echo ENV_PROC:{shlex.quote(eid)} || true;"
                )
            probe_url = str(env_item.get("probe_url") or "").strip()
            if not probe_url:
                rport = int(env_item.get("remote_port", 0) or env_item.get("local_port", 0) or 0)
                if rport > 0:
                    probe_url = f"http://127.0.0.1:{rport}/"
            if probe_url:
                parts.append(
                    f"curl -s -o /dev/null -w 'ENV_HTTP:{eid}:%{{http_code}}\\n' --max-time 2 {shlex.quote(probe_url)} || true;"
                )

        for mod in host_models:
            if mod.get("backend") == "llama_swap":
                continue
            mid = str(mod.get("id", ""))
            hurl = str(mod.get("health_url") or "").strip()
            if hurl:
                parts.append(
                    f"curl -s -o /dev/null -w 'MOD_HTTP:{mid}:%{{http_code}}\\n' --max-time 2 {shlex.quote(hurl)} || true;"
                )
        return " ".join(parts)

    active_cluster_model: dict[str, Any] | None = None
    active_cluster_remote_ready = False
    live_group_owners: dict[str, dict[str, Any]] = {}
    detected_ids: list[str] = []
    detected_env_ids: list[str] = []

    def _register_owner(groups: list[str], owner_obj: dict[str, Any]) -> None:
        for grp in groups:
            if grp:
                live_group_owners[grp] = dict(owner_obj)

    def _probe_host_slot(
        slot_key: str,
        host_id: str,
        host_obj: dict[str, Any] | None,
        *,
        include_cluster_ports: bool = False,
        lead_raw_out: str = "",
    ) -> tuple[str, str]:
        nonlocal active_cluster_model, active_cluster_remote_ready
        if not host_obj:
            items[slot_key] = {"label": f"{slot_key.title()}: not configured", "state": "muted"}
            return "unknown", ""

        host_tag = _short_host_tag(host_id, host_obj)
        host_ssh = str(host_obj.get("ssh_alias", "") or "").strip()
        host_models = [
            m
            for m in all_models
            if m.get("host_id") == host_id and len(m.get("exclusive_groups") or []) <= 1
        ]
        host_envs = [
            e
            for e in all_envs
            if e.get("host_id") == host_id
            and str(e.get("bridge_mode", "") or "") not in ("", "mcpo", "streamable_http", "browser")
        ]

        if not host_ssh:
            # Local-only host (e.g. Ollama, llama.cpp, or local OpenAI-compatible runtime)
            for mod in host_models:
                backend = str(mod.get("backend", "") or "")
                ac = mod.get("adapter_config") or {}
                hurl = str(mod.get("health_url") or "").strip()
                if not hurl and backend == "ollama":
                    base = str(ac.get("base_url") or "http://127.0.0.1:11434").rstrip("/")
                    hurl = f"{base}/api/tags"
                if hurl and http_check(hurl, 1.5) == 200:
                    mid = mod["id"]
                    short = _short_model_name(mod)
                    state_val = "ollama" if backend == "ollama" else mid
                    lbl = f"{host_tag}: Ollama READY" if backend == "ollama" else f"{host_tag}: {short} (READY)"
                    items[slot_key] = {"label": lbl, "state": "ok"}
                    detected_ids.append(mid)
                    _register_owner(
                        list(mod.get("exclusive_groups") or [f"{host_id}_gpu"]),
                        {"id": mid, "kind": "model", "label": short, "live": True, "ready": True, "host_id": host_id},
                    )
                    return state_val, ""
            if slot_key == "lead":
                ollama_ok = http_check("http://127.0.0.1:11434/api/tags", 1.5) == 200
                items[slot_key] = {
                    "label": f"{host_tag}: {'Ollama READY' if ollama_ok else 'idle'}",
                    "state": "ok" if ollama_ok else "warn",
                }
                if ollama_ok:
                    ollama_mod = next((m for m in all_models if m.get("backend") == "ollama"), None)
                    if ollama_mod:
                        detected_ids.append(ollama_mod["id"])
                        _register_owner(
                            list(ollama_mod.get("exclusive_groups") or [f"{host_id}_gpu"]),
                            {
                                "id": ollama_mod["id"],
                                "kind": "model",
                                "label": _short_model_name(ollama_mod),
                                "live": True,
                                "ready": True,
                                "host_id": host_id,
                            },
                        )
                return ("ollama" if ollama_ok else "idle"), ""
            items[slot_key] = {"label": f"{host_tag}: idle", "state": "muted"}
            return "idle", ""

        cmd = _build_ssh_probe_cmd(
            host_id,
            host_obj,
            host_models,
            host_envs,
            include_cluster_ports=include_cluster_ports,
        )
        rc, out = ssh_exec(host_ssh, cmd, 4)
        markers = ("CTR:", "GLM_HTTP:", "CL_HTTP:", "ENV_HTTP:", "MOD_HTTP:", "IMAG_HTTP:", "LS:")
        if rc != 0 and (not out or not any(m in out for m in markers)):
            items[slot_key] = {"label": f"{host_tag}: unreachable", "state": "err"}
            return "unknown", out

        # 1. Check multi-host clustered model first
        cl_mod = _find_running_cluster_model(out)
        if cl_mod is not None:
            if active_cluster_model is None:
                active_cluster_model = cl_mod
                active_cluster_remote_ready = _is_cluster_remote_ready(cl_mod, out or lead_raw_out)
            elif include_cluster_ports:
                active_cluster_remote_ready = _is_cluster_remote_ready(cl_mod, out)
            else:
                active_cluster_remote_ready = active_cluster_remote_ready or _is_cluster_remote_ready(cl_mod, lead_raw_out)
            short = _short_model_name(cl_mod)
            items[slot_key] = {
                "label": f"{host_tag}: {short} (READY)" if active_cluster_remote_ready else f"{host_tag}: {short} (loading...)",
                "state": "ok" if active_cluster_remote_ready else "warn",
            }
            _register_owner(
                list(cl_mod.get("exclusive_groups") or []),
                {
                    "id": cl_mod["id"],
                    "kind": "model",
                    "label": short,
                    "live": True,
                    "ready": active_cluster_remote_ready,
                    "host_id": host_id,
                },
            )
            return "cluster", out

        # 2. Check remote environments hosted on this node (e.g. Imagination Studio / ComfyUI)
        for env_item in host_envs:
            eid = str(env_item.get("id", ""))
            elabel = str(env_item.get("label") or eid)
            is_imag_mode = env_item.get("bridge_mode") == "imagination"
            http_ready = (
                f"ENV_HTTP:{eid}:200" in out
                or f"ENV_HTTP:{eid}:302" in out
                or (is_imag_mode and ("IMAG_HTTP:200" in out or "IMAG_HTTP:302" in out))
            )
            proc_starting = f"ENV_PROC:{eid}" in out or (is_imag_mode and "IMAG_PROC" in out)
            if http_ready or proc_starting:
                items[slot_key] = {
                    "label": f"{host_tag}: {elabel} (READY)" if http_ready else f"{host_tag}: {elabel} (starting...)",
                    "state": "ok" if http_ready else "warn",
                }
                detected_env_ids.append(eid)
                egroups = list(env_item.get("exclusive_groups") or ([f"{host_id}_gpu"] if is_imag_mode else []))
                _register_owner(
                    egroups,
                    {
                        "id": eid,
                        "kind": "env",
                        "label": elabel,
                        "live": True,
                        "ready": http_ready,
                        "host_id": host_id,
                    },
                )
                return ("imagination" if is_imag_mode else eid), out

        # 3. Check single-host models configured on this node
        non_ls_models = [m for m in host_models if m.get("backend") != "llama_swap"]
        for mod in host_models:
            mid = str(mod.get("id", ""))
            short = _short_model_name(mod)
            ac = mod.get("adapter_config") or {}
            cname = str(ac.get("container_name") or "").strip()
            if mod.get("backend") == "llama_swap":
                ls_name = str(ac.get("llama_swap_model") or mid).strip()
                if f"LS:{ls_name}:" in out or (cname and f"CTR:{cname}" in out):
                    ready = f"LS:{ls_name}:ready" in out
                    items[slot_key] = {
                        "label": f"{host_tag}: {short} (READY)" if ready else f"{host_tag}: {short} (loading...)",
                        "state": "ok" if ready else "warn",
                    }
                    detected_ids.append(mid)
                    _register_owner(
                        list(mod.get("exclusive_groups") or [f"{host_id}_gpu"]),
                        {"id": mid, "kind": "model", "label": short, "live": True, "ready": ready, "host_id": host_id},
                    )
                    return mid, out
            else:
                http_ok = f"MOD_HTTP:{mid}:200" in out or (
                    len(non_ls_models) == 1 and "INK_HTTP:200" in out
                )
                ctr_up = bool(cname and f"CTR:{cname}" in out)
                if ctr_up or http_ok:
                    items[slot_key] = {
                        "label": f"{host_tag}: {short} (READY)" if http_ok else f"{host_tag}: {short} (loading...)",
                        "state": "ok" if http_ok else "warn",
                    }
                    detected_ids.append(mid)
                    _register_owner(
                        list(mod.get("exclusive_groups") or [f"{host_id}_gpu"]),
                        {"id": mid, "kind": "model", "label": short, "live": True, "ready": http_ok, "host_id": host_id},
                    )
                    return mid, out

        has_ls = any(m.get("backend") == "llama_swap" for m in host_models)
        items[slot_key] = {
            "label": f"{host_tag}: llama-swap idle" if has_ls else f"{host_tag}: idle",
            "state": "warn",
        }
        return "idle", out

    lead_host_id = str(lead.get("id") or ("lead" if "lead" in hosts else next(iter(hosts.keys()), "lead")))
    lead_state, lead_out = _probe_host_slot(
        "lead",
        lead_host_id,
        lead if hosts else None,
        include_cluster_ports=True,
    )

    worker_host_id = str((worker or {}).get("id") or "worker")
    worker_state, _ = _probe_host_slot(
        "worker",
        worker_host_id,
        worker,
        include_cluster_ports=False,
        lead_raw_out=lead_out,
    )

    # 6. Generalized multi-host Cluster notifier (model-agnostic)
    if active_cluster_model is not None:
        short = _short_model_name(active_cluster_model)
        lport, tun_open, local_code = cluster_local_probes.get(active_cluster_model["id"], (0, False, 0))
        if lport:
            if local_code == 200:
                items["cluster"] = {"label": f"Cluster: {short} (:{lport} READY)", "state": "ok"}
            elif active_cluster_remote_ready and not tun_open:
                items["cluster"] = {"label": f"Cluster: {short} (no :{lport} tunnel)", "state": "warn"}
            else:
                items["cluster"] = {"label": f"Cluster: {short} (:{lport} loading...)", "state": "warn"}
        else:
            if active_cluster_remote_ready or local_code == 200:
                items["cluster"] = {"label": f"Cluster: {short} (READY)", "state": "ok"}
            else:
                items["cluster"] = {"label": f"Cluster: {short} (loading...)", "state": "warn"}
    else:
        # Check whether any clustered model tunnel is open locally (ready or stale)
        live_tun_cm = next(
            (cm for cm in cluster_models if cluster_local_probes.get(cm["id"], (0, False, 0))[2] == 200),
            None,
        )
        stale_tun_cm = next(
            (cm for cm in cluster_models if cluster_local_probes.get(cm["id"], (0, False, 0))[1]),
            None,
        )
        if live_tun_cm is not None:
            lport = cluster_local_probes[live_tun_cm["id"]][0]
            short = _short_model_name(live_tun_cm)
            items["cluster"] = {"label": f"Cluster: {short} (:{lport} READY)", "state": "ok"}
            active_cluster_model = live_tun_cm
            _register_owner(
                list(live_tun_cm.get("exclusive_groups") or []),
                {"id": live_tun_cm["id"], "kind": "model", "label": short, "live": True, "ready": True, "host_id": live_tun_cm.get("host_id", "")},
            )
        elif stale_tun_cm is not None:
            lport = cluster_local_probes[stale_tun_cm["id"]][0]
            items["cluster"] = {"label": f"Cluster: stale tunnel (:{lport})", "state": "warn"}
        else:
            items["cluster"] = {"label": "Cluster: idle", "state": "muted"}

    # 7. Auto-detect matching model ID(s) across active compute hosts
    known_model_ids = {m["id"] for m in cfg.get("models", [])}
    if active_cluster_model is not None:
        detected_ids = [active_cluster_model["id"]]
    else:
        seen_d: set[str] = set()
        deduped: list[str] = []
        for mid in detected_ids:
            if mid in known_model_ids and mid not in seen_d:
                seen_d.add(mid)
                deduped.append(mid)
        detected_ids = deduped

    detected_id: str | None = detected_ids[0] if detected_ids else None

    return {
        "timestamp": time.strftime("%H:%M:%S"),
        "lead_state": lead_state,
        "worker_state": worker_state,
        "cluster_model_id": active_cluster_model["id"] if active_cluster_model else None,
        "detected_model_id": detected_id,
        "detected_model_ids": detected_ids,
        "detected_env_ids": detected_env_ids,
        "live_group_owners": live_group_owners,
        "items": items,
    }
