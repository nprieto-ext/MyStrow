"""
Client Firebase HTTP pour MyStrow.
Wrapper urllib uniquement (pas de SDK Firebase).
Couvre : Auth (email/password) + Firestore REST API.
"""

import json
import time
import socket
import ssl
import urllib.request
import urllib.error
from datetime import datetime, timezone

# Importé depuis core pour éviter la circularité
from core import FIREBASE_API_KEY, FIREBASE_PROJECT_ID, make_ssl_context
from i18n import tr

# Union magasin système + certifi. Le certifi SEUL qui était ici laissait les
# écrans de licence en erreur SSL derrière un antivirus à scan HTTPS, alors même
# que la mise à jour passait : elle, avait déjà son contexte en union.
_SSL_CTX = make_ssl_context()

# ---------------------------------------------------------------
# URLs de base
# ---------------------------------------------------------------
_AUTH_BASE = "https://identitytoolkit.googleapis.com/v1"
_TOKEN_URL = "https://securetoken.googleapis.com/v1/token"
_FS_BASE = (
    f"https://firestore.googleapis.com/v1/projects/{FIREBASE_PROJECT_ID}"
    f"/databases/(default)/documents"
)

_TIMEOUT = 8  # secondes

# Cloud Function de soumission communautaire d'une fixture (file de modération)
_FIXTURE_SUBMIT_URL = (
    f"https://us-central1-{FIREBASE_PROJECT_ID}.cloudfunctions.net/fixture_submit"
)

# Cloud Function de contribution d'un profil de contrôleur MIDI (file de modération)
_CONTROLLER_SUBMIT_URL = (
    f"https://us-central1-{FIREBASE_PROJECT_ID}.cloudfunctions.net/controller_submit"
)

# Cloud Function qui reçoit les demandes / erreurs de l'assistant (avec accord)
_FIXTURE_REQUEST_URL = (
    f"https://us-central1-{FIREBASE_PROJECT_ID}.cloudfunctions.net/fixture_request"
)

_ASSISTANT_REPORT_URL = (
    f"https://us-central1-{FIREBASE_PROJECT_ID}.cloudfunctions.net/assistant_report"
)

# Rapports de plantage (crash_report.py), avec l'accord du client
_CRASH_REPORT_URL = (
    f"https://us-central1-{FIREBASE_PROJECT_ID}.cloudfunctions.net/crash_report"
)

# Cloud Function qui RENVOIE les identifiants (email + mot de passe) au client.
_RESET_EMAIL_URL = (
    f"https://us-central1-{FIREBASE_PROJECT_ID}.cloudfunctions.net/send_reset_email"
)


class CloudFunctionUnreachable(Exception):
    """La Cloud Function n'a pas répondu du tout (réseau, DNS, TLS, déploiement).

    Type dédié et non un test sur le texte du message : l'appelant doit pouvoir
    distinguer « je n'ai pas pu poser la question » - où un repli est légitime -
    de « le serveur a répondu non », qu'il faut montrer à l'utilisateur tel quel.
    """


def has_internet(timeout: float = 3.0) -> bool:
    """Test rapide de connectivité HTTPS vers les serveurs Firebase (port 443).

    ⚠️ Les hôtes sont essayés EN PARALLÈLE et `timeout` borne le tout : en
    série, hors-ligne, c'était 3 × `timeout` - et `settimeout` ne couvre pas la
    résolution DNS, qui peut traîner bien plus sur un Mac sans serveur DNS
    (lien direct vers le node). Le démarrage dépassait son délai et l'app se
    déclarait « non activée ». Un fil bloqué dans le DNS meurt avec l'app.
    """
    import threading
    hosts = [
        ("identitytoolkit.googleapis.com", 443),
        ("firestore.googleapis.com", 443),
        ("8.8.8.8", 53),  # fallback DNS si les domaines ne résolvent pas
    ]
    ok = threading.Event()

    def _essai(host, port):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(timeout)
            s.connect((host, port))
            s.close()
            ok.set()
        except Exception:
            pass

    fils = [threading.Thread(target=_essai, args=hp, daemon=True) for hp in hosts]
    for f in fils:
        f.start()
    fin = time.time() + timeout
    while not ok.is_set() and time.time() < fin:
        if not any(f.is_alive() for f in fils):
            break   # tous ont échoué : inutile d'attendre la fin du délai
        ok.wait(0.05)
    return ok.is_set()


# ---------------------------------------------------------------
# Helpers internes
# ---------------------------------------------------------------

def _net_error_msg(e: Exception) -> str:
    """Traduit une URLError/OSError en message lisible.

    Delegue a `core` pour que TOUS les modules reseau (Firebase, Brevo, boite a
    idees...) disent la meme chose : ces messages etaient ecrits en dur en
    francais ici, donc affiches en francais a un utilisateur allemand ou
    espagnol, et la panne DNS - de loin la plus frequente en salle - tombait
    dans le cas generique « pas de connexion » sans dire quoi verifier.
    """
    from core import message_erreur_reseau
    return message_erreur_reseau(e)


def _post_json(url, payload: dict, id_token: str = None) -> dict:
    """POST JSON vers une URL, retourne le dict réponse ou lève une exception."""
    data = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if id_token:
        headers["Authorization"] = f"Bearer {id_token}"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT, context=_SSL_CTX) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, OSError) as e:
        raise Exception(_net_error_msg(e))


# Écart (secondes) entre l'heure des serveurs Google et l'horloge du PC, relevé
# dans l'en-tête Date des réponses. La règle Firestore d'activation d'un poste
# compare `adds_window_utc` à SON heure (±1 jour) : un PC à la mauvaise date
# ne pouvait pas s'activer - « Erreur mise à jour machines : Missing or
# insufficient permissions » (client du 23/11/2026, compte et règles sains).
_server_offset = None


def _note_server_time(resp) -> None:
    global _server_offset
    try:
        from email.utils import parsedate_to_datetime
        d = resp.headers.get("Date")
        if d:
            _server_offset = parsedate_to_datetime(d).timestamp() - time.time()
    except Exception:
        pass


def server_now() -> float:
    """Heure UTC (epoch) des serveurs si connue, sinon celle du PC."""
    return time.time() + (_server_offset or 0.0)


def _get_json(url, id_token: str) -> dict:
    """GET JSON avec Bearer token."""
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {id_token}"})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT, context=_SSL_CTX) as resp:
            _note_server_time(resp)
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, OSError) as e:
        raise Exception(_net_error_msg(e))


def _patch_json(url, payload: dict, id_token: str) -> dict:
    """PATCH JSON (Firestore update partiel)."""
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {id_token}",
        },
        method="PATCH"
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT, context=_SSL_CTX) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, OSError) as e:
        raise Exception(_net_error_msg(e))


def _firebase_error(e: urllib.error.HTTPError) -> str:
    """Extrait le message d'erreur Firebase d'une HTTPError."""
    try:
        body = json.loads(e.read().decode())
        return body.get("error", {}).get("message", str(e))
    except Exception:
        return str(e)


# ---------------------------------------------------------------
# Conversion Firestore ↔ Python
# ---------------------------------------------------------------

def _to_firestore(value) -> dict:
    """Convertit une valeur Python en champ Firestore."""
    if isinstance(value, bool):
        return {"booleanValue": value}
    if isinstance(value, int):
        return {"integerValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, str):
        return {"stringValue": value}
    if isinstance(value, list):
        return {"arrayValue": {"values": [_to_firestore(v) for v in value]}}
    if isinstance(value, dict):
        return {"mapValue": {"fields": {k: _to_firestore(v) for k, v in value.items()}}}
    return {"nullValue": None}


def _from_firestore(field: dict):
    """Convertit un champ Firestore en valeur Python."""
    if "stringValue" in field:
        return field["stringValue"]
    if "timestampValue" in field:
        # Timestamp Firestore : chaîne RFC3339 (ex "2026-07-08T12:34:56.789Z").
        # Renvoyée telle quelle (ISO 8601) - le code consommateur fait ts[:10] ou fromisoformat().
        return field["timestampValue"]
    if "integerValue" in field:
        return int(field["integerValue"])
    if "doubleValue" in field:
        return float(field["doubleValue"])
    if "booleanValue" in field:
        return field["booleanValue"]
    if "nullValue" in field:
        return None
    if "arrayValue" in field:
        return [_from_firestore(v) for v in field["arrayValue"].get("values", [])]
    if "mapValue" in field:
        return {k: _from_firestore(v) for k, v in field["mapValue"].get("fields", {}).items()}
    return None


def _doc_to_dict(doc: dict) -> dict:
    """Convertit un document Firestore complet en dict Python."""
    fields = doc.get("fields", {})
    return {k: _from_firestore(v) for k, v in fields.items()}


def _dict_to_fields(d: dict) -> dict:
    """Convertit un dict Python en champ 'fields' Firestore."""
    return {k: _to_firestore(v) for k, v in d.items()}


# ---------------------------------------------------------------
# Auth Firebase
# ---------------------------------------------------------------

def sign_up(email: str, password: str) -> dict:
    """
    Crée un compte Firebase avec email + mot de passe.
    Retourne {"uid": ..., "id_token": ..., "refresh_token": ...}
    ou lève une Exception avec un message lisible.
    """
    url = f"{_AUTH_BASE}/accounts:signUp?key={FIREBASE_API_KEY}"
    try:
        resp = _post_json(url, {
            "email": email,
            "password": password,
            "returnSecureToken": True,
        })
        return {
            "uid": resp["localId"],
            "id_token": resp["idToken"],
            "refresh_token": resp["refreshToken"],
            "email": resp.get("email", email),
        }
    except urllib.error.HTTPError as e:
        msg = _firebase_error(e)
        if "EMAIL_EXISTS" in msg:
            raise Exception(tr("fbc3_036"))
        if "WEAK_PASSWORD" in msg:
            raise Exception(tr("fbc3_037"))
        if "INVALID_EMAIL" in msg:
            raise Exception("Adresse email invalide.")
        raise Exception(tr("fbc3_038", msg=msg))


def sign_in(email: str, password: str) -> dict:
    """
    Connecte un compte Firebase.
    Retourne {"uid": ..., "id_token": ..., "refresh_token": ...}
    """
    url = f"{_AUTH_BASE}/accounts:signInWithPassword?key={FIREBASE_API_KEY}"
    try:
        resp = _post_json(url, {
            "email": email,
            "password": password,
            "returnSecureToken": True,
        })
        return {
            "uid": resp["localId"],
            "id_token": resp["idToken"],
            "refresh_token": resp["refreshToken"],
            "email": resp.get("email", email),
        }
    except urllib.error.HTTPError as e:
        msg = _firebase_error(e)
        if "EMAIL_NOT_FOUND" in msg or "INVALID_LOGIN_CREDENTIALS" in msg:
            raise Exception("Email ou mot de passe incorrect.")
        if "INVALID_PASSWORD" in msg:
            raise Exception("Mot de passe incorrect.")
        if "USER_DISABLED" in msg:
            raise Exception(tr("fbc3_039"))
        # Firebase verrouille le compte après quelques échecs rapprochés. Sans
        # ce cas, l'app affichait le message Google brut, en anglais.
        # ⚠️ Formulation volontairement sans « incorrect », « invalid »,
        # « password » ni « mot de passe » : license_ui._do_login cherche ces
        # mots pour proposer le renvoi des identifiants par mail, ce qui ne
        # débloquerait rien ici et enverrait l'utilisateur dans le mur.
        if "TOO_MANY_ATTEMPTS_TRY_LATER" in msg:
            raise Exception(tr("fbc3_040"))
        raise Exception(f"Erreur connexion : {msg}")


def refresh_id_token(refresh_token: str) -> dict:
    """
    Renouvelle l'ID token depuis un refresh token.
    Retourne {"uid": ..., "id_token": ...}
    """
    url = f"{_TOKEN_URL}?key={FIREBASE_API_KEY}"
    try:
        resp = _post_json(url, {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        })
        return {
            "uid": resp["user_id"],
            "id_token": resp["id_token"],
            "refresh_token": resp.get("refresh_token", refresh_token),
        }
    except urllib.error.HTTPError as e:
        msg = _firebase_error(e)
        if "TOKEN_EXPIRED" in msg or "INVALID_REFRESH_TOKEN" in msg:
            raise Exception(tr("fbc3_041"))
        raise Exception(f"Erreur renouvellement token : {msg}")


def get_stripe_portal_url(id_token: str) -> str:
    """
    Crée une session Stripe Customer Portal et retourne l'URL.
    Lève une Exception en cas d'erreur.
    """
    url  = "https://us-central1-mystrow-907be.cloudfunctions.net/create_portal_session"
    data = json.dumps({"id_token": id_token}).encode()
    req  = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15, context=_SSL_CTX) as resp:
            result = json.loads(resp.read().decode())
            if not result.get("ok"):
                raise Exception(result.get("error", "Erreur inconnue"))
            return result["url"]
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        raise Exception(f"Erreur portail : {body}")
    except (urllib.error.URLError, OSError) as e:
        raise Exception(_net_error_msg(e))


def send_credentials_email(email: str) -> bool:
    """
    Demande à la Cloud Function `send_reset_email` de RENVOYER les identifiants.

    Préféré à `send_password_reset` (Firebase natif) pour deux raisons :
      • le client reçoit directement son email + son mot de passe, au lieu d'un
        lien à cliquer - c'est ce qu'il a perdu, pas un moyen d'en choisir un ;
      • surtout, cette fonction REMONTE les échecs. Firebase natif répond 200
        quoi qu'il arrive (protection anti-énumération activée sur le projet),
        donc l'app annonçait « email envoyé » même quand rien ne partait - un
        client sans identifiants ET sans le moindre message d'erreur.

    Lève une Exception avec le message du serveur si l'envoi échoue (rejet SMTP,
    quota de 3 envois/heure atteint…). Retourne True si la demande est passée.

    ⚠️ Un `True` ne prouve pas qu'un email a été envoyé : pour une adresse sans
    compte, la fonction répond volontairement « ok » sans rien envoyer. Ne pas
    chercher à distinguer les deux, ce serait un oracle d'existence de compte.
    """
    payload = json.dumps({"email": email}).encode()
    req = urllib.request.Request(_RESET_EMAIL_URL, data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20, context=_SSL_CTX) as resp:
            data = json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read().decode() or "{}")
        except Exception:
            data = {}
        raise Exception(data.get("error") or f"Erreur serveur ({e.code})")
    except Exception as e:
        raise CloudFunctionUnreachable(_net_error_msg(e))
    if not data.get("ok"):
        raise Exception(data.get("error") or "Envoi impossible")
    return True


def send_password_reset(email: str) -> bool:
    """
    Envoie un email de réinitialisation via l'API Firebase Auth native (sendOobCode).
    Firebase génère un lien sécurisé - aucun mot de passe n'est envoyé en clair.

    ⚠️ Ne remonte JAMAIS d'échec d'acheminement : conservée comme repli de
    `send_credentials_email` (Cloud Function injoignable). Voir sa docstring.
    """
    url = f"{_AUTH_BASE}/accounts:sendOobCode?key={FIREBASE_API_KEY}"
    payload = {"requestType": "PASSWORD_RESET", "email": email}
    try:
        _post_json(url, payload)
        return True
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        try:
            err = json.loads(body).get("error", {}).get("message", body)
        except Exception:
            err = body
        # EMAIL_NOT_FOUND : ne pas révéler l'existence du compte (sécurité)
        if "EMAIL_NOT_FOUND" in err:
            return True
        raise Exception(tr("fbc3_042", err=err))


# ---------------------------------------------------------------
# Firestore : document licence
# ---------------------------------------------------------------

def get_license_doc(uid: str, id_token: str) -> dict | None:
    """
    Lit le document /licenses/{uid} depuis Firestore.
    Retourne le dict Python du document, ou None si absent.
    """
    url = f"{_FS_BASE}/licenses/{uid}"
    try:
        doc = _get_json(url, id_token)
        return _doc_to_dict(doc)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise Exception(f"Erreur lecture Firestore : {_firebase_error(e)}")


def create_license_doc(uid: str, id_token: str, email: str) -> bool:
    """
    Crée le document /licenses/{uid} avec plan 'trial'.
    Appelé lors de la création de compte (register_account).
    Retourne True si succès.
    """
    now = datetime.now(timezone.utc).timestamp()
    doc_data = {
        "email": email,
        "plan": "trial",
        "expiry_utc": now + (15 * 86400),  # 15 jours d'essai
        "created_utc": now,
        "machines": [],
    }

    url = f"{_FS_BASE}/licenses/{uid}"
    payload = {"fields": _dict_to_fields(doc_data)}
    try:
        _patch_json(url, payload, id_token)
        return True
    except urllib.error.HTTPError as e:
        raise Exception(tr("fbc3_043", a=_firebase_error(e)))


# Nouveaux ordinateurs activés sur un compte : au plus 4 par fenêtre de 30 jours
# (les 2 places + 2 changements). Même valeur dans firestore.rules.
MACHINE_ADDS_MAX = 4
MACHINE_ADDS_WINDOW_S = 30 * 86400


def add_machine(uid: str, id_token: str, machine_id: str, label: str = "") -> bool:
    """
    Ajoute machine_id dans /licenses/{uid}/machines si count < max_machines
    (champ du document, 2 par défaut ; 8 pour une licence école, par ex.).
    - Si la machine est déjà présente : retourne True (rien à faire).
    - Si la limite est atteinte : lève Exception(tr("fbc3_044", n=limite)).
    - Sinon : ajoute et retourne True.
    """
    doc = get_license_doc(uid, id_token)
    if doc is None:
        raise Exception("Document de licence introuvable.")

    machines: list = doc.get("machines", [])

    # Déjà enregistrée ?
    for m in machines:
        if isinstance(m, dict) and m.get("id") == machine_id:
            return True

    # Limite atteinte ? Celle du COMPTE (max_machines), comme la règle
    # Firestore et la fenêtre « Mon compte » : un 2 en dur ici bloquait les
    # licences multi-postes au 3e ordinateur (école Lindthout, 8 postes).
    try:
        max_machines = int(doc.get("max_machines", 2) or 2)
    except (TypeError, ValueError):
        max_machines = 2
    if len(machines) >= max_machines:
        raise Exception(tr("fbc3_044", n=max_machines))

    # Changements d'ordinateur limités (règle Firestore identique, c'est elle
    # qui fait foi). Sans ça, un compte pouvait faire tourner ses 2 places :
    # couper un PC d'Internet, le retirer depuis le site, en activer un autre…
    # - le PC retiré continue tant que dure la tolérance hors-ligne.
    # Heure du SERVEUR (relevée par get_license_doc juste au-dessus) : c'est
    # elle que la règle Firestore utilise, pas l'horloge du PC.
    now_s = server_now()
    win_start = float(doc.get("adds_window_utc", 0) or 0)
    win_count = int(doc.get("adds_count", 0) or 0)
    if now_s - win_start > MACHINE_ADDS_WINDOW_S:
        win_start, win_count = now_s, 0
    if win_count >= MACHINE_ADDS_MAX:
        quand = datetime.fromtimestamp(win_start + MACHINE_ADDS_WINDOW_S + 86400)
        raise Exception(tr("lic_too_many_swaps", date=quand.strftime("%d/%m/%Y")))

    # Ajouter la machine
    machines.append({
        "id": machine_id,
        "label": label or machine_id[:16],
        "activated_at": now_s,
    })

    # Mettre à jour machines + compteur de changements (même écriture : la
    # règle Firestore exige les deux ensemble).
    url = (f"{_FS_BASE}/licenses/{uid}?updateMask.fieldPaths=machines"
           "&updateMask.fieldPaths=adds_window_utc&updateMask.fieldPaths=adds_count")
    payload = {
        "fields": {
            "machines": _to_firestore(machines),
            "adds_window_utc": _to_firestore(float(win_start)),
            "adds_count": _to_firestore(win_count + 1),
        }
    }
    try:
        _patch_json(url, payload, id_token)
        return True
    except urllib.error.HTTPError as e:
        raise Exception(tr("fbc3_045", a=_firebase_error(e)))


def update_newsletter_consent(uid: str, id_token: str, consent: bool, lang: str = "") -> bool:
    """
    Met à jour newsletter_consent (et optionnellement lang) dans /licenses/{uid}.
    lang : 'fr' ou 'en' - utilisé par la Cloud Function pour envoyer dans la bonne langue.
    Retourne True si succès, lève une Exception sinon.
    """
    fields = {"newsletter_consent": _to_firestore(consent)}
    mask   = "newsletter_consent"
    if lang:
        fields["lang"] = _to_firestore(lang)
        mask += "&updateMask.fieldPaths=lang"

    url = f"{_FS_BASE}/licenses/{uid}?updateMask.fieldPaths={mask}"
    try:
        _patch_json(url, {"fields": fields}, id_token)
        return True
    except urllib.error.HTTPError as e:
        raise Exception(tr("fbc3_046", a=_firebase_error(e)))


def remove_machine(uid: str, id_token: str, machine_id: str) -> bool:
    """
    Retire machine_id de /licenses/{uid}/machines.
    Utilisé lors du logout (deactivate_machine).
    """
    doc = get_license_doc(uid, id_token)
    if doc is None:
        return True  # Rien à faire

    machines: list = doc.get("machines", [])
    new_machines = [m for m in machines if not (isinstance(m, dict) and m.get("id") == machine_id)]

    url = f"{_FS_BASE}/licenses/{uid}?updateMask.fieldPaths=machines"
    payload = {"fields": {"machines": _to_firestore(new_machines)}}
    try:
        _patch_json(url, payload, id_token)
        return True
    except urllib.error.HTTPError as e:
        raise Exception(f"Erreur suppression machine : {_firebase_error(e)}")


# ---------------------------------------------------------------
# Token service account (admin - bypass les règles Firestore)
# ---------------------------------------------------------------

def get_admin_token(sa_path: str) -> str:
    """
    Génère un access token Google OAuth2 depuis le service_account.json.
    Ce token a un accès complet à Firestore et bypass les security rules.
    Lève une Exception si le fichier est absent ou invalide.
    """
    import os
    if not os.path.exists(sa_path):
        raise Exception(f"service_account.json introuvable : {sa_path}")
    try:
        from firebase_admin import credentials as fa_cred
        cred = fa_cred.Certificate(sa_path)
        tok  = cred.get_access_token()
        return tok.access_token
    except Exception as e:
        raise Exception(f"Impossible d'obtenir le token admin : {e}")


# ---------------------------------------------------------------
# Firestore : packs de fixtures distants
# ---------------------------------------------------------------

def _post_json_opt_auth(url: str, payload: dict, id_token: str = None) -> object:
    """POST JSON avec ou sans Bearer token. Retourne la réponse décodée."""
    data = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if id_token:
        headers["Authorization"] = f"Bearer {id_token}"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT, context=_SSL_CTX) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise Exception(f"Erreur Firestore : {_firebase_error(e)}")
    except (urllib.error.URLError, OSError) as e:
        raise Exception(_net_error_msg(e))


def write_fixture_pack(pack_id: str, pack_data: dict, id_token: str) -> dict:
    """
    Crée ou met à jour un pack de fixtures dans /fixture_packs/{pack_id}.
    Lit la version courante, l'incrémente, puis écrit le document complet.
    Retourne le document Firestore mis à jour (dict Python).
    """
    url = f"{_FS_BASE}/fixture_packs/{pack_id}"

    # Récupérer la version courante (404 → premier envoi → version 0)
    current_version = 0
    try:
        existing_doc = _get_json(url, id_token)
        current_version = _from_firestore(
            existing_doc.get("fields", {}).get("version", {"integerValue": "0"})
        ) or 0
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise Exception(f"Erreur lecture version existante : {_firebase_error(e)}")

    # Incrémenter la version et mettre à jour les timestamps
    import time as _time
    pack_data = dict(pack_data)
    pack_data["version"]    = int(current_version) + 1
    pack_data["updated_at"] = int(_time.time())
    pack_data["fixture_count"] = len(pack_data.get("fixtures", []))

    payload = {"fields": _dict_to_fields(pack_data)}
    try:
        result = _patch_json(url, payload, id_token)
        return _doc_to_dict(result)
    except urllib.error.HTTPError as e:
        if e.code == 403:
            raise Exception(
                "Accès refusé (403) - ajoutez la règle Firestore pour fixture_packs :\n\n"
                "  match /fixture_packs/{packId} {\n"
                "    allow read: if true;\n"
                "    allow write: if request.auth != null;\n"
                "  }"
            )
        raise Exception(f"Erreur publication pack : {_firebase_error(e)}")


def delete_fixture_pack(pack_id: str, id_token: str) -> bool:
    """Supprime le document /fixture_packs/{pack_id} dans Firestore."""
    url = f"{_FS_BASE}/fixture_packs/{pack_id}"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {id_token}"},
        method="DELETE",
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT, context=_SSL_CTX):
            return True
    except urllib.error.HTTPError as e:
        raise Exception(f"Erreur suppression pack : {_firebase_error(e)}")
    except (urllib.error.URLError, OSError) as e:
        raise Exception(_net_error_msg(e))


def fetch_fixture_packs_index(id_token: str = None) -> list:
    """
    Liste tous les packs de fixtures disponibles sur Firestore (métadonnées uniquement,
    sans le champ 'fixtures' pour rester léger).

    Retourne une liste de dicts :
        [{"id", "name", "description", "version", "fixture_count", "updated_at", "tags"}, ...]

    Fonctionne sans authentification si les règles Firestore autorisent la lecture publique.
    """
    url = f"{_FS_BASE}:runQuery"
    query = {
        "from":    [{"collectionId": "fixture_packs"}],
        "orderBy": [{"field": {"fieldPath": "updated_at"}, "direction": "DESCENDING"}],
        "select":  {
            "fields": [
                {"fieldPath": "name"},
                {"fieldPath": "description"},
                {"fieldPath": "version"},
                {"fieldPath": "fixture_count"},
                {"fieldPath": "updated_at"},
                {"fieldPath": "tags"},
            ]
        },
    }
    try:
        resp_list = _post_json_opt_auth(url, {"structuredQuery": query}, id_token)
    except Exception as e:
        msg = str(e)
        if "403" in msg or "PERMISSION_DENIED" in msg:
            raise Exception(
                "Accès refusé (403) - ajoutez la règle Firestore pour fixture_packs :\n\n"
                "  match /fixture_packs/{packId} {\n"
                "    allow read: if true;\n"
                "    allow write: if request.auth != null;\n"
                "  }"
            )
        raise Exception(f"Erreur lecture packs : {e}")

    packs = []
    for entry in resp_list:
        doc = entry.get("document")
        if not doc:
            continue
        d = _doc_to_dict(doc)
        if not d.get("name"):
            continue
        # Extraire l'ID depuis le chemin Firestore
        d["id"] = doc.get("name", "").split("/")[-1]
        packs.append(d)
    return packs


def fetch_fixture_pack(pack_id: str, id_token: str = None) -> dict:
    """
    Télécharge le document complet d'un pack (incluant le tableau 'fixtures').

    Retourne : {"id", "name", "version", "fixture_count", "fixtures": [...]}
    Lève une Exception en cas d'erreur.
    """
    url = f"{_FS_BASE}/fixture_packs/{pack_id}"
    headers = {}
    if id_token:
        headers["Authorization"] = f"Bearer {id_token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15, context=_SSL_CTX) as resp:
            doc = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise Exception(f"Pack '{pack_id}' introuvable.")
        raise Exception(tr("fbc3_047", a=_firebase_error(e)))
    except (urllib.error.URLError, OSError) as e:
        raise Exception(_net_error_msg(e))

    d = _doc_to_dict(doc)
    d["id"] = pack_id
    return d


# ---------------------------------------------------------------
# Contribution communautaire : soumission d'une fixture à la modération
# ---------------------------------------------------------------

def submit_fixture_contribution(
    items: list,
    source: str,
    license_id: str,
    attribution: str,
    id_token: str,
) -> dict:
    """
    Propose une ou plusieurs fixtures à la bibliothèque commune.

    N'écrit PAS dans gdtf_fixtures : la Cloud Function dépose les soumissions
    dans `fixture_submissions` avec le statut "pending". Un administrateur
    valide ensuite depuis l'admin panel.

    items : [{"fingerprint": str, "fixture": {...}}, ...]

    Retourne : {"ok", "submitted", "skipped", "quota_left", "errors": [...]}
    Lève une Exception si le serveur refuse (quota dépassé, licence non
    redistribuable, token invalide).
    """
    payload = json.dumps({
        "items":       items,
        "source":      source,
        "license":     license_id,
        "attribution": attribution,
        "attestation": True,
    }).encode("utf-8")
    req = urllib.request.Request(
        _FIXTURE_SUBMIT_URL,
        data=payload,
        headers={
            "Content-Type":  "application/json",
            "Authorization": f"Bearer {id_token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30, context=_SSL_CTX) as resp:
            result = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read().decode()).get("error", "")
        except Exception:
            pass
        raise Exception(detail or f"HTTP {e.code} - {e.reason}")
    except (urllib.error.URLError, OSError) as e:
        raise Exception(_net_error_msg(e))

    if not result.get("ok"):
        raise Exception(result.get("error", "Soumission refusée."))
    return result


# ---------------------------------------------------------------
# Contrôleurs MIDI : contribution et bibliothèque communautaire
# ---------------------------------------------------------------

def submit_controller_profile(fingerprint: str, profile: dict, id_token: str) -> dict:
    """
    Propose un profil de contrôleur MIDI à la bibliothèque commune.

    N'écrit PAS dans controller_profiles : la Cloud Function dépose la
    soumission dans `controller_submissions` au statut "pending". Un
    administrateur valide ensuite depuis l'admin panel.

    Retourne : {"ok", "status", "quota_left"} - `status` vaut "pending" pour un
    profil accepté dans la file, "duplicate" si ce modèle est déjà couvert.
    Lève une Exception si le serveur refuse (profil invalide, quota, jeton).
    """
    payload = json.dumps({
        "fingerprint": fingerprint,
        "profile":     profile,
    }).encode("utf-8")
    req = urllib.request.Request(
        _CONTROLLER_SUBMIT_URL,
        data=payload,
        headers={
            "Content-Type":  "application/json",
            "Authorization": f"Bearer {id_token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30, context=_SSL_CTX) as resp:
            result = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read().decode()).get("error", "")
        except Exception:
            pass
        raise Exception(detail or f"HTTP {e.code} - {e.reason}")
    except (urllib.error.URLError, OSError) as e:
        raise Exception(_net_error_msg(e))

    if not result.get("ok"):
        raise Exception(result.get("error", "Partage refusé."))
    return result


def send_assistant_report(payload: dict, id_token: str) -> dict:
    """Envoie un lot de demandes / erreurs de l'assistant (Cloud Function
    assistant_report). Lève une Exception si le serveur refuse ou est injoignable :
    l'appelant garde alors le lot pour plus tard."""
    req = urllib.request.Request(
        _ASSISTANT_REPORT_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {id_token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20, context=_SSL_CTX) as resp:
            result = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise Exception(f"HTTP {e.code}")
    except (urllib.error.URLError, OSError) as e:
        raise Exception(_net_error_msg(e))
    if not result.get("ok"):
        raise Exception(result.get("error", "refusé"))
    return result


def send_crash_report(payload: dict, id_token: str) -> int:
    """Envoie un rapport de plantage. Retourne le code HTTP (0 = pas de réseau)."""
    req = urllib.request.Request(
        _CRASH_REPORT_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {id_token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15, context=_SSL_CTX) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError):
        return 0


def send_fixture_request(payload: dict, id_token: str) -> str:
    """Envoie une demande de fixture (Cloud Function fixture_request).
    Retourne "" si elle est partie, sinon le code d'erreur du serveur."""
    req = urllib.request.Request(
        _FIXTURE_REQUEST_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {id_token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90, context=_SSL_CTX) as resp:
            result = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            result = json.loads(e.read().decode())
        except Exception:
            result = {}
        return str(result.get("error") or f"http_{e.code}")
    except (urllib.error.URLError, OSError) as e:
        print(f"[FIXTURE] {e}")
        return "network"
    return "" if result.get("ok") else str(result.get("error") or "refus")


def fetch_controller_profiles(id_token: str = None) -> list:
    """
    Charge la bibliothèque communautaire de profils de contrôleurs MIDI
    (collection `controller_profiles`, pagination automatique).

    Comme `gdtf_fixtures`, la collection est en lecture publique : c'est ce qui
    permet de proposer un profil pour un contrôleur inconnu dès qu'on le
    branche, y compris à un utilisateur dont le jeton ne peut pas être
    rafraîchi. Le jeton est envoyé quand on en a un, jamais exigé.
    """
    results = []
    page_token = None
    while True:
        url = f"{_FS_BASE}/controller_profiles?pageSize=200"
        if page_token:
            url += f"&pageToken={page_token}"
        headers = {}
        if id_token:
            headers["Authorization"] = f"Bearer {id_token}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15, context=_SSL_CTX) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            # Collection encore inexistante : bibliothèque vide, pas une erreur.
            if e.code == 404:
                return results
            if e.code in (401, 403):
                raise Exception(
                    tr("fbc3_048"))
            raise
        except (urllib.error.URLError, OSError) as e:
            raise Exception(_net_error_msg(e))
        for doc in data.get("documents", []):
            d = _doc_to_dict(doc)
            d["_doc_id"] = doc["name"].split("/")[-1]
            if d.get("profile_json"):
                results.append(d)
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return results


# ---------------------------------------------------------------
# Firestore : bibliothèque de fixtures OFL
# ---------------------------------------------------------------

def fetch_gdtf_fixtures(
    id_token: str,
    fixture_type: str = "",
    page_size: int = 100,
    cursor_manufacturer: str = None,
    cursor_name: str = None,
) -> dict:
    """
    Requête la collection gdtf_fixtures (fixtures OFL).
    Filtre optionnel par fixture_type (filtrage local pour éviter les index composites).
    Pagination via cursor_manufacturer (valeur du dernier doc sur manufacturer).

    Retourne :
        {
          "fixtures": [{"name", "manufacturer", "fixture_type", "modes": [...], ...}],
          "next_cursor": {"manufacturer": str, "name": str} | None
        }
    """
    url = f"{_FS_BASE}:runQuery"

    # orderBy sur un seul champ = index auto-créé par Firestore, pas besoin d'index composite.
    # Le filtre fixture_type est appliqué localement après réception.
    query: dict = {
        "from": [{"collectionId": "gdtf_fixtures"}],
        "orderBy": [
            {"field": {"fieldPath": "manufacturer"}, "direction": "ASCENDING"},
        ],
        "limit": page_size,
    }

    # Curseur : startAt avec before=false = "startAfter" en sémantique SDK.
    # (L'API REST Firestore n'a pas de champ "startAfter", seulement "startAt".)
    if cursor_manufacturer is not None:
        query["startAt"] = {
            "values": [{"stringValue": cursor_manufacturer}],
            "before": False,
        }

    try:
        resp_list = _post_json(url, {"structuredQuery": query}, id_token)
    except urllib.error.HTTPError as e:
        raise Exception(f"Erreur recherche fixtures : {_firebase_error(e)}")

    fixtures = []
    for entry in resp_list:
        doc = entry.get("document")
        if not doc:
            continue
        d = _doc_to_dict(doc)
        if not d.get("name"):
            continue
        # Filtre fixture_type côté client (évite index composite Firestore)
        if fixture_type and d.get("fixture_type") != fixture_type:
            continue
        fixtures.append(d)

    # Tri local par (manufacturer, name)
    fixtures.sort(key=lambda x: (x.get("manufacturer", "").lower(), x.get("name", "").lower()))

    next_cursor = None
    if len(fixtures) == page_size:
        last = fixtures[-1]
        next_cursor = {
            "manufacturer": last.get("manufacturer", ""),
            "name": last.get("name", ""),
        }

    return {"fixtures": fixtures, "next_cursor": next_cursor}


def fetch_all_gdtf_fixtures(id_token: str = None) -> list:
    """
    Charge TOUTES les fixtures de la collection gdtf_fixtures (pagination auto).
    Retourne une liste de dicts fixture standardisés.

    Fonctionne SANS authentification : la bibliothèque est en lecture publique
    (`firestore.rules` : `match /gdtf_fixtures/{doc} { allow read: if true; }`),
    au même titre que `fixture_packs`. Le jeton reste envoyé quand on en a un,
    mais il n'est pas requis - sinon un utilisateur dont le jeton ne peut pas
    être rafraîchi (antivirus interceptant le TLS) se retrouve bloqué sur un 403
    affiché en « Erreur Firestore ».
    """
    results = []
    page_token = None
    while True:
        url = f"{_FS_BASE}/gdtf_fixtures?pageSize=300"
        if page_token:
            url += f"&pageToken={page_token}"
        headers = {}
        if id_token:
            headers["Authorization"] = f"Bearer {id_token}"
        req = urllib.request.Request(url, headers=headers)
        ctx = _SSL_CTX
        try:
            with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                # La bibliothèque est publique : un refus ici ne vient donc PAS
                # d'un défaut de connexion de l'utilisateur. Ne pas lui dire de
                # se reconnecter, ça l'enverrait sur une fausse piste.
                raise Exception(
                    tr("fbc3_049"))
            raise
        except (urllib.error.URLError, OSError) as e:
            raise Exception(_net_error_msg(e))
        docs = data.get("documents", [])
        for doc in docs:
            d = _doc_to_dict(doc)
            if d.get("name"):
                results.append(d)
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return results
