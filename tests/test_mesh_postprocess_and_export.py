"""Tests for 3D Taubin smoothing, pure-stdlib 3MF/OBJ/PLY/GLB export, and /viewer postprocess APIs."""

from __future__ import annotations

import io
import zipfile
import xml.etree.ElementTree as ET

import pytest
import trimesh

from src.core.analysis.mesh_postprocess import smooth_mesh_taubin, export_mesh_format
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


def test_taubin_smoothing_preserves_watertightness_and_volume():
    sphere = trimesh.creation.icosphere(subdivisions=2, radius=10.0)
    smoothed, res = smooth_mesh_taubin(sphere, iterations=8)

    assert res.watertight is True
    assert smoothed.is_watertight and smoothed.is_volume
    assert abs(res.volume_change_pct) < 5.0
    assert abs(float(smoothed.bounds[0][2])) < 1e-5


def test_export_mesh_3mf_and_other_formats():
    cube = trimesh.creation.box(extents=[20.0, 20.0, 20.0])

    data_3mf, mime_3mf = export_mesh_format(cube, "3mf", model_name="test_cube")
    assert "3dmodel" in mime_3mf
    with zipfile.ZipFile(io.BytesIO(data_3mf), "r") as zf:
        names = set(zf.namelist())
        assert {"[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model"} <= names
        root = ET.fromstring(zf.read("3D/3dmodel.model"))
        ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
        verts = root.findall(".//m:vertex", ns)
        tris = root.findall(".//m:triangle", ns)
        assert len(verts) == len(cube.vertices)
        assert len(tris) == len(cube.faces)

    for fmt in ("obj", "ply", "glb", "stl", "off"):
        raw, _ = export_mesh_format(cube, fmt)
        assert len(raw) > 50


def test_web_api_smooth_and_multi_format_convert(web_client):
    sphere = trimesh.creation.icosphere(subdivisions=2, radius=10.0)
    up = web_client.post(
        "/api/upload",
        data={"file": (io.BytesIO(sphere.export(file_type="stl")), "sphere.stl")},
        content_type="multipart/form-data",
    )
    assert up.status_code == 200
    file_id = up.get_json()["file_id"]

    # Smooth endpoint
    sm = web_client.post(f"/api/mesh/smooth/{file_id}", json={"iterations": 6})
    assert sm.status_code == 200
    sd = sm.get_json()
    assert sd["smoothing"]["watertight"] is True
    dl_sm = web_client.get(sd["stl_url"])
    assert dl_sm.status_code == 200
    assert trimesh.load(io.BytesIO(dl_sm.data), file_type="stl").is_watertight

    # Convert to 3MF and OBJ
    for fmt in ("3mf", "obj", "glb"):
        cv = web_client.post(f"/api/mesh/convert/{sd['file_id']}", json={"format": fmt})
        assert cv.status_code == 200
        cd = cv.get_json()
        assert cd["format"] == fmt
        assert cd["size_bytes"] > 100
        dl = web_client.get(cd["download_url"])
        assert dl.status_code == 200
        if fmt == "3mf":
            with zipfile.ZipFile(io.BytesIO(dl.data), "r") as zf:
                assert "3D/3dmodel.model" in zf.namelist()

    # Viewer page exposes new controls
    page = web_client.get("/viewer")
    assert page.status_code == 200
    html = page.data.decode("utf-8")
    for elem_id in ("clipAxisSelect", "clipPositionSlider", "applySmoothBtn", "exportFormatSelect", "exportMeshBtn"):
        assert elem_id in html
