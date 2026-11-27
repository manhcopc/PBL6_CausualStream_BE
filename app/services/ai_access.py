from app.core.config import Settings


def cloudflare_access_headers(settings: Settings) -> dict[str, str]:
    client_id = (
        settings.cloudflare_access_client_id.get_secret_value()
        if settings.cloudflare_access_client_id else ""
    )
    client_secret = (
        settings.cloudflare_access_client_secret.get_secret_value()
        if settings.cloudflare_access_client_secret else ""
    )
    if not client_id or not client_secret:
        return {}
    return {
        "CF-Access-Client-Id": client_id,
        "CF-Access-Client-Secret": client_secret,
    }
