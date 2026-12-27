#!/usr/bin/env python3
"""
Enterpret-on-Enterpret outbound signal engine.

What it does
  1. Pulls live public customer feedback for each target account from that
     company's public Discourse community (free JSON endpoints, no API key).
  2. Re-fetches a small set of pinned, manually verified threads per account.
  3. Classifies every feedback record into an Adaptive-Taxonomy-style theme
     with a deterministic keyword classifier, and scores urgency.
  4. Scores each account, picks verbatim evidence, and drafts a first-touch
     email that uses the account's own users' words to invite the team to
     Enterpret's 30-day free trial.
  5. Writes signals_output.json (account briefs for Salesforce, Monaco or an
     AE Slack alert) and signals_output.csv (Clay, Salesforce or Monaco import).

Cost: $0. Standard library plus requests. No paid APIs.
Reproducibility: every live response is cached under cache/. If a live fetch
fails (network, rate limit, block), the engine falls back to the cached copy
and marks the record source as "cache" in the output.

Usage:
  python3 enterpret_signal_engine.py              # live fetch, cache fallback
  python3 enterpret_signal_engine.py --offline    # use cache only
"""

import argparse
import csv
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import time

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "cache")
CONFIG_PATH = os.path.join(BASE_DIR, "accounts.json")
JSON_OUT = os.path.join(BASE_DIR, "signals_output.json")
CSV_OUT = os.path.join(BASE_DIR, "signals_output.csv")

USER_AGENT = "Mozilla/5.0 (compatible; enterpret-signal-engine/1.0; research)"
TOPICS_PER_SOURCE = 30
MAX_TOPIC_AGE_DAYS = 120

# Adaptive-Taxonomy-style theme buckets. Order matters only for tie breaks.
THEMES = {
    "Reliability/Bugs": [
        "bug", "error", "broken", "fails", "failed", "failing", "failure", "crash",
        "outage", "down", "timeout", "times out", "not working", "doesn't work",
        "no longer", "regression", "stuck", "slow", "slowed", "429", "503", "500",
        "stopped", "data loss", "deleted", "rate limited", "unreachable", "issue",
    ],
    "Pricing/Billing Friction": [
        "billing", "charged", "charge", "refund", "pricing", "price", "invoice",
        "execution limit", "limit reached", "plan", "credits", "cost", "expensive",
        "subscription", "upgrade", "quota", "allowance",
    ],
    "Workflow/Integration Gaps": [
        "integration", "integrate", "webhook", "api", "embed", "iframe", "connector",
        "plugin", "mcp", "trigger", "node", "credentials", "oauth", "sdk", "export",
        "import", "sync", "feature request", "please add", "support for",
    ],
    "Onboarding/UX": [
        "onboarding", "sign up", "signup", "sign-up", "getting started", "editor",
        "ui", "confusing", "documentation", "docs", "can't find", "cannot find",
        "where can i", "how do i", "setup", "set up", "account does not exist",
    ],
}

# Urgency cues raise the per-record urgency score.
URGENCY_CUES = {
    "production": 3, "live app": 3, "urgent": 3, "critical": 3, "data loss": 4,
    "outage": 3, "customers": 2, "blocked": 2, "stuck": 2, "no update": 2,
    "escalated": 2, "breaking": 3, "down": 2, "losing": 2, "can't": 1, "cannot": 1,
}

# Staff and bot authors are skipped so we only score customer voices.
STAFF_HINTS = ["_bot", "team", "system", "discourse"]


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def cache_path(url):
    h = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    return os.path.join(CACHE_DIR, f"{h}.json")


def fetch_json(url, offline=False, log=None):
    """Fetch JSON live, cache it, and fall back to cache on failure."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    cp = cache_path(url)
    if not offline and requests is not None:
        for attempt in range(2):
            try:
                r = requests.get(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/json"}, timeout=25)
                if r.status_code == 200:
                    data = r.json()
                    with open(cp, "w", encoding="utf-8") as f:
                        json.dump({"url": url, "fetched_at": now_utc().isoformat(),
                                   "data": data}, f)
                    return data, "live"
                if log is not None:
                    log.append(f"{url} -> HTTP {r.status_code}")
                if r.status_code in (429, 500, 502, 503):
                    time.sleep(2)
                    continue
                break
            except Exception as e:  # network error, bad JSON
                if log is not None:
                    log.append(f"{url} -> {type(e).__name__}: {e}")
                time.sleep(1)
    if os.path.exists(cp):
        with open(cp, encoding="utf-8") as f:
            return json.load(f)["data"], "cache"
    return None, "missing"


def strip_html(cooked):
    text = re.sub(r"<[^>]+>", " ", cooked or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def ascii_punct(text):
    """Normalize typographic punctuation to ASCII so outputs stay dash clean."""
    repl = {
        "\u2014": " - ", "\u2013": "-", "\u2012": "-", "\u2015": " - ",
        "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
        "\u2026": "...", "\u00a0": " ", "\u2192": "->",
    }
    for k, v in repl.items():
        text = text.replace(k, v)
    return text


def parse_ts(s):
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def count_hits(text, terms):
    hits = []
    low = " " + text.lower() + " "
    for t in terms:
        if " " in t or "-" in t or not t.isalnum():
            if t in low:
                hits.append(t)
        else:
            if re.search(r"\b" + re.escape(t) + r"\b", low):
                hits.append(t)
    return hits


def classify(text, category_hint=""):
    scores = {}
    for theme, terms in THEMES.items():
        scores[theme] = len(count_hits(text, terms))
    hint = category_hint.lower()
    if "bug" in hint or "known-issues" in hint or "support" in hint:
        scores["Reliability/Bugs"] += 1
    if "feature" in hint or "idea" in hint:
        scores["Workflow/Integration Gaps"] += 1
    if "billing" in hint:
        scores["Pricing/Billing Friction"] += 2
    best = max(scores, key=lambda k: (scores[k], -list(THEMES).index(k)))
    if scores[best] == 0:
        return "Uncategorized", scores
    return best, scores


def urgency(text, posts_count, likes, age_days):
    score = 1
    low = text.lower()
    for cue, w in URGENCY_CUES.items():
        if cue in low:
            score += w
    score += min(posts_count or 0, 20) * 0.15
    score += min(likes or 0, 20) * 0.1
    if age_days is not None:
        if age_days <= 14:
            score += 2
        elif age_days <= 45:
            score += 1
    return round(min(score, 10), 2)


def is_staff(username, name):
    u = (username or "").lower()
    return any(h in u for h in STAFF_HINTS)


def topic_first_post(host, topic_id, offline, log):
    data, mode = fetch_json(f"https://{host}/t/{topic_id}.json", offline, log)
    if not data:
        return None, mode
    posts = (data.get("post_stream") or {}).get("posts") or []
    if not posts:
        return None, mode
    first = posts[0]
    return {
        "topic_id": topic_id,
        "title": data.get("title") or "",
        "slug": data.get("slug") or "",
        "created_at": data.get("created_at") or first.get("created_at"),
        "posts_count": data.get("posts_count") or len(posts),
        "like_count": data.get("like_count") or 0,
        "category_id": data.get("category_id"),
        "author": first.get("username"),
        "body": strip_html(first.get("cooked")),
        "url": f"https://{host}/t/{data.get('slug')}/{topic_id}",
        "fetch_mode": mode,
    }, mode


def collect_account(acct, offline, log):
    host = acct["forum_host"]
    seen = {}
    modes = set()
    for src in acct["sources"]:
        data, mode = fetch_json(src, offline, log)
        modes.add(mode)
        if not data:
            continue
        topics = (data.get("topic_list") or {}).get("topics") or []
        cat_hint = src
        for t in topics[:TOPICS_PER_SOURCE]:
            if t.get("pinned") or t.get("archetype") not in (None, "regular"):
                continue
            tid = t["id"]
            if tid in seen:
                continue
            created = parse_ts(t.get("created_at") or "")
            age = (now_utc() - created).days if created else None
            if age is not None and age > MAX_TOPIC_AGE_DAYS:
                continue
            rec, m = topic_first_post(host, tid, offline, log)
            modes.add(m)
            if rec:
                rec["source_listing"] = src
                rec["pinned_verified"] = False
                seen[tid] = rec
            time.sleep(0.25)
    for tid in acct.get("pinned_topic_ids", []):
        rec, m = topic_first_post(host, tid, offline, log)
        modes.add(m)
        if rec:
            rec["source_listing"] = "pinned_verified_thread"
            rec["pinned_verified"] = True
            seen[tid] = rec
        time.sleep(0.25)
    records = [r for r in seen.values() if not is_staff(r.get("author"), None)]
    return records, sorted(modes)


def excerpt(text, max_len=260):
    text = ascii_punct(text)
    if len(text) <= max_len:
        return text
    cut = text[:max_len]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    if end > 80:
        return cut[: end + 1]
    return cut.rsplit(" ", 1)[0] + "..."


def short_quote(text, max_len=200):
    """Pick a short verbatim sentence that reads like a complaint or request.

    Skips greetings, screenshot alt text and sentences that only make sense
    with the previous sentence. Scores candidate sentences by complaint cues.
    """
    text = ascii_punct(text)
    text = re.sub(r"Screenshot[^.]*?\d+\s*[x\u00d7]\s*\d+\s*KB", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", text) if x.strip()]
    strong = ["can't", "cannot", "unable", "fail", "error", "bug", "stuck", "slow",
              "broken", "not working", "no longer", "stopped", "deleted", "missing",
              "doesn't", "does not", "didn't", "won't", "never", "limit", "429",
              "outage", "down", "please add", "regression", "issue"]
    weak_start = ("hi ", "hello", "hey ", "thanks", "thank you", "this does not happen",
                  "this doesn't happen", "describe the problem")

    def ok(x):
        xl = x.lower()
        if not (30 <= len(x) <= max_len):
            return False
        if xl.startswith(weak_start):
            return False
        if xl.startswith("could you") or xl.startswith("can you"):
            return False
        return True

    best, best_score = None, 0
    for i, x in enumerate(sentences):
        if not ok(x):
            continue
        xl = x.lower()
        sc = sum(2 for c in strong if c in xl)
        if "?" in x:
            sc -= 1
        sc -= i * 0.05
        if sc > best_score:
            best, best_score = x, sc
    if best:
        return best
    for x in sentences:
        if ok(x):
            return x
    return excerpt(text, max_len)


def score_records(records):
    out = []
    for r in records:
        text = f"{r['title']}. {r['body']}"
        theme, theme_scores = classify(text, r.get("source_listing", ""))
        created = parse_ts(r.get("created_at") or "")
        age = (now_utc() - created).days if created else None
        u = urgency(text, r.get("posts_count"), r.get("like_count"), age)
        out.append({
            "topic_id": r["topic_id"],
            "title": ascii_punct(r["title"]),
            "url": r["url"],
            "created_at": (r.get("created_at") or "")[:10],
            "age_days": age,
            "posts_count": r.get("posts_count"),
            "like_count": r.get("like_count"),
            "theme": theme,
            "theme_scores": theme_scores,
            "urgency": u,
            "pinned_verified": r.get("pinned_verified", False),
            "fetch_mode": r.get("fetch_mode"),
            "excerpt": excerpt(r["body"]),
            "short_quote": short_quote(r["body"]),
            "body_norm": ascii_punct(r["body"]),
        })
    return out


def account_score(scored):
    if not scored:
        return 0.0
    friction = [s for s in scored if s["theme"] != "Uncategorized"]
    volume = min(len(friction), 30) / 30 * 40
    avg_urg = sum(s["urgency"] for s in friction) / max(len(friction), 1)
    urgency_part = avg_urg / 10 * 35
    recent = sum(1 for s in friction if s["age_days"] is not None and s["age_days"] <= 30)
    recency_part = min(recent, 15) / 15 * 25
    return round(volume + urgency_part + recency_part, 1)


def theme_breakdown(scored):
    counts = {t: 0 for t in list(THEMES) + ["Uncategorized"]}
    for s in scored:
        counts[s["theme"]] += 1
    return counts


def pick_evidence(scored, pinned_ids):
    pinned = [s for s in scored if s["topic_id"] in pinned_ids]
    pinned.sort(key=lambda s: pinned_ids.index(s["topic_id"]))
    rest = [s for s in scored if s["topic_id"] not in pinned_ids and s["theme"] != "Uncategorized"]
    rest.sort(key=lambda s: s["urgency"], reverse=True)
    return pinned, rest[:3]


def draft_email(acct, evidence):
    top = evidence[0] if evidence else None
    second = evidence[1] if len(evidence) > 1 else None
    name = acct["account"]
    subject = f"{name} community thread: \"{top['title'][:70]}\"" if top else f"{name} customer feedback"
    lines = [f"Hi [first name],", ""]
    if top:
        lines.append(
            f"{'An' if name[0].lower() in 'aeiou' or name == 'n8n' else 'A'} {name} user posted this on your community forum on {top['created_at']}: \"{top['short_quote']}\" ({top['url']})"
        )
    if second:
        lines.append(
            f"A separate thread from {second['created_at']} says: \"{second['short_quote']}\" ({second['url']})"
        )
    lines.append("")
    lines.append(
        f"Posts like these sit next to support tickets and reviews, and they are easy to miss until the same theme shows up across sources. Enterpret pulls feedback from 60+ sources into one Adaptive Taxonomy, so product and support teams can see which problems are spreading and who is reporting them."
    )
    lines.append("")
    lines.append(
        f"Your team can try Enterpret free for 30 days with a work email, no sales call and no credit card, for up to 100 people. If it helps, I can put together a short readout of the public {name} community threads grouped by theme before you start."
    )
    lines.append("")
    lines.append("Worth a look?")
    lines.append("")
    lines.append("Suraj Santlani")
    body = "\n".join(lines)
    return ascii_punct(subject), ascii_punct(body)


def slack_alert(brief):
    ev = brief["evidence_verified"][0] if brief["evidence_verified"] else None
    parts = [
        f"*{brief['account']}* signal score {brief['account_signal_score']}",
        f"Top theme: {brief['top_theme']}",
        f"Who to call: {brief['decision_maker']['title']}",
    ]
    if ev:
        parts.append(f"Evidence: \"{ev['short_quote']}\" {ev['url']}")
    return " | ".join(parts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true", help="use cached responses only")
    args = ap.parse_args()

    with open(CONFIG_PATH, encoding="utf-8") as f:
        config = json.load(f)

    log = []
    briefs = []
    for acct in config["accounts"]:
        records, modes = collect_account(acct, args.offline, log)
        scored = score_records(records)
        pinned, top_live = pick_evidence(scored, acct.get("pinned_topic_ids", []))
        # Use the manually verified verbatim quote for pinned threads, but only
        # if it still appears in the live fetched post body.
        for s_ in pinned:
            q = (acct.get("pinned_quotes") or {}).get(str(s_["topic_id"]))
            if q and q in s_["body_norm"]:
                s_["short_quote"] = q
                s_["quote_check"] = "verified_quote_found_in_live_post"
            elif q:
                s_["quote_check"] = "WARNING_verified_quote_not_found_in_live_post"
        for s_ in scored:
            s_.pop("body_norm", None)
        breakdown = theme_breakdown(scored)
        themed = {k: v for k, v in breakdown.items() if k != "Uncategorized"}
        top_theme = max(themed, key=themed.get) if any(themed.values()) else "Uncategorized"
        pinned_theme_counts = {}
        for s in pinned:
            pinned_theme_counts[s["theme"]] = pinned_theme_counts.get(s["theme"], 0) + 1
        subject, body = draft_email(acct, pinned if pinned else top_live)
        brief = {
            "account": acct["account"],
            "domain": acct["domain"],
            "stage": acct["stage"],
            "icp_fit": acct["icp_fit"],
            "feedback_source": f"https://{acct['forum_host']}/",
            "fetch_modes": modes,
            "records_analyzed": len(scored),
            "account_signal_score": account_score(scored),
            "theme_breakdown": breakdown,
            "top_theme": top_theme,
            "decision_maker": acct["decision_maker"],
            "evidence_verified": pinned,
            "top_live_signals": top_live,
            "first_touch_subject": subject,
            "first_touch_body": body,
            "routing": {
                "crm": "Salesforce account + Monaco sequence enrollment",
                "owner_hint": "AE or BDR covering developer tools and AI-native accounts",
            },
        }
        brief["slack_alert"] = slack_alert(brief)
        briefs.append(brief)
        print(f"{acct['account']}: {len(scored)} records, modes={modes}, score={brief['account_signal_score']}, top theme={top_theme}, verified evidence={len(pinned)}")

    briefs_sorted = sorted(briefs, key=lambda b: b["account_signal_score"], reverse=True)
    output = {
        "generated_at": now_utc().isoformat(),
        "engine": "enterpret_signal_engine.py",
        "mode": "offline" if args.offline else "live_with_cache_fallback",
        "notes": [
            "Public Discourse community forums only. Reddit JSON endpoints returned HTTP 403 from this machine, and the GitHub REST API was rate limited, so neither is used.",
            "Quotes are verbatim excerpts from the first post of each public thread, with typographic punctuation normalized to ASCII.",
            "Scores are heuristic and meant for ranking accounts, not as a measure of Enterpret product performance.",
        ],
        "fetch_log": log,
        "accounts": briefs_sorted,
    }
    with open(JSON_OUT, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, ensure_ascii=True)

    fields = [
        "rank", "account", "domain", "account_signal_score", "records_analyzed",
        "top_theme", "verified_signal_1_theme", "verified_signal_1_quote", "verified_signal_1_url",
        "verified_signal_1_date", "verified_signal_2_quote", "verified_signal_2_url",
        "verified_signal_2_date", "decision_maker_title", "first_touch_subject", "first_touch_body", "slack_alert",
    ]
    with open(CSV_OUT, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for i, b in enumerate(briefs_sorted, 1):
            ev = b["evidence_verified"]
            e1 = ev[0] if len(ev) > 0 else {}
            e2 = ev[1] if len(ev) > 1 else {}
            w.writerow({
                "rank": i,
                "account": b["account"],
                "domain": b["domain"],
                "account_signal_score": b["account_signal_score"],
                "records_analyzed": b["records_analyzed"],
                "top_theme": b["top_theme"],
                "verified_signal_1_theme": e1.get("theme", ""),
                "verified_signal_1_quote": e1.get("short_quote", ""),
                "verified_signal_1_url": e1.get("url", ""),
                "verified_signal_1_date": e1.get("created_at", ""),
                "verified_signal_2_quote": e2.get("short_quote", ""),
                "verified_signal_2_url": e2.get("url", ""),
                "verified_signal_2_date": e2.get("created_at", ""),
                "decision_maker_title": b["decision_maker"]["title"],
                "first_touch_subject": b["first_touch_subject"],
                "first_touch_body": b["first_touch_body"],
                "slack_alert": b["slack_alert"],
            })
    print(f"wrote {JSON_OUT}")
    print(f"wrote {CSV_OUT}")
    if log:
        print("fetch log:")
        for line in log[:20]:
            print("  ", line)
    empty = [b["account"] for b in briefs if b["records_analyzed"] == 0 or len(b["evidence_verified"]) < 2]
    if empty:
        print("WARNING: incomplete accounts:", empty)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
