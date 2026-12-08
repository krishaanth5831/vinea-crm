#!/usr/bin/env python3
"""The bookkeeping half of /send-drafts and /post-meeting.

Claude sends a draft through the Gmail connector; this CLI then records it:
the ledger item becomes "sent" and the CRM gets the touch, stage and next
follow-up date (or, for the weekly investor update, a touch on every
recipient).

    python -m automation.drafts list                     # drafts waiting for approval
    python -m automation.drafts sent 2026-12-07-morning-brief#3
    python -m automation.drafts skip 2026-12-07-morning-brief#4
    python -m automation.drafts add --person 12 --to a@b.c --subject S --summary X \
        --gmail-draft-id r123 --body-file f.txt [--thread-id t] [--kind post_meeting]
    python -m automation.drafts log-meeting --person 12 --summary-file s.txt \
        [--transcript-file t.txt] [--next-step "..."] [--next-date YYYY-MM-DD] [--channel video] [--at "YYYY-MM-DD HH:MM"]
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

from automation import common as cm
from automation.common import db


# Only after these is "no reply? call/follow up in a week" the right next step.
COLD_KINDS = {"follow_up", "last_email", "warm_nudge"}


def _find(ref: str) -> tuple[Path, dict, dict]:
    name, _, n = ref.partition("#")
    path = cm.RUNS_DIR / f"{name}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    for item in data.get("drafts", []):
        if str(item.get("n")) == n:
            return path, data, item
    raise SystemExit(f"no draft {ref}")


def cmd_list(_args) -> None:
    items = cm.open_ledger_items(days=21)
    if not items:
        print("No drafts waiting.")
        return
    for it in items:
        ref = f"{it['ledger'][:-5]}#{it['n']}"
        to = ", ".join(it.get("to") or [])
        extra = f" (+{len(it['bcc_person_ids'])} in Bcc)" if it.get("bcc_person_ids") else ""
        print(f"{ref}\t{it['kind']}\tto {to}{extra}\tdraft {it.get('gmail_draft_id')}\n    {it.get('summary')}\n    subject: {it.get('subject')}")


def _follow_up(conn, pid: int) -> None:
    p = db.get_person(conn, pid)
    nd = (date.today() + timedelta(days=cm.config.FOLLOW_UP_DAYS)).isoformat()
    step = f"No reply? Call {p['phone']}" if p["phone"] else "Follow up if no reply"
    db.update_person(conn, pid, {"next_step": step, "next_date": nd})


def record_sent(conn, path, data: dict, item: dict, touch: bool = True) -> None:
    """Book a sent draft in the CRM and its ledger. touch=False when the send
    is already on the timeline (sent by hand and logged by the morning brief)."""
    if item["kind"] == "investor_update":
        for pid in item.get("bcc_person_ids", []):
            if touch:
                db.add_touch(conn, pid, "message", body=f"Sent: {item['subject']} (weekly investor update)", channel="email")
            p = db.get_person(conn, pid)
            if p and p["track"] == "angels" and p["stage"] == "contacted":
                db.update_person(conn, pid, {"stage": "updates"})
    else:
        if item.get("crm_draft_id"):
            if touch:  # also books a follow-up date when the card has none
                db.update_draft(conn, item["crm_draft_id"], {"status": "sent"})
            else:
                conn.execute("UPDATE drafts SET status = 'sent', updated_at = ? WHERE id = ?",
                             (db.now(), item["crm_draft_id"]))
                conn.commit()
        elif item.get("person_id") and touch:
            db.add_touch(conn, item["person_id"], "message", body=f"Sent: {item['subject']}", channel="email")
        if item.get("person_id") and item["kind"] in COLD_KINDS:
            _follow_up(conn, item["person_id"])  # replies and thank-yous keep the step you set
    item["status"] = "sent"
    item["sent_on"] = date.today().isoformat()
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def cmd_sent(args) -> None:
    path, data, item = _find(args.ref)
    if item.get("status") == "sent":
        print("already marked sent")
        return
    record_sent(cm.crm(), path, data, item, touch=not getattr(args, "already_logged", False))
    print(f"recorded {args.ref} as sent")


def cmd_skip(args) -> None:
    path, data, item = _find(args.ref)
    if item.get("crm_draft_id"):
        db.update_draft(cm.crm(), item["crm_draft_id"], {"status": "skipped"})
    item["status"] = "skipped"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"skipped {args.ref} (the Gmail draft is left as it is)")


def cmd_add(args) -> None:
    """Register a draft made outside the timers (e.g. by /post-meeting)."""
    today = cm.today()
    kind = "post-meeting"
    data = cm.load_ledger(kind, today) or {"date": today.isoformat(), "kind": kind, "complete": True, "drafts": []}
    body = Path(args.body_file).read_text(encoding="utf-8")
    conn = cm.crm()
    crm_id = None
    if args.person:
        crm_id = db.create_draft(conn, args.person, "email", args.subject, body)["id"]
    n = len(data["drafts"]) + 1
    data["drafts"].append({"n": n, "kind": args.kind, "person_id": args.person, "to": args.to,
                           "subject": args.subject, "summary": args.summary,
                           "gmail_draft_id": args.gmail_draft_id, "thread_id": args.thread_id,
                           "crm_draft_id": crm_id, "status": "pending"})
    cm.save_ledger(kind, today, data)
    print(f"{today.isoformat()}-{kind}#{n}")


def cmd_log_meeting(args) -> None:
    conn = cm.crm()
    summary = Path(args.summary_file).read_text(encoding="utf-8").strip()
    transcript = Path(args.transcript_file).read_text(encoding="utf-8") if args.transcript_file else ""
    at = (args.at + ":00") if args.at and len(args.at) == 16 else args.at
    t = db.add_touch(conn, args.person, "meeting", body=summary, transcript=transcript,
                     at=at, channel=args.channel)
    upd = {}
    if args.next_step is not None:
        upd["next_step"] = args.next_step
    if args.next_date is not None:
        upd["next_date"] = args.next_date
    if upd:
        db.update_person(conn, args.person, upd)
    print(f"touch {t['id']} on person {args.person}")


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    for name, fn in (("sent", cmd_sent), ("skip", cmd_skip)):
        p = sub.add_parser(name)
        p.add_argument("ref")
        if name == "sent":
            p.add_argument("--already-logged", action="store_true",
                           help="sent by hand and already on the CRM timeline: no second touch")
        p.set_defaults(fn=fn)
    p = sub.add_parser("add")
    p.add_argument("--person", type=int)
    p.add_argument("--to", nargs="+", required=True)
    p.add_argument("--subject", required=True)
    p.add_argument("--summary", required=True)
    p.add_argument("--gmail-draft-id", required=True)
    p.add_argument("--body-file", required=True)
    p.add_argument("--thread-id", default="")
    p.add_argument("--kind", default="post_meeting")
    p.set_defaults(fn=cmd_add)
    p = sub.add_parser("log-meeting")
    p.add_argument("--person", type=int, required=True)
    p.add_argument("--summary-file", required=True)
    p.add_argument("--transcript-file")
    p.add_argument("--next-step")
    p.add_argument("--next-date")
    p.add_argument("--channel", default="video")
    p.add_argument("--at")
    p.set_defaults(fn=cmd_log_meeting)
    args = ap.parse_args()
    args.fn(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
