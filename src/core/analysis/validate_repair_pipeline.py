"""Deterministic validate-then-repair pipeline with explicit geometry diffs."""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import trimesh

from .mesh_repair import MeshRepairer, MeshRepairSummary, RepairOperation
from .mesh_validator import MeshValidationResult, MeshValidationSettings, validate_mesh


CANONICAL_PREPARATION_OPERATIONS: Tuple[RepairOperation, ...] = (
    RepairOperation.REMOVE_DUPLICATES,
    RepairOperation.MERGE_VERTICES,
    RepairOperation.REMOVE_DEGENERATE,
)

TERMINAL_OPERATIONS: Tuple[RepairOperation, ...] = (RepairOperation.FIX_NORMALS,)

ISSUE_REPAIR_MAPPING: Dict[str, Tuple[RepairOperation, ...]] = {
    "GEOM_WATERTIGHT": (RepairOperation.FILL_HOLES,),
    "GEOM_VOLUME": (RepairOperation.FILL_HOLES,),
    "GEOM_WINDING": (RepairOperation.FIX_WINDING,),
    "GEOM_SELF_INTERSECTION": (
        RepairOperation.REMOVE_NOISE,
        RepairOperation.SMOOTH_SURFACE,
    ),
    "GEOM_WALL_THICKNESS": (RepairOperation.THICKEN_WALLS,),
    "MANIFOLD_NON_MANIFOLD_EDGES": (RepairOperation.MERGE_VERTICES,),
    "MANIFOLD_BOUNDARY_EDGES": (RepairOperation.FILL_HOLES,),
    "MANIFOLD_DEGENERATE_FACES": (RepairOperation.REMOVE_DEGENERATE,),
    "MANIFOLD_ZERO_AREA_FACES": (RepairOperation.REMOVE_DEGENERATE,),
    "MANIFOLD_DUPLICATE_FACES": (RepairOperation.REMOVE_DUPLICATES,),
    "MANIFOLD_DUPLICATE_VERTICES": (RepairOperation.MERGE_VERTICES,),
    "MANIFOLD_INWARD_NORMALS": (RepairOperation.FIX_WINDING,),
    "MANIFOLD_INCONSISTENT_WINDING": (RepairOperation.FIX_WINDING,),
    "MANIFOLD_OPPOSING_NORMALS": (RepairOperation.FIX_WINDING,),
    "WATERTIGHT_NOT_CLOSED": (RepairOperation.FILL_HOLES,),
    "WATERTIGHT_OPEN_BOUNDARIES": (RepairOperation.FILL_HOLES,),
    "WATERTIGHT_LARGE_HOLE": (RepairOperation.FILL_HOLES,),
    "WATERTIGHT_HOLES_DETECTED": (RepairOperation.FILL_HOLES,),
    "WATERTIGHT_GAPS_DETECTED": (RepairOperation.FILL_HOLES,),
    "WATERTIGHT_NOT_VOLUME": (RepairOperation.FILL_HOLES,),
    "WATERTIGHT_INCONSISTENT_WINDING": (RepairOperation.FIX_WINDING,),
    "WATERTIGHT_INCONSISTENT_NORMALS": (RepairOperation.FIX_WINDING,),
    "WATERTIGHT_ZERO_NORMALS": (RepairOperation.FIX_WINDING,),
    "WATERTIGHT_NEGATIVE_VOLUME": (RepairOperation.FIX_WINDING,),
    "WATERTIGHT_THIN_SHELL": (RepairOperation.THICKEN_WALLS,),
    "non_manifold_edges": (RepairOperation.MERGE_VERTICES,),
    "degenerate_faces": (RepairOperation.REMOVE_DEGENERATE,),
    "duplicate_vertices": (RepairOperation.MERGE_VERTICES,),
    "inverted_normals": (RepairOperation.FIX_WINDING,),
}

STRUCTURAL_OPERATION_ORDER: Tuple[RepairOperation, ...] = (
    RepairOperation.FILL_HOLES,
    RepairOperation.FIX_WINDING,
    RepairOperation.REMOVE_NOISE,
    RepairOperation.SMOOTH_SURFACE,
    RepairOperation.THICKEN_WALLS,
)


@dataclass(frozen=True)
class MeshGeometrySnapshot:
    """Measurable geometry state at one point in the repair pipeline."""

    vertex_count: int
    face_count: int
    edge_count: int
    component_count: int
    surface_area_mm2: float
    volume_mm3: Optional[float]
    signed_volume_mm3: Optional[float]
    volume_measurement: str
    bounding_box_mm: List[float]
    bounding_box_min_mm: List[float]
    bounding_box_max_mm: List[float]
    bounding_box_diagonal_mm: float
    watertight: bool
    winding_consistent: bool
    is_volume: bool
    vertex_coordinates_sha256: str
    face_topology_sha256: str
    geometry_sha256: str

    @classmethod
    def from_mesh(cls, mesh: trimesh.Trimesh) -> "MeshGeometrySnapshot":
        vertices = np.asarray(getattr(mesh, "vertices", np.empty((0, 3))))
        faces = np.asarray(getattr(mesh, "faces", np.empty((0, 3), dtype=np.int64)))

        surface_area = _finite_float(getattr(mesh, "area", 0.0)) or 0.0
        is_volume = bool(getattr(mesh, "is_volume", False))
        signed_volume = _finite_float(_safe_volume(mesh))
        volume = abs(signed_volume) if is_volume and signed_volume is not None else None

        bounds = getattr(mesh, "bounds", None)
        if bounds is not None and np.asarray(bounds).shape == (2, 3) and np.isfinite(bounds).all():
            bounds_array = np.asarray(bounds, dtype=float)
            bbox_min = [float(v) for v in bounds_array[0]]
            bbox_max = [float(v) for v in bounds_array[1]]
            extents = [float(v) for v in bounds_array[1] - bounds_array[0]]
        else:
            bbox_min = [0.0, 0.0, 0.0]
            bbox_max = [0.0, 0.0, 0.0]
            extents = [0.0, 0.0, 0.0]

        try:
            components = mesh.split(only_watertight=False)
            component_count = len(components) if components is not None else 0
        except Exception:
            component_count = 0

        vertex_hash = _array_sha256(vertices)
        face_hash = _array_sha256(faces)
        geometry_hash = hashlib.sha256((vertex_hash + face_hash).encode("ascii")).hexdigest()

        return cls(
            vertex_count=int(len(vertices)),
            face_count=int(len(faces)),
            edge_count=int(len(getattr(mesh, "edges", []))),
            component_count=component_count,
            surface_area_mm2=surface_area,
            volume_mm3=volume,
            signed_volume_mm3=signed_volume,
            volume_measurement="closed_volume" if volume is not None else "unreliable_open_mesh",
            bounding_box_mm=extents,
            bounding_box_min_mm=bbox_min,
            bounding_box_max_mm=bbox_max,
            bounding_box_diagonal_mm=float(np.linalg.norm(extents)),
            watertight=bool(getattr(mesh, "is_watertight", False)),
            winding_consistent=bool(getattr(mesh, "is_winding_consistent", False)),
            is_volume=is_volume,
            vertex_coordinates_sha256=vertex_hash,
            face_topology_sha256=face_hash,
            geometry_sha256=geometry_hash,
        )

    def as_dict(self) -> Dict[str, Any]:
        return {
            "vertex_count": self.vertex_count,
            "face_count": self.face_count,
            "edge_count": self.edge_count,
            "component_count": self.component_count,
            "surface_area_mm2": self.surface_area_mm2,
            "volume_mm3": self.volume_mm3,
            "signed_volume_mm3": self.signed_volume_mm3,
            "volume_measurement": self.volume_measurement,
            "bounding_box_mm": list(self.bounding_box_mm),
            "bounding_box_min_mm": list(self.bounding_box_min_mm),
            "bounding_box_max_mm": list(self.bounding_box_max_mm),
            "bounding_box_diagonal_mm": self.bounding_box_diagonal_mm,
            "watertight": self.watertight,
            "winding_consistent": self.winding_consistent,
            "is_volume": self.is_volume,
            "vertex_coordinates_sha256": self.vertex_coordinates_sha256,
            "face_topology_sha256": self.face_topology_sha256,
            "geometry_sha256": self.geometry_sha256,
        }


@dataclass(frozen=True)
class MeshGeometryDiff:
    """Structured before/after difference for a repair run."""

    before: MeshGeometrySnapshot
    after: MeshGeometrySnapshot
    delta: Dict[str, Any]
    state_transitions: Dict[str, Dict[str, bool]]
    changed_metrics: List[str]
    representation_changed: bool
    shape_changed: bool
    mean_shape_deviation_mm: Optional[float]
    max_shape_deviation_mm: Optional[float]
    tolerance_mm: float

    def as_dict(self) -> Dict[str, Any]:
        return {
            "before": self.before.as_dict(),
            "after": self.after.as_dict(),
            "delta": self.delta,
            "state_transitions": self.state_transitions,
            "changed_metrics": list(self.changed_metrics),
            "representation_changed": self.representation_changed,
            "shape_changed": self.shape_changed,
            "mean_shape_deviation_mm": self.mean_shape_deviation_mm,
            "max_shape_deviation_mm": self.max_shape_deviation_mm,
            "tolerance_mm": self.tolerance_mm,
        }

    def format_summary(self) -> str:
        lines = [
            "Repair geometry diff:",
            (
                f"  vertices: {self.before.vertex_count} -> {self.after.vertex_count} "
                f"(delta {self.delta['vertex_count']:+d})"
            ),
            (
                f"  faces: {self.before.face_count} -> {self.after.face_count} "
                f"(delta {self.delta['face_count']:+d})"
            ),
            f"  watertight: {self.before.watertight} -> {self.after.watertight}",
            f"  bounding box mm: {self.before.bounding_box_mm} -> {self.after.bounding_box_mm}",
            (
                f"  surface area mm²: {self.before.surface_area_mm2:.6g} "
                f"-> {self.after.surface_area_mm2:.6g}"
            ),
        ]
        if self.before.volume_mm3 is not None and self.after.volume_mm3 is not None:
            lines.append(
                f"  volume mm³: {self.before.volume_mm3:.6g} -> {self.after.volume_mm3:.6g}"
            )
        else:
            lines.append(
                (
                    "  volume mm³: reliable closed-volume measurement unavailable "
                    "before or after repair"
                )
            )
        if self.max_shape_deviation_mm is not None:
            lines.append(
                (
                    f"  vertex-cloud deviation mm: mean={self.mean_shape_deviation_mm:.6g}, "
                    f"max={self.max_shape_deviation_mm:.6g}"
                )
            )
        lines.append(f"  shape changed: {self.shape_changed}")
        return "\n".join(lines)


@dataclass
class ValidationRepairPipelineResult:
    """Complete result of the ordered validate→repair→revalidate pipeline."""

    original_mesh: trimesh.Trimesh
    repaired_mesh: trimesh.Trimesh
    initial_validation: MeshValidationResult
    final_validation: MeshValidationResult
    repair_summary: MeshRepairSummary
    repair_plan: List[RepairOperation]
    geometry_diff: MeshGeometryDiff
    unrepairable_issue_codes: List[str] = field(default_factory=list)
    issue_operation_mapping: Dict[str, List[RepairOperation]] = field(default_factory=dict)

    @property
    def success(self) -> bool:
        return self.final_validation.success

    def as_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "repair_plan": [operation.value for operation in self.repair_plan],
            "unrepairable_issue_codes": list(self.unrepairable_issue_codes),
            "issue_operation_mapping": {
                code: [operation.value for operation in operations]
                for code, operations in self.issue_operation_mapping.items()
            },
            "initial_validation": self.initial_validation.to_dict(),
            "final_validation": self.final_validation.to_dict(),
            "repair_summary": {
                "original_mesh_stats": dict(self.repair_summary.original_mesh_stats),
                "final_mesh_stats": dict(self.repair_summary.final_mesh_stats),
                "operations_performed": [
                    {
                        "operation": operation.operation.value,
                        "success": operation.success,
                        "message": operation.message,
                        "vertices_before": operation.vertices_before,
                        "vertices_after": operation.vertices_after,
                        "faces_before": operation.faces_before,
                        "faces_after": operation.faces_after,
                    }
                    for operation in self.repair_summary.operations_performed
                ],
                "issues_fixed": list(self.repair_summary.issues_fixed),
                "remaining_issues": list(self.repair_summary.remaining_issues),
                "repair_success": self.repair_summary.repair_success,
            },
            "geometry_diff": self.geometry_diff.as_dict(),
        }

    def to_dict(self) -> Dict[str, Any]:
        return self.as_dict()

    def to_json(self, **json_kwargs: Any) -> str:
        kwargs = {"sort_keys": True}
        kwargs.update(json_kwargs)
        return json.dumps(self.as_dict(), **kwargs)


def _finite_float(value: Any) -> Optional[float]:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _safe_volume(mesh: trimesh.Trimesh) -> Optional[float]:
    try:
        return float(mesh.volume)
    except Exception:
        return None


def _array_sha256(array: np.ndarray) -> str:
    contiguous = np.ascontiguousarray(array)
    digest = hashlib.sha256()
    digest.update(str(contiguous.shape).encode("ascii"))
    digest.update(contiguous.dtype.str.encode("ascii"))
    digest.update(contiguous.tobytes())
    return digest.hexdigest()


def _deduplicate_operations(operations: Iterable[RepairOperation]) -> List[RepairOperation]:
    seen = set()
    result = []
    for operation in operations:
        if operation not in seen:
            seen.add(operation)
            result.append(operation)
    return result


def create_repair_plan(
    validation_result: Optional[MeshValidationResult], *, aggressive: bool = False
) -> List[RepairOperation]:
    """Create the deterministic repair operation sequence for validation findings."""
    requested = set()

    if validation_result is None:
        requested.update((RepairOperation.FILL_HOLES, RepairOperation.FIX_WINDING))
    else:
        issue_codes = {issue.code for issue in validation_result.issues}
        for code in issue_codes:
            for operation in ISSUE_REPAIR_MAPPING.get(code, ()):
                if operation == RepairOperation.THICKEN_WALLS and not aggressive:
                    continue
                requested.add(operation)

    structural = [operation for operation in STRUCTURAL_OPERATION_ORDER if operation in requested]
    return _deduplicate_operations(
        list(CANONICAL_PREPARATION_OPERATIONS) + structural + list(TERMINAL_OPERATIONS)
    )


def map_validation_issues_to_operations(
    validation_result: MeshValidationResult, *, aggressive: bool = False
) -> Dict[str, List[RepairOperation]]:
    mapping: Dict[str, List[RepairOperation]] = {}
    for code in sorted({issue.code for issue in validation_result.issues}):
        operations = []
        for operation in ISSUE_REPAIR_MAPPING.get(code, ()):
            if operation == RepairOperation.THICKEN_WALLS and not aggressive:
                continue
            operations.append(operation)
        if operations:
            mapping[code] = operations
    return mapping


def repairable_issue_codes(
    validation_result: MeshValidationResult, *, aggressive: bool = False
) -> List[str]:
    codes = []
    for issue in validation_result.issues:
        operations = ISSUE_REPAIR_MAPPING.get(issue.code, ())
        if operations and (aggressive or RepairOperation.THICKEN_WALLS not in operations):
            codes.append(issue.code)
    return sorted(set(codes))


def unrepairable_issue_codes(
    validation_result: MeshValidationResult, *, aggressive: bool = False
) -> List[str]:
    repairable = set(repairable_issue_codes(validation_result, aggressive=aggressive))
    return sorted({issue.code for issue in validation_result.issues} - repairable)


def _centered_vertices(vertices: np.ndarray) -> np.ndarray:
    array = np.asarray(vertices, dtype=float)
    if array.size == 0:
        return np.empty((0, 3), dtype=float)
    return array - np.mean(array, axis=0)


def _point_cloud_deviation(
    before_vertices: np.ndarray, after_vertices: np.ndarray
) -> Tuple[Optional[float], Optional[float]]:
    before = _centered_vertices(before_vertices)
    after = _centered_vertices(after_vertices)
    if len(before) == 0 or len(after) == 0:
        return None, None

    from scipy.spatial import cKDTree

    before_to_after = cKDTree(after).query(before, k=1)[0]
    after_to_before = cKDTree(before).query(after, k=1)[0]
    distances = np.concatenate([before_to_after, after_to_before])
    return float(np.mean(distances)), float(np.max(distances))


def _numeric_delta(before: Optional[float], after: Optional[float]) -> Optional[float]:
    if before is None or after is None:
        return None
    return after - before


def compare_mesh_geometry(
    before_mesh: trimesh.Trimesh,
    after_mesh: trimesh.Trimesh,
    *,
    tolerance_mm: float = 1e-7,
) -> MeshGeometryDiff:
    before = MeshGeometrySnapshot.from_mesh(before_mesh)
    after = MeshGeometrySnapshot.from_mesh(after_mesh)
    return compare_geometry_snapshots(
        before,
        after,
        before_vertices=np.asarray(before_mesh.vertices, dtype=float),
        after_vertices=np.asarray(after_mesh.vertices, dtype=float),
        tolerance_mm=tolerance_mm,
    )


def compare_geometry_snapshots(
    before: MeshGeometrySnapshot,
    after: MeshGeometrySnapshot,
    *,
    before_vertices: np.ndarray,
    after_vertices: np.ndarray,
    tolerance_mm: float = 1e-7,
) -> MeshGeometryDiff:
    mean_deviation, max_deviation = _point_cloud_deviation(before_vertices, after_vertices)

    bbox_delta = [
        after_value - before_value
        for before_value, after_value in zip(before.bounding_box_mm, after.bounding_box_mm)
    ]
    bbox_min_delta = [
        after_value - before_value
        for before_value, after_value in zip(before.bounding_box_min_mm, after.bounding_box_min_mm)
    ]
    bbox_max_delta = [
        after_value - before_value
        for before_value, after_value in zip(before.bounding_box_max_mm, after.bounding_box_max_mm)
    ]

    delta: Dict[str, Any] = {
        "vertex_count": after.vertex_count - before.vertex_count,
        "face_count": after.face_count - before.face_count,
        "edge_count": after.edge_count - before.edge_count,
        "component_count": after.component_count - before.component_count,
        "surface_area_mm2": after.surface_area_mm2 - before.surface_area_mm2,
        "volume_mm3": _numeric_delta(before.volume_mm3, after.volume_mm3),
        "signed_volume_mm3": _numeric_delta(before.signed_volume_mm3, after.signed_volume_mm3),
        "bounding_box_mm": bbox_delta,
        "bounding_box_min_mm": bbox_min_delta,
        "bounding_box_max_mm": bbox_max_delta,
        "bounding_box_diagonal_mm": (
            after.bounding_box_diagonal_mm - before.bounding_box_diagonal_mm
        ),
        "mean_shape_deviation_mm": mean_deviation,
        "max_shape_deviation_mm": max_deviation,
    }

    state_transitions = {
        "watertight": {"before": before.watertight, "after": after.watertight},
        "winding_consistent": {
            "before": before.winding_consistent,
            "after": after.winding_consistent,
        },
        "is_volume": {"before": before.is_volume, "after": after.is_volume},
    }

    linear_tolerance = max(float(tolerance_mm), 0.0)
    area_tolerance = linear_tolerance * linear_tolerance
    volume_tolerance = area_tolerance * linear_tolerance

    numeric_change_checks = {
        "surface_area_mm2": abs(delta["surface_area_mm2"]) > area_tolerance,
        "bounding_box_mm": any(abs(value) > linear_tolerance for value in bbox_delta),
        "bounding_box_diagonal_mm": abs(delta["bounding_box_diagonal_mm"]) > linear_tolerance,
        "point_cloud_deviation_mm": (
            max_deviation is not None and max_deviation > linear_tolerance
        ),
    }
    if delta["volume_mm3"] is not None:
        numeric_change_checks["volume_mm3"] = abs(delta["volume_mm3"]) > volume_tolerance

    shape_changed = any(numeric_change_checks.values())
    representation_changed = before.geometry_sha256 != after.geometry_sha256

    changed_metrics = []
    for key in ("vertex_count", "face_count", "edge_count", "component_count"):
        if delta[key] != 0:
            changed_metrics.append(key)
    for key, changed in numeric_change_checks.items():
        if changed:
            changed_metrics.append(key)
    for key, transition in state_transitions.items():
        if transition["before"] != transition["after"]:
            changed_metrics.append(key)
    if representation_changed:
        changed_metrics.append("geometry_sha256")

    return MeshGeometryDiff(
        before=before,
        after=after,
        delta=delta,
        state_transitions=state_transitions,
        changed_metrics=changed_metrics,
        representation_changed=representation_changed,
        shape_changed=shape_changed,
        mean_shape_deviation_mm=mean_deviation,
        max_shape_deviation_mm=max_deviation,
        tolerance_mm=linear_tolerance,
    )


def validate_and_repair_mesh(
    mesh: trimesh.Trimesh,
    *,
    settings: Optional[MeshValidationSettings] = None,
    source_path: Optional[Path] = None,
    aggressive: bool = False,
    tolerance_mm: float = 1e-7,
) -> ValidationRepairPipelineResult:
    """Validate, repair according to the fixed issue-driven order, then revalidate."""
    before_snapshot = MeshGeometrySnapshot.from_mesh(mesh)
    before_vertices = np.array(mesh.vertices, copy=True)

    initial_validation = validate_mesh(mesh, settings=settings, source_path=source_path)
    plan = create_repair_plan(initial_validation, aggressive=aggressive)

    repairer = MeshRepairer(aggressive_repair=aggressive)
    repaired_mesh, repair_summary = repairer.repair_mesh(
        mesh,
        initial_validation,
        repair_plan=plan,
    )

    after_snapshot = MeshGeometrySnapshot.from_mesh(repaired_mesh)
    after_vertices = np.array(repaired_mesh.vertices, copy=True)
    final_validation = validate_mesh(repaired_mesh, settings=settings, source_path=source_path)

    geometry_diff = compare_geometry_snapshots(
        before_snapshot,
        after_snapshot,
        before_vertices=before_vertices,
        after_vertices=after_vertices,
        tolerance_mm=tolerance_mm,
    )

    return ValidationRepairPipelineResult(
        original_mesh=mesh,
        repaired_mesh=repaired_mesh,
        initial_validation=initial_validation,
        final_validation=final_validation,
        repair_summary=repair_summary,
        repair_plan=plan,
        geometry_diff=geometry_diff,
        unrepairable_issue_codes=unrepairable_issue_codes(
            initial_validation, aggressive=aggressive
        ),
        issue_operation_mapping=map_validation_issues_to_operations(
            initial_validation, aggressive=aggressive
        ),
    )
