import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from src.logic import onboard


def interaction():
    return SimpleNamespace(
        user=SimpleNamespace(id=42), channel_id=100,
        response=AsyncMock(), edit_original_response=AsyncMock(), followup=AsyncMock(),
    )


class TutorialRollTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.first = (42, "1", "first")
        self.second = (42, "2", "second")
        self.identity = self.enterContext(patch.object(onboard, "tutorial_identity", return_value=self.first))
        self.enterContext(patch.dict(onboard._pending_tutorial_rolls, clear=True))
        self.edit = self.enterContext(patch.object(onboard, "_edit_tutorial_panel", new_callable=AsyncMock))

    def register(self, check):
        source = interaction()
        outcome = Mock(return_value=(discord.Embed(), object()))
        onboard._wait_for_tutorial_roll(source, check=check, outcome=outcome, poster=None)
        return source, outcome

    async def test_two_characters_in_same_channel_keep_their_own_checks(self):
        first_panel, first_outcome = self.register("DEX")
        self.identity.return_value = self.second
        second_panel, second_outcome = self.register("WIS")
        self.assertFalse(await onboard.route_tutorial_roll(interaction(), "1d20", ["DEX"]))
        self.assertTrue(await onboard.route_tutorial_roll(interaction(), "1d20", ["WIS"]))
        self.assertIs(self.edit.await_args.args[0], second_panel)
        first_outcome.assert_not_called()
        second_outcome.assert_called_once()
        self.identity.return_value = self.first
        self.assertTrue(await onboard.route_tutorial_roll(interaction(), "1d20", ["DEX"]))
        self.assertIs(self.edit.await_args.args[0], first_panel)
        first_outcome.assert_called_once()

    async def test_result_can_be_delivered_again_when_both_discord_edits_fail(self):
        _, outcome = self.register("WIS")
        error = discord.HTTPException(SimpleNamespace(status=500, reason="test"), "test")
        self.edit.side_effect = error
        failed = interaction()
        failed.edit_original_response.side_effect = error
        retry = interaction()
        with patch("src.logic.dice.roll_expr", return_value=SimpleNamespace(total=14)) as roll:
            self.assertTrue(await onboard.route_tutorial_roll(failed, "1d20", ["WIS"]))
            failed.followup.send.assert_awaited_once()
            self.assertTrue(await onboard.route_tutorial_roll(retry, "1d20", ["WIS"]))
            retry.edit_original_response.assert_awaited_once()
            self.assertFalse(await onboard.route_tutorial_roll(interaction(), "1d20", ["WIS"]))
        roll.assert_called_once()
        outcome.assert_called_with(14, True, self.first)

    async def test_concurrent_roll_does_not_advance_the_same_panel_twice(self):
        _, outcome = self.register("DEX")
        started = asyncio.Event()
        resume = asyncio.Event()

        async def wait_for_discord(**kwargs):
            started.set()
            await resume.wait()

        first = interaction()
        first.response.defer.side_effect = wait_for_discord
        task = asyncio.create_task(onboard.route_tutorial_roll(first, "1d20", ["DEX"]))
        try:
            await asyncio.wait_for(started.wait(), 1)
            second = interaction()
            self.assertTrue(await onboard.route_tutorial_roll(second, "1d20", ["DEX"]))
            second.response.send_message.assert_awaited_once()
        finally:
            resume.set()
            await task
        outcome.assert_called_once()
        self.edit.assert_awaited_once()
