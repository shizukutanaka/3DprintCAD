"""Regression tests for 3D FDM Thermal Warping, Layer-Cooling & Delamination Simulator."""

import io
import pytest
import trimesh

from src.core.slicing.thermal_warping_sim import simulate_thermal_warping


def _seated_box(lx: float, ly: float, lz: float) -> trimesh.Trimesh:
    m = trimesh.creation.box(extents=[lx, ly, lz])
    m.apply_translation([0.0, 0.0, -float(m.bounds[0][2])])
    return m


def test_abs_long_bar_warps_significantly_more_than_pla_and_enclosure_reduces_warp():
    """ABS on a long 120 mm bar has much higher predicted warp than PLA; a 60 C chamber cuts warp."""
    bar = _seated_box(120.0, 20.0, 10.0)

    pla = simulate_thermal_warping(bar, material="pla", chamber_temp_c=25.0)
    abs_open = simulate_thermal_warping(bar, material="abs", chamber_temp_c=25.0)
    abs_enclosed = simulate_thermal_warping(bar, material="abs", chamber_temp_c=60.0)

    assert abs_open["predicted_warp_lift_mm"] > pla["predicted_warp_lift_mm"] * 2.0
    assert abs_open["risk_score"] > pla["risk_score"]
    assert abs_enclosed["predicted_warp_lift_mm"] < abs_open["predicted_warp_lift_mm"] * 0.70
    assert abs_open["recommended_brim_mm"] >= 6.0
    assert any(h["kind"] == "warp_corner" for h in abs_open["hotspots"])


def test_thin_spire_triggers_cooling_heat_soak_and_stepped_part_triggers_necking():
    """A stepped base-to-thin-tower geometry detects both Z-necking and heat-soak cooling risk."""
    base = _seated_box(40.0, 40.0, 10.0)
    spire = trimesh.creation.box(extents=[6.0, 6.0, 20.0])
    spire.apply_translation([0.0, 0.0, 10.0 - float(spire.bounds[0][2])])
    combined = trimesh.util.concatenate([base, spire])

    res = simulate_thermal_warping(combined, material="pla", chamber_temp_c=25.0, print_speed_mm_s=60.0)
    assert res["cooling_risk_layers"] > 0
    assert len(res["necking_planes_z_mm"]) >= 1
    assert any(h["kind"] == "necking" for h in res["hotspots"])
    assert any(h["kind"] == "heat_soak" for h in res["hotspots"])


def test_thermal_sim_rejects_unknown_material():
    cube = _seated_box(20.0, 20.0, 20.0)
    with pytest.raises(ValueError):
        simulate_thermal_warping(cube, material="unobtanium")


def test_thermal_risk_api_endpoint_end_to_end():
    """POST /api/slicer/thermal-risk/<file_id> returns valid thermal metrics and hotspots."""
    from src.web.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()

    bar = _seated_box(120.0, 20.0, 12.0)
    buf = io.BytesIO()
    bar.export(buf, file_type="stl")
    buf.seek(0)

    up = client.post(
        "/api/upload",
        data={"file": (buf, "bar120.stl")},
        content_type="multipart/form-data",
    )
    assert up.status_code == 200
    fid = up.get_json()["file_id"]

    resp = client.post(
        f"/api/slicer/thermal-risk/{fid}",
        json={"material": "abs", "chamber_temp_c": 25.0, "infill_density": 20},
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    data = resp.get_json()
    assert data["success"] is True
    tr = data["thermal_risk"]
    assert tr["material_key"] == "abs"
    assert tr["predicted_warp_lift_mm"] > 0.3
    assert tr["verdict"] in ("MODERATE", "HIGH", "CRITICAL")
    assert len(tr["layer_profiles"]) >= 10
    assert len(tr["recommendations"]) >= 1
