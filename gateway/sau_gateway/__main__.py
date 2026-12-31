import argparse
import asyncio
import os
import socket

import uvicorn

from .app import create_apps
from .database import downgrade, downgrade_revisions, migrate


class GatewayServer(uvicorn.Server):
    def __init__(self, internal_port):
        self.stopping = asyncio.Event()
        public, internal = create_apps(self.stopping)

        async def dispatch(scope, receive, send):
            # Only the local socket accepted by Uvicorn determines the route set.
            # The public app also owns the single shared Redis listener's lifespan.
            private_connection = scope["type"] == "http" and scope["server"][1] == internal_port
            app = internal if private_connection else public
            await app(scope, receive, send)

        super().__init__(uvicorn.Config(dispatch, timeout_graceful_shutdown=20))

    def handle_exit(self, sig, frame):
        # Stop granting work immediately. Uvicorn closes listeners on its next tick.
        self.stopping.set()
        super().handle_exit(sig, frame)

    async def shutdown(self, sockets=None):
        # Uvicorn waits for open HTTP requests before ASGI lifespan shutdown.
        self.stopping.set()
        await super().shutdown(sockets=sockets)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["downgrade", "migrate", "serve"])
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", default=8080, type=int)
    parser.add_argument("--internal-port", default=8081, type=int)
    rollback = parser.add_argument_group("downgrade options")
    rollback.add_argument("--revision", help="Full Alembic revision ID (downgrade only)")
    args = parser.parse_args()
    if args.command == "downgrade":
        allowed = downgrade_revisions()
        if args.revision not in allowed:
            parser.error("downgrade requires --revision with a full ID from: " + ", ".join(allowed))
    elif args.revision is not None:
        parser.error("--revision is only valid with downgrade")

    dsn = os.environ["GATEWAY_DATABASE_URL"]
    if args.command == "downgrade":
        downgrade(dsn, args.revision)
        return
    if args.command == "migrate":
        try:
            migrate(dsn)
        except Exception as exc:
            # Driver messages can echo the connection string into the job log.
            raise SystemExit(f"Gateway migration failed ({type(exc).__name__})") from None
        return

    family = socket.AF_INET6 if ":" in args.host else socket.AF_INET
    with socket.create_server((args.host, args.port), family=family) as public:
        with socket.create_server((args.host, args.internal_port), family=family) as internal:
            GatewayServer(internal.getsockname()[1]).run(sockets=[public, internal])


if __name__ == "__main__":
    main()
