"""AI-powered text-to-3D model generation using generative AI."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple, Dict, Any, Union
import numpy as np
import trimesh
from enum import Enum
import logging
import re
import json
from pathlib import Path


class GenerationModel(Enum):
    """Available text-to-3D generation models."""
    BASIC_PARAMETRIC = "basic_parametric"
    GEOMETRIC_PRIMITIVES = "geometric_primitives"
    CSG_BASED = "csg_based"  # Constructive Solid Geometry
    PROCEDURAL_GENERATION = "procedural_generation"
    AI_ENHANCED = "ai_enhanced"  # Placeholder for future AI integration


class ShapeCategory(Enum):
    """Categories of shapes that can be generated."""
    PRIMITIVE = "primitive"  # cube, sphere, cylinder, etc.
    MECHANICAL = "mechanical"  # gears, shafts, fasteners
    ARCHITECTURAL = "architectural"  # walls, doors, windows
    ORGANIC = "organic"  # complex curved shapes
    ASSEMBLY = "assembly"  # multi-part assemblies


@dataclass
class TextTo3DRequest:
    """Request for text-to-3D generation."""
    text_prompt: str
    model: GenerationModel = GenerationModel.BASIC_PARAMETRIC
    target_quality: str = "medium"  # low, medium, high
    max_complexity: int = 1000  # Maximum number of geometric operations
    output_format: str = "stl"


@dataclass
class GeneratedModel:
    """Result of text-to-3D generation."""
    mesh: trimesh.Trimesh
    metadata: Dict[str, Any] = field(default_factory=dict)
    generation_steps: List[str] = field(default_factory=list)
    confidence_score: float = 0.0
    warnings: List[str] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return self.mesh is not None and len(self.mesh.faces) > 0


@dataclass
class ParsedShapeDescription:
    """Parsed description of a shape from text."""
    shape_type: str
    dimensions: Dict[str, float] = field(default_factory=dict)
    modifiers: List[str] = field(default_factory=list)
    relationships: Dict[str, Any] = field(default_factory=dict)
    material_properties: Dict[str, Any] = field(default_factory=dict)


class TextTo3DGenerator:
    """AI-powered text-to-3D model generator."""

    def __init__(self):
        self.logger = logging.getLogger(__name__)

        # Shape templates and patterns (most specific first)
        self.shape_patterns = {
            # Flanges (before generic "with N holes" rule)
            r"(?:a |an )?flange(?: with diameter ([\d.]+\s*(?:mm|cm|m|inches?|ft)?))?(?: and (\d+) holes?)?": ("flange", ["diameter", "holes"]),

            # Complex shapes with holes / assemblies (must precede basic primitives)
            r"(.+?)\s+with\s+(\d+)\s+holes?": ("perforated_shape", ["base_shape", "hole_count"]),
            r"(.+?)\s+with\s+(.+?)\s+holes?": ("perforated_shape", ["base_shape", "hole_config"]),
            r"(.+?)\s+connected to\s+(.+)": ("assembly", ["part1", "part2"]),

            # Mechanical components
            r"(?:a |an )?(?:spur )?gear with (\d+) teeth(?: and module ([\d.]+\s*(?:mm|cm|m|inches?|ft)?))?(?: and (?:thickness|height) ([\d.]+\s*(?:mm|cm|m|inches?|ft)?))?": ("gear", ["teeth", "module", "thickness"]),
            r"(?:a |an )?(\d+)[- ]?tooth (?:spur )?gear(?: (?:with )?module ([\d.]+\s*(?:mm|cm|m|inches?|ft)?))?": ("gear", ["teeth", "module"]),
            r"(?:a |an )?(?:hex )?bolt\s*m(\d+(?:\.\d+)?)(?:\s*x\s*(\d+(?:\.\d+)?))?": ("bolt", ["diameter", "length"]),
            r"(?:a |an )?(?:hex )?nut\s*m(\d+(?:\.\d+)?)": ("nut", ["diameter"]),
            r"(?:a |an )?(?:washer|ring|tube)(?: with outer (?:radius|diameter) ([\d.]+\s*(?:mm|cm|m|inches?|ft)?))?(?: and inner (?:radius|diameter) ([\d.]+\s*(?:mm|cm|m|inches?|ft)?))?(?: and (?:height|thickness) ([\d.]+\s*(?:mm|cm|m|inches?|ft)?))?": ("washer", ["outer", "inner", "height"]),
            r"(?:a |an )?(?:l[- ]?)?bracket(?: (\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)(?:\s*x\s*(\d+(?:\.\d+)?))?)?": ("bracket", ["length", "height", "width"]),
            r"(?:a |an )?shaft(?: with diameter)? ([\d.]+\s*(?:mm|cm|m|inches?|ft)?) (?:and length )?([\d.]+\s*(?:mm|cm|m|inches?|ft)?)": ("shaft", ["diameter", "length"]),

            # Enclosures / boxes / plates
            r"(?:a |an )?(?:hollow )?(?:enclosure|box|case)(?: (?:of size )?(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)(?:\s*mm)?)?": ("box", ["width", "depth", "height"]),

            # Basic primitives
            r"(?:a |an )?(?:hollow )?cube(?: of size)? ([\d.]+\s*(?:mm|cm|m|inches?|ft)?)": ("cube", ["size"]),
            r"(?:a |an )?sphere(?: with radius)? ([\d.]+\s*(?:mm|cm|m|inches?|ft)?)": ("sphere", ["radius"]),
            r"(?:a |an )?(?:hollow )?cylinder(?: with radius)? ([\d.]+\s*(?:mm|cm|m|inches?|ft)?) (?:and height )?([\d.]+\s*(?:mm|cm|m|inches?|ft)?)": ("cylinder", ["radius", "height"]),
            r"(?:a |an )?cone(?: with radius)? ([\d.]+\s*(?:mm|cm|m|inches?|ft)?) (?:and height )?([\d.]+\s*(?:mm|cm|m|inches?|ft)?)": ("cone", ["base_radius", "height"]),

            # Architectural elements
            r"(?:a |an )?wall(?: of thickness)? (.+) (?:and height)? (.+) (?:and length)? (.+)": ("wall", ["thickness", "height", "length"]),
            r"(?:a |an )?door(?: with width)? (.+) (?:and height)? (.+)": ("door", ["width", "height"]),
        }

        # Unit conversion patterns
        self.unit_patterns = {
            r"(\d+(?:\.\d+)?)\s*mm": (lambda x: float(x), "mm"),
            r"(\d+(?:\.\d+)?)\s*cm": (lambda x: float(x) * 10, "cm"),
            r"(\d+(?:\.\d+)?)\s*m": (lambda x: float(x) * 1000, "m"),
            r"(\d+(?:\.\d+)?)\s*inches?": (lambda x: float(x) * 25.4, "inch"),
            r"(\d+(?:\.\d+)?)\s*ft": (lambda x: float(x) * 304.8, "ft"),
        }

    def generate_from_text(self, request: TextTo3DRequest) -> GeneratedModel:
        """Generate a 3D model from text description."""

        try:
            # Parse the text prompt
            parsed_description = self._parse_text_prompt(request.text_prompt)

            # Generate the model based on parsed description
            mesh = self._generate_mesh_from_description(parsed_description, request)

            # Place model resting cleanly on the build plate (Z >= 0)
            if mesh is not None and len(mesh.vertices) > 0 and mesh.bounds is not None:
                min_z = float(mesh.bounds[0][2])
                if abs(min_z) > 1e-9:
                    mesh.apply_translation([0.0, 0.0, -min_z])

            # Create metadata
            metadata = {
                "original_prompt": request.text_prompt,
                "parsed_description": parsed_description.__dict__,
                "generation_model": request.model.value,
                "target_quality": request.target_quality,
                "vertex_count": len(mesh.vertices),
                "face_count": len(mesh.faces),
                "bounding_box": mesh.bounds.tolist() if mesh.bounds is not None else None,
                "is_watertight": bool(mesh.is_watertight),
                "volume": float(abs(mesh.volume)) if mesh.is_watertight else 0.0,
                "surface_area": float(mesh.area),
            }

            # Generate warnings if needed
            warnings = []
            if len(mesh.faces) > request.max_complexity:
                warnings.append(f"Model complexity ({len(mesh.faces)} faces) exceeds limit")

            return GeneratedModel(
                mesh=mesh,
                metadata=metadata,
                generation_steps=["Text parsing", "Shape generation", "Mesh optimization"],
                confidence_score=self._calculate_confidence_score(parsed_description),
                warnings=warnings
            )

        except Exception as e:
            self.logger.error(f"Error generating model from text: {e}")
            # Return a simple cube as fallback
            fallback_mesh = trimesh.creation.box(extents=[10, 10, 10])
            return GeneratedModel(
                mesh=fallback_mesh,
                metadata={"error": str(e), "fallback": True},
                generation_steps=["Error occurred, using fallback"],
                confidence_score=0.0,
                warnings=[f"Generation failed: {str(e)}"]
            )

    def _parse_text_prompt(self, text: str) -> ParsedShapeDescription:
        """Parse natural language text into structured shape description."""

        text = text.lower().strip()

        # Try to match against known patterns
        for pattern, (shape_type, param_names) in self.shape_patterns.items():
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                groups = match.groups()
                dimensions = {}
                relationships = self._extract_relationships(text)

                # Extract dimensions with units
                for i, param_name in enumerate(param_names):
                    if i < len(groups) and groups[i] is not None:
                        if param_name in ("base_shape", "part1", "part2"):
                            relationships[param_name] = groups[i].strip()
                            continue
                        value = self._parse_dimension(groups[i])
                        if value is not None:
                            dimensions[param_name] = value

                return ParsedShapeDescription(
                    shape_type=shape_type,
                    dimensions=dimensions,
                    modifiers=self._extract_modifiers(text),
                    relationships=relationships
                )

        # Fallback parsing for unrecognized patterns
        return ParsedShapeDescription(
            shape_type="unknown",
            modifiers=self._extract_modifiers(text)
        )

    def _parse_dimension(self, text: Optional[str]) -> Optional[float]:
        """Parse dimension from text with unit conversion."""
        if not text:
            return None
        text = text.strip()

        # Try unit patterns
        for pattern, (converter, unit) in self.unit_patterns.items():
            match = re.search(pattern, text)
            if match:
                try:
                    value = converter(match.group(1))
                    return value
                except ValueError:
                    continue

        # Try plain numbers
        try:
            return float(text)
        except ValueError:
            pass

        # Try to extract first number
        number_match = re.search(r"(\d+(?:\.\d+)?)", text)
        if number_match:
            try:
                return float(number_match.group(1))
            except ValueError:
                pass

        return None

    def _extract_modifiers(self, text: str) -> List[str]:
        """Extract shape modifiers from text."""

        modifiers = []
        modifier_keywords = [
            "rounded", "sharp", "smooth", "rough", "hollow", "solid",
            "large", "small", "tall", "wide", "thin", "thick",
            "red", "blue", "green", "yellow", "black", "white"  # colors
        ]

        for modifier in modifier_keywords:
            if modifier in text:
                modifiers.append(modifier)

        return modifiers

    def _extract_relationships(self, text: str) -> Dict[str, Any]:
        """Extract relationships between parts."""

        relationships = {}

        # Check for assembly relationships
        if "connected to" in text or "attached to" in text:
            relationships["type"] = "assembly"

        if "inside" in text or "within" in text:
            relationships["containment"] = True

        if "above" in text or "below" in text:
            relationships["positional"] = True

        return relationships

    @staticmethod
    def _signed_area_2d(pts: np.ndarray) -> float:
        x = pts[:, 0]
        y = pts[:, 1]
        return 0.5 * float(np.sum(x * np.roll(y, -1) - np.roll(x, -1) * y))

    @staticmethod
    def _point_in_triangle_2d(p: np.ndarray, a: np.ndarray, b: np.ndarray, c: np.ndarray) -> bool:
        def cross(o: np.ndarray, u: np.ndarray, v: np.ndarray) -> float:
            return float((u[0] - o[0]) * (v[1] - o[1]) - (u[1] - o[1]) * (v[0] - o[0]))

        c1 = cross(a, b, p)
        c2 = cross(b, c, p)
        c3 = cross(c, a, p)
        eps = -1e-12
        return (c1 >= eps and c2 >= eps and c3 >= eps) or (c1 <= -eps and c2 <= -eps and c3 <= -eps)

    @classmethod
    def _earclip_triangulate(cls, pts: np.ndarray, poly: List[int]) -> List[Tuple[int, int, int]]:
        """Triangulate a simple CCW 2D polygon (indices into pts) via ear clipping."""
        verts = list(poly)
        triangles: List[Tuple[int, int, int]] = []
        guard = len(verts) * len(verts) + 10
        i = 0
        while len(verts) > 3 and guard > 0:
            guard -= 1
            n = len(verts)
            i %= n
            prev_i = verts[(i - 1) % n]
            curr_i = verts[i]
            next_i = verts[(i + 1) % n]
            a, b, c = pts[prev_i], pts[curr_i], pts[next_i]
            cross_val = float((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]))
            if cross_val > 1e-12:
                is_ear = True
                for idx in verts:
                    if idx in (prev_i, curr_i, next_i):
                        continue
                    p = pts[idx]
                    if (
                        np.allclose(p, a, atol=1e-10)
                        or np.allclose(p, b, atol=1e-10)
                        or np.allclose(p, c, atol=1e-10)
                    ):
                        continue
                    if cls._point_in_triangle_2d(p, a, b, c):
                        is_ear = False
                        break
                if is_ear:
                    triangles.append((prev_i, curr_i, next_i))
                    verts.pop(i)
                    continue
            i += 1

        if len(verts) == 3:
            a, b, c = pts[verts[0]], pts[verts[1]], pts[verts[2]]
            if abs((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])) > 1e-12:
                triangles.append((verts[0], verts[1], verts[2]))
        return triangles

    @classmethod
    def _triangulate_polygon_with_holes(
        cls,
        outer_pts: np.ndarray,
        holes: Optional[List[np.ndarray]] = None,
    ) -> Tuple[np.ndarray, List[Tuple[int, int, int]], List[int], List[List[int]]]:
        """Bridge CW holes into a CCW outer ring (Eberly) and triangulate."""
        outer = np.asarray(outer_pts, dtype=np.float64)
        if cls._signed_area_2d(outer) < 0:
            outer = outer[::-1].copy()

        all_pts_list = [outer]
        outer_ring = list(range(len(outer)))
        hole_rings: List[List[int]] = []
        offset = len(outer)

        prepared_holes: List[Tuple[float, List[int]]] = []
        for h in (holes or []):
            h_arr = np.asarray(h, dtype=np.float64)
            if cls._signed_area_2d(h_arr) > 0:
                h_arr = h_arr[::-1].copy()
            ring = list(range(offset, offset + len(h_arr)))
            offset += len(h_arr)
            all_pts_list.append(h_arr)
            hole_rings.append(ring)
            max_x = float(np.max(h_arr[:, 0]))
            prepared_holes.append((max_x, ring))

        pts = np.vstack(all_pts_list)
        merged = list(outer_ring)

        # Bridge rightmost hole first
        prepared_holes.sort(key=lambda item: item[0], reverse=True)
        for _, h_ring in prepared_holes:
            m_pos = max(range(len(h_ring)), key=lambda idx: (pts[h_ring[idx], 0], pts[h_ring[idx], 1]))
            m_idx = h_ring[m_pos]
            m_pt = pts[m_idx]

            # Ray cast +X from m_pt against merged polygon edges
            best_x = float("inf")
            best_edge = -1
            n_m = len(merged)
            for j in range(n_m):
                a_idx = merged[j]
                b_idx = merged[(j + 1) % n_m]
                a_pt, b_pt = pts[a_idx], pts[b_idx]
                if (a_pt[1] > m_pt[1]) == (b_pt[1] > m_pt[1]):
                    continue
                dy = b_pt[1] - a_pt[1]
                if abs(dy) < 1e-12:
                    continue
                t = (m_pt[1] - a_pt[1]) / dy
                ix = a_pt[0] + t * (b_pt[0] - a_pt[0])
                if ix >= m_pt[0] - 1e-12 and ix < best_x:
                    best_x = ix
                    best_edge = j

            if best_edge == -1:
                # Fallback: closest vertex in merged to m_pt
                p_pos = min(range(n_m), key=lambda j: float(np.sum((pts[merged[j]] - m_pt) ** 2)))
            else:
                a_pos = best_edge
                b_pos = (best_edge + 1) % n_m
                a_pt, b_pt = pts[merged[a_pos]], pts[merged[b_pos]]
                p_pos = a_pos if a_pt[0] >= b_pt[0] else b_pos
                p_pt = pts[merged[p_pos]]
                i_pt = np.array([best_x, m_pt[1]], dtype=np.float64)

                # Check reflex vertices inside triangle (M, I, P)
                best_angle = float("inf")
                best_dist = float("inf")
                chosen_pos = p_pos
                for j in range(n_m):
                    v_idx = merged[j]
                    if v_idx == merged[p_pos]:
                        continue
                    v_pt = pts[v_idx]
                    if v_pt[0] < m_pt[0] - 1e-12:
                        continue
                    if cls._point_in_triangle_2d(v_pt, m_pt, i_pt, p_pt):
                        prev_pt = pts[merged[(j - 1) % n_m]]
                        next_pt = pts[merged[(j + 1) % n_m]]
                        cross_v = float(
                            (v_pt[0] - prev_pt[0]) * (next_pt[1] - v_pt[1])
                            - (v_pt[1] - prev_pt[1]) * (next_pt[0] - v_pt[0])
                        )
                        if cross_v < 1e-12:  # reflex or collinear
                            dx = v_pt[0] - m_pt[0]
                            dy = abs(v_pt[1] - m_pt[1])
                            ang = float(np.arctan2(dy, max(dx, 1e-12)))
                            dist = float(dx * dx + dy * dy)
                            if ang < best_angle - 1e-9 or (abs(ang - best_angle) <= 1e-9 and dist < best_dist):
                                best_angle = ang
                                best_dist = dist
                                chosen_pos = j
                p_pos = chosen_pos

            ordered_hole = h_ring[m_pos:] + h_ring[:m_pos]
            p_idx = merged[p_pos]
            merged = (
                merged[: p_pos + 1]
                + ordered_hole
                + [m_idx, p_idx]
                + merged[p_pos + 1 :]
            )

        tris = cls._earclip_triangulate(pts, merged)
        return pts, tris, outer_ring, hole_rings

    @classmethod
    def _extrude_2d_solid(
        cls,
        outer_pts: np.ndarray,
        height: float,
        holes: Optional[List[np.ndarray]] = None,
        z_bottom: float = 0.0,
    ) -> trimesh.Trimesh:
        """Extrude a 2D polygon with optional holes into a watertight 3D mesh."""
        pts, tris, outer_ring, hole_rings = cls._triangulate_polygon_with_holes(outer_pts, holes)
        n = len(pts)
        z_top = z_bottom + float(height)

        verts_bot = np.column_stack([pts, np.full(n, z_bottom, dtype=np.float64)])
        verts_top = np.column_stack([pts, np.full(n, z_top, dtype=np.float64)])
        vertices = np.vstack([verts_bot, verts_top])

        faces: List[Tuple[int, int, int]] = []
        # Top cap (+Z) and bottom cap (-Z)
        for a, b, c in tris:
            faces.append((a + n, b + n, c + n))
            faces.append((a, c, b))

        # Side walls for outer (CCW) and every hole (CW)
        for ring in [outer_ring] + hole_rings:
            rn = len(ring)
            for i in range(rn):
                u = ring[i]
                v = ring[(i + 1) % rn]
                faces.append((u, v, v + n))
                faces.append((u, v + n, u + n))

        mesh = trimesh.Trimesh(vertices=vertices, faces=np.asarray(faces, dtype=np.int64), process=True)
        if mesh.volume < 0:
            mesh.invert()
        return mesh

    @staticmethod
    def _circle_ring_2d(radius: float, segments: int = 32, cx: float = 0.0, cy: float = 0.0) -> np.ndarray:
        angles = np.linspace(0.0, 2.0 * np.pi, segments, endpoint=False)
        return np.column_stack([cx + radius * np.cos(angles), cy + radius * np.sin(angles)])

    @staticmethod
    def _rect_ring_2d(width: float, depth: float, cx: float = 0.0, cy: float = 0.0) -> np.ndarray:
        hw, hd = width / 2.0, depth / 2.0
        return np.array(
            [
                [cx - hw, cy - hd],
                [cx + hw, cy - hd],
                [cx + hw, cy + hd],
                [cx - hw, cy + hd],
            ],
            dtype=np.float64,
        )

    @classmethod
    def _build_spur_gear(cls, teeth: int, module: float, thickness: float) -> trimesh.Trimesh:
        """Build a watertight 3D-printable spur gear with real teeth and center bore."""
        teeth = max(6, min(72, int(teeth)))
        module = max(0.5, float(module))
        pitch_r = (teeth * module) / 2.0
        outer_r = pitch_r + module
        root_r = max(module * 1.2, pitch_r - 1.25 * module)
        bore_r = max(1.5, min(root_r * 0.45, pitch_r * 0.25))

        step = 2.0 * np.pi / teeth
        pts: List[Tuple[float, float]] = []
        for k in range(teeth):
            base = k * step
            # 4 points per tooth: root-start, tip-start, tip-end, root-end
            for frac, r in (
                (0.08, root_r),
                (0.24, outer_r),
                (0.56, outer_r),
                (0.72, root_r),
            ):
                ang = base + frac * step
                pts.append((r * np.cos(ang), r * np.sin(ang)))

        outer_poly = np.asarray(pts, dtype=np.float64)
        bore_hole = cls._circle_ring_2d(bore_r, segments=24)
        return cls._extrude_2d_solid(outer_poly, height=max(1.0, float(thickness)), holes=[bore_hole])

    @classmethod
    def _build_hex_bolt(cls, diameter: float, length: float) -> trimesh.Trimesh:
        """Build a watertight ISO-proportioned hex-head bolt (shared-ring stack)."""
        d = max(2.0, float(diameter))
        shank_len = max(4.0, float(length))
        shank_r = d / 2.0
        # ISO hex across-flats ~= 1.6*d -> circumradius = (1.6*d) / sqrt(3)
        hex_r = max(shank_r * 1.45, (1.6 * d) / np.sqrt(3.0))
        head_h = max(1.5, 0.7 * d)

        hex_2d = cls._circle_ring_2d(hex_r, segments=6)
        shank_2d = cls._circle_ring_2d(shank_r, segments=24)

        # Triangulate shoulder (hex outer minus circular shank hole)
        pts_sh, tris_sh, hex_ring, hole_rings = cls._triangulate_polygon_with_holes(hex_2d, [shank_2d])
        shank_cw_ring = hole_rings[0]
        n_sh = len(pts_sh)
        n_hex = len(hex_ring)
        n_shank = len(shank_cw_ring)

        # Triangulate bottom hex cap and top shank cap
        _, tris_hex_bot, _, _ = cls._triangulate_polygon_with_holes(hex_2d)
        _, tris_shank_top, _, _ = cls._triangulate_polygon_with_holes(shank_2d)

        # Unified vertex buffer:
        # [0 .. n_hex-1]                       : hex bottom (z = 0)
        # [n_hex .. n_hex + n_sh - 1]          : shoulder plane (z = head_h): hex_top + shank_bot (CW)
        # [n_hex + n_sh .. n_hex + n_sh + n_shank - 1] : shank top (z = head_h + shank_len, same CW order as shank_bot)
        verts_hex_bot = np.column_stack([pts_sh[:n_hex], np.zeros(n_hex)])
        verts_shoulder = np.column_stack([pts_sh, np.full(n_sh, head_h)])
        shank_cw_2d = pts_sh[shank_cw_ring]
        verts_shank_top = np.column_stack([shank_cw_2d, np.full(n_shank, head_h + shank_len)])
        vertices = np.vstack([verts_hex_bot, verts_shoulder, verts_shank_top])

        off_sh = n_hex
        off_top = n_hex + n_sh
        faces: List[Tuple[int, int, int]] = []

        # Bottom hex cap (-Z)
        for a, b, c in tris_hex_bot:
            faces.append((a, c, b))

        # Hex outer side walls (z=0 .. head_h)
        for i in range(n_hex):
            u = i
            v = (i + 1) % n_hex
            faces.append((u, v, off_sh + v))
            faces.append((u, off_sh + v, off_sh + u))

        # Shoulder cap (+Z)
        for a, b, c in tris_sh:
            faces.append((off_sh + a, off_sh + b, off_sh + c))

        # Shank side walls (z=head_h .. head_h+shank_len)
        # shank_cw_ring is CW, so traversing backwards (CCW) gives outward normals
        for i in range(n_shank):
            u_local = (i + 1) % n_shank
            v_local = i
            u_bot = off_sh + shank_cw_ring[u_local]
            v_bot = off_sh + shank_cw_ring[v_local]
            u_top = off_top + u_local
            v_top = off_top + v_local
            faces.append((u_bot, v_bot, v_top))
            faces.append((u_bot, v_top, u_top))

        # Shank top cap (+Z); tris_shank_top indexes CCW shank_2d which is reversed(shank_cw_2d)
        for a, b, c in tris_shank_top:
            # Map CCW index -> CW index in verts_shank_top
            ia = off_top + (n_shank - 1 - a)
            ib = off_top + (n_shank - 1 - b)
            ic = off_top + (n_shank - 1 - c)
            faces.append((ia, ib, ic))

        mesh = trimesh.Trimesh(vertices=vertices, faces=np.asarray(faces, dtype=np.int64), process=True)
        if mesh.volume < 0:
            mesh.invert()
        return mesh

    @classmethod
    def _build_hex_nut(cls, diameter: float) -> trimesh.Trimesh:
        """Build a watertight ISO-proportioned hex nut with center bore."""
        d = max(2.0, float(diameter))
        bore_r = d / 2.0
        hex_r = max(bore_r * 1.5, (1.6 * d) / np.sqrt(3.0))
        height = max(1.6, 0.8 * d)
        hex_2d = cls._circle_ring_2d(hex_r, segments=6)
        bore_2d = cls._circle_ring_2d(bore_r, segments=24)
        return cls._extrude_2d_solid(hex_2d, height=height, holes=[bore_2d])

    @classmethod
    def _build_hollow_enclosure(
        cls,
        outer_2d: np.ndarray,
        inner_2d: np.ndarray,
        height: float,
        wall_t: float,
    ) -> trimesh.Trimesh:
        """Build a watertight open-top hollow enclosure/cup with solid bottom floor."""
        outer = np.asarray(outer_2d, dtype=np.float64)
        if cls._signed_area_2d(outer) < 0:
            outer = outer[::-1].copy()
        inner = np.asarray(inner_2d, dtype=np.float64)
        if cls._signed_area_2d(inner) < 0:
            inner = inner[::-1].copy()

        # Top rim triangulation (outer CCW with inner CW hole)
        pts_rim, tris_rim, outer_ring, hole_rings = cls._triangulate_polygon_with_holes(outer, [inner])
        inner_cw_ring = hole_rings[0]
        n_out = len(outer_ring)
        n_in = len(inner_cw_ring)
        n_rim = len(pts_rim)

        _, tris_bot, _, _ = cls._triangulate_polygon_with_holes(outer)
        _, tris_floor, _, _ = cls._triangulate_polygon_with_holes(inner)

        # Vertices:
        # [0 .. n_out-1]                    : outer bottom (z = 0)
        # [n_out .. n_out + n_rim - 1]      : top rim (z = height) = outer_top + inner_top(CW)
        # [n_out + n_rim .. +n_in - 1]      : inner floor (z = wall_t, same CW order as inner_top)
        verts_bot = np.column_stack([pts_rim[:n_out], np.zeros(n_out)])
        verts_rim = np.column_stack([pts_rim, np.full(n_rim, height)])
        verts_floor = np.column_stack([pts_rim[inner_cw_ring], np.full(n_in, wall_t)])
        vertices = np.vstack([verts_bot, verts_rim, verts_floor])

        off_rim = n_out
        off_flr = n_out + n_rim
        faces: List[Tuple[int, int, int]] = []

        # Outer bottom cap (-Z)
        for a, b, c in tris_bot:
            faces.append((a, c, b))

        # Outer walls (z = 0 .. height)
        for i in range(n_out):
            u = i
            v = (i + 1) % n_out
            faces.append((u, v, off_rim + v))
            faces.append((u, off_rim + v, off_rim + u))

        # Top rim (+Z)
        for a, b, c in tris_rim:
            faces.append((off_rim + a, off_rim + b, off_rim + c))

        # Inner walls (z = wall_t .. height, inward-facing using CW ring)
        for i in range(n_in):
            u_top = off_rim + inner_cw_ring[i]
            v_top = off_rim + inner_cw_ring[(i + 1) % n_in]
            u_flr = off_flr + i
            v_flr = off_flr + ((i + 1) % n_in)
            faces.append((u_flr, v_flr, v_top))
            faces.append((u_flr, v_top, u_top))

        # Inner floor cap (+Z); map CCW inner -> CW verts_floor
        for a, b, c in tris_floor:
            ia = off_flr + (n_in - 1 - a)
            ib = off_flr + (n_in - 1 - b)
            ic = off_flr + (n_in - 1 - c)
            faces.append((ia, ib, ic))

        mesh = trimesh.Trimesh(vertices=vertices, faces=np.asarray(faces, dtype=np.int64), process=True)
        if mesh.volume < 0:
            mesh.invert()
        return mesh

    @classmethod
    def _build_l_bracket(cls, length: float, height: float, width: float) -> trimesh.Trimesh:
        """Build a watertight L-bracket extruded along width with printable thickness."""
        L = max(10.0, float(length))
        H = max(10.0, float(height))
        W = max(5.0, float(width))
        t = max(2.0, min(L, H) * 0.2)
        profile = np.array(
            [
                [0.0, 0.0],
                [L, 0.0],
                [L, t],
                [t, t],
                [t, H],
                [0.0, H],
            ],
            dtype=np.float64,
        )
        mesh = cls._extrude_2d_solid(profile, height=W)
        # Rotate so L lies along X, W along Y, H upright along Z
        mesh.apply_transform(trimesh.transformations.rotation_matrix(np.pi / 2.0, [1.0, 0.0, 0.0]))
        return mesh

    @classmethod
    def _build_flange(cls, diameter: float, num_holes: int) -> trimesh.Trimesh:
        """Build a watertight circular mounting flange with center bore and bolt circle."""
        d = max(16.0, float(diameter))
        outer_r = d / 2.0
        bore_r = outer_r * 0.35
        bolt_circle_r = (outer_r + bore_r) / 2.0
        hole_r = max(1.2, min((outer_r - bore_r) * 0.22, 2.5))
        n_holes = max(2, min(12, int(num_holes)))
        thickness = max(3.0, d * 0.12)

        outer = cls._circle_ring_2d(outer_r, segments=48)
        holes = [cls._circle_ring_2d(bore_r, segments=24)]
        for k in range(n_holes):
            ang = 2.0 * np.pi * k / n_holes
            hx = bolt_circle_r * np.cos(ang)
            hy = bolt_circle_r * np.sin(ang)
            holes.append(cls._circle_ring_2d(hole_r, segments=16, cx=hx, cy=hy))
        return cls._extrude_2d_solid(outer, height=thickness, holes=holes)

    def _generate_mesh_from_description(self, description: ParsedShapeDescription,
                                      request: TextTo3DRequest) -> trimesh.Trimesh:
        """Generate watertight 3D CAD mesh from parsed description."""

        shape_type = description.shape_type
        dimensions = description.dimensions
        is_hollow = "hollow" in description.modifiers

        try:
            if shape_type == "cube":
                size = max(2.0, float(dimensions.get("size", 10.0)))
                if is_hollow:
                    wall = max(1.6, min(3.0, size * 0.15))
                    if size > 2.2 * wall:
                        return self._build_hollow_enclosure(
                            self._rect_ring_2d(size, size),
                            self._rect_ring_2d(size - 2 * wall, size - 2 * wall),
                            height=size,
                            wall_t=wall,
                        )
                return trimesh.creation.box(extents=[size, size, size])

            elif shape_type == "box":
                width = max(4.0, float(dimensions.get("width", 30.0)))
                depth = max(4.0, float(dimensions.get("depth", 20.0)))
                height = max(4.0, float(dimensions.get("height", 15.0)))
                if is_hollow:
                    wall = max(1.6, min(3.0, min(width, depth, height) * 0.12))
                    if min(width, depth) > 2.2 * wall and height > wall + 1.0:
                        return self._build_hollow_enclosure(
                            self._rect_ring_2d(width, depth),
                            self._rect_ring_2d(width - 2 * wall, depth - 2 * wall),
                            height=height,
                            wall_t=wall,
                        )
                return trimesh.creation.box(extents=[width, depth, height])

            elif shape_type == "sphere":
                radius = max(1.0, float(dimensions.get("radius", 5.0)))
                return trimesh.creation.uv_sphere(radius=radius)

            elif shape_type == "cylinder":
                radius = max(1.0, float(dimensions.get("radius", 5.0)))
                height = max(1.0, float(dimensions.get("height", 10.0)))
                if is_hollow:
                    wall = max(1.6, min(3.0, radius * 0.25))
                    if radius > wall + 1.0:
                        return self._build_hollow_enclosure(
                            self._circle_ring_2d(radius, segments=32),
                            self._circle_ring_2d(radius - wall, segments=32),
                            height=height,
                            wall_t=wall,
                        )
                return trimesh.creation.cylinder(radius=radius, height=height)

            elif shape_type == "cone":
                radius = max(1.0, float(dimensions.get("base_radius", 5.0)))
                height = max(1.0, float(dimensions.get("height", 10.0)))
                return trimesh.creation.cone(radius=radius, height=height)

            elif shape_type == "gear":
                teeth = int(dimensions.get("teeth", 12))
                module = float(dimensions.get("module", 2.0))
                thickness = float(dimensions.get("thickness", module * 2.5))
                return self._build_spur_gear(teeth=teeth, module=module, thickness=thickness)

            elif shape_type == "bolt":
                diameter = float(dimensions.get("diameter", 6.0))
                length = float(dimensions.get("length", diameter * 3.0))
                return self._build_hex_bolt(diameter=diameter, length=length)

            elif shape_type == "nut":
                diameter = float(dimensions.get("diameter", 6.0))
                return self._build_hex_nut(diameter=diameter)

            elif shape_type == "washer":
                outer_r = max(3.0, float(dimensions.get("outer", 12.0)))
                inner_r = float(dimensions.get("inner", outer_r * 0.5))
                inner_r = max(1.0, min(inner_r, outer_r * 0.85))
                height = max(1.0, float(dimensions.get("height", 2.0)))
                return self._extrude_2d_solid(
                    self._circle_ring_2d(outer_r, segments=36),
                    height=height,
                    holes=[self._circle_ring_2d(inner_r, segments=24)],
                )

            elif shape_type == "bracket":
                length = float(dimensions.get("length", 30.0))
                height = float(dimensions.get("height", 30.0))
                width = float(dimensions.get("width", 15.0))
                return self._build_l_bracket(length=length, height=height, width=width)

            elif shape_type == "flange":
                diameter = float(dimensions.get("diameter", 40.0))
                holes = int(dimensions.get("holes", 4))
                return self._build_flange(diameter=diameter, num_holes=holes)

            elif shape_type == "perforated_shape":
                base_text = description.relationships.get("base_shape", "cube of size 20mm")
                base_desc = self._parse_text_prompt(base_text)
                n_holes = max(1, min(8, int(dimensions.get("hole_count", dimensions.get("hole_config", 2)))))
                if base_desc.shape_type == "cylinder":
                    r = max(6.0, float(base_desc.dimensions.get("radius", 12.0)))
                    h = max(2.0, float(base_desc.dimensions.get("height", 10.0)))
                    outer = self._circle_ring_2d(r, segments=36)
                    if n_holes == 1:
                        holes = [self._circle_ring_2d(r * 0.35, segments=20)]
                    else:
                        ring_r = r * 0.55
                        hole_r = min(r * 0.2, (np.pi * ring_r / n_holes) * 0.55)
                        holes = [
                            self._circle_ring_2d(
                                hole_r,
                                segments=16,
                                cx=ring_r * np.cos(2 * np.pi * k / n_holes),
                                cy=ring_r * np.sin(2 * np.pi * k / n_holes),
                            )
                            for k in range(n_holes)
                        ]
                    return self._extrude_2d_solid(outer, height=h, holes=holes)
                else:
                    size = max(10.0, float(base_desc.dimensions.get("size", base_desc.dimensions.get("width", 20.0))))
                    depth = max(10.0, float(base_desc.dimensions.get("depth", size)))
                    height = max(2.0, float(base_desc.dimensions.get("height", size)))
                    outer = self._rect_ring_2d(size, depth)
                    if n_holes == 1:
                        holes = [self._circle_ring_2d(min(size, depth) * 0.22, segments=20)]
                    elif n_holes == 2:
                        hr = min(size * 0.14, depth * 0.22)
                        holes = [
                            self._circle_ring_2d(hr, segments=16, cx=-size * 0.25, cy=0.0),
                            self._circle_ring_2d(hr, segments=16, cx=size * 0.25, cy=0.0),
                        ]
                    else:
                        ring_r = min(size, depth) * 0.28
                        hr = min(size, depth) * 0.1
                        holes = [
                            self._circle_ring_2d(
                                hr,
                                segments=16,
                                cx=ring_r * np.cos(2 * np.pi * k / n_holes),
                                cy=ring_r * np.sin(2 * np.pi * k / n_holes),
                            )
                            for k in range(n_holes)
                        ]
                    return self._extrude_2d_solid(outer, height=height, holes=holes)

            elif shape_type == "shaft":
                diameter = max(1.0, float(dimensions.get("diameter", 10.0)))
                length = max(1.0, float(dimensions.get("length", 50.0)))
                radius = diameter / 2.0
                return trimesh.creation.cylinder(radius=radius, height=length)

            elif shape_type == "wall":
                thickness = max(0.5, float(dimensions.get("thickness", 2.0)))
                height = max(1.0, float(dimensions.get("height", 30.0)))
                length = max(1.0, float(dimensions.get("length", 100.0)))
                return trimesh.creation.box(extents=[length, thickness, height])

            elif shape_type == "door":
                width = max(1.0, float(dimensions.get("width", 90.0)))
                height = max(1.0, float(dimensions.get("height", 210.0)))
                thickness = 5.0
                return trimesh.creation.box(extents=[width, thickness, height])

            else:
                # Default to a parametric box based on available dimensions
                width = max(1.0, float(dimensions.get("width", dimensions.get("size", 10.0))))
                height = max(1.0, float(dimensions.get("height", dimensions.get("size", 10.0))))
                depth = max(1.0, float(dimensions.get("depth", dimensions.get("thickness", dimensions.get("size", 10.0)))))
                return trimesh.creation.box(extents=[width, depth, height])

        except Exception as e:
            self.logger.warning(f"Error generating {shape_type}: {e}")
            # Fallback
            return trimesh.creation.box(extents=[10, 10, 10])

    def _calculate_confidence_score(self, description: ParsedShapeDescription) -> float:
        """Calculate confidence score for the generated model."""

        score = 0.0

        # Base score for recognized shape types
        if description.shape_type != "unknown":
            score += 0.6

        # Bonus for having dimensions
        if description.dimensions:
            score += 0.2

        # Bonus for modifiers
        if description.modifiers:
            score += 0.1

        # Bonus for relationships
        if description.relationships:
            score += 0.1

        return min(1.0, score)

    def get_supported_shapes(self) -> List[str]:
        """Get list of supported shape types."""

        return [
            "cube", "sphere", "cylinder", "cone",
            "gear", "shaft", "bolt",
            "wall", "door",
            "perforated_shape", "assembly"
        ]

    def get_example_prompts(self) -> List[str]:
        """Get example text prompts for generation."""

        return [
            "a cube of size 20mm",
            "a sphere with radius 15mm",
            "a cylinder with radius 5mm and height 30mm",
            "a gear with 12 teeth and module 2",
            "a shaft with diameter 10mm and length 50mm",
            "a wall of thickness 200mm and height 3m and length 10m",
            "a door with width 900mm and height 2100mm"
        ]


class AIChatAssistant:
    """AI-powered chat assistant for CAD design assistance."""

    def __init__(self):
        self.logger = logging.getLogger(__name__)
        self.conversation_history = []

    def process_query(self, query: str, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Process a user query and provide assistance."""

        query = query.lower().strip()

        response = {
            "answer": "",
            "suggestions": [],
            "commands": [],
            "code_snippets": [],
            "confidence": 0.0
        }

        try:
            # Check domain-specific 3D printing engineering topics first
            domain_resp = self._handle_3d_printing_query(query)
            if domain_resp is not None:
                response.update(domain_resp)
            elif self._is_design_question(query):
                response.update(self._handle_design_question(query, context))
            elif self._is_troubleshooting_query(query):
                response.update(self._handle_troubleshooting(query, context))
            elif self._is_code_request(query):
                response.update(self._handle_code_request(query, context))
            else:
                response["answer"] = self._handle_general_query(query)

            # Add conversation context
            self.conversation_history.append({
                "query": query,
                "response": response,
                "timestamp": np.datetime64('now')
            })

            # Limit history
            if len(self.conversation_history) > 50:
                self.conversation_history = self.conversation_history[-50:]

        except Exception as e:
            self.logger.error(f"Error processing query: {e}")
            response["answer"] = f"Sorry, I encountered an error: {str(e)}"
            response["confidence"] = 0.0

        return response

    def _handle_3d_printing_query(self, query: str) -> Optional[Dict[str, Any]]:
        """Handle domain-specific 3D printing engineering questions with concrete parameters."""
        if any(k in query for k in ("layer height", "layer thickness", "nozzle")):
            return {
                "confidence": 0.92,
                "answer": (
                    "For a standard 0.4 mm nozzle, keep layer height between 25% and 75% of nozzle diameter "
                    "(0.10–0.30 mm): use 0.12 mm for fine detail, 0.20 mm for general PLA/PETG parts, and "
                    "0.28 mm for fast structural drafts. First layer height of 0.20–0.24 mm improves bed adhesion."
                ),
                "suggestions": [
                    "Fine detail: 0.12 mm layer height (PLA 200–210°C, 40–50 mm/s)",
                    "Standard balanced: 0.20 mm layer height (3 perimeters, 20% gyroid infill)",
                    "Fast draft: 0.28 mm layer height (increase hotend temp by +5°C for flow)"
                ],
            }

        if any(k in query for k in ("pla", "petg", "abs", "tpu", "nylon", "temperature", "temp")):
            if "petg" in query:
                return {
                    "confidence": 0.92,
                    "answer": (
                        "PETG prints best at 230–245°C nozzle, 75–85°C bed, and 30–50% part cooling fan. "
                        "Use a slightly larger Z-offset (+0.02 mm vs PLA) and dry filament at 65°C to avoid stringing."
                    ),
                    "suggestions": [
                        "Nozzle 235°C / Bed 80°C / Fan 35%",
                        "Use 3–4 perimeters for functional brackets",
                        "Avoid bare glass without release agent (PETG can bond permanently)"
                    ],
                }
            if "abs" in query or "asa" in query:
                return {
                    "confidence": 0.92,
                    "answer": (
                        "ABS/ASA requires 240–255°C nozzle, 100–110°C heated bed, an enclosed chamber (45–60°C), "
                        "and minimal cooling (0–20% fan) to prevent corner warping and layer delamination."
                    ),
                    "suggestions": [
                        "Add a 6–8 mm brim around large flat footprints",
                        "Keep enclosure closed and preheat bed for 10 minutes",
                        "Ventilate styrene fumes during printing"
                    ],
                }
            if "tpu" in query or "flexible" in query:
                return {
                    "confidence": 0.92,
                    "answer": (
                        "TPU (95A) prints cleanly at 220–230°C nozzle, 40–50°C bed, slow uniform speed (20–30 mm/s), "
                        "and minimal or disabled retraction (0.5–1.0 mm direct drive) to prevent extruder jams."
                    ),
                    "suggestions": [
                        "Use direct-drive extruder at 25 mm/s max",
                        "Disable or reduce retraction to <= 1.0 mm",
                        "Dry TPU at 55°C for 4–6 hours before printing"
                    ],
                }
            if "nylon" in query or "pa12" in query:
                return {
                    "confidence": 0.92,
                    "answer": (
                        "Nylon (PA12/PA6) prints at 255–275°C nozzle and 80–100°C bed in an enclosure. "
                        "Dry thoroughly at 75–80°C for 6+ hours because Nylon absorbs moisture rapidly."
                    ),
                    "suggestions": [
                        "Use PVA glue stick or Garolite bed surface for adhesion",
                        "Print from a drybox at 0–20% fan",
                        "Use 4+ perimeters for gears and load-bearing parts"
                    ],
                }
            return {
                "confidence": 0.92,
                "answer": (
                    "PLA prints reliably at 200–215°C nozzle, 55–60°C bed, 100% part cooling after layer 2, "
                    "and 0.20 mm layer height (0.12 mm for fine detail, 0.28 mm for fast drafts)."
                ),
                "suggestions": [
                    "Standard PLA: 205°C nozzle / 60°C bed / 0.20 mm layers",
                    "Functional strength: 3–4 walls + 25–40% gyroid infill",
                    "Use Auto-Orient in /slicer to minimize overhangs before printing"
                ],
            }

        if any(k in query for k in ("overhang", "bridge", "bridging", "angle")):
            return {
                "confidence": 0.9,
                "answer": (
                    "Most FDM printers handle overhangs up to 45° cleanly with 100% part cooling and inner-before-outer "
                    "perimeter order. Above 45–50°, orient the part flat on the bed or enable supports."
                ),
                "suggestions": [
                    "Run Auto-Orient in /slicer to reduce overhang area automatically",
                    "Inspect red (>45°) overhangs with the Printability Heatmap in /viewer",
                    "Lower layer height (e.g. 0.16 mm) to improve unsupported overhang quality"
                ],
            }

        if any(k in query for k in ("warp", "warping", "adhesion", "bed", "brim", "raft")):
            return {
                "confidence": 0.9,
                "answer": (
                    "To eliminate warping and bed-adhesion failures: clean the build plate with IPA, level the first "
                    "layer (0.20 mm height at 20 mm/s, 0% fan on layer 1), and add a 5–8 mm brim on sharp corners."
                ),
                "suggestions": [
                    "Set first-layer fan to 0% and slow first-layer speed to 20 mm/s",
                    "Add 5–8 mm brim or mouse-ears on sharp corners",
                    "Ensure bed temperature matches filament (PLA 60°C, PETG 80°C, ABS 105°C)"
                ],
            }

        if any(k in query for k in ("infill", "strength", "strong", "perimeter", "wall")):
            return {
                "confidence": 0.9,
                "answer": (
                    "Part strength scales more with perimeter wall count than infill percentage: use 3–5 perimeters "
                    "(1.2–2.0 mm wall thickness) with 25–40% Gyroid or Cubic infill, and orient loads along XY layers."
                ),
                "suggestions": [
                    "Increase perimeters from 2 to 4 before raising infill above 40%",
                    "Verify peak stress & safety factor with TET4 FEA on /analysis",
                    "Keep critical load paths aligned with XY planes rather than Z layer lines"
                ],
            }

        if any(k in query for k in ("tolerance", "clearance", "fit", "gap", "stringing", "retraction")):
            if "stringing" in query or "retraction" in query:
                return {
                    "confidence": 0.9,
                    "answer": (
                        "Reduce stringing by drying filament, lowering nozzle temperature by 5–10°C, and tuning "
                        "retraction (0.8–1.5 mm @ 35 mm/s for direct drive; 4–6 mm @ 45 mm/s for Bowden)."
                    ),
                    "suggestions": [
                        "Direct drive: 1.0 mm retraction at 35 mm/s",
                        "Bowden: 5.0 mm retraction at 45 mm/s",
                        "Enable fast travel (150–200 mm/s) to snap molten strings"
                    ],
                }
            return {
                "confidence": 0.9,
                "answer": (
                    "For FDM 3D printed mating parts, design 0.15–0.20 mm radial clearance for snug press fits, "
                    "0.25–0.35 mm for sliding fits, and 0.40–0.50 mm for print-in-place hinges or gears."
                ),
                "suggestions": [
                    "Snug fit: 0.15–0.20 mm clearance",
                    "Free sliding fit: 0.30 mm clearance",
                    "Print-in-place moving joints: 0.40–0.50 mm clearance"
                ],
            }

        return None

    def _is_design_question(self, query: str) -> bool:
        """Check if query is about design."""
        design_keywords = [
            "design", "model", "shape", "dimension", "size", "create", "build",
            "geometry", "part", "component", "assembly", "drawing"
        ]
        return any(keyword in query for keyword in design_keywords)

    def _is_troubleshooting_query(self, query: str) -> bool:
        """Check if query is about troubleshooting."""
        trouble_keywords = [
            "error", "problem", "issue", "failed", "not working", "help",
            "fix", "troubleshoot", "debug", "why"
        ]
        return any(keyword in query for keyword in trouble_keywords)

    def _is_code_request(self, query: str) -> bool:
        """Check if query is requesting code."""
        code_keywords = [
            "code", "script", "python", "function", "api", "program",
            "automate", "batch", "macro"
        ]
        return any(keyword in query for keyword in code_keywords)

    def _handle_design_question(self, query: str, context: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Handle design-related questions."""

        response = {"confidence": 0.8}

        if "cube" in query or "box" in query:
            response["answer"] = "To create a cube in CAD, you typically need to specify dimensions. For a 20mm cube, you can use parametric modeling or direct mesh creation."
            response["suggestions"] = [
                "Use the text-to-3D generator with prompt: 'a cube of size 20mm'",
                "In parametric CAD, create a box primitive and set all dimensions to 20mm",
                "For 3D printing, ensure wall thickness meets minimum requirements"
            ]

        elif "sphere" in query:
            response["answer"] = "Spheres are useful for organic shapes and can be created parametrically or through mesh generation."
            response["suggestions"] = [
                "Try text prompt: 'a sphere with radius 15mm'",
                "For printing, consider support structures if the sphere is large",
                "Check minimum wall thickness requirements"
            ]

        elif "wall thickness" in query:
            response["answer"] = "Wall thickness is critical for 3D printing. Minimum thickness depends on your printer's nozzle size and material."
            response["suggestions"] = [
                "For FDM printers: minimum 0.8mm wall thickness",
                "For resin printers: minimum 0.3mm wall thickness",
                "Use the validation tool to check your model's wall thickness"
            ]

        elif "support" in query:
            response["answer"] = "Support structures are needed for overhanging features. The angle threshold is typically 45-60 degrees."
            response["suggestions"] = [
                "Use automatic support generation in slicer software",
                "Design parts to minimize overhangs when possible",
                "Consider orientation to reduce support requirements"
            ]

        else:
            response["answer"] = "I can help with various design questions. Try asking about specific shapes, dimensions, or printing considerations."
            response["suggestions"] = [
                "Ask about specific shapes: cubes, spheres, cylinders",
                "Inquire about printing parameters: wall thickness, supports, infill",
                "Request code examples for automation"
            ]

        return response

    def _handle_troubleshooting(self, query: str, context: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Handle troubleshooting queries."""

        response = {"confidence": 0.7}

        if "not watertight" in query or "holes" in query:
            response["answer"] = "Non-watertight meshes have holes or gaps. This prevents proper 3D printing."
            response["suggestions"] = [
                "Use the mesh repair tools in the validation section",
                "Check for self-intersecting faces",
                "Ensure all edges form closed loops"
            ]

        elif "thin walls" in query:
            response["answer"] = "Thin walls can break during printing. The minimum thickness depends on your printer."
            response["suggestions"] = [
                "Increase wall thickness in your design",
                "Use multiple wall layers in slicer settings",
                "Consider material and nozzle size constraints"
            ]

        elif "overhang" in query:
            response["answer"] = "Overhangs require support structures. Angles greater than 45 degrees typically need supports."
            response["suggestions"] = [
                "Re-orient your model to minimize overhangs",
                "Use automatic support generation",
                "Consider tree supports for better removal"
            ]

        else:
            response["answer"] = "Common 3D printing issues include non-watertight meshes, thin walls, and overhangs. Please provide more details about your specific problem."
            response["suggestions"] = [
                "Run the validation tools on your model",
                "Check printer settings and calibration",
                "Review material-specific requirements"
            ]

        return response

    def _handle_code_request(self, query: str, context: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Handle code/script requests."""

        response = {"confidence": 0.9}

        if "batch" in query or "multiple" in query:
            response["answer"] = "For batch processing multiple STL files, you can use the CLI tool with wildcards."
            response["code_snippets"] = [
                "# Process all STL files in a directory",
                "printcad --batch 'models/*.stl' --parallel --auto-summary",
                "",
                "# Python script for custom batch processing",
                "import glob",
                "from pathlib import Path",
                "",
                "stl_files = glob.glob('models/*.stl')",
                "for stl_file in stl_files:",
                "    result = validate_file(Path(stl_file))",
                "    print(f'{stl_file}: {result.success}')",
            ]

        elif "api" in query or "integration" in query:
            response["answer"] = "The REST API allows integration with external systems for automated validation."
            response["code_snippets"] = [
                "# Python example for API integration",
                "import requests",
                "",
                "def validate_model(file_path):",
                "    with open(file_path, 'rb') as f:",
                "        response = requests.post(",
                "            'http://localhost:5000/api/validate',",
                "            files={'file': f}",
                "        )",
                "    return response.json()",
                "",
                "result = validate_model('model.stl')",
                "print(f'Validation: {result[\"success\"]}')",
            ]

        elif "export" in query:
            response["answer"] = "You can export validation results in various formats for integration with other tools."
            response["code_snippets"] = [
                "# Export to JSON",
                "printcad model.stl --output report.json --summary",
                "",
                "# Export to CSV for spreadsheet analysis",
                "import csv",
                "import json",
                "",
                "with open('report.json') as f:",
                "    data = json.load(f)",
                "",
                "with open('report.csv', 'w', newline='') as csvfile:",
                "    writer = csv.writer(csvfile)",
                "    writer.writerow(['Metric', 'Value'])",
                "    for key, value in data['metrics'].items():",
                "        writer.writerow([key, value])",
            ]

        else:
            response["answer"] = "I can provide code examples for various automation tasks."
            response["suggestions"] = [
                "Ask for batch processing scripts",
                "Request API integration examples",
                "Inquire about export automation"
            ]

        return response

    def _handle_general_query(self, query: str) -> str:
        """Handle general queries."""

        if "help" in query:
            return "I'm your CAD assistant. I can help with design questions, troubleshooting 3D printing issues, and provide code examples for automation."

        elif "version" in query or "about" in query:
            return "3D Print CAD Assistant v2.0 - Production-grade 3D model validation and optimization platform with AI-powered features."

        else:
            return "I'm here to help with 3D printing and CAD-related questions. Try asking about specific design issues, validation problems, or automation needs."


class NaturalLanguageDesignParser:
    """Advanced natural language parser for design descriptions."""

    def __init__(self):
        self.logger = logging.getLogger(__name__)

    def parse_design_description(self, text: str) -> Dict[str, Any]:
        """Parse natural language design description into structured parameters."""
        parsed = {
            'shape_type': self._extract_shape_type(text),
            'dimensions': self._extract_dimensions(text),
            'materials': self._extract_materials(text),
            'features': self._extract_features(text),
            'constraints': self._extract_constraints(text),
            'complexity': self._estimate_complexity(text)
        }

        return parsed

    def _extract_shape_type(self, text: str) -> str:
        """Extract primary shape type from description."""
        # Simple keyword matching for demonstration
        keywords = {
            'cube': 'cube',
            'box': 'cube',
            'sphere': 'sphere',
            'ball': 'sphere',
            'cylinder': 'cylinder',
            'tube': 'cylinder',
            'cone': 'cone',
            'pyramid': 'pyramid',
            'gear': 'gear',
            'screw': 'screw',
            'bolt': 'bolt'
        }

        text_lower = text.lower()
        for keyword, shape in keywords.items():
            if keyword in text_lower:
                return shape

        return 'cube'  # Default fallback

    def _extract_dimensions(self, text: str) -> Dict[str, float]:
        """Extract dimensions from natural language."""
        dimensions = {}

        # Look for patterns like "10mm wide", "5cm tall", etc.
        patterns = [
            (r'(\d+(?:\.\d+)?)\s*(mm|cm|m|inch|in)\s*(wide|width|long|length|high|height|tall|thick|thickness)',
             'width'),
            (r'(\d+(?:\.\d+)?)\s*(mm|cm|m|inch|in)\s*(diameter|radius)', 'diameter'),
            (r'(\d+(?:\.\d+)?)\s*(mm|cm|m|inch|in)\s*(deep|depth)', 'depth')
        ]

        for pattern, dim_type in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                value = float(match.group(1))
                unit = match.group(2).lower()

                # Convert to mm
                if unit == 'cm':
                    value *= 10
                elif unit == 'm':
                    value *= 1000
                elif unit in ['inch', 'in']:
                    value *= 25.4

                dimensions[dim_type] = value

        return dimensions

    def _extract_materials(self, text: str) -> List[str]:
        """Extract material requirements from description."""
        materials = []

        material_keywords = [
            'plastic', 'metal', 'aluminum', 'steel', 'wood', 'ceramic',
            'resin', 'carbon fiber', 'titanium', 'brass'
        ]

        text_lower = text.lower()
        for material in material_keywords:
            if material in text_lower:
                materials.append(material)

        return materials or ['plastic']  # Default

    def _extract_features(self, text: str) -> List[str]:
        """Extract design features from description."""
        features = []

        feature_keywords = [
            'hole', 'holes', 'thread', 'threads', 'groove', 'grooves',
            'chamfer', 'fillet', 'engraving', 'emboss', 'cutout'
        ]

        text_lower = text.lower()
        for feature in feature_keywords:
            if feature in text_lower:
                features.append(feature)

        return features

    def _extract_constraints(self, text: str) -> Dict[str, Any]:
        """Extract design constraints."""
        constraints = {}

        # Look for constraints like "must fit in 10cm space"
        constraint_patterns = [
            (r'must fit in (\d+(?:\.\d+)?)\s*(mm|cm|m)', 'max_size'),
            (r'weight less than (\d+(?:\.\d+)?)\s*(g|kg)', 'max_weight'),
            (r'strength of (\d+(?:\.\d+)?)\s*(mpa|psi)', 'min_strength')
        ]

        for pattern, constraint_type in constraint_patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                value = float(match.group(1))
                unit = match.group(2).lower()

                # Convert units
                if constraint_type == 'max_size' and unit == 'cm':
                    value *= 10
                elif constraint_type == 'max_size' and unit == 'm':
                    value *= 1000
                elif constraint_type == 'max_weight' and unit == 'kg':
                    value *= 1000

                constraints[constraint_type] = value

        return constraints

    def _estimate_complexity(self, text: str) -> int:
        """Estimate design complexity based on description length and keywords."""
        base_complexity = len(text.split()) * 2  # Base on word count

        complexity_keywords = ['complex', 'detailed', 'intricate', 'precise', 'multiple parts']
        for keyword in complexity_keywords:
            if keyword in text.lower():
                base_complexity += 50

        return min(base_complexity, 1000)  # Cap at 1000


class EnhancedTextTo3DGenerator:
    """Enhanced text-to-3D generator with natural language processing."""

    def __init__(self):
        self.parser = NaturalLanguageDesignParser()
        self.logger = logging.getLogger(__name__)

    def generate_from_natural_language(self, text: str, model: GenerationModel = GenerationModel.AI_ENHANCED) -> GeneratedModel:
        """Generate 3D model from natural language description."""
        # Parse the natural language input
        parsed_design = self.parser.parse_design_description(text)

        self.logger.info(f"Parsed design: {parsed_design}")

        # Generate model based on parsed parameters
        mesh = self._generate_mesh_from_parsed(parsed_design)

        # Create metadata
        metadata = {
            'original_text': text,
            'parsed_design': parsed_design,
            'generation_model': model.value,
            'complexity_score': parsed_design['complexity']
        }

        return GeneratedModel(
            mesh=mesh,
            metadata=metadata,
            generation_steps=[f"Parsed: {text}", f"Generated {parsed_design['shape_type']}"],
            confidence_score=self._calculate_confidence(parsed_design)
        )

    def _generate_mesh_from_parsed(self, parsed: Dict[str, Any]) -> trimesh.Trimesh:
        """Generate mesh from parsed design parameters."""
        shape_type = parsed['shape_type']
        dimensions = parsed['dimensions']

        # Generate basic shape
        if shape_type == 'cube':
            size = dimensions.get('width', 50.0)
            mesh = trimesh.creation.box(extents=[size, size, size])
        elif shape_type == 'sphere':
            radius = dimensions.get('diameter', 50.0) / 2
            mesh = trimesh.creation.icosphere(radius=radius)
        elif shape_type == 'cylinder':
            radius = dimensions.get('diameter', 50.0) / 2
            height = dimensions.get('height', 50.0)
            mesh = trimesh.creation.cylinder(radius=radius, height=height)
        else:
            # Default to cube
            mesh = trimesh.creation.box(extents=[50.0, 50.0, 50.0])

        # Apply features if specified
        for feature in parsed['features']:
            mesh = self._apply_feature(mesh, feature, dimensions)

        return mesh

    def _apply_feature(self, mesh: trimesh.Trimesh, feature: str, dimensions: Dict[str, float]) -> trimesh.Trimesh:
        """Apply a feature to the mesh."""
        if feature == 'hole':
            # Simple hole in the center
            hole_radius = dimensions.get('diameter', 50.0) * 0.1
            hole_depth = dimensions.get('depth', 50.0) * 0.5

            # Create hole cylinder and subtract
            hole = trimesh.creation.cylinder(radius=hole_radius, height=hole_depth)
            hole.apply_translation([0, 0, -hole_depth/2])

            # Subtract hole from mesh (simplified)
            # In practice, would use proper boolean operations
            pass

        return mesh

    def _calculate_confidence(self, parsed: Dict[str, Any]) -> float:
        """Calculate confidence score for the generation."""
        # Higher confidence if more parameters were extracted
        param_count = len(parsed['dimensions']) + len(parsed['materials']) + len(parsed['features'])
        confidence = min(1.0, param_count / 5.0)  # Max 5 parameters

        return confidence


text_to_3d_generator = TextTo3DGenerator()
ai_chat_assistant = AIChatAssistant()


def generate_3d_from_text(prompt: str, model: GenerationModel = GenerationModel.BASIC_PARAMETRIC) -> GeneratedModel:
    """Convenience function for text-to-3D generation."""
    request = TextTo3DRequest(text_prompt=prompt, model=model)
    return text_to_3d_generator.generate_from_text(request)


def chat_with_ai_assistant(query: str, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Convenience function for AI chat assistance."""
    return ai_chat_assistant.process_query(query, context)
