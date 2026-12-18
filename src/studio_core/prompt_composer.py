"""Phase 2: Contextual Prompt Composer, per-project draft/history persistence,
SCENE_STATE.md parser, per-app starter templates, and context header builder.
"""

from __future__ import annotations

import copy
import json
import os
import re
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

MAX_HISTORY_ITEMS = 50
PROMPTS_FILENAME = ".studio_prompts.json"
PROMPT_MD_FILENAME = "PROMPT.md"

DEFAULT_TEMPLATES: dict[str, list[dict[str, str]]] = {
    "blender": [
        {
            "id": "blender_modular_pass",
            "label": "Modular Scene Pass (Blockout -> Forms -> Critique)",
            "body": (
                "Continue the modular Blender build strictly following AGENTS.md and SCENE_STATE.md.\n"
                "1. Inspect the current scene hierarchy and latest checkpoint.\n"
                "2. Implement the next modular script under scripts/ (clean real-world meters, Z-up, grounded at Z=0).\n"
                "3. Save an incremented checkpoint in checkpoints/ and render a 768x768 3/4 + side ortho verification check.\n"
                "4. Update SCENE_STATE.md with the latest checkpoint, critique findings, and next concrete step."
            ),
        },
        {
            "id": "blender_critique_fix",
            "label": "Visual Critique & Geometry Fix Pass",
            "body": (
                "Inspect the latest viewport/render views against the brief in SCENE_STATE.md.\n"
                "- Identify proportion, clipping, shading, or silhouette issues.\n"
                "- Apply targeted fixes in the owning modular script under scripts/ rather than destructive one-off edits.\n"
                "- Re-verify with updated 3/4 and orthographic captures and log the result in SCENE_STATE.md."
            ),
        },
        {
            "id": "blender_lookdev_export",
            "label": "Lookdev PBR Materials, Lighting & UE Export",
            "body": (
                "Run the lookdev and export pass:\n"
                "1. Build or refine procedural PBR shaders in scripts/04_materials.py and verify UV/texel scale.\n"
                "2. Check neutral 3-point + dramatic lighting balance.\n"
                "3. Apply transforms cleanly and export FBX/glTF to exports/ via scripts/05_export_ue.py."
            ),
        },
    ],
    "unreal": [
        {
            "id": "unreal_level_pass",
            "label": "UE 5.8 Level Dressing & Lighting Pass",
            "body": (
                "Inspect the active Unreal Engine 5.8 level via MCP.\n"
                "1. Verify hero asset placement, scale (cm / real-world meters), and pivot grounding.\n"
                "2. Refine Lumen lighting, post-process exposure, and camera framing.\n"
                "3. Record actor paths, camera bookmarks, and next steps in SCENE_STATE.md."
            ),
        },
        {
            "id": "unreal_import_wire",
            "label": "Import Asset from exports/ & Wire Materials",
            "body": (
                "Import the latest mesh from this project's exports/ folder into Unreal 5.8, "
                "assign/create material instances matching SCENE_STATE.md, place it in the showcase level, "
                "and verify normals and scale."
            ),
        },
    ],
    "reaper": [
        {
            "id": "reaper_arrangement",
            "label": "DAW Arrangement, Track Routing & Mix Polish",
            "body": (
                "Inspect the active REAPER project tracks, tempo/BPM, markers, and routing.\n"
                "1. Organize track folders/buses (Drums, Bass, Harmony, Lead, FX) with clean gain staging.\n"
                "2. Apply the requested arrangement or MIDI/FX adjustments.\n"
                "3. Summarize track changes and next mix step in SCENE_STATE.md."
            ),
        },
        {
            "id": "reaper_sound_design",
            "label": "Sound Design / Foley Layering Pass",
            "body": (
                "Create a structured sound-design pass in REAPER aligned to scene markers:\n"
                "- Separate ambience bed, hero foley, and transient accents onto dedicated tracks.\n"
                "- Leave at least -6 dB headroom on the master bus for downstream editorial."
            ),
        },
    ],
    "davinci": [
        {
            "id": "davinci_fcpxml_cut",
            "label": "FCPXML/EDL Assembly & Beat-Synced Cut (Resolve Free)",
            "body": (
                "Prepare a DaVinci Resolve Free interchange pass using unofficial-davinci-mcp:\n"
                "1. Analyze source media clips / audio beat markers in this project folder.\n"
                "2. Generate a clean FCPXML / EDL timeline file under exports/ ready for File -> Import -> Timeline.\n"
                "3. Document clip timings, cuts, and any LUT/grade files generated in SCENE_STATE.md."
            ),
        },
        {
            "id": "davinci_grade_prep",
            "label": "Color Grading LUT & Delivery Prep",
            "body": (
                "Design a cohesive color look and delivery specification for DaVinci Resolve:\n"
                "- Generate a .cube LUT and shot-by-shot exposure/contrast notes under exports/.\n"
                "- Verify codec, framerate, and audio loudness (-14 LUFS web / -24 LUFS broadcast) targets."
            ),
        },
    ],
    "imagination": [
        {
            "id": "imagination_concept",
            "label": "Concept Art & Style Reference Sheet",
            "body": (
                "Use Imagination Studio MCP to generate a cohesive visual development sheet for this project:\n"
                "- Produce 2-3 high-clarity hero concept explorations matching the aesthetic in SCENE_STATE.md.\n"
                "- Save selected outputs into this project's references/ or exports/ folder and note prompt seeds."
            ),
        },
        {
            "id": "imagination_turnaround",
            "label": "Orthographic Turnaround / Texture Reference",
            "body": (
                "Generate clean orthographic front/side/3-4 reference views via Imagination Studio "
                "with neutral studio lighting so downstream Blender/Unreal modeling can match exact proportions."
            ),
        },
    ],
    "general": [
        {
            "id": "general_continue",
            "label": "Continue From SCENE_STATE.md",
            "body": (
                "Read AGENTS.md and SCENE_STATE.md first, verify the current project state, "
                "and execute the Next Concrete Step cleanly. Update SCENE_STATE.md when verified."
            ),
        },
    ],
}


def parse_scene_state(project_dir: str | Path | None) -> dict[str, Any]:
    """Parse key structured fields from <project_dir>/SCENE_STATE.md if it exists."""
    empty: dict[str, Any] = {
        "exists": False,
        "path": "",
        "checkpoint": "",
        "aesthetic": "",
        "latest_critique": "",
        "next_steps": [],
        "active_scripts": [],
    }
    if not project_dir:
        return empty
    p = Path(project_dir) / "SCENE_STATE.md"
    if not p.exists() or not p.is_file():
        return empty

    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return empty

    result = copy.deepcopy(empty)
    result["exists"] = True
    result["path"] = str(p)

    def _clean_val(raw: str) -> str:
        val = raw.strip()
        # Strip wrapping backticks if whole value is code-formatted
        if val.startswith("`") and val.endswith("`") and len(val) > 2:
            val = val[1:-1].strip()
        return val

    # Top bullet metadata
    m_ckpt = re.search(r"^\s*[-*]\s*\*\*Latest Verified Checkpoint:\*\*\s*(.+)$", text, re.MULTILINE)
    if m_ckpt:
        result["checkpoint"] = _clean_val(m_ckpt.group(1))

    m_aes = re.search(r"^\s*[-*]\s*\*\*Target Aesthetic\s*/\s*Reference:\*\*\s*(.+)$", text, re.MULTILINE)
    if m_aes:
        val = _clean_val(m_aes.group(1))
        if not (val.startswith("<") and val.endswith(">")):
            result["aesthetic"] = val

    # Split markdown sections by ## Heading
    sections: dict[str, str] = {}
    current_heading = ""
    buf: list[str] = []
    for line in text.splitlines():
        hm = re.match(r"^##\s+(.+?)\s*$", line)
        if hm:
            if current_heading:
                sections[current_heading.lower()] = "\n".join(buf).strip()
            current_heading = hm.group(1).strip()
            buf = []
        elif current_heading:
            buf.append(line)
    if current_heading:
        sections[current_heading.lower()] = "\n".join(buf).strip()

    # Visual critique log
    for h, body in sections.items():
        if "critique" in h:
            bullets = [
                re.sub(r"^\s*[-*]\s*", "", ln).strip()
                for ln in body.splitlines()
                if re.match(r"^\s*[-*]\s+\S", ln)
            ]
            if bullets:
                result["latest_critique"] = bullets[-1]
            break

    # Next concrete step(s)
    for h, body in sections.items():
        if "next" in h and "step" in h:
            steps = [
                re.sub(r"^\s*(?:\d+\.|[-*])\s*", "", ln).strip()
                for ln in body.splitlines()
                if re.match(r"^\s*(?:\d+\.|[-*])\s+\S", ln)
            ]
            result["next_steps"] = steps[:4]
            break

    # Active / in-progress modular scripts
    for h, body in sections.items():
        if "script" in h:
            active: list[str] = []
            for ln in body.splitlines():
                if "|" not in ln or re.match(r"^\s*\|?\s*-+", ln):
                    continue
                cols = [c.strip() for c in ln.strip().strip("|").split("|")]
                if len(cols) >= 3 and cols[0].lower() != "script":
                    status_col = cols[2].lower()
                    if any(k in status_col for k in ("progress", "pending", "active", "next", "todo")):
                        active.append(f"{cols[0].strip('`')} ({cols[2]})")
            result["active_scripts"] = active[:5]
            break

    return result


def build_context_header(
    cfg: dict[str, Any],
    status: dict[str, Any],
    *,
    env_id: str,
    model_id: str,
    project_dir: str,
    env_ids: list[str] | None = None,
    model_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Build an editable Studio Context Header from live Control Center state & SCENE_STATE.md."""
    all_envs = {e["id"]: e for e in cfg.get("environments", [])}
    ordered_ids = [eid for eid in (env_ids or []) if eid in all_envs]
    if not ordered_ids and env_id in all_envs:
        ordered_ids = [env_id]
    selected_envs = [all_envs[eid] for eid in ordered_ids]
    env = selected_envs[0] if selected_envs else None
    companions = selected_envs[1:] if len(selected_envs) > 1 else []

    all_models = {m["id"]: m for m in cfg.get("models", [])}
    ordered_mids = [mid for mid in (model_ids or []) if mid in all_models]
    if not ordered_mids and model_id in all_models:
        ordered_mids = [model_id]
    selected_models = [all_models[mid] for mid in ordered_mids]
    mod = selected_models[0] if selected_models else None
    companion_models = selected_models[1:] if len(selected_models) > 1 else []
    scene = parse_scene_state(project_dir)

    lines: list[str] = ["<!-- STUDIO CONTEXT HEADER -->", "## Studio Context"]

    def _format_env(e_obj: dict[str, Any]) -> str:
        port_info = ""
        lport = int(e_obj.get("local_port", 0) or 0)
        bmode = e_obj.get("bridge_mode", "")
        if lport:
            bridges_txt = status.get("items", {}).get("bridges", {}).get("label", "")
            is_up = str(lport) in bridges_txt
            port_info = f" | MCP/Bridge `{bmode}` `:{lport}` ({'LISTENING' if is_up else 'not started yet'})"
        elif bmode:
            port_info = f" | Mode `{bmode}`"
        return f"{e_obj['label']} (`{e_obj['id']}`){port_info}"

    if env:
        prefix = "Primary Environment" if companions else "Environment"
        lines.append(f"- **{prefix}:** {_format_env(env)}")
    if companions:
        comp_str = "; ".join(_format_env(c) for c in companions)
        lines.append(f"- **Companion Environments:** {comp_str}")

    if mod:
        lead_lbl = status.get("items", {}).get("lead", {}).get("label", "")
        worker_lbl = status.get("items", {}).get("worker", {}).get("label", "")
        oc_mod = f" (`{mod['opencode_model']}`)" if mod.get("opencode_model") else ""
        cluster_note = f" | Live: {lead_lbl}" + (f"; {worker_lbl}" if worker_lbl and "not configured" not in worker_lbl else "")
        m_prefix = "Primary AI Model" if companion_models else "AI Model"
        lines.append(f"- **{m_prefix}:** {mod['label']}{oc_mod}{cluster_note}")
    if companion_models:
        cm_str = "; ".join(
            f"{cm['label']}" + (f" (`{cm['opencode_model']}`)" if cm.get("opencode_model") else "")
            for cm in companion_models
        )
        lines.append(f"- **Companion AI Model(s):** {cm_str}")

    if project_dir:
        p = Path(project_dir)
        has_agents = (p / "AGENTS.md").exists()
        has_oc = (p / "opencode.json").exists()
        flags = []
        if has_agents:
            flags.append("AGENTS.md")
        if has_oc:
            flags.append("opencode.json")
        if scene["exists"]:
            flags.append("SCENE_STATE.md")
        flag_str = f" ({', '.join(flags)})" if flags else ""
        lines.append(f"- **Project Folder:** `{project_dir}`{flag_str}")

    if scene["exists"]:
        if scene["checkpoint"]:
            lines.append(f"- **Latest Verified Checkpoint:** `{scene['checkpoint']}`")
        if scene["aesthetic"]:
            lines.append(f"- **Target Aesthetic:** {scene['aesthetic']}")
        if scene["latest_critique"]:
            lines.append(f"- **Latest Critique:** {scene['latest_critique']}")
        if scene["next_steps"]:
            lines.append(f"- **Next Concrete Step:** {scene['next_steps'][0]}")
        if scene["active_scripts"]:
            lines.append(f"- **Active / Pending Scripts:** {', '.join(scene['active_scripts'])}")

    lines.append("<!-- END STUDIO CONTEXT HEADER -->")
    header_text = "\n".join(lines)
    return {
        "header": header_text,
        "scene_state": scene,
        "env_label": env["label"] if env else "",
        "model_label": mod["label"] if mod else "",
    }


def compose_full_prompt(body: str, context_header: str, *, include_context: bool = True) -> str:
    clean_body = (body or "").strip()
    clean_header = (context_header or "").strip()
    if include_context and clean_header:
        if clean_body:
            return f"{clean_header}\n\n## Task Prompt\n{clean_body}\n"
        return f"{clean_header}\n"
    return (clean_body + "\n") if clean_body else ""


def build_open_webui_url(base_url: str, full_prompt: str, *, model_hint: str = "", max_query_chars: int = 4500) -> dict[str, Any]:
    """Build Open WebUI URL with pre-filled ?q= parameter, guarding against URL length limits."""
    clean_base = (base_url or "http://127.0.0.1:3000/").rstrip("/") + "/"
    truncated = False
    q_text = full_prompt.strip()
    if len(q_text) > max_query_chars:
        q_text = q_text[:max_query_chars].rstrip() + "\n\n[Prompt truncated in URL; full prompt copied to clipboard]"
        truncated = True
    params: dict[str, str] = {"q": q_text}
    if model_hint:
        params["models"] = model_hint
    url = f"{clean_base}?{urllib.parse.urlencode(params)}"
    return {"url": url, "truncated": truncated}


class PromptStore:
    """Manages per-project auto-saved drafts, prompt history, and starter templates."""

    def __init__(self, fallback_dir: Path, templates_path: Path | None = None):
        self.fallback_dir = Path(fallback_dir)
        self.templates_path = templates_path or (self.fallback_dir / "prompt_templates.json")

    def _resolve_store_path(self, project_dir: str | None) -> tuple[Path, bool]:
        """Return (path_to_json, is_project_local)."""
        if project_dir and project_dir.strip():
            p = Path(project_dir.strip())
            if p.exists() and p.is_dir():
                return p / PROMPTS_FILENAME, True
        self.fallback_dir.mkdir(parents=True, exist_ok=True)
        return self.fallback_dir / "_scratch_prompts.json", False

    @staticmethod
    def _empty_doc() -> dict[str, Any]:
        return {
            "schema_version": 1,
            "draft": {
                "body": "",
                "include_context": True,
                "context_override": "",
                "updated_at": "",
            },
            "history": [],
        }

    @staticmethod
    def _atomic_write(path: Path, doc: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(doc, indent=2) + "\n"
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(path)
        except OSError:
            # Windows -> Samba (SMB) shares can raise WinError 50/5 on atomic replace
            path.write_text(payload, encoding="utf-8")
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def load(self, project_dir: str | None) -> dict[str, Any]:
        path, is_local = self._resolve_store_path(project_dir)
        doc = self._empty_doc()
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    doc["draft"].update(loaded.get("draft") or {})
                    hist = loaded.get("history")
                    if isinstance(hist, list):
                        doc["history"] = hist[:MAX_HISTORY_ITEMS]
            except (OSError, json.JSONDecodeError):
                pass
        return {
            "store_path": str(path),
            "is_project_local": is_local,
            "draft": doc["draft"],
            "history": doc["history"],
        }

    def save_draft(
        self,
        project_dir: str | None,
        *,
        body: str,
        include_context: bool = True,
        context_override: str = "",
    ) -> dict[str, Any]:
        path, is_local = self._resolve_store_path(project_dir)
        state = self.load(project_dir)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        doc = {
            "schema_version": 1,
            "draft": {
                "body": body,
                "include_context": bool(include_context),
                "context_override": context_override,
                "updated_at": now,
            },
            "history": state["history"],
        }
        self._atomic_write(path, doc)
        return {
            "store_path": str(path),
            "is_project_local": is_local,
            "draft": doc["draft"],
            "history_count": len(doc["history"]),
        }

    def append_history(
        self,
        project_dir: str | None,
        *,
        target: str,
        env_id: str,
        model_id: str,
        include_context: bool,
        prompt_body: str,
        full_prompt: str,
        context_override: str = "",
    ) -> dict[str, Any]:
        path, is_local = self._resolve_store_path(project_dir)
        state = self.load(project_dir)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        item = {
            "id": uuid.uuid4().hex[:10],
            "timestamp": now,
            "target": target,
            "env_id": env_id,
            "model_id": model_id,
            "include_context": bool(include_context),
            "prompt_body": prompt_body,
            "full_prompt": full_prompt,
        }
        history = [item, *state["history"]][:MAX_HISTORY_ITEMS]
        doc = {
            "schema_version": 1,
            "draft": {
                "body": prompt_body,
                "include_context": bool(include_context),
                "context_override": context_override,
                "updated_at": now,
            },
            "history": history,
        }
        self._atomic_write(path, doc)
        return {
            "store_path": str(path),
            "is_project_local": is_local,
            "item": item,
            "history": history,
        }

    def delete_history_item(self, project_dir: str | None, item_id: str) -> dict[str, Any]:
        path, is_local = self._resolve_store_path(project_dir)
        state = self.load(project_dir)
        history = [h for h in state["history"] if h.get("id") != item_id]
        doc = {
            "schema_version": 1,
            "draft": state["draft"],
            "history": history,
        }
        self._atomic_write(path, doc)
        return {"store_path": str(path), "is_project_local": is_local, "history": history}

    def get_templates(self) -> dict[str, list[dict[str, str]]]:
        merged = copy.deepcopy(DEFAULT_TEMPLATES)
        if self.templates_path.exists():
            try:
                custom = json.loads(self.templates_path.read_text(encoding="utf-8"))
                if isinstance(custom, dict):
                    for k, v in custom.items():
                        if isinstance(v, list):
                            merged[k] = v
            except (OSError, json.JSONDecodeError):
                pass
        return merged

    def write_prompt_md(self, project_dir: str | None, full_prompt: str) -> str:
        """Write PROMPT.md into project_dir (or fallback_dir if project_dir doesn't exist)."""
        if project_dir and project_dir.strip():
            p = Path(project_dir.strip())
            if p.exists() and p.is_dir():
                dst = p / PROMPT_MD_FILENAME
                dst.write_text(full_prompt, encoding="utf-8")
                return str(dst)
        self.fallback_dir.mkdir(parents=True, exist_ok=True)
        dst = self.fallback_dir / PROMPT_MD_FILENAME
        dst.write_text(full_prompt, encoding="utf-8")
        return str(dst)
