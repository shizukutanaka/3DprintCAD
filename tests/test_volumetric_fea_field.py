"""Regression and API tests for true 3D volumetric TET4 FEA field mapping."""

from __future__ import annotations

import io
import os
import sys

import numpy as np
import pytest
import trimesh

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.core.simulation_based_design import compute_volumetric_fea_field
from src.web.app import create_app


def _make_box_stl_bytes(extents=(20.0, 20.0, 20.0)) -> bytes:
    mesh = trimesh.creation.box(extents=extents)
    mesh.apply_translation([0.0, 0.0, extents[2] / 2.0])
    buf = io.BytesIO()
    mesh.export(buf, file_type="stl")
    return buf.getvalue()


def test_volumetric_fea_compression_analytical_and_arrays():
    mesh = trimesh.creation.box(extents=[20.0, 20.0, 20.0])
    mesh.apply_translation([0.0, 0.0, 10.0])

    field = compute_volumetric_fea_field(
        mesh,
        material_name="petg",
        load_magnitude=1000.0,
        load_mode="compression",
    )

    assert field["converged"] is True
    assert field["load_mode"] == "compression"
    assert field["material"] == "petg"
    assert field["node_count"] > 0
    assert field["element_count"] > 0
    assert len(field["fea_nodes"]) == field["node_count"]
    assert len(field["fea_nodal_stress_pa"]) == field["node_count"]
    assert len(field["fea_nodal_disp_mm"]) == field["node_count"]

    # Analytical uniaxial stress = 1000 N / (0.02 m)^2 = 2.5 MPa;
    # with fixed base (Poisson restraint) mean stress is near 2.5 MPa and peak is moderately higher.
    mean_mpa = field["mean_stress_pa"] / 1e6
    assert 1.5 <= mean_mpa <= 4.5, f"Unexpected compression mean stress: {mean_mpa:.3f} MPa"
    assert field["max_stress_mpa"] >= mean_mpa
    assert field["verdict"] == "PASS"

    # Top nodes compress downward (dz < 0)
    nodes = np.asarray(field["fea_nodes"])
    disp = np.asarray(field["fea_nodal_disp_mm"])
    top_mask = nodes[:, 2] >= np.max(nodes[:, 2]) - 1e-3
    assert np.mean(disp[top_mask, 2]) < 0.0


def test_volumetric_fea_cantilever_root_stress_and_tip_deflection():
    beam = trimesh.creation.box(extents=[60.0, 10.0, 10.0])
    beam.apply_translation([30.0, 0.0, 5.0])

    field = compute_volumetric_fea_field(
        beam,
        material_name="petg",
        load_magnitude=100.0,
        load_mode="cantilever",
    )

    assert field["converged"] is True
    nodes = np.asarray(field["fea_nodes"])
    stress = np.asarray(field["fea_nodal_stress_pa"])
    disp = np.asarray(field["fea_nodal_disp_mm"])

    x_min, x_max = np.min(nodes[:, 0]), np.max(nodes[:, 0])
    root_mask = nodes[:, 0] <= x_min + 0.25 * (x_max - x_min)
    tip_mask = nodes[:, 0] >= x_max - 0.25 * (x_max - x_min)

    # Bending stress peaks near the clamped root, while deflection peaks downward at the free tip
    assert float(np.mean(stress[root_mask])) > float(np.mean(stress[tip_mask]))
    assert float(np.mean(disp[tip_mask, 2])) < -1e-4
    assert abs(float(np.mean(disp[tip_mask, 2]))) > abs(float(np.mean(disp[root_mask, 2]))) * 3.0


def test_volumetric_fea_tension_and_3pt_bending():
    beam = trimesh.creation.box(extents=[60.0, 10.0, 10.0])
    beam.apply_translation([30.0, 0.0, 5.0])

    tension = compute_volumetric_fea_field(
        beam, material_name="pla", load_magnitude=500.0, load_mode="tension"
    )
    t_nodes = np.asarray(tension["fea_nodes"])
    t_disp = np.asarray(tension["fea_nodal_disp_mm"])
    top_mask = t_nodes[:, 2] >= np.max(t_nodes[:, 2]) - 1e-3
    assert float(np.mean(t_disp[top_mask, 2])) > 0.0

    bend = compute_volumetric_fea_field(
        beam, material_name="pla", load_magnitude=200.0, load_mode="bending_3pt"
    )
    b_nodes = np.asarray(bend["fea_nodes"])
    b_disp = np.asarray(bend["fea_nodal_disp_mm"])
    x_mid = 0.5 * (np.min(b_nodes[:, 0]) + np.max(b_nodes[:, 0]))
    span = np.max(b_nodes[:, 0]) - np.min(b_nodes[:, 0])
    mid_mask = np.abs(b_nodes[:, 0] - x_mid) <= 0.15 * span
    end_mask = np.abs(b_nodes[:, 0] - x_mid) >= 0.40 * span
    # Center sags more than the supported ends
    assert float(np.mean(b_disp[mid_mask, 2])) < float(np.mean(b_disp[end_mask, 2]))


def test_volumetric_fea_linearity_and_invalid_mode():
    cube = trimesh.creation.box(extents=[20.0, 20.0, 20.0])
    low = compute_volumetric_fea_field(cube, material_name="petg", load_magnitude=100.0, load_mode="compression")
    high = compute_volumetric_fea_field(cube, material_name="petg", load_magnitude=10000.0, load_mode="compression")

    assert low["verdict"] == "PASS"
    assert high["verdict"] in ("CAUTION", "FAIL")
    # Linear elasticity: 100x load -> ~100x stress and displacement
    ratio = high["max_stress_pa"] / low["max_stress_pa"]
    assert 95.0 <= ratio <= 105.0

    with pytest.raises(ValueError, match="Unsupported load_mode"):
        compute_volumetric_fea_field(cube, load_mode="torsion_unknown")


def test_volumetric_fea_api_endpoint_upload_and_validation():
    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False

    with app.test_client() as client:
        stl_bytes = _make_box_stl_bytes((60.0, 10.0, 10.0))
        resp = client.post(
            "/api/simulation/analyze-field",
            data={
                "file": (io.BytesIO(stl_bytes), "beam.stl"),
                "material": "petg",
                "load_magnitude": "150",
                "load_mode": "cantilever",
            },
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        payload = resp.get_json()
        assert payload["success"] is True
        field = payload["field"]
        assert field["load_mode"] == "cantilever"
        assert field["node_count"] == len(field["fea_nodes"]) == len(field["fea_nodal_stress_pa"]) == len(field["fea_nodal_disp_mm"])
        assert field["max_stress_mpa"] > 0.0

        # Invalid mode -> 400
        bad = client.post(
            "/api/simulation/analyze-field",
            data={
                "file": (io.BytesIO(stl_bytes), "beam.stl"),
                "material": "petg",
                "load_magnitude": "150",
                "load_mode": "bad_mode",
            },
            content_type="multipart/form-data",
        )
        assert bad.status_code == 400
