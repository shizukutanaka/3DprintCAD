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


def test_analysis_page_and_fea_endpoint_with_petg(web_client):
    page = web_client.get("/analysis")
    assert page.status_code == 200
    html = page.data.decode("utf-8")
    for elem_id in ("analysis-3d-viewport", "feaHeatmapToggle", "feaDeformSlider", "feaLegendMax"):
        assert elem_id in html
    assert 'value="petg"' in html
    assert 'value="nylon"' in html

    cube = trimesh.creation.box(extents=[20.0, 20.0, 20.0])
    resp = web_client.post(
        "/api/simulation/analyze",
        data={
            "file": (io.BytesIO(cube.export(file_type="stl")), "cube.stl"),
            "material": "petg",
            "force_magnitude": "500",
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert data["material_used"] == "petg"
    assert data["analysis_result"]["max_stress"] > 0
