#!/usr/bin/env bash
# Tests the plugin, then builds plugin.so for linux/<arch> (default arm64) into ./dist.
# Bookworm keeps the glibc requirement low enough for the agentgateway image.
set -euo pipefail
cd "$(dirname "$0")"
arch="${1:-arm64}"
mkdir -p dist
docker run --rm --platform "linux/$arch" -v "$PWD:/src" -w /src \
  -v agentid-cargo-registry:/usr/local/cargo/registry -v "agentid-target-$arch:/target" \
  -e CARGO_TARGET_DIR=/target docker.io/library/rust:1.100.0-bookworm \
  sh -c 'cargo test --release && cargo build --release && cp /target/release/libagw_plugin_agentid.so dist/plugin.so'
ls -l dist/plugin.so
