"""Guaranteed-watertight 3D Mounting Flange, Wall-Mount Bracket & Conformal Cradle Jig Generator (SDF).

Takes any arbitrary STL mesh and synthesizes a printable, watertight mechanical
mounting interface via analytical signed distance fields + Marching Tetrahedra:

1. ``bottom_flange``: Fuses a rounded bottom mounting plate around the part's
   footprint with accessible corner/side through-bolt holes, 90° countersinks,
   and optional 45° structural reinforcement gussets.
2. ``wall_bracket``: Fuses a vertical rear wall-mount backplate behind ``-Y``
   with left/right screw ears, countersunk horizontal mounting holes, and
   load-bearing 45° cantilever gussets.
3. ``cradle_stand``: Generates a standalone flat-bottomed conformal holding
   jig / display cradle with clearance-offset negative pocket, automatic
   vertical drop-in undercut relief (so curved parts never lock inside), and
   corner base bolt holes.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

import numpy as np
import trimesh

from .mesh_boolean_and_diff import _marching_tetrahedra, _mesh_to_sdf_grid

# ISO metric clearance hole radius, 90° flat-head countersink outer radius & depth (mm)
_BOLT_SPECS: Dict[str, Tuple[float, float, float]] = {
    "M3": (1.70, 3.10, 1.65),
    "M4": (2.25, 4.10, 2.20),
    "M5": (2.75, 5.10, 2.70),
    "M6": (3.30, 6.10, 3.20),
}

_VALID_MOUNT_TYPES = ("bottom_flange", "wall_bracket", "cradle_stand")


def _smin(a: np.ndarray, b: np.ndarray, k: float) -> np.ndarray:
    """Polynomial smooth minimum (filleted SDF union)."""
    if k <= 1e-6:
        return np.minimum(a, b)
    h = np.maximum(k - np.abs(a - b), 0.0) / k
    return np.minimum(a, b) - 0.25 * h * h * k


def _sd_rounded_box_2d(
    u: np.ndarray,
    v: np.ndarray,
    u_min: float,
    u_max: float,
    v_min: float,
    v_max: float,
    radius: float,
) -> np.ndarray:
    """Exact 2D signed distance to an axis-aligned rounded rectangle."""
    cu = 0.5 * (u_min + u_max)
    cv = 0.5 * (v_min + v_max)
    hu = max(0.5 * (u_max - u_min) - radius, 0.0)
    hv = max(0.5 * (v_max - v_min) - radius, 0.0)
    qu = np.abs(u - cu) - hu
    qv = np.abs(v - cv) - hv
    outside = np.sqrt(np.maximum(qu, 0.0) ** 2 + np.maximum(qv, 0.0) ** 2)
    inside = np.minimum(np.maximum(qu, qv), 0.0)
    return outside + inside - radius


def _sd_extruded_rounded_box(
    X: np.ndarray,
    Y: np.ndarray,
    Z: np.ndarray,
    x_min: float,
    x_max: float,
    y_min: float,
    y_max: float,
    z_min: float,
    z_max: float,
    corner_r: float,
    axis: str = "z",
) -> np.ndarray:
    """Exact 3D SDF of a rounded rectangle extruded along axis 'z' or 'y'."""
    if axis == "z":
        d2 = _sd_rounded_box_2d(X, Y, x_min, x_max, y_min, y_max, corner_r)
        dz = np.maximum(z_min - Z, Z - z_max)
        return np.maximum(d2, dz)
    # axis == "y" (wall backplate rounded in X-Z, extruded along Y)
    d2 = _sd_rounded_box_2d(X, Z, x_min, x_max, z_min, z_max, corner_r)
    dy = np.maximum(y_min - Y, Y - y_max)
    return np.maximum(d2, dy)


def _sd_countersunk_hole_z(
    X: np.ndarray,
    Y: np.ndarray,
    Z: np.ndarray,
    cx: float,
    cy: float,
    z_top: float,
    hole_r: float,
    csink_r: float,
    csink_h: float,
) -> np.ndarray:
    """SDF of a vertical through-bolt hole with a 90° countersink opening at z_top."""
    r = np.sqrt((X - cx) ** 2 + (Y - cy) ** 2)
    shaft = r - hole_r
    # Conical countersink widening from hole_r at (z_top - csink_h) to csink_r at z_top
    t = np.clip((Z - (z_top - csink_h)) / max(csink_h, 1e-6), 0.0, 1.0)
    cone_r = hole_r + (csink_r - hole_r) * t
    csink = np.maximum(r - cone_r, (z_top - csink_h) - Z)
    return np.minimum(shaft, csink)


def _sd_countersunk_hole_y(
    X: np.ndarray,
    Y: np.ndarray,
    Z: np.ndarray,
    cx: float,
    cz: float,
    y_front: float,
    hole_r: float,
    csink_r: float,
    csink_h: float,
) -> np.ndarray:
    """SDF of a horizontal Y-axis bolt hole with a 90° countersink opening at y_front."""
    r = np.sqrt((X - cx) ** 2 + (Z - cz) ** 2)
    shaft = r - hole_r
    t = np.clip((Y - (y_front - csink_h)) / max(csink_h, 1e-6), 0.0, 1.0)
    cone_r = hole_r + (csink_r - hole_r) * t
    csink = np.maximum(r - cone_r, (y_front - csink_h) - Y)
    return np.minimum(shaft, csink)


def generate_mounting_bracket_sdf(
    mesh: trimesh.Trimesh,
    mount_type: str = "bottom_flange",
    flange_thickness_mm: float = 4.0,
    flange_margin_mm: float = 10.0,
    bolt_size: str = "M4",
    bolt_count: int = 4,
    add_gussets: bool = True,
    clearance_mm: float = 0.35,
    resolution: int = 56,
) -> Tuple[trimesh.Trimesh, Dict[str, Any]]:
    """Generate a watertight 3D mounting flange, wall bracket, or conformal holding cradle.

    Args:
        mesh: Input 3D mesh in millimeters.
        mount_type: One of ``"bottom_flange"``, ``"wall_bracket"``, ``"cradle_stand"``.
        flange_thickness_mm: Thickness of the mounting flange / backplate / cradle floor (2.0–15.0 mm).
        flange_margin_mm: Outward flange margin around the part footprint (5.0–25.0 mm).
        bolt_size: ISO metric bolt clearance size (``"M3"``, ``"M4"``, ``"M5"``, ``"M6"``).
        bolt_count: Number of mounting bolt holes (``2`` or ``4``).
        add_gussets: Whether to add 45° structural reinforcement gussets (for flange & wall modes).
        clearance_mm: Radial/vertical fit clearance for ``cradle_stand`` mode (0.1–1.5 mm).
        resolution: Voxel grid resolution along the longest axis (36–72).

    Returns:
        ``(result_mesh, summary_dict)`` where ``result_mesh`` is watertight and seated at Z = 0.00 mm.
    """
    if mesh is None or len(mesh.vertices) == 0 or len(mesh.faces) == 0:
        raise ValueError("Input mesh is empty.")

    mtype = str(mount_type).strip().lower()
    if mtype not in _VALID_MOUNT_TYPES:
        raise ValueError(f"mount_type must be one of {_VALID_MOUNT_TYPES}, got {mount_type!r}.")

    thick = float(flange_thickness_mm)
    if not (2.0 <= thick <= 15.0):
        raise ValueError("flange_thickness_mm must be between 2.0 and 15.0 mm.")

    margin = float(flange_margin_mm)
    if not (5.0 <= margin <= 25.0):
        raise ValueError("flange_margin_mm must be between 5.0 and 25.0 mm.")

    bsize = str(bolt_size).strip().upper()
    if bsize not in _BOLT_SPECS:
        raise ValueError(f"bolt_size must be one of {tuple(_BOLT_SPECS.keys())}, got {bolt_size!r}.")
    hole_r, csink_r, csink_h = _BOLT_SPECS[bsize]

    bcount = int(bolt_count)
    if bcount not in (2, 4):
        raise ValueError("bolt_count must be 2 or 4.")

    clear = float(clearance_mm)
    if not (0.1 <= clear <= 1.5):
        raise ValueError("clearance_mm must be between 0.1 and 1.5 mm.")

    if margin < hole_r * 2.1:
        raise ValueError(
            f"flange_margin_mm ({margin:.1f} mm) is too small for {bsize} bolt clearance "
            f"(minimum {hole_r * 2.1:.1f} mm)."
        )

    res = int(max(36, min(72, int(resolution))))

    # Work on a Z=0-seated copy of the input mesh
    work_mesh = mesh.copy()
    work_mesh.apply_translation([0.0, 0.0, -float(work_mesh.bounds[0][2])])
    bmin = work_mesh.bounds[0].astype(np.float64)
    bmax = work_mesh.bounds[1].astype(np.float64)
    ext = bmax - bmin
    if float(np.max(ext)) <= 1e-3:
        raise ValueError("Input mesh has degenerate bounding box.")

    x_min, y_min, z_min = float(bmin[0]), float(bmin[1]), float(bmin[2])
    x_max, y_max, z_max = float(bmax[0]), float(bmax[1]), float(bmax[2])
    cx = 0.5 * (x_min + x_max)
    cy = 0.5 * (y_min + y_max)
    cz = 0.5 * (z_min + z_max)

    # Compute overall domain bounds for the selected mount type
    if mtype == "bottom_flange":
        dom_min = np.array([x_min - margin, y_min - margin, z_min], dtype=np.float64)
        dom_max = np.array([x_max + margin, y_max + margin, max(z_max, z_min + thick)], dtype=np.float64)
    elif mtype == "wall_bracket":
        dom_min = np.array([x_min - margin, y_min - thick, z_min], dtype=np.float64)
        dom_max = np.array([x_max + margin, y_max, z_max + 0.4 * margin], dtype=np.float64)
    else:  # cradle_stand
        cradle_h = min(float(ext[2]) * 0.45, max(6.0, thick * 2.0))
        dom_min = np.array([x_min - margin, y_min - margin, z_min - thick], dtype=np.float64)
        dom_max = np.array([x_max + margin, y_max + margin, z_min + cradle_h], dtype=np.float64)

    dom_span = float(np.max(dom_max - dom_min))
    pitch = dom_span / float(res)
    pad = 2.5 * pitch
    gmin = dom_min - pad
    gmax = dom_max + pad

    xs = np.linspace(gmin[0], gmax[0], res + 1)
    ys = np.linspace(gmin[1], gmax[1], res + 1)
    zs = np.linspace(gmin[2], gmax[2], res + 1)
    X, Y, Z = np.meshgrid(xs, ys, zs, indexing="ij")

    part_sdf = _mesh_to_sdf_grid(work_mesh, xs, ys, zs, pitch)

    corner_r = min(margin * 0.45, 5.0)
    bolt_centers: List[List[float]] = []
    gusset_count = 0

    if mtype == "bottom_flange":
        flange_sdf = _sd_extruded_rounded_box(
            X, Y, Z,
            x_min - margin, x_max + margin,
            y_min - margin, y_max + margin,
            z_min, z_min + thick,
            corner_r=corner_r,
            axis="z",
        )
        combined = _smin(part_sdf, flange_sdf, k=min(1.2, thick * 0.35))

        if add_gussets:
            gusset_h = min(margin * 0.85, float(ext[2]) * 0.45)
            gusset_w = max(2.4, min(4.0, float(min(ext[0], ext[1])) * 0.18))
            if gusset_h > 1.5:
                # 4 triangular 45° ribs along ±X and ±Y centerlines
                z_base = z_min + thick * 0.5
                z_top_g = z_min + thick + gusset_h
                # -X rib (extends from x_min - gusset_h into x_min + 1.5)
                dx_neg = (x_min - X) + (Z - (z_min + thick)) - gusset_h
                g_nx = np.maximum.reduce([
                    (x_min - gusset_h) - X,
                    X - (x_min + 1.5),
                    np.abs(Y - cy) - 0.5 * gusset_w,
                    z_base - Z,
                    Z - z_top_g,
                    dx_neg / np.sqrt(2.0),
                ])
                # +X rib
                dx_pos = (X - x_max) + (Z - (z_min + thick)) - gusset_h
                g_px = np.maximum.reduce([
                    (x_max - 1.5) - X,
                    X - (x_max + gusset_h),
                    np.abs(Y - cy) - 0.5 * gusset_w,
                    z_base - Z,
                    Z - z_top_g,
                    dx_pos / np.sqrt(2.0),
                ])
                # -Y rib
                dy_neg = (y_min - Y) + (Z - (z_min + thick)) - gusset_h
                g_ny = np.maximum.reduce([
                    np.abs(X - cx) - 0.5 * gusset_w,
                    (y_min - gusset_h) - Y,
                    Y - (y_min + 1.5),
                    z_base - Z,
                    Z - z_top_g,
                    dy_neg / np.sqrt(2.0),
                ])
                # +Y rib
                dy_pos = (Y - y_max) + (Z - (z_min + thick)) - gusset_h
                g_py = np.maximum.reduce([
                    np.abs(X - cx) - 0.5 * gusset_w,
                    (y_max - 1.5) - Y,
                    Y - (y_max + gusset_h),
                    z_base - Z,
                    Z - z_top_g,
                    dy_pos / np.sqrt(2.0),
                ])
                gussets_sdf = np.minimum(np.minimum(g_nx, g_px), np.minimum(g_ny, g_py))
                combined = _smin(combined, gussets_sdf, k=0.6)
                gusset_count = 4

        # Bolt holes placed in outer margin outside the part footprint
        hx_lo = x_min - 0.5 * margin
        hx_hi = x_max + 0.5 * margin
        hy_lo = y_min - 0.5 * margin
        hy_hi = y_max + 0.5 * margin
        if bcount == 4:
            pts = [(hx_lo, hy_lo), (hx_hi, hy_lo), (hx_lo, hy_hi), (hx_hi, hy_hi)]
        else:
            pts = [(hx_lo, cy), (hx_hi, cy)]

        holes_sdf = np.full_like(combined, 1e6)
        for bx, by in pts:
            bolt_centers.append([round(bx, 2), round(by, 2), round(z_min + thick, 2)])
            h_sdf = _sd_countersunk_hole_z(
                X, Y, Z, bx, by, z_min + thick, hole_r, csink_r, min(csink_h, thick * 0.65)
            )
            holes_sdf = np.minimum(holes_sdf, h_sdf)
        final_sdf = np.maximum(combined, -holes_sdf)

    elif mtype == "wall_bracket":
        overlap = min(2.0, float(ext[1]) * 0.15)
        plate_z_top = z_max + 0.4 * margin
        backplate_sdf = _sd_extruded_rounded_box(
            X, Y, Z,
            x_min - margin, x_max + margin,
            y_min - thick, y_min + overlap,
            z_min, plate_z_top,
            corner_r=corner_r,
            axis="y",
        )
        combined = _smin(part_sdf, backplate_sdf, k=min(1.2, thick * 0.35))

        if add_gussets:
            # 2 side cantilever support gussets flanking ±X walls, bridging Y backplate forward
            gusset_d = min(float(ext[1]) * 0.65, max(6.0, margin * 0.9))
            gusset_h = min(float(ext[2]) * 0.65, max(6.0, margin * 0.9))
            gusset_w = max(2.4, min(3.5, margin * 0.3))
            diag = (Y - y_min) / max(gusset_d, 1e-6) + (Z - z_min) / max(gusset_h, 1e-6) - 1.0
            diag_mm = diag * min(gusset_d, gusset_h) / np.sqrt(2.0)
            g_left = np.maximum.reduce([
                (x_min - gusset_w) - X,
                X - (x_min + 1.2),
                (y_min - 0.5 * thick) - Y,
                Y - (y_min + gusset_d),
                z_min - Z,
                Z - (z_min + gusset_h),
                diag_mm,
            ])
            g_right = np.maximum.reduce([
                (x_max - 1.2) - X,
                X - (x_max + gusset_w),
                (y_min - 0.5 * thick) - Y,
                Y - (y_min + gusset_d),
                z_min - Z,
                Z - (z_min + gusset_h),
                diag_mm,
            ])
            combined = _smin(combined, np.minimum(g_left, g_right), k=0.6)
            gusset_count = 2

        hx_lo = x_min - 0.5 * margin
        hx_hi = x_max + 0.5 * margin
        hz_lo = z_min + max(hole_r * 1.8, 0.22 * (plate_z_top - z_min))
        hz_hi = plate_z_top - max(hole_r * 1.8, 0.22 * (plate_z_top - z_min))
        if bcount == 4 and (hz_hi - hz_lo) > hole_r * 3.0:
            pts_xz = [(hx_lo, hz_lo), (hx_hi, hz_lo), (hx_lo, hz_hi), (hx_hi, hz_hi)]
        else:
            pts_xz = [(hx_lo, cz), (hx_hi, cz)]

        holes_sdf = np.full_like(combined, 1e6)
        for bx, bz in pts_xz:
            bolt_centers.append([round(bx, 2), round(y_min, 2), round(bz, 2)])
            h_sdf = _sd_countersunk_hole_y(
                X, Y, Z, bx, bz, y_min + overlap, hole_r, csink_r, min(csink_h, thick * 0.65)
            )
            holes_sdf = np.minimum(holes_sdf, h_sdf)
        final_sdf = np.maximum(combined, -holes_sdf)

    else:  # cradle_stand
        cradle_h = min(float(ext[2]) * 0.45, max(6.0, thick * 2.0))
        base_sdf = _sd_extruded_rounded_box(
            X, Y, Z,
            x_min - margin, x_max + margin,
            y_min - margin, y_max + margin,
            z_min - thick, z_min + cradle_h,
            corner_r=corner_r,
            axis="z",
        )
        # Vertical drop-in undercut relief: any point directly above the clearance-expanded part is carved open
        drop_in_pocket = np.minimum.accumulate(part_sdf - clear, axis=2)
        combined = np.maximum(base_sdf, -drop_in_pocket)

        hx_lo = x_min - 0.5 * margin
        hx_hi = x_max + 0.5 * margin
        hy_lo = y_min - 0.5 * margin
        hy_hi = y_max + 0.5 * margin
        if bcount == 4:
            pts = [(hx_lo, hy_lo), (hx_hi, hy_lo), (hx_lo, hy_hi), (hx_hi, hy_hi)]
        else:
            pts = [(hx_lo, cy), (hx_hi, cy)]

        holes_sdf = np.full_like(combined, 1e6)
        for bx, by in pts:
            bolt_centers.append([round(bx, 2), round(by, 2), round(z_min + cradle_h, 2)])
            h_sdf = _sd_countersunk_hole_z(
                X, Y, Z, bx, by, z_min + cradle_h, hole_r, csink_r, min(csink_h, thick * 0.65)
            )
            holes_sdf = np.minimum(holes_sdf, h_sdf)
        final_sdf = np.maximum(combined, -holes_sdf)

    result_mesh = _marching_tetrahedra(final_sdf, xs, ys, zs)
    if len(result_mesh.faces) == 0:
        raise ValueError("Mounting bracket extraction produced an empty mesh.")

    # Seat output cleanly on Z = 0.00 mm build plate
    z_shift = -float(result_mesh.bounds[0][2])
    result_mesh.apply_translation([0.0, 0.0, z_shift])
    shifted_bolts = [[c[0], c[1], round(c[2] + z_shift, 2)] for c in bolt_centers]

    orig_vol = float(abs(work_mesh.volume)) if work_mesh.is_watertight else 0.0
    out_vol = float(abs(result_mesh.volume)) if result_mesh.is_watertight else 0.0
    added_vol = out_vol if mtype == "cradle_stand" else max(0.0, out_vol - orig_vol)
    # PLA ~1.24 g/cm³, PETG ~1.27 g/cm³
    pla_g = (out_vol / 1000.0) * 1.24
    petg_g = (out_vol / 1000.0) * 1.27

    summary: Dict[str, Any] = {
        "mount_type": mtype,
        "bolt_size": bsize,
        "bolt_hole_diameter_mm": round(hole_r * 2.0, 2),
        "bolt_count": len(shifted_bolts),
        "bolt_centers_mm": shifted_bolts,
        "flange_thickness_mm": round(thick, 2),
        "flange_margin_mm": round(margin, 2),
        "gusset_count": gusset_count,
        "clearance_mm": round(clear, 2) if mtype == "cradle_stand" else 0.0,
        "original_volume_mm3": round(orig_vol, 2),
        "output_volume_mm3": round(out_vol, 2),
        "added_material_mm3": round(added_vol, 2),
        "estimated_pla_g": round(pla_g, 2),
        "estimated_petg_g": round(petg_g, 2),
        "faces": int(len(result_mesh.faces)),
        "vertices": int(len(result_mesh.vertices)),
        "is_watertight": bool(result_mesh.is_watertight),
        "is_volume": bool(result_mesh.is_volume),
        "extents_mm": [round(float(v), 2) for v in result_mesh.extents],
    }
    return result_mesh, summary
