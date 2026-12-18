"""Two-layer configuration store (portable cluster_config + local node_config),
v1 migration helpers, secret-free Export/Import (.zip) bundles, and local path discovery.
"""

from __future__ import annotations

import copy
import io
import json
import os
import platform
import re
import shutil
import socket
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|secret|access[_-]?token|auth[_-]?token|refresh[_-]?token|bearer[_-]?token|worker[_-]?token|hf[_-]?token|github[_-]?token|^token$|[_-]token$|password|passwd|private[_-]?key|bearer|authorization|credential)",
    re.IGNORECASE,
)
NON_SECRET_KEY_RE = re.compile(
    r"(max[_-]?tokens|max[_-]?output[_-]?tokens|tokenizer|token[_-]?id|[_-]tokens$)",
    re.IGNORECASE,
)
ENV_REF_RE = re.compile(r"^(\{env:[A-Za-z_][A-Za-z0-9_]*\}|\$\{[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Za-z_][A-Za-z0-9_]*)$")
MAX_BUNDLE_UNCOMPRESSED_BYTES = 32 * 1024 * 1024  # 32 MiB cap on zip extraction
SECRET_VALUE_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]
SKIP_FILE_NAMES = {
    ".env",
    ".env.local",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "known_hosts",
    "webui.db",
}
SKIP_EXTENSIONS = {".pem", ".key", ".p12", ".pfx", ".pyc", ".pyo", ".db", ".sqlite", ".sqlite3"}
SKIP_DIRS = {"__pycache__", ".git", ".venv", "venv", "node_modules"}


def scrub_secrets(obj: Any, *, _stats: dict[str, int] | None = None) -> tuple[Any, int]:
    """Recursively strip secret values from dicts/lists while keeping env-var references intact."""
    stats = _stats if _stats is not None else {"scrubbed": 0}

    def _is_env_ref(val: str) -> bool:
        return bool(ENV_REF_RE.fullmatch(val.strip()))

    def _walk(node: Any, key_name: str = "") -> Any:
        if isinstance(node, dict):
            out = {}
            for k, v in node.items():
                k_str = str(k)
                if SECRET_KEY_RE.search(k_str) and not NON_SECRET_KEY_RE.search(k_str):
                    is_env_var_name_field = (
                        k_str.lower().endswith(("_env", "_env_var"))
                        and isinstance(v, str)
                        and bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", v.strip()))
                    )
                    if isinstance(v, str) and (not v.strip() or _is_env_ref(v) or is_env_var_name_field):
                        out[k] = v
                    else:
                        out[k] = ""
                        stats["scrubbed"] += 1
                else:
                    out[k] = _walk(v, k_str)
            return out
        if isinstance(node, list):
            return [_walk(item, key_name) for item in node]
        if isinstance(node, str):
            if _is_env_ref(node):
                return node
            cleaned_str = node
            for pat in SECRET_VALUE_PATTERNS:
                cleaned_str, n_hits = pat.subn("<REDACTED>", cleaned_str)
                if n_hits:
                    stats["scrubbed"] += n_hits
            return cleaned_str
        return node

    cleaned = _walk(copy.deepcopy(obj))
    return cleaned, stats["scrubbed"]


def validate_cluster_config(data: dict[str, Any]) -> list[str]:
    """Return a list of validation errors (empty list means valid)."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["cluster_config must be a JSON object."]
    for section, expected in (("hosts", dict), ("environments", list), ("models", list)):
        if section not in data or not isinstance(data[section], expected):
            errors.append(f"Missing or invalid '{section}' (expected {expected.__name__}).")
    if isinstance(data.get("environments"), list):
        seen_e: set[str] = set()
        for idx, env in enumerate(data["environments"]):
            if not isinstance(env, dict) or not env.get("id"):
                errors.append(f"environments[{idx}] must be an object with a non-empty 'id'.")
            elif env["id"] in seen_e:
                errors.append(f"Duplicate environment id: '{env['id']}'.")
            else:
                seen_e.add(env["id"])
    if isinstance(data.get("models"), list):
        seen_m: set[str] = set()
        for idx, mod in enumerate(data["models"]):
            if not isinstance(mod, dict) or not mod.get("id"):
                errors.append(f"models[{idx}] must be an object with a non-empty 'id'.")
            elif mod["id"] in seen_m:
                errors.append(f"Duplicate model id: '{mod['id']}'.")
            else:
                seen_m.add(mod["id"])
    if "interfaces" in data:
        if not isinstance(data["interfaces"], list):
            errors.append("'interfaces' must be a list.")
        else:
            seen_i: set[str] = set()
            for idx, iface in enumerate(data["interfaces"]):
                if not isinstance(iface, dict) or not iface.get("id"):
                    errors.append(f"interfaces[{idx}] must be an object with a non-empty 'id'.")
                elif iface["id"] in seen_i:
                    errors.append(f"Duplicate interface id: '{iface['id']}'.")
                else:
                    seen_i.add(iface["id"])
    if "workers" in data:
        if not isinstance(data["workers"], list):
            errors.append("'workers' must be a list.")
        else:
            seen_w: set[str] = set()
            for idx, w in enumerate(data["workers"]):
                if not isinstance(w, dict) or not w.get("id"):
                    errors.append(f"workers[{idx}] must be an object with a non-empty 'id'.")
                elif w["id"] in seen_w:
                    errors.append(f"Duplicate worker id: '{w['id']}'.")
                else:
                    seen_w.add(w["id"])
    return errors


DEFAULT_ASSISTANT_SETTINGS: dict[str, Any] = {
    "provider": "active_studio_model",  # active_studio_model | antigravity | cloud_api
    "studio_model_id": "",
    "cloud_preset": "antigravity",  # antigravity | gemini_api | openai_compatible
    "cloud_base_url": "",
    "cloud_model": "",
    "cloud_api_key_env": "",
    "fallback_when_offline": "antigravity",
    "preferred_dispatch": "composer",  # composer | antigravity_prompt_md | opencode_web | open_webui
}


def normalize_assistant_settings(raw: Any) -> dict[str, Any]:
    """Return a clean, secret-free assistant settings dict with defaults applied."""
    base = copy.deepcopy(DEFAULT_ASSISTANT_SETTINGS)
    if isinstance(raw, dict):
        for k in base:
            if k in raw and raw[k] is not None:
                base[k] = str(raw[k]).strip()
    if base["provider"] not in ("active_studio_model", "antigravity", "cloud_api"):
        base["provider"] = "active_studio_model"
    if base["cloud_preset"] not in ("antigravity", "gemini_api", "openai_compatible"):
        base["cloud_preset"] = "antigravity"
    if base["preferred_dispatch"] not in ("composer", "antigravity_prompt_md", "opencode_web", "open_webui"):
        base["preferred_dispatch"] = "composer"
    # Never allow a raw secret value inside cloud_api_key_env — only valid env var identifiers
    env_name = base.get("cloud_api_key_env", "")
    if env_name and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_name):
        base["cloud_api_key_env"] = ""
    return base


def normalize_worker_profile(raw: Any) -> dict[str, Any]:
    """Return a clean, secret-free worker PC profile dict."""
    d = raw if isinstance(raw, dict) else {}
    hw_in = d.get("hardware") if isinstance(d.get("hardware"), dict) else {}
    wol_in = d.get("wol") if isinstance(d.get("wol"), dict) else {}
    transport = str(d.get("transport", "ssh_broker")).strip().lower()
    if transport not in ("tailscale", "ssh_broker", "direct"):
        transport = "ssh_broker"
    bridge_mode = str(d.get("bridge_arbitration", "dedicated_offset")).strip().lower()
    if bridge_mode not in ("dedicated_offset", "shared_primary"):
        bridge_mode = "dedicated_offset"

    token_env = str(d.get("token_env", "STUDIO_WORKER_TOKEN")).strip()
    if token_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token_env):
        token_env = "STUDIO_WORKER_TOKEN"

    roles_raw = d.get("offload_roles", [])
    if isinstance(roles_raw, str):
        roles = [x.strip() for x in roles_raw.split(",") if x.strip()]
    elif isinstance(roles_raw, list):
        roles = [str(x).strip() for x in roles_raw if str(x).strip()]
    else:
        roles = []

    return {
        "id": str(d.get("id", "")).strip(),
        "label": str(d.get("label", d.get("id", "Worker PC"))).strip(),
        "os": str(d.get("os", "windows")).strip().lower() or "windows",
        "transport": transport,
        "endpoint_url": str(d.get("endpoint_url", "")).strip().rstrip("/"),
        "broker_ssh_alias": str(d.get("broker_ssh_alias", "")).strip(),
        "broker_remote_port": int(d.get("broker_remote_port", 8775) or 8775),
        "broker_local_port": int(d.get("broker_local_port", 8775) or 8775),
        "agent_port": int(d.get("agent_port", 8766) or 8766),
        "token_env": token_env,
        "bridge_arbitration": bridge_mode,
        "reverse_tunnel_offset": int(d.get("reverse_tunnel_offset", 100) or 0),
        "hardware": {
            "gpu": str(hw_in.get("gpu", "")).strip(),
            "vram_gb": int(hw_in.get("vram_gb", 0) or 0),
            "cpu": str(hw_in.get("cpu", "")).strip(),
            "ram_gb": int(hw_in.get("ram_gb", 0) or 0),
            "storage": str(hw_in.get("storage", "")).strip(),
        },
        "wol": {
            "mac": str(wol_in.get("mac", "")).strip().upper(),
            "broadcast": str(wol_in.get("broadcast", "255.255.255.255")).strip() or "255.255.255.255",
            "port": int(wol_in.get("port", 9) or 9),
            "relay_host_id": str(wol_in.get("relay_host_id", "")).strip(),
        },
        "offload_roles": roles,
        "notes": str(d.get("notes", "")).strip(),
    }


def validate_node_config(data: dict[str, Any]) -> list[str]:
    """Return a list of validation errors (empty list means valid)."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["node_config must be a JSON object."]
    if not data.get("node_id") or not isinstance(data.get("node_id"), str):
        errors.append("Missing or invalid 'node_id'.")
    if "paths" not in data or not isinstance(data["paths"], dict):
        errors.append("Missing or invalid 'paths' object.")
    if "environments_local" in data and not isinstance(data["environments_local"], dict):
        errors.append("'environments_local' must be an object.")
    if "assistant" in data and not isinstance(data["assistant"], dict):
        errors.append("'assistant' must be an object.")
    return errors


def split_v1_config(v1: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convert a v1 studio_config.json dict into (cluster_config, node_config)."""
    hosts_v1 = v1.get("hosts", {})
    paths_v1 = v1.get("paths", {})

    cluster: dict[str, Any] = {
        "schema_version": 2,
        "cluster_name": "Migrated Studio Cluster",
        "hosts": {
            "lead": {
                "id": "lead",
                "label": f"Lead ({hosts_v1.get('lead_ssh', 'lead')})",
                "role": "lead",
                "ssh_alias": hosts_v1.get("lead_ssh", ""),
                "ssh_user": hosts_v1.get("ssh_user", ""),
                "ip": hosts_v1.get("lead_ip", ""),
                "samba_port": 445,
                "llama_swap_config": hosts_v1.get("llama_swap_config", "~/llama-swap/config.yaml"),
                "llama_swap_port": 8080,
                "cx7_proxy_script": "~/bin/llama-swap-cx7-proxy.py",
                "shutdown_order": 2,
            },
            "worker": {
                "id": "worker",
                "label": f"Worker ({hosts_v1.get('worker_ssh', 'worker')})",
                "role": "worker",
                "ssh_alias": hosts_v1.get("worker_ssh", ""),
                "ssh_user": hosts_v1.get("ssh_user", ""),
                "ip": hosts_v1.get("worker_ip", ""),
                "shutdown_order": 1,
            },
        },
        "urls": {
            "open_webui": hosts_v1.get("open_webui_url", ""),
            "openhands": hosts_v1.get("openhands_url", ""),
            "imagination": hosts_v1.get("imagination_url", "http://127.0.0.1:7870"),
        },
        "interfaces": [
            {"id": "opencode_web", "label": "OpenCode Web UI (Browser - Recommended)", "help": ""},
            {"id": "opencode_tui", "label": "OpenCode Terminal (Shell)", "help": ""},
            {"id": "open_webui", "label": "Open WebUI", "help": ""},
            {"id": "app_only", "label": "App + Model + Tunnels Only", "help": ""},
        ],
        "environments": [],
        "models": [],
        "baseline": {},
    }

    envs_local: dict[str, Any] = {}
    for env in v1.get("environments", []):
        env_copy = {k: v for k, v in env.items() if k != "exe"}
        eid = env_copy["id"]
        env_copy.setdefault(
            "app_kind",
            "unreal" if "unreal" in eid
            else "reaper" if "reaper" in eid
            else "imagination" if "imagination" in eid
            else "davinci" if "davinci" in eid
            else "browser" if env_copy.get("bridge_mode") == "browser"
            else "blender",
        )
        cluster["environments"].append(env_copy)
        envs_local[eid] = {"enabled": True, "exe": env.get("exe", "")}

    mode_to_backend = {
        "tp2_glm53": ("vllm_docker", "lead", ["lead_gpu", "worker_gpu"]),
        "lead_qwen4": ("llama_swap", "lead", ["lead_gpu"]),
        "lead_qwen38": ("llama_swap", "lead", ["lead_gpu"]),
        "worker_inkling": ("vllm_docker", "worker", ["worker_gpu"]),
        "dual_baseline": ("dual_composite", "lead", ["lead_gpu", "worker_gpu"]),
        "noop": ("noop", "lead", []),
    }
    for mod in v1.get("models", []):
        mode = mod.get("mode", "noop")
        backend, host_id, groups = mode_to_backend.get(mode, ("custom_command", "lead", []))
        m_copy = {k: v for k, v in mod.items() if k != "mode"}
        m_copy["backend"] = backend
        m_copy["host_id"] = host_id
        m_copy["exclusive_groups"] = groups
        m_copy.setdefault("adapter_config", {})
        cluster["models"].append(m_copy)

    node: dict[str, Any] = {
        "schema_version": 2,
        "node_id": socket.gethostname().lower(),
        "label": socket.gethostname(),
        "os": platform.system().lower(),
        "hardware": {"gpu": "", "vram_gb": 0, "ram_gb": 0},
        "paths": copy.deepcopy(paths_v1),
        "ports": {"daemon_port": 8765, "opencode_web_port": 4096, "reverse_tunnel_offset": 0},
        "environments_local": envs_local,
    }
    return cluster, node


def discover_local_node(
    cluster_config: dict[str, Any],
    *,
    existing_node: dict[str, Any] | None = None,
    templates_dir: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Auto-discover local creative apps, MCP binaries, SSH hosts, and project roots.

    Returns (node_config, discovery_report).
    """
    sys_name = platform.system().lower()
    is_win = sys_name == "windows"
    home = Path.home()

    report: dict[str, Any] = {
        "os": sys_name,
        "hostname": socket.gethostname(),
        "found_apps": {},
        "found_tools": {},
        "ssh_hosts": [],
        "mapped_roots": [],
    }

    # 1. Discover CLI / MCP tools on PATH and ~/.local/bin
    tool_candidates = {
        "uv": ["uv", "uv.exe"],
        "uvx": ["uvx", "uvx.exe"],
        "opencode": ["opencode.cmd", "opencode", "opencode.exe"],
        "blender_mcp_exe": ["blender-mcp.exe", "blender-mcp"],
        "reaper_mcp_exe": ["reaper-mcp-server.exe", "reaper-mcp-server"],
        "davinci_mcp_exe": ["unofficial-davinci-mcp.exe", "unofficial-davinci-mcp"],
    }
    extra_dirs = [
        home / ".local" / "bin",
        home / "AppData" / "Local" / "Python" / "bin",
    ]
    for key, names in tool_candidates.items():
        found = ""
        for name in names:
            hit = shutil.which(name)
            if hit:
                found = hit
                break
        if not found:
            for d in extra_dirs:
                for name in names:
                    cand = d / name
                    if cand.exists():
                        found = str(cand)
                        break
                if found:
                    break
        report["found_tools"][key] = found

    # 2. Discover SSH config aliases (following top-level Include directives)
    ssh_dir = home / ".ssh"
    ssh_cfg = ssh_dir / "config"
    if ssh_cfg.exists():
        seen_hosts: set[str] = set()
        seen_files: set[Path] = set()

        def _scan_ssh_file(path: Path, depth: int = 0) -> None:
            if depth > 2:
                return
            try:
                resolved = path.resolve()
            except OSError:
                resolved = path
            if resolved in seen_files or not path.is_file():
                return
            seen_files.add(resolved)
            try:
                lines = path.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
            except OSError:
                return
            for line in lines:
                m_inc = re.match(r"^\s*Include\s+(.+)$", line, re.IGNORECASE)
                if m_inc:
                    raw_inc = m_inc.group(1).strip().strip('"').strip("'").replace("\\\\", "\\")
                    inc_path = Path(raw_inc).expanduser()
                    if not inc_path.is_absolute():
                        inc_path = ssh_dir / inc_path
                    if any(ch in str(inc_path) for ch in "*?[]"):
                        for matched in sorted(inc_path.parent.glob(inc_path.name)):
                            _scan_ssh_file(matched, depth + 1)
                    else:
                        _scan_ssh_file(inc_path, depth + 1)
                    continue
                m = re.match(r"^\s*Host\s+(.+)$", line, re.IGNORECASE)
                if m:
                    for alias in m.group(1).split():
                        if "*" not in alias and "?" not in alias and alias not in seen_hosts:
                            seen_hosts.add(alias)
                            report["ssh_hosts"].append(alias)

        _scan_ssh_file(ssh_cfg)

    # 3. Discover desktop creative app executables
    def _first_existing(candidates: list[Path]) -> str:
        for c in candidates:
            if c.exists():
                return str(c)
        return ""

    app_probes: dict[str, list[Path]] = {}
    if is_win:
        roots = [
            Path("C:/Program Files"),
            Path("D:/Program Files"),
            Path("E:/Program Files"),
            Path("C:/Program Files (x86)"),
            Path("C:/"),
            Path("D:/"),
            Path("E:/"),
        ]
        app_probes = {
            "blender_53": [r / "Blender Foundation" / "Blender 5.3" / "blender.exe" for r in roots],
            "blender_52": [r / "Blender Foundation" / "Blender 5.2" / "blender.exe" for r in roots],
            "blender": [
                *(r / "Blender Foundation" / f"Blender {v}" / "blender.exe" for v in ("5.3", "5.2", "5.1", "5.0", "4.5", "4.4", "4.3") for r in roots),
            ],
            "unreal_58": [r / "Epic Games" / "UE_5.8" / "Engine" / "Binaries" / "Win64" / "UnrealEditor.exe" for r in roots],
            "reaper": [r / "REAPER (x64)" / "reaper.exe" for r in roots],
            "davinci_resolve": [r / "Blackmagic Design" / "DaVinci Resolve" / "Resolve.exe" for r in roots],
        }
    elif sys_name == "darwin":
        app_probes = {
            "blender_53": [Path("/Applications/Blender.app/Contents/MacOS/Blender")],
            "blender_52": [Path("/Applications/Blender.app/Contents/MacOS/Blender")],
            "blender": [Path("/Applications/Blender.app/Contents/MacOS/Blender")],
            "reaper": [Path("/Applications/REAPER.app/Contents/MacOS/REAPER")],
            "davinci_resolve": [Path("/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/MacOS/Resolve")],
        }
    else:
        for eid, binary in (("blender_53", "blender"), ("blender_52", "blender"), ("blender", "blender"), ("reaper", "reaper")):
            hit = shutil.which(binary)
            app_probes[eid] = [Path(hit)] if hit else []

    existing_envs_local = (existing_node or {}).get("environments_local", {})
    envs_local: dict[str, Any] = {}
    for env in cluster_config.get("environments", []):
        eid = env["id"]
        prev = existing_envs_local.get(eid, {})
        exe = prev.get("exe", "")
        if not exe or not Path(exe).exists():
            cands = app_probes.get(eid) or app_probes.get(env.get("app_kind", ""), [])
            exe = _first_existing(cands)
        if exe:
            report["found_apps"][eid] = exe
        envs_local[eid] = {
            "enabled": prev.get("enabled", True),
            "exe": exe,
        }

    # 4. Discover project roots
    prev_paths = (existing_node or {}).get("paths", {})
    candidate_roots = [home / "AI-Projects", home / "Documents" / "AI-Projects"]
    prev_drive = str(prev_paths.get("samba_drive", "") or "").strip()
    if prev_drive and is_win:
        candidate_roots.insert(0, Path(f"{prev_drive}/AI-Projects"))
    for cr in candidate_roots:
        if cr.exists():
            report["mapped_roots"].append(str(cr))

    projects_root = prev_paths.get("projects_root") or (report["mapped_roots"][0] if report["mapped_roots"] else str(home / "AI-Projects"))
    template_dir_str = str(templates_dir) if templates_dir else prev_paths.get("template_dir", "")

    lead_ip = cluster_config.get("hosts", {}).get("lead", {}).get("ip", "")
    node_config: dict[str, Any] = {
        "schema_version": 2,
        "node_id": (existing_node or {}).get("node_id") or socket.gethostname().lower(),
        "label": (existing_node or {}).get("label") or socket.gethostname(),
        "os": sys_name,
        "hardware": (existing_node or {}).get("hardware") or {"gpu": "", "vram_gb": 0, "ram_gb": 0},
        "paths": {
            "projects_root": projects_root,
            "template_dir": template_dir_str,
            "samba_unc": prev_paths.get("samba_unc", ""),
            "samba_drive": prev_paths.get("samba_drive", ""),
            "blender_mcp_exe": report["found_tools"].get("blender_mcp_exe") or prev_paths.get("blender_mcp_exe", ""),
            "reaper_mcp_exe": report["found_tools"].get("reaper_mcp_exe") or prev_paths.get("reaper_mcp_exe", ""),
            "davinci_mcp_exe": report["found_tools"].get("davinci_mcp_exe") or prev_paths.get("davinci_mcp_exe", ""),
        },
        "ports": (existing_node or {}).get("ports") or {
            "daemon_port": 8765,
            "opencode_web_port": 4096,
            "reverse_tunnel_offset": 0,
        },
        "environments_local": envs_local,
    }
    return node_config, report


def resolve_asset_dir(kind: str) -> Path:
    """Resolve 'web', 'presets', or 'templates' from repo root or installed package _assets."""
    pkg_dir = Path(__file__).resolve().parent
    repo_root = pkg_dir.parents[1]
    for cand in (repo_root / kind, pkg_dir / "_assets" / kind):
        if cand.exists() and cand.is_dir():
            return cand
    return repo_root / kind


def default_user_config_dir() -> Path:
    """Return local repo config/ when running from a checkout, else OS user config dir."""
    repo_root = Path(__file__).resolve().parents[2]
    if (repo_root / "run_studio_v2.py").exists():
        return repo_root / "config"
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        return base / "StudioControlCenter"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".config")
    return base / "studio-control-center"


def list_starter_presets(presets_dir: Path | None = None) -> list[dict[str, Any]]:
    """List valid cluster starter presets available in presets/."""
    pdir = Path(presets_dir) if presets_dir else resolve_asset_dir("presets")
    out: list[dict[str, Any]] = []
    if not pdir.exists():
        return out
    for fp in sorted(pdir.glob("*.json")):
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        if validate_cluster_config(data):
            continue
        hosts = data.get("hosts") or {}
        is_local_only = all(not str(h.get("ssh_alias", "")).strip() for h in hosts.values())
        out.append({
            "id": fp.stem,
            "filename": fp.name,
            "cluster_name": str(data.get("cluster_name") or fp.stem),
            "host_count": len(hosts),
            "model_count": len([m for m in data.get("models", []) if m.get("backend") != "noop"]),
            "env_count": len(data.get("environments", [])),
            "is_local_only": is_local_only,
        })
    return out


def load_starter_preset(preset_id: str, presets_dir: Path | None = None) -> dict[str, Any]:
    """Load and validate a named starter cluster preset by slug ID."""
    clean = str(preset_id or "").strip()
    if not clean or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", clean):
        raise ValueError(f"Invalid starter preset id: '{preset_id}'")
    pdir = Path(presets_dir) if presets_dir else resolve_asset_dir("presets")
    target = (pdir / f"{clean}.json").resolve()
    if target.parent != pdir.resolve() or not target.exists():
        raise ValueError(f"Starter preset not found: '{clean}'")
    data = json.loads(target.read_text(encoding="utf-8"))
    errs = validate_cluster_config(data)
    if errs:
        raise ValueError(f"Preset '{clean}' is not a cluster preset: {'; '.join(errs)}")
    return data


def _choose_default_preset_id(presets_dir: Path | None = None) -> str:
    available = {p["id"] for p in list_starter_presets(presets_dir)}
    sys_name = platform.system().lower()
    if sys_name == "darwin" and "mac-studio-local" in available:
        return "mac-studio-local"
    if "single-windows-ollama" in available:
        return "single-windows-ollama"
    return sorted(available)[0] if available else ""


class ConfigStore:
    """Loads, merges, validates, saves, exports, and imports v2 split configs."""

    def __init__(
        self,
        config_dir: Path,
        *,
        fallback_v1_path: Path | None = None,
        default_preset: str = "",
        presets_dir: Path | None = None,
    ):
        self.config_dir = Path(config_dir)
        self.cluster_path = self.config_dir / "cluster_config.json"
        self.node_path = self.config_dir / "node_config.json"
        self.fallback_v1_path = fallback_v1_path
        self.default_preset = str(default_preset or "").strip()
        self.presets_dir = Path(presets_dir) if presets_dir else resolve_asset_dir("presets")
        self.bootstrapped_preset: str = ""
        self._lock = threading.RLock()
        self.cluster: dict[str, Any] = {}
        self.node: dict[str, Any] = {}
        self.reload()

    def reload(self) -> dict[str, Any]:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        if not self.cluster_path.exists() and self.fallback_v1_path and self.fallback_v1_path.exists():
            v1_data = json.loads(self.fallback_v1_path.read_text(encoding="utf-8"))
            cluster, node = split_v1_config(v1_data)
            self._write_json(self.cluster_path, cluster)
            if not self.node_path.exists():
                self._write_json(self.node_path, node)
        elif not self.cluster_path.exists():
            preset_id = self.default_preset or _choose_default_preset_id(self.presets_dir)
            if preset_id:
                cluster = load_starter_preset(preset_id, self.presets_dir)
                self._write_json(self.cluster_path, cluster)
                self.bootstrapped_preset = preset_id

        self.cluster = json.loads(self.cluster_path.read_text(encoding="utf-8"))
        if self.node_path.exists():
            self.node = json.loads(self.node_path.read_text(encoding="utf-8"))
        else:
            tmpl_dir = resolve_asset_dir("templates")
            self.node, _ = discover_local_node(
                self.cluster,
                templates_dir=tmpl_dir if tmpl_dir.exists() else None,
            )
            self._write_json(self.node_path, self.node)
        return self.effective()

    def apply_starter_preset(self, preset_id: str) -> dict[str, Any]:
        """Switch cluster_config.json to a bundled starter preset and refresh local discovery."""
        cluster = load_starter_preset(preset_id, self.presets_dir)
        tmpl_dir = resolve_asset_dir("templates")
        with self._lock:
            self._write_json(self.cluster_path, cluster)
            self.cluster = copy.deepcopy(cluster)
            node, discovery = discover_local_node(
                self.cluster,
                existing_node=self.node or None,
                templates_dir=tmpl_dir if tmpl_dir.exists() else None,
            )
            self._write_json(self.node_path, node)
            self.node = node
        return {
            "preset_id": preset_id,
            "cluster_name": cluster.get("cluster_name", preset_id),
            "config": self.effective(),
            "discovery": discovery,
        }

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any]) -> None:
        text = json.dumps(payload, indent=2) + "\n"
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(path)
        except OSError:
            path.write_text(text, encoding="utf-8")
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def save_cluster(self, data: dict[str, Any]) -> list[str]:
        errs = validate_cluster_config(data)
        if errs:
            return errs
        with self._lock:
            self._write_json(self.cluster_path, data)
            self.cluster = copy.deepcopy(data)
        return []

    def save_node(self, data: dict[str, Any]) -> list[str]:
        errs = validate_node_config(data)
        if errs:
            return errs
        with self._lock:
            self._write_json(self.node_path, data)
            self.node = copy.deepcopy(data)
        return []

    def effective(self) -> dict[str, Any]:
        """Merge cluster_config + node_config into a unified runtime view."""
        paths = copy.deepcopy(self.node.get("paths", {}))
        envs_local = self.node.get("environments_local", {})
        ports_cfg = self.node.get("ports", {})
        port_offset = int(ports_cfg.get("reverse_tunnel_offset", 0) or 0)

        merged_envs: list[dict[str, Any]] = []
        for env in self.cluster.get("environments", []):
            item = copy.deepcopy(env)
            local_override = envs_local.get(item["id"], {})
            item["enabled"] = local_override.get("enabled", True)
            item["exe"] = local_override.get("exe", item.get("exe", ""))
            # Interpolate local MCP binary paths in mcpo_cmd (e.g. {blender_mcp_exe}, {davinci_mcp_exe})
            mcpo_cmd = item.get("mcpo_cmd", "")
            if mcpo_cmd and "{" in mcpo_cmd:
                for pkey, pval in paths.items():
                    if isinstance(pval, str) and pval:
                        mcpo_cmd = mcpo_cmd.replace("{" + pkey + "}", pval)
                mcpo_cmd = mcpo_cmd.replace("{blender_mcp_exe}", "blender-mcp")
                mcpo_cmd = mcpo_cmd.replace("{reaper_mcp_exe}", "reaper-mcp-server")
                mcpo_cmd = mcpo_cmd.replace("{davinci_mcp_exe}", "unofficial-davinci-mcp")
            item["mcpo_cmd"] = mcpo_cmd
            if port_offset and item.get("remote_port") and item.get("bridge_mode") in ("mcpo", "streamable_http"):
                item["effective_remote_port"] = int(item["remote_port"]) + port_offset
            else:
                item["effective_remote_port"] = int(item.get("remote_port", 0) or 0)
            merged_envs.append(item)

        hosts = copy.deepcopy(self.cluster.get("hosts", {}))
        urls = copy.deepcopy(self.cluster.get("urls", {}))
        models = copy.deepcopy(self.cluster.get("models", []))
        interfaces = copy.deepcopy(self.cluster.get("interfaces", []))
        workers = [normalize_worker_profile(w) for w in self.cluster.get("workers", []) if isinstance(w, dict) and w.get("id")]

        return {
            "schema_version": 2,
            "cluster_name": self.cluster.get("cluster_name", "Studio Control Center"),
            "node": {
                "node_id": self.node.get("node_id", "local"),
                "label": self.node.get("label", "Local Workstation"),
                "os": self.node.get("os", platform.system().lower()),
                "hardware": copy.deepcopy(self.node.get("hardware", {})),
                "ports": copy.deepcopy(ports_cfg),
            },
            "paths": paths,
            "hosts": hosts,
            "urls": urls,
            "interfaces": interfaces,
            "environments": merged_envs,
            "models": models,
            "workers": workers,
            "baseline": copy.deepcopy(self.cluster.get("baseline", {})),
            "assistant": normalize_assistant_settings(self.node.get("assistant")),
        }

    def export_bundle_bytes(self) -> tuple[bytes, dict[str, Any]]:
        """Create a secret-free .zip bundle containing cluster_config.json + harness templates."""
        clean_cluster, cluster_scrubbed = scrub_secrets(self.cluster)
        included_files: list[str] = ["cluster_config.json"]
        skipped_files: list[str] = []
        total_scrubbed = cluster_scrubbed

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("cluster_config.json", json.dumps(clean_cluster, indent=2) + "\n")

            tpl_str = self.node.get("paths", {}).get("template_dir", "")
            tpl_dir = Path(tpl_str) if tpl_str else None
            if tpl_dir and tpl_dir.exists() and tpl_dir.is_dir():
                for root, dirs, files in os.walk(tpl_dir):
                    dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
                    for fname in sorted(files):
                        fpath = Path(root) / fname
                        rel = fpath.relative_to(tpl_dir).as_posix()
                        if fname in SKIP_FILE_NAMES or fpath.suffix.lower() in SKIP_EXTENSIONS:
                            skipped_files.append(rel)
                            continue
                        try:
                            raw = fpath.read_text(encoding="utf-8")
                        except (UnicodeDecodeError, OSError):
                            skipped_files.append(rel)
                            continue

                        if fpath.suffix.lower() == ".json":
                            try:
                                parsed = json.loads(raw)
                                cleaned, n_sc = scrub_secrets(parsed)
                                total_scrubbed += n_sc
                                content = json.dumps(cleaned, indent=2) + "\n"
                            except json.JSONDecodeError:
                                content, n_sc = scrub_secrets(raw)
                                total_scrubbed += n_sc
                        else:
                            content, n_sc = scrub_secrets(raw)
                            total_scrubbed += n_sc

                        arcname = f"templates/{rel}"
                        zf.writestr(arcname, content)
                        included_files.append(arcname)

            manifest = {
                "schema_version": 2,
                "bundle_type": "studio-control-center-portable",
                "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "cluster_name": clean_cluster.get("cluster_name", ""),
                "included_files": included_files,
                "skipped_files": skipped_files,
                "scrubbed_fields_count": total_scrubbed,
            }
            zf.writestr("bundle_manifest.json", json.dumps(manifest, indent=2) + "\n")

        return buf.getvalue(), manifest

    def import_bundle_bytes(
        self,
        zip_bytes: bytes,
        *,
        apply_discovered_node: bool = True,
        imported_templates_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Import a portable .zip bundle, extract templates safely, and run local node discovery."""
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            names = zf.namelist()
            if "cluster_config.json" not in names:
                raise ValueError("Invalid bundle: missing cluster_config.json")

            raw_cluster = json.loads(zf.read("cluster_config.json").decode("utf-8"))
            clean_cluster, scrubbed_in = scrub_secrets(raw_cluster)
            errs = validate_cluster_config(clean_cluster)
            if errs:
                raise ValueError("Invalid cluster_config.json: " + "; ".join(errs))

            target_tpl_dir = (imported_templates_dir or (self.config_dir / "imported-templates")).resolve()
            extracted_templates: list[str] = []
            total_extracted_bytes = 0

            for info in zf.infolist():
                if info.is_dir():
                    continue
                if info.file_size < 0 or total_extracted_bytes + info.file_size > MAX_BUNDLE_UNCOMPRESSED_BYTES:
                    raise ValueError("Bundle exceeds maximum allowed uncompressed size (32 MiB).")
                norm = Path(info.filename)
                if norm.is_absolute() or ".." in norm.parts:
                    raise ValueError(f"Unsafe zip entry path: {info.filename}")
                if norm.parts and norm.parts[0] == "templates" and len(norm.parts) >= 2:
                    rel_parts = norm.parts[1:]
                    fname = rel_parts[-1]
                    if fname in SKIP_FILE_NAMES or Path(fname).suffix.lower() in SKIP_EXTENSIONS:
                        continue
                    dst = (target_tpl_dir / Path(*rel_parts)).resolve()
                    if not dst.is_relative_to(target_tpl_dir):
                        raise ValueError(f"Unsafe template target path: {info.filename}")
                    raw_bytes = zf.read(info)
                    total_extracted_bytes += len(raw_bytes)
                    if total_extracted_bytes > MAX_BUNDLE_UNCOMPRESSED_BYTES:
                        raise ValueError("Bundle exceeds maximum allowed uncompressed size (32 MiB).")
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        decoded = raw_bytes.decode("utf-8")
                        if dst.suffix.lower() == ".json":
                            parsed_tpl = json.loads(decoded)
                            cleaned_tpl, n_sc = scrub_secrets(parsed_tpl)
                            scrubbed_in += n_sc
                            dst.write_text(json.dumps(cleaned_tpl, indent=2) + "\n", encoding="utf-8")
                        else:
                            cleaned_txt, n_sc = scrub_secrets(decoded)
                            scrubbed_in += n_sc
                            dst.write_text(cleaned_txt, encoding="utf-8")
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        dst.write_bytes(raw_bytes)
                    extracted_templates.append("/".join(rel_parts))

        self.save_cluster(clean_cluster)
        discovered_node, report = discover_local_node(
            clean_cluster,
            existing_node=self.node,
            templates_dir=target_tpl_dir if extracted_templates else None,
        )
        if apply_discovered_node:
            self.save_node(discovered_node)

        return {
            "cluster_name": clean_cluster.get("cluster_name", ""),
            "scrubbed_on_import": scrubbed_in,
            "extracted_templates": extracted_templates,
            "templates_dir": str(target_tpl_dir) if extracted_templates else self.node.get("paths", {}).get("template_dir", ""),
            "applied_node_config": apply_discovered_node,
            "discovery_report": report,
        }
