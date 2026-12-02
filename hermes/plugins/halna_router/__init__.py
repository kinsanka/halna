"""Profile plugin; never patches Hermes or replaces its history engine."""
from pathlib import Path
from .router import Router


def register(ctx):
    from hermes_constants import get_hermes_home
    router = Router(
        Path(get_hermes_home()) / "plugins" / "halna_router" / "state",
        work_model=ctx.get_config("work_model", "gpt-6.2-sol"),
        adult_model=ctx.get_config("adult_model", "grok-4.7"),
        classifier_model=ctx.get_config("classifier_model", "gpt-6.2-sol"),
        classifier_effort=ctx.get_config("classifier_effort", "low"),
        classifier_timeout=ctx.get_config("classifier_timeout", 12),
        idle_seconds=ctx.get_config("idle_seconds", 1800),
        voice_model=ctx.get_config("voice_model", "gpt-6.2-sol"),
        voice_pending_dir=Path(get_hermes_home()) / "assistant" / "calls" / "待处理",
    )
    ctx.register_hook("pre_llm_call", router.capture)
    ctx.register_middleware("llm_execution", router.execute)
