"""Regression and API tests for 3D Gyroid TPMS infill, adaptive layers, and bed adhesion."""

from __future__ import annotations

import io
import os
import sys

import numpy as np
import pytest
import trimesh

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.core.slicing.gcode_generator import GcodeGenerator, GcodeSettings
from src.core.slicing.slicing_engine import InfillPattern, LayerData, SliceSettings, SlicingEngine
from src.web.app import create_app


def _make_sphere_stl_bytes(radius: float = 10.0) -> bytes:
    mesh = trimesh.creation.icosphere(subdivisions=3, radius=radius)
    mesh.apply_translation([0.0, 0.0, radius])
    buf = io.BytesIO()
    mesh.export(buf, file_type="stl")
    return buf.getvalue()


def test_true_3d_gyroid_tpms_infill_waves_and_z_phase_shift():
    from shapely.geometry import box as shapely_box

    engine = SlicingEngine(SliceSettings(infill_pattern=InfillPattern.GYROID, infill_density=25.0))
    square = shapely_box(0.0, 0.0, 20.0, 20.0)

    lines_z1 = engine._generate_gyroid_infill(square, spacing=2.0, z=1.0)
    lines_z2 = engine._generate_gyroid_infill(square, spacing=2.0, z=2.5)

    assert len(lines_z1) >= 2
    assert len(lines_z2) >= 2

    # Verify true 2D curvature: at least one gyroid polyline varies in BOTH X and Y
    has_curved = False
    for poly in lines_z1:
        pts = np.asarray(poly)
        if len(pts) >= 4:
            x_span = float(np.ptp(pts[:, 0]))
            y_span = float(np.ptp(pts[:, 1]))
            if x_span > 0.5 and y_span > 0.5:
                has_curved = True
                break
    assert has_curved, "Gyroid infill must form 2D wavy iso-contours, not straight lines"

    # Verify Z-dependent phase shift between z=1.0 and z=2.5
    pts1 = np.vstack([np.asarray(p) for p in lines_z1])
    pts2 = np.vstack([np.asarray(p) for p in lines_z2])
    assert not np.allclose(pts1[: min(len(pts1), len(pts2))], pts2[: min(len(pts1), len(pts2))])


def test_adaptive_layer_height_vertical_cube_vs_curved_sphere():
    cube = trimesh.creation.box(extents=[20.0, 20.0, 20.0])
    cube.apply_translation([0.0, 0.0, 10.0])

    fixed_res = SlicingEngine(
        SliceSettings(layer_height=0.20, adaptive_layers=False, support_enabled=False)
    ).slice_mesh(cube)
    adapt_cube = SlicingEngine(
        SliceSettings(
            layer_height=0.20,
            adaptive_layers=True,
            adaptive_layer_height_min=0.10,
            adaptive_layer_height_max=0.28,
            support_enabled=False,
        )
    ).slice_mesh(cube)

    # Vertical walls have zero stair-stepping -> adaptive cube uses ~0.28 mm and needs fewer layers than fixed 0.20 mm
    assert adapt_cube.total_layers < fixed_res.total_layers
    mid_heights_cube = [l.layer_height for l in adapt_cube.layers[2:-2]]
    assert np.mean(mid_heights_cube) >= 0.25

    # Curved sphere: shallow poles get fine layers, vertical equator gets thicker layers
    sphere = trimesh.creation.icosphere(subdivisions=3, radius=10.0)
    sphere.apply_translation([0.0, 0.0, 10.0])
    adapt_sphere = SlicingEngine(
        SliceSettings(
            layer_height=0.20,
            adaptive_layers=True,
            adaptive_layer_height_min=0.10,
            adaptive_layer_height_max=0.28,
            support_enabled=False,
        )
    ).slice_mesh(sphere)
    heights = [l.layer_height for l in adapt_sphere.layers[1:-1]]
    assert min(heights) <= 0.16, f"Expected fine layers at sphere poles, got min={min(heights):.3f}"
    assert max(heights) >= 0.22, f"Expected thicker layers at sphere equator, got max={max(heights):.3f}"
    # Every layer (including top cap) must respect the configured adaptive [min, max] bounds
    all_heights = [l.layer_height for l in adapt_sphere.layers]
    assert min(all_heights) >= 0.10 - 1e-6, f"Layer height dropped below adaptive min: {min(all_heights):.4f}"
    assert max(all_heights) <= 0.28 + 1e-6, f"Layer height exceeded adaptive max: {max(all_heights):.4f}"


def test_gcode_extrusion_scales_with_variable_layer_height():
    gen = GcodeGenerator(GcodeSettings())
    layer_thin = LayerData(
        z_height=0.10,
        layer_height=0.10,
        perimeters=[[(0.0, 0.0), (10.0, 0.0)]],
        infill=[],
        supports=[],
        bridges=[],
        solid_infill=[],
        top_surface=[],
        bottom_surface=[],
        travel_moves=[],
        layer_time_estimate=1.0,
        material_used_mm3=0.5,
    )
    layer_thick = LayerData(
        z_height=0.30,
        layer_height=0.20,
        perimeters=[[(0.0, 0.0), (10.0, 0.0)]],
        infill=[],
        supports=[],
        bridges=[],
        solid_infill=[],
        top_surface=[],
        bottom_surface=[],
        travel_moves=[],
        layer_time_estimate=1.0,
        material_used_mm3=1.0,
    )

    g_thin = gen._process_layer(layer_thin, 0)
    g_thick = gen._process_layer(layer_thick, 1)

    e_thin = [c.parameters["E"] for c in g_thin.commands if c.command == "G1" and "E" in c.parameters and c.parameters["E"] > 0]
    e_thick = [c.parameters["E"] for c in g_thick.commands if c.command == "G1" and "E" in c.parameters and c.parameters["E"] > 0]
    assert e_thin and e_thick
    # Absolute extrusion deltas: 0.20 mm layer extrudes 2x the filament of 0.10 mm layer for the same 10 mm move
    delta_thin = e_thin[-1]
    delta_thick = e_thick[-1] - e_thin[-1]
    assert pytest.approx(delta_thick / delta_thin, rel=0.05) == 2.0


def test_brim_and_skirt_bed_adhesion_on_layer_zero():
    cube = trimesh.creation.box(extents=[20.0, 20.0, 6.0])
    cube.apply_translation([0.0, 0.0, 3.0])

    brim_res = SlicingEngine(
        SliceSettings(layer_height=0.3, adhesion_type="brim", brim_width_mm=2.25, support_enabled=False)
    ).slice_mesh(cube)
    assert len(brim_res.layers[0].adhesion_paths) >= 4
    assert all(len(l.adhesion_paths) == 0 for l in brim_res.layers[1:])

    # Brim loops must lie outside the 20x20 cube footprint ([-10, 10])
    max_x = max(pt[0] for loop in brim_res.layers[0].adhesion_paths for pt in loop)
    assert max_x > 11.0

    gcode = GcodeGenerator(GcodeSettings()).generate_gcode(brim_res.layers)
    assert gcode.success and gcode.gcode_content
    assert "Brim/Skirt Adhesion" in gcode.gcode_content


def test_advanced_slice_api_endpoint_gyroid_adaptive_brim():
    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False

    with app.test_client() as client:
        stl_bytes = _make_sphere_stl_bytes(radius=8.0)
        up = client.post(
            "/api/upload",
            data={"file": (io.BytesIO(stl_bytes), "dome.stl")},
            content_type="multipart/form-data",
        )
        assert up.status_code == 200, up.get_data(as_text=True)
        file_id = up.get_json()["file_id"]

        resp = client.post(
            f"/api/slicer/advanced-slice/{file_id}",
            json={
                "layer_height": 0.2,
                "infill_density": 25,
                "infill_pattern": "gyroid",
                "adaptive_layers": True,
                "adaptive_min_mm": 0.10,
                "adaptive_max_mm": 0.28,
                "adhesion_type": "brim",
                "brim_width_mm": 3.0,
                "support_enabled": False,
            },
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        data = resp.get_json()
        assert data["success"] is True
        sr = data["slicing_result"]
        assert sr["infill_pattern"] == "gyroid"
        assert sr["adaptive_layers"] is True
        assert sr["min_layer_height_mm"] < sr["max_layer_height_mm"]
        assert sr["adhesion_type"] == "brim"
        assert sr["adhesion_loops"] >= 5
        assert sr["infill_paths_total"] > 0

        # Download generated G-code
        dl = client.get(data["download_url"])
        assert dl.status_code == 200
        gcode_text = dl.get_data(as_text=True)
        assert "Brim/Skirt Adhesion" in gcode_text
        assert "G1 Z" in gcode_text
