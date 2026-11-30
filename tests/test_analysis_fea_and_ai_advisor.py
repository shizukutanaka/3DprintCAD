"""Tests for extended 3D FEA materials, /analysis 3D stress viewport, and upgraded AI 3D engineering advisor."""

from __future__ import annotations

import io
import pytest
import trimesh

from src.core.simulation_based_design import (
    MaterialProperties,
    LoadCondition,
    BoundaryCondition,
    analyze_structure,
)
from src.core.ai_text_to_3d import chat_with_ai_assistant
from src.web.app import create_app


@pytest.fixture
def web_client(tmp_path):
    app = create_app()
    app.config.update(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "UPLOAD_FOLDER": tmp_path / "uploads",
            "RESULTS_FOLDER": tmp_path / "results",
        }
    )
    (tmp_path / "uploads").mkdir(parents=True, exist_ok=True)
    (tmp_path / "results").mkdir(parents=True, exist_ok=True)
    return app.test_client()


def test_fea_supports_3d_printing_materials_petg_nylon_tpu_resin():
    mats = MaterialProperties.common_materials()
    for name in ("pla", "petg", "abs", "nylon", "tpu", "resin", "aluminum", "steel"):
        assert name in mats
        assert mats[name].youngs_modulus > 0
        assert mats[name].yield_strength > 0

    import numpy as np

    cube = trimesh.creation.box(extents=[20.0, 20.0, 20.0])
    loads = [
        LoadCondition(
            load_type="force",
            magnitude=500.0,
            direction=np.array([0.0, 0.0, -1.0]),
            location=np.array([0.0, 0.0, 10.0]),
        )
    ]
    bcs = [
        BoundaryCondition(
            condition_type="fixed",
            location=np.array([0.0, 0.0, -10.0]),
            constraints=["ux", "uy", "uz"],
        )
    ]

    res_petg = analyze_structure(cube, material_name="PETG", loads=loads, boundaries=bcs)
    res_steel = analyze_structure(cube, material_name="steel", loads=loads, boundaries=bcs)
    assert res_petg.converged is True
    assert float(res_petg.stresses.max()) > 0
    assert float(res_petg.displacements.max()) > float(res_steel.displacements.max())


def test_ai_assistant_gives_concrete_3d_printing_engineering_advice():
    q1 = chat_with_ai_assistant("What layer height should I use for PLA?")
    assert "0.20" in q1["answer"] or "0.12" in q1["answer"]
    assert q1["confidence"] >= 0.9

    q2 = chat_with_ai_assistant("Best PETG print temperature?")
    assert "230" in q2["answer"] or "235" in q2["answer"]

    q3 = chat_with_ai_assistant("How to fix warping on ABS bed adhesion?")
    assert "brim" in q3["answer"].lower() or "100" in q3["answer"]

    q4 = chat_with_ai_assistant("What clearance tolerance for sliding fit?")
    assert "0.25" in q4["answer"] or "0.30" in q4["answer"]


def test_fea_uniaxial_compression_matches_analytical_stress_and_displacement():
    """Hand-calculable uniaxial compression: 1000 N over a 20x20 mm PETG cube.

    Analytical solution (SI units):
      A = (0.02 m)^2 = 4.0e-4 m^2
      sigma = F / A = 1000 / 4.0e-4 = 2.50 MPa (2.50e6 Pa)
      E_PETG = 2.10e9 Pa, L = 0.02 m
      delta_z = sigma * L / E = 2.38095e-5 m
      SF = yield / sigma = 50e6 / 2.5e6 = 20.0
    """
    import numpy as np

    cube = trimesh.creation.box(extents=[20.0, 20.0, 20.0])
    # Uniform pressure equivalent to 1000 N on the 20x20 mm top face (z = +10 mm)
    expected_stress_pa = 1000.0 / (0.02 * 0.02)  # 2.5e6 Pa
    loads = [
        LoadCondition(
            load_type="pressure",
            magnitude=expected_stress_pa,
            direction=np.array([0.0, 0.0, -1.0]),
            location=np.array([0.0, 0.0, 10.0]),
        )
    ]
    # Roller support on bottom face (z = -10 mm) allowing free Poisson expansion,
    # plus 3 minimal constraints to remove rigid-body translation/rotation
    bcs = []
    for x in np.linspace(-10.0, 10.0, 5):
        for y in np.linspace(-10.0, 10.0, 5):
            bcs.append(
                BoundaryCondition(
                    condition_type="fixed",
                    location=np.array([x, y, -10.0]),
                    constraints=["uz"],
                )
            )
    bcs.append(
        BoundaryCondition(
            condition_type="fixed",
            location=np.array([-10.0, -10.0, -10.0]),
            constraints=["ux", "uy"],
        )
    )
    bcs.append(
        BoundaryCondition(
            condition_type="fixed",
            location=np.array([10.0, -10.0, -10.0]),
            constraints=["uy"],
        )
    )

    res = analyze_structure(cube, material_name="petg", loads=loads, boundaries=bcs)
    assert res.converged is True

    petg = MaterialProperties.common_materials()["petg"]
    expected_disp_m = expected_stress_pa * 0.02 / petg.youngs_modulus
    expected_sf = petg.yield_strength / expected_stress_pa

    max_stress = float(res.stresses.max())
    min_stress = float(res.stresses.min())
    uz_mag = float(np.max(np.abs(res.displacements[2::3])))
    min_sf = float(res.safety_factors.min())

    assert max_stress == pytest.approx(expected_stress_pa, rel=0.01)
    assert min_stress == pytest.approx(expected_stress_pa, rel=0.01)
    assert uz_mag == pytest.approx(expected_disp_m, rel=0.01)
    assert min_sf == pytest.approx(expected_sf, rel=0.01)


def test_analysis_page_and_fea_endpoint_with_petg(web_client):
    page = web_client.get("/analysis")
    assert page.status_code == 200
    html = page.data.decode("utf-8")
    for elem_id in ("analysis-3d-viewport", "feaHeatmapToggle", "feaDeformSlider", "feaLegendMax"):
        assert elem_id in html
    assert 'value="petg"' in html
    assert 'value="nylon"' in html

    cube = trimesh.creation.box(extents=[20.0, 20.0, 20.0])
    stl_bytes = cube.export(file_type="stl")

    resp_1k = web_client.post(
        "/api/simulation/analyze",
        data={
            "file": (io.BytesIO(stl_bytes), "cube.stl"),
            "material": "petg",
            "force_magnitude": "1000",
        },
        content_type="multipart/form-data",
    )
    assert resp_1k.status_code == 200
    data_1k = resp_1k.get_json()
    assert data_1k["success"] is True
    assert data_1k["material_used"] == "petg"
    # 1000 N on a 20x20 mm cube has nominal F/A = 2.5 MPa; peak under concentrated top load must be >= 2.5 MPa
    assert data_1k["analysis_result"]["max_stress"] >= 2.5e6

    resp_10k = web_client.post(
        "/api/simulation/analyze",
        data={
            "file": (io.BytesIO(stl_bytes), "cube.stl"),
            "material": "petg",
            "force_magnitude": "10000",
        },
        content_type="multipart/form-data",
    )
    assert resp_10k.status_code == 200
    data_10k = resp_10k.get_json()
    # 10,000 N on a 20x20 mm PETG cube (yield 50 MPa) must clearly exceed yield (SF < 1.0)
    assert data_10k["analysis_result"]["max_stress"] > 50e6
    assert data_10k["analysis_result"]["max_stress"] == pytest.approx(
        data_1k["analysis_result"]["max_stress"] * 10.0, rel=1e-4
    )
