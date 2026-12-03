"""Protocol verification without requiring Home Assistant on the test host."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

spec = importlib.util.spec_from_file_location("zero_client", Path(__file__).parents[1] / "custom_components/assistant_zero/client.py")
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)
JOB = "00000000-0000-4000-8000-000000000001"


class VoiceBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_selected_assistant_is_sent_once(self):
        request = AsyncMock(side_effect=[{"jobId": JOB}, {"status": "done", "output": "Helper reply"}])
        self.assertEqual(await client.converse(request, "Hi", "assist_satellite.test", assistant_id="helper"), "Helper reply")
        self.assertEqual(request.call_args_list[0].args[2]["assistant_id"], "helper")
        self.assertEqual([call.args[0] for call in request.call_args_list], ["POST", "GET"])

    async def test_submit_once_then_poll(self):
        request = AsyncMock(side_effect=[{"jobId": JOB}, {"status": "pending"}, {"status": "running"}, {"status": "done", "output": "Hello"}])
        with patch.object(client.asyncio, "sleep", new=AsyncMock()):
            self.assertEqual(await client.converse(request, "Hi", "assist_satellite.test"), "Hello")
        self.assertEqual([c.args[0] for c in request.call_args_list], ["POST", "GET", "GET", "GET"])
        self.assertEqual(request.call_args_list[0].args[2]["satellite_id"], "assist_satellite.test")

    async def test_long_poll_has_no_client_side_delay(self):
        request = AsyncMock(side_effect=[
            {"jobId": JOB},
            {"status": "running", "long_poll": True},
            {"status": "done", "output": "Hello", "long_poll": True},
        ])
        with patch.object(client.asyncio, "sleep", new=AsyncMock()) as sleep:
            self.assertEqual(await client.converse(request, "Hi", "assist_satellite.test"), "Hello")
            sleep.assert_not_awaited()

    async def test_user_identity_is_preserved_for_submission_and_result(self):
        user_id = "a" * 32
        request = AsyncMock(side_effect=[{"jobId": JOB}, {"status": "done", "output": "Personal reply"}])
        self.assertEqual(await client.converse(request, "Hi", "assist_satellite.test", ha_user_id=user_id), "Personal reply")
        self.assertEqual(request.call_args_list[0].args[2]["ha_user_id"], user_id)
        self.assertEqual(request.call_args_list[1].args[1], "/v1/voice/turns/" + JOB + "?wait_ms=10000&ha_user_id=" + user_id)

    async def test_origin_is_sent_only_when_known(self):
        origin = {"device": "Bedroom panel", "area": "Bedroom", "entities": ["select.bedroom_panel_show_entity"]}
        request = AsyncMock(side_effect=[{"jobId": JOB}, {"status": "done", "output": "Shown"}])
        await client.converse(request, "Show the lamp", "assist_satellite.test", origin=origin)
        self.assertEqual(request.call_args_list[0].args[2]["origin"], origin)
        request = AsyncMock(side_effect=[{"jobId": JOB}, {"status": "done", "output": "Hi"}])
        await client.converse(request, "Hi", "assist_satellite.test")
        self.assertNotIn("origin", request.call_args_list[0].args[2])

    async def test_uncertain_submission_is_not_retried(self):
        request = AsyncMock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            await client.converse(request, "Action", "assist_satellite.test")
        self.assertEqual(request.await_count, 1)

    async def test_failed_turn_is_not_replayed(self):
        request = AsyncMock(side_effect=[{"jobId": JOB}, {"status": "failed"}])
        with self.assertRaises(client.BridgeError):
            await client.converse(request, "Action", "assist_satellite.test")
        self.assertEqual(request.await_count, 2)

    async def test_poll_timeout_does_not_resubmit(self):
        request = AsyncMock(side_effect=[{"jobId": JOB}] + [{"status": "running"}] * 10)
        with self.assertRaises(TimeoutError):
            await client.converse(request, "Action", "assist_satellite.test", timeout=0.02)
        self.assertEqual(request.await_count, 2)

    async def test_authenticated_user_needs_no_satellite(self):
        request = AsyncMock(side_effect=[{"jobId": JOB}, {"status": "done", "output": "Personal reply"}])
        self.assertEqual(await client.converse(request, "Hi", ha_user_id="a" * 32), "Personal reply")
        self.assertNotIn("satellite_id", request.call_args_list[0].args[2])
        self.assertEqual(request.call_args_list[0].args[2]["ha_user_id"], "a" * 32)

    async def test_converse_turn_reads_continue_conversation_flag(self):
        for payload, expected in [
            ({"status": "done", "output": "¿Cómo estás?", "continue_conversation": True}, True),
            ({"status": "done", "output": "¿Cómo estás?", "continueConversation": True}, True),
            ({"status": "done", "output": "Listo.", "continue_conversation": False}, False),
            ({"status": "done", "output": "Listo."}, False),
        ]:
            request = AsyncMock(side_effect=[{"jobId": JOB}, payload])
            turn = await client.converse_turn(request, "Hola", "assist_satellite.test")
            self.assertEqual(turn.output, payload["output"])
            self.assertEqual(turn.continue_conversation, expected)
