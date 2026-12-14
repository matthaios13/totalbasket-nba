"""One-off (user, 14/12/2026): «Δόξα Λευκάδας» is always «Δόξα Λευκάδας Elabet» — fix the bot/newsroom posts of the last
8 days (title, summary, text, tagline, meta description, SEO title), incl. the short form «της Λευκάδας» in titles. Delete after use."""
import datetime as dt
import re

import bot

SUFFIX = re.compile(r"\s*%%sep%%\s*%%sitename%%\s*$")
since = (dt.datetime.utcnow() - dt.timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%S")
posts = []
for page in range(1, 12):
    try:
        got = bot.wp("GET", f"posts?after={since}&per_page=100&page={page}&context=edit&_fields=id,author,title,excerpt,content,tb_bot_meta")
    except RuntimeError:         # page beyond the last one
        break
    posts += got
    if len(got) < 100:
        break
changed = 0
for p in posts:
    if p.get("author") != 10:        # only the newsroom account (bot + manual), never the editors' own posts
        continue
    m = p.get("tb_bot_meta") or {}
    seo = SUFFIX.sub("", m.get("seotitle") or "")
    old = {"title": p["title"]["raw"], "excerpt": p["excerpt"]["raw"], "content": p["content"]["raw"],
           "tagline": m.get("tagline") or "", "meta_description": m.get("metadesc") or "", "seo_title": seo}
    new = bot.fix_art_names(dict(old))
    diff = [k for k in old if new[k] != old[k]]
    if not diff:
        continue
    data = {k: new[k] for k in ("title", "excerpt", "content") if k in diff}
    meta = {}
    if "tagline" in diff:
        meta["tagline"] = new["tagline"]
    if "meta_description" in diff:
        meta["metadesc"] = new["meta_description"]
    if "seo_title" in diff:
        meta["seotitle"] = new["seo_title"]
    if meta:
        data["tb_bot_meta"] = meta
    bot.wp("POST", f"posts/{p['id']}", data)
    changed += 1
    print("FIXED", p["id"], diff, "|", new["title"][:90])
print("done,", changed, "of", len(posts), "posts changed")
