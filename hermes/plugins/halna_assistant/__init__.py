"""Record human replies after native authorization, without adding a tool schema."""
import os

from .assistant import Assistant, human_text


def register(ctx):
    from hermes_constants import get_hermes_home
    assistant = Assistant(get_hermes_home())

    def capture(*, user_message="", platform="", sender_id="", parent_session_id="", **kwargs):
        if parent_session_id or not assistant.is_owner(platform, sender_id):
            return
        text = human_text(user_message).strip()
        if os.environ.get("HALNA_PHONE_FRONTEND") == "1":
            if os.environ.get("HALNA_PHONE_OWNER") != "1":
                return
            if text.startswith(("【通话开始】", "【电话连接事件】", "【通话中飞书事件】")):
                return
        if not text:
            return
        result = assistant.reply(text)
        if result:
            return {"context": "贴身助手控制已执行：" + result}

    ctx.register_hook("pre_llm_call", capture)
