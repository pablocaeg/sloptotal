"""URL scans only ever connect to public addresses.

The checked address is the one dialled: a hostname that answers with a public
address first and an internal one later (DNS rebinding) must not get through.
Most tests script the resolver and record what is dialled, without network; the
last ones use real sockets on this machine.
"""

import asyncio
import socket

import httpx
import pytest

from app import scraper
from app.scraper import _fetch, _public_addresses

PUBLIC = "93.184.216.34"
PUBLIC_2 = "93.184.216.35"
PUBLIC_V6 = "2606:4700:4700::1111"
PRIVATE = "10.0.0.5"


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/health",
        "http://localhost/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://[::1]/",
        "http://[::ffff:10.0.0.5]/",
        "http://0.0.0.0/",
        "http://2130706433/",  # 127.0.0.1 as one number
        "file:///etc/passwd",
        "ftp://example.com/",
    ],
)
async def test_rejects_non_public_urls(url):
    with pytest.raises(ValueError):
        await _public_addresses(url)
    with pytest.raises(ValueError):
        await _fetch(url)


async def test_allows_public_ip():
    assert await _public_addresses("https://1.1.1.1/") == ["1.1.1.1"]


@pytest.fixture
def dns(monkeypatch):
    """Script DNS answers per host. Each lookup takes the next; the last repeats."""
    answers: dict[str, list[list[str]]] = {}
    lookups: list[str] = []

    async def getaddrinfo(loop, host, port, **kwargs):
        lookups.append(host)
        queue = answers[host]
        found = queue.pop(0) if len(queue) > 1 else queue[0]
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0)) for ip in found
        ]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)
    answers["lookups"] = lookups  # type: ignore[assignment]
    return answers


@pytest.fixture
def dialled(monkeypatch):
    """Record the requests that reach the socket layer and answer them."""
    sent: list[httpx.Request] = []
    replies: dict[str, httpx.Response | Exception] = {}

    async def send(self, request):
        sent.append(request)
        reply = replies.get(request.url.host, httpx.Response(200, text="ok"))
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return sent, replies


async def test_connects_to_the_address_that_was_checked(dns, dialled):
    sent, _ = dialled
    dns["site.example"] = [[PUBLIC], [PRIVATE]]

    response = await _fetch("https://site.example:8443/a?b=c")

    assert response.text == "ok"
    assert dns["lookups"] == ["site.example"]  # one lookup, nothing left to flip
    assert str(sent[0].url) == f"https://{PUBLIC}:8443/a?b=c"
    assert sent[0].headers["host"] == "site.example:8443"
    assert sent[0].extensions["sni_hostname"] == "site.example"
    assert str(response.url) == "https://site.example:8443/a?b=c"


async def test_one_private_answer_rejects_the_host(dns, dialled):
    dns["mixed.example"] = [[PUBLIC, PRIVATE]]
    with pytest.raises(ValueError, match="private"):
        await _fetch("http://mixed.example/")
    assert dialled[0] == []


async def test_redirect_hops_are_checked_too(dns, dialled):
    sent, replies = dialled
    dns["site.example"] = [[PUBLIC]]
    dns["inside.example"] = [[PRIVATE]]
    replies[PUBLIC] = httpx.Response(
        302, headers={"location": "http://inside.example/"}
    )
    with pytest.raises(ValueError, match="private"):
        await _fetch("http://site.example/")
    assert [r.url.host for r in sent] == [PUBLIC]


async def test_same_host_rebinding_between_hops(dns, dialled):
    sent, replies = dialled
    dns["site.example"] = [[PUBLIC], [PRIVATE]]
    replies[PUBLIC] = httpx.Response(302, headers={"location": "/next"})
    with pytest.raises(ValueError, match="private"):
        await _fetch("http://site.example/")
    assert [r.url.host for r in sent] == [PUBLIC]


async def test_next_address_when_one_does_not_answer(dns, dialled):
    sent, replies = dialled
    dns["site.example"] = [[PUBLIC_V6, PUBLIC_2]]
    replies[PUBLIC_V6] = httpx.ConnectError("no route")
    assert (await _fetch("http://site.example/")).text == "ok"
    assert [r.url.host for r in sent] == [PUBLIC_V6, PUBLIC_2]
    assert str(sent[0].url) == f"http://[{PUBLIC_V6}]/"


async def _serve(handler):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def test_rebinding_never_reaches_a_real_local_service(monkeypatch):
    """Real sockets: the flip that used to read an internal page connects nowhere."""
    hits = []

    async def internal(reader, writer):
        hits.append(await reader.readline())
        body = b"internal secret"
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body
        )
        await writer.drain()
        writer.close()

    server, port = await _serve(internal)
    loop = asyncio.get_running_loop()
    real = loop.getaddrinfo
    calls = []

    async def flipping(host, port_, **kwargs):
        if host != "rebind.example":
            return await real(host, port_, **kwargs)
        calls.append(host)
        ip = PUBLIC if len(calls) == 1 else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port_ or 0))]

    async def refuse(sock, address):  # the public address never leaves this machine
        if address[0] == PUBLIC:
            raise ConnectionRefusedError
        return await real_connect(sock, address)

    real_connect = loop.sock_connect
    monkeypatch.setattr(loop, "getaddrinfo", flipping)
    monkeypatch.setattr(loop, "sock_connect", refuse)
    async with server:
        with pytest.raises((ValueError, httpx.HTTPError)):
            await asyncio.wait_for(_fetch(f"http://rebind.example:{port}/"), 20)
    assert hits == []


async def test_opt_out_still_scans_an_intranet(monkeypatch):
    async def page(reader, writer):
        await reader.readline()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\nintranet")
        await writer.drain()
        writer.close()

    monkeypatch.setattr(scraper, "ALLOW_PRIVATE_URLS", True)
    server, port = await _serve(page)
    async with server:
        assert (await _fetch(f"http://127.0.0.1:{port}/")).text == "intranet"
