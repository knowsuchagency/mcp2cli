#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
mkdir -p build
cc -O2 -Wall -Wextra ports/measure.c -o build/measure
bun=$(command -v "${BUN:-bun}")
case "$bun" in /*) ;; *) bun="$PWD/$bun" ;; esac
(
    cd ports/go
    CGO_ENABLED=0 go build -mod=readonly -trimpath -buildvcs=false -ldflags='-s -w' -o ../../build/go .
)
(
    cd ports/rust
    cargo build --locked --release
    install -s target/release/mcp2cli ../../build/rust
)
(
    cd ports/effect
    "$bun" install --frozen-lockfile --ignore-scripts
    "$bun" build --compile --production --trim --no-compile-autoload-dotenv --no-compile-autoload-bunfig src/main.ts --outfile ../../build/jit
    "$bun" compile --production --trim src/main.ts --outfile ../../build/aot
)
wc -c build/go build/rust build/jit build/aot
