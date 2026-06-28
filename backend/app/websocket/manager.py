import asyncio
import json
import logging
from typing import Dict, Set

from fastapi import WebSocket
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import settings

logger = logging.getLogger(__name__)
BUILD_EVENTS_CHANNEL = "wally:build-events"


class ConnectionManager:
    def __init__(self) -> None:
        self.active_connections: Dict[str, Set[WebSocket]] = {}

    async def connect(self, websocket: WebSocket, user_id: str) -> None:
        """Accept connection and register user."""
        await websocket.accept()
        if user_id not in self.active_connections:
            self.active_connections[user_id] = set()
        self.active_connections[user_id].add(websocket)

    def disconnect(self, websocket: WebSocket, user_id: str) -> None:
        """Remove connection."""
        if user_id in self.active_connections:
            self.active_connections[user_id].discard(websocket)
            if not self.active_connections[user_id]:
                del self.active_connections[user_id]

    async def send_personal_message(self, message: dict, user_id: str) -> None:
        """Send message to specific user's all connections."""
        if user_id not in self.active_connections:
            return
        for websocket in list(self.active_connections[user_id]):
            try:
                await websocket.send_text(json.dumps(message))
            except Exception:
                self.active_connections[user_id].discard(websocket)

    async def broadcast(self, message: dict) -> None:
        """Send message to all connected users."""
        for user_id, websockets in self.active_connections.items():
            for websocket in list(websockets):
                try:
                    await websocket.send_text(json.dumps(message))
                except Exception:
                    self.active_connections[user_id].discard(websocket)


ws_manager = ConnectionManager()


async def send_build_event(message: dict, user_id: str) -> None:
    if not settings.use_build_worker:
        await ws_manager.send_personal_message(message, user_id)
        return

    try:
        async with Redis.from_url(settings.REDIS_URL) as redis:
            await redis.publish(BUILD_EVENTS_CHANNEL, json.dumps({"user_id": user_id, "message": message}))
    except RedisError:
        logger.warning("Could not publish build status to Redis")


async def relay_build_events() -> None:
    while True:
        try:
            async with Redis.from_url(settings.REDIS_URL) as redis, redis.pubsub() as subscriber:
                await subscriber.subscribe(BUILD_EVENTS_CHANNEL)
                async for event in subscriber.listen():
                    if event["type"] == "message":
                        data = json.loads(event["data"])
                        await ws_manager.send_personal_message(data["message"], data["user_id"])
        except RedisError:
            logger.warning("Build status relay disconnected from Redis")
            await asyncio.sleep(2)
