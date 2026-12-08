---
name: send-drafts
description: Send the Vinea email drafts that the morning brief, the Monday plan or /post-meeting prepared, but only the ones the user approves, and record each send in the CRM. Use when the user says /send-drafts, "send 1 and 3", "approve the drafts", "send the follow-ups", "send the investor update", or asks what drafts are waiting.
---

# Send approved drafts

The morning brief (daily), the Monday plan and `/post-meeting` leave Gmail drafts plus a ledger in `~/Desktop/personal_projects/github/vinea-crm/data/briefs/`. This skill sends the ones the user approves and records them. **Nothing is sent without the user's explicit approval in this conversation.**

## Steps

1. List what is waiting:
   ```bash
   cd ~/Desktop/personal_projects/github/vinea-crm && .venv/bin/python -m automation.drafts list
   ```
   Each item has a ref like `2026-12-08-morning-brief#3`, a kind (reply, follow_up, last_email, warm_nudge, investor_update, post_meeting), the recipients, the Gmail draft id and a one-line summary.

2. Show the user a short numbered list (number, kind, to, the one-line summary). Numbers the user gives ("send 1, 3, 4") refer to today's morning brief numbering when they match a `#n` in today's brief; otherwise to the list you showed. If the user has not said which ones, ask. "Send all" means every item listed.

3. For each approved item, in order:
   - `get_draft` with the draft id. If it no longer exists, the user probably sent or deleted it in Gmail: search `in:sent subject:"<subject>"` for the last few days. If it was sent, record it with `drafts sent <ref> --already-logged` when the CRM timeline already has that "Sent:" touch (the morning brief logs hand-sent mail), otherwise plain `drafts sent <ref>`. Don't send anything. If it wasn't sent, report it as missing and move on.
   - Check the draft's To matches the ledger's `to` (for `investor_update`: To is the user, recipients are in Bcc). If it differs, show the user and ask before sending.
   - `send_message` with `draftId` only (no other fields).
   - Record it: `.venv/bin/python -m automation.drafts sent <ref>`. This marks the CRM draft sent, logs the touch, moves a new card to contacted and books the follow-up date. For the investor update, it logs a touch on every Bcc recipient and moves contacted angels to the update list.

4. Items the user rejects: `.venv/bin/python -m automation.drafts skip <ref>`. Delete the Gmail draft only if the user asks.

5. Report in two lines: what was sent and what failed or is still waiting.

## Rules

- Never send an item the user did not approve, and never send a new email that isn't one of these drafts.
- If the user wants a change first, make it with `update_draft`, keeping `to`, `subject` and `body` and leaving out any URL (the Gmail connector rewrites links). If the draft is threaded, `update_draft` keeps the quoted earlier message. Then show the new text and wait for approval.
- Follow the vault rules: `~/Desktop/personal_projects/k7_ideaverse_2.0/03 Projects/Vinea/12 Briefs/(C) Brief Rules.md`.
- The CRM web server, if running, picks up the changes on reload; there's no need to restart it.
