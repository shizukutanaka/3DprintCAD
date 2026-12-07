"""Tests for Watertight Two-Part Silicone & Resin Casting Mold Generator (SDF) + API."""

import io
import pytest
import trimesh

from src.core.analysis.mold_generator_sdf import generate_two_part_mold


def _make_sphere(radius: float = 10.0) -> trimesh.Trimesh:
    mesh = trimesh.creation.icosphere(subdivisions=3, radius=radius)
    mesh.apply_translation([0.0, 0.0, radius])
    return mesh


def test_two_part_mold_z_split_is_watertight_with_keys_and_cavity_volume():
    sphere = _make_sphere(10.0)
    half_a, half_b, summary = generate_two_part_mold(
        sphere,
        parting_axis="z",
        wall_thickness_mm=8.0,
        sprue_diameter_mm=8.0,
        vent_diameter_mm=2.5,
        key_clearance_mm=0.25,
        shrinkage_pct=0.0,
        resolution=44,
    )
    assert half_a.is_watertight and half_a.is_volume
    assert half_b.is_watertight and half_b.is_volume
    assert summary["half_a"]["is_watertight"] is True
    assert summary["half_b"]["is_watertight"] is True
    # Both halves seated cleanly at Z = 0.00 mm
    assert abs(float(half_a.bounds[0][2])) < 1e-4
    assert abs(float(half_b.bounds[0][2])) < 1e-4
    # Sphere of R=10 mm has analytical volume 4/3 * pi * 10^3 = 4188.8 mm^3 = 4.19 mL
    assert 3.8 <= summary["cavity_volume_ml"] <= 4.4
    assert summary["est_silicone_grams"] > 4.0
    assert summary["est_resin_grams"] > summary["est_silicone_grams"]
    # Half A includes male keys + solid bottom; Half B has sprue + vents + female sockets -> Half A > Half B
    assert summary["half_a"]["volume_mm3"] > summary["half_b"]["volume_mm3"]


def test_two_part_mold_x_split_and_shrinkage_compensation():
    sphere = _make_sphere(10.0)
    half_a, half_b, summary = generate_two_part_mold(
        sphere,
        parting_axis="x",
        wall_thickness_mm=6.0,
        sprue_diameter_mm=6.0,
        shrinkage_pct=2.0,
        resolution=40,
    )
    assert half_a.is_watertight and half_a.is_volume
    assert half_b.is_watertight and half_b.is_volume
    assert summary["parting_axis"] == "x"
    assert summary["shrinkage_pct"] == 2.0
    # 2% linear shrinkage compensation scales volume by 1.02^3 ≈ 1.0612 -> ~4.45 mL
    assert summary["cavity_volume_ml"] > 4.3


def test_two_part_mold_validation_rejects_bad_inputs():
    sphere = _make_sphere(10.0)
    with pytest.raises(ValueError):
        generate_two_part_mold(sphere, parting_axis="w")
    with pytest.raises(ValueError):
        generate_two_part_mold(sphere, wall_thickness_mm=2.0)
    with pytest.raises(ValueError):
        generate_two_part_mold(sphere, sprue_diameter_mm=1.0)
    with pytest.raises(ValueError):
        generate_two_part_mold(sphere, shrinkage_pct=25.0)


def test_two_part_mold_api_endpoint_and_stl_downloads(tmp_path):
    from src.web.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["UPLOAD_FOLDER"] = tmp_path / "uploads"
    app.config["RESULTS_FOLDER"] = tmp_path / "results"
    (tmp_path / "uploads").mkdir(parents=True, exist_ok=True)
    (tmp_path / "results").mkdir(parents=True, exist_ok=True)

    client = app.test_client()
    stl_bytes = _make_sphere(10.0).export(file_type="stl")

    resp = client.post(
        "/api/simulation/mold-generator",
        data={
            "file": (io.BytesIO(stl_bytes), "master_sphere.stl"),
            "parting_axis": "z",
            "wall_thickness_mm": "8",
            "sprue_diameter_mm": "8",
            "key_clearance_mm": "0.25",
            "shrinkage_pct": "1.0",
            "resolution": "42",
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["success"] is True
    assert body["mold"]["half_a"]["is_watertight"] is True
    assert body["mold"]["half_b"]["is_watertight"] is True

    for key in ("half_a_url", "half_b_url"):
        dl = client.get(body[key])
        assert dl.status_code == 200
        loaded = trimesh.load(io.BytesIO(dl.data), file_type="stl")
        assert loaded.is_watertight
        assert loaded.is_volume
        assert abs(float(loaded.bounds[0][2])) < 1e-4
