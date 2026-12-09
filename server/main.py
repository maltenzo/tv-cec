#!/usr/bin/env python3
"""API en Railway. Auth: Authorization: Bearer $API_TOKEN.
POST /media?name=a.mp4 (cuerpo = el archivo) · GET /media/<sha> · DELETE /media/<sha>
POST /status {"tv": "on", "video": true} (lo manda la Pi) · GET /status
POST /command {"cmd": "on"|"off"|"console"} (la Pi lo ejecuta en su próximo ciclo)
GET /wait?v=<versión>&tv=on&video=1 (long-poll de tv-listen; tv y video son el estado de la Pi) · GET / (la UI, sin token) · GET /state · PUT /state {"playlist": [sha, ...], "schedule": {"on": "08:00", "off": "22:00"} | null}"""
import gzip, hashlib, hmac, json, os, re, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

TOKEN = os.environ["API_TOKEN"]
DATA = os.environ.get("DATA_DIR", "/data")  # volumen de Railway montado en /data
MEDIA, STATE = f"{DATA}/media", f"{DATA}/state.json"
VIDEO = {".mp4", ".mkv", ".mov", ".webm", ".avi"}
IMAGE = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
SHA = re.compile(r"[0-9a-f]{64}")
HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
PAGE = gzip.compress(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"), "rb").read())  # ~750 KB -> ~190 KB: egress cuesta
STATUS = {}  # ponytail: en memoria (se pierde al reiniciar, la Pi lo repone en 15 s)
VER, COND = [int(time.time())], threading.Condition()  # versión de state.json: la Pi se despierta cuando cambia (arranca con la hora para que un reinicio del server también la despierte)
LOCK = threading.Lock()  # ponytail: lock global para leer-modificar-escribir state.json; sobra para un solo usuario


def load():
    try:
        return json.load(open(STATE))
    except FileNotFoundError:
        return {"media": {}, "playlist": [], "schedule": None, "command": None}


def save(s):
    os.makedirs(DATA, exist_ok=True)
    json.dump(s, open(STATE + ".tmp", "w"))
    os.replace(STATE + ".tmp", STATE)
    with COND:
        VER[0] += 1
        COND.notify_all()


class H(BaseHTTPRequestHandler):
    def auth(self):
        given = self.headers.get("Authorization", "").removeprefix("Bearer ")
        ok = hmac.compare_digest(given.encode(), TOKEN.encode())
        if not ok:
            self.send(401, "unauthorized")
        return ok

    def send(self, code, body="", ctype="text/plain", gzip=False):
        if not isinstance(body, (str, bytes)):
            body, ctype = json.dumps(body), "application/json"
        body = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def sha_arg(self):
        m = re.fullmatch(r"/media/([0-9a-f]{64})", urlparse(self.path).path)
        return m and m.group(1)

    def do_GET(self):
        if self.path == "/":  # la página es pública y no lleva datos; el token se pide en el navegador
            if "gzip" in self.headers.get("Accept-Encoding", ""):
                return self.send(200, PAGE, "text/html; charset=utf-8", gzip=True)
            return self.send(200, gzip.decompress(PAGE), "text/html; charset=utf-8")
        if not self.auth():
            return
        if self.path == "/state":
            return self.send(200, load())
        if urlparse(self.path).path == "/wait":  # long-poll: responde cuando cambia el estado, o a los 25 s (la Pi vuelve a preguntar)
            q = parse_qs(urlparse(self.path).query)
            v = q.get("v", [""])[0]
            if "tv" in q and len(q["tv"][0]) < 20:  # la Pi cuenta su estado en cada pregunta; además sirve de latido ("age" en /status)
                STATUS.update(tv=q["tv"][0], video=q.get("video") == ["1"], at=time.time())
            with COND:
                COND.wait_for(lambda: str(VER[0]) != v, 25)
                return self.send(200, {"v": VER[0]})
        if self.path == "/status":
            st = STATUS.copy()
            return self.send(200, {"tv": st["tv"], "video": st["video"], "age": time.time() - st["at"]} if st else None)
        sha, rec = self.sha_arg(), None
        if sha:
            rec = load()["media"].get(sha)
        if not rec:
            return self.send(404, "not found")
        path = f"{MEDIA}/{rec['file']}"
        if not os.path.exists(path):
            return self.send(404, "not found")
        self.send_response(200)
        self.send_header("Content-Length", str(os.path.getsize(path)))
        self.end_headers()
        with open(path, "rb") as f:
            while chunk := f.read(1 << 20):
                self.wfile.write(chunk)

    def do_POST(self):
        if not self.auth():
            return
        u = urlparse(self.path)
        if u.path == "/status":
            try:
                b = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 1 << 10)))
                assert isinstance(b["tv"], str) and len(b["tv"]) < 20 and isinstance(b["video"], bool)
            except (ValueError, KeyError, TypeError, AssertionError):
                return self.send(400, 'se espera {"tv": "on", "video": true}')
            STATUS.update(tv=b["tv"], video=b["video"], at=time.time())
            return self.send(200, "ok")
        if u.path == "/command":
            return self.queue_command()
        if u.path != "/media":
            return self.send(404, "not found")
        name = os.path.basename(parse_qs(u.query).get("name", [""])[0])
        ext = os.path.splitext(name)[1].lower()
        left = int(self.headers.get("Content-Length", 0))
        if ext not in VIDEO | IMAGE or not left:
            return self.send(400, "hace falta ?name=archivo.ext (video o imagen conocida) y cuerpo no vacío")
        os.makedirs(MEDIA, exist_ok=True)
        tmp, h = f"{MEDIA}/{uuid.uuid4().hex}.tmp", hashlib.sha256()
        try:
            with open(tmp, "wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        os.unlink(tmp)
                        return self.send(400, "truncated")
                    f.write(chunk); h.update(chunk); left -= len(chunk)
        except OSError as e:  # disco lleno (el volumen de Hobby es de 5 GB)
            if os.path.exists(tmp):
                os.unlink(tmp)
            return self.send(507, f"no se pudo guardar: {e.strerror}")
        sha = h.hexdigest()
        with LOCK:
            s = load()
            if sha in s["media"]:
                os.unlink(tmp)
            else:
                os.replace(tmp, f"{MEDIA}/{sha}{ext}")
                s["media"][sha] = {"name": name, "file": sha + ext, "kind": "video" if ext in VIDEO else "image"}
                save(s)
        self.send(200, {"sha": sha})

    def queue_command(self):
        try:
            cmd = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 1 << 10)))["cmd"]
            assert cmd in ("on", "off", "console")
        except (ValueError, KeyError, TypeError, AssertionError):
            return self.send(400, 'se espera {"cmd": "on" | "off" | "console"}')
        with LOCK:
            s = load()
            s["command"] = {"id": uuid.uuid4().hex, "cmd": cmd, "at": time.time()}
            save(s)
        self.send(200, s["command"])

    def do_PUT(self):
        if not self.auth():
            return
        if self.path != "/state":
            return self.send(404, "not found")
        try:
            b = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 1 << 20)))
            assert isinstance(b, dict)
        except (ValueError, AssertionError):
            return self.send(400, "json inválido")
        with LOCK:
            s = load()
            pl, sc = b.get("playlist", s["playlist"]), b.get("schedule", s["schedule"])
            if not (isinstance(pl, list) and all(x in s["media"] for x in pl)):
                return self.send(400, "playlist: lista de sha que existan en /media")
            if sc is not None and not (isinstance(sc, dict) and all(isinstance(sc.get(k), str) and HHMM.fullmatch(sc[k]) for k in ("on", "off")) and sc["on"] != sc["off"]):
                return self.send(400, 'schedule: {"on": "HH:MM", "off": "HH:MM"} distintos, o null')
            s["playlist"], s["schedule"] = pl, sc
            save(s)
        self.send(200, s)

    def do_DELETE(self):
        if not self.auth():
            return
        sha = self.sha_arg()
        with LOCK:
            s = load()
            rec = s["media"].pop(sha, None) if sha else None
            if not rec:
                return self.send(404, "not found")
            s["playlist"] = [x for x in s["playlist"] if x != sha]
            save(s)
            os.unlink(f"{MEDIA}/{rec['file']}")
        self.send(200, s)


ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 8000))), H).serve_forever()
