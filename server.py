#!/usr/bin/env python3
"""
Surface CMMS – SQLite háttérszerver (a SurfKarbantarto.xlsm alapján)
Csak a Python standard könyvtárát használja (nincs pip install).
Indítás:  python server.py        ->  http://<szerver-név>:8080
Beállítás környezeti változókkal: CMMS_PORT (alap: 8080), CMMS_DB (alap: cmms.db a mappában)
"""
import csv, io, json, os, sqlite3, threading, time
from datetime import datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("CMMS_DB", os.path.join(BASE, "cmms.db"))
PORT = int(os.environ.get("CMMS_PORT", "8080"))
HTML = os.path.join(BASE, "index.html")
BACKUP_DIR = os.path.join(BASE, "backups")
BACKUP_KEEP = 30
MAX_BODY = 80 * 1024 * 1024
META_KEYS = ("users", "types", "causes", "areas", "faults", "settings", "tooltypes", "makers", "toolmach")

# kliens mező -> adatbázis oszlop
MAP = [("site", "site"), ("stop", "stop_ms"), ("fixStart", "fix_start_ms"), ("fixEnd", "fix_end_ms"),
       ("restart", "restart_ms"), ("t1", "tech1"), ("t2", "tech2"), ("proc", "process"),
       ("type", "machine_type"), ("mno", "machine_no"), ("cause", "cause"), ("desc", "repair_desc"),
       ("note", "note"), ("sub", "sub_status"), ("as", "assignee"), ("parts", "parts_used"), ("area", "area")]
TIME_FIELDS = {"stop", "fixStart", "fixEnd", "restart"}
COLS = [c for _, c in MAP]

TABLES = """
CREATE TABLE IF NOT EXISTS recs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  site TEXT, stop_ms INTEGER NOT NULL, fix_start_ms INTEGER, fix_end_ms INTEGER, restart_ms INTEGER,
  tech1 TEXT, tech2 TEXT, process TEXT, machine_type TEXT, machine_no TEXT, cause TEXT,
  repair_desc TEXT, note TEXT, sub_status TEXT, assignee TEXT, log TEXT,
  ver INTEGER NOT NULL DEFAULT 1, updated_ms INTEGER NOT NULL, deleted INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_recs_updated ON recs(updated_ms);
CREATE INDEX IF NOT EXISTS ix_recs_stop ON recs(stop_ms);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS tools(id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL,
  updated_ms INTEGER NOT NULL, deleted INTEGER NOT NULL DEFAULT 0);
"""
VIEW = """
DROP VIEW IF EXISTS v_hibak;
CREATE VIEW v_hibak AS
SELECT id,
  CASE WHEN restart_ms IS NULL THEN 'Nyitott' ELSE 'Lezárt' END AS allapot,
  site AS telephely,
  datetime(stop_ms/1000,'unixepoch','localtime') AS megallas_ideje,
  datetime(fix_start_ms/1000,'unixepoch','localtime') AS javitas_kezdete,
  datetime(fix_end_ms/1000,'unixepoch','localtime') AS javitas_vege,
  datetime(restart_ms/1000,'unixepoch','localtime') AS elindulas_ideje,
  ROUND((fix_start_ms-stop_ms)/3600000.0,2) AS kiszallasi_ido_h,
  ROUND((fix_end_ms-fix_start_ms)/3600000.0,2) AS szerelesi_ido_h,
  ROUND((COALESCE(fix_end_ms, CAST(strftime('%s','now') AS INTEGER)*1000)-stop_ms)/3600000.0,2) AS allasido_h,
  tech1 AS javitotta_1, tech2 AS javitotta_2, process AS folyamat, area AS gepcsoport, machine_type AS geptipus,
  machine_no AS gepszam, cause AS meghibasodas_oka, repair_desc AS javitas_leirasa, parts_used AS felhasznalt_alkatresz,
  assignee AS kiosztva, sub_status AS reszletes_allapot
FROM recs WHERE deleted=0;
"""

lock = threading.Lock()
conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("PRAGMA synchronous=NORMAL")
conn.executescript(TABLES)
for _c in ("parts_used", "area"):  # régebbi adatbázis frissítése
    try:
        conn.execute(f"ALTER TABLE recs ADD COLUMN {_c} TEXT")
    except sqlite3.OperationalError:
        pass
conn.executescript(VIEW)
conn.commit()


def now_ms():
    return int(time.time() * 1000)


def to_int(v):
    if v in (None, ""):
        return None
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def rec_to_row(r):
    vals = []
    for k, _ in MAP:
        v = r.get(k)
        vals.append(to_int(v) if k in TIME_FIELDS else ("" if v is None else str(v)[:4000]))
    return vals, json.dumps(r.get("log") or [], ensure_ascii=False)


def row_to_rec(row):
    r = {"id": row["id"], "ver": row["ver"]}
    for k, c in MAP:
        r[k] = row[c]
    try:
        r["log"] = json.loads(row["log"] or "[]")
    except ValueError:
        r["log"] = []
    return r


def get_meta():
    return {row["k"]: json.loads(row["v"]) for row in conn.execute("SELECT k,v FROM meta")}


def insert(r, ts, rid=None):
    vals, log = rec_to_row(r)
    if vals[COLS.index("stop_ms")] is None:
        raise ValueError("Hiányzó megállási idő")
    cols = COLS + ["log", "ver", "updated_ms"] + (["id"] if rid else [])
    params = vals + [log, 1, ts] + ([rid] if rid else [])
    return conn.execute(f"INSERT INTO recs({','.join(cols)}) VALUES({','.join('?' * len(cols))})", params).lastrowid


def backup():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    target = os.path.join(BACKUP_DIR, f"cmms_{datetime.now():%Y%m%d}.db")
    with lock:
        dst = sqlite3.connect(target)
        conn.backup(dst)
        dst.close()
    files = sorted(f for f in os.listdir(BACKUP_DIR) if f.startswith("cmms_") and f.endswith(".db"))
    for f in files[:-BACKUP_KEEP]:
        os.remove(os.path.join(BACKUP_DIR, f))


def backup_loop():
    while True:
        try:
            backup()
        except Exception as e:  # noqa
            print("Mentési hiba:", e)
        time.sleep(24 * 3600)


class Handler(BaseHTTPRequestHandler):
    server_version = "SurfaceCMMS/1.1"

    def log_message(self, fmt, *args):
        if "/api/state" not in self.path:
            super().log_message(fmt, *args)

    def send(self, code, obj=None, ctype="application/json; charset=utf-8", raw=None, extra=None):
        body = raw if raw is not None else (b"" if obj is None else json.dumps(obj, ensure_ascii=False).encode("utf-8"))
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("Túl nagy kérés")
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}")

    def route(self, method):
        u = urlparse(self.path)
        p = u.path.rstrip("/") or "/"
        try:
            if method == "GET" and p in ("/", "/index.html"):
                with open(HTML, "rb") as f:
                    return self.send(200, raw=f.read(), ctype="text/html; charset=utf-8")

            if method == "GET" and p == "/api/state":
                since = to_int(parse_qs(u.query).get("since", [None])[0])
                with lock:
                    ts = now_ms()
                    if since is None:
                        rows = conn.execute("SELECT * FROM recs WHERE deleted=0").fetchall()
                        deleted = []
                    else:
                        rows = conn.execute("SELECT * FROM recs WHERE updated_ms>=?", (since,)).fetchall()
                        deleted = [r["id"] for r in rows if r["deleted"]]
                        rows = [r for r in rows if not r["deleted"]]
                    tools = [dict(json.loads(t["data"]), id=t["id"])
                             for t in conn.execute("SELECT id,data FROM tools WHERE deleted=0 ORDER BY id")]
                    return self.send(200, {"now": ts, "meta": get_meta(), "tools": tools,
                                           "recs": [row_to_rec(r) for r in rows], "deleted": deleted})

            if method == "POST" and p == "/api/recs":
                r = self.body()
                with lock:
                    rid = insert(r, now_ms())
                    conn.commit()
                return self.send(201, {"id": rid, "ver": 1})

            if p.startswith("/api/recs/") and method in ("PUT", "DELETE"):
                rid = to_int(p.rsplit("/", 1)[1])
                if not rid:
                    return self.send(400, {"error": "Hibás azonosító"})
                with lock:
                    cur = conn.execute("SELECT ver, deleted FROM recs WHERE id=?", (rid,)).fetchone()
                    if method == "DELETE":
                        if cur:
                            conn.execute("UPDATE recs SET deleted=1, ver=ver+1, updated_ms=? WHERE id=?", (now_ms(), rid))
                            conn.commit()
                        return self.send(204)
                    r = self.body()
                    if cur is None:
                        insert(r, now_ms(), rid)
                        conn.commit()
                        return self.send(200, {"id": rid, "ver": 1})
                    if cur["deleted"]:
                        return self.send(409, {"error": "A tételt időközben törölték"})
                    if to_int(r.get("ver")) not in (None, cur["ver"]):
                        return self.send(409, {"error": "A tételt időközben más módosította"})
                    vals, log = rec_to_row(r)
                    conn.execute(f"UPDATE recs SET {','.join(c + '=?' for c in COLS)}, log=?, ver=ver+1, updated_ms=? WHERE id=?",
                                 vals + [log, now_ms(), rid])
                    conn.commit()
                    return self.send(200, {"id": rid, "ver": cur["ver"] + 1})

            if method == "PUT" and p == "/api/meta":
                d = self.body()
                with lock:
                    for k in META_KEYS:
                        if k in d:
                            conn.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)", (k, json.dumps(d[k], ensure_ascii=False)))
                    conn.commit()
                return self.send(204)

            if method == "POST" and p == "/api/import":
                d = self.body()
                with lock:
                    ts = now_ms()
                    try:
                        if d.get("replace"):
                            conn.execute("UPDATE recs SET deleted=1, ver=ver+1, updated_ms=? WHERE deleted=0", (ts,))
                        n = 0
                        for r in d.get("recs") or []:
                            insert(r, ts)
                            n += 1
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
                return self.send(200, {"count": n})

            if method == "POST" and p == "/api/tools":
                d = self.body()
                items = d.get("items") if isinstance(d.get("items"), list) else [d]
                with lock:
                    ts = now_ms()
                    if d.get("replace"):
                        conn.execute("UPDATE tools SET deleted=1, updated_ms=? WHERE deleted=0", (ts,))
                    ids = [conn.execute("INSERT INTO tools(data,updated_ms) VALUES(?,?)",
                                        (json.dumps({k: v for k, v in it.items() if k != "id"}, ensure_ascii=False), ts)).lastrowid
                           for it in items]
                    conn.commit()
                return self.send(201, {"ids": ids})

            if method == "DELETE" and p.startswith("/api/tools/"):
                tid = to_int(p.rsplit("/", 1)[1])
                with lock:
                    conn.execute("UPDATE tools SET deleted=1, updated_ms=? WHERE id=?", (now_ms(), tid))
                    conn.commit()
                return self.send(204)

            if method == "GET" and p == "/api/export.csv":
                with lock:
                    cur = conn.execute("SELECT * FROM v_hibak ORDER BY megallas_ideje")
                    names = [c[0] for c in cur.description]
                    rows = cur.fetchall()
                buf = io.StringIO()
                w = csv.writer(buf, delimiter=";")
                w.writerow(names)
                for row in rows:
                    w.writerow([("" if v is None else str(v).replace(".", ",") if isinstance(v, float) else v) for v in row])
                return self.send(200, raw=("\ufeff" + buf.getvalue()).encode("utf-8"), ctype="text/csv; charset=utf-8",
                                 extra={"Content-Disposition": f'attachment; filename="cmms_export_{datetime.now():%Y%m%d}.csv"'})

            return self.send(404, {"error": "Nem található"})
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        except Exception as e:  # noqa
            print("Szerverhiba:", repr(e))
            return self.send(500, {"error": "Szerverhiba"})

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PUT(self):
        self.route("PUT")

    def do_DELETE(self):
        self.route("DELETE")


if __name__ == "__main__":
    threading.Thread(target=backup_loop, daemon=True).start()
    print(f"Surface CMMS fut:  http://localhost:{PORT}   (adatbázis: {DB_PATH})")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
