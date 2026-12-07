"""3D Anisotropic FDM Layer-Strength & Optimal Load-Orientation Optimizer.

Evaluates candidate 3D build-plate orientations for an STL under a specified
mechanical load direction and load mode (tension, bending, compression) using
an orthotropic Tsai-Hill interlayer failure model:
  - Continuous XY filament direction carries full S_xy tensile strength.
  - Interlayer Z build normal carries reduced S_z adhesion strength (40-65% of S_xy).
  - Interlayer shear carries S_shear (45-70% of S_xy).
  - Interlayer Z compression carries ~1.25x S_xy (layers compress together).

Also evaluates real 3D face-normal overhang area (>45 deg) and build-plate
contact area (mm^2) in each candidate orientation, returning a ranked comparison
and the winning optimally-oriented, bed-seated watertight mesh.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Tuple

import numpy as np
import trimesh

# Published FDM orthotropic strength properties (MPa)
FDM_ANISOTROPIC_MATERIALS: Dict[str, Dict[str, Any]] = {
    "pla": {
        "name": "PLA",
        "s_xy_mpa": 55.0,
        "s_z_mpa": 24.0,       # ~44% Z-interlayer adhesion
        "s_shear_mpa": 28.0,
        "s_comp_mpa": 72.0,
    },
    "petg": {
        "name": "PETG",
        "s_xy_mpa": 48.0,
        "s_z_mpa": 28.0,       # ~58% Z-interlayer adhesion (stronger layer bonding)
        "s_shear_mpa": 26.0,
        "s_comp_mpa": 60.0,
    },
    "abs": {
        "name": "ABS",
        "s_xy_mpa": 42.0,
        "s_z_mpa": 21.0,       # ~50% Z-interlayer adhesion
        "s_shear_mpa": 23.0,
        "s_comp_mpa": 55.0,
    },
    "asa": {
        "name": "ASA",
        "s_xy_mpa": 44.0,
        "s_z_mpa": 23.0,       # ~52%
        "s_shear_mpa": 24.0,
        "s_comp_mpa": 56.0,
    },
    "nylon": {
        "name": "Nylon (PA)",
        "s_xy_mpa": 62.0,
        "s_z_mpa": 36.0,       # ~58%
        "s_shear_mpa": 34.0,
        "s_comp_mpa": 78.0,
    },
    "pc": {
        "name": "Polycarbonate",
        "s_xy_mpa": 65.0,
        "s_z_mpa": 30.0,       # ~46%
        "s_shear_mpa": 32.0,
        "s_comp_mpa": 85.0,
    },
    "tpu": {
        "name": "TPU 95A",
        "s_xy_mpa": 32.0,
        "s_z_mpa": 24.0,       # ~75% (very ductile interlayer bonding)
        "s_shear_mpa": 20.0,
        "s_comp_mpa": 38.0,
    },
}

_AXIS_VECTORS: Dict[str, np.ndarray] = {
    "x": np.array([1.0, 0.0, 0.0], dtype=np.float64),
    "y": np.array([0.0, 1.0, 0.0], dtype=np.float64),
    "z": np.array([0.0, 0.0, 1.0], dtype=np.float64),
}

# Candidate build-plate orientations as (id, label, euler_xyz_deg)
_CANDIDATE_ORIENTATIONS: List[Tuple[str, str, Tuple[float, float, float]]] = [
    ("flat_z_up", "As-Modeled (+Z Up)", (0.0, 0.0, 0.0)),
    ("flip_z_down", "Flipped 180° (-Z Up)", (180.0, 0.0, 0.0)),
    ("rot_x_90", "Sideways +Y→Z (Rot X +90°)", (90.0, 0.0, 0.0)),
    ("rot_x_neg90", "Sideways -Y→Z (Rot X -90°)", (-90.0, 0.0, 0.0)),
    ("rot_y_90", "Upright -X→Z (Rot Y +90°)", (0.0, 90.0, 0.0)),
    ("rot_y_neg90", "Upright +X→Z (Rot Y -90°)", (0.0, -90.0, 0.0)),
    ("tilt_x_45", "Diagonal 45° (Rot X +45°)", (45.0, 0.0, 0.0)),
    ("tilt_y_45", "Diagonal 45° (Rot Y +45°)", (0.0, 45.0, 0.0)),
]


def _euler_xyz_matrix(rx_deg: float, ry_deg: float, rz_deg: float) -> np.ndarray:
    rx, ry, rz = math.radians(rx_deg), math.radians(ry_deg), math.radians(rz_deg)
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    Rx = np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]], dtype=np.float64)
    Ry = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]], dtype=np.float64)
    Rz = np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]], dtype=np.float64)
    return Rz @ Ry @ Rx


def _compute_nominal_stress_mpa(
    mesh: trimesh.Trimesh,
    load_axis_idx: int,
    load_mode: str,
    load_force_n: float,
) -> float:
    """Estimate nominal peak engineering stress (MPa) from part bounds & load mode."""
    extents = np.asarray(mesh.extents, dtype=np.float64)
    other = [i for i in range(3) if i != load_axis_idx]
    L = max(float(extents[load_axis_idx]), 1.0)
    b = max(float(extents[other[0]]), 1.0)
    h = max(float(extents[other[1]]), 1.0)

    # Effective solid fill factor relative to bounding box
    bbox_vol = max(L * b * h, 1e-3)
    mesh_vol = abs(float(mesh.volume)) if mesh.is_volume else bbox_vol * 0.65
    fill = max(0.20, min(1.0, mesh_vol / bbox_vol))

    if load_mode == "bending":
        # Cantilever/bending along load axis: sigma = M*c/I = 6*F*L / (b * h^2)
        sec_mod = max((b * (h ** 2) / 6.0) * fill, 1.0)
        return float((load_force_n * L * 0.5) / sec_mod)
    # Tension or compression: sigma = F / A (N / mm^2 == MPa)
    area = max(b * h * fill, 1.0)
    return float(load_force_n / area)


def _tsai_hill_effective_strength_mpa(
    load_vec_world: np.ndarray,
    load_mode: str,
    mat: Dict[str, Any],
) -> Tuple[float, float]:
    """Compute effective orthotropic strength (MPa) & alignment ratio vs S_xy for a world load vector.

    In build-plate coordinates, Z = [0, 0, 1] is the weak interlayer normal.
    Let cos(theta) = |load_vec . Z| be the interlayer component and sin(theta) the in-plane XY component.
    """
    u = load_vec_world / max(float(np.linalg.norm(load_vec_world)), 1e-12)
    c = abs(float(u[2]))                # component along weak Z build normal
    s = math.sqrt(max(0.0, 1.0 - c * c))  # component in strong XY raster plane

    s_xy = float(mat["s_xy_mpa"])
    s_z = float(mat["s_z_mpa"])
    s_sh = float(mat["s_shear_mpa"])
    s_comp = float(mat["s_comp_mpa"])

    if load_mode == "compression":
        # Under pure compression, Z-interlayer presses together instead of peeling apart
        inv_s2 = ((s ** 2) / (s_xy ** 2)) + ((c ** 2) / (s_comp ** 2)) + (((s * c) ** 2) / (s_sh ** 2))
        eff_s = 1.0 / math.sqrt(max(inv_s2, 1e-12))
        ratio = eff_s / s_xy
        return eff_s, ratio

    # Tension or bending (bending has a tensile skin parallel to the load axis)
    # Orthotropic Tsai-Hill failure surface: (cos^2/S_z)^2 + (sin^2/S_xy)^2 + (sin*cos/S_shear)^2 - (sin^2*cos^2/S_xy^2)
    t_xy = (s ** 2) / s_xy
    t_z = (c ** 2) / s_z
    t_sh = (s * c) / s_sh
    fail_idx_sq = (t_xy ** 2) + (t_z ** 2) + (t_sh ** 2) - ((s ** 2) * (c ** 2) / (s_xy ** 2))
    eff_s = 1.0 / math.sqrt(max(fail_idx_sq, 1e-12))
    ratio = eff_s / s_xy
    return eff_s, ratio


def _evaluate_printability(mesh_rot: trimesh.Trimesh) -> Tuple[float, float, float]:
    """Compute (overhang_area_pct, bed_contact_area_mm2, build_height_mm) for a bed-seated rotated mesh."""
    z_min = float(mesh_rot.bounds[0][2])
    z_max = float(mesh_rot.bounds[1][2])
    height = max(0.0, z_max - z_min)

    normals = np.asarray(mesh_rot.face_normals, dtype=np.float64)
    areas = np.asarray(mesh_rot.area_faces, dtype=np.float64)
    centroids = np.asarray(mesh_rot.triangles_center, dtype=np.float64)
    total_area = max(float(np.sum(areas)), 1e-9)

    # Bed contact faces: near Z_min (within 0.35 mm) and facing downward (nz < -0.7)
    on_bed = (centroids[:, 2] <= z_min + 0.35) & (normals[:, 2] < -0.70)
    bed_area = float(np.sum(areas[on_bed]))

    # Overhang faces: NOT on the bed, and facing downward steeper than 45 deg (nz < -cos(45 deg) = -0.707)
    overhang_mask = (~on_bed) & (normals[:, 2] < -0.7071)
    overhang_area = float(np.sum(areas[overhang_mask]))
    overhang_pct = 100.0 * overhang_area / total_area

    return overhang_pct, bed_area, height


def optimize_anisotropic_orientation(
    mesh: trimesh.Trimesh,
    load_axis: str = "x",
    load_mode: str = "tension",
    load_force_n: float = 250.0,
    material: str = "pla",
) -> Tuple[trimesh.Trimesh, Dict[str, Any]]:
    """Evaluate 8 build-plate orientations under orthotropic FDM layer strength + printability.

    Returns `(best_oriented_mesh, report_dict)`.
    """
    if mesh is None or len(mesh.vertices) == 0 or len(mesh.faces) == 0:
        raise ValueError("Input mesh is empty.")

    mat_key = material.strip().lower()
    if mat_key not in FDM_ANISOTROPIC_MATERIALS:
        raise ValueError(
            f"Unsupported material '{material}'. Choose from: {', '.join(sorted(FDM_ANISOTROPIC_MATERIALS))}."
        )
    mat = FDM_ANISOTROPIC_MATERIALS[mat_key]

    ax_key = load_axis.strip().lower()
    if ax_key not in _AXIS_VECTORS:
        raise ValueError(f"Unsupported load_axis '{load_axis}'. Choose 'x', 'y', or 'z'.")
    load_axis_idx = {"x": 0, "y": 1, "z": 2}[ax_key]

    mode_key = load_mode.strip().lower()
    if mode_key not in ("tension", "bending", "compression"):
        raise ValueError(f"Unsupported load_mode '{load_mode}'. Choose 'tension', 'bending', or 'compression'.")

    force_n = max(1.0, min(50000.0, float(load_force_n)))
    nominal_stress_mpa = _compute_nominal_stress_mpa(mesh, load_axis_idx, mode_key, force_n)
    load_vec_local = _AXIS_VECTORS[ax_key]

    candidates: List[Dict[str, Any]] = []
    rotated_meshes: Dict[str, trimesh.Trimesh] = {}

    for oid, label, euler_deg in _CANDIDATE_ORIENTATIONS:
        R = _euler_xyz_matrix(*euler_deg)
        T = np.eye(4, dtype=np.float64)
        T[:3, :3] = R

        m_rot = mesh.copy()
        m_rot.apply_transform(T)
        # Seat cleanly on Z = 0 and center XY at origin
        bounds = m_rot.bounds
        cx = 0.5 * (float(bounds[0][0]) + float(bounds[1][0]))
        cy = 0.5 * (float(bounds[0][1]) + float(bounds[1][1]))
        m_rot.apply_translation([-cx, -cy, -float(bounds[0][2])])

        load_vec_world = R @ load_vec_local
        eff_strength_mpa, strength_ratio = _tsai_hill_effective_strength_mpa(load_vec_world, mode_key, mat)
        safety_factor = eff_strength_mpa / max(nominal_stress_mpa, 1e-6)
        interlayer_angle_deg = math.degrees(math.acos(min(1.0, abs(float(load_vec_world[2])))))

        overhang_pct, bed_area_mm2, build_height_mm = _evaluate_printability(m_rot)

        # Combined print-ready strength score (0-100):
        # 65% anisotropic strength retention + 25% low-overhang printability + 10% bed stability
        strength_pts = min(1.0, strength_ratio) * 65.0
        overhang_pts = max(0.0, 1.0 - overhang_pct / 45.0) * 25.0
        bed_ref = max(float(np.max(mesh.extents)) ** 2 * 0.25, 1.0)
        bed_pts = min(1.0, bed_area_mm2 / bed_ref) * 10.0
        score = round(strength_pts + overhang_pts + bed_pts, 1)

        if safety_factor >= 2.0 and strength_ratio >= 0.85:
            verdict = "OPTIMAL"
        elif safety_factor >= 1.25 and strength_ratio >= 0.65:
            verdict = "GOOD"
        elif safety_factor >= 1.0:
            verdict = "WEAK_Z_BOND"
        else:
            verdict = "FAIL_RISK"

        candidates.append(
            {
                "id": oid,
                "label": label,
                "euler_xyz_deg": list(euler_deg),
                "effective_strength_mpa": round(eff_strength_mpa, 2),
                "strength_ratio_pct": round(strength_ratio * 100.0, 1),
                "safety_factor": round(safety_factor, 2),
                "interlayer_angle_deg": round(interlayer_angle_deg, 1),
                "overhang_area_pct": round(overhang_pct, 1),
                "bed_contact_area_mm2": round(bed_area_mm2, 1),
                "build_height_mm": round(build_height_mm, 2),
                "score": score,
                "verdict": verdict,
            }
        )
        rotated_meshes[oid] = m_rot

    # Rank highest combined score first (tie-break by highest strength, then lowest overhang, then lowest height)
    candidates.sort(
        key=lambda c: (-c["score"], -c["effective_strength_mpa"], c["overhang_area_pct"], c["build_height_mm"])
    )
    best = candidates[0]
    worst = min(candidates, key=lambda c: c["effective_strength_mpa"])
    as_modeled = next(c for c in candidates if c["id"] == "flat_z_up")
    best_mesh = rotated_meshes[best["id"]]

    strength_gain_vs_worst_pct = round(
        100.0 * (best["effective_strength_mpa"] - worst["effective_strength_mpa"]) / max(worst["effective_strength_mpa"], 1e-6),
        1,
    )
    strength_gain_vs_original_pct = round(
        100.0 * (best["effective_strength_mpa"] - as_modeled["effective_strength_mpa"]) / max(as_modeled["effective_strength_mpa"], 1e-6),
        1,
    )

    report: Dict[str, Any] = {
        "material": mat_key,
        "material_name": mat["name"],
        "s_xy_mpa": mat["s_xy_mpa"],
        "s_z_mpa": mat["s_z_mpa"],
        "load_axis": ax_key,
        "load_mode": mode_key,
        "load_force_n": round(force_n, 1),
        "nominal_stress_mpa": round(nominal_stress_mpa, 2),
        "best_orientation": best,
        "worst_orientation": worst,
        "as_modeled_orientation": as_modeled,
        "strength_gain_vs_worst_pct": strength_gain_vs_worst_pct,
        "strength_gain_vs_original_pct": strength_gain_vs_original_pct,
        "candidates": candidates,
        "optimal_mesh_watertight": bool(best_mesh.is_watertight),
        "optimal_mesh_is_volume": bool(best_mesh.is_volume),
        "optimal_mesh_faces": int(len(best_mesh.faces)),
    }
    return best_mesh, report
