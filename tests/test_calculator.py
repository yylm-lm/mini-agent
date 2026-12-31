"""calculator 工具测试：正确性 + 安全性（不使用 eval）。"""

from __future__ import annotations

import unittest

from agent.errors import ToolExecutionError
from agent.tools import CalculatorTool, ToolContext


def ctx() -> ToolContext:
    return ToolContext(session_id="s", user_id="u", turn_id="t", call_id="c", state={})


class CalculatorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tool = CalculatorTool()

    def calc(self, expression: str) -> str:
        return self.tool.execute({"expression": expression}, ctx())

    def test_basic_arithmetic(self) -> None:
        self.assertEqual(self.calc("(12 + 8) * 3"), "60")
        self.assertEqual(self.calc("10 / 4"), "2.5")
        self.assertEqual(self.calc("2 ** 10"), "1024")
        self.assertEqual(self.calc("7 // 2"), "3")
        self.assertEqual(self.calc("7 % 3"), "1")
        self.assertEqual(self.calc("-3 + 5"), "2")

    def test_functions_and_constants(self) -> None:
        self.assertEqual(self.calc("sqrt(16)"), "4")
        self.assertEqual(self.calc("max(1, 5, 3)"), "5")
        self.assertEqual(self.calc("round(3.14159, 2)"), "3.14")
        self.assertEqual(self.calc("abs(-7)"), "7")
        self.assertAlmostEqual(float(self.calc("pi * 2")), 6.283185307, places=6)

    def test_division_by_zero(self) -> None:
        with self.assertRaises(ToolExecutionError) as cm:
            self.calc("1 / 0")
        self.assertIn("除数不能为 0", str(cm.exception))

    def test_syntax_error(self) -> None:
        with self.assertRaises(ToolExecutionError):
            self.calc("1 + * 2")

    def test_rejects_code_injection(self) -> None:
        for expression in [
            "__import__('os').system('echo hi')",
            "open('secret.txt')",
            "().__class__.__bases__",
            "[x for x in range(10)]",
            "'a' + 'b'",
            "True + 1",
            "lambda: 1",
        ]:
            with self.subTest(expression=expression):
                with self.assertRaises(ToolExecutionError):
                    self.calc(expression)

    def test_rejects_unknown_identifier(self) -> None:
        with self.assertRaises(ToolExecutionError) as cm:
            self.calc("x + 1")
        self.assertIn("未知标识符", str(cm.exception))

    def test_rejects_huge_exponent(self) -> None:
        with self.assertRaises(ToolExecutionError) as cm:
            self.calc("9 ** 9 ** 9")
        self.assertIn("指数", str(cm.exception))

    def test_rejects_infinite_result(self) -> None:
        with self.assertRaises(ToolExecutionError):
            self.calc("1e308 * 10")

    def test_rejects_huge_power_result(self) -> None:
        # 指数本身不大（999），但结果约 10^998001 位，必须在计算前拦截
        with self.assertRaises(ToolExecutionError) as cm:
            self.calc("(10 ** 999) ** 999")
        self.assertIn("过大", str(cm.exception))

    def test_rejects_huge_integer_result(self) -> None:
        with self.assertRaises(ToolExecutionError) as cm:
            self.calc(" * ".join(["10 ** 900"] * 5))  # 4501 位整数
        self.assertIn("过大", str(cm.exception))

    def test_null_byte_in_expression(self) -> None:
        with self.assertRaises(ToolExecutionError):
            self.calc("1 +\x00 1")

    def test_math_domain_error(self) -> None:
        with self.assertRaises(ToolExecutionError):
            self.calc("sqrt(-1)")

    def test_too_long_expression(self) -> None:
        with self.assertRaises(ToolExecutionError):
            self.calc("1+" * 150 + "1")


if __name__ == "__main__":
    unittest.main()
