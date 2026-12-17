"""Optional mutual-TLS contexts for the reverse connection.

Self-signed setup, per the research: there is no public CA, so each side
loads the *other* side's certificate as its trust anchor, and the listener
requires a client certificate. Generate the two cert/key pairs with
`scripts/gen_certs.sh`.

TLS is optional. Without it the channel still authenticates with the HMAC
handshake in `wire.py`, but it is not encrypted, so use plaintext only on
loopback or a trusted LAN.
"""

from __future__ import annotations

import ssl


def server_context(certfile: str, keyfile: str, client_cert: str) -> ssl.SSLContext:
    """For the PC/listener. Presents `certfile`, and requires the dialer to
    present a certificate that `client_cert` signs or equals."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cafile=client_cert)
    return ctx


def client_context(server_cert: str, certfile: str, keyfile: str) -> ssl.SSLContext:
    """For the container/dialer. Trusts `server_cert` as its CA and presents
    its own `certfile`. Hostname checks are off because the certs are pinned
    by trust anchor, not issued for a DNS name."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cafile=server_cert)
    ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
    ctx.check_hostname = False
    return ctx
