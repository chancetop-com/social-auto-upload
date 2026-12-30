"""Spawn target kept independent of fixtures that import the current gateway."""
from pathlib import Path
import signal
import sys


def serve(public, private, tls, source):
    """Inject real SIGTERM at the HTTP boundary, just before admitting a tagged request."""
    if source:
        sys.path.insert(0, str(source))
    import sau_gateway.__main__ as loaded

    if source:
        assert Path(loaded.__file__).resolve() == (source / "sau_gateway/__main__.py").resolve()
    server = loaded.GatewayServer(private.getsockname()[1])
    server.config.ssl_certfile, server.config.ssl_keyfile = map(str, tls)
    server.config.access_log = False
    app = server.config.app

    async def receive_request(scope, receive, send):
        if (b"x-test-retire", b"1") in scope.get("headers", ()):
            signal.raise_signal(signal.SIGTERM)
        await app(scope, receive, send)

    server.config.app = receive_request
    server.run(sockets=[public, private])
