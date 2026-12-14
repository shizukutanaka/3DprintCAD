"""Regression tests for the deterministic validate→repair pipeline and geometry diff."""

import json

import numpy as np
from pathlib import Path

import pytest
import trimesh

from src.core.analysis.mesh_repair import MeshRepairer, RepairOperation
from src.core.analysis.mesh_validator import MeshValidationResult, ValidationIssue
from src.core.analysis.validate_repair_pipeline import (
    CANONICAL_PREPARATION_OPERATIONS,
    compare_mesh_geometry,
    create_repair_plan,
    unrepairable_issue_codes,
    validate_and_repair_mesh,
)


def _validation_result(*codes: str) -> MeshValidationResult:
    return MeshValidationResult(
        path=Path("ordered.stl"),
        issues=[
            ValidationIssue(code=code, message=f"{code} finding", severity="error")
            for code in codes
        ],
    )


def test_repair_plan_order_is_fixed_regardless_of_issue_order():
    result = _validation_result(
        "GEOM_SELF_INTERSECTION",
        "GEOM_WALL_THICKNESS",
        "GEOM_WINDING",
        "GEOM_WATERTIGHT",
        "GEOM_OVERHANG",
    )

    plan = create_repair_plan(result, aggressive=True)

    assert plan == [
        RepairOperation.REMOVE_DUPLICATES,
        RepairOperation.MERGE_VERTICES,
        RepairOperation.REMOVE_DEGENERATE,
        RepairOperation.FILL_HOLES,
        RepairOperation.FIX_WINDING,
        RepairOperation.REMOVE_NOISE,
        RepairOperation.SMOOTH_SURFACE,
        RepairOperation.THICKEN_WALLS,
        RepairOperation.FIX_NORMALS,
    ]


def test_repair_plan_omits_aggressive_wall_thickening_by_default():
    result = _validation_result("GEOM_WALL_THICKNESS", "GEOM_WATERTIGHT")

    plan = create_repair_plan(result, aggressive=False)

    assert RepairOperation.FILL_HOLES in plan
    assert RepairOperation.THICKEN_WALLS not in plan
    assert plan[-1] == RepairOperation.FIX_NORMALS


def test_unmapped_printability_issues_do_not_trigger_shape_changing_repairs():
    result = _validation_result(
        "GEOM_OVERHANG",
        "GEOM_BED_ADHESION",
        "GEOM_SMALL_HOLE",
        "GEOM_CAVITIES",
    )

    plan = create_repair_plan(result)

    assert plan == list(CANONICAL_PREPARATION_OPERATIONS) + [RepairOperation.FIX_NORMALS]
    assert unrepairable_issue_codes(result) == [
        "GEOM_BED_ADHESION",
        "GEOM_CAVITIES",
        "GEOM_OVERHANG",
        "GEOM_SMALL_HOLE",
    ]


def test_detailed_validator_issue_codes_use_same_fixed_order():
    result = _validation_result(
        "MANIFOLD_INCONSISTENT_WINDING",
        "WATERTIGHT_HOLES_DETECTED",
        "MANIFOLD_DUPLICATE_FACES",
    )

    plan = create_repair_plan(result)

    assert plan.index(RepairOperation.REMOVE_DUPLICATES) < plan.index(RepairOperation.FILL_HOLES)
    assert plan.index(RepairOperation.FILL_HOLES) < plan.index(RepairOperation.FIX_WINDING)
    assert plan.index(RepairOperation.FIX_WINDING) < plan.index(RepairOperation.FIX_NORMALS)
    assert unrepairable_issue_codes(result) == []


def test_pipeline_validates_repairs_revalidates_and_reports_structured_diff():
    mesh = trimesh.creation.box(extents=[5.0, 5.0, 5.0])
    broken = trimesh.Trimesh(
        vertices=mesh.vertices.copy(), faces=mesh.faces[:-1].copy(), process=False
    )
    original_face_count = len(broken.faces)
    assert not broken.is_watertight

    result = validate_and_repair_mesh(broken, source_path=Path("broken.stl"))

    assert len(broken.faces) == original_face_count
    assert "GEOM_WATERTIGHT" in {issue.code for issue in result.initial_validation.issues}
    assert result.repair_plan.index(RepairOperation.REMOVE_DUPLICATES) < result.repair_plan.index(
        RepairOperation.FILL_HOLES
    )
    assert result.repair_plan.index(RepairOperation.FILL_HOLES) < result.repair_plan.index(
        RepairOperation.FIX_NORMALS
    )
    assert [op.operation for op in result.repair_summary.operations_performed] == result.repair_plan
    assert result.repaired_mesh.is_watertight is True
    assert result.final_validation.success is True

    diff = result.geometry_diff
    assert diff.before.watertight is False
    assert diff.after.watertight is True
    assert diff.state_transitions["watertight"] == {"before": False, "after": True}
    assert diff.before.volume_mm3 is None
    assert diff.after.volume_mm3 == pytest.approx(125.0)
    assert diff.delta["face_count"] >= 1
    assert diff.after.bounding_box_mm == pytest.approx([5.0, 5.0, 5.0])
    assert diff.shape_changed is True
    assert diff.representation_changed is True
    assert "watertight" in diff.changed_metrics

    payload = result.as_dict()
    json.dumps(payload)
    assert payload["geometry_diff"]["state_transitions"]["watertight"]["after"] is True
    assert payload["repair_plan"] == [operation.value for operation in result.repair_plan]
    assert "volume mm³" in diff.format_summary()


def test_pipeline_executes_validation_before_and_after_repair(monkeypatch):
    import src.core.analysis.validate_repair_pipeline as pipeline_module

    events = []
    real_validate = pipeline_module.validate_mesh
    real_repair = MeshRepairer.repair_mesh

    def recording_validate(mesh, **kwargs):
        events.append(("validate", bool(mesh.is_watertight)))
        return real_validate(mesh, **kwargs)

    def recording_repair(self, mesh, validation_result=None, **kwargs):
        events.append(("repair", bool(mesh.is_watertight)))
        return real_repair(self, mesh, validation_result, **kwargs)

    monkeypatch.setattr(pipeline_module, "validate_mesh", recording_validate)
    monkeypatch.setattr(MeshRepairer, "repair_mesh", recording_repair)

    mesh = trimesh.creation.box(extents=[5.0, 5.0, 5.0])
    broken = trimesh.Trimesh(
        vertices=mesh.vertices.copy(), faces=mesh.faces[:-1].copy(), process=False
    )
    result = validate_and_repair_mesh(broken)

    assert events[0] == ("validate", False)
    assert events[1] == ("repair", False)
    assert events[2] == ("validate", True)
    assert result.final_validation.success is True


def test_pipeline_output_is_json_serializable_including_none_volume_delta():
    mesh = trimesh.creation.box(extents=[5.0, 5.0, 5.0])
    broken = trimesh.Trimesh(
        vertices=mesh.vertices.copy(), faces=mesh.faces[:-1].copy(), process=False
    )

    result = validate_and_repair_mesh(broken)
    encoded = result.to_json()
    decoded = json.loads(encoded)

    assert decoded["geometry_diff"]["before"]["volume_measurement"] == "unreliable_open_mesh"
    assert decoded["geometry_diff"]["after"]["volume_measurement"] == "closed_volume"
    assert decoded["geometry_diff"]["delta"]["volume_mm3"] is None
    assert decoded["geometry_diff"]["delta"]["signed_volume_mm3"] is not None


def test_geometry_diff_distinguishes_rigid_translation_from_shape_change():
    mesh = trimesh.creation.box(extents=[4.0, 6.0, 8.0])
    translated = mesh.copy()
    translated.apply_translation([10.0, 0.0, 0.0])

    translation_diff = compare_mesh_geometry(mesh, translated)
    assert translation_diff.shape_changed is False
    assert translation_diff.representation_changed is True
    assert translation_diff.delta["bounding_box_mm"] == [0.0, 0.0, 0.0]
    assert translation_diff.delta["bounding_box_min_mm"][0] == pytest.approx(10.0)

    scaled = mesh.copy()
    scaled.apply_scale([1.5, 1.0, 1.0])
    scale_diff = compare_mesh_geometry(mesh, scaled)
    assert scale_diff.shape_changed is True
    assert scale_diff.delta["bounding_box_mm"][0] == pytest.approx(2.0)
    assert scale_diff.max_shape_deviation_mm > 0.0


def test_pipeline_handles_empty_mesh_without_crashing_or_claiming_success():
    empty = trimesh.Trimesh(
        vertices=np.empty((0, 3)),
        faces=np.empty((0, 3), dtype=np.int64),
        process=False,
    )

    result = validate_and_repair_mesh(empty)

    assert result.success is False
    assert "GEOM_EMPTY" in {issue.code for issue in result.initial_validation.issues}
    assert result.geometry_diff.before.vertex_count == 0
    assert result.geometry_diff.after.vertex_count == 0
    json.dumps(result.as_dict())
