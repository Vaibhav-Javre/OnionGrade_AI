import os

from flask import Blueprint, jsonify, send_file

from backend.models.evidence import ProcurementEvidence
from backend.utils.audit_helpers import record_audit_log
from backend.utils.auth_helpers import get_current_user, login_required

evidence_bp = Blueprint("evidence_bp", __name__, url_prefix="/api/evidence")


def _authorize_evidence_access(evidence: ProcurementEvidence, user) -> tuple[bool, tuple | None]:
    """
    Checks RBAC access for viewing a ProcurementEvidence image or metadata.
    - Government / Admin: allowed for all records.
    - Officer: allowed only for evaluations owned by that officer.
    - Farmer: allowed only for their own confirmed evaluations.
    """
    if not user:
        return False, (jsonify({"success": False, "error": "Authentication required."}), 401)

    evaluation = evidence.evaluation
    if not evaluation:
        return False, (jsonify({"success": False, "error": "Associated evaluation not found."}), 404)

    if user.role in ("government", "admin"):
        return True, None

    if user.role == "officer":
        officer = user.officer_profile
        if not officer or officer.status != "APPROVED" or not officer.is_active:
            return False, (jsonify({"success": False, "error": "Officer account not approved."}), 403)
        if evaluation.officer_id != officer.id:
            return False, (jsonify({"success": False, "error": "Access denied. You can only view your own center's evidence."}), 403)
        return True, None

    if user.role == "farmer":
        farmer = user.farmer_profile
        if not farmer or evaluation.farmer_id != farmer.id:
            return False, (jsonify({"success": False, "error": "Access denied. You cannot view another farmer's evidence."}), 403)
        if evaluation.status != "confirmed":
            return False, (jsonify({"success": False, "error": "Evidence is only accessible after report confirmation."}), 403)
        return True, None

    return False, (jsonify({"success": False, "error": "Unauthorized role."}), 403)


@evidence_bp.route("/<string:photo_id>/image", methods=["GET"])
@login_required
def get_evidence_image(photo_id):
    """Securely serves a procurement evidence photograph to authorized users only."""
    user = get_current_user()
    evidence = ProcurementEvidence.query.filter_by(photo_id=photo_id).first()
    if not evidence:
        return jsonify({"success": False, "error": "Evidence photograph not found."}), 404

    allowed, err_resp = _authorize_evidence_access(evidence, user)
    if not allowed:
        return err_resp

    abs_path = evidence.get_absolute_path()
    if not os.path.isfile(abs_path):
        return jsonify({"success": False, "error": "Evidence image file not found on storage."}), 404

    resp = send_file(abs_path, mimetype=evidence.mime_type or "image/jpeg")
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, max-age=300"
    return resp


@evidence_bp.route("/<string:photo_id>", methods=["GET"])
@login_required
def get_evidence_metadata(photo_id):
    """Returns metadata for a single evidence photograph to authorized users."""
    user = get_current_user()
    evidence = ProcurementEvidence.query.filter_by(photo_id=photo_id).first()
    if not evidence:
        return jsonify({"success": False, "error": "Evidence photograph not found."}), 404

    allowed, err_resp = _authorize_evidence_access(evidence, user)
    if not allowed:
        return err_resp

    record_audit_log(
        action="VIEW_PROCUREMENT_EVIDENCE",
        entity_type="procurement_evidence",
        entity_id=evidence.photo_id,
        details={"procurement_id": evidence.procurement_id, "evaluation_id": evidence.evaluation_id},
        user=user,
    )

    return jsonify({"success": True, "evidence": evidence.to_dict()}), 200
