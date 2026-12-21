"""Локальный CONNECT-релей для `api.render.com` (обход блокировки сети, L42-замер).

Сеть пользователя не пускает TCP до штатного anycast-адреса `api.render.com`
(216.24.57.6), а другие edge-адреса Cloudflare с тем же SNI отвечают 200.
Релей поднимается на 127.0.0.1 и отправляет только `api.render.com` на рабочий
edge; остальные хосты — обычным резолвом. Никаких прав и системных файлов не
трогает. Запуск:

    python3 scripts/_render_edge_proxy.py --port 8791

и рядом: `HTTPS_PROXY=http://127.0.0.1:8791 factory deploy real-11`.
"""

from __future__ import annotations

import argparse
import select
import socket
import socketserver

EDGE_IP = "104.18.0.1"
FORCE_HOSTS = {"api.render.com": EDGE_IP}


class _Proxy(socketserver.BaseRequestHandler):
    def handle(self) -> None:  # noqa: D102 — socketserver API
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.request.recv(4096)
            if not chunk:
                return
            head += chunk
        first = head.split(b"\r\n", 1)[0].decode("latin-1")
        parts = first.split(" ", 2)
        if len(parts) < 2 or parts[0].upper() != "CONNECT":
            self.request.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            return
        host, _, port = parts[1].partition(":")
        ip = FORCE_HOSTS.get(host)
        if not ip:
            try:
                ip = socket.gethostbyname(host)
            except OSError:
                self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                return
        try:
            upstream = socket.create_connection((ip, int(port or 443)), timeout=20)
        except OSError:
            self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            return
        self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        self._pump(upstream)

    def _pump(self, upstream: socket.socket) -> None:
        socks = [self.request, upstream]
        try:
            while True:
                ready, _, _ = select.select(socks, [], [], 60)
                if not ready:
                    break
                for src in ready:
                    data = src.recv(65536)
                    if not data:
                        return
                    (upstream if src is self.request else self.request).sendall(data)
        except OSError:
            pass
        finally:
            try:
                upstream.close()
            except OSError:
                pass


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8791)
    args = ap.parse_args()
    with _Server(("127.0.0.1", args.port), _Proxy) as srv:
        print(f"CONNECT-релей на 127.0.0.1:{args.port} (api.render.com -> {EDGE_IP})", flush=True)
        srv.serve_forever()


if __name__ == "__main__":
    main()
