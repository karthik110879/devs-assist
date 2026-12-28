from app.connectors.registry import ConnectorRegistry
from app.core.config import Settings
from app.modules.health.schemas import ConnectorCheck, LiveResponse, ReadyResponse


def live_status(settings: Settings) -> LiveResponse:
    return LiveResponse(status="ok", service=settings.app_name)


async def ready_status(registry: ConnectorRegistry, settings: Settings) -> ReadyResponse:
    raw_checks = await registry.check(timeout=settings.health_check_timeout_seconds)
    checks = {name: ConnectorCheck.model_validate(payload) for name, payload in raw_checks.items()}
    failed = any(check.status == "failed" for check in checks.values())
    return ReadyResponse(
        status="unavailable" if failed else "ok",
        service=settings.app_name,
        checks=checks,
    )
