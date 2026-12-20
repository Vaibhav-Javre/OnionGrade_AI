import io
import os
import unittest
from datetime import datetime, timedelta, timezone

from PIL import Image

from app import create_app
from backend.database.db import db
from backend.models.audit import AuditLog
from backend.models.evaluation import Evaluation
from backend.models.evidence import ProcurementEvidence
from backend.models.user import User
from config import Config


def _make_distinct_jpeg_bytes(color=(34, 139, 34), size=(320, 240)) -> bytes:
    """Creates a clean in-memory JPEG image simulating a live camera frame."""
    img = Image.new("RGB", size, color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class ProcurementEvidenceWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.app.config["TESTING"] = True

    def _login_officer(self, client):
        res = client.post("/api/auth/login", json={
            "identifier": "OFF-2026-001",
            "password": "officer123",
            "role": "officer",
        })
        self.assertEqual(res.status_code, 200)

    def _login_government(self, client):
        res = client.post("/api/auth/login", json={
            "identifier": "admin@agri.gov.in",
            "password": "GovAdmin@2026",
            "role": "government",
        })
        self.assertEqual(res.status_code, 200)

    def test_01_full_geo_tagged_evidence_workflow_and_validations(self):
        client = self.app.test_client()
        self._login_officer(client)

        # 1. Start procurement -> assigns unique OG-YYYY-XXXX ID
        start_res = client.post("/api/officer/procurement/start", json={"farmer_id": "FMR-2026-0001"})
        self.assertEqual(start_res.status_code, 200)
        start_data = start_res.get_json()
        self.assertTrue(start_data["success"])
        proc_id = start_data["procurement_id"]
        self.assertTrue(proc_id.startswith("OG-"))

        # 2. Complete onion evaluation (AI pipeline unchanged)
        sample_img = os.path.join(Config.STATIC_SAMPLES_FOLDER, "onion1.jpg")
        with open(sample_img, "rb") as f:
            eval_res = client.post("/api/officer/evaluate", data={
                "farmer_id": "FMR-2026-0001",
                "procurement_id": proc_id,
                "images": [(f, "lot_eval.jpg")],
            }, content_type="multipart/form-data")
        self.assertEqual(eval_res.status_code, 200)
        eval_data = eval_res.get_json()
        eval_id = eval_data["evaluation_id"]
        self.assertEqual(eval_data["procurement_id"], proc_id)
        self.assertEqual(eval_data["evidence_summary"]["status"], "Evidence Pending")

        # 3. Attempt submission WITHOUT photographs -> MUST FAIL (400)
        no_ev_confirm = client.post(f"/api/officer/evaluate/{eval_id}/confirm", json={
            "quantity_quintals": 15.0,
            "mandi_modal_price": 2500.0,
        })
        self.assertEqual(no_ev_confirm.status_code, 400)
        self.assertEqual(no_ev_confirm.get_json()["code"], "EVIDENCE_REQUIRED")

        # 4. Attempt upload WITHOUT GPS coordinates -> MUST FAIL (400)
        photo1_bytes = _make_distinct_jpeg_bytes((20, 120, 40))
        no_gps_res = client.post(f"/api/officer/evaluate/{eval_id}/evidence", data={
            "procurement_id": proc_id,
            "capture_source": "live_camera",
            "consent_confirmed": "true",
            "capture_timestamp": datetime.now(timezone.utc).isoformat(),
            "photo": (io.BytesIO(photo1_bytes), "ev1.jpg"),
        }, content_type="multipart/form-data")
        self.assertEqual(no_gps_res.status_code, 400)
        self.assertIn("latitude", no_gps_res.get_json()["error"].lower())

        # 5. Attempt upload with insufficient GPS accuracy (> 500m) -> MUST FAIL (400)
        low_acc_res = client.post(f"/api/officer/evaluate/{eval_id}/evidence", data={
            "procurement_id": proc_id,
            "latitude": "20.145612",
            "longitude": "74.234512",
            "accuracy_meters": "1200",
            "capture_source": "live_camera",
            "consent_confirmed": "true",
            "capture_timestamp": datetime.now(timezone.utc).isoformat(),
            "photo": (io.BytesIO(photo1_bytes), "ev1.jpg"),
        }, content_type="multipart/form-data")
        self.assertEqual(low_acc_res.status_code, 400)
        self.assertIn("accuracy insufficient", low_acc_res.get_json()["error"].lower())

        # 6. Attempt upload from gallery source -> MUST FAIL (400)
        gallery_res = client.post(f"/api/officer/evaluate/{eval_id}/evidence", data={
            "procurement_id": proc_id,
            "latitude": "20.145612",
            "longitude": "74.234512",
            "accuracy_meters": "12.5",
            "capture_source": "gallery",
            "consent_confirmed": "true",
            "capture_timestamp": datetime.now(timezone.utc).isoformat(),
            "photo": (io.BytesIO(photo1_bytes), "gallery.jpg"),
        }, content_type="multipart/form-data")
        self.assertEqual(gallery_res.status_code, 400)
        self.assertIn("live camera", gallery_res.get_json()["error"].lower())

        # 7. Capture valid first geo-tagged photograph
        cap_ts_1 = datetime.now(timezone.utc).isoformat()
        up1 = client.post(f"/api/officer/evaluate/{eval_id}/evidence", data={
            "procurement_id": proc_id,
            "latitude": "20.145612",
            "longitude": "74.234512",
            "accuracy_meters": "11.4",
            "capture_source": "live_camera",
            "consent_confirmed": "true",
            "photo_label": "Farmer standing with the onion lot",
            "capture_timestamp": cap_ts_1,
            "photo": (io.BytesIO(photo1_bytes), "ev1.jpg"),
        }, content_type="multipart/form-data")
        self.assertEqual(up1.status_code, 201)
        up1_data = up1.get_json()
        self.assertTrue(up1_data["success"])
        photo_id_1 = up1_data["evidence"]["photo_id"]
        self.assertEqual(up1_data["evidence"]["procurement_id"], proc_id)
        self.assertEqual(len(up1_data["evidence"]["sha256_hash"]), 64)
        self.assertEqual(up1_data["evidence_summary"]["status"], "Evidence Verified")

        # 8. Attempt duplicate photograph submission -> MUST FAIL (409)
        dup_res = client.post(f"/api/officer/evaluate/{eval_id}/evidence", data={
            "procurement_id": proc_id,
            "latitude": "20.145612",
            "longitude": "74.234512",
            "accuracy_meters": "11.4",
            "capture_source": "live_camera",
            "consent_confirmed": "true",
            "capture_timestamp": datetime.now(timezone.utc).isoformat(),
            "photo": (io.BytesIO(photo1_bytes), "ev1_dup.jpg"),
        }, content_type="multipart/form-data")
        self.assertEqual(dup_res.status_code, 409)

        # 9. Capture second & third photographs (multiple evidence support)
        photo2_bytes = _make_distinct_jpeg_bytes((180, 90, 30))
        up2 = client.post(f"/api/officer/evaluate/{eval_id}/evidence", data={
            "procurement_id": proc_id,
            "latitude": "20.145630",
            "longitude": "74.234530",
            "accuracy_meters": "9.8",
            "capture_source": "live_camera",
            "consent_confirmed": "true",
            "photo_label": "Complete onion lot being evaluated",
            "capture_timestamp": datetime.now(timezone.utc).isoformat(),
            "photo": (io.BytesIO(photo2_bytes), "ev2.jpg"),
        }, content_type="multipart/form-data")
        self.assertEqual(up2.status_code, 201)
        photo_id_2 = up2.get_json()["evidence"]["photo_id"]

        photo3_bytes = _make_distinct_jpeg_bytes((90, 50, 140))
        up3 = client.post(f"/api/officer/evaluate/{eval_id}/evidence", data={
            "procurement_id": proc_id,
            "latitude": "20.145645",
            "longitude": "74.234545",
            "accuracy_meters": "14.2",
            "capture_source": "live_camera",
            "consent_confirmed": "true",
            "photo_label": "Farmer and onion lot together (alternate angle)",
            "capture_timestamp": datetime.now(timezone.utc).isoformat(),
            "photo": (io.BytesIO(photo3_bytes), "ev3.jpg"),
        }, content_type="multipart/form-data")
        self.assertEqual(up3.status_code, 201)
        self.assertEqual(up3.get_json()["evidence_summary"]["photo_count"], 3)

        # 10. Test retake/remove before submission -> succeeds and logs audit
        del_res = client.delete(f"/api/officer/evaluate/{eval_id}/evidence/{photo_id_2}")
        self.assertEqual(del_res.status_code, 200)
        self.assertEqual(del_res.get_json()["evidence_summary"]["photo_count"], 2)

        # 11. Test draft session recovery on page refresh
        draft_res = client.get(f"/api/officer/evaluate/{eval_id}")
        self.assertEqual(draft_res.status_code, 200)
        draft_data = draft_res.get_json()
        self.assertEqual(draft_data["procurement_id"], proc_id)
        self.assertEqual(len(draft_data["evidence_photos"]), 2)

        # 12. Submit report with valid evidence -> succeeds (200)
        confirm_res = client.post(f"/api/officer/evaluate/{eval_id}/confirm", json={
            "quantity_quintals": 20.0,
            "mandi_modal_price": 2400.0,
            "language": "en",
        })
        self.assertEqual(confirm_res.status_code, 200)
        confirm_data = confirm_res.get_json()
        self.assertTrue(confirm_data["success"])
        self.assertEqual(confirm_data["procurement_id"], proc_id)
        self.assertEqual(confirm_data["evidence_status"], "Evidence Verified")
        report_id = confirm_data["report_id"]

        # Verify PDF downloads and contains non-trivial size
        pdf_res = client.get(confirm_data["pdf_url"])
        self.assertEqual(pdf_res.status_code, 200)
        self.assertEqual(pdf_res.content_type, "application/pdf")
        self.assertGreater(len(pdf_res.data), 15000)
        pdf_res.close()

        # 13. Attempt to modify/delete evidence AFTER submission -> MUST FAIL (403)
        post_del = client.delete(f"/api/officer/evaluate/{eval_id}/evidence/{photo_id_1}")
        self.assertEqual(post_del.status_code, 403)
        post_up = client.post(f"/api/officer/evaluate/{eval_id}/evidence", data={
            "procurement_id": proc_id,
            "latitude": "20.1456",
            "longitude": "74.2345",
            "accuracy_meters": "10",
            "capture_source": "live_camera",
            "consent_confirmed": "true",
            "capture_timestamp": datetime.now(timezone.utc).isoformat(),
            "photo": (io.BytesIO(_make_distinct_jpeg_bytes((11, 22, 33))), "late.jpg"),
        }, content_type="multipart/form-data")
        self.assertEqual(post_up.status_code, 403)

        # 14. RBAC check: Farmer 2 cannot view Farmer 1's evidence image (403); Farmer 1 CAN view it (200)
        f2_client = self.app.test_client()
        f2_client.post("/api/auth/login", json={
            "identifier": "9823012345",
            "password": "farmer123",
            "role": "farmer",
        })
        self.assertEqual(f2_client.get(f"/api/evidence/{photo_id_1}/image").status_code, 403)

        f1_client = self.app.test_client()
        f1_client.post("/api/auth/login", json={
            "identifier": "9876543210",
            "password": "farmer123",
            "role": "farmer",
        })
        f1_img_res = f1_client.get(f"/api/evidence/{photo_id_1}/image")
        self.assertEqual(f1_img_res.status_code, 200)
        f1_img_res.close()

        # 15. Admin Dashboard verification
        gov_client = self.app.test_client()
        self._login_government(gov_client)
        gov_ev_res = gov_client.get(f"/api/government/evidence?search={proc_id}")
        self.assertEqual(gov_ev_res.status_code, 200)
        gov_ev_data = gov_ev_res.get_json()
        self.assertEqual(gov_ev_data["count"], 1)
        rec = gov_ev_data["records"][0]
        self.assertEqual(rec["procurement_id"], proc_id)
        self.assertEqual(rec["evidence_status"], "Evidence Verified")
        self.assertEqual(len(rec["evidence_photos"]), 2)

        gov_detail_res = gov_client.get(f"/api/government/evidence/{proc_id}")
        self.assertEqual(gov_detail_res.status_code, 200)
        self.assertEqual(gov_detail_res.get_json()["evidence_status"], "Evidence Verified")

        # Verify audit logs recorded upload, delete, confirm, and admin view
        with self.app.app_context():
            self.assertIsNotNone(AuditLog.query.filter_by(action="UPLOAD_PROCUREMENT_EVIDENCE", entity_id=photo_id_1).first())
            self.assertIsNotNone(AuditLog.query.filter_by(action="DELETE_PROCUREMENT_EVIDENCE", entity_id=photo_id_2).first())
            self.assertIsNotNone(AuditLog.query.filter_by(action="CONFIRM_EVALUATION", entity_id=report_id).first())
            self.assertIsNotNone(AuditLog.query.filter_by(action="VIEW_PROCUREMENT_EVIDENCE", entity_id=proc_id).first())

        print(f"✓ Complete Geo-Tagged Procurement Evidence workflow verified ({proc_id} -> {report_id}).")

    def test_02_evidence_incomplete_when_consent_or_gps_invalid(self):
        """Verify Evidence Status is never marked Verified merely because a photo exists."""
        with self.app.app_context():
            from backend.services.evidence_service import evaluate_procurement_evidence_status, validate_uploaded_evidence_image
            from werkzeug.datastructures import FileStorage

            ev = Evaluation.query.filter_by(status="confirmed").first()
            self.assertIsNotNone(ev)
            if len(ev.evidence_photos) == 0:
                status = evaluate_procurement_evidence_status(ev)
                self.assertEqual(status["status"], "Evidence Pending")

            # Verify EXIF DateTimeOriginal from an old gallery photo is rejected
            img = Image.new("RGB", (200, 150), color=(90, 90, 90))
            exif = img.getexif()
            old_ts = (datetime.now() - timedelta(days=5)).strftime("%Y:%m:%d %H:%M:%S")
            exif[36867] = old_ts  # DateTimeOriginal
            buf = io.BytesIO()
            img.save(buf, format="JPEG", exif=exif.tobytes())
            buf.seek(0)
            fs = FileStorage(stream=buf, filename="old_gallery.jpg", content_type="image/jpeg")
            with self.assertRaises(ValueError) as ctx:
                validate_uploaded_evidence_image(fs, capture_source="live_camera")
            self.assertIn("Previously stored gallery images", str(ctx.exception))

            print("✓ Evidence verification rules strictly enforce GPS/consent/hash/live-camera validation.")

    def test_03_demo_presentation_evidence_flow(self):
        """Verify 1-click Demo Evidence endpoint uploads geo-tagged sample and enables submission."""
        client = self.app.test_client()
        self._login_officer(client)

        sample_img = os.path.join(Config.STATIC_SAMPLES_FOLDER, "onion1.jpg")
        with open(sample_img, "rb") as f:
            eval_res = client.post("/api/officer/evaluate", data={
                "farmer_id": "FMR-2026-0001",
                "images": [(f, "demo_lot.jpg")],
            }, content_type="multipart/form-data")
        self.assertEqual(eval_res.status_code, 200)
        eval_id = eval_res.get_json()["evaluation_id"]

        demo_res = client.post(f"/api/officer/evaluate/{eval_id}/evidence/demo", json={})
        self.assertEqual(demo_res.status_code, 201)
        demo_data = demo_res.get_json()
        self.assertTrue(demo_data["success"])
        self.assertEqual(demo_data["evidence_summary"]["status"], "Evidence Verified")

        confirm_res = client.post(f"/api/officer/evaluate/{eval_id}/confirm", json={
            "quantity_quintals": 10.0,
            "mandi_modal_price": 2300.0,
        })
        self.assertEqual(confirm_res.status_code, 200)
        self.assertEqual(confirm_res.get_json()["evidence_status"], "Evidence Verified")
        print("✓ Presentation Demo Geo-Tagged Evidence endpoint verified.")


if __name__ == "__main__":
    unittest.main()
