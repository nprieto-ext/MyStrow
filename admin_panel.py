"""
Panneau d'administration MyStrow - interface graphique autonome.
Lancer avec : python admin_panel.py
"""

import os
import sys
import json
import secrets
import socket
import string
import urllib.request
from datetime import datetime, timezone, date
import subprocess
import shutil
import threading
import time
import zipfile
import webbrowser
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QDialog, QLineEdit, QTableWidget, QTableWidgetItem,
    QHeaderView, QComboBox, QAbstractItemView, QFrame, QMessageBox, QTextEdit,
    QProgressBar, QFileDialog, QSizePolicy, QStackedWidget,
    QScrollArea, QSplitter, QListWidget, QListWidgetItem, QCheckBox,
    QPlainTextEdit,
)
from PySide6.QtCore import Qt, QThread, Signal, Slot, QObject, QTimer
from PySide6.QtGui import QFont, QColor, QShortcut, QKeySequence

import firebase_client as fc
from core import FIREBASE_PROJECT_ID
import email_sender

try:
    from gdtf_config import GDTF_SYNC_SECRET as _GDTF_SYNC_SECRET
except ImportError:
    _GDTF_SYNC_SECRET = ""


_GDTF_UPLOAD_URL = (
    f"https://us-central1-{FIREBASE_PROJECT_ID}.cloudfunctions.net/gdtf_upload"
)

try:
    from release import (
        get_current_version, bump_version, update_version,
        generate_sig_file, GITHUB_REPO,
        BASE_DIR as _RELEASE_DIR,
        _gh_api as _release_gh_api,
    )
    _RELEASE_OK = True
except Exception:
    _RELEASE_OK = False

# Firebase Admin SDK (optionnel - suppression compte Auth uniquement)
try:
    import firebase_admin
    from firebase_admin import credentials as fa_credentials
    from firebase_admin import auth as fa_auth
    _ADMIN_SDK_AVAILABLE = True
except Exception:
    _ADMIN_SDK_AVAILABLE = False

# En mode exe frozen, chercher service_account.json à côté de l'exe
if getattr(sys, 'frozen', False):
    _BASE_DIR = os.path.dirname(sys.executable)
else:
    _BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SERVICE_ACCOUNT_PATH = os.path.join(_BASE_DIR, "service_account.json")
_fa_app = None
_fa_init_error: str = ""

_SA_TOKEN_CACHE: dict = {}  # {"token": str, "exp": float}


def _get_service_account_token() -> str:
    """Retourne un OAuth2 Bearer token depuis service_account.json (avec cache 55 min)."""
    import base64
    now = time.time()
    if _SA_TOKEN_CACHE.get("token") and now < _SA_TOKEN_CACHE.get("exp", 0):
        return _SA_TOKEN_CACHE["token"]

    if not os.path.exists(SERVICE_ACCOUNT_PATH):
        raise Exception(f"service_account.json introuvable : {SERVICE_ACCOUNT_PATH}")

    with open(SERVICE_ACCOUNT_PATH, encoding="utf-8") as f:
        sa = json.load(f)

    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
    except ImportError:
        raise Exception("Le module 'cryptography' est requis. Lancez : pip install cryptography")

    iat = int(now)
    exp = iat + 3600
    header  = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=")
    payload = base64.urlsafe_b64encode(json.dumps({
        "iss":   sa["client_email"],
        "scope": "https://www.googleapis.com/auth/identitytoolkit",
        "aud":   "https://oauth2.googleapis.com/token",
        "iat":   iat,
        "exp":   exp,
    }).encode()).rstrip(b"=")

    signing_input = header + b"." + payload
    private_key = serialization.load_pem_private_key(sa["private_key"].encode(), password=None)
    signature = private_key.sign(signing_input, asym_padding.PKCS1v15(), hashes.SHA256())
    sig_b64 = base64.urlsafe_b64encode(signature).rstrip(b"=")
    jwt_token = (signing_input + b"." + sig_b64).decode()

    import urllib.parse
    data = urllib.parse.urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion":  jwt_token,
    }).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data)
    with urllib.request.urlopen(req, timeout=15) as resp:
        result = json.loads(resp.read())

    token = result["access_token"]
    _SA_TOKEN_CACHE["token"] = token
    _SA_TOKEN_CACHE["exp"]   = now + 3300  # expire 5 min avant
    return token


def _init_firebase_admin() -> bool:
    """Initialise le SDK Admin Firebase (une seule fois). Retourne True si OK."""
    global _fa_app, _fa_init_error
    if _fa_app is not None:
        return True
    if not _ADMIN_SDK_AVAILABLE:
        _fa_init_error = "firebase_admin non installé (pip install firebase-admin)"
        return False
    if not os.path.exists(SERVICE_ACCOUNT_PATH):
        _fa_init_error = f"service_account.json introuvable : {SERVICE_ACCOUNT_PATH}"
        return False
    try:
        try:
            _fa_app = firebase_admin.get_app()
        except ValueError:
            cred   = fa_credentials.Certificate(SERVICE_ACCOUNT_PATH)
            _fa_app = firebase_admin.initialize_app(cred)
        _fa_init_error = ""
        return True
    except Exception as e:
        _fa_init_error = str(e)
        return False


def _delete_auth_user(uid: str) -> bool:
    """Supprime un compte Firebase Auth (SDK Admin si dispo, sinon REST)."""
    if _init_firebase_admin():
        fa_auth.delete_user(uid)
        return True
    # Fallback REST
    import urllib.error
    token = _get_service_account_token()
    url   = f"https://identitytoolkit.googleapis.com/v1/projects/{FIREBASE_PROJECT_ID}/accounts:delete"
    body  = json.dumps({"localId": uid}).encode()
    req   = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type",  "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15):
            pass
    except urllib.error.HTTPError as e:
        raise Exception(f"Erreur Firebase : {e.read().decode()}")
    return True


def _set_auth_password(uid: str, new_password: str) -> bool:
    """Force un nouveau mot de passe via l'API REST Firebase (sans SDK Admin)."""
    if len(new_password) < 6:
        raise Exception("Le mot de passe doit faire au moins 6 caractères.")
    import urllib.error
    token = _get_service_account_token()
    url   = (f"https://identitytoolkit.googleapis.com/v1/projects/{FIREBASE_PROJECT_ID}"
             f"/accounts:update")
    body  = json.dumps({"localId": uid, "password": new_password}).encode()
    req   = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type",  "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15):
            pass
    except urllib.error.HTTPError as e:
        raise Exception(f"Erreur Firebase : {e.read().decode()}")
    return True

# ---------------------------------------------------------------
# Constantes / Palette
# ---------------------------------------------------------------

ADMIN_CACHE = os.path.join(os.path.expanduser("~"), ".maestro_admin.json")

# Brouillon de la dernière fixture soumise : écrit avant l'upload, effacé une
# fois l'écriture confirmée. Permet de ne rien perdre si le réseau lâche (ou si
# le panel se ferme) entre le clic « Enregistrer » et la réponse du serveur.
FIXTURE_DRAFT = os.path.join(os.path.expanduser("~"), ".mystrow_admin_fixture_draft.json")

SITE_DIR = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "mystrow_site"
))
SITE_REMOTE = "https://github.com/nprieto-ext/MyStrow_Site.git"

_FS_BASE = (
    f"https://firestore.googleapis.com/v1/projects/{FIREBASE_PROJECT_ID}"
    f"/databases/(default)/documents"
)

BG_MAIN  = "#1a1a1a"
BG_PANEL = "#111111"
BG_INPUT = "#2a2a2a"
ACCENT   = "#00d4ff"
GREEN    = "#2d7a3a"
ORANGE   = "#c47f17"
RED      = "#a83232"
TEXT     = "#ffffff"
TEXT_DIM = "#aaaaaa"

# Quota de signatures eSigner (SSL.com, Tier 1 IV/OV) : 20 signatures par cycle
# de facturation. Chaque release en consomme 2 (MyStrow.exe puis
# MyStrow_Setup.exe, cf. .github/workflows/release.yml) → 10 releases incluses,
# puis 1 $ par signature supplémentaire.
#
# ⚠️ Le cycle est GLISSANT, ancré sur la date d'abonnement (certificat émis le
# 09/06/2026 → cycles du 9 au 8), pas sur le mois calendaire.
# ⚠️ Les signatures non utilisées se reportent d'un cycle sur l'autre, sans
# expiration tant que l'abonnement est actif → ce qui est facturé est le solde
# cumulé, pas le dépassement d'un cycle isolé.
#
# À confirmer sur la facture SSL.com si un doute : la date de prélèvement donne
# le jour d'ancrage exact.
ESIGNER_MONTHLY_QUOTA    = 20
# 3 signatures par release depuis le 23/11/2026 : MyStrow.exe + l'installeur
# + sa copie temporaire setup.tmp, désormais signés par Inno Setup lui-même
# (Erreur 4551 du Contrôle intelligent des applications). 2 avant.
ESIGNER_SIGS_PER_RELEASE = 3
ESIGNER_SIGS_PER_RELEASE_AVANT = 2
ESIGNER_3_SIGS_DEPUIS    = date(2026, 11, 23)


def esigner_sigs_for(d: date) -> int:
    """Signatures consommées par une release publiée le jour `d`."""
    return (ESIGNER_SIGS_PER_RELEASE if d >= ESIGNER_3_SIGS_DEPUIS
            else ESIGNER_SIGS_PER_RELEASE_AVANT)

ESIGNER_EXTRA_SIG_COST   = 1.0          # $ par signature au-delà du quota
ESIGNER_CYCLE_ANCHOR_DAY = 9            # jour de bascule du cycle
ESIGNER_BILLING_START    = date(2026, 7, 9)  # 1er cycle facturé (30 j d'essai avant)

# Sentinelle de cache : distingue « jamais calculé » de « calculé, résultat None ».
_UNSET = object()

# Tarifs publics, pour le calcul du chiffre d'affaires mensuel récurrent (MRR).
#
# ⚠️ TROISIÈME copie de ces prix. Les deux autres sont `license_ui.py` (cartes
# de la fenêtre d'achat) et `tarifs.html` du site - elles divergent déjà d'une
# génération de tarifs. Toute hausse doit passer par les trois.
#
# ⚠️ Ce sont les prix D'AUJOURD'HUI appliqués à TOUS les abonnés. Les anciens
# tarifs (21,69 € / mois, 216,99 € / an) restent facturés à ceux qui s'y sont
# abonnés : le MRR affiché est donc une ESTIMATION, pas un relevé Stripe. Le
# panneau n'a aucun accès à l'API Stripe, seulement des liens vers le tableau
# de bord - un chiffre exact demanderait de brancher cette API.
PRICE_MONTHLY_TTC = 23.99       # € TTC / mois
PRICE_ANNUAL_TTC  = 143.86      # € TTC / an  (soit 11,99 € / mois)
# Même taux que `functions/main.py` (TVA_RATE), qui a déjà valu des factures
# Axonaut majorées de 20 % en confondant TTC et HT. Le chiffre d'affaires se
# compte HORS TAXES : c'est le montant HT qui est affiché.
TVA_RATE_PCT      = 20.0

STYLE_APP = f"""
    QMainWindow, QDialog {{ background: {BG_MAIN}; }}
    QWidget {{ background: {BG_MAIN}; color: {TEXT}; font-family: 'Segoe UI', sans-serif; }}
    QLabel {{ color: {TEXT}; border: none; background: transparent; }}
    QLineEdit {{
        background: {BG_INPUT}; color: {TEXT};
        border: 1px solid #3a3a3a; border-radius: 4px;
        padding: 8px; font-size: 12px;
    }}
    QLineEdit:focus {{ border: 1px solid {ACCENT}; }}
    QComboBox {{
        background: {BG_INPUT}; color: {TEXT};
        border: 1px solid #3a3a3a; border-radius: 4px;
        padding: 6px 8px; font-size: 12px; min-width: 120px;
    }}
    QComboBox::drop-down {{ border: none; width: 20px; }}
    QComboBox QAbstractItemView {{
        background: {BG_INPUT}; color: {TEXT};
        selection-background-color: {ACCENT}; selection-color: #000;
    }}
    QTableWidget {{
        background: {BG_INPUT}; color: {TEXT};
        gridline-color: #333; border: none; font-size: 12px;
        alternate-background-color: #222222;
    }}
    QTableWidget::item {{ padding: 6px; }}
    QTableWidget::item:selected {{ background: #2a4a5a; color: {TEXT}; }}
    QHeaderView::section {{
        background: {BG_PANEL}; color: {TEXT_DIM};
        border: none; border-bottom: 1px solid #333;
        padding: 6px; font-size: 11px; font-weight: bold;
    }}
    QScrollBar:vertical {{
        background: {BG_INPUT}; width: 8px; border-radius: 4px;
    }}
    QScrollBar::handle:vertical {{
        background: #444; border-radius: 4px; min-height: 20px;
    }}
    QMessageBox {{ background: {BG_MAIN}; }}
"""

_BTN_PRIMARY = f"""
    QPushButton {{
        background: {ACCENT}; color: #000; border: none;
        border-radius: 4px; font-weight: bold; font-size: 12px; padding: 8px 16px;
    }}
    QPushButton:hover {{ background: #33e0ff; }}
    QPushButton:disabled {{ background: #555; color: #888; }}
"""
_BTN_GREEN = f"""
    QPushButton {{
        background: {GREEN}; color: white; border: none;
        border-radius: 4px; font-weight: bold; font-size: 12px; padding: 8px 16px;
    }}
    QPushButton:hover {{ background: #3a9a4a; }}
    QPushButton:disabled {{ background: #555; color: #888; }}
"""
_BTN_SECONDARY = f"""
    QPushButton {{
        background: {BG_INPUT}; color: {TEXT_DIM}; border: 1px solid #444;
        border-radius: 4px; font-size: 11px; padding: 8px 14px;
    }}
    QPushButton:hover {{ background: #3a3a3a; color: white; }}
    QPushButton:disabled {{ color: #555; }}
"""
# Même feuille, sans le padding vertical : à utiliser dès que le bouton est
# contraint par un setFixedHeight(). Les 8 px du haut et du bas y mangent la
# place du texte et coupent les jambages (« profil » → « profii »).
_BTN_SECONDARY_TIGHT = _BTN_SECONDARY + """
    QPushButton { padding: 0 14px; }
"""
_BTN_RED = f"""
    QPushButton {{
        background: {RED}; color: white; border: none;
        border-radius: 4px; font-size: 11px; padding: 5px 10px;
    }}
    QPushButton:hover {{ background: #cc3333; }}
    QPushButton:disabled {{ background: #555; color: #888; }}
"""
_BTN_ORANGE = f"""
    QPushButton {{
        background: {ORANGE}; color: white; border: none;
        border-radius: 4px; font-weight: bold; font-size: 12px; padding: 8px 16px;
    }}
    QPushButton:hover {{ background: #d4901e; }}
    QPushButton:disabled {{ background: #555; color: #888; }}
"""


# ---------------------------------------------------------------
# Helpers (portés depuis create_client.py)
# ---------------------------------------------------------------

def _generate_temp_password(length: int = 20) -> str:
    chars = string.ascii_letters + string.digits + "!@#$%"
    return "".join(secrets.choice(chars) for _ in range(length))


def _fmt_date(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%d/%m/%Y")


def _expiry_from_months(months: int, base: float = None) -> float:
    if base is None:
        base = datetime.now(timezone.utc).timestamp()
    return base + months * 30 * 86400


def _expiry_from_days(days: int, base: float = None) -> float:
    if base is None:
        base = datetime.now(timezone.utc).timestamp()
    return base + days * 86400


def _delete_firestore_doc(path: str, id_token: str) -> bool:
    url = f"{_FS_BASE}/{path}"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {id_token}"},
        method="DELETE",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()
    return True


def _patch_firestore(path: str, fields: dict, id_token: str, mask: list = None):
    url = f"{_FS_BASE}/{path}"
    if mask:
        url += "?" + "&".join(f"updateMask.fieldPaths={f}" for f in mask)
    payload = json.dumps({"fields": fields}).encode()
    req = urllib.request.Request(
        url, data=payload,
        headers={
            "Content-Type":  "application/json",
            "Authorization": f"Bearer {id_token}",
        },
        method="PATCH",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def _query_all_licenses(id_token: str) -> list:
    results = []
    page_token = None
    while True:
        url = f"{_FS_BASE}/licenses?pageSize=300"
        if page_token:
            url += f"&pageToken={page_token}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {id_token}"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        docs = data.get("documents", [])
        for doc in docs:
            uid = doc["name"].split("/")[-1]
            fields = {k: fc._from_firestore(v) for k, v in doc.get("fields", {}).items()}
            fields["_uid"] = uid
            results.append(fields)
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return results


def _count_collection(collection: str, id_token: str) -> int:
    """
    Nombre de documents d'une collection, compté CÔTÉ SERVEUR
    (runAggregationQuery) : une seule requête, sans rapatrier les documents -
    la bibliothèque de fixtures en compte plusieurs centaines.
    """
    body = {"structuredAggregationQuery": {
        "structuredQuery": {"from": [{"collectionId": collection}]},
        "aggregations": [{"alias": "n", "count": {}}],
    }}
    req = urllib.request.Request(
        _FS_BASE + ":runAggregationQuery", data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {id_token}",
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        rows = json.loads(resp.read().decode())
    for row in rows:
        n = (row.get("result", {}).get("aggregateFields", {})
             .get("n", {}).get("integerValue"))
        if n is not None:
            return int(n)
    return 0


def _query_all_fixtures(id_token: str) -> list:
    """Charge tous les documents de la collection 'fixtures' dans Firestore."""
    results = []
    page_token = None
    while True:
        url = f"{_FS_BASE}/gdtf_fixtures?pageSize=300"
        if page_token:
            url += f"&pageToken={page_token}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {id_token}"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        docs = data.get("documents", [])
        for doc in docs:
            doc_id = doc["name"].split("/")[-1]
            fields = {k: fc._from_firestore(v) for k, v in doc.get("fields", {}).items()}
            fields["_doc_id"] = doc_id
            results.append(fields)
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return results


def _delete_fixture_doc(doc_id: str, id_token: str) -> bool:
    return _delete_firestore_doc(f"gdtf_fixtures/{doc_id}", id_token)


def _query_fixture_submissions(id_token: str, status: str = "") -> list:
    """
    Charge la file de modération : collection 'fixture_submissions'.
    Ces documents sont déposés par la Cloud Function fixture_submit quand un
    utilisateur propose une fixture importée. Rien n'y est publié tant qu'un
    administrateur ne l'a pas approuvé.

    status : filtre optionnel ("pending", "approved", "rejected"). Le filtrage
    est fait localement pour éviter d'avoir à créer un index Firestore.
    """
    results = []
    page_token = None
    while True:
        url = f"{_FS_BASE}/fixture_submissions?pageSize=300"
        if page_token:
            url += f"&pageToken={page_token}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {id_token}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            # Collection encore inexistante : file vide, pas une erreur.
            if e.code == 404:
                return []
            raise
        for doc in data.get("documents", []):
            fields = {k: fc._from_firestore(v) for k, v in doc.get("fields", {}).items()}
            fields["_doc_id"] = doc["name"].split("/")[-1]
            if status and fields.get("status") != status:
                continue
            results.append(fields)
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    results.sort(key=lambda d: d.get("created_at", 0), reverse=True)
    return results


# ── Profils « trop génériques » ──────────────────────────────────────────────
# « lyre (amazon) | amazon », « colonne 2 », « Wash | Chinoise » : rien ne permet
# à un autre utilisateur de reconnaître son appareil, ces profils ne peuvent pas
# entrer dans la bibliothèque commune. Vocabulaire réglé sur la vraie file de
# modération (oct. 2026) : il décrit un TYPE d'appareil, jamais un modèle.
_GENERIC_WORDS = frozenset("""
lyre lyres wash washs beam beams spot spots par pars parled led leds barre barres
bar bars colonne colonnes projecteur projecteurs projo moving head heads light
lights lumiere lumieres lampe lamp mini maxi new pro rgb rgbw rgba rgbwa rgbaw
rgbwauv uv cob w ch dmx multipoints multipoint et and avec with fixe ambiance
forme ronde stop boule panneau strobe stroboscope laser lasers fog brouillard
lumineux fumee smoke machine zoom effet effets effect effects scan spider
amazon china chine chinese chinois chinoise generic generique inconnu unknown
moi brol test coucou fixture fixtures my mon ma mes the le la les de du des
""".split())


def _generic_tokens(s: str) -> list:
    import unicodedata
    s = unicodedata.normalize("NFD", s or "").encode("ascii", "ignore").decode().lower()
    return [t for t in __import__("re").split(r"[^a-z0-9]+", s) if t]


def _generic_token(t: str) -> bool:
    import re
    if t in _GENERIC_WORDS or len(t) == 1:
        return True
    # Caractéristiques, pas des modèles : 36w, 8ch, 8c, 18x, 8x15, 18x5000, (2)
    return bool(re.fullmatch(r"\d+[a-z]{0,3}|\d+x\d*[a-z]{0,3}|x\d+[a-z]{0,3}", t))


def _generic_fixture_reason(name: str, manufacturer: str) -> str | None:
    """
    Motif si le profil est trop générique pour être identifié, sinon None.

    - fabricant générique (vide, « amazon », « colonne 2 », « PAR LED 36W ») ;
    - ou nom générique (« Lyre Beam », « Wash ») sans numéro de modèle : un
      vrai fabricant + « Maxi Spot 60 » reste identifiable, « ADJ » + « Lyre
      Beam » ne l'est pas.
    """
    import re
    nt, mt = _generic_tokens(name), _generic_tokens(manufacturer)
    name_gen = all(_generic_token(t) for t in nt)
    mfr_gen = (not mt) or all(_generic_token(t) for t in mt)
    if mfr_gen and name_gen:
        return "nom et fabricant génériques"
    if mfr_gen:
        return "fabricant générique"
    if name_gen and not any(re.fullmatch(r"\d{2,}", t) for t in nt):
        return "nom générique"
    return None


def _set_submission_status(doc_id: str, status: str, id_token: str,
                           reviewer: str = "", reason: str = "") -> bool:
    """Marque une soumission comme approuvée ou refusée (trace de la décision)."""
    fields = {
        "status":      {"stringValue": status},
        "reviewed_by": {"stringValue": reviewer},
        "reviewed_at": {"doubleValue": datetime.now(timezone.utc).timestamp()},
    }
    mask = ["status", "reviewed_by", "reviewed_at"]
    if reason:
        fields["review_reason"] = {"stringValue": reason}
        mask.append("review_reason")
    _patch_firestore(f"fixture_submissions/{doc_id}", fields, id_token, mask=mask)
    return True


def _query_controller_submissions(id_token: str, status: str = "") -> list:
    """
    File de modération des profils de contrôleurs MIDI : `controller_submissions`.

    Déposés par la Cloud Function controller_submit quand un utilisateur partage
    le mapping sorti de l'assistant. Une entrée par MODÈLE de contrôleur :
    l'empreinte porte sur les mots-clés de détection et la géométrie, donc un
    second mapping du même appareil est écarté avant d'arriver ici.
    """
    results = []
    page_token = None
    while True:
        url = f"{_FS_BASE}/controller_submissions?pageSize=300"
        if page_token:
            url += f"&pageToken={page_token}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {id_token}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            # Collection encore inexistante : file vide, pas une erreur.
            if e.code == 404:
                return []
            raise
        for doc in data.get("documents", []):
            fields = {k: fc._from_firestore(v) for k, v in doc.get("fields", {}).items()}
            fields["_doc_id"] = doc["name"].split("/")[-1]
            if status and fields.get("status") != status:
                continue
            results.append(fields)
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    results.sort(key=lambda d: d.get("created_at", 0), reverse=True)
    return results


def _set_controller_submission_status(doc_id: str, status: str, id_token: str,
                                      reviewer: str = "", reason: str = "") -> bool:
    """Marque un profil comme approuvé ou refusé (trace de la décision)."""
    fields = {
        "status":      {"stringValue": status},
        "reviewed_by": {"stringValue": reviewer},
        "reviewed_at": {"doubleValue": datetime.now(timezone.utc).timestamp()},
    }
    mask = ["status", "reviewed_by", "reviewed_at"]
    if reason:
        fields["review_reason"] = {"stringValue": reason}
        mask.append("review_reason")
    _patch_firestore(f"controller_submissions/{doc_id}", fields, id_token, mask=mask)
    return True


def _publish_controller_profile(sub: dict, id_token: str, reviewer: str = "") -> bool:
    """Publie le profil dans `controller_profiles`, puis marque la soumission.

    Le mapping voyage dans un unique champ texte `profile_json` : les clés de
    `pad_map` sont des « r,c » et un profil complet compte 200 entrées. Une
    chaîne évite d'imbriquer 200 maps Firestore et se relit sans conversion.

    `version` est incrémentée à chaque republication : c'est ce qui permettra
    à un client d'apprendre qu'un mapping installé chez lui a été corrigé -
    sans ce compteur, une erreur publiée reste figée chez tous ceux qui l'ont
    téléchargée.
    """
    doc_id = sub.get("fingerprint") or sub.get("_doc_id", "")
    if not doc_id:
        raise Exception("Soumission sans empreinte : publication impossible.")

    current_version = 0
    try:
        req = urllib.request.Request(
            f"{_FS_BASE}/controller_profiles/{doc_id}",
            headers={"Authorization": f"Bearer {id_token}"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            existing = json.loads(resp.read().decode())
        current_version = int(
            fc._from_firestore(existing.get("fields", {}).get("version", {"integerValue": "0"}))
            or 0)
    except urllib.error.HTTPError as e:
        # 404 = première publication de ce modèle.
        if e.code != 404:
            raise

    fields = fc._dict_to_fields({
        "fingerprint":     doc_id,
        "name":            sub.get("name", ""),
        "keywords":        list(sub.get("keywords") or []),
        "grid_rows":       int(sub.get("grid_rows") or 0),
        "grid_cols":       int(sub.get("grid_cols") or 0),
        "fader_count":     int(sub.get("fader_count") or 0),
        "effect_count":    int(sub.get("effect_count") or 0),
        "profile_json":    sub.get("profile_json", ""),
        "version":         current_version + 1,
        "contributed_by":  sub.get("contributed_by", ""),
        "contributor_uid": sub.get("contributor_uid", ""),
        "published_by":    reviewer,
        "published_at":    datetime.now(timezone.utc).timestamp(),
    })
    _patch_firestore(f"controller_profiles/{doc_id}", fields, id_token)
    _set_controller_submission_status(sub.get("_doc_id", ""), "approved",
                                      id_token, reviewer=reviewer)
    return True


GA4_VISITS_URL   = "https://us-central1-mystrow-907be.cloudfunctions.net/ga4_visits"
GA4_INSIGHTS_URL = "https://us-central1-mystrow-907be.cloudfunctions.net/ga4_insights"


def _query_downloads(id_token: str) -> list:
    """Récupère tous les téléchargements depuis Firestore via pagination par curseur (batch 500)."""
    base_url = f"{_FS_BASE.split('/documents')[0]}/documents:runQuery"
    _BATCH = 500
    rows = []
    last_ts = None  # curseur sur le champ 'ts'

    while True:
        query: dict = {
            "from": [{"collectionId": "downloads"}],
            "orderBy": [{"field": {"fieldPath": "ts"}, "direction": "DESCENDING"}],
            "limit": _BATCH,
        }
        if last_ts is not None:
            # before=false → "commence APRÈS ce curseur" (équivalent startAfter)
            query["startAt"] = {"values": [{"timestampValue": last_ts}], "before": False}

        body = json.dumps({"structuredQuery": query}).encode()
        req = urllib.request.Request(
            base_url, data=body,
            headers={"Authorization": f"Bearer {id_token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            results = json.loads(resp.read().decode())

        batch_rows = []
        raw_last_ts = None
        for r in results:
            doc = r.get("document")
            if not doc:
                continue
            fields = {k: fc._from_firestore(v) for k, v in doc.get("fields", {}).items()}
            batch_rows.append(fields)
            raw_last_ts = doc.get("fields", {}).get("ts", {}).get("timestampValue")

        rows.extend(batch_rows)

        if len(batch_rows) < _BATCH:
            break  # dernière page
        last_ts = raw_last_ts  # avancer le curseur

    return rows


def _query_boitier_commandes(id_token: str) -> list:
    """
    Commandes physiques (collection 'boitier_commandes', écrite par le webhook
    Stripe) : interfaces seules expédiées par Fanny et packs MCF. Collection
    petite → tout est rapatrié, le tri se fait côté panel (pas d'index requis).
    """
    rows = []
    page_token = None
    while True:
        url = f"{_FS_BASE}/boitier_commandes?pageSize=300"
        if page_token:
            url += f"&pageToken={page_token}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {id_token}"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        for doc in data.get("documents", []):
            fields = {k: fc._from_firestore(v) for k, v in doc.get("fields", {}).items()}
            fields["_id"] = doc["name"].split("/")[-1]
            rows.append(fields)
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    rows.sort(key=lambda r: r.get("created_utc") or 0, reverse=True)
    return rows


def _query_assistant_reports(id_token: str) -> list:
    """Lots envoyés par l'assistant des clients qui l'ont accepté (Cloud Function
    assistant_report → `assistant_reports`). Purgés après 12 mois (purge_journaux)."""
    rows = []
    page_token = None
    while True:
        url = f"{_FS_BASE}/assistant_reports?pageSize=300"
        if page_token:
            url += f"&pageToken={page_token}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {id_token}"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 404:          # collection encore vide
                return rows
            raise
        for doc in data.get("documents", []):
            fields = {k: fc._from_firestore(v) for k, v in doc.get("fields", {}).items()}
            fields["_id"] = doc["name"].split("/")[-1]
            rows.append(fields)
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    rows.sort(key=lambda r: r.get("created_at") or 0, reverse=True)
    return rows


def _assistant_rows(reports: list) -> list:
    """Une ligne par demande ou erreur, avec le client et la version du lot."""
    rows = []
    for rep in reports:
        for it in rep.get("items") or []:
            if isinstance(it, dict):
                rows.append({**it, "email": rep.get("email", ""),
                             "version": rep.get("app_version", ""),
                             "os": rep.get("os", ""), "app_lang": rep.get("app_lang", "")})
    rows.sort(key=lambda r: r.get("ts") or 0, reverse=True)
    return rows


def _assistant_missed(r: dict) -> bool:
    """Demande non comprise : action `unknown`, ou rien fait du tout."""
    did = r.get("did") or []
    return r.get("k") == "req" and (not did or any('"unknown"' in d for d in did))


def _assistant_line(r: dict) -> str:
    ts = r.get("ts") or 0
    head = (f"[{datetime.fromtimestamp(ts).strftime('%d/%m %H:%M') if ts else '?'}] "
            f"{r.get('email', '')} v{r.get('version', '')} {r.get('lang', '') or r.get('app_lang', '')}")
    if r.get("k") == "err":
        return f"{head} ERREUR sur « {r.get('t', '')} »\n{r.get('err', '')}"
    return (f"{head} {r.get('src', '')} : « {r.get('t', '')} »\n"
            f"   compris : {' · '.join(r.get('did') or []) or '(rien)'}\n"
            f"   réponse : {' / '.join(r.get('r') or [])}")


def _fetch_stock_fanny(id_token: str):
    """Stock d'interfaces nues chez Fanny (meta/stock_fanny.boitier), None si non suivi."""
    req = urllib.request.Request(f"{_FS_BASE}/meta/stock_fanny",
                                 headers={"Authorization": f"Bearer {id_token}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            doc = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return None
        raise
    v = doc.get("fields", {}).get("boitier")
    return fc._from_firestore(v) if v else None


def _fetch_license_doc(uid: str, id_token: str) -> dict:
    url = f"{_FS_BASE}/licenses/{uid}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {id_token}"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        doc = json.loads(resp.read().decode())
    fields = {k: fc._from_firestore(v) for k, v in doc.get("fields", {}).items()}
    fields["_uid"] = uid
    return fields


# ---------------------------------------------------------------
# Cache admin
# ---------------------------------------------------------------

def _load_admin_cache() -> dict:
    if os.path.exists(ADMIN_CACHE):
        try:
            with open(ADMIN_CACHE) as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _save_admin_cache(email: str, refresh_token: str):
    try:
        with open(ADMIN_CACHE, "w") as f:
            json.dump({"email": email, "refresh_token": refresh_token}, f)
    except Exception:
        pass


def _clear_admin_cache():
    try:
        os.remove(ADMIN_CACHE)
    except Exception:
        pass


def _token_seconds_left(id_token: str) -> float:
    """
    Secondes restant avant l'expiration d'un ID token Firebase (JWT non vérifié :
    on lit juste la charge utile, la validation est l'affaire du serveur).

    Renvoie 0 si le jeton est vide ou illisible - mieux vaut renouveler pour rien
    que d'envoyer un jeton mort et récolter un « HTTP Error 401: Unauthorized ».
    """
    if not id_token:
        return 0.0
    try:
        import base64
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload))["exp"]
        return float(exp) - time.time()
    except Exception:
        return 0.0


def _token_is_wellformed(id_token: str) -> bool:
    """
    Le jeton a-t-il seulement la forme d'un JWT (3 segments, charge utile
    lisible) ? Distinction utile car Firestore ne répond pas la même chose :

      * jeton absent / tronqué / « None »  -> 401 UNAUTHENTICATED
      * jeton bien formé mais périmé       -> 403 PERMISSION_DENIED

    Autrement dit un « HTTP Error 401 » ne veut PAS dire « session expirée » :
    il veut dire qu'on a envoyé autre chose qu'un jeton.
    """
    return bool(id_token) and isinstance(id_token, str) \
        and id_token.count(".") == 2 and _token_seconds_left(id_token) != 0.0


# ---------------------------------------------------------------
# Worker thread générique
# ---------------------------------------------------------------

class _Invoker(QObject):
    """Relais avec affinité thread principal : garantit que les callbacks
    on_success/on_error s'exécutent dans le thread GUI (et pas le worker).

    Sans ça, un signal connecté à un lambda nu (sans QObject de contexte) est
    délivré en connexion directe -> le callback tourne dans le thread worker,
    et toucher un widget Qt (QMessageBox…) depuis là fait planter l'appli.
    """
    def __init__(self, parent, cb):
        super().__init__(parent)   # affinité = thread du parent (GUI)
        self._cb = cb

    @Slot(object)
    def invoke(self, arg):
        if self._cb:
            self._cb(arg)


class _BoitierBridge(QObject):
    """Relais du thread d'initialisation des boîtiers vers l'onglet Boîtiers :
    les signaux émis depuis le thread de travail sont livrés dans le thread GUI."""
    line  = Signal(str)
    saved = Signal(str)
    done  = Signal()


class _Worker(QObject):
    success = Signal(object)
    error   = Signal(str)

    def __init__(self, fn, args, kwargs):
        super().__init__()
        self._fn     = fn
        self._args   = args
        self._kwargs = kwargs

    def run(self):
        try:
            result = self._fn(*self._args, **self._kwargs)
            self.success.emit(result)
        except Exception as exc:
            self.error.emit(str(exc))


def _run_async(parent, fn, *args, on_success=None, on_error=None, **kwargs):
    """Lance fn(*args) dans un QThread séparé pour ne pas bloquer l'UI."""
    thread = QThread()
    worker = _Worker(fn, args, kwargs)
    worker.moveToThread(thread)
    thread.started.connect(worker.run)
    # On route les callbacks via des _Invoker parentés à `parent` (thread GUI)
    # pour qu'ils s'exécutent bien dans le thread principal (connexion queued),
    # et pas dans le worker (sinon crash dès qu'on touche un widget Qt).
    if on_success:
        succ_inv = _Invoker(parent, on_success)
        worker.success.connect(succ_inv.invoke)
    if on_error:
        err_inv = _Invoker(parent, on_error)
        worker.error.connect(err_inv.invoke)
    worker.success.connect(thread.quit)
    worker.error.connect(thread.quit)
    # deleteLater garantit la destruction dans le bon thread (évite le warning cross-thread)
    thread.finished.connect(worker.deleteLater)
    thread.finished.connect(thread.deleteLater)
    if not hasattr(parent, "_async_threads"):
        parent._async_threads = []
    parent._async_threads.append((thread, worker))
    thread.finished.connect(lambda: _gc_thread(parent, thread))
    thread.start()


def _gc_thread(parent, thread):
    if hasattr(parent, "_async_threads"):
        parent._async_threads = [(t, w) for t, w in parent._async_threads if t is not thread]


# ---------------------------------------------------------------
# LoginDialog
# ---------------------------------------------------------------

class LoginDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("MyStrow Admin - Connexion")
        self.setFixedSize(360, 290)
        self.id_token      = None
        self.refresh_token = None
        self.email         = None
        self._build_ui()

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 32, 32, 32)
        lay.setSpacing(14)

        title = QLabel("MyStrow - Admin")
        title.setAlignment(Qt.AlignCenter)
        title.setFont(QFont("Segoe UI", 16, QFont.Bold))
        title.setStyleSheet(f"color: {ACCENT};")
        lay.addWidget(title)

        sub = QLabel("Connexion administrateur")
        sub.setAlignment(Qt.AlignCenter)
        sub.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        lay.addWidget(sub)
        lay.addSpacing(4)

        self.email_edit = QLineEdit()
        self.email_edit.setPlaceholderText("Email admin")
        self.email_edit.setMinimumHeight(38)
        lay.addWidget(self.email_edit)

        self.pwd_edit = QLineEdit()
        self.pwd_edit.setPlaceholderText("Mot de passe")
        self.pwd_edit.setEchoMode(QLineEdit.Password)
        self.pwd_edit.setMinimumHeight(38)
        self.pwd_edit.returnPressed.connect(self._on_login)
        lay.addWidget(self.pwd_edit)

        self.err_label = QLabel("")
        self.err_label.setStyleSheet(f"color: {RED}; font-size: 11px;")
        self.err_label.setAlignment(Qt.AlignCenter)
        self.err_label.setWordWrap(True)
        self.err_label.setMinimumHeight(16)
        lay.addWidget(self.err_label)

        self.btn_login = QPushButton("Se connecter")
        self.btn_login.setMinimumHeight(40)
        self.btn_login.setStyleSheet(_BTN_PRIMARY)
        self.btn_login.clicked.connect(self._on_login)
        lay.addWidget(self.btn_login)

        self.btn_forgot = QPushButton("Mot de passe oublié ?")
        self.btn_forgot.setFlat(True)
        self.btn_forgot.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px; border: none; background: transparent;")
        self.btn_forgot.setCursor(Qt.PointingHandCursor)
        self.btn_forgot.clicked.connect(self._on_forgot)
        lay.addWidget(self.btn_forgot, alignment=Qt.AlignCenter)

    def _on_forgot(self):
        email = self.email_edit.text().strip()
        if not email:
            self.err_label.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
            self.err_label.setText("Entrez votre email ci-dessus puis cliquez à nouveau.")
            return
        self.btn_forgot.setEnabled(False)
        self.err_label.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        self.err_label.setText("Envoi en cours…")
        _run_async(
            self, fc.send_password_reset, email,
            on_success=lambda _: self._on_reset_sent(email),
            on_error=self._on_reset_err,
        )

    def _on_reset_sent(self, email: str):
        self.btn_forgot.setEnabled(True)
        self.err_label.setStyleSheet(f"color: #4CAF50; font-size: 11px;")
        self.err_label.setText(f"Email de réinitialisation envoyé à {email}")

    def _on_reset_err(self, msg: str):
        self.btn_forgot.setEnabled(True)
        self.err_label.setStyleSheet(f"color: {RED}; font-size: 11px;")
        self.err_label.setText(msg)

    def _on_login(self):
        email = self.email_edit.text().strip()
        pwd   = self.pwd_edit.text()
        if not email or not pwd:
            self.err_label.setText("Veuillez remplir tous les champs.")
            return
        self.btn_login.setEnabled(False)
        self.btn_login.setText("Connexion…")
        self.err_label.setText("")
        _run_async(
            self, fc.sign_in, email, pwd,
            on_success=self._on_ok,
            on_error=self._on_err,
        )

    def _on_ok(self, auth):
        _save_admin_cache(auth["email"], auth["refresh_token"])
        self.id_token      = auth["id_token"]
        self.refresh_token = auth["refresh_token"]
        self.email         = auth["email"]
        self.accept()

    def _on_err(self, msg):
        self.err_label.setStyleSheet(f"color: {RED}; font-size: 11px;")
        self.err_label.setText(msg)
        self.btn_login.setEnabled(True)
        self.btn_login.setText("Se connecter")


# ---------------------------------------------------------------
# CreateClientDialog
# ---------------------------------------------------------------

class CreateClientDialog(QDialog):
    client_created = Signal()

    def __init__(self, id_token: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Nouveau client")
        self.setFixedSize(420, 310)
        self._id_token = id_token
        self._build_ui()

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 28, 28, 28)
        lay.setSpacing(14)

        title = QLabel("Créer un nouveau client")
        title.setFont(QFont("Segoe UI", 13, QFont.Bold))
        lay.addWidget(title)

        lay.addWidget(QLabel("Email du client :"))
        self.email_edit = QLineEdit()
        self.email_edit.setPlaceholderText("client@example.com")
        self.email_edit.setMinimumHeight(36)
        self.email_edit.textChanged.connect(self._update_summary)
        lay.addWidget(self.email_edit)

        dur_lay = QHBoxLayout()
        dur_lay.addWidget(QLabel("Durée de la licence :"))
        self.days_combo = QComboBox()
        for days, label in [(5, "5 jours"), (7, "1 semaine"), (14, "2 semaines"),
                            (30, "1 mois"), (90, "3 mois"), (180, "6 mois (défaut)"), (360, "12 mois")]:
            self.days_combo.addItem(label, days)
        self.days_combo.setCurrentIndex(5)
        self.days_combo.currentIndexChanged.connect(self._update_summary)
        dur_lay.addWidget(self.days_combo)
        lay.addLayout(dur_lay)

        self.summary_lbl = QLabel("")
        self.summary_lbl.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        self.summary_lbl.setWordWrap(True)
        lay.addWidget(self.summary_lbl)
        self._update_summary()

        self.err_label = QLabel("")
        self.err_label.setStyleSheet(f"color: {RED}; font-size: 11px;")
        self.err_label.setWordWrap(True)
        self.err_label.setMinimumHeight(16)
        lay.addWidget(self.err_label)

        btns = QHBoxLayout()
        btn_cancel = QPushButton("Annuler")
        btn_cancel.setStyleSheet(_BTN_SECONDARY)
        btn_cancel.clicked.connect(self.reject)
        self.btn_ok = QPushButton("Créer le client")
        self.btn_ok.setStyleSheet(_BTN_PRIMARY)
        self.btn_ok.clicked.connect(self._on_create)
        btns.addWidget(btn_cancel)
        btns.addWidget(self.btn_ok)
        lay.addLayout(btns)

    def _update_summary(self):
        days   = self.days_combo.currentData()
        label  = self.days_combo.currentText().replace(" (défaut)", "")
        expiry = _expiry_from_days(days)
        self.summary_lbl.setText(
            f"Licence {label} - expire le {_fmt_date(expiry)}\n"
            "Un email de définition de mot de passe sera envoyé automatiquement."
        )

    def _on_create(self):
        email = self.email_edit.text().strip()
        days  = self.days_combo.currentData()
        if not email or "@" not in email:
            self.err_label.setText("Adresse email invalide.")
            return
        self.btn_ok.setEnabled(False)
        self.btn_ok.setText("Création en cours…")
        self.err_label.setText("")
        _run_async(
            self, self._do_create, email, days,
            on_success=self._on_ok,
            on_error=self._on_err,
        )

    def _do_create(self, email: str, days: int) -> str:
        expiry   = _expiry_from_days(days)
        temp_pwd = _generate_temp_password()
        auth     = fc.sign_up(email, temp_pwd)
        uid      = auth["uid"]
        fields   = {k: fc._to_firestore(v) for k, v in {
            "email":       email,
            "plan":        "license",
            "expiry_utc":  expiry,
            "created_utc": datetime.now(timezone.utc).timestamp(),
            "machines":    [],
        }.items()}
        _patch_firestore(f"licenses/{uid}", fields, self._id_token)  # token admin
        email_sender.send_welcome(email, expiry, temp_pwd)
        return email

    def _on_ok(self, email: str):
        self.client_created.emit()
        QMessageBox.information(
            self, "Client créé",
            f"Compte créé pour {email}.\n"
            "Un email de définition de mot de passe a été envoyé."
        )
        self.accept()

    def _on_err(self, msg: str):
        self.err_label.setText(msg)
        self.btn_ok.setEnabled(True)
        self.btn_ok.setText("Créer le client")


# ---------------------------------------------------------------
# RenewDialog
# ---------------------------------------------------------------

class RenewDialog(QDialog):
    renewed = Signal()

    def __init__(self, client: dict, id_token: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Renouveler la licence")
        self.setFixedSize(420, 320)
        self._client   = client
        self._id_token = id_token
        self._build_ui()

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 28, 28, 28)
        lay.setSpacing(14)

        title = QLabel("Renouveler / modifier la licence")
        title.setFont(QFont("Segoe UI", 13, QFont.Bold))
        lay.addWidget(title)

        email       = self._client.get("email", "?")
        current_exp = self._client.get("expiry_utc", 0)
        now         = datetime.now(timezone.utc).timestamp()
        if current_exp > now:
            days_left = int((current_exp - now) / 86400)
            exp_str   = f"{_fmt_date(current_exp)} ({days_left}j restants)"
        else:
            exp_str   = f"{_fmt_date(current_exp)} (EXPIRÉ)"

        info = QLabel(f"Client : <b>{email}</b><br>Expiration actuelle : {exp_str}")
        info.setTextFormat(Qt.RichText)
        info.setStyleSheet(f"color: {TEXT_DIM};")
        lay.addWidget(info)

        dur_lay = QHBoxLayout()
        dur_lay.addWidget(QLabel("Prolonger de :"))
        self.months_combo = QComboBox()
        for months, label in [(1, "1 mois"), (3, "3 mois"), (6, "6 mois"), (12, "12 mois")]:
            self.months_combo.addItem(label, months)
        self.months_combo.setCurrentIndex(2)
        self.months_combo.currentIndexChanged.connect(self._on_combo_changed)
        dur_lay.addWidget(self.months_combo)
        dur_lay.addStretch()
        lay.addLayout(dur_lay)

        date_lay = QHBoxLayout()
        date_lay.addWidget(QLabel("Ou date exacte :"))
        self.date_edit = QLineEdit()
        self.date_edit.setPlaceholderText("JJ/MM/AAAA")
        self.date_edit.setMaximumWidth(130)
        self.date_edit.textChanged.connect(self._on_date_changed)
        date_lay.addWidget(self.date_edit)
        date_lay.addStretch()
        lay.addLayout(date_lay)

        self.summary_lbl = QLabel("")
        self.summary_lbl.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        lay.addWidget(self.summary_lbl)

        self.err_label = QLabel("")
        self.err_label.setStyleSheet(f"color: {RED}; font-size: 11px;")
        self.err_label.setMinimumHeight(16)
        lay.addWidget(self.err_label)

        self._update_summary()

        btns = QHBoxLayout()
        btn_cancel = QPushButton("Annuler")
        btn_cancel.setStyleSheet(_BTN_SECONDARY)
        btn_cancel.clicked.connect(self.reject)
        self.btn_ok = QPushButton("Enregistrer")
        self.btn_ok.setStyleSheet(_BTN_GREEN)
        self.btn_ok.clicked.connect(self._on_renew)
        btns.addWidget(btn_cancel)
        btns.addWidget(self.btn_ok)
        lay.addLayout(btns)

    def _parse_date_field(self) -> float | None:
        """Retourne un timestamp UTC si la date saisie est valide, sinon None."""
        txt = self.date_edit.text().strip()
        if not txt:
            return None
        try:
            dt = datetime.strptime(txt, "%d/%m/%Y").replace(
                hour=23, minute=59, second=59, tzinfo=timezone.utc
            )
            return dt.timestamp()
        except ValueError:
            return None

    def _on_combo_changed(self):
        self.date_edit.blockSignals(True)
        self.date_edit.clear()
        self.date_edit.blockSignals(False)
        self._update_summary()

    def _on_date_changed(self):
        self._update_summary()

    def _update_summary(self):
        exact = self._parse_date_field()
        if exact is not None:
            self.summary_lbl.setText(f"Nouvelle expiration : {_fmt_date(exact)}")
            self.err_label.setText("")
        elif self.date_edit.text().strip():
            self.summary_lbl.setText("")
            self.err_label.setText("Format attendu : JJ/MM/AAAA")
        else:
            months      = self.months_combo.currentData()
            current_exp = self._client.get("expiry_utc", 0)
            now         = datetime.now(timezone.utc).timestamp()
            base        = max(current_exp, now)
            new_expiry  = _expiry_from_months(months, base)
            self.summary_lbl.setText(f"Nouvelle expiration : {_fmt_date(new_expiry)}")
            self.err_label.setText("")

    def _on_renew(self):
        if self.date_edit.text().strip() and self._parse_date_field() is None:
            self.err_label.setText("Format attendu : JJ/MM/AAAA")
            return
        months = self.months_combo.currentData()
        exact  = self._parse_date_field()
        self.btn_ok.setEnabled(False)
        self.btn_ok.setText("Enregistrement…")
        self.err_label.setText("")
        _run_async(
            self, self._do_renew, (months, exact),
            on_success=self._on_ok,
            on_error=self._on_err,
        )

    def _do_renew(self, args: tuple) -> float:
        months, exact = args
        uid           = self._client["_uid"]
        if exact is not None:
            expiry = exact
        else:
            current_exp = self._client.get("expiry_utc", 0)
            now         = datetime.now(timezone.utc).timestamp()
            base        = max(current_exp, now)
            expiry      = _expiry_from_months(months, base)
        fields = {
            "plan":       fc._to_firestore("license"),
            "expiry_utc": fc._to_firestore(expiry),
        }
        _patch_firestore(
            f"licenses/{uid}", fields, self._id_token,
            mask=["plan", "expiry_utc"],
        )
        return expiry

    def _on_ok(self, expiry: float):
        self.renewed.emit()
        try:
            email_sender.send_renewal(self._client.get("email", ""), expiry)
        except Exception:
            pass
        QMessageBox.information(
            self, "Licence mise à jour",
            f"Expiration enregistrée : {_fmt_date(expiry)}."
        )
        self.accept()

    def _on_err(self, msg: str):
        self.err_label.setText(msg)
        self.btn_ok.setEnabled(True)
        self.btn_ok.setText("Enregistrer")


# ---------------------------------------------------------------
# MachinesDialog
# ---------------------------------------------------------------

class MachinesDialog(QDialog):
    revoked = Signal()

    def __init__(self, client: dict, id_token: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Machines enregistrées")
        self.setFixedSize(500, 300)
        self._client   = client
        self._id_token = id_token
        self._build_ui()

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 24, 24, 24)
        lay.setSpacing(12)

        email = self._client.get("email", "?")
        title = QLabel(f"Machines - {email}")
        title.setFont(QFont("Segoe UI", 12, QFont.Bold))
        lay.addWidget(title)

        self.err_label = QLabel("")
        self.err_label.setStyleSheet(f"color: {RED}; font-size: 11px;")
        self.err_label.setMinimumHeight(16)
        lay.addWidget(self.err_label)

        self.machines_container = QWidget()
        self.machines_lay = QVBoxLayout(self.machines_container)
        self.machines_lay.setContentsMargins(0, 0, 0, 0)
        self.machines_lay.setSpacing(8)
        lay.addWidget(self.machines_container)

        lay.addStretch()

        btn_close = QPushButton("Fermer")
        btn_close.setStyleSheet(_BTN_SECONDARY)
        btn_close.setFixedWidth(100)
        btn_close.clicked.connect(self.accept)
        lay.addWidget(btn_close, alignment=Qt.AlignRight)

        self._populate_machines()

    def _populate_machines(self):
        # Clear existing widgets
        while self.machines_lay.count():
            item = self.machines_lay.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()
            else:
                # Layout item - clean up sub-widgets
                pass

        machines = self._client.get("machines", [])
        if not machines:
            no_mach = QLabel("Aucune machine enregistrée.")
            no_mach.setStyleSheet(f"color: {TEXT_DIM};")
            self.machines_lay.addWidget(no_mach)
            return

        for m in machines:
            if not isinstance(m, dict):
                continue
            mid      = m.get("id", "?")
            act_at   = m.get("activated_at", 0)
            act_str  = _fmt_date(act_at) if act_at else "?"
            short_id = mid[:8] + "…"

            row_widget = QWidget()
            row_layout = QHBoxLayout(row_widget)
            row_layout.setContentsMargins(0, 0, 0, 0)

            lbl = QLabel(f"<b>{short_id}</b>&nbsp;&nbsp;-&nbsp;&nbsp;activée le {act_str}")
            lbl.setTextFormat(Qt.RichText)
            lbl.setStyleSheet(f"color: {TEXT_DIM};")
            row_layout.addWidget(lbl)
            row_layout.addStretch()

            btn_rev = QPushButton("Révoquer")
            btn_rev.setStyleSheet(_BTN_RED)
            btn_rev.setFixedWidth(90)
            btn_rev.clicked.connect(lambda checked, machine_id=mid: self._on_revoke(machine_id))
            row_layout.addWidget(btn_rev)

            self.machines_lay.addWidget(row_widget)

    def _on_revoke(self, machine_id: str):
        reply = QMessageBox.question(
            self, "Confirmer la révocation",
            f"Révoquer la machine {machine_id[:8]}… ?\n\n"
            "L'utilisateur devra se reconnecter sur cet appareil.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        self.err_label.setText("")
        _run_async(
            self, fc.remove_machine,
            self._client["_uid"], self._id_token, machine_id,
            on_success=lambda _: self._after_revoke(),
            on_error=self._on_revoke_err,
        )

    def _after_revoke(self):
        self.revoked.emit()
        _run_async(
            self, _fetch_license_doc,
            self._client["_uid"], self._id_token,
            on_success=self._on_client_refreshed,
            on_error=lambda e: self.err_label.setText(f"Rafraîchissement impossible : {e}"),
        )

    def _on_client_refreshed(self, updated_client: dict):
        self._client = updated_client
        self._populate_machines()

    def _on_revoke_err(self, msg: str):
        self.err_label.setText(f"Erreur : {msg}")


# ---------------------------------------------------------------
# OflSyncWorker + OflSyncDialog
# ---------------------------------------------------------------

_OFL_ZIP_URL = (
    "https://github.com/OpenLightingProject/open-fixture-library"
    "/archive/refs/heads/master.zip"
)
_OFL_BATCH = 50


class OflSyncWorker(QObject):
    """
    Télécharge le ZIP GitHub d'Open Fixture Library (~50 Mo),
    parse toutes les fixtures JSON via ofl_parser, uploade par lots
    via la CF gdtf_upload. Tourne dans un QThread séparé.
    """
    progress = Signal(int, int, str)   # (done, total, message)
    finished = Signal(dict)
    error    = Signal(str)

    def __init__(self, id_token: str = ""):
        super().__init__()
        self._stop = False
        self._id_token = id_token

    def stop(self):
        self._stop = True

    def run(self):
        try:
            result = self._do_sync()
            self.finished.emit(result)
        except Exception as exc:
            self.error.emit(str(exc))

    def _do_sync(self) -> dict:
        import io as _io
        import zipfile as _zf
        import ofl_parser

        # ── 0. Vérifier que le secret est configuré ────────────────────────
        if not _GDTF_SYNC_SECRET:
            raise Exception(
                "GDTF_SYNC_SECRET manquant.\n\n"
                "Créez le fichier gdtf_config.py à côté de admin_panel.py :\n"
                "  GDTF_SYNC_SECRET = 'votre_secret'\n\n"
                "Ce secret doit correspondre à la variable Firebase :\n"
                "  firebase functions:secrets:set GDTF_SYNC_SECRET"
            )

        # ── 1. Téléchargement du ZIP OFL (~50 Mo) ─────────────────────────
        self.progress.emit(0, 0, "Téléchargement du ZIP Open Fixture Library…")
        req = urllib.request.Request(
            _OFL_ZIP_URL,
            headers={"User-Agent": "MyStrow-Admin/1.0"},
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            zip_bytes = resp.read()
        self.progress.emit(0, 0, f"ZIP téléchargé ({len(zip_bytes) // 1024} Ko) - extraction…")

        zf = _zf.ZipFile(_io.BytesIO(zip_bytes))

        # ── 2. Lire manufacturers.json ─────────────────────────────────────
        mfr_names: dict = {}
        for name in zf.namelist():
            if name.endswith("fixtures/manufacturers.json"):
                raw_mfr = json.loads(zf.read(name).decode("utf-8"))
                # {"robe": {"name": "Robe", ...}, ...}
                for key, val in raw_mfr.items():
                    if isinstance(val, dict):
                        mfr_names[key] = val.get("name", key)
                break

        # ── 3. Collecter tous les fichiers fixture JSON ────────────────────
        fixture_entries = []
        for member in zf.namelist():
            # open-fixture-library-master/fixtures/{mfr}/{fixture}.json
            parts = member.replace("\\", "/").split("/")
            if (len(parts) == 4
                    and parts[1] == "fixtures"
                    and not parts[2].startswith("$")
                    and member.endswith(".json")
                    and parts[3] != ""):
                fixture_entries.append((parts[2], parts[3][:-5], member))

        total = len(fixture_entries)
        self.progress.emit(0, total, f"{total} fixtures trouvées - parsing…")

        done   = 0
        errors = []
        upload_batch = []

        def _flush_batch():
            if not upload_batch:
                return
            payload = json.dumps({"fixtures": upload_batch}).encode("utf-8")
            r_req = urllib.request.Request(
                _GDTF_UPLOAD_URL,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self._id_token}",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(r_req, timeout=120) as r_resp:
                    r = json.loads(r_resp.read().decode())
            except urllib.error.HTTPError as e:
                body = ""
                try:
                    body = e.read().decode("utf-8", errors="replace")
                    err_data = json.loads(body)
                    body = err_data.get("error", body)
                except Exception:
                    pass
                if e.code == 403:
                    raise Exception(
                        f"Accès refusé (403) - {body or 'Secret invalide ou non configuré'}\n\n"
                        f"Vérifiez que GDTF_SYNC_SECRET est identique dans gdtf_config.py "
                        f"et dans Firebase (firebase functions:secrets:set GDTF_SYNC_SECRET)."
                    )
                raise Exception(f"HTTP {e.code} - {body or e.reason}")
            if not r.get("ok"):
                raise Exception(r.get("error", "Upload batch échoué"))
            upload_batch.clear()

        for mfr_key, fix_key, member in fixture_entries:
            if self._stop:
                break
            try:
                raw = zf.read(member)
                mfr_name = mfr_names.get(mfr_key, mfr_key)
                parsed = ofl_parser.parse_ofl_json(raw, mfr_key, fix_key, mfr_name)
                upload_batch.append(parsed)
                done += 1
                self.progress.emit(done, total, f"✅ {mfr_name} - {parsed['name']}")
                if len(upload_batch) >= _OFL_BATCH:
                    _flush_batch()
            except Exception as exc:
                err_msg = f"{mfr_key}/{fix_key}: {exc}"
                errors.append(err_msg)
                self.progress.emit(done, total, f"⚠ {err_msg}")

        if not self._stop:
            try:
                _flush_batch()
            except Exception as exc:
                errors.append(f"Erreur upload final : {exc}")

        return {"done": done, "total": total, "stopped": self._stop, "errors": errors}


class OflSyncDialog(QDialog):
    """
    Télécharge le ZIP GitHub OFL, parse toutes les fixtures et
    uploade les profils complets dans Firestore via gdtf_upload CF.
    """

    def __init__(self, parent=None, id_token: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Open Fixture Library - Sync Firestore")
        self.setMinimumSize(640, 520)
        self._id_token = id_token
        self._thread = None
        self._worker = None
        self._build_ui()

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(10)

        title = QLabel("Sync Open Fixture Library → Firestore")
        title.setFont(QFont("Segoe UI", 14, QFont.Bold))
        title.setStyleSheet(f"color: {ACCENT};")
        lay.addWidget(title)

        sub = QLabel(
            "Télécharge le ZIP GitHub d'Open Fixture Library (~50 Mo), parse ~5 000 fixtures "
            "JSON et uploade les profils complets dans Firestore. "
            "Durée estimée : 5–15 minutes selon la connexion."
        )
        sub.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        sub.setWordWrap(True)
        lay.addWidget(sub)

        # Progress
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setVisible(False)
        self.progress.setFixedHeight(6)
        self.progress.setStyleSheet(
            f"QProgressBar {{ border:none; background:#2a2a2a; border-radius:3px; }}"
            f"QProgressBar::chunk {{ background:{ACCENT}; border-radius:3px; }}"
        )
        lay.addWidget(self.progress)

        self.status_lbl = QLabel("Prêt.")
        self.status_lbl.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        lay.addWidget(self.status_lbl)

        # Log
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(QFont("Consolas", 9))
        self.log.setStyleSheet(
            f"background: {BG_PANEL}; color: {TEXT_DIM}; border: 1px solid #2a2a2a; border-radius:4px;"
        )
        lay.addWidget(self.log)

        # Buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.btn_start = QPushButton("▶  Lancer la sync OFL")
        self.btn_start.setStyleSheet(_BTN_PRIMARY)
        self.btn_start.setFixedHeight(34)
        self.btn_start.clicked.connect(self._start)
        btn_row.addWidget(self.btn_start)

        self.btn_stop = QPushButton("⏹  Arrêter")
        self.btn_stop.setStyleSheet(_BTN_SECONDARY)
        self.btn_stop.setFixedHeight(34)
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop)
        btn_row.addWidget(self.btn_stop)

        btn_row.addStretch()

        btn_close = QPushButton("Fermer")
        btn_close.setStyleSheet(_BTN_SECONDARY)
        btn_close.setFixedHeight(34)
        btn_close.clicked.connect(self.reject)
        btn_row.addWidget(btn_close)

        lay.addLayout(btn_row)

    def _append_log(self, msg: str, color: str = None):
        if color:
            self.log.append(f'<span style="color:{color};">{msg}</span>')
        else:
            self.log.append(msg)

    def _start(self):
        if not self._id_token:
            self._append_log("❌ Token manquant - relancez l'admin panel.", RED)
            return

        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.progress.setRange(0, 0)
        self.progress.setVisible(True)
        self.status_lbl.setText("Démarrage…")
        self._append_log("▶ Démarrage de la sync OFL…")

        self._worker = OflSyncWorker(id_token=self._id_token)
        self._thread = QThread()
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_done)
        self._worker.error.connect(self._on_error)
        self._worker.finished.connect(self._thread.quit)
        self._worker.error.connect(self._thread.quit)
        self._thread.start()

    def _stop(self):
        if self._worker:
            self._worker.stop()
        self.btn_stop.setEnabled(False)
        self._append_log("⏸ Arrêt demandé…", "#e67e22")

    def _on_progress(self, done: int, total: int, msg: str):
        if total > 0:
            self.progress.setRange(0, total)
            self.progress.setValue(done)
        self.status_lbl.setText(f"{done} / {total}" if total > 0 else msg[:60])
        color = RED if "⚠" in msg else "#2ecc71" if "✅" in msg else TEXT_DIM
        self._append_log(msg, color)

    def _on_done(self, result: dict):
        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.progress.setRange(0, 1)
        self.progress.setValue(1)
        done    = result["done"]
        total   = result["total"]
        errors  = result["errors"]
        stopped = result.get("stopped", False)
        label   = "Interrompu" if stopped else "Terminé"
        self.status_lbl.setText(f"{label} - {done}/{total} fixtures uploadées")
        self._append_log(
            f"{'⏸' if stopped else '✅'} {label} - {done}/{total} fixtures uploadées",
            "#e67e22" if stopped else "#2ecc71",
        )
        if errors:
            self._append_log(f"⚠ {len(errors)} erreur(s) :", "#e67e22")
            for e in errors[:20]:
                self._append_log(f"  {e}", "#e67e22")

    def _on_error(self, msg: str):
        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.progress.setVisible(False)
        self.status_lbl.setText("Erreur.")
        self._append_log(f"❌ Erreur : {msg}", RED)


# GdtfSyncDialog
# ---------------------------------------------------------------

class GdtfUploadDialog(QDialog):
    """
    Dialog d'import de fichiers .gdtf / .mystrow vers Firestore.
    Parse les fichiers localement puis les envoie via la CF gdtf_upload.
    """

    # Index des colonnes de la table
    COL_STATUS, COL_NAME, COL_MFR, COL_TYPE, COL_GROUP, COL_MODES = range(6)

    def __init__(self, parent=None, id_token: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Importer fixtures vers Firestore")
        self.setMinimumSize(880, 560)
        self._id_token = id_token
        self._parsed: list = []   # liste de dicts fixture parsés (ceux qui partiront)
        # Aligné 1:1 sur les lignes de la table : dict fixture, ou None pour une
        # ligne en erreur. Les dicts sont les MÊMES objets que dans _parsed, donc
        # une édition via la table se répercute directement sur l'upload.
        self._row_fx: list = []
        self._loading = False     # garde anti-réentrance pendant le remplissage
        self._thread = None
        self._worker = None
        self._build_ui()

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(10)

        title = QLabel("Importer fixtures vers Firestore")
        title.setFont(QFont("Segoe UI", 14, QFont.Bold))
        title.setStyleSheet(f"color: {ACCENT};")
        lay.addWidget(title)

        sub = QLabel(
            "Formats acceptés : .xml (GrandMA2/3) · .mystrow - "
            "parsés localement puis uploadés dans Firestore avec profil complet."
        )
        sub.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        sub.setWordWrap(True)
        lay.addWidget(sub)

        # Boutons choisir fichiers / dossier
        pick_row = QHBoxLayout()
        pick_row.setSpacing(6)

        btn_pick = QPushButton("📂  Fichiers…")
        btn_pick.setStyleSheet(_BTN_PRIMARY)
        btn_pick.setFixedHeight(32)
        btn_pick.setToolTip("Sélectionner des fichiers .xml / .mystrow")
        btn_pick.clicked.connect(self._on_pick_files)
        pick_row.addWidget(btn_pick)

        btn_folder = QPushButton("📁  Dossier…")
        btn_folder.setStyleSheet(_BTN_SECONDARY)
        btn_folder.setFixedHeight(32)
        btn_folder.setToolTip("Charger tous les .xml / .mystrow d'un dossier")
        btn_folder.clicked.connect(self._on_pick_folder)
        pick_row.addWidget(btn_folder)

        self.lbl_count = QLabel("Aucun fichier sélectionné")
        self.lbl_count.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        pick_row.addWidget(self.lbl_count)
        pick_row.addStretch()

        btn_clear = QPushButton("✕  Vider")
        btn_clear.setStyleSheet(_BTN_SECONDARY)
        btn_clear.setFixedHeight(28)
        btn_clear.clicked.connect(self._on_clear)
        pick_row.addWidget(btn_clear)
        lay.addLayout(pick_row)

        # Table des fixtures parsées - éditable avant upload
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["Statut", "Nom", "Fabricant", "Type", "Groupe", "Modes"]
        )
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(self.COL_STATUS, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(self.COL_NAME,   QHeaderView.Stretch)
        hdr.setSectionResizeMode(self.COL_MFR,    QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(self.COL_TYPE,   QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(self.COL_GROUP,  QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(self.COL_MODES,  QHeaderView.Stretch)
        # Nom / Fabricant éditables in-place ; Type / Groupe via combos ;
        # Modes via le formulaire complet (double-clic).
        self.table.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setMinimumHeight(160)
        self.table.verticalHeader().setVisible(False)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        lay.addWidget(self.table)

        hint = QLabel(
            "✏️ Double-clic sur <b>Nom</b> / <b>Fabricant</b> pour corriger · "
            "<b>Type</b> et <b>Groupe</b> via les listes · double-clic sur "
            "<b>Modes</b> pour éditer les canaux. Les modifications sont "
            "envoyées telles quelles à l'upload."
        )
        hint.setStyleSheet(f"color: {TEXT_DIM}; font-size: 10px;")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        # Actions sur la ligne sélectionnée
        row_act = QHBoxLayout()
        row_act.setSpacing(6)

        self.btn_edit = QPushButton("✏️  Éditer le profil…")
        self.btn_edit.setStyleSheet(_BTN_SECONDARY)
        self.btn_edit.setFixedHeight(28)
        self.btn_edit.setToolTip(
            "Ouvrir le formulaire complet (modes, canaux, valeurs par défaut)"
        )
        self.btn_edit.setEnabled(False)
        self.btn_edit.clicked.connect(self._on_edit_selected)
        row_act.addWidget(self.btn_edit)

        self.btn_remove = QPushButton("🗑  Retirer du lot")
        self.btn_remove.setStyleSheet(_BTN_SECONDARY)
        self.btn_remove.setFixedHeight(28)
        self.btn_remove.setToolTip("Exclure la/les fixture(s) sélectionnée(s) de l'upload")
        self.btn_remove.setEnabled(False)
        self.btn_remove.clicked.connect(self._on_remove_selected)
        row_act.addWidget(self.btn_remove)

        row_act.addStretch()
        lay.addLayout(row_act)

        self.table.itemSelectionChanged.connect(self._on_selection_changed)

        # Log
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(QFont("Consolas", 9))
        self.log.setMaximumHeight(120)
        self.log.setStyleSheet(
            f"background: {BG_PANEL}; color: {TEXT_DIM}; border: 1px solid #2a2a2a; border-radius:4px;"
        )
        lay.addWidget(self.log)

        # Progress + status
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.progress.setFixedHeight(5)
        self.progress.setStyleSheet(
            f"QProgressBar {{ border:none; background:#2a2a2a; border-radius:2px; }}"
            f"QProgressBar::chunk {{ background:{ACCENT}; border-radius:2px; }}"
        )
        lay.addWidget(self.progress)

        self.status_lbl = QLabel("")
        self.status_lbl.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        lay.addWidget(self.status_lbl)

        # Boutons bas
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.btn_upload = QPushButton("📤  Uploader vers Firestore")
        self.btn_upload.setStyleSheet(_BTN_PRIMARY)
        self.btn_upload.setFixedHeight(34)
        self.btn_upload.setEnabled(False)
        self.btn_upload.clicked.connect(self._on_upload)
        btn_row.addWidget(self.btn_upload)

        btn_row.addStretch()

        btn_close = QPushButton("Fermer")
        btn_close.setStyleSheet(_BTN_SECONDARY)
        btn_close.setFixedHeight(34)
        btn_close.clicked.connect(self.reject)
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)

    # ------------------------------------------------------------------

    def _append_log(self, msg: str, color: str = None):
        if color:
            self.log.append(f'<span style="color:{color};">{msg}</span>')
        else:
            self.log.append(msg)

    def _set_busy(self, busy: bool):
        self.btn_upload.setEnabled(not busy and bool(self._parsed))
        self.table.setEnabled(not busy)
        if busy:
            self.btn_edit.setEnabled(False)
            self.btn_remove.setEnabled(False)
        else:
            self._on_selection_changed()
        self.progress.setVisible(busy)

    def _on_clear(self):
        self._parsed.clear()
        self._row_fx.clear()
        self._loading = True
        self.table.setRowCount(0)
        self._loading = False
        self.lbl_count.setText("Aucun fichier sélectionné")
        self.btn_upload.setEnabled(False)
        self.btn_edit.setEnabled(False)
        self.btn_remove.setEnabled(False)
        self.log.clear()

    _FIXTURE_EXTS = {".mystrow", ".xml", ".qxf"}

    def _on_pick_files(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Choisir des fichiers fixture", "",
            "Fixtures (*.xml *.qxf *.mystrow);;Tous les fichiers (*)"
        )
        if paths:
            self._process_paths(paths)

    def _on_pick_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Choisir un dossier de fixtures")
        if not folder:
            return
        paths = []
        for root, _dirs, files in os.walk(folder):
            for fname in sorted(files):
                if os.path.splitext(fname)[1].lower() in self._FIXTURE_EXTS:
                    paths.append(os.path.join(root, fname))
        if not paths:
            self._append_log(f"⚠ Aucun fichier .xml / .mystrow trouvé dans {folder}", "#e67e22")
            return
        self._append_log(f"📁 {len(paths)} fichier(s) trouvé(s) dans {folder}")
        self._process_paths(paths)

    def _process_paths(self, paths: list):
        from fixture_parser import parse_file
        ok = 0
        self._loading = True
        try:
            for path in paths:
                fname = os.path.basename(path)
                try:
                    fx = parse_file(path)
                    fx["_source_file"] = fname
                    self._parsed.append(fx)
                    self._add_fixture_row(fx)
                    self._append_log(
                        f"✅ {fname}  →  {fx.get('name')} "
                        f"[{fx.get('source','?').upper()}]  "
                        f"({len(fx.get('modes', []))} mode(s))",
                        "#2ecc71",
                    )
                    ok += 1
                except Exception as e:
                    self._add_error_row(fname, str(e))
                    self._append_log(f"❌ {fname}  :  {e}", RED)
        finally:
            self._loading = False

        total = len(self._parsed)
        self.lbl_count.setText(
            f"{total} fixture{'s' if total > 1 else ''} "
            f"({ok}/{len(paths)} parsée{'s' if ok > 1 else ''})"
        )
        self.btn_upload.setEnabled(total > 0)

    # ── Construction / rafraîchissement des lignes ────────────────────────

    def _modes_summary(self, fx: dict) -> str:
        return ", ".join(
            f"{m.get('name', '?')} ({m.get('channelCount', len(m.get('profile', [])))}ch)"
            for m in fx.get("modes", [])
        ) or "- aucun mode -"

    def _add_fixture_row(self, fx: dict):
        """Insère une ligne éditable pour une fixture parsée."""
        from fixture_editor import FIXTURE_TYPES, GROUP_OPTIONS, _NoScrollCombo

        row = self.table.rowCount()
        self.table.insertRow(row)
        self._row_fx.append(fx)

        st = QTableWidgetItem("✅")
        st.setForeground(QColor("#2ecc71"))
        st.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        st.setToolTip(fx.get("_source_file", ""))
        self.table.setItem(row, self.COL_STATUS, st)

        for col, key in ((self.COL_NAME, "name"), (self.COL_MFR, "manufacturer")):
            it = QTableWidgetItem(str(fx.get(key, "")))
            it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsEditable)
            self.table.setItem(row, col, it)

        combo_css = (
            f"QComboBox {{ background: {BG_INPUT}; color: {TEXT};"
            f" border: 1px solid #3a3a3a; border-radius: 3px;"
            f" padding: 2px 6px; font-size: 11px; min-width: 90px; }}"
        )
        for col, key, options, fallback in (
            (self.COL_TYPE,  "fixture_type", FIXTURE_TYPES, FIXTURE_TYPES[0]),
            (self.COL_GROUP, "group",        GROUP_OPTIONS, "face"),
        ):
            combo = _NoScrollCombo()
            combo.addItems(options)
            cur = fx.get(key) or fallback
            if cur not in options:
                # Valeur inconnue venue du parseur : on la garde en tête de liste
                # plutôt que de la remplacer silencieusement.
                combo.insertItem(0, str(cur))
            combo.setCurrentText(str(cur))
            combo.setStyleSheet(combo_css)
            fx[key] = combo.currentText()
            combo.currentTextChanged.connect(
                lambda text, f=fx, k=key: self._on_combo_changed(f, k, text)
            )
            self.table.setCellWidget(row, col, combo)

        md = QTableWidgetItem(self._modes_summary(fx))
        md.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
        md.setToolTip("Double-clic pour éditer les modes et les canaux")
        self.table.setItem(row, self.COL_MODES, md)

    def _add_error_row(self, fname: str, msg: str):
        """Insère une ligne non éditable signalant un fichier non parsé."""
        row = self.table.rowCount()
        self.table.insertRow(row)
        self._row_fx.append(None)
        for col, text in (
            (self.COL_STATUS, "❌"), (self.COL_NAME, fname), (self.COL_MFR, ""),
            (self.COL_TYPE, ""), (self.COL_GROUP, ""), (self.COL_MODES, msg),
        ):
            it = QTableWidgetItem(text)
            it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            if col == self.COL_STATUS:
                it.setForeground(QColor(RED))
            self.table.setItem(row, col, it)

    def _row_of(self, fx: dict) -> int:
        """Ligne courante d'une fixture (comparaison par identité, pas par valeur)."""
        for i, f in enumerate(self._row_fx):
            if f is fx:
                return i
        return -1

    def _mark_edited(self, row: int):
        """Passe le statut de la ligne en « modifié »."""
        if not 0 <= row < self.table.rowCount():
            return
        fx = self._row_fx[row]
        if fx is None:
            return
        fx["_edited"] = True
        it = self.table.item(row, self.COL_STATUS)
        if it is not None:
            it.setText("✏️")
            it.setForeground(QColor(ACCENT))
            it.setToolTip(
                f"{fx.get('_source_file', '')} - modifié localement, "
                f"sera uploadé tel qu'affiché"
            )

    # ── Édition ──────────────────────────────────────────────────────────

    def _on_selection_changed(self):
        rows = {i.row() for i in self.table.selectedIndexes()}
        editable = [r for r in rows if self._row_fx[r] is not None] if rows else []
        self.btn_edit.setEnabled(len(editable) == 1)
        self.btn_remove.setEnabled(bool(rows))

    def _on_item_changed(self, item: QTableWidgetItem):
        """Répercute une édition in-place de Nom / Fabricant dans le dict fixture."""
        if self._loading:
            return
        row, col = item.row(), item.column()
        if not 0 <= row < len(self._row_fx):
            return
        fx = self._row_fx[row]
        if fx is None or col not in (self.COL_NAME, self.COL_MFR):
            return
        key = "name" if col == self.COL_NAME else "manufacturer"
        new = item.text().strip()
        if new == fx.get(key, ""):
            return
        if not new:
            # Nom / fabricant vides refusés par la CF : on restaure l'ancienne valeur.
            self._append_log(
                f"⚠ {'Nom' if key == 'name' else 'Fabricant'} vide refusé - "
                f"valeur précédente restaurée.", ORANGE
            )
            self._loading = True
            item.setText(fx.get(key, ""))
            self._loading = False
            return
        old = fx.get(key, "")
        fx[key] = new
        self._mark_edited(row)
        self._append_log(f"✏️ {key} : « {old} » → « {new} »", ACCENT)

    def _on_combo_changed(self, fx: dict, key: str, text: str):
        if self._loading or fx.get(key) == text:
            return
        old = fx.get(key, "")
        fx[key] = text
        self._mark_edited(self._row_of(fx))
        self._append_log(f"✏️ {key} : « {old} » → « {text} »", ACCENT)

    def _on_cell_double_clicked(self, row: int, col: int):
        # Le double-clic sur la colonne Modes ouvre le formulaire complet ;
        # les autres colonnes gardent l'édition in-place.
        if col == self.COL_MODES and self._row_fx[row] is not None:
            self._edit_row(row)

    def _on_edit_selected(self):
        rows = [r for r in {i.row() for i in self.table.selectedIndexes()}
                if self._row_fx[r] is not None]
        if len(rows) == 1:
            self._edit_row(rows[0])

    def _edit_row(self, row: int):
        """Ouvre _FixtureEditDialog sur la fixture de la ligne et fusionne le retour."""
        fx = self._row_fx[row]
        if fx is None:
            return
        dlg = _FixtureEditDialog(self, fixture=dict(fx))
        if dlg.exec() != QDialog.Accepted:
            return
        res = dlg.get_result()
        if not res:
            return
        # Fusion et pas remplacement : get_result() ne renvoie pas les roues de
        # couleur/gobo ni channel_defaults extraits par le parseur, il ne faut
        # pas les perdre au passage dans l'éditeur.
        fx.update(res)
        self._loading = True
        try:
            self.table.item(row, self.COL_NAME).setText(fx.get("name", ""))
            self.table.item(row, self.COL_MFR).setText(fx.get("manufacturer", ""))
            for col, key in ((self.COL_TYPE, "fixture_type"), (self.COL_GROUP, "group")):
                combo = self.table.cellWidget(row, col)
                if combo is not None:
                    val = str(fx.get(key, ""))
                    if combo.findText(val) < 0:
                        combo.insertItem(0, val)
                    combo.setCurrentText(val)
            self.table.item(row, self.COL_MODES).setText(self._modes_summary(fx))
        finally:
            self._loading = False
        self._mark_edited(row)
        self._append_log(
            f"✏️ Profil édité : {fx.get('name')} - "
            f"{len(fx.get('modes', []))} mode(s), "
            f"{sum(len(m.get('profile', [])) for m in fx.get('modes', []))} canal/canaux",
            ACCENT,
        )

    def _on_remove_selected(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True)
        if not rows:
            return
        self._loading = True
        try:
            for row in rows:
                fx = self._row_fx.pop(row)
                if fx is not None:
                    for i, f in enumerate(self._parsed):
                        if f is fx:
                            self._parsed.pop(i)
                            break
                    self._append_log(f"🗑 Retiré du lot : {fx.get('name', '?')}", TEXT_DIM)
                self.table.removeRow(row)
        finally:
            self._loading = False
        total = len(self._parsed)
        self.lbl_count.setText(
            f"{total} fixture{'s' if total > 1 else ''} prête{'s' if total > 1 else ''}"
            if total else "Aucune fixture"
        )
        self.btn_upload.setEnabled(total > 0)
        self._on_selection_changed()

    def _on_upload(self):
        if not self._parsed:
            return
        if not self._id_token:
            self._append_log("❌ Token manquant - relancez l'admin panel.", RED)
            return

        n = len(self._parsed)
        self._append_log(f"▶ Upload de {n} fixture(s) vers Firestore…")
        self._set_busy(True)
        self.status_lbl.setText("Upload en cours…")
        self.progress.setRange(0, 0)

        _run_async(
            self,
            self._do_upload,
            on_success=self._on_upload_ok,
            on_error=self._on_upload_err,
        )

    def _do_upload(self) -> dict:
        # Nettoyer les clés internes avant envoi
        fixtures_to_send = []
        for fx in self._parsed:
            clean = {k: v for k, v in fx.items() if not k.startswith("_")}
            fixtures_to_send.append(clean)

        payload = json.dumps({"fixtures": fixtures_to_send}).encode("utf-8")
        req = urllib.request.Request(
            _GDTF_UPLOAD_URL,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._id_token}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode()
            except Exception:
                pass
            raise Exception(f"HTTP {e.code}: {body or str(e)}")

    def _on_upload_ok(self, result: dict):
        self._set_busy(False)
        self.progress.setRange(0, 1)
        self.progress.setValue(1)
        written = result.get("written", 0)
        errors  = result.get("errors", [])
        ver     = result.get("newVersion", "?")
        self.status_lbl.setText(f"{written} fixture(s) écrite(s) - v{ver}")
        self._append_log(
            f"✅ Upload OK - {written} fixture(s) dans Firestore (v{ver})"
            + (f" | {len(errors)} erreur(s)" if errors else ""),
            "#2ecc71",
        )
        for err in errors:
            self._append_log(f"  ⚠ {err}", "#e67e22")

    def _on_upload_err(self, msg: str):
        self._set_busy(False)
        self.status_lbl.setText("Erreur upload.")
        self._append_log(f"❌ Erreur : {msg}", RED)


def _publish_pack_async(pack_id: str, pack_data: dict, id_token: str) -> None:
    """Publie un pack de fixtures dans Firestore/fixture_packs (appelé dans un QThread)."""
    import firebase_client as fc
    fc.write_fixture_pack(pack_id, pack_data, id_token)


def _gdtf_to_pack_fixtures(gdtf_fixtures: list) -> list:
    """Convertit des fixtures gdtf_fixtures en entrées pack utilisateur."""
    out = []
    for fx in gdtf_fixtures:
        modes = fx.get("modes") or []
        base = {
            "name":         fx.get("name", ""),
            "manufacturer": fx.get("manufacturer", "Générique"),
            "fixture_type": fx.get("fixture_type", "PAR LED"),
            "group":        fx.get("group", "face"),
        }
        if len(modes) == 1:
            base["profile"] = modes[0].get("profile", [])
            base["modes"]   = modes
            out.append(base)
        elif len(modes) > 1:
            for m in modes:
                entry = dict(base)
                entry["name"]    = f"{base['name']} - {m['name']}"
                entry["profile"] = m.get("profile", [])
                entry["modes"]   = [m]
                out.append(entry)
        else:
            # Pas de modes → essai du champ profile direct
            profile = fx.get("profile", [])
            base["profile"] = profile
            if profile:
                out.append(base)
    return out


class PublishPackDialog(QDialog):
    """Dialog pour nommer et publier les fixtures comme pack utilisateur."""

    def __init__(self, fixture_count: int, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Publier comme pack fixtures")
        self.setMinimumWidth(480)
        self.setModal(True)
        self._result: dict | None = None
        self._build_ui(fixture_count)

    def _build_ui(self, fixture_count: int):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(14)

        title = QLabel("Publier les fixtures comme pack utilisateur")
        title.setFont(QFont("Segoe UI", 13, QFont.Bold))
        title.setStyleSheet(f"color:{ACCENT};")
        lay.addWidget(title)

        info = QLabel(
            f"{fixture_count} fixture(s) seront publiées dans <b>fixture_packs</b> "
            f"sur Firestore et téléchargeables par tous les utilisateurs MyStrow "
            f"(sans connexion requise)."
        )
        info.setWordWrap(True)
        info.setStyleSheet(f"color:{TEXT_DIM}; font-size:11px;")
        lay.addWidget(info)

        def _row(label, widget):
            r = QHBoxLayout()
            lbl = QLabel(label)
            lbl.setFixedWidth(110)
            lbl.setStyleSheet(f"color:{TEXT_DIM}; font-size:12px;")
            r.addWidget(lbl)
            r.addWidget(widget, 1)
            lay.addLayout(r)

        self._name_edit = QLineEdit("MyStrow Library")
        self._name_edit.setFixedHeight(32)
        _row("Nom du pack :", self._name_edit)

        self._id_edit = QLineEdit("mystrow_library")
        self._id_edit.setFixedHeight(32)
        self._id_edit.setToolTip(
            "Identifiant Firestore unique (slug). "
            "Republier avec le même ID incrémente la version."
        )
        _row("ID du pack :", self._id_edit)

        self._desc_edit = QLineEdit("Bibliothèque de fixtures MyStrow")
        self._desc_edit.setFixedHeight(32)
        _row("Description :", self._desc_edit)

        rule_info = QLabel(
            "⚠  Assurez-vous que les règles Firestore autorisent la lecture publique :\n"
            "  match /fixture_packs/{id} { allow read: if true; allow write: if request.auth != null; }"
        )
        rule_info.setWordWrap(True)
        rule_info.setStyleSheet(
            "color:#e67e22; font-size:10px; font-family:Consolas; "
            "background:#1a1200; border:1px solid #443300; border-radius:4px; padding:6px;"
        )
        lay.addWidget(rule_info)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_cancel = QPushButton("Annuler")
        btn_cancel.setFixedHeight(32)
        btn_cancel.setStyleSheet(_BTN_SECONDARY)
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)
        btn_ok = QPushButton("📦  Publier")
        btn_ok.setFixedHeight(32)
        btn_ok.setStyleSheet(_BTN_PRIMARY)
        btn_ok.clicked.connect(self._on_ok)
        btn_row.addWidget(btn_ok)
        lay.addLayout(btn_row)

    def _on_ok(self):
        name    = self._name_edit.text().strip()
        pack_id = self._id_edit.text().strip()
        desc    = self._desc_edit.text().strip()
        if not name or not pack_id:
            QMessageBox.warning(self, "Champs manquants", "Nom et ID du pack sont requis.")
            return
        self._result = {"name": name, "id": pack_id, "description": desc}
        self.accept()

    def get_result(self) -> dict | None:
        return self._result


def _is_timeout_error(exc: BaseException) -> bool:
    """Vrai si l'exception est un dépassement de délai réseau (et pas une vraie
    erreur serveur). urllib emballe parfois le timeout dans un URLError."""
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return True
    if isinstance(getattr(exc, "reason", None), (socket.timeout, TimeoutError)):
        return True
    return "timed out" in str(exc).lower()


# La Cloud Function gdtf_upload est déclarée avec timeout_sec=300 mais son
# démarrage à froid (init firebase_admin + verify_id_token qui va chercher les
# certificats Google) dépasse régulièrement 30 s. Le client doit être au moins
# aussi patient, sinon on abandonne une requête que le serveur traite quand même.
_FIXTURE_UPLOAD_TIMEOUT = 120


def _do_upload_fixture_async(fixture_data: dict, id_token: str, refresh_token: str = "") -> str:
    """Upload d'une fixture vers Firestore via gdtf_upload (appelé dans un QThread).
    Retourne le id_token (potentiellement rafraîchi)."""
    from firebase_client import refresh_id_token as _refresh

    def _post(token):
        payload = json.dumps({"fixtures": [fixture_data]}).encode("utf-8")
        req = urllib.request.Request(
            _GDTF_UPLOAD_URL,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        # Une seule relance en cas de timeout : l'écriture est idempotente
        # (doc_id dérivé de l'uuid), un doublon est donc sans conséquence.
        for attempt in range(2):
            try:
                with urllib.request.urlopen(req, timeout=_FIXTURE_UPLOAD_TIMEOUT) as resp:
                    return json.loads(resp.read().decode())
            except urllib.error.HTTPError:
                raise
            except Exception as exc:
                if not _is_timeout_error(exc):
                    raise
        raise Exception(
            f"Le serveur n'a pas répondu dans le délai imparti "
            f"({_FIXTURE_UPLOAD_TIMEOUT} s, 2 tentatives).\n"
            "La fixture a peut-être quand même été écrite : rechargez la liste "
            "avant de réessayer."
        )

    try:
        r = _post(id_token)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = json.loads(e.read().decode()).get("error", "")
        except Exception:
            pass
        # Token expiré → on rafraîchit et on réessaie une fois
        token_expired = e.code == 403 and "expir" in body.lower()
        if token_expired and refresh_token:
            try:
                new_auth = _refresh(refresh_token)
                id_token = new_auth["id_token"]
                r = _post(id_token)
            except Exception as e2:
                raise Exception(f"Token expiré et rafraîchissement impossible : {e2}")
        else:
            raise Exception(f"HTTP {e.code} - {body or e.reason}")
    if not r.get("ok"):
        raise Exception(r.get("error", "Upload échoué"))
    return id_token


# ---------------------------------------------------------------
# _AdminChannelRowWidget - ligne de canal avec valeur par défaut
# ---------------------------------------------------------------

class _AdminChannelRowWidget(QWidget):
    """Ligne d'un canal DMX : numéro + type + valeur par défaut (0-255) + ↑↓✕"""
    remove_requested  = Signal(object)
    move_up_requested = Signal(object)
    move_dn_requested = Signal(object)
    changed           = Signal()

    def __init__(self, ch_num: int, ch_type: str, default_val: int = 0, parent=None,
                 label: str = ""):
        super().__init__(parent)
        from fixture_editor import ALL_CHANNEL_TYPES, CHANNEL_COLORS, ChannelTypeCombo
        self._ALL_CHANNEL_TYPES = ALL_CHANNEL_TYPES
        self._CHANNEL_COLORS    = CHANNEL_COLORS

        self.setFixedHeight(38)
        self.setStyleSheet("background:#1e1e1e;border-radius:3px;")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 3, 4, 3)
        layout.setSpacing(4)

        # ── Numéro de canal ───────────────────────────────────────────────────
        color = CHANNEL_COLORS.get(ch_type, "#666")
        self._num_lbl = QLabel(f"{ch_num:02d}")
        self._num_lbl.setFixedSize(26, 26)
        self._num_lbl.setAlignment(Qt.AlignCenter)
        self._set_num_style(color)
        layout.addWidget(self._num_lbl)

        # ── Combo type (recherche : « pa » → Pan, PanFine) ────────────────────
        self._combo = ChannelTypeCombo(ch_type)
        self._combo.setFixedHeight(26)
        self._combo.setStyleSheet(
            "QComboBox{background:#2a2a2a;color:#e0e0e0;border:1px solid #3a3a3a;"
            "border-radius:3px;padding:1px 6px;font-size:12px;}"
            "QComboBox::drop-down{border:none;width:16px;}"
            "QComboBox QAbstractItemView{background:#222;color:#e0e0e0;}"
        )
        self._combo.type_changed.connect(self._on_type_changed)
        layout.addWidget(self._combo, 1)

        # ── Nom du canal ──────────────────────────────────────────────────────
        # Même champ que dans l'éditeur de fixtures de l'application, et pour la
        # même raison : sur un laser ou une machine à effets, la moitié des
        # canaux n'a aucun type connu et la colonne de gauche n'affiche qu'une
        # suite de « Unused » indiscernables. Une fixture publiée depuis ici doit
        # arriver nommée chez l'utilisateur.
        from PySide6.QtWidgets import QLineEdit as _QLE
        self._label_edit = _QLE(label or "")
        self._label_edit.setPlaceholderText("Nom du canal…")
        self._label_edit.setFixedHeight(26)
        self._label_edit.setToolTip(
            "Nom lisible de ce canal (ex. « Groupe de motifs »).\n"
            "Rempli à l'import depuis le fichier constructeur.")
        self._label_edit.setStyleSheet(
            "QLineEdit{background:#242424;color:#bbb;border:1px solid #333;"
            "border-radius:3px;padding:1px 6px;font-size:11px;}"
            "QLineEdit:focus{border-color:#00d4ff;color:#e0e0e0;}")
        self._label_edit.textChanged.connect(lambda _: self.changed.emit())
        layout.addWidget(self._label_edit, 1)

        # ── Valeur par défaut (0-255) ─────────────────────────────────────────
        lbl_def = QLabel("Déf :")
        lbl_def.setStyleSheet("color:#666;font-size:10px;background:transparent;")
        lbl_def.setFixedWidth(26)
        layout.addWidget(lbl_def)

        from PySide6.QtWidgets import QSpinBox
        self._default_spin = QSpinBox()
        self._default_spin.setRange(0, 255)
        self._default_spin.setValue(int(default_val) if isinstance(default_val, (int, float)) else 0)
        self._default_spin.setFixedSize(52, 26)
        self._default_spin.setStyleSheet(
            "QSpinBox{background:#2a2a2a;color:#e0e0e0;border:1px solid #3a3a3a;"
            "border-radius:3px;padding:1px 4px;font-size:11px;}"
            "QSpinBox::up-button,QSpinBox::down-button{width:14px;}"
        )
        self._default_spin.valueChanged.connect(lambda _: self.changed.emit())
        layout.addWidget(self._default_spin)

        # ── Boutons ────────────────────────────────────────────────────────────
        _btn_style = (
            "QPushButton{background:#2a2a2a;color:#999;border:1px solid #3a3a3a;"
            "border-radius:3px;font-size:10px;min-width:0;padding:0;}"
            "QPushButton:hover{background:#3a3a3a;color:#fff;border-color:#555;}"
        )
        for text, slot in [("▲", lambda: self.move_up_requested.emit(self)),
                            ("▼", lambda: self.move_dn_requested.emit(self))]:
            b = QPushButton(text)
            b.setFixedSize(28, 26)
            b.setStyleSheet(_btn_style)
            b.clicked.connect(slot)
            layout.addWidget(b)

        btn_rm = QPushButton("✕")
        btn_rm.setFixedSize(28, 26)
        btn_rm.setStyleSheet(
            "QPushButton{background:#2a0000;color:#cc4444;border:1px solid #3a1111;"
            "border-radius:3px;font-size:11px;font-weight:bold;min-width:0;padding:0;}"
            "QPushButton:hover{background:#440000;color:#ff6666;border-color:#553333;}"
        )
        btn_rm.clicked.connect(lambda: self.remove_requested.emit(self))
        layout.addWidget(btn_rm)

    def _set_num_style(self, color):
        self._num_lbl.setStyleSheet(
            f"QLabel{{background:{color}22;border:1px solid {color};"
            f"border-radius:3px;color:{color};font-weight:bold;font-size:11px;}}"
        )

    def _on_type_changed(self, ch_type):
        color = self._CHANNEL_COLORS.get(ch_type, "#666")
        self._set_num_style(color)
        self.changed.emit()

    def get_type(self) -> str:
        return self._combo.current_type()

    def get_default(self) -> int:
        return self._default_spin.value()

    def get_label(self) -> str:
        return self._label_edit.text().strip()


# ---------------------------------------------------------------
# FixtureEditDialog - formulaire ajout / édition d'une fixture
# ---------------------------------------------------------------

class _FixtureEditDialog(QDialog):
    """Éditeur complet de fixture DMX avec édition des canaux par mode."""

    # STYLE_APP donne 8 px de padding à tout QLineEdit, ce qui suppose un champ
    # libre de grandir. Ici ils sont à hauteur fixe (28-32 px) : les 16 px de
    # padding vertical ne laissent pas la place d'une ligne de texte et rognent
    # les jambages (« généré » → « qénéré »). On garde le retrait horizontal.
    _EDIT_TIGHT = "QLineEdit { padding: 0 8px; }"

    # Profils prédéfinis communs
    _COMMON_PROFILES = {
        "RGB (3ch)":            ["R", "G", "B"],
        "RGBD (4ch)":           ["R", "G", "B", "Dim"],
        "RGBDS (5ch)":          ["R", "G", "B", "Dim", "Strobe"],
        "DRGB (4ch)":           ["Dim", "R", "G", "B"],
        "DRGBS (5ch)":          ["Dim", "R", "G", "B", "Strobe"],
        "RGBW (4ch)":           ["R", "G", "B", "W"],
        "RGBWD (5ch)":          ["R", "G", "B", "W", "Dim"],
        "RGBWDS (6ch)":         ["R", "G", "B", "W", "Dim", "Strobe"],
        "RGBWA (5ch)":          ["R", "G", "B", "W", "Ambre"],
        "RGBWAUV (6ch)":        ["R", "G", "B", "W", "Ambre", "UV"],
        "Pan/Tilt Spot (5ch)":  ["Pan", "Tilt", "ColorWheel", "Gobo1", "Shutter"],
        "Pan/Tilt Wash (8ch)":  ["Pan", "Tilt", "R", "G", "B", "Dim", "Shutter", "Speed"],
        "Pan/Tilt Full (12ch)": ["Pan", "PanFine", "Tilt", "TiltFine", "Speed",
                                  "ColorWheel", "Gobo1", "Prism", "Shutter", "Dim", "Focus", "Mode"],
        "Stroboscope (2ch)":    ["Strobe", "Dim"],
        "Fumée (2ch)":          ["Smoke", "Fan"],
        "Brouillard (2ch)":     ["Smoke", "Fan"],
        "Étincelles (1ch)":     ["Spark"],
        "Étincelles (2ch)":     ["Spark", "Speed"],
        "Flamme (1ch)":         ["Flame"],
        "Flamme (2ch)":         ["Flame", "Speed"],
        "Gradateur 1ch":        ["Dim"],
    }

    def __init__(self, parent=None, fixture: dict = None):
        super().__init__(parent)
        self._fixture = fixture or {}
        self._is_new  = not bool(fixture)

        # Import des composants partagés depuis fixture_editor
        from fixture_editor import (
            DmxPreviewWidget,
            ALL_CHANNEL_TYPES, GROUP_OPTIONS, FIXTURE_TYPES,
        )
        # Enregistre au passage les alias de recherche des types de canaux
        # (« amber » → Ambre) : ils vivent dans la table du pack editor.
        try:
            import admin_pack_editor  # noqa: F401
        except Exception:
            pass
        self._DmxPreviewWidget  = DmxPreviewWidget
        self._ALL_CHANNEL_TYPES = ALL_CHANNEL_TYPES
        self._GROUP_OPTIONS     = GROUP_OPTIONS
        self._FIXTURE_TYPES     = FIXTURE_TYPES

        # État interne des modes : liste de {"name": str, "profile": [str], "default_values": [int]}
        self._modes_data: list = []
        for m in self._fixture.get("modes", []):
            profile  = list(m.get("profile", []))
            defaults = list(m.get("default_values", []))
            # Aligner la longueur des defaults sur le profil
            defaults = (defaults + [0] * len(profile))[:len(profile)]
            # Noms de canaux, alignés eux aussi : une liste plus courte ou plus
            # longue décalerait les noms d'un canal sur l'autre.
            labels = list(m.get("labels", []) or [])
            labels = (labels + [""] * len(profile))[:len(profile)]
            self._modes_data.append({
                "name":           m.get("name", ""),
                "profile":        profile,
                "default_values": defaults,
                "labels":         labels,
            })
        if not self._modes_data:
            self._modes_data.append({"name": "Mode 1", "profile": [],
                                     "default_values": [], "labels": []})

        self._current_mode_idx = -1
        self._channel_rows: list = []

        self.setWindowTitle(
            "Nouvelle fixture" if self._is_new
            else f"Modifier - {self._fixture.get('name', '')}"
        )
        self.setMinimumSize(900, 640)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self._build_ui()
        self._select_mode(0)

    # ── UI ────────────────────────────────────────────────────────────────────

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 14)
        lay.setSpacing(10)

        # Titre
        title = QLabel("Nouvelle fixture" if self._is_new else "Modifier la fixture")
        title.setFont(QFont("Segoe UI", 13, QFont.Bold))
        title.setStyleSheet(f"color: {ACCENT};")
        lay.addWidget(title)

        # ── Splitter principal : métadonnées | éditeur de modes ───────────────
        splitter = QSplitter(Qt.Horizontal)

        # ── Colonne gauche : informations de la fixture ───────────────────────
        meta_w = QWidget()
        meta_w.setMinimumWidth(220)
        meta_w.setMaximumWidth(280)
        meta_lay = QVBoxLayout(meta_w)
        meta_lay.setContentsMargins(0, 0, 10, 0)
        meta_lay.setSpacing(4)

        def _lbl(text):
            l = QLabel(text)
            l.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
            return l

        meta_lay.addWidget(_lbl("Nom *"))
        self._e_name = QLineEdit(self._fixture.get("name", ""))
        self._e_name.setPlaceholderText("ex : Par 64 LED RGB")
        self._e_name.setFixedHeight(32)
        self._e_name.setStyleSheet(self._EDIT_TIGHT)
        meta_lay.addWidget(self._e_name)

        meta_lay.addWidget(_lbl("Fabricant *"))
        self._e_mfr = QLineEdit(self._fixture.get("manufacturer", ""))
        self._e_mfr.setPlaceholderText("ex : Eurolite")
        self._e_mfr.setFixedHeight(32)
        self._e_mfr.setStyleSheet(self._EDIT_TIGHT)
        meta_lay.addWidget(self._e_mfr)

        meta_lay.addWidget(_lbl("Type de fixture"))
        self._c_type = QComboBox()
        self._c_type.setFixedHeight(32)
        for ft in self._FIXTURE_TYPES:
            self._c_type.addItem(ft)
        cur_type = self._fixture.get("fixture_type", "")
        t_idx = self._FIXTURE_TYPES.index(cur_type) if cur_type in self._FIXTURE_TYPES else 0
        self._c_type.setCurrentIndex(t_idx)
        meta_lay.addWidget(self._c_type)

        meta_lay.addWidget(_lbl("Groupe DMX par défaut"))
        self._c_group = QComboBox()
        self._c_group.setFixedHeight(32)
        for g in self._GROUP_OPTIONS:
            self._c_group.addItem(g)
        cur_group = self._fixture.get("group", "face")
        g_idx = self._GROUP_OPTIONS.index(cur_group) if cur_group in self._GROUP_OPTIONS else 0
        self._c_group.setCurrentIndex(g_idx)
        meta_lay.addWidget(self._c_group)

        meta_lay.addWidget(_lbl("Source"))
        self._e_src = QLineEdit(self._fixture.get("source", ""))
        self._e_src.setPlaceholderText("ex : OFL, ma")
        self._e_src.setFixedHeight(32)
        self._e_src.setStyleSheet(self._EDIT_TIGHT)
        meta_lay.addWidget(self._e_src)

        meta_lay.addWidget(_lbl("UUID"))
        self._e_uuid = QLineEdit(self._fixture.get("uuid", ""))
        self._e_uuid.setPlaceholderText("(généré automatiquement)")
        self._e_uuid.setFixedHeight(32)
        self._e_uuid.setStyleSheet(self._EDIT_TIGHT)
        if self._is_new:
            import uuid as _uuid
            self._e_uuid.setText(str(_uuid.uuid4()))
        meta_lay.addWidget(self._e_uuid)

        meta_lay.addStretch()
        splitter.addWidget(meta_w)

        # ── Colonne droite : éditeur de modes ─────────────────────────────────
        modes_w = QWidget()
        modes_lay = QVBoxLayout(modes_w)
        modes_lay.setContentsMargins(8, 0, 0, 0)
        modes_lay.setSpacing(6)

        modes_header = QLabel("Modes DMX")
        modes_header.setFont(QFont("Segoe UI", 11, QFont.Bold))
        modes_header.setStyleSheet(f"color: {ACCENT};")
        modes_lay.addWidget(modes_header)

        # Ligne des onglets de modes
        tab_row = QHBoxLayout()
        tab_row.setSpacing(4)
        self._mode_tab_container = QWidget()
        self._mode_tab_layout    = QHBoxLayout(self._mode_tab_container)
        self._mode_tab_layout.setContentsMargins(0, 0, 0, 0)
        self._mode_tab_layout.setSpacing(4)
        tab_row.addWidget(self._mode_tab_container, 1)

        btn_add_mode = QPushButton("+ Mode")
        btn_add_mode.setFixedHeight(28)
        btn_add_mode.setStyleSheet(_BTN_SECONDARY_TIGHT)
        btn_add_mode.clicked.connect(self._add_mode)
        tab_row.addWidget(btn_add_mode)

        self._btn_del_mode = QPushButton("✕")
        self._btn_del_mode.setFixedSize(28, 28)
        self._btn_del_mode.setStyleSheet(_BTN_RED)
        self._btn_del_mode.setToolTip("Supprimer ce mode")
        self._btn_del_mode.clicked.connect(self._del_mode)
        tab_row.addWidget(self._btn_del_mode)
        modes_lay.addLayout(tab_row)

        self._mode_btn_group: list = []

        # Nom du mode courant
        name_row = QHBoxLayout()
        lbl_mode_name = QLabel("Nom du mode :")
        lbl_mode_name.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        name_row.addWidget(lbl_mode_name)
        self._mode_name_edit = QLineEdit()
        self._mode_name_edit.setFixedHeight(28)
        self._mode_name_edit.setStyleSheet(self._EDIT_TIGHT)
        self._mode_name_edit.setPlaceholderText("ex : 5CH RGB+Dim+Strobe")
        self._mode_name_edit.textChanged.connect(self._on_mode_name_changed)
        name_row.addWidget(self._mode_name_edit, 1)
        modes_lay.addLayout(name_row)

        # Prévisualisation DMX
        self._dmx_preview = self._DmxPreviewWidget()
        modes_lay.addWidget(self._dmx_preview)

        # Zone scrollable des canaux
        self._ch_scroll = QScrollArea()
        self._ch_scroll.setWidgetResizable(True)
        self._ch_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._ch_scroll.setStyleSheet(
            "QScrollArea { border: 1px solid #2a2a2a; border-radius:4px; background:#141414; }"
        )
        self._ch_container = QWidget()
        self._ch_container.setStyleSheet("background:#141414;")
        self._ch_layout = QVBoxLayout(self._ch_container)
        self._ch_layout.setContentsMargins(4, 4, 4, 4)
        self._ch_layout.setSpacing(2)
        self._ch_layout.addStretch()
        self._ch_scroll.setWidget(self._ch_container)
        modes_lay.addWidget(self._ch_scroll, 1)

        # Barre d'actions canaux
        ch_bar = QHBoxLayout()
        btn_add_ch = QPushButton("+ Canal")
        btn_add_ch.setFixedHeight(28)
        btn_add_ch.setStyleSheet(_BTN_SECONDARY_TIGHT)
        btn_add_ch.clicked.connect(self._add_channel)
        ch_bar.addWidget(btn_add_ch)

        btn_profile = QPushButton("Charger un profil…")
        btn_profile.setFixedHeight(28)
        btn_profile.setStyleSheet(_BTN_SECONDARY_TIGHT)
        btn_profile.clicked.connect(self._load_profile)
        ch_bar.addWidget(btn_profile)

        ch_bar.addStretch()

        lbl_count_prefix = QLabel("Canaux :")
        lbl_count_prefix.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        ch_bar.addWidget(lbl_count_prefix)
        self._ch_count_lbl = QLabel("0")
        self._ch_count_lbl.setStyleSheet(f"color: {ACCENT}; font-size: 11px; font-weight: bold;")
        ch_bar.addWidget(self._ch_count_lbl)

        modes_lay.addLayout(ch_bar)
        splitter.addWidget(modes_w)
        splitter.setSizes([240, 620])
        lay.addWidget(splitter, 1)

        # ── Boutons bas ────────────────────────────────────────────────────────
        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setStyleSheet("border: none; border-top: 1px solid #2a2a2a;")
        lay.addWidget(sep)

        btn_row = QHBoxLayout()
        btn_cancel = QPushButton("Annuler")
        btn_cancel.setFixedHeight(34)
        btn_cancel.setStyleSheet(_BTN_SECONDARY)
        btn_cancel.clicked.connect(self.reject)
        self._btn_save = QPushButton("Enregistrer")
        self._btn_save.setFixedHeight(34)
        self._btn_save.setStyleSheet(_BTN_PRIMARY)
        self._btn_save.clicked.connect(self._on_save)
        btn_row.addStretch()
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(self._btn_save)
        lay.addLayout(btn_row)

        self._rebuild_mode_tabs()

    # ── Gestion des modes ─────────────────────────────────────────────────────

    def _mode_tab_active_style(self):
        return (
            f"QPushButton {{ background: {ACCENT}22; color: {ACCENT};"
            f" border: 1px solid {ACCENT}66; border-radius: 4px;"
            f" font-size: 11px; font-weight: bold; padding: 0 10px; }}"
        )

    def _rebuild_mode_tabs(self):
        while self._mode_tab_layout.count():
            item = self._mode_tab_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._mode_btn_group.clear()

        for i, m in enumerate(self._modes_data):
            btn = QPushButton(m["name"] or f"Mode {i + 1}")
            btn.setFixedHeight(28)
            btn.setCheckable(True)
            btn.setChecked(i == self._current_mode_idx)
            idx = i
            btn.clicked.connect(lambda _checked, x=idx: self._select_mode(x))
            btn.setStyleSheet(
                self._mode_tab_active_style() if i == self._current_mode_idx
                else _BTN_SECONDARY_TIGHT
            )
            self._mode_btn_group.append(btn)
            self._mode_tab_layout.addWidget(btn)

        self._btn_del_mode.setEnabled(len(self._modes_data) > 1)

    def _select_mode(self, idx: int):
        # Sauvegarder le profil + defaults du mode courant avant de changer
        if 0 <= self._current_mode_idx < len(self._modes_data):
            self._modes_data[self._current_mode_idx]["profile"]        = self._get_current_profile()
            self._modes_data[self._current_mode_idx]["default_values"] = self._get_current_defaults()
            self._modes_data[self._current_mode_idx]["labels"]         = self._get_current_labels()

        self._current_mode_idx = max(0, min(idx, len(self._modes_data) - 1))

        for i, btn in enumerate(self._mode_btn_group):
            active = (i == self._current_mode_idx)
            btn.setStyleSheet(self._mode_tab_active_style() if active else _BTN_SECONDARY_TIGHT)
            btn.setChecked(active)

        mode = self._modes_data[self._current_mode_idx]
        self._mode_name_edit.blockSignals(True)
        self._mode_name_edit.setText(mode["name"])
        self._mode_name_edit.blockSignals(False)
        self._rebuild_channels(mode["profile"], mode.get("default_values", []),
                               mode.get("labels", []))

    def _on_mode_name_changed(self, text: str):
        if 0 <= self._current_mode_idx < len(self._modes_data):
            self._modes_data[self._current_mode_idx]["name"] = text
            if self._current_mode_idx < len(self._mode_btn_group):
                self._mode_btn_group[self._current_mode_idx].setText(
                    text or f"Mode {self._current_mode_idx + 1}"
                )

    def _add_mode(self):
        if 0 <= self._current_mode_idx < len(self._modes_data):
            self._modes_data[self._current_mode_idx]["profile"]        = self._get_current_profile()
            self._modes_data[self._current_mode_idx]["default_values"] = self._get_current_defaults()
            self._modes_data[self._current_mode_idx]["labels"]         = self._get_current_labels()
        n = len(self._modes_data) + 1
        self._modes_data.append({"name": f"Mode {n}", "profile": [],
                                 "default_values": [], "labels": []})
        self._rebuild_mode_tabs()
        self._select_mode(len(self._modes_data) - 1)

    def _del_mode(self):
        if len(self._modes_data) <= 1:
            return
        self._modes_data.pop(self._current_mode_idx)
        new_idx = max(0, self._current_mode_idx - 1)
        self._current_mode_idx = -1
        self._rebuild_mode_tabs()
        self._select_mode(new_idx)

    # ── Gestion des canaux ────────────────────────────────────────────────────

    def _get_current_profile(self) -> list:
        return [row.get_type() for row in self._channel_rows]

    def _get_current_defaults(self) -> list:
        return [row.get_default() for row in self._channel_rows]

    def _get_current_labels(self) -> list:
        return [row.get_label() for row in self._channel_rows]

    def _rebuild_channels(self, profile: list, default_values: list = None,
                          labels: list = None):
        if default_values is None:
            default_values = []
        if labels is None:
            labels = []
        for row in self._channel_rows:
            row.setParent(None)
            row.deleteLater()
        self._channel_rows.clear()
        while self._ch_layout.count():
            self._ch_layout.takeAt(0)

        for i, ch_type in enumerate(profile):
            def_val = default_values[i] if i < len(default_values) else 0
            lb      = labels[i] if i < len(labels) else ""
            row = _AdminChannelRowWidget(i + 1, ch_type, def_val, label=lb)
            row.remove_requested.connect(self._on_remove_channel)
            row.move_up_requested.connect(self._on_move_up)
            row.move_dn_requested.connect(self._on_move_dn)
            row.changed.connect(self._on_channel_changed)
            self._ch_layout.addWidget(row)
            self._channel_rows.append(row)

        self._ch_layout.addStretch()
        self._update_preview()

    def _add_channel(self):
        ch_type = self._ALL_CHANNEL_TYPES[len(self._channel_rows) % len(self._ALL_CHANNEL_TYPES)]
        row = _AdminChannelRowWidget(len(self._channel_rows) + 1, ch_type, 0)
        row.remove_requested.connect(self._on_remove_channel)
        row.move_up_requested.connect(self._on_move_up)
        row.move_dn_requested.connect(self._on_move_dn)
        row.changed.connect(self._on_channel_changed)
        # Insérer avant le stretch
        self._ch_layout.insertWidget(self._ch_layout.count() - 1, row)
        self._channel_rows.append(row)
        self._renumber_channels()
        self._update_preview()

    def _on_remove_channel(self, row_widget):
        if row_widget in self._channel_rows:
            idx = self._channel_rows.index(row_widget)
            self._ch_layout.removeWidget(row_widget)
            row_widget.setParent(None)
            row_widget.deleteLater()
            self._channel_rows.pop(idx)
            self._renumber_channels()
            self._update_preview()

    def _on_move_up(self, row_widget):
        if row_widget not in self._channel_rows:
            return
        idx = self._channel_rows.index(row_widget)
        if idx == 0:
            return
        self._channel_rows[idx], self._channel_rows[idx - 1] = (
            self._channel_rows[idx - 1], self._channel_rows[idx]
        )
        self._reinsert_all_rows()

    def _on_move_dn(self, row_widget):
        if row_widget not in self._channel_rows:
            return
        idx = self._channel_rows.index(row_widget)
        if idx >= len(self._channel_rows) - 1:
            return
        self._channel_rows[idx], self._channel_rows[idx + 1] = (
            self._channel_rows[idx + 1], self._channel_rows[idx]
        )
        self._reinsert_all_rows()

    def _reinsert_all_rows(self):
        for row in self._channel_rows:
            self._ch_layout.removeWidget(row)
        while self._ch_layout.count():
            self._ch_layout.takeAt(0)
        for row in self._channel_rows:
            self._ch_layout.addWidget(row)
        self._ch_layout.addStretch()
        self._renumber_channels()
        self._update_preview()

    def _on_channel_changed(self):
        self._update_preview()

    def _renumber_channels(self):
        for i, row in enumerate(self._channel_rows):
            row._num_lbl.setText(f"{i + 1:02d}")
        self._ch_count_lbl.setText(str(len(self._channel_rows)))

    def _update_preview(self):
        self._dmx_preview.set_channels(self._get_current_profile())
        self._ch_count_lbl.setText(str(len(self._channel_rows)))

    def _load_profile(self):
        """Ouvre un dialog pour charger un profil prédéfini."""
        dlg = QDialog(self)
        dlg.setWindowTitle("Charger un profil")
        dlg.setMinimumWidth(320)
        vl = QVBoxLayout(dlg)
        vl.setContentsMargins(16, 14, 16, 12)
        vl.setSpacing(8)

        lbl = QLabel("Choisir un profil prédéfini :")
        lbl.setStyleSheet(f"color: {TEXT_DIM}; font-size: 12px;")
        vl.addWidget(lbl)

        lw = QListWidget()
        for name in self._COMMON_PROFILES:
            lw.addItem(name)
        vl.addWidget(lw)

        hl = QHBoxLayout()
        btn_cancel = QPushButton("Annuler")
        btn_cancel.setStyleSheet(_BTN_SECONDARY)
        btn_cancel.setFixedHeight(32)
        btn_ok = QPushButton("Charger")
        btn_ok.setStyleSheet(_BTN_PRIMARY)
        btn_ok.setFixedHeight(32)
        btn_ok.clicked.connect(dlg.accept)
        btn_cancel.clicked.connect(dlg.reject)
        hl.addStretch()
        hl.addWidget(btn_cancel)
        hl.addWidget(btn_ok)
        vl.addLayout(hl)
        lw.doubleClicked.connect(dlg.accept)

        if dlg.exec() != QDialog.Accepted:
            return
        item = lw.currentItem()
        if not item:
            return
        # Charger le profil avec defaults à 0
        profile = self._COMMON_PROFILES[item.text()]
        self._rebuild_channels(profile, [0] * len(profile))

    # ── Sauvegarde ────────────────────────────────────────────────────────────

    def _on_save(self):
        name = self._e_name.text().strip()
        mfr  = self._e_mfr.text().strip()
        if not name or not mfr:
            QMessageBox.warning(self, "Champs requis", "Le nom et le fabricant sont obligatoires.")
            return

        # Sauvegarder le mode courant
        if 0 <= self._current_mode_idx < len(self._modes_data):
            self._modes_data[self._current_mode_idx]["profile"]        = self._get_current_profile()
            self._modes_data[self._current_mode_idx]["default_values"] = self._get_current_defaults()
            self._modes_data[self._current_mode_idx]["labels"]         = self._get_current_labels()

        modes = []
        for m in self._modes_data:
            profile  = m.get("profile", [])
            defaults = m.get("default_values", [0] * len(profile))
            entree = {
                "name":           m["name"],
                "channelCount":   len(profile),
                "profile":        profile,
                "default_values": defaults,
            }
            # Écrits seulement s'ils cadrent avec le profil ET qu'au moins un est
            # renseigné : une liste vide ou désalignée n'apporte rien et ferait
            # décaler les noms côté application.
            _lb = list(m.get("labels") or [])
            if len(_lb) == len(profile) and any(x for x in _lb):
                entree["labels"] = _lb
            modes.append(entree)

        self._result = {
            "name":         name,
            "manufacturer": mfr,
            "fixture_type": self._c_type.currentText(),
            "group":        self._c_group.currentText(),
            "source":       self._e_src.text().strip(),
            "uuid":         self._e_uuid.text().strip(),
            "modes":        modes,
        }
        self.accept()

    def get_result(self) -> dict | None:
        return getattr(self, "_result", None)


# ---------------------------------------------------------------
# SparklineWidget - graphique courbe custom
# ---------------------------------------------------------------

STATS_WINDOW_DAYS = 90


def _daily_window(daily: dict, days: int = STATS_WINDOW_DAYS) -> list:
    """
    [(date_iso, n)] pour les `days` derniers jours UTC, aujourd'hui compris,
    jours vides à 0.

    Fenêtre COMMUNE aux trois courbes de la page Stats (visites, téléchargements,
    abonnements) : chacune comblait auparavant à sa façon - abonnements sur 90 j,
    visites depuis le premier jour non nul renvoyé par GA4, téléchargements sur
    tout l'historique - si bien qu'un même jour ne tombait pas à la même
    abscisse d'une courbe à l'autre.
    """
    import datetime as _dt
    today = datetime.now(timezone.utc).date()
    start = today - _dt.timedelta(days=days - 1)
    return [((start + _dt.timedelta(days=i)).isoformat(),
             daily.get((start + _dt.timedelta(days=i)).isoformat(), 0))
            for i in range(days)]


class _SparklineWidget(QWidget):
    """Affiche une courbe d'activité journalière avec area fill (QPainter)."""

    def __init__(self, color=ACCENT, parent=None):
        super().__init__(parent)
        self._data: list = []   # list of (date_str, count)
        self._color = color
        self._pts: list = []    # [(x, y, date_str, value)] pour l'infobulle au survol
        self.setMinimumHeight(130)
        self.setMouseTracking(True)
        # Infobulle au survol : texte blanc sur fond sombre
        self.setStyleSheet(
            "QToolTip { color: #ffffff; background-color: #1e1e1e;"
            " border: 1px solid #3a3a3a; padding: 3px 6px; font-size: 11px; }"
        )

    def set_data(self, data: list):
        """data = [(date_str, count), ...] trié par date asc."""
        self._data = data
        self.update()

    def paintEvent(self, event):
        from PySide6.QtGui import QPainter, QPainterPath, QLinearGradient, QPen, QColor as QC
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)

        W, H = self.width(), self.height()
        pad_l, pad_r, pad_t, pad_b = 40, 16, 12, 28

        # Fond
        p.fillRect(0, 0, W, H, QC(BG_PANEL))

        if not self._data:
            self._pts = []
            p.setPen(QC(TEXT_DIM))
            p.drawText(self.rect(), Qt.AlignCenter, "Aucune donnée")
            p.end()
            return

        dates  = [d for d, _ in self._data]
        values = [v for _, v in self._data]
        n      = len(values)
        vmax   = max(values) if values else 1

        draw_w = W - pad_l - pad_r
        draw_h = H - pad_t - pad_b

        def x_of(i): return pad_l + (i / max(n - 1, 1)) * draw_w
        def y_of(v): return pad_t + draw_h - (v / vmax) * draw_h

        # Grilles horizontales (4 lignes)
        grid_pen = QPen(QC("#1e1e1e"))
        grid_pen.setWidth(1)
        p.setPen(grid_pen)
        for frac in [0.25, 0.5, 0.75, 1.0]:
            y = pad_t + draw_h - frac * draw_h
            p.drawLine(pad_l, int(y), W - pad_r, int(y))
            lbl = str(int(vmax * frac))
            p.setPen(QC(TEXT_DIM))
            p.drawText(0, int(y) - 7, pad_l - 4, 14, Qt.AlignRight | Qt.AlignVCenter, lbl)
            p.setPen(grid_pen)

        # Bâtons par jour (meilleure lisibilité) : un fin trait vertical par jour
        base_y = pad_t + draw_h
        bw = max(1.5, min(9.0, draw_w / max(n, 1) * 0.55))
        c_bar = QC(self._color); c_bar.setAlpha(70)
        p.setPen(Qt.NoPen)
        p.setBrush(c_bar)
        for i, v in enumerate(values):
            if v <= 0:
                continue
            bx = x_of(i) - bw / 2.0
            by = y_of(v)
            p.drawRoundedRect(int(bx), int(by), max(1, int(bw)), int(base_y - by), 1, 1)

        # Courbe
        line_pen = QPen(QC(self._color))
        line_pen.setWidth(2)
        p.setPen(line_pen)
        p.setBrush(Qt.NoBrush)
        path_line = QPainterPath()
        path_line.moveTo(x_of(0), y_of(values[0]))
        for i in range(1, n):
            path_line.lineTo(x_of(i), y_of(values[i]))
        p.drawPath(path_line)

        # Points sur valeurs > 0
        p.setBrush(QC(self._color))
        for i, v in enumerate(values):
            if v > 0:
                p.drawEllipse(int(x_of(i)) - 3, int(y_of(v)) - 3, 6, 6)

        # Mémorise les positions écran pour l'infobulle au survol
        self._pts = [(x_of(i), y_of(values[i]), dates[i], values[i]) for i in range(n)]

        # Labels dates sur l'axe : autant que la largeur le permet (sans se chevaucher)
        p.setPen(QC(TEXT_DIM))
        label_font = self.font()
        label_font.setPointSize(8)
        p.setFont(label_font)
        max_lbls = max(2, int(draw_w // 68))
        step = max(1, n // max_lbls)
        idxs = list(range(0, n, step))
        if (n - 1) not in idxs:
            idxs.append(n - 1)
        for i in idxs:
            lbl = dates[i][5:]  # MM-DD
            p.drawText(int(x_of(i)) - 20, H - pad_b + 4, 40, pad_b - 2,
                       Qt.AlignHCenter | Qt.AlignTop, lbl)

        p.end()

    def mouseMoveEvent(self, e):
        """Infobulle au survol : affiche la date et le nombre du point le plus proche."""
        from PySide6.QtWidgets import QToolTip
        if not self._pts:
            return
        try:
            px = e.position().x()
        except AttributeError:
            px = e.x()
        nx, ny, nd, nv = min(self._pts, key=lambda t: abs(t[0] - px))
        if abs(nx - px) <= 16:
            try:
                gp = e.globalPosition().toPoint()
            except AttributeError:
                gp = e.globalPos()
            QToolTip.showText(gp, f"{nd} : {nv}", self)
        else:
            QToolTip.hideText()

    def leaveEvent(self, e):
        from PySide6.QtWidgets import QToolTip
        QToolTip.hideText()


_MOIS_COURTS = ("janv.", "févr.", "mars", "avr.", "mai", "juin",
                "juil.", "août", "sept.", "oct.", "nov.", "déc.")
_JOURS_COURTS = ("lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim.")


def _fmt_int(n) -> str:
    """1234 → « 1 234 » (espace fine insécable)."""
    return f"{int(n):,}".replace(",", " ")


class _ActivityChart(QWidget):
    """
    Visites, téléchargements et abonnements sur UN graphique, même axe des dates.

    Les ordres de grandeur n'ont rien à voir (des dizaines de visites par jour,
    quelques abonnements par mois) : sur une échelle commune les abonnements
    seraient une ligne plate. Chaque série a donc sa PROPRE échelle verticale -
    on compare des tendances, et les valeurs exactes sont dans l'infobulle.
    Trois tracés distincts pour qu'on ne les confonde pas : zone (visites),
    ligne (téléchargements), pics (abonnements, événements ponctuels).

    Visites et téléchargements sont lissés sur 7 jours (moyenne glissante) :
    au jour le jour la ligne zigzague et masque la tendance. L'infobulle donne
    toujours la valeur BRUTE du jour.
    """

    SMOOTH_DAYS = 7
    STEM_MAX = 0.40     # hauteur max des pics d'abonnements (fraction du graphe)

    # clé, libellé, couleur, style de tracé
    SERIES = (
        ("visits", "Visites", "#2ecc71", "area"),
        ("dl", "Téléchargements", "#3498db", "line"),
        ("subs", "Abonnements", "#f5b041", "stem"),
    )

    totals_changed = Signal(str, int)   # clé, total sur la fenêtre

    def __init__(self, parent=None):
        super().__init__(parent)
        self._data = {k: [] for k, *_ in self.SERIES}
        self._hidden = set()
        self._hover = None          # index du jour survolé
        self._geom = None           # (pad_l, draw_w, n) du dernier rendu
        self.setMinimumHeight(250)
        self.setMouseTracking(True)

    # ── données ──────────────────────────────────────────────────────────
    def set_series(self, key, data):
        self._data[key] = list(data or [])
        self.totals_changed.emit(key, sum(v for _, v in self._data[key]))
        self.update()

    def set_series_visible(self, key, visible):
        (self._hidden.discard if visible else self._hidden.add)(key)
        self.update()

    def _dates(self):
        # Toutes les séries partagent la même fenêtre (_daily_window) ; une
        # série encore en chargement est vide, on prend la plus longue.
        return max((d for d in self._data.values()), key=len, default=[])

    # ── rendu ────────────────────────────────────────────────────────────
    def paintEvent(self, event):
        from PySide6.QtGui import (QPainter, QPainterPath, QLinearGradient,
                                   QPen, QColor as QC)
        from PySide6.QtCore import QRectF, QPointF
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        W, H = self.width(), self.height()
        pad_l, pad_r, pad_t, pad_b = 14, 14, 16, 28
        draw_w, draw_h = W - pad_l - pad_r, H - pad_t - pad_b
        base_y = pad_t + draw_h

        days = self._dates()
        n = len(days)
        if not n:
            self._geom = None
            p.setPen(QC(TEXT_DIM))
            p.drawText(self.rect(), Qt.AlignCenter, "Chargement des données…")
            p.end()
            return
        self._geom = (pad_l, draw_w, n)

        def x_of(i):
            return pad_l + (i / max(n - 1, 1)) * draw_w

        # Grille : 4 lignes discrètes, sans graduation (échelles propres)
        p.setPen(QPen(QC("#1d1d1d"), 1))
        for frac in (0.25, 0.5, 0.75, 1.0):
            y = int(base_y - frac * draw_h * 0.9)
            p.drawLine(pad_l, y, W - pad_r, y)
        p.setPen(QPen(QC("#2a2a2a"), 1))
        p.drawLine(pad_l, int(base_y), W - pad_r, int(base_y))

        # Dates : le 1er et le 15 de chaque mois, repères stables d'un jour à l'autre
        f = QFont("Segoe UI", 8)
        p.setFont(f)
        for i, (d, _v) in enumerate(days):
            if d[8:10] in ("01", "15"):
                x = x_of(i)
                p.setPen(QPen(QC("#1a1a1a"), 1, Qt.DashLine))
                p.drawLine(int(x), pad_t, int(x), int(base_y))
                p.setPen(QC("#777777"))
                lbl = f"{int(d[8:10])} {_MOIS_COURTS[int(d[5:7]) - 1]}"
                p.drawText(QRectF(x - 30, base_y + 6, 60, 16), Qt.AlignCenter, lbl)

        ys = {}   # clé -> [y par jour], pour le survol
        for key, _lbl, color, style in self.SERIES:
            vals = [v for _, v in self._data[key]]
            if key in self._hidden or len(vals) != n:
                continue
            if style != "stem":
                k = self.SMOOTH_DAYS
                vals = [sum(vals[max(0, i - k + 1):i + 1]) / (i - max(0, i - k + 1) + 1)
                        for i in range(n)]
            vmax = max(vals) or 1
            top = self.STEM_MAX if style == "stem" else 0.9
            y_of = [base_y - (v / vmax) * draw_h * top for v in vals]
            ys[key] = y_of
            col = QC(color)
            if style == "stem":
                p.setPen(QPen(col, 1.6, Qt.SolidLine, Qt.RoundCap))
                for i, v in enumerate(vals):
                    if v > 0:
                        p.drawLine(QPointF(x_of(i), base_y), QPointF(x_of(i), y_of[i]))
                p.setPen(Qt.NoPen)
                p.setBrush(col)
                for i, v in enumerate(vals):
                    if v > 0:
                        p.drawEllipse(QPointF(x_of(i), y_of[i]), 3.2, 3.2)
                continue
            line = QPainterPath()
            line.moveTo(x_of(0), y_of[0])
            for i in range(1, n):
                line.lineTo(x_of(i), y_of[i])
            if style == "area":
                area = QPainterPath(line)
                area.lineTo(x_of(n - 1), base_y)
                area.lineTo(x_of(0), base_y)
                area.closeSubpath()
                g = QLinearGradient(0, pad_t, 0, base_y)
                c0 = QC(color); c0.setAlpha(80)
                c1 = QC(color); c1.setAlpha(0)
                g.setColorAt(0.0, c0)
                g.setColorAt(1.0, c1)
                p.fillPath(area, g)
            p.setPen(QPen(col, 2 if style == "line" else 1.6,
                          Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.setBrush(Qt.NoBrush)
            p.drawPath(line)

        # ── Survol : repère vertical + infobulle avec les 3 valeurs ─────
        h = self._hover
        if h is not None and 0 <= h < n:
            x = x_of(h)
            p.setPen(QPen(QC("#555555"), 1))
            p.drawLine(QPointF(x, pad_t), QPointF(x, base_y))
            for key, _lbl, color, _s in self.SERIES:
                if key in ys:
                    p.setPen(QPen(QC(BG_PANEL), 2))
                    p.setBrush(QC(color))
                    p.drawEllipse(QPointF(x, ys[key][h]), 4.5, 4.5)

            import datetime as _dt
            d = _dt.date.fromisoformat(days[h][0])
            rows = [(f"{_JOURS_COURTS[d.weekday()]} {d.day} "
                     f"{_MOIS_COURTS[d.month - 1]} {d.year}", None, None)]
            for key, lbl, color, _s in self.SERIES:
                if key in self._hidden:
                    continue
                serie = self._data[key]
                val = _fmt_int(serie[h][1]) if len(serie) == n else "-"
                rows.append((lbl, val, color))
            fb = QFont("Segoe UI", 9, QFont.Bold)
            fn = QFont("Segoe UI", 9)
            bw, lh = 196, 20
            bh = 12 + lh * len(rows)
            bx = x + 14 if x + 14 + bw < W - 4 else x - 14 - bw
            by = pad_t + 4
            box = QRectF(bx, by, bw, bh)
            p.setPen(QPen(QC("#333333"), 1))
            p.setBrush(QC("#1b1b1b"))
            p.drawRoundedRect(box, 7, 7)
            for k, (lbl, val, color) in enumerate(rows):
                ty = by + 6 + k * lh
                if color is None:
                    p.setFont(fb)
                    p.setPen(QC(TEXT))
                    p.drawText(QRectF(bx + 12, ty, bw - 24, lh), Qt.AlignVCenter, lbl)
                    continue
                p.setPen(Qt.NoPen)
                p.setBrush(QC(color))
                p.drawEllipse(QPointF(bx + 16, ty + lh / 2), 4, 4)
                p.setFont(fn)
                p.setPen(QC(TEXT_DIM))
                p.drawText(QRectF(bx + 28, ty, bw - 40, lh), Qt.AlignVCenter, lbl)
                p.setFont(fb)
                p.setPen(QC(TEXT))
                p.drawText(QRectF(bx + 28, ty, bw - 40, lh),
                           Qt.AlignVCenter | Qt.AlignRight, val)
        p.end()

    # ── survol ───────────────────────────────────────────────────────────
    def mouseMoveEvent(self, e):
        if not self._geom:
            return
        pad_l, draw_w, n = self._geom
        x = e.position().x()
        i = round((x - pad_l) / max(draw_w, 1) * max(n - 1, 1))
        i = max(0, min(n - 1, i))
        if i != self._hover:
            self._hover = i
            self.update()

    def leaveEvent(self, e):
        self._hover = None
        self.update()


class _SeriesFeed:
    """
    Relais `set_data()` vers une série du graphique combiné : les chargeurs
    (GA4, Firestore, licences) écrivent toujours dans `_visits_sparkline`,
    `_dl_sparkline` et `_sparkline` sans savoir qu'il n'y a plus qu'un dessin.
    """

    def __init__(self, chart, key):
        self._chart, self._key = chart, key

    def set_data(self, data):
        self._chart.set_series(self._key, data)


# ---------------------------------------------------------------
# Widgets graphiques - Téléchargements
# ---------------------------------------------------------------

class _DlDonutWidget(QWidget):
    """Donut chart Win vs Mac avec légende."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._wins = 0
        self._macs = 0
        self._other = 0
        self.setMinimumSize(200, 200)

    def set_data(self, wins: int, macs: int, total: int):
        self._wins  = wins
        self._macs  = macs
        self._other = max(0, total - wins - macs)
        self.update()

    def paintEvent(self, _):
        from PySide6.QtGui import QPainter, QPen, QColor as QC, QFont as QF
        from PySide6.QtCore import QRectF
        import math
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        W, H = self.width(), self.height()
        p.fillRect(0, 0, W, H, QC(BG_PANEL))

        total = self._wins + self._macs + self._other
        if total == 0:
            p.setPen(QC(TEXT_DIM))
            p.drawText(self.rect(), Qt.AlignCenter, "Aucune donnée")
            p.end(); return

        cx, cy = W // 2, H // 2 - 10
        r_out = min(cx, cy) - 20
        r_in  = int(r_out * 0.58)

        segments = [
            (self._wins,  "#3498db", "Windows"),
            (self._macs,  "#95a5a6", "macOS"),
        ]
        if self._other > 0:
            segments.append((self._other, "#555", "Autre"))

        arc_rect = QRectF(cx - r_out, cy - r_out, r_out * 2, r_out * 2)
        start_angle = 90 * 16   # 12h en Qt (sens horaire négatif)
        gap = 2 * 16            # petit gap entre segments

        for count, color, _ in segments:
            span = int(-round((count / total) * 360 * 16))
            if span == 0: continue
            p.setPen(Qt.NoPen)
            p.setBrush(QC(color))
            p.drawPie(arc_rect, start_angle, span + gap)
            start_angle += span

        # Trou central
        p.setBrush(QC(BG_PANEL))
        p.setPen(Qt.NoPen)
        p.drawEllipse(cx - r_in, cy - r_in, r_in * 2, r_in * 2)

        # Texte central
        p.setPen(QC(TEXT))
        f = QF("Segoe UI", 16, QF.Bold)
        p.setFont(f)
        p.drawText(cx - r_in, cy - 14, r_in * 2, 20, Qt.AlignCenter, str(total))
        f2 = QF("Segoe UI", 8)
        p.setFont(f2)
        p.setPen(QC(TEXT_DIM))
        p.drawText(cx - r_in, cy + 4, r_in * 2, 14, Qt.AlignCenter, "total")

        # Légende
        legend_y = cy + r_out + 10
        lx = 20
        for count, color, label in segments:
            pct = int(round(count / total * 100))
            p.setBrush(QC(color))
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(lx, legend_y, 10, 10, 2, 2)
            p.setPen(QC(TEXT_DIM))
            f3 = QF("Segoe UI", 9)
            p.setFont(f3)
            p.drawText(lx + 14, legend_y - 1, 110, 12,
                       Qt.AlignLeft | Qt.AlignVCenter, f"{label}  {count} ({pct}%)")
            lx += 140

        p.end()


class _DlDailyBarsWidget(QWidget):
    """Histogramme vertical - téléchargements site par jour."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._data: list = []   # [(date_str, count), ...] trié asc
        self.setMinimumHeight(180)

    def set_data(self, data: list):
        self._data = data
        self.update()

    def paintEvent(self, _):
        from PySide6.QtGui import QPainter, QColor as QC, QFont as QF, QLinearGradient
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        W, H = self.width(), self.height()
        p.fillRect(0, 0, W, H, QC(BG_PANEL))

        if not self._data:
            p.setPen(QC(TEXT_DIM))
            p.drawText(self.rect(), Qt.AlignCenter, "Aucune donnée")
            p.end(); return

        pad_l, pad_r, pad_t, pad_b = 32, 12, 16, 28
        n    = len(self._data)
        vmax = max(c for _, c in self._data) or 1
        draw_w = W - pad_l - pad_r
        draw_h = H - pad_t - pad_b

        bar_gap  = max(1, int(draw_w / n * 0.18))
        bar_w    = max(2, draw_w // n - bar_gap)

        # Grilles horizontales
        for frac in [0.25, 0.5, 0.75, 1.0]:
            y = int(pad_t + draw_h - frac * draw_h)
            p.setPen(QC("#1e1e1e"))
            p.drawLine(pad_l, y, W - pad_r, y)
            p.setPen(QC(TEXT_DIM))
            f = QF("Segoe UI", 7)
            p.setFont(f)
            p.drawText(0, y - 7, pad_l - 3, 14, Qt.AlignRight | Qt.AlignVCenter,
                       str(int(vmax * frac)))

        # Barres
        for i, (date_str, count) in enumerate(self._data):
            bh = max(2, int(count / vmax * draw_h))
            bx = pad_l + i * (bar_w + bar_gap)
            by = pad_t + draw_h - bh

            grad = QLinearGradient(0, by, 0, by + bh)
            grad.setColorAt(0.0, QC(ACCENT))
            c_bot = QC(ACCENT); c_bot.setAlpha(120)
            grad.setColorAt(1.0, c_bot)
            p.setBrush(grad)
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(bx, by, bar_w, bh, 2, 2)

            # Valeur au-dessus si place
            if count > 0 and bar_w >= 14:
                p.setPen(QC(TEXT_DIM))
                f2 = QF("Segoe UI", 7)
                p.setFont(f2)
                p.drawText(bx, by - 13, bar_w, 12, Qt.AlignHCenter, str(count))

        # Labels dates X (début, milieu, fin)
        p.setPen(QC(TEXT_DIM))
        fdate = QF("Segoe UI", 8)
        p.setFont(fdate)
        indices = sorted({0, n // 4, n // 2, 3 * n // 4, n - 1})
        for i in indices:
            if i >= n: continue
            date_str = self._data[i][0]
            lbl = date_str[5:]  # MM-DD
            bx  = pad_l + i * (bar_w + bar_gap)
            p.drawText(bx - 14, H - pad_b + 4, bar_w + 28, pad_b - 2,
                       Qt.AlignHCenter | Qt.AlignTop, lbl)

        p.end()


# ---------------------------------------------------------------
# AdminPanel - fenêtre principale
# ---------------------------------------------------------------

class AdminPanel(QMainWindow):
    def __init__(self, id_token: str, refresh_token: str, admin_email: str):
        super().__init__()
        self._id_token          = id_token
        self._refresh_token     = refresh_token
        self._admin_email       = admin_email
        self._clients: list     = []
        self._filtered_clients: list = []

        self.setWindowTitle("MyStrow - Admin")
        self.setMinimumSize(1000, 600)
        self._build_ui()
        self._load_clients()
        self._load_github_downloads()
        self._load_firestore_downloads()
        self._load_ga4_visits()
        self._load_fixture_count()

        # Rafraîchissement automatique du token toutes les 50 min (expire à 60 min)
        self._token_timer = QTimer(self)
        self._token_timer.timeout.connect(self._auto_refresh_token)
        self._token_timer.start(50 * 60 * 1000)

    def _auto_refresh_token(self):
        if not self._refresh_token:
            return
        def _do():
            from firebase_client import refresh_id_token
            return refresh_id_token(self._refresh_token)
        _run_async(self, _do,
                   on_success=self._on_token_refreshed,
                   on_error=lambda e: print(f"[Admin] Refresh token silencieux échoué : {e}"))

    def _on_token_refreshed(self, auth: dict):
        self._id_token = auth["id_token"]
        self._refresh_token = auth.get("refresh_token", self._refresh_token)
        _save_admin_cache(self._admin_email, self._refresh_token)

    def _token(self) -> str:
        """
        Jeton d'accès garanti frais, à utiliser à CHAQUE appel réseau plutôt que
        `self._id_token` capturé au démarrage.

        Le QTimer de 50 min ne suffit pas : il ne tourne pas pendant la mise en
        veille du PC, et un échec de renouvellement n'était que journalisé. Les
        pages chargées à la demande - la Modération en tête, seule page qui n'est
        peuplée qu'au clic sur son onglet - repartaient donc avec le jeton du
        démarrage, et affichaient une erreur HTTP brute là où les autres pages,
        chargées au démarrage, passaient sans souci.

        Appelé depuis le thread GUI ; le renouvellement (une requête vers
        securetoken.googleapis.com) n'a lieu que dans les 5 dernières minutes de
        validité, donc quasiment jamais pendant une session active.
        """
        if self._refresh_token and _token_seconds_left(self._id_token) < 300:
            try:
                from firebase_client import refresh_id_token
                self._on_token_refreshed(refresh_id_token(self._refresh_token))
            except Exception as exc:
                # On rend quand même le jeton courant : si la panne est réseau,
                # l'appel suivant produira une erreur bien plus parlante que
                # « impossible de renouveler le jeton ».
                print(f"[Admin] Renouvellement du jeton impossible : {exc}")

        if not _token_is_wellformed(self._id_token):
            # Ne JAMAIS partir avec un jeton absent ou tronqué : l'en-tête
            # devient « Bearer None » et Firestore répond 401 UNAUTHENTICATED,
            # une erreur qui ne ressemble en rien à sa cause (un jeton
            # simplement périmé, lui, donne 403 PERMISSION_DENIED - les deux
            # codes ont été vérifiés contre l'API réelle).
            self._warn_session_dead()
        return self._id_token or ""

    def _warn_session_dead(self):
        """Avertit une seule fois par session : sinon chaque page en échec
        empilerait sa propre boîte de dialogue."""
        if getattr(self, "_session_dead_warned", False):
            return
        self._session_dead_warned = True
        print(f"[Admin] Jeton inutilisable : {self._id_token!r}")
        QMessageBox.warning(
            self, "Session expirée",
            "Votre session administrateur n'est plus valide et n'a pas pu être "
            "renouvelée.\n\nFermez puis rouvrez l'admin panel pour vous "
            "reconnecter.",
        )

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_lay = QVBoxLayout(central)
        main_lay.setContentsMargins(0, 0, 0, 0)
        main_lay.setSpacing(0)

        # ── Header ── titre + outils admin ───────────────────────────────────
        header = QFrame()
        header.setFixedHeight(52)
        header.setStyleSheet(f"background: {BG_PANEL}; border-bottom: 1px solid #2a2a2a;")
        h_lay = QHBoxLayout(header)
        h_lay.setContentsMargins(20, 0, 16, 0)
        h_lay.setSpacing(8)

        title_lbl = QLabel("MyStrow  ·  Admin")
        title_lbl.setFont(QFont("Segoe UI", 13, QFont.Bold))
        title_lbl.setStyleSheet(f"color: {ACCENT}; background: transparent;")
        h_lay.addWidget(title_lbl)

        h_lay.addStretch()


        self.status_lbl = QLabel(self._admin_email)
        self.status_lbl.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px; background: transparent;")
        h_lay.addWidget(self.status_lbl)

        h_lay.addSpacing(10)

        btn_restart = QPushButton("↺  Redémarrer")
        btn_restart.setStyleSheet(_BTN_SECONDARY)
        btn_restart.setFixedHeight(32)
        btn_restart.setToolTip("Relancer MyStrow pour prendre en compte les dernières modifications")
        btn_restart.clicked.connect(self._on_restart)
        h_lay.addWidget(btn_restart)

        h_lay.addSpacing(6)

        btn_logout = QPushButton("Déconnexion")
        btn_logout.setStyleSheet(_BTN_RED)
        btn_logout.setFixedHeight(32)
        btn_logout.clicked.connect(self._on_logout)
        h_lay.addWidget(btn_logout)

        main_lay.addWidget(header)

        # ── Navigation Licences / Fixtures ────────────────────────────────────
        nav_bar = QFrame()
        nav_bar.setFixedHeight(38)
        nav_bar.setStyleSheet(f"background: {BG_PANEL}; border-bottom: 1px solid #1e1e1e;")
        nav_lay = QHBoxLayout(nav_bar)
        nav_lay.setContentsMargins(16, 0, 16, 0)
        nav_lay.setSpacing(4)

        _nav_active = (f"QPushButton {{ background: transparent; color: {ACCENT};"
                       f" border: none; border-bottom: 2px solid {ACCENT};"
                       f" border-radius: 0; font-size: 12px; font-weight: bold; padding: 0 14px; }}")
        _nav_idle   = (f"QPushButton {{ background: transparent; color: {TEXT_DIM};"
                       f" border: none; border-bottom: 2px solid transparent;"
                       f" border-radius: 0; font-size: 12px; padding: 0 14px; }}"
                       f"QPushButton:hover {{ color: {TEXT}; }}")

        self._btn_nav_stats = QPushButton("Stats")
        self._btn_nav_stats.setFixedHeight(38)
        self._btn_nav_stats.setStyleSheet(_nav_active)
        self._btn_nav_stats.clicked.connect(lambda: self._switch_view(0))
        nav_lay.addWidget(self._btn_nav_stats)

        self._btn_nav_lic = QPushButton("Licences")
        self._btn_nav_lic.setFixedHeight(38)
        self._btn_nav_lic.setStyleSheet(_nav_idle)
        self._btn_nav_lic.clicked.connect(lambda: self._switch_view(1))
        nav_lay.addWidget(self._btn_nav_lic)

        self._btn_nav_fix = QPushButton("Fixtures")
        self._btn_nav_fix.setFixedHeight(38)
        self._btn_nav_fix.setStyleSheet(_nav_idle)
        self._btn_nav_fix.clicked.connect(lambda: self._switch_view(2))
        nav_lay.addWidget(self._btn_nav_fix)

        self._btn_nav_release = QPushButton("Release")
        self._btn_nav_release.setFixedHeight(38)
        self._btn_nav_release.setStyleSheet(_nav_idle)
        self._btn_nav_release.clicked.connect(lambda: self._switch_view(3))
        nav_lay.addWidget(self._btn_nav_release)

        # Builds de l'app tablette (Android + iOS) via l'API Codemagic.
        self._btn_nav_cm = QPushButton("Apps tablette")
        self._btn_nav_cm.setFixedHeight(38)
        self._btn_nav_cm.setStyleSheet(_nav_idle)
        self._btn_nav_cm.clicked.connect(lambda: self._switch_view(10))
        nav_lay.addWidget(self._btn_nav_cm)

        self._btn_nav_dl = QPushButton("Téléchargements")
        self._btn_nav_dl.setFixedHeight(38)
        self._btn_nav_dl.setStyleSheet(_nav_idle)
        self._btn_nav_dl.clicked.connect(lambda: self._switch_view(4))
        nav_lay.addWidget(self._btn_nav_dl)

        self._btn_nav_analytics = QPushButton("Analytics")
        self._btn_nav_analytics.setFixedHeight(38)
        self._btn_nav_analytics.setStyleSheet(_nav_idle)
        self._btn_nav_analytics.clicked.connect(lambda: self._switch_view(5))
        nav_lay.addWidget(self._btn_nav_analytics)

        # Modération des fixtures proposées par les utilisateurs. Le libellé
        # porte le nombre de dossiers en attente, sinon la file se remplit sans
        # que personne ne la regarde.
        self._btn_nav_mod = QPushButton("Modération")
        self._btn_nav_mod.setFixedHeight(38)
        self._btn_nav_mod.setStyleSheet(_nav_idle)
        self._btn_nav_mod.clicked.connect(lambda: self._switch_view(6))
        nav_lay.addWidget(self._btn_nav_mod)

        # Commandes physiques : interfaces seules (Fanny) et packs (MCF).
        self._btn_nav_cmd = QPushButton("Interfaces")
        self._btn_nav_cmd.setFixedHeight(38)
        self._btn_nav_cmd.setStyleSheet(_nav_idle)
        self._btn_nav_cmd.clicked.connect(lambda: self._switch_view(7))
        nav_lay.addWidget(self._btn_nav_cmd)

        # Boîtiers maison : initialisation à la chaîne (flash + offre + suivi).
        self._btn_nav_bx = QPushButton("Boîtiers")
        self._btn_nav_bx.setFixedHeight(38)
        self._btn_nav_bx.setStyleSheet(_nav_idle)
        self._btn_nav_bx.clicked.connect(lambda: self._switch_view(8))
        nav_lay.addWidget(self._btn_nav_bx)

        # Phrases et erreurs de l'assistant remontées par les clients (avec accord).
        self._btn_nav_asst = QPushButton("Assistant")
        self._btn_nav_asst.setFixedHeight(38)
        self._btn_nav_asst.setStyleSheet(_nav_idle)
        self._btn_nav_asst.clicked.connect(lambda: self._switch_view(9))
        nav_lay.addWidget(self._btn_nav_asst)

        # MyStrow Light : sessions en direct et historique (relais live.mystrow.fr).
        self._btn_nav_up = QPushButton("MyStrow Light")
        self._btn_nav_up.setFixedHeight(38)
        self._btn_nav_up.setStyleSheet(_nav_idle)
        self._btn_nav_up.clicked.connect(lambda: self._switch_view(11))
        nav_lay.addWidget(self._btn_nav_up)

        nav_lay.addStretch()
        main_lay.addWidget(nav_bar)

        # ── Stacked content ───────────────────────────────────────────────────
        self._content_stack = QStackedWidget()
        main_lay.addWidget(self._content_stack, 1)

        # ── Page 0 : Stats (sera construite par _build_stats_page) ────────────

        # ── Page 1 : Licences ─────────────────────────────────────────────────
        lic_page = QWidget()
        lic_lay = QVBoxLayout(lic_page)
        lic_lay.setContentsMargins(0, 0, 0, 0)
        lic_lay.setSpacing(0)

        # ── Barre recherche + compteur ────────────────────────────────────────
        search_bar = QFrame()
        search_bar.setFixedHeight(46)
        search_bar.setStyleSheet(f"background: {BG_MAIN}; border-bottom: 1px solid #242424;")
        s_lay = QHBoxLayout(search_bar)
        s_lay.setContentsMargins(20, 0, 20, 0)
        s_lay.setSpacing(10)

        search_icon = QLabel("🔍")
        search_icon.setStyleSheet("background: transparent; font-size: 13px;")
        s_lay.addWidget(search_icon)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Rechercher par email, plan, statut, source…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setFixedHeight(30)
        self.search_edit.setStyleSheet(f"""
            QLineEdit {{
                background: {BG_INPUT}; color: {TEXT};
                border: 1px solid #3a3a3a; border-radius: 5px;
                padding: 0 10px; font-size: 12px;
            }}
            QLineEdit:focus {{ border: 1px solid {ACCENT}; }}
        """)
        self.search_edit.textChanged.connect(self._on_search)
        s_lay.addWidget(self.search_edit)

        self.count_lbl = QLabel("")
        self.count_lbl.setStyleSheet(
            f"color: {TEXT_DIM}; font-size: 11px; background: transparent; min-width: 90px;"
        )
        self.count_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        s_lay.addWidget(self.count_lbl)

        lic_lay.addWidget(search_bar)

        # ── Indicateur de chargement ──────────────────────────────────────────
        self.loading_lbl = QLabel("Chargement…")
        self.loading_lbl.setAlignment(Qt.AlignCenter)
        self.loading_lbl.setStyleSheet(f"color: {TEXT_DIM}; font-size: 13px; padding: 20px;")
        self.loading_lbl.hide()
        lic_lay.addWidget(self.loading_lbl)

        # ── Tableau ───────────────────────────────────────────────────────────
        self.table = QTableWidget()
        self.table.setColumnCount(7)
        self.table.setHorizontalHeaderLabels(
            ["Email", "Plan", "Forfait", "Source", "Expiration", "Statut", "Machines"]
        )
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.Stretch)
        for col in range(1, 7):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        lic_lay.addWidget(self.table)

        # ── Barre d'actions client ────────────────────────────────────────────
        action_bar = QFrame()
        action_bar.setFixedHeight(56)
        action_bar.setStyleSheet(f"background: {BG_PANEL}; border-top: 1px solid #2a2a2a;")
        a_lay = QHBoxLayout(action_bar)
        a_lay.setContentsMargins(20, 0, 20, 0)
        a_lay.setSpacing(8)

        # Créer nouveau client - toujours actif
        self.btn_new = QPushButton("＋  Nouveau client")
        self.btn_new.setStyleSheet(_BTN_PRIMARY)
        self.btn_new.setFixedHeight(36)
        self.btn_new.clicked.connect(self._on_new_client)
        a_lay.addWidget(self.btn_new)

        a_lay.addSpacing(12)
        sep1 = QFrame(); sep1.setFrameShape(QFrame.VLine)
        sep1.setStyleSheet("QFrame { color: #333; max-height: 28px; }")
        a_lay.addWidget(sep1)
        a_lay.addSpacing(8)

        # Actions sur le client sélectionné
        self.btn_renew = QPushButton("Renouveler")
        self.btn_renew.setStyleSheet(_BTN_GREEN)
        self.btn_renew.setFixedHeight(36)
        self.btn_renew.setEnabled(False)
        self.btn_renew.clicked.connect(self._on_renew)
        a_lay.addWidget(self.btn_renew)

        self.btn_reset_pwd = QPushButton("Renvoyer MDP")
        self.btn_reset_pwd.setStyleSheet(_BTN_SECONDARY)
        self.btn_reset_pwd.setFixedHeight(36)
        self.btn_reset_pwd.setEnabled(False)
        self.btn_reset_pwd.clicked.connect(self._on_reset_pwd)
        a_lay.addWidget(self.btn_reset_pwd)

        self.btn_force_pwd = QPushButton("Forcer MDP")
        self.btn_force_pwd.setStyleSheet(_BTN_SECONDARY)
        self.btn_force_pwd.setFixedHeight(36)
        self.btn_force_pwd.setEnabled(False)
        self.btn_force_pwd.clicked.connect(self._on_force_pwd)
        a_lay.addWidget(self.btn_force_pwd)

        self.btn_machines = QPushButton("Machines")
        self.btn_machines.setStyleSheet(_BTN_SECONDARY)
        self.btn_machines.setFixedHeight(36)
        self.btn_machines.setEnabled(False)
        self.btn_machines.clicked.connect(self._on_machines)
        a_lay.addWidget(self.btn_machines)

        self.btn_stripe_open = QPushButton("Stripe ↗")
        self.btn_stripe_open.setStyleSheet("""
            QPushButton { background:#635bff; color:white; border:none;
                          border-radius:4px; font-size:12px; font-weight:bold;
                          padding: 0 14px; }
            QPushButton:hover { background:#7a73ff; }
            QPushButton:disabled { background:#252525; color:#444; border:1px solid #333; }
        """)
        self.btn_stripe_open.setFixedHeight(36)
        self.btn_stripe_open.setEnabled(False)
        self.btn_stripe_open.clicked.connect(self._on_stripe_open)
        a_lay.addWidget(self.btn_stripe_open)

        self.btn_cancel_sub = QPushButton("Annuler abo.")
        self.btn_cancel_sub.setStyleSheet("""
            QPushButton { background:transparent; color:#9c27b0; border:1px solid #7b1fa2;
                          border-radius:4px; font-size:12px; font-weight:bold;
                          padding: 0 12px; }
            QPushButton:hover { background:#7b1fa2; color:white; }
            QPushButton:disabled { color:#444; border-color:#333; }
        """)
        self.btn_cancel_sub.setFixedHeight(36)
        self.btn_cancel_sub.setEnabled(False)
        self.btn_cancel_sub.clicked.connect(self._on_cancel_subscription)
        a_lay.addWidget(self.btn_cancel_sub)

        # Retour d'un boitier (Amazon, retractation) : ne s'active que pour un
        # client dont la licence vient effectivement d'une activation boitier.
        self.btn_boitier_return = QPushButton("Retour boîtier")
        self.btn_boitier_return.setStyleSheet(f"""
            QPushButton {{ background:transparent; color:{ORANGE}; border:1px solid #7a5210;
                          border-radius:4px; font-size:12px; font-weight:bold;
                          padding: 0 12px; }}
            QPushButton:hover {{ background:#7a5210; color:white; }}
            QPushButton:disabled {{ color:#444; border-color:#333; }}
        """)
        self.btn_boitier_return.setFixedHeight(36)
        self.btn_boitier_return.setEnabled(False)
        self.btn_boitier_return.clicked.connect(self._on_boitier_return)
        a_lay.addWidget(self.btn_boitier_return)

        a_lay.addStretch()

        # Supprimer - danger, isolé à droite
        self.btn_delete = QPushButton("🗑  Supprimer")
        self.btn_delete.setStyleSheet(f"""
            QPushButton {{ background:transparent; color:{RED}; border:1px solid #6a2020;
                          border-radius:4px; font-size:11px; padding: 0 12px; }}
            QPushButton:hover {{ background:{RED}; color:white; }}
            QPushButton:disabled {{ color:#444; border-color:#333; }}
        """)
        self.btn_delete.setFixedHeight(36)
        self.btn_delete.setEnabled(False)
        self.btn_delete.clicked.connect(self._on_delete)
        a_lay.addWidget(self.btn_delete)

        lic_lay.addWidget(action_bar)

        # ── Page 0 : Stats ────────────────────────────────────────────────────
        self._build_stats_page()

        # ── Ajout de la page Licences (index 1) ───────────────────────────────
        self._content_stack.addWidget(lic_page)

        # ── Page 2 : Fixtures ─────────────────────────────────────────────────
        self._build_fixtures_panel()

        # ── Page 3 : Release ──────────────────────────────────────────────────
        self._build_release_panel()

        # ── Page 4 : Téléchargements ──────────────────────────────────────────
        self._build_downloads_panel()

        # ── Page 5 : Analytics ────────────────────────────────────────────────
        self._build_analytics_panel()

        # ── Page 6 : Modération des contributions ─────────────────────────────
        self._build_moderation_panel()

        # ── Page 7 : Commandes d'interfaces ───────────────────────────────────
        self._build_commandes_panel()

        # ── Page 8 : Boîtiers maison (initialisation + suivi) ─────────────────
        self._build_boitiers_panel()

        # ── Page 9 : Assistant (phrases et erreurs remontées) ─────────────────
        self._build_assistant_panel()

        # ── Page 10 : Apps tablette (builds Codemagic) ────────────────────────
        from codemagic_panel import CodemagicPanel
        self._cm_panel = CodemagicPanel()
        self._content_stack.addWidget(self._cm_panel)

        # ── Page 11 : MyStrow Light (direct + historique des sessions) ───────────
        from up_panel import UpPanel
        self._up_tok = ""
        self._up_panel = UpPanel(resoudre_clients=self._up_resoudre_clients)
        self._content_stack.addWidget(self._up_panel)

    def _up_resoudre_clients(self, uids) -> dict:
        """uid → email pour l'onglet MyStrow Light (appelé dans un fil) : la liste des
        licences déjà chargée, sinon une lecture avec le jeton pris au clic."""
        clients = getattr(self, "_clients", None) or []
        noms = {c.get("_uid"): c.get("email", "") for c in clients if c.get("_uid")}
        if not set(uids) <= set(noms) and self._up_tok:
            noms.update({c.get("_uid"): c.get("email", "")
                         for c in _query_all_licenses(self._up_tok) if c.get("_uid")})
        return {u: noms[u] for u in uids if noms.get(u)}

    # ------------------------------------------------------------------

    # ── Page Stats ────────────────────────────────────────────────────────────

    def _build_stats_page(self):
        """Construit la page Stats complète (onglet index 0)."""
        page = QWidget()
        page.setStyleSheet(f"background: {BG_MAIN};")
        root = QVBoxLayout(page)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self._content_stack.addWidget(page)

        # ── En-tête ───────────────────────────────────────────────────────────
        hdr = QFrame()
        hdr.setFixedHeight(46)
        hdr.setStyleSheet(f"background:{BG_PANEL}; border-bottom:1px solid #1e1e1e;")
        hdr_lay = QHBoxLayout(hdr)
        hdr_lay.setContentsMargins(20, 0, 20, 0)
        lbl_title = QLabel("Vue d'ensemble")
        lbl_title.setFont(QFont("Segoe UI", 12, QFont.Bold))
        lbl_title.setStyleSheet(f"color:{TEXT}; background:transparent;")
        hdr_lay.addWidget(lbl_title)
        hdr_lay.addStretch()
        btn_ref = QPushButton("↺  Actualiser")
        btn_ref.setFixedHeight(28)
        btn_ref.setStyleSheet(_BTN_SECONDARY)
        btn_ref.clicked.connect(lambda: (self._load_clients(), self._load_github_downloads(), self._load_firestore_downloads(), self._load_ga4_visits(), self._load_fixture_count()))
        hdr_lay.addWidget(btn_ref)
        root.addWidget(hdr)

        # ── Zone scrollable ───────────────────────────────────────────────────
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border:none; }")
        inner = QWidget()
        inner.setStyleSheet(f"background:{BG_MAIN};")
        inner_lay = QVBoxLayout(inner)
        inner_lay.setContentsMargins(24, 20, 24, 24)
        inner_lay.setSpacing(20)
        scroll.setWidget(inner)
        root.addWidget(scroll, 1)

        # ── EN HAUT : courbes jour après jour (téléchargements + abonnements) ──
        # Une seule carte pour les 3 séries : même axe des dates, légende
        # cliquable (masquer / afficher une série) qui porte le total.
        self._activity_chart = _ActivityChart()
        act_card = QFrame()
        act_card.setObjectName("actCard")
        act_card.setStyleSheet(
            f"QFrame#actCard {{ background:{BG_PANEL}; border-radius:10px;"
            f" border:1px solid #222; }}")
        acl = QVBoxLayout(act_card)
        acl.setContentsMargins(18, 14, 18, 12)
        acl.setSpacing(10)

        act_hdr = QHBoxLayout()
        act_hdr.setSpacing(8)
        act_tt = QVBoxLayout()
        act_tt.setSpacing(0)
        _t = QLabel("Activité")
        _t.setFont(QFont("Segoe UI", 12, QFont.Bold))
        _t.setStyleSheet(f"color:{TEXT}; background:transparent;")
        _st = QLabel(f"{STATS_WINDOW_DAYS} derniers jours · courbes lissées sur 7 jours,"
                     " chacune à sa propre échelle")
        _st.setStyleSheet("color:#666; font-size:11px; background:transparent;")
        act_tt.addWidget(_t)
        act_tt.addWidget(_st)
        act_hdr.addLayout(act_tt)
        act_hdr.addStretch()

        self._act_chips = {}
        for key, lbl, color, _style in _ActivityChart.SERIES:
            chip = QPushButton()
            chip.setCheckable(True)
            chip.setChecked(True)
            chip.setCursor(Qt.PointingHandCursor)
            chip.setFixedHeight(30)
            chip.setToolTip("Cliquer pour masquer / afficher la courbe")
            # rgba() et non « #RRGGBBAA » : Qt lit les 8 chiffres en #AARRGGBB
            _r, _g, _b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
            chip.setStyleSheet(
                "QPushButton { background:#181818; color:#555; border:1px solid #262626;"
                " border-radius:15px; padding:0 14px; font-size:12px; text-align:left; }"
                f"QPushButton:checked {{ color:{TEXT}; border-color:rgba({_r},{_g},{_b},90);"
                f" background:rgba({_r},{_g},{_b},22); }}"
                "QPushButton:hover { border-color:#444; }")
            chip._lbl, chip._color = lbl, color

            def _dot(col):
                from PySide6.QtGui import QPixmap, QPainter, QIcon
                pm = QPixmap(10, 10)
                pm.fill(Qt.transparent)
                pt = QPainter(pm)
                pt.setRenderHint(QPainter.Antialiasing)
                pt.setPen(Qt.NoPen)
                pt.setBrush(QColor(col))
                pt.drawEllipse(1, 1, 8, 8)
                pt.end()
                return QIcon(pm)
            chip._ic_on, chip._ic_off = _dot(color), _dot("#3a3a3a")

            def _chip_text(c=chip, total=None):
                c.setIcon(c._ic_on if c.isChecked() else c._ic_off)
                c.setText(f" {c._lbl}" + (f"   {_fmt_int(total)}" if total is not None else ""))
                c._total = total
            chip._render = _chip_text
            _chip_text()
            chip.toggled.connect(lambda on, k=key, c=chip: (
                self._activity_chart.set_series_visible(k, on), c._render(c, c._total)))
            act_hdr.addWidget(chip)
            self._act_chips[key] = chip
        acl.addLayout(act_hdr)
        acl.addWidget(self._activity_chart, 1)

        def _on_total(key, total):
            c = self._act_chips.get(key)
            if c is not None:
                c._render(c, total)
        self._activity_chart.totals_changed.connect(_on_total)
        inner_lay.addWidget(act_card)

        self._visits_sparkline = _SeriesFeed(self._activity_chart, "visits")
        self._dl_sparkline = _SeriesFeed(self._activity_chart, "dl")
        self._sparkline = _SeriesFeed(self._activity_chart, "subs")

        # ── Ligne 1 : KPI cards ───────────────────────────────────────────────
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(12)

        def _kpi(icon, label, color=ACCENT):
            card = QFrame()
            card.setStyleSheet(
                f"QFrame {{ background:{BG_PANEL}; border-radius:8px;"
                f" border:1px solid #222; }}")
            card.setFixedHeight(90)
            cl = QVBoxLayout(card)
            cl.setContentsMargins(16, 10, 16, 10)
            cl.setSpacing(2)
            top = QHBoxLayout()
            top.setSpacing(6)
            li = QLabel(icon)
            li.setStyleSheet(f"color:{color}; font-size:15px; background:transparent;")
            top.addWidget(li)
            lv = QLabel("-")
            lv.setFont(QFont("Segoe UI", 22, QFont.Bold))
            lv.setStyleSheet(f"color:{color}; background:transparent;")
            top.addWidget(lv, 1)
            cl.addLayout(top)
            ln = QLabel(label)
            ln.setStyleSheet(f"color:{TEXT_DIM}; font-size:11px; background:transparent;")
            cl.addWidget(ln)
            return card, lv

        card, self._stat_downloads = _kpi("↓", "Téléchargements GitHub")
        kpi_row.addWidget(card)
        card, self._stat_total    = _kpi("◉", "Licences totales", "#ffffff")
        kpi_row.addWidget(card)
        card, self._stat_active   = _kpi("✔", "Actives", "#2ecc71")
        kpi_row.addWidget(card)
        inner_lay.addLayout(kpi_row)

        # ── Ligne 1a : les abonnements, total puis détail ─────────────────────
        # Le total et son détail tiennent sur UNE ligne pour que le
        # rapprochement « actifs = mensuels + annuels » se lise sans quitter des
        # yeux la rangée. Les licences à vie restent volontairement HORS de ce
        # total (elles ne se renouvellent pas) : d'où leur place en fin de
        # ligne, après le MRR, séparées de l'addition qui précède.
        kpi_row_subs = QHBoxLayout()
        kpi_row_subs.setSpacing(12)
        card, self._stat_subs         = _kpi("⟳", "Abonnements actifs", "#2ecc71")
        kpi_row_subs.addWidget(card)
        card, self._stat_subs_monthly = _kpi("↻", "Mensuels", "#2ecc71")
        kpi_row_subs.addWidget(card)
        card, self._stat_subs_annual  = _kpi("◆", "Annuels", "#1abc9c")
        kpi_row_subs.addWidget(card)
        card, self._stat_mrr          = _kpi("€", "CA mensuel (HT est.)", "#f1c40f")
        self._stat_mrr_card = card
        kpi_row_subs.addWidget(card)
        card, self._stat_lifetime     = _kpi("∞", "À vie", "#635bff")
        kpi_row_subs.addWidget(card)
        inner_lay.addLayout(kpi_row_subs)

        # ── Ligne 1b : KPI secondaires ────────────────────────────────────────
        kpi_row2 = QHBoxLayout()
        kpi_row2.setSpacing(12)
        card, self._stat_new_month  = _kpi("★",  "Nouveaux ce mois",     "#3498db")
        kpi_row2.addWidget(card)
        card, self._stat_fixtures   = _kpi("◈",  "Fixtures (bibliothèque)", "#9b6bd6")
        kpi_row2.addWidget(card)
        card, self._stat_avg_mach   = _kpi("∅",  "Moy. machines/lic",    TEXT_DIM)
        kpi_row2.addWidget(card)
        card, self._stat_paid       = _kpi("$",  "Licences payées",      "#635bff")
        kpi_row2.addWidget(card)
        card, self._stat_releases_month = _kpi("⬆", "Releases ce mois",    "#e67e22")
        kpi_row2.addWidget(card)
        inner_lay.addLayout(kpi_row2)

        # ── Ligne 2 : Plans + Activité 30j ───────────────────────────────────
        mid = QHBoxLayout()
        mid.setSpacing(16)

        # ── Plans ──────────────────────────────────────────────────────────
        plan_card = QFrame()
        plan_card.setStyleSheet(
            f"QFrame {{ background:{BG_PANEL}; border-radius:8px; border:1px solid #222; }}")
        plan_card.setFixedWidth(280)
        plan_lay = QVBoxLayout(plan_card)
        plan_lay.setContentsMargins(16, 14, 16, 14)
        plan_lay.setSpacing(10)

        t = QLabel("Répartition plans")
        t.setFont(QFont("Segoe UI", 11, QFont.Bold))
        t.setStyleSheet(f"color:{TEXT}; background:transparent;")
        plan_lay.addWidget(t)

        self._stat_plan_bars: dict = {}
        for key, label, color in [
            ("lifetime", "À vie",   ACCENT),
            ("annual",   "Annuel",  "#9b59b6"),
            ("monthly",  "Mensuel", "#3498db"),
            ("stripe",   "Stripe",  "#635bff"),
            ("manuel",   "Manuel",  "#7f8c8d"),
        ]:
            row_w = QWidget()
            row_w.setStyleSheet("background:transparent;")
            row_l = QVBoxLayout(row_w)
            row_l.setContentsMargins(0, 0, 0, 0)
            row_l.setSpacing(2)

            top_row = QHBoxLayout()
            lbl_n = QLabel(label)
            lbl_n.setStyleSheet(f"color:{TEXT_DIM}; font-size:11px; background:transparent;")
            top_row.addWidget(lbl_n)
            top_row.addStretch()
            lbl_v = QLabel("-")
            lbl_v.setStyleSheet(f"color:{TEXT}; font-size:11px; font-weight:bold; background:transparent;")
            top_row.addWidget(lbl_v)
            row_l.addLayout(top_row)

            bar_bg = QFrame()
            bar_bg.setFixedHeight(6)
            bar_bg.setStyleSheet("background:#222; border-radius:3px;")
            bar_inner = QFrame(bar_bg)
            bar_inner.setFixedHeight(6)
            bar_inner.setStyleSheet(f"background:{color}; border-radius:3px;")
            bar_inner.resize(0, 6)

            row_l.addWidget(bar_bg)
            plan_lay.addWidget(row_w)
            self._stat_plan_bars[key] = (lbl_v, bar_bg, bar_inner)

        plan_lay.addStretch()
        mid.addWidget(plan_card)

        # ── Activité 30 derniers jours ─────────────────────────────────────
        act_card = QFrame()
        act_card.setStyleSheet(
            f"QFrame {{ background:{BG_PANEL}; border-radius:8px; border:1px solid #222; }}")
        act_lay = QVBoxLayout(act_card)
        act_lay.setContentsMargins(16, 14, 16, 14)
        act_lay.setSpacing(10)

        t2 = QLabel("Nouvelles licences - 30 derniers jours")
        t2.setFont(QFont("Segoe UI", 11, QFont.Bold))
        t2.setStyleSheet(f"color:{TEXT}; background:transparent;")
        act_lay.addWidget(t2)

        self._activity_container = QWidget()
        self._activity_container.setStyleSheet("background:transparent;")
        self._activity_layout = QVBoxLayout(self._activity_container)
        self._activity_layout.setContentsMargins(0, 0, 0, 0)
        self._activity_layout.setSpacing(4)
        act_lay.addWidget(self._activity_container)
        act_lay.addStretch()
        mid.addWidget(act_card, 1)

        inner_lay.addLayout(mid)

        # ── Ligne 3 : Clients récents ─────────────────────────────────────────
        row4 = QHBoxLayout()
        row4.setSpacing(16)

        # Clients récents
        recent_card = QFrame()
        recent_card.setStyleSheet(
            f"QFrame {{ background:{BG_PANEL}; border-radius:8px; border:1px solid #222; }}")
        recent_lay = QVBoxLayout(recent_card)
        recent_lay.setContentsMargins(16, 14, 16, 14)
        recent_lay.setSpacing(8)
        t5 = QLabel("Inscriptions récentes")
        t5.setFont(QFont("Segoe UI", 11, QFont.Bold))
        t5.setStyleSheet(f"color:{TEXT}; background:transparent;")
        recent_lay.addWidget(t5)
        self._recent_table = QTableWidget()
        self._recent_table.setColumnCount(4)
        self._recent_table.setHorizontalHeaderLabels(["Email", "Plan", "Source", "Date"])
        self._recent_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self._recent_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self._recent_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self._recent_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self._recent_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._recent_table.setSelectionMode(QAbstractItemView.NoSelection)
        self._recent_table.verticalHeader().setVisible(False)
        self._recent_table.setShowGrid(False)
        self._recent_table.setAlternatingRowColors(True)
        self._recent_table.setFixedHeight(220)
        recent_lay.addWidget(self._recent_table)
        row4.addWidget(recent_card, 2)

        inner_lay.addLayout(row4)
        inner_lay.addStretch()

    def _refresh_stats(self):
        """Met à jour tous les widgets de la page Stats depuis self._clients."""
        from collections import defaultdict
        now = datetime.now(timezone.utc).timestamp()
        today = datetime.now(timezone.utc).date()

        total = len(self._clients)
        active = expiring = expired = machines = 0
        active_subs = 0          # abonnements récurrents en cours (hors manuel / à vie)
        subs_monthly = subs_annual = subs_lifetime = 0   # répartition affichée sous le KPI
        stripe_count = 0
        plan_counts: dict = {"lifetime": 0, "annual": 0, "monthly": 0,
                             "stripe": 0, "manuel": 0}
        daily_30: dict = defaultdict(int)   # date_str -> nb inscriptions (30j)
        daily_90: dict = defaultdict(int)   # date_str -> nb inscriptions (90j)
        new_this_month = 0
        first_of_month = today.replace(day=1)

        clients_with_date = []

        for c in self._clients:
            expiry    = c.get("expiry_utc", 0)
            days_left = int((expiry - now) / 86400) if expiry else -1
            if days_left > 30:   active    += 1
            elif days_left >= 0: expiring  += 1
            else:                expired   += 1
            machines += len(c.get("machines", []))
            pt = c.get("plan_type", "")
            # Abonnement actif = forfait récurrent + client Stripe + non résilié
            # + non expiré.
            #
            # Le critère est `stripe_customer_id` et NON `stripe_subscription_id`
            # comme avant : ce dernier était effacé à chaque renouvellement (14
            # abonnés actifs manquaient au compteur le 12/08/2026), et il reste
            # vidé volontairement par `_revoke_license` à la résiliation - d'où
            # la lecture de `plan`, qui est le vrai marqueur d'un abonnement
            # résilié. L'identifiant client, lui, survit à tout.
            if pt in ("monthly", "annual") and c.get("stripe_customer_id") \
                    and c.get("plan") != "expired" and days_left >= 0:
                active_subs += 1
                if pt == "monthly":
                    subs_monthly += 1
                else:
                    subs_annual += 1
            # Les licences à vie ne sont PAS des abonnements (aucun
            # renouvellement) : hors compteur, mais rappelées sous la carte car
            # elles font partie des clients payants actifs.
            elif pt == "lifetime" and c.get("plan") != "expired" and days_left >= 0:
                subs_lifetime += 1
            if pt in plan_counts:
                plan_counts[pt] += 1
            if c.get("stripe_customer_id"):
                plan_counts["stripe"] += 1
                stripe_count += 1
            else:
                plan_counts["manuel"] += 1
            created = c.get("created_utc")
            if created:
                try:
                    d = datetime.fromtimestamp(float(created), tz=timezone.utc).date()
                    age = (today - d).days
                    if age <= 30:
                        daily_30[d.isoformat()] += 1
                    if age <= 90:
                        daily_90[d.isoformat()] += 1
                    if d >= first_of_month:
                        new_this_month += 1
                    clients_with_date.append((d, c))
                except Exception:
                    pass

        # ── KPI ligne 1 ──────────────────────────────────────────────────────
        self._stat_subs.setText(str(active_subs))
        self._stat_subs_monthly.setText(str(subs_monthly))
        self._stat_subs_annual.setText(str(subs_annual))
        self._stat_lifetime.setText(str(subs_lifetime))

        # ── Chiffre d'affaires mensuel récurrent (MRR) ───────────────────────
        # Un annuel est lissé sur 12 mois : c'est la convention du MRR, sinon
        # le chiffre bondirait le mois de l'encaissement et retomberait à zéro
        # les onze suivants. Les licences à vie en sont EXCLUES - un paiement
        # unique n'est pas récurrent, l'inclure gonflerait un indicateur censé
        # dire « combien rentre le mois prochain sans rien vendre de neuf ».
        _mrr_ttc = (subs_monthly * PRICE_MONTHLY_TTC
                    + subs_annual * PRICE_ANNUAL_TTC / 12.0)
        _mrr_ht  = _mrr_ttc / (1.0 + TVA_RATE_PCT / 100.0)
        self._stat_mrr.setText(f"{_mrr_ht:,.0f} €".replace(",", " "))
        self._stat_mrr_card.setToolTip(
            f"Chiffre d'affaires mensuel récurrent - ESTIMATION.\n\n"
            f"  {subs_monthly} mensuels  × {PRICE_MONTHLY_TTC:.2f} €\n"
            f"  {subs_annual} annuels   × {PRICE_ANNUAL_TTC:.2f} € / 12"
            f"  = {PRICE_ANNUAL_TTC / 12.0:.2f} € / mois\n"
            f"  ─────────────────────────────\n"
            f"  {_mrr_ttc:,.2f} € TTC   →   {_mrr_ht:,.2f} € HT"
            f"  (TVA {TVA_RATE_PCT:.0f} %)\n\n"
            f"Annuels lissés sur 12 mois. Licences à vie exclues : un paiement\n"
            f"unique n'est pas récurrent.\n\n"
            f"⚠️ Calculé aux tarifs D'AUJOURD'HUI. Les abonnés entrés sur un\n"
            f"ancien tarif sont comptés au prix actuel - le panneau n'a pas\n"
            f"accès à l'API Stripe. Le chiffre exact est sur le tableau de bord."
            .replace(",", " "))
        self._stat_total.setText(str(total))
        self._stat_active.setText(str(active))

        # ── KPI ligne 2 ──────────────────────────────────────────────────────
        self._stat_new_month.setText(str(new_this_month))

        avg_mach = f"{machines / total:.1f}" if total else "-"
        self._stat_avg_mach.setText(avg_mach)

        self._stat_paid.setText(str(stripe_count))

        # ── Barres plans ─────────────────────────────────────────────────────
        max_plan = max(plan_counts.values(), default=1) or 1
        for key, (lbl_v, bar_bg, bar_inner) in self._stat_plan_bars.items():
            n = plan_counts.get(key, 0)
            lbl_v.setText(str(n))
            bar_bg.show()
            bar_inner._ratio = n / max_plan
            bar_inner.setFixedWidth(max(2, int(bar_bg.width() * n / max_plan)))

        # ── Activité 30j ─────────────────────────────────────────────────────
        for i in reversed(range(self._activity_layout.count())):
            w = self._activity_layout.itemAt(i).widget()
            if w: w.deleteLater()

        if daily_30:
            max_day = max(daily_30.values(), default=1)
            for day_str in sorted(daily_30.keys(), reverse=True):
                n = daily_30[day_str]
                row_w = QWidget()
                row_w.setStyleSheet("background:transparent;")
                row_l = QHBoxLayout(row_w)
                row_l.setContentsMargins(0, 0, 0, 0)
                row_l.setSpacing(8)

                lbl_d = QLabel(day_str)
                lbl_d.setFixedWidth(90)
                lbl_d.setStyleSheet(f"color:{TEXT_DIM}; font-size:11px; background:transparent;")
                row_l.addWidget(lbl_d)

                bar_bg = QFrame()
                bar_bg.setFixedHeight(10)
                bar_bg.setStyleSheet("background:#222; border-radius:5px;")
                bar_fill = QFrame(bar_bg)
                bar_fill.setFixedHeight(10)
                fill_w = max(4, int(200 * n / max_day))
                bar_fill.setFixedWidth(fill_w)
                bar_fill.setStyleSheet(f"background:{ACCENT}; border-radius:5px;")
                row_l.addWidget(bar_bg, 1)

                lbl_n = QLabel(str(n))
                lbl_n.setFixedWidth(24)
                lbl_n.setStyleSheet(f"color:{ACCENT}; font-size:11px; font-weight:bold; background:transparent;")
                row_l.addWidget(lbl_n)

                self._activity_layout.addWidget(row_w)
        else:
            lbl_empty = QLabel("Aucune donnée created_utc disponible")
            lbl_empty.setStyleSheet(f"color:{TEXT_DIM}; font-size:11px;")
            self._activity_layout.addWidget(lbl_empty)

        # ── Sparkline 90j ────────────────────────────────────────────────────
        if daily_90:
            self._sparkline.set_data(_daily_window(daily_90))
        else:
            self._sparkline.set_data([])

        # ── Clients récents ───────────────────────────────────────────────────
        clients_with_date.sort(key=lambda x: x[0], reverse=True)
        recent = clients_with_date[:8]
        _forfait_labels = {"monthly": "Mensuel", "annual": "Annuel", "lifetime": "À vie"}
        self._recent_table.setRowCount(len(recent))
        for i, (d, c) in enumerate(recent):
            email  = c.get("email", "")
            plan   = _forfait_labels.get(c.get("plan_type", ""), c.get("plan_type", "-"))
            source = "Stripe" if c.get("stripe_customer_id") else "Manuel"
            src_color = "#635bff" if source == "Stripe" else TEXT_DIM
            self._recent_table.setItem(i, 0, QTableWidgetItem(email))
            self._recent_table.setItem(i, 1, QTableWidgetItem(plan))
            src_item = QTableWidgetItem(source)
            src_item.setForeground(QColor(src_color))
            self._recent_table.setItem(i, 2, src_item)
            self._recent_table.setItem(i, 3, QTableWidgetItem(d.isoformat()))

    def _load_github_downloads(self):
        """Récupère les téléchargements par release GitHub (avec pagination)."""
        if not _RELEASE_OK:
            return
        self._stat_downloads.setText("…")

        def _fetch():
            all_releases = []
            page = 1
            while True:
                releases = _release_gh_api(f"/releases?per_page=100&page={page}")
                if not releases:
                    break
                all_releases.extend(releases)
                if len(releases) < 100:
                    break
                page += 1
            return all_releases

        def _on_releases(releases: list):
            if not releases:
                self._stat_downloads.setText("-")
                self._stat_releases_month.setText("-")
                return
            total = sum(
                asset.get("download_count", 0)
                for rel in releases
                for asset in rel.get("assets", [])
            )
            n_str = f"{total:,}".replace(",", "\u202f")
            self._stat_downloads.setText(n_str)
            self._dl_kpi_total.setText(n_str)

            # Releases publiées ce mois-ci
            now = datetime.now(timezone.utc)
            this_month = (now.year, now.month)
            count_this_month = sum(
                1 for rel in releases
                if rel.get("published_at", "")[:7] == f"{this_month[0]:04d}-{this_month[1]:02d}"
            )
            self._stat_releases_month.setText(str(count_this_month))

            self._populate_releases_table(releases)
            # Barres par version (somme par tag)
            from collections import defaultdict
            by_tag: dict = defaultdict(int)
            for rel in releases:
                tag = rel.get("tag_name", "?")
                for asset in rel.get("assets", []):
                    by_tag[tag] += asset.get("download_count", 0)
        _run_async(self, _fetch, on_success=_on_releases,
                   on_error=lambda _: self._stat_downloads.setText("-"))

    def _load_fixture_count(self):
        """Tuile « Fixtures (bibliothèque) » : taille de gdtf_fixtures, comptée
        côté serveur (pas besoin d'ouvrir la page Fixtures)."""
        if not hasattr(self, "_stat_fixtures"):
            return

        def _ok(n):
            self._stat_fixtures.setText(f"{int(n):,}".replace(",", " "))

        def _err(msg):
            print(f"[stats] comptage des fixtures impossible : {msg}")
            self._stat_fixtures.setText("-")

        _run_async(self, _count_collection, "gdtf_fixtures", self._token(),
                   on_success=_ok, on_error=_err)

    def _load_ga4_visits(self):
        """Charge les visites du site par jour (GA4 via la Cloud Function) → courbe Stats."""
        if not hasattr(self, "_visits_sparkline"):
            return

        def _fetch():
            req = urllib.request.Request(
                GA4_VISITS_URL + "?days=90&metric=sessions",
                headers={"Authorization": f"Bearer {self._token()}"},
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode())

        def _on_ok(data):
            if not isinstance(data, list):
                self._visits_sparkline.set_data([])
                return
            raw = {r["date"]: int(r.get("visits", 0)) for r in data if r.get("date")}
            if not raw:
                self._visits_sparkline.set_data([])
                return
            # GA4 omet les jours à 0 → fenêtre commune aux 3 courbes
            self._visits_sparkline.set_data(_daily_window(raw))

        def _on_err(msg):
            print(f"[ga4_visits] {msg}")
            self._visits_sparkline.set_data([])

        _run_async(self, _fetch, on_success=_on_ok, on_error=_on_err)

    def _load_ga4_insights(self):
        """Charge le comportement des visiteurs (GA4) : tunnel, pages, sources."""
        if not hasattr(self, "_ga4_pages_table"):
            return
        self._ga4_status.setText("…")

        def _fetch():
            req = urllib.request.Request(
                GA4_INSIGHTS_URL + "?days=90",
                headers={"Authorization": f"Bearer {self._token()}"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())

        def _ok(data):
            if not isinstance(data, dict) or data.get("error"):
                msg = data.get("error", "?") if isinstance(data, dict) else "réponse invalide"
                self._ga4_status.setText(f"Erreur : {str(msg)[:90]}")
                return
            f = data.get("funnel", {})
            for key, lbl in self._ga4_funnel.items():
                lbl.setText(f"{int(f.get(key, 0)):,}".replace(",", " "))
            pages = data.get("top_pages", [])
            self._ga4_pages_table.setRowCount(len(pages))
            for i, p in enumerate(pages):
                self._ga4_pages_table.setItem(i, 0, QTableWidgetItem(p.get("page", "")))
                self._ga4_pages_table.setItem(i, 1, QTableWidgetItem(str(p.get("views", 0))))
                self._ga4_pages_table.setItem(i, 2, QTableWidgetItem(str(p.get("users", 0))))
            srcs = data.get("sources", [])
            self._ga4_sources_table.setRowCount(len(srcs))
            for i, s in enumerate(srcs):
                self._ga4_sources_table.setItem(i, 0, QTableWidgetItem(s.get("channel", "") or "(non défini)"))
                self._ga4_sources_table.setItem(i, 1, QTableWidgetItem(str(s.get("sessions", 0))))
            self._ga4_status.setText("")

        def _err(msg):
            self._ga4_status.setText(f"Erreur : {str(msg)[:90]}")

        _run_async(self, _fetch, on_success=_ok, on_error=_err)

    def _load_firestore_downloads(self):
        """Récupère les derniers téléchargements depuis Firestore et peuple le tableau."""
        self._dl_stats_lbl.setText("…")

        def _fetch():
            return _query_downloads(self._token())

        def _on_data(rows: list):
            total = len(rows)
            wins  = sum(1 for r in rows if r.get("platform") == "win")
            macs  = sum(1 for r in rows if r.get("platform") == "mac")
            self._dl_stats_lbl.setText(
                f"Total : {total}  |  Win : {wins}  |  Mac : {macs}"
            )
            self._dl_kpi_fs.setText(str(total))
            self._dl_kpi_win.setText(str(wins))
            self._dl_kpi_mac.setText(str(macs))
            self._dl_donut.set_data(wins, macs, total)
            self._dl_table.setRowCount(0)
            for r in rows:
                ts = r.get("ts")
                if isinstance(ts, datetime):
                    date_str = ts.strftime("%Y-%m-%d")
                    time_str = ts.strftime("%H:%M:%S")
                elif isinstance(ts, str):
                    try:
                        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                        date_str = dt.strftime("%Y-%m-%d")
                        time_str = dt.strftime("%H:%M:%S")
                    except Exception:
                        date_str = ts[:10]
                        time_str = ts[11:19] if len(ts) > 18 else ""
                else:
                    date_str = ""
                    time_str = ""

                platform = r.get("platform", "?")
                platform_label = "Windows" if platform == "win" else ("macOS" if platform == "mac" else platform)
                country = r.get("country", "?")
                city    = r.get("city", "?")

                row_idx = self._dl_table.rowCount()
                self._dl_table.insertRow(row_idx)
                self._dl_table.setItem(row_idx, 0, QTableWidgetItem(date_str))
                self._dl_table.setItem(row_idx, 1, QTableWidgetItem(time_str))
                plat_item = QTableWidgetItem(platform_label)
                plat_item.setForeground(QColor(ACCENT))
                self._dl_table.setItem(row_idx, 2, plat_item)
                self._dl_table.setItem(row_idx, 3, QTableWidgetItem(country))
                self._dl_table.setItem(row_idx, 4, QTableWidgetItem(city))

            # Histogramme par jour
            from collections import defaultdict as _dd
            daily: dict = _dd(int)
            for r in rows:
                ts = r.get("ts")
                if isinstance(ts, datetime):
                    d = ts.strftime("%Y-%m-%d")
                elif isinstance(ts, str):
                    d = ts[:10]
                else:
                    continue
                daily[d] += 1
            self._dl_daily_bars.set_data(sorted(daily.items()))

            # Courbe « Téléchargements par jour » de la page Stats : même
            # fenêtre que les visites et les abonnements (l'histogramme
            # ci-dessus, lui, garde tout l'historique).
            if hasattr(self, "_dl_sparkline"):
                self._dl_sparkline.set_data(_daily_window(daily))

        def _on_error(msg: str):
            self._dl_stats_lbl.setText(f"Erreur : {msg[:120]}")
            print(f"[downloads] ERREUR Firestore : {msg}")

        _run_async(self, _fetch, on_success=_on_data, on_error=_on_error)

    def _populate_releases_table(self, releases: list):
        rows = []
        for rel in releases:
            tag  = rel.get("tag_name", "")
            date = rel.get("published_at", "")[:10]
            for asset in rel.get("assets", []):
                rows.append((tag, date, asset.get("name", ""), asset.get("download_count", 0)))
        rows.sort(key=lambda r: r[1], reverse=True)

        self._releases_table.setRowCount(len(rows))
        for i, (tag, date, name, count) in enumerate(rows):
            self._releases_table.setItem(i, 0, QTableWidgetItem(tag))
            self._releases_table.setItem(i, 1, QTableWidgetItem(date))
            self._releases_table.setItem(i, 2, QTableWidgetItem(name))
            count_item = QTableWidgetItem(str(count))
            count_item.setTextAlignment(Qt.AlignCenter)
            count_item.setForeground(QColor(ACCENT))
            self._releases_table.setItem(i, 3, count_item)

    # ── Navigation ────────────────────────────────────────────────────────────

    def _switch_view(self, idx: int):
        _active = (f"QPushButton {{ background: transparent; color: {ACCENT};"
                   f" border: none; border-bottom: 2px solid {ACCENT};"
                   f" border-radius: 0; font-size: 12px; font-weight: bold; padding: 0 14px; }}")
        _idle   = (f"QPushButton {{ background: transparent; color: {TEXT_DIM};"
                   f" border: none; border-bottom: 2px solid transparent;"
                   f" border-radius: 0; font-size: 12px; padding: 0 14px; }}"
                   f"QPushButton:hover {{ color: {TEXT}; }}")
        self._btn_nav_stats.setStyleSheet(_active if idx == 0 else _idle)
        self._btn_nav_lic.setStyleSheet(_active if idx == 1 else _idle)
        self._btn_nav_fix.setStyleSheet(_active if idx == 2 else _idle)
        self._btn_nav_release.setStyleSheet(_active if idx == 3 else _idle)
        self._btn_nav_dl.setStyleSheet(_active if idx == 4 else _idle)
        self._btn_nav_analytics.setStyleSheet(_active if idx == 5 else _idle)
        self._btn_nav_mod.setStyleSheet(_active if idx == 6 else _idle)
        self._btn_nav_cmd.setStyleSheet(_active if idx == 7 else _idle)
        self._btn_nav_bx.setStyleSheet(_active if idx == 8 else _idle)
        self._btn_nav_asst.setStyleSheet(_active if idx == 9 else _idle)
        self._btn_nav_cm.setStyleSheet(_active if idx == 10 else _idle)
        self._btn_nav_up.setStyleSheet(_active if idx == 11 else _idle)
        self._content_stack.setCurrentIndex(idx)
        if idx == 2 and not self._fixtures_loaded:
            self._load_fixtures()
        if idx == 3 and hasattr(self, "_rel_quota_label"):
            self._update_esigner_quota()
            # Relu à chaque ouverture : une release faite dans cette session a
            # pu mettre Discord à jour - ou pas - depuis le dernier affichage.
            self._update_discord_state()
        if idx == 5 and not getattr(self, "_ga4_insights_loaded", False):
            self._ga4_insights_loaded = True
            self._load_ga4_insights()
        if idx == 6 and not getattr(self, "_submissions_loaded", False):
            self._load_submissions()
        if idx == 7:
            # Relu à chaque ouverture : Fanny peut avoir expédié entre-temps.
            self._load_commandes()
        if idx == 8:
            # Relu à chaque ouverture : un client a pu activer entre-temps.
            self._load_boitiers()
        if idx == 9 and not getattr(self, "_asst_loaded", False):
            self._load_assistant_reports()
        if idx == 10:
            self._cm_panel.on_show()
        if idx == 11:
            try:
                self._up_tok = self._token()   # GUI : jeton frais pour les noms des clients
            except Exception:
                pass
            self._up_panel.on_show()

    def _build_fixtures_panel(self):
        fix_page = QWidget()
        fix_lay = QVBoxLayout(fix_page)
        fix_lay.setContentsMargins(0, 0, 0, 0)
        fix_lay.setSpacing(0)

        # Barre outils fixtures
        fix_toolbar = QFrame()
        fix_toolbar.setFixedHeight(46)
        fix_toolbar.setStyleSheet(f"background: {BG_MAIN}; border-bottom: 1px solid #242424;")
        ft_lay = QHBoxLayout(fix_toolbar)
        ft_lay.setContentsMargins(16, 0, 16, 0)
        ft_lay.setSpacing(8)

        self._fix_search = QLineEdit()
        self._fix_search.setPlaceholderText("Rechercher par nom, fabricant, type…")
        self._fix_search.setClearButtonEnabled(True)
        self._fix_search.setFixedHeight(30)
        self._fix_search.setStyleSheet(f"""
            QLineEdit {{
                background: {BG_INPUT}; color: {TEXT};
                border: 1px solid #3a3a3a; border-radius: 5px;
                padding: 0 10px; font-size: 12px;
            }}
            QLineEdit:focus {{ border: 1px solid {ACCENT}; }}
        """)
        self._fix_search.textChanged.connect(self._on_fix_search)
        ft_lay.addWidget(self._fix_search)

        self._fix_count_lbl = QLabel("")
        self._fix_count_lbl.setStyleSheet(
            f"color: {TEXT_DIM}; font-size: 11px; background: transparent; min-width: 90px;"
        )
        self._fix_count_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        ft_lay.addWidget(self._fix_count_lbl)

        btn_add_fix = QPushButton("➕  Ajouter")
        btn_add_fix.setStyleSheet(_BTN_PRIMARY)
        btn_add_fix.setFixedHeight(30)
        btn_add_fix.clicked.connect(self._on_add_fixture)
        ft_lay.addWidget(btn_add_fix)

        btn_footprint = QPushButton("📋  Footprint IA")
        btn_footprint.setStyleSheet(_BTN_SECONDARY)
        btn_footprint.setFixedHeight(30)
        btn_footprint.setToolTip("Coller un footprint texte libre - l'IA détecte les canaux")
        btn_footprint.clicked.connect(self._on_import_footprint)
        ft_lay.addWidget(btn_footprint)

        btn_fix_import = QPushButton("📥  Importer…")
        btn_fix_import.setStyleSheet(_BTN_SECONDARY)
        btn_fix_import.setFixedHeight(30)
        btn_fix_import.setToolTip("Importer des fichiers .xml / .mystrow vers Firestore")
        btn_fix_import.clicked.connect(self._on_gdtf_upload)
        ft_lay.addWidget(btn_fix_import)

        btn_fix_refresh = QPushButton("↻  Actualiser")
        btn_fix_refresh.setStyleSheet(_BTN_SECONDARY)
        btn_fix_refresh.setFixedHeight(30)
        btn_fix_refresh.setToolTip("Recharger les fixtures depuis Firestore")
        btn_fix_refresh.clicked.connect(self._load_fixtures)
        ft_lay.addWidget(btn_fix_refresh)

        btn_publish_pack = QPushButton("📦  Publier…")
        btn_publish_pack.setStyleSheet(_BTN_PRIMARY)
        btn_publish_pack.setFixedHeight(30)
        btn_publish_pack.setToolTip("Publier toutes les fixtures comme pack téléchargeable par les utilisateurs")
        btn_publish_pack.clicked.connect(self._on_publish_as_pack)
        ft_lay.addWidget(btn_publish_pack)

        fix_lay.addWidget(fix_toolbar)

        # Indicateur de chargement fixtures
        self._fix_loading = QLabel("Chargement des fixtures…")
        self._fix_loading.setAlignment(Qt.AlignCenter)
        self._fix_loading.setStyleSheet(f"color: {TEXT_DIM}; font-size: 13px; padding: 20px;")
        self._fix_loading.hide()
        fix_lay.addWidget(self._fix_loading)

        # Tableau fixtures
        self._fix_table = QTableWidget()
        self._fix_table.setColumnCount(6)
        self._fix_table.setHorizontalHeaderLabels(
            ["Nom", "Fabricant", "Type", "Modes", "Source", "UUID"]
        )
        fhdr = self._fix_table.horizontalHeader()
        fhdr.setSectionResizeMode(0, QHeaderView.Stretch)
        fhdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        fhdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        fhdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        fhdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        fhdr.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        self._fix_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._fix_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._fix_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._fix_table.setAlternatingRowColors(True)
        self._fix_table.verticalHeader().setVisible(False)
        self._fix_table.setShowGrid(False)
        self._fix_table.selectionModel().selectionChanged.connect(self._on_fix_selection_changed)
        self._fix_table.cellDoubleClicked.connect(self._on_fixture_double_clicked)
        self._fix_table.horizontalHeader().sectionClicked.connect(self._on_sort_column)
        self._fix_table.horizontalHeader().setSectionsClickable(True)
        fix_lay.addWidget(self._fix_table)

        # Barre d'actions fixtures
        fix_action_bar = QFrame()
        fix_action_bar.setFixedHeight(48)
        fix_action_bar.setStyleSheet(f"background: {BG_PANEL}; border-top: 1px solid #2a2a2a;")
        fa_lay = QHBoxLayout(fix_action_bar)
        fa_lay.setContentsMargins(16, 0, 16, 0)
        fa_lay.setSpacing(8)

        fa_lay.addStretch()

        self._btn_edit_fix = QPushButton("✏️  Éditer")
        self._btn_edit_fix.setStyleSheet(_BTN_SECONDARY)
        self._btn_edit_fix.setFixedHeight(32)
        self._btn_edit_fix.setEnabled(False)
        self._btn_edit_fix.clicked.connect(self._on_edit_fixture)
        fa_lay.addWidget(self._btn_edit_fix)

        self._btn_del_fix = QPushButton("🗑  Supprimer")
        self._btn_del_fix.setStyleSheet(f"""
            QPushButton {{ background:transparent; color:{RED}; border:1px solid #6a2020;
                          border-radius:4px; font-size:11px; padding: 0 12px; }}
            QPushButton:hover {{ background:{RED}; color:white; }}
            QPushButton:disabled {{ color:#444; border-color:#333; }}
        """)
        self._btn_del_fix.setFixedHeight(32)
        self._btn_del_fix.setEnabled(False)
        self._btn_del_fix.clicked.connect(self._on_delete_fixture)
        fa_lay.addWidget(self._btn_del_fix)

        fix_lay.addWidget(fix_action_bar)
        self._content_stack.addWidget(fix_page)

        # State
        self._fixtures_loaded = False
        self._all_fixtures: list = []
        self._filtered_fixtures: list = []
        self._fix_sort_col = 0
        self._fix_sort_asc = True

    # ── Page Modération ───────────────────────────────────────────────────────

    def _build_moderation_panel(self):
        """
        File de modération des fixtures proposées par les utilisateurs.

        Le partage est déjà filtré côté client et côté Cloud Function (provenance
        redistribuable, attestation, quota). Cette page est le dernier maillon :
        rien n'atteint gdtf_fixtures sans qu'un humain ait cliqué « Approuver ».
        """
        mod_page = QWidget()
        mod_lay = QVBoxLayout(mod_page)
        mod_lay.setContentsMargins(0, 0, 0, 0)
        mod_lay.setSpacing(0)

        # Barre d'outils
        mod_toolbar = QFrame()
        mod_toolbar.setFixedHeight(46)
        mod_toolbar.setStyleSheet(f"background: {BG_MAIN}; border-bottom: 1px solid #242424;")
        mt_lay = QHBoxLayout(mod_toolbar)
        mt_lay.setContentsMargins(16, 0, 16, 0)
        mt_lay.setSpacing(8)

        # Deux files distinctes dans la même page : les fixtures et les profils
        # de contrôleurs MIDI. Colonnes, fiche et cible de publication changent,
        # le reste (filtre par statut, sélection, refus) est commun.
        self._mod_kind = QComboBox()
        self._mod_kind.addItem("Fixtures", "fixture")
        self._mod_kind.addItem("Contrôleurs MIDI", "controller")
        self._mod_kind.setFixedHeight(30)
        self._mod_kind.setStyleSheet(f"""
            QComboBox {{
                background: {BG_INPUT}; color: {ACCENT};
                border: 1px solid #3a3a3a; border-radius: 5px;
                padding: 0 10px; font-size: 12px; font-weight: bold;
            }}
            QComboBox QAbstractItemView {{
                background: {BG_INPUT}; color: {TEXT};
                selection-background-color: {ACCENT}; selection-color: #000;
            }}
        """)
        self._mod_kind.currentIndexChanged.connect(lambda *_: self._on_mod_kind_changed())
        mt_lay.addWidget(self._mod_kind)

        self._mod_filter = QComboBox()
        self._mod_filter.addItem("En attente", "pending")
        self._mod_filter.addItem("Approuvées", "approved")
        self._mod_filter.addItem("Refusées", "rejected")
        self._mod_filter.addItem("Toutes", "")
        self._mod_filter.setFixedHeight(30)
        self._mod_filter.setStyleSheet(f"""
            QComboBox {{
                background: {BG_INPUT}; color: {TEXT};
                border: 1px solid #3a3a3a; border-radius: 5px;
                padding: 0 10px; font-size: 12px;
            }}
            QComboBox QAbstractItemView {{
                background: {BG_INPUT}; color: {TEXT};
                selection-background-color: {ACCENT}; selection-color: #000;
            }}
        """)
        self._mod_filter.currentIndexChanged.connect(lambda *_: self._refresh_mod_table())
        mt_lay.addWidget(self._mod_filter)

        self._mod_count = QLabel("-")
        self._mod_count.setStyleSheet(f"color: {TEXT_DIM}; font-size: 12px;")
        mt_lay.addWidget(self._mod_count)

        mt_lay.addStretch()

        # Nettoyage en un clic des profils impossibles à identifier
        # (« lyre (amazon) », « colonne 2 », « Wash ») - fixtures seulement.
        self._btn_mod_generic = QPushButton("🧹  Profils trop génériques…")
        self._btn_mod_generic.setStyleSheet(_BTN_SECONDARY)
        self._btn_mod_generic.setFixedHeight(30)
        self._btn_mod_generic.setToolTip(
            "Repère les contributions en attente dont le nom ou le fabricant ne\n"
            "permet pas d'identifier l'appareil, et les refuse en lot après\n"
            "confirmation (la liste est cochable).")
        self._btn_mod_generic.clicked.connect(self._on_mod_reject_generic)
        mt_lay.addWidget(self._btn_mod_generic)

        btn_mod_refresh = QPushButton("↻  Actualiser")
        btn_mod_refresh.setStyleSheet(_BTN_SECONDARY)
        btn_mod_refresh.setFixedHeight(30)
        btn_mod_refresh.clicked.connect(self._load_submissions)
        mt_lay.addWidget(btn_mod_refresh)

        mod_lay.addWidget(mod_toolbar)

        self._mod_loading = QLabel("Chargement des contributions…")
        self._mod_loading.setAlignment(Qt.AlignCenter)
        self._mod_loading.setStyleSheet(f"color: {TEXT_DIM}; font-size: 13px; padding: 20px;")
        self._mod_loading.hide()
        mod_lay.addWidget(self._mod_loading)

        self._mod_table = QTableWidget()
        self._mod_table.setColumnCount(8)
        self._mod_table.setHorizontalHeaderLabels(
            ["Nom", "Fabricant", "Type", "Canaux", "Provenance", "Licence",
             "Contributeur", "Reçue le"]
        )
        mhdr = self._mod_table.horizontalHeader()
        mhdr.setSectionResizeMode(0, QHeaderView.Stretch)
        for _c in range(1, 8):
            mhdr.setSectionResizeMode(_c, QHeaderView.ResizeToContents)
        self._mod_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        # Multi-sélection : Maj/Ctrl+clic pour approuver ou refuser un lot
        # d'un coup (une confirmation, un motif, pour tout le lot).
        self._mod_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self._mod_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._mod_table.setAlternatingRowColors(True)
        self._mod_table.verticalHeader().setVisible(False)
        self._mod_table.setShowGrid(False)
        self._mod_table.selectionModel().selectionChanged.connect(
            self._on_mod_selection_changed)
        self._mod_table.cellDoubleClicked.connect(lambda *_: self._on_mod_inspect())

        # Fiche de la ligne sélectionnée, toujours visible : plus besoin
        # d'ouvrir « Détail » pour chaque contribution.
        self._mod_detail = QTextEdit()
        self._mod_detail.setReadOnly(True)
        self._mod_detail.setStyleSheet(
            f"background:{BG_INPUT}; color:{TEXT}; border:none; border-left:1px solid #2a2a2a;"
            " font-family: Consolas, monospace; font-size: 12px;")
        self._mod_split = QSplitter(Qt.Horizontal)
        self._mod_split.addWidget(self._mod_table)
        self._mod_split.addWidget(self._mod_detail)
        self._mod_split.setStretchFactor(0, 3)
        self._mod_split.setStretchFactor(1, 2)
        mod_lay.addWidget(self._mod_split)

        # Raccourcis, actifs quand le tableau a le focus : ↑/↓ pour parcourir,
        # A pour approuver, R pour refuser.
        for key, slot in (("A", lambda: self._on_mod_approve()),
                          ("R", lambda: self._on_mod_reject())):
            sc = QShortcut(QKeySequence(key), self._mod_table)
            sc.setContext(Qt.WidgetShortcut)
            sc.activated.connect(slot)

        # Barre d'actions
        mod_action_bar = QFrame()
        mod_action_bar.setFixedHeight(48)
        mod_action_bar.setStyleSheet(f"background: {BG_PANEL}; border-top: 1px solid #2a2a2a;")
        ma_lay = QHBoxLayout(mod_action_bar)
        ma_lay.setContentsMargins(16, 0, 16, 0)
        ma_lay.setSpacing(8)

        hint = QLabel("↑/↓ parcourir · A approuver · R refuser · Maj/Ctrl+clic pour un lot - "
                      "l'approbation publie pour tous les utilisateurs.")
        hint.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        ma_lay.addWidget(hint)
        ma_lay.addStretch()

        self._btn_mod_inspect = QPushButton("🔍  Détail")
        self._btn_mod_inspect.setStyleSheet(_BTN_SECONDARY)
        self._btn_mod_inspect.setFixedHeight(32)
        self._btn_mod_inspect.setEnabled(False)
        self._btn_mod_inspect.clicked.connect(self._on_mod_inspect)
        ma_lay.addWidget(self._btn_mod_inspect)

        self._btn_mod_reject = QPushButton("✗  Refuser  (R)")
        self._btn_mod_reject.setStyleSheet(f"""
            QPushButton {{ background:transparent; color:{RED}; border:1px solid #6a2020;
                          border-radius:4px; font-size:11px; padding: 0 12px; }}
            QPushButton:hover {{ background:{RED}; color:white; }}
            QPushButton:disabled {{ color:#444; border-color:#333; }}
        """)
        self._btn_mod_reject.setFixedHeight(32)
        self._btn_mod_reject.setEnabled(False)
        self._btn_mod_reject.clicked.connect(self._on_mod_reject)
        ma_lay.addWidget(self._btn_mod_reject)

        self._btn_mod_approve = QPushButton("✓  Approuver et publier  (A)")
        self._btn_mod_approve.setStyleSheet(_BTN_PRIMARY)
        self._btn_mod_approve.setFixedHeight(32)
        self._btn_mod_approve.setEnabled(False)
        self._btn_mod_approve.clicked.connect(self._on_mod_approve)
        ma_lay.addWidget(self._btn_mod_approve)

        mod_lay.addWidget(mod_action_bar)
        self._content_stack.addWidget(mod_page)

        # State
        self._submissions_loaded = False
        self._all_submissions: list = []
        self._filtered_submissions: list = []
        # Les deux files sont gardées côte à côte : basculer d'un type à
        # l'autre ne doit pas relancer une requête ni perdre le décompte de
        # l'autre badge.
        self._submissions_by_kind: dict = {}

    def _mod_kind_now(self) -> str:
        return self._mod_kind.currentData() or "fixture"

    def _on_mod_kind_changed(self):
        kind = self._mod_kind_now()
        self._btn_mod_generic.setVisible(kind == "fixture")
        cached = self._submissions_by_kind.get(kind)
        if cached is None:
            self._load_submissions()
            return
        self._all_submissions = cached
        self._refresh_mod_table()

    def _load_submissions(self):
        kind = self._mod_kind_now()
        self._mod_loading.show()
        self._mod_split.hide()
        query = (_query_controller_submissions if kind == "controller"
                 else _query_fixture_submissions)
        _run_async(
            self, query, self._token(),
            on_success=lambda rows, k=kind: self._on_submissions_loaded(rows, k),
            on_error=self._on_submissions_error,
        )

    def _on_submissions_loaded(self, submissions: list, kind: str = ""):
        self._submissions_loaded = True
        kind = kind or self._mod_kind_now()
        self._submissions_by_kind[kind] = submissions or []
        self._mod_loading.hide()
        self._mod_split.show()
        # Une réponse qui arrive après que l'utilisateur a changé de file ne
        # doit pas écraser le tableau affiché.
        if kind == self._mod_kind_now():
            self._all_submissions = submissions or []
            self._refresh_mod_table()
        self._update_mod_badge()
        self._prefetch_other_queue(kind)

    def _prefetch_other_queue(self, loaded_kind: str):
        """Charge l'autre file en tâche de fond, juste pour le badge.

        Sans ça, un profil de contrôleur en attente resterait invisible tant que
        l'admin n'aurait pas pensé à basculer le sélecteur - c'est-à-dire jamais,
        puisque rien ne lui signalerait qu'il y a quelque chose à voir.
        """
        other = "controller" if loaded_kind == "fixture" else "fixture"
        if other in self._submissions_by_kind:
            return
        query = (_query_controller_submissions if other == "controller"
                 else _query_fixture_submissions)
        _run_async(
            self, query, self._token(),
            on_success=lambda rows, k=other: self._on_other_queue_loaded(rows, k),
            # Silencieux : un échec ici ne doit pas ouvrir une modale par-dessus
            # la file que l'admin est en train de lire.
            on_error=lambda msg: print(f"[modération] file « {other} » illisible : {msg}"),
        )

    def _on_other_queue_loaded(self, rows: list, kind: str):
        self._submissions_by_kind[kind] = rows or []
        self._update_mod_badge()

    def _on_submissions_error(self, msg: str):
        self._mod_loading.hide()
        self._mod_split.show()
        if "401" in msg:
            # Ne peut plus arriver que si le refresh token lui-même est mort
            # (mot de passe changé, session révoquée) : le jeton d'accès, lui,
            # est renouvelé à la volée par _token().
            msg += ("\n\nSession expirée et non renouvelable : fermez puis "
                    "rouvrez l'admin panel pour vous reconnecter.")
        QMessageBox.warning(self, "Modération",
                            f"Impossible de charger la file de modération :\n{msg}")

    def _update_mod_badge(self):
        # Compte les deux files : un profil de contrôleur en attente doit se
        # voir même quand l'admin regarde les fixtures.
        n = sum(
            1
            for rows in self._submissions_by_kind.values()
            for s in rows
            if s.get("status") == "pending"
        )
        self._btn_nav_mod.setText(f"Modération ({n})" if n else "Modération")

    def _refresh_mod_table(self):
        if self._mod_kind_now() == "controller":
            self._refresh_mod_table_controllers()
            return
        wanted = self._mod_filter.currentData()
        rows = [s for s in self._all_submissions
                if not wanted or s.get("status") == wanted]
        self._filtered_submissions = rows

        self._mod_table.setColumnCount(8)
        self._mod_table.setHorizontalHeaderLabels(
            ["Nom", "Fabricant", "Type", "Canaux", "Provenance", "Licence",
             "Contributeur", "Reçue le"])
        self._mod_table.setRowCount(len(rows))
        for r, sub in enumerate(rows):
            modes = sub.get("modes") or []
            first = modes[0] if modes and isinstance(modes[0], dict) else {}
            n_ch  = first.get("channelCount") or len(first.get("profile") or [])
            ts    = sub.get("created_at") or 0
            try:
                when = datetime.fromtimestamp(float(ts), timezone.utc).strftime("%d/%m/%Y")
            except Exception:
                when = "-"
            values = [
                sub.get("name", ""),
                sub.get("manufacturer", ""),
                sub.get("fixture_type", ""),
                f"{n_ch}" + (f"  ({len(modes)} modes)" if len(modes) > 1 else ""),
                sub.get("declared_source", ""),
                sub.get("license", ""),
                sub.get("contributed_by", ""),
                when,
            ]
            for c, val in enumerate(values):
                item = QTableWidgetItem(str(val))
                status = sub.get("status")
                if status == "rejected":
                    item.setForeground(QColor("#8a5a5a"))
                elif status == "approved":
                    item.setForeground(QColor("#5aa86f"))
                self._mod_table.setItem(r, c, item)

        self._mod_count.setText(f"{len(rows)} contribution(s)")
        self._on_mod_selection_changed()

    def _refresh_mod_table_controllers(self):
        wanted = self._mod_filter.currentData()
        rows = [s for s in self._all_submissions
                if not wanted or s.get("status") == wanted]
        self._filtered_submissions = rows

        self._mod_table.setColumnCount(7)
        self._mod_table.setHorizontalHeaderLabels(
            ["Contrôleur", "Détection", "Grille", "Faders", "Pads mappés",
             "Contributeur", "Reçu le"])
        mhdr = self._mod_table.horizontalHeader()
        mhdr.setSectionResizeMode(0, QHeaderView.Stretch)
        for _c in range(1, 7):
            mhdr.setSectionResizeMode(_c, QHeaderView.ResizeToContents)

        self._mod_table.setRowCount(len(rows))
        for r, sub in enumerate(rows):
            ts = sub.get("created_at") or 0
            try:
                when = datetime.fromtimestamp(float(ts), timezone.utc).strftime("%d/%m/%Y")
            except Exception:
                when = "-"
            values = [
                sub.get("name", ""),
                ", ".join(sub.get("keywords") or []) or "-",
                f"{sub.get('grid_rows', 0)} × {sub.get('grid_cols', 0)}",
                str(sub.get("fader_count", 0)),
                str(sub.get("pad_count", 0)),
                sub.get("contributed_by", ""),
                when,
            ]
            for c, val in enumerate(values):
                item = QTableWidgetItem(str(val))
                status = sub.get("status")
                if status == "rejected":
                    item.setForeground(QColor("#8a5a5a"))
                elif status == "approved":
                    item.setForeground(QColor("#5aa86f"))
                self._mod_table.setItem(r, c, item)

        self._mod_count.setText(f"{len(rows)} profil(s)")
        self._on_mod_selection_changed()

    def _selected_submissions(self) -> list:
        idxs = sorted(r.row() for r in self._mod_table.selectionModel().selectedRows())
        return [self._filtered_submissions[i] for i in idxs
                if 0 <= i < len(self._filtered_submissions)]

    def _selected_submission(self) -> dict | None:
        subs = self._selected_submissions()
        return subs[0] if subs else None

    def _selected_pending(self) -> list:
        return [s for s in self._selected_submissions() if s.get("status") == "pending"]

    def _on_mod_selection_changed(self, *_):
        subs = self._selected_submissions()
        n_pending = len(self._selected_pending())
        self._btn_mod_inspect.setEnabled(len(subs) == 1)
        self._btn_mod_approve.setEnabled(n_pending > 0)
        self._btn_mod_reject.setEnabled(n_pending > 0)
        suffix = f" ({n_pending})" if n_pending > 1 else ""
        self._btn_mod_approve.setText(f"✓  Approuver et publier{suffix}  (A)")
        self._btn_mod_reject.setText(f"✗  Refuser{suffix}  (R)")

        if len(subs) == 1:
            lines = (self._controller_report(subs[0])
                     if self._mod_kind_now() == "controller"
                     else self._fixture_report(subs[0]))
            self._mod_detail.setPlainText("\n".join(lines))
        elif subs:
            self._mod_detail.setPlainText(
                f"{len(subs)} contributions sélectionnées, dont {n_pending} en attente :\n\n"
                + "\n".join(f"  · {s.get('name', '')}  -  {s.get('manufacturer', '')}"
                            f"  [{s.get('status', '')}]" for s in subs))
        else:
            self._mod_detail.clear()

    def _mod_after_action(self, doc_ids: list, status: str, failed: list):
        """Applique la décision localement, sans recharger toute la file.

        Le rechargement complet (écran « Chargement… », sélection perdue) était
        ce qui rendait la modération lente : on marque les lignes traitées, on
        garde la position et on passe directement à la suivante en attente.
        """
        done = set(doc_ids)
        first_row = min((r.row() for r in self._mod_table.selectionModel().selectedRows()),
                        default=0)
        for sub in self._all_submissions:
            if sub.get("_doc_id") in done:
                sub["status"] = status
        self._refresh_mod_table()
        self._update_mod_badge()

        rows = self._filtered_submissions
        order = list(range(first_row, len(rows))) + list(range(0, min(first_row, len(rows))))
        nxt = next((i for i in order if rows[i].get("status") == "pending"), None)
        self._mod_table.clearSelection()
        if nxt is not None:
            self._mod_table.selectRow(nxt)
        self._mod_table.setFocus()

        verb = "publiée(s)" if status == "approved" else "refusée(s)"
        self._mod_count.setText(f"{len(rows)} contribution(s)  ·  ✓ {len(done)} {verb}")
        if failed:
            QMessageBox.warning(
                self, "Modération",
                f"{len(failed)} contribution(s) non traitée(s) :\n\n"
                + "\n".join(f"· {name} : {err}" for name, err in failed))

    def _controller_report(self, sub: dict) -> list:
        """Fiche d'un profil de contrôleur : le mapping, lisiblement.

        Un admin ne peut PAS juger un mapping sans posséder l'appareil - c'est
        la différence de fond avec une fixture, dont on relit le patch DMX. Ce
        rapport sert donc à repérer ce qui se voit sans matériel : un profil
        vide, une géométrie incohérente, des notes toutes identiques, un nom
        qui contient des données personnelles.
        """
        import json as _json
        try:
            prof = _json.loads(sub.get("profile_json") or "{}")
        except (ValueError, TypeError):
            prof = {}

        pads   = prof.get("pad_map") or {}
        faders = prof.get("fader_map") or {}
        mutes  = prof.get("mute_map") or {}
        effets = prof.get("effect_map") or {}
        rows   = int(sub.get("grid_rows") or 0)
        cols   = int(sub.get("grid_cols") or 0)
        attendus = rows * cols

        lines = [
            f"Contrôleur     : {sub.get('name', '')}",
            f"Mots-clés      : {', '.join(sub.get('keywords') or []) or '-'}",
            f"Géométrie      : {rows} × {cols} pads, "
            f"{sub.get('fader_count', 0)} faders, {sub.get('effect_count', 0)} effets",
            f"Contributeur   : {sub.get('contributed_by', '')}",
            f"Statut         : {sub.get('status', '')}",
            f"Empreinte      : {sub.get('fingerprint', '')}",
            "",
            "── Contrôles automatiques ─────────────────────────────",
            f"  pads mappés     : {len(pads)} / {attendus}"
            + ("  ⚠ grille incomplète" if attendus and len(pads) < attendus else ""),
            f"  faders mappés   : {len(faders)} / {sub.get('fader_count', 0)}",
            f"  mutes mappés    : {len(mutes)}",
            f"  effets mappés   : {len(effets)}",
        ]

        notes = [e.get("note") for e in pads.values() if isinstance(e, dict)]
        if notes and len(set(notes)) < len(notes):
            lines.append(f"  ⚠ {len(notes) - len(set(notes))} note(s) de pad en double "
                         f"- deux pads déclencheraient la même cellule")
        if notes and len(set(notes)) == 1:
            lines.append("  ⚠ tous les pads sur la MÊME note - mapping inutilisable")
        ccs = [e.get("cc") for e in faders.values() if isinstance(e, dict)]
        if ccs and len(set(ccs)) < len(ccs):
            lines.append(f"  ⚠ {len(ccs) - len(set(ccs))} CC de fader en double")
        if not prof.get("led_colors"):
            lines.append("  · aucune couleur de LED testée (le contrôleur n'en a "
                         "peut-être pas)")

        # Contrôleur déjà géré nativement : le profil ne doit PAS être publié.
        # En Auto, MIDIHandler consulte les profils AVANT SUPPORTED_CONTROLLERS
        # (midi_handler.connect_controller) - approuver remplacerait la gestion
        # native, LED et particularités comprises, chez tous les utilisateurs.
        # Même contrôle que generate_controllers_bundle._collides_with_native,
        # qui écarte le profil du catalogue embarqué en dernier recours.
        try:
            from generate_controllers_bundle import (_native_keywords,
                                                     _collides_with_native)
            clash = _collides_with_native(sub.get("keywords"), _native_keywords())
            if clash:
                lines.append(f"  ⚠ modèle DÉJÀ SUPPORTÉ NATIVEMENT (mot-clé « {clash} ») "
                             f"- à rejeter : un profil publié passerait devant")
        except Exception as e:
            lines.append(f"  · contrôle « déjà natif » indisponible ({e})")

        lines += ["", "── Mapping ────────────────────────────────────────────", "", "Pads :"]
        for key in sorted(pads, key=lambda k: [int(x) for x in k.split(",")]
                          if k.replace(",", "").isdigit() else [0, 0]):
            e = pads[key] or {}
            lines.append(f"    [{key:>5}]  note {e.get('note')}  canal {e.get('channel', 0)}")
        for label, section, field in (("Faders", faders, "cc"),
                                      ("Mutes", mutes, "note"),
                                      ("Effets", effets, "note")):
            if not section:
                continue
            lines += ["", f"{label} :"]
            for key in sorted(section, key=lambda k: int(k) if str(k).isdigit() else 0):
                e = section[key] or {}
                lines.append(f"    [{key:>5}]  {field} {e.get(field)}  "
                             f"canal {e.get('channel', 0)}")
        if prof.get("led_colors"):
            lines += ["", "Couleurs de LED (couleur → vélocité) :"]
            for colour, vel in (prof.get("led_colors") or {}).items():
                lines.append(f"    {colour:<12} {vel}")
        return lines

    def _on_mod_inspect(self):
        """Affiche la fiche complète : provenance déclarée + patch DMX proposé."""
        sub = self._selected_submission()
        if not sub:
            return
        if self._mod_kind_now() == "controller":
            lines = self._controller_report(sub)
        else:
            lines = self._fixture_report(sub)

        dlg = QDialog(self)
        dlg.setWindowTitle(f"Contribution - {sub.get('name', '')}")
        dlg.resize(560, 660)
        dlg.setStyleSheet(f"QDialog {{ background: {BG_MAIN}; }}")
        lay = QVBoxLayout(dlg)
        txt = QTextEdit()
        txt.setReadOnly(True)
        txt.setPlainText("\n".join(lines))
        txt.setStyleSheet(f"background:{BG_INPUT}; color:{TEXT}; border:1px solid #3a3a3a;"
                          " font-family: Consolas, monospace; font-size: 12px;")
        lay.addWidget(txt)
        btn = QPushButton("Fermer")
        btn.setStyleSheet(_BTN_SECONDARY)
        btn.clicked.connect(dlg.accept)
        lay.addWidget(btn)
        dlg.exec()

    def _fixture_report(self, sub: dict) -> list:
        lines = [
            f"Nom            : {sub.get('name', '')}",
            f"Fabricant      : {sub.get('manufacturer', '')}",
            f"Type           : {sub.get('fixture_type', '')}",
            "",
            f"Provenance     : {sub.get('declared_source', '')}",
            f"Licence        : {sub.get('license', '')}",
            f"Attribution    : {sub.get('attribution', '') or '-'}",
            f"Attestation    : {'oui' if sub.get('attestation') else 'NON'}",
            f"Contributeur   : {sub.get('contributed_by', '')}",
            f"Statut         : {sub.get('status', '')}",
            "",
            "Canaux DMX :",
        ]
        for m in (sub.get("modes") or []):
            if not isinstance(m, dict):
                continue
            profile = m.get("profile") or []
            lines.append(f"\n  ▸ {m.get('name', 'Mode')} - {len(profile)} canaux")
            for i, ch in enumerate(profile, 1):
                lines.append(f"      {i:>3}. {ch}")
        return lines

    def _on_mod_approve(self):
        """Publie la ou les contributions sélectionnées (une confirmation par lot)."""
        subs = self._selected_pending()
        if not subs:
            return
        is_ctrl = self._mod_kind_now() == "controller"
        if len(subs) == 1:
            sub = subs[0]
            if is_ctrl:
                detail = (f"Détection : {', '.join(sub.get('keywords') or []) or '-'}\n"
                          f"Grille : {sub.get('grid_rows', 0)} × {sub.get('grid_cols', 0)}, "
                          f"{sub.get('fader_count', 0)} faders\n"
                          f"Contributeur : {sub.get('contributed_by', '')}\n\n"
                          "Rappel : un mapping ne se vérifie pas sans l'appareil.")
            else:
                detail = (f"Provenance déclarée : {sub.get('declared_source', '')}\n"
                          f"Licence : {sub.get('license', '')}\n"
                          f"Contributeur : {sub.get('contributed_by', '')}")
            question = f"Publier « {sub.get('name', '')} » ?\n\n{detail}"
        else:
            listing = "\n".join(f"  · {s.get('name', '')}" for s in subs[:15])
            if len(subs) > 15:
                listing += f"\n  … et {len(subs) - 15} autre(s)"
            question = f"Publier ces {len(subs)} contributions ?\n\n{listing}"
        question += "\n\nVisible par tous les utilisateurs."
        # Entrée = Oui : « A » puis « Entrée » suffit à publier.
        if QMessageBox.question(self, "Publier", question,
                                QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.Yes) != QMessageBox.Yes:
            return

        reviewer = self._admin_email
        if is_ctrl:
            items = [dict(s) for s in subs]

            def _publish_all(items, token):
                done, failed = [], []
                for s in items:
                    try:
                        _publish_controller_profile(s, token, reviewer)
                        done.append(s.get("_doc_id", ""))
                    except Exception as e:
                        failed.append((s.get("name", ""), str(e)))
                return "", done, failed

            args = (items, self._token())
        else:
            items = [(self._fixture_payload(s), s.get("_doc_id", "")) for s in subs]

            def _publish_all(items, token, refresh):
                done, failed = [], []
                for fx, doc in items:
                    try:
                        token = _do_upload_fixture_async(fx, token, refresh)
                        _set_submission_status(doc, "approved", token, reviewer=reviewer)
                        done.append(doc)
                    except Exception as e:
                        failed.append((fx.get("name", ""), str(e)))
                return token, done, failed

            args = (items, self._token(), self._refresh_token)

        self._mod_set_busy(f"Publication de {len(subs)} contribution(s)…")
        _run_async(
            self, _publish_all, *args,
            on_success=lambda res: self._on_mod_batch_done(res, "approved"),
            on_error=self._on_mod_action_error,
        )

    @staticmethod
    def _fixture_payload(sub: dict) -> dict:
        return {
            "name":            sub.get("name", ""),
            "manufacturer":    sub.get("manufacturer", ""),
            "fixture_type":    sub.get("fixture_type", "PAR LED"),
            "source":          "community",
            "uuid":            sub.get("fingerprint", ""),
            "modes":           sub.get("modes", []),
            # Traçabilité juridique conservée sur la fixture publiée
            "license":         sub.get("license", ""),
            "attribution":     sub.get("attribution", ""),
            "declared_source": sub.get("declared_source", ""),
            "contributor_uid": sub.get("contributor_uid", ""),
            "contributed_by":  sub.get("contributed_by", ""),
        }

    # Motifs proposés d'office : le refus le plus courant se fait en deux
    # touches (R, Entrée) au lieu de retaper la même phrase à chaque fois.
    _REJECT_REASONS = {
        "fixture": ["Doublon d'une fixture existante", "Profil incomplet",
                    "Licence / provenance douteuse", "Nom ou fabricant incorrect"],
        "controller": ["Profil incomplet", "Mots-clés trop larges",
                       "Déjà supporté nativement", "Nom inapproprié"],
    }

    def _on_mod_reject(self):
        subs = self._selected_pending()
        if not subs:
            return
        from PySide6.QtWidgets import QInputDialog
        kind = self._mod_kind_now()
        what = (f"« {subs[0].get('name', '')} »" if len(subs) == 1
                else f"ces {len(subs)} contributions")
        reason, ok = QInputDialog.getItem(
            self, "Refuser", f"Motif du refus pour {what} :\n(choisissez ou tapez le vôtre)",
            self._REJECT_REASONS.get(kind, []), 0, True)
        if not ok:
            return
        self._mod_reject_docs(subs, reason.strip(), kind)

    def _mod_reject_docs(self, subs: list, reason: str, kind: str):
        """Refuse un lot de contributions (statut « rejected » + motif)."""
        setter = (_set_controller_submission_status if kind == "controller"
                  else _set_submission_status)
        docs = [(s.get("_doc_id", ""), s.get("name", "")) for s in subs]
        reviewer = self._admin_email

        def _reject_all(docs, token, reason):
            done, failed = [], []
            for doc, name in docs:
                try:
                    setter(doc, "rejected", token, reviewer, reason)
                    done.append(doc)
                except Exception as e:
                    failed.append((name, str(e)))
            return "", done, failed

        self._mod_set_busy(f"Refus de {len(subs)} contribution(s)…")
        _run_async(
            self, _reject_all, docs, self._token(), reason,
            on_success=lambda res: self._on_mod_batch_done(res, "rejected"),
            on_error=self._on_mod_action_error,
        )

    def _on_mod_reject_generic(self):
        """
        Liste les contributions en attente trop génériques pour être
        identifiées, toutes cochées, et les refuse en un clic. Rien ne part
        sans cette confirmation : la règle se trompe parfois (une vraie marque
        avec un nom vague), d'où la liste à décocher.
        """
        from PySide6.QtWidgets import QListWidget, QListWidgetItem
        if "fixture" not in self._submissions_by_kind:
            QMessageBox.information(self, "Profils trop génériques",
                                    "La file n'est pas encore chargée : réessayez "
                                    "dans un instant.")
            return
        cands = []
        for s in (self._submissions_by_kind.get("fixture") or []):
            if s.get("status") != "pending":
                continue
            why = _generic_fixture_reason(s.get("name", ""), s.get("manufacturer", ""))
            if why:
                cands.append((s, why))
        if not cands:
            QMessageBox.information(self, "Profils trop génériques",
                                    "Aucune contribution en attente n'est trop générique.")
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("Profils trop génériques")
        dlg.resize(640, 560)
        dlg.setStyleSheet(f"QDialog {{ background:{BG_MAIN}; }}"
                          f" QLabel {{ color:{TEXT}; }}")
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(18, 16, 18, 14)
        lay.setSpacing(10)
        intro = QLabel(
            f"<b>{len(cands)} contribution(s)</b> en attente ne permettent pas "
            "d'identifier l'appareil. Décochez celles à garder, puis refusez les "
            "autres en une fois.")
        intro.setWordWrap(True)
        lay.addWidget(intro)

        lst = QListWidget()
        lst.setStyleSheet(
            f"QListWidget {{ background:{BG_INPUT}; color:{TEXT}; border:1px solid #2a2a2a;"
            " border-radius:6px; font-size:12px; }"
            " QListWidget::item { padding:5px 6px; border-bottom:1px solid #1e1e1e; }")
        for s, why in cands:
            mfr = s.get("manufacturer") or "-"
            it = QListWidgetItem(f"{s.get('name', '')}   ·   {mfr}      ({why})")
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked)
            it.setData(Qt.UserRole, s)
            lst.addItem(it)
        lay.addWidget(lst, 1)

        row = QHBoxLayout()
        btn_all = QPushButton("Tout cocher")
        btn_none = QPushButton("Tout décocher")
        for b, state in ((btn_all, Qt.Checked), (btn_none, Qt.Unchecked)):
            b.setStyleSheet(_BTN_SECONDARY)
            b.setFixedHeight(30)
            b.clicked.connect(lambda _=False, st=state: [
                lst.item(i).setCheckState(st) for i in range(lst.count())])
            row.addWidget(b)
        row.addStretch()
        btn_cancel = QPushButton("Annuler")
        btn_cancel.setStyleSheet(_BTN_SECONDARY)
        btn_cancel.setFixedHeight(32)
        btn_cancel.clicked.connect(dlg.reject)
        row.addWidget(btn_cancel)
        btn_go = QPushButton()
        btn_go.setFixedHeight(32)
        btn_go.setStyleSheet(f"""
            QPushButton {{ background:{RED}; color:white; border:none; border-radius:4px;
                          font-size:12px; font-weight:bold; padding:0 16px; }}
            QPushButton:disabled {{ background:#3a2020; color:#777; }}
        """)
        btn_go.clicked.connect(dlg.accept)
        row.addWidget(btn_go)
        lay.addLayout(row)

        def _checked():
            return [lst.item(i).data(Qt.UserRole) for i in range(lst.count())
                    if lst.item(i).checkState() == Qt.Checked]

        def _update_go(*_):
            n = len(_checked())
            btn_go.setText(f"✗  Refuser {n} profil(s)")
            btn_go.setEnabled(n > 0)
        lst.itemChanged.connect(_update_go)
        _update_go()

        if dlg.exec() != QDialog.Accepted:
            return
        subs = _checked()
        if subs:
            self._mod_reject_docs(
                subs, "Trop générique : nom ou fabricant ne permettant pas "
                      "d'identifier l'appareil", "fixture")

    def _mod_set_busy(self, text: str):
        self._btn_mod_approve.setEnabled(False)
        self._btn_mod_reject.setEnabled(False)
        self._mod_count.setText(text)

    def _on_mod_batch_done(self, res, status: str):
        token, done, failed = res
        if token:
            self._id_token = token
        self._mod_after_action(done, status, failed)

    def _on_mod_action_error(self, msg: str):
        self._on_mod_selection_changed()
        QMessageBox.warning(self, "Modération", f"Action impossible :\n{msg}")

    def _open_fixture_editor(self):
        """Ouvre l'éditeur de fixtures MyStrow en fenêtre autonome."""
        from fixture_editor import FixtureEditorDialog
        dlg = FixtureEditorDialog(self)
        dlg.show()

    def _build_site_panel(self):
        """Page 5 : Push du site web MyStrow_Site vers GitHub."""
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(32, 28, 32, 24)
        lay.setSpacing(14)

        title = QLabel("Site Web - MyStrow_Site")
        title.setFont(QFont("Segoe UI", 15, QFont.Bold))
        title.setStyleSheet(f"color: {ACCENT};")
        lay.addWidget(title)

        path_lbl = QLabel(f"📁  {SITE_DIR}")
        path_lbl.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        lay.addWidget(path_lbl)

        repo_lbl = QLabel(f"🔗  {SITE_REMOTE}")
        repo_lbl.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        lay.addWidget(repo_lbl)

        # ── Ligne commit ──────────────────────────────────────────────────────
        msg_row = QHBoxLayout()
        msg_row.setSpacing(8)
        msg_lbl = QLabel("Message :")
        msg_lbl.setFixedWidth(72)
        msg_row.addWidget(msg_lbl)

        self._site_msg_edit = QLineEdit("Update site")
        self._site_msg_edit.setFixedHeight(34)
        self._site_msg_edit.setStyleSheet(
            f"QLineEdit {{ background:#1e1e1e; color:#ccc; border:1px solid #333;"
            f" border-radius:4px; padding:0 10px; font-size:12px; }}"
            f"QLineEdit:focus {{ border-color:{ACCENT}; }}"
        )
        msg_row.addWidget(self._site_msg_edit, 1)
        lay.addLayout(msg_row)

        # ── Boutons ───────────────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self._btn_site_status = QPushButton("📋  git status")
        self._btn_site_status.setFixedHeight(34)
        self._btn_site_status.setStyleSheet(_BTN_SECONDARY)
        self._btn_site_status.clicked.connect(self._on_site_status)
        btn_row.addWidget(self._btn_site_status)

        self._btn_site_push = QPushButton("🚀  Commit & Push")
        self._btn_site_push.setFixedHeight(34)
        self._btn_site_push.setStyleSheet(_BTN_PRIMARY)
        self._btn_site_push.clicked.connect(self._on_site_push)
        btn_row.addWidget(self._btn_site_push)

        btn_gh = QPushButton("GitHub →")
        btn_gh.setFixedHeight(34)
        btn_gh.setStyleSheet(_BTN_SECONDARY)
        btn_gh.clicked.connect(lambda: webbrowser.open("https://github.com/nprieto-ext/MyStrow_Site"))
        btn_row.addWidget(btn_gh)

        btn_row.addStretch()
        lay.addLayout(btn_row)

        # ── Console log ───────────────────────────────────────────────────────
        self._site_log = QTextEdit()
        self._site_log.setReadOnly(True)
        self._site_log.setFont(QFont("Consolas", 9))
        self._site_log.setStyleSheet(
            f"QTextEdit {{ background:#0d0d0d; color:#cccccc;"
            f" border:1px solid #2a2a2a; border-radius:5px; }}"
        )
        lay.addWidget(self._site_log, 1)

        self._content_stack.addWidget(page)
        self._site_thread = None
        self._site_worker = None

    def _site_run(self, action: str):
        msg = self._site_msg_edit.text().strip() or "Update site"
        self._site_log.clear()
        self._btn_site_status.setEnabled(False)
        self._btn_site_push.setEnabled(False)

        self._site_thread = QThread()
        self._site_worker = SiteWorker(SITE_DIR, msg, action)
        self._site_worker.moveToThread(self._site_thread)
        self._site_thread.started.connect(self._site_worker.run)
        self._site_worker.log.connect(lambda t: self._site_log.append(t))
        self._site_worker.finished.connect(self._on_site_done)
        self._site_worker.finished.connect(self._site_thread.quit)
        self._site_thread.finished.connect(self._site_thread.deleteLater)
        self._site_thread.start()

    def _on_site_status(self):
        self._site_run("status")

    def _on_site_push(self):
        self._site_run("push")

    def _on_site_done(self, success: bool, msg: str):
        self._btn_site_status.setEnabled(True)
        self._btn_site_push.setEnabled(True)
        if msg:
            if success:
                self._site_log.append(f"\n✅  {msg}")
            else:
                self._site_log.append(f"\n❌  {msg}")

    def _build_downloads_panel(self):
        """Page 4 : Stats de téléchargements (GitHub releases + Firestore site)."""
        page = QWidget()
        page.setStyleSheet(f"background: {BG_MAIN};")
        root = QVBoxLayout(page)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── En-tête ───────────────────────────────────────────────────────────
        hdr = QFrame()
        hdr.setFixedHeight(46)
        hdr.setStyleSheet(f"background:{BG_PANEL}; border-bottom:1px solid #1e1e1e;")
        hdr_lay = QHBoxLayout(hdr)
        hdr_lay.setContentsMargins(20, 0, 20, 0)
        lbl_title = QLabel("Téléchargements")
        lbl_title.setFont(QFont("Segoe UI", 12, QFont.Bold))
        lbl_title.setStyleSheet(f"color:{TEXT}; background:transparent;")
        hdr_lay.addWidget(lbl_title)
        hdr_lay.addStretch()
        btn_ref = QPushButton("↺  Actualiser")
        btn_ref.setFixedHeight(28)
        btn_ref.setStyleSheet(_BTN_SECONDARY)
        btn_ref.clicked.connect(lambda: (self._load_github_downloads(), self._load_firestore_downloads()))
        hdr_lay.addWidget(btn_ref)
        root.addWidget(hdr)

        # ── Zone scrollable ───────────────────────────────────────────────────
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border:none; }")
        inner = QWidget()
        inner.setStyleSheet(f"background:{BG_MAIN};")
        inner_lay = QVBoxLayout(inner)
        inner_lay.setContentsMargins(24, 20, 24, 24)
        inner_lay.setSpacing(20)
        scroll.setWidget(inner)
        root.addWidget(scroll, 1)

        # ── KPI row ───────────────────────────────────────────────────────────
        def _kpi_dl(icon, label, color=ACCENT):
            card = QFrame()
            card.setStyleSheet(
                f"QFrame {{ background:{BG_PANEL}; border-radius:8px; border:1px solid #222; }}")
            card.setFixedHeight(82)
            cl = QVBoxLayout(card)
            cl.setContentsMargins(16, 8, 16, 8)
            cl.setSpacing(2)
            top = QHBoxLayout()
            top.setSpacing(6)
            li = QLabel(icon)
            li.setStyleSheet(f"color:{color}; font-size:14px; background:transparent;")
            top.addWidget(li)
            lv = QLabel("-")
            lv.setFont(QFont("Segoe UI", 20, QFont.Bold))
            lv.setStyleSheet(f"color:{color}; background:transparent;")
            top.addWidget(lv, 1)
            cl.addLayout(top)
            ln = QLabel(label)
            ln.setStyleSheet(f"color:{TEXT_DIM}; font-size:10px; background:transparent;")
            cl.addWidget(ln)
            return card, lv

        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(12)
        card, self._dl_kpi_total = _kpi_dl("↓", "Total GitHub", ACCENT)
        kpi_row.addWidget(card)
        card, self._dl_kpi_fs    = _kpi_dl("⬇", "Total site", "#2ecc71")
        kpi_row.addWidget(card)
        card, self._dl_kpi_win   = _kpi_dl("▣", "Windows (site)", "#3498db")
        kpi_row.addWidget(card)
        card, self._dl_kpi_mac   = _kpi_dl("◍", "macOS (site)", "#95a5a6")
        kpi_row.addWidget(card)
        inner_lay.addLayout(kpi_row)

        # ── Ligne graphique : Donut + Barres versions ─────────────────────────
        charts_row = QHBoxLayout()
        charts_row.setSpacing(16)

        # Donut Win/Mac
        donut_card = QFrame()
        donut_card.setStyleSheet(
            f"QFrame {{ background:{BG_PANEL}; border-radius:8px; border:1px solid #222; }}")
        donut_card.setFixedWidth(280)
        donut_lay = QVBoxLayout(donut_card)
        donut_lay.setContentsMargins(14, 14, 14, 14)
        donut_lay.setSpacing(6)
        t_donut = QLabel("Répartition plateforme")
        t_donut.setFont(QFont("Segoe UI", 11, QFont.Bold))
        t_donut.setStyleSheet(f"color:{TEXT}; background:transparent;")
        donut_lay.addWidget(t_donut)
        self._dl_donut = _DlDonutWidget()
        self._dl_donut.setFixedHeight(230)
        donut_lay.addWidget(self._dl_donut)
        charts_row.addWidget(donut_card)

        # Barres horizontales par version GitHub
        bars_card = QFrame()
        bars_card.setStyleSheet(
            f"QFrame {{ background:{BG_PANEL}; border-radius:8px; border:1px solid #222; }}")
        bars_lay = QVBoxLayout(bars_card)
        bars_lay.setContentsMargins(14, 14, 14, 14)
        bars_lay.setSpacing(6)
        t_bars = QLabel("GitHub - téléchargements par version")
        t_bars.setFont(QFont("Segoe UI", 11, QFont.Bold))
        t_bars.setStyleSheet(f"color:{TEXT}; background:transparent;")
        bars_lay.addWidget(t_bars)
        bars_scroll = QScrollArea()
        bars_scroll.setWidgetResizable(True)
        bars_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        bars_scroll.setStyleSheet("QScrollArea { border:none; background:transparent; }"
                                  "QScrollBar:vertical { width:4px; background:#111; border-radius:2px; }"
                                  "QScrollBar::handle:vertical { background:#333; border-radius:2px; }")
        self._dl_daily_bars = _DlDailyBarsWidget()
        bars_scroll.setWidget(self._dl_daily_bars)
        bars_lay.addWidget(bars_scroll, 1)
        charts_row.addWidget(bars_card, 1)

        inner_lay.addLayout(charts_row)

        # ── Tableau Firestore détail ───────────────────────────────────────────
        fs_card = QFrame()
        fs_card.setStyleSheet(
            f"QFrame {{ background:{BG_PANEL}; border-radius:8px; border:1px solid #222; }}")
        fs_lay = QVBoxLayout(fs_card)
        fs_lay.setContentsMargins(16, 14, 16, 14)
        fs_lay.setSpacing(8)

        fs_header = QHBoxLayout()
        t2 = QLabel("Détail des téléchargements site")
        t2.setFont(QFont("Segoe UI", 11, QFont.Bold))
        t2.setStyleSheet(f"color:{TEXT}; background:transparent;")
        fs_header.addWidget(t2)
        fs_header.addStretch()
        self._dl_stats_lbl = QLabel("…")
        self._dl_stats_lbl.setStyleSheet(f"color:{TEXT_DIM}; font-size:11px; background:transparent;")
        fs_header.addWidget(self._dl_stats_lbl)
        fs_lay.addLayout(fs_header)

        _tbl_style = (
            f"QTableWidget {{ background:#0a0a0a; color:{TEXT}; gridline-color:#1e1e1e;"
            f" border:none; font-size:11px; }}"
            f"QHeaderView::section {{ background:#111; color:{TEXT_DIM}; border:none;"
            f" padding:4px 8px; font-size:10px; font-weight:bold; }}"
            f"QTableWidget::item {{ padding:3px 8px; }}"
            f"QTableWidget::item:selected {{ background:#1a3040; }}"
        )
        self._dl_table = QTableWidget(0, 5)
        self._dl_table.setHorizontalHeaderLabels(["Date", "Heure", "Plateforme", "Pays", "Ville"])
        self._dl_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self._dl_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self._dl_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self._dl_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self._dl_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
        self._dl_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._dl_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._dl_table.setAlternatingRowColors(True)
        self._dl_table.verticalHeader().setVisible(False)
        self._dl_table.setMinimumHeight(240)
        self._dl_table.setStyleSheet(_tbl_style)
        fs_lay.addWidget(self._dl_table)
        inner_lay.addWidget(fs_card)
        inner_lay.addStretch()

        # ── releases_table (non affichée - alimentée par _populate_releases_table) ──
        self._releases_table = QTableWidget()
        self._releases_table.setColumnCount(4)

        self._content_stack.addWidget(page)

    # Statuts écrits par le webhook (functions/main.py) → libellé, couleur
    _CMD_STATUTS = {
        "paid":        ("Payée",        TEXT_DIM),
        "a_expedier":  ("À expédier",   "#f39c12"),
        "mcf_created": ("Chez Amazon",  "#3498db"),
        "shipped":     ("Expédiée",     "#2ecc71"),
        "mcf_error":   ("Erreur MCF",   "#e74c3c"),
    }

    def _build_commandes_panel(self):
        """Page 7 : commandes d'interfaces (seules via Fanny, packs via MCF)."""
        page = QWidget()
        page.setStyleSheet(f"background: {BG_MAIN};")
        root = QVBoxLayout(page)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        hdr = QFrame()
        hdr.setFixedHeight(46)
        hdr.setStyleSheet(f"background:{BG_PANEL}; border-bottom:1px solid #1e1e1e;")
        hdr_lay = QHBoxLayout(hdr)
        hdr_lay.setContentsMargins(20, 0, 20, 0)
        hdr_lay.setSpacing(10)
        lbl_title = QLabel("Commandes d'interfaces")
        lbl_title.setFont(QFont("Segoe UI", 12, QFont.Bold))
        lbl_title.setStyleSheet(f"color:{TEXT}; background:transparent;")
        hdr_lay.addWidget(lbl_title)
        self._cmd_filter = QComboBox()
        self._cmd_filter.addItems(["Interfaces seules (Fanny)", "Toutes (avec packs MCF)"])
        self._cmd_filter.setFixedHeight(28)
        self._cmd_filter.currentIndexChanged.connect(lambda _: self._fill_commandes())
        hdr_lay.addWidget(self._cmd_filter)
        hdr_lay.addStretch()
        self._cmd_stats_lbl = QLabel("…")
        self._cmd_stats_lbl.setStyleSheet(f"color:{TEXT_DIM}; font-size:11px; background:transparent;")
        hdr_lay.addWidget(self._cmd_stats_lbl)
        self._remu_btn = QPushButton("💶  Fanny : …")
        self._remu_btn.setFixedHeight(28)
        self._remu_btn.setStyleSheet(_BTN_SECONDARY)
        self._remu_btn.setToolTip("Rémunération de Fanny : 15 € par colis qu'elle expédie.\n"
                                  "Clic : détail et enregistrer un paiement")
        self._remu_btn.clicked.connect(self._payer_fanny)
        self._remu_etat = None
        hdr_lay.addWidget(self._remu_btn)
        btn_ref = QPushButton("↺  Actualiser")
        btn_ref.setFixedHeight(28)
        btn_ref.setStyleSheet(_BTN_SECONDARY)
        btn_ref.clicked.connect(self._load_commandes)
        hdr_lay.addWidget(btn_ref)
        root.addWidget(hdr)

        self._cmd_table = QTableWidget(0, 8)
        self._cmd_table.setHorizontalHeaderLabels(
            ["Date", "Réf.", "Statut", "Client", "Email", "Livraison", "Qté · TTC", "Suivi"])
        hh = self._cmd_table.horizontalHeader()
        for c in range(8):
            hh.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(5, QHeaderView.Stretch)
        self._cmd_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._cmd_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._cmd_table.setAlternatingRowColors(True)
        self._cmd_table.verticalHeader().setVisible(False)
        self._cmd_table.setToolTip("Double-clic : copier l'adresse de livraison\n"
                                   "Clic droit : saisir / corriger le n° de suivi")
        self._cmd_table.cellDoubleClicked.connect(self._on_commande_double_click)
        self._cmd_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self._cmd_table.customContextMenuRequested.connect(self._on_commande_menu)
        root.addWidget(self._cmd_table, 1)

        self._cmd_rows = []
        self._content_stack.addWidget(page)

    # ── Page Assistant ────────────────────────────────────────────────────────

    _ASST_FILTRES = ["Tout", "Non comprises", "Erreurs", "Modèle local", "Règles"]

    def _build_assistant_panel(self):
        """Page 9 : ce que les clients demandent à l'assistant (s'ils l'ont accepté).
        Une ligne par demande ; « Copier » prépare le texte à coller dans Claude
        pour corriger le vocabulaire."""
        page = QWidget()
        page.setStyleSheet(f"background: {BG_MAIN};")
        root = QVBoxLayout(page)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        hdr = QFrame()
        hdr.setFixedHeight(46)
        hdr.setStyleSheet(f"background:{BG_PANEL}; border-bottom:1px solid #1e1e1e;")
        hdr_lay = QHBoxLayout(hdr)
        hdr_lay.setContentsMargins(20, 0, 20, 0)
        hdr_lay.setSpacing(10)
        lbl_title = QLabel("Assistant")
        lbl_title.setFont(QFont("Segoe UI", 12, QFont.Bold))
        lbl_title.setStyleSheet(f"color:{TEXT}; background:transparent;")
        hdr_lay.addWidget(lbl_title)
        self._asst_filter = QComboBox()
        self._asst_filter.addItems(self._ASST_FILTRES)
        self._asst_filter.setFixedHeight(28)
        self._asst_filter.currentIndexChanged.connect(lambda _: self._fill_assistant())
        hdr_lay.addWidget(self._asst_filter)
        self._asst_search = QLineEdit()
        self._asst_search.setPlaceholderText("Client, phrase…")
        self._asst_search.setClearButtonEnabled(True)
        self._asst_search.setFixedHeight(28)
        self._asst_search.setFixedWidth(220)
        self._asst_search.setStyleSheet(
            f"QLineEdit {{ background:{BG_INPUT}; color:{TEXT}; border:1px solid #3a3a3a;"
            f" border-radius:5px; padding:0 8px; font-size:12px; }}")
        self._asst_search.textChanged.connect(lambda _: self._fill_assistant())
        hdr_lay.addWidget(self._asst_search)
        hdr_lay.addStretch()
        self._asst_stats_lbl = QLabel("…")
        self._asst_stats_lbl.setStyleSheet(f"color:{TEXT_DIM}; font-size:11px; background:transparent;")
        hdr_lay.addWidget(self._asst_stats_lbl)
        btn_copy = QPushButton("⧉  Copier pour Claude")
        btn_copy.setFixedHeight(28)
        btn_copy.setStyleSheet(_BTN_SECONDARY)
        btn_copy.setToolTip("Copie les lignes sélectionnées (ou toutes les lignes affichées)")
        btn_copy.clicked.connect(self._copy_assistant)
        hdr_lay.addWidget(btn_copy)
        btn_ref = QPushButton("↺  Actualiser")
        btn_ref.setFixedHeight(28)
        btn_ref.setStyleSheet(_BTN_SECONDARY)
        btn_ref.clicked.connect(self._load_assistant_reports)
        hdr_lay.addWidget(btn_ref)
        root.addWidget(hdr)

        cols = ["Date", "Client", "Version", "Langue", "Source", "Phrase", "Compris", "Réponse"]
        self._asst_table = QTableWidget(0, len(cols))
        self._asst_table.setHorizontalHeaderLabels(cols)
        hh = self._asst_table.horizontalHeader()
        for c in range(5):
            hh.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        for c in (5, 6):
            hh.setSectionResizeMode(c, QHeaderView.Interactive)
        hh.setStretchLastSection(True)
        self._asst_table.setColumnWidth(5, 280)
        self._asst_table.setColumnWidth(6, 260)
        self._asst_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._asst_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._asst_table.setAlternatingRowColors(True)
        self._asst_table.verticalHeader().setVisible(False)
        self._asst_table.setToolTip("Double-clic : tout le détail (erreur complète)")
        self._asst_table.cellDoubleClicked.connect(self._asst_detail)
        root.addWidget(self._asst_table, 1)

        self._asst_rows, self._asst_shown = [], []
        self._content_stack.addWidget(page)

    def _load_assistant_reports(self):
        self._asst_stats_lbl.setText("Chargement…")

        def _on_data(reports):
            self._asst_loaded = True
            self._asst_rows = _assistant_rows(reports)
            self._fill_assistant()

        def _on_err(e):
            msg = str(e)
            if "403" in msg:
                msg = "accès refusé - règle Firestore assistant_reports"
            self._asst_stats_lbl.setText(f"⚠ {msg}")

        _run_async(self, lambda: _query_assistant_reports(self._token()),
                   on_success=_on_data, on_error=_on_err)

    def _fill_assistant(self):
        f = self._asst_filter.currentIndex()
        q = self._asst_search.text().strip().lower()
        keep = {
            0: lambda r: True,
            1: _assistant_missed,
            2: lambda r: r.get("k") == "err",
            3: lambda r: r.get("src") == "model",
            4: lambda r: r.get("src") == "rules",
        }[f]
        rows = [r for r in self._asst_rows if keep(r) and (
            not q or q in (r.get("email", "") + " " + (r.get("t") or "")).lower())]
        self._asst_shown = rows[:2000]
        t = self._asst_table
        t.setUpdatesEnabled(False)
        t.setRowCount(0)
        for r in self._asst_shown:
            i = t.rowCount()
            t.insertRow(i)
            ts = r.get("ts") or 0
            err = r.get("k") == "err"
            cells = [
                datetime.fromtimestamp(ts).strftime("%d/%m %H:%M") if ts else "",
                r.get("email", ""),
                r.get("version", ""),
                r.get("lang", "") or r.get("app_lang", ""),
                "ERREUR" if err else r.get("src", ""),
                r.get("t", ""),
                ((r.get("err") or "").strip().splitlines() or [""])[-1] if err
                else " · ".join(r.get("did") or []),
                " / ".join(r.get("r") or []),
            ]
            color = "#ff6b6b" if err else "#f0c040" if _assistant_missed(r) else None
            for c, v in enumerate(cells):
                it = QTableWidgetItem(str(v))
                it.setToolTip(str(v)[:1500])
                if color and c in (4, 5, 6):
                    it.setForeground(QColor(color))
                t.setItem(i, c, it)
        t.setUpdatesEnabled(True)
        n_err = sum(1 for r in self._asst_rows if r.get("k") == "err")
        n_miss = sum(1 for r in self._asst_rows if _assistant_missed(r))
        clients = len({r.get("email") for r in self._asst_rows})
        self._asst_stats_lbl.setText(
            f"{len(rows)} affichée(s) · {len(self._asst_rows)} au total · {n_miss} non comprise(s)"
            f" · {n_err} erreur(s) · {clients} client(s)")

    def _copy_assistant(self):
        sel = sorted({ix.row() for ix in self._asst_table.selectedIndexes()})
        rows = [self._asst_shown[i] for i in sel if i < len(self._asst_shown)] or self._asst_shown
        QApplication.clipboard().setText("\n\n".join(_assistant_line(r) for r in rows))
        self._asst_stats_lbl.setText(f"✓ {len(rows)} ligne(s) copiée(s)")

    def _asst_detail(self, row, _col):
        if row >= len(self._asst_shown):
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Assistant - détail")
        dlg.resize(760, 480)
        lay = QVBoxLayout(dlg)
        txt = QPlainTextEdit()
        txt.setReadOnly(True)
        r = self._asst_shown[row]
        txt.setPlainText(_assistant_line(r) + f"\n\nSystème : {r.get('os', '')}")
        lay.addWidget(txt)
        dlg.exec()

    # ── Page Boîtiers maison ──────────────────────────────────────────────────

    def _build_boitiers_panel(self):
        """Page 8 : initialisation des boîtiers maison et leur suivi.

        Le moteur est boitier_init.py (partagé avec tools/initialiser_boitier.py) :
        flash, test ENTTEC, numéro créé, offre et historique dans /boitiers.
        """
        page = QWidget()
        page.setStyleSheet(f"background: {BG_MAIN};")
        root = QVBoxLayout(page)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        hdr = QFrame()
        hdr.setFixedHeight(46)
        hdr.setStyleSheet(f"background:{BG_PANEL}; border-bottom:1px solid #1e1e1e;")
        hdr_lay = QHBoxLayout(hdr)
        hdr_lay.setContentsMargins(20, 0, 20, 0)
        hdr_lay.setSpacing(10)
        lbl_title = QLabel("Boîtiers maison")
        lbl_title.setFont(QFont("Segoe UI", 12, QFont.Bold))
        lbl_title.setStyleSheet(f"color:{TEXT}; background:transparent;")
        hdr_lay.addWidget(lbl_title)

        lbl_offre = QLabel("Offre :")
        lbl_offre.setStyleSheet(f"color:{TEXT_DIM}; background:transparent;")
        hdr_lay.addWidget(lbl_offre)
        self._bx_offre = QComboBox()
        self._bx_offre.addItems(["2 mois", "1 an", "Sans licence"])
        self._bx_offre.setFixedHeight(28)
        hdr_lay.addWidget(self._bx_offre)
        self._bx_flash = QCheckBox("Flasher le firmware")
        self._bx_flash.setChecked(True)
        self._bx_flash.setStyleSheet(f"color:{TEXT}; background:transparent;")
        hdr_lay.addWidget(self._bx_flash)

        self._bx_btn_run = QPushButton("▶  Initialiser à la suite")
        self._bx_btn_run.setFixedHeight(28)
        self._bx_btn_run.setStyleSheet(_BTN_GREEN)
        self._bx_btn_run.clicked.connect(self._on_boitiers_run)
        hdr_lay.addWidget(self._bx_btn_run)

        hdr_lay.addStretch()
        self._bx_stats_lbl = QLabel("…")
        self._bx_stats_lbl.setStyleSheet(f"color:{TEXT_DIM}; font-size:11px; background:transparent;")
        hdr_lay.addWidget(self._bx_stats_lbl)
        btn_ref = QPushButton("↺  Actualiser")
        btn_ref.setFixedHeight(28)
        btn_ref.setStyleSheet(_BTN_SECONDARY)
        btn_ref.clicked.connect(self._load_boitiers)
        hdr_lay.addWidget(btn_ref)
        root.addWidget(hdr)

        split = QSplitter(Qt.Vertical)
        self._bx_table = QTableWidget(0, 7)
        self._bx_table.setHorizontalHeaderLabels(
            ["N° série", "Offre", "Carte USB", "Firmware", "Flashé le",
             "Initialisé le", "Statut"])
        hh = self._bx_table.horizontalHeader()
        for c in range(7):
            hh.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(6, QHeaderView.Stretch)
        self._bx_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._bx_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._bx_table.setAlternatingRowColors(True)
        self._bx_table.verticalHeader().setVisible(False)
        self._bx_table.setSortingEnabled(True)
        self._bx_table.setToolTip("Double-clic : historique du boîtier")
        self._bx_table.cellDoubleClicked.connect(self._on_boitier_history)
        split.addWidget(self._bx_table)

        self._bx_log = QPlainTextEdit()
        self._bx_log.setReadOnly(True)
        self._bx_log.setPlaceholderText(
            "Choisir l'offre, cliquer « Initialiser à la suite », puis brancher "
            "les boîtiers un par un. Tout se fait seul : flash, test, numéro, "
            "enregistrement. Journal Excel : Medias/Boitier/suivi_boitiers.csv")
        self._bx_log.setStyleSheet(
            f"QPlainTextEdit {{ background:{BG_PANEL}; color:{TEXT};"
            f" font-family: Consolas, monospace; font-size: 12px; border: none; }}")
        split.addWidget(self._bx_log)
        split.setSizes([400, 220])
        root.addWidget(split, 1)

        self._bx_rows = []
        self._bx_init = None
        self._content_stack.addWidget(page)

    def _bx_db(self):
        if not _init_firebase_admin():
            raise Exception(_fa_init_error or "firebase_admin indisponible")
        from firebase_admin import firestore
        return firestore.client()

    def _load_boitiers(self):
        self._bx_stats_lbl.setText("Chargement…")

        def _fetch():
            db = self._bx_db()
            return [{**(d.to_dict() or {}), "_id": d.id}
                    for d in db.collection("boitiers").stream()
                    if d.id.startswith("MS-DMY-")]

        def _on_data(rows):
            self._bx_rows = [r for r in rows if not r.get("retired")]
            self._fill_boitiers(len(rows) - len(self._bx_rows))

        def _on_err(msg):
            self._bx_stats_lbl.setText(f"⚠ {msg[:80]}")

        _run_async(self, _fetch, on_success=_on_data, on_error=_on_err)

    def _fill_boitiers(self, n_retired: int = 0):
        from boitier_init import heure, libelle_offre
        rows = sorted(self._bx_rows, key=lambda r: -float(r.get("initialized_utc") or 0))
        t = self._bx_table
        t.setSortingEnabled(False)
        t.setRowCount(len(rows))
        n_act = n_vu = 0
        for i, r in enumerate(rows):
            holder = r.get("activated_uid") or ""
            if holder:
                n_act += 1
                statut = f"activé - {r.get('activated_email', '?')}"
                if r.get("activated_utc"):
                    statut += f" le {heure(float(r['activated_utc']))}"
                coul = "#4caf50"
            elif r.get("seen_first_utc"):
                # Branché dans MyStrow chez quelqu'un (boitier_detect) sans
                # activation : interface seule vendue, ou client qui hésite.
                n_vu += 1
                statut = (f"dans la nature - vu le {heure(float(r['seen_first_utc']))}"
                          + (" (sans licence)" if not int(r.get("months") or 0)
                             else ", pas encore activé"))
                coul = ACCENT
            else:
                statut, coul = "pas encore activé (en stock)", TEXT_DIM
            if r.get("poste"):
                statut += f" · préparé par {r['poste']}"
            vals = [r["_id"], libelle_offre(int(r.get("months") or 0)),
                    r.get("usb_id", "-"), r.get("firmware", "-"),
                    heure(float(r["flashed_utc"])) if r.get("flashed_utc") else "-",
                    heure(float(r["initialized_utc"])) if r.get("initialized_utc") else "-",
                    statut]
            for c, v in enumerate(vals):
                it = QTableWidgetItem(str(v))
                if c == 6:
                    it.setForeground(QColor(coul))
                if c == 0:
                    it.setData(Qt.UserRole, r["_id"])
                t.setItem(i, c, it)
        t.setSortingEnabled(True)
        self._bx_stats_lbl.setText(
            f"{len(rows)} boîtier(s) · {n_act} activé(s) · {n_vu} dans la nature "
            f"sans activation · {len(rows) - n_act - n_vu} en stock"
            + (f" · {n_retired} n° gravé(s) retiré(s)" if n_retired else ""))

    def _on_boitier_history(self, row, _col):
        from boitier_init import heure
        it = self._bx_table.item(row, 0)
        serial = it.data(Qt.UserRole) if it else ""
        r = next((x for x in self._bx_rows if x["_id"] == serial), None)
        if not r:
            return
        lignes = [f"{heure(float(e.get('utc') or 0))}  -  {e.get('evt', '?')}"
                  f"  (fw {e.get('firmware') or '?'}, {e.get('poste', '')})"
                  for e in (r.get("history") or [])]
        if r.get("activated_utc"):
            lignes.append(f"{heure(float(r['activated_utc']))}  -  activé par "
                          f"{r.get('activated_email', '?')}")
        QMessageBox.information(
            self, f"Boîtier {serial}",
            f"Carte USB : {r.get('usb_id', '-')}\n\n"
            + ("\n".join(lignes) or "Aucun historique."))

    def _on_boitiers_run(self):
        if self._bx_init is not None:
            self._bx_init.arreter()
            self._bx_btn_run.setEnabled(False)
            self._bx_btn_run.setText("Arrêt en cours…")
            return
        from boitier_init import OFFRES, Initialiseur
        nom = self._bx_offre.currentText()
        if QMessageBox.question(
                self, "Initialiser des boîtiers",
                f"Chaque boîtier branché sera "
                f"{'flashé, ' if self._bx_flash.isChecked() else ''}testé et "
                f"enregistré avec une licence de {nom}.\n\n"
                "Fermer MyStrow avant (il occupe le port du boîtier).\n\nOn y va ?"
                ) != QMessageBox.Yes:
            return
        try:
            db = self._bx_db()
        except Exception as e:
            QMessageBox.warning(self, "Boîtiers", str(e))
            return

        bridge = _BoitierBridge(self)
        bridge.line.connect(self._bx_log.appendPlainText)
        bridge.saved.connect(lambda _s: self._load_boitiers())
        bridge.done.connect(self._on_boitiers_done)
        self._bx_bridge = bridge
        self._bx_init = Initialiseur(
            db, OFFRES[nom], push=True, flash=self._bx_flash.isChecked(),
            log=bridge.line.emit, on_boitier=bridge.saved.emit)

        def _run():
            try:
                self._bx_init.run()
            except Exception as e:
                bridge.line.emit(f"⚠ ERREUR : {e}")
            finally:
                bridge.done.emit()

        self._bx_offre.setEnabled(False)
        self._bx_flash.setEnabled(False)
        self._bx_btn_run.setText("■  Arrêter")
        self._bx_btn_run.setStyleSheet(_BTN_RED)
        threading.Thread(target=_run, daemon=True).start()

    def _on_boitiers_done(self):
        self._bx_init = None
        self._bx_offre.setEnabled(True)
        self._bx_flash.setEnabled(True)
        self._bx_btn_run.setEnabled(True)
        self._bx_btn_run.setText("▶  Initialiser à la suite")
        self._bx_btn_run.setStyleSheet(_BTN_GREEN)
        self._load_boitiers()

    def _load_commandes(self):
        self._cmd_stats_lbl.setText("Chargement…")

        def _fetch():
            tok = self._token()
            return _query_boitier_commandes(tok), _fetch_stock_fanny(tok)

        def _on_data(res):
            self._cmd_rows, self._cmd_stock = res
            self._fill_commandes()

        def _on_err(e):
            msg = str(e)
            if "403" in msg:
                msg = "accès refusé - règle Firestore boitier_commandes à déployer"
            self._cmd_stats_lbl.setText(f"⚠ {msg}")

        _run_async(self, _fetch, on_success=_on_data, on_error=_on_err)
        self._load_remu_fanny()

    # ------------------------------------------------ rémunération de Fanny
    def _remu_appel(self, **body):
        import urllib.error
        req = urllib.request.Request(
            "https://us-central1-mystrow-907be.cloudfunctions.net/admin_remu_fanny",
            method="POST", data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self._token()}",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read().decode()).get("error", str(e))
            except Exception:
                msg = str(e)
            raise RuntimeError(f"{e.code} - {msg}")

    @staticmethod
    def _eur(x) -> str:
        return f"{float(x or 0):.2f}".replace(".00", "").replace(".", ",") + " €"

    def _afficher_remu(self, etat: dict):
        self._remu_etat = etat
        du = float(etat.get("du") or 0)
        self._remu_btn.setText(f"💶  À payer à Fanny : {self._eur(du)}")
        self._remu_btn.setStyleSheet(_BTN_GREEN if du > 0 else _BTN_SECONDARY)

    def _load_remu_fanny(self):
        def _err(e):
            self._remu_btn.setText("💶  Fanny : ?")
            self._remu_btn.setToolTip(f"Rémunération indisponible : {e}")
        _run_async(self, lambda: self._remu_appel(action="etat"),
                   on_success=self._afficher_remu, on_error=_err)

    def _payer_fanny(self):
        e = self._remu_etat
        if not e:
            self._load_remu_fanny()
            return
        lignes = [f"{_fmt_date(c['utc']) if c.get('utc') else '?'}  -  {c['ref']}  "
                  f"{c.get('nom', '')}  :  {self._eur(c['montant'])}" for c in e.get("colis") or []]
        vers = [f"{_fmt_date(v['utc'])}  -  {self._eur(v.get('montant'))}"
                for v in e.get("versements") or [] if v.get("utc")]
        du = float(e.get("du") or 0)
        dlg = QDialog(self)
        dlg.setWindowTitle("Rémunération de Fanny")
        dlg.setMinimumWidth(460)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel(
            f"<b>{e.get('nb_colis', 0)} colis</b> expédiés × {self._eur(e.get('tarif'))} = "
            f"{self._eur(e.get('gagne'))}<br>Déjà payé : {self._eur(e.get('paye'))}"
            f"<br><b>Reste à payer : {self._eur(du)}</b>"))
        det = QPlainTextEdit("COLIS\n" + ("\n".join(lignes) or "aucun")
                             + "\n\nPAIEMENTS\n" + ("\n".join(vers) or "aucun"))
        det.setReadOnly(True)
        det.setMinimumHeight(180)
        lay.addWidget(det)
        lay.addWidget(QLabel("Montant que tu viens de lui verser (€)"))
        ed = QLineEdit(f"{du:g}" if du > 0 else "")
        lay.addWidget(ed)
        btns = QHBoxLayout()
        btns.addStretch()
        b_annul = QPushButton("Fermer")
        b_annul.setStyleSheet(_BTN_SECONDARY)
        b_annul.clicked.connect(dlg.reject)
        b_ok = QPushButton("Enregistrer le paiement")
        b_ok.clicked.connect(dlg.accept)
        btns.addWidget(b_annul)
        btns.addWidget(b_ok)
        lay.addLayout(btns)
        if dlg.exec() != QDialog.Accepted:
            return
        try:
            montant = round(float(ed.text().replace(",", ".").replace("€", "").strip()), 2)
        except ValueError:
            QMessageBox.warning(self, "Paiement", "Montant invalide.")
            return
        if montant <= 0 or QMessageBox.question(
                self, "Confirmer", f"Enregistrer un paiement de {self._eur(montant)} à Fanny ?",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return
        _run_async(self, lambda: self._remu_appel(action="payer", montant=montant),
                   on_success=self._afficher_remu,
                   on_error=lambda err: QMessageBox.critical(self, "Paiement non enregistré", str(err)))

    def _fill_commandes(self):
        seules = self._cmd_filter.currentIndex() == 0
        rows = [r for r in self._cmd_rows if not seules or r.get("plan") == "boitier"]
        self._cmd_table.setRowCount(0)
        for r in rows:
            i = self._cmd_table.rowCount()
            self._cmd_table.insertRow(i)
            a = r.get("address") or {}
            label, color = self._CMD_STATUTS.get(r.get("status", ""), (r.get("status", "?"), TEXT_DIM))
            colis = (r.get("packages") or [{}])[0]
            suivi = " ".join(x for x in (colis.get("carrier", ""), colis.get("tracking", "")) if x)
            ttc = r.get("amount_ttc")
            cells = [
                _fmt_date(r["created_utc"]) if r.get("created_utc") else "",
                r["_id"].replace("MS-", "")[:8],
                label,
                a.get("name", ""),
                r.get("email", ""),
                f"{a.get('postal_code', '')} {a.get('city', '')}".strip(),
                f"{int(r.get('quantity') or 1)} · {ttc:.2f} €" if isinstance(ttc, (int, float))
                else str(int(r.get("quantity") or 1)),
                suivi or "-",
            ]
            for c, txt in enumerate(cells):
                item = QTableWidgetItem(txt)
                if c == 2:
                    item.setForeground(QColor(color))
                self._cmd_table.setItem(i, c, item)
            self._cmd_table.item(i, 0).setData(Qt.UserRole, r)

        n_exp = sum(1 for r in rows if r.get("status") == "a_expedier")
        total = sum(r.get("amount_ttc") or 0 for r in rows)
        stock = getattr(self, "_cmd_stock", None)
        self._cmd_stats_lbl.setText(
            f"{len(rows)} commande(s)  |  {total:.2f} € TTC  |  à expédier : {n_exp}"
            f"  |  stock Fanny : {stock if stock is not None else '?'}")

    def _on_commande_double_click(self, row: int, _col: int):
        r = self._cmd_table.item(row, 0).data(Qt.UserRole) or {}
        a = r.get("address") or {}
        lignes = [a.get("name", ""), a.get("line1", ""), a.get("line2", ""),
                  f"{a.get('postal_code', '')} {a.get('city', '')}".strip(),
                  a.get("phone", "")]
        QApplication.clipboard().setText("\n".join(x for x in lignes if x))
        self._cmd_stats_lbl.setText(f"Adresse {r.get('_id', '').replace('MS-', '')[:8]} copiée")

    # Clés = celles de _TRANSPORTEURS dans functions/main.py
    _CMD_TRANSPORTEURS = [
        ("colissimo", "Colissimo"),
        ("lettre_suivie", "La Poste - Lettre suivie"),
        ("mondial_relay", "Mondial Relay"),
        ("chronopost", "Chronopost"),
    ]

    def _on_commande_menu(self, pos):
        item = self._cmd_table.itemAt(pos)
        if item is None:
            return
        r = self._cmd_table.item(item.row(), 0).data(Qt.UserRole) or {}
        if r.get("plan") != "boitier":
            return  # packs MCF : le suivi vient d'Amazon tout seul
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        deja = r.get("status") == "shipped" and bool(r.get("packages"))
        act = menu.addAction("✏  Corriger le n° de suivi…" if deja else "📦  Saisir le n° de suivi…")
        if menu.exec(self._cmd_table.viewport().mapToGlobal(pos)) == act:
            self._saisir_suivi_commande(r)

    def _saisir_suivi_commande(self, r: dict):
        """Pose le suivi d'une interface seule : le client reçoit le mail, comme
        quand Fanny passe par le bouton de son mail."""
        ref = r.get("_id", "").replace("MS-", "")[:8]
        a = r.get("address") or {}
        deja = r.get("status") == "shipped" and bool(r.get("packages"))
        colis = (r.get("packages") or [{}])[0]

        dlg = QDialog(self)
        dlg.setWindowTitle(f"Suivi - commande {ref}")
        dlg.setMinimumWidth(380)
        lay = QVBoxLayout(dlg)
        info = QLabel(f"<b>{a.get('name', '')}</b> - {a.get('postal_code', '')} {a.get('city', '')}"
                      f"<br>{r.get('email', '')}")
        lay.addWidget(info)
        if deja:
            warn = QLabel(f"⚠ Déjà envoyé : {colis.get('carrier', '')} {colis.get('tracking', '')}<br>"
                          "Le client recevra le nouveau numéro, signalé comme une correction.")
            warn.setStyleSheet("color:#f39c12;")
            lay.addWidget(warn)
        cb = QComboBox()
        for _k, nom in self._CMD_TRANSPORTEURS:
            cb.addItem(nom)
        if colis.get("carrier"):
            idx = cb.findText(colis["carrier"])
            if idx >= 0:
                cb.setCurrentIndex(idx)
        lay.addWidget(QLabel("Transporteur"))
        lay.addWidget(cb)
        ed = QLineEdit()
        ed.setPlaceholderText("ex. 6A12345678901")
        lay.addWidget(QLabel("N° de suivi"))
        lay.addWidget(ed)
        btns = QHBoxLayout()
        btns.addStretch()
        b_annul = QPushButton("Annuler")
        b_annul.setStyleSheet(_BTN_SECONDARY)
        b_annul.clicked.connect(dlg.reject)
        b_ok = QPushButton("Envoyer au client")
        b_ok.setDefault(True)
        b_ok.clicked.connect(dlg.accept)
        btns.addWidget(b_annul)
        btns.addWidget(b_ok)
        lay.addLayout(btns)
        if dlg.exec() != QDialog.Accepted:
            return

        code = "".join(ed.text().split()).upper()
        transp = self._CMD_TRANSPORTEURS[cb.currentIndex()][0]
        if not code:
            return
        if QMessageBox.question(
                self, "Confirmer",
                f"Envoyer {cb.currentText()} {code}\nà {r.get('email', '')} ?",
                QMessageBox.Yes | QMessageBox.No) != QMessageBox.Yes:
            return

        def _post():
            import urllib.error
            url = "https://us-central1-mystrow-907be.cloudfunctions.net/admin_boitier_suivi"
            req = urllib.request.Request(
                url, method="POST",
                data=json.dumps({"order_id": r.get("_id", ""), "transporteur": transp,
                                 "suivi": code}).encode(),
                headers={"Authorization": f"Bearer {self._token()}",
                         "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    return json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:
                try:
                    msg = json.loads(e.read().decode()).get("error", str(e))
                except Exception:
                    msg = str(e)
                raise RuntimeError(f"{e.code} - {msg}")

        def _ok(_res):
            self._cmd_stats_lbl.setText(f"Suivi {code} envoyé ({ref})")
            self._load_commandes()

        def _err(e):
            QMessageBox.critical(self, "Suivi non envoyé", str(e))

        self._cmd_stats_lbl.setText(f"Envoi du suivi {ref}…")
        _run_async(self, _post, on_success=_ok, on_error=_err)

    def _build_analytics_panel(self):
        """Page 5 : Liens rapides GA4 + Search Console."""
        GA4_URL = "https://analytics.google.com/analytics/web/#/p"
        GA4_MEASUREMENT_ID = "G-4G9MXM0ENS"
        SEARCH_CONSOLE_URL = "https://search.google.com/search-console?resource_id=https%3A%2F%2Fmystrow.fr%2F"
        GA4_PROPERTY_URL   = f"https://analytics.google.com"

        page = QWidget()
        _outer = QVBoxLayout(page)
        _outer.setContentsMargins(0, 0, 0, 0)
        _scroll = QScrollArea()
        _scroll.setWidgetResizable(True)
        _scroll.setStyleSheet("QScrollArea { border: none; }")
        _inner = QWidget()
        lay = QVBoxLayout(_inner)
        lay.setContentsMargins(32, 28, 32, 24)
        lay.setSpacing(20)
        _scroll.setWidget(_inner)
        _outer.addWidget(_scroll)

        title = QLabel("Analytics - mystrow.fr")
        title.setFont(QFont("Segoe UI", 15, QFont.Bold))
        title.setStyleSheet(f"color: {ACCENT};")
        lay.addWidget(title)

        mid_lbl = QLabel(f"Measurement ID : <b>{GA4_MEASUREMENT_ID}</b>")
        mid_lbl.setStyleSheet(f"color: {TEXT_DIM}; font-size: 12px;")
        mid_lbl.setTextFormat(Qt.RichText)
        lay.addWidget(mid_lbl)

        # ── Bloc GA4 ──────────────────────────────────────────────────────────
        ga4_frame = QFrame()
        ga4_frame.setStyleSheet(
            f"QFrame {{ background: #212121; border: 1px solid #2e2e2e; border-radius: 8px; }}"
        )
        ga4_lay = QVBoxLayout(ga4_frame)
        ga4_lay.setContentsMargins(20, 18, 20, 18)
        ga4_lay.setSpacing(10)

        ga4_title = QLabel("Google Analytics 4")
        ga4_title.setFont(QFont("Segoe UI", 12, QFont.Bold))
        ga4_title.setStyleSheet(f"color: {TEXT};")
        ga4_lay.addWidget(ga4_title)

        ga4_desc = QLabel(
            "Visiteurs, pages vues, sources de trafic, événements, conversions.\n"
            "Données disponibles dès le lendemain (traitement ~24h)."
        )
        ga4_desc.setStyleSheet(f"color: {TEXT_DIM}; font-size: 12px;")
        ga4_desc.setWordWrap(True)
        ga4_lay.addWidget(ga4_desc)

        ga4_btn_row = QHBoxLayout()
        ga4_btn_row.setSpacing(8)

        btn_ga4_open = QPushButton("📊  Ouvrir Google Analytics")
        btn_ga4_open.setFixedHeight(34)
        btn_ga4_open.setStyleSheet(_BTN_PRIMARY)
        btn_ga4_open.clicked.connect(lambda: webbrowser.open(GA4_PROPERTY_URL))
        ga4_btn_row.addWidget(btn_ga4_open)

        btn_ga4_rt = QPushButton("🔴  Temps réel")
        btn_ga4_rt.setFixedHeight(34)
        btn_ga4_rt.setStyleSheet(_BTN_SECONDARY)
        btn_ga4_rt.clicked.connect(
            lambda: webbrowser.open("https://analytics.google.com/analytics/web/#/realtime")
        )
        ga4_btn_row.addWidget(btn_ga4_rt)

        ga4_btn_row.addStretch()
        ga4_lay.addLayout(ga4_btn_row)
        lay.addWidget(ga4_frame)

        # ── Bloc Search Console ───────────────────────────────────────────────
        sc_frame = QFrame()
        sc_frame.setStyleSheet(
            f"QFrame {{ background: #212121; border: 1px solid #2e2e2e; border-radius: 8px; }}"
        )
        sc_lay = QVBoxLayout(sc_frame)
        sc_lay.setContentsMargins(20, 18, 20, 18)
        sc_lay.setSpacing(10)

        sc_title = QLabel("Google Search Console")
        sc_title.setFont(QFont("Segoe UI", 12, QFont.Bold))
        sc_title.setStyleSheet(f"color: {TEXT};")
        sc_lay.addWidget(sc_title)

        sc_desc = QLabel(
            "Mots-clés, positions, impressions, clics, pages indexées, erreurs d'exploration."
        )
        sc_desc.setStyleSheet(f"color: {TEXT_DIM}; font-size: 12px;")
        sc_desc.setWordWrap(True)
        sc_lay.addWidget(sc_desc)

        sc_btn_row = QHBoxLayout()
        sc_btn_row.setSpacing(8)

        btn_sc_open = QPushButton("🔍  Ouvrir Search Console")
        btn_sc_open.setFixedHeight(34)
        btn_sc_open.setStyleSheet(_BTN_PRIMARY)
        btn_sc_open.clicked.connect(lambda: webbrowser.open(SEARCH_CONSOLE_URL))
        sc_btn_row.addWidget(btn_sc_open)

        btn_sc_perf = QPushButton("📈  Performances")
        btn_sc_perf.setFixedHeight(34)
        btn_sc_perf.setStyleSheet(_BTN_SECONDARY)
        btn_sc_perf.clicked.connect(
            lambda: webbrowser.open(
                "https://search.google.com/search-console/performance/search-analytics"
                "?resource_id=https%3A%2F%2Fmystrow.fr%2F"
            )
        )
        sc_btn_row.addWidget(btn_sc_perf)

        sc_btn_row.addStretch()
        sc_lay.addLayout(sc_btn_row)
        lay.addWidget(sc_frame)

        # ── Bloc Comportement (données GA4 en direct) ─────────────────────────
        beh_frame = QFrame()
        beh_frame.setStyleSheet("QFrame { background: #212121; border: 1px solid #2e2e2e; border-radius: 8px; }")
        beh_lay = QVBoxLayout(beh_frame)
        beh_lay.setContentsMargins(20, 18, 20, 18)
        beh_lay.setSpacing(14)

        beh_hdr = QHBoxLayout()
        beh_title = QLabel("Comportement des visiteurs - 90 derniers jours")
        beh_title.setFont(QFont("Segoe UI", 12, QFont.Bold))
        beh_title.setStyleSheet(f"color: {TEXT};")
        beh_hdr.addWidget(beh_title)
        beh_hdr.addStretch()
        self._ga4_status = QLabel("")
        self._ga4_status.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px;")
        beh_hdr.addWidget(self._ga4_status)
        btn_beh_ref = QPushButton("↺")
        btn_beh_ref.setFixedSize(30, 28)
        btn_beh_ref.setStyleSheet(_BTN_SECONDARY)
        btn_beh_ref.clicked.connect(self._load_ga4_insights)
        beh_hdr.addWidget(btn_beh_ref)
        beh_lay.addLayout(beh_hdr)

        # Tunnel de conversion
        self._ga4_funnel = {}
        funnel_row = QHBoxLayout()
        funnel_row.setSpacing(10)

        def _funnel_tile(icon, label, key, color):
            c = QFrame()
            c.setStyleSheet("QFrame { background: #1a1a1a; border: 1px solid #2e2e2e; border-radius: 6px; }")
            cl = QVBoxLayout(c); cl.setContentsMargins(14, 10, 14, 10); cl.setSpacing(2)
            v = QLabel("-"); v.setFont(QFont("Segoe UI", 20, QFont.Bold))
            v.setStyleSheet(f"color: {color}; background: transparent;")
            cl.addWidget(v)
            n = QLabel(f"{icon}  {label}")
            n.setStyleSheet(f"color: {TEXT_DIM}; font-size: 11px; background: transparent;")
            cl.addWidget(n)
            self._ga4_funnel[key] = v
            return c

        funnel_row.addWidget(_funnel_tile("👤", "Visiteurs", "visiteurs", "#2ecc71"))
        funnel_row.addWidget(_funnel_tile("⬇", "Clics « Télécharger »", "download_click", "#3498db"))
        funnel_row.addWidget(_funnel_tile("🛒", "Checkout lancé", "begin_checkout", "#635bff"))
        funnel_row.addWidget(_funnel_tile("✉", "Clics Contact", "contact_click", ACCENT))
        beh_lay.addLayout(funnel_row)

        # Pages les plus vues + Sources de trafic
        tables_row = QHBoxLayout()
        tables_row.setSpacing(14)

        def _mk_table(headers, stretch_col):
            t = QTableWidget()
            t.setColumnCount(len(headers))
            t.setHorizontalHeaderLabels(headers)
            for ci in range(len(headers)):
                mode = QHeaderView.Stretch if ci == stretch_col else QHeaderView.ResizeToContents
                t.horizontalHeader().setSectionResizeMode(ci, mode)
            t.setEditTriggers(QAbstractItemView.NoEditTriggers)
            t.setSelectionMode(QAbstractItemView.NoSelection)
            t.verticalHeader().setVisible(False)
            t.setShowGrid(False)
            t.setAlternatingRowColors(True)
            t.setFixedHeight(300)
            return t

        pages_box = QVBoxLayout(); pages_box.setSpacing(6)
        _pl = QLabel("Pages les plus vues"); _pl.setStyleSheet(f"color:{TEXT}; font-weight:bold; font-size:12px;")
        pages_box.addWidget(_pl)
        self._ga4_pages_table = _mk_table(["Page", "Vues", "Visiteurs"], 0)
        pages_box.addWidget(self._ga4_pages_table)
        tables_row.addLayout(pages_box, 3)

        src_box = QVBoxLayout(); src_box.setSpacing(6)
        _sl = QLabel("Sources de trafic"); _sl.setStyleSheet(f"color:{TEXT}; font-weight:bold; font-size:12px;")
        src_box.addWidget(_sl)
        self._ga4_sources_table = _mk_table(["Source", "Sessions"], 0)
        src_box.addWidget(self._ga4_sources_table)
        tables_row.addLayout(src_box, 2)

        beh_lay.addLayout(tables_row)
        lay.addWidget(beh_frame)

        lay.addStretch()
        self._content_stack.addWidget(page)

    def _esigner_release_dates(self) -> list:
        """Dates des tags git v*, source de vérité des signatures consommées.

        Le workflow ne signe que sur push d'un tag v* (`on: push: tags`), donc
        1 tag = 1 build = 2 signatures. Retourne None si git est inutilisable
        (exe packagé, dépôt absent...).

        Le résultat est mémorisé : la liste des tags ne bouge qu'à la release
        suivante, alors que cette fonction était rappelée - git compris - à
        chaque clic sur l'onglet Release, dans le thread GUI.
        """
        if getattr(self, "_esigner_dates_cache", _UNSET) is not _UNSET:
            return self._esigner_dates_cache

        # Sans ce drapeau, l'exe packagé (sans console) fait clignoter une
        # fenêtre noire à chaque appel.
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            r = subprocess.run(
                ["git", "for-each-ref", "--format=%(creatordate:short)", "refs/tags/v*"],
                cwd=str(Path(__file__).resolve().parent),
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=10, creationflags=flags,
            )
        except Exception:
            self._esigner_dates_cache = None
            return None
        if r.returncode != 0:
            self._esigner_dates_cache = None
            return None
        out = []
        for line in (r.stdout or "").splitlines():
            try:
                out.append(date.fromisoformat(line.strip()))
            except ValueError:
                continue
        self._esigner_dates_cache = out
        return out

    @staticmethod
    def _esigner_cycle_start(d: date) -> date:
        """Début du cycle de facturation contenant `d` (cycle glissant du 9 au 8)."""
        day = min(ESIGNER_CYCLE_ANCHOR_DAY, 28)
        if d.day >= day:
            return d.replace(day=day)
        # On est avant l'ancre : le cycle a démarré le mois précédent.
        year, month = (d.year - 1, 12) if d.month == 1 else (d.year, d.month - 1)
        return date(year, month, day)

    @staticmethod
    def _esigner_add_month(d: date) -> date:
        year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
        return date(year, month, d.day)

    def _update_esigner_quota(self):
        """Rafraîchit l'indicateur de quota de signatures eSigner."""
        dates = self._esigner_release_dates()
        if dates is None:
            self._rel_quota_label.setText(
                f"<span style='color:{TEXT_DIM};'>Signatures eSigner : indisponible "
                f"(dépôt git introuvable)</span>"
            )
            self._rel_quota_bar.setVisible(False)
            self._rel_quota_hint.setText("")
            return

        today       = date.today()
        cycle_start = self._esigner_cycle_start(today)
        cycle_end   = self._esigner_add_month(cycle_start)

        releases = sum(1 for d in dates if cycle_start <= d < cycle_end)
        used     = sum(esigner_sigs_for(d) for d in dates if cycle_start <= d < cycle_end)
        quota    = ESIGNER_MONTHLY_QUOTA

        # Report : les signatures non consommées des cycles déjà facturés
        # s'accumulent sans expirer tant que l'abonnement est actif.
        cycles_done = max(0, (cycle_start.year  - ESIGNER_BILLING_START.year) * 12
                             + cycle_start.month - ESIGNER_BILLING_START.month)
        used_before = sum(
            esigner_sigs_for(d) for d in dates if ESIGNER_BILLING_START <= d < cycle_start
        )
        reserve = max(0, cycles_done * quota - used_before)

        over = max(0, used - quota - reserve)
        if over:
            color = RED
        elif used >= quota * 0.7:
            color = ORANGE
        else:
            color = GREEN

        _fr = ("janv.", "févr.", "mars", "avr.", "mai", "juin",
               "juil.", "août", "sept.", "oct.", "nov.", "déc.")
        last = cycle_end.toordinal() - 1
        last = date.fromordinal(last)
        window = (f"{cycle_start.day} {_fr[cycle_start.month - 1]} → "
                  f"{last.day} {_fr[last.month - 1]}")

        # Le coût par release a changé le 23/11 (2 → 3) : un cycle à cheval
        # mélange les deux, « N signatures chacune » serait faux.
        par_release = {esigner_sigs_for(d) for d in dates if cycle_start <= d < cycle_end}
        detail = (f"{par_release.pop()} signatures chacune" if len(par_release) == 1
                  else f"{used} signatures")
        self._rel_quota_label.setText(
            f"Signatures eSigner : <b style='color:{color};'>{used} / {quota}</b>"
            f" sur ce cycle &nbsp;<span style='color:{TEXT_DIM};'>"
            f"({releases} release{'s' if releases > 1 else ''}, "
            f"{detail} - {window})</span>"
        )
        self._rel_quota_bar.setVisible(True)
        self._rel_quota_bar.setValue(min(used, quota))
        self._rel_quota_bar.setStyleSheet(
            f"QProgressBar {{ border:none; background:{BG_INPUT}; border-radius:3px; }}"
            f"QProgressBar::chunk {{ background:{color}; border-radius:3px; }}"
        )

        if over:
            cost = over * ESIGNER_EXTRA_SIG_COST
            self._rel_quota_hint.setText(
                f"Dépassement de {over} signature{'s' if over > 1 else ''} → ~{cost:.0f} $ "
                f"sur ce cycle, report inclus. Nouveau cycle le {cycle_end.day} "
                f"{_fr[cycle_end.month - 1]}".rstrip(".") + "."
            )
        else:
            left = (quota + reserve - used) // ESIGNER_SIGS_PER_RELEASE
            extra = (f", report de {reserve} signature{'s' if reserve > 1 else ''} inclus"
                     if reserve else "")
            self._rel_quota_hint.setText(
                f"Encore {left} release{'s' if left > 1 else ''} avant dépassement{extra} "
                f"(puis ~{ESIGNER_SIGS_PER_RELEASE * ESIGNER_EXTRA_SIG_COST:.0f} $ par release)."
            )

    # ── Rattrapage Discord ────────────────────────────────────────────────────
    def _discord_announced_version(self):
        """Version que le canal Discord annonce, d'après le fichier d'état.

        Rend None si l'état est absent ou illisible : on ne sait alors rien du
        canal, ce qui n'est pas la même chose que « il est à jour ». L'appelant
        se tait dans ce cas plutôt que d'alarmer à tort.
        """
        if not _RELEASE_OK:
            return None
        try:
            from release import DISCORD_STATE_FILE
            return json.loads(
                DISCORD_STATE_FILE.read_text(encoding="utf-8")
            ).get("latest_version")
        except Exception:
            return None

    def _update_discord_state(self):
        """Compare la version annoncée sur Discord et celle de core.py."""
        if not hasattr(self, "_rel_discord_row"):
            return
        annoncee = self._discord_announced_version()
        actuelle = get_current_version() if _RELEASE_OK else None

        if not annoncee or not actuelle:
            self._rel_discord_row.setVisible(False)
            return

        self._rel_discord_row.setVisible(True)
        if annoncee == actuelle:
            self._rel_discord_label.setText(
                f"<span style='color:{TEXT_DIM};'>Discord annonce bien "
                f"<b>{annoncee}</b></span>"
            )
            self._rel_discord_btn.setVisible(False)
            return

        # L'annonce part maintenant de GitHub Actions, qui ne peut pas écrire le
        # fichier d'état de ce poste : « en retard » d'après le disque local ne
        # veut plus dire « en retard » dans le canal. On le vérifie chez Discord
        # avant d'alarmer - un GET sur le message, qui ne poste rien.
        self._rel_discord_label.setText(
            f"<span style='color:{TEXT_DIM};'>Vérification du canal Discord…</span>"
        )
        self._rel_discord_btn.setVisible(False)

        def _lire():
            from release import discord_live_version
            return discord_live_version()

        def _repondre(live):
            if live == actuelle:
                # Le canal est bon : on recale l'état local pour ne pas
                # reposer la question à chaque ouverture de l'onglet.
                self._discord_state_sync(actuelle)
                self._rel_discord_label.setText(
                    f"<span style='color:{TEXT_DIM};'>Discord annonce bien "
                    f"<b>{actuelle}</b></span>"
                )
                self._rel_discord_btn.setVisible(False)
                return
            vu = live or annoncee
            self._rel_discord_label.setText(
                f"<span style='color:#e0a030;'>⚠️  Discord annonce encore "
                f"<b>{vu}</b> - l'application est en <b>{actuelle}</b></span>"
            )
            self._rel_discord_btn.setVisible(True)

        def _rate(_err):
            # Injoignable : on affiche l'état local, sans prétendre le vérifier.
            _repondre(None)

        _run_async(self, _lire, on_success=_repondre, on_error=_rate)

    def _discord_state_sync(self, version: str):
        """Recale `latest_version` du fichier d'état sur ce qu'affiche le canal.

        Sans ça, une annonce faite par la CI laisserait le bandeau réclamer un
        rattrapage à chaque ouverture de l'onglet.
        """
        try:
            from release import DISCORD_STATE_FILE
            try:
                state = json.loads(DISCORD_STATE_FILE.read_text(encoding="utf-8"))
            except Exception:
                state = {}
            state["latest_version"] = version
            DISCORD_STATE_FILE.write_text(json.dumps(state, indent=2),
                                          encoding="utf-8")
        except Exception:
            pass

    def _on_fix_discord(self):
        """Réédite le message « dernière version » sur la version courante.

        Le travail part dans un thread : c'est une requête réseau, et la geler
        dans le thread GUI figerait la fenêtre. Le résultat revient par
        `_run_async`, qui rebranche les rappels sur le thread principal - y
        toucher un widget depuis le worker planterait.
        """
        version = get_current_version()
        if not version:
            return
        self._rel_discord_btn.setEnabled(False)
        self._rel_discord_btn.setText("Envoi…")

        def _envoyer():
            from release import notify_discord_latest
            return notify_discord_latest(version)

        def _fini(res):
            ok, msg = res
            self._rel_discord_btn.setEnabled(True)
            self._rel_discord_btn.setText("Mettre Discord à jour")
            self._update_discord_state()
            (QMessageBox.information if ok else QMessageBox.warning)(
                self, "Discord", msg
            )

        def _rate(err):
            self._rel_discord_btn.setEnabled(True)
            self._rel_discord_btn.setText("Mettre Discord à jour")
            QMessageBox.warning(self, "Discord", f"Échec : {err}")

        _run_async(self, _envoyer, on_success=_fini, on_error=_rate)

    def _build_release_panel(self):
        """Page 2 : Release pipeline + Backup, intégrés directement dans l'onglet."""
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(32, 28, 32, 24)
        lay.setSpacing(14)

        # ── Titre ────────────────────────────────────────────────────────────
        title = QLabel("Release MyStrow")
        title.setFont(QFont("Segoe UI", 15, QFont.Bold))
        title.setStyleSheet(f"color: {ACCENT};")
        lay.addWidget(title)

        # ── Version ──────────────────────────────────────────────────────────
        v_row = QHBoxLayout()
        v_row.setSpacing(16)
        if _RELEASE_OK:
            current = get_current_version() or "?"
            bumped  = bump_version(current) if current != "?" else ""
        else:
            current, bumped = "-", ""

        v_row.addWidget(QLabel(
            f"Version actuelle :  <b>{current}</b>", textFormat=Qt.RichText
        ))
        v_row.addSpacing(8)
        v_row.addWidget(QLabel("Nouvelle version :"))
        self._rel_version_edit = QLineEdit(bumped)
        self._rel_version_edit.setFixedWidth(120)
        self._rel_version_edit.setFixedHeight(34)
        self._rel_version_edit.setEnabled(_RELEASE_OK)
        v_row.addWidget(self._rel_version_edit)
        v_row.addStretch()
        lay.addLayout(v_row)

        # ── Quota de signatures eSigner ───────────────────────────────────────
        self._rel_quota_label = QLabel()
        self._rel_quota_label.setTextFormat(Qt.RichText)
        lay.addWidget(self._rel_quota_label)

        self._rel_quota_bar = QProgressBar()
        self._rel_quota_bar.setFixedHeight(6)
        self._rel_quota_bar.setTextVisible(False)
        self._rel_quota_bar.setMaximum(ESIGNER_MONTHLY_QUOTA)
        lay.addWidget(self._rel_quota_bar)

        self._rel_quota_hint = QLabel()
        self._rel_quota_hint.setStyleSheet("color: #555; font-size: 10px;")
        lay.addWidget(self._rel_quota_hint)

        # ── Rattrapage Discord ────────────────────────────────────────────────
        # Filet de sécurité, indépendant du déroulé d'une release : l'annonce
        # Discord n'part que si la fenêtre est restée ouverte pendant toute la
        # CI (une dizaine de minutes). Fermée avant, le canal reste en arrière
        # sans que rien ne le signale - c'est ainsi qu'il a annoncé 3.1.81
        # pendant que l'application en était à 3.1.83. Ici on compare, à chaque
        # ouverture de l'onglet, ce que dit le canal et ce que dit core.py.
        self._rel_discord_row = QWidget()
        _dsc_h = QHBoxLayout(self._rel_discord_row)
        _dsc_h.setContentsMargins(0, 6, 0, 0)
        _dsc_h.setSpacing(10)

        self._rel_discord_label = QLabel()
        self._rel_discord_label.setTextFormat(Qt.RichText)
        _dsc_h.addWidget(self._rel_discord_label)

        self._rel_discord_btn = QPushButton("Mettre Discord à jour")
        self._rel_discord_btn.setFixedHeight(28)
        self._rel_discord_btn.setStyleSheet(_BTN_SECONDARY)
        self._rel_discord_btn.clicked.connect(self._on_fix_discord)
        _dsc_h.addWidget(self._rel_discord_btn)
        _dsc_h.addStretch()
        lay.addWidget(self._rel_discord_row)

        self._update_esigner_quota()
        self._update_discord_state()

        # ── Action + bouton Lancer ────────────────────────────────────────────
        a_row = QHBoxLayout()
        a_row.setSpacing(10)
        a_row.addWidget(QLabel("Action :"))
        self._rel_action_combo = QComboBox()
        self._rel_action_combo.addItem("Push GitHub", "github")
        self._rel_action_combo.addItem("Installer local (Bureau)", "local")
        self._rel_action_combo.addItem("Les deux", "both")
        self._rel_action_combo.setMinimumWidth(280)
        self._rel_action_combo.setFixedHeight(34)
        self._rel_action_combo.setEnabled(_RELEASE_OK)
        self._rel_action_combo.currentIndexChanged.connect(self._on_rel_action_changed)
        a_row.addWidget(self._rel_action_combo)

        self._btn_rel_start = QPushButton("▶  Lancer la release")
        self._btn_rel_start.setFixedHeight(34)
        self._btn_rel_start.setEnabled(_RELEASE_OK)
        self._btn_rel_start.setStyleSheet(_BTN_PRIMARY)
        self._btn_rel_start.clicked.connect(self._on_rel_start)
        a_row.addWidget(self._btn_rel_start)

        if _RELEASE_OK:
            btn_gh = QPushButton("GitHub Actions →")
            btn_gh.setFixedHeight(34)
            btn_gh.setStyleSheet(_BTN_SECONDARY)
            btn_gh.clicked.connect(
                lambda: webbrowser.open(f"https://github.com/{GITHUB_REPO}/actions")
            )
            a_row.addWidget(btn_gh)

        a_row.addStretch()
        lay.addLayout(a_row)

        self._rel_mac_note = QLabel(
            "ℹ️  Mode 'local' : build Windows uniquement - le Mac est géré par GitHub CI."
        )
        self._rel_mac_note.setStyleSheet(f"color: #555; font-size: 10px;")
        self._rel_mac_note.setVisible(False)
        lay.addWidget(self._rel_mac_note)

        # ── Barre de progression ──────────────────────────────────────────────
        prog_row = QHBoxLayout()
        prog_row.setSpacing(8)
        self._rel_progress = QProgressBar()
        self._rel_progress.setRange(0, 100)
        self._rel_progress.setValue(0)
        self._rel_progress.setFixedHeight(10)
        self._rel_progress.setTextVisible(False)
        self._rel_progress.setStyleSheet(f"""
            QProgressBar {{
                background: #222; border: none; border-radius: 5px;
            }}
            QProgressBar::chunk {{
                background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                    stop:0 {ACCENT}, stop:1 #0088aa);
                border-radius: 5px;
            }}
        """)
        self._rel_pct_lbl = QLabel("0 %")
        self._rel_pct_lbl.setFixedWidth(36)
        self._rel_pct_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._rel_pct_lbl.setStyleSheet(f"color:{TEXT_DIM}; font-size:10px;")
        prog_row.addWidget(self._rel_progress)
        prog_row.addWidget(self._rel_pct_lbl)
        lay.addLayout(prog_row)

        self._rel_step_lbl = QLabel("")
        self._rel_step_lbl.setStyleSheet(f"color:{TEXT_DIM}; font-size:10px;")
        lay.addWidget(self._rel_step_lbl)

        # ── Console log ───────────────────────────────────────────────────────
        self._rel_log = QTextEdit()
        self._rel_log.setReadOnly(True)
        self._rel_log.setFont(QFont("Consolas", 9))
        self._rel_log.setStyleSheet(
            f"QTextEdit {{ background:#0d0d0d; color:#cccccc;"
            f" border:1px solid #2a2a2a; border-radius:5px; }}"
        )
        lay.addWidget(self._rel_log, 1)

        # ── Séparateur + Backup ───────────────────────────────────────────────
        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setStyleSheet("QFrame { color: #2a2a2a; }")
        lay.addWidget(sep)

        bk_row = QHBoxLayout()
        bk_row.setSpacing(8)
        bk_lbl = QLabel("Backup :")
        bk_lbl.setFixedWidth(48)
        bk_lbl.setStyleSheet(f"color:{TEXT_DIM}; font-size:11px;")
        bk_row.addWidget(bk_lbl)

        self._backup_dest_edit = QLineEdit()
        self._backup_dest_edit.setPlaceholderText("Dossier de destination (Bureau par défaut)")
        self._backup_dest_edit.setFixedHeight(30)
        self._backup_dest_edit.setStyleSheet(
            f"QLineEdit {{ background:#1e1e1e; color:#ccc; border:1px solid #333;"
            f" border-radius:4px; padding:0 8px; font-size:11px; }}"
            f"QLineEdit:focus {{ border-color:{ACCENT}; }}"
        )
        # Charger le chemin sauvegardé
        _saved = _backup_dest_load()
        if _saved:
            self._backup_dest_edit.setText(str(_saved))
        self._backup_dest_edit.textChanged.connect(lambda t: _backup_dest_save(t))
        bk_row.addWidget(self._backup_dest_edit, 1)

        btn_browse = QPushButton("📂")
        btn_browse.setFixedSize(30, 30)
        btn_browse.setToolTip("Choisir le dossier de destination")
        btn_browse.setStyleSheet(
            f"QPushButton {{ background:#2a2a2a; color:#aaa; border:1px solid #444;"
            f" border-radius:4px; font-size:14px; }}"
            f"QPushButton:hover {{ background:#3a3a3a; color:#fff; }}"
        )
        btn_browse.clicked.connect(self._browse_backup_dest)
        bk_row.addWidget(btn_browse)

        self.btn_backup = btn_bk = QPushButton("💾  Sauvegarder")
        btn_bk.setFixedHeight(30)
        btn_bk.setStyleSheet(_BTN_SECONDARY)
        btn_bk.setEnabled(_RELEASE_OK)
        btn_bk.setToolTip("Sauvegarde le projet en .zip dans le dossier choisi")
        btn_bk.clicked.connect(self._on_backup)
        bk_row.addWidget(btn_bk)
        lay.addLayout(bk_row)

        self._content_stack.addWidget(page)

        # Workers
        self._rel_thread = None
        self._rel_worker = None

    # ── Handlers Release panel ─────────────────────────────────────────────

    def _on_rel_action_changed(self, index):
        action = self._rel_action_combo.itemData(index)
        self._rel_mac_note.setVisible(action == "local")

    def _on_rel_start(self):
        version = self._rel_version_edit.text().strip()
        if not version:
            QMessageBox.warning(self, "Version manquante", "Saisissez un numéro de version.")
            return
        action = self._rel_action_combo.currentData()
        self._btn_rel_start.setEnabled(False)
        self._btn_rel_start.setText("En cours…")
        self._rel_log.clear()
        self._rel_progress.setValue(0)
        self._rel_pct_lbl.setText("0 %")
        self._rel_step_lbl.setText("")
        self._rel_step_lbl.setStyleSheet(f"color:{TEXT_DIM}; font-size:10px;")

        self._rel_thread = QThread(self)
        self._rel_worker = ReleaseWorker(version, action)
        self._rel_worker.moveToThread(self._rel_thread)
        self._rel_thread.started.connect(self._rel_worker.run)
        self._rel_worker.log.connect(self._rel_append_log)
        self._rel_worker.progress.connect(self._rel_on_progress)
        self._rel_worker.step.connect(self._rel_step_lbl.setText)
        self._rel_worker.finished.connect(self._rel_on_finished)
        self._rel_worker.finished.connect(self._rel_thread.quit)
        self._rel_thread.finished.connect(self._rel_thread.deleteLater)
        self._rel_thread.start()

    def _rel_on_progress(self, pct: int):
        self._rel_progress.setValue(pct)
        self._rel_pct_lbl.setText(f"{pct} %")

    def _rel_append_log(self, text: str):
        self._rel_log.append(text)
        self._rel_log.verticalScrollBar().setValue(
            self._rel_log.verticalScrollBar().maximum()
        )

    def _rel_on_finished(self, success: bool, msg: str):
        self._btn_rel_start.setEnabled(True)
        self._btn_rel_start.setText("▶  Lancer la release")
        if success:
            self._rel_on_progress(100)
            self._rel_step_lbl.setText("Terminé ✓")
            self._rel_step_lbl.setStyleSheet("color:#4CAF50; font-size:10px;")
            self._rel_append_log(f"\n{msg}")
            # Un tag de plus : le quota de signatures et le bandeau Discord
            # viennent de changer.
            self._esigner_dates_cache = _UNSET
            self._update_esigner_quota()
            self._update_discord_state()
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass
        else:
            self._rel_step_lbl.setText("Erreur")
            self._rel_step_lbl.setStyleSheet(f"color:{RED}; font-size:10px;")
            self._rel_append_log(f"\nERREUR : {msg}")
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONHAND)
            except Exception:
                pass
            QMessageBox.critical(self, "Erreur release", msg)

    # ------------------------------------------------------------------

    def _on_selection_changed(self):
        has_sel = self.table.currentRow() >= 0
        self.btn_renew.setEnabled(has_sel)
        self.btn_reset_pwd.setEnabled(has_sel)
        self.btn_force_pwd.setEnabled(has_sel)
        self.btn_machines.setEnabled(has_sel)
        self.btn_delete.setEnabled(has_sel)
        # Boutons Stripe : seulement si le client a un stripe_customer_id
        client = self._get_selected_client()
        is_stripe = bool(client and client.get("stripe_customer_id", ""))
        self.btn_stripe_open.setEnabled(is_stripe)
        has_sub = bool(client and client.get("stripe_subscription_id", ""))
        self.btn_cancel_sub.setEnabled(has_sub)
        self.btn_boitier_return.setEnabled(
            bool(client and client.get("boitier_serial", "")))

    def _get_selected_client(self) -> dict | None:
        row = self.table.currentRow()
        if 0 <= row < len(self._filtered_clients):
            return self._filtered_clients[row]
        return None

    # ------------------------------------------------------------------

    def _load_clients(self):
        self.loading_lbl.setText("Chargement…")
        self.loading_lbl.show()
        self.table.hide()
        _run_async(
            self, _query_all_licenses, self._token(),
            on_success=self._on_clients_loaded,
            on_error=self._on_load_error,
        )

    def _on_clients_loaded(self, clients: list):
        clients.sort(key=lambda d: d.get("email", "").lower())
        self._clients = clients
        self.search_edit.clear()  # réinitialise la recherche à chaque refresh
        self._populate_table(clients)
        self.loading_lbl.hide()
        self.table.show()
        self._refresh_stats()

    def _on_load_error(self, msg: str):
        self.loading_lbl.setText(f"Erreur de chargement : {msg}")
        self.table.show()

    def _on_search(self, text: str):
        """Filtre le tableau en temps réel selon le texte saisi."""
        q = text.strip().lower()
        if not q:
            self._populate_table(self._clients)
            return
        filtered = []
        now = datetime.now(timezone.utc).timestamp()
        _forfait_labels = {"monthly": "mensuel", "annual": "annuel", "lifetime": "à vie"}
        for c in self._clients:
            email     = c.get("email", "").lower()
            plan      = c.get("plan", "").lower()
            forfait   = _forfait_labels.get(c.get("plan_type", ""), "")
            source    = "stripe" if c.get("stripe_customer_id") else "manuel"
            expiry    = c.get("expiry_utc", 0)
            days_left = int((expiry - now) / 86400) if expiry else -1
            if days_left > 30:
                statut = "actif"
            elif days_left >= 0:
                statut = f"expire {days_left}j"
            else:
                statut = "expiré"
            # Le numero de serie est cherchable tel qu'il est imprime sous le
            # boitier ET sans ses tirets : un retour Amazon arrive avec le
            # boitier en main, pas avec l'email du client.
            serial   = (c.get("boitier_serial", "") or "").lower()
            boitier  = f"{serial} {serial.replace('-', '')} boitier boîtier" if serial else ""
            haystack = f"{email} {plan} {forfait} {source} {statut} {boitier}"
            if q in haystack:
                filtered.append(c)
        self._populate_table(filtered)

    def _populate_table(self, clients: list):
        self._filtered_clients = clients
        now = datetime.now(timezone.utc).timestamp()
        self.table.setRowCount(len(clients))

        _forfait_labels = {
            "monthly":  "Mensuel",
            "annual":   "Annuel",
            "lifetime": "À vie",
        }

        for row, c in enumerate(clients):
            email       = c.get("email", "?")
            plan        = c.get("plan", "?")
            forfait     = _forfait_labels.get(c.get("plan_type", ""), "-")
            is_stripe   = bool(c.get("stripe_customer_id", ""))
            # Une licence venue d'un boitier n'est ni Stripe ni "manuelle" :
            # sans ce cas, elle s'affichait "✏️ Manuel" et rien ne signalait
            # qu'un retour produit devait la reprendre.
            serial      = c.get("boitier_serial", "")
            if serial and is_stripe:
                source_str = "🟣📦 Stripe + boîtier"
            elif serial:
                source_str = f"📦 {serial}"
            elif is_stripe:
                source_str = "🟣 Stripe"
            else:
                source_str = "✏️ Manuel"
            expiry      = c.get("expiry_utc", 0)
            machines    = c.get("machines", [])

            exp_str   = _fmt_date(expiry) if expiry else "?"
            mach_str  = f"{len(machines)}/2"
            days_left = int((expiry - now) / 86400) if expiry else -1

            if days_left > 30:
                statut_str   = f"Actif ({days_left}j)"
                statut_color = GREEN
            elif days_left >= 0:
                statut_str   = f"Expire dans {days_left}j"
                statut_color = ORANGE
            else:
                statut_str   = "EXPIRÉ"
                statut_color = RED

            items = [
                QTableWidgetItem(email),
                QTableWidgetItem(plan),
                QTableWidgetItem(forfait),
                QTableWidgetItem(source_str),
                QTableWidgetItem(exp_str),
                QTableWidgetItem(statut_str),
                QTableWidgetItem(mach_str),
            ]
            for col, item in enumerate(items):
                item.setTextAlignment(Qt.AlignVCenter | Qt.AlignLeft)
                if col == 5:
                    item.setForeground(QColor(statut_color))
                if col == 3:
                    item.setForeground(QColor(
                        ACCENT if serial else ("#635bff" if is_stripe else "#888888")))
                self.table.setItem(row, col, item)

        self.table.resizeRowsToContents()

        # Compteur filtré / total
        total = len(self._clients)
        shown = len(clients)
        if shown == total:
            self.count_lbl.setText(f"{total} compte(s)")
        else:
            self.count_lbl.setText(f"{shown} / {total} compte(s)")

    # ------------------------------------------------------------------

    def _on_stripe_open(self):
        """Ouvre la fiche client dans Stripe Dashboard."""
        client = self._get_selected_client()
        if not client:
            return
        customer_id = client.get("stripe_customer_id", "")
        if customer_id:
            import webbrowser
            webbrowser.open(f"https://dashboard.stripe.com/customers/{customer_id}")

    def _on_cancel_subscription(self):
        """Annule l'abonnement Stripe du client sélectionné."""
        client = self._get_selected_client()
        if not client:
            return
        sub_id = client.get("stripe_subscription_id", "")
        email  = client.get("email", "?")
        if not sub_id:
            QMessageBox.information(self, "Annulation", "Ce client n'a pas d'abonnement Stripe actif.")
            return

        confirm = QMessageBox.question(
            self, "Confirmer l'annulation",
            f"Annuler l'abonnement Stripe de :\n{email}\n\n"
            "L'abonnement sera résilié en fin de période en cours.\n"
            "La licence sera révoquée automatiquement par le webhook.",
            QMessageBox.Yes | QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return

        try:
            import urllib.request, urllib.error, json as _json
            # Annulation côté serveur : la Cloud Function utilise la clé Stripe
            # du compte MyStrow. Aucune clé Stripe n'est embarquée dans l'app.
            url = "https://us-central1-mystrow-907be.cloudfunctions.net/admin_cancel_subscription"
            req = urllib.request.Request(
                url,
                data=_json.dumps({"subscription_id": sub_id}).encode(),
                method="POST",
                headers={"Authorization": f"Bearer {self._token()}",
                         "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                result = _json.loads(resp.read().decode())

            if result.get("cancel_at_period_end"):
                QMessageBox.information(self, "Abonnement annulé",
                    f"L'abonnement de {email} sera résilié en fin de période.\n"
                    "La licence sera révoquée automatiquement.")
                self._load_clients()
            else:
                QMessageBox.warning(self, "Attention", result.get("error") or "Réponse inattendue.")

        except urllib.error.HTTPError as e:
            try:
                msg = _json.loads(e.read().decode()).get("error", str(e))
            except Exception:
                msg = str(e)
            QMessageBox.critical(self, "Erreur", msg)
        except Exception as e:
            QMessageBox.critical(self, "Erreur", str(e))

    def _on_boitier_return(self):
        """Retour d'un boîtier : reprend l'année de licence qu'il portait.

        Un boîtier renvoyé (retour Amazon, rétractation) est remboursé : le
        client ne doit pas garder les 12 mois qui venaient avec. On remet la
        licence exactement dans l'état d'avant l'activation - d'où les champs
        `boitier_prev_*` posés par la Cloud Function.

        Le code, lui, n'est PAS remis au stock : le client l'a vu. Il passe à
        `revoked` et le boîtier repart avec une carte neuve.
        """
        client = self._get_selected_client()
        if not client:
            return
        serial = client.get("boitier_serial", "")
        code   = client.get("boitier_code", "")
        email  = client.get("email", "?")
        uid    = client.get("_uid") or client.get("uid", "")
        if not serial:
            QMessageBox.information(self, "Retour boîtier",
                                    "Cette licence ne vient pas d'un boîtier.")
            return

        prev_exp  = float(client.get("boitier_prev_expiry_utc", 0) or 0)
        prev_plan = client.get("boitier_prev_plan", "") or ""
        prev_type = client.get("boitier_prev_plan_type", "") or ""
        now       = datetime.now(timezone.utc).timestamp()

        # Activation anterieure au suivi de l'etat precedent : on retire la
        # duree offerte au lieu de restaurer, et on le dit clairement.
        approx = "boitier_prev_expiry_utc" not in client
        if approx:
            prev_exp = max(0.0, float(client.get("expiry_utc", 0) or 0) - 366 * 86400)

        if prev_exp > now:
            new_plan = prev_plan or "license"
            apres    = f"licence rétablie jusqu'au {_fmt_date(prev_exp)}"
        else:
            new_plan = "expired"
            apres    = "licence expirée (elle l'était déjà avant l'activation)"

        confirm = QMessageBox.question(
            self, "Confirmer le retour",
            f"Reprendre l'année de licence du boîtier :\n\n"
            f"Client   : {email}\n"
            f"Boîtier  : {serial}\n"
            f"Code     : {code or '?'}\n\n"
            f"Après l'opération : {apres}.\n"
            f"Le code passe à « révoqué » - il ne pourra plus servir.\n"
            f"Le boîtier devra repartir avec une carte neuve."
            + ("\n\n⚠ Activation antérieure au suivi de l'état précédent :\n"
               "la date restaurée est une soustraction de 12 mois, à vérifier."
               if approx else ""),
            QMessageBox.Yes | QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return

        try:
            # 0. Abonne Stripe dont les prelevements avaient ete repousses a
            #    la fin de l'annee boitier : on lui rend son echeance d'avant.
            #    Sans ca, il ne paierait plus rien jusqu'a cette date.
            if client.get("boitier_stripe_sub"):
                import urllib.request, json as _json
                req = urllib.request.Request(
                    "https://us-central1-mystrow-907be.cloudfunctions.net/admin_boitier_retablir_abo",
                    data=_json.dumps({"uid": uid}).encode(), method="POST",
                    headers={"Authorization": f"Bearer {self._token()}",
                             "Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    if not _json.loads(resp.read().decode()).get("ok"):
                        raise RuntimeError("Abonnement Stripe non rétabli : retour annulé.")

            # 1. La licence revient a son etat d'avant. Les champs boitier_*
            #    sont listes dans le masque mais absents du corps : Firestore
            #    les supprime, la ligne ne portera donc plus le marqueur 📦.
            fields = {
                "expiry_utc": {"doubleValue": prev_exp},
                "plan":       {"stringValue": new_plan},
            }
            mask = ["expiry_utc", "plan",
                    "boitier_until_utc", "boitier_serial", "boitier_code",
                    "boitier_utc", "boitier_prev_expiry_utc",
                    "boitier_prev_plan", "boitier_prev_plan_type",
                    "boitier_stripe_sub", "boitier_stripe_prev_end",
                    "boitier_stripe_until"]
            if prev_type:
                fields["plan_type"] = {"stringValue": prev_type}
                mask.append("plan_type")
            _patch_firestore(f"licenses/{uid}", fields, self._token(), mask=mask)

            # 2. /boitiers et /activation_codes n'ont aucune regle Firestore :
            #    elles sont refusees au jeton client, y compris admin. On passe
            #    donc par le jeton de compte de service, qui ne traverse pas
            #    les regles - comme le fait la Cloud Function.
            sa_token = _get_service_account_token()
            _patch_firestore(f"boitiers/{serial}", {
                "returned_utc":   {"doubleValue": now},
                "returned_email": {"stringValue": email},
                "activated_uid":  {"stringValue": ""},
            }, sa_token, mask=["returned_utc", "returned_email", "activated_uid"])

            if code:
                _patch_firestore(f"activation_codes/{code}", {
                    "status":       {"stringValue": "revoked"},
                    "revoked_utc":  {"doubleValue": now},
                    "revoked_email": {"stringValue": email},
                }, sa_token, mask=["status", "revoked_utc", "revoked_email"])

            QMessageBox.information(
                self, "Retour enregistré",
                f"Boîtier {serial} repris.\n{apres.capitalize()}.\n"
                f"Code {code or '?'} révoqué.")
            self._load_clients()

        except Exception as e:
            QMessageBox.critical(self, "Erreur", str(e))

    def _on_new_client(self):
        dlg = CreateClientDialog(self._token(), self)
        dlg.client_created.connect(self._load_clients)
        dlg.exec()

    def _on_cell_double_clicked(self, row: int, col: int):
        COL_EXPIRY = 4
        client = self._filtered_clients[row] if 0 <= row < len(self._filtered_clients) else None
        if client is None:
            return
        if col == COL_EXPIRY:
            dlg = RenewDialog(client, self._token(), self)
            dlg.renewed.connect(self._load_clients)
            dlg.exec()

    def _on_renew(self):
        client = self._get_selected_client()
        if client is None:
            return
        dlg = RenewDialog(client, self._token(), self)
        dlg.renewed.connect(self._load_clients)
        dlg.exec()

    def _on_reset_pwd(self):
        client = self._get_selected_client()
        if client is None:
            return
        email = client.get("email", "")
        if not email:
            QMessageBox.warning(self, "Erreur", "Email introuvable pour ce client.")
            return
        confirm = QMessageBox.question(
            self, "Renvoyer le mot de passe",
            f"Envoyer un email de réinitialisation à :\n{email} ?",
            QMessageBox.Yes | QMessageBox.No
        )
        if confirm != QMessageBox.Yes:
            return
        self.btn_reset_pwd.setEnabled(False)
        self.btn_reset_pwd.setText("Envoi…")
        import firebase_client as fc
        _run_async(
            self, fc.send_password_reset, email,
            on_success=lambda _: self._on_reset_pwd_ok(email),
            on_error=self._on_reset_pwd_err,
        )

    def _on_reset_pwd_ok(self, email: str):
        self.btn_reset_pwd.setEnabled(True)
        self.btn_reset_pwd.setText("Renvoyer MDP")
        QMessageBox.information(self, "Email envoyé",
                                f"Email de réinitialisation envoyé à :\n{email}")

    def _on_reset_pwd_err(self, msg: str):
        self.btn_reset_pwd.setEnabled(True)
        self.btn_reset_pwd.setText("Renvoyer MDP")
        QMessageBox.critical(self, "Erreur envoi", msg)

    def _on_force_pwd(self):
        client = self._get_selected_client()
        if client is None:
            return
        uid   = client.get("_uid", "")
        email = client.get("email", "")
        if not uid:
            QMessageBox.warning(self, "Erreur", "UID introuvable pour ce client.")
            return

        from PySide6.QtWidgets import QDialog, QVBoxLayout, QLineEdit, QLabel, QDialogButtonBox
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Forcer le mot de passe - {email}")
        dlg.setFixedWidth(360)
        dlg.setStyleSheet("background:#1a1a1a; color:#cccccc;")
        lay = QVBoxLayout(dlg)
        lay.setSpacing(10)
        lay.addWidget(QLabel(f"Nouveau mot de passe pour :\n{email}"))
        inp = QLineEdit()
        inp.setEchoMode(QLineEdit.Password)
        inp.setPlaceholderText("6 caractères minimum")
        inp.setFixedHeight(34)
        inp.setStyleSheet("background:#2a2a2a; color:white; border:1px solid #444; border-radius:4px; padding:0 8px;")
        lay.addWidget(inp)
        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.button(QDialogButtonBox.Ok).setText("Appliquer")
        btns.button(QDialogButtonBox.Cancel).setText("Annuler")
        btns.setStyleSheet("QPushButton { background:#2a2a2a; color:#ccc; border:1px solid #444; border-radius:4px; padding:6px 16px; } QPushButton:hover { background:#333; color:white; }")
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        lay.addWidget(btns)

        if dlg.exec() != QDialog.Accepted:
            return
        new_pwd = inp.text().strip()
        if len(new_pwd) < 6:
            QMessageBox.warning(self, "Mot de passe trop court", "6 caractères minimum.")
            return

        self.btn_force_pwd.setEnabled(False)
        self.btn_force_pwd.setText("Envoi…")
        _run_async(
            self, _set_auth_password, uid, new_pwd,
            on_success=lambda _: self._on_force_pwd_ok(email, new_pwd),
            on_error=self._on_force_pwd_err,
        )

    def _on_force_pwd_ok(self, email: str, pwd: str):
        self.btn_force_pwd.setEnabled(True)
        self.btn_force_pwd.setText("Forcer MDP")
        QMessageBox.information(self, "Mot de passe modifié",
                                f"Nouveau mot de passe appliqué pour :\n{email}\n\n"
                                f"Transmets-le au client de façon sécurisée.")

    def _on_force_pwd_err(self, msg: str):
        self.btn_force_pwd.setEnabled(True)
        self.btn_force_pwd.setText("Forcer MDP")
        QMessageBox.critical(self, "Erreur", msg)

    def _on_machines(self):
        client = self._get_selected_client()
        if client is None:
            return
        dlg = MachinesDialog(client, self._token(), self)
        dlg.revoked.connect(self._load_clients)
        dlg.exec()

    def _on_delete(self):
        client = self._get_selected_client()
        if client is None:
            return
        email    = client.get("email", "?")
        uid      = client.get("_uid", "")
        has_sdk  = _init_firebase_admin()
        auth_msg = "Le compte Auth Firebase sera également supprimé." if has_sdk else (
            "⚠️ service_account.json absent - le compte Auth Firebase devra être "
            "supprimé manuellement depuis la console Firebase."
        )
        reply = QMessageBox.warning(
            self, "Supprimer le client",
            f"Supprimer définitivement <b>{email}</b> ?<br><br>{auth_msg}",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if reply != QMessageBox.Yes:
            return
        self.btn_delete.setEnabled(False)
        _run_async(
            self, self._do_delete, uid,
            on_success=lambda _: self._on_deleted(email, uid),
            on_error=self._on_delete_error,
        )

    def _do_delete(self, uid: str):
        """Supprime le doc Firestore puis le compte Auth (si SDK disponible)."""
        _delete_firestore_doc(f"licenses/{uid}", self._token())
        if _init_firebase_admin():
            _delete_auth_user(uid)

    def _on_deleted(self, email: str, uid: str):
        self._load_clients()
        QMessageBox.information(
            self, "Compte supprimé",
            f"{email} a été supprimé (licence + compte Auth)."
        )

    def _on_delete_error(self, msg: str):
        self.btn_delete.setEnabled(True)
        QMessageBox.critical(self, "Erreur suppression", msg)

    # ── Fixtures panel ─────────────────────────────────────────────────────────

    def _load_fixtures(self):
        self._fix_loading.show()
        self._fix_table.hide()
        self._fixtures_loaded = False
        _run_async(
            self, _query_all_fixtures, self._token(),
            on_success=self._on_fixtures_loaded,
            on_error=self._on_fixtures_load_error,
        )

    def _on_fixtures_loaded(self, fixtures: list):
        fixtures.sort(key=lambda f: f.get("name", "").lower())
        self._all_fixtures = fixtures
        self._fixtures_loaded = True
        self._fix_sort_col = 0
        self._fix_sort_asc = True
        self._fix_search.clear()
        self._populate_fixtures(fixtures)
        self._fix_loading.hide()
        self._fix_table.show()

    def _on_fixtures_load_error(self, msg: str):
        self._fix_loading.setText(f"Erreur : {msg}")
        self._fix_table.show()

    def _on_fix_search(self, text: str):
        q = text.strip().lower()
        if not q:
            self._populate_fixtures(self._all_fixtures)
            return
        filtered = [
            f for f in self._all_fixtures
            if q in f.get("name", "").lower()
            or q in f.get("manufacturer", "").lower()
            or q in f.get("fixture_type", "").lower()
            or q in f.get("source", "").lower()
        ]
        self._populate_fixtures(filtered)

    def _populate_fixtures(self, fixtures: list):
        self._filtered_fixtures = fixtures
        self._fix_table.setRowCount(0)
        for fx in fixtures:
            row = self._fix_table.rowCount()
            self._fix_table.insertRow(row)
            modes = fx.get("modes", [])
            if isinstance(modes, list):
                modes_str = str(len(modes))
            else:
                modes_str = "?"
            cells = [
                fx.get("name", ""),
                fx.get("manufacturer", ""),
                fx.get("fixture_type", ""),
                modes_str,
                fx.get("source", ""),
                fx.get("uuid", fx.get("_doc_id", "")),
            ]
            for col, val in enumerate(cells):
                item = QTableWidgetItem(str(val))
                self._fix_table.setItem(row, col, item)
        total = len(fixtures)
        self._fix_count_lbl.setText(f"{total} fixture{'s' if total != 1 else ''}")
        self._btn_del_fix.setEnabled(False)

    def _on_fix_selection_changed(self):
        has_sel = self._fix_table.currentRow() >= 0
        self._btn_del_fix.setEnabled(has_sel)
        self._btn_edit_fix.setEnabled(has_sel)

    def _on_sort_column(self, col: int):
        if self._fix_sort_col == col:
            self._fix_sort_asc = not self._fix_sort_asc
        else:
            self._fix_sort_col = col
            self._fix_sort_asc = True
        _keys = ["name", "manufacturer", "fixture_type", None, "source", "uuid"]

        def _sort_key(fx):
            if col == 3:  # nb modes
                return len(fx.get("modes", []) or [])
            k = _keys[col] if col < len(_keys) else None
            return (fx.get(k, "") or "").lower() if k else ""

        self._all_fixtures.sort(key=_sort_key, reverse=not self._fix_sort_asc)
        self._on_fix_search(self._fix_search.text())

    def _on_fixture_double_clicked(self, row: int, col: int):
        self._on_edit_fixture()

    def _on_edit_fixture(self):
        row = self._fix_table.currentRow()
        if row < 0 or row >= len(self._filtered_fixtures):
            return
        fx = self._filtered_fixtures[row]
        dlg = _FixtureEditDialog(self, fixture=dict(fx))
        if dlg.exec() == QDialog.Accepted:
            result = dlg.get_result()
            if result:
                self._upload_fixture(result)

    def _on_add_fixture(self):
        draft = self._load_fixture_draft()
        if draft:
            rep = QMessageBox.question(
                self, "Brouillon retrouvé",
                f"La fixture « {draft.get('name', '?')} » n'a jamais été confirmée "
                "par le serveur lors de la dernière tentative.\n\n"
                "Reprendre ce brouillon ?",
                QMessageBox.Yes | QMessageBox.No,
            )
            if rep == QMessageBox.Yes:
                dlg = _FixtureEditDialog(self, fixture=draft)
            else:
                self._clear_fixture_draft()
                dlg = _FixtureEditDialog(self)
        else:
            dlg = _FixtureEditDialog(self)
        if dlg.exec() == QDialog.Accepted:
            result = dlg.get_result()
            if result:
                self._upload_fixture(result)

    def _on_import_footprint(self):
        from admin_pack_editor import _FootprintImportDialog
        dlg = _FootprintImportDialog(self)
        if dlg.exec() == QDialog.Accepted:
            fx = dlg.result_fixture()
            profile = fx.get("profile", [])
            # Convertir au format attendu par _upload_fixture (modes)
            fixture_data = {
                "name":         fx.get("name", "Fixture importée"),
                "manufacturer": fx.get("manufacturer", ""),
                "fixture_type": fx.get("fixture_type", "Moving Head"),
                "group":        fx.get("group", "face"),
                "source":       "footprint-ia",
                "uuid":         "",
                "modes": [{
                    "name":           "Mode 1",
                    "channelCount":   len(profile),
                    "profile":        profile,
                    "default_values": [0] * len(profile),
                }],
            }
            self._upload_fixture(fixture_data)

    # ── Brouillon local (anti-perte de réglages) ─────────────────────────────

    def _save_fixture_draft(self, fixture_data: dict):
        try:
            with open(FIXTURE_DRAFT, "w", encoding="utf-8") as f:
                json.dump(fixture_data, f, ensure_ascii=False, indent=1)
        except Exception:
            pass   # le brouillon est un filet de sécurité, jamais un bloquant

    def _load_fixture_draft(self) -> dict | None:
        try:
            with open(FIXTURE_DRAFT, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) and data.get("name") else None
        except Exception:
            return None

    def _clear_fixture_draft(self):
        try:
            os.remove(FIXTURE_DRAFT)
        except Exception:
            pass

    def _upload_fixture(self, fixture_data: dict):
        self._pending_fixture_name = fixture_data.get("name", "")
        # Conservé en mémoire ET sur disque : en cas d'échec réseau, l'utilisateur
        # récupère sa saisie au lieu de tout ressaisir.
        self._pending_fixture_data = dict(fixture_data)
        self._save_fixture_draft(fixture_data)
        _run_async(
            self, _do_upload_fixture_async, fixture_data, self._token(), self._refresh_token,
            on_success=self._on_fixture_saved,
            on_error=self._on_fixture_save_error,
        )

    def _on_fixture_saved(self, new_token: str):
        if new_token and new_token != self._id_token:
            self._id_token = new_token  # token rafraîchi silencieusement
        self._clear_fixture_draft()
        self._pending_fixture_data = None
        self._load_fixtures()
        QMessageBox.information(self, "Fixture enregistrée",
                                f"« {self._pending_fixture_name} » a été sauvegardée.")

    def _on_fixture_save_error(self, msg: str):
        data = getattr(self, "_pending_fixture_data", None)
        if not data:
            QMessageBox.critical(self, "Erreur sauvegarde", msg)
            return

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Critical)
        box.setWindowTitle("Erreur sauvegarde")
        box.setText(f"« {self._pending_fixture_name} » n'a pas pu être enregistrée.")
        box.setInformativeText(
            f"{msg}\n\nVos réglages sont conservés : vous pouvez réessayer ou "
            "rouvrir l'éditeur pour les modifier."
        )
        btn_retry = box.addButton("Réessayer", QMessageBox.AcceptRole)
        btn_edit  = box.addButton("Rouvrir l'éditeur", QMessageBox.ActionRole)
        box.addButton("Plus tard", QMessageBox.RejectRole)
        box.exec()
        clicked = box.clickedButton()

        if clicked is btn_retry:
            self._upload_fixture(dict(data))
        elif clicked is btn_edit:
            dlg = _FixtureEditDialog(self, fixture=dict(data))
            if dlg.exec() == QDialog.Accepted:
                result = dlg.get_result()
                if result:
                    self._upload_fixture(result)
        # « Plus tard » : le brouillon reste sur disque, proposé au prochain
        # clic sur « Ajouter une fixture ».

    def _on_delete_fixture(self):
        row = self._fix_table.currentRow()
        if row < 0 or row >= len(self._filtered_fixtures):
            return
        fx = self._filtered_fixtures[row]
        name = fx.get("name", "?")
        doc_id = fx.get("_doc_id", "")
        if not doc_id:
            QMessageBox.warning(self, "Erreur", "ID de document introuvable - suppression impossible.")
            return
        rep = QMessageBox.question(
            self, "Supprimer la fixture",
            f"Supprimer « {name} » de Firestore ?\nCette action est irréversible.",
            QMessageBox.Yes | QMessageBox.No,
        )
        if rep != QMessageBox.Yes:
            return
        self._btn_del_fix.setEnabled(False)
        _run_async(
            self, _delete_fixture_doc, doc_id, self._token(),
            on_success=lambda _: self._on_fixture_deleted(name),
            on_error=self._on_fixture_delete_error,
        )

    def _on_fixture_deleted(self, name: str):
        self._load_fixtures()
        QMessageBox.information(self, "Fixture supprimée", f"« {name} » a été supprimée de Firestore.")

    def _on_fixture_delete_error(self, msg: str):
        self._btn_del_fix.setEnabled(True)
        QMessageBox.critical(self, "Erreur suppression", msg)

    def _on_publish_as_pack(self):
        if not self._all_fixtures:
            QMessageBox.warning(self, "Aucune fixture",
                                "Chargez d'abord les fixtures depuis Firestore (onglet Fixtures).")
            return
        pack_fixtures = _gdtf_to_pack_fixtures(self._all_fixtures)
        if not pack_fixtures:
            QMessageBox.warning(self, "Aucune fixture convertible",
                                "Impossible de convertir les fixtures : vérifiez qu'elles ont des modes/canaux définis.")
            return
        dlg = PublishPackDialog(len(pack_fixtures), self)
        if dlg.exec() != QDialog.Accepted:
            return
        meta = dlg.get_result()
        if not meta:
            return
        pack_id = meta["id"]
        pack_data = {
            "name":        meta["name"],
            "description": meta["description"],
            "fixtures":    pack_fixtures,
        }
        _run_async(
            self, _publish_pack_async, pack_id, pack_data, self._token(),
            on_success=lambda _: QMessageBox.information(
                self, "Pack publié",
                f"Pack « {meta['name']} » publié avec succès ({len(pack_fixtures)} fixtures).\n"
                f"Les utilisateurs MyStrow verront la mise à jour dès leur prochaine ouverture "
                f"de l'éditeur de fixtures."
            ),
            on_error=lambda msg: QMessageBox.critical(self, "Erreur publication", msg),
        )

    # ── General ────────────────────────────────────────────────────────────────

    def _on_restart(self):
        import subprocess
        from PySide6.QtWidgets import QApplication
        subprocess.Popen([sys.executable] + sys.argv)
        QApplication.quit()

    def _on_logout(self):
        _clear_admin_cache()
        self.close()
        _show_login_then_panel()

    def _on_release(self):
        dlg = ReleaseDialog(self)
        dlg.exec()

    def _on_gdtf_enrich(self):
        dlg = OflSyncDialog(self, id_token=self._token())
        dlg.exec()

    def _on_gdtf_upload(self):
        dlg = GdtfUploadDialog(self, id_token=self._token())
        dlg.exec()

    def _browse_backup_dest(self):
        folder = QFileDialog.getExistingDirectory(
            self, "Choisir le dossier de destination du backup",
            self._backup_dest_edit.text() or str(Path.home() / "Desktop"),
        )
        if folder:
            self._backup_dest_edit.setText(folder)

    def _on_backup(self):
        """Lance la sauvegarde du projet en .zip dans le dossier choisi."""
        if not _RELEASE_OK:
            QMessageBox.warning(self, "Backup", "release.py introuvable - impossible de localiser le dossier projet.")
            return

        src  = _RELEASE_DIR
        dest = Path.home() / "Desktop"

        # Dossier personnalisé saisi dans le champ
        custom = self._backup_dest_edit.text().strip()
        extra  = Path(custom) if custom else None
        if extra and not extra.exists():
            QMessageBox.warning(self, "Backup", f"Dossier de destination introuvable :\n{extra}")
            return

        dest_info = f"\nBureau : {dest}"
        if extra:
            dest_info += f"\n+ Copie dans : {extra}"

        reply = QMessageBox.question(
            self, "Backup projet",
            f"Sauvegarder le projet en .zip ?\n\nSource : {src}{dest_info}",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return

        self.btn_backup.setEnabled(False)
        self.btn_backup.setText("⏳  Backup…")

        self._backup_thread = QThread(self)
        self._backup_worker = BackupWorker(src, dest, extra)
        self._backup_worker.moveToThread(self._backup_thread)
        self._backup_thread.started.connect(self._backup_worker.run)
        self._backup_worker.progress.connect(lambda msg: self.status_lbl.setText(msg))
        self._backup_worker.finished.connect(self._on_backup_done)
        self._backup_worker.finished.connect(self._backup_thread.quit)
        self._backup_thread.finished.connect(self._backup_thread.deleteLater)
        self._backup_thread.start()

    def _on_backup_done(self, success: bool, msg: str):
        self.btn_backup.setEnabled(True)
        self.btn_backup.setText("💾  Backup…")
        self.status_lbl.setText(f"Connecté : {self._admin_email}")
        if success:
            QMessageBox.information(self, "Backup terminé", msg)
        else:
            QMessageBox.critical(self, "Erreur backup", msg)


# ---------------------------------------------------------------
# Site Web Worker
# ---------------------------------------------------------------

class SiteWorker(QObject):
    """Exécute les commandes git du site dans un QThread séparé."""
    log      = Signal(str)
    finished = Signal(bool, str)

    def __init__(self, site_dir: str, message: str, action: str, parent=None):
        super().__init__(parent)
        self._dir     = site_dir
        self._message = message
        self._action  = action   # "status" | "push"

    def _run(self, *args):
        r = subprocess.run(
            list(args), cwd=self._dir,
            capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
        out = (r.stdout or "").strip()
        err = (r.stderr or "").strip()
        if out:
            self.log.emit(out)
        if err:
            self.log.emit(err)
        return r.returncode

    def run(self):
        try:
            if self._action == "status":
                self.log.emit("── git status ──────────────────────")
                self._run("git", "status")
                self.log.emit("\n── Fichiers modifiés (diff --stat) ──")
                self._run("git", "diff", "--stat")
                self.finished.emit(True, "")
            elif self._action == "push":
                self.log.emit("── git add . ───────────────────────")
                rc = self._run("git", "add", ".")
                if rc != 0:
                    self.finished.emit(False, "git add a échoué.")
                    return
                self.log.emit(f"\n── git commit : {self._message!r} ──")
                rc = self._run("git", "commit", "-m", self._message)
                if rc != 0:
                    self.log.emit("(Rien à committer ou commit échoué)")
                self.log.emit("\n── git push ────────────────────────")
                rc = self._run("git", "push", "-u", "origin", "main")
                if rc != 0:
                    self.finished.emit(False, "git push a échoué. Voir le log.")
                    return
                self.finished.emit(True, "Site pushé avec succès !")
        except Exception as e:
            self.finished.emit(False, str(e))


# ---------------------------------------------------------------
# Release Worker & Dialog
# ---------------------------------------------------------------

class ReleaseWorker(QObject):
    """Exécute le pipeline de release dans un QThread séparé."""
    log      = Signal(str)
    progress = Signal(int)    # 0-100
    step     = Signal(str)    # libellé étape courante
    finished = Signal(bool, str)

    def __init__(self, version: str, action: str, parent=None):
        super().__init__(parent)
        self._version = version
        self._action  = action   # "local" | "github" | "both"
        self._m: dict = {}
        # Avertissements de fin : ce qui a échoué SANS faire échouer la release.
        # Sans eux, le suivi CI pouvait abandonner et l'annonce Discord ne
        # jamais partir, pendant que la fenêtre concluait « terminée avec
        # succès » - le décalage Discord 3.1.81 → 3.1.83 a duré deux versions
        # et sept jours avant d'être remarqué à l'œil.
        self._warnings: list = []
        self._discord_done   = False

    def _p(self, msg: str):
        self.log.emit(msg)

    def _warn(self, msg: str):
        """Signale un raté non bloquant, à la fois dans le log et à la fin.

        Le log défile pendant plusieurs minutes de build : une ligne isolée y
        passe inaperçue. Le même texte est donc repris dans le message final,
        seul endroit que l'on regarde à coup sûr.
        """
        self._warnings.append(msg)
        self._p(f"⚠️  {msg}")

    def _prog(self, pct: int):
        self.progress.emit(pct)

    def _step(self, label: str):
        self.step.emit(label)

    def _run_cmd(self, cmd: str, allow_fail: bool = False, cwd=None) -> int:
        self._p(f">>> {cmd}")
        proc = subprocess.Popen(
            cmd, shell=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            cwd=str(cwd or _RELEASE_DIR),
        )
        for line in iter(proc.stdout.readline, ""):
            stripped = line.rstrip()
            if stripped:
                self._p(stripped)
        proc.wait()
        if proc.returncode != 0 and not allow_fail:
            raise RuntimeError(f"Commande échouée (code {proc.returncode}) : {cmd}")
        return proc.returncode

    def run(self):
        try:
            v = self._version
            a = self._action
            self._p(f"=== RELEASE MYSTROW v{v} ===\n")

            # Jalons de progression selon l'action
            if a == "local":
                self._m = {
                    "ver": 5, "clean": 8, "pyinst": 65,
                    "sig": 68, "inno": 92, "copy": 100,
                }
            elif a == "github":
                self._m = {
                    "ver": 5, "git_add": 15, "git_commit": 25,
                    "git_tag": 30, "git_push1": 55, "git_push2": 70,
                    "ci_start": 70, "ci_done": 100,
                }
            else:  # both
                self._m = {
                    "ver": 2, "clean": 4, "pyinst": 42,
                    "sig": 44, "inno": 56, "copy": 58,
                    "git_add": 63, "git_commit": 68, "git_tag": 71,
                    "git_push1": 80, "git_push2": 87,
                    "ci_start": 87, "ci_done": 100,
                }

            self._step("Mise à jour des versions...")
            self._p("Mise à jour des fichiers de version...")
            update_version(v)
            self._p(f"  core.py + maestro.iss → v{v}\n")
            self._prog(self._m["ver"])

            if a in ("local", "both"):
                self._build_local(v)

            if a in ("github", "both"):
                self._push_github(v)
                self._watch_actions(v)
                if not self._discord_done:
                    self._warn("Discord n'a PAS été mis à jour - le canal "
                               "annonce encore la version précédente.\n"
                               "    Rattrapage : bouton « Mettre Discord à jour » "
                               "de l'onglet Release.")

            self._prog(100)
            # La release reste un succès - le tag est poussé, la CI a tourné.
            # Mais un « terminée avec succès » nu a laissé passer deux fois une
            # annonce Discord jamais partie : les ratés remontent ici.
            resume = f"Release v{v} terminée avec succès !"
            if self._warnings:
                resume += "\n\n⚠️  " + str(len(self._warnings)) + " point(s) à vérifier :\n"
                resume += "\n".join(f"  • {w}" for w in self._warnings)
            self.finished.emit(True, resume)
        except Exception as exc:
            self.finished.emit(False, str(exc))

    def _build_local(self, version: str):
        m = self._m
        self._p("\n========== BUILD INSTALLEUR LOCAL ==========")
        dist_exe      = _RELEASE_DIR / "dist" / "MyStrow.exe"
        installer_out = _RELEASE_DIR / "installer" / "installer_output" / "MyStrow_Setup.exe"

        # Nettoyage
        self._step("Nettoyage...")
        self._p("Nettoyage dist/ et build/...")
        for d in ("dist", "build"):
            p = _RELEASE_DIR / d
            if p.exists():
                shutil.rmtree(p)
        self._prog(m["clean"])

        # PyInstaller via .bat (contourne MINGW)
        self._step("PyInstaller (peut prendre ~2 min)...")
        self._p("\n--- PyInstaller ---")
        python_win = sys.executable.replace("/", "\\")
        base_win   = str(_RELEASE_DIR).replace("/", "\\")
        bat_path   = _RELEASE_DIR / "_build_tmp.bat"
        bat_path.write_text(
            f"@echo off\r\n"
            f"cd /d \"{base_win}\"\r\n"
            f"\"{python_win}\" -m PyInstaller "
            f"--onefile --windowed "
            f"--icon=mystrow.ico "
            f"--add-data \"logo.png;.\" "
            f"--add-data \"mystrow.ico;.\" "
            f"--hidden-import=rtmidi "
            f"--hidden-import=rtmidi._rtmidi "
            f"--collect-all rtmidi "
            f"--hidden-import=miniaudio "
            f"--name=MyStrow "
            f"--paths=\"{base_win}\" "
            f"--noconfirm main.py\r\n",
            encoding="utf-8",
        )
        bat_win = str(bat_path).replace("/", "\\")
        try:
            self._run_cmd(f'cmd.exe /c "{bat_win}"', cwd=_RELEASE_DIR)
        finally:
            bat_path.unlink(missing_ok=True)

        if not dist_exe.exists():
            raise RuntimeError("MyStrow.exe introuvable après PyInstaller.")
        self._prog(m["pyinst"])

        # Signature
        self._step("Génération .sig...")
        self._p("\nGénération du fichier .sig...")
        generate_sig_file(dist_exe)
        self._prog(m["sig"])

        # Inno Setup
        self._step("Inno Setup - packaging installeur...")
        self._p("\n--- Inno Setup ---")
        iscc_candidates = [
            Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
            Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
            Path(r"C:\Program Files (x86)\Inno Setup 5\ISCC.exe"),
        ]
        iscc = next((p for p in iscc_candidates if p.exists()), None)
        if iscc is None:
            raise RuntimeError("Inno Setup (ISCC.exe) introuvable.")
        self._run_cmd(f'"{iscc}" installer\\maestro.iss', cwd=_RELEASE_DIR)
        if not installer_out.exists():
            raise RuntimeError("MyStrow_Setup.exe introuvable après Inno Setup.")
        self._prog(m["inno"])

        # Copie Bureau
        self._step("Copie sur le Bureau...")
        desktop = Path.home() / "Desktop"
        dest    = desktop / f"MyStrow_Setup_{version}.exe"
        shutil.copy2(installer_out, dest)
        self._p(f"\nInstalleur copié sur le bureau : {dest}")
        self._prog(m["copy"])

    def _push_github(self, version: str):
        m = self._m
        self._p("\n========== PUSH GITHUB ==========")

        self._step("git add...")
        self._run_cmd("git add -A", cwd=_RELEASE_DIR)
        self._prog(m["git_add"])

        self._step("git commit...")
        self._run_cmd(f'git commit -m "Release {version}"', allow_fail=True, cwd=_RELEASE_DIR)
        self._prog(m["git_commit"])

        self._step("git tag...")
        self._run_cmd(f"git tag v{version}", cwd=_RELEASE_DIR)
        self._prog(m["git_tag"])

        self._step("git push origin main...")
        self._run_cmd("git push origin main", cwd=_RELEASE_DIR)
        self._prog(m["git_push1"])

        self._step(f"git push tag v{version}...")
        self._run_cmd(f"git push origin v{version}", cwd=_RELEASE_DIR)
        self._prog(m["git_push2"])
        self._p(f"\n=== TAG v{version} POUSSÉ ===")

    def _watch_actions(self, version: str):
        from datetime import datetime as _dt
        m        = self._m
        ci_start = m["ci_start"]
        ci_done  = m["ci_done"]

        self._step("GitHub Actions - attente démarrage...")
        self._p("\nSuivi GitHub Actions (attente démarrage)...")
        run_id = None
        for _ in range(30):
            time.sleep(2)
            data = _release_gh_api("/actions/runs?event=push&per_page=10")
            if data:
                for wr in data.get("workflow_runs", []):
                    if (wr.get("name") == "Build & Release" and
                            version in wr.get("head_commit", {}).get("message", "")):
                        run_id = wr["id"]
                        break
                if not run_id:
                    for wr in data.get("workflow_runs", []):
                        if (wr.get("name") == "Build & Release" and
                                wr.get("status") in ("queued", "in_progress")):
                            run_id = wr["id"]
                            break
            if run_id:
                break
            self._p("  ...")

        if not run_id:
            self._warn(f"Workflow GitHub introuvable après 60 s - suivi abandonné.\n"
                       f"    Suivi manuel : https://github.com/{GITHUB_REPO}/actions")
            return

        self._p(f"  Workflow : https://github.com/{GITHUB_REPO}/actions/runs/{run_id}")
        last_state: dict = {}
        ICONS   = {"queued": "⏳", "in_progress": "↻"}
        C_ICONS = {"success": "✅", "failure": "❌", "cancelled": "⚠️", "skipped": "⏭️", None: "↻"}

        while True:
            time.sleep(5)
            run_data = _release_gh_api(f"/actions/runs/{run_id}")
            if not run_data:
                continue
            status     = run_data.get("status", "")
            conclusion = run_data.get("conclusion")
            jobs_data  = _release_gh_api(f"/actions/runs/{run_id}/jobs")
            jobs       = (jobs_data or {}).get("jobs", [])
            cur_state  = {j["name"]: (j["status"], j.get("conclusion")) for j in jobs}

            if cur_state != last_state:
                done_count = sum(1 for j in jobs if j["status"] == "completed")
                total      = max(len(jobs), 1)
                ci_pct     = ci_start + int((ci_done - ci_start) * done_count / total)
                self._prog(ci_pct)
                self._step(f"GitHub Actions - {done_count}/{total} jobs terminés")
                lines = []
                for job in jobs:
                    js   = job["status"]
                    jc   = job.get("conclusion")
                    icon = C_ICONS.get(jc, "❓") if js == "completed" else ICONS.get(js, "⏳")
                    dur  = ""
                    if js == "completed" and job.get("started_at") and job.get("completed_at"):
                        t1   = _dt.fromisoformat(job["started_at"].replace("Z", "+00:00"))
                        t2   = _dt.fromisoformat(job["completed_at"].replace("Z", "+00:00"))
                        secs = int((t2 - t1).total_seconds())
                        dur  = f"  ({secs // 60}m{secs % 60:02d}s)"
                    lines.append(f"  {icon}  {job['name']}{dur}")
                self._p("\n".join(lines))
                last_state = cur_state

            if status == "completed":
                if conclusion == "success":
                    self._p(f"\n✅  Release v{version} créée !")
                    self._p(f"    https://github.com/{GITHUB_REPO}/releases/tag/v{version}")
                    self._notify_discord(version)
                else:
                    self._p(f"\n❌  Build échoué ({conclusion})")
                    self._p(f"    https://github.com/{GITHUB_REPO}/actions/runs/{run_id}")
                break

    def _notify_discord(self, version: str):
        """Met a jour le message "derniere version" du canal telechargement.

        Uniquement apres un build reussi : les liens visent releases/latest,
        qui ne contiendrait pas cette version si la CI avait echoue.

        ⚠️ Aucune sortie muette ici. Les trois échappatoires de cette fonction
        (module release absent, import raté, envoi refusé) rendaient la main
        sans un mot, et la release se terminait sur un « succès » qui ne disait
        rien du canal resté en arrière.
        """
        self._p("\n---------- DISCORD ----------")
        if not _RELEASE_OK:
            self._warn("release.py non importable - annonce Discord impossible.")
            return
        try:
            from release import notify_discord_latest
        except Exception as exc:
            self._warn(f"notify_discord_latest introuvable ({exc}) - canal inchangé.")
            return
        ok, msg = notify_discord_latest(version)
        if ok:
            self._discord_done = True
            self._p("✅  " + msg)
        else:
            self._warn(msg + "\n    Rattrapage : python tools/discord_release.py --latest")


# ---------------------------------------------------------------
# Backup helpers
# ---------------------------------------------------------------

_BACKUP_EXCLUDE = {"dist", "build", "__pycache__", ".git", ".mypy_cache", ".pytest_cache"}


_BACKUP_PREFS = Path.home() / ".mystrow_backup_prefs.json"

def _backup_dest_load() -> Path | None:
    """Charge le dossier de backup personnalisé sauvegardé."""
    try:
        import json
        data = json.loads(_BACKUP_PREFS.read_text())
        p = Path(data.get("backup_dest", ""))
        return p if p and p.exists() else None
    except Exception:
        return None

def _backup_dest_save(path_str: str):
    """Persiste le dossier de backup choisi."""
    try:
        import json
        _BACKUP_PREFS.write_text(json.dumps({"backup_dest": path_str}))
    except Exception:
        pass


def _find_google_drive() -> Path | None:
    """
    Cherche le dossier Google Drive sur Windows.
    1. Registre HKCU\\Software\\Google\\DriveFS  (Google Drive for Desktop)
    2. Scan de toutes les lettres de lecteur pour 'Mon Drive' / 'My Drive'
    3. Chemins classiques dans le dossier utilisateur
    """
    import string

    # ── 1. Registre Google Drive for Desktop ────────────────────────────────
    try:
        import winreg
        key_path = r"Software\Google\DriveFS\PerAccountPreferences"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            i = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(key, i)
                    with winreg.OpenKey(key, sub_name) as sub:
                        mount, _ = winreg.QueryValueEx(sub, "mount_point_path")
                        p = Path(mount)
                        if p.exists():
                            return p
                except OSError:
                    break
                i += 1
    except Exception:
        pass

    # ── 2. Scan de toutes les lettres de lecteur ─────────────────────────────
    for letter in string.ascii_uppercase:
        for sub in ("Mon Drive", "My Drive", ""):
            p = Path(f"{letter}:\\") / sub if sub else Path(f"{letter}:\\")
            try:
                # Vérifier que c'est bien un lecteur Google Drive (présence metadata)
                marker = Path(f"{letter}:\\") / ".metadata_never_index"
                drive_root = Path(f"{letter}:\\")
                if drive_root.exists():
                    # Google Drive for Desktop laisse souvent un dossier "Mon Drive" ou "My Drive"
                    for name in ("Mon Drive", "My Drive"):
                        candidate = drive_root / name
                        if candidate.exists() and candidate.is_dir():
                            return candidate
            except Exception:
                pass

    # ── 3. Chemins classiques utilisateur ────────────────────────────────────
    for p in [
        Path.home() / "Google Drive" / "Mon Drive",
        Path.home() / "Google Drive" / "My Drive",
        Path.home() / "Google Drive",
        Path.home() / "Mon Drive",
        Path.home() / "My Drive",
    ]:
        if p.exists() and p.is_dir():
            return p

    return None


class BackupWorker(QObject):
    finished = Signal(bool, str)   # success, message
    progress = Signal(str)         # step message

    def __init__(self, src_dir: Path, dest_dir: Path, gdrive_dir: Path | None = None):
        super().__init__()
        self._src = src_dir
        self._dest = dest_dir
        self._gdrive = gdrive_dir

    def run(self):
        try:
            ts = datetime.now().strftime("%Y-%m-%d_%H-%M")
            zip_name = f"MyStrow_Backup_{ts}.zip"
            zip_path = self._dest / zip_name

            self.progress.emit(f"Création du zip : {zip_name} …")
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                for item in self._src.rglob("*"):
                    # Exclure les dossiers inutiles
                    parts = set(item.relative_to(self._src).parts)
                    if parts & _BACKUP_EXCLUDE:
                        continue
                    if item.is_file():
                        zf.write(item, item.relative_to(self._src))

            size_mb = zip_path.stat().st_size / (1024 * 1024)
            msg = f"Backup créé : {zip_path}\n({size_mb:.1f} Mo)"

            if self._gdrive:
                self.progress.emit("Copie vers Google Drive …")
                gdrive_path = self._gdrive / zip_name
                shutil.copy2(zip_path, gdrive_path)
                msg += f"\n\nCopié dans Google Drive :\n{gdrive_path}"

            self.finished.emit(True, msg)
        except Exception as e:
            self.finished.emit(False, str(e))


class ReleaseDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Release MyStrow")
        self.setMinimumSize(720, 580)
        self._thread = None
        self._worker = None
        self._build_ui()

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 16)
        lay.setSpacing(10)

        title = QLabel("Release MyStrow")
        title.setFont(QFont("Segoe UI", 14, QFont.Bold))
        title.setStyleSheet(f"color: {ACCENT};")
        lay.addWidget(title)

        # Version
        v_lay = QHBoxLayout()
        current = get_current_version() or "?"
        v_lay.addWidget(QLabel(f"Version actuelle :  <b>{current}</b>", textFormat=Qt.RichText))
        v_lay.addSpacing(24)
        v_lay.addWidget(QLabel("Nouvelle version :"))
        self.version_edit = QLineEdit(bump_version(current) if current != "?" else "")
        self.version_edit.setFixedWidth(110)
        self.version_edit.setMinimumHeight(32)
        v_lay.addWidget(self.version_edit)
        v_lay.addStretch()
        lay.addLayout(v_lay)

        # Action
        a_lay = QHBoxLayout()
        a_lay.addWidget(QLabel("Action :"))
        self.action_combo = QComboBox()
        self.action_combo.addItem("Push GitHub", "github")
        self.action_combo.addItem("Version Install Bureau", "local")
        self.action_combo.addItem("Les 2", "both")
        self.action_combo.setMinimumWidth(340)
        a_lay.addWidget(self.action_combo)
        a_lay.addStretch()
        lay.addLayout(a_lay)

        self._mac_note = QLabel("ℹ️  Mac : uniquement buildé par GitHub CI - impossible depuis Windows.")
        self._mac_note.setStyleSheet("color: #555; font-size: 10px; padding-left: 2px;")
        self._mac_note.setVisible(False)
        lay.addWidget(self._mac_note)
        self.action_combo.currentIndexChanged.connect(self._on_action_changed)

        # Boutons
        btns = QHBoxLayout()
        self.btn_start = QPushButton("Lancer la release")
        self.btn_start.setStyleSheet(_BTN_PRIMARY)
        self.btn_start.setFixedHeight(36)
        self.btn_start.clicked.connect(self._on_start)
        btns.addWidget(self.btn_start)
        self.btn_close = QPushButton("Fermer")
        self.btn_close.setStyleSheet(_BTN_SECONDARY)
        self.btn_close.setFixedHeight(36)
        self.btn_close.clicked.connect(self.accept)
        btns.addWidget(self.btn_close)
        btns.addStretch()
        btn_gh = QPushButton("GitHub Actions →")
        btn_gh.setStyleSheet(_BTN_SECONDARY)
        btn_gh.setFixedHeight(36)
        btn_gh.setToolTip("Ouvre GitHub Actions dans le navigateur")
        btn_gh.clicked.connect(lambda: webbrowser.open(f"https://github.com/{GITHUB_REPO}/actions"))
        btns.addWidget(btn_gh)
        lay.addLayout(btns)

        # Barre de progression
        prog_lay = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedHeight(10)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setStyleSheet(f"""
            QProgressBar {{
                background: #222;
                border: none;
                border-radius: 5px;
            }}
            QProgressBar::chunk {{
                background: qlineargradient(
                    x1:0, y1:0, x2:1, y2:0,
                    stop:0 {ACCENT}, stop:1 #0088aa
                );
                border-radius: 5px;
            }}
        """)
        self.pct_label = QLabel("0 %")
        self.pct_label.setFixedWidth(38)
        self.pct_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.pct_label.setStyleSheet(f"color: {TEXT_DIM}; font-size: 10px;")
        prog_lay.addWidget(self.progress_bar)
        prog_lay.addSpacing(6)
        prog_lay.addWidget(self.pct_label)
        lay.addLayout(prog_lay)

        # Étape courante
        self.step_label = QLabel("")
        self.step_label.setFont(QFont("Segoe UI", 9))
        self.step_label.setStyleSheet(f"color: {TEXT_DIM};")
        lay.addWidget(self.step_label)

        # Log
        self.log_edit = QTextEdit()
        self.log_edit.setReadOnly(True)
        self.log_edit.setFont(QFont("Consolas", 9))
        self.log_edit.setStyleSheet(
            "QTextEdit {"
            f"  background: #0d0d0d; color: #cccccc;"
            f"  border: 1px solid #333; border-radius: 4px;"
            "}"
        )
        lay.addWidget(self.log_edit)

    def _on_action_changed(self, index):
        action = self.action_combo.itemData(index)
        self._mac_note.setVisible(action == "local")

    def _on_start(self):
        version = self.version_edit.text().strip()
        if not version:
            QMessageBox.warning(self, "Version manquante", "Veuillez saisir un numéro de version.")
            return
        action = self.action_combo.currentData()
        self.btn_start.setEnabled(False)
        self.btn_start.setText("En cours…")
        self.log_edit.clear()
        self.progress_bar.setValue(0)
        self.pct_label.setText("0 %")
        self.step_label.setText("")

        self._thread = QThread(self)
        self._worker = ReleaseWorker(version, action)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.log.connect(self._append_log)
        self._worker.progress.connect(self._on_progress)
        self._worker.step.connect(self.step_label.setText)
        self._worker.finished.connect(self._on_finished)
        self._worker.finished.connect(self._thread.quit)
        self._thread.finished.connect(self._thread.deleteLater)
        self._thread.start()

    def _on_progress(self, pct: int):
        self.progress_bar.setValue(pct)
        self.pct_label.setText(f"{pct} %")

    def _append_log(self, text: str):
        self.log_edit.append(text)
        sb = self.log_edit.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_finished(self, success: bool, msg: str):
        self.btn_start.setEnabled(True)
        self.btn_start.setText("Lancer la release")
        if success:
            self._on_progress(100)
            self.step_label.setText("Terminé !")
            self.step_label.setStyleSheet("color: #4CAF50; font-size: 9px;")
            self._append_log(f"\n{msg}")
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass
        else:
            self.step_label.setText("Erreur")
            self.step_label.setStyleSheet(f"color: {RED}; font-size: 9px;")
            self._append_log(f"\nERREUR : {msg}")
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONHAND)
            except Exception:
                pass
            QMessageBox.critical(self, "Erreur release", msg)


# ---------------------------------------------------------------
# Démarrage / login flow
# ---------------------------------------------------------------

def _show_login_then_panel():
    """Affiche LoginDialog puis AdminPanel. Quitte si annulé."""
    app = QApplication.instance()
    if app:
        app.setQuitOnLastWindowClosed(False)

    dlg = LoginDialog()
    result = dlg.exec()

    if app:
        app.setQuitOnLastWindowClosed(True)

    if result != QDialog.Accepted:
        if app:
            app.quit()
        return

    panel = AdminPanel(dlg.id_token, dlg.refresh_token, dlg.email)
    panel.show()
    if app:
        app._admin_panel = panel  # Prevent garbage collection


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("MyStrow Admin")
    app.setStyleSheet(STYLE_APP)

    # Tenter de restaurer la session depuis le cache
    id_token = refresh_token = admin_email = None
    cache = _load_admin_cache()
    if cache.get("refresh_token"):
        try:
            tok          = fc.refresh_id_token(cache["refresh_token"])
            id_token     = tok["id_token"]
            refresh_token = tok.get("refresh_token", cache["refresh_token"])
            admin_email  = cache.get("email", "")
            _save_admin_cache(admin_email, refresh_token)
        except Exception:
            pass

    if id_token:
        panel = AdminPanel(id_token, refresh_token, admin_email)
        panel.show()
        app._admin_panel = panel
    else:
        _show_login_then_panel()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
