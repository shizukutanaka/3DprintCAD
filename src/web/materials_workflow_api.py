"""Blueprint for 3D Material Library, Print Cost Estimation, and 3D Workflow Pipeline."""

from __future__ import annotations

import io
import logging
import math
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

import psutil
import trimesh
from flask import Blueprint, current_app, jsonify, request
from werkzeug.utils import secure_filename

from ..adapters import load_mesh
from ..core.analysis.mesh_validator import validate_mesh
from ..core.analysis.validate_repair_pipeline import validate_and_repair_mesh
from ..core.materials import (
    CompatibilityInfo,
    MaterialCategory,
    MaterialDatabase,
    MaterialPreset,
    MaterialPresetManager,
    MaterialProperties,
    MaterialType,
    PrinterType,
    PrintSettings,
)
from ..core.slicing.gcode_generator import GcodeGenerator, GcodeSettings
from ..core.slicing.slicing_engine import InfillPattern, SlicingEngine, SliceSettings

logger = logging.getLogger(__name__)

materials_workflow_bp = Blueprint("materials_workflow", __name__)

_WORKFLOW_RUNS: List[Dict[str, Any]] = []


def _get_seeded_material_db() -> MaterialDatabase:
    """Return a MaterialDatabase seeded with the 10 built-in 3D printing presets."""
    db_path = current_app.config.get("MATERIAL_DB_PATH")
    if db_path:
        db = MaterialDatabase(Path(db_path))
    else:
        results_dir = Path(
            current_app.config.get(
                "RESULTS_FOLDER",
                current_app.config.get("UPLOAD_FOLDER", "./uploads"),
            )
        )
        results_dir.mkdir(parents=True, exist_ok=True)
        db = MaterialDatabase(results_dir / "materials.db")

    if db.get_material_count() == 0:
        MaterialPresetManager(db).initialize_default_materials()
    return db


def _estimate_material_cost(
    volume_cm3: float,
    density_g_cm3: float,
    cost_per_kg: float,
    infill_percent: float = 20.0,
) -> Dict[str, float]:
    """Compute realistic FDM part weight, 1.75 mm filament length, and cost."""
    infill_clamped = max(0.0, min(100.0, float(infill_percent)))
    # Shell + top/bottom occupies ~35% effective volume; interior scales with infill
    effective_fill = min(1.0, 0.35 + 0.65 * (infill_clamped / 100.0))
    material_vol_cm3 = max(0.0, float(volume_cm3)) * effective_fill
    weight_g = material_vol_cm3 * max(0.5, float(density_g_cm3))
    # 1.75 mm filament cross-section = pi * (0.0875 cm)^2 = 0.0240528 cm^2
    filament_area_cm2 = math.pi * (0.0875 ** 2)
    filament_length_m = (material_vol_cm3 / filament_area_cm2) / 100.0 if material_vol_cm3 > 0 else 0.0
    cost_usd = (weight_g / 1000.0) * max(0.0, float(cost_per_kg))
    return {
        "effective_volume_cm3": round(material_vol_cm3, 3),
        "weight_grams": round(weight_g, 2),
        "filament_length_m": round(filament_length_m, 2),
        "estimated_cost_usd": round(cost_usd, 3),
    }


@materials_workflow_bp.route("/materials", methods=["GET"])
def list_materials_api():
    """List, search, and filter 3D printing materials from MaterialDatabase."""
    try:
        db = _get_seeded_material_db()
        query = (request.args.get("q") or "").strip().lower()
        category = (request.args.get("category") or "").strip().lower()
        mat_type = (request.args.get("type") or "").strip().lower()

        all_mats = db.list_all_materials()
        items: List[Dict[str, Any]] = []
        for mat in all_mats:
            d = mat.to_dict()
            if category and category != "all" and d.get("category", "").lower() != category:
                continue
            if mat_type and mat_type != "all" and d.get("material_type", "").lower() != mat_type:
                continue
            if query:
                haystack = " ".join(
                    str(d.get(k) or "")
                    for k in ("id", "name", "manufacturer", "description", "material_type", "category")
                ).lower()
                if query not in haystack:
                    continue
            items.append(d)

        items.sort(key=lambda x: (x.get("category", ""), x.get("name", "")))
        return jsonify({"success": True, "count": len(items), "materials": items}), 200
    except Exception as exc:
        logger.exception("Error listing materials")
        return jsonify({"success": False, "error": str(exc)}), 500


@materials_workflow_bp.route("/materials", methods=["POST"])
def create_material_api():
    """Add a custom 3D printing material preset to MaterialDatabase."""
    try:
        data = request.get_json(silent=True) or {}
        name = str(data.get("name") or "").strip()
        if not name:
            return jsonify({"success": False, "error": "Material name is required"}), 400

        mat_id = (
            str(data.get("id") or "").strip()
            or f"custom_{uuid.uuid4().hex[:8]}"
        )
        manufacturer = str(data.get("manufacturer") or "Custom").strip()
        description = str(data.get("description") or "Custom user material preset").strip()
        cost_per_kg = max(0.0, float(data.get("cost_per_kg", 25.0)))
        density = max(0.5, min(20.0, float(data.get("density_g_cm3", 1.24))))
        nozzle_temp = max(150, min(450, int(data.get("nozzle_temperature", 210))))
        bed_temp = max(0, min(150, int(data.get("bed_temperature", 60))))
        print_speed = max(10, min(300, int(data.get("print_speed", 55))))
        tensile = max(1.0, float(data.get("tensile_strength_mpa", 50.0)))

        raw_type = str(data.get("material_type") or "thermoplastic").strip().lower()
        try:
            material_type = MaterialType(raw_type)
        except ValueError:
            material_type = MaterialType.THERMOPLASTIC

        raw_cat = str(data.get("category") or "standard").strip().lower()
        try:
            category = MaterialCategory(raw_cat)
        except ValueError:
            category = MaterialCategory.STANDARD

        preset = MaterialPreset(
            id=mat_id,
            name=name,
            manufacturer=manufacturer,
            material_type=material_type,
            category=category,
            description=description,
            cost_per_kg=cost_per_kg,
            density_g_cm3=density,
            properties=MaterialProperties(
                density_g_cm3=density,
                print_temperature_min=max(150, nozzle_temp - 15),
                print_temperature_max=min(450, nozzle_temp + 15),
                bed_temperature=float(bed_temp),
                tensile_strength_mpa=tensile,
            ),
            print_settings=PrintSettings(
                nozzle_temperature=nozzle_temp,
                bed_temperature=bed_temp,
                print_speed=print_speed,
                first_layer_speed=max(10, print_speed // 2),
                layer_height_recommended=0.2,
            ),
            compatibility=CompatibilityInfo(
                compatible_printers={PrinterType.FDM},
                compatible_nozzle_materials={"brass", "steel", "hardened_steel"},
                minimum_nozzle_diameter=0.4,
                maximum_nozzle_diameter=0.8,
            ),
            last_updated=datetime.now().isoformat(),
        )
        db = _get_seeded_material_db()
        db.add_material(preset)
        return jsonify({"success": True, "material": preset.to_dict()}), 201
    except Exception as exc:
        logger.exception("Error creating material")
        return jsonify({"success": False, "error": str(exc)}), 500


@materials_workflow_bp.route("/materials/estimate-cost", methods=["POST"])
def estimate_material_cost_api():
    """Estimate part weight, filament length, and cost for a material + STL or volume."""
    try:
        db = _get_seeded_material_db()
        if request.content_type and "multipart/form-data" in request.content_type:
            material_id = str(request.form.get("material_id") or "pla_standard")
            infill = float(request.form.get("infill_percent", 20.0))
            volume_cm3 = float(request.form.get("volume_cm3", 0.0))
            stl_file = request.files.get("file")
            if stl_file and stl_file.filename:
                upload_dir = Path(current_app.config["UPLOAD_FOLDER"])
                upload_dir.mkdir(parents=True, exist_ok=True)
                tmp_path = upload_dir / f"est_{uuid.uuid4().hex[:8]}_{secure_filename(stl_file.filename)}"
                stl_file.save(str(tmp_path))
                try:
                    mesh = load_mesh(tmp_path)
                    volume_cm3 = abs(float(mesh.volume)) / 1000.0
                finally:
                    if tmp_path.exists():
                        tmp_path.unlink()
        else:
            data = request.get_json(silent=True) or {}
            material_id = str(data.get("material_id") or "pla_standard")
            infill = float(data.get("infill_percent", 20.0))
            volume_cm3 = float(data.get("volume_cm3", 10.0))

        material = db.get_material(material_id)
        if material is None:
            return jsonify({"success": False, "error": f"Material '{material_id}' not found"}), 404

        density = material.properties.density_g_cm3 or material.density_g_cm3 or 1.24
        cost_per_kg = material.cost_per_kg if material.cost_per_kg is not None else 25.0
        est = _estimate_material_cost(volume_cm3, density, cost_per_kg, infill)
        return jsonify(
            {
                "success": True,
                "material_id": material.id,
                "material_name": material.name,
                "input_volume_cm3": round(volume_cm3, 3),
                "infill_percent": infill,
                "density_g_cm3": density,
                "cost_per_kg_usd": cost_per_kg,
                **est,
            }
        ), 200
    except Exception as exc:
        logger.exception("Error estimating material cost")
        return jsonify({"success": False, "error": str(exc)}), 500


@materials_workflow_bp.route("/workflows", methods=["GET"])
def list_workflows_api():
    """Return workflow runs, summary statistics, and live system resource usage."""
    completed = [w for w in _WORKFLOW_RUNS if w["status"] == "completed"]
    failed = [w for w in _WORKFLOW_RUNS if w["status"] == "failed"]
    active = [w for w in _WORKFLOW_RUNS if w["status"] == "running"]
    total_finished = len(completed) + len(failed)
    avg_duration = (
        round(sum(w["duration_s"] for w in completed) / len(completed), 2)
        if completed
        else 0.0
    )
    success_rate = (
        round(len(completed) / total_finished * 100.0, 1)
        if total_finished > 0
        else 100.0
    )

    try:
        cpu_pct = round(psutil.cpu_percent(interval=None), 1)
        mem_pct = round(psutil.virtual_memory().percent, 1)
    except Exception:
        cpu_pct = 0.0
        mem_pct = 0.0

    return jsonify(
        {
            "success": True,
            "stats": {
                "active_workflows": len(active),
                "completed_today": len(completed),
                "avg_duration_s": avg_duration,
                "success_rate_pct": success_rate,
            },
            "system": {
                "cpu_percent": cpu_pct,
                "memory_percent": mem_pct,
            },
            "workflows": list(reversed(_WORKFLOW_RUNS[-25:])),
        }
    ), 200


@materials_workflow_bp.route("/workflows/run", methods=["POST"])
def run_workflow_api():
    """Run an end-to-end 3D CAD preparation pipeline (Inspect -> Validate -> Repair -> Slice & Cost)."""
    if "file" not in request.files:
        return jsonify({"success": False, "error": "STL file is required"}), 400

    stl_file = request.files["file"]
    if not stl_file or not stl_file.filename:
        return jsonify({"success": False, "error": "No STL filename provided"}), 400

    started = time.time()
    workflow_id = f"wf-{uuid.uuid4().hex[:8]}"
    upload_id = str(uuid.uuid4())
    safe_name = secure_filename(stl_file.filename) or "model.stl"

    upload_dir = Path(current_app.config["UPLOAD_FOLDER"])
    results_dir = Path(current_app.config.get("RESULTS_FOLDER", upload_dir))
    upload_dir.mkdir(parents=True, exist_ok=True)
    results_dir.mkdir(parents=True, exist_ok=True)

    saved_path = upload_dir / f"{upload_id}_{safe_name}"
    stl_file.save(str(saved_path))

    material_id = str(request.form.get("material_id") or "pla_standard")
    layer_height = max(0.05, min(1.0, float(request.form.get("layer_height", 0.2))))
    infill_density = max(0.0, min(100.0, float(request.form.get("infill_density", 20.0))))
    auto_repair = str(request.form.get("auto_repair", "true")).lower() != "false"
    auto_slice = str(request.form.get("auto_slice", "true")).lower() != "false"

    stages: List[Dict[str, Any]] = []
    repaired_url = None
    gcode_url = None
    repair_diff = None
    repair_pipeline = None

    try:
        # Stage 1: Load & inspect
        mesh = load_mesh(saved_path)
        volume_cm3 = abs(float(mesh.volume)) / 1000.0 if mesh.is_watertight else 0.0
        bounds_mm = [round(float(x), 2) for x in mesh.extents] if mesh.bounds is not None else [0, 0, 0]
        stages.append(
            {
                "name": "Inspect Geometry",
                "status": "completed",
                "summary": f"{len(mesh.faces)} faces, {len(mesh.vertices)} verts, {bounds_mm[0]}×{bounds_mm[1]}×{bounds_mm[2]} mm",
            }
        )

        # Stage 2: Validate
        val_res = validate_mesh(mesh)
        issue_count = len(val_res.issues)
        stages.append(
            {
                "name": "Mesh Validation",
                "status": "completed",
                "summary": f"{'Watertight' if mesh.is_watertight else 'Non-watertight'} · {issue_count} issues found",
            }
        )

        # Stage 3: Auto-repair if requested and needed
        working_mesh = mesh
        if auto_repair and (not mesh.is_watertight or issue_count > 0):
            pipeline_result = validate_and_repair_mesh(mesh)
            repaired_mesh = pipeline_result.repaired_mesh
            repair_summary = pipeline_result.repair_summary
            repair_diff = pipeline_result.geometry_diff.as_dict()
            repair_pipeline = {
                "sequence": ["validate", "repair", "revalidate"],
                "repair_plan": [operation.value for operation in pipeline_result.repair_plan],
                "unrepairable_issue_codes": list(pipeline_result.unrepairable_issue_codes),
                "issue_operation_mapping": {
                    code: [operation.value for operation in operations]
                    for code, operations in pipeline_result.issue_operation_mapping.items()
                },
            }
            working_mesh = repaired_mesh
            rep_name = f"{upload_id}_repaired.stl"
            working_mesh.export(str(results_dir / rep_name))
            repaired_url = f"/results/{rep_name}"
            if working_mesh.is_watertight:
                volume_cm3 = abs(float(working_mesh.volume)) / 1000.0
            stages.append(
                {
                    "name": "Auto-Repair",
                    "status": "completed",
                    "summary": f"Repaired ({len(repair_summary.issues_fixed)} fixed, watertight={working_mesh.is_watertight})",
                }
            )
        else:
            stages.append(
                {
                    "name": "Auto-Repair",
                    "status": "skipped",
                    "summary": "Mesh already clean — no repair required",
                }
            )

        # Stage 4: Slice, G-code & Material Cost
        db = _get_seeded_material_db()
        material = db.get_material(material_id)
        mat_name = material.name if material else "PLA Standard"
        density = (material.properties.density_g_cm3 if material else None) or 1.24
        cost_per_kg = (material.cost_per_kg if material and material.cost_per_kg is not None else 25.0)
        cost_est = _estimate_material_cost(volume_cm3, density, cost_per_kg, infill_density)

        slice_summary_data: Dict[str, Any] = {}
        if auto_slice:
            s_settings = SliceSettings(
                layer_height=layer_height,
                infill_density=infill_density,
                infill_pattern=InfillPattern.GYROID,
                print_speed=float(
                    (material.print_settings.print_speed if material and material.print_settings.print_speed else 50)
                ),
            )
            s_res = SlicingEngine(s_settings).slice_mesh(working_mesh)
            g_settings = GcodeSettings(print_speed=s_settings.print_speed)
            g_res = GcodeGenerator(g_settings).generate_gcode(s_res.layers)
            gcode_name = f"{upload_id}_workflow.gcode"
            (results_dir / gcode_name).write_text(g_res.gcode_content, encoding="utf-8")
            gcode_url = f"/results/{gcode_name}"
            slice_summary_data = {
                "total_layers": int(s_res.total_layers),
                "print_time_min": round(float(s_res.total_print_time_seconds) / 60.0, 1),
                "gcode_lines": len(g_res.gcode_content.splitlines()),
            }
            stages.append(
                {
                    "name": "Slice & Cost Estimate",
                    "status": "completed",
                    "summary": f"{s_res.total_layers} layers · {slice_summary_data['print_time_min']} min · {cost_est['weight_grams']} g (${cost_est['estimated_cost_usd']})",
                }
            )

        duration_s = round(time.time() - started, 2)
        run_record = {
            "id": workflow_id,
            "filename": safe_name,
            "file_id": upload_id,
            "material_id": material_id,
            "material_name": mat_name,
            "status": "completed",
            "created_at": datetime.now().strftime("%H:%M:%S"),
            "duration_s": duration_s,
            "stages": stages,
            "cost_estimate": cost_est,
            "slice": slice_summary_data,
            "viewer_url": f"/viewer?file={upload_id}",
            "slicer_url": f"/slicer?file={upload_id}",
            "repaired_stl_url": repaired_url,
            "repair_diff": repair_diff,
            "repair_pipeline": repair_pipeline,
            "gcode_url": gcode_url,
        }
        _WORKFLOW_RUNS.append(run_record)
        return jsonify({"success": True, "workflow": run_record}), 200

    except Exception as exc:
        logger.exception("Workflow pipeline failed")
        duration_s = round(time.time() - started, 2)
        fail_record = {
            "id": workflow_id,
            "filename": safe_name,
            "file_id": upload_id,
            "material_id": material_id,
            "material_name": material_id,
            "status": "failed",
            "created_at": datetime.now().strftime("%H:%M:%S"),
            "duration_s": duration_s,
            "stages": stages + [{"name": "Error", "status": "failed", "summary": str(exc)}],
            "error": str(exc),
        }
        _WORKFLOW_RUNS.append(fail_record)
        return jsonify({"success": False, "error": str(exc), "workflow": fail_record}), 500


def _resolve_upload_for_postprocess(file_id: str) -> Optional[Path]:
    upload_dir = Path(current_app.config["UPLOAD_FOLDER"])
    results_dir = Path(current_app.config.get("RESULTS_FOLDER", upload_dir))
    for base in (upload_dir, results_dir):
        if not base.exists():
            continue
        direct = base / file_id
        if direct.is_file():
            return direct
        matches = list(base.glob(f"{file_id}_*"))
        if matches:
            return matches[0]
    return None


@materials_workflow_bp.route("/mesh/smooth/<file_id>", methods=["POST"])
def smooth_mesh_endpoint(file_id: str):
    """Apply volume-preserving Taubin smoothing to an uploaded 3D mesh."""
    from ..core.analysis.mesh_postprocess import smooth_mesh_taubin

    mesh_path = _resolve_upload_for_postprocess(file_id)
    if not mesh_path:
        return jsonify({"success": False, "error": "File not found"}), 404

    payload = request.get_json(silent=True) or {}
    iterations = max(1, min(50, int(payload.get("iterations", 8))))
    lamb = max(0.05, min(0.95, float(payload.get("lamb", 0.5))))
    nu = max(0.05, min(0.99, float(payload.get("nu", 0.53))))

    try:
        mesh = load_mesh(mesh_path)
        smoothed, res = smooth_mesh_taubin(mesh, iterations=iterations, lamb=lamb, nu=nu)

        out_id = str(uuid.uuid4())
        out_name = f"{out_id}_smoothed.stl"
        results_dir = Path(current_app.config["RESULTS_FOLDER"])
        upload_dir = Path(current_app.config["UPLOAD_FOLDER"])
        results_dir.mkdir(parents=True, exist_ok=True)
        upload_dir.mkdir(parents=True, exist_ok=True)

        smoothed.export(str(results_dir / out_name))
        smoothed.export(str(upload_dir / out_name))

        return jsonify(
            {
                "success": True,
                "file_id": out_id,
                "stl_url": f"/results/{out_name}",
                "viewer_url": f"/viewer?file={out_id}",
                "smoothing": res.to_dict(),
            }
        ), 200
    except Exception as exc:
        logger.exception("Mesh smoothing failed")
        return jsonify({"success": False, "error": str(exc)}), 500


@materials_workflow_bp.route("/mesh/convert/<file_id>", methods=["POST"])
def convert_mesh_endpoint(file_id: str):
    """Convert an uploaded 3D mesh to STL, OBJ, PLY, GLB, 3MF, or OFF."""
    from ..core.analysis.mesh_postprocess import export_mesh_format, SUPPORTED_EXPORT_FORMATS

    mesh_path = _resolve_upload_for_postprocess(file_id)
    if not mesh_path:
        return jsonify({"success": False, "error": "File not found"}), 404

    payload = request.get_json(silent=True) or {}
    fmt = str(payload.get("format", "3mf")).strip().lower().lstrip(".")
    if fmt not in SUPPORTED_EXPORT_FORMATS:
        return jsonify(
            {
                "success": False,
                "error": f"Unsupported format '{fmt}'. Supported: {', '.join(SUPPORTED_EXPORT_FORMATS)}",
            }
        ), 400

    try:
        mesh = load_mesh(mesh_path)
        data, mime_type = export_mesh_format(mesh, fmt, model_name=mesh_path.stem)

        out_id = str(uuid.uuid4())
        out_name = f"{out_id}_export.{fmt}"
        results_dir = Path(current_app.config["RESULTS_FOLDER"])
        results_dir.mkdir(parents=True, exist_ok=True)
        (results_dir / out_name).write_bytes(data)

        return jsonify(
            {
                "success": True,
                "format": fmt,
                "mime_type": mime_type,
                "filename": out_name,
                "size_bytes": len(data),
                "watertight": bool(mesh.is_watertight),
                "download_url": f"/results/{out_name}",
            }
        ), 200
    except Exception as exc:
        logger.exception("Mesh format conversion failed")
        return jsonify({"success": False, "error": str(exc)}), 500


@materials_workflow_bp.route("/simulation/analyze-field", methods=["POST"])
def simulation_analyze_field_endpoint():
    """Run SI-unit TET4 FEA for a selected load mode and return the 3D nodal stress/displacement field."""
    from ..core.simulation_based_design import compute_volumetric_fea_field

    try:
        mesh = None
        if "file" in request.files and request.files["file"] and request.files["file"].filename:
            f = request.files["file"]
            material = (request.form.get("material") or "petg").strip().lower()
            load_magnitude = float(request.form.get("load_magnitude") or 1000.0)
            load_mode = (request.form.get("load_mode") or "compression").strip().lower()
            raw = f.read()
            suffix = Path(f.filename).suffix.lstrip(".").lower() or "stl"
            mesh = trimesh.load(io.BytesIO(raw), file_type=suffix)
            if isinstance(mesh, trimesh.Scene):
                mesh = mesh.dump(concatenate=True)
        else:
            payload = request.get_json(silent=True) or {}
            file_id = str(payload.get("file_id") or "").strip()
            material = str(payload.get("material") or "petg").strip().lower()
            load_magnitude = float(payload.get("load_magnitude") or 1000.0)
            load_mode = str(payload.get("load_mode") or "compression").strip().lower()
            if not file_id:
                return jsonify({"success": False, "error": "file or file_id is required"}), 400
            mesh_path = _resolve_upload_for_postprocess(file_id)
            if not mesh_path:
                return jsonify({"success": False, "error": "File not found"}), 404
            mesh = load_mesh(mesh_path)

        field_data = compute_volumetric_fea_field(
            mesh,
            material_name=material,
            load_magnitude=load_magnitude,
            load_mode=load_mode,
        )
        return jsonify({"success": True, "field": field_data}), 200
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        logger.exception("Volumetric FEA field analysis failed")
        return jsonify({"success": False, "error": f"Volumetric FEA failed: {exc}"}), 500


@materials_workflow_bp.route("/simulation/tpms-lattice", methods=["POST"])
def simulation_tpms_lattice_endpoint():
    """Generate a guaranteed-watertight 3D TPMS lattice (Gyroid/Schwarz-P/Diamond) clipped to an STL."""
    from ..core.analysis.tpms_lattice_generator import generate_tpms_lattice

    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
    results_folder.mkdir(parents=True, exist_ok=True)

    try:
        mesh = None
        if "file" in request.files and request.files["file"] and request.files["file"].filename:
            f = request.files["file"]
            lattice_type = (request.form.get("lattice_type") or "gyroid").strip().lower()
            cell_size_mm = float(request.form.get("cell_size_mm") or 8.0)
            relative_density = float(request.form.get("relative_density") or 0.35)
            outer_skin_mm = float(request.form.get("outer_skin_mm") or 0.0)
            resolution = int(request.form.get("resolution") or 42)
            raw = f.read()
            suffix = Path(f.filename).suffix.lstrip(".").lower() or "stl"
            mesh = trimesh.load(io.BytesIO(raw), file_type=suffix)
            if isinstance(mesh, trimesh.Scene):
                mesh = mesh.dump(concatenate=True)
        else:
            payload = request.get_json(silent=True) or {}
            file_id = str(payload.get("file_id") or "").strip()
            lattice_type = str(payload.get("lattice_type") or "gyroid").strip().lower()
            cell_size_mm = float(payload.get("cell_size_mm") or 8.0)
            relative_density = float(payload.get("relative_density") or 0.35)
            outer_skin_mm = float(payload.get("outer_skin_mm") or 0.0)
            resolution = int(payload.get("resolution") or 42)
            if not file_id:
                return jsonify({"success": False, "error": "file or file_id is required"}), 400
            mesh_path = _resolve_upload_for_postprocess(file_id)
            if not mesh_path:
                return jsonify({"success": False, "error": "File not found"}), 404
            mesh = load_mesh(mesh_path)

        out_mesh, summary = generate_tpms_lattice(
            mesh,
            lattice_type=lattice_type,
            cell_size_mm=cell_size_mm,
            relative_density=relative_density,
            outer_skin_mm=outer_skin_mm,
            resolution=resolution,
        )

        new_file_id = str(uuid.uuid4())
        out_name = f"{new_file_id}_tpms_{summary['lattice_type']}.stl"
        out_mesh.export(str(results_folder / out_name))
        out_mesh.export(str(upload_folder / out_name))

        return (
            jsonify(
                {
                    "success": True,
                    "file_id": new_file_id,
                    "download_url": f"/results/{out_name}",
                    "viewer_url": f"/viewer?file={new_file_id}",
                    "slicer_url": f"/slicer?file={new_file_id}",
                    "lattice": summary,
                }
            ),
            200,
        )
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        logger.exception("TPMS lattice generation failed")
        return jsonify({"success": False, "error": f"TPMS lattice failed: {exc}"}), 500


@materials_workflow_bp.route("/simulation/anisotropic-orient", methods=["POST"])
def simulation_anisotropic_orient_endpoint():
    """Optimize 3D build-plate orientation for orthotropic FDM layer strength and printability."""
    from ..core.analysis.anisotropic_strength_optimizer import optimize_anisotropic_orientation

    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
    results_folder.mkdir(parents=True, exist_ok=True)

    try:
        mesh = None
        if "file" in request.files and request.files["file"] and request.files["file"].filename:
            f = request.files["file"]
            load_axis = (request.form.get("load_axis") or "x").strip().lower()
            load_mode = (request.form.get("load_mode") or "tension").strip().lower()
            load_force_n = float(request.form.get("load_force_n") or 250.0)
            material = (request.form.get("material") or "pla").strip().lower()
            raw = f.read()
            suffix = Path(f.filename).suffix.lstrip(".").lower() or "stl"
            mesh = trimesh.load(io.BytesIO(raw), file_type=suffix)
            if isinstance(mesh, trimesh.Scene):
                mesh = mesh.dump(concatenate=True)
        else:
            payload = request.get_json(silent=True) or {}
            file_id = str(payload.get("file_id") or "").strip()
            load_axis = str(payload.get("load_axis") or "x").strip().lower()
            load_mode = str(payload.get("load_mode") or "tension").strip().lower()
            load_force_n = float(payload.get("load_force_n") or 250.0)
            material = str(payload.get("material") or "pla").strip().lower()
            if not file_id:
                return jsonify({"success": False, "error": "file or file_id is required"}), 400
            mesh_path = _resolve_upload_for_postprocess(file_id)
            if not mesh_path:
                return jsonify({"success": False, "error": "File not found"}), 404
            mesh = load_mesh(mesh_path)

        best_mesh, report = optimize_anisotropic_orientation(
            mesh,
            load_axis=load_axis,
            load_mode=load_mode,
            load_force_n=load_force_n,
            material=material,
        )

        new_file_id = str(uuid.uuid4())
        out_name = f"{new_file_id}_aniso_optimal_{report['best_orientation']['id']}.stl"
        best_mesh.export(str(results_folder / out_name))
        best_mesh.export(str(upload_folder / out_name))

        return (
            jsonify(
                {
                    "success": True,
                    "file_id": new_file_id,
                    "download_url": f"/results/{out_name}",
                    "viewer_url": f"/viewer?file={new_file_id}",
                    "slicer_url": f"/slicer?file={new_file_id}",
                    "anisotropic": report,
                }
            ),
            200,
        )
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        logger.exception("Anisotropic orientation optimization failed")
        return jsonify({"success": False, "error": f"Anisotropic optimization failed: {exc}"}), 500


@materials_workflow_bp.route("/simulation/mold-generator", methods=["POST"])
def simulation_mold_generator_endpoint():
    """Generate a watertight two-part silicone/resin casting mold (Half A + Half B) via SDF."""
    from ..core.analysis.mold_generator_sdf import generate_two_part_mold

    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
    results_folder.mkdir(parents=True, exist_ok=True)

    try:
        mesh = None
        if "file" in request.files and request.files["file"] and request.files["file"].filename:
            f = request.files["file"]
            parting_axis = (request.form.get("parting_axis") or "z").strip().lower()
            wall_thickness_mm = float(request.form.get("wall_thickness_mm") or 8.0)
            sprue_diameter_mm = float(request.form.get("sprue_diameter_mm") or 8.0)
            vent_diameter_mm = float(request.form.get("vent_diameter_mm") or 2.5)
            key_clearance_mm = float(request.form.get("key_clearance_mm") or 0.25)
            shrinkage_pct = float(request.form.get("shrinkage_pct") or 0.0)
            resolution = int(request.form.get("resolution") or 52)
            raw = f.read()
            suffix = Path(f.filename).suffix.lstrip(".").lower() or "stl"
            mesh = trimesh.load(io.BytesIO(raw), file_type=suffix)
            if isinstance(mesh, trimesh.Scene):
                mesh = mesh.dump(concatenate=True)
        else:
            payload = request.get_json(silent=True) or {}
            file_id = str(payload.get("file_id") or "").strip()
            parting_axis = str(payload.get("parting_axis") or "z").strip().lower()
            wall_thickness_mm = float(payload.get("wall_thickness_mm") or 8.0)
            sprue_diameter_mm = float(payload.get("sprue_diameter_mm") or 8.0)
            vent_diameter_mm = float(payload.get("vent_diameter_mm") or 2.5)
            key_clearance_mm = float(payload.get("key_clearance_mm") or 0.25)
            shrinkage_pct = float(payload.get("shrinkage_pct") or 0.0)
            resolution = int(payload.get("resolution") or 52)
            if not file_id:
                return jsonify({"success": False, "error": "file or file_id is required"}), 400
            mesh_path = _resolve_upload_for_postprocess(file_id)
            if not mesh_path:
                return jsonify({"success": False, "error": "File not found"}), 404
            mesh = load_mesh(mesh_path)

        half_a, half_b, summary = generate_two_part_mold(
            mesh,
            parting_axis=parting_axis,
            wall_thickness_mm=wall_thickness_mm,
            sprue_diameter_mm=sprue_diameter_mm,
            vent_diameter_mm=vent_diameter_mm,
            key_clearance_mm=key_clearance_mm,
            shrinkage_pct=shrinkage_pct,
            resolution=resolution,
        )

        id_a = str(uuid.uuid4())
        id_b = str(uuid.uuid4())
        name_a = f"{id_a}_mold_half_a.stl"
        name_b = f"{id_b}_mold_half_b.stl"
        half_a.export(str(results_folder / name_a))
        half_a.export(str(upload_folder / name_a))
        half_b.export(str(results_folder / name_b))
        half_b.export(str(upload_folder / name_b))

        return (
            jsonify(
                {
                    "success": True,
                    "half_a_file_id": id_a,
                    "half_b_file_id": id_b,
                    "half_a_url": f"/results/{name_a}",
                    "half_b_url": f"/results/{name_b}",
                    "half_a_slicer_url": f"/slicer?file={id_a}",
                    "half_b_slicer_url": f"/slicer?file={id_b}",
                    "mold": summary,
                }
            ),
            200,
        )
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        logger.exception("Two-part mold generation failed")
        return jsonify({"success": False, "error": f"Mold generation failed: {exc}"}), 500


@materials_workflow_bp.route("/simulation/enclosure-generator", methods=["POST"])
def simulation_enclosure_generator_endpoint():
    """Generate a watertight two-piece form-fitting protective enclosure (Base + Interlocking Lid)."""
    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
    upload_folder.mkdir(parents=True, exist_ok=True)
    results_folder.mkdir(parents=True, exist_ok=True)

    mesh_path = None
    tmp_path = None
    try:
        if "file" in request.files and request.files["file"].filename:
            f = request.files["file"]
            tmp_path = upload_folder / f"{uuid.uuid4()}_{f.filename}"
            f.save(str(tmp_path))
            mesh_path = tmp_path
            params = request.form
        else:
            data = request.get_json(silent=True) or {}
            file_id = data.get("file_id")
            if not file_id:
                return jsonify({"success": False, "error": "Upload an STL file or provide file_id"}), 400
            mesh_path = _find_uploaded_file(file_id)
            if not mesh_path:
                return jsonify({"success": False, "error": "File not found"}), 404
            params = data

        style = str(params.get("style", "rounded_box"))
        wall_thickness_mm = float(params.get("wall_thickness_mm", 3.0))
        cavity_clearance_mm = float(params.get("cavity_clearance_mm", 0.50))
        lip_height_mm = float(params.get("lip_height_mm", 2.5))
        lip_clearance_mm = float(params.get("lip_clearance_mm", 0.25))
        corner_radius_mm = float(params.get("corner_radius_mm", 3.0))
        resolution = int(params.get("resolution", 52))

        from ..core.analysis.enclosure_generator_sdf import generate_protective_enclosure

        mesh = load_mesh(mesh_path)
        base_mesh, lid_mesh, summary = generate_protective_enclosure(
            mesh,
            style=style,
            wall_thickness_mm=wall_thickness_mm,
            cavity_clearance_mm=cavity_clearance_mm,
            lip_height_mm=lip_height_mm,
            lip_clearance_mm=lip_clearance_mm,
            corner_radius_mm=corner_radius_mm,
            resolution=resolution,
        )

        id_base = str(uuid.uuid4())
        id_lid = str(uuid.uuid4())
        name_base = f"{id_base}_enclosure_base.stl"
        name_lid = f"{id_lid}_enclosure_lid.stl"
        base_mesh.export(str(results_folder / name_base))
        base_mesh.export(str(upload_folder / name_base))
        lid_mesh.export(str(results_folder / name_lid))
        lid_mesh.export(str(upload_folder / name_lid))

        return (
            jsonify(
                {
                    "success": True,
                    "base_file_id": id_base,
                    "lid_file_id": id_lid,
                    "base_url": f"/results/{name_base}",
                    "lid_url": f"/results/{name_lid}",
                    "base_slicer_url": f"/slicer?file={id_base}",
                    "lid_slicer_url": f"/slicer?file={id_lid}",
                    "enclosure": summary,
                }
            ),
            200,
        )
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as exc:
        logger.exception("Protective enclosure generation failed")
        return jsonify({"success": False, "error": f"Enclosure generation failed: {exc}"}), 500



