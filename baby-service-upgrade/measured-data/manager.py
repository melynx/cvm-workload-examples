import html
import http.client
import json
import os
import socket
import threading
import time
import uuid
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template

FILES = Path(__file__).parent
REPORT = Path("/reports/upgrade.json")
SLOT = "database"
INSTANCE = "ledger"
STEPS = ("Start version 1", "Write the record", "Replace with version 2",
         "Read the original record", "Update the record", "Restart and read again")
lock = threading.Lock()
state = {"status": "starting", "steps": [], "instance": INSTANCE}


def save(**changes):
    with lock:
        state.update(changes)
        tmp = REPORT.with_suffix(".new")
        with tmp.open("w") as f:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(REPORT)
        fd = os.open(REPORT.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class Portal(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/run/atakit-portal.sock")


def request(conn, path, body=None, content_type="application/json"):
    with closing(conn):
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        conn.request("GET" if body is None else "POST", path, body,
                     {"Content-Type": content_type})
        response = conn.getresponse()
        data = response.read()
        if response.status >= 300:
            raise RuntimeError(f"{path}: HTTP {response.status}: {data[:600].decode(errors='replace')}")
        return json.loads(data) if data else None


def portal(path, body=None):
    if isinstance(body, Path):
        with body.open("rb") as f:
            return request(Portal("localhost", timeout=300), "/baby-container/" + path,
                           f.read(), "application/octet-stream")
    return request(Portal("localhost", timeout=300), "/baby-container/" + path, body)


def service(body=None):
    return request(http.client.HTTPConnection("127.0.0.1", 3211, timeout=4), "/record", body)


def ready(version):
    end = time.monotonic() + 100
    last = "no response"
    while time.monotonic() < end:
        try:
            result = service()
            if result["version"] == version:
                return result
            last = result["version"]
        except OSError as err:
            last = str(err)
        time.sleep(0.5)
    raise RuntimeError(f"{version} service did not become ready: {last}")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def finished(detail, **evidence):
    save(steps=[*state["steps"], detail], **evidence)


def run():
    try:
        if REPORT.exists():
            with lock:
                state.update(json.loads(REPORT.read_text()))
            if state["status"] == "running":
                save(status="failed", error="The parent restarted during the test. Its last completed step is shown.")
            return
        save(status="running")
        selector = {"instance_id": INSTANCE}
        require(not portal("list")["instances"], "The test needs an empty slot.")
        image = portal("image/upload?slot=database", FILES / "v1.tar")["image_id"]
        old = portal("create", {"slot": SLOT, **selector})["instance"]
        first = ready("v1")
        require(old["image_id"] == image and first["record"] is None, "Expected an empty v1 database.")
        finished("Version 1 opened an empty database.", before=old)

        row = {"id": uuid.uuid4().hex, "value": "written by version 1"}
        original = service(row)
        require(original["record"] == {**row, "revision": 1}, "Version 1 write did not match.")
        finished("Version 1 committed revision 1.", v1=original)

        new = portal("replace?slot=database&instance_id=ledger", FILES / "v2.tar")["instance"]
        require(new["instance_id"] == old["instance_id"] and new["uid_slot"] == old["uid_slot"]
                and all(new[key] and new[key] != old[key] for key in ("image_id", "container_id", "root_generation")),
                "Unexpected image, instance identity, or private filesystem after replacement.")
        finished("Portal returned a new image, container and private filesystem.", after=new)

        restored = ready("v2")
        require(restored["record"] == original["record"] and restored["boot"] != original["boot"],
                "Version 2 did not return the original record.")
        require(all(restored[k] == original[k] for k in ("device", "inode")), "Database file identity changed.")
        finished("Version 2 read the same row from the same database file.", v2_read=restored)

        update = {**row, "value": "updated by version 2"}
        updated = service(update)
        require(updated["record"] == {**update, "revision": 2}, "Version 2 update did not match.")
        finished("Version 2 committed revision 2 on the original row.", v2_write=updated)

        portal("stop", selector)
        portal("start", selector)
        reopened = ready("v2")
        require(reopened["boot"] != updated["boot"] and
                all(reopened[k] == updated[k] for k in ("record", "device", "inode")),
                "Restarted service did not reopen the updated database.")
        save(steps=[*state["steps"], "A new version 2 process read revision 2."],
             status="passed", restarted=reopened)
    except Exception as err:
        try:
            save(status="failed", error=str(err))
        finally:
            # Also expose the failure if the report directory itself cannot be written.
            with lock:
                state.update(status="failed", error=str(err))


def dashboard(data):
    esc = html.escape
    rows = []
    for i, title in enumerate(STEPS):
        steps = data["steps"]
        label = "Passed" if i < len(steps) else "Waiting"
        if i == len(steps) and data["status"] in ("running", "failed"):
            label = data["status"].title()
        detail = steps[i] if i < len(steps) else ""
        rows.append(f"<li><div><b>{title}</b><small>{esc(detail)}</small></div><span>{label}</span></li>")
    records = []
    for field, label in (("v1", "v1 write"), ("v2_read", "v2 read"), ("v2_write", "v2 update"),
                         ("restarted", "v2 restart")):
        if field in data:
            r = data[field]["record"]
            records.append(f"<tr><td>{label}</td><td><code>{esc(r['id'])}</code></td>"
                           f"<td>{esc(r['value'])}</td><td>{r['revision']}</td></tr>")
    return Template((FILES / "dashboard.html").read_text()).substitute(
        refresh='<meta http-equiv="refresh" content="3">' if data["status"] in ("starting", "running") else "",
        before_id=esc(data.get("before", {}).get("container_id") or "Not recorded"),
        after_id=esc(data.get("after", {}).get("container_id") or "Not recorded"),
        status=esc(data["status"].title()), steps="".join(rows), records="".join(records),
        error='<p role="alert">' + esc(data["error"]) + "</p>" if data.get("error") else "")


class Dashboard(BaseHTTPRequestHandler):
    def do_GET(self):
        with lock:
            data = json.loads(json.dumps(state))
        if self.path == "/":
            body, media = dashboard(data).encode(), "text/html; charset=utf-8"
        elif self.path == "/result.json":
            body, media = json.dumps(data, indent=2).encode(), "application/json"
        else:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", 3200), Dashboard)
    threading.Thread(target=run, daemon=True).start()
    server.serve_forever()
