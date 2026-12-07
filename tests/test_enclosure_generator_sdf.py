"""Tests for Watertight 3D Form-Fitting Two-Piece Protective Enclosure Generator (SDF)."""

import io
import pytest
import trimesh

from src.core.analysis.enclosure_generator_sdf import generate_protective_enclosure


def _make_sample_part() -> trimesh.Trimesh:
    # A 30x20x12 mm sensor/PCB block seated at Z=0
    mesh = trimesh.creation.box(extents=(30.0, 20.0, 12.0))
    mesh.apply_translation([0.0, 0.0, 6.0])
    return mesh


def test_rounded_box_enclosure_is_watertight_with_interlocking_lip():
    part = _make_sample_part()
    base, lid, summary = generate_protective_enclosure(
        part,
        style="rounded_box",
        wall_thickness_mm=3.0,
        cavity_clearance_mm=0.50,
        lip_height_mm=2.5,
        lip_clearance_mm=0.25,
        corner_radius_mm=3.0,
        resolution=48,
    )
    assert base.is_watertight and base.is_volume
    assert lid.is_watertight and lid.is_volume
    assert summary["base"]["is_watertight"] is True
    assert summary["lid"]["is_watertight"] is True
    assert abs(float(base.bounds[0][2])) < 1e-4
    assert abs(float(lid.bounds[0][2])) < 1e-4

    # Outer X/Y dimensions should match part + 2*(cavity_clearance + wall) = 30+7=37, 20+7=27
    assert base.extents[0] == pytest.approx(37.0, abs=1.2)
    assert base.extents[1] == pytest.approx(27.0, abs=1.2)
    # Base height includes the raised male lip (half outer Z + lip_height > lid half outer Z)
    assert base.extents[2] > lid.extents[2] + 1.0
    # Interior cavity volume for 30x20x12 mm + 0.5 mm clearance (~31x21x13 = 8.46 mL)
    assert 7.2 <= summary["cavity_volume_ml"] <= 9.5
    assert summary["est_pla_grams"] > 0.0


def test_conformal_shell_enclosure_is_watertight():
    sphere = trimesh.creation.icosphere(subdivisions=3, radius=12.0)
    sphere.apply_translation([0.0, 0.0, 12.0])
    base, lid, summary = generate_protective_enclosure(
        sphere,
        style="conformal_shell",
        wall_thickness_mm=2.5,
        cavity_clearance_mm=0.40,
        lip_height_mm=2.0,
        lip_clearance_mm=0.25,
        resolution=46,
    )
    assert base.is_watertight and base.is_volume
    assert lid.is_watertight and lid.is_volume
    assert summary["style"] == "conformal_shell"
    assert abs(float(base.bounds[0][2])) < 1e-4
    assert abs(float(lid.bounds[0][2])) < 1e-4
    # Conformal shell diameter around R=12 sphere + 0.4 gap + 2.5 wall -> ~29.8 mm
    assert base.extents[0] == pytest.approx(29.8, abs=1.5)


def test_enclosure_rejects_invalid_inputs():
    part = _make_sample_part()
    with pytest.raises(ValueError, match="Unsupported enclosure style"):
        generate_protective_enclosure(part, style="hex_tube")
    with pytest.raises(ValueError):
        generate_protective_enclosure(part, wall_thickness_mm=0.3)
    with pytest.raises(ValueError):
        generate_protective_enclosure(part, lip_clearance_mm=2.0)


def test_enclosure_api_endpoint_and_stl_downloads(tmp_path):
    from src.web.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["UPLOAD_FOLDER"] = tmp_path / "uploads"
    app.config["RESULTS_FOLDER"] = tmp_path / "results"
    (tmp_path / "uploads").mkdir(parents=True, exist_ok=True)
    (tmp_path / "results").mkdir(parents=True, exist_ok=True)

    client = app.test_client()
    stl_bytes = _make_sample_part().export(file_type="stl")

    resp = client.post(
        "/api/simulation/enclosure-generator",
        data={
            "file": (io.BytesIO(stl_bytes), "sensor_module.stl"),
            "style": "rounded_box",
            "wall_thickness_mm": "3.0",
            "cavity_clearance_mm": "0.5",
            "lip_clearance_mm": "0.25",
            "resolution": "46",
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["success"] is True
    assert body["enclosure"]["base"]["is_watertight"] is True
    assert body["enclosure"]["lid"]["is_watertight"] is True

    for key in ("base_url", "lid_url"):
        dl = client.get(body[key])
        assert dl.status_code == 200
        loaded = trimesh.load(io.BytesIO(dl.data), file_type="stl")
        assert loaded.is_watertight
        assert loaded.is_volume
        assert abs(float(loaded.bounds[0][2])) < 1e-4
