"""
compare_classification_onnx.py
==============================
Verification script that compares:
A. Direct Ultralytics ONNX inference: YOLO("models/Best_Classification.onnx", task="classify")
B. OnionGrade AI application classifier: OnionClassifier().classify_crop(...)

Tests both methods on identical images and compares:
- Predicted class ID
- Predicted class name
- Confidence score
- All 4 class probabilities (numerical tolerance: < 0.0001)
"""

import os
import glob
import cv2
import numpy as np
from ultralytics import YOLO

from backend.ai.classifier import OnionClassifier
from backend.ai.detector import OnionDetector
from backend.ai.pipeline import extract_smart_onion_crop
from config import Config


def compare_inference():
    print("=" * 80)
    print("COMPARING ONNX INFERENCE: ULTRALYTICS DIRECT vs ONIONGRADE AI CLASSIFIER")
    print("=" * 80)

    model_path = Config.CLASSIFICATION_MODEL_PATH
    print(f"Model path: {model_path}")
    print(f"Model exists: {os.path.exists(model_path)}")

    # 1. Load Method A: Pure Ultralytics
    print("\n[Method A] Initializing pure Ultralytics YOLO(..., task='classify')...")
    ultralytics_model = YOLO(model_path, task="classify")
    print(f"  Names: {ultralytics_model.names}")

    # 2. Load Method B: Application's OnionClassifier
    print("\n[Method B] Initializing application OnionClassifier singleton...")
    OnionClassifier.reset_instance()
    app_classifier = OnionClassifier()
    print(f"  Names: {app_classifier._class_names}")

    # 3. Detect and evaluate on sample images
    detector = OnionDetector()
    samples = sorted(glob.glob("static/samples/*.*"))
    print(f"\nFound {len(samples)} sample images to verify.\n")

    total_comparisons = 0
    identical_matches = 0
    max_prob_diff = 0.0

    for sample_path in samples:
        img_name = os.path.basename(sample_path)
        img = cv2.imread(sample_path)
        if img is None:
            continue

        h, w = img.shape[:2]
        dets = detector.detect(img)
        print(f"--------------------------------------------------------------------------------")
        print(f"File: {img_name} ({w}x{h}) | Detected Onions: {len(dets)}")
        print(f"--------------------------------------------------------------------------------")

        for idx, det in enumerate(dets, start=1):
            box = det["box"]
            det_conf = det["confidence"]
            crop = extract_smart_onion_crop(img, box)

            # Method A prediction
            res_a = ultralytics_model.predict(source=crop, imgsz=app_classifier._input_size, verbose=False)[0]
            top_id_a = int(res_a.probs.top1)
            top_name_a = res_a.names[top_id_a]
            conf_a = float(res_a.probs.top1conf)
            probs_a = res_a.probs.data.cpu().numpy()

            # Method B prediction
            top_name_b, conf_b, prob_dict_b, dbg_b = app_classifier.classify_crop(
                crop,
                orig_dims=(w, h),
                det_conf=det_conf,
                onion_idx=idx
            )
            top_id_b = dbg_b["predicted_class_id"]
            probs_b = np.array([prob_dict_b[ultralytics_model.names[i]] for i in range(len(ultralytics_model.names))])

            # Compute difference between probability vectors
            diff = float(np.max(np.abs(probs_a - probs_b)))
            max_prob_diff = max(max_prob_diff, diff)

            is_match = (top_id_a == top_id_b) and (diff < 1e-4)
            total_comparisons += 1
            if is_match:
                identical_matches += 1

            status = "MATCH (IDENTICAL)" if is_match else f"DIFF ({diff:.6f})"

            print(f"  Onion #{idx} [DetConf: {det_conf:.1%}, Crop: {crop.shape[1]}x{crop.shape[0]}]:")
            print(f"    Method A (Ultralytics) : [{top_id_a}] {top_name_a:8s} ({conf_a:.2%}) | Probs: {np.round(probs_a, 4)}")
            print(f"    Method B (OnionGrade AI): [{top_id_b}] {top_name_b:8s} ({conf_b:.2%}) | Probs: {np.round(probs_b, 4)}")
            print(f"    Status                 : {status} (max diff = {diff:.8f})\n")

    print("=" * 80)
    print(f"VERIFICATION SUMMARY:")
    print(f"  Total onion crops tested : {total_comparisons}")
    print(f"  Identical matches        : {identical_matches} / {total_comparisons} ({identical_matches/total_comparisons*100:.1f}%)")
    print(f"  Maximum probability diff : {max_prob_diff:.8f}")
    print("=" * 80)
    if identical_matches == total_comparisons:
        print("✓ SUCCESS: Method A and Method B produce 100% IDENTICAL predictions!")
    else:
        print("✗ WARNING: Discrepancy observed between Method A and Method B.")


if __name__ == "__main__":
    compare_inference()

