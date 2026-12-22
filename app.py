"""Site web : renforts de réservations.  Lancer :  uvicorn app:app --port 8000"""
from __future__ import annotations

import copy
import json
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from moteur import REGLES_DEFAUT, Moteur, lire_modifs

ICI = Path(__file__).parent
JOBS = Path(tempfile.gettempdir()) / "renforts_jobs"
JOBS.mkdir(exist_ok=True)
TAILLE_MAX = 80 * 1024 * 1024
DUREE_CONSERVATION_S = 24 * 3600

app = FastAPI(title="Renforts de réservations")

# paramètres modifiables depuis la page : clé -> (chemin dans les règles, conversion depuis la valeur du formulaire)
PARAMS = {
    "recouvrement": (["recouvrement_en_diametres"], float),
    "espace_cm": (["espace_mini_barre_m"], lambda v: float(v) / 100),
    "seuil_cm": (["seuil_renfort_m"], lambda v: float(v) / 100),
    "diametre_min": (["diametre_min_mm"], int),
    "barres_max": (["barres_max_par_cote"], int),
    "arrondi_cm": (["arrondi_longueur_m"], lambda v: float(v) / 100),
    "rep_inf": (["premier_repere", "INF"], int),
    "rep_sup": (["premier_repere", "SUP"], int),
    "harmoniser_cm": (["harmoniser_longueurs_cm"], float),
}


def regles_defaut():
    return json.loads(REGLES_DEFAUT.read_text(encoding="utf-8"))


def nettoyer_vieux_jobs():
    now = time.time()
    for d in JOBS.iterdir():
        if d.is_dir() and now - d.stat().st_mtime > DUREE_CONSERVATION_S:
            shutil.rmtree(d, ignore_errors=True)


@app.get("/", response_class=HTMLResponse)
def index():
    return (ICI / "static" / "index.html").read_text(encoding="utf-8")


@app.get("/api/parametres")
def parametres():
    R = regles_defaut()
    return {
        "recouvrement": R["recouvrement_en_diametres"],
        "espace_cm": round(R["espace_mini_barre_m"] * 100),
        "seuil_cm": round(R["seuil_renfort_m"] * 100),
        "diametre_min": R.get("diametre_min_mm", 8),
        "barres_max": R["barres_max_par_cote"],
        "arrondi_cm": round(R["arrondi_longueur_m"] * 100),
        "rep_inf": R.get("premier_repere", {}).get("INF", 1),
        "rep_sup": R.get("premier_repere", {}).get("SUP", 50),
        "harmoniser_cm": R.get("harmoniser_longueurs_cm", 10),
        "catalogue": R["catalogue_treillis_cm2_par_m"],
    }


@app.post("/api/calcul")
def calcul(fichier: UploadFile = File(...), parametres: str = Form("{}")):
    nettoyer_vieux_jobs()
    if not fichier.filename.lower().endswith(".dxf"):
        raise HTTPException(400, "Envoyez un fichier .dxf (dans AutoCAD LT : Enregistrer sous → DXF).")
    job = uuid.uuid4().hex
    dossier = JOBS / job
    dossier.mkdir()
    base = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(fichier.filename).stem)[:60] or "plan"
    src = dossier / "source.dxf"
    taille = 0
    with open(src, "wb") as f:
        while chunk := fichier.file.read(1024 * 1024):
            taille += len(chunk)
            if taille > TAILLE_MAX:
                shutil.rmtree(dossier, ignore_errors=True)
                raise HTTPException(413, "Fichier trop gros (80 Mo maximum).")
            f.write(chunk)

    R = regles_defaut()
    try:
        P = json.loads(parametres or "{}")
    except json.JSONDecodeError:
        P = {}
    for cle, (chemin, conv) in PARAMS.items():
        if cle in P and P[cle] not in ("", None):
            cible = R
            for k in chemin[:-1]:
                cible = cible.setdefault(k, {})
            cible[chemin[-1]] = conv(P[cle])

    (dossier / "regles.json").write_text(json.dumps(R, ensure_ascii=False), encoding="utf-8")
    (dossier / "base.txt").write_text(base, encoding="utf-8")
    (dossier / "nom.txt").write_text(fichier.filename, encoding="utf-8")
    try:
        res = executer(job, [])
    except Exception as ex:  # fichier illisible, etc.
        shutil.rmtree(dossier, ignore_errors=True)
        raise HTTPException(422, f"Impossible de traiter ce plan : {ex}")
    return JSONResponse(res)


def executer(job: str, modifs: list, messages=None):
    """Calcule (ou recalcule avec les modifications) et enregistre les fichiers du job.
    Le plan source reste dans le dossier du job (sur ce PC) pour permettre les modifications ; effacé après 24 h."""
    dossier = JOBS / job
    R = json.loads((dossier / "regles.json").read_text(encoding="utf-8"))
    base = (dossier / "base.txt").read_text(encoding="utf-8")
    t0 = time.time()
    m = Moteur(dossier / "source.dxf", copy.deepcopy(R), modifs).calculer()
    fichiers = m.exporter(dossier, base)
    apercus = m.apercus(dossier, base)
    v = int(time.time())
    res = m.resultat()
    res.update(job=job, duree_s=round(time.time() - t0, 1), nom=(dossier / "nom.txt").read_text(encoding="utf-8"),
               fichiers={k: f"/api/jobs/{job}/{f}?v={v}" for k, f in fichiers.items()},
               apercus={k: f"/api/jobs/{job}/{f}?v={v}" for k, f in apercus.items()},
               modifs=[x.get("texte", "") for x in modifs],
               messages=(messages or []) + res.get("messages_modifs", []))
    (dossier / "modifs.json").write_text(json.dumps(modifs, ensure_ascii=False), encoding="utf-8")
    (dossier / "resultat.json").write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    return res


def _job(job: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", job) or not (JOBS / job / "source.dxf").is_file():
        raise HTTPException(404, "Calcul introuvable (plus de 24 h ?) : renvoyez le plan.")
    return JOBS / job


@app.post("/api/jobs/{job}/modifier")
def modifier(job: str, donnees: dict = Body(...)):
    """Ajoute des modifications écrites (« R12 : supprimer », « 23 : HA16 »...) et recalcule."""
    dossier = _job(job)
    prec = json.loads((dossier / "resultat.json").read_text(encoding="utf-8"))
    modifs = json.loads((dossier / "modifs.json").read_text(encoding="utf-8")) if (dossier / "modifs.json").is_file() else []
    if donnees.get("tout_annuler"):
        modifs, messages = [], ["Toutes les modifications ont été annulées."]
    else:
        nouvelles, messages = lire_modifs(str(donnees.get("texte", ""))[:5000], prec.get("reperes", {}))
        if not nouvelles:
            return JSONResponse(dict(prec, messages=messages or ["Rien à modifier."]))
        modifs = modifs + nouvelles
    try:
        res = executer(job, modifs, messages)
    except Exception as ex:
        raise HTTPException(422, f"Impossible d'appliquer ces modifications : {ex}")
    return JSONResponse(res)


@app.get("/api/jobs/{job}/{nom}")
def telecharger(job: str, nom: str):
    if not re.fullmatch(r"[0-9a-f]{32}", job) or not re.fullmatch(r"[A-Za-z0-9_.-]+", nom):
        raise HTTPException(404)
    p = (JOBS / job / nom)
    if not p.is_file() or nom in ("resultat.json", "source.dxf", "regles.json", "modifs.json", "base.txt", "nom.txt"):
        raise HTTPException(404)
    return FileResponse(p, filename=nom)
