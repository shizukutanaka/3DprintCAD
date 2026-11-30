"""3D mesh geometry operations: printability heatmap, transforms, and watertight hollowing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np
import trimesh
from scipy import ndimage


@dataclass
class PrintabilityHeatmapResult:
    """Per-face overhang and local wall-thickness analysis for 3D printing."""

    face_count: int
    overhang_threshold_deg: float
    min_wall_threshold_mm: float
    overhang_face_count: int
    overhang_area_mm2: float
    max_overhang_angle_deg: float
    overhang_face_indices: List[int] = field(default_factory=list)
    min_wall_thickness_mm: Optional[float] = None
    mean_wall_thickness_mm: Optional[float] = None
    thin_wall_face_count: int = 0
    thin_wall_face_indices: List[int] = field(default_factory=list)
    printability_score: float = 100.0

    def to_dict(self) -> Dict[str, object]:
        return {
            "face_count": self.face_count,
            "overhang_threshold_deg": self.overhang_threshold_deg,
            "min_wall_threshold_mm": self.min_wall_threshold_mm,
            "overhang_face_count": self.overhang_face_count,
            "overhang_area_mm2": round(self.overhang_area_mm2, 2),
            "max_overhang_angle_deg": round(self.max_overhang_angle_deg, 1),
            "overhang_face_indices": self.overhang_face_indices[:5000],
            "min_wall_thickness_mm": (
                round(self.min_wall_thickness_mm, 3)
                if self.min_wall_thickness_mm is not None
                else None
            ),
            "mean_wall_thickness_mm": (
                round(self.mean_wall_thickness_mm, 3)
                if self.mean_wall_thickness_mm is not None
                else None
            ),
            "thin_wall_face_count": self.thin_wall_face_count,
            "thin_wall_face_indices": self.thin_wall_face_indices[:5000],
            "printability_score": round(self.printability_score, 1),
        }


@dataclass
class HollowResult:
    """Summary of a watertight mesh hollowing operation."""

    original_volume_mm3: float
    hollow_volume_mm3: float
    material_saved_pct: float
    wall_thickness_mm: float
    drain_hole_radius_mm: float
    voxel_pitch_mm: float
    is_watertight: bool
    is_volume: bool

    def to_dict(self) -> Dict[str, object]:
        return {
            "original_volume_mm3": round(self.original_volume_mm3, 2),
            "hollow_volume_mm3": round(self.hollow_volume_mm3, 2),
            "material_saved_pct": round(self.material_saved_pct, 1),
            "wall_thickness_mm": round(self.wall_thickness_mm, 2),
            "drain_hole_radius_mm": round(self.drain_hole_radius_mm, 2),
            "voxel_pitch_mm": round(self.voxel_pitch_mm, 3),
            "is_watertight": self.is_watertight,
            "is_volume": self.is_volume,
        }


def analyze_printability_heatmap(
    mesh: trimesh.Trimesh,
    overhang_threshold_deg: float = 45.0,
    min_wall_mm: float = 1.2,
    max_ray_samples: int = 400,
) -> PrintabilityHeatmapResult:
    """Compute per-face overhang angles and local wall thickness via inward ray-casting."""
    face_count = int(len(mesh.faces))
    if face_count == 0:
        return PrintabilityHeatmapResult(
            face_count=0,
            overhang_threshold_deg=overhang_threshold_deg,
            min_wall_threshold_mm=min_wall_mm,
            overhang_face_count=0,
            overhang_area_mm2=0.0,
            max_overhang_angle_deg=0.0,
        )

    normals = np.asarray(mesh.face_normals, dtype=np.float64)
    centers = np.asarray(mesh.triangles_center, dtype=np.float64)
    areas = np.asarray(mesh.area_faces, dtype=np.float64)
    min_z = float(mesh.bounds[0][2])

    # Overhang angle from vertical: 0 deg = vertical wall, 90 deg = flat horizontal underside
    # Faces pointing downward (nz < 0) and above the build plate require support when angle > threshold
    nz = normals[:, 2]
    downward_mask = (nz < -1e-4) & (centers[:, 2] > min_z + 0.1)
    # angle from vertical = arcsin(|nz|) in degrees
    overhang_angles = np.zeros(face_count, dtype=np.float64)
    if np.any(downward_mask):
        overhang_angles[downward_mask] = np.degrees(
            np.arcsin(np.clip(np.abs(nz[downward_mask]), 0.0, 1.0))
        )

    overhang_mask = downward_mask & (overhang_angles > overhang_threshold_deg)
    overhang_indices = np.flatnonzero(overhang_mask).tolist()
    overhang_area = float(np.sum(areas[overhang_mask])) if overhang_indices else 0.0
    max_overhang_deg = float(np.max(overhang_angles[downward_mask])) if np.any(downward_mask) else 0.0

    # Local wall thickness via inward ray-casting from face centers
    min_wall: Optional[float] = None
    mean_wall: Optional[float] = None
    thin_wall_indices: List[int] = []

    if mesh.is_watertight and face_count > 0:
        bbox_diag = float(np.linalg.norm(mesh.extents))
        eps = max(bbox_diag * 1e-4, 1e-3)
        if face_count <= max_ray_samples:
            sample_idx = np.arange(face_count, dtype=np.int64)
        else:
            sample_idx = np.linspace(0, face_count - 1, max_ray_samples, dtype=np.int64)

        origins = centers[sample_idx] - normals[sample_idx] * eps
        directions = -normals[sample_idx]
        try:
            locations, index_ray, _ = mesh.ray.intersects_location(
                ray_origins=origins,
                ray_directions=directions,
                multiple_hits=False,
            )
            if len(index_ray) > 0:
                dists = np.linalg.norm(locations - origins[index_ray], axis=1) + eps
                valid = dists > (2.0 * eps)
                if np.any(valid):
                    valid_dists = dists[valid]
                    valid_rays = index_ray[valid]
                    min_wall = float(np.min(valid_dists))
                    mean_wall = float(np.mean(valid_dists))
                    thin_mask = valid_dists < float(min_wall_mm)
                    thin_wall_indices = sample_idx[valid_rays[thin_mask]].tolist()
        except Exception:
            pass

    # Composite printability score (0-100)
    total_area = max(float(mesh.area), 1e-6)
    overhang_ratio = min(1.0, overhang_area / total_area)
    score = 100.0
    if not mesh.is_watertight:
        score -= 30.0
    score -= overhang_ratio * 45.0
    if min_wall is not None and min_wall < min_wall_mm:
        score -= min(25.0, ((min_wall_mm - min_wall) / max(min_wall_mm, 1e-3)) * 25.0)
    score = max(0.0, min(100.0, score))

    return PrintabilityHeatmapResult(
        face_count=face_count,
        overhang_threshold_deg=float(overhang_threshold_deg),
        min_wall_threshold_mm=float(min_wall_mm),
        overhang_face_count=len(overhang_indices),
        overhang_area_mm2=overhang_area,
        max_overhang_angle_deg=max_overhang_deg,
        overhang_face_indices=overhang_indices,
        min_wall_thickness_mm=min_wall,
        mean_wall_thickness_mm=mean_wall,
        thin_wall_face_count=len(thin_wall_indices),
        thin_wall_face_indices=thin_wall_indices,
        printability_score=score,
    )


def transform_mesh(
    mesh: trimesh.Trimesh,
    *,
    scale_xyz: Optional[Tuple[float, float, float]] = None,
    target_max_dim_mm: Optional[float] = None,
    rotate_deg_xyz: Optional[Tuple[float, float, float]] = None,
    mirror_axis: Optional[str] = None,
    center_on_bed: bool = True,
) -> trimesh.Trimesh:
    """Scale, rotate, mirror, and seat a 3D mesh cleanly on the build plate (Z >= 0)."""
    out = mesh.copy()

    # 1. Scale
    if target_max_dim_mm is not None and target_max_dim_mm > 0:
        max_ext = float(np.max(out.extents))
        if max_ext > 1e-6:
            factor = float(target_max_dim_mm) / max_ext
            out.apply_scale(factor)
    elif scale_xyz is not None:
        sx, sy, sz = (max(0.05, min(100.0, float(v))) for v in scale_xyz)
        scale_mat = np.diag([sx, sy, sz, 1.0])
        out.apply_transform(scale_mat)

    # 2. Rotate (Euler XYZ in degrees around centroid)
    if rotate_deg_xyz is not None:
        rx, ry, rz = (np.radians(float(a)) for a in rotate_deg_xyz)
        if abs(rx) > 1e-9 or abs(ry) > 1e-9 or abs(rz) > 1e-9:
            center = out.centroid.copy()
            out.apply_translation(-center)
            rot_mat = trimesh.transformations.euler_matrix(rx, ry, rz, axes="sxyz")
            out.apply_transform(rot_mat)
            out.apply_translation(center)

    # 3. Mirror (invert face winding so volume remains positive & watertight)
    if mirror_axis and mirror_axis.lower() in {"x", "y", "z"}:
        axis_idx = {"x": 0, "y": 1, "z": 2}[mirror_axis.lower()]
        diag = [1.0, 1.0, 1.0, 1.0]
        diag[axis_idx] = -1.0
        out.apply_transform(np.diag(diag))
        out.invert()
        trimesh.repair.fix_normals(out)

    # 4. Seat on build plate (Z_min = 0, centered in XY)
    if center_on_bed and len(out.vertices) > 0:
        bounds = out.bounds
        cx = 0.5 * (bounds[0][0] + bounds[1][0])
        cy = 0.5 * (bounds[0][1] + bounds[1][1])
        min_z = bounds[0][2]
        out.apply_translation([-cx, -cy, -min_z])

    return out


def _eliminate_voxel_pinch_edges(grid: np.ndarray) -> np.ndarray:
    """Fill 2x2 diagonal checkerboard pinch configurations so the voxel surface is manifold."""
    g = grid.copy()
    for _ in range(4):
        changed = False
        # XY slices
        a = g[:-1, :-1, :]
        b = g[1:, :-1, :]
        c = g[:-1, 1:, :]
        d = g[1:, 1:, :]
        pinch1 = a & d & (~b) & (~c)
        pinch2 = b & c & (~a) & (~d)
        if np.any(pinch1):
            g[1:, :-1, :][pinch1] = True
            changed = True
        if np.any(pinch2):
            g[:-1, :-1, :][pinch2] = True
            changed = True

        # XZ slices
        a = g[:-1, :, :-1]
        b = g[1:, :, :-1]
        c = g[:-1, :, 1:]
        d = g[1:, :, 1:]
        pinch1 = a & d & (~b) & (~c)
        pinch2 = b & c & (~a) & (~d)
        if np.any(pinch1):
            g[1:, :, :-1][pinch1] = True
            changed = True
        if np.any(pinch2):
            g[:-1, :, :-1][pinch2] = True
            changed = True

        # YZ slices
        a = g[:, :-1, :-1]
        b = g[:, 1:, :-1]
        c = g[:, :-1, 1:]
        d = g[:, 1:, 1:]
        pinch1 = a & d & (~b) & (~c)
        pinch2 = b & c & (~a) & (~d)
        if np.any(pinch1):
            g[:, 1:, :-1][pinch1] = True
            changed = True
        if np.any(pinch2):
            g[:, :-1, :-1][pinch2] = True
            changed = True

        if not changed:
            break
    return g


def _voxels_to_watertight_mesh(
    grid: np.ndarray,
    origin: np.ndarray,
    pitch: float,
) -> trimesh.Trimesh:
    """Extract an exact watertight outward-oriented triangle mesh from a 3D boolean voxel grid."""
    clean_grid = _eliminate_voxel_pinch_edges(grid)
    nx, ny, nz = clean_grid.shape

    # Pad grid by 1 empty voxel on all 6 faces for neighbor lookup
    padded = np.pad(clean_grid, 1, mode="constant", constant_values=False)

    # Node coordinates on regular (nx+1, ny+1, nz+1) lattice
    xs = origin[0] + np.arange(nx + 1, dtype=np.float64) * pitch
    ys = origin[1] + np.arange(ny + 1, dtype=np.float64) * pitch
    zs = origin[2] + np.arange(nz + 1, dtype=np.float64) * pitch
    gx, gy, gz = np.meshgrid(xs, ys, zs, indexing="ij")
    nodes = np.column_stack([gx.ravel(), gy.ravel(), gz.ravel()])

    stride_x = (ny + 1) * (nz + 1)
    stride_y = nz + 1

    def nid(ix: np.ndarray, iy: np.ndarray, iz: np.ndarray) -> np.ndarray:
        return ix * stride_x + iy * stride_y + iz

    faces_list: List[np.ndarray] = []

    # 6 face directions with outward-facing CCW winding
    # -X face (normal -X): exposed where grid[i,j,k] & ~padded[i, j+1, k+1]
    for mask, quad_offsets in [
        (
            clean_grid & ~padded[:-2, 1:-1, 1:-1],
            [(0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0)],
        ),
        (
            clean_grid & ~padded[2:, 1:-1, 1:-1],
            [(1, 0, 0), (1, 1, 0), (1, 1, 1), (1, 0, 1)],
        ),
        (
            clean_grid & ~padded[1:-1, :-2, 1:-1],
            [(0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1)],
        ),
        (
            clean_grid & ~padded[1:-1, 2:, 1:-1],
            [(0, 1, 0), (0, 1, 1), (1, 1, 1), (1, 1, 0)],
        ),
        (
            clean_grid & ~padded[1:-1, 1:-1, :-2],
            [(0, 0, 0), (0, 1, 0), (1, 1, 0), (1, 0, 0)],
        ),
        (
            clean_grid & ~padded[1:-1, 1:-1, 2:],
            [(0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)],
        ),
    ]:
        ii, jj, kk = np.nonzero(mask)
        if len(ii) == 0:
            continue
        v0 = nid(ii + quad_offsets[0][0], jj + quad_offsets[0][1], kk + quad_offsets[0][2])
        v1 = nid(ii + quad_offsets[1][0], jj + quad_offsets[1][1], kk + quad_offsets[1][2])
        v2 = nid(ii + quad_offsets[2][0], jj + quad_offsets[2][1], kk + quad_offsets[2][2])
        v3 = nid(ii + quad_offsets[3][0], jj + quad_offsets[3][1], kk + quad_offsets[3][2])
        faces_list.append(np.column_stack([v0, v1, v2]))
        faces_list.append(np.column_stack([v0, v2, v3]))

    if not faces_list:
        return trimesh.Trimesh()

    faces_arr = np.vstack(faces_list)
    used, inv = np.unique(faces_arr, return_inverse=True)
    compact_verts = nodes[used]
    compact_faces = inv.reshape(-1, 3)

    mesh = trimesh.Trimesh(vertices=compact_verts, faces=compact_faces, process=True)
    trimesh.repair.fix_normals(mesh)
    return mesh


def hollow_mesh(
    mesh: trimesh.Trimesh,
    wall_thickness_mm: float = 2.0,
    drain_hole_radius_mm: float = 0.0,
    pitch_mm: Optional[float] = None,
) -> Tuple[trimesh.Trimesh, HollowResult]:
    """Hollow a closed 3D mesh to a specified wall thickness with optional bottom drain hole."""
    wall_thickness_mm = max(0.5, min(20.0, float(wall_thickness_mm)))
    drain_hole_radius_mm = max(0.0, min(25.0, float(drain_hole_radius_mm)))

    extents = np.asarray(mesh.extents, dtype=np.float64)
    max_ext = float(np.max(extents))
    min_ext = float(np.min(extents))
    orig_vol = abs(float(mesh.volume)) if mesh.is_watertight else float(np.prod(extents))

    # Choose voxel pitch so resolution is fast (<= 48 voxels on longest axis) and captures wall thickness
    if pitch_mm is None or pitch_mm <= 0:
        target_pitch = min(wall_thickness_mm / 2.0, max_ext / 28.0)
        pitch = max(max_ext / 48.0, min(target_pitch, min_ext / 6.0))
    else:
        pitch = float(pitch_mm)
    pitch = max(0.25, pitch)

    vox = mesh.voxelized(pitch=pitch).fill()
    solid = np.asarray(vox.matrix, dtype=bool)
    if solid.size == 0 or not np.any(solid):
        raise ValueError("Mesh could not be voxelized for hollowing")

    # Pad by 1 empty voxel so distance_transform_edt measures distance to all 6 exterior sides
    padded = np.pad(solid, 1, mode="constant", constant_values=False)
    dist_mm = ndimage.distance_transform_edt(padded)[1:-1, 1:-1, 1:-1] * pitch

    # Keep outer shell voxels within wall_thickness_mm of the surface
    shell = solid & (dist_mm <= wall_thickness_mm + 0.25 * pitch)

    # Optional bottom drain hole connecting the interior cavity to the outside
    if drain_hole_radius_mm > 0.0:
        solid_coords = np.argwhere(solid)
        cx_idx = float(np.mean(solid_coords[:, 0]))
        cy_idx = float(np.mean(solid_coords[:, 1]))
        z_min_idx = int(np.min(solid_coords[:, 2]))
        z_cut_top = min(shell.shape[2], z_min_idx + int(np.ceil((wall_thickness_mm + 2.0 * pitch) / pitch)))

        nx, ny, _ = shell.shape
        ii, jj = np.meshgrid(np.arange(nx), np.arange(ny), indexing="ij")
        r_vox = drain_hole_radius_mm / pitch
        hole_xy = ((ii - cx_idx) ** 2 + (jj - cy_idx) ** 2) <= (r_vox ** 2)
        shell[hole_xy, z_min_idx:z_cut_top] = False

    # Origin of voxel (0,0,0) corner in world coordinates
    vox_origin = np.asarray(vox.transform[:3, 3], dtype=np.float64) - 0.5 * pitch
    hollowed = _voxels_to_watertight_mesh(shell, vox_origin, pitch)

    # Seat cleanly on build plate (Z >= 0)
    if len(hollowed.vertices) > 0:
        bounds = hollowed.bounds
        hollowed.apply_translation([0.0, 0.0, -float(bounds[0][2])])

    hollow_vol = abs(float(hollowed.volume)) if hollowed.is_watertight else float(np.sum(shell)) * (pitch ** 3)
    saved_pct = max(0.0, min(99.9, (1.0 - hollow_vol / max(orig_vol, 1e-6)) * 100.0))

    result = HollowResult(
        original_volume_mm3=orig_vol,
        hollow_volume_mm3=hollow_vol,
        material_saved_pct=saved_pct,
        wall_thickness_mm=wall_thickness_mm,
        drain_hole_radius_mm=drain_hole_radius_mm,
        voxel_pitch_mm=pitch,
        is_watertight=bool(hollowed.is_watertight),
        is_volume=bool(hollowed.is_volume),
    )
    return hollowed, result
