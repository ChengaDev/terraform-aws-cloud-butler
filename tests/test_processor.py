"""Unit tests for lambda/processor.py.

All AWS calls (boto3 clients, SSM, Bedrock) are mocked — these tests never
touch a real AWS account and need no credentials.

Run with: python3 -m unittest discover -s tests -v
"""
import json
import datetime
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lambda"))

os.environ.setdefault("BEDROCK_HARNESS_ARN", "arn:aws:bedrock-agentcore:us-east-1:111111111111:harness/test")
os.environ.setdefault("WHATSAPP_TOKEN_PARAM", "/test/token")
os.environ.setdefault("PHONE_NUMBER_ID_PARAM", "/test/phone")
os.environ.setdefault("ALLOWED_PHONE_NUMBERS", "111,222")

with patch("boto3.client"):
    import processor


def batched_payload(messages):
    return {"entry": [{"changes": [{"value": {"messages": messages}}]}]}


class ExtractMessagesTests(unittest.TestCase):
    def test_extracts_all_text_messages_in_order(self):
        payload = batched_payload(
            [
                {"type": "text", "from": "111", "text": {"body": "first"}},
                {"type": "text", "from": "111", "text": {"body": "second"}},
            ]
        )
        self.assertEqual(
            processor._extract_messages(payload),
            [("111", "first"), ("111", "second")],
        )

    def test_extracts_messages_from_different_senders(self):
        payload = batched_payload(
            [
                {"type": "text", "from": "111", "text": {"body": "hi"}},
                {"type": "text", "from": "222", "text": {"body": "hey"}},
            ]
        )
        self.assertEqual(
            processor._extract_messages(payload),
            [("111", "hi"), ("222", "hey")],
        )

    def test_status_receipt_yields_no_messages(self):
        payload = {"entry": [{"changes": [{"value": {"statuses": [{"status": "delivered"}]}}]}]}
        self.assertEqual(processor._extract_messages(payload), [])

    def test_non_text_message_skipped(self):
        payload = batched_payload([{"type": "image", "from": "111", "image": {}}])
        self.assertEqual(processor._extract_messages(payload), [])

    def test_malformed_payload_does_not_raise(self):
        self.assertEqual(processor._extract_messages({"entry": "not-a-list-of-dicts"}), [])


class SessionIdTests(unittest.TestCase):
    def test_deterministic_and_long_enough(self):
        # runtimeSessionId must be 33-100 characters (AWS constraint); a
        # bare phone number is far too short.
        session_id = processor._session_id_for("15551234567")
        self.assertGreaterEqual(len(session_id), 33)
        self.assertEqual(session_id, processor._session_id_for("15551234567"))

    def test_different_senders_get_different_sessions(self):
        self.assertNotEqual(
            processor._session_id_for("111"),
            processor._session_id_for("222"),
        )


def text_stream(text):
    return [{"messageStart": {}}, {"contentBlockDelta": {"delta": {"text": text}}}, {"messageStop": {"stopReason": "end_turn"}}]


def tool_use_stream(tool_use_id, name, input_dict):
    return [
        {"messageStart": {}},
        {"contentBlockStart": {"start": {"toolUse": {"toolUseId": tool_use_id, "name": name}}}},
        {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(input_dict)}}}},
        {"contentBlockStop": {}},
        {"messageStop": {"stopReason": "tool_use"}},
    ]


class InvokeHarnessTests(unittest.TestCase):
    def test_calls_invoke_harness_with_expected_shape(self):
        messages = [{"role": "user", "content": [{"text": "hi there"}]}]
        with patch.object(
            processor.bedrock_agentcore, "invoke_harness", return_value={"stream": text_stream("Hello!")}
        ) as mock_call:
            result = processor._invoke_harness("111", messages)

        self.assertEqual(result, {"text": "Hello!", "tool_uses": [], "stop_reason": "end_turn"})
        kwargs = mock_call.call_args.kwargs
        self.assertEqual(kwargs["harnessArn"], processor.BEDROCK_HARNESS_ARN)
        self.assertEqual(kwargs["actorId"], "111")
        self.assertEqual(kwargs["runtimeSessionId"], processor._session_id_for("111"))
        self.assertEqual(kwargs["messages"], messages)

    def test_events_without_content_delta_are_ignored(self):
        stream = [{"messageStart": {}}, {"metadata": {"usage": {}}}]
        with patch.object(processor.bedrock_agentcore, "invoke_harness", return_value={"stream": stream}):
            result = processor._invoke_harness("111", [])
        self.assertEqual(result, {"text": "", "tool_uses": [], "stop_reason": None})

    def test_parses_a_tool_use_request(self):
        stream = tool_use_stream("t1", "add_numbers", {"a": 1, "b": 2})
        with patch.object(processor.bedrock_agentcore, "invoke_harness", return_value={"stream": stream}):
            result = processor._invoke_harness("111", [])

        self.assertEqual(result["stop_reason"], "tool_use")
        self.assertEqual(
            result["tool_uses"], [{"toolUseId": "t1", "name": "add_numbers", "input": {"a": 1, "b": 2}}]
        )


def _text_events(text):
    return [{"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": chunk}}} for chunk in text.split("|")]


def server_side_search_stream(lead_in, answer):
    """A stream shaped like a real harness response in which the model calls
    the web search gateway tool, which the harness executes itself (event
    shapes captured from a live invocation)."""
    return [
        {"messageStart": {"role": "assistant"}},
        *_text_events(lead_in),
        {"contentBlockStart": {"contentBlockIndex": 1, "start": {"toolUse": {"toolUseId": "ws1", "name": "web-search___WebSearch", "type": "tool_use"}}}},
        {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"toolUse": {"input": '{"query": "weather"}'}}}},
        {"contentBlockStop": {"contentBlockIndex": 1}},
        {"messageStop": {"stopReason": "tool_use"}},
        {"messageStart": {"role": "user"}},
        {"contentBlockStart": {"contentBlockIndex": 0, "start": {"toolResult": {"toolUseId": "ws1", "status": "success"}}}},
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"toolResult": [{"text": '{"results": []}'}]}}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "tool_result"}},
        {"messageStart": {"role": "assistant"}},
        *_text_events(answer),
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "end_turn"}},
    ]


class ServerSideToolStreamTests(unittest.TestCase):
    def _parse(self, stream):
        with patch.object(processor.bedrock_agentcore, "invoke_harness", return_value={"stream": stream}):
            return processor._invoke_harness("111", [])

    def test_reply_is_only_the_last_assistant_message(self):
        result = self._parse(server_side_search_stream("Let me |search.", "Rain |tomorrow."))
        self.assertEqual(result["text"], "Rain tomorrow.")
        self.assertEqual(result["stop_reason"], "end_turn")

    def test_server_executed_tool_call_is_not_returned_for_execution(self):
        result = self._parse(server_side_search_stream("Let me search.", "Rain tomorrow."))
        self.assertEqual(result["tool_uses"], [])

    def test_stream_ending_after_a_tool_result_returns_no_lead_in_and_no_tool_call(self):
        # e.g. max_iterations reached right after the search ran.
        stream = server_side_search_stream("Let me search.", "unused")[:11]
        result = self._parse(stream)
        self.assertEqual(result["text"], "")
        self.assertEqual(result["tool_uses"], [])

    def test_run_conversation_returns_the_final_answer_without_executing_anything(self):
        stream = server_side_search_stream("Let me search.", "Rain tomorrow.")
        with patch.object(processor.bedrock_agentcore, "invoke_harness", return_value={"stream": stream}), patch.object(
            processor, "_execute_tool_call"
        ) as mock_execute, patch.object(processor, "_now", return_value=FIXED_NOW):
            self.assertEqual(processor._run_conversation("111", "weather?"), "Rain tomorrow.")
        mock_execute.assert_not_called()

    def test_inline_tool_call_after_a_server_side_search_is_still_returned(self):
        stream = server_side_search_stream("Searching.", "Adding.")[:-2] + [
            {"contentBlockStart": {"contentBlockIndex": 1, "start": {"toolUse": {"toolUseId": "t2", "name": "add_numbers"}}}},
            {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"toolUse": {"input": '{"a": 1, "b": 2}'}}}},
            {"contentBlockStop": {"contentBlockIndex": 1}},
            {"messageStop": {"stopReason": "tool_use"}},
        ]
        result = self._parse(stream)
        self.assertEqual(result["stop_reason"], "tool_use")
        self.assertEqual([tu["name"] for tu in result["tool_uses"]], ["add_numbers"])
        self.assertEqual(result["tool_uses"][0]["input"], {"a": 1, "b": 2})


class ExecuteToolCallTests(unittest.TestCase):
    def test_invokes_the_registered_handler_synchronously_and_wraps_the_result(self):
        tool_use = {"toolUseId": "t1", "name": "add_numbers", "input": {"a": 1, "b": 2}}
        fake_payload = MagicMock()
        fake_payload.read.return_value = json.dumps({"sum": 3}).encode("utf-8")

        with patch.object(processor, "INLINE_FUNCTION_HANDLERS", {"add_numbers": "arn:aws:lambda:fn"}), patch.object(
            processor.lambda_client, "invoke", return_value={"Payload": fake_payload}
        ) as mock_invoke:
            result = processor._execute_tool_call(tool_use)

        mock_invoke.assert_called_once_with(
            FunctionName="arn:aws:lambda:fn",
            InvocationType="RequestResponse",
            Payload=json.dumps({"a": 1, "b": 2}).encode("utf-8"),
        )
        self.assertEqual(
            result, {"toolResult": {"toolUseId": "t1", "content": [{"json": {"sum": 3}}], "status": "success"}}
        )

    def test_unregistered_tool_name_returns_an_error_result_without_invoking_lambda(self):
        tool_use = {"toolUseId": "t1", "name": "unknown_tool", "input": {}}
        with patch.object(processor, "INLINE_FUNCTION_HANDLERS", {}), patch.object(
            processor.lambda_client, "invoke"
        ) as mock_invoke:
            result = processor._execute_tool_call(tool_use)

        mock_invoke.assert_not_called()
        self.assertEqual(result["toolResult"]["status"], "error")

    def test_lambda_function_error_returns_an_error_result(self):
        tool_use = {"toolUseId": "t1", "name": "add_numbers", "input": {}}
        fake_payload = MagicMock()
        fake_payload.read.return_value = json.dumps({"errorMessage": "boom"}).encode("utf-8")

        with patch.object(processor, "INLINE_FUNCTION_HANDLERS", {"add_numbers": "arn:aws:lambda:fn"}), patch.object(
            processor.lambda_client,
            "invoke",
            return_value={"Payload": fake_payload, "FunctionError": "Unhandled"},
        ):
            result = processor._execute_tool_call(tool_use)

        self.assertEqual(result["toolResult"]["status"], "error")


# A fixed local time just after midnight in Israel (still the previous day
# in UTC) -- the case that motivated the configurable time zone.
FIXED_NOW = datetime.datetime(2026, 12, 6, 0, 54, tzinfo=datetime.timezone(datetime.timedelta(hours=2)))
FIXED_PREFIX = "[Current time (Asia/Jerusalem): 2026-12-06 00:54, Sunday]\n"


def pin_time(test_case):
    """Pin processor's clock and time zone label to FIXED_NOW."""
    for patcher in (
        patch.object(processor, "_now", return_value=FIXED_NOW),
        patch.object(processor, "_TZ_LABEL", "Asia/Jerusalem"),
    ):
        patcher.start()
        test_case.addCleanup(patcher.stop)


class DateContextTests(unittest.TestCase):
    def test_prefixes_message_with_local_date_time_and_weekday(self):
        pin_time(self)
        self.assertEqual(processor._with_date_context("what's new?"), FIXED_PREFIX + "what's new?")

    def test_system_prompt_note_describes_the_same_prefix(self):
        # prompts/date_context.md (always appended to the system prompt by
        # main.tf) tells the model what this line is and not to repeat it.
        # If the prefix format changes here, that note must change with it.
        pin_time(self)
        note_path = os.path.join(os.path.dirname(__file__), "..", "prompts", "date_context.md")
        with open(note_path, encoding="utf-8") as f:
            note = f.read()
        prefix_line = processor._with_date_context("x").split("\n")[0]
        self.assertIn(prefix_line, note)

    def test_resolves_a_known_time_zone(self):
        tz, label = processor._resolve_timezone("Asia/Jerusalem")
        self.assertEqual(label, "Asia/Jerusalem")
        # Israel is UTC+2 in December: 22:54 UTC is already the next day.
        utc = datetime.datetime(2026, 12, 5, 22, 54, tzinfo=datetime.timezone.utc)
        self.assertEqual(utc.astimezone(tz).strftime("%Y-%m-%d %H:%M"), "2026-12-06 00:54")

    def test_unknown_time_zone_falls_back_to_labelled_utc(self):
        with self.assertLogs(processor.logger, level="WARNING"):
            tz, label = processor._resolve_timezone("Not/A_Zone")
        self.assertEqual((tz, label), (datetime.timezone.utc, "UTC"))

    def test_utc_needs_no_time_zone_database(self):
        with patch.object(processor.zoneinfo, "ZoneInfo", side_effect=AssertionError("must not be called")):
            self.assertEqual(processor._resolve_timezone("UTC"), (datetime.timezone.utc, "UTC"))

    def test_missing_time_zone_database_falls_back_to_labelled_utc(self):
        with patch.object(processor.zoneinfo, "ZoneInfo", side_effect=processor.zoneinfo.ZoneInfoNotFoundError("no tzdata")):
            with self.assertLogs(processor.logger, level="WARNING"):
                self.assertEqual(processor._resolve_timezone("Asia/Jerusalem"), (datetime.timezone.utc, "UTC"))


class RunConversationTests(unittest.TestCase):
    def setUp(self):
        # Pin the date so the expected first user message is deterministic.
        pin_time(self)

    def test_returns_text_directly_when_no_tool_use(self):
        with patch.object(
            processor, "_invoke_harness", return_value={"text": "hi!", "tool_uses": [], "stop_reason": "end_turn"}
        ) as mock_invoke:
            result = processor._run_conversation("111", "hello")

        self.assertEqual(result, "hi!")
        mock_invoke.assert_called_once_with(
            "111", [{"role": "user", "content": [{"text": FIXED_PREFIX + "hello"}]}]
        )

    def test_executes_a_tool_call_and_resumes_with_the_result(self):
        tool_use = {"toolUseId": "t1", "name": "add_numbers", "input": {"a": 1, "b": 2}}
        first = {"text": "", "tool_uses": [tool_use], "stop_reason": "tool_use"}
        second = {"text": "The sum is 3.", "tool_uses": [], "stop_reason": "end_turn"}
        tool_result = {"toolResult": {"toolUseId": "t1", "content": [{"json": {"sum": 3}}], "status": "success"}}

        with patch.object(processor, "_invoke_harness", side_effect=[first, second]) as mock_invoke, patch.object(
            processor, "_execute_tool_call", return_value=tool_result
        ) as mock_execute:
            result = processor._run_conversation("111", "what's 1 + 2?")

        self.assertEqual(result, "The sum is 3.")
        mock_execute.assert_called_once_with(tool_use)

        second_call_messages = mock_invoke.call_args_list[1].args[1]
        self.assertEqual(
            second_call_messages,
            [
                {"role": "user", "content": [{"text": FIXED_PREFIX + "what's 1 + 2?"}]},
                {
                    "role": "assistant",
                    "content": [{"toolUse": {"toolUseId": "t1", "name": "add_numbers", "input": {"a": 1, "b": 2}}}],
                },
                {"role": "user", "content": [tool_result]},
            ],
        )

    def test_gives_up_after_max_tool_iterations(self):
        looping = {"text": "", "tool_uses": [{"toolUseId": "t1", "name": "x", "input": {}}], "stop_reason": "tool_use"}
        with patch.object(processor, "_invoke_harness", return_value=looping) as mock_invoke, patch.object(
            processor, "_execute_tool_call", return_value={"toolResult": {}}
        ):
            result = processor._run_conversation("111", "loop forever")

        self.assertEqual(mock_invoke.call_count, processor.MAX_TOOL_ITERATIONS)
        self.assertIn("stuck", result.lower())


class HandlerLoopTests(unittest.TestCase):
    def test_all_messages_in_batch_get_replies(self):
        payload = batched_payload(
            [
                {"type": "text", "from": "111", "text": {"body": "what's on my calendar today?"}},
                {"type": "text", "from": "111", "text": {"body": "and tomorrow?"}},
            ]
        )
        with patch.object(
            processor, "_run_conversation", side_effect=["today's plan", "tomorrow's plan"]
        ) as mock_invoke, patch.object(processor, "_send_whatsapp_message") as mock_send:
            processor.handler(payload, None)

        self.assertEqual(mock_invoke.call_count, 2)
        mock_send.assert_any_call("111", "today's plan")
        mock_send.assert_any_call("111", "tomorrow's plan")

    def test_one_failing_message_does_not_block_the_others(self):
        payload = batched_payload(
            [
                {"type": "text", "from": "111", "text": {"body": "boom"}},
                {"type": "text", "from": "111", "text": {"body": "ok"}},
            ]
        )
        # Simulate a bug/edge case surfacing as a raw exception from the
        # per-message handler (not just a caught Bedrock error) and confirm
        # the second message still gets processed.
        with patch.object(
            processor, "_handle_one_message", side_effect=[RuntimeError("boom"), None]
        ) as mock_handle:
            processor.handler(payload, None)

        self.assertEqual(mock_handle.call_count, 2)

    def test_non_allowlisted_sender_is_dropped_but_others_proceed(self):
        payload = batched_payload(
            [
                {"type": "text", "from": "999", "text": {"body": "spam"}},
                {"type": "text", "from": "111", "text": {"body": "hi"}},
            ]
        )
        with patch.object(processor, "_run_conversation", return_value="hello") as mock_invoke, patch.object(
            processor, "_send_whatsapp_message"
        ) as mock_send:
            processor.handler(payload, None)

        mock_invoke.assert_called_once_with("111", "hi")
        mock_send.assert_called_once_with("111", "hello")

    def test_empty_allowed_numbers_does_not_silently_allow_everyone(self):
        # Fail-closed guard: an empty allow-list must drop everyone, never
        # become an "allow all" mode.
        with patch.object(processor, "ALLOWED_PHONE_NUMBERS", set()):
            payload = batched_payload([{"type": "text", "from": "999", "text": {"body": "hi"}}])
            with patch.object(processor, "_run_conversation") as mock_invoke:
                processor.handler(payload, None)
            mock_invoke.assert_not_called()

    def test_no_messages_is_a_silent_noop(self):
        payload = {"entry": [{"changes": [{"value": {"statuses": [{"status": "read"}]}}]}]}
        with patch.object(processor, "_run_conversation") as mock_invoke, patch.object(
            processor, "_send_whatsapp_message"
        ) as mock_send:
            processor.handler(payload, None)
        mock_invoke.assert_not_called()
        mock_send.assert_not_called()

    def test_bedrock_failure_still_sends_a_fallback_reply(self):
        payload = batched_payload([{"type": "text", "from": "111", "text": {"body": "hi"}}])
        with patch.object(processor, "_run_conversation", side_effect=RuntimeError("boom")), patch.object(
            processor, "_send_whatsapp_message"
        ) as mock_send:
            processor.handler(payload, None)
        mock_send.assert_called_once()
        self.assertIn("error", mock_send.call_args.args[1].lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
