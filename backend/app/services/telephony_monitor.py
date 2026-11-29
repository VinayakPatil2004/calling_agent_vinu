"""
Telephony Live Monitor Service.
Broadcasts real-time events from incoming mobile telephone calls (via Exotel / VoiceLink)
to web dashboard clients for live monitoring, transcript display, and map synchronization.
"""
import asyncio
import logging
from typing import Set, Dict, Any
from fastapi import WebSocket

logger = logging.getLogger("citylinc.telephony.monitor")


class TelephonyMonitorBroadcaster:
    """Manages active web dashboard WebSocket connections and broadcasts telephony events."""

    def __init__(self):
        self._clients: Set[WebSocket] = set()

    async def register(self, websocket: WebSocket):
        self._clients.add(websocket)
        logger.info(f"[TelephonyMonitor] Dashboard viewer connected. Total active viewers: {len(self._clients)}")

    def unregister(self, websocket: WebSocket):
        self._clients.discard(websocket)
        logger.info(f"[TelephonyMonitor] Dashboard viewer disconnected. Remaining: {len(self._clients)}")

    async def broadcast(self, event_data: Dict[str, Any]):
        """Dispatches an event payload to all connected dashboard clients."""
        if not self._clients:
            return

        dead_clients = set()
        for client in list(self._clients):
            try:
                await client.send_json(event_data)
            except Exception:
                dead_clients.add(client)

        for dead in dead_clients:
            self._clients.discard(dead)


telephony_monitor = TelephonyMonitorBroadcaster()
