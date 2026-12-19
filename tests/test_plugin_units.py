"""OpenCode 会话头注入插件的离线单元测试。

只覆盖纯逻辑（端点识别、种子提取、哈希、线格式转换），
不依赖 MaiBot 宿主，可直接用标准库运行：

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import base64
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from openai_wire import (  # noqa: E402
    KNOWN_ITEM_SCHEMA_VERSION,
    build_chat_messages,
    build_chat_tools,
    build_embedding_result,
    build_output_items,
    build_responses_input,
    build_responses_text_config,
    build_responses_tools,
    build_response_format,
    build_tool_calls,
    build_usage,
    parse_embedding_output,
    parse_responses_output,
    parse_tool_arguments,
)
from openai_transport import (  # noqa: E402
    EMBEDDINGS_PATH,
    INFERENCE_OPENAI_FAMILY,
    TransportSettings,
    describe_network_error,
    build_request_timeout,
    resolve_inference_endpoint,
    resolve_read_timeout,
)
from session_identity import (  # noqa: E402
    SessionSeedStore,
    derive_session_token,
    extract_host,
    extract_session_seed,
    is_opencode_endpoint,
    normalize_headers,
    preview_seed,
    strip_session_prefix,
)


class EndpointMatchTests(unittest.TestCase):
    """端点识别。"""

    def test_matches_opencode_domains(self) -> None:
        for url in (
            "https://opencode.ai/zen/v1",
            "https://opencode.ai",
            "https://zen.opencode.ai/v1",
            "https://api.opencode.ai/zen/go/v1",
            "opencode.ai/zen/v1",
        ):
            with self.subTest(url=url):
                self.assertTrue(is_opencode_endpoint(url))

    def test_ignores_other_providers(self) -> None:
        for url in (
            "https://api.deepseek.com/v1",
            "https://api.openai.com/v1",
            "https://opencode.ai.evil.example/v1",
            "https://notopencode.ai/v1",
            "",
        ):
            with self.subTest(url=url):
                self.assertFalse(is_opencode_endpoint(url))

    def test_extra_prefix_support(self) -> None:
        self.assertTrue(
            is_opencode_endpoint(
                "https://gw.example.com/opencode/v1",
                extra_base_url_prefixes=["https://gw.example.com/opencode"],
            )
        )
        self.assertFalse(
            is_opencode_endpoint(
                "https://gw.example.com/other/v1",
                extra_base_url_prefixes=["https://gw.example.com/opencode"],
            )
        )

    def test_extract_host(self) -> None:
        self.assertEqual(extract_host("https://opencode.ai/zen/v1"), "opencode.ai")
        self.assertEqual(extract_host("opencode.ai/zen"), "opencode.ai")
        self.assertEqual(extract_host(""), "")


class SessionSeedTests(unittest.TestCase):
    """会话种子提取。"""

    def test_priority_follows_candidate_order(self) -> None:
        seed = extract_session_seed([{"Session-Id": "abc", "X-Opencode-Session": "xyz"}])
        self.assertIsNotNone(seed)
        assert seed is not None
        self.assertEqual(seed.value, "xyz")
        self.assertIn("x-opencode-session", seed.source)

    def test_source_order_breaks_ties(self) -> None:
        seed = extract_session_seed([{"session-id": "first"}, {"session-id": "second"}])
        assert seed is not None
        self.assertEqual(seed.value, "first")

    def test_prefix_is_stripped(self) -> None:
        seed = extract_session_seed([{"session-id": "session-6f1c9a"}])
        assert seed is not None
        self.assertEqual(seed.value, "6f1c9a")
        self.assertEqual(strip_session_prefix("sess_42"), "42")
        self.assertEqual(strip_session_prefix("plain"), "plain")

    def test_no_candidates(self) -> None:
        self.assertIsNone(extract_session_seed([{"authorization": "Bearer x"}]))

    def test_header_normalization(self) -> None:
        self.assertEqual(normalize_headers({" Session-Id ": " 7 "}), {"session-id": "7"})
        self.assertEqual(normalize_headers(None), {})
        self.assertEqual(normalize_headers({"X-Empty": "   "}), {})


class TokenTests(unittest.TestCase):
    """令牌派生。"""

    def test_stable_and_truncated(self) -> None:
        first = derive_session_token("abc", length=8)
        second = derive_session_token("abc", length=8)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 8)
        self.assertTrue(first.isalnum())

    def test_prefix_stripping_keeps_token_stable(self) -> None:
        with_prefix = extract_session_seed([{"session-id": "session-abc"}])
        plain = extract_session_seed([{"session-id": "abc"}])
        assert with_prefix is not None and plain is not None
        self.assertEqual(
            derive_session_token(with_prefix.value),
            derive_session_token(plain.value),
        )

    def test_length_and_alphabet(self) -> None:
        token = derive_session_token("abc", length=16, alphabet="urlsafe")
        self.assertEqual(len(token), 16)
        self.assertTrue(all(char.isalnum() or char in "-_" for char in token))

    def test_length_is_clamped(self) -> None:
        self.assertEqual(len(derive_session_token("abc", length=999)), 32)
        self.assertEqual(len(derive_session_token("abc", length=0)), 4)

    def test_salt_changes_token(self) -> None:
        self.assertNotEqual(
            derive_session_token("abc", salt="a"),
            derive_session_token("abc", salt="b"),
        )

    def test_seed_never_leaks(self) -> None:
        seed = "session-0123456789abcdef"
        token = derive_session_token(seed)
        self.assertNotIn("0123456789abcdef", token)

    def test_empty_seed_rejected(self) -> None:
        with self.assertRaises(ValueError):
            derive_session_token("   ")


class WireTests(unittest.TestCase):
    """Context Item ↔ OpenAI 线格式。"""

    @staticmethod
    def _item(item_type: str, **extra: object) -> dict:
        return {"item_type": item_type, "meta": {"item_id": "i", "timestamp": "t"}, **extra}

    def test_basic_conversation(self) -> None:
        items = [
            self._item("SystemMessageItem", parts=[{"type": "text", "text": "你是猫娘"}]),
            self._item("UserMessageItem", parts=[{"type": "text", "text": "在吗"}]),
            self._item("AssistantMessageItem", parts=[{"type": "text", "text": "在的"}]),
        ]
        messages = build_chat_messages(items, has_tools=False)
        self.assertEqual(
            messages,
            [
                {"role": "system", "content": "你是猫娘"},
                {"role": "user", "content": "在吗"},
                {"role": "assistant", "content": "在的"},
            ],
        )

    def test_image_part_becomes_data_url(self) -> None:
        items = [
            self._item(
                "UserMessageItem",
                parts=[
                    {"type": "text", "text": "看这个"},
                    {"type": "image", "image_format": "png", "image_base64": "QUJD"},
                ],
            )
        ]
        messages = build_chat_messages(items, has_tools=False)
        content = messages[0]["content"]
        self.assertIsInstance(content, list)
        self.assertEqual(content[0], {"type": "text", "text": "看这个"})
        self.assertEqual(content[1]["image_url"]["url"], "data:image/png;base64,QUJD")

    def test_tool_chain_folds_into_assistant(self) -> None:
        items = [
            self._item("UserMessageItem", parts=[{"type": "text", "text": "查天气"}]),
            self._item("ReasoningItem", representation="summary", summary_parts=["想一下"], text_parts=[]),
            self._item(
                "AssistantMessageItem",
                parts=[{"type": "text", "text": "我查一下"}],
            ),
            self._item(
                "FunctionCallItem",
                tool_call={"call_id": "call_1", "func_name": "get_weather", "args": {"city": "北京"}},
            ),
            self._item("FunctionCallOutputItem", call_id="call_1", output="晴", tool_name="get_weather"),
        ]
        messages = build_chat_messages(items, has_tools=True)
        self.assertEqual(len(messages), 3)
        assistant = messages[1]
        self.assertEqual(assistant["role"], "assistant")
        self.assertEqual(assistant["content"], "我查一下")
        self.assertEqual(assistant["tool_calls"][0]["id"], "call_1")
        self.assertEqual(assistant["tool_calls"][0]["function"]["name"], "get_weather")
        self.assertEqual(messages[2], {"role": "tool", "content": "晴", "tool_call_id": "call_1"})

    def test_tool_chain_dropped_without_tools(self) -> None:
        items = [
            self._item("UserMessageItem", parts=[{"type": "text", "text": "hi"}]),
            self._item(
                "FunctionCallItem",
                tool_call={"call_id": "call_1", "func_name": "f", "args": {}},
            ),
            self._item("FunctionCallOutputItem", call_id="call_1", output="ok"),
        ]
        messages = build_chat_messages(items, has_tools=False)
        self.assertEqual(messages, [{"role": "user", "content": "hi"}])

    def test_tools_and_response_format(self) -> None:
        tools = build_chat_tools(
            [
                {
                    "type": "function",
                    "function": {"name": "f", "description": "d", "parameters": {"type": "object"}},
                },
                {"type": "function", "function": {"description": "无名"}},
            ]
        )
        self.assertEqual(len(tools or []), 1)
        self.assertEqual(tools[0]["function"]["name"], "f")
        self.assertIsNone(build_chat_tools([]))
        self.assertEqual(build_response_format({"format_type": "json_object"}), {"type": "json_object"})
        self.assertIsNone(build_response_format({"format_type": "text"}))
        self.assertIsNone(build_response_format(None))

    def test_parse_tool_arguments(self) -> None:
        self.assertEqual(parse_tool_arguments('{"a": 1}'), {"a": 1})
        self.assertEqual(parse_tool_arguments('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(parse_tool_arguments("not json"), {})
        self.assertEqual(parse_tool_arguments({"a": 2}), {"a": 2})

    def test_build_tool_calls_from_response(self) -> None:
        message = {
            "content": None,
            "tool_calls": [
                {
                    "id": "call_9",
                    "type": "function",
                    "function": {"name": "reply", "arguments": '{"text": "在"}'},
                }
            ],
        }
        calls = build_tool_calls(message)
        self.assertEqual(calls[0]["function"]["arguments"], {"text": "在"})
        self.assertEqual(build_tool_calls({"content": "纯文本"}), [])


class ResponsesWireTests(unittest.TestCase):
    """Responses API 线格式。"""

    @staticmethod
    def _item(item_type: str, **extra: object) -> dict:
        return {"item_type": item_type, "meta": {"item_id": "i", "timestamp": "t"}, **extra}

    def test_input_keeps_function_call_separate(self) -> None:
        items = [
            self._item("SystemMessageItem", parts=[{"type": "text", "text": "你是猫娘"}]),
            self._item("UserMessageItem", parts=[{"type": "text", "text": "查天气"}]),
            self._item("AssistantMessageItem", parts=[{"type": "text", "text": "我查一下"}]),
            self._item(
                "FunctionCallItem",
                tool_call={"call_id": "call_1", "func_name": "get_weather", "args": {"city": "北京"}},
            ),
            self._item("FunctionCallOutputItem", call_id="call_1", output="晴"),
        ]
        input_items = build_responses_input(items, has_tools=True)
        self.assertEqual(input_items[0], {"role": "system", "content": "你是猫娘"})
        self.assertEqual(input_items[1], {"role": "user", "content": [{"type": "input_text", "text": "查天气"}]})
        self.assertEqual(input_items[2], {"role": "assistant", "content": "我查一下"})
        self.assertEqual(
            input_items[3],
            {
                "type": "function_call",
                "call_id": "call_1",
                "name": "get_weather",
                "arguments": '{"city": "北京"}',
            },
        )
        self.assertEqual(
            input_items[4],
            {"type": "function_call_output", "call_id": "call_1", "output": "晴"},
        )

    def test_input_drops_tool_chain_without_tools(self) -> None:
        items = [
            self._item("UserMessageItem", parts=[{"type": "text", "text": "hi"}]),
            self._item("FunctionCallItem", tool_call={"call_id": "c", "func_name": "f", "args": {}}),
            self._item("FunctionCallOutputItem", call_id="c", output="ok"),
        ]
        input_items = build_responses_input(items, has_tools=False)
        self.assertEqual(len(input_items), 1)
        self.assertEqual(input_items[0]["role"], "user")

    def test_input_image_block(self) -> None:
        items = [
            self._item(
                "UserMessageItem",
                parts=[
                    {"type": "text", "text": "看这个"},
                    {"type": "image", "image_format": "jpg", "image_base64": "QUJD"},
                ],
            )
        ]
        input_items = build_responses_input(items, has_tools=False)
        content = input_items[0]["content"]
        self.assertEqual(content[0], {"type": "input_text", "text": "看这个"})
        self.assertEqual(content[1]["type"], "input_image")
        self.assertEqual(content[1]["image_url"], "data:image/jpeg;base64,QUJD")

    def test_reasoning_items_are_skipped(self) -> None:
        items = [
            self._item("ReasoningItem", representation="summary", summary_parts=["想"], text_parts=[]),
            self._item("UserMessageItem", parts=[{"type": "text", "text": "hi"}]),
        ]
        input_items = build_responses_input(items, has_tools=False)
        self.assertEqual(len(input_items), 1)

    def test_responses_tools_are_flat(self) -> None:
        tools = build_responses_tools(
            [
                {
                    "type": "function",
                    "function": {"name": "f", "description": "d", "parameters": {"type": "object"}},
                }
            ]
        )
        self.assertEqual(
            tools,
            [{"type": "function", "name": "f", "description": "d", "parameters": {"type": "object"}}],
        )
        self.assertIsNone(build_responses_tools([]))

    def test_text_config(self) -> None:
        self.assertEqual(
            build_responses_text_config({"format_type": "json_object"}),
            {"format": {"type": "json_object"}},
        )
        self.assertIsNone(build_responses_text_config({"format_type": "text"}))
        self.assertIsNone(build_responses_text_config(None))

    def test_parse_completed_output(self) -> None:
        payload = {
            "id": "resp_1",
            "status": "completed",
            "output": [
                {"type": "reasoning", "summary": [{"type": "summary_text", "text": "想一下"}]},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "喵~"}]},
                {
                    "type": "function_call",
                    "call_id": "call_7",
                    "name": "reply",
                    "arguments": '{"text": "在"}',
                },
            ],
            "usage": {
                "input_tokens": 11,
                "output_tokens": 4,
                "total_tokens": 15,
                "input_tokens_details": {"cached_tokens": 8},
            },
        }
        parsed = parse_responses_output(payload)
        self.assertEqual(parsed.content, "喵~")
        self.assertEqual(parsed.reasoning, "想一下")
        self.assertEqual(parsed.response_id, "resp_1")
        self.assertEqual(parsed.incomplete_reason, "")
        self.assertEqual(parsed.tool_calls[0]["id"], "call_7")
        self.assertEqual(parsed.tool_calls[0]["function"]["arguments"], {"text": "在"})

    def test_parse_failed_output_reports_reason(self) -> None:
        parsed = parse_responses_output(
            {"id": "resp_2", "status": "failed", "error": {"message": "boom"}, "output": []}
        )
        self.assertEqual(parsed.status, "failed")
        self.assertEqual(parsed.incomplete_reason, "boom")

    def test_parse_ignores_unknown_items(self) -> None:
        parsed = parse_responses_output(
            {"status": "completed", "output": [{"type": "web_search_call", "id": "ws_1"}]}
        )
        self.assertEqual(parsed.content, "")
        self.assertEqual(parsed.tool_calls, [])

    def test_usage_from_responses_keys(self) -> None:
        usage = build_usage(
            {
                "input_tokens": 100,
                "output_tokens": 20,
                "total_tokens": 120,
                "input_tokens_details": {"cached_tokens": 64},
            },
            model_name="m",
            provider_name="p",
        )
        assert usage is not None
        self.assertEqual(usage["prompt_tokens"], 100)
        self.assertEqual(usage["completion_tokens"], 20)
        self.assertEqual(usage["total_tokens"], 120)
        self.assertEqual(usage["prompt_cache_hit_tokens"], 64)
        self.assertEqual(usage["prompt_cache_miss_tokens"], 36)

    def test_usage_from_chat_keys_still_works(self) -> None:
        usage = build_usage(
            {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            model_name="m",
            provider_name="p",
        )
        assert usage is not None
        self.assertEqual(usage["prompt_tokens"], 10)
        self.assertNotIn("prompt_cache_hit_tokens", usage)


class EndpointPrefixBoundaryTests(unittest.TestCase):
    """``extra_base_url_prefixes`` 必须按路径段边界命中（v1.1.3 起）。"""

    PREFIX = ["https://gw.example.com/opencode"]

    def _match(self, url: str, prefixes: list[str]) -> bool:
        return is_opencode_endpoint(url, host_suffixes=(), extra_base_url_prefixes=prefixes)

    def test_exact_and_subpath_hit(self) -> None:
        for url in (
            "https://gw.example.com/opencode",
            "https://gw.example.com/opencode/",
            "https://gw.example.com/opencode/v1/chat/completions",
            "https://gw.example.com/opencode?v=1",
            "https://gw.example.com/opencode#frag",
        ):
            self.assertTrue(self._match(url, self.PREFIX), url)

    def test_lookalike_paths_do_not_hit(self) -> None:
        for url in (
            "https://gw.example.com/opencode-evil.example/v1",
            "https://gw.example.com/opencodeX",
            "https://gw.example.com/opencode.evil.example",
        ):
            self.assertFalse(self._match(url, self.PREFIX), url)

    def test_host_only_prefix_still_matches_subpaths(self) -> None:
        self.assertTrue(self._match("https://gw.example.com/anything", ["https://gw.example.com"]))

    def test_host_prefix_does_not_leak_to_lookalike_host(self) -> None:
        self.assertFalse(self._match("https://gw.example.com.evil.test/v1", ["https://gw.example.com"]))


class SeedStoreReadOnlyTests(unittest.TestCase):
    """种子仓库的只读查询（v1.1.3 起排障工具路径不再落盘）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "session_seeds.json"
        self.store = SessionSeedStore(self.path)

    def test_peek_does_not_create_file(self) -> None:
        self.assertIsNone(self.store.peek("tool|gw.example.com"))
        self.assertFalse(self.path.exists())

    def test_peek_returns_existing_seed(self) -> None:
        created = self.store.get("provider|gw.example.com")
        self.assertTrue(self.path.exists())
        self.assertEqual(self.store.peek("provider|gw.example.com"), created)

    def test_peek_host_matches_provider_key(self) -> None:
        created = self.store.get("provider|gw.example.com")
        self.assertEqual(self.store.peek_host("gw.example.com"), ("provider|gw.example.com", created))
        self.assertIsNone(self.store.peek_host("other.example.com"))
        self.assertIsNone(self.store.peek_host(""))

    def test_peek_paths_do_not_grow_store(self) -> None:
        self.store.get("provider|a.example.com")
        before = self.path.read_text(encoding="utf-8")
        self.store.peek_host("b.example.com")
        self.store.peek("tool|b.example.com")
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)


class PreviewSeedTests(unittest.TestCase):
    """只读预览值（不落盘）。"""

    def test_stable_and_distinct(self) -> None:
        self.assertEqual(preview_seed("gw.example.com"), preview_seed("gw.example.com"))
        self.assertNotEqual(preview_seed("gw.example.com"), preview_seed("other.example.com"))

    def test_is_hex_digest(self) -> None:
        value = preview_seed("gw.example.com")
        self.assertEqual(len(value), 64)
        int(value, 16)


class DroppedItemStatsTests(unittest.TestCase):
    """未识别 Context Item 的丢弃计数（v1.1.3 起）。"""

    @staticmethod
    def _item(item_type: str, **extra: object) -> dict:
        return {"item_type": item_type, "meta": {"item_id": "i", "timestamp": "t"}, **extra}

    def test_chat_counts_unknown_items(self) -> None:
        items = [
            self._item("SystemMessageItem", parts=[{"type": "text", "text": "s"}]),
            self._item("BrandNewItem", parts=[{"type": "text", "text": "?"}]),
            self._item("UserMessageItem", parts=[{"type": "text", "text": "u"}]),
        ]
        stats: dict = {}
        messages = build_chat_messages(items, has_tools=False, stats=stats)
        self.assertEqual(len(messages), 2)
        self.assertEqual(stats["dropped_items"], 1)
        self.assertEqual(stats["dropped_types"], ["BrandNewItem"])

    def test_responses_separates_unprojectable_from_unknown(self) -> None:
        """按设计不可投影的类型不算「未知类型」，否则会刷屏告警。"""

        items = [
            self._item("UserMessageItem", parts=[{"type": "text", "text": "u"}]),
            self._item("ReasoningItem"),
            self._item("ProviderActivityItem", provider_type="web_search"),
            self._item("BrandNewItem"),
        ]
        stats: dict = {}
        input_items = build_responses_input(items, has_tools=False, stats=stats)
        self.assertEqual(len(input_items), 1)
        # 只有真正未知的类型才计入 dropped（会告警）
        self.assertEqual(stats["dropped_items"], 1)
        self.assertEqual(stats["dropped_types"], ["BrandNewItem"])
        # 宿主已知但无投影的类型单独统计（只记 debug）
        self.assertEqual(stats["unprojectable_items"], 2)
        self.assertEqual(stats["unprojectable_types"], ["ProviderActivityItem", "ReasoningItem"])

    def test_no_drop_reports_zero(self) -> None:
        items = [self._item("UserMessageItem", parts=[{"type": "text", "text": "u"}])]
        stats: dict = {}
        build_chat_messages(items, has_tools=False, stats=stats)
        self.assertEqual(stats["dropped_items"], 0)
        self.assertEqual(stats["dropped_types"], [])
        self.assertEqual(stats["unprojectable_items"], 0)
        self.assertEqual(stats["unprojectable_types"], [])

    def test_stats_is_optional(self) -> None:
        items = [self._item("BrandNewItem")]
        self.assertEqual(build_chat_messages(items, has_tools=True), [])
        self.assertEqual(build_responses_input(items, has_tools=True), [])



class TransportTimeoutTests(unittest.TestCase):
    """传输层分相超时（issue #1：连接池耗尽伪装成网关超时）。"""

    def test_defaults_are_production_sane(self) -> None:
        settings = TransportSettings()
        self.assertEqual(settings.max_connections, 64)
        self.assertEqual(settings.max_keepalive_connections, 32)
        self.assertLessEqual(settings.pool_timeout, 30.0)
        self.assertLess(settings.pool_timeout, 120.0)

    def test_pool_timeout_is_independent_of_read_timeout(self) -> None:
        """池排队必须远小于 read，否则池满会挂满整个请求超时。"""

        settings = TransportSettings()
        timeout = build_request_timeout(settings, 120.0)
        self.assertEqual(float(timeout.pool), settings.pool_timeout)
        self.assertEqual(float(timeout.connect), settings.connect_timeout)
        self.assertEqual(float(timeout.write), settings.write_timeout)
        self.assertGreater(float(timeout.read), float(timeout.pool) * 5)

    def test_read_timeout_keeps_headroom_for_rpc_deadline(self) -> None:
        """read 必须严小于 Provider timeout，才能在宿主 RPC 到点前返回可读错误。"""

        settings = TransportSettings(read_timeout_ratio=0.9)
        self.assertEqual(resolve_read_timeout(settings, 120.0), 108.0)
        self.assertLess(resolve_read_timeout(settings, 120.0), 120.0)

    def test_ratio_is_clamped(self) -> None:
        self.assertEqual(resolve_read_timeout(TransportSettings(read_timeout_ratio=0.0), 100.0), 10.0)
        self.assertEqual(resolve_read_timeout(TransportSettings(read_timeout_ratio=5.0), 100.0), 100.0)

    def test_read_timeout_has_floor(self) -> None:
        self.assertGreaterEqual(resolve_read_timeout(TransportSettings(), 0.1), 1.0)



class OutputItemsTests(unittest.TestCase):
    """新版 Item 数组协议（output_items）：替代旧版标量协议。"""

    def test_known_schema_version(self) -> None:
        self.assertEqual(KNOWN_ITEM_SCHEMA_VERSION, 1)

    def test_order_reasoning_content_tool_calls(self) -> None:
        items = build_output_items(
            content="喵~",
            reasoning="想一下",
            tool_calls=[
                {"id": "call_A", "type": "function", "function": {"name": "reply", "arguments": {"text": "在"}}}
            ],
        )
        self.assertEqual(
            [item["item_type"] for item in items],
            ["ReasoningItem", "AssistantMessageItem", "FunctionCallItem"],
        )

    def test_text_is_stripped(self) -> None:
        items = build_output_items(content="  喵~  ", reasoning=" 想 ", tool_calls=[])
        self.assertEqual(items[0]["text_parts"], ["想"])
        self.assertEqual(items[1]["parts"], [{"type": "text", "text": "喵~"}])

    def test_empty_response_yields_no_items(self) -> None:
        self.assertEqual(build_output_items(content="   ", reasoning="", tool_calls=[]), [])

    def test_no_meta_provided(self) -> None:
        """meta（item_id/logical_turn_id/timestamp）由宿主覆盖，插件不应提供。"""

        items = build_output_items(content="hi", reasoning="", tool_calls=[])
        self.assertNotIn("meta", items[0])

    def test_reasoning_uses_raw_text_representation(self) -> None:
        items = build_output_items(content="", reasoning="思考", tool_calls=[])
        self.assertEqual(items[0]["representation"], "raw_text")
        self.assertEqual(items[0]["summary_parts"], [])

    def test_tool_call_arguments_string_is_parsed(self) -> None:
        items = build_output_items(
            content="",
            reasoning="",
            tool_calls=[{"id": "c1", "type": "function", "function": {"name": "f", "arguments": '{"a": 1}'}}],
        )
        self.assertEqual(items[0]["tool_call"]["args"], {"a": 1})

    def test_tool_call_arguments_dict_is_kept(self) -> None:
        items = build_output_items(
            content="",
            reasoning="",
            tool_calls=[{"id": "c1", "type": "function", "function": {"name": "f", "arguments": {"a": 2}}}],
        )
        self.assertEqual(items[0]["tool_call"]["args"], {"a": 2})
        self.assertEqual(items[0]["tool_call"]["call_id"], "c1")
        self.assertEqual(items[0]["tool_call"]["func_name"], "f")

    def test_incomplete_tool_call_is_skipped(self) -> None:
        items = build_output_items(
            content="",
            reasoning="",
            tool_calls=[
                {"type": "function", "function": {"name": "no_id", "arguments": {}}},
                {"id": "c2", "type": "function", "function": {"arguments": {}}},
            ],
        )
        self.assertEqual(items, [])

    def test_extra_content_is_preserved(self) -> None:
        items = build_output_items(
            content="",
            reasoning="",
            tool_calls=[
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "f", "arguments": {}},
                    "extra_content": {"source": "response"},
                }
            ],
        )
        self.assertEqual(items[0]["tool_call"]["extra_content"], {"source": "response"})



class NetworkErrorDescribeTests(unittest.TestCase):
    """网络异常可读化：httpx 很多异常的 str() 为空，必须带上类名与原因。

    只依赖标准库：``describe_network_error`` 以 ``type(exc).__name__`` 分类，
    因此用同名假异常即可覆盖，无需真的导入 httpx。
    """

    @staticmethod
    def _make(name: str, message: str = "") -> Exception:
        cls = type(name, (Exception,), {})
        return cls(message)

    def test_read_error_without_message(self) -> None:
        text = describe_network_error(self._make("ReadError"))
        self.assertIn("ReadError", text)
        self.assertIn("连接中断", text)

    def test_connect_error_keeps_detail(self) -> None:
        text = describe_network_error(self._make("ConnectError", "DNS fail"))
        self.assertIn("ConnectError", text)
        self.assertIn("DNS fail", text)
        self.assertIn("建立连接失败", text)

    def test_remote_protocol_error(self) -> None:
        text = describe_network_error(self._make("RemoteProtocolError"))
        self.assertIn("RemoteProtocolError", text)
        self.assertIn("关闭了连接", text)

    def test_unknown_error_falls_back(self) -> None:
        text = describe_network_error(self._make("WeirdError", "boom"))
        self.assertIn("WeirdError", text)
        self.assertIn("boom", text)
        self.assertIn("网络请求失败", text)

    def test_message_never_ends_with_bare_colon(self) -> None:
        """回归：旧实现日志会出现「失败: 」这种空尾巴。"""

        for name in ("ReadError", "WriteError", "ConnectError"):
            with self.subTest(exc=name):
                text = describe_network_error(self._make(name))
                self.assertFalse(text.endswith("："))
                self.assertTrue(text.strip())


class InferenceEndpointTests(unittest.TestCase):
    """API 家族端点解析。"""

    def test_go_model_root_resolves_to_openai_family(self) -> None:
        base, path = resolve_inference_endpoint(
            "https://opencode.ai/inference/go/v1/", INFERENCE_OPENAI_FAMILY, EMBEDDINGS_PATH
        )
        self.assertEqual(base, "https://opencode.ai/inference/go/openai/v1")
        self.assertEqual(path, "/embeddings")

    def test_console_model_root_resolves_to_openai_family(self) -> None:
        base, _ = resolve_inference_endpoint(
            "https://opencode.ai/inference/v1", INFERENCE_OPENAI_FAMILY, EMBEDDINGS_PATH
        )
        self.assertEqual(base, "https://opencode.ai/inference/openai/v1")

    def test_family_root_is_idempotent(self) -> None:
        for url in (
            "https://opencode.ai/inference/openai/v1",
            "https://opencode.ai/inference/go/openai/v1",
        ):
            with self.subTest(url=url):
                base, _ = resolve_inference_endpoint(url, INFERENCE_OPENAI_FAMILY, EMBEDDINGS_PATH)
                self.assertEqual(base, url)

    def test_other_gateways_keep_base_url(self) -> None:
        base, path = resolve_inference_endpoint(
            "https://api.example.com/v1", INFERENCE_OPENAI_FAMILY, EMBEDDINGS_PATH
        )
        self.assertEqual(base, "https://api.example.com/v1")
        self.assertEqual(path, "/embeddings")

    def test_empty_base_url(self) -> None:
        self.assertEqual(
            resolve_inference_endpoint("", INFERENCE_OPENAI_FAMILY, EMBEDDINGS_PATH),
            ("", "/embeddings"),
        )


class EmbeddingWireTests(unittest.TestCase):
    """嵌入线格式。"""

    def test_parse_float_vector(self) -> None:
        payload = {"data": [{"embedding": [0.5, 1, -2]}]}
        self.assertEqual(parse_embedding_output(payload), [0.5, 1.0, -2.0])

    def test_parse_base64_vector(self) -> None:
        raw = base64.b64encode(struct.pack("<3f", 0.5, 1.0, -2.0)).decode("ascii")
        payload = {"data": [{"embedding": raw}]}
        self.assertEqual(parse_embedding_output(payload), [0.5, 1.0, -2.0])

    def test_result_carries_usage(self) -> None:
        payload = {
            "data": [{"embedding": [0.1, 0.2]}],
            "usage": {"prompt_tokens": 7, "total_tokens": 7},
        }
        result = build_embedding_result(payload, model_name="qwen3-embedding-8b", provider_name="OpenCode")
        self.assertEqual(result["embedding"], [0.1, 0.2])
        self.assertEqual(result["usage"]["prompt_tokens"], 7)
        self.assertEqual(result["usage"]["total_tokens"], 7)
        self.assertEqual(result["usage"]["model_name"], "qwen3-embedding-8b")
        self.assertEqual(result["raw_data"], payload)

    def test_result_without_usage(self) -> None:
        result = build_embedding_result(
            {"data": [{"embedding": [1.0]}]}, model_name="m", provider_name="p"
        )
        self.assertNotIn("usage", result)

    def test_invalid_payloads_raise(self) -> None:
        for payload in (
            {},
            {"data": []},
            {"data": [{}]},
            {"data": [{"embedding": []}]},
            {"data": [{"embedding": ["not-a-number"]}]},
            {"data": [{"embedding": "not-base64!!"}]},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(RuntimeError):
                    parse_embedding_output(payload)


if __name__ == "__main__":
    unittest.main()
