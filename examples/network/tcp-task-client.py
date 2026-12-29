"""Call saved tasks or read and initialize station stock without automatic retries.

uv run --env-file .env python examples/network/tcp-task-client.py --station-list
uv run --env-file .env python examples/network/tcp-task-client.py --rack-status tj_left96
uv run --env-file .env python examples/network/tcp-task-client.py --shaker-status shaker_1
uv run --env-file .env python examples/network/tcp-task-client.py --parallel task_a task_b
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
    command.add_argument(
        "--parallel",
        nargs="+",
        metavar="TASK",
        help="Submit independent tasks on one connection and wait for all accepted runs",
    )
    command.add_argument("--run-id", help="Query a previous run")
    command.add_argument(
        "--station-list", action="store_true", help="List configured rack and shaker IDs"
    )
    command.add_argument("--rack-status", metavar="RACK", help="Read rack stock and next holes")
    command.add_argument(
        "--rack-init", metavar="RACK", help="Set complete rack stock with --occupied"
    )
    command.add_argument(
        "--shaker-status", metavar="SHAKER", help="Read shaker stock and next holes"
    )
    command.add_argument(
        "--shaker-init", metavar="SHAKER", help="Set complete shaker stock with --occupied"
    )
    targets = parser.add_mutually_exclusive_group()
    targets.add_argument("--hole", metavar="A1")
    targets.add_argument("--holes", type=station_holes, help='Station map, e.g. {"tj_left96":"A2"}')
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
    if args.parallel and (len(args.parallel) < 2 or args.request_id):
        parser.error(
            "--parallel 需要至少两个任务，独立生成请求 ID；重试请使用 --task 和原 --request-id"
        )
    if args.rack_init or args.shaker_init:
        if not args.occupied:
            parser.error("--rack-init 或 --shaker-init 需要 --occupied")
        occupied = args.occupied
        if occupied not in {"full", "empty"}:
            occupied = [item.strip() for item in occupied.split(",")]
    elif args.occupied is not None or args.confirmed:
        parser.error("--occupied 和 --confirmed 只能用于 --rack-init 或 --shaker-init")
    request_id = args.request_id or uuid4().hex
    if not args.parallel:
        print(f"request_id={request_id}", flush=True)
    connection = socket.create_connection((args.host, args.port), timeout=10)
    if args.ca:
        connection = ssl.create_default_context(cafile=args.ca).wrap_socket(
            connection, server_hostname=args.host
        )
    connection.settimeout(3600)
    try:
        with connection.makefile("rwb") as stream:
            pending: set[str] = set()
            failed = False

            def receive():
                nonlocal failed
                line = stream.readline()
                if not line:
                    raise ConnectionError("连接已关闭；请重连查询，勿更换请求 ID 自动重跑")
                frame = json.loads(line)
                print(json.dumps(frame, ensure_ascii=False), flush=True)
                if frame.get("event") == "run.finished":
                    pending.discard(frame["run_id"])
                    failed |= frame["status"] != "succeeded"
                return frame

            def send(command, identity=None, **values):
                identity = identity or uuid4().hex
                stream.write(
                    (
                        json.dumps(
                            {
                                "version": 1,
                                "request_id": identity,
                                "command": command,
                                **values,
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    ).encode()
                )
                stream.flush()
                # Older tasks may finish before the next admission response.
                result = receive()
                while "event" in result:
                    result = receive()
                if result.get("request_id") != identity:
                    raise RuntimeError("响应与请求 ID 不匹配")
                if not result.get("ok") and not (args.parallel and command == "task.run"):
                    raise RuntimeError(result.get("error"))
                return result

            token = os.environ.get("SERVER_AUTH_TOKEN") or os.environ.get("WEBSOCKET_AUTH_TOKEN")
            if token:
                send("authenticate", token=token)
            if args.run_id:
                send("run.status", request_id, run_id=args.run_id)
            elif args.station_list:
                send("station.list", request_id)
            elif args.rack_status:
                send("rack.status", request_id, rack=args.rack_status)
            elif args.shaker_status:
                send("shaker.status", request_id, shaker=args.shaker_status)
            elif args.rack_init or args.shaker_init:
                kind = "rack" if args.rack_init else "shaker"
                send("control.acquire")
                send(
                    f"{kind}.init",
                    request_id,
                    occupied=occupied,
                    confirmed=args.confirmed,
                    **{kind: args.rack_init or args.shaker_init},
                )
            elif args.task or args.parallel:
                send("control.acquire")
                for task in args.parallel or [args.task]:
                    identity = uuid4().hex if args.parallel else request_id
                    if args.parallel:
                        print(
                            json.dumps({"task": task, "request_id": identity}, ensure_ascii=False),
                            flush=True,
                        )
                    result = send("task.run", identity, task=task, **arguments)
                    if not result["ok"]:
                        failed = True
                        break
                    pending.add(result["run_id"])
                # Do not replay or cancel tasks already accepted on partial admission.
                while pending:
                    receive()
                if args.parallel and failed:
                    raise SystemExit(1)
            else:
                send("task.list", request_id)
    finally:
        connection.close()


if __name__ == "__main__":
    main()
