"""Phase 5: Multi-PC Master / Worker Networking, Wake-on-LAN, SSH-brokered / Tailscale
transport, token-authenticated worker HTTP client, and Open WebUI reverse-bridge port arbitration.
"""

from __future__ import annotations

import copy
import ipaddress
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .config_store import normalize_worker_profile
from .onboarding import ID_SLUG_RE
from .probes import NO_WINDOW, ssh_run

MAC_HEX_RE = re.compile(r"^[0-9A-Fa-f]{12}$")


# --- Wake-on-LAN (Magic Packet) ---

def normalize_mac(raw_mac: str) -> str:
    """Validate and normalize a MAC address to 'AA:BB:CC:DD:EE:FF'."""
    cleaned = re.sub(r"[:\-\.\s]", "", (raw_mac or "").strip())
    if not MAC_HEX_RE.match(cleaned):
        raise ValueError(f"Invalid MAC address '{raw_mac}' (expected 6 hex bytes like AA:BB:CC:DD:EE:FF).")
    upper = cleaned.upper()
    return ":".join(upper[i : i + 2] for i in range(0, 12, 2))


def build_wol_magic_packet(raw_mac: str) -> bytes:
    """Construct the standard 102-byte Wake-on-LAN magic packet (6x 0xFF + 16x MAC)."""
    norm = normalize_mac(raw_mac)
    mac_bytes = bytes.fromhex(norm.replace(":", ""))
    return b"\xff" * 6 + mac_bytes * 16


def validate_ipv4_broadcast(raw_ip: str) -> str:
    """Validate an IPv4 broadcast address strictly to prevent command/script injection."""
    cleaned = (raw_ip or "255.255.255.255").strip()
    try:
        return str(ipaddress.IPv4Address(cleaned))
    except ipaddress.AddressValueError as exc:
        raise ValueError(f"Invalid IPv4 broadcast address '{raw_ip}'.") from exc


def send_wol_packet(
    raw_mac: str,
    *,
    broadcast: str = "255.255.255.255",
    port: int = 9,
    relay_ssh_alias: str = "",
    ssh_exec: Callable[[str, str, int], tuple[int, str]] = ssh_run,
) -> dict[str, Any]:
    """Send a Wake-on-LAN UDP magic packet locally or relayed via a Linux cluster host over SSH."""
    norm_mac = normalize_mac(raw_mac)
    bcast = validate_ipv4_broadcast(broadcast)
    udp_port = int(port or 9)
    if not (1 <= udp_port <= 65535):
        raise ValueError(f"Invalid WoL UDP port {udp_port} (expected 1-65535).")
    packet = build_wol_magic_packet(norm_mac)

    if relay_ssh_alias.strip():
        alias = relay_ssh_alias.strip()
        if alias.startswith("-"):
            raise ValueError(f"Invalid SSH relay host alias '{alias}'.")
        hex_mac = norm_mac.replace(":", "")
        py_cmd = (
            "python3 -c \""
            "import socket; "
            f"pkt=b'\\xff'*6 + bytes.fromhex('{hex_mac}')*16; "
            "s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM); "
            "s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1); "
            f"s.sendto(pkt, ('{bcast}', {udp_port})); s.close(); print('WOL_SENT')\""
        )
        rc, out = ssh_exec(alias, py_cmd, 8)
        if rc != 0 or "WOL_SENT" not in out:
            raise RuntimeError(f"SSH WoL relay on {alias} failed: {out or f'rc={rc}'}")
        return {
            "sent": True,
            "mac": norm_mac,
            "broadcast": bcast,
            "port": udp_port,
            "via": f"ssh:{alias}",
            "packet_bytes": len(packet),
        }

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (bcast, udp_port))
    finally:
        sock.close()

    return {
        "sent": True,
        "mac": norm_mac,
        "broadcast": bcast,
        "port": udp_port,
        "via": "local_udp",
        "packet_bytes": len(packet),
    }


# --- Worker Transport & Authenticated HTTP Client ---

def resolve_worker_base_url(worker: dict[str, Any]) -> str:
    """Resolve the HTTP base URL the Master uses to contact a worker agent."""
    transport = worker.get("transport", "ssh_broker")
    if transport == "ssh_broker":
        local_port = int(worker.get("broker_local_port") or worker.get("broker_remote_port") or 8775)
        return f"http://127.0.0.1:{local_port}"
    url = str(worker.get("endpoint_url", "")).strip().rstrip("/")
    return url


def _read_windows_registry_env(env_name: str) -> str:
    """Fallback on Windows: read persistent User/Machine env var from registry if process env is stale."""
    if os.name != "nt" or not env_name:
        return ""
    try:
        import winreg
    except ImportError:
        return ""
    roots = (
        (winreg.HKEY_CURRENT_USER, r"Environment"),
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    )
    for hive, subkey in roots:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                val, _ = winreg.QueryValueEx(key, env_name)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        except OSError:
            continue
    return ""


def resolve_worker_token(worker: dict[str, Any]) -> str:
    """Read the worker bearer token from the configured OS environment variable (never stored on disk)."""
    env_name = str(worker.get("token_env", "STUDIO_WORKER_TOKEN")).strip()
    if not env_name:
        return ""
    val = os.environ.get(env_name, "").strip()
    if val:
        return val
    return _read_windows_registry_env(env_name)


def worker_http_request(
    base_url: str,
    method: str,
    path: str,
    *,
    token: str = "",
    payload: dict[str, Any] | None = None,
    timeout: float = 4.0,
) -> dict[str, Any]:
    """Perform a direct (proxy-bypassed) token-authenticated JSON request to a worker agent."""
    if not base_url:
        return {"ok": False, "status": 0, "data": {}, "error": "Worker endpoint URL is not configured."}
    url = base_url.rstrip("/") + "/" + path.lstrip("/")
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["X-Studio-Token"] = token
    data_bytes: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return {"ok": True, "status": resp.status, "data": parsed, "error": ""}
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
            err_obj = json.loads(body)
            err_msg = err_obj.get("error") or body
        except Exception:
            err_msg = body or str(exc)
        return {"ok": False, "status": exc.code, "data": {}, "error": str(err_msg)}
    except Exception as exc:
        return {"ok": False, "status": 0, "data": {}, "error": str(exc)}


# --- Open WebUI Reverse-Bridge Port Arbitration ---

class PortArbitrator:
    """Arbitrates Open WebUI reverse-tunnel remote ports across Master + Worker PCs
    so primary and secondary workstations never collide on 172.17.0.1:8005-8008.
    """

    def __init__(self, lease_path: Path):
        self.lease_path = Path(lease_path)
        self._lock = threading.RLock()

    def _read_raw(self, default_owner_id: str = "local", default_owner_label: str = "Local Master") -> dict[str, Any]:
        with self._lock:
            if self.lease_path.exists():
                try:
                    data = json.loads(self.lease_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data.get("primary_owner_node_id"):
                        return data
                except (OSError, json.JSONDecodeError):
                    pass
            return {
                "schema_version": 1,
                "primary_owner_node_id": default_owner_id,
                "primary_owner_label": default_owner_label,
                "updated_at": "",
            }

    def _write_raw(self, data: dict[str, Any]) -> None:
        with self._lock:
            self.lease_path.parent.mkdir(parents=True, exist_ok=True)
            text = json.dumps(data, indent=2) + "\n"
            tmp = self.lease_path.with_name(f"{self.lease_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                tmp.write_text(text, encoding="utf-8")
                tmp.replace(self.lease_path)
            except OSError:
                self.lease_path.write_text(text, encoding="utf-8")
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass

    def get_lease(self, cfg: dict[str, Any]) -> dict[str, Any]:
        node = cfg.get("node", {})
        return self._read_raw(
            default_owner_id=node.get("node_id", "local"),
            default_owner_label=node.get("label", "Local Master"),
        )

    def acquire_primary_lease(self, node_id: str, node_label: str, cfg: dict[str, Any]) -> dict[str, Any]:
        cur = self.get_lease(cfg)
        prev_id = cur.get("primary_owner_node_id", "")
        prev_label = cur.get("primary_owner_label", "")
        updated = {
            "schema_version": 1,
            "primary_owner_node_id": node_id,
            "primary_owner_label": node_label,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        self._write_raw(updated)
        return {
            "previous_owner_id": prev_id,
            "previous_owner_label": prev_label,
            "primary_owner_node_id": node_id,
            "primary_owner_label": node_label,
            "transferred": prev_id != node_id,
            "lease": updated,
        }

    def compute_port_map(self, cfg: dict[str, Any]) -> dict[str, Any]:
        """Compute reverse-tunnel port allocations and detect any collisions across Master & workers."""
        base_ports = sorted({
            int(e.get("remote_port", 0) or 0)
            for e in cfg.get("environments", [])
            if e.get("bridge_mode") in ("mcpo", "streamable_http") and int(e.get("remote_port", 0) or 0) > 0
        })
        if not base_ports:
            base_ports = [8005, 8006, 8007, 8008]

        lease = self.get_lease(cfg)
        node = cfg.get("node", {})
        master_id = node.get("node_id", "local")
        master_label = node.get("label", "Local Master")
        master_offset = int(node.get("ports", {}).get("reverse_tunnel_offset", 0) or 0)

        nodes_map: list[dict[str, Any]] = [
            {
                "node_id": master_id,
                "label": master_label,
                "role": "master",
                "arbitration": "shared_primary" if master_offset == 0 else "dedicated_offset",
                "offset": master_offset,
                "ports": [p + master_offset for p in base_ports],
                "owns_primary_lease": lease["primary_owner_node_id"] == master_id,
            }
        ]

        for w in cfg.get("workers", []):
            arb = w.get("bridge_arbitration", "dedicated_offset")
            offset = 0 if arb == "shared_primary" else int(w.get("reverse_tunnel_offset", 100) or 0)
            nodes_map.append({
                "node_id": w["id"],
                "label": w.get("label", w["id"]),
                "role": "worker",
                "arbitration": arb,
                "offset": offset,
                "ports": [p + offset for p in base_ports],
                "owns_primary_lease": lease["primary_owner_node_id"] == w["id"],
            })

        # Detect unintended collisions between dedicated-offset nodes (shared_primary is governed by lease)
        port_owners: dict[int, list[dict[str, Any]]] = {}
        for rec in nodes_map:
            if rec["arbitration"] == "shared_primary" and not rec["owns_primary_lease"]:
                continue
            for p in rec["ports"]:
                port_owners.setdefault(p, []).append(rec)

        conflicts: list[dict[str, Any]] = []
        for p, owners in sorted(port_owners.items()):
            if len(owners) > 1:
                conflicts.append({
                    "port": p,
                    "nodes": [o["node_id"] for o in owners],
                    "message": f"Remote port 172.17.0.1:{p} overlaps across {', '.join(o['label'] for o in owners)}.",
                })

        return {
            "base_ports": base_ports,
            "lease": lease,
            "nodes": nodes_map,
            "conflicts": conflicts,
            "healthy": not conflicts,
        }


# --- Worker Validation & Agent Setup Command Generator ---

def validate_worker_profile(
    raw: dict[str, Any],
    cluster: dict[str, Any],
    node: dict[str, Any],
    *,
    allow_update: bool = False,
) -> dict[str, Any]:
    """Validate a remote worker profile, MAC address, transport, and port offset."""
    errors: list[str] = []
    warnings: list[str] = []

    profile = normalize_worker_profile(raw)
    wid = profile["id"]
    if not wid:
        errors.append("Worker 'id' is required (e.g. worker-gpu-node).")
    elif not ID_SLUG_RE.match(wid):
        errors.append(f"Worker 'id' ('{wid}') must match [a-z0-9][a-z0-9_-]*.")

    if not profile["label"]:
        errors.append("Worker 'label' is required.")

    existing_ids = {w.get("id") for w in cluster.get("workers", []) if isinstance(w, dict)}
    if wid and wid in existing_ids and not allow_update:
        errors.append(f"Worker '{wid}' already exists. Enable overwrite to update it.")

    mac = profile["wol"]["mac"]
    if mac:
        try:
            profile["wol"]["mac"] = normalize_mac(mac)
        except ValueError as exc:
            errors.append(str(exc))
    else:
        warnings.append("No Wake-on-LAN MAC address configured yet (Wake PC button will require a MAC).")

    try:
        profile["wol"]["broadcast"] = validate_ipv4_broadcast(profile["wol"].get("broadcast", "255.255.255.255"))
    except ValueError as exc:
        errors.append(str(exc))
    wol_port = int(profile["wol"].get("port", 9) or 9)
    if not (1 <= wol_port <= 65535):
        errors.append(f"WoL UDP port must be 1-65535 (got {wol_port}).")

    if profile["transport"] in ("tailscale", "direct"):
        ep = profile["endpoint_url"]
        if not ep or not ep.startswith(("http://", "https://")):
            errors.append(f"Transport '{profile['transport']}' requires an 'endpoint_url' starting with http:// or https://.")
    else:
        if not profile["broker_ssh_alias"] or profile["broker_ssh_alias"].startswith("-"):
            errors.append("Transport 'ssh_broker' requires a valid 'broker_ssh_alias' (e.g. my-linux-host).")
        for fld in ("broker_remote_port", "broker_local_port", "agent_port"):
            val = profile[fld]
            if val < 1024 or val > 65535:
                errors.append(f"'{fld}' must be between 1024 and 65535 (got {val}).")
        for other in cluster.get("workers", []):
            if not isinstance(other, dict) or other.get("id") == wid:
                continue
            if other.get("transport", "ssh_broker") == "ssh_broker":
                if int(other.get("broker_local_port", 0) or 0) == profile["broker_local_port"]:
                    errors.append(
                        f"broker_local_port ({profile['broker_local_port']}) collides with worker '{other.get('id')}'."
                    )

    # Check actual reverse-tunnel port-set overlap against Master and other workers
    base_ports = sorted({
        int(e.get("remote_port", 0) or 0)
        for e in cluster.get("environments", [])
        if e.get("bridge_mode") in ("mcpo", "streamable_http") and int(e.get("remote_port", 0) or 0) > 0
    }) or [8005, 8006, 8007, 8008]

    if profile["bridge_arbitration"] == "dedicated_offset":
        cand_offset = int(profile["reverse_tunnel_offset"])
        cand_ports = {p + cand_offset for p in base_ports}
        if any(p < 1024 or p > 65535 for p in cand_ports):
            errors.append(f"reverse_tunnel_offset ({cand_offset}) produces out-of-range ports (must stay within 1024-65535).")

        master_offset = int(node.get("ports", {}).get("reverse_tunnel_offset", 0) or 0)
        master_ports = {p + master_offset for p in base_ports}
        if cand_ports & master_ports:
            errors.append(
                f"reverse_tunnel_offset ({cand_offset}) collides with Master ports ({sorted(cand_ports & master_ports)}). "
                "Use +100 (8105-8108) or switch bridge_arbitration to 'shared_primary'."
            )
        for other in cluster.get("workers", []):
            if not isinstance(other, dict) or other.get("id") == wid:
                continue
            if other.get("bridge_arbitration", "dedicated_offset") == "dedicated_offset":
                other_offset = int(other.get("reverse_tunnel_offset", 100) or 0)
                other_ports = {p + other_offset for p in base_ports}
                if cand_ports & other_ports:
                    errors.append(
                        f"reverse_tunnel_offset ({cand_offset}) collides with worker '{other.get('id')}' on ports {sorted(cand_ports & other_ports)}."
                    )

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "entry": profile,
    }


def build_worker_agent_commands(worker: dict[str, Any]) -> dict[str, str]:
    """Generate copy-pasteable Windows PowerShell & POSIX commands to run this PC in --agent mode."""
    p = normalize_worker_profile(worker)
    token_env = p["token_env"] or "STUDIO_WORKER_TOKEN"
    agent_port = p["agent_port"]

    if p["transport"] == "ssh_broker":
        broker_flags = f"--broker-ssh {p['broker_ssh_alias']} --broker-remote-port {p['broker_remote_port']}"
        bind_host = "127.0.0.1"
    else:
        bind_host = "<TAILSCALE_IP>" if p["transport"] == "tailscale" else "127.0.0.1"
        broker_flags = ""

    win_cmd = (
        f"$env:{token_env} = '<SET_SHARED_SECRET_TOKEN>'; "
        f"python .\\run_studio_v2.py --agent --bind {bind_host} --port {agent_port} "
        f"--token-env {token_env} {broker_flags}"
    ).strip()

    posix_cmd = (
        f"export {token_env}='<SET_SHARED_SECRET_TOKEN>' && "
        f"python3 ./run_studio_v2.py --agent --bind {bind_host} --port {agent_port} "
        f"--token-env {token_env} {broker_flags}"
    ).strip()

    master_env_hint = f"$env:{token_env} = '<SAME_SHARED_SECRET_TOKEN>'"
    return {
        "windows_powershell": win_cmd,
        "posix_bash": posix_cmd,
        "master_env_hint": master_env_hint,
        "transport": p["transport"],
    }


def execute_local_power_action(action: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Gracefully trigger local OS sleep or shutdown (used by --agent on worker nodes)."""
    act = (action or "").strip().lower()
    if act not in ("sleep", "shutdown"):
        raise ValueError(f"Unsupported power action '{action}' (expected 'sleep' or 'shutdown').")

    if os.name == "nt":
        if act == "sleep":
            # Use WinForms Application.SetSuspendState (proper S3 sleep, avoids broken rundll32 ABI hibernate bug)
            cmd = [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                "Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.Application]::SetSuspendState('Suspend', $false, $false)",
            ]
        else:
            cmd = ["shutdown", "/s", "/t", "5", "/c", "Studio Control Center Master requested graceful worker shutdown"]
    else:
        if act == "sleep":
            cmd = ["systemctl", "suspend"]
        else:
            cmd = ["sudo", "-n", "/usr/sbin/poweroff"]

    if not dry_run:
        kwargs: dict[str, Any] = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            kwargs["creationflags"] = NO_WINDOW
        subprocess.Popen(cmd, **kwargs)

    return {"ok": True, "action": act, "command": " ".join(cmd), "dry_run": dry_run}
