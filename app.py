"""Kadro : serveur Flask qui relie le site à l'API vidéo d'Agnes AI.

La clé API reste ici, côté serveur. Les visiteurs n'ont aucune clé à saisir.
Pour partager une seule clé entre tous, le serveur gère :
  - une file d'attente (un envoi à Agnes toutes les KADRO_COOLDOWN secondes),
  - une vidéo à la fois par visiteur,
  - un quota par visiteur et par adresse, et un plafond quotidien pour tout le site.

Lancement local :  python app.py          puis  http://127.0.0.1:5000
Hébergeur       :  gunicorn app:app --workers 1 --threads 8 --bind 0.0.0.0:$PORT
"""
import hashlib
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import requests
from flask import Flask, g, jsonify, make_response, request, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix

BASE_DIR = Path(__file__).resolve().parent


def load_env_file(path):
    """Lit un fichier .env simple (CLE=valeur) sans dépendance supplémentaire."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env_file(BASE_DIR / ".env")


def env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


API_BASE = os.environ.get("AGNES_API_BASE", "https://apihub.agnes-ai.com").rstrip("/")
API_KEY = os.environ.get("AGNES_API_KEY", "").strip()
MODEL = os.environ.get("AGNES_VIDEO_MODEL", "agnes-video-v2.0")
COOLDOWN = env_int("KADRO_COOLDOWN", 60)            # limite gratuite annoncée : 1 vidéo par minute
VISITOR_DAILY = env_int("KADRO_VISITOR_DAILY", 3)   # vidéos par visiteur et par jour
IP_DAILY = env_int("KADRO_IP_DAILY", 0)             # vidéos par adresse et par jour (0 = désactivé)
DAILY_SECONDS = env_int("KADRO_DAILY_SECONDS", 500)  # secondes de vidéo par jour pour tout le site
MAX_QUEUE = env_int("KADRO_MAX_QUEUE", 10)          # personnes en attente au maximum
MAX_DUR = env_int("KADRO_MAX_DUR", 18)              # durée maximale proposée au public
KEEP_DAYS = env_int("KADRO_KEEP_DAYS", 7)           # durée de conservation des vidéos
ABANDON = env_int("KADRO_ABANDON", 90)              # secondes sans nouvelles : la demande en file est annulée
PROXIES = env_int("KADRO_PROXIES", 1)               # nombre de relais devant le serveur (hébergeur = 1)
SALT = os.environ.get("KADRO_SALT", "kadro")
DEBUG = os.environ.get("KADRO_DEBUG") == "1"

FPS = 24
# num_frames doit valoir 8n+1 et rester <= 441 (limites relevées dans la documentation d'Agnes).
DURATIONS = {5: 121, 10: 241, 15: 361, 18: 441}
# Seule taille confirmée : 1152x768. Les formats 9:16 et 1:1 sont obtenus par recadrage dans la page.
SIZE = (1152, 768)
RATIOS = ("16:9", "9:16", "1:1")

STYLE_HINTS = {
    "aurora": "northern lights over a starry night sky",
    "ocean": "ocean waves, golden light",
    "neon": "neon synthwave aesthetic, glowing grid",
    "cosmos": "deep space, nebula, stars",
    "city": "city at night, rain, neon reflections",
}
SPEED_HINTS = {1: "slow, smooth camera movement", 2: "dynamic movement", 3: "fast, energetic camera movement"}

DATA_DIR = Path(os.environ.get("KADRO_DATA_DIR", BASE_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
VIDEO_DIR = BASE_DIR / "static" / "videos"
VIDEO_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "kadro.db"

JOB_RE = re.compile(r"^[0-9a-f]{32}$")
ID_RE = re.compile(r"^[A-Za-z0-9_\-]{4,120}$")
DONE_WORDS = {"completed", "complete", "succeeded", "success", "done", "finished", "ready"}
FAILED_WORDS = {"failed", "failure", "error", "cancelled", "canceled", "expired", "rejected"}
ACTIVE = "('queued','submitting','running')"
COUNTED = "status NOT IN ('rejected','cancelled')"

app = Flask(__name__, static_folder=str(BASE_DIR / "static"), static_url_path="/static")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=PROXIES, x_proto=PROXIES, x_host=PROXIES)
_dl_lock = threading.Lock()
_downloading = set()


def log(*args):
    if DEBUG:
        print("[kadro]", *args, flush=True)


# ---------- base de données ----------
def db():
    conn = sqlite3.connect(DB_PATH, timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with closing(db()) as c:
        try:
            c.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
        c.execute(
            """CREATE TABLE IF NOT EXISTS jobs(
                id TEXT PRIMARY KEY, visitor TEXT, ip TEXT, prompt TEXT, ratio TEXT, dur INTEGER, speed INTEGER,
                style TEXT, status TEXT, agnes_id TEXT, error TEXT, created REAL, submitted REAL, last_seen REAL,
                attempts INTEGER DEFAULT 0, day TEXT, polled REAL DEFAULT 0, cache TEXT)"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS jobs_day ON jobs(day)")
        c.execute("CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status)")


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def usage(c, visitor, ip):
    day = today()
    one = lambda sql, *a: c.execute(sql, a).fetchone()[0]
    v = one(f"SELECT COUNT(*) FROM jobs WHERE day=? AND visitor=? AND {COUNTED}", day, visitor)
    i = one(f"SELECT COUNT(*) FROM jobs WHERE day=? AND ip=? AND {COUNTED}", day, ip)
    s = one(f"SELECT COALESCE(SUM(dur),0) FROM jobs WHERE day=? AND {COUNTED}", day)
    return v, i, s


# ---------- visiteur : cookie anonyme + adresse hachée ----------
@app.before_request
def identify():
    if request.endpoint == "static":
        return
    vid = request.cookies.get("kadro_vid", "")
    g.new_vid = not JOB_RE.match(vid)
    g.vid = uuid.uuid4().hex if g.new_vid else vid
    g.ip = hashlib.sha256((SALT + (request.remote_addr or "")).encode()).hexdigest()[:16]


@app.after_request
def set_cookie(resp):
    if getattr(g, "new_vid", False):
        resp.set_cookie("kadro_vid", g.vid, max_age=365 * 86400, httponly=True, samesite="Lax", secure=request.is_secure)
    return resp


def fail(message, code):
    return jsonify(error=message), code


# ---------- lecture tolérante des réponses d'Agnes ----------
# La documentation lue ne montre pas le détail des réponses : on cherche donc les champs
# connus (video_id, status, progress, video_url) à n'importe quel niveau de la réponse.
def walk(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k, v
            yield from walk(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from walk(item)


def find_id(data):
    for wanted in ("video_id", "task_id", "id"):
        for k, v in walk(data):
            if k == wanted and isinstance(v, (str, int)) and ID_RE.match(str(v)):
                return str(v)
    return None


def find_url(data):
    for k, v in walk(data):
        if k == "video_url" and isinstance(v, str) and v.startswith("http"):
            return v
    for k, v in walk(data):
        if isinstance(k, str) and k.lower().endswith("url") and isinstance(v, str) and v.startswith("http"):
            return v
    for _, v in walk(data):
        if isinstance(v, str) and re.match(r"^https?://\S+\.(mp4|webm|mov)(\?\S*)?$", v, re.I):
            return v
    return None


def find_status(data):
    for wanted in ("status", "state"):
        for k, v in walk(data):
            if k == wanted and isinstance(v, str):
                return v.lower()
    return ""


def find_progress(data):
    for k, v in walk(data):
        if k == "progress":
            try:
                value = float(str(v).strip().rstrip("%"))
                return max(0.0, min(100.0, value * 100 if 0 < value < 1 else value))
            except ValueError:
                return None
    return None


def find_error(data):
    for k, v in walk(data):
        if k in ("error", "message", "reason", "detail") and isinstance(v, (str, dict)) and v:
            return v if isinstance(v, str) else str(v)
    return ""


def headers():
    return {"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"}


def http_error_message(resp):
    if resp.status_code in (401, 403):
        return "La clé API du site est refusée par Agnes."
    if resp.status_code == 429:
        return "Agnes est saturé pour le moment."
    if resp.status_code == 413:
        return "Requête trop volumineuse pour Agnes."
    if resp.status_code == 400:
        return "Agnes a refusé les réglages demandés. " + resp.text[:160]
    return f"Agnes a répondu {resp.status_code}."


def build_prompt(text, style, speed):
    parts = [text.strip()]
    if style in STYLE_HINTS:
        parts.append(STYLE_HINTS[style])
    parts.append(SPEED_HINTS.get(speed, SPEED_HINTS[1]))
    return ". ".join(p.rstrip(".") for p in parts if p)


# ---------- file d'attente : un seul envoi à Agnes par créneau ----------
def claim_next():
    """Prend la plus ancienne demande si le créneau d'envoi est libre. Sûr même avec plusieurs processus."""
    now = time.time()
    with closing(db()) as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            c.execute("UPDATE jobs SET status='cancelled', error='Demande abandonnée.' "
                      "WHERE status='queued' AND last_seen < ?", (now - ABANDON,))
            c.execute("UPDATE jobs SET status='failed', error='Délai dépassé.' "
                      f"WHERE status IN ('submitting','running') AND created < ?", (now - 1800,))
            last = c.execute("SELECT MAX(submitted) FROM jobs").fetchone()[0] or 0
            job = None
            if now - last >= COOLDOWN:
                job = c.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created LIMIT 1").fetchone()
                if job:
                    c.execute("UPDATE jobs SET status='submitting', submitted=? WHERE id=?", (now, job["id"]))
            c.execute("COMMIT")
            return job
        except Exception:
            c.execute("ROLLBACK")
            raise


def requeue_or_reject(job, message, retry):
    status = "queued" if retry and job["attempts"] + 1 < 3 else "rejected"
    with closing(db()) as c:
        c.execute("UPDATE jobs SET status=?, error=?, attempts=attempts+1 WHERE id=?", (status, message, job["id"]))


def submit_job(job):
    payload = {
        "model": MODEL,
        "prompt": build_prompt(job["prompt"], job["style"], job["speed"]),
        "width": SIZE[0],
        "height": SIZE[1],
        "num_frames": DURATIONS[job["dur"]],
        "frame_rate": FPS,
    }
    log("envoi à Agnes", job["id"], payload)
    try:
        resp = requests.post(f"{API_BASE}/v1/videos", json=payload, headers=headers(), timeout=60)
    except requests.RequestException as exc:
        return requeue_or_reject(job, f"Agnes est injoignable ({exc.__class__.__name__}).", True)
    log("réponse création", resp.status_code, resp.text[:500])
    if resp.status_code in (408, 429, 500, 502, 503, 504, 520, 522, 524):
        return requeue_or_reject(job, http_error_message(resp), True)
    if not resp.ok:
        return requeue_or_reject(job, http_error_message(resp), False)
    try:
        agnes_id = find_id(resp.json())
    except ValueError:
        agnes_id = None
    if not agnes_id:
        return requeue_or_reject(job, "Agnes n'a pas renvoyé d'identifiant (voir KADRO_DEBUG=1).", False)
    with closing(db()) as c:
        c.execute("UPDATE jobs SET status='running', agnes_id=? WHERE id=?", (agnes_id, job["id"]))


def cleanup():
    cutoff = time.time() - KEEP_DAYS * 86400
    for path in VIDEO_DIR.glob("*.mp4"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass
    with closing(db()) as c:
        c.execute("DELETE FROM jobs WHERE created < ?", (time.time() - 30 * 86400,))


def worker_loop():
    last_clean = 0.0
    while True:
        try:
            job = claim_next() if API_KEY else None
            if job:
                submit_job(job)
                continue
            if time.time() - last_clean > 3600:
                cleanup()
                last_clean = time.time()
        except Exception as exc:  # le serveur doit survivre à une erreur isolée
            print("[kadro] erreur du worker :", exc, flush=True)
        time.sleep(1)


def poll_agnes(agnes_id):
    """Adresse de suivi recommandée d'abord, ancienne adresse en secours."""
    resp = requests.get(f"{API_BASE}/agnesapi", params={"video_id": agnes_id}, headers=headers(), timeout=30)
    log("suivi", resp.status_code, resp.text[:500])
    if resp.status_code == 404:
        resp = requests.get(f"{API_BASE}/v1/videos/{agnes_id}", headers=headers(), timeout=30)
        log("suivi (ancienne adresse)", resp.status_code, resp.text[:500])
    return resp


def download_video(job_id, url):
    target = VIDEO_DIR / f"{job_id}.mp4"
    if target.exists():
        return True
    with _dl_lock:
        if job_id in _downloading:
            return False
        _downloading.add(job_id)
    try:
        tmp = target.with_suffix(".part")
        with requests.get(url, stream=True, timeout=120) as r:
            r.raise_for_status()
            size = 0
            with open(tmp, "wb") as fh:
                for chunk in r.iter_content(1024 * 256):
                    size += len(chunk)
                    if size > 300 * 1024 * 1024:
                        raise ValueError("fichier trop gros")
                    fh.write(chunk)
        tmp.replace(target)
        return True
    except (requests.RequestException, ValueError, OSError) as exc:
        log("téléchargement échoué", exc)
        return False
    finally:
        with _dl_lock:
            _downloading.discard(job_id)


def queue_info(c, job):
    now = time.time()
    ahead = c.execute("SELECT COUNT(*) FROM jobs WHERE status='queued' AND created <= ?", (job["created"],)).fetchone()[0]
    last = c.execute("SELECT MAX(submitted) FROM jobs").fetchone()[0] or 0
    eta = max(0, COOLDOWN - (now - last)) + max(0, ahead - 1) * COOLDOWN
    return ahead, int(eta)


# ---------- routes ----------
@app.get("/")
def index():
    return send_from_directory(BASE_DIR / "templates", "index.html")


@app.get("/api/config")
def config():
    with closing(db()) as c:
        v, _, s = usage(c, g.vid, g.ip)
        queued = c.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','submitting')").fetchone()[0]
        row = c.execute(f"SELECT * FROM jobs WHERE visitor=? AND status IN {ACTIVE} ORDER BY created DESC LIMIT 1",
                        (g.vid,)).fetchone()
    active = None
    if row:
        active = {"id": row["id"], "prompt": row["prompt"], "ratio": row["ratio"], "dur": row["dur"],
                  "speed": row["speed"], "style": row["style"]}
    return jsonify(has_key=bool(API_KEY), durations=[d for d in sorted(DURATIONS) if d <= MAX_DUR], cooldown=COOLDOWN,
                   visitor_left=max(0, VISITOR_DAILY - v), visitor_limit=VISITOR_DAILY,
                   site_open=s + min(d for d in DURATIONS if d <= MAX_DUR) <= DAILY_SECONDS, queue=queued, active=active)


@app.post("/api/generate")
def generate():
    if not API_KEY:
        return fail("Le site n'a pas encore de clé API (voir LISEZMOI.md).", 500)
    body = request.get_json(silent=True) or {}
    prompt = str(body.get("prompt", "")).strip()
    if not prompt:
        return fail("Écrivez d'abord une phrase.", 400)
    if len(prompt) > 280:
        return fail("Le texte dépasse 280 caractères.", 400)
    try:
        dur = int(body.get("dur", 5))
        speed = int(body.get("speed", 1))
    except (TypeError, ValueError):
        return fail("Réglages invalides.", 400)
    style = str(body.get("style", "auto"))
    ratio = str(body.get("ratio", "16:9"))
    if dur not in DURATIONS or dur > MAX_DUR or speed not in SPEED_HINTS or ratio not in RATIOS:
        return fail("Réglages invalides.", 400)
    if style != "auto" and style not in STYLE_HINTS:
        return fail("Réglages invalides.", 400)

    now = time.time()
    job_id = uuid.uuid4().hex
    with closing(db()) as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            if c.execute(f"SELECT 1 FROM jobs WHERE visitor=? AND status IN {ACTIVE}", (g.vid,)).fetchone():
                c.execute("ROLLBACK")
                return fail("Une de vos vidéos est déjà en cours.", 409)
            v, i, s = usage(c, g.vid, g.ip)
            if s + dur > DAILY_SECONDS:
                c.execute("ROLLBACK")
                return fail("Le quota du jour est atteint pour tout le site. Revenez demain.", 429)
            if v >= VISITOR_DAILY or (IP_DAILY > 0 and i >= IP_DAILY):
                c.execute("ROLLBACK")
                return fail(f"Vous avez utilisé vos {VISITOR_DAILY} vidéos du jour. Revenez demain.", 429)
            if c.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0] >= MAX_QUEUE:
                c.execute("ROLLBACK")
                return fail("La file d'attente est pleine. Réessayez dans quelques minutes.", 503)
            c.execute(
                "INSERT INTO jobs(id,visitor,ip,prompt,ratio,dur,speed,style,status,created,last_seen,day) "
                "VALUES(?,?,?,?,?,?,?,?,'queued',?,?,?)",
                (job_id, g.vid, g.ip, prompt, ratio, dur, speed, style, now, now, today()),
            )
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        job = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        position, eta = queue_info(c, job)
    return jsonify(id=job_id, position=position, eta=eta)


@app.get("/api/status/<job_id>")
def status(job_id):
    if not JOB_RE.match(job_id):
        return fail("Identifiant invalide.", 400)
    now = time.time()
    with closing(db()) as c:
        job = c.execute("SELECT * FROM jobs WHERE id=? AND visitor=?", (job_id, g.vid)).fetchone()
        if not job:
            return fail("Demande introuvable (le serveur a peut-être redémarré). Relancez.", 404)
        c.execute("UPDATE jobs SET last_seen=? WHERE id=?", (now, job_id))
        state = job["status"]
        if state == "queued":
            position, eta = queue_info(c, job)
            return jsonify(status="queued", position=position, eta=eta)
    if state == "submitting":
        return jsonify(status="pending", progress=None)
    if state == "running":
        return poll_running(job, now)
    if state == "done":
        return done_response(job)
    return jsonify(status="failed", error=job["error"] or "La génération a échoué.")


def done_response(job):
    if (VIDEO_DIR / f"{job['id']}.mp4").exists():
        return jsonify(status="done", progress=100, url=f"/static/videos/{job['id']}.mp4")
    if job["cache"] and str(job["cache"]).startswith("http"):
        return jsonify(status="done", progress=100, url=job["cache"], remote=True)
    return jsonify(status="failed", error="La vidéo n'est plus disponible.")


def poll_running(job, now):
    if now - (job["polled"] or 0) < 3 and job["cache"] and not str(job["cache"]).startswith("http"):
        return jsonify(status="pending", progress=float(job["cache"]))
    try:
        resp = poll_agnes(job["agnes_id"])
    except requests.RequestException:
        return jsonify(status="pending", progress=None)
    with closing(db()) as c:
        c.execute("UPDATE jobs SET polled=? WHERE id=?", (now, job["id"]))
    if resp.status_code in (408, 429, 500, 502, 503, 504, 520, 522, 524):
        return jsonify(status="pending", progress=None)
    if not resp.ok:
        return mark_failed(job, http_error_message(resp))
    try:
        data = resp.json()
    except ValueError:
        return jsonify(status="pending", progress=None)
    state, url = find_status(data), find_url(data)
    if state in FAILED_WORDS:
        return mark_failed(job, find_error(data) or "Agnes n'a pas pu générer cette vidéo.")
    if url or state in DONE_WORDS:
        if not url:
            return mark_failed(job, "La vidéo est prête mais son adresse est introuvable (voir KADRO_DEBUG=1).")
        if not download_video(job["id"], url):
            if job["id"] in _downloading:
                return jsonify(status="pending", progress=99)
        with closing(db()) as c:
            c.execute("UPDATE jobs SET status='done', cache=? WHERE id=?", (url, job["id"]))
        return done_response({**dict(job), "cache": url})
    progress = find_progress(data)
    if progress is not None:
        with closing(db()) as c:
            c.execute("UPDATE jobs SET cache=? WHERE id=?", (str(progress), job["id"]))
    return jsonify(status="pending", progress=progress)


def mark_failed(job, message):
    with closing(db()) as c:
        c.execute("UPDATE jobs SET status='failed', error=? WHERE id=?", (message, job["id"]))
    return jsonify(status="failed", error=message)


@app.post("/api/cancel/<job_id>")
def cancel(job_id):
    if not JOB_RE.match(job_id):
        return fail("Identifiant invalide.", 400)
    with closing(db()) as c:
        cur = c.execute("UPDATE jobs SET status='cancelled', error='Annulée.' WHERE id=? AND visitor=? AND status='queued'",
                        (job_id, g.vid))
    return jsonify(cancelled=cur.rowcount == 1)


init_db()
threading.Thread(target=worker_loop, daemon=True, name="kadro-worker").start()

if __name__ == "__main__":
    if not API_KEY:
        print("\n  Aucune clé API trouvée. Créez un fichier .env avec :  AGNES_API_KEY=votre_clé\n")
    port = env_int("KADRO_PORT", env_int("PORT", 5000))
    app.run(host=os.environ.get("KADRO_HOST", "127.0.0.1"), port=port, debug=False, threaded=True)
