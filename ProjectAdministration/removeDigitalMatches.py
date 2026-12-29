'''
    Finds cards in tbl_MTGCardLibrary matched to a digital-only printing (Arena / MTGO),
    which a scanned paper card can never be, and removes those matches.

    Usage:
        python removeDigitalMatches.py                  # write the list, change nothing
        python removeDigitalMatches.py --reset          # dry run: show what would change
        python removeDigitalMatches.py --reset --apply  # clear the wrong match, keep the card
        python removeDigitalMatches.py --delete --apply # delete the card rows entirely

    --reset keeps each card's row, box, foil flag and scan, and clears what came from the
    wrong match, so newCards.py identifies it again from the scan.
    --delete removes the row. The physical card is then no longer tracked in any box.

    Both work from the list file, so delete lines from it to leave cards alone. Both also
    remove the digital printings' price history once no library card uses it. Sold cards
    are skipped unless --include-sold is given. Everything changed is backed up to CSV first,
    and it all happens in one transaction.
'''
import argparse
import csv
import os
import time
from datetime import datetime

import pyodbc
import requests
from decouple import config

OUTPUT_DIR = r'C:\Users\erikj\OneDrive\Desktop\TCG'
LIST_FILE = os.path.join(OUTPUT_DIR, 'DigitalOnlyMatches.csv')
IMAGE_ARCH = 'Z:/MTGArchived'
HEADERS = {'User-Agent': 'CardDataLoader/1.0', 'Accept': '*/*'}
LIST_COLUMNS = ['pkCard', 'cardName', 'digitalSet', 'digitalSetName', 'platform', 'boxCode',
                'subBoxCode', 'isFoil', 'sold', 'scan', 'cardID']

LIBRARY = '[dbo].[tbl_MTGCardLibrary]'
PRICE_TABLES = ['[dbo].[tbl_MTGPriceHistory]', '[dbo].[tbl_MTGWHPriceHistory]']


def get_connection():
    return pyodbc.connect(
        f"DRIVER={{ODBC Driver 17 for SQL Server}};PORT=1433;SERVER={config('SERVER')};PORT=1443;"
        f"DATABASE={config('DATABASE')};UID={config('DB_USERNAME')};PWD={config('DB_PASSWORD')}"
    )


def fetch_digital_printings():
    '''Scryfall ID -> card, for every printing that only exists digitally.'''
    cards, total = {}, 0
    url = 'https://api.scryfall.com/cards/search'
    params = {'q': 'is:digital', 'unique': 'prints', 'include_extras': 'true', 'include_variations': 'true'}
    while url:
        response = requests.get(url, params=params, headers=HEADERS, timeout=30)
        if response.status_code == 429:
            print('Rate limited by Scryfall, waiting 65 seconds...')
            time.sleep(65)
            continue
        response.raise_for_status()
        page = response.json()
        total = page['total_cards']
        cards.update((c['id'], c) for c in page['data'])
        url, params = page.get('next_page'), None
        time.sleep(0.5)
    if len(cards) != total:
        raise SystemExit(f'Scryfall returned {len(cards)} of {total} digital printings, try again')
    return cards


def find_scan(set_code, filepath):
    '''Returns (folder, path). Older scans sit in the folder named in the file: image_ZNR_....jpg'''
    if filepath:
        named = filepath.split('_')[1] if filepath.count('_') >= 2 else 'XXX'
        for folder in dict.fromkeys(['XXX', named, set_code or 'XXX']):
            path = f'{IMAGE_ARCH}/{folder}/{filepath}'
            if os.path.isfile(path):
                return folder, path
    return None, ''


def build_list(conn):
    digital = fetch_digital_printings()
    rows = conn.cursor().execute(
        f'SELECT pkCard, LOWER(LTRIM(RTRIM(cardID))) AS cardID, [set], filepath, boxCode, subBoxCode, '
        f'isFoil, soldDate FROM {LIBRARY} WHERE cardID IS NOT NULL ORDER BY boxCode, pkCard'
    ).fetchall()
    found = [r for r in rows if r.cardID in digital]
    with open(LIST_FILE, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.writer(f)
        writer.writerow(LIST_COLUMNS)
        for r in found:
            card = digital[r.cardID]
            writer.writerow([r.pkCard, card['name'], card['set'].upper(), card['set_name'],
                             '/'.join(card['games']), r.boxCode, r.subBoxCode, int(bool(r.isFoil)),
                             'yes' if r.soldDate else '', find_scan(r.set, r.filepath)[1], r.cardID])
    print(f'{len(found)} cards matched to a digital-only printing. List: {LIST_FILE}')


def load_targets(cursor, include_sold):
    '''Listed cards that still have the digital match they were listed with.'''
    if not os.path.exists(LIST_FILE):
        raise SystemExit('No list yet. Run this without options first.')
    with open(LIST_FILE, newline='', encoding='utf-8-sig') as f:
        listed = {int(r['pkCard']): r['cardID'] for r in csv.DictReader(f)}
    cursor.execute('CREATE TABLE #listed (pkCard INT PRIMARY KEY, '
                   'cardID VARCHAR(100) COLLATE DATABASE_DEFAULT, folder VARCHAR(50) COLLATE DATABASE_DEFAULT)')
    if listed:
        cursor.executemany('INSERT INTO #listed (pkCard, cardID) VALUES (?, ?)', list(listed.items()))
    rows = cursor.execute(
        f'SELECT c.pkCard, c.[set], c.filepath, c.soldDate FROM {LIBRARY} c '
        'JOIN #listed l ON l.pkCard = c.pkCard AND l.cardID = LTRIM(RTRIM(c.cardID))'
    ).fetchall()
    targets = [r for r in rows if include_sold or r.soldDate is None]
    print(f'{len(listed)} listed, {len(listed) - len(rows)} no longer have that match, '
          f'{len(rows) - len(targets)} sold cards skipped')
    return targets


def backup(cursor, name, sql):
    path = os.path.join(OUTPUT_DIR, name)
    cursor.execute(sql)
    rows = cursor.fetchall()
    with open(path, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.writer(f)
        writer.writerow([col[0] for col in cursor.description])
        writer.writerows(rows)
    print(f'Backed up {len(rows)} rows to {path}')


def remove(conn, delete, include_sold, apply):
    cursor = conn.cursor()
    targets = load_targets(cursor, include_sold)
    no_scan = []
    if not delete:
        folders = {r.pkCard: find_scan(r.set, r.filepath)[0] for r in targets}
        # without a scan newCards.py can't identify the card again
        no_scan = [r.pkCard for r in targets if folders[r.pkCard] is None]
        targets = [r for r in targets if folders[r.pkCard]]
        if no_scan:
            print(f'{len(no_scan)} skipped, scan not found (fix by hand): {no_scan}')
    print(f"{len(targets)} cards to {'DELETE' if delete else 'reset'}")
    if not targets:
        return
    if not apply:
        print('Dry run, nothing changed. Add --apply to do it.')
        return

    cursor.execute('CREATE TABLE #target (pkCard INT PRIMARY KEY, folder VARCHAR(50) COLLATE DATABASE_DEFAULT)')
    cursor.executemany('INSERT INTO #target VALUES (?, ?)',
                       [(r.pkCard, None if delete else folders[r.pkCard]) for r in targets])
    cursor.execute(f'SELECT DISTINCT c.cardID INTO #ids FROM {LIBRARY} c JOIN #target t ON t.pkCard = c.pkCard')
    stamp = datetime.now().strftime('%Y-%m-%d_%H%M%S')
    backup(cursor, f'DigitalOnly_backup_cards_{stamp}.csv',
           f'SELECT c.* FROM {LIBRARY} c JOIN #target t ON t.pkCard = c.pkCard')
    for i, table in enumerate(PRICE_TABLES, start=1):
        backup(cursor, f'DigitalOnly_backup_prices{i}_{stamp}.csv',
               f'SELECT * FROM {table} WHERE cardID IN (SELECT cardID FROM #ids)')

    if delete:
        cursor.execute(f'DELETE c FROM {LIBRARY} c JOIN #target t ON t.pkCard = c.pkCard')
    else:
        # newCards.py reads cards with set or name XXX, and looks for the scan in the set's folder
        cursor.execute(
            f"UPDATE c SET cardID = NULL, tcgPlayerID = NULL, [set] = t.folder, manaCost = NULL, "
            f"color = NULL, [type] = NULL, cardName = CASE WHEN t.folder = 'XXX' THEN c.cardName ELSE 'XXX' END "
            f"FROM {LIBRARY} c JOIN #target t ON t.pkCard = c.pkCard")
    if cursor.rowcount != len(targets):
        conn.rollback()
        raise SystemExit(f'Expected {len(targets)} rows but got {cursor.rowcount}. Rolled back, nothing changed.')
    for table in PRICE_TABLES:
        cursor.execute(f'DELETE FROM {table} WHERE cardID IN (SELECT cardID FROM #ids) '
                       f'AND cardID NOT IN (SELECT cardID FROM {LIBRARY} WHERE cardID IS NOT NULL)')
        print(f'{cursor.rowcount} rows removed from {table}')
    conn.commit()
    print(f"{len(targets)} cards {'deleted' if delete else 'reset. Run newCards.py to identify them again'}")


def main():
    parser = argparse.ArgumentParser(description='List or remove matches to digital-only printings.')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--reset', action='store_true', help='Clear the wrong match but keep the card')
    action.add_argument('--delete', action='store_true', help='Delete the card rows')
    parser.add_argument('--include-sold', action='store_true', help='Also change sold cards')
    parser.add_argument('--apply', action='store_true', help='Make the changes (otherwise a dry run)')
    args = parser.parse_args()
    if args.apply and not (args.reset or args.delete):
        parser.error('--apply needs --reset or --delete')

    conn = get_connection()
    try:
        if args.reset or args.delete:
            remove(conn, args.delete, args.include_sold, args.apply)
        else:
            build_list(conn)
    finally:
        conn.close()


if __name__ == '__main__':
    main()
