"""LLM 输出协议解析测试。"""

from __future__ import annotations

import json
import unittest

from agent.errors import LLMParseError
from agent.protocol import parse_llm_output


class ProtocolParseTest(unittest.TestCase):
    def test_parse_final_answer(self) -> None:
        resp = parse_llm_output('{"thought": "想一想", "final_answer": "你好"}')
        self.assertEqual(resp.action, "final")
        self.assertEqual(resp.thought, "想一想")
        self.assertEqual(resp.final_answer, "你好")
        self.assertEqual(resp.tool_calls, [])

    def test_parse_single_tool_call(self) -> None:
        raw = json.dumps(
            {"thought": "需要计算", "tool_calls": [{"name": "calculator", "arguments": {"expression": "1+2"}}]},
            ensure_ascii=False,
        )
        resp = parse_llm_output(raw)
        self.assertEqual(resp.action, "tool")
        self.assertEqual(len(resp.tool_calls), 1)
        call = resp.tool_calls[0]
        self.assertEqual(call.name, "calculator")
        self.assertEqual(call.arguments, {"expression": "1+2"})
        self.assertIsNone(resp.final_answer)

    def test_parse_multiple_tool_calls(self) -> None:
        raw = json.dumps(
            {
                "tool_calls": [
                    {"name": "weather", "arguments": {"city": "北京"}},
                    {"name": "todo", "arguments": {"action": "add", "content": "买牛奶"}},
                ]
            },
            ensure_ascii=False,
        )
        resp = parse_llm_output(raw)
        self.assertEqual([c.name for c in resp.tool_calls], ["weather", "todo"])

    def test_parse_fenced_json_with_prose(self) -> None:
        raw = '好的，我来计算：\n```json\n{"thought": "计算", "tool_calls": [{"name": "calculator", "arguments": {"expression": "2*3"}}]}\n```\n请稍等。'
        resp = parse_llm_output(raw)
        self.assertEqual(resp.tool_calls[0].arguments, {"expression": "2*3"})

    def test_parse_think_tag_extracts_thought(self) -> None:
        raw = '<think>先分析用户意图</think>\n{"final_answer": "答案是 3"}'
        resp = parse_llm_output(raw)
        self.assertEqual(resp.thought, "先分析用户意图")
        self.assertEqual(resp.final_answer, "答案是 3")

    def test_json_thought_takes_priority_over_think_tag(self) -> None:
        raw = '<think>标签里的思考</think>\n{"thought": "字段里的思考", "final_answer": "ok"}'
        self.assertEqual(parse_llm_output(raw).thought, "字段里的思考")

    def test_arguments_as_json_string(self) -> None:
        raw = '{"tool_calls": [{"name": "calculator", "arguments": "{\\"expression\\": \\"1+1\\"}"}]}'
        resp = parse_llm_output(raw)
        self.assertEqual(resp.tool_calls[0].arguments, {"expression": "1+1"})

    def test_single_tool_call_object(self) -> None:
        raw = '{"tool_call": {"name": "weather", "arguments": {"city": "上海"}}}'
        resp = parse_llm_output(raw)
        self.assertEqual(resp.tool_calls[0].name, "weather")

    def test_json_surrounded_by_text(self) -> None:
        raw = '我的输出如下：{"final_answer": "ok"} 完毕'
        self.assertEqual(parse_llm_output(raw).final_answer, "ok")

    def test_nested_braces_inside_string(self) -> None:
        raw = '前缀 {"thought": "包含 } 和 { 的字符串", "final_answer": "a {b} c"} 后缀'
        resp = parse_llm_output(raw)
        self.assertEqual(resp.final_answer, "a {b} c")

    def test_stray_brace_before_real_json(self) -> None:
        # 解释文字里先出现一个不配平的 '{'，后面才是真正的 JSON
        raw = '说明：用 { 表示对象，实际输出：{"final_answer": "ok"}'
        self.assertEqual(parse_llm_output(raw).final_answer, "ok")

    def test_stray_unclosed_quote_before_real_json(self) -> None:
        raw = '注意 "{ 这个引号没有闭合，然后 {"final_answer": "ok"}'
        self.assertEqual(parse_llm_output(raw).final_answer, "ok")

    def test_escaped_quotes_and_braces_in_string(self) -> None:
        raw = '前缀 {"thought": "他说 \\"hi\\" } 结束", "final_answer": "ok"}'
        resp = parse_llm_output(raw)
        self.assertEqual(resp.thought, '他说 "hi" } 结束')
        self.assertEqual(resp.final_answer, "ok")

    def test_tool_calls_win_over_final_answer(self) -> None:
        raw = json.dumps(
            {"tool_calls": [{"name": "calculator", "arguments": {"expression": "1+1"}}], "final_answer": "多余字段"},
            ensure_ascii=False,
        )
        resp = parse_llm_output(raw)
        self.assertEqual(resp.action, "tool")
        self.assertIsNone(resp.final_answer)

    def test_alias_answer_field(self) -> None:
        self.assertEqual(parse_llm_output('{"answer": "别名"}').final_answer, "别名")

    def test_empty_output_raises(self) -> None:
        with self.assertRaises(LLMParseError):
            parse_llm_output("   ")

    def test_non_json_raises(self) -> None:
        with self.assertRaises(LLMParseError):
            parse_llm_output("这是一段普通文本，没有 JSON")

    def test_missing_both_fields_raises(self) -> None:
        with self.assertRaises(LLMParseError):
            parse_llm_output('{"thought": "只有思考"}')

    def test_empty_final_answer_raises(self) -> None:
        with self.assertRaises(LLMParseError):
            parse_llm_output('{"final_answer": "   "}')

    def test_bad_arguments_string_raises(self) -> None:
        with self.assertRaises(LLMParseError):
            parse_llm_output('{"tool_calls": [{"name": "calculator", "arguments": "not-json"}]}')

    def test_tool_call_without_name_raises(self) -> None:
        with self.assertRaises(LLMParseError):
            parse_llm_output('{"tool_calls": [{"arguments": {}}]}')

    def test_arguments_must_be_object(self) -> None:
        with self.assertRaises(LLMParseError):
            parse_llm_output('{"tool_calls": [{"name": "calculator", "arguments": [1, 2]}]}')

    def test_top_level_non_object_raises(self) -> None:
        with self.assertRaises(LLMParseError):
            parse_llm_output("[1, 2, 3]")

    def test_array_wrapping_object_is_tolerated(self) -> None:
        # 容错：模型偶尔把对象包在数组里，仍能提取出其中的 JSON 对象
        self.assertEqual(parse_llm_output('[{"final_answer": "x"}]').final_answer, "x")

    def test_tool_calls_not_list_raises(self) -> None:
        with self.assertRaises(LLMParseError):
            parse_llm_output('{"tool_calls": "calculator"}')


class ProtocolScanTest(unittest.TestCase):
    def test_many_unclosed_braces_before_real_json(self) -> None:
        raw = "{" * 60 + " 说明文字 " + '{"final_answer": "ok"}'
        self.assertEqual(parse_llm_output(raw).final_answer, "ok")

    def test_stray_quote_reset_at_newline(self) -> None:
        raw = '注意 "{ 这个引号没有闭合\n{"final_answer": "ok"}'
        self.assertEqual(parse_llm_output(raw).final_answer, "ok")

    def test_balanced_garbage_object_before_real_json(self) -> None:
        raw = '{不是 JSON} 然后 {"final_answer": "ok"}'
        self.assertEqual(parse_llm_output(raw).final_answer, "ok")


if __name__ == "__main__":
    unittest.main()
