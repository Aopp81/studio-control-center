"""Local 127.0.0.1 HTTP/SSE daemon and static web UI server for Studio Control Center v2."""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import mimetypes
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__
from .config_store import (
    ConfigStore,
    default_user_config_dir,
    discover_local_node,
    list_starter_presets,
    resolve_asset_dir,
)
from .launcher_core import DETACHED_GUI_FLAGS, LauncherCore, SparkOwnershipError
from .probes import NO_WINDOW, find_free_port, is_tcp_open
from .workers import resolve_worker_token

MAX_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB (for .zip bundle uploads)


def _find_app_browser() -> str | None:
    """Locate a Chromium-based browser (preferring user's default Brave/Chrome/Edge) for frameless --app= window launching."""
    candidates: list[str] = []
    if os.name == "nt":
        default_exe = LauncherCore._resolve_windows_default_browser()
        if default_exe and Path(default_exe).name.lower() in ("brave.exe", "chrome.exe", "msedge.exe", "vivaldi.exe"):
            candidates.append(default_exe)
        for root in (
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ):
            if not root:
                continue
            candidates.extend([
                os.path.join(root, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
                os.path.join(root, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe"),
            ])
        for name in ("brave.exe", "chrome.exe", "msedge.exe"):
            hit = shutil.which(name)
            if hit:
                candidates.append(hit)
    elif sys.platform == "darwin":
        candidates.extend([
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        ])
    else:
        for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
            hit = shutil.which(name)
            if hit:
                candidates.append(hit)

    for c in candidates:
        if c and os.path.exists(c):
            return c
    return None


def open_app_window(url: str) -> bool:
    """Open URL in a frameless Edge/Chrome app window, falling back to default browser."""
    browser = _find_app_browser()
    if browser:
        try:
            args = [browser, f"--app={url}", "--window-size=1180,860"]
            if os.name == "nt":
                si = subprocess.STARTUPINFO()
                si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
                si.wShowWindow = 1
                subprocess.Popen(args, creationflags=DETACHED_GUI_FLAGS, startupinfo=si)
            else:
                subprocess.Popen(args, start_new_session=True)
            return True
        except Exception:
            pass
    webbrowser.open(url)
    return False


class StudioHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        core: LauncherCore,
        web_dir: Path,
        *,
        agent_mode: bool = False,
        auth_token: str = "",
    ):
        self.core = core
        self.web_dir = web_dir.resolve()
        self.agent_mode = agent_mode
        self.auth_token = auth_token
        super().__init__(server_address, StudioRequestHandler)

    def server_close(self) -> None:
        try:
            self.core.stop_agent_broker_tunnel()
        except Exception:
            pass
        super().server_close()


class StudioRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress noisy per-request stderr logs
        return

    @property
    def core(self) -> LauncherCore:
        return self.server.core  # type: ignore[attr-defined]

    @property
    def web_dir(self) -> Path:
        return self.server.web_dir  # type: ignore[attr-defined]

    @property
    def auth_token(self) -> str:
        return getattr(self.server, "auth_token", "")

    @property
    def agent_mode(self) -> bool:
        return bool(getattr(self.server, "agent_mode", False))

    def _require_auth(self) -> bool:
        """If server has an auth_token (worker agent mode), enforce Bearer/X-Studio-Token."""
        expected = self.auth_token
        if not expected:
            return True
        auth_hdr = (self.headers.get("Authorization") or "").strip()
        provided = ""
        if auth_hdr.lower().startswith("bearer "):
            provided = auth_hdr[7:].strip()
        if not provided:
            provided = (self.headers.get("X-Studio-Token") or "").strip()
        if provided and hmac.compare_digest(provided, expected):
            return True
        self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized: missing or invalid Studio worker token."})
        return False

    def _check_csrf_and_host(self, *, require_json_ct: bool = False, allow_zip: bool = False) -> bool:
        """Defend Master loopback endpoints against cross-origin browser CSRF & DNS rebinding."""
        if self.agent_mode:
            return True
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        host_only = host_hdr.split(":", 1)[0]
        if host_only and host_only not in ("127.0.0.1", "localhost", "[::1]"):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden Host header."})
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            parsed_o = urllib.parse.urlsplit(origin)
            if (parsed_o.hostname or "").lower() not in ("127.0.0.1", "localhost"):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden cross-origin request."})
                return False
        if require_json_ct:
            ctype = (self.headers.get("Content-Type") or "").lower()
            ok_ct = "application/json" in ctype or (allow_zip and "application/zip" in ctype)
            if not ok_ct:
                self._send_json(
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    {"error": "Expected Content-Type: application/json."},
                )
                return False
        return True

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self) -> bytes:
        if getattr(self, "_body_consumed", False):
            return getattr(self, "_cached_body", b"")
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            self.close_connection = True
            raise ValueError("Transfer-Encoding: chunked is not supported; send Content-Length.")
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length < 0 or length > MAX_BODY_BYTES:
            self.close_connection = True
            raise ValueError("Request body too large.")
        data = self.rfile.read(length) if length else b""
        self._body_consumed = True
        self._cached_body = data
        return data

    def _drain_unread_body(self) -> None:
        """Ensure any unread HTTP/1.1 request body is consumed so keep-alive sockets never desync."""
        if getattr(self, "_body_consumed", False):
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if 0 < length <= MAX_BODY_BYTES:
                self.rfile.read(length)
            elif length > MAX_BODY_BYTES:
                self.close_connection = True
        except Exception:
            self.close_connection = True
        finally:
            self._body_consumed = True

    def _read_json_body(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Expected JSON object.")
        return data

    def _serve_static(self, req_path: str) -> None:
        rel = "index.html" if req_path in ("", "/") else req_path.lstrip("/")
        target = (self.web_dir / rel).resolve()
        if not target.is_relative_to(self.web_dir) or not target.exists() or not target.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif target.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif target.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        data = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _handle_sse(self) -> None:
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        q = self.core.subscribe()
        try:
            # Send initial hello comment immediately so client connects cleanly
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    pkt = q.get(timeout=20.0)
                    ev = pkt.get("event", "message")
                    payload = json.dumps(pkt.get("data", {}))
                    msg = f"event: {ev}\ndata: {payload}\n\n".encode("utf-8")
                    self.wfile.write(msg)
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.core.unsubscribe(q)

    def do_GET(self) -> None:
        try:
            self._handle_get()
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def _handle_get(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if not self._require_auth():
            return

        if path == "/api/health":
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "version": __version__, "mode": "agent" if self.agent_mode else "master"},
            )
            return

        if path in ("/status", "/api/worker/status"):
            self._send_json(HTTPStatus.OK, self.core.get_agent_status())
            return

        if path in ("/capabilities", "/api/worker/capabilities"):
            self._send_json(HTTPStatus.OK, self.core.get_agent_capabilities())
            return

        if path == "/api/workers":
            self._send_json(HTTPStatus.OK, self.core.get_workers_overview())
            return

        if path == "/api/ports/arbitration":
            self._send_json(HTTPStatus.OK, self.core.port_arbitrator.compute_port_map(self.core.store.effective()))
            return

        m_wstate = re.fullmatch(r"/api/workers/([a-z0-9][a-z0-9_-]*)/state", path)
        if m_wstate:
            try:
                self._send_json(HTTPStatus.OK, self.core.get_worker_remote_state(m_wstate.group(1)))
            except ValueError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            return

        if path == "/api/state":
            snap = self.core.get_snapshot()
            snap["projects"] = self.core.list_projects()
            snap["version"] = __version__
            self._send_json(HTTPStatus.OK, snap)
            return

        if path == "/api/events":
            self._handle_sse()
            return

        if path == "/api/projects":
            self._send_json(HTTPStatus.OK, self.core.list_projects())
            return

        if path == "/api/fs/list":
            if self.agent_mode:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Disabled in agent mode."})
                return
            qs = urllib.parse.parse_qs(parsed.query)
            raw_path = qs.get("path", [""])[0]
            self._send_json(HTTPStatus.OK, self.core.list_directories(raw_path))
            return

        if path == "/api/prompts":
            qs = urllib.parse.parse_qs(parsed.query)
            env_id = qs.get("env_id", [""])[0]
            env_ids_raw = qs.get("env_ids", [""])[0]
            env_ids = [x.strip() for x in env_ids_raw.split(",") if x.strip()] if env_ids_raw else None
            model_id = qs.get("model_id", [""])[0]
            model_ids_raw = qs.get("model_ids", [""])[0]
            model_ids = [x.strip() for x in model_ids_raw.split(",") if x.strip()] if model_ids_raw else None
            project_dir = qs.get("project_dir", [""])[0]
            self._send_json(
                HTTPStatus.OK,
                self.core.get_prompt_state(env_id, model_id, project_dir, env_ids=env_ids, model_ids=model_ids),
            )
            return

        if path == "/api/preflight/combos":
            self._send_json(HTTPStatus.OK, {"verified_combos": self.core.verified_combos.get_all()})
            return

        if path == "/api/onboarding/meta":
            self._send_json(HTTPStatus.OK, self.core.get_onboarding_meta())
            return

        if path == "/api/assistant/settings":
            self._send_json(HTTPStatus.OK, self.core.get_assistant_settings())
            return

        if path == "/api/presets":
            self._send_json(HTTPStatus.OK, {"presets": list_starter_presets(self.core.store.presets_dir)})
            return

        if path == "/api/config/raw":
            self._send_json(
                HTTPStatus.OK,
                {
                    "cluster": self.core.store.cluster,
                    "node": self.core.store.node,
                    "cluster_path": str(self.core.store.cluster_path),
                    "node_path": str(self.core.store.node_path),
                },
            )
            return

        if path == "/api/bundle/export":
            try:
                zip_bytes, manifest = self.core.store.export_bundle_bytes()
                slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", manifest.get("cluster_name", "studio")).strip("-").lower() or "studio"
                fname = f"studio-bundle-{slug}.zip"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(zip_bytes)))
                self.send_header("X-Studio-Scrubbed-Count", str(manifest.get("scrubbed_fields_count", 0)))
                self.end_headers()
                self.wfile.write(zip_bytes)
                self.core.log(
                    f"Exported secret-free portable bundle '{fname}' "
                    f"({len(manifest['included_files'])} files, {manifest['scrubbed_fields_count']} secret field(s) scrubbed)."
                )
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        self._serve_static(path)

    def do_POST(self) -> None:
        self._body_consumed = False
        self._cached_body = b""
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        try:
            if not self._require_auth():
                return
            if not self._check_csrf_and_host(
                require_json_ct=(path != "/api/bundle/import"),
                allow_zip=(path == "/api/bundle/import"),
            ):
                return

            if path in ("/launch", "/stop", "/power"):
                if not self.agent_mode:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": f"{path} is only enabled in Worker --agent mode."})
                    return
                if path == "/launch":
                    body = self._read_json_body()
                    res = self.core.handle_agent_launch(body)
                    code = HTTPStatus.ACCEPTED if res.get("started", True) else HTTPStatus.CONFLICT
                    self._send_json(code, res)
                    return
                if path == "/stop":
                    res = self.core.stop_local_tunnels()
                    self._send_json(HTTPStatus.OK, {"ok": True, **res})
                    return
                body = self._read_json_body()
                res = self.core.handle_agent_power(
                    str(body.get("action", "")),
                    dry_run=bool(body.get("dry_run", False)),
                )
                self._send_json(HTTPStatus.ACCEPTED, res)
                return

            if self.agent_mode and path.startswith((
                "/api/config/",
                "/api/bundle/",
                "/api/cluster/",
                "/api/daemon/",
                "/api/workers",
                "/api/onboarding/",
                "/api/assistant/",
                "/api/ports/",
            )):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Endpoint disabled in Worker --agent mode."})
                return

            if path == "/api/workers":
                body = self._read_json_body()
                allow_update = bool(body.get("allow_update", True))
                profile = body.get("worker") if isinstance(body.get("worker"), dict) else body
                res = self.core.save_worker_profile(profile, allow_update=allow_update)
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/ports/lease":
                body = self._read_json_body()
                res = self.core.acquire_bridge_lease(str(body.get("node_id", "")))
                self._send_json(HTTPStatus.OK, res)
                return

            m_wact = re.fullmatch(r"/api/workers/([a-z0-9][a-z0-9_-]*)/(probe|wake|launch|stop|power|disconnect)", path)
            if m_wact:
                wid, act = m_wact.group(1), m_wact.group(2)
                body = self._read_json_body()
                if act == "probe":
                    res = self.core.probe_worker(
                        wid,
                        open_broker=bool(body.get("open_broker", True)),
                        timeout=float(body.get("timeout", 3.5)),
                    )
                    self._send_json(HTTPStatus.OK, res)
                elif act == "disconnect":
                    res = self.core.disconnect_worker(wid)
                    self._send_json(HTTPStatus.OK, res)
                elif act == "wake":
                    res = self.core.wake_worker(wid, poll_secs=int(body.get("poll_secs", 120)))
                    self._send_json(HTTPStatus.ACCEPTED, res)
                elif act == "launch":
                    res = self.core.proxy_worker_launch(wid, body)
                    self._send_json(HTTPStatus.ACCEPTED, res)
                elif act == "stop":
                    res = self.core.proxy_worker_stop(wid)
                    self._send_json(HTTPStatus.OK, res)
                elif act == "power":
                    res = self.core.proxy_worker_power(
                        wid,
                        str(body.get("action", "")),
                        dry_run=bool(body.get("dry_run", False)),
                    )
                    self._send_json(HTTPStatus.ACCEPTED, res)
                return

            if path == "/api/status/refresh":
                body = self._read_json_body()
                self.core.refresh_status(auto_select=bool(body.get("auto_select", False)))
                self._send_json(HTTPStatus.ACCEPTED, {"ok": True})
                return

            if path == "/api/projects":
                body = self._read_json_body()
                res = self.core.create_project(
                    str(body.get("name", "")),
                    str(body.get("app_kind", "blender")),
                    str(body.get("model_id", "")),
                )
                res["projects"] = self.core.list_projects()
                self._send_json(HTTPStatus.CREATED, res)
                return

            if path == "/api/projects/browse":
                chosen = self.core.browse_folder_native()
                self._send_json(HTTPStatus.OK, {"path": chosen or ""})
                return

            if path == "/api/prompts/context":
                body = self._read_json_body()
                e_ids = body.get("env_ids") if isinstance(body.get("env_ids"), list) else None
                m_ids = body.get("model_ids") if isinstance(body.get("model_ids"), list) else None
                ctx = self.core.get_prompt_context(
                    str(body.get("env_id", "")),
                    str(body.get("model_id", "")),
                    str(body.get("project_dir", "")),
                    env_ids=e_ids,
                    model_ids=m_ids,
                )
                self._send_json(HTTPStatus.OK, ctx)
                return

            if path == "/api/prompts/dispatch":
                body = self._read_json_body()
                e_ids = body.get("env_ids") if isinstance(body.get("env_ids"), list) else None
                m_ids = body.get("model_ids") if isinstance(body.get("model_ids"), list) else None
                res = self.core.dispatch_prompt(
                    target=str(body.get("target", "antigravity_prompt_md")),
                    env_id=str(body.get("env_id", "")),
                    model_id=str(body.get("model_id", "")),
                    project_dir=str(body.get("project_dir", "")),
                    body=str(body.get("body", "")),
                    include_context=bool(body.get("include_context", True)),
                    context_override=str(body.get("context_override", "")),
                    open_browser=bool(body.get("open_browser", True)),
                    env_ids=e_ids,
                    model_ids=m_ids,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/preflight/check":
                body = self._read_json_body()
                e_ids = body.get("env_ids") if isinstance(body.get("env_ids"), list) else None
                m_ids = body.get("model_ids") if isinstance(body.get("model_ids"), list) else None
                i_ids = body.get("iface_ids") if isinstance(body.get("iface_ids"), list) else None
                res = self.core.run_preflight(
                    env_id=str(body.get("env_id", "")),
                    model_id=str(body.get("model_id", "")),
                    iface_id=str(body.get("iface_id", "")),
                    project_dir=str(body.get("project_dir", "")),
                    env_ids=e_ids,
                    model_ids=m_ids,
                    iface_ids=i_ids,
                    quiet=bool(body.get("quiet", False)),
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/preflight/autofix":
                body = self._read_json_body()
                e_ids = body.get("env_ids") if isinstance(body.get("env_ids"), list) else None
                m_ids = body.get("model_ids") if isinstance(body.get("model_ids"), list) else None
                i_ids = body.get("iface_ids") if isinstance(body.get("iface_ids"), list) else None
                res = self.core.apply_safe_autofix(
                    fix_id=str(body.get("fix_id", "")),
                    env_id=str(body.get("env_id", "")),
                    model_id=str(body.get("model_id", "")),
                    iface_id=str(body.get("iface_id", "")),
                    project_dir=str(body.get("project_dir", "")),
                    env_ids=e_ids,
                    model_ids=m_ids,
                    iface_ids=i_ids,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/preflight/verify":
                body = self._read_json_body()
                e_ids = body.get("env_ids") if isinstance(body.get("env_ids"), list) else None
                m_ids = body.get("model_ids") if isinstance(body.get("model_ids"), list) else None
                i_ids = body.get("iface_ids") if isinstance(body.get("iface_ids"), list) else None
                ids_e = [str(x) for x in e_ids if str(x)] if e_ids else [str(body.get("env_id", ""))]
                ids_m = [str(x) for x in m_ids if str(x)] if m_ids else [str(body.get("model_id", ""))]
                ids_i = [str(x) for x in i_ids if str(x)] if i_ids else [str(body.get("iface_id", "opencode_web"))]
                last_res: dict[str, Any] = {}
                for eid in ids_e:
                    for mid in ids_m:
                        for iid in ids_i:
                            if eid and mid and iid:
                                last_res = self.core.mark_combo_verified(eid, mid, iid, str(body.get("note", "")))
                self._send_json(HTTPStatus.OK, last_res)
                return

            if path == "/api/onboarding/wizard/validate":
                body = self._read_json_body()
                res = self.core.validate_wizard_item(
                    str(body.get("kind", "")),
                    body.get("payload") if isinstance(body.get("payload"), dict) else {},
                    allow_update=bool(body.get("allow_update", False)),
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/onboarding/wizard/apply":
                body = self._read_json_body()
                res = self.core.apply_wizard_item(
                    str(body.get("kind", "")),
                    body.get("payload") if isinstance(body.get("payload"), dict) else {},
                    allow_update=bool(body.get("allow_update", False)),
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/onboarding/hf/inspect":
                body = self._read_json_body()
                res = self.core.inspect_hf_model(str(body.get("repo_id", "")))
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/onboarding/github/inspect":
                body = self._read_json_body()
                res = self.core.inspect_github_integration(str(body.get("repo", "")))
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/onboarding/ai-handoff":
                body = self._read_json_body()
                res = self.core.build_integration_handoff(
                    goal_kind=str(body.get("goal_kind", "model")),
                    user_notes=str(body.get("user_notes", "")),
                    hf_report=body.get("hf_report") if isinstance(body.get("hf_report"), dict) else None,
                    github_report=body.get("github_report") if isinstance(body.get("github_report"), dict) else None,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/onboarding/patch/validate":
                body = self._read_json_body()
                res = self.core.validate_config_patch_text(
                    str(body.get("raw_text", "")),
                    allow_update=bool(body.get("allow_update", False)),
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/onboarding/patch/apply":
                body = self._read_json_body()
                res = self.core.apply_config_patch_text(
                    str(body.get("raw_text", "")),
                    allow_update=bool(body.get("allow_update", False)),
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/session/launch":
                body = self._read_json_body()
                e_ids = body.get("env_ids") if isinstance(body.get("env_ids"), list) else None
                m_ids = body.get("model_ids") if isinstance(body.get("model_ids"), list) else None
                i_ids = body.get("iface_ids") if isinstance(body.get("iface_ids"), list) else None
                res = self.core.launch_session(
                    str(body.get("env_id", "")),
                    str(body.get("model_id", "")),
                    str(body.get("iface_id", "")),
                    str(body.get("project_dir", "")),
                    env_ids=e_ids,
                    model_ids=m_ids,
                    iface_ids=i_ids,
                )
                code = HTTPStatus.ACCEPTED if res.get("started") else HTTPStatus.CONFLICT
                self._send_json(code, res)
                return

            if path == "/api/tunnels/stop":
                res = self.core.stop_local_tunnels()
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/fleet/stop-all":
                res = self.core.stop_all_connections()
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/baseline/restore":
                res = self.core.restore_baseline()
                self._send_json(HTTPStatus.ACCEPTED, res)
                return

            if path == "/api/samba/remount":
                res = self.core.remount_samba()
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/cluster/shutdown":
                body = self._read_json_body()
                pw = body.get("sudo_password")
                res = self.core.shutdown_cluster(sudo_password=str(pw) if pw else None)
                self._send_json(HTTPStatus.ACCEPTED, res)
                return

            if path == "/api/open-url":
                body = self._read_json_body()
                url = str(body.get("url", "")).strip()
                if not url.startswith(("http://", "https://")):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid URL"})
                    return
                self.core._open_browser_url(url)
                self.core.log(f"Opened URL -> {url}")
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            if path == "/api/presets/apply":
                body = self._read_json_body()
                preset_id = str(body.get("preset_id", "")).strip()
                res = self.core.store.apply_starter_preset(preset_id)
                self.core.log(f"Applied starter preset '{preset_id}' ({res['cluster_name']}).")
                self.core._emit("config_updated", {"config": res["config"]})
                self.core.refresh_status()
                self._send_json(HTTPStatus.OK, {**res, "projects": self.core.list_projects()})
                return

            if path == "/api/config/reload":
                eff = self.core.store.reload()
                self.core.log("Reloaded cluster_config.json and node_config.json.")
                self.core._emit("config_updated", {"config": eff})
                self.core.refresh_status()
                self._send_json(HTTPStatus.OK, {"config": eff, "projects": self.core.list_projects()})
                return

            if path == "/api/daemon/restart":
                body = self._read_json_body()
                dry_run = bool(body.get("dry_run", False))
                port = int(self.server.server_address[1])
                repo_root = Path(__file__).resolve().parents[2]
                runner = repo_root / "run_studio_v2.py"
                base_cmd = [sys.executable, str(runner)] if runner.exists() else [sys.executable, "-m", "studio_core.server"]
                cmd = [
                    *base_cmd,
                    "--config-dir",
                    str(self.core.store.config_dir),
                    "--web-dir",
                    str(self.web_dir),
                    "--port",
                    str(port),
                    "--wait-port",
                    "10",
                    "--no-browser",
                ]
                if dry_run:
                    self._send_json(
                        HTTPStatus.ACCEPTED,
                        {"ok": True, "restarting": False, "dry_run": True, "port": port, "command": cmd},
                    )
                    return

                self.core.log(f"Restarting Studio Control Center daemon on :{port}...")
                self.close_connection = True
                self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "restarting": True, "port": port})
                try:
                    self.wfile.flush()
                except Exception:
                    pass

                srv = self.server

                def _do_restart() -> None:
                    time.sleep(0.2)
                    kwargs: dict[str, Any] = {
                        "cwd": str(repo_root),
                        "stdin": subprocess.DEVNULL,
                        "stdout": subprocess.DEVNULL,
                        "stderr": subprocess.DEVNULL,
                        "close_fds": True,
                    }
                    if os.name == "nt":
                        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | NO_WINDOW
                    else:
                        kwargs["start_new_session"] = True
                    try:
                        # Spawn first with --wait-port 10, then exit immediately so OS releases port cleanly
                        subprocess.Popen(cmd, **kwargs)
                        time.sleep(0.1)
                        try:
                            srv.socket.close()
                        except Exception:
                            pass
                    finally:
                        os._exit(0)

                threading.Thread(target=_do_restart, daemon=True).start()
                return

            if path == "/api/config/discover":
                body = self._read_json_body()
                apply_now = bool(body.get("apply", False))
                discovered, report = discover_local_node(self.core.store.cluster, existing_node=self.core.store.node)
                if apply_now:
                    self.core.store.save_node(discovered)
                    eff = self.core.store.effective()
                    self.core._emit("config_updated", {"config": eff})
                    self.core.log("Ran local node discovery and saved updated node_config.json.")
                self._send_json(HTTPStatus.OK, {"node_config": discovered, "report": report, "applied": apply_now})
                return

            if path == "/api/bundle/import":
                ctype = self.headers.get("Content-Type", "")
                if "application/json" in ctype:
                    body = self._read_json_body()
                    b64 = str(body.get("zip_base64", ""))
                    if not b64:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing zip_base64"})
                        return
                    zip_bytes = base64.b64decode(b64)
                    apply_node = bool(body.get("apply_discovered_node", True))
                else:
                    zip_bytes = self._read_body()
                    qs = urllib.parse.parse_qs(parsed.query)
                    apply_node = qs.get("apply_discovered_node", ["1"])[0] != "0"

                result = self.core.store.import_bundle_bytes(zip_bytes, apply_discovered_node=apply_node)
                eff = self.core.store.effective()
                self.core._emit("config_updated", {"config": eff})
                self.core.log(
                    f"Imported portable bundle '{result['cluster_name']}' "
                    f"({len(result['extracted_templates'])} template file(s), "
                    f"{len(result['discovery_report']['found_apps'])} local app(s) discovered)."
                )
                self.core.refresh_status()
                self._send_json(HTTPStatus.OK, {"result": result, "config": eff, "projects": self.core.list_projects()})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})
        except SparkOwnershipError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
        finally:
            self._drain_unread_body()

    def do_PUT(self) -> None:
        self._body_consumed = False
        self._cached_body = b""
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        try:
            if not self._require_auth():
                return
            if not self._check_csrf_and_host(require_json_ct=True):
                return
            if self.agent_mode:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "PUT endpoints are disabled in Worker --agent mode."})
                return
            body = self._read_json_body()
            if path == "/api/config/cluster":
                errs = self.core.store.save_cluster(body)
                if errs:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"errors": errs})
                    return
                eff = self.core.store.effective()
                self.core.log("Saved cluster_config.json.")
                self.core._emit("config_updated", {"config": eff})
                self.core.refresh_status()
                self._send_json(HTTPStatus.OK, {"config": eff})
                return

            if path == "/api/config/node":
                errs = self.core.store.save_node(body)
                if errs:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"errors": errs})
                    return
                eff = self.core.store.effective()
                self.core.log("Saved node_config.json.")
                self.core._emit("config_updated", {"config": eff})
                self.core.refresh_status()
                self._send_json(HTTPStatus.OK, {"config": eff, "projects": self.core.list_projects()})
                return

            if path == "/api/prompts/draft":
                res = self.core.save_prompt_draft(
                    str(body.get("project_dir", "")),
                    body=str(body.get("body", "")),
                    include_context=bool(body.get("include_context", True)),
                    context_override=str(body.get("context_override", "")),
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/assistant/settings":
                res = self.core.save_assistant_settings(body)
                self._send_json(HTTPStatus.OK, res)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})
        except SparkOwnershipError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
        finally:
            self._drain_unread_body()

    def do_DELETE(self) -> None:
        self._body_consumed = False
        self._cached_body = b""
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        try:
            if not self._require_auth():
                return
            if not self._check_csrf_and_host(require_json_ct=False):
                return
            if self.agent_mode:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "DELETE endpoints are disabled in Worker --agent mode."})
                return
            if path == "/api/prompts/history":
                qs = urllib.parse.parse_qs(parsed.query)
                project_dir = qs.get("project_dir", [""])[0]
                item_id = qs.get("id", [""])[0]
                res = self.core.delete_prompt_history(project_dir, item_id)
                self._send_json(HTTPStatus.OK, res)
                return

            m_wdel = re.fullmatch(r"/api/workers/([a-z0-9][a-z0-9_-]*)", path)
            if m_wdel:
                res = self.core.delete_worker_profile(m_wdel.group(1))
                self._send_json(HTTPStatus.OK, res)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})
        except SparkOwnershipError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
        finally:
            self._drain_unread_body()


def create_server(
    config_dir: Path,
    web_dir: Path,
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
    fallback_v1_path: Path | None = None,
    default_preset: str = "",
    initial_probe: bool = True,
    agent_mode: bool = False,
    auth_token: str = "",
    broker_ssh: str = "",
    broker_remote_port: int = 0,
    wait_port_secs: float = 0.0,
) -> tuple[StudioHTTPServer, int]:
    """Instantiate ConfigStore, LauncherCore, and StudioHTTPServer.

    Master mode binds strictly to 127.0.0.1.
    Worker --agent mode binds to 127.0.0.1 (for SSH broker) or Tailscale IP (requiring auth_token).
    """
    if not agent_mode and host != "127.0.0.1":
        raise ValueError("Master daemon must bind strictly to 127.0.0.1.")
    if agent_mode and (host != "127.0.0.1" or broker_ssh) and not auth_token.strip():
        raise ValueError("Worker --agent binding to a non-loopback address or --broker-ssh requires an auth token (--token-env).")

    store = ConfigStore(config_dir, fallback_v1_path=fallback_v1_path, default_preset=default_preset)
    core = LauncherCore(store)
    if store.bootstrapped_preset:
        core.log(
            f"First-run bootstrap: initialized cluster_config.json from starter preset '{store.bootstrapped_preset}' "
            "and ran local app auto-discovery."
        )
    core.agent_mode = agent_mode
    default_port = 8766 if agent_mode else int(store.node.get("ports", {}).get("daemon_port", 8765) or 8765)
    preferred = port if port is not None else default_port
    if wait_port_secs > 0 and preferred:
        deadline = time.time() + wait_port_secs
        while time.time() < deadline and is_tcp_open("127.0.0.1", preferred, timeout=0.15):
            time.sleep(0.15)
    bind_port = 0 if port == 0 else find_free_port(preferred)
    httpd = StudioHTTPServer(
        (host, bind_port),
        core,
        web_dir,
        agent_mode=agent_mode,
        auth_token=auth_token.strip(),
    )
    actual_port = int(httpd.server_address[1])
    core.daemon_port = actual_port
    if agent_mode and broker_ssh and broker_remote_port:
        core.start_agent_broker_tunnel(broker_ssh, broker_remote_port, actual_port)
    if initial_probe:
        core.refresh_status(auto_select=True)
    return httpd, actual_port


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Studio Control Center v2 (Model-Agnostic Daemon + Web UI / Worker Agent)")
    parser.add_argument("--config-dir", type=Path, default=default_user_config_dir(), help="Directory containing cluster_config.json & node_config.json")
    parser.add_argument("--web-dir", type=Path, default=resolve_asset_dir("web"), help="Directory containing static web UI assets")
    parser.add_argument("--preset", type=str, default="", help="Starter preset ID to bootstrap on first run when cluster_config.json does not exist")
    parser.add_argument("--port", type=int, default=None, help="HTTP port (default 8765 master / 8766 --agent)")
    parser.add_argument("--bind", type=str, default="127.0.0.1", help="Bind IP (127.0.0.1 for Master/SSH-broker; Tailscale IP for --agent)")
    parser.add_argument("--agent", action="store_true", help="Run in headless Worker Agent mode exposing /status, /capabilities, /launch, /stop, /power")
    parser.add_argument("--token-env", type=str, default="STUDIO_WORKER_TOKEN", help="Env var holding shared Bearer token for --agent mode")
    parser.add_argument("--broker-ssh", type=str, default="", help="Optional outbound SSH broker alias (e.g. my-linux-host) for zero-inbound-LAN worker mode")
    parser.add_argument("--broker-remote-port", type=int, default=8775, help="Remote loopback port on SSH broker host (used with --broker-ssh)")
    parser.add_argument("--no-browser", action="store_true", help="Run daemon without opening a browser window")
    parser.add_argument("--no-initial-probe", action="store_true", help="Skip automatic startup status probe")
    parser.add_argument("--wait-port", type=float, default=0.0, help="Seconds to wait for --port to become free before binding (used on restart)")
    args = parser.parse_args(argv)

    auth_token = resolve_worker_token({"token_env": args.token_env}) if args.agent else ""
    if args.agent and not auth_token:
        print(
            f"WARNING: Running --agent without {args.token_env} set (only loopback 127.0.0.1 is allowed unauthenticated).",
            file=sys.stderr,
            flush=True,
        )

    # Single-instance desktop UX: if Master is already healthy on the preferred port, just re-open its app window
    if not args.agent and not args.no_browser and args.port != 0:
        try:
            probe_port = args.port
            if probe_port is None:
                node_file = args.config_dir / "node_config.json"
                if node_file.exists():
                    probe_port = int(json.loads(node_file.read_text(encoding="utf-8")).get("ports", {}).get("daemon_port", 8765) or 8765)
                else:
                    probe_port = 8765
            import urllib.request
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{probe_port}/api/health", timeout=0.6) as resp:
                if resp.status == 200 and json.loads(resp.read().decode("utf-8")).get("ok"):
                    url = f"http://127.0.0.1:{probe_port}/"
                    open_app_window(url)
                    print(f"Studio Control Center v2 already running at {url} (opened window).", flush=True)
                    return
        except Exception:
            pass

    httpd, actual_port = create_server(
        args.config_dir,
        args.web_dir,
        host=args.bind,
        port=args.port,
        default_preset=args.preset,
        initial_probe=not args.no_initial_probe,
        agent_mode=args.agent,
        auth_token=auth_token,
        broker_ssh=args.broker_ssh if args.agent else "",
        broker_remote_port=args.broker_remote_port if args.agent else 0,
        wait_port_secs=args.wait_port,
    )
    url = f"http://{args.bind}:{actual_port}/"
    mode_tag = "WORKER AGENT (--agent)" if args.agent else "MASTER DAEMON"
    httpd.core.log(f"Studio Control Center v2 {mode_tag} listening on {url}")
    print(f"Studio Control Center v2 ({mode_tag}) running at {url}", flush=True)

    if not args.no_browser and not args.agent:
        threading.Timer(0.35, lambda: open_app_window(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            httpd.core.stop_agent_broker_tunnel()
        except Exception:
            pass
        httpd.server_close()


if __name__ == "__main__":
    main()
