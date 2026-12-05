#!/usr/bin/env python3
"""Wait for the running workload and optionally save its dashboard and evidence."""
import argparse
import json
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


def read(url):
    with urlopen(url, timeout=8) as response:
        return response.read()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="Parent workload URL, including port 3200")
    parser.add_argument("--output", type=Path, help="Directory for index.html and result.json")
    parser.add_argument("--timeout", type=int, default=600, help="Timeout in seconds")
    args = parser.parse_args()
    url = args.url.rstrip("/")
    deadline = time.monotonic() + args.timeout
    last = ""
    while time.monotonic() < deadline:
        try:
            data = json.loads(read(url + "/result.json"))
            status = data["status"]
            steps = data["steps"]
            message = f"{status}: {steps[-1] if steps else 'waiting for version 1'}"
            if status in ("passed", "failed"):
                if args.output:
                    args.output.mkdir(parents=True, exist_ok=True)
                    (args.output / "result.json").write_text(json.dumps(data, indent=2) + "\n")
                    (args.output / "index.html").write_bytes(read(url + "/"))
                if status == "passed":
                    print(f"Passed. Record {data['v1']['record']['id']} survived replacement and restart.")
                    return 0
                print(data.get("error", "Test failed"), file=sys.stderr)
                return 1
        except HTTPError as err:
            if err.code < 500:
                raise
            message = str(err)
        except (TimeoutError, URLError, ConnectionError) as err:
            message = str(err)
        if message != last:
            print(message, flush=True)
            last = message
        time.sleep(2)
    print(f"Timed out after {args.timeout}s: {last}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
