import json
import os
import sqlite3
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

VERSION = os.environ["SERVICE_VERSION"]
DATABASE = Path("/data/records.sqlite3")
BOOT = uuid.uuid4().hex
if VERSION == "v1":
    with sqlite3.connect(DATABASE) as db:
        db.execute("CREATE TABLE IF NOT EXISTS record (id TEXT PRIMARY KEY, value TEXT, revision INTEGER)")
elif VERSION != "v2" or not DATABASE.is_file():
    raise RuntimeError("v2 requires an existing database")
# mode=rw also prevents a running service from accidentally creating a missing file.
db = sqlite3.connect(f"file:{DATABASE}?mode=rw", uri=True)
db.row_factory = sqlite3.Row


class Service(BaseHTTPRequestHandler):
    def reply(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path != "/record":
            return self.send_error(404)
        row = db.execute("SELECT id, value, revision FROM record").fetchone()
        stat = DATABASE.stat()
        self.reply(200, dict(version=VERSION, boot=BOOT, inode=stat.st_ino,
                             device=f"{os.major(stat.st_dev)}:{os.minor(stat.st_dev)}",
                             record=dict(row) if row else None))

    def do_POST(self):
        if self.path != "/record":
            return self.send_error(404)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 1 <= size <= 4096:
                return self.send_error(400)
            obj = json.loads(self.rfile.read(size))
            if not all(isinstance(obj[k], str) for k in ("id", "value")):
                return self.send_error(400)
            with db:
                if VERSION == "v1":
                    db.execute("INSERT INTO record VALUES (?, ?, 1)", (obj["id"], obj["value"]))
                else:
                    changed = db.execute("UPDATE record SET value=?, revision=2 WHERE id=? AND revision=1",
                                         (obj["value"], obj["id"]))
                    if changed.rowcount != 1:
                        return self.send_error(409)
        except (ValueError, TypeError, KeyError):
            return self.send_error(400)
        except sqlite3.IntegrityError:
            return self.send_error(409)
        self.do_GET()


HTTPServer(("127.0.0.1", 3211), Service).serve_forever()
