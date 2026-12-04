#!/bin/sh
# Rebuilds src/aircargo/web/noble.js — pure-JS AES-GCM + SHA-256 for the phone page.
# (WebCrypto is unavailable on plain-http LAN pages, so the browser can't use crypto.subtle.)
set -eu
OUT="$(cd "$(dirname "$0")/.." && pwd)/src/aircargo/web/noble.js"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
cd "$TMP"
npm init -y >/dev/null
npm install --silent --no-audit --no-fund @noble/ciphers@1.3.0 @noble/hashes@1.8.0 esbuild@0.25.5
printf '%s\n' 'import { gcm } from "@noble/ciphers/aes";' 'import { sha256 } from "@noble/hashes/sha2";' 'window.noble = { gcm, sha256 };' > entry.js
npx esbuild entry.js --bundle --minify --format=iife --legal-comments=none --outfile=noble.min.js
{ echo "/* @noble/ciphers 1.3.0 (gcm) + @noble/hashes 1.8.0 (sha256) — MIT, Paul Miller. Built by scripts/build-noble.sh */"; cat noble.min.js; } > "$OUT"
echo "wrote $OUT"
