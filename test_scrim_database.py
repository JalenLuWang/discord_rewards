"""Integration with real PostgreSQL, fake Discord transport, and controlled clock."""
import inspect
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import asyncpg
import discord
from discord.ext import commands
from scrim_schedule import SCHEMA, ET, register


class Message:
    def __init__(self, channel, mid, content, view, allowed_mentions, embed=None):
        self.channel, self.id, self.content = channel, mid, content
        self.pinned = False
        self.edits = []
        self.allowed_mentions = allowed_mentions
        self.embeds = [embed] if embed else []
        self.set_view(view)

    def set_view(self, view):
        self.view = view
        self.components = [SimpleNamespace(children=list(view.children))] if isinstance(view, discord.ui.View) else []

    async def edit(self, **kw):
        self.edits.append(kw)
        if kw.get("content") is not None:
            self.content = kw["content"]
        if "embed" in kw:
            self.embeds = [kw["embed"]] if kw["embed"] else []
        self.set_view(kw["view"])
        return self

    async def pin(self, **kw):
        self.pinned = True

    async def delete(self):
        self.channel.messages.pop(self.id, None)


class Channel:
    def __init__(self, cid, name):
        self.id, self.name = cid, name
        self.messages = {}
        self.sent = []

    async def send(self, content="", **kw):
        msg = Message(self, self.id*1000+len(self.sent)+1, content, kw["view"], kw.get("allowed_mentions"), kw.get("embed"))
        self.messages[msg.id] = msg
        self.sent.append(msg)
        return msg

    async def fetch_message(self, mid):
        return self.messages[mid]

    def get_partial_message(self, mid):
        return self.messages[mid]


@unittest.skipUnless(os.getenv("QA_DATABASE_URL"), "requires disposable QA PostgreSQL")
class DatabaseLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_database_reminder_lifecycle(self):
        pool = await asyncpg.create_pool(os.environ["QA_DATABASE_URL"], min_size=1, max_size=2)
        self.addAsyncCleanup(pool.close)
        await pool.execute(SCHEMA)
        await pool.execute(SCHEMA)
        gid=98231
        await pool.execute("INSERT INTO scrim_settings(guild_id,channel_id) VALUES($1,10)",gid)
        today=datetime.now(ET).date()+timedelta(days=1)
        morning=datetime.combine(today,datetime.min.time(),ET)+timedelta(hours=11)
        start=morning+timedelta(hours=9)
        eid=await pool.fetchval("""INSERT INTO scrim_events(guild_id,opponent,starts_at,duration,format,notes)
            VALUES($1,'Cuffy',$2,60,'Coaching','QA test') RETURNING id""",gid,start)
        await pool.execute("INSERT INTO scrim_rsvp VALUES($1,22,'yes'),($1,23,'no')",eid)
        schedule=Channel(10,"weekly-schedule")
        scrim=Channel(20,"coaching")
        guild=SimpleNamespace(id=gid,text_channels=[schedule,scrim],get_channel=lambda cid:{10:schedule,20:scrim}.get(cid))
        bot=commands.Bot(command_prefix="!",intents=discord.Intents.none())
        self.addAsyncCleanup(bot.close)
        bot.pool=pool
        bot._connection._guilds[gid]=guild
        async def get_channel(g,cid):
            return g.get_channel(cid)
        init,_=register(bot,AsyncMock(return_value=True),get_channel,AsyncMock())
        tick=inspect.getclosurevars(init).nonlocals["tick"]
        class Clock(datetime):
            instant=morning
            @classmethod
            def now(cls,tz=None):
                return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)
        async def run_at(at):
            Clock.instant=at
            with patch("scrim_schedule.datetime",Clock):
                await tick.coro()
        await run_at(morning-timedelta(minutes=1))
        self.assertEqual(len(scrim.sent),0)
        await run_at(morning)
        self.assertEqual(len(scrim.sent),1)
        first=scrim.sent[0]
        self.assertIn("Coaching today!",first.content)
        self.assertTrue(first.allowed_mentions.everyone)
        self.assertEqual([(f.name, f.value) for f in first.embeds[0].fields],
                         [("✅ Going (1)", "<@22>"), ("❔ Tentative (0)", "None"), ("❌ Not free (1)", "<@23>")])
        self.assertEqual([b.label for b in first.view.children],["Available (1)","Tentative (0)","Unavailable (1)"])
        await run_at(morning+timedelta(minutes=1))
        self.assertEqual(len(scrim.sent),1)
        # Simulate a restart-safe, already registered interaction from the reminder.
        handler,=bot.extra_events["on_interaction"]
        i=SimpleNamespace(id=1,type=discord.InteractionType.component,data={"component_type":2,"custom_id":f"scrim:{eid}:maybe"},
             guild_id=gid,guild=guild,user=SimpleNamespace(id=33),response=SimpleNamespace(defer=AsyncMock()),
             followup=SimpleNamespace(send=AsyncMock()))
        Clock.instant=morning+timedelta(minutes=2)
        with patch("scrim_schedule.datetime",Clock):
            await handler(i)
        i.followup.send.assert_awaited_once_with("Attendance updated.",ephemeral=True)
        self.assertEqual(await pool.fetchval("SELECT answer FROM scrim_rsvp WHERE event_id=$1 AND user_id=33",eid),"maybe")
        self.assertEqual(first.view.children[1].label,"Tentative (1)")
        self.assertEqual(first.embeds[0].fields[1].value,"<@33>")
        self.assertFalse(first.edits[-1]["allowed_mentions"].everyone)
        await run_at(start-timedelta(minutes=61))
        self.assertEqual(len(scrim.sent),1)
        await run_at(start-timedelta(hours=1))
        self.assertEqual(len(scrim.sent),2)
        final=scrim.sent[1]
        self.assertIn("Coaching starting shortly!",final.content)
        self.assertIn("<@22> <@23> <@33>",final.content)
        self.assertFalse(final.allowed_mentions.everyone)
        self.assertEqual(final.view.children[1].label,"Tentative (1)")
        self.assertEqual(final.embeds,first.embeds)
        # Changing a vote refreshes both reminders while keeping the original pings.
        i.data["custom_id"] = f"scrim:{eid}:yes"
        Clock.instant = start-timedelta(minutes=45)
        with patch("scrim_schedule.datetime",Clock):
            await handler(i)
        self.assertEqual(first.embeds[0].fields[0].value,"<@22>, <@33>")
        self.assertEqual(final.embeds,first.embeds)
        self.assertTrue(final.content.startswith("<@22> <@23> <@33>\n"))
        self.assertFalse(final.edits[-1]["allowed_mentions"].users)
        await run_at(start-timedelta(minutes=15))
        self.assertEqual(len(scrim.sent),2)
        await run_at(start)
        self.assertEqual(scrim.messages,{})
        self.assertEqual(await pool.fetchval("SELECT count(*) FROM scrim_reminder_posts WHERE event_id=$1 AND NOT removed",eid),0)
        self.assertEqual(await pool.fetchval("SELECT count(*) FROM scrim_rsvp WHERE event_id=$1",eid),3)
        self.assertEqual(len(schedule.messages),1)
        await run_at(start+timedelta(days=7))
        self.assertEqual(len(schedule.messages),1)
        self.assertEqual(await pool.fetchval("SELECT count(*) FROM scrim_rsvp WHERE event_id=$1",eid),3)

    async def test_same_day_reminders_follow_start_time_not_creation_id(self):
        pool=await asyncpg.create_pool(os.environ["QA_DATABASE_URL"],min_size=1,max_size=2)
        self.addAsyncCleanup(pool.close)
        await pool.execute(SCHEMA)
        gid=98232
        await pool.execute("INSERT INTO scrim_settings(guild_id,channel_id) VALUES($1,10)",gid)
        today=datetime.now(ET).date()+timedelta(days=1)
        morning=datetime.combine(today,datetime.min.time(),ET)+timedelta(hours=11)
        starts=[morning+timedelta(hours=h) for h in (9,3,6)]
        for time,name in zip(starts,("Late","Early","Middle")):
            eid=await pool.fetchval("""INSERT INTO scrim_events(guild_id,opponent,starts_at,duration,format)
                VALUES($1,$2,$3,60,'BO5') RETURNING id""",gid,name,time)
            await pool.execute("INSERT INTO scrim_rsvp VALUES($1,22,'yes')",eid)
        schedule=Channel(10,"weekly-schedule")
        scrim=Channel(20,"scrim")
        guild=SimpleNamespace(id=gid,text_channels=[schedule,scrim],get_channel=lambda cid:{10:schedule,20:scrim}.get(cid))
        bot=commands.Bot(command_prefix="!",intents=discord.Intents.none())
        self.addAsyncCleanup(bot.close)
        bot.pool=pool
        bot._connection._guilds[gid]=guild
        async def get_channel(g,cid):
            return g.get_channel(cid)
        init,_=register(bot,AsyncMock(return_value=True),get_channel,AsyncMock())
        tick=inspect.getclosurevars(init).nonlocals["tick"]
        class Clock(datetime):
            instant=morning
            @classmethod
            def now(cls,tz=None):
                return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)
        async def run_at(at):
            Clock.instant=at
            with patch("scrim_schedule.datetime",Clock):
                await tick.coro()
        await run_at(morning)
        self.assertEqual(len(scrim.sent),3)
        for msg,name in zip(scrim.sent,("Early","Middle","Late")):
            self.assertIn(f"KillSwitch vs. {name}",msg.content)
            self.assertTrue(msg.allowed_mentions.everyone)
        for start,name in zip(sorted(starts),("Early","Middle","Late")):
            await run_at(start-timedelta(hours=1))
            self.assertIn(f"KillSwitch vs. {name}",scrim.sent[-1].content)
            self.assertIn("<@22>",scrim.sent[-1].content)
            self.assertFalse(scrim.sent[-1].allowed_mentions.everyone)
            await run_at(start)
        self.assertEqual(len(scrim.sent),6)
        self.assertEqual(scrim.messages,{})

    async def test_reminders_route_by_format_and_move_without_reping(self):
        pool=await asyncpg.create_pool(os.environ["QA_DATABASE_URL"],min_size=1,max_size=2)
        self.addAsyncCleanup(pool.close)
        await pool.execute(SCHEMA)
        gid=98233
        await pool.execute("INSERT INTO scrim_settings(guild_id,channel_id,reminder_channel_id) VALUES($1,10,20)",gid)
        tomorrow=datetime.now(ET).date()+timedelta(days=1)
        morning=datetime.combine(tomorrow,datetime.min.time(),ET)+timedelta(hours=11)
        events=[]
        for hours,fmt,name in ((9,"BO5","Late"),(3,"MRC","MRC"),(6,"Coaching","Cuffy"),(4,"BO3","Early")):
            start=morning+timedelta(hours=hours)
            eid=await pool.fetchval("""INSERT INTO scrim_events(guild_id,opponent,starts_at,duration,format)
                VALUES($1,$2,$3,60,$4) RETURNING id""",gid,name,start,fmt)
            await pool.execute("INSERT INTO scrim_rsvp VALUES($1,22,'yes')",eid)
            events.append((start,eid,fmt,name))
        schedule=Channel(10,"weekly-schedule")
        scrim=Channel(20,"scrim")
        coaching=Channel(30,"coaching")
        mrc=Channel(40,"mrc")
        channels={c.id:c for c in (schedule,scrim,coaching,mrc)}
        guild=SimpleNamespace(id=gid,text_channels=[schedule,scrim,coaching],get_channel=channels.get)
        bot=commands.Bot(command_prefix="!",intents=discord.Intents.none())
        self.addAsyncCleanup(bot.close)
        bot.pool=pool
        bot._connection._guilds[gid]=guild
        async def get_channel(g,cid):
            return g.get_channel(cid)
        init,_=register(bot,AsyncMock(return_value=True),get_channel,AsyncMock())
        tick=inspect.getclosurevars(init).nonlocals["tick"]
        class Clock(datetime):
            instant=morning
            @classmethod
            def now(cls,tz=None):
                return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)
        async def run_at(at):
            Clock.instant=at
            with patch("scrim_schedule.datetime",Clock):
                await tick.coro()
        # Missing #mrc must not fall back to #scrim or block other events.
        await run_at(morning)
        self.assertEqual(len(scrim.sent),2)
        self.assertIn("vs. Early",scrim.sent[0].content)
        self.assertIn("vs. Late",scrim.sent[1].content)
        self.assertEqual(len(coaching.sent),1)
        self.assertIn("Coaching today!",coaching.sent[0].content)
        self.assertEqual(len(mrc.sent),0)
        guild.text_channels.append(mrc)
        await run_at(morning+timedelta(minutes=1))
        self.assertEqual(len(mrc.sent),1)
        self.assertIn("MRC today!",mrc.sent[0].content)
        self.assertTrue(mrc.sent[0].allowed_mentions.everyone)
        for msg in (mrc.sent[0], coaching.sent[0], *scrim.sent):
            self.assertEqual(msg.embeds[0].fields[0].value,"<@22>")
            self.assertEqual(msg.embeds[0].fields[1].value,"None")
            self.assertEqual(msg.embeds[0].fields[2].value,"None")
        # Simulate an event previously posted in #scrim by the old deployment.
        _,coaching_id,_,_=events[2]
        old=coaching.sent[0]
        migrated=await scrim.send(old.content,view=old.view,allowed_mentions=discord.AllowedMentions.none())
        await old.delete()
        await pool.execute("""UPDATE scrim_reminder_posts SET channel_id=$2,message_id=$3
            WHERE event_id=$1 AND kind='morning' AND batch=0""",coaching_id,scrim.id,migrated.id)
        await run_at(morning+timedelta(minutes=2))
        self.assertEqual(len(coaching.sent),2)
        self.assertFalse(coaching.sent[-1].allowed_mentions.everyone)
        self.assertNotIn(migrated.id,scrim.messages)
        # Vote in the coaching channel; same dashboard and reminder data update.
        handler,=bot.extra_events["on_interaction"]
        i=SimpleNamespace(id=1,type=discord.InteractionType.component,data={"component_type":2,"custom_id":f"scrim:{coaching_id}:maybe"},
             guild_id=gid,guild=guild,user=SimpleNamespace(id=33),response=SimpleNamespace(defer=AsyncMock()),
             followup=SimpleNamespace(send=AsyncMock()))
        Clock.instant=morning+timedelta(minutes=3)
        with patch("scrim_schedule.datetime",Clock):
            await handler(i)
        i.followup.send.assert_awaited_once_with("Attendance updated.",ephemeral=True)
        self.assertEqual(coaching.sent[-1].view.children[1].label,"Tentative (1)")
        self.assertEqual(coaching.sent[-1].embeds[0].fields[1].value,"<@33>")
        for start,eid,fmt,name in sorted(events):
            target={"MRC":mrc,"Coaching":coaching}.get(fmt,scrim)
            await run_at(start-timedelta(hours=1))
            self.assertIn("starting shortly!",target.sent[-1].content)
            self.assertIn("<@22>",target.sent[-1].content)
            self.assertFalse(target.sent[-1].allowed_mentions.everyone)
            self.assertEqual(await pool.fetchval("SELECT channel_id FROM scrim_reminder_posts WHERE event_id=$1 AND kind='final' AND batch=0",eid),target.id)
            await run_at(start)
        for target in (scrim,coaching,mrc):
            self.assertEqual(target.messages,{})
        self.assertEqual(await pool.fetchval("SELECT count(*) FROM scrim_rsvp v JOIN scrim_events e ON e.id=v.event_id WHERE e.guild_id=$1",gid),5)
