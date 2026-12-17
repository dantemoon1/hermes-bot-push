"""Optional LAN announcement for one explicitly configured, signed-in Webapp.

No discovery dependencies or network access on a default install. The gateway
owns the worker; the same module can run on the host of a bridged container.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import os
import socket
import threading

_LOG = logging.getLogger("hermes_bot_push")
_TYPE = "_hermie._tcp.local."
_NETWORKS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def _endpoint(value):
    host, _, text = value.partition(":")
    try:
        ip = ipaddress.IPv4Address(host)
        port = int(text)
    except ValueError:
        return None
    if str(ip) != host or not any(ip in net for net in _NETWORKS):
        return None
    if not 0 < port <= 65535 or str(port) != text:
        return None
    return host, port


def _local(host):
    # Verify ownership before contacting the Webapp, including after DHCP changes.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as check:
            check.bind((host, 0))
        return True
    except OSError:
        return False


def _ready(host, port):
    # Exact local address only. No proxy, redirects, login, or response logging.
    connection = http.client.HTTPConnection(host, port, timeout=3)
    try:
        connection.request("GET", "/api/status")
        response = connection.getresponse()
        if response.status != 200:
            return False
        status = json.loads(response.read(65536))
        return (isinstance(status, dict) and isinstance(status.get("version"), str)
                and bool(status["version"]) and status.get("auth_required") is True
                and status.get("gateway_running") is not False)
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def _publish(endpoint, stop, zeroconf):
    host, port = endpoint
    if not _local(host):
        raise ValueError("The configured Webapp address is not assigned to this host.")
    # Restrict announcements to the interface owning this exact address.
    # A random SRV target avoids sending the machine name in the record.
    import secrets
    service = zeroconf.ServiceInfo(
        _TYPE, "Hermes Server." + _TYPE, parsed_addresses=[host], port=port,
        properties={"v": "1", "kind": "server", "ip": host, "port": str(port)},
        server="hermie-" + secrets.token_hex(6) + ".local.",
    )
    with zeroconf.Zeroconf(interfaces=[host], ip_version=zeroconf.IPVersion.V4Only) as lan:
        visible = False
        try:
            while not stop.is_set():
                if not _local(host):
                    break
                ready = _ready(host, port)
                if stop.is_set():
                    break
                if ready and not visible:
                    lan.register_service(service, allow_name_change=True)
                    visible = True
                elif visible and not ready:
                    lan.unregister_service(service)
                    visible = False
                stop.wait(30)
        finally:
            if visible:
                lan.unregister_service(service)


def _serve(endpoint, stop, in_gateway):
    try:
        if in_gateway:
            from .running import _restarted_gateway_pid
            # Plugin registration can precede gateway startup. Exclude the
            # terminal, dashboard and other short-lived plugin hosts.
            for _ in range(12):
                pid = _restarted_gateway_pid()
                if pid == os.getpid():
                    break
                if pid or stop.wait(5):
                    return
            else:
                return
        if stop.is_set():
            return
        import zeroconf
        _publish(endpoint, stop, zeroconf)
    except ImportError:
        _LOG.warning("Hermie nearby requires the optional zeroconf package.")
    except Exception as error:
        _LOG.warning("Hermie nearby stopped (%s).", type(error).__name__)


def start():
    endpoint = _endpoint(os.environ.get("HERMIE_NEARBY", ""))
    if not endpoint:
        return None
    stop = threading.Event()
    thread = threading.Thread(target=_serve, args=(endpoint, stop, True), daemon=True, name="Hermie nearby")
    thread.start()
    return stop.set


if __name__ == "__main__":
    value = _endpoint(os.environ.get("HERMIE_NEARBY", ""))
    if not value:
        raise SystemExit("Set HERMIE_NEARBY to this computer’s private IPv4 address and Webapp port.")
    try:
        _serve(value, threading.Event(), False)
    except KeyboardInterrupt:
        pass
