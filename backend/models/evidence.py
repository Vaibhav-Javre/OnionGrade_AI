import os
from datetime import datetime, timezone

from backend.database.db import db
from config import Config


class ProcurementEvidence(db.Model):
    """
    Stores geo-tagged photographic evidence captured by a procurement officer
    showing the farmer with the evaluated onion lot before final report submission.
    """
    __tablename__ = "procurement_evidence"

    id = db.Column(db.Integer, primary_key=True)
    photo_id = db.Column(db.String(64), unique=True, nullable=False, index=True)
    evaluation_id = db.Column(db.Integer, db.ForeignKey("evaluations.id", ondelete="CASCADE"), nullable=False, index=True)
    procurement_id = db.Column(db.String(50), nullable=False, index=True)
    farmer_id = db.Column(db.Integer, db.ForeignKey("farmer_profiles.id", ondelete="CASCADE"), nullable=False, index=True)
    officer_id = db.Column(db.Integer, db.ForeignKey("officer_profiles.id"), nullable=False, index=True)

    # Storage & File Metadata (file_path is relative to Config.UPLOAD_FOLDER)
    file_path = db.Column(db.String(255), nullable=False)
    file_name = db.Column(db.String(255), nullable=False)
    mime_type = db.Column(db.String(64), nullable=False, default="image/jpeg")
    file_size_bytes = db.Column(db.Integer, default=0, nullable=False)
    sha256_hash = db.Column(db.String(64), nullable=False, index=True)

    # Geo-location & Timestamps
    latitude = db.Column(db.Float, nullable=False)
    longitude = db.Column(db.Float, nullable=False)
    accuracy_meters = db.Column(db.Float, nullable=False)
    capture_timestamp = db.Column(db.DateTime, nullable=False)
    upload_timestamp = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    # Verification & Privacy Metadata
    photo_label = db.Column(db.String(120), nullable=True)
    capture_source = db.Column(db.String(50), default="live_camera", nullable=False)
    consent_confirmed = db.Column(db.Boolean, default=True, nullable=False)
    is_locked = db.Column(db.Boolean, default=False, nullable=False)

    # Relationships
    evaluation = db.relationship("Evaluation", back_populates="evidence_photos")
    farmer = db.relationship("FarmerProfile")
    officer = db.relationship("OfficerProfile")

    def get_absolute_path(self) -> str:
        rel = (self.file_path or "").replace("\\", "/").lstrip("/")
        return os.path.abspath(os.path.join(Config.UPLOAD_FOLDER, rel))

    def file_exists_and_valid(self) -> bool:
        abs_path = self.get_absolute_path()
        return os.path.isfile(abs_path) and os.path.getsize(abs_path) >= Config.EVIDENCE_MIN_FILE_SIZE_BYTES

    def to_dict(self) -> dict:
        cap_iso = None
        cap_fmt = ""
        if self.capture_timestamp:
            dt_cap = self.capture_timestamp
            if dt_cap.tzinfo is None:
                dt_cap = dt_cap.replace(tzinfo=timezone.utc)
            cap_iso = dt_cap.isoformat()
            cap_fmt = dt_cap.strftime("%d/%m/%Y %I:%M:%S %p UTC")

        up_iso = None
        up_fmt = ""
        if self.upload_timestamp:
            dt_up = self.upload_timestamp
            if dt_up.tzinfo is None:
                dt_up = dt_up.replace(tzinfo=timezone.utc)
            up_iso = dt_up.isoformat()
            up_fmt = dt_up.strftime("%d/%m/%Y %I:%M:%S %p UTC")

        return {
            "id": self.id,
            "photo_id": self.photo_id,
            "evaluation_id": self.evaluation_id,
            "procurement_id": self.procurement_id,
            "farmer_id": self.farmer_id,
            "officer_id": self.officer_id,
            "file_path": self.file_path,
            "file_name": self.file_name,
            "image_url": f"/api/evidence/{self.photo_id}/image",
            "mime_type": self.mime_type,
            "file_size_bytes": self.file_size_bytes,
            "sha256_hash": self.sha256_hash,
            "latitude": round(float(self.latitude), 6) if self.latitude is not None else None,
            "longitude": round(float(self.longitude), 6) if self.longitude is not None else None,
            "accuracy_meters": round(float(self.accuracy_meters), 2) if self.accuracy_meters is not None else None,
            "capture_timestamp": cap_iso,
            "capture_timestamp_formatted": cap_fmt,
            "upload_timestamp": up_iso,
            "upload_timestamp_formatted": up_fmt,
            "photo_label": self.photo_label or "Farmer & Onion Lot Evidence",
            "capture_source": self.capture_source,
            "consent_confirmed": bool(self.consent_confirmed),
            "is_locked": bool(self.is_locked),
            "file_available": self.file_exists_and_valid(),
        }

    def __repr__(self):
        return f"<ProcurementEvidence {self.photo_id} ({self.procurement_id})>"
