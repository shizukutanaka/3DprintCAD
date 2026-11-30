"""3D Volumetric TPMS Lattice Metamaterial & Lightweighting Engine.

Generates guaranteed-watertight 3D printable Triply Periodic Minimal Surface
(TPMS) lattice structures (Gyroid, Schwarz-P, Diamond) clipped conformally to
any uploaded 3D mesh, with optional solid outer skin, using narrow-band exact
signed distance fields and conforming alternating 5-tetrahedra Marching
Tetrahedra.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Tuple

import numpy as np
import trimesh
from scipy.ndimage import distance_transform_edt

_TETS_EVEN = (
    (0, 1, 3, 5),
    (0, 3, 2, 6),
    (0, 5, 4, 6),
    (3, 5, 6, 7),
    (0, 3, 5, 6),
)

_TETS_ODD = (
    (1, 0, 2, 4),
    (1, 2, 3, 7),
    (1, 4, 5, 7),
    (2, 4, 7, 6),
    (1, 2, 4, 7),
)

_CORNER_OFFSETS = (
    (0, 0, 0),
    (1, 0, 0),
    (0, 1, 0),
    (1, 1, 0),
    (0, 0, 1),
    (1, 0, 1),
    (0, 1, 1),
    (1, 1, 1),
)

SUPPORTED_LATTICE_TYPES = ("gyroid", "schwarz_p", "diamond")


def _mesh_to_sdf_grid(
    mesh: trimesh.Trimesh,
    xs: np.ndarray,
    ys: np.ndarray,
    zs: np.ndarray,
    pitch: float,
) -> np.ndarray:
    """Compute signed distance field (<0 inside, >0 outside) on a 3D grid."""
    nx, ny, nz = len(xs), len(ys), len(zs)
    inside = np.zeros((nx, ny, nz), dtype=bool)

    z_origin = float(zs[0]) - max(pitch * 4.0, 2.0)
    gx, gy = np.meshgrid(xs, ys, indexing="ij")
    origins = np.column_stack(
        [gx.ravel(), gy.ravel(), np.full(nx * ny, z_origin, dtype=np.float64)]
    )
    directions = np.tile(np.array([0.0, 0.0, 1.0], dtype=np.float64), (nx * ny, 1))

    intersector = trimesh.ray.ray_triangle.RayMeshIntersector(mesh)
    locs, ray_idx, _ = intersector.intersects_location(
        ray_origins=origins, ray_directions=directions, multiple_hits=True
    )

    if len(ray_idx) > 0:
        order = np.argsort(ray_idx, kind="mergesort")
        ray_sorted = ray_idx[order]
        z_sorted = locs[order, 2]
        unique_rays, split_starts = np.unique(ray_sorted, return_index=True)
        z_groups = np.split(z_sorted, split_starts[1:])
        for r_i, z_hits in zip(unique_rays, z_groups):
            z_hits = np.sort(z_hits)
            if len(z_hits) > 1:
                keep = np.concatenate([[True], np.diff(z_hits) > 1e-6])
                z_hits = z_hits[keep]
            counts = np.searchsorted(z_hits, zs, side="right")
            ix = int(r_i // ny)
            iy = int(r_i % ny)
            inside[ix, iy, :] = (counts % 2) == 1

    dist_out = distance_transform_edt(~inside) * pitch
    dist_in = distance_transform_edt(inside) * pitch
    sdf = np.where(inside, -dist_in, dist_out)

    band_mask = np.abs(sdf) <= (pitch * 2.0)
    band_idx = np.argwhere(band_mask)
    if len(band_idx) > 0:
        pts = np.column_stack(
            [xs[band_idx[:, 0]], ys[band_idx[:, 1]], zs[band_idx[:, 2]]]
        )
        exact_dists = np.empty(len(pts), dtype=np.float64)
        chunk = 4096
        for s in range(0, len(pts), chunk):
            _, d, _ = trimesh.proximity.closest_point(mesh, pts[s : s + chunk])
            exact_dists[s : s + chunk] = d
        signs = np.where(inside[band_mask], -1.0, 1.0)
        sdf[band_mask] = signs * exact_dists

    return sdf


def _tpms_field_sdf_mm(
    lattice_type: str,
    X: np.ndarray,
    Y: np.ndarray,
    Z: np.ndarray,
    cell_size_mm: float,
    relative_density: float,
) -> np.ndarray:
    """Evaluate calibrated sheet-TPMS implicit field scaled to approximate mm distance.

    Negative values are solid lattice walls; positive values are open channels.
    """
    k = (2.0 * math.pi) / max(float(cell_size_mm), 2.0)
    kx = k * X
    ky = k * Y
    kz = k * Z

    if lattice_type == "gyroid":
        # Range approx [-1.5, 1.5], average |grad f| ~= 1.2 * k
        f = np.sin(kx) * np.cos(ky) + np.sin(ky) * np.cos(kz) + np.sin(kz) * np.cos(kx)
        threshold = 1.5 * relative_density
        grad_scale = 1.2 * k
    elif lattice_type == "schwarz_p":
        # Range [-3, 3], average |grad f| ~= 1.5 * k
        f = np.cos(kx) + np.cos(ky) + np.cos(kz)
        threshold = 2.6 * relative_density
        grad_scale = 1.5 * k
    elif lattice_type == "diamond":
        # Range approx [-1.41, 1.41], average |grad f| ~= 1.4 * k
        sx, cx = np.sin(kx), np.cos(kx)
        sy, cy = np.sin(ky), np.cos(ky)
        sz, cz = np.sin(kz), np.cos(kz)
        f = sx * sy * sz + sx * cy * cz + cx * sy * cz + cx * cy * sz
        threshold = 1.25 * relative_density
        grad_scale = 1.4 * k
    else:
        raise ValueError(f"Unsupported lattice_type: {lattice_type}")

    # Sheet TPMS: |f| <= threshold is solid (< 0), |f| > threshold is void (> 0)
    return (np.abs(f) - threshold) / max(grad_scale, 1e-6)


def _marching_tetrahedra(
    sdf: np.ndarray,
    xs: np.ndarray,
    ys: np.ndarray,
    zs: np.ndarray,
) -> trimesh.Trimesh:
    """Extract a guaranteed-watertight surface from sdf == 0 via conforming 5-tet MT."""
    nx, ny, nz = sdf.shape
    vals = np.where(sdf == 0.0, 1e-9, sdf)

    def _vid(i: int, j: int, k: int) -> int:
        return (i * ny + j) * nz + k

    edge_to_vert: Dict[Tuple[int, int], int] = {}
    verts_list: list[Tuple[float, float, float]] = []
    faces_list: list[Tuple[int, int, int]] = []

    def _interp(c1: Tuple[int, int, int], c2: Tuple[int, int, int], v1: float, v2: float) -> int:
        id1 = _vid(*c1)
        id2 = _vid(*c2)
        key = (id1, id2) if id1 < id2 else (id2, id1)
        cached = edge_to_vert.get(key)
        if cached is not None:
            return cached
        t = v1 / (v1 - v2)
        t = 0.01 if t < 0.01 else (0.99 if t > 0.99 else t)
        p1x, p1y, p1z = float(xs[c1[0]]), float(ys[c1[1]]), float(zs[c1[2]])
        p2x, p2y, p2z = float(xs[c2[0]]), float(ys[c2[1]]), float(zs[c2[2]])
        idx = len(verts_list)
        verts_list.append((p1x + t * (p2x - p1x), p1y + t * (p2y - p1y), p1z + t * (p2z - p1z)))
        edge_to_vert[key] = idx
        return idx

    def _emit_tri(a: int, b: int, c: int, out_hint: np.ndarray) -> None:
        if a == b or b == c or a == c:
            return
        pa = np.array(verts_list[a])
        pb = np.array(verts_list[b])
        pc = np.array(verts_list[c])
        n = np.cross(pb - pa, pc - pa)
        if float(np.dot(n, out_hint)) < 0.0:
            faces_list.append((a, c, b))
        else:
            faces_list.append((a, b, c))

    c000 = vals[:-1, :-1, :-1] < 0
    c100 = vals[1:, :-1, :-1] < 0
    c010 = vals[:-1, 1:, :-1] < 0
    c110 = vals[1:, 1:, :-1] < 0
    c001 = vals[:-1, :-1, 1:] < 0
    c101 = vals[1:, :-1, 1:] < 0
    c011 = vals[:-1, 1:, 1:] < 0
    c111 = vals[1:, 1:, 1:] < 0
    neg_count = (
        c000.astype(np.int8)
        + c100.astype(np.int8)
        + c010.astype(np.int8)
        + c110.astype(np.int8)
        + c001.astype(np.int8)
        + c101.astype(np.int8)
        + c011.astype(np.int8)
        + c111.astype(np.int8)
    )
    active_cells = np.argwhere((neg_count > 0) & (neg_count < 8))

    for ci, cj, ck in active_cells:
        i, j, k = int(ci), int(cj), int(ck)
        corners = [(i + dx, j + dy, k + dz) for dx, dy, dz in _CORNER_OFFSETS]
        cvals = [float(vals[cx, cy, cz]) for cx, cy, cz in corners]
        tets = _TETS_EVEN if ((i + j + k) & 1) == 0 else _TETS_ODD

        for tet in tets:
            neg = [idx for idx in tet if cvals[idx] < 0.0]
            pos = [idx for idx in tet if cvals[idx] > 0.0]
            ln = len(neg)
            if ln == 0 or ln == 4:
                continue

            p_neg = np.mean([[xs[corners[m][0]], ys[corners[m][1]], zs[corners[m][2]]] for m in neg], axis=0)
            p_pos = np.mean([[xs[corners[m][0]], ys[corners[m][1]], zs[corners[m][2]]] for m in pos], axis=0)
            out_hint = p_pos - p_neg

            if ln == 1:
                n0 = neg[0]
                v0 = _interp(corners[n0], corners[pos[0]], cvals[n0], cvals[pos[0]])
                v1 = _interp(corners[n0], corners[pos[1]], cvals[n0], cvals[pos[1]])
                v2 = _interp(corners[n0], corners[pos[2]], cvals[n0], cvals[pos[2]])
                _emit_tri(v0, v1, v2, out_hint)
            elif ln == 3:
                p0 = pos[0]
                v0 = _interp(corners[neg[0]], corners[p0], cvals[neg[0]], cvals[p0])
                v1 = _interp(corners[neg[1]], corners[p0], cvals[neg[1]], cvals[p0])
                v2 = _interp(corners[neg[2]], corners[p0], cvals[neg[2]], cvals[p0])
                _emit_tri(v0, v1, v2, out_hint)
            else:
                n0, n1 = neg[0], neg[1]
                p0, p1 = pos[0], pos[1]
                e00 = _interp(corners[n0], corners[p0], cvals[n0], cvals[p0])
                e01 = _interp(corners[n0], corners[p1], cvals[n0], cvals[p1])
                e11 = _interp(corners[n1], corners[p1], cvals[n1], cvals[p1])
                e10 = _interp(corners[n1], corners[p0], cvals[n1], cvals[p0])
                _emit_tri(e00, e01, e11, out_hint)
                _emit_tri(e00, e11, e10, out_hint)

    if not faces_list:
        raise ValueError("TPMS lattice produced empty geometry; increase relative_density or cell_size_mm.")

    out = trimesh.Trimesh(
        vertices=np.asarray(verts_list, dtype=np.float64),
        faces=np.asarray(faces_list, dtype=np.int64),
        process=True,
    )
    # _emit_tri already orients every triangle along the SDF gradient (solid -> void),
    # which preserves inward-facing normals on internal void cavities (outer_skin_mm > 0).
    return out


def generate_tpms_lattice(
    mesh: trimesh.Trimesh,
    lattice_type: str = "gyroid",
    cell_size_mm: float = 8.0,
    relative_density: float = 0.35,
    outer_skin_mm: float = 0.0,
    resolution: int = 44,
) -> Tuple[trimesh.Trimesh, Dict[str, Any]]:
    """Generate a guaranteed-watertight 3D TPMS lattice clipped to `mesh`.

    Args:
        mesh: Input 3D mesh defining the macro-geometry envelope.
        lattice_type: 'gyroid', 'schwarz_p', or 'diamond'.
        cell_size_mm: Unit cell period in mm (clamped to [3.0, 40.0]).
        relative_density: Target solid fraction in [0.15, 0.75].
        outer_skin_mm: Optional solid outer shell thickness in mm (0 = open-cell lattice).
        resolution: Grid samples along the longest axis (clamped to [28, 68]).

    Returns:
        (watertight_lattice_mesh, engineering_metrics_dict)
    """
    ltype = lattice_type.strip().lower()
    if ltype not in SUPPORTED_LATTICE_TYPES:
        raise ValueError(f"Unsupported lattice_type '{lattice_type}'. Use one of {SUPPORTED_LATTICE_TYPES}.")
    if mesh is None or len(mesh.vertices) == 0 or len(mesh.faces) == 0:
        raise ValueError("Input mesh is empty.")

    cell = max(3.0, min(40.0, float(cell_size_mm)))
    density = max(0.15, min(0.75, float(relative_density)))
    skin = max(0.0, min(10.0, float(outer_skin_mm)))
    res = max(28, min(68, int(resolution)))

    bounds = np.asarray(mesh.bounds, dtype=np.float64)
    extents = bounds[1] - bounds[0]
    max_dim = float(np.max(extents))
    if max_dim <= 1e-6:
        raise ValueError("Input mesh has degenerate zero extent.")

    pitch = max_dim / float(res - 4)
    pad = pitch * 2.5
    bmin = bounds[0] - pad
    bmax = bounds[1] + pad

    nx = max(14, int(math.ceil((bmax[0] - bmin[0]) / pitch)) + 1)
    ny = max(14, int(math.ceil((bmax[1] - bmin[1]) / pitch)) + 1)
    nz = max(14, int(math.ceil((bmax[2] - bmin[2]) / pitch)) + 1)

    xs = np.linspace(bmin[0], bmax[0], nx)
    ys = np.linspace(bmin[1], bmax[1], ny)
    zs = np.linspace(bmin[2], bmax[2], nz)
    X, Y, Z = np.meshgrid(xs, ys, zs, indexing="ij")

    sdf_mesh = _mesh_to_sdf_grid(mesh, xs, ys, zs, pitch)
    sdf_tpms = _tpms_field_sdf_mm(ltype, X, Y, Z, cell_size_mm=cell, relative_density=density)

    # Intersect TPMS with the macro-shape envelope
    sdf_core = np.maximum(sdf_mesh, sdf_tpms)

    if skin > 0.0:
        # Solid outer shell of thickness `skin` inside the macro-shape
        sdf_skin = np.maximum(sdf_mesh, -(sdf_mesh + skin))
        sdf_out = np.minimum(sdf_core, sdf_skin)
    else:
        sdf_out = sdf_core

    # Force positive outer boundary so extracted surface is guaranteed closed/watertight
    sdf_out[0, :, :] = np.maximum(sdf_out[0, :, :], pitch)
    sdf_out[-1, :, :] = np.maximum(sdf_out[-1, :, :], pitch)
    sdf_out[:, 0, :] = np.maximum(sdf_out[:, 0, :], pitch)
    sdf_out[:, -1, :] = np.maximum(sdf_out[:, -1, :], pitch)
    sdf_out[:, :, 0] = np.maximum(sdf_out[:, :, 0], pitch)
    sdf_out[:, :, -1] = np.maximum(sdf_out[:, :, -1], pitch)

    out_mesh = _marching_tetrahedra(sdf_out, xs, ys, zs)

    # Seat at Z >= 0 if original mesh was seated
    if float(mesh.bounds[0][2]) >= -1e-4:
        out_mesh.apply_translation([0.0, 0.0, -float(out_mesh.bounds[0][2])])

    orig_vol = abs(float(mesh.volume)) if mesh.is_volume else 0.0
    lat_vol = abs(float(out_mesh.volume)) if out_mesh.is_volume else 0.0
    mass_red_pct = ((orig_vol - lat_vol) / orig_vol * 100.0) if orig_vol > 1e-6 else 0.0
    area = float(out_mesh.area)
    sav_ratio = (area / lat_vol) if lat_vol > 1e-6 else 0.0

    summary: Dict[str, Any] = {
        "lattice_type": ltype,
        "cell_size_mm": round(cell, 2),
        "relative_density": round(density, 2),
        "outer_skin_mm": round(skin, 2),
        "grid_shape": [nx, ny, nz],
        "pitch_mm": round(pitch, 3),
        "vertices": int(len(out_mesh.vertices)),
        "faces": int(len(out_mesh.faces)),
        "is_watertight": bool(out_mesh.is_watertight),
        "is_volume": bool(out_mesh.is_volume),
        "original_volume_mm3": round(orig_vol, 2),
        "lattice_volume_mm3": round(lat_vol, 2),
        "mass_reduction_pct": round(mass_red_pct, 1),
        "surface_area_mm2": round(area, 2),
        "surface_to_volume_ratio": round(sav_ratio, 3),
    }
    return out_mesh, summary
