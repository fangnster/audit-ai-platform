"""Allow this lab's loopback PostgreSQL/Redis, block Python network egress."""

import ipaddress
import socket

original_connect = socket.socket.connect
original_connect_ex = socket.socket.connect_ex
original_getaddrinfo = socket.getaddrinfo


def allowed(address):
    if isinstance(address, str):
        return  # Unix socket
    host = address[0]
    if host == "localhost":
        return
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    raise RuntimeError("AuditAI lab blocks non-loopback network access")


def connect(self, address):
    allowed(address)
    return original_connect(self, address)


def connect_ex(self, address):
    allowed(address)
    return original_connect_ex(self, address)


def getaddrinfo(host, port, *args, **kwargs):
    allowed((host, port))
    return original_getaddrinfo(host, port, *args, **kwargs)


socket.socket.connect = connect
socket.socket.connect_ex = connect_ex
socket.getaddrinfo = getaddrinfo
socket._audit_flow_loopback_only = True
