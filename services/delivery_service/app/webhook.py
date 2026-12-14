import asyncio
import ipaddress
import socket
import ssl
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

import h11
import httpx

MAX_RESPONSE_BYTES = 64 * 1024
DNS_TIMEOUT = 5.0


class UnsafeDestination(ValueError):
    pass


def _is_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


def parse_destination(url: str) -> tuple[str, int, str, str]:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as error:
        raise UnsafeDestination("Invalid webhook URL") from error
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise UnsafeDestination("Destination must be an HTTP(S) URL without credentials or fragments")
    host = parsed.hostname.rstrip(".").lower()
    if (
        host == "localhost"
        or host.endswith(".localhost")
        or host == "metadata.google.internal"
        or host.endswith(".metadata.google.internal")
    ):
        raise UnsafeDestination("Special-use webhook destinations are not allowed")
    effective_port = port or (443 if parsed.scheme == "https" else 80)
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"
    return host, effective_port, parsed.scheme, target


async def resolve_public_addresses(
    host: str,
    port: int,
    resolver: Callable[..., Awaitable[list[tuple]]] | None = None,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        addresses = [literal]
    else:
        getaddrinfo = resolver
        if getaddrinfo is None:
            getaddrinfo = asyncio.get_running_loop().getaddrinfo
        try:
            records = await asyncio.wait_for(
                getaddrinfo(host, port, type=socket.SOCK_STREAM),
                timeout=DNS_TIMEOUT,
            )
        except (OSError, asyncio.TimeoutError) as error:
            raise UnsafeDestination("Destination hostname could not be resolved") from error
        addresses = []
        for family, _, _, _, sockaddr in records:
            if family not in {socket.AF_INET, socket.AF_INET6}:
                continue
            raw_address = sockaddr[0]
            if "%" in raw_address:
                raise UnsafeDestination("Scoped IP destinations are not allowed")
            try:
                address = ipaddress.ip_address(raw_address)
            except ValueError as error:
                raise UnsafeDestination("Destination resolved to an invalid IP address") from error
            if address not in addresses:
                addresses.append(address)
    if not addresses or any(not _is_public_address(address) for address in addresses):
        raise UnsafeDestination("Private and non-public destinations are not allowed")
    return addresses


async def _open_pinned_connection(
    address: str,
    port: int,
    use_tls: bool,
    server_hostname: str,
    timeout: float,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    context = ssl.create_default_context() if use_tls else None
    return await asyncio.wait_for(
        asyncio.open_connection(
            host=address,
            port=port,
            ssl=context,
            server_hostname=server_hostname if use_tls else None,
        ),
        timeout=timeout,
    )


class PinnedWebhookTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        timeout: float,
        resolver: Callable[..., Awaitable[list[tuple]]] | None = None,
        connector: Callable[..., Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]] | None = None,
    ) -> None:
        self.timeout = timeout
        self.resolver = resolver
        self.connector = connector or _open_pinned_connection

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await asyncio.wait_for(self._handle_pinned_request(request), timeout=self.timeout)
        except asyncio.TimeoutError as error:
            raise httpx.TimeoutException("Webhook request timed out", request=request) from error

    async def _handle_pinned_request(self, request: httpx.Request) -> httpx.Response:
        try:
            host, port, scheme, target = parse_destination(str(request.url))
            addresses = await resolve_public_addresses(host, port, self.resolver)
        except UnsafeDestination as error:
            raise httpx.ConnectError(str(error), request=request) from error

        address = str(addresses[0])
        reader = None
        writer = None
        try:
            reader, writer = await asyncio.wait_for(
                self.connector(
                    address,
                    port,
                    scheme == "https",
                    host,
                    self.timeout,
                ),
                timeout=self.timeout,
            )
            outgoing = h11.Connection(h11.CLIENT)
            headers = [
                (name.lower(), value)
                for name, value in request.headers.raw
                if name.lower() not in {b"host", b"connection", b"content-length", b"transfer-encoding"}
            ]
            headers.extend(
                [
                    (b"host", request.url.netloc.decode("ascii")),
                    (b"content-length", str(len(await request.aread())).encode("ascii")),
                    (b"connection", b"close"),
                ]
            )
            body = await request.aread()
            writer.write(
                outgoing.send(
                    h11.Request(
                        method=request.method.encode("ascii"),
                        target=target.encode("ascii"),
                        headers=headers,
                    )
                )
            )
            if body:
                writer.write(outgoing.send(h11.Data(data=body)))
            writer.write(outgoing.send(h11.EndOfMessage()))
            await asyncio.wait_for(writer.drain(), timeout=self.timeout)

            response_connection = h11.Connection(h11.CLIENT)
            response_event = None
            response_body = bytearray()
            while True:
                data = await asyncio.wait_for(reader.read(65536), timeout=self.timeout)
                if not data:
                    response_connection.receive_data(b"")
                else:
                    response_connection.receive_data(data)
                event = response_connection.next_event()
                if event is h11.NEED_DATA:
                    continue
                if isinstance(event, h11.Response):
                    response_event = event
                elif isinstance(event, h11.Data):
                    response_body.extend(event.data)
                    if len(response_body) > MAX_RESPONSE_BYTES:
                        raise httpx.ReadError(
                            "Webhook response exceeded the configured size limit",
                            request=request,
                        )
                elif isinstance(event, h11.EndOfMessage):
                    break
                elif isinstance(event, h11.ConnectionClosed):
                    raise httpx.ReadError("Webhook closed the connection early", request=request)
            if response_event is None:
                raise httpx.ReadError("Webhook returned no HTTP response", request=request)
            response_headers = list(response_event.headers)
            if any(
                name.lower() == b"content-encoding" and value.lower() != b"identity"
                for name, value in response_headers
            ):
                raise httpx.ReadError("Compressed webhook responses are not supported", request=request)
            return httpx.Response(
                status_code=response_event.status_code,
                headers=response_headers,
                content=bytes(response_body),
                request=request,
            )
        except httpx.HTTPError:
            raise
        except (OSError, ssl.SSLError, asyncio.TimeoutError, h11.ProtocolError, UnicodeError) as error:
            raise httpx.ConnectError("Webhook connection failed", request=request) from error
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass


async def validate_destination(
    url: str,
    resolver: Callable[..., Awaitable[list[tuple]]] | None = None,
) -> None:
    host, port, _, _ = parse_destination(url)
    await resolve_public_addresses(host, port, resolver)


async def post_webhook(
    url: str,
    payload: dict,
    timeout: float,
    idempotency_key: str | None = None,
) -> httpx.Response:
    transport = PinnedWebhookTransport(timeout=timeout)
    async with httpx.AsyncClient(
        transport=transport,
        timeout=timeout,
        follow_redirects=False,
    ) as client:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        response = await client.post(url, json=payload, headers=headers)
        response.raise_for_status()
        return response
