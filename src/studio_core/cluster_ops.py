"""Cluster status refresh, background readiness pollers, baseline restore, Samba remount, and safe shutdown."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from typing import Any

from .probes import NO_WINDOW, is_tcp_open, probe_studio_status
from .process_ops import NEW_CONSOLE_FLAGS


class ClusterOpsMixin:
    """Cluster-wide status polling, baseline recovery, Samba remount, and ordered poweroff."""

    def poll_health_bg(
        self,
        name: str,
        url: str,
        max_secs: int,
        interval: int = 10,
        ok_codes: tuple[int, ...] = (200,),
    ) -> None:
        def poller() -> None:
            deadline = time.time() + max_secs
            while time.time() < deadline:
                if self.http_status(url, timeout=2.0) in ok_codes:
                    self.log(f"{name} is NOW READY!")
                    self.refresh_status()
                    return
                time.sleep(interval)
            self.log(f"Stopped polling {name} after {max_secs}s (check host logs).")

        threading.Thread(target=poller, daemon=True).start()

    def poll_llama_swap_bg(
        self,
        host_id: str,
        name: str,
        model_id: str,
        max_secs: int,
        interval: int = 6,
    ) -> None:
        host = self.get_host(host_id)
        ssh_alias = host.get("ssh_alias", "")
        ls_cfg = host.get("llama_swap_config") or "~/llama-swap/config.yaml"
        ls_port = int(host.get("llama_swap_port", 8080) or 8080)

        def poller() -> None:
            deadline = time.time() + max_secs
            probe = (
                f"KEY=$(awk '/^  - \"/{{gsub(/\"/,\"\",$2); print $2; exit}}' {ls_cfg}); "
                f"curl -s --max-time 3 -H \"Authorization: Bearer $KEY\" http://127.0.0.1:{ls_port}/running "
                "| python3 -c \"import sys,json; "
                "d=json.load(sys.stdin); "
                "[print(f'LS:{r.get(\\\"model\\\",\\\"\\\")}:{r.get(\\\"state\\\",\\\"\\\")}') for r in d.get('running',[])]\" "
                "2>/dev/null || true"
            )
            while time.time() < deadline:
                rc, out = self.ssh_run(ssh_alias, probe, timeout=6)
                if rc == 0 and f"LS:{model_id}:ready" in out:
                    self.log(f"{name} is NOW READY (llama-swap state=ready)!")
                    self.refresh_status()
                    return
                time.sleep(interval)
            self.log(f"Stopped polling {name} after {max_secs}s (check host docker logs).")

        threading.Thread(target=poller, daemon=True).start()

    def refresh_status(self, *, auto_select: bool = False, blocking: bool = False) -> dict[str, Any] | None:
        def worker() -> dict[str, Any]:
            cfg = self.store.effective()
            result = probe_studio_status(cfg)
            with self._lock:
                self._last_status = result
            self._emit("status", {**result, "auto_select": auto_select})
            if auto_select:
                det_ids = result.get("detected_model_ids") or ([result["detected_model_id"]] if result.get("detected_model_id") else [])
                self.log(
                    f"Detected live cluster state -> lead={result['lead_state']}, worker={result['worker_state']}"
                    + (f" (pre-selected {', '.join(det_ids)})" if det_ids else "")
                )
            return result

        if blocking:
            return worker()
        threading.Thread(target=worker, daemon=True).start()
        return None

    def restore_baseline(self) -> dict[str, Any]:
        def worker() -> None:
            cfg = self.store.effective()
            baseline = cfg.get("baseline") or {}
            models_by_id = {m["id"]: m for m in cfg.get("models", [])}
            envs_by_id = {e["id"]: e for e in cfg.get("environments", [])}

            self.log("Restoring configured cluster baseline...")
            # 1. Stop configured models listed in baseline.stop_models
            for mid in baseline.get("stop_models", []):
                mod = models_by_id.get(mid)
                if not mod:
                    continue
                lport = int(mod.get("tunnel_local_port", 0) or 0)
                if lport:
                    self.stop_tunnel_port(lport)
                host = self.get_host(mod.get("host_id", "lead"))
                ssh_alias = host.get("ssh_alias", "")
                ac = mod.get("adapter_config") or {}
                stop_cmd = str(ac.get("stop_cmd") or "").strip()
                cname = str(ac.get("container_name") or "").strip()
                if ssh_alias and (stop_cmd or cname):
                    self.ssh_run(ssh_alias, stop_cmd or f"docker stop {cname} >/dev/null 2>&1 || true", timeout=30)

            # 2. Stop configured remote environments (baseline.stop_envs or legacy stop_imagination)
            stop_env_ids: list[str] = list(baseline.get("stop_envs", []))
            if baseline.get("stop_imagination"):
                for e in cfg.get("environments", []):
                    if e.get("bridge_mode") == "imagination" and e["id"] not in stop_env_ids:
                        stop_env_ids.append(e["id"])
            for eid in stop_env_ids:
                env_item = envs_by_id.get(eid)
                if not env_item:
                    continue
                lport = int(env_item.get("local_port", 0) or 0)
                if lport:
                    self.stop_tunnel_port(lport)
                host = self.get_host(env_item.get("host_id", "worker"))
                ssh_alias = host.get("ssh_alias", "")
                stop_script = str(env_item.get("stop_script") or "").strip()
                if ssh_alias and stop_script:
                    self.ssh_run(ssh_alias, stop_script, timeout=30)

            # 3. Poll optional baseline health model
            baseline_mod_id = str(baseline.get("health_model_id", "") or "").strip()
            baseline_mod = models_by_id.get(baseline_mod_id) if baseline_mod_id else None
            self.log("Baseline restore commands completed.")
            self.refresh_status()
            if baseline_mod:
                hurl = str(baseline_mod.get("health_url") or "").strip()
                if hurl and self.http_status(hurl, timeout=2.0) != 200:
                    blabel = str(baseline_mod.get("label") or baseline_mod_id).split("(")[0].strip()
                    self.poll_health_bg(blabel, hurl, 300, interval=5)

        threading.Thread(target=worker, daemon=True).start()
        return {"started": True}

    def remount_samba(self) -> dict[str, Any]:
        paths = self.store.effective().get("paths", {})
        drive = paths.get("samba_drive", "")
        unc = paths.get("samba_unc", "")
        if not unc:
            self.log("No Samba UNC configured in node_config.json.")
            return {"started": False, "error": "No samba_unc configured."}
        if os.name == "nt":
            self.log(f"Opening Samba remount terminal for {drive} -> {unc}...")
            subprocess.Popen(
                ["cmd.exe", "/k", f"net use {drive} /delete /y & net use {drive} {unc} /persistent:yes"],
                creationflags=NEW_CONSOLE_FLAGS,
            )
            return {"started": True}
        self.log(f"Samba remount helper is Windows-only; mount {unc} via your OS mount tool.")
        return {"started": False, "error": "Windows-only helper."}

    def _poweroff_host(self, ssh_alias: str, sudo_password: str | None) -> tuple[bool, str]:
        rc_nopw, _ = self.ssh_run(ssh_alias, "sudo -n /usr/sbin/poweroff", timeout=10)
        if rc_nopw == 0:
            return True, "ok"
        if not sudo_password:
            return False, "sudo_required"
        try:
            res = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ssh_alias, "sudo -S -p '' /usr/sbin/poweroff"],
                input=sudo_password + "\n",
                text=True,
                capture_output=True,
                creationflags=NO_WINDOW,
                timeout=20,
            )
            err_txt = (res.stdout + "\n" + res.stderr).lower()
            if "incorrect password" in err_txt or "sorry, try again" in err_txt or "password is required" in err_txt:
                return False, "auth_failed"
            return True, "ok"
        except Exception as exc:
            return False, str(exc)

    def shutdown_cluster(self, sudo_password: str | None = None) -> dict[str, Any]:
        """Stop local tunnels, stop remote workloads, then power off worker first -> lead second."""
        self.stop_local_tunnels()

        def worker() -> None:
            cfg = self.store.effective()
            hosts = list(cfg.get("hosts", {}).values())
            ssh_hosts = [h for h in hosts if h.get("ssh_alias")]
            ssh_hosts.sort(key=lambda h: int(h.get("shutdown_order", 99)))
            if not ssh_hosts:
                self.log("No remote SSH hosts configured to shut down.")
                return

            self.log("Stopping running AI containers & remote studio services on cluster hosts...")
            for host in ssh_hosts:
                hid = str(host.get("id", ""))
                alias = host["ssh_alias"]
                containers: list[str] = []
                extra_cmds: list[str] = []
                for mod in cfg.get("models", []):
                    ac = mod.get("adapter_config") or {}
                    cname = str(ac.get("container_name") or "").strip()
                    is_cluster_mod = len(mod.get("exclusive_groups") or []) > 1
                    if cname and (mod.get("host_id") == hid or is_cluster_mod) and cname not in containers:
                        containers.append(cname)
                for env_item in cfg.get("environments", []):
                    if env_item.get("host_id") != hid:
                        continue
                    shut_cmd = str(env_item.get("shutdown_cmd") or env_item.get("stop_script") or "").strip()
                    if shut_cmd and shut_cmd not in extra_cmds:
                        extra_cmds.append(f"({shut_cmd}) >/dev/null 2>&1 || true")
                cmd_parts: list[str] = []
                if containers:
                    cmd_parts.append(f"docker stop {' '.join(containers)} >/dev/null 2>&1 || true")
                cmd_parts.extend(extra_cmds)
                if cmd_parts:
                    self.ssh_run(alias, "; ".join(cmd_parts), timeout=25)

            for idx, host in enumerate(ssh_hosts):
                alias = host["ssh_alias"]
                label = host.get("label", alias)
                self.log(f"Powering off {label} ({alias})...")
                ok, reason = self._poweroff_host(alias, sudo_password)
                if not ok:
                    if reason in ("sudo_required", "auth_failed"):
                        self.log(f"Sudo password required or invalid for {label}. Prompting in UI...")
                        self._emit("sudo_required", {"host_label": label, "reason": reason})
                    else:
                        self.log(f"Failed to power off {label}: {reason}")
                    self.refresh_status()
                    return

                self.log(f"{label} poweroff triggered. Waiting for {alias} to go offline...")
                is_last = idx == len(ssh_hosts) - 1
                if not is_last:
                    for _ in range(15):
                        rc_chk, _ = self.ssh_run(alias, "true", timeout=3)
                        if rc_chk != 0:
                            break
                        time.sleep(2)
                else:
                    ip = host.get("ip", "")
                    samba_port = int(host.get("samba_port", 445) or 0)
                    if ip and samba_port:
                        for _ in range(10):
                            if not is_tcp_open(ip, samba_port, timeout=0.6):
                                break
                            time.sleep(1.5)

            self.log("Cluster shutdown sequence complete.")
            self.refresh_status()

        threading.Thread(target=worker, daemon=True).start()
        return {"started": True}
