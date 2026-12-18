"""UI-independent studio orchestration facade composing focused domain modules.

Domain modules:
- process_ops.py         — detached spawning, tunnel sweeping, opencode bind checks, MCPO bridges, browser/folder helpers
- cluster_ops.py         — status refresh/pollers, baseline restore, Samba remount, ordered shutdown
- session_ops.py         — project scaffolding, multi-select launch_session, labeled browser tabs
- prompt_preflight_ops.py — Phase 2 Prompt Composer/Dispatchers & Phase 3 Preflight Doctor/Safe Auto-Fixes
- onboarding_ops.py      — Phase 4 Add Wizard, HF/GitHub Inspectors, AI patch applier, Assistant Settings
- fleet_ops.py           — Phase 5 Multi-PC Workers, SSH broker watchdog, worker error streaming, WoL, --agent endpoints
"""

from __future__ import annotations

import collections
import queue
import subprocess
import threading
import time
from typing import Any

from .cluster_ops import ClusterOpsMixin
from .config_store import ConfigStore
from .fleet_ops import ComputeOwnershipError, FleetOpsMixin, SparkOwnershipError
from .onboarding import evaluate_assistant_status
from .onboarding_ops import OnboardingOpsMixin
from .preflight import VerifiedComboStore
from .probes import http_status, is_tcp_open, ssh_run
from .process_ops import (
    DETACHED_FLAGS,
    DETACHED_GUI_FLAGS,
    NEW_CONSOLE_FLAGS,
    ProcessOpsMixin,
    _gui_startupinfo,
)
from .prompt_composer import PromptStore
from .prompt_preflight_ops import PromptPreflightOpsMixin
from .session_ops import PROFILE_MAP, SessionOpsMixin
from .workers import PortArbitrator, worker_http_request

__all__ = [
    "DETACHED_FLAGS",
    "DETACHED_GUI_FLAGS",
    "NEW_CONSOLE_FLAGS",
    "PROFILE_MAP",
    "ComputeOwnershipError",
    "LauncherCore",
    "SparkOwnershipError",
    "_gui_startupinfo",
]


class LauncherCore(
    ProcessOpsMixin,
    ClusterOpsMixin,
    SessionOpsMixin,
    PromptPreflightOpsMixin,
    OnboardingOpsMixin,
    FleetOpsMixin,
):
    """Core daemon controller for Studio Control Center v2."""

    def __init__(self, store: ConfigStore):
        self.store = store
        self.prompt_store = PromptStore(
            store.config_dir / "drafts",
            templates_path=store.config_dir / "prompt_templates.json",
        )
        self.verified_combos = VerifiedComboStore(store.config_dir / "verified_combos.json")
        self.port_arbitrator = PortArbitrator(store.config_dir / "bridge_leases.json")
        self.agent_mode = False
        self.daemon_port: int = 0
        self._active_session: dict[str, Any] | None = None
        self._worker_states: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._subscribers: set[queue.Queue[dict[str, Any]]] = set()
        self._log_seq: int = 0
        self._log_history: collections.deque[dict[str, Any]] = collections.deque(maxlen=400)
        self._managed_procs: list[tuple[str, subprocess.Popen[Any]]] = []
        self._broker_proc: subprocess.Popen[Any] | None = None
        self._broker_stop_event: threading.Event | None = None
        self._broker_thread: threading.Thread | None = None
        self._broker_status: dict[str, Any] = {
            "active": False,
            "state": "stopped",
            "restarts": 0,
            "last_exit_code": None,
            "last_connected_at": "",
            "broker_ssh": "",
            "remote_port": 0,
            "oc_remote_port": 0,
        }
        self._busy = False
        self._last_status: dict[str, Any] = {
            "timestamp": "",
            "lead_state": "unknown",
            "worker_state": "unknown",
            "detected_model_id": None,
            "items": {
                "lead": {"label": "Lead: checking...", "state": "muted"},
                "worker": {"label": "Worker: checking...", "state": "muted"},
                "cluster": {"label": "Cluster: checking...", "state": "muted"},
                "bridges": {"label": "Local: checking...", "state": "muted"},
                "zdrive": {"label": "Storage: checking...", "state": "muted"},
            },
        }

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=256)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def _emit(self, event_type: str, data: Any) -> None:
        packet = {"event": event_type, "data": data}
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(packet)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(packet)
                except Exception:
                    pass

    @staticmethod
    def _classify_log_level(msg: str) -> str:
        text = str(msg or "")
        low = text.lower()
        if "ERROR" in text or "failed" in low:
            return "error"
        if "WARNING" in text:
            return "warn"
        return "info"

    def log(self, msg: str) -> None:
        with self._lock:
            self._log_seq += 1
            entry: dict[str, Any] = {
                "seq": self._log_seq,
                "ts": time.strftime("%H:%M:%S"),
                "msg": msg,
            }
            self._log_history.append(entry)
        self._emit("log", entry)

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            eff = self.store.effective()
            return {
                "mode": "agent" if self.agent_mode else "master",
                "busy": self._busy,
                "status": self._last_status,
                "active_session": self._active_session,
                "logs": list(self._log_history),
                "config": eff,
                "verified_combos": self.verified_combos.get_all(),
                "assistant_status": evaluate_assistant_status(eff, self._last_status),
                "workers": self._build_workers_view(eff),
                "port_arbitration": self.port_arbitrator.compute_port_map(eff),
            }

    def _set_busy(self, val: bool) -> None:
        with self._lock:
            self._busy = val
        self._emit("busy", {"busy": val})

    def get_config(self) -> dict[str, Any]:
        return self.store.effective()

    def get_host(self, host_id: str) -> dict[str, Any]:
        hosts = self.store.effective().get("hosts", {})
        if host_id in hosts:
            return hosts[host_id]
        return next(iter(hosts.values()), {})

    def ssh_run(self, host_alias: str, cmd: str, timeout: int = 10) -> tuple[int, str]:
        return ssh_run(host_alias, cmd, timeout=timeout)

    def tcp_open(self, host: str, port: int, timeout: float = 0.6) -> bool:
        return is_tcp_open(host, port, timeout=timeout)

    def http_status(self, url: str, timeout: float = 2.0) -> int:
        return http_status(url, timeout=timeout)

    def _worker_http_request(
        self,
        base_url: str,
        method: str,
        path: str,
        *,
        token: str = "",
        payload: dict[str, Any] | None = None,
        timeout: float = 4.0,
    ) -> dict[str, Any]:
        return worker_http_request(
            base_url,
            method,
            path,
            token=token,
            payload=payload,
            timeout=timeout,
        )
