"""Regression tests for watertight 3D planar split with alignment dowel pins & clearance sockets."""

from __future__ import annotations

import io
import trimesh
import pytest

from src.core.analysis.split_connectors import split_mesh_with_dowel_connectors
from src.web.app import create_app


def _seated_box(lx: float, ly: float, lz: float) -> trimesh.Trimesh:
    mesh = trimesh.creation.box(extents=[lx, ly, lz])
    mesh.apply_translation([0.0, 0.0, -float(mesh.bounds[0][2])])
    return mesh


def test_z_split_with_two_dowel_pins_and_clearance_sockets():
    block = _seated_box(40.0, 20.0, 20.0)
    half_vol = float(block.volume) * 0.5  # 8000 mm^3

    part_a, part_b, summary = split_mesh_with_dowel_connectors(
        block,
        axis="z",
        ratio=0.5,
        pin_count=2,
        pin_diameter_mm=4.0,
        pin_length_mm=5.0,
        clearance_mm=0.25,
        resolution=44,
    )

    assert part_a.is_watertight
    assert part_a.is_volume
    assert part_b.is_watertight
    assert part_b.is_volume
    assert summary["part_a_watertight"] is True
    assert summary["part_b_watertight"] is True
    assert summary["pin_count"] == 2
    assert summary["pin_diameter_mm"] == 4.0
    assert summary["socket_diameter_mm"] == 4.5
    assert summary["clearance_mm"] == 0.25

    # Both halves seated at Z >= 0
    assert abs(float(part_a.bounds[0][2])) < 0.05
    assert abs(float(part_b.bounds[0][2])) < 0.05

    # Part A has protruding dowel pins (height ~ 10 + 5 = 15 mm, volume > plain half)
    assert float(part_a.extents[2]) > 13.5
    assert abs(float(part_a.volume)) > half_vol + 60.0

    # Part B has carved clearance sockets (volume < plain half)
    assert abs(float(part_b.volume)) < half_vol - 90.0


def test_x_axis_and_four_pin_split_are_watertight():
    block = _seated_box(30.0, 30.0, 30.0)

    part_a, part_b, summary = split_mesh_with_dowel_connectors(
        block,
        axis="x",
        ratio=0.5,
        pin_count=4,
        pin_diameter_mm=4.0,
        pin_length_mm=4.5,
        clearance_mm=0.25,
        resolution=40,
    )

    assert part_a.is_watertight and part_a.is_volume
    assert part_b.is_watertight and part_b.is_volume
    assert summary["axis"] == "x"
    assert summary["pin_count"] == 4
    assert float(part_a.extents[0]) > 18.0
    assert abs(float(part_a.volume)) > abs(float(part_b.volume))


def test_invalid_axis_raises():
    box = _seated_box(20.0, 20.0, 20.0)
    with pytest.raises(ValueError, match="Unsupported axis"):
        split_mesh_with_dowel_connectors(box, axis="w")


def test_split_connectors_api_endpoint_and_stl_downloads(tmp_path):
    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()

    stl_bytes = _seated_box(40.0, 20.0, 20.0).export(file_type="stl")
    up = client.post(
        "/api/upload",
        data={"file": (io.BytesIO(stl_bytes), "connector_block.stl")},
        content_type="multipart/form-data",
    )
    assert up.status_code in (200, 201), up.get_data(as_text=True)
    file_id = up.get_json()["file_id"]

    resp = client.post(
        f"/api/slicer/split-connectors/{file_id}",
        json={
            "axis": "z",
            "ratio": 0.5,
            "pin_count": 2,
            "pin_diameter_mm": 4.0,
            "pin_length_mm": 5.0,
            "clearance_mm": 0.25,
            "resolution": 40,
        },
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["success"] is True
    assert body["split"]["part_a_watertight"] is True
    assert body["split"]["part_b_watertight"] is True

    # Download both STLs and verify with trimesh
    dl_a = client.get(body["part_a"]["stl_url"])
    dl_b = client.get(body["part_b"]["stl_url"])
    assert dl_a.status_code == 200 and len(dl_a.data) > 500
    assert dl_b.status_code == 200 and len(dl_b.data) > 500

    mesh_a = trimesh.load(io.BytesIO(dl_a.data), file_type="stl")
    mesh_b = trimesh.load(io.BytesIO(dl_b.data), file_type="stl")
    assert mesh_a.is_watertight and mesh_a.is_volume
    assert mesh_b.is_watertight and mesh_b.is_volume
    assert abs(float(mesh_a.volume)) > abs(float(mesh_b.volume))
