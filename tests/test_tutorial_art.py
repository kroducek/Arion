import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import discord

from src.logic import onboard


class TutorialArtworkTests(unittest.IsolatedAsyncioTestCase):
    def make_interaction(self):
        interaction = Mock()
        interaction.user.id = 123
        interaction.message = SimpleNamespace(embeds=[], attachments=[])
        interaction.response.defer = AsyncMock()
        interaction.response.edit_message = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        return interaction

    async def test_new_artwork_is_acknowledged_before_upload(self):
        interaction = self.make_interaction()
        image = discord.File(io.BytesIO(b"poster"), filename="poster.png")
        self.addCleanup(image.close)
        embed = discord.Embed(title="Kapitola II")
        kwargs = dict(embed=embed, attachments=[image], view=None)
        await onboard._edit_tutorial_panel(interaction, **kwargs)

        self.assertEqual(interaction.mock_calls, [
            call.response.defer(), call.edit_original_response(**kwargs),
        ])

    async def test_text_with_a_retained_poster_uses_the_same_message(self):
        interaction = self.make_interaction()
        poster = discord.Embed().set_image(url="attachment://previous.png")
        attachment = SimpleNamespace(filename="previous.png")
        interaction.message.embeds = [poster, discord.Embed(title="Předchozí stránka")]
        interaction.message.attachments = [attachment]
        text = discord.Embed(title="Další stránka")

        await onboard._edit_tutorial_panel(interaction, embed=text, view=None)

        interaction.response.defer.assert_not_awaited()
        updated = interaction.response.edit_message.await_args.kwargs
        self.assertIs(updated["embeds"][1], text)
        self.assertEqual(updated["attachments"], [attachment])

    async def test_start_from_public_button_and_from_character_command(self):
        for deferred in (False, True):
            with self.subTest(deferred=deferred):
                interaction = self.make_interaction()
                identity = (123, "1", "character-id")
                with patch.object(onboard, "tutorial_identity", return_value=identity):
                    await onboard.send_tutorial_start(interaction, deferred=deferred, notice="Úvod")
                if deferred:
                    interaction.response.defer.assert_not_awaited()
                else:
                    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
                update = interaction.edit_original_response.await_args.kwargs
                self.addCleanup(update["attachments"][0].close)
                self.assertEqual(update["content"], "Úvod")
                self.assertEqual(update["view"].identity, identity)
                self.assertEqual(len(update["embeds"]), 2)
                self.assertEqual(update["embeds"][0].image.url, "attachment://" + update["attachments"][0].filename)
