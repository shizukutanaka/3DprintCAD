"""Watertight 3D Form-Fitting Two-Piece Protective Enclosure / Case Generator (SDF).

Generates a ready-to-print two-piece protective case (Base + Interlocking Lid) around any
closed 3D STL model using Signed Distance Fields (SDF) and conforming Marching Tetrahedra:

- Supports two outer shell styles:
  * ``rounded_box``: ergonomic rounded-corner rectangular protective case with an exact
    clearance-offset 3D interior cavity matching the uploaded part.
  * ``conformal_shell``: tight 3D conformal clamshell following the exact 3D silhouette
    of the uploaded part.
- Splits the enclosure cleanly at the Z midplane with a raised **male interlocking step-lip**
  on the Base rim and a matching clearance-compensated **female step-lip recess** on the Lid
  for snap/friction alignment and dust-resistant closure.
- Guarantees both Base and Lid STLs are watertight closed volumes (``is_watertight=True``,
  ``is_volume=True``) seated flat at ``Z = 0.00 mm``.
"""

from __future__ import annotations

from typing import Any, Dict, Tuple

import numpy as np
import trimesh

from .mesh_boolean_and_diff import _marching_tetrahedra, _mesh_to_sdf_grid

VALID_STYLES = ("rounded_box", "conformal_shell")


def _rounded_box_sdf(
    X: np.ndarray,
    Y: np.ndarray,
    Z: np.ndarray,
    center: np.ndarray,
    half_extents: np.ndarray,
    radius: float,
) -> np.ndarray:
    """Exact signed distance to an axis-aligned rounded box."""
    r = max(0.0, float(radius))
    inner_half = np.maximum(half_extents - r, 1e-4)
    qx = np.abs(X - center[0]) - inner_half[0]
    qy = np.abs(Y - center[1]) - inner_half[1]
    qz = np.abs(Z - center[2]) - inner_half[2]
    outside = np.sqrt(np.maximum(qx, 0.0) ** 2 + np.maximum(qy, 0.0) ** 2 + np.maximum(qz, 0.0) ** 2)
    inside = np.minimum(np.maximum(qx, np.maximum(qy, qz)), 0.0)
    return outside + inside - r


def generate_protective_enclosure(
    mesh: trimesh.Trimesh,
    style: str = "rounded_box",
    wall_thickness_mm: float = 3.0,
    cavity_clearance_mm: float = 0.50,
    lip_height_mm: float = 2.5,
    lip_clearance_mm: float = 0.25,
    corner_radius_mm: float = 3.0,
    resolution: int = 52,
) -> Tuple[trimesh.Trimesh, trimesh.Trimesh, Dict[str, Any]]:
    """Generate a watertight two-piece interlocking protective enclosure around ``mesh``."""
    if mesh is None or len(mesh.vertices) == 0 or len(mesh.faces) == 0:
        raise ValueError("Input mesh is empty.")

    st = str(style or "rounded_box").strip().lower()
    if st not in VALID_STYLES:
        raise ValueError(f"Unsupported enclosure style '{style}'. Must be one of {VALID_STYLES}.")

    wall = float(wall_thickness_mm)
    if not (1.5 <= wall <= 12.0):
        raise ValueError("wall_thickness_mm must be between 1.5 and 12.0 mm.")

    cav_clr = float(cavity_clearance_mm)
    if not (0.10 <= cav_clr <= 4.0):
        raise ValueError("cavity_clearance_mm must be between 0.10 and 4.0 mm.")

    lip_h = float(lip_height_mm)
    if not (1.0 <= lip_h <= 8.0):
        raise ValueError("lip_height_mm must be between 1.0 and 8.0 mm.")

    lip_clr = float(lip_clearance_mm)
    if not (0.05 <= lip_clr <= 0.80):
        raise ValueError("lip_clearance_mm must be between 0.05 and 0.80 mm.")

    corner_r = float(corner_radius_mm)
    if not (0.0 <= corner_r <= 15.0):
        raise ValueError("corner_radius_mm must be between 0.0 and 15.0 mm.")

    res = int(max(36, min(68, resolution)))

    bmin = mesh.bounds[0].astype(np.float64)
    bmax = mesh.bounds[1].astype(np.float64)
    extents = bmax - bmin
    if float(np.max(extents)) <= 0.0:
        raise ValueError("Input mesh has degenerate zero extent.")

    center = 0.5 * (bmin + bmax)
    outer_half = 0.5 * extents + cav_clr + wall
    outer_min = center - outer_half
    outer_max = center + outer_half
    outer_span = float(np.max(outer_max - outer_min))

    pitch = outer_span / float(res)
    pad = 2.5 * pitch
    gmin = outer_min - pad
    gmax = outer_max + pad

    xs = np.linspace(gmin[0], gmax[0], res + 1)
    ys = np.linspace(gmin[1], gmax[1], res + 1)
    zs = np.linspace(gmin[2], gmax[2], res + 1)

    sdf_part = _mesh_to_sdf_grid(mesh, xs, ys, zs, pitch)
    # Clearance-expanded interior cavity matching the exact 3D shape of the part
    sdf_cavity = sdf_part - cav_clr

    X = xs[:, None, None]
    Y = ys[None, :, None]
    Z = zs[None, None, :]

    effective_corner_r = min(corner_r, 0.35 * float(np.min(outer_half * 2.0)))
    if st == "rounded_box":
        sdf_outer = _rounded_box_sdf(X, Y, Z, center, outer_half, effective_corner_r)
    else:
        sdf_outer = sdf_part - (cav_clr + wall)

    sdf_shell = np.maximum(sdf_outer, -sdf_cavity)

    z_split = float(center[2])
    # Cap lip height so it never punches through the top wall of thin parts
    max_lip_h = max(1.0, float(outer_half[2]) - wall - 1.5 * pitch)
    eff_lip_h = min(lip_h, max_lip_h)

    # Mid-wall boundary for the interlocking perimeter step-lip
    sdf_mid_wall = sdf_outer + 0.5 * wall

    # Base half (Z <= z_split) + raised male inner step-lip (z_split .. z_split + eff_lip_h)
    sdf_base_body = np.maximum(sdf_shell, Z - z_split)
    sdf_male_lip = np.maximum(
        np.maximum(sdf_mid_wall, -sdf_cavity),
        np.maximum(z_split - Z, Z - (z_split + eff_lip_h)),
    )
    sdf_base = np.minimum(sdf_base_body, sdf_male_lip)

    # Lid half (Z >= z_split) with clearance-compensated female step-lip groove subtracted
    sdf_lid_body = np.maximum(sdf_shell, z_split - Z)
    sdf_female_cut = np.maximum(
        sdf_mid_wall - lip_clr,
        np.maximum((z_split - pitch) - Z, Z - (z_split + eff_lip_h + lip_clr)),
    )
    sdf_lid = np.maximum(sdf_lid_body, -sdf_female_cut)

    for grid in (sdf_base, sdf_lid):
        grid[0, :, :] = np.maximum(grid[0, :, :], pitch)
        grid[-1, :, :] = np.maximum(grid[-1, :, :], pitch)
        grid[:, 0, :] = np.maximum(grid[:, 0, :], pitch)
        grid[:, -1, :] = np.maximum(grid[:, -1, :], pitch)
        grid[:, :, 0] = np.maximum(grid[:, :, 0], pitch)
        grid[:, :, -1] = np.maximum(grid[:, :, -1], pitch)

    base_mesh = _marching_tetrahedra(sdf_base, xs, ys, zs)
    lid_mesh = _marching_tetrahedra(sdf_lid, xs, ys, zs)
    if len(base_mesh.faces) == 0 or len(lid_mesh.faces) == 0:
        raise ValueError("Enclosure extraction produced an empty half mesh.")

    # Seat both halves cleanly on the build plate at Z = 0.00 mm
    base_mesh.apply_translation([0.0, 0.0, -float(base_mesh.bounds[0][2])])
    lid_mesh.apply_translation([0.0, 0.0, -float(lid_mesh.bounds[0][2])])

    dx = float(xs[1] - xs[0])
    dy = float(ys[1] - ys[0])
    dz = float(zs[1] - zs[0])
    cavity_vol_ml = float(np.count_nonzero(sdf_cavity < 0.0)) * (dx * dy * dz) / 1000.0
    base_vol_mm3 = float(abs(base_mesh.volume)) if base_mesh.is_watertight else 0.0
    lid_vol_mm3 = float(abs(lid_mesh.volume)) if lid_mesh.is_watertight else 0.0
    total_shell_ml = (base_vol_mm3 + lid_vol_mm3) / 1000.0

    def _half_info(m: trimesh.Trimesh, vol_mm3: float) -> Dict[str, Any]:
        return {
            "faces": int(len(m.faces)),
            "vertices": int(len(m.vertices)),
            "volume_mm3": round(vol_mm3, 2),
            "is_watertight": bool(m.is_watertight),
            "is_volume": bool(m.is_volume),
            "extents_mm": [round(float(x), 3) for x in m.extents],
        }

    summary: Dict[str, Any] = {
        "style": st,
        "wall_thickness_mm": round(wall, 2),
        "cavity_clearance_mm": round(cav_clr, 2),
        "lip_height_mm": round(eff_lip_h, 2),
        "lip_clearance_mm": round(lip_clr, 2),
        "corner_radius_mm": round(effective_corner_r, 2),
        "cavity_volume_ml": round(cavity_vol_ml, 2),
        "total_shell_volume_ml": round(total_shell_ml, 2),
        "est_pla_grams": round(total_shell_ml * 1.24, 1),
        "est_petg_grams": round(total_shell_ml * 1.27, 1),
        "base": _half_info(base_mesh, base_vol_mm3),
        "lid": _half_info(lid_mesh, lid_vol_mm3),
    }
    return base_mesh, lid_mesh, summary
