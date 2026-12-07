"""Tests for Watertight 3D SLA/Resin Hollowing, Suction-Cup Trap Detection & Drain/Vent Generator."""

import io
import pytest
import trimesh

from src.core.analysis.resin_drain_vent_sdf import hollow_and_vent_for_resin


def _make_sphere(radius: float = 15.0) -> trimesh.Trimesh:
    mesh = trimesh.creation.icosphere(subdivisions=3, radius=radius)
    mesh.apply_translation([0.0, 0.0, radius])
    return mesh


def test_resin_hollow_eliminates_suction_cups_and_saves_resin_watertight():
    sphere = _make_sphere(15.0)
    shell, plug, summary = hollow_and_vent_for_resin(
        sphere,
        wall_thickness_mm=2.5,
        drain_diameter_mm=5.0,
        vent_diameter_mm=2.5,
        plug_clearance_mm=0.15,
        resolution=48,
    )
    assert shell.is_watertight and shell.is_volume
    assert plug.is_watertight and plug.is_volume
    assert summary["is_watertight"] is True
    assert summary["plug_is_watertight"] is True
    assert abs(float(shell.bounds[0][2])) < 1e-4
    assert abs(float(plug.bounds[0][2])) < 1e-4

    # Before punching holes, the hollowed sphere must be flagged as CRITICAL suction cup / trapped resin
    assert summary["suction_before"]["risk_level"] == "CRITICAL"
    assert summary["suction_before"]["suction_layers"] > 5
    assert summary["suction_before"]["trapped_volume_ml"] > 2.0

    # After punching bottom drain + top air vent, suction cups & trapped resin drop to zero
    assert summary["suction_after"]["risk_level"] == "SAFE"
    assert summary["suction_after"]["suction_layers"] == 0
    assert summary["suction_after"]["trapped_volume_ml"] == 0.0

    # Significant resin volume saved (> 40% for R=15 mm, wall=2.5 mm)
    assert summary["resin_saved_pct"] > 40.0
    assert summary["plug_diameter_mm"] == pytest.approx(4.70, abs=0.05)


def test_resin_hollow_rejects_too_thin_part_or_bad_inputs():
    thin_plate = trimesh.creation.box(extents=(20.0, 20.0, 3.0))
    with pytest.raises(ValueError, match="too thin"):
        hollow_and_vent_for_resin(thin_plate, wall_thickness_mm=2.5)
    sphere = _make_sphere(15.0)
    with pytest.raises(ValueError):
        hollow_and_vent_for_resin(sphere, wall_thickness_mm=0.2)
    with pytest.raises(ValueError):
        hollow_and_vent_for_resin(sphere, drain_diameter_mm=0.5)


def test_resin_drain_api_endpoint_and_stl_downloads(tmp_path):
    from src.web.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["UPLOAD_FOLDER"] = tmp_path / "uploads"
    app.config["RESULTS_FOLDER"] = tmp_path / "results"
    (tmp_path / "uploads").mkdir(parents=True, exist_ok=True)
    (tmp_path / "results").mkdir(parents=True, exist_ok=True)

    client = app.test_client()
    stl_bytes = _make_sphere(15.0).export(file_type="stl")

    up = client.post(
        "/api/upload",
        data={"file": (io.BytesIO(stl_bytes), "resin_orb.stl")},
        content_type="multipart/form-data",
    )
    assert up.status_code == 200
    file_id = up.get_json()["file_id"]

    resp = client.post(
        f"/api/slicer/resin-drain/{file_id}",
        json={
            "wall_thickness_mm": 2.5,
            "drain_diameter_mm": 5.0,
            "vent_diameter_mm": 2.5,
            "plug_clearance_mm": 0.15,
            "resolution": 46,
        },
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["success"] is True
    assert body["resin_drain"]["suction_before"]["risk_level"] == "CRITICAL"
    assert body["resin_drain"]["suction_after"]["risk_level"] == "SAFE"

    for key in ("stl_url", "plug_stl_url"):
        dl = client.get(body[key])
        assert dl.status_code == 200
        loaded = trimesh.load(io.BytesIO(dl.data), file_type="stl")
        assert loaded.is_watertight
        assert loaded.is_volume
        assert abs(float(loaded.bounds[0][2])) < 1e-4
