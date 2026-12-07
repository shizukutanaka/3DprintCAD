"""Watertight 3D Planar Split with Integrated Alignment Dowel Pins & Clearance Sockets.

Splits any 3D mesh along X, Y, or Z into two guaranteed-watertight printable
halves (Part A with protruding chamfered alignment dowel pins, Part B with
matching tolerance-compensated sockets) using narrow-band signed distance fields
and conforming 5-tetrahedra Marching Tetrahedra.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Tuple

import numpy as np
import trimesh

from .mesh_boolean_and_diff import _marching_tetrahedra, _mesh_to_sdf_grid

_AXIS_MAP = {"x": 0, "y": 1, "z": 2}


def _choose_pin_centers(
    mesh: trimesh.Trimesh,
    axis_idx: int,
    cut_coord: float,
    pin_count: int,
    pin_radius: float,
) -> List[Tuple[float, float]]:
    """Find up to `pin_count` interior 2D centers on the cut plane safely inset from walls."""
    u_idx, v_idx = [i for i in range(3) if i != axis_idx]
    bounds = np.asarray(mesh.bounds, dtype=np.float64)
    u_min, u_max = float(bounds[0][u_idx]), float(bounds[1][u_idx])
    v_min, v_max = float(bounds[0][v_idx]), float(bounds[1][v_idx])
    u_mid = 0.5 * (u_min + u_max)
    v_mid = 0.5 * (v_min + v_max)

    # Sample actual 2D cross-section polygon if available
    normal = np.zeros(3, dtype=np.float64)
    normal[axis_idx] = 1.0
    origin = np.zeros(3, dtype=np.float64)
    origin[axis_idx] = cut_coord

    poly = None
    try:
        sec = mesh.section(plane_origin=origin, plane_normal=normal)
        if sec is not None:
            # Project 3D section vertices directly onto (u_idx, v_idx)
            pts_3d = np.asarray(sec.vertices, dtype=np.float64)
            if len(pts_3d) >= 3:
                u_min, u_max = float(np.min(pts_3d[:, u_idx])), float(np.max(pts_3d[:, u_idx]))
                v_min, v_max = float(np.min(pts_3d[:, v_idx])), float(np.max(pts_3d[:, v_idx]))
                u_mid = 0.5 * (u_min + u_max)
                v_mid = 0.5 * (v_min + v_max)
            # Also try shapely polygon for exact containment check
            planar, to_3d = sec.to_planar()
            if hasattr(planar, "polygons_full") and len(planar.polygons_full) > 0:
                best_poly = max(planar.polygons_full, key=lambda p: p.area)
                # Map polygon vertices back to (u, v) via to_3d
                from shapely.geometry import Polygon

                ext_2d = np.asarray(best_poly.exterior.coords, dtype=np.float64)
                ext_3d = trimesh.transformations.transform_points(
                    np.column_stack([ext_2d, np.zeros(len(ext_2d))]), to_3d
                )
                poly = Polygon(ext_3d[:, [u_idx, v_idx]])
                if not poly.is_valid:
                    poly = poly.buffer(0)
    except Exception:
        poly = None

    margin = pin_radius + max(1.0, pin_radius * 0.35)
    safe_poly = poly.buffer(-margin) if poly is not None else None
    if safe_poly is not None and safe_poly.is_empty:
        safe_poly = poly.buffer(-pin_radius * 0.5) if poly is not None else None

    def _is_valid_center(u: float, v: float) -> bool:
        if safe_poly is not None and not safe_poly.is_empty:
            from shapely.geometry import Point

            return bool(safe_poly.contains(Point(u, v)))
        return (u_min + margin * 0.6 <= u <= u_max - margin * 0.6) and (
            v_min + margin * 0.6 <= v <= v_max - margin * 0.6
        )

    du = u_max - u_min
    dv = v_max - v_min
    candidates: List[Tuple[float, float]] = []

    if pin_count == 1:
        candidates = [(u_mid, v_mid)]
    elif pin_count == 2:
        if du >= dv:
            off = min(du * 0.24, max(du * 0.5 - margin, 0.0))
            candidates = [(u_mid - off, v_mid), (u_mid + off, v_mid)]
        else:
            off = min(dv * 0.24, max(dv * 0.5 - margin, 0.0))
            candidates = [(u_mid, v_mid - off), (u_mid, v_mid + off)]
    else:
        off_u = min(du * 0.24, max(du * 0.5 - margin, 0.0))
        off_v = min(dv * 0.24, max(dv * 0.5 - margin, 0.0))
        candidates = [
            (u_mid - off_u, v_mid - off_v),
            (u_mid + off_u, v_mid - off_v),
            (u_mid + off_u, v_mid + off_v),
            (u_mid - off_u, v_mid + off_v),
        ]

    # Filter to valid interior centers and ensure minimum separation between pins
    valid: List[Tuple[float, float]] = []
    min_sep = pin_radius * 2.5
    for c in candidates:
        if _is_valid_center(c[0], c[1]) and all(
            math.hypot(c[0] - prev[0], c[1] - prev[1]) >= min_sep for prev in valid
        ):
            valid.append(c)

    if not valid:
        if safe_poly is not None and not safe_poly.is_empty:
            rp = safe_poly.representative_point()
            valid = [(float(rp.x), float(rp.y))]
        else:
            valid = [(u_mid, v_mid)]

    return valid


def _cylinder_sdf_along_axis(
    U: np.ndarray,
    V: np.ndarray,
    W: np.ndarray,
    u_c: float,
    v_c: float,
    w_start: float,
    w_end: float,
    radius: float,
    tip_chamfer: float = 0.0,
) -> np.ndarray:
    """Analytic SDF (<0 inside) for a cylinder along W in [w_start, w_end] with optional tip chamfer at w_end."""
    r = np.sqrt((U - u_c) ** 2 + (V - v_c) ** 2)
    if tip_chamfer > 0.0:
        # 45-degree lead-in chamfer near w_end
        tip_over = np.maximum(0.0, W - (w_end - tip_chamfer))
        eff_r = np.maximum(radius * 0.45, radius - tip_chamfer * 0.0 - tip_over * 0.7)
        d_rad = r - eff_r
    else:
        d_rad = r - radius

    w_mid = 0.5 * (w_start + w_end)
    w_half = 0.5 * (w_end - w_start)
    d_ax = np.abs(W - w_mid) - w_half

    outside = np.sqrt(np.maximum(d_rad, 0.0) ** 2 + np.maximum(d_ax, 0.0) ** 2)
    inside = np.minimum(np.maximum(d_rad, d_ax), 0.0)
    return outside + inside


def split_mesh_with_dowel_connectors(
    mesh: trimesh.Trimesh,
    axis: str = "z",
    ratio: float = 0.5,
    pin_count: int = 2,
    pin_diameter_mm: float = 4.0,
    pin_length_mm: float = 5.0,
    clearance_mm: float = 0.25,
    resolution: int = 44,
) -> Tuple[trimesh.Trimesh, trimesh.Trimesh, Dict[str, Any]]:
    """Split a 3D mesh into two watertight halves with chamfered alignment dowel pins & clearance sockets.

    Part A (`coord <= cut_coord`) gets protruding chamfered dowel pins.
    Part B (`coord >= cut_coord`) gets matching oversized sockets (`diameter + 2*clearance`, `depth + clearance`).
    Both returned halves are guaranteed watertight and seated at Z >= 0.
    """
    ax = axis.strip().lower()
    if ax not in _AXIS_MAP:
        raise ValueError(f"Unsupported axis '{axis}'. Use 'x', 'y', or 'z'.")
    if mesh is None or len(mesh.vertices) == 0 or len(mesh.faces) == 0:
        raise ValueError("Input mesh is empty.")

    axis_idx = _AXIS_MAP[ax]
    u_idx, v_idx = [i for i in range(3) if i != axis_idx]

    ratio_clamped = max(0.15, min(0.85, float(ratio)))
    pins_req = 1 if pin_count <= 1 else (2 if pin_count <= 2 else 4)
    clearance = max(0.05, min(0.80, float(clearance_mm)))
    res = max(32, min(64, int(resolution)))

    bounds = np.asarray(mesh.bounds, dtype=np.float64)
    extents = bounds[1] - bounds[0]
    max_dim = float(np.max(extents))
    if max_dim <= 1e-6:
        raise ValueError("Input mesh has degenerate zero extent.")

    cut_coord = float(bounds[0][axis_idx] + extents[axis_idx] * ratio_clamped)

    # Clamp pin geometry safely to available half-thickness so pins never poke through the far wall
    part_b_thickness = float(bounds[1][axis_idx] - cut_coord)
    part_a_thickness = float(cut_coord - bounds[0][axis_idx])
    max_safe_len = max(1.5, part_b_thickness - 1.5 - clearance)
    pin_len = max(1.5, min(float(pin_length_mm), max_safe_len, 25.0))

    min_cross_dim = float(min(extents[u_idx], extents[v_idx]))
    max_safe_diam = max(2.0, min_cross_dim * 0.40)
    pin_diam = max(2.0, min(float(pin_diameter_mm), max_safe_diam, 20.0))
    pin_radius = 0.5 * pin_diam
    socket_radius = pin_radius + clearance
    socket_depth = pin_len + clearance

    pin_centers = _choose_pin_centers(mesh, axis_idx, cut_coord, pins_req, pin_radius)

    pitch = max_dim / float(res - 4)
    pad = pitch * 2.5
    bmin = bounds[0] - pad
    bmax = bounds[1] + pad

    nx = max(16, int(math.ceil((bmax[0] - bmin[0]) / pitch)) + 1)
    ny = max(16, int(math.ceil((bmax[1] - bmin[1]) / pitch)) + 1)
    nz = max(16, int(math.ceil((bmax[2] - bmin[2]) / pitch)) + 1)

    xs = np.linspace(bmin[0], bmax[0], nx)
    ys = np.linspace(bmin[1], bmax[1], ny)
    zs = np.linspace(bmin[2], bmax[2], nz)
    grids = np.meshgrid(xs, ys, zs, indexing="ij")
    U, V, W = grids[u_idx], grids[v_idx], grids[axis_idx]

    sdf_mesh = _mesh_to_sdf_grid(mesh, xs, ys, zs, pitch)

    # Half-space SDFs
    sdf_plain_a = np.maximum(sdf_mesh, W - cut_coord)
    sdf_plain_b = np.maximum(sdf_mesh, cut_coord - W)

    # Pin & Socket SDFs
    embed = min(max(pitch * 1.5, 1.0), max(part_a_thickness * 0.5, 0.5))
    chamfer = min(0.8, pin_len * 0.25)

    sdf_pins = np.full_like(sdf_mesh, 1e6)
    sdf_sockets = np.full_like(sdf_mesh, 1e6)
    for uc, vc in pin_centers:
        pin_i = _cylinder_sdf_along_axis(
            U, V, W, uc, vc,
            w_start=cut_coord - embed,
            w_end=cut_coord + pin_len,
            radius=pin_radius,
            tip_chamfer=chamfer,
        )
        sock_i = _cylinder_sdf_along_axis(
            U, V, W, uc, vc,
            w_start=cut_coord - embed,
            w_end=cut_coord + socket_depth,
            radius=socket_radius,
            tip_chamfer=0.0,
        )
        sdf_pins = np.minimum(sdf_pins, pin_i)
        sdf_sockets = np.minimum(sdf_sockets, sock_i)

    # Part A = lower half U chamfered pins; Part B = upper half \ clearance sockets
    sdf_a = np.minimum(sdf_plain_a, sdf_pins)
    sdf_b = np.maximum(sdf_plain_b, -sdf_sockets)

    # Force positive outer boundary so both extracted halves are guaranteed closed/watertight
    for field in (sdf_a, sdf_b):
        field[0, :, :] = np.maximum(field[0, :, :], pitch)
        field[-1, :, :] = np.maximum(field[-1, :, :], pitch)
        field[:, 0, :] = np.maximum(field[:, 0, :], pitch)
        field[:, -1, :] = np.maximum(field[:, -1, :], pitch)
        field[:, :, 0] = np.maximum(field[:, :, 0], pitch)
        field[:, :, -1] = np.maximum(field[:, :, -1], pitch)

    part_a = _marching_tetrahedra(sdf_a, xs, ys, zs)
    part_b = _marching_tetrahedra(sdf_b, xs, ys, zs)

    # Seat both halves on the build plate Z >= 0
    part_a.apply_translation([0.0, 0.0, -float(part_a.bounds[0][2])])
    part_b.apply_translation([0.0, 0.0, -float(part_b.bounds[0][2])])

    vol_a = abs(float(part_a.volume)) if part_a.is_volume else 0.0
    vol_b = abs(float(part_b.volume)) if part_b.is_volume else 0.0
    nominal_pin_vol = len(pin_centers) * math.pi * (pin_radius ** 2) * pin_len
    nominal_sock_vol = len(pin_centers) * math.pi * (socket_radius ** 2) * socket_depth

    summary: Dict[str, Any] = {
        "axis": ax,
        "ratio": round(ratio_clamped, 3),
        "cut_coordinate_mm": round(cut_coord, 2),
        "pin_count": len(pin_centers),
        "pin_centers_2d": [[round(c[0], 2), round(c[1], 2)] for c in pin_centers],
        "pin_diameter_mm": round(pin_diam, 2),
        "socket_diameter_mm": round(socket_radius * 2.0, 2),
        "pin_length_mm": round(pin_len, 2),
        "socket_depth_mm": round(socket_depth, 2),
        "clearance_mm": round(clearance, 2),
        "part_a_faces": int(len(part_a.faces)),
        "part_a_volume_mm3": round(vol_a, 2),
        "part_a_watertight": bool(part_a.is_watertight),
        "part_a_is_volume": bool(part_a.is_volume),
        "part_b_faces": int(len(part_b.faces)),
        "part_b_volume_mm3": round(vol_b, 2),
        "part_b_watertight": bool(part_b.is_watertight),
        "part_b_is_volume": bool(part_b.is_volume),
        "nominal_pin_volume_mm3": round(nominal_pin_vol, 2),
        "nominal_socket_volume_mm3": round(nominal_sock_vol, 2),
    }
    return part_a, part_b, summary
