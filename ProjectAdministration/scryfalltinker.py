'''
    Fills tbl_MasterCardTable with every paper printing on Scryfall, and downloads an image of each
    to Z:/MTGCardImages, named by Scryfall ID. newCards.py matches scans against both.

    Only adds what is missing, so it can be stopped and run again. Digital-only (Arena / Magic
    Online) sets and cards are left out.

        python scryfalltinker.py                  every set
        python scryfalltinker.py --dry-run        only count what is missing
        python scryfalltinker.py --only MH2,MOM   just these sets
        python scryfalltinker.py --start MDD      from this set on, in Scryfall's order (newest first)
'''
import argparse
import os
from collections import Counter

import certifi
import pytds
from decouple import config

import cardVision

DB_SERVER = config('SERVER')
DB_NAME = config('DATABASE')
DB_USER = config('DB_USERNAME')
DB_PASSWORD = config('DB_PASSWORD')

IMAGE_PATH = cardVision.REFERENCE_DIR


def connect():
    return pytds.connect(
        server=DB_SERVER,
        database=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD,
        port=1433,
        cafile=certifi.where(),   # enables TLS
        validate_host=True        # validates certificate
    )


def get_master_cards():
    '''Scryfall ID -> set code, for everything already in the master table.'''
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT [ScryID], [SetCode] FROM [dbo].[tbl_MasterCardTable]")
            return {row[0].strip().lower(): row[1].strip().upper() for row in cursor.fetchall()}


def insert_master_cards(cards):
    sql = """
    INSERT INTO dbo.tbl_MasterCardTable (CardName, ScryID, SetCode)
    SELECT %s, %s, %s
    WHERE NOT EXISTS (
        SELECT 1 FROM dbo.tbl_MasterCardTable WHERE ScryID = %s
    )
    """
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.executemany(sql, [(c['name'], c['id'], c['set'].upper(), c['id']) for c in cards])
        conn.commit()


def get_all_cards_in_set(code):
    '''Every version of every paper card in the set, not just one version of each.'''
    page = cardVision.scryfall_get("/cards/search", {
        "q": f"set:{code}", "unique": "prints", "include_extras": "true", "include_variations": "true"
    })
    cards = []
    while page:
        cards += page["data"]
        more = page.get("has_more")
        page = cardVision.scryfall_get(page["next_page"].replace(cardVision.SCRYFALL, "")) if more else None
    return [c for c in cards if not c["digital"]]


def choose_sets(only, start):
    sets = [s for s in cardVision.scryfall_get("/sets")["data"] if not s["digital"]]
    codes = [s["code"].upper() for s in sets]
    for code in only + ([start] if start else []):
        if code not in codes:
            raise SystemExit(f"{code} is not a paper set on Scryfall")
    if only:
        return [s for s in sets if s["code"].upper() in only]
    return sets[codes.index(start):] if start else sets


def main():
    parser = argparse.ArgumentParser(description='Load paper cards and images from Scryfall.')
    parser.add_argument('--only', default='', help='Comma-separated set codes')
    parser.add_argument('--start', default='', help='Set code to start from')
    parser.add_argument('--dry-run', action='store_true', help='Count what is missing, change nothing')
    args = parser.parse_args()

    sets = choose_sets([c.strip().upper() for c in args.only.split(',') if c.strip()], args.start.strip().upper())
    master = get_master_cards()
    images = {f[:-4].lower() for f in os.listdir(IMAGE_PATH) if f.lower().endswith('.png')}
    in_set = Counter(master.values())
    no_image = Counter(code for card_id, code in master.items() if card_id not in images)

    total_cards = total_images = 0
    failed = []
    for s in sets:
        code = s["code"].upper()
        if in_set[code] >= s["card_count"] and not no_image[code]:
            continue    # nothing missing
        try:
            cards = get_all_cards_in_set(s["code"])
            new_cards = [c for c in cards if c["id"] not in master]
            new_images = [c for c in cards if c["id"] not in images and cardVision.image_url(c)]
            if not new_cards and not new_images:
                continue
            print(f'{s["name"]} = {code}: {len(new_cards)} new cards, {len(new_images)} new images')
            if args.dry_run:
                total_images += len(new_images)
            else:
                if new_cards:
                    insert_master_cards(new_cards)
                for card in new_images:
                    try:
                        cardVision.save_image(card)
                        total_images += 1
                    except Exception as e:
                        failed.append(card["id"])
                        print(f'Error saving image for {card["name"]}: {e}')
            total_cards += len(new_cards)
        except Exception as e:
            failed.append(code)
            print(f'ERROR [{type(e).__name__}] in set {code}: {e}')

    print(f'{"Missing" if args.dry_run else "Added"}: {total_cards} cards, {total_images} images')
    if failed:
        print(f'{len(failed)} failed, run again to retry: {failed[:20]}')


if __name__ == '__main__':
    main()
