"""Inspect, pause, and resume a running Subtitle Workbench from a terminal."""

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request


def request(url, action, payload=None):
    headers = {}
    data = None
    if payload is not None:
        with urllib.request.urlopen(url, timeout=8) as page:
            token = re.search(r'name="workbench-token" content="([^"]+)"', page.read().decode())[1]
        headers = {"Content-Type": "application/json", "X-Workbench-Token": token}
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url + action, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as result:
            return json.load(result)
    except urllib.error.HTTPError as exc:
        detail = json.load(exc)
        raise SystemExit(detail.get("error", str(exc))) from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    sub.add_parser("tools")
    sub.add_parser("usage")
    for command in ("status", "report", "watch", "pause", "resume"):
        command_parser = sub.add_parser(command)
        command_parser.add_argument("job")
        if command == "resume":
            for name in ("provider", "model", "fallback", "fallback-model"):
                command_parser.add_argument("--" + name)
            command_parser.add_argument("--skip-ocr", action="store_true", default=None)
    args = parser.parse_args()
    url = f"http://127.0.0.1:{args.port}"
    if args.command in {"list", "tools", "usage"}:
        routes = {"list": "/api/jobs", "tools": "/api/system", "usage": "/api/usage"}
        result = request(url, routes[args.command])
    else:
        if not re.fullmatch("[0-9a-f]{12}", args.job):
            parser.error("Pass a job ID from the list command.")
        path = "/api/jobs/" + args.job
        if args.command == "watch":
            signature = None
            while True:
                job = request(url, path)
                progress = {key: job[key] for key in ("status", "stage", "done", "total", "detail", "attempts_count", "error")}
                encoded = json.dumps(progress, ensure_ascii=False)
                if encoded != signature:
                    print(encoded, flush=True)
                    signature = encoded
                if job["status"] in {"complete", "failed", "paused"}:
                    return 0 if job["status"] == "complete" else 1
                time.sleep(2)
        elif args.command == "status":
            result = request(url, path)
        elif args.command == "report":
            result = request(url, path + "/report")
        else:
            payload = {
                key: value for key, value in vars(args).items()
                if key not in {"port", "command", "job"} and value is not None
            }
            result = request(url, path + "/" + args.command, payload)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        raise SystemExit(main())
    except urllib.error.URLError as exc:
        raise SystemExit(f"Cannot reach Subtitle Workbench. Start app.py and check --port. {exc.reason}") from exc
