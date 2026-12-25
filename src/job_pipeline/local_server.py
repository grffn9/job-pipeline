"""The HTTP server behind the app's own servers (ui.py's page, browser_proxy.py's proxy)."""

from __future__ import annotations

import socketserver
from http.server import ThreadingHTTPServer


class LocalServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        """Bind without HTTPServer's reverse lookup of the address's name (socket.getfqdn), which
        can take 35 seconds to fail on a Mac. It is only for server_name, which nothing here uses,
        so that is the address itself."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]
