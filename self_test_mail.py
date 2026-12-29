#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cloud runner SMTP/IMAP self-test. Sends one mail to the owner only; never touches leads or state DB."""
import datetime
import imaplib
import json
import os
import sys

import outreach_daemon as d


def main():
    with open("config.json", encoding="utf-8") as f:
        cfg = json.load(f)
    pw = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if pw:
        cfg["app_password"] = pw
    if not d.credentials_ready(cfg):
        print("SELFTEST FAIL: credentials not ready")
        return 1

    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    subject = "GitHub Actions SMTP self-test %s" % stamp
    body = (
        "Cloud runner SMTP self-test succeeded.\n"
        "Timestamp: %s\n"
        "SMTP: %s:%s (SSL=%s)\n"
        "No leads were contacted and no state was modified.\n"
        % (stamp, cfg["smtp_host"], cfg["smtp_port"], cfg["smtp_ssl"])
    )
    d.send_mail(cfg, cfg["email"], subject, body)
    print("SELFTEST SMTP OK ->", cfg["email"], "|", subject)

    imap = imaplib.IMAP4_SSL(cfg["imap_host"], int(cfg["imap_port"]), timeout=30)
    imap.login(cfg["email"], cfg["app_password"])
    st, _ = imap.select("INBOX", readonly=True)
    st2, data = imap.search(None, "ALL")
    uids = data[0].split() if data and data[0] else []
    count = 0
    for uid in uids[-20:]:
        st3, meta = imap.fetch(uid, "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
        if meta and meta[0] and isinstance(meta[0], tuple):
            head = meta[0][1].decode("utf-8", "replace")
            if "GitHub Actions SMTP self-test" in head:
                count += 1
    imap.logout()
    print("SELFTEST IMAP OK | select=%s | recent self-test mails=%d" % (st, count))
    return 0


if __name__ == "__main__":
    sys.exit(main())
