"""Regression tests for 3D Volumetric TPMS Lattice Metamaterial Generator."""

import io
import pytest
import trimesh

from src.core.analysis.tpms_lattice_generator import generate_tpms_lattice


def _seated_cube(size: float = 20.0) -> trimesh.Trimesh:
    m = trimesh.creation.box(extents=[size, size, size])
    m.apply_translation([0.0, 0.0, -float(m.bounds[0][2])])
    return m


@pytest.mark.parametrize("lattice_type", ["gyroid", "schwarz_p", "diamond"])
def test_tpms_lattice_types_are_watertight_and_reduce_mass(lattice_type):
    """All three TPMS surfaces produce watertight meshes with significant mass reduction and higher SA/V."""
    cube = _seated_cube(20.0)
    out, info = generate_tpms_lattice(
        cube,
        lattice_type=lattice_type,
        cell_size_mm=10.0,
        relative_density=0.35,
        outer_skin_mm=0.0,
        resolution=34,
    )
    assert out.is_watertight, f"{lattice_type} TPMS output must be watertight"
    assert out.is_volume, f"{lattice_type} TPMS output must enclose a valid volume"
    assert info["is_watertight"] is True
    assert 20.0 < info["mass_reduction_pct"] < 85.0
    assert info["surface_to_volume_ratio"] > 0.35
    assert float(out.bounds[0][2]) == pytest.approx(0.0, abs=1e-3)


def test_tpms_outer_skin_increases_volume_vs_open_cell():
    """Adding a solid outer skin preserves watertightness and increases solid volume vs open-cell lattice."""
    cube = _seated_cube(20.0)
    _, open_info = generate_tpms_lattice(
        cube,
        lattice_type="gyroid",
        cell_size_mm=10.0,
        relative_density=0.30,
        outer_skin_mm=0.0,
        resolution=32,
    )
    skinned_mesh, skin_info = generate_tpms_lattice(
        cube,
        lattice_type="gyroid",
        cell_size_mm=10.0,
        relative_density=0.30,
        outer_skin_mm=1.5,
        resolution=32,
    )
    assert skinned_mesh.is_watertight
    assert skin_info["lattice_volume_mm3"] > open_info["lattice_volume_mm3"] * 1.10
    assert skin_info["lattice_volume_mm3"] < open_info["original_volume_mm3"]


def test_tpms_rejects_invalid_lattice_type():
    cube = _seated_cube(20.0)
    with pytest.raises(ValueError):
        generate_tpms_lattice(cube, lattice_type="voronoi_invalid")


def test_tpms_web_api_endpoint_upload_and_download():
    """POST /api/simulation/tpms-lattice generates and serves a watertight TPMS STL."""
    from src.web.app import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()

    cube = _seated_cube(20.0)
    buf = io.BytesIO()
    cube.export(buf, file_type="stl")
    buf.seek(0)

    resp = client.post(
        "/api/simulation/tpms-lattice",
        data={
            "file": (buf, "cube20.stl"),
            "lattice_type": "gyroid",
            "cell_size_mm": "10",
            "relative_density": "0.35",
            "outer_skin_mm": "0",
            "resolution": "32",
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    data = resp.get_json()
    assert data["success"] is True
    assert data["lattice"]["is_watertight"] is True
    assert data["lattice"]["mass_reduction_pct"] > 20.0

    dl = client.get(data["download_url"])
    assert dl.status_code == 200
    reloaded = trimesh.load(io.BytesIO(dl.data), file_type="stl")
    assert reloaded.is_watertight
    assert reloaded.is_volume
