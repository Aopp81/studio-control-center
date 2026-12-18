"""Process lifecycle, SSH tunnel sweeping, MCPO bridges, browser launching, and folder browsing."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any

from .probes import NO_WINDOW, is_tcp_open

DETACHED_FLAGS = (
    (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | NO_WINDOW
    )
    if os.name == "nt"
    else 0
)

DETACHED_GUI_FLAGS = (
    (getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    if os.name == "nt"
    else 0
)

NEW_CONSOLE_FLAGS = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) if os.name == "nt" else 0


def _gui_startupinfo() -> Any:
    """Force SW_SHOWNORMAL so GUI/browser children never inherit SW_HIDE from VBS/pythonw/headless runners."""
    if os.name != "nt":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
    si.wShowWindow = 1  # SW_SHOWNORMAL
    return si


class ProcessOpsMixin:
    """Local process, bridge, tunnel, browser, and directory operations."""

    def spawn_detached(
        self,
        label: str,
        args: list[str],
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.Popen[Any]:
        self.log(f"Starting {label} (detached background)...")
        kwargs: dict[str, Any] = {
            "cwd": cwd,
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = DETACHED_FLAGS
        else:
            kwargs["start_new_session"] = True
        p = subprocess.Popen(args, **kwargs)
        with self._lock:
            self._managed_procs = [(lbl, pr) for lbl, pr in self._managed_procs if pr.poll() is None]
            self._managed_procs.append((label, p))
        return p

    def stop_tunnel_port(self, local_port: int) -> int:
        stopped = 0
        port_tag = f":{local_port}"
        with self._lock:
            kept: list[tuple[str, subprocess.Popen[Any]]] = []
            for label, p in self._managed_procs:
                if port_tag in label:
                    if p.poll() is None:
                        self._kill_pid(p.pid)
                        stopped += 1
                else:
                    kept.append((label, p))
            self._managed_procs = kept

        if os.name == "nt":
            ps_kill = (
                "$killed = 0; "
                f"Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like '*127.0.0.1:{local_port}:*' -and $_.Name -match 'ssh' }} | ForEach-Object {{ "
                "  try { taskkill /F /T /PID $_.ProcessId | Out-Null; $killed++ } catch {} "
                "}; Write-Output $killed"
            )
            try:
                res = subprocess.check_output(
                    ["powershell.exe", "-NoProfile", "-Command", ps_kill],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    creationflags=NO_WINDOW,
                ).strip()
                if res.isdigit():
                    stopped += int(res)
            except Exception:
                pass
        else:
            res = subprocess.run(
                ["pkill", "-f", f"127.0.0.1:{local_port}:"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if res.returncode == 0:
                stopped += 1

        if stopped:
            self.log(f"Closed stale SSH tunnel (:{local_port}).")
        return stopped

    @staticmethod
    def _kill_pid(pid: int) -> None:
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=NO_WINDOW,
                )
            else:
                os.kill(pid, 15)
        except Exception:
            pass

    def _build_opencode_env(self) -> dict[str, str]:
        env = os.environ.copy()
        lead = self.get_host("lead")
        key_env_name = str(lead.get("api_key_env") or "STUDIO_LLAMA_SWAP_API_KEY").strip()
        legacy_env_name = "SPARK_LLAMA_SWAP_API_KEY"
        if not env.get(key_env_name) and not env.get(legacy_env_name):
            lead_ssh = lead.get("ssh_alias", "")
            ls_cfg = str(lead.get("llama_swap_config") or "").strip()
            if lead_ssh and ls_cfg:
                rc, key_out = self.ssh_run(
                    lead_ssh,
                    f"awk '/^  - \"/{{gsub(/\"/,\"\",$2); print $2; exit}}' {ls_cfg}",
                )
                key = key_out.splitlines()[0].strip() if rc == 0 and key_out.strip() else ""
                if key:
                    env[key_env_name] = key
                    env[legacy_env_name] = key
                    self.log("Loaded lead host llama-swap API key into OpenCode environment (memory-only).")
        return env

    def _start_and_verify_opencode_serve(
        self,
        label: str,
        oc_args: list[str],
        *,
        port: int,
        cwd: str,
        env: dict[str, str],
        timeout_secs: float = 10.0,
        poll_interval: float = 0.4,
    ) -> tuple[bool, str]:
        """Spawn `opencode serve` and strictly verify that 127.0.0.1:<port> actually binds.

        Detects premature process exit immediately (e.g., missing `opencode.cmd` on PATH)
        rather than burning the full timeout or falsely reporting ready.
        """
        try:
            proc = self.spawn_detached(label, oc_args, cwd=cwd, env=env)
        except Exception as exc:
            return False, f"failed to spawn process: {exc}"

        def _opencode_cli_hint() -> str:
            cands = ("opencode.cmd", "opencode.exe", "opencode") if os.name == "nt" else ("opencode",)
            if any(shutil.which(c) for c in cands):
                return ""
            return " ('opencode' CLI not found on PATH — install opencode-ai and restart the daemon/agent)"

        deadline = time.monotonic() + max(0.2, float(timeout_secs))
        step = max(0.05, float(poll_interval))
        while time.monotonic() < deadline:
            if self.tcp_open("127.0.0.1", port, timeout=0.3):
                return True, ""
            rc = proc.poll()
            if rc is not None:
                # One brief grace check in case a wrapper exited after spawning a child listener
                time.sleep(min(0.2, step))
                if self.tcp_open("127.0.0.1", port, timeout=0.3):
                    return True, ""
                hint = _opencode_cli_hint()
                return False, f"process exited prematurely (rc={rc}) before binding :{port}{hint}"
            time.sleep(step)

        if self.tcp_open("127.0.0.1", port, timeout=0.3):
            return True, ""
        hint = _opencode_cli_hint()
        return False, f"timed out after {timeout_secs:.0f}s waiting for 127.0.0.1:{port} to listen{hint}"

    def _ensure_owui_bridges(self) -> None:
        cfg = self.store.effective()
        lead = self.get_host("lead")
        lead_ip = lead.get("ip", "")
        lead_user = lead.get("ssh_user", "")
        lead_target = f"{lead_user}@{lead_ip}" if lead_user and lead_ip else lead.get("ssh_alias", "")

        # Start MCPO bridges for configured environments
        seen_ports: set[int] = set()
        reverse_args: list[str] = []
        spawned_mcpo: list[tuple[str, int, subprocess.Popen[Any]]] = []
        for env_item in cfg.get("environments", []):
            if not env_item.get("enabled", True):
                continue
            mode = env_item.get("bridge_mode", "")
            lport = int(env_item.get("local_port", 0) or 0)
            rport = int(env_item.get("effective_remote_port", env_item.get("remote_port", 0)) or 0)
            if mode == "mcpo" and lport and lport not in seen_ports:
                seen_ports.add(lport)
                mcpo_cmd = env_item.get("mcpo_cmd", "").strip()
                if mcpo_cmd:
                    # Skip davinci bridge if configured binary does not exist locally
                    if env_item.get("app_kind") == "davinci":
                        dv_exe = cfg.get("paths", {}).get("davinci_mcp_exe", "")
                        if dv_exe and not os.path.exists(dv_exe):
                            continue
                    if not self.tcp_open("127.0.0.1", lport, 0.3):
                        lbl = f"{env_item['label']} MCPO (:{lport})"
                        if os.name == "nt":
                            proc = self.spawn_detached(lbl, ["cmd.exe", "/c", mcpo_cmd])
                        else:
                            proc = self.spawn_detached(lbl, shlex.split(mcpo_cmd))
                        spawned_mcpo.append((lbl, lport, proc))
            if mode in ("mcpo", "streamable_http") and lport and rport:
                spec = f"172.17.0.1:{rport}:127.0.0.1:{lport}"
                if spec not in reverse_args:
                    reverse_args.extend(["-R", spec])

        if spawned_mcpo:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if all(self.tcp_open("127.0.0.1", lp, 0.2) or pr.poll() is not None for _, lp, pr in spawned_mcpo):
                    break
                time.sleep(0.3)
            for lbl, lp, pr in spawned_mcpo:
                if not self.tcp_open("127.0.0.1", lp, 0.25):
                    rc = pr.poll()
                    if rc is not None:
                        self.log(f"ERROR: {lbl} exited prematurely (rc={rc}) and failed to bind 127.0.0.1:{lp}.")
                    else:
                        self.log(f"WARNING: {lbl} has not bound 127.0.0.1:{lp} yet (still starting).")

        if reverse_args and lead_target:
            if not spawned_mcpo:
                time.sleep(0.5)
            ssh_bin = "ssh.exe" if os.name == "nt" else "ssh"
            tunnel_proc = self.spawn_detached(
                "Combined OWUI Reverse Tunnel",
                [
                    ssh_bin, "-N",
                    *reverse_args,
                    "-o", "BatchMode=yes",
                    "-o", "ServerAliveInterval=30",
                    "-o", "ServerAliveCountMax=3",
                    "--",
                    lead_target,
                ],
            )
            time.sleep(0.6)
            rc = tunnel_proc.poll()
            if rc is not None:
                self.log(
                    f"ERROR: Combined OWUI Reverse Tunnel to {lead_target} exited immediately (rc={rc}); "
                    "check SSH connectivity and remote port conflicts."
                )

    def stop_local_tunnels(self) -> dict[str, Any]:
        count = 0
        with self._lock:
            kept_broker: list[tuple[str, subprocess.Popen[Any]]] = []
            procs: list[tuple[str, subprocess.Popen[Any]]] = []
            for label, p in self._managed_procs:
                if "Worker Broker Tunnel" in label and p.poll() is None:
                    kept_broker.append((label, p))
                else:
                    procs.append((label, p))
            self._managed_procs = kept_broker
            self._active_session = None
        self._emit("session_updated", {"active_session": None})
        for label, p in procs:
            if p.poll() is None:
                self._kill_pid(p.pid)
                count += 1
                self.log(f"Stopped {label} (PID {p.pid}).")

        if os.name == "nt":
            ps_sweep = (
                "$patterns = @('127.0.0.1:8010:127.0.0.1:8010','127.0.0.1:7870:127.0.0.1:7870',"
                "'172.17.0.1:8005:127.0.0.1:8005','--port 8005','--port 8006','--port 8008','web --hostname 127.0.0.1','serve --hostname 127.0.0.1'); "
                "$killed = 0; "
                "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine } | ForEach-Object { "
                "  $cmd = $_.CommandLine; "
                "  foreach ($pat in $patterns) { "
                "    if ($cmd -like \"*$pat*\" -and $_.Name -match 'ssh|cmd|uv|python|opencode|bun|node') { "
                "      try { taskkill /F /T /PID $_.ProcessId | Out-Null; $killed++ } catch {} ; break "
                "    } "
                "  } "
                "}; Write-Output $killed"
            )
            try:
                res = subprocess.check_output(
                    ["powershell.exe", "-NoProfile", "-Command", ps_sweep],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    creationflags=NO_WINDOW,
                ).strip()
                if res.isdigit():
                    count += int(res)
            except Exception:
                pass
        else:
            for pat in (
                "127.0.0.1:8010:127.0.0.1:8010",
                "127.0.0.1:7870:127.0.0.1:7870",
                "172.17.0.1:8005:127.0.0.1:8005",
                "--port 8005",
                "--port 8006",
                "--port 8008",
                "web --hostname 127.0.0.1",
                "serve --hostname 127.0.0.1",
            ):
                r = subprocess.run(["pkill", "-f", pat], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if r.returncode == 0:
                    count += 1

        self.log(f"Stopped {count} local tunnel / bridge / OpenCode Web process(es).")
        self.refresh_status()
        return {"stopped_count": count}

    @staticmethod
    def _resolve_windows_default_browser() -> str | None:
        """Read the user's actual Windows default HTTP browser executable (supports Win 11 UserChoiceLatest + Win 10 UserChoice)."""
        if os.name != "nt":
            return None
        try:
            import winreg

            prog_id = ""
            # Windows 11 24H2+ stores the active default under UserChoiceLatest\ProgId
            for subkey in (
                r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoiceLatest\ProgId",
                r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoiceLatest\ProgId",
                r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
                r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice",
            ):
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as k:
                        val, _ = winreg.QueryValueEx(k, "ProgId")
                        if val:
                            prog_id = str(val).strip()
                            break
                except OSError:
                    continue
            if not prog_id:
                return None
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"{prog_id}\shell\open\command") as ck:
                cmd_tpl, _ = winreg.QueryValueEx(ck, "")
            if not cmd_tpl:
                return None
            s = str(cmd_tpl).strip()
            if s.startswith('"'):
                end = s.find('"', 1)
                exe = s[1:end] if end > 1 else ""
            else:
                exe = s.split()[0]
            if exe and os.path.exists(exe):
                return exe
        except Exception:
            return None
        return None

    def _open_browser_url(self, url: str) -> None:
        """Open URL reliably in the OS system default browser (handling query strings & '&' cleanly)."""
        if not url or not url.startswith(("http://", "https://")):
            return
        if os.name == "nt":
            # Launch the user's real default browser directly (Win 11 UserChoiceLatest) so
            # complex query strings (e.g., /tab.html?url=...&node=...&app=...) never trip
            # explorer.exe's Shell-parsing quirk (which opens File Explorer instead of a browser).
            browser_exe = self._resolve_windows_default_browser()
            if browser_exe:
                try:
                    subprocess.Popen(
                        [browser_exe, url],
                        creationflags=DETACHED_GUI_FLAGS,
                        startupinfo=_gui_startupinfo(),
                    )
                    return
                except Exception:
                    pass
            try:
                os.startfile(url)  # ShellExecuteW handles full URLs without opening File Explorer
                return
            except Exception:
                pass
        try:
            webbrowser.open_new_tab(url)
        except Exception:
            webbrowser.open(url)

    def list_directories(self, raw_path: str = "") -> dict[str, Any]:
        """List subdirectories (or OS drive roots) for the In-App Folder Browser modal."""
        cfg = self.store.effective()
        projects_root = cfg.get("paths", {}).get("projects_root", "")
        drives: list[str] = []
        if os.name == "nt":
            for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                drv = f"{letter}:\\"
                if os.path.exists(drv):
                    drives.append(drv)
        else:
            drives = ["/", str(Path.home())]

        target_str = (raw_path or "").strip()
        if not target_str:
            target_str = projects_root if (projects_root and os.path.exists(projects_root)) else str(Path.home())

        target = Path(target_str)
        if not target.exists() or not target.is_dir():
            target = Path(projects_root) if (projects_root and os.path.exists(projects_root)) else Path.home()

        resolved = target.resolve()
        parent_str = str(resolved.parent) if resolved.parent != resolved else ""

        entries: list[dict[str, Any]] = []
        try:
            for item in sorted(resolved.iterdir(), key=lambda p: p.name.lower()):
                try:
                    if not item.is_dir():
                        continue
                    entries.append({
                        "name": item.name,
                        "path": str(item),
                        "has_opencode": (item / "opencode.json").exists(),
                        "has_scene_state": (item / "SCENE_STATE.md").exists(),
                    })
                except OSError:
                    continue
        except OSError as exc:
            return {
                "path": str(resolved),
                "parent": parent_str,
                "projects_root": projects_root,
                "drives": drives,
                "entries": [],
                "error": str(exc),
            }

        return {
            "path": str(resolved),
            "parent": parent_str,
            "projects_root": projects_root,
            "drives": drives,
            "entries": entries,
            "error": "",
        }

    def browse_folder_native(self) -> str | None:
        """Open a native OS directory picker dialog (brought to front above the web UI window)."""
        cfg = self.store.effective()
        initial = cfg.get("paths", {}).get("projects_root", "")
        if not initial or not os.path.exists(initial):
            initial = str(Path.home())

        # Use a 1x1 alpha-0 topmost Tk owner (not withdrawn, and WITHOUT CREATE_NO_WINDOW)
        # so Windows 11's modern IFileOpenDialog folder picker reliably pops to the foreground.
        tk_script = (
            "import sys, tkinter as tk; from tkinter import filedialog; "
            "r = tk.Tk(); r.overrideredirect(True); r.geometry('1x1+10+10'); "
            "r.attributes('-alpha', 0.0); r.attributes('-topmost', True); "
            "r.deiconify(); r.lift(); r.focus_force(); r.update(); "
            "p = filedialog.askdirectory(initialdir=sys.argv[1], title='Select Studio Project Folder', parent=r); "
            "r.destroy(); print(p or '', flush=True)"
        )
        try:
            res = subprocess.run(
                [sys.executable, "-c", tk_script, initial],
                text=True,
                capture_output=True,
                startupinfo=_gui_startupinfo(),
                timeout=300,
            )
            out = (res.stdout or "").strip()
            if out:
                norm = os.path.normpath(out)
                self.log(f"Selected project folder -> {norm}")
                return norm
            if res.returncode != 0 and (res.stderr or "").strip():
                self.log(f"Folder picker note: {res.stderr.strip().splitlines()[-1]}")
            else:
                return None
        except Exception as exc:
            self.log(f"Folder picker note: {exc}")

        if os.name == "nt":
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$owner = New-Object System.Windows.Forms.Form; $owner.TopMost = $true; $owner.StartPosition = 'CenterScreen'; "
                "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
                "$dlg.Description = 'Select Studio Project Folder'; "
                f"$dlg.SelectedPath = '{initial.replace(chr(39), chr(39)*2)}'; "
                "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }; "
                "$owner.Dispose()"
            )
            try:
                out = subprocess.check_output(
                    ["powershell.exe", "-NoProfile", "-STA", "-Command", ps_script],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=300,
                ).strip()
                return os.path.normpath(out) if out else None
            except Exception:
                return None
        return None
