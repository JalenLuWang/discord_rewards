"""Guild-scoped scrim scheduling, independent of the rewards ledger."""
import asyncio
import io
import logging
import os
import secrets
from aiohttp import web
from datetime import datetime, timedelta, timezone, date
from zoneinfo import ZoneInfo
from urllib.parse import urlencode
import discord
from discord import app_commands
from discord.ext import tasks

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
NONE = discord.AllowedMentions.none()
SCHEMA = """
CREATE TABLE IF NOT EXISTS scrim_settings (
 guild_id BIGINT PRIMARY KEY, channel_id BIGINT NOT NULL, dashboard_id BIGINT,
 reminder_role BIGINT, calendar_url TEXT, feed_token TEXT
);
ALTER TABLE scrim_settings ADD COLUMN IF NOT EXISTS feed_token TEXT;
ALTER TABLE scrim_settings ADD COLUMN IF NOT EXISTS selected_event BIGINT;
CREATE TABLE IF NOT EXISTS scrim_events (
 id BIGSERIAL PRIMARY KEY, guild_id BIGINT NOT NULL, opponent TEXT NOT NULL,
 starts_at TIMESTAMPTZ NOT NULL, duration INTEGER NOT NULL,
 format TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'confirmed',
 faction_url TEXT, message_id BIGINT, message_channel BIGINT,
 roster TEXT, reminders INTEGER[] NOT NULL DEFAULT '{}',
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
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

def google_link(row):
    fmt = lambda dt: dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return "https://calendar.google.com/calendar/render?" + urlencode({
        "action":"TEMPLATE", "text":"KillSwitch vs. " + row["opponent"],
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
                  "SUMMARY:"+esc("KillSwitch vs. "+r["opponent"]), "DESCRIPTION:"+esc(r["format"]),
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

    class MatchView(discord.ui.View):
        def __init__(self, row, view):
            self.view_target = view
            view.add_item(discord.ui.Button(label="Match calendar",url=google_link(row),row=2))
            if row["faction_url"]:
                view.add_item(discord.ui.Button(label="View faction",url=row["faction_url"],row=2))
            for label, answer, style in [
                ("Available","yes",discord.ButtonStyle.success),
                ("Tentative","maybe",discord.ButtonStyle.secondary),
                ("Unavailable","no",discord.ButtonStyle.danger)]:
                button = discord.ui.Button(label=label,style=style,custom_id=f"scrim:{row['id']}:{answer}",row=3)
                async def callback(interaction, answer=answer, eid=row["id"]):
                    await interaction.response.defer(ephemeral=True)
                    async with lock(interaction.guild_id):
                        current = await event(interaction.guild_id,eid)
                        if not current or current["status"] != "confirmed" or current["starts_at"] <= datetime.now(timezone.utc):
                            await interaction.followup.send("Attendance is closed.",ephemeral=True)
                            return
                        await bot.pool.execute("""INSERT INTO scrim_rsvp VALUES($1,$2,$3)
                            ON CONFLICT(event_id,user_id) DO UPDATE SET answer=$3""",eid,interaction.user.id,answer)
                        cfg = await settings(interaction.guild_id)
                        channel = await get_channel(interaction.guild,cfg["channel_id"]) if cfg else None
                        if channel:
                            await refresh(interaction.guild)
                    await interaction.followup.send("Attendance updated.",ephemeral=True)
                button.callback = callback
                view.add_item(button)

    async def match_content(row):
        eid = row["id"]
        embed = discord.Embed(title=f"KillSwitch vs. {clean(row['opponent'])}",color=0x23a559,
            description=f"**{stamp(row['starts_at'])}** • {row['format']}\n{stamp(row['starts_at'],'R')} • {row['duration']} min")
        embed.set_footer(text=f"Confirmed • Scrim #{eid}")
        responses = await bot.pool.fetch("SELECT user_id,answer FROM scrim_rsvp WHERE event_id=$1 ORDER BY user_id",eid)
        for name,answer in [("Available","yes"),("Tentative","maybe"),("Unavailable","no")]:
            users = [f"<@{r['user_id']}>" for r in responses if r["answer"]==answer]
            embed.add_field(name=f"{name} ({len(users)})",value=(" ".join(users) or "—")[:350],inline=False)
        if row["roster"]:
            embed.add_field(name="Starting six / substitutes",value=clean(row["roster"])[:900],inline=False)
        images = await bot.pool.fetch("SELECT id,data,extension FROM scrim_images WHERE event_id=$1 ORDER BY id",eid)
        files, embeds = [], [embed]
        for im in images:
            name = f"opponent-{im['id']}.{im['extension']}"
            files.append(discord.File(io.BytesIO(im["data"]),filename=name))
            target = embed if len(files)==1 else discord.Embed(color=0x23a559)
            target.set_image(url="attachment://"+name)
            if target is not embed:
                embeds.append(target)
        return embeds, files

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
        embed = discord.Embed(title="📅 KILLSWITCH WEEKLY SCHEDULE",description=f"**{start:%B %d} – {(end-timedelta(days=1)):%B %d, %Y}**\nAll times display in your local time zone.",color=0x5865f2)
        for i in range(7):
            day = (start+timedelta(days=i)).date()
            matches = [r for r in rows if r["starts_at"].astimezone(ET).date()==day]
            lines = [f"🟢 **KillSwitch vs. {clean(r['opponent'])}** • {stamp(r['starts_at'],'t')} • {r['format']} · #{r['id']}" for r in matches]
            value = "\n".join(lines)[:650] if lines else ("🌙 Rest day" if day in rest else ("— No scrim" if day < now.astimezone(ET).date() else "🟡 Pending"))
            embed.add_field(name=day.strftime("%A • %b %d"),value=value,inline=False)
        embed.set_footer(text="Live schedule • /scrim calendar to download upcoming events")
        view = discord.ui.View(timeout=None)
        base = os.getenv("SCRIM_PUBLIC_URL", "").rstrip("/")
        feed = f"{base}/calendar/{cfg['feed_token']}.ics" if base and cfg["feed_token"] else None
        if feed:
            view.add_item(discord.ui.Button(label="Calendar subscription (.ics)",url=feed,row=0))
            view.add_item(discord.ui.Button(label="Google Calendar",url="https://calendar.google.com/calendar/u/0/r/settings/addbyurl?" + urlencode({"cid":feed}),row=0))
        if cfg["calendar_url"]:
            view.add_item(discord.ui.Button(label="Shared calendar",url=cfg["calendar_url"],row=0))
        selected = next((r for r in rows if r["id"] == cfg["selected_event"]), None)
        if cfg["selected_event"] is not None and selected is None:
            await bot.pool.execute("UPDATE scrim_settings SET selected_event=NULL WHERE guild_id=$1",guild.id)
        if rows:
            selector = discord.ui.Select(custom_id="scrim:select",placeholder="Select a matchup to expand or collapse",row=1,
                options=[discord.SelectOption(label="Collapse matchup details",value="none",default=selected is None)]+[
                    discord.SelectOption(label=(r["starts_at"].astimezone(ET).strftime("%a %b %d")+" • vs. "+r["opponent"])[:100],value=str(r["id"]),default=selected is not None and selected["id"]==r["id"]) for r in rows[:24]])
            async def select_match(interaction):
                await interaction.response.defer(ephemeral=True)
                async with lock(interaction.guild_id):
                    config = await settings(interaction.guild_id)
                    if not config or config["dashboard_id"] != interaction.message.id:
                        await interaction.followup.send("This dashboard is outdated.",ephemeral=True); return
                    value = selector.values[0]
                    eid = None if value == "none" else int(value)
                    if eid is not None:
                        r = await event(interaction.guild_id,eid)
                        lo,hi = week_bounds(datetime.now(timezone.utc))
                        if not r or r["status"] != "confirmed" or not lo <= r["starts_at"] < hi:
                            await interaction.followup.send("This matchup is no longer on this week's schedule.",ephemeral=True); return
                    await bot.pool.execute("UPDATE scrim_settings SET selected_event=$2 WHERE guild_id=$1",interaction.guild_id,eid)
                    await refresh(interaction.guild)
                await interaction.followup.send("Shared dashboard updated.",ephemeral=True)
            selector.callback = select_match
            view.add_item(selector)
        embeds, files = [embed], []
        if selected:
            details, files = await match_content(selected)
            # Discord's total embed text limit applies across the whole message.
            while sum(len(e) for e in embeds+details) > 6000 and embed.fields:
                embed.remove_field(len(embed.fields)-1)
            embeds.extend(details)
            if selected["starts_at"] > now:
                MatchView(selected,view)
        msg = None
        if cfg["dashboard_id"]:
            try:
                msg = await channel.fetch_message(cfg["dashboard_id"])
            except discord.NotFound:
                pass
        if msg:
            await msg.edit(embeds=embeds,attachments=files,view=view,allowed_mentions=NONE)
        else:
            msg = await channel.send(embeds=embeds,files=files,view=view,allowed_mentions=NONE)
            await bot.pool.execute("UPDATE scrim_settings SET dashboard_id=$2 WHERE guild_id=$1",guild.id,msg.id)
            try:
                await msg.pin(reason="Official KillSwitch scrim schedule")
            except discord.HTTPException:
                log.warning("Unable to pin scrim dashboard")
        stale = await bot.pool.fetch("SELECT * FROM scrim_events WHERE guild_id=$1 AND message_id IS NOT NULL",guild.id)
        for r in stale:
            old = await get_channel(guild,r["message_channel"])
            if old:
                try:
                    await old.get_partial_message(r["message_id"]).delete()
                except discord.NotFound:
                    pass
            await bot.pool.execute("UPDATE scrim_events SET message_id=NULL,message_channel=NULL WHERE id=$1",r["id"])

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
            if alert:
                cfg = await settings(interaction.guild_id)
                ch = await get_channel(interaction.guild,cfg["channel_id"])
                if ch:
                    role = cfg["reminder_role"]
                    await ch.send((f"<@&{role}> " if role else "")+message,allowed_mentions=discord.AllowedMentions(roles=[discord.Object(id=role)] if role else False,users=False,everyone=False))
            await interaction.followup.send(message,ephemeral=True)
        except (discord.HTTPException,ValueError):
            log.exception("Schedule saved but Discord refresh failed")
            await interaction.followup.send(message+" Saved, but channel refresh failed. Check permissions and run /scrim refresh.",ephemeral=True)

    @group.command(name="setup",description="Configure the schedule channel and optional calendar subscription")
    async def setup(i:discord.Interaction,channel:discord.TextChannel,reminder_role:discord.Role=None,calendar_url: str=None):
        if not await require_admin(i): return
        if calendar_url and not calendar_url.startswith("https://"):
            await i.response.send_message("Use an HTTPS calendar subscription link.",ephemeral=True); return
        await i.response.defer(ephemeral=True)
        async with lock(i.guild_id):
            previous = await settings(i.guild_id)
            await bot.pool.execute("""INSERT INTO scrim_settings(guild_id,channel_id,dashboard_id,reminder_role,calendar_url,feed_token) VALUES($1,$2,NULL,$3,$4,$5)
                ON CONFLICT(guild_id) DO UPDATE SET channel_id=$2,reminder_role=$3,calendar_url=$4,
                dashboard_id=CASE WHEN scrim_settings.channel_id=$2 THEN scrim_settings.dashboard_id ELSE NULL END""",i.guild_id,channel.id,reminder_role.id if reminder_role else None,calendar_url,secrets.token_urlsafe(32))
            if previous and previous["channel_id"] != channel.id and previous["dashboard_id"]:
                old = await get_channel(i.guild,previous["channel_id"])
                if old:
                    try: await old.get_partial_message(previous["dashboard_id"]).delete()
                    except discord.NotFound: pass
            await finish(i,"Schedule channel configured.")

    @group.command(name="add",description="Schedule a scrim with an optional opponent screenshot")
    @app_commands.describe(day="YYYY-MM-DD",time="24-hour Eastern time, e.g. 20:00")
    @app_commands.choices(format=[app_commands.Choice(name=x,value=x) for x in ("BO3","BO5")])
    async def add(i:discord.Interaction,opponent:app_commands.Range[str,1,100],day:str,time:str,format:app_commands.Choice[str],duration:app_commands.Range[int,15,360]=120,image:discord.Attachment=None,faction_url:str=None):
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
                    eid = await db.fetchval("INSERT INTO scrim_events(guild_id,opponent,starts_at,duration,format,faction_url) VALUES($1,$2,$3,$4,$5,$6) RETURNING id",i.guild_id,opponent,dt,duration,format.value,faction_url)
                    if data: await db.execute("INSERT INTO scrim_images(event_id,data,extension) VALUES($1,$2,$3)",eid,*data)
            await finish(i,f"Scrim #{eid} confirmed vs. {clean(opponent)} — {stamp(dt)}.",True)

    @group.command(name="edit",description="Update opponent, date, time or format of a scrim")
    @app_commands.choices(format=[app_commands.Choice(name=x,value=x) for x in ("BO3","BO5")])
    async def edit(i:discord.Interaction,event_id:int,opponent:app_commands.Range[str,1,100]=None,day:str=None,time:str=None,format:app_commands.Choice[str]=None,duration:app_commands.Range[int,15,360]=None):
        if not await begin(i): return
        async with lock(i.guild_id):
            r = await event(i.guild_id,event_id)
            if not r or r["status"]!="confirmed":
                await i.followup.send("Confirmed scrim not found.",ephemeral=True); return
            old = r["starts_at"].astimezone(ET)
            try:
                dt = parse_time(day or old.strftime("%Y-%m-%d"),time or old.strftime("%H:%M"))
                if dt <= datetime.now(timezone.utc): raise ValueError("Choose a future time.")
                if await bot.pool.fetchval("SELECT 1 FROM scrim_rest_days WHERE guild_id=$1 AND day=$2",i.guild_id,dt.date()):
                    raise ValueError("Remove the rest day first.")
            except ValueError as exc:
                await i.followup.send(str(exc),ephemeral=True); return
            await bot.pool.execute("""UPDATE scrim_events SET opponent=$3,starts_at=$4,format=$5,duration=$6,
                reminders=CASE WHEN starts_at=$4 THEN reminders ELSE '{}' END,updated_at=now() WHERE guild_id=$1 AND id=$2""",i.guild_id,event_id,opponent or r["opponent"],dt,format.value if format else r["format"],duration or r["duration"])
            if dt != r["starts_at"]:
                await bot.pool.execute("DELETE FROM scrim_rsvp WHERE event_id=$1",event_id)
            await finish(i,f"Scrim #{event_id} updated — {stamp(dt)}.",True)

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

    last_week={}
    @tasks.loop(minutes=1)
    async def tick():
        for guild in bot.guilds:
            try:
                async with lock(guild.id):
                    cfg=await settings(guild.id)
                    if not cfg: continue
                    current=week_bounds(datetime.now(timezone.utc))[0].date()
                    if last_week.get(guild.id)!=current:
                        await refresh(guild)
                        last_week[guild.id]=current
                    channel=await get_channel(guild,cfg["channel_id"])
                    if not channel: continue
                    upcoming=await bot.pool.fetch("""SELECT * FROM scrim_events WHERE guild_id=$1 AND status='confirmed'
                        AND starts_at>now() AND starts_at<=now()+interval '24 hours'""",guild.id)
                    for r in upcoming:
                        minutes=(r["starts_at"]-datetime.now(timezone.utc)).total_seconds()/60
                        for threshold in (60,1440):
                            if threshold not in r["reminders"] and threshold-2 < minutes <= threshold:
                                available = await bot.pool.fetch("SELECT user_id FROM scrim_rsvp WHERE event_id=$1 AND answer='yes' ORDER BY user_id",r["id"])
                                ids = [a["user_id"] for a in available]
                                for offset in range(0,len(ids),50):
                                    batch = ids[offset:offset+50]
                                    mentions = " ".join(f"<@{uid}>" for uid in batch)
                                    await channel.send(mentions+f" ⏰ KillSwitch vs. {clean(r['opponent'])} starts {stamp(r['starts_at'],'R')} ({stamp(r['starts_at'],'t')}).",allowed_mentions=discord.AllowedMentions(users=[discord.Object(id=uid) for uid in batch],roles=False,everyone=False))
                                await bot.pool.execute("UPDATE scrim_events SET reminders=array_append(reminders,$2) WHERE id=$1",r["id"],threshold)
                                break
            except Exception:
                log.exception("Scrim maintenance failed for guild %s",guild.id)

    @tick.before_loop
    async def before_tick():
        await bot.wait_until_ready()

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
