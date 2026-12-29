'''
    This program is designed to read only new cards into the db and populate meta data in the MTG library table only

    Only cards without a cardID are matched. Every match goes to tbl_MTGCardLibraryVerify for
    review, unless Scryfall has exactly one printing of the card, in which case there is nothing
    to choose between and it is saved straight to the library.

    Cards are matched against tbl_MasterCardTable and the images in Z:/MTGCardImages (both filled by
    scryfalltinker.py). Scryfall is only searched when nothing there fits. A paper printing found
    that way is added to both, and digital-only printings are never matched.

        python newCards.py               every card without a cardID that isn't waiting for review
        python newCards.py --limit 25    a random 25 of them (scan reading step only)
        python newCards.py --skip-tried  leave out cards that were already tried on an earlier run
'''
import argparse
import csv
import itertools
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import pyodbc
from decouple import config
from PIL import Image

import cardVision

server = config('SERVER')
database = config('DATABASE')
username = config('DB_USERNAME')
password = config('DB_PASSWORD')
driver = '{ODBC Driver 17 for SQL Server}'

IMAGE_DIR = "Z:/MTGCardImages"
IMAGE_ARCH = "Z:/MTGArchived"
TEST_IMAGE_DIR = "Z:/MTGTest/SetMatchTest"
MODEL_IMAGE_DIR = "Z:/MTGTest/ModelImages"

# One line per card tried. Cards that still have no cardID are tried again on every run, including
# ones whose match was rejected. --skip-tried uses this log to leave them out.
ATTEMPT_LOG = "Z:/MTGTest/cardVisionAttempts.csv"
LOG_COLUMNS = ["time", "pkCard", "outcome", "matchCardID", "match", "method", "read_name",
               "read_set", "read_number", "read_year", "cost", "notes", "file"]

WORKERS = 6
MAX_ERRORS_IN_A_ROW = 10

DB_CONN_STR = f'DRIVER={driver};PORT=1433;SERVER={server};PORT=1443;DATABASE={database};UID={username};PWD={password}'


# -------------------
# DATABASE
# -------------------
def query(sql, *params):
    conn = pyodbc.connect(DB_CONN_STR)
    try:
        return [list(row) for row in conn.cursor().execute(sql, *params).fetchall()]
    finally:
        conn.close()


def execute(sql, *params):
    conn = pyodbc.connect(DB_CONN_STR)
    try:
        conn.cursor().execute(sql, *params)
        conn.commit()
    finally:
        conn.close()


def load_master_table():
    rows = query("SELECT ScryID, CardName, SetCode FROM [dbo].[tbl_MasterCardTable] "
                 "WHERE ScryID IS NOT NULL AND CardName IS NOT NULL AND SetCode IS NOT NULL")
    cardVision.load_catalog(rows)
    print(f'{len(rows)} printings in the master table')


def add_to_master(card):
    """Keep a paper printing found on Scryfall, so it is matched locally next time."""
    if cardVision.in_catalog(card) or card["digital"]:
        return
    execute(
        "INSERT INTO [dbo].[tbl_MasterCardTable] (CardName, ScryID, SetCode) SELECT ?, ?, ? "
        "WHERE NOT EXISTS (SELECT 1 FROM [dbo].[tbl_MasterCardTable] WHERE ScryID = ?)",
        card["name"], card["id"], card["set"].upper(), card["id"]
    )
    cardVision.add_to_catalog(card["id"], card["name"], card["set"])
    print(f'  added to the master table: {describe(card)}')
    try:
        cardVision.save_image(card)
    except Exception as e:      # the match is still good without the image
        print(f'  image not saved [{type(e).__name__}]: {e}')


def save_to_library(pkCard, card):
    execute(
        "UPDATE [dbo].[tbl_MTGCardLibrary] "
        "SET manaCost = ?, color = ?, [type] = ?, [cardID] = ?, cardName = ?, [set] = ? "
        "WHERE pkCard = ?",
        card.get("mana_cost", ""), "".join(card.get("colors", [])), card.get("type_line", ""),
        card["id"], card["name"], card["set"].upper(), pkCard
    )


def save_name(pkCard, name):
    """Replace the OCR name. The set and cardID wait for review."""
    execute("UPDATE [dbo].[tbl_MTGCardLibrary] SET cardName = ? WHERE pkCard = ? AND cardID IS NULL",
            name, pkCard)


def send_to_verify(pkCard, card, scan_path):
    cardImage = save_review_images(scan_path, card)
    execute(
        "INSERT INTO [dbo].[tbl_MTGCardLibraryVerify] (pkCard, matchCardID, cardImage) VALUES (?, ?, ?)",
        pkCard, card["id"] if card else None, cardImage
    )


def find_scan(setCode, filepath):
    """Scans stay in the folder they were scanned into, even after the card's set is filled in."""
    path = os.path.join(IMAGE_ARCH, setCode, filepath or '')
    unsorted = os.path.join(IMAGE_ARCH, 'XXX', filepath or '')
    return unsorted if not os.path.isfile(path) and os.path.isfile(unsorted) else path


# -------------------
# REVIEW IMAGES
# -------------------
def trim_to_card(image):
    """Cut a full-size scan down to the card. Scans around 500x700 are already just the card."""
    width, height = image.size
    if width < 1500:
        return image
    if width > height:      # straight off the camera, never went through CropAndOrient.py
        return image.transpose(Image.ROTATE_90).crop((440, 510, 2350, 3200))
    # CropAndOrient.py leaves a 200px margin around a 1910x2690 card
    return image.crop((int(width * 200 / 2310), int(height * 200 / 3090),
                       int(width * 2110 / 2310), int(height * 2890 / 3090)))


def crop_set_symbol(path):
    with Image.open(path) as opened:
        if opened.width > opened.height and os.path.basename(path).startswith("image_"):
            # older camera rig: the card is sideways, tilted, and not always in the same spot
            upright = opened.convert("L").transpose(Image.ROTATE_90).rotate(7.5, resample=Image.BILINEAR)
            return upright.crop((1900, 2600, 2500, 3250)).resize((200, 217))
        img = trim_to_card(opened).convert("L").resize((512, 512))
    width, height = img.size
    return img.crop((int(width * 0.78), int(height * 0.48), int(width * 0.98), int(height * 0.72)))


def save_review_images(scan_path, card):
    """Save the symbol crops used for review. Returns the file name for the cardImage column.

    copyCorrectPhotos.py reads the set from the part of that name before the first underscore.
    """
    if card is None or not os.path.isfile(scan_path):
        return ''
    os.makedirs(TEST_IMAGE_DIR, exist_ok=True)
    os.makedirs(MODEL_IMAGE_DIR, exist_ok=True)

    scan_name = os.path.basename(scan_path)
    scan_crop = crop_set_symbol(scan_path)
    cardImage = f'{card["set"].upper()}_{scan_name}'
    scan_crop.save(os.path.join(MODEL_IMAGE_DIR, cardImage))

    match_path = os.path.join(IMAGE_DIR, f'{card["id"]}.png')
    if os.path.exists(match_path):
        crop_set_symbol(match_path).save(os.path.join(TEST_IMAGE_DIR, f'{card["id"]}_matched_{scan_name}'))
        scan_crop.save(os.path.join(TEST_IMAGE_DIR, f'{card["id"]}_compare_{scan_name}'))
    return cardImage


# -------------------
# ATTEMPT LOG
# -------------------
def last_outcomes():
    """pkCard -> outcome of its latest line in the attempt log."""
    if not os.path.exists(ATTEMPT_LOG):
        return {}
    with open(ATTEMPT_LOG, newline="", encoding="utf-8") as f:
        return {int(row["pkCard"]): row["outcome"] for row in csv.DictReader(f)}


def log_attempt(pkCard, outcome, match, filepath):
    is_new = not os.path.exists(ATTEMPT_LOG)
    card, r = match.card, match.reading
    with open(ATTEMPT_LOG, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if is_new:
            writer.writerow(LOG_COLUMNS)
        writer.writerow([
            datetime.now().isoformat(timespec="seconds"), pkCard, outcome,
            card["id"] if card else "", describe(card), match.method,
            r.name if r else "", r.set_code if r else "", r.collector_number if r else "",
            r.copyright_year if r else "", f"{match.cost:.6f}", "; ".join(match.notes), filepath
        ])


def describe(card):
    return f'{card["name"]} | {card["set"].upper()} {card["collector_number"]}' if card else "no match"


# -------------------
# STEPS
# -------------------
def store(pkCard, match, scan_path, filepath):
    """Save the only possible printing, or send the match for review."""
    if match.card:
        add_to_master(match.card)
    if match.only_printing:
        save_to_library(pkCard, match.card)
        outcome = "saved"
    else:
        send_to_verify(pkCard, match.card, scan_path)
        if match.card:
            save_name(pkCard, match.card["name"])
        outcome = "verify"
    log_attempt(pkCard, outcome, match, filepath)
    print(f'{pkCard}: {describe(match.card)} [{match.method}] -> {outcome}')
    return outcome


def read_new_cards(limit, tried):
    """1. No ID, and the set or the name is unknown: read the scan."""
    cards = query(
        "SELECT pkCard, [set], filepath "
        "FROM [dbo].[tbl_MTGCardLibrary] c "
        "WHERE [cardID] IS NULL AND ([set] = 'XXX' OR cardName = 'XXX') AND filepath IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM [dbo].[tbl_MTGCardLibraryVerify] v WHERE v.pkCard = c.pkCard) "
        "ORDER BY " + ("NEWID()" if limit else "pkCard")
    )
    waiting = len(cards)
    cards = [c for c in cards if c[0] not in tried]
    print(f'{len(cards)} new cards to read ({waiting - len(cards)} skipped, already tried)')
    if limit:
        cards = cards[:limit]

    counts = {"saved": 0, "verify": 0, "error": 0}
    cost, errors_in_a_row = 0.0, 0
    pool = ThreadPoolExecutor(WORKERS)
    try:
        jobs = {}
        for pkCard, setCode, filepath in cards:
            scan_path = find_scan(setCode, filepath)
            jobs[pool.submit(cardVision.identify, scan_path)] = (pkCard, scan_path, filepath)

        for job in as_completed(jobs):
            pkCard, scan_path, filepath = jobs[job]
            match = job.result()
            cost += match.cost
            if match.method.startswith("error"):
                # not logged as tried, so the next run picks it up again
                counts["error"] += 1
                errors_in_a_row += 1
                print(f'ERROR {match.method} | pkCard={pkCard} file={filepath}')
                if errors_in_a_row >= MAX_ERRORS_IN_A_ROW:
                    raise SystemExit(f'Stopping: {errors_in_a_row} cards in a row failed')
                continue
            errors_in_a_row = 0
            try:
                counts[store(pkCard, match, scan_path, filepath)] += 1
            except Exception as e:
                counts["error"] += 1
                print(f'ERROR [{type(e).__name__}]: {e} | pkCard={pkCard} file={filepath}')
    finally:
        pool.shutdown(cancel_futures=True)
        print(f'{counts["verify"]} sent to verification, {counts["saved"]} saved (only printing), '
              f'{counts["error"]} errors, ${cost:.4f}')


def fill_in_verified_cards():
    """2. Have ID, but the rest is missing or from before the match: fill it in.

    That is every card with set = XXX, plus every card that was sent for review and has an ID now
    (it was approved). Those can already have a set, and it can be the wrong one.
    """
    outcomes = last_outcomes()
    cards = [
        c for c in query(
            "SELECT [cardID], pkCard, [set], filepath FROM [dbo].[tbl_MTGCardLibrary] "
            "WHERE [cardID] IS NOT NULL ORDER BY cardName"
        ) if c[2] == 'XXX' or outcomes.get(c[1]) == "verify"
    ]
    print(f'{len(cards)} approved cards to fill in')
    for cardID, pkCard, setCode, filepath in cards:
        try:
            card = cardVision.scryfall_get(f'/cards/{cardID}', gap=0.12)
            if card is None:
                print(f'ERROR Scryfall has no card {cardID} | pkCard={pkCard}')
                continue
            save_to_library(pkCard, card)
            # logged so the next run doesn't fill it in again
            log_attempt(pkCard, "filled", cardVision.CardMatch(card=card, method="approved"), filepath)
        except Exception as e:
            print(f'ERROR [{type(e).__name__}]: {e} | cardID={cardID} pkCard={pkCard}')


def find_in_set(name, setCode):
    """Look the name up in a known set, trying other word orders if OCR scrambled it.

    Master table first, then Scryfall. None means go by the scan instead.
    """
    words = [w for w in name.split() if len(w) > 2]     # short pieces are OCR noise
    orders = (itertools.permutations(words) if len(words) <= 4 else [words]) if words else []
    candidates = list(dict.fromkeys([name] + [' '.join(o) for o in orders]))

    for candidate in candidates:
        printings = cardVision.local_printings(candidate, setCode.lower())
        if len(printings) > 1:
            return None     # several versions in this set, and only the scan can tell which
        if printings:
            card = cardVision.scryfall_get(f'/cards/{printings[0]["id"]}', gap=0.12)
            if card and not card["digital"]:
                return card
    for candidate in candidates:
        card = cardVision.scryfall_get("/cards/named", {"exact": candidate, "set": setCode.lower()})
        if card:
            if candidate != name:
                print(f'  Name scramble succeeded: "{name}" -> "{candidate}"')
            return None if card["digital"] else card
    return None


def look_up_known_sets(tried):
    """3. No ID, but the name and set are known."""
    for pkCard, setCode, cardName, filepath in query(
        "SELECT pkCard, [set], cardName, filepath "
        "FROM [dbo].[tbl_MTGCardLibrary] c "
        "WHERE [cardID] IS NULL AND [set] <> 'XXX' AND cardName <> 'XXX' "
        "AND NOT EXISTS (SELECT 1 FROM [dbo].[tbl_MTGCardLibraryVerify] v WHERE v.pkCard = c.pkCard) "
        "ORDER BY [set], cardName"
    ):
        if pkCard in tried:
            continue
        try:
            card = find_in_set(cardName, setCode)
            scan_path = find_scan(setCode, filepath)
            if card:
                match = cardVision.CardMatch(card=card, method="name in known set")
                match.only_printing = len(cardVision.printings_of(card["name"])) == 1
            else:
                match = cardVision.identify(scan_path)
                if match.method.startswith("error"):
                    print(f'ERROR {match.method} | card={cardName} set={setCode} pkCard={pkCard}')
                    continue
            store(pkCard, match, scan_path, filepath)
        except Exception as e:
            print(f'ERROR [{type(e).__name__}]: {e} | card={cardName} set={setCode} pkCard={pkCard}')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--skip-tried", action="store_true",
                        help="Leave out cards that were already tried on an earlier run")
    parser.add_argument("--retry", action="store_true", help=argparse.SUPPRESS)     # now the default
    args = parser.parse_args()

    load_master_table()
    tried = set(last_outcomes()) if args.skip_tried else set()
    read_new_cards(args.limit, tried)
    if args.limit:
        return
    print('trying 2nd scenario')
    fill_in_verified_cards()
    print('trying 3rd scenario')
    look_up_known_sets(tried)


if __name__ == '__main__':
    main()
