#!/usr/bin/env python3
"""One-off (user, 28/11/2026): give already published sdna / sport-fm / basketnews articles the source article's
photo under our own file name, unless it names an agency or a site (then the current image stays), and fix their
top tag. ITEMS env: JSON list of {"slug", "src", "top"?: "TOP"|"2ND"|"3RD"}."""
import json
import os

import bot
import sources

TOPS = {"TOP": bot.TAG_TOP, "2ND": bot.TAG_2ND_TOP, "3RD": bot.TAG_3RD_TOP}

for feed in sources.FEEDS:              # sitemap feeds: learn each article's clean photo (sdna og:image has a logo)
    if feed.get("kind") == "sitemap":
        list(sources.items(feed))

for it in json.loads(os.environ["ITEMS"]):
    post = bot.wp("GET", f"posts?slug={it['slug']}&context=edit&_fields=id,title,tags,featured_media")[0]
    title = post["title"]["raw"]
    bot.log("post", post["id"], title)
    if it.get("top"):
        tags = [t for t in post["tags"] if t not in TOPS.values()] + [TOPS[it["top"]]]
        bot.wp("POST", f"posts/{post['id']}", {"tags": tags})
        bot.log("  tag ->", it["top"])
    img = bot.source_photo(it["src"])
    if not img:
        bot.log("  image kept")
        continue
    with open(img, "rb") as f:
        media = bot.wp("POST", "media", raw=f.read(), headers={
            "Content-Type": "image/jpeg",
            "Content-Disposition": f'attachment; filename="{bot.photo_name({"title": title})}.jpg"'})
    bot.wp("POST", f"media/{media['id']}", {"alt_text": title, "caption": ""})
    bot.wp("POST", f"posts/{post['id']}", {"featured_media": media["id"]})
    bot.log("  image ->", media.get("source_url"))
