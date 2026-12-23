"""Moteur de calcul des renforts HA autour des réservations de dalle.

Règles (fiche « Renfort de dalles autour des réservations ») :
  * renfort si la réservation (ou le groupe de réservations) dépasse Ø12 / 12x12
  * réservations trop proches pour passer une barre entre elles -> regroupées (rectangle englobant L x l)
    sinon chacune a ses barres ; deux barres de part et d'autre d'un espace -> une barre commune
    (sections additionnées) ; deux barres bout à bout le long de deux réservations -> une seule barre
  * a (barres // Y local, à gauche et à droite) : section TS dans ce sens × L / 2 par côté
  * b (barres // X local, dessous et dessus)    : section TS dans ce sens × l / 2 par côté
  * longueur développée = L + l + 2 × recouvrement, arrondie (10 cm) + crosses
  * calcul en nappe inférieure ET supérieure (TS lu dans le plan correspondant)
  * barre qui arrive dans un voile (hachures grises) : ancrée au milieu du voile avec une crosse de 15 Ø
  * barre qui tomberait dans le voile (réservation collée au voile) : supprimée ; murs sup (violet) : ignorés
  * une barre ne doit jamais traverser une réservation : si c'est le cas (réservations en biais),
    le groupe est recalculé avec des barres tournées dans l'axe des réservations ;
    si ça ne suffit pas, les réservations sont regroupées

Dessin identique aux plans du bureau : barres sur « CEH-ACIERS BARRES DE RENFORT » (couleur 4),
repères cerclés sur « CEH-TS » (couleur 3), placés là où ils gênent le moins (murs, traits, textes),
légende « LEGENDE RENFORTS HA ... » (cadre couleur 6).
"""
from __future__ import annotations

import csv
import json
import re
import logging
import math
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

import ezdxf
from ezdxf import path as ezpath
from ezdxf.bbox import BoundingBox, extents
from ezdxf.enums import TextEntityAlignment
from shapely import affinity
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union
from shapely.strtree import STRtree

# messages sans conséquence d'ezdxf (« copy process ignored ... ») : on les masque
logging.getLogger("ezdxf").setLevel(logging.ERROR)

REGLES_DEFAUT = Path(__file__).with_name("regles_bureau.json")
MC = TextEntityAlignment.MIDDLE_CENTER


def sect(d):  # cm²
    return math.pi * (d / 10) ** 2 / 4


def kgm(d):  # kg/m
    return 0.00617 * d * d


def match(pats, s):
    return any(fnmatchcase(s.upper(), p.upper()) for p in pats)


def cm(x):
    return int(round(x * 100))


def rot(p, a):
    c, s = math.cos(a), math.sin(a)
    return (p[0] * c - p[1] * s, p[0] * s + p[1] * c)


# --------------------------------------------------------------------------- données
@dataclass
class Resa:
    bb: BoundingBox      # repère plan
    geom: object         # forme réelle (cercle, polygone, rectangle), repère plan
    decaisse: bool = False


@dataclass
class Groupe:
    ref: str
    nappe: str
    bb: BoundingBox      # rectangle englobant dans le repère local (tourné de ang)
    bbw: BoundingBox     # rectangle englobant dans le repère plan
    ang: float           # rotation du repère local (radians)
    L: float
    l: float
    membres: list        # indices des réservations
    ts: dict | None = None
    calculs: dict = field(default_factory=dict)   # sens -> dict(section_ts, dim, besoin)
    alertes: list = field(default_factory=list)
    infos: list = field(default_factory=list)

    @property
    def nb_resas(self):
        return len(self.membres)


@dataclass
class Barre:
    """Une position de barre(s) (n barres parallèles espacées de 5 cm), coordonnées dans le repère local."""
    nappe: str
    ang: float
    orient: str          # "V" (// Y local) ou "H" (// X local)
    coord: float         # x local si V, y local si H
    a0: float            # début le long de l'axe
    a1: float            # fin le long de l'axe
    crosse0: bool
    crosse1: bool
    n: int
    d: int
    besoin: float        # section à reprendre à cette position (cm²)
    dehors: int          # -1 / +1 : côté opposé à la réservation
    groupes: list        # références des groupes servis
    sens: str            # "a" ou "b"
    entre: bool = False  # barre commune entre deux réservations
    marque: object = None

    @property
    def nb_crosses(self):
        return int(self.crosse0) + int(self.crosse1)

    def P(self, a, o=0.0):
        """Point local -> plan, à l'abscisse a le long de la barre, décalé de o."""
        p = (self.coord + o, a) if self.orient == "V" else (a, self.coord + o)
        return rot(p, self.ang)

    def ligne(self):
        return LineString([self.P(self.a0), self.P(self.a1)])


@dataclass
class Marque:
    """Un repère cerclé : une ou plusieurs barres identiques et parallèles."""
    nappe: str
    barres: list
    k: int               # nombre de barres désignées (« 2 HA12 »)
    d: int
    droit_cm: int
    crosse_cm: int
    nb_crosses: int
    repere: int = 0
    dessin: dict | None = None

    @property
    def total_cm(self):
        return self.droit_cm + self.nb_crosses * self.crosse_cm

    @property
    def cle(self):
        return (self.k, self.d, self.droit_cm, self.nb_crosses)

    @property
    def designation(self):
        return f"{self.k} HA{self.d} x {self.total_cm}"


# --------------------------------------------------------------------------- moteur
class Moteur:
    def __init__(self, dxf_path, regles: dict | None = None, modifs: list | None = None):
        self.R = regles or json.loads(REGLES_DEFAUT.read_text(encoding="utf-8"))
        self.u = self.R["unite_dessin_m"]
        self.k = 0.01 / self.u          # facteur : tailles graphiques exprimées pour un dessin en cm
        self.path = Path(dxf_path)
        try:
            self.doc = ezdxf.readfile(self.path)
        except ezdxf.DXFStructureError:
            from ezdxf import recover
            self.doc, _ = recover.readfile(self.path)
        self.msp = self.doc.modelspace()
        self.resas: list[Resa] = []
        self.groupes: list[Groupe] = []
        self.barres: list[Barre] = []
        self.marques: list[Marque] = []
        self.legende: dict[str, list] = {}
        self.stats = {}
        self._voiles_loc = {}
        self._num = 0
        self._reperes_places = False
        self.modifs = modifs or []
        self.messages_modifs = []

    # ------------------------------------------------------------ lecture du plan
    def _walk(self, ents, fn, depth=0):
        for e in ents:
            if fn(e) is False:
                continue
            if e.dxftype() in ("INSERT", "DIMENSION") and depth < 8:
                try:
                    self._walk(e.virtual_entities(), fn, depth + 1)
                except Exception:
                    pass

    def _forme_resa(self, e, b):
        """Forme réelle d'une réservation : cercle si c'en est un, sinon polygone ou rectangle."""
        rect = box(b.extmin.x, b.extmin.y, b.extmax.x, b.extmax.y)
        try:
            if e.dxftype() == "CIRCLE":
                c = e.ocs().to_wcs(e.dxf.center)     # cercles en miroir : centre dans le repère de l'objet
                return Point(c.x, c.y).buffer(e.dxf.radius, 16)
            if e.dxftype() == "LWPOLYLINE" and e.closed and len(e) >= 3:
                pg = Polygon([(p.x, p.y) for p in e.vertices_in_wcs()])
                return pg if pg.is_valid and pg.area > 0 else rect
            if e.dxftype() == "INSERT":
                cercles = [v for v in e.virtual_entities() if v.dxftype() == "CIRCLE"]
                if cercles:
                    c = max(cercles, key=lambda v: v.dxf.radius)
                    if 2 * c.dxf.radius >= 0.8 * max(b.size.x, b.size.y):
                        cw = c.ocs().to_wcs(c.dxf.center)
                        return Point(cw.x, cw.y).buffer(c.dxf.radius, 16)
        except Exception:
            pass
        return rect

    def reservations(self):
        D = self.R["detection"]
        tmax = D["taille_max_reservation_m"] / self.u
        out = []

        def fn(e):
            lay = e.dxf.get("layer", "0")
            bloc = e.dxftype() == "INSERT" and match(D["noms_blocs_reservation"], e.dxf.name)
            res = bloc or (match(D["calques_reservation"], lay) and not match(D.get("calques_zones_ignorees", []), lay))
            # contours en pointillés (type de ligne CACHE…) autour d'un carottage : pas une réservation
            lt = e.dxf.get("linetype", "BYLAYER") if e.dxf.is_supported("linetype") else "BYLAYER"
            if res and not bloc and match(D.get("types_ligne_ignores", []), lt):
                res = False
            if res and e.dxftype() in ("INSERT", "CIRCLE", "LWPOLYLINE", "POLYLINE", "HATCH"):
                try:
                    b = extents([e])
                except Exception:
                    b = None
                if b and b.has_data and 0 < min(b.size.x, b.size.y) and max(b.size.x, b.size.y) <= tmax:
                    out.append(Resa(b, self._forme_resa(e, b)))
                    return False
            return None

        self._walk(self.msp, fn)

        # décaissés (zones PLB pointillées) : renforcés en nappe supérieure seulement
        dmax = D.get("taille_max_decaisse_m", 6.0) / self.u
        pats = D.get("calques_decaisses", [])
        vus = []

        def fd(e):
            if e.dxftype() in ("LWPOLYLINE", "HATCH") and match(pats, e.dxf.get("layer", "0")):
                if e.dxftype() == "LWPOLYLINE" and not e.closed:
                    return None
                try:
                    b = extents([e])
                except Exception:
                    return None
                if not (b.has_data and 0 < min(b.size.x, b.size.y) and max(b.size.x, b.size.y) <= dmax):
                    return None
                if max(b.size.x, b.size.y) < self.R["seuil_renfort_m"] / self.u:
                    return None
                cle = (round(b.extmin.x / 5), round(b.extmin.y / 5), round(b.extmax.x / 5), round(b.extmax.y / 5))
                if cle in vus:
                    return None
                vus.append(cle)
                out.append(Resa(b, box(b.extmin.x, b.extmin.y, b.extmax.x, b.extmax.y), decaisse=True))
            return None

        if pats:
            self._walk(self.msp, fd)

        # décaissés dessinés en traits séparés (sols cachés, en rose) : contours refermés avec les murs cachés
        DT = D.get("decaisses_traits")
        if DT:
            from shapely.ops import polygonize
            sols, ferm = [], []

            def ft(e):
                if e.dxftype() in ("LINE", "LWPOLYLINE", "POLYLINE", "ARC"):
                    lay = e.dxf.get("layer", "0")
                    cible = sols if match(DT.get("calques", []), lay) else ferm if match(DT.get("calques_fermeture", []), lay) else None
                    if cible is not None:
                        try:
                            pts = [(v.x, v.y) for v in ezpath.make_path(e).flattening(self.k)]
                        except Exception:
                            return None
                        if len(pts) >= 2:
                            cible.append(LineString(pts))
                return None
            self._walk(self.msp, ft)
            if sols:
                su = unary_union(sols).buffer(self.k)
                mini = self.R["seuil_renfort_m"] / self.u
                for f in polygonize(unary_union(sols + ferm)):
                    x0, y0, x1, y1 = f.bounds
                    if not (max(x1 - x0, y1 - y0) >= mini and min(x1 - x0, y1 - y0) >= 0.05 / self.u
                            and max(x1 - x0, y1 - y0) <= dmax):
                        continue
                    if f.exterior.intersection(su).length < DT.get("part_min", 0.5) * f.exterior.length:
                        continue
                    cle = (round(x0 / 5), round(y0 / 5), round(x1 / 5), round(y1 / 5))
                    if cle in vus:
                        continue
                    vus.append(cle)
                    out.append(Resa(BoundingBox([(x0, y0), (x1, y1)]), f, decaisse=True))
        return out

    def poutres(self):
        """Traits des poutres (orange) : une barre qui y arrive est ancrée dedans avec une crosse."""
        pats = self.R.get("poutres", {}).get("calques", [])
        traits = []

        def fn(e):
            if e.dxftype() in ("LINE", "LWPOLYLINE", "POLYLINE") and match(pats, e.dxf.get("layer", "0")):
                try:
                    pts = [(v.x, v.y) for v in ezpath.make_path(e).flattening(1.0)]
                    if len(pts) >= 2:
                        traits.append(LineString(pts))
                except Exception:
                    pass
            return None

        if pats:
            self._walk(self.msp, fn)
        return unary_union(traits) if traits else None

    def voiles(self):
        pats = self.R.get("voiles", {}).get("calques", [])
        polys = []

        def fn(e):
            if e.dxftype() == "HATCH" and match(pats, e.dxf.get("layer", "0")):
                for p in ezpath.from_hatch(e):
                    pts = [(v.x, v.y) for v in p.flattening(1.0)]
                    if len(pts) >= 3:
                        pg = Polygon(pts)
                        if not pg.is_valid:
                            pg = pg.buffer(0)
                        if pg.area > 0:
                            polys.append(pg)
            return None

        self._walk(self.msp, fn)
        return unary_union(polys) if polys else None

    def _voiles_local(self, ang):
        if self.voiles_geom is None:
            return None
        cle = round(ang, 6)
        if cle not in self._voiles_loc:
            self._voiles_loc[cle] = (self.voiles_geom if cle == 0 else
                                     affinity.rotate(self.voiles_geom, -ang, origin=(0, 0), use_radians=True))
        return self._voiles_loc[cle]

    def _poutres_local(self, ang):
        if self.poutres_geom is None:
            return None
        cle = ("p", round(ang, 6))
        if cle not in self._voiles_loc:
            self._voiles_loc[cle] = (self.poutres_geom if not ang else
                                     affinity.rotate(self.poutres_geom, -ang, origin=(0, 0), use_radians=True))
        return self._voiles_loc[cle]

    def titres(self):
        """Titres des nappes, quelle que soit l'écriture : « ARMATURES INFERIEURES », « - Armatures inférieure - »…"""
        import unicodedata

        def norm(x):
            x = unicodedata.normalize("NFKD", x).encode("ascii", "ignore").decode().upper()
            return re.sub(r"[^A-Z0-9]+", " ", x).strip()
        motifs = {}
        for nappe, titres in self.R["titres_nappes"].items():
            for titre in ([titres] if isinstance(titres, str) else titres):
                mots = [re.escape(m.rstrip("S")) + "S?" for m in norm(titre).split()]
                motifs.setdefault(nappe, []).append(re.compile(r"\b" + r"\s+".join(mots) + r"\b"))
        T = []
        for e in self.msp.query("TEXT MTEXT"):
            t = norm(e.dxf.text if e.dxftype() == "TEXT" else e.plain_text())
            if "LEGENDE" in t:
                continue
            for nappe, rs in motifs.items():
                if any(r_.search(t) for r_ in rs):
                    try:
                        T.append((nappe, extents([e]).center))
                    except Exception:
                        pass
        return T

    def zones_ts(self):
        B = self.R["blocs_treillis"]
        Z = []
        for e in self.msp.query("INSERT"):
            if not match([B["calque"]], e.dxf.layer):
                continue
            att = {a.dxf.tag: a.dxf.text for a in e.attribs}
            if B["attribut_type"] not in att:
                continue
            rot_ = e.dxf.rotation % 180
            Z.append(dict(type=att[B["attribut_type"]].replace(" ", "").upper(),
                          num=att.get(B["attribut_numero"], "?").strip("()"),
                          bb=extents([e]),
                          porteur="X" if min(rot_, 180 - rot_) < 45 else "Y"))
        return Z

    # ------------------------------------------------------------ outils de calcul
    def _grouper(self, boites, forcer_un=False):
        """boites : [(idx, (x0, y0, x1, y1))] en repère local.
        Regroupe les réservations entre lesquelles on ne peut pas passer de barre."""
        if forcer_un:
            xs0, ys0, xs1, ys1 = zip(*[b for _, b in boites])
            return [[[min(xs0), min(ys0), max(xs1), max(ys1)], [i for i, _ in boites]]]
        g = self.R["espace_mini_barre_m"] / self.u / 2
        groupes = [[list(b), [i]] for i, b in boites]
        fusion = True
        while fusion:
            fusion = False
            for i in range(len(groupes)):
                for j in range(i + 1, len(groupes)):
                    a, b = groupes[i][0], groupes[j][0]
                    if a[0] - g < b[2] + g and b[0] - g < a[2] + g and a[1] - g < b[3] + g and b[1] - g < a[3] + g:
                        groupes[i][0] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                        groupes[i][1] += groupes[j][1]
                        groupes.pop(j)
                        fusion = True
                        break
                if fusion:
                    break
        return groupes

    def _choix(self, besoin):
        dmin = self.R.get("diametre_min_mm", 0)
        for n in range(1, self.R["barres_max_par_cote"] + 1):
            for d in self.R["diametres_ha_mm"]:
                if d >= dmin and n * sect(d) >= besoin - 1e-9:
                    return n, d
        return None

    def _crosse(self, d):  # longueur de crosse (m)
        return self.R["crosse_en_diametres"] * d / 1000

    def _arrondi(self, x):
        a = self.R["arrondi_longueur_m"]
        return math.ceil(round(x / a, 6)) * a

    def _voile_sur_axe(self, ang, orient, coord, centre, sens_axe, portee):
        """Premier voile rencontré sur l'axe de la barre, en partant du centre de la réservation.
        Renvoie (debut, fin) en distance depuis le centre (unités dessin) ou None."""
        if orient == "V":
            ligne = LineString([(coord, centre), (coord, centre + sens_axe * portee)])
        else:
            ligne = LineString([(centre, coord), (centre + sens_axe * portee, coord)])

        def dist(p):
            return abs((p[1] if orient == "V" else p[0]) - centre)

        cands = []
        V = self._voiles_local(ang)
        if V is not None:
            inter = ligne.intersection(V)
            for m in getattr(inter, "geoms", [inter]):
                if not m.is_empty and m.length > 0:
                    ds = [dist(p) for p in m.coords]
                    cands.append((min(ds), max(ds), "voile"))
        P = self._poutres_local(ang)
        if P is not None:   # poutre = entre deux traits orange consécutifs (10 cm à 1 m d'écart)
            inter = ligne.intersection(P)
            pts = sorted(dist(p) for m in getattr(inter, "geoms", [inter]) if not m.is_empty for p in m.coords)
            lmin, lmax = 0.10 / self.u, self.R.get("poutres", {}).get("largeur_max_m", 1.0) / self.u
            pts = [d for d in pts if d > 0.5 * self.k]
            if pts:
                d0 = pts[0]
                d1 = next((d for d in pts[1:] if d - d0 >= lmin), None)
                if d1 is not None and d1 - d0 <= lmax:
                    cands.append((d0, d1, "poutre"))  # poutre : la barre s'arrête dedans
                else:
                    # trait orange seul = bord de dalle : la barre s'arrête avant le bord (enrobage) avec une crosse
                    V_ = self.R["voiles"]
                    x = (V_.get("penetration_max_m", 0.22) + V_.get("enrobage_m", 0.03)) / self.u
                    cands.append((d0 - x, d0, "bord"))
        face = lambda c: c[1] if c[2] == "bord" else c[0]
        return min(cands, key=face) if cands else None

    def _dans_voile(self, ang, orient, coord, a0, a1):
        """La barre (sur la largeur de la réservation) est-elle dans un voile ?"""
        V = self._voiles_local(ang)
        if V is None:
            return False
        w = 2 * self.k
        r = box(coord - w, a0, coord + w, a1) if orient == "V" else box(a0, coord - w, a1, coord + w)
        return r.area > 0 and r.intersection(V).area / r.area > 0.5

    def _placer(self, ang, orient, coord, centre, demi_resa, total, d):
        a0, a1, c0, c1 = self._placer_brut(ang, orient, coord, centre, demi_resa, total, d)
        if c0 or c1:   # longueur droite arrondie (comme « 2 HA8 x 112 » = 100 + crosse 12)
            S = (a1 - a0) * self.u
            delta = (self._arrondi(S) - S) / self.u
            if c0 and c1:
                a0, a1 = a0 - delta / 2, a1 + delta / 2
            elif c1:
                a0 -= delta
            else:
                a1 += delta
        return a0, a1, c0, c1

    def _placer_brut(self, ang, orient, coord, centre, demi_resa, total, d):
        """Place la barre le long de son axe, avec crosse(s) si elle arrive dans un voile."""
        u = self.u
        T = total / u
        c = self._crosse(d) / u
        portee = T + 3 / u
        vp = self._voile_sur_axe(ang, orient, coord, centre, +1, portee)
        vm = self._voile_sur_axe(ang, orient, coord, centre, -1, portee)
        # un voile qui commence avant le bord de la réservation ne compte pas (barre longeant un voile)
        face = lambda v: v[1] if v[2] == "bord" else v[0]
        # un voile qui commence dès le centre (barre posée dans le voile) ne compte pas ;
        # sinon la barre s'arrête dans le premier voile rencontré, même au droit de la réservation
        vp = vp if vp and face(vp) > 2 * self.k else None
        vm = vm if vm and face(vm) > 2 * self.k else None
        # fin de barre dans le voile / la poutre : enrobage de 3 cm côté opposé, 22 cm de pénétration au plus
        enr, pmax = self.R["voiles"].get("enrobage_m", 0.03) / u, self.R["voiles"].get("penetration_max_m", 0.22) / u

        def prof(v):
            e = v[1] - v[0]
            return min(pmax, max(e - enr, e / 2))

        ancre_p = centre + vp[0] + prof(vp) if vp else None
        ancre_m = centre - vm[0] - prof(vm) if vm else None
        # la barre rencontre un voile / une poutre avant sa fin -> elle s'y arrête avec une crosse
        atteint_p = vp is not None and face(vp) < T / 2
        atteint_m = vm is not None and face(vm) < T / 2
        if atteint_p and atteint_m:
            return ancre_m, ancre_p, True, True
        if atteint_p:
            a1 = ancre_p
            a0 = a1 - (T - c)
            if ancre_m is not None and a0 <= ancre_m:
                return ancre_m, a1, True, True
            return a0, a1, False, True
        if atteint_m:
            a0 = ancre_m
            a1 = a0 + (T - c)
            if ancre_p is not None and a1 >= ancre_p:
                return a0, ancre_p, True, True
            return a0, a1, True, False
        return centre - T / 2, centre + T / 2, False, False

    # ------------------------------------------------------------ calcul
    def calculer(self):
        R = self.R
        self.resas = self.reservations()
        self.titres_ = self.titres()
        self.zones = self.zones_ts()
        self.voiles_geom = self.voiles()
        self.poutres_geom = self.poutres()
        # décaissés : seulement en nappe supérieure
        T = self.titres_
        if T:
            def nappe_de(r):
                c = r.bb.center
                return min(T, key=lambda t: (t[1].x - c.x) ** 2 + (t[1].y - c.y) ** 2)[0]
            self.resas = [r for r in self.resas if not r.decaisse or nappe_de(r) == "SUP"]
        self._arbre_resas = STRtree([r.geom.buffer(-0.5 * self.k) for r in self.resas]) if self.resas else None

        self._construire(list(range(len(self.resas))), 0.0)

        # une barre ne doit pas traverser une réservation
        for essai in range(2):
            amas = self._amas_en_conflit()
            if not amas:
                break
            for membres in amas:
                ang = None if any(self.resas[i].decaisse for i in membres) else self._angle_amas(membres)
                forcer = essai == 1 or ang is None
                self._retirer(membres)
                avant = {id(b) for b in self.barres}
                self._construire(membres, ang or 0.0, forcer_un=forcer)
                if ang and not forcer and any(self._traverse_voile(b) for b in self.barres if id(b) not in avant):
                    # des barres tournées traverseraient un voile : on garde des barres droites, résas regroupées
                    self._retirer(membres)
                    self._construire(membres, 0.0, forcer_un=True)
        for b, touchees in self._conflits():
            for g in self.groupes:
                if g.ref in b.groupes:
                    g.alertes.append("une barre traverse une réservation voisine → à vérifier")

        self._renumeroter()
        self._appliquer_modifs()
        self.stats = dict(reservations=len(self.resas), groupes=len(self.groupes), zones_ts=len(self.zones),
                          nappes=sorted({t[0] for t in self.titres_}), voiles=self.voiles_geom is not None)
        self._marquer()
        self._harmoniser()
        self._numeroter()
        return self

    def _construire(self, membres, ang, forcer_un=False):
        """Crée groupes et barres (dimensionnées) pour ces réservations, dans le repère tourné de ang."""
        R, u = self.R, self.u
        e0 = R["distance_barre_bord_m"] / u
        boites = []
        for i in membres:
            gm = self.resas[i].geom
            if ang:
                gm = affinity.rotate(gm, -ang, origin=(0, 0), use_radians=True)
            boites.append((i, gm.bounds))
        nouvelles = []
        for bl, idx in self._grouper(boites, forcer_un):
            gb = BoundingBox([(bl[0], bl[1]), (bl[2], bl[3])])
            bbw = BoundingBox()
            for i in idx:
                bbw.extend([self.resas[i].bb.extmin, self.resas[i].bb.extmax])
            L, l = gb.size.x * u, gb.size.y * u
            if max(L, l) <= R["seuil_renfort_m"] + 1e-6:
                continue
            cw = rot((gb.center.x, gb.center.y), ang)
            T = self.titres_
            nappe = min(T, key=lambda t: (t[1].x - cw[0]) ** 2 + (t[1].y - cw[1]) ** 2)[0] if T else "?"
            self._num += 1
            G = Groupe(ref=f"G{self._num}", nappe=nappe, bb=gb, bbw=bbw, ang=ang, L=L, l=l, membres=list(idx))
            self.groupes.append(G)
            if ang:
                G.infos.append(f"réservations en biais : barres tournées à {math.degrees(ang):.0f}°")
            cand = [z for z in self.zones if z["bb"].inside(cw)]
            if not cand:
                # centre entre deux panneaux : on prend le panneau qui recouvre le plus la réservation
                emp = box(bbw.extmin.x, bbw.extmin.y, bbw.extmax.x, bbw.extmax.y)
                rec = [(box(z["bb"].extmin.x, z["bb"].extmin.y, z["bb"].extmax.x, z["bb"].extmax.y).intersection(emp).area, z)
                       for z in self.zones]
                rec = [x for x in rec if x[0] > 0]
                if rec:
                    z_ = max(rec, key=lambda x: x[0])[1]
                    cand = [z_]
                    G.infos.append(f"centre hors panneau : treillis {z_['type']} n°{z_['num']} (le plus proche) pris en compte")
            if not cand:
                G.alertes.append("aucun treillis trouvé sous la réservation (trémie ? hors dalle ?)")
                continue
            z = min(cand, key=lambda z: z["bb"].size.x * z["bb"].size.y)
            G.ts = {k_: v for k_, v in z.items() if k_ != "bb"}
            cat = R["catalogue_treillis_cm2_par_m"].get(z["type"])
            if cat is None:
                G.alertes.append(f"treillis {z['type']} absent du catalogue")
                continue
            s_x = cat["porteur"] if z["porteur"] == "X" else cat["repartition"]
            s_y = cat["repartition"] if z["porteur"] == "X" else cat["porteur"]

            def s_dir(phi):  # section du treillis dans la direction phi
                return s_x * math.cos(phi) ** 2 + s_y * math.sin(phi) ** 2

            c = gb.center
            for sens, s_ts, dim in (("a", s_dir(ang + math.pi / 2), L), ("b", s_dir(ang), l)):
                besoin = s_ts * dim / 2
                G.calculs[sens] = dict(section_ts=s_ts, dim=dim, besoin=besoin)
                if sens == "a":   # barres // Y local, à gauche et à droite
                    orient, cotes, span = "V", ((gb.extmin.x - e0, -1), (gb.extmax.x + e0, +1)), (gb.extmin.y, gb.extmax.y)
                else:             # barres // X local, dessous et dessus
                    orient, cotes, span = "H", ((gb.extmin.y - e0, -1), (gb.extmax.y + e0, +1)), (gb.extmin.x, gb.extmax.x)
                for coord, dehors in cotes:
                    if self._dans_voile(ang, orient, coord, *span):
                        nom = {("V", -1): "gauche", ("V", 1): "droite", ("H", -1): "bas", ("H", 1): "haut"}[(orient, dehors)]
                        G.infos.append(f"{sens} : côté {nom} dans le voile → pas de barre")
                        continue
                    b = Barre(nappe, ang, orient, coord, 0, 0, False, False, 0, 0, besoin, dehors, [G.ref], sens)
                    self.barres.append(b)
                    nouvelles.append(b)
        nouvelles = self._fusionner(nouvelles)
        self._dimensionner(nouvelles)

    def _retirer(self, membres):
        s = set(membres)
        refs = {g.ref for g in self.groupes if set(g.membres) & s}
        self.groupes = [g for g in self.groupes if g.ref not in refs]
        self.barres = [b for b in self.barres if not set(b.groupes) & refs]

    def _conflits(self):
        """Barres qui traversent une réservation : [(barre, {indices})]."""
        out = []
        if self._arbre_resas is None:
            return out
        for b in self.barres:
            gs = [g for g in self.groupes if g.ref in b.groupes]
            propres = {i for g in gs for i in g.membres}
            idx = set(int(i) for i in self._arbre_resas.query(b.ligne(), predicate="intersects")) - propres
            if idx:
                out.append((b, idx))
        return out

    def _amas_en_conflit(self):
        """Ensembles de réservations à recalculer ensemble (union des réservations liées par un conflit)."""
        parent = {}

        def f(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def lier(a, b):
            parent[f(a)] = f(b)

        conflits = self._conflits()
        if not conflits:
            return []
        for b, idx in conflits:
            gs = [g for g in self.groupes if g.ref in b.groupes]
            tous = [i for g in gs for i in g.membres] + list(idx)
            for i in tous[1:]:
                lier(tous[0], i)
        # étendre aux réservations reliées par une barre commune
        change = True
        while change:
            change = False
            for b in self.barres:
                tous = [i for g in self.groupes if g.ref in b.groupes for i in g.membres]
                if len(tous) > 1 and any(i in parent for i in tous):
                    for i in tous[1:]:
                        if f(i) != f(tous[0]):
                            lier(tous[0], i)
                            change = True
            for g in self.groupes:
                if len(g.membres) > 1 and any(i in parent for i in g.membres):
                    for i in g.membres[1:]:
                        if f(i) != f(g.membres[0]):
                            lier(g.membres[0], i)
                            change = True
        amas = {}
        for x in parent:
            amas.setdefault(f(x), []).append(x)
        return [sorted(v) for v in amas.values()]

    def _angle_amas(self, membres):
        """Axe principal des réservations de l'amas (radians, dans [0, pi/2[) ; None si proche de X/Y."""
        pts = [self.resas[i].bb.center for i in membres]
        if len(pts) < 2:
            return None
        mx = sum(p.x for p in pts) / len(pts)
        my = sum(p.y for p in pts) / len(pts)
        sxx = sum((p.x - mx) ** 2 for p in pts)
        syy = sum((p.y - my) ** 2 for p in pts)
        sxy = sum((p.x - mx) * (p.y - my) for p in pts)
        a = 0.5 * math.atan2(2 * sxy, sxx - syy) % (math.pi / 2)
        lim = math.radians(self.R.get("angle_mini_rotation_deg", 15))
        if a < lim or a > math.pi / 2 - lim:
            return None
        return a

    def _renumeroter(self):
        """Références R1, R2... dans l'ordre du plan (gauche à droite, haut en bas)."""
        ordre = sorted(self.groupes, key=lambda g: (round(g.bbw.center.x), -round(g.bbw.center.y)))
        nouveau = {g.ref: f"R{i + 1}" for i, g in enumerate(ordre)}
        for g in self.groupes:
            g.ref = nouveau[g.ref]
        for b in self.barres:
            b.groupes = [nouveau[r] for r in b.groupes]
        self.groupes = ordre

    def _fusionner(self, barres):
        """Barres parallèles très proches de deux réservations voisines -> une seule barre.
        De part et d'autre d'un espace : sections additionnées ; bout à bout : la plus forte."""
        tol = self.R["fusion_barres_m"] / self.u
        barres = list(barres)
        fusion = True
        while fusion:
            fusion = False
            for i, a in enumerate(barres):
                for j in range(i + 1, len(barres)):
                    b = barres[j]
                    if (a.nappe != b.nappe or a.orient != b.orient or abs(a.ang - b.ang) > 1e-6
                            or abs(a.coord - b.coord) >= tol):
                        continue
                    if not set(a.groupes) & set(b.groupes) and self._recouvrent(a, b):
                        bout_a_bout = a.dehors and b.dehors and a.dehors == b.dehors and not (a.entre or b.entre)
                        if bout_a_bout:
                            ra, rb = self._etendue(a)[:2], self._etendue(b)[:2]
                            ecart = max(rb[0] - ra[1], ra[0] - rb[1]) * self.u
                            if ecart > self.R.get("fusion_bout_a_bout_max_m", 0.30):
                                # réservations éloignées : chacune garde sa barre (L + l + 2 recouvrements),
                                # décalée de 5 cm pour ne pas se superposer
                                if abs(a.coord - b.coord) < 0.04 / self.u:
                                    b.coord += b.dehors * 0.05 / self.u
                                continue
                            a.besoin = max(a.besoin, b.besoin)      # bout à bout, réservations proches
                        else:
                            a.besoin += b.besoin                    # entre deux réservations
                            a.entre = True
                            a.dehors = 0
                        a.coord = (a.coord + b.coord) / 2
                        a.groupes += b.groupes
                        barres.pop(j)
                        self.barres.remove(b)
                        fusion = True
                        break
                if fusion:
                    break
        return barres

    def _etendue(self, b):
        gs = [g for g in self.groupes if g.ref in b.groupes]
        if b.orient == "V":
            return min(g.bb.extmin.y for g in gs), max(g.bb.extmax.y for g in gs), gs
        return min(g.bb.extmin.x for g in gs), max(g.bb.extmax.x for g in gs), gs

    def _recouvrent(self, a, b):
        ra, rb = self._etendue(a)[:2], self._etendue(b)[:2]
        marge = self.R["recouvrement_en_diametres"] * 16 / 1000 / self.u
        return ra[0] - marge < rb[1] and rb[0] - marge < ra[1]

    def _dimensionner(self, barres):
        for b in list(barres):
            gs = self._etendue(b)[2]
            ch = self._choix(b.besoin)
            if ch is None:
                for g in gs:
                    g.alertes.append(f"{b.sens} : {b.besoin:.2f} cm² à reprendre, non couvrable → à traiter à la main")
                self.barres.remove(b)
                continue
            b.n, b.d = ch
            self._poser(b)
            for g in gs:
                if b.nb_crosses:
                    g.infos.append(f"{b.sens} : barre ancrée dans le voile avec {b.nb_crosses} crosse(s)")

    def _poser(self, b):
        """Longueur et position de la barre pour son diamètre (crosses dans les voiles / poutres)."""
        u = self.u
        rec = self.R["recouvrement_en_diametres"]
        lo, hi, gs = self._etendue(b)
        # longueur développée : L + l du (des) groupe(s) + 2 recouvrements ; barre commune -> étendue
        L_l = max(g.L + g.l for g in gs) + (hi - lo) * u - max((g.bb.size.y if b.orient == "V" else g.bb.size.x) for g in gs) * u
        total = self._arrondi(L_l + 2 * rec * b.d / 1000)
        b.a0, b.a1, b.crosse0, b.crosse1 = self._placer(b.ang, b.orient, b.coord, (lo + hi) / 2, (hi - lo) / 2, total, b.d)

    def _traverse_voile(self, b):
        """La barre passe-t-elle à travers un voile (en dehors de ses bouts ancrés avec crosse) ?"""
        if self.voiles_geom is None:
            return False
        m = 30 * self.k
        a0 = b.a0 + (m if b.crosse0 else 0)
        a1 = b.a1 - (m if b.crosse1 else 0)
        if a1 <= a0:
            return False
        return LineString([b.P(a0), b.P(a1)]).intersection(self.voiles_geom).length > 2 * self.k

    # ------------------------------------------------------------ modifications demandées par l'utilisateur
    def id_barre(self, b):
        if len(b.groupes) > 1:
            cote = "entre" if b.entre else "commune"
        else:
            cote = {("V", -1): "gauche", ("V", 1): "droite", ("H", -1): "bas", ("H", 1): "haut"}.get((b.orient, b.dehors), "?")
        return f"{'+'.join(sorted(b.groupes, key=lambda r: int(r[1:])))}:{b.sens}:{cote}"

    def _appliquer_modifs(self):
        """modifs : [{"groupe": "R12", "sens": "a"|"b"|None} ou {"barres": [ids]},
                     "action": "supprimer" | "barres", "n": int|None, "d": int|None, "texte": str}]"""
        for M in self.modifs:
            if M.get("barres"):
                cibles = [b for b in self.barres if self.id_barre(b) in M["barres"]]
            else:
                cibles = [b for b in self.barres if M.get("groupe") in b.groupes
                          and (not M.get("sens") or b.sens == M["sens"])]
            if not cibles:
                self.messages_modifs.append(f"« {M.get('texte', '')} » : rien trouvé à modifier")
                continue
            for b in cibles:
                gs = [g for g in self.groupes if g.ref in b.groupes]
                if M["action"] == "supprimer":
                    if M.get("groupe") and len(b.groupes) > 1:
                        b.groupes = [r for r in b.groupes if r != M["groupe"]]
                    else:
                        self.barres.remove(b)
                    for g in gs:
                        g.infos.append(f"modification : « {M.get('texte', '')} »")
                    continue
                d = M.get("d") or b.d
                n = (M.get("n_par_barre") or {}).get(self.id_barre(b)) or M.get("n")
                if not n:
                    n = next((k_ for k_ in range(1, 11) if k_ * sect(d) >= b.besoin - 1e-9), 10)
                b.n, b.d = n, d
                self._poser(b)
                for g in gs:
                    g.infos.append(f"modification : « {M.get('texte', '')} » → {n} HA{d}")
                    if n * sect(d) < b.besoin - 1e-9:
                        g.alertes.append(f"{b.sens} : {n} HA{d} = {n * sect(d):.2f} cm² < {b.besoin:.2f} cm² demandés")

    def _spec(self, b):
        return (b.nappe, round(b.ang, 6), b.orient, b.n, b.d, cm(abs(b.a1 - b.a0) * self.u), b.nb_crosses)

    def _marquer(self):
        """Repères : barres identiques et parallèles de réservations liées -> un seul repère (« 2 HA12 »)."""
        mini = 30 * self.k
        # groupes reliés par une barre commune = même amas
        amas = {g.ref: g.ref for g in self.groupes}

        def f(x):
            while amas[x] != x:
                x = amas[x]
            return x
        for b in self.barres:
            for r_ in b.groupes[1:]:
                amas[f(r_)] = f(b.groupes[0])
        libres = list(self.barres)
        while libres:
            b0 = libres.pop(0)
            lot, lo, hi = [b0], b0.a0, b0.a1
            ajout = True
            while ajout:
                ajout = False
                for b in list(libres):
                    if self._spec(b) != self._spec(b0):
                        continue
                    if f(b.groupes[0]) != f(b0.groupes[0]):
                        continue
                    nlo, nhi = max(lo, b.a0), min(hi, b.a1)
                    if nhi - nlo >= mini:
                        lot.append(b)
                        libres.remove(b)
                        lo, hi = nlo, nhi
                        ajout = True
            self._ajouter_marque(lot)

    def _harmoniser(self):
        """Longueurs proches (écart <= 10 cm par défaut) : on garde la plus longue pour avoir moins de repères."""
        tol = self.R.get("harmoniser_longueurs_cm", 10)
        if tol <= 0:
            return
        lots = {}
        for m in self.marques:
            if m.nb_crosses < 2:
                lots.setdefault((m.nappe, m.k, m.d, m.nb_crosses), []).append(m)
        for ms in lots.values():
            ms.sort(key=lambda m: m.droit_cm)
            i = 0
            while i < len(ms):
                j = i
                while j + 1 < len(ms) and ms[j + 1].droit_cm - ms[i].droit_cm <= tol:
                    j += 1
                cible = ms[j].droit_cm
                for m in ms[i:j]:
                    if m.droit_cm < cible:
                        self._allonger(m, cible)
                i = j + 1

    def _allonger(self, m, cible):
        """Allonge les barres d'un repère jusqu'à la longueur droite voulue (côté sans crosse)."""
        for b in m.barres:
            manque = cible / 100 / self.u - abs(b.a1 - b.a0)
            if manque <= 0:
                continue
            if b.crosse0 and not b.crosse1:
                b.a1 += manque
            elif b.crosse1 and not b.crosse0:
                b.a0 -= manque
            else:
                b.a0 -= manque / 2
                b.a1 += manque / 2
        m.droit_cm = cible

    def _ajouter_marque(self, bs):
        b = bs[0]
        m = Marque(nappe=b.nappe, barres=bs, k=sum(x.n for x in bs), d=b.d,
                   droit_cm=cm(abs(b.a1 - b.a0) * self.u), crosse_cm=cm(self._crosse(b.d)), nb_crosses=b.nb_crosses)
        for x in bs:
            x.marque = m
        self.marques.append(m)

    def _numeroter(self):
        prem = self.R.get("premier_repere", {})
        self.legende = {}
        for nappe in sorted({m.nappe for m in self.marques}):
            types = {}
            for m in self.marques:
                if m.nappe == nappe:
                    types.setdefault(m.cle, []).append(m)
            num = prem.get(nappe, 1)
            lignes = []
            for cle in sorted(types, key=lambda c: (c[1], c[0], c[2] + c[3] * 1000)):
                ms = types[cle]
                for m in ms:
                    m.repere = num
                m0 = ms[0]
                lignes.append(dict(repere=num, nbre=len(ms), designation=m0.designation, d=m0.d,
                                   droit=m0.droit_cm, crosse=m0.crosse_cm, nb_crosses=m0.nb_crosses,
                                   poids=len(ms) * m0.k * m0.total_cm / 100 * kgm(m0.d)))
                num += 1
            self.legende[nappe] = lignes

    # ------------------------------------------------------------ résultats
    def resultat(self):
        rows = []
        for g in self.groupes:
            base = dict(ref=g.ref, nappe=g.nappe, dim=f"{g.L*100:.0f} x {g.l*100:.0f}", nb_resas=g.nb_resas,
                        ts=f"{g.ts['type']} n°{g.ts['num']} (porteur {g.ts['porteur']})" if g.ts else "—",
                        alertes=g.alertes, infos=sorted(set(g.infos)))
            bs = [b for b in self.barres if g.ref in b.groupes]
            if not bs:
                rows.append(dict(base, barre="—"))
            for sens in ("a", "b"):
                calc = g.calculs.get(sens)
                for b in [b for b in bs if b.sens == sens]:
                    m = b.marque
                    if len(b.groupes) > 1:
                        cote = ("entre " if b.entre else "commune à ") + " et ".join(b.groupes)
                    else:
                        cote = {("V", -1): "gauche", ("V", 1): "droite", ("H", -1): "bas", ("H", 1): "haut"}.get((b.orient, b.dehors), "")
                    txt = f"{b.sens} {cote} : {b.n} HA{b.d} x {m.total_cm}"
                    if b.nb_crosses:
                        txt += f" ({b.nb_crosses} crosse{'s' if b.nb_crosses > 1 else ''})"
                    if calc and len(b.groupes) == 1:
                        calcul = f"{calc['section_ts']:.2f} × {calc['dim']:.2f} / 2 = {calc['besoin']:.2f} cm²"
                    elif b.entre:
                        calcul = f"{b.besoin:.2f} cm² (somme des réservations de part et d'autre)"
                    else:
                        calcul = f"{b.besoin:.2f} cm² (la plus forte des réservations longées)"
                    rows.append(dict(base, barre=txt, repere=m.repere,
                                     calcul=f"{calcul} → {b.n} HA{b.d} = {b.n * sect(b.d):.2f} cm²"))
        reperes = {}
        for m in self.marques:
            reperes.setdefault(str(m.repere), []).append([self.id_barre(b) for b in m.barres])
        return dict(stats=self.stats, lignes=rows, legende=self.legende, reperes=reperes,
                    messages_modifs=self.messages_modifs,
                    poids_total=round(sum(l["poids"] for ls in self.legende.values() for l in ls), 1),
                    nb_alertes=sum(1 for g in self.groupes if g.alertes))

    # ------------------------------------------------------------ placement des repères
    def _obstacles(self):
        """Ce qu'il y a déjà sur le plan : traits, textes, murs (pour placer les repères sans chevauchement)."""
        etats = {}

        def visible(nom):
            if nom not in etats:
                lay = self.doc.layers.get(nom) if nom in self.doc.layers else None
                etats[nom] = lay is None or not (lay.is_off() or lay.is_frozen())
            return etats[nom]

        traits, textes = [], []
        murs_pats = self.R.get("voiles", {}).get("calques", []) + self.R.get("calques_murs_reperes", ["*MURS*"])

        def fn(e):
            t = e.dxftype()
            if not visible(e.dxf.get("layer", "0")):
                return False
            try:
                if t == "LINE":
                    s, f = e.dxf.start, e.dxf.end
                    if s.distance(f) > 0:
                        traits.append(LineString([(s.x, s.y), (f.x, f.y)]))
                elif t in ("LWPOLYLINE", "POLYLINE", "ARC", "CIRCLE", "ELLIPSE", "SPLINE"):
                    pts = [(v.x, v.y) for v in ezpath.make_path(e).flattening(2 * self.k)]
                    if len(pts) >= 2:
                        traits.append(LineString(pts))
                elif t in ("TEXT", "MTEXT", "ATTRIB"):
                    b = extents([e])
                    if b.has_data:
                        textes.append(box(b.extmin.x, b.extmin.y, b.extmax.x, b.extmax.y))
                elif t == "HATCH" and not match(murs_pats, e.dxf.get("layer", "0")):
                    for p in ezpath.from_hatch(e):
                        pts = [(v.x, v.y) for v in p.flattening(2 * self.k)]
                        if len(pts) >= 2:
                            traits.append(LineString(pts))
                elif t == "INSERT":
                    for a in e.attribs:
                        if not a.dxf.get("invisible", 0):
                            fn(a)
            except Exception:
                pass
            return None

        self._walk(self.msp, fn)
        murs = []

        def fm(e):
            if e.dxftype() == "HATCH" and match(murs_pats, e.dxf.get("layer", "0")) and visible(e.dxf.get("layer", "0")):
                for p in ezpath.from_hatch(e):
                    pts = [(v.x, v.y) for v in p.flattening(2 * self.k)]
                    if len(pts) >= 3:
                        pg = Polygon(pts)
                        if not pg.is_valid:
                            pg = pg.buffer(0)
                        if pg.area > 0:
                            murs.append(pg)
            return None

        self._walk(self.msp, fm)
        return traits, textes, murs

    def placer_reperes(self):
        """Choisit pour chaque repère la position qui gêne le moins : murs, traits, textes, réservations,
        autres repères et barres ; trait de rappel le plus court possible."""
        if self._reperes_places:
            return
        self._reperes_places = True
        k = self.k
        r, attache, esp = 16 * k, 15 * k, 0.05 / self.u
        traits, textes, murs = self._obstacles()
        A_traits = STRtree(traits) if traits else None
        A_textes = STRtree(textes) if textes else None
        A_murs = STRtree(murs) if murs else None
        lignes_barres = [b.ligne() for b in self.barres]
        A_barres = STRtree(lignes_barres) if lignes_barres else None
        resas = [x.geom for x in self.resas]
        A_resas = STRtree(resas) if resas else None
        cercles, rappels = [], []        # déjà placés : (x, y), LineString

        def touche(arbre, g, geoms=None):
            return [] if arbre is None else [int(i) for i in arbre.query(g, predicate="intersects")]

        def cout(centre, rappel, propres):
            C = Point(centre).buffer(r + 2 * k, 24)
            s = 0.0
            for (x, y) in cercles:
                if (x - centre[0]) ** 2 + (y - centre[1]) ** 2 < (2 * r + 4 * k) ** 2:
                    s += 2000
            for ln in rappels:
                if ln.intersects(C):
                    s += 300
                if ln.intersects(rappel):
                    s += 40
            s += 600 * len(touche(A_resas, C))
            for i in touche(A_murs, C):
                s += 80 + 400 * murs[i].intersection(C).area / C.area
            for i in touche(A_textes, C):
                s += 60 + 300 * textes[i].intersection(C).area / C.area
            s += 12 * len(touche(A_traits, C))
            s += 40 * len([i for i in touche(A_barres, C)])
            # trait de rappel
            s += 400 * len(touche(A_resas, rappel))
            s += 25 * len(touche(A_murs, rappel))
            s += 3 * len(touche(A_traits, rappel))
            s += 30 * len(set(touche(A_barres, rappel)) - propres)
            s += 0.15 * rappel.length / k
            return s

        idx_barre = {id(b): i for i, b in enumerate(self.barres)}
        places = []          # (repère, nappe, groupes, centre) des cercles déjà dessinés
        for m in sorted(self.marques, key=lambda m: -len(m.barres)):
            bs = m.barres
            b0 = bs[0]
            ang = b0.ang
            coords = []
            for b in bs:
                sg = b.dehors if b.dehors else -1
                coords += [b.coord + sg * i * esp for i in range(b.n)]
            bas, haut = min(coords), max(coords)
            lo, hi = max(x.a0 for x in bs), min(x.a1 for x in bs)
            lo += (25 if any(x.crosse0 for x in bs) else 10) * k
            hi -= (25 if any(x.crosse1 for x in bs) else 10) * k
            if hi < lo:
                lo = hi = (max(x.a0 for x in bs) + min(x.a1 for x in bs)) / 2
            nb = max(1, int((hi - lo) / (8 * k)))
            positions = [lo + (hi - lo) * i / nb for i in range(nb + 1)]
            propres = {idx_barre[id(b)] for b in bs}

            def W(c, a):  # (coordonnée perpendiculaire, abscisse) locales -> plan
                p = (a, c) if b0.orient == "H" else (c, a)
                return rot(p, ang)

            # même repère sur la même réservation (barres a et b identiques) : un seul cercle,
            # le trait de rappel de ces barres rejoint le cercle déjà placé
            grs = {g for b in bs for g in b.groupes}
            deja = next((c for (n_, na, gg, c) in places if n_ == m.repere and na == m.nappe and gg & grs), None)
            if deja is not None:
                inv = rot(deja, -ang)
                c_cercle, a_cercle = (inv[1], inv[0]) if b0.orient == "H" else (inv[0], inv[1])
                pa = min(max(a_cercle, lo), hi)
                debut = bas if c_cercle > (bas + haut) / 2 else haut
                p0 = W(debut, pa)
                dx, dy = deja[0] - p0[0], deja[1] - p0[1]
                dist = math.hypot(dx, dy)
                if dist > r * 1.2:
                    p1 = (deja[0] - dx / dist * r, deja[1] - dy / dist * r)
                    tick = rot((4 * k, 2.5 * k) if b0.orient == "H" else (2.5 * k, 4 * k), ang)
                    m.dessin = dict(rappel=(p0, p1), coches=[(W(c, pa), tick) for c in coords],
                                    centre=None, rayon=r, rot=0)
                    rappels.append(LineString([p0, p1]))
                    continue

            meilleur = None
            for pa in positions:
                for cote in (+1, -1):
                    for att in (attache, 30 * k, 50 * k, 75 * k, 100 * k):
                        cc = (haut + att + r) if cote > 0 else (bas - att - r)
                        debut, fin = (bas, cc - r) if cote > 0 else (haut, cc + r)
                        rap = LineString([W(debut, pa), W(fin, pa)])
                        s = cout(W(cc, pa), rap, propres)
                        if meilleur is None or s < meilleur[0]:
                            meilleur = (s, pa, cc, debut, fin)
            _, pa, cc, debut, fin = meilleur
            centre = W(cc, pa)
            cercles.append(centre)
            places.append((m.repere, m.nappe, grs, centre))
            rappels.append(LineString([W(debut, pa), W(fin, pa)]))
            tick = rot((4 * k, 2.5 * k) if b0.orient == "H" else (2.5 * k, 4 * k), ang)
            rot_txt = math.degrees(ang) % 180
            if rot_txt > 90:
                rot_txt -= 180
            m.dessin = dict(rappel=(W(debut, pa), W(fin, pa)),
                            coches=[(W(c, pa), tick) for c in coords],
                            centre=centre, rayon=r, rot=rot_txt)

    # ------------------------------------------------------------ dessin (format du bureau)
    def _preparer_doc(self, doc):
        S = self.R["sortie"]
        for nom in (S["calque_barres"], S["calque_reperes"]):
            if nom not in doc.layers:
                src = self.doc.layers.get(nom) if nom in self.doc.layers else None
                lay = doc.layers.add(nom, color=src.color if src else 7)
                lay.dxf.linetype = "Continuous"
        for nom, larg in (("REPERAGE", 0.8), ("ARMATURES", 0.7)):
            if nom not in doc.styles:
                doc.styles.add(nom, font="arial.ttf").dxf.width = larg

    def _texte(self, msp, txt, h, pos, style="REPERAGE", centre=False, rotation=0.0):
        S = self.R["sortie"]
        t = msp.add_text(txt, height=h, rotation=rotation,
                         dxfattribs={"layer": S["calque_reperes"], "style": style,
                                     "width": 0.8 if style == "REPERAGE" else 0.7})
        if centre:
            t.set_placement(pos, align=MC)
        else:
            t.set_placement(pos)
        return t

    def _dessiner(self, msp, doc):
        self.placer_reperes()
        S, k = self.R["sortie"], self.k
        cb, cr = S["calque_barres"], S["calque_reperes"]
        esp = 0.05 / self.u
        cro_axe, cro_perp = 8.7 * k, 12.2 * k          # crosse comme sur les plans (trait oblique)
        for b in self.barres:
            sgn = b.dehors if b.dehors else -1
            for i in range(b.n):
                o = sgn * i * esp
                msp.add_line(b.P(b.a0, o), b.P(b.a1, o), dxfattribs={"layer": cb, "color": 4})
                if b.crosse0:
                    msp.add_line(b.P(b.a0, o), b.P(b.a0 + cro_axe, o + sgn * cro_perp), dxfattribs={"layer": cb, "color": 4})
                if b.crosse1:
                    msp.add_line(b.P(b.a1, o), b.P(b.a1 - cro_axe, o + sgn * cro_perp), dxfattribs={"layer": cb, "color": 4})
        for m in self.marques:
            D = m.dessin
            msp.add_line(*D["rappel"], dxfattribs={"layer": cr, "color": 3})
            for (x, y), (tx, ty) in D["coches"]:
                msp.add_line((x - tx, y - ty), (x + tx, y + ty), dxfattribs={"layer": cr, "color": 3})
            if D["centre"] is None:
                continue
            msp.add_circle(D["centre"], D["rayon"], dxfattribs={"layer": cr, "color": 3})
            self._texte(msp, f"{m.repere:02d}", 15 * k, D["centre"], centre=True, rotation=D["rot"])

    def _legende(self, msp, origine):
        """Tableau identique à « LEGENDE RENFORTS HA INFERIEURS » des plans du bureau."""
        S, k = self.R["sortie"], self.k
        cr = S["calque_reperes"]
        x, y_top = origine
        W, H = 512.2 * k, 41.5 * k
        for nappe, lignes in self.legende.items():
            titre = {"INF": "INFERIEURS", "SUP": "SUPERIEURS"}.get(nappe, nappe)
            haut_tab = y_top
            self._texte(msp, f"LEGENDE RENFORTS HA {titre}", 15 * k, (x + 73.8 * k, y_top - 26.0 * k))
            self._texte(msp, "Nbre", 13 * k, (x + 59.2 * k, y_top - 55.5 * k))
            y = y_top - 61.3 * k
            msp.add_line((x, y), (x + W, y), dxfattribs={"layer": cr, "color": 6})
            for l in lignes:
                self._texte(msp, f"{l['repere']:02d}", 15 * k, (x + 21.9 * k, y - 19.9 * k), centre=True)
                msp.add_circle((x + 21.9 * k, y - 19.9 * k), 14.02 * k, dxfattribs={"layer": cr, "color": 3})
                self._texte(msp, str(l["nbre"]), 13 * k, (x + 77.0 * k, y - 21.3 * k), centre=True)
                self._texte(msp, l["designation"], 13 * k, (x + 115.9 * k, y - 27.8 * k))
                # croquis de la barre
                yb = y - 29.3 * k
                xa, xb = x + 406.4 * k, x + 497.3 * k
                msp.add_line((xa, yb), (xb, yb), dxfattribs={"layer": cr})
                self._texte(msp, str(l["droit"]), 10 * k, (x + 441.1 * k, y - 24.4 * k), style="ARMATURES")
                if l["nb_crosses"] >= 1:
                    msp.add_line((xa, yb), (xa + 16.3 * k, yb + 15.8 * k), dxfattribs={"layer": cr})
                    self._texte(msp, str(l["crosse"]), 10 * k, (x + 396.2 * k, y - 21.4 * k), style="ARMATURES")
                if l["nb_crosses"] >= 2:
                    msp.add_line((xb, yb), (xb - 16.4 * k, yb + 15.8 * k), dxfattribs={"layer": cr})
                    self._texte(msp, str(l["crosse"]), 10 * k, (x + 496.8 * k, y - 21.4 * k), style="ARMATURES")
                y -= H
                msp.add_line((x, y), (x + W, y), dxfattribs={"layer": cr, "color": 6})
            msp.add_lwpolyline([(x, haut_tab), (x + W, haut_tab), (x + W, y), (x, y)], close=True,
                               dxfattribs={"layer": cr, "color": 6})
            y_top = y - 86 * k

    def _origine_legende(self):
        """Légendes empilées à droite du plan des armatures inférieures (comme sur les plans du bureau)."""
        gs = [g for g in self.groupes if any(g.ref in b.groupes for b in self.barres)]
        if not gs:
            return (0, 0)
        ref = [g for g in gs if g.nappe == "INF"] or gs
        x = max(g.bbw.extmax.x for g in ref) + 4.4 / self.u
        T = [t[1] for t in self.titres_ if t[0] == ref[0].nappe]
        y = (T[0].y + 0.1 / self.u) if T else max(g.bbw.extmax.y for g in ref)
        return (x, y)

    def exporter(self, dossier: Path, base: str):
        dossier = Path(dossier)
        fichiers = {}
        self.placer_reperes()   # avant d'ajouter quoi que ce soit au plan
        # 1. DXF renforts seuls (à coller dans le plan avec COLLERORIG)
        d2 = ezdxf.new(self.doc.dxfversion if self.doc.dxfversion >= "AC1015" else "R2010")
        d2.header["$INSUNITS"] = self.doc.header.get("$INSUNITS", 0)
        self._preparer_doc(d2)
        self._dessiner(d2.modelspace(), d2)
        self._legende(d2.modelspace(), self._origine_legende())
        p = dossier / f"{base}_RENFORTS_SEULS.dxf"; d2.saveas(p); fichiers["dxf_renforts"] = p.name
        # 2. DXF complet (plan + renforts)
        self._preparer_doc(self.doc)
        self._dessiner(self.msp, self.doc)
        self._legende(self.msp, self._origine_legende())
        p = dossier / f"{base}_AVEC_RENFORTS.dxf"; self.doc.saveas(p); fichiers["dxf_complet"] = p.name
        # 3. tableau
        res = self.resultat()
        p = dossier / f"{base}_RENFORTS.csv"
        with open(p, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f, delimiter=";")
            for nappe, lignes in self.legende.items():
                w.writerow([f"LEGENDE RENFORTS HA {nappe}"])
                w.writerow(["Repère", "Nbre", "Désignation", "Longueur droite (cm)", "Crosses", "Poids (kg)"])
                for l in lignes:
                    w.writerow([f"{l['repere']:02d}", l["nbre"], l["designation"], l["droit"],
                                f"{l['nb_crosses']} x {l['crosse']}" if l["nb_crosses"] else "", f"{l['poids']:.1f}"])
                w.writerow([])
            w.writerow(["Réservation", "Nappe", "Dim (cm)", "Nb résas", "Treillis", "Barres", "Repère", "Calcul", "Alertes", "Infos"])
            for r in res["lignes"]:
                w.writerow([r["ref"], r["nappe"], r["dim"], r["nb_resas"], r["ts"], r["barre"], r.get("repere", ""),
                            r.get("calcul", ""), " ; ".join(r["alertes"]), " ; ".join(r["infos"])])
        fichiers["csv"] = p.name
        return fichiers

    def apercus(self, dossier, base):
        """Une image par nappe, cadrée sur les réservations renforcées."""
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from ezdxf.addons.drawing import Frontend, RenderContext
        from ezdxf.addons.drawing.config import BackgroundPolicy, Configuration, LineweightPolicy
        from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
        cfg = Configuration(background_policy=BackgroundPolicy.WHITE,
                            lineweight_policy=LineweightPolicy.RELATIVE, lineweight_scaling=0.3)
        out = {}
        nappes = sorted({m.nappe for m in self.marques})
        if not nappes:
            return out
        fig = plt.figure(figsize=(16, 10))
        ax = fig.add_axes([0, 0, 1, 1])
        Frontend(RenderContext(self.doc), MatplotlibBackend(ax), config=cfg).draw_layout(self.msp)
        ax.set_aspect("equal", adjustable="box")
        for nappe in nappes:
            gs = [g for g in self.groupes if g.nappe == nappe and any(g.ref in b.groupes for b in self.barres)]
            m = 2 / self.u
            x0 = min(g.bbw.extmin.x for g in gs) - m; x1 = max(g.bbw.extmax.x for g in gs) + m
            y0 = min(g.bbw.extmin.y for g in gs) - m; y1 = max(g.bbw.extmax.y for g in gs) + m
            fig.set_size_inches(16, max(4, min(24, 16 * (y1 - y0) / (x1 - x0))))
            ax.set_xlim(x0, x1); ax.set_ylim(y0, y1)
            nom = f"{base}_apercu_{nappe if nappe in ('INF', 'SUP') else 'nappe_inconnue'}.png"
            fig.savefig(Path(dossier) / nom, dpi=200)
            out[nappe] = nom
        plt.close(fig)
        return out


# --------------------------------------------------------------------------- texte des modifications
def _sans_accents(t):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")


def lire_modifs(texte: str, reperes: dict):
    """Lit des consignes simples, une par ligne :
        R12 : supprimer        R12 a : HA16        R12 b : 2 HA12
        23 : supprimer         23 : HA16           rep 23 : 3 HA10
    reperes : {"23": [ids de barres]} (résultat du calcul précédent).
    Renvoie (modifs, messages)."""
    import re
    modifs, messages = [], []
    for ligne in texte.splitlines():
        brut = ligne.strip()
        if not brut:
            continue
        t = _sans_accents(brut).lower()
        cible = None
        m = re.match(r"\s*r\s*(\d+)\s*([ab])?\b", t)
        if m:
            cible = {"groupe": f"R{int(m.group(1))}", "sens": m.group(2)}
            reste = t[m.end():]
        else:
            m = re.match(r"\s*(?:rep(?:ere)?\.?\s*)?(\d{1,3})\b(?!\s*ha)", t)
            if m:
                num = str(int(m.group(1)))
                if num not in reperes:
                    messages.append(f"« {brut} » : le repère {num} n'existe pas")
                    continue
                occ = reperes[num]
                cible = {"barres": [i for o in occ for i in o], "_occ": occ}
                reste = t[m.end():]
        if cible is None:
            messages.append(f"« {brut} » : je ne sais pas à quoi ça s'applique (commencez par R12 ou par un n° de repère)")
            continue
        M = dict(cible, texte=brut)
        if re.search(r"supprim|enlev|retir|pas de (renfort|barre)|aucun", reste):
            M["action"] = "supprimer"
        else:
            m2 = re.search(r"(\d+)\s*x?\s*ha\s*(\d+)", reste) or re.search(r"()ha\s*(\d+)", reste)
            if not m2:
                messages.append(f"« {brut} » : je n'ai pas compris la modification (ex. : supprimer, HA16, 2 HA12)")
                continue
            d = int(m2.group(2))
            if d not in (6, 8, 10, 12, 14, 16, 20, 25, 32):
                messages.append(f"« {brut} » : HA{d} n'existe pas")
                continue
            n = int(m2.group(1)) if m2.group(1) else None
            M.update(action="barres", d=d, n=n)
            if n and "_occ" in M:   # « 23 : 2 HA12 » = 2 barres pour le repère (souvent 1 de chaque côté)
                M["n_par_barre"] = {i: max(1, round(n / len(o))) for o in M["_occ"] for i in o}
        M.pop("_occ", None)
        modifs.append(M)
        messages.append(f"« {brut} » : pris en compte")
    return modifs, messages
