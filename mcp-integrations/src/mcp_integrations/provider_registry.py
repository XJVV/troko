from __future__ import annotations
import logging
from .providers import GoogleCalendarProvider, WhatsAppCloudProvider

logger=logging.getLogger(__name__)

class ProviderRegistry:
    def __init__(self): self.providers={"google_calendar":GoogleCalendarProvider(),"whatsapp":WhatsAppCloudProvider()}
    async def initialize(self):
        for provider in self.providers.values():
            try: await provider.initialize()
            except Exception as exc:
                logger.warning("Integration provider %s is unavailable: %s", type(provider).__name__, type(exc).__name__)
    async def close(self):
        for provider in self.providers.values(): await provider.close()
