"""LLM 客户端测试：环境变量配置、HTTP 请求解析、错误分类（全部使用 mock，不发起真实网络请求）。"""

from __future__ import annotations

import io
import json
import unittest
import urllib.error
from unittest import mock

from agent.errors import ConfigurationError, LLMError
from agent.llm import OpenAICompatibleLLM
from agent.rule_llm import RuleBasedLLM


class FakeResponse:
    def __init__(self, body: dict) -> None:
        self._body = json.dumps(body, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args) -> None:
        return None


class OpenAIClientTest(unittest.TestCase):
    def test_from_env_requires_key_and_model(self) -> None:
        with self.assertRaises(ConfigurationError):
            OpenAICompatibleLLM.from_env(env={})
        with self.assertRaises(ConfigurationError):
            OpenAICompatibleLLM.from_env(env={"AGENT_LLM_API_KEY": "k"})
        with self.assertRaises(ConfigurationError):
            OpenAICompatibleLLM.from_env(env={"AGENT_LLM_MODEL": "m"})

    def test_from_env_reads_all_fields(self) -> None:
        client = OpenAICompatibleLLM.from_env(
            env={
                "AGENT_LLM_API_KEY": "test-key",
                "AGENT_LLM_MODEL": "test-model",
                "AGENT_LLM_BASE_URL": "https://example.com/v1/",
                "AGENT_LLM_TIMEOUT": "12.5",
            }
        )
        self.assertEqual(client.model, "test-model")
        self.assertEqual(client.base_url, "https://example.com/v1")
        self.assertEqual(client._endpoint(), "https://example.com/v1/chat/completions")
        self.assertEqual(client.timeout, 12.5)

    def test_chat_sends_payload_and_parses_content(self) -> None:
        client = OpenAICompatibleLLM(api_key="test-key", model="test-model", base_url="https://example.com/v1")
        fake = FakeResponse({"choices": [{"message": {"content": '{"final_answer": "hi"}'}}]})
        with mock.patch("urllib.request.urlopen", return_value=fake) as urlopen:
            raw = client.chat([{"role": "user", "content": "你好"}])

        self.assertEqual(raw, '{"final_answer": "hi"}')
        request = urlopen.call_args[0][0]
        self.assertEqual(request.full_url, "https://example.com/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["model"], "test-model")
        self.assertEqual(payload["messages"], [{"role": "user", "content": "你好"}])
        self.assertFalse(payload["stream"])

    def test_chat_supports_list_content(self) -> None:
        client = OpenAICompatibleLLM(api_key="k", model="m", base_url="https://example.com/v1")
        fake = FakeResponse(
            {"choices": [{"message": {"content": [{"type": "text", "text": "你"}, {"type": "text", "text": "好"}]}}]}
        )
        with mock.patch("urllib.request.urlopen", return_value=fake):
            self.assertEqual(client.chat([{"role": "user", "content": "hi"}]), "你好")

    def test_endpoint_with_full_chat_completions_url(self) -> None:
        client = OpenAICompatibleLLM(
            api_key="k", model="m", base_url="https://example.com/v1/chat/completions"
        )
        self.assertEqual(client._endpoint(), "https://example.com/v1/chat/completions")

    def test_reasoning_content_wrapped_as_think_and_parseable(self) -> None:
        from agent.protocol import parse_llm_output

        client = OpenAICompatibleLLM(api_key="k", model="deepseek-reasoner", base_url="https://example.com/v1")
        fake = FakeResponse(
            {
                "choices": [
                    {
                        "message": {
                            "content": '{"final_answer": "42"}',
                            "reasoning_content": "先算 6 * 7",
                        }
                    }
                ]
            }
        )
        with mock.patch("urllib.request.urlopen", return_value=fake):
            raw = client.chat([{"role": "user", "content": "6*7 等于多少"}])

        self.assertTrue(raw.startswith("<think>先算 6 * 7</think>"))
        resp = parse_llm_output(raw)
        self.assertEqual(resp.thought, "先算 6 * 7")
        self.assertEqual(resp.final_answer, "42")

    def test_http_5xx_is_retryable(self) -> None:
        client = OpenAICompatibleLLM(api_key="k", model="m", base_url="https://example.com/v1")
        error = urllib.error.HTTPError("https://example.com", 500, "server error", {}, io.BytesIO(b"oops"))
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(LLMError) as cm:
                client.chat([{"role": "user", "content": "hi"}])
        self.assertTrue(cm.exception.retryable)
        self.assertIn("HTTP 500", str(cm.exception))

    def test_http_401_is_not_retryable(self) -> None:
        client = OpenAICompatibleLLM(api_key="k", model="m", base_url="https://example.com/v1")
        error = urllib.error.HTTPError("https://example.com", 401, "unauthorized", {}, io.BytesIO(b"bad key"))
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(LLMError) as cm:
                client.chat([{"role": "user", "content": "hi"}])
        self.assertFalse(cm.exception.retryable)

    def test_network_error_is_retryable(self) -> None:
        client = OpenAICompatibleLLM(api_key="k", model="m", base_url="https://example.com/v1")
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("connection refused")):
            with self.assertRaises(LLMError) as cm:
                client.chat([{"role": "user", "content": "hi"}])
        self.assertTrue(cm.exception.retryable)

    def test_bad_response_body_raises_llm_error(self) -> None:
        client = OpenAICompatibleLLM(api_key="k", model="m", base_url="https://example.com/v1")
        fake = FakeResponse({"unexpected": True})
        with mock.patch("urllib.request.urlopen", return_value=fake):
            with self.assertRaises(LLMError):
                client.chat([{"role": "user", "content": "hi"}])

    def test_error_message_does_not_contain_api_key(self) -> None:
        client = OpenAICompatibleLLM(api_key="super-secret-key", model="m", base_url="https://example.com/v1")
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            with self.assertRaises(LLMError) as cm:
                client.chat([{"role": "user", "content": "hi"}])
        self.assertNotIn("super-secret-key", str(cm.exception))


class DotenvLoaderTest(unittest.TestCase):
    def test_load_dotenv_fills_missing_without_override(self) -> None:
        import os
        import tempfile
        from pathlib import Path

        from agent.cli import load_dotenv

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("# 注释\nAGENT_TEST_A=1\nAGENT_TEST_B='two'\nAGENT_TEST_C=3\n", encoding="utf-8")
            os.environ["AGENT_TEST_C"] = "existing"
            try:
                loaded = load_dotenv(path)
                self.assertEqual(loaded, {"AGENT_TEST_A": "1", "AGENT_TEST_B": "two"})
                self.assertEqual(os.environ["AGENT_TEST_A"], "1")
                self.assertEqual(os.environ["AGENT_TEST_C"], "existing")  # 不覆盖已有环境变量
            finally:
                for key in ("AGENT_TEST_A", "AGENT_TEST_B", "AGENT_TEST_C"):
                    os.environ.pop(key, None)


class RuleBasedLLMTest(unittest.TestCase):
    def setUp(self) -> None:
        self.llm = RuleBasedLLM()

    def test_calculator_intent(self) -> None:
        out = json.loads(self.llm.chat([{"role": "user", "content": "帮我算一下 (12 + 8) * 3 等于多少？"}]))
        self.assertEqual(out["tool_calls"][0]["name"], "calculator")
        self.assertEqual(out["tool_calls"][0]["arguments"]["expression"], "(12 + 8) * 3")

    def test_weather_intent_with_follow_up_city(self) -> None:
        first = json.loads(self.llm.chat([{"role": "user", "content": "北京今天天气怎么样？"}]))
        self.assertEqual(first["tool_calls"][0]["arguments"], {"city": "北京", "day": "今天"})
        follow = json.loads(
            self.llm.chat(
                [
                    {"role": "user", "content": "北京今天天气怎么样？"},
                    {"role": "user", "content": "[tool_result] name=weather ok=true\n北京今天天气：晴"},
                    {"role": "assistant", "content": '{"final_answer": "晴"}'},
                    {"role": "user", "content": "那明天呢？"},
                ]
            )
        )
        self.assertEqual(follow["tool_calls"][0]["arguments"], {"city": "北京", "day": "明天"})

    def test_todo_intent_and_tool_result_summary(self) -> None:
        out = json.loads(self.llm.chat([{"role": "user", "content": "顺便帮我记个待办：买牛奶"}]))
        self.assertEqual(out["tool_calls"][0]["arguments"], {"action": "add", "content": "买牛奶"})
        listing = json.loads(self.llm.chat([{"role": "user", "content": "我有哪些待办？"}]))
        self.assertEqual(listing["tool_calls"][0]["arguments"], {"action": "list"})

        summary = json.loads(
            self.llm.chat(
                [
                    {"role": "user", "content": "我有哪些待办？"},
                    {"role": "user", "content": "[tool_result] name=todo ok=true\n当前待办事项：\n1. [ ] 买牛奶"},
                ]
            )
        )
        self.assertIn("买牛奶", summary["final_answer"])

    def test_multi_intent_in_one_sentence(self) -> None:
        out = json.loads(self.llm.chat([{"role": "user", "content": "北京今天天气怎么样？顺便帮我记个待办：买牛奶"}]))
        calls = {c["name"]: c["arguments"] for c in out["tool_calls"]}
        self.assertEqual(calls["weather"], {"city": "北京", "day": "今天"})
        self.assertEqual(calls["todo"], {"action": "add", "content": "买牛奶"})

    def test_default_chat_reply(self) -> None:
        out = json.loads(self.llm.chat([{"role": "user", "content": "今天心情不错"}]))
        self.assertIn("final_answer", out)
        self.assertIn("离线演示模式", out["final_answer"])


if __name__ == "__main__":
    unittest.main()
