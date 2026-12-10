"""The deterministic parts of the scheduled jobs: who gets a follow-up, which
step of the ladder, the copy checker, and the send bookkeeping."""

import json
from argparse import Namespace
from datetime import date

import pytest

from automation import common as cm
from automation import drafts, monday_plan
from automation.morning_brief import followup_candidates
from crm import db

TODAY = date(2026, 12, 7)


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "t.db")


def mk(conn, name, email, stage="contacted", track="growers", **kw):
    p = db.create_person(conn, {"name": name, "company": "Co", "track": track, "email": email, **kw})
    db.update_person(conn, p["id"], {"stage": stage, **{k: v for k, v in kw.items() if k in ("next_step", "next_date")}})
    return p["id"]


def sent(conn, pid, day, body="Sent: hello"):
    db.add_touch(conn, pid, "message", body=body, at=f"{day} 10:00:00", channel="email")


def ladder(conn):
    return {c["name"]: c["ladder"] for c in followup_candidates(conn, TODAY, set(), set())}


def test_ladder_steps(conn):
    a = mk(conn, "One", "one@x.nl")
    sent(conn, a, "2026-11-20")
    b = mk(conn, "Two", "two@x.nl")
    sent(conn, b, "2026-11-10"); sent(conn, b, "2026-11-20")
    c = mk(conn, "Three", "three@x.nl", phone="+31 6 1")
    for d in ("2026-11-01", "2026-11-10", "2026-11-20"):
        sent(conn, c, d)
    d_ = mk(conn, "Fresh", "fresh@x.nl")
    sent(conn, d_, "2026-12-03")  # under seven days: not yet
    assert ladder(conn) == {"One": "follow_up", "Two": "last_email", "Three": "call"}


def test_holds_future_dates_closed_and_their_turn(conn):
    for name, kw in (("Held", {"next_step": "On hold until January"}),
                     ("Later", {"next_date": "2026-12-20"}),
                     ("Parked", {"next_step": "Parked: goes through Aart"})):
        pid = mk(conn, name, f"{name.lower()}@x.nl", **kw)
        sent(conn, pid, "2026-11-20")
    closed = mk(conn, "Closed", "closed@x.nl", stage="closed")
    sent(conn, closed, "2026-11-20")
    answered = mk(conn, "Answered", "ans@x.nl")
    sent(conn, answered, "2026-11-20")
    db.add_touch(conn, answered, "message", body="Reply 22 Nov: sounds good", at="2026-11-22 09:00:00", channel="email")
    assert ladder(conn) == {}


def test_warm_nudge_and_one_per_address(conn):
    warm = mk(conn, "Warm", "warm@x.nl", stage="call")
    db.add_touch(conn, warm, "meeting", body="Meeting 1", at="2026-11-15 10:00:00", channel="video")
    sent(conn, warm, "2026-11-18")
    s1 = mk(conn, "Shared A", "info@farm.nl")
    s2 = mk(conn, "Shared B", "INFO@farm.nl ")
    sent(conn, s1, "2026-11-20"); sent(conn, s2, "2026-11-20")
    got = ladder(conn)
    assert got["Warm"] == "warm_nudge"
    assert len([n for n in got if n.startswith("Shared")]) == 1


def test_angels_get_the_weekly_update_not_follow_ups(conn):
    a = mk(conn, "Angel", "a@vc.com", track="angels")
    sent(conn, a, "2026-11-20")
    assert ladder(conn) == {}


def test_cofounders_never_get_a_drafted_follow_up(conn):
    c = mk(conn, "Possible cofounder", "c@example.com", track="cofounders")
    sent(conn, c, "2026-11-20")
    g = mk(conn, "Grower", "g@x.nl")
    sent(conn, g, "2026-11-20")
    assert ladder(conn) == {"Grower": "follow_up"}


def test_pending_drafts_block_a_second_email(conn):
    a = mk(conn, "One", "one@x.nl")
    sent(conn, a, "2026-11-20")
    assert followup_candidates(conn, TODAY, {"one@x.nl"}, set()) == []
    assert followup_candidates(conn, TODAY, set(), {a}) == []


def test_copy_problems(monkeypatch):
    monkeypatch.setattr(cm, "PHONE", "+31 6 00000000")
    ok = ("Hi Jan,\n\nI wrote on 26 November about deleafing. Would 20 to 30 minutes work?\n\n"
          f"{cm.OPT_OUT}\n\nKind regards,\n\nKrishaanth Ramaraj\nFounder, Vinea\n{cm.PHONE}")
    assert cm.copy_problems(ok) == []
    bad = "Hi, just a quick note! See getvinea.nl, we grew 40% this month."
    probs = " ".join(cm.copy_problems(bad))
    for word in ("link", '"just"', '"quick"', "exclamation", "digits"):
        assert word in probs


def test_sent_bookkeeping(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(cm, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(cm, "crm", lambda readonly=False: conn)
    pid = mk(conn, "One", "one@x.nl", phone="+31 6 1")
    row = db.create_draft(conn, pid, "email", "Re: hello", "body")
    ledger = {"date": "2026-12-07", "drafts": [
        {"n": 1, "kind": "follow_up", "person_id": pid, "to": ["one@x.nl"], "subject": "Re: hello",
         "crm_draft_id": row["id"], "status": "pending"},
        {"n": 2, "kind": "investor_update", "person_id": None, "to": ["me@x.nl"],
         "bcc_person_ids": [pid], "subject": "Vinea update: test", "status": "pending"}]}
    (tmp_path / "2026-12-07-morning-brief.json").write_text(json.dumps(ledger))
    drafts.cmd_sent(Namespace(ref="2026-12-07-morning-brief#1"))
    drafts.cmd_sent(Namespace(ref="2026-12-07-morning-brief#2"))
    p = db.get_person(conn, pid)
    assert p["next_step"] == "No reply? Call +31 6 1" and p["next_date"] > "2026-12-07"
    bodies = [t["body"] for t in db.rows(conn.execute("SELECT body FROM touches WHERE person_id = ?", (pid,)))]
    assert any("weekly investor update" in b for b in bodies)
    assert db.one(conn.execute("SELECT status FROM drafts WHERE id = ?", (row["id"],)))["status"] == "sent"
    data = json.loads((tmp_path / "2026-12-07-morning-brief.json").read_text())
    assert [d["status"] for d in data["drafts"]] == ["sent", "sent"]


def test_investor_recipients_skip_new_closed_and_opt_outs(conn):
    mk(conn, "Warm angel", "a@vc.com", track="angels")
    mk(conn, "Never mailed", "b@vc.com", stage="new", track="angels")
    mk(conn, "Closed", "c@vc.com", stage="closed", track="angels")
    o = mk(conn, "Opted out", "d@vc.com", track="angels")
    db.add_touch(conn, o, "message", body="Reply 10 Nov: Please remove me", channel="email")
    assert [r["name"] for r in monday_plan.recipients(conn, skip=set())] == ["Warm angel"]
    assert monday_plan.recipients(conn, skip={"a@vc.com"}) == []


def test_monday_plan_leaves_the_cofounder_search_out(conn):
    c = mk(conn, "Possible cofounder", "", track="cofounders", stage="call")
    db.add_touch(conn, c, "call", body="First chat", channel="video")
    g = mk(conn, "Grower", "g@x.nl", stage="call")
    db.add_touch(conn, g, "call", body="Discovery call")
    week = monday_plan.public_week(db.week_summary(conn))
    assert [x["name"] for x in week["calls"]] == ["Grower"]
    assert [x["name"] for x in week["moved"]] == ["Grower"]
    assert {x["track"] for x in week["by_track"]} == {"growers"}


def test_brief_write_back_never_moves_a_set_date(conn):
    from automation.morning_brief import write_back
    pid = mk(conn, "Shane", "s@farm.au", next_step="Waiting for Tue or Wed", next_date="2026-12-08")
    write_back(conn, {"sent_not_logged": [{"person_id": pid, "to": "s@farm.au", "subject": "x", "date": "2026-12-06"}],
                      "replies_found": [], "drafts": []}, TODAY)
    p = db.get_person(conn, pid)
    assert (p["next_step"], p["next_date"]) == ("Waiting for Tue or Wed", "2026-12-08")


def test_known_drafts_are_not_added_twice(conn, tmp_path, monkeypatch):
    from automation.morning_brief import write_back
    monkeypatch.setattr(cm, "RUNS_DIR", tmp_path)
    pid = mk(conn, "One", "one@x.nl")
    d = {"kind": "reply", "person_id": pid, "to": ["one@x.nl"], "subject": "Re: x", "summary": "s",
         "gmail_draft_id": "r1", "body": "b"}
    for day in ("2026-12-06", "2026-12-07"):
        (tmp_path / f"{day}-morning-brief.json").write_text(json.dumps({"drafts": [{**d, "n": 1, "status": "pending"}]}))
    monkeypatch.setattr(cm, "today", lambda: TODAY)
    assert len(cm.open_ledger_items()) == 1
    res = {"sent_not_logged": [], "replies_found": [], "drafts": [dict(d)]}
    write_back(conn, res, TODAY, cm.known_draft_ids())
    assert res["drafts"][0]["existing"] and db.list_drafts(conn) == []


def test_sending_a_reply_keeps_the_next_step(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(cm, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(cm, "crm", lambda readonly=False: conn)
    pid = mk(conn, "Luis", "l@f.pt", next_step="WhatsApp Luis about Thursday", next_date="2026-12-08")
    row = db.create_draft(conn, pid, "email", "Thank you", "b")
    (tmp_path / "2026-12-07-post-meeting.json").write_text(json.dumps({"drafts": [
        {"n": 1, "kind": "post_meeting", "person_id": pid, "subject": "Thank you", "crm_draft_id": row["id"], "status": "pending"}]}))
    drafts.cmd_sent(Namespace(ref="2026-12-07-post-meeting#1"))
    p = db.get_person(conn, pid)
    assert (p["next_step"], p["next_date"]) == ("WhatsApp Luis about Thursday", "2026-12-08")


def test_doc_markdown_drops_obsidian_bits():
    text = "# Brief\n\nClaude Doc: https://x\n\nBack to [[(C) Briefs Index]] · rules: [[(C) Brief Rules]]\n\n- see [[Notes/(C) A note|the note]] and [[(C) B]]"
    out = cm.doc_markdown(text)
    assert "Back to" not in out and "Claude Doc:" not in out and "[[" not in out
    assert "the note" in out and "- see the note and B" in out


def test_publish_puts_link_under_title_once(tmp_path, monkeypatch):
    note = tmp_path / "n.md"
    note.write_text("# Brief\n\nBack to [[(C) Briefs Index]]\n\n## A\nx", encoding="utf-8")
    links = iter(["https://claude.ai/artifact/one", "https://claude.ai/artifact/two"])
    monkeypatch.setattr(cm, "make_doc", lambda title, md, run_dir: next(links))
    assert cm.publish(note, "Brief", tmp_path, open_it=False) == "https://claude.ai/artifact/one"
    cm.publish(note, "Brief", tmp_path, open_it=False)  # a rerun replaces the link
    text = note.read_text(encoding="utf-8")
    assert text.startswith("# Brief\n\nClaude Doc: https://claude.ai/artifact/two\n\nBack to")
    assert text.count("Claude Doc:") == 1


def test_publish_failure_keeps_the_note(tmp_path, monkeypatch):
    note = tmp_path / "n.md"
    note.write_text("# Brief\n\nbody", encoding="utf-8")
    def boom(*a):
        raise RuntimeError("no docs")
    monkeypatch.setattr(cm, "make_doc", boom)
    assert cm.publish(note, "Brief", tmp_path, open_it=False) == ""
    assert note.read_text(encoding="utf-8") == "# Brief\n\nbody"


def test_hand_sent_drafts_are_booked_once(conn, tmp_path, monkeypatch):
    from automation.morning_brief import write_back
    monkeypatch.setattr(cm, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(cm, "today", lambda: TODAY)
    luis = mk(conn, "Luis", "l@f.pt", next_step="WhatsApp Luis", next_date="2026-12-08")
    wim = mk(conn, "Wim", "w@v.nl", next_step="Send one follow-up", next_date="2026-12-03")
    angel = mk(conn, "Angel", "a@vc.com", track="angels", stage="contacted")
    closed = mk(conn, "Edle", "e@s.no", stage="closed", next_step="Do not chase")
    row = db.create_draft(conn, luis, "email", "Thank you for today, Luis", "b")
    (tmp_path / "2026-12-07-post-meeting.json").write_text(json.dumps({"drafts": [
        {"n": 1, "kind": "post_meeting", "person_id": luis, "subject": "Thank you for today, Luis",
         "gmail_draft_id": "r9", "crm_draft_id": row["id"], "status": "pending"}]}))
    (tmp_path / "2026-12-07-morning-brief.json").write_text(json.dumps({"drafts": [
        {"n": 1, "kind": "follow_up", "person_id": wim, "subject": "Re: Wim, hi", "gmail_draft_id": "r1", "status": "pending"}]}))
    (tmp_path / "2026-12-07-monday-plan.json").write_text(json.dumps({"drafts": [
        {"n": 1, "kind": "investor_update", "person_id": None, "bcc_person_ids": [angel], "subject": "Vinea update",
         "gmail_draft_id": "r2", "status": "pending"}]}))
    sent = [{"person_id": luis, "to": "l@f.pt", "subject": "Thank you for today, Luis", "date": "2026-12-07"},
            {"person_id": wim, "to": "w@v.nl", "subject": "Re: Wim, hi", "date": "2026-12-07"},
            {"person_id": angel, "to": "a@vc.com", "subject": "Vinea update", "date": "2026-12-07"},
            {"person_id": closed, "to": "e@s.no", "subject": "Re: thanks", "date": "2026-12-07"}]
    write_back(conn, {"sent_not_logged": sent, "replies_found": [], "drafts": []}, TODAY)
    assert cm.open_ledger_items() == []
    assert conn.execute("SELECT status FROM drafts WHERE id = ?", (row["id"],)).fetchone()[0] == "sent"
    for pid in (luis, wim, angel):
        assert conn.execute("SELECT COUNT(*) FROM touches WHERE person_id = ?", (pid,)).fetchone()[0] == 1
    assert db.get_person(conn, luis)["next_step"] == "WhatsApp Luis"         # a thank-you keeps the step
    assert db.get_person(conn, wim)["next_step"].startswith("Follow up")    # a follow-up books the next one
    assert db.get_person(conn, angel)["stage"] == "updates"
    assert db.get_person(conn, angel)["next_date"] in ("", None)             # investors get no date either
    assert db.get_person(conn, closed)["next_date"] in ("", None)            # closed cards get no date


MEETINGS = [
    {"time": "16:00–16:30", "title": "Luke call", "with": "Luke Hibberd (Abbey View)", "summary": "discovery",
     "doc_url": "https://claude.ai/artifact/luke", "join_url": "https://meet.google.com/l"},
    {"time": "10:00–10:30", "title": "Demo Thomas", "with": "Thomas Henniger (Zorbau)", "summary": "demo",
     "doc_url": "https://claude.ai/artifact/thomas"},
]


def test_brief_opens_every_meeting_prep_doc(tmp_path, monkeypatch):
    from automation import morning_brief as mb
    monkeypatch.setattr(cm, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(cm, "BRIEFS_DIR", tmp_path)
    (tmp_path / "n.md").write_text("# Brief\n\nbody", encoding="utf-8")
    monkeypatch.setattr(cm, "make_doc", lambda title, md, run_dir: "https://claude.ai/artifact/brief")
    calls = []
    monkeypatch.setattr(cm.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cm.subprocess, "Popen", lambda cmd, **kw: calls.append(cmd))
    ledger = {"note": "n.md", "meetings": MEETINGS + [{"time": "12:00", "title": "x", "with": "y",
                                                       "summary": "doc failed", "doc_url": ""}]}
    assert mb.doc_step(ledger, TODAY, True) == 0
    assert [c[-1] for c in calls] == ["https://claude.ai/artifact/brief", "https://claude.ai/artifact/thomas",
                                      "https://claude.ai/artifact/luke"]
    units = [c[c.index("--unit") + 1] for c in calls]
    assert len(set(units)) == len(units)  # a reused unit name makes the later opens fail
    calls.clear()
    mb.doc_step(ledger, TODAY, False)
    assert calls == []


def test_meetings_come_first_in_the_brief():
    from automation import morning_brief as mb
    result = {"meetings": MEETINGS, "emails": [], "drafts": [], "action_items": [], "linkedin": [],
              "inbox_overview": "quiet", "not_drafted": [], "replies_found": [], "sent_not_logged": []}
    text = mb.render(TODAY, result, [], [], [], {"logged_sent": [], "logged_replies": [], "crm_drafts": 0}, [])
    assert text.index("## Meetings today") < text.index("## At a glance") < text.index("## Drafts to approve")
    assert text.index("Thomas Henniger") < text.index("Luke Hibberd")
    assert "[prep doc](https://claude.ai/artifact/luke) · [join](https://meet.google.com/l)" in text


def test_a_forced_rerun_keeps_the_meetings_already_prepared():
    from automation.morning_brief import merge_meetings
    new = [{"time": "18:00", "title": "Late booking", "with": "Z", "summary": "s", "doc_url": "https://claude.ai/artifact/z"}]
    assert [m["title"] for m in merge_meetings(MEETINGS, new)] == ["Luke call", "Demo Thomas", "Late booking"]
