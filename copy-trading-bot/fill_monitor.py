#!/usr/bin/env python3
"""
Fill Monitor — track order fills and latency for a set of wallet addresses.

Connects to the Hyperliquid gRPC StreamFills endpoint and prints a summary
every N seconds (default 10) with per-address fill counts, per-coin breakdown,
and latency statistics (min, avg, max, P95).
"""

import argparse
import json
import signal
import statistics
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone

from dotenv import load_dotenv
import grpc
import os

import hyperliquid_pb2
import hyperliquid_pb2_grpc

# ── Config ───────────────────────────────────────────────────────────────────

load_dotenv()

ENDPOINT = os.getenv("HYPERLIQUID_ENDPOINT", "api-hyperliquid-mainnet-grpc.n.dwellir.com")
API_KEY = os.getenv("HYPERLIQUID_API_KEY", "")


def parse_args():
    parser = argparse.ArgumentParser(description="Monitor fills for specific wallets")
    parser.add_argument(
        "--addresses",
        type=str,
        default=os.getenv("WATCH_ADDRESSES", ""),
        help="Comma-separated wallet addresses to watch (overrides WATCH_ADDRESSES env var)",
    )
    parser.add_argument(
        "--file",
        type=str,
        default="",
        help="Path to file with wallet addresses (one per line, # comments allowed)",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=10,
        help="Reporting interval in seconds (default: 10)",
    )
    return parser.parse_args()


def load_addresses_from_file(path: str) -> set[str]:
    """Load addresses from a text file, one per line. Ignores empty lines and # comments."""
    addresses = set()
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            # support inline comments: 0xabc # some note
            addr = line.split("#")[0].strip().lower()
            if addr:
                addresses.add(addr)
    return addresses


# ── State ────────────────────────────────────────────────────────────────────

latencies: list[float] = []  # milliseconds
fill_counts: dict[str, int] = defaultdict(int)
coin_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
last_report_time: float = time.time()
total_messages: int = 0


def reset_counters():
    global last_report_time, total_messages
    latencies.clear()
    fill_counts.clear()
    coin_counts.clear()
    last_report_time = time.time()
    total_messages = 0


# ── Latency helpers ──────────────────────────────────────────────────────────


def parse_block_time(block_data: dict) -> datetime | None:
    """Parse block_time from ISO string or millisecond epoch."""
    block_time_str = block_data.get("block_time")
    if block_time_str and isinstance(block_time_str, str):
        try:
            bt = datetime.fromisoformat(block_time_str.replace("Z", "+00:00"))
            if bt.tzinfo is None:
                bt = bt.replace(tzinfo=timezone.utc)
            return bt
        except ValueError:
            pass

    block_time_ms = block_data.get("time")
    if isinstance(block_time_ms, (int, float)):
        try:
            return datetime.fromtimestamp(block_time_ms / 1000, tz=timezone.utc)
        except (ValueError, OSError):
            pass

    return None


def percentile(sorted_data: list[float], p: float) -> float:
    """Compute the p-th percentile from a *sorted* list."""
    if not sorted_data:
        return 0.0
    k = (len(sorted_data) - 1) * (p / 100)
    f = int(k)
    c = f + 1
    if c >= len(sorted_data):
        return sorted_data[-1]
    return sorted_data[f] + (k - f) * (sorted_data[c] - sorted_data[f])


# ── Reporting ────────────────────────────────────────────────────────────────


def print_summary(interval: int):
    now = datetime.now(timezone.utc).strftime("%H:%M:%S")
    total_fills = sum(fill_counts.values())

    print(f"\n{'=' * 60}")
    print(f"  Fill Monitor Summary  |  {now} UTC  |  {interval}s window")
    print(f"{'=' * 60}")

    if total_fills == 0:
        print("  No fills matched watched addresses in this window.")
        print(f"  (processed {total_messages} stream messages)")
        print(f"{'=' * 60}")
        return

    # Per-address breakdown
    for addr in sorted(fill_counts):
        short = f"{addr[:6]}...{addr[-4:]}" if len(addr) > 12 else addr
        count = fill_counts[addr]
        coins = coin_counts[addr]
        top_coins = sorted(coins.items(), key=lambda x: -x[1])[:5]
        coins_str = ", ".join(f"{c}:{n}" for c, n in top_coins)
        print(f"  {short}  fills={count}  [{coins_str}]")

    # Latency stats
    if latencies:
        s = sorted(latencies)
        avg = statistics.mean(s)
        p95 = percentile(s, 95)
        print(f"\n  Latency (ms):  min={s[0]:.0f}  avg={avg:.0f}  P95={p95:.0f}  max={s[-1]:.0f}  (n={len(s)})")

    print(f"  Total fills: {total_fills}  |  Stream messages: {total_messages}")
    print(f"{'=' * 60}")


# ── Main loop ────────────────────────────────────────────────────────────────


def stream_and_monitor(watch_set: set[str], interval: int):
    global total_messages

    endpoint = ENDPOINT if ":" in ENDPOINT else f"{ENDPOINT}:443"
    credentials = grpc.ssl_channel_credentials()
    options = [
        ("grpc.max_receive_message_length", 150 * 1024 * 1024),
        ("grpc.keepalive_time_ms", 10000),
        ("grpc.keepalive_timeout_ms", 5000),
    ]

    short_addrs = [f"{a[:6]}...{a[-4:]}" if len(a) > 12 else a for a in watch_set]
    print(f"Watching {len(watch_set)} address(es): {', '.join(short_addrs)}")
    print(f"Reporting every {interval}s.  Press Ctrl+C to stop.\n")

    with grpc.secure_channel(endpoint, credentials, options=options) as channel:
        client = hyperliquid_pb2_grpc.HyperliquidL1GatewayStub(channel)

        metadata = []
        if API_KEY:
            metadata.append(("x-api-key", API_KEY))

        request = hyperliquid_pb2.Position()

        try:
            for response in client.StreamFills(request, metadata=metadata):
                receipt_time = datetime.now(timezone.utc)
                total_messages += 1

                try:
                    block_data = json.loads(response.data.decode("utf-8"))
                except json.JSONDecodeError:
                    continue

                # Compute latency
                block_time = parse_block_time(block_data)
                if block_time:
                    latency_ms = (receipt_time - block_time).total_seconds() * 1000
                    latencies.append(latency_ms)

                # Extract events
                if isinstance(block_data, dict):
                    events = block_data.get("events", block_data.get("fills", []))
                elif isinstance(block_data, list):
                    events = block_data
                else:
                    continue

                for event in events:
                    if isinstance(event, dict):
                        user = event.get("user", "").lower()
                        if user in watch_set:
                            coin = event.get("coin", "???")
                            fill_counts[user] += 1
                            coin_counts[user][coin] += 1
                    elif isinstance(event, list) and len(event) >= 2:
                        user = event[0].lower() if isinstance(event[0], str) else ""
                        if user in watch_set:
                            fill_data = event[1] if isinstance(event[1], dict) else {}
                            coin = fill_data.get("coin", "???")
                            fill_counts[user] += 1
                            coin_counts[user][coin] += 1

                # Check if it's time to report
                if time.time() - last_report_time >= interval:
                    print_summary(interval)
                    reset_counters()

        except grpc.RpcError as e:
            print(f"\ngRPC error: {e.code()} - {e.details()}")
        except KeyboardInterrupt:
            pass


def main():
    args = parse_args()

    # Load addresses: --file takes priority, then --addresses / env var
    watch_set: set[str] = set()
    if args.file:
        try:
            watch_set = load_addresses_from_file(args.file)
            print(f"Loaded {len(watch_set)} address(es) from {args.file}")
        except FileNotFoundError:
            print(f"Error: file not found: {args.file}")
            sys.exit(1)
    else:
        addresses_str = args.addresses.strip()
        if addresses_str:
            watch_set = {a.strip().lower() for a in addresses_str.split(",") if a.strip()}

    if not watch_set:
        print("Error: no addresses provided. Use --file, --addresses, or set WATCH_ADDRESSES in .env")
        sys.exit(1)

    interval = args.interval

    # Graceful shutdown: print final summary on Ctrl+C
    def handle_sigint(_sig, _frame):
        print_summary(interval)
        sys.exit(0)

    signal.signal(signal.SIGINT, handle_sigint)

    while True:
        try:
            reset_counters()
            stream_and_monitor(watch_set, interval)
        except grpc.RpcError:
            print("Connection lost. Reconnecting in 5s...")
            time.sleep(5)
        except KeyboardInterrupt:
            print_summary(interval)
            break


if __name__ == "__main__":
    main()
