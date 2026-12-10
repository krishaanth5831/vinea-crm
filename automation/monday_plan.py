#!/usr/bin/env python3
"""Monday plan: three X post ideas for the week and one weekly investor
update (one Gmail draft to yourself, every investor in Bcc), written to the
vault as "(C) YYYY-MM-DD Monday Plan". Nothing is sent: approve with
/send-drafts.

    python -m automation.monday_plan            # this week's plan
    python -m automation.monday_plan --force    # again, even if this week's exists
    python -m automation.monday_plan --dry-run  # context + prompt only
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, timedelta

from automation import common as cm
from automation.common import db

KIND = "monday-plan"
# Investor update list = every angel with an address who has heard from us,
# minus closed cards and anyone who asked to be left alone.
INCLUDE_NEW = False  # True would also mail angels who never got a first email
PRIVATE_TRACKS = {"cofounders"}  # never fed to the posts or the investor update
OPT_OUT_RE = re.compile(r"remove me|opted? out|unsubscribe|never contact|do not contact|don'?t contact|not interested", re.I)

SCHEMA = {
    "type": "object",
    "properties": {
        "week_summary": {"type": "string"},
        "x_posts": {"type": "array", "items": {"type": "object", "properties": {
            "type": {"type": "string", "enum": ["vinea_update", "philosophy", "journey"]},
            "text": {"type": "string"}, "why": {"type": "string"}, "day": {"type": "string"}},
            "required": ["type", "text", "why", "day"]}},
        "investor_update": {"type": "object", "properties": {
            "subject": {"type": "string"}, "body": {"type": "string"},
            "summary": {"type": "string"}, "gmail_draft_id": {"type": "string"},
            "existing": {"type": "boolean"}},
            "required": ["subject", "body", "summary", "gmail_draft_id"]},
    },
    "required": ["week_summary", "x_posts", "investor_update"],
}


def leave_off() -> set[str]:
    """Addresses listed under "Leave off the investor update" in the vault rules note."""
    try:
        text = cm.rules_text()
    except FileNotFoundError:
        return set()
    _, _, section = text.partition("Leave off the investor update")
    section = section.split("\n#", 1)[0]
    return {a.lower() for a in re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", section)}


def public_week(week: dict) -> dict:
    """The week's CRM summary without the private tracks: the cofounder search
    (its people, chats and counts) stays out of the X posts and the investor
    update."""
    out = dict(week)
    for key in ("calls", "moved", "by_track"):
        out[key] = [r for r in week.get(key, []) if r.get("track") not in PRIVATE_TRACKS]
    return out


def recipients(conn, skip: set[str] | None = None) -> list[dict]:
    skip = leave_off() if skip is None else skip
    stages = ("closed",) if INCLUDE_NEW else ("closed", "new")
    people = cm.rows(conn.execute(
        f"SELECT id, name, company, stage, email, next_step FROM people WHERE track = 'angels' "
        f"AND email != '' AND stage NOT IN ({','.join('?' * len(stages))}) ORDER BY stage, name", stages))
    notes = {}
    for t in cm.rows(conn.execute("SELECT person_id, body FROM touches")):
        notes.setdefault(t["person_id"], []).append(t["body"] or "")
    out, seen = [], set()
    for p in people:
        addr = p["email"].strip().lower()
        if addr in seen or addr in skip or OPT_OUT_RE.search(p["next_step"] or "") or \
                any(OPT_OUT_RE.search(b) for b in notes.get(p["id"], [])):
            continue
        seen.add(addr)
        out.append({"person_id": p["id"], "name": p["name"], "company": p["company"],
                    "stage": p["stage"], "email": p["email"].strip()})
    return out


def render(today, result: dict, recips: list[dict], ok_self: bool) -> str:
    iu = result["investor_update"]
    L = [f"# Monday Plan — {today.isoformat()}", "",
         "Back to [[(C) Briefs Index]] · rules: [[(C) Brief Rules]]", "",
         "## The week behind", result["week_summary"], "",
         "## X posts for this week", ""]
    for i, p in enumerate(result["x_posts"], 1):
        L += [f"**{i}. {p['type'].replace('_', ' ')}** (post {p['day']})", "", "> " + p["text"].replace("\n", "\n> "),
              "", f"_Why: {p['why']}_", ""]
    L += ["## Weekly investor update", "",
          f"Draft in Gmail (to yourself, {len(recips)} investors in Bcc). Approve with `/send-drafts`.", "",
          f"**Subject:** {iu['subject']}", "", "```", iu["body"], "```", ""]
    probs = cm.copy_problems(iu["body"])
    if probs:
        L += [f"⚠ check: {'; '.join(probs)}", ""]
    if not ok_self:
        L += ["⚠ VINEA_SELF_EMAIL is not set, so the draft's To line may be empty.", ""]
    L += ["<details><summary>Recipients</summary>", ""]
    L += [f"- {r['name']} ({r['company']}, {r['stage']})" for r in recips]
    L += ["", "</details>", ""]
    return "\n".join(L)


def doc_step(ledger: dict | None, day: date, open_it: bool) -> int:
    """Copy the week's plan note into a Claude Doc and open it in Chrome."""
    if not ledger or not ledger.get("note"):
        print(f"no Monday plan for {day}")
        return 1
    run_dir = cm.RUNS_DIR / f"{day.isoformat()}-{KIND}-context"
    run_dir.mkdir(parents=True, exist_ok=True)
    url = cm.publish(cm.BRIEFS_DIR / ledger["note"], f"Monday Plan — week of {day:%-d %b %Y}", run_dir, open_it)
    if url:
        ledger["doc_url"] = url
        cm.save_ledger(KIND, day, ledger)
        print(f"Claude Doc: {url}")
    return 0 if url else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--model", default="opus")
    ap.add_argument("--doc-only", action="store_true", help="only (re)make the Claude Doc from the vault note")
    ap.add_argument("--no-open", action="store_true", help="make the Claude Doc but don't open Chrome")
    ap.add_argument("--date", help="with --doc-only: the plan's date (default today)")
    args = ap.parse_args()

    today = cm.today()
    if args.doc_only:
        day = date.fromisoformat(args.date) if args.date else today
        return doc_step(cm.load_ledger(KIND, day), day, not args.no_open)
    if (cm.load_ledger(KIND, today) or {}).get("complete") and not args.force:
        print(f"Monday plan for {today} already written")
        return 0
    run_dir = cm.RUNS_DIR / f"{today.isoformat()}-{KIND}-context"
    run_dir.mkdir(parents=True, exist_ok=True)
    conn = cm.crm()

    recips = recipients(conn)
    week = public_week(db.week_summary(conn))
    files = {"WEEK": run_dir / "week.json", "RECIPIENTS": run_dir / "recipients.json"}
    files["WEEK"].write_text(json.dumps(week, ensure_ascii=False, indent=1, default=str))
    files["RECIPIENTS"].write_text(json.dumps(recips, ensure_ascii=False, indent=1))
    logs = [cm.DAILY_LOG_DIR / f"(C) {(today - timedelta(days=i)).isoformat()}.md" for i in range(1, 8)]
    logs = [str(p) for p in logs if p.exists()]
    earlier = sorted(str(p) for p in cm.BRIEFS_DIR.glob("(C) * Monday Plan.md"))[-3:]

    task = cm.prompt("monday_plan.md", TODAY=today.isoformat(), RULES=cm.RULES_NOTE, VINEA=cm.VINEA,
                     SELF=cm.SELF_EMAIL or "(your own address)",
                     DAILY_LOGS="\n".join(logs) or "none found",
                     EARLIER="\n".join(earlier) or "none yet", **files)
    if args.dry_run:
        print(task)
        print(f"\n{len(recips)} recipients")
        return 0

    allowed = cm.GMAIL_READ + cm.GMAIL_DRAFT + cm.read_scope(cm.VINEA, run_dir)
    result = cm.run_claude(task, SCHEMA, allowed, model=args.model, log=run_dir / "claude.log")
    (run_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1))

    note_name = f"(C) {today.isoformat()} Monday Plan"
    (cm.BRIEFS_DIR / f"{note_name}.md").write_text(render(today, result, recips, bool(cm.SELF_EMAIL)), encoding="utf-8")
    cm.link_from_index(note_name, f"- [[{note_name}]]")
    iu = result["investor_update"]
    cm.save_ledger(KIND, today, {
        "date": today.isoformat(), "kind": KIND, "complete": True, "note": f"{note_name}.md",
        "drafts": [{"n": 1, "kind": "investor_update", "person_id": None,
                    "to": [cm.SELF_EMAIL] if cm.SELF_EMAIL else [],
                    "bcc_person_ids": [r["person_id"] for r in recips],
                    "subject": iu["subject"], "summary": iu["summary"],
                    "gmail_draft_id": iu["gmail_draft_id"], "existing": iu.get("existing", False),
                    "status": "pending"}],
        "x_posts": result["x_posts"]})
    doc_step(cm.load_ledger(KIND, today), today, not args.no_open)
    doc = (cm.load_ledger(KIND, today) or {}).get("doc_url") or "Claude Doc failed: open the vault note"
    cm.notify("Monday plan ready", f"{len(result['x_posts'])} X posts · investor update for {len(recips)} investors\n{doc}")
    print(f"wrote {note_name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
