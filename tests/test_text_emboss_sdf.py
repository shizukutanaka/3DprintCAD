"""Regression tests for Watertight 3D Surface Text Embossing & Debossing (SDF)."""

from __future__ import annotations

import io
import pytest
import trimesh

from src.core.analysis.text_emboss_sdf import emboss_text_on_mesh
from src.web.app import create_app


def _seated_box(lx: float, ly: float, lz: float) -> trimesh.Trimesh:
    mesh = trimesh.creation.box(extents=[lx, ly, lz])
    mesh.apply_translation([0.0, 0.0, -float(mesh.bounds[0][2])])
    return mesh


def test_top_emboss_raises_height_and_increases_volume_watertight():
    plate = _seated_box(50.0, 25.0, 12.0)
    out, summary = emboss_text_on_mesh(
        plate,
        text="CAD 3D",
        mode="emboss",
        face="top_z",
        depth_mm=1.5,
        font_size_mm=8.0,
        resolution=48,
    )

    assert out.is_watertight and out.is_volume
    assert summary["is_watertight"] is True
    assert summary["text"] == "CAD 3D"
    assert abs(float(out.bounds[0][2])) < 0.05
    assert float(out.extents[2]) > 13.0
    assert summary["volume_delta_pct"] > 0.0


def test_top_deboss_carves_recess_and_reduces_volume_watertight():
    plate = _seated_box(50.0, 25.0, 12.0)
    out, summary = emboss_text_on_mesh(
        plate,
        text="V2.1",
        mode="deboss",
        face="top_z",
        depth_mm=1.5,
        font_size_mm=8.0,
        resolution=48,
    )

    assert out.is_watertight and out.is_volume
    assert summary["is_watertight"] is True
    assert abs(float(out.bounds[0][2])) < 0.05
    assert float(out.extents[2]) <= 12.25
    assert summary["volume_delta_pct"] < 0.0


def test_front_y_emboss_is_watertight_and_extends_y():
    plate = _seated_box(40.0, 20.0, 16.0)
    out, summary = emboss_text_on_mesh(
        plate,
        text="TOP",
        mode="emboss",
        face="front_y",
        depth_mm=1.5,
        font_size_mm=7.0,
        resolution=44,
    )

    assert out.is_watertight and out.is_volume
    assert float(out.extents[1]) > 21.0
    assert summary["face"] == "front_y"


def test_invalid_inputs_raise_value_error():
    box = _seated_box(30.0, 20.0, 10.0)
    with pytest.raises(ValueError, match="Unsupported mode"):
        emboss_text_on_mesh(box, text="A", mode="carve")
    with pytest.raises(ValueError, match="Unsupported face"):
        emboss_text_on_mesh(box, text="A", face="diagonal")
    with pytest.raises(ValueError, match="at least one supported character"):
        emboss_text_on_mesh(box, text="   ")


def test_mesh_emboss_api_endpoint_and_stl_download():
    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()

    stl_bytes = _seated_box(50.0, 25.0, 12.0).export(file_type="stl")
    up = client.post(
        "/api/upload",
        data={"file": (io.BytesIO(stl_bytes), "nameplate.stl")},
        content_type="multipart/form-data",
    )
    assert up.status_code in (200, 201), up.get_data(as_text=True)
    file_id = up.get_json()["file_id"]

    resp = client.post(
        f"/api/mesh/emboss/{file_id}",
        json={
            "text": "CAD 3D",
            "mode": "emboss",
            "face": "top_z",
            "depth_mm": 1.5,
            "font_size_mm": 8.0,
            "resolution": 44,
        },
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["success"] is True
    assert body["emboss"]["is_watertight"] is True
    assert body["emboss"]["volume_delta_pct"] > 0.0

    dl = client.get(body["stl_url"])
    assert dl.status_code == 200 and len(dl.data) > 500
    out_mesh = trimesh.load(io.BytesIO(dl.data), file_type="stl")
    assert out_mesh.is_watertight and out_mesh.is_volume
    assert float(out_mesh.extents[2]) > 13.0
