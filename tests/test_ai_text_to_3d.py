"""Tests for procedural watertight Text-to-3D CAD generation and AI web features."""

from __future__ import annotations

import io
import os
import pytest
import trimesh

from src.core.ai_text_to_3d import TextTo3DGenerator, TextTo3DRequest


@pytest.fixture
def web_client(tmp_path):
    os.environ["TESTING"] = "1"
    from src.web.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["UPLOAD_FOLDER"] = tmp_path / "uploads"
    app.config["RESULTS_FOLDER"] = tmp_path / "results"
    app.config["UPLOAD_FOLDER"].mkdir(exist_ok=True)
    app.config["RESULTS_FOLDER"].mkdir(exist_ok=True)
    return app.test_client()


class TestProceduralTextTo3D:
    @pytest.mark.parametrize(
        "prompt,expected_shape,min_faces",
        [
            ("a cube of size 20mm", "cube", 12),
            ("a hollow cube of size 20mm", "cube", 20),
            ("a hollow box 40x30x20mm", "box", 20),
            ("a hollow cylinder with radius 12mm and height 25mm", "cylinder", 100),
            ("a gear with 12 teeth and module 2mm", "gear", 200),
            ("a 16-tooth spur gear with module 1.5mm", "gear", 250),
            ("a bolt m6x20", "bolt", 80),
            ("a hex nut m8", "nut", 80),
            ("a washer with outer radius 15mm and inner radius 6mm and height 3mm", "washer", 120),
            ("an l-bracket 40x30x15", "bracket", 16),
            ("a flange with diameter 50mm and 4 holes", "flange", 200),
            ("a cube of size 20mm with 2 holes", "perforated_shape", 80),
            ("a cylinder with radius 15mm and height 10mm with 4 holes", "perforated_shape", 200),
        ],
    )
    def test_procedural_cad_shapes_are_watertight_and_on_bed(self, prompt, expected_shape, min_faces):
        gen = TextTo3DGenerator()
        result = gen.generate_from_text(TextTo3DRequest(text_prompt=prompt))
        assert result.success
        assert result.metadata["parsed_description"]["shape_type"] == expected_shape
        assert result.metadata["is_watertight"] is True
        mesh = result.mesh
        assert len(mesh.faces) >= min_faces
        assert mesh.is_watertight is True
        assert mesh.is_volume is True
        assert mesh.volume > 0.0
        assert abs(float(mesh.bounds[0][2])) < 1e-6

    def test_hollow_and_perforated_volumes_are_less_than_solid(self):
        gen = TextTo3DGenerator()
        solid = gen.generate_from_text(TextTo3DRequest(text_prompt="a cube of size 20mm")).mesh
        hollow = gen.generate_from_text(TextTo3DRequest(text_prompt="a hollow cube of size 20mm")).mesh
        perforated = gen.generate_from_text(TextTo3DRequest(text_prompt="a cube of size 20mm with 2 holes")).mesh

        assert solid.volume == pytest.approx(8000.0, rel=1e-3)
        assert 1000.0 < hollow.volume < solid.volume * 0.8
        assert 4000.0 < perforated.volume < solid.volume * 0.95

    def test_web_ai_generate_download_and_chat(self, web_client):
        resp = web_client.post(
            "/api/ai/generate-3d",
            json={"prompt": "a gear with 12 teeth and module 2mm"},
            environ_base={"REMOTE_ADDR": "10.9.0.1"},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["metadata"]["is_watertight"] is True
        assert data["metadata"]["face_count"] >= 200
        model_id = data["id"]

        dl = web_client.get(
            f"/api/download/generated/{model_id}",
            environ_base={"REMOTE_ADDR": "10.9.0.2"},
        )
        assert dl.status_code == 200
        loaded = trimesh.load(io.BytesIO(dl.data), file_type="stl")
        assert loaded.is_watertight is True
        assert loaded.is_volume is True
        assert abs(float(loaded.bounds[0][2])) < 1e-5

        chat = web_client.post(
            "/api/ai/chat",
            json={"query": "What layer height should I use for PLA?"},
            environ_base={"REMOTE_ADDR": "10.9.0.3"},
        )
        assert chat.status_code == 200
        assert chat.get_json().get("answer")

        js = web_client.get("/static/js/ai-features.js").get_data(as_text=True)
        assert "X-CSRFToken" in js
        assert "/viewer?url=" in js
        assert "/api/download/generated/${result.id || 'model'}.stl" not in js
