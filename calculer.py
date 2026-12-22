"""Version ligne de commande : python calculer.py plan.dxf  (résultats à côté du plan)"""
import sys
from pathlib import Path
from moteur import Moteur

plan = Path(sys.argv[1])
m = Moteur(plan).calculer()
print(m.exporter(plan.parent, plan.stem))
print(m.apercus(plan.parent, plan.stem))
r = m.resultat()
print(f"{r['stats']['reservations']} réservations, {r['poids_total']} kg, {r['nb_alertes']} points à vérifier")
