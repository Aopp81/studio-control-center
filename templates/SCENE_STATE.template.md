# SCENE_STATE — `<Project / Asset Name>`

> Keep this file concise (<150 lines). Update after every verified pass. Read this first after `/compact` or in any new session.

- **Target App(s):** Blender (`<project>/...`) / Unreal Engine (`/Game/<Project>/...`)
- **Scale & Orientation:** Real-world meters (`1 BU = 1 m`), Z-up, grounded at `Z = 0.0`
- **Target Aesthetic / Reference:** `<brief 1–2 line style & proportion notes>`
- **Latest Verified Checkpoint:** `checkpoints/<asset>_v01_blockout.blend`

## Collections & Key Objects

| Collection | Object / Actor | World Bounds (X × Y × Z m) | Notes / Status |
|---|---|---|---|
| `01_Hero` | `Hero_MainBody` | `2.40 × 1.10 × 1.35` | Blockout verified |
| `04_Lights` | `Key_Area`, `Rim_Area` | — | Neutral 3-point lookdev rig |

## Modular Scripts on Disk

| Script | Responsibility | Status |
|---|---|---|
| `scripts/01_blockout.py` | Base silhouette & proportion proxies | Done |
| `scripts/02_primary_forms.py` | Panel splits, bevels, primary cutouts | Pending |
| `scripts/03_details.py` | Fasteners, vents, trim, secondary details | Pending |
| `scripts/04_materials.py` | Procedural PBR shaders & UV check | Pending |
| `scripts/05_export.py` | Apply transforms + FBX/glTF export to `exports/` | Pending |

## Active Materials / Shader Slots
- `M_Primary` — base material

## Visual Critique Log (Latest Pass Only)
- **Pass v01:** Pending initial visual check.

## Next Concrete Step
1. Build base blockout in `scripts/01_blockout.py`, save `v01_blockout.blend`, and capture a 768×768 viewport check.
