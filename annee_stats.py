"""Compteur de l'année : la matière de « Ton année MyStrow » (demande du 23/12/2026).

Un relevé par seconde LIT l'état de la fenêtre (projecteurs allumés, morceau,
effet, Live) et l'additionne dans un fichier par compte et par année. Rien
n'est branché dans la lecture, les effets ou la sortie DMX : si ce module
tombe, le spectacle n'en sait rien.

⚠️ RIEN NE QUITTE LE PC. La politique de confidentialité promet « ni
télémétrie, ni statistiques d'utilisation » : ne pas ajouter ce fichier à
`cloud_sync.FILES` sans changer d'abord ce texte.

Choix à ne pas défaire :
  - on garde des données BRUTES par soirée ; les règles d'affichage (« à partir
    de combien de temps est-ce une soirée ? ») se décident à la lecture, dans
    `resume()`, et restent donc modifiables en décembre ;
  - une soirée va de 8 h à 8 h (`COUPURE_H`) : 21 h - 5 h est UNE soirée, et le
    réveillon du 31 compte pour l'année qui finit ;
  - on écrit des DELTAS (relire, additionner, remplacer), pas l'état en
    mémoire : deux MyStrow ouverts ou un changement de compte n'effacent rien.
"""

import hashlib
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

DOSSIER = Path.home()
VERSION_FORMAT = 1
COUPURE_H = 8
PAS_S = 1.0
DT_MAX_S = 5.0            # veille du PC, appli gelée : le trou n'est pas du show
ECRITURE_S = 60.0         # perte maximale en cas de plantage
ECOUTE_S = 30.0           # un morceau compte à partir de 30 s
SOIREE_MIN_S = 30 * 60    # seuil d'affichage d'une soirée (resume)

COULEURS = ("rouge", "orange", "jaune", "vert", "cyan", "bleu", "violet", "rose")
_BORNES = (15, 45, 70, 165, 200, 260, 290, 345)


def soiree_de(quand: datetime) -> str:
    """Date (AAAA-MM-JJ) de la soirée à laquelle appartient cet instant."""
    return (quand - timedelta(hours=COUPURE_H)).strftime("%Y-%m-%d")


def nom_couleur(teinte: int, saturation: int) -> str:
    """Teinte Qt (0-359, -1 = gris) et saturation (0-255) -> nom stable."""
    if teinte < 0 or saturation < 50:
        return "blanc"
    for nom, borne in zip(COULEURS, _BORNES):
        if teinte < borne:
            return nom
    return "rouge"


# ── Fichier ──────────────────────────────────────────────────────────────────

def chemin(annee, uid) -> Path:
    qui = hashlib.sha256(uid.encode("utf-8")).hexdigest()[:12] if uid else "local"
    return DOSSIER / f".mystrow_annee_{annee}_{qui}.json"


def _additionner(base: dict, delta: dict) -> dict:
    """Ajoute `delta` à `base` : nombres sommés, clés « max_ » au maximum."""
    for k, v in delta.items():
        if isinstance(v, dict):
            sous = base.get(k)
            base[k] = _additionner(sous if isinstance(sous, dict) else {}, v)
        else:
            avant = base.get(k)
            if isinstance(avant, bool) or not isinstance(avant, (int, float)):
                avant = 0
            base[k] = max(avant, v) if k.startswith("max_") else round(avant + v, 1)
    return base


def _lire_json(p: Path):
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def lire(annee, uid) -> dict:
    """Données de l'année ; la copie de secours prend le relais si besoin."""
    p = chemin(annee, uid)
    d = _lire_json(p)
    if d is None:
        d = _lire_json(p.with_name(p.name + ".bak"))
    return d or {}


def ajouter(annee, uid, delta: dict) -> bool:
    """Additionne `delta` au fichier de l'année. Écriture atomique."""
    p = chemin(annee, uid)
    try:
        actuel = _lire_json(p)
        if actuel is None and p.exists():
            # Illisible ou verrouillé (antivirus) : ne pas écraser une année
            # entière sur un doute, on ne repart de la copie que si c'est abîmé.
            p.read_bytes()
            os.replace(p, p.with_name(p.name + ".illisible"))
        base = actuel if actuel is not None else lire(annee, uid)
        base = _additionner(base, delta)
        base["version"] = VERSION_FORMAT
        tmp = p.with_name(p.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(base, ensure_ascii=False, separators=(",", ":")),
                       encoding="utf-8")
        if actuel is not None:
            os.replace(p, p.with_name(p.name + ".bak"))
        os.replace(tmp, p)
        return True
    except OSError as e:
        print(f"[Année] écriture remise à plus tard : {e}")
        return False


# ── Relevé ───────────────────────────────────────────────────────────────────

def _plus(d: dict, cle, n):
    d[cle] = d.get(cle, 0) + n


def _telephones(fen) -> int:
    """Téléphones MyStrow Light connectés en ce moment."""
    lien = getattr(fen, "_crowd_link", None)
    return int(getattr(lien, "telephones", 0) or 0) if getattr(lien, "actif", False) else 0


def releve(fen) -> dict:
    """Photo de l'état de la fenêtre principale, sans rien modifier."""
    from core import FX_MACHINE_TYPES      # fumée, étincelles… : pas de la lumière
    projos = list(getattr(fen, "projectors", None) or [])
    couleurs = {}
    allume = False
    if not getattr(fen, "blackout_active", False):
        for p in projos:
            if (getattr(p, "level", 0) or 0) <= 0 or getattr(p, "muted", False):
                continue
            if getattr(p, "fixture_type", "") in FX_MACHINE_TYPES:
                continue
            c = p.color
            if c.value() <= 0:
                continue
            allume = True
            _plus(couleurs, nom_couleur(c.hue(), c.saturation()), 1)

    effets = {e.get("name") for e in (getattr(fen, "_stacked_effects", None) or [])}
    effets.add(getattr(fen, "active_effect", None))
    effets = {e for e in effets if isinstance(e, str) and e}

    morceau, position = None, 0
    lecteur = getattr(fen, "player", None)
    if lecteur is not None:
        from PySide6.QtMultimedia import QMediaPlayer
        if lecteur.playbackState() == QMediaPlayer.PlayingState:
            url = lecteur.source()
            if url.isLocalFile():
                morceau = Path(url.toLocalFile()).stem or None
                position = lecteur.position()

    return {
        "allume": allume,
        "sortie": bool(getattr(getattr(fen, "dmx", None), "connected", False)),
        "couleurs": couleurs,
        "effets": effets,
        "morceau": morceau,
        "position": position,
        "live": bool(getattr(getattr(fen, "live_engine", None), "_running", False)),
        "projecteurs": len(projos),
        "telephones": _telephones(fen),
    }


class Compteur:
    """Additionne les relevés et les verse au fichier. Sans Qt : testable."""

    def __init__(self, uid=lambda: None, maintenant=datetime.now, mono=time.monotonic):
        self._uid, self._maintenant, self._mono = uid, maintenant, mono
        self._t = None
        self._t_ecrit = mono()
        self._en_attente = {}       # {année: delta pas encore écrit}
        self._effets = set()
        self._morceau, self._position = None, 0
        self._ecoute, self._compte = 0.0, False

    def tick(self, r: dict):
        t = self._mono()
        dt = 0.0 if self._t is None else t - self._t
        self._t = t
        if not 0 < dt <= DT_MAX_S:
            dt = 0.0

        quand = self._maintenant()
        soiree = soiree_de(quand)
        d = {}

        if r["allume"] and dt:
            s = {"lumiere_s": dt, "max_projecteurs": r["projecteurs"]}
            if r["sortie"]:
                s["sortie_s"] = dt
            if r["live"]:
                s["live_s"] = dt
            d["soirees"] = {soiree: s}
            d["heures"] = {str(quand.hour): dt}
            total = sum(r["couleurs"].values())
            d["couleurs"] = {c: dt * n / total for c, n in r["couleurs"].items()}

        if r.get("telephones"):
            d.setdefault("soirees", {}).setdefault(soiree, {})["max_telephones"] = r["telephones"]

        # Effets : durée à l'écran, et un lancement à chaque apparition.
        for e in r["effets"]:
            x = {"s": dt} if r["allume"] else {}
            if e not in self._effets:
                x["n"] = 1
            if x:
                d.setdefault("effets", {})[e] = x
        self._effets = set(r["effets"])

        self._suivre_morceau(r, dt, d)

        if d:
            annee = soiree[:4]
            _additionner_brut(self._en_attente.setdefault(annee, {}), d)
        if t - self._t_ecrit >= ECRITURE_S:
            self.ecrire()

    def _suivre_morceau(self, r, dt, d):
        m, pos = r["morceau"], r["position"]
        if m is None:
            return                  # pause : l'écoute reprend où elle en était
        # Autre morceau, ou le même reparti du début (boucle, relance).
        if m != self._morceau or (pos < 3000 and pos < self._position - 5000):
            self._ecoute, self._compte = 0.0, False
        self._morceau, self._position = m, pos
        self._ecoute += dt
        x = {"s": dt}
        if not self._compte and self._ecoute >= ECOUTE_S:
            self._compte = True
            x["n"] = 1
        d["morceaux"] = {m: x}

    def ecrire(self):
        """Verse ce qui attend. Un échec garde tout pour la fois suivante."""
        self._t_ecrit = self._mono()
        if not self._en_attente:
            return
        uid = self._uid()
        for annee in list(self._en_attente):
            if ajouter(annee, uid, self._en_attente[annee]):
                del self._en_attente[annee]


def _additionner_brut(base: dict, delta: dict):
    """Comme `_additionner`, sans arrondi : des pas d'une seconde s'y perdraient."""
    for k, v in delta.items():
        if isinstance(v, dict):
            _additionner_brut(base.setdefault(k, {}), v)
        elif k.startswith("max_"):
            base[k] = max(base.get(k, 0), v)
        else:
            base[k] = base.get(k, 0) + v


# ── Lecture pour l'écran « Ton année » ───────────────────────────────────────

def resume(annee, uid) -> dict:
    """Chiffres prêts à afficher. Une clé absente = écran à ne pas montrer."""
    d = lire(annee, uid)
    out = {}
    # Sortie DMX connectée exigée : préparer un show chez soi n'est pas une soirée.
    soirees = {j: s for j, s in (d.get("soirees") or {}).items()
               if s.get("sortie_s", 0) >= SOIREE_MIN_S}
    if soirees:
        out["soirees"] = len(soirees)
        jour = max(soirees, key=lambda j: soirees[j]["sortie_s"])
        out["plus_longue"] = {"date": jour, "s": soirees[jour]["sortie_s"]}
        mois = {}
        for j in soirees:
            _plus(mois, j[:7], 1)
        out["mois"] = mois
        out["projecteurs"] = max(s.get("max_projecteurs", 0) for s in soirees.values())
    light = [s["max_telephones"] for s in (d.get("soirees") or {}).values()
             if s.get("max_telephones")]
    if light:
        out["light"] = {"soirees": len(light), "pic": max(light)}
    total = sum(s.get("lumiere_s", 0) for s in (d.get("soirees") or {}).values())
    if total >= 3600:
        out["lumiere_s"] = total
        live = sum(s.get("live_s", 0) for s in d["soirees"].values())
        if live:
            out["live_s"] = live
        for cle in ("heures", "couleurs"):
            if d.get(cle):
                out[cle] = sorted(d[cle].items(), key=lambda kv: -kv[1])
    for cle in ("morceaux", "effets"):
        lances = [(nom, v["n"], v.get("s", 0)) for nom, v in (d.get(cle) or {}).items()
                  if v.get("n")]
        if lances:
            out[cle] = sorted(lances, key=lambda x: (-x[1], -x[2], x[0]))
    return out


# ── Branchement ──────────────────────────────────────────────────────────────

def demarrer(fen, app):
    """À appeler une fois la fenêtre affichée (main.py). Ne lève jamais.

    Pas dans `MainWindow.__init__` : les tests construisent la fenêtre et
    écriraient dans les vraies statistiques.
    """
    try:
        from PySide6.QtCore import QTimer
        import cloud_sync
        compteur = Compteur(uid=cloud_sync.account_uid)
        minuteur = QTimer(fen)
        erreurs = [0]

        def _tick():
            try:
                compteur.tick(releve(fen))
            except Exception as e:
                erreurs[0] += 1
                if erreurs[0] == 1:
                    print(f"[Année] relevé impossible : {e}")
                if erreurs[0] >= 10:
                    minuteur.stop()

        def _fin():
            try:
                minuteur.stop()
                compteur.ecrire()
            except Exception as e:
                print(f"[Année] {e}")

        minuteur.timeout.connect(_tick)
        minuteur.start(int(PAS_S * 1000))
        app.aboutToQuit.connect(_fin)
        return compteur
    except Exception as e:
        print(f"[Année] compteur désactivé : {e}")
        return None
