"""Unit and Web API regression tests for 3D Mounting Flange, Wall Bracket & Cradle Jig SDF generator."""

import io

import numpy as np
import pytest
import trimesh

from src.core.analysis.mounting_bracket_sdf import generate_mounting_bracket_sdf


def _make_box(extents=(20.0, 20.0, 16.0)) -> trimesh.Trimesh:
    mesh = trimesh.creation.box(extents=extents)
    mesh.apply_translation([0.0, 0.0, extents[2] * 0.5])
    return mesh


def test_bottom_flange_is_watertight_adds_gussets_and_drills_bolt_holes():
    box = _make_box((20.0, 20.0, 16.0))
    mesh_no_gusset, sum_no = generate_mounting_bracket_sdf(
        box,
        mount_type="bottom_flange",
        flange_thickness_mm=4.0,
        flange_margin_mm=10.0,
        bolt_size="M4",
        bolt_count=4,
        add_gussets=False,
        resolution=48,
    )
    mesh_gusset, sum_yes = generate_mounting_bracket_sdf(
        box,
        mount_type="bottom_flange",
        flange_thickness_mm=4.0,
        flange_margin_mm=10.0,
        bolt_size="M4",
        bolt_count=4,
        add_gussets=True,
        resolution=48,
    )

    assert mesh_no_gusset.is_watertight and mesh_no_gusset.is_volume
    assert mesh_gusset.is_watertight and mesh_gusset.is_volume
    assert abs(float(mesh_gusset.bounds[0][2])) < 1e-4
    # Flange extends 10 mm on each side -> ~40 × 40 mm footprint
    assert mesh_gusset.extents[0] == pytest.approx(40.0, abs=1.5)
    assert mesh_gusset.extents[1] == pytest.approx(40.0, abs=1.5)
    assert sum_yes["gusset_count"] == 4
    assert sum_no["gusset_count"] == 0
    assert sum_yes["output_volume_mm3"] > sum_no["output_volume_mm3"]
    assert sum_yes["bolt_count"] == 4

    # Verify each bolt center is actually drilled through (void at mid-flange Z)
    probes = np.array([[c[0], c[1], 2.0] for c in sum_yes["bolt_centers_mm"]], dtype=np.float64)
    inside = mesh_gusset.contains(probes)
    assert not np.any(inside), f"Expected bolt holes to be open voids, got contains={inside}"


def test_wall_bracket_is_watertight_and_extends_rear_backplate():
    box = _make_box((20.0, 18.0, 16.0))
    result, summary = generate_mounting_bracket_sdf(
        box,
        mount_type="wall_bracket",
        flange_thickness_mm=4.0,
        flange_margin_mm=9.0,
        bolt_size="M3",
        bolt_count=4,
        add_gussets=True,
        resolution=48,
    )
    assert result.is_watertight and result.is_volume
    assert abs(float(result.bounds[0][2])) < 1e-4
    # X extends by 2 * 9 mm -> ~38 mm; Y extends by backplate thickness (4 mm) -> ~22 mm
    assert result.extents[0] == pytest.approx(38.0, abs=1.5)
    assert result.extents[1] == pytest.approx(22.0, abs=1.5)
    assert summary["gusset_count"] == 2
    assert summary["output_volume_mm3"] > summary["original_volume_mm3"]


def test_cradle_stand_carves_conformal_drop_in_pocket_for_sphere():
    sphere = trimesh.creation.icosphere(subdivisions=3, radius=10.0)
    sphere.apply_translation([0.0, 0.0, 10.0])
    cradle, summary = generate_mounting_bracket_sdf(
        sphere,
        mount_type="cradle_stand",
        flange_thickness_mm=4.0,
        flange_margin_mm=8.0,
        bolt_size="M3",
        bolt_count=4,
        clearance_mm=0.4,
        resolution=48,
    )
    assert cradle.is_watertight and cradle.is_volume
    assert abs(float(cradle.bounds[0][2])) < 1e-4
    # Center of pocket near top of cradle must be empty (drop-in relief), while floor below must be solid
    z_top = float(cradle.bounds[1][2])
    assert not bool(cradle.contains([[0.0, 0.0, z_top - 2.0]])[0])
    assert bool(cradle.contains([[0.0, 0.0, 1.5]])[0])
    assert summary["clearance_mm"] == pytest.approx(0.4, abs=1e-3)


def test_mounting_bracket_rejects_bad_inputs():
    box = _make_box()
    with pytest.raises(ValueError):
        generate_mounting_bracket_sdf(box, mount_type="unknown_mount")
    with pytest.raises(ValueError):
        generate_mounting_bracket_sdf(box, bolt_size="M99")
    with pytest.raises(ValueError):
        generate_mounting_bracket_sdf(box, flange_margin_mm=5.0, bolt_size="M6")
    with pytest.raises(ValueError):
        generate_mounting_bracket_sdf(box, bolt_count=3)


def test_mounting_bracket_api_endpoint_stl_download_and_auto_validate():
    from src.web.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()

    box = _make_box((20.0, 20.0, 16.0))
    stl_bytes = box.export(file_type="stl")

    up = client.post(
        "/api/upload",
        data={"file": (io.BytesIO(stl_bytes), "sensor_box.stl")},
        content_type="multipart/form-data",
    )
    assert up.status_code == 200
    file_id = up.get_json()["file_id"]

    resp = client.post(
        f"/api/mesh/mounting-bracket/{file_id}",
        json={
            "mount_type": "bottom_flange",
            "flange_thickness_mm": 4.0,
            "flange_margin_mm": 10.0,
            "bolt_size": "M4",
            "bolt_count": 4,
            "add_gussets": True,
            "resolution": 44,
        },
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["success"] is True
    mb = body["mounting_bracket"]
    assert mb["is_watertight"] is True
    assert mb["bolt_count"] == 4
    assert mb["gusset_count"] == 4

    dl = client.get(body["stl_url"])
    assert dl.status_code == 200
    out_mesh = trimesh.load(io.BytesIO(dl.data), file_type="stl")
    assert out_mesh.is_watertight and out_mesh.is_volume

    val = client.post(f"/api/validate/{body['file_id']}", json={})
    assert val.status_code == 200
