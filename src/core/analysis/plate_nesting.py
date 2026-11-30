"""3D build-plate auto-nesting (multi-part packing) and watertight planar mesh splitting."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import trimesh


@dataclass
class PartPlacement:
    """Placement of one 3D part on the build plate."""

    index: int
    label: str
    x_mm: float
    y_mm: float
    rotation_z_deg: float
    width_mm: float
    depth_mm: float
    height_mm: float
    fits_on_plate: bool

    def to_dict(self) -> Dict[str, object]:
        return {
            "index": self.index,
            "label": self.label,
            "x_mm": round(self.x_mm, 2),
            "y_mm": round(self.y_mm, 2),
            "rotation_z_deg": round(self.rotation_z_deg, 1),
            "width_mm": round(self.width_mm, 2),
            "depth_mm": round(self.depth_mm, 2),
            "height_mm": round(self.height_mm, 2),
            "fits_on_plate": self.fits_on_plate,
        }


@dataclass
class NestingResult:
    """Summary of multi-part 3D build-plate packing."""

    part_count: int
    placed_count: int
    bed_x_mm: float
    bed_y_mm: float
    spacing_mm: float
    fits_on_plate: bool
    plate_utilization_pct: float
    used_extents_mm: List[float]
    placements: List[PartPlacement] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "part_count": self.part_count,
            "placed_count": self.placed_count,
            "bed_x_mm": round(self.bed_x_mm, 2),
            "bed_y_mm": round(self.bed_y_mm, 2),
            "spacing_mm": round(self.spacing_mm, 2),
            "fits_on_plate": self.fits_on_plate,
            "plate_utilization_pct": round(self.plate_utilization_pct, 1),
            "used_extents_mm": [round(float(v), 2) for v in self.used_extents_mm],
            "placements": [p.to_dict() for p in self.placements],
        }


@dataclass
class SplitResult:
    """Summary of a planar 3D mesh cut into two watertight halves."""

    axis: str
    ratio: float
    cut_coordinate_mm: float
    part_a_volume_mm3: float
    part_b_volume_mm3: float
    part_a_watertight: bool
    part_b_watertight: bool
    part_a_dimensions_mm: List[float]
    part_b_dimensions_mm: List[float]

    def to_dict(self) -> Dict[str, object]:
        return {
            "axis": self.axis,
            "ratio": round(self.ratio, 3),
            "cut_coordinate_mm": round(self.cut_coordinate_mm, 2),
            "part_a_volume_mm3": round(self.part_a_volume_mm3, 2),
            "part_b_volume_mm3": round(self.part_b_volume_mm3, 2),
            "part_a_watertight": self.part_a_watertight,
            "part_b_watertight": self.part_b_watertight,
            "part_a_dimensions_mm": [round(float(v), 2) for v in self.part_a_dimensions_mm],
            "part_b_dimensions_mm": [round(float(v), 2) for v in self.part_b_dimensions_mm],
        }


def _seat_on_bed_origin(mesh: trimesh.Trimesh) -> trimesh.Trimesh:
    """Copy mesh and translate so min X=0, min Y=0, min Z=0."""
    m = mesh.copy()
    if len(m.vertices) > 0:
        b = m.bounds
        m.apply_translation([-float(b[0][0]), -float(b[0][1]), -float(b[0][2])])
    return m


def nest_meshes_on_plate(
    meshes: Sequence[trimesh.Trimesh],
    *,
    labels: Optional[Sequence[str]] = None,
    bed_x_mm: float = 220.0,
    bed_y_mm: float = 220.0,
    spacing_mm: float = 4.0,
    allow_rotation_90: bool = True,
) -> Tuple[trimesh.Trimesh, NestingResult]:
    """Pack multiple 3D meshes collision-free onto a rectangular build plate (Z >= 0)."""
    if not meshes:
        raise ValueError("At least one mesh is required for nesting")

    bed_x = max(20.0, float(bed_x_mm))
    bed_y = max(20.0, float(bed_y_mm))
    gap = max(0.5, float(spacing_mm))

    prepared: List[Tuple[int, str, trimesh.Trimesh, float, float, float]] = []
    for idx, raw in enumerate(meshes):
        m = _seat_on_bed_origin(raw)
        ext = m.extents
        lbl = labels[idx] if labels and idx < len(labels) else f"Part {idx + 1}"
        prepared.append((idx, lbl, m, float(ext[0]), float(ext[1]), float(ext[2])))

    # Sort descending by largest footprint side (Next-Fit Decreasing Height / Shelf packing)
    prepared.sort(key=lambda item: (max(item[3], item[4]), item[3] * item[4]), reverse=True)

    # Shelf packer with optional 90-degree Z-rotation to minimize shelf height / maximize fit
    cursor_x = 0.0
    cursor_y = 0.0
    shelf_h = 0.0

    placed_meshes: List[trimesh.Trimesh] = []
    placements: List[PartPlacement] = []
    total_footprint_area = 0.0
    all_fit = True

    for idx, lbl, m, w, d, h in prepared:
        rot_deg = 0.0
        pw, pd = w, d

        # Choose orientation (0 or 90 deg) that fits current shelf or minimizes shelf height
        if allow_rotation_90 and abs(w - d) > 1e-3:
            fits_0 = (cursor_x + w <= bed_x + 1e-6)
            fits_90 = (cursor_x + d <= bed_x + 1e-6)
            if (not fits_0 and fits_90) or (fits_0 and fits_90 and w < d and shelf_h == 0.0):
                rot_deg = 90.0
                pw, pd = d, w

        # Start new shelf if needed
        if cursor_x > 0.0 and cursor_x + pw > bed_x + 1e-6:
            cursor_x = 0.0
            cursor_y += shelf_h + gap
            shelf_h = 0.0
            # Re-evaluate 90-deg orientation on fresh shelf
            if allow_rotation_90 and d < w and d <= bed_y and w <= bed_x:
                rot_deg = 0.0
                pw, pd = w, d
            elif allow_rotation_90 and w < d and d <= bed_x:
                rot_deg = 90.0
                pw, pd = d, w

        part_mesh = m.copy()
        if rot_deg != 0.0:
            rot_mat = trimesh.transformations.rotation_matrix(np.radians(rot_deg), [0, 0, 1])
            part_mesh.apply_transform(rot_mat)
            part_mesh = _seat_on_bed_origin(part_mesh)

        fits = (cursor_x + pw <= bed_x + 1e-6) and (cursor_y + pd <= bed_y + 1e-6)
        if not fits:
            all_fit = False

        part_mesh.apply_translation([cursor_x, cursor_y, 0.0])
        placed_meshes.append(part_mesh)
        total_footprint_area += pw * pd

        placements.append(
            PartPlacement(
                index=idx,
                label=lbl,
                x_mm=cursor_x + 0.5 * pw,
                y_mm=cursor_y + 0.5 * pd,
                rotation_z_deg=rot_deg,
                width_mm=pw,
                depth_mm=pd,
                height_mm=h,
                fits_on_plate=fits,
            )
        )

        cursor_x += pw + gap
        shelf_h = max(shelf_h, pd)

    combined = trimesh.util.concatenate(placed_meshes) if len(placed_meshes) > 1 else placed_meshes[0]

    # Center entire packed layout on XY=(0, 0) while preserving Z_min = 0
    if len(combined.vertices) > 0:
        b = combined.bounds
        cx = 0.5 * (float(b[0][0]) + float(b[1][0]))
        cy = 0.5 * (float(b[0][1]) + float(b[1][1]))
        min_z = float(b[0][2])
        combined.apply_translation([-cx, -cy, -min_z])
        for p in placements:
            p.x_mm -= cx
            p.y_mm -= cy

    used_ext = [float(v) for v in combined.extents] if len(combined.vertices) > 0 else [0.0, 0.0, 0.0]
    utilization = min(100.0, (total_footprint_area / max(bed_x * bed_y, 1e-6)) * 100.0)

    res = NestingResult(
        part_count=len(meshes),
        placed_count=len(placed_meshes),
        bed_x_mm=bed_x,
        bed_y_mm=bed_y,
        spacing_mm=gap,
        fits_on_plate=all_fit,
        plate_utilization_pct=utilization,
        used_extents_mm=used_ext,
        placements=placements,
    )
    return combined, res


def _polygon_area_2d(pts: np.ndarray) -> float:
    x = pts[:, 0]
    y = pts[:, 1]
    return 0.5 * float(np.sum(x * np.roll(y, -1) - np.roll(x, -1) * y))


def _point_in_tri_2d(p: np.ndarray, a: np.ndarray, b: np.ndarray, c: np.ndarray) -> bool:
    v0 = c - a
    v1 = b - a
    v2 = p - a
    dot00 = float(np.dot(v0, v0))
    dot01 = float(np.dot(v0, v1))
    dot02 = float(np.dot(v0, v2))
    dot11 = float(np.dot(v1, v1))
    dot12 = float(np.dot(v1, v2))
    denom = dot00 * dot11 - dot01 * dot01
    if abs(denom) < 1e-12:
        return False
    inv = 1.0 / denom
    u = (dot11 * dot02 - dot01 * dot12) * inv
    v = (dot00 * dot12 - dot01 * dot02) * inv
    return (u > 1e-9) and (v > 1e-9) and (u + v < 1.0 - 1e-9)


def _ear_clip_loop(v_indices: List[int], coords_2d: Dict[int, np.ndarray]) -> List[Tuple[int, int, int]]:
    """Pure-NumPy 2D ear-clipping triangulator for a simple CCW polygon loop."""
    poly = list(v_indices)
    if len(poly) < 3:
        return []

    # Ensure CCW winding in 2D
    pts_arr = np.array([coords_2d[i] for i in poly], dtype=np.float64)
    if _polygon_area_2d(pts_arr) < 0:
        poly.reverse()

    tris: List[Tuple[int, int, int]] = []
    guard = len(poly) * len(poly) + 10
    while len(poly) > 3 and guard > 0:
        guard -= 1
        n = len(poly)
        clipped = False
        for i in range(n):
            i_prev = poly[(i - 1) % n]
            i_curr = poly[i]
            i_next = poly[(i + 1) % n]
            a, b, c = coords_2d[i_prev], coords_2d[i_curr], coords_2d[i_next]
            cross = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
            if cross <= 1e-10:
                continue
            # Check no other polygon vertex lies inside triangle (a, b, c)
            contains = False
            for j in range(n):
                idx_j = poly[j]
                if idx_j in (i_prev, i_curr, i_next):
                    continue
                if _point_in_tri_2d(coords_2d[idx_j], a, b, c):
                    contains = True
                    break
            if not contains:
                tris.append((i_prev, i_curr, i_next))
                poly.pop(i)
                clipped = True
                break
        if not clipped:
            # Fallback fan for nearly-collinear vertices
            tris.append((poly[0], poly[1], poly[2]))
            poly.pop(1)

    if len(poly) == 3:
        tris.append((poly[0], poly[1], poly[2]))
    return tris


def _cap_planar_open_mesh(
    sliced: trimesh.Trimesh,
    plane_origin: np.ndarray,
    plane_normal: np.ndarray,
) -> trimesh.Trimesh:
    """Cap open planar boundary loops on a sliced mesh so it becomes watertight."""
    if len(sliced.faces) == 0:
        return sliced

    # Merge any duplicate seam vertices produced by slice_mesh_plane before extracting boundary loops
    sliced = sliced.copy()
    sliced.merge_vertices()
    if len(sliced.faces) == 0:
        return sliced

    # Find directed boundary half-edges (edges appearing in only 1 face)
    faces = np.asarray(sliced.faces, dtype=np.int64)
    half_edges = np.vstack(
        [
            faces[:, [0, 1]],
            faces[:, [1, 2]],
            faces[:, [2, 0]],
        ]
    )
    sorted_edges = np.sort(half_edges, axis=1)
    _, idx, counts = np.unique(sorted_edges, axis=0, return_index=True, return_counts=True)
    boundary_he = half_edges[idx[counts == 1]]
    if len(boundary_he) == 0:
        return sliced

    # Keep boundary edges lying on the cut plane
    verts = np.asarray(sliced.vertices, dtype=np.float64)
    n_unit = plane_normal / max(float(np.linalg.norm(plane_normal)), 1e-12)
    dists = np.abs((verts - plane_origin) @ n_unit)
    tol = max(1e-3, float(np.linalg.norm(sliced.extents)) * 1e-4)

    # Build adjacency map of reversed boundary half-edges (so cap matches shell winding)
    adj: Dict[int, List[int]] = {}
    for u, v in boundary_he:
        if dists[u] <= tol and dists[v] <= tol:
            adj.setdefault(int(v), []).append(int(u))

    # Extract closed vertex loops
    loops: List[List[int]] = []
    visited_edges = set()
    for start_u, nbrs in adj.items():
        for start_v in nbrs:
            if (start_u, start_v) in visited_edges:
                continue
            loop = [start_u]
            curr = start_v
            visited_edges.add((start_u, start_v))
            step_guard = len(boundary_he) + 5
            while curr != start_u and step_guard > 0:
                step_guard -= 1
                loop.append(curr)
                next_candidates = [nv for nv in adj.get(curr, []) if (curr, nv) not in visited_edges]
                if not next_candidates:
                    break
                nxt = next_candidates[0]
                visited_edges.add((curr, nxt))
                curr = nxt
            if curr == start_u and len(loop) >= 3:
                loops.append(loop)

    if not loops:
        return sliced

    # Build orthonormal 2D basis (u_axis, v_axis) on the cut plane
    ref = np.array([1.0, 0.0, 0.0]) if abs(n_unit[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
    u_axis = np.cross(n_unit, ref)
    u_axis /= np.linalg.norm(u_axis)
    v_axis = np.cross(n_unit, u_axis)

    cap_faces: List[Tuple[int, int, int]] = []
    for loop in loops:
        coords_2d = {
            vid: np.array(
                [float(np.dot(verts[vid] - plane_origin, u_axis)), float(np.dot(verts[vid] - plane_origin, v_axis))],
                dtype=np.float64,
            )
            for vid in loop
        }
        tris = _ear_clip_loop(loop, coords_2d)
        for a, b, c in tris:
            tri_n = np.cross(verts[b] - verts[a], verts[c] - verts[a])
            # Cap normal should point in -plane_normal (outward from the kept half)
            if float(np.dot(tri_n, -n_unit)) < 0:
                cap_faces.append((a, c, b))
            else:
                cap_faces.append((a, b, c))

    if not cap_faces:
        return sliced

    all_faces = np.vstack([faces, np.asarray(cap_faces, dtype=np.int64)])
    capped = trimesh.Trimesh(vertices=verts, faces=all_faces, process=True)
    trimesh.repair.fix_normals(capped)
    return capped


def split_mesh_by_plane(
    mesh: trimesh.Trimesh,
    *,
    axis: str = "z",
    ratio: float = 0.5,
) -> Tuple[trimesh.Trimesh, trimesh.Trimesh, SplitResult]:
    """Split a 3D mesh along an axis-aligned plane into two watertight, bed-seated halves."""
    axis_clean = (axis or "z").strip().lower()
    if axis_clean not in {"x", "y", "z"}:
        raise ValueError("axis must be 'x', 'y', or 'z'")
    ratio_clamped = max(0.1, min(0.9, float(ratio)))

    axis_idx = {"x": 0, "y": 1, "z": 2}[axis_clean]
    bounds = mesh.bounds
    cut_coord = float(bounds[0][axis_idx] + ratio_clamped * (bounds[1][axis_idx] - bounds[0][axis_idx]))

    plane_origin = np.zeros(3, dtype=np.float64)
    plane_origin[axis_idx] = cut_coord

    normal_pos = np.zeros(3, dtype=np.float64)
    normal_pos[axis_idx] = 1.0
    normal_neg = -normal_pos

    # Keep half where (p - origin) . normal >= 0
    raw_a = trimesh.intersections.slice_mesh_plane(mesh, normal_neg, plane_origin, cap=False)
    raw_b = trimesh.intersections.slice_mesh_plane(mesh, normal_pos, plane_origin, cap=False)

    if raw_a is None or len(raw_a.faces) == 0 or raw_b is None or len(raw_b.faces) == 0:
        raise ValueError("Cut plane did not divide the mesh into two non-empty halves")

    part_a = _cap_planar_open_mesh(raw_a, plane_origin, normal_neg)
    part_b = _cap_planar_open_mesh(raw_b, plane_origin, normal_pos)

    # Seat both halves cleanly on build plate (Z_min = 0, centered in XY)
    for half in (part_a, part_b):
        if len(half.vertices) > 0:
            hb = half.bounds
            half.apply_translation(
                [-0.5 * (hb[0][0] + hb[1][0]), -0.5 * (hb[0][1] + hb[1][1]), -hb[0][2]]
            )

    res = SplitResult(
        axis=axis_clean,
        ratio=ratio_clamped,
        cut_coordinate_mm=cut_coord,
        part_a_volume_mm3=abs(float(part_a.volume)) if part_a.is_watertight else 0.0,
        part_b_volume_mm3=abs(float(part_b.volume)) if part_b.is_watertight else 0.0,
        part_a_watertight=bool(part_a.is_watertight),
        part_b_watertight=bool(part_b.is_watertight),
        part_a_dimensions_mm=[float(v) for v in part_a.extents],
        part_b_dimensions_mm=[float(v) for v in part_b.extents],
    )
    return part_a, part_b, res
