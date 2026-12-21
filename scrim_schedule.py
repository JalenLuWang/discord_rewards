"""Guild-scoped scrim scheduling, independent of the rewards ledger."""
import asyncio
import io
import logging
import os
import re
import secrets
from aiohttp import web
from datetime import datetime, timedelta, timezone, date
from zoneinfo import ZoneInfo
from urllib.parse import urlencode
import discord
from discord import app_commands
from discord.ext import tasks
from scrim_rsvp import attendance_row, reminder_view, register_rsvp_handler

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
NONE = discord.AllowedMentions.none()
SCHEMA = """
CREATE TABLE IF NOT EXISTS scrim_settings (
 guild_id BIGINT PRIMARY KEY, channel_id BIGINT NOT NULL, dashboard_id BIGINT,
 reminder_role BIGINT, calendar_url TEXT, feed_token TEXT
);
ALTER TABLE scrim_settings ADD COLUMN IF NOT EXISTS feed_token TEXT;
ALTER TABLE scrim_settings ADD COLUMN IF NOT EXISTS reminder_channel_id BIGINT;
ALTER TABLE scrim_settings ADD COLUMN IF NOT EXISTS selected_event BIGINT;
CREATE TABLE IF NOT EXISTS scrim_events (
 id BIGSERIAL PRIMARY KEY, guild_id BIGINT NOT NULL, opponent TEXT NOT NULL,
 starts_at TIMESTAMPTZ NOT NULL, duration INTEGER NOT NULL,
 format TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'confirmed',
 faction_url TEXT, message_id BIGINT, message_channel BIGINT,
 roster TEXT, reminders INTEGER[] NOT NULL DEFAULT '{}',
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE scrim_events ADD COLUMN IF NOT EXISTS notes TEXT;
CREATE TABLE IF NOT EXISTS scrim_dashboard_pages (
 guild_id BIGINT NOT NULL, page INTEGER NOT NULL, channel_id BIGINT NOT NULL,
 message_id BIGINT NOT NULL, PRIMARY KEY(guild_id,page)
);
CREATE TABLE IF NOT EXISTS scrim_reminder_posts (
 event_id BIGINT NOT NULL REFERENCES scrim_events(id) ON DELETE CASCADE,
 kind TEXT NOT NULL, scheduled_start TIMESTAMPTZ NOT NULL,
 batch INTEGER NOT NULL, channel_id BIGINT NOT NULL, message_id BIGINT,
 removed BOOLEAN NOT NULL DEFAULT FALSE,
 PRIMARY KEY(event_id,kind,scheduled_start,batch)
);
CREATE TABLE IF NOT EXISTS scrim_rest_days (
 guild_id BIGINT NOT NULL, day DATE NOT NULL, PRIMARY KEY(guild_id,day)
);
CREATE TABLE IF NOT EXISTS scrim_images (
 event_id BIGINT REFERENCES scrim_events(id) ON DELETE CASCADE,
 id BIGSERIAL PRIMARY KEY, data BYTEA NOT NULL, extension TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scrim_rsvp (
 event_id BIGINT REFERENCES scrim_events(id) ON DELETE CASCADE,
 user_id BIGINT NOT NULL, answer TEXT NOT NULL, PRIMARY KEY(event_id,user_id)
);
"""

def parse_time(day, time):
    naive = datetime.strptime(day + " " + time, "%Y-%m-%d %H:%M")
    dt = naive.replace(tzinfo=ET)
    if dt.astimezone(timezone.utc).astimezone(ET).replace(tzinfo=None) != naive:
        raise ValueError("That Eastern time does not exist due to daylight saving.")
    if dt.replace(fold=1).utcoffset() != dt.utcoffset():
        raise ValueError("Ambiguous daylight saving time; choose another time.")
    return dt

def week_bounds(now):
    today = now.astimezone(ET).date()
    monday = today - timedelta(days=today.weekday())
    start = datetime.combine(monday, datetime.min.time(), ET)
    return start, start + timedelta(days=7)

def stamp(dt, style="f"):
    return f"<t:{int(dt.timestamp())}:{style}>"

def event_title(row):
    """Plain event name shared by the dashboard, reminders, and calendars."""
    name = row["opponent"].strip()
    if row["format"] == "MRC":
        return "MRC"
    if row["format"] == "Coaching":
        if not name or name.casefold() in {"tbd", "coaching"}:
            return "Coaching"
        if name.casefold().endswith(" coaching"):
            name = name[:-len(" coaching")].strip()
        if name.casefold().startswith("coaching "):
            return name
        return "Coaching with " + name
    return "KillSwitch vs. " + name

def event_kind(row):
    return {"MRC": "MRC", "Coaching": "Coaching"}.get(row["format"], "Scrim")

def reminder_text(row, kind):
    details = (f"**{clean(event_title(row))}**\n"
               f"**Start:** {stamp(row['starts_at'])} ({stamp(row['starts_at'],'R')})\n"
               f"**Format:** {row['format']} • {row['duration']} minutes")
    if kind == "morning":
        return f"@everyone 📅 **{event_kind(row)} today!**\n" + details + "\nPlease confirm your availability below."
    return f"⏰ **{event_kind(row)} starting shortly!**\n" + details + "\nPlease update your availability if anything has changed."

def reminder_due(start, now):
    """Allow catch-up without sending the morning ping during the final hour."""
    minutes = (start-now).total_seconds()/60
    if minutes <= 0:
        return ()
    local = now.astimezone(ET)
    if minutes <= 60:
        return ("final",)
    if start.astimezone(ET).date() == local.date() and local.hour >= 11:
        return ("morning",)
    return ()

def vote_counts(responses):
    return {answer: sum(r["answer"] == answer for r in responses) for answer in ("yes","maybe","no")}

def reminder_attendance(responses):
    """Show all three RSVP groups without adding mentions to the ping text."""
    embed = discord.Embed(color=0x5865f2)
    for answer, label in (("yes", "✅ Going"), ("maybe", "❔ Tentative"), ("no", "❌ Not free")):
        ids = sorted({r["user_id"] for r in responses if r["answer"] == answer})
        # Discord limits each embed field to 1,024 characters. Keep groups
        # readable and report any overflow rather than cutting a mention in half.
        names = []
        for uid in ids:
            candidate = ", ".join(names + [f"<@{uid}>"])
            if len(candidate) > 980:
                break
            names.append(f"<@{uid}>")
        remaining = len(ids) - len(names)
        value = ", ".join(names) or "None"
        if remaining:
            value += f" (+{remaining} more)"
        embed.add_field(name=f"{label} ({len(ids)})", value=value, inline=False)
    return embed

def google_link(row):
    fmt = lambda dt: dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return "https://calendar.google.com/calendar/render?" + urlencode({
        "action":"TEMPLATE", "text":event_title(row),
        "dates":fmt(row["starts_at"]) + "/" + fmt(row["starts_at"] + timedelta(minutes=row["duration"])),
        "details":row["format"], "ctz":"America/New_York"})

def ics(rows):
    def esc(s):
        return s.replace("\\","\\\\").replace("\n","\\n").replace("\r","").replace(";","\\;").replace(",","\\,")
    def fmt(dt):
        return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR","VERSION:2.0","PRODID:-//MRC//Scrims//EN","CALSCALE:GREGORIAN"]
    for r in rows:
        lines += ["BEGIN:VEVENT",f"UID:scrim-{r['guild_id']}-{r['id']}@discord-rewards",
                  "DTSTAMP:"+fmt(r["updated_at"]), "DTSTART:"+fmt(r["starts_at"]),
                  "DTEND:"+fmt(r["starts_at"]+timedelta(minutes=r["duration"])),
                  "SUMMARY:"+esc(event_title(r)), "DESCRIPTION:"+esc(r["format"]),
                  "END:VEVENT"]
    lines += ["END:VCALENDAR"]
    folded = []
    for line in lines:
        part = ""
        for char in line:
            if len((part+char).encode("utf-8")) > 75:
                folded.append(part)
                part = " "
            part += char
        folded.append(part)
    return ("\r\n".join(folded)+"\r\n").encode()

def clean(s):
    return discord.utils.escape_markdown(s)

def component_count(item):
    return 1 + sum(component_count(c) for c in getattr(item,"children",[]))

def text_length(item):
    return (len(item.content) if isinstance(item,discord.ui.TextDisplay) else 0) + sum(text_length(c) for c in getattr(item,"children",[]))

def dashboard_pages(start,end,now,rows,rest,counts,links,available=None):
    """Keep all schedule content inside native cards; never split ordinary days."""
    available=available or {}
    groups=[]
    for i in range(7):
        day=(start+timedelta(days=i)).date()
        heading=day.strftime("%A • %b %d")
        matches=sorted((r for r in rows if r["starts_at"].astimezone(ET).date()==day),
                       key=lambda r:(r["starts_at"],r["id"]))
        if not matches:
            status="🌙 Rest day" if day in rest else ("— No scrim" if day<now.astimezone(ET).date() else "🟡 Scrim Scheduling in Progress")
            groups.append([discord.ui.TextDisplay(f"**{heading}**\n{status}")])
            continue
        block=[]
        continued=False
        for r in matches:
            meta=[stamp(r["starts_at"],"t")]
            if r["format"] not in ("MRC","Coaching"):
                meta.append(r["format"])
            meta.append(f"{r['duration']} min")
            closed=r["starts_at"]<=now
            if closed: meta.append("RSVP closed")
            users=available.get(r["id"],[])
            shown=" ".join(f"<@{uid}>" for uid in users[:25]) or "No available players yet"
            if len(users)>25: shown+=f" (+{len(users)-25} more)"
            number=counts.get(r["id"],{}).get("yes",len(users))
            content=f"🟢 **{clean(event_title(r))}**\n-# "+" • ".join(meta)
            content+=f"\n**Available ({number})**\n{shown}"
            if r.get("notes"):
                content+="\n**Notes:** "+clean(r["notes"])[:500]
            # Keep an event and its buttons together. Long notes or unusually
            # large rosters can split a day without exceeding message limits.
            if block and (len(block)>=8 or sum(text_length(c) for c in block)+len(content)>3300):
                groups.append(block)
                block=[]
                continued=True
            prefix=f"**{heading}{' (continued)' if continued else ''}**\n" if not block else ""
            block.extend([discord.ui.TextDisplay(prefix+content),
                          attendance_row(r,counts.get(r["id"],{}),details=True,closed=closed)])
        groups.append(block)

    def add_group(cards,group):
        cards=[list(c) for c in cards]
        if cards and len(cards[-1])+1+len(group)<=10:
            cards[-1].extend([discord.ui.Separator(),*group])
        else:
            cards.append(list(group))
        return cards

    def fits(cards):
        return (sum(1+sum(component_count(x) for x in c) for c in cards)<=40
                and sum(sum(text_length(x) for x in c) for c in cards)<=3900)

    def header(first):
        if first:
            return discord.ui.TextDisplay(
                f"## 📅 KILLSWITCH WEEKLY SCHEDULE\n**{start:%B %d} – {(end-timedelta(days=1)):%B %d, %Y}**\n"
                "-# All times display in your local time zone.")
        return discord.ui.TextDisplay("## KILLSWITCH WEEKLY SCHEDULE\n-# Continued")

    def footer(cards,first):
        return add_group(cards,[discord.ui.ActionRow(*links)]) if first and links else cards

    def finish(cards):
        return ([discord.ui.Container(*c,accent_color=0x5865f2) for c in cards],[])

    pages=[]
    cards=[[header(True)]]
    for group in groups:
        candidate=add_group(cards,group)
        if not fits(footer(candidate,not pages)):
            pages.append(finish(footer(cards,not pages)))
            cards=add_group([[header(False)]],group)
        else:
            cards=candidate
    pages.append(finish(footer(cards,not pages)))
    return pages

def register(bot, require_admin, get_channel, run_event):
    group = app_commands.Group(name="scrim", description="Team schedule and attendance")
    app_commands.guild_only()(group)
    locks = {}
    def lock(gid):
        return locks.setdefault(gid, asyncio.Lock())

    async def settings(gid):
        return await bot.pool.fetchrow("SELECT * FROM scrim_settings WHERE guild_id=$1", gid)

    async def event(gid, eid):
        return await bot.pool.fetchrow("SELECT * FROM scrim_events WHERE guild_id=$1 AND id=$2", gid,eid)

    async def image_data(attachment):
        if attachment is None:
            return None
        if attachment.size > 4*1024*1024:
            raise ValueError("Images must be at most 4 MB.")
        data = await attachment.read()
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            ext = "png"
        elif data.startswith(b"\xff\xd8\xff"):
            ext = "jpg"
        elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            ext = "webp"
        else:
            raise ValueError("Upload a PNG, JPG or WebP image.")
        return data, ext

    def button(label,url):
        return discord.ui.Button(label=label,url=url)

    async def match_content(row,now):
        eid = row["id"]
        lines = [f"## {clean(event_title(row))}",
                 f"**{stamp(row['starts_at'])}** • {row['format']}",
                 f"{stamp(row['starts_at'],'R')} • {row['duration']} min"]
        responses = await bot.pool.fetch("SELECT user_id,answer FROM scrim_rsvp WHERE event_id=$1 ORDER BY user_id",eid)
        for name,answer in [("Available","yes"),("Tentative","maybe"),("Unavailable","no")]:
            users = [f"<@{r['user_id']}>" for r in responses if r["answer"]==answer]
            shown = " ".join(users[:25]) or "—"
            if len(users)>25: shown += f" (+{len(users)-25} more)"
            lines.append(f"**{name} ({len(users)})**\n{shown}")
        if row["notes"]:
            lines.append("**Match notes**\n"+clean(row["notes"])[:500])
        lines.append(f"-# Confirmed • Scrim #{eid}")
        children = [discord.ui.TextDisplay("\n".join(lines))]
        images = await bot.pool.fetch("SELECT id,data,extension FROM scrim_images WHERE event_id=$1 ORDER BY id",eid)
        files, media = [], []
        for im in images:
            name = f"opponent-{im['id']}.{im['extension']}"
            files.append((name, bytes(im["data"])))
            media.append(discord.MediaGalleryItem(media="attachment://"+name))
        if media:
            children.append(discord.ui.MediaGallery(*media))
        links = [button("Match calendar",google_link(row))]
        if row["faction_url"]:
            links.append(button("View faction",row["faction_url"]))
        children.append(discord.ui.ActionRow(*links))
        if row["starts_at"] > now:
            children.append(attendance_row(row,vote_counts(responses)))
        return discord.ui.Container(*children,accent_color=0x23a559),files

    async def refresh(guild):
        cfg = await settings(guild.id)
        if not cfg:
            return
        channel = await get_channel(guild,cfg["channel_id"])
        if not channel:
            raise ValueError("Schedule channel is unavailable.")
        now = datetime.now(timezone.utc)
        start,end = week_bounds(now)
        rows = await bot.pool.fetch("""SELECT * FROM scrim_events WHERE guild_id=$1 AND status='confirmed'
            AND starts_at >= $2 AND starts_at < $3 ORDER BY starts_at,id""",guild.id,start,end)
        rest = {r["day"] for r in await bot.pool.fetch("SELECT day FROM scrim_rest_days WHERE guild_id=$1",guild.id)}
        links = []
        base = os.getenv("SCRIM_PUBLIC_URL", "").rstrip("/")
        feed = f"{base}/calendar/{cfg['feed_token']}.ics" if base and cfg["feed_token"] else None
        if feed:
            links.extend([button("Calendar subscription (.ics)",feed),button("Google Calendar","https://calendar.google.com/calendar/u/0/r/settings/addbyurl?" + urlencode({"cid":feed}))])
        if cfg["calendar_url"]:
            links.append(button("Shared calendar",cfg["calendar_url"]))
        counts={}
        available={}
        for r in rows:
            responses=await bot.pool.fetch("SELECT user_id,answer FROM scrim_rsvp WHERE event_id=$1 ORDER BY user_id",r["id"])
            counts[r["id"]]=vote_counts(responses)
            available[r["id"]]=[v["user_id"] for v in responses if v["answer"]=="yes"]
        pages=dashboard_pages(start,end,now,rows,rest,counts,links,available)
        old_pages = {r["page"]:r for r in await bot.pool.fetch("SELECT * FROM scrim_dashboard_pages WHERE guild_id=$1",guild.id)}
        async def delete_tracked(channel_id,message_id):
            old = await get_channel(guild,channel_id)
            if old:
                try:
                    await old.get_partial_message(message_id).delete()
                except discord.NotFound:
                    pass
            elif guild.get_channel(channel_id) is not None:
                raise ValueError("Could not access previous dashboard channel.")
        # Reuse messages by page index, not by event. This keeps their order
        # stable even when opponents are moved or inserted earlier in the week.
        for index,(items,attachments) in enumerate(pages):
            view = discord.ui.LayoutView(timeout=None)
            for item in items:
                view.add_item(item)
            files = [discord.File(io.BytesIO(data),filename=name) for name,data in attachments]
            previous = old_pages.get(index) if index else None
            mid = cfg["dashboard_id"] if index==0 else (previous["message_id"] if previous and previous["channel_id"]==channel.id else None)
            msg = None
            if mid:
                try:
                    msg = await channel.fetch_message(mid)
                except discord.NotFound:
                    pass
            if msg:
                await msg.edit(content=None,embeds=[],attachments=files,view=view,allowed_mentions=NONE)
            else:
                msg = await channel.send(view=view,files=files,allowed_mentions=NONE)
            if index==0:
                await bot.pool.execute("UPDATE scrim_settings SET dashboard_id=$2 WHERE guild_id=$1",guild.id,msg.id)
                if not msg.pinned:
                    try:
                        await msg.pin(reason="Official KillSwitch scrim schedule")
                    except discord.HTTPException:
                        log.warning("Unable to pin scrim dashboard")
            else:
                if previous and previous["channel_id"]!=channel.id:
                    await delete_tracked(previous["channel_id"],previous["message_id"])
                await bot.pool.execute("""INSERT INTO scrim_dashboard_pages VALUES($1,$2,$3,$4)
                    ON CONFLICT(guild_id,page) DO UPDATE SET channel_id=$3,message_id=$4""",guild.id,index,channel.id,msg.id)
        for index,previous in old_pages.items():
            if index>=len(pages):
                await delete_tracked(previous["channel_id"],previous["message_id"])
                await bot.pool.execute("DELETE FROM scrim_dashboard_pages WHERE guild_id=$1 AND page=$2",guild.id,index)
        # Retire standalone cards from the old implementation only after publishing.
        tracked = await bot.pool.fetch("SELECT * FROM scrim_events WHERE guild_id=$1 AND message_id IS NOT NULL",guild.id)
        for r in tracked:
            await delete_tracked(r["message_channel"],r["message_id"])
            await bot.pool.execute("UPDATE scrim_events SET message_id=NULL,message_channel=NULL WHERE id=$1",r["id"])

    async def full_details(interaction,eid):
        await interaction.response.defer(ephemeral=True,thinking=True)
        try:
            row = await event(interaction.guild_id,eid)
            if not row or row["status"]!="confirmed":
                await interaction.followup.send("This event is no longer available.",ephemeral=True)
                return
            card,attachments = await match_content(row,datetime.now(timezone.utc))
            view = discord.ui.LayoutView(timeout=900)
            view.add_item(card)
            await interaction.followup.send(view=view,files=[discord.File(io.BytesIO(data),filename=name) for name,data in attachments],ephemeral=True,allowed_mentions=NONE)
        except Exception:
            log.exception("Full event details failed")
            await interaction.followup.send("Could not load event details. Try again.",ephemeral=True)

    async def refresh_private_details(interaction,row):
        card,attachments=await match_content(row,datetime.now(timezone.utc))
        view=discord.ui.LayoutView(timeout=900)
        view.add_item(card)
        await interaction.edit_original_response(view=view,
            attachments=[discord.File(io.BytesIO(data),filename=name) for name,data in attachments],
            allowed_mentions=NONE)

    @group.command(name="details",description="Privately view full event details and scouting screenshots")
    async def details(i:discord.Interaction,event_id:int):
        await full_details(i,event_id)

    async def begin(interaction):
        if not await require_admin(interaction):
            return False
        await interaction.response.defer(ephemeral=True)
        if not await settings(interaction.guild_id):
            await interaction.followup.send("Run /scrim setup first.",ephemeral=True)
            return False
        return True

    async def finish(interaction, message, alert=False):
        try:
            await refresh(interaction.guild)
            await cleanup_reminders(interaction.guild,datetime.now(timezone.utc))
            await sync_reminders(interaction.guild)
            if alert:
                # Reuse the existing points log; never post administrative updates
                # in the schedule channel or mention the team for these updates.
                cfg = await settings(interaction.guild_id)
                log_id = await bot.pool.fetchval("SELECT log_channel_id FROM guild_settings WHERE guild_id=$1",interaction.guild_id)
                ch = await get_channel(interaction.guild,log_id)
                if ch and cfg and ch.id != cfg["channel_id"]:
                    try:
                        await ch.send(message,allowed_mentions=NONE)
                    except discord.HTTPException:
                        log.exception("Could not post scrim change to configured log channel")
                        message += " (Saved; could not post to the log channel.)"
                else:
                    log.warning("Missing or invalid scrim log channel for guild %s",interaction.guild_id)
                    message += " (Saved; configure a separate log channel with /points setup.)"
            await interaction.followup.send(message,ephemeral=True)
        except (discord.HTTPException,ValueError):
            log.exception("Schedule saved but Discord refresh failed")
            await interaction.followup.send(message+" Saved, but channel refresh failed. Check permissions and run /scrim refresh.",ephemeral=True)

    @group.command(name="setup",description="Configure the schedule channel and optional calendar subscription")
    async def setup(i:discord.Interaction,channel:discord.TextChannel,calendar_url: str=None,reminder_channel:discord.TextChannel=None):
        if not await require_admin(i): return
        if reminder_channel and reminder_channel.id == channel.id:
            await i.response.send_message("Choose a separate reminder channel.",ephemeral=True); return
        if calendar_url and not calendar_url.startswith("https://"):
            await i.response.send_message("Use an HTTPS calendar subscription link.",ephemeral=True); return
        await i.response.defer(ephemeral=True)
        async with lock(i.guild_id):
            previous = await settings(i.guild_id)
            await bot.pool.execute("""INSERT INTO scrim_settings(guild_id,channel_id,dashboard_id,reminder_role,calendar_url,feed_token,reminder_channel_id) VALUES($1,$2,NULL,$3,$4,$5,$6)
                ON CONFLICT(guild_id) DO UPDATE SET channel_id=$2,reminder_role=$3,calendar_url=COALESCE($4,scrim_settings.calendar_url),reminder_channel_id=COALESCE($6,scrim_settings.reminder_channel_id),
                dashboard_id=CASE WHEN scrim_settings.channel_id=$2 THEN scrim_settings.dashboard_id ELSE NULL END""",i.guild_id,channel.id,None,calendar_url,secrets.token_urlsafe(32),reminder_channel.id if reminder_channel else None)
            if previous and previous["channel_id"] != channel.id and previous["dashboard_id"]:
                old = await get_channel(i.guild,previous["channel_id"])
                if old:
                    try: await old.get_partial_message(previous["dashboard_id"]).delete()
                    except discord.NotFound: pass
            await finish(i,"Schedule channel configured.")

    @group.command(name="reminder-channel",description="Set the reminder channel for regular scrims")
    async def reminder_channel_cmd(i:discord.Interaction,channel:discord.TextChannel):
        if not await begin(i): return
        async with lock(i.guild_id):
            cfg = await settings(i.guild_id)
            if channel.id == cfg["channel_id"]:
                await i.followup.send("Choose a separate reminder channel.",ephemeral=True); return
            await bot.pool.execute("UPDATE scrim_settings SET reminder_channel_id=$2 WHERE guild_id=$1",i.guild_id,channel.id)
            await finish(i,"Reminder channel configured.")

    @group.command(name="add",description="Schedule a scrim with an optional opponent screenshot")
    @app_commands.describe(day="YYYY-MM-DD",time="24-hour Eastern time, e.g. 20:00",notes="Optional match details or instructions")
    @app_commands.choices(format=[app_commands.Choice(name=x,value=x) for x in ("BO3","BO5","MRC","Coaching")])
    async def add(i:discord.Interaction,opponent:app_commands.Range[str,1,100],day:str,time:str,format:app_commands.Choice[str],duration:app_commands.Range[int,15,360]=120,image:discord.Attachment=None,faction_url:str=None,notes:app_commands.Range[str,1,500]=None):
        if not await begin(i): return
        try:
            dt = parse_time(day,time)
            if dt <= datetime.now(timezone.utc): raise ValueError("Choose a future time.")
            if faction_url and not faction_url.startswith("https://"): raise ValueError("Use an HTTPS faction link.")
            data = await image_data(image)
        except ValueError as exc:
            await i.followup.send(str(exc),ephemeral=True); return
        async with lock(i.guild_id):
            async with bot.pool.acquire() as db:
                async with db.transaction():
                    if await db.fetchval("SELECT 1 FROM scrim_rest_days WHERE guild_id=$1 AND day=$2",i.guild_id,dt.date()):
                        await i.followup.send("Remove the rest day first.",ephemeral=True); return
                    eid = await db.fetchval("INSERT INTO scrim_events(guild_id,opponent,starts_at,duration,format,faction_url,notes) VALUES($1,$2,$3,$4,$5,$6,$7) RETURNING id",i.guild_id,opponent,dt,duration,format.value,faction_url,notes)
                    if data: await db.execute("INSERT INTO scrim_images(event_id,data,extension) VALUES($1,$2,$3)",eid,*data)
            await finish(i,f"{event_kind({'format': format.value})} #{eid} confirmed: {clean(event_title({'format': format.value, 'opponent': opponent}))} — {stamp(dt)}.",True)

    @group.command(name="edit",description="Edit scrim details without resetting attendance votes")
    @app_commands.describe(image="Replace existing scouting screenshots with this image",notes="Optional match details or instructions")
    @app_commands.choices(format=[app_commands.Choice(name=x,value=x) for x in ("BO3","BO5","MRC","Coaching")])
    async def edit(i:discord.Interaction,event_id:int,opponent:app_commands.Range[str,1,100]=None,day:str=None,time:str=None,format:app_commands.Choice[str]=None,duration:app_commands.Range[int,15,360]=None,faction_url:app_commands.Range[str,1,500]=None,notes:app_commands.Range[str,1,500]=None,image:discord.Attachment=None,clear_faction_url:bool=False,clear_notes:bool=False):
        if not await begin(i): return
        async with lock(i.guild_id):
            r = await event(i.guild_id,event_id)
            if not r or r["status"]!="confirmed":
                await i.followup.send("Confirmed scrim not found.",ephemeral=True); return
            old = r["starts_at"].astimezone(ET)
            try:
                dt = parse_time(day or old.strftime("%Y-%m-%d"),time or old.strftime("%H:%M"))
                if (day or time) and dt <= datetime.now(timezone.utc): raise ValueError("Choose a future time.")
                if faction_url and not faction_url.startswith("https://"): raise ValueError("Use an HTTPS faction link.")
                if faction_url and clear_faction_url or notes and clear_notes: raise ValueError("Choose either a new value or clear, not both.")
                data = await image_data(image)
                if await bot.pool.fetchval("SELECT 1 FROM scrim_rest_days WHERE guild_id=$1 AND day=$2",i.guild_id,dt.date()):
                    raise ValueError("Remove the rest day first.")
            except ValueError as exc:
                await i.followup.send(str(exc),ephemeral=True); return
            # Keep the event ID and all RSVP rows even when the time changes.
            async with bot.pool.acquire() as db:
                async with db.transaction():
                    await db.execute("""UPDATE scrim_events SET opponent=$3,starts_at=$4,format=$5,duration=$6,
                        faction_url=$7,notes=$8,reminders=CASE WHEN starts_at=$4 THEN reminders ELSE '{}' END,updated_at=now()
                        WHERE guild_id=$1 AND id=$2""",i.guild_id,event_id,opponent or r["opponent"],dt,format.value if format else r["format"],duration or r["duration"],
                        None if clear_faction_url else faction_url or r["faction_url"],None if clear_notes else notes or r["notes"])
                    if data:
                        await db.execute("DELETE FROM scrim_images WHERE event_id=$1",event_id)
                        await db.execute("INSERT INTO scrim_images(event_id,data,extension) VALUES($1,$2,$3)",event_id,*data)
            await finish(i,f"Scrim #{event_id} updated — {stamp(dt)}. Existing attendance votes preserved.",True)

    @group.command(name="cancel",description="Cancel a scrim and remove its opponent card")
    async def cancel(i:discord.Interaction,event_id:int):
        if not await begin(i): return
        async with lock(i.guild_id):
            result=await bot.pool.execute("UPDATE scrim_events SET status='cancelled',updated_at=now() WHERE guild_id=$1 AND id=$2 AND status='confirmed'",i.guild_id,event_id)
            if result=="UPDATE 0":
                await i.followup.send("Confirmed scrim not found.",ephemeral=True); return
            await finish(i,f"Scrim #{event_id} cancelled.",True)

    @group.command(name="image",description="Add an opponent scouting image (up to three per scrim)")
    async def image(i:discord.Interaction,event_id:int,attachment:discord.Attachment,replace:bool=False):
        if not await begin(i): return
        try: data=await image_data(attachment)
        except ValueError as exc:
            await i.followup.send(str(exc),ephemeral=True); return
        async with lock(i.guild_id):
            r=await event(i.guild_id,event_id)
            if not r or r["status"]!="confirmed":
                await i.followup.send("Confirmed scrim not found.",ephemeral=True); return
            async with bot.pool.acquire() as db:
                async with db.transaction():
                    if replace: await db.execute("DELETE FROM scrim_images WHERE event_id=$1",event_id)
                    if await db.fetchval("SELECT count(*) FROM scrim_images WHERE event_id=$1",event_id)>=3:
                        await i.followup.send("Maximum three images; use replace to reset them.",ephemeral=True); return
                    await db.execute("INSERT INTO scrim_images(event_id,data,extension) VALUES($1,$2,$3)",event_id,*data)
            await finish(i,"Opponent image saved.")

    @group.command(name="rest",description="Mark or unmark a day as a rest day")
    async def rest(i:discord.Interaction,day:str,enabled:bool=True):
        if not await begin(i): return
        try: d=date.fromisoformat(day)
        except ValueError:
            await i.followup.send("Use YYYY-MM-DD.",ephemeral=True); return
        async with lock(i.guild_id):
            if enabled:
                if await bot.pool.fetchval("SELECT 1 FROM scrim_events WHERE guild_id=$1 AND status='confirmed' AND (starts_at AT TIME ZONE 'America/New_York')::date=$2",i.guild_id,d):
                    await i.followup.send("Cancel or move existing scrims first.",ephemeral=True); return
                await bot.pool.execute("INSERT INTO scrim_rest_days VALUES($1,$2) ON CONFLICT DO NOTHING",i.guild_id,d)
            else: await bot.pool.execute("DELETE FROM scrim_rest_days WHERE guild_id=$1 AND day=$2",i.guild_id,d)
            await finish(i,"Rest day updated.")

    @group.command(name="roster",description="Set starting six and substitutes")
    async def roster(i:discord.Interaction,event_id:int,starting_six:app_commands.Range[str,1,500],substitutes:app_commands.Range[str,0,400]=""):
        if not await begin(i): return
        async with lock(i.guild_id):
            result=await bot.pool.execute("UPDATE scrim_events SET roster=$3 WHERE guild_id=$1 AND id=$2 AND status='confirmed'",i.guild_id,event_id,f"Starting: {starting_six}\nSubs: {substitutes or 'None'}")
            await finish(i,"Roster updated." if result!="UPDATE 0" else "Scrim not found.")

    @group.command(name="refresh",description="Refresh the weekly schedule")
    async def refresh_cmd(i:discord.Interaction):
        if not await begin(i): return
        async with lock(i.guild_id): await finish(i,"Schedule refreshed.")

    @group.command(name="calendar",description="Download upcoming scrims as an iCalendar file")
    async def calendar(i:discord.Interaction):
        await i.response.defer(ephemeral=True)
        rows=await bot.pool.fetch("SELECT * FROM scrim_events WHERE guild_id=$1 AND status='confirmed' AND starts_at>=now() ORDER BY starts_at",i.guild_id)
        await i.followup.send("Import this snapshot into your calendar. It will not auto-update.",file=discord.File(io.BytesIO(ics(rows)),filename="scrims.ics"),ephemeral=True)

    @group.command(name="award",description="Award existing scrim participation and MVP points using the schedule ID")
    async def award(i:discord.Interaction,event_id:int,members:app_commands.Range[str,1,1800],first:app_commands.Range[str,1,1800]):
        if not await require_admin(i): return
        r=await event(i.guild_id,event_id)
        if not r or r["status"]!="confirmed" or r["starts_at"]+timedelta(minutes=r["duration"])>datetime.now(timezone.utc):
            await i.response.send_message("Only elapsed confirmed scrims can be awarded.",ephemeral=True); return
        await run_event(i,f"schedule-{event_id}",members,first,"",f"vs. {r['opponent']}","scrim")

    async def cleanup_reminders(guild,now):
        # Persist message IDs so cleanup also works after a bot restart.
        posts = await bot.pool.fetch("""SELECT p.* FROM scrim_reminder_posts p
            JOIN scrim_events e ON e.id=p.event_id
            WHERE e.guild_id=$1 AND NOT p.removed AND
            (e.status<>'confirmed' OR e.starts_at<=$2 OR e.starts_at<>p.scheduled_start)""",guild.id,now)
        for post in posts:
            if post["message_id"]:
                try:
                    channel = guild.get_channel(post["channel_id"])
                    if channel is None:
                        channel = await guild.fetch_channel(post["channel_id"])
                    await channel.get_partial_message(post["message_id"]).delete()
                except discord.NotFound:
                    pass
                except discord.HTTPException:
                    log.exception("Could not delete scrim reminder; will retry")
                    continue
            await bot.pool.execute("""UPDATE scrim_reminder_posts SET removed=TRUE
                WHERE event_id=$1 AND kind=$2 AND scheduled_start=$3 AND batch=$4""",
                post["event_id"],post["kind"],post["scheduled_start"],post["batch"])

    async def reminder_destination(guild,cfg,row):
        name = {"Coaching":"coaching","MRC":"mrc"}.get(row["format"],"scrim")
        # Existing reminder-channel configuration continues to apply to scrims.
        explicit = cfg["reminder_channel_id"] if name=="scrim" else None
        if explicit:
            channel = await get_channel(guild,explicit)
        else:
            matches = [ch for ch in guild.text_channels if ch.name.casefold()==name and ch.id!=cfg["channel_id"]]
            channel = matches[0] if len(matches)==1 else None
        if channel and channel.id!=cfg["channel_id"]:
            return channel
        # Never send @everyone in an unintended channel if the target is missing.
        return None

    async def sync_reminders(guild):
        cfg = await settings(guild.id)
        if not cfg:
            return
        posts = await bot.pool.fetch("""SELECT p.* FROM scrim_reminder_posts p
            JOIN scrim_events e ON e.id=p.event_id
            WHERE e.guild_id=$1 AND NOT p.removed AND p.message_id IS NOT NULL
            AND e.status='confirmed' AND e.starts_at>now() AND e.starts_at=p.scheduled_start
            ORDER BY p.scheduled_start,p.event_id,CASE p.kind WHEN 'morning' THEN 0 ELSE 1 END,p.batch""",guild.id)
        for post in posts:
            row = await event(guild.id,post["event_id"])
            if not row or row["starts_at"]<=datetime.now(timezone.utc):
                continue
            destination = await reminder_destination(guild,cfg,row)
            if not destination:
                continue
            responses = await bot.pool.fetch("SELECT user_id,answer FROM scrim_rsvp WHERE event_id=$1 ORDER BY user_id",row["id"])
            counts = vote_counts(responses)
            try:
                old_channel = guild.get_channel(post["channel_id"])
                if old_channel is None:
                    old_channel = await guild.fetch_channel(post["channel_id"])
                msg = await old_channel.fetch_message(post["message_id"])
            except discord.NotFound:
                # Do not recreate a reminder that was deliberately deleted.
                await bot.pool.execute("""UPDATE scrim_reminder_posts SET removed=TRUE
                    WHERE event_id=$1 AND kind=$2 AND scheduled_start=$3 AND batch=$4""",
                    post["event_id"],post["kind"],post["scheduled_start"],post["batch"])
                continue
            body = reminder_text(row,post["kind"])
            if post["kind"]=="final":
                # Preserve the original notified audience; edits must never ping again.
                mentions = " ".join(re.findall(r"<@!?\d+>",msg.content.split("\n",1)[0]))
                body = (mentions+"\n" if mentions else "")+body
            view = reminder_view(row,counts)
            attendance = reminder_attendance(responses)
            if destination.id!=post["channel_id"]:
                # Move old reminders without pinging anyone a second time.
                new = await destination.send(body,embed=attendance,view=view,allowed_mentions=NONE)
                try:
                    await msg.delete()
                except discord.NotFound:
                    pass
                except discord.HTTPException:
                    await new.delete()
                    raise
                await bot.pool.execute("""UPDATE scrim_reminder_posts SET channel_id=$5,message_id=$6
                    WHERE event_id=$1 AND kind=$2 AND scheduled_start=$3 AND batch=$4""",
                    post["event_id"],post["kind"],post["scheduled_start"],post["batch"],destination.id,new.id)
            else:
                labels = [getattr(child,"label",None) for action in msg.components for child in action.children]
                if (msg.content!=body or labels!=[child.label for child in view.children]
                        or msg.embeds != [attendance]):
                    await msg.edit(content=body,embed=attendance,view=view,allowed_mentions=NONE)

    async def send_reminder(guild,channel,row,kind):
        start = row["starts_at"]
        eid = row["id"]
        # A completed marker prevents repeated pings, including after restarts.
        if await bot.pool.fetchval("""SELECT 1 FROM scrim_reminder_posts
            WHERE event_id=$1 AND kind=$2 AND scheduled_start=$3 AND batch=-1""",eid,kind,start):
            return
        responses = await bot.pool.fetch("SELECT user_id,answer FROM scrim_rsvp WHERE event_id=$1 ORDER BY user_id",eid)
        if kind=="morning":
            batches = [(reminder_text(row,kind),discord.AllowedMentions(everyone=True,users=False,roles=False))]
        else:
            # All players who submitted an RSVP, including tentative and unavailable.
            ids = [v["user_id"] for v in responses]
            batches = []
            for offset in range(0,len(ids),50):
                batch = ids[offset:offset+50]
                mentions = " ".join(f"<@{uid}>" for uid in batch)
                batches.append((mentions+"\n"+reminder_text(row,kind),
                    discord.AllowedMentions(users=[discord.Object(id=uid) for uid in batch],everyone=False,roles=False)))
        counts = vote_counts(responses)
        attendance = reminder_attendance(responses)
        for index,(content,allowed) in enumerate(batches):
            if datetime.now(timezone.utc)>=start:
                break
            if await bot.pool.fetchval("""SELECT 1 FROM scrim_reminder_posts
                WHERE event_id=$1 AND kind=$2 AND scheduled_start=$3 AND batch=$4""",eid,kind,start,index):
                continue
            msg = await channel.send(content,embed=attendance,view=reminder_view(row,counts),allowed_mentions=allowed)
            await bot.pool.execute("""INSERT INTO scrim_reminder_posts(event_id,kind,scheduled_start,batch,channel_id,message_id)
                VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING""",eid,kind,start,index,channel.id,msg.id)
        await bot.pool.execute("""INSERT INTO scrim_reminder_posts(event_id,kind,scheduled_start,batch,channel_id,removed)
            VALUES($1,$2,$3,-1,$4,TRUE) ON CONFLICT DO NOTHING""",eid,kind,start,channel.id)

    last_dashboard={}
    @tasks.loop(minutes=1)
    async def tick():
        for guild in bot.guilds:
            try:
                async with lock(guild.id):
                    cfg=await settings(guild.id)
                    if not cfg: continue
                    now=datetime.now(timezone.utc)
                    await cleanup_reminders(guild,now)
                    week_start,week_end=week_bounds(now)
                    closed=await bot.pool.fetchval("""SELECT count(*) FROM scrim_events WHERE guild_id=$1
                        AND status='confirmed' AND starts_at >= $2 AND starts_at < $3 AND starts_at <= $4""",guild.id,week_start,week_end,now)
                    key=(week_start.date(),closed)
                    if last_dashboard.get(guild.id)!=key:
                        try:
                            await refresh(guild)
                            last_dashboard[guild.id]=key
                        except Exception:
                            log.exception("Dashboard refresh failed; reminder maintenance will continue")
                    try:
                        await sync_reminders(guild)
                    except Exception:
                        log.exception("Reminder refresh failed; new reminder delivery will continue")
                    local=now.astimezone(ET)
                    tomorrow=datetime.combine(local.date()+timedelta(days=1),datetime.min.time(),ET)
                    horizon=max(tomorrow,now+timedelta(hours=1))
                    upcoming=await bot.pool.fetch("""SELECT * FROM scrim_events WHERE guild_id=$1 AND status='confirmed'
                        AND starts_at>$2 AND starts_at<=$3 ORDER BY starts_at,id""",guild.id,now,horizon)
                    # Events added out of order still deliver earliest-starting
                    # reminders first when several become due in the same tick.
                    for r in sorted(upcoming,key=lambda r:(r["starts_at"],r["id"])):
                        due=reminder_due(r["starts_at"],now)
                        if not due:
                            continue
                        try:
                            channel=await reminder_destination(guild,cfg,r)
                            if not channel:
                                continue
                            for kind in due:
                                await send_reminder(guild,channel,r,kind)
                        except Exception:
                            log.exception("Reminder delivery failed for event %s; continuing other events",r["id"])
            except Exception:
                log.exception("Scrim maintenance failed for guild %s",guild.id)

    @tick.before_loop
    async def before_tick():
        await bot.wait_until_ready()

    async def refresh_votes(guild):
        try:
            await refresh(guild)
        finally:
            await sync_reminders(guild)

    register_rsvp_handler(bot, lock, event, refresh_votes, full_details, refresh_private_details)
    bot.tree.add_command(group)
    runner = None
    async def feed(request):
        cfg = await bot.pool.fetchrow('SELECT guild_id FROM scrim_settings WHERE feed_token=$1',request.match_info['token'])
        if not cfg: raise web.HTTPNotFound()
        rows = await bot.pool.fetch("SELECT * FROM scrim_events WHERE guild_id=$1 AND status='confirmed' AND starts_at>=now() ORDER BY starts_at",cfg['guild_id'])
        return web.Response(body=ics(rows),content_type='text/calendar',headers={'Cache-Control':'no-store','Content-Disposition':'inline; filename=scrims.ics'})
    async def initialize():
        nonlocal runner
        await bot.pool.execute(SCHEMA)
        for cfg in await bot.pool.fetch('SELECT guild_id FROM scrim_settings WHERE feed_token IS NULL'):
            await bot.pool.execute('UPDATE scrim_settings SET feed_token=$2 WHERE guild_id=$1',cfg['guild_id'],secrets.token_urlsafe(32))
        if os.getenv('SCRIM_PUBLIC_URL') and os.getenv('PORT'):
            app = web.Application()
            app.router.add_get('/calendar/{token}.ics',feed)
            runner = web.AppRunner(app,access_log=None)
            await runner.setup()
            await web.TCPSite(runner,'0.0.0.0',int(os.environ['PORT'])).start()
        tick.start()
    async def stop():
        tick.cancel()
        if runner: await runner.cleanup()
    return initialize, stop
