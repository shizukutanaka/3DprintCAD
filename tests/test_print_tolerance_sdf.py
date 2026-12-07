"""Tests for Watertight 3D Print-Tolerance Pre-Processor (Fillet, Elephant's-Foot Chamfer & XY Offset)."""

import io
import pytest
import trimesh

from src.core.analysis.print_tolerance_sdf import apply_print_tolerance_prep


def _make_cube(size: float = 20.0) -> trimesh.Trimesh:
    mesh = trimesh.creation.box(extents=(size, size, size))
    mesh.apply_translation([0.0, 0.0, size * 0.5])
    return mesh


def test_fillet_and_elephants_foot_chamfer_is_watertight_and_reduces_bottom_footprint():
    cube = _make_cube(20.0)
    result, summary = apply_print_tolerance_prep(
        cube,
        fillet_radius_mm=1.5,
        elephant_foot_chamfer_mm=1.0,
        xy_offset_mm=0.0,
        resolution=52,
    )
    assert result.is_watertight and result.is_volume
    assert summary["is_watertight"] is True
    assert abs(float(result.bounds[0][2])) < 1e-4
    # Outer bounding dimensions stay close to 20x20x20 mm
    assert result.extents[0] == pytest.approx(20.0, abs=0.8)
    assert result.extents[1] == pytest.approx(20.0, abs=0.8)
    assert result.extents[2] == pytest.approx(20.0, abs=0.8)
    # Bottom first-layer footprint shrinks significantly due to 45° chamfer + fillet
    assert summary["bottom_footprint_after_mm2"] < summary["bottom_footprint_before_mm2"]
    assert summary["footprint_reduction_pct"] > 10.0
    # Rounded edges & bottom chamfer remove volume from the sharp 8,000 mm³ cube
    assert summary["processed_volume_mm3"] < summary["original_volume_mm3"]


def test_xy_offset_shrinks_horizontal_extents_while_preserving_z_height():
    cube = _make_cube(20.0)
    result, summary = apply_print_tolerance_prep(
        cube,
        fillet_radius_mm=0.0,
        elephant_foot_chamfer_mm=0.0,
        xy_offset_mm=-0.5,
        resolution=48,
    )
    assert result.is_watertight and result.is_volume
    # -0.5 mm on each side -> ~19.0 mm XY, while Z stays ~20.0 mm
    assert result.extents[0] == pytest.approx(19.0, abs=0.6)
    assert result.extents[1] == pytest.approx(19.0, abs=0.6)
    assert result.extents[2] == pytest.approx(20.0, abs=0.6)


def test_tolerance_prep_rejects_bad_inputs():
    cube = _make_cube(20.0)
    with pytest.raises(ValueError, match="at least one non-zero"):
        apply_print_tolerance_prep(cube, fillet_radius_mm=0.0, elephant_foot_chamfer_mm=0.0, xy_offset_mm=0.0)
    thin = trimesh.creation.box(extents=(20.0, 20.0, 2.5))
    with pytest.raises(ValueError, match="too thin"):
        apply_print_tolerance_prep(thin, fillet_radius_mm=2.0)


def test_tolerance_prep_api_endpoint_stl_download_and_auto_validate(tmp_path):
    from src.web.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["UPLOAD_FOLDER"] = tmp_path / "uploads"
    app.config["RESULTS_FOLDER"] = tmp_path / "results"
    (tmp_path / "uploads").mkdir(parents=True, exist_ok=True)
    (tmp_path / "results").mkdir(parents=True, exist_ok=True)

    client = app.test_client()
    stl_bytes = _make_cube(20.0).export(file_type="stl")

    up = client.post(
        "/api/upload",
        data={"file": (io.BytesIO(stl_bytes), "sharp_cube.stl")},
        content_type="multipart/form-data",
    )
    assert up.status_code == 200
    file_id = up.get_json()["file_id"]

    resp = client.post(
        f"/api/mesh/tolerance-prep/{file_id}",
        json={
            "fillet_radius_mm": 1.5,
            "elephant_foot_chamfer_mm": 0.8,
            "xy_offset_mm": -0.1,
            "resolution": 48,
        },
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["success"] is True
    assert body["tolerance_prep"]["is_watertight"] is True
    assert body["tolerance_prep"]["footprint_reduction_pct"] > 5.0

    dl = client.get(body["stl_url"])
    assert dl.status_code == 200
    loaded = trimesh.load(io.BytesIO(dl.data), file_type="stl")
    assert loaded.is_watertight and loaded.is_volume
    assert abs(float(loaded.bounds[0][2])) < 1e-4

    # Regression check: automatic /api/validate on the generated high-poly STL must succeed
    val = client.post(f"/api/validate/{body['file_id']}", json={})
    assert val.status_code == 200
