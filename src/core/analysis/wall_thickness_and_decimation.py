"""3D wall-thickness ray-cast analyzer and Garland-Heckbert QEM mesh decimation."""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
from scipy.spatial import cKDTree
import trimesh


# 8-step color palette from critical red (< min_wall) through amber/yellow to safe green (>= 2x min_wall)
WALL_THICKNESS_PALETTE: List[List[int]] = [
    [220, 38, 38],   # 0: critical (< 0.75 * min_wall)
    [239, 68, 68],   # 1: thin (< 1.0 * min_wall)
    [249, 115, 22],  # 2: marginal (1.0 - 1.2 * min_wall)
    [245, 158, 11],  # 3: borderline (1.2 - 1.4 * min_wall)
    [234, 179, 8],   # 4: fair (1.4 - 1.6 * min_wall)
    [132, 204, 22],  # 5: good (1.6 - 1.85 * min_wall)
    [34, 197, 94],   # 6: strong (1.85 - 2.1 * min_wall)
    [16, 185, 129],  # 7: very thick (>= 2.1 * min_wall)
]


@dataclass
class WallThicknessResult:
    """Per-face ray-cast wall thickness analysis for 3D printability."""

    min_wall_threshold_mm: float
    min_thickness_mm: float
    p5_thickness_mm: float
    median_thickness_mm: float
    max_thickness_mm: float
    thin_wall_face_count: int
    total_face_count: int
    thin_wall_face_ratio: float
    thin_wall_area_mm2: float
    total_area_mm2: float
    passes_min_wall: bool
    face_bins: List[int] = field(default_factory=list)
    palette: List[List[int]] = field(default_factory=lambda: [list(c) for c in WALL_THICKNESS_PALETTE])

    def to_dict(self) -> Dict[str, Any]:
        return {
            "min_wall_threshold_mm": round(self.min_wall_threshold_mm, 3),
            "min_thickness_mm": round(self.min_thickness_mm, 3),
            "p5_thickness_mm": round(self.p5_thickness_mm, 3),
            "median_thickness_mm": round(self.median_thickness_mm, 3),
            "max_thickness_mm": round(self.max_thickness_mm, 3),
            "thin_wall_face_count": self.thin_wall_face_count,
            "total_face_count": self.total_face_count,
            "thin_wall_face_ratio": round(self.thin_wall_face_ratio, 4),
            "thin_wall_pct": round(self.thin_wall_face_ratio * 100.0, 2),
            "thin_wall_area_mm2": round(self.thin_wall_area_mm2, 2),
            "total_area_mm2": round(self.total_area_mm2, 2),
            "passes_min_wall": self.passes_min_wall,
            "face_bins": self.face_bins,
            "palette": self.palette,
        }


def analyze_wall_thickness(
    mesh: trimesh.Trimesh,
    *,
    min_wall_mm: float = 0.8,
    max_samples: int = 4000,
) -> WallThicknessResult:
    """Measure local opposing-wall thickness across a 3D mesh via inward ray casting.

    Fires rays inward from each face centroid along ``-face_normal`` using
    ``trimesh.ray.ray_triangle.RayMeshIntersector`` (accelerated by rtree when
    installed) and maps local thickness to an 8-bin heatmap palette.
    """
    min_wall_mm = max(0.05, float(min_wall_mm))
    n_faces = len(mesh.faces)
    if n_faces == 0:
        return WallThicknessResult(
            min_wall_threshold_mm=min_wall_mm,
            min_thickness_mm=0.0,
            p5_thickness_mm=0.0,
            median_thickness_mm=0.0,
            max_thickness_mm=0.0,
            thin_wall_face_count=0,
            total_face_count=0,
            thin_wall_face_ratio=0.0,
            thin_wall_area_mm2=0.0,
            total_area_mm2=0.0,
            passes_min_wall=True,
            face_bins=[],
        )

    centers = np.asarray(mesh.triangles_center, dtype=np.float64)
    normals = np.asarray(mesh.face_normals, dtype=np.float64)
    areas = np.asarray(mesh.area_faces, dtype=np.float64)
    total_area = float(np.sum(areas))

    extents = np.asarray(mesh.extents, dtype=np.float64)
    diag = float(np.linalg.norm(extents))
    eps = max(1e-4, diag * 1e-5)

    if n_faces > max_samples:
        sample_idx = np.linspace(0, n_faces - 1, max_samples, dtype=np.int64)
    else:
        sample_idx = np.arange(n_faces, dtype=np.int64)

    sample_centers = centers[sample_idx]
    sample_normals = normals[sample_idx]
    ray_dirs = -sample_normals
    ray_origins = sample_centers + ray_dirs * eps

    intersector = trimesh.ray.ray_triangle.RayMeshIntersector(mesh)
    locations, index_ray, _index_tri = intersector.intersects_location(
        ray_origins=ray_origins,
        ray_directions=ray_dirs,
        multiple_hits=False,
    )

    sample_thickness = np.full(len(sample_idx), np.nan, dtype=np.float64)
    if len(index_ray) > 0:
        dists = np.linalg.norm(locations - ray_origins[index_ray], axis=1) + eps
        # Guard against zero-length self-hit artifacts on nearly coplanar slivers
        valid = dists > (eps * 2.0)
        sample_thickness[index_ray[valid]] = dists[valid]

    valid_vals = sample_thickness[np.isfinite(sample_thickness)]
    fallback_thick = float(np.median(valid_vals)) if len(valid_vals) > 0 else float(np.min(extents[extents > 0])) if np.any(extents > 0) else 1.0
    sample_thickness = np.where(np.isfinite(sample_thickness), sample_thickness, fallback_thick)

    if n_faces > max_samples:
        tree = cKDTree(sample_centers)
        _, nearest = tree.query(centers)
        face_thickness = sample_thickness[nearest]
    else:
        face_thickness = sample_thickness

    min_t = float(np.min(face_thickness))
    p5_t = float(np.percentile(face_thickness, 5))
    med_t = float(np.median(face_thickness))
    max_t = float(np.max(face_thickness))

    thin_mask = face_thickness < min_wall_mm
    thin_count = int(np.sum(thin_mask))
    thin_ratio = thin_count / float(n_faces)
    thin_area = float(np.sum(areas[thin_mask]))
    passes = (thin_ratio < 0.02) and (p5_t >= min_wall_mm * 0.98)

    # Quantize each face thickness to palette bin 0..7
    ratio = face_thickness / min_wall_mm
    bins = np.full(n_faces, 7, dtype=np.int32)
    bins = np.where(ratio < 2.1, 6, bins)
    bins = np.where(ratio < 1.85, 5, bins)
    bins = np.where(ratio < 1.6, 4, bins)
    bins = np.where(ratio < 1.4, 3, bins)
    bins = np.where(ratio < 1.2, 2, bins)
    bins = np.where(ratio < 1.0, 1, bins)
    bins = np.where(ratio < 0.75, 0, bins)

    return WallThicknessResult(
        min_wall_threshold_mm=min_wall_mm,
        min_thickness_mm=min_t,
        p5_thickness_mm=p5_t,
        median_thickness_mm=med_t,
        max_thickness_mm=max_t,
        thin_wall_face_count=thin_count,
        total_face_count=n_faces,
        thin_wall_face_ratio=thin_ratio,
        thin_wall_area_mm2=thin_area,
        total_area_mm2=total_area,
        passes_min_wall=passes,
        face_bins=bins.tolist(),
    )


@dataclass
class DecimationResult:
    """Result of Garland-Heckbert QEM mesh decimation."""

    mesh: trimesh.Trimesh
    original_faces: int
    final_faces: int
    original_vertices: int
    final_vertices: int
    reduction_pct: float
    original_volume_mm3: float
    final_volume_mm3: float
    volume_change_pct: float
    is_watertight: bool
    mean_deviation_mm: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "original_faces": self.original_faces,
            "final_faces": self.final_faces,
            "original_vertices": self.original_vertices,
            "final_vertices": self.final_vertices,
            "reduction_pct": round(self.reduction_pct, 2),
            "original_volume_mm3": round(self.original_volume_mm3, 2),
            "final_volume_mm3": round(self.final_volume_mm3, 2),
            "volume_change_pct": round(self.volume_change_pct, 3),
            "is_watertight": self.is_watertight,
            "mean_deviation_mm": round(self.mean_deviation_mm, 4),
        }


def _compute_collapse_candidate(
    u: int,
    v: int,
    coords: np.ndarray,
    quadrics: np.ndarray,
) -> Tuple[float, np.ndarray]:
    """Compute optimal collapse position and quadric error for edge (u, v)."""
    q = quadrics[u] + quadrics[v]
    pu = coords[u]
    pv = coords[v]
    pm = 0.5 * (pu + pv)

    best_pos = pm
    best_cost = math.inf

    # Try solving the linear QEM system A * x = -b
    a = q[:3, :3]
    b = q[:3, 3]
    det = float(np.linalg.det(a))
    candidates = [pu, pv, pm]
    if abs(det) > 1e-10:
        try:
            p_opt = np.linalg.solve(a, -b)
            # Reject wild extrapolations far outside the edge bounding box
            edge_len = float(np.linalg.norm(pu - pv))
            if np.all(np.isfinite(p_opt)) and float(np.linalg.norm(p_opt - pm)) <= max(edge_len * 1.5, 1e-3):
                candidates.insert(0, p_opt)
        except np.linalg.LinAlgError:
            pass

    for p in candidates:
        vh = np.array([p[0], p[1], p[2], 1.0], dtype=np.float64)
        c = float(vh @ q @ vh)
        if c < 0.0:
            c = 0.0
        if c < best_cost:
            best_cost = c
            best_pos = p

    return best_cost, best_pos


def decimate_mesh_qem(
    mesh: trimesh.Trimesh,
    *,
    target_ratio: float = 0.5,
    target_faces: Optional[int] = None,
    preserve_boundary: bool = True,
) -> DecimationResult:
    """Watertight-preserving Garland-Heckbert QEM edge-collapse decimation.

    Enforces the topological link condition (common neighbors == 2 for interior
    edges) and prevents triangle normal inversions so manifold closed meshes
    remain watertight throughout simplification.
    """
    orig_faces_n = len(mesh.faces)
    orig_verts_n = len(mesh.vertices)
    orig_vol = float(abs(mesh.volume)) if mesh.is_watertight else 0.0

    if target_faces is not None:
        goal_faces = max(4, int(target_faces))
    else:
        ratio = max(0.05, min(0.99, float(target_ratio)))
        goal_faces = max(4, int(round(orig_faces_n * ratio)))

    if orig_faces_n <= goal_faces or orig_faces_n <= 4:
        return DecimationResult(
            mesh=mesh.copy(),
            original_faces=orig_faces_n,
            final_faces=orig_faces_n,
            original_vertices=orig_verts_n,
            final_vertices=orig_verts_n,
            reduction_pct=0.0,
            original_volume_mm3=orig_vol,
            final_volume_mm3=orig_vol,
            volume_change_pct=0.0,
            is_watertight=bool(mesh.is_watertight),
            mean_deviation_mm=0.0,
        )

    coords = np.asarray(mesh.vertices, dtype=np.float64).copy()
    faces = np.asarray(mesh.faces, dtype=np.int64).copy()
    n_verts = len(coords)
    n_faces = len(faces)

    # 1. Initialize per-vertex 4x4 error quadrics from incident face planes
    quadrics = np.zeros((n_verts, 4, 4), dtype=np.float64)
    face_normals = np.asarray(mesh.face_normals, dtype=np.float64).copy()
    v0 = coords[faces[:, 0]]
    d = -np.einsum("ij,ij->i", face_normals, v0)
    planes = np.column_stack([face_normals, d])  # (F, 4)
    face_q = planes[:, :, None] * planes[:, None, :]  # (F, 4, 4)
    for corner in range(3):
        np.add.at(quadrics, faces[:, corner], face_q)

    # 2. Build dynamic vertex->faces and vertex->neighbors adjacency
    vert_faces: List[Set[int]] = [set() for _ in range(n_verts)]
    vert_neighbors: List[Set[int]] = [set() for _ in range(n_verts)]
    edge_face_count: Dict[Tuple[int, int], int] = {}

    for fi in range(n_faces):
        a, b, c = int(faces[fi, 0]), int(faces[fi, 1]), int(faces[fi, 2])
        vert_faces[a].add(fi)
        vert_faces[b].add(fi)
        vert_faces[c].add(fi)
        vert_neighbors[a].update((b, c))
        vert_neighbors[b].update((a, c))
        vert_neighbors[c].update((a, b))
        for p, q in ((a, b), (b, c), (c, a)):
            e = (p, q) if p < q else (q, p)
            edge_face_count[e] = edge_face_count.get(e, 0) + 1

    boundary_verts: Set[int] = set()
    if preserve_boundary:
        for (p, q), cnt in edge_face_count.items():
            if cnt == 1:
                boundary_verts.add(p)
                boundary_verts.add(q)

    vert_alive = [True] * n_verts
    face_alive = [True] * n_faces
    vert_version = [0] * n_verts
    active_faces = n_faces

    heap: List[Tuple[float, int, int, int, int, float, float, float]] = []

    def _push_edge(u: int, v: int) -> None:
        if u > v:
            u, v = v, u
        if preserve_boundary and ((u in boundary_verts) != (v in boundary_verts)):
            return
        cost, pos = _compute_collapse_candidate(u, v, coords, quadrics)
        heapq.heappush(
            heap,
            (cost, vert_version[u], vert_version[v], u, v, float(pos[0]), float(pos[1]), float(pos[2])),
        )

    for (u, v) in edge_face_count.keys():
        _push_edge(u, v)

    # 3. Iteratively collapse lowest-error manifold-safe edges
    while active_faces > goal_faces and heap:
        _cost, vu, vv, u, v, px, py, pz = heapq.heappop(heap)
        if not (vert_alive[u] and vert_alive[v]):
            continue
        if vu != vert_version[u] or vv != vert_version[v]:
            continue
        if v not in vert_neighbors[u]:
            continue

        # Topological link condition: interior edge must share exactly 2 common neighbors
        shared_faces = vert_faces[u] & vert_faces[v]
        common_neighbors = vert_neighbors[u] & vert_neighbors[v]
        if len(shared_faces) == 2:
            if len(common_neighbors) != 2:
                continue
        elif len(shared_faces) == 1:
            if preserve_boundary and not (u in boundary_verts and v in boundary_verts):
                continue
            if len(common_neighbors) != 1:
                continue
        else:
            continue

        new_pos = np.array([px, py, pz], dtype=np.float64)

        # Normal flip & degeneracy guard on surviving faces around u and v
        affected_faces = (vert_faces[u] | vert_faces[v]) - shared_faces
        flip_detected = False
        for fi in affected_faces:
            if not face_alive[fi]:
                continue
            fa, fb, fc = int(faces[fi, 0]), int(faces[fi, 1]), int(faces[fi, 2])
            pa = new_pos if (fa == u or fa == v) else coords[fa]
            pb = new_pos if (fb == u or fb == v) else coords[fb]
            pc = new_pos if (fc == u or fc == v) else coords[fc]
            old_n = face_normals[fi]
            new_cross = np.cross(pb - pa, pc - pa)
            new_norm = float(np.linalg.norm(new_cross))
            if new_norm < 1e-10:
                flip_detected = True
                break
            if float(np.dot(old_n, new_cross / new_norm)) <= 0.15:
                flip_detected = True
                break

        if flip_detected:
            continue

        # Commit edge collapse: merge v -> u
        coords[u] = new_pos
        quadrics[u] = quadrics[u] + quadrics[v]
        vert_alive[v] = False
        vert_version[u] += 1
        if v in boundary_verts:
            boundary_verts.add(u)

        for fi in shared_faces:
            if face_alive[fi]:
                face_alive[fi] = False
                active_faces -= 1
                for corner_v in faces[fi]:
                    vert_faces[int(corner_v)].discard(fi)

        # Redirect remaining faces of v to u and update their normals
        v_remaining = list(vert_faces[v])
        for fi in v_remaining:
            if not face_alive[fi]:
                continue
            for idx_c in range(3):
                if faces[fi, idx_c] == v:
                    faces[fi, idx_c] = u
            vert_faces[u].add(fi)
        vert_faces[v].clear()

        # Recompute normals for affected surviving faces
        for fi in vert_faces[u]:
            if face_alive[fi]:
                pa, pb, pc = coords[faces[fi, 0]], coords[faces[fi, 1]], coords[faces[fi, 2]]
                cr = np.cross(pb - pa, pc - pa)
                nm = float(np.linalg.norm(cr))
                if nm > 1e-12:
                    face_normals[fi] = cr / nm

        # Update neighbor adjacency sets
        v_nbrs = list(vert_neighbors[v])
        for nb in v_nbrs:
            vert_neighbors[nb].discard(v)
            if nb != u:
                vert_neighbors[nb].add(u)
                vert_neighbors[u].add(nb)
        vert_neighbors[u].discard(u)
        vert_neighbors[u].discard(v)
        vert_neighbors[v].clear()

        # Push updated incident edges of u
        for nb in vert_neighbors[u]:
            if vert_alive[nb]:
                _push_edge(u, nb)

    # 4. Compact surviving faces & vertices into a clean Trimesh
    alive_face_mask = np.asarray(face_alive, dtype=bool)
    out_faces_raw = faces[alive_face_mask]
    used_verts, inverse = np.unique(out_faces_raw, return_inverse=True)
    out_verts = coords[used_verts]
    out_faces = inverse.reshape(-1, 3)

    out_mesh = trimesh.Trimesh(vertices=out_verts, faces=out_faces, process=True)
    if out_mesh.is_watertight and out_mesh.volume < 0:
        out_mesh.invert()

    final_faces_n = len(out_mesh.faces)
    final_verts_n = len(out_mesh.vertices)
    reduction_pct = (1.0 - (final_faces_n / float(orig_faces_n))) * 100.0 if orig_faces_n > 0 else 0.0
    final_vol = float(abs(out_mesh.volume)) if out_mesh.is_watertight else 0.0
    vol_change_pct = ((final_vol - orig_vol) / orig_vol * 100.0) if orig_vol > 1e-9 else 0.0

    # Estimate mean normal-direction surface deviation against original mesh
    orig_v = np.asarray(mesh.vertices, dtype=np.float64)
    orig_vn = np.asarray(mesh.vertex_normals, dtype=np.float64)
    out_v = np.asarray(out_mesh.vertices, dtype=np.float64)
    orig_tree = cKDTree(orig_v)
    _, nearest_idx = orig_tree.query(out_v)
    diff = out_v - orig_v[nearest_idx]
    normal_dev = np.abs(np.einsum("ij,ij->i", diff, orig_vn[nearest_idx]))
    mean_dev = float(np.mean(normal_dev)) if len(normal_dev) > 0 else 0.0

    return DecimationResult(
        mesh=out_mesh,
        original_faces=orig_faces_n,
        final_faces=final_faces_n,
        original_vertices=orig_verts_n,
        final_vertices=final_verts_n,
        reduction_pct=reduction_pct,
        original_volume_mm3=orig_vol,
        final_volume_mm3=final_vol,
        volume_change_pct=vol_change_pct,
        is_watertight=bool(out_mesh.is_watertight),
        mean_deviation_mm=mean_dev,
    )
