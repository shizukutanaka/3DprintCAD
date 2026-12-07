"""Regression tests for 3D Anisotropic FDM Layer-Strength & Optimal Load-Orientation Optimizer."""

from __future__ import annotations

import io
import pytest
import trimesh

from src.core.analysis.anisotropic_strength_optimizer import optimize_anisotropic_orientation
from src.web.app import create_app


def _seated_box(lx: float, ly: float, lz: float) -> trimesh.Trimesh:
    mesh = trimesh.creation.box(extents=[lx, ly, lz])
    mesh.apply_translation([0.0, 0.0, -float(mesh.bounds[0][2])])
    return mesh


def test_upright_tensile_bar_rotates_flat_for_over_2x_anisotropic_strength_gain():
    # Vertical 10 x 15 x 60 mm bar pulled along its long Z axis
    bar = _seated_box(10.0, 15.0, 60.0)

    best_mesh, report = optimize_anisotropic_orientation(
        bar,
        load_axis="z",
        load_mode="tension",
        load_force_n=500.0,
        material="pla",
    )

    assert best_mesh.is_watertight and best_mesh.is_volume
    assert abs(float(best_mesh.bounds[0][2])) < 1e-4

    # As-modeled pulls across weak Z-interlayer bond (24 MPa); optimal lays flat (55 MPa)
    assert report["as_modeled_orientation"]["effective_strength_mpa"] == pytest.approx(24.0, rel=0.02)
    assert report["best_orientation"]["effective_strength_mpa"] == pytest.approx(55.0, rel=0.02)
    assert report["strength_gain_vs_original_pct"] > 120.0
    assert report["best_orientation"]["overhang_area_pct"] == pytest.approx(0.0, abs=0.1)

    # Optimal mesh is laid flat: its Z height is now 10 or 15 mm, not 60 mm!
    assert float(best_mesh.extents[2]) <= 15.5
    assert max(float(best_mesh.extents[0]), float(best_mesh.extents[1])) >= 59.5


def test_compression_mode_does_not_penalize_z_interlayer_like_tension():
    cube = _seated_box(20.0, 20.0, 20.0)

    _, rep_t = optimize_anisotropic_orientation(cube, load_axis="z", load_mode="tension", load_force_n=500.0, material="pla")
    _, rep_c = optimize_anisotropic_orientation(cube, load_axis="z", load_mode="compression", load_force_n=500.0, material="pla")

    assert rep_c["as_modeled_orientation"]["effective_strength_mpa"] > rep_t["as_modeled_orientation"]["effective_strength_mpa"] * 2.5


def test_invalid_parameters_raise_value_error():
    box = _seated_box(20.0, 20.0, 20.0)
    with pytest.raises(ValueError, match="Unsupported material"):
        optimize_anisotropic_orientation(box, material="unobtainium")
    with pytest.raises(ValueError, match="Unsupported load_axis"):
        optimize_anisotropic_orientation(box, load_axis="w")
    with pytest.raises(ValueError, match="Unsupported load_mode"):
        optimize_anisotropic_orientation(box, load_mode="torsion")


def test_anisotropic_orient_api_endpoint_and_stl_download():
    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()

    stl_bytes = _seated_box(10.0, 15.0, 60.0).export(file_type="stl")
    resp = client.post(
        "/api/simulation/anisotropic-orient",
        data={
            "file": (io.BytesIO(stl_bytes), "tall_bracket.stl"),
            "load_axis": "z",
            "load_mode": "tension",
            "load_force_n": "500",
            "material": "pla",
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["success"] is True
    aniso = body["anisotropic"]
    assert len(aniso["candidates"]) == 8
    assert aniso["strength_gain_vs_original_pct"] > 120.0

    dl = client.get(body["download_url"])
    assert dl.status_code == 200 and len(dl.data) > 200
    out_mesh = trimesh.load(io.BytesIO(dl.data), file_type="stl")
    assert out_mesh.is_watertight and out_mesh.is_volume
    assert abs(float(out_mesh.bounds[0][2])) < 1e-4
    assert float(out_mesh.extents[2]) <= 15.5
