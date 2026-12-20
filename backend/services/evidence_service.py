import hashlib
import io
import math
import os
import re
import uuid
from datetime import datetime, timezone

from PIL import ExifTags
from PIL import Image as PILImage

from backend.database.db import db
from backend.models.evaluation import Evaluation
from backend.models.evidence import ProcurementEvidence
from config import Config

ALLOWED_PIL_FORMATS = {"JPEG", "PNG", "WEBP"}
MIME_BY_FORMAT = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}
EXT_BY_FORMAT = {
    "JPEG": "jpg",
    "PNG": "png",
    "WEBP": "webp",
}


def generate_procurement_id() -> str:
    """Generates a unique Procurement ID like OG-2026-0001."""
    year = datetime.now(timezone.utc).year
    prefix = f"OG-{year}-"
    existing = Evaluation.query.filter(Evaluation.procurement_id.like(f"{prefix}%")).all()
    max_seq = 0
    for ev in existing:
        if ev.procurement_id and ev.procurement_id.startswith(prefix):
            tail = ev.procurement_id[len(prefix):]
            if tail.isdigit():
                max_seq = max(max_seq, int(tail))
    max_id = db.session.query(db.func.max(Evaluation.id)).scalar() or 0
    seq = max(max_seq, max_id, db.session.query(Evaluation).count()) + 1
    while True:
        candidate = f"{prefix}{seq:04d}"
        if not Evaluation.query.filter_by(procurement_id=candidate).first():
            return candidate
        seq += 1


def generate_photo_id() -> str:
    """Generates a unique evidence photograph ID like EVD-2026-A1B2C3D4."""
    year = datetime.now(timezone.utc).year
    while True:
        candidate = f"EVD-{year}-{uuid.uuid4().hex[:8].upper()}"
        if not ProcurementEvidence.query.filter_by(photo_id=candidate).first():
            return candidate


def compute_sha256_bytes(raw_bytes: bytes) -> str:
    return hashlib.sha256(raw_bytes).hexdigest()


def compute_sha256_file(filepath: str) -> str | None:
    if not filepath or not os.path.isfile(filepath):
        return None
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_capture_timestamp(ts_str: str) -> datetime:
    """Parses ISO-8601 client capture timestamp and normalizes to UTC."""
    if not ts_str or not str(ts_str).strip():
        raise ValueError("Capture timestamp is required.")
    raw = str(ts_str).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as err:
        raise ValueError(f"Invalid capture timestamp format: '{ts_str}'.") from err

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)

    now_utc = datetime.now(timezone.utc)
    # Guard against wildly future timestamps (> 1 hour ahead)
    if (dt - now_utc).total_seconds() > 3600:
        raise ValueError("Capture timestamp cannot be in the future.")
    return dt


def parse_gps_coordinates(lat_raw, lon_raw, acc_raw) -> tuple[float, float, float]:
    """Validates GPS latitude, longitude, and accuracy in meters."""
    if lat_raw is None or str(lat_raw).strip() == "":
        raise ValueError("GPS latitude is required. Enable location access and retry.")
    if lon_raw is None or str(lon_raw).strip() == "":
        raise ValueError("GPS longitude is required. Enable location access and retry.")
    if acc_raw is None or str(acc_raw).strip() == "":
        raise ValueError("GPS accuracy (meters) is required.")

    try:
        lat = float(lat_raw)
        lon = float(lon_raw)
        acc = float(acc_raw)
    except (ValueError, TypeError) as err:
        raise ValueError("GPS coordinates and accuracy must be valid numbers.") from err

    if not (math.isfinite(lat) and math.isfinite(lon) and math.isfinite(acc)):
        raise ValueError("GPS coordinates contain invalid non-finite values.")
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
        raise ValueError("GPS coordinates are out of valid geographic bounds.")
    if lat == 0.0 and lon == 0.0:
        raise ValueError("Invalid GPS coordinates (0, 0). Please acquire a real GPS fix.")
    if acc <= 0:
        raise ValueError("GPS accuracy must be greater than 0 meters.")
    if acc > Config.EVIDENCE_MAX_GPS_ACCURACY_METERS:
        raise ValueError(
            f"GPS accuracy insufficient (±{acc:.1f} m). "
            f"Maximum allowed accuracy is {Config.EVIDENCE_MAX_GPS_ACCURACY_METERS:.0f} m. "
            "Please move to an open area or enable high-accuracy GPS and retry."
        )

    return lat, lon, acc


def validate_uploaded_evidence_image(file_storage, capture_source: str = "live_camera") -> tuple[bytes, str, str, str]:
    """
    Validates that an uploaded procurement evidence file is:
    - Captured via live camera (capture_source == 'live_camera')
    - Valid image type and size
    - Not an old previously-stored gallery photo (EXIF DateTimeOriginal check)
    Returns: (raw_bytes, sha256_hex, mime_type, file_ext)
    """
    if (capture_source or "").strip().lower() != "live_camera":
        raise ValueError("Only live camera photographs are allowed. Gallery uploads are disabled.")

    if not file_storage or not file_storage.filename:
        raise ValueError("No photograph file received.")

    ext_part = file_storage.filename.rsplit(".", 1)[-1].lower() if "." in file_storage.filename else ""
    if ext_part and ext_part not in Config.ALLOWED_EXTENSIONS:
        raise ValueError("Invalid image format. Only JPG, JPEG, PNG, and WEBP photographs are allowed.")

    raw_bytes = file_storage.read()
    file_storage.stream.seek(0)

    size = len(raw_bytes)
    if size < Config.EVIDENCE_MIN_FILE_SIZE_BYTES:
        raise ValueError("Captured photograph is empty or corrupted. Please retake the photo.")
    if size > Config.EVIDENCE_MAX_FILE_SIZE_BYTES:
        max_mb = Config.EVIDENCE_MAX_FILE_SIZE_BYTES / (1024 * 1024)
        raise ValueError(f"Photograph exceeds maximum allowed size of {max_mb:.0f} MB.")

    try:
        with PILImage.open(io.BytesIO(raw_bytes)) as img:
            img.verify()
        with PILImage.open(io.BytesIO(raw_bytes)) as img_check:
            fmt = (img_check.format or "").upper()
            if fmt not in ALLOWED_PIL_FORMATS:
                raise ValueError(f"Unsupported image content format '{fmt}'.")

            # Reject previously stored gallery photos if old EXIF DateTimeOriginal metadata is embedded
            exif = img_check.getexif()
            if exif:
                tag_map = {ExifTags.TAGS.get(k, k): v for k, v in exif.items()}
                dt_orig = tag_map.get("DateTimeOriginal") or tag_map.get("DateTimeDigitized")
                if dt_orig and isinstance(dt_orig, str):
                    try:
                        local_tz = datetime.now(timezone.utc).astimezone().tzinfo
                        exif_dt = datetime.strptime(dt_orig.strip(), "%Y:%m:%d %H:%M:%S").replace(tzinfo=local_tz)
                        age_sec = abs((datetime.now(local_tz) - exif_dt).total_seconds())
                        if age_sec > Config.EVIDENCE_EXIF_MAX_AGE_SECONDS:
                            raise ValueError(
                                "Previously stored gallery images are not permitted. "
                                "Please capture a fresh live photograph using the device camera."
                            )
                    except ValueError as ve:
                        if "Previously stored gallery" in str(ve):
                            raise
    except ValueError:
        raise
    except Exception as err:
        raise ValueError(f"Invalid or unreadable photograph file: {err!s}") from err

    sha256_hex = compute_sha256_bytes(raw_bytes)
    mime_type = MIME_BY_FORMAT.get(fmt, "image/jpeg")
    file_ext = EXT_BY_FORMAT.get(fmt, "jpg")
    return raw_bytes, sha256_hex, mime_type, file_ext


def save_evidence_image_bytes(raw_bytes: bytes, procurement_id: str, photo_id: str, file_ext: str) -> tuple[str, str]:
    """
    Stores evidence photo inside uploads/evidence/<procurement_id>/<photo_id>.<ext>.
    Returns: (relative_path_from_upload_folder, absolute_path)
    """
    safe_proc = re.sub(r"[^A-Za-z0-9_-]", "_", procurement_id or "UNASSIGNED")
    target_dir = os.path.join(Config.EVIDENCE_UPLOAD_FOLDER, safe_proc)
    os.makedirs(target_dir, exist_ok=True)

    filename = f"{photo_id}.{file_ext}"
    abs_path = os.path.join(target_dir, filename)
    with open(abs_path, "wb") as f:
        f.write(raw_bytes)

    rel_path = f"evidence/{safe_proc}/{filename}"
    return rel_path, abs_path


def validate_evidence_item(item: ProcurementEvidence, expected_procurement_id: str | None = None, verify_file_hash: bool = False) -> tuple[bool, list[str]]:
    """Validates a single ProcurementEvidence record against all integrity and GPS rules."""
    issues = []

    if item.latitude is None or item.longitude is None:
        issues.append(f"Photo {item.photo_id}: Missing GPS coordinates.")
    else:
        if not (-90.0 <= item.latitude <= 90.0) or not (-180.0 <= item.longitude <= 180.0):
            issues.append(f"Photo {item.photo_id}: GPS coordinates out of range.")
        if item.latitude == 0.0 and item.longitude == 0.0:
            issues.append(f"Photo {item.photo_id}: Invalid null GPS coordinates (0, 0).")

    if item.accuracy_meters is None or item.accuracy_meters <= 0:
        issues.append(f"Photo {item.photo_id}: Missing GPS accuracy.")
    elif item.accuracy_meters > Config.EVIDENCE_MAX_GPS_ACCURACY_METERS:
        issues.append(
            f"Photo {item.photo_id}: GPS accuracy insufficient (±{item.accuracy_meters:.1f}m > "
            f"{Config.EVIDENCE_MAX_GPS_ACCURACY_METERS:.0f}m)."
        )

    if not item.capture_timestamp:
        issues.append(f"Photo {item.photo_id}: Missing capture timestamp.")
    if not item.upload_timestamp:
        issues.append(f"Photo {item.photo_id}: Missing upload timestamp.")

    if expected_procurement_id and item.procurement_id != expected_procurement_id:
        issues.append(
            f"Photo {item.photo_id}: Procurement ID mismatch ({item.procurement_id} != {expected_procurement_id})."
        )

    if not item.consent_confirmed:
        issues.append(f"Photo {item.photo_id}: Farmer consent not recorded.")

    if (item.capture_source or "").lower() != "live_camera":
        issues.append(f"Photo {item.photo_id}: Invalid capture source '{item.capture_source}'.")

    if not item.sha256_hash or len(item.sha256_hash) != 64:
        issues.append(f"Photo {item.photo_id}: Missing SHA-256 integrity hash.")

    if not item.file_exists_and_valid():
        issues.append(f"Photo {item.photo_id}: Evidence image file missing or empty on storage.")
    elif verify_file_hash:
        actual_hash = compute_sha256_file(item.get_absolute_path())
        if actual_hash != item.sha256_hash:
            issues.append(f"Photo {item.photo_id}: File integrity hash mismatch.")

    return len(issues) == 0, issues


def evaluate_procurement_evidence_status(evaluation: Evaluation, verify_file_hash: bool = False) -> dict:
    """
    Computes the real verification status for an Evaluation based on configured validation rules.
    Status is NEVER marked 'Evidence Verified' merely because a photograph exists.
    Returns: 'Evidence Verified', 'Evidence Pending', or 'Evidence Incomplete'.
    """
    photos = list(evaluation.evidence_photos or []) if evaluation else []
    photo_count = len(photos)
    expected_proc_id = evaluation.procurement_id if evaluation else None
    consent_ok = bool(evaluation.evidence_consent_confirmed) if evaluation else False

    if photo_count == 0:
        return {
            "status": "Evidence Pending",
            "is_valid": False,
            "photo_count": 0,
            "valid_photo_count": 0,
            "consent_confirmed": consent_ok,
            "procurement_id": expected_proc_id,
            "missing_requirements": [
                "Procurement evidence is mandatory. Please capture at least one geo-tagged photograph of the farmer with the onion lot before submitting the report."
            ],
            "checks": {
                "has_photos": False,
                "gps_recorded": False,
                "gps_accuracy_valid": False,
                "timestamps_recorded": False,
                "files_and_hashes_valid": False,
                "procurement_id_matched": bool(expected_proc_id),
                "consent_confirmed": consent_ok,
            },
            "primary_location": None,
        }

    all_issues = []
    valid_count = 0
    gps_recorded = True
    gps_accuracy_valid = True
    timestamps_recorded = True
    files_and_hashes_valid = True
    procurement_id_matched = bool(expected_proc_id)

    for item in photos:
        ok, item_issues = validate_evidence_item(
            item,
            expected_procurement_id=expected_proc_id,
            verify_file_hash=verify_file_hash
        )
        if ok:
            valid_count += 1
        else:
            all_issues.extend(item_issues)

        if item.latitude is None or item.longitude is None or (item.latitude == 0 and item.longitude == 0):
            gps_recorded = False
        if item.accuracy_meters is None or item.accuracy_meters <= 0 or item.accuracy_meters > Config.EVIDENCE_MAX_GPS_ACCURACY_METERS:
            gps_accuracy_valid = False
        if not item.capture_timestamp or not item.upload_timestamp:
            timestamps_recorded = False
        if (
            not item.file_exists_and_valid()
            or not item.sha256_hash
            or len(item.sha256_hash) != 64
            or (verify_file_hash and compute_sha256_file(item.get_absolute_path()) != item.sha256_hash)
        ):
            files_and_hashes_valid = False
        if not expected_proc_id or item.procurement_id != expected_proc_id:
            procurement_id_matched = False

    if not consent_ok:
        all_issues.append("Farmer privacy notice and consent must be confirmed.")
    if not expected_proc_id:
        all_issues.append("Unique Procurement ID is missing.")

    is_valid = (
        photo_count >= 1
        and valid_count == photo_count
        and consent_ok
        and bool(expected_proc_id)
        and gps_recorded
        and gps_accuracy_valid
        and timestamps_recorded
        and files_and_hashes_valid
        and procurement_id_matched
    )

    status = "Evidence Verified" if is_valid else "Evidence Incomplete"

    first_valid = next((p for p in photos if p.latitude is not None and p.longitude is not None), None)
    primary_location = None
    if first_valid:
        primary_location = {
            "latitude": round(float(first_valid.latitude), 6),
            "longitude": round(float(first_valid.longitude), 6),
            "accuracy_meters": round(float(first_valid.accuracy_meters), 2) if first_valid.accuracy_meters else None,
        }

    return {
        "status": status,
        "is_valid": is_valid,
        "photo_count": photo_count,
        "valid_photo_count": valid_count,
        "consent_confirmed": consent_ok,
        "procurement_id": expected_proc_id,
        "missing_requirements": all_issues,
        "checks": {
            "has_photos": photo_count >= 1,
            "gps_recorded": gps_recorded,
            "gps_accuracy_valid": gps_accuracy_valid,
            "timestamps_recorded": timestamps_recorded,
            "files_and_hashes_valid": files_and_hashes_valid,
            "procurement_id_matched": procurement_id_matched,
            "consent_confirmed": consent_ok,
        },
        "primary_location": primary_location,
    }
