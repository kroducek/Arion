import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from src.logic import onboard


class TutorialPanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.message = SimpleNamespace(id=1234, embeds=[], attachments=[])
        self.edit = AsyncMock()
        artwork = patch.object(onboard, "_attach", return_value=None)
        artwork.start()
        self.addCleanup(artwork.stop)

    async def click(self, view, button):
        response = SimpleNamespace(
            edit_message=self.edit,
            defer=AsyncMock(),
            send_message=AsyncMock(),
            is_done=Mock(return_value=False),
        )
        interaction = SimpleNamespace(
            message=self.message,
            user=SimpleNamespace(id=123),
            data={"custom_id": button.custom_id},
            response=response,
            edit_original_response=self.edit,
            followup=SimpleNamespace(send=AsyncMock()),
            extras={},
        )
        if await view.interaction_check(interaction):
            await button.callback(interaction)

    async def race(self, view, first, second):
        editing = asyncio.Event()
        release = asyncio.Event()

        async def delay_edit(**kwargs):
            editing.set()
            await release.wait()

        self.edit.side_effect = delay_edit
        first_click = asyncio.create_task(self.click(view, first))
        try:
            await asyncio.wait_for(editing.wait(), 2)
            second_click = asyncio.create_task(self.click(view, second))
            await asyncio.sleep(0)
        finally:
            release.set()
            await first_click
        await second_click
        self.edit.assert_awaited_once()
        self.edit.side_effect = None
        return self.edit.await_args.kwargs["view"]

    async def test_recap_double_click_advances_one_chapter(self):
        view = onboard.RecapView()
        chapter_two = await self.race(view, view.next_page, view.next_page)
        self.assertEqual(chapter_two.page, 2)

        await self.click(view, view.next_page)
        self.edit.assert_awaited_once()
        await self.click(chapter_two, chapter_two.next_page)
        self.assertEqual(self.edit.await_args.kwargs["view"].page, 3)

    async def test_runar_double_click_advances_one_line_of_dialogue(self):
        view = onboard.RunarMonologueView("aquion")
        button = view.children[0]
        next_view = await self.race(view, button, button)
        self.assertEqual(next_view.page, 1)

        await self.click(next_view, next_view.children[0])
        self.assertEqual(self.edit.await_args.kwargs["view"].page, 2)

    async def test_competing_story_choices_keep_first_reply(self):
        view = onboard.DialogChoiceView(
            [("A", "První odpověď"), ("B", "Druhá odpověď")], onboard.ActSelectionView,
        )
        await self.race(view, *view.children)
        self.assertEqual(self.edit.await_args.kwargs["embed"].description, "První odpověď")

    async def test_retry_after_failed_edit_keeps_next_chapter(self):
        view = onboard.RecapView()
        self.edit.side_effect = RuntimeError("edit failed")
        with self.assertRaisesRegex(RuntimeError, "edit failed"):
            await self.click(view, view.next_page)

        self.edit.side_effect = None
        await self.click(view, view.next_page)
        self.assertEqual(self.edit.await_count, 2)
        self.assertEqual(self.edit.await_args.kwargs["view"].page, 2)

    async def test_listening_opens_act_selection_even_after_equipment_was_granted(self):
        for entered_world in (False, True):
            with self.subTest(entered_world=entered_world):
                view = self.open_saved_character(entered_world)
                await self.click(view, view.listen)
                self.assertIsInstance(self.edit.await_args.kwargs["view"], onboard.ActSelectionView)

    async def test_resume_button_opens_the_saved_checkpoint(self):
        for entered_world, expected_view in (
            (False, onboard.DialogChoiceView), (True, onboard.ArrivalStreetView),
        ):
            with self.subTest(entered_world=entered_world):
                view = self.open_saved_character(entered_world)
                resume = next(button for button in view.children
                              if button.label == "Navázat na uložený postup")
                await self.click(view, resume)
                self.assertIsInstance(self.edit.await_args.kwargs["view"], expected_view)

    async def test_tutorial_modals_submit_through_their_source_view(self):
        cases = (
            (onboard.NameRegistrationModal, onboard.GuildEntranceView("aquion"),
             {"dest_key": "aquion"}),
            (onboard.MotivationModal, onboard.MotivationView("aquion"),
             {"dest_key": "aquion"}),
            (onboard.PortraitModal, onboard.PortraitView("aquion"),
             {"dest_key": "aquion"}),
        )
        interaction = SimpleNamespace()
        for modal_type, source_view, kwargs in cases:
            with self.subTest(modal=modal_type.__name__):
                modal = modal_type(**kwargs, source_view=source_view)
                run_action = AsyncMock()
                source_view.run_action = run_action

                await modal.on_submit(interaction)

                run_action.assert_awaited_once_with(interaction, modal.submit)

    async def test_guild_entrance_passes_its_view_to_name_modal(self):
        view = onboard.GuildEntranceView("aquion")
        response = SimpleNamespace(send_modal=AsyncMock(), defer=AsyncMock())
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=123),
            extras={},
            response=response,
        )
        with patch.object(onboard, "get_active_slot", return_value="1"), \
                patch.object(onboard, "get_char", return_value={"name": "Ada"}):
            await view.children[0].callback(interaction)

        modal = response.send_modal.await_args.args[0]
        self.assertIs(modal.source_view, view)
        self.assertEqual(modal.char_name.default, "Ada")

    def open_saved_character(self, entered_world):
        identity = (123, "1", "character-id")
        profile = {
            "loadout_selected": "bojovnik", "destination": "aquion",
            "tutorial_world_entered": entered_world,
        }
        self.enterContext(patch.object(onboard, "tutorial_identity", return_value=identity))
        self.enterContext(patch.object(onboard, "pkey", return_value="123:1"))
        self.enterContext(patch.object(onboard, "load_json", return_value={"123:1": profile}))
        return onboard.TutorialPartOneView(123)
