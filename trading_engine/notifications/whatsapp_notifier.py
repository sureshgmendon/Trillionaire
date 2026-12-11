"""
Trillionaire Algo Engine - Admin WhatsApp Alert Notifier
Supports CallMeBot (HTTP GET) and Meta WhatsApp Cloud API (HTTP POST)
for 24/7 Base Bible Watchdog violations and one-click UI connectivity tests.
"""

from datetime import datetime
from typing import Any, Dict, Optional
import httpx
from loguru import logger

from config.settings import settings
from shared.constants import IST_TZ


class WhatsAppNotifier:
    """Dispatches plain-English admin alerts over WhatsApp via CallMeBot or Meta Cloud API."""

    def __init__(
        self,
        phone: Optional[str] = None,
        provider: Optional[str] = None,
        api_key: Optional[str] = None,
        enabled: Optional[bool] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self._explicit_phone = phone
        self._explicit_provider = provider
        self._explicit_api_key = api_key
        self._explicit_enabled = enabled
        self._http_client = http_client

    def _resolve_config(self) -> Dict[str, Any]:
        phone = (self._explicit_phone if self._explicit_phone is not None else settings.whatsapp_phone or "").strip()
        provider = (
            self._explicit_provider
            if self._explicit_provider is not None
            else getattr(settings, "whatsapp_provider", "callmebot") or "callmebot"
        ).strip().lower()
        api_key = (self._explicit_api_key if self._explicit_api_key is not None else settings.whatsapp_api_key or "").strip()
        enabled = (
            self._explicit_enabled
            if self._explicit_enabled is not None
            else bool(getattr(settings, "whatsapp_alerts_enabled", False))
        )
        return {
            "phone": phone,
            "provider": provider if provider in ("callmebot", "meta_cloud") else "callmebot",
            "api_key": api_key,
            "enabled": enabled,
        }

    async def send_alert(
        self,
        message: str,
        force: bool = False,
        phone_override: Optional[str] = None,
        provider_override: Optional[str] = None,
        api_key_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Sends a plain-English WhatsApp message.
        When `force=True` (e.g. Test WhatsApp button), sends even if alerts toggle is currently OFF.
        """
        cfg = self._resolve_config()
        phone = (phone_override if phone_override is not None else cfg["phone"]).strip()
        provider = (provider_override if provider_override is not None else cfg["provider"]).strip().lower()
        api_key = (api_key_override if api_key_override is not None else cfg["api_key"]).strip()
        enabled = cfg["enabled"]

        if not force and not enabled:
            return {"sent": False, "provider": provider, "reason": "whatsapp_alerts_enabled is OFF"}

        if not phone or not api_key:
            return {"sent": False, "provider": provider, "reason": "Missing WhatsApp phone or API key"}

        now_str = datetime.now(IST_TZ).strftime("%H:%M:%S IST")
        full_text = f"[Trillionaire {now_str}] {message}"

        try:
            if provider == "meta_cloud":
                url = f"https://graph.facebook.com/v19.0/{phone.lstrip('+')}/messages"
                headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
                body = {
                    "messaging_product": "whatsapp",
                    "to": phone.lstrip("+"),
                    "type": "text",
                    "text": {"body": full_text[:1024]},
                }
                if self._http_client is not None:
                    resp = await self._http_client.post(url, headers=headers, json=body, timeout=10.0)
                else:
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        resp = await client.post(url, headers=headers, json=body)
            else:
                url = "https://api.callmebot.com/whatsapp.php"
                params = {
                    "phone": phone,
                    "text": full_text[:1024],
                    "apikey": api_key,
                }
                if self._http_client is not None:
                    resp = await self._http_client.get(url, params=params, timeout=10.0)
                else:
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        resp = await client.get(url, params=params)

            if 200 <= resp.status_code < 300:
                logger.info(f"[WHATSAPP SENT] Delivered alert via {provider} to {phone[:4]}***")
                return {"sent": True, "provider": provider, "status_code": resp.status_code}
            else:
                logger.warning(f"[WHATSAPP ERROR] {provider} HTTP {resp.status_code}: {resp.text[:200]}")
                return {
                    "sent": False,
                    "provider": provider,
                    "status_code": resp.status_code,
                    "reason": f"HTTP {resp.status_code}",
                }
        except Exception as exc:
            logger.error(f"[WHATSAPP EXCEPTION] {provider} delivery failed: {exc}")
            return {"sent": False, "provider": provider, "reason": str(exc)}
