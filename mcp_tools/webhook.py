import asyncio
import base64
import hmac
import json
import secrets
import socket
import threading
import time
from ipaddress import ip_address, ip_network

import aiohttp
from mcp.shared.exceptions import MCPError
from yarl import URL


_NON_PUBLIC = tuple(map(ip_network, (
    "192.0.0.0/24", "192.88.99.0/24", "2001::/23", "2002::/16", "3fff::/20",
)))


class _CallbackResolver(aiohttp.abc.AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        loop = asyncio.get_running_loop()
        result = loop.create_future()

        def complete(outcome):
            if result.done():
                return
            value, is_error = outcome
            if is_error:
                result.set_exception(value)
            else:
                result.set_result(value)

        def lookup():
            try:
                outcome = (socket.getaddrinfo(host, port, family, socket.SOCK_STREAM), False)
            except (OSError, UnicodeError) as exc:
                outcome = (exc, True)
            try:
                loop.call_soon_threadsafe(complete, outcome)
            except RuntimeError:
                pass

        # A daemon thread keeps a stalled system lookup from blocking asyncio.run shutdown.
        threading.Thread(target=lookup, daemon=True).start()
        try:
            answers = await asyncio.wait_for(result, timeout=10)
        except TimeoutError:
            raise TimeoutError("Callback lookup timed out.") from None
        except OSError:
            raise OSError("Callback lookup failed.") from None
        return [
            aiohttp.abc.ResolveResult(
                hostname=host, host=sockaddr[0], port=port, family=af,
                proto=proto or socket.IPPROTO_TCP,
                flags=socket.AI_NUMERICHOST,
            )
            for af, _, proto, _, sockaddr in answers
            if af in (socket.AF_INET, socket.AF_INET6)
        ]

    async def close(self):
        pass


def _public_socket(addr_info):
    # aiohttp dials this exact numeric address and keeps the URL host for TLS.
    address = ip_address(addr_info[4][0])
    if (
        not address.is_global or address.is_multicast or address.is_reserved
        or (address.version == 6 and address not in ip_network("2000::/3"))
        or any(address in network for network in _NON_PUBLIC)
    ):
        raise ValueError("Non-public callback address.")
    return socket.socket(*addr_info[:3])


async def _post(url: str, body: bytes, headers: dict, *, verification: bool) -> tuple[int, bytes]:
    target = URL(url, encoded=True)
    if (
        target.scheme != "https" or not target.host or "@" in target.raw_authority
        or "#" in url or not url.isascii() or not url.isprintable() or " " in url
    ):
        raise ValueError("Invalid callback URL.")
    connector = aiohttp.TCPConnector(
        resolver=_CallbackResolver(), use_dns_cache=False, socket_factory=_public_socket,
    )
    timeout = aiohttp.ClientTimeout(total=10, ceil_threshold=11)
    async with aiohttp.ClientSession(
        connector=connector, timeout=timeout, trust_env=False, auto_decompress=False
    ) as client:
        async with client.post(target, data=body, headers=headers, allow_redirects=False) as response:
            echo = bytearray()
            if verification and 200 <= response.status < 300:
                async for chunk in response.content.iter_chunked(4096):
                    echo.extend(chunk)
                    if len(echo) > 4096:
                        raise ValueError("Oversized verification response.")
            return response.status, bytes(echo)


def signing_key(secret: str) -> bytes:
    if secret.startswith("whsec_"):
        try:
            key = base64.b64decode(secret[6:], validate=True)
            if 24 <= len(key) <= 64:
                return key
        except ValueError:
            pass
    raise ValueError("Invalid webhook signing secret.")


def _send(subscription: dict, payload: dict, message_id: str, *, verification: bool) -> tuple[int, bytes]:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    if len(body) > 256 * 1024:
        raise ValueError("Webhook payload too large.")
    timestamp = str(int(time.time()))
    signed = f"{message_id}.{timestamp}.".encode() + body
    keys = [subscription["secret"]]
    if subscription.get("previous_secret"):
        keys.append(subscription["previous_secret"])
    signatures = [
        "v1," + base64.b64encode(hmac.digest(signing_key(key), signed, "sha256")).decode()
        for key in keys
    ]
    headers = {
        "Accept-Encoding": "identity",
        "Content-Type": "application/json",
        "webhook-id": message_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": " ".join(signatures),
        "X-MCP-Subscription-Id": subscription["_id"],
    }
    try:
        return asyncio.run(_post(subscription["url"], body, headers, verification=verification))
    except TimeoutError:
        raise TimeoutError("Callback timed out.") from None
    except (aiohttp.ClientError, OSError, ValueError):
        raise OSError("Callback request failed.") from None


def verify_callback(subscription: dict) -> None:
    challenge = secrets.token_urlsafe(32)
    payload = {"type": "verification", "challenge": challenge}
    try:
        status, body = _send(subscription, payload, secrets.token_hex(16), verification=True)
        if 200 <= status < 300:
            result = json.loads(body)
            echo = result.get("challenge") if isinstance(result, dict) else None
            if isinstance(echo, str) and hmac.compare_digest(echo.encode(), challenge.encode()):
                return
        reason = "challenge_failed"
    except TimeoutError:
        reason = "timeout"
    except OSError:
        reason = "connection_failed"
    except (ValueError, RecursionError):
        reason = "challenge_failed"
    raise MCPError(-32015, "Callback verification failed.", {"reason": reason})


def send_event(subscription: dict, event: dict) -> int:
    status, _ = _send(subscription, event, event["eventId"], verification=False)
    return status
