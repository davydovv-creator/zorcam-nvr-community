#!/bin/bash
# Linux amd64 runner. The SDK is checked against the SHA-256 published at https://go.dev/dl/.
set -euo pipefail
dir=$(mktemp -d)
trap 'rm -rf -- "$dir"' EXIT
curl -fsSL --retry 3 --proto '=https' --proto-redir '=https' \
    https://go.dev/dl/go1.27.5.linux-amd64.tar.gz -o "$dir/sdk.tar.gz"
echo "174b28eaedab04ef98bf14ee72d24122d14f66fcde618c76028b61d9f88fff91  $dir/sdk.tar.gz" | sha256sum --check
tar -C "$dir" -xzf "$dir/sdk.tar.gz"
PATH="$dir/go/bin:$PATH" python3 "$(dirname "$0")/build.py" "${1:?output directory required}"
