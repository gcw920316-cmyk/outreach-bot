#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""7x24 outbound outreach daemon. Pure Python standard library, no API key, no subscription.

The AI brain (WorkBuddy) generates content_pack.json offline; this process only
executes the mechanical loop every 10 minutes via Windows Task Scheduler.

Usage:
  python outreach_daemon.py --init                  create config / content pack / sample CSV
  python outreach_daemon.py --import leads.csv      import leads into local SQLite
  python outreach_daemon.py --once                  one tick (inbox replies + scheduled send)
  python outreach_daemon.py --once --dry-run        simulate without SMTP/IMAP traffic
  python outreach_daemon.py --status                show counters
"""

import argparse
import csv
import email
import imaplib
import json
import os
import random
import re
import smtplib
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from email import policy
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
PACK_PATH = os.path.join(BASE_DIR, "content_pack.json")
DB_PATH = os.path.join(BASE_DIR, "outreach_state.sqlite3")
LOG_PATH = os.path.join(BASE_DIR, "outreach.log")
SAMPLE_CSV = os.path.join(BASE_DIR, "leads_sample.csv")

DEFAULT_CONFIG = {
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 465,
    "smtp_ssl": True,
    "imap_host": "imap.gmail.com",
    "imap_port": 993,
    "email": "you@gmail.com",
    "app_password": "REPLACE_ME",
    "from_name": "Your Name",
    "daily_limit": 35,
    "min_interval_sec": 90,
    "target_utc_offset": -5,
    "office_start_hour": 9,
    "office_end_hour": 17,
    "reply_enabled": True,
    "test_mode": True,
}

DEFAULT_PACK = {
    "subject": "Quick idea for {business}",
    "body": (
        "Hi {first_name},\n\n"
        "I was looking at {business} in {city} and noticed {signal_sentence}.\n\n"
        "I went ahead and built a mobile-friendly page with online booking using your "
        "business name, so customers can book in under 30 seconds: {sample_url}\n\n"
        "It is ready to go live. Would you like me to publish it for you this week?\n\n"
        "Best,\n{from_name}"
    ),
    "price": "$199",
    "monthly_price": "$49/mo",
    "stripe_link": "https://buy.stripe.com/REPLACE_ME",
    "sample_url_template": "https://REPLACE_ME.pages.dev/{slug}/",
    "replies": {
        "interested": {
            "subject": "Re: {subject}",
            "body": (
                "Great — here is the secure link to get started: {stripe_link}\n\n"
                "Once payment goes through I will publish your page within 48 hours "
                "and send you the live link.\n\n{from_name}"
            ),
        },
        "price": {
            "subject": "Re: {subject}",
            "body": (
                "It is {price} for the setup (mobile page + online booking), then "
                "{monthly_price} for hosting and updates. You can get started here: "
                "{stripe_link}\n\n{from_name}"
            ),
        },
        "sample": {
            "subject": "Re: {subject}",
            "body": (
                "Here is the preview with your business name on it: {sample_url}\n\n"
                "If it looks good, you can activate it here: {stripe_link}\n\n{from_name}"
            ),
        },
    },
}

UNSUB_RE = re.compile(
    r"\b(unsubscribe|opt[\s-]?out|remove me|don'?t email|do not email|"
    r"stop emailing|not interested|no thanks|take me off)\b",
    re.I,
)
INTEREST_RE = re.compile(
    r"\b(yes|interested|sounds good|let'?s do it|go ahead|send (it|the link|payment)|"
    r"how do we start|let'?s talk|book it|sign me up|sure|okay|ok)\b",
    re.I,
)
PRICE_RE = re.compile(r"\b(price|pricing|cost|how much|quote|fee|budget)\b", re.I)
SAMPLE_RE = re.compile(r"\b(sample|example|demo|preview|show me|see it|link)\b", re.I)


def log(message):
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), message)
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def load_json(path, default):
    if not os.path.exists(path):
        return dict(default)
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS leads (
            email TEXT PRIMARY KEY,
            business TEXT DEFAULT '',
            first_name TEXT DEFAULT '',
            city TEXT DEFAULT '',
            website TEXT DEFAULT '',
            signal_sentence TEXT DEFAULT '',
            slug TEXT DEFAULT '',
            status TEXT DEFAULT 'new',
            added_at TEXT,
            sent_at TEXT,
            updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT,
            direction TEXT,
            category TEXT,
            subject TEXT,
            body TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS blacklist (
            email TEXT PRIMARY KEY,
            reason TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS processed_uids (
            uid TEXT PRIMARY KEY,
            created_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status, added_at);
        CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at);
        """
    )
    return conn


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def target_now(cfg):
    offset = float(cfg.get("target_utc_offset", 0))
    return datetime.now(timezone.utc) + timedelta(hours=offset)


def slugify(text):
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:48]


class SafeDict(dict):
    def __missing__(self, key):
        return ""


def render(template, ctx):
    try:
        return template.format_map(SafeDict(ctx))
    except (ValueError, KeyError):
        return template


def build_context(cfg, pack, lead, extra=None):
    slug = lead["slug"] or slugify(lead["business"]) or slugify(lead["email"].split("@")[0])
    ctx = SafeDict(
        {
            "business": lead["business"] or lead["email"].split("@")[0],
            "first_name": lead["first_name"] or "there",
            "city": lead["city"] or "your area",
            "website": lead["website"],
            "signal_sentence": lead["signal_sentence"] or "I noticed your online presence could use a quick upgrade",
            "slug": slug,
            "sample_url": pack.get("sample_url_template", "").format_map(SafeDict({"slug": slug})),
            "price": pack.get("price", "$199"),
            "monthly_price": pack.get("monthly_price", "$49/mo"),
            "stripe_link": pack.get("stripe_link", ""),
            "stripe_monthly_link": pack.get("stripe_monthly_link", pack.get("stripe_link", "")),
            "from_name": cfg.get("from_name", ""),
            "subject": "",
        }
    )
    if extra:
        ctx.update(extra)
    return ctx


VARIANT_RULES = (
    ("ortho", re.compile(r"ortho|braces|align", re.I)),
    ("pediatric", re.compile(r"pediatric|kids|children|child\b", re.I)),
    ("implant", re.compile(r"implant|oral surg|surg", re.I)),
    ("cosmetic", re.compile(r"cosmetic|smile|veneer|whitening|aesthetic|esthetics", re.I)),
)


def pick_variant(lead, pack):
    """Return the tailored copy variant for a lead based on its practice name.

    Falls back to the pack's `default` variant when nothing matches, so adding
    new variants to content_pack.json is all that is needed to extend targeting.
    """
    variants = pack.get("variants") or {}
    if not variants:
        return None
    text = lead["business"] or ""
    for key, rx in VARIANT_RULES:
        if rx.search(text) and key in variants:
            return variants[key]
    return variants.get("default")


def send_mail(cfg, to_addr, subject, body, in_reply_to=None):
    msg = EmailMessage()
    msg["From"] = formataddr((cfg["from_name"], cfg["email"]))
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=cfg["email"].split("@")[-1])
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)

    actual_to = cfg["email"] if cfg.get("test_mode") else to_addr
    if actual_to != to_addr:
        msg.replace_header("To", actual_to)
        log("TEST_MODE: redirecting mail for %s -> %s" % (to_addr, actual_to))

    if cfg["smtp_ssl"]:
        server = smtplib.SMTP_SSL(cfg["smtp_host"], int(cfg["smtp_port"]), timeout=30)
    else:
        server = smtplib.SMTP(cfg["smtp_host"], int(cfg["smtp_port"]), timeout=30)
        server.starttls()
    server.login(
        cfg.get("smtp_user") or cfg["email"],
        cfg.get("smtp_password") or cfg["app_password"],
    )
    server.send_message(msg)
    server.quit()


def credentials_ready(cfg):
    return (
        cfg.get("app_password")
        and cfg["app_password"] != "REPLACE_ME"
        and cfg.get("email")
        and cfg["email"] != "you@gmail.com"
    )


def decode_part(part):
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def extract_text(msg):
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(
                part.get("Content-Disposition") or ""
            ):
                return decode_part(part)
        return ""
    return decode_part(msg)


def decode_header_text(value):
    try:
        return str(make_header(decode_header(value or "")))
    except Exception:
        return str(value or "")


def classify(body):
    text = (body or "").strip()
    if UNSUB_RE.search(text):
        return "unsubscribe"
    if INTEREST_RE.search(text):
        return "interested"
    if PRICE_RE.search(text):
        return "price"
    if SAMPLE_RE.search(text):
        return "sample"
    return "manual"


def process_inbox(conn, cfg, pack, dry_run=False):
    if not cfg.get("reply_enabled") or dry_run or not credentials_ready(cfg):
        return
    try:
        imap = imaplib.IMAP4_SSL(cfg["imap_host"], int(cfg["imap_port"]), timeout=30)
        imap.login(cfg["email"], cfg["app_password"])
        imap.select("INBOX", readonly=True)
    except Exception as exc:
        log("IMAP connect failed: %s" % exc)
        return

    try:
        status, data = imap.search(None, "UNSEEN")
        if status != "OK" or not data or not data[0]:
            return
        uids = [u.decode() for u in data[0].split()]
        for uid in uids:
            exists = conn.execute("SELECT 1 FROM processed_uids WHERE uid=?", (uid,)).fetchone()
            if exists:
                continue
            _, raw = imap.fetch(uid.encode(), "(RFC822)")
            if not raw or not raw[0]:
                continue
            msg = email.message_from_bytes(raw[0][1], policy=policy.default)
            body = extract_text(msg)
            sender = parseaddr(str(msg["From"]))[1].strip().lower()
            subject = decode_header_text(msg["Subject"])
            # Ignore automated / transactional notifications (Google, PayPal, etc.)
            # so they never pollute the manual queue or opt-out blacklist.
            if any(tok in sender for tok in ("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster")):
                conn.execute(
                    "INSERT OR IGNORE INTO processed_uids(uid, created_at) VALUES (?, ?)",
                    (uid, now_iso()),
                )
                continue
            row_known = conn.execute("SELECT 1 FROM leads WHERE email=?", (sender,)).fetchone()
            if not row_known and ("google.com" in sender or "paypal." in sender or "accounts.google" in sender):
                conn.execute(
                    "INSERT OR IGNORE INTO processed_uids(uid, created_at) VALUES (?, ?)",
                    (uid, now_iso()),
                )
                continue
            category = classify(body)
            row = conn.execute("SELECT * FROM leads WHERE email=?", (sender,)).fetchone()
            # Only a real lead in our database can opt out. Newsletters and
            # platform notifications also carry "unsubscribe" links; never
            # let them pollute the opt-out blacklist or the reply queue.
            if category == "unsubscribe" and not row:
                conn.execute(
                    "INSERT OR IGNORE INTO processed_uids(uid, created_at) VALUES (?, ?)",
                    (uid, now_iso()),
                )
                log("IGNORED non-lead unsubscribe %s" % sender)
                continue
            conn.execute(
                "INSERT OR IGNORE INTO processed_uids(uid, created_at) VALUES (?, ?)",
                (uid, now_iso()),
            )
            conn.execute(
                "INSERT INTO events(email, direction, category, subject, body, created_at) "
                "VALUES (?, 'inbound', ?, ?, ?, ?)",
                (sender, category, subject, body[:4000], now_iso()),
            )

            if category == "unsubscribe":
                conn.execute(
                    "INSERT OR REPLACE INTO blacklist(email, reason, created_at) VALUES (?, ?, ?)",
                    (sender, "reply opt-out", now_iso()),
                )
                conn.execute(
                    "UPDATE leads SET status='optout', updated_at=? WHERE email=?",
                    (now_iso(), sender),
                )
                log("OPT-OUT %s" % sender)
                continue

            if row and category in ("interested", "price", "sample"):
                template = pack.get("replies", {}).get(category)
                if template:
                    extra = {"subject": subject}
                    if category == "price":
                        extra["subject"] = subject if subject.lower().startswith("re:") else "Re: " + subject
                    ctx = build_context(cfg, pack, row, extra)
                    reply_subject = render(template["subject"], ctx)
                    reply_body = render(template["body"], ctx)
                    try:
                        send_mail(
                            cfg,
                            sender,
                            reply_subject,
                            reply_body,
                            in_reply_to=str(msg["Message-ID"] or "").strip() or None,
                        )
                        conn.execute(
                            "INSERT INTO events(email, direction, category, subject, body, created_at) "
                            "VALUES (?, 'outbound', ?, ?, ?, ?)",
                            (sender, "auto_reply_" + category, reply_subject, reply_body[:4000], now_iso()),
                        )
                        new_status = "qualified" if category == "interested" else "replied"
                        conn.execute(
                            "UPDATE leads SET status=?, updated_at=? WHERE email=?",
                            (new_status, now_iso(), sender),
                        )
                        log("AUTO-REPLY [%s] -> %s" % (category, sender))
                    except Exception as exc:
                        log("AUTO-REPLY failed for %s: %s" % (sender, exc))
            else:
                if row:
                    conn.execute(
                        "UPDATE leads SET status='needs_review', updated_at=? WHERE email=?",
                        (now_iso(), sender),
                    )
                log("NEEDS REVIEW [%s] from %s" % (category, sender))
            conn.commit()
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def effective_daily_limit(conn, cfg):
    """Daily quota for today, ramping automatically via warmup_schedule.

    warmup_schedule e.g. [5, 10, 20, 35]: day 0 (first send day) -> 5,
    day 1 -> 10, day 2 -> 20, day 3+ -> 35. Falls back to daily_limit
    when no schedule is configured.
    """
    sched = cfg.get("warmup_schedule") or []
    if not sched:
        return int(cfg.get("daily_limit", 35))
    offset = float(cfg.get("target_utc_offset", 0))
    override = cfg.get("warmup_start")
    if override:
        try:
            first_day = date.fromisoformat(override)
        except ValueError:
            first_day = None
    else:
        first_day = None
    if first_day is None:
        row = conn.execute(
            "SELECT MIN(created_at) AS t FROM events WHERE direction='outbound' "
            "AND category='initial'"
        ).fetchone()
        first = row["t"] if row else None
        if not first:
            return int(sched[0])
        try:
            first_dt = datetime.fromisoformat(first)
            if first_dt.tzinfo is None:
                first_dt = first_dt.replace(tzinfo=timezone.utc)
            first_day = (first_dt + timedelta(hours=offset)).date()
        except ValueError:
            return int(sched[0])
    days = max(0, (target_now(cfg).date() - first_day).days)
    return int(sched[min(days, len(sched) - 1)])


def sent_today(conn, cfg):
    day = target_now(cfg).strftime("%Y-%m-%d")
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM events WHERE direction='outbound' "
        "AND category='initial' AND created_at LIKE ?",
        (day + "%",),
    ).fetchone()
    return int(row["n"])


def seconds_since_last_send(conn):
    row = conn.execute(
        "SELECT created_at FROM events WHERE direction='outbound' "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not row:
        return 10 ** 9
    try:
        last = datetime.fromisoformat(row["created_at"])
        return (datetime.now(timezone.utc) - last).total_seconds()
    except ValueError:
        return 10 ** 9


def in_office_hours(cfg):
    local = target_now(cfg)
    if local.strftime("%Y-%m-%d") in (cfg.get("holidays") or []):
        return False
    start = int(cfg.get("office_start_hour", 9))
    end = int(cfg.get("office_end_hour", 17))
    return start <= local.hour < end and local.weekday() < 5


def pick_next_lead(conn):
    return conn.execute(
        """
        SELECT l.* FROM leads l
        WHERE l.status='new'
          AND NOT EXISTS (SELECT 1 FROM blacklist b WHERE b.email=l.email)
        ORDER BY l.added_at ASC LIMIT 1
        """
    ).fetchone()


def kv_get(conn, key, default=None):
    try:
        row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default
    except Exception:
        return default


def kv_set(conn, key, value):
    conn.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES (?,?)", (key, value))
    conn.commit()


def smtp_blocked(conn):
    until = kv_get(conn, "smtp_blocked_until")
    if not until:
        return None
    try:
        if datetime.now(timezone.utc) < datetime.fromisoformat(until):
            return until
    except ValueError:
        pass
    return None


def tick(conn, cfg, pack, dry_run=False):
    log("TICK start | dry_run=%s | test_mode=%s" % (dry_run, cfg.get("test_mode")))
    if not credentials_ready(cfg) and not dry_run:
        log("STOP: set 'email' and 'app_password' in config.json first")
        return
    process_inbox(conn, cfg, pack, dry_run=dry_run)

    blocked = smtp_blocked(conn)
    if blocked and not dry_run:
        log("STOP: smtp temporarily blocked until %s" % blocked)
        return

    if not in_office_hours(cfg) and not dry_run:
        log("STOP: outside target office hours")
        return
    count = sent_today(conn, cfg)
    limit = effective_daily_limit(conn, cfg)
    if count >= limit and not dry_run:
        log("STOP: daily_limit reached (%d/%d)" % (count, limit))
        return
    gap = seconds_since_last_send(conn)
    min_gap = int(cfg["min_interval_sec"])
    if gap < min_gap and not dry_run:
        log("STOP: rate limit, %d seconds remaining" % int(min_gap - gap))
        return

    lead = pick_next_lead(conn)
    if not lead:
        log("STOP: no new leads in queue")
        return

    ctx = build_context(cfg, pack, lead)
    variant = pick_variant(lead, pack)
    subject = render((variant or {}).get("subject") or pack.get("subject", "Quick idea for {business}"), ctx)
    body = render((variant or {}).get("body") or pack.get("body", ""), ctx)
    if dry_run:
        log("DRY-RUN would send to %s | subject=%s" % (lead["email"], subject))
        log(body[:400])
        return
    try:
        send_mail(cfg, lead["email"], subject, body)
        conn.execute(
            "UPDATE leads SET status='sent', sent_at=?, updated_at=? WHERE email=?",
            (now_iso(), now_iso(), lead["email"]),
        )
        conn.execute(
            "INSERT INTO events(email, direction, category, subject, body, created_at) "
            "VALUES (?, 'outbound', 'initial', ?, ?, ?)",
            (lead["email"], subject, body[:4000], now_iso()),
        )
        conn.commit()
        log("SENT initial -> %s (%d/%d today)" % (lead["email"], count + 1, limit))
    except Exception as exc:
        msg = str(exc)
        log("SEND FAILED %s: %s" % (lead["email"], msg))
        if any(k in msg for k in ("Daily user sending limit", "5.4.5", "Message blocked", "5.7.1")):
            until = (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()
            kv_set(conn, "smtp_blocked_until", until)
            log("SMTP BLOCKED: pausing sends until %s" % until)
    time.sleep(random.uniform(1, 3))


def import_csv(conn, csv_path):
    inserted = 0
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            addr = (row.get("email") or "").strip().lower()
            if not addr or "@" not in addr:
                continue
            conn.execute(
                """
                INSERT OR IGNORE INTO leads
                (email, business, first_name, city, website, signal_sentence, slug,
                 status, added_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'new', ?, ?)
                """,
                (
                    addr,
                    (row.get("business") or "").strip(),
                    (row.get("first_name") or "").strip(),
                    (row.get("city") or "").strip(),
                    (row.get("website") or "").strip(),
                    (row.get("signal_sentence") or "").strip(),
                    (row.get("slug") or "").strip(),
                    now_iso(),
                    now_iso(),
                ),
            )
            inserted += 1
    conn.commit()
    total = conn.execute("SELECT COUNT(*) AS n FROM leads").fetchone()["n"]
    log("IMPORT file=%s | valid rows=%d | total leads in DB=%d" % (csv_path, inserted, total))


def show_status(conn, cfg):
    rows = conn.execute("SELECT status, COUNT(*) AS n FROM leads GROUP BY status").fetchall()
    counts = {r["status"]: r["n"] for r in rows}
    print("Target local time : %s (UTC%+g)" % (target_now(cfg).strftime("%Y-%m-%d %H:%M"), cfg["target_utc_offset"]))
    print("Office hours now  : %s" % in_office_hours(cfg))
    print("Sent today        : %d / %d" % (sent_today(conn, cfg), effective_daily_limit(conn, cfg)))
    print("Blacklisted       : %d" % conn.execute("SELECT COUNT(*) FROM blacklist").fetchone()[0])
    print("Leads by status   : %s" % json.dumps(counts, ensure_ascii=False))
    print("Pending review    : %d" % conn.execute(
        "SELECT COUNT(*) FROM events WHERE direction='inbound' AND category='manual'"
    ).fetchone()[0])
    print("Config ready      : %s" % credentials_ready(cfg))
    print("Test mode         : %s" % cfg.get("test_mode"))


def init_files():
    if not os.path.exists(CONFIG_PATH):
        save_json(CONFIG_PATH, DEFAULT_CONFIG)
        log("CREATED %s" % CONFIG_PATH)
    else:
        log("EXISTS  %s" % CONFIG_PATH)
    if not os.path.exists(PACK_PATH):
        save_json(PACK_PATH, DEFAULT_PACK)
        log("CREATED %s (edit with WorkBuddy-generated industry copy)" % PACK_PATH)
    else:
        log("EXISTS  %s" % PACK_PATH)
    if not os.path.exists(SAMPLE_CSV):
        with open(SAMPLE_CSV, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(
                fh,
                fieldnames=[
                    "email", "business", "first_name", "city", "website",
                    "signal_sentence", "slug",
                ],
            )
            writer.writeheader()
            writer.writerow(
                {
                    "email": "owner@example.com",
                    "business": "Bright Smile Dental",
                    "first_name": "Michael",
                    "city": "Austin",
                    "website": "https://example.com",
                    "signal_sentence": "your website does not offer online appointment booking",
                    "slug": "bright-smile-dental",
                }
            )
        log("CREATED %s" % SAMPLE_CSV)


def main():
    parser = argparse.ArgumentParser(description="7x24 zero-cost outreach daemon")
    parser.add_argument("--init", action="store_true", help="create config/pack/sample CSV")
    parser.add_argument("--import", dest="import_path", help="import leads CSV")
    parser.add_argument("--once", action="store_true", help="run one scheduler tick")
    parser.add_argument("--dry-run", action="store_true", help="do not send real mail")
    parser.add_argument("--status", action="store_true", help="show statistics")
    args = parser.parse_args()

    if args.init:
        init_files()
        return
    if not os.path.exists(CONFIG_PATH) or not os.path.exists(PACK_PATH):
        log("Config missing, run: python outreach_daemon.py --init")
        sys.exit(1)

    cfg = load_json(CONFIG_PATH, DEFAULT_CONFIG)
    pack = load_json(PACK_PATH, DEFAULT_PACK)
    conn = db()
    try:
        if args.import_path:
            import_csv(conn, args.import_path)
        if args.status or not args.once:
            show_status(conn, cfg)
        if args.once:
            tick(conn, cfg, pack, dry_run=args.dry_run)
            show_status(conn, cfg)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
