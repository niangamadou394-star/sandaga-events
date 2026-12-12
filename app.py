import csv, io, os, json, hmac, datetime as dt
from functools import wraps
from flask import Flask, request, jsonify, send_from_directory, Response, abort
import psycopg
from psycopg.rows import dict_row

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 12 * 1024 * 1024
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
DB_URL = os.environ.get("DATABASE_URL", "")
ADMIN_USER = "comite"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
# Fin du 16 décembre 2026, heure de Dakar (GMT)
DEADLINE = dt.datetime(2026, 12, 17, 0, 0, tzinfo=dt.timezone.utc)

TEXT_FIELDS = ["prenom", "nom", "telephone", "email", "numero_carte_etudiant", "composante", "niveau",
               "filiere", "titre_projet", "secteur", "stade", "resume_projet",
               "engagement_formation", "consentement_donnees"]
FILE_FIELDS = {"note_projet": "Note de projet", "lettre_motivation": "Lettre de motivation",
               "copie_carte_etudiant": "Carte d'étudiant"}
CHOICES = {"composante": {"UFR SEG", "IPSL", "AGRO"}, "niveau": {"L2", "L3", "Master"}}
MAX_FILE = 8 * 1024 * 1024


def db():
    return psycopg.connect(DB_URL, row_factory=dict_row)


def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS candidatures (
            id SERIAL PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), data JSONB NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS fichiers (
            id SERIAL PRIMARY KEY, candidature_id INT NOT NULL REFERENCES candidatures(id) ON DELETE CASCADE,
            champ TEXT NOT NULL, nom TEXT NOT NULL, mime TEXT, contenu BYTEA NOT NULL)""")


_ready = False


def ensure_db():
    global _ready
    if not _ready:
        init_db()
        _ready = True


@app.before_request
def _init():
    if request.path.startswith(("/candidature", "/admin")):
        ensure_db()


try:
    if DB_URL:
        ensure_db()
except Exception as e:  # base pas encore prête : on réessaiera à la première requête
    print("init_db différé :", e)


PUBLIC_URL = os.environ.get("PUBLIC_URL", "https://cafe-entrepreneurial-7tr2.onrender.com")


@app.get("/")
def index():
    from flask import redirect
    return redirect(PUBLIC_URL, 302)


@app.get("/merci")
def merci():
    return send_from_directory(STATIC, "merci.html")


@app.get("/logo.png")
def logo():
    return send_from_directory(STATIC, "logo.png", max_age=86400)


ALLOWED_ORIGINS = {o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()}


@app.after_request
def cors(resp):
    origin = request.headers.get("Origin", "")
    if origin and (origin in ALLOWED_ORIGINS or origin.endswith(".onrender.com")):
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
    return resp


@app.get("/healthz")
def health():
    return "ok"


@app.errorhandler(413)
def too_big(_):
    return jsonify(ok=False, error="Tes fichiers sont trop lourds. Compresse-les (8 Mo maximum au total) puis réessaie."), 413


@app.post("/candidature")
def candidature():
    if request.form.get("bot-field"):
        return jsonify(ok=True)
    if dt.datetime.now(dt.timezone.utc) >= DEADLINE:
        return jsonify(ok=False, error="Les candidatures sont closes."), 403
    data = {k: (request.form.get(k) or "").strip()[:2000] for k in TEXT_FIELDS}
    missing = [k for k, v in data.items() if not v]
    if missing:
        return jsonify(ok=False, error="Merci de remplir tous les champs obligatoires."), 400
    for k, allowed in CHOICES.items():
        if data[k] not in allowed:
            return jsonify(ok=False, error="Composante ou niveau invalide."), 400
    files = []
    for champ in FILE_FIELDS:
        f = request.files.get(champ)
        if not f or not f.filename:
            return jsonify(ok=False, error="Merci de joindre les trois documents demandés."), 400
        content = f.read()
        if not content or len(content) > MAX_FILE:
            return jsonify(ok=False, error="Un des fichiers est vide ou trop lourd."), 400
        files.append((champ, f.filename[:200], f.mimetype, content))
    with db() as c:
        cid = c.execute("INSERT INTO candidatures (data) VALUES (%s) RETURNING id", (json.dumps(data),)).fetchone()["id"]
        for champ, nom, mime, content in files:
            c.execute("INSERT INTO fichiers (candidature_id, champ, nom, mime, contenu) VALUES (%s,%s,%s,%s,%s)",
                      (cid, champ, nom, mime, content))
    return jsonify(ok=True, id=cid)


def admin_required(fn):
    @wraps(fn)
    def wrap(*a, **kw):
        k = request.args.get("k", "")
        if ADMIN_TOKEN and len(ADMIN_TOKEN) >= 20 and hmac.compare_digest(k, ADMIN_TOKEN):
            return fn(*a, **kw)
        auth = request.authorization
        ok = (auth is not None and ADMIN_PASSWORD and auth.username == ADMIN_USER
              and hmac.compare_digest(auth.password or "", ADMIN_PASSWORD))
        if not ok:
            return Response("Accès réservé au comité.", 401, {"WWW-Authenticate": 'Basic realm="Comite"'})
        return fn(*a, **kw)
    return wrap


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


@app.get("/admin")
@admin_required
def admin():
    with db() as c:
        rows = c.execute("SELECT id, created_at, data FROM candidatures ORDER BY id DESC").fetchall()
        fs = c.execute("SELECT id, candidature_id, champ, nom FROM fichiers ORDER BY id").fetchall()
    byc = {}
    for f in fs:
        byc.setdefault(f["candidature_id"], []).append(f)
    counts = {}
    for r in rows:
        k = (r["data"].get("composante"), r["data"].get("niveau"))
        counts[k] = counts.get(k, 0) + 1
    recap = " · ".join(f"{c} {n} : {v}" for (c, n), v in sorted(counts.items())) or "Aucune candidature"
    k = request.args.get("k", "")
    q = f"?k={esc(k)}" if k else ""
    trs = []
    for r in rows:
        d = r["data"]
        links = " ".join(f'<a href="/admin/fichier/{f["id"]}{q}">{esc(FILE_FIELDS.get(f["champ"], f["champ"]))}</a>'
                         for f in byc.get(r["id"], []))
        date = r["created_at"].astimezone(dt.timezone.utc).strftime("%d/%m %H:%M")
        trs.append(f"<tr><td>{r['id']}</td><td>{date}</td><td><b>{esc(d.get('prenom'))} {esc(d.get('nom'))}</b><br>"
                   f"{esc(d.get('telephone'))}<br>{esc(d.get('email'))}<br>Carte : {esc(d.get('numero_carte_etudiant'))}</td>"
                   f"<td>{esc(d.get('composante'))}<br>{esc(d.get('niveau'))}<br>{esc(d.get('filiere'))}</td>"
                   f"<td><b>{esc(d.get('titre_projet'))}</b><br><small>{esc(d.get('secteur'))} · {esc(d.get('stade'))}</small>"
                   f"<p>{esc(d.get('resume_projet'))}</p></td><td>{links}</td></tr>")
    html = f"""<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>Candidatures - Café Entrepreneurial</title><style>
body{{font-family:system-ui,sans-serif;margin:0;background:#F6ECDC;color:#341E14}}header{{background:#341E14;color:#FFFAF2;padding:18px 20px}}
h1{{margin:0;font-size:1.4rem}}.bar{{padding:14px 20px;display:flex;gap:12px;flex-wrap:wrap;align-items:center}}
a.btn{{background:#E2762E;color:#fff;padding:9px 16px;border-radius:999px;text-decoration:none;font-weight:700}}
.wrap{{overflow-x:auto;padding:0 20px 30px}}table{{border-collapse:collapse;width:100%;background:#FFFAF2;font-size:.9rem}}
td,th{{border:1px solid #E2D2BE;padding:8px;vertical-align:top;text-align:left}}th{{background:#4E2E1E;color:#fff}}
td p{{margin:6px 0 0;max-width:420px}}td a{{display:block;color:#BE581E;font-weight:600}}</style></head><body>
<header><h1>Café Entrepreneurial · {len(rows)} candidature(s)</h1></header>
<div class="bar"><a class="btn" href="/admin/export.csv{q}">Exporter en CSV</a><span>{esc(recap)}</span></div>
<div class="wrap"><table><tr><th>#</th><th>Date (GMT)</th><th>Candidat</th><th>Parcours</th><th>Projet</th><th>Pièces</th></tr>
{''.join(trs)}</table></div></body></html>"""
    return html


@app.get("/admin/fichier/<int:fid>")
@admin_required
def fichier(fid):
    with db() as c:
        f = c.execute("SELECT f.nom, f.mime, f.contenu, f.champ, c.data FROM fichiers f JOIN candidatures c ON c.id=f.candidature_id WHERE f.id=%s", (fid,)).fetchone()
    if not f:
        abort(404)
    ext = os.path.splitext(f["nom"])[1]
    name = f"{f['data'].get('nom','')}_{f['data'].get('prenom','')}_{f['champ']}{ext}".replace(" ", "_")
    return Response(bytes(f["contenu"]), mimetype=f["mime"] or "application/octet-stream",
                    headers={"Content-Disposition": f"inline; filename*=UTF-8''{__import__('urllib.parse').parse.quote(name)}"})


@app.get("/admin/export.csv")
@admin_required
def export():
    with db() as c:
        rows = c.execute("SELECT id, created_at, data FROM candidatures ORDER BY id").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["id", "date"] + TEXT_FIELDS)
    for r in rows:
        w.writerow([r["id"], r["created_at"].strftime("%Y-%m-%d %H:%M")] + [r["data"].get(k, "") for k in TEXT_FIELDS])
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=candidatures-cafe-entrepreneurial.csv"})
