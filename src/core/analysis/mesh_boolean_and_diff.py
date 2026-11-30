"""Guaranteed-watertight 3D SDF CSG Boolean engine (Marching Tetrahedra) and 3D Mesh Deviation Diff."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import trimesh
from scipy.ndimage import distance_transform_edt


# Conforming alternating 5-tet decomposition of a unit cube so adjacent cubes share matching face diagonals.
# Vertex numbering: (ix, iy, iz) -> ix + 2*iy + 4*iz
# 0:(0,0,0), 1:(1,0,0), 2:(0,1,0), 3:(1,1,0), 4:(0,0,1), 5:(1,0,1), 6:(0,1,1), 7:(1,1,1)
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

_CORNER_OFFSETS = np.array(
    [
        [0, 0, 0],
        [1, 0, 0],
        [0, 1, 0],
        [1, 1, 0],
        [0, 0, 1],
        [1, 0, 1],
        [0, 1, 1],
        [1, 1, 1],
    ],
    dtype=np.int64,
)


def _mesh_to_sdf_grid(
    mesh: trimesh.Trimesh,
    xs: np.ndarray,
    ys: np.ndarray,
    zs: np.ndarray,
    pitch: float,
) -> np.ndarray:
    """Compute a sub-voxel accurate signed distance field (<0 inside, >0 outside) for an arbitrary mesh."""
    nx, ny, nz = len(xs), len(ys), len(zs)
    inside = np.zeros((nx, ny, nz), dtype=bool)

    # Fast Z-column ray-parity scanline fill (only nx * ny rays total)
    z_origin = float(zs[0]) - max(pitch * 4.0, 2.0)
    gx, gy = np.meshgrid(xs, ys, indexing="ij")
    origins = np.column_stack([gx.ravel(), gy.ravel(), np.full(nx * ny, z_origin, dtype=np.float64)])
    directions = np.tile(np.array([0.0, 0.0, 1.0], dtype=np.float64), (nx * ny, 1))

    intersector = trimesh.ray.ray_triangle.RayMeshIntersector(mesh)
    locs, ray_idx, _ = intersector.intersects_location(
        ray_origins=origins, ray_directions=directions, multiple_hits=True
    )

    if len(ray_idx) > 0:
        order = np.argsort(ray_idx, kind="mergesort")
        ray_idx = ray_idx[order]
        hit_z = locs[order, 2]
        uniq_rays, start_idx = np.unique(ray_idx, return_index=True)
        end_idx = np.append(start_idx[1:], len(ray_idx))
        for r_id, s_i, e_i in zip(uniq_rays, start_idx, end_idx):
            z_hits = np.sort(hit_z[s_i:e_i])
            # Deduplicate near-coincident hits on shared triangle edges
            if len(z_hits) > 1:
                keep = np.ones(len(z_hits), dtype=bool)
                keep[1:] = np.diff(z_hits) > 1e-6
                z_hits = z_hits[keep]
            # Odd number of hits below zs[k] => inside
            counts = np.searchsorted(z_hits, zs, side="left")
            ix = int(r_id // ny)
            iy = int(r_id % ny)
            inside[ix, iy, :] = (counts % 2) == 1

    # Fast exact Euclidean distance transform for initial signed distance field
    dist_out = distance_transform_edt(~inside) * pitch
    dist_in = distance_transform_edt(inside) * pitch
    sdf = dist_out - dist_in

    # Refine the narrow band around the zero level set with exact closest-point surface distances
    band_mask = np.abs(sdf) <= (2.0 * pitch)
    band_indices = np.argwhere(band_mask)
    if len(band_indices) > 0:
        band_pts = np.column_stack(
            [xs[band_indices[:, 0]], ys[band_indices[:, 1]], zs[band_indices[:, 2]]]
        )
        # Process in chunks to keep memory bounded
        chunk = 4096
        exact_dist = np.empty(len(band_pts), dtype=np.float64)
        for s in range(0, len(band_pts), chunk):
            _, d, _ = trimesh.proximity.closest_point(mesh, band_pts[s : s + chunk])
            exact_dist[s : s + chunk] = d
        signs = np.where(inside[band_mask], -1.0, 1.0)
        sdf[band_mask] = signs * exact_dist

    return sdf


def _primitive_sdf(
    primitive: str,
    X: np.ndarray,
    Y: np.ndarray,
    Z: np.ndarray,
    center: np.ndarray,
    size_mm: Tuple[float, float, float],
) -> np.ndarray:
    """Exact analytical signed distance field (<0 inside, >0 outside) for cylinder, box, or sphere."""
    px = X - float(center[0])
    py = Y - float(center[1])
    pz = Z - float(center[2])
    sx, sy, sz = (max(0.5, float(v)) for v in size_mm)
    kind = (primitive or "cylinder").strip().lower()

    if kind == "sphere":
        r = 0.5 * sx
        return np.sqrt(px * px + py * py + pz * pz) - r

    if kind == "box":
        qx = np.abs(px) - 0.5 * sx
        qy = np.abs(py) - 0.5 * sy
        qz = np.abs(pz) - 0.5 * sz
        outside = np.sqrt(
            np.maximum(qx, 0.0) ** 2 + np.maximum(qy, 0.0) ** 2 + np.maximum(qz, 0.0) ** 2
        )
        inside = np.minimum(np.maximum(np.maximum(qx, qy), qz), 0.0)
        return outside + inside

    if kind == "cylinder":
        r = 0.5 * sx
        hz = 0.5 * sz
        d_rad = np.sqrt(px * px + py * py) - r
        d_z = np.abs(pz) - hz
        outside = np.sqrt(np.maximum(d_rad, 0.0) ** 2 + np.maximum(d_z, 0.0) ** 2)
        inside = np.minimum(np.maximum(d_rad, d_z), 0.0)
        return outside + inside

    raise ValueError(f"Unsupported primitive '{primitive}'. Expected cylinder, box, or sphere.")


def _marching_tetrahedra(
    sdf: np.ndarray,
    xs: np.ndarray,
    ys: np.ndarray,
    zs: np.ndarray,
) -> trimesh.Trimesh:
    """Extract a guaranteed-watertight, consistently oriented triangle mesh from sdf == 0."""
    nx, ny, nz = sdf.shape
    # Avoid exact zero on grid vertices so every crossing is unambiguous and manifold
    s = np.where(sdf == 0.0, 1e-9, sdf)

    edge_to_vid: Dict[Tuple[int, int], int] = {}
    vertices: List[Tuple[float, float, float]] = []
    faces: List[Tuple[int, int, int]] = []

    stride_x = ny * nz
    stride_y = nz

    def _grid_id(ix: int, iy: int, iz: int) -> int:
        return ix * stride_x + iy * stride_y + iz

    def _interp_vertex(
        id_a: int,
        pa: Tuple[float, float, float],
        va: float,
        id_b: int,
        pb: Tuple[float, float, float],
        vb: float,
    ) -> int:
        key = (id_a, id_b) if id_a < id_b else (id_b, id_a)
        vid = edge_to_vid.get(key)
        if vid is not None:
            return vid
        denom = va - vb
        t = 0.5 if abs(denom) < 1e-12 else float(va / denom)
        t = min(max(t, 1e-4), 1.0 - 1e-4)
        vx = pa[0] + t * (pb[0] - pa[0])
        vy = pa[1] + t * (pb[1] - pa[1])
        vz = pa[2] + t * (pb[2] - pa[2])
        vid = len(vertices)
        vertices.append((vx, vy, vz))
        edge_to_vid[key] = vid
        return vid

    def _orient_face(
        v0: int,
        v1: int,
        v2: int,
        outward_hint: Tuple[float, float, float],
    ) -> Tuple[int, int, int]:
        p0, p1, p2 = vertices[v0], vertices[v1], vertices[v2]
        e1x, e1y, e1z = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
        e2x, e2y, e2z = p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2]
        nx_f = e1y * e2z - e1z * e2y
        ny_f = e1z * e2x - e1x * e2z
        nz_f = e1x * e2y - e1y * e2x
        dot = nx_f * outward_hint[0] + ny_f * outward_hint[1] + nz_f * outward_hint[2]
        return (v0, v1, v2) if dot >= 0.0 else (v0, v2, v1)

    # Pre-filter active cubes that straddle the zero level set
    c000 = s[:-1, :-1, :-1] < 0
    c100 = s[1:, :-1, :-1] < 0
    c010 = s[:-1, 1:, :-1] < 0
    c110 = s[1:, 1:, :-1] < 0
    c001 = s[:-1, :-1, 1:] < 0
    c101 = s[1:, :-1, 1:] < 0
    c011 = s[:-1, 1:, 1:] < 0
    c111 = s[1:, 1:, 1:] < 0
    inside_cnt = (
        c000.astype(np.uint8)
        + c100.astype(np.uint8)
        + c010.astype(np.uint8)
        + c110.astype(np.uint8)
        + c001.astype(np.uint8)
        + c101.astype(np.uint8)
        + c011.astype(np.uint8)
        + c111.astype(np.uint8)
    )
    active_cubes = np.argwhere((inside_cnt > 0) & (inside_cnt < 8))

    for ix_a, iy_a, iz_a in active_cubes:
        ix, iy, iz = int(ix_a), int(iy_a), int(iz_a)
        x0, x1 = float(xs[ix]), float(xs[ix + 1])
        y0, y1 = float(ys[iy]), float(ys[iy + 1])
        z0, z1 = float(zs[iz]), float(zs[iz + 1])
        c_pts = (
            (x0, y0, z0),
            (x1, y0, z0),
            (x0, y1, z0),
            (x1, y1, z0),
            (x0, y0, z1),
            (x1, y0, z1),
            (x0, y1, z1),
            (x1, y1, z1),
        )
        c_ids = (
            _grid_id(ix, iy, iz),
            _grid_id(ix + 1, iy, iz),
            _grid_id(ix, iy + 1, iz),
            _grid_id(ix + 1, iy + 1, iz),
            _grid_id(ix, iy, iz + 1),
            _grid_id(ix + 1, iy, iz + 1),
            _grid_id(ix, iy + 1, iz + 1),
            _grid_id(ix + 1, iy + 1, iz + 1),
        )
        c_vals = (
            float(s[ix, iy, iz]),
            float(s[ix + 1, iy, iz]),
            float(s[ix, iy + 1, iz]),
            float(s[ix + 1, iy + 1, iz]),
            float(s[ix, iy, iz + 1]),
            float(s[ix + 1, iy, iz + 1]),
            float(s[ix, iy + 1, iz + 1]),
            float(s[ix + 1, iy + 1, iz + 1]),
        )

        tets = _TETS_EVEN if ((ix + iy + iz) & 1) == 0 else _TETS_ODD
        for tet in tets:
            neg = [c for c in tet if c_vals[c] < 0.0]
            pos = [c for c in tet if c_vals[c] >= 0.0]
            n_neg = len(neg)
            if n_neg == 0 or n_neg == 4:
                continue

            if n_neg == 1:
                a = neg[0]
                b, c, d = pos[0], pos[1], pos[2]
                v_ab = _interp_vertex(c_ids[a], c_pts[a], c_vals[a], c_ids[b], c_pts[b], c_vals[b])
                v_ac = _interp_vertex(c_ids[a], c_pts[a], c_vals[a], c_ids[c], c_pts[c], c_vals[c])
                v_ad = _interp_vertex(c_ids[a], c_pts[a], c_vals[a], c_ids[d], c_pts[d], c_vals[d])
                out_dir = (
                    (c_pts[b][0] + c_pts[c][0] + c_pts[d][0]) / 3.0 - c_pts[a][0],
                    (c_pts[b][1] + c_pts[c][1] + c_pts[d][1]) / 3.0 - c_pts[a][1],
                    (c_pts[b][2] + c_pts[c][2] + c_pts[d][2]) / 3.0 - c_pts[a][2],
                )
                faces.append(_orient_face(v_ab, v_ac, v_ad, out_dir))
            elif n_neg == 3:
                a = pos[0]
                b, c, d = neg[0], neg[1], neg[2]
                v_ab = _interp_vertex(c_ids[a], c_pts[a], c_vals[a], c_ids[b], c_pts[b], c_vals[b])
                v_ac = _interp_vertex(c_ids[a], c_pts[a], c_vals[a], c_ids[c], c_pts[c], c_vals[c])
                v_ad = _interp_vertex(c_ids[a], c_pts[a], c_vals[a], c_ids[d], c_pts[d], c_vals[d])
                out_dir = (
                    c_pts[a][0] - (c_pts[b][0] + c_pts[c][0] + c_pts[d][0]) / 3.0,
                    c_pts[a][1] - (c_pts[b][1] + c_pts[c][1] + c_pts[d][1]) / 3.0,
                    c_pts[a][2] - (c_pts[b][2] + c_pts[c][2] + c_pts[d][2]) / 3.0,
                )
                faces.append(_orient_face(v_ab, v_ac, v_ad, out_dir))
            else:
                # 2 inside (a, b), 2 outside (c, d) -> quad split into 2 triangles
                a, b = neg[0], neg[1]
                c, d = pos[0], pos[1]
                v_ac = _interp_vertex(c_ids[a], c_pts[a], c_vals[a], c_ids[c], c_pts[c], c_vals[c])
                v_ad = _interp_vertex(c_ids[a], c_pts[a], c_vals[a], c_ids[d], c_pts[d], c_vals[d])
                v_bc = _interp_vertex(c_ids[b], c_pts[b], c_vals[b], c_ids[c], c_pts[c], c_vals[c])
                v_bd = _interp_vertex(c_ids[b], c_pts[b], c_vals[b], c_ids[d], c_pts[d], c_vals[d])
                out_dir = (
                    0.5 * (c_pts[c][0] + c_pts[d][0]) - 0.5 * (c_pts[a][0] + c_pts[b][0]),
                    0.5 * (c_pts[c][1] + c_pts[d][1]) - 0.5 * (c_pts[a][1] + c_pts[b][1]),
                    0.5 * (c_pts[c][2] + c_pts[d][2]) - 0.5 * (c_pts[a][2] + c_pts[b][2]),
                )
                faces.append(_orient_face(v_ac, v_ad, v_bd, out_dir))
                faces.append(_orient_face(v_ac, v_bd, v_bc, out_dir))

    if not vertices or not faces:
        return trimesh.Trimesh()

    out = trimesh.Trimesh(
        vertices=np.asarray(vertices, dtype=np.float64),
        faces=np.asarray(faces, dtype=np.int64),
        process=True,
    )
    out.fix_normals()
    return out


def csg_boolean_primitive(
    mesh: trimesh.Trimesh,
    operation: str = "subtract",
    primitive: str = "cylinder",
    size_mm: Tuple[float, float, float] = (8.0, 8.0, 40.0),
    offset_mm: Tuple[float, float, float] = (0.0, 0.0, 0.0),
    resolution: int = 44,
) -> Tuple[trimesh.Trimesh, Dict[str, Any]]:
    """Apply a watertight 3D SDF CSG Boolean (subtract, union, intersect) between a mesh and a primitive."""
    op = (operation or "subtract").strip().lower()
    if op not in ("subtract", "union", "intersect"):
        raise ValueError(f"Unsupported operation '{operation}'. Expected subtract, union, or intersect.")

    prim = (primitive or "cylinder").strip().lower()
    if prim not in ("cylinder", "box", "sphere"):
        raise ValueError(f"Unsupported primitive '{primitive}'. Expected cylinder, box, or sphere.")

    res = max(20, min(72, int(resolution)))
    vol_before = abs(float(mesh.volume)) if mesh.is_volume else 0.0
    mesh_min, mesh_max = np.asarray(mesh.bounds[0], dtype=np.float64), np.asarray(mesh.bounds[1], dtype=np.float64)
    mesh_center = 0.5 * (mesh_min + mesh_max)
    prim_center = mesh_center + np.asarray(offset_mm, dtype=np.float64)
    prim_half = 0.5 * np.asarray(size_mm, dtype=np.float64)

    if op == "union":
        bmin = np.minimum(mesh_min, prim_center - prim_half)
        bmax = np.maximum(mesh_max, prim_center + prim_half)
    else:
        bmin = mesh_min.copy()
        bmax = mesh_max.copy()

    extents = np.maximum(bmax - bmin, 1e-3)
    max_ext = float(np.max(extents))
    pitch = max_ext / float(res)
    pad = 2.5 * pitch

    xs = np.arange(bmin[0] - pad, bmax[0] + pad + 0.5 * pitch, pitch)
    ys = np.arange(bmin[1] - pad, bmax[1] + pad + 0.5 * pitch, pitch)
    zs = np.arange(bmin[2] - pad, bmax[2] + pad + 0.5 * pitch, pitch)

    sdf_a = _mesh_to_sdf_grid(mesh, xs, ys, zs, pitch)
    X, Y, Z = np.meshgrid(xs, ys, zs, indexing="ij")
    sdf_b = _primitive_sdf(prim, X, Y, Z, prim_center, size_mm)

    if op == "subtract":
        sdf_out = np.maximum(sdf_a, -sdf_b)
    elif op == "union":
        sdf_out = np.minimum(sdf_a, sdf_b)
    else:
        sdf_out = np.maximum(sdf_a, sdf_b)

    # Guarantee positive outer padding so the extracted surface is always closed/watertight
    sdf_out[0, :, :] = np.maximum(sdf_out[0, :, :], pitch)
    sdf_out[-1, :, :] = np.maximum(sdf_out[-1, :, :], pitch)
    sdf_out[:, 0, :] = np.maximum(sdf_out[:, 0, :], pitch)
    sdf_out[:, -1, :] = np.maximum(sdf_out[:, -1, :], pitch)
    sdf_out[:, :, 0] = np.maximum(sdf_out[:, :, 0], pitch)
    sdf_out[:, :, -1] = np.maximum(sdf_out[:, :, -1], pitch)

    result_mesh = _marching_tetrahedra(sdf_out, xs, ys, zs)
    if len(result_mesh.faces) == 0:
        raise ValueError("Boolean operation resulted in an empty mesh.")

    # Seat result cleanly on Z >= 0 if input sat on Z >= 0
    if float(mesh_min[2]) >= -1e-4 and float(result_mesh.bounds[0][2]) < 0.0:
        result_mesh.apply_translation([0.0, 0.0, -float(result_mesh.bounds[0][2])])

    vol_after = abs(float(result_mesh.volume)) if result_mesh.is_volume else 0.0
    vol_delta_pct = ((vol_after - vol_before) / vol_before * 100.0) if vol_before > 1e-6 else 0.0

    summary = {
        "operation": op,
        "primitive": prim,
        "size_mm": [round(float(v), 2) for v in size_mm],
        "offset_mm": [round(float(v), 2) for v in offset_mm],
        "grid_shape": [int(len(xs)), int(len(ys)), int(len(zs))],
        "pitch_mm": round(float(pitch), 3),
        "vertices": int(len(result_mesh.vertices)),
        "faces": int(len(result_mesh.faces)),
        "is_watertight": bool(result_mesh.is_watertight),
        "is_volume": bool(result_mesh.is_volume),
        "volume_before_mm3": round(vol_before, 2),
        "volume_after_mm3": round(vol_after, 2),
        "volume_delta_pct": round(vol_delta_pct, 2),
    }
    return result_mesh, summary


def compute_mesh_deviation(
    mesh_ref: trimesh.Trimesh,
    mesh_cmp: trimesh.Trimesh,
    tolerance_mm: float = 0.20,
) -> Dict[str, Any]:
    """Compute bidirectional 3D surface deviation (Hausdorff, Mean, RMS, P95, per-vertex heatmap)."""
    tol = max(0.01, float(tolerance_mm))
    cmp_verts = np.asarray(mesh_cmp.vertices, dtype=np.float64)
    ref_verts = np.asarray(mesh_ref.vertices, dtype=np.float64)

    if len(cmp_verts) == 0 or len(ref_verts) == 0:
        raise ValueError("Both meshes must contain vertices for deviation comparison.")

    # Forward distances: every vertex of mesh_cmp -> closest point on mesh_ref
    chunk = 4096
    d_cmp_to_ref = np.empty(len(cmp_verts), dtype=np.float64)
    for s in range(0, len(cmp_verts), chunk):
        _, d, _ = trimesh.proximity.closest_point(mesh_ref, cmp_verts[s : s + chunk])
        d_cmp_to_ref[s : s + chunk] = d

    # Reverse distances (subsampled if huge) for true symmetric Hausdorff distance
    if len(ref_verts) > 4000:
        idx = np.linspace(0, len(ref_verts) - 1, 4000, dtype=np.int64)
        ref_sample = ref_verts[idx]
    else:
        ref_sample = ref_verts

    d_ref_to_cmp = np.empty(len(ref_sample), dtype=np.float64)
    for s in range(0, len(ref_sample), chunk):
        _, d, _ = trimesh.proximity.closest_point(mesh_cmp, ref_sample[s : s + chunk])
        d_ref_to_cmp[s : s + chunk] = d

    hausdorff_mm = float(max(np.max(d_cmp_to_ref), np.max(d_ref_to_cmp)))
    mean_dev_mm = float(np.mean(d_cmp_to_ref))
    rms_dev_mm = float(np.sqrt(np.mean(d_cmp_to_ref ** 2)))
    p95_dev_mm = float(np.percentile(d_cmp_to_ref, 95))
    within_tol_pct = float(np.mean(d_cmp_to_ref <= tol) * 100.0)

    vol_ref = abs(float(mesh_ref.volume)) if mesh_ref.is_volume else 0.0
    vol_cmp = abs(float(mesh_cmp.volume)) if mesh_cmp.is_volume else 0.0
    vol_delta_pct = ((vol_cmp - vol_ref) / vol_ref * 100.0) if vol_ref > 1e-6 else 0.0

    verdict = "PASS" if p95_dev_mm <= tol else ("CAUTION" if p95_dev_mm <= tol * 2.5 else "HIGH_DEVIATION")
    cmp_faces = np.asarray(mesh_cmp.faces, dtype=np.int64)
    face_dev = np.mean(d_cmp_to_ref[cmp_faces], axis=1) if len(cmp_faces) > 0 else np.array([], dtype=np.float64)

    return {
        "hausdorff_mm": round(hausdorff_mm, 4),
        "mean_deviation_mm": round(mean_dev_mm, 4),
        "rms_deviation_mm": round(rms_dev_mm, 4),
        "p95_deviation_mm": round(p95_dev_mm, 4),
        "tolerance_mm": round(tol, 3),
        "within_tolerance_pct": round(within_tol_pct, 1),
        "verdict": verdict,
        "volume_ref_mm3": round(vol_ref, 2),
        "volume_cmp_mm3": round(vol_cmp, 2),
        "volume_delta_pct": round(vol_delta_pct, 2),
        "ref_faces": int(len(mesh_ref.faces)),
        "cmp_faces": int(len(mesh_cmp.faces)),
        "vertex_deviations_mm": [round(float(v), 4) for v in d_cmp_to_ref],
        "face_deviations_mm": [round(float(v), 4) for v in face_dev],
    }
