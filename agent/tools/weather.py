"""weather：mock 天气查询工具（确定性假数据，不访问外网）。"""

from __future__ import annotations

from typing import Any

from .base import Tool, ToolContext, ToolSpec

# 城市 -> 今天/明天/后天: (天气, 最低温, 最高温, 风)
_WEATHER: dict[str, list[tuple[str, int, int, str]]] = {
    "北京": [("晴", 8, 18, "西北风 3 级"), ("多云", 6, 16, "北风 2 级"), ("晴", 7, 17, "南风 2 级")],
    "上海": [("小雨", 14, 20, "东风 3 级"), ("阴", 13, 19, "东北风 2 级"), ("多云", 15, 22, "东南风 2 级")],
    "广州": [("多云", 21, 28, "微风"), ("阵雨", 20, 26, "南风 2 级"), ("晴", 21, 29, "微风")],
    "厦门": [("晴", 19, 26, "东南风 3 级"), ("多云", 20, 27, "东风 2 级"), ("阵雨", 19, 25, "南风 2 级")],
    "深圳": [("多云", 21, 27, "东风 2 级"), ("晴", 22, 28, "微风"), ("雷阵雨", 21, 26, "南风 3 级")],
    "杭州": [("阴", 13, 19, "北风 2 级"), ("小雨", 12, 17, "东北风 3 级"), ("多云", 14, 21, "东风 2 级")],
    "成都": [("阴", 12, 17, "微风"), ("小雨", 11, 15, "北风 2 级"), ("多云", 12, 18, "微风")],
}
_DAYS = ["今天", "明天", "后天"]


class WeatherTool(Tool):
    spec = ToolSpec(
        name="weather",
        description="查询指定城市今天/明天/后天的天气（mock 数据）。支持城市：北京、上海、广州、厦门、深圳、杭州、成都。",
        parameters={
            "type": "object",
            "properties": {
                "city": {
                    "type": "string",
                    "description": "城市名称，例如 '北京'",
                    "minLength": 1,
                    "maxLength": 20,
                },
                "day": {
                    "type": "string",
                    "description": "查询哪一天，默认 '今天'",
                    "enum": _DAYS,
                },
            },
            "required": ["city"],
            "additionalProperties": False,
        },
        idempotent=True,
    )

    def execute(self, arguments: dict[str, Any], ctx: ToolContext) -> str:
        city = arguments["city"].strip()
        day = arguments.get("day", "今天")
        if city not in _WEATHER:
            return f"暂未收录城市「{city}」的天气数据（当前支持：{'、'.join(_WEATHER)}）。"
        condition, low, high, wind = _WEATHER[city][_DAYS.index(day)]
        return f"{city}{day}天气：{condition}，气温 {low}~{high}℃，{wind}。"
