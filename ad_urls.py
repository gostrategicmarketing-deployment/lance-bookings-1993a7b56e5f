"""Meta ad id -> landing page, for the Lance dashboard's per-URL tracker. PAGES ONLY.

Phil 2026-12-01: the dashboard shows clicks, conversion rate and cost per landing-page URL
for Today, Yesterday and Last 7 days. The page groups Meta ad-level insights and Hyros
last-click calls (by_ad in hyros.json) by the URL each ad sends people to. This script
publishes that ad -> URL map as ad_urls.json (ad ids and page URLs only, no lead data).

Where each ad's URL comes from, best first:
  1. "inline": the link on the ad's own creative (object_story_spec / asset_feed_spec).
  2. "post":   ads built from an existing post carry no link the Meta token can read
               (pages_read_engagement is not granted on the Page). The post's link is taken
               from the original creative that made the post (story_seed.json, a one-off scan
               of the account's creatives, 2026-12-01), or from a later inline lookup.
  3. "ghl":    otherwise, the page GHL recorded as the contact's FIRST touch when it carries
               that ad's h_ad_id, majority vote across every ad sharing the same post.
               college.legetty.com/meta-page and /meta-var are the /meta A/B split pages,
               folded back into college.legetty.com/meta (checked 2026-12-01: 47 of 47 ads
               with an inline link agree with GHL after folding).
Anything still unknown is listed in `unresolved`; the dashboard shows it as its own row.

Meta calls: ad-level insights (ads_insights) at most every META_EVERY_MIN, creative lookups
(ads_management) only for ad ids never seen before. The token's app is on development
access, where a creative scan of the whole account tripped the ad-account rate limit for
~an hour (2026-12-01), so never scan; look up only new ids, 50 per call, and stop on 80004.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Denver")
GRAPH = "https://graph.facebook.com/v25.0"
ACCOUNTS = ["act_10205724653849514", "act_1040961194625652"]
LOCATION_ID = "drk0ArGlymV297Q7swkl"
META_EVERY_MIN = 20
GHL_BACKFILL_FROM = "2026-09-01T00:00:00Z"
FOLD = {  # GHL A/B split pages behind college.legetty.com/meta
    "college.legetty.com/meta-page": "college.legetty.com/meta",
    "college.legetty.com/meta-var": "college.legetty.com/meta",
}


def norm(url):
    """https://www.Host.com/Path/?q -> host.com/path (root stays host.com/)."""
    u = urlparse(url if "://" in url else "https://" + url)
    host = (u.netloc or "").lower().removeprefix("www.")
    path = u.path.rstrip("/").lower() or "/"
    return host + path if host else None


def graph(path, params, token):
    params = dict(params, access_token=token)
    url = path if path.startswith("https://") else f"{GRAPH}/{path}?{urllib.parse.urlencode(params)}"
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            err = json.load(e).get("error", {})
        except Exception:
            err = {"message": f"HTTP {e.code}"}
        raise RuntimeError(f"{err.get('message')} (code {err.get('code')})") from None


def recent_ad_ids(token):
    """Ad ids with delivery today or in the 7 days before (Mountain time), both accounts."""
    today = datetime.now(TZ).date()
    tr = json.dumps({"since": (today - timedelta(days=7)).isoformat(), "until": today.isoformat()})
    ids = set()
    for act in ACCOUNTS:
        d = graph(f"{act}/insights", {"level": "ad", "time_range": tr, "fields": "ad_id", "limit": 500}, token)
        while True:
            ids.update(r["ad_id"] for r in d.get("data", []))
            nxt = (d.get("paging") or {}).get("next")
            if not nxt:
                break
            d = graph(nxt, {}, token)
    return ids


def creative_link(c):
    s = c.get("object_story_spec") or {}
    for k in ("link_data", "video_data", "template_data"):
        v = s.get(k) or {}
        if v.get("link"):
            return v["link"]
        link = ((v.get("call_to_action") or {}).get("value") or {}).get("link")
        if link:
            return link
    for lu in (c.get("asset_feed_spec") or {}).get("link_urls") or []:
        if lu.get("website_url"):
            return lu["website_url"]
    return None


def lookup_ads(ids, token, state):
    """Creative for each never-seen ad id (ads_management). Stops quietly on a rate limit."""
    fields = "creative{effective_object_story_id,object_story_spec,asset_feed_spec{link_urls}}"
    ids = sorted(ids)
    for i in range(0, len(ids), 50):
        try:
            d = graph("", {"ids": ",".join(ids[i:i + 50]), "fields": fields}, token)
        except RuntimeError as e:
            print("creative lookup stopped:", e, file=sys.stderr)
            if "80004" in str(e) or "too many calls" in str(e).lower():
                # Retrying every 5 min keeps the dev-tier block alive: back off an hour.
                state["lookup_blocked_until"] = time.time() + 3600
            return
        for ad_id, v in d.items():
            c = v.get("creative") or {}
            link = creative_link(c)
            story = c.get("effective_object_story_id")
            state["ads"][ad_id] = {"inline": norm(link) if link else None, "story": story}
            if link and story:
                state["stories"].setdefault(story, norm(link))


def ghl_observations(key, state):
    """{contact id: [ad id, first-touch page]} from GHL contacts, incremental."""
    since = state.get("ghl_since") or GHL_BACKFILL_FROM
    start = (datetime.fromisoformat(since.replace("Z", "+00:00")) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    after, n = None, 0
    while True:
        body = {"locationId": LOCATION_ID, "pageLimit": 100,
                "filters": [{"field": "dateAdded", "operator": "range", "value": {"gt": start, "lt": end}}],
                "sort": [{"field": "dateAdded", "direction": "desc"}]}
        if after:
            body["searchAfter"] = after
        req = urllib.request.Request(
            "https://services.leadconnectorhq.com/contacts/search", data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {key}", "Version": "2021-07-28", "Accept": "application/json",
                     "Content-Type": "application/json", "User-Agent": "curl/8.7.1"})
        with urllib.request.urlopen(req, timeout=60) as r:
            cs = json.load(r).get("contacts", [])
        n += len(cs)
        for c in cs:
            u = urlparse((c.get("attributionSource") or {}).get("url") or "")
            ad = (parse_qs(u.query).get("h_ad_id") or [None])[0]
            page = norm(u.geturl()) if u.netloc else None
            # Meta ad ids are 13+ digits; GHL h_ad_id also carries 12-digit Google ad ids.
            if ad and page and re.fullmatch(r"\d{13,}", ad):
                state["ghl"][c["id"]] = [ad, FOLD.get(page, page)]
        if len(cs) < 100 or n > 20000:
            break
        after = cs[-1].get("searchAfter")
    state["ghl_since"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve(state, seed):
    by_ad = defaultdict(Counter)
    for ad, page in state["ghl"].values():
        by_ad[ad][page] += 1
    by_story = defaultdict(Counter)
    for ad, info in state["ads"].items():
        if info.get("story") and ad in by_ad:
            by_story[info["story"]].update(by_ad[ad])
    out = {}
    for ad, info in state["ads"].items():
        story = info.get("story")
        if info.get("inline"):
            out[ad] = [info["inline"], "inline"]
        elif story and (state["stories"].get(story) or seed.get(story)):
            link = state["stories"].get(story) or norm(seed[story])
            out[ad] = [link, "post"]
        elif story and by_story.get(story):
            out[ad] = [by_story[story].most_common(1)[0][0], "ghl"]
        elif by_ad.get(ad):
            out[ad] = [by_ad[ad].most_common(1)[0][0], "ghl"]
    return out


def main():
    data_dir = sys.argv[1]
    out_path = sys.argv[2]
    hyros_path = sys.argv[3] if len(sys.argv) > 3 else None
    token = open(os.path.join(data_dir, ".fb_token")).read().strip()
    ghl_key = os.environ.get("GHL_API_KEY", "").strip()
    state_path = os.path.join(data_dir, "ad_urls_state.json")
    seed_path = os.path.join(data_dir, "story_seed.json")
    state = json.load(open(state_path)) if os.path.exists(state_path) else {}
    for k in ("ads", "stories", "ghl"):
        state.setdefault(k, {})
    seed = json.load(open(seed_path)) if os.path.exists(seed_path) else {}

    now = time.time()
    if now - state.get("meta_at", 0) >= META_EVERY_MIN * 60 or not state.get("window"):
        try:
            state["window"] = sorted(recent_ad_ids(token))
            state["meta_at"] = now
        except RuntimeError as e:
            print("insights pull failed:", e, file=sys.stderr)
    wanted = set(state.get("window") or [])
    if hyros_path and os.path.exists(hyros_path):
        for day in json.load(open(hyros_path)).get("days", {}).values():
            wanted.update(a for a in (day.get("by_ad") or {}) if a != "unknown")
    if time.time() >= state.get("lookup_blocked_until", 0):
        lookup_ads(wanted - set(state["ads"]), token, state)
    else:
        print("creative lookup paused (rate limit) until",
              datetime.fromtimestamp(state["lookup_blocked_until"], timezone.utc).isoformat(timespec="minutes"), file=sys.stderr)
    if ghl_key:
        try:
            ghl_observations(ghl_key, state)
        except Exception as e:
            print("GHL contact pull failed:", e, file=sys.stderr)

    resolved = resolve(state, seed)
    ads = {a: resolved[a][0] for a in sorted(wanted) if a in resolved}
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "definition": "Meta ad id -> landing page (host/path, lowercase, no query) for ads with delivery today or in the 7 days before, plus ads Hyros credits with a call. From the ad's own link, else the link of the post it was built from, else the first-touch page GHL recorded with that ad's h_ad_id (college.legetty.com/meta-page and /meta-var folded into /meta). unresolved = ad ids with no known page yet.",
        "via": dict(Counter(resolved[a][1] for a in ads)),
        "ads": ads,
        "unresolved": sorted(wanted - set(ads)),
    }
    json.dump(payload, open(out_path + ".tmp", "w"), indent=1)
    os.replace(out_path + ".tmp", out_path)
    json.dump(state, open(state_path + ".tmp", "w"))
    os.replace(state_path + ".tmp", state_path)
    print(f"ad_urls: {len(ads)} resolved, {len(payload['unresolved'])} unresolved, via {payload['via']}")


if __name__ == "__main__":
    main()
