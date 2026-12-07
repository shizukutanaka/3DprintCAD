"""Watertight 3D Surface Text Embossing & Debossing (Engraving) via Signed Distance Fields.

Projects crisp engineering vector-stroke typography onto the Top (+Z), Bottom (-Z),
Front (-Y), or Back (+Y) face of any 3D mesh, performing exact SDF union (emboss)
or subtraction (deboss/engrave) and extracting a guaranteed-watertight STL via
conforming 5-tetrahedra Marching Tetrahedra.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Tuple

import numpy as np
import trimesh

from .mesh_boolean_and_diff import _marching_tetrahedra, _mesh_to_sdf_grid

# Normalized [0..1] x [0..1] single-stroke engineering glyph segments: ((x0, y0), (x1, y1))
_GLYPHS: Dict[str, List[Tuple[Tuple[float, float], Tuple[float, float]]]] = {
    "A": [((0.0, 0.0), (0.5, 1.0)), ((0.5, 1.0), (1.0, 0.0)), ((0.2, 0.35), (0.8, 0.35))],
    "B": [((0.0, 0.0), (0.0, 1.0)), ((0.0, 1.0), (0.75, 1.0)), ((0.75, 1.0), (0.95, 0.78)),
          ((0.95, 0.78), (0.75, 0.52)), ((0.0, 0.52), (0.75, 0.52)), ((0.75, 0.52), (1.0, 0.28)),
          ((1.0, 0.28), (0.75, 0.0)), ((0.0, 0.0), (0.75, 0.0))],
    "C": [((1.0, 0.82), (0.75, 1.0)), ((0.75, 1.0), (0.25, 1.0)), ((0.25, 1.0), (0.0, 0.75)),
          ((0.0, 0.75), (0.0, 0.25)), ((0.0, 0.25), (0.25, 0.0)), ((0.25, 0.0), (0.75, 0.0)),
          ((0.75, 0.0), (1.0, 0.18))],
    "D": [((0.0, 0.0), (0.0, 1.0)), ((0.0, 1.0), (0.65, 1.0)), ((0.65, 1.0), (1.0, 0.72)),
          ((1.0, 0.72), (1.0, 0.28)), ((1.0, 0.28), (0.65, 0.0)), ((0.65, 0.0), (0.0, 0.0))],
    "E": [((1.0, 1.0), (0.0, 1.0)), ((0.0, 1.0), (0.0, 0.0)), ((0.0, 0.0), (1.0, 0.0)), ((0.0, 0.52), (0.78, 0.52))],
    "F": [((1.0, 1.0), (0.0, 1.0)), ((0.0, 1.0), (0.0, 0.0)), ((0.0, 0.52), (0.78, 0.52))],
    "G": [((1.0, 0.82), (0.75, 1.0)), ((0.75, 1.0), (0.25, 1.0)), ((0.25, 1.0), (0.0, 0.75)),
          ((0.0, 0.75), (0.0, 0.25)), ((0.0, 0.25), (0.25, 0.0)), ((0.25, 0.0), (0.85, 0.0)),
          ((0.85, 0.0), (1.0, 0.22)), ((1.0, 0.22), (1.0, 0.48)), ((1.0, 0.48), (0.55, 0.48))],
    "H": [((0.0, 0.0), (0.0, 1.0)), ((1.0, 0.0), (1.0, 1.0)), ((0.0, 0.52), (1.0, 0.52))],
    "I": [((0.15, 1.0), (0.85, 1.0)), ((0.5, 1.0), (0.5, 0.0)), ((0.15, 0.0), (0.85, 0.0))],
    "J": [((0.2, 1.0), (1.0, 1.0)), ((0.75, 1.0), (0.75, 0.22)), ((0.75, 0.22), (0.5, 0.0)),
          ((0.5, 0.0), (0.18, 0.0)), ((0.18, 0.0), (0.0, 0.22))],
    "K": [((0.0, 0.0), (0.0, 1.0)), ((1.0, 1.0), (0.0, 0.45)), ((0.25, 0.58), (1.0, 0.0))],
    "L": [((0.0, 1.0), (0.0, 0.0)), ((0.0, 0.0), (1.0, 0.0))],
    "M": [((0.0, 0.0), (0.0, 1.0)), ((0.0, 1.0), (0.5, 0.42)), ((0.5, 0.42), (1.0, 1.0)), ((1.0, 1.0), (1.0, 0.0))],
    "N": [((0.0, 0.0), (0.0, 1.0)), ((0.0, 1.0), (1.0, 0.0)), ((1.0, 0.0), (1.0, 1.0))],
    "O": [((0.22, 1.0), (0.78, 1.0)), ((0.78, 1.0), (1.0, 0.76)), ((1.0, 0.76), (1.0, 0.24)),
          ((1.0, 0.24), (0.78, 0.0)), ((0.78, 0.0), (0.22, 0.0)), ((0.22, 0.0), (0.0, 0.24)),
          ((0.0, 0.24), (0.0, 0.76)), ((0.0, 0.76), (0.22, 1.0))],
    "P": [((0.0, 0.0), (0.0, 1.0)), ((0.0, 1.0), (0.75, 1.0)), ((0.75, 1.0), (1.0, 0.78)),
          ((1.0, 0.78), (0.75, 0.52)), ((0.75, 0.52), (0.0, 0.52))],
    "Q": [((0.22, 1.0), (0.78, 1.0)), ((0.78, 1.0), (1.0, 0.76)), ((1.0, 0.76), (1.0, 0.24)),
          ((1.0, 0.24), (0.78, 0.0)), ((0.78, 0.0), (0.22, 0.0)), ((0.22, 0.0), (0.0, 0.24)),
          ((0.0, 0.24), (0.0, 0.76)), ((0.0, 0.76), (0.22, 1.0)), ((0.58, 0.28), (1.0, 0.0))],
    "R": [((0.0, 0.0), (0.0, 1.0)), ((0.0, 1.0), (0.75, 1.0)), ((0.75, 1.0), (1.0, 0.78)),
          ((1.0, 0.78), (0.75, 0.52)), ((0.75, 0.52), (0.0, 0.52)), ((0.55, 0.52), (1.0, 0.0))],
    "S": [((1.0, 0.84), (0.78, 1.0)), ((0.78, 1.0), (0.22, 1.0)), ((0.22, 1.0), (0.0, 0.8)),
          ((0.0, 0.8), (0.22, 0.56)), ((0.22, 0.56), (0.78, 0.44)), ((0.78, 0.44), (1.0, 0.22)),
          ((1.0, 0.22), (0.78, 0.0)), ((0.78, 0.0), (0.22, 0.0)), ((0.22, 0.0), (0.0, 0.16))],
    "T": [((0.0, 1.0), (1.0, 1.0)), ((0.5, 1.0), (0.5, 0.0))],
    "U": [((0.0, 1.0), (0.0, 0.24)), ((0.0, 0.24), (0.24, 0.0)), ((0.24, 0.0), (0.76, 0.0)),
          ((0.76, 0.0), (1.0, 0.24)), ((1.0, 0.24), (1.0, 1.0))],
    "V": [((0.0, 1.0), (0.5, 0.0)), ((0.5, 0.0), (1.0, 1.0))],
    "W": [((0.0, 1.0), (0.22, 0.0)), ((0.22, 0.0), (0.5, 0.58)), ((0.5, 0.58), (0.78, 0.0)), ((0.78, 0.0), (1.0, 1.0))],
    "X": [((0.0, 1.0), (1.0, 0.0)), ((0.0, 0.0), (1.0, 1.0))],
    "Y": [((0.0, 1.0), (0.5, 0.5)), ((1.0, 1.0), (0.5, 0.5)), ((0.5, 0.5), (0.5, 0.0))],
    "Z": [((0.0, 1.0), (1.0, 1.0)), ((1.0, 1.0), (0.0, 0.0)), ((0.0, 0.0), (1.0, 0.0))],
    "0": [((0.22, 1.0), (0.78, 1.0)), ((0.78, 1.0), (1.0, 0.76)), ((1.0, 0.76), (1.0, 0.24)),
          ((1.0, 0.24), (0.78, 0.0)), ((0.78, 0.0), (0.22, 0.0)), ((0.22, 0.0), (0.0, 0.24)),
          ((0.0, 0.24), (0.0, 0.76)), ((0.0, 0.76), (0.22, 1.0)), ((0.18, 0.22), (0.82, 0.78))],
    "1": [((0.2, 0.78), (0.55, 1.0)), ((0.55, 1.0), (0.55, 0.0)), ((0.18, 0.0), (0.9, 0.0))],
    "2": [((0.0, 0.78), (0.25, 1.0)), ((0.25, 1.0), (0.78, 1.0)), ((0.78, 1.0), (1.0, 0.76)),
          ((1.0, 0.76), (0.0, 0.0)), ((0.0, 0.0), (1.0, 0.0))],
    "3": [((0.0, 0.84), (0.25, 1.0)), ((0.25, 1.0), (0.78, 1.0)), ((0.78, 1.0), (1.0, 0.76)),
          ((1.0, 0.76), (0.75, 0.52)), ((0.35, 0.52), (0.75, 0.52)), ((0.75, 0.52), (1.0, 0.26)),
          ((1.0, 0.26), (0.78, 0.0)), ((0.78, 0.0), (0.22, 0.0)), ((0.22, 0.0), (0.0, 0.16))],
    "4": [((0.78, 0.0), (0.78, 1.0)), ((0.78, 1.0), (0.0, 0.34)), ((0.0, 0.34), (1.0, 0.34))],
    "5": [((0.95, 1.0), (0.05, 1.0)), ((0.05, 1.0), (0.05, 0.56)), ((0.05, 0.56), (0.78, 0.56)),
          ((0.78, 0.56), (1.0, 0.34)), ((1.0, 0.34), (0.78, 0.0)), ((0.78, 0.0), (0.2, 0.0)), ((0.2, 0.0), (0.0, 0.16))],
    "6": [((0.85, 1.0), (0.28, 1.0)), ((0.28, 1.0), (0.0, 0.72)), ((0.0, 0.72), (0.0, 0.24)),
          ((0.0, 0.24), (0.24, 0.0)), ((0.24, 0.0), (0.76, 0.0)), ((0.76, 0.0), (1.0, 0.24)),
          ((1.0, 0.24), (0.76, 0.52)), ((0.76, 0.52), (0.0, 0.52))],
    "7": [((0.0, 1.0), (1.0, 1.0)), ((1.0, 1.0), (0.32, 0.0))],
    "8": [((0.24, 0.52), (0.76, 0.52)), ((0.24, 1.0), (0.76, 1.0)), ((0.76, 1.0), (0.96, 0.78)),
          ((0.96, 0.78), (0.76, 0.52)), ((0.24, 0.52), (0.04, 0.78)), ((0.04, 0.78), (0.24, 1.0)),
          ((0.76, 0.52), (1.0, 0.26)), ((1.0, 0.26), (0.76, 0.0)), ((0.76, 0.0), (0.24, 0.0)),
          ((0.24, 0.0), (0.0, 0.26)), ((0.0, 0.26), (0.24, 0.52))],
    "9": [((1.0, 0.52), (0.24, 0.52)), ((0.24, 0.52), (0.0, 0.76)), ((0.0, 0.76), (0.24, 1.0)),
          ((0.24, 1.0), (0.76, 1.0)), ((0.76, 1.0), (1.0, 0.76)), ((1.0, 0.76), (1.0, 0.24)),
          ((1.0, 0.24), (0.72, 0.0)), ((0.72, 0.0), (0.15, 0.0))],
    "-": [((0.15, 0.5), (0.85, 0.5))],
    "_": [((0.0, 0.0), (1.0, 0.0))],
    ".": [((0.45, 0.04), (0.55, 0.04))],
    "/": [((0.1, 0.0), (0.9, 1.0))],
    "+": [((0.1, 0.5), (0.9, 0.5)), ((0.5, 0.1), (0.5, 0.9))],
    ":": [((0.46, 0.72), (0.54, 0.72)), ((0.46, 0.24), (0.54, 0.24))],
    " ": [],
}

_FACE_SPECS = {
    "top_z": (0, 1, 2, 1.0),     # U=X, V=Y, W=Z, outward=+1
    "bottom_z": (0, 1, 2, -1.0), # U=X, V=Y, W=Z, outward=-1
    "front_y": (0, 2, 1, -1.0),  # U=X, V=Z, W=Y, outward=-1
    "back_y": (0, 2, 1, 1.0),    # U=X, V=Z, W=Y, outward=+1
}


def _layout_text_segments(
    text: str,
    face_u_span: float,
    face_v_span: float,
    u_center: float,
    v_center: float,
    requested_font_size_mm: float,
) -> Tuple[List[Tuple[float, float, float, float]], float]:
    """Convert string into centered 2D (u0, v0, u1, v1) segments and effective font height (mm)."""
    cleaned = "".join(ch for ch in text.upper() if ch in _GLYPHS).strip()
    if not cleaned:
        raise ValueError("Text must contain at least one supported character (A-Z, 0-9, - _ . / + :).")

    char_w_ratio = 0.72
    gap_ratio = 0.30
    total_units = len(cleaned) * char_w_ratio + max(0, len(cleaned) - 1) * gap_ratio

    max_h_by_u = (face_u_span * 0.82) / max(total_units, 1e-6)
    max_h_by_v = face_v_span * 0.68
    font_h = max(2.5, min(float(requested_font_size_mm), max_h_by_u, max_h_by_v))

    char_w = font_h * char_w_ratio
    gap_w = font_h * gap_ratio
    total_w = len(cleaned) * char_w + max(0, len(cleaned) - 1) * gap_w

    u0_start = u_center - 0.5 * total_w
    v0_start = v_center - 0.5 * font_h

    segments: List[Tuple[float, float, float, float]] = []
    cursor_u = u0_start
    for ch in cleaned:
        for (gx0, gy0), (gx1, gy1) in _GLYPHS[ch]:
            segments.append(
                (
                    cursor_u + gx0 * char_w,
                    v0_start + gy0 * font_h,
                    cursor_u + gx1 * char_w,
                    v0_start + gy1 * font_h,
                )
            )
        cursor_u += char_w + gap_w

    if not segments:
        raise ValueError("Text contains no drawable strokes.")
    return segments, font_h


def _eval_segments_2d_sdf(
    U: np.ndarray,
    V: np.ndarray,
    segments: List[Tuple[float, float, float, float]],
    stroke_radius: float,
) -> np.ndarray:
    """Compute exact 2D capsule distance field (<0 inside stroke) on a 2D (nu, nv) meshgrid."""
    min_d2 = np.full_like(U, 1e12, dtype=np.float64)
    for u0, v0, u1, v1 in segments:
        du = u1 - u0
        dv = v1 - v0
        seg_len2 = du * du + dv * dv
        if seg_len2 <= 1e-12:
            d2 = (U - u0) ** 2 + (V - v0) ** 2
        else:
            t = np.clip(((U - u0) * du + (V - v0) * dv) / seg_len2, 0.0, 1.0)
            pu = u0 + t * du
            pv = v0 + t * dv
            d2 = (U - pu) ** 2 + (V - pv) ** 2
        np.minimum(min_d2, d2, out=min_d2)
    return np.sqrt(min_d2) - stroke_radius


def emboss_text_on_mesh(
    mesh: trimesh.Trimesh,
    text: str = "3D CAD",
    mode: str = "emboss",
    face: str = "top_z",
    depth_mm: float = 1.5,
    font_size_mm: float = 8.0,
    resolution: int = 56,
) -> Tuple[trimesh.Trimesh, Dict[str, Any]]:
    """Emboss (raise) or deboss (engrave) 3D text onto a mesh face, returning a watertight STL.

    Returns `(result_mesh, summary_dict)`.
    """
    if mesh is None or len(mesh.vertices) == 0 or len(mesh.faces) == 0:
        raise ValueError("Input mesh is empty.")

    mode_key = mode.strip().lower()
    if mode_key not in ("emboss", "deboss"):
        raise ValueError(f"Unsupported mode '{mode}'. Choose 'emboss' or 'deboss'.")

    face_key = face.strip().lower()
    if face_key not in _FACE_SPECS:
        raise ValueError(f"Unsupported face '{face}'. Choose from: {', '.join(sorted(_FACE_SPECS))}.")

    depth = max(0.4, min(6.0, float(depth_mm)))
    res = max(40, min(80, int(resolution)))

    u_idx, v_idx, w_idx, outward = _FACE_SPECS[face_key]
    bounds = np.asarray(mesh.bounds, dtype=np.float64)
    extents = bounds[1] - bounds[0]
    max_dim = float(np.max(extents))
    if max_dim <= 1e-6:
        raise ValueError("Input mesh has degenerate zero extent.")

    u_center = 0.5 * (float(bounds[0][u_idx]) + float(bounds[1][u_idx]))
    v_center = 0.5 * (float(bounds[0][v_idx]) + float(bounds[1][v_idx]))
    face_u_span = float(extents[u_idx])
    face_v_span = float(extents[v_idx])
    surface_w = float(bounds[1][w_idx]) if outward > 0 else float(bounds[0][w_idx])

    segments, eff_font_h = _layout_text_segments(
        text=text,
        face_u_span=face_u_span,
        face_v_span=face_v_span,
        u_center=u_center,
        v_center=v_center,
        requested_font_size_mm=font_size_mm,
    )

    pitch = max_dim / float(res - 4)
    # Ensure stroke width is at least 1.5 voxels so Marching Tetrahedra resolves crisp letters
    stroke_radius = max(eff_font_h * 0.085, pitch * 0.80)

    pad_lo = np.full(3, pitch * 2.5, dtype=np.float64)
    pad_hi = np.full(3, pitch * 2.5, dtype=np.float64)
    if mode_key == "emboss":
        if outward > 0:
            pad_hi[w_idx] += depth + pitch * 1.5
        else:
            pad_lo[w_idx] += depth + pitch * 1.5

    bmin = bounds[0] - pad_lo
    bmax = bounds[1] + pad_hi

    nx = max(18, int(math.ceil((bmax[0] - bmin[0]) / pitch)) + 1)
    ny = max(18, int(math.ceil((bmax[1] - bmin[1]) / pitch)) + 1)
    nz = max(18, int(math.ceil((bmax[2] - bmin[2]) / pitch)) + 1)

    xs = np.linspace(bmin[0], bmax[0], nx)
    ys = np.linspace(bmin[1], bmax[1], ny)
    zs = np.linspace(bmin[2], bmax[2], nz)
    axes_1d = [xs, ys, zs]

    sdf_mesh = _mesh_to_sdf_grid(mesh, xs, ys, zs, pitch)

    # Compute 2D text SDF once on the (U, V) plane and broadcast along W!
    U2, V2 = np.meshgrid(axes_1d[u_idx], axes_1d[v_idx], indexing="ij")
    d2_uv = _eval_segments_2d_sdf(U2, V2, segments, stroke_radius)

    # Expand 2D (U, V) SDF into full (nx, ny, nz) grid matching axis order
    w_coords = axes_1d[w_idx]
    embed = max(pitch * 1.6, 0.8)
    if mode_key == "emboss":
        w_a = surface_w - outward * embed
        w_b = surface_w + outward * depth
    else:
        w_a = surface_w - outward * depth
        w_b = surface_w + outward * embed

    w_lo, w_hi = min(w_a, w_b), max(w_a, w_b)
    w_mid = 0.5 * (w_lo + w_hi)
    w_half = 0.5 * (w_hi - w_lo)
    d_w_1d = np.abs(w_coords - w_mid) - w_half

    # Broadcast d2_uv and d_w_1d into (nx, ny, nz)
    if w_idx == 2:
        d2_3d = d2_uv[:, :, np.newaxis]
        dw_3d = d_w_1d[np.newaxis, np.newaxis, :]
    elif w_idx == 1:
        d2_3d = d2_uv[:, np.newaxis, :]
        dw_3d = d_w_1d[np.newaxis, :, np.newaxis]
    else:
        d2_3d = d2_uv[np.newaxis, :, :]
        dw_3d = d_w_1d[:, np.newaxis, np.newaxis]

    outside = np.sqrt(np.maximum(d2_3d, 0.0) ** 2 + np.maximum(dw_3d, 0.0) ** 2)
    inside = np.minimum(np.maximum(d2_3d, dw_3d), 0.0)
    sdf_text = outside + inside

    if mode_key == "emboss":
        sdf_out = np.minimum(sdf_mesh, sdf_text)
    else:
        sdf_out = np.maximum(sdf_mesh, -sdf_text)

    # Force positive outer boundary so Marching Tetrahedra always yields a closed watertight mesh
    sdf_out[0, :, :] = np.maximum(sdf_out[0, :, :], pitch)
    sdf_out[-1, :, :] = np.maximum(sdf_out[-1, :, :], pitch)
    sdf_out[:, 0, :] = np.maximum(sdf_out[:, 0, :], pitch)
    sdf_out[:, -1, :] = np.maximum(sdf_out[:, -1, :], pitch)
    sdf_out[:, :, 0] = np.maximum(sdf_out[:, :, 0], pitch)
    sdf_out[:, :, -1] = np.maximum(sdf_out[:, :, -1], pitch)

    out_mesh = _marching_tetrahedra(sdf_out, xs, ys, zs)
    # Seat cleanly at Z >= 0
    out_mesh.apply_translation([0.0, 0.0, -float(out_mesh.bounds[0][2])])

    orig_vol = abs(float(mesh.volume)) if mesh.is_volume else 0.0
    out_vol = abs(float(out_mesh.volume)) if out_mesh.is_volume else 0.0
    vol_delta_pct = round(100.0 * (out_vol - orig_vol) / max(orig_vol, 1e-6), 2) if orig_vol > 0 else 0.0

    summary: Dict[str, Any] = {
        "text": "".join(ch for ch in text.upper() if ch in _GLYPHS).strip(),
        "mode": mode_key,
        "face": face_key,
        "depth_mm": round(depth, 2),
        "effective_font_size_mm": round(eff_font_h, 2),
        "stroke_width_mm": round(stroke_radius * 2.0, 2),
        "faces": int(len(out_mesh.faces)),
        "is_watertight": bool(out_mesh.is_watertight),
        "is_volume": bool(out_mesh.is_volume),
        "original_volume_mm3": round(orig_vol, 2),
        "result_volume_mm3": round(out_vol, 2),
        "volume_delta_pct": vol_delta_pct,
        "extents_mm": [round(float(x), 2) for x in out_mesh.extents],
    }
    return out_mesh, summary
