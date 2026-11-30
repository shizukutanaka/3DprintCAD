"""Dynamic support structure generation for 3D printing."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import trimesh
from scipy.spatial import KDTree
from scipy.spatial.distance import cdist


class SupportType(Enum):
    """Types of support structures."""

    TREE = "tree"
    GRID = "grid"
    CONTOUR = "contour"
    ADAPTIVE = "adaptive"
    MINIMAL = "minimal"


class SupportPattern(Enum):
    """Support pattern styles."""

    LINES = "lines"
    HONEYCOMB = "honeycomb"
    TRIANGULAR = "triangular"
    RECTANGULAR = "rectangular"
    CIRCULAR = "circular"


@dataclass
class SupportSettings:
    """Settings for support generation."""

    support_type: SupportType = SupportType.ADAPTIVE
    pattern: SupportPattern = SupportPattern.HONEYCOMB
    support_angle: float = 45.0  # degrees
    support_density: float = 0.3  # 0.0 to 1.0
    support_spacing: float = 2.0  # mm
    support_thickness: float = 0.8  # mm
    support_overhang: float = 1.0  # mm
    contact_area: float = 0.5  # mm²
    remove_overhang: bool = True
    optimize_for_material: bool = True
    optimize_for_speed: bool = False
    exclude_bed_and_vertical: bool = False


@dataclass
class SupportResult:
    """Result of support generation."""

    success: bool
    support_mesh: Optional[trimesh.Trimesh]
    support_points: List[np.ndarray]
    support_volume: float
    support_area: float
    overhang_area: float
    generation_time: float
    operations_performed: List[str]


class SupportGenerator:
    """Dynamic support structure generator for 3D printing."""

    def __init__(self, settings: SupportSettings = None):
        """
        Initialize the support generator.

        Args:
            settings: Support generation settings
        """
        self.settings = settings or SupportSettings()
        self.logger = logging.getLogger(__name__)

    def generate_supports(self, mesh: trimesh.Trimesh) -> SupportResult:
        """
        Generate support structures for the mesh.

        Args:
            mesh: Input mesh requiring supports

        Returns:
            SupportResult with generated support structures
        """
        start_time = time.time()
        operations_performed = []

        try:
            # If the mesh extends below the build plate (e.g. origin-centered STL),
            # shift a copy onto z=0 so support pillars rest cleanly on the build plate.
            working_mesh = mesh
            if mesh is not None and len(mesh.vertices) > 0 and mesh.bounds is not None:
                min_z = float(mesh.bounds[0][2])
                if min_z < -1e-9:
                    working_mesh = mesh.copy()
                    working_mesh.apply_translation([0.0, 0.0, -min_z])

            # Step 1: Analyze overhangs
            overhang_faces, overhang_normals = self._analyze_overhangs(working_mesh)
            operations_performed.append("overhang_analysis")

            if len(overhang_faces) == 0:
                # No supports needed
                return SupportResult(
                    success=True,
                    support_mesh=None,
                    support_points=[],
                    support_volume=0.0,
                    support_area=0.0,
                    overhang_area=0.0,
                    generation_time=time.time() - start_time,
                    operations_performed=operations_performed,
                )

            # Step 2: Generate support points
            support_points = self._generate_support_points(
                working_mesh, overhang_faces, overhang_normals
            )
            operations_performed.append("support_point_generation")

            # Step 3: Create support structures
            support_mesh = self._create_support_mesh(working_mesh, support_points)
            operations_performed.append("support_mesh_creation")

            # Step 4: Optimize supports if requested
            if self.settings.optimize_for_material or self.settings.optimize_for_speed:
                support_mesh = self._optimize_supports(support_mesh)
                operations_performed.append("support_optimization")

            # Step 5: Calculate metrics
            support_volume = self._calculate_volume(support_mesh) if support_mesh else 0.0
            support_area = self._calculate_area(support_mesh) if support_mesh else 0.0
            overhang_area = sum(working_mesh.area_faces[i] for i in overhang_faces)

            generation_time = time.time() - start_time

            return SupportResult(
                success=True,
                support_mesh=support_mesh,
                support_points=support_points,
                support_volume=support_volume,
                support_area=support_area,
                overhang_area=overhang_area,
                generation_time=generation_time,
                operations_performed=operations_performed,
            )

        except Exception as e:
            self.logger.error(f"Support generation failed: {e}")
            generation_time = time.time() - start_time

            return SupportResult(
                success=False,
                support_mesh=None,
                support_points=[],
                support_volume=0.0,
                support_area=0.0,
                overhang_area=0.0,
                generation_time=generation_time,
                operations_performed=operations_performed,
            )

    def _analyze_overhangs(self, mesh: trimesh.Trimesh) -> Tuple[List[int], List[np.ndarray]]:
        """Analyze mesh for overhangs requiring supports."""
        overhang_faces = []
        overhang_normals = []

        if self.settings.exclude_bed_and_vertical:
            # Strict physical 3D-printing overhang detection:
            # only downward-facing faces steeper than support_angle above the build plate.
            z_threshold = -float(np.sin(np.radians(self.settings.support_angle)))
            bed_z_tolerance = 0.25
            for i, normal in enumerate(mesh.face_normals):
                if float(normal[2]) < z_threshold:
                    face_verts = mesh.vertices[mesh.faces[i]]
                    if float(np.max(face_verts[:, 2])) <= bed_z_tolerance:
                        continue
                    overhang_faces.append(i)
                    overhang_normals.append(normal)
            return overhang_faces, overhang_normals

        # Legacy angle-from-vertical check preserved for backward compatibility
        support_angle_rad = np.radians(self.settings.support_angle)
        for i, normal in enumerate(mesh.face_normals):
            z_component = float(normal[2])
            angle_from_vertical = np.arccos(max(-1.0, min(1.0, z_component)))
            if angle_from_vertical > support_angle_rad:
                overhang_faces.append(i)
                overhang_normals.append(normal)

        return overhang_faces, overhang_normals

    def _generate_support_points(
        self, mesh: trimesh.Trimesh, overhang_faces: List[int], overhang_normals: List[np.ndarray]
    ) -> List[np.ndarray]:
        """Generate support contact points on overhang areas."""
        support_points = []

        for face_idx in overhang_faces:
            face = mesh.faces[face_idx]
            vertices = mesh.vertices[face]

            # Calculate face centroid as support point
            centroid = np.mean(vertices, axis=0)

            # Project point downward to find support contact
            # For now, place support at centroid height minus support thickness
            support_point = centroid.copy()
            support_point[2] = centroid[2] - self.settings.support_thickness

            # Ensure support point is below the overhang
            min_z = min(vertices[:, 2])
            if support_point[2] < min_z - self.settings.support_thickness:
                support_point[2] = min_z - self.settings.support_thickness

            # Never place a support point below the build plate
            # (z=0). Points below the plate made the pillar builder
            # extrude downwards, producing inside-out geometry whose
            # volume was then reported as 0.
            if support_point[2] < 0.0:
                support_point[2] = 0.0

            support_points.append(support_point)

        # Remove duplicate points and cluster nearby points
        if support_points:
            support_points = self._cluster_support_points(support_points)

        return support_points

    def _cluster_support_points(self, points: List[np.ndarray]) -> List[np.ndarray]:
        """Cluster nearby support points to reduce redundancy."""
        if not points:
            return points

        points_array = np.array(points)
        clustered_points = []

        # Simple clustering based on distance threshold
        threshold = self.settings.support_spacing * 0.5

        remaining_indices = list(range(len(points_array)))

        while remaining_indices:
            # Start with first remaining point
            current_idx = remaining_indices[0]
            current_point = points_array[current_idx]

            # Find nearby points
            distances = cdist([current_point], points_array[remaining_indices])
            nearby_indices = [
                remaining_indices[i]
                for i in range(len(distances[0]))
                if distances[0][i] <= threshold
            ]

            # Average nearby points
            cluster_points = points_array[nearby_indices]
            cluster_center = np.mean(cluster_points, axis=0)

            clustered_points.append(cluster_center)

            # Remove processed points
            remaining_indices = [idx for idx in remaining_indices if idx not in nearby_indices]

        return clustered_points

    def _create_support_mesh(
        self, mesh: trimesh.Trimesh, support_points: List[np.ndarray]
    ) -> Optional[trimesh.Trimesh]:
        """Create mesh from support points."""
        if not support_points:
            return None

        # Create support structures based on type
        if self.settings.support_type == SupportType.TREE:
            return self._create_tree_supports(mesh, support_points)
        elif self.settings.support_type == SupportType.GRID:
            return self._create_grid_supports(mesh, support_points)
        elif self.settings.support_type == SupportType.CONTOUR:
            return self._create_contour_supports(mesh, support_points)
        elif self.settings.support_type == SupportType.ADAPTIVE:
            return self._create_adaptive_supports(mesh, support_points)
        else:  # MINIMAL
            return self._create_minimal_supports(mesh, support_points)

    def _create_tree_supports(
        self, mesh: trimesh.Trimesh, support_points: List[np.ndarray]
    ) -> trimesh.Trimesh:
        """Create tree-like support structures."""
        # Collapse points that share an (x, y) axis, keeping only the
        # tallest: a vertical pillar up to the highest contact already
        # contains any shorter pillar on the same axis, and emitting
        # both produced identical cap faces on the shared base ring.
        # Those duplicate faces made the combined mesh non-watertight,
        # so its (real) volume was reported as 0.
        highest_by_axis: Dict[Tuple[float, float], np.ndarray] = {}
        for point in support_points:
            axis = (round(float(point[0]), 6), round(float(point[1]), 6))
            if axis not in highest_by_axis or point[2] > highest_by_axis[axis][2]:
                highest_by_axis[axis] = point
        support_points = list(highest_by_axis.values())

        # Simplified tree support implementation
        support_vertices = []
        support_faces = []

        for i, point in enumerate(support_points):
            # Create vertical support pillar from the build plate
            # (z=0) up to the support point.
            base_z = 0.0
            height = point[2] - base_z

            if height <= 1e-9:
                # Support point rests on the plate itself; a pillar of
                # zero (or negative) height is degenerate, skip it.
                continue

            # Create simple cylindrical support
            radius = self.settings.support_thickness / 2
            segments = 8

            # Base circle vertices
            base_vertices = []
            for j in range(segments):
                angle = 2 * np.pi * j / segments
                x = point[0] + radius * np.cos(angle)
                y = point[1] + radius * np.sin(angle)
                base_vertices.append([x, y, base_z])

            # Top circle vertices
            top_vertices = []
            for j in range(segments):
                angle = 2 * np.pi * j / segments
                x = point[0] + radius * np.cos(angle)
                y = point[1] + radius * np.sin(angle)
                top_vertices.append([x, y, point[2]])

            # Add vertices
            start_idx = len(support_vertices)
            support_vertices.extend(base_vertices)
            support_vertices.extend(top_vertices)

            # Create faces for cylindrical support. Trimesh faces must be
            # triangles: split each side quad into two triangles and build
            # each circular cap as a triangle fan. (Previously quads and
            # octagons were appended as single "faces", producing a ragged
            # face list that trimesh.Trimesh always rejects, so support
            # generation failed for every mesh with overhangs.)
            for j in range(segments):
                next_j = (j + 1) % segments

                # Side faces (two triangles per quad, wound outward)
                support_faces.append(
                    [start_idx + j, start_idx + next_j, start_idx + segments + next_j]
                )
                support_faces.append(
                    [start_idx + j, start_idx + segments + next_j, start_idx + segments + j]
                )

            # Bottom cap (triangle fan, wound downward)
            for k in range(1, segments - 1):
                support_faces.append([start_idx, start_idx + k + 1, start_idx + k])

            # Top cap (triangle fan, wound upward)
            for k in range(1, segments - 1):
                support_faces.append(
                    [start_idx + segments, start_idx + segments + k, start_idx + segments + k + 1]
                )

        if not support_vertices:
            # Every support point rests on the build plate, so no
            # pillar is needed. Return a valid empty mesh instead of
            # letting Trimesh choke on shape-less empty lists.
            return trimesh.Trimesh(
                vertices=np.empty((0, 3)),
                faces=np.empty((0, 3), dtype=np.int64),
            )

        return trimesh.Trimesh(vertices=support_vertices, faces=support_faces)

    def _create_grid_supports(
        self, mesh: trimesh.Trimesh, support_points: List[np.ndarray]
    ) -> trimesh.Trimesh:
        """Create grid-based support structures."""
        # Simplified grid support implementation
        # For now, return tree supports as fallback
        return self._create_tree_supports(mesh, support_points)

    def _create_contour_supports(
        self, mesh: trimesh.Trimesh, support_points: List[np.ndarray]
    ) -> trimesh.Trimesh:
        """Create contour-based support structures."""
        # Simplified contour support implementation
        return self._create_tree_supports(mesh, support_points)

    def _create_adaptive_supports(
        self, mesh: trimesh.Trimesh, support_points: List[np.ndarray]
    ) -> trimesh.Trimesh:
        """Create adaptive support structures based on geometry."""
        # Adaptive supports combine multiple strategies
        return self._create_tree_supports(mesh, support_points)

    def _create_minimal_supports(
        self, mesh: trimesh.Trimesh, support_points: List[np.ndarray]
    ) -> trimesh.Trimesh:
        """Create minimal support structures."""
        # Create only essential supports
        return self._create_tree_supports(mesh, support_points)

    def _optimize_supports(self, support_mesh: trimesh.Trimesh) -> trimesh.Trimesh:
        """Optimize support structures for material or speed."""
        # Basic optimization - decimate if too complex
        if len(support_mesh.faces) > 1000:
            try:
                # Reduce complexity while maintaining structure
                support_mesh = support_mesh.simplify_quadric_decimation(
                    int(len(support_mesh.faces) * 0.7)
                )
            except:
                pass  # Keep original if simplification fails

        return support_mesh

    def _calculate_volume(self, mesh: trimesh.Trimesh) -> float:
        """Calculate mesh volume."""
        return mesh.volume if mesh.is_volume else 0.0

    def _calculate_area(self, mesh: trimesh.Trimesh) -> float:
        """Calculate mesh surface area."""
        return mesh.area


def generate_supports(
    mesh: trimesh.Trimesh,
    support_type: SupportType = SupportType.ADAPTIVE,
    settings: SupportSettings = None,
) -> SupportResult:
    """
    Convenience function for support generation.

    Args:
        mesh: Input mesh requiring supports
        support_type: Type of support structures to generate
        settings: Optional support generation settings

    Returns:
        SupportResult with generated support structures
    """
    if settings is None:
        settings = SupportSettings(support_type=support_type)
    else:
        settings.support_type = support_type

    generator = SupportGenerator(settings)
    return generator.generate_supports(mesh)


@dataclass
class OrientationResult:
    """Result of automatic 3D print build-plate orientation optimization."""

    oriented_mesh: trimesh.Trimesh
    orientation_name: str
    rotation_deg: Tuple[float, float, float]
    before_overhang_area: float
    after_overhang_area: float
    overhang_reduction_pct: float
    before_bed_contact_area: float
    after_bed_contact_area: float
    before_height: float
    after_height: float
    improved: bool


def _evaluate_orientation_metrics(
    mesh: trimesh.Trimesh,
    support_angle: float = 45.0,
) -> Tuple[float, float, float]:
    """Return (overhang_area, bed_contact_area, z_height) for a mesh resting at z_min == 0."""
    if mesh is None or len(mesh.faces) == 0:
        return 0.0, 0.0, 0.0

    z_threshold = -float(np.sin(np.radians(support_angle)))
    bed_tol = 0.25
    overhang_area = 0.0
    bed_contact_area = 0.0
    areas = mesh.area_faces
    normals = mesh.face_normals
    verts = mesh.vertices
    faces = mesh.faces

    for i in range(len(faces)):
        nz = float(normals[i][2])
        if nz < z_threshold:
            face_max_z = float(np.max(verts[faces[i], 2]))
            if face_max_z <= bed_tol:
                if nz < -0.95:
                    bed_contact_area += float(areas[i])
            else:
                overhang_area += float(areas[i])

    z_height = float(mesh.bounds[1][2] - mesh.bounds[0][2]) if mesh.bounds is not None else 0.0
    return overhang_area, bed_contact_area, z_height


def auto_orient_mesh(
    mesh: trimesh.Trimesh,
    support_angle: float = 45.0,
) -> OrientationResult:
    """Evaluate 6 canonical print orientations and pick the one minimizing overhangs."""
    candidates = [
        ("Original", (0.0, 0.0, 0.0)),
        ("Flipped 180° (X)", (180.0, 0.0, 0.0)),
        ("Rotated +90° (X)", (90.0, 0.0, 0.0)),
        ("Rotated -90° (X)", (-90.0, 0.0, 0.0)),
        ("Rotated +90° (Y)", (0.0, 90.0, 0.0)),
        ("Rotated -90° (Y)", (0.0, -90.0, 0.0)),
    ]

    def _prepare(rot_deg: Tuple[float, float, float]) -> trimesh.Trimesh:
        m = mesh.copy()
        rx, ry, rz = rot_deg
        if rx != 0.0:
            m.apply_transform(trimesh.transformations.rotation_matrix(np.radians(rx), [1, 0, 0]))
        if ry != 0.0:
            m.apply_transform(trimesh.transformations.rotation_matrix(np.radians(ry), [0, 1, 0]))
        if rz != 0.0:
            m.apply_transform(trimesh.transformations.rotation_matrix(np.radians(rz), [0, 0, 1]))
        if m.bounds is not None:
            min_z = float(m.bounds[0][2])
            if abs(min_z) > 1e-9:
                m.apply_translation([0.0, 0.0, -min_z])
        return m

    def _score(overhang: float, bed_contact: float, height: float) -> float:
        return overhang * 10.0 - bed_contact * 0.5 + height * 0.1

    base_mesh = _prepare((0.0, 0.0, 0.0))
    before_oh, before_bed, before_h = _evaluate_orientation_metrics(base_mesh, support_angle)
    best_score = _score(before_oh, before_bed, before_h)
    best_name = "Original"
    best_rot = (0.0, 0.0, 0.0)
    best_mesh = base_mesh
    best_metrics = (before_oh, before_bed, before_h)

    for name, rot_deg in candidates[1:]:
        cand_mesh = _prepare(rot_deg)
        oh, bed, h = _evaluate_orientation_metrics(cand_mesh, support_angle)
        score = _score(oh, bed, h)
        if score < best_score - 1e-6:
            best_score = score
            best_name = name
            best_rot = rot_deg
            best_mesh = cand_mesh
            best_metrics = (oh, bed, h)

    after_oh, after_bed, after_h = best_metrics
    if before_oh > 1e-9:
        reduction_pct = max(0.0, min(100.0, (before_oh - after_oh) / before_oh * 100.0))
    else:
        reduction_pct = 0.0

    return OrientationResult(
        oriented_mesh=best_mesh,
        orientation_name=best_name,
        rotation_deg=best_rot,
        before_overhang_area=before_oh,
        after_overhang_area=after_oh,
        overhang_reduction_pct=reduction_pct,
        before_bed_contact_area=before_bed,
        after_bed_contact_area=after_bed,
        before_height=before_h,
        after_height=after_h,
        improved=(best_name != "Original"),
    )
