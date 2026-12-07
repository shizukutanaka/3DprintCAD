"""Watertight 3D Fastener, Helical ISO Metric Thread & Heat-Set Brass Insert Generator via SDF.

Generates functional 3D-printable mechanical hardware features directly onto any STL face
(Top +Z, Bottom -Z, Front -Y, Back +Y) without breaking manifoldness:

- ``heat_set_insert``: CNC Kitchen / Ruthex standard tapered brass heat-set insert pilot hole
  with 45° lead-in chamfer and optional reinforced concentric outer boss.
- ``counterbore``: DIN 912 Socket Head Cap Screw (SHCS) clearance bore + stepped head pocket.
- ``internal_thread``: Helical 60° ISO 261 metric tapped hole with radial FDM print clearance
  and 45° entry countersink.
- ``external_stud``: Protruding helical 60° ISO 261 metric threaded bolt stud with radial FDM
  clearance and 45° tip lead-in chamfer.

All features are evaluated analytically as Signed Distance Fields, combined via exact SDF
Boolean union/subtraction, and extracted as guaranteed-watertight, bed-seated (Z = 0.00 mm)
STL meshes using conforming 5-tetrahedra Marching Tetrahedra.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Tuple

import numpy as np
import trimesh

from .mesh_boolean_and_diff import _marching_tetrahedra, _mesh_to_sdf_grid

# ISO 261 Metric Coarse + DIN 912 SHCS + Ruthex/CNC Kitchen Heat-Set Insert standards (mm)
_METRIC_SPECS: Dict[str, Dict[str, float]] = {
    "M3": {
        "nominal_d": 3.0,
        "pitch": 0.50,
        "clear_d": 3.4,
        "cbore_d": 6.0,
        "head_h": 3.2,
        "insert_top_d": 4.2,
        "insert_bot_d": 4.0,
        "insert_depth": 5.7,
        "boss_od": 8.6,
    },
    "M4": {
        "nominal_d": 4.0,
        "pitch": 0.70,
        "clear_d": 4.5,
        "cbore_d": 7.6,
        "head_h": 4.2,
        "insert_top_d": 5.8,
        "insert_bot_d": 5.6,
        "insert_depth": 8.1,
        "boss_od": 11.2,
    },
    "M5": {
        "nominal_d": 5.0,
        "pitch": 0.80,
        "clear_d": 5.5,
        "cbore_d": 9.2,
        "head_h": 5.2,
        "insert_top_d": 6.6,
        "insert_bot_d": 6.4,
        "insert_depth": 9.5,
        "boss_od": 12.8,
    },
    "M6": {
        "nominal_d": 6.0,
        "pitch": 1.00,
        "clear_d": 6.6,
        "cbore_d": 10.8,
        "head_h": 6.2,
        "insert_top_d": 8.2,
        "insert_bot_d": 7.9,
        "insert_depth": 12.7,
        "boss_od": 15.6,
    },
    "M8": {
        "nominal_d": 8.0,
        "pitch": 1.25,
        "clear_d": 9.0,
        "cbore_d": 14.0,
        "head_h": 8.2,
        "insert_top_d": 9.8,
        "insert_bot_d": 9.5,
        "insert_depth": 12.7,
        "boss_od": 18.4,
    },
    "M10": {
        "nominal_d": 10.0,
        "pitch": 1.50,
        "clear_d": 11.0,
        "cbore_d": 17.0,
        "head_h": 10.2,
        "insert_top_d": 12.2,
        "insert_bot_d": 11.8,
        "insert_depth": 15.0,
        "boss_od": 22.0,
    },
    "M12": {
        "nominal_d": 12.0,
        "pitch": 1.75,
        "clear_d": 13.5,
        "cbore_d": 19.5,
        "head_h": 12.2,
        "insert_top_d": 14.4,
        "insert_bot_d": 14.0,
        "insert_depth": 16.0,
        "boss_od": 25.0,
    },
}

_FACE_SPECS: Dict[str, Tuple[int, int, int, float]] = {
    "top_z": (0, 1, 2, 1.0),
    "bottom_z": (0, 1, 2, -1.0),
    "front_y": (0, 2, 1, -1.0),
    "back_y": (0, 2, 1, 1.0),
}

_VALID_FEATURES = ("heat_set_insert", "counterbore", "internal_thread", "external_stud")


def add_fastener_to_mesh(
    mesh: trimesh.Trimesh,
    feature_type: str = "heat_set_insert",
    metric_size: str = "M6",
    face: str = "top_z",
    depth_mm: float = 10.0,
    boss_height_mm: float = 2.5,
    clearance_mm: float = 0.20,
    offset_u_mm: float = 0.0,
    offset_v_mm: float = 0.0,
    resolution: int = 60,
) -> Tuple[trimesh.Trimesh, Dict[str, Any]]:
    """Apply a watertight 3D fastener, helical ISO thread, or heat-set insert boss to ``mesh``."""
    if mesh is None or len(mesh.vertices) == 0 or len(mesh.faces) == 0:
        raise ValueError("Input mesh is empty.")

    feat = str(feature_type or "heat_set_insert").strip().lower()
    if feat not in _VALID_FEATURES:
        raise ValueError(f"Unsupported feature_type '{feature_type}'. Choose one of {list(_VALID_FEATURES)}.")

    size_key = str(metric_size or "M6").strip().upper()
    if size_key not in _METRIC_SPECS:
        raise ValueError(f"Unsupported metric_size '{metric_size}'. Choose one of {list(_METRIC_SPECS.keys())}.")

    face_key = str(face or "top_z").strip().lower()
    if face_key not in _FACE_SPECS:
        raise ValueError(f"Unsupported face '{face}'. Choose one of {list(_FACE_SPECS.keys())}.")

    depth = float(depth_mm)
    if not (2.0 <= depth <= 60.0):
        raise ValueError("depth_mm must be between 2.0 and 60.0 mm.")

    boss_h = float(boss_height_mm)
    if not (0.0 <= boss_h <= 25.0):
        raise ValueError("boss_height_mm must be between 0.0 and 25.0 mm.")

    clearance = float(clearance_mm)
    if not (0.0 <= clearance <= 1.0):
        raise ValueError("clearance_mm must be between 0.0 and 1.0 mm.")

    res = int(max(36, min(80, resolution)))
    spec = _METRIC_SPECS[size_key]
    u_axis, v_axis, w_axis, outward_sign = _FACE_SPECS[face_key]

    bmin = mesh.bounds[0].astype(np.float64).copy()
    bmax = mesh.bounds[1].astype(np.float64).copy()
    extents = bmax - bmin
    if float(np.max(extents)) <= 0:
        raise ValueError("Input mesh has degenerate zero extent.")

    face_w = float(bmax[w_axis]) if outward_sign > 0 else float(bmin[w_axis])
    u_center = 0.5 * float(bmin[u_axis] + bmax[u_axis]) + float(offset_u_mm)
    v_center = 0.5 * float(bmin[v_axis] + bmax[v_axis]) + float(offset_v_mm)

    # Determine outward protrusion and radial footprint to expand SDF grid bounds cleanly
    if feat == "heat_set_insert":
        protrusion = boss_h
        max_radius = 0.5 * spec["boss_od"]
    elif feat == "external_stud":
        protrusion = depth
        max_radius = 0.5 * spec["nominal_d"]
    elif feat == "counterbore":
        protrusion = 0.0
        max_radius = 0.5 * (spec["cbore_d"] + clearance)
    else:
        protrusion = 0.0
        max_radius = 0.5 * spec["nominal_d"] + clearance

    grid_bmin = bmin.copy()
    grid_bmax = bmax.copy()
    if protrusion > 0:
        if outward_sign > 0:
            grid_bmax[w_axis] += protrusion
        else:
            grid_bmin[w_axis] -= protrusion

    # Ensure grid covers offset fastener radially if near edge
    grid_bmin[u_axis] = min(grid_bmin[u_axis], u_center - max_radius)
    grid_bmax[u_axis] = max(grid_bmax[u_axis], u_center + max_radius)
    grid_bmin[v_axis] = min(grid_bmin[v_axis], v_center - max_radius)
    grid_bmax[v_axis] = max(grid_bmax[v_axis], v_center + max_radius)

    span = float(np.max(grid_bmax - grid_bmin))
    pitch = span / float(res)
    pad = 2.5 * pitch
    gmin = grid_bmin - pad
    gmax = grid_bmax + pad

    xs = np.linspace(gmin[0], gmax[0], res + 1)
    ys = np.linspace(gmin[1], gmax[1], res + 1)
    zs = np.linspace(gmin[2], gmax[2], res + 1)
    coords = (xs, ys, zs)

    sdf_mesh = _mesh_to_sdf_grid(mesh, xs, ys, zs, pitch)

    # Local cylindrical coordinates (r, theta, s) broadcast cleanly on the 3D grid
    u_arr = coords[u_axis] - u_center
    v_arr = coords[v_axis] - v_center
    s_arr = outward_sign * (coords[w_axis] - face_w)

    # Reshape 1D coordinate arrays into 3D broadcast shapes matching (nx, ny, nz)
    shape_u = [1, 1, 1]
    shape_u[u_axis] = len(u_arr)
    shape_v = [1, 1, 1]
    shape_v[v_axis] = len(v_arr)
    shape_s = [1, 1, 1]
    shape_s[w_axis] = len(s_arr)

    U = u_arr.reshape(shape_u)
    V = v_arr.reshape(shape_v)
    S = s_arr.reshape(shape_s)

    R = np.sqrt(U * U + V * V)  # shape spans u_axis and v_axis; broadcasts across w_axis
    THETA = np.arctan2(V, U)

    thread_pitch = spec["pitch"]
    cos30 = 0.8660254037844386

    if feat == "heat_set_insert":
        # 1. Optional reinforced concentric outer boss (unioned with mesh)
        if boss_h > 0.0:
            r_boss = 0.5 * spec["boss_od"]
            # Slight 45° top outer bevel (0.4 mm) for clean FDM overhangs & chamfered look
            bevel = min(0.4, 0.25 * boss_h)
            r_boss_profile = r_boss - np.maximum(0.0, S - (boss_h - bevel))
            embed = max(1.5, 2.0 * pitch)
            sdf_boss = np.maximum(R - r_boss_profile, np.maximum(-embed - S, S - boss_h))
            sdf_base = np.minimum(sdf_mesh, sdf_boss)
        else:
            sdf_base = sdf_mesh

        # 2. Tapered heat-set pilot pocket + 45° lead-in chamfer (subtracted from boss+mesh)
        d_into = boss_h - S  # 0 at top entry lip, positive going inward
        t = np.clip(d_into / depth, 0.0, 1.0)
        r_top = 0.5 * (spec["insert_top_d"] + clearance)
        r_bot = 0.5 * (spec["insert_bot_d"] + clearance)
        r_pilot = r_top * (1.0 - t) + r_bot * t
        chamfer = min(0.65, 0.2 * depth)
        r_entry = r_top + np.maximum(0.0, chamfer - np.maximum(d_into, 0.0))
        r_cavity = np.maximum(r_pilot, r_entry)
        sdf_hole = np.maximum(R - r_cavity, np.maximum(d_into - depth, -d_into - 2.0 * pitch))
        sdf_out = np.maximum(sdf_base, -sdf_hole)

    elif feat == "counterbore":
        d_into = -S
        r_clear = 0.5 * (spec["clear_d"] + clearance)
        r_cbore = 0.5 * (spec["cbore_d"] + clearance)
        head_depth = min(spec["head_h"] + 0.3, depth * 0.85)
        sdf_bore = np.maximum(R - r_clear, np.maximum(d_into - depth, -d_into - 2.0 * pitch))
        sdf_head = np.maximum(R - r_cbore, np.maximum(d_into - head_depth, -d_into - 2.0 * pitch))
        sdf_cavity = np.minimum(sdf_bore, sdf_head)
        sdf_out = np.maximum(sdf_mesh, -sdf_cavity)

    elif feat == "internal_thread":
        d_into = -S
        # Ensure thread pitch is safely resolvable at the chosen grid density while honoring ISO coarse
        eff_pitch = max(thread_pitch, 1.6 * pitch)
        h_thread = 0.5412658773652741 * eff_pitch  # ISO 60° 5/8 * H
        r_maj = 0.5 * spec["nominal_d"] + clearance
        r_min = max(0.35 * spec["nominal_d"], r_maj - h_thread)

        # Helical 60° V-groove phase
        phase = np.mod(d_into - eff_pitch * (THETA / (2.0 * math.pi)), eff_pitch) / eff_pitch
        tri = 1.0 - 2.0 * np.abs(phase - 0.5)
        r_eff = r_min + (r_maj - r_min) * tri

        # 45° entry countersink chamfer so bolts engage cleanly
        chamfer = min(0.6 * eff_pitch, 0.2 * depth)
        r_entry = r_maj + np.maximum(0.0, chamfer - np.maximum(d_into, 0.0))
        r_cavity = np.maximum(r_eff, r_entry)

        sdf_cavity = np.maximum(
            (R - r_cavity) * cos30,
            np.maximum(d_into - depth, -d_into - 2.0 * pitch),
        )
        sdf_out = np.maximum(sdf_mesh, -sdf_cavity)
        thread_pitch = eff_pitch

    else:  # external_stud
        eff_pitch = max(thread_pitch, 1.6 * pitch)
        h_thread = 0.5412658773652741 * eff_pitch
        r_maj = max(0.8, 0.5 * spec["nominal_d"] - clearance)
        r_min = max(0.35 * spec["nominal_d"], r_maj - h_thread)

        phase = np.mod(S - eff_pitch * (THETA / (2.0 * math.pi)), eff_pitch) / eff_pitch
        tri = 1.0 - 2.0 * np.abs(phase - 0.5)
        r_eff = r_min + (r_maj - r_min) * tri

        # 45° tip lead-in chamfer so nuts start easily
        chamfer = min(0.65 * eff_pitch, 0.25 * depth)
        r_tip = r_maj - np.maximum(0.0, S - (depth - chamfer))
        r_stud = np.minimum(r_eff, r_tip)

        embed = max(1.5, 2.0 * pitch)
        sdf_stud = np.maximum(
            (R - r_stud) * cos30,
            np.maximum(-embed - S, S - depth),
        )
        sdf_out = np.minimum(sdf_mesh, sdf_stud)
        thread_pitch = eff_pitch

    # Guarantee closed watertight outer boundary
    sdf_out[0, :, :] = np.maximum(sdf_out[0, :, :], pitch)
    sdf_out[-1, :, :] = np.maximum(sdf_out[-1, :, :], pitch)
    sdf_out[:, 0, :] = np.maximum(sdf_out[:, 0, :], pitch)
    sdf_out[:, -1, :] = np.maximum(sdf_out[:, -1, :], pitch)
    sdf_out[:, :, 0] = np.maximum(sdf_out[:, :, 0], pitch)
    sdf_out[:, :, -1] = np.maximum(sdf_out[:, :, -1], pitch)

    out_mesh = _marching_tetrahedra(sdf_out, xs, ys, zs)
    if len(out_mesh.faces) == 0:
        raise ValueError("Fastener SDF extraction produced an empty mesh; check depth and mesh size.")

    # Seat cleanly on build plate (Z = 0.00 mm)
    out_mesh.apply_translation([0.0, 0.0, -float(out_mesh.bounds[0][2])])

    orig_vol = float(abs(mesh.volume)) if mesh.is_watertight else 0.0
    out_vol = float(abs(out_mesh.volume)) if out_mesh.is_watertight else 0.0
    vol_delta_pct = ((out_vol - orig_vol) / orig_vol * 100.0) if orig_vol > 0 else 0.0

    summary: Dict[str, Any] = {
        "feature_type": feat,
        "metric_size": size_key,
        "face": face_key,
        "nominal_diameter_mm": round(spec["nominal_d"], 2),
        "thread_pitch_mm": round(thread_pitch, 3),
        "depth_mm": round(depth, 2),
        "boss_height_mm": round(boss_h if feat == "heat_set_insert" else 0.0, 2),
        "clearance_mm": round(clearance, 2),
        "offset_u_mm": round(float(offset_u_mm), 2),
        "offset_v_mm": round(float(offset_v_mm), 2),
        "grid_pitch_mm": round(pitch, 3),
        "faces": int(len(out_mesh.faces)),
        "vertices": int(len(out_mesh.vertices)),
        "is_watertight": bool(out_mesh.is_watertight),
        "is_volume": bool(out_mesh.is_volume),
        "original_volume_mm3": round(orig_vol, 2),
        "result_volume_mm3": round(out_vol, 2),
        "volume_delta_pct": round(vol_delta_pct, 2),
        "extents_mm": [round(float(x), 3) for x in out_mesh.extents],
    }
    return out_mesh, summary
