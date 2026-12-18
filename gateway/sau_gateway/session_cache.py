"""Redis read-through cache for kiosk-style session tokens.

Kiosk keeps sessions in its database and caches them for 30 minutes. The cache is
only an optimization: a miss, an unavailable Redis or malformed data falls back
to PostgreSQL, which remains the source of truth.
"""
import json
import os
from uuid import UUID

from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from redis.exceptions import RedisError


class SessionCache:
    def __init__(self):
        url = os.environ.get("GATEWAY_REDIS_URL")
        channel = os.environ.get("GATEWAY_REDIS_CHANNEL", "publish-task-gateway")
        self.prefix = os.environ.get("GATEWAY_SESSION_CACHE_PREFIX", channel + ":session:")
        self.ttl = int(os.environ.get("GATEWAY_SESSION_CACHE_SECONDS", 1800))
        if self.ttl < 0:
            raise ValueError("GATEWAY_SESSION_CACHE_SECONDS must not be negative")
        self.redis = (
            Redis.from_url(url, socket_connect_timeout=.25, socket_timeout=.25,
                           retry=Retry(NoBackoff(), 0))
            if url
            else None
        )

    def get(self, token):
        if self.redis is None or not self.ttl:
            return None
        try:
            raw = self.redis.get(self.prefix + str(token))
            if raw is None:
                return None
            value = json.loads(raw)
            return {"token": UUID(value["token"]), "deviceId": UUID(value["deviceId"])}
        except (RedisError, OSError, ValueError, KeyError, TypeError):
            return None

    def put(self, session):
        if self.redis is None or not self.ttl:
            return
        try:
            self.redis.set(
                self.prefix + str(session["token"]),
                json.dumps({"token": str(session["token"]), "deviceId": str(session["deviceId"])}),
                ex=self.ttl,
            )
        except (RedisError, OSError):
            pass

    def close(self):
        if self.redis is not None:
            self.redis.close()
