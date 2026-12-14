"""Tests for 3D Material Library, Cost Estimator, and 3D Workflow Pipeline."""

from __future__ import annotations

import io
import pytest
import trimesh

from src.core.materials import MaterialDatabase, MaterialPresetManager
from src.web.app import create_app


@pytest.fixture
def web_client(tmp_path):
    """Create a Flask test client backed by isolated temp directories."""
    app = create_app()
    app.config.update(
        {
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "UPLOAD_FOLDER": tmp_path / "uploads",
            "RESULTS_FOLDER": tmp_path / "results",
            "MATERIAL_DB_PATH": tmp_path / "materials.db",
        }
    )
    (tmp_path / "uploads").mkdir(parents=True, exist_ok=True)
    (tmp_path / "results").mkdir(parents=True, exist_ok=True)
    return app.test_client()


def test_default_material_presets_seed_without_error(tmp_path):
    """Verify all 10 built-in material presets initialize cleanly."""
    db = MaterialDatabase(tmp_path / "materials.db")
    MaterialPresetManager(db).initialize_default_materials()
    mats = db.list_all_materials()
    assert len(mats) >= 10
    ids = {m.id for m in mats}
    assert {"pla_standard", "abs_standard", "petg_standard", "recycled_pla", "bio_pet", "hemp_pla"} <= ids


def test_materials_api_list_filter_create_and_estimate(web_client):
    """Test GET/POST /api/materials and STL/volume cost estimation."""
    resp = web_client.get("/api/materials")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert data["count"] >= 10

    # Filter by category
    sus_resp = web_client.get("/api/materials?category=sustainable")
    assert sus_resp.status_code == 200
    assert sus_resp.get_json()["count"] >= 3

    # Search
    q_resp = web_client.get("/api/materials?q=nylon")
    assert q_resp.status_code == 200
    assert any(m["id"] == "nylon_pa12" for m in q_resp.get_json()["materials"])

    # Create custom material
    create_resp = web_client.post(
        "/api/materials",
        json={
            "name": "CF-PETG Pro",
            "nozzle_temperature": 250,
            "bed_temperature": 80,
            "density_g_cm3": 1.30,
            "cost_per_kg": 65.0,
        },
    )
    assert create_resp.status_code == 201
    custom_id = create_resp.get_json()["material"]["id"]

    # Estimate cost by volume JSON
    est_json = web_client.post(
        "/api/materials/estimate-cost",
        json={"material_id": custom_id, "volume_cm3": 20.0, "infill_percent": 25},
    )
    assert est_json.status_code == 200
    ej = est_json.get_json()
    assert ej["weight_grams"] > 0
    assert ej["filament_length_m"] > 0
    assert ej["estimated_cost_usd"] > 0

    # Estimate cost from real binary STL upload
    cube = trimesh.creation.box(extents=[20.0, 20.0, 20.0])  # 8 cm^3
    stl_bytes = cube.export(file_type="stl")
    est_stl = web_client.post(
        "/api/materials/estimate-cost",
        data={
            "file": (io.BytesIO(stl_bytes), "cube.stl"),
            "material_id": "pla_standard",
            "infill_percent": "20",
        },
        content_type="multipart/form-data",
    )
    assert est_stl.status_code == 200
    es = est_stl.get_json()
    assert abs(es["input_volume_cm3"] - 8.0) < 0.1
    assert es["weight_grams"] > 0


def test_workflow_pipeline_runs_end_to_end_on_broken_stl(web_client):
    """Test POST /api/workflows/run repairs, slices, and records a real STL workflow."""
    cube = trimesh.creation.box(extents=[20.0, 20.0, 10.0])
    broken = trimesh.Trimesh(vertices=cube.vertices.copy(), faces=cube.faces[:-2].copy())
    assert not broken.is_watertight
    stl_bytes = broken.export(file_type="stl")

    run_resp = web_client.post(
        "/api/workflows/run",
        data={
            "file": (io.BytesIO(stl_bytes), "broken_box.stl"),
            "material_id": "pla_standard",
            "layer_height": "0.4",
            "infill_density": "20",
            "auto_repair": "true",
            "auto_slice": "true",
        },
        content_type="multipart/form-data",
    )
    assert run_resp.status_code == 200
    wf = run_resp.get_json()["workflow"]
    assert wf["status"] == "completed"
    assert len(wf["stages"]) == 4
    assert wf["repaired_stl_url"].startswith("/results/")
    assert wf["repair_pipeline"]["sequence"] == ["validate", "repair", "revalidate"]
    assert "fill_holes" in wf["repair_pipeline"]["repair_plan"]
    assert wf["repair_diff"]["state_transitions"]["watertight"] == {
        "before": False,
        "after": True,
    }
    assert wf["repair_diff"]["shape_changed"] is True
    assert wf["gcode_url"].startswith("/results/")
    assert wf["slice"]["total_layers"] > 0
    assert wf["cost_estimate"]["weight_grams"] > 0

    # Both artifacts download cleanly
    assert web_client.get(wf["repaired_stl_url"]).status_code == 200
    gcode_dl = web_client.get(wf["gcode_url"])
    assert gcode_dl.status_code == 200
    assert b"G1 " in gcode_dl.data

    # Workflow appears in GET /api/workflows
    list_resp = web_client.get("/api/workflows")
    assert list_resp.status_code == 200
    ldata = list_resp.get_json()
    assert ldata["stats"]["completed_today"] >= 1
    assert any(item["id"] == wf["id"] for item in ldata["workflows"])


def test_materials_and_workflow_pages_render_without_inline_onclick(web_client):
    """Verify /materials and /workflow render cleanly with CSP-safe controls."""
    from pathlib import Path

    m_resp = web_client.get("/materials")
    assert m_resp.status_code == 200
    m_html = m_resp.get_data(as_text=True)
    assert 'id="materialSearchInput"' in m_html
    assert 'id="estimateCostBtn"' in m_html

    w_resp = web_client.get("/workflow")
    assert w_resp.status_code == 200
    w_html = w_resp.get_data(as_text=True)
    assert 'id="newWorkflowBtn"' in w_html
    assert 'id="runWorkflowSubmitBtn"' in w_html

    templates_dir = Path(__file__).resolve().parents[1] / "src" / "web" / "templates"
    assert "onclick=" not in (templates_dir / "material_manager.html").read_text(encoding="utf-8")
    assert "onclick=" not in (templates_dir / "workflow_dashboard.html").read_text(encoding="utf-8")
