"""Route RSVP interactions independently of the dashboard's in-memory view."""
import logging
from datetime import datetime, timezone

import discord

log = logging.getLogger(__name__)


def attendance_buttons(row, counts=None):
    counts = counts or {}
    return [
        discord.ui.Button(label=f"{label} ({counts.get(answer, 0)})", style=style, custom_id=f"scrim:{row['id']}:{answer}")
        for label, answer, style in (
            ("Available", "yes", discord.ButtonStyle.success),
            ("Tentative", "maybe", discord.ButtonStyle.secondary),
            ("Unavailable", "no", discord.ButtonStyle.danger),
        )
    ]


def attendance_row(row, counts=None, details=False, closed=False):
    buttons = [] if closed else attendance_buttons(row, counts)
    if details:
        buttons.append(discord.ui.Button(label="View Details", style=discord.ButtonStyle.primary,
                                         custom_id=f"scrim:{row['id']}:details"))
    return discord.ui.ActionRow(*buttons)


def reminder_view(row, counts):
    view = discord.ui.View(timeout=None)
    for button in attendance_buttons(row, counts):
        view.add_item(button)
    return view


def register_rsvp_handler(bot, lock, event, refresh, show_details=None, refresh_private=None):
    async def handle_rsvp(interaction):
        if interaction.type != discord.InteractionType.component:
            return
        data = interaction.data or {}
        if data.get("component_type") != discord.ComponentType.button.value:
            return
        custom_id = data.get("custom_id", "")
        parts = custom_id.split(":") if isinstance(custom_id, str) else []
        if (len(parts) != 3 or parts[0] != "scrim" or not parts[1].isascii()
                or not parts[1].isdigit() or len(parts[1]) > 19 or parts[2] not in {"yes", "maybe", "no", "details"}):
            return
        eid, answer = int(parts[1]), parts[2]
        if not 0 < eid <= 2**63 - 1 or interaction.guild_id is None or interaction.guild is None:
            return
        if answer == "details":
            if show_details is not None:
                await show_details(interaction, eid)
            return
        # Acknowledge immediately, before the lock, SQL or message uploads.
        message = getattr(interaction, 'message', None)
        private = bool(refresh_private and getattr(getattr(message, 'flags', None), 'ephemeral', False))
        # A deferred message update lets us edit the clicked ephemeral card via
        # this interaction's webhook; public buttons use an ephemeral acknowledgement.
        await interaction.response.defer(ephemeral=True, thinking=not private)
        saved = False
        try:
            async with lock(interaction.guild_id):
                current = await event(interaction.guild_id, eid)
                if not current or current["status"] != "confirmed" or current["starts_at"] <= datetime.now(timezone.utc):
                    await interaction.followup.send("Attendance is closed.", ephemeral=True)
                    return
                await bot.pool.execute("""INSERT INTO scrim_rsvp VALUES($1,$2,$3)
                    ON CONFLICT(event_id,user_id) DO UPDATE SET answer=$3""", eid, interaction.user.id, answer)
                saved = True
                try:
                    await refresh(interaction.guild)
                finally:
                    if private:
                        await refresh_private(interaction, current)
        except Exception:
            log.exception("RSVP %s failed for event %s (saved=%s)", interaction.id, eid, saved)
            message = ("Attendance saved; dashboard refresh failed. Ask an admin to run /scrim refresh."
                       if saved else "Could not save attendance. Please try again.")
            await interaction.followup.send(message, ephemeral=True)
            return
        await interaction.followup.send("Attendance updated.", ephemeral=True)

    bot.add_listener(handle_rsvp, "on_interaction")
