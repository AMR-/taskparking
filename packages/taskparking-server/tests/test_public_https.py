import socket
from types import SimpleNamespace

import pytest

from taskparking_server import callbacks


def test_stored_https_rejects_mixed_dns_and_rechecks_at_delivery(monkeypatch):
    addresses = ["93.184.216.34"]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_kw: [(0, 0, 0, "", (ip, 443)) for ip in addresses])
    url = "https://receiver.example.org/capability"
    callbacks.validate_public_https(url, ("receiver.example.org",))
    with pytest.raises(callbacks.CallbackRejected, match="not allowed"):
        callbacks.validate_public_https(url, ("other.example.org",))
    addresses.append("::ffff:169.254.169.254")
    with pytest.raises(callbacks.CallbackRejected, match="non-public"):
        callbacks.post_public_https(url, b"{}", {})
    with pytest.raises(callbacks.CallbackRejected, match="absolute HTTPS"):
        callbacks.validate_public_https("http://receiver.example.org")


def test_stored_https_pins_ip_and_never_follows_redirect(monkeypatch):
    events = []
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda host, *_a, **_kw: events.append(("lookup", host)) or
                        [(0, 0, 0, "", ("93.184.216.34", 443))])
    sock = SimpleNamespace(settimeout=lambda _: None, connect=lambda addr: events.append(("connect", addr)),
                           close=lambda: None)
    monkeypatch.setattr(socket, "socket", lambda *_: sock)
    monkeypatch.setattr(callbacks.ssl, "create_default_context", lambda: SimpleNamespace(
        wrap_socket=lambda _, server_hostname: events.append(("tls", server_hostname)) or sock))

    def request(method, path, *, body, headers):
        events.append((method, path, headers["Host"], body))

    monkeypatch.setattr(callbacks.http.client, "HTTPConnection", lambda *_a, **_kw: SimpleNamespace(
        request=request, getresponse=lambda: SimpleNamespace(status=302)))
    assert callbacks.post_public_https("https://receiver.example.org:444/hook?k=x", b"{}", {}) == 302
    assert events == [("lookup", "receiver.example.org"), ("connect", ("93.184.216.34", 444)),
                      ("tls", "receiver.example.org"), ("POST", "/hook?k=x", "receiver.example.org:444", b"{}")]
