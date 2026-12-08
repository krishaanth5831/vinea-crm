# Automation: morning brief, Monday plan, send and post-meeting skills

Two scheduled jobs and two Claude Code skills on top of the CRM. Python does the deterministic work: reading the CRM, picking who is due, writing notes, ledgers and CRM rows. Claude does the reading and writing that needs judgement, through `claude -p` with the Gmail, Calendar and Claude Docs connectors.

A scheduled run can read and draft, but it **can never send**. The tool allowlist in `common.py` has no send, reply or forward tool, and Bash, Write and web access are blocked. Sending happens only in `/send-drafts`, after you approve.

| What | When | Output |
|---|---|---|
| `morning_brief.py` | daily 07:00 (`vinea-morning-brief.timer`) | vault `12 Briefs/(C) YYYY-MM-DD Morning Brief.md` + the same as a Claude Doc opened in Chrome, Gmail drafts + CRM drafts, meeting-prep Claude Docs, ledger `data/briefs/` |
| `monday_plan.py` | Mondays 07:45 (`vinea-monday-plan.timer`) | vault `12 Briefs/(C) YYYY-MM-DD Monday Plan.md` + the same as a Claude Doc opened in Chrome, one investor-update Gmail draft (you in To, investors in Bcc) |
| `skills/send-drafts` | `/send-drafts` | sends the drafts you approve, then `drafts.py sent` records each one in the CRM |
| `skills/post-meeting` | `/post-meeting [who]` | waits for the Gemini notes, writes a vault note, logs the meeting in the CRM, drafts a keep-warm email |

The Claude Doc is a copy of the vault note, made after the note is written: Python builds the doc's content and a small `claude -p` run (Sonnet) passes it to the Claude Docs connector unchanged. Its link goes under the note's title and into the ledger, and Chrome opens it through a transient `systemd-run` unit so it survives the timer's service. If the doc fails, the note is still there.

The rules every draft follows live in the private vault note `12 Briefs/(C) Brief Rules.md`, read at run time. Change behaviour there. Your address (and an optional `CLAUDE_CODE_OAUTH_TOKEN`) goes in the git-ignored `data/automation.env`.

## Install

```bash
cp automation/systemd/vinea-*.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now vinea-morning-brief.timer vinea-monday-plan.timer
ln -s "$PWD/automation/skills/send-drafts" ~/.claude/skills/send-drafts
ln -s "$PWD/automation/skills/post-meeting" ~/.claude/skills/post-meeting
```

## Run by hand

```bash
.venv/bin/python -m automation.morning_brief --dry-run   # context + prompt, no Claude
.venv/bin/python -m automation.morning_brief --force     # run again today
.venv/bin/python -m automation.monday_plan --force
.venv/bin/python -m automation.morning_brief --doc-only  # (re)make today's Claude Doc and open it
.venv/bin/python -m automation.monday_plan --doc-only --date 2026-12-07
.venv/bin/python -m automation.drafts list               # drafts waiting for approval
journalctl --user -u vinea-morning-brief -n 50           # last run's log
```

## Follow-up ladder

A person gets a follow-up draft when all of these hold:
- their last email went unanswered for 7 days
- their card has no hold, park or later-date note, and no future `next_date`
- no draft to their address is pending

The step depends on what came before:
- One unanswered email → a follow-up.
- Two unanswered emails → a last email.
- Three unanswered emails → a call if a number is on file, otherwise a suggestion to close the card.
- Someone who talked to us before gets at most two warm nudges.

Limits: 12 follow-ups and 10 replies per morning. Claude checks Gmail for a reply before drafting each one.

## Limits

- **WhatsApp** isn't read. The brief lists only the WhatsApp to-dos already in the CRM.
- **LinkedIn** is read only through its notification emails.
- **Meeting prep** goes into Claude Docs. The artifacts connector isn't available to scheduled runs.
- **Gmail drafts** never contain links, because the connector rewrites them.
