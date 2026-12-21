import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import discord
from discord.ext import commands
from scrim_rsvp import attendance_row, reminder_view
from scrim_schedule import (ET, reminder_due,
                            vote_counts, register, week_bounds, dashboard_pages, component_count)


class CompactTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.row = dict(id=8,guild_id=1,format="Coaching",opponent="Cuffy",
            starts_at=self.now+timedelta(minutes=90),duration=60,status="confirmed",
            roster="Starting: Naka",notes="Review VOD",faction_url=None)
        self.responses = [{"user_id":22,"answer":"yes"},{"user_id":23,"answer":"no"}]

    async def test_counted_controls_share_ids_and_closed_details(self):
        counts=vote_counts(self.responses)
        row=attendance_row(self.row,counts,details=True)
        view=reminder_view(self.row,counts)
        self.assertEqual([x.label for x in row.children],
                         ["Available (1)","Tentative (0)","Unavailable (1)","View Details"])
        self.assertEqual([x.custom_id for x in row.children[:3]],[x.custom_id for x in view.children])
        self.assertEqual([x.custom_id for x in attendance_row(self.row,counts,details=True,closed=True).children],["scrim:8:details"])
        layout=discord.ui.LayoutView(timeout=None)
        layout.add_item(row)
        self.assertTrue(layout.is_persistent())
        self.assertEqual(len(layout.to_components()[0]["components"]),4)

    async def test_reminder_clock_and_midnight_boundary(self):
        now=datetime(2026,12,14,11,0,tzinfo=ET)
        start=datetime(2026,12,14,20,0,tzinfo=ET)
        for at,expected in [(now-timedelta(minutes=1),()),(now,("morning",)),
                             (start-timedelta(minutes=61),("morning",)),
                             (start-timedelta(minutes=60),("final",)),
                             (start-timedelta(minutes=15),("final",)),(start,())]:
            self.assertEqual(reminder_due(start,at),expected)
        self.assertEqual(reminder_due(datetime(2026,12,15,0,15,tzinfo=ET),datetime(2026,12,14,23,15,tzinfo=ET)),("final",))
        summer=datetime(2026,7,6,11,0,tzinfo=ET)
        self.assertEqual(reminder_due(summer+timedelta(hours=8),summer.astimezone(timezone.utc)),("morning",))

    async def test_registered_commands_and_vote_sync_on_real_layout(self):
        # Real Discord classes/serialization; fake Discord HTTP and PostgreSQL.
        bot=commands.Bot(command_prefix="!",intents=discord.Intents.none())
        self.addAsyncCleanup(bot.close)
        row=self.row
        row["faction_url"]="https://example.com/faction"
        # Ensure the example event lies in the current dashboard week.
        _,end=week_bounds(self.now)
        if row["starts_at"]>=end:
            row["starts_at"]=self.now+(end-self.now)/2
        votes={22:"yes",23:"no"}
        cfg=dict(channel_id=10,dashboard_id=100,feed_token=None,calendar_url=None,reminder_channel_id=None)
        posts=[dict(event_id=8,kind=k,scheduled_start=row["starts_at"],batch=0,channel_id=20,message_id=mid)
               for k,mid in (("morning",200),("final",201))]
        messages={}
        class Message:
            def __init__(self,mid,content=""):
                self.id=mid
                self.content=content
                self.components=[]
                self.embeds=[]
                self.pinned=True
                self.edits=[]
            async def edit(self,**kwargs):
                self.edits.append(kwargs)
                if kwargs.get("content") is not None: self.content=kwargs["content"]
                self.view=kwargs["view"]
                if "embed" in kwargs: self.embeds=[kwargs["embed"]]
                return self
        messages[100]=Message(100)
        messages[200]=Message(200,"@everyone old reminder")
        messages[201]=Message(201,"<@22> <@23>\nold reminder")
        async def fetch_message(mid): return messages[mid]
        schedule=SimpleNamespace(id=10,name="weekly-schedule",fetch_message=AsyncMock(side_effect=fetch_message))
        scrim=SimpleNamespace(id=20,name="coaching",fetch_message=AsyncMock(side_effect=fetch_message))
        guild=SimpleNamespace(id=1,text_channels=[schedule,scrim],get_channel=lambda cid:{10:schedule,20:scrim}.get(cid),
                              get_member=lambda uid:SimpleNamespace(display_name=f"Player {uid}"))
        async def get_channel(guild,cid): return guild.get_channel(cid)
        async def fetchrow(sql,*args):
            if "FROM scrim_settings" in sql: return cfg
            if "FROM scrim_events" in sql: return row if args==(1,8) else None
            raise AssertionError(sql)
        async def fetch(sql,*args):
            if "FROM scrim_rsvp" in sql: return [dict(user_id=k,answer=v) for k,v in votes.items()]
            if "FROM scrim_reminder_posts" in sql: return posts
            if "FROM scrim_images" in sql: return [dict(id=7,data=b"\x89PNG\r\n\x1a\n",extension="png")]
            if "AND starts_at >=" in sql: return [row]
            if "FROM scrim_rest_days" in sql or "FROM scrim_dashboard_pages" in sql or "message_id IS NOT NULL" in sql: return []
            raise AssertionError(sql)
        async def execute(sql,*args):
            if "INSERT INTO scrim_rsvp" in sql:
                votes[args[1]]=args[2]
            elif "UPDATE scrim_settings SET dashboard_id" not in sql:
                raise AssertionError(sql)
        bot.pool=SimpleNamespace(fetchrow=AsyncMock(side_effect=fetchrow),fetch=AsyncMock(side_effect=fetch),execute=AsyncMock(side_effect=execute))
        register(bot,AsyncMock(return_value=True),get_channel,AsyncMock())
        group=bot.tree.get_command("scrim")
        self.assertIsNotNone(group.get_command("reminder-channel"))
        self.assertIsNotNone(group.get_command("details"))
        handler,=bot.extra_events["on_interaction"]
        for source in (schedule,scrim):
            i=SimpleNamespace(id=99,type=discord.InteractionType.component,data={"component_type":2,"custom_id":"scrim:8:maybe"},
                 guild_id=1,guild=guild,channel=source,user=SimpleNamespace(id=33),
                 response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()))
            await handler(i)
            i.followup.send.assert_awaited_once_with("Attendance updated.",ephemeral=True)
            self.assertEqual(votes,{22:"yes",23:"no",33:"maybe"})
            dashboard=messages[100].view.to_components()
            self.assertTrue(all(item["type"]==17 for item in dashboard))
            dashboard_text="\n".join(item["content"] for card in dashboard for item in card["components"] if item["type"]==10)
            self.assertIn("**Available (1)**\n<@22>",dashboard_text)
            self.assertIn("**Notes:** Review VOD",dashboard_text)
            self.assertNotIn("<@23>",dashboard_text)
            self.assertNotIn("<@33>",dashboard_text)
            self.assertFalse(messages[100].edits[-1]["allowed_mentions"].users)
            buttons=[c for card in dashboard for item in card["components"] if item["type"]==1 for c in item["components"]]
            self.assertEqual([x["label"] for x in buttons],["Available (1)","Tentative (1)","Unavailable (1)","View Details"])
            for mid in (200,201):
                self.assertEqual([c.label for c in messages[mid].view.children],["Available (1)","Tentative (1)","Unavailable (1)"])
                self.assertEqual([f.value for f in messages[mid].embeds[0].fields],["<@22>","<@33>","<@23>"])
                self.assertFalse(messages[mid].edits[-1]["allowed_mentions"].everyone)
                self.assertFalse(messages[mid].edits[-1]["allowed_mentions"].users)
        self.assertTrue(messages[201].content.startswith("<@22> <@23>\n"))
        i=SimpleNamespace(type=discord.InteractionType.component,data={"component_type":2,"custom_id":"scrim:8:details"},
             guild_id=1,guild=guild,response=SimpleNamespace(defer=AsyncMock(),send_modal=AsyncMock()),
             followup=SimpleNamespace(send=AsyncMock()))
        await handler(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True,thinking=True)
        i.response.send_modal.assert_not_awaited()
        i.followup.send.assert_awaited_once()
        sent=i.followup.send.await_args.kwargs
        self.assertTrue(sent["ephemeral"])
        self.assertEqual([f.filename for f in sent["files"]],["opponent-7.png"])
        card=sent["view"].to_components()[0]["components"]
        content=card[0]["content"]
        for phrase in ("Coaching with Cuffy","Available (1)","<@22>","Tentative (1)","<@33>","Review VOD"):
            self.assertIn(phrase,content)
        self.assertNotIn("Starting six",content)
        self.assertEqual(card[1]["type"],12)
        self.assertEqual(card[1]["items"][0]["media"]["url"],"attachment://opponent-7.png")
        self.assertEqual(card[2]["components"][1]["url"],"https://example.com/faction")
        self.assertEqual(card[3]["components"][0]["label"],"Available (1)")
        # Vote from the private card and update its own counts in place.
        i=SimpleNamespace(id=100,type=discord.InteractionType.component,data={"component_type":2,"custom_id":"scrim:8:yes"},
             guild_id=1,guild=guild,user=SimpleNamespace(id=33),message=SimpleNamespace(flags=SimpleNamespace(ephemeral=True)),
             response=SimpleNamespace(defer=AsyncMock()),followup=SimpleNamespace(send=AsyncMock()),edit_original_response=AsyncMock())
        await handler(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True,thinking=False)
        i.edit_original_response.assert_awaited_once()
        updated=i.edit_original_response.await_args.kwargs["view"].to_components()[0]["components"]
        self.assertIn("Available (2)",updated[0]["content"])
        self.assertEqual(updated[3]["components"][0]["label"],"Available (2)")
        self.assertEqual(votes,{22:"yes",23:"no",33:"yes"})
        dashboard_text="\n".join(item["content"] for card in messages[100].view.to_components() for item in card["components"] if item["type"]==10)
        self.assertIn("**Available (2)**\n<@22> <@33>",dashboard_text)
        for mid in (200,201):
            self.assertEqual(messages[mid].view.children[0].label,"Available (2)")

    async def test_visual_layout_for_actual_busy_week(self):
        start=datetime(2026,12,14,tzinfo=ET)
        end=start+timedelta(days=7)
        specs=[(24,0,20,30,"BO5","FuttyNutty"),(21,0,22,0,"Coaching","Coaching with Cuffy Coaching"),
               (23,1,22,0,"BO5","EXALT"),(22,3,22,0,"Coaching","Cuffy"),
               (15,5,14,0,"MRC","TBD"),(16,5,17,0,"MRC","TBD"),(17,5,20,0,"MRC","TBD"),
               (18,6,14,0,"MRC","TBD"),(19,6,17,0,"MRC","TBD"),(20,6,20,0,"MRC","TBD")]
        rows=[dict(id=e,starts_at=start+timedelta(days=d,hours=h,minutes=m),format=f,
                   opponent=n,duration=60 if f=="Coaching" else 120) for e,d,h,m,f,n in specs]
        counts={e:{"yes":1,"maybe":0,"no":0} for e,*_ in specs}
        links=[discord.ui.Button(label="Calendar subscription (.ics)",url="https://example.com/feed"),
               discord.ui.Button(label="Google Calendar",url="https://example.com/calendar")]
        pages=dashboard_pages(start,end,start,list(reversed(rows)),set(),counts,links)
        self.assertEqual(len(pages),2)
        all_text=[]
        ids=[]
        for index,(cards,files) in enumerate(pages):
            self.assertEqual(files,[])
            self.assertLessEqual(sum(component_count(c) for c in cards),40)
            view=discord.ui.LayoutView(timeout=None)
            for card in cards:
                self.assertLessEqual(len(card.children),10)
                view.add_item(card)
            payload=view.to_components()
            self.assertTrue(all(c["type"]==17 for c in payload))
            children=[x for card in payload for x in card["components"]]
            text="\n".join(x["content"] for x in children if x["type"]==10)
            all_text.append(text)
            ids.append([x["custom_id"] for group in children if group["type"]==1 for x in group["components"] if x.get("custom_id","").endswith(":details")])
            if index==0:
                self.assertEqual([x["label"] for x in children[-1]["components"]],["Calendar subscription (.ics)","Google Calendar"])
        self.assertEqual(ids,[[f"scrim:{e}:details" for e in (24,21,23,22)],[f"scrim:{e}:details" for e in (15,16,17,18,19,20)]])
        text="\n".join(all_text)
        for day in ("Monday","Tuesday","Wednesday","Thursday","Friday","Saturday","Sunday"):
            self.assertEqual(text.count(f"**{day} •"),1)
        self.assertEqual(text.count("**Coaching with Cuffy**"),2)
        self.assertEqual(text.count("**MRC**"),6)
        self.assertNotIn("Cuffy Coaching",text)
        self.assertNotIn(" • MRC • ",text)
        self.assertNotIn("Saturday",all_text[0])
        self.assertIn("Saturday",all_text[1])
        self.assertIn("Sunday",all_text[1])

    async def test_extremely_busy_day_stays_within_limits(self):
        start=datetime(2026,12,14,tzinfo=ET)
        rows=[dict(id=i,starts_at=start+timedelta(hours=i),format="MRC",opponent="MRC",duration=60) for i in range(1,13)]
        pages=dashboard_pages(start,start+timedelta(days=7),start,rows,set(),{},[])
        ids=[]
        for cards,_ in pages:
            self.assertLessEqual(sum(component_count(c) for c in cards),40)
            for card in cards:
                self.assertLessEqual(len(card.children),10)
                for child in card.children:
                    if isinstance(child,discord.ui.ActionRow):
                        ids.extend(b.custom_id for b in child.children if b.custom_id.endswith(":details"))
        self.assertEqual(ids,[f"scrim:{i}:details" for i in range(1,13)])

    async def test_long_notes_and_available_names_stay_within_limits(self):
        start=datetime(2026,12,14,tzinfo=ET)
        rows=[dict(id=i,starts_at=start+timedelta(hours=i),format="MRC",opponent="MRC",
                   duration=60,notes="A"*500) for i in range(1,9)]
        available={i:list(range(100000000000000000,100000000000000025)) for i in range(1,9)}
        pages=dashboard_pages(start,start+timedelta(days=7),start,rows,set(),
                              {i:{"yes":25} for i in range(1,9)},[],available)
        ids=[]
        for cards,_ in pages:
            self.assertLessEqual(sum(component_count(c) for c in cards),40)
            text="\n".join(child.content for c in cards for child in c.children if isinstance(child,discord.ui.TextDisplay))
            self.assertLessEqual(len(text),4000)
            for card in cards:
                for child in card.children:
                    if isinstance(child,discord.ui.ActionRow):
                        ids.extend(b.custom_id for b in child.children if b.custom_id.endswith(":details"))
        self.assertEqual(ids,[f"scrim:{i}:details" for i in range(1,9)])
