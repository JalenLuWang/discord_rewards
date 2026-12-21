# Scrim schedule setup

This feature adds independent scrim tables to the existing PostgreSQL database. It does not migrate or reset rewards data. Test on a separate Discord test guild and database before deploying; do not run two bot instances against the same guild.

1. Back up production PostgreSQL before deploying.
2. Create a read-only schedule channel (members can view and use application commands; bot can send messages, embed links, attach files, read history and manage messages to pin).
3. Allow the bot to Mention @everyone, @here, and All Roles in the separate #scrim, #coaching and #mrc reminder channels for the 11 AM match-day announcement. Also allow Embed Links in these channels so the live attendance names are visible. No reminder role is required.
4. For live calendar subscriptions, enable a public HTTPS domain for the existing Railway bot service, set SCRIM_PUBLIC_URL to that origin (no trailing path) and ensure PORT matches the domain's target port. The bot uses aiohttp (a discord.py dependency). No Google API credentials needed.
5. Run /scrim setup with the schedule channel and optional reminder_channel:#scrim. Existing installations can run /scrim reminder-channel channel:#scrim without changing the dashboard or calendar. A unique #scrim channel is discovered automatically if no regular-scrim reminder channel is configured. Coaching and MRC reminders always use the unique text channels named #coaching and #mrc; if missing or ambiguous, reminders for that format are skipped. Optional calendar_url is a link to a separately managed shared calendar; the bot does not modify that calendar.
6. Run /scrim add with date YYYY-MM-DD and 24-hour Eastern time, opponent, BO3/BO5/MRC/Coaching, optional notes and duration (default 120 minutes), screenshot and faction URL.

The dashboard shows Monday–Sunday in Eastern time; event timestamps render in each viewer's local time. The same pinned dashboard rolls over each Monday at midnight Eastern (within the maintenance loop interval). Every confirmed event has counted RSVP buttons and a View Details button on the chronological dashboard; larger weeks use ordered continuation messages. View Details immediately sends a private card with attendance, notes, scouting images and links; /scrim details event_id:ID opens the same card. The dashboard also shows available players and nonempty notes. Previous-week cards are removed on rollover, surplus continuation messages are deleted, and cancelled or moved-out-of-week cards disappear; database records remain for award deduplication and operational purposes. No match history UI or result tracking.

Use /scrim edit, cancel, image (up to three images of 4 MB each), rest, roster, refresh, calendar and award. The dashboard and RSVP controls are refreshed on startup; editing preserves all existing responses, including when time changes. For points use /scrim award with the actual participating members (including benched) and MVP/SVP winners. Do not also award that match with an unrelated /points scrim event ID; the existing ledger deduplicates identical keys only.

Calendar: subscribe in Google Calendar on desktop via Other calendars > From URL, using the dashboard's .ics URL. Apple/Outlook can subscribe to the same URL. Google refresh timing is outside the bot's control. Individual Google Calendar buttons and /scrim calendar downloads are snapshots, not subscriptions. The feed uses a random bearer token, so anyone with the URL can read upcoming opponent names and times; do not share it outside the team. Images and member lists are excluded.

Smoke tests before production:
- Start with a fresh test database and verify slash command registration.
- Add an event, verify dashboard and compact RSVP buttons, available member names, notes and one-click private scouting images, edit time and verify RSVPs are preserved and cards reorder.
- Restart, confirm dashboard and attendance buttons still work.
- Subscribe to calendar feed, verify event edits/cancellations change the served ICS.
- Check the 11 AM Eastern @everyone announcement and one-hour RSVP-only reminder (all RSVP statuses), and verify both are deleted at scrim start or after cancellation/rescheduling, including after restarting the bot.
- Award an elapsed test scrim twice and verify the second attempt does not change balances.
- Confirm existing points commands and leaderboard still function.

Reminders run once per minute: 11 AM Eastern match-day announcements (catch-up if more than 60 minutes remain), followed by a one-hour reminder to all respondents. Both are removed at the scheduled start. No 24-hour or 15-minute reminders remain. Both reminders go to #scrim (or the configured scrim channel), #coaching or #mrc according to format and share RSVP counts with the dashboard. Each reminder lists the names of the Going, Tentative and Not free groups and refreshes them after votes. Reminders due together are sent in chronological event order. Vote updates do not re-ping members.
