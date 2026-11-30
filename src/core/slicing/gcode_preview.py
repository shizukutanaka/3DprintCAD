"""3D G-code toolpath parser for interactive browser layer-by-layer preview."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


_WORD_RE = re.compile(r"([A-Za-z])([+-]?\d+(?:\.\d*)?|\.\d+)")


@dataclass
class GcodePreviewResult:
    """Parsed 3D G-code toolpaths grouped by layer for WebGL rendering."""

    layers: List[Dict[str, Any]] = field(default_factory=list)
    layer_count: int = 0
    z_min: float = 0.0
    z_max: float = 0.0
    bounds_min: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    bounds_max: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    total_extrusion_mm: float = 0.0
    total_print_distance_mm: float = 0.0
    total_travel_distance_mm: float = 0.0
    segment_counts: Dict[str, int] = field(
        default_factory=lambda: {"perimeter": 0, "infill": 0, "support": 0, "travel": 0}
    )
    truncated: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "layer_count": self.layer_count,
            "z_min": round(self.z_min, 3),
            "z_max": round(self.z_max, 3),
            "bounds_min": [round(v, 3) for v in self.bounds_min],
            "bounds_max": [round(v, 3) for v in self.bounds_max],
            "total_extrusion_mm": round(self.total_extrusion_mm, 2),
            "total_print_distance_mm": round(self.total_print_distance_mm, 2),
            "total_travel_distance_mm": round(self.total_travel_distance_mm, 2),
            "segment_counts": dict(self.segment_counts),
            "truncated": self.truncated,
            "layers": self.layers,
        }


def _classify_type_from_comment(comment: str, current_type: str) -> str:
    """Update active extrusion move category from slicer/generator comments."""
    c = comment.strip().lower()
    if not c:
        return current_type

    # Standard PrusaSlicer / Cura / OrcaSlicer ;TYPE:... markers
    if "type:" in c:
        after = c.split("type:", 1)[1].strip()
        if any(k in after for k in ("support", "raft")):
            return "support"
        if any(k in after for k in ("infill", "fill", "solid", "skin", "top", "bottom", "bridge")):
            return "infill"
        if any(k in after for k in ("wall", "perimeter", "skirt", "brim")):
            return "perimeter"

    # 3DprintCAD GcodeGenerator comments: "Travel to Perimeter", "Travel to Infill", etc.
    if "travel to" in c:
        if "support" in c:
            return "support"
        if "infill" in c or "solid" in c or "bridge" in c:
            return "infill"
        if "perimeter" in c or "wall" in c or "skirt" in c or "brim" in c:
            return "perimeter"

    if "bridge" in c and "cooling" not in c:
        return "infill"

    return current_type


def parse_gcode_toolpaths(
    gcode_text: str,
    *,
    max_segments: int = 120000,
    include_travel: bool = True,
) -> GcodePreviewResult:
    """Parse G-code text into layer-grouped 3D line segments and print metrics.

    Supports G0/G1 moves, G90/G91 positioning modes, M82/M83 extrusion modes,
    G92 coordinate/E resets, and PrusaSlicer/Cura/3DprintCAD move-type comments.
    """
    abs_xyz = True
    abs_e = True

    x = 0.0
    y = 0.0
    z = 0.0
    e = 0.0

    active_type = "perimeter"
    in_print_body = False  # Ignore start prime lines until first layer move or extrusion > layer 0
    saw_layer_marker = False
    current_layer_idx = 0
    current_layer_z = 0.0

    layers_map: Dict[int, Dict[str, Any]] = {}
    layer_z_from_extrusion: Dict[int, bool] = {}
    z_to_layer: Dict[float, int] = {}

    min_x = math.inf
    min_y = math.inf
    min_z = math.inf
    max_x = -math.inf
    max_y = -math.inf
    max_z = -math.inf

    total_extrusion_mm = 0.0
    total_print_distance_mm = 0.0
    total_travel_distance_mm = 0.0
    segment_counts = {"perimeter": 0, "infill": 0, "support": 0, "travel": 0}
    stored_segments = 0
    truncated = False

    def _get_or_create_layer(layer_idx: int, z_val: float) -> Dict[str, Any]:
        layer = layers_map.get(layer_idx)
        if layer is None:
            layer = {
                "layer": layer_idx,
                "z": round(z_val, 3),
                "perimeter": [],
                "infill": [],
                "support": [],
                "travel": [],
            }
            layers_map[layer_idx] = layer
        return layer

    for raw_line in gcode_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if ";" in line:
            code_part, comment_part = line.split(";", 1)
            code_part = code_part.strip()
            comment_part = comment_part.strip()
        else:
            code_part = line
            comment_part = ""

        if comment_part:
            cl = comment_part.lower()
            if cl.startswith("layer:"):
                try:
                    current_layer_idx = int(cl.split(":", 1)[1].strip().split()[0])
                    saw_layer_marker = True
                    in_print_body = True
                except ValueError:
                    pass
            elif "move to layer" in cl:
                m = re.search(r"move to layer\s+(\d+)", cl)
                if m:
                    current_layer_idx = int(m.group(1))
                    saw_layer_marker = True
                    in_print_body = True
            active_type = _classify_type_from_comment(comment_part, active_type)

        if not code_part:
            continue

        tokens = _WORD_RE.findall(code_part)
        if not tokens:
            continue

        cmd_letter = tokens[0][0].upper()
        try:
            cmd_num = int(float(tokens[0][1]))
        except ValueError:
            continue
        cmd = f"{cmd_letter}{cmd_num}"

        params: Dict[str, float] = {}
        for k, v in tokens[1:]:
            try:
                params[k.upper()] = float(v)
            except ValueError:
                continue

        if cmd == "G90":
            abs_xyz = True
            continue
        if cmd == "G91":
            abs_xyz = False
            continue
        if cmd == "M82":
            abs_e = True
            continue
        if cmd == "M83":
            abs_e = False
            continue
        if cmd == "G92":
            if "X" in params:
                x = params["X"]
            if "Y" in params:
                y = params["Y"]
            if "Z" in params:
                z = params["Z"]
            if "E" in params:
                e = params["E"]
            continue
        if cmd == "G28":
            x, y, z = 0.0, 0.0, 0.0
            continue

        if cmd not in ("G0", "G1"):
            continue

        nx = (params["X"] if abs_xyz else x + params["X"]) if "X" in params else x
        ny = (params["Y"] if abs_xyz else y + params["Y"]) if "Y" in params else y
        nz = (params["Z"] if abs_xyz else z + params["Z"]) if "Z" in params else z

        if "E" in params:
            ne = params["E"] if abs_e else e + params["E"]
            de = ne - e
        else:
            ne = e
            de = 0.0

        dx = nx - x
        dy = ny - y
        dz = nz - z
        dist_xy = math.hypot(dx, dy)
        dist_3d = math.sqrt(dx * dx + dy * dy + dz * dz)

        is_prime = "prime" in comment_part.lower()
        is_extrude = (cmd == "G1") and (de > 1e-6) and (dist_xy > 1e-5)

        if is_extrude and not is_prime:
            in_print_body = True
            if not saw_layer_marker:
                z_key = round(nz, 3)
                if z_key not in z_to_layer:
                    z_to_layer[z_key] = len(z_to_layer)
                current_layer_idx = z_to_layer[z_key]
            current_layer_z = nz

            total_extrusion_mm += de
            total_print_distance_mm += dist_3d

            min_x = min(min_x, x, nx)
            min_y = min(min_y, y, ny)
            min_z = min(min_z, z, nz)
            max_x = max(max_x, x, nx)
            max_y = max(max_y, y, ny)
            max_z = max(max_z, z, nz)

            cat = active_type if active_type in ("perimeter", "infill", "support") else "perimeter"
            segment_counts[cat] += 1

            if stored_segments < max_segments:
                layer = _get_or_create_layer(current_layer_idx, current_layer_z)
                if not layer_z_from_extrusion.get(current_layer_idx):
                    layer["z"] = round(nz, 3)
                    layer_z_from_extrusion[current_layer_idx] = True
                layer[cat].append([
                    round(x, 3), round(y, 3), round(z, 3),
                    round(nx, 3), round(ny, 3), round(nz, 3),
                ])
                stored_segments += 1
            else:
                truncated = True
        elif in_print_body and (dist_xy > 1e-4) and not is_prime:
            # Skip end-of-print present-bed travel moves that drop to extreme Y/Z after printing
            if "present" not in comment_part.lower():
                total_travel_distance_mm += dist_3d
                segment_counts["travel"] += 1
                if include_travel and stored_segments < max_segments:
                    layer = _get_or_create_layer(current_layer_idx, nz)
                    layer["travel"].append([
                        round(x, 3), round(y, 3), round(z, 3),
                        round(nx, 3), round(ny, 3), round(nz, 3),
                    ])
                    stored_segments += 1

        x, y, z, e = nx, ny, nz, ne

    ordered_layers = [layers_map[k] for k in sorted(layers_map.keys())]
    # Re-index sequentially 0..N-1 for clean slider indexing
    for idx, layer in enumerate(ordered_layers):
        layer["layer"] = idx

    if math.isinf(min_x):
        bounds_min = (0.0, 0.0, 0.0)
        bounds_max = (0.0, 0.0, 0.0)
        z_min_val = 0.0
        z_max_val = 0.0
    else:
        bounds_min = (min_x, min_y, min_z)
        bounds_max = (max_x, max_y, max_z)
        z_min_val = min_z
        z_max_val = max_z

    return GcodePreviewResult(
        layers=ordered_layers,
        layer_count=len(ordered_layers),
        z_min=z_min_val,
        z_max=z_max_val,
        bounds_min=bounds_min,
        bounds_max=bounds_max,
        total_extrusion_mm=total_extrusion_mm,
        total_print_distance_mm=total_print_distance_mm,
        total_travel_distance_mm=total_travel_distance_mm,
        segment_counts=segment_counts,
        truncated=truncated,
    )
