"""Minimal Telegram Bot API client (stdlib only, outbound HTTPS)."""
import json
import urllib.error
import urllib.request


class TelegramError(Exception):
    pass


class Bot:
    def __init__(self, token: str, api_base: str = "https://api.telegram.org"):
        self._url = f"{api_base.rstrip('/')}/bot{token}/"

    def call(self, method: str, _http_timeout: float = 30, **params):
        body = json.dumps({k: v for k, v in params.items() if v is not None}).encode()
        req = urllib.request.Request(
            self._url + method, data=body, headers={"Content-Type": "application/json"}
        )
        # Errors never include the URL: it contains the bot token.
        try:
            with urllib.request.urlopen(req, timeout=_http_timeout) as r:
                data = json.load(r)
        except urllib.error.HTTPError as e:
            try:
                data = json.load(e)
            except Exception:
                raise TelegramError(f"{method}: HTTP {e.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise TelegramError(f"{method}: network error: {reason}") from None
        if not data.get("ok"):
            raise TelegramError(f"{method}: {data.get('description', 'unknown error')}")
        return data["result"]
