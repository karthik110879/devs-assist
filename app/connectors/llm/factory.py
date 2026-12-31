from collections.abc import Callable

from asyncpg import Pool

from app.connectors.base import ConnectorNotConfigured
from app.connectors.llm.base import ModelAdapter
from app.connectors.llm.limits import LimitedModel
from app.core.config import LlmProvider, Settings


def create_chat_model(settings: Settings, pool: Callable[[], Pool | None]) -> LimitedModel:
    """Build the configured model. `pool` is called per request, for the daily count."""
    api_key = settings.llm_api_key
    model = settings.llm_model_name
    if api_key is None or model is None:
        raise ConnectorNotConfigured
    adapter = _adapter_class(settings.llm_provider)(
        api_key=api_key.get_secret_value(),
        model=model,
        effort=settings.llm_reasoning_effort,
        max_output_tokens=settings.llm_max_output_tokens,
    )
    return LimitedModel(
        adapter,
        per_minute=settings.llm_requests_per_minute,
        per_day=settings.llm_requests_per_day,
        pool=pool,
    )


def _adapter_class(provider: LlmProvider) -> Callable[..., ModelAdapter]:
    # Imported on demand. Each SDK takes up to a few seconds to load.
    if provider == "gemini":
        from app.connectors.llm.gemini import GeminiModel

        return GeminiModel
    if provider == "openai":
        from app.connectors.llm.openai import OpenAIModel

        return OpenAIModel
    from app.connectors.llm.anthropic import AnthropicModel

    return AnthropicModel
