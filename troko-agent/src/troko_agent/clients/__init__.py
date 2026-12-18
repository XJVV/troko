"""Software clients for Troko Desk (shared WebSocket client, GUI, and hardware simulator)."""

from troko_agent.clients.gui import GuiClientController, LocalGuiHttpServer
from troko_agent.clients.hardware import HardwareDeskClient, HardwareSimulator, HardwareTelemetry
from troko_agent.clients.ws_client import TrokoWSClient

__all__ = [
    "GuiClientController",
    "HardwareDeskClient",
    "HardwareSimulator",
    "HardwareTelemetry",
    "LocalGuiHttpServer",
    "TrokoWSClient",
]
