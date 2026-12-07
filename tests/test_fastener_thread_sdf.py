"""Tests for Watertight 3D Fastener, Helical ISO Thread & Heat-Set Insert SDF Engine + API."""

import io
import pytest
import trimesh

from src.core.analysis.fastener_thread_sdf import add_fastener_to_mesh


def _make_block(extents=(30.0, 30.0, 16.0)) -> trimesh.Trimesh:
    mesh = trimesh.creation.box(extents=extents)
    mesh.apply_translation([0.0, 0.0, extents[2] / 2.0])
    return mesh


def test_heat_set_insert_boss_is_watertight_and_raises_z():
    block = _make_block((30.0, 30.0, 16.0))
    out, summary = add_fastener_to_mesh(
        block,
        feature_type="heat_set_insert",
        metric_size="M6",
        face="top_z",
        depth_mm=10.0,
        boss_height_mm=2.5,
        clearance_mm=0.20,
        resolution=48,
    )
    assert out.is_watertight
    assert out.is_volume
    assert summary["is_watertight"] is True
    assert summary["metric_size"] == "M6"
    assert summary["feature_type"] == "heat_set_insert"
    # Boss raises Z from 16.0 mm to ~18.5 mm, seated at Z = 0.00 mm
    assert abs(float(out.bounds[0][2])) < 1e-4
    assert float(out.extents[2]) > 18.0


def test_counterbore_hole_subtracts_volume_watertight():
    block = _make_block((30.0, 30.0, 16.0))
    out, summary = add_fastener_to_mesh(
        block,
        feature_type="counterbore",
        metric_size="M5",
        face="top_z",
        depth_mm=12.0,
        clearance_mm=0.20,
        resolution=48,
    )
    assert out.is_watertight
    assert out.is_volume
    assert summary["volume_delta_pct"] < -1.0
    assert abs(float(out.extents[2]) - 16.0) < 0.8


def test_internal_helical_thread_is_watertight_and_removes_material():
    block = _make_block((28.0, 28.0, 16.0))
    out, summary = add_fastener_to_mesh(
        block,
        feature_type="internal_thread",
        metric_size="M8",
        face="top_z",
        depth_mm=10.0,
        clearance_mm=0.20,
        resolution=52,
    )
    assert out.is_watertight
    assert out.is_volume
    assert summary["feature_type"] == "internal_thread"
    assert summary["metric_size"] == "M8"
    assert summary["volume_delta_pct"] < -2.0


def test_external_threaded_stud_protrudes_and_increases_volume():
    block = _make_block((26.0, 26.0, 12.0))
    out, summary = add_fastener_to_mesh(
        block,
        feature_type="external_stud",
        metric_size="M8",
        face="front_y",
        depth_mm=10.0,
        clearance_mm=0.20,
        resolution=52,
    )
    assert out.is_watertight
    assert out.is_volume
    assert summary["feature_type"] == "external_stud"
    assert summary["face"] == "front_y"
    assert summary["volume_delta_pct"] > 1.5
    # Front -Y protrusion extends Y span from 26 mm to ~36 mm
    assert float(out.extents[1]) > 34.0


def test_fastener_validation_rejects_bad_inputs():
    block = _make_block()
    with pytest.raises(ValueError):
        add_fastener_to_mesh(block, feature_type="rivet")
    with pytest.raises(ValueError):
        add_fastener_to_mesh(block, metric_size="M99")
    with pytest.raises(ValueError):
        add_fastener_to_mesh(block, face="left_x")
    with pytest.raises(ValueError):
        add_fastener_to_mesh(block, depth_mm=1.0)


def test_fastener_api_endpoint_and_stl_download(tmp_path):
    from src.web.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["UPLOAD_FOLDER"] = tmp_path / "uploads"
    app.config["RESULTS_FOLDER"] = tmp_path / "results"
    (tmp_path / "uploads").mkdir(parents=True, exist_ok=True)
    (tmp_path / "results").mkdir(parents=True, exist_ok=True)

    client = app.test_client()
    block = _make_block((30.0, 30.0, 16.0))
    stl_bytes = block.export(file_type="stl")

    upload_resp = client.post(
        "/api/upload",
        data={"file": (io.BytesIO(stl_bytes), "bracket.stl")},
        content_type="multipart/form-data",
    )
    assert upload_resp.status_code == 200
    file_id = upload_resp.get_json()["file_id"]

    resp = client.post(
        f"/api/mesh/fastener/{file_id}",
        json={
            "feature_type": "heat_set_insert",
            "metric_size": "M6",
            "face": "top_z",
            "depth_mm": 10.0,
            "boss_height_mm": 2.5,
            "clearance_mm": 0.20,
            "resolution": 48,
        },
    )
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload["success"] is True
    assert payload["fastener"]["is_watertight"] is True
    assert payload["fastener"]["metric_size"] == "M6"

    dl = client.get(payload["stl_url"])
    assert dl.status_code == 200
    loaded = trimesh.load(io.BytesIO(dl.data), file_type="stl")
    assert loaded.is_watertight
    assert loaded.is_volume
    assert float(loaded.extents[2]) > 18.0

    # Regression: automatic /api/validate on high-poly SDF fastener output must complete quickly without OOM
    val_resp = client.post(f"/api/validate/{payload['file_id']}", json={})
    assert val_resp.status_code == 200, val_resp.get_data(as_text=True)
