"""News sources beyond ESPN: RSS feeds for the NBA (RealGM), the Italian, Spanish and French leagues and
EuroLeague / EuroCup (Sportando), plus club badges (official EuroLeague API, else TheSportsDB)."""
import datetime as dt
import email.utils
import hashlib
import html
import json
import re
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"}

EUROPE_CATEGORY = 5    # "Πρωταθλήματα": the homepage "Rest of Europe" block, with a tab per league subcategory

# site category (dedupe list) / categories posted to / base tag / card label / badge source / how Claude
# should see the league. "official": EuroLeague API competition code (club crests).
LEAGUES = {
    "nba": {"category": 6, "categories": [6], "tag": 153, "label": "NBA", "sportsdb": None,
            "about": "NBA"},
    "lba": {"category": 131, "categories": [EUROPE_CATEGORY, 131], "tag": 208, "label": "LBA",
            "sportsdb": "Italian Lega Basket", "about": "ιταλικό πρωτάθλημα (Lega Basket Serie A / LBA)"},
    "acb": {"category": 158, "categories": [EUROPE_CATEGORY, 158], "tag": 159, "label": "LIGA ENDESA",
            "sportsdb": "Spanish Liga ACB", "about": "ισπανικό πρωτάθλημα (Liga Endesa / ACB)"},
    "lnb": {"category": 239, "categories": [EUROPE_CATEGORY, 239], "tag": 332, "label": "BETCLIC ÉLITE",
            "sportsdb": "French LNB", "about": "γαλλικό πρωτάθλημα (Betclic Élite)"},
    "bbl": {"category": 331, "categories": [EUROPE_CATEGORY, 331], "tag": 490, "label": "EASYCREDIT BBL",
            "sportsdb": "German BBL", "about": "γερμανικό πρωτάθλημα (easyCredit BBL)"},
    "vtb": {"category": 397, "categories": [EUROPE_CATEGORY, 397], "tag": 417, "label": "VTB LEAGUE",
            "sportsdb": "Russian VTB United League", "about": "ρωσικό πρωτάθλημα (VTB United League)"},
    "isr": {"category": 204, "categories": [EUROPE_CATEGORY, 204], "tag": 203, "label": "WINNER LEAGUE",
            "sportsdb": "Israeli Basketball Premier League", "about": "ισραηλινό πρωτάθλημα (Winner League)"},
    "sbl": {"category": 2325, "categories": [EUROPE_CATEGORY, 2325], "tag": 2328, "label": "SUPER LEAGUE",
            "sportsdb": "British Basketball League", "about": "βρετανικό πρωτάθλημα (Super League Basketball)"},
    "gbl": {"category": 4, "categories": [4], "tag": 1544, "label": "STOIXIMAN GBL",
            "sportsdb": "Greek Basket League", "about": "ελληνικό πρωτάθλημα (Stoiximan GBL)",
            "note": "Μετράει κάθε είδηση για ελληνικές ομάδες της Stoiximan GBL, τους παίκτες και τους προπονητές τους (μεταγραφές, τραυματισμοί, τιμωρίες, δηλώσεις). Το site καλύπτει πολύ το ελληνικό μπάσκετ: έλεγξε προσεκτικά το already_on_site για ίδιο θέμα."},
    # user (28/11/2026): Greek sites (sdna, sport-fm) and basketnews.com cover these too
    "national": {"category": 141, "categories": [269, 141], "tag": 142, "label": "ΕΘΝΙΚΗ ΑΝΔΡΩΝ", "sportsdb": None,
                 "about": "Εθνική ομάδα μπάσκετ ανδρών της Ελλάδας (προκριματικά, διοργανώσεις FIBA)"},
    "aba": {"category": 272, "categories": [EUROPE_CATEGORY, 272], "tag": 341, "label": "ABA LIGA",
            "sportsdb": "Adriatic ABA League", "about": "Αδριατική Λίγκα (ABA Liga)"},
    "bsl": {"category": 127, "categories": [EUROPE_CATEGORY, 127], "tag": 128, "label": "BASKETBALL SUPER LIGI",
            "sportsdb": "Turkish Basketball Super League", "about": "τουρκικό πρωτάθλημα (Basketball Super Ligi)"},
    "lkl": {"category": 248, "categories": [EUROPE_CATEGORY, 248], "tag": 502, "label": "BETSAFE LKL",
            "sportsdb": "Lithuanian LKL", "about": "λιθουανικό πρωτάθλημα (Betsafe LKL)"},
    "bcl": {"category": 13, "categories": [13], "tag": 218, "label": "BCL", "sportsdb": None,
            "about": "Basketball Champions League (FIBA)"},
    "el": {"category": 2, "categories": [2], "tag": 105, "label": "EUROLEAGUE", "sportsdb": None,
           "official": "E", "about": "EuroLeague",
           "note": "Μετράει ΚΑΘΕ είδηση για ομάδες, παίκτες ή προπονητές που συμμετέχουν στη διοργάνωση, ακόμα κι αν αφορά το εγχώριο πρωτάθλημά τους ή δηλώσεις τους."},
    "ec": {"category": 12, "categories": [12], "tag": 1233, "label": "EUROCUP", "sportsdb": None,
           "official": "U", "about": "EuroCup",
           "note": "Μετράει ΚΑΘΕ είδηση για ομάδες, παίκτες ή προπονητές που συμμετέχουν στη διοργάνωση, ακόμα κι αν αφορά το εγχώριο πρωτάθλημά τους ή δηλώσεις τους."},
}

# key -> feed. only_cats: keep items with an RSS category matching this regex.
# fetch_page: the feed has only a teaser, so read the article page for the full text.
FEEDS = [
    {"key": "realgm", "league": "nba", "lang": "en", "max_judge": 4,
     "url": "https://basketball.realgm.com/rss/wiretap/0/0.xml"},
    {"key": "sportando", "league": "lba", "lang": "it", "max_judge": 4,
     "url": "https://www.sportando.basketball/category/serie-a/feed/"},
    {"key": "encestando", "league": "acb", "lang": "es", "max_judge": 3, "fetch_page": True,
     "url": "https://www.encestando.es/feed/", "only_cats": r"^Liga ACB$"},
    {"key": "marca-acb", "league": "acb", "lang": "es", "max_judge": 3, "fetch_page": True,
     "url": "https://e00-marca.uecdn.es/rss/baloncesto/acb.xml"},
    {"key": "bebasket", "league": "lnb", "lang": "fr", "max_judge": 3,
     "url": "https://www.bebasket.fr/rss/feed.xml", "only_cats": r"(?i)betclic|^pro a$|^[ée]lite$"},
    # L'Equipe blocks its article pages, so only the 2-3 sentence teaser is available
    {"key": "lequipe", "league": "lnb", "lang": "fr", "max_judge": 3,
     "url": "https://dwh.lequipe.fr/api/edito/rss?path=/Basket/Betclic-elite/"},
    # euroleaguebasketball.net itself sits behind a bot checkpoint, so its news is not used
    # user (17/11/2026): every hour also Spain (more), Germany, Russia, Israel, England
    {"key": "sportando-es", "league": "acb", "lang": "it", "max_judge": 3,
     "url": "https://sportando.basketball/category/europa/spagna/acb/feed/"},
    {"key": "sportando-de", "league": "bbl", "lang": "it", "max_judge": 3,
     "url": "https://sportando.basketball/category/europa/germania/bbl/feed/"},
    {"key": "sportando-ru", "league": "vtb", "lang": "it", "max_judge": 3,
     "url": "https://sportando.basketball/category/europa/russia/feed/"},
    {"key": "sportando-il", "league": "isr", "lang": "it", "max_judge": 3,
     "url": "https://sportando.basketball/category/europa/israele/feed/"},
    {"key": "sportando-uk", "league": "sbl", "lang": "it", "max_judge": 3,
     "url": "https://sportando.basketball/category/europa/regno-unito/feed/"},
    {"key": "sportando-gr", "league": "gbl", "lang": "it", "max_judge": 4,
     "url": "https://www.sportando.basketball/category/europa/grecia/feed/"},
    {"key": "sportando-el", "league": "el", "lang": "it", "max_judge": 4,
     "url": "https://www.sportando.basketball/category/euroleague/feed/"},
    # user (28/11/2026): basketball news also from sdna.gr, sport-fm.gr (Google News sitemaps: title + time,
    # text read from the article page) and basketnews.com. These cover every competition, so "league": "auto"
    # lets the triage step put each story in the right league (see AUTO_LEAGUES); url_league is a hint only.
    {"key": "sdna", "league": "auto", "lang": "el", "max_judge": 6, "fetch_page": True, "kind": "sitemap",
     "url": "https://www.sdna.gr/googlenews.xml", "only_url": r"sdna\.gr/mpasket/"},
    {"key": "sportfm", "league": "auto", "lang": "el", "max_judge": 6, "fetch_page": True, "kind": "sitemap",
     "url": "https://www.sport-fm.gr/sitemaps/news.xml", "only_url": r"sport-fm\.gr/article/basket/",
     "url_league": {"/basket/nba/": "nba", "/basket/euroleague/": "el", "/basket/greece/": "gbl"}},
    {"key": "basketnews", "league": "auto", "lang": "en", "max_judge": 6,
     "url": "https://basketnews.com/news/rss"},
    {"key": "sportando-ec", "league": "ec", "lang": "it", "max_judge": 4,
     "url": "https://www.sportando.basketball/category/eurocup/feed/"},
]

NS = {"content": "http://purl.org/rss/1.0/modules/content/"}


def _fetch(url, timeout=30):
    for i in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError:
            raise
        except OSError:
            if i == 2:
                raise
            time.sleep(5 * (i + 1))


def _text(s):
    s = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", s or "", flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>|</p>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", s)).strip()


# site furniture that sits in <p> tags (sdna: "add us as preferred source", newsletter / Google News prompts)
BOILER = re.compile(r"(?i)προτιμώμενη πηγή|preferred source|google news|newsletter|ακολουθήστε (μας|το)")


_photo_src = {}       # article url -> the photo url used
_pages = {}           # url -> html, so the text and the photo come from one page request


def _page(url):
    if url not in _pages:
        _pages[url] = _fetch(url).decode("utf-8", "ignore")
    return _pages[url]


def page_photo(url):
    """The article's own main photo (og:image), as bytes, or None. User (28/11/2026): for sdna / sport-fm /
    basketnews articles use the source article's photo, saved under our own file name."""
    if url in _sitemap_photos:
        _photo_src[url] = _sitemap_photos[url]
        return _fetch(_sitemap_photos[url])
    if "sdna.gr" in url:                         # sdna's og:image always carries the SDNA logo: never use it
        return None
    m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', _page(url), re.I) or \
        re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', _page(url), re.I)
    if not m:
        return None
    src = html.unescape(m.group(1))
    if "resources.sport-fm.gr" in src:          # sport-fm serves a resized copy; ask for a large one
        src = re.sub(r"\?.*$", "", src) + "?w=1600"
    _photo_src[url] = urllib.parse.urljoin(url, src)
    return _fetch(_photo_src[url])


# user (28/11/2026): a source photo that names an agency or a site (on the image, in its credit data or in the
# credit next to it on the page) is NOT used; the article gets one of our own photos instead.
MARKS = re.compile(r"(?i)©|\(c\)\s*\w|copyright|eurokinis|eyrokinis|ευρωκίνησ|ευρωκινησ|intime|ana-?mpa|απε-μπε|\bαπε\b|getty|reuters|"
                   r"associated press|\bap\b|\bap\d{6,}|scanpix|\bgetty\w*|\bgi-\d|\bafp\b|\bepa\b|imago|shutterstock|imagn|usa today|nbae|alamy|sipa|panoramic|"
                   r"ciamillo|lapresse|\befe\b|\bdpa\b|motion ?team|sportimage|aflo|icon sport|sdna|sport-?fm|bwin|basketnews|"
                   r"gazzetta|sport24|novasports|contra\.gr|euroleague basketball|fiba|photo:|φωτο:|\w+\.(gr|com|net|lt)\b")


# on the image itself OCR misreads badges / crowd as "©" or "AP", and court ads (bwin, EuroLeague, FIBA) are not marks:
# only a "©" + word, an agency name or a site name / web address counts there
OCR_MARKS = re.compile(r"(?i)©\s*[^\W\d_]{3,}|copyright|eurokinis|eyrokinis|ευρωκίνησ|ευρωκινησ|intime|ana-?mpa|απε-μπε|getty|reuters|"
                       r"associated press|\bap photo|scanpix|\bafp\b|imago|shutterstock|imagn|usa today|nbae|alamy|sipa|"
                       r"panoramic|ciamillo|lapresse|motion ?team|sportimage|icon sport|sdna|sport ?-?fm|basketnews|gazzetta|"
                       r"sport24|contra\.gr|photo:|φωτο:|[a-z]{4,}\.(gr|com|net|lt)\b")


def _meta_credit(raw):
    """Credit / copyright / byline text inside the image file (EXIF + IPTC)."""
    from PIL import Image, IptcImagePlugin
    import io
    img = Image.open(io.BytesIO(raw))
    parts = []
    try:
        ex = img.getexif()
        parts += [str(ex.get(t, "")) for t in (270, 315, 33432)]
    except Exception:
        pass
    try:
        iptc = IptcImagePlugin.getiptcinfo(img) or {}
        for k in ((2, 80), (2, 110), (2, 115), (2, 116), (2, 120)):
            v = iptc.get(k)
            for x in (v if isinstance(v, list) else [v]):
                if isinstance(x, bytes):
                    parts.append(x.decode("utf-8", "ignore"))
    except Exception:
        pass
    return " ".join(p for p in parts if p)


def _page_credit(url):
    """Photo credit lines on the source page ("Credit: AP - Scanpix", "Φωτογραφία: Intime") and the photo's file name
    (sdna names agency photos e.g. samaras-intime.jpg). The site's own footer "© 2026 ..." does not count."""
    bits = re.findall(r"(?i)(?:credits?|photo(?:graph)?|φωτογραφ[ίι]α|φωτο)\s*[:\-]\s*([^<\n]{2,60})", _page(url))
    src = _photo_src.get(url, "")
    return " ".join([_text(b) for b in bits] + [urllib.parse.unquote(src.rsplit("/", 1)[-1].split("?")[0])])[:2000]


def _ocr(raw):
    """Text printed on the image (whole frame + enlarged corners strips), via tesseract if installed."""
    import io
    import shutil
    import subprocess
    import tempfile
    from PIL import Image
    if not shutil.which("tesseract"):
        return ""
    img = Image.open(io.BytesIO(raw)).convert("L")
    w, h = img.size
    crops = [img, img.crop((0, int(h * .75), w, h)), img.crop((0, 0, w, int(h * .2)))]   # watermarks sit in a corner
    out = []
    for c in crops:
        c = c.resize((c.width * 2, c.height * 2))
        with tempfile.NamedTemporaryFile(suffix=".png") as f:
            c.save(f.name)
            r = subprocess.run(["tesseract", f.name, "-", "-l", "eng+ell", "--psm", "11"],
                               capture_output=True, text=True, timeout=60)
            out.append(r.stdout)
    return " ".join(out)


def photo_mark(raw, url):
    """'' if the photo is clean, else what gave it away (agency / site name, ©, credit)."""
    for where, text, rx in (("file credit", _meta_credit(raw), MARKS), ("page credit", _page_credit(url), MARKS),
                            ("on the image", _ocr(raw), OCR_MARKS)):
        m = rx.search(text or "")
        if m:
            return f"{where}: {m.group(0)!r}"
    return ""


def page_text(url):
    """Readable paragraphs of an article page (scripts, menus and short fragments dropped)."""
    raw = _page(url)
    raw = re.sub(r"<(script|style|noscript|nav|header|footer|aside)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    body = re.search(r"<article[^>]*>(.*?)</article>", raw, re.S | re.I)
    paras = [_text(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", body.group(1) if body else raw, re.S | re.I)]
    paras = [p for p in paras if len(p) > 50 and "{" not in p and "function(" not in p
             and not BOILER.search(p)]
    return "\n\n".join(paras)[:9000]


# leagues a "league": "auto" feed may file a story under (the rest of LEAGUES has its own feeds too)
AUTO_LEAGUES = ["gbl", "el", "ec", "nba", "national", "bcl", "lba", "acb", "lnb", "bbl", "aba", "bsl", "lkl", "vtb", "isr", "sbl"]

SM = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9", "news": "http://www.google.com/schemas/sitemap-news/0.9",
      "image": "http://www.google.com/schemas/sitemap-image/1.1"}
_sitemap_photos = {}  # article url -> the article photo listed in the sitemap (sdna: og:image carries the SDNA logo)


def sitemap_items(feed):
    """Google News sitemap: <url><loc> + news:title + news:publication_date; the text comes from the page."""
    root = ET.fromstring(_fetch(feed["url"]))
    for u in root.findall("sm:url", SM):
        link = (u.findtext("sm:loc", "", SM) or "").strip()
        if feed.get("only_url") and not re.search(feed["only_url"], link):
            continue
        title = _text(u.findtext("news:news/news:title", "", SM))
        try:
            published = dt.datetime.fromisoformat(u.findtext("news:news/news:publication_date", "", SM).strip())
        except ValueError:
            published = None
        hint = next((lg for frag, lg in (feed.get("url_league") or {}).items() if frag in link), "")
        photo = (u.findtext("image:image/image:loc", "", SM) or "").strip()
        if photo:
            _sitemap_photos[link] = html.unescape(photo)
        yield {
            "id": feed["key"] + ":" + hashlib.sha1(link.encode()).hexdigest()[:16],
            "title": title, "link": link, "published": published,
            "summary": "", "story": "", "cats": [hint] if hint else [],
        }


def items(feed):
    """New-style news items of one feed: dicts with id, title, link, published, summary, story, cats."""
    if feed.get("kind") == "sitemap":
        yield from sitemap_items(feed)
        return
    root = ET.fromstring(_fetch(feed["url"]))
    for it in root.iter("item"):
        title = _text(it.findtext("title"))
        link = (it.findtext("link") or "").strip()
        cats = [_text(c.text) for c in it.findall("category") if c.text]
        if feed.get("only_cats") and not any(re.search(feed["only_cats"], c) for c in cats):
            continue
        guid = (it.findtext("guid") or link or title).strip()
        try:
            published = email.utils.parsedate_to_datetime((it.findtext("pubDate") or "").strip())
        except (TypeError, ValueError):
            published = None
        yield {
            "id": feed["key"] + ":" + hashlib.sha1(guid.encode()).hexdigest()[:16],
            "title": title,
            "link": link,
            "published": published,
            "summary": _text(it.findtext("description"))[:1500],
            "story": _text(it.findtext("content:encoded", namespaces=NS))[:9000],
            "cats": cats,
        }


def full_story(feed, item):
    story = item["story"]
    if feed.get("fetch_page") and len(story) < 600 and item["link"]:
        try:
            story = page_text(item["link"]) or story
        except Exception:
            pass
    return story or item["summary"]


# ---------------------------------------------------------------- team badges (European clubs)

_badges = {}          # "league|team" -> badge URL or "" (not found); persisted in state.json by bot.py


_crests = {}


def _words(s):
    return set(re.findall(r"[a-z0-9]{3,}", unicodedata.normalize("NFKD", s.lower()).encode("ascii", "ignore").decode()))


def official_crest(comp, team):
    """Club crest from the EuroLeague API (comp "E" or "U"): best word overlap with the club's name."""
    if comp not in _crests:
        today = time.gmtime()
        season = today.tm_year if today.tm_mon >= 7 else today.tm_year - 1
        try:
            url = f"https://api-live.euroleague.net/v2/competitions/{comp}/seasons/{comp}{season}/clubs"
            data = json.loads(_fetch(url, timeout=20))
            clubs = data.get("data", data) if isinstance(data, dict) else data
            _crests[comp] = [(_words(c.get("name", "")), (c.get("images") or {}).get("crest")) for c in clubs]
        except Exception:
            return None
    want = _words(team) - {"basket", "basketball", "club", "bc", "kk"}
    scored = sorted(((len(want & w), url) for w, url in _crests[comp] if url), reverse=True)
    if not scored or not scored[0][0]:
        return None
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        return None        # ambiguous (e.g. "Bayern Monaco": Bayern Munich or AS Monaco?) -> no crest
    return scored[0][1]


def badge(league, team):
    """PNG badge URL of a club in that league, or None. Women's/youth sides are ignored."""
    if LEAGUES[league].get("official"):
        return official_crest(LEAGUES[league]["official"], team or "")
    if league == "gbl" and team:       # Greek clubs in EuroLeague / EuroCup: their official crest
        for comp in ("E", "U"):
            try:
                url = official_crest(comp, team)
            except Exception:
                url = None
            if url:
                return url
    lg = LEAGUES[league]["sportsdb"]
    team = (team or "").strip()
    if not lg or not team:
        return None
    key = f"{league}|{team.lower()}"
    if key in _badges:
        return _badges[key] or None
    base = re.sub(r"(?i)\b(basketball|basket|baloncesto|pallacanestro|club)\b", "", team).strip(" -")
    names = list(dict.fromkeys([team, base, base + " Basket", base + " Baloncesto", base + " Basketball"]))
    for name in names:
        try:
            url = "https://www.thesportsdb.com/api/v1/json/123/searchteams.php?t=" + urllib.parse.quote(name)
            teams = json.loads(_fetch(url, timeout=20)).get("teams") or []
        except Exception:
            return None                    # rate limit / outage: don't remember a miss, try next run
        hit = next((t["strBadge"] for t in teams
                    if t.get("strSport") == "Basketball" and t.get("strLeague") == lg and t.get("strBadge")
                    and not re.search(r"wom|fémin|femen|femmin", t.get("strTeam", ""), re.I)), None)
        if hit:
            _badges[key] = hit
            return hit
        time.sleep(2)                      # free API: stay well under its rate limit
    _badges[key] = ""
    return None
