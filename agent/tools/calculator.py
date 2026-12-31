"""calculator：基于 AST 的安全数学表达式求值器（不使用 eval）。"""

from __future__ import annotations

import ast
import math
import operator
import warnings
from typing import Any, Callable

from ..errors import ToolExecutionError
from .base import Tool, ToolContext, ToolSpec


class CalculatorTool(Tool):
    MAX_LENGTH = 200
    MAX_EXPONENT = 1000
    MAX_POWER_DIGITS = 1000  # 幂运算结果最多约 1000 位十进制
    MAX_RESULT_BITS = 14000  # 约 4200 位十进制，低于 Python int->str 的 4300 位限制

    _BIN_OPS: dict[type, Callable[[Any, Any], Any]] = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv,
        ast.Mod: operator.mod,
    }
    _UNARY_OPS: dict[type, Callable[[Any], Any]] = {
        ast.UAdd: operator.pos,
        ast.USub: operator.neg,
    }
    _FUNCTIONS: dict[str, Callable[..., Any]] = {
        "abs": abs,
        "round": round,
        "min": min,
        "max": max,
        "sqrt": math.sqrt,
        "sin": math.sin,
        "cos": math.cos,
        "tan": math.tan,
        "log": math.log,
        "log10": math.log10,
        "exp": math.exp,
        "floor": math.floor,
        "ceil": math.ceil,
    }
    _CONSTANTS: dict[str, float] = {"pi": math.pi, "e": math.e}

    spec = ToolSpec(
        name="calculator",
        description=(
            "计算数学表达式并返回结果。支持 + - * / // % **、括号、常用函数"
            "（sqrt, abs, round, min, max, sin, cos, tan, log, log10, exp, floor, ceil）"
            "和常量 pi、e。例如 '(12 + 8) * 3'、'sqrt(16) + 2**3'。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "expression": {
                    "type": "string",
                    "description": "要计算的数学表达式，例如 '(12 + 8) * 3'",
                    "minLength": 1,
                    "maxLength": 200,
                }
            },
            "required": ["expression"],
            "additionalProperties": False,
        },
        idempotent=True,
    )

    def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> str:
        expression = arguments["expression"].strip()
        if not expression:
            raise ToolExecutionError("表达式不能为空")
        if len(expression) > self.MAX_LENGTH:
            raise ToolExecutionError(f"表达式过长（最多 {self.MAX_LENGTH} 个字符）")

        try:
            # 表达式里出现非法转义（如 "\c"）时 ast.parse 会发 SyntaxWarning，这里静默处理
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                tree = ast.parse(expression, mode="eval")
        except (SyntaxError, ValueError) as exc:
            message = exc.msg if isinstance(exc, SyntaxError) else str(exc)
            raise ToolExecutionError(f"表达式语法错误: {message}") from exc

        try:
            value = self._eval(tree.body)
        except ToolExecutionError:
            raise
        except ZeroDivisionError as exc:
            raise ToolExecutionError("除数不能为 0") from exc
        except OverflowError as exc:
            raise ToolExecutionError("数值溢出") from exc
        except (ValueError, TypeError, RecursionError) as exc:
            raise ToolExecutionError(f"数学计算错误: {exc}") from exc

        if isinstance(value, complex):
            raise ToolExecutionError("结果不是实数")
        if isinstance(value, int) and value.bit_length() > self.MAX_RESULT_BITS:
            # Python 3.11+ 对超长整数转字符串有 4300 位限制，这里提前拦截避免 ValueError
            raise ToolExecutionError("计算结果过大，已拒绝输出")
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ToolExecutionError("结果不是有限数值")
            if value.is_integer() and abs(value) < 1e15:
                return str(int(value))
            return f"{value:.10g}"
        return str(value)

    def _eval(self, node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            # bool 是 int 的子类，需要显式排除 True/False
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ToolExecutionError("表达式只能包含数字常量")
            return node.value

        if isinstance(node, ast.Name):
            if node.id in self._CONSTANTS:
                return self._CONSTANTS[node.id]
            raise ToolExecutionError(f"未知标识符: {node.id}")

        if isinstance(node, ast.UnaryOp):
            operand = self._eval(node.operand)
            op = self._UNARY_OPS.get(type(node.op))
            if op is None:
                raise ToolExecutionError("不支持的一元运算符")
            return op(operand)

        if isinstance(node, ast.BinOp):
            left = self._eval(node.left)
            right = self._eval(node.right)
            if isinstance(node.op, ast.Pow):
                # 防止 9**9**9 这类指数爆炸拖垮进程
                if abs(right) > self.MAX_EXPONENT:
                    raise ToolExecutionError(f"指数绝对值不能超过 {self.MAX_EXPONENT}")
                # 防止 (10**999)**999 这类「指数不大但结果巨大」的表达式
                if abs(left) > 1:
                    if isinstance(left, int):
                        log10_left = left.bit_length() * 0.3010299956639812
                    else:
                        log10_left = math.log10(abs(left))
                    if abs(right) * log10_left > self.MAX_POWER_DIGITS:
                        raise ToolExecutionError("幂运算结果过大，已拒绝计算")
                return left**right
            op = self._BIN_OPS.get(type(node.op))
            if op is None:
                raise ToolExecutionError("不支持的运算符")
            return op(left, right)

        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in self._FUNCTIONS:
                raise ToolExecutionError("不支持的函数调用")
            if node.keywords:
                raise ToolExecutionError("函数调用不支持关键字参数")
            fn = self._FUNCTIONS[node.func.id]
            args = [self._eval(arg) for arg in node.args]
            return fn(*args)

        raise ToolExecutionError(f"不支持的表达式语法: {type(node).__name__}")
