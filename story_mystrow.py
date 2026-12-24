"""« Votre MyStrow en 2026 » : la story de fin d'année du compte (23/12/2026).

Une fenêtre verticale façon téléphone, montrée UNE fois à l'ouverture de
MyStrow à un compte connecté, puis rouvrable depuis le menu À propos.

  - Tout est lu dans les fichiers de CE PC, sauf MyStrow Light : le nombre de
    téléphones n'existe que sur son serveur, qui rend au compte ses chiffres à lui.
  - On ne montre que ce que le client a fait : les 64 mémoires d'usine, les
    effets d'usine et le patch par défaut sont écartés. Un écran sans matière
    n'existe pas (jamais de « 0 effet »).
  - La fenêtre ne prend pas le clavier et n'est pas modale : elle s'ouvre
    peut-être avant une soirée. Elle se ferme seule si un média ou le Live part.
  - Chaque dessin vient des données : grille DMX réellement occupée, couleurs
    des vraies mémoires, blocs du plus gros REC Lumière.
"""

import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QLocale, QDate, QPointF, QRectF, QStandardPaths, Qt, QTimer, QUrl
from PySide6.QtGui import (QColor, QDesktopServices, QFont, QFontMetricsF, QGuiApplication, QImage,
                           QLinearGradient, QPainter, QPainterPath, QPen, QPixmap,
                           QPolygonF, QRadialGradient)
from PySide6.QtWidgets import QFileDialog, QWidget

from annee_stats import nom_couleur
from i18n import get_language, tr, tr_name

DOSSIER = Path.home()
ANNEE = 2026
DEBUT, FIN = date(2026, 12, 23), date(2027, 1, 31)
L, H = 1080, 1920            # repère de dessin, et taille de l'image partagée
DUREE_S = 6.0
ATTENTE_LIGHT_S = 5.0         # au-delà, la story part sans MyStrow Light
JAUNE = "#ffd600"
VIDEO_L, VIDEO_H, VIDEO_IPS = 720, 1280, 30
VIDEO_S = {"intro": 2.6, "final": 4.5}     # secondes par écran dans la vidéo
VIDEO_S_DEFAUT = 3.2
_MEDIAS = (".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".aif", ".aiff",
           ".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".wmv")

_COULEURS_USINE = ("#ffffff", "#ff0000", "#ff8800", "#ffdd00",
                   "#00ff00", "#00dddd", "#0000ff", "#ff00ff")


# ── Données ──────────────────────────────────────────────────────────────────

def _json(p):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def memoire_usine(col: int, row: int, mem: dict) -> bool:
    """Mémoire posée par MyStrow au premier lancement, jamais modifiée.

    Même signature que `_build_default_akai_presets` quel que soit le patch :
    couleur de la ligne à 100 ou noir à 0, et aucun autre réglage. Une mémoire
    enregistrée par l'utilisateur porte toujours d'autres clés (pan, gobo…).
    """
    cues = mem.get("cues") or [mem]
    if col > 7 or len(cues) != 1 or mem.get("effect") or cues[0].get("effect"):
        return False
    projos = cues[0].get("projectors") or []
    for p in projos:
        if set(p) - {"group", "base_color", "level"}:
            return False
        if (p.get("level"), str(p.get("base_color")).lower()) not in (
                (100, _COULEURS_USINE[row % 8]), (0, "#000000")):
            return False
    return bool(projos)


def _couleur_memoire(mem, perso):
    if perso:
        return perso
    for cue in mem.get("cues") or [mem]:
        eclaires = [p for p in cue.get("projectors") or [] if (p.get("level") or 0) > 0]
        if eclaires:
            return Counter(str(p.get("base_color") or "#ffffff")
                           for p in eclaires).most_common(1)[0][0]
    return "#666666"


def _deux_couleurs(compte) -> list:
    """La couleur la plus utilisée et, parmi les autres, la plus différente."""
    if not compte:
        return []
    une = compte.most_common(1)[0][0]
    rvb = lambda c: QColor(c).getRgb()[:3]
    ecart = lambda c: sum(abs(a - b) for a, b in zip(rvb(c), rvb(une)))
    autre = max(compte, key=ecart)
    return [une, autre] if autre != une else [une]


def couleur_annee(sources) -> dict:
    """Couleur dominante. `sources` : un Counter {couleur: poids} par origine
    (mémoires, effets, REC) ; chacune pèse autant, sinon un REC de 400 blocs
    écraserait tout. Le blanc et le noir ne sont pas des couleurs de l'année."""
    parts, teintes, vues = Counter(), {}, 0
    for source in sources:
        utiles = {}
        for c, n in source.items():
            q = QColor(c)
            if q.isValid() and q.value() >= PLUS_VIF and n > 0:
                nom = nom_couleur(q.hue(), q.saturation())
                if nom != "blanc":
                    utiles[q.name()] = (nom, n)
        total = sum(n for _, n in utiles.values())
        vues += len(utiles)
        for c, (nom, n) in utiles.items():
            parts[nom] += n / total
            teintes.setdefault(nom, Counter())[c] += n / total
    if vues < 3:
        return {}
    somme = sum(parts.values())
    return {"nom": parts.most_common(1)[0][0], "parts": [
        [nom, teintes[nom].most_common(1)[0][0], round(100 * v / somme)]
        for nom, v in parts.most_common(4)]}


def donnees(compte: dict, effets_usine=()) -> dict:
    """Tous les chiffres de la story. Clé absente = écran absent."""
    d = {}
    try:
        cree = float(compte.get("cached_created_utc") or 0)
        if cree > 1.6e9:
            d["depuis"] = datetime.fromtimestamp(cree).date()
    except (TypeError, ValueError, OSError):
        pass

    patch = _json(DOSSIER / ".maestro_dmx_patch.json")
    fx = [f for f in (patch or {}).get("fixtures") or [] if isinstance(f, dict)] \
        if isinstance(patch, dict) else []
    if fx:
        canaux = {}
        for f in fx:
            debut, n = int(f.get("start_address") or 1), len(f.get("profile") or [])
            canaux.setdefault(int(f.get("universe") or 0), set()).update(
                range(debut, min(513, debut + n)))
        types = Counter(str(f.get("fixture_type")) for f in fx if f.get("fixture_type"))
        marques = Counter(str(f.get("manufacturer")).strip() for f in fx
                          if str(f.get("manufacturer") or "").strip().lower()
                          not in ("", "générique", "generique", "generic"))
        d["projecteurs"] = {
            "n": len(fx),
            "type": types.most_common(1)[0][0] if types else "",
            "types": dict(types),
            "marque": marques.most_common(1)[0][0] if marques else "",
        }
        d["univers"] = {"n": len(canaux), "canaux": sum(map(len, canaux.values())),
                        "grilles": [sorted(canaux[u]) for u in sorted(canaux)][:4]}

    effets = _json(DOSSIER / ".mystrow_custom_effects.json")
    effets = [e for e in effets if isinstance(e, dict)
              and e.get("name") not in effets_usine] if isinstance(effets, list) else []
    couls = {}
    if len(effets) >= 2:
        # « Custom » ne dit rien au client : montré seulement s'il n'y a que ça.
        genre = lambda e: {"": "Custom", "Strobe Rapide": "Strobe"}.get(
            str(e.get("type") or ""), str(e.get("type") or ""))
        types = Counter(genre(e) for e in effets)
        tops = [x for x in types.most_common() if x[0] != "Custom"] or types.most_common()
        for e in effets:
            for x in e.get("layers") or []:
                # `color1` vaut rouge par défaut, même sur un strobe ou un pan :
                # elle ne dit quelque chose que sur une couche de couleur.
                if isinstance(x, dict) and x.get("attribute") in (
                        "Dégradé", "Permut", "RGB", "Couleur"):
                    for k in ("color1", "color2"):
                        c = QColor(str(x.get(k) or ""))
                        if c.isValid() and c.value() >= PLUS_VIF:
                            couls.setdefault(genre(e), Counter())[c.name()] += 1
        d["effets"] = {"n": len(effets), "type": tops[0][0], "tops": [
            {"type": g, "n": n, "couls": _deux_couleurs(couls.get(g))}
            for g, n in tops[:4]]}

    akai = _json(DOSSIER / ".maestro_akai_config.json")
    akai = akai if isinstance(akai, dict) else {}
    perso = akai.get("memory_custom_colors") or []
    pads = []
    for c, col in enumerate(akai.get("memories") or []):
        for r, mem in enumerate(col or []):
            if isinstance(mem, dict) and not memoire_usine(c, r, mem):
                try:
                    choisie = perso[c][r]
                except (IndexError, TypeError):
                    choisie = None
                pads.append(_couleur_memoire(mem, choisie))
    if len(pads) >= 2:
        d["memoires"] = {"n": len(pads), "pads": pads,
                         "positions": len(akai.get("position_presets") or [])}

    recs, blocs, duree, meilleur, long, medias, teintes = 0, 0, 0, [], 0, set(), Counter()
    for f in (_json(DOSSIER / ".maestro_recent.json") or [])[:10]:
        show = _json(f)
        lignes = show.get("sequence") if isinstance(show, dict) else show
        for ligne in lignes if isinstance(lignes, list) else []:
            media = str(ligne.get("p") or "").lower() if isinstance(ligne, dict) else ""
            if media.endswith(_MEDIAS):
                medias.add(media)
            seq = ligne.get("sequence") if isinstance(ligne, dict) else None
            clips = [c for c in (seq.get("clips") or []) if isinstance(c, dict)] \
                if isinstance(seq, dict) else []
            if clips:
                recs += 1
                blocs += len(clips)
                duree += int(seq.get("duration") or 0)
                long = max(long, int(seq.get("duration") or 0))
                for c in clips:
                    teintes[str(c.get("color") or "")] += int(c.get("duration") or 0)
                if len(clips) > len(meilleur):
                    meilleur = clips
    if recs:
        pistes = []
        for c in meilleur:
            if c.get("track") not in pistes:
                pistes.append(c.get("track"))
        d["rec"] = {"n": recs, "blocs": blocs, "minutes": round(duree / 60000),
                    "long": round(long / 60000),
                    "clips": [(pistes.index(c.get("track")), int(c.get("start") or 0),
                               int(c.get("duration") or 0), str(c.get("color") or "#ffffff"))
                              for c in meilleur][:400],
                    "pistes": len(pistes)}
    if len(medias) >= 3:
        d["morceaux"] = {"n": len(medias)}
    coul = couleur_annee([Counter(pads if len(pads) >= 2 else []),
                          sum(couls.values(), Counter()), teintes])
    if coul:
        d["couleur"] = coul
    return d


def donnees_light() -> dict:
    """Sessions MyStrow Light du compte, lues sur le relais. RÉSEAU : thread.

    Seulement pour qui a déjà ouvert MyStrow Light (code de QR mémorisé) : les
    autres n'ont rien à y lire. Relais muet ou pas à jour = écran absent.
    """
    try:
        import urllib.request
        import crowd_link as cl
        if not cl.sid_fixe_memorise():
            return {}
        ticket, _, _ = cl.obtenir_ticket()
        if not ticket:
            return {}
        debut = int(datetime(ANNEE, 1, 1).timestamp())
        fin = int(datetime(ANNEE + 1, 1, 1).timestamp())
        serveur = os.environ.get("MYSTROW_UP_SERVEUR") or cl.SERVEUR_PROD
        req = urllib.request.Request(f"{serveur}/mes-sessions?debut={debut}&fin={fin}",
                                     headers={"X-Ticket": ticket, "User-Agent": "MyStrow"})
        with urllib.request.urlopen(req, timeout=4) as r:
            x = json.loads(r.read().decode("utf-8"))
        n, pic = int(x.get("sessions") or 0), int(x.get("pic") or 0)
        return {"sessions": n, "pic": pic} if n and pic else {}
    except Exception as e:
        print(f"[Story] MyStrow Light : {e}")
        return {}


def matiere(d: dict) -> int:
    return sum(k in d for k in ("projecteurs", "effets", "memoires", "rec",
                               "morceaux", "light"))


def ecrans(d: dict) -> list:
    out = ["intro"]
    if "depuis" in d:
        out.append("depuis")
    if "projecteurs" in d:
        out += ["projecteurs", "univers"]
    out += [k for k in ("effets", "memoires", "couleur", "rec", "morceaux", "light") if k in d]
    return out + ["final"]


# ── Dessin (repère 1080 × 1920, commun à la fenêtre et à l'image) ─────────────
# Charte des vidéos Instagram (Medias/HyperFrames/jack-trs) : fond #070707, trois
# faisceaux jaunes, titres centrés en capitales blanc / jaune, pastilles.

FOND, CARTE, BORD = "#070707", "#141414", "#2c2c2c"
PLUS_VIF = 60            # luminosité minimale d'une couleur montrée


def _nombre(n) -> str:
    return QLocale(get_language()).toString(int(n))


def _police(px, gras=True):
    f = QFont()
    f.setFamilies(["Segoe UI", "Helvetica Neue", "Yu Gothic UI", "Hiragino Sans"])
    f.setPixelSize(max(1, int(px)))
    f.setWeight(QFont.Black if gras else QFont.Bold)
    if gras:
        f.setLetterSpacing(QFont.PercentageSpacing, 98)
    return f


def _ease(t, debut=0.0, duree=0.5):
    v = max(0.0, min(1.0, (t - debut) / duree))
    return 1 - (1 - v) ** 3


def _vif(couleur, defaut="#ffffff"):
    c = QColor(couleur)
    return c if c.isValid() and c.value() >= PLUS_VIF else QColor(defaut)


class _Claque:
    """Entrée des vidéos : l'élément arrive trop grand et claque à sa taille."""

    def __init__(self, p, cy, t, debut=0.0):
        self.p, self.a = p, _ease(t, debut, 0.22)
        self.k = 1 + 0.45 * (1 - _ease(t, debut, 0.32))
        self.cy = cy

    def __enter__(self):
        self.p.save()
        self.p.setOpacity(self.p.opacity() * self.a)
        self.p.translate(L / 2, self.cy)
        self.p.scale(self.k, self.k)
        self.p.translate(-L / 2, -self.cy)
        return self

    def __exit__(self, *_):
        self.p.restore()


def _lignes(texte, f, larg):
    """Coupe en lignes ; sans espaces (japonais), coupe entre deux signes."""
    m = QFontMetricsF(f)
    mots, sep = (texte.split(" "), " ") if " " in texte else (list(texte), "")
    out, cours = [], ""
    for mot in mots:
        essai = cours + sep + mot if cours else mot
        if cours and m.horizontalAdvance(essai) > larg:
            out.append(cours)
            cours = mot
        else:
            cours = essai
    return out + [cours]


def _titre(p, texte, y, px, jaune="", max_lignes=2, larg=L - 120):
    """Titre centré en capitales ; `jaune` = le morceau mis en couleur."""
    texte, jaune = texte.upper(), jaune.upper()
    while px > 34:
        f = _police(px)
        m = QFontMetricsF(f)
        lignes = _lignes(texte, f, larg)
        # Un signe japonais seul sur sa ligne se lit comme une faute.
        seul = " " not in texte and len(lignes) > 1 and len(lignes[-1]) < 3
        if (len(lignes) <= max_lignes and not seul
                and max(m.horizontalAdvance(x) for x in lignes) <= larg):
            break
        px *= 0.95
    p.setFont(f)
    for ligne in lignes:
        i = ligne.find(jaune) if jaune else -1
        if i < 0:
            morceaux = [(ligne, JAUNE if jaune and jaune.find(ligne) >= 0 else "#ffffff")]
        else:
            morceaux = [(ligne[:i], "#ffffff"), (ligne[i:i + len(jaune)], JAUNE),
                        (ligne[i + len(jaune):], "#ffffff")]
        x = (L - m.horizontalAdvance(ligne)) / 2
        for bout, coul in morceaux:
            if not bout:
                continue
            chemin = QPainterPath()
            chemin.addText(QPointF(x, y + m.ascent()), f, bout)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(0, 0, 0, 130), px * .13, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPath(chemin.translated(0, px * .05))
            p.fillPath(chemin, QColor(coul))
            x += m.horizontalAdvance(bout)
        y += px * 1.04
    return y + px * .22


def _pastilles(p, textes, y, t, debut=0.8):
    """Pastilles centrées l'une sous l'autre ; la première est jaune."""
    for i, s in enumerate(textes):
        s, px = s.upper(), 50
        while px > 26 and QFontMetricsF(_police(px)).horizontalAdvance(s) > L - 220:
            px -= 1
        larg = QFontMetricsF(_police(px)).horizontalAdvance(s) + 72
        r = QRectF((L - larg) / 2, y, larg, 96)
        with _Claque(p, r.center().y(), t, debut + i * .25):
            p.setPen(Qt.NoPen if i == 0 else QPen(QColor(BORD), 3))
            p.setBrush(QColor(JAUNE if i == 0 else CARTE))
            p.drawRoundedRect(r, 20, 20)
            p.setPen(QColor(FOND if i == 0 else "#ffffff"))
            p.setFont(_police(px))
            p.drawText(r, int(Qt.AlignCenter), s)
        y += 122
    return y


def _decor(p, t):
    """Le décor de toutes les vidéos : trois lyres jaunes qui balaient."""
    p.fillRect(QRectF(0, 0, L, H), QColor(FOND))
    osc = lambda a, b, d: a + (b - a) * (1 - math.cos(math.pi * t / d)) / 2
    p.setPen(Qt.NoPen)
    for x, angle, op in ((120, osc(-28, -8, 6), 1), (960, osc(28, 6, 5), 1),
                         (540, osc(-10, 10, 7), .6)):
        p.save()
        p.setOpacity(op)
        p.translate(x, -60)
        p.rotate(angle)
        g = QLinearGradient(0, 0, 0, 2200)
        for pos, a in ((0, 56), (.75, 8), (1, 0)):
            g.setColorAt(pos, QColor(255, 214, 0, a))
        p.setBrush(g)
        p.drawPolygon(QPolygonF([QPointF(-28, 0), QPointF(28, 0),
                                 QPointF(350, 2200), QPointF(-350, 2200)]))
        p.restore()
    p.setPen(QPen(QColor("#333333"), 3))
    p.setBrush(QColor("#1c1c1c"))
    for x in (120, 540, 960):
        p.drawRoundedRect(QRectF(x - 60, -60, 120, 100), 30, 30)


def _lueur(p, x, y, r, couleur, alpha):
    g = QRadialGradient(QPointF(x, y), r)
    c = QColor(couleur)
    c.setAlpha(alpha)
    g.setColorAt(0, c)
    c.setAlpha(0)
    g.setColorAt(1, c)
    p.setPen(Qt.NoPen)
    p.setBrush(g)
    p.drawEllipse(QPointF(x, y), r, r)


def _tete(p, n, cle, t, un=False):
    """Le chiffre qui claque et monte, puis ce qu'il compte."""
    v = _nombre(round(n * _ease(t, 0.1, 0.9)))
    with _Claque(p, 310, t, 0.05):
        y = _titre(p, v, 125, 300, v, 1)
    with _Claque(p, y + 40, t, 0.35):
        return _titre(p, tr("story_" + cle + ("_un" if un and n == 1 else "")), y - 34, 80)


@lru_cache(maxsize=1)
def _pixmap_logo():
    from core import resource_path
    return QPixmap(resource_path("logo.png"))


def _logo(p, x, y, cote):
    pm = _pixmap_logo()
    if not pm.isNull():
        p.drawPixmap(QRectF(x, y, cote, cote), pm, QRectF(pm.rect()))


def _nom_type(t):
    if t == "Dégradé":        # sans traduction dans les libellés de l'appli
        return tr("story_degrade")
    return tr_name({"Moving Head": "Lyre"}.get(t, t))


def _palette(d):
    c = [x for x in (d.get("memoires") or {}).get("pads", [])
         if QColor(x).value() > 90 and x != "#666666"]
    return c or [JAUNE, "#ff00d4", "#20e0d0", "#3b5bff"]


def dessiner(p, d: dict, ecran: str, t: float, horloge: float = None):
    """Dessine un écran à l'instant `t` (secondes) ; t grand = image finale.

    `horloge` ne repart pas à zéro d'un écran à l'autre : le décor continue de
    balayer derrière les changements, comme dans les vidéos."""
    p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing
                     | QPainter.SmoothPixmapTransform)
    _decor(p, 1.6 if horloge is None else horloge)
    p.save()
    if t < 0.45:              # petite secousse à l'impact du chiffre
        f = (0.45 - t) * 26
        p.translate(math.sin(t * 90) * f, math.cos(t * 75) * f)
    {"intro": _intro, "depuis": _depuis, "projecteurs": _projecteurs,
     "univers": _univers, "effets": _effets, "memoires": _memoires,
     "couleur": _couleur, "morceaux": _morceaux, "rec": _rec, "light": _light, "final": _final}[ecran](p, d, t)
    p.restore()


def _intro(p, d, t):
    with _Claque(p, 610, t):
        _lueur(p, L / 2, 610, 420, JAUNE, 75)
        _logo(p, L / 2 - 170, 440, 340)
    with _Claque(p, 1020, t, 0.3):
        y = _titre(p, tr("story_intro_titre", annee=ANNEE), 890, 150, str(ANNEE), 3)
    _pastilles(p, [tr("story_intro_sous")], y + 50, t, 0.75)


def _depuis(p, d, t):
    quand = d["depuis"]
    jours = max(1, (date.today() - quand).days)
    ja = get_language() == "ja"
    loc = QLocale(get_language())
    q = QDate(quand.year, quand.month, 1)
    with _Claque(p, 420, t):
        y = _titre(p, tr("story_depuis_titre"), 330, 92)
    # Feuille de calendrier, en pastille jaune géante
    r = QRectF(150, y + 60, L - 300, 620)
    with _Claque(p, r.center().y(), t, 0.3):
        _lueur(p, L / 2, r.center().y(), 620, JAUNE, 60)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(JAUNE))
        p.drawRoundedRect(r, 44, 44)
        haut = QPainterPath()
        haut.addRoundedRect(r, 44, 44)
        p.setClipPath(haut)
        p.fillRect(QRectF(r.x(), r.y(), r.width(), 150), QColor(CARTE))
        p.setPen(QColor(JAUNE))
        p.setFont(_police(84))
        p.drawText(QRectF(r.x(), r.y(), r.width(), 150), int(Qt.AlignCenter),
                   f"{quand.year}年" if ja else str(quand.year))
        mois = f"{quand.month}月" if ja else loc.toString(q, "MMMM").upper()
        px = 260
        while px > 60 and QFontMetricsF(_police(px)).horizontalAdvance(mois) > r.width() - 80:
            px -= 4
        p.setPen(QColor(FOND))
        p.setFont(_police(px))
        p.drawText(QRectF(r.x(), r.y() + 150, r.width(), r.height() - 150),
                   int(Qt.AlignCenter), mois)
    if jours >= 2:
        _pastilles(p, [tr("story_depuis_jours", n=_nombre(jours))], r.bottom() + 80, t)


def _projecteurs(p, d, t):
    x = d["projecteurs"]
    _tete(p, x["n"], "projos", t, True)
    # Un projecteur dessiné par projecteur patché, jusqu'à 24, sur des ponts.
    n = min(24, x["n"])
    rangs = max(1, math.ceil(n / 8))
    couleurs, k = _palette(d), 0
    for rang in range(rangs):
        dans = min(n - k, math.ceil(n / rangs))
        y = 760 + rang * (560 / rangs)
        long = 560 / rangs - 24
        p.setPen(QPen(QColor("#3a3a3a"), 10))
        p.drawLine(QPointF(70, y), QPointF(L - 70, y))
        for i in range(dans):
            cx = 70 + (L - 140) * (i + .5) / dans
            c = QColor(couleurs[k % len(couleurs)])
            a = _ease(t, 0.5 + k * .05, .25)
            w = min(62, 330 / dans)
            g = QLinearGradient(0, y + 60, 0, y + long)
            c1 = QColor(c)
            c1.setAlpha(int(190 * a))
            c2 = QColor(c)
            c2.setAlpha(0)
            g.setColorAt(0, c1)
            g.setColorAt(1, c2)
            p.setPen(Qt.NoPen)
            p.setBrush(g)
            p.drawPolygon(QPolygonF([QPointF(cx - w * .4, y + 60), QPointF(cx + w * .4, y + 60),
                                     QPointF(cx + w * 1.05, y + long),
                                     QPointF(cx - w * 1.05, y + long)]))
            p.setPen(QPen(QColor("#4a4a4a"), 3))
            p.setBrush(QColor("#1c1c1c"))
            p.drawRoundedRect(QRectF(cx - w * .5, y + 6, w, 58), 12, 12)
            p.setPen(Qt.NoPen)
            p.setBrush(c if a > .5 else QColor("#333333"))
            p.drawEllipse(QPointF(cx, y + 54), w * .36, w * .2)
            k += 1
    if x["type"] and x["n"] > 1:
        s = [tr("story_projos_type", type=_nom_type(x["type"]))]
        if x["marque"]:
            s.append(tr("story_projos_marque", marque=x["marque"]))
        _pastilles(p, s, 1390, t)


def _univers(p, d, t):
    x = d["univers"]
    _tete(p, x["n"], "univers", t, True)
    # Les 512 canaux de chaque univers ; allumés = réellement patchés.
    nb = len(x["grilles"])
    cols = 32 if nb < 3 else 64
    pas = (L - 200) / cols
    haut = (512 / cols) * pas
    y = 1010 - (nb * haut + (nb - 1) * 60) / 2
    p.setPen(QPen(QColor(BORD), 3))
    for grille in x["grilles"]:
        occupes = set(grille)
        p.setPen(QPen(QColor(BORD), 3))
        p.setBrush(QColor(CARTE))
        p.drawRoundedRect(QRectF(78, y - 22, L - 156, haut + 40), 24, 24)
        for c in range(512):
            r = QRectF(100 + (c % cols) * pas, y + (c // cols) * pas, pas * .74, pas * .74)
            pris = (c + 1) in occupes and _ease(t, 0.4 + c / 512, 0.2) > .5
            p.fillRect(r, QColor(JAUNE if pris else "#2a2a2e"))
        y += haut + 60
    _pastilles(p, [tr("story_canaux", n=_nombre(x["canaux"]))], 1410, t)


def _jeu(genre, i, h, couls):
    """Ce que fait le projecteur `i` (sur 8) à l'instant `h` : couleur,
    intensité 0-1, décalage x et y. Chaque type d'effet joue son propre rôle.
    Les éclats restent à 2 par seconde (épilepsie)."""
    c1, c2 = (list(couls) + [JAUNE, "#ff00d4"][len(couls):])[:2] if couls else (JAUNE, "#ff00d4")
    onde = .5 + .5 * math.sin(h * 2.6 - i * .8)
    if genre in ("Strobe", "Flash"):
        return "#ffffff", 1.0 if (h * 2) % 1 < .45 else .08, 0, 0
    if genre in ("Chase", "Comete"):
        return c1, max(.08, 1 - ((h * 7 - i) % 8) / 3.2), 0, 0
    if genre == "Dégradé":
        a, b = QColor(c1), QColor(c2)
        m = lambda x, y: round(x + (y - x) * onde)
        return QColor(m(a.red(), b.red()), m(a.green(), b.green()), m(a.blue(), b.blue())), 1, 0, 0
    if genre in ("Rainbow", "ColorWheel"):
        return QColor.fromHsvF((h * .25 + i / 8) % 1, 1, 1), 1, 0, 0
    if genre == "Permut":
        return (c1, c2)[(i + int(h / .6)) % 2], 1, 0, 0
    if genre == "Bascule":
        return c1, 1 if (i < 4) == (int(h / .6) % 2 == 0) else .08, 0, 0
    if genre == "Pan":
        return c1, 1, 13 * math.sin(h * 2.6 - i * .5), 0
    if genre == "Tilt":
        return c1, 1, 0, 26 * math.sin(h * 2.6 - i * .5)
    if genre == "Fire":
        return "#ff6a00", .45 + .55 * abs(math.sin(h * 3.1 + i * 2.3)), 0, 0
    return c1, .1 + .9 * onde, 0, 0


def _effets(p, d, t):
    x = d["effets"]
    _tete(p, x["n"], "effets", t)
    # Une carte par type d'effet le plus créé : huit projecteurs le jouent.
    tops = x["tops"]
    haut = 142 if len(tops) > 2 else 190
    y = 1035 - (len(tops) * (haut + 22) - 22) / 2
    noms = [_nom_type(e["type"]) for e in tops]
    px = 46
    while px > 24 and max(QFontMetricsF(_police(px)).horizontalAdvance(n.upper())
                          for n in noms) > 280:
        px -= 1
    for k, (e, nom) in enumerate(zip(tops, noms)):
        r = QRectF(78, y, L - 156, haut)
        with _Claque(p, r.center().y(), t, 0.45 + k * .14):
            p.setPen(QPen(QColor(JAUNE if k == 0 else BORD), 4 if k == 0 else 3))
            p.setBrush(QColor(CARTE))
            p.drawRoundedRect(r, 24, 24)
            p.setPen(QColor("#ffffff"))
            p.setFont(_police(px))
            p.drawText(r.adjusted(36, 0, 0, 0), int(Qt.AlignVCenter | Qt.AlignLeft), nom.upper())
            p.setPen(QColor(JAUNE))
            p.setFont(_police(64))
            p.drawText(r.adjusted(0, 0, -36, 0), int(Qt.AlignVCenter | Qt.AlignRight),
                       _nombre(e["n"]))
            for i in range(8):
                coul, force, dx, dy = _jeu(e["type"], i, t, e["couls"])
                cx, cy = 452 + i * 55 + dx, r.center().y() + dy
                p.setPen(Qt.NoPen)
                p.setBrush(QColor("#2a2a2e"))
                p.drawEllipse(QPointF(cx, cy), 19, 19)
                _lueur(p, cx, cy, 44, coul, round(130 * force))
                c = QColor(coul)
                c.setAlphaF(force)
                p.setBrush(c)
                p.drawEllipse(QPointF(cx, cy), 19, 19)
        y += haut + 22
    _pastilles(p, [tr("story_effets_type", type=_nom_type(x["type"]))], 1410, t, 1.1)


def _memoires(p, d, t):
    x = d["memoires"]
    _tete(p, x["n"], "memoires", t)
    # La grille 8 × 8 du contrôleur, aux vraies couleurs des pads.
    cote, y0 = 640, 725
    x0, pas = (L - cote) / 2, cote / 8
    p.setPen(QPen(QColor(BORD), 3))
    p.setBrush(QColor(CARTE))
    p.drawRoundedRect(QRectF(x0 - 28, y0 - 28, cote + 44, cote + 44), 30, 30)
    p.setPen(Qt.NoPen)
    for i in range(64):
        r = QRectF(x0 + (i % 8) * pas, y0 + (i // 8) * pas, pas * .84, pas * .84)
        plein = i < len(x["pads"]) and _ease(t, 0.4 + i * .02, .15) > .3
        p.setBrush(QColor(x["pads"][i]) if plein else QColor("#2a2a2e"))
        p.drawRoundedRect(r, 11, 11)
    if x["positions"] >= 2:
        _pastilles(p, [tr("story_positions", n=_nombre(x["positions"]))], 1430, t)


def _couleur(p, d, t):
    """La couleur la plus présente envahit l'écran."""
    x = d["couleur"]
    coul = _vif(x["parts"][0][1])
    p.save()
    rond = QPainterPath()
    rayon = 1500 * _ease(t, 0.35, 0.9)
    rond.addEllipse(QPointF(L / 2, 800), rayon, rayon)
    p.setClipPath(rond, Qt.IntersectClip)
    g = QLinearGradient(0, 0, 0, H)
    g.setColorAt(0, coul.lighter(112))
    g.setColorAt(1, coul.darker(135))
    p.fillRect(QRectF(-40, -40, L + 80, H + 80), g)
    haut = QLinearGradient(0, 0, 0, 260)          # la barre et le ✕ restent lisibles
    haut.setColorAt(0, QColor(7, 7, 7, 200))
    haut.setColorAt(1, QColor(7, 7, 7, 0))
    p.fillRect(QRectF(-40, -40, L + 80, 300), haut)
    p.restore()
    with _Claque(p, 440, t):
        _titre(p, tr("story_couleur"), 340, 92)
    nom = tr("story_c_" + x["nom"]).upper()
    px = 330
    while px > 80 and QFontMetricsF(_police(px)).horizontalAdvance(nom) > L - 130:
        px -= 4
    clair = .3 * coul.redF() + .59 * coul.greenF() + .11 * coul.blueF() > .5
    with _Claque(p, 860, t, 0.75):
        p.setPen(QColor(FOND if clair else "#ffffff"))
        p.setFont(_police(px))
        p.drawText(QRectF(0, 640, L, 440), int(Qt.AlignCenter), nom)
    # Le reste de la palette, avec sa part.
    parts = x["parts"]
    pas = 230
    larg = pas * len(parts) + 40
    with _Claque(p, 1310, t, 1.15):
        p.setPen(QPen(QColor(BORD), 3))
        p.setBrush(QColor(CARTE))
        p.drawRoundedRect(QRectF((L - larg) / 2, 1180, larg, 270), 36, 36)
        for i, (_, c, part) in enumerate(parts):
            cx = (L - larg) / 2 + 20 + pas * (i + .5)
            p.setPen(Qt.NoPen)
            p.setBrush(_vif(c))
            p.drawEllipse(QPointF(cx, 1280), 58, 58)
            p.setPen(QColor("#ffffff"))
            p.setFont(_police(46))
            p.drawText(QRectF(cx - pas / 2, 1355, pas, 70), int(Qt.AlignCenter), f"{part} %")


def _morceaux(p, d, t):
    x = d["morceaux"]
    _tete(p, x["n"], "morceaux", t)
    # Un disque qui tourne : un sillon lumineux par morceau (30 au plus).
    c, rayon = QPointF(L / 2, 1090), 350
    with _Claque(p, c.y(), t, 0.4):
        _lueur(p, c.x(), c.y(), 560, JAUNE, 45)
        p.setPen(QPen(QColor(BORD), 4))
        p.setBrush(QColor("#0d0d0f"))
        p.drawEllipse(c, rayon, rayon)
        n = min(30, x["n"])
        palette = _palette(d)
        p.setBrush(Qt.NoBrush)
        for i in range(n):
            if _ease(t, 0.7 + i * .04, .2) < .5:
                continue
            r = 140 + (rayon - 160) * (i + .5) / n
            boite = QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r)
            p.setPen(QPen(QColor("#26262a"), 2))
            p.drawEllipse(boite)
            q = _vif(palette[i % len(palette)], JAUNE)
            p.setPen(QPen(q, min(9, (rayon - 160) / n * .62), Qt.SolidLine, Qt.RoundCap))
            depart = i * 137.5 - t * 75
            p.drawArc(boite, round((depart % 360) * 16), round((70 + 50 * math.sin(i * 2.1)) * 16))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(JAUNE))
        p.drawEllipse(c, 118, 118)
        p.save()
        p.translate(c)
        p.rotate((t * 75) % 360)
        rond = QPainterPath()
        rond.addEllipse(QPointF(0, 0), 78, 78)
        p.setClipPath(rond, Qt.IntersectClip)
        _logo(p, -78, -78, 156)
        p.restore()


def _rec(p, d, t):
    x = d["rec"]
    _tete(p, x["n"], "rec", t, True)
    fin = max((s + n for _, s, n, _ in x["clips"]), default=1) or 1
    hp = min(100, 560 / max(1, x["pistes"]))
    y0 = 1030 - hp * x["pistes"] / 2
    p.setPen(QPen(QColor(BORD), 3))
    p.setBrush(QColor(CARTE))
    p.drawRoundedRect(QRectF(70, y0 - 24, L - 140, hp * x["pistes"] + 30), 24, 24)
    tete = _ease(t, 0.4, 2.0)
    p.setPen(Qt.NoPen)
    for piste, debut, duree, coul in x["clips"]:
        a = debut / fin
        if a > tete:
            continue
        p.setBrush(_vif(coul, "#4a4b55"))
        p.drawRoundedRect(QRectF(95 + a * (L - 190), y0 + piste * hp,
                                 max(3, min(duree / fin, 1 - a) * (L - 190) - 2), hp * .78), 6, 6)
    if tete < 1:
        p.fillRect(QRectF(95 + tete * (L - 190), y0 - 24, 6, hp * x["pistes"] + 30), QColor(JAUNE))
    s = [tr("story_rec_blocs", n=_nombre(x["blocs"]))]
    if x["minutes"] >= 2:
        s.append(tr("story_rec_minutes", n=_nombre(x["minutes"])))
    if x["n"] > 1 and x["long"] >= 2:
        s.append(tr("story_rec_long", n=_nombre(x["long"])))
    _pastilles(p, s, 1390, t)


def _gradins(n):
    """Place `n` téléphones sur des rangs en arc, aussi grands que possible.
    Rend (hauteur d'un téléphone, [(x, y, angle, rang)])."""
    larg, haut, h = 880, 560, 300
    while True:
        rangs = max(1, int(haut // (h * 1.16)))
        par = max(1, int(larg // (h * .68)))
        if rangs * par >= n or h <= 14:
            break
        h -= 2
    rangs = min(rangs, math.ceil(n / par))
    places = []
    for r in range(rangs):
        combien = n // rangs + (r >= rangs - n % rangs)     # le fond est plus fourni
        for i in range(combien):
            x = (i - (combien - 1) / 2) * h * .68
            y = 1030 + (r - (rangs - 1) / 2) * h * 1.16
            # Rangs en arc, tournés vers la scène.
            places.append((L / 2 + x, y - (x * x) / 5200 + 18, -x / 46, r))
    return h, places


def _light(p, d, t):
    x = d["light"]
    _tete(p, x["pic"], "light", t, True)
    # Un téléphone dessiné par téléphone connecté, 20 au plus, en gradins,
    # et la couleur qui traverse le public en vague.
    couleurs = [QColor(c) for c in ("#ff00d4", "#3b5bff", "#20e0d0", JAUNE)]
    h, places = _gradins(min(20, x["pic"]))
    w = h * .5
    vus = []
    for k, (cx, cy, angle, rang) in enumerate(places):
        dist = math.hypot(cx - L / 2, (cy - 740) * 1.2)
        a = _ease(t, 0.4 + dist / 900, .25)
        pos = (dist / 260 - t * .7) % 4
        c1, c2 = couleurs[int(pos) % 4], couleurs[(int(pos) + 1) % 4]
        f = _ease(pos % 1, .55, .45)
        c = QColor(*(round(u + (v - u) * f) for u, v in zip(c1.getRgb()[:3], c2.getRgb()[:3])))
        vus.append((cx, cy, angle, a, c))
    for cx, cy, _, a, c in vus:             # les halos d'abord, sous tous les appareils
        _lueur(p, cx, cy, h * .95, c, int(95 * a))
    for cx, cy, angle, a, c in vus:
        p.save()
        p.translate(cx, cy)
        p.rotate(angle)
        p.setPen(QPen(QColor("#4a4a50"), max(1, h * .012)))
        p.setBrush(QColor("#0b0b0d"))
        p.drawRoundedRect(QRectF(-w / 2, -h / 2, w, h), w * .17, w * .17)
        b = w * .055
        ecran = QRectF(-w / 2 + b, -h / 2 + b, w - 2 * b, h - 2 * b)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#1c1c20"))
        p.drawRoundedRect(ecran, w * .13, w * .13)
        p.setOpacity(p.opacity() * a)
        g = QLinearGradient(0, -h / 2, 0, h / 2)
        g.setColorAt(0, c.lighter(135))
        g.setColorAt(1, c)
        p.setBrush(g)
        p.drawRoundedRect(ecran, w * .13, w * .13)
        p.setOpacity(1)
        p.setBrush(QColor("#0b0b0d"))
        p.drawRoundedRect(QRectF(-w * .14, -h / 2 + b * 2, w * .28, w * .075),
                          w * .04, w * .04)
        p.restore()
    _pastilles(p, ["MyStrow Light", tr("story_light_sessions", n=_nombre(x["sessions"]))],
               1430, t)


def _final(p, d, t):
    with _Claque(p, 260, t):
        y = _titre(p, tr("story_intro_titre", annee=ANNEE), 170, 120, str(ANNEE)) + 30
    lignes = [(d[c]["pic" if c == "light" else "n"], nom, un)
              for c, nom, un in (("projecteurs", "projos", True), ("univers", "univers", True),
                                 ("effets", "effets", False), ("memoires", "memoires", False),
                                 ("morceaux", "morceaux", False),
                                 ("rec", "rec", True), ("light", "light", True)) if c in d]
    if "couleur" in d:
        lignes.append((None, "couleur", False))
    pas = min(168, (1440 - y - 30) / max(1, len(lignes)))
    y += 30
    for i, (n, cle, un) in enumerate(lignes):
        r = QRectF(80, y, L - 160, pas - 16)
        with _Claque(p, r.center().y(), t, 0.45 + i * .12):
            p.setPen(QPen(QColor(BORD), 3))
            p.setBrush(QColor(CARTE))
            p.drawRoundedRect(r, 24, 24)
            if n is None:
                p.setPen(Qt.NoPen)
                p.setBrush(_vif(d["couleur"]["parts"][0][1]))
                rr = min(38, r.height() * .32)
                p.drawEllipse(QPointF(r.x() + 36 + rr, r.center().y()), rr, rr)
                nom = tr("story_couleur_ligne", c=tr("story_c_" + d["couleur"]["nom"]))
            else:
                p.setPen(QColor(JAUNE))
                p.setFont(_police(min(76, pas * .6)))
                p.drawText(r.adjusted(34, 0, 0, 0), int(Qt.AlignLeft | Qt.AlignVCenter),
                           _nombre(n))
                nom = tr("story_" + cle + ("_un" if un and n == 1 else ""))
            px = 44
            while px > 24 and QFontMetricsF(_police(px, False)).horizontalAdvance(nom) > 650:
                px -= 1
            p.setPen(QColor("#ffffff"))
            p.setFont(_police(px, False))
            p.drawText(r.adjusted(235, 0, -20, 0), int(Qt.AlignLeft | Qt.AlignVCenter), nom)
        y += pas
    larg = 100 + 22 + QFontMetricsF(_police(56)).horizontalAdvance("MyStrow")
    _logo(p, (L - larg) / 2, 1490, 100)
    p.setPen(QColor("#ffffff"))
    p.setFont(_police(56))
    p.drawText(QRectF((L - larg) / 2 + 122, 1490, 500, 100),
               int(Qt.AlignLeft | Qt.AlignVCenter), "MyStrow")


def image(d: dict) -> QImage:
    img = QImage(L, H, QImage.Format_RGB32)
    p = QPainter(img)
    dessiner(p, d, "final", 99.0)
    p.end()
    return img


# ── Vidéo ────────────────────────────────────────────────────────────────────
# Fabriquée par un AUTRE processus MyStrow (`--story-video dossier`), en priorité
# basse : dessiner mille images ici bloquerait l'envoi DMX pendant une minute.

def video_possible() -> bool:
    """QVideoFrameInput date de Qt 6.8 : absent du Mac Intel (6.7)."""
    try:
        from PySide6.QtMultimedia import QVideoFrameInput  # noqa: F401
        return True
    except ImportError:
        return False


def lancer_video(d: dict):
    """Démarre la fabrication. Rend (processus, dossier) : dans le dossier,
    `avance` (0-100) puis `story.mp4` quand le processus rend 0."""
    dossier = Path(tempfile.mkdtemp(prefix="mystrow_story_"))
    x = dict(d)
    if "depuis" in x:
        x["depuis"] = x["depuis"].isoformat()
    (dossier / "donnees.json").write_text(
        json.dumps({"langue": get_language(), "d": x}), encoding="utf-8")
    cmd = [sys.executable]
    if not getattr(sys, "frozen", False):
        cmd.append(str(Path(__file__).with_name("main.py")))
    options = {}
    if sys.platform == "win32":
        options["creationflags"] = (subprocess.BELOW_NORMAL_PRIORITY_CLASS
                                    | subprocess.CREATE_NO_WINDOW)
    return subprocess.Popen(cmd + ["--story-video", str(dossier)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            **options), dossier


def fabriquer_video(dossier) -> int:
    """Corps du processus vidéo. Code de sortie : 0 = `story.mp4` est complet."""
    import i18n
    from PySide6.QtMultimedia import (QMediaCaptureSession, QMediaFormat, QMediaRecorder,
                                      QVideoFrame, QVideoFrameInput)
    if hasattr(os, "nice"):
        os.nice(10)
    dossier = Path(dossier)
    app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])
    x = json.loads((dossier / "donnees.json").read_text(encoding="utf-8"))
    i18n._LANG_CACHE = x["langue"]            # jamais set_language : il écrit sur le disque
    d = x["d"]
    if "depuis" in d:
        d["depuis"] = date.fromisoformat(d["depuis"])
    images = [(e, i / VIDEO_IPS) for e in ecrans(d)
              for i in range(round(VIDEO_S.get(e, VIDEO_S_DEFAUT) * VIDEO_IPS))]
    sortie = dossier / "story.mp4"
    fmt = QMediaFormat(QMediaFormat.MPEG4)
    fmt.setVideoCodec(QMediaFormat.VideoCodec.H264)
    entree, session, rec = QVideoFrameInput(), QMediaCaptureSession(), QMediaRecorder()
    session.setVideoFrameInput(entree)
    session.setRecorder(rec)
    rec.setMediaFormat(fmt)
    rec.setQuality(QMediaRecorder.VeryHighQuality)
    rec.setVideoResolution(VIDEO_L, VIDEO_H)
    rec.setVideoFrameRate(VIDEO_IPS)
    rec.setOutputLocation(QUrl.fromLocalFile(str(sortie)))
    rec.setAutoStop(True)
    etat = {"i": 0, "prete": None, "code": 1, "vu": time.monotonic()}

    def _dessine(i):
        ecran, t = images[i]
        img = QImage(VIDEO_L, VIDEO_H, QImage.Format_RGB32)
        p = QPainter(img)
        p.scale(VIDEO_L / L, VIDEO_H / H)
        dessiner(p, d, ecran, t, i / VIDEO_IPS)
        p.end()
        f = QVideoFrame(img)
        f.setStartTime(i * 1_000_000 // VIDEO_IPS)
        f.setEndTime((i + 1) * 1_000_000 // VIDEO_IPS)
        return f

    def _envoyer():
        while etat["i"] <= len(images):
            i = etat["i"]
            if etat["prete"] is None:         # une image refusée n'est pas redessinée
                etat["prete"] = _dessine(i) if i < len(images) else QVideoFrame()
            if not entree.sendVideoFrame(etat["prete"]):
                return
            etat.update(i=i + 1, prete=None, vu=time.monotonic())
            if i % 15 == 0:
                (dossier / "avance").write_text(str(100 * i // len(images)))

    def _change(e):
        if e == QMediaRecorder.StoppedState:
            etat["code"] = 0 if etat["i"] > len(images) and sortie.exists() else 1
            app.quit()

    garde = QTimer()                          # encodeur muet : on n'attend pas sans fin
    garde.timeout.connect(lambda: time.monotonic() - etat["vu"] > 30 and app.exit(1))
    garde.start(1000)
    entree.readyToSendVideoFrame.connect(_envoyer)
    rec.recorderStateChanged.connect(_change)
    rec.errorOccurred.connect(lambda *_: app.exit(1))
    rec.record()
    app.exec()
    return etat["code"]


# ── Fenêtre ──────────────────────────────────────────────────────────────────

class Story(QWidget):
    """Story verticale : avance seule, clic à droite / à gauche, maintien = pause."""

    def __init__(self, d: dict, parent=None, occupe=lambda: False):
        super().__init__(parent, Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_DeleteOnClose)
        # ESPACE doit continuer de lancer la playlist : le clavier reste à MyStrow.
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setMouseTracking(True)
        self.setWindowTitle(tr("story_intro_titre", annee=ANNEE))
        self._d, self._ecrans, self._i, self._t = d, ecrans(d), 0, 0.0
        self._occupe, self._appui, self._info = occupe, None, ""
        self._horloge = 0.0
        self._pause = False
        self._video = None              # (processus, dossier, destination)
        self._avance = 0
        self._sait_filmer = video_possible()
        # Quitter MyStrow n'envoie pas de closeEvent aux fenêtres filles.
        QGuiApplication.instance().aboutToQuit.connect(self._arreter_video)
        ecran = (parent.screen() if parent else None) or QGuiApplication.primaryScreen()
        zone = ecran.availableGeometry()
        h = int(min(860, zone.height() * .9))
        self.setFixedSize(int(h * 9 / 16), h)
        centre = parent.frameGeometry().center() if parent else zone.center()
        x = max(zone.left(), min(centre.x() - self.width() // 2, zone.right() - self.width()))
        y = max(zone.top(), min(centre.y() - h // 2, zone.bottom() - h))
        self.move(x, y)
        self._dernier = time.monotonic()
        self._minuteur = QTimer(self)
        self._minuteur.timeout.connect(self._tick)
        self._minuteur.start(33)

    # Zones cliquables, dans le repère de dessin
    _FERMER = QRectF(L - 170, 70, 130, 130)
    _REVOIR = QRectF(40, 70, 130, 130)
    _VIDEO = QRectF(90, 1650, 620, 130)
    _IMAGE = QRectF(740, 1650, 250, 130)
    _IMAGE_SEULE = QRectF(200, 1650, 680, 130)

    def _tick(self):
        t = time.monotonic()
        dt, self._dernier = min(0.2, t - self._dernier), t
        if self._occupe():
            self.close()          # le spectacle démarre : on s'efface
            return
        self._suivre_video()
        if self._appui is None and not self._pause:
            self._t += dt
            self._horloge += dt
            if self._t >= DUREE_S and self._i < len(self._ecrans) - 1:
                self._aller(1)
        self.update()

    def _aller(self, sens):
        self._i = max(0, min(len(self._ecrans) - 1, self._i + sens))
        self._t, self._info = 0.0, ""
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        k = self.height() / H
        p.scale(k, k)
        rond = QPainterPath()
        rond.addRoundedRect(QRectF(0, 0, self.width() / k, H), 56, 56)
        p.setClipPath(rond)
        dessiner(p, self._d, self._ecrans[self._i], self._t, self._horloge)
        n = len(self._ecrans)
        larg = (L - 120 - 12 * (n - 1)) / n
        p.setPen(Qt.NoPen)
        for i in range(n):
            r = QRectF(60 + i * (larg + 12), 44, larg, 8)
            p.setBrush(QColor(255, 255, 255, 70))
            p.drawRoundedRect(r, 4, 4)
            part = 1 if i < self._i else min(1, self._t / DUREE_S) if i == self._i else 0
            if part:
                r.setWidth(larg * part)
                p.setBrush(QColor(JAUNE))
                p.drawRoundedRect(r, 4, 4)
        p.setPen(QPen(QColor("#ffffff"), 7, Qt.SolidLine, Qt.RoundCap))
        c = self._FERMER.center()
        p.drawLine(QPointF(c.x() - 20, c.y() - 20), QPointF(c.x() + 20, c.y() + 20))
        p.drawLine(QPointF(c.x() - 20, c.y() + 20), QPointF(c.x() + 20, c.y() - 20))
        if self._ecrans[self._i] == "final":
            if self._sait_filmer:
                self._bouton(p, self._VIDEO, tr("story_video_cours", n=self._avance)
                             if self._video else tr("story_video"), not self._video)
                if self._video:
                    p.setPen(Qt.NoPen)
                    p.setBrush(QColor(JAUNE))
                    b = self._VIDEO
                    p.drawRoundedRect(QRectF(b.x() + 24, b.bottom() - 20,
                                             (b.width() - 48) * max(2, self._avance) / 100, 8), 4, 4)
                self._bouton(p, self._IMAGE, tr("story_image"), False)
            else:
                self._bouton(p, self._IMAGE_SEULE, tr("story_enregistrer"), True)
            c = self._REVOIR.center()           # flèche circulaire : revoir
            p.setPen(QPen(QColor("#ffffff"), 7, Qt.SolidLine, Qt.RoundCap))
            p.setBrush(Qt.NoBrush)
            p.drawArc(QRectF(c.x() - 24, c.y() - 24, 48, 48), 60 * 16, 290 * 16)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#ffffff"))
            p.drawPolygon(QPolygonF([QPointF(c.x() + 4, c.y() - 36), QPointF(c.x() + 30, c.y() - 20),
                                     QPointF(c.x() + 4, c.y() - 4)]))
            p.setPen(QColor("#9a9aa2"))
            p.setFont(_police(32, False))
            p.drawText(QRectF(40, 1800, L - 80, 60), int(Qt.AlignCenter),
                       self._info or tr("story_local"))
        p.end()

    @staticmethod
    def _bouton(p, r, texte, plein):
        p.setPen(Qt.NoPen if plein else QPen(QColor(BORD), 4))
        p.setBrush(QColor(JAUNE if plein else CARTE))
        p.drawRoundedRect(r, 24, 24)
        px = 46
        while px > 24 and QFontMetricsF(_police(px)).horizontalAdvance(texte) > r.width() - 50:
            px -= 1
        p.setFont(_police(px))
        p.setPen(QColor("#111111" if plein else "#ffffff"))
        p.drawText(r, int(Qt.AlignCenter), texte)

    def _pos(self, e):
        k = self.height() / H
        return QPointF(e.position().x() / k, e.position().y() / k)

    def _zone(self, pos):
        if self._FERMER.contains(pos):
            return "fermer"
        if self._ecrans[self._i] == "final":
            if self._REVOIR.contains(pos):
                return "revoir"
            if self._sait_filmer and self._VIDEO.contains(pos):
                return "video"
            if (self._IMAGE if self._sait_filmer else self._IMAGE_SEULE).contains(pos):
                return "image"
        return "avant" if pos.x() < L * .33 else "apres"

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._appui = (time.monotonic(), self._zone(self._pos(e)))

    def mouseMoveEvent(self, e):
        bouton = self._zone(self._pos(e)) in ("fermer", "revoir", "video", "image")
        self.setCursor(Qt.PointingHandCursor if bouton else Qt.ArrowCursor)

    def mouseReleaseEvent(self, e):
        if self._appui is None:
            return
        (t0, zone), self._appui = self._appui, None
        if zone != self._zone(self._pos(e)):
            return
        if zone == "fermer":
            self.close()
        elif zone == "revoir":
            self._aller(-len(self._ecrans))
        elif zone == "image":
            self._sauver()
        elif zone == "video":
            self._filmer()
        elif time.monotonic() - t0 < 0.35:      # plus long = simple pause
            self._aller(-1 if zone == "avant" else 1)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.close()
        elif e.key() in (Qt.Key_Right, Qt.Key_Left):
            self._aller(1 if e.key() == Qt.Key_Right else -1)
        else:
            super().keyPressEvent(e)

    def _filmer(self):
        if self._video:
            return
        dossier = QStandardPaths.writableLocation(QStandardPaths.MoviesLocation)
        self._pause = True
        try:
            f, _ = QFileDialog.getSaveFileName(
                self, tr("story_video"),
                os.path.join(dossier, f"MyStrow {ANNEE}.mp4"), "MP4 (*.mp4)")
        finally:
            self._pause = False
        if not f:
            return
        self._avance, self._info = 0, ""
        try:
            self._video = (*lancer_video(self._d),
                           f if f.lower().endswith(".mp4") else f + ".mp4")
        except OSError as e:
            print(f"[Story] vidéo : {e}")
            self._info = tr("story_video_ko")

    def _suivre_video(self):
        if not self._video:
            return
        proc, dossier, dest = self._video
        try:
            self._avance = int((dossier / "avance").read_text() or 0)
        except (OSError, ValueError):
            pass
        if proc.poll() is None:
            return
        self._video = None
        try:
            if proc.returncode:
                raise OSError(f"code {proc.returncode}")
            shutil.move(str(dossier / "story.mp4"), dest)
            self._info = tr("story_video_ok")
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(dest)))
        except OSError as e:
            print(f"[Story] vidéo : {e}")
            self._info = tr("story_video_ko")
        shutil.rmtree(dossier, ignore_errors=True)

    def closeEvent(self, e):
        self._arreter_video()
        super().closeEvent(e)

    def _arreter_video(self):
        """Story fermée, spectacle lancé ou MyStrow quitté : on arrête net."""
        if self._video:
            proc, dossier, _ = self._video
            self._video = None
            proc.kill()
            try:
                proc.wait(3)
            except subprocess.TimeoutExpired:
                pass
            shutil.rmtree(dossier, ignore_errors=True)

    def _sauver(self):
        dossier = QStandardPaths.writableLocation(QStandardPaths.PicturesLocation)
        self._pause = True
        try:
            f, _ = QFileDialog.getSaveFileName(
                self, tr("story_enregistrer"),
                os.path.join(dossier, f"MyStrow {ANNEE}.png"), "PNG (*.png)")
        finally:
            self._pause = False
        if f:
            if not f.lower().endswith(".png"):
                f += ".png"
            self._info = tr("story_sauve_ok" if image(self._d).save(f) else "story_sauve_ko")


# ── Ouverture ────────────────────────────────────────────────────────────────

def _fichier_vu():
    return DOSSIER / ".mystrow_story.json"


def deja_vue(uid: str) -> bool:
    vus = _json(_fichier_vu())
    return isinstance(vus, dict) and _cle(uid) in (vus.get(str(ANNEE)) or [])


def marquer_vue(uid: str):
    vus = _json(_fichier_vu())
    vus = vus if isinstance(vus, dict) else {}
    liste = vus.setdefault(str(ANNEE), [])
    if _cle(uid) not in liste:
        liste.append(_cle(uid))
    try:
        _fichier_vu().write_text(json.dumps(vus), encoding="utf-8")
    except OSError as e:
        print(f"[Story] {e}")


def _cle(uid):
    return hashlib.sha256(uid.encode("utf-8")).hexdigest()[:12]


def en_saison(jour=None) -> bool:
    return DEBUT <= (jour or date.today()) <= FIN


def _compte() -> dict:
    try:
        import license_manager as lm
        return lm._load_account(lm.get_machine_id()) or {}
    except Exception:
        return {}


def _spectacle(fen) -> bool:
    """Un média joue ou le Live écoute."""
    try:
        from PySide6.QtMultimedia import QMediaPlayer
        return (fen.player.playbackState() == QMediaPlayer.PlayingState
                or bool(getattr(fen.live_engine, "_running", False)))
    except Exception:
        return False


def _lien_revoir(fen):
    """Fermée trop vite ? Le journal garde un lien pour la relancer."""
    try:
        fen._msg_log.add_action("story", lambda: ouvrir(fen))
        fen._log_message(
            '🎁 <a href="mystrow:story" style="color:#ffd600;text-decoration:underline">'
            + tr("story_revoir", annee=ANNEE) + "</a>", "info")
    except (AttributeError, RuntimeError):
        pass                    # MyStrow est en train de se fermer


def ouvrir(fen, auto=False):
    """Prépare les chiffres hors du thread principal, puis montre la story.

    `auto` (démarrage) : seulement si le compte ne l'a jamais vue et qu'il y a
    de quoi raconter. Depuis le menu : dès qu'il y a au moins un chiffre.
    Un show récent peut être sur un disque réseau débranché : jamais de lecture
    sur le thread principal.
    """
    try:
        compte = _compte()
        uid = compte.get("uid")
        if not uid and not auto:
            fen._log_message(tr("story_vide"), "info")
        if not uid or (auto and (not en_saison() or deja_vue(uid)
                                 or fen._license.show_warning)):
            return
        from effect_editor import BUILTIN_EFFECTS
        usine = {e.get("name") for e in BUILTIN_EFFECTS}
        boite = []

        def _lire():
            try:
                boite.append(donnees(compte, usine))
            except Exception as e:
                print(f"[Story] {e}")
                boite.append({})

        light = {}
        reseau = threading.Thread(target=lambda: light.update(donnees_light()),
                                  daemon=True, name="story-light")
        reseau.start()
        threading.Thread(target=_lire, daemon=True, name="story").start()
        limite = time.monotonic() + ATTENTE_LIGHT_S
        attente = QTimer(fen)

        def _pret():
            if not boite or (reseau.is_alive() and time.monotonic() < limite):
                return
            attente.stop()
            attente.deleteLater()
            d = boite[0]
            if light:
                d["light"] = dict(light)
            if not auto and not matiere(d):
                fen._log_message(tr("story_vide"), "info")
            if matiere(d) < (2 if auto else 1) or (auto and _spectacle(fen)):
                return
            if getattr(fen, "_story", None) is not None:
                return
            s = Story(d, fen, occupe=lambda: _spectacle(fen))
            fen._story = s

            def _fermee(*_):
                fen._story = None
                _lien_revoir(fen)
            s.destroyed.connect(_fermee)
            s.show()
            marquer_vue(uid)

        attente.timeout.connect(_pret)
        attente.start(150)
    except Exception as e:
        print(f"[Story] {e}")
