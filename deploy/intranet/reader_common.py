"""Platform-independent transport, TLS/intranet boundary, and config helpers shared by readers."""
from datetime import datetime, timezone
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
from urllib import parse, request

PROTOCOL = "huaxia.qidian.v1"

INTRANET_SUBNETS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def encode(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ReceiverTlsError(ValueError):
    """A fixed error code safe to show in collector status."""


def intranet_address(address):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or any(ip in network for network in INTRANET_SUBNETS)


class IntranetConnection(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        if not intranet_address(self.sock.getpeername()[0]):
            self.close()
            raise ReceiverTlsError("RECEIVER_HTTP_REQUIRES_PRIVATE_ADDRESS")


class IntranetHTTP(request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(IntranetConnection, req)


def validate_receiver_url(url, error_cls=ValueError):
    target = parse.urlsplit(url)
    if (
        target.scheme not in {"https", "http"}
        or not target.hostname
        or target.username is not None
        or target.password is not None
        or target.fragment
        or target.query
        or not target.path
        or re.search(r"[\x00-\x20\x7f]", url)
    ):
        raise error_cls("RECEIVER_URL_INVALID")
    target.port
    return target


def valid_ascii_token(token):
    return bool(token) and all(33 <= ord(c) <= 126 for c in token)


class Sender:
    def __init__(self, cfg):
        self.cfg = cfg
        cert = os.environ.get("RECEIVER_CLIENT_CERT")
        key = os.environ.get("RECEIVER_CLIENT_KEY")
        if bool(cert) != bool(key):
            raise ReceiverTlsError("RECEIVER_CLIENT_CERT_AND_KEY_REQUIRED")
        tls = ssl.create_default_context(cafile=str(cfg.ca) if cfg.ca else None)
        if cert:
            if parse.urlsplit(cfg.url).scheme != "https":
                raise ReceiverTlsError("RECEIVER_CLIENT_CERT_REQUIRES_HTTPS")
            if not Path(cert).is_absolute() or not Path(key).is_absolute():
                raise ReceiverTlsError("RECEIVER_CLIENT_CERT_AND_KEY_PATH_INVALID")
            try:
                tls.load_cert_chain(cert, key, password=b"")
            except OSError:
                raise ReceiverTlsError("RECEIVER_CLIENT_CERT_OR_KEY_UNUSABLE") from None
        self.http = request.build_opener(
            request.ProxyHandler({}),
            NoRedirect(),
            IntranetHTTP(),
            request.HTTPSHandler(context=tls),
        )

    def send(self, payload):
        body = json.loads(payload)
        req = request.Request(
            self.cfg.url,
            data=payload.encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.cfg.token},
        )
        with self.http.open(req, timeout=45) as response:
            data = response.read(8193)
        if len(data) > 8192:
            raise ValueError("RECEIVER_ACK_TOO_LARGE")
        ack = json.loads(data)
        if (
            not isinstance(ack, dict)
            or ack.get("accepted") is not True
            or any(ack.get(k) != body[k] for k in ("protocol", "source_id", "batch_id"))
        ):
            raise ValueError("RECEIVER_ACK_MISMATCH")
