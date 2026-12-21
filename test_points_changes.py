"""Admin points commands and atomic ledger integration against QA PostgreSQL."""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import asyncpg
import discord

# Import the command tree without reading or connecting to any production credentials.
with patch.dict(os.environ, {"DISCORD_TOKEN":"qa-token", "DATABASE_URL":"qa-db"}):
    import bot as points_bot

SENDER = 100000000000000001
RECIPIENT = 100000000000000002
OTHER = 100000000000000003
GUILD = 98341
ACTOR = 100000000000000009


class AdminCommandTests(unittest.IsolatedAsyncioTestCase):
    def interaction(self):
        return SimpleNamespace(guild_id=GUILD, guild=SimpleNamespace(id=GUILD), user=SimpleNamespace(id=ACTOR),
                               response=SimpleNamespace(defer=AsyncMock(), edit_message=AsyncMock(), send_message=AsyncMock()),
                               followup=SimpleNamespace(send=AsyncMock()), edit_original_response=AsyncMock())

    def ranks(self):
        return [{"user_id":SENDER,"balance":80},{"user_id":RECIPIENT,"balance":40}]

    def test_rank_resolution_uses_display_order_and_validates_input(self):
        ranks=self.ranks()
        for raw in ("1","#1",str(SENDER),f"<@{SENDER}>",f"<@!{SENDER}>"):
            self.assertEqual(points_bot.resolve_points_target(raw,ranks),SENDER)
        self.assertEqual(points_bot.resolve_points_target("#2",ranks),RECIPIENT)
        for raw in ("#0","#3","#99","0","3","-1","abc",f"{SENDER} {RECIPIENT}","9999999999999999999999"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                points_bot.resolve_points_target(raw,ranks)

    async def test_deduction_pins_id_and_waits_for_confirmation(self):
        i=self.interaction()
        row={"user_id":SENDER,"delta":-15,"balance_after":65,"id":1}
        ranks=self.ranks()
        with patch.object(points_bot,"require_admin",AsyncMock(return_value=True)), \
             patch.object(points_bot,"leaderboard_rows",AsyncMock(return_value=ranks)), \
             patch.object(points_bot,"apply_delta",AsyncMock(return_value=row)) as deduct, \
             patch.object(points_bot,"report_confirmed_change",AsyncMock(return_value="saved")):
            await points_bot.remove_rank.callback(i,1,15,"correction")
            deduct.assert_not_awaited()
            sent=i.followup.send.await_args
            self.assertIn(str(SENDER),sent.args[0])
            view=sent.kwargs["view"]
            # Even if the rank order changes while waiting, confirm targets the previewed account.
            ranks.reverse()
            await view.confirm.callback(i)
            deduct.assert_awaited_once_with(GUILD,SENDER,-15,"adjustment","correction",ACTOR)
            await view.confirm.callback(i)
            self.assertEqual(deduct.await_count,1)
            self.assertIn("Points deducted",i.edit_original_response.await_args.kwargs["content"])

    async def test_confirmation_cancel_and_permissions(self):
        i=self.interaction()
        execute=AsyncMock()
        view=points_bot.ConfirmPointsChange(ACTOR,GUILD,execute)
        stranger=self.interaction()
        stranger.user.id=OTHER
        self.assertFalse(await view.interaction_check(stranger))
        with patch.object(points_bot,"require_admin",AsyncMock(return_value=False)):
            self.assertFalse(await view.interaction_check(i))
            await points_bot.remove_rank.callback(i,1,15,"correction")
            await points_bot.transfer.callback(i,"1","2",5,"correction")
        i.followup.send.assert_not_awaited()
        await view.cancel.callback(i)
        await view.confirm.callback(i)
        execute.assert_not_awaited()

    async def test_transfer_preview_accepts_former_sender_and_checks_recipient(self):
        i=self.interaction()
        with patch.object(points_bot,"require_admin",AsyncMock(return_value=True)), \
             patch.object(points_bot,"leaderboard_rows",AsyncMock(return_value=self.ranks())), \
             patch.object(points_bot,"stored_player",AsyncMock(side_effect=[{"balance":80,"is_active":True},{"balance":40,"is_active":True}])), \
             patch.object(points_bot,"resolve_bulk_members",AsyncMock(return_value=[RECIPIENT])) as verify, \
             patch.object(points_bot,"apply_transfer",AsyncMock(return_value=[])) as transfer, \
             patch.object(points_bot,"report_confirmed_change",AsyncMock(return_value="saved")):
            await points_bot.transfer.callback(i,"#1",f"<@{RECIPIENT}>",20,"transfer")
            transfer.assert_not_awaited()
            view=i.followup.send.await_args.kwargs["view"]
            await view.confirm.callback(i)
            transfer.assert_awaited_once_with(GUILD,SENDER,RECIPIENT,20,"transfer",ACTOR)
            self.assertEqual(verify.await_count,2)
            for call in verify.await_args_list:
                self.assertEqual(call.args[1],str(RECIPIENT))


@unittest.skipUnless(os.getenv("QA_DATABASE_URL"),"requires disposable QA PostgreSQL")
class PointsDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool=await asyncpg.create_pool(os.environ["QA_DATABASE_URL"],min_size=1,max_size=5)
        self.addAsyncCleanup(self.pool.close)
        self.patch=patch.object(points_bot.bot,"pool",self.pool)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        await self.pool.execute(points_bot.SCHEMA)
        for table in ("point_transactions","redemptions","balances"):
            await self.pool.execute(f"DELETE FROM {table} WHERE guild_id=$1",GUILD)
        await self.pool.execute("INSERT INTO balances(guild_id,user_id,balance) VALUES($1,$2,80),($1,$3,40)",GUILD,SENDER,RECIPIENT)

    async def balances(self):
        return {r["user_id"]:r["balance"] for r in await self.pool.fetch("SELECT user_id,balance FROM balances WHERE guild_id=$1",GUILD)}

    async def transactions(self):
        return await self.pool.fetch("SELECT * FROM point_transactions WHERE guild_id=$1 ORDER BY id",GUILD)

    async def test_rank_order_matches_leaderboard_and_deducts_departed_account(self):
        await self.pool.execute("INSERT INTO balances(guild_id,user_id,balance) VALUES($1,$2,40)",GUILD,OTHER)
        rows=await points_bot.leaderboard_rows(GUILD)
        self.assertEqual([r["user_id"] for r in rows],[SENDER,RECIPIENT,OTHER])
        self.assertEqual(points_bot.resolve_points_target("#3",rows),OTHER)
        await points_bot.apply_delta(GUILD,OTHER,-40,"adjustment","departed",ACTOR)
        self.assertEqual((await self.balances())[OTHER],0)
        self.assertEqual([r["user_id"] for r in await points_bot.leaderboard_rows(GUILD)],[SENDER,RECIPIENT])
        self.assertEqual((await self.transactions())[0]["delta"],-40)
        with self.assertRaises(ValueError):
            await points_bot.apply_delta(GUILD,OTHER,-1,"adjustment","overdraw",ACTOR)
        self.assertEqual(len(await self.transactions()),1)

    async def test_transfer_conserves_total_and_records_both_sides(self):
        rows=await points_bot.apply_transfer(GUILD,SENDER,RECIPIENT,30,"correction",ACTOR)
        self.assertEqual(await self.balances(),{SENDER:50,RECIPIENT:70})
        self.assertEqual([r["delta"] for r in rows],[-30,30])
        self.assertEqual([r["action"] for r in rows],["transfer_out","transfer_in"])
        self.assertIn(f"Debit #{rows[0]['id']}",rows[1]["reason"])
        self.assertTrue(all(r["actor_id"]==ACTOR for r in rows))
        self.assertEqual(sum(r["delta"] for r in await self.transactions()),0)

    async def test_invalid_transfers_roll_back_both_sides(self):
        before=await self.balances()
        for src,dst,amount in ((SENDER,SENDER,10),(SENDER,OTHER,81),(OTHER,RECIPIENT,10),(SENDER,RECIPIENT,0)):
            with self.subTest(src=src,dst=dst,amount=amount), self.assertRaises(ValueError):
                await points_bot.apply_transfer(GUILD,src,dst,amount,"test",ACTOR)
        self.assertEqual(await self.balances(),before)
        self.assertEqual(await self.transactions(),[])
        await self.pool.execute("UPDATE balances SET is_active=FALSE WHERE guild_id=$1 AND user_id=$2",GUILD,RECIPIENT)
        with self.assertRaises(ValueError):
            await points_bot.apply_transfer(GUILD,SENDER,RECIPIENT,5,"test",ACTOR)
        self.assertEqual(await self.balances(),before)
        self.assertEqual(await self.transactions(),[])

    async def test_new_recipient_and_pending_redemption(self):
        await self.pool.execute("INSERT INTO redemptions(guild_id,user_id,reward,cost) VALUES($1,$2,'cash',60)",GUILD,SENDER)
        with self.assertRaises(ValueError):
            await points_bot.apply_transfer(GUILD,SENDER,OTHER,25,"test",ACTOR)
        self.assertNotIn(OTHER,await self.balances())
        await points_bot.apply_transfer(GUILD,SENDER,OTHER,20,"test",ACTOR)
        self.assertEqual(await self.balances(),{SENDER:60,RECIPIENT:40,OTHER:20})

    async def test_concurrent_transfers_cannot_overdraw(self):
        results=await asyncio.gather(
            points_bot.apply_transfer(GUILD,SENDER,RECIPIENT,60,"test",ACTOR),
            points_bot.apply_transfer(GUILD,SENDER,OTHER,60,"test",ACTOR),return_exceptions=True)
        self.assertEqual(sum(isinstance(r,ValueError) for r in results),1)
        self.assertEqual(sum(isinstance(r,list) for r in results),1)
        balances=await self.balances()
        self.assertEqual(balances[SENDER],20)
        self.assertEqual(sum(balances.values()),120)
        self.assertEqual(len(await self.transactions()),2)

    async def test_opposing_transfers_lock_in_consistent_order(self):
        await asyncio.gather(points_bot.apply_transfer(GUILD,SENDER,RECIPIENT,10,"test",ACTOR),
                             points_bot.apply_transfer(GUILD,RECIPIENT,SENDER,10,"test",ACTOR))
        self.assertEqual(await self.balances(),{SENDER:80,RECIPIENT:40})
        self.assertEqual(len(await self.transactions()),4)
