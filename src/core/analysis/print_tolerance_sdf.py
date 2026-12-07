"""Watertight 3D Print-Tolerance Pre-Processor: SDF Edge Filleting, Elephant's-Foot Chamfer & XY Offset.

Prepares any closed 3D STL for accurate, crack-resistant FDM/SLA 3D printing without needing
to rebuild the model in parametric CAD:

- **3D Stress-Relief Edge Filleting** (``fillet_radius_mm``): exact 3D Euclidean morphological
  opening (``scipy.ndimage.distance_transform_edt`` with true per-axis ``(dx, dy, dz)`` spacing)
  that rounds sharp 90° exterior edges and corners to radius ``R`` while preserving flat faces
  and overall bounding dimensions.
- **45° Elephant's-Foot Bottom Chamfer** (``elephant_foot_chamfer_mm``): bevels the build-plate
  contact perimeter inward at 45° over the bottom ``C`` mm so first-layer squish never ruins
  mating dimensions, gears, or snap-fit joints.
- **XY Horizontal Contour / Tolerance Compensation** (``xy_offset_mm``): expands (``> 0``) or
  shrinks (``< 0``) every horizontal XY cross-section uniformly without altering Z height,
  making press-fit / sliding-fit tolerances effortless on any STL.
- Extracts a guaranteed-watertight closed volume via conforming 5-tetrahedra Marching Tetrahedra
  (``is_watertight=True``, ``is_volume=True``, seated at ``Z = 0.00 mm``).
"""

from __future__ import annotations

from typing import Any, Dict, Tuple

import numpy as np
import trimesh
from scipy import ndimage

from .mesh_boolean_and_diff import _marching_tetrahedra, _mesh_to_sdf_grid


def _slice_2d_sdf(inside_2d: np.ndarray, dx: float, dy: float) -> np.ndarray:
    """Zero-bias 2D Euclidean signed distance field (negative inside, positive outside)."""
    if not np.any(inside_2d):
        return np.full(inside_2d.shape, 1e3, dtype=np.float64)
    if np.all(inside_2d):
        return np.full(inside_2d.shape, -1e3, dtype=np.float64)
    d_out = ndimage.distance_transform_edt(~inside_2d, sampling=(dx, dy))
    d_in = ndimage.distance_transform_edt(inside_2d, sampling=(dx, dy))
    half = 0.5 * min(dx, dy)
    return np.where(inside_2d, -(d_in - half), d_out - half)


def apply_print_tolerance_prep(
    mesh: trimesh.Trimesh,
    fillet_radius_mm: float = 1.5,
    elephant_foot_chamfer_mm: float = 0.8,
    xy_offset_mm: float = 0.0,
    resolution: int = 56,
) -> Tuple[trimesh.Trimesh, Dict[str, Any]]:
    """Apply SDF edge filleting, 45° elephant's-foot bottom chamfer, and XY contour offset."""
    if mesh is None or len(mesh.vertices) == 0 or len(mesh.faces) == 0:
        raise ValueError("Input mesh is empty.")

    fillet_r = float(fillet_radius_mm)
    if not (0.0 <= fillet_r <= 8.0):
        raise ValueError("fillet_radius_mm must be between 0.0 and 8.0 mm.")

    chamfer = float(elephant_foot_chamfer_mm)
    if not (0.0 <= chamfer <= 4.0):
        raise ValueError("elephant_foot_chamfer_mm must be between 0.0 and 4.0 mm.")

    xy_off = float(xy_offset_mm)
    if not (-1.5 <= xy_off <= 1.5):
        raise ValueError("xy_offset_mm must be between -1.5 and +1.5 mm.")

    if fillet_r == 0.0 and chamfer == 0.0 and xy_off == 0.0:
        raise ValueError("Specify at least one non-zero fillet, chamfer, or XY offset parameter.")

    res = int(max(36, min(68, resolution)))

    bmin = mesh.bounds[0].astype(np.float64)
    bmax = mesh.bounds[1].astype(np.float64)
    extents = bmax - bmin
    if float(np.max(extents)) <= 0.0:
        raise ValueError("Input mesh has degenerate zero extent.")
    if fillet_r > 0.0 and float(np.min(extents)) <= 2.2 * fillet_r:
        raise ValueError(
            f"Part minimum dimension ({float(np.min(extents)):.1f} mm) is too thin for a {fillet_r:.1f} mm fillet radius."
        )

    span = float(np.max(extents))
    pitch = span / float(res)
    pad = max(2.5 * pitch, abs(xy_off) + 2.0 * pitch)
    gmin = bmin - pad
    gmax = bmax + pad

    xs = np.linspace(gmin[0], gmax[0], res + 1)
    ys = np.linspace(gmin[1], gmax[1], res + 1)
    zs = np.linspace(gmin[2], gmax[2], res + 1)
    dx = float(xs[1] - xs[0])
    dy = float(ys[1] - ys[0])
    dz = float(zs[1] - zs[0])

    sdf = _mesh_to_sdf_grid(mesh, xs, ys, zs, pitch)

    # Measure first-layer build-plate contact footprint right above z_min
    z_min = float(bmin[2])
    k_bot = int(np.argmin(np.abs(zs - (z_min + 0.5 * dz))))
    footprint_before_mm2 = float(np.count_nonzero(sdf[:, :, k_bot] <= 0.0)) * dx * dy

    # Step 1: Global XY horizontal contour offset (preserves Z height)
    if abs(xy_off) > 1e-6:
        new_sdf = sdf.copy()
        for k in range(len(zs)):
            inside_2d = sdf[:, :, k] <= 0.0
            if not np.any(inside_2d):
                continue
            sdf_2d = _slice_2d_sdf(inside_2d, dx, dy) - xy_off
            if xy_off > 0.0:
                new_sdf[:, :, k] = np.minimum(sdf[:, :, k], sdf_2d)
            else:
                new_sdf[:, :, k] = np.maximum(sdf[:, :, k], sdf_2d)
        sdf = new_sdf

    # Step 2: Exact 3D Euclidean morphological opening (convex edge rounding / filleting)
    if fillet_r > 0.0:
        core = sdf <= -fillet_r
        if not np.any(core):
            raise ValueError(f"Part has no core left after eroding by fillet radius {fillet_r:.2f} mm.")
        dist_out = ndimage.distance_transform_edt(~core, sampling=(dx, dy, dz))
        dist_in = ndimage.distance_transform_edt(core, sampling=(dx, dy, dz))
        half3 = 0.5 * min(dx, dy, dz)
        sdf_core = np.where(core, -(dist_in - half3), dist_out - half3)
        # Morphological opening is strictly a subset of the input solid: clip flat faces to original SDF
        sdf = np.maximum(sdf, sdf_core - fillet_r)

    # Step 3: 45° Elephant's-Foot Bottom Bevel / Chamfer on build-plate contact layers
    if chamfer > 0.0:
        for k in range(len(zs)):
            h = float(zs[k] - z_min)
            if h < -0.5 * dz or h >= chamfer:
                continue
            inside_2d = sdf[:, :, k] <= 0.0
            if not np.any(inside_2d):
                continue
            inset = max(0.0, chamfer - max(0.0, h))
            sdf_2d = _slice_2d_sdf(inside_2d, dx, dy)
            sdf[:, :, k] = np.maximum(sdf[:, :, k], sdf_2d + inset)

    # Enforce closed positive outer boundary
    sdf[0, :, :] = np.maximum(sdf[0, :, :], pitch)
    sdf[-1, :, :] = np.maximum(sdf[-1, :, :], pitch)
    sdf[:, 0, :] = np.maximum(sdf[:, 0, :], pitch)
    sdf[:, -1, :] = np.maximum(sdf[:, -1, :], pitch)
    sdf[:, :, 0] = np.maximum(sdf[:, :, 0], pitch)
    sdf[:, :, -1] = np.maximum(sdf[:, :, -1], pitch)

    footprint_after_mm2 = float(np.count_nonzero(sdf[:, :, k_bot] <= 0.0)) * dx * dy
    footprint_red_pct = (
        ((footprint_before_mm2 - footprint_after_mm2) / footprint_before_mm2) * 100.0
        if footprint_before_mm2 > 0.0
        else 0.0
    )

    result_mesh = _marching_tetrahedra(sdf, xs, ys, zs)
    if len(result_mesh.faces) == 0:
        raise ValueError("Tolerance-prep mesh extraction produced an empty mesh.")
    result_mesh.apply_translation([0.0, 0.0, -float(result_mesh.bounds[0][2])])

    orig_vol = float(abs(mesh.volume)) if mesh.is_watertight else 0.0
    proc_vol = float(abs(result_mesh.volume)) if result_mesh.is_watertight else 0.0
    vol_delta_pct = ((proc_vol - orig_vol) / orig_vol * 100.0) if orig_vol > 0.0 else 0.0

    summary: Dict[str, Any] = {
        "fillet_radius_mm": round(fillet_r, 2),
        "elephant_foot_chamfer_mm": round(chamfer, 2),
        "xy_offset_mm": round(xy_off, 2),
        "original_volume_mm3": round(orig_vol, 2),
        "processed_volume_mm3": round(proc_vol, 2),
        "volume_delta_pct": round(vol_delta_pct, 2),
        "bottom_footprint_before_mm2": round(footprint_before_mm2, 2),
        "bottom_footprint_after_mm2": round(footprint_after_mm2, 2),
        "footprint_reduction_pct": round(footprint_red_pct, 2),
        "faces": int(len(result_mesh.faces)),
        "vertices": int(len(result_mesh.vertices)),
        "is_watertight": bool(result_mesh.is_watertight),
        "is_volume": bool(result_mesh.is_volume),
        "extents_mm": [round(float(x), 3) for x in result_mesh.extents],
    }
    return result_mesh, summary
