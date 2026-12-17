"""The wire protocol shared by the reverse-connection listener (on the PC)
and the reverse dialer (inside the container).

Why this design (from the research):
- Length-prefixed frames: a 4-byte big-endian unsigned length, then a JSON
  payload. `recv()` is not guaranteed to return a whole message, so we loop
  until we have exactly N bytes, and we reject an absurd length before
  allocating, so a peer cannot force a huge buffer. An empty read means the
  socket was closed.
- Mutual HMAC challenge-response handshake: each side proves it knows the
  shared token without ever sending it. Both nonces and a per-direction label
  are bound into each MAC, so a response from one direction cannot be
  reflected back in the other.

This module is pure standard library, so the same file runs inside the
container image and on the host.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import socket
import struct
from typing import Any

PROTOCOL_VERSION = 1
_LEN = struct.Struct("!I")                 # 4-byte big-endian unsigned length
MAX_MSG_BYTES = 64 * 1024 * 1024           # reject frames larger than this
NONCE_BYTES = 32


class WireError(Exception):
    """Base class for protocol-level failures."""


class ConnectionClosed(WireError):
    """The peer closed the connection (or a read returned 0 bytes)."""


class ProtocolError(WireError):
    """A frame was malformed, oversized, or not the expected shape."""


class AuthError(WireError):
    """The handshake failed: wrong token, bad MAC, or version mismatch."""


# --------------------------------------------------------------------------
# Framing
# --------------------------------------------------------------------------

def _recvall(sock: socket.socket, n: int) -> bytes:
    """Read exactly n bytes, or raise ConnectionClosed if the socket ends."""
    chunks = bytearray()
    while len(chunks) < n:
        chunk = sock.recv(n - len(chunks))
        if not chunk:
            raise ConnectionClosed("peer closed the connection")
        chunks.extend(chunk)
    return bytes(chunks)


def send_msg(sock: socket.socket, obj: Any) -> None:
    """Send one JSON object as a length-prefixed frame."""
    payload = json.dumps(obj).encode("utf-8")
    if len(payload) > MAX_MSG_BYTES:
        raise ProtocolError(f"outgoing frame too large: {len(payload)} bytes")
    sock.sendall(_LEN.pack(len(payload)) + payload)


def recv_msg(sock: socket.socket) -> Any:
    """Receive one length-prefixed JSON frame."""
    (length,) = _LEN.unpack(_recvall(sock, _LEN.size))
    if length > MAX_MSG_BYTES:
        raise ProtocolError(f"incoming frame too large: {length} bytes")
    try:
        return json.loads(_recvall(sock, length).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ProtocolError(f"bad frame: {e}") from e


# --------------------------------------------------------------------------
# Mutual HMAC handshake
# --------------------------------------------------------------------------

def _mac(token: str, label: bytes, *nonces: bytes) -> str:
    msg = label + b"|" + b"|".join(nonces)
    return hmac.new(token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def server_handshake(sock: socket.socket, token: str) -> None:
    """PC/listener side. Challenge the dialer, verify its MAC, then prove our
    own knowledge of the token back to it. Raises AuthError on any mismatch."""
    nonce_s = os.urandom(NONCE_BYTES)
    send_msg(sock, {"type": "hello", "v": PROTOCOL_VERSION, "nonce": nonce_s.hex()})

    auth = recv_msg(sock)
    if not isinstance(auth, dict) or auth.get("type") != "auth":
        raise ProtocolError("expected an auth frame from the dialer")
    try:
        nonce_c = bytes.fromhex(auth["nonce"])
        their_mac = auth["mac"]
    except (KeyError, ValueError) as e:
        raise ProtocolError(f"malformed auth frame: {e}") from e

    expected = _mac(token, b"client-auth", nonce_s, nonce_c)
    if not hmac.compare_digest(expected, str(their_mac)):
        send_msg(sock, {"type": "auth_fail"})
        raise AuthError("dialer presented an invalid token")

    send_msg(sock, {"type": "auth_ok", "mac": _mac(token, b"server-auth", nonce_c, nonce_s)})


def client_handshake(sock: socket.socket, token: str) -> None:
    """Container/dialer side. Answer the challenge and verify the server's
    reply, so a rogue listener that lacks the token is rejected too."""
    hello = recv_msg(sock)
    if not isinstance(hello, dict) or hello.get("type") != "hello":
        raise ProtocolError("expected a hello frame from the listener")
    if hello.get("v") != PROTOCOL_VERSION:
        raise AuthError(f"protocol version mismatch: peer sent {hello.get('v')}")
    try:
        nonce_s = bytes.fromhex(hello["nonce"])
    except (KeyError, ValueError) as e:
        raise ProtocolError(f"malformed hello frame: {e}") from e

    nonce_c = os.urandom(NONCE_BYTES)
    send_msg(sock, {"type": "auth", "nonce": nonce_c.hex(),
                    "mac": _mac(token, b"client-auth", nonce_s, nonce_c)})

    reply = recv_msg(sock)
    if not isinstance(reply, dict) or reply.get("type") != "auth_ok":
        raise AuthError("listener rejected our token or sent an unexpected reply")
    expected = _mac(token, b"server-auth", nonce_c, nonce_s)
    if not hmac.compare_digest(expected, str(reply.get("mac", ""))):
        raise AuthError("listener failed to prove it knows the token (possible MITM)")
