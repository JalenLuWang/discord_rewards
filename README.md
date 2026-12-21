# KillSwitch — Marvel Rivals Rewards & Scrim Schedule Bot

A Discord bot for KillSwitch's competitive team, using **Railway + PostgreSQL**. It combines a live scrim schedule, opponent scouting, attendance and calendar subscriptions with the existing points ledger, redemption approvals and auto-updating leaderboard.

- **Scheduling:** `/scrim` — weekly dashboard, opponent images, attendance, rosters, reminders and calendars.
- **Rewards:** `/points` — participation and performance awards, balances, cash and skin redemptions.

## KillSwitch scrim schedule

The bot maintains **one shared, pinned dashboard** in `#scrim-schedule`. It displays Monday–Sunday, with confirmed scrims, rest days and pending dates. The same message updates automatically when admins make changes and rolls over on Monday at midnight Eastern time (checked once per minute while online, or on startup after downtime). Future-week scrims can be entered ahead of time.

### Compact weekly schedule and private details

Each scheduled event displays its date, local start time, format and expected duration, followed by Available, Tentative, Unavailable and View Details buttons. Counts are shared with both reminder messages. Regular scrims use **KillSwitch vs. [Opponent]**; coaching and MRC use their own event names.

View Details sends a private event card immediately, including attendance lists, notes, uploaded opponent screenshots, faction links and the individual calendar link. `/scrim details event_id:1` opens the same card. The dashboard shows available members and nonempty notes above the RSVP controls. Vote changes update the public dashboard and active reminders, and update the private card when voting from it.

The bot updates the schedule chronologically and uses continuation messages if Discord's component limits are reached. Weekly rollover removes old display pages, not stored attendance. Editing an event preserves votes; attendance closes at start. 

### Scheduling commands

| Command | Purpose | Access |
| --- | --- | --- |
| `/scrim setup` | Select the schedule channel, optional reminder channel and shared calendar link | Manage Server |
| `/scrim reminder-channel` | Set the reminder channel for regular scrims | Manage Server |
| `/scrim details` | Privately view full event details and screenshots | Members |
| `/scrim add` | Create a scrim with opponent, date, time, format and optional screenshot | Manage Server |
| `/scrim edit` | Edit opponent, date, time, format, duration, faction URL, notes or replace image by event ID; preserve votes | Manage Server |
| `/scrim cancel` | Cancel a scrim by event ID | Manage Server |
| `/scrim image` | Add or replace opponent screenshots | Manage Server |
| `/scrim rest` | Mark or unmark a rest day | Manage Server |
| `/scrim roster` | Assign starting six and substitutes | Manage Server |
| `/scrim refresh` | Refresh the pinned dashboard | Manage Server |
| `/scrim calendar` | Download upcoming scrims as an .ics file | Members |
| `/scrim award` | Award participation and MVP/SVP points for an elapsed scrim | Manage Server |

**Examples** (enter options through Discord's slash command interface):

- `/scrim setup channel:#scrim-schedule`
- `/scrim add opponent:ISOTOPE-8 day:2026-12-06 time:20:00 format:BO5`
- `/scrim image event_id:1 attachment:<upload>`
- `/scrim rest day:2026-12-01 enabled:True`
- `/scrim edit event_id:1 time:21:00`

Dates use YYYY-MM-DD, and times use 24-hour Eastern time (including daylight saving). Duration defaults to 120 minutes. Discord timestamps display in each member's local time zone. Use the actual event ID displayed on the dashboard, not necessarily the example ID.

### Edit match details without resetting votes

Use `/scrim edit event_id:1` and supply only fields you want to change: `opponent`, `day`, `time`, `format`, `duration`, `faction_url`, `notes`, or `image` (replaces existing screenshots). Use `clear_faction_url` or `clear_notes` to remove those values. Existing `/scrim image` and `/scrim roster` commands remain available. All edits keep the same event ID and RSVP rows; players should review any changed start time and update their votes if needed.

### Reminders and schedule changes

- At 11 AM Eastern, confirmed events later that day receive an @everyone announcement in the event's reminder channel. Catch-up announcements are sent when more than an hour remains.
- One hour before the event, everyone who has RSVP'd is tagged (all statuses). If nobody has responded, the final reminder is skipped.
- Both reminders list the names of players who RSVP'd Going, Tentative or Not free, and include RSVP buttons with the same live counts as the dashboard. Names and counts refresh together when someone changes their RSVP. Vote changes never repeat the original ping. When multiple reminders are due together, they are sent by event start time, earliest first (event ID breaks ties). Previously delivered messages are not reordered.
- Reminders disappear at the scheduled start or when an event is cancelled/rescheduled; the minute-based loop can take up to a minute while online, and cleanup resumes after restart.
- Regular scrims use the configured reminder channel or a unique #scrim text channel; Coaching uses #coaching, and MRC uses #mrc. Both reminder times use the same routing. To configure regular scrims explicitly, run `/scrim reminder-channel channel:#scrim`. Dedicated coaching and MRC channels are discovered by exact name (case insensitive). Missing or ambiguous destinations are skipped, not redirected. Allow the bot to view, send messages, embed links, read history and mention @everyone in all three channels.
- Existing active reminders in a former destination are moved to the correct channel without re-pinging. Administrative confirmations, edits and cancellations still go only to the points log channel.

### Calendar subscription

Enable a public HTTPS domain on the Railway bot service and configure `SCRIM_PUBLIC_URL` and `PORT` as described below. Members can then subscribe to the dashboard's live .ics feed using Google Calendar (desktop: Other calendars > From URL), Apple Calendar or Outlook. The feed automatically reflects upcoming scrim changes; calendar clients control refresh timing. The subscription URL stays the same across weeks.

Individual Google Calendar event links and `/scrim calendar` downloads are snapshots and do not automatically update. No Google API credentials are required. The optional `calendar_url` in setup links to an external shared calendar but does not synchronize it.

### Rewards integration

After a scrim's scheduled end, use `/scrim award` with the event ID, actual participants (including benched players) and MVP/SVP winner(s). Attendance responses alone never award points. The existing ledger prevents repeat awards with the same event key; do not also award the same match through `/points scrim` using a different ID.

For detailed configuration and smoke tests, see [SCRIM_SETUP.md](SCRIM_SETUP.md).

## Reward policy

> **1 point = $1.** Cash withdrawals become available once you've earned at least **10 points ($10)**. You may then request **any whole-dollar amount of $10 or more**, up to your available points balance. Cash withdrawals do not have to be in multiples of $10. For example, **11 points = $11**, **17 points = $17**, and **25 points = $25**.
> **Skins cost 20 points each**. Each skin retains the existing **up to $20** in-game purchase value limit. Every reward request needs admin approval. Cash is paid by the admins through Zelle, Venmo, or PayPal; skins are sent in-game. The bot does not automatically deliver rewards.

The *minimum* of 10 points applies to each cash redemption request; requesting less than $10 is not supported, even if a member has previously earned 10 or more points. This avoids approving sub-$10 cash payouts.

**Examples**

| Current points | Cash request | Skin request |
| ---: | --- | --- |
| 9 | Not yet eligible | Not yet eligible |
| 10 | $10 | Not eligible |
| 13 | $10–$13 | Not eligible |
| 17 | $10–$17 | Not eligible |
| 25 | $10–$25 | Up to 1 skin |
| 50 | $10–$50 | Up to 2 skins |

## `/points redeem` command

- `/points redeem reward:Cash points:17` requests **$17 cash** at a cost of 17 points.
- `/points redeem reward:Cash` defaults to **$10 cash** at a cost of 10 points.
- `/points redeem reward:Skin quantity:1 details:Desired skin name` requests **one skin for 20 points**.
- `/points redeem reward:Skin quantity:2 details:Two skin names` requests **two skins for 40 points**.

Cash requires `points` to be a whole number of at least 10. For cash, leave `quantity` as 1. For skins, use `quantity` (1–25), leave `points` empty, and specify the requested skin(s) in `details`. Members must have enough points at request time and approval time. The bot allows one pending redemption per member; points are deducted only after an admin uses `/points approve`.

**Existing pending redemptions:** Their stored point costs are **not retroactively changed**. Review old requests before approving, and deny/recreate any request that should follow the new rates. Existing balances and transaction history are unaffected.

## Point earning rules (unchanged)

| Event | Participation | First MVP/SVP | Second MVP/SVP |
| --- | ---: | ---: | ---: |
| Scrim (per BO3/BO5) | +1 | +9 | — |
| MRC (weekly participation) | +1 once/week | — | — |
| MRC stage/day | — | +29 | +14 |
| Full-day tournament outside MRC | +1 | +19 | +9 |

Participation and performance awards stack. When players tie, their occupied performance prize slots are pooled, divided evenly and rounded to the nearest whole point (half points round up). For example, two players tied for MRC first split 29 + 14 = 43, earning 22 each. Four tied for scrim first split 9, earning 2 each. Rounding can make the total allocated greater or less than the nominal pot.

- `/points scrim`: Record roster participation, including benched members, and award first-place MVP/SVP performance points.
- `/points mrc-week`: Award +1 once per member in a Monday-based week.
- `/points mrc-stage`: Award first and second MVP/SVP points for a stage/day.
- `/points tournament`: Award full-day participation and performance bonuses.
- `/points add`, `/points remove`: Bulk manual point adjustments (up to 25 server members) with mandatory `reason`.
- `/points remove-rank rank:12 total_points:10 reason:Correction`: Deduct 10 points from the current #12 leaderboard account, including a member who left Discord. A private confirmation shows the exact account ID and balance; the selected account does not change if ranks shift.
- `/points transfer source:#12 destination:#3 amount:10 reason:Correction`: Move points between two accounts. Both selectors accept a rank, mention or numeric Discord ID. Former members with an active stored balance can be senders; the recipient must be a current, non-bot server member. Confirm the two account IDs before applying. Both ledger entries commit together, balances never go negative, and transfers cannot consume points needed for a pending redemption.
- `/points remove-player`: Clear all points and remove up to 25 members from the leaderboard, with reason.
- `/points restore-player`: Restore eligible members at 0 points, with reason.
- `/points leaderboard`, `/points balance`, `/points history`: View point records.
- `/points setup`, `/points refresh`: Manage auto-updating pinned leaderboard and logging channels.
- `/points redeem`, `/points requests`, `/points approve`, `/points deny`: Member redemptions and admin review.

Administrative commands use the **Manage Server** Discord permission in this code; this does not require the full Administrator permission. The bot does not automatically read Marvel Rivals matches: admins submit event results.

## Deploy to Railway

1. **Back up the existing PostgreSQL database.** Do not delete or recreate it. Scheduling tables are created automatically and independently of the rewards ledger.
2. Deploy the repository's `main` branch using the existing Railway service. If automatic deployments are enabled, Railway should deploy new commits automatically.
3. Check deployment logs for successful startup and Discord slash command synchronization.
4. Create a read-only `#scrim-schedule` channel. Members need View Channel and Use Application Commands; the bot needs Send Messages, Embed Links, Attach Files, Read Message History and Manage Messages (for pinning), as well as access to the channel.
5. Run `/scrim setup channel:#scrim-schedule` and add your first scrim.
6. For live calendar subscriptions, enable a Railway public HTTPS domain and configure the optional variables below; redeploy and run `/scrim refresh`.
7. Verify the dashboard, matchup cards, images, attendance, reminders and existing points commands before relying on them in production.

| Variable | Purpose |
| --- | --- |
| `DISCORD_TOKEN` | Discord Developer Portal bot token (secret) |
| `DATABASE_URL` | Existing Railway PostgreSQL connection reference |
| `DISCORD_GUILD_ID` | Discord server ID for guild-specific command registration; optional |
| `SCRIM_PUBLIC_URL` | Optional public HTTPS origin for live calendar feeds, without a trailing path |
| `PORT` | HTTP listening port matching Railway's public domain target port; required with the calendar origin |

The Railway start command remains `python bot.py`. Run one replica. A public domain is only needed for live calendar subscriptions; Discord commands and downloadable calendars work without it. The bot starts its calendar HTTP server when both calendar environment variables are present.

## Setup for a new Discord server (optional)

1. Create an app in https://discord.com/developers/applications, enable Guild Install, and configure `bot` and `applications.commands` OAuth scopes. Install it in your server with View Channels, Send Messages, Embed Links, Read Message History, Attach Files, and Manage Messages (for pinning) permissions in its channels.
2. Create log, leaderboard and redemption approval channels. For example: `#points-log`, `#faction-rewards-tracker`, `#points-redemptions`.
3. Run `/points setup` and select all three channels. The bot publishes the pinned leaderboard embed, then updates it after point changes.
4. `#points-log` entries record each member, reason, actor, change, resulting balance and timestamp. PostgreSQL remains the source of truth even if a Discord message fails.

## Test locally

```bash
python -m pip install -r requirements.txt
python -m py_compile bot.py points_core.py scrim_schedule.py scrim_rsvp.py
python -m unittest -v test_scrim_rsvp test_scrim_labels test_scrim_compact test_scrim_database test_points_changes
```

Compilation checks syntax only. Use a separate test Discord guild and PostgreSQL database for the integration smoke tests in [SCRIM_SETUP.md](SCRIM_SETUP.md). Live deployment and command registration must still be verified.

## Security and data retention

- Keep bot tokens and database credentials out of GitHub. Never paste them in chat.
- Existing balances, transaction history, member-removal records and approved redemption records are retained in PostgreSQL; new pricing only applies to **new** requests.
- Cash rewards still require a human admin to approve **and separately pay**; skins require manual in-game delivery. No payment provider integration is included.
- Removed members cannot request rewards until restored.
- Protect the `Manage Server` permission because it currently authorizes awarding, deducting, approving, and player removal actions.
- Keep a database backup for accounting and dispute resolution.
- Calendar subscription URLs contain a random bearer token. Anyone with the URL can read upcoming opponent names and times; share only with the team. The feed excludes opponent images and member lists.
- Scheduling records, RSVP data and images remain in PostgreSQL for operational purposes and award deduplication even though there is no match history interface.
