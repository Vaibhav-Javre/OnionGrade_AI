import io
import os
from datetime import datetime, timedelta, timezone

from flask import Blueprint, jsonify, request
from PIL import Image as PILImage
from sqlalchemy.exc import SQLAlchemyError

from backend.ai.pipeline import evaluate_multiple_onion_images
from backend.ai.preprocessor import ImageQualityError
from backend.database.db import db
from backend.models.evaluation import Evaluation, EvaluationImage, EvaluationItem
from backend.models.evidence import ProcurementEvidence
from backend.models.farmer import FarmerProfile
from backend.models.inventory import InventoryItem
from backend.models.officer import OfficerFarmer
from backend.models.report import Report
from backend.models.user import User
from backend.services.evidence_service import (
    compute_sha256_bytes,
    evaluate_procurement_evidence_status,
    generate_photo_id,
    generate_procurement_id,
    parse_capture_timestamp,
    parse_gps_coordinates,
    save_evidence_image_bytes,
    validate_uploaded_evidence_image,
)
from backend.services.market_price_service import MarketPriceService
from backend.services.pdf_service import generate_evaluation_pdf
from backend.services.predictive_inventory_service import PredictiveInventoryService
from backend.services.price_engine import PriceEngine
from backend.utils.audit_helpers import record_audit_log
from backend.utils.auth_helpers import (
    generate_report_id,
    get_current_user,
    login_required,
    role_required,
)
from backend.utils.file_helpers import allowed_file, save_upload_file
from backend.utils.transaction_helpers import create_transaction_for_evaluation
from config import Config

officer_bp = Blueprint("officer_bp", __name__, url_prefix="/api/officer")

@officer_bp.route("/dashboard", methods=["GET"])
@login_required
@role_required("officer")
def get_dashboard():
    user = get_current_user()
    officer = user.officer_profile
    if not officer:
        return jsonify({"success": False, "error": "Officer profile not found."}), 404

    now = datetime.now(timezone.utc)
    today_start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)

    all_evals = Evaluation.query.filter_by(status="confirmed", officer_id=officer.id).all()
    today_evals = [e for e in all_evals if e.evaluation_date and e.evaluation_date.replace(tzinfo=timezone.utc) >= today_start]

    total_farmers = OfficerFarmer.query.filter_by(officer_id=officer.id).count()
    total_onions = sum(e.total_onions for e in all_evals)
    total_grade_a = sum(e.grade_a_count for e in all_evals)
    total_urs = sum(e.urs_count for e in all_evals)
    total_rejected = sum(e.rejected_count for e in all_evals)

    # Today's counts
    today_onions = sum(e.total_onions for e in today_evals)
    today_grade_a = sum(e.grade_a_count for e in today_evals)
    today_urs = sum(e.urs_count for e in today_evals)
    today_rejected = sum(e.rejected_count for e in today_evals)

    recent_evals = Evaluation.query.filter_by(status="confirmed", officer_id=officer.id)\
        .order_by(Evaluation.evaluation_date.desc()).limit(8).all()

    # Mandi prices
    market_prices = MarketPriceService.get_market_prices()[:4]

    # Weekly trend
    trend_labels = []
    trend_counts = []
    trend_grade_a = []
    for i in range(6, -1, -1):
        day = now - timedelta(days=i)
        day_label = day.strftime("%d %b")
        day_date = day.date()
        trend_labels.append(day_label)
        day_evals = [e for e in all_evals if e.evaluation_date and e.evaluation_date.date() == day_date]
        trend_counts.append(len(day_evals))
        trend_grade_a.append(sum(e.grade_a_count for e in day_evals))

    return jsonify({
        "success": True,
        "officer": officer.to_dict(),
        "stats": {
            "today_evaluations": len(today_evals),
            "today_onions": today_onions,
            "today_grade_a": today_grade_a,
            "today_urs": today_urs,
            "today_rejected": today_rejected,
            "total_farmers": total_farmers,
            "total_evaluations": len(all_evals),
            "total_onions": total_onions,
            "grade_a_count": total_grade_a,
            "urs_count": total_urs,
            "rejected_count": total_rejected,
            "grade_a_pct": round((total_grade_a / total_onions * 100) if total_onions else 0, 1),
            "urs_pct": round((total_urs / total_onions * 100) if total_onions else 0, 1),
            "rejected_pct": round((total_rejected / total_onions * 100) if total_onions else 0, 1)
        },
        "trends": {
            "labels": trend_labels,
            "evaluations": trend_counts,
            "grade_a": trend_grade_a
        },
        "recent_evaluations": [e.to_dict() for e in recent_evals],
        "market_prices": market_prices
    }), 200


@officer_bp.route("/farmers", methods=["GET"])
@login_required
@role_required("officer")
def get_farmers():
    """
    Returns only the farmers in THIS officer's 'My Farmers' list.
    Supports optional query filter (name, phone, farmer_id, village, taluka, district).
    """
    user = get_current_user()
    officer = user.officer_profile
    if not officer:
        return jsonify({"success": False, "error": "Officer profile not found."}), 404

    query = request.args.get("query", "").strip()

    # Query OfficerFarmer joined with FarmerProfile and User for this officer
    q = OfficerFarmer.query.filter_by(officer_id=officer.id).join(FarmerProfile).join(User)
    if query:
        q = q.filter(
            (FarmerProfile.farmer_id.ilike(f"%{query}%")) |
            (User.name.ilike(f"%{query}%")) |
            (User.phone.ilike(f"%{query}%")) |
            (FarmerProfile.village.ilike(f"%{query}%")) |
            (FarmerProfile.district.ilike(f"%{query}%"))
        )

    links = q.order_by(OfficerFarmer.created_at.desc(), User.name.asc()).all()
    return jsonify({
        "success": True,
        "count": len(links),
        "farmers": [link.to_dict() for link in links]
    }), 200


@officer_bp.route("/farmers/search", methods=["GET"])
@login_required
@role_required("officer")
def search_farmer_registry():
    """
    Officer searches an existing farmer from the central Farmer Registry
    using Farmer ID OR Mobile Number.
    If found, displays the registered farmer details.
    If not found:
    "Farmer not found. Please ask the farmer to register through the Farmer Portal."
    """
    user = get_current_user()
    officer = user.officer_profile
    if not officer:
        return jsonify({"success": False, "error": "Officer profile required."}), 403

    query = (request.args.get("query") or request.args.get("search") or request.args.get("identifier") or "").strip()
    if not query:
        return jsonify({"success": False, "error": "Please provide a Farmer ID or Mobile Number."}), 400

    # Search central registry by Farmer ID (exact or partial) OR Mobile Number
    farmer = FarmerProfile.query.filter(
        (FarmerProfile.farmer_id.ilike(query)) |
        (FarmerProfile.farmer_id.ilike(f"FMR-{query}"))
    ).first()

    if not farmer:
        farmer = FarmerProfile.query.join(User).filter(User.phone == query).first()

    if not farmer and query.isdigit():
        farmer = FarmerProfile.query.filter_by(id=int(query)).first()
        if not farmer:
            farmer = FarmerProfile.query.join(User).filter(User.phone.ilike(f"%{query}%")).first()

    if not farmer:
        return jsonify({
            "success": False,
            "error": "Farmer not found. Please ask the farmer to register through the Farmer Portal."
        }), 404

    # Check if this farmer is already added to this officer's list
    is_in_my_list = OfficerFarmer.query.filter_by(
        officer_id=officer.id,
        farmer_id=farmer.id
    ).first() is not None

    return jsonify({
        "success": True,
        "farmer": farmer.to_dict(),
        "is_in_my_list": is_in_my_list
    }), 200


@officer_bp.route("/farmers/add", methods=["POST"])
@login_required
@role_required("officer")
def add_to_my_farmers():
    """
    Officer clicks 'Add to My Farmers'.
    The farmer is then added ONLY to that officer's farmer list.
    The same farmer can be added to multiple approved officers.
    """
    user = get_current_user()
    officer = user.officer_profile
    if not officer:
        return jsonify({"success": False, "error": "Officer profile required."}), 403

    data = request.get_json() or {}
    identifier = str(data.get("farmer_id") or data.get("farmer_profile_id") or "").strip()

    if not identifier:
        return jsonify({"success": False, "error": "Farmer identifier is required."}), 400

    # Search central registry
    farmer = FarmerProfile.query.filter(
        (FarmerProfile.farmer_id.ilike(identifier)) |
        (FarmerProfile.farmer_id.ilike(f"FMR-{identifier}"))
    ).first()

    if not farmer and identifier.isdigit():
        farmer = FarmerProfile.query.filter_by(id=int(identifier)).first()
        if not farmer:
            farmer = FarmerProfile.query.join(User).filter(User.phone == identifier).first()

    if not farmer:
        return jsonify({
            "success": False,
            "error": "Farmer not found. Please ask the farmer to register through the Farmer Portal."
        }), 404

    existing = OfficerFarmer.query.filter_by(
        officer_id=officer.id,
        farmer_id=farmer.id
    ).first()

    if existing:
        return jsonify({
            "success": True,
            "message": f"Farmer {farmer.user.name if farmer.user else farmer.farmer_id} is already in your My Farmers list.",
            "farmer": farmer.to_dict(),
            "already_added": True
        }), 200

    try:
        new_link = OfficerFarmer(
            officer_id=officer.id,
            farmer_id=farmer.id
        )
        db.session.add(new_link)
        db.session.commit()

        return jsonify({
            "success": True,
            "message": f"Farmer {farmer.user.name if farmer.user else farmer.farmer_id} added to My Farmers successfully.",
            "farmer": farmer.to_dict()
        }), 201
    except (SQLAlchemyError, OSError, ValueError, TypeError) as e:
        db.session.rollback()
        return jsonify({"success": False, "error": f"Failed to add farmer to your list: {e!s}"}), 500


@officer_bp.route("/farmers/remove", methods=["POST"])
@officer_bp.route("/farmers/<int:farmer_profile_id>", methods=["DELETE"])
@login_required
@role_required("officer")
def remove_from_my_farmers(farmer_profile_id=None):
    """
    Officer can Remove the farmer from their list.
    Removing must NOT delete the farmer from the central Farmer Registry.
    """
    user = get_current_user()
    officer = user.officer_profile
    if not officer:
        return jsonify({"success": False, "error": "Officer profile required."}), 403

    if not farmer_profile_id:
        data = request.get_json() or {}
        fid_val = data.get("farmer_profile_id") or data.get("farmer_id")
        if isinstance(fid_val, int) or (isinstance(fid_val, str) and fid_val.isdigit()):
            farmer_profile_id = int(fid_val)
        elif isinstance(fid_val, str) and fid_val.strip():
            f = FarmerProfile.query.filter_by(farmer_id=fid_val.strip()).first()
            if f:
                farmer_profile_id = f.id

    if not farmer_profile_id:
        return jsonify({"success": False, "error": "Farmer ID is required."}), 400

    link = OfficerFarmer.query.filter_by(
        officer_id=officer.id,
        farmer_id=farmer_profile_id
    ).first()

    if not link:
        return jsonify({"success": False, "error": "Farmer is not in your list."}), 404

    try:
        db.session.delete(link)
        db.session.commit()
        return jsonify({
            "success": True,
            "message": "Farmer removed from your list successfully. The farmer record remains safely in the central Farmer Registry."
        }), 200
    except (SQLAlchemyError, OSError, ValueError, TypeError) as e:
        db.session.rollback()
        return jsonify({"success": False, "error": f"Failed to remove farmer from your list: {e!s}"}), 500


@officer_bp.route("/farmer-lookup", methods=["GET"])
@officer_bp.route("/farmer-lookup/<farmer_identifier>", methods=["GET"])
@login_required
@role_required("officer")
def lookup_farmer(farmer_identifier=None):
    """
    Fetches registered farmer details for evaluation.
    Officer can select/search ONLY farmers from their own 'My Farmers' list.
    If farmer is not found:
    "Farmer not found. Please ask the farmer to register through the Farmer Portal."
    """
    user = get_current_user()
    officer = user.officer_profile
    if not officer:
        return jsonify({"success": False, "error": "Officer profile required."}), 403

    fid = (farmer_identifier or request.args.get("farmer_id") or "").strip()
    if not fid:
        return jsonify({"success": False, "error": "Farmer ID is required."}), 400

    # Search central registry first
    farmer = FarmerProfile.query.filter(
        (FarmerProfile.farmer_id.ilike(fid)) | (FarmerProfile.farmer_id.ilike(f"FMR-{fid}"))
    ).first()

    if not farmer and fid.isdigit():
        farmer = FarmerProfile.query.filter_by(id=int(fid)).first()
        if not farmer:
            farmer = FarmerProfile.query.join(User).filter(User.phone == fid).first()

    if not farmer:
        return jsonify({
            "success": False,
            "error": "Farmer not found. Please ask the farmer to register through the Farmer Portal."
        }), 404

    # Verify the farmer is in THIS officer's My Farmers list
    link = OfficerFarmer.query.filter_by(officer_id=officer.id, farmer_id=farmer.id).first()
    if not link:
        return jsonify({
            "success": False,
            "error": "Farmer not found. Please ask the farmer to register through the Farmer Portal.",
            "not_in_officer_list": True,
            "tip": "Farmer is in the central registry but not in your My Farmers list. Please add them from Manage Farmers first."
        }), 404

    return jsonify({
        "success": True,
        "message": f"Farmer details retrieved successfully for {farmer.user.name if farmer.user else ''}",
        "farmer": farmer.to_dict()
    }), 200


@officer_bp.route("/farmers", methods=["POST"])
@login_required
@role_required("officer")
def create_farmer():
    """Farmer registration is NOT allowed through the Officer Portal."""
    return jsonify({
        "success": False,
        "error": "Farmer registration must happen ONLY through the Farmer Portal. Officer registration is disabled."
    }), 403


@officer_bp.route("/procurement/start", methods=["POST"])
@login_required
@role_required("officer")
def start_procurement():
    """
    Step 1 of Procurement Workflow:
    Assigns a unique Procurement ID (e.g. OG-2026-0001) when starting procurement for a registered farmer.
    """
    user = get_current_user()
    officer = user.officer_profile if user else None
    if not officer:
        return jsonify({"success": False, "error": "Officer profile required."}), 403

    data = request.get_json(silent=True) or {}
    farmer_id_str = str(data.get("farmer_id") or "").strip()
    if not farmer_id_str:
        return jsonify({"success": False, "error": "Please select a farmer."}), 400

    farmer = FarmerProfile.query.filter_by(farmer_id=farmer_id_str).first()
    if not farmer and farmer_id_str.isdigit():
        farmer = db.session.get(FarmerProfile, int(farmer_id_str))

    if not farmer:
        return jsonify({"success": False, "error": "Farmer not found. Please ask the farmer to register through the Farmer Portal."}), 404

    link = OfficerFarmer.query.filter_by(officer_id=officer.id, farmer_id=farmer.id).first()
    if not link:
        return jsonify({"success": False, "error": "Selected farmer is not in your My Farmers list."}), 400

    procurement_id = generate_procurement_id()
    record_audit_log(
        action="START_PROCUREMENT",
        entity_type="procurement",
        entity_id=procurement_id,
        details={
            "procurement_id": procurement_id,
            "farmer_id": farmer.farmer_id,
            "officer_id": officer.officer_id,
        },
        user=user,
    )

    return jsonify({
        "success": True,
        "procurement_id": procurement_id,
        "farmer": farmer.to_dict(),
    }), 200


@officer_bp.route("/evaluate", methods=["POST"])
@login_required
@role_required("officer")
def run_evaluation():
    """
    Step 2/3 of Onion Evaluation Workflow:
    Accepts farmer_id and 1 to any number of uploaded image files (different angles/samples).
    Validates farmer is in officer's My Farmers list.
    Runs YOLO detection and Keras classification across all images.
    Returns aggregated AI results for Officer review.
    """
    officer_user = get_current_user()
    officer = officer_user.officer_profile
    if not officer:
        return jsonify({"success": False, "error": "Officer profile required."}), 403

    farmer_id_str = request.form.get("farmer_id", "").strip()
    if not farmer_id_str:
        return jsonify({"success": False, "error": "Please select a farmer."}), 400

    # Look up farmer profile
    farmer = FarmerProfile.query.filter_by(farmer_id=farmer_id_str).first()
    if not farmer and farmer_id_str.isdigit():
        farmer = db.session.get(FarmerProfile, int(farmer_id_str))

    if not farmer:
        return jsonify({"success": False, "error": "Farmer not found. Please ask the farmer to register through the Farmer Portal."}), 404

    # Verify farmer belongs to this officer's My Farmers list
    link = OfficerFarmer.query.filter_by(officer_id=officer.id, farmer_id=farmer.id).first()
    if not link:
        return jsonify({
            "success": False,
            "error": "Selected farmer is not in your My Farmers list. Please add them from Manage Farmers first."
        }), 400

    # Collect all uploaded image files (accepts multiple under 'images' or 'image')
    uploaded_files = []
    if "images" in request.files:
        uploaded_files.extend([f for f in request.files.getlist("images") if f and f.filename])
    if "image" in request.files:
        uploaded_files.extend([f for f in request.files.getlist("image") if f and f.filename])

    if not uploaded_files:
        return jsonify({"success": False, "error": "Please upload at least one onion image."}), 400

    # Validate each image file format
    for file in uploaded_files:
        if not allowed_file(file.filename):
            return jsonify({
                "success": False,
                "error": f"Invalid format in '{file.filename}'. Only JPG, JPEG, PNG and WEBP are supported."
            }), 400

    # Save all uploaded images
    saved_paths = []
    try:
        for file in uploaded_files:
            _, original_path = save_upload_file(file, Config.UPLOAD_FOLDER)
            saved_paths.append(original_path)
    except (OSError, ValueError, TypeError) as e:
        return jsonify({"success": False, "error": f"Failed to save uploaded image(s): {e!s}"}), 500

    # Run AI Pipeline across all images
    try:
        results = evaluate_multiple_onion_images(saved_paths)
    except ImageQualityError as eq:
        for p in saved_paths:
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass
        return jsonify({
            "success": False,
            "error": eq.message,
            "code": eq.error_code
        }), 400
    except (OSError, ValueError, TypeError, RuntimeError, LookupError) as e:
        for p in saved_paths:
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass
        return jsonify({"success": False, "error": f"AI evaluation could not be completed: {e!s}"}), 500

    # Fetch Lasalgaon Mandi Reference & Compute Price Estimation
    mandi_ref = PriceEngine.get_lasalgaon_reference_price()
    modal_price = mandi_ref.get("modal_price") if mandi_ref.get("available") else None
    price_est = PriceEngine.calculate_price_estimation(
        grade_a_pct=results["grades"]["Grade A"]["percentage"],
        urs_pct=results["grades"]["URS"]["percentage"],
        rejected_pct=results["grades"]["Rejected"]["percentage"],
        modal_price=modal_price,
        quantity_quintals=0.0
    )

    # Create draft evaluation record with aggregated metrics
    try:
        requested_proc_id = str(request.form.get("procurement_id") or "").strip()
        if requested_proc_id and requested_proc_id.startswith("OG-") and not Evaluation.query.filter_by(procurement_id=requested_proc_id).first():
            procurement_id = requested_proc_id
        else:
            procurement_id = generate_procurement_id()

        evaluation = Evaluation(
            procurement_id=procurement_id,
            farmer_id=farmer.id,
            officer_id=officer.id,
            original_image_path=results["primary_original_image_path"],
            annotated_image_path=results["primary_annotated_image_path"],
            total_images=results["total_images"],
            total_onions=results["total_onions"],
            healthy_count=results["classes"]["Healthy"]["count"],
            damaged_count=results["classes"]["Damaged"]["count"],
            rotten_count=results["classes"]["Rotten"]["count"],
            sprouted_count=results["classes"]["Sprouted"]["count"],
            uncertain_count=results["classes"]["Uncertain"]["count"],
            grade_a_count=results["grades"]["Grade A"]["count"],
            urs_count=results["grades"]["URS"]["count"],
            rejected_count=results["grades"]["Rejected"]["count"],
            overall_result=results["overall_result"],
            quality_summary=results["quality_summary"],
            mandi_name=mandi_ref.get("market_name", "Lasalgaon APMC Mandi"),
            mandi_modal_price=modal_price,
            mandi_price_date=mandi_ref.get("price_date"),
            mandi_api_source=mandi_ref.get("source", "data.gov.in"),
            quality_score=price_est.get("quality_score_pct"),
            estimated_price_per_quintal=price_est.get("estimated_price_per_quintal"),
            quantity_quintals=0.0,
            total_payout=0.0,
            evaluation_date=datetime.now(timezone.utc),
            status="pending_confirmation",
            evidence_consent_confirmed=False,
            evidence_verification_status="Evidence Pending",
        )
        db.session.add(evaluation)
        db.session.flush()

        # Save individual images breakdown
        for img_res in results["per_image_results"]:
            eval_img = EvaluationImage(
                evaluation_id=evaluation.id,
                image_order=img_res["image_order"],
                original_image_path=img_res["original_image_path"],
                annotated_image_path=img_res["annotated_image_path"],
                total_onions=img_res["total_onions"],
                healthy_count=img_res["classes"]["Healthy"]["count"],
                damaged_count=img_res["classes"]["Damaged"]["count"],
                rotten_count=img_res["classes"]["Rotten"]["count"],
                sprouted_count=img_res["classes"]["Sprouted"]["count"],
                uncertain_count=img_res["classes"]["Uncertain"]["count"]
            )
            db.session.add(eval_img)

        # Save individual item detections across all images
        for item in results["detections"]:
            eval_item = EvaluationItem(
                evaluation_id=evaluation.id,
                image_order=item.get("image_order", 1),
                onion_number=item["onion_number"],
                class_name=item["class_name"],
                classification_confidence=item["classification_confidence"],
                detection_confidence=item["detection_confidence"],
                x1=item["bounding_box"][0],
                y1=item["bounding_box"][1],
                x2=item["bounding_box"][2],
                y2=item["bounding_box"][3]
            )
            db.session.add(eval_item)

        db.session.commit()

        annotated_url = f"/outputs/{os.path.basename(results['primary_annotated_image_path'])}"

        return jsonify({
            "success": True,
            "evaluation_id": evaluation.id,
            "procurement_id": evaluation.procurement_id,
            "farmer": farmer.to_dict(),
            "evidence_summary": evaluate_procurement_evidence_status(evaluation),
            "evidence_photos": [],
            "price_estimation": {
                **price_est,
                "mandi_info": {
                    "available": mandi_ref.get("available", False),
                    "market_name": mandi_ref.get("market_name", "Lasalgaon APMC Mandi"),
                    "district": mandi_ref.get("district", "Nashik"),
                    "state": mandi_ref.get("state", "Maharashtra"),
                    "price_date": mandi_ref.get("price_date"),
                    "source": mandi_ref.get("source", "data.gov.in"),
                    "status": mandi_ref.get("status", "unknown"),
                    "is_live": mandi_ref.get("is_live", False),
                    "note": mandi_ref.get("note", ""),
                    "error": mandi_ref.get("error", "")
                }
            },
            "results": {
                "total_images": results["total_images"],
                "total_onions": results["total_onions"],
                "classes": results["classes"],
                "grades": results["grades"],
                "overall_result": results["overall_result"],
                "quality_summary": results["quality_summary"],
                "is_overlapping": results.get("is_overlapping", False),
                "overlapping_pairs": results.get("overlapping_pairs", 0),
                "advisory_notes": results.get("advisory_notes"),
                "annotated_image_url": annotated_url,
                "images": [
                    {
                        "image_order": img["image_order"],
                        "original_filename": img["original_filename"],
                        "annotated_url": img["annotated_url"],
                        "total_onions": img["total_onions"],
                        "classes": img["classes"],
                        "grades": img["grades"]
                    }
                    for img in results["per_image_results"]
                ],
                "detections": results["detections"]
            }
        }), 200

    except (SQLAlchemyError, OSError, ValueError, TypeError) as e:
        db.session.rollback()
        return jsonify({"success": False, "error": f"Failed to record evaluation: {e!s}"}), 500


@officer_bp.route("/evaluate/<int:eval_id>", methods=["GET"])
@login_required
@role_required("officer")
def get_evaluation_draft(eval_id):
    """
    Retrieves an existing evaluation (draft or confirmed) belonging to this officer,
    enabling seamless session recovery after page refresh without losing AI results or evidence.
    """
    user = get_current_user()
    officer = user.officer_profile if user else None
    evaluation = db.session.get(Evaluation, eval_id)
    if not evaluation:
        return jsonify({"success": False, "error": "Evaluation not found."}), 404
    if not officer or evaluation.officer_id != officer.id:
        return jsonify({"success": False, "error": "Access denied."}), 403

    total_onions = evaluation.total_onions or 1
    ga_pct = round((evaluation.grade_a_count / total_onions) * 100, 1)
    urs_pct = round((evaluation.urs_count / total_onions) * 100, 1)
    rej_pct = round((evaluation.rejected_count / total_onions) * 100, 1)

    h_pct = round((evaluation.healthy_count / total_onions) * 100, 1)
    d_pct = round((evaluation.damaged_count / total_onions) * 100, 1)
    r_pct = round((evaluation.rotten_count / total_onions) * 100, 1)
    s_pct = round((evaluation.sprouted_count / total_onions) * 100, 1)

    price_est = PriceEngine.calculate_price_estimation(
        grade_a_pct=ga_pct,
        urs_pct=urs_pct,
        rejected_pct=rej_pct,
        modal_price=evaluation.mandi_modal_price,
        quantity_quintals=evaluation.quantity_quintals or 0.0,
    )
    evidence_summary = evaluate_procurement_evidence_status(evaluation)

    images_payload = []
    for img in evaluation.images:
        img_tot = img.total_onions or 1
        images_payload.append({
            "image_order": img.image_order,
            "original_filename": os.path.basename(img.original_image_path),
            "annotated_url": f"/outputs/{os.path.basename(img.annotated_image_path)}",
            "total_onions": img.total_onions,
            "classes": {
                "Healthy": {"count": img.healthy_count, "percentage": round(img.healthy_count / img_tot * 100, 1)},
                "Damaged": {"count": img.damaged_count, "percentage": round(img.damaged_count / img_tot * 100, 1)},
                "Rotten": {"count": img.rotten_count, "percentage": round(img.rotten_count / img_tot * 100, 1)},
                "Sprouted": {"count": img.sprouted_count, "percentage": round(img.sprouted_count / img_tot * 100, 1)},
                "Uncertain": {"count": img.uncertain_count, "percentage": round(img.uncertain_count / img_tot * 100, 1)},
            },
            "grades": {},
        })

    return jsonify({
        "success": True,
        "evaluation_id": evaluation.id,
        "procurement_id": evaluation.procurement_id or f"OG-HIST-{evaluation.id:04d}",
        "status": evaluation.status,
        "report_id": evaluation.report_id,
        "farmer": evaluation.farmer.to_dict() if evaluation.farmer else None,
        "evidence_summary": evidence_summary,
        "evidence_photos": [ev.to_dict() for ev in evaluation.evidence_photos],
        "price_estimation": {
            **price_est,
            "mandi_info": {
                "available": evaluation.mandi_modal_price is not None,
                "market_name": evaluation.mandi_name or "Lasalgaon APMC Mandi",
                "district": "Nashik",
                "state": "Maharashtra",
                "price_date": evaluation.mandi_price_date,
                "source": evaluation.mandi_api_source or "data.gov.in",
                "status": "cached" if evaluation.mandi_modal_price else "unknown",
                "is_live": False,
            },
        },
        "results": {
            "total_images": evaluation.total_images or 1,
            "total_onions": evaluation.total_onions,
            "classes": {
                "Healthy": {"count": evaluation.healthy_count, "percentage": h_pct},
                "Damaged": {"count": evaluation.damaged_count, "percentage": d_pct},
                "Rotten": {"count": evaluation.rotten_count, "percentage": r_pct},
                "Sprouted": {"count": evaluation.sprouted_count, "percentage": s_pct},
                "Uncertain": {"count": evaluation.uncertain_count, "percentage": round(evaluation.uncertain_count / total_onions * 100, 1)},
            },
            "grades": {
                "Grade A": {"count": evaluation.grade_a_count, "percentage": ga_pct},
                "URS": {"count": evaluation.urs_count, "percentage": urs_pct},
                "Rejected": {"count": evaluation.rejected_count, "percentage": rej_pct},
            },
            "overall_result": evaluation.overall_result,
            "quality_summary": evaluation.quality_summary,
            "is_overlapping": "crowded" in (evaluation.quality_summary or "").lower() or "overlapping" in (evaluation.quality_summary or "").lower(),
            "annotated_image_url": f"/outputs/{os.path.basename(evaluation.annotated_image_path)}" if evaluation.annotated_image_path else "",
            "images": images_payload,
            "detections": [it.to_dict() for it in evaluation.items],
        },
    }), 200


@officer_bp.route("/evaluate/<int:eval_id>/evidence/consent", methods=["POST"])
@login_required
@role_required("officer")
def update_evidence_consent(eval_id):
    """Records farmer privacy notice and consent confirmation before evidence capture."""
    user = get_current_user()
    officer = user.officer_profile if user else None
    evaluation = db.session.get(Evaluation, eval_id)
    if not evaluation:
        return jsonify({"success": False, "error": "Evaluation not found."}), 404
    if not officer or evaluation.officer_id != officer.id:
        return jsonify({"success": False, "error": "Access denied."}), 403
    if evaluation.status == "confirmed":
        return jsonify({"success": False, "error": "Evidence consent is locked after report submission."}), 403

    data = request.get_json(silent=True) or {}
    consent = bool(data.get("consent_confirmed"))
    evaluation.evidence_consent_confirmed = consent
    evaluation.evidence_consent_at = datetime.now(timezone.utc) if consent else None
    ev_status = evaluate_procurement_evidence_status(evaluation)
    evaluation.evidence_verification_status = ev_status["status"]
    db.session.commit()

    record_audit_log(
        action="EVIDENCE_CONSENT_UPDATED",
        entity_type="procurement_evidence",
        entity_id=evaluation.procurement_id or str(evaluation.id),
        details={"evaluation_id": evaluation.id, "consent_confirmed": consent},
        user=user,
    )

    return jsonify({
        "success": True,
        "consent_confirmed": consent,
        "evidence_summary": ev_status,
    }), 200


@officer_bp.route("/evaluate/<int:eval_id>/evidence", methods=["GET"])
@login_required
@role_required("officer")
def list_evaluation_evidence(eval_id):
    """Lists all geo-tagged evidence photographs and verification status for an evaluation."""
    user = get_current_user()
    officer = user.officer_profile if user else None
    evaluation = db.session.get(Evaluation, eval_id)
    if not evaluation:
        return jsonify({"success": False, "error": "Evaluation not found."}), 404
    if not officer or evaluation.officer_id != officer.id:
        return jsonify({"success": False, "error": "Access denied."}), 403

    ev_status = evaluate_procurement_evidence_status(evaluation)
    return jsonify({
        "success": True,
        "evaluation_id": evaluation.id,
        "procurement_id": evaluation.procurement_id,
        "evidence_summary": ev_status,
        "evidence_photos": [ev.to_dict() for ev in evaluation.evidence_photos],
    }), 200


@officer_bp.route("/evaluate/<int:eval_id>/evidence", methods=["POST"])
@login_required
@role_required("officer")
def upload_procurement_evidence(eval_id):
    """
    Captures and stores a live geo-tagged procurement evidence photograph
    showing the farmer with the onion lot, strictly validating:
    - Live camera capture source (no stored gallery images)
    - Valid GPS latitude, longitude, accuracy (meters)
    - Capture timestamp
    - Farmer privacy consent
    - Procurement ID association
    - SHA-256 hash & duplicate check
    """
    user = get_current_user()
    officer = user.officer_profile if user else None
    evaluation = db.session.get(Evaluation, eval_id)
    if not evaluation:
        return jsonify({"success": False, "error": "Evaluation not found."}), 404
    if not officer or evaluation.officer_id != officer.id:
        return jsonify({"success": False, "error": "Access denied. You can only attach evidence to your own evaluations."}), 403
    if evaluation.status == "confirmed":
        return jsonify({"success": False, "error": "Evidence cannot be modified after final report submission."}), 403

    if not evaluation.procurement_id:
        evaluation.procurement_id = generate_procurement_id()

    req_proc_id = str(request.form.get("procurement_id") or "").strip()
    if req_proc_id and req_proc_id != evaluation.procurement_id:
        return jsonify({
            "success": False,
            "error": f"Procurement ID mismatch ({req_proc_id} != {evaluation.procurement_id})."
        }), 400

    consent_raw = str(request.form.get("consent_confirmed") or "").strip().lower()
    consent_confirmed = consent_raw in ("true", "1", "yes", "on") or bool(evaluation.evidence_consent_confirmed)
    if not consent_confirmed:
        return jsonify({
            "success": False,
            "error": "Please inform the farmer and confirm privacy consent before capturing evidence photographs."
        }), 400

    photo_file = request.files.get("photo") or request.files.get("image")
    capture_source = str(request.form.get("capture_source") or "live_camera").strip()
    photo_label = str(request.form.get("photo_label") or "Farmer & Onion Lot Evidence").strip()[:120]

    # 1. Validate GPS coordinates and capture timestamp
    try:
        lat, lon, acc = parse_gps_coordinates(
            request.form.get("latitude"),
            request.form.get("longitude"),
            request.form.get("accuracy_meters"),
        )
        capture_dt = parse_capture_timestamp(request.form.get("capture_timestamp"))
    except ValueError as err:
        return jsonify({"success": False, "error": str(err)}), 400

    # 2. Validate uploaded live camera image
    try:
        raw_bytes, sha256_hex, mime_type, file_ext = validate_uploaded_evidence_image(
            photo_file, capture_source=capture_source
        )
    except ValueError as err:
        return jsonify({"success": False, "error": str(err)}), 400

    # 3. Prevent duplicate photograph submission within the same evaluation
    dup = ProcurementEvidence.query.filter_by(evaluation_id=evaluation.id, sha256_hash=sha256_hex).first()
    if dup:
        return jsonify({
            "success": False,
            "error": f"Duplicate photograph detected (matches {dup.photo_id}). Please capture a distinct photograph."
        }), 409

    # 4. Save securely to storage & record metadata
    photo_id = generate_photo_id()
    try:
        rel_path, abs_path = save_evidence_image_bytes(
            raw_bytes=raw_bytes,
            procurement_id=evaluation.procurement_id,
            photo_id=photo_id,
            file_ext=file_ext,
        )

        if consent_confirmed and not evaluation.evidence_consent_confirmed:
            evaluation.evidence_consent_confirmed = True
            evaluation.evidence_consent_at = datetime.now(timezone.utc)

        ev_record = ProcurementEvidence(
            photo_id=photo_id,
            evaluation_id=evaluation.id,
            procurement_id=evaluation.procurement_id,
            farmer_id=evaluation.farmer_id,
            officer_id=officer.id,
            file_path=rel_path,
            file_name=os.path.basename(abs_path),
            mime_type=mime_type,
            file_size_bytes=len(raw_bytes),
            sha256_hash=sha256_hex,
            latitude=lat,
            longitude=lon,
            accuracy_meters=acc,
            capture_timestamp=capture_dt,
            upload_timestamp=datetime.now(timezone.utc),
            photo_label=photo_label,
            capture_source="live_camera",
            consent_confirmed=True,
            is_locked=False,
        )
        db.session.add(ev_record)
        db.session.flush()
        db.session.expire(evaluation, ["evidence_photos"])

        ev_status = evaluate_procurement_evidence_status(evaluation)
        evaluation.evidence_verification_status = ev_status["status"]

        record_audit_log(
            action="UPLOAD_PROCUREMENT_EVIDENCE",
            entity_type="procurement_evidence",
            entity_id=photo_id,
            details={
                "procurement_id": evaluation.procurement_id,
                "evaluation_id": evaluation.id,
                "farmer_id": evaluation.farmer.farmer_id if evaluation.farmer else None,
                "officer_id": officer.officer_id,
                "latitude": lat,
                "longitude": lon,
                "accuracy_meters": acc,
                "sha256_hash": sha256_hex,
                "photo_label": photo_label,
            },
            user=user,
            commit=False,
        )

        db.session.commit()

        return jsonify({
            "success": True,
            "message": f"Geo-tagged evidence {photo_id} uploaded and verified.",
            "evidence": ev_record.to_dict(),
            "evidence_summary": ev_status,
            "evidence_photos": [ev.to_dict() for ev in evaluation.evidence_photos],
        }), 201
    except (SQLAlchemyError, OSError, ValueError, TypeError) as e:
        db.session.rollback()
        return jsonify({"success": False, "error": f"Failed to store procurement evidence: {e!s}"}), 500


@officer_bp.route("/evaluate/<int:eval_id>/evidence/demo", methods=["POST"])
@login_required
@role_required("officer")
def upload_demo_procurement_evidence(eval_id):
    """
    Presentation / Demo Mode Helper:
    Uploads a demonstration geo-tagged procurement evidence photograph for this evaluation
    when live camera or GPS hardware is unavailable during a presentation.
    Uses browser GPS if supplied, or the procurement center's APMC coordinates.
    """
    user = get_current_user()
    officer = user.officer_profile if user else None
    evaluation = db.session.get(Evaluation, eval_id)
    if not evaluation:
        return jsonify({"success": False, "error": "Evaluation not found."}), 404
    if not officer or evaluation.officer_id != officer.id:
        return jsonify({"success": False, "error": "Access denied."}), 403
    if evaluation.status == "confirmed":
        return jsonify({"success": False, "error": "Evidence cannot be modified after final report submission."}), 403

    if not evaluation.procurement_id:
        evaluation.procurement_id = generate_procurement_id()

    payload = request.get_json(silent=True) or {}
    existing_count = len(evaluation.evidence_photos or [])
    now_utc = datetime.now(timezone.utc)

    # Use the official presentation geo-tagged photo of the farmer & onion lot
    demo_image_path = os.path.join(
        os.path.dirname(Config.STATIC_SAMPLES_FOLDER),
        "images",
        "IMG-20260912-WA0007.jpg",
    )

    try:
        if os.path.isfile(demo_image_path):
            if existing_count == 0:
                with open(demo_image_path, "rb") as f_demo:
                    raw_bytes = f_demo.read()
            else:
                with PILImage.open(demo_image_path) as base_img:
                    img = base_img.convert("RGB")
                    buf = io.BytesIO()
                    img.save(buf, format="JPEG", quality=max(85, 94 - (existing_count % 8)))
                    raw_bytes = buf.getvalue()
        else:
            img = PILImage.new("RGB", (640, 480), color=(22, 101, 52))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=90)
            raw_bytes = buf.getvalue()
    except (OSError, ValueError, TypeError) as e:
        return jsonify({"success": False, "error": f"Failed to prepare demo evidence image: {e!s}"}), 500

    # Use live GPS if provided by browser, otherwise the Lasalgaon APMC coordinates printed on the demo photo
    try:
        if payload.get("latitude") is not None and payload.get("longitude") is not None:
            lat, lon, acc = parse_gps_coordinates(
                payload.get("latitude"),
                payload.get("longitude"),
                payload.get("accuracy_meters") or 15.0,
            )
        else:
            lat, lon, acc = 20.143337, 74.218435, 12.0
    except ValueError:
        lat, lon, acc = 20.143337, 74.218435, 12.0

    sha256_hex = compute_sha256_bytes(raw_bytes)
    photo_id = generate_photo_id()

    demo_labels = [
        "Demo: Farmer standing with onion lot",
        "Demo: Complete onion lot being evaluated",
        "Demo: Farmer & onion lot (alternate angle)",
    ]
    photo_label = demo_labels[existing_count % len(demo_labels)]

    try:
        rel_path, abs_path = save_evidence_image_bytes(
            raw_bytes=raw_bytes,
            procurement_id=evaluation.procurement_id,
            photo_id=photo_id,
            file_ext="jpg",
        )

        evaluation.evidence_consent_confirmed = True
        if not evaluation.evidence_consent_at:
            evaluation.evidence_consent_at = now_utc

        ev_record = ProcurementEvidence(
            photo_id=photo_id,
            evaluation_id=evaluation.id,
            procurement_id=evaluation.procurement_id,
            farmer_id=evaluation.farmer_id,
            officer_id=officer.id,
            file_path=rel_path,
            file_name=os.path.basename(abs_path),
            mime_type="image/jpeg",
            file_size_bytes=len(raw_bytes),
            sha256_hash=sha256_hex,
            latitude=lat,
            longitude=lon,
            accuracy_meters=acc,
            capture_timestamp=now_utc,
            upload_timestamp=now_utc,
            photo_label=photo_label,
            capture_source="live_camera",
            consent_confirmed=True,
            is_locked=False,
        )
        db.session.add(ev_record)
        db.session.flush()
        db.session.expire(evaluation, ["evidence_photos"])

        ev_status = evaluate_procurement_evidence_status(evaluation)
        evaluation.evidence_verification_status = ev_status["status"]

        record_audit_log(
            action="UPLOAD_DEMO_PROCUREMENT_EVIDENCE",
            entity_type="procurement_evidence",
            entity_id=photo_id,
            details={
                "procurement_id": evaluation.procurement_id,
                "evaluation_id": evaluation.id,
                "latitude": lat,
                "longitude": lon,
                "accuracy_meters": acc,
                "sha256_hash": sha256_hex,
                "mode": "presentation_demo",
            },
            user=user,
            commit=False,
        )
        db.session.commit()

        return jsonify({
            "success": True,
            "message": f"Demo geo-tagged evidence {photo_id} uploaded.",
            "evidence": ev_record.to_dict(),
            "evidence_summary": ev_status,
            "evidence_photos": [ev.to_dict() for ev in evaluation.evidence_photos],
        }), 201
    except (SQLAlchemyError, OSError, ValueError, TypeError) as e:
        db.session.rollback()
        return jsonify({"success": False, "error": f"Failed to upload demo evidence: {e!s}"}), 500


@officer_bp.route("/evaluate/<int:eval_id>/evidence/<string:photo_id>", methods=["DELETE"])
@login_required
@role_required("officer")
def delete_procurement_evidence(eval_id, photo_id):
    """Allows officer to retake/remove an evidence photograph BEFORE final report submission."""
    user = get_current_user()
    officer = user.officer_profile if user else None
    evaluation = db.session.get(Evaluation, eval_id)
    if not evaluation:
        return jsonify({"success": False, "error": "Evaluation not found."}), 404
    if not officer or evaluation.officer_id != officer.id:
        return jsonify({"success": False, "error": "Access denied."}), 403
    if evaluation.status == "confirmed":
        return jsonify({"success": False, "error": "Evidence is locked and cannot be deleted after report submission."}), 403

    ev = ProcurementEvidence.query.filter_by(evaluation_id=evaluation.id, photo_id=photo_id).first()
    if not ev:
        return jsonify({"success": False, "error": "Evidence photograph not found."}), 404
    if ev.is_locked:
        return jsonify({"success": False, "error": "Evidence is locked and cannot be removed."}), 403

    try:
        abs_path = ev.get_absolute_path()
        deleted_hash = ev.sha256_hash
        proc_id = ev.procurement_id

        db.session.delete(ev)
        db.session.flush()

        ev_status = evaluate_procurement_evidence_status(evaluation)
        evaluation.evidence_verification_status = ev_status["status"]

        record_audit_log(
            action="DELETE_PROCUREMENT_EVIDENCE",
            entity_type="procurement_evidence",
            entity_id=photo_id,
            details={
                "procurement_id": proc_id,
                "evaluation_id": evaluation.id,
                "sha256_hash": deleted_hash,
                "reason": "Officer removed/retake before report submission",
            },
            user=user,
            commit=False,
        )
        db.session.commit()

        if abs_path and os.path.isfile(abs_path):
            try:
                os.remove(abs_path)
            except OSError:
                pass

        return jsonify({
            "success": True,
            "message": f"Evidence photograph {photo_id} removed.",
            "evidence_summary": ev_status,
            "evidence_photos": [item.to_dict() for item in evaluation.evidence_photos],
        }), 200
    except (SQLAlchemyError, OSError, ValueError, TypeError) as e:
        db.session.rollback()
        return jsonify({"success": False, "error": f"Failed to remove evidence: {e!s}"}), 500


@officer_bp.route("/evaluate/<int:eval_id>/confirm", methods=["POST"])
@login_required
@role_required("officer")
def confirm_evaluation(eval_id):
    """
    Officer reviews and confirms the AI evaluation:
    1. Assigns permanent Report ID (e.g. ONR-2026-000124)
    2. Updates status to 'confirmed'
    3. Generates official PDF report
    4. Records Report in database
    """
    user = get_current_user()
    officer = user.officer_profile if user else None
    evaluation = db.session.get(Evaluation, eval_id)
    if not evaluation:
        return jsonify({"success": False, "error": "Evaluation not found."}), 404
    if not officer or evaluation.officer_id != officer.id:
        return jsonify({"success": False, "error": "Access denied. You can only confirm your own evaluations."}), 403

    if evaluation.status == "confirmed" and evaluation.report_id:
        return jsonify({
            "success": True,
            "message": "Evaluation already confirmed.",
            "report_id": evaluation.report_id,
            "procurement_id": evaluation.procurement_id,
            "pdf_url": f"/reports/download/Onion_Report_{evaluation.report_id}.pdf"
        }), 200

    # Mandatory Step 7 Validation: Geo-tagged procurement evidence must be captured and valid
    evidence_check = evaluate_procurement_evidence_status(evaluation, verify_file_hash=True)
    if not evidence_check["is_valid"]:
        evaluation.evidence_verification_status = evidence_check["status"]
        db.session.commit()
        err_msg = (
            "Procurement evidence is mandatory. Please capture at least one geo-tagged photograph of the farmer with the onion lot before submitting the report."
            if evidence_check["photo_count"] == 0
            else (evidence_check["missing_requirements"][0] if evidence_check["missing_requirements"] else "Procurement evidence verification is incomplete.")
        )
        return jsonify({
            "success": False,
            "error": err_msg,
            "code": "EVIDENCE_REQUIRED",
            "evidence_status": evidence_check["status"],
            "missing_requirements": evidence_check["missing_requirements"],
            "evidence_summary": evidence_check,
        }), 400

    payload = request.get_json(silent=True) or request.form or {}
    quantity_input = payload.get("quantity_quintals")
    if quantity_input is not None:
        try:
            evaluation.quantity_quintals = max(0.0, float(quantity_input))
        except (ValueError, TypeError):
            pass

    modal_input = payload.get("mandi_modal_price")
    if modal_input is not None:
        try:
            m_val = float(modal_input)
            if m_val > 0:
                evaluation.mandi_modal_price = m_val
        except (ValueError, TypeError):
            pass

    if payload.get("mandi_name"):
        evaluation.mandi_name = str(payload.get("mandi_name")).strip()
    if payload.get("mandi_api_source"):
        evaluation.mandi_api_source = str(payload.get("mandi_api_source")).strip()
    if payload.get("mandi_price_date"):
        evaluation.mandi_price_date = str(payload.get("mandi_price_date")).strip()

    # Process Officer Item Overrides / Human Review
    item_overrides = payload.get("item_overrides")
    if item_overrides and isinstance(item_overrides, list):
        override_map = {}
        for it in item_overrides:
            if isinstance(it, dict) and "onion_number" in it and "class_name" in it:
                try:
                    override_map[int(it["onion_number"])] = str(it["class_name"]).strip()
                except (ValueError, TypeError):
                    pass

        if override_map:
            for item in evaluation.items:
                if item.onion_number in override_map:
                    new_c = override_map[item.onion_number]
                    if new_c in Config.QUALITY_CLASSES:
                        item.class_name = new_c

            # Recalculate evaluation-level counts
            h_count = sum(1 for it in evaluation.items if it.class_name == "Healthy")
            d_count = sum(1 for it in evaluation.items if it.class_name == "Damaged")
            r_count = sum(1 for it in evaluation.items if it.class_name == "Rotten")
            s_count = sum(1 for it in evaluation.items if it.class_name == "Sprouted")

            evaluation.healthy_count = h_count
            evaluation.damaged_count = d_count
            evaluation.rotten_count = r_count
            evaluation.sprouted_count = s_count
            evaluation.uncertain_count = sum(1 for it in evaluation.items if it.class_name not in Config.QUALITY_CLASSES)

            evaluation.grade_a_count = h_count
            evaluation.urs_count = d_count
            evaluation.rejected_count = r_count + s_count

            tot_items = len(evaluation.items) or 1
            ga_rate = round((h_count / tot_items) * 100, 1)
            urs_rate = round((d_count / tot_items) * 100, 1)
            if ga_rate >= 75:
                evaluation.overall_result = "Grade A - Premium Quality"
            elif (ga_rate + urs_rate) >= 70:
                evaluation.overall_result = "URS Standard - Commercial Quality"
            else:
                evaluation.overall_result = "High Rejection - Substandard Batch"

            # Update per-image counts in EvaluationImage
            for eval_img in evaluation.images:
                sub_items = [it for it in evaluation.items if (it.image_order or 1) == eval_img.image_order]
                eval_img.healthy_count = sum(1 for it in sub_items if it.class_name == "Healthy")
                eval_img.damaged_count = sum(1 for it in sub_items if it.class_name == "Damaged")
                eval_img.rotten_count = sum(1 for it in sub_items if it.class_name == "Rotten")
                eval_img.sprouted_count = sum(1 for it in sub_items if it.class_name == "Sprouted")
                eval_img.uncertain_count = sum(1 for it in sub_items if it.class_name not in Config.QUALITY_CLASSES)

            # Regenerate quality_summary to match officer-verified counts
            h_pct = round((h_count / tot_items) * 100, 1)
            d_pct = round((d_count / tot_items) * 100, 1)
            r_pct = round((r_count / tot_items) * 100, 1)
            s_pct = round((s_count / tot_items) * 100, 1)
            evaluation.quality_summary = (
                f"The AI system detected {tot_items} onions (Officer-Verified). "
                f"{h_count} onions were classified as Healthy ({h_pct}%), "
                f"{d_count} as Damaged ({d_pct}%), "
                f"{r_count} as Rotten ({r_pct}%) and "
                f"{s_count} as Sprouted ({s_pct}%). "
                f"Based on official procurement grading standards, "
                f"{evaluation.grade_a_count} onions were categorized as Grade A, "
                f"{evaluation.urs_count} as URS and {evaluation.rejected_count} as Rejected."
            )
            if evaluation.uncertain_count:
                u_pct = round((evaluation.uncertain_count / tot_items) * 100, 1)
                evaluation.quality_summary += f" {evaluation.uncertain_count} onions ({u_pct}%) remained Uncertain."

    # Recalculate price estimation to guarantee data consistency
    total_onions = evaluation.total_onions or 1
    ga_pct = round((evaluation.grade_a_count / total_onions) * 100, 1)
    urs_pct = round((evaluation.urs_count / total_onions) * 100, 1)
    rej_pct = round((evaluation.rejected_count / total_onions) * 100, 1)

    urs_multiplier = payload.get("urs_multiplier")
    if urs_multiplier is None:
        urs_multiplier = payload.get("urs_factor")

    price_calc = PriceEngine.calculate_price_estimation(
        grade_a_pct=ga_pct,
        urs_pct=urs_pct,
        rejected_pct=rej_pct,
        modal_price=evaluation.mandi_modal_price,
        quantity_quintals=evaluation.quantity_quintals,
        urs_multiplier=urs_multiplier
    )
    evaluation.quality_score = price_calc["quality_score_pct"]
    evaluation.estimated_price_per_quintal = price_calc["estimated_price_per_quintal"]
    evaluation.total_payout = price_calc["total_payout"]

    language = str(payload.get("language") or "en").lower().strip()
    if language not in ("en", "hi", "mr"):
        language = "en"
    evaluation.report_language = language

    try:
        report_id = generate_report_id()
        if not evaluation.procurement_id:
            evaluation.procurement_id = generate_procurement_id()
        evaluation.report_id = report_id
        evaluation.status = "confirmed"
        evaluation.evaluation_date = datetime.now(timezone.utc)
        evaluation.evidence_verification_status = "Evidence Verified"
        evaluation.evidence_verified_at = datetime.now(timezone.utc)

        for ev_item in evaluation.evidence_photos:
            ev_item.is_locked = True

        # Generate official PDF Report with Price Estimation Table & Geo-Tagged Evidence in selected language
        _pdf_fn, pdf_fp, pdf_size = generate_evaluation_pdf(evaluation, language=language)

        report = Report(
            evaluation_id=evaluation.id,
            pdf_path=pdf_fp,
            file_size_bytes=pdf_size,
            language=language
        )
        db.session.add(report)
        db.session.flush()

        # Automatic Digital Procurement Transaction Record & Audit Trail
        create_transaction_for_evaluation(evaluation, commit=False)

        # Automatic Predictive Inventory Sync
        PredictiveInventoryService.sync_evaluation_to_inventory(evaluation, commit=False)

        record_audit_log(
            action="CONFIRM_EVALUATION",
            entity_type="evaluation",
            entity_id=report_id,
            details={
                "evaluation_id": evaluation.id,
                "procurement_id": evaluation.procurement_id,
                "officer_id": evaluation.officer.officer_id if evaluation.officer else None,
                "farmer_id": evaluation.farmer.farmer_id if evaluation.farmer else None,
                "language": language,
                "total_onions": evaluation.total_onions,
                "grade_a_count": evaluation.grade_a_count,
                "overall_result": evaluation.overall_result,
                "evidence_count": len(evaluation.evidence_photos),
                "evidence_status": evaluation.evidence_verification_status,
                "evidence_photo_ids": [ev.photo_id for ev in evaluation.evidence_photos],
            },
            commit=False
        )

        db.session.commit()

        return jsonify({
            "success": True,
            "message": f"Report {report_id} successfully confirmed and published in {language.upper()}!",
            "report_id": report_id,
            "procurement_id": evaluation.procurement_id,
            "evidence_status": evaluation.evidence_verification_status,
            "language": language,
            "pdf_url": f"/reports/download/Onion_Report_{report_id}.pdf",
            "evaluation": evaluation.to_dict()
        }), 200

    except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError) as e:
        db.session.rollback()
        return jsonify({"success": False, "error": f"Failed to confirm report: {e!s}"}), 500


@officer_bp.route("/evaluate/<int:eval_id>/payout", methods=["POST", "PUT"])
@login_required
@role_required("officer")
def update_payout(eval_id):
    """
    Allows officer to enter or update the procured batch quantity and recalculate payout.
    Automatically regenerates the official PDF report with updated payout.
    """
    user = get_current_user()
    officer = user.officer_profile if user else None
    evaluation = db.session.get(Evaluation, eval_id)
    if not evaluation:
        return jsonify({"success": False, "error": "Evaluation record not found."}), 404
    if not officer or evaluation.officer_id != officer.id:
        return jsonify({"success": False, "error": "Access denied. You can only update your own evaluations."}), 403

    payload = request.get_json(silent=True) or request.form or {}
    quantity_input = payload.get("quantity_quintals")
    if quantity_input is None:
        return jsonify({"success": False, "error": "Quantity in quintals is required."}), 400

    try:
        qty = max(0.0, float(quantity_input))
        evaluation.quantity_quintals = qty
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Invalid quantity provided."}), 400

    # Optional modal price update
    modal_input = payload.get("mandi_modal_price")
    if modal_input is not None:
        try:
            m_val = float(modal_input)
            if m_val > 0:
                evaluation.mandi_modal_price = m_val
        except (ValueError, TypeError):
            pass

    # Recalculate price estimation (preserve custom URS multiplier if previously applied or supplied)
    total_onions = evaluation.total_onions or 1
    ga_pct = round((evaluation.grade_a_count / total_onions) * 100, 1)
    urs_pct = round((evaluation.urs_count / total_onions) * 100, 1)
    rej_pct = round((evaluation.rejected_count / total_onions) * 100, 1)

    urs_multiplier = payload.get("urs_multiplier")
    if urs_multiplier is None:
        urs_multiplier = payload.get("urs_factor")
    if urs_multiplier is None and urs_pct > 0 and evaluation.quality_score is not None:
        inferred = (float(evaluation.quality_score) - ga_pct) / urs_pct
        if 0.0 <= inferred <= 1.0:
            urs_multiplier = round(inferred, 4)

    price_calc = PriceEngine.calculate_price_estimation(
        grade_a_pct=ga_pct,
        urs_pct=urs_pct,
        rejected_pct=rej_pct,
        modal_price=evaluation.mandi_modal_price,
        quantity_quintals=evaluation.quantity_quintals,
        urs_multiplier=urs_multiplier
    )
    evaluation.quality_score = price_calc["quality_score_pct"]
    evaluation.estimated_price_per_quintal = price_calc["estimated_price_per_quintal"]
    evaluation.total_payout = price_calc["total_payout"]

    try:
        # Regenerate PDF report if report exists
        if evaluation.status == "confirmed" and evaluation.report_id:
            rep_lang = evaluation.report_language or (evaluation.report.language if evaluation.report else "en")
            _pdf_fn, pdf_fp, pdf_size = generate_evaluation_pdf(evaluation, language=rep_lang)
            if evaluation.report:
                evaluation.report.pdf_path = pdf_fp
                evaluation.report.file_size_bytes = pdf_size

        # Keep ProcurementTransaction synchronized with updated payout/quantity
        if evaluation.transaction:
            evaluation.transaction.quantity_quintals = evaluation.quantity_quintals or 0.0
            evaluation.transaction.market_price = evaluation.mandi_modal_price
            evaluation.transaction.estimated_rate_per_quintal = evaluation.estimated_price_per_quintal
            evaluation.transaction.total_payout = evaluation.total_payout or 0.0
            if evaluation.report:
                evaluation.transaction.pdf_path = evaluation.report.pdf_path

        # Sync updated physical quantity to Inventory
        PredictiveInventoryService.sync_evaluation_to_inventory(evaluation, commit=False)

        db.session.commit()

        return jsonify({
            "success": True,
            "message": "Batch quantity and payout updated successfully.",
            "evaluation": evaluation.to_dict()
        }), 200
    except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError) as e:
        db.session.rollback()
        return jsonify({"success": False, "error": f"Failed to update payout: {e!s}"}), 500



@officer_bp.route("/reports", methods=["GET"])
@login_required
@role_required("officer")
def get_reports():
    user = get_current_user()
    officer = user.officer_profile if user else None
    if not officer:
        return jsonify({"success": False, "error": "Officer profile not found."}), 404

    search = request.args.get("search", "").strip()
    grade = request.args.get("grade", "").strip()
    lang = request.args.get("language", "").strip() or request.args.get("lang", "").strip()

    query = Evaluation.query.filter_by(status="confirmed", officer_id=officer.id)

    if search:
        query = query.join(FarmerProfile).join(User).filter(
            (Evaluation.report_id.ilike(f"%{search}%")) |
            (FarmerProfile.farmer_id.ilike(f"%{search}%")) |
            (User.name.ilike(f"%{search}%"))
        )

    if lang:
        query = query.filter(Evaluation.report_language == lang)

    if grade:
        if grade == "Grade A":
            query = query.filter(Evaluation.overall_result.ilike("%Grade A%"))
        elif grade == "URS":
            query = query.filter(Evaluation.overall_result.ilike("%URS%"))
        elif grade == "Rejected":
            query = query.filter(Evaluation.overall_result.ilike("%Rejection%"))

    evals = query.order_by(Evaluation.evaluation_date.desc()).all()
    return jsonify({
        "success": True,
        "total": len(evals),
        "reports": [e.to_dict() for e in evals]
    }), 200


# =========================================================================
# PREDICTIVE INVENTORY & DECISION SUPPORT APIS
# =========================================================================
@officer_bp.route("/predictive-inventory", methods=["GET"])
@login_required
@role_required("officer")
def get_predictive_inventory():
    """
    Returns center-level predictive inventory, storage-life analysis,
    demand forecasts (7d, 14d, 30d), and AI-assisted Sell/Store recommendations.
    """
    user = get_current_user()
    officer = user.officer_profile
    if not officer:
        return jsonify({"success": False, "error": "Officer profile not found."}), 404

    center_filter = request.args.get("center", "").strip() or None
    data = PredictiveInventoryService.get_officer_inventory(officer.id, center_filter=center_filter)
    return jsonify(data), 200


@officer_bp.route("/inventory/update-quantity", methods=["POST"])
@login_required
@role_required("officer")
def update_inventory_batch_quantity():
    """
    Allows procurement officer to enter or update verified physical quantity
    for an inventory batch (in kg, quintals, or tonnes).
    Never guesses or invents quantities.
    """
    user = get_current_user()
    officer = user.officer_profile
    if not officer:
        return jsonify({"success": False, "error": "Officer profile not found."}), 404

    payload = request.get_json(silent=True) or {}
    batch_id = payload.get("batch_id")
    quantity = payload.get("quantity")
    unit = payload.get("unit", "kg")

    if not batch_id or quantity is None:
        return jsonify({"success": False, "error": "Batch ID and quantity are required."}), 400

    inv_item = InventoryItem.query.filter_by(batch_id=batch_id).first()
    if inv_item and inv_item.officer_id and inv_item.officer_id != officer.id:
        return jsonify({"success": False, "error": "Access denied. Batch belongs to another procurement center."}), 403
    res = PredictiveInventoryService.update_batch_quantity(batch_id, quantity, unit)
    status_code = 200 if res.get("success") else 400
    return jsonify(res), status_code


@officer_bp.route("/inventory/dispatch", methods=["POST"])
@login_required
@role_required("officer")
def record_inventory_dispatch():
    """
    Records an outbound sale or dispatch of onions from an inventory batch.
    Strictly prevents negative inventory.
    """
    user = get_current_user()
    officer = user.officer_profile
    if not officer:
        return jsonify({"success": False, "error": "Officer profile not found."}), 404

    payload = request.get_json(silent=True) or {}
    batch_id = payload.get("batch_id")
    quantity_kg = payload.get("quantity_kg")
    reason = payload.get("reason", "Outbound sale/dispatch")
    destination = payload.get("destination", "Local Market / Trader")

    if not batch_id or quantity_kg is None:
        return jsonify({"success": False, "error": "Batch ID and quantity_kg are required."}), 400

    inv_item = InventoryItem.query.filter_by(batch_id=batch_id).first()
    if inv_item and inv_item.officer_id and inv_item.officer_id != officer.id:
        return jsonify({"success": False, "error": "Access denied. Batch belongs to another procurement center."}), 403
    res = PredictiveInventoryService.record_dispatch(batch_id, quantity_kg, reason, destination)
    status_code = 200 if res.get("success") else 400
    return jsonify(res), status_code
