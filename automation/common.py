"""Shared pieces for the scheduled jobs (morning brief, Monday plan) and the
skills that act on their output (send-drafts, post-meeting).

Design:
- Python owns everything deterministic: reading the CRM, picking who is due,
  writing the vault note, the ledger and CRM draft rows.
- `claude -p` does the parts that need judgement and the Google connectors
  (Gmail, Calendar, Claude Docs). It may read and draft, never send: the
  allowlist below has no send/reply/forward tool and Bash/Write are blocked.
- Private rules, names and voice live in the vault note "(C) Brief Rules",
  read at run time, so this public repo holds only generic code.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from crm import config, db  # noqa: E402

TZ = ZoneInfo("Europe/Amsterdam")
HOME = Path.home()
CLAUDE_BIN = Path(os.environ.get("CLAUDE_BIN") or HOME / ".local/bin/claude")
VAULT = HOME / "Desktop/personal_projects/k7_ideaverse_2.0"
VINEA = config.VAULT_VINEA
BRIEFS_DIR = VINEA / "12 Briefs"
BRIEFS_INDEX = BRIEFS_DIR / "(C) Briefs Index.md"
RULES_NOTE = BRIEFS_DIR / "(C) Brief Rules.md"
DAILY_LOG_DIR = VINEA / "10 Daily Log"
MEETINGS_DIR = VINEA / "02 Customer Meetings"
PROMPTS = Path(__file__).resolve().parent / "prompts"
# Ledgers + the context files handed to Claude. data/ is git-ignored.
RUNS_DIR = config.DATA_DIR / "briefs"

SELF_EMAIL = os.environ.get("VINEA_SELF_EMAIL", "")  # set in the systemd unit

G = "mcp__claude_ai_Gmail__"
C = "mcp__claude_ai_Google_Calendar__"
D = "mcp__claude_ai_Claude_Docs__"
GMAIL_READ = [G + t for t in ("search_threads", "get_thread", "list_drafts", "get_draft", "list_labels")]
GMAIL_DRAFT = [G + "create_draft"]
CALENDAR_READ = [C + t for t in ("list_events", "get_event", "list_calendars", "search_events")]
DOCS = [D + t for t in ("guide", "batch", "create", "read", "query", "update")]
# Never available to a scheduled run, whatever a prompt or an email says.
NEVER = ["Bash", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch", "Agent",
         G + "send_message", G + "reply", G + "forward", G + "update_draft", G + "delete_draft",
         G + "trash_message", G + "trash_thread", G + "mark_message_spam", G + "mark_thread_spam",
         G + "label_message", G + "label_thread", G + "unlabel_message", G + "unlabel_thread",
         G + "update_message_labels", G + "create_label", G + "delete_label", G + "update_label",
         G + "apply_sensitive_message_label", G + "apply_sensitive_thread_label",
         C + "create_event", C + "update_event", C + "delete_event", C + "respond_to_event",
         D + "delete", D + "export"]


def read_scope(*dirs: Path) -> list[str]:
    """Permission rules that let Claude read (not write) inside these folders."""
    rules = []
    for d in dirs:
        p = str(Path(d).resolve())
        rules += [f"Read(/{p}/**)", f"Grep(/{p}/**)", f"Glob(/{p}/**)"]
    return rules


def today() -> date:
    return datetime.now(TZ).date()


def rules_text() -> str:
    return RULES_NOTE.read_text(encoding="utf-8")


def prompt(name: str, **fields) -> str:
    text = (PROMPTS / name).read_text(encoding="utf-8")
    for k, v in fields.items():
        text = text.replace("{{" + k + "}}", str(v))
    return text


def run_claude(task: str, schema: dict, allowed: list[str], *, model: str = "opus",
               effort: str = "high", timeout: int = 2400, log: Path | None = None) -> dict:
    """Run one headless Claude task and return its structured output."""
    cmd = [str(CLAUDE_BIN), "-p", task,
           "--model", model, "--effort", effort,
           "--setting-sources", "",
           "--no-session-persistence",
           "--output-format", "json",
           "--json-schema", json.dumps(schema),
           "--allowedTools", *allowed,
           "--disallowedTools", *NEVER]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                       cwd=str(RUNS_DIR), stdin=subprocess.DEVNULL)
    if log:
        log.write_text(r.stdout + "\n--- stderr ---\n" + r.stderr, encoding="utf-8")
    if r.returncode != 0:
        raise RuntimeError(f"claude -p failed ({r.returncode}): {(r.stderr or r.stdout)[-800:]}")
    out = json.loads(r.stdout)
    if out.get("is_error") or "structured_output" not in out:
        raise RuntimeError(f"claude -p gave no structured output: {str(out.get('result'))[:800]}")
    return out["structured_output"]


def notify(title: str, body: str) -> None:
    """Desktop notification; silently skipped when there is no session bus."""
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "Vinea", title, body], capture_output=True)


# ------------------------------------------------------------------ CRM ----

def crm(readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn
    return db.connect()


def rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


def people_dump(conn, path: Path) -> None:
    """Directory of everyone in the CRM plus a short timeline, for lookups by
    name or address (Claude greps it). Transcripts are left out."""
    people = rows(conn.execute(
        "SELECT id, name, company, track, stage, email, phone, linkedin != '' AS has_linkedin, "
        "next_step, next_date, referred_by FROM people ORDER BY id"))
    touches = rows(conn.execute(
        "SELECT person_id, at, kind, channel, substr(body, 1, 600) AS body FROM touches ORDER BY at"))
    by_person: dict[int, list] = {}
    for t in touches:
        by_person.setdefault(t["person_id"], []).append(
            f'{t["at"][:16]} {t["kind"]}/{t["channel"] or "-"}: {t["body"]}')
    with path.open("w", encoding="utf-8") as f:
        for p in people:
            p["timeline"] = by_person.get(p["id"], [])[-12:]
            f.write(json.dumps(p, ensure_ascii=False) + "\n")


# --------------------------------------------------------------- ledger ----

def ledger_path(kind: str, d: date) -> Path:
    return RUNS_DIR / f"{d.isoformat()}-{kind}.json"


def load_ledger(kind: str, d: date) -> dict | None:
    p = ledger_path(kind, d)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def save_ledger(kind: str, d: date, data: dict) -> Path:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    p = ledger_path(kind, d)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def known_draft_ids(days: int = 21) -> set[str]:
    """Every Gmail draft id any recent ledger already tracks (any status)."""
    ids = set()
    for p in RUNS_DIR.glob("*.json"):
        try:
            if (today() - date.fromisoformat(p.name[:10])).days > days:
                continue
        except ValueError:
            continue
        for item in json.loads(p.read_text(encoding="utf-8")).get("drafts", []):
            if item.get("gmail_draft_id"):
                ids.add(item["gmail_draft_id"])
    return ids


def open_ledger_items(days: int = 14) -> list[dict]:
    """Drafts from recent ledgers that are still waiting for approval, once
    per Gmail draft (the oldest ledger entry wins)."""
    out, seen = [], set()
    for p in sorted(RUNS_DIR.glob("*.json")):
        try:
            d = date.fromisoformat(p.name[:10])
        except ValueError:
            continue
        if (today() - d).days > days:
            continue
        data = json.loads(p.read_text(encoding="utf-8"))
        for item in data.get("drafts", []):
            gid = item.get("gmail_draft_id")
            if gid and gid in seen:
                continue
            seen.add(gid)
            if item.get("status", "pending") == "pending":
                out.append({**item, "ledger": p.name})
    return out


# ---------------------------------------------------------------- vault ----

def link_from_index(note_name: str, line: str) -> None:
    """Add `line` under '## Briefs' in the Briefs index unless the note is
    already linked there (no orphans)."""
    text = BRIEFS_INDEX.read_text(encoding="utf-8")
    if f"[[{note_name}]]" in text:
        return
    head, sep, tail = text.partition("## Briefs\n")
    if not sep:
        text = text.rstrip() + "\n\n## Briefs\n"
        head, sep, tail = text.partition("## Briefs\n")
    BRIEFS_INDEX.write_text(head + sep + line + "\n" + tail, encoding="utf-8")


DIGIT_RE = re.compile(r"\d")
URL_RE = re.compile(r"https?://|www\.|\b[a-z0-9-]+\.(?:com|nl|eu|io|ai|org|net|de|uk|be)\b", re.I)
BANNED = ["just", "recently", "quick", "circling back", "touching base", "bumping",
          "revolutionary", "cutting-edge", "game-changer"]
OPT_OUT = "If you'd rather not hear from me again, just say so and I won't write again."
PHONE = os.environ.get("VINEA_PHONE", "")  # signature phone, from data/automation.env


def copy_problems(body: str) -> list[str]:
    """Mechanical check of an outward email body against the hard rules.
    Dates of earlier contact are allowed, so digits are reported, not fatal."""
    problems = []
    core = (body.replace(PHONE, "") if PHONE else body).replace(OPT_OUT, "")
    if URL_RE.search(core):
        problems.append("contains a link or domain")
    for w in BANNED:
        if re.search(rf"\b{re.escape(w)}\b", core, re.I):
            problems.append(f'uses "{w}"')
    if "!" in core:
        problems.append("exclamation mark")
    stray = [m for m in re.findall(r"[^\n]*\d[^\n]*", core)
             if not re.search(r"\b\d{1,2} (January|February|March|April|May|June|July|August|"
                              r"September|October|November|December)\b|20 to 30 minutes", m)]
    if stray:
        problems.append("digits: " + " | ".join(s.strip()[:60] for s in stray[:3]))
    return problems
