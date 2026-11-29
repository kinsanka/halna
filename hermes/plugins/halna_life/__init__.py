"""Native Hermes adapter; the HTTP life service remains independent."""
from .client import LifeClient


def register(ctx):
    client = LifeClient(ctx.get_config("timeout_seconds", 0.8))
    ctx.register_hook("pre_llm_call", client.capture)
    ctx.register_tool(
        name="halna_life_query", toolset="halna_life",
        description="按需查看生活模拟的日程、库存、附近物品或活动记录；当前状态已自动提供，无需每轮调用。",
        schema={
            "name":"halna_life_query",
            "description":"仅在需要生活细节时查询；不执行真实购买或修改情绪。",
            "parameters":{
                "type":"object", "required":["section"],
                "properties":{
                    "section":{"type":"string", "enum":["current", "today", "inventory", "objects", "events"],
                               "description":"current 仅用于显式刷新当前状态；today 查日程；inventory 查库存；objects 查物品；events 查近期事件。"},
                    "date":{"type":"string", "description":"日程日期 YYYY-MM-DD；省略时为今天"},
                    "room":{"type":"string", "description":"objects 查询的空间筛选，如卧室、厨房"},
                    "category":{"type":"string", "description":"objects 查询的物品分类筛选"},
                    "handheld":{"type":"boolean", "description":"objects 查询是否可手持；省略时不限"},
                    "limit":{"type":"integer", "minimum":1, "maximum":50, "default":12,
                             "description":"events 返回条数，默认12，最多50；物品查询尽量先筛选空间或分类。"}
                }, "additionalProperties":False
            }
        }, handler=client.query,
    )
