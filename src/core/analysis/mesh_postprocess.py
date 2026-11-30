"""3D mesh post-processing: volume-preserving Taubin smoothing and multi-format 3D export (including pure-stdlib 3MF)."""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, asdict
from typing import Any, Dict, Tuple
import xml.etree.ElementTree as ET

import numpy as np
import trimesh


SUPPORTED_EXPORT_FORMATS = ("stl", "obj", "ply", "glb", "3mf", "off")


@dataclass
class SmoothResult:
    iterations: int
    lamb: float
    nu: float
    original_volume_mm3: float
    smoothed_volume_mm3: float
    volume_change_pct: float
    watertight: bool
    vertex_count: int
    face_count: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _seat_on_bed(mesh: trimesh.Trimesh) -> trimesh.Trimesh:
    out = mesh.copy()
    if out.bounds is not None:
        out.apply_translation([0.0, 0.0, -float(out.bounds[0][2])])
    return out


def smooth_mesh_taubin(
    mesh: trimesh.Trimesh,
    *,
    iterations: int = 8,
    lamb: float = 0.5,
    nu: float = 0.53,
) -> Tuple[trimesh.Trimesh, SmoothResult]:
    """Apply volume-preserving Taubin smoothing to remove voxel stair-stepping while keeping watertightness."""
    iterations = max(1, min(50, int(iterations)))
    lamb = max(0.05, min(0.95, float(lamb)))
    nu = max(0.05, min(0.99, float(nu)))

    work = mesh.copy()
    work.merge_vertices()
    orig_vol = abs(float(work.volume)) if work.is_watertight else 0.0

    smoothed = trimesh.smoothing.filter_taubin(
        work,
        lamb=lamb,
        nu=nu,
        iterations=iterations,
    )
    smoothed = _seat_on_bed(smoothed)
    trimesh.repair.fix_normals(smoothed)

    new_vol = abs(float(smoothed.volume)) if smoothed.is_watertight else 0.0
    vol_change_pct = ((new_vol - orig_vol) / orig_vol * 100.0) if orig_vol > 1e-6 else 0.0

    res = SmoothResult(
        iterations=iterations,
        lamb=round(lamb, 3),
        nu=round(nu, 3),
        original_volume_mm3=round(orig_vol, 2),
        smoothed_volume_mm3=round(new_vol, 2),
        volume_change_pct=round(vol_change_pct, 2),
        watertight=bool(smoothed.is_watertight),
        vertex_count=int(len(smoothed.vertices)),
        face_count=int(len(smoothed.faces)),
    )
    return smoothed, res


def _export_3mf_bytes(mesh: trimesh.Trimesh, model_name: str = "model") -> bytes:
    """Export a Trimesh as a standards-compliant 3MF 1.2 archive using only the Python standard library."""
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        '  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        '  <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
        '</Types>\n'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        '  <Relationship Target="/3D/3dmodel.model" Id="rel0" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
        '</Relationships>\n'
    )

    verts = np.asarray(mesh.vertices, dtype=np.float64)
    faces = np.asarray(mesh.faces, dtype=np.int64)

    vert_lines = [
        f'          <vertex x="{v[0]:.6f}" y="{v[1]:.6f}" z="{v[2]:.6f}"/>'
        for v in verts
    ]
    tri_lines = [
        f'          <triangle v1="{int(f[0])}" v2="{int(f[1])}" v3="{int(f[2])}"/>'
        for f in faces
    ]

    safe_name = "".join(ch for ch in model_name if ch.isalnum() or ch in ("_", "-", " ")).strip() or "model"
    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        '  <resources>\n'
        f'    <object id="1" type="model" name="{safe_name}">\n'
        '      <mesh>\n'
        '        <vertices>\n'
        + "\n".join(vert_lines)
        + '\n        </vertices>\n'
        '        <triangles>\n'
        + "\n".join(tri_lines)
        + '\n        </triangles>\n'
        '      </mesh>\n'
        '    </object>\n'
        '  </resources>\n'
        '  <build>\n'
        '    <item objectid="1"/>\n'
        '  </build>\n'
        '</model>\n'
    )

    # Sanity-check generated XML parses cleanly
    ET.fromstring(model_xml)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", rels_xml)
        zf.writestr("3D/3dmodel.model", model_xml)
    return buf.getvalue()


def export_mesh_format(mesh: trimesh.Trimesh, fmt: str, model_name: str = "model") -> Tuple[bytes, str]:
    """Export a Trimesh to the requested 3D file format and return (bytes, mime_type)."""
    fmt_clean = (fmt or "stl").strip().lower().lstrip(".")
    if fmt_clean not in SUPPORTED_EXPORT_FORMATS:
        raise ValueError(f"Unsupported format '{fmt}'. Choose from: {', '.join(SUPPORTED_EXPORT_FORMATS)}")

    mime_map = {
        "stl": "model/stl",
        "obj": "text/plain",
        "ply": "application/octet-stream",
        "glb": "model/gltf-binary",
        "3mf": "application/vnd.ms-package.3dmanufacturing-3dmodel+xml",
        "off": "text/plain",
    }

    if fmt_clean == "3mf":
        return _export_3mf_bytes(mesh, model_name=model_name), mime_map["3mf"]

    raw = mesh.export(file_type=fmt_clean)
    data = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    return data, mime_map[fmt_clean]
