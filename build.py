#!/usr/bin/env python3
"""
EHF Catalog Auto-Builder
Fetches Google Sheets data, rebuilds index.html, deploys to Netlify.
Runs via GitHub Actions every 720 minutes (12 hours) — schedule set in auto-deploy.yml.
Skips deploy when the sheet is unchanged, to conserve Netlify credits.
"""

import csv, re, io, hashlib, json, os, sys
from datetime import datetime, timezone
from urllib.request import urlopen, Request
from urllib.error import URLError

# ── CONFIG ──────────────────────────────────────────────
SHEET_ID   = '1PBVR3cDRCU4hyt577lYBVmv4f3hgp0jbJZbjyNTOR5k'
BASE_URL   = f'https://docs.google.com/spreadsheets/d/{SHEET_ID}/gviz/tq?tqx=out:csv&sheet='
HASH_FILE  = 'last_hash.txt'
HTML_FILE  = 'index.html'

NETLIFY_TOKEN   = os.environ.get('NETLIFY_ACCESS_TOKEN', '')
NETLIFY_SITE_ID = os.environ.get('NETLIFY_SITE_ID', '')
SLACK_AUDIT_WEBHOOK = os.environ.get('SLACK_AUDIT_WEBHOOK', '')  # Slack Incoming Webhook URL for build alerts
# Invoice system (Google Apps Script) health endpoint. The build audit calls this
# to confirm the invoice system is alive, healthy for all reps, and on a matching
# version. Set INVOICE_EXEC_URL to the /exec URL; leave blank to skip the check.
INVOICE_EXEC_URL = os.environ.get('INVOICE_EXEC_URL',
    'https://script.google.com/macros/s/AKfycbw_3jfvJY1Y2UVXs_XODHDbUMTNzB36kwraR_UZle-l8Rq94pHB_qEgo4DPxsvR-D22fg/exec')
COUNTS_FILE = 'last_counts.json'  # remembers each tab's product count between runs
SNAPSHOT_FILE = 'inventory_snapshot.json'  # last build's full product state (for diffing)
HISTORY_FILE = 'inventory_history.json'    # running log of all changes over time

# ── HELPERS ──────────────────────────────────────────────

VERSION_FILE = 'version.txt'
BUILD_VERSION = ''

def get_next_version():
    """Read the current version, bump the minor number, persist, and return the new string.
    e.g. '3.4' -> '3.5'. Always increments so newest is obvious."""
    try:
        cur = open(VERSION_FILE).read().strip()
    except Exception:
        cur = '3.4'
    try:
        major, minor = cur.split('.')
        minor = str(int(minor) + 1)
        new_v = f'{major}.{minor}'
    except Exception:
        new_v = '3.5'
    try:
        open(VERSION_FILE, 'w').write(new_v)
    except Exception:
        pass
    return new_v


def fetch_sheet(tab):
    """Fetch a sheet tab as CSV. Uses gviz endpoint with sheet name.
    Retries once and logs row count so failures are visible."""
    from urllib.parse import quote
    url = BASE_URL + quote(tab)
    for attempt in range(2):
        try:
            req = Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            raw = urlopen(req, timeout=45).read().decode('utf-8')
            rows = list(csv.reader(io.StringIO(raw)))
            print(f'  Fetched "{tab}": {len(rows)} rows')
            if len(rows) > 1:
                return rows
            # Empty result — retry once
            if attempt == 0:
                print(f'  "{tab}" returned {len(rows)} rows, retrying...')
                continue
            return rows
        except Exception as e:
            print(f'  WARNING: fetch "{tab}" attempt {attempt+1} failed: {e}')
            if attempt == 0:
                continue
            return []
    return []

def get_drive_id(url):
    if not url: return ''
    m = re.search(r'/d/([a-zA-Z0-9_-]+)', url)
    return m.group(1) if m else ''

def thumb(url):
    fid = get_drive_id(url)
    return f'https://drive.google.com/thumbnail?id={fid}&sz=w600' if fid else ''

# Hosts whose links expire or aren't publicly viewable — never use as images.
_BAD_IMG_HOSTS = ('slack-files.com', 'slack.com/files')

def is_valid_pic(url):
    """Accept any real http(s) image/CDN URL, except known-expiring hosts.
    Drive links must have an extractable file id (so we can thumbnail them)."""
    url = str(url or '').strip()
    if not url or not url.lower().startswith('http'):
        return False
    if any(b in url for b in _BAD_IMG_HOSTS):
        return False
    if 'drive.google.com' in url:
        return bool(get_drive_id(url))
    # Any other real URL is accepted (leadconnectorhq, filesafe, googleusercontent,
    # storage.googleapis, shopify cdn, images.*, cloudfront, etc.)
    return True

def get_pic(raw):
    raw = raw.strip()
    if not is_valid_pic(raw): return ''
    if 'drive.google.com' in raw: return thumb(raw)
    return raw

# "N/A" in a COA cell means somebody looked and decided this product does not
# need one. That is an ANSWER, not a gap.
#
# is_valid_coa rejects it as not-a-URL and blanks the field, so by the time the
# audit runs it looks identical to an empty cell — which is why N/A products
# kept appearing on the build alert. The raw cell has to be remembered here.
# ── The announcement bar at the top of the catalog ──────────────────────────
#
#  A STATIC bar, not the scrolling marquee that was there before. The old one
#  announced a date that had passed and scrolled past before anyone could read
#  it. This one sits still and can be read.
#
#  Edit the three strings below and rebuild. To take it down, set SHOW to False.
#
#  TAKEN DOWN 2026-12-07 at Scott's instruction. The strings below are kept so
#  the bar can be brought back by flipping SHOW to True and editing the message
#  — nothing else is needed. clean_index() strips any copy already in the page
#  on every build, so turning this off removes the bar from the live site at the
#  next deploy rather than leaving a stale one behind.
CATALOG_BANNER_SHOW = False
CATALOG_BANNER = """<div class="ehf-bar" role="region" aria-label="Product announcement">
  <div class="ehf-bar-in">
    <span class="ehf-bar-tag">Texas</span>
    <span class="ehf-bar-msg"><b>Infused CBD &amp; CBG flower</b> &mdash; compliant for Texas,
      in stock now. Ask your rep, or call <b>(408)&nbsp;444-HEMP</b>.</span>
    <a class="ehf-bar-cta" href="tel:4084444367">Call</a>
  </div>
</div>"""
CATALOG_BANNER_CSS = """
.ehf-bar{background:linear-gradient(94deg,#0b2a1a,#123d26 46%,#0b2a1a);
  border-bottom:1px solid rgba(0,255,136,.34);padding:11px 16px;position:relative;z-index:9}
.ehf-bar-in{max-width:1180px;margin:0 auto;display:flex;align-items:center;gap:13px;flex-wrap:wrap}
.ehf-bar-tag{flex:0 0 auto;background:#00ff88;color:#04140c;border-radius:5px;padding:3px 9px;
  font-family:'Orbitron',sans-serif;font-size:10px;font-weight:900;letter-spacing:.13em;
  text-transform:uppercase}
.ehf-bar-msg{flex:1;min-width:200px;font-family:'DM Sans',sans-serif;font-size:14.5px;
  line-height:1.5;color:#dff5e8}
.ehf-bar-msg b{color:#fff}
.ehf-bar-cta{flex:0 0 auto;background:rgba(0,255,136,.13);border:1px solid rgba(0,255,136,.45);
  color:#7dffbb;border-radius:8px;padding:8px 16px;font-family:'DM Sans',sans-serif;
  font-size:13px;font-weight:700;text-decoration:none;min-height:40px;display:flex;
  align-items:center}
.ehf-bar-cta:hover{background:rgba(0,255,136,.22);color:#fff}
@media(max-width:640px){
  .ehf-bar{padding:10px 12px}
  .ehf-bar-in{gap:9px}
  .ehf-bar-msg{font-size:13.5px;flex:1 1 100%;order:3}
  .ehf-bar-cta{margin-left:auto}
}
"""

def said_none(v):
    t = str(v or '').strip().lower()
    return t in ('n/a', 'na', 'none', 'n\\a', '-', '--', 'not applicable', 'not needed')

def is_valid_coa(url):
    """Accept any real http(s) COA URL except known-expiring hosts (Slack)."""
    url = str(url or '').strip()
    if not url or not url.lower().startswith('http'):
        return False
    if any(b in url for b in _BAD_IMG_HOSTS):
        return False
    return True

def esc(s):
    return str(s).replace('\\', '\\\\').replace('"', '\\"').replace('\n', ' ').strip()

def clean_price(s):
    s = str(s or '').strip()
    if s.upper() in ('N/A', 'NA', 'TBD', '-', '—'):
        return ''
    return s.replace('$', '').replace(',', '')

# ── STRAIN DEFINITIONS ───────────────────────────────────
ST_MAP = {
    'VENOM OG':           ('indica',        'Indica'),
    'TAHOE OG':           ('indica',        'Indica'),
    'TRUMP RUNTZ':        ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'G47':                ('hybrid-sativa', 'Hybrid / Sativa-Lean'),
    'JUNGLE CAKE':        ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'WHITE GUMMIES':      ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'BODHIS CHARMZ':      ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'ORANGE CREAM POP':   ('hybrid-sativa', 'Hybrid / Sativa-Lean'),
    'DIRTY SPRITE':       ('hybrid-sativa', 'Hybrid / Sativa-Lean'),
    'BUBBA KUSH':         ('indica',        'Indica'),
    'GUMBO':              ('indica',        'Indica'),
    'MOCHI':              ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'TROP CHERRY':        ('hybrid-sativa', 'Hybrid / Sativa-Lean'),
    'HASHBURGER':         ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'TRIPLE BAKE CAKE':   ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'SUPER BOOF CHERRY':  ('hybrid-sativa', 'Hybrid / Sativa-Lean'),
    'TRIPLE BURGER':      ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'PURPLE RUNTZ':       ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'VICE CITY':          ('hybrid-sativa', 'Hybrid / Sativa-Lean'),
    'SUGAR COOKIES':      ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'ANIMAL FACE':        ('hybrid-sativa', 'Hybrid / Sativa-Lean'),
    'LEMON CHERRY GELATO':('hybrid-indica', 'Hybrid / Indica-Lean'),
    'GUAVA':              ('hybrid-sativa', 'Hybrid / Sativa-Lean'),
    'SUPER SILVER HAZE':  ('sativa',        'Sativa'),
    'CHERRY LIME RUNTZ':  ('hybrid',        'Hybrid'),
    'TRUFFLE TART':       ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'MODIFIED GRAPES':    ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'GRAPE CANDY':        ('hybrid',        'Hybrid'),
    'SOUR SUNDAE':        ('hybrid',        'Hybrid'),
    'GARLIC COOKIES':     ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'PINK CERTZ':         ('hybrid',        'Hybrid'),
    'CEREAL MILK':        ('hybrid-sativa', 'Hybrid / Sativa-Lean'),
    'GRAPE GAS':          ('indica',        'Indica'),
    'APPPLE TART':        ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'CANDY GAS':          ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'PUNCH BREATH':       ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'ESCOBARS':           ('hybrid',        'Hybrid'),
    'MAC 1':              ('hybrid',        'Hybrid / Sativa-Lean'),
    'BLACK CHERRY GELATO':('hybrid-indica', 'Hybrid / Indica-Lean'),
    'KANDY KUSH':         ('indica',        'Indica'),
    'CALI BURGER':        ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'ZANGRIA':            ('hybrid-sativa', 'Hybrid / Sativa-Lean'),
    'SHERBANGER':         ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'FROZEN GRAPES':      ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'ZOOTOPIA':           ('hybrid',        'Hybrid'),
    'PIE FACE':           ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'MELONAID':           ('hybrid-sativa', 'Hybrid / Sativa-Lean'),
    'BLUE DREAM':         ('hybrid-sativa', 'Hybrid / Sativa-Lean'),
    'BISCOTTI X JEALOUSY':('hybrid-indica', 'Hybrid / Indica-Lean'),
    'RAINBOW RUNTZ':      ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'BUBBLEGUM GUSHERS':  ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'CANDY RUNTZ':        ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'ICE CREAM CAKE':     ('hybrid-indica', 'Hybrid / Indica-Lean'),
    'WHITE CHERRY GELATO':('hybrid-indica', 'Hybrid / Indica-Lean'),
}

def auto_st(name):
    """Auto-assign strain type for unknown strains based on name patterns."""
    n = name.upper()
    if any(x in n for x in ['KUSH','OG','BUBBA','INDICA']): return ('indica','Indica')
    if any(x in n for x in ['HAZE','DREAM','SATIVA','EXPRESS']): return ('sativa','Sativa')
    if any(x in n for x in ['GELATO','CAKE','COOKIES','CREAM','ICE']): return ('hybrid-indica','Hybrid / Indica-Lean')
    if any(x in n for x in ['MELON','GUAVA','TROP','FRUIT','CITRUS']): return ('hybrid-sativa','Hybrid / Sativa-Lean')
    return ('hybrid','Hybrid')

def auto_anim(name):
    """Auto-assign animation class based on name patterns."""
    n = name.upper()
    if name == 'ESCOBARS': return 'agold'
    if any(x in n for x in ['G47','VICE CITY','SPACE','ALIEN','COSMIC']): return 'asp'
    if any(x in n for x in ['FIRE','BURGER','HOT','FUEL','GAS','GARLIC','DIESEL','SOUR','PUNCH']): return 'af'
    if any(x in n for x in ['ICE','CREAM','SNOW','FROZEN','COLD','WHITE','MINT','FROST']): return 'ai'
    if any(x in n for x in ['GRAPE','PURPLE','PLUM','VIOLET','BERRY','KUSH']): return 'ap'
    if any(x in n for x in ['MELON','GUAVA','GREEN','JUNGLE','ANIMAL','TROP','SILVER','MOCHI']): return 'ag'
    if any(x in n for x in ['RAINBOW','CANDY','RUNTZ','SKITTLE','ZKITTLE','FRUIT','CITRUS','LEMON','CHERRY','LIME']): return 'arb'
    return 'ag'  # default: green

KNOWN_PREV = {
    'MAC 1','BLACK CHERRY GELATO','TRUMP RUNTZ','KANDY KUSH','JUNGLE CAKE',
    'WHITE GUMMIES','G47','CALI BURGER','HASHBURGER','ZANGRIA','SHERBANGER',
    'FROZEN GRAPES','ZOOTOPIA','TROP CHERRY','PIE FACE','SUGAR COOKIES',
    'VICE CITY','ANIMAL FACE','LEMON CHERRY GELATO','GUAVA','MELONAID',
    'BLUE DREAM','BISCOTTI X JEALOUSY','MODIFIED GRAPES','RAINBOW RUNTZ',
    'GRAPE CANDY','BUBBA KUSH','BUBBLEGUM GUSHERS','CANDY RUNTZ','ICE CREAM CAKE',
    'CEREAL MILK','WHITE CHERRY GELATO','GRAPE GAS','APPPLE TART','CANDY GAS',
    'ESCOBARS','VENOM OG','TAHOE OG','BODHIS CHARMZ','ORANGE CREAM POP',
    'DIRTY SPRITE','GUMBO','MOCHI','TRIPLE BAKE CAKE','SUPER BOOF CHERRY',
    'TRIPLE BURGER','PURPLE RUNTZ','SUPER SILVER HAZE','CHERRY LIME RUNTZ',
    'TRUFFLE TART','SOUR SUNDAE','GARLIC COOKIES','PINK CERTZ','PUNCH BREATH',
}

# ── FLOWER PARSER ────────────────────────────────────────
# Flower subcategories priced PER UNIT (3.5g cans) instead of by weight tiers.
FLOWER_UNIT_SECTIONS = {'MINI SODA CANS','MINI SODA CAN','MINI TUNA CANS','MINI TUNA CAN','QUARTER OUNCE JAR','QUARTER OUNCE JARS'}


# Map flower section headers -> (strain filter key, display label) so products
# inherit strain type for the Indica/Sativa/Hybrid filter WITHOUT showing dividers.
FLOWER_SECTION_STRAIN = {
    'INDICA': ('indica','Indica'), 'INDICA DOMINANT': ('indica','Indica'),
    'SATIVA': ('sativa','Sativa'), 'SATIVA DOMINANT': ('sativa','Sativa'),
    'HYBRID': ('hybrid','Hybrid'), 'HYBRID DOMINANT': ('hybrid','Hybrid'),
}

def parse_flower(rows):
    items = []
    skip_names = {'PRODUCT NAME','CALL (408) 444-HEMP',''}
    current_mode = 'weight'   # 'weight' = LB/half/qtr/oz tiers, 'unit' = per-can
    current_unit_label = ''
    current_strain = None
    for row in rows:
        if len(row) < 2: continue
        name = row[0].strip()
        # Stop at the bottom reference table (sold-out archive) — not real inventory.
        if 'NOT IN STOCK' in name.upper() or 'FOR REFERENCE ONLY' in name.upper():
            break
        if not name or name in skip_names or name.startswith('Last Updated'): continue
        if is_junk_row(name) and name.upper() not in WEIGHT_SECTIONS and name.upper() not in FLOWER_UNIT_SECTIONS: continue

        # Detect a section header: a row whose name matches a known unit-section,
        # OR a row with a name but no THCa value and no prices (a divider).
        upper = strip_stars(name).upper()
        thca_s = row[1].strip().replace('%','') if len(row)>1 else ''
        has_thca = False
        try:
            float(thca_s); has_thca = True
        except: has_thca = False
        row_prices = [c for c in row[2:8] if '$' in c] if len(row) > 2 else []

        if upper in FLOWER_UNIT_SECTIONS:
            current_mode = 'unit'
            current_unit_label = strip_stars(name).title()  # e.g. 'Mini Soda Cans'
            items.append({'sec':True,'n':name})
            continue
        # Known weight-based section dividers (explicit list — avoids
        # mistaking a real strain with blank data for a header)
        WEIGHT_SECTIONS = {'INDICA','SATIVA','HYBRID','INDICA DOMINANT',
                           'SATIVA DOMINANT','HYBRID DOMINANT','FLOWER','PREMIUM FLOWER',
                           'EXOTIC','TOP SHELF','SMALLS'}
        if upper in WEIGHT_SECTIONS:
            current_mode = 'weight'
            current_unit_label = ''
            # Capture strain type so products inherit it for filtering.
            if upper in FLOWER_SECTION_STRAIN:
                current_strain = FLOWER_SECTION_STRAIN[upper]
                # Do NOT emit a visible divider for Indica/Sativa/Hybrid.
                continue
            current_strain = None
            items.append({'sec':True,'n':name})
            continue

        vid    = row[8].strip() if len(row)>8 else ''
        coa    = row[9].strip() if len(row)>9 else ''
        pic_raw= row[7].strip() if len(row)>7 else ''
        pic    = get_pic(pic_raw)              # '' -> "Picture Coming Soon" on site
        coa_na = said_none(coa)                    # the cell said N/A on purpose
        coa    = coa if is_valid_coa(coa) else ''  # '' -> "COA Coming Soon" on site

        try: thca = float(thca_s)
        except: thca = None                    # None -> "Testing Pending" on site
        qty = row[2].strip() if len(row)>2 else ''

        # Skip only rows with NO usable data at all (no thca, no price, no pic, no coa).
        row_has_price = any('$' in c for c in row[2:8]) if len(row) > 2 else False
        if thca is None and not row_has_price and not pic and not coa:
            continue

        if current_mode == 'unit':
            # Per-unit (per 3.5g can) pricing. Find the first $ price in the row.
            unit_price = ''
            for c in row[2:8]:
                if '$' in c and c.strip().upper() != 'N/A':
                    unit_price = c.strip(); break
            special = qty.upper() == 'MADE TO ORDER'
            if name in ST_MAP:
                st, sl = ST_MAP[name]
            elif current_strain:
                st, sl = current_strain
            else:
                st, sl = auto_st(name)
            isnew = 'true' if name not in KNOWN_PREV else 'false'
            # Unique display name so duplicates (same flavor in flower + cans)
            # don't collide in the popup's name-based lookup.
            disp_name = f'{name} ({current_unit_label})' if current_unit_label else name
            unit_size = '3.5g' if 'CAN' in current_unit_label.upper() else ('7g' if 'QUARTER' in current_unit_label.upper() else '')
            items.append({
                'n':disp_name,'thca':thca,'qty':qty,'pic':pic,'vid':vid,'coa':coa,'coaNA':coa_na,
                'st':st,'sl':sl,'isnew':isnew,'special':special,
                'unitmode':True,'unitprice':unit_price,'size':unit_size,
                'lb':0,'half':0,'qtr':0,'oz':0,'hideThca':True,
            })
        else:
            def _pv(cell):
                v = cell.strip()
                if v.upper() in ('N/A','NA','',''): return ''
                return clean_price(cell)
            lb   = _pv(row[3]) if len(row)>3 else ''
            half = _pv(row[4]) if len(row)>4 else ''
            qtr  = _pv(row[5]) if len(row)>5 else ''
            oz   = _pv(row[6]) if len(row)>6 else ''
            try: lb_f = float(lb)
            except: lb_f = 0
            try: half_f = float(half)
            except: half_f = 0
            try: qtr_f = float(qtr)
            except: qtr_f = 0
            try: oz_f = float(oz)
            except: oz_f = 0
            special = qty.upper() == 'MADE TO ORDER'
            if name in ST_MAP:
                st, sl = ST_MAP[name]
            elif current_strain:
                st, sl = current_strain
            else:
                st, sl = auto_st(name)
            isnew = 'true' if name not in KNOWN_PREV else 'false'
            items.append({
                'n':name,'thca':thca,'qty':qty,'lb':lb_f,'half':half_f,
                'qtr':qtr_f,'oz':oz_f,'pic':pic,'vid':vid,'coa':coa,'coaNA':coa_na,
                'st':st,'sl':sl,'isnew':isnew,'special':special,'unitmode':False,
            })
        # De-duplicate identical product names (sheet sometimes lists a flavor twice)
    seen = {}
    for it in items:
        if it.get('sec'): continue
        nm = it['n']
        if nm in seen:
            seen[nm] += 1
            it['n'] = f"{nm} #{seen[nm]}"
        else:
            seen[nm] = 1
    return items

def build_flower_js(items):
    lines = ['const FLOWER=[']
    for i,p in enumerate(items):
        comma = ',' if i < len(items)-1 else ''
        # Section header row
        if p.get('sec'):
            lines.append(f'{{sec:true,n:"{esc(p["n"])}"}}{comma}')
            continue
        thca_js = str(p['thca']) if p.get('thca') is not None else 'undefined'
        obj = (f'{{n:"{esc(p["n"])}",thca:{thca_js},qty:"{esc(p["qty"])}",lb:{p.get("lb",0)},'
               f'half:{p.get("half",0)},qtr:{p.get("qtr",0)},oz:{p.get("oz",0)},'
               f'pic:"{esc(p["pic"])}",vid:"{esc(p["vid"])}",coa:"{esc(p["coa"])}",'
               f'st:"{p["st"]}",sl:"{p["sl"]}",isnew:{p["isnew"]}')
        if p.get('unitmode'):
            obj += f',unitmode:true,unitprice:"{esc(p.get("unitprice",""))}",size:"{esc(p.get("size","3.5g"))}"'
        if p.get('hideThca'): obj += ',hideThca:true'
        if p.get('special'): obj += ',special:true'
        obj += '}'
        lines.append(obj + comma)
    lines.append('];')
    return '\n'.join(lines)

def build_anim_js(items):
    lines = ['const ANIM={']
    for i,p in enumerate(items):
        cls = auto_anim(p['n'])
        lines.append(f"  '{esc(p['n'])}':'{cls}'" + (',' if i < len(items)-1 else ''))
    lines.append('};')
    return '\n'.join(lines)

# ── SECTION PRICE LADDERS ────────────────────────────────────────────────────
# WHY THIS IS HARD-DECLARED AND NOT READ FROM THE SHEET:
# The builder reads the sheet through Google's gviz CSV endpoint. gviz types each
# COLUMN, and the tier columns are full of currency, so it types them numeric —
# then BLANKS any cell in them holding text. Every section's header labels
# ("100 UNIT PRICE", "50 UNIT PRICE") are exactly such cells, so they arrive
# empty. The old parser therefore kept whatever ladder it read first, which is
# how Doobies and Hotties were published at 1,000 units for $1,700 when the sheet
# says 100. The prices were right and the quantities were off by 10x.
#
# TO ADD OR CHANGE A SECTION: add its name here with the unit count of each price
# column, LEFT TO RIGHT, matching the sheet's column order. Any section that is
# missing here AND whose labels cannot be read is reported in the build audit.
SECTION_LADDERS = {
    'KING SIZE PRE ROLLS':  (1000, 500, 100, 1),
    'KING SIZE PRE ROLL':   (1000, 500, 100, 1),
    'DOOBIES':              (100,  50,  10,  1),
    'HOTTIES':              (100,  50,  10,  1),
    'SINGLE MINI PRE ROLL': (1000, 500, 100, 1),
    'SINGLE MINI PRE ROLLS':(1000, 500, 100, 1),
}


def ladder_from_map(section, current):
    """Rebuild tier columns from SECTION_LADDERS, keeping the column positions we
    already know and replacing only the quantities. Returns None if the section
    is not declared or the tier count does not match."""
    key = str(section or '').strip().upper()
    units = SECTION_LADDERS.get(key)
    if not units or not current or len(units) != len(current):
        return None
    return [(f'{n}u', col) for n, (_lbl, col) in zip(units, current)]


# ── PREROLL PARSER ───────────────────────────────────────
SECTION_NAMES = {'KING SIZE PRE ROLLS','DOOBIES','HOTTIES','SINGLE MINI PRE ROLL'}

# All pre-roll section headers get the same large/bold brand styling.
PREROLL_BRAND_HEADERS = {'DOOBIES','HOTTIES','SINGLE MINI PRE ROLL','SINGLE MINI PRE ROLLS',
                         'KING SIZE PRE ROLLS','KING SIZE PRE ROLL'}
PREROLL_CATEGORY_HEADERS = set()

# Preroll sections and their size labels (so buyers know king-size vs mini).
PREROLL_SIZE_LABELS = {
    'KING SIZE PRE ROLLS': '2.5g+ with tube',
    'KING SIZE PRE ROLL': '2.5g+ with tube',
    'DOOBIES': '1g Doobie',
    'HOTTIES': '1g Hottie',
    'SINGLE MINI PRE ROLL': '1g Mini',
    'SINGLE MINI PRE ROLLS': '1g Mini',
}
PREROLL_KING_SECTIONS = {'KING SIZE PRE ROLLS','KING SIZE PRE ROLL'}

def _is_header_row(row):
    """A header row contains 'PRICE' in some column (tier headers) or starts with
    PRODUCT NAME. Section headers like ***DOOBIES*** ALSO carry tier labels."""
    joined = ' '.join(str(c).upper() for c in row)
    return 'PRICE' in joined and ('UNIT' in joined or 'PRODUCT NAME' in joined)

def parse_preroll(rows):
    items = []
    _URL_COL_HINTS['pic'] = _URL_COL_HINTS['coa'] = -1  # reset per-tab
    tier_cols = []          # (label, idx) tier columns for the CURRENT section
    current_size = ''
    current_is_king = False
    current_note = ''
    for row in rows:
        if not row: continue
        if not row[0].strip():
            # A tier-header row can arrive with a BLANK first cell when the
            # section title beside it is a MERGED cell in the sheet. Skipping it
            # leaves the PREVIOUS section's tier labels in force — which is how
            # a "100 UNIT PRICE" column ends up displayed as "1,000 units".
            tier_cols = adopt_tier_header(row, tier_cols)
            continue
        name = row[0].strip()
        upper = name.upper()
        # Top header row
        if name.strip().upper().startswith('PRODUCT NAME'):
            tier_cols = find_tier_columns(row)
            set_url_columns_from_header(row)
            continue
        if is_junk_row(name):
            continue
        cann = row[1].strip() if len(row)>1 else ''
        # Section headers: either the cann column is blank, OR it literally says
        # "CANNABINOID" (combined section+column-header rows like ***DOOBIES***),
        # OR the name is wrapped in *** ***.
        is_section = (not cann) or cann.upper() == 'CANNABINOID' or (name.startswith('*') and name.endswith('*'))
        if is_section:
            clean = strip_stars(name)
            cu = clean.upper()
            is_brand = cu in PREROLL_BRAND_HEADERS
            current_size = PREROLL_SIZE_LABELS.get(cu, '')
            current_is_king = cu in PREROLL_KING_SECTIONS
            current_note = '🫙 Glass jar · 5 mini pre-rolls' if ('DOOBIE' in cu or 'HOTTIE' in cu) else ''
            # Each section carries its OWN price ladder. Resolve it here, and
            # refuse to inherit the section above if this one can't be read.
            tier_cols = ladder_for_section(row, tier_cols, 'PreRoll', clean)
            items.append({'sec':True,'n':clean,'brand':is_brand})
            continue
        pic_idx, coa_idx = find_url_columns(row)
        pic_raw = row[pic_idx].strip() if pic_idx != -1 else ''
        coa     = row[coa_idx].strip() if coa_idx != -1 else ''
        pic = get_pic(pic_raw)
        coa_na = said_none(coa)                # the cell said N/A on purpose
        coa = coa if is_valid_coa(coa) else ''
        # Extract ALL price tiers for this product (1000u/500u/100u/10u/1u as present).
        tiers = extract_tiers(row, tier_cols)
        cann_list = [x.strip() for x in re.split(r'[/,]', cann) if x.strip()]
        items.append({'sec':False,'n':name,'cann':cann,'cannList':cann_list,
                      'qty':row[2].strip() if len(row)>2 else '',
                      'tiers':tiers,'pic':pic,'coa':coa,'coaNA':coa_na,'note':current_note,
                      'size':current_size,'king':current_is_king})
    return items

def tiers_js(p):
    """Emit a JS array of {label,qty,price} tier objects for a product."""
    tiers = p.get('tiers') or []
    parts = []
    for t in tiers:
        parts.append('{label:"%s",qty:%d,price:"%s"}' % (esc(t['label']), t['qty'], esc(t['price'])))
    return '[' + ','.join(parts) + ']'

def cann_js(p):
    """Emit a JS array literal of the product's cannabinoid options."""
    lst = p.get('cannList') or []
    inner = ','.join('"'+esc(x)+'"' for x in lst)
    return '['+inner+']'

def build_preroll_js(items):
    lines = ['const PREROLL=[']
    for i,p in enumerate(items):
        comma = ',' if i < len(items)-1 else ''
        if p['sec']:
            brand = 'true' if p.get('brand') else 'false'
            lines.append(f'{{sec:true,n:"{esc(p["n"])}",brand:{brand}}}{comma}')
        else:
            note = p.get('note','')
            king = 'true' if p.get('king') else 'false'
            lines.append(f'{{n:"{esc(p["n"])}",cann:"{esc(p["cann"])}",cannList:{cann_js(p)},size:"{esc(p.get("size",""))}",king:{king},tiers:{tiers_js(p)},pic:"{esc(p["pic"])}",coa:"{esc(p["coa"])}",note:"{esc(note)}"}}{comma}')
    lines.append('];')
    return '\n'.join(lines)

# ── FIXED-BLEND SECTIONS ─────────────────────────────────────────────────────
# Most products let the buyer CHOOSE which cannabinoid they want. A few ship as a
# pre-set combination — the listed cannabinoids are the ingredients inside that
# device, not a menu. Those must render read-only, or the popup implies a choice
# that does not exist and stamps a fake "selection" onto the quote line.
# Matched as a substring against the cleaned, upper-cased section name.
FIXED_BLEND_SECTIONS = ('ESCO BAR',)


def is_fixed_blend(section):
    u = ' '.join(str(section or '').upper().split())
    return any(k in u for k in FIXED_BLEND_SECTIONS)


# ── VAPE PARSER ──────────────────────────────────────────
VAPE_SECTIONS = {'2G DISPOSABLE VAPE\nBLINKERS BLEND',
                 '2G DISPOSABLE VAPE\nLIVE RESIN DIAMONDS\nPACKS POD',
                 '3G DISPOSABLE ESCO BARS','1G VAPE CARTRIDGE EHF'}

def parse_vape(rows):
    items = []
    _URL_COL_HINTS['pic'] = _URL_COL_HINTS['coa'] = -1  # reset per-tab
    tier_cols = []
    current_fixed = False   # is the current section a pre-set blend?
    for row in rows:
        if not row: continue
        if not row[0].strip():
            tier_cols = adopt_tier_header(row, tier_cols)
            continue
        name = row[0].strip()
        if name.strip().upper().startswith('PRODUCT NAME') or _row_has_tier_header(row):
            row_tiers = find_tier_columns(row)
            if row_tiers: tier_cols = row_tiers
            set_url_columns_from_header(row)
            if name.startswith('*') and name.endswith('*'):
                _sec = strip_stars(' '.join(name.split()))
                current_fixed = is_fixed_blend(_sec)
                items.append({'sec':True,'n':_sec})
            continue
        if is_junk_row(name):
            continue
        cann = row[1].strip() if len(row)>1 else ''
        if not cann or cann.upper() == 'CANNABINOID':
            clean_name = strip_stars(' '.join(name.split()))
            current_fixed = is_fixed_blend(clean_name)
            tier_cols = adopt_tier_header(row, tier_cols)
            items.append({'sec':True,'n':clean_name})
            continue
        pic_idx, coa_idx = find_url_columns(row)
        pic_raw = row[pic_idx].strip() if pic_idx != -1 else ''
        coa     = row[coa_idx].strip() if coa_idx != -1 else ''
        tiers = extract_tiers(row, tier_cols)
        pic = get_pic(pic_raw)
        coa_na = said_none(coa)                # the cell said N/A on purpose
        coa = coa if is_valid_coa(coa) else ''
        items.append({'sec':False,'n':name,'cann':cann,
                      'cannList':[x.strip() for x in re.split(r'[/,]', cann) if x.strip()],
                      'qty':row[2].strip() if len(row)>2 else '',
                      'tiers':tiers,'pic':pic,'coa':coa,'coaNA':coa_na,
                      'fixedBlend':current_fixed})
    return items

def build_vape_js(items):
    lines = ['const VAPE=[']
    for i,p in enumerate(items):
        comma = ',' if i < len(items)-1 else ''
        if p['sec']:
            lines.append(f'{{sec:true,n:"{esc(p["n"])}"}}{comma}')
        else:
            fb = ',fixedBlend:true' if p.get('fixedBlend') else ''
            lines.append(f'{{n:"{esc(p["n"])}",cann:"{esc(p["cann"])}",cannList:{cann_js(p)},size:"",tiers:{tiers_js(p)},pic:"{esc(p["pic"])}",coa:"{esc(p["coa"])}",note:""{fb}}}{comma}')
    lines.append('];')
    return '\n'.join(lines)

# ── EDIBLES PARSER ───────────────────────────────────────
EDIBLES_SECTIONS = {'SWEET TOOTH','SWEETH TOOTH','CBD CANDY','EHF','PESO PESO'}

def parse_edibles(rows):
    items = []
    _URL_COL_HINTS['pic'] = _URL_COL_HINTS['coa'] = -1  # reset per-tab
    tier_cols = []
    pieces_col = cat_col = -1
    for row in rows:
        if not row: continue
        if not row[0].strip():
            tier_cols = adopt_tier_header(row, tier_cols)
            continue
        name = row[0].strip()
        if name.strip().upper().startswith('PRODUCT NAME') or _row_has_tier_header(row):
            row_tiers = find_tier_columns(row)
            if row_tiers: tier_cols = row_tiers
            set_url_columns_from_header(row)
            pc, cc = find_pieces_columns(row)
            if pc != -1: pieces_col = pc
            if cc != -1: cat_col = cc
            if name.startswith('*') and name.endswith('*'):
                items.append({'sec':True,'n':strip_stars(' '.join(name.split()))})
            continue
        if is_junk_row(name):
            continue
        cann = row[1].strip() if len(row)>1 else ''
        if not cann or cann.upper() == 'CANNABINOID':
            row_tiers = find_tier_columns(row)
            if row_tiers:
                tier_cols = row_tiers
                set_url_columns_from_header(row)
                pc, cc = find_pieces_columns(row)
                if pc != -1: pieces_col = pc
                if cc != -1: cat_col = cc
            items.append({'sec':True,'n':strip_stars(' '.join(name.split()))})
            continue
        pic_idx, coa_idx = find_url_columns(row)
        pic_raw = row[pic_idx].strip() if pic_idx != -1 else ''
        coa     = row[coa_idx].strip() if coa_idx != -1 else ''
        tiers = extract_tiers(row, tier_cols)
        pic = get_pic(pic_raw)
        coa_na = said_none(coa)                # the cell said N/A on purpose
        coa = coa if is_valid_coa(coa) else ''
        # Read pieces + category from the sheet columns (fallback to hardcoded map)
        raw_pieces = row[pieces_col].strip() if 0 <= pieces_col < len(row) else ''
        raw_cat    = row[cat_col].strip()    if 0 <= cat_col    < len(row) else ''
        if raw_pieces or raw_cat:
            pieces = format_pieces(raw_pieces, raw_cat)
        else:
            pieces = piece_label(name)  # fallback to built-in map
        items.append({'sec':False,'n':name,'cann':cann,
                      'cannList':[x.strip() for x in re.split(r'[/,]', cann) if x.strip()],
                      'qty':row[2].strip() if len(row)>2 else '',
                      'tiers':tiers,'pic':pic,'coa':coa,'coaNA':coa_na,
                      'note':'','pieces':pieces})
    return items
def build_edibles_js(items):
    lines = ['const EDIBLES=[']
    for i,p in enumerate(items):
        comma = ',' if i < len(items)-1 else ''
        if p['sec']:
            lines.append(f'{{sec:true,n:"{esc(p["n"])}"}}{comma}')
        else:
            lines.append(f'{{n:"{esc(p["n"])}",cann:"{esc(p["cann"])}",cannList:{cann_js(p)},size:"",tiers:{tiers_js(p)},pieces:"{esc(p.get("pieces",""))}",pic:"{esc(p["pic"])}",coa:"{esc(p["coa"])}",note:"{esc(p.get("note",""))}"}}{comma}')
    lines.append('];')
    return '\n'.join(lines)

# ── GENERIC SECTION PARSER (Extracts, Syrup, Topicals, GelCaps) ──────────────
PIECES = {
    "WAFFLE": ("snack", "cereal"),
    "FRUITY": ("snack", "cereal"),
    "COTTON CANDY": ("snack", "cereal"),
    "BIRTHDAY CAKE": ("snack", "cereal"),
    "APPLE KUSH": ("snack", "cereal"),
    "TAJIN SANDIA": ("snack", "cereal"),
    "CINNAMON": ("snack", "cereal"),
    "BANANA SPLITS": ("snack", "cereal"),
    "SMORES": ("snack", "cereal"),
    "PINEAPPLE EXPRESS": ("snack", "cereal"),
    "CUBES": ("10", "gummy"),
    "DELTA BEARS": ("10", "gummy"),
    "DELTA STRIPS": ("10", "gummy"),
    "DELTA BURSTS": ("10", "gummy"),
    "DELTA ROPE": ("1 rope", "gummy with candy"),
    "DELTA DROPS": ("10", "gummy"),
    "CRUNCHY BELT PURPLE PUNCH": ("1 belt", "gummy with candy"),
    "CRUNCHY BELT WILD CHERRY": ("1 belt", "gummy with candy"),
    "CRUNCHY BELT LOUD LEMON": ("1 belt", "gummy with candy"),
    "CRUNCHY BELT HONEY LEMON": ("1 belt", "gummy with candy"),
    "CRUNCHY BELT STRAWBERRY SHERBERT": ("1 belt", "gummy with candy"),
    "CRUNCHY BELT GRAPE LEMONADE": ("1 belt", "gummy with candy"),
    "CRUNCHY BELT RAINBOW": ("1 belt", "gummy with candy"),
    "GOOEY BURSTS": ("10", "gummy"),
    "LITTLES": ("10", "candy"),
    "VERY BEARY": ("10", "gummy"),
    "RAINBOW STRIPS": ("10", "gummy"),
    "APPLE RINGS": ("6", "gummy"),
    "SOUR WATERMELON SHARKS": ("6", "gummy"),
    "STRAWBERRY PUFFS": ("6", "gummy"),
    "PEACH RINGS": ("6", "gummy"),
    "ALL STAR MIX": ("10", "gummy"),
    "SOUR OCTOPUS": ("6", "gummy"),
    "WATERMELON WORMS": ("6", "gummy"),
    "GUMMY SHARKS": ("6", "gummy"),
    "SOUR GLOW WORMS": ("6", "gummy"),
    "PINEAPPLE RINGS": ("6", "gummy"),
    "TRIPS AHOY PEANUT BUTTER": ("2", "cookie"),
    "TRIPS AHOY RED VELVET": ("2", "cookie"),
    "TRIPS AHOY CANDY BLAST": ("2", "cookie"),
    "TRIPS AHOY CHEWY": ("2", "cookie"),
    "TRIPS AHOY CHUNKY": ("2", "cookie"),
    "ASTRO FOOD COOKIES": ("10", "cookie"),
    "ASTRO FOOD ORBIT O'S": ("10", "cookie"),
    "POT TARTS STRAWBERRY": ("1", "pastry"),
    "COOKIE CRISP BAR": ("1", "cereal bar"),
    "RICE CEREAL TREATS ORIGINAL": ("1", "cereal bar"),
    "RICE CEREAL TREATS BIRTHDAY CAKE": ("1", "cereal bar"),
    "CHEDDAR SNACK CRACKERS": ("snack", "chips"),
    "CAP'N CHRONIC ORIGINAL": ("snack", "cereal"),
    "CAP'N CHRONIC BERRIES": ("snack", "gummy"),
    "LOUDEST FLAKES ORIGINAL": ("snack", "gummy"),
    "LOUDEST FLAKES BANANA CREME": ("snack", "gummy"),
    "FRUITY CEREAL": ("snack", "gummy"),
    "FRUITY LOOP CEREAL": ("snack", "gummy"),
    "TRIX CEREAL": ("snack", "gummy"),
    "CANNABIS TOAST CRUNCH CHURROS": ("snack", "cereal"),
    "CANNABIS TOAST CRUNCH CEREAL": ("snack", "cereal"),
    "STONEY CHARMS CEREAL": ("snack", "cereal"),
    "DOWEEDOS SPICY SWEET CHILI": ("snack", "chips"),
    "DOWEEDOS FLAMAS": ("snack", "chips"),
    "DOWEEDOS TAPATIO": ("snack", "chips"),
    "DOWEEDOS NACHO CHEESE": ("snack", "chips"),
    "DOWEEDOS COOL RANCH": ("snack", "chips"),
    "CORN CHIPS ORIGINAL": ("snack", "chips"),
    "CORN CHIPS FLAMIN' HOT": ("snack", "chips"),
    "CORN CHIPS CHILLI CHEESE": ("snack", "chips"),
    "TAKIS FUEGO": ("snack", "chips"),
    "CHEESE PUFFS FLAMIN' HOT": ("snack", "chips"),
    "CHEESE PUFFS ORIGINAL": ("snack", "chips"),
    "CHEESE PUFFS CRUNCHY": ("snack", "chips"),
    "CHEESE PUFFS XXTRA FLAMIN' HOT": ("snack", "chips"),
}

def piece_label(name):
    """Return a display label like '~10 pieces · gummy' or 'Full Bag · chips'."""
    import re as _re
    key = _re.sub(r'\s+', ' ', name).strip().upper()
    entry = PIECES.get(key)
    if not entry:
        # Try without spaces (handles "PINE APPLE" vs "PINEAPPLE")
        nospace = key.replace(' ', '')
        for k, v in PIECES.items():
            if k.replace(' ', '') == nospace:
                entry = v
                break
    if not entry:
        # Auto-default obvious snacks
        SNACK_WORDS = ['CHIPS','FUNYUNS','PUFFS','TAKIS','DOWEEDOS','CEREAL',
                       'FLAKES','CRACKERS','CORN CHIP','POTATO']
        if any(w in key for w in SNACK_WORDS):
            return 'Full Bag'
        return ''
    val, note = entry
    v = val.strip().lower()
    if v == 'snack':
        count = 'Full Bag'
    elif 'rope' in v:
        count = '1 Rope'
    elif 'belt' in v:
        count = '1 Belt'
    elif v.isdigit():
        n = int(v)
        count = '1 piece' if n == 1 else f'~{n} pieces'
    else:
        count = val
    if note:
        return f'{count} \u00b7 {note}'
    return count

def find_pieces_columns(header):
    """Locate PIECES PER UNIT and CATEGORY columns by header label."""
    pieces_idx = cat_idx = -1
    for i, h in enumerate(header):
        hl = h.strip().lower()
        if 'piece' in hl:
            pieces_idx = i
        elif hl in ('category','subcategory','sub category','type'):
            cat_idx = i
    return pieces_idx, cat_idx

def format_pieces(val, cat):
    """Build display label from raw pieces value + category, e.g. '~10 pieces \u00b7 gummy'."""
    val = (val or '').strip()
    cat = (cat or '').strip()
    if not val and not cat:
        return ''
    v = val.lower()
    if v == 'snack':
        count = 'Full Bag'
    elif 'rope' in v:
        count = '1 Rope'
    elif 'belt' in v:
        count = '1 Belt'
    elif v.isdigit():
        n = int(v)
        count = '1 piece' if n == 1 else f'~{n} pieces'
    elif val:
        count = val
    else:
        count = ''
    cat_disp = cat.lower() if cat else ''
    if count and cat_disp:
        return f'{count} \u00b7 {cat_disp}'
    return count or cat_disp

# Header-based column locator: set once per sheet from the PRODUCT NAME row.
_URL_COL_HINTS = {'pic': -1, 'coa': -1}

def set_url_columns_from_header(header):
    """Detect PICTURE and COA columns by their header labels (reliable regardless
    of whether both URLs are on the same domain)."""
    pic = coa = -1
    for i, h in enumerate(header):
        hl = str(h).strip().lower()
        if pic == -1 and ('picture' in hl or 'photo' in hl or 'image' in hl):
            pic = i
        if coa == -1 and 'coa' in hl and 'date' not in hl:
            coa = i
    _URL_COL_HINTS['pic'] = pic
    _URL_COL_HINTS['coa'] = coa
    return pic, coa

def find_url_columns(row):
    """Find picture and COA columns.
    1) Prefer the header-detected columns (set via set_url_columns_from_header).
    2) Fall back to URL sniffing, but handle the case where BOTH pic and COA are
       the same domain (e.g. two drive.google.com links) by taking them in order."""
    # Header-based first (most reliable)
    ph, ch = _URL_COL_HINTS['pic'], _URL_COL_HINTS['coa']
    if ph != -1 or ch != -1:
        # Only trust header cols if the cells actually hold something
        pic_ok = ph != -1 and ph < len(row) and row[ph].strip()
        coa_ok = ch != -1 and ch < len(row) and row[ch].strip()
        if pic_ok or coa_ok:
            return (ph if pic_ok else -1), (ch if coa_ok else -1)

    # Fallback: collect ALL url-bearing cells in order, then assign
    url_cols = []
    for i, cell in enumerate(row):
        c = cell.strip()
        if ('http' in c) and ('drive.google.com' in c or 'leadconnectorhq.com' in c
                or 'storage.googleapis.com' in c or 'filesafe.space' in c
                or 'shopify.com' in c or 'cdn.' in c or '.pdf' in c.lower()
                or 'images.' in c):
            url_cols.append(i)
    if not url_cols:
        return -1, -1
    if len(url_cols) == 1:
        # Single URL — assume it's the picture (COA optional now)
        return url_cols[0], -1
    # Two or more URLs: first = picture, second = COA (matches sheet column order)
    return url_cols[0], url_cols[1]

def _price_val(s):
    """Extract the leading dollar amount from a price string like '$100/10 UNITS' -> 100.0"""
    import re
    m = re.search(r'\$?\s*([\d,]+\.?\d*)', s.replace(',', ''))
    return float(m.group(1)) if m else 0.0

def strip_stars(name):
    """Remove surrounding *** from a section name: '***DOOBIES***' -> 'DOOBIES'."""
    return str(name).strip().strip('*').strip()

def is_junk_row(name):
    """True if this row is a repeated header or metadata — NOT a real product and
    NOT a section header. Note: '***DOOBIES***' style names are SECTION HEADERS,
    not junk — only a repeated 'PRODUCT NAME...' header or call/metadata is junk."""
    n = ' '.join(str(name).split()).strip().upper()
    if not n: return True
    if n.startswith('PRODUCT NAME'): return True   # repeated header row (even 'PRODUCT NAME ***KING***')
    if n.startswith('CALL ') or 'HEMP TO ORDER' in n: return True
    if n.startswith('LAST UPDATED'): return True
    return False


def is_tier_header_row(row):
    """True if this row carries price-tier COLUMN LABELS ('100 UNIT PRICE',
    'SINGLE UNIT PRICE') rather than product data.

    WHY THIS EXISTS: every pre-roll section has its OWN price ladder — King Size
    runs 1000/500/100/1 while Doobies and Hotties run 100/50/10/1. Those repeated
    header rows frequently arrive from the CSV export with a BLANK first cell,
    because the coloured section title sitting beside them is a merged cell and
    gviz only puts the value in the first row of a merge. The old parser skipped
    any row with an empty first cell, so the section below silently inherited the
    ladder above it and every quantity printed 10x too high.
    """
    for c in row:
        u = ' '.join(str(c).upper().split())
        if 'PRICE' in u and ('UNIT' in u or 'SINGLE' in u):
            return True
    return False


def adopt_tier_header(row, current):
    """If `row` carries tier labels, return the new tier columns (and refresh the
    picture/COA column hints). Otherwise return `current` unchanged."""
    if not is_tier_header_row(row):
        return current
    found = find_tier_columns(row)
    if found:
        set_url_columns_from_header(row)
        return found
    return current


def is_full_header_row(row):
    """True if this row is a section's own COLUMN-HEADER row — it names the
    CANNABINOID / QUANTITY AVAILABLE columns. Such a row is expected to carry its
    section's price ladder."""
    joined = ' '.join(str(c).upper() for c in row)
    return 'CANNABINOID' in joined and ('QUANTITY AVAILABLE' in joined or 'QTY AVAILABLE' in joined)


# Sections whose header row we saw but could not read a ladder from. Their
# products are published with NO prices rather than the previous section's
# numbers — a blank price is a phone call, a wrong price is a lawsuit.
UNRESOLVED_LADDERS = []


def ladder_for_section(row, current, tab, section):
    """Resolve the price ladder for a new section.

    If the section's own header row carries readable tier labels, use them.
    If it is plainly a header row but the labels are missing or unreadable,
    return [] — DO NOT fall through to the previous section's ladder. Inheriting
    silently is what published Doobies at "1,000 units for $1,700" when the sheet
    said 100."""
    found = find_tier_columns(row)
    if found:
        set_url_columns_from_header(row)
        return found
    mapped = ladder_from_map(section, current)
    if mapped:
        set_url_columns_from_header(row)
        return mapped
    if is_full_header_row(row):
        UNRESOLVED_LADDERS.append(f'{tab} / {section or "(unnamed section)"}')
        return []
    return current


def classify_row(row, header_has_cannabinoid_col=True):
    """Unified, defensive row classifier used by all parsers.
    Returns one of: 'junk', 'section', 'product', 'empty'.
    - empty:   no name at all
    - junk:    repeated 'PRODUCT NAME' header, CALL/metadata, 'LAST UPDATED'
    - section: has a name but no cannabinoid value (a divider/header), incl. ***X***
    - product: has a name AND a cannabinoid value
    This is intentionally forgiving: anything with a cannabinoid is a product,
    anything without is a section header (unless it's junk)."""
    if not row or not str(row[0]).strip():
        return 'empty'
    name = str(row[0]).strip()
    if is_junk_row(name):
        return 'junk'
    cann = str(row[1]).strip() if len(row) > 1 else ''
    if not cann:
        return 'section'
    return 'product'


def any_price_in_row(row):
    """True if any cell in the row holds a $ price (used by the audit + parsers)."""
    return any('$' in str(c) for c in row)


def find_price_columns(header):
    """Locate box-price and unit-price columns by their header labels.
    Returns (box_idx, unit_idx) or (-1,-1) if not found by label."""
    box_idx = unit_idx = -1
    for i, h in enumerate(header):
        hl = h.strip().lower()
        if 'box' in hl and 'price' in hl:
            box_idx = i
        elif ('single' in hl or 'per unit' in hl or 'single unit' in hl) and 'price' in hl:
            unit_idx = i
    return box_idx, unit_idx


def find_tier_columns(header):
    """Scan a header row and return an ordered list of (label, column_index) for
    every quantity-tier price column. Handles all the variants in the sheet:
      '1000 UNITS PRICE', '500 UNITS PRICE', '100 UNIT PRICE', '10UNIT PRICE',
      'SINGLE UNIT PRICE', 'PRICE PER UNIT', '50 UNIT PRICE', etc.
    The tier label shown to buyers is derived from the number (e.g. '1000u', '1u').
    """
    import re as _re
    tiers = []
    for i, h in enumerate(header):
        hl = str(h).strip()
        hu = ' '.join(hl.upper().split())   # collapse newlines inside a wrapped header cell
        if 'PRICE' not in hu:
            continue
        # Single-unit variants. NOTE: a bare 'PRICE' header (Edibles' legacy
        # free-text column like "$100/10 UNITS") is NOT a clean tier — skip it.
        if 'SINGLE' in hu or 'PER UNIT' in hu:
            tiers.append(('1u', i))
            continue
        if hu == 'PRICE':
            continue  # legacy combined column — ignore
        # Numbered tiers: pull the leading number (1000, 500, 100, 50, 10)
        m = _re.search(r'(\d+)\s*UNIT', hu)
        if m:
            n = m.group(1)
            tiers.append((f'{n}u', i))
    return tiers


def extract_tiers(row, tier_cols):
    """Given a row and the (label, idx) tier columns, return an ordered list of
    {'label','qty','price'} for the tiers that actually have a price in this row.
    Ordered biggest-qty first (best wholesale price shown first)."""
    out = []
    for label, idx in tier_cols:
        if idx >= len(row):
            continue
        cell = str(row[idx]).strip()
        if not cell or cell.upper() in ('N/A', 'NA', 'TBD', '-'):
            continue
        if '$' not in cell and not _re_price_digit(cell):
            continue
        # Skip combined free-text values like "$100/10 UNITS" — not a clean tier price.
        if '/' in cell or 'UNIT' in cell.upper():
            continue
        price = cell
        qty = int(label[:-1]) if label[:-1].isdigit() else 1
        out.append({'label': label, 'qty': qty, 'price': price})
    # Sort by qty descending (1000u first ... 1u last)
    out.sort(key=lambda t: -t['qty'])
    return out


def _re_price_digit(s):
    import re as _re
    return bool(_re.search(r'\d', str(s)))


def find_prices(row, pic_idx, coa_idx, box_col=-1, unit_col=-1):
    """Return (box_price, unit_price).
    Strategy:
    1. If labeled columns were found in the header, use them directly.
    2. Otherwise collect all $-cells, DISCARD any 'combined' price that contains
       '/' or 'UNIT' (e.g. '$100/10 UNITS' — that's the stale legacy column),
       then take the two clean prices: larger = box-of-10, smaller = single unit.
    """
    # 1. Labeled columns (most reliable)
    if box_col != -1 or unit_col != -1:
        box  = row[box_col].strip()  if 0 <= box_col  < len(row) else ''
        unit = row[unit_col].strip() if 0 <= unit_col < len(row) else ''
        if box or unit:
            if box and unit and _price_val(box) == _price_val(unit):
                return box, ''
            return box, unit
    # 2. Fallback: gather clean $-prices, dropping any combined "/UNITS" style value
    clean = []
    for i in range(2, len(row)):
        if i == pic_idx or i == coa_idx: continue
        cell = row[i].strip()
        if '$' not in cell: continue
        up = cell.upper()
        # Skip the stale combined price like "$100/10 UNITS"
        if '/' in cell or 'UNIT' in up:
            continue
        clean.append(cell)
    if not clean:
        # No clean prices — fall back to whatever single price exists
        for i in range(2, len(row)):
            if i == pic_idx or i == coa_idx: continue
            if '$' in row[i]:
                return row[i].strip(), ''
        return '', ''
    if len(clean) == 1:
        return clean[0], ''
    clean_sorted = sorted(clean, key=_price_val, reverse=True)
    box, unit = clean_sorted[0], clean_sorted[1]
    if _price_val(box) == _price_val(unit):
        return box, ''
    return box, unit

def parse_generic(rows, const_name):
    """Parse Extracts/Syrup/Topicals/GelCaps. Detects pic/COA columns by URL and
    captures ALL price tiers (50u/10u/1u etc.) by header label."""
    items = []
    _URL_COL_HINTS['pic'] = _URL_COL_HINTS['coa'] = -1  # reset per-tab
    tier_cols = []
    for row in rows:
        if not row: continue
        if not row[0].strip():
            tier_cols = adopt_tier_header(row, tier_cols)
            continue
        name = row[0].strip()
        # Header rows (top or combined section+header) carry the tier labels.
        if name.strip().upper().startswith('PRODUCT NAME') or _row_has_tier_header(row):
            row_tiers = find_tier_columns(row)
            if row_tiers:
                tier_cols = row_tiers
            set_url_columns_from_header(row)
            # If it's ALSO a *** section *** name, emit the divider.
            if name.startswith('*') and name.endswith('*'):
                items.append({'sec':True,'n':strip_stars(' '.join(name.split()))})
            continue
        if is_junk_row(name):
            continue
        cann = row[1].strip() if len(row)>1 else ''
        if not cann or cann.upper() == 'CANNABINOID':
            clean_name = strip_stars(' '.join(name.split()))
            tier_cols = adopt_tier_header(row, tier_cols)
            items.append({'sec':True,'n':clean_name})
            continue
        pic_idx, coa_idx = find_url_columns(row)
        pic_raw = row[pic_idx].strip() if pic_idx != -1 else ''
        coa     = row[coa_idx].strip() if coa_idx != -1 else ''
        tiers = extract_tiers(row, tier_cols)
        pic = get_pic(pic_raw)
        coa_na = said_none(coa)                # the cell said N/A on purpose
        coa = coa if is_valid_coa(coa) else ''
        cann_list = [x.strip() for x in re.split(r'[/,]', cann) if x.strip()]
        items.append({'sec':False,'n':name,'cann':cann,'cannList':cann_list,'size':'',
                      'tiers':tiers,'pic':pic,'coa':coa,'coaNA':coa_na,
                      'qty':row[2].strip() if len(row)>2 else ''})
    return items


def _row_has_tier_header(row):
    """True if this row carries price-tier column labels (e.g. a combined
    section+header row like ***EXTRACTS*** ... 50 UNITS PRICE)."""
    joined = ' '.join(str(c).upper() for c in row)
    return 'PRICE' in joined and 'UNIT' in joined and row[0].strip().startswith('*')

def build_generic_js(items, const_name):
    lines = [f'const {const_name}=[']
    for i,p in enumerate(items):
        comma = ',' if i < len(items)-1 else ''
        if p['sec']:
            lines.append(f'{{sec:true,n:"{esc(p["n"])}"}}{comma}')
        else:
            lines.append(f'{{n:"{esc(p["n"])}",cann:"{esc(p["cann"])}",cannList:{cann_js(p)},size:"{esc(p.get("size",""))}",tiers:{tiers_js(p)},pic:"{esc(p["pic"])}",coa:"{esc(p["coa"])}",note:""}}{comma}')
    lines.append('];')
    return '\n'.join(lines)

# ── ACCESS GATE AND PRODUCT SUPPRESSION ──────────────────────────────────────
#
#  Two independent switches, added 11 December 2026.
#
#  ── WHAT THE GATE IS, AND IS NOT ────────────────────────────────────────
#
#  CATALOG_GATE_PASSWORD puts a password screen in front of the catalog. It is
#  worth being precise about what that buys, because it is easy to assume it
#  buys more:
#
#    IT DOES stop casual visitors, competitors and crawlers from reading
#    wholesale pricing off the open web. That is a normal reason for a B2B
#    price list to sit behind a login, and it is the reason this exists.
#
#    IT DOES NOT secure anything. This is a static site. The product data,
#    the prices and this password all ship to the browser inside the page,
#    and anyone who opens View Source has them. A determined person is not
#    slowed down for a second.
#
#    IT DOES NOT change what the page is. A gated offer to sell is still an
#    offer to sell. If a product should not be listed, the fix is to not list
#    it — see CATALOG_PUBLISH_ONLY below — not to put a password in front of
#    it.
#
#  For a gate that actually holds, Netlify has server-side password protection
#  on its paid plans (Site settings → Access control). That one is checked
#  before any HTML leaves the server, so the page source never reaches an
#  unauthorised visitor. If the gate matters, use that and leave this off.
#
#  SHARED LINKS: by default the gate applies to everyone, including customers
#  opening a link a rep sent them. That makes the share feature much less
#  useful — the recipient hits a password wall. Set CATALOG_GATE_ALLOW_SHARED
#  to True to let ?s= links through, or hand the password out to accounts.
CATALOG_GATE_PASSWORD = 'MakeHempGreatAgain'
CATALOG_GATE_ALLOW_SHARED = False
CATALOG_GATE_HEADING = 'Wholesale access'
CATALOG_GATE_MESSAGE = ('This price list is for established wholesale accounts. '
                        'Enter the access password to continue, or contact your rep.')

#  ── WHICH PRODUCT LINES PUBLISH ─────────────────────────────────────────
#
#  Empty list = publish everything, which is the behaviour this file had
#  before. Otherwise ONLY the named tabs are published and the rest are
#  emitted as empty arrays, so the catalog builds normally with those
#  categories simply absent.
#
#  The tab names are the constant names: FLOWER, PREROLL, VAPE, EDIBLES,
#  EXTRACTS, SYRUP, TOPICALS, GELCAPS.
#
#  Set after 11 December 2026 this is how a non-compliant line comes off the
#  public site in one build, without deleting anything from the spreadsheet.
#  The sheet keeps every row; only publication stops. Reversing it is one edit.
#
#     CATALOG_PUBLISH_ONLY = []                         # everything
#     CATALOG_PUBLISH_ONLY = ['TOPICALS', 'GELCAPS']    # CBD lines only
#     CATALOG_PUBLISH_ONLY = ['NONE']                   # nothing at all
#
#  SET 2026-12-11, the night the federal hemp definition changed.
#
#  FLOWER, PREROLL, VAPE, EDIBLES, EXTRACTS and SYRUP no longer publish. Every
#  one of them falls outside the hemp definition as of this date — flower and
#  pre-rolls on total THC inclusive of THCA, edibles and syrup on the 0.4 mg
#  per-container cap, the vapes since 12 November on cannabinoids the plant
#  cannot produce. A public, priced, standing offer to ship them is not a thing
#  to leave up while it gets sorted out.
#
#  TOPICALS and GELCAPS still publish. CBD is not banned by name and these are
#  plausibly inside the definition — but "plausibly" is doing real work there,
#  because the current COAs were run against a delta-9 test that no longer
#  exists and cannot speak to total THC. When fresh panels come back these are
#  either confirmed or they come down too. To go fully dark before then, set
#  this to ['NONE'].
#
#  Nothing was deleted. Every row is still on the spreadsheet; only publication
#  stopped. Reversing it is one edit.
CATALOG_PUBLISH_ONLY = ['TOPICALS', 'GELCAPS']

#  Shown at the top of the catalog whenever CATALOG_PUBLISH_ONLY is narrowing
#  what publishes, so the page explains itself rather than looking broken.
CATALOG_SUPPRESSED_NOTICE = (
    'Parts of our catalog are temporarily unavailable while we complete '
    'compliance review. Please contact your rep for current availability.')


def suppress_tab(const_name, js, log=True):
    """Return an empty array for a tab that is not publishing.

    Takes the already-built JS so the caller does not have to care whether a
    tab is suppressed — it passes everything through this and gets back either
    what it gave or an empty array.
    """
    allow = [t.strip().upper() for t in (CATALOG_PUBLISH_ONLY or []) if t.strip()]
    if not allow:
        return js
    if const_name.upper() in allow:
        return js
    if log:
        print(f'    [SUPPRESSED] {const_name} is not published this build')
    return f'const {const_name}=[];'


GATE_HTML = r"""<!-- EHF-GATE -->
<style>
#ehfGate{position:fixed;inset:0;z-index:99999;background:#07120C;display:flex;
  align-items:center;justify-content:center;padding:24px;
  font-family:'DM Sans',system-ui,-apple-system,sans-serif}
#ehfGate.off{display:none}
#ehfGate .gcard{width:100%;max-width:420px;background:#0C1B12;
  border:1px solid rgba(201,162,39,.3);border-radius:16px;padding:30px 26px;
  box-shadow:0 20px 60px rgba(0,0,0,.5)}
#ehfGate h2{margin:0 0 6px;font-size:20px;color:#fff;font-weight:800;letter-spacing:-.01em}
#ehfGate .gbrand{font-size:10px;letter-spacing:.22em;text-transform:uppercase;
  color:#C9A227;font-weight:800;margin-bottom:16px}
#ehfGate p{margin:0 0 18px;font-size:14px;line-height:1.65;color:#8FA896}
#ehfGate input{width:100%;box-sizing:border-box;background:#12261B;
  border:1px solid rgba(255,255,255,.16);border-radius:10px;padding:14px;
  color:#fff;font-size:16px;font-family:inherit;min-height:50px}
#ehfGate input:focus{outline:none;border-color:#C9A227}
#ehfGate button{width:100%;margin-top:10px;background:linear-gradient(96deg,#C9A227,#A5872B);
  color:#1A1400;border:0;border-radius:11px;padding:15px;font-size:15px;font-weight:800;
  font-family:inherit;cursor:pointer;min-height:50px}
#ehfGate .gerr{margin-top:12px;font-size:13.5px;color:#E8927C;display:none}
#ehfGate .gerr.on{display:block}
#ehfGate .ghelp{margin-top:18px;font-size:12.5px;line-height:1.7;color:#6E8678}
#ehfGate .ghelp a{color:#C9A227;text-decoration:none}
</style>
<div id="ehfGate" role="dialog" aria-modal="true" aria-labelledby="ehfGateH">
  <div class="gcard">
    <div class="gbrand">Exclusive Hemp Farms</div>
    <h2 id="ehfGateH">__HEADING__</h2>
    <p>__MESSAGE__</p>
    <form id="ehfGateF" autocomplete="off">
      <input id="ehfGateP" type="password" placeholder="Access password"
             aria-label="Access password" autocomplete="current-password">
      <button type="submit">Enter</button>
      <div class="gerr" id="ehfGateE">That password is not right.</div>
    </form>
    <div class="ghelp">Don't have it? Call <a href="tel:4084444367">(408)&nbsp;444-HEMP</a>
      or ask your rep.</div>
  </div>
</div>
<script>
/* Access gate.
   Cosmetic by construction — see the long note in build.py. This keeps
   wholesale pricing off the open web; it is not access control, because on a
   static site the page source holds everything including this check. Netlify's
   own server-side password protection is the real version. */
(function(){
  var PW = '__PASSWORD__';
  var ALLOW_SHARED = __ALLOW_SHARED__;
  var KEY = 'ehfGateOk';
  var g = document.getElementById('ehfGate');
  if (!g) return;

  function openUp(){
    g.className = 'off';
    try { document.documentElement.style.overflow = ''; } catch(e){}
  }

  try {
    if (localStorage.getItem(KEY) === '1') { openUp(); return; }
  } catch(e){}

  /* A customer opening a link a rep sent them has not been given the password.
     With this on, those links go straight through; with it off they do not,
     and the share feature only works for people who already hold it. */
  try {
    if (ALLOW_SHARED && /[?&]s=/.test(location.search)) { openUp(); return; }
  } catch(e){}

  try { document.documentElement.style.overflow = 'hidden'; } catch(e){}

  var f = document.getElementById('ehfGateF');
  var inp = document.getElementById('ehfGateP');
  var err = document.getElementById('ehfGateE');
  if (f) f.addEventListener('submit', function(e){
    e.preventDefault();
    var v = String((inp && inp.value) || '').trim();
    if (v.toLowerCase() === PW.toLowerCase()){
      try { localStorage.setItem(KEY, '1'); } catch(e2){}
      openUp();
    } else {
      if (err) err.className = 'gerr on';
      if (inp){ inp.value = ''; inp.focus(); }
    }
  });
  setTimeout(function(){ try { inp && inp.focus(); } catch(e){} }, 120);
})();
</script>
<!-- /EHF-GATE -->"""


def gate_html():
    """The gate markup, or '' when no password is set."""
    pw = (CATALOG_GATE_PASSWORD or '').strip()
    if not pw:
        return ''
    return (GATE_HTML
            .replace('__PASSWORD__', pw.replace('\\', '\\\\').replace("'", "\\'"))
            .replace('__ALLOW_SHARED__', 'true' if CATALOG_GATE_ALLOW_SHARED else 'false')
            .replace('__HEADING__', html_escape(CATALOG_GATE_HEADING))
            .replace('__MESSAGE__', html_escape(CATALOG_GATE_MESSAGE)))


def html_escape(s):
    return (str(s).replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;').replace('"', '&quot;'))


SUPPRESSED_NOTICE_HTML = r"""<!-- EHF-SUPPRESSED -->
<div style="background:linear-gradient(94deg,#1A1400,#2E2408 46%,#1A1400);
  border-bottom:1px solid rgba(201,162,39,.4);padding:11px 16px;position:relative;z-index:30;
  font-family:'DM Sans',system-ui,sans-serif">
  <div style="max-width:1180px;margin:0 auto;display:flex;align-items:center;gap:13px;
    flex-wrap:wrap">
    <span style="flex:0 0 auto;background:#C9A227;color:#1A1400;border-radius:5px;
      padding:3px 9px;font-size:10px;font-weight:900;letter-spacing:.13em;
      text-transform:uppercase">Notice</span>
    <span style="flex:1;min-width:200px;font-size:14px;line-height:1.5;color:#F0E2BC"
      >__NOTICE__</span>
  </div>
</div>
<!-- /EHF-SUPPRESSED -->"""


def suppressed_notice_html():
    allow = [t.strip().upper() for t in (CATALOG_PUBLISH_ONLY or []) if t.strip()]
    if not allow:
        return ''
    return SUPPRESSED_NOTICE_HTML.replace('__NOTICE__', html_escape(CATALOG_SUPPRESSED_NOTICE))


# ── CATALOG SHARING ──────────────────────────────────────────────────────────
#
#  A rep opens the catalog, ticks what they want to send, and gets a link for a
#  text, an email or a social post. The customer who opens that link sees the
#  live catalog cut down to exactly what was sent — live, so the price and the
#  stock are whatever they are today, not whatever they were when the link was
#  made. Every share is logged to the invoice system, so the owner can see what
#  went out, from whom, on which channel, and whether anybody opened it.
#
#  ── WHY THIS IS SPLIT IN TWO ─────────────────────────────────────────────
#
#  share_runtime_js() is injected INTO the script that declares the product
#  arrays, immediately after them, by the same inject() call that writes
#  GELCAPS. Two reasons, both load-bearing:
#
#    1. It has to run after the arrays exist and before the page renders them.
#       Filtering a shared view means cutting those arrays down, and they are
#       declared `const`. A const binding cannot be reassigned — but the array
#       it points at is perfectly mutable, so the filter splices in place.
#       There is no other way in without editing index.html by hand.
#
#    2. Anything placed BETWEEN `const GELCAPS=[` and `const TABS=` is deleted
#       by inject() on the next build, because that is precisely the span
#       inject() replaces. Appending to the injected payload instead means the
#       runtime is rewritten every build and can never go stale or be lost.
#
#  SHARE_UI_HTML is the interface, and goes in before </body> where it can see
#  a finished DOM. It is wrapped in sentinel comments and stripped by
#  clean_index() on every build, so editing it cannot stack up copies the way
#  the checkout block did.
#
#  Neither half knows anything about index.html's own markup. The picker builds
#  its own list from the product arrays rather than reading the page's product
#  cards, so a redesign of the catalog cannot break it.

SHARE_CORE_JS = r"""
/* ── SHARE SELECTION MODEL ─────────────────────────────────────────────────
   A SELECTION is an array of tokens. Each token is one of:
       ['*']                            the whole catalog
       [tabKey]                         a whole category
       [tabKey, line]                   a whole product line
       [tabKey, line, [names...]]       named products within one line
   `line` is '' for products sitting above any line marker in a tab.

   Products are GROUPED by line rather than listed one token each: thirty
   strains ticked out of one line produced a 1,708-character link when every
   token repeated the tab key and the line name. Grouping brings that to 1,092,
   which is the difference between a link that survives being texted and one
   that gets mangled.

   Products are identified BY NAME, never by row position. Positions encode far
   smaller, but this catalog is rebuilt from a spreadsheet twice a day — a link
   opened two days later would quietly point at whatever had moved into that
   row. */

var SH_TABS = [
  { k:'fl', arr:'FLOWER',   label:'THCa Flower',
    aliases:['thca flower','thca','flower'] },
  { k:'pr', arr:'PREROLL',  label:'Pre-Rolls',
    aliases:['pre rolls','pre-rolls','prerolls','pre roll','pre-roll','preroll'] },
  { k:'vp', arr:'VAPE',     label:'Vapes',
    aliases:['vapes','vape','disposables','disposable'] },
  { k:'ed', arr:'EDIBLES',  label:'Edibles',
    aliases:['edibles','edible','candy','gummies'] },
  { k:'ex', arr:'EXTRACTS', label:'Extracts',
    aliases:['extracts','extract','concentrates','concentrate','dabs'] },
  { k:'sy', arr:'SYRUP',    label:'Syrup',
    aliases:['syrup','syrups','lean'] },
  { k:'tp', arr:'TOPICALS', label:'Topicals',
    aliases:['topicals','topical','cbd topicals'] },
  { k:'gc', arr:'GELCAPS',  label:'Gel Caps & Tinctures',
    aliases:['gel caps','gelcaps','gel capsules','capsules','tinctures','tincture'] }
];

function shTabByKey(k){
  for (var i=0;i<SH_TABS.length;i++) if (SH_TABS[i].k === k) return SH_TABS[i];
  return null;
}

/* Turn the flat catalog arrays into category -> line -> product. A tab whose
   array is missing or empty is left out rather than shown as an empty heading:
   the catalog does not always carry every tab. */
function shTree(get){
  var out = [];
  for (var t=0;t<SH_TABS.length;t++){
    var def = SH_TABS[t], arr = null;
    try { arr = get(def.arr); } catch(e){ arr = null; }
    if (!arr || !arr.length) continue;

    var lines = [], cur = null;
    for (var i=0;i<arr.length;i++){
      var row = arr[i];
      if (!row) continue;
      if (row.sec){ cur = { name:String(row.n||''), items:[] }; lines.push(cur); continue; }
      if (!row.n) continue;
      /* Products listed above the first line marker still have to go
         somewhere, or they would be unshareable. */
      if (!cur){ cur = { name:'', items:[] }; lines.push(cur); }
      cur.items.push({ n:String(row.n) });
    }
    /* Drop line headings carrying nothing. The sheet has a few, and an empty
       heading in the picker looks like a bug. */
    lines = lines.filter(function(l){ return l.items.length; });
    if (!lines.length) continue;

    var count = 0;
    for (var L=0;L<lines.length;L++) count += lines[L].items.length;
    out.push({ k:def.k, label:def.label, lines:lines, count:count });
  }
  return out;
}

/* Shorten a selection without changing what it means. A share link goes into a
   text message, so length is a feature: a full line becomes the line, a full
   category becomes the category, everything becomes everything. This is also
   what makes "share one item" and "share a whole product line" the same code
   path — the shape of the link follows from what was ticked, not from which
   button was pressed. */
function shCollapse(keys, tree){
  var set = {};
  for (var i=0;i<keys.length;i++) set[keys[i]] = true;

  var tokens = [], fullTabs = 0, anyTab = false;
  for (var t=0;t<tree.length;t++){
    var tab = tree[t], tabTokens = [], fullLines = 0;

    for (var L=0;L<tab.lines.length;L++){
      var line = tab.lines[L], hits = [];
      for (var p=0;p<line.items.length;p++){
        if (set[tab.k + '\u0000' + line.name + '\u0000' + line.items[p].n])
          hits.push(line.items[p].n);
      }
      if (!hits.length) continue;
      if (hits.length === line.items.length){ tabTokens.push([tab.k, line.name]); fullLines++; }
      else { tabTokens.push([tab.k, line.name, hits]); }
    }

    if (!tabTokens.length) continue;
    anyTab = true;
    if (fullLines === tab.lines.length){ tokens.push([tab.k]); fullTabs++; }
    else { tokens = tokens.concat(tabTokens); }
  }

  if (anyTab && fullTabs === tree.length && tree.length) return [['*']];
  return tokens;
}

/* base64url over compact JSON.

   Product names contain spaces, ampersands and slashes, and a static host
   gives us nothing but a URL. Encoding each name separately meant two layers
   of percent-escaping and a class of bug where a name containing the
   separator split a token in half. One opaque blob has none of that, at the
   cost of not being readable by eye — which a customer was never going to do.
   'all' is special-cased so the commonest link stays legible. */
function shUtf8(str){
  var out = [];
  for (var i=0;i<str.length;i++){
    var c = str.charCodeAt(i);
    if (c < 0x80) out.push(c);
    else if (c < 0x800){ out.push(0xc0|(c>>6), 0x80|(c&63)); }
    else { out.push(0xe0|(c>>12), 0x80|((c>>6)&63), 0x80|(c&63)); }
  }
  return out;
}
function shUtf8dec(b){
  var out = '', i = 0;
  while (i < b.length){
    var c = b[i++];
    if (c < 0x80) out += String.fromCharCode(c);
    else if (c > 0xbf && c < 0xe0) out += String.fromCharCode(((c&31)<<6) | (b[i++]&63));
    else out += String.fromCharCode(((c&15)<<12) | ((b[i++]&63)<<6) | (b[i++]&63));
  }
  return out;
}
var SH_B64A = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_';
function shB64enc(s){
  var bytes = shUtf8(s), out = '';
  for (var i=0;i<bytes.length;i+=3){
    var b0=bytes[i], b1=bytes[i+1], b2=bytes[i+2];
    out += SH_B64A[b0>>2];
    out += SH_B64A[((b0&3)<<4) | ((b1===undefined?0:b1)>>4)];
    if (b1===undefined) break;
    out += SH_B64A[((b1&15)<<2) | ((b2===undefined?0:b2)>>6)];
    if (b2===undefined) break;
    out += SH_B64A[b2&63];
  }
  return out;
}
function shB64dec(s){
  var idx = {}, i;
  for (i=0;i<SH_B64A.length;i++) idx[SH_B64A[i]] = i;
  var bytes = [], acc = 0, bits = 0;
  for (i=0;i<s.length;i++){
    var v = idx[s[i]];
    if (v === undefined) continue;
    acc = (acc<<6) | v; bits += 6;
    if (bits >= 8){ bits -= 8; bytes.push((acc >> bits) & 255); }
  }
  return shUtf8dec(bytes);
}

function shEncode(tokens){
  if (!tokens || !tokens.length) return '';
  if (tokens.length === 1 && tokens[0][0] === '*') return 'all';
  return shB64enc(JSON.stringify(tokens));
}
function shDecode(s){
  s = String(s||'').trim();
  if (!s) return [];
  if (s === 'all' || s === '*') return [['*']];
  try {
    var v = JSON.parse(shB64dec(s));
    var isArr = function(x){ return Object.prototype.toString.call(x) === '[object Array]'; };
    if (!isArr(v)) return [];
    var out = [];
    for (var i=0;i<v.length;i++){
      var tk = v[i];
      if (!isArr(tk) || !tk.length) continue;
      if (tk.length >= 3){
        /* The third slot is a list of names. A bare string is accepted too, so
           any link minted before products were grouped still opens. */
        var names = isArr(tk[2]) ? tk[2] : [tk[2]], clean = [];
        for (var j=0;j<names.length;j++){ if (names[j]==null) continue; clean.push(String(names[j])); }
        if (!clean.length) continue;
        out.push([String(tk[0]), String(tk[1]==null?'':tk[1]), clean]);
      } else if (tk.length === 2){ out.push([String(tk[0]), String(tk[1]==null?'':tk[1])]); }
      else { out.push([String(tk[0])]); }
    }
    return out;
  } catch(e){ return []; }
}

/* Does this selection want this product? */
function shWants(tokens, tabKey, lineName, productName){
  for (var i=0;i<tokens.length;i++){
    var tk = tokens[i];
    if (tk[0] === '*') return true;
    if (tk[0] !== tabKey) continue;
    if (tk.length === 1) return true;
    if (tk[1] !== lineName) continue;
    if (tk.length === 2) return true;
    var names = tk[2];
    /* Tolerate a bare string where a list is expected. shDecode normalises it,
       but tokens get built by hand in places, and iterating a string's
       characters would match nothing while looking like it worked. */
    if (typeof names === 'string'){ if (names === productName) return true; continue; }
    for (var j=0;j<names.length;j++) if (names[j] === productName) return true;
  }
  return false;
}

/* Cut a catalog array down to the selection, IN PLACE — see the note above on
   why in place. Returns how many products survived, so the caller can tell
   which tabs are now empty. */
function shFilterArray(arr, tokens, tabKey){
  if (!arr || !arr.length) return 0;
  var keep = [], kept = 0;
  /* `cur` is the line heading in force, kept for its NAME. `curEmitted` says
     whether that heading has already been written out. These were one variable
     to begin with, and a trailing flush re-emitted the heading it had already
     written, so every filtered tab ended with a duplicate heading and nothing
     under it. Two names, because the flag answered two different questions. */
  var cur = null, curEmitted = false;
  for (var i=0;i<arr.length;i++){
    var row = arr[i];
    if (!row) continue;
    if (row.sec){ cur = row; curEmitted = false; continue; }
    if (!row.n) continue;
    var lineName = cur ? String(cur.n||'') : '';
    if (!shWants(tokens, tabKey, lineName, String(row.n))) continue;
    if (cur && !curEmitted){ keep.push(cur); curEmitted = true; }
    keep.push(row);
    kept++;
  }
  arr.length = 0;
  for (var j=0;j<keep.length;j++) arr.push(keep[j]);
  return kept;
}

/* What is being sent, in words — for the share log and for the message itself.
   The log is the owner's only view of this, so it has to read like something
   rather than like a list of tokens. */
function shLabel(tokens, tree){
  if (!tokens || !tokens.length) return '';
  if (tokens[0][0] === '*') return 'The full catalog';
  var byTab = {}, order = [];
  for (var i=0;i<tokens.length;i++){
    var tk = tokens[i];
    if (!byTab[tk[0]]){ byTab[tk[0]] = []; order.push(tk[0]); }
    byTab[tk[0]].push(tk);
  }
  var parts = [];
  for (var o=0;o<order.length;o++){
    var k = order[o], list = byTab[k];
    var def = shTabByKey(k), name = def ? def.label : k;
    if (list.length === 1 && list[0].length === 1){ parts.push(name + ' (all)'); continue; }
    var lines = [], items = [];
    for (var j=0;j<list.length;j++){
      if (list[j].length === 2) lines.push(list[j][1] || name);
      else if (list[j].length >= 3) items = items.concat(list[j][2]);
    }
    var bits = [];
    if (lines.length) bits.push(lines.join(', '));
    if (items.length && items.length <= 3) bits.push(items.join(', '));
    else if (items.length) bits.push(items.length + ' items');
    parts.push(name + ': ' + bits.join(' + '));
  }
  return parts.join(' · ');
}

/* How many individual products a selection resolves to. */
function shCount(tokens, tree){
  var n = 0;
  for (var t=0;t<tree.length;t++){
    var tab = tree[t];
    for (var L=0;L<tab.lines.length;L++){
      var line = tab.lines[L];
      for (var p=0;p<line.items.length;p++)
        if (shWants(tokens, tab.k, line.name, line.items[p].n)) n++;
    }
  }
  return n;
}
"""

SHARE_BOOT_JS = r"""
/* ── SHARE BOOT ───────────────────────────────────────────────────────────
   Runs here, between the product arrays and the page's renderer, because this
   is the only point at which a shared view can be filtered: after the arrays
   exist, before anything has drawn them. */
var SH = (function(){
  function get(name){
    try {
      switch(name){
        case 'FLOWER':   return (typeof FLOWER   !== 'undefined') ? FLOWER   : null;
        case 'PREROLL':  return (typeof PREROLL  !== 'undefined') ? PREROLL  : null;
        case 'VAPE':     return (typeof VAPE     !== 'undefined') ? VAPE     : null;
        case 'EDIBLES':  return (typeof EDIBLES  !== 'undefined') ? EDIBLES  : null;
        case 'EXTRACTS': return (typeof EXTRACTS !== 'undefined') ? EXTRACTS : null;
        case 'SYRUP':    return (typeof SYRUP    !== 'undefined') ? SYRUP    : null;
        case 'TOPICALS': return (typeof TOPICALS !== 'undefined') ? TOPICALS : null;
        case 'GELCAPS':  return (typeof GELCAPS  !== 'undefined') ? GELCAPS  : null;
      }
    } catch(e){}
    return null;
  }

  var state = { tree:[], tokens:[], shared:false, stale:false, kept:{}, total:0,
                repTag:'', shareKey:'', repMode:false, label:'' };

  try {
    var qs = {};
    try {
      var raw = String(location.search || '').replace(/^\?/, '');
      raw.split('&').forEach(function(pair){
        if (!pair) return;
        var eqi = pair.indexOf('=');
        var k = eqi < 0 ? pair : pair.slice(0, eqi);
        var v = eqi < 0 ? ''   : pair.slice(eqi + 1);
        try { qs[decodeURIComponent(k)] = decodeURIComponent(v.replace(/\+/g, ' ')); }
        catch(e){ qs[k] = v; }
      });
    } catch(e){}

    /* The rep's own link carries their share key in the FRAGMENT, not the query
       string: a fragment is never sent to a web server, never lands in an
       access log, and is not passed in a Referer header. It is lifted into
       localStorage and then wiped from the address bar, so a rep who copies the
       URL out of the bar cannot accidentally hand their key to a customer.

       The key only proves who made a share. It opens nothing, grants no
       pricing, and is not the rep's access code — see the long note in
       Code.gs about why those must never be the same string. */
    var km = String(location.hash || '').match(/[#&]sharekey=([^&]+)/);
    if (km){
      try {
        localStorage.setItem('ehfShareKey', decodeURIComponent(km[1]));
        if (qs.rep) localStorage.setItem('ehfShareTag', qs.rep);
      } catch(e){}
      try { history.replaceState(null, '', location.pathname + location.search); }
      catch(e){ try { location.hash = ''; } catch(e2){} }
    }
    try {
      state.shareKey = localStorage.getItem('ehfShareKey') || '';
      state.repTag   = qs.rep || localStorage.getItem('ehfShareTag') || '';
      /* A rep whose key is stored on this device sees the share controls. A
         customer never has one, so a customer never sees them. */
      state.repMode  = !!state.shareKey;
    } catch(e){}

    /* The tree is built BEFORE filtering, so the picker always offers the whole
       catalog even when the page itself is showing a cut-down view. */
    state.tree = shTree(get);

    if (qs.s){
      var tokens = shDecode(qs.s);
      if (tokens.length){
        state.tokens = tokens;
        state.shared = true;
        state.label  = shLabel(tokens, state.tree);

        /* Snapshot every array BEFORE touching it.
           A link can decode perfectly and still match nothing: the catalog is
           rebuilt from a spreadsheet twice a day, so a product renamed after
           the link was sent simply is not there any more. The fallback for
           that is to show the whole catalog and say why — which means the
           original rows have to still be available to put back.

           Without these snapshots the fallback was a lie: `shared` was set
           back to false, but the arrays had already been spliced empty, so the
           customer got the blank page anyway. A snapshot is a copy of the row
           POINTERS, not of the rows, so it costs almost nothing. */
        var snaps = [];
        for (var i=0;i<SH_TABS.length;i++){
          var def = SH_TABS[i], arr = get(def.arr);
          if (!arr) continue;
          snaps.push({ arr:arr, rows:arr.slice() });
          state.kept[def.k] = shFilterArray(arr, tokens, def.k);
          state.total += state.kept[def.k];
        }

        if (state.total === 0){
          for (var r=0;r<snaps.length;r++){
            var a = snaps[r].arr, rows = snaps[r].rows;
            a.length = 0;
            for (var q=0;q<rows.length;q++) a.push(rows[q]);
          }
          state.shared = false;
          state.tokens = [];
          state.kept   = {};
          state.label  = '';
          state.stale  = true;
        }
      }
    }
  } catch(e){ /* never let sharing take the catalog down with it */ }

  return { state:state, get:get };
})();
"""


def share_runtime_js():
    """The share model plus the boot step, as raw JS for the data script block.

    Returned as one string so inject() rewrites it on every build — see the
    note above about anything between GELCAPS and TABS being replaced.
    """
    return SHARE_CORE_JS + '\n' + SHARE_BOOT_JS


# ── THE SHARE INTERFACE ──────────────────────────────────────────────────────
#  Goes in before </body>, wrapped in sentinels so clean_index() can strip the
#  previous copy on every build. Reads nothing from index.html's own markup:
#  the picker builds its own list from the product arrays, so the catalog can
#  be redesigned without breaking it.
SHARE_UI_HTML = r"""<!-- EHF-SHARE -->
<style>
/* Palette taken from the checkout block so this does not look bolted on. */
.shfab{position:fixed;right:16px;bottom:16px;z-index:9500;display:none;
  align-items:center;gap:9px;background:linear-gradient(96deg,#C9A227,#A5872B);
  color:#1A1400;border:0;border-radius:999px;padding:14px 20px;font-weight:800;
  font-size:15px;font-family:'DM Sans',sans-serif;cursor:pointer;
  box-shadow:0 8px 28px rgba(0,0,0,.45);min-height:48px}
.shfab.on{display:flex}
.shfab-n{background:rgba(0,0,0,.26);border-radius:999px;padding:2px 9px;font-size:13px}
.shwrap{position:fixed;inset:0;z-index:9600;display:none;background:rgba(3,10,6,.78);
  -webkit-backdrop-filter:blur(3px);backdrop-filter:blur(3px)}
.shwrap.on{display:block}
.shpane{position:absolute;left:50%;transform:translateX(-50%);bottom:0;width:100%;
  max-width:620px;max-height:92vh;background:#0C1B12;border:1px solid rgba(201,162,39,.3);
  border-radius:18px 18px 0 0;display:flex;flex-direction:column;overflow:hidden;
  font-family:'DM Sans',sans-serif}
@media(min-width:680px){.shpane{bottom:4vh;border-radius:18px}}
.shhd{display:flex;align-items:center;gap:12px;padding:16px 18px;
  border-bottom:1px solid rgba(255,255,255,.09);flex:0 0 auto}
.shhd h3{margin:0;font-size:17px;color:#fff;font-weight:800;flex:1}
.shx{background:transparent;border:0;color:#8FA896;font-size:26px;line-height:1;
  cursor:pointer;padding:4px 8px;min-height:44px;min-width:44px}
.shx:hover{color:#fff}
.shsearch{flex:0 0 auto;padding:12px 18px 0}
.shsearch input{width:100%;box-sizing:border-box;background:#12261B;
  border:1px solid rgba(255,255,255,.14);border-radius:10px;padding:12px 14px;
  color:#fff;font-size:15px;font-family:inherit;min-height:46px}
.shsearch input::placeholder{color:#6E8678}
.shquick{flex:0 0 auto;display:flex;gap:8px;flex-wrap:wrap;padding:12px 18px 0}
.shchip{background:#12261B;border:1px solid rgba(255,255,255,.16);color:#C6D6C9;
  border-radius:999px;padding:9px 15px;font-size:13px;font-weight:600;cursor:pointer;
  font-family:inherit;min-height:40px}
.shchip:hover{border-color:rgba(201,162,39,.6);color:#fff}
.shchip.sel{background:rgba(201,162,39,.18);border-color:#C9A227;color:#F0DFA8}
.shbody{flex:1 1 auto;overflow-y:auto;-webkit-overflow-scrolling:touch;padding:12px 18px 18px}
.shcat{border:1px solid rgba(255,255,255,.09);border-radius:12px;margin-top:10px;overflow:hidden}
.shcat-hd{display:flex;align-items:center;gap:10px;padding:13px 14px;background:#12261B;cursor:pointer}
.shcat-nm{flex:1;font-weight:700;color:#fff;font-size:15px}
.shcat-ct{font-size:12px;color:#8FA896}
.shcat-ar{color:#8FA896;font-size:12px;transition:transform .18s;flex:0 0 auto}
.shcat.open .shcat-ar{transform:rotate(90deg)}
.shcat-bd{display:none;padding:4px 0 8px}
.shcat.open .shcat-bd{display:block}
.shline{padding:4px 0}
.shline-hd{display:flex;align-items:center;gap:10px;padding:8px 14px}
.shline-nm{flex:1;font-size:11px;letter-spacing:.17em;text-transform:uppercase;
  color:#C9A227;font-weight:700}
.shitem{display:flex;align-items:center;gap:10px;padding:9px 14px 9px 28px}
.shitem-nm{flex:1;color:#C6D6C9;font-size:14.5px;line-height:1.35}
.shcb{appearance:none;-webkit-appearance:none;flex:0 0 auto;width:22px;height:22px;
  border:1.5px solid rgba(255,255,255,.3);border-radius:5px;background:#0C1B12;
  cursor:pointer;position:relative;margin:0}
.shcb:checked{background:#C9A227;border-color:#C9A227}
.shcb:checked::after{content:'';position:absolute;left:6px;top:2px;width:5px;height:11px;
  border:solid #1A1400;border-width:0 2.5px 2.5px 0;transform:rotate(43deg)}
.shcb:indeterminate{background:rgba(201,162,39,.4);border-color:#C9A227}
.shcb:indeterminate::after{content:'';position:absolute;left:4px;top:9px;width:12px;height:0;
  border-top:2.5px solid #1A1400}
.shft{flex:0 0 auto;border-top:1px solid rgba(255,255,255,.09);padding:14px 18px;
  padding-bottom:calc(14px + env(safe-area-inset-bottom,0px));background:#0C1B12}
.shsum{font-size:13px;color:#8FA896;margin-bottom:10px;line-height:1.5}
.shsum b{color:#fff}
.shgo{width:100%;background:linear-gradient(96deg,#C9A227,#A5872B);color:#1A1400;
  border:0;border-radius:11px;padding:15px;font-size:16px;font-weight:800;
  font-family:inherit;cursor:pointer;min-height:50px}
.shgo:disabled{background:#1B3324;color:#5E7566;cursor:default}
.shmsg{width:100%;box-sizing:border-box;background:#12261B;border:1px solid rgba(255,255,255,.14);
  border-radius:10px;padding:12px 14px;color:#fff;font-size:14.5px;font-family:inherit;
  line-height:1.55;min-height:112px;resize:vertical}
.shgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(132px,1fr));gap:9px;margin-top:12px}
.shbtn{display:flex;align-items:center;justify-content:center;gap:8px;background:#12261B;
  border:1px solid rgba(255,255,255,.16);color:#fff;border-radius:11px;padding:14px 10px;
  font-size:14px;font-weight:700;font-family:inherit;cursor:pointer;text-decoration:none;
  min-height:50px;text-align:center}
.shbtn:hover{border-color:rgba(201,162,39,.6)}
.shbtn.pri{background:linear-gradient(96deg,#C9A227,#A5872B);color:#1A1400;border:0;
  grid-column:1/-1}
.shnote{font-size:12.5px;color:#8FA896;line-height:1.65;margin-top:12px}
.shlink{margin-top:12px;background:#0A160F;border:1px dashed rgba(255,255,255,.18);
  border-radius:9px;padding:11px 13px;font-family:ui-monospace,Menlo,monospace;
  font-size:11.5px;color:#9FB7A6;word-break:break-all;line-height:1.55}
.shtoast{position:fixed;left:50%;transform:translateX(-50%);bottom:84px;z-index:9700;
  background:#F0DFA8;color:#1A1400;border-radius:999px;padding:11px 20px;font-weight:700;
  font-size:14px;font-family:'DM Sans',sans-serif;display:none;
  box-shadow:0 6px 22px rgba(0,0,0,.4)}
.shtoast.on{display:block}
/* The bar a customer sees when they open a shared link. */
.shbar{background:linear-gradient(94deg,#1A1400,#2E2408 46%,#1A1400);
  border-bottom:1px solid rgba(201,162,39,.4);padding:11px 16px;position:relative;z-index:30}
.shbar-in{max-width:1180px;margin:0 auto;display:flex;align-items:center;gap:13px;flex-wrap:wrap;
  font-family:'DM Sans',sans-serif}
.shbar-tag{flex:0 0 auto;background:#C9A227;color:#1A1400;border-radius:5px;padding:3px 9px;
  font-size:10px;font-weight:900;letter-spacing:.13em;text-transform:uppercase}
.shbar-msg{flex:1;min-width:200px;font-size:14px;line-height:1.5;color:#F0E2BC}
.shbar-msg b{color:#fff}
.shbar-cta{flex:0 0 auto;background:rgba(201,162,39,.14);border:1px solid rgba(201,162,39,.5);
  color:#F0DFA8;border-radius:8px;padding:8px 15px;font-size:13px;font-weight:700;
  text-decoration:none;min-height:40px;display:flex;align-items:center}
.shbar-cta:hover{background:rgba(201,162,39,.26);color:#fff}
@media(max-width:640px){.shbar-msg{font-size:13.5px;flex:1 1 100%;order:3}.shbar-cta{margin-left:auto}}
</style>

<button class="shfab" id="shFab" onclick="shOpen()" aria-label="Share from the catalog">
  Share<span class="shfab-n" id="shFabN" style="display:none">0</span>
</button>
<div class="shwrap" id="shWrap" role="dialog" aria-modal="true" aria-labelledby="shTitle">
  <div class="shpane" id="shPane"></div>
</div>
<div class="shtoast" id="shToast"></div>

<script>
/* ── CATALOG SHARING: the interface ────────────────────────────────────────
   The model and the filtering live up in the data script (see share_runtime_js
   in build.py, and the note there on why). This is only the screen.

   Everything is wrapped so that a failure here cannot take the catalog with
   it: a rep who cannot share still has a working price list, which matters
   more than the share button. */
(function(){
  if (typeof SH === 'undefined' || !SH || !SH.state) return;
  var ST = SH.state;

  var EP  = (typeof APPS_SCRIPT_URL !== 'undefined') ? APPS_SCRIPT_URL : '';
  var SEC = (typeof CATALOG_SECRET  !== 'undefined') ? CATALOG_SECRET  : '';

  /* Ticked products, keyed tab\0line\0name — the same key shCollapse expects. */
  var picked = {};
  var openCats = {};
  var query = '';

  function esc(s){
    return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;')
      .replace(/>/g,'&gt;').replace(/"/g,'&quot;');
  }
  function key(k, line, n){ return k + '\u0000' + line + '\u0000' + n; }
  function nPicked(){ var n=0; for (var x in picked) if (picked[x]) n++; return n; }

  function toast(msg){
    var t = document.getElementById('shToast');
    if (!t) return;
    t.textContent = msg; t.className = 'shtoast on';
    setTimeout(function(){ t.className = 'shtoast'; }, 2600);
  }

  /* Fire-and-forget log. text/plain dodges the CORS preflight that Apps Script
     will not answer, and keepalive keeps the request alive while the browser is
     already navigating away to the Messages or Mail app. */
  function beacon(payload){
    if (!EP) return;
    try {
      payload.secret = SEC;
      fetch(EP, { method:'POST', headers:{'Content-Type':'text/plain;charset=utf-8'},
                  body: JSON.stringify(payload), keepalive:true })
        .then(function(){}, function(){});
    } catch(e){}
  }

  /* ── SELECTION HELPERS ─────────────────────────────────────────────── */
  function lineItems(tab, line){
    var out = [];
    for (var i=0;i<line.items.length;i++) out.push(key(tab.k, line.name, line.items[i].n));
    return out;
  }
  function tabItems(tab){
    var out = [];
    for (var L=0;L<tab.lines.length;L++) out = out.concat(lineItems(tab, tab.lines[L]));
    return out;
  }
  function allItems(){
    var out = [];
    for (var t=0;t<ST.tree.length;t++) out = out.concat(tabItems(ST.tree[t]));
    return out;
  }
  function setMany(keys, on){
    for (var i=0;i<keys.length;i++){ if (on) picked[keys[i]] = true; else delete picked[keys[i]]; }
  }
  function countOn(keys){
    var n = 0;
    for (var i=0;i<keys.length;i++) if (picked[keys[i]]) n++;
    return n;
  }

  function tokens(){ return shCollapse(Object.keys(picked), ST.tree); }

  function shareLink(sel, sid){
    var base = location.origin + location.pathname;
    var q = '?s=' + shEncode(sel);
    if (ST.repTag) q += '&rep=' + encodeURIComponent(ST.repTag);
    if (sid) q += '&sid=' + encodeURIComponent(sid);
    return base + q;
  }

  /* ── THE PICKER ────────────────────────────────────────────────────── */
  function matches(name){
    if (!query) return true;
    return String(name).toLowerCase().indexOf(query) >= 0;
  }

  function renderPicker(){
    var pane = document.getElementById('shPane');
    if (!pane) return;
    var total = 0;
    for (var t=0;t<ST.tree.length;t++) total += ST.tree[t].count;

    var h = '';
    h += '<div class="shhd"><h3 id="shTitle">Share from the catalog</h3>'
      +  '<button class="shx" onclick="shClose()" aria-label="Close">&times;</button></div>';
    h += '<div class="shsearch"><input id="shQ" type="search" placeholder="Search products…" '
      +  'value="' + esc(query) + '" autocomplete="off"></div>';

    var everything = allItems();
    var allOn = everything.length && countOn(everything) === everything.length;
    h += '<div class="shquick">'
      +  '<button class="shchip' + (allOn ? ' sel' : '') + '" onclick="shAll()">'
      +  (allOn ? '✓ ' : '') + 'Whole catalog</button>'
      +  '<button class="shchip" onclick="shNone()">Clear</button>'
      +  '</div>';

    h += '<div class="shbody" id="shBody">';
    var shown = 0;
    for (var ti=0; ti<ST.tree.length; ti++){
      var tab = ST.tree[ti];
      var tKeys = tabItems(tab), tOn = countOn(tKeys);

      /* With a search running, a category is only drawn if something in it
         matches — and it is forced open, so the hits are visible without
         another tap. */
      var visLines = [];
      for (var li=0; li<tab.lines.length; li++){
        var line = tab.lines[li];
        var items = line.items.filter(function(it){ return matches(it.n); });
        if (query && !items.length && !matches(line.name)) continue;
        if (query && !items.length && matches(line.name)) items = line.items;
        visLines.push({ line:line, items:items });
      }
      if (query && !visLines.length) continue;
      shown++;

      var isOpen = query ? true : !!openCats[tab.k];
      h += '<div class="shcat' + (isOpen ? ' open' : '') + '" id="shCat-' + tab.k + '">';
      h += '<div class="shcat-hd">'
        +  '<input class="shcb" type="checkbox" id="shTab-' + tab.k + '"'
        +  (tOn === tKeys.length ? ' checked' : '')
        +  ' onclick="event.stopPropagation();shTab(\'' + tab.k + '\',this.checked)"'
        +  ' aria-label="All ' + esc(tab.label) + '">'
        +  '<span class="shcat-nm" onclick="shToggleCat(\'' + tab.k + '\')">' + esc(tab.label) + '</span>'
        +  '<span class="shcat-ct" onclick="shToggleCat(\'' + tab.k + '\')">'
        +  (tOn ? tOn + ' of ' + tKeys.length : tKeys.length) + '</span>'
        +  '<span class="shcat-ar" onclick="shToggleCat(\'' + tab.k + '\')">▶</span>'
        +  '</div>';
      h += '<div class="shcat-bd">';
      for (var vi=0; vi<visLines.length; vi++){
        var vl = visLines[vi], lKeys = lineItems(tab, vl.line), lOn = countOn(lKeys);
        h += '<div class="shline">';
        if (vl.line.name){
          h += '<div class="shline-hd">'
            +  '<input class="shcb" type="checkbox"' + (lOn === lKeys.length ? ' checked' : '')
            +  ' onclick="shLine(this.getAttribute(\'data-tab\'),this.getAttribute(\'data-line\'),this.checked)"'
            +  ' data-tab="' + tab.k + '" data-line="' + esc(vl.line.name) + '"'
            +  ' aria-label="All ' + esc(vl.line.name) + '">'
            +  '<span class="shline-nm">' + esc(vl.line.name) + '</span>'
            +  '<span class="shcat-ct">' + (lOn ? lOn + '/' + lKeys.length : lKeys.length) + '</span>'
            +  '</div>';
        }
        for (var ii=0; ii<vl.items.length; ii++){
          var it = vl.items[ii], kk = key(tab.k, vl.line.name, it.n);
          /* The three parts of the identity go in as three attributes, and the
             key is rebuilt in JS.

             The composite key used to be written into one data- attribute. Its
             separator is U+0000, and an HTML parser replaces U+0000 with U+FFFD
             while tokenising — so the key read back out never matched the key
             built in JS. The item landed in `picked` (the footer counted it)
             but shCollapse could not find it, so the picker said "3 products"
             and the link carried two. Nothing threw. */
          h += '<label class="shitem">'
            +  '<input class="shcb" type="checkbox"' + (picked[kk] ? ' checked' : '')
            +  ' onclick="shItem(this.getAttribute(\'data-t\'),this.getAttribute(\'data-l\'),'
            +  'this.getAttribute(\'data-n\'),this.checked)"'
            +  ' data-t="' + esc(tab.k) + '" data-l="' + esc(vl.line.name) + '"'
            +  ' data-n="' + esc(it.n) + '">'
            +  '<span class="shitem-nm">' + esc(it.n) + '</span></label>';
        }
        h += '</div>';
      }
      h += '</div></div>';
    }
    if (!shown){
      h += '<div class="shnote" style="text-align:center;padding:28px 0">'
        +  'Nothing matches &ldquo;' + esc(query) + '&rdquo;.</div>';
    }
    h += '</div>';

    var n = nPicked();
    var sel = n ? tokens() : [];
    var lbl = n ? shLabel(sel, ST.tree) : '';
    h += '<div class="shft">';
    h += '<div class="shsum" id="shSum">'
      +  (n ? '<b>' + n + (n === 1 ? ' product' : ' products') + '</b> selected'
             + (lbl ? ' — ' + esc(lbl) : '')
           : 'Tick anything — one product, a whole line, a whole category, or the lot.')
      +  '</div>';
    h += '<button class="shgo" id="shGo"' + (n ? '' : ' disabled') + ' onclick="shNext()">'
      +  (n ? 'Choose how to send it' : 'Nothing selected yet') + '</button>';
    h += '</div>';

    pane.innerHTML = h;

    var q = document.getElementById('shQ');
    if (q){
      q.addEventListener('input', function(){
        query = String(this.value || '').toLowerCase().trim();
        var at = this.selectionStart;
        renderPicker();
        var q2 = document.getElementById('shQ');
        if (q2){ q2.focus(); try { q2.setSelectionRange(at, at); } catch(e){} }
      });
    }
    /* Indeterminate cannot be set from an HTML attribute, so the half-ticked
       state has to be applied after the markup lands. */
    for (var ci=0; ci<ST.tree.length; ci++){
      var tb = ST.tree[ci], ks = tabItems(tb), on = countOn(ks);
      var box = document.getElementById('shTab-' + tb.k);
      if (box) box.indeterminate = on > 0 && on < ks.length;
    }
    document.querySelectorAll('.shline-hd .shcb').forEach(function(box){
      var tk = box.getAttribute('data-tab'), ln = box.getAttribute('data-line');
      var tb = null;
      for (var i=0;i<ST.tree.length;i++) if (ST.tree[i].k === tk) tb = ST.tree[i];
      if (!tb) return;
      for (var L=0;L<tb.lines.length;L++){
        if (tb.lines[L].name !== ln) continue;
        var ks2 = lineItems(tb, tb.lines[L]), on2 = countOn(ks2);
        box.indeterminate = on2 > 0 && on2 < ks2.length;
      }
    });
  }

  /* ── THE SEND SCREEN ──────────────────────────────────────────────── */
  function renderSend(){
    var pane = document.getElementById('shPane');
    if (!pane) return;
    var sel = tokens();
    if (!sel.length){ renderPicker(); return; }

    var n = shCount(sel, ST.tree);
    var lbl = shLabel(sel, ST.tree);
    var sid = Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
    var link = shareLink(sel, sid);
    var msg = lbl + ' from Exclusive Hemp Farms — wholesale pricing, live stock:\n' + link;

    var h = '';
    h += '<div class="shhd">'
      +  '<button class="shx" onclick="shBack()" aria-label="Back" style="font-size:22px">&#8249;</button>'
      +  '<h3 id="shTitle">Send ' + n + (n === 1 ? ' product' : ' products') + '</h3>'
      +  '<button class="shx" onclick="shClose()" aria-label="Close">&times;</button></div>';
    h += '<div class="shbody">';
    h += '<div class="shsum" style="margin-bottom:10px">' + esc(lbl) + '</div>';
    h += '<textarea class="shmsg" id="shText" aria-label="Message">' + esc(msg) + '</textarea>';
    h += '<div class="shgrid">';
    if (navigator.share){
      h += '<button class="shbtn pri" onclick="shSend(\'share sheet\')">Share…</button>';
    }
    h += '<button class="shbtn" onclick="shSend(\'sms\')">Text</button>'
      +  '<button class="shbtn" onclick="shSend(\'email\')">Email</button>'
      +  '<button class="shbtn" onclick="shSend(\'whatsapp\')">WhatsApp</button>'
      +  '<button class="shbtn" onclick="shSend(\'copy\')">Copy link</button>'
      +  '<button class="shbtn" onclick="shSend(\'facebook\')">Facebook</button>'
      +  '<button class="shbtn" onclick="shSend(\'x\')">X</button>';
    h += '</div>';
    h += '<div class="shlink" id="shUrl">' + esc(link) + '</div>';
    h += '<div class="shnote">'
      +  'Whoever opens this sees the live catalog showing only what you picked — '
      +  'today’s prices and stock, not a snapshot.'
      + (navigator.share
          ? '<br><br>Instagram and TikTok have no web link to post to, so use <b>Share…</b> '
            + 'and pick the app from your phone’s own share sheet.'
          : '<br><br>For Instagram or TikTok, use <b>Copy link</b> and paste it into the app — '
            + 'this browser has no share sheet to hand off to.')
      + (link.length > 900
          ? '<br><br><b>This link is ' + link.length + ' characters.</b> It will work, but some '
            + 'apps shorten long links oddly. Sharing the whole line or category instead makes a '
            + 'much shorter one.'
          : '')
      +  '</div>';
    h += '</div>';
    h += '<div class="shft"><div class="shsum">Every share is recorded, so Scott can see what '
      +  'went out and whether it was opened.</div></div>';
    pane.innerHTML = h;
    pane.setAttribute('data-sid', sid);
    pane.setAttribute('data-link', link);
    pane.setAttribute('data-label', lbl);
    pane.setAttribute('data-count', String(n));
  }

  function doSend(channel){
    var pane = document.getElementById('shPane');
    if (!pane) return;
    var link = pane.getAttribute('data-link') || '';
    var sid  = pane.getAttribute('data-sid')  || '';
    var lbl  = pane.getAttribute('data-label') || '';
    var cnt  = Number(pane.getAttribute('data-count')) || 0;
    var ta   = document.getElementById('shText');
    var text = ta ? String(ta.value || '') : link;

    /* Logged BEFORE handing off, because handing off to Messages or Mail may
       navigate this page away and never come back. */
    beacon({ action:'catalogShare', sid:sid, rep:ST.repTag, key:ST.shareKey,
             channel:channel, label:lbl, count:cnt, link:link });

    try {
      if (channel === 'share sheet' && navigator.share){
        navigator.share({ title:'Exclusive Hemp Farms', text:text })
          .then(function(){}, function(){});
        return;
      }
      if (channel === 'copy'){
        var done = function(){ toast('Link copied'); };
        if (navigator.clipboard && navigator.clipboard.writeText){
          navigator.clipboard.writeText(link).then(done, function(){ legacyCopy(link, done); });
        } else { legacyCopy(link, done); }
        return;
      }
      var url;
      if (channel === 'sms')        url = 'sms:?&body=' + encodeURIComponent(text);
      else if (channel === 'email') url = 'mailto:?subject=' + encodeURIComponent(
                                          (lbl || 'Our catalog') + ' — Exclusive Hemp Farms')
                                        + '&body=' + encodeURIComponent(text);
      else if (channel === 'whatsapp') url = 'https://wa.me/?text=' + encodeURIComponent(text);
      else if (channel === 'facebook') url = 'https://www.facebook.com/sharer/sharer.php?u='
                                           + encodeURIComponent(link);
      else if (channel === 'x')     url = 'https://twitter.com/intent/tweet?url='
                                        + encodeURIComponent(link) + '&text='
                                        + encodeURIComponent(lbl || 'Wholesale catalog');
      if (!url) return;
      if (channel === 'sms' || channel === 'email') location.href = url;
      else window.open(url, '_blank', 'noopener');
    } catch(e){ toast('Could not open that app — use Copy link'); }
  }

  function legacyCopy(s, done){
    try {
      var ta = document.createElement('textarea');
      ta.value = s;
      ta.setAttribute('readonly','');
      ta.style.position = 'fixed'; ta.style.left = '-9999px';
      document.body.appendChild(ta);
      ta.select(); ta.setSelectionRange(0, s.length);
      document.execCommand('copy');
      document.body.removeChild(ta);
      done();
    } catch(e){ toast('Copy the link from the box below'); }
  }

  /* ── THE CUSTOMER'S VIEW OF A SHARED LINK ─────────────────────────── */
  function sharedBanner(){
    if (!ST.shared && !ST.stale) return;
    var bar = document.createElement('div');
    bar.className = 'shbar';
    if (ST.stale){
      bar.innerHTML = '<div class="shbar-in">'
        + '<span class="shbar-tag">Note</span>'
        + '<span class="shbar-msg">The items in that link are no longer listed — they may have '
        + 'sold out or been renamed. <b>Here is the full catalog instead.</b></span></div>';
    } else {
      bar.innerHTML = '<div class="shbar-in">'
        + '<span class="shbar-tag">Shared with you</span>'
        + '<span class="shbar-msg"><b>' + ST.total + (ST.total === 1 ? ' product' : ' products')
        + '</b> picked out for you — ' + esc(ST.label)
        + '. Prices and stock are live.</span>'
        + '<a class="shbar-cta" href="' + location.pathname + '">See everything</a></div>';
    }
    if (document.body.firstChild) document.body.insertBefore(bar, document.body.firstChild);
    else document.body.appendChild(bar);
  }

  /* Hide the category tabs that a shared view has emptied, so a customer does
     not tap "Vapes" and find a blank panel.

     This is the one place that touches the catalog's own markup, and it is
     deliberately timid: a tab is only hidden when its visible text, stripped
     to letters, matches a known category name OUTRIGHT. Anything else is left
     alone. If index.html is redesigned and nothing matches, nothing is hidden
     and the only cost is an empty panel. */
  function hideEmptyTabs(){
    if (!ST.shared) return;
    var norm = function(s){ return String(s||'').toLowerCase().replace(/[^a-z]+/g,''); };
    var dead = {}, live = [];
    for (var i=0;i<SH_TABS.length;i++){
      var d = SH_TABS[i], names = [d.label].concat(d.aliases || []);
      var empty = !(ST.kept[d.k] > 0);
      for (var j=0;j<names.length;j++){
        if (empty) dead[norm(names[j])] = true;
        else live.push(norm(names[j]));
      }
    }
    var cands = document.querySelectorAll('button, [role="tab"], .tab, .ctab, .tab-btn');
    var hidden = 0, firstLive = null;
    for (var c=0;c<cands.length;c++){
      var el = cands[c];
      if (el.closest && el.closest('#shPane, #shWrap, .shfab')) continue;
      var txt = norm(el.textContent);
      if (!txt || txt.length > 26) continue;
      if (dead[txt] && live.indexOf(txt) < 0){
        el.style.display = 'none';
        hidden++;
      } else if (live.indexOf(txt) >= 0 && !firstLive){
        firstLive = el;
      }
    }
    /* If the tab that was open has just been hidden, move to one with products
       in it rather than leaving the customer on an empty panel. */
    try {
      if (hidden && firstLive){
        var active = document.querySelector('.tab.active, .ctab.active, [role="tab"][aria-selected="true"]');
        if (!active || active.style.display === 'none') firstLive.click();
      }
    } catch(e){}
  }

  /* ── EXPORTS (the markup above calls these by name) ───────────────── */
  window.shOpen = function(){
    var w = document.getElementById('shWrap');
    if (!w) return;
    query = '';
    renderPicker();
    w.className = 'shwrap on';
    document.documentElement.style.overflow = 'hidden';
  };
  window.shClose = function(){
    var w = document.getElementById('shWrap');
    if (w) w.className = 'shwrap';
    document.documentElement.style.overflow = '';
    refreshFab();
  };
  window.shToggleCat = function(k){ openCats[k] = !openCats[k]; renderPicker(); };
  window.shTab = function(k, on){
    for (var i=0;i<ST.tree.length;i++) if (ST.tree[i].k === k) setMany(tabItems(ST.tree[i]), on);
    if (on) openCats[k] = true;
    renderPicker();
  };
  /* The line is identified by its NAME, read straight off the checkbox.

     It used to be passed as an index, and that was wrong twice over: a line
     with no name renders no checkbox at all (the products above the first
     heading), so the checkbox index and the line index drift apart — ticking
     DOOBIES silently ticked HOTTIES — and with a search running the drawn
     lines are a subset, so the index pointed somewhere else again. A name
     cannot drift. */
  window.shLine = function(k, name, on){
    for (var i=0;i<ST.tree.length;i++){
      if (ST.tree[i].k !== k) continue;
      var tb = ST.tree[i];
      for (var L=0;L<tb.lines.length;L++){
        if (tb.lines[L].name !== name) continue;
        setMany(lineItems(tb, tb.lines[L]), on);
      }
    }
    openCats[k] = true;
    renderPicker();
  };
  window.shItem = function(t, l, n, on){
    var k = key(t, l, n);
    if (on) picked[k] = true; else delete picked[k];
    renderPicker();
  };
  window.shAll = function(){
    var every = allItems();
    setMany(every, !(every.length && countOn(every) === every.length));
    renderPicker();
  };
  window.shNone = function(){ picked = {}; renderPicker(); };
  window.shNext = function(){ renderSend(); };
  window.shBack = function(){ renderPicker(); };
  window.shSend = function(ch){ doSend(ch); };

  function refreshFab(){
    var fab = document.getElementById('shFab'), n = nPicked();
    if (!fab) return;
    fab.className = ST.repMode ? 'shfab on' : 'shfab';
    var b = document.getElementById('shFabN');
    if (b){ b.textContent = String(n); b.style.display = n ? 'inline-block' : 'none'; }
  }

  function start(){
    try { sharedBanner(); } catch(e){}
    try { hideEmptyTabs(); } catch(e){}
    try { refreshFab(); } catch(e){}

    /* Tell the server a shared link was opened. Once per browser session, so a
       refresh does not inflate the count the rep is judged on. Nothing about
       the person opening it is sent or asked for. */
    try {
      var m = String(location.search||'').match(/[?&]sid=([^&]+)/);
      if (m && ST.shared){
        var sid = decodeURIComponent(m[1]);
        var seen = 'ehfSeen_' + sid;
        if (!sessionStorage.getItem(seen)){
          sessionStorage.setItem(seen, '1');
          beacon({ action:'catalogShareOpen', sid:sid });
        }
      }
    } catch(e){}

    /* Click the backdrop to close; Escape too. */
    try {
      var w = document.getElementById('shWrap');
      if (w) w.addEventListener('click', function(e){ if (e.target === w) window.shClose(); });
      document.addEventListener('keydown', function(e){
        if (e.key === 'Escape' && w && w.className.indexOf('on') >= 0) window.shClose();
      });
    } catch(e){}
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
</script>
<!-- /EHF-SHARE -->"""


# ── FRONT-END PATCHES (applied to index.html on every build) ─────────────────
# build.py normally only swaps the product data arrays. These two fixes live in
# the page's JavaScript, so they are applied here — idempotent, and re-applied
# automatically if index.html is ever restored from an older copy.
FRONTEND_PATCHES = [
    (
        "self-serve checkout — pay now",
        # The catalog already had a full cart, contact form and shipping picker;
        # it just ended at "request a quote". This adds a second path: a big
        # total, and a Pay Now button that mints a real invoice and sends the
        # customer to Clover with one exact figure on screen.
        #
        # The quote path is untouched. Some buyers want to negotiate; they still
        # can. This is for the ones who want to pay and get on with it.
        """      <button id="coSubmit" class="co-btn" onclick="submitQuote()">Submit Quote Request</button>""",
        """      <div id="coPayNote" class="co-stock-note" style="display:none">✅ <b>Paying reserves your order.</b> We confirm stock before your card is charged for anything — if something is unavailable we will call you, and refund in full if you would rather not substitute.</div>
      <div id="coTotalBox" class="co-totalbox" style="display:none">
        <div class="co-total-lbl">Estimated total</div>
        <div class="co-total-num" id="coTotalNum">$0.00</div>
        <div class="co-total-sub" id="coTotalSub"></div>
      </div>
      <button id="coPayBtn" class="co-btn co-btn-pay" style="display:none" onclick="payNow()">Place Order &amp; Pay</button>
      <div id="coAltWrap" class="co-alt">
        Need to pay by wire, or want a different quantity or price?
        <a href="#" onclick="submitQuote();return false;">Have a rep call you</a>
      </div>
      <button id="coSubmit" class="co-btn co-btn-quote" onclick="submitQuote()">Request a quote</button>"""
    ),
    (
        "show the total when a shipping speed is picked",
        # pickShip() set SELECTED_SHIP and stopped, so nothing ever revealed the
        # total or the Pay button. One line, and it is the line the whole flow
        # hangs on.
        """function pickShip(radio){
  SELECTED_SHIP = {
    method: radio.value,
    shipEstimate: Number(radio.dataset.est)||0,
    grandTotal: Number(radio.dataset.total)||0
  };
}""",
        """function pickShip(radio){
  SELECTED_SHIP = {
    method: radio.value,
    shipEstimate: Number(radio.dataset.est)||0,
    grandTotal: Number(radio.dataset.total)||0
  };
  if (typeof showCheckoutTotal === 'function') showCheckoutTotal();
}"""
    ),
    (
        "checkout styles + payNow",
        """</body>""",
        """<style>
.co-totalbox{background:#12261B;border-radius:14px;padding:18px 20px;margin:14px 0 12px;text-align:center}
.co-total-lbl{font-size:10px;letter-spacing:.26em;text-transform:uppercase;color:#C9A227;font-weight:700}
.co-total-num{font-family:Georgia,serif;font-size:38px;font-weight:700;color:#fff;line-height:1.1;margin-top:6px}
.co-total-sub{font-size:12px;color:#8FA896;margin-top:8px;line-height:1.6}
.co-btn-pay{background:linear-gradient(96deg,#C9A227,#A5872B)!important;color:#1A1400!important;
  font-size:16px!important;font-weight:800!important;padding:17px!important}
.co-btn-quote{background:transparent!important;color:#8FA896!important;border:1px solid rgba(255,255,255,.18)!important;
  font-size:13px!important;font-weight:600!important;margin-top:9px!important}
.co-alt{display:none;text-align:center;font-size:12.5px;color:#8FA896;margin-top:12px;line-height:1.7}
.co-alt a{color:#C9A227;text-decoration:underline}
.co-paywait{background:#12261B;border-radius:14px;padding:24px;text-align:center;color:#fff}
.co-payamt{font-family:Georgia,serif;font-size:34px;font-weight:700;color:#C9A227;margin:10px 0}
.co-paystep{text-align:left;font-size:13.5px;color:#C6D6C9;line-height:1.9;margin:14px 0}
.co-paybtn{display:inline-block;background:#C9A227;color:#1A1400;text-decoration:none;border-radius:10px;
  padding:15px 28px;font-weight:800;font-size:15px;margin-top:8px}
</style>
<script>
/* ── SELF-SERVE PAYMENT ────────────────────────────────────────────────────
   Shows the total the moment a shipping speed is picked, then mints a real
   invoice and hands the customer to Clover with one exact figure.

   The amount matters: Clover's widget is open-amount and carries no reference
   field, so the invoice number is encoded in the CENTS. A payment of exactly
   $3,240.25 can only be INV-100025. That is why the figure is repeated three
   times on the way out — it has to be typed correctly. */
/* ONE id per cart, not per click. A new id on every attempt meant a lost
   response — network drop, phone sleeping — would mint a SECOND invoice when
   the customer tried again. The id resets only when the cart does. */
var CHECKOUT_SUBMIT_ID = 'co-'+Date.now()+'-'+Math.random().toString(36).slice(2,9);
function newCheckoutId(){
  CHECKOUT_SUBMIT_ID = 'co-'+Date.now()+'-'+Math.random().toString(36).slice(2,9);
}

/* The free-shipping threshold lives on the server. Hardcoding it here as well
   meant the two could drift, and the customer would be shown one total and
   charged another. */
var CO_FREE_OVER = 5000, CO_DEPOSIT_PCT = 50, CO_REP_DISC = 0;
(async function loadCheckoutConfig(){
  try{
    var r=await fetch(APPS_SCRIPT_URL,{method:'POST',
      headers:{'Content-Type':'text/plain;charset=utf-8'},
      body:JSON.stringify({action:'catalogConfig',secret:CATALOG_SECRET,rep:getRep()})});
    var d=await r.json();
    if(d&&d.ok){
      // NOT `||` — the server sends 0 to mean "never", and 0 is falsy, so the
      // fallback would quietly switch free shipping back on in the cart while
      // the server charged for it. The customer sees one total, pays another.
      if(d.freeShipOver!==undefined && d.freeShipOver!==null)
        CO_FREE_OVER=Number(d.freeShipOver)||0;
      CO_DEPOSIT_PCT=Number(d.depositPct)||CO_DEPOSIT_PCT;
      // The rep's link pricing, so the cart shows what will actually be charged.
      CO_REP_DISC=Number(d.repDiscountPct)||0;
      if(d.payEnabled===false){ var b=document.getElementById('coPayBtn'); if(b) b.dataset.off='1'; }
      if(typeof showCheckoutTotal==='function') showCheckoutTotal();
    }
  }catch(e){}
})();

function showCheckoutTotal(){
  var box=document.getElementById('coTotalBox');
  var pay=document.getElementById('coPayBtn');
  if(!box||!pay) return;
  if(!SELECTED_SHIP){ box.style.display='none'; pay.style.display='none'; return; }
  var sub=cartSubtotal();
  var disc=Math.round(sub*(CO_REP_DISC/100)*100)/100;
  var after=Math.round((sub-disc)*100)/100;
  var ship=Number(SELECTED_SHIP.shipEstimate)||0;
  // The threshold applies to what is actually being paid for product, after the
  // rep's pricing — the same test the server makes.
  var free=(CO_FREE_OVER>0 && after>=CO_FREE_OVER);
  if(free) ship=0;
  var total=Math.round((after+ship)*100)/100;
  document.getElementById('coTotalNum').textContent=money(total);
  document.getElementById('coTotalSub').innerHTML=
    money(sub)+' product'+
    (disc>0?(' &middot; <b style="color:#4ADE80">&minus;'+money(disc)+' your pricing</b>'):'')+
    (free?' &middot; <b style="color:#4ADE80">free shipping</b>'
        :(' &middot; '+money(ship)+' shipping'))+
    // The exact figure is set when the invoice number is issued — it carries a
    // few cents that tie the payment to the order. Saying "estimated" here
    // stops the number appearing to change on the next screen.
    '<br>Your exact total is confirmed on the next screen.';
  box.style.display='block';
  pay.style.display = pay.dataset.off ? 'none' : 'block';
  // The price is now on screen. A second button offering a quote competes with
  // the one that takes money, so it becomes a line of text for the people who
  // genuinely need other terms.
  var sb=document.getElementById('coSubmit'); if(sb) sb.style.display='none';
  var alt=document.getElementById('coAltWrap'); if(alt) alt.style.display='block';
  // Swap the stock wording — "confirmed after submission" is not true once
  // somebody has handed over money.
  var sn=document.querySelector('.co-stock-note:not(#coPayNote)');
  var pn=document.getElementById('coPayNote');
  if(sn) sn.style.display='none';
  if(pn) pn.style.display='block';
}

async function payNow(){
  var name=document.getElementById('coName').value.trim();
  var shop=document.getElementById('coShop').value.trim();
  var phone=document.getElementById('coPhone').value.trim();
  var email=document.getElementById('coEmail').value.trim();
  var shipTo=document.getElementById('coShipTo').value.trim();
  var shipMethod=document.querySelector('input[name="shipMethod"]:checked');

  if(!name||!phone||!email){ alert('Please enter your name, phone, and email.'); return; }
  if(!shop){ alert('Please enter your business name.'); return; }
  if(!shipMethod){ alert('Please choose a shipping speed.'); return; }
  var items=cartItemsForPayload();
  if(!items.length){ alert('Your cart is empty.'); return; }

  var btn=document.getElementById('coPayBtn');
  btn.disabled=true; btn.textContent='Reserving your order…';

  var payload={
    action:'catalogCheckout',
    secret:CATALOG_SECRET,
    rep:getRep(),
    submitId:CHECKOUT_SUBMIT_ID,
    customer:{name:name, shop:shop, phone:phone, email:email,
              addr1:shipTo, city:'', state:'',
              zip:document.getElementById('coZip').value.replace(/[^0-9]/g,'')},
    items:items,
    shippingMethod:shipMethod.value,
    shipping: SELECTED_SHIP ? SELECTED_SHIP.shipEstimate : 0,
    notes:document.getElementById('coNotes').value.trim()
  };

  try{
    var res=await fetch(APPS_SCRIPT_URL,{method:'POST',
      headers:{'Content-Type':'text/plain;charset=utf-8'},
      body:JSON.stringify(payload)});
    var d=await res.json();
    if(!d.ok) throw new Error(d.msg||'could not reserve the order');

    document.getElementById('checkoutBody').innerHTML=
      '<div class="co-paywait">'+
        '<div style="font-size:11px;letter-spacing:.24em;text-transform:uppercase;color:#8FA896">'+
          'Order '+d.invoiceNo+' reserved</div>'+
        '<div class="co-payamt">'+money(d.total)+'</div>'+
        // With a fixed-amount link there is nothing to type, so the three-step
        // instruction about cents would just be noise.
        (d.payFixed
          ? ('<div style="font-size:13px;color:#C6D6C9">The amount is already set. '+
             'Nothing to type.</div>')
          : ('<div style="font-size:13px;color:#C6D6C9">Pay this exact amount, including the cents.</div>'+
             '<div class="co-paystep">'+
               '<b>1.</b> Tap the button below to open our secure payment page.<br>'+
               '<b>2.</b> Enter <b style="color:#C9A227">'+money(d.total)+'</b> as the amount — the cents '+
                 'identify your order, so please do not round it.<br>'+
               '<b>3.</b> Complete the payment. We will confirm by email.'+
             '</div>'))+
        '<a class="co-paybtn" href="'+d.payUrl+'" target="_blank" rel="noopener">'+
          'Pay '+money(d.total)+'</a>'+
        '<div style="font-size:12px;color:#8FA896;margin-top:16px;line-height:1.7">'+
          'Prefer to pay a deposit? Send <b>'+money(d.deposit)+'</b> and we will invoice the balance '+
          'before shipping.<br>Questions: (408) 444-HEMP</div>'+
        (d.pdfUrl?('<div style="margin-top:14px"><a href="'+d.pdfUrl+'" target="_blank" '+
          'style="color:#C9A227;font-size:13px">View your invoice</a></div>'):'')+
      '</div>';
  }catch(err){
    btn.disabled=false; btn.textContent='Pay Now & Reserve This Order';
    alert('Sorry, we could not reserve that order. Please call or text (408) 444-HEMP and we will take care of you.');
  }
}
</script>
</body>"""
    ),
    (
        "unit-mode add-to-cart",
        # Mini soda cans / tuna cans / quarter-ounce jars have NO weight tiers —
        # lb/half/qtr/oz are all 0 — so the pricing block rendered empty and the
        # popup had no quantity box and no Add button. Nothing to click.
        """  const wRow=(lbl,val)=>val?`<div class="pop-wrow">
      <span class="pop-wlbl">${lbl}</span>
      <span class="pop-wamt">${fmt(val)}</span>
      <span class="pop-wqty">
        <button class="pop-qbtn" onclick="popQty('${nmE}','${lbl}',-1)">−</button>
        <input class="pop-qin" id="q_${lbl.replace(/[^A-Za-z]/g,'')}" value="1" inputmode="numeric" onchange="popQtyFix(this)">
        <button class="pop-qbtn" onclick="popQty('${nmE}','${lbl}',1)">+</button>
      </span>
      <button class="pop-wadd" onclick="addQtyToCart('${nmE} — ${lbl}','${fmt(val)}','flower','${lbl.replace(/[^A-Za-z]/g,'')}')">+ Add</button>
    </div>`:'';
  const pricing=`<div class="pop-pricing">
      <div class="pop-price-hd">Select size & quantity, then add to quote:</div>`+
    wRow('Pound',p.lb)+
    wRow('½ Pound',p.half)+
    wRow('¼ Pound',p.qtr)+
    wRow('Ounce',p.oz)+
    '</div>';""",
        """  const wRow=(lbl,val)=>{
      if(!val) return '';
      // Weight tiers arrive as numbers; unit-mode products arrive already
      // formatted ("$15"), so only run fmt() on the numeric case.
      const amt=(typeof val==='number')?fmt(val):String(val);
      const key=lbl.replace(/[^A-Za-z]/g,'');
      return `<div class="pop-wrow">
      <span class="pop-wlbl">${lbl}</span>
      <span class="pop-wamt">${amt}</span>
      <span class="pop-wqty">
        <button class="pop-qbtn" onclick="popQty('${nmE}','${lbl}',-1)">−</button>
        <input class="pop-qin" id="q_${key}" value="1" inputmode="numeric" onchange="popQtyFix(this)">
        <button class="pop-qbtn" onclick="popQty('${nmE}','${lbl}',1)">+</button>
      </span>
      <button class="pop-wadd" onclick="addQtyToCart('${nmE} — ${lbl}','${amt}','flower','${key}')">+ Add</button>
    </div>`;
    };
  // Unit-mode products price per can/jar, not by weight. Without this branch the
  // pricing block came out empty and the product could not be added at all.
  const pricing=p.unitmode
    ? `<div class="pop-pricing">
      <div class="pop-price-hd">Choose quantity, then add to quote:</div>`+
      wRow(p.size?('Per Unit '+p.size):'Per Unit', p.unitprice)+
      '</div>'
    : `<div class="pop-pricing">
      <div class="pop-price-hd">Select size & quantity, then add to quote:</div>`+
    wRow('Pound',p.lb)+
    wRow('½ Pound',p.half)+
    wRow('¼ Pound',p.qtr)+
    wRow('Ounce',p.oz)+
    '</div>';""",
    ),
    (
        "fixed-blend popup (Esco Bars)",
        # A pre-set blend is not a menu. Showing tickboxes implies a choice that
        # does not exist and stamps a fabricated "selection" onto the quote line.
        """        ${(p.cannList&&p.cannList.length)?`<div class="cann-picker">
          <div class="cann-picker-hd">Available cannabinoids — pick one or more:</div>
          <div class="cann-picker-note">These are the options available. Choose what you want (or all).</div>
          <div class="cann-picker-grid">
            ${p.cannList.map((x,i)=>`<label class="cann-opt"><input type="checkbox" class="cann-cb" data-cann="${x}" ${i===0?'checked':''}> <span>${x}</span></label>`).join('')}
          </div>
        </div>`:''}""",
        """        ${(p.cannList&&p.cannList.length)?(p.fixedBlend?`<div class="cann-picker">
          <div class="cann-picker-hd">Blend — pre-set, not selectable</div>
          <div class="cann-picker-note">These cannabinoids are the ingredients inside this device. It ships as a fixed combination.</div>
          <div class="cann-avail" style="margin-top:8px;justify-content:flex-start">${p.cannList.map(x=>`<span class="cann-chip">${x}</span>`).join('')}</div>
        </div>`:`<div class="cann-picker">
          <div class="cann-picker-hd">Available cannabinoids — pick one or more:</div>
          <div class="cann-picker-note">These are the options available. Choose what you want (or all).</div>
          <div class="cann-picker-grid">
            ${p.cannList.map((x,i)=>`<label class="cann-opt"><input type="checkbox" class="cann-cb" data-cann="${x}" ${i===0?'checked':''}> <span>${x}</span></label>`).join('')}
          </div>
        </div>`):''}""",
    ),
    (
        "fixed-blend card label",
        """    ? `<div class="cann-avail"><span class="cann-avail-lbl">Available:</span>${item.cannList.map(x=>`<span class="cann-chip">${x}</span>`).join('')}</div>`""",
        """    ? `<div class="cann-avail"><span class="cann-avail-lbl">${item.fixedBlend?'Blend:':'Available:'}</span>${item.cannList.map(x=>`<span class="cann-chip">${x}</span>`).join('')}</div>`""",
    ),
]


def apply_frontend_patches(html):
    """Apply the JS fixes above. Returns (html, problems).
    A patch that is already applied is fine and silent. A patch that can neither
    be found NOR is already applied is reported loudly — it means index.html
    drifted and the fix is silently missing from the live site."""
    problems = []
    for name, old, new in FRONTEND_PATCHES:
        if new in html:
            continue                      # already applied
        if old in html:
            html = html.replace(old, new, 1)
            print(f'    front-end patch applied: {name}')
        else:
            problems.append(f'*Front-end patch "{name}" could not be applied* — the target code in '
                            f'index.html did not match and the fix is NOT on the live site. '
                            f'index.html has probably been edited by hand. Send Claude index.html.')
    return html, problems

# ── NETLIFY DEPLOY ───────────────────────────────────────

# ── SHORT LINKS AND CACHE RULES ──────────────────────────────────────────────
# Apps Script web apps cannot live on a custom domain — Google serves them from
# script.google.com and they will not answer to a CNAME. What CAN be done is a
# branded entry point that redirects, so reps type something they can remember
# and the browser lands on the real URL.
#
# These are 302s, not proxies. A proxy would break the app: Apps Script runs
# inside a sandboxed iframe and its google.script.run calls depend on being on
# the script.google.com origin.
APPS_SCRIPT_EXEC = ('https://script.google.com/macros/s/'
                    'AKfycbw_3jfvJY1Y2UVXs_XODHDbUMTNzB36kwraR_UZle-l8Rq94pHB_qEgo4DPxsvR-D22fg/exec')

REDIRECTS = f"""# Branded short links for the team. 302 so the address is never cached by a
# browser — if the deployment URL changes, updating this file is enough.

# ── The order form. Four names for one thing, because people remember
#    different words for it and a dead link costs a sale.
/sales        {APPS_SCRIPT_EXEC}                 302
/order        {APPS_SCRIPT_EXEC}                 302
/invoice      {APPS_SCRIPT_EXEC}                 302
/quote        {APPS_SCRIPT_EXEC}                 302

# ── The console. TWO names, both going to the same place.
#    Neither is /admin: a guessable path to an owner console gated by one shared
#    code is an invitation. Change these strings whenever you would change the
#    code itself.
/operations   {APPS_SCRIPT_EXEC}?page=admin      302
/ops-console  {APPS_SCRIPT_EXEC}?page=admin      302

# ── Old paths that used to be separate pages. Kept so a bookmark from before
#    still lands somewhere useful rather than on a 404.
/report       {APPS_SCRIPT_EXEC}?page=admin      302
/payout       {APPS_SCRIPT_EXEC}?page=admin      302

# ── The Sales Academy. Behind the same rep access code as the invoice form.
#    noindex is set in the page head AND here, because a training page that
#    turns up in a search result is a training page anyone can read.
/training     /training.html                   200

"""

HEADERS = """/*
  Cache-Control: public, max-age=0, must-revalidate
  Netlify-CDN-Cache-Control: public, max-age=0, must-revalidate
  X-Content-Type-Options: nosniff
  Referrer-Policy: strict-origin-when-cross-origin

# The academy is internal. The page sets noindex in its own head, but a bot
# that never parses the HTML will still read the header — and the content file
# is plain JavaScript that no crawler would treat as a page at all.
/forms/*
  X-Robots-Tag: noindex, nofollow, noarchive

/training
  X-Robots-Tag: noindex, nofollow, noarchive
/training.html
  X-Robots-Tag: noindex, nofollow, noarchive
/training.json.js
  X-Robots-Tag: noindex, nofollow, noarchive

"""

def ensure_site_config():
    """Write _headers and _redirects if the repo has not got them, so a deploy
    can never publish a site without cache rules or short links."""
    for name, body in (('_redirects', REDIRECTS), ('_headers', HEADERS)):
        if not os.path.exists(name):
            try:
                open(name, 'w').write(body)
                print(f'  Created {name}')
            except Exception as e:
                print(f'  Could not write {name}: {e}')



def deploy_to_netlify(html_content):
    """Deploy the catalog plus the dashboard and its data files in one Netlify deploy.
    dashboard_data.json is published for the invoice system's version check."""
    if not NETLIFY_TOKEN or not NETLIFY_SITE_ID:
        print('  No Netlify credentials — skipping deploy')
        return False

    # Gather every file to publish.
    #
    # A Netlify API deploy publishes ONLY the files listed here — anything absent
    # is gone from the live site. _headers and _redirects were never in this list,
    # so every build silently wiped the cache rules and any short links. They are
    # included now, and generated below if the repo does not have them.
    files = {'/index.html': html_content.encode('utf-8')}
    ensure_site_config()
    # dashboard.html is NOT published any more — the ops console replaced it.
    # dashboard_data.json stays: the invoice system reads it at
    # CATALOG_VERSION_URL to check the catalog and the invoice are in sync, so
    # removing it would break that check silently.
    # Files that MUST be there. A redirect points at each of these, so if one is
    # missing the visitor gets a 404 — and the old code skipped silently, so the
    # build reported success while the page did not exist.
    REQUIRED_EXTRAS = ('training.html', 'training.json.js')
    missing = []
    # The signable forms. Reps download, sign, and upload through My Profile.
    for extra in ('dashboard_data.json', 'inventory_history.json',
                  'training.html', 'training.json.js',
                  'forms/contractor-agreement.pdf', 'forms/nda.pdf',
                  'forms/direct-deposit.pdf',
                  '_headers', '_redirects'):
        if os.path.exists(extra):
            try:
                files['/' + extra] = open(extra, 'rb').read()
            except Exception as e:
                print(f'  (skipping {extra}: {e})')
                if extra in REQUIRED_EXTRAS:
                    missing.append(f'{extra} — could not be read: {e}')
        elif extra in REQUIRED_EXTRAS:
            missing.append(f'{extra} — not in the repo')

    if missing:
        print()
        print('  !! FILES MISSING FROM THE REPO — the pages that point at them will 404:')
        for mfile in missing:
            print(f'     · {mfile}')
        print('     Add the file to the repository root and run the build again.')
        print()

    # Declare all files with their sha1 hashes.
    digests = {path: hashlib.sha1(data).hexdigest() for path, data in files.items()}
    headers_json = {'Authorization': f'Bearer {NETLIFY_TOKEN}', 'Content-Type': 'application/json'}
    body = json.dumps({'files': digests}).encode()
    req = Request(
        f'https://api.netlify.com/api/v1/sites/{NETLIFY_SITE_ID}/deploys',
        data=body, headers=headers_json, method='POST'
    )
    resp = urlopen(req, timeout=60).read()
    deploy = json.loads(resp)
    deploy_id = deploy.get('id', '')
    if not deploy_id:
        print('  ERROR: No deploy ID returned')
        return False

    # Netlify tells us which files it still needs; upload those.
    required = deploy.get('required', [])
    headers_bin = {'Authorization': f'Bearer {NETLIFY_TOKEN}', 'Content-Type': 'application/octet-stream'}
    for path, data in files.items():
        # Upload if Netlify asked for this hash, or always upload index.html to be safe.
        if not required or digests[path] in required or path == '/index.html':
            req2 = Request(
                f'https://api.netlify.com/api/v1/deploys/{deploy_id}/files{path}',
                data=data, headers=headers_bin, method='PUT'
            )
            urlopen(req2, timeout=120)
    print(f'  Deployed to Netlify (deploy {deploy_id}) — {len(files)} file(s): ' +
          ', '.join(sorted(p.lstrip("/") for p in files)))
    return True

# ── INJECT INTO HTML ─────────────────────────────────────
def inject(html, const_name, new_js, next_const):
    """Replace a JS const array. Finds const NAME=[ ... up to next const."""
    s = html.find(f'const {const_name}=[')
    if s == -1:
        print(f'  WARNING: const {const_name}=[ not found in HTML — skipping')
        return html
    e = html.find(f'const {next_const}=', s + len(const_name))
    if e == -1:
        print(f'  WARNING: end marker "const {next_const}" not found — skipping')
        return html
    # Walk back over whitespace/newlines before next const so we don't double them
    while e > 0 and html[e-1] in ('\n', '\r', ' ', '\t'):
        e -= 1
    print(f'  Injected const {const_name}: {len(new_js)} chars')
    return html[:s] + new_js + '\n\n' + html[e:]

# ── MAIN ─────────────────────────────────────────────────


_PRICE_LABELS = {'lb':'LB','half':'½LB','qtr':'¼LB','oz':'OZ',
                 'price':'Box','unit':'Unit','case':'Case','unitprice':'Unit'}

def _product_prices(p):
    """Return an ordered dict-like list of (label, value) prices for a product."""
    out = []
    if p.get('unitmode'):
        if p.get('unitprice'): out.append(('Unit', str(p.get('unitprice'))))
        return out
    for k in ('lb','half','qtr','oz','price','unit','case'):
        v = p.get(k)
        if v: out.append((_PRICE_LABELS[k], str(v)))
    return out

def _product_price_str(p):
    """A single comparable price string (stable key for diffing)."""
    return '|'.join(f'{lbl}:{val}' for lbl, val in _product_prices(p))

def _price_diff_pretty(old_str, new_str):
    """Given two 'LB:1275|½LB:705' strings, show only what changed, human-readable."""
    def _parse(s):
        d = {}
        for part in str(s).split('|'):
            if ':' in part:
                k, v = part.split(':', 1); d[k] = v
        return d
    o, n = _parse(old_str), _parse(new_str)
    diffs = []
    for k in n:
        if k in o and o[k] != n[k]:
            diffs.append(f'{k} ${o[k]}→${n[k]}')
    return ', '.join(diffs) if diffs else 'pricing updated'


def snapshot_products(parsed):
    """Build a flat {tab::name: {price, stock, cann}} snapshot of everything live."""
    snap = {}
    for tab, (rows, items) in parsed.items():
        for p in items:
            if p.get('sec'):
                continue
            nm = ' '.join(str(p.get('n','')).split())
            key = f'{tab}::{nm}'
            snap[key] = {
                'tab': tab,
                'name': nm,
                'price': _product_price_str(p),
                'stock': ' '.join(str(p.get('qty','')).split()) or 'unknown',
                'cann': p.get('cann',''),
            }
    return snap


def _is_out_of_stock(stock_str):
    s = str(stock_str).upper()
    return 'SOLD OUT' in s or 'OUT OF STOCK' in s or s.strip() in ('0','0 LBS','NONE')


def diff_inventory(new_snap):
    """Compare the new snapshot to the last one. Returns a dict of change lists.
    Also appends changes to the running history file with a timestamp."""
    import json as _json
    old_snap = {}
    if os.path.exists(SNAPSHOT_FILE):
        try: old_snap = _json.load(open(SNAPSHOT_FILE))
        except Exception: old_snap = {}

    added, removed, price_changes, went_oos, back_in = [], [], [], [], []

    # First run — nothing to diff against
    first_run = not old_snap

    for key, cur in new_snap.items():
        prev = old_snap.get(key)
        if prev is None:
            if not first_run:
                added.append(cur)
            continue
        # price change
        if cur['price'] != prev.get('price') and cur['price'] and prev.get('price'):
            price_changes.append({'tab':cur['tab'],'name':cur['name'],
                                  'old':prev.get('price',''),'new':cur['price']})
        # stock transitions
        was_oos = _is_out_of_stock(prev.get('stock',''))
        now_oos = _is_out_of_stock(cur['stock'])
        if now_oos and not was_oos:
            went_oos.append(cur)
        elif was_oos and not now_oos:
            back_in.append(cur)

    for key, prev in old_snap.items():
        if key not in new_snap:
            removed.append(prev)

    changes = {
        'added': added, 'removed': removed, 'price_changes': price_changes,
        'went_oos': went_oos, 'back_in': back_in, 'first_run': first_run,
    }

    # Persist the new snapshot for next time
    try: _json.dump(new_snap, open(SNAPSHOT_FILE,'w'), indent=1)
    except Exception: pass

    # Append to running history (only if there were real changes)
    if not first_run and any([added, removed, price_changes, went_oos, back_in]):
        hist = []
        if os.path.exists(HISTORY_FILE):
            try: hist = _json.load(open(HISTORY_FILE))
            except Exception: hist = []
        entry = {
            'ts': datetime.now(timezone.utc).isoformat(),
            'version': BUILD_VERSION,
            'added': [f"{c['tab']}: {c['name']}" for c in added],
            'removed': [f"{c['tab']}: {c['name']}" for c in removed],
            'price_changes': [f"{c['tab']}: {c['name']} ({c['old']} -> {c['new']})" for c in price_changes],
            'went_oos': [f"{c['tab']}: {c['name']}" for c in went_oos],
            'back_in': [f"{c['tab']}: {c['name']}" for c in back_in],
        }
        hist.append(entry)
        hist = hist[-500:]  # keep the last 500 change-events
        try: _json.dump(hist, open(HISTORY_FILE,'w'), indent=1)
        except Exception: pass

    return changes


def audit_tier_ladders(parsed):
    """Report the price ladder each section actually resolved to.

    A section inheriting the ladder above it is silent and expensive: the prices
    stay right while every QUANTITY prints wrong. This surfaces the ladder per
    section so a wrong one is obvious in the build log and the Slack audit."""
    lines, problems = [], []
    for tab in ('PreRoll', 'Vape', 'Edibles', 'Extracts', 'Syrup', 'Topicals', 'GelCaps'):
        if tab not in parsed:
            continue
        rows, items = parsed[tab]
        section = '(top of tab)'
        ladders = {}
        for p in items:
            if p.get('sec'):
                section = p.get('n', '')
                continue
            t = p.get('tiers') or []
            if not t:
                continue
            key = '/'.join(str(x['qty']) for x in t)
            ladders.setdefault(section, set()).add(key)
        for sec, keys in ladders.items():
            for k in keys:
                lines.append(f'{tab} · {sec or "(unnamed)"}: {k}')
            if len(keys) > 1:
                problems.append(f'*{tab} / {sec}* — products in the SAME section resolved to '
                                f'different quantity ladders ({", ".join(sorted(keys))}). '
                                f'One of them is inheriting the wrong header row. '
                                f'Check the tier labels on that section header in the sheet.')
    return lines, problems


def audit_build(parsed):
    """Detailed self-audit. Returns (report_lines, problems, warnings).
    Checks every tab for: silently dropped rows, big count changes vs last run,
    missing images, missing prices, missing COAs, duplicate product names,
    and empty tabs. The Slack message explains what each finding means and
    what to check, so a non-technical reader knows exactly what to do."""
    import json as _json
    problems = []      # serious — something is broken or data is being lost
    warnings = []      # worth knowing — not broken, but a shop owner would notice
    report = []        # per-tab summary line
    counts = {}
    details = {}       # tab -> dict of counts (imgs, prices, coas, etc.)

    for tab, (rows, items) in parsed.items():
        prods = [x for x in items if not x.get('sec')]
        shown = set(' '.join(str(x.get('n','')).split()).upper() for x in prods)
        secs  = set(' '.join(str(x.get('n','')).split()).upper() for x in items if x.get('sec'))
        counts[tab] = len(prods)

        # --- Silent drops: a row with cannabinoid + price that never became a product ---
        dropped = []
        for r in rows:
            if not r or not str(r[0]).strip():
                continue
            nm = ' '.join(str(r[0]).split()).upper()
            if nm.startswith('PRODUCT NAME') or 'NOT IN STOCK' in nm or 'FOR REFERENCE ONLY' in nm:
                continue
            if is_junk_row(r[0]):
                continue
            clean = strip_stars(nm)
            if clean in shown or clean in secs or nm in shown or nm in secs:
                continue
            # account for renamed unit products (e.g. "X (Mini Soda Cans)")
            if any(clean in s for s in shown):
                continue
            cann = str(r[1]).strip() if len(r) > 1 else ''
            has_price = any('$' in str(c) for c in r[2:8])
            if cann and has_price:
                dropped.append(str(r[0]).strip().replace(chr(10), ' '))

        # --- Quality checks on the products that DID make it ---
        _clean = lambda s: ' '.join(str(s).split())
        no_img   = [_clean(p['n']) for p in prods if not str(p.get('pic','')).strip()]
        # A buyer asks for the COA before they buy. A product without one is a
        # question the rep has to answer by hand, every time.
        no_coa   = [_clean(p['n']) for p in prods
                    if not str(p.get('coa','')).strip() and not p.get('coaNA')]
        # A product has a price if EITHER (a) any of the legacy per-unit keys are
        # populated (Flower still uses lb/half/qtr/oz), OR (b) it has a non-empty
        # `tiers` list with at least one priced tier (PreRoll/Vape/Edibles/Extracts/
        # Syrup/Topicals/GelCaps store prices this way now). Missing this second
        # branch was the bug that made every tiered product look like "Call for
        # Pricing" in the audit even though the catalog showed correct prices.
        _LEGACY_PRICE_KEYS = ('price','unit','case','lb','half','qtr','oz','unitprice')
        def _has_price(p):
            if any(str(p.get(k,'')).strip() for k in _LEGACY_PRICE_KEYS):
                return True
            tiers = p.get('tiers') or []
            return any(str(t.get('price','')).strip() for t in tiers if isinstance(t, dict))
        no_price = [_clean(p['n']) for p in prods if not _has_price(p)]
        no_coa   = [_clean(p['n']) for p in prods
                    if not str(p.get('coa','')).strip() and not p.get('coaNA')]

        # duplicate product names within a tab — a REAL dupe is the same name AND
        # the same product line/size (e.g. two "STRAWBERRY" both 1g Doobie).
        # Same name in DIFFERENT lines (Strawberry Doobie vs Strawberry Hottie) is
        # NOT a dupe — the size tag distinguishes them for buyers.
        seen = {}
        for p in prods:
            nm = _clean(p.get('n',''))
            key = (nm, str(p.get('size','')).strip())  # name + line/size
            seen[key] = seen.get(key, 0) + 1
        dupes = [f'{nm} ({sz})' if sz else nm
                 for (nm, sz), c2 in seen.items() if c2 > 1]

        details[tab] = {
            'products': len(prods), 'dropped': len(dropped),
            'no_img': len(no_img), 'no_price': len(no_price), 'no_coa': len(no_coa),
            'dupes': len(dupes),
        }

        # --- Escalate to problems / warnings ---
        if dropped:
            problems.append(f'*{tab}* — {len(dropped)} row(s) with a cannabinoid AND a price '
                            f'did NOT show up on the site (silently dropped). '
                            f'Check these rows in the sheet: ' +
                            ', '.join(dropped[:6]) + (' …' if len(dropped) > 6 else ''))
        if dupes:
            warnings.append(f'*{tab}* — {len(dupes)} duplicate name(s): ' +
                            ', '.join(dupes[:5]) + (' …' if len(dupes) > 5 else '') +
                            '  (buyers will see the same product listed twice)')
        if len(prods) == 0:
            problems.append(f'*{tab}* — 0 products! This tab is EMPTY on the site. '
                            f'Check the sheet tab has data and correct headers.')
        # ONE LINE PER PRODUCT, listing what that product is missing.
        #
        # Grouping by problem type meant a product missing three things appeared
        # in three separate lists, and you had to cross-reference them to work
        # out what to actually go and fix. This is the fix list: read down it,
        # each line is one row in the sheet and what to put in it.
        missing = {}
        for nm in no_price: missing.setdefault(nm, []).append('price')
        for nm in no_img:   missing.setdefault(nm, []).append('picture')
        for nm in no_coa:   missing.setdefault(nm, []).append('COA')

        if missing:
            # Worst first — no price means it cannot be sold at all.
            order = {'price': 0, 'picture': 1, 'COA': 2}
            rows = sorted(missing.items(),
                          key=lambda kv: (order.get(kv[1][0], 9), -len(kv[1]), kv[0]))
            width = min(34, max(len(n) for n, _ in rows))
            lines = [f'{n[:width].ljust(width)}  {", ".join(w)}' for n, w in rows[:25]]
            if len(rows) > 25:
                lines.append(f'… and {len(rows)-25} more')

            pct = len(no_price) / len(prods) * 100 if prods else 0
            lvl = problems if pct >= 25 else warnings
            lvl.append(f'*{tab}* — {len(rows)} product(s) need something:\n```' +
                       '\n'.join(lines) + '```')

        # per-tab report line
        flags = []
        if dropped:  flags.append(f'{len(dropped)} dropped')
        if no_img:   flags.append(f'{len(no_img)} no-img')
        if no_price: flags.append(f'{len(no_price)} no-price')
        if no_coa:   flags.append(f'{len(no_coa)} no-COA')
        if dupes:    flags.append(f'{len(dupes)} dupe')
        report.append(f'{tab}: {len(prods)} products' + (f'  ⚠️ ' + ', '.join(flags) if flags else '  ✓'))

    # --- Price-ladder audit: catches a section inheriting the wrong header ---
    ladder_lines, ladder_problems = audit_tier_ladders(parsed)
    for sec in UNRESOLVED_LADDERS:
        problems.append(f'*{sec}* — this section\'s header row was found but its price-tier '
                        f'labels could not be read, so its products were published with NO '
                        f'prices ("Call for Pricing") rather than inheriting the wrong ones. '
                        f'Check that the tier labels on that header row read like '
                        f'"100 UNIT PRICE" and are plain text.')
    problems.extend(ladder_problems)
    if ladder_lines:
        report.append('— price ladders (units per tier) —')
        report.extend(ladder_lines)

    # --- Compare product counts to the previous run ---
    prev = {}
    if os.path.exists(COUNTS_FILE):
        try: prev = _json.load(open(COUNTS_FILE))
        except Exception: prev = {}
    for tab, n in counts.items():
        p = prev.get(tab)
        if p is not None and p > 0:
            change = n - p
            drop_pct = (p - n) / p * 100
            if drop_pct >= 20:
                problems.append(f'*{tab}* — product count DROPPED {p} → {n} '
                                f'({drop_pct:.0f}% fewer than last build). '
                                f'Did you remove products on purpose? If not, something broke the parser.')
            elif change >= max(5, p * 0.5):
                warnings.append(f'*{tab}* — product count jumped {p} → {n} (+{change}). '
                                f'Expected if you added inventory; worth a glance if not.')
    try: _json.dump(counts, open(COUNTS_FILE, 'w'))
    except Exception: pass

    return report, problems, warnings


def check_invoice_health(catalog_version, live_version=None):
    """Call the invoice system's ?page=health endpoint.

    Version model (fully automatic — no hand-set numbers anywhere):
      • The catalog owns the version and publishes it to dashboard_data.json.
      • The invoice READS that same published version at health-check time.
      • So both systems always reference ONE source of truth. "In sync" simply
        means the invoice can successfully read the catalog's published version.

    Timing note: during a build, the NEW version has not been deployed yet, so the
    invoice still sees the PREVIOUS live version. That is expected and is NOT a
    desync. The caller passes `live_version` = the version that is currently live
    (captured before dashboard_data.json is overwritten), and we compare the
    invoice's seen-version against THAT.

    Returns: {reachable, version, live_version, next_version, in_sync, ok,
              problems, warnings, stats}.
    Never raises — a down invoice system becomes a reported problem, not a crash.
    """
    result = {'reachable': False, 'version': None, 'live_version': None,
              'next_version': catalog_version, 'in_sync': None,
              'ok': None, 'problems': [], 'warnings': [], 'stats': {}}

    # The version that is CURRENTLY live (previous build). Prefer the value passed
    # by the caller; fall back to reading the local file if not provided.
    if live_version is None:
        try:
            if os.path.exists('dashboard_data.json'):
                with open('dashboard_data.json') as _f:
                    live_version = str((json.load(_f) or {}).get('version', '') or '')
        except Exception:
            live_version = ''
    live_version = str(live_version or '')
    result['live_version'] = live_version or None

    if not INVOICE_EXEC_URL:
        return result
    try:
        url = INVOICE_EXEC_URL + ('&' if '?' in INVOICE_EXEC_URL else '?') + 'page=health'
        req = Request(url, headers={'User-Agent': 'EHF-build-audit/1.0'})
        raw = urlopen(req, timeout=30).read().decode('utf-8')
        data = json.loads(raw)
        result['reachable'] = True
        result['version']  = data.get('version')          # catalog version the invoice can see
        result['ok']       = data.get('ok')
        result['problems'] = list(data.get('problems', []) or [])
        result['warnings'] = list(data.get('warnings', []) or [])
        result['stats']    = data.get('stats', {}) or {}

        seen = str(result['version'] or '')
        if not seen:
            # Invoice reached, but it could not read the catalog version URL.
            result['in_sync'] = None
        elif live_version:
            # Both known: in sync when the invoice sees the current live version.
            result['in_sync'] = (seen == live_version)
        else:
            # No local live version to compare (e.g. first ever build). If the
            # invoice can see any version, treat as in sync — same source of truth.
            result['in_sync'] = True
    except Exception as e:
        result['problems'].append(f'Invoice system unreachable: {e}')
    return result


def send_slack_audit(report, problems, warnings=None, changes=None, invoice=None):
    """Post a detailed audit to Slack that a non-technical reader can act on.
    Structure:
      • Headline with version + overall status
      • PROBLEMS (things broken / data lost) — with what to check
      • WARNINGS (worth a look, not broken)
      • Per-tab summary line
      • A short 'what this audit checks' legend
    """
    if not SLACK_AUDIT_WEBHOOK:
        return
    import json as _json
    warnings = warnings or []
    vtag = f'v{BUILD_VERSION}' if BUILD_VERSION else ''
    total = 0
    for r in report:
        try: total += int(r.split(':')[1].strip().split(' ')[0])
        except Exception: pass

    # A clean build should be one line. Nobody reads a wall of green ticks, and a
    # message people skim is a message that hides the one line that mattered.
    if not problems and not warnings:
        clean = f':white_check_mark: *Catalog {vtag} built clean* — {total} products, {len(report)} tabs, nothing to fix.'
        if invoice is not None and invoice.get('reachable') and not invoice.get('ok'):
            clean += '\n:red_circle: _But the invoice system reported issues — see the console._'
        try:
            req = Request(SLACK_AUDIT_WEBHOOK, data=_json.dumps({'text': clean}).encode('utf-8'),
                          headers={'Content-Type': 'application/json'}, method='POST')
            urlopen(req, timeout=15)
            print('Slack audit posted. (clean, one line)')
        except Exception as e:
            print(f'Slack audit failed (non-fatal): {e}')
        return

    if problems:
        headline = f':rotating_light: *Catalog {vtag} — {len(problems)} problem(s)*'
    else:
        headline = f':warning: *Catalog {vtag} — {len(warnings)} thing(s) to review*'

    parts = [headline]

    # ── Invoice system health + automatic version sync ──
    if invoice is not None:
        parts.append('')
        if not invoice.get('reachable'):
            parts.append('*:electric_plug: Invoice system:* :red_circle: could not reach it to check. '
                         'Approvals/quotes may still work, but this build could not confirm. '
                         '(Deploy Code.gs with the health endpoint if this is the first run.)')
        else:
            seen = invoice.get('version')          # catalog version the invoice can see (currently live)
            live = invoice.get('live_version')     # what this build knows is currently live
            nxt  = invoice.get('next_version')     # version this build will publish
            in_sync = invoice.get('in_sync')
            inv_ok = ':white_check_mark:' if invoice.get('ok') else ':red_circle:'
            inv_word = 'healthy' if invoice.get('ok') else 'ISSUES FOUND'
            stats = invoice.get('stats', {})
            reps = stats.get('repCount')
            rep_txt = f' · {reps} reps' if reps is not None else ''

            if in_sync is True:
                sync_line = (f':white_check_mark: reading catalog v{seen or "?"} '
                             f'(auto-synced — single source of truth)')
            elif in_sync is False:
                sync_line = (f':rotating_light: *version mismatch* — invoice is reading catalog '
                             f'v{seen or "?"}, but the live catalog is v{live or "?"}. '
                             f'This usually means the last catalog deploy did not publish, or the '
                             f'invoice URL points at a stale/cached file. Check that '
                             f'exclusive-hemp-farms.com/dashboard_data.json shows v{live or "?"}.')
            else:
                sync_line = (':grey_question: reached the invoice, but it could not read the catalog '
                             'version URL (exclusive-hemp-farms.com/dashboard_data.json). '
                             'Version sync unconfirmed.')

            if invoice.get('ok') and in_sync is True:
                parts.append(f'_Invoice system healthy{rep_txt}, versions in sync._')
            else:
                parts.append(f'*:electric_plug: Invoice system:* {inv_ok} {inv_word}{rep_txt} — {sync_line}')
            # After THIS build deploys, the live version becomes nxt; the invoice will
            # read that automatically on its next check. Note it so the flow is clear.
            # (Version drift after a deploy is expected and not worth a line.)
            for p in invoice.get('problems', []):
                parts.append(f'   :red_circle: {p}')
            for w in invoice.get('warnings', [])[:8]:
                parts.append(f'   :large_yellow_circle: {w}')
            if len(invoice.get('warnings', [])) > 8:
                parts.append(f'   _…and {len(invoice["warnings"])-8} more invoice warning(s)._')

    if problems:
        parts.append('')
        parts.append('*:red_circle: PROBLEMS (something is broken or products are missing):*')
        for p in problems:
            parts.append(f'• {p}')

    if warnings:
        parts.append('')
        parts.append('*:large_yellow_circle: WARNINGS (worth a look — not broken):*')
        for w in warnings:
            parts.append(f'• {w}')

    # Only the tabs that actually have something wrong. A clean tab needs no line.
    bad_tabs = [r for r in report if '⚠️' in r]
    if bad_tabs:
        parts.append('')
        parts.append('*Tabs with something wrong:*')
        for r in bad_tabs:
            parts.append(f'• {r}')

    # Inventory change report
    if changes and not changes.get('first_run'):
        c = changes
        if any([c['added'], c['removed'], c['price_changes'], c['went_oos'], c['back_in']]):
            parts.append('')
            parts.append('*:package: Catalog changes since last build:*')
            if c['added']:
                parts.append(f":new: *{len(c['added'])} added:* " +
                             ', '.join(x['name'] for x in c['added'][:8]) +
                             (' …' if len(c['added'])>8 else ''))
            if c['removed']:
                parts.append(f":x: *{len(c['removed'])} removed:* " +
                             ', '.join(x['name'] for x in c['removed'][:8]) +
                             (' …' if len(c['removed'])>8 else ''))
            if c['price_changes']:
                parts.append(f":heavy_dollar_sign: *{len(c['price_changes'])} price change(s):*")
                for pc in c['price_changes'][:8]:
                    parts.append(f"   • {pc['name']}: {_price_diff_pretty(pc['old'], pc['new'])}")
                if len(c['price_changes'])>8:
                    parts.append('   • …')
            if c['went_oos']:
                parts.append(f":red_circle: *{len(c['went_oos'])} went out of stock:* " +
                             ', '.join(x['name'] for x in c['went_oos'][:8]) +
                             (' …' if len(c['went_oos'])>8 else ''))
            if c['back_in']:
                parts.append(f":green_circle: *{len(c['back_in'])} back in stock:* " +
                             ', '.join(x['name'] for x in c['back_in'][:8]) +
                             (' …' if len(c['back_in'])>8 else ''))
        # (No changes needs no line.)

    parts.append('')
    # This used to say "copy this into your Claude chat", which reads as though
    # the system needs outside help to function. It does not — the message
    # already says what is wrong and what to do about it.
    parts.append('_Everything above is fixable in the inventory sheet. '
                 'Nothing here stops the catalog or the invoice system working._')

    text = '\n'.join(parts)
    # Slack has a ~40k char limit per message; trim defensively.
    if len(text) > 38000:
        text = text[:38000] + '\n… (truncated)'

    try:
        req = Request(
            SLACK_AUDIT_WEBHOOK,
            data=_json.dumps({'text': text}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
            method='POST')
        urlopen(req, timeout=15)
        status = 'ISSUES' if problems else ('warnings' if warnings else 'clean')
        print(f'Slack audit posted. ({status})')
    except Exception as e:
        print(f'Slack audit failed (non-fatal): {e}')


# The replacement wholesale sign-up form. Native to the page, posts to the
# invoice system, and tells the person what happens next.
LEAD_FORM_HTML = """<div style="background:rgba(255,255,255,.03);border:1px solid rgba(168,85,247,.25);
    border-radius:20px;padding:26px 24px;">
    <div class="co-fields" id="leadFields">
      <input id="ldName"  class="co-input" placeholder="Your name *">
      <input id="ldShop"  class="co-input" placeholder="Business name">
      <input id="ldPhone" class="co-input" placeholder="Phone *">
      <input id="ldEmail" class="co-input" placeholder="Email *">
      <input id="ldState" class="co-input" placeholder="What state are you in?">
      <input id="ldSell"  class="co-input" placeholder="What do you currently sell?">
      <textarea id="ldNotes" class="co-input" rows="3"
        placeholder="Anything you are looking for in particular?"></textarea>
    </div>
    <button id="ldBtn" class="co-btn" style="margin-top:14px" onclick="sendLead()">
      Open My Wholesale Account</button>
    <div class="co-compliance">Licensed wholesale buyers only. We reply within one business day.</div>
  </div>
  <script>
  async function sendLead(){
    var g=function(id){ var e=document.getElementById(id); return e?e.value.trim():''; };
    if(!g('ldName')||!g('ldPhone')||!g('ldEmail')){
      alert('Please enter your name, phone and email.'); return; }
    var b=document.getElementById('ldBtn');
    b.disabled=true; b.textContent='Sending…';
    try{
      var r=await fetch(APPS_SCRIPT_URL,{method:'POST',
        headers:{'Content-Type':'text/plain;charset=utf-8'},
        body:JSON.stringify({action:'catalogLead',secret:CATALOG_SECRET,rep:getRep(),
          customer:{name:g('ldName'),shop:g('ldShop'),phone:g('ldPhone'),
                    email:g('ldEmail'),state:g('ldState'),selling:g('ldSell')},
          notes:g('ldNotes')})});
      var d=await r.json();
      if(!d.ok) throw new Error(d.msg||'failed');
      document.getElementById('orderForm').innerHTML=
        '<div class="co-success" style="padding:40px 20px">'+
          '<div class="co-success-icon">&#10003;</div>'+
          '<h3>Thanks &mdash; we have got it.</h3>'+
          '<p>Somebody will be in touch within one business day with pricing and COAs.</p>'+
          '<p class="co-success-sub">In a hurry? Call or text (408) 444-HEMP.</p>'+
        '</div>';
    }catch(e){
      b.disabled=false; b.textContent='Open My Wholesale Account';
      alert('Sorry, that did not send. Please call or text (408) 444-HEMP.');
    }
  }
  </script>"""

# ═══════════════════════════════════════════════════════════════════════════
#  INDEX.HTML CLEANUP
#
#  Runs before the front-end patches, every build. Each of these fixes
#  something that is wrong on the live page right now.
# ═══════════════════════════════════════════════════════════════════════════
def clean_index(html):
    notes = []

    # ── 1. The Texas marquee. It announces rules starting "JULY 31", which is
    #       in the past, and scrolls it across the top of every page view.
    pat = re.compile(r'\n?<!--\s*═*\s*TEXAS COMPLIANCE MARQUEE\s*═*\s*-->\s*'
                     r'<div class="tx-marquee".*?</div>\s*</div>\s*', re.S)
    html, n = pat.subn('\n', html, count=1)
    if n: notes.append('removed the Texas compliance marquee')

    # ── 2. Duplicate checkout blocks.
    #
    #  apply_patches skips a patch when its NEW text is already present, and
    #  otherwise inserts it after OLD. When the patch text is edited, the new
    #  version is not found but OLD still is — so it appends a SECOND copy, and
    #  a third, and so on. The live page carries five.
    #
    #  Only the last copy wins at runtime, so the page works; it is just tens of
    #  kilobytes of dead script that grows with every edit. This keeps the
    #  newest and drops the rest, every build.
    blk = re.compile(r'<style>\s*\.co-totalbox\{.*?</script>', re.S)
    found = blk.findall(html)
    if len(found) > 1:
        newest = found[-1]
        html = blk.sub('', html)
        html = html.replace('</body>', newest + '\n</body>', 1)
        notes.append(f'removed {len(found)-1} duplicate checkout block(s)')

    # ── 3. Cloudflare email obfuscation.
    #
    #  This page was saved from a Cloudflare-served site. The decoder lives at
    #  /cdn-cgi/, which does not exist on Netlify — so the script 404s, the
    #  address never decodes, and every visitor sees the literal text
    #  "[email protected]" with a link to a missing page.
    def cf_decode(h):
        k = int(h[:2], 16)
        return ''.join(chr(int(h[i:i+2], 16) ^ k) for i in range(2, len(h), 2))

    addrs = set()
    for m in re.finditer(r'/cdn-cgi/l/email-protection#([0-9a-fA-F]+)', html):
        try: addrs.add(cf_decode(m.group(1)))
        except Exception: pass
    real = sorted(addrs)[0] if addrs else 'Scott@ExclusiveHempFarms.com'

    before = html
    html = re.sub(r'/cdn-cgi/l/email-protection#[0-9a-fA-F]+', 'mailto:' + real, html)
    html = re.sub(r'<span class="__cf_email__"[^>]*>.*?</span>', real, html, flags=re.S)
    html = re.sub(r'<script[^>]*cloudflare-static/email-decode\.min\.js[^>]*>\s*</script>', '', html)
    if html != before: notes.append(f'fixed the broken email link ({real})')

    # ── 4. DataScalePro. The subscription is not paid; the script 404s.
    before = html
    html = re.sub(r'\s*<script src="https://link\.datascalepro\.com/js/form_embed\.js"></script>', '', html)
    html = re.sub(r'<div class="footer-dsp">.*?</div>\s*', '', html, flags=re.S)
    html = re.sub(r'<div class="ctab-dsp">.*?</div>\s*</div>\s*', '', html, flags=re.S)
    html = re.sub(r'<div class="hdr-dsp">.*?</div>\s*</div>\s*</div>\s*', '', html, flags=re.S)
    if html != before: notes.append('removed the DataScalePro script and credits')

    # ── 4b. The announcement bar.
    #
    #  Re-inserted on every build so the message can be changed in one place.
    #  Any previous copy is stripped first, or edits would stack the way the
    #  checkout block did.
    html = re.sub(r'<div class="ehf-bar"[\s\S]*?</div>\s*</div>\s*', '', html)
    html = re.sub(r'\n?/\* EHF-BAR \*/[\s\S]*?/\* /EHF-BAR \*/\n?', '', html)
    if CATALOG_BANNER_SHOW:
        # after the age gate and the contact strip, before the header
        m = re.search(r'(<!-- HEADER -->)', html)
        if m:
            html = html[:m.start()] + CATALOG_BANNER + '\n\n' + html[m.start():]
            notes.append('announcement bar in place')
        html = html.replace('</style>',
            '/* EHF-BAR */' + CATALOG_BANNER_CSS + '/* /EHF-BAR */\n</style>', 1)

    # ── 4c. The share interface.
    #
    #  Stripped and re-inserted on every build for the same reason as the
    #  announcement bar: apply_frontend_patches() skips a patch whose NEW text
    #  is already present, so an EDITED block is not recognised and gets
    #  appended a second time, then a third. The checkout block reached five
    #  copies that way. Sentinels make the previous copy findable whatever it
    #  used to say.
    html, _n = re.subn(r'<!-- EHF-SHARE -->[\s\S]*?<!-- /EHF-SHARE -->\s*', '', html)
    if _n: notes.append(f'removed {_n} previous share block(s)')

    # ── 4d. The access gate and the suppressed-catalog notice.
    #
    #  Stripped and re-inserted every build, same reasoning as the share block:
    #  an edited block is no longer recognised by its own text, so without
    #  sentinels it gets appended a second time rather than replaced.
    html, _n = re.subn(r'<!-- EHF-GATE -->[\s\S]*?<!-- /EHF-GATE -->\s*', '', html)
    if _n: notes.append(f'removed {_n} previous access gate(s)')
    html, _n = re.subn(r'<!-- EHF-SUPPRESSED -->[\s\S]*?<!-- /EHF-SUPPRESSED -->\s*', '', html)
    if _n: notes.append(f'removed {_n} previous catalog notice(s)')

    # ── 5a. The heading above the form.
    #
    #  It said "REQUEST WHOLESALE PRICING" on a page where every price is
    #  already visible. That makes the catalog look like it is holding
    #  something back, and it gives a buyer who has seen the prices no reason
    #  to fill anything in.
    pat = re.compile(
        r'(<div style="text-align:center;margin-bottom:20px;">\s*'
        r'<div style="font-family:\'Orbitron\',sans-serif;font-size:18px;font-weight:700;[^"]*">\s*)'
        r'REQUEST WHOLESALE PRICING'
        r'(\s*</div>\s*<div style="font-family:\'DM Sans\',sans-serif;font-size:13px;color:var\(--muted\);line-height:1\.6;">\s*)'
        r'.*?'
        r'(\s*</div>)', re.S)
    html, n = pat.subn(
        r'\1OPEN A WHOLESALE ACCOUNT\2'
        'The prices you see are our wholesale prices — nothing is hidden.<br>'
        'Tell us who you are and we will set you up with a rep who knows your '
        'market and can answer anything before your first order.'
        r'\3', html, count=1)
    if n: notes.append('reworded the sign-up heading (prices are already shown)')

    # ── 5c. The tab label. "Sign Up for a Wholesale Account" is long enough to
    #        wrap awkwardly on the mobile tab grid, and now says the same thing
    #        as the heading it opens.
    html, n = re.subn(r'>Sign Up for a Wholesale Account</button>',
                      '>Open an Account</button>', html, count=1)
    if n: notes.append('shortened the sign-up tab label')

    # ── 5b. The wholesale sign-up form.
    #
    #  The embedded DataScalePro form is dead. Anybody filling it in reaches
    #  nothing — no record, no notification, no reply. Replaced with a form that
    #  posts to the invoice system, files the lead and messages Scott.
    pat = re.compile(r'<div style="background:rgba\(255,255,255,\.03\);border:1px solid rgba\(168,85,247,\.25\);\s*'
                     r'border-radius:20px;overflow:hidden;min-height:740px;">\s*<iframe.*?</iframe>\s*</div>', re.S)
    html, n = pat.subn(LEAD_FORM_HTML, html, count=1)
    if n: notes.append('replaced the dead sign-up form with a working one')

    return html, notes

def main():
    global BUILD_VERSION
    print(f'\n=== EHF Catalog Builder v8 (per-section price ladders) — {datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")} ===')
    # Bump the version FIRST so it is available to every downstream write:
    # dashboard_data.json (which the invoice reads for sync), Slack audit, HTML
    # footer stamp. Setting it late produced dashboard_data.json with an empty
    # "version" field, which broke the invoice's version-sync check.
    BUILD_VERSION = get_next_version()
    print(f'  Build version: v{BUILD_VERSION}')

    # ── Fetch all sheet tabs ──
    print('Fetching sheets...')
    flower_rows   = fetch_sheet('THCa Flower')
    preroll_rows  = fetch_sheet('PreRoll')
    vape_rows     = fetch_sheet('Vape')
    edibles_rows  = fetch_sheet('Edibles')
    extracts_rows = fetch_sheet('Extracts')
    syrup_rows    = fetch_sheet('Syrup')
    topicals_rows = fetch_sheet('Topicals')
    gelcaps_rows  = fetch_sheet('GelCaps/Tinctures')

    print(f'  Flower rows fetched: {len(flower_rows)}')
    if not flower_rows:
        print('ERROR: Could not fetch sheet data. Check that the sheet is set to Anyone with link can view.')
        sys.exit(1)

    # ── Hash sheet data to detect changes ──
    all_raw = str(flower_rows)+str(preroll_rows)+str(vape_rows)+str(edibles_rows)+str(extracts_rows)+str(syrup_rows)+str(topicals_rows)+str(gelcaps_rows)
    data_hash = hashlib.md5(all_raw.encode()).hexdigest()
    prev_hash = ''
    if os.path.exists(HASH_FILE):
        prev_hash = open(HASH_FILE).read().strip()
    force = os.environ.get('FORCE_REBUILD','').lower() in ('1','true','yes')
    if data_hash == prev_hash and not force:
        print('No changes detected in sheet data. Skipping deploy.')
        return
    reason = 'Forced rebuild' if force else f'Changes detected (hash {prev_hash[:8] or "none"} → {data_hash[:8]})'
    print(f'{reason}. Rebuilding...')

    # ── Parse all tabs ──
    flower_items   = parse_flower(flower_rows)
    preroll_items  = parse_preroll(preroll_rows)
    vape_items     = parse_vape(vape_rows)
    edibles_items  = parse_edibles(edibles_rows)
    extracts_items = parse_generic(extracts_rows, 'EXTRACTS')
    syrup_items    = parse_generic(syrup_rows, 'SYRUP')
    topicals_items = parse_generic(topicals_rows, 'TOPICALS')
    gelcaps_items  = parse_generic(gelcaps_rows, 'GELCAPS')


    print(f'  Flower: {len(flower_items)} | PreRoll: {len([x for x in preroll_items if not x.get("sec")])} | Vape: {len([x for x in vape_items if not x.get("sec")])} | Edibles: {len([x for x in edibles_items if not x.get("sec")])}')

    # ── SELF-AUDIT: account for every row, compare to last run, alert Slack on problems ──
    _audit_report, _audit_problems, _audit_warnings = audit_build({
        'Flower':   (flower_rows,   flower_items),
        'PreRoll':  (preroll_rows,  preroll_items),
        'Vape':     (vape_rows,     vape_items),
        'Edibles':  (edibles_rows,  edibles_items),
        'Extracts': (extracts_rows, extracts_items),
        'Syrup':    (syrup_rows,    syrup_items),
        'Topicals': (topicals_rows, topicals_items),
        'GelCaps':  (gelcaps_rows,  gelcaps_items),
    })
    print('  --- BUILD AUDIT ---')
    for _line in _audit_report:
        print(f'    {_line}')
    if _audit_problems:
        print('  !!! AUDIT PROBLEMS !!!')
        for _p in _audit_problems:
            print(f'    [PROBLEM] {_p}')
    if _audit_warnings:
        print('  --- audit warnings ---')
        for _w in _audit_warnings:
            print(f'    [warn] {_w}')

    # ── Inventory change tracking (added/removed/price/stock) ──
    _parsed_for_diff = {
        'Flower':   (flower_rows,   flower_items),
        'PreRoll':  (preroll_rows,  preroll_items),
        'Vape':     (vape_rows,     vape_items),
        'Edibles':  (edibles_rows,  edibles_items),
        'Extracts': (extracts_rows, extracts_items),
        'Syrup':    (syrup_rows,    syrup_items),
        'Topicals': (topicals_rows, topicals_items),
        'GelCaps':  (gelcaps_rows,  gelcaps_items),
    }
    _snap = snapshot_products(_parsed_for_diff)
    _changes = diff_inventory(_snap)
    _c = _changes
    print('  --- INVENTORY CHANGES ---')
    print(f"    +{len(_c['added'])} added, -{len(_c['removed'])} removed, "
          f"{len(_c['price_changes'])} price changes, "
          f"{len(_c['went_oos'])} went OOS, {len(_c['back_in'])} back in stock")

    # Capture the version that is CURRENTLY live (previous build) BEFORE we
    # overwrite dashboard_data.json — the invoice reads this same live value.
    _prev_live_version = ''
    try:
        if os.path.exists('dashboard_data.json'):
            with open('dashboard_data.json') as _pf:
                _prev_live_version = str((json.load(_pf) or {}).get('version', '') or '')
    except Exception:
        _prev_live_version = ''

    # Write a JSON the dashboard can read
    try:
        import json as _dj
        _dj.dump({'version': BUILD_VERSION,
                  'built': datetime.now(timezone.utc).isoformat(),
                  'counts': {t: len([x for x in it if not x.get('sec')])
                             for t,(r,it) in _parsed_for_diff.items()},
                  'changes': _changes}, open('dashboard_data.json','w'), indent=1)
    except Exception as _e:
        print(f'    dashboard_data.json write failed: {_e}')

    # Check the invoice system's health + version sync (best-effort; never blocks).
    _invoice = check_invoice_health(BUILD_VERSION, _prev_live_version)
    if _invoice.get('reachable'):
        print(f"  --- INVOICE HEALTH --- invoice sees catalog v{_invoice.get('version')} "
              f"(live now: v{_invoice.get('live_version')}, this build: v{BUILD_VERSION}) "
              f"ok={_invoice.get('ok')} in_sync={_invoice.get('in_sync')} "
              f"({len(_invoice.get('problems',[]))} problems, {len(_invoice.get('warnings',[]))} warnings)")
    else:
        print("  --- INVOICE HEALTH --- unreachable")

    send_slack_audit(_audit_report, _audit_problems, _audit_warnings, _changes, _invoice)

    # ── Build JS arrays ──
    flower_js  = build_flower_js(flower_items)
    anim_js    = build_anim_js(flower_items)
    preroll_js = build_preroll_js(preroll_items)
    vape_js    = build_vape_js(vape_items)
    edibles_js = build_edibles_js(edibles_items)
    extracts_js= build_generic_js(extracts_items, 'EXTRACTS')
    syrup_js   = build_generic_js(syrup_items, 'SYRUP')
    topicals_js= build_generic_js(topicals_items, 'TOPICALS')
    gelcaps_js = build_generic_js(gelcaps_items, 'GELCAPS')

    # ── Load and patch HTML ──
    if not os.path.exists(HTML_FILE):
        print(f'ERROR: {HTML_FILE} not found in repo.')
        print(f'ACTION REQUIRED: Make sure {HTML_FILE} exists in the GitHub repo root.')
        sys.exit(0)  # exit 0 so workflow shows yellow, not red
    html = open(HTML_FILE, encoding='utf-8').read()

    # Every build: strip the dead and duplicated markup before patching, so the
    # cleanup cannot be undone by a patch re-inserting what it just removed.
    html, _clean_notes = clean_index(html)
    for _cn in _clean_notes:
        print(f'    cleaned: {_cn}')

    html, _fe_problems = apply_frontend_patches(html)
    for _fp in _fe_problems:
        print(f'    [PROBLEM] {_fp}')
        _audit_problems.append(_fp)

    # CATALOG_PUBLISH_ONLY decides which of these actually reach the site. A
    # suppressed tab is injected as an empty array, so the page builds normally
    # with that category simply absent. Nothing is removed from the spreadsheet.
    flower_js   = suppress_tab('FLOWER',   flower_js)
    preroll_js  = suppress_tab('PREROLL',  preroll_js)
    vape_js     = suppress_tab('VAPE',     vape_js)
    edibles_js  = suppress_tab('EDIBLES',  edibles_js)
    extracts_js = suppress_tab('EXTRACTS', extracts_js)
    syrup_js    = suppress_tab('SYRUP',    syrup_js)
    topicals_js = suppress_tab('TOPICALS', topicals_js)
    gelcaps_js  = suppress_tab('GELCAPS',  gelcaps_js)

    html = inject(html, 'FLOWER',   flower_js,   'PREROLL')
    html = inject(html, 'PREROLL',  preroll_js,  'VAPE')
    html = inject(html, 'VAPE',     vape_js,     'EDIBLES')
    html = inject(html, 'EDIBLES',  edibles_js,  'EXTRACTS')
    html = inject(html, 'EXTRACTS', extracts_js, 'SYRUP')
    html = inject(html, 'SYRUP',    syrup_js,    'TOPICALS')
    html = inject(html, 'TOPICALS', topicals_js, 'GELCAPS')
    # The share runtime rides along with the product data, not as a separate
    # patch. It must run after the arrays exist and before the page renders
    # them — and anything sitting between `const GELCAPS=[` and `const TABS=`
    # is exactly what the next build's inject() replaces, so putting it here is
    # what keeps it from being silently deleted.
    html = inject(html, 'GELCAPS',  gelcaps_js + '\n\n' + share_runtime_js(),  'TABS')

    # The access gate goes in directly after <body> so it paints before the
    # catalog does — a gate that appears a moment after the prices have already
    # rendered is not a gate at all.
    _gate = gate_html()
    if _gate and '<!-- EHF-GATE -->' not in html:
        _m = re.search(r'<body[^>]*>', html)
        if _m:
            html = html[:_m.end()] + '\n' + _gate + html[_m.end():]
            print('    access gate in place')
        else:
            _audit_problems.append('*The access gate could not be added* — index.html has no '
                                   '<body> tag. The catalog is NOT gated.')

    # The notice explaining a narrowed catalog, directly after the gate.
    _sup = suppressed_notice_html()
    if _sup and '<!-- EHF-SUPPRESSED -->' not in html:
        _m2 = re.search(r'<body[^>]*>', html)
        if _m2:
            _at = html.find('<!-- /EHF-GATE -->')
            _at = (_at + len('<!-- /EHF-GATE -->')) if _at >= 0 else _m2.end()
            html = html[:_at] + '\n' + _sup + html[_at:]
            print('    suppressed-catalog notice in place')

    # The share interface. clean_index() stripped any previous copy above, so
    # this adds exactly one.
    if '<!-- EHF-SHARE -->' not in html:
        if '</body>' in html:
            html = html.replace('</body>', SHARE_UI_HTML + '\n</body>', 1)
            print('    share interface in place')
        else:
            _audit_problems.append('*The share interface could not be added* — index.html has '
                                   'no </body>. Sharing is NOT on the live site.')

    # Replace ANIM map
    anim_s = html.find('const ANIM={')
    anim_e = html.find('};', anim_s) + 2
    if anim_s != -1 and anim_e > anim_s:
        html = html[:anim_s] + anim_js + html[anim_e:]

    # Update timestamps (reflects last CONTENT change — build skips when unchanged).
    now = datetime.now(timezone.utc)
    date_str  = f"{now.month}/{now.day}/{str(now.year)[2:]} {now.hour}:{now.minute:02d}"
    long_date = now.strftime('%B') + f' {now.day}, {now.year}'
    # Header stamp: match ONLY the id="upd" div, not the footer's "Last Updated".
    html = re.sub(r'(<div class="hdr-upd" id="upd">)Updated: [^<]+(</div>)',
                  r'\g<1>Updated: ' + date_str + r'\g<2>', html)
    # Footer version stamp. NOTE: this used to require the literal text
    # "Last Updated:" after the version, but the footer actually reads
    # "Prices current as of:" — so the pattern never matched and the site showed
    # a frozen "Catalog v3.4" no matter how many times version.txt incremented.
    # Matching the version token alone is both correct and layout-independent.
    html = re.sub(r'Catalog v[\d.]+', f'Catalog v{BUILD_VERSION}', html)
    # Pricing-error protection. Injected on every build so it can never be lost
    # by an index.html edit. Idempotent — only added when not already present.
    if 'Pricing Errors:' not in html:
        html = html.replace(
            '<strong>Age Restriction:</strong>',
            '<strong>Pricing Errors:</strong> All prices, quantities, tier breaks and product '
            'descriptions shown in this catalog are provided for reference only and are subject '
            'to change without notice. They are an invitation to enquire, not a binding offer. '
            'In the event of a typographical, clerical, data-entry or system error affecting any '
            'price, unit quantity, tier quantity, or description, EHF reserves the right to '
            'correct the error and to decline, cancel or amend any order or quotation placed at '
            'the erroneous figure, whether or not that order has been acknowledged. '
            '<strong>EHF does not honor pricing or quantity errors.</strong> No order is binding '
            'until confirmed in writing by EHF on a formal invoice.<br><br>'
            '<strong>Age Restriction:</strong>', 1)

    # Keep the "Prices current as of" stamp honest — it moves with every rebuild.
    html = re.sub(r'Prices current as of: [^&<]+',
                  f'Prices current as of: {long_date} ', html)

    # Write updated HTML back to repo file
    open(HTML_FILE, 'w', encoding='utf-8').write(html)
    print(f'  HTML updated ({len(html):,} chars)')

    # ── Deploy to Netlify ──
    print('Deploying to Netlify...')
    success = deploy_to_netlify(html)

    # ── Save hash (so next run knows we already deployed this data) ──
    if success:
        open(HASH_FILE, 'w').write(data_hash)
        print(f'  Hash saved: {data_hash[:8]}')

    print('Done.')

if __name__ == '__main__':
    main()
