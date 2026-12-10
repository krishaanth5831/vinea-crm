#!/usr/bin/env python3
"""Morning brief: inbox, LinkedIn, CRM to-dos, reply + follow-up drafts and
meeting prep docs, written to the vault as "(C) YYYY-MM-DD Morning Brief".

Runs from a systemd user timer every morning. Nothing is sent: drafts wait in
Gmail (and the CRM) until Krishaanth approves them with /send-drafts.

    python -m automation.morning_brief             # today's brief
    python -m automation.morning_brief --force     # run again even if today's exists
    python -m automation.morning_brief --dry-run   # build the context files and the prompt, no Claude
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime, timedelta

from automation import common as cm
from automation import drafts
from automation.common import db

KIND = "morning-brief"
FOLLOWUP_AFTER_DAYS = 7     # wait this long after the last email
FOLLOWUP_PASS = 30          # candidates handed to Claude (it checks Gmail for each)
FOLLOWUP_CAP = 12           # follow-up drafts per morning
REPLY_CAP = 10              # reply drafts per morning
WARM_NUDGE_MAX = 2          # unanswered nudges to a warm contact before we stop
HOLD_RE = re.compile(
    r"\b(hold|on hold|don'?t|do not|wait|waiting for|no chase|not chase|your call|later|"
    r"january|february|march|april|after the|opted out|remove|never contact|parked|dropped|paused)\b", re.I)
OUT_RE = re.compile(r"^(sent|first email sent|follow-?up sent|last email sent|\d{1,2} \w{3})", re.I)
IN_RE = re.compile(r"^(reply|replied|answer|answered)", re.I)

SCHEMA = {
    "type": "object",
    "properties": {
        "inbox_overview": {"type": "string"},
        "noise_count": {"type": "integer"},
        "emails": {"type": "array", "items": {"type": "object", "properties": {
            "from": {"type": "string"}, "subject": {"type": "string"}, "summary": {"type": "string"},
            "category": {"type": "string", "enum": ["needs_you", "fyi", "noise"]},
            "thread_id": {"type": "string"}},
            "required": ["from", "subject", "summary", "category"]}},
        "action_items": {"type": "array", "items": {"type": "object", "properties": {
            "text": {"type": "string"}, "source": {"type": "string"}, "due": {"type": "string"}},
            "required": ["text", "source"]}},
        "linkedin": {"type": "array", "items": {"type": "object", "properties": {
            "who": {"type": "string"}, "what": {"type": "string"}, "action": {"type": "string"},
            "person_id": {"type": ["integer", "null"]}},
            "required": ["who", "what", "action"]}},
        "sent_not_logged": {"type": "array", "items": {"type": "object", "properties": {
            "person_id": {"type": "integer"}, "to": {"type": "string"},
            "subject": {"type": "string"}, "date": {"type": "string"}},
            "required": ["person_id", "to", "subject", "date"]}},
        "replies_found": {"type": "array", "items": {"type": "object", "properties": {
            "person_id": {"type": "integer"}, "summary": {"type": "string"}, "date": {"type": "string"}},
            "required": ["person_id", "summary"]}},
        "drafts": {"type": "array", "items": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["reply", "follow_up", "last_email", "warm_nudge"]},
            "person_id": {"type": ["integer", "null"]},
            "to": {"type": "array", "items": {"type": "string"}},
            "subject": {"type": "string"}, "summary": {"type": "string"},
            "gmail_draft_id": {"type": "string"}, "thread_id": {"type": "string"},
            "body": {"type": "string"}, "existing": {"type": "boolean"}},
            "required": ["kind", "to", "subject", "summary", "gmail_draft_id", "body"]}},
        "not_drafted": {"type": "array", "items": {"type": "object", "properties": {
            "who": {"type": "string"}, "reason": {"type": "string"},
            "person_id": {"type": ["integer", "null"]}},
            "required": ["who", "reason"]}},
        "meetings": {"type": "array", "items": {"type": "object", "properties": {
            "time": {"type": "string"}, "title": {"type": "string"}, "with": {"type": "string"},
            "person_ids": {"type": "array", "items": {"type": "integer"}},
            "doc_url": {"type": "string"}, "join_url": {"type": "string"},
            "summary": {"type": "string"}},
            "required": ["time", "title", "with", "doc_url", "summary"]}},
    },
    "required": ["inbox_overview", "emails", "action_items", "linkedin", "sent_not_logged",
                 "replies_found", "drafts", "not_drafted", "meetings"],
}


# ------------------------------------------------------- CRM selections ----

def _touches(conn) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for t in cm.rows(conn.execute("SELECT person_id, kind, channel, at, body FROM touches ORDER BY at")):
        out.setdefault(t["person_id"], []).append(t)
    return out


def is_outbound_email(t: dict) -> bool:
    return t["kind"] == "message" and t["channel"] == "email" and not IN_RE.match(t["body"] or "") \
        and not (t["body"] or "").lower().startswith("auto-reply")


def is_inbound(t: dict) -> bool:
    body = (t["body"] or "").lower()
    if t["kind"] == "message" and IN_RE.match(body):
        return True
    if t["kind"] in ("meeting", "visit"):
        return True
    if t["kind"] == "call" and not re.search(r"no answer|receptionist|voicemail|dead|blocked", body):
        return True
    return t["kind"] == "note" and re.search(r"\breplied\b|\banswered\b", body) is not None


def followup_candidates(conn, today: date, pending_addresses: set[str],
                        pending_people: set[int]) -> list[dict]:
    """People whose last email went unanswered for FOLLOWUP_AFTER_DAYS, best first,
    with the step of the ladder they are on."""
    touches = _touches(conn)
    people = cm.rows(conn.execute(
        "SELECT id, name, company, track, stage, email, phone, next_step, next_date FROM people "
        "WHERE email != '' AND stage NOT IN ('closed', 'new', 'updates') "
        # angels hear from us through the weekly investor update instead;
        # cofounder conversations are written by hand, never by the brief
        "AND track NOT IN ('angels', 'cofounders')"))
    cands, seen_addr = [], set()
    for p in people:
        addr = p["email"].strip().lower()
        if addr in pending_addresses or p["id"] in pending_people:
            continue
        if p["next_date"] and p["next_date"] > today.isoformat():
            continue  # a later step is planned
        if HOLD_RE.search(p["next_step"] or ""):
            continue
        ts = touches.get(p["id"], [])
        outs = [t for t in ts if is_outbound_email(t)]
        if not outs:
            continue
        last_out = outs[-1]["at"][:10]
        if (today - date.fromisoformat(last_out)).days < FOLLOWUP_AFTER_DAYS:
            continue
        ins = [t for t in ts if is_inbound(t)]
        last_in = ins[-1]["at"][:10] if ins else ""
        if last_in and last_in >= last_out:
            continue  # they spoke last: that is a reply to answer, not a follow-up
        unanswered = [t for t in outs if t["at"][:10] > last_in] if last_in else outs
        n = len(unanswered)
        if ins:
            ladder = "warm_nudge" if n <= WARM_NUDGE_MAX else ("call" if p["phone"] else "close")
        else:
            ladder = {1: "follow_up", 2: "last_email"}.get(n, "call" if p["phone"] else "close")
        if addr in seen_addr:
            continue  # one email per address
        seen_addr.add(addr)
        cands.append({
            "person_id": p["id"], "name": p["name"], "company": p["company"], "track": p["track"],
            "stage": p["stage"], "email": p["email"], "phone": p["phone"], "next_step": p["next_step"],
            "ladder": ladder, "emails_unanswered": n, "last_email_date": last_out,
            "last_email_note": outs[-1]["body"][:200], "talked_before": bool(ins),
        })
    rank_track = {t: i for i, t in enumerate(config_tracks())}
    rank_ladder = {"warm_nudge": 0, "follow_up": 1, "last_email": 2, "call": 3, "close": 4}
    cands.sort(key=lambda c: (rank_ladder[c["ladder"]], rank_track.get(c["track"], 9), c["last_email_date"]))
    return cands


def config_tracks() -> list[str]:
    return cm.config.TRACKS


def due_items(conn, today: date) -> list[dict]:
    return cm.rows(conn.execute(
        "SELECT id, name, company, track, stage, channel, phone, next_step, next_date FROM people "
        "WHERE next_date != '' AND next_date <= ? AND stage != 'closed' "
        "ORDER BY next_date, track, name", (today.isoformat(),)))


def pending_work(conn) -> tuple[list[dict], set[str], set[int]]:
    crm_pending = cm.rows(conn.execute(
        "SELECT d.id, d.person_id, d.channel, d.subject, p.name, p.email FROM drafts d "
        "JOIN people p ON p.id = d.person_id WHERE d.status = 'pending'"))
    ledger_pending = cm.open_ledger_items()
    addrs = {x["email"].lower() for x in crm_pending if x["channel"] == "email" and x["email"]}
    addrs |= {a.lower() for x in ledger_pending for a in x.get("to", [])}
    people = {x["person_id"] for x in crm_pending if x["channel"] == "email"}
    people |= {x["person_id"] for x in ledger_pending if x.get("person_id")}
    items = [{"source": "crm", "person_id": x["person_id"], "name": x["name"], "to": x["email"],
              "channel": x["channel"], "subject": x["subject"]} for x in crm_pending] + \
            [{"source": x["ledger"], "person_id": x.get("person_id"), "to": x.get("to"),
              "subject": x.get("subject"), "gmail_draft_id": x.get("gmail_draft_id")} for x in ledger_pending]
    return items, addrs, people


def recent_sent(conn, since: date) -> list[dict]:
    return cm.rows(conn.execute(
        "SELECT t.person_id, p.name, p.email, t.at, t.body FROM touches t JOIN people p ON p.id = t.person_id "
        "WHERE t.kind = 'message' AND t.channel = 'email' AND t.at >= ? ORDER BY t.at",
        ((since - timedelta(days=1)).isoformat(),)))


# ----------------------------------------------------------- write-back ----

def write_back(conn, result: dict, today: date, known_drafts: set[str] = frozenset()) -> dict:
    """Facts the brief found go into the CRM; new drafts get a CRM row too.
    It never moves a date or rewrites a next step someone already set."""
    done = {"logged_sent": [], "logged_replies": [], "crm_drafts": 0}
    for s in result.get("sent_not_logged", []):
        p = db.get_person(conn, s["person_id"])
        if not p or p["email"].strip().lower() != s["to"].strip().lower():
            continue  # only exact address matches
        at = (s.get("date") or today.isoformat())[:10]
        db.add_touch(conn, p["id"], "message", body=f"Sent: {s['subject']} (seen in Gmail Sent by the morning brief)",
                     at=at + " 12:00:00", channel="email")
        upd = {}
        if p["stage"] == "new":
            upd["stage"] = "contacted"
        # closed cards and investors (the weekly update covers them) get no follow-up date
        if not p["next_date"] and p["stage"] != "closed" and p["track"] != "angels":
            upd["next_date"] = (date.fromisoformat(at) + timedelta(days=cm.config.FOLLOW_UP_DAYS)).isoformat()
            if not p["next_step"]:
                upd["next_step"] = f"No reply? Call {p['phone']}" if p["phone"] else "Follow up if no reply"
        if upd:
            db.update_person(conn, p["id"], upd)
        for path, data, item in cm.find_open_sent(p["id"], s["subject"]):
            drafts.record_sent(conn, path, data, item, touch=False)  # sent by hand from Gmail
        done["logged_sent"].append(p["name"])
    for r in result.get("replies_found", []):
        p = db.get_person(conn, r["person_id"])
        if not p:
            continue
        at = (r.get("date") or today.isoformat())[:10]
        db.add_touch(conn, p["id"], "message", body=f"Reply {at}: {r['summary']} (found by the morning brief)",
                     at=at + " 12:00:00", channel="email")
        done["logged_replies"].append(p["name"])
    for d in result.get("drafts", []):
        if d.get("gmail_draft_id") in known_drafts:
            d["existing"] = True  # already on an earlier ledger, with its own CRM row
            continue
        pid = d.get("person_id")
        if pid and db.get_person(conn, pid):
            row = db.create_draft(conn, pid, "email", d["subject"], d["body"])
            d["crm_draft_id"] = row["id"]
            done["crm_drafts"] += 1
    return done


# --------------------------------------------------------------- render ----

def render_meetings(meetings: list[dict]) -> list[str]:
    """The meetings come first in the brief: time, who, the prep doc and the
    Meet link, then what the meeting is for."""
    L = ["## Meetings today"]
    for m in sorted(meetings or [], key=lambda m: m.get("time", "")):
        links = [f"[prep doc]({m['doc_url']})" if is_link(m.get("doc_url")) else "no prep doc"]
        if is_link(m.get("join_url")):
            links.append(f"[join]({m['join_url']})")
        L.append(f"- **{m['time']}: {m['with']}** ({m['title']}) · {' · '.join(links)}  \n  {m['summary']}")
    if not meetings:
        L.append("- No meetings with other people on the calendar today.")
    return L + [""]


def is_link(url) -> bool:
    return isinstance(url, str) and url.startswith("https://")


def merge_meetings(earlier: list[dict], new: list[dict]) -> list[dict]:
    """A --force rerun skips meetings that already have a prep doc, so keep the
    earlier ones and add the new ones (by title)."""
    seen = {m["title"] for m in new}
    return [m for m in earlier if m["title"] not in seen and is_link(m.get("doc_url"))] + list(new)


def meeting_line(m: dict) -> str:
    return f"{m.get('time', '').split('–')[0].split('-')[0].strip()} {m.get('with', '').split(' (')[0]}"


def render(today: date, result: dict, due: list[dict], cands: list[dict], wa: list[dict],
           done: dict, pending: list[dict]) -> str:
    L = [f"# Morning Brief — {today.isoformat()} ({today:%A})", "",
         "Back to [[(C) Briefs Index]] · rules: [[(C) Brief Rules]]", ""]
    drafts = [d for d in result.get("drafts", []) if not d.get("existing")]
    needs = [e for e in result["emails"] if e["category"] == "needs_you"]
    calls = [x for x in due if re.search(r"\bcall\b", (x["next_step"] or "").lower())]
    L += render_meetings(result["meetings"])
    L += ["## At a glance",
          f"- {len(needs)} emails need you · {len(drafts)} drafts to approve · {len(result['meetings'])} meetings today · "
          f"{len(calls)} calls due · {len(result['action_items'])} action items", ""]

    L += ["## Drafts to approve", "Approve in Claude Code with `/send-drafts` (e.g. \"send 1, 3, 4\"), or open Gmail and send yourself.", ""]
    if drafts:
        for d in drafts:
            i = d["n"]
            to = ", ".join(d["to"])
            L.append(f"{i}. **{d['kind'].replace('_', ' ')}** to {to}: {d['summary']}  \n   _Subject: {d['subject']}_")
            probs = cm.copy_problems(d["body"])
            if probs:
                L.append(f"   ⚠ check: {'; '.join(probs)}")
    else:
        L.append("- None today.")
    waiting = [x for x in pending if x["source"] != "crm"]
    crm_li = [x for x in pending if x["source"] == "crm" and x["channel"] != "email"]
    if waiting:
        L += ["", f"Still waiting from earlier briefs: {len(waiting)} drafts (see `/send-drafts`)."]
    if crm_li:
        L += [f"On the CRM Today screen: {len(crm_li)} LinkedIn/WhatsApp drafts to send by hand."]
    L.append("")

    L += ["## Inbox", result["inbox_overview"], ""]
    if needs:
        L.append("**Needs you**")
        L += [f"- {e['from']}: {e['subject']} — {e['summary']}" for e in needs]
        L.append("")
    fyi = [e for e in result["emails"] if e["category"] == "fyi"]
    if fyi:
        L.append("**FYI**")
        L += [f"- {e['from']}: {e['subject']} — {e['summary']}" for e in fyi]
        L.append("")
    if result.get("noise_count"):
        L += [f"_{result['noise_count']} newsletters, alerts and promotions skipped._", ""]

    L += ["## Action items"]
    L += [f"- [ ] {a['text']} ({a['source']}{', due ' + a['due'] if a.get('due') else ''})" for a in result["action_items"]] or ["- None."]
    L.append("")

    L += ["## LinkedIn (from notification emails)"]
    L += [f"- {x['who']}: {x['what']} → {x['action']}" for x in result["linkedin"]] or ["- Nothing new."]
    L.append("")

    L += ["## WhatsApp", "- Not connected: the brief cannot read WhatsApp. WhatsApp items from the CRM:"]
    L += [f"  - {x['name']} ({x['company']}): {x['next_step']} (due {x['next_date']})" for x in wa] or ["  - none"]
    L.append("")

    L += ["## CRM: due today and overdue"]
    if calls:
        L.append(f"**Calls ({len(calls)})**")
        L += [f"- [ ] {x['name']} ({x['company']}, {x['track']}): {x['next_step']} · due {x['next_date']}" for x in calls[:25]]
        if len(calls) > 25:
            L.append(f"- …and {len(calls) - 25} more on the CRM Today screen")
    rest = [x for x in due if x not in calls]
    drafted_ids = {d.get("person_id") for d in drafts}
    rest = [x for x in rest if x["id"] not in drafted_ids]
    if rest:
        L.append(f"**Other steps ({len(rest)})**")
        L += [f"- [ ] {x['name']} ({x['company']}, {x['track']}): {x['next_step']} · due {x['next_date']}" for x in rest[:25]]
        if len(rest) > 25:
            L.append(f"- …and {len(rest) - 25} more on the CRM Today screen")
    if not due:
        L.append("- Nothing due.")
    L.append("")

    L += ["## Follow-ups not drafted"]
    L += [f"- {x['who']}: {x['reason']}" for x in result["not_drafted"]] or ["- None."]
    L.append("")
    if result["replies_found"] or done["logged_sent"]:
        L += ["## Logged in the CRM by this brief"]
        if done["logged_replies"]:
            L.append(f"- Replies found: {', '.join(done['logged_replies'])}")
        if done["logged_sent"]:
            L.append(f"- Emails you sent from Gmail: {', '.join(done['logged_sent'])}")
        L.append("")
    L += [f"_Follow-up candidates checked: {min(len(cands), FOLLOWUP_PASS)} of {len(cands)} due._", ""]
    return "\n".join(L)


# ------------------------------------------------------------ Claude Doc ----

def doc_step(ledger: dict | None, today: date, open_it: bool) -> int:
    """Copy today's brief note into a Claude Doc and open it in Chrome."""
    if not ledger or not ledger.get("note"):
        print(f"no brief for {today} yet")
        return 1
    run_dir = cm.RUNS_DIR / f"{today.isoformat()}-{KIND}-context"
    run_dir.mkdir(parents=True, exist_ok=True)
    url = cm.publish(cm.BRIEFS_DIR / ledger["note"], f"Morning Brief — {today:%a %-d %b %Y}", run_dir, open_it)
    if url:
        ledger["doc_url"] = url
        cm.save_ledger(KIND, today, ledger)
        print(f"Claude Doc: {url}")
    if open_it:  # one tab per meeting, after the brief, in time order
        for m in sorted(ledger.get("meetings") or [], key=lambda m: m.get("time", "")):
            if is_link(m.get("doc_url")):
                cm.open_in_chrome(m["doc_url"])
                print(f"prep doc {meeting_line(m)}: {m['doc_url']}")
    return 0 if url else 1


# ----------------------------------------------------------------- main ----

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--model", default="opus")
    ap.add_argument("--doc-only", action="store_true", help="only (re)make today's Claude Doc from the vault note")
    ap.add_argument("--no-open", action="store_true", help="make the Claude Doc but don't open Chrome")
    args = ap.parse_args()

    today = cm.today()
    existing = cm.load_ledger(KIND, today)
    if args.doc_only:
        return doc_step(existing, today, not args.no_open)
    if existing and existing.get("complete") and not args.force:
        print(f"brief for {today} already written")
        return 0

    run_dir = cm.RUNS_DIR / f"{today.isoformat()}-{KIND}-context"
    run_dir.mkdir(parents=True, exist_ok=True)
    conn = cm.crm()

    last = sorted(p for p in cm.RUNS_DIR.glob(f"*-{KIND}.json") if p.name[:10] < today.isoformat())
    since = today - timedelta(days=2)
    if last:
        since = min(since, date.fromisoformat(last[-1].name[:10]))
    since = max(since, today - timedelta(days=7))
    since_query = f"after:{since:%Y/%m/%d}"

    pending, p_addr, p_people = pending_work(conn)
    cands = followup_candidates(conn, today, p_addr, p_people)
    due = due_items(conn, today)
    wa = [x for x in due if x["channel"] == "whatsapp" or "whatsapp" in (x["next_step"] or "").lower()]
    prepared = [m["title"] for m in (existing or {}).get("meetings", []) if m.get("doc_url")]

    files = {
        "FOLLOWUPS": run_dir / "followups.json", "PENDING": run_dir / "pending.json",
        "PEOPLE": run_dir / "people.jsonl", "RECENT_SENT": run_dir / "recent_sent.json",
    }
    files["FOLLOWUPS"].write_text(json.dumps(cands[:FOLLOWUP_PASS], ensure_ascii=False, indent=1))
    files["PENDING"].write_text(json.dumps(pending, ensure_ascii=False, indent=1))
    files["RECENT_SENT"].write_text(json.dumps(recent_sent(conn, since), ensure_ascii=False, indent=1))
    cm.people_dump(conn, files["PEOPLE"])

    task = cm.prompt("morning_brief.md", TODAY=today.isoformat(), WEEKDAY=f"{today:%A}",
                     RULES=cm.RULES_NOTE, VINEA=cm.VINEA, SINCE_QUERY=since_query,
                     REPLY_CAP=REPLY_CAP, FOLLOWUP_CAP=FOLLOWUP_CAP,
                     PREPARED=json.dumps(prepared, ensure_ascii=False) if prepared else "none",
                     **{k: v for k, v in files.items()})
    if args.dry_run:
        print(task)
        print(f"\n{len(cands)} follow-up candidates, {len(due)} due, {len(pending)} pending")
        return 0

    allowed = cm.GMAIL_READ + cm.GMAIL_DRAFT + cm.CALENDAR_READ + cm.DOCS + \
        cm.read_scope(cm.VINEA, run_dir)
    result = cm.run_claude(task, SCHEMA, allowed, model=args.model, log=run_dir / "claude.log")
    (run_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1))

    known = cm.known_draft_ids()
    done = write_back(conn, result, today, known)
    base = (existing or {}).get("drafts", [])  # a --force rerun keeps today's earlier items
    n = max([b.get("n", 0) for b in base] + [0])
    for d in result["drafts"]:
        if not d.get("existing"):
            n += 1
            d["n"] = n
    result["meetings"] = merge_meetings((existing or {}).get("meetings", []), result["meetings"])
    note_name = f"(C) {today.isoformat()} Morning Brief"
    text = render(today, result, due, cands, wa, done, pending)
    (cm.BRIEFS_DIR / f"{note_name}.md").write_text(text, encoding="utf-8")
    cm.link_from_index(note_name, f"- [[{note_name}]]")

    new_items = [{**{k: d.get(k) for k in ("n", "kind", "person_id", "to", "subject", "summary",
                                            "gmail_draft_id", "thread_id", "crm_draft_id")},
                  "status": "pending"} for d in result["drafts"] if not d.get("existing")]
    ledger = {"date": today.isoformat(), "kind": KIND, "complete": True,
              "note": f"{note_name}.md", "drafts": base + new_items,
              "meetings": result["meetings"], "done": done}
    cm.save_ledger(KIND, today, ledger)
    doc_step(ledger, today, not args.no_open)
    meets = sorted(result["meetings"], key=lambda m: m.get("time", ""))
    cm.notify("Morning brief ready",
              ("Meetings: " + ", ".join(meeting_line(m) for m in meets) + "\n" if meets else "No meetings today\n")
              + f"{len(result['drafts'])} drafts · "
              f"{len([e for e in result['emails'] if e['category'] == 'needs_you'])} emails need you\n"
              + (ledger.get("doc_url") or "Claude Doc failed: open the vault note"))
    print(f"wrote {note_name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
