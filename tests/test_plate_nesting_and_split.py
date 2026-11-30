"""Tests for 3D build-plate auto-nesting, watertight planar splitting, and favicon route."""

from __future__ import annotations

import io
import pytest
import trimesh

from src.core.analysis.plate_nesting import nest_meshes_on_plate, split_mesh_by_plane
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


def test_nest_meshes_on_plate_is_collision_free_and_on_bed():
    boxes = [trimesh.creation.box(extents=[30.0, 20.0, 15.0]) for _ in range(6)]
    combined, res = nest_meshes_on_plate(boxes, bed_x_mm=220.0, bed_y_mm=220.0, spacing_mm=5.0)

    assert res.placed_count == 6
    assert res.fits_on_plate is True
    assert res.plate_utilization_pct > 0
    assert abs(float(combined.bounds[0][2])) < 1e-5
    assert combined.is_watertight
    assert abs(float(combined.volume) - 6 * (30.0 * 20.0 * 15.0)) < 1.0

    # Verify pairwise non-overlap with >= spacing_mm clearance
    for i, a in enumerate(res.placements):
        for b in res.placements[i + 1 :]:
            dx = abs(a.x_mm - b.x_mm) - 0.5 * (a.width_mm + b.width_mm)
            dy = abs(a.y_mm - b.y_mm) - 0.5 * (a.depth_mm + b.depth_mm)
            assert max(dx, dy) >= 4.9


def test_split_mesh_by_plane_produces_two_watertight_halves():
    box = trimesh.creation.box(extents=[20.0, 20.0, 20.0])
    box.apply_translation([0.0, 0.0, 10.0])

    part_a, part_b, res = split_mesh_by_plane(box, axis="z", ratio=0.5)
    assert res.part_a_watertight is True
    assert res.part_b_watertight is True
    assert part_a.is_watertight and part_a.is_volume
    assert part_b.is_watertight and part_b.is_volume
    assert abs(res.part_a_volume_mm3 - 4000.0) < 1.0
    assert abs(res.part_b_volume_mm3 - 4000.0) < 1.0
    assert abs(float(part_a.bounds[0][2])) < 1e-5
    assert abs(float(part_b.bounds[0][2])) < 1e-5


def test_web_api_nest_split_and_favicon(web_client):
    # Favicon returns 200 (zero console 404s)
    fav = web_client.get("/favicon.ico")
    assert fav.status_code == 200
    assert b"<svg" in fav.data

    # Upload 20x20x20 mm cube
    cube = trimesh.creation.box(extents=[20.0, 20.0, 20.0])
    cube.apply_translation([0.0, 0.0, 10.0])
    up = web_client.post(
        "/api/upload",
        data={"file": (io.BytesIO(cube.export(file_type="stl")), "cube.stl")},
        content_type="multipart/form-data",
    )
    assert up.status_code == 200
    file_id = up.get_json()["file_id"]

    # Auto-Nest 4 copies
    nest_resp = web_client.post(
        f"/api/nest/{file_id}",
        json={"copies": 4, "spacing_mm": 5.0, "bed_x_mm": 220, "bed_y_mm": 220},
    )
    assert nest_resp.status_code == 200
    nd = nest_resp.get_json()
    assert nd["nesting"]["placed_count"] == 4
    assert nd["nesting"]["fits_on_plate"] is True
    dl_plate = web_client.get(nd["stl_url"])
    assert dl_plate.status_code == 200
    plate_mesh = trimesh.load(io.BytesIO(dl_plate.data), file_type="stl")
    assert plate_mesh.is_watertight

    # Split along Z at 50%
    split_resp = web_client.post(f"/api/split/{file_id}", json={"axis": "z", "ratio": 0.5})
    assert split_resp.status_code == 200
    sd = split_resp.get_json()
    assert sd["split"]["part_a_watertight"] is True
    assert sd["split"]["part_b_watertight"] is True
    dl_a = web_client.get(sd["part_a"]["stl_url"])
    dl_b = web_client.get(sd["part_b"]["stl_url"])
    assert dl_a.status_code == 200
    assert dl_b.status_code == 200
    assert trimesh.load(io.BytesIO(dl_a.data), file_type="stl").is_watertight
    assert trimesh.load(io.BytesIO(dl_b.data), file_type="stl").is_watertight

    # Slice the nested 4-part plate and verify Z-hop/unlift never drops below layer Z
    slice_resp = web_client.post(f"/api/slice/{nd['file_id']}", json={"layer_height": 0.4})
    assert slice_resp.status_code == 200
    gcode_url = slice_resp.get_json()["gcode_url"]
    gcode_resp = web_client.get(gcode_url)
    assert gcode_resp.status_code == 200
    gcode_text = gcode_resp.data.decode("utf-8")

    current_layer_z = None
    checked_layers = 0
    for line in gcode_text.splitlines():
        if line.startswith("G91"):
            break  # End-of-print relative Z lift
        if line.startswith("; Layer ") and " at Z=" in line:
            current_layer_z = float(line.split(" at Z=")[1].strip())
            checked_layers += 1
        elif current_layer_z is not None and line.startswith("G1 ") and " Z" in line:
            z_val = float(line.split(" Z")[1].split()[0])
            assert z_val >= current_layer_z - 1e-3, (
                f"Nozzle dropped below layer Z={current_layer_z}: {line}"
            )
    assert checked_layers >= 40
