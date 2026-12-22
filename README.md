# Renforts de réservations

Outil local (Windows) qui calcule et dessine les renforts HA autour des réservations des plans de dalles
en treillis soudés, à partir d'un plan DXF exporté d'AutoCAD LT.

- Lit les réservations, les treillis (blocs avec attributs TYPE et N°), les voiles, les poutres et les décaissés.
- Applique la fiche « Renfort de dalles autour des réservations » : a = section TS × L / 2, b = section TS × l / 2,
  longueur = L + l + 2 × recouvrement, crosses de 15 Ø dans les voiles, les poutres et en bord de dalle.
- Dessine barres, repères et légende au format du bureau (calques `CEH-ACIERS BARRES DE RENFORT` et `CEH-TS`).
- Site local : glisser le DXF, contrôler (vue zoomable), modifier par écrit (`R12 : supprimer`, `23 : HA16`),
  télécharger le DXF des renforts à coller avec `COLLERORIG`.

Les plans restent sur le PC : le site tourne en local (http://localhost:8000).

## Installation
Version portable : dézipper le dossier `RenfortsReservations` (Python embarqué dans `python/`, non versionné ici),
puis double-cliquer sur `LANCER.bat`. À chaque lancement, `maj.ps1` récupère la dernière version du code
de ce dépôt (le dossier `python/` n'est jamais modifié).

Développement : `pip install -r requirements.txt`, puis `uvicorn app:app --port 8000`
ou `python calculer.py plan.dxf`.

## Fichiers
- `moteur.py` : lecture du plan, calcul, dessin, légende.
- `app.py` + `static/index.html` : le site.
- `regles_bureau.json` : règles et réglages (calques, recouvrement, catalogue ADETS NF A 35-080-2…).
- `VERSION` : numéro de version, affiché à la mise à jour.
