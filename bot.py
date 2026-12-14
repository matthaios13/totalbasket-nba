#!/usr/bin/env python3
"""Totalbasket news bot.

Every run:
  1. finds finished NBA games (ESPN) that we have not covered -> one article per game
  2. finds new NBA news (ESPN, RealGM) and news from the Italian, Spanish and French leagues
     (see sources.FEEDS)
  3. has Claude write an original Greek article for each, picks a featured image,
     and publishes it to totalbasket.gr in the league's category.

Env:
  WP_URL (default https://totalbasket.gr), WP_USER, WP_APP_PASSWORD
  WP_STATUS   publish | draft          (default publish)
  DRY_RUN=1   write articles to ./out instead of WordPress
  CLAUDE_MODEL (default sonnet) writes, TRIAGE_MODEL (default haiku) pre-screens news; MAX_POSTS (default 10)
  CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY  (used by the claude CLI)
"""
import base64
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

import boxscore
import card
import euro
import library
import photos
import sources
import standings
from sources import LEAGUES
from teams import TEAMS, colours, greek, logo_url

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "state.json")
ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
ESPN_CONTENT = "https://content.core.api.espn.com/v1/sports/news/"

WP_URL = os.environ.get("WP_URL", "https://totalbasket.gr").rstrip("/")
WP_STATUS = os.environ.get("WP_STATUS", "publish")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
# the bot runs on the owner's Claude subscription and shares its weekly limit: Opus for every item
# used it up in two days (2026-10-23), so a cheap model screens news first and Sonnet writes
MODEL = os.environ.get("CLAUDE_MODEL", "sonnet")
TRIAGE_MODEL = os.environ.get("TRIAGE_MODEL", "haiku")
# plain `claude -p` sends Claude Code's whole system prompt + tool list (~32k tokens) with every call;
# these flags cut a call to ~1k tokens plus the prompt (measured 2026-10-24)
LEAN = ["--max-turns", "1", "--tools", "", "--strict-mcp-config", "--setting-sources", "",
        "--system-prompt", "Είσαι συντάκτης ελληνικού αθλητικού site. Απαντάς μόνο με ένα JSON αντικείμενο.",
        "--effort", "low"]


def claude_cmd(model):
    return ["claude", "-p", "--output-format", "json", "--model", model, *LEAN]
MAX_POSTS = int(os.environ.get("MAX_POSTS", "15"))          # NBA articles per run (user 17/11: 15)
LEAGUE_POSTS = int(os.environ.get("LEAGUE_POSTS", "4"))     # per other league per run
TOTAL_POSTS = int(os.environ.get("TOTAL_POSTS", "35"))
ONLY = set(filter(None, os.environ.get("ONLY_LEAGUES", "").split(",")))   # test runs: e.g. "lba,acb,lnb"
GAMES_ONLY = os.environ.get("GAMES_ONLY") == "1"   # the 10-minute game-night job: results only, no news feeds
NBA_LOGO = "https://a.espncdn.com/i/teamlogos/leagues/500/nba.png"   # last resort, never a text card
NBA_CATEGORY = 6
NBA_TAG = 153
TAG_2ND_TOP = 113               # the run's most important article
TAG_3RD_TOP = 114               # 2 NBA articles per run (promote_top); European news only when important
EUROPE_TOP_IMPORTANCE = 7       # European league news gets 3rdTOP from this importance up
TAG_TOP = 112                   # main headline: EuroLeague results of Panathinaikos / Olympiacos
GREEK_EL = re.compile(r"(?i)panathinaikos|olympiacos")
GREEK_EC = re.compile(r"(?i)\baris\b|\bpaok\b")


def euro_top_tag(league, teams=None):
    """User's rules (2026-10-27): EuroLeague result of Panathinaikos/Olympiacos -> TOP (both get it, in the
    order the games end); every other EuroLeague article -> 2ndTOP; EuroCup -> 3rdTOP, except Aris / PAOK
    results -> 2ndTOP."""
    names = " ".join(teams or [])
    if league == "el":
        return TAG_TOP if teams and GREEK_EL.search(names) else TAG_2ND_TOP
    return TAG_2ND_TOP if teams and GREEK_EC.search(names) else TAG_3RD_TOP
SKIP_SEASON_TYPES = {1, 4}       # preseason, all-star
RECAP_WAIT_HOURS = 3             # wait this long for the AP recap (it carries the quotes)
EURO_WAIT_HOURS = float(os.environ.get("EURO_WAIT_HOURS", "0"))   # user wants the result article right after the game
NEWS_MAX_AGE_HOURS = float(os.environ.get("NEWS_MAX_AGE_HOURS") or 30)   # a new feed's first run may look further back
MAX_JUDGE = int(os.environ.get("MAX_JUDGE") or 0)   # >0 overrides each feed's max_judge (backlog runs)
MAX_ATTEMPTS = 3

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def now():
    return dt.datetime.now(dt.timezone.utc)


def retry(fn, tries=4):
    """GitHub's runners sometimes can't reach a host for a moment ("Network is unreachable"), and the host
    answers 429 / 503 when we write too fast (17/11/2026: a run died on 429 for every photo upload)."""
    for i in range(tries):
        try:
            return fn()
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503) or i == tries - 1:
                raise
            wait = int(e.headers.get("Retry-After") or 0) if str(e.headers.get("Retry-After") or "").isdigit() else 0
            log(f"  host busy ({e.code}), waiting {max(wait, 30 * (i + 1))}s")
            time.sleep(min(max(wait, 30 * (i + 1)), 180))
        except (urllib.error.URLError, OSError, TimeoutError):
            if i == tries - 1:
                raise
            time.sleep(5 * (i + 1))


def get_json(url):
    req = urllib.request.Request(url, headers=UA)

    def go():
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    return retry(go)


def strip_html(s):
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s or "", flags=re.S)
    s = re.sub(r"<br\s*/?>|</p>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", s)).strip()


# ---------------------------------------------------------------- state

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"games": {}, "news": {}, "badges": {}}


def save_state(state):
    cutoff = (now() - dt.timedelta(days=14)).isoformat()
    for k in ("games", "news"):
        state[k] = {i: v for i, v in state[k].items() if v.get("seen", "") >= cutoff}
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)


# ---------------------------------------------------------------- ESPN: games

def finished_games():
    today = now()
    seen = set()
    for delta in (2, 1, 0):
        day = (today - dt.timedelta(days=delta)).strftime("%Y%m%d")
        for e in get_json(f"{ESPN}/scoreboard?dates={day}").get("events", []):
            if e["id"] in seen:
                continue
            seen.add(e["id"])
            comp = e["competitions"][0]
            if comp["status"]["type"].get("completed") and e["season"].get("type") not in SKIP_SEASON_TYPES:
                yield e


def player_lines(box_team):
    stats = box_team["statistics"][0]
    names = stats["names"]
    out = []
    for a in stats["athletes"]:
        if a.get("didNotPlay") or not a.get("stats"):
            continue
        s = dict(zip(names, a["stats"]))
        out.append({"player": a["athlete"]["displayName"], "starter": a.get("starter", False), **s})
    out.sort(key=lambda p: int(p.get("PTS") or 0), reverse=True)
    return out


def game_facts(event):
    s = get_json(f"{ESPN}/summary?event={event['id']}")
    comp = s["header"]["competitions"][0]
    teams = []
    for c in comp["competitors"]:
        t = c["team"]
        teams.append({
            "espn_id": t["id"],
            "name_en": t["displayName"],
            "name_gr": greek(t["id"], t["displayName"]),
            "city_gr": TEAMS.get(t["id"], ("", t["location"]))[1],
            "home_away": c["homeAway"],
            "score": c.get("score"),
            "winner": c.get("winner", False),
            "record": (c.get("record") or [{}])[0].get("summary") if c.get("record") else None,
            "quarters": [l.get("displayValue") for l in c.get("linescores", [])],
        })
    box = {}
    lines = {}
    for bt in s.get("boxscore", {}).get("players", []):
        name = greek(bt["team"]["id"], bt["team"]["displayName"])
        box[name] = player_lines(bt)[:8]
        lines[bt["team"]["id"]] = [{"name": p["player"], "pts": int(p.get("PTS") or 0),
                                    "threes": int(str(p.get("3PT") or "0").split("-")[0] or 0)}
                                   for p in player_lines(bt)]
    for t in teams:
        t["players"] = lines.get(t["espn_id"], [])
    team_stats = {}
    for bt in s.get("boxscore", {}).get("teams", []):
        team_stats[greek(bt["team"]["id"], bt["team"]["displayName"])] = {
            st["label"]: st["displayValue"] for st in bt.get("statistics", [])}
    art = s.get("article") or {}
    return {
        "type": "game",
        "competition": "NBA " + ({2: "κανονική περίοδος", 3: "playoffs", 5: "play-in"}
                                 .get(event["season"].get("type"), "")),
        "date_utc": event["date"],
        "venue": (s.get("gameInfo", {}).get("venue") or {}).get("fullName"),
        "status": comp["status"]["type"].get("detail"),
        "teams": teams,
        "box_score_top_players": box,
        "team_stats": team_stats,
        "recap_en": strip_html(art.get("story", ""))[:9000],
    }, bool(art.get("story"))


# ---------------------------------------------------------------- ESPN: news

def news_items():
    for a in get_json(f"{ESPN}/news?limit=40").get("articles", []):
        if a.get("type") not in ("HeadlineNews", "Story"):
            continue
        href = a.get("links", {}).get("api", {}).get("self", {}).get("href", "")
        if "/sports/news/" not in href:
            continue
        yield a


def news_facts(item):
    full = get_json(ESPN_CONTENT + str(item["id"]))["headlines"][0]
    team_ids = [str(c.get("teamId") or c.get("team", {}).get("id"))
                for c in full.get("categories", []) if c.get("type") == "team"]
    return {
        "type": "news",
        "published_utc": item.get("published"),
        "headline_en": full.get("headline"),
        "description_en": full.get("description"),
        "teams_gr": [greek(t) for t in team_ids if greek(t)],
        "story_en": strip_html(full.get("story", ""))[:9000],
    }, (team_ids[0] if team_ids else None)


# ---------------------------------------------------------------- Claude

STYLE = """Είσαι συντάκτης του ελληνικού site μπάσκετ totalbasket.gr και γράφεις για το NBA και τα ευρωπαϊκά πρωταθλήματα.

Κανόνες:
- Γράφεις ΠΡΩΤΟΤΥΠΟ άρθρο στα ελληνικά, με δικά σου λόγια. ΔΕΝ μεταφράζεις παράγραφο-παράγραφο το ξένο κείμενο (αγγλικό, ιταλικό, ισπανικό ή γαλλικό).
- Χρησιμοποιείς ΜΟΝΟ γεγονότα, αριθμούς και δηλώσεις που υπάρχουν στα δεδομένα. Δεν εφευρίσκεις τίποτα.
- Για στατιστικά παικτών, αν διαφέρει το recap από το box score, ισχύει το box score.
- Δηλώσεις προπονητών/παικτών: μεταφράζεις στα ελληνικά, μέσα σε «εισαγωγικά», με σαφή απόδοση (ποιος το είπε). Διάλεξε τις 1-3 πιο ενδιαφέρουσες.
- Ονόματα παικτών/προπονητών με ελληνικούς χαρακτήρες όπως τα γράφουν τα ελληνικά αθλητικά site (π.χ. Λεμπρόν Τζέιμς, Νίκολα Γιόκιτς, Βίκτορ Ουεμπανιάμα, Σάι Γκίλτζιους-Αλεξάντερ, Γιάννης Αντετοκούνμπο).
- NBA ομάδες με το ελληνικό τους παρατσούκλι όπως δίνεται στα δεδομένα (Λέικερς, Σέλτικς, Νικς ...). Εναλλακτικά για ποικιλία η πόλη (π.χ. «το Λος Άντζελες», «η Βοστώνη»).
- Ευρωπαϊκές ομάδες όπως τις γράφει ο ελληνικός αθλητικός τύπος (π.χ. Ρεάλ Μαδρίτης, Μπαρτσελόνα, Μπασκόνια, Βαλένθια, Μάλαγα, Βίρτους Μπολόνια, Αρμάνι Μιλάνο, Νάπολι, Μάξιμα Ρόμα, Παρί, Βιλερμπάν, Μονακό, Λε Μαν).
- Αν συμμετέχει Έλληνας παίκτης ή προπονητής, τον αναδεικνύεις.
- Ύφος ζωντανό, δημοσιογραφικό, όπως ένα ελληνικό αθλητικό site. Όροι όπως triple-double, double-double, rookie, clutch μένουν στα αγγλικά.
- Μορφή κειμένου: 4-6 παράγραφοι, HTML μόνο με <p class="wp-block-paragraph">, <strong> (λίγο, για τα πιο σημαντικά) και <blockquote class="wp-block-quote"><p>...</p></blockquote> αν θες για μία δήλωση. Τίποτα άλλο.
- Τίτλος: σύντομος, πιασάρικος, ελληνικός, χωρίς τελεία, χωρίς emoji. Μπορεί να έχει δήλωση σε «» ή θαυμαστικό όπως ο ελληνικός αθλητικός τύπος.
- Μην αναφέρεις ESPN, AP ή άλλο μέσο ως πηγή του κειμένου.
- Αν το κείμενο της πηγής είναι πολύ σύντομο, γράψε σύντομη είδηση (2-3 παράγραφοι) μόνο με όσα υπάρχουν· μην «φουσκώνεις».
- Αν ένα όνομα υπάρχει ήδη γραμμένο στους τίτλους του "already_on_site", χρησιμοποίησε ΑΚΡΙΒΩΣ την ίδια ελληνική γραφή.
- Τίτλος και κείμενο ΜΟΝΟ με ελληνικούς χαρακτήρες στα ονόματα (ποτέ μισό ελληνικά μισό λατινικά, π.χ. «Εμπίντ» και όχι «Εμπίid»).
- photo_person: αν το άρθρο αφορά κυρίως ΕΝΑ πρόσωπο (παίκτη/προπονητή/στέλεχος), το πλήρες όνομά του στα ΑΓΓΛΙΚΑ (π.χ. "Joel Embiid"), αλλιώς "".
- photo_people: τα πλήρη ονόματα στα ΑΓΓΛΙΚΑ (όπως στη Wikipedia) των 1-3 πιο σημαντικών προσώπων του άρθρου, το σημαντικότερο πρώτο (για τη φωτογραφία).
- main_team: η ομάδα που αφορά κυρίως το άρθρο, με το επίσημο λατινικό της όνομα (π.χ. "Real Madrid Baloncesto", "Olimpia Milano", "Paris Basketball"), αλλιώς "".
- Η ομάδα της Stoiximan GBL «Δόξα Λευκάδας» γράφεται ΠΑΝΤΑ με το χορηγικό της όνομα «Δόξα Λευκάδας Elabet» (γενική: «της Δόξας Λευκάδας Elabet»), στον τίτλο, στον υπότιτλο, στο tagline, στη meta description και στο κείμενο. Ποτέ μόνο «Λευκάδα», «Λευκάδας» ή «Δόξα» για την ομάδα.
- importance: 1-10 πόσο σημαντικό/ελκυστικό είναι για Έλληνα αναγνώστη (σούπερ σταρ, Έλληνες παίκτες, μεγάλες μεταγραφές = υψηλά).
- excerpt: ο υπότιτλος/περίληψη, 1-2 προτάσεις με το βασικό γεγονός.
- seo_title: ο τίτλος για τη Google (Yoast), 45-60 χαρακτήρες, ΔΙΑΦΟΡΕΤΙΚΟΣ από τον "title": περιγραφικός και όχι πιασάρικος,
  με το πλήρες όνομα του κύριου προσώπου/ομάδας και τη διοργάνωση μπροστά (π.χ. «Άρης: Στο μεταγραφικό ραντάρ ο Ίνοκ Τσικς για το EuroCup»).
- tagline: μία σύντομη πρόταση (έως 120 χαρακτήρες) που μπαίνει κάτω από τον τίτλο· δίνει μια ΝΕΑ πληροφορία ή γωνία που δεν
  υπάρχει ούτε στον τίτλο ούτε στο excerpt (π.χ. ένα στοιχείο, αριθμό ή συνέπεια).
- meta_description: για τη Google, 130-155 χαρακτήρες, με τα κύρια ονόματα (πρόσωπο, ομάδα, διοργάνωση) και το γεγονός, φυσικά γραμμένο·
  ΔΙΑΦΟΡΕΤΙΚΗ διατύπωση από title, seo_title, tagline και excerpt (καμία από αυτές δεν αντιγράφει άλλη).
- tags: 3-6 ετικέτες στα ελληνικά όπως τις γράφει ο ελληνικός τύπος: τα πλήρη ονόματα των κύριων προσώπων (π.χ. «Γιάννης Αντετοκούνμπο»), οι ομάδες (π.χ. «Παναθηναϊκός», «Λέικερς») και η διοργάνωση αν ταιριάζει. Όχι γενικές λέξεις (π.χ. «μπάσκετ», «νίκη»).

Απαντάς ΜΟΝΟ με ένα JSON αντικείμενο, χωρίς τίποτα άλλο:
{"publish": true, "reason": "", "title": "...", "excerpt": "1-2 προτάσεις", "content": "<p ...>...</p>", "people": ["ελληνικά ονόματα των 1-4 κύριων προσώπων"], "photo_person": "", "photo_people": [], "seo_title": "", "tagline": "", "meta_description": "", "tags": [], "main_team": "", "importance": 5}"""

STATS_NOTE = """
Τα δεκάλεπτα και οι γραμμές στατιστικών των ομάδων προστίθενται ΑΥΤΟΜΑΤΑ στο τέλος· μην τα γράψεις εσύ ως λίστα.
Δώσε επιπλέον στο JSON:
"names_gr": {"<όνομα όπως στα δεδομένα>": "<ελληνικό ΕΠΩΝΥΜΟ>"} για ΟΛΟΥΣ τους παίκτες που αγωνίστηκαν και τους προπονητές,
"teams_gr": {"<όνομα ομάδας όπως στα δεδομένα>": "<ελληνικό όνομα ομάδας όπως το γράφει ο ελληνικός τύπος>"}."""

GAME_TASK = """Γράψε το άρθρο για τον αγώνα. Στην αρχή το τελικό σκορ και ο πρωταγωνιστής, μετά η εξέλιξη (περίοδοι, κρίσιμο σημείο),
οι κορυφαίοι και των δύο ομάδων με αριθμούς, οι δηλώσεις αν υπάρχουν στο recap, και τα ρεκόρ των ομάδων. Το publish είναι πάντα true.""" + STATS_NOTE

EURO_GAME_TASK = """Γράψε το άρθρο για τον αγώνα ({comp}). Τίτλος στο ύφος των ελληνικών site, π.χ. «Γηπεδούχος – Φιλοξενούμενη 85-80: ...»
(πρώτα η γηπεδούχος). Στην αρχή το τελικό σκορ και ο πρωταγωνιστής, μετά η εξέλιξη με βάση τα δεκάλεπτα (ποια ομάδα προηγήθηκε,
πού κρίθηκε), οι κορυφαίοι και των δύο ομάδων με αριθμούς (πόντοι, ριμπάουντ, ασίστ, PIR). Δεν υπάρχουν δηλώσεις στα δεδομένα:
ΜΗΝ γράψεις δηλώσεις. 3-5 παράγραφοι. Το publish είναι πάντα true.""" + STATS_NOTE


STANDINGS_TASK = """Γράψε άρθρο για τη βαθμολογία της {comp} μετά τους αγώνες της βραδιάς ({round}η αγωνιστική· η αγωνιστική μπορεί
να μην έχει ολοκληρωθεί, τότε γράψε «μετά τα πρώτα/τα χθεσινά παιχνίδια της Χης αγωνιστικής»). Τίτλος στο ύφος των ελληνικών site,
π.χ. «Η βαθμολογία της EuroLeague μετά τη νίκη του Παναθηναϊκού επί της Αρμάνι» (αν έπαιξε ελληνική ομάδα, εκείνη πρώτα).
2-3 σύντομες παράγραφοι: τα αποτελέσματα της βραδιάς, πού βρίσκονται οι ελληνικές ομάδες και ποιοι είναι στην κορυφή / στις
θέσεις που προκρίνονται. Μόνο αριθμοί από τα δεδομένα. Ο πίνακας της βαθμολογίας προστίθεται ΑΥΤΟΜΑΤΑ στο τέλος· μην τον γράψεις.
Τα ονόματα των ομάδων είναι ήδη στα ελληνικά στα δεδομένα: γράψε τα ακριβώς έτσι. Ομίλους με το γράμμα τους («Όμιλος Δ», «στον Δ' όμιλο»).
ΜΗΝ αναφέρεις προπονητές ή παίκτες: δεν υπάρχουν στα δεδομένα. Το publish είναι πάντα true."""

TEAM_NAMES = """Δώσε το ελληνικό όνομα κάθε ομάδας μπάσκετ όπως το γράφει ο ελληνικός αθλητικός τύπος (π.χ. "Panathinaikos AKTOR Athens":
"Παναθηναϊκός", "Armani Olimpia Milan": "Αρμάνι Μιλάνο", "Real Madrid": "Ρεάλ Μαδρίτης", "Aris Thessaloniki": "Άρης",
"Bahcesehir College Istanbul": "Μπαχτσεσεχίρ", "Maxima Roma": "Μάξιμα Ρόμα", "Roma Basketball": "Ρόμα"). Σύντομα, με σωστό τονισμό,
δύο διαφορετικές ομάδες ΠΟΤΕ με το ίδιο όνομα, χωρίς χορηγικά ονόματα (εξαίρεση: η Doxa Lefkada = «Δόξα Λευκάδας Elabet»), μόνο ελληνικοί χαρακτήρες.
Απαντάς ΜΟΝΟ JSON: {{"<όνομα>": "<ελληνικά>", ...}}

ΟΜΑΔΕΣ:
{names}"""


# Επίσημο όνομα (χορηγικό) της ομάδας της Stoiximan GBL, user 07/12/2026: «Δόξα Λευκάδας Elabet» παντού.
DOXA = "Δόξα Λευκάδας Elabet"
_DOXA_RE = re.compile(r"(?<![\w])(Δόξα|Δόξας|Δοξα|Δοξας|ΔΟΞΑ|ΔΟΞΑΣ)(\s+(?:Λευκάδας|Λευκαδας|ΛΕΥΚΑΔΑΣ))(?!\s+(?i:elabet))", re.I)
_DOXA_LAT = re.compile(r"\bDoxa(?:\s+Lefkada(?:s)?)?(?:\s+B\.?C\.?)?\b(?!\s+Elabet)", re.I)


def fix_club_names(text):
    """«Δόξα Λευκάδας» -> «Δόξα Λευκάδας Elabet» (also genitive «Δόξας Λευκάδας»); never doubled."""
    if not isinstance(text, str) or not text:
        return text
    return _DOXA_RE.sub(lambda m: m.group(1) + m.group(2) + " Elabet", text)


# «της Λευκάδας» / «η Λευκάδα» για την ομάδα, χωρίς «Δόξα»: 14/12/2026 ο τίτλος της κάρτας Instagram έλεγε «ήττα της
# Λευκάδας» ενώ το κείμενο «Δόξας Λευκάδας Elabet». Ισχύει μόνο όταν το άρθρο έχει ήδη το πλήρες όνομα της ομάδας
# (αλλιώς μπορεί να είναι το νησί) και μόνο στα πεδία που φαίνονται σε κάρτες / Google.
_DOXA_FULL = re.compile(r"Δόξας?\s+Λευκάδας\s+Elabet", re.I)
_DOXA_SHORT = re.compile(r"(?<![\w])(της|τη|την|η)\s+Λευκάδας?(?![\w])", re.I)


def fix_club_short_names(art):
    if not any(isinstance(art.get(k), str) and _DOXA_FULL.search(art[k]) for k in ("title", "excerpt", "content")):
        return art
    sub = lambda m: m.group(0).split()[0] + (" Δόξας" if m.group(1).lower() == "της" else " Δόξα") + " Λευκάδας Elabet"
    for k in ("title", "excerpt", "tagline", "meta_description", "seo_title"):
        if isinstance(art.get(k), str):
            art[k] = _DOXA_SHORT.sub(sub, art[k])
    return art


def fix_art_names(art):
    for k in ("title", "excerpt", "content", "tagline", "meta_description", "seo_title"):
        if k in art:
            art[k] = fix_club_names(art[k])
    for k in ("tags", "people", "_teams"):
        if isinstance(art.get(k), list):
            art[k] = [fix_club_names(t) for t in art[k]]
    return fix_club_short_names(art)


def greek_team_names(names, cache):
    """Greek club names, asked once per club and kept in state.json."""
    for n in names:
        if re.search(r"(?i)doxa\s+lefkad", n or ""):
            cache[n] = DOXA
    missing = [n for n in dict.fromkeys(names) if n not in cache]
    if missing:
        got = _claude(TEAM_NAMES.format(names="\n".join(missing)), MODEL)
        cache.update({n: got[n] for n in missing if isinstance(got.get(n), str) and not MIXED_SCRIPT.search(got[n])})
    return {n: fix_club_names(cache.get(n, n)) for n in names}


def stats_block(facts, art, team_name=lambda t: t["name_gr"]):
    """Quarter-by-quarter score and each team's points line, numbers straight from the data."""
    names = art.get("names_gr") or {}
    side = {}
    for t in facts["teams"]:
        side[t["home_away"]] = {
            "team": team_name(t),
            "coach": boxscore.greek(names, t["coach"]) if t.get("coach") else None,
            "partials": t["quarters"],
            "players": [{**p, "name": boxscore.greek(names, p["name"])} for p in t.get("players", [])],
        }
    if not side["home"]["players"] or not side["away"]["players"]:
        return ""
    return boxscore.block(side["home"], side["away"])

LEAGUE_TASK = """Η είδηση αφορά το {about}. Αξιολόγησέ την. Βάλε publish=false (με reason) αν: δεν αφορά την πρώτη κατηγορία
αυτού του πρωταθλήματος (π.χ. Serie A2, LEB Oro, Élite 2, γυναικείο, εφηβικό), αν είναι live/ενδιάμεσο σκορ, διαφήμιση, τηλεοπτικό πρόγραμμα,
γνώμη/ανάλυση χωρίς είδηση, ή πολύ ασήμαντο. Βάλε publish=true για αποτελέσματα με ουσία, δηλώσεις, μεταγραφές, τραυματισμούς,
απολύσεις/προσλήψεις προπονητών, τιμωρίες, οικονομικά θέματα συλλόγων και ειδήσεις για Έλληνες παίκτες/προπονητές.
ΣΗΜΑΝΤΙΚΟ: στο "already_on_site" είναι οι τίτλοι που υπάρχουν ήδη στο site. Βάλε publish=false αν η είδηση καλύπτει το ίδιο θέμα
(π.χ. το ίδιο αποτέλεσμα αγώνα, την ίδια μεταγραφή). Αν υπάρχει ήδη άρθρο με δηλώσεις του ίδιου προσώπου από τις τελευταίες
ημέρες (π.χ. ίδια συνέντευξη με άλλη γωνία), βάλε επίσης publish=false· μία συνέντευξη = ένα άρθρο."""

NEWS_TASK = """Αξιολόγησε την είδηση. Βάλε publish=false (με reason) αν είναι: fantasy/στοιχηματική ανάλυση, λίστα/ranking/γνώμη αρθρογράφου,
βίντεο χωρίς ουσία, θέμα εκτός NBA, ή κάτι πολύ ασήμαντο. Βάλε publish=true για δηλώσεις προπονητών/παικτών, τραυματισμούς, μεταγραφές/ανταλλαγές/
συμβόλαια/απολύσεις, ρεκόρ, τιμωρίες και κάθε είδηση με ειδησεογραφική αξία, και γράψε το άρθρο.
ΣΗΜΑΝΤΙΚΟ: στο "already_on_site" είναι οι τίτλοι που υπάρχουν ήδη στο site. Βάλε publish=false αν η είδηση καλύπτει το ίδιο θέμα
(π.χ. είναι ουσιαστικά αποτέλεσμα/περίληψη αγώνα που ήδη υπάρχει, ή roundup αποτελεσμάτων). Δηλώσεις μετά από αγώνα με δικό τους θέμα επιτρέπονται."""


class AuthError(Exception):
    """Claude or WordPress rejected our key: stop the run, don't burn the item's attempts."""


class QuotaError(AuthError):
    """Claude usage limit reached: stop quietly, the next hourly run tries again."""


MIXED_SCRIPT = re.compile(r"[\u0370-\u03ff\u1f00-\u1fff][A-Za-z]|[A-Za-z][\u0370-\u03ff\u1f00-\u1fff]")


def ask_claude(task, facts):
    for attempt in range(2):
        art = _ask_claude(task, facts, retry_note=attempt > 0)
        if not art.get("publish") or not MIXED_SCRIPT.search(art["title"] + art.get("excerpt", "")):
            return art
        log("  mixed Greek/Latin title, rewriting:", art["title"])
    raise RuntimeError("title keeps mixing Greek and Latin letters")


def _claude(prompt, model):
    r = subprocess.run(
        claude_cmd(model),
        input=prompt, capture_output=True, text=True, timeout=600)
    if '"api_error_status":429' in r.stdout or "hit your" in r.stdout.lower():
        msg = re.search(r'"result":"([^"]*)"', r.stdout)
        raise QuotaError(f"Claude usage limit: {msg.group(1) if msg else 'rate limited'}")
    if '"api_error_status":401' in r.stdout or "Failed to authenticate" in r.stdout:
        raise AuthError("Claude token rejected - set CLAUDE_CODE_OAUTH_TOKEN again")
    if r.returncode != 0:
        raise RuntimeError(f"claude failed: {r.stderr[-800:] or r.stdout[-800:]}")
    text = json.loads(r.stdout).get("result", "")
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise RuntimeError(f"no JSON in answer: {text[:300]}")
    return json.loads(m.group(0))


TRIAGE = """Είσαι αρχισυντάκτης του ελληνικού site μπάσκετ totalbasket.gr. Θέμα της ενότητας: {about}. {note}
Αποφάσισε ΜΟΝΟ από τίτλο και περίληψη αν αξίζει άρθρο. ΟΧΙ για: fantasy/στοίχημα, λίστες/rankings, γνώμη χωρίς είδηση,
live/ενδιάμεσα σκορ, τηλεοπτικό πρόγραμμα, κατώτερες κατηγορίες/γυναικείο/εφηβικό, πολύ ασήμαντα, ή θέμα που ήδη υπάρχει
στους τίτλους "already_on_site" (ίδιο αποτέλεσμα, ίδια μεταγραφή, ίδια συνέντευξη). ΝΑΙ για δηλώσεις, τραυματισμούς,
μεταγραφές/συμβόλαια/απολύσεις, ρεκόρ, τιμωρίες, ειδήσεις για Έλληνες.
Απαντάς ΜΟΝΟ JSON: {{"publish": true/false, "reason": "σύντομα"}}

ΔΕΔΟΜΕΝΑ:
{data}"""


AUTO_TRIAGE = """Είσαι αρχισυντάκτης του ελληνικού site μπάσκετ totalbasket.gr. Η είδηση έρχεται από site που γράφει για όλο το μπάσκετ.
Αποφάσισε ΜΟΝΟ από τίτλο (και περίληψη αν υπάρχει) αν αξίζει άρθρο και σε ποια ενότητα ανήκει.
Ενότητες ("league"): {leagues}
{rules}
ΟΧΙ (publish=false) για: ενότητα εκτός λίστας (π.χ. NCAA, γυναικείο, εφηβικό, Elite League, κατώτερες κατηγορίες, ξένες εθνικές
χωρίς Έλληνα), fantasy/στοίχημα, λίστες/rankings, γνώμη χωρίς είδηση, live/ενδιάμεσα σκορ, τηλεοπτικό πρόγραμμα, βίντεο χωρίς
είδηση, πολύ ασήμαντα, ή θέμα που ήδη υπάρχει στους τίτλους "already_on_site" (ίδιο αποτέλεσμα, ίδια μεταγραφή, ίδια συνέντευξη/δήλωση).
ΝΑΙ για δηλώσεις, τραυματισμούς, μεταγραφές/συμβόλαια/απολύσεις, ρεκόρ, τιμωρίες, οικονομικά συλλόγων, ειδήσεις για Έλληνες.
Απαντάς ΜΟΝΟ JSON: {{"publish": true/false, "league": "κωδικός ενότητας ή \"\"", "reason": "σύντομα"}}

ΔΕΔΟΜΕΝΑ:
{data}"""

GREEK_SOURCE_NOTE = """ΠΗΓΗ ΣΤΑ ΕΛΛΗΝΙΚΑ: το κείμενο είναι από άλλο ελληνικό site. Ξαναγράψε το άρθρο ΟΛΟΚΛΗΡΟ με δικά σου λόγια: άλλη εισαγωγή,
άλλη σειρά και δομή παραγράφων, δικός σου τίτλος. Καμία πρόταση ή χαρακτηριστική φράση αυτούσια από την πηγή (μόνο οι δηλώσεις
προσώπων μένουν ίδιες μέσα σε «»). Μην αντιγράφεις τον τίτλο της πηγής.
ΑΠΑΓΟΡΕΥΕΤΑΙ (κανόνας χρήστη 01/12): αν το άρθρο είναι συνέντευξη/δηλώσεις που πήρε το ίδιο το {source} (π.χ. «μίλησε στο {source}», ερωταπαντήσεις), ή ρεπορτάζ/αποκλειστική είδηση δημοσιογράφου του {source} (υπογραφή συντάκτη, «πληροφορίες του {source}», scoop, π.χ. ο Πετρίδης), γύρνα {{"publish": false, "reason": "source interview"}}."""

SOURCE_NAMES = {"sdna": "SDNA", "sportfm": "bwinΣΠΟΡ FM", "basketnews": "BasketNews"}

# user (01/12/2026): never publish exclusive interviews done by sdna / sport-fm / basketnews (legal risk)
INTERVIEW_RE = re.compile(
    r"συνέντευξ|συνεντευξ|μίλησε στο|μιλησε στο|μίλησε στον|μίλησε στην|μιλά στο|μιλά στον|μιλά στην|"
    r"μιλάει στο|μιλάει στον|μιλάει στην|αποκλειστικά στο|αποκλειστικά στον|αποκλειστική δήλωση|"
    r"στο «?(?:sdna|sport-?fm|bwin)|interview|exclusive|q&a|q & a|sits down with|speaks to basketnews|told basketnews|"
    r"in an interview|talks to basketnews|speaking to basketnews", re.I)
INTERVIEW_SOURCES = ("sdna", "sportfm", "basketnews")
# user (01/12/2026): also no own reportage / scoops by these sites' journalists (e.g. Πετρίδης)
SCOOP_RE = re.compile(
    r"πετρίδ|petrid|ρεπορτάζ|ρεπόρτερ|reporter|σύμφωνα με πληροφορίες (?:του|της|των) ?(?:sdna|sport-?fm|bwin|basketnews)|"
    r"(?:αποκαλύπτει|αποκάλυψε|πληροφορείται|έμαθε|μαθαίνει|ενημερώθηκε)[^.]{0,40}(?:το |ο )?(?:sdna|sport-?fm|basketnews)|"
    r"(?:sdna|sport-?fm|basketnews)[^.]{0,30}(?:αποκαλύπτει|αποκάλυψε|πληροφορείται|έμαθε|μαθαίνει)|"
    r"reports? (?:to|for|by) basketnews|basketnews (?:has learned|reports|understands|can reveal)|"
    r"learned by basketnews|according to basketnews", re.I)

def is_source_interview(feed, item):
    """True when a sdna / sport-fm / basketnews item is (or looks like) their own interview."""
    if feed["key"] not in INTERVIEW_SOURCES:
        return False
    hay = " ".join([item.get("title") or "", item.get("summary") or "", " ".join(item.get("cats") or []),
                    str(item.get("link") or item.get("url") or ""), (item.get("story") or "")[:600]])
    return bool(INTERVIEW_RE.search(hay) or SCOOP_RE.search(hay))


AUTO_RULES = """Κανόνας ενότητας: ελληνική ομάδα σε ευρωπαϊκό αγώνα -> η ευρωπαϊκή διοργάνωση (el/ec/bcl)· ελληνική ομάδα στο πρωτάθλημα,
μεταγραφές/δηλώσεις/τραυματισμοί ελληνικής ομάδας χωρίς συγκεκριμένη διοργάνωση -> el αν η ομάδα παίζει EuroLeague
(Ολυμπιακός, Παναθηναϊκός), ec αν παίζει EuroCup, αλλιώς gbl· Εθνική Ελλάδας -> national· ξένες ομάδες EuroLeague -> el.
Προπονητές, παίκτες και παράγοντες ελληνικών ομάδων (π.χ. Αταμάν = Παναθηναϊκός, Μπαρτζώκας = Ολυμπιακός) ανήκουν στην ενότητα
της ομάδας τους, ακόμα κι όταν η είδηση αφορά κόντρα ή δηλώσεις με ξένη ομοσπονδία/εθνική. Για ξένους παίκτες ή προπονητές
EuroLeague/EuroCup ισχύει το ίδιο (π.χ. δηλώσεις στην εθνική τους -> el/ec)."""

LEAGUE_CHECK = """ΕΝΟΤΗΤΑ: η είδηση μπήκε προσωρινά στην ενότητα "{league}". Με βάση ΟΛΟ το κείμενο έλεγξε αν είναι σωστή και δώσε στο JSON
"league": τον σωστό κωδικό από: {leagues}
{rules}"""

GREEK_BIG = re.compile(r"\b(παναθηναικ\w*|ολυμπιακ\w*|παοκ|αρης?|αεκ|panathinaikos|olympiacos|olympiakos|paok|aris|aek)\b")


def big_greek(art):
    """User (28/11/2026): stories about Panathinaikos, Olympiacos, PAOK, Aris or AEK -> TOP + 2ndTOP, the rest 3rdTOP."""
    # not the tags: an NBA story that only mentions a PAOK offer must stay 3rdTOP (Porter, 28/11)
    text = " ".join([art.get("title", ""), art.get("main_team", "")]
                    + [t for t in (art.get("greek_clubs") or []) if isinstance(t, str)])
    return bool(GREEK_BIG.search(_norm(text)))


GREEK_LATIN = dict(zip("αβγδεζηθικλμνξοπρσςτυφχψωάέήίόύώϊϋΐΰ",
                       ["a", "v", "g", "d", "e", "z", "i", "th", "i", "k", "l", "m", "n", "x", "o", "p", "r", "s", "s",
                        "t", "y", "f", "ch", "ps", "o", "a", "e", "i", "i", "o", "y", "o", "i", "y", "i", "y"]))


def photo_name(art):
    """Our own file name for a source photo: totalbasket-<headline in latin>-<date>."""
    words = "".join(GREEK_LATIN.get(c, c) for c in art["title"].lower())
    words = re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFD", words).encode("ascii", "ignore").decode()).strip("-")
    return f"totalbasket-{words[:60].rstrip('-')}-{now():%Y%m%d-%H%M}"


def source_photo(link):
    """The source article's photo -> our 16:9 featured image file, or None (then the normal image chain)."""
    from PIL import Image
    import io
    try:
        raw = sources.page_photo(link)
        if not raw:
            return None
        mark = sources.photo_mark(raw, link)
        if mark:
            log("  source photo not used,", mark)
            return None
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        if img.width < 600:
            log("  source photo too small:", img.size)
            return None
        return card.photo_card(tempfile.mktemp(suffix=".jpg"), img)
    except Exception as ex:
        log("  source photo failed:", ex)
        return None


def league_list():
    return "; ".join(f"{k} = {LEAGUES[k]['about']}" for k in sources.AUTO_LEAGUES)


def auto_triage(headline, summary, on_site, hint=""):
    """For feeds covering every competition: worth an article? and which league (one of sources.AUTO_LEAGUES)."""
    leagues = league_list()
    data = {"headline": headline, "summary": (summary or "")[:700], "already_on_site": on_site[:300]}
    if hint:
        data["source_section"] = hint
    return _claude(AUTO_TRIAGE.format(leagues=leagues, rules=AUTO_RULES, data=json.dumps(data, ensure_ascii=False, indent=1)), TRIAGE_MODEL)


def triage(about, headline, summary, on_site, note=""):
    """Cheap first pass on headline + summary, so the expensive writer only sees likely articles."""
    data = json.dumps({"headline": headline, "summary": (summary or "")[:700],
                       "already_on_site": on_site[:300]}, ensure_ascii=False, indent=1)
    return _claude(TRIAGE.format(about=about, note=note, data=data), TRIAGE_MODEL)


def _ask_claude(task, facts, retry_note=False):
    prompt = f"{STYLE}\n\n{task}\n\nΔΕΔΟΜΕΝΑ (JSON):\n{json.dumps(facts, ensure_ascii=False, indent=1)}"
    if retry_note:
        prompt += "\n\nΠΡΟΣΟΧΗ: η προηγούμενη απάντηση είχε λέξη με ανακατεμένα ελληνικά και λατινικά γράμματα. Γράψ' τα όλα σωστά."
    art = _claude(prompt, MODEL)
    if art.get("publish") and not (art.get("title") and art.get("content")):
        raise RuntimeError("answer missing title/content")
    return art


# ---------------------------------------------------------------- WordPress

WRITE_GAP = 4          # seconds between WordPress writes
_last_write = 0.0


def wp(method, path, data=None, headers=None, raw=None):
    auth = base64.b64encode(f'{os.environ["WP_USER"]}:{os.environ["WP_APP_PASSWORD"]}'.encode()).decode()
    h = {"Authorization": "Basic " + auth, **UA, **(headers or {})}
    body = raw
    if data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{WP_URL}/wp-json/wp/v2/{path}", data=body, headers=h, method=method)
    global _last_write
    if method != "GET":                 # pace writes: Hostinger rate-limits bursts from one address
        time.sleep(max(0.0, _last_write + WRITE_GAP - time.time()))
        _last_write = time.time()

    def go():
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    try:
        return retry(go)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise AuthError(f"WordPress rejected WP_USER / WP_APP_PASSWORD ({method} {path})")
        raise RuntimeError(f"WordPress {method} {path}: {e.code} {e.read()[:400]!r}")


_tag_cache = {}


def find_tags(names, base_tag=NBA_TAG, create=()):
    """Tags by name: an existing tag of the same name (ignoring case and accents) is reused; names in
    `create` (the writer's own tags: people, teams) get a new tag when the site has none (user, 17/11/2026:
    every article with correct tags)."""
    ids = [base_tag]
    for n in names:
        n = re.sub(r"\s+", " ", (n or "").strip())
        if not n or len(n) < 3:
            continue
        if n not in _tag_cache:
            res = get_json(f"{WP_URL}/wp-json/wp/v2/tags?search={urllib.parse.quote(n)}&_fields=id,name&per_page=20")
            _tag_cache[n] = next((t["id"] for t in res if _norm(html.unescape(t["name"])) == _norm(n)), None)
            if not _tag_cache[n] and n in create and not DRY_RUN:
                try:
                    _tag_cache[n] = wp("POST", "tags", {"name": n})["id"]
                except Exception as ex:
                    log("  could not create tag", n, ex)
        if _tag_cache[n] and _tag_cache[n] not in ids:
            ids.append(_tag_cache[n])
    return ids


def publish(art, image_path, slug_hint, league="nba"):
    if DRY_RUN and art.get("_media_id"):
        log("  (dry run) would reuse library media", art["_media_id"])
        image_path = tempfile.mktemp(suffix=".jpg")
        open(image_path, "w").close()
    if DRY_RUN:
        os.makedirs(os.path.join(HERE, "out"), exist_ok=True)
        base = os.path.join(HERE, "out", slug_hint)
        with open(base + ".html", "w") as f:
            f.write(f"<h1>{html.escape(art['title'])}</h1><p><img src='{os.path.basename(image_path)}' width=600></p>"
                    f"<p><em>{html.escape(art.get('excerpt', ''))}</em></p>{art['content']}"
                    f"<p>tags: {html.escape(', '.join(art.get('people', [])))}</p>")
        os.replace(image_path, base + ".jpg")
        return {"id": "dry-run", "link": base + ".html"}
    if art.get("_media_id"):                    # an editor's photo already in the library
        media = {"id": art["_media_id"]}
    else:
        with open(image_path, "rb") as f:
            media = wp("POST", "media", raw=f.read(), headers={
                "Content-Type": "image/jpeg",
                "Content-Disposition": f'attachment; filename="{slug_hint}.jpg"'})
        wp("POST", f"media/{media['id']}", {"alt_text": art["title"], "caption": art.get("_caption", "")})
    fix_art_names(art)
    lg = LEAGUES[league]
    own = [t for t in (art.get("tags") or []) if isinstance(t, str)][:6]
    tags = find_tags(own + art.get("people", []) + art.get("_teams", []), lg["tag"], create=own)
    if art.get("_top_tags"):                   # Greek / basketnews feeds: by club (big_greek)
        tags += art["_top_tags"]
    elif league in ("el", "ec"):
        tags.append(euro_top_tag(league, art.get("_result_teams")))
    elif league != "nba" and int(art.get("importance") or 0) >= EUROPE_TOP_IMPORTANCE:
        tags.append(TAG_3RD_TOP)
    categories = lg["categories"]
    return wp("POST", "posts", {
        "title": art["title"], "content": art["content"], "excerpt": art.get("excerpt", ""),
        "status": WP_STATUS, "categories": categories, "tags": tags,
        "featured_media": media["id"],
        # mu-plugin tb-bot-meta.php: Foxiz tagline under the title + Yoast meta description
        # user (28/11/2026): SEO title, tagline and meta description each different (from the title and each other)
        "tb_bot_meta": {"tagline": _clip(art.get("tagline") or art.get("excerpt") or "", 160),
                        "metadesc": _clip(art.get("meta_description") or art.get("excerpt") or "", 160),
                        "seotitle": seo_title(art)}})


def seo_title(art):
    """Yoast title: the writer's seo_title if it really differs from the headline, else "" (Yoast default)."""
    t = _clip(art.get("seo_title") or "", 70)
    return t if t and _norm(t) != _norm(art["title"]) else ""


def _clip(text, n):
    """At most n characters, cut at a word boundary."""
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", text)).strip()
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0].rstrip(",;:–-") + "…"


# ---------------------------------------------------------------- main

def person_image(art, names=None):
    """Free-licence photo of the article's people (main person first) where a face is visible; adds the
    required credit line to the text. User (2026-10-28): always a photo with faces, never a text card."""
    if names is None:
        # an article about ONE person shows only that person (user, 2026-11-04: Patty Mills' interview got
        # Jokić, who is only mentioned in it); the other people are for articles about no one in particular
        names = [art["photo_person"]] if (art.get("photo_person") or "").strip() else list(art.get("photo_people") or [])
    best = None
    for name in list(dict.fromkeys(n.strip() for n in names if isinstance(n, str) and n.strip()))[:4]:
        try:
            found = photos.find(name, accept=lambda img: 0.16 <= (card.face_share(img) or 0) <= 0.5)
        except Exception as ex:
            log("  photo lookup failed:", name, ex)
            continue
        share = card.face_share(found[0]) if found else None
        if not found:
            log("  no free photo for", name)
        elif share is None or share < 0.16:
            log("  free photo without a clear face:", name)
        elif share <= 0.5:                  # widescreen crop keeps the whole head: take it
            return _with_credit(art, *found)
        elif not best or share < best[0]:
            best = (share, found)
    return _with_credit(art, *best[1]) if best else None


def top_scorers(facts):
    """Game's best scorers, winner's first: whose photo goes on the result article."""
    teams = sorted(facts["teams"], key=lambda t: not t.get("winner"))
    return [p["name"] for t in teams for p in sorted(t.get("players", []), key=lambda p: -p["pts"])[:2]]


def _with_credit(art, img, credit):
    """Free-licence photo -> featured image, plus the credit line the licence requires."""
    credit = re.sub(r"\s+", " ", credit)[:200]
    art["content"] = re.sub(r'\s*<p class="wp-block-paragraph"><em>Φωτογραφία:.*?</em></p>', "", art["content"])
    art["content"] += f'\n\n<p class="wp-block-paragraph"><em>Φωτογραφία: {html.escape(credit)}</em></p>'
    art["_caption"] = credit
    return card.photo_card(tempfile.mktemp(suffix=".jpg"), img)


def library_image(art, names, game_tipoff=None):
    """An editor's photo from the site's media library (same game / same person). Returns the marker
    "LIBRARY" and sets art["_media_id"] (publish() then reuses it), or None."""
    try:
        mid = library.game_photo(names, game_tipoff) if game_tipoff else library.news_photo(names)
    except Exception as ex:
        log("  library lookup failed:", ex)
        mid = None
    if mid:
        art["_media_id"] = mid
        log("  photo from the site's library:", mid)
        return "LIBRARY"
    return None


def club_photo(art, team, league):
    """Recent free-licence photo of a European club from Wikimedia Commons."""
    if not team or league == "nba":
        return None
    try:
        found = photos.team_photo(team, "EuroCup" if league == "ec" else "Euroleague" if league == "el" else "basketball")
    except Exception as ex:
        log("  club photo lookup failed:", team, ex)
        return None
    share = card.face_share(found[0]) if found else None
    if found and not (share and 0.16 <= share <= 0.6):
        log("  club photo without a clear, visible face:", team)
        return None
    return _with_credit(art, *found) if found else None


_espn_teams = None


def team_image(art, league):
    """White wallpaper with the club's logo; the league's name when no logo is found."""
    team = (art.get("main_team") or "").strip()
    url = None
    if league == "nba":
        global _espn_teams
        if _espn_teams is None:
            try:
                data = get_json(f"{ESPN}/teams")["sports"][0]["leagues"][0]["teams"]
                _espn_teams = {_norm(n): t["team"]["id"] for t in data
                               for n in (t["team"]["displayName"], t["team"]["name"], t["team"]["shortDisplayName"])}
            except Exception:
                _espn_teams = {}
        tid = _espn_teams.get(_norm(team)) or next(
            (i for n, i in _espn_teams.items() if team and (_norm(team) in n or n in _norm(team))), None)
        url = logo_url(tid) if tid else None
    else:
        url = sources.badge(league, team)
    path = tempfile.mktemp(suffix=".jpg")
    if url:
        return card.news_card(path, art["title"], logo=url)
    return card.league_card(path, LEAGUES[league]["label"])


def recent_site_posts(category=NBA_CATEGORY, pages=1):
    """Latest posts of a category (None = whole site), ours and the editors': [{title, date}] newest first,
    100 per page."""
    try:
        cat = f"categories={category}&" if category else ""
        res = []
        for page in range(1, pages + 1):
            res += get_json(f"{WP_URL}/wp-json/wp/v2/posts?{cat}per_page=100&page={page}&_fields=title,date_gmt")
        return [{"title": html.unescape(p["title"]["rendered"]),
                 "date": dt.datetime.fromisoformat(p["date_gmt"]).replace(tzinfo=dt.timezone.utc)} for p in res]
    except Exception as ex:
        log("could not read site posts:", ex)
        return []


def _norm(s):
    s = unicodedata.normalize("NFD", s.lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def game_on_site(facts, posts):
    """True if the site already has an article about this game's result (same score, or both
    teams in a title published after tip-off)."""
    start = dt.datetime.fromisoformat(facts["date_utc"].replace("Z", "+00:00"))
    a, b = facts["teams"][0], facts["teams"][1]
    score = re.compile(rf"\b({a['score']}\s*[-–—:]\s*{b['score']}|{b['score']}\s*[-–—:]\s*{a['score']})\b")
    names = [_norm(a["name_gr"]), _norm(b["name_gr"])]
    for p in posts:
        if p["date"] < start:
            continue                       # previews written before the game don't count
        t = _norm(p["title"])
        if score.search(t) or all(n in t for n in names):
            log("  already on site:", p["title"])
            return True
    return False


NBA_3RD_PER_RUN = 2    # user (2026-11-02): fewer NBA in «Περισσότερα Νέα», which now shows every category


def promote_top(published):
    """NBA articles of this run: the most important goes to 2ndTOP, the next NBA_3RD_PER_RUN to 3rdTOP,
    the rest only to the NBA section."""
    if DRY_RUN or not published:
        return
    ranked = sorted(published, key=lambda p: p["importance"], reverse=True)
    for i, p in enumerate(ranked[:1 + NBA_3RD_PER_RUN]):
        wp("POST", f"posts/{p['id']}", {"tags": p["tags"] + [TAG_2ND_TOP if i == 0 else TAG_3RD_TOP]})
        log("2ndTOP:" if i == 0 else "3rdTOP:", p["title"])


def promote_big(big):
    """User (28/11/2026): of this run's stories about Panathinaikos/Olympiacos/PAOK/Aris/AEK the most important
    goes to TOP (instead of 2ndTOP), the others stay 2ndTOP; the next run's best is the next TOP."""
    if DRY_RUN or not big:
        return
    best = max(big, key=lambda p: p["importance"])
    wp("POST", f"posts/{best['id']}", {"tags": [t for t in best["tags"] if t != TAG_2ND_TOP] + [TAG_TOP]})
    log("TOP:", best["title"])


def run():
    state = load_state()
    try:
        _run(state)
    finally:
        save_state(state)       # also on errors, so published items are never posted twice


def _run(state):
    posted = 0
    posted_by = {}
    published = []
    stamp = now().isoformat()
    site = {lg: recent_site_posts(LEAGUES[lg]["category"]) for lg in LEAGUES}
    site_all = recent_site_posts(None, pages=2)   # editors often file a story under another category

    def on_site(league):
        """Titles to check for duplicates: this league's latest posts plus the whole site's latest. Greek
        basketball is the editors' main beat (~200 posts = 4-5 days), so the Greek league looks much further
        back (user, 2026-11-16: never repost what is already on the site)."""
        n = 200 if league == "gbl" else 60
        return list(dict.fromkeys([p["title"] for p in site[league][:100 if league == "gbl" else 60]]
                                  + [p["title"] for p in site_all[:n]]))
    site_posts = site["nba"]
    big = []                               # this run's big-5 Greek club stories from the auto feeds
    sources._badges.update(state.setdefault("badges", {}))

    def record(res, art, league="nba"):
        if league == "nba" and not art.get("_top_tags"):   # 2ndTOP is picked among NBA articles only
            published.append({"id": res["id"], "tags": res.get("tags", []), "title": art["title"],
                              "importance": int(art.get("importance") or 0)})
        site[league].insert(0, {"title": art["title"], "date": now()})
        site_all.insert(0, {"title": art["title"], "date": now()})
        posted_by[league] = posted_by.get(league, 0) + 1

    def budget(league="nba"):
        """User (17/11/2026): every league must get its articles up, so NBA can't use up the whole run.
        NBA: MAX_POSTS; each other league: LEAGUE_POSTS (EuroLeague/EuroCup results: no own limit);
        the whole run: TOTAL_POSTS."""
        own = MAX_POSTS if league == "nba" else 99 if GAMES_ONLY else LEAGUE_POSTS
        return posted < TOTAL_POSTS and posted_by.get(league, 0) < own

    # 1. games
    for e in (finished_games() if not ONLY or "nba" in ONLY else []):
        g = state["games"].setdefault(e["id"], {"seen": stamp, "attempts": 0})
        if g.get("done") or g["attempts"] >= MAX_ATTEMPTS or not budget("nba"):
            continue
        try:
            facts, has_recap = game_facts(e)
            if game_on_site(facts, site_posts):
                g["done"] = "already on site"
                continue
            first = dt.datetime.fromisoformat(g["seen"])
            if not has_recap and now() - first < dt.timedelta(hours=RECAP_WAIT_HOURS):
                log("waiting for recap:", e["name"])
                continue
            g["attempts"] += 1
            log("writing game:", e["name"])
            art = ask_claude(GAME_TASK, facts)
            away = next(t for t in facts["teams"] if t["home_away"] == "away")
            home = next(t for t in facts["teams"] if t["home_away"] == "home")
            art["_teams"] = [away["name_gr"], home["name_gr"]]
            art["content"] += stats_block(facts, art)
            img = card.game_card(tempfile.mktemp(suffix=".jpg"),
                                 {"name": away["name_gr"], "score": away["score"], "winner": away["winner"],
                                  "colour": colours(away["espn_id"])[0], "logo": logo_url(away["espn_id"])},
                                 {"name": home["name_gr"], "score": home["score"], "winner": home["winner"],
                                  "colour": colours(home["espn_id"])[0], "logo": logo_url(home["espn_id"])})
            res = publish(art, img, f"nba-game-{e['id']}")
            g.update(done=True, post=res["id"])
            record(res, art)
            posted += 1
            log("  ->", res.get("link"))
        except AuthError:
            g["attempts"] -= 1
            raise
        except Exception as ex:  # keep going with the other items
            log("  ERROR", e["name"], ex)

    # 1b. EuroLeague / EuroCup games (official API), published as soon as the game is final; skipped if an
    # editor already posted the same result.
    for league in ("el", "ec"):
        if ONLY and league not in ONLY:
            continue
        try:
            games = euro.finished(league)
        except Exception as ex:
            log("euro games failed:", league, ex)
            continue
        for eg in games:
            gid = f"{euro.season_code(euro.COMPS[league])}-{eg['gameCode']}"
            g = state["games"].setdefault(gid, {"seen": stamp, "attempts": 0})
            if g.get("done") or g["attempts"] >= MAX_ATTEMPTS or not budget(league):
                continue
            if now() - dt.datetime.fromisoformat(g["seen"]) < dt.timedelta(hours=EURO_WAIT_HOURS):
                continue
            label = f"{eg['local']['club']['name']} - {eg['road']['club']['name']}"
            try:
                facts = euro.facts(league, eg)
                for t in facts["teams"]:
                    t["name_gr"] = t["name"]               # until the writer gives the Greek name
                if game_on_site(facts, site[league] + site_all):
                    g["done"] = "already on site"
                    continue
                g["attempts"] += 1
                log(f"writing {league} game:", label)
                art = ask_claude(EURO_GAME_TASK.replace("{comp}", facts["competition"]), facts)
                teams_gr = art.get("teams_gr") or {}
                for t in facts["teams"]:
                    t["name_gr"] = teams_gr.get(t["name"]) or t["name"]
                if game_on_site(facts, site[league] + site_all):   # now also by Greek team names
                    g["done"] = "already on site"
                    continue
                home = next(t for t in facts["teams"] if t["home_away"] == "home")
                away = next(t for t in facts["teams"] if t["home_away"] == "away")
                art["_teams"] = [home["name_gr"], away["name_gr"]]
                art["_result_teams"] = [home["name"], away["name"]]     # Latin API names, for the TOP rules
                art["content"] += stats_block(facts, art)
                tipoff = dt.datetime.fromisoformat(facts["date_utc"].replace("Z", "+00:00"))
                # result: an editor's photo of this very game, else the crests + score card (user's choice;
                # 2026-10-29 a Commons club photo of a torso without a head went on a result — no club photos here)
                img = (library_image(art, [home["name_gr"], away["name_gr"]], tipoff)
                       or card.game_card(tempfile.mktemp(suffix=".jpg"),
                                     {"name": away["name_gr"], "score": away["score"], "winner": away["winner"],
                                      "colour": card.crest_colour(away["crest"]), "logo": away["crest"]},
                                     {"name": home["name_gr"], "score": home["score"], "winner": home["winner"],
                                      "colour": card.crest_colour(home["crest"]), "logo": home["crest"]},
                                     euro.NAMES[league]))
                res = publish(art, img, f"{league}-game-{gid}", league)
                g.update(done=True, post=res["id"])
                record(res, art, league)
                posted += 1
                log("  ->", res.get("link"))
            except AuthError:
                g["attempts"] -= 1
                raise
            except Exception as ex:  # keep going with the other items
                log("  ERROR", label, ex)

    # 1c. standings after every EuroLeague / EuroCup game night (also mid-round), once the night's
    # result articles are done; skipped if the site already has a standings article since the night's games.
    for league in ("el", "ec"):
        if (ONLY and league not in ONLY) or not budget(league):
            continue
        try:
            todo = standings.nights(league)
        except Exception as ex:
            log("standings failed:", league, ex)
            continue
        for night in todo:
            st = state.setdefault("standings", {}).setdefault(night["key"], {"seen": stamp, "attempts": 0})
            if st.get("done") or st["attempts"] >= MAX_ATTEMPTS:
                continue
            gids = [f"{euro.season_code(euro.COMPS[league])}-{g['gameCode']}" for g in night["games"]]
            if any(not state["games"].get(i, {}).get("done") and state["games"].get(i, {}).get("attempts", 0) < MAX_ATTEMPTS
                   for i in gids):
                log("standings wait for the result articles:", night["key"])
                continue
            if any("βαθμολογ" in _norm(p["title"]) and p["date"] > night["last"] for p in site[league] + site_all):
                st["done"] = "already on site"
                continue
            try:
                rows = standings.table(league, night)
                if rows is None:
                    log("standings not updated yet:", night["key"])
                    continue
                st["attempts"] += 1
                log("writing standings:", night["key"])
                teams_gr = greek_team_names([r["team"] for r in rows], state.setdefault("teams_gr", {}))
                facts = standings.facts(league, night, rows, teams_gr)
                facts["already_on_site"] = on_site(league)[:30]
                art = ask_claude(STANDINGS_TASK.replace("{comp}", euro.NAMES[league]).replace("{round}", str(night["round"])), facts)
                greek_team = GREEK_EL if league == "el" else GREEK_EC
                art["content"] = re.sub(r"([\u0370-\u03ff\u1f00-\u1fff]) s\b", r"\1", art["content"])   # stray "s" seen in tests
                art["content"] += standings.block(rows, teams_gr, lambda t: bool(greek_team.search(t)))
                greek_latin = [t for g in night["games"] for t in (g["local"]["club"]["name"], g["road"]["club"]["name"])
                               if greek_team.search(t)]
                art["_teams"] = [teams_gr.get(t) or t for t in greek_latin]
                # photo: an editor's photo of tonight's Greek game (else another game of the night), else a club photo
                order = sorted(night["games"], key=lambda g: not greek_team.search(
                    g["local"]["club"]["name"] + " " + g["road"]["club"]["name"]))
                img = None
                for g in order[:3]:
                    names = [teams_gr.get(g[side]["club"]["name"]) or g[side]["club"]["name"] for side in ("local", "road")]
                    img = library_image(art, names, standings._when(g))
                    if img:
                        break
                if not img:                 # the best scorers of tonight's main game
                    try:
                        img = person_image(art, top_scorers(euro.facts(league, order[0])))
                    except Exception as ex:
                        log("  top scorers lookup failed:", ex)
                img = (img or (club_photo(art, greek_latin[0], league) if greek_latin else None)
                       or card.league_card(tempfile.mktemp(suffix=".jpg"), euro.NAMES[league]))
                res = publish(art, img, f"{league}-news-standings-{night['day']}", league)
                st.update(done=True, post=res["id"])
                record(res, art, league)
                posted += 1
                log("  ->", res.get("link"))
            except AuthError:
                st["attempts"] -= 1
                raise
            except Exception as ex:  # keep going with the other items
                log("  ERROR standings", night["key"], ex)

    # 2. news
    for item in (news_items() if (not ONLY or "nba" in ONLY) and not GAMES_ONLY else []):
        nid = str(item["id"])
        if nid in state["news"]:
            n = state["news"][nid]
        else:
            n = state["news"][nid] = {"seen": stamp, "attempts": 0}
        pub = dt.datetime.fromisoformat(item["published"].replace("Z", "+00:00"))
        if not n.get("done") and now() - pub > dt.timedelta(hours=NEWS_MAX_AGE_HOURS):
            n["done"] = "too-old"
        if n.get("done") or n["attempts"] >= MAX_ATTEMPTS or not budget("nba"):
            continue
        try:
            n["attempts"] += 1
            log("judging news:", item["headline"])
            pre = triage("NBA", item["headline"], item.get("description"), [p["title"] for p in site_posts])
            if not pre.get("publish"):
                n["done"] = "skipped: " + pre.get("reason", "")[:120]
                log("  skipped (triage):", pre.get("reason"))
                continue
            facts, team_id = news_facts(item)
            facts["already_on_site"] = [p["title"] for p in site_posts[:40]]
            art = ask_claude(NEWS_TASK, facts)
            if not art.get("publish"):
                n["done"] = "skipped: " + art.get("reason", "")[:120]
                log("  skipped:", art.get("reason"))
                continue
            art["_teams"] = facts["teams_gr"]
            img = library_image(art, [p.split()[-1] for p in (art.get("people") or [])[:1]]) or person_image(art) or card.news_card(
                tempfile.mktemp(suffix=".jpg"), art["title"],
                colours(team_id)[0] if team_id else "1d1d1d", logo_url(team_id) if team_id else NBA_LOGO)
            res = publish(art, img, f"nba-news-{nid}")
            n.update(done=True, post=res["id"])
            record(res, art)
            posted += 1
            log("  ->", res.get("link"))
        except AuthError:
            n["attempts"] -= 1
            raise
        except Exception as ex:  # keep going with the other items
            log("  ERROR", item["headline"], ex)

    # 3. other feeds: RealGM (NBA) and the Italian / Spanish / French leagues
    def on_site_all():
        """Duplicate check for multi-league feeds before the league is known: every league's latest titles."""
        return list(dict.fromkeys([p["title"] for p in site_all[:200]]
                                  + [p["title"] for lg in sources.AUTO_LEAGUES for p in site[lg][:40]]))

    for feed in ([] if GAMES_ONLY else sources.FEEDS):
        auto = feed["league"] == "auto"
        league = feed["league"]
        if ONLY and not auto and league not in ONLY:
            continue
        try:
            feed_items = list(sources.items(feed))
        except Exception as ex:
            log("feed failed:", feed["key"], ex)
            continue
        judged = 0
        for item in feed_items:
            nid = item["id"]
            if nid in state["news"]:
                n = state["news"][nid]
            else:
                n = state["news"][nid] = {"seen": stamp, "attempts": 0}
            if not n.get("done") and (not item["published"]
                                      or now() - item["published"] > dt.timedelta(hours=NEWS_MAX_AGE_HOURS)):
                n["done"] = "too-old"
            if (n.get("done") or n["attempts"] >= MAX_ATTEMPTS or not (posted < TOTAL_POSTS if auto else budget(league))
                    or judged >= (MAX_JUDGE or feed["max_judge"])):
                continue
            if is_source_interview(feed, item):
                n["done"] = "skipped: source interview/scoop (user rule 01/12)"
                log(f"  skipped (interview rule) {feed['key']}:", item["title"])
                continue
            judged += 1
            try:
                n["attempts"] += 1
                log(f"judging {feed['key']}:", item["title"])
                if auto:
                    pre = auto_triage(item["title"], item["summary"] or item["story"][:700], on_site_all(),
                                      (item["cats"] or [""])[0])
                    league = pre.get("league") or ""
                    if pre.get("publish") and league not in sources.AUTO_LEAGUES:
                        pre = {"publish": False, "reason": f"league {league!r} not covered"}
                    elif pre.get("publish") and ((ONLY and league not in ONLY) or not budget(league)):
                        n["attempts"] -= 1          # that league is full this run: try again next hour
                        log("  later (league full):", league)
                        continue
                    if pre.get("publish"):
                        log("  league:", league)
                else:
                    pre = triage(LEAGUES[league]["about"], item["title"], item["summary"] or item["story"][:700],
                                 on_site(league), LEAGUES[league].get("note", ""))
                if not pre.get("publish"):
                    n["done"] = "skipped: " + pre.get("reason", "")[:120]
                    log("  skipped (triage):", pre.get("reason"))
                    continue
                facts = {
                    "type": "news", "league": LEAGUES[league]["about"], "source_language": feed["lang"],
                    "published_utc": item["published"].isoformat(), "headline": item["title"],
                    "summary": item["summary"], "story": sources.full_story(feed, item),
                    "source_categories": item["cats"],
                    "already_on_site": on_site(league),
                }
                task = NEWS_TASK if league == "nba" else LEAGUE_TASK.format(about=LEAGUES[league]["about"])
                if LEAGUES[league].get("note"):
                    task += "\n" + LEAGUES[league]["note"]
                if feed["lang"] == "el":
                    task += "\n" + GREEK_SOURCE_NOTE.format(source=SOURCE_NAMES.get(feed["key"], feed["key"]))
                if len(facts["story"] or "") < 200:
                    n["done"] = "skipped: no article text"
                    log("  skipped: no article text")
                    continue
                if auto:
                    task += "\n" + LEAGUE_CHECK.format(league=league, leagues=league_list(), rules=AUTO_RULES)
                    task += '\nΔώσε και "greek_clubs": τις ελληνικές ομάδες που είναι το ΚΥΡΙΟ θέμα του άρθρου (π.χ. ["Παναθηναϊκός"]), αλλιώς []· όχι ομάδες που απλώς αναφέρονται (π.χ. παλιά ομάδα ή πρόταση που απορρίφθηκε).'
                art = ask_claude(task, facts)
                if not art.get("publish"):
                    n["done"] = "skipped: " + art.get("reason", "")[:120]
                    log("  skipped:", art.get("reason"))
                    continue
                if auto:
                    checked = art.get("league") or league
                    if checked not in sources.AUTO_LEAGUES:
                        n["done"] = f"skipped: writer league {checked!r} not covered"
                        log("  skipped: writer league", checked)
                        continue
                    if checked != league:
                        log(f"  league corrected: {league} -> {checked}")
                        league = checked
                    # user (28/11/2026): one tag each; big-5 stories 2ndTOP now, the run's most important -> TOP (promote_big)
                    art["_top_tags"] = [TAG_2ND_TOP] if big_greek(art) else [TAG_3RD_TOP]
                    img = source_photo(item["link"])
                    if img:
                        log("  photo from the source article")
                        res = publish(art, img, photo_name(art), league)
                        n.update(done=True, post=res["id"])
                        record(res, art, league)
                        if art["_top_tags"] == [TAG_2ND_TOP]:
                            big.append({"id": res["id"], "tags": res.get("tags", []), "title": art["title"],
                                        "importance": int(art.get("importance") or 0)})
                        posted += 1
                        log("  ->", res.get("link"))
                        continue
                img = (library_image(art, [p.split()[-1] for p in (art.get("people") or [])[:1]]) or person_image(art)
                       or club_photo(art, art.get("main_team"), league) or team_image(art, league))
                res = publish(art, img, f"{league}-news-{nid.split(':')[1]}", league)
                n.update(done=True, post=res["id"])
                record(res, art, league)
                if art.get("_top_tags") == [TAG_2ND_TOP]:
                    big.append({"id": res["id"], "tags": res.get("tags", []), "title": art["title"],
                                "importance": int(art.get("importance") or 0)})
                posted += 1
                log("  ->", res.get("link"))
            except AuthError:
                n["attempts"] -= 1
                raise
            except Exception as ex:  # keep going with the other items
                log("  ERROR", item["title"], ex)

    state["badges"] = dict(sources._badges)
    promote_top(published)
    promote_big(big)
    log(f"done, {posted} article(s)")


def pending_euro_games():
    """How many finished EuroLeague/EuroCup games have no article yet (the game-night job's quick check)."""
    state = load_state()
    n = 0
    for league in ("el", "ec"):
        for eg in euro.finished(league):
            gid = f"{euro.season_code(euro.COMPS[league])}-{eg['gameCode']}"
            g = state["games"].get(gid, {})
            if not g.get("done") and g.get("attempts", 0) < MAX_ATTEMPTS:
                n += 1
        for night in standings.nights(league):
            st = state.get("standings", {}).get(night["key"], {})
            if not st.get("done") and st.get("attempts", 0) < MAX_ATTEMPTS:
                n += 1
    return n


if __name__ == "__main__":
    if sys.argv[1:] == ["--pending-euro"]:
        print(pending_euro_games())
        sys.exit(0)
    if not DRY_RUN and not (os.environ.get("WP_USER") and os.environ.get("WP_APP_PASSWORD")):
        sys.exit("WP_USER / WP_APP_PASSWORD missing")
    try:
        run()
    except QuotaError as ex:
        log(f"PAUSED until the limit resets: {ex}")     # not a failure: next hourly run retries
    except AuthError as ex:
        sys.exit(f"STOPPED: {ex}")
