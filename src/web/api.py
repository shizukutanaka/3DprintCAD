"""REST API endpoints for 3D print validation and processing."""
import logging
import re
import time
import uuid
from pathlib import Path

import numpy as np
from flask import Blueprint, current_app, g, jsonify, request, url_for
from werkzeug.utils import secure_filename

logger = logging.getLogger(__name__)

from ..adapters import load_mesh
from ..core.analysis import mesh_validator
from ..core.analysis.validate_repair_pipeline import validate_and_repair_mesh
from ..core.analysis.topology_optimization import (
    TopologyOptimizationSettings,
    create_simple_load_case,
    optimize_topology,
)
from ..core.automation import FileTypeDetector, auto_repair_file, auto_validate_file
from ..core.input_validator import MESH_VALIDATION_RULES, SLICE_SETTINGS_RULES, input_validator
from ..core.rate_limiter import rate_limit
from ..core.recommendation import RecommendationEngine
from ..core.security import sanitize_filename, save_uploaded_file, validate_mesh_file
from ..core.simulation_based_design import (
    BoundaryCondition,
    LoadCondition,
    analyze_structure,
    get_design_recommendations,
)
from ..core.slicing import SliceSettings, SlicingEngine
from ..core.slicing.gcode_generator import GcodeGenerator, GcodeSettings
from ..core.slicing.slicing_engine import InfillPattern

api_bp = Blueprint("api", __name__)

ALLOWED_EXTENSIONS = {".stl", ".obj", ".ply", ".3mf", ".amf"}
FILE_ID_PATTERN = re.compile(r"^[a-f0-9\-]{8,}$", re.IGNORECASE)


def allowed_file(filename):
    return Path(filename).suffix.lower() in ALLOWED_EXTENSIONS


def _mesh_size_limit_mb() -> int:
    try:
        return int(current_app.config.get("MAX_MESH_SIZE_MB", 100))
    except (TypeError, ValueError):
        return 100


def _max_batch_files() -> int:
    """Return configured maximum batch files with safe fallback."""
    try:
        limit = int(current_app.config.get("MAX_BATCH_FILES", 20))
    except (TypeError, ValueError):
        return 20

    return max(1, limit)


def _ensure_request_time_budget() -> None:
    """Abort if the request has exceeded its allotted time budget."""
    checker = getattr(current_app, "check_request_timeout", None)
    if callable(checker):
        checker()


def _resolve_uploaded_file(file_id: str) -> Path:
    if not FILE_ID_PATTERN.match(file_id):
        raise ValueError("Invalid file identifier")

    upload_dir = Path(current_app.config["UPLOAD_FOLDER"]).resolve()
    matches = list(upload_dir.glob(f"{file_id}_*"))
    if len(matches) != 1:
        raise FileNotFoundError("File not found")

    stored = matches[0]
    if stored.is_symlink():
        raise ValueError("Symbolic links are not permitted")
    resolved = stored.resolve(strict=True)
    if resolved.is_dir():
        raise FileNotFoundError("File not found")

    try:
        resolved.relative_to(upload_dir)
    except ValueError as exc:
        raise ValueError("Resolved path escapes upload directory") from exc

    return resolved


def _delete_if_exists(path: Path | None) -> None:
    if not path:
        return
    try:
        candidate = Path(path)
    except TypeError:
        return

    if not candidate.exists() or candidate.is_dir():
        return

    try:
        candidate.unlink()
    except OSError:
        return


@api_bp.route("/health", methods=["GET"])
def health():
    """Health check endpoint."""
    return jsonify({"status": "ok", "timestamp": time.time()})


@api_bp.route("/upload", methods=["POST"])
@rate_limit("/api/upload")
def upload_file():
    """Upload and validate a mesh file with auto-validation."""
    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400

    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "No file selected"}), 400

    # Check for auto-validate flag
    auto_validate = request.form.get("auto_validate", "true").lower() == "true"

    # Client-side validation
    file_validation = input_validator.validate_file_upload(
        filename=file.filename,
        content_type=file.mimetype,
        file_size=request.content_length or 0,
        allowed_extensions=list(ALLOWED_EXTENSIONS),
        max_size_mb=_mesh_size_limit_mb(),
    )

    if not file_validation["valid"]:
        return jsonify({"error": "Validation failed", "details": file_validation["errors"]}), 400

    _ensure_request_time_budget()

    if not allowed_file(file.filename):
        return (
            jsonify({"error": f'Invalid file type. Allowed: {", ".join(ALLOWED_EXTENSIONS)}'}),
            400,
        )

    allowed_mimetypes = current_app.config.get("ALLOWED_UPLOAD_MIMETYPES") or set()
    if allowed_mimetypes and file.mimetype not in allowed_mimetypes:
        return (
            jsonify(
                {
                    "error": "Unsupported MIME type",
                    "received": file.mimetype,
                    "allowed": sorted(list(allowed_mimetypes)),
                }
            ),
            400,
        )

    try:
        filename = secure_filename(file.filename)
        file_id = str(uuid.uuid4())
        stored_name = sanitize_filename(f"{file_id}_{filename}")
        upload_dir: Path = current_app.config["UPLOAD_FOLDER"]
        file_path = upload_dir / stored_name

        max_bytes = _mesh_size_limit_mb() * 1024 * 1024
        try:
            bytes_written = save_uploaded_file(file, file_path, max_bytes)
        except ValueError as exc:
            _delete_if_exists(file_path)
            return jsonify({"error": "Upload rejected", "messages": [str(exc)]}), 400
        except OSError as exc:
            _delete_if_exists(file_path)
            logger.exception(
                "File storage error", extra={"filename": filename, "error_type": type(exc).__name__}
            )
            return jsonify({"error": "Storage failure while saving file"}), 500

        _ensure_request_time_budget()

        validation = validate_mesh_file(
            file_path,
            max_size_mb=_mesh_size_limit_mb(),
        )

        if not validation.get("valid", False):
            _delete_if_exists(file_path)
            return (
                jsonify({"error": "Upload rejected", "messages": validation.get("errors", [])}),
                400,
            )

        # Auto-detect file format
        format_info = FileTypeDetector.detect_format(file_path)

        response_payload = {
            "file_id": file_id,
            "filename": filename,
            "size_bytes": bytes_written,
            "hash_sha256": validation.get("file_hash"),
            "download_url": url_for("uploaded_file", filename=stored_name, _external=False),
            "format": format_info,
        }

        # Auto-validation if requested
        if auto_validate:
            try:
                _ensure_request_time_budget()
                auto_validation = auto_validate_file(file_path)
                response_payload["validation"] = auto_validation.get("validation")
                response_payload["recommendations"] = auto_validation.get("recommendations")
                response_payload["auto_repairable"] = auto_validation.get("auto_repairable", False)
            except Exception as e:
                logger.warning(f"Auto-validation failed for {file_id}: {e}")
                response_payload["validation_error"] = str(e)

        return jsonify(response_payload)

    except Exception as e:
        _delete_if_exists(locals().get("file_path", Path()))
        logger.exception(
            "File upload error",
            extra={
                "filename": filename if "filename" in locals() else "unknown",
                "error_type": type(e).__name__,
            },
        )
        return jsonify({"error": str(e)}), 500


@api_bp.route("/validate/<file_id>", methods=["POST"])
@rate_limit("/api/validate")
def validate_mesh(file_id):
    """Validate an uploaded mesh."""
    try:
        # Get settings from request with size limit
        try:
            data = request.get_json(force=False, silent=False, cache=True)
            if data is None:
                data = {}
        except Exception:
            return jsonify({"error": "Invalid JSON payload"}), 400

        # Validate input data
        validation_result = input_validator.validate_data(data, MESH_VALIDATION_RULES)
        if not validation_result["valid"]:
            return jsonify({"error": "Invalid input", "details": validation_result["errors"]}), 400

        sanitized_data = validation_result["sanitized_data"]

        min_wall = sanitized_data.get("min_wall_thickness")
        min_feature = sanitized_data.get("min_feature_size")
        max_overhang = sanitized_data.get("max_overhang_angle")
        settings = mesh_validator.MeshValidationSettings(
            min_wall_thickness_mm=0.8 if min_wall is None else float(min_wall),
            min_feature_size_mm=0.4 if min_feature is None else float(min_feature),
            support_overhang_angle_deg=60.0 if max_overhang is None else float(max_overhang),
        )

        # Find file
        try:
            file_path = _resolve_uploaded_file(file_id)
        except FileNotFoundError:
            return jsonify({"error": "File not found"}), 404
        except ValueError:
            return jsonify({"error": "Invalid file identifier"}), 400

        validation = validate_mesh_file(
            file_path,
            max_size_mb=_mesh_size_limit_mb(),
        )
        if not validation.get("valid", False):
            return (
                jsonify(
                    {
                        "error": "Stored file no longer passes validation",
                        "messages": validation.get("errors", []),
                    }
                ),
                400,
            )

        # Load and validate
        mesh = load_mesh(file_path)
        validation_result = mesh_validator.validate_mesh(mesh, settings=settings)

        # Generate recommendations
        recommender = RecommendationEngine()
        recommendations = recommender.generate_recommendations(validation_result)

        validation_payload = validation_result.to_dict()
        validation_payload["mesh_stats"] = {
            "vertex_count": int(len(mesh.vertices)),
            "face_count": int(len(mesh.faces)),
            "is_watertight": bool(mesh.is_watertight),
            "volume_mm3": float(abs(mesh.volume)) if mesh.is_volume else 0.0,
        }

        return jsonify(
            {"validation": validation_payload, "recommendations": recommendations.to_dict()}
        )

    except Exception as e:
        logger.exception(
            "Mesh validation error",
            extra={"file_id": file_id, "error_type": type(e).__name__, "error_message": str(e)},
        )
        return jsonify({"error": str(e)}), 500


@api_bp.route("/repair/<file_id>", methods=["POST"])
@rate_limit("/api/repair")
def repair_mesh_api(file_id):
    """Repair mesh issues."""
    try:
        # Get settings from request with size limit
        try:
            data = request.get_json(force=False, silent=False, cache=True)
            if data is None:
                data = {}
        except Exception:
            return jsonify({"error": "Invalid JSON payload"}), 400

        aggressive = bool(data.get("aggressive", False))

        # Find file
        try:
            file_path = _resolve_uploaded_file(file_id)
        except FileNotFoundError:
            return jsonify({"error": "File not found"}), 404
        except ValueError:
            return jsonify({"error": "Invalid file identifier"}), 400

        # Load and repair
        mesh = load_mesh(file_path)
        pipeline_result = validate_and_repair_mesh(mesh, aggressive=aggressive)
        repaired_mesh = pipeline_result.repaired_mesh
        repair_summary = pipeline_result.repair_summary

        if repaired_mesh is not None:
            # Save repaired mesh
            repaired_id = str(uuid.uuid4())
            repaired_filename = sanitize_filename(f"{repaired_id}_repaired.stl")
            repaired_dir: Path = current_app.config["RESULTS_FOLDER"]
            repaired_path = repaired_dir / repaired_filename

            # Save using trimesh
            repaired_mesh.export(str(repaired_path))

            validate_mesh_file(
                repaired_path,
                max_size_mb=_mesh_size_limit_mb(),
            )

            # Re-validate repaired mesh
            validation_result = pipeline_result.final_validation
            validation_payload = validation_result.to_dict()
            validation_payload["mesh_stats"] = {
                "vertex_count": int(len(repaired_mesh.vertices)),
                "face_count": int(len(repaired_mesh.faces)),
            }

            response_payload = {
                "success": True,
                "repaired_id": repaired_id,
                "download_url": url_for("result_file", filename=repaired_filename, _external=False),
                "validation": validation_payload,
                "repair_diff": pipeline_result.geometry_diff.as_dict(),
                "repair_pipeline": {
                    "sequence": ["validate", "repair", "revalidate"],
                    "repair_plan": [operation.value for operation in pipeline_result.repair_plan],
                    "unrepairable_issue_codes": list(pipeline_result.unrepairable_issue_codes),
                    "issue_operation_mapping": {
                        code: [operation.value for operation in operations]
                        for code, operations in pipeline_result.issue_operation_mapping.items()
                    },
                    "initial_validation": pipeline_result.initial_validation.to_dict(),
                },
            }
            if repair_summary is not None:
                response_payload["repair_summary"] = {
                    "operations_performed": [
                        op.operation.value for op in repair_summary.operations_performed
                    ],
                    "issues_fixed": list(repair_summary.issues_fixed),
                    "remaining_issues": list(repair_summary.remaining_issues),
                    "repair_success": bool(repair_summary.repair_success),
                }

            return jsonify(response_payload)
        else:
            return jsonify({"success": False, "message": "Unable to repair mesh"})

    except Exception as e:
        logger.exception(
            "Mesh validation error",
            extra={"file_id": file_id, "error_type": type(e).__name__, "error_message": str(e)},
        )
        return jsonify({"error": str(e)}), 500


@api_bp.route("/slice/<file_id>", methods=["POST"])
@rate_limit("/api/slice")
def slice_mesh_api(file_id):
    """Generate slicing data for mesh."""
    try:
        # Get settings from request with size limit
        try:
            data = request.get_json(force=False, silent=False, cache=True)
            if data is None:
                data = {}
        except Exception:
            return jsonify({"error": "Invalid JSON payload"}), 400

        # Validate input data
        validation_result = input_validator.validate_data(data, SLICE_SETTINGS_RULES)
        if not validation_result["valid"]:
            return jsonify({"error": "Invalid input", "details": validation_result["errors"]}), 400

        sanitized_data = validation_result["sanitized_data"]

        layer_height = sanitized_data.get("layer_height")
        infill_density = sanitized_data.get("infill_density")
        print_speed = sanitized_data.get("print_speed")
        support_enabled = sanitized_data.get("support_enabled")
        support_angle = sanitized_data.get("support_angle")

        raw_pattern = str(data.get("infill_pattern", "gyroid")).strip().lower()
        pattern_map = {p.value: p for p in InfillPattern}
        infill_pattern = pattern_map.get(raw_pattern, InfillPattern.GYROID)

        raw_perimeters = data.get("perimeter_count")
        try:
            perimeter_count = (
                max(1, min(10, int(raw_perimeters))) if raw_perimeters is not None else 3
            )
        except (TypeError, ValueError):
            perimeter_count = 3

        # Create slice settings
        settings = SliceSettings(
            layer_height=0.2 if layer_height is None else float(layer_height),
            adaptive_layers=bool(data.get("adaptive_layers", False)),
            perimeter_count=perimeter_count,
            infill_density=20.0 if infill_density is None else float(infill_density),
            infill_pattern=infill_pattern,
            print_speed=60.0 if print_speed is None else float(print_speed),
            support_enabled=True if support_enabled is None else bool(support_enabled),
            support_threshold_angle=45.0 if support_angle is None else float(support_angle),
        )

        # Find file
        try:
            file_path = _resolve_uploaded_file(file_id)
        except FileNotFoundError:
            return jsonify({"error": "File not found"}), 404
        except ValueError:
            return jsonify({"error": "Invalid file identifier"}), 400

        # Load and slice
        mesh = load_mesh(file_path)
        slicer = SlicingEngine(settings)
        slicing_result = slicer.slice_mesh(mesh)

        # Generate and save downloadable G-code
        gcode_url = None
        gcode_lines = 0
        gcode_commands = 0
        try:
            gcode_settings = GcodeSettings(
                print_speed=settings.print_speed,
                retraction_distance=0.8 if bool(data.get("retraction_enabled", True)) else 0.0,
            )
            gcode_result = GcodeGenerator(gcode_settings).generate_gcode(slicing_result.layers)
            if gcode_result.success and gcode_result.gcode_content:
                slice_id = str(uuid.uuid4())
                gcode_filename = f"{slice_id}_sliced.gcode"
                gcode_path = current_app.config["RESULTS_FOLDER"] / gcode_filename
                gcode_path.write_text(gcode_result.gcode_content, encoding="utf-8")
                gcode_url = url_for("result_file", filename=gcode_filename, _external=False)
                gcode_lines = len(gcode_result.gcode_content.splitlines())
                gcode_commands = int(gcode_result.total_commands)
        except Exception as gcode_exc:
            logger.warning("G-code generation skipped for %s: %s", file_id, gcode_exc)

        return jsonify(
            {
                "total_layers": slicing_result.total_layers,
                "print_time_hours": slicing_result.total_print_time_seconds / 3600,
                "material_grams": slicing_result.total_material_grams,
                "gcode_url": gcode_url,
                "gcode_lines": gcode_lines,
                "gcode_commands": gcode_commands,
                "layer_data": [
                    {
                        "z": layer.z_height,
                        "layer_height": layer.layer_height,
                        "perimeters": len(layer.perimeters),
                        "infill_lines": len(layer.infill) + len(layer.solid_infill),
                        "supports": len(layer.supports),
                    }
                    for layer in slicing_result.layers
                ],
            }
        )

    except Exception as e:
        logger.exception(
            "Mesh validation error",
            extra={"file_id": file_id, "error_type": type(e).__name__, "error_message": str(e)},
        )
        return jsonify({"error": str(e)}), 500


@api_bp.route("/batch", methods=["POST"])
@rate_limit("/api/batch")
def batch_process():
    """Process multiple files in batch."""
    if "files" not in request.files:
        return jsonify({"error": "No files provided"}), 400

    files = request.files.getlist("files")
    if not files:
        return jsonify({"error": "No files selected"}), 400

    max_batch_files = _max_batch_files()
    if len(files) > max_batch_files:
        return (
            jsonify(
                {
                    "error": "Batch size exceeds limit",
                    "max_batch_files": max_batch_files,
                    "received_files": len(files),
                }
            ),
            400,
        )

    results = []
    for file in files:
        if file and allowed_file(file.filename):
            file_path = None
            try:
                filename = secure_filename(file.filename)
                file_id = str(uuid.uuid4())
                stored_name = sanitize_filename(f"{file_id}_{filename}")
                file_path = current_app.config["UPLOAD_FOLDER"] / stored_name

                max_bytes = _mesh_size_limit_mb() * 1024 * 1024
                try:
                    _ensure_request_time_budget()
                    save_uploaded_file(file, file_path, max_bytes)
                except ValueError as exc:
                    _delete_if_exists(file_path)
                    results.append(
                        {
                            "filename": filename,
                            "file_id": file_id,
                            "success": False,
                            "error": str(exc),
                        }
                    )
                    continue
                except OSError as exc:
                    _delete_if_exists(file_path)
                    logger.exception(
                        "File storage error during batch upload",
                        extra={"filename": filename, "error_type": type(exc).__name__},
                    )
                    results.append(
                        {
                            "filename": filename,
                            "file_id": file_id,
                            "success": False,
                            "error": "Storage failure while saving file",
                        }
                    )
                    continue

                _ensure_request_time_budget()

                validation = validate_mesh_file(
                    file_path,
                    max_size_mb=_mesh_size_limit_mb(),
                )
                if not validation.get("valid", False):
                    _delete_if_exists(file_path)
                    results.append(
                        {
                            "filename": filename,
                            "file_id": file_id,
                            "success": False,
                            "error": "; ".join(validation.get("errors", [])) or "Validation failed",
                        }
                    )
                    continue

                # Process
                mesh = load_mesh(file_path)
                validation_result = mesh_validator.validate_mesh(mesh)

                results.append(
                    {
                        "filename": filename,
                        "file_id": file_id,
                        "success": True,
                        "issues_count": len(validation_result.issues),
                        "is_valid": validation_result.is_valid,
                        "download_url": url_for(
                            "uploaded_file", filename=stored_name, _external=False
                        ),
                    }
                )

            except Exception as e:
                _delete_if_exists(file_path)
                results.append(
                    {
                        "filename": filename
                        if "filename" in locals()
                        else getattr(file, "filename", "unknown"),
                        "success": False,
                        "error": str(e),
                    }
                )
        else:
            results.append(
                {
                    "filename": getattr(file, "filename", "unknown"),
                    "success": False,
                    "error": "Unsupported file type",
                }
            )

    return jsonify({"processed": len(results), "results": results})


@api_bp.route("/auto-repair/<file_id>", methods=["POST"])
@rate_limit("/api/auto-repair")
def auto_repair_endpoint(file_id):
    """Automatically repair mesh if needed."""
    try:
        # Find file
        try:
            file_path = _resolve_uploaded_file(file_id)
        except FileNotFoundError:
            return jsonify({"error": "File not found"}), 404
        except ValueError:
            return jsonify({"error": "Invalid file identifier"}), 400

        # Auto-repair
        result = auto_repair_file(
            file_path, output_path=current_app.config["RESULTS_FOLDER"] / f"{file_id}_repaired.stl"
        )

        if result.get("success"):
            return jsonify(result)
        else:
            return jsonify(result), 500

    except Exception as e:
        logger.exception(
            "Auto-repair error", extra={"file_id": file_id, "error_type": type(e).__name__}
        )
        return jsonify({"error": str(e)}), 500


@api_bp.route("/formats", methods=["GET"])
def supported_formats():
    """Get list of supported file formats."""
    return jsonify(
        {
            "formats": [
                {"extension": ".stl", "name": "Stereolithography", "binary": True, "ascii": True},
                {"extension": ".obj", "name": "Wavefront OBJ", "binary": False, "ascii": True},
                {"extension": ".ply", "name": "Polygon File Format", "binary": True, "ascii": True},
            ]
        }
    )


@api_bp.route("/ai/generate-3d", methods=["POST"])
@rate_limit("ai_requests", 10, 60)  # 10 requests per minute
def generate_3d_from_text_api():
    """Generate 3D model from text description."""
    try:
        data = request.get_json()
        if not data or "prompt" not in data:
            return jsonify({"error": "Missing prompt parameter"}), 400

        prompt = data["prompt"].strip()
        if not prompt:
            return jsonify({"error": "Empty prompt"}), 400

        if len(prompt) > 500:
            return jsonify({"error": "Prompt too long (max 500 characters)"}), 400

        # Generate 3D model
        from ..core.ai_text_to_3d import generate_3d_from_text

        result = generate_3d_from_text(prompt)

        if result.success:
            # Save generated model temporarily
            output_dir = Path(
                current_app.config.get(
                    "UPLOAD_FOLDER", current_app.config.get("UPLOAD_DIR", "./uploads")
                )
            )
            output_dir.mkdir(parents=True, exist_ok=True)

            model_id = str(uuid.uuid4())
            output_path = output_dir / f"ai_generated_{model_id}.stl"

            # Export as STL
            result.mesh.export(str(output_path))

            response_data = {
                "success": True,
                "id": model_id,
                "metadata": result.metadata,
                "confidence_score": result.confidence_score,
                "warnings": result.warnings,
                "download_url": url_for(
                    "api.download_generated_model", model_id=model_id, _external=True
                ),
            }

            return jsonify(response_data)

        else:
            return (
                jsonify(
                    {"success": False, "error": "Generation failed", "warnings": result.warnings}
                ),
                400,
            )

    except Exception as e:
        logger.exception("AI 3D generation error")
        return jsonify({"error": "Internal server error"}), 500


@api_bp.route("/ai/chat", methods=["POST"])
@rate_limit("ai_chat_requests", 20, 60)  # 20 requests per minute
def ai_chat_api():
    """AI chat assistant for design help."""
    try:
        data = request.get_json()
        if not data or "query" not in data:
            return jsonify({"error": "Missing query parameter"}), 400

        query = data["query"].strip()
        if not query:
            return jsonify({"error": "Empty query"}), 400

        if len(query) > 1000:
            return jsonify({"error": "Query too long (max 1000 characters)"}), 400

        context = data.get("context", {})

        # Get AI response
        from ..core.ai_text_to_3d import chat_with_ai_assistant

        result = chat_with_ai_assistant(query, context)

        response_data = {
            "answer": result.get("answer", "I'm sorry, I couldn't process your question."),
            "suggestions": result.get("suggestions", []),
            "confidence": result.get("confidence", 0.0),
        }

        # Add code snippets if available
        if "code_snippets" in result and result["code_snippets"]:
            response_data["code_snippets"] = result["code_snippets"]

        return jsonify(response_data)

    except Exception as e:
        logger.exception("AI chat error")
        return jsonify({"error": "Internal server error"}), 500


@api_bp.route("/topology/optimize", methods=["POST"])
@rate_limit("topology_requests", 5, 60)  # 5 requests per minute (computationally intensive)
def topology_optimization_api():
    """Perform topology optimization on a 3D model."""
    try:
        if "file" not in request.files:
            return jsonify({"error": "No file provided"}), 400

        file = request.files["file"]
        if not file or not allowed_file(file.filename):
            return jsonify({"error": "Invalid file type"}), 400

        # Parse parameters
        volume_fraction = float(request.form.get("volume_fraction", 0.3))
        max_iterations = int(request.form.get("max_iterations", 50))
        force_magnitude = float(request.form.get("force_magnitude", 1000.0))

        # Save uploaded file
        filename = secure_filename(file.filename)
        upload_dir = Path(
            current_app.config.get(
                "UPLOAD_FOLDER", current_app.config.get("UPLOAD_DIR", "./uploads")
            )
        )
        upload_dir.mkdir(parents=True, exist_ok=True)
        file_path = upload_dir / sanitize_filename(f"{uuid.uuid4()}_{filename}")
        max_bytes = _mesh_size_limit_mb() * 1024 * 1024
        try:
            save_uploaded_file(file, file_path, max_bytes)
        except ValueError as exc:
            _delete_if_exists(file_path)
            return jsonify({"error": str(exc)}), 400

        try:
            # Load mesh
            mesh = load_mesh(file_path)

            # Create optimization settings
            settings = TopologyOptimizationSettings(
                volume_fraction=volume_fraction, max_iterations=max_iterations
            )

            # Create simple load case
            load_case = create_simple_load_case(mesh, force_magnitude)

            # Perform optimization
            result = optimize_topology(mesh, load_case, settings)

            if result.convergence_achieved:
                # Save optimized mesh
                output_dir = Path(current_app.config.get("RESULTS_FOLDER", upload_dir))
                output_dir.mkdir(parents=True, exist_ok=True)

                model_id = str(uuid.uuid4())
                output_path = output_dir / f"optimized_{model_id}.stl"

                result.optimized_mesh.export(str(output_path))

                response_data = {
                    "success": True,
                    "id": model_id,
                    "optimization_result": {
                        "final_objective": float(result.final_objective),
                        "final_volume_fraction": float(result.final_volume_fraction),
                        "iterations_used": int(result.iterations_used),
                        "convergence_achieved": bool(result.convergence_achieved),
                        "optimization_time": float(result.optimization_time),
                    },
                    "download_url": url_for(
                        "api.download_optimized_model", model_id=model_id, _external=True
                    ),
                }

                return jsonify(response_data)
            else:
                return (
                    jsonify(
                        {
                            "success": False,
                            "error": "Optimization did not converge",
                            "iterations_used": result.iterations_used,
                        }
                    ),
                    400,
                )

        finally:
            # Clean up uploaded file
            if file_path.exists():
                file_path.unlink()

    except Exception as e:
        logger.exception("Topology optimization error")
        return jsonify({"error": "Internal server error"}), 500


@api_bp.route("/simulation/analyze", methods=["POST"])
@rate_limit("simulation_requests", 10, 60)  # 10 requests per minute
def structural_analysis_api():
    """Perform structural analysis on a 3D model."""
    try:
        if "file" not in request.files:
            return jsonify({"error": "No file provided"}), 400

        file = request.files["file"]
        if not file or not allowed_file(file.filename):
            return jsonify({"error": "Invalid file type"}), 400

        # Parse parameters
        material_name = request.form.get("material", "steel")
        force_magnitude = float(request.form.get("force_magnitude", 1000.0))

        # Save uploaded file
        filename = secure_filename(file.filename)
        upload_dir = Path(
            current_app.config.get(
                "UPLOAD_FOLDER", current_app.config.get("UPLOAD_DIR", "./uploads")
            )
        )
        upload_dir.mkdir(parents=True, exist_ok=True)
        file_path = upload_dir / sanitize_filename(f"{uuid.uuid4()}_{filename}")
        max_bytes = _mesh_size_limit_mb() * 1024 * 1024
        try:
            save_uploaded_file(file, file_path, max_bytes)
        except ValueError as exc:
            _delete_if_exists(file_path)
            return jsonify({"error": str(exc)}), 400

        try:
            # Load mesh
            mesh = load_mesh(file_path)

            # Build default bottom-fixed boundary conditions and top compressive load
            bounds = mesh.bounds
            center_xy = (bounds[0][:2] + bounds[1][:2]) / 2.0
            bottom_z = bounds[0][2]
            top_z = bounds[1][2]
            # Fix bottom corners/center to prevent rigid-body modes
            boundaries = [
                BoundaryCondition(
                    condition_type="fixed",
                    location=np.array([bounds[0][0], bounds[0][1], bottom_z]),
                    constraints=["ux", "uy", "uz"],
                ),
                BoundaryCondition(
                    condition_type="fixed",
                    location=np.array([bounds[1][0], bounds[0][1], bottom_z]),
                    constraints=["ux", "uy", "uz"],
                ),
                BoundaryCondition(
                    condition_type="fixed",
                    location=np.array([bounds[0][0], bounds[1][1], bottom_z]),
                    constraints=["ux", "uy", "uz"],
                ),
                BoundaryCondition(
                    condition_type="fixed",
                    location=np.array([bounds[1][0], bounds[1][1], bottom_z]),
                    constraints=["ux", "uy", "uz"],
                ),
            ]
            loads = [
                LoadCondition(
                    load_type="force",
                    magnitude=force_magnitude,
                    direction=np.array([0.0, 0.0, -1.0]),
                    location=np.array([center_xy[0], center_xy[1], top_z]),
                )
            ]

            # Perform analysis
            result = analyze_structure(mesh, material_name, loads=loads, boundaries=boundaries)

            if result.converged:
                # Get recommendations
                recommendations = get_design_recommendations(result, material_name, mesh)

                # Convert recommendations to serializable format
                recs_data = []
                for rec in recommendations[:5]:  # Limit to top 5
                    recs_data.append(
                        {
                            "issue_type": rec.issue_type,
                            "severity": rec.severity,
                            "description": rec.description,
                            "suggested_fix": rec.suggested_fix,
                            "quantitative_impact": rec.quantitative_impact,
                        }
                    )

                response_data = {
                    "success": True,
                    "analysis_result": {
                        "max_displacement": float(np.max(np.abs(result.displacements)))
                        if len(result.displacements) > 0
                        else 0.0,
                        "max_stress": float(np.max(np.abs(result.stresses)))
                        if len(result.stresses) > 0
                        else 0.0,
                        "max_strain": float(np.max(np.abs(result.strains)))
                        if len(result.strains) > 0
                        else 0.0,
                        "converged": result.converged,
                        "iterations": result.iterations,
                    },
                    "recommendations": recs_data,
                    "material_used": material_name,
                }

                # Add natural frequencies if available
                if result.natural_frequencies is not None and len(result.natural_frequencies) > 0:
                    response_data["analysis_result"]["fundamental_frequency"] = float(
                        result.natural_frequencies[0]
                    )

                return jsonify(response_data)
            else:
                return (
                    jsonify(
                        {
                            "success": False,
                            "error": "Analysis did not converge",
                            "iterations": result.iterations,
                        }
                    ),
                    400,
                )

        finally:
            # Clean up uploaded file
            if file_path.exists():
                file_path.unlink()

    except Exception as e:
        logger.exception("Structural analysis error")
        return jsonify({"error": "Internal server error"}), 500


@api_bp.route("/download/optimized/<model_id>")
def download_optimized_model(model_id):
    """Download an optimized 3D model."""
    try:
        if not FILE_ID_PATTERN.match(model_id):
            return jsonify({"error": "Invalid model ID"}), 400

        results_dir = Path(
            current_app.config.get(
                "RESULTS_FOLDER", current_app.config.get("UPLOAD_FOLDER", "./uploads")
            )
        )
        upload_dir = Path(
            current_app.config.get(
                "UPLOAD_FOLDER", current_app.config.get("UPLOAD_DIR", "./uploads")
            )
        )
        model_path = results_dir / f"optimized_{model_id}.stl"
        if not model_path.exists():
            model_path = upload_dir / f"optimized_{model_id}.stl"

        if not model_path.exists():
            return jsonify({"error": "Model not found"}), 404

        from flask import send_file

        return send_file(
            str(model_path),
            as_attachment=True,
            download_name=f"optimized_model_{model_id[:8]}.stl",
            mimetype="application/sla",
        )

    except Exception as e:
        logger.exception("Download error")
        return jsonify({"error": "Download failed"}), 500


@api_bp.route("/download/generated/<model_id>")
def download_generated_model(model_id):
    """Download a generated 3D model."""
    try:
        if not FILE_ID_PATTERN.match(model_id):
            return jsonify({"error": "Invalid model ID"}), 400

        upload_dir = Path(
            current_app.config.get(
                "UPLOAD_FOLDER", current_app.config.get("UPLOAD_DIR", "./uploads")
            )
        )
        model_path = upload_dir / f"ai_generated_{model_id}.stl"

        if not model_path.exists():
            return jsonify({"error": "Model not found"}), 404

        from flask import send_file

        return send_file(
            str(model_path),
            as_attachment=True,
            download_name=f"ai_generated_model_{model_id[:8]}.stl",
            mimetype="application/sla",
        )

    except Exception as e:
        logger.exception("Download error")
        return jsonify({"error": "Download failed"}), 500


@api_bp.route("/supports/<file_id>", methods=["POST"])
def generate_supports_api(file_id: str):
    """Analyze overhangs and generate printable support structures for an uploaded STL."""
    try:
        file_path = _resolve_uploaded_file(file_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "File not found"}), 404

    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
    results_folder.mkdir(parents=True, exist_ok=True)

    try:
        import trimesh

        from ..core.analysis.support_generator import SupportGenerator, SupportSettings, SupportType

        data = request.get_json(silent=True) or {}
        type_map = {
            "tree": SupportType.TREE,
            "grid": SupportType.GRID,
            "contour": SupportType.CONTOUR,
            "adaptive": SupportType.ADAPTIVE,
            "minimal": SupportType.MINIMAL,
        }
        raw_type = str(data.get("support_type", "adaptive")).strip().lower()
        support_type = type_map.get(raw_type, SupportType.ADAPTIVE)
        support_angle = max(10.0, min(85.0, float(data.get("support_angle", 45.0))))
        support_thickness = max(0.4, min(5.0, float(data.get("support_thickness", 1.2))))

        mesh = load_mesh(file_path)
        working_mesh = mesh.copy()
        if working_mesh.bounds is not None and float(working_mesh.bounds[0][2]) < -1e-9:
            working_mesh.apply_translation([0.0, 0.0, -float(working_mesh.bounds[0][2])])

        settings = SupportSettings(
            support_type=support_type,
            support_angle=support_angle,
            support_thickness=support_thickness,
            exclude_bed_and_vertical=True,
        )
        result = SupportGenerator(settings).generate_supports(working_mesh)

        supports_url = None
        combined_url = None
        support_faces = 0
        support_watertight = False

        if result.support_mesh is not None and len(result.support_mesh.faces) > 0:
            run_id = uuid.uuid4().hex[:12]
            supports_filename = f"{run_id}_supports.stl"
            combined_filename = f"{run_id}_with_supports.stl"
            result.support_mesh.export(str(results_folder / supports_filename))
            combined = trimesh.util.concatenate([working_mesh, result.support_mesh])
            combined.export(str(results_folder / combined_filename))
            supports_url = f"/results/{supports_filename}"
            combined_url = f"/results/{combined_filename}"
            support_faces = int(len(result.support_mesh.faces))
            support_watertight = bool(result.support_mesh.is_watertight)

        return (
            jsonify(
                {
                    "success": bool(result.success),
                    "needs_supports": bool(
                        result.support_mesh is not None and len(result.support_mesh.faces) > 0
                    ),
                    "support_type": support_type.value,
                    "support_angle": support_angle,
                    "support_points_count": len(result.support_points),
                    "support_faces": support_faces,
                    "support_watertight": support_watertight,
                    "overhang_area_mm2": round(float(result.overhang_area), 2),
                    "support_volume_mm3": round(float(result.support_volume), 2),
                    "support_area_mm2": round(float(result.support_area), 2),
                    "generation_time_s": round(float(result.generation_time), 4),
                    "supports_stl_url": supports_url,
                    "combined_stl_url": combined_url,
                }
            ),
            200,
        )

    except Exception as e:
        logger.exception("Support generation error")
        return jsonify({"error": f"Support generation failed: {e}"}), 500


@api_bp.route("/orient/<file_id>", methods=["POST"])
def auto_orient_api(file_id: str):
    """Automatically find the optimal 3D-print build-plate orientation minimizing overhangs."""
    try:
        file_path = _resolve_uploaded_file(file_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "File not found"}), 404

    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
    results_folder.mkdir(parents=True, exist_ok=True)

    try:
        from ..core.analysis.support_generator import auto_orient_mesh

        data = request.get_json(silent=True) or {}
        support_angle = max(10.0, min(85.0, float(data.get("support_angle", 45.0))))

        mesh = load_mesh(file_path)
        orient_res = auto_orient_mesh(mesh, support_angle=support_angle)

        oriented_file_id = str(uuid.uuid4())
        oriented_filename = f"{oriented_file_id}_oriented.stl"
        orient_res.oriented_mesh.export(str(results_folder / oriented_filename))
        orient_res.oriented_mesh.export(str(upload_folder / oriented_filename))

        return (
            jsonify(
                {
                    "success": True,
                    "improved": bool(orient_res.improved),
                    "orientation_name": orient_res.orientation_name,
                    "rotation_deg": [round(float(a), 1) for a in orient_res.rotation_deg],
                    "before_overhang_area_mm2": round(float(orient_res.before_overhang_area), 2),
                    "after_overhang_area_mm2": round(float(orient_res.after_overhang_area), 2),
                    "overhang_reduction_pct": round(float(orient_res.overhang_reduction_pct), 1),
                    "before_bed_contact_mm2": round(float(orient_res.before_bed_contact_area), 2),
                    "after_bed_contact_mm2": round(float(orient_res.after_bed_contact_area), 2),
                    "before_height_mm": round(float(orient_res.before_height), 2),
                    "after_height_mm": round(float(orient_res.after_height), 2),
                    "oriented_stl_url": f"/results/{oriented_filename}",
                    "oriented_file_id": oriented_file_id,
                }
            ),
            200,
        )

    except Exception as e:
        logger.exception("Auto-orient error")
        return jsonify({"error": f"Auto-orient failed: {e}"}), 500


@api_bp.route("/translations/<lang>", methods=["GET"])
def get_translations(lang):
    """Return UI translation dictionary so frontend i18n requests succeed cleanly."""
    clean_lang = "".join(ch for ch in (lang or "en") if ch.isalnum() or ch in ("-", "_"))[:16] or "en"
    return jsonify({"language": clean_lang, "translations": {}}), 200


@api_bp.route("/heatmap/<file_id>", methods=["POST"])
def printability_heatmap_endpoint(file_id):
    """Compute per-face overhang and local wall-thickness heatmap for an uploaded 3D mesh."""
    try:
        file_path = _resolve_uploaded_file(file_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "File not found"}), 404

    try:
        from ..core.analysis.mesh_geometry_ops import analyze_printability_heatmap

        data = request.get_json(silent=True) or {}
        overhang_angle = max(10.0, min(85.0, float(data.get("overhang_angle", 45.0))))
        min_wall_mm = max(0.2, min(10.0, float(data.get("min_wall_mm", 1.2))))

        mesh = load_mesh(file_path)
        res = analyze_printability_heatmap(
            mesh,
            overhang_threshold_deg=overhang_angle,
            min_wall_mm=min_wall_mm,
        )
        return jsonify({"success": True, "heatmap": res.to_dict()}), 200
    except Exception as e:
        logger.exception("Heatmap analysis error")
        return jsonify({"error": f"Heatmap analysis failed: {e}"}), 500


@api_bp.route("/transform/<file_id>", methods=["POST"])
def transform_mesh_endpoint(file_id):
    """Scale, rotate, mirror, and seat an uploaded 3D mesh on the build plate."""
    try:
        file_path = _resolve_uploaded_file(file_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "File not found"}), 404

    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
    results_folder.mkdir(parents=True, exist_ok=True)

    try:
        from ..core.analysis.mesh_geometry_ops import transform_mesh

        data = request.get_json(silent=True) or {}
        scale = data.get("scale")
        scale_xyz = None
        if isinstance(scale, (int, float)) and float(scale) > 0:
            s = float(scale)
            scale_xyz = (s, s, s)
        elif isinstance(scale, (list, tuple)) and len(scale) == 3:
            scale_xyz = (float(scale[0]), float(scale[1]), float(scale[2]))

        target_max_dim = data.get("target_max_dim_mm")
        target_max_dim_mm = float(target_max_dim) if target_max_dim not in (None, "") else None

        rotate = data.get("rotate_deg")
        rotate_deg_xyz = None
        if isinstance(rotate, (list, tuple)) and len(rotate) == 3:
            rotate_deg_xyz = (float(rotate[0]), float(rotate[1]), float(rotate[2]))

        mirror_axis = data.get("mirror_axis") or None

        mesh = load_mesh(file_path)
        transformed = transform_mesh(
            mesh,
            scale_xyz=scale_xyz,
            target_max_dim_mm=target_max_dim_mm,
            rotate_deg_xyz=rotate_deg_xyz,
            mirror_axis=mirror_axis,
            center_on_bed=True,
        )

        new_file_id = str(uuid.uuid4())
        out_filename = f"{new_file_id}_transformed.stl"
        transformed.export(str(results_folder / out_filename))
        transformed.export(str(upload_folder / out_filename))

        ext = transformed.extents.tolist()
        return (
            jsonify(
                {
                    "success": True,
                    "file_id": new_file_id,
                    "stl_url": f"/results/{out_filename}",
                    "viewer_url": f"/viewer?file={new_file_id}",
                    "dimensions_mm": [round(float(v), 2) for v in ext],
                    "volume_mm3": round(abs(float(transformed.volume)), 2) if transformed.is_watertight else 0.0,
                    "is_watertight": bool(transformed.is_watertight),
                }
            ),
            200,
        )
    except Exception as e:
        logger.exception("Mesh transform error")
        return jsonify({"error": f"Transform failed: {e}"}), 500


@api_bp.route("/hollow/<file_id>", methods=["POST"])
def hollow_mesh_endpoint(file_id):
    """Hollow a closed 3D mesh to a target wall thickness with optional bottom drain hole."""
    try:
        file_path = _resolve_uploaded_file(file_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "File not found"}), 404

    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
    results_folder.mkdir(parents=True, exist_ok=True)

    try:
        from ..core.analysis.mesh_geometry_ops import hollow_mesh

        data = request.get_json(silent=True) or {}
        wall_thickness = float(data.get("wall_thickness_mm", 2.0))
        drain_hole_radius = float(data.get("drain_hole_radius_mm", 0.0))

        mesh = load_mesh(file_path)
        hollowed, summary = hollow_mesh(
            mesh,
            wall_thickness_mm=wall_thickness,
            drain_hole_radius_mm=drain_hole_radius,
        )

        new_file_id = str(uuid.uuid4())
        out_filename = f"{new_file_id}_hollow.stl"
        hollowed.export(str(results_folder / out_filename))
        hollowed.export(str(upload_folder / out_filename))

        return (
            jsonify(
                {
                    "success": True,
                    "file_id": new_file_id,
                    "stl_url": f"/results/{out_filename}",
                    "viewer_url": f"/viewer?file={new_file_id}",
                    "hollow": summary.to_dict(),
                }
            ),
            200,
        )
    except Exception as e:
        logger.exception("Mesh hollowing error")
        return jsonify({"error": f"Hollowing failed: {e}"}), 500


@api_bp.route("/nest/<file_id>", methods=["POST"])
def nest_plate_endpoint(file_id):
    """Auto-nest multiple copies (or multiple file_ids) collision-free onto a 3D print build plate."""
    try:
        file_path = _resolve_uploaded_file(file_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "File not found"}), 404

    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
    results_folder.mkdir(parents=True, exist_ok=True)

    try:
        from ..core.analysis.plate_nesting import nest_meshes_on_plate

        data = request.get_json(silent=True) or {}
        copies = max(1, min(32, int(data.get("copies", 4))))
        bed_x = max(50.0, min(1000.0, float(data.get("bed_x_mm", 220.0))))
        bed_y = max(50.0, min(1000.0, float(data.get("bed_y_mm", 220.0))))
        spacing = max(0.5, min(50.0, float(data.get("spacing_mm", 4.0))))

        extra_ids = data.get("file_ids")
        meshes_to_pack = []
        labels = []
        if isinstance(extra_ids, list) and len(extra_ids) > 0:
            for idx, fid in enumerate(extra_ids[:32]):
                p = _resolve_uploaded_file(str(fid))
                meshes_to_pack.append(load_mesh(p))
                labels.append(f"Part {idx + 1}")
        else:
            base_mesh = load_mesh(file_path)
            for idx in range(copies):
                meshes_to_pack.append(base_mesh.copy())
                labels.append(f"Copy {idx + 1}")

        combined, summary = nest_meshes_on_plate(
            meshes_to_pack,
            labels=labels,
            bed_x_mm=bed_x,
            bed_y_mm=bed_y,
            spacing_mm=spacing,
        )

        new_file_id = str(uuid.uuid4())
        out_filename = f"{new_file_id}_nested_plate.stl"
        combined.export(str(results_folder / out_filename))
        combined.export(str(upload_folder / out_filename))

        return (
            jsonify(
                {
                    "success": True,
                    "file_id": new_file_id,
                    "stl_url": f"/results/{out_filename}",
                    "viewer_url": f"/viewer?file={new_file_id}",
                    "slicer_url": f"/slicer?file={new_file_id}",
                    "nesting": summary.to_dict(),
                }
            ),
            200,
        )
    except Exception as e:
        logger.exception("Plate nesting error")
        return jsonify({"error": f"Plate nesting failed: {e}"}), 500


@api_bp.route("/split/<file_id>", methods=["POST"])
def split_mesh_endpoint(file_id):
    """Split a 3D mesh along an axis-aligned plane into two watertight, bed-seated halves."""
    try:
        file_path = _resolve_uploaded_file(file_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "File not found"}), 404

    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
    results_folder.mkdir(parents=True, exist_ok=True)

    try:
        from ..core.analysis.plate_nesting import split_mesh_by_plane

        data = request.get_json(silent=True) or {}
        axis = str(data.get("axis", "z")).strip().lower()
        ratio = float(data.get("ratio", 0.5))

        mesh = load_mesh(file_path)
        part_a, part_b, summary = split_mesh_by_plane(mesh, axis=axis, ratio=ratio)

        id_a = str(uuid.uuid4())
        id_b = str(uuid.uuid4())
        file_a = f"{id_a}_part_a.stl"
        file_b = f"{id_b}_part_b.stl"

        part_a.export(str(results_folder / file_a))
        part_a.export(str(upload_folder / file_a))
        part_b.export(str(results_folder / file_b))
        part_b.export(str(upload_folder / file_b))

        return (
            jsonify(
                {
                    "success": True,
                    "split": summary.to_dict(),
                    "part_a": {
                        "file_id": id_a,
                        "stl_url": f"/results/{file_a}",
                        "viewer_url": f"/viewer?file={id_a}",
                    },
                    "part_b": {
                        "file_id": id_b,
                        "stl_url": f"/results/{file_b}",
                        "viewer_url": f"/viewer?file={id_b}",
                    },
                }
            ),
            200,
        )
    except Exception as e:
        logger.exception("Mesh split error")
        return jsonify({"error": f"Mesh split failed: {e}"}), 500


@api_bp.route("/gcode/preview/<filename>", methods=["GET"])
def gcode_preview_from_results(filename):
    """Parse a generated .gcode file in RESULTS_FOLDER into 3D layer toolpaths."""
    safe_name = secure_filename(filename or "")
    if not safe_name or not safe_name.lower().endswith(".gcode") or safe_name != filename:
        return jsonify({"error": "Invalid G-code filename"}), 400

    results_folder = Path(
        current_app.config.get("RESULTS_FOLDER", current_app.config.get("UPLOAD_FOLDER", "./results"))
    ).resolve()
    target = (results_folder / safe_name).resolve()
    if not str(target).startswith(str(results_folder)) or not target.is_file():
        return jsonify({"error": "G-code file not found"}), 404

    try:
        from ..core.slicing.gcode_preview import parse_gcode_toolpaths

        include_travel = request.args.get("travel", "1").lower() not in ("0", "false", "no")
        gcode_text = target.read_text(encoding="utf-8", errors="ignore")
        preview = parse_gcode_toolpaths(gcode_text, include_travel=include_travel)
        return jsonify({"success": True, "filename": safe_name, "preview": preview.to_dict()}), 200
    except Exception as e:
        logger.exception("G-code preview error")
        return jsonify({"error": f"Failed to parse G-code: {e}"}), 500


@api_bp.route("/gcode/preview", methods=["POST"])
def gcode_preview_upload():
    """Parse an uploaded .gcode file or raw G-code text into 3D layer toolpaths."""
    try:
        from ..core.slicing.gcode_preview import parse_gcode_toolpaths

        gcode_text = ""
        filename = "uploaded.gcode"
        if "file" in request.files:
            f = request.files["file"]
            if not f or not f.filename:
                return jsonify({"error": "No G-code file provided"}), 400
            filename = secure_filename(f.filename) or "uploaded.gcode"
            if not filename.lower().endswith((".gcode", ".gco", ".g", ".nc")):
                return jsonify({"error": "Unsupported G-code file extension"}), 400
            gcode_text = f.read().decode("utf-8", errors="ignore")
        else:
            payload = request.get_json(silent=True) or {}
            gcode_text = str(payload.get("gcode", "") or request.form.get("gcode", ""))
            if not gcode_text.strip():
                return jsonify({"error": "No G-code provided"}), 400

        include_travel = request.args.get("travel", "1").lower() not in ("0", "false", "no")
        preview = parse_gcode_toolpaths(gcode_text, include_travel=include_travel)
        return jsonify({"success": True, "filename": filename, "preview": preview.to_dict()}), 200
    except Exception as e:
        logger.exception("G-code upload preview error")
        return jsonify({"error": f"Failed to parse G-code: {e}"}), 500


@api_bp.route("/mesh/wall-thickness/<file_id>", methods=["POST"])
def mesh_wall_thickness_endpoint(file_id):
    """Run inward ray-cast 3D wall-thickness analysis on an uploaded mesh."""
    try:
        file_path = _resolve_uploaded_file(file_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "File not found"}), 404

    try:
        from ..core.analysis.wall_thickness_and_decimation import analyze_wall_thickness

        data = request.get_json(silent=True) or {}
        min_wall_mm = float(data.get("min_wall_mm", 0.8))
        if min_wall_mm <= 0 or min_wall_mm > 50.0:
            return jsonify({"error": "min_wall_mm must be between 0 and 50"}), 400

        mesh = load_mesh(file_path)
        result = analyze_wall_thickness(mesh, min_wall_mm=min_wall_mm)
        return jsonify({"success": True, "file_id": file_id, "wall_thickness": result.to_dict()}), 200
    except Exception as e:
        logger.exception("Wall-thickness analysis error")
        return jsonify({"error": f"Wall-thickness analysis failed: {e}"}), 500


@api_bp.route("/mesh/decimate/<file_id>", methods=["POST"])
def mesh_decimate_endpoint(file_id):
    """Simplify a 3D mesh using watertight-preserving Garland-Heckbert QEM edge collapses."""
    try:
        file_path = _resolve_uploaded_file(file_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "File not found"}), 404

    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
    results_folder.mkdir(parents=True, exist_ok=True)

    try:
        from ..core.analysis.wall_thickness_and_decimation import decimate_mesh_qem

        data = request.get_json(silent=True) or {}
        target_ratio = float(data.get("target_ratio", 0.5))
        target_faces = data.get("target_faces")
        if target_faces is not None:
            target_faces = int(target_faces)
            if target_faces < 4:
                return jsonify({"error": "target_faces must be >= 4"}), 400
        elif not (0.05 <= target_ratio <= 0.99):
            return jsonify({"error": "target_ratio must be between 0.05 and 0.99"}), 400

        mesh = load_mesh(file_path)
        dec = decimate_mesh_qem(mesh, target_ratio=target_ratio, target_faces=target_faces)

        new_file_id = str(uuid.uuid4())
        out_name = f"{new_file_id}_decimated.stl"
        dec.mesh.export(str(results_folder / out_name))
        dec.mesh.export(str(upload_folder / out_name))

        return (
            jsonify(
                {
                    "success": True,
                    "file_id": new_file_id,
                    "stl_url": f"/results/{out_name}",
                    "viewer_url": f"/viewer?file={new_file_id}",
                    "slicer_url": f"/slicer?file={new_file_id}",
                    "decimation": dec.to_dict(),
                }
            ),
            200,
        )
    except Exception as e:
        logger.exception("Mesh decimation error")
        return jsonify({"error": f"Mesh decimation failed: {e}"}), 500


@api_bp.route("/mesh/boolean/<file_id>", methods=["POST"])
def mesh_boolean_endpoint(file_id):
    """Apply a guaranteed-watertight 3D SDF CSG Boolean (subtract/union/intersect) with a primitive."""
    try:
        file_path = _resolve_uploaded_file(file_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "File not found"}), 404

    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
    results_folder.mkdir(parents=True, exist_ok=True)

    try:
        from ..core.analysis.mesh_boolean_and_diff import csg_boolean_primitive

        data = request.get_json(silent=True) or {}
        operation = str(data.get("operation", "subtract")).strip().lower()
        primitive = str(data.get("primitive", "cylinder")).strip().lower()
        raw_size = data.get("size_mm")
        if isinstance(raw_size, (list, tuple)) and len(raw_size) == 3:
            size_mm = (float(raw_size[0]), float(raw_size[1]), float(raw_size[2]))
        else:
            d = float(data.get("diameter_mm", data.get("size", 8.0)))
            h = float(data.get("height_mm", d * 3.0 if primitive == "cylinder" else d))
            size_mm = (d, d, h)
        raw_off = data.get("offset_mm", [0.0, 0.0, 0.0])
        if isinstance(raw_off, (list, tuple)) and len(raw_off) == 3:
            offset_mm = (float(raw_off[0]), float(raw_off[1]), float(raw_off[2]))
        else:
            offset_mm = (0.0, 0.0, 0.0)
        resolution = int(data.get("resolution", 42))

        mesh = load_mesh(file_path)
        out_mesh, summary = csg_boolean_primitive(
            mesh,
            operation=operation,
            primitive=primitive,
            size_mm=size_mm,
            offset_mm=offset_mm,
            resolution=resolution,
        )

        new_file_id = str(uuid.uuid4())
        out_name = f"{new_file_id}_bool_{operation}_{primitive}.stl"
        out_mesh.export(str(results_folder / out_name))
        out_mesh.export(str(upload_folder / out_name))

        return (
            jsonify(
                {
                    "success": True,
                    "file_id": new_file_id,
                    "stl_url": f"/results/{out_name}",
                    "viewer_url": f"/viewer?file={new_file_id}",
                    "slicer_url": f"/slicer?file={new_file_id}",
                    "boolean": summary,
                }
            ),
            200,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as e:
        logger.exception("Mesh CSG boolean error")
        return jsonify({"error": f"CSG boolean failed: {e}"}), 500


@api_bp.route("/mesh/compare/<file_id>", methods=["POST"])
def mesh_compare_endpoint(file_id):
    """Compute bidirectional 3D surface deviation (Hausdorff, Mean, RMS, P95, per-vertex heatmap) vs reference."""
    try:
        cmp_path = _resolve_uploaded_file(file_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "Comparison file not found"}), 404

    data = request.get_json(silent=True) or {}
    ref_id = str(data.get("reference_file_id", "")).strip()
    if not ref_id:
        return jsonify({"error": "reference_file_id is required"}), 400
    try:
        ref_path = _resolve_uploaded_file(ref_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "Reference file not found"}), 404

    try:
        from ..core.analysis.mesh_boolean_and_diff import compute_mesh_deviation

        tolerance_mm = float(data.get("tolerance_mm", 0.20))
        mesh_ref = load_mesh(ref_path)
        mesh_cmp = load_mesh(cmp_path)
        diff = compute_mesh_deviation(mesh_ref, mesh_cmp, tolerance_mm=tolerance_mm)
        return (
            jsonify(
                {
                    "success": True,
                    "file_id": file_id,
                    "reference_file_id": ref_id,
                    "deviation": diff,
                }
            ),
            200,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as e:
        logger.exception("Mesh deviation comparison error")
        return jsonify({"error": f"Mesh comparison failed: {e}"}), 500


@api_bp.route("/mesh/emboss/<file_id>", methods=["POST"])
def mesh_emboss_endpoint(file_id):
    """Emboss (raise) or deboss (engrave) watertight 3D text onto a mesh face via SDF."""
    try:
        file_path = _resolve_uploaded_file(file_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "File not found"}), 404

    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
    results_folder.mkdir(parents=True, exist_ok=True)
    data = request.get_json(silent=True) or {}

    try:
        from ..core.analysis.text_emboss_sdf import emboss_text_on_mesh

        text = str(data.get("text", "CAD 3D"))
        mode = str(data.get("mode", "emboss")).strip().lower()
        face = str(data.get("face", "top_z")).strip().lower()
        depth_mm = float(data.get("depth_mm", 1.5))
        font_size_mm = float(data.get("font_size_mm", 8.0))
        resolution = int(data.get("resolution", 56))

        mesh = load_mesh(file_path)
        result_mesh, summary = emboss_text_on_mesh(
            mesh,
            text=text,
            mode=mode,
            face=face,
            depth_mm=depth_mm,
            font_size_mm=font_size_mm,
            resolution=resolution,
        )

        new_file_id = str(uuid.uuid4())
        out_name = f"{new_file_id}_{summary['mode']}.stl"
        result_mesh.export(str(results_folder / out_name), file_type="stl")
        result_mesh.export(str(upload_folder / out_name), file_type="stl")

        return (
            jsonify(
                {
                    "success": True,
                    "file_id": new_file_id,
                    "stl_url": f"/results/{out_name}",
                    "viewer_url": f"/viewer?file={new_file_id}",
                    "slicer_url": f"/slicer?file={new_file_id}",
                    "emboss": summary,
                }
            ),
            200,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as e:
        logger.exception("Mesh text emboss/deboss error")
        return jsonify({"error": f"Text emboss failed: {e}"}), 500


@api_bp.route("/mesh/fastener/<file_id>", methods=["POST"])
def mesh_fastener_endpoint(file_id):
    """Add watertight 3D fastener features (heat-set insert boss, counterbore, ISO helical thread) via SDF."""
    try:
        file_path = _resolve_uploaded_file(file_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except FileNotFoundError:
        return jsonify({"error": "File not found"}), 404

    upload_folder = Path(current_app.config["UPLOAD_FOLDER"])
    results_folder = Path(current_app.config.get("RESULTS_FOLDER", upload_folder))
    results_folder.mkdir(parents=True, exist_ok=True)
    data = request.get_json(silent=True) or {}

    try:
        from ..core.analysis.fastener_thread_sdf import add_fastener_to_mesh

        feature_type = str(data.get("feature_type", "heat_set_insert")).strip().lower()
        metric_size = str(data.get("metric_size", "M6")).strip().upper()
        face = str(data.get("face", "top_z")).strip().lower()
        depth_mm = float(data.get("depth_mm", 10.0))
        boss_height_mm = float(data.get("boss_height_mm", 2.5))
        clearance_mm = float(data.get("clearance_mm", 0.20))
        offset_u_mm = float(data.get("offset_u_mm", 0.0))
        offset_v_mm = float(data.get("offset_v_mm", 0.0))
        resolution = int(data.get("resolution", 60))

        mesh = load_mesh(file_path)
        result_mesh, summary = add_fastener_to_mesh(
            mesh,
            feature_type=feature_type,
            metric_size=metric_size,
            face=face,
            depth_mm=depth_mm,
            boss_height_mm=boss_height_mm,
            clearance_mm=clearance_mm,
            offset_u_mm=offset_u_mm,
            offset_v_mm=offset_v_mm,
            resolution=resolution,
        )

        new_file_id = str(uuid.uuid4())
        out_name = f"{new_file_id}_{summary['feature_type']}_{summary['metric_size']}.stl"
        result_mesh.export(str(results_folder / out_name), file_type="stl")
        result_mesh.export(str(upload_folder / out_name), file_type="stl")

        return (
            jsonify(
                {
                    "success": True,
                    "file_id": new_file_id,
                    "stl_url": f"/results/{out_name}",
                    "viewer_url": f"/viewer?file={new_file_id}",
                    "slicer_url": f"/slicer?file={new_file_id}",
                    "fastener": summary,
                }
            ),
            200,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as e:
        logger.exception("Mesh fastener/thread SDF error")
        return jsonify({"error": f"Fastener generation failed: {e}"}), 500


@api_bp.route("/mesh/tolerance-prep/<file_id>", methods=["POST"])
def mesh_tolerance_prep_endpoint(file_id):
    """Apply watertight 3D SDF edge filleting, 45° elephant's-foot chamfer, and XY contour offset."""
    try:
        upload_folder = current_app.config["UPLOAD_FOLDER"]
        results_folder = current_app.config.get("RESULTS_FOLDER", upload_folder)
        file_path = None
        for folder in (upload_folder, results_folder):
            for candidate in Path(folder).glob(f"{file_id}_*"):
                file_path = candidate
                break
            if file_path is not None:
                break
        if file_path is None:
            for folder in (upload_folder, results_folder):
                direct = Path(folder) / file_id
                if direct.exists():
                    file_path = direct
                    break
        if not file_path or not file_path.exists():
            return jsonify({"error": "File not found"}), 404

        data = request.get_json(silent=True) or {}
        from ..core.analysis.print_tolerance_sdf import apply_print_tolerance_prep

        fillet_radius_mm = float(data.get("fillet_radius_mm", 1.5))
        elephant_foot_chamfer_mm = float(data.get("elephant_foot_chamfer_mm", 0.8))
        xy_offset_mm = float(data.get("xy_offset_mm", 0.0))
        resolution = int(data.get("resolution", 56))

        mesh = load_mesh(file_path)
        result_mesh, summary = apply_print_tolerance_prep(
            mesh,
            fillet_radius_mm=fillet_radius_mm,
            elephant_foot_chamfer_mm=elephant_foot_chamfer_mm,
            xy_offset_mm=xy_offset_mm,
            resolution=resolution,
        )

        new_file_id = str(uuid.uuid4())
        out_name = f"{new_file_id}_tolerance_prep.stl"
        result_mesh.export(str(results_folder / out_name), file_type="stl")
        result_mesh.export(str(upload_folder / out_name), file_type="stl")

        return (
            jsonify(
                {
                    "success": True,
                    "file_id": new_file_id,
                    "stl_url": f"/results/{out_name}",
                    "viewer_url": f"/viewer?file={new_file_id}",
                    "slicer_url": f"/slicer?file={new_file_id}",
                    "tolerance_prep": summary,
                }
            ),
            200,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as e:
        logger.exception("Mesh tolerance-prep SDF error")
        return jsonify({"error": f"Tolerance prep failed: {e}"}), 500


@api_bp.route("/mesh/mounting-bracket/<file_id>", methods=["POST"])
def mesh_mounting_bracket_endpoint(file_id):
    """Generate a watertight 3D mounting flange, wall-mount bracket, or conformal holding cradle (SDF)."""
    try:
        upload_folder = current_app.config["UPLOAD_FOLDER"]
        results_folder = current_app.config.get("RESULTS_FOLDER", upload_folder)
        file_path = None
        for folder in (upload_folder, results_folder):
            for candidate in Path(folder).glob(f"{file_id}_*"):
                file_path = candidate
                break
            if file_path is not None:
                break
        if file_path is None:
            for folder in (upload_folder, results_folder):
                direct = Path(folder) / file_id
                if direct.exists():
                    file_path = direct
                    break
        if not file_path or not file_path.exists():
            return jsonify({"error": "File not found"}), 404

        data = request.get_json(silent=True) or {}
        from ..core.analysis.mounting_bracket_sdf import generate_mounting_bracket_sdf

        mount_type = str(data.get("mount_type", "bottom_flange"))
        flange_thickness_mm = float(data.get("flange_thickness_mm", 4.0))
        flange_margin_mm = float(data.get("flange_margin_mm", 10.0))
        bolt_size = str(data.get("bolt_size", "M4"))
        bolt_count = int(data.get("bolt_count", 4))
        add_gussets = bool(data.get("add_gussets", True))
        clearance_mm = float(data.get("clearance_mm", 0.35))
        resolution = int(data.get("resolution", 56))

        mesh = load_mesh(file_path)
        result_mesh, summary = generate_mounting_bracket_sdf(
            mesh,
            mount_type=mount_type,
            flange_thickness_mm=flange_thickness_mm,
            flange_margin_mm=flange_margin_mm,
            bolt_size=bolt_size,
            bolt_count=bolt_count,
            add_gussets=add_gussets,
            clearance_mm=clearance_mm,
            resolution=resolution,
        )

        new_file_id = str(uuid.uuid4())
        out_name = f"{new_file_id}_mounting_{summary['mount_type']}.stl"
        result_mesh.export(str(results_folder / out_name), file_type="stl")
        result_mesh.export(str(upload_folder / out_name), file_type="stl")

        return (
            jsonify(
                {
                    "success": True,
                    "file_id": new_file_id,
                    "stl_url": f"/results/{out_name}",
                    "viewer_url": f"/viewer?file={new_file_id}",
                    "slicer_url": f"/slicer?file={new_file_id}",
                    "mounting_bracket": summary,
                }
            ),
            200,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as e:
        logger.exception("Mesh mounting-bracket SDF error")
        return jsonify({"error": f"Mounting bracket generation failed: {e}"}), 500




