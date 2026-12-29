'''
    Identifies a scanned MTG card with Claude Haiku instead of the local set-symbol CNN.

      1. read_card()   one API call: the model reads the name, set code, collector number, etc.
      2. find_local()  looks the name up in the local catalog (tbl_MasterCardTable). If several
                       printings fit, a second API call compares the scan with their images in
                       REFERENCE_DIR.
      3. find_on_scryfall()  only if that finds nothing, or the collector number is needed to tell
                       versions apart. Paper printings only.

    Nothing in here touches the database. newCards.py hands over the catalog with load_catalog().

    Needs ANTHROPIC_API_KEY in .env
'''
import base64
import difflib
import functools
import io
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Optional

import anthropic
import requests
from decouple import config
from PIL import Image
from pydantic import BaseModel

MODEL = "claude-haiku-5-5"
EFFORT = "low"
MAX_TOKENS = 4000          # includes the model's thinking
INPUT_PRICE = 0.10 / 1e6   # dollars per token
OUTPUT_PRICE = 0.50 / 1e6

REFERENCE_DIR = "Z:/MTGCardImages"
MAX_LONG_EDGE = 1568       # plenty for the small print, and keeps uploads small
MAX_CANDIDATES = 30
NAME_MATCH = 0.85
# Summer Magic was recalled and almost none exist, but it looks just like Revised (3ED)
IGNORED_SETS = {"sum"}

SCRYFALL = "https://api.scryfall.com"

READ_PROMPT = '''This is a scan of one Magic: The Gathering card. The card may be rotated, shadowed, \
partly cut off at an edge, or surrounded by the scanner hardware. Ignore everything except the card.

Report what is printed on the card:
- name: the card name from the title bar. If letters are cut off or hard to read, use the rest of the \
card to work out the real card name.
- set_code: the 3-5 character code printed in the bottom-left corner next to the language (for \
example "SNC" in "SNC - EN"). Cards from before 2014 have no printed code.
- collector_number: from the bottom of the card, without the set total ("258/281" is "258").
- copyright_year: the last year in the copyright line at the bottom.
- set_symbol: a few words describing the symbol at the right end of the type line, and the set you \
believe it belongs to.
- symbol_set_code: the set code you believe that symbol belongs to.

Use null for anything that is not printed or that you cannot read. Do not fill set_code, \
collector_number or copyright_year from memory: they must be visible in the image.'''

PICK_PROMPT = '''The first image is a scan of a Magic: The Gathering card. The numbered images after it \
are the possible printings of that card. Which printing is the scan?

Compare the set symbol at the right end of the type line first, then the frame style, border colour, \
artwork and the text at the bottom of the card. Ignore the symbol's colour, lighting, and image quality.

Answer with the number of the matching printing, or null if you cannot tell them apart.'''


class CardReading(BaseModel):
    name: Optional[str]
    set_code: Optional[str]
    collector_number: Optional[str]
    copyright_year: Optional[int]
    set_symbol: Optional[str]
    symbol_set_code: Optional[str]


class PrintingChoice(BaseModel):
    choice: Optional[int]


@dataclass
class CardMatch:
    card: Optional[dict]        # Scryfall card object, None if nothing matched
    method: str                 # how it was matched, or why it wasn't
    reading: Optional[CardReading] = None
    only_printing: bool = False # Scryfall has exactly one printing of this card
    candidates: int = 0
    calls: int = 0
    cost: float = 0.0
    notes: list = field(default_factory=list)
    compared: set = field(default_factory=set)  # IDs the scan was compared with, without a winner


# -------------------
# SCRYFALL
# -------------------
_scryfall_lock = threading.Lock()
_scryfall_last = 0.0


def scryfall_get(path, params=None, gap=0.5):
    """GET from Scryfall, one request at a time. Returns None when nothing matches."""
    global _scryfall_last
    with _scryfall_lock:
        for _ in range(3):
            time.sleep(max(0.0, _scryfall_last + gap - time.monotonic()))
            response = requests.get(
                SCRYFALL + path, params=params, timeout=30,
                headers={"User-Agent": "mtg-card-matcher/1.0", "Accept": "application/json"}
            )
            _scryfall_last = time.monotonic()
            if response.status_code != 429:
                break
            print("Rate limited by Scryfall, waiting 65 seconds...")
            time.sleep(65)
    if response.status_code in (400, 404, 422):
        return None
    response.raise_for_status()
    return response.json()


@functools.lru_cache(maxsize=None)
def printings_of(name):
    """Every paper printing of the card with exactly this name."""
    page = scryfall_get("/cards/search", {
        "q": f'!"{name}" game:paper', "unique": "prints", "include_extras": "true"
    })
    cards = []
    while page:
        cards += page["data"]
        page = scryfall_get(page["next_page"].replace(SCRYFALL, "")) if page.get("has_more") else None
    return cards


@functools.lru_cache(maxsize=None)
def set_info():
    """Set code -> name and release date, fetched once per run."""
    return {s["code"]: s for s in scryfall_get("/sets")["data"]}


def image_url(card):
    """Two-faced cards keep their images on the faces, so use the front."""
    for part in [card] + card.get("card_faces", []):
        if part.get("image_uris"):
            return part["image_uris"]["normal"]
    return None


def save_image(card):
    """Download the reference image if it isn't there yet. Returns its path, or None."""
    path = os.path.join(REFERENCE_DIR, f'{card["id"]}.png')
    if os.path.exists(path):
        return path
    url = image_url(card)
    if not url:
        return None
    response = requests.get(url, timeout=30, headers={"User-Agent": "mtg-card-matcher/1.0", "Accept": "*/*"})
    response.raise_for_status()
    # write to another name first, so an interrupted download never looks like a finished image
    partial = f"{path}.{threading.get_ident()}.part"
    with open(partial, "wb") as f:
        f.write(response.content)
    os.replace(partial, path)
    return path


# -------------------
# LOCAL CATALOG
# -------------------
_catalog_ids = set()
_by_name = {}       # full card name -> printings
_by_face = {}       # one face of a two-part name -> printings


def add_to_catalog(card_id, name, set_code):
    card_id = card_id.strip().lower()
    if card_id in _catalog_ids:
        return
    _catalog_ids.add(card_id)
    printing = {"id": card_id, "name": name, "set": set_code.strip().lower()}
    _by_name.setdefault(simplify(name), []).append(printing)
    faces = {simplify(face) for face in name.split(" // ")}
    # art cards are named "X // X" and must not turn up as printings of X
    if len(faces) > 1:
        for face in faces:
            _by_face.setdefault(face, []).append(printing)


def load_catalog(rows):
    """rows: (Scryfall ID, card name, set code) for every printing in tbl_MasterCardTable."""
    for row in rows:
        add_to_catalog(*row)


def in_catalog(card):
    return card["id"].lower() in _catalog_ids


def local_printings(name, set_code=None):
    key = simplify(name)
    printings = (_by_name.get(key) or _by_face.get(key) or []) if key else []
    return [p for p in printings if p["set"] not in IGNORED_SETS and set_code in (None, p["set"])]


# -------------------
# HELPERS
# -------------------
def simplify(text):
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", text.lower())


def names_agree(read_name, card):
    """Compare with the full name and with each face, so 'Fire' matches 'Fire // Ice'."""
    names = [card["name"]] + card["name"].split(" // ") + [card.get("flavor_name", "")]
    target = simplify(read_name)
    return bool(target) and any(
        difflib.SequenceMatcher(None, target, simplify(n)).ratio() >= NAME_MATCH for n in names if n
    )


def is_only_printing(match):
    """True when the name was read exactly, the card was only ever printed once, and nothing
    else read from the scan disagrees with that printing."""
    card, reading = match.card, match.reading
    faces = [card["name"]] + card["name"].split(" // ")
    if simplify(reading.name) not in [simplify(n) for n in faces]:
        return False
    set_code, number = clean_set(reading.set_code), clean_number(reading.collector_number)
    if set_code and set_code != card["set"]:
        return False
    if number and number != card["collector_number"].lower():
        return False
    if len(local_printings(card["name"])) > 1:
        return False
    # ask Scryfall as well: this skips the review, and the catalog could be missing a printing
    printings = printings_of(card["name"])
    return len(printings) == 1 and printings[0]["id"] == card["id"]


def clean_number(number):
    number = (number or "").split("/")[0].strip().lower()
    return number.lstrip("0")


def clean_set(code):
    code = (code or "").strip().lower()
    return code if re.fullmatch(r"[a-z0-9]{3,5}", code) else ""


def image_block(image, quality=92):
    image = image.convert("RGB")
    if max(image.size) > MAX_LONG_EDGE:
        image.thumbnail((MAX_LONG_EDGE, MAX_LONG_EDGE), Image.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=quality)
    return {"type": "image", "source": {
        "type": "base64", "media_type": "image/jpeg",
        "data": base64.standard_b64encode(buffer.getvalue()).decode()
    }}


def reference_block(card):
    path = os.path.join(REFERENCE_DIR, f'{card["id"]}.png')
    if not os.path.exists(path):
        # catalog entries don't have the image address
        full = card if image_url(card) else scryfall_get(f'/cards/{card["id"]}', gap=0.12)
        path = save_image(full) if full else None
        if path is None:
            return None
    with Image.open(path) as image:
        return image_block(image.convert("RGB").resize((366, 510), Image.LANCZOS))


# -------------------
# MODEL CALLS
# -------------------
_client = None
_client_lock = threading.Lock()


def get_client():
    global _client
    with _client_lock:
        if _client is None:
            _client = anthropic.Anthropic(api_key=config("ANTHROPIC_API_KEY"), max_retries=4)
    return _client


def ask(content, output_format, match):
    response = get_client().messages.parse(
        model=MODEL,
        max_tokens=MAX_TOKENS,
        output_config={"effort": EFFORT},
        messages=[{"role": "user", "content": content}],
        output_format=output_format,
    )
    match.calls += 1
    match.cost += (response.usage.input_tokens * INPUT_PRICE
                   + response.usage.output_tokens * OUTPUT_PRICE)
    if response.stop_reason != "end_turn" or response.parsed_output is None:
        raise RuntimeError(f"no usable answer from the model ({response.stop_reason})")
    return response.parsed_output


def read_card(image, match):
    return ask([image_block(image), {"type": "text", "text": READ_PROMPT}], CardReading, match)


def pick_printing(image, candidates, match):
    content = [{"type": "text", "text": "Scan:"}, image_block(image)]
    for i, card in enumerate(candidates, 1):
        reference = reference_block(card)
        if reference is None:
            match.notes.append(f'no reference image for {card["set"]} {card["collector_number"]}')
            continue
        label = f'{i}. {card["set_name"]} ({card["released_at"][:4]})'
        if card.get("border_color"):
            label += f', {card["border_color"]} border'
        content += [{"type": "text", "text": label}, reference]
    content.append({"type": "text", "text": PICK_PROMPT})
    choice = ask(content, PrintingChoice, match).choice
    return candidates[choice - 1] if choice and 1 <= choice <= len(candidates) else None


# -------------------
# MATCHING
# -------------------
def match_card(image, match, pick=pick_printing):
    """Fill in match.card and match.method from match.reading: local catalog first, then Scryfall."""
    if match.reading.name and find_local(match.reading.name, image, match, pick):
        return match
    return find_on_scryfall(image, match, pick)


def find_local(name, image, match, pick):
    """Match against the catalog and the local images. False means Scryfall has to be asked."""
    reading = match.reading
    set_code = clean_set(reading.set_code)
    number = clean_number(reading.collector_number)

    candidates = local_printings(name)
    if not candidates:
        return False
    used = ["local name"]
    if set_code:
        candidates = [c for c in candidates if c["set"] == set_code]
        if not candidates:
            match.notes.append(f"no local printing in {set_code}")
            return False
        used.append("set")

    sets = set_info()
    candidates = [{**c, "set_name": sets[c["set"]]["name"], "released_at": sets[c["set"]]["released_at"]}
                  for c in candidates if c["set"] in sets and not sets[c["set"]]["digital"]]
    year = reading.copyright_year
    kept = [c for c in candidates if year and int(c["released_at"][:4]) in (year, year + 1)]
    if kept and len(kept) < len(candidates):
        candidates = kept
        used.append("year")

    if len(candidates) > 1:
        # The catalog has no collector numbers. A printed one settles it better than the images do.
        if number or len(candidates) > MAX_CANDIDATES:
            return False
        choice = pick(image, candidates, match)
        if choice is None:
            match.compared = {c["id"] for c in candidates}
            return False
        used.append("compare")
    elif candidates:
        choice = candidates[0]
    else:
        return False

    # the catalog has no mana cost, colour or type either, so get the rest of the card by its ID
    card = scryfall_get(f'/cards/{choice["id"]}', gap=0.12)
    if card is None or card["digital"]:
        match.notes.append(f'{choice["id"]} in the catalog is not a paper card on Scryfall')
        return False
    if number and card["collector_number"].lower() != number:
        # most likely another version of the card (borderless, showcase) that isn't in the catalog
        match.notes.append(f'local {card["set"]} is number {card["collector_number"]}, scan says {number}')
        return False
    match.card, match.method, match.candidates = card, "+".join(used), len(candidates)
    return True


def find_on_scryfall(image, match, pick):
    reading = match.reading
    set_code = clean_set(reading.set_code)
    number = clean_number(reading.collector_number)

    # exact printing from the text on the card
    if set_code and number:
        card = scryfall_get(f"/cards/{set_code}/{requests.utils.quote(number, safe='')}", gap=0.12)
        # a digital printing here is a misread code, so carry on to the paper search
        if card and names_agree(reading.name, card) and not card["digital"]:
            match.card, match.method, match.candidates = card, "set+number", 1
            return match
        match.notes.append(f"{set_code} {number} is " + (card["name"] if card else "not a card"))

    if not reading.name:
        match.method = "no name read"
        return match

    named = scryfall_get("/cards/named", {"fuzzy": reading.name})
    if not named:
        match.method = "name not found"
        return match

    # Scryfall may have corrected a misread name, so give the local images another chance
    if simplify(named["name"]) != simplify(reading.name) and find_local(named["name"], image, match, pick):
        return match

    candidates = [c for c in printings_of(named["name"]) if c["set"] not in IGNORED_SETS]
    if not candidates and not named["digital"]:
        candidates = [named]
    if not candidates:
        match.method = "only digital printings"
        return match

    # narrow by whatever was readable, ignoring any clue that would rule out everything
    year = reading.copyright_year
    clues = [
        ("set", set_code, lambda c: c["set"] == set_code),
        ("number", number, lambda c: c["collector_number"].lower() == number),
        # sets often come out the year after the copyright date
        ("year", year, lambda c: int(c["released_at"][:4]) in (year, year + 1)),
    ]
    used = ["name"]
    for label, value, test in clues:
        kept = [c for c in candidates if test(c)] if value else []
        if kept:
            candidates = kept
            used.append(label)

    match.candidates = len(candidates)
    match.method = "+".join(used)
    if len(candidates) == 1:
        match.card = candidates[0]
    elif len(candidates) > MAX_CANDIDATES:
        match.method += ", too many printings"
    elif {c["id"] for c in candidates} <= match.compared:
        match.method += "+compare, could not tell printings apart"
    else:
        match.card = pick(image, candidates, match)
        match.method += "+compare" if match.card else ", could not tell printings apart"
    return match


def identify(path):
    """Read and match one scan. Errors are reported in the result, not raised."""
    match = CardMatch(card=None, method="")
    try:
        with Image.open(path) as opened:
            image = opened.convert("RGB")
        match.reading = read_card(image, match)
        match_card(image, match)
        match.only_printing = bool(match.card) and is_only_printing(match)
        return match
    except anthropic.AuthenticationError:
        raise   # a bad key fails every card, so stop
    except Exception as e:
        match.card = None
        match.method = f"error: {type(e).__name__}: {e}"
        return match
