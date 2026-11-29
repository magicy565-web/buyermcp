"""Operator-enrolled, public HTTPS endpoints only; pin DNS for each request."""
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
from uuid import UUID
from urllib.parse import urlsplit

PROTOCOL = "buyer-merchant.v1"
MAX_RESPONSE_BYTES = 256 * 1024
MAX_AGENTS = 20


def endpoint_parts(endpoint):
    if (not isinstance(endpoint, str) or len(endpoint) > 2048
            or any(c.isspace() or ord(c) < 32 for c in endpoint) or "\\" in endpoint):
        raise ValueError("Invalid registered merchant endpoint")
    url = urlsplit(endpoint)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.password is not None or url.fragment or url.query or "%" in url.netloc):
        raise ValueError("Merchant endpoint must be HTTPS without credentials, query or fragment")
    try:
        port = 443 if url.port is None else url.port
        host = url.hostname.encode("idna").decode("ascii")
    except (ValueError, UnicodeError) as exc:
        raise ValueError("Invalid merchant hostname or port") from exc
    if not 1 <= port <= 65535:
        raise ValueError("Invalid merchant port")
    return url, host, port


def public_addresses(host, port):
    addresses = list(dict.fromkeys(info[4][0] for info in
                                  socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
    if not addresses or any(not ipaddress.ip_address(address).is_global
                            or ipaddress.ip_address(address).is_multicast
                            or getattr(ipaddress.ip_address(address), 'is_site_local', False)
                            for address in addresses):
        raise ValueError("Merchant endpoint must resolve only to public IP addresses")
    return addresses


def load_agents():
    raw = json.loads(os.environ.get("BUYER_MERCHANT_AGENTS_JSON", "[]"))
    if not isinstance(raw, list) or len(raw) > MAX_AGENTS:
        raise ValueError("Invalid merchant registry (maximum 20 entries)")
    agents = {}
    supplier_ids = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Invalid merchant registry entry")
        if item.get("enabled") is not True or item.get("verified") is not True:
            continue
        agent_id = item.get("agent_id")
        if not isinstance(agent_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", agent_id):
            raise ValueError("Invalid registered agent_id")
        if agent_id in agents:
            raise ValueError("Duplicate merchant agent_id")
        endpoint = item.get("endpoint")
        endpoint_parts(endpoint)
        name = item.get("merchant_name")
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise ValueError("Invalid merchant_name")
        token_env = item.get("token_env")
        if not isinstance(token_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", token_env):
            raise ValueError("Invalid token_env")
        token = os.environ.get(token_env)
        if not token or len(token) < 32 or any(ord(c) < 33 or ord(c) > 126 for c in token):
            raise ValueError(f"Missing or invalid credential for registered agent {agent_id}")
        try:
            supplier_id = str(UUID(item["supplier_id"]))
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ValueError("A registered merchant must bind an existing supplier UUID") from exc
        if supplier_id in supplier_ids:
            raise ValueError("Duplicate merchant supplier binding")
        supplier_ids.add(supplier_id)
        agents[agent_id] = {"agent_id": agent_id, "merchant_name": name,
                            "supplier_id": supplier_id, "endpoint": endpoint, "token": token}
    return agents


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port, address):
        super().__init__(host, port, timeout=3, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        # Connect to the checked numeric address, while preserving TLS SNI and
        # certificate validation against the original registered hostname.
        sock = socket.create_connection((self.address, self.port), timeout=self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
            self.sock.settimeout(8)
        except BaseException:
            sock.close()
            raise


def https_rpc(agent, operation, request_id, payload):
    url, host, port = endpoint_parts(agent["endpoint"])
    addresses = public_addresses(host, port)
    connection = _PinnedHTTPSConnection(host, port, addresses[0])
    active_socket = []
    # No proxy environment, redirects, response URLs or second DNS lookup.
    # OS resolver timeouts apply before this bounded transport interval.
    def expire():
        # HTTPConnection may relinquish its socket to a Connection: close
        # response before the body is read. Keep the original reference too.
        sock = active_socket[0] if active_socket else connection.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()

    timer = threading.Timer(12, expire)
    timer.daemon = True
    timer.start()
    try:
        body = json.dumps({"protocol": PROTOCOL, "operation": operation,
                           "request_id": request_id, "payload": payload},
                          ensure_ascii=False, allow_nan=False).encode("utf-8")
        connection.request("POST", url.path or "/", body=body, headers={
            "Authorization": "Bearer " + agent["token"],
            "Idempotency-Key": request_id + ":" + operation,
            "Content-Type": "application/json", "Accept": "application/json",
        })
        active_socket.append(connection.sock)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("Merchant endpoint returned non-200 status")
        if response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise ValueError("Merchant endpoint must return JSON")
        if response.getheader("Content-Encoding", "identity") != "identity":
            raise ValueError("Encoded merchant responses are not supported")
        data = response.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise ValueError("Merchant response exceeds size limit")
        return json.loads(data)
    finally:
        timer.cancel()
        connection.close()
