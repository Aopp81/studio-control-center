"""Phase 5 Multi-PC Worker Fleet: SSH broker watchdog, worker error streaming, compute non-usurp, WoL, and --agent APIs."""

from __future__ import annotations

import base64
import json
import os
import shlex
import subprocess
import threading
import time
import urllib.parse
from typing import Any

from .probes import is_tcp_open
from .process_ops import DETACHED_FLAGS
from .workers import (
    build_worker_agent_commands,
    execute_local_power_action,
    resolve_worker_base_url,
    resolve_worker_token,
    send_wol_packet,
    validate_worker_profile,
)


class ComputeOwnershipError(ValueError):
    """Raised when a secondary worker launch attempts to usurp an active compute GPU workload."""


# Backward-compatible alias for earlier callers/tests
SparkOwnershipError = ComputeOwnershipError


class FleetOpsMixin:
    """Multi-PC Master/Worker orchestration, SSH broker watchdog, error streaming, and agent endpoints."""

    @staticmethod
    def _worker_opencode_broker_port(worker: dict[str, Any]) -> int:
        """Compute the SSH-brokered OpenCode Web port for a remote worker (e.g., 4096 + 100 = 4196)."""
        rev_off = int(worker.get("reverse_tunnel_offset", 100) or 0)
        offset = rev_off if rev_off > 0 else 100
        return 4096 + offset

    def _build_workers_view(self, eff: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for w in eff.get("workers", []):
            wid = w["id"]
            rt = self._worker_states.get(wid, {})
            out.append({
                **w,
                "resolved_base_url": resolve_worker_base_url(w),
                "opencode_broker_port": self._worker_opencode_broker_port(w),
                "token_env_present": bool(resolve_worker_token(w)),
                "setup_commands": build_worker_agent_commands(w),
                "runtime": {
                    "state": rt.get("state", "offline"),
                    "last_seen": rt.get("last_seen", ""),
                    "last_error": rt.get("last_error", ""),
                    "recent_errors": rt.get("recent_errors", []),
                    "capabilities": rt.get("capabilities"),
                    "status": rt.get("status"),
                    "active_session": rt.get("active_session"),
                },
            })
        return out

    def get_workers_overview(self) -> dict[str, Any]:
        eff = self.store.effective()
        with self._lock:
            workers = self._build_workers_view(eff)
        return {
            "workers": workers,
            "port_arbitration": self.port_arbitrator.compute_port_map(eff),
        }

    def _find_worker(self, worker_id: str) -> dict[str, Any]:
        eff = self.store.effective()
        w = next((x for x in eff.get("workers", []) if x["id"] == worker_id), None)
        if not w:
            raise ValueError(f"Unknown worker id: '{worker_id}'.")
        return w

    def save_worker_profile(self, raw_profile: dict[str, Any], *, allow_update: bool = True) -> dict[str, Any]:
        val = validate_worker_profile(raw_profile, self.store.cluster, self.store.node, allow_update=allow_update)
        if not val["valid"]:
            raise ValueError("; ".join(val["errors"]))
        entry = val["entry"]
        cluster = json.loads(json.dumps(self.store.cluster))
        workers = [w for w in cluster.get("workers", []) if isinstance(w, dict) and w.get("id") != entry["id"]]
        workers.append(entry)
        cluster["workers"] = workers
        errs = self.store.save_cluster(cluster)
        if errs:
            raise ValueError("; ".join(errs))
        eff = self.store.effective()
        self._emit("config_updated", {"config": eff})
        self.log(f"Saved worker node '{entry['label']}' ({entry['id']} · {entry['transport']}).")
        return {
            "ok": True,
            "entry": entry,
            "warnings": val.get("warnings", []),
            "config": eff,
            **self.get_workers_overview(),
        }

    def delete_worker_profile(self, worker_id: str) -> dict[str, Any]:
        cluster = json.loads(json.dumps(self.store.cluster))
        before = len(cluster.get("workers", []))
        cluster["workers"] = [w for w in cluster.get("workers", []) if isinstance(w, dict) and w.get("id") != worker_id]
        if len(cluster["workers"]) == before:
            raise ValueError(f"Worker '{worker_id}' not found.")
        errs = self.store.save_cluster(cluster)
        if errs:
            raise ValueError("; ".join(errs))
        with self._lock:
            self._worker_states.pop(worker_id, None)
        eff = self.store.effective()
        # Reclaim primary Open WebUI bridge lease if the deleted worker held it
        if self.port_arbitrator.get_lease(eff).get("primary_owner_node_id") == worker_id:
            master_node = eff.get("node", {})
            self.port_arbitrator.acquire_primary_lease(
                master_node.get("node_id", "local"),
                master_node.get("label", "Local Master"),
                eff,
            )
        self._emit("config_updated", {"config": eff})
        self.log(f"Removed worker node '{worker_id}'.")
        return {"ok": True, "config": eff, **self.get_workers_overview()}

    def ensure_master_broker_tunnel(
        self,
        worker: dict[str, Any],
        *,
        require_opencode_port: bool = False,
    ) -> bool:
        """For ssh_broker workers, ensure Master has a local -L forward to the broker SSH host
        covering both the Worker Agent port (:8775) and the worker's OpenCode Web port (:4196).
        """
        if worker.get("transport") != "ssh_broker":
            return True
        alias = worker.get("broker_ssh_alias", "")
        lport = int(worker.get("broker_local_port") or worker.get("broker_remote_port") or 8775)
        rport = int(worker.get("broker_remote_port") or 8775)
        oc_port = self._worker_opencode_broker_port(worker)
        if not alias or alias.startswith("-") or not lport or not rport:
            return False
        if is_tcp_open("127.0.0.1", lport, 0.25):
            if not require_opencode_port or not oc_port or oc_port == lport or is_tcp_open("127.0.0.1", oc_port, 0.25):
                return True
            # Existing broker tunnel lacks the OpenCode Web forward (:4196) — cycle it cleanly
            self.stop_tunnel_port(lport)
            time.sleep(0.25)

        ssh_bin = "ssh.exe" if os.name == "nt" else "ssh"
        ssh_args = [
            ssh_bin, "-N",
            "-L", f"127.0.0.1:{lport}:127.0.0.1:{rport}",
        ]
        if oc_port and oc_port != lport:
            ssh_args.extend(["-L", f"127.0.0.1:{oc_port}:127.0.0.1:{oc_port}"])
        ssh_args.extend([
            "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
            "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
            "-o", "ExitOnForwardFailure=yes",
            "--",
            alias,
        ])
        self.spawn_detached(
            f"Worker Broker Tunnel :{lport} ({worker['id']})",
            ssh_args,
        )
        for _ in range(14):
            if is_tcp_open("127.0.0.1", lport, 0.25):
                return True
            time.sleep(0.25)
        return False

    def _spawn_agent_broker_proc(self, args: list[str]) -> subprocess.Popen[Any]:
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = DETACHED_FLAGS
        else:
            kwargs["start_new_session"] = True
        return subprocess.Popen(args, **kwargs)

    def stop_agent_broker_tunnel(self) -> None:
        """Stop the outbound SSH broker watchdog and terminate any active broker SSH process."""
        with self._lock:
            stop_ev = self._broker_stop_event
            self._broker_stop_event = None
            bp = self._broker_proc
            self._broker_proc = None
            th = self._broker_thread
            self._broker_thread = None
            self._broker_status["active"] = False
            self._broker_status["state"] = "stopped"
        if stop_ev is not None:
            stop_ev.set()
        if bp is not None and bp.poll() is None:
            self._kill_pid(bp.pid)
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=2.5)

    def start_agent_broker_tunnel(
        self,
        broker_ssh: str,
        remote_port: int,
        local_agent_port: int,
        *,
        initial_backoff: float = 2.0,
        max_backoff: float = 60.0,
        healthy_reset_secs: float = 30.0,
        poll_interval: float = 0.5,
    ) -> None:
        """Called on a Worker PC (--agent) to maintain an outbound -R tunnel to the broker host
        (zero inbound LAN), forwarding both the Worker Agent API (:8775 -> :8766) and local
        OpenCode Web (:4196 -> :4096).

        Supervised by a lightweight auto-reconnect watchdog with exponential backoff so if the
        broker host reboots or the LAN blips while the Worker PC stays awake, :8775 + :4196 are
        automatically re-established without manual restart.

        Tracked in self._broker_proc (separate from _managed_procs) so POST /stop never severs
        the control channel.
        """
        if not broker_ssh or broker_ssh.startswith("-") or not remote_port or not local_agent_port:
            return
        self.stop_agent_broker_tunnel()

        eff = self.store.effective()
        ports = eff.get("node", {}).get("ports", {})
        oc_local = int(ports.get("opencode_web_port", 4096) or 4096)
        rev_off = int(ports.get("reverse_tunnel_offset", 100) or 0)
        oc_remote = oc_local + (rev_off if rev_off > 0 else 100)

        ssh_bin = "ssh.exe" if os.name == "nt" else "ssh"
        args = [
            ssh_bin, "-N",
            "-R", f"127.0.0.1:{remote_port}:127.0.0.1:{local_agent_port}",
        ]
        if oc_remote and oc_remote != remote_port:
            args.extend(["-R", f"127.0.0.1:{oc_remote}:127.0.0.1:{oc_local}"])
        args.extend([
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-o", "ExitOnForwardFailure=yes",
            "--",
            broker_ssh,
        ])

        stop_ev = threading.Event()
        init_bo = max(0.05, float(initial_backoff))
        max_bo = max(init_bo, float(max_backoff))
        reset_secs = max(0.0, float(healthy_reset_secs))
        tick = max(0.02, float(poll_interval))

        with self._lock:
            self._broker_stop_event = stop_ev
            self._broker_status = {
                "active": True,
                "state": "starting",
                "restarts": 0,
                "last_exit_code": None,
                "last_connected_at": "",
                "broker_ssh": broker_ssh,
                "remote_port": remote_port,
                "oc_remote_port": oc_remote if oc_remote != remote_port else 0,
            }

        port_desc = (
            f":{remote_port} -> :{local_agent_port} + OpenCode :{oc_remote} -> :{oc_local}"
            if oc_remote and oc_remote != remote_port
            else f":{remote_port} -> :{local_agent_port}"
        )

        def _watchdog() -> None:
            backoff = init_bo
            attempt = 0
            while not stop_ev.is_set():
                attempt += 1
                if attempt == 1:
                    self.log(f"Starting Agent Outbound Broker {port_desc} ({broker_ssh}) with auto-reconnect watchdog...")
                else:
                    self.log(f"Reconnecting Agent Outbound Broker {port_desc} ({broker_ssh}, attempt #{attempt})...")

                started_at = time.monotonic()
                try:
                    proc = self._spawn_agent_broker_proc(args)
                except Exception as exc:
                    with self._lock:
                        self._broker_proc = None
                        self._broker_status["state"] = "reconnecting"
                        self._broker_status["restarts"] = attempt
                    self.log(
                        f"ERROR: Agent SSH broker tunnel failed to spawn ({exc}); "
                        f"retrying in {backoff:.1f}s..."
                    )
                    if stop_ev.wait(backoff):
                        break
                    backoff = min(max_bo, backoff * 2.0)
                    continue

                with self._lock:
                    if stop_ev.is_set():
                        self._kill_pid(proc.pid)
                        break
                    self._broker_proc = proc
                    self._broker_status["state"] = "running"
                    self._broker_status["restarts"] = attempt - 1
                    self._broker_status["last_connected_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

                while not stop_ev.is_set():
                    rc = proc.poll()
                    if rc is not None:
                        break
                    stop_ev.wait(tick)

                if stop_ev.is_set():
                    if proc.poll() is None:
                        self._kill_pid(proc.pid)
                    break

                rc = proc.poll()
                uptime = time.monotonic() - started_at
                if uptime >= reset_secs:
                    backoff = init_bo

                with self._lock:
                    if self._broker_proc is proc:
                        self._broker_proc = None
                    self._broker_status["state"] = "reconnecting"
                    self._broker_status["last_exit_code"] = rc
                    self._broker_status["restarts"] = attempt

                self.log(
                    f"WARNING: Agent SSH broker tunnel ({broker_ssh} {port_desc}) exited "
                    f"(rc={rc}, up {uptime:.0f}s); reconnecting in {backoff:.1f}s..."
                )
                if stop_ev.wait(backoff):
                    break
                backoff = min(max_bo, backoff * 2.0)

            with self._lock:
                self._broker_status["active"] = False
                self._broker_status["state"] = "stopped"

        th = threading.Thread(target=_watchdog, name="agent-broker-watchdog", daemon=True)
        with self._lock:
            self._broker_thread = th
        th.start()

    def _set_worker_runtime(self, worker_id: str, **updates: Any) -> dict[str, Any]:
        with self._lock:
            cur = dict(self._worker_states.get(worker_id, {}))
            cur.update(updates)
            self._worker_states[worker_id] = cur
        self._emit("worker_status", {"worker_id": worker_id, "runtime": cur})
        return cur

    def _ingest_worker_logs(
        self,
        worker: dict[str, Any],
        status_data: dict[str, Any],
        *,
        min_seq: int = 0,
        forward_warnings: bool = True,
    ) -> list[dict[str, Any]]:
        """Surface unseen worker errors (and optionally warnings) directly into Master's Activity Log."""
        if not isinstance(status_data, dict):
            return []
        wid = worker["id"]
        worker_tag = self._short_node_tag(worker.get("label") or wid or "Worker")

        raw_entries = status_data.get("recent_logs")
        if not isinstance(raw_entries, list):
            raw_entries = status_data.get("recent_errors")
        if not isinstance(raw_entries, list):
            raw_entries = []

        with self._lock:
            cur_rt = dict(self._worker_states.get(wid, {}))
            prev_seq = int(cur_rt.get("last_log_seq", 0) or 0)
            watermark = max(int(min_seq or 0), prev_seq)

        surfaced_errors: list[dict[str, Any]] = []
        to_log: list[str] = []
        max_seq = max(watermark, int(status_data.get("log_seq", 0) or 0))

        for entry in raw_entries:
            if not isinstance(entry, dict):
                continue
            seq = int(entry.get("seq", 0) or 0)
            if seq <= watermark:
                continue
            if seq > max_seq:
                max_seq = seq
            msg = str(entry.get("msg", "")).strip()
            if not msg:
                continue
            lvl = self._classify_log_level(msg)
            if lvl == "error" or (forward_warnings and lvl == "warn"):
                to_log.append(f"[{worker_tag}] {msg}")
                if lvl == "error":
                    surfaced_errors.append(entry)

        # Update runtime watermark & recent_errors list
        status_recent_errs = status_data.get("recent_errors")
        updates: dict[str, Any] = {"last_log_seq": max_seq}
        if isinstance(status_recent_errs, list):
            updates["recent_errors"] = status_recent_errs[-10:]
        if surfaced_errors:
            updates["last_error"] = str(surfaced_errors[-1].get("msg", ""))
        self._set_worker_runtime(wid, **updates)

        for line in to_log:
            self.log(line)
        return surfaced_errors

    def _watch_worker_launch_logs(
        self,
        worker: dict[str, Any],
        *,
        since_seq: int,
        oc_failed_event: threading.Event | None = None,
        max_secs: float = 25.0,
        poll_interval: float = 0.8,
    ) -> None:
        """Poll worker /status briefly after a remote launch to stream launch errors into Master's Activity Log."""
        base_url = resolve_worker_base_url(worker)
        token = resolve_worker_token(worker)
        step = max(0.15, float(poll_interval))
        deadline = time.monotonic() + max(1.0, float(max_secs))
        # Give worker's background launch thread a beat to start before the first poll
        time.sleep(min(0.6, step))
        polls = 0
        while time.monotonic() < deadline:
            polls += 1
            st_res = self._worker_http_request(base_url, "GET", "/status", token=token, timeout=3.0)
            if st_res["ok"] and isinstance(st_res["data"], dict):
                data = st_res["data"]
                errs = self._ingest_worker_logs(
                    worker,
                    data,
                    min_seq=since_seq,
                    forward_warnings=True,
                )
                if oc_failed_event is not None and any("opencode" in str(e.get("msg", "")).lower() for e in errs):
                    oc_failed_event.set()
                if not data.get("busy", False):
                    # Worker launch thread finished; ingest is complete
                    break
            else:
                if polls >= 3:
                    break
            time.sleep(step)

    def probe_worker(self, worker_id: str, *, open_broker: bool = True, timeout: float = 3.5) -> dict[str, Any]:
        worker = self._find_worker(worker_id)
        if open_broker and worker.get("transport") == "ssh_broker":
            self.ensure_master_broker_tunnel(worker)

        base_url = resolve_worker_base_url(worker)
        token = resolve_worker_token(worker)
        st_res = self._worker_http_request(base_url, "GET", "/status", token=token, timeout=timeout)
        if st_res["ok"]:
            cap_res = self._worker_http_request(base_url, "GET", "/capabilities", token=token, timeout=timeout)
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            rt = self._set_worker_runtime(
                worker_id,
                state="online",
                last_seen=now,
                last_error="",
                status=st_res["data"],
                capabilities=cap_res["data"] if cap_res["ok"] else None,
            )
            self.log(f"Worker {worker['label']} is ONLINE ({base_url}).")
            self._ingest_worker_logs(worker, st_res["data"], forward_warnings=False)
            with self._lock:
                rt = dict(self._worker_states.get(worker_id, rt))
            return {"ok": True, "worker_id": worker_id, "runtime": rt, **self.get_workers_overview()}

        err = st_res.get("error") or f"HTTP {st_res.get('status')}"
        state_val = "auth_error" if st_res.get("status") in (401, 403) else "offline"
        rt = self._set_worker_runtime(worker_id, state=state_val, last_error=err)
        self.log(f"Worker {worker['label']} probe -> {state_val.upper()}: {err}")
        return {"ok": False, "worker_id": worker_id, "error": err, "runtime": rt, **self.get_workers_overview()}

    def disconnect_worker(self, worker_id: str) -> dict[str, Any]:
        """Disconnect Master from a worker: close Master's local broker tunnel, reclaim lease if needed, mark offline."""
        worker = self._find_worker(worker_id)
        closed_tunnels = 0
        if worker.get("transport") == "ssh_broker":
            lport = int(worker.get("broker_local_port") or worker.get("broker_remote_port") or 8775)
            if lport:
                closed_tunnels = self.stop_tunnel_port(lport)

        eff = self.store.effective()
        if self.port_arbitrator.get_lease(eff).get("primary_owner_node_id") == worker_id:
            master_node = eff.get("node", {})
            self.port_arbitrator.acquire_primary_lease(
                master_node.get("node_id", "local"),
                master_node.get("label", "Local Master"),
                eff,
            )

        rt = self._set_worker_runtime(
            worker_id,
            state="offline",
            last_error="Disconnected by Master (click Probe Now to reconnect).",
            capabilities=None,
            status=None,
            active_session=None,
        )
        self.log(
            f"Disconnected from worker {worker['label']}"
            + (f" (closed {closed_tunnels} local broker tunnel process(es))." if closed_tunnels else ".")
        )
        return {
            "ok": True,
            "worker_id": worker_id,
            "closed_tunnels": closed_tunnels,
            "runtime": rt,
            **self.get_workers_overview(),
        }

    def wake_worker(self, worker_id: str, *, poll_secs: int = 120) -> dict[str, Any]:
        worker = self._find_worker(worker_id)
        wol = worker.get("wol") or {}
        mac = wol.get("mac", "").strip()
        if not mac:
            raise ValueError(
                f"Worker '{worker['label']}' has no MAC address configured. "
                "Open Manage Workers to add its NIC MAC address first."
            )
        relay_host_id = wol.get("relay_host_id", "").strip()
        relay_alias = ""
        if relay_host_id:
            host = self.get_host(relay_host_id)
            relay_alias = host.get("ssh_alias", "")

        res = send_wol_packet(
            mac,
            broadcast=wol.get("broadcast", "255.255.255.255"),
            port=int(wol.get("port", 9) or 9),
            relay_ssh_alias=relay_alias,
            ssh_exec=self.ssh_run,
        )
        self.log(f"Sent Wake-on-LAN magic packet to {worker['label']} ({res['mac']} via {res['via']}).")
        self._set_worker_runtime(worker_id, state="waking", last_error="")

        if poll_secs > 0:
            def boot_poller() -> None:
                deadline = time.time() + poll_secs
                while time.time() < deadline:
                    time.sleep(4)
                    chk = self.probe_worker(worker_id, open_broker=True, timeout=2.5)
                    if chk.get("ok"):
                        self.log(f"Worker {worker['label']} is NOW ONLINE!")
                        return
                self._set_worker_runtime(
                    worker_id,
                    state="offline",
                    last_error=f"Boot poll timed out after {poll_secs}s (verify WoL BIOS/NIC setting & --agent autostart).",
                )
                self.log(f"Wake poll timed out for {worker['label']} after {poll_secs}s.")

            threading.Thread(target=boot_poller, daemon=True).start()

        return {"ok": True, "worker_id": worker_id, "wol": res, **self.get_workers_overview()}

    def get_worker_remote_state(self, worker_id: str) -> dict[str, Any]:
        worker = self._find_worker(worker_id)
        if worker.get("transport") == "ssh_broker":
            self.ensure_master_broker_tunnel(worker)
        base_url = resolve_worker_base_url(worker)
        token = resolve_worker_token(worker)
        res = self._worker_http_request(base_url, "GET", "/api/state", token=token, timeout=4.5)
        if not res["ok"]:
            self._set_worker_runtime(
                worker_id,
                state="auth_error" if res["status"] in (401, 403) else "offline",
                last_error=res["error"],
            )
            return {"ok": False, "online": False, "worker_id": worker_id, "error": res["error"]}

        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self._set_worker_runtime(worker_id, state="online", last_seen=now, last_error="")
        return {"ok": True, "online": True, "worker_id": worker_id, "state": res["data"]}

    def _compute_live_spark_owners(self, cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Map active compute GPU exclusive groups to their currently live workload."""
        with self._lock:
            st = dict(self._last_status)

        direct_owners = st.get("live_group_owners")
        if isinstance(direct_owners, dict) and direct_owners:
            return {str(k): dict(v) for k, v in direct_owners.items() if isinstance(v, dict)}

        lead_state = str(st.get("lead_state", "unknown") or "unknown")
        worker_state = str(st.get("worker_state", "unknown") or "unknown")
        cluster_mid = str(st.get("cluster_model_id") or "").strip()

        models = list(cfg.get("models", []))
        envs = list(cfg.get("environments", []))
        models_by_id = {m["id"]: m for m in models}

        def _short_mod(mid: str, fallback: str) -> str:
            m = models_by_id.get(mid)
            if not m:
                return fallback
            return str(m.get("label") or fallback).split("(")[0].strip()

        def _match_workload(state_val: str, host_id: str) -> tuple[str, dict[str, Any]] | None:
            if not state_val or state_val in ("unknown", "idle", "offline", "cluster"):
                return None
            # Exact ID match first, then prefix match for synthetic state tokens
            for m in models:
                if m.get("backend") == "noop":
                    continue
                mid = str(m.get("id", ""))
                if mid == state_val or (m.get("host_id") == host_id and mid.startswith(state_val)):
                    return "model", m
            for e in envs:
                eid = str(e.get("id", ""))
                if eid == state_val or eid.startswith(state_val) or (
                    e.get("host_id") == host_id and str(e.get("bridge_mode", "")) == state_val
                ):
                    return "env", e
            return None

        owners: dict[str, dict[str, Any]] = {}
        if cluster_mid and (lead_state == "cluster" or worker_state == "cluster"):
            cmod = models_by_id.get(cluster_mid, {})
            groups = cmod.get("exclusive_groups") or ["lead_gpu", "worker_gpu"]
            lbl = _short_mod(cluster_mid, cluster_mid)
            for grp in groups:
                owners[grp] = {"id": cluster_mid, "kind": "model", "label": lbl, "live": True}
            return owners

        for host_id, st_val, default_grp in (
            ("lead", lead_state, "lead_gpu"),
            ("worker", worker_state, "worker_gpu"),
        ):
            matched = _match_workload(st_val, host_id)
            if not matched:
                continue
            kind, obj = matched
            oid = str(obj["id"])
            lbl = _short_mod(oid, oid) if kind == "model" else str(obj.get("label") or oid)
            groups = list(obj.get("exclusive_groups") or [default_grp])
            for grp in groups:
                owners[grp] = {"id": oid, "kind": kind, "label": lbl, "live": True}

        return owners

    def _validate_worker_spark_non_usurp(
        self,
        cfg: dict[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Enforce primary-first compute host ownership for secondary worker launches.

        Secondary workers:
        - MAY share any already-live multi-access model or remote studio environment (without restarting/switching it)
        - MAY initiate a model / environment on a FREE (idle) compute GPU group
        - MAY always select 'keep_current' (backend == 'noop')
        - MUST NOT usurp a compute GPU group currently running a different live workload
        """
        if str(payload.get("offload_cmd", "")).strip():
            return {"skip_model_ids": [], "skip_env_start_ids": [], "skip_all_models": False}

        owners = self._compute_live_spark_owners(cfg)
        models_by_id = {m["id"]: m for m in cfg.get("models", [])}
        envs_by_id = {e["id"]: e for e in cfg.get("environments", [])}

        raw_mids = payload.get("model_ids") if isinstance(payload.get("model_ids"), list) else []
        req_mids = [str(x).strip() for x in raw_mids if str(x).strip()]
        if not req_mids and str(payload.get("model_id", "")).strip():
            req_mids = [str(payload.get("model_id", "")).strip()]

        raw_eids = payload.get("env_ids") if isinstance(payload.get("env_ids"), list) else []
        req_eids = [str(x).strip() for x in raw_eids if str(x).strip()]
        if not req_eids and str(payload.get("env_id", "")).strip():
            req_eids = [str(payload.get("env_id", "")).strip()]

        hosts_cfg = cfg.get("hosts", {})
        group_names: dict[str, str] = {}
        for hid, hobj in hosts_cfg.items():
            hlabel = str(hobj.get("label") or hid)
            group_names[f"{hid}_gpu"] = hlabel
        primary_label = str(cfg.get("node", {}).get("label") or "Primary")
        skip_model_ids: list[str] = []
        skip_env_start_ids: list[str] = []
        non_noop_models: list[str] = []

        for mid in req_mids:
            mod = models_by_id.get(mid)
            if not mod or mod.get("backend") == "noop":
                continue
            non_noop_models.append(mid)
            groups = mod.get("exclusive_groups") or []
            if not groups:
                continue
            matched_all_live = True
            for grp in groups:
                owner = owners.get(grp)
                if owner is None:
                    matched_all_live = False
                elif owner["kind"] == "model" and owner["id"] == mid:
                    continue
                else:
                    gname = group_names.get(grp, grp)
                    raise ComputeOwnershipError(
                        f"Secondary worker cannot usurp {gname}: '{owner['label']}' is currently active. "
                        f"Select '{owner['label']}' (shared), Keep Current State, or a model on a free compute host — "
                        f"or switch the workload from the Primary ({primary_label}) tab."
                    )
            if matched_all_live:
                skip_model_ids.append(mid)

        for eid in req_eids:
            env = envs_by_id.get(eid)
            if not env:
                continue
            groups = env.get("exclusive_groups") or (["worker_gpu"] if env.get("bridge_mode") == "imagination" else [])
            if not groups:
                continue
            matched_all_live = True
            for grp in groups:
                owner = owners.get(grp)
                if owner is None:
                    matched_all_live = False
                elif owner["kind"] == "env" and owner["id"] == eid:
                    continue
                else:
                    gname = group_names.get(grp, grp)
                    raise ComputeOwnershipError(
                        f"Secondary worker cannot usurp {gname} for '{env['label']}': '{owner['label']}' is currently active. "
                        f"Switch compute workloads from the Primary ({primary_label}) tab."
                    )
            if matched_all_live:
                skip_env_start_ids.append(eid)

        skip_all_models = bool(non_noop_models) and len(skip_model_ids) == len(non_noop_models)
        return {
            "skip_model_ids": skip_model_ids,
            "skip_env_start_ids": skip_env_start_ids,
            "skip_all_models": skip_all_models,
        }

    def _open_remote_interfaces_on_master(
        self,
        worker: dict[str, Any],
        req_envs: list[str],
        req_models: list[str],
        req_ifaces: list[str],
        project_dir: str,
        *,
        oc_failed_event: threading.Event | None = None,
    ) -> None:
        """Open browser-based interfaces on Master while apps & bridges run headlessly on the remote Worker."""
        eff = self.store.effective()
        urls = eff.get("urls", {})
        envs_by_id = {e["id"]: e for e in eff.get("environments", [])}
        models_by_id = {m["id"]: m for m in eff.get("models", [])}
        selected_env_objs = [envs_by_id[eid] for eid in req_envs if eid in envs_by_id]
        selected_mod_objs = [models_by_id[mid] for mid in req_models if mid in models_by_id]
        worker_tag = self._short_node_tag(worker.get("label") or worker.get("id") or "Worker")
        tab_model_label = self._short_models_label(selected_mod_objs)
        tab_app_label = self._short_envs_label(selected_env_objs)
        opened_any = False

        # 1. Imagination Studio (:7870 tunnel on Master -> browser on Master; direct due to X-Frame-Options: DENY)
        if "imagination_studio" in req_envs:
            imag_env = envs_by_id.get("imagination_studio", {})
            lport = int(imag_env.get("local_port", 7870) or 7870)
            rport = int(imag_env.get("remote_port", 7870) or 7870)
            worker_ssh = self.get_host("worker").get("ssh_alias", "")
            if worker_ssh and not is_tcp_open("127.0.0.1", lport, 0.4):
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
                time.sleep(1.2)
            imag_url = urls.get("imagination", f"http://127.0.0.1:{lport}")
            self._open_browser_url(imag_url)
            self.log(f"Opened Imagination Studio on Master -> {imag_url}")
            opened_any = True

        # 2. Pure browser environments (e.g. OpenHands)
        for eid in req_envs:
            env = envs_by_id.get(eid)
            if env and env.get("bridge_mode") == "browser":
                u = urls.get(env.get("url_key", "openhands"), urls.get("openhands", ""))
                if u and u.startswith(("http://", "https://")):
                    if opened_any:
                        time.sleep(0.6)
                    tab_url = self._build_labeled_tab_url(
                        u,
                        node_tag=worker_tag,
                        model_label=tab_model_label,
                        app_label=env["label"],
                        iface_label="Web",
                    )
                    self._open_browser_url(tab_url)
                    self.log(f"Opened {env['label']} on Master -> {u}")
                    opened_any = True

        # 3. Open WebUI (opens on Master while mcpo bridges run on Worker)
        if "open_webui" in req_ifaces:
            owui_url = urls.get("open_webui", "")
            if owui_url and owui_url.startswith(("http://", "https://")):
                if opened_any:
                    time.sleep(0.6)
                tab_url = self._build_labeled_tab_url(
                    owui_url,
                    node_tag=worker_tag,
                    model_label=tab_model_label,
                    app_label=tab_app_label,
                    iface_label="Open WebUI",
                )
                self._open_browser_url(tab_url)
                self.log(f"Opened Open WebUI on Master for {worker['label']} -> {owui_url}")
                opened_any = True

        # 4. OpenCode Web (Worker runs headless `opencode serve :4096` -> SSH broker -> browser on Master)
        if "opencode_web" in req_ifaces and project_dir.strip():
            oc_port = self._worker_opencode_broker_port(worker)
            if worker.get("transport") == "ssh_broker":
                base_oc = f"http://127.0.0.1:{oc_port}"
            else:
                parsed = urllib.parse.urlsplit(resolve_worker_base_url(worker))
                host_part = parsed.hostname or "127.0.0.1"
                base_oc = f"http://{host_part}:4096"
            slug = base64.urlsafe_b64encode(project_dir.strip().encode("utf-8")).decode("ascii").rstrip("=")
            oc_url = f"{base_oc}/{slug}/"
            ready = False
            remote_failed = False
            for _ in range(24):
                if oc_failed_event is not None and oc_failed_event.is_set():
                    remote_failed = True
                    break
                code = self.http_status(f"{base_oc}/", timeout=0.8)
                if code in (200, 301, 302, 304):
                    ready = True
                    break
                time.sleep(0.5)
            if remote_failed and not ready:
                self.log(
                    f"ERROR: Skipping {worker['label']} OpenCode Web tab on Master because remote "
                    f"OpenCode Web failed to start (see [{worker_tag}] error above)."
                )
            else:
                if opened_any:
                    time.sleep(0.5)
                tab_url = self._build_labeled_tab_url(
                    oc_url,
                    node_tag=worker_tag,
                    model_label=tab_model_label,
                    app_label=tab_app_label,
                    iface_label="OpenCode",
                )
                self._open_browser_url(tab_url)
                if ready:
                    self.log(f"Opened {worker['label']} OpenCode Web UI on Master -> {oc_url}")
                else:
                    self.log(
                        f"WARNING: Opened {worker['label']} OpenCode Web UI on Master -> {oc_url} "
                        f"but :{oc_port} did not respond within 12s (check [{worker_tag}] logs & broker tunnel :{oc_port} -> :4096)."
                    )

    def proxy_worker_launch(self, worker_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        worker = self._find_worker(worker_id)
        eff = self.store.effective()
        spark_plan = self._validate_worker_spark_non_usurp(eff, payload)

        raw_ifaces = payload.get("iface_ids") if isinstance(payload.get("iface_ids"), list) else []
        req_ifaces = [str(x).strip() for x in raw_ifaces if str(x).strip()]
        if not req_ifaces and str(payload.get("iface_id", "")).strip():
            req_ifaces = [str(payload.get("iface_id", "")).strip()]

        raw_envs = payload.get("env_ids") if isinstance(payload.get("env_ids"), list) else []
        req_envs = [str(x).strip() for x in raw_envs if str(x).strip()]
        if not req_envs and str(payload.get("env_id", "")).strip():
            req_envs = [str(payload.get("env_id", "")).strip()]

        raw_models = payload.get("model_ids") if isinstance(payload.get("model_ids"), list) else []
        req_models = [str(x).strip() for x in raw_models if str(x).strip()]
        if not req_models and str(payload.get("model_id", "")).strip():
            req_models = [str(payload.get("model_id", "")).strip()]

        # Enforce shared primary Open WebUI bridge lease if worker uses shared_primary arbitration
        wants_owui = "open_webui" in req_ifaces
        wants_oc_web = "opencode_web" in req_ifaces
        if wants_owui and worker.get("bridge_arbitration") == "shared_primary":
            self.acquire_bridge_lease(worker_id)

        if worker.get("transport") == "ssh_broker":
            self.ensure_master_broker_tunnel(worker, require_opencode_port=wants_oc_web)

        # Dispatch headless launch to remote Worker (apps & bridges run on Worker; browser UI opens on Master)
        fwd_payload = dict(payload)
        fwd_payload["open_browser"] = False
        if spark_plan["skip_model_ids"]:
            fwd_payload["skip_model_ids"] = spark_plan["skip_model_ids"]
        if spark_plan["skip_env_start_ids"]:
            fwd_payload["skip_env_start_ids"] = spark_plan["skip_env_start_ids"]
        if spark_plan["skip_all_models"]:
            fwd_payload["skip_model_switch"] = True

        base_url = resolve_worker_base_url(worker)
        token = resolve_worker_token(worker)
        res = self._worker_http_request(base_url, "POST", "/launch", token=token, payload=fwd_payload, timeout=8.0)
        if not res["ok"]:
            raise RuntimeError(f"Worker '{worker['label']}' launch failed: {res['error']}")

        project_dir = str(payload.get("project_dir", "") or "").strip()
        is_offload = bool(str(payload.get("offload_cmd", "")).strip())
        open_on_master = bool(payload.get("open_browser_on_master", True)) and not is_offload
        watch_logs = bool(payload.get("watch_logs", payload.get("open_browser_on_master", True)))
        oc_failed_event = threading.Event()

        launch_log_seq = int(res["data"].get("log_seq", 0) or 0) if isinstance(res.get("data"), dict) else 0
        if not launch_log_seq:
            with self._lock:
                launch_log_seq = int(self._worker_states.get(worker_id, {}).get("last_log_seq", 0) or 0)

        # Record active session summary + direct re-open URLs for the Cluster Fleet Matrix
        if not is_offload:
            envs_by_id = {e["id"]: e for e in eff.get("environments", [])}
            models_by_id = {m["id"]: m for m in eff.get("models", [])}
            ifaces_by_id = {i["id"]: i for i in eff.get("interfaces", [])}
            sel_env_objs = [envs_by_id[eid] for eid in req_envs if eid in envs_by_id]
            sel_mod_objs = [models_by_id[mid] for mid in req_models if mid in models_by_id]
            sel_iface_objs = [ifaces_by_id[iid] for iid in req_ifaces if iid in ifaces_by_id]
            worker_tag = self._short_node_tag(worker.get("label") or worker.get("id") or "Worker")
            tab_model_label = self._short_models_label(sel_mod_objs)
            tab_app_label = self._short_envs_label(sel_env_objs)
            urls_cfg = eff.get("urls", {})
            sess_urls: list[dict[str, str]] = []
            if wants_oc_web and project_dir:
                oc_port = self._worker_opencode_broker_port(worker)
                slug = base64.urlsafe_b64encode(project_dir.encode("utf-8")).decode("ascii").rstrip("=")
                oc_raw = f"http://127.0.0.1:{oc_port}/{slug}/"
                sess_urls.append({
                    "label": f"OpenCode (:{oc_port})",
                    "url": self._build_labeled_tab_url(
                        oc_raw,
                        node_tag=worker_tag,
                        model_label=tab_model_label,
                        app_label=tab_app_label,
                        iface_label="OpenCode",
                    ),
                })
            if wants_owui and urls_cfg.get("open_webui"):
                sess_urls.append({
                    "label": "Open WebUI",
                    "url": self._build_labeled_tab_url(
                        urls_cfg["open_webui"],
                        node_tag=worker_tag,
                        model_label=tab_model_label,
                        app_label=tab_app_label,
                        iface_label="Open WebUI",
                    ),
                })
            if "imagination_studio" in req_envs:
                sess_urls.append({"label": "Imagination (:7870)", "url": urls_cfg.get("imagination", "http://127.0.0.1:7870")})
            self._set_worker_runtime(
                worker_id,
                active_session={
                    "env_ids": req_envs,
                    "env_labels": [e["label"] for e in sel_env_objs] or req_envs,
                    "model_ids": req_models,
                    "model_labels": [self._short_models_label([m]) or m["label"] for m in sel_mod_objs] or req_models,
                    "iface_ids": req_ifaces,
                    "iface_labels": [i["label"].split("(")[0].strip() for i in sel_iface_objs] or req_ifaces,
                    "project_dir": project_dir,
                    "started_at": time.strftime("%H:%M:%S"),
                    "shared_live_models": spark_plan["skip_model_ids"],
                    "urls": sess_urls,
                },
            )

        if watch_logs:
            threading.Thread(
                target=self._watch_worker_launch_logs,
                args=(worker,),
                kwargs={"since_seq": launch_log_seq, "oc_failed_event": oc_failed_event},
                name=f"worker-log-watch-{worker_id}",
                daemon=True,
            ).start()

        if open_on_master and (
            wants_owui
            or wants_oc_web
            or "imagination_studio" in req_envs
            or any(
                (e.get("id") in req_envs and e.get("bridge_mode") == "browser")
                for e in eff.get("environments", [])
            )
        ):
            threading.Thread(
                target=self._open_remote_interfaces_on_master,
                args=(worker, req_envs, req_models, req_ifaces, project_dir),
                kwargs={"oc_failed_event": oc_failed_event},
                daemon=True,
            ).start()

        label_summary = ", ".join(req_envs) or str(payload.get("label", "job"))
        self.log(
            f"Dispatched headless launch on worker {worker['label']} ({label_summary}); "
            "apps/bridges run on worker, browser UI opens on Master."
        )
        return {
            "ok": True,
            "worker_id": worker_id,
            "shared_live_models": spark_plan["skip_model_ids"],
            "shared_live_envs": spark_plan["skip_env_start_ids"],
            "opencode_broker_port": self._worker_opencode_broker_port(worker) if wants_oc_web else 0,
            "result": res["data"],
        }

    def proxy_worker_stop(self, worker_id: str) -> dict[str, Any]:
        worker = self._find_worker(worker_id)
        if worker.get("transport") == "ssh_broker":
            self.ensure_master_broker_tunnel(worker)
        base_url = resolve_worker_base_url(worker)
        token = resolve_worker_token(worker)
        res = self._worker_http_request(base_url, "POST", "/stop", token=token, payload={}, timeout=6.0)
        if not res["ok"]:
            raise RuntimeError(f"Worker '{worker['label']}' stop failed: {res['error']}")
        self._set_worker_runtime(worker_id, active_session=None)
        self.log(f"Stopped bridges/jobs on worker {worker['label']}.")
        return {"ok": True, "worker_id": worker_id, "result": res["data"]}

    def stop_all_connections(self) -> dict[str, Any]:
        """Stop all local tunnels/bridges/OpenCode on Primary AND on every online Worker PC."""
        local_res = self.stop_local_tunnels()
        eff = self.store.effective()
        workers_stopped: list[str] = []
        workers_errors: list[dict[str, str]] = []
        for w in eff.get("workers", []):
            wid = w["id"]
            with self._lock:
                rt = dict(self._worker_states.get(wid, {}))
            if rt.get("state") == "online" or rt.get("active_session"):
                try:
                    self.proxy_worker_stop(wid)
                    workers_stopped.append(wid)
                except Exception as exc:
                    self._set_worker_runtime(wid, active_session=None)
                    workers_errors.append({"worker_id": wid, "error": str(exc)})
        self.log(
            f"Fleet Stop All Connections complete: Primary stopped {local_res.get('stopped_count', 0)} process(es), "
            f"{len(workers_stopped)} worker(s) cleared."
        )
        return {
            "ok": True,
            "local_stopped": local_res.get("stopped_count", 0),
            "workers_stopped": workers_stopped,
            "workers_errors": workers_errors,
            **self.get_workers_overview(),
        }

    def proxy_worker_power(self, worker_id: str, action: str, *, dry_run: bool = False) -> dict[str, Any]:
        worker = self._find_worker(worker_id)
        if worker.get("transport") == "ssh_broker":
            self.ensure_master_broker_tunnel(worker)
        base_url = resolve_worker_base_url(worker)
        token = resolve_worker_token(worker)
        res = self._worker_http_request(
            base_url,
            "POST",
            "/power",
            token=token,
            payload={"action": action, "dry_run": dry_run},
            timeout=6.0,
        )
        if not res["ok"]:
            raise RuntimeError(f"Worker '{worker['label']}' power '{action}' failed: {res['error']}")
        self.log(f"Requested graceful '{action}' on worker {worker['label']}.")
        if not dry_run:
            self._set_worker_runtime(worker_id, state="offline", last_error=f"Sent {action} command")
        return {"ok": True, "worker_id": worker_id, "result": res["data"], **self.get_workers_overview()}

    def acquire_bridge_lease(self, target_node_id: str) -> dict[str, Any]:
        eff = self.store.effective()
        master_id = eff.get("node", {}).get("node_id", "local")
        master_label = eff.get("node", {}).get("label", "Local Master")

        if target_node_id == master_id:
            target_label = master_label
        else:
            w = self._find_worker(target_node_id)
            target_label = w.get("label", target_node_id)

        res = self.port_arbitrator.acquire_primary_lease(target_node_id, target_label, eff)
        if res["transferred"]:
            prev_id = res["previous_owner_id"]
            if prev_id == master_id:
                self.log(f"Port arbitration: releasing local Master Open WebUI bridges -> {target_label}.")
                self.stop_local_tunnels()
            elif prev_id:
                try:
                    self.proxy_worker_stop(prev_id)
                except Exception:
                    pass
            self.log(f"Port arbitration: '{target_label}' now owns primary Open WebUI bridge lease (:8005-:8008).")
        return {
            "ok": True,
            **res,
            "port_arbitration": self.port_arbitrator.compute_port_map(eff),
        }

    def get_agent_status(self) -> dict[str, Any]:
        eff = self.store.effective()
        with self._lock:
            alive_procs = sum(1 for _, p in self._managed_procs if p.poll() is None)
            st = dict(self._last_status)
            busy = self._busy
            log_seq = self._log_seq
            recent_logs = list(self._log_history)[-40:]
            recent_errors = [
                e for e in self._log_history if self._classify_log_level(str(e.get("msg", ""))) in ("error", "warn")
            ][-15:]
            broker = dict(self._broker_status)
        return {
            "ok": True,
            "mode": "agent" if self.agent_mode else "master",
            "node": eff.get("node", {}),
            "busy": busy,
            "managed_procs_count": alive_procs,
            "status": st,
            "log_seq": log_seq,
            "recent_logs": recent_logs,
            "recent_errors": recent_errors,
            "broker": broker,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

    def get_agent_capabilities(self) -> dict[str, Any]:
        eff = self.store.effective()
        node = eff.get("node", {})
        return {
            "ok": True,
            "mode": "agent" if self.agent_mode else "master",
            "node": node,
            "hardware": node.get("hardware", {}),
            "os": node.get("os", ""),
            "ports": node.get("ports", {}),
            "paths": eff.get("paths", {}),
            "environments": [
                {
                    "id": e["id"],
                    "label": e["label"],
                    "category": e.get("category", ""),
                    "enabled": e.get("enabled", True),
                    "has_exe": bool(e.get("exe")),
                    "exclusive_groups": e.get("exclusive_groups", []),
                }
                for e in eff.get("environments", [])
            ],
            "models": [
                {
                    "id": m["id"],
                    "label": m["label"],
                    "backend": m.get("backend", ""),
                    "host_id": m.get("host_id", ""),
                    "exclusive_groups": m.get("exclusive_groups", []),
                }
                for m in eff.get("models", [])
            ],
            "interfaces": eff.get("interfaces", []),
            "projects": self.list_projects(),
        }

    def handle_agent_launch(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Handle POST /launch on a worker agent (standard studio session OR headless offload command)."""
        offload_cmd = str(payload.get("offload_cmd", "")).strip()
        if offload_cmd:
            label = str(payload.get("label", "Worker Offload Job")).strip() or "Worker Offload Job"
            cwd = str(payload.get("cwd", "")).strip() or None
            args = ["cmd.exe", "/c", offload_cmd] if os.name == "nt" else shlex.split(offload_cmd)
            p = self.spawn_detached(label, args, cwd=cwd)
            return {"ok": True, "started": True, "kind": "offload", "label": label, "pid": p.pid}

        e_ids = payload.get("env_ids") if isinstance(payload.get("env_ids"), list) else None
        m_ids = payload.get("model_ids") if isinstance(payload.get("model_ids"), list) else None
        i_ids = payload.get("iface_ids") if isinstance(payload.get("iface_ids"), list) else None
        skip_m_ids = payload.get("skip_model_ids") if isinstance(payload.get("skip_model_ids"), list) else None
        skip_e_ids = payload.get("skip_env_start_ids") if isinstance(payload.get("skip_env_start_ids"), list) else None
        return self.launch_session(
            str(payload.get("env_id", "")),
            str(payload.get("model_id", "keep_current")),
            str(payload.get("iface_id", "app_only")),
            str(payload.get("project_dir", "")),
            env_ids=e_ids,
            model_ids=m_ids,
            iface_ids=i_ids,
            open_browser=bool(payload.get("open_browser", True)),
            skip_model_switch=bool(payload.get("skip_model_switch", False)),
            skip_model_ids=skip_m_ids,
            skip_env_start_ids=skip_e_ids,
        )

    def handle_agent_power(self, action: str, *, dry_run: bool = False) -> dict[str, Any]:
        act = (action or "").strip().lower()
        if act not in ("sleep", "shutdown"):
            raise ValueError(f"Unsupported power action '{action}' (expected 'sleep' or 'shutdown').")
        if dry_run:
            return execute_local_power_action(act, dry_run=True)

        self.log(f"Agent received graceful '{act}' request; stopping bridges and triggering OS {act} shortly...")

        def _do_power() -> None:
            try:
                self.stop_local_tunnels()
            except Exception:
                pass
            execute_local_power_action(act, dry_run=False)

        threading.Timer(0.6, _do_power).start()
        return {"ok": True, "action": act, "scheduled": True, "dry_run": False}
