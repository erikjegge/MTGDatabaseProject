# cropping and orenting pictures

import cv2
import os

INPUT_DIR = "Z:/MTGImages/XXX"
#OUTPUT_DIR = "Z:/MTGTest"

#os.makedirs(OUTPUT_DIR, exist_ok=True)

# only files from the scanner that needs cropping start with this -- everything else is left alone
CROP_PREFIX = "imageV3_"

# 🔧 Tune these once
ROTATE = True

# The card sits at about y 510-3200, x 440-2350. Keep 200px around it, because cards that sit
# off-centre were losing the edge of their name and set code.
# newCards.py (trim_to_card) relies on this margin.
CROP = {
    "y1": 310,
    "y2": 3400,
    "x1": 240,
    "x2": 2550
}

def rotate_image(image, angle):
    (h, w) = image.shape[:2]
    center = (w // 2, h // 2)

    matrix = cv2.getRotationMatrix2D(center, angle, 1.0)
    rotated = cv2.warpAffine(image, matrix, (w, h))

    return rotated

def process_image(path, output_path):
    img = cv2.imread(path)

    if img is None:
        print(f"Failed to load {path}")
        return

    # only raw camera frames (sideways, 4056x3040) -- cropping an already cropped file ruins it
    h, w = img.shape[:2]
    if w <= h or w < CROP["y2"] or h < CROP["x2"]:
        print(f"Already cropped, skipping {path}")
        return

    # 1. Rotate (fix orientation)
    if ROTATE:
        img = cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)

        img = rotate_image(img, -0.5)  # tweak this value

    # 2. Crop
    cropped = img[CROP["y1"]:CROP["y2"], CROP["x1"]:CROP["x2"]]

    # Save at full resolution -- the small print is what identifies the card
    cv2.imwrite(output_path, cropped)


for filename in os.listdir(INPUT_DIR):
    if filename.startswith(CROP_PREFIX) and filename.lower().endswith((".jpg", ".jpeg", ".png")):
        input_path = os.path.join(INPUT_DIR, filename)
        #output_path = os.path.join(OUTPUT_DIR, filename)

        process_image(input_path, input_path)

print("Done!")