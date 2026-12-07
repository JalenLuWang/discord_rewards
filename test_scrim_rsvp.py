import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord.ext import commands
from scrim_rsvp import attendance_row, register_rsvp_handler


class RSVPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        self.addAsyncCleanup(self.bot.close)
        self.votes = {(8, 22): "yes"}
        async def execute(sql, eid, uid, answer):
            self.assertIn("ON CONFLICT(event_id,user_id) DO UPDATE", sql)
            self.votes[eid, uid] = answer
        self.bot.pool = SimpleNamespace(execute=AsyncMock(side_effect=execute))
        self.lock = asyncio.Lock()
        self.event = AsyncMock(return_value={"status":"confirmed", "starts_at":datetime.now(timezone.utc)+timedelta(hours=1)})
        self.refresh = AsyncMock()
        register_rsvp_handler(self.bot, lambda gid: self.lock, self.event, self.refresh)
        self.handler, = self.bot.extra_events["on_interaction"]

    def interaction(self, custom_id="scrim:8:yes"):
        return SimpleNamespace(id=123, type=discord.InteractionType.component,
            data={"component_type":2, "custom_id":custom_id}, guild_id=1,
            guild=SimpleNamespace(id=1), user=SimpleNamespace(id=33),
            response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()))

    async def test_real_layout_serializes_all_buttons(self):
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(discord.ui.Container(attendance_row({"id":8})))
        view.add_item(discord.ui.Container(attendance_row({"id":9})))
        self.assertTrue(view.is_persistent())
        payload = view.to_components()
        ids = [b["custom_id"] for card in payload for row in card["components"] for b in row["components"]]
        self.assertEqual(ids, [f"scrim:{e}:{a}" for e in (8,9) for a in ("yes","maybe","no")])
        i = self.interaction()
        await view.children[0].children[0].children[0].callback(i)
        i.response.defer.assert_not_awaited()

    async def test_all_choices_and_change_vote_without_touching_other_users(self):
        for answer in ("yes", "maybe", "no"):
            i = self.interaction(f"scrim:8:{answer}")
            await self.handler(i)
            i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            i.followup.send.assert_awaited_once_with("Attendance updated.", ephemeral=True)
            self.assertEqual(self.votes[8,33], answer)
            self.assertEqual(self.votes[8,22], "yes")
        self.assertEqual(self.refresh.await_count, 3)

    async def test_without_any_view_after_restart(self):
        i = self.interaction("scrim:9:maybe")
        await self.handler(i)
        self.event.assert_awaited_once_with(1,9)
        self.assertEqual(self.votes[9,33], "maybe")

    async def test_ack_before_lock(self):
        i = self.interaction()
        async with self.lock:
            task = asyncio.create_task(self.handler(i))
            await asyncio.sleep(0)
            i.response.defer.assert_awaited_once()
            self.event.assert_not_awaited()
        await task

    async def test_closed_and_cross_guild_missing_event(self):
        for row in (None, {"status":"cancelled","starts_at":datetime.now(timezone.utc)+timedelta(hours=1)}, {"status":"confirmed","starts_at":datetime.now(timezone.utc)-timedelta(seconds=1)}):
            self.event.return_value = row
            i = self.interaction()
            await self.handler(i)
            i.followup.send.assert_awaited_once_with("Attendance is closed.", ephemeral=True)
        self.bot.pool.execute.assert_not_awaited()

    async def test_unrelated_and_malformed_ids_are_ignored(self):
        for cid in ("points:8:yes", "scrim:8:invalid", "scrim:abc:yes", "scrim:9999999999999999999:yes", "scrim:select"):
            i = self.interaction(cid)
            await self.handler(i)
            i.response.defer.assert_not_awaited()
        self.bot.pool.execute.assert_not_awaited()

    async def test_database_error(self):
        self.bot.pool.execute.side_effect = RuntimeError("database down")
        i = self.interaction()
        with self.assertLogs("scrim_rsvp", level="ERROR"):
            await self.handler(i)
        i.followup.send.assert_awaited_once_with("Could not save attendance. Please try again.", ephemeral=True)
        self.refresh.assert_not_awaited()

    async def test_refresh_failure_keeps_vote(self):
        self.refresh.side_effect = RuntimeError("Discord unavailable")
        i = self.interaction()
        with self.assertLogs("scrim_rsvp", level="ERROR"):
            await self.handler(i)
        self.assertEqual(self.votes[8,33], "yes")
        i.followup.send.assert_awaited_once_with("Attendance saved; dashboard refresh failed. Ask an admin to run /scrim refresh.", ephemeral=True)


if __name__ == "__main__":
    unittest.main()
