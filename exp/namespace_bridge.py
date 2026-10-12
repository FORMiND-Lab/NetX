"""Local HTTP transport inside a network namespace with no external route."""

import select
import socket
import socketserver
import subprocess
import sys
import threading


def forward(left, right):
    while True:
        ready, _, _ = select.select([left, right], [], [], 120)
        if not ready:
            return
        for source in ready:
            data = source.recv(65536)
            if not data:
                return
            (right if source is left else left).sendall(data)


class Relay(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as upstream:
                upstream.connect("/relay/api.sock")
                forward(self.request, upstream)
        except (OSError, ConnectionError):
            pass


if __name__ == "__main__":
    with socketserver.ThreadingTCPServer(("127.0.0.1", 8787), Relay) as server:
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run(sys.argv[1:], check=False)
        finally:
            server.shutdown()
    raise SystemExit(result.returncode)
