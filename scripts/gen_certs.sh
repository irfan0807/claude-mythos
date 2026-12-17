#!/usr/bin/env bash
# Generate self-signed cert/key pairs for mutual TLS on the reverse connection.
# The controller (PC) and the sandbox (container) each get one. There is no
# shared CA: each side trusts the other's certificate directly (cert pinning).
#
#   ./scripts/gen_certs.sh [output_dir]   # default: ./certs
#
# Then:
#   controller:  tls_certfile=certs/server.crt tls_keyfile=certs/server.key
#                tls_client_cert=certs/client.crt
#   container:   --tls-server-cert server.crt --tls-cert client.crt --tls-key client.key
set -euo pipefail

OUT="${1:-certs}"
mkdir -p "$OUT"
DAYS=3650

gen() { # name CN
  openssl req -x509 -newkey rsa:2048 -nodes -days "$DAYS" \
    -keyout "$OUT/$1.key" -out "$OUT/$1.crt" -subj "/CN=$2" 2>/dev/null
  chmod 600 "$OUT/$1.key"
}

gen server controller   # the PC / listener
gen client sandbox      # the container / dialer

echo "Wrote $OUT/{server,client}.{crt,key}"
echo "Copy server.crt + client.{crt,key} into the container image or mount them,"
echo "and keep server.key on the PC only."
