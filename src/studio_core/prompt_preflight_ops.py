"""Phase 2 Contextual Prompt Composer/Dispatchers and Phase 3 Preflight Doctor/Safe Auto-Fixes."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .preflight import (
    build_ai_remediation_prompt,
    evaluate_selection_guardrails,
    make_combo_key,
    run_preflight_checks,
)
from .process_ops import NEW_CONSOLE_FLAGS
from .prompt_composer import build_context_header, build_open_webui_url, compose_full_prompt


class PromptPreflightOpsMixin:
    """Prompt context/draft/dispatch and deterministic Preflight Doctor orchestration."""

    @staticmethod
    def detect_antigravity_adapter() -> dict[str, Any]:
        agy_bin = ""
        for cand in ("agy.cmd", "agy.exe", "agy"):
            hit = shutil.which(cand)
            if hit:
                agy_bin = hit
                break
        sdk_installed = importlib.util.find_spec("google_antigravity") is not None
        return {
            "agy_cli": agy_bin,
            "sdk_installed": sdk_installed,
            "available": bool(agy_bin or sdk_installed),
        }

    def get_prompt_context(
        self,
        env_id: str,
        model_id: str,
        project_dir: str,
        *,
        env_ids: list[str] | None = None,
        model_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            status = dict(self._last_status)
        return build_context_header(
            self.store.effective(),
            status,
            env_id=env_id,
            model_id=model_id,
            project_dir=project_dir,
            env_ids=env_ids,
            model_ids=model_ids,
        )

    def get_prompt_state(
        self,
        env_id: str,
        model_id: str,
        project_dir: str,
        *,
        env_ids: list[str] | None = None,
        model_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        loaded = self.prompt_store.load(project_dir)
        ctx = self.get_prompt_context(env_id, model_id, project_dir, env_ids=env_ids, model_ids=model_ids)
        return {
            **loaded,
            "templates": self.prompt_store.get_templates(),
            "context": ctx,
            "antigravity_adapter": self.detect_antigravity_adapter(),
        }

    def save_prompt_draft(
        self,
        project_dir: str,
        *,
        body: str,
        include_context: bool = True,
        context_override: str = "",
    ) -> dict[str, Any]:
        return self.prompt_store.save_draft(
            project_dir,
            body=body,
            include_context=include_context,
            context_override=context_override,
        )

    def delete_prompt_history(self, project_dir: str, item_id: str) -> dict[str, Any]:
        return self.prompt_store.delete_history_item(project_dir, item_id)

    def dispatch_prompt(
        self,
        *,
        target: str,
        env_id: str,
        model_id: str,
        project_dir: str,
        body: str,
        include_context: bool = True,
        context_override: str = "",
        open_browser: bool = True,
        env_ids: list[str] | None = None,
        model_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Compose contextual prompt, persist history, and dispatch to selected AI target."""
        raw_body = (body or "").strip()
        is_quick_hello = (not raw_body) or (raw_body.lower() == "hello")
        clean_body = raw_body or "hello"

        cfg = self.store.effective()
        try:
            selected_envs = self._resolve_selected_envs(cfg, env_id, env_ids)
        except ValueError:
            selected_envs = []
        try:
            selected_models = self._resolve_selected_models(cfg, model_id, model_ids)
        except ValueError:
            selected_models = []
        env = selected_envs[0] if selected_envs else next((e for e in cfg.get("environments", []) if e["id"] == env_id), None)
        mod = selected_models[0] if selected_models else next((m for m in cfg.get("models", []) if m["id"] == model_id), None)
        profiles = [e.get("opencode_profile", "") for e in selected_envs if e.get("opencode_profile")]
        primary_profile = profiles[0] if profiles else (env.get("opencode_profile", "") if env else "")
        extra_profiles = profiles[1:] if len(profiles) > 1 else []

        ctx_info = self.get_prompt_context(
            env_id,
            model_id,
            project_dir,
            env_ids=[e["id"] for e in selected_envs] or None,
            model_ids=[m["id"] for m in selected_models] or None,
        )
        header = context_override.strip() if context_override.strip() else ctx_info["header"]
        full_prompt = compose_full_prompt(clean_body, header, include_context=include_context)

        if is_quick_hello:
            hist_res = {"history": self.prompt_store.load(project_dir).get("history", [])}
        else:
            hist_res = self.prompt_store.append_history(
                project_dir,
                target=target,
                env_id=env_id,
                model_id=model_id,
                include_context=include_context,
                prompt_body=clean_body,
                full_prompt=full_prompt,
                context_override=context_override,
            )

        if target == "antigravity_prompt_md":
            md_path = self.prompt_store.write_prompt_md(project_dir, full_prompt)
            self.log(f"Saved contextual PROMPT.md -> {md_path} (ready for Antigravity).")
            return {
                "ok": True,
                "target": target,
                "prompt_md_path": md_path,
                "full_prompt": full_prompt,
                "copy_to_clipboard": True,
                "message": f"Saved {Path(md_path).name} and copied contextual prompt to clipboard.",
                "history": hist_res["history"],
            }

        if target == "open_webui":
            urls = cfg.get("urls", {})
            base_url = urls.get("open_webui", "http://127.0.0.1:3000/")
            model_hint = (mod.get("openwebui_preset_suffix", "") if mod else "").split("/")[0].strip()
            built = build_open_webui_url(base_url, full_prompt, model_hint=model_hint)
            if open_browser:
                node_tag = self._short_node_tag(cfg.get("node", {}).get("label") or "Primary")
                tab_url = self._build_labeled_tab_url(
                    built["url"],
                    node_tag=node_tag,
                    model_label=self._short_models_label(selected_models),
                    app_label=self._short_envs_label(selected_envs),
                    iface_label="Open WebUI",
                )
                self._open_browser_url(tab_url)
            note = " (prompt was long; full version copied to clipboard)" if built["truncated"] else ""
            self.log(f"Dispatched contextual prompt to Open WebUI -> {base_url}{note}")
            return {
                "ok": True,
                "target": target,
                "url": built["url"],
                "truncated": built["truncated"],
                "full_prompt": full_prompt,
                "copy_to_clipboard": built["truncated"],
                "message": "Opened Open WebUI with pre-filled prompt." + note,
                "history": hist_res["history"],
            }

        if target == "opencode_web":
            if not project_dir.strip():
                raise ValueError("Select or create a Project Folder before dispatching to OpenCode Web.")
            proj_path = Path(project_dir.strip())
            oc_model = mod.get("opencode_model", "") if mod else ""
            self.provision_project(
                proj_path,
                primary_profile,
                oc_model,
                proj_path.name,
                extra_profiles=extra_profiles,
            )
            md_path = self.prompt_store.write_prompt_md(str(proj_path), full_prompt)
            port = int(cfg.get("node", {}).get("ports", {}).get("opencode_web_port", 4096) or 4096)
            if not self.tcp_open("127.0.0.1", port, timeout=0.3):
                oc_env = self._build_opencode_env()
                oc_args = (
                    ["cmd.exe", "/c", "opencode.cmd", "serve", "--hostname", "127.0.0.1", "--port", str(port)]
                    if os.name == "nt"
                    else ["opencode", "serve", "--hostname", "127.0.0.1", "--port", str(port)]
                )
                oc_ready, oc_err = self._start_and_verify_opencode_serve(
                    f"OpenCode Web ({proj_path.name})",
                    oc_args,
                    port=port,
                    cwd=str(proj_path),
                    env=oc_env,
                )
                if not oc_ready:
                    err_txt = f"OpenCode Web (`opencode serve`) failed to bind 127.0.0.1:{port}: {oc_err}"
                    self.log(f"ERROR: {err_txt}")
                    return {
                        "ok": False,
                        "target": target,
                        "error": err_txt,
                        "seeded": False,
                        "prompt_md_path": md_path,
                        "full_prompt": full_prompt,
                        "copy_to_clipboard": True,
                        "message": f"{err_txt} (saved PROMPT.md & copied prompt to clipboard).",
                        "history": hist_res["history"],
                    }
            slug = base64.urlsafe_b64encode(str(proj_path).encode("utf-8")).decode("ascii").rstrip("=")
            session_id = self._seed_opencode_web_session(
                port=port,
                proj_dir=str(proj_path),
                full_prompt=full_prompt,
                opencode_model=oc_model,
                title=(clean_body.splitlines()[0][:64] if clean_body else proj_path.name),
            )
            node_tag = self._short_node_tag(cfg.get("node", {}).get("label") or "Primary")
            tab_model_label = self._short_models_label(selected_models)
            tab_app_label = self._short_envs_label(selected_envs)
            if session_id:
                url = f"http://127.0.0.1:{port}/{slug}/session/{session_id}"
                if open_browser:
                    tab_url = self._build_labeled_tab_url(
                        url,
                        node_tag=node_tag,
                        model_label=tab_model_label,
                        app_label=tab_app_label,
                        iface_label="OpenCode",
                    )
                    self._open_browser_url(tab_url)
                self.log(f"Seeded & sent prompt to OpenCode Web session {session_id} -> {url}")
                return {
                    "ok": True,
                    "target": target,
                    "url": url,
                    "session_id": session_id,
                    "seeded": True,
                    "prompt_md_path": md_path,
                    "full_prompt": full_prompt,
                    "copy_to_clipboard": False,
                    "message": f"Created & sent prompt to OpenCode Web session ({session_id})!",
                    "history": hist_res["history"],
                }

            url = f"http://127.0.0.1:{port}/{slug}/"
            if open_browser:
                tab_url = self._build_labeled_tab_url(
                    url,
                    node_tag=node_tag,
                    model_label=tab_model_label,
                    app_label=tab_app_label,
                    iface_label="OpenCode",
                )
                self._open_browser_url(tab_url)
            self.log(f"Opened OpenCode Web -> {url} (could not auto-seed session via API; copied prompt to clipboard)")
            return {
                "ok": True,
                "target": target,
                "url": url,
                "session_id": "",
                "seeded": False,
                "prompt_md_path": md_path,
                "full_prompt": full_prompt,
                "copy_to_clipboard": True,
                "message": f"Opened OpenCode Web (:{port}) and copied prompt to clipboard (Ctrl+V to send; API auto-seed unavailable).",
                "history": hist_res["history"],
            }

        if target == "opencode_run":
            if not project_dir.strip():
                raise ValueError("Select or create a Project Folder before dispatching to OpenCode Run.")
            proj_path = Path(project_dir.strip())
            oc_model = mod.get("opencode_model", "") if mod else ""
            self.provision_project(
                proj_path,
                primary_profile,
                oc_model,
                proj_path.name,
                extra_profiles=extra_profiles,
            )
            md_path = self.prompt_store.write_prompt_md(str(proj_path), full_prompt)
            oc_env = self._build_opencode_env()
            model_flag = f"-m {oc_model}" if oc_model else ""
            self.log(f"Dispatching prompt to `opencode run {model_flag}` in {proj_path}...")
            if os.name == "nt":
                ps_cmd = (
                    f"Set-Location '{str(proj_path).replace(chr(39), chr(39)*2)}'; "
                    "$p = Get-Content -Raw -Encoding UTF8 'PROMPT.md'; "
                    f"opencode.cmd run {model_flag} -- $p"
                )
                subprocess.Popen(
                    ["powershell.exe", "-NoExit", "-Command", ps_cmd],
                    env=oc_env,
                    creationflags=NEW_CONSOLE_FLAGS,
                )
            else:
                sh_cmd = f"cd {shlex.quote(str(proj_path))} && opencode run {model_flag} -- \"$(cat PROMPT.md)\""
                subprocess.Popen(["sh", "-c", sh_cmd], env=oc_env, start_new_session=True)
            return {
                "ok": True,
                "target": target,
                "prompt_md_path": md_path,
                "full_prompt": full_prompt,
                "copy_to_clipboard": False,
                "message": f"Launched `opencode run {model_flag}` terminal in {proj_path.name}.",
                "history": hist_res["history"],
            }

        if target == "agy_cli":
            md_path = self.prompt_store.write_prompt_md(project_dir, full_prompt)
            adapter = self.detect_antigravity_adapter()
            if adapter["agy_cli"]:
                cwd = str(Path(project_dir)) if project_dir and Path(project_dir).is_dir() else str(Path(md_path).parent)
                self.log(f"Dispatching prompt via Antigravity CLI ({adapter['agy_cli']}) in {cwd}...")
                if os.name == "nt":
                    ps_cmd = (
                        f"Set-Location '{cwd.replace(chr(39), chr(39)*2)}'; "
                        "$p = Get-Content -Raw -Encoding UTF8 'PROMPT.md'; "
                        f"& '{adapter['agy_cli']}' $p"
                    )
                    subprocess.Popen(["powershell.exe", "-NoExit", "-Command", ps_cmd], creationflags=NEW_CONSOLE_FLAGS)
                else:
                    subprocess.Popen(
                        [adapter["agy_cli"], full_prompt],
                        cwd=cwd,
                        start_new_session=True,
                    )
                return {
                    "ok": True,
                    "target": target,
                    "available": True,
                    "prompt_md_path": md_path,
                    "full_prompt": full_prompt,
                    "copy_to_clipboard": False,
                    "message": "Dispatched contextual prompt via `agy` CLI.",
                    "history": hist_res["history"],
                }
            self.log("Antigravity `agy` CLI not found on PATH; saved PROMPT.md & prepared clipboard fallback.")
            return {
                "ok": True,
                "target": target,
                "available": False,
                "prompt_md_path": md_path,
                "full_prompt": full_prompt,
                "copy_to_clipboard": True,
                "message": "Saved PROMPT.md + copied prompt to clipboard (`agy` CLI not installed on PATH; optional: install Antigravity CLI or `pip install google-antigravity`).",
                "history": hist_res["history"],
            }

        raise ValueError(f"Unsupported dispatch target: {target}")

    def _seed_opencode_web_session(
        self,
        *,
        port: int,
        proj_dir: str,
        full_prompt: str,
        opencode_model: str = "",
        title: str = "",
    ) -> str:
        """Create an OpenCode Web session and asynchronously submit the prompt via :4096 REST API.

        Returns the created session_id on success, or empty string if the API call fails.
        """
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        dir_qs = urllib.parse.urlencode({"directory": proj_dir})
        headers = {
            "Content-Type": "application/json",
            "x-opencode-directory": proj_dir,
        }
        try:
            create_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/session?{dir_qs}",
                data=json.dumps({"title": title or "Studio Control Center Session"}).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with opener.open(create_req, timeout=8) as resp:
                created = json.loads(resp.read().decode("utf-8"))
            session_id = str(created.get("id", "")).strip()
            if not session_id:
                return ""

            prompt_payload: dict[str, Any] = {
                "parts": [{"type": "text", "text": full_prompt}],
            }
            if opencode_model and "/" in opencode_model:
                provider_id, model_id = opencode_model.split("/", 1)
                prompt_payload["model"] = {
                    "providerID": provider_id.strip(),
                    "modelID": model_id.strip(),
                }

            send_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/session/{urllib.parse.quote(session_id)}/prompt_async?{dir_qs}",
                data=json.dumps(prompt_payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with opener.open(send_req, timeout=8) as resp:
                if resp.status not in (200, 201, 202, 204):
                    return ""
            return session_id
        except Exception as exc:
            self.log(f"OpenCode Web API auto-seed note: {exc}")
            return ""

    def run_preflight(
        self,
        *,
        env_id: str,
        model_id: str,
        iface_id: str,
        project_dir: str = "",
        env_ids: list[str] | None = None,
        model_ids: list[str] | None = None,
        iface_ids: list[str] | None = None,
        quiet: bool = False,
    ) -> dict[str, Any]:
        cfg = self.store.effective()
        selected_envs = self._resolve_selected_envs(cfg, env_id, env_ids)
        selected_models = self._resolve_selected_models(cfg, model_id, model_ids)
        selected_ifaces = self._resolve_selected_ifaces(cfg, iface_id, iface_ids)
        if not selected_envs:
            raise ValueError("Select at least one environment (Section 1) before running Preflight.")
        if not selected_models:
            raise ValueError("Select at least one AI model (Section 2) before running Preflight.")
        if not selected_ifaces:
            raise ValueError("Select at least one AI interface (Section 3) before running Preflight.")

        if len(selected_envs) == 1 and len(selected_models) == 1 and len(selected_ifaces) == 1:
            report = run_preflight_checks(
                cfg,
                env_id=selected_envs[0]["id"],
                model_id=selected_models[0]["id"],
                iface_id=selected_ifaces[0]["id"],
                project_dir=project_dir,
            )
            cached = self.verified_combos.record(report)
            ai_prompt = build_ai_remediation_prompt(report, cfg) if report["overall_status"] != "pass" else ""
            if not quiet:
                self.log(
                    f"Preflight [{report['combo_key']}] -> {report['overall_status'].upper()} ({cached['summary']})"
                )
            return {
                "report": report,
                "cached_entry": cached,
                "ai_remediation_prompt": ai_prompt,
                "verified_combos": self.verified_combos.get_all(),
            }

        # Multi-selection Preflight: evaluate cross-section guardrails + run & cache each combo cleanly
        guard = evaluate_selection_guardrails(
            cfg,
            [e["id"] for e in selected_envs],
            [m["id"] for m in selected_models],
            [i["id"] for i in selected_ifaces],
        )
        combined_checks: list[dict[str, Any]] = []
        guard_detail = (
            "; ".join(guard["errors"] + guard["warnings"])
            if (guard["errors"] or guard["warnings"])
            else (
                f"{len(selected_envs)} app(s) × {len(selected_models)} model(s) × {len(selected_ifaces)} interface(s) "
                f"are compatible ({guard['env_guard']['mcp_count']} MCP server(s))."
            )
        )
        combined_checks.append({
            "id": "multi_selection_guardrail",
            "category": "compatibility",
            "label": f"Selection Compatibility ({len(selected_envs)} App · {len(selected_models)} Model · {len(selected_ifaces)} UI)",
            "status": guard["status"],
            "detail": guard_detail,
            "auto_fix_id": "",
            "remediation_hint": "Untick conflicting options or trim active MCP apps for best local model accuracy." if guard["status"] != "pass" else "",
        })

        global_shared_ids = {
            "tool_python",
            "tool_opencode",
            "tool_uvx",
            "ssh_lead",
            "ssh_worker",
            "stale_glm_tunnel",
            "port_opencode_web",
            "owui_reachable",
        }
        env_shared_ids = {"app_exe", "mcp_binary", "unreal_mcp_live", "project_scaffold"}
        seen_keys: set[str] = set()
        first_cached: dict[str, Any] | None = None
        primary_oc_model = selected_models[0].get("opencode_model", "")

        for e_obj in selected_envs:
            for m_obj in selected_models:
                for i_obj in selected_ifaces:
                    sub = run_preflight_checks(
                        cfg,
                        env_id=e_obj["id"],
                        model_id=m_obj["id"],
                        iface_id=i_obj["id"],
                        project_dir=project_dir,
                        primary_opencode_model=primary_oc_model,
                    )
                    c_entry = self.verified_combos.record(sub)
                    if first_cached is None:
                        first_cached = c_entry
                    for chk in sub["checks"]:
                        cid = chk["id"]
                        if cid in global_shared_ids:
                            dedupe_key = f"global::{cid}"
                            if dedupe_key in seen_keys:
                                continue
                            seen_keys.add(dedupe_key)
                            combined_checks.append(chk)
                        elif cid in env_shared_ids:
                            # Browser-only apps without an OpenCode MCP profile share the primary scaffold check
                            if cid == "project_scaffold" and not e_obj.get("opencode_profile"):
                                dedupe_key = "global::project_scaffold_browser"
                                if any(e.get("opencode_profile") for e in selected_envs):
                                    continue
                            else:
                                dedupe_key = f"env::{e_obj['id']}::{cid}"
                            if dedupe_key in seen_keys:
                                continue
                            seen_keys.add(dedupe_key)
                            scoped = dict(chk)
                            if len(selected_envs) > 1 and e_obj["label"] not in scoped["label"]:
                                scoped["label"] = f"[{e_obj['label']}] {chk['label']}"
                            combined_checks.append(scoped)
                        else:
                            dedupe_key = f"combo::{e_obj['id']}::{m_obj['id']}::{i_obj['id']}::{cid}"
                            if dedupe_key in seen_keys:
                                continue
                            seen_keys.add(dedupe_key)
                            scoped = dict(chk)
                            tags = []
                            if len(selected_envs) > 1:
                                tags.append(e_obj["label"])
                            if len(selected_models) > 1:
                                tags.append(m_obj["label"].split("(")[0].strip())
                            if len(selected_ifaces) > 1:
                                tags.append(i_obj["id"])
                            if tags and cid in ("exclusive_group_conflict", "owui_tool_binding"):
                                scoped["label"] = f"[{' · '.join(tags)}] {chk['label']}"
                            combined_checks.append(scoped)

        statuses = [c["status"] for c in combined_checks]
        overall = "fail" if "fail" in statuses else ("warn" if "warn" in statuses else "pass")
        safe_fixes = []
        seen_fixes: set[str] = set()
        for c in combined_checks:
            fid = c.get("auto_fix_id")
            if fid and c["status"] in ("warn", "fail") and fid not in seen_fixes:
                seen_fixes.add(fid)
                safe_fixes.append({"fix_id": fid, "check_id": c["id"], "label": c["label"]})

        merged_report = {
            "combo_key": make_combo_key(
                "+".join(e["id"] for e in selected_envs),
                "+".join(m["id"] for m in selected_models),
                "+".join(i["id"] for i in selected_ifaces),
            ),
            "env_id": selected_envs[0]["id"],
            "env_ids": [e["id"] for e in selected_envs],
            "env_label": " + ".join(e["label"] for e in selected_envs),
            "model_id": selected_models[0]["id"],
            "model_ids": [m["id"] for m in selected_models],
            "model_label": " + ".join(m["label"] for m in selected_models),
            "iface_id": selected_ifaces[0]["id"],
            "iface_ids": [i["id"] for i in selected_ifaces],
            "iface_label": " + ".join(i["label"] for i in selected_ifaces),
            "project_dir": project_dir,
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "overall_status": overall,
            "checks": combined_checks,
            "safe_auto_fixes": safe_fixes,
        }
        ai_prompt = build_ai_remediation_prompt(merged_report, cfg) if overall != "pass" else ""
        if not quiet:
            self.log(
                f"Multi-Select Preflight [{merged_report['env_label']} × {merged_report['model_label']}] -> {overall.upper()}"
            )
        return {
            "report": merged_report,
            "cached_entry": first_cached,
            "ai_remediation_prompt": ai_prompt,
            "verified_combos": self.verified_combos.get_all(),
        }

    def apply_safe_autofix(
        self,
        *,
        fix_id: str,
        env_id: str,
        model_id: str,
        iface_id: str,
        project_dir: str = "",
        env_ids: list[str] | None = None,
        model_ids: list[str] | None = None,
        iface_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Apply only safe, deterministic local fixes (never mutates UFW/webui.db/llama-swap)."""
        cfg = self.store.effective()
        selected_envs = self._resolve_selected_envs(cfg, env_id, env_ids)
        selected_models = self._resolve_selected_models(cfg, model_id, model_ids)
        selected_ifaces = self._resolve_selected_ifaces(cfg, iface_id, iface_ids)
        env = selected_envs[0] if selected_envs else None
        mod = selected_models[0] if selected_models else None
        if not env or not mod:
            raise ValueError("Unknown environment or model for auto-fix.")

        switched_model_id = ""
        message = ""
        next_model_ids = [m["id"] for m in selected_models]

        if fix_id == "scaffold_project":
            if not project_dir.strip():
                raise ValueError("Select or enter a Project Folder before scaffolding.")
            pdir = Path(project_dir.strip())
            profiles = [e.get("opencode_profile", "") for e in selected_envs if e.get("opencode_profile")]
            self.provision_project(
                pdir,
                profiles[0] if profiles else "",
                mod.get("opencode_model", ""),
                pdir.name,
                extra_profiles=profiles[1:] if len(profiles) > 1 else None,
            )
            message = f"Synced AGENTS.md, SCENE_STATE.md, and opencode.json ({len(profiles) or 1} app profile(s)) in {pdir}."
            self.log(f"Safe Auto-Fix: {message}")

        elif fix_id == "close_stale_glm_tunnel":
            n = self.stop_tunnel_port(8010)
            message = f"Closed {n} stale :8010 SSH tunnel process(es)."
            self.refresh_status()

        elif fix_id == "start_mcpo_bridges":
            self._ensure_owui_bridges()
            message = "Started local MCPO bridges and Open WebUI SSH reverse tunnel."
            self.refresh_status()

        elif fix_id == "switch_compatible_model":
            imag_env = next((e for e in selected_envs if e.get("fallback_model_id")), env)
            fb_id = imag_env.get("fallback_model_id", "")
            if not fb_id:
                env_groups = set(imag_env.get("exclusive_groups") or [])
                alt_mod = next(
                    (
                        m
                        for m in cfg.get("models", [])
                        if m.get("backend") != "noop" and not (set(m.get("exclusive_groups") or []) & env_groups)
                    ),
                    None,
                )
                fb_id = alt_mod["id"] if alt_mod else ""
            if fb_id and any(m["id"] == fb_id for m in cfg.get("models", [])):
                model_id = fb_id
                next_model_ids = [fb_id]
                switched_model_id = fb_id
                self._emit("model_switched", {"model_id": fb_id, "model_ids": [fb_id]})
                message = f"Switched AI model to compatible non-conflicting model '{fb_id}'."
                self.log(f"Safe Auto-Fix: {message}")
            else:
                raise ValueError("No compatible fallback model configured.")
        else:
            raise ValueError(f"Unsupported safe auto-fix id: {fix_id}")

        rerun = self.run_preflight(
            env_id=env["id"],
            model_id=model_id,
            iface_id=selected_ifaces[0]["id"] if selected_ifaces else iface_id,
            project_dir=project_dir,
            env_ids=[e["id"] for e in selected_envs],
            model_ids=next_model_ids,
            iface_ids=[i["id"] for i in selected_ifaces] or None,
        )
        return {
            "ok": True,
            "fix_id": fix_id,
            "message": message,
            "switched_model_id": switched_model_id,
            **rerun,
        }

    def mark_combo_verified(self, env_id: str, model_id: str, iface_id: str, note: str = "") -> dict[str, Any]:
        entry = self.verified_combos.mark_verified(env_id, model_id, iface_id, note or "Verified in studio")
        self.log(f"Marked combo '{make_combo_key(env_id, model_id, iface_id)}' as VERIFIED.")
        return {
            "entry": entry,
            "verified_combos": self.verified_combos.get_all(),
        }
