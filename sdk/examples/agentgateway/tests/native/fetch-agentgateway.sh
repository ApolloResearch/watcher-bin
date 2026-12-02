#!/usr/bin/env bash
# Download the pinned agentgateway release binary for the native tests and
# verify it against both the checksum pinned here and the checksum file
# published with the release. Prints the binary's path; pass it to the tests
# as AGENTGATEWAY_BIN.
#
#   AGENTGATEWAY_BIN="$(tests/native/fetch-agentgateway.sh /tmp/agentgateway)" uv run pytest tests/native
set -euo pipefail

VERSION=v1.7.0
ASSET=agentgateway-linux-amd64
# SHA-256 of the v1.7.0 linux-amd64 asset, as published in its .sha256 file.
PINNED=1b2fc01a2de29ca113bbb6258b5cae7b1eb3c724071c09d687a449132f2f42f8

if [ "$(uname -s)-$(uname -m)" != "Linux-x86_64" ]; then
  echo "This script fetches the linux-amd64 binary; download another platform's asset from" >&2
  echo "https://github.com/agentgateway/agentgateway/releases/tag/${VERSION} and check its .sha256 file." >&2
  exit 1
fi
directory="${1:?usage: fetch-agentgateway.sh DIRECTORY}"
mkdir -p "$directory"
url="https://github.com/agentgateway/agentgateway/releases/download/${VERSION}/${ASSET}"
curl --fail --silent --show-error --location --output "$directory/$ASSET.download" "$url"
curl --fail --silent --show-error --location --output "$directory/$ASSET.sha256" "$url.sha256"
# The published file reads "<sha256>  outputs/<asset>", so compare the first field.
published="$(cut -d ' ' -f 1 "$directory/$ASSET.sha256")"
actual="$(sha256sum "$directory/$ASSET.download" | cut -d ' ' -f 1)"
if [ "$published" != "$PINNED" ] || [ "$actual" != "$PINNED" ]; then
  echo "Checksum mismatch: pinned $PINNED, published $published, downloaded $actual" >&2
  rm -f "$directory/$ASSET.download"
  exit 1
fi
chmod +x "$directory/$ASSET.download"
mv "$directory/$ASSET.download" "$directory/$ASSET"
echo "$directory/$ASSET"
