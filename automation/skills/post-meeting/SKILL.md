---
name: post-meeting
description: After a Google Meet with a grower, investor, engineer or partner, wait for the "Notes by Gemini" email, read the notes and transcript, write an analysis note in the Vinea vault, log the meeting in the CRM and draft a short keep-warm email to the people in the meeting, sent only after approval. Use when the user says /post-meeting, "I just had a meeting with X", "do the follow-up for the meeting", or "the Gemini notes for X are in".
---

# Post-meeting

Run this right after a meeting. Optional argument: who or what the meeting was ("Lennart", "Frestia"). Without one, use the most recent calendar event today that has ended and has other attendees.

Paths:
- CRM repo: `~/Desktop/personal_projects/github/vinea-crm` (Python: `.venv/bin/python`)
- Vault Vinea folder: `~/Desktop/personal_projects/k7_ideaverse_2.0/03 Projects/Vinea`
- Rules (read first, they override everything): `12 Briefs/(C) Brief Rules.md` in that folder
- Meeting notes: `02 Customer Meetings/Interview Synthesis/`, listed in `02 Customer Meetings/Meetings Index.md`
- Playbook: `02 Customer Meetings/(C) Meeting Playbook — Discovery Call to Signed LOI.md`

## 1. Identify the meeting

- Calendar `list_events` for today, or search by the argument. Note the title, start and end, and attendee addresses. The attendees other than the user are "them".
- Grep the CRM people for those addresses or names:
  ```bash
  cd ~/Desktop/personal_projects/github/vinea-crm && .venv/bin/python - <<'EOF'
  import sqlite3; c = sqlite3.connect('file:data/crm.db?mode=ro', uri=True)
  for r in c.execute("select id,name,company,track,stage,email,phone,next_step,next_date from people where email like ? or name like ?", ('%NAME_OR_ADDRESS%','%NAME_OR_ADDRESS%')): print(r)
  EOF
  ```
  Also read their touches (timeline) and any earlier note in `Interview Synthesis/` about them or their company.

## 2. Wait for the Gemini notes

- Search Gmail: `from:gemini-notes@google.com newer_than:1d`, and match the subject (`Notes: "<meeting title>" <date>`).
- If it isn't there yet, start a background timer (`sleep 120` with `run_in_background`). When it finishes, search again. Keep going for up to 45 minutes. Tell the user once that you are waiting; don't narrate each check. If nothing has arrived after 45 minutes, say so and offer to continue from the user's own notes.

## 3. Read the notes and the transcript

- `get_thread` on the Gemini email with `messageFormat: FULL_CONTENT`. The plain text holds the summary and next steps. In `htmlBody`, find `docs.google.com/document/d/<DOC_ID>`.
- The transcript is in that Google Doc. Read it through Chrome, where the user is logged in:
  1. Open a tab on `https://docs.google.com/document/d/<DOC_ID>/edit`.
  2. Run this in that tab with javascript_tool. Docs blocks `innerHTML` (Trusted Types), so build the element. Do not read the result in JS: its output is cut at about 1k characters.
     ```js
     await fetch('/document/d/<DOC_ID>/export?format=txt').then(r => r.text()).then(t => { const pre = document.createElement('pre'); pre.textContent = t; document.body.replaceChildren(pre); return t.length; })
     ```
  3. Read it with `get_page_text` (max_chars 60000). The export holds Gemini's notes, a timestamped "Details" summary and the full transcript. Save a timestamped condensed transcript (who said what, keeping every figure and quote) to `$TMPDIR/transcript.txt`.
  4. Close the tab.
- If Chrome isn't available, continue with the email summary and say that the transcript wasn't read.

## 4. Analyse

Work out the following from the transcript (prefer it over Gemini's summary, which garbles names and figures):
- Who was there and their role. Who decides, and who champions.
- What they said, grouped by topic, in their own words where it matters.
- Figures they gave. These are internal only.
- Objections and worries.
- Promises: what the user promised them, what they promised the user, and any dates.
- For a grower: which playbook meeting this was, whether it reached its goal, and what the next meeting is.
- Hypotheses it confirms or breaks, if any.
- What it means for Vinea: tag modules (SPINE, BLUSH, SHEAR, HOIST, RAVEN) where it applies.
- Next step, with the date if one was agreed, and the channel (email, WhatsApp, phone).

## 5. Write the vault note

- File: `02 Customer Meetings/Interview Synthesis/(C) Interview Synthesis — <Name> (<Org>) — <YYYY-MM-DD>.md`. For a meeting with several people, use the main contact's name.
- Shape it like the existing notes in that folder, for example the Ali Khaleel note:
  - header lines: **Who**, **On the call** and **Transcript** (the Gemini doc id, and the transcript quality)
  - `## What they said`, by topic
  - `## Numbers they gave (internal)`
  - `## Objections`
  - `## Promises` (ours / theirs)
  - `## What it means for Vinea`
  - `## Follow-ups` as checkboxes
- At the top, link earlier notes about the same person or company (`Earlier: [[...]]`).
- Add a line under `## Logged conversations` in `02 Customer Meetings/Meetings Index.md`: `- [[Interview Synthesis/(C) Interview Synthesis — ...]]` plus a few words on what came out of it. Do not change anything else in that file.
- Plain and short. No padding.

## 6. Log it in the CRM

Write a short summary (three to six lines: what happened, what was agreed, the next step) to `$TMPDIR/summary.txt`, then run:
```bash
cd ~/Desktop/personal_projects/github/vinea-crm && .venv/bin/python -m automation.drafts log-meeting --person <ID> --summary-file $TMPDIR/summary.txt --transcript-file $TMPDIR/transcript.txt --next-step "<next step>" --next-date <YYYY-MM-DD or omit> --at "<YYYY-MM-DD HH:MM of the meeting>"
```
- If the person isn't in the CRM yet, ask the user whether to add them (track, company).
- If the meeting moved them up a stage (for example call → demo), say so and ask before changing the stage.

## 7. Draft the keep-warm email

- To: their address or addresses from the calendar invite. Put a colleague who joined in Cc.
- Thread it: find the latest thread with them (`from:<addr> OR to:<addr>`) and use `create_draft` with `replyToMessageId` = the last message, subject "Re: <that subject>". If there is no thread, start a new one with the subject "Thank you for today, <First name>".
- Body, about 80 to 150 words:
  - thanks
  - two or three lines that show you listened (what they told you, in plain words, with NO figures they gave)
  - what you will do next and anything you promised to send
  - the agreed next step or meeting
  - the exact signature
- Rules: no URLs ("I can send the link"), no numbers apart from the date of an agreed next meeting written like "Thursday 17 December", no demo promises beyond what was agreed, never commit to a time that wasn't agreed. No opt-out line.
- If they agreed to continue on WhatsApp, also write the WhatsApp message text, add it as a CRM draft with channel whatsapp, and show it to the user to paste. WhatsApp can't be sent from here.
- Register the draft so `/send-drafts` and the CRM know about it:
  ```bash
  .venv/bin/python -m automation.drafts add --person <ID> --to <addr> [<addr2>] --subject "<subject>" --summary "<one sentence>" --gmail-draft-id <id> --thread-id <thread> --body-file $TMPDIR/email.txt
  ```

## 8. Report

Give the user:
- the email in full and its one-line summary
- the vault note link
- what was logged in the CRM
- any stage change to approve
- the open follow-ups

Send the email only when the user approves it: use `/send-drafts`, or send that one draft and then run `drafts sent <ref>`.
