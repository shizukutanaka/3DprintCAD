"""3D FDM Thermal Warping, Layer-Cooling & Delamination Risk Simulator.

Evaluates real layer-by-layer 3D cross-sectional geometry from an STL mesh to
predict:
1. Thermo-elastic corner warping lift (mm) and bed-peel risk based on material
   CTE, glass-transition temperature, bed/chamber temperatures, and base span.
2. Layer heat-soak / curling risk where small cross-sections print faster than
   the material's minimum cooling time.
3. Z-axis delamination / necking stress-concentration planes where cross-section
   area drops abruptly (>55%) between adjacent layers.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List

import numpy as np
import trimesh

MATERIAL_THERMAL_PROPS: Dict[str, Dict[str, Any]] = {
    "pla": {
        "name": "PLA",
        "cte_per_c": 68e-6,
        "tg_c": 60.0,
        "default_bed_c": 60.0,
        "default_nozzle_c": 205.0,
        "min_layer_time_s": 8.0,
        "adhesion_factor": 1.00,
        "enclosure_recommended": False,
    },
    "petg": {
        "name": "PETG",
        "cte_per_c": 60e-6,
        "tg_c": 80.0,
        "default_bed_c": 75.0,
        "default_nozzle_c": 240.0,
        "min_layer_time_s": 10.0,
        "adhesion_factor": 0.95,
        "enclosure_recommended": False,
    },
    "abs": {
        "name": "ABS",
        "cte_per_c": 90e-6,
        "tg_c": 105.0,
        "default_bed_c": 100.0,
        "default_nozzle_c": 245.0,
        "min_layer_time_s": 12.0,
        "adhesion_factor": 0.65,
        "enclosure_recommended": True,
    },
    "asa": {
        "name": "ASA",
        "cte_per_c": 85e-6,
        "tg_c": 100.0,
        "default_bed_c": 100.0,
        "default_nozzle_c": 250.0,
        "min_layer_time_s": 12.0,
        "adhesion_factor": 0.70,
        "enclosure_recommended": True,
    },
    "nylon": {
        "name": "Nylon (PA)",
        "cte_per_c": 95e-6,
        "tg_c": 70.0,
        "default_bed_c": 80.0,
        "default_nozzle_c": 260.0,
        "min_layer_time_s": 14.0,
        "adhesion_factor": 0.55,
        "enclosure_recommended": True,
    },
    "pc": {
        "name": "Polycarbonate (PC)",
        "cte_per_c": 65e-6,
        "tg_c": 147.0,
        "default_bed_c": 110.0,
        "default_nozzle_c": 275.0,
        "min_layer_time_s": 14.0,
        "adhesion_factor": 0.55,
        "enclosure_recommended": True,
    },
    "tpu": {
        "name": "TPU 95A",
        "cte_per_c": 120e-6,
        "tg_c": 45.0,
        "default_bed_c": 50.0,
        "default_nozzle_c": 225.0,
        "min_layer_time_s": 12.0,
        "adhesion_factor": 1.15,
        "enclosure_recommended": False,
    },
}


def simulate_thermal_warping(
    mesh: trimesh.Trimesh,
    material: str = "abs",
    bed_temp_c: float | None = None,
    chamber_temp_c: float = 25.0,
    print_speed_mm_s: float = 50.0,
    infill_density: float = 0.20,
    num_sample_layers: int = 40,
) -> Dict[str, Any]:
    """Run layer-by-layer 3D thermal warping, cooling, and delamination analysis."""
    mat_key = material.strip().lower()
    if mat_key not in MATERIAL_THERMAL_PROPS:
        raise ValueError(
            f"Unsupported material '{material}'. Choose from {sorted(MATERIAL_THERMAL_PROPS.keys())}."
        )
    if mesh is None or len(mesh.vertices) == 0 or len(mesh.faces) == 0:
        raise ValueError("Input mesh is empty.")

    props = MATERIAL_THERMAL_PROPS[mat_key]
    bed_c = float(props["default_bed_c"] if bed_temp_c is None else bed_temp_c)
    chamber_c = max(10.0, min(120.0, float(chamber_temp_c)))
    speed = max(10.0, min(300.0, float(print_speed_mm_s)))
    infill = max(0.0, min(1.0, float(infill_density)))

    # Work on a Z>=0 seated copy
    m = mesh.copy()
    z_min = float(m.bounds[0][2])
    m.apply_translation([0.0, 0.0, -z_min])
    bounds = np.asarray(m.bounds, dtype=np.float64)
    extents = bounds[1] - bounds[0]
    height = float(extents[2])
    if height <= 1e-4:
        raise ValueError("Input mesh has zero height.")

    n_samples = max(8, min(60, int(num_sample_layers)))
    eps = min(0.15, height * 0.02)
    z_heights = np.linspace(eps, height - eps, n_samples)

    sections = m.section_multiplane(
        plane_origin=[0.0, 0.0, 0.0],
        plane_normal=[0.0, 0.0, 1.0],
        heights=z_heights,
    )

    layer_profiles: List[Dict[str, Any]] = []
    hotspots: List[Dict[str, Any]] = []
    prev_area: float | None = None
    max_cooling_risk = 0.0
    max_necking_risk = 0.0
    cooling_risk_layers = 0
    necking_planes_z: List[float] = []

    min_layer_time = float(props["min_layer_time_s"])
    line_width = 0.45

    base_area = 0.0
    base_span = 0.0
    base_perimeter = 0.0
    base_corners_xy: List[List[float]] = []

    for idx, (z_val, sec) in enumerate(zip(z_heights, sections)):
        if sec is None:
            area = 0.0
            perim = 0.0
            span = 0.0
            cx, cy = float((bounds[0][0] + bounds[1][0]) * 0.5), float((bounds[0][1] + bounds[1][1]) * 0.5)
        else:
            area = abs(float(sec.area))
            perim = float(sec.length)
            sb = sec.bounds
            if sb is not None and len(sb) == 2:
                dx = float(sb[1][0] - sb[0][0])
                dy = float(sb[1][1] - sb[0][1])
                span = math.hypot(dx, dy)
                cx = float((sb[0][0] + sb[1][0]) * 0.5)
                cy = float((sb[0][1] + sb[1][1]) * 0.5)
                if idx == 0:
                    base_corners_xy = [
                        [float(sb[0][0]), float(sb[0][1])],
                        [float(sb[1][0]), float(sb[0][1])],
                        [float(sb[1][0]), float(sb[1][1])],
                        [float(sb[0][0]), float(sb[1][1])],
                    ]
            else:
                span = 0.0
                cx, cy = 0.0, 0.0

        if idx == 0:
            base_area = area
            base_span = span
            base_perimeter = perim

        # Estimate layer print time: 2 perimeters + infill path length
        infill_len = (area * infill) / line_width
        total_path = perim * 2.0 + infill_len
        est_time_s = max(0.5, total_path / speed)

        cooling_risk = max(0.0, min(1.0, (min_layer_time - est_time_s) / min_layer_time)) if area > 0.1 else 0.0
        if cooling_risk >= 0.35:
            cooling_risk_layers += 1
        max_cooling_risk = max(max_cooling_risk, cooling_risk)

        necking_risk = 0.0
        if prev_area is not None and prev_area > 5.0 and area > 0.1:
            drop = 1.0 - (area / prev_area)
            if drop > 0.55:
                necking_risk = min(1.0, (drop - 0.55) / 0.40)
                necking_planes_z.append(round(float(z_val), 2))
                hotspots.append(
                    {
                        "x": round(cx, 2),
                        "y": round(cy, 2),
                        "z": round(float(z_val), 2),
                        "kind": "necking",
                        "severity": round(necking_risk, 2),
                        "label": f"Z={z_val:.1f}mm cross-section drop ({drop*100:.0f}%)",
                    }
                )
        max_necking_risk = max(max_necking_risk, necking_risk)
        if area > 0.1:
            prev_area = area

        layer_profiles.append(
            {
                "z_mm": round(float(z_val), 2),
                "area_mm2": round(area, 2),
                "perimeter_mm": round(perim, 2),
                "span_mm": round(span, 2),
                "est_layer_time_s": round(est_time_s, 2),
                "cooling_risk": round(cooling_risk, 3),
                "necking_risk": round(necking_risk, 3),
            }
        )

    # Fallback base span from mesh bounding box if lowest slice missed
    if base_span <= 1e-3:
        base_span = math.hypot(float(extents[0]), float(extents[1]))
        base_area = float(extents[0] * extents[1])
        base_corners_xy = [
            [float(bounds[0][0]), float(bounds[0][1])],
            [float(bounds[1][0]), float(bounds[0][1])],
            [float(bounds[1][0]), float(bounds[1][1])],
            [float(bounds[0][0]), float(bounds[1][1])],
        ]

    # Thermo-elastic warping curl displacement model
    cte = float(props["cte_per_c"])
    tg = float(props["tg_c"])
    adhesion = float(props["adhesion_factor"])

    delta_t_chamber = max(0.0, tg - chamber_c)
    delta_t_bed = max(0.0, tg - bed_c)
    # Effective thermal contraction strain driven by glass-transition cooling
    eps_th = cte * (0.65 * delta_t_chamber + 0.35 * delta_t_bed)

    # Shape sharpness factor: circular footprints distribute peel stress evenly (isoperimetric ratio ~ 1),
    # sharp rectangles / thin long bars concentrate corner peel stress (> 1.15)
    iso_ratio = (base_perimeter / max(2.0 * math.sqrt(math.pi * max(base_area, 1e-3)), 1e-3)) if base_perimeter > 0 else 1.13
    sharpness = max(0.85, min(1.8, iso_ratio))

    # Warping corner lift scales quadratically with uninterrupted span L and inversely with effective bending stiffness
    # Calibrated to empirical FDM warp data (PLA 120 mm bar ~0.2-0.3 mm; open ABS 120 mm bar ~1.0-1.4 mm)
    h_eff = max(min(height, 25.0), 4.0)
    warp_lift_mm = (eps_th * (base_span ** 2) * sharpness) / (10.0 * h_eff * adhesion)
    warp_lift_mm = max(0.0, float(warp_lift_mm))

    # Composite risk score (0..100)
    warp_component = min(70.0, (warp_lift_mm / 1.2) * 70.0)
    cooling_component = min(20.0, max_cooling_risk * 20.0)
    necking_component = min(15.0, max_necking_risk * 15.0)
    risk_score = int(round(min(100.0, warp_component + cooling_component + necking_component)))

    if risk_score >= 70:
        verdict = "CRITICAL"
    elif risk_score >= 45:
        verdict = "HIGH"
    elif risk_score >= 22:
        verdict = "MODERATE"
    else:
        verdict = "LOW"

    # Add base corner warp hotspots when warp lift is meaningful
    if warp_lift_mm >= 0.12:
        sev = round(min(1.0, warp_lift_mm / 1.2), 2)
        for corner_xy in base_corners_xy[:4]:
            hotspots.append(
                {
                    "x": round(corner_xy[0], 2),
                    "y": round(corner_xy[1], 2),
                    "z": 0.2,
                    "kind": "warp_corner",
                    "severity": sev,
                    "label": f"Corner lift ~{warp_lift_mm:.2f} mm",
                }
            )

    # Add worst heat-soak hotspot if present
    if max_cooling_risk >= 0.4:
        worst_cool = max(layer_profiles, key=lambda lp: lp["cooling_risk"])
        hotspots.append(
            {
                "x": round(float((bounds[0][0] + bounds[1][0]) * 0.5), 2),
                "y": round(float((bounds[0][1] + bounds[1][1]) * 0.5), 2),
                "z": worst_cool["z_mm"],
                "kind": "heat_soak",
                "severity": round(worst_cool["cooling_risk"], 2),
                "label": f"Heat soak at Z={worst_cool['z_mm']:.1f}mm ({worst_cool['est_layer_time_s']:.1f}s/layer)",
            }
        )

    # Actionable engineering recommendations
    recommendations: List[str] = []
    rec_brim_mm = 0.0
    if warp_lift_mm >= 0.6:
        rec_brim_mm = 10.0
        recommendations.append(f"Enable a {rec_brim_mm:.0f} mm brim to anchor corners against {warp_lift_mm:.2f} mm predicted curl.")
    elif warp_lift_mm >= 0.25:
        rec_brim_mm = 6.0
        recommendations.append(f"Add a {rec_brim_mm:.0f} mm brim for extra Layer-0 bed adhesion.")
    if props["enclosure_recommended"] and chamber_c < 45.0:
        recommendations.append(f"Use a heated/passive enclosure (>= 45-55 C) for {props['name']} to cut thermal contraction.")
    if bed_c < float(props["default_bed_c"]) - 5.0:
        recommendations.append(f"Raise bed temperature from {bed_c:.0f} C to {props['default_bed_c']:.0f} C.")
    if cooling_risk_layers > 0:
        recommendations.append(f"Set minimum layer time >= {min_layer_time:.0f} s (detected {cooling_risk_layers} fast-printing heat-soak layers).")
    if necking_planes_z:
        recommendations.append(f"Add fillets or increase perimeters near Z={necking_planes_z[0]:.1f} mm (abrupt cross-section drop).")
    if not recommendations:
        recommendations.append("Low thermal warp risk — standard skirt adhesion and default cooling are sufficient.")

    return {
        "material": props["name"],
        "material_key": mat_key,
        "bed_temp_c": round(bed_c, 1),
        "chamber_temp_c": round(chamber_c, 1),
        "tg_c": round(tg, 1),
        "base_span_mm": round(base_span, 2),
        "base_area_mm2": round(base_area, 2),
        "model_height_mm": round(height, 2),
        "predicted_warp_lift_mm": round(warp_lift_mm, 3),
        "risk_score": risk_score,
        "verdict": verdict,
        "cooling_risk_layers": cooling_risk_layers,
        "max_cooling_risk": round(max_cooling_risk, 3),
        "necking_planes_z_mm": necking_planes_z,
        "recommended_brim_mm": rec_brim_mm,
        "recommendations": recommendations,
        "hotspots": hotspots,
        "layer_profiles": layer_profiles,
    }
