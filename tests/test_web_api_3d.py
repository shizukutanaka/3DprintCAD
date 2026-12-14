"""End-to-end tests for the 3D Web API, automation, and slicing pipelines."""
from __future__ import annotations

import io
from pathlib import Path

import pytest
import trimesh

from src.core.analysis.ai_defect_detector import detect_defects_with_ai
from src.core.analysis.mesh_validator import MeshValidationSettings, validate_mesh
from src.core.automation import BatchProcessor
from src.core.slicing import GcodeGenerator, GcodeSettings, SliceSettings, SlicingEngine
from src.web.app import create_app


@pytest.fixture
def valid_cube_mesh() -> trimesh.Trimesh:
    mesh = trimesh.creation.box(extents=[20.0, 20.0, 10.0])
    mesh.apply_translation([10.0, 10.0, 5.0])
    return mesh


@pytest.fixture
def broken_cube_mesh(valid_cube_mesh: trimesh.Trimesh) -> trimesh.Trimesh:
    broken = valid_cube_mesh.copy()
    broken.faces = broken.faces[:-1]
    return broken


@pytest.fixture
def web_client(tmp_path: Path):
    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    upload_dir = tmp_path / "uploads"
    results_dir = tmp_path / "results"
    upload_dir.mkdir()
    results_dir.mkdir()
    app.config["UPLOAD_FOLDER"] = upload_dir
    app.config["RESULTS_FOLDER"] = results_dir
    return app.test_client()


def _stl_bytes(mesh: trimesh.Trimesh) -> bytes:
    return mesh.export(file_type="stl")


class TestWebAPI3DWorkflows:
    """Exercise all 3D processing endpoints against real STL meshes."""

    def test_upload_validate_repair_slice_workflow(self, web_client, valid_cube_mesh):
        stl_data = _stl_bytes(valid_cube_mesh)

        # 1. Upload with auto-validation
        resp = web_client.post(
            "/api/upload",
            data={"file": (io.BytesIO(stl_data), "cube.stl")},
            content_type="multipart/form-data",
            environ_base={"REMOTE_ADDR": "10.1.0.1"},
        )
        assert resp.status_code == 200
        payload = resp.get_json()
        file_id = payload["file_id"]
        assert payload["validation"]["is_valid"] is True
        assert payload["validation"]["mesh_stats"]["vertex_count"] == 8
        assert payload["validation"]["mesh_stats"]["face_count"] == 12
        assert payload["recommendations"] is not None

        # 2. Explicit validation with custom settings
        resp_val = web_client.post(
            f"/api/validate/{file_id}",
            json={
                "min_wall_thickness": 0.8,
                "min_feature_size": 0.4,
                "max_overhang_angle": 60,
            },
            environ_base={"REMOTE_ADDR": "10.1.0.2"},
        )
        assert resp_val.status_code == 200
        val_data = resp_val.get_json()
        assert val_data["validation"]["is_valid"] is True
        assert val_data["validation"]["mesh_stats"]["face_count"] == 12

        # 3. Repair endpoint
        resp_rep = web_client.post(
            f"/api/repair/{file_id}",
            json={"aggressive": False},
            environ_base={"REMOTE_ADDR": "10.1.0.3"},
        )
        assert resp_rep.status_code == 200
        rep_data = resp_rep.get_json()
        assert rep_data["success"] is True
        assert rep_data["validation"]["is_valid"] is True
        assert "repair_summary" in rep_data
        assert rep_data["repair_pipeline"]["sequence"] == ["validate", "repair", "revalidate"]
        assert rep_data["repair_pipeline"]["repair_plan"][0] == "remove_duplicates"
        assert rep_data["repair_pipeline"]["repair_plan"][-1] == "fix_normals"
        assert rep_data["repair_diff"]["before"]["vertex_count"] == 8
        assert rep_data["repair_diff"]["after"]["vertex_count"] == 8
        assert rep_data["repair_diff"]["state_transitions"]["watertight"] == {
            "before": True,
            "after": True,
        }
        assert rep_data["repair_diff"]["shape_changed"] is False

        # 4. Slice endpoint
        resp_slice = web_client.post(
            f"/api/slice/{file_id}",
            json={
                "layer_height": 0.5,
                "infill_density": 20,
                "print_speed": 50,
            },
            environ_base={"REMOTE_ADDR": "10.1.0.4"},
        )
        assert resp_slice.status_code == 200
        slice_data = resp_slice.get_json()
        assert slice_data["total_layers"] > 0
        assert len(slice_data["layer_data"]) > 0
        first_layer = slice_data["layer_data"][0]
        assert first_layer["z"] > 0
        assert first_layer["perimeters"] > 0

    def test_auto_repair_broken_mesh(self, web_client, broken_cube_mesh):
        stl_data = _stl_bytes(broken_cube_mesh)

        resp_up = web_client.post(
            "/api/upload",
            data={"file": (io.BytesIO(stl_data), "broken.stl")},
            content_type="multipart/form-data",
            environ_base={"REMOTE_ADDR": "10.2.0.1"},
        )
        assert resp_up.status_code == 200
        up_data = resp_up.get_json()
        assert up_data["validation"]["is_valid"] is False
        assert up_data["auto_repairable"] is True

        resp_ar = web_client.post(
            f"/api/auto-repair/{up_data['file_id']}",
            json={},
            environ_base={"REMOTE_ADDR": "10.2.0.2"},
        )
        assert resp_ar.status_code == 200
        ar_data = resp_ar.get_json()
        assert ar_data["success"] is True
        assert ar_data["repaired"] is True
        assert ar_data["improvement"]["issues_after"] < ar_data["improvement"]["issues_before"]
        assert ar_data["repair_pipeline"]["sequence"] == ["validate", "repair", "revalidate"]
        assert "fill_holes" in ar_data["repair_pipeline"]["repair_plan"]
        assert ar_data["repair_diff"]["state_transitions"]["watertight"] == {
            "before": False,
            "after": True,
        }
        assert ar_data["repair_diff"]["shape_changed"] is True
        dl_rep = web_client.get(
            f"/results/{up_data['file_id']}_repaired.stl",
            environ_base={"REMOTE_ADDR": "10.2.0.3"},
        )
        assert dl_rep.status_code == 200
        assert len(dl_rep.data) > 0

    def test_batch_endpoint(self, web_client, valid_cube_mesh, broken_cube_mesh):
        resp = web_client.post(
            "/api/batch",
            data={
                "files": [
                    (io.BytesIO(_stl_bytes(valid_cube_mesh)), "good.stl"),
                    (io.BytesIO(_stl_bytes(broken_cube_mesh)), "broken.stl"),
                ]
            },
            content_type="multipart/form-data",
            environ_base={"REMOTE_ADDR": "10.3.0.1"},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["processed"] == 2
        by_name = {item["filename"]: item for item in data["results"]}
        assert by_name["good.stl"]["success"] is True
        assert by_name["good.stl"]["is_valid"] is True
        assert by_name["broken.stl"]["success"] is True
        assert by_name["broken.stl"]["is_valid"] is False

    def test_topology_optimization_endpoint(self, web_client, valid_cube_mesh):
        resp = web_client.post(
            "/api/topology/optimize",
            data={
                "file": (io.BytesIO(_stl_bytes(valid_cube_mesh)), "cube.stl"),
                "volume_fraction": "0.5",
                "max_iterations": "10",
            },
            content_type="multipart/form-data",
            environ_base={"REMOTE_ADDR": "10.4.0.1"},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        opt = data["optimization_result"]
        assert opt["iterations_used"] > 0
        assert opt["final_objective"] > 0.0
        assert 0.4 <= opt["final_volume_fraction"] <= 0.6
        assert "download_url" in data
        model_id = data["id"]

        dl = web_client.get(
            f"/api/download/optimized/{model_id}",
            environ_base={"REMOTE_ADDR": "10.4.0.2"},
        )
        assert dl.status_code == 200
        assert len(dl.data) > 0
        opt_mesh = trimesh.load(io.BytesIO(dl.data), file_type="stl")
        assert opt_mesh.is_watertight
        assert opt_mesh.is_volume
        assert len(opt_mesh.faces) > len(valid_cube_mesh.faces)
        assert 0.35 * valid_cube_mesh.volume <= abs(opt_mesh.volume) <= 0.65 * valid_cube_mesh.volume

    def test_structural_simulation_endpoint(self, web_client, valid_cube_mesh):
        resp = web_client.post(
            "/api/simulation/analyze",
            data={
                "file": (io.BytesIO(_stl_bytes(valid_cube_mesh)), "cube.stl"),
                "material": "steel",
                "force_magnitude": "1000",
            },
            content_type="multipart/form-data",
            environ_base={"REMOTE_ADDR": "10.4.1.1"},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["analysis_result"]["converged"] is True
        assert data["analysis_result"]["max_displacement"] > 0.0
        assert data["analysis_result"]["max_stress"] > 0.0
        assert data["analysis_result"]["max_strain"] > 0.0
        assert data["material_used"] == "steel"

    def test_ai_generate_and_chat_endpoints(self, web_client):
        resp_gen = web_client.post(
            "/api/ai/generate-3d",
            json={"prompt": "20mm cube"},
            environ_base={"REMOTE_ADDR": "10.5.0.1"},
        )
        assert resp_gen.status_code == 200
        gen_data = resp_gen.get_json()
        assert gen_data["success"] is True
        assert "download_url" in gen_data

        dl = web_client.get(
            f"/api/download/generated/{gen_data['id']}",
            environ_base={"REMOTE_ADDR": "10.5.0.2"},
        )
        assert dl.status_code == 200
        assert len(dl.data) > 0

        resp_chat = web_client.post(
            "/api/ai/chat",
            json={"query": "what layer height for PLA?"},
            environ_base={"REMOTE_ADDR": "10.5.0.3"},
        )
        assert resp_chat.status_code == 200
        assert "answer" in resp_chat.get_json()


class TestAutomationAndSlicing:
    """Verify AutoValidator, AutoRepair, BatchProcessor, and Slicing->Gcode pipeline."""

    def test_batch_processor_directory(self, tmp_path: Path, valid_cube_mesh, broken_cube_mesh):
        in_dir = tmp_path / "in"
        out_dir = tmp_path / "out"
        in_dir.mkdir()
        out_dir.mkdir()
        valid_cube_mesh.export(str(in_dir / "valid.stl"))
        broken_cube_mesh.export(str(in_dir / "broken.stl"))

        processor = BatchProcessor(auto_repair=True, auto_validate=True)
        report = processor.process_directory(in_dir, output_dir=out_dir)
        assert report["success"] is True
        assert report["processed"] == 2
        assert report["valid"] == 1
        assert report["repaired"] == 1

    def test_slicing_and_gcode_generation(self, valid_cube_mesh):
        engine = SlicingEngine(SliceSettings(layer_height=0.5, infill_density=20.0))
        slicing_result = engine.slice_mesh(valid_cube_mesh)
        assert slicing_result.total_layers > 0
        assert slicing_result.total_print_time_seconds > 0

        generator = GcodeGenerator(GcodeSettings())
        gcode_result = generator.generate_gcode(slicing_result.layers)
        assert gcode_result.success is True
        assert len(gcode_result.layers) == len(slicing_result.layers)

    def test_ai_defect_detector_no_unfitted_scaler_errors(self, valid_cube_mesh, caplog):
        with caplog.at_level("ERROR"):
            defects = detect_defects_with_ai(valid_cube_mesh)
        assert isinstance(defects, list)
        assert "StandardScaler instance is not fitted yet" not in caplog.text

    def test_validation_result_to_dict_and_is_valid(self, valid_cube_mesh):
        result = validate_mesh(valid_cube_mesh, settings=MeshValidationSettings())
        assert result.is_valid is result.success
        payload = result.to_dict()
        assert payload["is_valid"] is result.success
        assert payload["success"] is result.success

    def test_web_ui_csrf_csp_and_static_assets(self, tmp_path: Path, valid_cube_mesh):
        import re

        app = create_app()
        app.config["UPLOAD_FOLDER"] = tmp_path / "uploads"
        app.config["RESULTS_FOLDER"] = tmp_path / "results"
        app.config["UPLOAD_FOLDER"].mkdir()
        app.config["RESULTS_FOLDER"].mkdir()
        client = app.test_client()

        resp_home = client.get("/")
        assert resp_home.status_code == 200
        html = resp_home.get_data(as_text=True)
        match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
        assert match is not None
        csrf_token = match.group(1)

        csp = resp_home.headers.get("Content-Security-Policy", "")
        assert "script-src 'self' 'unsafe-inline'" in csp
        assert "'nonce-" not in csp

        resp_analysis = client.get("/analysis")
        assert resp_analysis.status_code == 200

        for asset in (
            "/static/css/bootstrap.min.css",
            "/static/css/bootstrap-icons.css",
            "/static/js/bootstrap.bundle.min.js",
            "/static/js/axios.min.js",
            "/static/js/ai-features.js",
        ):
            assert client.get(asset).status_code == 200

        resp_up = client.post(
            "/api/upload",
            data={"file": (io.BytesIO(_stl_bytes(valid_cube_mesh)), "cube.stl")},
            headers={"X-CSRFToken": csrf_token},
            content_type="multipart/form-data",
            environ_base={"REMOTE_ADDR": "10.6.0.1"},
        )
        assert resp_up.status_code == 200
        assert resp_up.get_json()["validation"]["is_valid"] is True

    def test_3d_viewer_route_assets_and_upload_lookup(self, web_client, valid_cube_mesh):
        resp_viewer = web_client.get("/viewer")
        assert resp_viewer.status_code == 200
        viewer_html = resp_viewer.get_data(as_text=True)
        assert "cdn.jsdelivr.net" not in viewer_html
        assert "/static/js/three/three.min.js" in viewer_html
        assert "/static/js/three/OrbitControls.js" in viewer_html
        assert "/static/js/three/STLLoader.js" in viewer_html

        for asset in (
            "/static/js/three/three.min.js",
            "/static/js/three/OrbitControls.js",
            "/static/js/three/STLLoader.js",
        ):
            assert web_client.get(asset).status_code == 200

        up = web_client.post(
            "/api/upload",
            data={"file": (io.BytesIO(_stl_bytes(valid_cube_mesh)), "viewer_cube.stl")},
            content_type="multipart/form-data",
            environ_base={"REMOTE_ADDR": "10.7.0.1"},
        )
        assert up.status_code == 200
        file_id = up.get_json()["file_id"]

        fetched = web_client.get(
            f"/uploads/{file_id}",
            environ_base={"REMOTE_ADDR": "10.7.0.2"},
        )
        assert fetched.status_code == 200
        loaded = trimesh.load(io.BytesIO(fetched.data), file_type="stl")
        assert loaded.is_watertight
        assert len(loaded.faces) == len(valid_cube_mesh.faces)

        # Empty-body validation (as called by /viewer live analysis) must use defaults, not None
        val_empty = web_client.post(
            f"/api/validate/{file_id}",
            json={},
            environ_base={"REMOTE_ADDR": "10.7.0.3"},
        )
        assert val_empty.status_code == 200
        vdata = val_empty.get_json()["validation"]
        assert vdata["is_valid"] is True
        assert vdata["mesh_stats"]["is_watertight"] is True
        assert vdata["mesh_stats"]["volume_mm3"] > 0.0

    def test_slicer_page_and_gcode_export(self, web_client, valid_cube_mesh):
        resp_slicer = web_client.get("/slicer")
        assert resp_slicer.status_code == 200
        html = resp_slicer.get_data(as_text=True)
        assert "/static/js/three/three.min.js" in html
        assert 'id="exportGcodeBtn"' in html

        up = web_client.post(
            "/api/upload",
            data={"file": (io.BytesIO(_stl_bytes(valid_cube_mesh)), "slice_cube.stl")},
            content_type="multipart/form-data",
            environ_base={"REMOTE_ADDR": "10.8.0.1"},
        )
        assert up.status_code == 200
        file_id = up.get_json()["file_id"]

        sl = web_client.post(
            f"/api/slice/{file_id}",
            json={
                "layer_height": 0.5,
                "infill_density": 20,
                "infill_pattern": "cubic",
                "perimeter_count": 3,
                "print_speed": 50,
                "support_enabled": True,
                "retraction_enabled": True,
            },
            environ_base={"REMOTE_ADDR": "10.8.0.2"},
        )
        assert sl.status_code == 200
        sdata = sl.get_json()
        assert sdata["total_layers"] > 0
        assert sdata["print_time_hours"] > 0
        assert sdata["material_grams"] > 0
        assert sdata["gcode_lines"] > 50
        assert sdata["gcode_commands"] > 50
        assert sdata["gcode_url"] and sdata["gcode_url"].startswith("/results/")
        assert len(sdata["layer_data"]) == sdata["total_layers"]
        # Centered STL must be placed on the build plate (Z >= 0)
        assert all(layer["z"] > 0.0 for layer in sdata["layer_data"])

        dl = web_client.get(
            sdata["gcode_url"],
            environ_base={"REMOTE_ADDR": "10.8.0.3"},
        )
        assert dl.status_code == 200
        gcode_text = dl.get_data(as_text=True)
        assert "G21" in gcode_text
        assert "G90" in gcode_text
        assert "G1 " in gcode_text
        import re
        z_moves = [float(m) for m in re.findall(r"G[01]\b[^\n;]*\bZ(-?\d+(?:\.\d+)?)", gcode_text)]
        assert len(z_moves) > 0
        assert all(z >= 0.0 for z in z_moves), f"Negative Z move found in G-code: {min(z_moves)}"
