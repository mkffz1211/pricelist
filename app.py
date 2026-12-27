"""
Internal Ticket Price Lookup Tool
----------------------------------
Pick a home team; the away dropdown lists only the clubs that team plays
AT HOME (Premier League from LiveScore + Champions League from the fixture list).
Get a price list, base prices, or a WhatsApp-style customer message.

HOW TO RUN:
1. pip install flask requests beautifulsoup4
2. python app.py
3. Open your browser to http://127.0.0.1:5000
"""

from flask import Flask, request, render_template_string, session, redirect, jsonify
import requests
from bs4 import BeautifulSoup
from urllib.parse import urlencode
import re
import unicodedata
import datetime
import secrets
import concurrent.futures
import json
import threading
import time

app = Flask(__name__)
# New random key on every start, so the saved search clears on restart.
app.secret_key = secrets.token_hex(32)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# One shared HTTP session. The currency cookie makes the site return prices in GBP.
http = requests.Session()
http.headers.update(HEADERS)
http.cookies.set("lft-selected-currency", "gbp", domain="www.livefootballtickets.com", path="/")

BASE_SYMBOL = "£"

# Home Team dropdown: clubs we have a category map for.
HOME_TEAMS = [
    "Arsenal",
    "Chelsea",
    "Liverpool",
    "Tottenham Hotspur",
    "Manchester United",
    "Manchester City",
]

# Fixtures that have already been played. Each entry is (home, away).
PLAYED_FIXTURES = {
    ("Arsenal", "Coventry City"),
}

# Seats Arrangements. Singles: no qty and no seatedTogether.
# Pairs and Trios: seatedTogether=true with qty 2 / 3.
SEAT_MODES = {
    "singles": {"label": "Singles", "qty": None, "seated": False,
                "header": "الاسعار للشخص الواحد فرديات  (كل شخص لحاله)"},
    "pairs": {"label": "Pairs", "qty": "2", "seated": True,
              "header": "الاسعار للشخص و اقصاها اثنين متجاورة"},
    "singles_pairs": {"label": "Singles & Pairs", "qty": "2", "seated": True,
                      "header": None},
    "trios": {"label": "Trios", "qty": "3", "seated": True,
              "header": "الاسعار للشخص الواحد و اقصاها ثلاث متجاورة"},
}
DEFAULT_SEAT_MODE = "pairs"

# Price filter: "average" = mean of the 3 lowest prices per stand (default),
# "lowest" = the single lowest price per stand.
PRICE_MODES = {
    "average": {"label": "Average (lowest 3)"},
    "lowest": {"label": "Lowest"},
}
DEFAULT_PRICE_MODE = "average"

# Margin: added to the final message price (after +30% and round down to £5).
MARGIN_MIN, MARGIN_MAX, MARGIN_STEP = 0, 200, 10
DEFAULT_MARGIN = 0

BASE_DOMAIN = "https://www.livefootballtickets.com/us/fixtures/"
URL_SUFFIX = {
    "premier_league": "english-premier-league",
    "champions_league": "champions-league",
}

# Some team names don't slugify cleanly.
SLUG_OVERRIDES = {
    "Brighton and Hove Albion": "brighton-hove-albion",
    "Inter Milan": "inter-milan",
}

TABS = [
    ("prices", "/pricelist", "📋 Prices", "Show prices →", "Every stand, one glance"),
    ("base", "/baseprice", "💰 Base", "Get base prices →", "Your cost prices"),
    ("message", "/message", "💬 Message", "Generate message →", "Ready to send"),
]


def strip_accents(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def slugify(team_name):
    slug = strip_accents(team_name).lower().strip()
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    slug = re.sub(r"\s+", "-", slug)
    return slug


def team_slug(team_name):
    return SLUG_OVERRIDES.get(team_name, slugify(team_name))


def build_fixture_url_with_connector(home_team, away_team, connector, url_suffix):
    return f"{BASE_DOMAIN}{team_slug(home_team)}-{connector}-{team_slug(away_team)}-tickets-{url_suffix}.html"


def find_fixture_url(home_team, away_team, url_suffix):
    """Check both '-v-' and '-vs-' fixture URLs in parallel; prefer '-v-'."""
    candidates = {
        connector: build_fixture_url_with_connector(home_team, away_team, connector, url_suffix)
        for connector in ("v", "vs")
    }

    def check(connector):
        url = candidates[connector]
        try:
            resp = http.get(url, timeout=10)
            return url if resp.status_code == 200 else None
        except requests.RequestException:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        results = {c: executor.submit(check, c) for c in ("v", "vs")}
        v_result = results["v"].result()
        if v_result:
            return v_result
        return results["vs"].result()


# ---------------------------------------------------------------------------
# Away teams per home team: LiveScore (Premier League) + Champions League list
# ---------------------------------------------------------------------------

LIVESCORE_TEAM_URLS = {
    "Arsenal": "https://www.livescore.com/en/football/team/arsenal/2773/fixtures/",
    "Manchester City": "https://www.livescore.com/en/football/team/man-city/12633/fixtures/",
    "Manchester United": "https://www.livescore.com/en/football/team/manchester-united/2810/fixtures/",
    "Liverpool": "https://www.livescore.com/en/football/team/liverpool/3340/fixtures/",
    "Chelsea": "https://www.livescore.com/en/football/team/chelsea/2881/fixtures/",
    "Tottenham Hotspur": "https://www.livescore.com/en/football/team/tottenham-hotspur/3339/fixtures/",
}

# LiveScore spells some clubs differently from our team list.
LIVESCORE_NAME_ALIASES = {
    "Man City": "Manchester City",
    "Man Utd": "Manchester United",
    "Man United": "Manchester United",
    "Spurs": "Tottenham Hotspur",
    "Tottenham": "Tottenham Hotspur",
    "Brighton & Hove Albion": "Brighton and Hove Albion",
    "Brighton": "Brighton and Hove Albion",
    "Newcastle": "Newcastle United",
    "Nottingham": "Nottingham Forest",
    "Nott'm Forest": "Nottingham Forest",
    "Leeds": "Leeds United",
    "Ipswich": "Ipswich Town",
    "Atletico Madrid": "Atlético de Madrid",
    "Atlético Madrid": "Atlético de Madrid",
    "Inter": "Inter Milan",
    "Bayern München": "Bayern Munich",
    "Paris SG": "Paris Saint-Germain",
    "PSG": "Paris Saint-Germain",
}

_LIVESCORE_CACHE = {}
_LIVESCORE_LOCK = threading.Lock()

# ALL HOME fixtures per club: (date, away_team, competition). comp is "PL" or "CL".
# Past dates are dropped automatically in away_teams_for().
HOME_FIXTURES = {
    "Arsenal": [
        (datetime.date(2026, 8, 21), "Coventry City", "PL"),
        (datetime.date(2026, 9, 5), "Chelsea", "PL"),
        (datetime.date(2026, 10, 10), "Leeds United", "PL"),
        (datetime.date(2026, 10, 13), "Lille", "CL"),
        (datetime.date(2026, 10, 24), "Everton", "PL"),
        (datetime.date(2026, 11, 7), "Hull City", "PL"),
        (datetime.date(2026, 11, 24), "Borussia Dortmund", "CL"),
        (datetime.date(2026, 11, 28), "Manchester City", "PL"),
        (datetime.date(2026, 12, 9), "Real Madrid", "CL"),
        (datetime.date(2026, 12, 12), "Bournemouth", "PL"),
        (datetime.date(2026, 12, 19), "Manchester United", "PL"),
        (datetime.date(2027, 1, 2), "Ipswich Town", "PL"),
        (datetime.date(2027, 1, 6), "Brentford", "PL"),
        (datetime.date(2027, 1, 23), "Newcastle United", "PL"),
        (datetime.date(2027, 1, 27), "Sabah KF", "CL"),
        (datetime.date(2027, 2, 6), "Liverpool", "PL"),
        (datetime.date(2027, 2, 20), "Fulham", "PL"),
        (datetime.date(2027, 3, 3), "Crystal Palace", "PL"),
        (datetime.date(2027, 3, 20), "Sunderland", "PL"),
        (datetime.date(2027, 4, 17), "Aston Villa", "PL"),
        (datetime.date(2027, 5, 1), "Tottenham Hotspur", "PL"),
        (datetime.date(2027, 5, 15), "Nottingham Forest", "PL"),
        (datetime.date(2027, 5, 30), "Brighton and Hove Albion", "PL"),
    ],
    "Chelsea": [
        (datetime.date(2026, 8, 29), "Brighton and Hove Albion", "PL"),
        (datetime.date(2026, 9, 12), "Hull City", "PL"),
        (datetime.date(2026, 10, 10), "Bournemouth", "PL"),
        (datetime.date(2026, 10, 24), "Tottenham Hotspur", "PL"),
        (datetime.date(2026, 10, 31), "Manchester United", "PL"),
        (datetime.date(2026, 11, 21), "Leeds United", "PL"),
        (datetime.date(2026, 12, 2), "Crystal Palace", "PL"),
        (datetime.date(2026, 12, 5), "Liverpool", "PL"),
        (datetime.date(2026, 12, 19), "Aston Villa", "PL"),
        (datetime.date(2027, 1, 2), "Newcastle United", "PL"),
        (datetime.date(2027, 1, 16), "Sunderland", "PL"),
        (datetime.date(2027, 1, 30), "Nottingham Forest", "PL"),
        (datetime.date(2027, 2, 20), "Ipswich Town", "PL"),
        (datetime.date(2027, 3, 3), "Coventry City", "PL"),
        (datetime.date(2027, 3, 13), "Arsenal", "PL"),
        (datetime.date(2027, 4, 10), "Fulham", "PL"),
        (datetime.date(2027, 4, 24), "Manchester City", "PL"),
        (datetime.date(2027, 5, 15), "Everton", "PL"),
        (datetime.date(2027, 5, 30), "Brentford", "PL"),
    ],
    "Tottenham Hotspur": [
        (datetime.date(2026, 8, 29), "Newcastle United", "PL"),
        (datetime.date(2026, 9, 12), "Everton", "PL"),
        (datetime.date(2026, 9, 19), "Aston Villa", "PL"),
        (datetime.date(2026, 10, 19), "Coventry City", "PL"),
        (datetime.date(2026, 10, 31), "Crystal Palace", "PL"),
        (datetime.date(2026, 11, 21), "Ipswich Town", "PL"),
        (datetime.date(2026, 12, 2), "Fulham", "PL"),
        (datetime.date(2026, 12, 5), "Arsenal", "PL"),
        (datetime.date(2026, 12, 26), "Bournemouth", "PL"),
        (datetime.date(2026, 12, 30), "Brighton and Hove Albion", "PL"),
        (datetime.date(2027, 1, 16), "Leeds United", "PL"),
        (datetime.date(2027, 1, 30), "Sunderland", "PL"),
        (datetime.date(2027, 2, 10), "Manchester City", "PL"),
        (datetime.date(2027, 2, 27), "Liverpool", "PL"),
        (datetime.date(2027, 3, 13), "Nottingham Forest", "PL"),
        (datetime.date(2027, 4, 10), "Brentford", "PL"),
        (datetime.date(2027, 4, 24), "Hull City", "PL"),
        (datetime.date(2027, 5, 8), "Chelsea", "PL"),
        (datetime.date(2027, 5, 23), "Manchester United", "PL"),
    ],
    "Liverpool": [
        (datetime.date(2026, 8, 29), "Nottingham Forest", "PL"),
        (datetime.date(2026, 9, 9), "Atlético de Madrid", "CL"),
        (datetime.date(2026, 9, 12), "Fulham", "PL"),
        (datetime.date(2026, 10, 10), "Manchester City", "PL"),
        (datetime.date(2026, 10, 20), "Villarreal", "CL"),
        (datetime.date(2026, 10, 24), "Brighton and Hove Albion", "PL"),
        (datetime.date(2026, 11, 1), "Arsenal", "PL"),
        (datetime.date(2026, 11, 21), "Manchester United", "PL"),
        (datetime.date(2026, 12, 2), "Sunderland", "PL"),
        (datetime.date(2026, 12, 9), "FC Porto", "CL"),
        (datetime.date(2026, 12, 12), "Leeds United", "PL"),
        (datetime.date(2026, 12, 19), "Tottenham Hotspur", "PL"),
        (datetime.date(2027, 1, 2), "Coventry City", "PL"),
        (datetime.date(2027, 1, 16), "Crystal Palace", "PL"),
        (datetime.date(2027, 1, 27), "RC Lens", "CL"),
        (datetime.date(2027, 1, 30), "Everton", "PL"),
        (datetime.date(2027, 2, 20), "Hull City", "PL"),
        (datetime.date(2027, 3, 3), "Aston Villa", "PL"),
        (datetime.date(2027, 3, 13), "Ipswich Town", "PL"),
        (datetime.date(2027, 4, 10), "Newcastle United", "PL"),
        (datetime.date(2027, 5, 1), "Chelsea", "PL"),
        (datetime.date(2027, 5, 15), "Brentford", "PL"),
        (datetime.date(2027, 5, 30), "Bournemouth", "PL"),
    ],
    "Manchester United": [
        (datetime.date(2026, 8, 29), "Ipswich Town", "PL"),
        (datetime.date(2026, 9, 10), "Sabah KF", "CL"),
        (datetime.date(2026, 9, 12), "Manchester City", "PL"),
        (datetime.date(2026, 10, 10), "Tottenham Hotspur", "PL"),
        (datetime.date(2026, 10, 25), "Bournemouth", "PL"),
        (datetime.date(2026, 11, 3), "AS Roma", "CL"),
        (datetime.date(2026, 11, 8), "Aston Villa", "PL"),
        (datetime.date(2026, 11, 28), "Brentford", "PL"),
        (datetime.date(2026, 12, 5), "Coventry City", "PL"),
        (datetime.date(2026, 12, 8), "RB Leipzig", "CL"),
        (datetime.date(2026, 12, 27), "Nottingham Forest", "PL"),
        (datetime.date(2026, 12, 30), "Sunderland", "PL"),
        (datetime.date(2027, 1, 7), "Newcastle United", "PL"),
        (datetime.date(2027, 1, 20), "Bayern Munich", "CL"),
        (datetime.date(2027, 1, 23), "Liverpool", "PL"),
        (datetime.date(2027, 2, 6), "Chelsea", "PL"),
        (datetime.date(2027, 2, 10), "Brighton and Hove Albion", "PL"),
        (datetime.date(2027, 2, 27), "Arsenal", "PL"),
        (datetime.date(2027, 3, 13), "Everton", "PL"),
        (datetime.date(2027, 4, 10), "Hull City", "PL"),
        (datetime.date(2027, 4, 24), "Crystal Palace", "PL"),
        (datetime.date(2027, 5, 15), "Leeds United", "PL"),
        (datetime.date(2027, 5, 30), "Fulham", "PL"),
    ],
    "Manchester City": [
        (datetime.date(2026, 8, 23), "Bournemouth", "PL"),
        (datetime.date(2026, 9, 5), "Coventry City", "PL"),
        (datetime.date(2026, 9, 19), "Sunderland", "PL"),
        (datetime.date(2026, 10, 14), "Paris Saint-Germain", "CL"),
        (datetime.date(2026, 10, 17), "Ipswich Town", "PL"),
        (datetime.date(2026, 10, 20), "AEK Athens", "CL"),
        (datetime.date(2026, 10, 31), "Brighton and Hove Albion", "PL"),
        (datetime.date(2026, 11, 21), "Fulham", "PL"),
        (datetime.date(2026, 11, 24), "Napoli", "CL"),
        (datetime.date(2026, 12, 2), "Leeds United", "PL"),
        (datetime.date(2026, 12, 12), "Chelsea", "PL"),
        (datetime.date(2026, 12, 19), "Hull City", "PL"),
        (datetime.date(2027, 1, 2), "Tottenham Hotspur", "PL"),
        (datetime.date(2027, 1, 16), "Nottingham Forest", "PL"),
        (datetime.date(2027, 1, 27), "Sporting CP", "CL"),
        (datetime.date(2027, 1, 30), "Arsenal", "PL"),
        (datetime.date(2027, 2, 20), "Newcastle United", "PL"),
        (datetime.date(2027, 3, 3), "Everton", "PL"),
        (datetime.date(2027, 3, 20), "Manchester United", "PL"),
        (datetime.date(2027, 4, 17), "Crystal Palace", "PL"),
        (datetime.date(2027, 5, 1), "Brentford", "PL"),
        (datetime.date(2027, 5, 8), "Liverpool", "PL"),
        (datetime.date(2027, 5, 23), "Aston Villa", "PL"),
    ],
}


def is_cl_fixture(home_team, away_team):
    """True if this home/away pair is a Champions League fixture."""
    return any(a == away_team and c == "CL" for _, a, c in HOME_FIXTURES.get(home_team, []))


def _norm(name):
    return strip_accents(name or "").lower().replace(".", "").strip()


def canonical_team(name):
    name = (name or "").strip()
    return LIVESCORE_NAME_ALIASES.get(name, name)


def _walk_events(node, out):
    """Recursively collect (home_name, away_name, start) for every match-like dict."""
    if isinstance(node, dict):
        home = node.get("homeTeam")
        away = node.get("awayTeam")
        if isinstance(home, dict) and isinstance(away, dict):
            start = node.get("startTimestamp") or node.get("startDate") or node.get("timestamp")
            out.append((home.get("name", ""), away.get("name", ""), start))
        for v in node.values():
            _walk_events(v, out)
    elif isinstance(node, list):
        for v in node:
            _walk_events(v, out)


def _to_date(value):
    """Accepts a unix timestamp (seconds) or an ISO date string."""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            return datetime.datetime.fromtimestamp(int(value)).date()
        return datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (ValueError, OSError, OverflowError):
        return None


def fetch_livescore_fixtures(home_team):
    """Return [(date, away_team)] where home_team is the HOME side, sorted by date."""
    url = LIVESCORE_TEAM_URLS.get(home_team)
    if not url:
        return []
    with _LIVESCORE_LOCK:
        if home_team in _LIVESCORE_CACHE:
            return _LIVESCORE_CACHE[home_team]

    resp = http.get(url, timeout=15)
    resp.raise_for_status()

    events = []
    soup = BeautifulSoup(resp.text, "html.parser")
    script = soup.find("script", id="__NEXT_DATA__")
    if script and script.string:
        try:
            _walk_events(json.loads(script.string), events)
        except json.JSONDecodeError:
            pass

    home_key = _norm(home_team)
    fixtures = []
    seen = set()
    for home_name, away_name, start in events:
        if _norm(canonical_team(home_name)) != home_key:
            continue
        match_date = _to_date(start)
        away = canonical_team(away_name)
        if not match_date or not away:
            continue
        key = (match_date, _norm(away))
        if key in seen:
            continue
        seen.add(key)
        fixtures.append((match_date, away))

    fixtures.sort(key=lambda f: f[0])
    if fixtures:
        with _LIVESCORE_LOCK:
            _LIVESCORE_CACHE[home_team] = fixtures
    return fixtures


def away_teams_for(home_team):
    """Upcoming away opponents for a home team, in date order.
    A match stays listed on its own day and is dropped from the next day onward."""
    if not home_team:
        return []
    today = datetime.date.today()
    excluded = {away for h, away in PLAYED_FIXTURES if h == home_team}
    try:
        fixtures = list(fetch_livescore_fixtures(home_team))
    except Exception as e:
        print(f"[away list] LiveScore failed for {home_team}: {e}")
        fixtures = []
    fixtures += [(d, a) for d, a, _ in HOME_FIXTURES.get(home_team, [])]
    fixtures.sort(key=lambda f: (f[0] is None, f[0] or datetime.date.max))
    names = []
    for match_date, away in fixtures:
        if match_date and match_date < today:
            continue
        if away in excluded or away in names:
            continue
        names.append(away)
    return names


# ---------------------------------------------------------------------------
# Category maps -- ONE PER HOME TEAM (each stadium has different stand IDs)
# Format per row: (label, [category_ids] OR None, formula OR None)
#   - [category_ids]: prices pooled across these IDs
#   - formula: (base_label, multiplier) -> e.g. ("A", 1.3) = 1.3x price of A
# ---------------------------------------------------------------------------

TEAM_CATEGORY_MAPS = {
    "Arsenal": [
        ("D",    [4],  None),
        ("D+",   [3],  None),
        ("C",    [6],  None),
        ("B",    [3],  None),
        ("A",    [5],  None),
        ("A+",   None, ("A", 1.3)),
        ("VIP",  [10], None),
        ("VIP+", [9],  None),
    ],
    "Chelsea": [
        ("D",    [28, 25, 22], None),
        ("D+",   [29, 26, 23], None),
        ("C",    [34, 31, 37], None),
        ("B",    None, ("C", 1.3)),
        ("A",    [35, 32], None),
        ("A+",   None, ("A", 1.3)),
        ("VIP",  [43], None),
    ],
    "Manchester United": [
        ("D",    [74, 72, 77], None),
        ("D+",   [75, 71, 78], None),
        ("C",    [85, 92], None),
        ("B",    [84, 91], None),
        ("A",    [83, 90, 93], None),
        ("A+",   None, ("A", 1.3)),
        ("VIP",  [98, 96], None),
    ],
    "Manchester City": [
        ("D",    [143, 115, 116, 139, 140], None),
        ("D+",   [142, 114, 138], None),
        ("C",    [136, 132, 120], None),
        ("B",    None, ("C", 1.3)),
        ("A",    [134, 130, 118], None),
        ("A+",   None, ("A", 1.3)),
        ("VIP",  [128], None),
        ("VIP+", [127], None),
        ("E",    [121, 122, 123, 124], None),
    ],
    "Liverpool": [
        ("D",    [48, 49], None),
        ("D+",   [51], None),
        ("C",    [63, 56, 60], None),
        ("B",    None, ("C", 1.3)),
        ("A",    [57, 59, 62], None),
        ("A+",   None, ("A", 1.3)),
        ("VIP+", [2676, 625, 2674, 2672, 952, 66, 67, 65], None),
        ("E",    [64], None),
    ],
    "Tottenham Hotspur": [
        ("D",    [146, 145, 148], None),
        ("D+",   [147], None),
        ("C",    [150], None),
        ("B",    None, ("C", 1.3)),
        ("A",    [151], None),
        ("A+",   None, ("A", 1.3)),
        ("VIP+", [154, 155], None),
    ],
    "Real Madrid": [
        ("D",    [12715], None),
        ("D+",   [13576, 12713], None),
        ("C",    [12711], None),
        ("B",    [12716], None),
        ("A",    [12710], None),
        ("A+",   [12712, 13575], None),
    ],
}

# Real stand/category names per team, keyed by category ID.
TEAM_STAND_NAMES = {
    "Arsenal": {
        4: "Shortside Upper Tier",
        3: "Shortside Lower Tier",
        6: "Longside Upper Tier",
        5: "Longside Lower Tier",
        10: "Club Level Shortside",
        9: "Club Level Longside",
    },
    "Chelsea": {
        34: "Westview",
        35: "West Stand Lower",
        28: "Shortside Upper",
        29: "Shortside Lower",
        25: "Shed End Upper",
        26: "Shed End Lower",
        22: "Matthew Harding Upper",
        23: "Matthew Harding Lower",
        31: "Longside Upper",
        32: "Longside Lower",
        37: "East Stand Upper",
        43: "Hospitality East Stand Middle Tier",
    },
    "Manchester United": {
        77: "West Stand Upper",
        78: "West Stand Lower",
        96: "Sir Bobby Charlton Stand Executive",
        93: "Sir Bobby Charlton Stand",
        92: "Sir Alex Ferguson Stand 3rd Tier",
        91: "Sir Alex Ferguson Stand 2nd Tier",
        90: "Sir Alex Ferguson Stand 1st Tier",
        72: "Shortside 2nd Tier",
        71: "Shortside 1st Tier",
        85: "Longside 3rd Tier",
        84: "Longside 2nd Tier",
        83: "Longside 1st Tier",
        98: "Manchester Executive Suite",
        74: "East Stand Upper",
        75: "East Stand Lower",
    },
    "Manchester City": {
        121: "Away Section",
        122: "Away Section Lower Tier",
        123: "Away Section Middle Tier",
        124: "Away Section Upper Tier",
        134: "Colin Bell Stand Lower Tier",
        135: "Colin Bell Stand Middle Tier",
        136: "Colin Bell Stand Upper Tier",
        130: "East Stand Lower Tier",
        131: "East Stand Middle Tier",
        132: "East Stand Upper Tier",
        142: "Family Stand Lower Tier",
        143: "Family Stand Middle Tier",
        13573: "Hospitality Boxes",
        118: "Longside Lower Tier",
        119: "Longside Middle Tier",
        120: "Longside Upper Tier",
        13574: "Manager's Corner",
        114: "Shortside Lower Tier",
        115: "Shortside Middle Tier",
        116: "Shortside Upper Tier",
        138: "South Stand Lower Tier",
        139: "South Stand Middle Tier",
        140: "South Stand Upper Tier",
        128: "The 93:20 Lounge",
        2240: "Vermillion Off Site Hospitality",
        127: "VIP Longside",
        126: "VIP Shortside",
    },
    "Real Madrid": {
        12710: "Category 1",
        12716: "Category 1 Alta",
        12712: "Category 1 Premium",
        13575: "Category 1 Premium Lower",
        12713: "Category 2 Fondo",
        13576: "Category 2 Fondo Lower",
        12711: "Category 2 Lateral",
        12715: "Category 3",
    },
    "Liverpool": {
        49: "Anfield Road Lower",
        69: "Anfield Road Middle Tier Hospitality",
        48: "Anfield Road Upper",
        64: "Away Section",
        2676: "Beat Lounge Hospitality",
        625: "Beautiful Game Hospitality",
        11436: "Brodies Lounge",
        2674: "Chemistry Lounge Hospitality",
        63: "Kenny Dalglish Upper Tier",
        62: "Kenny Dalglish Stand Lower Tier",
        65: "Longside Hospitality",
        57: "Longside Lower",
        56: "Longside Upper",
        67: "Main Stand Executive",
        59: "Main Stand Lower Tier",
        60: "Main Stand Upper Tier",
        66: "Premier Club Executive",
        2672: "The Dugout Hospitality",
        51: "The Kop",
        952: "Village Offsite Hospitality",
    },
    "Tottenham Hotspur": {
        151: "Longside Lower Tier",
        150: "Longside Upper Tier",
        147: "North Stand Lower Tier",
        146: "North Stand Middle Tier",
        145: "North Stand Upper Tier",
        155: "Premium Seats Lower Tier",
        154: "Premium Seats Middle Tier",
        153: "Premium Seats Upper Tier",
        148: "South Stand",
    },
}

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


# ---------------------------------------------------------------------------
# Fetching and price logic
# ---------------------------------------------------------------------------

def build_url(base_url, qty, seated_together, category):
    params = {}
    if qty:
        params["qty"] = qty
    if seated_together:
        params["seatedTogether"] = "true"
    if category:
        params["category"] = category
    if not params:
        return base_url
    separator = "&" if "?" in base_url else "?"
    return base_url + separator + urlencode(params)


def parse_listings(html):
    soup = BeautifulSoup(html, "html.parser")
    listings = []
    for price_el in soup.select('[data-testid="ticket-card-price"]'):
        card = price_el.find_parent(attrs={"data-testid": "ticket"}) or price_el.parent
        allocation_el = card.select_one('[data-ab-test="allocation"]')
        allocation = allocation_el.get_text(strip=True) if allocation_el else ""
        restriction = "; ".join(r.get_text(strip=True) for r in card.select('[data-ab-test="restriction"]'))

        price_span = price_el.select_one("span.ltg-text-price") or price_el.select_one("span")
        price_raw = price_span.get_text(strip=True) if price_span else price_el.get_text(strip=True)
        price = re.sub(r"[^\d.]", "", price_raw.replace(",", ""))

        listings.append({
            "price": price,
            "is_junior": "junior" in restriction.lower() or "junior" in allocation.lower(),
        })
    return listings


def get_listing_prices(base_url, qty, seated_together, cat_id):
    """The 3 cheapest non-junior prices for one category ID, as [(price, currency)].
    Keeping only 3 is enough for both 'lowest' and 'average (lowest 3)'."""
    full_url = build_url(base_url, qty, seated_together, cat_id)
    try:
        resp = http.get(full_url, timeout=15)
        resp.raise_for_status()
    except requests.RequestException:
        return []

    prices = []
    for l in parse_listings(resp.text):
        if l["is_junior"]:
            continue
        try:
            prices.append((float(l["price"]), "GBP"))
        except (ValueError, TypeError):
            continue
    prices.sort(key=lambda p: p[0])
    return prices[:3]


def fetch_raw_prices(fixture_url, qty, seated_together, category_map):
    """Fetch every unique category ID in the map in parallel.
    Returns {category_id: [(price, currency), ...]} (up to 3 each)."""
    ids = set()
    for label, cat_ids, formula in category_map:
        if cat_ids:
            ids.update(cat_ids)

    raw = {}
    if not ids:
        return raw

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(10, len(ids))) as executor:
        future_to_id = {
            executor.submit(get_listing_prices, fixture_url, qty, seated_together, cid): cid
            for cid in ids
        }
        for future in concurrent.futures.as_completed(future_to_id):
            cid = future_to_id[future]
            try:
                raw[cid] = future.result()
            except Exception:
                raw[cid] = []
    return raw


# In-memory cache (not the browser cookie, which is too small for this data).
_RAW_CACHE = {}
_META_CACHE = {}
_CACHE_LOCK = threading.Lock()
RAW_CACHE_SECONDS = 900


def get_raw_prices(home_team, fixture_url, qty, seated_together, category_map):
    key = f"{home_team}|{fixture_url}|{qty}|{seated_together}"
    now = time.time()
    with _CACHE_LOCK:
        hit = _RAW_CACHE.get(key)
    if hit and now - hit[0] < RAW_CACHE_SECONDS and any(hit[1].values()):
        return hit[1]

    raw = fetch_raw_prices(fixture_url, qty, seated_together, category_map)
    # Never cache an all-empty result: it would keep showing N/A.
    if any(raw.values()):
        with _CACHE_LOCK:
            _RAW_CACHE[key] = (now, raw)
    return raw


def aggregate(entries, mode):
    """Turn a stand's listing prices into one base price.
    lowest  -> the single cheapest price.
    average -> mean of the 3 cheapest prices."""
    if not entries:
        return None, None
    ordered = sorted(entries, key=lambda p: p[0])
    currency = ordered[0][1]
    if mode == "lowest":
        return ordered[0][0], currency
    lowest3 = ordered[:3]
    return round(sum(p for p, _ in lowest3) / len(lowest3), 2), currency


def pooled(raw, cat_ids):
    entries = []
    for cid in cat_ids:
        entries.extend(raw.get(cid, []))
    return entries


def derive_price_list(raw, category_map, mode):
    """Resolve every label to a base price -- no network calls."""
    label_prices = {}
    for label, cat_ids, formula in category_map:
        if cat_ids is not None:
            label_prices[label] = aggregate(pooled(raw, cat_ids), mode)

    final = []
    for label, cat_ids, formula in category_map:
        if cat_ids is not None:
            amount, currency = label_prices.get(label, (None, None))
        else:
            base_label, multiplier = formula
            base_amount, base_currency = label_prices.get(base_label, (None, None))
            if base_amount is not None:
                amount = round(base_amount * multiplier, 2)
                currency = base_currency
            else:
                amount, currency = None, None
        final.append((label, amount, currency))
    return final


def floor_round_5(amount):
    """Round DOWN to the nearest multiple of 5."""
    if amount is None:
        return None
    return (int(amount) // 5) * 5


def final_price(amount, margin):
    """Base price +30%, rounded down to £5, then the margin is added."""
    if amount is None:
        return None
    return floor_round_5(amount * 1.3) + margin


def derive_stand_price_list(raw, home_team, mode):
    """Every real stand name and its base price -- no network calls."""
    names = TEAM_STAND_NAMES.get(home_team, {})
    results = []
    for cat_id, entries in raw.items():
        amount, currency = aggregate(entries, mode)
        results.append({
            "id": cat_id,
            "name": names.get(cat_id, f"Category {cat_id}"),
            "price": amount if amount is not None else "N/A",
            "currency": currency or "",
        })
    results.sort(key=lambda r: (r["price"] == "N/A", r["price"] if r["price"] != "N/A" else 0))
    return results


def parse_fixture_meta(html):
    """Extract match date and stadium name from the match summary."""
    soup = BeautifulSoup(html, "html.parser")
    date_el = soup.select_one('[data-testid="match-summary-date"]')
    venue_el = soup.select_one('[data-testid="match-summary-venue"]')
    date_text = date_el.get_text(" ", strip=True) if date_el else ""
    stadium = ""
    if venue_el:
        link = venue_el.find("a")
        if link:
            stadium = link.get_text(strip=True)
    return date_text, stadium


def format_date_ddmmyyyy(date_text):
    """'Sat · Dec 05, 2026 · 12:30 PM' -> '05/12/2026'."""
    if not date_text:
        return ""
    try:
        parts = [p.strip() for p in date_text.split("·")]
        dt = datetime.datetime.strptime(parts[1], "%b %d, %Y")
        return dt.strftime("%d/%m/%Y")
    except (IndexError, ValueError):
        return date_text


def get_meta(fixture_url):
    if fixture_url in _META_CACHE:
        return _META_CACHE[fixture_url]
    resp = http.get(fixture_url, timeout=15)
    resp.raise_for_status()
    raw_date, stadium = parse_fixture_meta(resp.text)
    value = (stadium, format_date_ddmmyyyy(raw_date))
    if stadium:
        _META_CACHE[fixture_url] = value
    return value


# ---------------------------------------------------------------------------
# Settings and query state (stored in the browser session)
# ---------------------------------------------------------------------------

def get_seat_mode():
    mode = session.get("seat_mode", DEFAULT_SEAT_MODE)
    return mode if mode in SEAT_MODES else DEFAULT_SEAT_MODE


def get_price_mode():
    mode = session.get("price_mode", DEFAULT_PRICE_MODE)
    return mode if mode in PRICE_MODES else DEFAULT_PRICE_MODE


def get_margin():
    try:
        m = int(session.get("margin", DEFAULT_MARGIN))
    except (TypeError, ValueError):
        m = DEFAULT_MARGIN
    return max(MARGIN_MIN, min(MARGIN_MAX, m))


def resolve_fixture(home_team, away_team, custom_url):
    if custom_url:
        return custom_url, None
    if home_team and away_team:
        suffix = URL_SUFFIX["champions_league" if is_cl_fixture(home_team, away_team) else "premier_league"]
        fixture_url = find_fixture_url(home_team, away_team, suffix)
        if not fixture_url:
            return None, (
                f"Could not find a matching fixture page for {home_team} vs {away_team} "
                f"(tried both '-v-' and '-vs-' URL formats)."
            )
        return fixture_url, None
    return None, None


def get_or_resolve_fixture(home_team, away_team, custom_url):
    key = f"{home_team}|{away_team}|{custom_url}"
    if session.get("fixture_resolve_key") == key and "fixture_resolve_url" in session:
        return session["fixture_resolve_url"], session.get("fixture_resolve_error")

    fixture_url, fixture_error = resolve_fixture(home_team, away_team, custom_url)
    session["fixture_resolve_key"] = key
    session["fixture_resolve_url"] = fixture_url
    session["fixture_resolve_error"] = fixture_error
    return fixture_url, fixture_error


def get_query_state(form=None):
    """POST: take the form and remember it. GET: reuse the last saved search."""
    if form is not None:
        q = {
            "home_team": form.get("home_team", "").strip(),
            "away_team": form.get("away_team", "").strip(),
            "custom_url": form.get("custom_url", "").strip(),
        }
        session["last_query"] = dict(q)
        attempted = True
    else:
        q = dict(session.get("last_query") or {"home_team": "", "away_team": "", "custom_url": ""})
        attempted = bool(q["home_team"] or q["custom_url"])

    fixture_url, fixture_error = None, None
    if attempted:
        fixture_url, fixture_error = get_or_resolve_fixture(q["home_team"], q["away_team"], q["custom_url"])
    return q, attempted, fixture_url, fixture_error


def check_error(q, fixture_url, fixture_error):
    if fixture_error:
        return fixture_error
    if not fixture_url:
        return "Please select both a home team and an away team, or provide a custom URL."
    if not q["home_team"]:
        return "Please select a home team."
    if q["home_team"] not in TEAM_CATEGORY_MAPS:
        return f"No category map has been configured yet for {q['home_team']}. Send me their Location dropdown IDs and I'll add it."
    return None


def render_page(tab, q, fixture_url=None, error=None, **extra):
    active = next(t for t in TABS if t[0] == tab)
    return render_template_string(
        PAGE_TEMPLATE,
        tab=tab,
        tabs=TABS,
        heading=active[4],
        button_label=active[3],
        seat_modes=SEAT_MODES,
        seat_mode=get_seat_mode(),
        price_modes=PRICE_MODES,
        price_mode=get_price_mode(),
        margin=get_margin(),
        margin_min=MARGIN_MIN,
        margin_max=MARGIN_MAX,
        margin_step=MARGIN_STEP,
        home_teams=HOME_TEAMS,
        teams=away_teams_for(q["home_team"]),
        home_team=q["home_team"],
        away_team=q["away_team"],
        custom_url=q["custom_url"],
        fixture_url=fixture_url,
        error=error,
        **extra,
    )


# ---------------------------------------------------------------------------
# One template for every page
# ---------------------------------------------------------------------------

PAGE_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#070b12">
<title>Ticket Price Lookup</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<script src="https://cdn.tailwindcss.com"></script>
<style>
  :root { color-scheme: dark; }
  * { -webkit-tap-highlight-color: transparent; }
  body {
    font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: #070b12;
    background-image: radial-gradient(1000px 500px at 50% -180px, rgba(16,185,129,.20), transparent 70%),
                      radial-gradient(700px 400px at 100% 100%, rgba(14,165,233,.10), transparent 70%);
    background-attachment: fixed;
    min-height: 100vh;
    color: #e5e7eb;
    -webkit-font-smoothing: antialiased;
  }
  .glass {
    background: rgba(17,24,39,.62);
    border: 1px solid rgba(255,255,255,.07);
    backdrop-filter: blur(14px);
    -webkit-backdrop-filter: blur(14px);
    border-radius: 24px;
    box-shadow: 0 12px 40px rgba(0,0,0,.35);
  }
  .field {
    width: 100%;
    background: rgba(2,6,23,.6);
    border: 1px solid rgba(255,255,255,.09);
    border-radius: 14px;
    padding: 12px 14px;
    color: #f1f5f9;
    outline: none;
    font-size: 16px;
    -webkit-appearance: none;
    appearance: none;
  }
  select.field {
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 16 16' fill='none'%3E%3Cpath d='M4 6l4 4 4-4' stroke='%2394A3B8' stroke-width='1.6' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E");
    background-repeat: no-repeat;
    background-position: right 14px center;
    padding-right: 40px;
  }
  .field:focus { border-color: #10b981; box-shadow: 0 0 0 3px rgba(16,185,129,.22); }
  .field:disabled { opacity: .6; }
  .lbl { font-size: 11px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: #94a3b8; }
  .btn-primary {
    background: linear-gradient(135deg, #10b981, #059669);
    box-shadow: 0 10px 30px rgba(16,185,129,.25);
    font-size: 15px;
  }
  .btn-primary:hover { filter: brightness(1.06); }
  .tap { transition: transform .12s ease, opacity .12s ease, background .15s ease; }
  .tap:active { transform: scale(.97); opacity: .92; }
  input[type=range] { accent-color: #10b981; width: 100%; height: 28px; cursor: pointer; }
  ::-webkit-scrollbar { width: 8px; height: 8px; }
  ::-webkit-scrollbar-thumb { background: #263040; border-radius: 8px; }
</style>
</head>
<body class="pb-16">

<div class="max-w-4xl mx-auto px-4 pt-6 sm:pt-10">

  <header class="flex items-center justify-between gap-4 mb-6">
    <div class="flex items-center gap-3">
      <div class="w-11 h-11 rounded-2xl bg-gradient-to-br from-emerald-400 to-emerald-700 flex items-center justify-center text-xl shadow-lg shadow-emerald-500/30">🎟️</div>
      <div>
        <h1 class="text-lg font-extrabold text-white leading-tight">Ticket Price Lookup</h1>
        <p class="text-xs text-slate-400">Live prices · GBP</p>
      </div>
    </div>
    <form method="POST" action="/reset">
      <button type="submit" class="tap text-xs font-semibold px-3.5 py-2 rounded-full bg-red-500/10 text-red-300 border border-red-500/25 hover:bg-red-500/20">↺ Reset search</button>
    </form>
  </header>

  <nav class="glass p-1.5 grid grid-cols-3 gap-1.5 mb-5">
    {% for key, href, label, btn, head in tabs %}
    <a href="{{ href }}" class="tap text-center py-2.5 rounded-xl text-sm font-semibold {{ 'bg-emerald-500 text-white shadow-lg shadow-emerald-500/25' if tab == key else 'text-slate-400 hover:text-slate-200 hover:bg-white/5' }}">{{ label }}</a>
    {% endfor %}
  </nav>

  <!-- Settings -->
  <section class="glass p-5 sm:p-6 mb-5">
    <form id="settingsForm" method="POST" action="/settings" class="grid grid-cols-1 sm:grid-cols-3 gap-5">
      <div>
        <label class="lbl block mb-2">Seats arrangement</label>
        <select name="mode" class="field" onchange="this.form.submit()">
          {% for key, cfg in seat_modes.items() %}
          <option value="{{ key }}" {% if key == seat_mode %}selected{% endif %}>{{ cfg.label }}</option>
          {% endfor %}
        </select>
      </div>
      <div>
        <label class="lbl block mb-2">Price filter</label>
        <select name="price_mode" class="field" onchange="this.form.submit()">
          {% for key, cfg in price_modes.items() %}
          <option value="{{ key }}" {% if key == price_mode %}selected{% endif %}>{{ cfg.label }}</option>
          {% endfor %}
        </select>
      </div>
      <div>
        <div class="flex items-center justify-between mb-1">
          <label class="lbl">Margin</label>
          <span id="marginVal" class="text-sm font-extrabold text-emerald-400">+£{{ margin }}</span>
        </div>
        <input type="range" name="margin" min="{{ margin_min }}" max="{{ margin_max }}" step="{{ margin_step }}" value="{{ margin }}"
          oninput="document.getElementById('marginVal').textContent = '+£' + this.value"
          onchange="this.form.submit()">
        <div class="flex justify-between text-[10px] text-slate-500">
          <span>£{{ margin_min }}</span><span>£100</span><span>£{{ margin_max }}</span>
        </div>
      </div>
    </form>
    <p class="text-[11px] text-slate-500 mt-4">Margin is added to the final prices in the message only.</p>
  </section>

  <!-- Search -->
  <section class="glass p-5 sm:p-6 mb-5">
    <div class="mb-5">
      <h2 class="text-xl font-extrabold text-white">{{ heading }}</h2>
    </div>
    <form method="POST" class="search-form space-y-4">
      <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <div>
          <label class="lbl block mb-2">Home team 🏠</label>
          <select name="home_team" required class="field" onchange="filterAway(this.value)">
            <option value="">Pick a home team</option>
            {% for team in home_teams %}
            <option value="{{ team }}" {% if team == home_team %}selected{% endif %}>{{ team }}</option>
            {% endfor %}
          </select>
        </div>
        <div>
          <label class="lbl block mb-2">Away team ✈️ <span class="normal-case font-normal text-slate-500">home fixtures only</span></label>
          <select id="away_sel" name="away_team" required class="field">
            <option value="">Pick an away team</option>
            {% for team in teams %}
            <option value="{{ team }}" {% if team == away_team %}selected{% endif %}>{{ team }}</option>
            {% endfor %}
          </select>
        </div>
      </div>
      <div>
        <label class="lbl block mb-2">Custom URL <span class="normal-case font-normal text-slate-500">optional</span></label>
        <input type="text" name="custom_url" value="{{ custom_url or '' }}" placeholder="Paste a fixture link instead" class="field">
      </div>
      <button type="submit" class="tap btn-primary w-full text-white font-bold py-3.5 rounded-2xl">{{ button_label }}</button>
    </form>
  </section>

  {% if error %}
  <div class="glass border-red-500/30 bg-red-500/10 text-red-300 text-sm px-5 py-4 mb-5">⚠️ {{ error }}</div>
  {% endif %}

  {% if fixture_url %}
  <p class="text-[11px] text-slate-500 mb-4 break-all">🔗 {{ fixture_url }}</p>
  {% endif %}

  <!-- Prices tab -->
  {% if tab == 'prices' and results %}
  <section class="glass overflow-hidden">
    <div class="px-5 py-4 border-b border-white/5 flex items-center justify-between">
      <h3 class="font-bold text-white">Stands & sections</h3>
      <span class="text-xs text-slate-400">{{ results|length }} categories</span>
    </div>
    <ul class="divide-y divide-white/5">
      {% for r in results %}
      <li class="flex items-center justify-between px-5 py-4 {{ 'bg-emerald-500/10' if loop.first and r.price != 'N/A' else '' }}">
        <span class="font-medium text-slate-200">{{ r.name }}</span>
        {% if r.price == 'N/A' %}
          <span class="text-xs text-slate-500">N/A</span>
        {% else %}
          <span class="font-extrabold {{ 'text-emerald-400' if loop.first else 'text-white' }}">£{{ '%.2f'|format(r.price) }}</span>
        {% endif %}
      </li>
      {% endfor %}
    </ul>
  </section>
  {% endif %}

  <!-- Base tab -->
  {% if tab == 'base' and results %}
  <div class="grid grid-cols-2 sm:grid-cols-4 gap-3">
    {% for r in results %}
    <div class="glass p-4 text-center">
      <div class="text-[11px] font-bold tracking-wider uppercase text-slate-400">{{ r.label }}</div>
      <div class="text-xl font-extrabold text-white mt-1">
        {% if r.price == 'N/A' %}<span class="text-sm text-slate-500">N/A</span>{% else %}£{{ '%.2f'|format(r.price) }}{% endif %}
      </div>
    </div>
    {% endfor %}
  </div>
  {% endif %}

  <!-- Message tab -->
  {% if tab == 'message' and message_text %}
  <section class="glass p-4 sm:p-5">
    <div class="max-w-sm mx-auto rounded-3xl overflow-hidden border border-white/5 shadow-2xl shadow-black/40">
      <div class="bg-[#17212b] px-4 py-3.5 flex items-center gap-3">
        <div class="w-10 h-10 rounded-full bg-gradient-to-br from-emerald-300 to-emerald-600 flex items-center justify-center text-emerald-950 font-extrabold text-sm">{{ home_initial }}{{ away_initial }}</div>
        <div>
          <div class="text-sm font-semibold text-white">{{ home_team }} vs {{ away_team }}</div>
          <div class="text-xs text-slate-400">online</div>
        </div>
      </div>
      <div class="px-4 py-6" style="background:#0b141a">
        <div class="ml-auto max-w-[92%] rounded-2xl rounded-tr-sm bg-[#005c4b] px-3.5 py-2.5 shadow">
          <p class="text-sm leading-relaxed text-slate-50 whitespace-pre-line">{{ message_text }}</p>
          <div class="flex justify-end items-center gap-1 mt-1">
            <span class="text-[10px] text-slate-300/70">{{ current_time }}</span>
            <span class="text-[#53bdeb] text-xs">✓✓</span>
          </div>
        </div>
      </div>
    </div>
    <div class="max-w-sm mx-auto mt-4">
      <button id="copyBtn" type="button" onclick="copyMessage()" class="tap btn-primary w-full text-white font-bold py-3.5 rounded-2xl">Copy message</button>
      <textarea id="rawMsg" class="hidden">{{ message_text }}</textarea>
    </div>
  </section>
  {% endif %}

</div>

<!-- Loading overlay -->
<div id="loadingOverlay" class="fixed inset-0 z-50 hidden items-center justify-center bg-[#070b12]/80 backdrop-blur-sm">
  <div class="flex flex-col items-center gap-4 px-6 text-center">
    <div class="w-14 h-14 border-4 border-emerald-500/25 border-t-emerald-500 rounded-full animate-spin"></div>
    <p class="text-gray-200 text-sm font-semibold">Fetching live prices…</p>
    <p class="text-gray-500 text-xs">This usually takes just a second</p>
  </div>
</div>

<script>
  document.addEventListener('submit', function (e) {
    var form = e.target;
    if (!form.classList || !form.classList.contains('search-form')) return;
    var overlay = document.getElementById('loadingOverlay');
    overlay.classList.remove('hidden');
    overlay.classList.add('flex');
    var btn = form.querySelector('button[type=submit]');
    if (btn) { btn.disabled = true; btn.classList.add('opacity-60'); }
  });

  async function filterAway(home) {
    const sel = document.getElementById('away_sel');
    sel.innerHTML = '<option value="">Pick an away team</option>';
    if (!home) return;
    sel.disabled = true;
    try {
      const r = await fetch('/away-options?home=' + encodeURIComponent(home));
      if (!r.ok) throw new Error('server error ' + r.status);
      const teams = await r.json();
      if (!teams.length) {
        const o = document.createElement('option');
        o.value = ''; o.textContent = 'No upcoming home fixtures found';
        o.disabled = true; sel.appendChild(o);
      }
      teams.forEach(t => {
        const o = document.createElement('option');
        o.value = t; o.textContent = t;
        sel.appendChild(o);
      });
    } catch (err) {
      const o = document.createElement('option');
      o.value = ''; o.textContent = '⚠ ' + err.message;
      sel.appendChild(o);
    } finally {
      sel.disabled = false;
    }
  }

  function copyMessage() {
    const text = document.getElementById('rawMsg').value;
    const btn = document.getElementById('copyBtn');
    navigator.clipboard.writeText(text).then(() => {
      const original = btn.textContent;
      btn.textContent = '✓ Copied!';
      setTimeout(() => { btn.textContent = original; }, 1500);
    });
  }
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/", methods=["GET"])
def home():
    return redirect("/pricelist")


@app.route("/away-options", methods=["GET"])
def away_options():
    """JSON list of away teams for a home team (home fixtures only)."""
    home = request.args.get("home", "").strip()
    try:
        return jsonify(away_teams_for(home))
    except Exception as e:
        print(f"[away-options] error for {home}: {e}")
        return jsonify([]), 200


@app.route("/settings", methods=["POST"])
def settings():
    """Save seat arrangement, price filter and margin. Never touches the network."""
    mode = request.form.get("mode", "").strip()
    if mode in SEAT_MODES:
        session["seat_mode"] = mode

    price_mode = request.form.get("price_mode", "").strip()
    if price_mode in PRICE_MODES:
        session["price_mode"] = price_mode

    try:
        m = int(request.form.get("margin", DEFAULT_MARGIN))
    except (TypeError, ValueError):
        m = DEFAULT_MARGIN
    m = round(m / MARGIN_STEP) * MARGIN_STEP
    session["margin"] = int(max(MARGIN_MIN, min(MARGIN_MAX, m)))

    return redirect(request.referrer or "/pricelist")


@app.route("/reset", methods=["POST"])
def reset():
    """Clear the saved search and cached data. Keeps the chosen settings."""
    keep = {k: session[k] for k in ("seat_mode", "price_mode", "margin") if k in session}
    session.clear()
    session.update(keep)
    with _CACHE_LOCK:
        _RAW_CACHE.clear()
        _META_CACHE.clear()
    return redirect(request.referrer or "/pricelist")


@app.route("/pricelist", methods=["GET", "POST"])
def pricelist():
    q, attempted, fixture_url, fixture_error = get_query_state(
        request.form if request.method == "POST" else None
    )
    results, error = None, None
    if attempted:
        error = check_error(q, fixture_url, fixture_error)
        if not error:
            try:
                cfg = SEAT_MODES[get_seat_mode()]
                raw = get_raw_prices(q["home_team"], fixture_url, cfg["qty"], cfg["seated"],
                                     TEAM_CATEGORY_MAPS[q["home_team"]])
                results = derive_stand_price_list(raw, q["home_team"], get_price_mode())
            except requests.RequestException as e:
                error = f"Could not fetch the page: {e}"

    return render_page("prices", q, fixture_url, error, results=results)


@app.route("/baseprice", methods=["GET", "POST"])
def baseprice():
    q, attempted, fixture_url, fixture_error = get_query_state(
        request.form if request.method == "POST" else None
    )
    results, error = None, None
    if attempted:
        error = check_error(q, fixture_url, fixture_error)
        if not error:
            try:
                cfg = SEAT_MODES[get_seat_mode()]
                category_map = TEAM_CATEGORY_MAPS[q["home_team"]]
                raw = get_raw_prices(q["home_team"], fixture_url, cfg["qty"], cfg["seated"], category_map)
                results = [
                    {"label": label, "price": amount if amount is not None else "N/A"}
                    for label, amount, _ in derive_price_list(raw, category_map, get_price_mode())
                ]
            except requests.RequestException as e:
                error = f"Could not fetch the page: {e}"

    return render_page("base", q, fixture_url, error, results=results)


def build_message(home_team, away_team, fixture_url):
    """WhatsApp-style customer message for the chosen seat arrangement."""
    mode = get_seat_mode()
    price_mode = get_price_mode()
    margin = get_margin()
    category_map = TEAM_CATEGORY_MAPS[home_team]
    main_cfg = SEAT_MODES[mode]

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        meta_future = executor.submit(get_meta, fixture_url)
        main_future = executor.submit(get_raw_prices, home_team, fixture_url,
                                      main_cfg["qty"], main_cfg["seated"], category_map)
        singles_future = (
            executor.submit(get_raw_prices, home_team, fixture_url, None, False, category_map)
            if mode == "singles_pairs" else None
        )
        stadium, match_date = meta_future.result()
        main_raw = main_future.result()
        singles_raw = singles_future.result() if singles_future else None

    if mode == "singles_pairs":
        blocks = [
            (SEAT_MODES["pairs"]["header"], derive_price_list(main_raw, category_map, price_mode)),
            (SEAT_MODES["singles"]["header"], derive_price_list(singles_raw, category_map, price_mode)),
        ]
    else:
        blocks = [(main_cfg["header"], derive_price_list(main_raw, category_map, price_mode))]

    lines = [f"{home_team} vs {away_team}", ""]
    if stadium:
        lines.append(f"🏟️ {stadium}")
    if match_date:
        lines.append(f"🗓️ {match_date}")
    lines.append("")

    for i, (hdr, items) in enumerate(blocks):
        if i:
            lines.append("")
        lines.append(hdr)
        lines.append("")
        for label, amount, _ in items:
            price = final_price(amount, margin)
            lines.append(f"{label} {BASE_SYMBOL}{price}" if price is not None else f"{label} N/A")

    lines.append("")
    lines.append("⚠️ جميع الاسعار قابلة للتغير ب اي وقت")
    lines.append("❌ التذاكر غير قابلة للاسترجاع")
    lines.append("✉️ التذاكر توصل في يوم المباراة او قبلها")
    lines.append("")
    lines.append("متوفر تابي للارقام الاماراتية والسعودية 🇸🇦🇦🇪")
    lines.append("")
    lines.append("Whatsapp: +971 50 363 8936")
    return "\n".join(lines)


@app.route("/message", methods=["GET", "POST"])
def message():
    q, attempted, fixture_url, fixture_error = get_query_state(
        request.form if request.method == "POST" else None
    )
    message_text, error = None, None
    current_time = datetime.datetime.now().strftime("%H:%M")

    if attempted:
        error = check_error(q, fixture_url, fixture_error)
        if not error and not (q["home_team"] and q["away_team"]):
            error = "When using a custom URL, please also select the home and away teams (used for the message header)."
        if not error:
            try:
                message_text = build_message(q["home_team"], q["away_team"], fixture_url)
            except requests.RequestException as e:
                error = f"Could not fetch the page: {e}"

    home_initial = q["home_team"][:1].upper() if q["home_team"] else ""
    away_initial = q["away_team"][:1].upper() if q["away_team"] else ""

    return render_page(
        "message", q, fixture_url, error,
        message_text=message_text,
        home_initial=home_initial,
        away_initial=away_initial,
        current_time=current_time,
    )


if __name__ == "__main__":
    # host="0.0.0.0" makes this reachable from other devices on your WiFi.
    app.run(host="0.0.0.0", port=5000, debug=True)
"""
Internal Ticket Price Lookup Tool
----------------------------------
Pick a home team; the away dropdown lists only the clubs that team plays
AT HOME (Premier League from LiveScore + Champions League from the fixture list).
Get a price list, base prices, or a WhatsApp-style customer message.

HOW TO RUN:
1. pip install flask requests beautifulsoup4
2. python app.py
3. Open your browser to http://127.0.0.1:5000
"""

from flask import Flask, request, render_template_string, session, redirect, jsonify
import requests
from bs4 import BeautifulSoup
from urllib.parse import urlencode
import re
import unicodedata
import datetime
import secrets
import concurrent.futures
import json
import threading
import time

app = Flask(__name__)
# New random key on every start, so the saved search clears on restart.
app.secret_key = secrets.token_hex(32)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# One shared HTTP session. The currency cookie makes the site return prices in GBP.
http = requests.Session()
http.headers.update(HEADERS)
http.cookies.set("lft-selected-currency", "gbp", domain="www.livefootballtickets.com", path="/")

BASE_SYMBOL = "£"

# Home Team dropdown: clubs we have a category map for.
HOME_TEAMS = [
    "Arsenal",
    "Chelsea",
    "Liverpool",
    "Tottenham Hotspur",
    "Manchester United",
    "Manchester City",
]

# Fixtures that have already been played. Each entry is (home, away).
PLAYED_FIXTURES = {
    ("Arsenal", "Coventry City"),
}

# Seats Arrangements. Singles: no qty and no seatedTogether.
# Pairs and Trios: seatedTogether=true with qty 2 / 3.
SEAT_MODES = {
    "singles": {"label": "Singles", "qty": None, "seated": False,
                "header": "الاسعار للشخص الواحد فرديات  (كل شخص لحاله)"},
    "pairs": {"label": "Pairs", "qty": "2", "seated": True,
              "header": "الاسعار للشخص و اقصاها اثنين متجاورة"},
    "singles_pairs": {"label": "Singles & Pairs", "qty": "2", "seated": True,
                      "header": None},
    "trios": {"label": "Trios", "qty": "3", "seated": True,
              "header": "الاسعار للشخص الواحد و اقصاها ثلاث متجاورة"},
}
DEFAULT_SEAT_MODE = "pairs"

# Price filter: "average" = mean of the 3 lowest prices per stand (default),
# "lowest" = the single lowest price per stand.
PRICE_MODES = {
    "average": {"label": "Average (lowest 3)"},
    "lowest": {"label": "Lowest"},
}
DEFAULT_PRICE_MODE = "average"

# Margin: added to the final message price (after +30% and round down to £5).
MARGIN_MIN, MARGIN_MAX, MARGIN_STEP = 0, 200, 10
DEFAULT_MARGIN = 0

BASE_DOMAIN = "https://www.livefootballtickets.com/us/fixtures/"
URL_SUFFIX = {
    "premier_league": "english-premier-league",
    "champions_league": "champions-league",
}

# Some team names don't slugify cleanly.
SLUG_OVERRIDES = {
    "Brighton and Hove Albion": "brighton-hove-albion",
    "Inter Milan": "inter-milan",
}

TABS = [
    ("prices", "/pricelist", "📋 Prices", "Show prices →", "Every stand, one glance"),
    ("base", "/baseprice", "💰 Base", "Get base prices →", "Your cost prices"),
    ("message", "/message", "💬 Message", "Generate message →", "Ready to send"),
]


def strip_accents(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def slugify(team_name):
    slug = strip_accents(team_name).lower().strip()
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    slug = re.sub(r"\s+", "-", slug)
    return slug


def team_slug(team_name):
    return SLUG_OVERRIDES.get(team_name, slugify(team_name))


def build_fixture_url_with_connector(home_team, away_team, connector, url_suffix):
    return f"{BASE_DOMAIN}{team_slug(home_team)}-{connector}-{team_slug(away_team)}-tickets-{url_suffix}.html"


def find_fixture_url(home_team, away_team, url_suffix):
    """Check both '-v-' and '-vs-' fixture URLs in parallel; prefer '-v-'."""
    candidates = {
        connector: build_fixture_url_with_connector(home_team, away_team, connector, url_suffix)
        for connector in ("v", "vs")
    }

    def check(connector):
        url = candidates[connector]
        try:
            resp = http.get(url, timeout=10)
            return url if resp.status_code == 200 else None
        except requests.RequestException:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        results = {c: executor.submit(check, c) for c in ("v", "vs")}
        v_result = results["v"].result()
        if v_result:
            return v_result
        return results["vs"].result()


# ---------------------------------------------------------------------------
# Away teams per home team: LiveScore (Premier League) + Champions League list
# ---------------------------------------------------------------------------

LIVESCORE_TEAM_URLS = {
    "Arsenal": "https://www.livescore.com/en/football/team/arsenal/2773/fixtures/",
    "Manchester City": "https://www.livescore.com/en/football/team/man-city/12633/fixtures/",
    "Manchester United": "https://www.livescore.com/en/football/team/manchester-united/2810/fixtures/",
    "Liverpool": "https://www.livescore.com/en/football/team/liverpool/3340/fixtures/",
    "Chelsea": "https://www.livescore.com/en/football/team/chelsea/2881/fixtures/",
    "Tottenham Hotspur": "https://www.livescore.com/en/football/team/tottenham-hotspur/3339/fixtures/",
}

# LiveScore spells some clubs differently from our team list.
LIVESCORE_NAME_ALIASES = {
    "Man City": "Manchester City",
    "Man Utd": "Manchester United",
    "Man United": "Manchester United",
    "Spurs": "Tottenham Hotspur",
    "Tottenham": "Tottenham Hotspur",
    "Brighton & Hove Albion": "Brighton and Hove Albion",
    "Brighton": "Brighton and Hove Albion",
    "Newcastle": "Newcastle United",
    "Nottingham": "Nottingham Forest",
    "Nott'm Forest": "Nottingham Forest",
    "Leeds": "Leeds United",
    "Ipswich": "Ipswich Town",
    "Atletico Madrid": "Atlético de Madrid",
    "Atlético Madrid": "Atlético de Madrid",
    "Inter": "Inter Milan",
    "Bayern München": "Bayern Munich",
    "Paris SG": "Paris Saint-Germain",
    "PSG": "Paris Saint-Germain",
}

_LIVESCORE_CACHE = {}
_LIVESCORE_LOCK = threading.Lock()

# ALL HOME fixtures per club: (date, away_team, competition). comp is "PL" or "CL".
# Past dates are dropped automatically in away_teams_for().
HOME_FIXTURES = {
    "Arsenal": [
        (datetime.date(2026, 8, 21), "Coventry City", "PL"),
        (datetime.date(2026, 9, 5), "Chelsea", "PL"),
        (datetime.date(2026, 10, 10), "Leeds United", "PL"),
        (datetime.date(2026, 10, 13), "Lille", "CL"),
        (datetime.date(2026, 10, 24), "Everton", "PL"),
        (datetime.date(2026, 11, 7), "Hull City", "PL"),
        (datetime.date(2026, 11, 24), "Borussia Dortmund", "CL"),
        (datetime.date(2026, 11, 28), "Manchester City", "PL"),
        (datetime.date(2026, 12, 9), "Real Madrid", "CL"),
        (datetime.date(2026, 12, 12), "Bournemouth", "PL"),
        (datetime.date(2026, 12, 19), "Manchester United", "PL"),
        (datetime.date(2027, 1, 2), "Ipswich Town", "PL"),
        (datetime.date(2027, 1, 6), "Brentford", "PL"),
        (datetime.date(2027, 1, 23), "Newcastle United", "PL"),
        (datetime.date(2027, 1, 27), "Sabah KF", "CL"),
        (datetime.date(2027, 2, 6), "Liverpool", "PL"),
        (datetime.date(2027, 2, 20), "Fulham", "PL"),
        (datetime.date(2027, 3, 3), "Crystal Palace", "PL"),
        (datetime.date(2027, 3, 20), "Sunderland", "PL"),
        (datetime.date(2027, 4, 17), "Aston Villa", "PL"),
        (datetime.date(2027, 5, 1), "Tottenham Hotspur", "PL"),
        (datetime.date(2027, 5, 15), "Nottingham Forest", "PL"),
        (datetime.date(2027, 5, 30), "Brighton and Hove Albion", "PL"),
    ],
    "Chelsea": [
        (datetime.date(2026, 8, 29), "Brighton and Hove Albion", "PL"),
        (datetime.date(2026, 9, 12), "Hull City", "PL"),
        (datetime.date(2026, 10, 10), "Bournemouth", "PL"),
        (datetime.date(2026, 10, 24), "Tottenham Hotspur", "PL"),
        (datetime.date(2026, 10, 31), "Manchester United", "PL"),
        (datetime.date(2026, 11, 21), "Leeds United", "PL"),
        (datetime.date(2026, 12, 2), "Crystal Palace", "PL"),
        (datetime.date(2026, 12, 5), "Liverpool", "PL"),
        (datetime.date(2026, 12, 19), "Aston Villa", "PL"),
        (datetime.date(2027, 1, 2), "Newcastle United", "PL"),
        (datetime.date(2027, 1, 16), "Sunderland", "PL"),
        (datetime.date(2027, 1, 30), "Nottingham Forest", "PL"),
        (datetime.date(2027, 2, 20), "Ipswich Town", "PL"),
        (datetime.date(2027, 3, 3), "Coventry City", "PL"),
        (datetime.date(2027, 3, 13), "Arsenal", "PL"),
        (datetime.date(2027, 4, 10), "Fulham", "PL"),
        (datetime.date(2027, 4, 24), "Manchester City", "PL"),
        (datetime.date(2027, 5, 15), "Everton", "PL"),
        (datetime.date(2027, 5, 30), "Brentford", "PL"),
    ],
    "Tottenham Hotspur": [
        (datetime.date(2026, 8, 29), "Newcastle United", "PL"),
        (datetime.date(2026, 9, 12), "Everton", "PL"),
        (datetime.date(2026, 9, 19), "Aston Villa", "PL"),
        (datetime.date(2026, 10, 19), "Coventry City", "PL"),
        (datetime.date(2026, 10, 31), "Crystal Palace", "PL"),
        (datetime.date(2026, 11, 21), "Ipswich Town", "PL"),
        (datetime.date(2026, 12, 2), "Fulham", "PL"),
        (datetime.date(2026, 12, 5), "Arsenal", "PL"),
        (datetime.date(2026, 12, 26), "Bournemouth", "PL"),
        (datetime.date(2026, 12, 30), "Brighton and Hove Albion", "PL"),
        (datetime.date(2027, 1, 16), "Leeds United", "PL"),
        (datetime.date(2027, 1, 30), "Sunderland", "PL"),
        (datetime.date(2027, 2, 10), "Manchester City", "PL"),
        (datetime.date(2027, 2, 27), "Liverpool", "PL"),
        (datetime.date(2027, 3, 13), "Nottingham Forest", "PL"),
        (datetime.date(2027, 4, 10), "Brentford", "PL"),
        (datetime.date(2027, 4, 24), "Hull City", "PL"),
        (datetime.date(2027, 5, 8), "Chelsea", "PL"),
        (datetime.date(2027, 5, 23), "Manchester United", "PL"),
    ],
    "Liverpool": [
        (datetime.date(2026, 8, 29), "Nottingham Forest", "PL"),
        (datetime.date(2026, 9, 9), "Atlético de Madrid", "CL"),
        (datetime.date(2026, 9, 12), "Fulham", "PL"),
        (datetime.date(2026, 10, 10), "Manchester City", "PL"),
        (datetime.date(2026, 10, 20), "Villarreal", "CL"),
        (datetime.date(2026, 10, 24), "Brighton and Hove Albion", "PL"),
        (datetime.date(2026, 11, 1), "Arsenal", "PL"),
        (datetime.date(2026, 11, 21), "Manchester United", "PL"),
        (datetime.date(2026, 12, 2), "Sunderland", "PL"),
        (datetime.date(2026, 12, 9), "FC Porto", "CL"),
        (datetime.date(2026, 12, 12), "Leeds United", "PL"),
        (datetime.date(2026, 12, 19), "Tottenham Hotspur", "PL"),
        (datetime.date(2027, 1, 2), "Coventry City", "PL"),
        (datetime.date(2027, 1, 16), "Crystal Palace", "PL"),
        (datetime.date(2027, 1, 27), "RC Lens", "CL"),
        (datetime.date(2027, 1, 30), "Everton", "PL"),
        (datetime.date(2027, 2, 20), "Hull City", "PL"),
        (datetime.date(2027, 3, 3), "Aston Villa", "PL"),
        (datetime.date(2027, 3, 13), "Ipswich Town", "PL"),
        (datetime.date(2027, 4, 10), "Newcastle United", "PL"),
        (datetime.date(2027, 5, 1), "Chelsea", "PL"),
        (datetime.date(2027, 5, 15), "Brentford", "PL"),
        (datetime.date(2027, 5, 30), "Bournemouth", "PL"),
    ],
    "Manchester United": [
        (datetime.date(2026, 8, 29), "Ipswich Town", "PL"),
        (datetime.date(2026, 9, 10), "Sabah KF", "CL"),
        (datetime.date(2026, 9, 12), "Manchester City", "PL"),
        (datetime.date(2026, 10, 10), "Tottenham Hotspur", "PL"),
        (datetime.date(2026, 10, 25), "Bournemouth", "PL"),
        (datetime.date(2026, 11, 3), "AS Roma", "CL"),
        (datetime.date(2026, 11, 8), "Aston Villa", "PL"),
        (datetime.date(2026, 11, 28), "Brentford", "PL"),
        (datetime.date(2026, 12, 5), "Coventry City", "PL"),
        (datetime.date(2026, 12, 8), "RB Leipzig", "CL"),
        (datetime.date(2026, 12, 27), "Nottingham Forest", "PL"),
        (datetime.date(2026, 12, 30), "Sunderland", "PL"),
        (datetime.date(2027, 1, 7), "Newcastle United", "PL"),
        (datetime.date(2027, 1, 20), "Bayern Munich", "CL"),
        (datetime.date(2027, 1, 23), "Liverpool", "PL"),
        (datetime.date(2027, 2, 6), "Chelsea", "PL"),
        (datetime.date(2027, 2, 10), "Brighton and Hove Albion", "PL"),
        (datetime.date(2027, 2, 27), "Arsenal", "PL"),
        (datetime.date(2027, 3, 13), "Everton", "PL"),
        (datetime.date(2027, 4, 10), "Hull City", "PL"),
        (datetime.date(2027, 4, 24), "Crystal Palace", "PL"),
        (datetime.date(2027, 5, 15), "Leeds United", "PL"),
        (datetime.date(2027, 5, 30), "Fulham", "PL"),
    ],
    "Manchester City": [
        (datetime.date(2026, 8, 23), "Bournemouth", "PL"),
        (datetime.date(2026, 9, 5), "Coventry City", "PL"),
        (datetime.date(2026, 9, 19), "Sunderland", "PL"),
        (datetime.date(2026, 10, 14), "Paris Saint-Germain", "CL"),
        (datetime.date(2026, 10, 17), "Ipswich Town", "PL"),
        (datetime.date(2026, 10, 20), "AEK Athens", "CL"),
        (datetime.date(2026, 10, 31), "Brighton and Hove Albion", "PL"),
        (datetime.date(2026, 11, 21), "Fulham", "PL"),
        (datetime.date(2026, 11, 24), "Napoli", "CL"),
        (datetime.date(2026, 12, 2), "Leeds United", "PL"),
        (datetime.date(2026, 12, 12), "Chelsea", "PL"),
        (datetime.date(2026, 12, 19), "Hull City", "PL"),
        (datetime.date(2027, 1, 2), "Tottenham Hotspur", "PL"),
        (datetime.date(2027, 1, 16), "Nottingham Forest", "PL"),
        (datetime.date(2027, 1, 27), "Sporting CP", "CL"),
        (datetime.date(2027, 1, 30), "Arsenal", "PL"),
        (datetime.date(2027, 2, 20), "Newcastle United", "PL"),
        (datetime.date(2027, 3, 3), "Everton", "PL"),
        (datetime.date(2027, 3, 20), "Manchester United", "PL"),
        (datetime.date(2027, 4, 17), "Crystal Palace", "PL"),
        (datetime.date(2027, 5, 1), "Brentford", "PL"),
        (datetime.date(2027, 5, 8), "Liverpool", "PL"),
        (datetime.date(2027, 5, 23), "Aston Villa", "PL"),
    ],
}


def is_cl_fixture(home_team, away_team):
    """True if this home/away pair is a Champions League fixture."""
    return any(a == away_team and c == "CL" for _, a, c in HOME_FIXTURES.get(home_team, []))


def _norm(name):
    return strip_accents(name or "").lower().replace(".", "").strip()


def canonical_team(name):
    name = (name or "").strip()
    return LIVESCORE_NAME_ALIASES.get(name, name)


def _walk_events(node, out):
    """Recursively collect (home_name, away_name, start) for every match-like dict."""
    if isinstance(node, dict):
        home = node.get("homeTeam")
        away = node.get("awayTeam")
        if isinstance(home, dict) and isinstance(away, dict):
            start = node.get("startTimestamp") or node.get("startDate") or node.get("timestamp")
            out.append((home.get("name", ""), away.get("name", ""), start))
        for v in node.values():
            _walk_events(v, out)
    elif isinstance(node, list):
        for v in node:
            _walk_events(v, out)


def _to_date(value):
    """Accepts a unix timestamp (seconds) or an ISO date string."""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            return datetime.datetime.fromtimestamp(int(value)).date()
        return datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (ValueError, OSError, OverflowError):
        return None


def fetch_livescore_fixtures(home_team):
    """Return [(date, away_team)] where home_team is the HOME side, sorted by date."""
    url = LIVESCORE_TEAM_URLS.get(home_team)
    if not url:
        return []
    with _LIVESCORE_LOCK:
        if home_team in _LIVESCORE_CACHE:
            return _LIVESCORE_CACHE[home_team]

    resp = http.get(url, timeout=15)
    resp.raise_for_status()

    events = []
    soup = BeautifulSoup(resp.text, "html.parser")
    script = soup.find("script", id="__NEXT_DATA__")
    if script and script.string:
        try:
            _walk_events(json.loads(script.string), events)
        except json.JSONDecodeError:
            pass

    home_key = _norm(home_team)
    fixtures = []
    seen = set()
    for home_name, away_name, start in events:
        if _norm(canonical_team(home_name)) != home_key:
            continue
        match_date = _to_date(start)
        away = canonical_team(away_name)
        if not match_date or not away:
            continue
        key = (match_date, _norm(away))
        if key in seen:
            continue
        seen.add(key)
        fixtures.append((match_date, away))

    fixtures.sort(key=lambda f: f[0])
    if fixtures:
        with _LIVESCORE_LOCK:
            _LIVESCORE_CACHE[home_team] = fixtures
    return fixtures


def away_teams_for(home_team):
    """Upcoming away opponents for a home team, in date order.
    A match stays listed on its own day and is dropped from the next day onward."""
    if not home_team:
        return []
    today = datetime.date.today()
    excluded = {away for h, away in PLAYED_FIXTURES if h == home_team}
    try:
        fixtures = list(fetch_livescore_fixtures(home_team))
    except Exception as e:
        print(f"[away list] LiveScore failed for {home_team}: {e}")
        fixtures = []
    fixtures += [(d, a) for d, a, _ in HOME_FIXTURES.get(home_team, [])]
    fixtures.sort(key=lambda f: (f[0] is None, f[0] or datetime.date.max))
    names = []
    for match_date, away in fixtures:
        if match_date and match_date < today:
            continue
        if away in excluded or away in names:
            continue
        names.append(away)
    return names


# ---------------------------------------------------------------------------
# Category maps -- ONE PER HOME TEAM (each stadium has different stand IDs)
# Format per row: (label, [category_ids] OR None, formula OR None)
#   - [category_ids]: prices pooled across these IDs
#   - formula: (base_label, multiplier) -> e.g. ("A", 1.3) = 1.3x price of A
# ---------------------------------------------------------------------------

TEAM_CATEGORY_MAPS = {
    "Arsenal": [
        ("D",    [4],  None),
        ("D+",   [3],  None),
        ("C",    [6],  None),
        ("B",    [3],  None),
        ("A",    [5],  None),
        ("A+",   None, ("A", 1.3)),
        ("VIP",  [10], None),
        ("VIP+", [9],  None),
    ],
    "Chelsea": [
        ("D",    [28, 25, 22], None),
        ("D+",   [29, 26, 23], None),
        ("C",    [34, 31, 37], None),
        ("B",    None, ("C", 1.3)),
        ("A",    [35, 32], None),
        ("A+",   None, ("A", 1.3)),
        ("VIP",  [43], None),
    ],
    "Manchester United": [
        ("D",    [74, 72, 77], None),
        ("D+",   [75, 71, 78], None),
        ("C",    [85, 92], None),
        ("B",    [84, 91], None),
        ("A",    [83, 90, 93], None),
        ("A+",   None, ("A", 1.3)),
        ("VIP",  [98, 96], None),
    ],
    "Manchester City": [
        ("D",    [143, 115, 116, 139, 140], None),
        ("D+",   [142, 114, 138], None),
        ("C",    [136, 132, 120], None),
        ("B",    None, ("C", 1.3)),
        ("A",    [134, 130, 118], None),
        ("A+",   None, ("A", 1.3)),
        ("VIP",  [128], None),
        ("VIP+", [127], None),
        ("E",    [121, 122, 123, 124], None),
    ],
    "Liverpool": [
        ("D",    [48, 49], None),
        ("D+",   [51], None),
        ("C",    [63, 56, 60], None),
        ("B",    None, ("C", 1.3)),
        ("A",    [57, 59, 62], None),
        ("A+",   None, ("A", 1.3)),
        ("VIP+", [2676, 625, 2674, 2672, 952, 66, 67, 65], None),
        ("E",    [64], None),
    ],
    "Tottenham Hotspur": [
        ("D",    [146, 145, 148], None),
        ("D+",   [147], None),
        ("C",    [150], None),
        ("B",    None, ("C", 1.3)),
        ("A",    [151], None),
        ("A+",   None, ("A", 1.3)),
        ("VIP+", [154, 155], None),
    ],
    "Real Madrid": [
        ("D",    [12715], None),
        ("D+",   [13576, 12713], None),
        ("C",    [12711], None),
        ("B",    [12716], None),
        ("A",    [12710], None),
        ("A+",   [12712, 13575], None),
    ],
}

# Real stand/category names per team, keyed by category ID.
TEAM_STAND_NAMES = {
    "Arsenal": {
        4: "Shortside Upper Tier",
        3: "Shortside Lower Tier",
        6: "Longside Upper Tier",
        5: "Longside Lower Tier",
        10: "Club Level Shortside",
        9: "Club Level Longside",
    },
    "Chelsea": {
        34: "Westview",
        35: "West Stand Lower",
        28: "Shortside Upper",
        29: "Shortside Lower",
        25: "Shed End Upper",
        26: "Shed End Lower",
        22: "Matthew Harding Upper",
        23: "Matthew Harding Lower",
        31: "Longside Upper",
        32: "Longside Lower",
        37: "East Stand Upper",
        43: "Hospitality East Stand Middle Tier",
    },
    "Manchester United": {
        77: "West Stand Upper",
        78: "West Stand Lower",
        96: "Sir Bobby Charlton Stand Executive",
        93: "Sir Bobby Charlton Stand",
        92: "Sir Alex Ferguson Stand 3rd Tier",
        91: "Sir Alex Ferguson Stand 2nd Tier",
        90: "Sir Alex Ferguson Stand 1st Tier",
        72: "Shortside 2nd Tier",
        71: "Shortside 1st Tier",
        85: "Longside 3rd Tier",
        84: "Longside 2nd Tier",
        83: "Longside 1st Tier",
        98: "Manchester Executive Suite",
        74: "East Stand Upper",
        75: "East Stand Lower",
    },
    "Manchester City": {
        121: "Away Section",
        122: "Away Section Lower Tier",
        123: "Away Section Middle Tier",
        124: "Away Section Upper Tier",
        134: "Colin Bell Stand Lower Tier",
        135: "Colin Bell Stand Middle Tier",
        136: "Colin Bell Stand Upper Tier",
        130: "East Stand Lower Tier",
        131: "East Stand Middle Tier",
        132: "East Stand Upper Tier",
        142: "Family Stand Lower Tier",
        143: "Family Stand Middle Tier",
        13573: "Hospitality Boxes",
        118: "Longside Lower Tier",
        119: "Longside Middle Tier",
        120: "Longside Upper Tier",
        13574: "Manager's Corner",
        114: "Shortside Lower Tier",
        115: "Shortside Middle Tier",
        116: "Shortside Upper Tier",
        138: "South Stand Lower Tier",
        139: "South Stand Middle Tier",
        140: "South Stand Upper Tier",
        128: "The 93:20 Lounge",
        2240: "Vermillion Off Site Hospitality",
        127: "VIP Longside",
        126: "VIP Shortside",
    },
    "Real Madrid": {
        12710: "Category 1",
        12716: "Category 1 Alta",
        12712: "Category 1 Premium",
        13575: "Category 1 Premium Lower",
        12713: "Category 2 Fondo",
        13576: "Category 2 Fondo Lower",
        12711: "Category 2 Lateral",
        12715: "Category 3",
    },
    "Liverpool": {
        49: "Anfield Road Lower",
        69: "Anfield Road Middle Tier Hospitality",
        48: "Anfield Road Upper",
        64: "Away Section",
        2676: "Beat Lounge Hospitality",
        625: "Beautiful Game Hospitality",
        11436: "Brodies Lounge",
        2674: "Chemistry Lounge Hospitality",
        63: "Kenny Dalglish Upper Tier",
        62: "Kenny Dalglish Stand Lower Tier",
        65: "Longside Hospitality",
        57: "Longside Lower",
        56: "Longside Upper",
        67: "Main Stand Executive",
        59: "Main Stand Lower Tier",
        60: "Main Stand Upper Tier",
        66: "Premier Club Executive",
        2672: "The Dugout Hospitality",
        51: "The Kop",
        952: "Village Offsite Hospitality",
    },
    "Tottenham Hotspur": {
        151: "Longside Lower Tier",
        150: "Longside Upper Tier",
        147: "North Stand Lower Tier",
        146: "North Stand Middle Tier",
        145: "North Stand Upper Tier",
        155: "Premium Seats Lower Tier",
        154: "Premium Seats Middle Tier",
        153: "Premium Seats Upper Tier",
        148: "South Stand",
    },
}

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


# ---------------------------------------------------------------------------
# Fetching and price logic
# ---------------------------------------------------------------------------

def build_url(base_url, qty, seated_together, category):
    params = {}
    if qty:
        params["qty"] = qty
    if seated_together:
        params["seatedTogether"] = "true"
    if category:
        params["category"] = category
    if not params:
        return base_url
    separator = "&" if "?" in base_url else "?"
    return base_url + separator + urlencode(params)


def parse_listings(html):
    soup = BeautifulSoup(html, "html.parser")
    listings = []
    for price_el in soup.select('[data-testid="ticket-card-price"]'):
        card = price_el.find_parent(attrs={"data-testid": "ticket"}) or price_el.parent
        allocation_el = card.select_one('[data-ab-test="allocation"]')
        allocation = allocation_el.get_text(strip=True) if allocation_el else ""
        restriction = "; ".join(r.get_text(strip=True) for r in card.select('[data-ab-test="restriction"]'))

        price_span = price_el.select_one("span.ltg-text-price") or price_el.select_one("span")
        price_raw = price_span.get_text(strip=True) if price_span else price_el.get_text(strip=True)
        price = re.sub(r"[^\d.]", "", price_raw.replace(",", ""))

        listings.append({
            "price": price,
            "is_junior": "junior" in restriction.lower() or "junior" in allocation.lower(),
        })
    return listings


def get_listing_prices(base_url, qty, seated_together, cat_id):
    """The 3 cheapest non-junior prices for one category ID, as [(price, currency)].
    Keeping only 3 is enough for both 'lowest' and 'average (lowest 3)'."""
    full_url = build_url(base_url, qty, seated_together, cat_id)
    try:
        resp = http.get(full_url, timeout=15)
        resp.raise_for_status()
    except requests.RequestException:
        return []

    prices = []
    for l in parse_listings(resp.text):
        if l["is_junior"]:
            continue
        try:
            prices.append((float(l["price"]), "GBP"))
        except (ValueError, TypeError):
            continue
    prices.sort(key=lambda p: p[0])
    return prices[:3]


def fetch_raw_prices(fixture_url, qty, seated_together, category_map):
    """Fetch every unique category ID in the map in parallel.
    Returns {category_id: [(price, currency), ...]} (up to 3 each)."""
    ids = set()
    for label, cat_ids, formula in category_map:
        if cat_ids:
            ids.update(cat_ids)

    raw = {}
    if not ids:
        return raw

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(10, len(ids))) as executor:
        future_to_id = {
            executor.submit(get_listing_prices, fixture_url, qty, seated_together, cid): cid
            for cid in ids
        }
        for future in concurrent.futures.as_completed(future_to_id):
            cid = future_to_id[future]
            try:
                raw[cid] = future.result()
            except Exception:
                raw[cid] = []
    return raw


# In-memory cache (not the browser cookie, which is too small for this data).
_RAW_CACHE = {}
_META_CACHE = {}
_CACHE_LOCK = threading.Lock()
RAW_CACHE_SECONDS = 900


def get_raw_prices(home_team, fixture_url, qty, seated_together, category_map):
    key = f"{home_team}|{fixture_url}|{qty}|{seated_together}"
    now = time.time()
    with _CACHE_LOCK:
        hit = _RAW_CACHE.get(key)
    if hit and now - hit[0] < RAW_CACHE_SECONDS and any(hit[1].values()):
        return hit[1]

    raw = fetch_raw_prices(fixture_url, qty, seated_together, category_map)
    # Never cache an all-empty result: it would keep showing N/A.
    if any(raw.values()):
        with _CACHE_LOCK:
            _RAW_CACHE[key] = (now, raw)
    return raw


def aggregate(entries, mode):
    """Turn a stand's listing prices into one base price.
    lowest  -> the single cheapest price.
    average -> mean of the 3 cheapest prices."""
    if not entries:
        return None, None
    ordered = sorted(entries, key=lambda p: p[0])
    currency = ordered[0][1]
    if mode == "lowest":
        return ordered[0][0], currency
    lowest3 = ordered[:3]
    return round(sum(p for p, _ in lowest3) / len(lowest3), 2), currency


def pooled(raw, cat_ids):
    entries = []
    for cid in cat_ids:
        entries.extend(raw.get(cid, []))
    return entries


def derive_price_list(raw, category_map, mode):
    """Resolve every label to a base price -- no network calls."""
    label_prices = {}
    for label, cat_ids, formula in category_map:
        if cat_ids is not None:
            label_prices[label] = aggregate(pooled(raw, cat_ids), mode)

    final = []
    for label, cat_ids, formula in category_map:
        if cat_ids is not None:
            amount, currency = label_prices.get(label, (None, None))
        else:
            base_label, multiplier = formula
            base_amount, base_currency = label_prices.get(base_label, (None, None))
            if base_amount is not None:
                amount = round(base_amount * multiplier, 2)
                currency = base_currency
            else:
                amount, currency = None, None
        final.append((label, amount, currency))
    return final


def floor_round_5(amount):
    """Round DOWN to the nearest multiple of 5."""
    if amount is None:
        return None
    return (int(amount) // 5) * 5


def final_price(amount, margin):
    """Base price +30%, rounded down to £5, then the margin is added."""
    if amount is None:
        return None
    return floor_round_5(amount * 1.3) + margin


def derive_stand_price_list(raw, home_team, mode):
    """Every real stand name and its base price -- no network calls."""
    names = TEAM_STAND_NAMES.get(home_team, {})
    results = []
    for cat_id, entries in raw.items():
        amount, currency = aggregate(entries, mode)
        results.append({
            "id": cat_id,
            "name": names.get(cat_id, f"Category {cat_id}"),
            "price": amount if amount is not None else "N/A",
            "currency": currency or "",
        })
    results.sort(key=lambda r: (r["price"] == "N/A", r["price"] if r["price"] != "N/A" else 0))
    return results


def parse_fixture_meta(html):
    """Extract match date and stadium name from the match summary."""
    soup = BeautifulSoup(html, "html.parser")
    date_el = soup.select_one('[data-testid="match-summary-date"]')
    venue_el = soup.select_one('[data-testid="match-summary-venue"]')
    date_text = date_el.get_text(" ", strip=True) if date_el else ""
    stadium = ""
    if venue_el:
        link = venue_el.find("a")
        if link:
            stadium = link.get_text(strip=True)
    return date_text, stadium


def format_date_ddmmyyyy(date_text):
    """'Sat · Dec 05, 2026 · 12:30 PM' -> '05/12/2026'."""
    if not date_text:
        return ""
    try:
        parts = [p.strip() for p in date_text.split("·")]
        dt = datetime.datetime.strptime(parts[1], "%b %d, %Y")
        return dt.strftime("%d/%m/%Y")
    except (IndexError, ValueError):
        return date_text


def get_meta(fixture_url):
    if fixture_url in _META_CACHE:
        return _META_CACHE[fixture_url]
    resp = http.get(fixture_url, timeout=15)
    resp.raise_for_status()
    raw_date, stadium = parse_fixture_meta(resp.text)
    value = (stadium, format_date_ddmmyyyy(raw_date))
    if stadium:
        _META_CACHE[fixture_url] = value
    return value


# ---------------------------------------------------------------------------
# Settings and query state (stored in the browser session)
# ---------------------------------------------------------------------------

def get_seat_mode():
    mode = session.get("seat_mode", DEFAULT_SEAT_MODE)
    return mode if mode in SEAT_MODES else DEFAULT_SEAT_MODE


def get_price_mode():
    mode = session.get("price_mode", DEFAULT_PRICE_MODE)
    return mode if mode in PRICE_MODES else DEFAULT_PRICE_MODE


def get_margin():
    try:
        m = int(session.get("margin", DEFAULT_MARGIN))
    except (TypeError, ValueError):
        m = DEFAULT_MARGIN
    return max(MARGIN_MIN, min(MARGIN_MAX, m))


def resolve_fixture(home_team, away_team, custom_url):
    if custom_url:
        return custom_url, None
    if home_team and away_team:
        suffix = URL_SUFFIX["champions_league" if is_cl_fixture(home_team, away_team) else "premier_league"]
        fixture_url = find_fixture_url(home_team, away_team, suffix)
        if not fixture_url:
            return None, (
                f"Could not find a matching fixture page for {home_team} vs {away_team} "
                f"(tried both '-v-' and '-vs-' URL formats)."
            )
        return fixture_url, None
    return None, None


def get_or_resolve_fixture(home_team, away_team, custom_url):
    key = f"{home_team}|{away_team}|{custom_url}"
    if session.get("fixture_resolve_key") == key and "fixture_resolve_url" in session:
        return session["fixture_resolve_url"], session.get("fixture_resolve_error")

    fixture_url, fixture_error = resolve_fixture(home_team, away_team, custom_url)
    session["fixture_resolve_key"] = key
    session["fixture_resolve_url"] = fixture_url
    session["fixture_resolve_error"] = fixture_error
    return fixture_url, fixture_error


def get_query_state(form=None):
    """POST: take the form and remember it. GET: reuse the last saved search."""
    if form is not None:
        q = {
            "home_team": form.get("home_team", "").strip(),
            "away_team": form.get("away_team", "").strip(),
            "custom_url": form.get("custom_url", "").strip(),
        }
        session["last_query"] = dict(q)
        attempted = True
    else:
        q = dict(session.get("last_query") or {"home_team": "", "away_team": "", "custom_url": ""})
        attempted = bool(q["home_team"] or q["custom_url"])

    fixture_url, fixture_error = None, None
    if attempted:
        fixture_url, fixture_error = get_or_resolve_fixture(q["home_team"], q["away_team"], q["custom_url"])
    return q, attempted, fixture_url, fixture_error


def check_error(q, fixture_url, fixture_error):
    if fixture_error:
        return fixture_error
    if not fixture_url:
        return "Please select both a home team and an away team, or provide a custom URL."
    if not q["home_team"]:
        return "Please select a home team."
    if q["home_team"] not in TEAM_CATEGORY_MAPS:
        return f"No category map has been configured yet for {q['home_team']}. Send me their Location dropdown IDs and I'll add it."
    return None


def render_page(tab, q, fixture_url=None, error=None, **extra):
    active = next(t for t in TABS if t[0] == tab)
    return render_template_string(
        PAGE_TEMPLATE,
        tab=tab,
        tabs=TABS,
        heading=active[4],
        button_label=active[3],
        seat_modes=SEAT_MODES,
        seat_mode=get_seat_mode(),
        price_modes=PRICE_MODES,
        price_mode=get_price_mode(),
        margin=get_margin(),
        margin_min=MARGIN_MIN,
        margin_max=MARGIN_MAX,
        margin_step=MARGIN_STEP,
        home_teams=HOME_TEAMS,
        teams=away_teams_for(q["home_team"]),
        home_team=q["home_team"],
        away_team=q["away_team"],
        custom_url=q["custom_url"],
        fixture_url=fixture_url,
        error=error,
        **extra,
    )


# ---------------------------------------------------------------------------
# One template for every page
# ---------------------------------------------------------------------------

PAGE_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#070b12">
<title>Ticket Price Lookup</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<script src="https://cdn.tailwindcss.com"></script>
<style>
  :root { color-scheme: dark; }
  * { -webkit-tap-highlight-color: transparent; }
  body {
    font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: #070b12;
    background-image: radial-gradient(1000px 500px at 50% -180px, rgba(16,185,129,.20), transparent 70%),
                      radial-gradient(700px 400px at 100% 100%, rgba(14,165,233,.10), transparent 70%);
    background-attachment: fixed;
    min-height: 100vh;
    color: #e5e7eb;
    -webkit-font-smoothing: antialiased;
  }
  .glass {
    background: rgba(17,24,39,.62);
    border: 1px solid rgba(255,255,255,.07);
    backdrop-filter: blur(14px);
    -webkit-backdrop-filter: blur(14px);
    border-radius: 24px;
    box-shadow: 0 12px 40px rgba(0,0,0,.35);
  }
  .field {
    width: 100%;
    background: rgba(2,6,23,.6);
    border: 1px solid rgba(255,255,255,.09);
    border-radius: 14px;
    padding: 12px 14px;
    color: #f1f5f9;
    outline: none;
    font-size: 16px;
    -webkit-appearance: none;
    appearance: none;
  }
  select.field {
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' viewBox='0 0 16 16' fill='none'%3E%3Cpath d='M4 6l4 4 4-4' stroke='%2394A3B8' stroke-width='1.6' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E");
    background-repeat: no-repeat;
    background-position: right 14px center;
    padding-right: 40px;
  }
  .field:focus { border-color: #10b981; box-shadow: 0 0 0 3px rgba(16,185,129,.22); }
  .field:disabled { opacity: .6; }
  .lbl { font-size: 11px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: #94a3b8; }
  .btn-primary {
    background: linear-gradient(135deg, #10b981, #059669);
    box-shadow: 0 10px 30px rgba(16,185,129,.25);
    font-size: 15px;
  }
  .btn-primary:hover { filter: brightness(1.06); }
  .tap { transition: transform .12s ease, opacity .12s ease, background .15s ease; }
  .tap:active { transform: scale(.97); opacity: .92; }
  input[type=range] { accent-color: #10b981; width: 100%; height: 28px; cursor: pointer; }
  ::-webkit-scrollbar { width: 8px; height: 8px; }
  ::-webkit-scrollbar-thumb { background: #263040; border-radius: 8px; }
</style>
</head>
<body class="pb-16">

<div class="max-w-4xl mx-auto px-4 pt-6 sm:pt-10">

  <header class="flex items-center justify-between gap-4 mb-6">
    <div class="flex items-center gap-3">
      <div class="w-11 h-11 rounded-2xl bg-gradient-to-br from-emerald-400 to-emerald-700 flex items-center justify-center text-xl shadow-lg shadow-emerald-500/30">🎟️</div>
      <div>
        <h1 class="text-lg font-extrabold text-white leading-tight">Ticket Price Lookup</h1>
        <p class="text-xs text-slate-400">Live prices · GBP</p>
      </div>
    </div>
    <form method="POST" action="/reset">
      <button type="submit" class="tap text-xs font-semibold px-3.5 py-2 rounded-full bg-red-500/10 text-red-300 border border-red-500/25 hover:bg-red-500/20">↺ Reset search</button>
    </form>
  </header>

  <nav class="glass p-1.5 grid grid-cols-3 gap-1.5 mb-5">
    {% for key, href, label, btn, head in tabs %}
    <a href="{{ href }}" class="tap text-center py-2.5 rounded-xl text-sm font-semibold {{ 'bg-emerald-500 text-white shadow-lg shadow-emerald-500/25' if tab == key else 'text-slate-400 hover:text-slate-200 hover:bg-white/5' }}">{{ label }}</a>
    {% endfor %}
  </nav>

  <!-- Settings -->
  <section class="glass p-5 sm:p-6 mb-5">
    <form id="settingsForm" method="POST" action="/settings" class="grid grid-cols-1 sm:grid-cols-3 gap-5">
      <div>
        <label class="lbl block mb-2">Seats arrangement</label>
        <select name="mode" class="field" onchange="this.form.submit()">
          {% for key, cfg in seat_modes.items() %}
          <option value="{{ key }}" {% if key == seat_mode %}selected{% endif %}>{{ cfg.label }}</option>
          {% endfor %}
        </select>
      </div>
      <div>
        <label class="lbl block mb-2">Price filter</label>
        <select name="price_mode" class="field" onchange="this.form.submit()">
          {% for key, cfg in price_modes.items() %}
          <option value="{{ key }}" {% if key == price_mode %}selected{% endif %}>{{ cfg.label }}</option>
          {% endfor %}
        </select>
      </div>
      <div>
        <div class="flex items-center justify-between mb-1">
          <label class="lbl">Margin</label>
          <span id="marginVal" class="text-sm font-extrabold text-emerald-400">+£{{ margin }}</span>
        </div>
        <input type="range" name="margin" min="{{ margin_min }}" max="{{ margin_max }}" step="{{ margin_step }}" value="{{ margin }}"
          oninput="document.getElementById('marginVal').textContent = '+£' + this.value"
          onchange="this.form.submit()">
        <div class="flex justify-between text-[10px] text-slate-500">
          <span>£{{ margin_min }}</span><span>£100</span><span>£{{ margin_max }}</span>
        </div>
      </div>
    </form>
    <p class="text-[11px] text-slate-500 mt-4">Margin is added to the final prices in the message only.</p>
  </section>

  <!-- Search -->
  <section class="glass p-5 sm:p-6 mb-5">
    <div class="mb-5">
      <h2 class="text-xl font-extrabold text-white">{{ heading }}</h2>
    </div>
    <form method="POST" class="search-form space-y-4">
      <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <div>
          <label class="lbl block mb-2">Home team 🏠</label>
          <select name="home_team" required class="field" onchange="filterAway(this.value)">
            <option value="">Pick a home team</option>
            {% for team in home_teams %}
            <option value="{{ team }}" {% if team == home_team %}selected{% endif %}>{{ team }}</option>
            {% endfor %}
          </select>
        </div>
        <div>
          <label class="lbl block mb-2">Away team ✈️ <span class="normal-case font-normal text-slate-500">home fixtures only</span></label>
          <select id="away_sel" name="away_team" required class="field">
            <option value="">Pick an away team</option>
            {% for team in teams %}
            <option value="{{ team }}" {% if team == away_team %}selected{% endif %}>{{ team }}</option>
            {% endfor %}
          </select>
        </div>
      </div>
      <div>
        <label class="lbl block mb-2">Custom URL <span class="normal-case font-normal text-slate-500">optional</span></label>
        <input type="text" name="custom_url" value="{{ custom_url or '' }}" placeholder="Paste a fixture link instead" class="field">
      </div>
      <button type="submit" class="tap btn-primary w-full text-white font-bold py-3.5 rounded-2xl">{{ button_label }}</button>
    </form>
  </section>

  {% if error %}
  <div class="glass border-red-500/30 bg-red-500/10 text-red-300 text-sm px-5 py-4 mb-5">⚠️ {{ error }}</div>
  {% endif %}

  {% if fixture_url %}
  <p class="text-[11px] text-slate-500 mb-4 break-all">🔗 {{ fixture_url }}</p>
  {% endif %}

  <!-- Prices tab -->
  {% if tab == 'prices' and results %}
  <section class="glass overflow-hidden">
    <div class="px-5 py-4 border-b border-white/5 flex items-center justify-between">
      <h3 class="font-bold text-white">Stands & sections</h3>
      <span class="text-xs text-slate-400">{{ results|length }} categories</span>
    </div>
    <ul class="divide-y divide-white/5">
      {% for r in results %}
      <li class="flex items-center justify-between px-5 py-4 {{ 'bg-emerald-500/10' if loop.first and r.price != 'N/A' else '' }}">
        <span class="font-medium text-slate-200">{{ r.name }}</span>
        {% if r.price == 'N/A' %}
          <span class="text-xs text-slate-500">N/A</span>
        {% else %}
          <span class="font-extrabold {{ 'text-emerald-400' if loop.first else 'text-white' }}">£{{ '%.2f'|format(r.price) }}</span>
        {% endif %}
      </li>
      {% endfor %}
    </ul>
  </section>
  {% endif %}

  <!-- Base tab -->
  {% if tab == 'base' and results %}
  <div class="grid grid-cols-2 sm:grid-cols-4 gap-3">
    {% for r in results %}
    <div class="glass p-4 text-center">
      <div class="text-[11px] font-bold tracking-wider uppercase text-slate-400">{{ r.label }}</div>
      <div class="text-xl font-extrabold text-white mt-1">
        {% if r.price == 'N/A' %}<span class="text-sm text-slate-500">N/A</span>{% else %}£{{ '%.2f'|format(r.price) }}{% endif %}
      </div>
    </div>
    {% endfor %}
  </div>
  {% endif %}

  <!-- Message tab -->
  {% if tab == 'message' and message_text %}
  <section class="glass p-4 sm:p-5">
    <div class="max-w-sm mx-auto rounded-3xl overflow-hidden border border-white/5 shadow-2xl shadow-black/40">
      <div class="bg-[#17212b] px-4 py-3.5 flex items-center gap-3">
        <div class="w-10 h-10 rounded-full bg-gradient-to-br from-emerald-300 to-emerald-600 flex items-center justify-center text-emerald-950 font-extrabold text-sm">{{ home_initial }}{{ away_initial }}</div>
        <div>
          <div class="text-sm font-semibold text-white">{{ home_team }} vs {{ away_team }}</div>
          <div class="text-xs text-slate-400">online</div>
        </div>
      </div>
      <div class="px-4 py-6" style="background:#0b141a">
        <div class="ml-auto max-w-[92%] rounded-2xl rounded-tr-sm bg-[#005c4b] px-3.5 py-2.5 shadow">
          <p class="text-sm leading-relaxed text-slate-50 whitespace-pre-line">{{ message_text }}</p>
          <div class="flex justify-end items-center gap-1 mt-1">
            <span class="text-[10px] text-slate-300/70">{{ current_time }}</span>
            <span class="text-[#53bdeb] text-xs">✓✓</span>
          </div>
        </div>
      </div>
    </div>
    <div class="max-w-sm mx-auto mt-4">
      <button id="copyBtn" type="button" onclick="copyMessage()" class="tap btn-primary w-full text-white font-bold py-3.5 rounded-2xl">Copy message</button>
      <textarea id="rawMsg" class="hidden">{{ message_text }}</textarea>
    </div>
  </section>
  {% endif %}

</div>

<!-- Loading overlay -->
<div id="loadingOverlay" class="fixed inset-0 z-50 hidden items-center justify-center bg-[#070b12]/80 backdrop-blur-sm">
  <div class="flex flex-col items-center gap-4 px-6 text-center">
    <div class="w-14 h-14 border-4 border-emerald-500/25 border-t-emerald-500 rounded-full animate-spin"></div>
    <p class="text-gray-200 text-sm font-semibold">Fetching live prices…</p>
    <p class="text-gray-500 text-xs">This usually takes just a second</p>
  </div>
</div>

<script>
  document.addEventListener('submit', function (e) {
    var form = e.target;
    if (!form.classList || !form.classList.contains('search-form')) return;
    var overlay = document.getElementById('loadingOverlay');
    overlay.classList.remove('hidden');
    overlay.classList.add('flex');
    var btn = form.querySelector('button[type=submit]');
    if (btn) { btn.disabled = true; btn.classList.add('opacity-60'); }
  });

  async function filterAway(home) {
    const sel = document.getElementById('away_sel');
    sel.innerHTML = '<option value="">Pick an away team</option>';
    if (!home) return;
    sel.disabled = true;
    try {
      const r = await fetch('/away-options?home=' + encodeURIComponent(home));
      if (!r.ok) throw new Error('server error ' + r.status);
      const teams = await r.json();
      if (!teams.length) {
        const o = document.createElement('option');
        o.value = ''; o.textContent = 'No upcoming home fixtures found';
        o.disabled = true; sel.appendChild(o);
      }
      teams.forEach(t => {
        const o = document.createElement('option');
        o.value = t; o.textContent = t;
        sel.appendChild(o);
      });
    } catch (err) {
      const o = document.createElement('option');
      o.value = ''; o.textContent = '⚠ ' + err.message;
      sel.appendChild(o);
    } finally {
      sel.disabled = false;
    }
  }

  function copyMessage() {
    const text = document.getElementById('rawMsg').value;
    const btn = document.getElementById('copyBtn');
    navigator.clipboard.writeText(text).then(() => {
      const original = btn.textContent;
      btn.textContent = '✓ Copied!';
      setTimeout(() => { btn.textContent = original; }, 1500);
    });
  }
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/", methods=["GET"])
def home():
    return redirect("/pricelist")


@app.route("/away-options", methods=["GET"])
def away_options():
    """JSON list of away teams for a home team (home fixtures only)."""
    home = request.args.get("home", "").strip()
    try:
        return jsonify(away_teams_for(home))
    except Exception as e:
        print(f"[away-options] error for {home}: {e}")
        return jsonify([]), 200


@app.route("/settings", methods=["POST"])
def settings():
    """Save seat arrangement, price filter and margin. Never touches the network."""
    mode = request.form.get("mode", "").strip()
    if mode in SEAT_MODES:
        session["seat_mode"] = mode

    price_mode = request.form.get("price_mode", "").strip()
    if price_mode in PRICE_MODES:
        session["price_mode"] = price_mode

    try:
        m = int(request.form.get("margin", DEFAULT_MARGIN))
    except (TypeError, ValueError):
        m = DEFAULT_MARGIN
    m = round(m / MARGIN_STEP) * MARGIN_STEP
    session["margin"] = int(max(MARGIN_MIN, min(MARGIN_MAX, m)))

    return redirect(request.referrer or "/pricelist")


@app.route("/reset", methods=["POST"])
def reset():
    """Clear the saved search and cached data. Keeps the chosen settings."""
    keep = {k: session[k] for k in ("seat_mode", "price_mode", "margin") if k in session}
    session.clear()
    session.update(keep)
    with _CACHE_LOCK:
        _RAW_CACHE.clear()
        _META_CACHE.clear()
    return redirect(request.referrer or "/pricelist")


@app.route("/pricelist", methods=["GET", "POST"])
def pricelist():
    q, attempted, fixture_url, fixture_error = get_query_state(
        request.form if request.method == "POST" else None
    )
    results, error = None, None
    if attempted:
        error = check_error(q, fixture_url, fixture_error)
        if not error:
            try:
                cfg = SEAT_MODES[get_seat_mode()]
                raw = get_raw_prices(q["home_team"], fixture_url, cfg["qty"], cfg["seated"],
                                     TEAM_CATEGORY_MAPS[q["home_team"]])
                results = derive_stand_price_list(raw, q["home_team"], get_price_mode())
            except requests.RequestException as e:
                error = f"Could not fetch the page: {e}"

    return render_page("prices", q, fixture_url, error, results=results)


@app.route("/baseprice", methods=["GET", "POST"])
def baseprice():
    q, attempted, fixture_url, fixture_error = get_query_state(
        request.form if request.method == "POST" else None
    )
    results, error = None, None
    if attempted:
        error = check_error(q, fixture_url, fixture_error)
        if not error:
            try:
                cfg = SEAT_MODES[get_seat_mode()]
                category_map = TEAM_CATEGORY_MAPS[q["home_team"]]
                raw = get_raw_prices(q["home_team"], fixture_url, cfg["qty"], cfg["seated"], category_map)
                results = [
                    {"label": label, "price": amount if amount is not None else "N/A"}
                    for label, amount, _ in derive_price_list(raw, category_map, get_price_mode())
                ]
            except requests.RequestException as e:
                error = f"Could not fetch the page: {e}"

    return render_page("base", q, fixture_url, error, results=results)


def build_message(home_team, away_team, fixture_url):
    """WhatsApp-style customer message for the chosen seat arrangement."""
    mode = get_seat_mode()
    price_mode = get_price_mode()
    margin = get_margin()
    category_map = TEAM_CATEGORY_MAPS[home_team]
    main_cfg = SEAT_MODES[mode]

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        meta_future = executor.submit(get_meta, fixture_url)
        main_future = executor.submit(get_raw_prices, home_team, fixture_url,
                                      main_cfg["qty"], main_cfg["seated"], category_map)
        singles_future = (
            executor.submit(get_raw_prices, home_team, fixture_url, None, False, category_map)
            if mode == "singles_pairs" else None
        )
        stadium, match_date = meta_future.result()
        main_raw = main_future.result()
        singles_raw = singles_future.result() if singles_future else None

    if mode == "singles_pairs":
        blocks = [
            (SEAT_MODES["pairs"]["header"], derive_price_list(main_raw, category_map, price_mode)),
            (SEAT_MODES["singles"]["header"], derive_price_list(singles_raw, category_map, price_mode)),
        ]
    else:
        blocks = [(main_cfg["header"], derive_price_list(main_raw, category_map, price_mode))]

    lines = [f"{home_team} vs {away_team}", ""]
    if stadium:
        lines.append(f"🏟️ {stadium}")
    if match_date:
        lines.append(f"🗓️ {match_date}")
    lines.append("")

    for i, (hdr, items) in enumerate(blocks):
        if i:
            lines.append("")
        lines.append(hdr)
        lines.append("")
        for label, amount, _ in items:
            price = final_price(amount, margin)
            lines.append(f"{label} {BASE_SYMBOL}{price}" if price is not None else f"{label} N/A")

    lines.append("")
    lines.append("⚠️ جميع الاسعار قابلة للتغير ب اي وقت")
    lines.append("❌ التذاكر غير قابلة للاسترجاع")
    lines.append("✉️ التذاكر توصل في يوم المباراة او قبلها")
    lines.append("")
    lines.append("متوفر تابي للارقام الاماراتية والسعودية 🇸🇦🇦🇪")
    lines.append("")
    lines.append("Whatsapp: +971 50 363 8936")
    return "\n".join(lines)


@app.route("/message", methods=["GET", "POST"])
def message():
    q, attempted, fixture_url, fixture_error = get_query_state(
        request.form if request.method == "POST" else None
    )
    message_text, error = None, None
    current_time = datetime.datetime.now().strftime("%H:%M")

    if attempted:
        error = check_error(q, fixture_url, fixture_error)
        if not error and not (q["home_team"] and q["away_team"]):
            error = "When using a custom URL, please also select the home and away teams (used for the message header)."
        if not error:
            try:
                message_text = build_message(q["home_team"], q["away_team"], fixture_url)
            except requests.RequestException as e:
                error = f"Could not fetch the page: {e}"

    home_initial = q["home_team"][:1].upper() if q["home_team"] else ""
    away_initial = q["away_team"][:1].upper() if q["away_team"] else ""

    return render_page(
        "message", q, fixture_url, error,
        message_text=message_text,
        home_initial=home_initial,
        away_initial=away_initial,
        current_time=current_time,
    )


if __name__ == "__main__":
    # host="0.0.0.0" makes this reachable from other devices on your WiFi.
    app.run(host="0.0.0.0", port=5000, debug=True)
