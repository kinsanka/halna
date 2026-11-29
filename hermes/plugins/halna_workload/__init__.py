"""Register native Codex web search and optional routing for distinct workloads."""
from pathlib import Path

from .router import WorkloadRouter
from .search import DelegatedOpenAISearch


def register(ctx):
    from hermes_constants import get_hermes_home

    daily_model = ctx.get_config("daily_model", "gpt-6.2-sol")
    deep_model = ctx.get_config("deep_model", "gpt-6.2-sol")
    if daily_model != deep_model:
        router = WorkloadRouter(
            Path(get_hermes_home()) / "plugins" / "halna_workload" / "state",
            daily_model=daily_model,
            deep_model=deep_model,
            classifier_model=ctx.get_config("classifier_model", "gpt-6.2-sol"),
        )
        ctx.register_hook("pre_llm_call", router.capture)
        ctx.register_middleware("llm_execution", router.execute)
    ctx.register_web_search_provider(DelegatedOpenAISearch(
        model=ctx.get_config("search_model", "gpt-6.2-sol"),
    ))
