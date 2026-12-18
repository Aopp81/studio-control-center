"""Phase 4: Hybrid Onboarding (Guided Add Wizard, Port Collision Checker,
Hugging Face Repo VRAM Fit Inspector, GitHub MCP Inspector, Starter Pull Catalog,
Pluggable Assistant Settings, and Tier 2 AI Integration Handoff).
"""

from __future__ import annotations

import copy
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from .config_store import normalize_assistant_settings, scrub_secrets

ID_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")

SUPPORTED_BACKENDS: list[dict[str, Any]] = [
    {
        "id": "llama_swap",
        "label": "llama-swap (Remote On-Demand Router)",
        "description": "Triggers on-demand model warmup via llama-swap over SSH without keeping extra containers pinned.",
        "default_health": "http://127.0.0.1:8080/health",
        "fields": ["llama_swap_model", "container_name", "poll_timeout_secs"],
    },
    {
        "id": "vllm_docker",
        "label": "vLLM Docker (Single or Multi-Node TP=2)",
        "description": "Starts/stops a vLLM Docker container or cluster script over SSH with optional local forward tunnel.",
        "default_health": "http://127.0.0.1:8010/health",
        "fields": ["container_name", "start_cmd", "stop_cmd", "poll_timeout_secs"],
    },
    {
        "id": "sglang_docker",
        "label": "SGLang Docker",
        "description": "Starts/stops an SGLang Docker container over SSH with health polling and optional tunnel.",
        "default_health": "http://127.0.0.1:30000/health",
        "fields": ["container_name", "start_cmd", "stop_cmd", "poll_timeout_secs"],
    },
    {
        "id": "ollama",
        "label": "Ollama (Local or LAN)",
        "description": "Warms a model served by Ollama via /api/tags and /api/generate (zero SSH required).",
        "default_health": "http://127.0.0.1:11434/api/tags",
        "fields": ["base_url", "ollama_model"],
    },
    {
        "id": "openai_compatible",
        "label": "OpenAI-Compatible Endpoint (LAN / Cloud / Proxy)",
        "description": "Connects to any OpenAI-compatible HTTP endpoint (with optional SSH forward tunnel).",
        "default_health": "http://127.0.0.1:8000/v1/models",
        "fields": ["base_url", "model_name"],
    },
    {
        "id": "local_blackwell",
        "label": "Local Workstation GPU Runtime (Basalt / Strata / llama.cpp)",
        "description": "Runs a local GPU inference server directly on this workstation (e.g., 12–32 GB VRAM GPU).",
        "default_health": "http://127.0.0.1:8080/health",
        "fields": ["start_cmd", "poll_timeout_secs"],
    },
    {
        "id": "custom_command",
        "label": "Custom SSH / Script Command",
        "description": "Executes a custom start command on the target host and polls a health URL.",
        "default_health": "",
        "fields": ["start_cmd", "stop_cmd", "poll_timeout_secs"],
    },
    {
        "id": "dual_composite",
        "label": "Dual / Composite Multi-Model Baseline",
        "description": "Starts multiple configured member models simultaneously across non-conflicting hosts.",
        "default_health": "",
        "fields": ["member_model_ids"],
    },
    {
        "id": "noop",
        "label": "No-op (Keep Current State)",
        "description": "Leaves running models untouched when launching creative apps.",
        "default_health": "",
        "fields": [],
    },
]

SUPPORTED_BACKEND_IDS = {b["id"] for b in SUPPORTED_BACKENDS}

STARTER_PULL_CATALOG: list[dict[str, Any]] = [
    {
        "id": "qwen25_coder_14b_ollama",
        "title": "Qwen 2.5 Coder 14B (Ollama · 12 GB VRAM)",
        "tier": "12gb_vram",
        "tier_label": "12 GB VRAM Workstation",
        "hf_repo": "Qwen/Qwen2.5-Coder-14B-Instruct-AWQ",
        "ollama_tag": "qwen2.5-coder:14b",
        "backend": "ollama",
        "est_vram_gb": 9.8,
        "capabilities": ["coding", "tools"],
        "description": "Fast local coding & scripting model that fits comfortably on a 12 GB GPU via Ollama or AWQ.",
        "wizard_prefill": {
            "id": "ollama_qwen25_coder_14b",
            "label": "Qwen 2.5 Coder 14B (Ollama Local · 12 GB)",
            "backend": "ollama",
            "host_id": "local",
            "exclusive_groups": ["local_gpu"],
            "opencode_model": "ollama/qwen2.5-coder:14b",
            "openwebui_preset_suffix": "qwen2.5-coder:14b",
            "health_url": "http://127.0.0.1:11434/api/tags",
            "adapter_config": {"base_url": "http://127.0.0.1:11434", "ollama_model": "qwen2.5-coder:14b"},
            "notes": "Starter pull: run `ollama pull qwen2.5-coder:14b` locally.",
        },
    },
    {
        "id": "qwen3_32b_local_32gb",
        "title": "Qwen3-32B (24–32 GB VRAM / Single Compute Node)",
        "tier": "32gb_vram",
        "tier_label": "24–32 GB VRAM Workstation",
        "hf_repo": "Qwen/Qwen3-32B-FP8",
        "ollama_tag": "qwen3:32b",
        "backend": "ollama",
        "est_vram_gb": 34.0,
        "capabilities": ["coding", "tools", "reasoning"],
        "description": "Strong dense 32B reasoning & scripting model; use Q4/NVFP4 on a 24–32 GB desktop GPU or FP8 on a 64–128 GB unified-memory node.",
        "wizard_prefill": {
            "id": "qwen3_32b_local",
            "label": "Qwen3-32B (Local / Server · Tools & Reasoning)",
            "backend": "ollama",
            "host_id": "local",
            "exclusive_groups": ["local_gpu"],
            "opencode_model": "ollama/qwen3:32b",
            "openwebui_preset_suffix": "qwen3:32b",
            "health_url": "http://127.0.0.1:11434/api/tags",
            "adapter_config": {"base_url": "http://127.0.0.1:11434", "ollama_model": "qwen3:32b"},
            "notes": "Starter pull: `ollama pull qwen3:32b` or deploy FP8 on a high-memory compute host.",
        },
    },
    {
        "id": "qwen3_30b_a3b_unified",
        "title": "Qwen3-30B-A3B FP8 (MoE · 64–128 GB Unified Memory)",
        "tier": "128gb_unified",
        "tier_label": "64–128 GB Unified Memory Node",
        "hf_repo": "Qwen/Qwen3-30B-A3B-FP8",
        "ollama_tag": "qwen3:30b-a3b",
        "backend": "llama_swap",
        "est_vram_gb": 36.0,
        "capabilities": ["coding", "tools", "reasoning", "moe"],
        "description": "Fast 3B-active MoE ideal for a single 64–128 GB unified-memory server via llama-swap or vLLM with generous 128K+ context headroom.",
        "wizard_prefill": {
            "id": "qwen3_30b_a3b_lead",
            "label": "Qwen3-30B-A3B FP8 (Lead Host · MoE)",
            "backend": "llama_swap",
            "host_id": "lead",
            "exclusive_groups": ["lead_gpu"],
            "opencode_model": "studio-lead/qwen3-30b-a3b",
            "openwebui_preset_suffix": "qwen3-30b-a3b",
            "health_url": "http://127.0.0.1:8080/health",
            "adapter_config": {"llama_swap_model": "qwen3-30b-a3b", "container_name": "vllm-qwen3-30b", "poll_timeout_secs": 360},
            "notes": "Requires matching llama-swap entry on your lead compute host.",
        },
    },
    {
        "id": "qwen25_vl_72b_unified",
        "title": "Qwen2.5-VL-72B-Instruct AWQ (Vision · 128 GB Node)",
        "tier": "128gb_unified",
        "tier_label": "64–128 GB Unified Memory Node",
        "hf_repo": "Qwen/Qwen2.5-VL-72B-Instruct-AWQ",
        "ollama_tag": "",
        "backend": "vllm_docker",
        "est_vram_gb": 48.0,
        "capabilities": ["vision", "tools"],
        "description": "High-accuracy multimodal vision model for inspecting Blender/Unreal viewport renders and lighting passes.",
        "wizard_prefill": {
            "id": "qwen25_vl_72b_awq",
            "label": "Qwen2.5-VL-72B AWQ (Lead Host · Vision)",
            "backend": "vllm_docker",
            "host_id": "lead",
            "exclusive_groups": ["lead_gpu"],
            "opencode_model": "studio-lead/qwen25-vl-72b",
            "openwebui_preset_suffix": "qwen25-vl-72b",
            "tunnel_local_port": 8011,
            "tunnel_remote_port": 8011,
            "health_url": "http://127.0.0.1:8011/health",
            "adapter_config": {"container_name": "vllm-qwen25-vl-72b", "start_cmd": "docker start vllm-qwen25-vl-72b", "stop_cmd": "docker stop vllm-qwen25-vl-72b", "poll_timeout_secs": 600},
            "notes": "Vision-capable 72B AWQ model; fits comfortably in 128 GB unified memory.",
        },
    },
    {
        "id": "deepseek_r1_70b_tp2",
        "title": "DeepSeek-R1-Distill-Llama-70B (BF16 · 2-Node TP=2)",
        "tier": "256gb_tp2",
        "tier_label": "256 GB Multi-Node Cluster (TP=2)",
        "hf_repo": "deepseek-ai/DeepSeek-R1-Distill-Llama-70B",
        "ollama_tag": "deepseek-r1:70b",
        "backend": "vllm_docker",
        "est_vram_gb": 156.0,
        "capabilities": ["reasoning", "coding"],
        "description": "Full-precision BF16 70B reasoning model suited for dual-node tensor-parallel (TP=2) deployment.",
        "wizard_prefill": {
            "id": "deepseek_r1_70b_tp2",
            "label": "DeepSeek-R1-70B BF16 (2-Node TP=2 · Reasoning)",
            "backend": "vllm_docker",
            "host_id": "lead",
            "exclusive_groups": ["lead_gpu", "worker_gpu"],
            "opencode_model": "studio-tp2/deepseek-r1-70b",
            "openwebui_preset_suffix": "deepseek-r1-70b",
            "tunnel_local_port": 8012,
            "tunnel_remote_port": 8012,
            "health_url": "http://127.0.0.1:8012/health",
            "adapter_config": {"container_name": "vllm_deepseek_r1_70b", "start_cmd": "bash ~/bin/start-deepseek70b-cluster.sh", "stop_cmd": "bash ~/bin/stop-deepseek70b-cluster.sh", "poll_timeout_secs": 1200},
            "notes": "Uses both compute hosts in TP=2 mode (exclusive lead_gpu + worker_gpu).",
        },
    },
]


# --- Utility Helpers ---

def slugify_id(raw: str, fallback: str = "custom_item") -> str:
    s = re.sub(r"[^a-z0-9_-]+", "_", (raw or "").strip().lower()).strip("_-")
    if not s or not s[0].isalnum():
        s = fallback
    return s[:64]


def _default_http_get_json(url: str, *, headers: dict[str, str] | None = None, timeout: float = 12.0) -> tuple[int, Any]:
    req_headers = {"User-Agent": "StudioControlCenter-v2/2.0", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        return exc.code, {"error": body or str(exc)}
    except Exception as exc:
        return 0, {"error": str(exc)}


# --- Port Collision & Allocation Analysis ---

def collect_used_ports(cluster: dict[str, Any], node: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Return {'local': [...], 'remote': [...]} records of all ports declared in config."""
    local_ports: list[dict[str, Any]] = []
    remote_ports: list[dict[str, Any]] = []

    node_ports = node.get("ports", {}) if isinstance(node, dict) else {}
    for key, label in (("daemon_port", "Control Center Daemon"), ("opencode_web_port", "OpenCode Web UI")):
        p = int(node_ports.get(key, 0) or 0)
        if p:
            local_ports.append({"port": p, "owner_type": "system", "owner_id": key, "label": label, "app_kind": ""})

    for env in cluster.get("environments", []):
        lp = int(env.get("local_port", 0) or 0)
        rp = int(env.get("remote_port", 0) or 0)
        if lp:
            local_ports.append({
                "port": lp,
                "owner_type": "environment",
                "owner_id": env.get("id", ""),
                "label": env.get("label", env.get("id", "")),
                "app_kind": env.get("app_kind", ""),
            })
        if rp:
            remote_ports.append({
                "port": rp,
                "owner_type": "environment",
                "owner_id": env.get("id", ""),
                "label": env.get("label", env.get("id", "")),
                "app_kind": env.get("app_kind", ""),
            })

    for mod in cluster.get("models", []):
        lp = int(mod.get("tunnel_local_port", 0) or 0)
        rp = int(mod.get("tunnel_remote_port", 0) or 0)
        if lp:
            local_ports.append({
                "port": lp,
                "owner_type": "model",
                "owner_id": mod.get("id", ""),
                "label": mod.get("label", mod.get("id", "")),
                "app_kind": "",
            })
        if rp:
            remote_ports.append({
                "port": rp,
                "owner_type": "model",
                "owner_id": mod.get("id", ""),
                "label": mod.get("label", mod.get("id", "")),
                "app_kind": "",
            })

    for hid, host in (cluster.get("hosts") or {}).items():
        lsp = int(host.get("llama_swap_port", 0) or 0)
        if lsp:
            remote_ports.append({
                "port": lsp,
                "owner_type": "host",
                "owner_id": hid,
                "label": f"{host.get('label', hid)} llama-swap",
                "app_kind": "",
            })

    for w in cluster.get("workers", []):
        if not isinstance(w, dict) or not w.get("id"):
            continue
        if w.get("transport", "ssh_broker") == "ssh_broker":
            blp = int(w.get("broker_local_port", 0) or 0)
            brp = int(w.get("broker_remote_port", 0) or 0)
            if blp:
                local_ports.append({
                    "port": blp,
                    "owner_type": "worker",
                    "owner_id": w["id"],
                    "label": f"{w.get('label', w['id'])} SSH broker",
                    "app_kind": "",
                })
            if brp:
                remote_ports.append({
                    "port": brp,
                    "owner_type": "worker",
                    "owner_id": w["id"],
                    "label": f"{w.get('label', w['id'])} SSH broker",
                    "app_kind": "",
                })

    return {"local": local_ports, "remote": remote_ports}


def suggest_next_free_port(used_ports: set[int], start: int = 8009) -> int:
    p = max(1025, min(start, 65535))
    while p in used_ports and p < 65535:
        p += 1
    if p in used_ports:
        p = 8009
        while p in used_ports and p < 65535:
            p += 1
    return p


def check_port_collisions(
    cluster: dict[str, Any],
    node: dict[str, Any],
    *,
    local_port: int = 0,
    remote_port: int = 0,
    exclude_owner_id: str = "",
    shared_app_kind: str = "",
) -> dict[str, Any]:
    """Detect port collisions and suggest safe free ports."""
    used = collect_used_ports(cluster, node)
    all_local_nums = {r["port"] for r in used["local"]}
    all_remote_nums = {r["port"] for r in used["remote"]}

    conflicts: list[dict[str, Any]] = []
    notes: list[str] = []

    if local_port:
        for rec in used["local"]:
            if rec["owner_id"] == exclude_owner_id:
                continue
            if rec["port"] == local_port:
                if shared_app_kind and rec["owner_type"] == "environment" and rec.get("app_kind") == shared_app_kind:
                    notes.append(
                        f"Local port :{local_port} is shared with '{rec['label']}' (same app_kind '{shared_app_kind}', OK if not run concurrently)."
                    )
                else:
                    conflicts.append({
                        "scope": "local_port",
                        "port": local_port,
                        "conflicts_with": rec["label"],
                        "owner_id": rec["owner_id"],
                        "suggested_port": suggest_next_free_port(all_local_nums, start=max(local_port + 1, 8009)),
                    })

    if remote_port:
        for rec in used["remote"]:
            if rec["owner_id"] == exclude_owner_id:
                continue
            if rec["port"] == remote_port:
                if shared_app_kind and rec["owner_type"] == "environment" and rec.get("app_kind") == shared_app_kind:
                    notes.append(
                        f"Remote port :{remote_port} is shared with '{rec['label']}' (same app_kind '{shared_app_kind}')."
                    )
                else:
                    conflicts.append({
                        "scope": "remote_port",
                        "port": remote_port,
                        "conflicts_with": rec["label"],
                        "owner_id": rec["owner_id"],
                        "suggested_port": suggest_next_free_port(all_remote_nums, start=max(remote_port + 1, 8009)),
                    })

    return {
        "has_conflicts": bool(conflicts),
        "conflicts": conflicts,
        "notes": notes,
        "suggested_local_port": suggest_next_free_port(all_local_nums, start=8009),
        "suggested_remote_port": suggest_next_free_port(all_remote_nums, start=8009),
    }


# --- Tier 1: Guided Add Wizard Builders & Validators ---

def _parse_int_port(val: Any, field_name: str, errors: list[str]) -> int:
    if val in (None, "", 0, "0"):
        return 0
    try:
        p = int(val)
    except (TypeError, ValueError):
        errors.append(f"'{field_name}' must be an integer port number (0 or 1024-65535).")
        return 0
    if p < 0 or p > 65535 or (0 < p < 1024):
        errors.append(f"'{field_name}' must be 0 (unused) or between 1024 and 65535 (got {p}).")
        return 0
    return p


def _parse_str_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str):
        return [x.strip() for x in val.split(",") if x.strip()]
    return []


def build_and_validate_model(
    payload: dict[str, Any],
    cluster: dict[str, Any],
    node: dict[str, Any],
    *,
    allow_update: bool = False,
) -> dict[str, Any]:
    """Validate and construct a canonical cluster_config model entry."""
    errors: list[str] = []
    warnings: list[str] = []

    raw_id = str(payload.get("id", "")).strip()
    label = str(payload.get("label", "")).strip()
    backend = str(payload.get("backend", "openai_compatible")).strip()
    host_id = str(payload.get("host_id", "")).strip()

    if not raw_id:
        errors.append("Model 'id' is required (lowercase letters, digits, underscores, or hyphens).")
    elif not ID_SLUG_RE.match(raw_id):
        errors.append(f"Model 'id' ('{raw_id}') must be 2-64 chars matching [a-z0-9][a-z0-9_-]*.")

    if not label:
        errors.append("Model 'label' is required.")

    if backend not in SUPPORTED_BACKEND_IDS:
        errors.append(f"Unsupported backend '{backend}'. Valid: {', '.join(sorted(SUPPORTED_BACKEND_IDS))}.")

    hosts = cluster.get("hosts", {})
    if not host_id:
        host_id = "lead" if "lead" in hosts else (next(iter(hosts.keys()), "local"))
    elif hosts and host_id not in hosts and backend not in ("ollama", "openai_compatible", "local_blackwell", "noop"):
        warnings.append(f"Host '{host_id}' is not in cluster hosts ({', '.join(hosts.keys())}).")

    existing_ids = {m.get("id") for m in cluster.get("models", [])}
    if raw_id and raw_id in existing_ids and not allow_update:
        errors.append(f"A model with id '{raw_id}' already exists. Choose a unique id or enable overwrite.")

    t_local = _parse_int_port(payload.get("tunnel_local_port", 0), "tunnel_local_port", errors)
    t_remote = _parse_int_port(payload.get("tunnel_remote_port", 0), "tunnel_remote_port", errors)
    if (t_local and not t_remote) or (t_remote and not t_local):
        warnings.append("Only one of tunnel_local_port / tunnel_remote_port is set; SSH tunnels need both ports.")

    port_report = check_port_collisions(
        cluster,
        node,
        local_port=t_local,
        remote_port=t_remote,
        exclude_owner_id=raw_id if allow_update else "",
    )
    for c in port_report["conflicts"]:
        errors.append(
            f"Port collision on {c['scope']} :{c['port']} (already used by {c['conflicts_with']}). "
            f"Try :{c['suggested_port']}."
        )

    ac_raw = payload.get("adapter_config")
    adapter_config: dict[str, Any] = copy.deepcopy(ac_raw) if isinstance(ac_raw, dict) else {}

    # Accept flat convenience fields from form inputs as well
    for k in (
        "container_name",
        "start_cmd",
        "stop_cmd",
        "llama_swap_model",
        "base_url",
        "ollama_model",
        "model_name",
    ):
        if k in payload and str(payload[k]).strip():
            adapter_config[k] = str(payload[k]).strip()
    if "poll_timeout_secs" in payload and str(payload["poll_timeout_secs"]).strip():
        try:
            adapter_config["poll_timeout_secs"] = max(10, int(payload["poll_timeout_secs"]))
        except (TypeError, ValueError):
            errors.append("'poll_timeout_secs' must be an integer.")
    if "member_model_ids" in payload and payload["member_model_ids"]:
        adapter_config["member_model_ids"] = _parse_str_list(payload["member_model_ids"])

    # Backend-specific deterministic checks
    if backend == "llama_swap" and not adapter_config.get("llama_swap_model"):
        errors.append("llama_swap backend requires 'llama_swap_model' (the model key in llama-swap/config.yaml).")
    if backend in ("vllm_docker", "sglang_docker") and not adapter_config.get("container_name") and not adapter_config.get("start_cmd"):
        errors.append(f"{backend} backend requires 'container_name' or 'start_cmd'.")
    if backend == "ollama" and not adapter_config.get("ollama_model"):
        errors.append("ollama backend requires 'ollama_model' (e.g. 'qwen2.5-coder:14b').")
    if backend == "dual_composite" and not adapter_config.get("member_model_ids"):
        errors.append("dual_composite backend requires at least one entry in 'member_model_ids'.")

    health_url = str(payload.get("health_url", "")).strip()
    if health_url and not health_url.startswith(("http://", "https://")):
        errors.append("health_url must start with http:// or https:// (or leave blank).")
    if backend == "ollama" and not health_url:
        base = (adapter_config.get("base_url") or "http://127.0.0.1:11434").rstrip("/")
        adapter_config.setdefault("base_url", base)
        health_url = f"{base}/api/tags"

    exclusive_groups = _parse_str_list(payload.get("exclusive_groups"))

    entry: dict[str, Any] = {
        "id": raw_id,
        "label": label,
        "backend": backend,
        "host_id": host_id,
        "exclusive_groups": exclusive_groups,
        "opencode_model": str(payload.get("opencode_model", "")).strip(),
        "openwebui_preset_suffix": str(payload.get("openwebui_preset_suffix", "")).strip(),
        "tunnel_local_port": t_local,
        "tunnel_remote_port": t_remote,
        "health_url": health_url,
        "adapter_config": adapter_config,
        "notes": str(payload.get("notes", "")).strip(),
    }
    if payload.get("hf_repo"):
        entry["hf_repo"] = str(payload["hf_repo"]).strip()

    clean_entry, scrubbed = scrub_secrets(entry)
    if scrubbed:
        warnings.append(f"Scrubbed {scrubbed} secret-like field(s); use environment variable references instead of literal keys.")

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "port_report": port_report,
        "entry": clean_entry,
    }


def build_and_validate_environment(
    payload: dict[str, Any],
    cluster: dict[str, Any],
    node: dict[str, Any],
    *,
    allow_update: bool = False,
) -> dict[str, Any]:
    """Validate and construct a canonical cluster_config environment + node_config local override."""
    errors: list[str] = []
    warnings: list[str] = []

    raw_id = str(payload.get("id", "")).strip()
    label = str(payload.get("label", "")).strip()
    category = str(payload.get("category", "3d")).strip().lower() or "custom"
    app_kind = str(payload.get("app_kind", "")).strip().lower() or raw_id
    bridge_mode = str(payload.get("bridge_mode", "mcpo")).strip().lower()

    if not raw_id:
        errors.append("Environment 'id' is required.")
    elif not ID_SLUG_RE.match(raw_id):
        errors.append(f"Environment 'id' ('{raw_id}') must be 2-64 chars matching [a-z0-9][a-z0-9_-]*.")

    if not label:
        errors.append("Environment 'label' is required.")

    valid_modes = {"mcpo", "streamable_http", "imagination", "browser", "stdio_only"}
    if bridge_mode not in valid_modes:
        errors.append(f"Invalid bridge_mode '{bridge_mode}'. Valid: {', '.join(sorted(valid_modes))}.")

    existing_ids = {e.get("id") for e in cluster.get("environments", [])}
    if raw_id and raw_id in existing_ids and not allow_update:
        errors.append(f"An environment with id '{raw_id}' already exists.")

    lport = _parse_int_port(payload.get("local_port", 0), "local_port", errors)
    rport = _parse_int_port(payload.get("remote_port", 0), "remote_port", errors)

    port_report = check_port_collisions(
        cluster,
        node,
        local_port=lport,
        remote_port=rport,
        exclude_owner_id=raw_id if allow_update else "",
        shared_app_kind=app_kind,
    )
    for c in port_report["conflicts"]:
        errors.append(
            f"Port collision on {c['scope']} :{c['port']} (already used by {c['conflicts_with']}). "
            f"Try :{c['suggested_port']}."
        )
    warnings.extend(port_report.get("notes", []))

    mcpo_cmd = str(payload.get("mcpo_cmd", "")).strip()
    if bridge_mode == "mcpo" and lport and not mcpo_cmd:
        warnings.append("bridge_mode is 'mcpo' with a local_port, but mcpo_cmd is empty (Open WebUI auto-bridge won't spawn).")

    env_entry: dict[str, Any] = {
        "id": raw_id,
        "label": label,
        "category": category,
        "app_kind": app_kind,
        "process_name": str(payload.get("process_name", "")).strip(),
        "opencode_profile": str(payload.get("opencode_profile", "")).strip(),
        "bridge_mode": bridge_mode,
        "local_port": lport,
        "remote_port": rport,
        "mcpo_cmd": mcpo_cmd,
        "hint": str(payload.get("hint", "")).strip(),
    }
    if payload.get("exclusive_groups"):
        env_entry["exclusive_groups"] = _parse_str_list(payload.get("exclusive_groups"))
    if payload.get("url_key"):
        env_entry["url_key"] = str(payload["url_key"]).strip()

    exe_path = str(payload.get("exe", "")).strip()
    local_override = {
        "enabled": bool(payload.get("enabled", True)),
        "exe": exe_path,
    }
    if exe_path and not os.path.exists(exe_path):
        warnings.append(f"Configured local executable does not currently exist on this PC: {exe_path}")

    clean_env, scrubbed = scrub_secrets(env_entry)
    if scrubbed:
        warnings.append(f"Scrubbed {scrubbed} secret-like field(s) from environment config.")

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "port_report": port_report,
        "entry": clean_env,
        "local_override": local_override,
        "url_entry": (
            {str(payload.get("url_key") or raw_id): str(payload["url"]).strip()}
            if payload.get("url") and str(payload["url"]).strip().startswith(("http://", "https://"))
            else {}
        ),
    }


def build_and_validate_interface(
    payload: dict[str, Any],
    cluster: dict[str, Any],
    *,
    allow_update: bool = False,
) -> dict[str, Any]:
    """Validate and construct a canonical cluster_config interface entry."""
    errors: list[str] = []
    warnings: list[str] = []

    raw_id = str(payload.get("id", "")).strip()
    label = str(payload.get("label", "")).strip()
    help_text = str(payload.get("help", "")).strip()

    if not raw_id:
        errors.append("Interface 'id' is required.")
    elif not ID_SLUG_RE.match(raw_id):
        errors.append(f"Interface 'id' ('{raw_id}') must be 2-64 chars matching [a-z0-9][a-z0-9_-]*.")

    if not label:
        errors.append("Interface 'label' is required.")

    existing_ids = {i.get("id") for i in cluster.get("interfaces", [])}
    if raw_id and raw_id in existing_ids and not allow_update:
        errors.append(f"An interface with id '{raw_id}' already exists.")

    entry = {"id": raw_id, "label": label, "help": help_text}
    clean_entry, scrubbed = scrub_secrets(entry)
    if scrubbed:
        warnings.append(f"Scrubbed {scrubbed} secret-like field(s) from interface config.")
    return {"valid": not errors, "errors": errors, "warnings": warnings, "entry": clean_entry}


# --- Hugging Face Repo Inspector & Hardware Fit Matrix ---

DTYPE_BYTES: dict[str, float] = {
    "F64": 8.0,
    "F32": 4.0,
    "I32": 4.0,
    "F16": 2.0,
    "BF16": 2.0,
    "I16": 2.0,
    "F8_E4M3": 1.0,
    "F8_E5M2": 1.0,
    "I8": 1.0,
    "U8": 1.0,
    "FP8": 1.0,
    "I4": 0.5,
    "U4": 0.5,
    "FP4": 0.5,
    "NF4": 0.5,
}


def parse_hf_repo_id(raw: str) -> str:
    """Extract 'owner/repo' from a Hugging Face repo ID or URL."""
    s = (raw or "").strip()
    if not s:
        raise ValueError("Enter a Hugging Face repo ID or URL (e.g. Qwen/Qwen3-30B-A3B-FP8).")
    s = s.rstrip("/")
    if s.startswith(("http://", "https://")):
        parsed = urllib.parse.urlsplit(s)
        host = (parsed.hostname or "").lower()
        if host not in ("huggingface.co", "www.huggingface.co"):
            raise ValueError("URL must be a huggingface.co model repository link.")
        parts = [p for p in parsed.path.split("/") if p]
        if parts and parts[0] == "models":
            parts = parts[1:]
        if len(parts) < 2:
            raise ValueError("Could not extract 'owner/repo' from Hugging Face URL.")
        repo_id = f"{parts[0]}/{parts[1]}"
    else:
        parts = [p for p in s.split("/") if p]
        if len(parts) != 2:
            raise ValueError("Hugging Face repo ID must be in 'owner/repo' format (e.g. Qwen/Qwen3-32B-FP8).")
        repo_id = f"{parts[0]}/{parts[1]}"

    repo_id = re.sub(r"\.git$", "", repo_id)
    org, name = repo_id.split("/", 1)
    if org in (".", "..") or name in (".", "..") or ".." in repo_id or not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repo_id):
        raise ValueError(f"Invalid Hugging Face repo ID: {repo_id}")
    return repo_id


def _detect_quant_from_text_and_config(repo_id: str, config_json: dict[str, Any]) -> tuple[str, float]:
    """Return (quant_label, approx_bytes_per_param)."""
    qcfg = config_json.get("quantization_config") or {}
    qmethod = str(qcfg.get("quant_method", "")).lower()
    bits = qcfg.get("bits")
    upper = repo_id.upper()

    if "NVFP4" in upper or "FP4" in upper or "fp4" in qmethod:
        return "NVFP4 / FP4", 0.55
    if "FP8" in upper or "fp8" in qmethod or "fbgemm_fp8" in qmethod:
        return "FP8", 1.05
    if "AWQ" in upper or "awq" in qmethod:
        return f"AWQ ({bits or 4}-bit)", (float(bits) / 8.0 if bits else 0.55)
    if "GPTQ" in upper or "gptq" in qmethod:
        return f"GPTQ ({bits or 4}-bit)", (float(bits) / 8.0 if bits else 0.55)
    if "GGUF" in upper:
        return "GGUF", 0.65
    if "INT4" in upper or "Q4" in upper or bits == 4:
        return "INT4 / 4-bit", 0.55
    if "INT8" in upper or "Q8" in upper or bits == 8:
        return "INT8 / 8-bit", 1.05

    dtype = str(config_json.get("torch_dtype") or config_json.get("dtype") or "").lower()
    if "bfloat16" in dtype or "bf16" in dtype:
        return "BF16", 2.0
    if "float16" in dtype or "fp16" in dtype:
        return "FP16", 2.0
    if "float32" in dtype:
        return "FP32", 4.0
    return "BF16 / FP16 (assumed)", 2.0


def _estimate_params_from_name(repo_id: str) -> float:
    """Fallback parameter count in billions parsed from repo name (e.g. '35B', '72B', '8B')."""
    matches = re.findall(r"(?<![A-Za-z0-9])(\d+(?:\.\d+)?)\s*[Bb](?![A-Za-z])", repo_id)
    if not matches:
        return 0.0
    # Prefer the largest number (for MoE like 35B-A3B, 35B is total params)
    return max(float(m) for m in matches)


def build_known_hardware_nodes(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Build hardware target profiles from active cluster + node config plus studio reference nodes."""
    targets: list[dict[str, Any]] = []
    hosts = cfg.get("hosts", {})
    node = cfg.get("node", {})
    hw = node.get("hardware", {})

    spark_hosts: list[tuple[str, dict[str, Any]]] = []
    for hid, h in hosts.items():
        mem = float(h.get("memory_gb", 0) or 0)
        if mem > 0:
            spark_hosts.append((hid, h))
            targets.append({
                "id": f"host_{hid}",
                "host_id": hid,
                "label": f"{h.get('label', hid)} ({int(mem)} GB unified)",
                "total_gb": mem,
                "usable_gb": round(mem * 0.86, 1),  # reserve OS / desktop / unified memory headroom
                "memory_type": "unified",
                "exclusive_groups": [f"{hid}_gpu"],
                "recommended_backend": "llama_swap" if h.get("llama_swap_port") else "vllm_docker",
                "configured": True,
            })

    # If 2+ compute hosts exist, add combined TP=2 cluster entry
    if len(spark_hosts) >= 2:
        total_tp2 = sum(float(h.get("memory_gb", 0) or 0) for _, h in spark_hosts[:2])
        labels = " + ".join(h.get("id", hid) for hid, h in spark_hosts[:2])
        targets.append({
            "id": "cluster_tp2",
            "host_id": spark_hosts[0][0],
            "label": f"2× Cluster TP=2 ({labels} · {int(total_tp2)} GB unified)",
            "total_gb": total_tp2,
            "usable_gb": round(total_tp2 * 0.85, 1),
            "memory_type": "unified_tp2",
            "exclusive_groups": [f"{hid}_gpu" for hid, _ in spark_hosts[:2]],
            "recommended_backend": "vllm_docker",
            "configured": True,
        })

    # Local workstation GPU
    local_vram = float(hw.get("vram_gb", 0) or 0)
    if local_vram > 0:
        gpu_name = hw.get("gpu") or "Local GPU"
        targets.append({
            "id": f"node_{node.get('node_id', 'local')}",
            "host_id": "local",
            "label": f"{node.get('label', 'Local Workstation')} — {gpu_name} ({int(local_vram)} GB VRAM)",
            "total_gb": local_vram,
            "usable_gb": round(local_vram * 0.90, 1),
            "memory_type": "vram",
            "exclusive_groups": ["local_gpu"],
            "recommended_backend": "local_blackwell" if "5090" in gpu_name or "5080" in gpu_name or "Blackwell" in gpu_name else "ollama",
            "configured": True,
        })

    # Registered remote workers from cluster_config.json
    for w in cfg.get("workers", []):
        if not isinstance(w, dict) or not w.get("id"):
            continue
        whw = w.get("hardware") or {}
        wvram = float(whw.get("vram_gb", 0) or 0)
        if wvram > 0:
            wgpu = whw.get("gpu") or "Worker GPU"
            targets.append({
                "id": f"worker_{w['id']}",
                "host_id": w["id"],
                "label": f"{w.get('label', w['id'])} — {wgpu} ({int(wvram)} GB VRAM)",
                "total_gb": wvram,
                "usable_gb": round(wvram * 0.90, 1),
                "memory_type": "vram",
                "exclusive_groups": [f"{w['id']}_gpu"],
                "recommended_backend": "local_blackwell" if "5090" in wgpu or "5080" in wgpu else "ollama",
                "configured": True,
            })

    # Provide a generic 12 GB workstation reference card when no ~12 GB VRAM target is configured
    has_12gb_ref = any(10 <= t["total_gb"] <= 16 and t["memory_type"] == "vram" for t in targets)
    if not has_12gb_ref:
        targets.append({
            "id": "ref_12gb_vram",
            "host_id": "worker_ref",
            "label": "Reference 12 GB GPU Workstation (12 GB VRAM)",
            "total_gb": 12.0,
            "usable_gb": 10.8,
            "memory_type": "vram",
            "exclusive_groups": ["local_gpu"],
            "recommended_backend": "ollama",
            "configured": False,
        })

    return targets


def compute_hardware_fit_matrix(
    *,
    weights_gb: float,
    kv_overhead_gb: float,
    cfg: dict[str, Any],
) -> list[dict[str, Any]]:
    """Compute fit status, headroom, and recommended backend across all known nodes."""
    required_gb = round(weights_gb + kv_overhead_gb, 2)
    targets = build_known_hardware_nodes(cfg)
    results: list[dict[str, Any]] = []

    for t in targets:
        usable = float(t["usable_gb"])
        headroom = round(usable - required_gb, 2)
        if required_gb <= 0:
            fit = "unknown"
            note = "Weight size unavailable — verify safetensors/GGUF files on Hugging Face."
        elif required_gb <= usable * 0.85:
            fit = "optimal"
            note = f"Fits comfortably with ~{headroom:.1f} GB spare for long context / KV cache."
        elif required_gb <= usable:
            fit = "tight"
            note = f"Fits tightly (~{headroom:.1f} GB left); cap max-model-len or use FP8 KV cache."
        else:
            fit = "no_fit"
            deficit = round(required_gb - usable, 1)
            note = f"Exceeds usable memory by ~{deficit:.1f} GB (needs quantization or multi-node TP=2)."

        results.append({
            **t,
            "required_gb": required_gb,
            "headroom_gb": headroom,
            "fit": fit,
            "note": note,
        })

    return results


def inspect_hf_repo(
    repo_input: str,
    cfg: dict[str, Any],
    *,
    fetcher: Callable[[str, dict[str, str] | None, float], tuple[int, Any]] | None = None,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Inspect a Hugging Face model repository via HF Hub API + config.json and compute node VRAM fit."""
    repo_id = parse_hf_repo_id(repo_input)
    fetch_fn = fetcher or (lambda url, headers, t: _default_http_get_json(url, headers=headers, timeout=t))

    headers: dict[str, str] = {}
    hf_token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or ""
    if hf_token.strip():
        headers["Authorization"] = f"Bearer {hf_token.strip()}"

    api_url = f"https://huggingface.co/api/models/{repo_id}?blobs=true"
    code, meta = fetch_fn(api_url, headers, timeout)
    if code == 404:
        raise ValueError(f"Hugging Face repo '{repo_id}' not found (HTTP 404).")
    if code == 401 or code == 403:
        raise ValueError(f"Hugging Face repo '{repo_id}' requires authentication (HTTP {code}; set HF_TOKEN env var).")
    if code != 200 or not isinstance(meta, dict):
        err = meta.get("error", "") if isinstance(meta, dict) else ""
        raise ValueError(f"Could not query Hugging Face API for '{repo_id}' (HTTP {code}): {err}")

    # Fetch config.json (optional — GGUF-only repos may not have config.json)
    cfg_url = f"https://huggingface.co/{repo_id}/resolve/main/config.json"
    cfg_code, model_cfg = fetch_fn(cfg_url, headers, timeout)
    if cfg_code != 200 or not isinstance(model_cfg, dict):
        model_cfg = {}

    siblings = meta.get("siblings") or []
    safetensor_files: list[dict[str, Any]] = []
    gguf_files: list[dict[str, Any]] = []
    bin_files: list[dict[str, Any]] = []

    for s in siblings:
        if not isinstance(s, dict):
            continue
        fname = str(s.get("rfilename") or "")
        size = int(s.get("size") or (s.get("lfs") or {}).get("size") or 0)
        low = fname.lower()
        if low.endswith(".safetensors") and not low.startswith("original/"):
            safetensor_files.append({"name": fname, "size": size})
        elif low.endswith(".gguf"):
            gguf_files.append({"name": fname, "size": size})
        elif low.endswith((".bin", ".pt")) and "pytorch_model" in low:
            bin_files.append({"name": fname, "size": size})

    quant_label, approx_bpp = _detect_quant_from_text_and_config(repo_id, model_cfg)

    # Compute weight footprint in bytes
    weight_bytes = 0
    weight_source = "unknown"
    total_params = 0

    st_info = meta.get("safetensors") or {}
    if isinstance(st_info, dict):
        total_params = int(st_info.get("total") or 0)

    if safetensor_files and sum(f["size"] for f in safetensor_files) > 0:
        weight_bytes = sum(f["size"] for f in safetensor_files)
        weight_source = f"safetensors files ({len(safetensor_files)} shard(s))"
    elif isinstance(st_info, dict) and isinstance(st_info.get("parameters"), dict) and st_info["parameters"]:
        est_bytes = 0.0
        for dtype_key, p_count in st_info["parameters"].items():
            bpp = DTYPE_BYTES.get(str(dtype_key).upper(), approx_bpp)
            est_bytes += float(p_count) * bpp
        weight_bytes = int(est_bytes)
        weight_source = "safetensors parameter metadata"
    elif gguf_files:
        # Group split GGUFs (e.g. model-Q4_K_M-00001-of-00003.gguf) by variant stem so total shard size is accurate
        grouped_gguf: dict[str, dict[str, Any]] = {}
        for f in gguf_files:
            if f["size"] <= 0:
                continue
            stem = re.sub(r"-\d{5}-of-\d{5}\.gguf$", ".gguf", f["name"], flags=re.IGNORECASE)
            rec = grouped_gguf.setdefault(stem, {"name": stem, "size": 0, "shards": 0})
            rec["size"] += f["size"]
            rec["shards"] += 1
        gguf_sorted = sorted(grouped_gguf.values(), key=lambda x: x["size"])
        chosen = next((f for f in gguf_sorted if "q4_k_m" in f["name"].lower()), None)
        if not chosen and gguf_sorted:
            chosen = gguf_sorted[len(gguf_sorted) // 2]
        if chosen:
            weight_bytes = chosen["size"]
            shard_note = f", {chosen['shards']} shards" if chosen["shards"] > 1 else ""
            weight_source = f"GGUF variant ({chosen['name']}{shard_note})"
    elif bin_files and sum(f["size"] for f in bin_files) > 0:
        weight_bytes = sum(f["size"] for f in bin_files)
        weight_source = f"PyTorch weights ({len(bin_files)} file(s))"
    else:
        est_b = _estimate_params_from_name(repo_id)
        if est_b > 0:
            total_params = int(est_b * 1e9)
            weight_bytes = int(est_b * 1e9 * approx_bpp)
            weight_source = f"estimated from name ({est_b:g}B × {quant_label})"

    weights_gb = round(weight_bytes / (1024 ** 3), 2) if weight_bytes > 0 else 0.0

    # Architecture & capabilities extraction
    text_cfg = model_cfg.get("text_config") if isinstance(model_cfg.get("text_config"), dict) else {}
    effective_cfg = {**model_cfg, **text_cfg}

    architectures = model_cfg.get("architectures") or []
    model_type = str(model_cfg.get("model_type") or text_cfg.get("model_type") or "")
    max_ctx = int(
        effective_cfg.get("max_position_embeddings")
        or effective_cfg.get("max_seq_len")
        or effective_cfg.get("seq_length")
        or 0
    )
    num_layers = int(effective_cfg.get("num_hidden_layers") or effective_cfg.get("n_layer") or 0)
    num_experts = int(
        effective_cfg.get("num_experts")
        or effective_cfg.get("num_local_experts")
        or effective_cfg.get("n_routed_experts")
        or 0
    )
    active_experts = int(effective_cfg.get("num_experts_per_tok") or effective_cfg.get("num_selected_experts") or 0)

    tags = [str(t).lower() for t in (meta.get("tags") or [])]
    pipeline_tag = str(meta.get("pipeline_tag") or "").lower()
    arch_str = " ".join(str(a) for a in architectures).lower()
    repo_low = repo_id.lower()

    has_vision = bool(
        model_cfg.get("vision_config")
        or model_cfg.get("visual")
        or model_cfg.get("image_token_id") is not None
        or "image-text-to-text" in pipeline_tag
        or "multimodal" in tags
        or "vision" in tags
        or "vl" in re.split(r"[^a-z0-9]+", repo_low)
        or "vision" in arch_str
        or "vl" in arch_str
    )
    has_tools = bool(
        any("tool" in t or "function-call" in t for t in tags)
        or any(fam in (model_type.lower() + " " + repo_low) for fam in ("qwen", "glm", "llama", "mistral", "devstral", "deepseek", "gemma", "command"))
    )
    has_reasoning = bool(
        any(k in t for t in tags for k in ("reasoning", "thinking"))
        or any(k in repo_low for k in ("-r1", "qwq", "thinking", "reason"))
    )
    is_moe = num_experts > 1 or bool(re.search(r"-a\d+b", repo_low))

    # Runtime + KV-cache overhead heuristic (32K practical working context)
    kv_overhead_gb = round(max(1.5, weights_gb * 0.16 + (num_layers * 0.04 if num_layers else 1.0)), 2) if weights_gb > 0 else 0.0
    fit_matrix = compute_hardware_fit_matrix(weights_gb=weights_gb, kv_overhead_gb=kv_overhead_gb, cfg=cfg)

    # Choose best configured fitting node for wizard prefill
    best_node = next((n for n in fit_matrix if n["configured"] and n["fit"] == "optimal"), None)
    if not best_node:
        best_node = next((n for n in fit_matrix if n["configured"] and n["fit"] == "tight"), None)
    if not best_node and fit_matrix:
        best_node = fit_matrix[0]

    short_name = repo_id.split("/", 1)[1]
    model_slug = slugify_id(short_name, fallback="hf_model")
    rec_backend = best_node["recommended_backend"] if best_node else "vllm_docker"
    if best_node and best_node["host_id"] == "local":
        rec_host = "local"
    elif best_node and best_node["host_id"] in cfg.get("hosts", {}):
        rec_host = best_node["host_id"]
    else:
        rec_host = "lead"
    rec_groups = best_node["exclusive_groups"] if best_node else ["lead_gpu"]

    cap_badges: list[str] = []
    if has_vision:
        cap_badges.append("Vision")
    if has_tools:
        cap_badges.append("Tools")
    if has_reasoning:
        cap_badges.append("Reasoning")
    if is_moe:
        cap_badges.append("MoE")
    if max_ctx:
        cap_badges.append(f"{max_ctx // 1024}K" if max_ctx >= 1024 else str(max_ctx))

    used = collect_used_ports(cfg, cfg.get("node", {}))
    next_port = suggest_next_free_port({r["port"] for r in used["local"]} | {r["port"] for r in used["remote"]}, start=8011)

    prefill_adapter: dict[str, Any] = {}
    prefill_health = ""
    t_local = 0
    t_remote = 0
    if rec_backend == "llama_swap":
        prefill_adapter = {"llama_swap_model": model_slug, "container_name": f"vllm-{model_slug}", "poll_timeout_secs": 360}
        host_obj = cfg.get("hosts", {}).get(rec_host, {})
        lead_ip = host_obj.get("ip", "127.0.0.1")
        ls_port = int(host_obj.get("llama_swap_port", 8080) or 8080)
        prefill_health = f"http://{lead_ip}:{ls_port}/health"
    elif rec_backend in ("vllm_docker", "sglang_docker"):
        t_local = next_port
        t_remote = next_port
        prefill_adapter = {
            "container_name": f"vllm-{model_slug}",
            "start_cmd": f"docker start vllm-{model_slug}",
            "stop_cmd": f"docker stop vllm-{model_slug}",
            "poll_timeout_secs": 600,
        }
        prefill_health = f"http://127.0.0.1:{next_port}/health"
    elif rec_backend == "ollama":
        prefill_adapter = {"base_url": "http://127.0.0.1:11434", "ollama_model": model_slug}
        prefill_health = "http://127.0.0.1:11434/api/tags"
    elif rec_backend == "local_blackwell":
        prefill_adapter = {"start_cmd": "", "poll_timeout_secs": 180}
        prefill_health = f"http://127.0.0.1:{next_port}/health"

    wizard_prefill = {
        "id": model_slug,
        "label": f"{short_name} ({' · '.join(cap_badges)})" if cap_badges else short_name,
        "backend": rec_backend,
        "host_id": rec_host,
        "exclusive_groups": rec_groups,
        "opencode_model": f"studio-{rec_host}/{model_slug}" if rec_host != "local" else f"local/{model_slug}",
        "openwebui_preset_suffix": model_slug,
        "tunnel_local_port": t_local,
        "tunnel_remote_port": t_remote,
        "health_url": prefill_health,
        "adapter_config": prefill_adapter,
        "hf_repo": repo_id,
        "notes": f"HF: {repo_id} · Weights: ~{weights_gb:.1f} GB ({quant_label}), Est. Runtime: ~{weights_gb + kv_overhead_gb:.1f} GB.",
    }

    license_val = ""
    card_data = meta.get("cardData") or {}
    if isinstance(card_data, dict):
        lic = card_data.get("license")
        license_val = ", ".join(lic) if isinstance(lic, list) else str(lic or "")
    if not license_val:
        for t in tags:
            if t.startswith("license:"):
                license_val = t.split(":", 1)[1]
                break

    return {
        "repo_id": repo_id,
        "url": f"https://huggingface.co/{repo_id}",
        "gated": bool(meta.get("gated")),
        "private": bool(meta.get("private")),
        "downloads": int(meta.get("downloads") or 0),
        "likes": int(meta.get("likes") or 0),
        "license": license_val,
        "pipeline_tag": pipeline_tag,
        "architecture": {
            "architectures": architectures,
            "model_type": model_type,
            "num_layers": num_layers,
            "max_context": max_ctx,
            "is_moe": is_moe,
            "num_experts": num_experts,
            "active_experts": active_experts,
            "quantization": quant_label,
        },
        "capabilities": {
            "vision": has_vision,
            "tool_calling": has_tools,
            "reasoning": has_reasoning,
            "moe": is_moe,
        },
        "footprint": {
            "total_params": total_params,
            "total_params_b": round(total_params / 1e9, 2) if total_params else 0.0,
            "weight_bytes": weight_bytes,
            "weights_gb": weights_gb,
            "kv_overhead_gb": kv_overhead_gb,
            "total_required_gb": round(weights_gb + kv_overhead_gb, 2),
            "source": weight_source,
            "gguf_variants": [
                {"name": f["name"], "size_gb": round(f["size"] / (1024 ** 3), 2)}
                for f in sorted(gguf_files, key=lambda x: x["size"])[:10]
            ],
        },
        "fit_matrix": fit_matrix,
        "recommended_node": best_node,
        "wizard_prefill": wizard_prefill,
    }


# --- GitHub Repo Inspector (for Tier 2 MCP / Custom App Onboarding) ---

def parse_github_repo(raw: str) -> str:
    s = (raw or "").strip().rstrip("/")
    if not s:
        raise ValueError("Enter a GitHub repository URL or owner/repo.")
    if s.startswith(("http://", "https://")):
        parsed = urllib.parse.urlsplit(s)
        host = (parsed.hostname or "").lower()
        if host not in ("github.com", "www.github.com"):
            raise ValueError("URL must be a github.com repository link.")
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) < 2:
            raise ValueError("Could not extract 'owner/repo' from GitHub URL.")
        repo = f"{parts[0]}/{parts[1]}"
    else:
        parts = [p for p in s.split("/") if p]
        if len(parts) != 2:
            raise ValueError("GitHub repo must be in 'owner/repo' format.")
        repo = f"{parts[0]}/{parts[1]}"
    repo = re.sub(r"\.git$", "", repo)
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", "..") or ".." in repo or not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repo):
        raise ValueError(f"Invalid GitHub repo identifier: '{repo}'.")
    return repo


def inspect_github_repo(
    repo_input: str,
    *,
    fetcher: Callable[[str, dict[str, str] | None, float], tuple[int, Any]] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    repo = parse_github_repo(repo_input)
    fetch_fn = fetcher or (lambda url, headers, t: _default_http_get_json(url, headers=headers, timeout=t))
    headers = {"Accept": "application/vnd.github+json"}
    gh_token = os.environ.get("GITHUB_TOKEN") or ""
    if gh_token.strip():
        headers["Authorization"] = f"Bearer {gh_token.strip()}"

    code, data = fetch_fn(f"https://api.github.com/repos/{repo}", headers, timeout)
    if code != 200 or not isinstance(data, dict):
        err = data.get("error", "") if isinstance(data, dict) else ""
        raise ValueError(f"Could not fetch GitHub repo '{repo}' (HTTP {code}): {err}")

    return {
        "repo": repo,
        "url": data.get("html_url") or f"https://github.com/{repo}",
        "description": data.get("description") or "",
        "language": data.get("language") or "",
        "stars": int(data.get("stargazers_count") or 0),
        "default_branch": data.get("default_branch") or "main",
        "topics": list(data.get("topics") or []),
        "license": (data.get("license") or {}).get("spdx_id", "") if isinstance(data.get("license"), dict) else "",
    }


# --- Tier 2: AI Integration Assistant Prompt Builder & Patch Validator ---

def build_ai_integration_prompt(
    cfg: dict[str, Any],
    *,
    goal_kind: str = "model",
    user_notes: str = "",
    hf_report: dict[str, Any] | None = None,
    github_report: dict[str, Any] | None = None,
) -> str:
    """Generate a reviewable Tier 2 AI Integration prompt with hardware context, schema, and safety guardrails."""
    today = time.strftime("%Y-%m-%d")
    node = cfg.get("node", {})
    hw = node.get("hardware", {})
    hosts = cfg.get("hosts", {})
    assistant = normalize_assistant_settings(cfg.get("assistant"))
    used = collect_used_ports(cfg, node)
    used_local_str = ", ".join(f":{r['port']} ({r['owner_id']})" for r in sorted(used["local"], key=lambda x: x["port"]))
    used_remote_str = ", ".join(f":{r['port']} ({r['owner_id']})" for r in sorted(used["remote"], key=lambda x: x["port"]))

    lines: list[str] = [
        f"# Studio Control Center v2 — Tier 2 AI Integration Request ({goal_kind.upper()})",
        "",
        "## Configured Control Center Assistant",
        f"- **Provider Mode:** `{assistant['provider']}`",
        f"- **Studio Model:** `{assistant['studio_model_id']}` (Cloud fallback: `{assistant['fallback_when_offline']}`)",
        "",
        "## Studio Hardware & Compute Inventory",
        f"- **Local Node:** {node.get('label', node.get('node_id', 'local'))} ({node.get('os', '')}; GPU: {hw.get('gpu', 'unknown')}, VRAM: {hw.get('vram_gb', '?')} GB, RAM: {hw.get('ram_gb', '?')} GB)",
    ]
    for hid, h in hosts.items():
        lines.append(
            f"- **Host `{hid}`:** {h.get('label', hid)} (`ssh {h.get('ssh_alias', '')}`, IP `{h.get('ip', '')}`, "
            f"Memory: {h.get('memory_gb', '?')} GB, llama-swap: :{h.get('llama_swap_port', 'n/a')})"
        )
    lines.append(f"- **Used Local Ports:** {used_local_str or 'none'}")
    lines.append(f"- **Used Remote Ports:** {used_remote_str or 'none'}")

    if hf_report:
        fp = hf_report.get("footprint") or {}
        arch = hf_report.get("architecture") or {}
        caps = hf_report.get("capabilities") or {}
        lines.extend([
            "",
            "## Inspected Hugging Face Model",
            f"- **Repo:** `{hf_report.get('repo_id')}` ({hf_report.get('url')})",
            f"- **Weights / Runtime Est.:** {fp.get('weights_gb', '?')} GB weights + {fp.get('kv_overhead_gb', '?')} GB KV/runtime = **{fp.get('total_required_gb', '?')} GB** ({fp.get('source', '')})",
            f"- **Architecture:** `{arch.get('model_type', '')}` {arch.get('architectures', [])} · Quant: `{arch.get('quantization', '')}` · Max Context: `{arch.get('max_context', '?')}`",
            f"- **Capabilities:** Vision={caps.get('vision')}, Tools={caps.get('tool_calling')}, Reasoning={caps.get('reasoning')}, MoE={caps.get('moe')}",
            "- **Node Fit Summary:**",
        ])
        for fit in hf_report.get("fit_matrix", []):
            lines.append(f"  - `{fit['label']}` → **{fit['fit'].upper()}** ({fit['note']})")

    if github_report:
        lines.extend([
            "",
            "## Inspected GitHub Repository (MCP / App Integration)",
            f"- **Repo:** `{github_report.get('repo')}` ({github_report.get('url')})",
            f"- **Description:** {github_report.get('description') or 'n/a'}",
            f"- **Language / License:** {github_report.get('language') or 'unknown'} / {github_report.get('license') or 'unknown'} (★ {github_report.get('stars', 0)})",
            f"- **Topics:** {', '.join(github_report.get('topics') or []) or 'none'}",
        ])

    if user_notes.strip():
        lines.extend(["", "## User Integration Goal / Notes", user_notes.strip()])

    lines.extend([
        "",
        "## Requested Deliverable (Reviewable Config Patch + Setup Checklist)",
        "1. Provide a concise **setup checklist** (exact container / SM121 / vLLM / llama-swap flags, or MCP install commands, plus any required `opencode.<app>.json` template).",
        "2. Output a single clean ```json fenced block containing a valid Studio Control Center v2 config patch (which I can paste into **Apply AI Config Patch**) matching this schema:",
        "```json",
        json.dumps(
            {
                "models": [
                    {
                        "id": "example_model_id",
                        "label": "Human Readable Label",
                        "backend": "llama_swap | vllm_docker | sglang_docker | ollama | openai_compatible | local_blackwell",
                        "host_id": "lead",
                        "exclusive_groups": ["lead_gpu"],
                        "opencode_model": "studio-lead/example-model",
                        "openwebui_preset_suffix": "example-model",
                        "tunnel_local_port": 0,
                        "tunnel_remote_port": 0,
                        "health_url": "http://127.0.0.1:8080/health",
                        "adapter_config": {"llama_swap_model": "example-model"},
                        "notes": "Short operational notes",
                    }
                ],
                "environments": [],
                "interfaces": [],
            },
            indent=2,
        ),
        "```",
        "   - Pick ONLY unused ports (do not collide with the used ports listed above).",
        "",
        "## Mandatory Safety Guardrails",
        "1. **Ask for explicit human confirmation** before mutating `ufw`, Open WebUI's `webui.db`, or `llama-swap/config.yaml`.",
        f"2. **Create a mandatory `.bak-{today}` backup** immediately before modifying any protected system file.",
        "3. **Never write or print raw API keys, tokens, or passwords** into config patches, scripts, or logs (use `{env:VAR_NAME}` references only).",
    ])
    return "\n".join(lines) + "\n"


def extract_json_from_text(raw_text: str) -> dict[str, Any]:
    """Extract a Studio config patch JSON object from plain JSON or multi-block Markdown text."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Paste a JSON config patch first.")

    patch_keys = {"models", "environments", "interfaces", "backend", "bridge_mode", "app_kind"}
    fenced_blocks = list(re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE))
    if fenced_blocks:
        parsed_objs: list[dict[str, Any]] = []
        last_err: Exception | None = None
        for m in fenced_blocks:
            try:
                obj = json.loads(m.group(1))
                if isinstance(obj, dict):
                    parsed_objs.append(obj)
            except json.JSONDecodeError as exc:
                last_err = exc
        # Prefer the fenced block that looks like a Studio Control Center patch (not e.g. opencode.json)
        for obj in parsed_objs:
            if set(obj.keys()) & patch_keys:
                return obj
        if parsed_objs:
            return parsed_objs[0]
        if last_err:
            raise ValueError(f"Could not parse JSON patch: {last_err}") from last_err

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Could not parse JSON patch: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Config patch must be a JSON object.")
    return parsed


def validate_ai_config_patch(
    patch_obj: dict[str, Any],
    cluster: dict[str, Any],
    node: dict[str, Any],
    *,
    allow_update: bool = False,
) -> dict[str, Any]:
    """Validate a multi-item AI-proposed config patch against schemas and port collisions."""
    work_cluster = copy.deepcopy(cluster)
    work_node = copy.deepcopy(node)

    models_in: list[dict[str, Any]] = []
    envs_in: list[dict[str, Any]] = []
    ifaces_in: list[dict[str, Any]] = []

    if any(k in patch_obj for k in ("models", "environments", "interfaces")):
        if isinstance(patch_obj.get("models"), list):
            models_in = [m for m in patch_obj["models"] if isinstance(m, dict)]
        if isinstance(patch_obj.get("environments"), list):
            envs_in = [e for e in patch_obj["environments"] if isinstance(e, dict)]
        if isinstance(patch_obj.get("interfaces"), list):
            ifaces_in = [i for i in patch_obj["interfaces"] if isinstance(i, dict)]
    elif "backend" in patch_obj:
        models_in = [patch_obj]
    elif "bridge_mode" in patch_obj or "app_kind" in patch_obj:
        envs_in = [patch_obj]
    elif "id" in patch_obj and "label" in patch_obj:
        ifaces_in = [patch_obj]
    else:
        return {
            "valid": False,
            "errors": ["Unrecognized patch format. Provide {'models': [...], 'environments': [...], 'interfaces': [...]} or a single model/environment/interface object."],
            "warnings": [],
            "models": [],
            "environments": [],
            "interfaces": [],
        }

    errors: list[str] = []
    warnings: list[str] = []
    ready_models: list[dict[str, Any]] = []
    ready_envs: list[dict[str, Any]] = []
    ready_ifaces: list[dict[str, Any]] = []

    for m in models_in:
        res = build_and_validate_model(m, work_cluster, work_node, allow_update=allow_update)
        errors.extend([f"[Model {m.get('id', '?')}] {e}" for e in res["errors"]])
        warnings.extend([f"[Model {m.get('id', '?')}] {w}" for w in res["warnings"]])
        if res["valid"]:
            ready_models.append(res["entry"])
            # Register in working copy so subsequent patch items detect intra-patch collisions
            work_cluster["models"] = [x for x in work_cluster.get("models", []) if x.get("id") != res["entry"]["id"]] + [res["entry"]]

    for e in envs_in:
        res = build_and_validate_environment(e, work_cluster, work_node, allow_update=allow_update)
        errors.extend([f"[Environment {e.get('id', '?')}] {err}" for err in res["errors"]])
        warnings.extend([f"[Environment {e.get('id', '?')}] {w}" for w in res["warnings"]])
        if res["valid"]:
            ready_envs.append({
                "entry": res["entry"],
                "local_override": res["local_override"],
                "url_entry": res["url_entry"],
            })
            work_cluster["environments"] = [x for x in work_cluster.get("environments", []) if x.get("id") != res["entry"]["id"]] + [res["entry"]]

    for i in ifaces_in:
        res = build_and_validate_interface(i, work_cluster, allow_update=allow_update)
        errors.extend([f"[Interface {i.get('id', '?')}] {err}" for err in res["errors"]])
        warnings.extend([f"[Interface {i.get('id', '?')}] {w}" for w in res["warnings"]])
        if res["valid"]:
            ready_ifaces.append(res["entry"])
            work_cluster["interfaces"] = [x for x in work_cluster.get("interfaces", []) if x.get("id") != res["entry"]["id"]] + [res["entry"]]

    if not (models_in or envs_in or ifaces_in):
        errors.append("Patch contains no models, environments, or interfaces to add.")

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "models": ready_models,
        "environments": ready_envs,
        "interfaces": ready_ifaces,
    }


def evaluate_assistant_status(cfg: dict[str, Any], status_snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """Summarize the configured Control Center Assistant provider and whether cloud env var is set."""
    settings = normalize_assistant_settings(cfg.get("assistant"))
    studio_models = [m for m in cfg.get("models", []) if m.get("backend") != "noop"]
    chosen_studio = next((m for m in studio_models if m.get("id") == settings["studio_model_id"]), None)
    if chosen_studio is None and not settings["studio_model_id"] and studio_models:
        chosen_studio = studio_models[0]
    key_env = settings.get("cloud_api_key_env", "")
    key_env_present = bool(key_env and os.environ.get(key_env))

    lead_state = (status_snapshot or {}).get("lead_state", "unknown")
    compute_online = lead_state not in ("offline", "unknown", "")

    if settings["provider"] == "active_studio_model":
        primary_ref = chosen_studio["label"] if chosen_studio else (settings["studio_model_id"] or "unconfigured")
        if compute_online:
            active_summary = f"Active Studio Model: {primary_ref}"
        else:
            active_summary = (
                f"Compute host offline — falling back to {settings['fallback_when_offline'].upper()} "
                f"(primary: {settings['studio_model_id'] or primary_ref})"
            )
    elif settings["provider"] == "antigravity":
        active_summary = "Online / Cloud Agent: Antigravity (PROMPT.md + clipboard / agy CLI)"
    else:
        active_summary = (
            f"Cloud API ({settings['cloud_preset']}: {settings['cloud_model'] or 'unset'}) — "
            + (f"env `{key_env}` detected" if key_env_present else f"env `{key_env or 'not set'}` missing")
        )

    return {
        "settings": settings,
        "active_summary": active_summary,
        "compute_online": compute_online,
        "sparks_online": compute_online,
        "cloud_api_key_env_present": key_env_present,
        "studio_model_exists": chosen_studio is not None,
    }
