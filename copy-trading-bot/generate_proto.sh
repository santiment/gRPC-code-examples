#!/usr/bin/env bash
# Generate Python gRPC stubs from hyperliquid.proto
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROTO_FILE="$SCRIPT_DIR/hyperliquid.proto"

if [ ! -f "$PROTO_FILE" ]; then
    echo "Error: $PROTO_FILE not found"
    exit 1
fi

uv run python -m grpc_tools.protoc \
    --proto_path="$SCRIPT_DIR" \
    --python_out="$SCRIPT_DIR" \
    --grpc_python_out="$SCRIPT_DIR" \
    "$PROTO_FILE"

echo "Generated:"
echo "  hyperliquid_pb2.py"
echo "  hyperliquid_pb2_grpc.py"
