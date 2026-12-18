# Creative AI Studio — Agent Playbook (`AGENTS.md`)

Drop a copy of this file into the root of any Blender / Unreal / REAPER / DaVinci project folder before starting an OpenCode (or Cline) session.

---

## 1. Core Endurance Principles (Preventing Context Rot)

1. **Scripts on disk, never giant inline blobs.**
   - Do **not** repeatedly paste 200–500 lines of Python directly into `execute_blender_code`.
   - Write modular, idempotent Python scripts into `scripts/` (e.g., `scripts/01_blockout.py`, `scripts/02_primary_forms.py`, `scripts/03_details.py`, `scripts/04_materials.py`, `scripts/05_lighting_camera.py`).
   - Run them inside Blender via a minimal loader call in `execute_blender_code`:
     ```python
     import runpy
     runpy.run_path(r"<project-root>/scripts/01_blockout.py", run_name="__main__")
     ```
2. **One structural pass per tool call + incremental checkpoints.**
   - Tackle one clear pass per iteration: silhouette/blockout → primary forms → secondary bevels/details → UVs & materials → lighting & camera.
   - Save an incremental checkpoint after every verified pass (`checkpoints/<asset>_v01_blockout.blend`, etc.).
3. **Keep `SCENE_STATE.md` as your persistent memory.**
   - Maintain `SCENE_STATE.md` in the project root (under ~150 lines) with unit scale, collections, object bounding boxes, materials, latest checkpoint, known issues, and the next concrete pass.
   - When context reaches 60–65%, update `SCENE_STATE.md` and run `/compact` (or start a fresh session and read `SCENE_STATE.md` first).

---

## 2. 3D Execution & Visual Verification Rules

- Prefer `bpy`/`bmesh` helpers (`bmesh.ops.recalc_face_normals`) and procedural modifiers (`BEVEL`, `SOLIDIFY`, `MIRROR`, `ARRAY`, `SUBSURF`, `WEIGHTED_NORMAL`) over raw hand-derived vertex math.
- Work in real-world meters (`1 BU = 1.0 m`), Z-up, grounded at `Z = 0.0`, and apply rotation/scale transforms before bevels, booleans, UVs, or export.
- Capture viewport verification renders at **768×768 or 1024×1024 JPEG (quality ~80)** (at most 2 angles per pass; avoid camera-tweak loops).
- Before any destructive operation, confirm target names explicitly or save a checkpoint first.
