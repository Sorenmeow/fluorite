"""DNS resolution that ignores the hosts file.

The hosts-file capture mode redirects Roblox domains to 127.0.0.1, so the
upstream address has to be resolved out-of-band. We query public resolvers
directly over UDP and fall back to DNS-over-HTTPS.
"""

from __future__ import annotations

import http.client
import os
import random
import socket
import ssl
import struct
import threading
import time
from typing import Iterable

DEFAULT_SERVERS = ("1.1.1.1", "8.8.8.8", "9.9.9.9")
LOOPBACK = {"127.0.0.1", "::1", "0.0.0.0"}


class ResolverError(RuntimeError):
    pass


class Resolver:
    def __init__(
        self,
        servers: Iterable[str] | None = None,
        ttl: int = 120,
        log=None,
        timeout: float = 2.5,
    ) -> None:
        self.servers = [s for s in (servers or DEFAULT_SERVERS) if s]
        self.ttl = max(10, int(ttl))
        self.log = log
        self.timeout = timeout
        self._cache: dict[str, tuple[float, list[str]]] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ public
    def resolve(self, host: str, force: bool = False) -> list[str]:
        host = host.strip().lower().rstrip(".")
        if not host:
            raise ResolverError("empty hostname")
        if host in ("localhost",):
            return ["127.0.0.1"]
        try:
            import ipaddress

            ipaddress.ip_address(host)
            return [host]
        except ValueError:
            pass

        now = time.time()
        if not force:
            with self._lock:
                hit = self._cache.get(host)
                if hit and hit[0] > now and hit[1]:
                    return list(hit[1])

        addresses = self._query_all(host)
        if not addresses:
            addresses = self._system_lookup(host)
        if not addresses:
            raise ResolverError(f"could not resolve {host}")

        with self._lock:
            self._cache[host] = (now + self.ttl, list(addresses))
        return addresses

    def resolve_one(self, host: str, force: bool = False) -> str:
        addresses = self.resolve(host, force=force)
        # Rotate slightly so a dead CDN edge is not sticky forever.
        return random.choice(addresses[:4])

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    # ------------------------------------------------------------------- query
    def _query_all(self, host: str) -> list[str]:
        for server in self.servers:
            try:
                addresses = self._udp_query(server, host)
                if addresses:
                    return addresses
            except Exception as exc:
                if self.log:
                    self.log.debug(f"DNS {server} failed for {host}: {exc}")
        try:
            addresses = self._doh_query(host)
            if addresses:
                return addresses
        except Exception as exc:
            if self.log:
                self.log.debug(f"DoH failed for {host}: {exc}")
        return []

    def _build_query(self, host: str) -> tuple[int, bytes]:
        txid = random.randint(0, 0xFFFF)
        query = struct.pack("!HHHHHH", txid, 0x0100, 1, 0, 0, 0)
        for label in host.rstrip(".").split("."):
            encoded = label.encode("idna")[:63]
            query += bytes([len(encoded)]) + encoded
        query += b"\x00" + struct.pack("!HH", 1, 1)  # A / IN
        return txid, query

    def _udp_query(self, server: str, host: str) -> list[str]:
        txid, query = self._build_query(host)
        family = socket.AF_INET6 if ":" in server else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_DGRAM)
        try:
            sock.settimeout(self.timeout)
            sock.sendto(query, (server, 53))
            response, _ = sock.recvfrom(4096)
        finally:
            sock.close()
        return self._parse_response(response, txid)

    def _doh_query(self, host: str) -> list[str]:
        txid, query = self._build_query(host)
        ctx = ssl.create_default_context()
        conn = http.client.HTTPSConnection(
            "cloudflare-dns.com", 443, timeout=self.timeout, context=ctx
        )
        try:
            conn.request(
                "POST",
                "/dns-query",
                body=query,
                headers={
                    "Content-Type": "application/dns-message",
                    "Accept": "application/dns-message",
                },
            )
            resp = conn.getresponse()
            body = resp.read()
            if resp.status != 200:
                raise ResolverError(f"DoH HTTP {resp.status}")
        finally:
            conn.close()
        return self._parse_response(body, txid)

    @staticmethod
    def _skip_name(data: bytes, pos: int) -> int:
        while pos < len(data):
            length = data[pos]
            if length == 0:
                return pos + 1
            if length & 0xC0 == 0xC0:
                return pos + 2
            pos += 1 + length
        return pos

    def _parse_response(self, data: bytes, txid: int) -> list[str]:
        if len(data) < 12:
            return []
        rid, flags, qdcount, ancount, _, _ = struct.unpack("!HHHHHH", data[:12])
        if rid != txid or not (flags & 0x8000):
            return []
        rcode = flags & 0x000F
        if rcode != 0:
            return []
        pos = 12
        for _ in range(qdcount):
            pos = self._skip_name(data, pos) + 4
        addresses: list[str] = []
        for _ in range(ancount):
            pos = self._skip_name(data, pos)
            if pos + 10 > len(data):
                break
            rtype, rclass, _ttl, rdlength = struct.unpack("!HHIH", data[pos : pos + 10])
            pos += 10
            if rtype == 1 and rclass == 1 and rdlength == 4 and pos + 4 <= len(data):
                addresses.append(socket.inet_ntoa(data[pos : pos + 4]))
            pos += rdlength
        return [ip for ip in addresses if ip not in LOOPBACK]

    def _system_lookup(self, host: str) -> list[str]:
        try:
            infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except OSError:
            return []
        found: list[str] = []
        for info in infos:
            ip = info[4][0]
            if ip not in LOOPBACK and ip not in found:
                found.append(ip)
        return found
