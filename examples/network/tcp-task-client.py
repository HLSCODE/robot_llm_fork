"""Call saved tasks or read and initialize rack stock without automatic retries.

uv run --env-file .env python examples/network/tcp-task-client.py --rack-status left_tube_rack
Reuse --request-id and the original arguments to retrieve a receipt after reconnect.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
from uuid import uuid4


def station_holes(value: str) -> dict[str, str]:
    holes = json.loads(value)
    if (
        not isinstance(holes, dict)
        or not holes
        or not all(isinstance(hole, str) and hole for hole in holes.values())
    ):
        raise argparse.ArgumentTypeError("--holes 需要非空的工位 ID 到孔位坐标的 JSON 对象")
    return holes


def main() -> None:
    parser = argparse.ArgumentParser(description="TCP saved-task client")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    command = parser.add_mutually_exclusive_group()
    command.add_argument("--task")
    command.add_argument("--run-id", help="Query a previous run")
    command.add_argument("--rack-status", metavar="RACK")
    command.add_argument("--rack-init", metavar="RACK")
    targets = parser.add_mutually_exclusive_group()
    targets.add_argument("--hole", metavar="A1")
    targets.add_argument(
        "--holes", type=station_holes, help='Station map, e.g. {"left_tube_rack":"A2"}'
    )
    parser.add_argument("--on-not-detected", choices=("unknown", "refill", "sufficient"))
    parser.add_argument("--occupied", help="full, empty, or all occupied coordinates e.g. A1,B2")
    parser.add_argument(
        "--confirmed", action="store_true", help="Confirm overwriting existing stock"
    )
    parser.add_argument(
        "--request-id", default=None, help="Stable ID for one operation with identical arguments"
    )
    parser.add_argument("--ca", help="Trusted TLS CA certificate (use when the server enables TLS)")
    args = parser.parse_args()
    arguments = {
        key: value
        for key, value in vars(args).items()
        if key in {"hole", "holes", "on_not_detected"} and value is not None
    }
    if arguments and not args.task:
        parser.error("孔位和未检出策略只能用于 --task")
    if args.rack_init:
        if not args.occupied:
            parser.error("--rack-init 需要 --occupied")
        occupied = args.occupied
        if occupied not in {"full", "empty"}:
            occupied = [item.strip() for item in occupied.split(",")]
    elif args.occupied is not None or args.confirmed:
        parser.error("--occupied 和 --confirmed 只能用于 --rack-init")
    request_id = args.request_id or uuid4().hex
    print(f"request_id={request_id}", flush=True)
    connection = socket.create_connection((args.host, args.port), timeout=10)
    if args.ca:
        connection = ssl.create_default_context(cafile=args.ca).wrap_socket(
            connection, server_hostname=args.host
        )
    connection.settimeout(3600)
    try:
        with connection.makefile("rwb") as stream:

            def send(command, identity=None, **values):
                stream.write(
                    (
                        json.dumps(
                            {
                                "version": 1,
                                "request_id": identity or uuid4().hex,
                                "command": command,
                                **values,
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    ).encode()
                )
                stream.flush()
                line = stream.readline()
                if not line:
                    raise ConnectionError("连接已关闭；请重连查询，勿更换请求 ID 自动重跑")
                result = json.loads(line)
                print(json.dumps(result, ensure_ascii=False), flush=True)
                if not result.get("ok"):
                    raise RuntimeError(result.get("error"))
                return result

            token = os.environ.get("SERVER_AUTH_TOKEN") or os.environ.get("WEBSOCKET_AUTH_TOKEN")
            if token:
                send("authenticate", token=token)
            if args.run_id:
                send("run.status", request_id, run_id=args.run_id)
            elif args.rack_status:
                send("rack.status", request_id, rack=args.rack_status)
            elif args.rack_init:
                send("control.acquire")
                send(
                    "rack.init",
                    request_id,
                    rack=args.rack_init,
                    occupied=occupied,
                    confirmed=args.confirmed,
                )
            elif args.task:
                send("control.acquire")
                send("task.run", request_id, task=args.task, **arguments)
                # Workflow execution survives lease expiry and disconnect.
                # A later cancellation requires acquiring control again.
                while True:
                    line = stream.readline()
                    if not line:
                        raise ConnectionError("连接中断，请按 run_id 查询")
                    event = json.loads(line)
                    print(json.dumps(event, ensure_ascii=False), flush=True)
                    if event.get("event") == "run.finished":
                        break
            else:
                send("task.list", request_id)
    finally:
        connection.close()


if __name__ == "__main__":
    main()
