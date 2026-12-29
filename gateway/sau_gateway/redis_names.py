"""Redis Pub/Sub spans logical databases. Each environment needs its own server."""
import os


def redis_channel():
    channel = os.environ.get("GATEWAY_REDIS_CHANNEL", "")
    if os.environ.get("GATEWAY_REDIS_URL"):
        prefix, _, topic = channel.partition(":")
        if prefix != "postiz" or not topic or topic.startswith("postiz:"):
            raise ValueError("Set GATEWAY_REDIS_CHANNEL with exactly one postiz: prefix")
    return channel
