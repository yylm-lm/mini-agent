"""健壮性 fuzz 测试：解析器与计算器面对随机/变异输入只能给出合法结果或业务异常，绝不能崩溃。"""

from __future__ import annotations

import random
import unittest

from agent.errors import LLMParseError, ToolExecutionError
from agent.protocol import parse_llm_output
from agent.tools import CalculatorTool, ToolContext


class RobustnessFuzzTest(unittest.TestCase):
    def test_parser_random_text_only_raises_parse_error(self) -> None:
        rng = random.Random(20261231)
        alphabet = '{}[]":,0123456789abc中文\\ \n\t\'`*_-'
        parsed = 0
        for _ in range(400):
            text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 120)))
            try:
                response = parse_llm_output(text)
                self.assertIn(response.action, ("tool", "final"))
                parsed += 1
            except LLMParseError:
                pass
        self.assertLess(parsed, 50)  # 随机文本几乎都不该被误判为合法协议

    def test_parser_mutated_json_never_crashes(self) -> None:
        rng = random.Random(7)
        base = '{"thought":"x","tool_calls":[{"name":"calculator","arguments":{"expression":"1+1"}}]}'
        for _ in range(400):
            chars = list(base)
            for _ in range(rng.randint(1, 4)):
                if not chars:
                    break
                index = rng.randrange(len(chars))
                operation = rng.choice(["del", "ins", "rep"])
                if operation == "del":
                    del chars[index]
                elif operation == "ins":
                    chars.insert(index, rng.choice('{}[]":,\\ abc'))
                else:
                    chars[index] = rng.choice('{}[]":,\\ abc')
            text = "".join(chars)
            try:
                response = parse_llm_output(text)
                self.assertIn(response.action, ("tool", "final"))
                if response.action == "tool":
                    self.assertTrue(response.tool_calls[0].name)
            except LLMParseError:
                pass

    def test_calculator_random_expressions_only_raise_tool_error(self) -> None:
        rng = random.Random(42)
        alphabet = "0123456789+-*/%(). **abcsqrt_[]'\"\\"
        tool = CalculatorTool()
        ctx = ToolContext(session_id="s", user_id="u", turn_id="t", call_id="c", state={})
        for _ in range(400):
            expression = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
            try:
                output = tool.execute({"expression": expression}, ctx)
                self.assertIsInstance(output, str)
            except ToolExecutionError:
                pass


if __name__ == "__main__":
    unittest.main()
