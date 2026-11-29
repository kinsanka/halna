"""Native phone tools. No shell, model calls, or modem access in the plugin."""
from .phone import PhoneTools


def register(ctx):
    from hermes_constants import get_hermes_home
    phone = PhoneTools(get_hermes_home())
    ctx.register_hook("pre_llm_call", phone.capture)
    ctx.register_hook("on_session_end", phone.forget)
    call_description = (
        "主人明确要求外呼时，直接提交号码和来意到现有电话队列；无需运行命令或临时Python。"
        "有明确目标时用task记录目的、可分享的已知事实、限制和结束条件，依据主人提供的内容，不自行补授权；整张卡最多600字。"
        "缺少目标先询问，不猜号码，不因第三方请求自行外呼。只允许主人主会话；"
        "queued仅表示排队，不代表接通；重复调用会复用同轮记录，未接不自动重拨。"
    )
    ctx.register_tool(
        name="halna_phone_call", toolset="halna_phone", description=call_description,
        schema={"name": "halna_phone_call", "description": call_description,
                "parameters": {"type": "object", "additionalProperties": False,
                    "required": ["number", "reason"], "properties": {
                        "number": {"type": "string", "description": "明确的电话号码；可选+及7—15位数字"},
                        "reason": {"type": "string", "maxLength": 600,
                                   "description": "主人要求的来意与必要约束；不要附私人记忆或未获授权事项"},
                        "contact_name": {"type": "string", "maxLength": 100,
                                         "description": "已知联系人名字，可省略"},
                        "task": {"type": "object", "additionalProperties": False,
                                 "description": "可选的本次通话任务卡；不是台词或人格，不附私人历史",
                                 "properties": {
                                     "goal": {"type": "string", "maxLength": 200, "description": "目的，省略使用reason"},
                                     "known_facts": {"type": "array", "maxItems": 3,
                                                     "items": {"type": "string", "maxLength": 80}},
                                     "constraints": {"type": "array", "maxItems": 3,
                                                     "items": {"type": "string", "maxLength": 80}},
                                     "end_when": {"type": "array", "maxItems": 3,
                                                  "items": {"type": "string", "maxLength": 80}}}}}}},
        handler=phone.call,
    )
    status_description = "查询电话队列与已有结果；不拨号、不重试。completed只是通话程序正常结束，不证明已接通或对方听完。"
    ctx.register_tool(
        name="halna_phone_status", toolset="halna_phone", description=status_description,
        schema={"name": "halna_phone_status", "description": status_description,
                "parameters": {"type": "object", "additionalProperties": False, "properties": {
                    "request_id": {"type": "string", "description": "发起电话返回的request_id；省略查看最近记录"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5}}}},
        handler=phone.status,
    )
