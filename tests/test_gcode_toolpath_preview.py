"""Tests for 3D G-code toolpath parsing, preview API endpoints, and /slicer toolpath UI."""

from __future__ import annotations

import io
import pytest
import trimesh

from src.core.slicing.gcode_preview import parse_gcode_toolpaths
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


def test_parse_gcode_toolpaths_absolute_and_relative_modes():
    gcode = """
    G21 ; mm
    G90 ; absolute xyz
    M82 ; absolute E
    G92 E0
    G1 X0 Y0 Z0.2 F1500 ; Prime line
    G1 X50 Y0 E5.0 F1200 ; Prime line
    G92 E0
    ;LAYER:0
    G0 X10 Y10 Z0.2 F6000 ; Travel to Perimeter
    G1 X30 Y10 E1.0 F1800
    G1 X30 Y30 E2.0
    G0 X12 Y12 F6000 ; Travel to Infill
    G1 X28 Y28 E3.5 F2400
    ;LAYER:1
    M83 ; switch to relative E
    G1 Z0.4 F6000 ; Move to layer 1
    ;TYPE:SUPPORT
    G0 X5 Y5 F6000
    G1 X5 Y15 E0.8 F1800
    """
    res = parse_gcode_toolpaths(gcode)
    assert res.layer_count == 2
    assert res.z_min == pytest.approx(0.2, abs=1e-3)
    assert res.z_max == pytest.approx(0.4, abs=1e-3)
    # Prime line must be excluded from extrusion total: 1.0 + 1.0 + 1.5 + 0.8 = 4.3 mm
    assert res.total_extrusion_mm == pytest.approx(4.3, abs=1e-3)
    assert res.segment_counts["perimeter"] == 2
    assert res.segment_counts["infill"] == 1
    assert res.segment_counts["support"] == 1
    assert res.segment_counts["travel"] >= 2
    assert res.bounds_min == (5.0, 5.0, 0.2)
    assert res.bounds_max == (30.0, 30.0, 0.4)


def test_slice_and_gcode_preview_endpoints_end_to_end(web_client):
    page = web_client.get("/slicer")
    assert page.status_code == 200
    html = page.data.decode("utf-8")
    for elem_id in (
        "slicerOpenGcodeBtn",
        "toggleToolpathViewBtn",
        "playLayersBtn",
        "showTravelToggle",
        "toolpathLegendBar",
    ):
        assert elem_id in html

    # Upload a real 20 mm cube STL and slice it
    cube = trimesh.creation.box(extents=[20.0, 20.0, 20.0])
    up = web_client.post(
        "/api/upload",
        data={"file": (io.BytesIO(cube.export(file_type="stl")), "cube20.stl")},
        content_type="multipart/form-data",
    )
    assert up.status_code == 200
    file_id = up.get_json()["file_id"]

    sl = web_client.post(
        f"/api/slice/{file_id}",
        json={"layer_height": 0.4, "infill_density": 20, "perimeter_count": 2},
    )
    assert sl.status_code == 200
    sl_data = sl.get_json()
    gcode_url = sl_data["gcode_url"]
    assert gcode_url.endswith(".gcode")
    filename = gcode_url.split("/")[-1]

    # Fetch 3D toolpath preview for the generated G-code
    prev = web_client.get(f"/api/gcode/preview/{filename}")
    assert prev.status_code == 200
    prev_data = prev.get_json()
    assert prev_data["success"] is True
    p = prev_data["preview"]
    assert p["layer_count"] >= 40
    assert p["z_min"] > 0
    assert p["z_max"] == pytest.approx(20.0, abs=0.5)
    assert p["total_extrusion_mm"] > 0
    assert p["segment_counts"]["perimeter"] > 0
    assert p["segment_counts"]["infill"] > 0

    # Every layer's reported Z must match the actual extrusion Z of its segments (no Z-hop drift)
    for layer in p["layers"]:
        ext_segs = layer["perimeter"] + layer["infill"] + layer["support"]
        if ext_segs:
            assert layer["z"] == pytest.approx(ext_segs[0][5], abs=1e-3)

    # Path traversal and non-gcode extensions rejected
    bad_ext = web_client.get("/api/gcode/preview/secret.txt")
    assert bad_ext.status_code == 400
    bad_trav = web_client.get("/api/gcode/preview/..%2Fsecret.gcode")
    assert bad_trav.status_code in (400, 404)


def test_layer_z_ignores_zhop_travel_before_extrusion():
    gcode = """
    G90
    M82
    ;LAYER:0
    G0 Z0.400 F6000 ; Z-hop before layer 0 travel
    G0 X10 Y10 F6000 ; Travel to Perimeter
    G1 Z0.200 F6000 ; Un-hop to layer 0
    G1 X30 Y10 E1.0 F1800
    ;LAYER:1
    G0 Z0.600 F6000 ; Z-hop before layer 1 travel
    G0 X10 Y10 F6000 ; Travel to Perimeter
    G1 Z0.400 F6000 ; Un-hop to layer 1
    G1 X30 Y10 E2.0 F1800
    """
    res = parse_gcode_toolpaths(gcode)
    assert res.layer_count == 2
    assert res.layers[0]["z"] == pytest.approx(0.2, abs=1e-3)
    assert res.layers[1]["z"] == pytest.approx(0.4, abs=1e-3)


def test_gcode_preview_upload_endpoint(web_client):
    sample_gcode = b"G90\nM82\n;LAYER:0\nG0 X0 Y0 Z0.2\nG1 X10 Y0 E1.0\nG1 X10 Y10 E2.0\n"
    resp = web_client.post(
        "/api/gcode/preview",
        data={"file": (io.BytesIO(sample_gcode), "sample.gcode")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert data["preview"]["layer_count"] == 1
    assert data["preview"]["segment_counts"]["perimeter"] == 2
