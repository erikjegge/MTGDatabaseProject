'''
    Tests cardVision.py on scans whose cardID is already known. Read only: it never writes to
    the database or changes an image.

        python sandboxTesting/visionReadTest.py            100 random imageV3_ cards
        python sandboxTesting/visionReadTest.py -n 5       quick check that the key works

    Writes results.csv, and misses.png with each wrong scan next to the known card and the
    card the model chose (the "known" ID can be the wrong one).
'''
import argparse
import collections
import csv
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pyodbc
import requests
from decouple import config
from PIL import Image, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "ProjectAdministration"))
import cardVision  # noqa: E402

IMAGE_ARCH = "Z:/MTGArchived"


def load_known_cards():
    conn = pyodbc.connect(
        "DRIVER={ODBC Driver 17 for SQL Server};"
        f"SERVER={config('SERVER')};DATABASE={config('DATABASE')};"
        f"UID={config('DB_USERNAME')};PWD={config('DB_PASSWORD')}", readonly=True
    )
    rows = conn.cursor().execute(
        "SELECT pkCard, cardID, filepath FROM [dbo].[tbl_MTGCardLibrary] "
        "WHERE cardID IS NOT NULL AND filepath LIKE 'imageV3[_]%' ORDER BY pkCard"
    ).fetchall()
    conn.close()
    return [tuple(r) for r in rows]


def pick_sample(count, seed):
    rows = load_known_cards()
    random.Random(seed).shuffle(rows)
    sample = []
    for pk, card_id, filepath in rows:
        path = os.path.join(IMAGE_ARCH, "XXX", filepath)
        if os.path.exists(path):
            sample.append((pk, card_id.strip().lower(), path))
        if len(sample) == count:
            break
    return sample


def scryfall_cards(ids):
    """Look up the known cards, 75 per request."""
    found = {}
    ids = sorted(set(ids))
    for i in range(0, len(ids), 75):
        response = requests.post(
            cardVision.SCRYFALL + "/cards/collection", timeout=30,
            json={"identifiers": [{"id": x} for x in ids[i:i + 75]]},
            headers={"User-Agent": "mtg-card-matcher/1.0", "Accept": "application/json"}
        )
        response.raise_for_status()
        found.update({c["id"]: c for c in response.json()["data"]})
        time.sleep(0.5)
    return found


def grade(known, match):
    if match.method.startswith("error"):
        return "error"
    if match.card is None:
        return "no answer"
    if match.card["id"] == known["id"]:
        return "correct"
    if match.card.get("oracle_id") != known.get("oracle_id"):
        return "wrong card"
    if match.card["set"] != known["set"]:
        return "wrong set"
    return "wrong version"


def label(card):
    return f'{card["name"]} | {card["set"].upper()} {card["collector_number"]}' if card else "(none)"


def save_misses(misses, path):
    w, h, text = 300, 418, 34
    sheet = Image.new("RGB", (w * 3, (h + text) * len(misses)), "white")
    draw = ImageDraw.Draw(sheet)
    for i, (scan, known, chosen) in enumerate(misses):
        y = i * (h + text)
        panels = [("scan", scan)]
        for title, card in (("known", known), ("model", chosen)):
            panels.append((f"{title}: {label(card)}",
                           os.path.join(cardVision.REFERENCE_DIR, f'{card["id"]}.png') if card else None))
        for col, (title, image_path) in enumerate(panels):
            draw.text((col * w + 4, y + 10), title[:48], fill="black")
            if image_path and os.path.exists(image_path):
                with Image.open(image_path) as image:
                    sheet.paste(image.convert("RGB").resize((w, h)), (col * w, y + text))
    sheet.save(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("-n", type=int, default=100)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--out", default="Z:/MTGTest/VisionTest")
    args = parser.parse_args()

    if not config("ANTHROPIC_API_KEY", default=""):
        sys.exit("ANTHROPIC_API_KEY is not set. Add it to .env first.")

    sample = pick_sample(args.n, args.seed)
    known = scryfall_cards(card_id for _, card_id, _ in sample)
    missing = [pk for pk, card_id, _ in sample if card_id not in known]
    if missing:
        print(f"Skipping {len(missing)} cards whose ID Scryfall no longer has: {missing}")
    sample = [s for s in sample if s[1] in known]

    started = time.perf_counter()
    with ThreadPoolExecutor(6) as pool:
        matches = list(pool.map(lambda s: cardVision.identify(s[2]), sample))
    elapsed = time.perf_counter() - started

    os.makedirs(args.out, exist_ok=True)
    grades, by_method, misses = collections.Counter(), collections.defaultdict(collections.Counter), []
    with open(os.path.join(args.out, "results.csv"), "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["grade", "pkCard", "known", "model", "method", "candidates", "read_name",
                         "read_set", "read_number", "read_year", "read_symbol", "calls", "cost",
                         "notes", "file"])
        for (pk, card_id, path), m in zip(sample, matches):
            result, truth, r = grade(known[card_id], m), known[card_id], m.reading
            grades[result] += 1
            by_method[m.method.split(":")[0]][result] += 1
            if result != "correct":
                misses.append((path, truth, m.card))
            writer.writerow([result, pk, label(truth), label(m.card), m.method, m.candidates]
                            + ([r.name, r.set_code, r.collector_number, r.copyright_year, r.set_symbol]
                               if r else [""] * 5)
                            + [m.calls, f"{m.cost:.6f}", "; ".join(m.notes), os.path.basename(path)])
    if misses:
        save_misses(misses, os.path.join(args.out, "misses.png"))

    total, cost = len(sample), sum(m.cost for m in matches)
    print(f"\n{total} cards in {elapsed:.0f}s, {sum(m.calls for m in matches)} API calls, ${cost:.4f}")
    for name, count in grades.most_common():
        print(f"  {name:<14}{count:>4}  {count / total:.0%}")
    print("\nBy how it was matched:")
    for method, counts in sorted(by_method.items(), key=lambda kv: -sum(kv[1].values())):
        print(f"  {method:<34}{dict(counts)}")
    print(f"\nDetails in {args.out}")


if __name__ == "__main__":
    main()
