"""Generate the stable, versioned HTTP contract shipped with the program."""
import json
from pathlib import Path

ROOT=Path(__file__).resolve().parent


def build():
    string={"type":"string"}
    object_schema={"type":"object"}
    schemas={
        "Snapshot":{"type":"object","required":["schema","revision","simulation","time","current","interfaces"],"properties":{
            "schema":{"type":"string","const":"halna.life.v1"},"revision":{"type":"integer"},"simulation":{"type":"boolean","const":True},
            "time":{"type":"object","required":["local","timezone","source"],"properties":{"local":{"type":"string","format":"date-time"},"timezone":{"const":"Asia/Shanghai"},"source":{"const":"system_clock"},"pending":{"type":"boolean"},"warning":{"type":["string","null"]}}},
            "current":{"type":"object","required":["name","location","items","start","end","progress"],"properties":{"name":string,"location":string,"items":{"type":"array","items":string},"start":{"type":"string","format":"date-time"},"end":{"type":"string","format":"date-time"},"progress":{"type":"number","minimum":0,"maximum":1}}},
            "last_meal":{"type":["object","null"]},"clothing":object_schema,"baby":object_schema,"mood":{"type":["object","null"],"description":"仅登记真实对话传入的情绪，不由生活活动计算或随时间衰减"},"condition":{"type":["object","null"],"description":"当前活动或已完成活动的短暂侧面状态；没有合适状态时为空"},"conversation":object_schema,"interfaces":object_schema}},
        "Command":{"type":"object","required":["request_id","kind"],"properties":{
            "request_id":{"type":"string","minLength":1,"maxLength":128,"description":"调用方生成；同一ID重试不重复执行，内容变化返回409"},
            "kind":{"enum":["interaction","emotion","activity","cancel_activity"]},
            "cause":{"type":"string","minLength":1,"maxLength":160},
            "valence_delta":{"type":"number","minimum":-.2,"maximum":.2},"arousal_delta":{"type":"number","minimum":-.2,"maximum":.2},
            "name":{"type":"string","minLength":1,"maxLength":80},"minutes":{"type":"integer","minimum":1,"maximum":180,"default":30}}},
        "Receipt":{"type":"object","required":["ok","request_id","revision","effective_at"],"properties":{"ok":{"const":True},"request_id":string,"revision":{"type":"integer"},"effective_at":{"type":"string","format":"date-time"}}},
        "Error":{"type":"object","required":["error"],"properties":{"error":string,"message":string}}
    }
    def response(schema,description="成功"):
        return {"description":description,"content":{"application/json":{"schema":schema}}}
    paths={}
    for route,summary,schema in [
        ("health","健康状态及连接标志",object_schema),
        ("snapshot","第一层完整状态；使用当前系统时间自动同步",{"$ref":"#/components/schemas/Snapshot"}),
        ("context","第一层短摘要；预留给Hermes临时上下文注入",object_schema),
        ("timeline","第二层日程；已发生和计划分开标记",object_schema),
        ("inventory","第三层库存；份、克、毫升分开计量",object_schema),
        ("objects","独立物品库；可按空间、分类、是否可手持筛选",object_schema),
        ("events","有顺序号的生活事件，用于增量同步",{"type":"array","items":object_schema}),
        ("rules","完整规则与菜谱；供按需查询",object_schema),
        ("openapi.json","接口规范",object_schema)]:
        op={"summary":summary,"responses":{"200":response(schema),"422":response({"$ref":"#/components/schemas/Error"},"参数错误")}}
        if route=="timeline":op["parameters"]=[{"name":"date","in":"query","schema":{"type":"string","format":"date"},"description":"默认为当前北京日期；范围为模拟日期前后一年"}]
        if route=="events":op["parameters"]=[{"name":"limit","in":"query","schema":{"type":"integer","minimum":1,"maximum":300,"default":50}}]
        if route=="objects":op["parameters"]=[{"name": "room", "in": "query", "schema": string}, {"name": "category", "in": "query", "schema": string}, {"name": "handheld", "in": "query", "schema": {"type": "string", "enum": ["true", "false"]}}]
        paths["/api/v1/"+route]={"get":op}
    paths["/api/v1/commands"]={"post":{"summary":"登记交流、情绪依据或临时活动；需幂等ID",
        "requestBody":{"required":True,"content":{"application/json":{"schema":{"$ref":"#/components/schemas/Command"}}}},
        "responses":{"200":response({"$ref":"#/components/schemas/Receipt"}),"409":response({"$ref":"#/components/schemas/Error"},"ID冲突或活动安排冲突"),"422":response({"$ref":"#/components/schemas/Error"},"命令无效")}}}
    paths["/api/v1/tick"]={"post":{"summary":"按真实系统时间同步；不登记用户交流",
        "requestBody":{"required":True,"content":{"application/json":{"schema":object_schema}}},"responses":{"200":response({"$ref":"#/components/schemas/Snapshot"})}}}
    doc={"openapi":"3.1.0","info":{"title":"Halna Life Program","version":"1.0.0","description":"独立生活程序；接口已预留，Hermes适配器尚未连接。默认仅监听本机。"},"servers":[{"url":"http://127.0.0.1:9120"}],"paths":paths,"components":{"schemas":schemas}}
    (ROOT/"openapi.json").write_text(json.dumps(doc,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")


if __name__=="__main__":build()
