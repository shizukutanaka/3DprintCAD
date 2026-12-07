"""Blueprint for Advanced 3D Slicing: Gyroid TPMS Infill, Adaptive Layers, and Bed Adhesion."""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Optional

from flask import Blueprint, current_app, jsonify, request
from werkzeug.utils import secure_filename

from ..adapters import load_mesh
from ..core.slicing.gcode_generator import GcodeGenerator, GcodeSettings
from ..core.slicing.slicing_engine import InfillPattern, SliceSettings, SlicingEngine

logger = logging.getLogger(__name__)

slicer_advanced_bp = Blueprint("slicer_advanced", __name__)


def _resolve_upload_path(file_id: str) -> Optional[Path]:
    safe_id = secure_filename(file_id)
    if not safe_id:
        return None
    upload_dir = Path(current_app.config.get("UPLOAD_FOLDER", "uploads"))
    direct = upload_dir / safe_id
    if direct.exists() and direct.is_file():
        return direct
    for candidate in upload_dir.glob(f"{safe_id}*"):
        if candidate.is_file():
            return candidate
    results_dir = Path(current_app.config.get("RESULTS_FOLDER", "results"))
    res_direct = results_dir / safe_id
    if res_direct.exists() and res_direct.is_file():
        return res_direct
    return None


@slicer_advanced_bp.route("/slicer/advanced-slice/<file_id>", methods=["POST"])
def advanced_slice_endpoint(file_id: str):
    """Slice an uploaded 3D mesh with Gyroid TPMS / Honeycomb infill, adaptive layers, and brim/skirt adhesion."""
    mesh_path = _resolve_upload_path(file_id)
    if not mesh_path:
        return jsonify({"success": False, "error": "File not found"}), 404

    payload = request.get_json(silent=True) or {}
    try:
        layer_height = max(0.05, min(0.6, float(payload.get("layer_height", 0.2))))
        infill_density = max(0.0, min(100.0, float(payload.get("infill_density", 20.0))))
        print_speed = max(10.0, min(300.0, float(payload.get("print_speed", 60.0))))
        support_enabled = bool(payload.get("support_enabled", False))

        pattern_raw = str(payload.get("infill_pattern", "gyroid")).strip().lower()
        pattern_map = {
            "gyroid": InfillPattern.GYROID,
            "honeycomb": InfillPattern.HONEYCOMB,
            "grid": InfillPattern.GRID,
            "rectilinear": InfillPattern.RECTILINEAR,
        }
        if pattern_raw not in pattern_map:
            return jsonify(
                {
                    "success": False,
                    "error": f"Unsupported infill_pattern '{pattern_raw}'. Expected gyroid, honeycomb, grid, or rectilinear.",
                }
            ), 400

        adaptive_layers = bool(payload.get("adaptive_layers", False))
        adaptive_min = max(0.05, min(0.3, float(payload.get("adaptive_min_mm", 0.10))))
        adaptive_max = max(adaptive_min, min(0.5, float(payload.get("adaptive_max_mm", 0.28))))

        adhesion_type = str(payload.get("adhesion_type", "none")).strip().lower()
        if adhesion_type not in ("none", "skirt", "brim"):
            return jsonify(
                {
                    "success": False,
                    "error": f"Unsupported adhesion_type '{adhesion_type}'. Expected none, skirt, or brim.",
                }
            ), 400
        brim_width_mm = max(1.0, min(20.0, float(payload.get("brim_width_mm", 5.0))))
        skirt_loops = max(1, min(10, int(payload.get("skirt_loops", 2))))
        skirt_distance_mm = max(1.0, min(15.0, float(payload.get("skirt_distance_mm", 3.0))))

        mesh = load_mesh(mesh_path)
        # Ensure part sits on the Z=0 build plate so G-code never drops below Z=0
        if mesh.bounds is not None and float(mesh.bounds[0][2]) != 0.0:
            mesh = mesh.copy()
            mesh.apply_translation([0.0, 0.0, -float(mesh.bounds[0][2])])

        settings = SliceSettings(
            layer_height=layer_height,
            first_layer_height=min(layer_height, 0.2),
            adaptive_layers=adaptive_layers,
            adaptive_layer_height_min=adaptive_min,
            adaptive_layer_height_max=adaptive_max,
            infill_density=infill_density,
            infill_pattern=pattern_map[pattern_raw],
            support_enabled=support_enabled,
            print_speed=print_speed,
            adhesion_type=adhesion_type,
            brim_width_mm=brim_width_mm,
            skirt_loops=skirt_loops,
            skirt_distance_mm=skirt_distance_mm,
        )

        engine = SlicingEngine(settings)
        slice_res = engine.slice_mesh(mesh)
        if not slice_res.success or not slice_res.layers:
            return jsonify({"success": False, "error": "Slicing produced no layers"}), 400

        gcode_settings = GcodeSettings(
            perimeter_speed=print_speed,
            infill_speed=print_speed,
            variable_layer_height=adaptive_layers,
        )
        generator = GcodeGenerator(gcode_settings)
        results_dir = Path(current_app.config.get("RESULTS_FOLDER", "results"))
        results_dir.mkdir(parents=True, exist_ok=True)
        out_name = f"adv_{pattern_raw}_{uuid.uuid4().hex[:8]}.gcode"
        out_path = results_dir / out_name
        gcode_res = generator.generate_gcode(slice_res.layers, output_path=out_path)
        if not gcode_res.success:
            return jsonify({"success": False, "error": "G-code generation failed"}), 500

        layer_heights = [round(float(l.layer_height), 4) for l in slice_res.layers]
        adhesion_loops = len(getattr(slice_res.layers[0], "adhesion_paths", []) or [])
        infill_paths_total = sum(len(l.infill) for l in slice_res.layers)
        gcode_lines = len((gcode_res.gcode_content or "").splitlines())
        layer_summary = [
            {
                "z": round(float(l.z_height), 3),
                "layer_height": round(float(l.layer_height), 4),
                "perimeters": len(l.perimeters),
                "infill_lines": len(l.infill),
                "adhesion_loops": len(getattr(l, "adhesion_paths", []) or []),
            }
            for l in slice_res.layers
        ]

        return (
            jsonify(
                {
                    "success": True,
                    "slicing_result": {
                        "total_layers": int(slice_res.total_layers),
                        "estimated_time_minutes": round(float(slice_res.total_print_time_seconds) / 60.0, 2),
                        "material_grams": round(float(slice_res.total_material_grams), 2),
                        "infill_pattern": pattern_raw,
                        "infill_paths_total": int(infill_paths_total),
                        "adaptive_layers": adaptive_layers,
                        "min_layer_height_mm": min(layer_heights) if layer_heights else layer_height,
                        "max_layer_height_mm": max(layer_heights) if layer_heights else layer_height,
                        "adhesion_type": adhesion_type,
                        "adhesion_loops": int(adhesion_loops),
                    },
                    "gcode_lines": gcode_lines,
                    "layer_data": layer_summary,
                    "gcode_filename": out_name,
                    "download_url": f"/results/{out_name}",
                }
            ),
            200,
        )
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        logger.exception("Advanced slicing failed")
        return jsonify({"success": False, "error": f"Advanced slicing failed: {exc}"}), 500


@slicer_advanced_bp.route("/slicer/thermal-risk/<file_id>", methods=["POST"])
def thermal_risk_endpoint(file_id: str):
    """Run 3D FDM thermal warping, layer-cooling, and Z-necking delamination analysis."""
    mesh_path = _resolve_upload_path(file_id)
    if not mesh_path:
        return jsonify({"success": False, "error": "File not found"}), 404

    data = request.get_json(silent=True) or {}
    try:
        from ..core.slicing.thermal_warping_sim import simulate_thermal_warping

        material = str(data.get("material", "abs")).strip().lower()
        bed_temp = data.get("bed_temp_c")
        bed_temp_c = float(bed_temp) if bed_temp is not None and str(bed_temp).strip() != "" else None
        chamber_temp_c = float(data.get("chamber_temp_c", 25.0))
        print_speed_mm_s = float(data.get("print_speed_mm_s", 50.0))
        infill_density = float(data.get("infill_density", 0.20))
        if infill_density > 1.0:
            infill_density = infill_density / 100.0

        mesh = load_mesh(mesh_path)
        result = simulate_thermal_warping(
            mesh,
            material=material,
            bed_temp_c=bed_temp_c,
            chamber_temp_c=chamber_temp_c,
            print_speed_mm_s=print_speed_mm_s,
            infill_density=infill_density,
        )
        return jsonify({"success": True, "file_id": file_id, "thermal_risk": result}), 200
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        logger.exception("Thermal warping simulation failed")
        return jsonify({"success": False, "error": f"Thermal risk simulation failed: {exc}"}), 500


@slicer_advanced_bp.route("/slicer/split-connectors/<file_id>", methods=["POST"])
def split_connectors_endpoint(file_id: str):
    """Split a 3D mesh into two watertight halves with alignment dowel pins & clearance sockets."""
    mesh_path = _resolve_upload_path(file_id)
    if not mesh_path:
        return jsonify({"success": False, "error": "File not found"}), 404

    data = request.get_json(silent=True) or {}
    try:
        from ..core.analysis.split_connectors import split_mesh_with_dowel_connectors

        axis = str(data.get("axis", "z")).strip().lower()
        ratio = float(data.get("ratio", 0.5))
        if ratio > 1.0:
            ratio = ratio / 100.0
        pin_count = int(data.get("pin_count", 2))
        pin_diameter_mm = float(data.get("pin_diameter_mm", 4.0))
        pin_length_mm = float(data.get("pin_length_mm", 5.0))
        clearance_mm = float(data.get("clearance_mm", 0.25))
        resolution = int(data.get("resolution", 44))

        mesh = load_mesh(mesh_path)
        part_a, part_b, summary = split_mesh_with_dowel_connectors(
            mesh,
            axis=axis,
            ratio=ratio,
            pin_count=pin_count,
            pin_diameter_mm=pin_diameter_mm,
            pin_length_mm=pin_length_mm,
            clearance_mm=clearance_mm,
            resolution=resolution,
        )

        upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
        results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
        results_folder.mkdir(parents=True, exist_ok=True)
        uid = uuid.uuid4().hex[:8]
        stem = Path(file_id).stem

        name_a = f"{stem}_partA_pins_{uid}.stl"
        name_b = f"{stem}_partB_sockets_{uid}.stl"
        part_a.export(str(results_folder / name_a), file_type="stl")
        part_b.export(str(results_folder / name_b), file_type="stl")
        # Also mirror to upload folder so users can open either half directly in /viewer or /slicer
        part_a.export(str(upload_folder / name_a), file_type="stl")
        part_b.export(str(upload_folder / name_b), file_type="stl")

        return (
            jsonify(
                {
                    "success": True,
                    "file_id": file_id,
                    "split": summary,
                    "part_a": {
                        "file_id": name_a,
                        "stl_url": f"/results/{name_a}",
                        "viewer_url": f"/viewer?file={name_a}",
                        "slicer_url": f"/slicer?file={name_a}",
                    },
                    "part_b": {
                        "file_id": name_b,
                        "stl_url": f"/results/{name_b}",
                        "viewer_url": f"/viewer?file={name_b}",
                        "slicer_url": f"/slicer?file={name_b}",
                    },
                }
            ),
            200,
        )
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        logger.exception("Connector split failed")
        return jsonify({"success": False, "error": f"Connector split failed: {exc}"}), 500


@slicer_advanced_bp.route("/slicer/resin-drain/<file_id>", methods=["POST"])
def resin_drain_vent_endpoint(file_id: str):
    """Hollow a mesh for SLA/MSLA resin printing, detect/eliminate suction cups, and punch drain/vent holes."""
    mesh_path = _resolve_upload_path(file_id)
    if not mesh_path:
        return jsonify({"success": False, "error": "File not found"}), 404

    data = request.get_json(silent=True) or {}
    try:
        from ..core.analysis.resin_drain_vent_sdf import hollow_and_vent_for_resin

        wall_thickness_mm = float(data.get("wall_thickness_mm", 2.5))
        drain_diameter_mm = float(data.get("drain_diameter_mm", 5.0))
        vent_diameter_mm = float(data.get("vent_diameter_mm", 2.5))
        plug_clearance_mm = float(data.get("plug_clearance_mm", 0.15))
        resolution = int(data.get("resolution", 52))

        mesh = load_mesh(mesh_path)
        shell_mesh, plug_mesh, summary = hollow_and_vent_for_resin(
            mesh,
            wall_thickness_mm=wall_thickness_mm,
            drain_diameter_mm=drain_diameter_mm,
            vent_diameter_mm=vent_diameter_mm,
            plug_clearance_mm=plug_clearance_mm,
            resolution=resolution,
        )

        upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
        results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
        results_folder.mkdir(parents=True, exist_ok=True)
        uid = uuid.uuid4().hex[:8]
        stem = Path(file_id).stem

        shell_name = f"{stem}_resin_vented_{uid}.stl"
        plug_name = f"{stem}_drain_plug_{uid}.stl"
        shell_mesh.export(str(results_folder / shell_name), file_type="stl")
        shell_mesh.export(str(upload_folder / shell_name), file_type="stl")
        plug_mesh.export(str(results_folder / plug_name), file_type="stl")
        plug_mesh.export(str(upload_folder / plug_name), file_type="stl")

        return (
            jsonify(
                {
                    "success": True,
                    "file_id": shell_name,
                    "stl_url": f"/results/{shell_name}",
                    "plug_stl_url": f"/results/{plug_name}",
                    "viewer_url": f"/viewer?file={shell_name}",
                    "resin_drain": summary,
                }
            ),
            200,
        )
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        logger.exception("Resin hollow/drain generation failed")
        return jsonify({"success": False, "error": f"Resin hollow/drain failed: {exc}"}), 500


@slicer_advanced_bp.route("/slicer/calibration-benchmark", methods=["POST"])
def calibration_benchmark_endpoint():
    """Synthesize a watertight 3D printer calibration & tolerance benchmark STL ready to slice."""
    data = request.get_json(silent=True) or {}
    try:
        from ..core.analysis.calibration_benchmark import generate_calibration_benchmark

        preset = str(data.get("preset", "all_in_one"))
        nozzle_diameter_mm = float(data.get("nozzle_diameter_mm", 0.4))
        min_clearance_mm = float(data.get("min_clearance_mm", 0.15))
        plate_thickness_mm = float(data.get("plate_thickness_mm", 5.0))

        mesh, summary = generate_calibration_benchmark(
            preset=preset,
            nozzle_diameter_mm=nozzle_diameter_mm,
            min_clearance_mm=min_clearance_mm,
            plate_thickness_mm=plate_thickness_mm,
        )

        upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
        results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
        upload_folder.mkdir(parents=True, exist_ok=True)
        results_folder.mkdir(parents=True, exist_ok=True)
        uid = uuid.uuid4().hex[:8]
        out_name = f"calibration_{summary['preset']}_{uid}.stl"
        mesh.export(str(results_folder / out_name), file_type="stl")
        mesh.export(str(upload_folder / out_name), file_type="stl")

        return (
            jsonify(
                {
                    "success": True,
                    "file_id": out_name,
                    "stl_url": f"/results/{out_name}",
                    "viewer_url": f"/viewer?file={out_name}",
                    "calibration": summary,
                }
            ),
            200,
        )
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        logger.exception("Calibration benchmark generation failed")
        return jsonify({"success": False, "error": f"Calibration benchmark failed: {exc}"}), 500



