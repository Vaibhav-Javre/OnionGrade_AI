import os
import glob
import cv2
from backend.ai.detector import OnionDetector
from backend.ai.classifier import OnionClassifier
from backend.ai.pipeline import extract_smart_onion_crop

detector = OnionDetector()
classifier = OnionClassifier()

for s in glob.glob('static/samples/*.*'):
    img = cv2.imread(s)
    if img is None:
        continue
    dets = detector.detect(img)
    crops = [extract_smart_onion_crop(img, d['box'], total_onions=len(dets)) for d in dets]
    res = classifier.classify_batch(crops)
    print(f"=== File: {os.path.basename(s)} (Detected: {len(dets)}) ===")
    for idx, (det, (cname, conf, probs)) in enumerate(zip(dets, res)):
        probs_formatted = {k: round(v, 3) for k, v in probs.items()}
        print(f"  Onion #{idx+1} box={det['box']}: {cname} ({conf:.1%}) -> {probs_formatted}")

