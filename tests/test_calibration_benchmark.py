"""Unit and Web API regression tests for 3D Printer Calibration & Tolerance Benchmark Generator."""

import io

import numpy as np
import pytest
import trimesh

from src.core.analysis.calibration_benchmark import generate_calibration_benchmark


@pytest.mark.parametrize("preset", ["all_in_one", "clearance_gauge", "overhang_bridge"])
def test_all_calibration_presets_are_watertight_valid_volumes_at_z0(preset):
    mesh, summary = generate_calibration_benchmark(
        preset=preset,
        nozzle_diameter_mm=0.4,
        min_clearance_mm=0.15,
        plate_thickness_mm=5.0,
    )
    assert mesh.is_watertight and mesh.is_volume
    assert summary["is_watertight"] is True
    assert summary["is_volume"] is True
    assert abs(float(mesh.bounds[0][2])) < 1e-6
    assert summary["volume_mm3"] > 1000.0
    assert summary["estimated_pla_g"] > 1.0


def test_clearance_gauge_has_exact_micron_radial_gaps():
    mesh, summary = generate_calibration_benchmark(
        preset="clearance_gauge",
        nozzle_diameter_mm=0.4,
        min_clearance_mm=0.15,
        plate_thickness_mm=5.0,
    )
    # 6 cells of 14 mm -> 84 mm X, 18 mm Y
    assert mesh.extents[0] == pytest.approx(84.0, abs=1e-4)
    assert mesh.extents[1] == pytest.approx(18.0, abs=1e-4)
    assert summary["tested_clearances_mm"] == [0.15, 0.2, 0.25, 0.3, 0.35, 0.45]

    # Verify midpoint of each radial gap is open air (not inside solid) while pin center is solid
    bore_r = 5.0
    for idx, gap in enumerate(summary["tested_clearances_mm"]):
        cx = idx * 14.0 + 7.0
        cy = 9.0
        mid_r = bore_r - 0.5 * gap
        assert bool(mesh.contains([[cx, cy, 2.5]])[0]), f"Pin {idx} center should be solid"
        assert not bool(mesh.contains([[cx + mid_r, cy, 2.5]])[0]), (
            f"Clearance gap {gap} mm at cell {idx} should be open void"
        )


def test_calibration_benchmark_rejects_bad_inputs():
    with pytest.raises(ValueError):
        generate_calibration_benchmark(preset="invalid_preset")
    with pytest.raises(ValueError):
        generate_calibration_benchmark(nozzle_diameter_mm=0.05)
    with pytest.raises(ValueError):
        generate_calibration_benchmark(min_clearance_mm=0.9)
    with pytest.raises(ValueError):
        generate_calibration_benchmark(plate_thickness_mm=1.0)


def test_calibration_benchmark_api_endpoint_stl_download_and_slice():
    from src.web.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()

    resp = client.post(
        "/api/slicer/calibration-benchmark",
        json={
            "preset": "all_in_one",
            "nozzle_diameter_mm": 0.4,
            "min_clearance_mm": 0.15,
            "plate_thickness_mm": 5.0,
        },
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["success"] is True
    cal = body["calibration"]
    assert cal["is_watertight"] is True
    assert cal["tested_overhang_angles_deg"] == [35, 45, 55, 65]
    assert cal["tested_bridge_spans_mm"] == [12.0, 18.0]

    dl = client.get(body["stl_url"])
    assert dl.status_code == 200
    out_mesh = trimesh.load(io.BytesIO(dl.data), file_type="stl")
    assert out_mesh.is_watertight and out_mesh.is_volume

    # Verify the generated calibration plate can be sliced directly into G-code
    sl = client.post(
        f"/api/slicer/advanced-slice/{body['file_id']}",
        json={
            "layer_height": 0.2,
            "infill_density": 20,
            "infill_pattern": "gyroid",
            "adhesion_type": "brim",
        },
    )
    assert sl.status_code == 200, sl.get_data(as_text=True)
    assert sl.get_json()["success"] is True
