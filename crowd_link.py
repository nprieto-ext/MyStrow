"""crowd_link.py — MyStrow Light : les téléphones du public deviennent des projecteurs.

L'utilisateur ajoute dans son patch DMX la fixture « MyStrow Light · Téléphones du
public » (fabricant MyStrow Light, cf. builtin_fixtures.py), dans le groupe de son
choix, comme un PAR. Chaque MyStrow Light du patch est une ZONE de la salle : les
téléphones sont répartis équitablement entre les zones. On lit la couleur
EFFECTIVE de chaque fixture (`proj.color` : niveau, pads, effets, mémoires…) et
son strobe : le public suit son groupe comme n'importe quel projecteur. La
fixture est virtuelle : rien ne sort en DMX (artnet_dmx la saute).

Transport : WebSocket vers le relais (crowd/relay_server.py). Le relais horodate
chaque état et le rediffuse ; les téléphones l'appliquent tous à la même heure.

SHOW PRÉPARÉ (03/12/2026, pour des milliers de téléphones) : la lumière des
zones de chaque titre de la playlist en « Play Lumière » est CALCULÉE à l'avance
à partir de ses blocs, sans le jouer (light_compile.py : vrai moteur de MyStrow
sur des copies des projecteurs), en tâche de fond, par petites tranches. Résultat
= « bande » (25 images/s) gardée dans ~/.mystrow_light/bandes. À la session, les
bandes partent au relais, les téléphones les téléchargent, et pendant le titre
MyStrow n'envoie plus qu'un ordre « play » (position + heure serveur). Ce qui
diffère de la bande (AKAI, noir, pad, état manuel…) part en direct par-dessus
(o=1), puis « o0 ».

Textes de l'appli : i18n.py (clés up_*). Page des téléphones : crowd/phone.html,
dans la langue du téléphone de chaque spectateur.
"""
import base64
import hashlib
import json
import os
import socket
import threading
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal, Qt
from PySide6.QtGui import QImage, QPixmap, QColor, QFont
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel,
                               QPushButton, QWidget, QFrame, QProgressBar)

from i18n import tr

# Thème de la fenêtre MyStrow Light : cartes sombres, accents cyan (MyStrow) et jaune (Light / pass).
_STYLE_LIGHT = """
QDialog { background: #0e0e0e; }
QLabel { color: #e8e8e8; font-size: 13px; background: transparent; border: none; }
QLabel#titre { font-size: 22px; font-weight: 900; letter-spacing: 1px; color: #ffffff; }
QLabel#sous { color: #9a9a9a; font-size: 13px; }
QLabel#url { color: #6f6f6f; font-size: 11px; }
QLabel#petit { color: #a8a8a8; font-size: 12px; }
QLabel#compteur { font-size: 26px; font-weight: 900; color: #ffffff; }
QLabel#qr { background: #ffffff; border-radius: 12px; color: #999; }
QFrame#carte { background: #161616; border: 1px solid #262626; border-radius: 14px; }
QFrame#cartePass { background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #241f05, stop:1 #141414);
                   border: 1px solid #6b5a00; border-radius: 14px; }
QPushButton { background: #222; color: #e8e8e8; border: 1px solid #333; border-radius: 9px;
              padding: 8px 14px; font-size: 13px; }
QPushButton:hover { border-color: #00d4ff; }
QPushButton#primary { background: #00d4ff; color: #041014; border: none; font-size: 15px; font-weight: 800; }
QPushButton#primary:hover { background: #33ddff; }
QPushButton#pass { background: #ffd600; color: #111; border: none; font-weight: 800; }
QPushButton#pass:hover { background: #ffe14d; }
QPushButton#seg { padding: 6px 4px; font-size: 12px; font-weight: 700; }
QPushButton#seg:checked { background: #ffd600; color: #111; border: none; }
QSlider#jaugePass::groove:horizontal { height: 8px; border-radius: 4px; background: #2a2a2a; }
QSlider#jaugePass::sub-page:horizontal { border-radius: 4px; background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #22e5e5, stop:1 #ffd600); }
QSlider#jaugePass::handle:horizontal { width: 20px; height: 20px; margin: -7px 0; border-radius: 10px; background: #ffd600; border: 2px solid #111; }
QPushButton:disabled, QPushButton#primary:disabled { background: #161616; color: #4a4a4a; border: 1px solid #222; }
QProgressBar { background: #262626; border: none; border-radius: 4px; }
QProgressBar::chunk { background: #00d4ff; border-radius: 4px; }
QToolTip { background: #1e1e1e; color: #eee; border: 1px solid #444; }
"""

# Nom interne du groupe → lettre AKAI (même table que main_window.AKAI_GROUP_MAP),
# pour dire à l'utilisateur dans quels groupes sont ses MyStrow Light.
LETTRE_GROUPE = {"face": "A", "lat": "B", "contre": "C", "douche1": "D",
                 "douche2": "E", "douche3": "F", "groupe_g": "G", "groupe_h": "H"}
MYSTROW_UP_FABRICANT = "MyStrow Light"   # fixture du patch (builtin_fixtures.py)
MAX_ZONES_LIGHT = 3   # 27/11/2026 : 3 MyStrow Light au plus dans le patch (= 3 zones dans la salle)
# Ancien nom (« MyStrow Up », jusqu'au 27/11/2026) encore présent dans les patchs enregistrés.
MYSTROW_UP_FABRICANTS = (MYSTROW_UP_FABRICANT, "MyStrow Up")


def est_mystrow_up(proj) -> bool:
    """Projecteur « MyStrow Light » du patch (virtuel : téléphones du public)."""
    return getattr(proj, "manufacturer", "") in MYSTROW_UP_FABRICANTS


FPS = 25
# ── Show préparé ────────────────────────────────────────────────────────────
DOSSIER_BANDES = Path.home() / ".mystrow_light" / "bandes"
IMG_MS = 40                 # 25 images/s (même cadence que le relais / phone.html)
ECART_SEUIL = 70            # écart de couleur (0-255) au-delà duquel le direct passe par-dessus
ECART_TICKS = 3             # … pendant 3 images de suite (≈ 120 ms : évite les faux écarts aux coupes)
OV_PERIODE_S = 0.1          # corrections : 10 par seconde au plus
PLAY_RAPPEL_S = 3.0         # « play » renvoyé de temps en temps (arrivants, dérive)
PLAY_DERIVE_MS = 150        # au-delà, saut dans le titre → nouveau « play »
CALC_BUDGET_S = 0.008       # calcul des bandes : 8 ms par image de 40 ms au plus (le show passe d'abord)
NOIR = [0, 0, 0, 255, 0]
KEEPALIVE_S = 1.0
SERVEUR_PROD = "https://live.mystrow.fr"   # Hetzner CPX02 Helsinki (37.27.153.144)
URL_TICKET = "https://us-central1-mystrow-907be.cloudfunctions.net/up_ticket"
CAP_ESSAI, CAP_LICENCE = 1, 50   # essai = aperçu sur 1 téléphone (25/11/2026)   # rappel affiché ; c'est le SERVEUR qui fait foi


FICHIER_UP = Path.home() / ".mystrow_up.json"   # code du QR permanent (licence)


def titre_id(sequence: dict, ctx: str, zones_idx: list) -> str:
    """Identité d'un titre pour le show préparé : ses blocs + le contexte
    (patch, mémoires, effets perso : light_compile.contexte) + les zones.
    Un REC ou une mémoire modifiés → nouvel id → bande recalculée."""
    brut = json.dumps({"c": sequence.get("clips") or [], "x": ctx, "z": zones_idx},
                      sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha1(brut.encode("utf-8")).hexdigest()[:20]


class Bande:
    """Couleur des zones d'un titre, 25 images/s : [R, G, B, Strobe] par zone."""

    def __init__(self, nz: int, data: bytes):
        self.nz, self.data = nz, data
        # Clé = hash du CONTENU (le relais la sert en cache immuable).
        self.cle = hashlib.sha1(bytes([nz]) + data).hexdigest()[:16]

    @property
    def n(self) -> int:
        return len(self.data) // (self.nz * 4)

    def image(self, pos_ms: float) -> list:
        i = max(0, int(pos_ms // IMG_MS))
        if i >= self.n:
            return [list(NOIR) for _ in range(self.nz)]
        d, o = self.data, i * self.nz * 4
        return [[d[o + 4 * j], d[o + 4 * j + 1], d[o + 4 * j + 2], 255, d[o + 4 * j + 3]]
                for j in range(self.nz)]

    @staticmethod
    def fichier(tid: str) -> Path:
        return DOSSIER_BANDES / f"{tid}.json"

    def sauver(self, tid: str):
        DOSSIER_BANDES.mkdir(parents=True, exist_ok=True)
        tmp = self.fichier(tid).with_suffix(".tmp")
        tmp.write_text(json.dumps({"v": 1, "nz": self.nz,
                                   "d": base64.b64encode(self.data).decode()}), encoding="utf-8")
        tmp.replace(self.fichier(tid))

    @classmethod
    def charger(cls, tid: str):
        try:
            j = json.loads(cls.fichier(tid).read_text(encoding="utf-8"))
            b = cls(int(j["nz"]), base64.b64decode(j["d"]))
            return b if b.n else None
        except (OSError, ValueError, KeyError, TypeError):
            return None


def _ecart(live: list, ref: list) -> bool:
    if len(live) != len(ref):
        return True
    for a, b in zip(live, ref):
        if (a[4] >= 16) != (b[4] >= 16):
            return True
        k = a[3] / 255
        if any(abs(a[c] * k - b[c]) > ECART_SEUIL for c in range(3)):
            return True
    return False


def sid_fixe_memorise() -> str:
    try:
        return str(json.loads(FICHIER_UP.read_text(encoding="utf-8")).get("sid_fixe") or "")
    except (OSError, ValueError):
        return ""


def _memoriser_sid_fixe(sid: str):
    try:
        FICHIER_UP.write_text(json.dumps({"sid_fixe": sid}), encoding="utf-8")
    except OSError:
        pass


REFUS_COMPTE, REFUS_LICENCE, REFUS_RESEAU = "compte", "licence", "reseau"
_CLES_REFUS = {REFUS_COMPTE: "up_refus_compte", REFUS_LICENCE: "up_refus_licence",
               REFUS_RESEAU: "up_refus_reseau"}


def message_refus(refus: str) -> str:
    return tr(_CLES_REFUS.get(refus, "up_refus_reseau"))


# Pass événement (24 h) : état renvoyé par up_ticket,
# {"etat": "actif"|"dispo"|"", "fin": ts, "cap": 500|1000}.
# 01/12/2026 : 500 tél. 99 € TTC, 1000 tél. 299 € TTC (Payment Links Stripe).
PASS_ETAT: dict = {}
PASS_CAP = 500
PASS_OFFRES = (   # (téléphones, prix affiché, Payment Link)
    (500, "99 €", "https://buy.stripe.com/bJefZ90WxgbKeNq04k08g0h"),
    (1000, "299 €", "https://buy.stripe.com/bJe28j9t34t27kY18o08g0i"),
    # 03/12/2026 : grands pass, rendus possibles par le show préparé (light_compile).
    (2500, "499 €", "https://buy.stripe.com/28E00b6gR9NmeNq6sI08g0l"),
    (5000, "799 €", "https://buy.stripe.com/aFa14f5cN2kU0WA8AQ08g0m"),
    (10000, "1 290 €", "https://buy.stripe.com/dRmaEP8oZ2kUaxaeZe08g0n"),
)
PASS_MAX = PASS_OFFRES[-1][0]
URL_PASS = PASS_OFFRES[0][2]
URL_PASS_SHOP = "https://mystrow.fr/shop#pass-light"


URL_LICENCES = "https://mystrow.fr/shop#formules"
CONTACT_PASS = "nicolas@mystrow.fr"

# Jauge « combien de téléphones ? » : échelle log 20 → 15 000, comme pass-jauge.js du site.
_JAUGE_MIN, _JAUGE_MAX = math.log(20), math.log(15000)


def jauge_n2v(n: int) -> int:
    return round((math.log(max(20, n)) - _JAUGE_MIN) / (_JAUGE_MAX - _JAUGE_MIN) * 1000)


def jauge_v2n(v: int) -> int:
    n = math.exp(_JAUGE_MIN + v / 1000 * (_JAUGE_MAX - _JAUGE_MIN))
    pas = 5 if n < 100 else 10 if n < 1000 else 50 if n < 5000 else 100
    return max(20, int(round(n / pas) * pas))


def pass_pour(n: int):
    """Plus petit pass qui couvre n téléphones ; None si n ≤ licence ou > plus gros pass."""
    if n <= CAP_LICENCE or n > PASS_MAX:
        return None
    return next(o for o in PASS_OFFRES if o[0] >= n)


def nb(n: int) -> str:
    """10000 → « 10 000 » (espace fine insécable)."""
    return f"{int(n):,}".replace(",", " ")


def pass_cap() -> int:
    """Plafond du pass acheté (prêt ou actif), sinon 0."""
    if PASS_ETAT.get("etat") not in ("dispo", "actif"):
        return 0
    return int(PASS_ETAT.get("cap") or PASS_CAP)


def url_achat_pass(n: int = PASS_CAP) -> str:
    """Lien d'achat du pass de n téléphones, rattaché au compte connecté (client_reference_id = uid)."""
    lien = next((u for c, _, u in PASS_OFFRES if c == n), URL_PASS)
    if not lien:
        return URL_PASS_SHOP
    try:
        import license_manager as lm
        compte = lm._load_account(lm.get_machine_id()) or {}
    except Exception:
        compte = {}
    params = {}
    if compte.get("uid"):
        params["client_reference_id"] = compte["uid"]
    if compte.get("email"):
        params["prefilled_email"] = compte["email"]
    return lien + ("?" + urllib.parse.urlencode(params) if params else "")


def obtenir_ticket(demarrage: bool = False) -> tuple[str, int, str]:
    """Ticket signé par la Cloud Function up_ticket (licence vérifiée dans
    Firestore) → (ticket, plafond, refus). Licence payée → 50 + code du QR
    PERMANENT (mémorisé pour télécharger le QR sans session ni réseau) ;
    compte en essai → 1 (aperçu). Sans compte, essai expiré ou erreur : pas de ticket,
    et le relais refuse toute session sans ticket. `refus` dit pourquoi."""
    try:
        import firebase_client as fc
        import license_manager as lm
        compte = lm._load_account(lm.get_machine_id()) or {}
        if not compte.get("refresh_token"):
            _memoriser_sid_fixe("")
            return "", 0, REFUS_COMPTE
        jeton = fc.refresh_id_token(compte["refresh_token"])["id_token"]
        # Jeton dans le corps : l'en-tête Authorization n'arrive pas intact à la
        # fonction (Cloud Run), comme pour create_portal_session.
        # « demarrage » : vrai lancement de session → un pass événement non
        # entamé démarre ses 24 h ; jamais à la simple ouverture de la fenêtre.
        req = urllib.request.Request(URL_TICKET, method="POST",
                                     data=json.dumps({"id_token": jeton, "demarrage": demarrage}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            rep = json.loads(r.read().decode())
        _memoriser_sid_fixe(str(rep.get("sid") or ""))
        PASS_ETAT.clear()
        PASS_ETAT.update(rep.get("pass") or {})
        return rep.get("ticket", ""), int(rep.get("cap", CAP_ESSAI)), ""
    except urllib.error.HTTPError as e:
        print(f"[Up] ticket refusé (HTTP {e.code})")
        if e.code == 403:
            _memoriser_sid_fixe("")
            return "", 0, REFUS_LICENCE
        return "", 0, REFUS_COMPTE if e.code == 401 else REFUS_RESEAU
    except Exception as e:
        print(f"[Up] ticket non obtenu ({e})")
        return "", 0, REFUS_RESEAU


def droit_refuse(window) -> str:
    """Message si la licence interdit MyStrow Light (essai ou licence expirés),
    sinon "". Contrôle côté PC ; le serveur, lui, refuse toute session sans ticket."""
    try:
        from license_manager import LicenseState
        etat = getattr(getattr(window, "_license", None), "state", None)
        if etat in (LicenseState.TRIAL_EXPIRED, LicenseState.LICENSE_EXPIRED,
                    LicenseState.INVALID, LicenseState.NOT_ACTIVATED,
                    LicenseState.FRAUD_CLOCK):
            return tr("up_droit")
    except Exception:
        pass
    return ""


def ip_locale() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def qr_image(texte: str, taille: int) -> QImage:
    """QR code dessiné depuis la matrice (pas besoin de Pillow), logo MyStrow
    au centre. Correction d'erreur H (30 %) : le logo masque ~5 % des modules,
    le QR reste lisible même abîmé ou filmé de loin."""
    import qrcode
    q = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_H)
    q.add_data(texte)
    q.make(fit=True)
    m = q.get_matrix()
    n = len(m)
    petit = QImage(n, n, QImage.Format_RGB32)
    noir, blanc = QColor(0, 0, 0).rgb(), QColor(255, 255, 255).rgb()
    for y, ligne in enumerate(m):
        for x, v in enumerate(ligne):
            petit.setPixel(x, y, noir if v else blanc)
    # Taille multiple du nombre de modules : des carrés nets, sans flou.
    cote = max(n, (taille // n) * n)
    img = petit.scaled(cote, cote, Qt.KeepAspectRatio, Qt.FastTransformation)

    try:
        from core import resource_path
        logo = QImage(resource_path("logo.png"))
    except Exception:
        logo = QImage()
    if not logo.isNull():
        from PySide6.QtGui import QPainter
        from PySide6.QtCore import QRectF
        cl = int(cote * 0.22)                   # cadre blanc ≈ 22 % du QR
        x0 = y0 = (cote - cl) / 2
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255))
        p.drawRoundedRect(QRectF(x0, y0, cl, cl), cl * 0.18, cl * 0.18)
        marge = cl * 0.10
        p.drawImage(QRectF(x0 + marge, y0 + marge, cl - 2 * marge, cl - 2 * marge), logo)
        p.end()
    return img


def qr_pixmap(texte: str, taille: int) -> QPixmap:
    return QPixmap.fromImage(qr_image(texte, taille))


class CrowdLink(QObject):
    session_prete = Signal(str)        # sid
    qr_connu = Signal()                # code du QR permanent récupéré
    refuse = Signal(str)               # session impossible (message)
    compte = Signal(int, int)          # connectés, plafond
    statut = Signal(str)
    bandes_maj = Signal()              # un titre du show préparé vient d'être calculé
    _ticket_recu = Signal(int, str, int, str)   # gen, ticket, plafond, refus (depuis le fil)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        # Pas modifiable par l'utilisateur. Tests en local seulement :
        # variable d'environnement MYSTROW_UP_SERVEUR=http://<ip du PC>:8765
        self.serveur = os.environ.get("MYSTROW_UP_SERVEUR", "").strip() or SERVEUR_PROD
        self.sid = ""
        self._ctok = ""        # jeton pour reprendre la session après une coupure
        self.cap = CAP_ESSAI
        self.qr_auto = True      # QR plein écran à la session prête (sauf fenêtre Light ouverte)
        self.refus = ""        # "" = inconnu ou OK ; sinon REFUS_COMPTE / LICENCE / RESEAU
        self._gen = 0          # n° de la session en cours (signaux des anciennes ignorés)
        self.refuse.connect(self._sur_refus)
        self._fenetre_qr = None
        self._n_journal = 0
        self._dernier_statut = ""
        self.session_prete.connect(self._sur_session)
        self.compte.connect(self._sur_compte)
        self.statut.connect(self._sur_statut)
        self._ws = None        # QWebSocket de la session en cours
        self._ticket = ""
        self._essais = 0
        self._ticket_recu.connect(self._sur_ticket)
        self._actif = False
        self._dernier = None
        self._dernier_envoi = 0.0
        # Show préparé
        from core import MediaClock
        self._horloge = MediaClock()   # position lissée du média (comme la restitution REC)
        self._bandes = {}              # titre_id → Bande | None (cache des fichiers)
        self._ctx, self._ctx_t = "", -1e9   # light_compile.contexte, relu toutes les 2 s
        self._tids = {}                # ligne → (instant, titre_id) : pas de hash à chaque image
        self._calc = None              # (titre_id, nb zones, générateur) en cours
        self._calc_t = 0.0
        self._echecs = set()           # titres dont le calcul a échoué (pas de nouvel essai en boucle)
        self._acquittees = set()       # clés de bandes que le relais a bien reçues
        self._offset_srv = 0.0         # horloge du relais - la nôtre (ms)
        self._meilleur_rtt = 1e9
        self._pings, self._ping_t = 0, 0.0
        self._play_cle, self._play_pos, self._play_t = "", 0.0, 0.0
        self._ov, self._ov_t, self._n_ecart, self._n_ok = False, 0.0, 0, 0
        # Le timer tourne TOUT LE TEMPS : il enregistre les titres même sans
        # session (répétition à la maison), et n'envoie que si une session vit.
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)   # Coarse = 47 ms sous Windows → images perdues
        self._timer.setInterval(int(1000 / FPS))
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    # ── Config ──────────────────────────────────────────────────────────────
    def to_config(self) -> dict:
        return {}

    def from_config(self, cfg: dict):
        pass

    def url_public(self) -> str:
        return f"{self.serveur.rstrip('/')}/live/{self.sid}" if self.sid else ""

    def url_qr(self) -> str:
        """QR à montrer / télécharger : celui de la session en cours, sinon le
        QR PERMANENT de la licence (connu même sans session)."""
        sid = self.sid or sid_fixe_memorise()
        return f"{self.serveur.rstrip('/')}/live/{sid}" if sid else ""

    def qr_permanent(self) -> bool:
        fixe = sid_fixe_memorise()
        return bool(fixe) and (not self.sid or self.sid == fixe)

    @property
    def actif(self) -> bool:
        return self._actif

    telephones = 0                   # connectés en ce moment (dernier compte reçu)

    # ── Zones = fixtures « MyStrow Light » du patch ────────────────────────────
    def fixtures_up(self) -> list:
        return [p for p in (getattr(self.window, "projectors", []) or []) if est_mystrow_up(p)]

    def groupes_up(self) -> str:
        """« G » ou « A, G » : groupes qui contiennent des MyStrow Light."""
        vus = []
        for p in self.fixtures_up():
            g = LETTRE_GROUPE.get(getattr(p, "group", ""), str(getattr(p, "group", "?")))
            if g not in vus:
                vus.append(g)
        return ", ".join(vus)

    def zones(self) -> list:
        out = []
        for p in self.fixtures_up():
            if getattr(p, "muted", False):
                out.append([0, 0, 0, 255, 0])
            else:
                c = p.color
                out.append([c.red(), c.green(), c.blue(), 255, self._strobe(p)])
        return out[:MAX_ZONES_LIGHT]

    @staticmethod
    def _strobe(p) -> int:
        """Valeur du canal Strobe (0 = pas de strobe, 16-250 = lent → rapide),
        calculée comme artnet_dmx. Le « strobe simple » ne touche PAS à la
        couleur : il passe par ce canal, que le projecteur exécute lui-même.
        Le téléphone fait pareil (clignotement local calé sur l'horloge du
        serveur)."""
        spd = getattr(p, "strobe_speed", 0) or 0
        if spd > 0:
            return int(16 + (min(100, spd) / 100.0) * (250 - 16))
        if getattr(p, "dmx_mode", "") == "Strobe":
            return 100            # même valeur par défaut que la sortie DMX
        return 0

    def _tick(self):
        try:
            self._tick_interne()
        except Exception as e:      # jamais d'exception dans un slot Qt (crash en plein show)
            print(f"[MyStrow Light] tick : {e}")

    def _tick_interne(self):
        z = self.zones()
        lec = self._lecture() if z else None
        bande, pos = None, 0.0
        if lec is not None:
            row, sequence, brut, joue = lec
            if joue:
                pos = self._horloge.update(brut)
                bande = self._bande(self._titre_id_ligne(row, sequence))
            else:
                self._horloge.reset()
        else:
            self._horloge.reset()
        if z:
            self._calculer(lec[0] if lec else None)
        if not self._actif:
            return
        self._ping()
        if (bande is not None and self.sid and bande.cle in self._acquittees
                and bande.nz == len(z)):
            self._jouer_bande(bande, pos, z)
            return
        self._sortir_bande()
        z = z or [list(NOIR)]
        t = time.monotonic()
        if z == self._dernier and t - self._dernier_envoi < KEEPALIVE_S:
            return
        self._dernier, self._dernier_envoi = z, t
        self._poster({"t": "s", "z": z})

    # ── Show préparé : lecture REC en cours ────────────────────────────────
    def _lecture(self):
        """(ligne, séquence, position brute ms, en lecture ?) du titre REC
        Lumière en cours de restitution, sinon None."""
        seq = getattr(self.window, "seq", None)
        row = getattr(seq, "timeline_playback_row", None) if seq is not None else None
        if row is None or row != getattr(seq, "current_row", -1):
            return None
        sequence = (getattr(seq, "sequences", None) or {}).get(row)
        if not sequence or not sequence.get("clips"):
            return None
        if getattr(seq, "tempo_running", False):
            return row, sequence, float(seq.tempo_elapsed), not getattr(seq, "tempo_paused", False)
        from PySide6.QtMultimedia import QMediaPlayer
        joue = seq.player_ui.player.playbackState() == QMediaPlayer.PlayingState
        return row, sequence, float(seq._media_light_time()), joue

    def _bande(self, tid: str):
        if tid not in self._bandes:
            self._bandes[tid] = Bande.charger(tid)
        return self._bandes[tid]

    # ── Show préparé : calcul des bandes ────────────────────────────────────
    def zones_idx(self) -> list:
        ps = getattr(self.window, "projectors", []) or []
        return [i for i, p in enumerate(ps) if est_mystrow_up(p)][:MAX_ZONES_LIGHT]

    def _contexte(self) -> str:
        t = time.monotonic()
        if t - self._ctx_t > 2.0:
            self._ctx_t = t
            try:
                from light_compile import contexte
                ctx = contexte(self.window)
            except Exception as e:
                print(f"[MyStrow Light] contexte : {e}")
                ctx = self._ctx
            if ctx != self._ctx:
                self._ctx, self._tids = ctx, {}
        return self._ctx

    def _titre_id_ligne(self, row, sequence) -> str:
        """titre_id d'une ligne de la playlist, recalculé au plus 1 fois/s."""
        t = time.monotonic()
        ctx = self._contexte()
        vu = self._tids.get(row)
        if vu is not None and t - vu[0] < 1.0:
            return vu[1]
        tid = titre_id(sequence, ctx, self.zones_idx())
        self._tids[row] = (t, tid)
        return tid

    def _lignes_rec(self) -> list:
        seq = getattr(self.window, "seq", None)
        items = (getattr(seq, "sequences", None) or {}).items()
        return sorted(((r, sq) for r, sq in items if isinstance(sq, dict) and sq.get("clips")),
                      key=lambda kv: kv[0] if isinstance(kv[0], int) else 0)

    def titres_playlist(self) -> list:
        """titre_id des titres de la playlist qui ont un REC (show préparé)."""
        out = []
        for row, sq in self._lignes_rec():
            tid = self._titre_id_ligne(row, sq)
            if tid not in out:
                out.append(tid)
        return out

    def etat_prepare(self) -> tuple:
        """(titres prêts, titres REC dans la playlist)."""
        if not self.zones_idx():
            return 0, 0
        tids = self.titres_playlist()
        return sum(1 for t in tids if self._bande(t) is not None), len(tids)

    def _calculer(self, row_en_cours):
        """Avance le calcul des bandes manquantes, par tranches de CALC_BUDGET_S.
        Priorité : le titre en cours, puis ceux qui suivent dans la playlist."""
        t0 = time.monotonic()
        if self._calc is None:
            if t0 - self._calc_t < 1.0:
                return
            self._calc_t = t0
            lignes = self._lignes_rec()
            if row_en_cours is not None:
                lignes.sort(key=lambda kv: (0 if kv[0] == row_en_cours else
                                            1 if isinstance(kv[0], int) and kv[0] > row_en_cours else 2,
                                            kv[0] if isinstance(kv[0], int) else 0))
            zi = self.zones_idx()
            for row, sq in lignes:
                tid = self._titre_id_ligne(row, sq)
                if tid not in self._echecs and self._bande(tid) is None:
                    from light_compile import compiler
                    self._calc = (tid, len(zi), compiler(self.window, sq, zi, self._strobe))
                    break
            if self._calc is None:
                return
        tid, nz, gen = self._calc
        try:
            while time.monotonic() - t0 < CALC_BUDGET_S:
                res = next(gen)
                if res is not None:
                    break
            else:
                return
        except Exception as e:
            print(f"[MyStrow Light] bande non calculée : {e}")
            res = b""
        self._calc = None
        if not res:
            self._echecs.add(tid)
            return
        bande = Bande(nz, res)
        try:
            bande.sauver(tid)
        except OSError as e:
            print(f"[MyStrow Light] bande non sauvée : {e}")
        self._bandes[tid] = bande
        self.bandes_maj.emit()
        if self._actif:
            self._envoyer_bandes()

    def _envoyer_bandes(self):
        """Bandes des titres de la playlist → relais (ignorées s'il les a déjà)."""
        for tid in self.titres_playlist():
            b = self._bande(tid)
            if b is not None and b.cle not in self._acquittees:
                self._poster({"t": "seq", "k": b.cle, "nz": b.nz,
                              "d": base64.b64encode(b.data).decode()})

    def _srv_ms(self) -> float:
        return time.time() * 1000 + self._offset_srv

    def _ping(self):
        """Synchro d'horloge avec le relais : 5 pings rapprochés, puis 1 / 5 s."""
        t = time.monotonic()
        if t - self._ping_t < (0.3 if self._pings < 5 else 5.0):
            return
        self._ping_t, self._pings = t, self._pings + 1
        self._poster({"t": "p", "c": int(time.time() * 1000)})

    def _jouer_bande(self, bande, pos: float, z: list):
        t = time.monotonic()
        if self._play_cle != bande.cle:
            self._ov, self._n_ecart, self._n_ok = False, 0, 0
            attendu = None
        else:
            attendu = self._play_pos + (t - self._play_t) * 1000
        if attendu is None or abs(pos - attendu) > PLAY_DERIVE_MS or t - self._play_t > PLAY_RAPPEL_S:
            self._poster({"t": "play", "k": bande.cle, "pos": int(pos), "ts": int(self._srv_ms())})
            self._play_cle, self._play_pos, self._play_t = bande.cle, pos, t
        # Corrections : le direct (AKAI, noir, pad…) passe par-dessus la bande.
        if _ecart(z, bande.image(pos)):
            self._n_ecart, self._n_ok = self._n_ecart + 1, 0
        else:
            self._n_ok, self._n_ecart = self._n_ok + 1, 0
        if self._n_ecart >= ECART_TICKS:
            if t - self._ov_t >= OV_PERIODE_S:
                self._poster({"t": "s", "z": z, "o": 1})
                self._ov, self._ov_t = True, t
        elif self._ov and self._n_ok >= ECART_TICKS:
            self._poster({"t": "o0"})
            self._ov = False

    def _sortir_bande(self):
        """Plus de titre préparé en cours : retour au direct."""
        if self._play_cle:
            self._poster({"t": "play", "k": ""})
            self._play_cle, self._ov = "", False
            self._dernier = None          # renvoie l'état direct tout de suite

    def _poster(self, msg: dict):
        from PySide6.QtNetwork import QAbstractSocket
        ws = self._ws
        if ws is not None and ws.state() == QAbstractSocket.ConnectedState:
            ws.sendTextMessage(json.dumps(msg, separators=(",", ":")))

    # ── Journal de MyStrow ──────────────────────────────────────────────────
    def _journal(self, texte: str, niveau: str = "info"):
        log = getattr(self.window, "_log_message", None)
        if log:
            try:
                log(f"📱 MyStrow Light : {texte}", niveau)
            except Exception:
                pass

    def _liens_journal(self) -> str:
        """Liens cliquables du journal (cf. MessageLogWidget.add_action)."""
        log = getattr(self.window, "_msg_log", None)
        if log is None or not hasattr(log, "add_action"):
            return ""
        log.add_action("up-stop", self.stop)
        log.add_action("up-qr", self.ouvrir_qr)
        lien = 'color:#00d4ff;text-decoration:underline'
        return (f' — <a href="mystrow:up-stop" style="{lien}">{tr("up_lien_stop")}</a>'
                f' · <a href="mystrow:up-qr" style="{lien}">{tr("up_lien_qr")}</a>')

    def _sur_session(self, sid: str):
        self._journal(tr("up_session_prete", cap=self.cap, url=self.url_public())
                      + self._liens_journal(), "success")
        # Fenêtre MyStrow Light ouverte : elle montre déjà le QR et le compteur,
        # on ne la recouvre pas (le QR en grand reste à un clic).
        if self.qr_auto:
            self.ouvrir_qr()

    def _sur_compte(self, n: int, cap: int):
        self.telephones = n          # lu par annee_stats
        # Pas une ligne par téléphone : le premier, puis chaque dizaine, puis « complet ».
        if n > self._n_journal and (n == 1 or n % 10 == 0 or n >= cap):
            texte = tr("up_complet", n=n, cap=cap) if n >= cap else tr("up_connectes", n=n)
            self._journal(texte + self._liens_journal(), "info")
            self._n_journal = n
        elif n < self._n_journal:
            self._n_journal = n - n % 10

    def _sur_refus(self, message: str):
        """Le fil réseau n'a pas eu de ticket : on arrête tout et on explique."""
        self._actif = False
        self.sid = ""
        log = getattr(self.window, "_msg_log", None)
        lien = ""
        if log is not None and hasattr(log, "add_action"):
            if self.refus == REFUS_COMPTE and hasattr(self.window, "_open_activation_dialog"):
                log.add_action("up-compte", self.window._open_activation_dialog)
                lien = f' — <a href="mystrow:up-compte" style="color:#00d4ff">{tr("up_lien_compte")}</a>'
            elif self.refus == REFUS_LICENCE and hasattr(self.window, "_open_purchase_dialog"):
                log.add_action("up-plan", self.window._open_purchase_dialog)
                lien = f' — <a href="mystrow:up-plan" style="color:#00d4ff">{tr("up_lien_plan")}</a>'
        self._journal(message + lien, "error")
        self.statut.emit(message)

    def _sur_statut(self, texte: str):
        self._dernier_statut = texte

    def _statut_erreur(self, texte: str):
        """Statut d'erreur réseau : aussi dans le journal (une fois de suite)."""
        if texte != self._dernier_statut:
            self._journal(texte, "error")
        self.statut.emit(texte)

    def precharger_qr(self):
        """Récupère (en tâche de fond) le code du QR permanent de la licence,
        pour pouvoir le télécharger avant toute session."""
        def fil():
            _, _, self.refus = obtenir_ticket()
            self.qr_connu.emit()
        threading.Thread(target=fil, name="crowd-qr", daemon=True).start()

    # ── Fenêtre QR (appartient à la liaison : survit au dialogue de réglage) ─
    def ouvrir_qr(self):
        url = self.url_qr()
        if not url:
            return
        if self._fenetre_qr is None or self._fenetre_qr.url != url:
            if self._fenetre_qr is not None:
                self._fenetre_qr.close()
            self._fenetre_qr = QrPleinEcran(url)
        self._fenetre_qr.show()
        self._fenetre_qr.raise_()
        self._fenetre_qr.activateWindow()

    # ── Démarrage / arrêt ───────────────────────────────────────────────────
    def start(self):
        if self._actif:
            return
        self._gen += 1                      # les signaux d'une ancienne session sont ignorés
        self._fermer_ws()
        self._actif = True
        self._n_journal = 0
        self._essais = 0
        self._journal(tr("up_demarrage"))
        self.statut.emit(tr("up_verif_licence"))
        gen = self._gen
        # Seule la demande de ticket (HTTP bloquant) part dans un fil ; tout le
        # reste (WebSocket) vit dans la boucle Qt : QtWebSockets est livré avec
        # PySide6, aucune dépendance en plus (la lib « websockets » manquait
        # dans le Python de MyStrow → ModuleNotFoundError).
        threading.Thread(target=lambda: self._ticket_recu.emit(gen, *obtenir_ticket(demarrage=True)),
                         name="crowd-ticket", daemon=True).start()
        # Filet : si rien n'est prêt au bout de 20 s, on le dit au lieu de rester muet.
        QTimer.singleShot(20000, lambda: self._verifier_demarrage(gen))

    def _verifier_demarrage(self, gen: int):
        if self._actif and gen == self._gen and not self.sid:
            self._journal(tr("up_pas_prete", why=self._dernier_statut or tr("up_aucune_reponse"))
                          + self._liens_journal(),
                          "error")

    def stop(self, terminer=True):
        if not self._actif:
            return
        if terminer:
            self._poster({"t": "stop"})
        ws = self._ws
        self._ws = None
        self._gen += 1                      # plus aucune reconnexion pour cette session
        if ws is not None:
            QTimer.singleShot(300, ws.close)    # laisse partir le « stop »
            QTimer.singleShot(2000, ws.deleteLater)
        self._actif = False
        self.sid = ""
        if self._fenetre_qr is not None:
            self._fenetre_qr.close()
            self._fenetre_qr = None
        self.statut.emit(tr("up_terminee_statut"))
        self._journal(tr("up_terminee"))

    def _vivante(self, gen: int) -> bool:
        """Cette session est-elle encore celle en cours ?"""
        return self._actif and gen == self._gen

    def _sur_ticket(self, gen: int, ticket: str, cap: int, refus: str):
        if not self._vivante(gen):
            return
        self.refus = refus
        if not ticket:
            # Pas de compte / essai expiré / pas de réseau : le relais refuserait.
            self.refuse.emit(message_refus(refus))
            return
        self._ticket, self.cap = ticket, cap
        self.statut.emit(tr("up_cap_licence", cap=cap) if cap > CAP_ESSAI
                         else tr("up_cap_essai", cap=cap, lic=CAP_LICENCE))
        self._connecter(gen)

    def _connecter(self, gen: int):
        if not self._vivante(gen):
            return
        from PySide6.QtWebSockets import QWebSocket
        from PySide6.QtCore import QUrl
        base = self.serveur.rstrip("/").replace("https://", "wss://").replace("http://", "ws://")
        params = {"ticket": self._ticket}
        if self.sid:
            params["sid"], params["ctok"] = self.sid, self._ctok
        self._fermer_ws()
        ws = QWebSocket()
        ws.textMessageReceived.connect(lambda m, g=gen: self._sur_message(g, m))
        ws.connected.connect(lambda g=gen: self._sur_connecte(g))
        ws.disconnected.connect(lambda g=gen, w=ws: self._sur_deconnecte(g, w))
        self._ws = ws
        ws.open(QUrl(f"{base}/ws/ctl?{urllib.parse.urlencode(params)}"))

    def _fermer_ws(self):
        ws, self._ws = self._ws, None
        if ws is not None:
            ws.abort()
            ws.deleteLater()

    def _sur_connecte(self, gen: int):
        if self._vivante(gen):
            self._essais = 0
            self._dernier = None            # renvoie l'état complet tout de suite
            self._acquittees = set()
            self._play_cle, self._ov = "", False
            self._meilleur_rtt, self._pings, self._ping_t = 1e9, 0, 0.0
            self.statut.emit(tr("up_connecte_srv"))
            self._envoyer_bandes()

    def _sur_deconnecte(self, gen: int, ws):
        if not self._vivante(gen) or ws is not self._ws:
            return
        raison = ws.errorString() or tr("up_connexion_fermee")
        self._essais += 1
        if "403" in raison:
            self.refus = REFUS_LICENCE
            self.refuse.emit(message_refus(REFUS_LICENCE))
            return
        if "429" in raison:
            self._statut_erreur(tr("up_trop_sessions"))
        else:
            self._statut_erreur(tr("up_injoignable", why=raison))
        delai = int(min(10, 0.5 * 2 ** self._essais) * 1000)
        QTimer.singleShot(delai, lambda: self._connecter(gen))

    def _sur_message(self, gen: int, brut: str):
        if not self._vivante(gen):
            return            # message d'une session déjà remplacée
        try:
            m = json.loads(brut)
        except ValueError:
            return
        if m.get("t") == "session":
            nouveau = m["sid"] != self.sid
            self.sid = m["sid"]
            self._ctok = m.get("ctok", "")
            if nouveau:
                self.session_prete.emit(self.sid)
        elif m.get("t") == "n":
            self.compte.emit(int(m.get("n", 0)), int(m.get("cap", 0)))
        elif m.get("t") == "seq_ok":
            self._acquittees.add(str(m.get("k") or ""))
        elif m.get("t") == "p":
            # Synchro d'horloge : on garde l'échange au plus court aller-retour.
            maintenant = time.time() * 1000
            try:
                rtt = maintenant - float(m.get("c"))
                srv = float(m.get("s"))
            except (TypeError, ValueError):
                return
            if 0 <= rtt and (rtt <= self._meilleur_rtt * 1.2 or rtt < 60):
                self._meilleur_rtt = min(self._meilleur_rtt, rtt)
                self._offset_srv = srv + rtt / 2 - maintenant


class QrPleinEcran(QWidget):
    """QR géant à glisser sur l'écran de la salle (Échap ou double-clic pour fermer)."""

    def __init__(self, url: str):
        super().__init__(None, Qt.Window)
        self.url = url
        self.setWindowTitle(tr("up_qr_titre_fen"))
        self.setStyleSheet("background:#000;color:#fff")
        lay = QVBoxLayout(self)
        titre = QLabel(tr("up_qr_titre"), alignment=Qt.AlignCenter)
        titre.setWordWrap(True)
        f = QFont(); f.setPointSize(26); f.setBold(True)
        titre.setFont(f)
        self.qr = QLabel(alignment=Qt.AlignCenter)
        aide = QLabel(tr("up_qr_aide"), alignment=Qt.AlignCenter)
        aide.setStyleSheet("color:#555;font-size:12px")
        lay.addWidget(titre)
        lay.addWidget(self.qr, 1)
        lay.addWidget(aide)
        self._cote = 0
        self.resize(800, 860)

    def resizeEvent(self, e):
        cote = max(200, min(self.width(), self.height() - 200))
        if abs(cote - self._cote) > 8:          # pas de recalcul à chaque pixel
            self._cote = cote
            self.qr.setPixmap(qr_pixmap(self.url, cote))
        super().resizeEvent(e)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.close()
        elif e.key() == Qt.Key_F11:
            self.showNormal() if self.isFullScreen() else self.showFullScreen()

    def mouseDoubleClickEvent(self, e):
        self.showNormal() if self.isFullScreen() else self.showFullScreen()


class CrowdDialog(QDialog):
    def __init__(self, window, link: CrowdLink):
        super().__init__(window)
        self.link = link
        self.setWindowTitle(tr("up_dlg_titre"))
        # Mise en page « carte » (27/11/2026) : en-tête, QR à gauche, zones /
        # public / pass à droite, grand bouton en bas. Largeur fixe et hauteur
        # compacte : l'ancienne colonne unique dépassait la hauteur que Windows
        # accorde aux fenêtres (adjustSize = 2/3 de l'écran) → QR et textes se
        # chevauchaient, surtout sur les petits écrans.
        self.setFixedWidth(820)
        self.setStyleSheet(_STYLE_LIGHT)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 20)
        lay.setSpacing(14)

        # ── En-tête : logo, titre, sous-titre ─────────────────────────────
        tete = QHBoxLayout()
        tete.setSpacing(14)
        logo = QLabel()
        _lp = Path(__file__).with_name("logo.png")
        if _lp.exists():
            logo.setPixmap(QPixmap(str(_lp)).scaled(46, 46, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        tete.addWidget(logo)
        titres = QVBoxLayout()
        titres.setSpacing(2)
        titre = QLabel('MYSTROW <span style="background:#ffd600;color:#0b0b0b;padding:0 6px;'
                       'border-radius:4px">&nbsp;LIGHT&nbsp;</span>')
        titre.setObjectName("titre")
        titre.setTextFormat(Qt.RichText)
        sous = QLabel(tr("up_sous_titre"))
        sous.setObjectName("sous")
        sous.setToolTip(tr("up_intro"))
        titres.addWidget(titre)
        titres.addWidget(sous)
        tete.addLayout(titres, 1)
        lay.addLayout(tete)

        corps = QHBoxLayout()
        corps.setSpacing(16)

        # ── Colonne gauche : le QR ────────────────────────────────────────
        gauche = QFrame()
        gauche.setObjectName("carte")
        gl = QVBoxLayout(gauche)
        gl.setContentsMargins(16, 16, 16, 14)
        gl.setSpacing(8)
        self.qr = QLabel(alignment=Qt.AlignCenter)
        self.qr.setFixedSize(236, 236)
        self.qr.setObjectName("qr")
        gl.addWidget(self.qr, 0, Qt.AlignHCenter)
        self.url = QLabel(alignment=Qt.AlignCenter)
        self.url.setObjectName("url")
        self.url.setTextInteractionFlags(Qt.TextSelectableByMouse)
        gl.addWidget(self.url)
        self.info_qr = QLabel(alignment=Qt.AlignCenter)
        self.info_qr.setObjectName("petit")
        self.info_qr.setWordWrap(True)
        gl.addWidget(self.info_qr)
        gl.addStretch(1)
        bq = QHBoxLayout()
        self.btn_qr = QPushButton(tr("up_btn_qr"))
        self.btn_qr.clicked.connect(self._qr_grand)
        self.btn_png = QPushButton(tr("up_btn_png"))
        self.btn_png.clicked.connect(self._telecharger)
        bq.addWidget(self.btn_qr)
        bq.addWidget(self.btn_png)
        gl.addLayout(bq)
        gauche.setFixedWidth(300)
        corps.addWidget(gauche)

        # ── Colonne droite : zones, public, pass ──────────────────────────
        droite = QVBoxLayout()
        droite.setSpacing(12)

        cz = QFrame()
        cz.setObjectName("carte")
        zl = QVBoxLayout(cz)
        zl.setContentsMargins(16, 12, 16, 12)
        zl.setSpacing(8)
        zt = QHBoxLayout()
        zt.addWidget(self._rubrique(tr("up_rub_zones")))
        zt.addStretch(1)
        self.pastilles = []
        for _ in range(MAX_ZONES_LIGHT):
            pz = QLabel()
            pz.setFixedSize(16, 16)
            self.pastilles.append(pz)
            zt.addWidget(pz)
        zl.addLayout(zt)
        self.zones = QLabel()
        self.zones.setWordWrap(True)
        zl.addWidget(self.zones)
        self.btn_patch = QPushButton(tr("up_ajout_patch"))
        self.btn_patch.clicked.connect(self._ajouter_au_patch)
        zl.addWidget(self.btn_patch)
        # Show préparé : titres REC déjà enregistrés (cf. docstring du module).
        lp = QHBoxLayout()
        self.prep = QLabel()
        self.prep.setObjectName("petit")
        self.prep.setWordWrap(True)
        self.prep.setToolTip(tr("up_prep_tip"))
        lp.addWidget(self.prep, 1)
        zl.addLayout(lp)
        droite.addWidget(cz)

        cp = QFrame()
        cp.setObjectName("carte")
        pl = QVBoxLayout(cp)
        pl.setContentsMargins(16, 12, 16, 12)
        pl.setSpacing(6)
        pl.addWidget(self._rubrique(tr("up_rub_public")))
        self.nb = QLabel(tr("up_telephones", n=0, cap=self.link.cap if self.link.actif else CAP_LICENCE))
        self.nb.setObjectName("compteur")
        pl.addWidget(self.nb)
        self.jauge = QProgressBar()
        self.jauge.setTextVisible(False)
        self.jauge.setFixedHeight(8)
        self.jauge.setRange(0, 100)
        self.jauge.setValue(0)
        pl.addWidget(self.jauge)
        self.etat = QLabel()
        self.etat.setObjectName("petit")
        self.etat.setWordWrap(True)
        pl.addWidget(self.etat)
        droite.addWidget(cp)

        cpass = QFrame()
        cpass.setObjectName("cartePass")
        pal = QVBoxLayout(cpass)
        pal.setContentsMargins(16, 12, 16, 12)
        pal.setSpacing(6)
        pal.addWidget(self._rubrique(tr("up_rub_pass"), "#ffd600"))
        self.info_pass = QLabel(tr("up_pass_pitch", n=nb(PASS_MAX)))
        self.info_pass.setObjectName("petit")
        self.info_pass.setWordWrap(True)
        pal.addWidget(self.info_pass)
        # 06/12/2026 : jauge comme sur le site (page MyStrow Light, pass-jauge.js) :
        # curseur logarithmique 20 → 15 000 téléphones, pass + usage + prix en
        # direct, paliers cliquables ; ≤ 50 = inclus dans la licence, > 10 000 = contact.
        from PySide6.QtWidgets import QSlider
        self.btns_pass = QWidget()
        bl = QVBoxLayout(self.btns_pass)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(6)
        tete = QHBoxLayout()
        tete.addWidget(QLabel(tr("up_pass_choix")), 1)
        self.jauge_n = QLabel()
        self.jauge_n.setStyleSheet("font-size:22px; font-weight:800; color:#ffffff;")
        tete.addWidget(self.jauge_n)
        bl.addLayout(tete)
        self.curseur = QSlider(Qt.Horizontal)
        self.curseur.setObjectName("jaugePass")
        self.curseur.setRange(0, 1000)
        self.curseur.setPageStep(50)
        self.curseur.valueChanged.connect(self._curseur_bouge)
        bl.addWidget(self.curseur)
        bp = QHBoxLayout()
        bp.setSpacing(6)
        self._chips = []
        for n, _prix, _ in PASS_OFFRES:
            ch = QPushButton(nb(n))
            ch.setObjectName("seg")
            ch.setCheckable(True)
            ch.setProperty("n_pass", n)
            ch.clicked.connect(self._chip_clique)
            self._chips.append(ch)
            bp.addWidget(ch)
        bl.addLayout(bp)
        self.pass_resume = QLabel()
        self.pass_resume.setStyleSheet("font-weight:800; color:#ffd600; font-size:14px;")
        bl.addWidget(self.pass_resume)
        ligne = QHBoxLayout()
        self.pass_usage = QLabel()
        self.pass_usage.setObjectName("petit")
        self.pass_usage.setWordWrap(True)
        ligne.addWidget(self.pass_usage, 1)
        self.btn_acheter = QPushButton(tr("up_pass_acheter"))
        self.btn_acheter.setObjectName("pass")
        self.btn_acheter.clicked.connect(self._acheter_pass)
        ligne.addWidget(self.btn_acheter)
        bl.addLayout(ligne)
        self._n_pass = PASS_CAP
        self._n_jauge = 800
        pal.addWidget(self.btns_pass)
        self.curseur.setValue(jauge_n2v(self._n_jauge))
        self._jauge_afficher(self._n_jauge)
        droite.addWidget(cpass)
        droite.addStretch(1)
        corps.addLayout(droite, 1)
        lay.addLayout(corps)

        # ── Pied : démarrer / compte ──────────────────────────────────────
        self.btn = QPushButton()
        self.btn.setObjectName("primary")
        self.btn.setMinimumHeight(48)
        self.btn.clicked.connect(self._basculer)
        lay.addWidget(self.btn)
        # Sans compte / essai expiré : on renvoie vers le bon écran de licence.
        self.btn_compte = QPushButton()
        self.btn_compte.setObjectName("primary")
        self.btn_compte.setMinimumHeight(44)
        self.btn_compte.clicked.connect(self._ouvrir_compte)
        self.btn_compte.hide()
        lay.addWidget(self.btn_compte)

        # Méthodes liées (pas de lambda) : Qt les déconnecte tout seul quand le
        # dialogue est détruit. Une lambda resterait branchée sur des QLabel
        # détruits et lèverait une erreur au téléphone suivant.
        link.qr_auto = False
        link.session_prete.connect(self._maj)
        link.qr_connu.connect(self._maj)
        link.compte.connect(self._compte)
        link.statut.connect(self._statut)
        link.bandes_maj.connect(self._prep_maj)
        self._prep_maj()
        self._zones_maj()
        self._maj()
        if not link.actif:
            link.precharger_qr()     # licence ou essai ? (met à jour le QR permanent)

    @staticmethod
    def _rubrique(texte, couleur="#8a8a8a"):
        lb = QLabel(texte.upper())
        lb.setStyleSheet(f"color:{couleur}; font-size:11px; font-weight:800; letter-spacing:2px;"
                         " background:transparent; border:none;")
        return lb

    def _compte(self, n, cap):
        self._n = n
        self.nb.setText(tr("up_telephones", n=n, cap=cap))
        self.jauge.setValue(int(100 * n / cap) if cap else 0)

    def _statut(self, texte):
        self.etat.setText(texte)

    def _zones_maj(self):
        n = len(self.link.fixtures_up())
        couleurs = ["#ff3b5c", "#22e5e5", "#ffd600"]
        for i, pz in enumerate(self.pastilles):
            on = i < n
            pz.setStyleSheet(f"background:{couleurs[i] if on else '#262626'}; border-radius:8px;"
                             f" border:1px solid {'#000' if on else '#3a3a3a'};")
            pz.setToolTip(f"Zone {i + 1}")
        if n:
            self.zones.setText(tr("up_zones_ok", n=n, g=self.link.groupes_up(), z=min(n, MAX_ZONES_LIGHT)))
            self.zones.setStyleSheet("color:#22c55e")
            self.btn_patch.setText(tr("up_ajout_zone"))
        else:
            self.zones.setText(tr("up_zones_aucune"))
            self.zones.setStyleSheet("color:#ffb347")
            self.btn_patch.setText(tr("up_ajout_patch"))
        # 3 zones au maximum : plus rien à ajouter
        self.btn_patch.setVisible(n < MAX_ZONES_LIGHT)

    def _prep_maj(self):
        n, total = self.link.etat_prepare()
        self.prep.setText(tr("up_prep_etat", n=n, total=total) if total else tr("up_prep_aucun"))
        self.prep.setStyleSheet("color:#22c55e" if total and n == total else "color:#a8a8a8")
        if total and n < total:
            QTimer.singleShot(1500, self._prep_maj_si_ouvert)   # calcul en cours : on suit

    def _prep_maj_si_ouvert(self):
        if self.isVisible():
            self._prep_maj()

    def _ajouter_au_patch(self):
        """Ouvre le patch DMX directement sur l'ajout de la fixture MyStrow Light."""
        w = self.link.window
        self.accept()
        if hasattr(w, "show_dmx_patch_config"):
            w.show_dmx_patch_config(add_search="MyStrow Light")

    def _maj(self, *_):
        actif = self.link.actif
        self.btn.setText(tr("up_btn_stop") if actif else tr("up_btn_start"))
        # Groupe vide = rien à envoyer aux téléphones ; pas de compte / essai
        # expiré = le serveur refuserait : on ne démarre pas.
        refus = "" if actif else self.link.refus
        bloque = refus in (REFUS_COMPTE, REFUS_LICENCE)
        self.btn.setEnabled(actif or (bool(self.link.zones()) and not bloque))
        self.btn_compte.setVisible(bloque)
        if refus == REFUS_COMPTE:
            self.btn_compte.setText(tr("up_btn_compte"))
        elif refus == REFUS_LICENCE:
            self.btn_compte.setText(tr("up_lien_plan"))
        self.btn_patch.setEnabled(not actif)
        url = self.link.url_qr()
        self.btn_qr.setEnabled(bool(url))
        self.btn_png.setEnabled(bool(url))
        if url:
            self.qr.setPixmap(qr_pixmap(url, 220))
            self.url.setText(url.replace("https://", ""))
        else:
            self.qr.clear()
            self.qr.setText("QR")
            self.url.setText("")
        if not actif:
            # Pass acheté : on affiche déjà son plafond (0 / 500, 0 / 1000).
            self._n = 0
            self.nb.setText(tr("up_telephones", n=0, cap=pass_cap() or CAP_LICENCE))
            self.jauge.setValue(0)
        elif self.link.sid:
            # Session prête : le vrai plafond est celui du ticket (50, 500, 1000).
            self.nb.setText(tr("up_telephones", n=getattr(self, "_n", 0), cap=self.link.cap))
        etat_pass = PASS_ETAT.get("etat", "")
        if etat_pass == "actif":
            fin = time.strftime("%d/%m %H:%M", time.localtime(float(PASS_ETAT.get("fin") or 0)))
            self.info_pass.setText(tr("up_pass_actif", n=pass_cap(), fin=fin))
        elif etat_pass == "dispo":
            self.info_pass.setText(tr("up_pass_dispo", n=pass_cap()))
        else:
            self.info_pass.setText(tr("up_pass_pitch", n=nb(PASS_MAX)))
        self.btns_pass.setVisible(etat_pass == "")
        if refus in _CLES_REFUS:
            self.info_qr.setText("⚠ " + message_refus(refus))
            self.info_qr.setStyleSheet("color:#ff6b6b")
            self.info_qr.setToolTip("")
        elif self.link.qr_permanent():
            self.info_qr.setText(tr("up_qr_permanent_court"))
            self.info_qr.setToolTip(tr("up_qr_permanent"))
            self.info_qr.setStyleSheet("color:#22c55e")
        elif url:
            self.info_qr.setText(tr("up_qr_essai"))
            self.info_qr.setStyleSheet("color:#ffb347")
            self.info_qr.setToolTip("")
        else:
            self.info_qr.setText(tr("up_qr_essai_vide"))
            self.info_qr.setStyleSheet("color:#888")
            self.info_qr.setToolTip("")

    def _basculer(self):
        if self.link.actif:
            self.link.stop()
            self._maj()
            return
        # Un pass événement acheté suffit, même sans licence active.
        refus = "" if PASS_ETAT.get("etat") in ("dispo", "actif") else droit_refuse(self.link.window)
        if refus:
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.information(self, "MyStrow Light", refus)
            return
        self.link.refus = ""     # revérifié par le serveur au démarrage
        self.link.start()
        # 01/12/2026 : la fenêtre RESTE ouverte (demande utilisateur) : on voit
        # la session démarrer et le compteur « Public » monter. Le QR plein
        # écran ne s'ouvre plus tout seul tant qu'elle est là (bouton « QR en grand »).
        self._maj()

    def _qr_grand(self):
        self.accept()
        self.link.ouvrir_qr()

    def _curseur_bouge(self, v: int):
        self._jauge_afficher(jauge_v2n(v))

    def _chip_clique(self):
        n = int(self.sender().property("n_pass") or PASS_CAP)
        self.curseur.blockSignals(True)
        self.curseur.setValue(jauge_n2v(n))
        self.curseur.blockSignals(False)
        self._jauge_afficher(n)

    def _jauge_afficher(self, n: int):
        """Même logique que pass-jauge.js du site : n téléphones → pass adapté."""
        self._n_jauge = n
        self.jauge_n.setText(f"{nb(n)} {tr('up_jauge_unit')}")
        offre = pass_pour(n)
        for ch in self._chips:
            ch.setChecked(offre is not None and ch.property("n_pass") == offre[0])
        if offre is None and n <= CAP_LICENCE:
            self.pass_resume.setText(tr("up_jauge_incl"))
            self.pass_usage.setText(tr("up_jauge_incl_u", n=CAP_LICENCE))
            self.btn_acheter.setText(tr("up_jauge_incl_btn"))
            self.btn_acheter.setToolTip("")
        elif offre is None:
            self.pass_resume.setText(tr("up_jauge_plus", n=nb(PASS_MAX)))
            self.pass_usage.setText(tr("up_jauge_plus_u"))
            self.btn_acheter.setText(tr("up_jauge_plus_btn"))
            self.btn_acheter.setToolTip(CONTACT_PASS)
        else:
            self._n_pass = offre[0]
            self.pass_resume.setText(tr("up_jauge_pass", n=nb(offre[0]), prix=offre[1]))
            self.pass_usage.setText(tr(f"up_usage_{offre[0]}"))
            self.btn_acheter.setText(tr("up_pass_acheter"))
            self.btn_acheter.setToolTip(tr("up_btn_pass_tip"))

    def _acheter_pass(self):
        """Paiement Stripe du pass événement choisi, rattaché au compte connecté."""
        import webbrowser
        n = getattr(self, "_n_jauge", self._n_pass)
        if n <= CAP_LICENCE:
            webbrowser.open(URL_LICENCES)
        elif n > PASS_MAX:
            webbrowser.open("mailto:" + CONTACT_PASS)
        else:
            webbrowser.open(url_achat_pass(self._n_pass))

    def done(self, r):
        self.link.qr_auto = True     # fenêtre fermée : le QR plein écran reprend la main
        super().done(r)

    def _ouvrir_compte(self):
        w = self.link.window
        ouvrir = (getattr(w, "_open_purchase_dialog", None) if self.link.refus == REFUS_LICENCE
                  else getattr(w, "_open_activation_dialog", None))
        self.accept()
        if ouvrir:
            ouvrir()

    def _telecharger(self):
        url = self.link.url_qr()
        if not url:
            return
        from PySide6.QtWidgets import QFileDialog
        nom = str(Path.home() / "Desktop" / f"MyStrow-Up-QR-{url.rsplit('/', 1)[-1]}.png")
        chemin, _ = QFileDialog.getSaveFileName(self, tr("up_dlg_png"), nom, tr("up_png_filtre"))
        if chemin:
            # 1200 px : assez pour une affiche A4 ou un écran 4K.
            ok = qr_image(url, 1200).save(chemin, "PNG")
            self.etat.setText(tr("up_png_ok") if ok else tr("up_png_ko"))
