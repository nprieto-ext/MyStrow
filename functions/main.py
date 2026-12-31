"""
Firebase Cloud Function - Webhook Stripe pour MyStrow.

Gère :
  - checkout.session.completed    → crée compte + active licence + facture Axonaut
  - invoice.payment_succeeded     → renouvelle licence + facture Axonaut
  - customer.subscription.deleted → révoque la licence
  - customer.subscription.updated → révoque si statut 'unpaid'/'canceled' (filet)
  - invoice.payment_failed        → email d'avertissement + grâce de 7 jours
  - charge.refunded               → avoir Axonaut du montant remboursé
  - checkout.session.completed (pack boîtier) → commande Amazon MCF + facture

Déploiement :
  firebase deploy --only functions

Variables d'environnement à configurer (firebase functions:secrets:set ou .env.local) :
  STRIPE_SECRET_KEY       – sk_live_...
  STRIPE_WEBHOOK_SECRET   – whsec_...
  STRIPE_PRICE_MONTHLY    – price_...
  STRIPE_PRICE_ANNUAL     – price_...
  STRIPE_PRICE_LIFETIME   – price_...
  SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASSWORD / SMTP_FROM
  AXONAUT_API_KEY
  STRIPE_PRICE_PACK_2M / STRIPE_PRICE_PACK_1A  – price_… du pack boîtier
  AMZ_LWA_CLIENT_ID / AMZ_LWA_CLIENT_SECRET / AMZ_REFRESH_TOKEN (cf. amazon_mcf.py)
"""

import hashlib
from html import escape as html_escape
import hmac
import json
import os
import random
import re
import smtplib
import ssl
import string
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import parseaddr

import firebase_admin
from firebase_admin import auth, firestore
from firebase_functions import https_fn, scheduler_fn
# « Le document existait déjà » : réponse NORMALE du verrou anti-rejeu
# (_claim_stripe_event), pas une panne. On attrape `Conflict` et non
# `AlreadyExists` : la doc de `DocumentReference.create()` promet
# `google.cloud.exceptions.Conflict`, dont `AlreadyExists` n'est qu'une
# sous-classe - attraper la fille seule laisserait passer l'autre cas.
# google-api-core est une dépendance déclarée dans requirements.txt.
from google.api_core.exceptions import Conflict

import amazon_mcf
import declaration
# Cloud Function « Je n'arrive pas à créer ma fixture » (Patch DMX).
from fixture_request_http import fixture_request  # noqa: F401

_db = None


def _ensure_init():
    if not firebase_admin._apps:
        firebase_admin.initialize_app()


def _get_db():
    global _db
    if _db is None:
        _ensure_init()
        _db = firestore.client()
    return _db

# ---------------------------------------------------------------------------
# Config - lue à la demande pour que Firebase ait injecté les secrets
# ---------------------------------------------------------------------------
def _cfg(key: str, default: str = "") -> str:
    return os.environ.get(key, default)

def _stripe_secret_key()     -> str: return _cfg("STRIPE_SECRET_KEY")
def _stripe_webhook_secret() -> str: return _cfg("STRIPE_WEBHOOK_SECRET")
def _stripe_price_monthly()  -> str: return _cfg("STRIPE_PRICE_MONTHLY")
def _stripe_price_annual()   -> str: return _cfg("STRIPE_PRICE_ANNUAL")
def _stripe_price_lifetime() -> str: return _cfg("STRIPE_PRICE_LIFETIME")
def _stripe_price_pack_2m()  -> str: return _cfg("STRIPE_PRICE_PACK_2M")
def _stripe_price_pack_1a()  -> str: return _cfg("STRIPE_PRICE_PACK_1A")
def _stripe_price_pack_vie() -> str: return _cfg("STRIPE_PRICE_PACK_VIE")
def _smtp_host()     -> str: return _cfg("SMTP_HOST")
def _smtp_port()     -> int: return int(_cfg("SMTP_PORT", "465"))
def _smtp_user()     -> str: return _cfg("SMTP_USER")
def _smtp_password() -> str: return _cfg("SMTP_PASSWORD")
def _smtp_from()     -> str: return _cfg("SMTP_FROM")
def _axonaut_key()   -> str: return _cfg("AXONAUT_API_KEY")
def _brevo_key()     -> str: return _cfg("BREVO_API_KEY").strip()
def _sender_token()  -> str: return _cfg("SENDER_API_TOKEN").strip()

# Groupe Sender.net qui recevait les inscrits de la newsletter (« MYSTROW »).
# Conserve pour la reprise des contacts historiques ; l'inscription passe
# desormais par Brevo (cf. _brevo_list_newsletter).
SENDER_GROUP_NEWSLETTER = "bkgJBE"

# Liste Brevo qui recoit les inscrits de la newsletter. En variable et non en
# constante : l'identifiant est cree dans l'interface Brevo, il n'a aucune
# raison d'etre fige dans le code.
def _brevo_list_newsletter() -> int:
    try:
        return int(_cfg("BREVO_LIST_NEWSLETTER", "0"))
    except ValueError:
        return 0


# Liste Brevo des CLIENTS, volontairement distincte de la newsletter.
#
# Acheter une licence n'est pas consentir a recevoir du marketing : cette liste
# ne sert qu'aux messages de service (relance d'expiration, information produit
# liee au contrat). Le passage vers la newsletter reste soumis au consentement
# explicite (`newsletter_consent`), et ne se fait jamais ici.
def _brevo_list_clients() -> int:
    try:
        return int(_cfg("BREVO_LIST_CLIENTS", "0"))
    except ValueError:
        return 0


# Domaines exclus de toute synchronisation Brevo (cf. _brevo_sync_client).
_BREVO_DOMAINES_EXCLUS = {"tuifrance.com"}


def _brevo_statut(plan_type: str, sub_id: str) -> str:
    """Categorie commerciale envoyee a Brevo. C'est elle qui autorise ou non une relance.

    ⚠️ `expiry_utc` n'est PAS une expiration pour un abonne Stripe : c'est la fin
    de la periode courante, repoussee a chaque paiement par `_on_invoice_paid`.
    Un « votre licence expire dans 15 jours » envoye a un abonne dont tout se
    renouvelle seul est le message qui declenche une resiliation.

    Meme regle que `license_manager._is_auto_renew` : recurrent ET identifiant
    d'abonnement present. La condition sur l'identifiant compte - une activation
    manuelle (`admin_activate_user.py`) pose `plan_type="monthly"` sans
    abonnement Stripe et a, elle, une vraie echeance.
    """
    if plan_type == "lifetime":
        return "a_vie"
    if plan_type in ("monthly", "annual") and (sub_id or "").strip():
        return "abonne"
    return "echeance_fixe"


def _brevo_sync_client(email: str, uid: str, plan_type: str, expiry_ts: float,
                       lang: str = "fr", sub_id: str = "") -> None:
    """Cree ou met a jour le contact client dans Brevo. N'echoue JAMAIS bruyamment.

    Appele depuis les gestionnaires de webhook Stripe : une erreur Brevo ne doit
    pas faire echouer le webhook. Stripe rejouerait alors la notification, et on
    reglerait deux fois une licence deja reglee pour un simple probleme de
    synchronisation marketing. On journalise et on continue.
    """
    key, list_id = _brevo_key(), _brevo_list_clients()
    if not key or not list_id:
        print("[Brevo] BREVO_LIST_CLIENTS non configure - synchro client ignoree")
        return

    # Domaines qui n'entrent JAMAIS dans Brevo. tuifrance.com est un contrat
    # B2B : une soixantaine de boites d'hotels a la meme echeance, gerees par un
    # interlocuteur unique. Les relancer une par une n'a aucun sens - au pire
    # soixante messages arrivent le meme jour chez le meme groupe. Le
    # renouvellement se traite comme un marche, pas comme un cycle de vie client.
    if (email or "").strip().lower().rsplit("@", 1)[-1] in _BREVO_DOMAINES_EXCLUS:
        print(f"[Brevo] {email} - domaine exclu, synchro ignoree")
        return
    payload = json.dumps({
        "email":      email,
        "listIds":    [list_id],
        "attributes": {
            "PLAN":   plan_type or "",
            # Brevo attend une date, pas un horodatage.
            "EXPIRY": _fmt_date_iso(expiry_ts),
            "LANG":   (lang or "fr").upper(),
            "UID":    uid or "",
            "STATUT": _brevo_statut(plan_type, sub_id),
        },
        # Un renouvellement doit METTRE A JOUR l'expiration, pas echouer sur un
        # « duplicate_parameter » parce que le client existe deja.
        "updateEnabled": True,
    }).encode()
    req = urllib.request.Request("https://api.brevo.com/v3/contacts",
                                 data=payload, method="POST")
    req.add_header("api-key", key)
    req.add_header("content-type", "application/json")
    req.add_header("accept", "application/json")
    # Cf. _send_email_brevo_api : sans User-Agent de navigateur, Cloudflare
    # repond « Error 1010: Access denied » en 403.
    req.add_header("User-Agent", "Mozilla/5.0 (compatible; MyStrow/1.0; "
                                 "+https://mystrow.fr)")
    try:
        with urllib.request.urlopen(req, timeout=10):
            pass
        print(f"[Brevo] client synchronise → {email} ({plan_type}, "
              f"expire {_fmt_date_iso(expiry_ts)})")
    except Exception as e:
        detail = e.read().decode("utf-8", "replace")[:200] if hasattr(e, "read") else e
        print(f"[Brevo] synchro client echouee → {email} : {detail}")

AXONAUT_BASE = "https://axonaut.com/api/v2"

# Taux de TVA de REPLI, en pourcentage.
# Les montants Stripe sont des montants TTC (prix affiché au client) ; Axonaut
# attend un prix unitaire HT et rajoute la TVA. Ce taux sert donc DEUX fois -
# pour déduire le HT et pour le champ `tax_rate` - et les deux doivent rester
# cohérents, d'où la constante unique.
#
# ⚠️ Ce taux n'est utilisé QUE lorsque Stripe ne calcule pas la TVA lui-même
# (`automatic_tax.enabled` faux). Dès que Stripe Tax est activé dans le
# Dashboard, la TVA réelle vient de Stripe : 21 % en Belgique, 19 % en
# Allemagne, 0 % en autoliquidation B2B intra-UE ou hors UE. Appliquer 20 %
# en dur à ces cas produirait des factures Axonaut fausses.
TVA_RATE = 20

# Produits Axonaut FIXES (créés le 02/11/2026) : chaque ligne de facture pointe
# vers l'un des deux. Avant, chaque facture créait un produit à la volée,
# toujours typé « Marchandise », licences comprises : impossible de séparer
# l'achat-revente des prestations dans la compta.
#   - Interface : type Marchandise (achat-revente, compte 707)
#   - Licence   : type Service     (prestation, compte 706)
# Le type se pose par `product_type` (706 = Service), PAS par `type`, ignoré
# en silence par l'API.
AXONAUT_PRODUCT_INTERFACE = 40429018
AXONAUT_PRODUCT_LICENCE   = 40429022

# Ventilation d'un pack : la part « interface » vaut le prix de l'interface
# vendue seule (69 € TTC), rapportée au prix catalogue du pack. On l'applique
# en PROPORTION du montant réellement encaissé : avec un code promo, la remise
# se répartit sur les deux lignes au lieu de tomber toute sur la licence.
INTERFACE_PRIX_TTC = 69.0
_PACK_PRIX_TTC = {"pack_2m": 99.0, "pack_1a": 199.0, "pack_vie": 399.0}

# Nom du champ « numéro de TVA intracommunautaire » sur une société Axonaut.
# ⚠️ Axonaut ignore SILENCIEUSEMENT les champs qu'il ne connaît pas - c'est ce
# qui avait fait disparaître l'adresse client pendant des mois (cf.
# _axonaut_get_or_create_company). Le nom exact n'étant pas documenté
# publiquement, `_axonaut_verify_vat()` relit la fiche après écriture et log le
# vrai nom du champ si celui-ci est faux. Corriger ici le cas échéant.
#
# Valeur vérifiée sur l'API le 26/08/2026 (GET /companies, 176 fiches) : le
# champ s'appelle bien `intracommunity_number`. `vat_number`, la valeur posée
# ici jusque-là, n'existe dans AUCUNE fiche - tout numéro de TVA envoyé sous ce
# nom était accepté « 200 OK » puis jeté. Le garde-fou `_axonaut_verify_vat()`
# ne l'a jamais signalé parce qu'aucun acheteur ne fournissait de numéro : la
# collecte des identifiants fiscaux n'était pas activée sur les Payment Links.
AXONAUT_VAT_FIELD = "intracommunity_number"

# Durée des plans en jours
_PLAN_DAYS = {
    "monthly":  31,
    "annual":   366,
    "lifetime": 36500,  # ~100 ans
}

# Jours de grâce accordés après un échec de paiement (le temps que Stripe
# relance et que le client mette sa carte à jour) avant coupure de la licence.
_GRACE_DAYS = 7


# ===========================================================================
# STRIPE HELPERS
# ===========================================================================

def _stripe_call(req: urllib.request.Request) -> dict:
    """Exécute un appel Stripe en remontant le message d'erreur de l'API.

    urllib n'expose que « HTTP Error 403: Forbidden » et jette le corps de la
    réponse - or c'est lui qui nomme la permission manquante sur la clé
    restreinte ou l'objet introuvable. Sans ce corps, les logs des Cloud
    Functions ne permettent pas de diagnostiquer une panne côté Stripe.
    """
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            err = (json.loads(e.read().decode("utf-8", "replace")) or {}).get("error") or {}
            detail = err.get("message") or err.get("code") or ""
        except Exception:
            pass
        path = req.full_url.split("/v1", 1)[-1]
        raise RuntimeError(f"HTTP {e.code} sur {path}" + (f" - {detail}" if detail else "")) from None


def _stripe_get(path: str) -> dict:
    """GET vers l'API Stripe."""
    import base64
    url = f"https://api.stripe.com/v1{path}"
    token = base64.b64encode(f"{_stripe_secret_key()}:".encode()).decode()
    req = urllib.request.Request(url, headers={"Authorization": f"Basic {token}"})
    return _stripe_call(req)


def _stripe_post(path: str, params: dict) -> dict:
    """POST vers l'API Stripe (x-www-form-urlencoded)."""
    import base64
    url = f"https://api.stripe.com/v1{path}"
    token = base64.b64encode(f"{_stripe_secret_key()}:".encode()).decode()
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(
        url, data=data,
        headers={"Authorization": f"Basic {token}", "Content-Type": "application/x-www-form-urlencoded"}
    )
    return _stripe_call(req)


def _verify_stripe_signature(payload: bytes, sig_header: str) -> bool:
    """Vérifie la signature HMAC-SHA256 du webhook Stripe."""
    secret = _stripe_webhook_secret()
    if not secret:
        print("[Webhook] STRIPE_WEBHOOK_SECRET non configuré - vérification ignorée (DANGER)")
        return True   # permet de déboguer sans bloquer ; à remettre à False en prod
    try:
        parts = dict(item.split("=", 1) for item in sig_header.split(","))
        timestamp = parts.get("t", "")
        v1        = parts.get("v1", "")
        signed    = timestamp.encode() + b"." + payload
        expected  = hmac.new(
            secret.encode(), signed, hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(expected, v1)
    except Exception as e:
        print(f"[Webhook] Erreur vérification signature : {e}")
        return False


def _get_plan_type(price_id: str) -> str:
    if price_id == _stripe_price_monthly():
        return "monthly"
    if price_id == _stripe_price_annual():
        return "annual"
    if price_id == _stripe_price_lifetime():
        return "lifetime"
    return "monthly"


def _get_plan_price_ttc(plan_type: str) -> float:
    """Montant TTC depuis le price Stripe configuré - fallback quand le montant
    encaissé est absent de l'événement.

    C'est bien du TTC : les prix Stripe sont les montants affichés au client
    (23,99 € = ce qu'il paie), aucune taxe n'est ajoutée au moment du paiement.
    L'ancien nom (`_get_plan_price_ht`) est à l'origine de la facturation
    erronée corrigée le 28/07/2026 - cf. TVA_RATE."""
    _map = {
        "monthly":  _stripe_price_monthly,
        "annual":   _stripe_price_annual,
        "lifetime": _stripe_price_lifetime,
        "pack_2m":  _stripe_price_pack_2m,
        "pack_1a":  _stripe_price_pack_1a,
        "pack_vie": _stripe_price_pack_vie,
        "boitier":  lambda: _cfg("STRIPE_PRICE_BOITIER"),
        "pass_light": lambda: _cfg("STRIPE_PRICE_PASS_LIGHT", _PRICE_PASS_LIGHT),
        "pass_light_1000": lambda: _cfg("STRIPE_PRICE_PASS_LIGHT_1000", _PRICE_PASS_LIGHT_1000),
        "pass_light_2500": lambda: _PASS_LIGHT_GRANDS["pass_light_2500"][1],
        "pass_light_5000": lambda: _PASS_LIGHT_GRANDS["pass_light_5000"][1],
        "pass_light_10000": lambda: _PASS_LIGHT_GRANDS["pass_light_10000"][1],
    }
    fn = _map.get(plan_type)
    if not fn:
        return 0.0
    try:
        price = _stripe_get(f"/prices/{fn()}")
        cents = price.get("unit_amount") or 0
        return round(cents / 100.0, 2)
    except Exception as e:
        print(f"[_get_plan_price_ttc] {e}")
        return 0.0


def _plan_label(plan_type: str, lang: str = "fr") -> str:
    labels = {
        "fr": {
            "monthly":  "Licence MyStrow - Mensuel",
            "annual":   "Licence MyStrow - Annuel",
            "lifetime": "Licence MyStrow - À vie",
            "pack_2m":  "Pack MyStrow - Interface USB-DMX + licence 2 mois",
            "pack_1a":  "Pack MyStrow - Interface USB-DMX + licence 1 an",
            "pack_vie": "Pack MyStrow - Interface USB-DMX + licence à vie",
            "boitier":  "Interface USB-DMX MyStrow (sans licence)",
            "pass_light": "Pass événement MyStrow Light - 500 téléphones pendant 24 h",
            "pass_light_1000": "Pass événement MyStrow Light - 1000 téléphones pendant 24 h",
            "pass_light_2500": "Pass événement MyStrow Light - 2500 téléphones pendant 24 h",
            "pass_light_5000": "Pass événement MyStrow Light - 5000 téléphones pendant 24 h",
            "pass_light_10000": "Pass événement MyStrow Light - 10000 téléphones pendant 24 h",
        },
        "en": {
            "monthly":  "MyStrow License - Monthly",
            "annual":   "MyStrow License - Annual",
            "lifetime": "MyStrow License - Lifetime",
            "pack_2m":  "MyStrow Pack - USB-DMX interface + 2-month license",
            "pack_1a":  "MyStrow Pack - USB-DMX interface + 1-year license",
            "pack_vie": "MyStrow Pack - USB-DMX interface + lifetime license",
            "boitier":  "MyStrow USB-DMX interface (no license)",
            "pass_light": "MyStrow Light event pass - 500 phones for 24 h",
            "pass_light_1000": "MyStrow Light event pass - 1000 phones for 24 h",
            "pass_light_2500": "MyStrow Light event pass - 2500 phones for 24 h",
            "pass_light_5000": "MyStrow Light event pass - 5000 phones for 24 h",
            "pass_light_10000": "MyStrow Light event pass - 10000 phones for 24 h",
        },
    }
    table   = labels.get(lang, labels["fr"])
    default = "MyStrow License" if lang == "en" else "Licence MyStrow"
    return table.get(plan_type, default)


def _compute_expiry(plan_type: str) -> float:
    return time.time() + _PLAN_DAYS.get(plan_type, 31) * 86400


def _fmt_date(ts: float, lang: str = "fr") -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    if lang == "en":
        return dt.strftime("%B %d, %Y")
    return dt.strftime("%d/%m/%Y")


def _fmt_date_iso(ts: float) -> str:
    """AAAA-MM-JJ - format des attributs de type date chez Brevo.

    Distinct de `_fmt_date`, qui est destine a l'oeil du client et depend de sa
    langue. Envoyer un « 20/08/2026 » francais dans un attribut date de Brevo le
    fait rejeter en silence : l'attribut reste vide, la relance d'expiration ne
    part jamais et rien ne signale l'erreur.

    Rend "" au-dela de 2099, borne haute de Brevo. C'est le cas des licences A
    VIE, dont `expiry_utc` tombe vers 2126 : Brevo ecrete la valeur a
    2099-12-31 sur une mise a jour, mais l'ABANDONNE a la creation - deux
    comportements pour la meme donnee, aucun message. Une licence a vie n'ayant
    pas d'echeance, l'attribut vide est la bonne reponse : la relance
    d'expiration ne doit jamais viser ces clients, et `PLAN=lifetime` reste la
    pour les segmenter.
    """
    try:
        dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return ""
    return "" if dt.year > 2099 else dt.strftime("%Y-%m-%d")


# Locales du navigateur / pays considérés francophones (sinon → anglais).
_FR_COUNTRIES = {"FR", "BE", "CH", "LU", "MC"}


def _detect_lang(locales: list[str] | None = None, country: str | None = None) -> str:
    """Choisit la langue des emails : 'fr' ou 'en'.

    Priorité : locale du navigateur (Stripe Checkout `locale` / `preferred_locales`),
    puis pays de facturation. Défaut 'fr' (produit francophone) quand aucun
    signal n'est disponible - pour ne pas surprendre les clients existants.
    """
    for loc in (locales or []):
        if loc:
            return "fr" if loc.lower().startswith("fr") else "en"
    if country:
        return "fr" if country.upper() in _FR_COUNTRIES else "en"
    return "fr"


def _lang_for_uid(uid: str | None) -> str:
    """Relit la langue stockée sur la licence (events sans locale Stripe)."""
    if not uid:
        return "fr"
    try:
        doc = _get_db().collection("licenses").document(uid).get()
        if doc.exists:
            return (doc.to_dict() or {}).get("lang") or "fr"
    except Exception:
        pass
    return "fr"


# ===========================================================================
# FIREBASE HELPERS
# ===========================================================================

def _get_or_create_user(email: str, password: str) -> tuple[str, bool]:
    """
    Retourne (uid, is_new).
    Crée l'utilisateur Firebase Auth si inexistant.
    """
    _ensure_init()
    try:
        user = auth.get_user_by_email(email)
        return user.uid, False
    except auth.UserNotFoundError:
        user = auth.create_user(email=email, password=password)
        return user.uid, True


def _set_license(
    uid: str,
    email: str,
    plan_type: str,
    expiry_ts: float,
    stripe_customer_id: str = "",
    stripe_subscription_id: str = "",
    lang: str = "",
) -> None:
    """Crée ou met à jour le document Firestore /licenses/{uid}."""
    ref = _get_db().collection("licenses").document(uid)
    doc = ref.get()

    data = {
        "plan":       "license",
        "expiry_utc": expiry_ts,
        "plan_type":  plan_type,
    }

    # Les identifiants Stripe ne sont écrits QUE s'ils sont renseignés.
    #
    # Un champ absent de l'événement reçu ne doit jamais effacer une donnée
    # valide en base : c'est exactement ce qui s'est produit avec
    # `stripe_subscription_id`, vidé au fil des renouvellements pour 14 abonnés
    # actifs (constaté le 12/08/2026) parce que Stripe a sorti `subscription` de
    # la racine de l'objet invoice. La suppression *volontaire* de l'identifiant
    # reste possible, mais elle passe par _revoke_license().
    if stripe_customer_id:
        data["stripe_customer_id"] = stripe_customer_id
    if stripe_subscription_id:
        data["stripe_subscription_id"] = stripe_subscription_id

    # Langue des emails (détectée au checkout) - conservée pour les events suivants.
    if lang:
        data["lang"] = lang

    # Lifetime : licence permanente ET mises à jour à vie. On n'écrit donc plus
    # de updates_until_utc - la limite d'un an a été supprimée de l'offre.

    if doc.exists:
        ref.update(data)
    else:
        # Document neuf : aucune valeur à préserver, on pose les deux champs
        # même vides pour que le schéma reste homogène.
        ref.set({
            "stripe_customer_id":     stripe_customer_id,
            "stripe_subscription_id": stripe_subscription_id,
            **data,
            "email":       email,
            "created_utc": time.time(),
            "machines":    [],
        })


def _boitier_floor(uid: str) -> float:
    """Fin de l'année de licence livrée avec un boîtier USB-DMX (0 si aucune).

    Cette année-là n'est PAS un abonnement : elle est payée une fois, avec le
    matériel. Elle doit donc survivre à tout ce que raconte Stripe ensuite -
    un renouvellement mensuel qui recalculerait `expiry_utc` à J+31, une
    résiliation qui le ramènerait à maintenant. D'où ce plancher, appliqué
    partout où l'échéance est réécrite.
    """
    try:
        doc = _get_db().collection("licenses").document(uid).get()
        if not doc.exists:
            return 0.0
        return float((doc.to_dict() or {}).get("boitier_until_utc", 0) or 0)
    except Exception:
        return 0.0


def _revoke_license(uid: str) -> None:
    """Passe le plan à 'expired' et vide l'ID abonnement.

    Sauf si une année « boîtier » court encore : le client a payé ce matériel,
    résilier son abonnement ne la lui reprend pas.
    """
    floor = _boitier_floor(uid)
    now   = time.time()
    _get_db().collection("licenses").document(uid).update({
        "plan":                   "license" if floor > now else "expired",
        "expiry_utc":             max(now, floor),
        "stripe_subscription_id": "",
    })


def _apply_payment_grace(uid: str, days: int = _GRACE_DAYS) -> None:
    """Échec de paiement : prolonge l'accès de `days` jours sans couper.

    On garde plan='license' et on repousse expiry_utc à maintenant + `days`,
    sans jamais raccourcir une expiration déjà plus lointaine (ex: annuel).
    """
    ref = _get_db().collection("licenses").document(uid)
    doc = ref.get()
    if not doc.exists:
        return
    current     = float((doc.to_dict() or {}).get("expiry_utc", 0) or 0)
    grace_until = time.time() + days * 86400
    ref.update({
        "plan":       "license",
        "expiry_utc": max(current, grace_until),
    })


def _find_uid_by_customer(customer_id: str) -> str | None:
    """Retrouve l'UID Firebase depuis un stripe_customer_id."""
    docs = (
        _get_db().collection("licenses")
        .where("stripe_customer_id", "==", customer_id)
        .limit(1)
        .get()
    )
    for doc in docs:
        return doc.id
    return None


def _generate_password(length: int = 12) -> str:
    chars = string.ascii_letters + string.digits + "!@#$%"
    return "".join(random.choices(chars, k=length))


# ===========================================================================
# AXONAUT HELPERS
# ===========================================================================

# Taux de TVA normaux des États membres, pour recaler un taux déduit.
# Une facture doit porter un taux LÉGAL : déduire le taux en divisant la TVA
# par le HT donne 20,01 % ou 18,95 % à cause des arrondis au centime, ce qui
# n'existe dans aucun barème. On recale donc sur le taux normal le plus proche
# (ils sont espacés d'au moins 1 point, la tolérance de 0,5 est sans risque).
_TAUX_TVA_UE = (0.0, 17.0, 18.0, 19.0, 20.0, 21.0, 22.0, 23.0, 24.0, 25.0, 27.0)


def _stripe_tax_details(obj: dict) -> tuple[float | None, bool]:
    """(taux de TVA en %, Stripe calcule-t-il la TVA ?) pour une session
    Checkout ou une facture Stripe.

    Le booléen est la clé : il distingue « 0 % parce que c'est une
    autoliquidation B2B » de « 0 % parce que Stripe Tax n'est pas activé ».
    Sans lui, on ne saurait pas s'il faut croire le taux ou retomber sur
    TVA_RATE - et on facturerait 0 % de TVA à toute la France.

    On renvoie un TAUX et non un montant : c'est lui qui doit figurer sur la
    facture, et le HT s'en déduit exactement. L'inverse (HT = TTC − TVA, puis
    taux = TVA / HT) fabrique des taux illégaux.
    """
    enabled = bool((obj.get("automatic_tax") or {}).get("enabled"))

    # 1) Taux annoncé par Stripe, quand la ventilation est présente dans le
    #    payload. C'est la source de vérité : aucun arrondi à recaler.
    for taxes in (((obj.get("total_details") or {}).get("breakdown") or {}).get("taxes"),
                  obj.get("total_taxes"),
                  obj.get("total_tax_amounts")):
        if not isinstance(taxes, list):
            continue
        for entry in taxes:
            if not isinstance(entry, dict):
                continue
            rate = entry.get("rate") or entry.get("tax_rate") or entry.get("tax_rate_details")
            if isinstance(rate, dict):
                pct = rate.get("percentage")
                if pct is None:
                    pct = rate.get("percentage_decimal")
                if pct is not None:
                    try:
                        return round(float(pct), 2), enabled
                    except (TypeError, ValueError):
                        pass

    # 2) Sinon, déduire des montants puis recaler sur un taux normal connu.
    amount_tax = None
    total_details = obj.get("total_details")
    if isinstance(total_details, dict) and total_details.get("amount_tax") is not None:
        amount_tax = total_details["amount_tax"] / 100.0         # Checkout Session
    elif obj.get("tax") is not None:
        amount_tax = obj["tax"] / 100.0                          # Facture, API historique
    elif isinstance(obj.get("total_taxes"), list):               # Facture, API récente
        amount_tax = sum((t.get("amount") or 0) for t in obj["total_taxes"]) / 100.0

    if amount_tax is None:
        return None, enabled

    total = obj.get("amount_total")
    if total is None:
        total = obj.get("amount_paid")
    if total is None:
        return None, enabled
    ttc = total / 100.0
    ht = ttc - amount_tax
    if ht <= 0:
        # TTC nul (promo 100 %) ou entièrement taxé : rien à déduire.
        return (0.0 if amount_tax == 0 else None), enabled

    brut = amount_tax / ht * 100.0
    proche = min(_TAUX_TVA_UE, key=lambda t: abs(t - brut))
    return (proche if abs(proche - brut) <= 0.5 else round(brut, 2)), enabled


def _stripe_vat_number(obj: dict) -> str:
    """Numéro de TVA intracommunautaire saisi par le client au paiement.

    Vide tant que la collecte des identifiants fiscaux n'est pas activée sur le
    Payment Link dans le Dashboard Stripe, ou si l'acheteur est un particulier.
    """
    tax_ids = ((obj.get("customer_details") or {}).get("tax_ids")
               or obj.get("customer_tax_ids") or [])
    if not isinstance(tax_ids, list):
        return ""
    for entry in tax_ids:
        if isinstance(entry, dict) and entry.get("value"):
            return str(entry["value"]).replace(" ", "").upper()
    return ""


def _siren_from_vat(vat_number: str) -> str:
    """SIREN déduit d'un numéro de TVA français (`FR` + 2 car. de clé + SIREN).

    Utile pour la facturation électronique : l'annuaire du Portail Public route
    les factures par SIREN, et le SIREN du client devient une mention
    obligatoire. Le collecter séparément est donc inutile pour les clients
    français - il est déjà dans le numéro de TVA.
    """
    value = (vat_number or "").replace(" ", "").upper()
    if value.startswith("FR") and len(value) == 13 and value[4:].isdigit():
        return value[4:]
    return ""


_axonaut_last_status = 0   # code HTTP du dernier appel Axonaut (0 = pas de réponse HTTP)


def _axonaut(method: str, path: str, payload: dict | None = None):
    """Appel générique API Axonaut."""
    global _axonaut_last_status
    _axonaut_last_status = 0
    key = _axonaut_key()
    if not key:
        return None
    url  = f"{AXONAUT_BASE}{path}"
    data = json.dumps(payload).encode() if payload else None
    headers = {"userApiKey": key}
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            _axonaut_last_status = resp.status
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        _axonaut_last_status = e.code
        print(f"[Axonaut] HTTP {e.code} - {path}")
        return None
    except Exception as e:
        print(f"[Axonaut] Erreur - {e}")
        return None


def _axonaut_verify_vat(company_id: int, expected: str) -> None:
    """Relit la société et vérifie que le numéro de TVA a bien été enregistré.

    Axonaut répond « 200 OK » même quand il ignore un champ inconnu : un POST
    réussi ne prouve donc RIEN. On relit la fiche, et si la valeur n'en ressort
    pas on log les champs réellement disponibles, pour corriger
    AXONAUT_VAT_FIELD sans avoir à deviner.
    """
    if not company_id or not expected:
        return
    fresh = _axonaut("GET", f"/companies/{company_id}")
    if not isinstance(fresh, dict):
        return
    for key, value in fresh.items():
        if isinstance(value, str) and value.replace(" ", "").upper() == expected:
            if key != AXONAUT_VAT_FIELD:
                print(f"[Axonaut] TVA enregistree dans le champ « {key} » et non "
                      f"« {AXONAUT_VAT_FIELD} » - corriger AXONAUT_VAT_FIELD")
            else:
                print(f"[Axonaut] TVA client enregistree : {expected}")
            return
    print(f"[Axonaut] ⚠️ Numero de TVA « {expected} » NON enregistre : le champ "
          f"« {AXONAUT_VAT_FIELD} » est probablement inconnu d'Axonaut. "
          f"Champs disponibles : {sorted(fresh.keys())}")


def _axonaut_get_or_create_company(email: str, name: str, address: dict | None = None,
                                   uid: str | None = None,
                                   vat_number: str = "") -> int | None:
    """Retourne l'ID Axonaut de la société, la crée si inexistante.

    L'ID est mémorisé dans /licenses/{uid}.axonaut_company_id et réutilisé
    aux renouvellements : sans ça, `GET /companies` (paginé / email parfois
    absent du payload liste) ne retrouvait pas la société et en créait une
    NOUVELLE à chaque facture mensuelle.
    """
    # Champs d'adresse au format ATTENDU par Axonaut (address_street, etc.).
    # ⚠️ Bug historique : on envoyait address/zip/city/country → ignorés par
    # Axonaut → aucune facture n'avait l'adresse client.
    addr: dict = {}
    if address:
        if address.get("line1"):       addr["address_street"]   = address["line1"]
        if address.get("postal_code"): addr["address_zip_code"] = address["postal_code"]
        if address.get("city"):        addr["address_city"]     = address["city"]
        if address.get("country"):     addr["address_country"]  = address["country"]
    # Identifiants fiscaux - mentions obligatoires à l'émission des factures
    # électroniques (01/09/2027). L'annuaire du Portail Public route par
    # SIREN/SIRET : sans lui, une facture à un pro français n'est pas routable.
    # Axonaut accepte indifféremment un SIREN (9 chiffres) ou un SIRET (14)
    # dans `siret` - les deux formats coexistent déjà en base.
    if vat_number:
        addr[AXONAUT_VAT_FIELD] = vat_number
        siren = _siren_from_vat(vat_number)
        if siren:
            addr["siret"] = siren
    # ⚠️ Ne PAS tenter d'écrire `isB2C` ici : le champ apparaît en lecture sur
    # `GET /companies` mais l'API l'ignore en écriture, sous ce nom comme sous
    # `is_b2c`, `isb2c`, `b2c` ou `is_B2C` (testé le 26/08/2026 en POST et en
    # PATCH : la fiche revient toujours à `null`). C'est pourtant lui qui, en
    # 2027, sépare la facture électronique de l'e-reporting - il devra donc
    # être posé depuis l'interface Axonaut ou via un futur endpoint.

    # Le numéro de TVA (et le SIREN qu'il contient) est conservé côté licence :
    # il servira de mention obligatoire à l'émission des factures électroniques,
    # y compris pour les clients déjà en base au moment de la bascule.
    if uid and vat_number:
        try:
            _get_db().collection("licenses").document(uid).set(
                {"vat_number": vat_number, "siren": _siren_from_vat(vat_number)},
                merge=True,
            )
        except Exception as e:
            print(f"[Firebase] Sauvegarde du numero de TVA ignoree : {e}")

    def _patch_addr(cid) -> None:
        """Met à jour l'adresse (et la TVA) d'une société existante - backfill
        des clients créés avant la collecte du numéro."""
        if addr and cid:
            _axonaut("PATCH", f"/companies/{cid}", addr)
            _axonaut_verify_vat(cid, vat_number)

    # 1) ID déjà mémorisé pour cet utilisateur → réutilisation directe
    lic_ref = None
    if uid:
        try:
            lic_ref = _get_db().collection("licenses").document(uid)
            snap = lic_ref.get()
            lic_data = (snap.to_dict() or {}) if snap.exists else {}
            # SIRET saisi dans l'espace compte (update_billing_info) : l'adresse
            # vient alors de l'annuaire INSEE et fait foi - l'adresse de carte
            # Stripe ne doit pas l'écraser à chaque renouvellement.
            if lic_data.get("billing_siret"):
                for k in ("address_street", "address_zip_code",
                          "address_city", "address_country"):
                    addr.pop(k, None)
                addr["siret"] = lic_data["billing_siret"]
                for src, dst in (("billing_street", "address_street"),
                                 ("billing_zip",    "address_zip_code"),
                                 ("billing_city",   "address_city")):
                    if lic_data.get(src):
                        addr[dst] = lic_data[src]
                addr["address_country"] = "FR"
                if lic_data.get("billing_company_name"):
                    name = lic_data["billing_company_name"]
            if snap.exists:
                cached = lic_data.get("axonaut_company_id")
                if cached:
                    print(f"[Axonaut] Societe reutilisee (cache) : id={cached}")
                    _patch_addr(cached)
                    return int(cached)
        except Exception as e:
            print(f"[Axonaut] Lecture cache company_id ignoree : {e}")

    # 2) Recherche par email (best-effort, 1re page)
    company_id = None
    result = _axonaut("GET", "/companies")
    if isinstance(result, list):
        email_lower = email.lower()
        for company in result:
            contacts = company.get("contacts") or []
            if isinstance(contacts, list):
                for c in contacts:
                    if (c.get("email") or "").lower() == email_lower:
                        company_id = company["id"]
                        break
            if company_id is None and (company.get("email") or "").lower() == email_lower:
                company_id = company["id"]
            if company_id is not None:
                print(f"[Axonaut] Societe trouvee : id={company_id}")
                _patch_addr(company_id)
                break

    # 3) Création si rien trouvé
    if company_id is None:
        payload: dict = {
            "name":  name or email.split("@")[0],
            "email": email,
        }
        payload.update(addr)
        created = _axonaut("POST", "/companies", payload)
        if created:
            company_id = created.get("id")
            print(f"[Axonaut] Societe creee : id={company_id}")
            _axonaut_verify_vat(company_id, vat_number)

    # 4) Mémoriser l'ID pour les prochaines factures de cet utilisateur
    if company_id and lic_ref is not None:
        try:
            lic_ref.set({"axonaut_company_id": int(company_id)}, merge=True)
        except Exception as e:
            print(f"[Axonaut] Sauvegarde company_id ignoree : {e}")

    return company_id


def _axonaut_register_payment(invoice_id: int, amount_ttc: float, reference: str,
                              nature: int = 4) -> None:
    """Enregistre un paiement sur une facture Axonaut → la passe en « payée ».

    Endpoint : POST /payments (schéma invoicePayment.post).
    nature : 1=Prélèvement, 2=Virement, 3=Chèque, 4=Carte bancaire, 5=Espèces, 6=Autre.
    Stripe = carte bancaire → nature 4. Le montant est le TTC réellement encaissé,
    pour que la somme des paiements couvre le total TTC et solde la facture.
    """
    if not invoice_id or not amount_ttc:
        print(f"[Axonaut] Paiement non enregistré (invoice_id={invoice_id}, montant={amount_ttc})")
        return
    # Axonaut exige un ISO8601 complet (date + heure + fuseau) pour le champ
    # `date` du schéma invoicePayment.post - une date seule "YYYY-MM-DD" est
    # rejetée (HTTP 4xx) et la facture reste impayée.
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")  # 2026-06-02T12:34:56+00:00
    payload = {
        "invoice_id": invoice_id,
        "amount":     round(amount_ttc, 2),
        "date":       now_iso,
        "nature":     nature,                  # 4 = CB (Stripe), 6 = Autre (avoir)
        "reference":  (reference or "Stripe")[:30],
    }
    # Une facture tout juste créée peut rester « introuvable » (HTTP 404) chez
    # Axonaut pendant quelques secondes : le paiement était alors refusé et la
    # facture restait « à payer » alors que Stripe avait encaissé (14/11/2026,
    # facture F20261114-11163). On réessaie UNIQUEMENT sur 404 : une autre
    # erreur (timeout notamment) a pu enregistrer le paiement côté Axonaut, et
    # le renvoyer créerait un double encaissement.
    result = None
    for delay in (0, 2, 4, 8):          # 1 essai + 3 reprises, 14 s au plus
        if delay:
            print(f"[Axonaut] Facture {invoice_id} pas encore visible (404), "
                  f"nouvel essai dans {delay} s")
            time.sleep(delay)
        result = _axonaut("POST", "/payments", payload)
        if result or _axonaut_last_status != 404:
            break
    if result:
        print(f"[Axonaut] Paiement enregistré : invoice_id={invoice_id} montant={round(amount_ttc, 2)} € TTC")
    else:
        print(f"[Axonaut] Échec enregistrement paiement (invoice_id={invoice_id})")


def _axonaut_invoice_exists(uid: str, stripe_ref: str) -> bool:
    """Une facture porte-t-elle déjà cette référence Stripe ?

    On ne regarde que les factures (`type == "invoice"`) : un avoir porte la
    référence de la charge remboursée et ne doit pas empêcher une refacturation.
    En cas d'erreur de lecture on répond False - bloquer une facture légitime
    coûte plus cher qu'un doublon, qui se voit et se corrige.
    """
    try:
        docs = (_get_db().collection("licenses").document(uid)
                .collection("invoices")
                .where("stripe_ref", "==", stripe_ref).limit(1).get())
        return any((d.to_dict() or {}).get("type", "invoice") == "invoice"
                   for d in docs)
    except Exception as e:
        print(f"[Axonaut] Controle anti-doublon impossible ({e}) - on continue")
        return False


def _invoice_lines(plan_type: str, price_ht: float, tax_rate: float,
                   sign: int = 1, quantity: int = 1) -> list[dict]:
    """Lignes Axonaut d'une vente : marchandise et service séparés.

    `price_ht` est le HT TOTAL de la vente. Pour un pack, il est coupé en deux
    lignes dont la somme retombe EXACTEMENT sur ce total (la licence prend le
    reste) : le TTC recalculé par Axonaut reste égal à l'encaissement Stripe.
    `sign = -1` pour un avoir (quantité négative, comme dans l'interface).
    """
    interface = {"id": AXONAUT_PRODUCT_INTERFACE, "tax_rate": tax_rate}
    licence   = {"id": AXONAUT_PRODUCT_LICENCE,   "tax_rate": tax_rate}

    if plan_type == "boitier":
        q = max(1, int(quantity or 1))
        name = _plan_label("boitier")
        if q > 1 and round(round(price_ht / q, 2) * q, 2) != round(price_ht, 2):
            q, name = 1, f"{name} × {quantity}"   # évite un écart d'arrondi
        return [{**interface, "name": name, "quantity": sign * q,
                 "price": round(price_ht / q, 2)}]

    if plan_type in _PACK_PRIX_TTC:
        part = INTERFACE_PRIX_TTC / _PACK_PRIX_TTC[plan_type]
        ht_interface = round(price_ht * part, 2)
        ht_licence   = round(price_ht - ht_interface, 2)
        duree = {"pack_2m": "2 mois", "pack_1a": "1 an", "pack_vie": "à vie"}[plan_type]
        return [
            {**interface, "name": "Interface USB-DMX MyStrow (Pack MyStrow)",
             "quantity": sign, "price": ht_interface},
            {**licence, "name": f"Licence MyStrow - {duree} (Pack MyStrow)",
             "quantity": sign, "price": ht_licence},
        ]

    return [{**licence, "name": _plan_label(plan_type),
             "quantity": sign, "price": round(price_ht, 2)}]


def _axonaut_check_lines(invoice_id: int, lines: list[dict]) -> None:
    """Relit la facture : chaque ligne doit pointer vers le produit fixe voulu.

    Axonaut répond 200 même quand il ignore un champ : si `id` n'était pas
    pris en compte, il recréerait un produit « Marchandise » par facture et la
    séparation marchandise/service serait perdue sans aucun message.
    """
    try:
        data = _axonaut("GET", f"/invoices/{invoice_id}") or {}
        got = [l.get("product_id") for l in data.get("invoice_lines") or []]
        want = [l["id"] for l in lines]
        if got != want:
            print(f"[Axonaut] ⚠️ Facture {invoice_id} : produits {got} au lieu de "
                  f"{want} - ventilation marchandise/service à reprendre à la main")
    except Exception as e:
        print(f"[Axonaut] Relecture facture {invoice_id} impossible : {e}")


def _axonaut_create_invoice(
    company_id: int,
    plan_type: str,
    amount_ttc: float | None,
    stripe_ref: str,
    uid: str = "",
    tax_rate_stripe: float | None = None,
    stripe_tax: bool = False,
    quantity: int = 1,
) -> str | None:
    """Crée une facture dans Axonaut et stocke le lien dans Firestore.

    Renvoie le lien PDF public de la facture (None si elle n'est pas créée).

    `amount_ttc` est le montant réellement encaissé par Stripe, donc du TTC :
    c'est le prix affiché au client (23,99 €). Axonaut, lui, attend un prix
    unitaire HORS TAXES et rajoute la TVA par-dessus. Passer le TTC tel quel
    dans `price` produisait « 23,99 € HT / 28,79 € TTC » - le client payait
    23,99 € et la facture en annonçait 28,79 €."""
    # Deuxième ligne de défense derrière `_claim_stripe_event` : une même
    # référence Stripe ne doit jamais produire deux factures. Le verrou
    # d'événement couvre le rejeu de webhook ; celui-ci couvre tout le reste
    # (renvoi manuel depuis le Dashboard, deux événements distincts portant le
    # même encaissement) et protège directement l'argent.
    if uid and stripe_ref and _axonaut_invoice_exists(uid, stripe_ref):
        print(f"[Axonaut] Facture deja emise pour {stripe_ref} - creation ignoree")
        return
    if not company_id:
        print("[Axonaut] company_id manquant - facture non creee")
        return
    # `None` seulement, jamais `not amount_ttc` : avec un code promo à 100 %,
    # le montant encaissé vaut légitimement 0 € et le repli sur le tarif du
    # plan facturerait le prix fort une commande offerte.
    if amount_ttc is None:
        amount_ttc = _get_plan_price_ttc(plan_type)
        # Le tarif de repli est un TTC catalogue français : le taux lu sur
        # Stripe se rapportait à un AUTRE encaissement. On repasse en TVA_RATE.
        tax_rate_stripe, stripe_tax = None, False
        print(f"[Axonaut] montant absent → fallback Stripe price : {amount_ttc} € TTC")

    if stripe_tax and tax_rate_stripe is not None:
        # Stripe Tax actif : le taux est celui du pays du client - 0 % en
        # autoliquidation B2B intra-UE ou hors UE.
        tax_rate = tax_rate_stripe
        tax_origin = "Stripe Tax"
    else:
        # Stripe ne calcule pas la TVA : comportement historique, tout est
        # réputé français et le prix affiché est TTC.
        tax_rate = float(TVA_RATE)
        tax_origin = f"defaut {TVA_RATE} %"

    # Le HT se DÉDUIT du taux, jamais l'inverse : c'est ce qui garantit que le
    # taux imprimé sur la facture est un taux légal et que le TTC retombe au
    # centime sur le montant encaissé.
    price_ht = round(amount_ttc / (1 + tax_rate / 100.0), 2)

    # Axonaut recalcule le TTC à partir de `price` et `tax_rate`. Si l'arrondi
    # le fait diverger du montant réellement encaissé, le paiement enregistré
    # ne solde pas la facture et elle reste « partiellement payée ».
    rebuilt_ttc = round(price_ht * (1 + tax_rate / 100.0), 2)
    if abs(rebuilt_ttc - round(amount_ttc, 2)) > 0.01:
        print(f"[Axonaut] ⚠️ Ecart d'arrondi TVA : facture reconstituee "
              f"{rebuilt_ttc} € vs encaisse {round(amount_ttc, 2)} €")

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    lines = _invoice_lines(plan_type, price_ht, tax_rate, quantity=quantity)
    print(f"[Axonaut] Création facture - plan={plan_type} "
          f"{price_ht} € HT + {tax_rate} % TVA ({tax_origin}) "
          f"= {round(amount_ttc, 2)} € TTC company_id={company_id} "
          f"lignes={[(l['name'], l['price']) for l in lines]}")
    result = _axonaut("POST", "/invoices", {
        "company_id":     company_id,
        "reference":      (stripe_ref or "")[:30],
        "reference_date": today,
        "theme_id":       339036,   # MYSTROW
        "products":       lines,
    })
    if not result:
        print("[Axonaut] Facture non creee (voir erreur ci-dessus)")
        return

    invoice_id = result.get("id")
    _axonaut_check_lines(invoice_id, lines)
    invoice_url = _axonaut_public_pdf_url(invoice_id, result)
    print(f"[Axonaut] Facture creee : id={invoice_id}")

    # Encaisse la facture avec le montant RÉELLEMENT prélevé par Stripe.
    # Avant : amount * 1,20 - on enregistrait 28,79 € alors que la banque
    # n'avait encaissé que 23,99 €, soit 4,80 € d'écart par facture.
    _axonaut_register_payment(invoice_id, round(amount_ttc, 2), stripe_ref)

    if uid:
        try:
            _get_db().collection("licenses").document(uid) \
                .collection("invoices").add({
                    "date":        today,
                    "amount_eur":  round(amount_ttc, 2),   # TTC payé (inchangé)
                    "amount_ht":   price_ht,
                    "amount_tax":  round(round(amount_ttc, 2) - price_ht, 2),
                    "tax_rate":    tax_rate,
                    "plan":        plan_type,
                    "invoice_url": invoice_url,
                    "axonaut_id":  invoice_id,
                    # Refs Stripe + numero lisible : sans elles, un
                    # remboursement ne saurait PAS quelle facture crediter.
                    "stripe_ref":     stripe_ref or "",
                    "axonaut_number": (result or {}).get("number") or "",
                    "type":           "invoice",
                })
            print(f"[Firebase] Facture stockée pour uid={uid}")
        except Exception as e:
            print(f"[Firebase] Erreur stockage facture : {e}")
    return invoice_url


def _axonaut_public_pdf_url(invoice_id: int, result: dict | None = None) -> str:
    """Lien PDF de la facture ouvrable par le CLIENT, sans compte Axonaut.

    `https://axonaut.com/invoice/{id}` (l'ancien repli, stocké pour toutes les
    factures jusqu'au 04/11/2026) mène à l'interface Axonaut : le client tombe
    sur une page de connexion. Seul `public_path` est public.
    """
    url = (result or {}).get("public_path") or ""
    if not url and invoice_id:
        url = ((_axonaut("GET", f"/invoices/{invoice_id}") or {})
               .get("public_path") or "")
    return url or (f"https://axonaut.com/invoice/{invoice_id}" if invoice_id else "")


def _axonaut_invoice_number(invoice_id: int) -> str:
    """Numero lisible d'une facture Axonaut (« F20260824-10888 »)."""
    if not invoice_id:
        return ""
    data = _axonaut("GET", f"/invoices/{invoice_id}")
    return (data or {}).get("number") or ""


def _find_invoice_to_credit(uid: str, refs: set) -> dict:
    """Retrouve, parmi les factures du client, celle que le remboursement solde.

    On matche d'abord sur la reference Stripe (`stripe_ref`) : c'est le seul
    lien certain entre un encaissement et sa facture. Les factures emises avant
    l'ajout de ce champ n'en ont pas - on retombe alors sur la plus recente, de
    loin le cas le plus frequent (on rembourse ce qu'on vient de prelever),
    mais on le DIT dans les logs : un avoir adosse a la mauvaise facture se
    rattrape a la main, encore faut-il savoir qu'il faut le rattraper.
    """
    docs = list(_get_db().collection("licenses").document(uid)
                .collection("invoices").get())
    rows = []
    for d in docs:
        data = d.to_dict() or {}
        if (data.get("type") or "invoice") != "invoice":
            continue          # ne jamais crediter un avoir
        rows.append(data)
        if refs and (data.get("stripe_ref") or "") in refs:
            return data
    if not rows:
        return {}
    rows.sort(key=lambda r: (r.get("date") or ""), reverse=True)
    print(f"[Avoir] Aucune facture ne porte {sorted(refs)} - repli sur la plus "
          f"recente ({rows[0].get('axonaut_number') or rows[0].get('axonaut_id')})")
    return rows[0]


def _axonaut_create_credit_note(
    company_id: int,
    plan_type: str,
    amount_ttc: float,
    tax_rate: float,
    origin_number: str = "",
    uid: str = "",
    stripe_ref: str = "",
) -> dict:
    """Emet un AVOIR Axonaut apres un remboursement Stripe.

    L'API v2 n'expose AUCUN endpoint « avoir ». Dans ce compte, un avoir est
    une facture dont les lignes portent une quantite NEGATIVE, avec la mention
    « Avoir sur facture : #<numero> » et un paiement negatif qui la solde :
    c'est exactement ce que produit le bouton « Creer un avoir » de l'interface
    (releve sur les avoirs deja au dossier). On reproduit ce schema a
    l'identique pour que l'export comptable reste homogene.

    `amount_ttc` est le montant REMBOURSE - donc du TTC, remboursement partiel
    compris. Le HT se deduit du taux, jamais l'inverse, pour que le TTC
    reconstitue retombe au centime sur ce que Stripe a rendu au client.
    """
    if not company_id:
        print("[Avoir] company_id manquant - avoir non cree")
        return {}
    if not amount_ttc:
        print("[Avoir] montant nul - avoir non cree")
        return {}

    tax_rate = float(TVA_RATE if tax_rate is None else tax_rate)
    price_ht = round(abs(amount_ttc) / (1 + tax_rate / 100.0), 2)
    today    = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    mention  = (f"Avoir sur facture : #{origin_number}" if origin_number
                else "Avoir - remboursement Stripe")

    print(f"[Avoir] Creation - {price_ht} EUR HT + {tax_rate} % TVA "
          f"= -{round(abs(amount_ttc), 2)} EUR TTC "
          f"company_id={company_id} origine={origin_number or '?'}")

    result = _axonaut("POST", "/invoices", {
        "company_id":         company_id,
        "reference":          (stripe_ref or "")[:30],
        "reference_date":     today,
        "theme_id":           339036,   # MYSTROW
        "mandatory_mentions": mention,
        # La quantite est negative, PAS le prix : c'est la forme qu'ont les
        # avoirs deja au dossier, et celle que l'export compta attend. Memes
        # produits fixes que la facture : l'avoir d'une licence diminue les
        # prestations, celui d'une interface les ventes de marchandises.
        "products": _invoice_lines(plan_type, price_ht, tax_rate, sign=-1),
    })
    if not result or not result.get("id"):
        print("[Avoir] Echec creation (voir erreur ci-dessus)")
        return {}

    credit_id  = result.get("id")
    credit_num = result.get("number") or _axonaut_invoice_number(credit_id)
    credit_url = (result.get("public_path") or result.get("pdf_url")
                  or result.get("customer_portal_url")
                  or f"https://axonaut.com/invoice/{credit_id}")
    print(f"[Avoir] Cree : id={credit_id} numero={credit_num}")

    # Paiement NEGATIF : sans lui l'avoir reste « a payer » et le solde du
    # client ne revient jamais a zero.
    _axonaut_register_payment(
        credit_id, -round(abs(amount_ttc), 2),
        (f"Annule #{origin_number}" if origin_number else "Remboursement Stripe"),
        nature=6,                      # Autre - ce n'est pas un encaissement CB
    )

    if uid:
        try:
            _get_db().collection("licenses").document(uid) \
                .collection("invoices").add({
                    "date":        today,
                    # Negatif : la page « Mon compte » liste l'avoir sous la
                    # facture d'origine, montant en moins. Le client voit ce
                    # qu'on lui a rendu sans avoir a le demander.
                    "amount_eur":  -round(abs(amount_ttc), 2),
                    "amount_ht":   -price_ht,
                    "amount_tax":  -round(round(abs(amount_ttc), 2) - price_ht, 2),
                    "tax_rate":    tax_rate,
                    "plan":        plan_type,
                    "invoice_url": credit_url,
                    "axonaut_id":  credit_id,
                    "axonaut_number": credit_num,
                    "stripe_ref":  stripe_ref or "",
                    "type":        "credit_note",
                    "origin_number": origin_number or "",
                })
        except Exception as e:
            print(f"[Avoir] Erreur stockage Firestore : {e}")

    return {"id": credit_id, "number": credit_num, "url": credit_url}


def _already_credited(uid: str, charge_id: str) -> float:
    """Somme des remboursements deja passes en avoir pour cette charge Stripe.

    Les avoirs en echec (`status == "error"`) ne comptent PAS : ils n'existent
    dans aucune compta, et le prochain evenement Stripe doit pouvoir les
    rattraper.
    """
    if not charge_id:
        return 0.0
    total = 0.0
    for d in (_get_db().collection("licenses").document(uid)
              .collection("refunds").get()):
        data = d.to_dict() or {}
        if data.get("stripe_charge_id") != charge_id:
            continue
        if data.get("status") == "error":
            continue
        total += float(data.get("amount_eur") or 0)
    return round(total, 2)


def _on_charge_refunded(charge: dict) -> None:
    """Remboursement Stripe - emet l'avoir Axonaut correspondant.

    Ne touche PAS a la licence : un remboursement suit presque toujours une
    annulation deja traitee par _on_subscription_deleted, et couper l'acces sur
    un simple geste commercial (remboursement partiel, dedommagement) serait
    une mauvaise surprise pour un client qui paie toujours.

    Idempotent par remboursement : Stripe peut rejouer l'evenement, et deux
    avoirs pour un seul remboursement, ca se repare a la main dans la compta.
    Chaque `re_...` traite laisse une trace dans licenses/{uid}/refunds.
    """
    customer_id = _id_of(charge.get("customer"))
    uid = _find_uid_by_customer(customer_id)
    if not uid:
        print(f"[charge.refunded] UID introuvable pour customer {customer_id} "
              f"- AVOIR A CREER A LA MAIN")
        return

    db = _get_db()

    refunds = ((charge.get("refunds") or {}).get("data")) or []
    if not refunds:
        # `refunds` est « expandable » : sur les versions recentes de l'API,
        # l'objet Charge du webhook ne la contient PLUS (c'est ce que dit la
        # doc quand elle renvoie vers refund.created « for information about
        # the refund »). Il ne reste que le CUMUL rembourse - on credite donc
        # la difference avec ce qui est deja passe en avoir sur cette charge :
        # sans ca, un 2e remboursement partiel serait avale par la cle
        # d'idempotence, et un rejeu du meme evenement ferait un doublon.
        cumul = (charge.get("amount_refunded") or 0) / 100.0
        delta = round(cumul - _already_credited(uid, charge.get("id", "")), 2)
        if delta <= 0:
            print(f"[charge.refunded] {charge.get('id','')} - {cumul} EUR deja "
                  f"credites, rien a faire")
            return
        # La cle porte le cumul : deux remboursements partiels successifs sur
        # la meme charge donnent deux cles differentes, un rejeu la meme.
        refunds = [{"id": f"chg_{charge.get('id', '')}_"
                          f"{charge.get('amount_refunded') or 0}",
                    "amount": int(round(delta * 100))}]

    lic = (db.collection("licenses").document(uid).get().to_dict()) or {}
    company_id = int(lic.get("axonaut_company_id") or 0)

    refs = {r for r in (_id_of(charge.get("invoice")),
                        _id_of(charge.get("payment_intent"))) if r}
    inv  = _find_invoice_to_credit(uid, refs)
    origin_number = (inv.get("axonaut_number")
                     or _axonaut_invoice_number(int(inv.get("axonaut_id") or 0)))

    for r in refunds:
        rid    = r.get("id") or ""
        amount = (r.get("amount") or 0) / 100.0
        if not rid or not amount:
            continue
        if (r.get("status") or "succeeded") != "succeeded":
            print(f"[charge.refunded] {rid} statut={r.get('status')} - ignore")
            continue

        marker = (db.collection("licenses").document(uid)
                    .collection("refunds").document(rid))
        seen = marker.get()
        if seen.exists and (seen.to_dict() or {}).get("status") != "error":
            print(f"[charge.refunded] {rid} deja traite - pas de second avoir")
            continue
        # Marqueur pose AVANT l'appel Axonaut : en cas de rejeu simultane,
        # mieux vaut un avoir manquant (hurlant dans les logs) qu'un doublon
        # dans la comptabilite.
        marker.set({
            "stripe_refund_id": rid,
            "stripe_charge_id": charge.get("id", ""),
            "amount_eur":       round(amount, 2),
            "date":             datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "created_utc":      time.time(),
            "status":           "pending",
        })

        credit = _axonaut_create_credit_note(
            company_id,
            inv.get("plan") or lic.get("plan_type") or "monthly",
            amount,
            inv.get("tax_rate"),
            origin_number=origin_number,
            uid=uid,
            stripe_ref=(_id_of(charge.get("payment_intent"))
                        or _id_of(charge.get("invoice")) or ""),
        )
        marker.set({
            "status":         "done" if credit else "error",
            "axonaut_id":     credit.get("id") or 0,
            "axonaut_number": credit.get("number") or "",
            "origin_number":  origin_number or "",
        }, merge=True)
        if credit:
            print(f"[charge.refunded] {rid} - avoir {credit.get('number')} "
                  f"de -{round(amount, 2)} EUR sur #{origin_number or '?'}")
        else:
            print(f"[charge.refunded] {rid} - AVOIR NON CREE, a faire a la main "
                  f"(client {lic.get('email', '')}, {round(amount, 2)} EUR)")


# ===========================================================================
# EMAIL HELPERS
# ===========================================================================

_EMAIL_BASE = """\
<!DOCTYPE html><html lang="{lang}"><head><meta charset="utf-8">
<style>
  body{{margin:0;padding:0;background:#f4f4f4;font-family:'Segoe UI',Arial,sans-serif;}}
  .wrap{{max-width:560px;margin:32px auto;background:#1a1a1a;border-radius:8px;overflow:hidden;}}
  .hdr{{background:#111;padding:24px 32px;border-bottom:2px solid #00d4ff;}}
  .hdr h1{{margin:0;color:#00d4ff;font-size:22px;letter-spacing:1px;}}
  .body{{padding:28px 32px;color:#ddd;font-size:14px;line-height:1.7;}}
  .body h2{{color:#fff;font-size:16px;margin-top:0;}}
  .box{{background:#2a2a2a;border-left:3px solid #00d4ff;padding:12px 16px;
        border-radius:4px;margin:16px 0;color:#fff;font-size:13px;}}
  .btn{{display:inline-block;margin:20px 0;padding:12px 28px;background:#00d4ff;
        color:#000;font-weight:bold;text-decoration:none;border-radius:4px;font-size:14px;}}
  .ftr{{background:#111;padding:14px 32px;color:#555;font-size:11px;
        border-top:1px solid #2a2a2a;}}
</style></head><body>
<div class="wrap">
  <div class="hdr"><h1>MyStrow</h1></div>
  <div class="body">{content}</div>
  <div class="ftr">{footer}</div>
</div></body></html>"""

_EMAIL_FOOTER = {
    "fr": ("MyStrow · Logiciel de contrôle lumière professionnel<br>"
           "Cet email est envoyé automatiquement, merci de ne pas y répondre."),
    "en": ("MyStrow · Professional lighting control software<br>"
           "This email is sent automatically, please do not reply."),
}


def _send_email_brevo_api(to: str, subject: str, html: str,
                          raise_on_error: bool = False, bcc: str = "") -> None:
    """Envoi par l'API HTTP de Brevo (`POST /v3/smtp/email`).

    C'est la voie a privilegier depuis une Cloud Function. Le relais SMTP de
    Brevo refuse l'authentification depuis une IP non declaree - `525 5.7.1
    Unauthorized IP address` - et une Cloud Function n'a pas d'IP de sortie
    fixe : la liste blanche est donc intenable. L'API, elle, n'authentifie que
    sur la cle.

    Elle rend en prime un `messageId`, tracable dans les journaux de Brevo. Sans
    lui, un mail non recu ne laissait aucune trace exploitable - c'est ce qui a
    rendu le cas gg@ouiensemble.eu indiagnosticable.
    """
    nom, adresse = parseaddr(_smtp_from())
    corps = {
        "sender":      {"email": adresse, "name": nom or "MyStrow"},
        "to":          [{"email": to}],
        "subject":     subject,
        "htmlContent": html,
    }
    if bcc:
        corps["bcc"] = [{"email": bcc}]
    payload = json.dumps(corps).encode("utf-8")
    req = urllib.request.Request("https://api.brevo.com/v3/smtp/email",
                                 data=payload, method="POST")
    req.add_header("api-key", _brevo_key())
    req.add_header("content-type", "application/json")
    req.add_header("accept", "application/json")
    # Sans User-Agent de navigateur, Cloudflare protege l'API de Brevo et repond
    # « Error 1010: Access denied » en 403 : ca ressemble a une cle invalide.
    req.add_header("User-Agent", "Mozilla/5.0 (compatible; MyStrow/1.0; "
                                 "+https://mystrow.fr)")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            rep = json.loads(r.read() or b"{}")
        print(f"[Email] Envoyé → {to} ({subject}) id={rep.get('messageId','?')}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        print(f"[Email] Erreur Brevo → {to} : HTTP {e.code} {detail}")
        if raise_on_error:
            raise Exception(f"Brevo HTTP {e.code} : {detail}")
    except Exception as e:
        print(f"[Email] Erreur envoi → {to} : {e}")
        if raise_on_error:
            raise


def _send_email(to: str, subject: str, content: str,
                lang: str = "fr", raise_on_error: bool = False, bcc: str = "",
                full_html: bool = False) -> None:
    # `full_html` : `content` est déjà une page complète (mail à sa propre mise
    # en page, ex. relance boîtier) - on ne l'enveloppe pas dans _EMAIL_BASE.
    html = content if full_html else _EMAIL_BASE.format(
        lang=lang,
        content=content,
        footer=_EMAIL_FOOTER.get(lang, _EMAIL_FOOTER["fr"]),
    )

    # Aiguillage explicite plutot que devine : `MAIL_TRANSPORT=brevo_api` bascule
    # sur l'API, tout le reste (defaut) garde le SMTP. Une variable a changer
    # pour revenir en arriere, sans redeploiement de code.
    if _cfg("MAIL_TRANSPORT", "smtp").strip().lower() == "brevo_api":
        _send_email_brevo_api(to, subject, html, raise_on_error, bcc)
        return

    host = _smtp_host()
    if not host:
        print(f"[Email] SMTP_HOST non configuré - email ignoré ({to})")
        return
    msg  = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = _smtp_from()
    msg["To"]      = to
    msg.attach(MIMEText(html, "html", "utf-8"))
    try:
        user = _smtp_user()
        port = _smtp_port()
        ctx  = ssl.create_default_context()

        # Expéditeur d'ENVELOPPE = l'adresse de `SMTP_FROM`, jamais le login.
        # Chez Hostinger les deux étaient la même chaîne, l'amalgame passait
        # inaperçu. Chez Brevo le login est un identifiant technique
        # (…@smtp-brevo.com) qui n'est pas une adresse validée du domaine :
        # l'utiliser comme enveloppe casse l'alignement SPF/DMARC et fait
        # refuser le message par le relais lui-même.
        envelope = parseaddr(_smtp_from())[1] or user

        # 465 = TLS d'emblée (Hostinger) ; 587 = STARTTLS (port recommandé par
        # Brevo). Les deux marchent, on choisit sur le port pour que le
        # changement de prestataire reste un changement de `.env`.
        if port == 465:
            conn = smtplib.SMTP_SSL(host, port, context=ctx, timeout=20)
        else:
            conn = smtplib.SMTP(host, port, timeout=20)
        with conn as smtp:
            if port != 465:
                smtp.starttls(context=ctx)
            smtp.login(user, _smtp_password())
            # Copie cachée : destinataire d'enveloppe seulement, jamais d'en-tête.
            smtp.sendmail(envelope, [to] + ([bcc] if bcc else []), msg.as_string())
        print(f"[Email] Envoyé → {to} ({subject})")
    except Exception as e:
        print(f"[Email] Erreur envoi → {to} : {e}")
        if raise_on_error:
            raise


_DOWNLOAD_URL = "https://github.com/nprieto-ext/MAESTRO/releases/latest/download/MyStrow_Setup.exe"


def _email_welcome(email: str, password: str, expiry_ts: float,
                   plan_type: str, lang: str = "fr", plan_label: str = "") -> None:
    plan = plan_label or _plan_label(plan_type, lang)
    date = _fmt_date(expiry_ts, lang)
    if lang == "en":
        subject = "Welcome to MyStrow - Your login credentials"
        content = f"""
<h2>Welcome to MyStrow!</h2>
<p>Your <b>{plan}</b> license has just been activated.
Here are your credentials:</p>
<div class="box">
  <div style="margin-bottom:10px;">
    ✉️ &nbsp;<b>Email:</b> <span style="color:#aaa;">{email}</span>
  </div>
  <div style="margin-bottom:10px;">
    🔑 &nbsp;<b>Temporary password:</b><br>
    <span style="display:inline-block;margin-top:8px;padding:10px 20px;background:#0d0d0d;
      border:1px solid rgba(0,212,255,0.35);border-radius:8px;
      font-family:Consolas,monospace;font-size:20px;letter-spacing:5px;color:#00d4ff;
      box-shadow:0 0 12px rgba(0,212,255,0.15);">{password}</span>
  </div>
  <div>
    📅 &nbsp;<b>License valid until:</b> {date}
  </div>
</div>
<p>Launch MyStrow, click <b>Log in</b> and enter these credentials.</p>
<p>You can change your password from your account area.</p>
<a class="btn" href="{_DOWNLOAD_URL}">Download MyStrow</a>
"""
    else:
        subject = "Bienvenue sur MyStrow - Vos identifiants de connexion"
        content = f"""
<h2>Bienvenue sur MyStrow !</h2>
<p>Votre licence <b>{plan}</b> vient d'être activée.
Voici vos identifiants :</p>
<div class="box">
  <div style="margin-bottom:10px;">
    ✉️ &nbsp;<b>Email :</b> <span style="color:#aaa;">{email}</span>
  </div>
  <div style="margin-bottom:10px;">
    🔑 &nbsp;<b>Mot de passe temporaire :</b><br>
    <span style="display:inline-block;margin-top:8px;padding:10px 20px;background:#0d0d0d;
      border:1px solid rgba(0,212,255,0.35);border-radius:8px;
      font-family:Consolas,monospace;font-size:20px;letter-spacing:5px;color:#00d4ff;
      box-shadow:0 0 12px rgba(0,212,255,0.15);">{password}</span>
  </div>
  <div>
    📅 &nbsp;<b>Licence valide jusqu'au :</b> {date}
  </div>
</div>
<p>Lancez MyStrow, cliquez sur <b>Se connecter</b> et entrez ces identifiants.</p>
<p>Vous pourrez changer votre mot de passe depuis votre espace compte.</p>
<a class="btn" href="{_DOWNLOAD_URL}">Télécharger MyStrow</a>
"""
    _send_email(email, subject, content, lang=lang)


def _email_renewal(email: str, expiry_ts: float, lang: str = "fr") -> None:
    date = _fmt_date(expiry_ts, lang)
    if lang == "en":
        subject = "MyStrow - License renewed"
        content = f"""
<h2>Your license has been renewed</h2>
<p>Your payment was processed successfully. Your MyStrow license has been extended.</p>
<div class="box">📅 &nbsp;<b>New expiry date:</b> {date}</div>
<p>No action is required on your part. Keep using MyStrow as usual.</p>
"""
    else:
        subject = "MyStrow - Licence renouvelée"
        content = f"""
<h2>Votre licence a été renouvelée</h2>
<p>Votre paiement a bien été traité. Votre licence MyStrow est prolongée.</p>
<div class="box">📅 &nbsp;<b>Nouvelle date d'expiration :</b> {date}</div>
<p>Aucune action de votre part n'est requise. Continuez à utiliser MyStrow normalement.</p>
"""
    _send_email(email, subject, content, lang=lang)


def _email_cancelled(email: str, lang: str = "fr") -> None:
    if lang == "en":
        subject = "MyStrow - Subscription cancelled"
        content = """
<h2>Your subscription has been cancelled</h2>
<p>Your MyStrow subscription has been cancelled.</p>
<p>Your license stays active until the end of the current period,
after which access will be disabled automatically.</p>
<p>If you would like to resume a subscription, please contact us.</p>
"""
    else:
        subject = "MyStrow - Abonnement annulé"
        content = """
<h2>Votre abonnement a été annulé</h2>
<p>Votre abonnement MyStrow a bien été résilié.</p>
<p>Votre licence reste active jusqu'à la fin de la période en cours,
puis l'accès sera désactivé automatiquement.</p>
<p>Si vous souhaitez reprendre un abonnement, contactez-nous.</p>
"""
    _send_email(email, subject, content, lang=lang)


def _email_payment_failed(email: str, lang: str = "fr") -> None:
    if lang == "en":
        subject = "MyStrow - Payment failed"
        content = """
<h2>Payment problem</h2>
<p>We were unable to collect your MyStrow payment.</p>
<p>Please update your payment method to avoid any interruption of your license.</p>
<p>Stripe will automatically retry the payment over the coming days.</p>
"""
    else:
        subject = "MyStrow - Échec du paiement"
        content = """
<h2>Problème de paiement</h2>
<p>Nous n'avons pas pu encaisser votre paiement MyStrow.</p>
<p>Veuillez mettre à jour votre moyen de paiement pour éviter
l'interruption de votre licence.</p>
<p>Stripe effectuera automatiquement une nouvelle tentative dans les prochains jours.</p>
"""
    _send_email(email, subject, content, lang=lang)


# ===========================================================================
# EVENT HANDLERS
# ===========================================================================

def _on_checkout_completed(session: dict) -> None:
    """Premier paiement - crée le compte et active la licence."""
    cust_details = session.get("customer_details") or {}
    email       = cust_details.get("email") or session.get("customer_email", "")
    customer_id = session.get("customer", "")
    sub_id      = _id_of(session.get("subscription"))   # nu ou objet étendu
    # TTC réellement débité, APRÈS remise éventuelle. `amount_total` et non
    # `amount_subtotal` : le subtotal ignore les codes promo, on facturerait
    # alors plus cher que ce que la carte a payé.
    # `None` (clé absente) = montant inconnu → repli sur le tarif du plan ;
    # 0 = commande réellement gratuite, qu'il ne faut PAS remplacer par le
    # tarif plein (cf. _axonaut_create_invoice).
    _amt        = session.get("amount_total")
    amount_ttc  = (_amt / 100.0) if _amt is not None else None
    cust_name   = cust_details.get("name") or ""
    cust_address = cust_details.get("address") or {}
    # Taux de TVA réellement appliqué par Stripe + numéro de TVA du client,
    # quand la collecte est activée sur le Payment Link.
    tax_rate, stripe_tax = _stripe_tax_details(session)
    vat_number = _stripe_vat_number(session)

    # Langue des emails : locale du Checkout (langue navigateur), sinon pays.
    sess_locale = (session.get("locale") or "").strip()
    lang = _detect_lang(
        locales=[sess_locale] if sess_locale and sess_locale != "auto" else None,
        country=cust_address.get("country"),
    )

    # Paiement d'une facture Axonaut déjà émise, via un Payment Link créé à la
    # main dans le Dashboard Stripe MyStrow avec la métadonnée
    # `facture_axonaut` = id de la facture (copiée sur la session par Stripe).
    # On solde la facture, on ne crée ni licence, ni pass, ni seconde facture.
    # Deux marqueurs acceptés : la métadonnée du lien, ou `?client_reference_id=
    # facture-<id>` ajouté à l'URL du lien (toujours recopié sur la session).
    facture_id = str((session.get("metadata") or {}).get("facture_axonaut") or "").strip()
    _cref = (session.get("client_reference_id") or "").strip()
    if not facture_id and _cref.startswith("facture-"):
        facture_id = _cref[len("facture-"):]
    if facture_id and not sub_id:
        ref_paiement = session.get("payment_intent") or session.get("id", "")
        if facture_id.isdigit():
            _axonaut_register_payment(int(facture_id), amount_ttc, ref_paiement)
        _alert_admin(f"💳 Facture Axonaut {html_escape(facture_id)} payée par Stripe",
                     f"<p>{html_escape(email or '?')} - {amount_ttc} € TTC - {html_escape(ref_paiement)}</p>"
                     "<p>Paiement enregistré sur la facture (à vérifier dans Axonaut).</p>")
        return

    # Pack boîtier : AUCUNE licence à créer ici (le code est sur la carte
    # dans la boîte, cf. activate_code). Sans ce détour, un paiement unique
    # sans abonnement retombait sur « lifetime » et offrait une licence à vie.
    if not sub_id and (session.get("payment_link") or "") == _PAYMENTLINK_PASSAGE_VIE:
        _on_passage_vie_checkout(session, email, lang, amount_ttc, cust_name, cust_address,
                                 tax_rate, stripe_tax, vat_number)
        return
    if not sub_id and _est_pass_light(session):
        _on_pass_light_checkout(session, email, lang, amount_ttc, cust_name, cust_address,
                                tax_rate, stripe_tax, vat_number)
        return
    if not sub_id:
        pack = _pack_from_session(session)
        if pack:
            _on_pack_checkout(session, pack, email, lang, amount_ttc,
                              tax_rate, stripe_tax, vat_number)
            return
    # Paiement unique qui n'est passé par AUCUN de nos Payment Links : par
    # exemple le bouton « Payer » d'une facture Axonaut (Stripe Checkout créé
    # par Axonaut sur notre compte). Axonaut solde lui-même sa facture ; ici on
    # ne crée rien. Sans ce garde, le repli ci-dessous offrait une licence à vie.
    if not sub_id and not session.get("payment_link"):
        print(f"[Handler] Paiement hors Payment Link ignoré - session {session.get('id')}")
        _alert_admin("💳 Paiement Stripe hors lien MyStrow (facture Axonaut ?)",
                     f"<p>{html_escape(email or '?')} - {amount_ttc} € TTC - session "
                     f"{html_escape(session.get('id') or '?')}</p><p>Aucune licence créée. "
                     "Vérifier que la facture Axonaut correspondante est bien soldée.</p>")
        return

    # Détermine le plan depuis l'abonnement Stripe
    plan_type = "lifetime"
    if sub_id:
        try:
            sub       = _stripe_get(f"/subscriptions/{sub_id}")
            price_id  = sub["items"]["data"][0]["price"]["id"]
            plan_type = _get_plan_type(price_id)
            # Pour les abonnements, amount_total est parfois 0 sur la session ;
            # le vrai montant encaissé (remise déduite) est sur la 1re facture.
            if not amount_ttc and sub.get("latest_invoice"):
                inv = _stripe_get(f"/invoices/{sub['latest_invoice']}")
                amount_ttc = (inv.get("amount_paid") or inv.get("amount_due") or 0) / 100.0
                # Le taux doit venir de la MÊME source que le montant encaissé.
                tax_rate, stripe_tax = _stripe_tax_details(inv)
                vat_number = vat_number or _stripe_vat_number(inv)
        except Exception as e:
            print(f"[Handler] Impossible de lire le plan Stripe : {e}")

    # Crée / récupère le compte Firebase
    temp_pwd        = _generate_password()
    uid, is_new     = _get_or_create_user(email, temp_pwd)
    expiry_ts       = _compute_expiry(plan_type)

    _set_license(uid, email, plan_type, expiry_ts,
                 stripe_customer_id=customer_id,
                 stripe_subscription_id=sub_id or "",
                 lang=lang)

    # Stocke le mot de passe pour la récupération future
    if is_new:
        _get_db().collection("licenses").document(uid).set(
            {"password": temp_pwd}, merge=True
        )

    # Email
    if is_new:
        _email_welcome(email, temp_pwd, expiry_ts, plan_type, lang)
    else:
        _email_renewal(email, expiry_ts, lang)

    # Brevo - liste Clients (messages de service, jamais la newsletter)
    _brevo_sync_client(email, uid, plan_type, expiry_ts, lang, sub_id or "")

    # Axonaut
    company_id = _axonaut_get_or_create_company(email, cust_name, address=cust_address,
                                                uid=uid, vat_number=vat_number)
    _axonaut_create_invoice(company_id, plan_type, amount_ttc,
                            # Un Checkout d'abonnement n'a PAS de payment_intent :
                            # la ref utile est la 1re facture, celle que
                            # portera charge.refunded en cas de remboursement.
                            stripe_ref=(session.get("payment_intent")
                                        or _id_of(session.get("invoice")) or ""),
                            uid=uid, tax_rate_stripe=tax_rate, stripe_tax=stripe_tax)

    print(f"[checkout.completed] {email} - {plan_type} - expire {_fmt_date(expiry_ts)}")


# ===========================================================================
# PACK BOÎTIER - expédition Amazon MCF depuis le stock FBA
# ===========================================================================

# pack_vie : boîte 1 an expédiée + licence à vie posée au paiement (cf. _pack_lifetime).
_PACKS = {"pack_2m": "MS-DMX-2M", "pack_1a": "MS-DMX-1A", "pack_vie": "MS-DMX-1A"}

# Interface seule (USB Node Electroconcept nu, sans licence) : PAS de stock
# FBA. Expédiée par Fanny depuis chez elle, qui reçoit la commande par mail
# et saisit le n° de suivi via `boitier_expedie`. Stock : meta/stock_fanny.
_PAYMENTLINK_BOITIER = "plink_1Ug1E11gGkNcl6caveETxFJN"   # 79 € depuis le 26/11/2026 : buy.stripe.com/dRmcMXeNnbVueNq5oE08g0f
# Ancien lien à 69 €, toujours dans l'app iOS publiée : reste reconnu tant
# qu'il est actif dans Stripe.
_PAYMENTLINKS_BOITIER_ANCIENS = ("plink_1UTsof1gGkNcl6caYrEYn3oY",)   # buy.stripe.com/bJe7sD34F8Ji8p28AQ08g0d
_STOCK_FANNY = ("meta", "stock_fanny")
# Stock PHYSIQUE chez Fanny (ce qu'elle a sur l'étagère). « boitier » = interfaces
# seules (nom historique, lu par le site) ; elles baissent à l'EXPÉDITION, pas à
# la vente. Les boîtiers avec licence montent quand elle en prépare un dans
# MyStrowFan (1 interface seule → 1 boîtier 1 an / 2 mois). Elle corrige le
# reste à la main depuis MyStrowFan.
# « cartes » = cartes à monter / flasher : une carte flashée par MyStrowFan
# quitte cette pile pour celle de son offre (0 = interface vierge).
_STOCK_FANNY_CLES = (("boitier_2", "Boîtiers 2 mois"),
                     ("boitier_12", "Boîtiers 1 an"),
                     ("boitier", "Interfaces vierges"),
                     ("cartes", "Cartes à monter / flasher"))
_STOCK_PILE_OFFRE = {0: "boitier", 2: "boitier_2", 12: "boitier_12"}
# Pile de l'étagère de Fanny que vide l'expédition d'une commande, par plan.
# Le pack à vie part dans une boîte 1 an (la carte est superflue).
_STOCK_FANNY_PLAN = {"boitier": "boitier", "pack_2m": "boitier_2",
                     "pack_1a": "boitier_12", "pack_vie": "boitier_12"}
_STOCK_FANNY_QUOI = {"boitier": "interface", "pack_2m": "pack 2 mois",
                     "pack_1a": "pack 1 an", "pack_vie": "pack à vie (boîte 1 an)"}


def _expediee_par_fanny(cmd: dict) -> bool:
    """Commande que Fanny expédie : interface seule, ou pack détourné d'Amazon."""
    return cmd.get("plan") == "boitier" or cmd.get("expediteur") == "fanny"


def _interfaces_reservees(db) -> int:
    """Interfaces seules vendues pas encore expédiées (encore sur l'étagère)."""
    n = 0
    for snap in db.collection("boitier_commandes").where("plan", "==", "boitier").stream():
        d = snap.to_dict() or {}
        if d.get("status") in ("a_expedier", "paid"):
            n += int(d.get("quantity") or 1)
    return n


def _stock_fanny_bouger(db, **deltas) -> None:
    """Ajoute des deltas au stock physique (rien si le stock n'est pas tenu)."""
    ref = db.collection(_STOCK_FANNY[0]).document(_STOCK_FANNY[1])
    try:
        if ref.get().exists:
            ref.update({k: firestore.Increment(v) for k, v in deltas.items()})
    except Exception as ex:
        print(f"[Stock Fanny] non mis à jour {deltas} : {ex}")


# ── Pass événement MyStrow Light (27/11/2026) ────────────────────────────────
# 500 tél. à 99 € TTC ou 1000 tél. à 299 € TTC (01/12/2026), paiement unique, 24 h à partir du
# PREMIER démarrage de session qui suit l'achat (pas de l'achat : on l'achète
# à l'avance pour un événement). Un document par pass dans `light_passes`.
# Acheté depuis MyStrow : rattaché au compte par client_reference_id (uid).
# Acheté sur /shop : rattaché par l'adresse du paiement.
_PASS_LIGHT_CAP = 500
_PASS_LIGHT_S = 24 * 3600
# Stripe live. 27/11/2026 : produit prod_Vhw24PahtNnPvi, 72 € TTC (ancien lien
# plink_1UgWAk…, toujours reconnu). 01/12/2026 : 500 tél. → 99 € TTC (nouveau
# prix + nouveau lien) et pass 1000 tél. à 299 € TTC (produit prod_VjGlOYLR7QC2QD).
# Liens surchargeables par functions/.env (STRIPE_PAYMENTLINK_PASS_LIGHT[_1000]).
_PAYMENTLINK_PASS_LIGHT = "plink_1UhoDu1gGkNcl6caROVpUDYk"
_PRICE_PASS_LIGHT = "price_1UhoDS1gGkNcl6caQHi3rZry"
_PAYMENTLINK_PASS_LIGHT_1000 = "plink_1UhoDv1gGkNcl6caZhytv8bB"
_PRICE_PASS_LIGHT_1000 = "price_1UhoDe1gGkNcl6caVqCkHNgL"
# 03/12/2026 : grands pass (show préparé) — 2500 = 499 €, 5000 = 799 €, 10000 = 1290 € TTC.
# plan → (Payment Link, prix). Liens créés DÉSACTIVÉS, à activer après déploiement.
_PASS_LIGHT_GRANDS = {
    "pass_light_2500": ("plink_1UigNF1gGkNcl6caOIkQMj3T", "price_1UigN01gGkNcl6caF9VBBUyH"),
    "pass_light_5000": ("plink_1UigNG1gGkNcl6caGekvvW2O", "price_1UigN11gGkNcl6calloTdJCY"),
    "pass_light_10000": ("plink_1UigNH1gGkNcl6ca930g3fOb", "price_1UigN21gGkNcl6caGpscX6PH"),
}
_PASS_LIGHT_CAPS = {"pass_light": 500, "pass_light_1000": 1000,
                    "pass_light_2500": 2500, "pass_light_5000": 5000, "pass_light_10000": 10000}


def _pass_light_plan(session: dict) -> str:
    """"pass_light" (500), "pass_light_1000" … "pass_light_10000" ou "" selon le Payment Link."""
    lien = (session.get("payment_link") or "").strip()
    if not lien:
        return ""
    for plan, (plink, _prix) in _PASS_LIGHT_GRANDS.items():
        if lien == plink:
            return plan
    if lien == _cfg("STRIPE_PAYMENTLINK_PASS_LIGHT_1000", _PAYMENTLINK_PASS_LIGHT_1000).strip():
        return "pass_light_1000"
    if lien in (_cfg("STRIPE_PAYMENTLINK_PASS_LIGHT", _PAYMENTLINK_PASS_LIGHT).strip(),
                _PAYMENTLINK_PASS_LIGHT, "plink_1UgWAk1gGkNcl6cageqhP6Lm"):
        return "pass_light"
    return ""


def _est_pass_light(session: dict) -> bool:
    return bool(_pass_light_plan(session))


def _on_pass_light_checkout(session: dict, email: str, lang: str, amount_ttc,
                            cust_name: str, cust_address: dict, tax_rate, stripe_tax: bool,
                            vat_number: str) -> None:
    stripe_ref = session.get("payment_intent") or session.get("id", "")
    uid = (session.get("client_reference_id") or "").strip()
    if not uid and email:
        try:
            uid = auth.get_user_by_email(email).uid
        except Exception:
            uid = ""   # pas encore de compte : le pass attend, rattaché à l'adresse
    plan = _pass_light_plan(session) or "pass_light"
    cap = _PASS_LIGHT_CAPS.get(plan, _PASS_LIGHT_CAP)
    ref = _get_db().collection("light_passes").document(session.get("id") or stripe_ref)
    ref.set({
        "uid": uid, "email": (email or "").strip().lower(), "lang": lang, "plan": plan,
        "cap": cap, "duree_s": _PASS_LIGHT_S,
        "debut_utc": None, "fin_utc": None,
        "amount_ttc": amount_ttc, "stripe_ref": stripe_ref, "created_utc": time.time(),
    }, merge=True)
    invoice_url = ""
    try:
        company_id = _axonaut_get_or_create_company(email, cust_name, address=cust_address,
                                                    vat_number=vat_number)
        invoice_url = _axonaut_create_invoice(company_id, plan, amount_ttc,
                                              stripe_ref=stripe_ref, uid=uid,
                                              tax_rate_stripe=tax_rate, stripe_tax=stripe_tax) or ""
        if invoice_url:
            ref.update({"invoice_url": invoice_url})
    except Exception as e:
        print(f"[Pass] Facture Axonaut KO : {e}")
    _email_pass_light(email, lang, invoice_url, compte=bool(uid), plan=plan)
    _alert_admin(f"🎟 MyStrow Light : pass événement {cap} vendu",
                 f"<p>{html_escape(email or '?')} - {amount_ttc} € TTC - {cap} téléphones - compte : "
                 f"{'oui' if uid else 'NON (rattaché à l’adresse du paiement)'}</p>")


def _email_pass_light(email: str, lang: str = "fr", invoice_url: str = "", compte: bool = True,
                      plan: str = "pass_light") -> None:
    n = _PASS_LIGHT_CAPS.get(plan, _PASS_LIGHT_CAP)
    facture = ""
    if invoice_url:
        lien = html_escape(invoice_url)
        facture = (f'<p>🧾 &nbsp;Your invoice: <a href="{lien}">download the PDF</a>.</p>' if lang == "en" else
                   f'<p>🧾 &nbsp;Votre facture : <a href="{lien}">télécharger le PDF</a>.</p>')
    sans_compte = "" if compte else (
        "<p>⚠ No MyStrow account uses this address yet: create it in MyStrow with <b>this same address</b> "
        "and the pass will be waiting for you.</p>" if lang == "en" else
        "<p>⚠ Aucun compte MyStrow n'utilise encore cette adresse : créez-le dans MyStrow avec <b>cette même "
        "adresse</b>, le pass vous y attendra.</p>")
    if lang == "en":
        subject = "MyStrow Light - Your event pass is ready"
        content = f"""<h2>Your event pass is ready!</h2>
<div class="box">🎟 &nbsp;<b>{_plan_label(plan, "en")}</b></div>
<p>It starts the first time you <b>start a MyStrow Light session</b> (Connection › Control › MyStrow Light),
then lasts 24 hours: up to {n} phones at the same time.</p>{sans_compte}{facture}"""
    else:
        subject = "MyStrow Light - Votre pass événement est prêt"
        content = f"""<h2>Votre pass événement est prêt !</h2>
<div class="box">🎟 &nbsp;<b>{_plan_label(plan)}</b></div>
<p>Il démarre la première fois que vous <b>lancez une session MyStrow Light</b> (Connexion › Contrôle ›
MyStrow Light), puis dure 24 heures : jusqu'à {n} téléphones en même temps.</p>{sans_compte}{facture}"""
    _send_email(email, subject, content, lang=lang)


def _pass_light_du_compte(uid: str, adresse: str, demarrage: bool) -> dict:
    """Pass du compte : {"etat": "actif"|"dispo"|"", "fin": ts}. Au démarrage d'une
    session, un pass non entamé démarre (24 h) ; un pass actif prime sur un neuf."""
    db = _get_db()
    docs = {}
    for champ, val in (("uid", uid), ("email", (adresse or "").lower())):
        if val:
            for d in db.collection("light_passes").where(champ, "==", val).stream():
                docs[d.id] = d
    now = time.time()
    actifs = [d.to_dict() for d in docs.values() if (d.to_dict().get("fin_utc") or 0) > now]
    if actifs:
        return {"etat": "actif", "fin": max(x["fin_utc"] for x in actifs),
                "cap": max(int(x.get("cap") or _PASS_LIGHT_CAP) for x in actifs)}
    neufs = sorted((d for d in docs.values() if not d.to_dict().get("debut_utc")),
                   key=lambda d: d.to_dict().get("created_utc") or 0)
    if not neufs:
        return {"etat": "", "fin": 0, "cap": 0}
    # Plusieurs pass neufs : le plus gros d'abord (celui qu'on a acheté pour ce soir).
    neufs.sort(key=lambda d: -int(d.to_dict().get("cap") or _PASS_LIGHT_CAP))
    cap_neuf = int(neufs[0].to_dict().get("cap") or _PASS_LIGHT_CAP)
    if not demarrage:
        return {"etat": "dispo", "fin": 0, "cap": cap_neuf}
    d = neufs[0]
    fin = now + float(d.to_dict().get("duree_s") or _PASS_LIGHT_S)
    d.reference.update({"debut_utc": now, "fin_utc": fin, "uid": uid})
    print(f"[Pass] démarré {uid} ({cap_neuf} tél.) jusqu'à {_fmt_date_iso(fin)}")
    return {"etat": "actif", "fin": fin, "cap": cap_neuf}


def _pack_from_session(session: dict) -> dict | None:
    """{"plan", "sku", "quantity"} si la session achète un pack, sinon None.

    Les SKU sont ceux des fiches Amazon : le stock FBA est unique, partagé
    entre Amazon et le site. Reconnaissance, dans l'ordre :
      1. le Payment Link (`STRIPE_PAYMENTLINK_PACK_2M/1A`, plink_…) - porté
         par la session elle-même, aucun appel Stripe ;
      2. le prix des lignes (`STRIPE_PRICE_PACK_2M/1A`) - exige la
         permission « Checkout Sessions Read » sur la clé restreinte, qu'elle
         n'a PAS au 20/10/2026 (403) ;
      3. garde-fou : une adresse de livraison sans pack reconnu = pack
         inconnu ({"sku": ""}), traité à la main. Jamais une licence à vie :
         c'est ce que donnerait le repli « pas d'abonnement → lifetime ».
    """
    link = session.get("payment_link") or ""
    if link and (link == _cfg("STRIPE_PAYMENTLINK_BOITIER", _PAYMENTLINK_BOITIER).strip()
                 or link in _PAYMENTLINKS_BOITIER_ANCIENS):
        return {"plan": "boitier", "sku": "", "quantity": 1}
    for plan in _PACKS:
        if link and link == _cfg(f"STRIPE_PAYMENTLINK_{plan.upper()}").strip():
            return {"plan": plan, "sku": _PACKS[plan], "quantity": 1}

    prices = {_cfg(f"STRIPE_PRICE_{plan.upper()}").strip(): plan for plan in _PACKS}
    prices.pop("", None)
    if prices and session.get("id"):
        try:
            lines = _stripe_get(f"/checkout/sessions/{session['id']}/line_items?limit=10")
            for line in lines.get("data") or []:
                plan = prices.get((line.get("price") or {}).get("id", ""))
                if plan:
                    return {"plan": plan, "sku": _PACKS[plan],
                            "quantity": int(line.get("quantity") or 1)}
        except Exception as e:
            print(f"[Pack] Lecture des lignes impossible : {e}")

    if _shipping_of(session).get("line1"):
        print(f"[Pack] Adresse de livraison sans pack reconnu - session {session.get('id')}")
        return {"plan": "", "sku": "", "quantity": 1}
    return None


def _shipping_of(session: dict) -> dict:
    """Adresse de livraison au format Stripe (name, line1, …, phone).

    Selon la version d'API Stripe, elle est à la racine (`shipping_details`)
    ou sous `collected_information` (depuis 2025-03).
    """
    ship = (session.get("shipping_details")
            or (session.get("collected_information") or {}).get("shipping_details")
            or {})
    cust = session.get("customer_details") or {}
    addr = dict(ship.get("address") or {})
    addr["name"] = ship.get("name") or cust.get("name") or ""
    addr["phone"] = cust.get("phone") or ""
    return addr


def _alert_admin(subject: str, content: str) -> None:
    # Destinataires des alertes (ventes, échecs d'expédition…) - distincts
    # d'ADMIN_EMAILS, qui sert à l'accès admin (compte Gmail).
    raw = os.environ.get("ALERT_EMAILS", "nicolas@mystrow.fr")
    for admin in sorted({e.strip().lower() for e in raw.split(",") if e.strip()}):
        _send_email(admin, subject, content)


def _expedition_mcf(order_ref, order_id: str, ref_client: str, email: str,
                    address: dict, pack: dict) -> None:
    try:
        if not pack["sku"]:
            raise Exception("pack non identifié (Payment Link inconnu) - "
                            "vérifier STRIPE_PAYMENTLINK_PACK_* dans functions/.env")
        if not amazon_mcf.configured():
            raise Exception("identifiants SP-API absents de functions/.env")
        amazon_mcf.create_order(order_id, pack["sku"], pack["quantity"], address,
                                email, displayable_id=f"MYSTROW-{ref_client}")
        order_ref.update({"status": "mcf_created", "mcf_created_utc": time.time()})
        print(f"[Pack] Commande MCF {order_id} créée - {pack['sku']} → {email}")
        _alert_admin(f"MyStrow - Pack vendu sur le site ({pack['sku']}{' · À VIE' if pack['plan'] == 'pack_vie' else ''})", f"""
<h2>Nouvelle commande pack</h2>
<div class="box">{email}<br>{pack['sku']} × {pack['quantity']}<br>
MCF : <b>{order_id}</b><br>{address.get('postal_code', '')} {address.get('city', '')}</div>
<p>Expédition Amazon créée automatiquement, rien à faire.</p>""")
    except Exception as e:
        # Le client a payé : pas de remboursement automatique. On prévient
        # l'admin, qui crée la commande à la main dans Seller Central (même
        # réf. MCF) ou rembourse.
        print(f"[Pack] ÉCHEC création MCF {order_id} : {e}")
        order_ref.update({"status": "mcf_error", "mcf_error": str(e)[:500]})
        if "ItemQuantityUnavailable" in str(e) and pack.get("plan") in _STOCK_FANNY_PLAN:
            # Stock FBA épuisé (25/11/2026 : MS-DMX-2M à 0, 12 en route) : Fanny
            # a interfaces + cartes, elle prépare la boîte et l'expédie.
            try:
                _expedition_fanny(order_ref, order_id, ref_client, email, address,
                                  pack["quantity"], None, plan=pack["plan"],
                                  motif=f"stock Amazon épuisé ({pack['sku']})")
                return
            except Exception as ex:
                print(f"[Pack] Repli Fanny KO {order_id} : {ex}")
        _alert_admin("⚠️ MyStrow - Pack payé mais NON expédié", f"""
<h2>La commande Amazon MCF a échoué</h2>
<div class="box">{email}<br>{pack['sku']} × {pack['quantity']}<br>
Réf. MCF prévue : <b>{order_id}</b><br>Erreur : {str(e)[:400]}</div>
<p>Adresse : {address.get('name', '')}, {address.get('line1', '')} {address.get('line2') or ''},
{address.get('postal_code', '')} {address.get('city', '')} {address.get('country', '')}
- tél. {address.get('phone', '')}</p>
<p>À créer à la main dans Seller Central (MCF) avec la même réf., ou rembourser.
Firestore : boitier_commandes/{order_id}</p>""")


def _jeton_expedition(order_id: str) -> str:
    """Jeton du lien « J'ai expédié » envoyé à Fanny : sans lui, n'importe qui
    connaissant une réf. de commande pourrait y saisir un faux suivi."""
    return hmac.new(_stripe_webhook_secret().encode(), order_id.encode(),
                    hashlib.sha256).hexdigest()[:24]


def _expedition_fanny(order_ref, order_id: str, ref_client: str, email: str,
                      address: dict, quantity: int, amount_ttc: float | None,
                      plan: str = "boitier", motif: str = "") -> None:
    """La commande part par mail chez Fanny, qui expédie.

    Interface seule (plan « boitier ») : toujours. Pack : quand Amazon MCF ne
    peut pas l'expédier (stock FBA épuisé) - Fanny prépare la boîte avec
    MyStrowFan puis l'envoie. `expediteur: fanny` sur la commande la fait
    entrer dans tout le circuit (MyStrowFan, lien du mail, admin).
    """
    pack = plan != "boitier"
    quoi = _STOCK_FANNY_QUOI.get(plan, "interface")
    lien = (f"https://us-central1-mystrow-907be.cloudfunctions.net/boitier_expedie"
            f"?id={urllib.parse.quote(order_id)}&k={_jeton_expedition(order_id)}")
    e = lambda k: html_escape(str(address.get(k) or ""))
    etiquette = "<br>".join(x for x in (
        e("name"), e("line1"), e("line2"), f"{e('postal_code')} {e('city')}",
        e("country") if address.get("country") != "FR" else "",
        f"Tél. {e('phone')}" if address.get("phone") else "") if x.strip())
    if pack:
        a_preparer = (f"<p>⚠️ Si tu n'as pas de {html_escape(quoi)} prêt, prépare-le d'abord "
                      "dans MyStrowFan (onglet Préparation), puis expédie la boîte complète "
                      "(interface + câble + carte).</p>")
        if address.get("country") not in ("", "FR", None):
            a_preparer += ("<p>🌍 Envoi <b>hors de France</b> : Colissimo international "
                           "(n° de suivi obligatoire).</p>")
        titre, detail = f"📦 Un {html_escape(quoi)} à expédier", html_escape(_plan_label(plan))
    else:
        a_preparer = ""
        titre, detail = "📦 Une interface à expédier", "Interface USB-DMX</b> (boîtier nu + câble USB)<b>"
    contenu = f"""
<h2>{titre}</h2>
<div class="box"><b>{quantity} × {detail}</b><br>
Réf. commande : <b>{ref_client}</b><br>
Acheteur : <a href="mailto:{html_escape(email)}">{html_escape(email)}</a></div>
<p><b>Adresse à mettre sur l'étiquette :</b></p>
<div class="box">{etiquette}</div>
{a_preparer}
<p>Une fois le colis déposé, clique ici pour envoyer le n° de suivi au client :</p>
<p><a href="{lien}" style="display:inline-block;background:#e2ce16;color:#111;padding:12px 22px;border-radius:8px;font-weight:700;text-decoration:none">J'ai expédié → saisir le n° de suivi</a></p>
"""
    erreurs = []
    for dest in sorted({x.strip().lower() for x in
                        _cfg("EXPEDITION_EMAILS", "fanny@jofagist.fr").split(",") if x.strip()}):
        try:
            _send_email(dest, f"MyStrow - {quoi[:1].upper() + quoi[1:]} à expédier ({ref_client})",
                        contenu, raise_on_error=True)
        except Exception as ex:
            erreurs.append(f"{dest} : {ex}")
    order_ref.update({"status": "a_expedier", "expediteur": "fanny",
                      "fanny_utc": time.time()})

    # Le stock physique baisse à l'expédition ; ici on calcule ce qui reste
    # VENDABLE (étagère − commandes pas encore parties, celle-ci comprise).
    reste = None
    try:
        db = _get_db()
        s = db.collection(_STOCK_FANNY[0]).document(_STOCK_FANNY[1]).get()
        if s.exists:
            sd = s.to_dict() or {}
            reste = (int(sd.get(_STOCK_FANNY_PLAN.get(plan, "boitier"), 0))
                     - (0 if pack else _interfaces_reservees(db)))
    except Exception as ex:
        print(f"[Boîtier] Stock Fanny non lu : {ex}")
    if pack:
        _alert_admin(f"MyStrow - Pack envoyé chez Fanny ({ref_client})"
                     f"{' - ⚠️ MAIL FANNY KO' if erreurs else ''}", f"""
<h2>Pack expédié par Fanny au lieu d'Amazon</h2>
<div class="box">{html_escape(email)} - {quantity} × {html_escape(_plan_label(plan))}<br>
Réf. <b>{ref_client}</b> · Firestore boitier_commandes/{order_id}
{'<br>Motif : ' + html_escape(motif) if motif else ''}</div>
<div class="box">{etiquette}</div>
{"<p>⚠️ Le mail à Fanny n'est PAS parti : " + html_escape("; ".join(erreurs)) + "</p>" if erreurs
 else "<p>Commande transmise à Fanny par mail (et dans MyStrowFan).</p>"}
<p>{html_escape(quoi)} prêts chez Fanny : <b>{reste if reste is not None else '?'}</b>
{' - elle doit en préparer un' if reste is not None and reste <= 0 else ''}</p>""")
        print(f"[Pack] {order_id} transmis à Fanny ({plan}) - {email}")
        return

    alerte = ("<p>⚠️ Le mail à Fanny n'est PAS parti : " + html_escape("; ".join(erreurs))
              + "<br>Lui transmettre cette commande à la main.</p>") if erreurs else \
             "<p>Commande transmise à Fanny par mail.</p>"
    _alert_admin(f"MyStrow - Interface seule vendue ({ref_client})"
                 f"{' - ⚠️ MAIL FANNY KO' if erreurs else ''}", f"""
<h2>Interface seule vendue sur le site</h2>
<div class="box">{html_escape(email)} - {quantity} × interface - {amount_ttc} € TTC<br>
Réf. <b>{ref_client}</b> · Firestore boitier_commandes/{order_id}</div>
<div class="box">{etiquette}</div>
{alerte}
<p>Stock restant chez Fanny : <b>{reste if reste is not None else '?'}</b>{' - ⚠️ à réapprovisionner' if reste is not None and reste <= 5 else ''}</p>""")
    print(f"[Boîtier] {order_id} transmis à Fanny - {email} (stock {reste})")


def _on_pack_checkout(session: dict, pack: dict, email: str, lang: str,
                      amount_ttc: float | None, tax_rate, stripe_tax: bool,
                      vat_number: str) -> None:
    stripe_ref = session.get("payment_intent") or session.get("id", "")
    order_id   = amazon_mcf.order_id_for(session.get("id", ""))
    address    = _shipping_of(session)
    ref_client = order_id.replace("MS-", "")[:8]   # court, lisible au téléphone

    order_ref = _get_db().collection("boitier_commandes").document(order_id)
    order_ref.set({
        "email":          email,
        "lang":           lang,
        "plan":           pack["plan"],
        "sku":            pack["sku"],
        "quantity":       pack["quantity"],
        "address":        address,
        "amount_ttc":     amount_ttc,
        "stripe_session": session.get("id", ""),
        "stripe_ref":     stripe_ref,
        "status":         "paid",
        "created_utc":    time.time(),
    }, merge=True)

    # 1. Expédition - c'est ce que le client a payé, on la tente en premier.
    if pack["plan"] == "boitier":
        _expedition_fanny(order_ref, order_id, ref_client, email, address,
                          pack["quantity"], amount_ttc)
    else:
        _expedition_mcf(order_ref, order_id, ref_client, email, address, pack)

    # 2. Pack à vie : licence posée maintenant, sur l'adresse du paiement.
    uid = ""
    if pack["plan"] == "pack_vie":
        try:
            uid = _pack_lifetime(email, lang)
            order_ref.update({"lifetime_uid": uid})
        except Exception as e:
            print(f"[Pack] ÉCHEC licence à vie {email} : {e}")
            _alert_admin("⚠️ MyStrow - Pack à vie payé, licence NON créée",
                         f"<p>{email} - {order_id}<br>Erreur : {str(e)[:400]}</p>"
                         "<p>Poser la licence lifetime à la main (admin_panel).</p>")

    # 3. Facture Axonaut, AVANT la confirmation : son lien PDF y figure (les
    #    acheteurs de packs ne recevaient jamais leur facture). Pack à vie : le
    #    compte existe déjà (2), la facture va aussi dans son espace client.
    #    Autres packs : pas encore de compte (il naît à l'activation du code de
    #    la boîte), donc pas d'uid - le lien reste dans boitier_commandes.
    invoice_url = ""
    if not pack["plan"]:
        print("[Pack] Pack inconnu : facture Axonaut à émettre à la main")
    else:
        try:
            company_id = _axonaut_get_or_create_company(
                email, address.get("name", ""), address=address, vat_number=vat_number)
            invoice_url = _axonaut_create_invoice(
                company_id, pack["plan"], amount_ttc, stripe_ref=stripe_ref, uid=uid,
                tax_rate_stripe=tax_rate, stripe_tax=stripe_tax,
                quantity=pack.get("quantity") or 1) or ""
            if invoice_url:
                order_ref.update({"invoice_url": invoice_url})
        except Exception as e:
            print(f"[Pack] Facture Axonaut KO {email} : {e}")

    # 4. Confirmation client - toujours envoyée, même si l'expédition ou la
    #    facture doivent être reprises à la main : son paiement est bien reçu.
    _email_pack_confirmation(email, pack["plan"], ref_client, lang,
                             invoice_url=invoice_url)


def _pack_lifetime(email: str, lang: str) -> str:
    """Licence à vie du pack : même résultat qu'un achat Lifetime sur le site.

    Un abonné Stripe déjà en cours n'est PAS résilié automatiquement (on ne
    coupe pas un prélèvement sans le dire au client) : l'admin est prévenu.
    """
    temp_pwd    = _generate_password()
    uid, is_new = _get_or_create_user(email, temp_pwd)
    ref = _get_db().collection("licenses").document(uid)
    avant = (ref.get().to_dict() or {}) if not is_new else {}
    expiry = _compute_expiry("lifetime")
    _set_license(uid, email, "lifetime", expiry, lang=lang)
    if is_new:
        ref.set({"password": temp_pwd}, merge=True)
        _email_welcome(email, temp_pwd, expiry, "lifetime", lang)
    else:
        _email_pack_lifetime_active(email, lang)
    sub_id = avant.get("stripe_subscription_id", "")
    if sub_id and avant.get("plan_type") != "lifetime":
        _alert_admin("MyStrow - Pack à vie : abonnement à résilier",
                     f"<p>{email} vient d'acheter le Pack à vie mais a un abonnement Stripe "
                     f"actif (<b>{sub_id}</b>). À résilier (et rembourser au prorata si besoin).</p>")
    try:
        _brevo_sync_client(email, uid, "lifetime", expiry, lang, "")
    except Exception as e:
        print(f"[Pack] Brevo {email} : {e}")
    print(f"[Pack] Licence à vie posée pour {email} (uid={uid}, nouveau={is_new})")
    return uid


def _email_pack_lifetime_active(email: str, lang: str = "fr") -> None:
    if lang == "en":
        subject = "MyStrow - Your lifetime license is active"
        content = """
<h2>Your lifetime license is active</h2>
<p>Thank you for choosing the MyStrow Pack with lifetime license. It is already
active on your account: just sign in to MyStrow with your usual credentials.</p>
<p>No subscription, updates included for life.</p>
"""
    else:
        subject = "MyStrow - Votre licence à vie est active"
        content = """
<h2>Votre licence à vie est active</h2>
<p>Merci d'avoir choisi le Pack MyStrow avec licence à vie. Elle est déjà active
sur votre compte : connectez-vous simplement à MyStrow avec vos identifiants habituels.</p>
<p>Sans abonnement, mises à jour incluses à vie.</p>
"""
    _send_email(email, subject, content, lang=lang)


# ── Passerelles de formule (04/12/2026) ─────────────────────────────────────
# Licence 1 an (abonnement annuel Stripe ou boîtier 12 mois) → licence à vie
# pour 199 € TTC, paiement unique. Licences 1 et 2 mois → abonnement annuel
# Stripe au prix normal (lien du /shop). Proposées dans compte.html et dans
# la relance de fin de licence boîtier. Le lien porte `client_reference_id=uid`
# (compte.html, relance) : c'est lui qui désigne le compte, l'adresse du
# paiement ne sert qu'en repli.
_PAYMENTLINK_PASSAGE_VIE = "plink_1UiuuI1gGkNcl6caYsTEmEYN"
_URL_PASSAGE_VIE = "https://buy.stripe.com/9B65kvcFfe3C9t6eZe08g0o"   # 199 € TTC, prod_VkPjvwlOK80tN5
_URL_ABO_ANNUEL  = "https://buy.stripe.com/dRm4greNn0cM48MbN208g05"   # même lien que /shop


def _eligible_passage_vie(lic: dict) -> bool:
    """Licence 1 an (Stripe annuel ou boîtier 12 mois), pas déjà à vie."""
    if (lic.get("plan_type") or "") == "lifetime":
        return False
    if (lic.get("plan_type") or "") == "annual" and lic.get("stripe_subscription_id"):
        return True
    return bool(lic.get("boitier_serial")) and _boitier_months_of(lic) >= 12


def _lien_passerelle(base: str, email: str, uid: str = "", utm: str = "") -> str:
    """Payment Link pré-rempli : adresse du compte + uid (client_reference_id)."""
    params = {"prefilled_email": email}
    if uid:
        params["client_reference_id"] = uid
    if utm:
        params.update({"utm_source": "mystrow", "utm_medium": "email", "utm_campaign": utm})
    return f"{base}?{urllib.parse.urlencode(params)}"


def _est_lifetime(uid: str) -> bool:
    try:
        snap = _get_db().collection("licenses").document(uid).get()
        return snap.exists and (snap.to_dict() or {}).get("plan_type") == "lifetime"
    except Exception:
        return False


def _on_passage_vie_checkout(session: dict, email: str, lang: str, amount_ttc,
                             cust_name: str, cust_address: dict, tax_rate,
                             stripe_tax: bool, vat_number: str) -> None:
    """Passage 1 an → à vie payé (199 €). Compte désigné par client_reference_id."""
    db  = _get_db()
    ref_paiement = session.get("payment_intent") or session.get("id", "")
    uid = (session.get("client_reference_id") or "").strip()
    lic = {}
    if uid:
        snap = db.collection("licenses").document(uid).get()
        lic = (snap.to_dict() or {}) if snap.exists else {}
        if not snap.exists:
            uid = ""
    if not uid and email:
        try:
            uid = auth.get_user_by_email(email).uid
            snap = db.collection("licenses").document(uid).get()
            lic = (snap.to_dict() or {}) if snap.exists else {}
        except Exception:
            uid = ""

    if not uid or not _eligible_passage_vie(lic):
        # Payé, mais pas de licence 1 an en face (lien partagé, autre adresse,
        # déjà à vie…) : on ne pose rien, Nicolas tranche (rembourser ou
        # passer le compte à vie à la main).
        print(f"[passage_vie] NON ÉLIGIBLE {email} uid={uid or '?'} plan={lic.get('plan_type')}")
        _alert_admin("⚠️ Passage à vie payé mais compte non éligible",
                     f"<p>{html_escape(email or '?')} a payé {amount_ttc} € TTC "
                     f"({html_escape(ref_paiement)}).</p><p>Compte : {html_escape(uid or 'introuvable')}"
                     f" - plan {html_escape(str(lic.get('plan_type') or '-'))}.</p>"
                     "<p><b>Rien n'a été modifié.</b> À traiter à la main : rembourser, ou "
                     "passer le compte à vie.</p>")
        return

    acct_email = lic.get("email") or email
    sub_id     = lic.get("stripe_subscription_id") or ""
    _set_license(uid, acct_email, "lifetime", _compute_expiry("lifetime"),
                 # Ne pas remplacer le client Stripe de l'abonnement annuel :
                 # sa résiliation (ci-dessous) doit encore retrouver ce compte.
                 stripe_customer_id="" if lic.get("stripe_customer_id") else (session.get("customer") or ""),
                 lang=lic.get("lang") or lang)
    db.collection("licenses").document(uid).set({
        "passage_vie_utc":       time.time(),
        "passage_vie_ref":       ref_paiement,
        "passage_vie_prev_plan_type": lic.get("plan_type", ""),
        "passage_vie_prev_expiry_utc": lic.get("expiry_utc", 0),
    }, merge=True)

    # L'abonnement annuel ne doit plus prélever. Fin de période plutôt
    # qu'immédiat : pas de remboursement au prorata à gérer, et la
    # résiliation finale est ignorée pour un compte à vie (_est_lifetime).
    if sub_id:
        try:
            _stripe_post(f"/subscriptions/{sub_id}", {"cancel_at_period_end": "true"})
        except Exception as e:
            _alert_admin("MyStrow - Passage à vie : abonnement à résilier",
                         f"<p>{html_escape(acct_email)} est passé à vie mais la résiliation de "
                         f"<b>{html_escape(sub_id)}</b> a échoué : {html_escape(str(e))}. "
                         "À résilier à la main.</p>")

    _email_passage_vie(acct_email, lic.get("lang") or lang)
    try:
        _brevo_sync_client(acct_email, uid, "lifetime", _compute_expiry("lifetime"),
                           lic.get("lang") or lang, "")
    except Exception as e:
        print(f"[passage_vie] Brevo {acct_email} : {e}")
    company_id = _axonaut_get_or_create_company(acct_email, cust_name, address=cust_address,
                                                uid=uid, vat_number=vat_number)
    _axonaut_create_invoice(company_id, "lifetime", amount_ttc, stripe_ref=ref_paiement,
                            uid=uid, tax_rate_stripe=tax_rate, stripe_tax=stripe_tax)
    _alert_admin("🎉 Passage à vie (199 €)",
                 f"<p>{html_escape(acct_email)} - ancien plan "
                 f"{html_escape(str(lic.get('plan_type') or '-'))}"
                 f"{' (boîtier ' + str(_boitier_months_of(lic)) + ' mois)' if lic.get('boitier_serial') else ''}"
                 f"{' - abonnement ' + html_escape(sub_id) + ' résilié en fin de période' if sub_id else ''}.</p>")
    print(f"[passage_vie] {acct_email} (uid={uid}) passé à vie")


def _email_passage_vie(email: str, lang: str = "fr") -> None:
    if lang == "en":
        subject = "MyStrow - Your license is now a lifetime license"
        content = """
<h2>Welcome to MyStrow for life</h2>
<p>Thank you! Your license is now a <b>lifetime license</b>: just restart MyStrow,
with your usual credentials.</p>
<p>No more subscription, updates included for life. If you had a yearly
subscription, it has been cancelled: you will not be charged again.</p>
"""
    else:
        subject = "MyStrow - Votre licence passe à vie"
        content = """
<h2>Bienvenue dans MyStrow à vie</h2>
<p>Merci ! Votre licence est désormais une <b>licence à vie</b> : relancez simplement
MyStrow, avec vos identifiants habituels.</p>
<p>Plus d'abonnement, mises à jour incluses à vie. Si vous aviez un abonnement
annuel, il est résilié : vous ne serez plus prélevé.</p>
"""
    _send_email(email, subject, content, lang=lang)


def _email_pack_confirmation(email: str, plan: str, ref: str, lang: str = "fr",
                             invoice_url: str = "") -> None:
    label = _plan_label(plan, lang) if plan else ("MyStrow Pack" if lang == "en" else "Pack MyStrow")
    facture = ""
    if invoice_url:
        lien = html_escape(invoice_url)
        facture = (f'<p>🧾 &nbsp;Your invoice: <a href="{lien}">download the PDF</a>.</p>'
                   if lang == "en" else
                   f'<p>🧾 &nbsp;Votre facture : <a href="{lien}">télécharger le PDF</a>.</p>')
    if plan == "boitier":
        licence = ("<p>To use it with MyStrow, start with the free trial, then pick a license on "
                   "<a href=\"https://mystrow.fr/shop#formules\">mystrow.fr/shop</a>. It also works with any "
                   "Art-Net software (QLC+ for example).</p>" if lang == "en" else
                   "<p>Pour l'utiliser avec MyStrow, commencez par l'essai gratuit, puis choisissez une licence sur "
                   "<a href=\"https://mystrow.fr/shop#formules\">mystrow.fr/shop</a>. L'interface marche aussi avec "
                   "tout logiciel Art-Net (QLC+ par exemple).</p>")
    elif plan == "pack_vie":
        licence = ("<p>Your <b>lifetime license</b> is activated on your account right now (separate email). "
                   "The card in the box carries a 1-year code: you don't need it.</p>" if lang == "en" else
                   "<p>Votre <b>licence à vie</b> est activée dès maintenant sur votre compte (email séparé). "
                   "La carte glissée dans la boîte porte un code 1 an : vous n'en avez pas besoin.</p>")
    else:
        licence = ("<p>Your license code is printed on the card inside the box: activate it on "
                   "<a href=\"https://mystrow.fr/activate\">mystrow.fr/activate</a>.</p>" if lang == "en" else
                   "<p>Votre code de licence est imprimé sur la carte glissée dans la boîte : activez-le sur "
                   "<a href=\"https://mystrow.fr/activate\">mystrow.fr/activate</a>.</p>")
    objet = "interface" if plan == "boitier" else "pack"
    if lang == "en":
        subject = f"MyStrow - Order confirmed ({ref})"
        content = f"""
<h2>Thank you for your order!</h2>
<div class="box">📦 &nbsp;<b>{label}</b><br>Order reference: <b>{ref}</b></div>
<p>Your {objet} is being prepared. You will receive a second email with the
tracking number as soon as it ships (usually within 1 to 2 business days).</p>
{licence}
{facture}
"""
    else:
        subject = f"MyStrow - Commande confirmée ({ref})"
        content = f"""
<h2>Merci pour votre commande !</h2>
<div class="box">📦 &nbsp;<b>{label}</b><br>Référence de commande : <b>{ref}</b></div>
<p>Votre {objet} est en préparation. Vous recevrez un second email avec le numéro
de suivi dès son expédition (en général sous 1 à 2 jours ouvrés).</p>
{licence}
{facture}
"""
    # Trustpilot en copie cachée (« Quick set-up ») : Trustpilot invite le client
    # à laisser un avis 7 jours après l'achat. Vide = pas d'invitation.
    _send_email(email, subject, content, lang=lang, bcc=_cfg("TRUSTPILOT_BCC", "").strip())


def _email_pack_expedie(email: str, packages: list, ref: str, lang: str = "fr",
                        objet: str = "pack", correction: bool = False) -> None:
    def ligne(p):
        t = html_escape(p["tracking"])
        if p.get("url"):
            t = f'<a href="{html_escape(p["url"])}">{t}</a>'
        return f"{html_escape(p['carrier'])} : <b>{t}</b>"
    lignes = "<br>".join(ligne(p) for p in packages)
    if lang == "en":
        subject = f"MyStrow - Your {objet} has shipped ({ref})"
        content = f"""
<h2>Your {objet} is on its way</h2>
<div class="box">🚚 &nbsp;{lignes}</div>
<p>Enter this number on the carrier's website to follow your parcel.</p>
"""
        if correction:
            subject = f"MyStrow - Corrected tracking number ({ref})"
            content += "<p>⚠ This number replaces the one sent previously.</p>"
    else:
        subject = f"MyStrow - Votre {objet} est expédié{'e' if objet == 'interface' else ''} ({ref})"
        content = f"""
<h2>Votre {objet} est en route</h2>
<div class="box">🚚 &nbsp;{lignes}</div>
<p>Saisissez ce numéro sur le site du transporteur pour suivre votre colis.</p>
"""
        if correction:
            subject = f"MyStrow - N° de suivi corrigé ({ref})"
            content += "<p>⚠ Ce numéro remplace celui envoyé précédemment.</p>"
    _send_email(email, subject, content, lang=lang)


def _run_mcf_suivi() -> int:
    """Relit chez Amazon les commandes pas encore expédiées ; envoie le suivi."""
    if not amazon_mcf.configured():
        return 0
    n = 0
    for doc in (_get_db().collection("boitier_commandes")
                .where("status", "==", "mcf_created").stream()):
        cmd = doc.to_dict() or {}
        try:
            info = amazon_mcf.get_order(doc.id)
        except Exception as e:
            print(f"[MCF suivi] {doc.id} : {e}")
            continue
        maj = {"mcf_status": info["status"], "mcf_checked_utc": time.time()}
        if info["packages"]:
            _email_pack_expedie(cmd.get("email", ""), info["packages"],
                                doc.id.replace("MS-", "")[:8], cmd.get("lang") or "fr")
            maj.update({"status": "shipped", "packages": info["packages"],
                        "shipped_utc": time.time()})
            n += 1
        elif info["status"] in ("CANCELLED", "UNFULFILLABLE", "INVALID"):
            maj["status"] = "mcf_error"
            _alert_admin(f"⚠️ MyStrow - Commande MCF {info['status']}",
                         f"<p>{doc.id} - {cmd.get('email', '')} - {cmd.get('sku', '')}</p>")
        doc.reference.update(maj)
    return n


# --- Estimation de livraison + stock, affichés en direct sur /shop ----------

# Cache par instance : l'API preview d'Amazon est limitée (~2 requêtes/s) et
# la page est publique. Les délais dépendent de la région, pas de la rue :
# une clé par département et par heure suffit (≤ 100 appels/heure au pire).
_ESTIM_CACHE: dict = {}
_ESTIM_H = {"Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, OPTIONS",
            "Content-Type": "application/json"}


def _estim_cached(key, ttl: float, fn):
    hit = _ESTIM_CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _ESTIM_CACHE[key] = (time.time(), val)
    return val


# Pays ouverts sur les Payment Links des packs (à garder alignés avec Stripe
# et les CGV) → format du code postal, déjà normalisé (majuscules, sans « L- »).
_PAYS_LIVRAISON = {
    "FR": r"\d{5}", "BE": r"\d{4}", "LU": r"\d{4}", "NL": r"\d{4} ?[A-Z]{2}",
    "IT": r"\d{5}", "ES": r"\d{5}", "PT": r"\d{4}-?\d{3}",
}
# Hors zone malgré le pays : DOM-TOM (pas de conformité DEEE outre-mer, cf.
# CGV), Canaries, Ceuta et Melilla (hors territoire TVA de l'UE, douane).
_HORS_ZONE = {"FR": ("97", "98"), "ES": ("35", "38", "51", "52")}


def _stock_fanny_affiche() -> dict:
    """{"boitier": n} si le stock chez Fanny est tenu (meta/stock_fanny), sinon {}."""
    def lire():
        db = _get_db()
        d = db.collection(_STOCK_FANNY[0]).document(_STOCK_FANNY[1]).get()
        if not d.exists:
            return {}
        sd = d.to_dict() or {}
        # Interrupteur « interface seule en pause » (08/12/2026 : plus aucune
        # en vente) : /shop affiche « épuisé » sans toucher au compte de Fanny.
        if sd.get("interface_en_vente") is False:
            return {"boitier": 0}
        physique = int(sd.get("boitier", 0))
        return {"boitier": max(0, physique - _interfaces_reservees(db))}
    try:
        return _estim_cached(("stock_fanny",), 300, lire)
    except Exception as e:
        print(f"[Estimation] stock Fanny : {e}")
        return {}


@https_fn.on_request(max_instances=3)
def livraison_estimation(req: https_fn.Request) -> https_fn.Response:
    """GET ?cp=75001[&pays=IT] → fourchette de livraison Standard + stock des packs."""
    if req.method == "OPTIONS":
        return https_fn.Response("", status=204, headers=_ESTIM_H)
    pays = (req.args.get("pays") or "FR").strip().upper()
    cp = (req.args.get("cp") or "75001").strip().upper()
    if pays == "LU" and cp.startswith("L-"):
        cp = cp[2:]
    if pays not in _PAYS_LIVRAISON or not re.fullmatch(_PAYS_LIVRAISON[pays], cp):
        return https_fn.Response(json.dumps({"ok": False, "raison": "cp"}),
                                 status=400, headers=_ESTIM_H)
    if cp.startswith(_HORS_ZONE.get(pays, ())):
        return https_fn.Response(json.dumps({"ok": False, "raison": "outre-mer"}),
                                 headers=_ESTIM_H)
    try:
        heure = time.strftime("%Y%m%d%H", time.gmtime())
        stock = _estim_cached(("stock",), 600,
                              lambda: amazon_mcf.get_inventory(list(_PACKS.values())))
        # Estimer sur un pack EN STOCK : sur un SKU à 0, Amazon répond par une
        # date de réassort (pack 2 mois épuisé le 27/11/2026 : « livré d'ici le
        # 21 janvier » affiché alors que 18 packs 1 an attendaient au dépôt).
        sku = next((s for s in dict.fromkeys(_PACKS.values()) if int(stock.get(s, 0)) > 0),
                   None)
        # Tout à 0 : Amazon refuse l'estimation (HTTP 400 « No inventory »). Le
        # stock partait avec l'erreur, et /shop affichait « En stock » par
        # défaut, commande ouverte (24/12/2026). On renvoie donc le stock seul.
        if sku is None:
            est = {"fulfillable": False, "earliest": "", "latest": ""}
        else:
            est = _estim_cached(("cp", pays, cp[:2], heure, sku), 3600,
                                lambda: amazon_mcf.preview(cp, sku=sku, country=pays))
    except Exception as e:
        print(f"[Estimation] {cp} : {e}")
        return https_fn.Response(json.dumps({"ok": False, "raison": "api"}),
                                 status=502, headers=_ESTIM_H)
    return https_fn.Response(json.dumps({
        "ok":       est["fulfillable"],
        "earliest": est["earliest"][:10],
        "latest":   est["latest"][:10],
        "stock":    {**{plan: int(stock.get(sku, 0)) for plan, sku in _PACKS.items()},
                     **_stock_fanny_affiche()},
    }), headers={**_ESTIM_H, "Cache-Control": "public, max-age=600"})


# --- Interface seule : Fanny saisit le n° de suivi -------------------------

# Rémunération de Fanny : 15 € par colis qu'ELLE expédie (lien du mail ou
# MyStrowFan ; pas l'admin panel). Chaque commande porte `remu_fanny` (montant
# figé à l'expédition) ; les paiements de Nicolas s'empilent dans
# meta/remuneration_fanny.versements. Dû = somme des colis − somme des versements.
_REMU_FANNY = ("meta", "remuneration_fanny")
_REMU_FANNY_TARIF = 15


def _par_fanny(par: str) -> bool:
    return par == "Fanny" or par.startswith("MyStrowFan")


def _remu_fanny_etat(db, detail: bool = False) -> dict:
    colis = []
    for snap in db.collection("boitier_commandes").where("plan", "==", "boitier").stream():
        d = snap.to_dict() or {}
        if d.get("remu_fanny"):
            colis.append({"ref": snap.id.replace("MS-", "")[:8],
                          "montant": float(d["remu_fanny"]),
                          "utc": float(d.get("shipped_utc") or 0),
                          "nom": str((d.get("address") or {}).get("name") or "")})
    colis.sort(key=lambda c: c["utc"])
    meta = db.collection(_REMU_FANNY[0]).document(_REMU_FANNY[1]).get()
    versements = sorted(((meta.to_dict() or {}).get("versements") or []) if meta.exists else [],
                        key=lambda v: float(v.get("utc") or 0))
    gagne = round(sum(c["montant"] for c in colis), 2)
    paye = round(sum(float(v.get("montant") or 0) for v in versements), 2)
    etat = {"tarif": _REMU_FANNY_TARIF, "nb_colis": len(colis), "gagne": gagne,
            "paye": paye, "du": round(gagne - paye, 2),
            "dernier_versement": versements[-1] if versements else None}
    if detail:
        etat["colis"] = colis
        etat["versements"] = versements
    return etat


@https_fn.on_request(max_instances=3)
def admin_remu_fanny(req: https_fn.Request) -> https_fn.Response:
    """Rémunération de Fanny depuis l'admin panel.
    POST - Authorization: Bearer <firebase_id_token> (ADMIN_EMAILS)
    {"action": "etat"} → état détaillé
    {"action": "payer", "montant": 45} → ajoute un versement, renvoie l'état"""
    if req.method == "OPTIONS":
        return _cors_preflight()
    admin = _verify_admin(req)
    h = {**_CORS_HEADERS, "Content-Type": "application/json"}
    if not admin:
        return https_fn.Response(json.dumps({"error": "Accès réservé aux administrateurs"}),
                                 status=403, headers=h)
    try:
        body = json.loads(req.data or b"{}")
    except Exception:
        body = {}
    db = _get_db()
    try:
        if body.get("action") == "payer":
            try:
                montant = round(float(body.get("montant")), 2)
            except (TypeError, ValueError):
                montant = 0
            if not 0 < montant <= 10000:
                return https_fn.Response(json.dumps({"error": "Montant invalide"}),
                                         status=400, headers=h)
            db.collection(_REMU_FANNY[0]).document(_REMU_FANNY[1]).set(
                {"versements": firestore.ArrayUnion([{
                    "utc": time.time(), "montant": montant, "par": admin}])}, merge=True)
            print(f"[admin_remu_fanny] versement {montant} € par {admin}")
        return https_fn.Response(json.dumps({"ok": True, **_remu_fanny_etat(db, detail=True)}),
                                 headers=h)
    except Exception as e:
        traceback.print_exc()
        return https_fn.Response(json.dumps({"error": str(e)}), status=500, headers=h)


_TRANSPORTEURS = {
    "colissimo":     ("Colissimo", "https://www.laposte.fr/outils/suivre-vos-envois?code={}"),
    "lettre_suivie": ("La Poste - Lettre suivie", "https://www.laposte.fr/outils/suivre-vos-envois?code={}"),
    "mondial_relay": ("Mondial Relay", "https://www.mondialrelay.fr/suivi-de-colis/"),
    "chronopost":    ("Chronopost", "https://www.chronopost.fr/tracking-no-cms/suivi-page?listeNumerosLT={}"),
}


def _suivi_enregistre(cmd: dict) -> bool:
    """Expédiée AVEC un n° de suivi. Une commande passée en « shipped » à la main
    sans numéro (12/11/2026 : César, Eliot) n'a jamais prévenu le client."""
    return cmd.get("status") == "shipped" and bool(cmd.get("packages"))


def _enregistrer_suivi(ref, cmd: dict, order_id: str, transp: str, suivi: str,
                       par: str) -> dict | None:
    """Pose le suivi d'une interface seule et prévient le client.

    Commun à la page de Fanny et à l'admin panel. Une commande déjà expédiée
    est une correction : le client reçoit le nouveau numéro, signalé comme tel.
    Retourne le colis enregistré, ou None si transporteur / numéro invalides.
    """
    # Caractères invisibles d'un copier-coller (U+200E…) : seuls A-Z 0-9 comptent.
    code = re.sub(r"[^A-Z0-9]", "", (suivi or "").upper())
    if transp not in _TRANSPORTEURS or not re.fullmatch(r"[A-Z0-9]{6,40}", code):
        return None
    nom, url = _TRANSPORTEURS[transp]
    colis = {"carrier": nom, "tracking": code, "url": url.format(code)}
    correction = _suivi_enregistre(cmd)
    maj = {"status": "shipped", "packages": [colis], "shipped_by": par}
    if correction:
        maj["previous_packages"] = cmd.get("packages") or []
        maj["corrected_utc"] = time.time()
    elif cmd.get("status") == "shipped":
        # Passée en « expédiée » à la main sans numéro : le colis est parti
        # depuis longtemps, le stock a déjà été recompté. Seuls le numéro et le
        # mail au client manquent.
        maj["shipped_utc"] = float(cmd.get("shipped_utc") or time.time())
    else:
        maj["shipped_utc"] = time.time()
        # L'interface (ou la boîte du pack) quitte l'étagère de Fanny, quel
        # que soit le chemin de saisie.
        pile = _STOCK_FANNY_PLAN.get(cmd.get("plan") or "boitier", "boitier")
        _stock_fanny_bouger(_get_db(), **{pile: -int(cmd.get("quantity") or 1)})
        if _par_fanny(par):
            # Montant figé sur la commande : un changement de tarif ne touche
            # pas les colis déjà expédiés. Une correction ne le repose pas.
            maj["remu_fanny"] = _REMU_FANNY_TARIF
    ref.update(maj)
    ref_client = order_id.replace("MS-", "")[:8]
    _email_pack_expedie(cmd.get("email", ""), [colis], ref_client,
                        cmd.get("lang") or "fr",
                        objet="interface" if cmd.get("plan") == "boitier" else "pack",
                        correction=correction)
    a = cmd.get("address") or {}
    dest = html_escape(f"{a.get('name', '')} - {a.get('postal_code', '')} {a.get('city', '')}")
    quoi = ("Suivi corrigé" if correction else
            "Interface expédiée" if cmd.get("plan") == "boitier" else "Pack expédié")
    _alert_admin(f"MyStrow - {quoi} ({ref_client}, par {par})",
                 f"<p>{html_escape(cmd.get('email', ''))} → {dest}<br>{nom} : <b>{code}</b></p>")
    return colis


def _page_expedition(titre: str, corps: str, status: int = 200) -> https_fn.Response:
    page = f"""<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>MyStrow - {titre}</title><style>
body{{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:0;padding:24px 16px}}
main{{max-width:460px;margin:auto}} h1{{font-size:22px}} .box{{background:#1c1c1c;border-radius:10px;padding:14px;margin:14px 0;line-height:1.5}}
label{{display:block;margin:14px 0 6px;font-weight:600}} select,input{{width:100%;box-sizing:border-box;padding:12px;font-size:17px;border-radius:8px;border:1px solid #444;background:#222;color:#eee}}
button{{margin-top:20px;width:100%;padding:14px;font-size:17px;font-weight:700;border:0;border-radius:8px;background:#e2ce16;color:#111}}
.ok{{color:#7ddc8a}} .err{{color:#ff8a8a}}</style></head><body><main>{corps}</main></body></html>"""
    return https_fn.Response(page, status=status, headers={"Content-Type": "text/html; charset=utf-8"})


@https_fn.on_request(max_instances=3)
def boitier_expedie(req: https_fn.Request) -> https_fn.Response:
    """Lien du mail de Fanny : GET = formulaire, POST = suivi envoyé au client."""
    order_id = (req.args.get("id") or req.form.get("id") or "").strip()
    jeton = (req.args.get("k") or req.form.get("k") or "").strip()
    if not order_id or not hmac.compare_digest(jeton, _jeton_expedition(order_id)):
        return _page_expedition("Lien invalide", "<h1 class='err'>Lien invalide</h1>"
                                "<p>Reprends le bouton du mail de commande.</p>", 403)
    ref = _get_db().collection("boitier_commandes").document(order_id)
    cmd = ref.get().to_dict() or {}
    if not _expediee_par_fanny(cmd):
        return _page_expedition("Commande inconnue", "<h1 class='err'>Commande introuvable</h1>", 404)
    ref_client = order_id.replace("MS-", "")[:8]
    a = cmd.get("address") or {}
    dest = html_escape(f"{a.get('name', '')} - {a.get('postal_code', '')} {a.get('city', '')}")

    if _suivi_enregistre(cmd):
        p = (cmd.get("packages") or [{}])[0]
        return _page_expedition("Déjà expédiée", f"<h1 class='ok'>✓ Déjà expédiée</h1><div class='box'>"
                                f"Réf. {ref_client} → {dest}<br>{html_escape(p.get('carrier', ''))} : "
                                f"<b>{html_escape(p.get('tracking', ''))}</b></div>"
                                "<p>Le client a reçu son n° de suivi. Erreur de numéro ? Préviens Nicolas.</p>")

    erreur = ""
    if req.method == "POST":
        colis = _enregistrer_suivi(ref, cmd, order_id, req.form.get("transporteur") or "",
                                   req.form.get("suivi") or "", "Fanny")
        if colis:
            return _page_expedition("Merci", f"<h1 class='ok'>✓ C'est envoyé !</h1><div class='box'>"
                                    f"Réf. {ref_client} → {dest}<br>{colis['carrier']} : "
                                    f"<b>{html_escape(colis['tracking'])}</b></div>"
                                    "<p>Le client vient de recevoir son n° de suivi. Merci Fanny 🙏</p>")
        erreur = "<p class='err'>Choisis le transporteur et vérifie le numéro (lettres et chiffres).</p>"

    options = "".join(f"<option value='{k}'>{v[0]}</option>" for k, v in _TRANSPORTEURS.items())
    return _page_expedition("Expédition", f"""<h1>📦 Expédition {ref_client}</h1>
<div class="box">{int(cmd.get('quantity') or 1)} × interface USB-DMX<br>→ {dest}</div>{erreur}
<form method="post"><input type="hidden" name="id" value="{html_escape(order_id)}">
<input type="hidden" name="k" value="{html_escape(jeton)}">
<label for="t">Transporteur</label><select id="t" name="transporteur">{options}</select>
<label for="s">N° de suivi</label><input id="s" name="suivi" autocomplete="off" autocapitalize="characters" required>
<button type="submit">Envoyer le suivi au client</button></form>""")


@https_fn.on_request(max_instances=3)
def admin_boitier_suivi(req: https_fn.Request) -> https_fn.Response:
    """Saisie / correction du suivi d'une interface seule depuis l'admin panel.
    POST - Authorization: Bearer <firebase_id_token> (ADMIN_EMAILS)
    Body : {"order_id": "MS-…", "transporteur": "colissimo", "suivi": "6A…"}"""
    if req.method == "OPTIONS":
        return _cors_preflight()
    admin = _verify_admin(req)
    h = {**_CORS_HEADERS, "Content-Type": "application/json"}
    if not admin:
        return https_fn.Response(json.dumps({"error": "Accès réservé aux administrateurs"}),
                                 status=403, headers=h)
    try:
        body = json.loads(req.data or b"{}")
    except Exception:
        body = {}
    order_id = str(body.get("order_id") or "").strip()
    if not order_id:
        return https_fn.Response(json.dumps({"error": "order_id manquant"}), status=400, headers=h)
    ref = _get_db().collection("boitier_commandes").document(order_id)
    cmd = ref.get().to_dict() or {}
    if not _expediee_par_fanny(cmd):
        return https_fn.Response(json.dumps({"error": "Commande d'interface seule introuvable"}),
                                 status=404, headers=h)
    colis = _enregistrer_suivi(ref, cmd, order_id, str(body.get("transporteur") or ""),
                               str(body.get("suivi") or ""), admin)
    if not colis:
        return https_fn.Response(json.dumps({"error": "Transporteur ou n° de suivi invalide"}),
                                 status=400, headers=h)
    return https_fn.Response(json.dumps({"ok": True, "package": colis}), status=200, headers=h)


# --- Alerte « vente Amazon » ------------------------------------------------

def _run_ventes_amazon() -> int:
    """Prévient l'admin de chaque nouvelle commande Amazon.fr des packs.

    Le curseur (`meta/ventes_amazon.depuis`) part de « maintenant » au premier
    passage : pas de rafale de mails pour l'historique. Chaque commande est
    réservée par `create()` dans `ventes_amazon/{id}`, comme les événements
    Stripe : deux passages qui se chevauchent n'envoient pas deux mails.
    Les commandes MCF du site ont un canal « Non-Amazon » : ignorées ici, elles
    ont déjà leur propre mail.
    """
    if not amazon_mcf.configured():
        return 0
    db = _get_db()
    meta = db.collection("meta").document("ventes_amazon")
    maintenant = time.time()
    depuis = float((meta.get().to_dict() or {}).get("depuis") or 0)
    if not depuis:
        meta.set({"depuis": maintenant})
        return 0
    # 10 min de recouvrement : une commande créée pendant le passage précédent
    # n'est pas perdue, et le verrou par commande évite le doublon.
    apres = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(depuis - 600))
    commandes = amazon_mcf.get_orders(apres)
    n = 0
    stock = None
    for cmd in commandes:
        if not str(cmd.get("SalesChannel", "")).startswith("Amazon"):
            continue
        oid = cmd.get("AmazonOrderId", "")
        try:
            db.collection("ventes_amazon").document(oid).create({
                "date":   cmd.get("PurchaseDate", ""),
                "statut": cmd.get("OrderStatus", ""),
                "vu_utc": maintenant,
            })
        except Conflict:
            continue
        try:
            items = amazon_mcf.get_order_items(oid)
        except Exception as e:
            print(f"[Ventes Amazon] Lignes de {oid} illisibles : {e}")
            items = []
        if stock is None:
            try:
                stock = amazon_mcf.get_inventory(list(_PACKS.values()))
            except Exception:
                stock = {}
        lignes = "<br>".join(
            f"{it.get('QuantityOrdered', 1)} × <b>{it.get('SellerSKU', '?')}</b>"
            f" - {(it.get('ItemPrice') or {}).get('Amount', '?')} €"
            for it in items) or "(détail indisponible, commande en attente)"
        reste = " · ".join(f"{sku} : {q}" for sku, q in sorted((stock or {}).items()))
        # Une commande déjà annulée au premier passage n'est pas une vente :
        # Amazon la renvoie avec 0 article et sans prix.
        if cmd.get("OrderStatus") == "Canceled":
            sujet, titre = f"❌ MyStrow - Commande Amazon annulée ({oid})", "Commande annulée sur Amazon"
        else:
            sujet, titre = f"🛒 MyStrow - Vente Amazon ({oid})", "Nouvelle vente sur Amazon"
        # Client Amazon Business : la politique Amazon exige une facture chargée
        # dans le jour ouvré qui suit l'expédition (taux de défaut ≤ 5 %, sinon
        # désactivation du compte). Le VCS est inaccessible (n° TVA rattaché à
        # la Guadeloupe) et le rôle SP-API « Facturation des taxes » est
        # restreint : la facture se fait donc à la main, d'où l'alerte.
        business = ""
        if cmd.get("IsBusinessOrder") and cmd.get("OrderStatus") != "Canceled":
            sujet = f"🧾 FACTURE À CHARGER - Commande Amazon Business ({oid})"
            titre = "Vente Amazon BUSINESS : facture obligatoire"
            business = f"""
<div class="box">⚠️ <b>Client Amazon Business.</b> Charger la facture
<b>au plus tard le jour ouvré qui suit l'expédition</b> (FBA : souvent dès
aujourd'hui).<br>1. Créer la facture dans Axonaut (TVA 20 % si livrée en
métropole ; 0 % autoliquidation si pro UE avec n° de TVA).<br>2. La charger
ici : <a href="https://sellercentral.amazon.fr/orders-v3/order/{oid}">commande
{oid}</a> → « Télécharger la facture ».</div>"""
        _alert_admin(sujet, f"""
<h2>{titre}</h2>{business}
<div class="box">{lignes}<br>Commande <b>{oid}</b> - {cmd.get('OrderStatus', '')}
({cmd.get('FulfillmentChannel', '')})</div>
<p>Stock FBA restant : {reste or '?'}</p>""")
        n += 1
    meta.set({"depuis": maintenant})
    return n


def _run_avis_amazon() -> list[str]:
    """Demande un avis pour chaque commande Amazon.fr devenue éligible.

    Parcourt les commandes expédiées des 40 derniers jours (la fenêtre Amazon
    s'arrête 30 jours après la livraison). Pour chacune, c'est l'API qui dit si
    la demande est possible maintenant. Une commande traitée est notée dans
    `avis_amazon/{id}` : elle n'est plus réinterrogée.
    """
    if not amazon_mcf.configured():
        return []
    db = _get_db()
    apres = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 40 * 86400))
    faites = []
    for cmd in amazon_mcf.get_orders_expediees(apres):
        if not str(cmd.get("SalesChannel", "")).startswith("Amazon"):
            continue   # MCF du site : pas de demande d'avis possible
        oid = cmd.get("AmazonOrderId", "")
        ref = db.collection("avis_amazon").document(oid)
        if ref.get().exists:
            continue
        time.sleep(1.1)   # quota Solicitations : 1 requête/s
        try:
            if not amazon_mcf.avis_possible(oid):
                continue   # trop tôt (< 5 j après livraison) ou déjà demandé à la main
            time.sleep(1.1)
            amazon_mcf.demander_avis(oid)
        except amazon_mcf.SpApiError as e:
            if e.status == 403:
                # Rôle « Communication avec l'acheteur » absent : inutile d'insister.
                raise
            print(f"[Avis Amazon] {oid} : {e}")
            continue
        ref.set({"demande_utc": time.time(), "achat": cmd.get("PurchaseDate", "")})
        faites.append(oid)
    # Pas de mail récapitulatif : Nicolas n'en veut pas (16/11/2026). La trace
    # reste dans `avis_amazon/{id}` et dans les logs de la fonction.
    return faites


def _id_of(value) -> str:
    """Un champ Stripe peut arriver en identifiant nu ou en objet étendu."""
    if isinstance(value, dict):
        return value.get("id") or ""
    return value or ""


def _subscription_id_from_invoice(invoice: dict) -> str:
    """Identifiant d'abonnement d'une facture, quel que soit son emplacement.

    Stripe a sorti `subscription` de la racine de l'objet invoice : il vit
    maintenant sous `parent.subscription_details.subscription`. Comme
    `_stripe_get` n'épingle aucune version d'API, la forme reçue dépend de la
    version configurée sur le endpoint webhook - on lit donc les deux, plus les
    lignes de facture en dernier recours.
    """
    sub = _id_of(invoice.get("subscription"))
    if sub:
        return sub

    details = (invoice.get("parent") or {}).get("subscription_details") or {}
    sub = _id_of(details.get("subscription"))
    if sub:
        return sub

    for line in (invoice.get("lines") or {}).get("data") or []:
        sub = _id_of(line.get("subscription"))
        if sub:
            return sub
        item = (line.get("parent") or {}).get("subscription_item_details") or {}
        sub = _id_of(item.get("subscription"))
        if sub:
            return sub
    return ""


def _known_plan_from_price(price_id: str) -> str:
    """Plan correspondant à un price Stripe, ou "" s'il est inconnu.

    `_get_plan_type` retombe sur "monthly" pour tout price non reconnu : c'est
    tenable au checkout, jamais en repli sur un renouvellement (un annuel se
    verrait rétrogradé sans le moindre signe).
    """
    if not price_id:
        return ""
    for plan, getter in (("monthly",  _stripe_price_monthly),
                         ("annual",   _stripe_price_annual),
                         ("lifetime", _stripe_price_lifetime)):
        try:
            if price_id == getter():
                return plan
        except Exception:
            continue
    return ""


def _price_id_from_invoice(invoice: dict) -> str:
    """Prix facturé, lu sur la 1re ligne (ancien `price`, nouveau `pricing`)."""
    for line in (invoice.get("lines") or {}).get("data") or []:
        price = _id_of(line.get("price"))
        if price:
            return price
        details = (line.get("pricing") or {}).get("price_details") or {}
        price = _id_of(details.get("price"))
        if price:
            return price
    return ""


def _on_invoice_paid(invoice: dict) -> None:
    """Renouvellement mensuel / annuel."""
    # On ignore la 1ère facture (déjà gérée par checkout.session.completed)
    if invoice.get("billing_reason") == "subscription_create":
        return

    customer_id = invoice.get("customer", "")
    sub_id      = _subscription_id_from_invoice(invoice)
    email       = invoice.get("customer_email", "")
    # TTC encaissé, remise déduite (amount_paid est toujours net de promo).
    _amt        = invoice.get("amount_paid")
    amount_ttc  = (_amt / 100.0) if _amt is not None else None
    stripe_ref  = invoice.get("id", "")
    cust_name   = invoice.get("customer_name") or ""
    cust_address = invoice.get("customer_address") or {}
    tax_rate, stripe_tax = _stripe_tax_details(invoice)
    vat_number = _stripe_vat_number(invoice)

    uid = _find_uid_by_customer(customer_id)
    if not uid:
        print(f"[invoice.paid] UID introuvable pour customer {customer_id}")
        return

    # Plan facturé. On ne retombe JAMAIS en silence sur "monthly" : un annuel
    # renouvelé s'en trouverait rétrogradé, et _compute_expiry lui donnerait
    # 31 jours d'accès au lieu de 366 - client payant coupé au bout d'un mois.
    # (Dégât déjà constaté : cf. fix_annual_licenses.py.)
    plan_type = ""
    if sub_id:
        try:
            sub       = _stripe_get(f"/subscriptions/{sub_id}")
            price_id  = sub["items"]["data"][0]["price"]["id"]
            plan_type = _known_plan_from_price(price_id)
        except Exception as e:
            print(f"[invoice.paid] abonnement {sub_id} illisible : {e}")
    else:
        print("[invoice.paid] aucun subscription_id dans la facture "
              f"{invoice.get('id', '?')} - repli sur la ligne de facture")

    if not plan_type:
        plan_type = _known_plan_from_price(_price_id_from_invoice(invoice))
    if not plan_type:
        # Dernier recours : le plan déjà enregistré pour ce client.
        _doc = _get_db().collection("licenses").document(uid).get()
        plan_type = ((_doc.to_dict() or {}).get("plan_type") or "") if _doc.exists else ""
    if not plan_type:
        plan_type = "monthly"
        print(f"[invoice.paid] plan indéterminable pour {email} - defaut 'monthly'")

    lang      = _lang_for_uid(uid)
    # Une facture payée ne doit jamais RACCOURCIR une licence : un client qui a
    # activé un boîtier (12 mois d'un coup) et paie aussi 31 jours d'abonnement
    # verrait sinon son année remplacée par un mois au prochain prélèvement.
    expiry_ts = max(_compute_expiry(plan_type), _boitier_floor(uid))
    _set_license(uid, email, plan_type, expiry_ts,
                 stripe_customer_id=customer_id,
                 stripe_subscription_id=sub_id,
                 lang=lang)

    _email_renewal(email, expiry_ts, lang)

    # Brevo - la nouvelle date d'expiration doit suivre, sinon la relance
    # partirait sur une echeance deja repoussee.
    _brevo_sync_client(email, uid, plan_type, expiry_ts, lang, sub_id or "")

    company_id = _axonaut_get_or_create_company(email, cust_name, address=cust_address,
                                                uid=uid, vat_number=vat_number)
    _axonaut_create_invoice(company_id, plan_type, amount_ttc, stripe_ref=stripe_ref,
                            uid=uid, tax_rate_stripe=tax_rate, stripe_tax=stripe_tax)

    print(f"[invoice.paid] {email} - expire {_fmt_date(expiry_ts)}")


def _on_subscription_deleted(subscription: dict) -> None:
    """Abonnement annulé - révoque la licence."""
    customer_id = subscription.get("customer", "")
    uid         = _find_uid_by_customer(customer_id)
    if not uid:
        print(f"[subscription.deleted] UID introuvable pour customer {customer_id}")
        return
    if _est_lifetime(uid):
        # Abonnement annuel résilié après un passage à vie : rien à révoquer.
        print(f"[subscription.deleted] uid={uid} à vie - fin d'abonnement ignorée")
        return

    lang = _lang_for_uid(uid)
    _revoke_license(uid)

    email = subscription.get("customer_email", "")
    if not email:
        try:
            email = auth.get_user(uid).email
        except Exception:
            pass
    if email:
        _email_cancelled(email, lang)

    print(f"[subscription.deleted] uid={uid} - licence révoquée")


def _on_payment_failed(invoice: dict) -> None:
    """Échec de paiement - email + période de grâce.

    On ne coupe pas la licence tout de suite : Stripe va relancer le paiement
    et le client peut mettre sa carte à jour. La licence reste active encore
    _GRACE_DAYS jours. Si Stripe finit par annuler / passer en 'unpaid',
    elle sera révoquée par _on_subscription_deleted / _on_subscription_updated.

    On ignore l'échec de la 1ère facture (billing_reason == 'subscription_create') :
    c'est une inscription qui n'a jamais abouti, donc aucune licence n'existe -
    inutile d'envoyer un email « paiement échoué » à un non-client.
    """
    if invoice.get("billing_reason") == "subscription_create":
        print("[invoice.payment_failed] 1er paiement échoué (inscription non aboutie) - ignoré")
        return

    customer_id = invoice.get("customer", "")
    email       = invoice.get("customer_email", "")

    uid  = _find_uid_by_customer(customer_id)
    lang = _lang_for_uid(uid)
    if uid:
        _apply_payment_grace(uid)
        if not email:
            try:
                email = auth.get_user(uid).email
            except Exception:
                pass

    if email:
        _email_payment_failed(email, lang)
    print(f"[invoice.payment_failed] {email} - grâce {_GRACE_DAYS}j (uid={uid})")


def _on_subscription_updated(subscription: dict) -> None:
    """Abonnement modifié - révoque si Stripe l'a passé en 'unpaid' ou 'canceled'.

    Filet de sécurité : selon les réglages de relance Stripe, un abonnement
    impayé peut être marqué 'unpaid' (ou 'canceled') SANS déclencher
    customer.subscription.deleted. Sans ce handler, la licence resterait
    active indéfiniment. On ignore tous les autres changements de statut.
    """
    status = subscription.get("status", "")
    if status not in ("unpaid", "canceled"):
        return

    customer_id = subscription.get("customer", "")
    uid         = _find_uid_by_customer(customer_id)
    if not uid:
        print(f"[subscription.updated] UID introuvable pour customer {customer_id} (status={status})")
        return
    if _est_lifetime(uid):
        print(f"[subscription.updated] uid={uid} à vie - statut {status} ignoré")
        return

    lang = _lang_for_uid(uid)
    _revoke_license(uid)

    email = subscription.get("customer_email", "")
    if not email:
        try:
            email = auth.get_user(uid).email
        except Exception:
            pass
    if email:
        _email_cancelled(email, lang)

    print(f"[subscription.updated] uid={uid} status={status} - licence révoquée")


# ===========================================================================
# CLOUD FUNCTION: change_password (espace « Mon compte » du site)
# ===========================================================================

@https_fn.on_request(max_instances=5)
def change_password(req: https_fn.Request) -> https_fn.Response:
    """
    POST /change_password, Authorization: Bearer <idToken>, body {"password": "..."}

    04/12/2026. Le client choisit lui-même son mot de passe depuis compte.html.

    Preuve du mot de passe actuel : la page se reconnecte d'abord avec
    (email, mot de passe actuel) et n'envoie que le jeton TOUT FRAIS obtenu ;
    on exige ici une authentification de moins de 5 minutes (`auth_time`).
    Un jeton volé ou une session restée ouverte ne suffit donc pas.

    ⚠ `licenses/{uid}.password` (copie en clair renvoyée par send_reset_email)
    est EFFACÉE, pas mise à jour : on ne stocke pas en clair un mot de passe
    choisi par le client (souvent réutilisé ailleurs). Après un oubli,
    send_reset_email, ne trouvant plus de copie, en génère un neuf et l'envoie.
    Le changement révoque les sessions : les ordinateurs redemandent une
    connexion (fbc3_041 côté appli).
    """
    _C = _cors_app(req)
    _H = {**_C, "Content-Type": "application/json"}
    if req.method == "OPTIONS":
        return https_fn.Response("", status=204, headers=_C)
    if req.method != "POST":
        return https_fn.Response("Method not allowed", status=405, headers=_C)

    def _rep(ok: bool, msg: str = "", status: int = 200):
        return https_fn.Response(json.dumps({"ok": ok, "error": msg}), status=status, headers=_H)

    ah = req.headers.get("Authorization", "")
    if not ah.startswith("Bearer "):
        return _rep(False, "Session expirée, reconnectez-vous.", 401)
    try:
        _get_db()
        # check_revoked : un jeton émis AVANT un changement précédent est refusé.
        decoded = auth.verify_id_token(ah[7:], check_revoked=True)
    except Exception as e:
        print(f"[change_password] jeton invalide : {e}")
        return _rep(False, "Session expirée, reconnectez-vous.", 401)
    uid = decoded.get("uid", "")
    if time.time() - float(decoded.get("auth_time", 0)) > 300:
        return _rep(False, "Confirmez votre mot de passe actuel.", 403)

    try:
        body = json.loads(req.get_data() or b"{}")
    except Exception:
        return _rep(False, "Requête invalide.", 400)
    pwd = body.get("password")
    if not isinstance(pwd, str) or len(pwd) < 8:
        return _rep(False, "Le nouveau mot de passe doit faire au moins 8 caractères.", 400)
    if len(pwd) > 128:
        return _rep(False, "Mot de passe trop long (128 caractères maximum).", 400)

    try:
        auth.update_user(uid, password=pwd)
    except Exception as e:
        print(f"[change_password] update_user {uid} : {e}")
        return _rep(False, "Changement impossible, réessayez ou écrivez à nicolas@mystrow.fr.", 500)
    try:
        ref = _get_db().collection("licenses").document(uid)
        if ref.get().exists:
            ref.update({"password": firestore.DELETE_FIELD,
                        "password_changed_at": firestore.SERVER_TIMESTAMP})
    except Exception as e:
        # Le mot de passe EST changé ; seule la copie en clair est restée :
        # « oublié » renverrait l'ancien. On le journalise pour corriger à la main.
        print(f"[change_password] ⚠ copie en clair non effacée pour {uid} : {e}")
    print(f"[change_password] uid={uid} mot de passe changé")
    return _rep(True)


# ===========================================================================
# CLOUD FUNCTION: send_reset_email (reset mot de passe custom)
# ===========================================================================

@https_fn.on_request(max_instances=5)
def send_reset_email(req: https_fn.Request) -> https_fn.Response:
    """
    Endpoint HTTPS : POST /send_reset_email
    Body: {"email": "user@example.com"}
    Renvoie au client les identifiants stockés (email + mot de passe).

    ⚠️ CORS obligatoire : l'espace client du site (compte.html) appelle cet
    endpoint depuis le navigateur. Sans les en-têtes, le préflight OPTIONS
    tombait sur le 405 « Method not allowed » et l'appel n'atteignait jamais la
    fonction - c'est pour ça que le site est resté sur le lien Firebase natif.
    """
    _C = _cors_app(req)
    _H = {**_C, "Content-Type": "application/json"}

    if req.method == "OPTIONS":
        return https_fn.Response("", status=204, headers=_C)
    if req.method != "POST":
        return https_fn.Response("Method not allowed", status=405, headers=_C)

    try:
        body  = json.loads(req.get_data() or b"{}")
        email = (body.get("email") or "").strip().lower()
    except Exception:
        return https_fn.Response(
            json.dumps({"ok": False, "error": "JSON invalide"}),
            status=400, headers=_H,
        )

    if not email or "@" not in email:
        return https_fn.Response(
            json.dumps({"ok": False, "error": "Email invalide"}),
            status=400, headers=_H,
        )

    try:
        db = _get_db()

        # Vérifie que l'utilisateur existe. On répond `ok` sans rien envoyer :
        # ne jamais révéler si une adresse a un compte (anti-énumération).
        try:
            user = auth.get_user_by_email(email)
        except auth.UserNotFoundError:
            return https_fn.Response(
                json.dumps({"ok": True}),
                status=200, headers=_H,
            )

        uid = user.uid
        lic_ref = db.collection("licenses").document(uid)
        lic_doc = lic_ref.get()
        lic_data = lic_doc.to_dict() if lic_doc.exists else {}

        # ── Rate limiting : 3 emails max par heure ────────────────────────
        now = time.time()
        resets = [t for t in lic_data.get("reset_timestamps", []) if now - t < 3600]
        if len(resets) >= 3:
            return https_fn.Response(
                json.dumps({
                    "ok": False,
                    "error": (
                        "Limite atteinte (3 envois/heure).\n"
                        "Si vous avez toujours un problème, contactez le support : nicolas@mystrow.fr"
                    ),
                }),
                status=200, headers=_H,
            )

        # ── Récupère le mot de passe stocké, ou en génère un nouveau ─────
        pwd_to_send = lic_data.get("password")
        if not pwd_to_send:
            pwd_to_send = _generate_password(12)
            auth.update_user(uid, password=pwd_to_send)
            lic_ref.set({"password": pwd_to_send}, merge=True)

        # ── Envoi email ───────────────────────────────────────────────────
        lang = lic_data.get("lang") or "fr"
        pwd_box = f"""
  <div style="margin-bottom:10px;">
    ✉️ &nbsp;<b>{{email_label}}</b> <span style="color:#aaa;">{email}</span>
  </div>
  <div>
    🔑 &nbsp;<b>{{pwd_label}}</b><br>
    <span style="display:inline-block;margin-top:8px;padding:10px 20px;background:#0d0d0d;
      border:1px solid rgba(0,212,255,0.35);border-radius:8px;
      font-family:Consolas,monospace;font-size:20px;letter-spacing:5px;color:#00d4ff;
      box-shadow:0 0 12px rgba(0,212,255,0.15);">{pwd_to_send}</span>
  </div>"""
        if lang == "en":
            subject = "MyStrow - Your login credentials"
            content = f"""
<h2 style="color:#fff;margin-top:0;">Your MyStrow credentials</h2>
<p>Here are your credentials to access your MyStrow license:</p>
<div class="box">{pwd_box.format(email_label="Email:", pwd_label="Password:")}
</div>
<p style="margin-top:16px;">
  Open <b>MyStrow</b>, click <b>Log in</b> and enter these credentials.
</p>
<p style="color:#555;font-size:11px;border-top:1px solid #2a2a2a;padding-top:12px;margin-top:12px;">
  If you did not request this, please contact us: nicolas@mystrow.fr
</p>
"""
        else:
            subject = "MyStrow - Vos identifiants de connexion"
            content = f"""
<h2 style="color:#fff;margin-top:0;">Vos identifiants MyStrow</h2>
<p>Voici vos identifiants pour accéder à votre licence MyStrow :</p>
<div class="box">{pwd_box.format(email_label="Email :", pwd_label="Mot de passe :")}
</div>
<p style="margin-top:16px;">
  Ouvrez <b>MyStrow</b>, cliquez sur <b>Se connecter</b> et entrez ces identifiants.
</p>
<p style="color:#555;font-size:11px;border-top:1px solid #2a2a2a;padding-top:12px;margin-top:12px;">
  Si vous n'avez pas fait cette demande, contactez-nous : nicolas@mystrow.fr
</p>
"""
        _send_email(email, subject, content, lang=lang, raise_on_error=True)

        # Enregistre l'horodatage du reset
        resets.append(now)
        lic_ref.set({"reset_timestamps": resets}, merge=True)

        # Réponse volontairement IDENTIQUE à celle du compte inconnu : y
        # ajouter un « sent: true » donnerait un oracle pour savoir quelles
        # adresses ont un compte MyStrow.
        print(f"[send_reset_email] Email envoyé → {email}")
        return https_fn.Response(
            json.dumps({"ok": True}),
            status=200, headers=_H,
        )

    except Exception as e:
        # `_send_email` est appelé avec raise_on_error=True : un rejet SMTP
        # (destinataire qui bloque, boîte pleine, expéditeur en liste noire)
        # arrive ICI. On le remonte à l'appelant au lieu de le taire - c'est
        # exactement le cas qui laissait un client sans identifiants ET sans
        # aucun message d'erreur.
        print(f"[send_reset_email] Erreur : {e}")
        return https_fn.Response(
            json.dumps({"ok": False, "error": str(e)}),
            status=500, headers=_H,
        )


# ===========================================================================
# CONNEXION GOOGLE / APPLE
# ===========================================================================
#
# On n'active PAS les fournisseurs Google/Apple dans Firebase Auth : les
# comptes sont créés par le webhook Stripe avec l'e-mail payé, et Firebase
# soit supprimait le mot de passe (Gmail non vérifié), soit refusait la
# connexion (autre domaine, « needConfirmation »), soit créait un compte
# vide sans licence (Apple « Masquer mon e-mail »).
#
# À la place : le client obtient un jeton d'identité Google/Apple, cette
# fonction le vérifie, retrouve le compte MyStrow EXISTANT et renvoie un
# custom token Firebase (→ accounts:signInWithCustomToken côté client).
# Jamais de création de compte ici : pas de compte ⇒ NO_ACCOUNT.
#
# Rattachement mémorisé dans /oauth_links/{provider}:{sub} (lecture/écriture
# interdites aux clients par défaut) + copie d'affichage dans
# licenses/{uid}.oauth_links pour l'Espace compte.
#
# ⚠ create_custom_token exige que le compte de service de la fonction ait le
# rôle « Créateur de jetons du compte de service » (iam.serviceAccounts.signBlob).
#
# Config (.env) : GOOGLE_OAUTH_CLIENT_IDS / APPLE_OAUTH_CLIENT_IDS, listes
# séparées par des virgules (client ID web Google ; Services ID Apple).

_OAUTH_PROVIDERS = ("google", "apple")
_apple_jwks = None


def _oauth_client_ids(provider: str) -> set:
    key = "GOOGLE_OAUTH_CLIENT_IDS" if provider == "google" else "APPLE_OAUTH_CLIENT_IDS"
    return {c.strip() for c in _cfg(key).split(",") if c.strip()}


def _verify_oauth_identity(provider: str, token: str) -> dict:
    """Vérifie un jeton d'identité Google/Apple.
    Retourne {"sub", "email", "email_verified"} ou lève ValueError."""
    audiences = _oauth_client_ids(provider)
    if not audiences:
        raise ValueError(f"{provider} non configuré")

    if provider == "google":
        from google.auth.transport import requests as g_requests
        from google.oauth2 import id_token as g_id_token
        claims = g_id_token.verify_oauth2_token(token, g_requests.Request())
        if claims.get("aud") not in audiences:
            raise ValueError("audience Google inattendue")
    else:
        import jwt
        global _apple_jwks
        if _apple_jwks is None:
            _apple_jwks = jwt.PyJWKClient("https://appleid.apple.com/auth/keys")
        key = _apple_jwks.get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256"],
                            audience=list(audiences),
                            issuer="https://appleid.apple.com")

    # Apple renvoie email_verified en chaîne "true" ; Google en booléen.
    verified = str(claims.get("email_verified", "")).lower() == "true"
    return {
        "sub": str(claims["sub"]),
        "email": (claims.get("email") or "").strip().lower(),
        "email_verified": verified,
    }


def _oauth_link_ref(provider: str, sub: str):
    return _get_db().collection("oauth_links").document(f"{provider}:{sub}")


def _oauth_save_link(provider: str, ident: dict, uid: str) -> None:
    now = time.time()
    _oauth_link_ref(provider, ident["sub"]).set({
        "uid": uid, "provider": provider, "sub": ident["sub"],
        "email": ident["email"], "linked_utc": now,
    })
    _get_db().collection("licenses").document(uid).set({
        "oauth_links": {provider: {"email": ident["email"], "linked_utc": now}},
    }, merge=True)


# Boîte aux lettres pour l'app tablette : la page connexion-app (navigateur
# intégré) y dépose la session sous le `state` aléatoire choisi par l'app, que
# l'app relève ensuite. Le lien mystrow:// qui ramène l'app ne porte donc
# AUCUN jeton : une autre app qui intercepterait ce schéma n'obtient rien.
# Seul le hash du state sert de clé ; dépôt unique (create), retrait unique.
_HANDOFF_TTL_S = 600


def _oauth_handoff(db, action: str, body: dict, _resp):
    state = (body.get("state") or "").strip()
    if not (32 <= len(state) <= 128) or not all(c.isalnum() or c in "-_" for c in state):
        return _resp({"ok": False, "code": "BAD_REQUEST"}, 400)
    ref = db.collection("oauth_handoff").document(hashlib.sha256(state.encode()).hexdigest())

    if action == "handoff_put":
        refresh = (body.get("refresh_token") or "").strip()
        if not refresh or len(refresh) > 4096:
            return _resp({"ok": False, "code": "BAD_REQUEST"}, 400)
        try:
            ref.create({"refresh_token": refresh,
                        "email": (body.get("email") or "").strip()[:320],
                        "created": time.time()})
        except Conflict:
            return _resp({"ok": False, "code": "ALREADY_USED"}, 409)
        return _resp({"ok": True})

    snap = ref.get()
    if not snap.exists:
        return _resp({"ok": False, "code": "PENDING"}, 200)
    data = snap.to_dict() or {}
    ref.delete()
    if time.time() - float(data.get("created", 0)) > _HANDOFF_TTL_S:
        return _resp({"ok": False, "code": "EXPIRED"}, 410)
    return _resp({"ok": True, "refresh_token": data.get("refresh_token", ""),
                  "email": data.get("email", "")})


@https_fn.on_request(max_instances=10)
def oauth_login(req: https_fn.Request) -> https_fn.Response:
    """
    Endpoint HTTPS : POST /oauth_login
    Body : {"provider": "google"|"apple", "id_token": "...", "action": "login"|"link"|"unlink"}

    - login  : retrouve le compte (lien mémorisé, sinon même e-mail vérifié)
               → {"ok": true, "custom_token": "...", "email": "..."}
               → 404 {"ok": false, "code": "NO_ACCOUNT", "email": "..."}
    - link   : Authorization: Bearer <id_token Firebase> requis. Rattache
               l'identité Google/Apple au compte connecté (adresse différente).
    - unlink : Authorization: Bearer requis, pas d'id_token. Supprime le lien.
    """
    _C = _cors_app(req)
    _H = {**_C, "Content-Type": "application/json"}

    def _resp(payload: dict, status: int = 200) -> https_fn.Response:
        return https_fn.Response(json.dumps(payload), status=status, headers=_H)

    if req.method == "OPTIONS":
        return https_fn.Response("", status=204, headers=_C)
    if req.method != "POST":
        return https_fn.Response("Method not allowed", status=405, headers=_C)

    try:
        body = json.loads(req.get_data() or b"{}")
    except Exception:
        return _resp({"ok": False, "code": "BAD_REQUEST"}, 400)
    provider = (body.get("provider") or "").strip().lower()
    action   = (body.get("action") or "login").strip().lower()
    token    = (body.get("id_token") or "").strip()

    _ensure_init()
    db = _get_db()

    if action in ("handoff_put", "handoff_take"):
        return _oauth_handoff(db, action, body, _resp)

    if provider not in _OAUTH_PROVIDERS or action not in ("login", "link", "unlink"):
        return _resp({"ok": False, "code": "BAD_REQUEST"}, 400)

    if action == "unlink":
        uid = _verify_token(req)
        if not uid:
            return _resp({"ok": False, "code": "UNAUTHORIZED"}, 401)
        for snap in (db.collection("oauth_links")
                     .where("uid", "==", uid).where("provider", "==", provider)
                     .stream()):
            snap.reference.delete()
        db.collection("licenses").document(uid).set(
            {"oauth_links": {provider: firestore.DELETE_FIELD}}, merge=True)
        print(f"[oauth_login] unlink {provider} uid={uid}")
        return _resp({"ok": True})

    if not token:
        return _resp({"ok": False, "code": "BAD_REQUEST"}, 400)
    try:
        ident = _verify_oauth_identity(provider, token)
    except Exception as e:
        print(f"[oauth_login] jeton {provider} refusé : {e}")
        return _resp({"ok": False, "code": "INVALID_TOKEN"}, 401)

    link_ref = _oauth_link_ref(provider, ident["sub"])
    link = link_ref.get()
    linked_uid = (link.to_dict() or {}).get("uid") if link.exists else None

    if action == "link":
        uid = _verify_token(req)
        if not uid:
            return _resp({"ok": False, "code": "UNAUTHORIZED"}, 401)
        if linked_uid and linked_uid != uid:
            return _resp({"ok": False, "code": "ALREADY_LINKED"}, 409)
        _oauth_save_link(provider, ident, uid)
        print(f"[oauth_login] link {provider} {ident['email']} → uid={uid}")
        return _resp({"ok": True, "email": ident["email"]})

    # ── login ────────────────────────────────────────────────────────────
    uid = None
    if linked_uid:
        try:
            auth.get_user(linked_uid)
            uid = linked_uid
        except auth.UserNotFoundError:
            link_ref.delete()   # compte supprimé depuis : lien orphelin
    if uid is None and ident["email"] and ident["email_verified"]:
        try:
            uid = auth.get_user_by_email(ident["email"]).uid
            _oauth_save_link(provider, ident, uid)
        except auth.UserNotFoundError:
            pass
    if uid is None:
        print(f"[oauth_login] aucun compte pour {provider} {ident['email']}")
        return _resp({"ok": False, "code": "NO_ACCOUNT", "email": ident["email"]}, 404)

    user = auth.get_user(uid)
    if user.disabled:
        return _resp({"ok": False, "code": "USER_DISABLED"}, 403)
    custom = auth.create_custom_token(uid)
    if isinstance(custom, bytes):
        custom = custom.decode()
    print(f"[oauth_login] login {provider} {ident['email']} → uid={uid}")
    return _resp({"ok": True, "custom_token": custom, "email": user.email or ident["email"]})


# ===========================================================================
# CLOUD FUNCTION ENTRY POINT
# ===========================================================================

_HANDLERS = {
    "checkout.session.completed":    _on_checkout_completed,
    "invoice.payment_succeeded":     _on_invoice_paid,
    "customer.subscription.deleted": _on_subscription_deleted,
    "customer.subscription.updated": _on_subscription_updated,
    "invoice.payment_failed":        _on_payment_failed,
    "charge.refunded":               _on_charge_refunded,
}


def _make_fixture_uuid(name: str, manufacturer: str) -> str:
    """Genere un UUID stable et deterministe depuis name + manufacturer."""
    key = f"{manufacturer.lower().strip()}:{name.lower().strip()}".encode()
    h   = hashlib.md5(key).hexdigest()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


# ===========================================================================
# CLOUD FUNCTION: gdtf_upload (admin - import profils complets)
# ===========================================================================

@https_fn.on_request(max_instances=5, timeout_sec=300)
def gdtf_upload(req: https_fn.Request) -> https_fn.Response:
    """
    Endpoint HTTPS : POST /gdtf_upload
    Recoit des fixtures deja parsees (depuis admin panel) et les ecrit dans
    Firestore gdtf_fixtures avec leur profil complet (modes[].profile).
    Protege par Firebase ID token (Authorization: Bearer <token>).
    Body: {"fixtures": [{name, manufacturer, fixture_type, source, uuid, modes: [{name, channelCount, profile: [...]}]}]}
    """
    # Initialiser Firebase Admin avant toute vérification de token
    _get_db()

    auth_header = req.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return https_fn.Response(
            json.dumps({"ok": False, "error": "Token manquant - reconnectez-vous à l'admin panel"}),
            status=403,
            headers={"Content-Type": "application/json"},
        )
    id_token = auth_header[len("Bearer "):]
    try:
        decoded = auth.verify_id_token(id_token)
        print(f"[gdtf_upload] Accès autorisé pour {decoded.get('email', decoded.get('uid'))}")
    except Exception as e:
        print(f"[gdtf_upload] Token invalide : {e}")
        return https_fn.Response(
            json.dumps({"ok": False, "error": "Token invalide ou expiré - reconnectez-vous"}),
            status=403,
            headers={"Content-Type": "application/json"},
        )

    try:
        body     = json.loads(req.get_data() or b"{}")
        fixtures = body.get("fixtures", [])
    except Exception as e:
        return https_fn.Response(
            json.dumps({"ok": False, "error": f"JSON invalide : {e}"}),
            status=400,
            headers={"Content-Type": "application/json"},
        )

    if not fixtures:
        return https_fn.Response(
            json.dumps({"ok": False, "error": "Aucune fixture dans la requete"}),
            status=400,
            headers={"Content-Type": "application/json"},
        )

    try:
        db = _get_db()

        meta_ref    = db.collection("gdtf_library").document("meta")
        meta_doc    = meta_ref.get()
        current_ver = meta_doc.get("libraryVersion") if meta_doc.exists else 0
        new_ver     = (current_ver or 0) + 1

        batch   = db.batch()
        ops     = 0
        written = 0
        errors  = []

        def _commit_if_full():
            nonlocal batch, ops
            if ops >= 450:
                batch.commit()
                batch = db.batch()
                ops   = 0

        for fx in fixtures:
            name = fx.get("name", "").strip()
            mfr  = fx.get("manufacturer", "").strip()
            if not name:
                errors.append("Fixture sans nom ignoree")
                continue

            # UUID : genere de facon deterministe si absent
            uuid = (fx.get("uuid") or "").strip()
            if not uuid:
                uuid = _make_fixture_uuid(name, mfr)

            # Firestore doc IDs ne peuvent pas contenir '/' (ex: uuid OFL = "ofl:mfr/fixture")
            doc_id = uuid.replace("/", "_")

            doc_data = {
                "uuid":         uuid,
                "name":         name,
                "manufacturer": mfr,
                "fixture_type": fx.get("fixture_type", "PAR LED"),
                "source":       fx.get("source", "custom"),
                "modes":        fx.get("modes", []),
                "has_profile":  True,
                "updatedAtVersion": new_ver,
            }

            # Tracabilite juridique des profils issus d'une contribution
            # utilisateur : licence d'origine, mention d'attribution a afficher
            # et identifiant du contributeur. Champs optionnels : les imports
            # admin classiques ne les portent pas.
            for _k in ("license", "attribution", "contributor_uid",
                       "contributed_by", "declared_source"):
                if fx.get(_k):
                    doc_data[_k] = fx[_k]

            ref      = db.collection("gdtf_fixtures").document(doc_id)
            existing = ref.get()
            if existing.exists:
                batch.update(ref, doc_data)
            else:
                doc_data["addedAtVersion"] = new_ver
                batch.set(ref, doc_data)
            written += 1
            ops += 1
            _commit_if_full()

        if ops > 0:
            batch.commit()

        # Mise a jour meta
        meta_ref.set({"libraryVersion": new_ver, "lastSync": time.time()}, merge=True)

        result = {
            "ok":         True,
            "written":    written,
            "errors":     errors,
            "newVersion": new_ver,
        }
        print(f"[gdtf_upload] {written} fixture(s) ecrites en Firestore")
        return https_fn.Response(
            json.dumps(result),
            status=200,
            headers={"Content-Type": "application/json"},
        )

    except Exception as exc:
        print(f"[gdtf_upload] ERREUR: {exc}")
        return https_fn.Response(
            json.dumps({"ok": False, "error": str(exc)}),
            status=500,
            headers={"Content-Type": "application/json"},
        )


# ===========================================================================
# CLOUD FUNCTION: fixture_submit (contribution utilisateur -> moderation)
# ===========================================================================

# Provenances redistribuables, avec la licence imposee cote serveur.
# Toute source absente de ce tableau est refusee : fichier constructeur,
# GDTF Share ou origine inconnue restent en import local chez l'utilisateur.
_SHAREABLE_SOURCES = {
    "perso":   {"license": "MyStrow-Community", "attribution": ""},
    "ofl":     {"license": "CC0-1.0",     "attribution": "Open Fixture Library - CC0 1.0"},
    "qlcplus": {"license": "Apache-2.0",  "attribution": "QLC+ Fixture Library - Apache 2.0"},
}

# Quota anti-dump : nombre maximum de fixtures proposees par compte et par jour.
# Ecarte le scenario d'extraction substantielle d'une base tierce, ou
# l'accumulation d'extractions non substantielles finit par recopier la source.
_DAILY_SUBMIT_QUOTA = 20

# Nombre maximum de fixtures dans une seule requete.
_MAX_ITEMS_PER_CALL = 20


def _fixture_fingerprint(fixture: dict) -> str:
    """
    Empreinte deterministe (fabricant + nom + structure des canaux).
    Doit rester identique a fixture_share.fixture_fingerprint cote application.
    """
    mfr  = str(fixture.get("manufacturer", "")).strip().lower()
    name = str(fixture.get("name", "")).strip().lower()
    profile = fixture.get("profile") or []
    if not profile:
        modes = fixture.get("modes") or []
        if modes and isinstance(modes[0], dict):
            profile = modes[0].get("profile") or []
    chans = "|".join(str(c) for c in profile)
    key = f"{mfr}::{name}::{chans}".encode("utf-8", "replace")
    return hashlib.sha1(key).hexdigest()[:32]


def _consume_submit_quota(db, uid: str, wanted: int) -> int:
    """
    Reserve *wanted* unites du quota journalier de l'utilisateur.
    Retourne le nombre d'unites reellement accordees (0 si le quota est epuise).

    Implemente avec un compteur par utilisateur dans une transaction plutot
    qu'un comptage de documents : pas d'index composite a creer, une seule
    lecture, et pas de course entre deux envois simultanes.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ref   = db.collection("fixture_quota").document(uid)

    @firestore.transactional
    def _txn(transaction):
        snap = ref.get(transaction=transaction)
        data = snap.to_dict() if snap.exists else {}
        used = int(data.get("count", 0) or 0) if data.get("day") == today else 0
        granted = max(0, min(wanted, _DAILY_SUBMIT_QUOTA - used))
        if granted:
            transaction.set(ref, {
                "day":       today,
                "count":     used + granted,
                "updatedAt": time.time(),
            }, merge=True)
        return granted

    return _txn(db.transaction())


def _refund_submit_quota(db, uid: str, amount: int) -> None:
    """
    Rend au compteur journalier les unites reservees mais non utilisees
    (doublons ecartes, entrees invalides). Sans cela, proposer 10 fois la meme
    fixture consommerait le quota de la journee sans rien deposer.
    """
    if amount <= 0:
        return
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ref   = db.collection("fixture_quota").document(uid)

    @firestore.transactional
    def _txn(transaction):
        snap = ref.get(transaction=transaction)
        data = snap.to_dict() if snap.exists else {}
        if data.get("day") != today:
            return
        used = int(data.get("count", 0) or 0)
        transaction.set(ref, {
            "day":       today,
            "count":     max(0, used - amount),
            "updatedAt": time.time(),
        }, merge=True)

    _txn(db.transaction())


@https_fn.on_request(max_instances=5, timeout_sec=120)
def fixture_submit(req: https_fn.Request) -> https_fn.Response:
    """
    Endpoint HTTPS : POST /fixture_submit

    Recoit des fixtures proposees par un utilisateur et les depose dans
    `fixture_submissions` avec le statut "pending". Rien n'est publie ici :
    seule la validation d'un administrateur ecrit dans `gdtf_fixtures`.

    Trois refus possibles, tous rejoues cote serveur car les controles de
    l'application cliente sont contournables :
      - provenance non redistribuable  -> 403
      - attestation non cochee         -> 400
      - quota journalier epuise        -> 429

    Body : {"items": [{"fingerprint": str, "fixture": {...}}],
            "source": str, "attestation": true}
    """
    _get_db()

    auth_header = req.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return https_fn.Response(
            json.dumps({"ok": False, "error": "Connectez-vous pour proposer une fixture."}),
            status=403, headers={"Content-Type": "application/json"})
    try:
        decoded = auth.verify_id_token(auth_header[len("Bearer "):])
        uid   = decoded.get("uid", "")
        email = decoded.get("email", "")
    except Exception as e:
        print(f"[fixture_submit] Token invalide : {e}")
        return https_fn.Response(
            json.dumps({"ok": False, "error": "Session expiree - reconnectez-vous."}),
            status=403, headers={"Content-Type": "application/json"})

    try:
        body = json.loads(req.get_data() or b"{}")
    except Exception as e:
        return https_fn.Response(
            json.dumps({"ok": False, "error": f"JSON invalide : {e}"}),
            status=400, headers={"Content-Type": "application/json"})

    items  = body.get("items") or []
    source = str(body.get("source", "")).strip()

    # Garde-fou 2 : attestation explicite du contributeur.
    if body.get("attestation") is not True:
        return https_fn.Response(
            json.dumps({"ok": False,
                        "error": "Attestation de droit de partage manquante."}),
            status=400, headers={"Content-Type": "application/json"})

    # Garde-fou 3 : filtrage par licence de la source declaree.
    policy = _SHAREABLE_SOURCES.get(source)
    if policy is None:
        return https_fn.Response(
            json.dumps({"ok": False,
                        "error": "Cette provenance n'est pas redistribuable : "
                                 "la fixture reste dans votre bibliotheque locale."}),
            status=403, headers={"Content-Type": "application/json"})

    if not isinstance(items, list) or not items:
        return https_fn.Response(
            json.dumps({"ok": False, "error": "Aucune fixture dans la requete"}),
            status=400, headers={"Content-Type": "application/json"})
    if len(items) > _MAX_ITEMS_PER_CALL:
        return https_fn.Response(
            json.dumps({"ok": False,
                        "error": f"Au plus {_MAX_ITEMS_PER_CALL} fixtures par envoi."}),
            status=400, headers={"Content-Type": "application/json"})

    try:
        db = _get_db()

        # Garde-fou 4 : quota journalier, reserve avant toute ecriture.
        granted = _consume_submit_quota(db, uid, len(items))
        if granted == 0:
            return https_fn.Response(
                json.dumps({"ok": False, "quota_left": 0,
                            "error": f"Quota atteint : {_DAILY_SUBMIT_QUOTA} fixtures "
                                     f"par jour. Reessayez demain."}),
                status=429, headers={"Content-Type": "application/json"})

        submitted = 0
        skipped   = 0
        errors    = []
        now       = time.time()

        for item in items[:granted]:
            fixture = (item or {}).get("fixture") or {}
            name    = str(fixture.get("name", "")).strip()
            if not name:
                errors.append("Fixture sans nom ignoree")
                skipped += 1
                continue

            fingerprint = str((item or {}).get("fingerprint", "")).strip()
            if not fingerprint:
                fingerprint = _fixture_fingerprint(fixture)

            ref  = db.collection("fixture_submissions").document(fingerprint)
            snap = ref.get()
            if snap.exists:
                existing = snap.to_dict() or {}
                # Deja en file d'attente, deja publiee, ou deja refusee : ne pas
                # ecraser la decision (ni le contributeur d'origine).
                if existing.get("status") in ("pending", "approved", "rejected"):
                    skipped += 1
                    continue

            ref.set({
                "status":          "pending",
                "fingerprint":     fingerprint,
                "name":            name,
                "manufacturer":    str(fixture.get("manufacturer", "")).strip(),
                "fixture_type":    fixture.get("fixture_type", "PAR LED"),
                "modes":           fixture.get("modes", []),
                "declared_source": source,
                "license":         policy["license"],
                "attribution":     policy["attribution"],
                "attestation":     True,
                "contributor_uid": uid,
                "contributed_by":  email,
                "created_at":      now,
                "fixture":         fixture,
            })
            submitted += 1

        # Rendre le quota non consomme (doublons ecartes, entrees invalides).
        if skipped:
            try:
                _refund_submit_quota(db, uid, skipped)
            except Exception as e:
                print(f"[fixture_submit] restitution quota impossible : {e}")

        # Fixtures laissees de cote faute de quota suffisant sur cet envoi.
        deferred = max(0, len(items) - granted)
        if deferred:
            errors.append(f"{deferred} fixture(s) non envoyee(s) : quota journalier atteint.")

        try:
            snap  = db.collection("fixture_quota").document(uid).get()
            data  = snap.to_dict() if snap.exists else {}
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            used  = int(data.get("count", 0) or 0) if data.get("day") == today else 0
            quota_left = max(0, _DAILY_SUBMIT_QUOTA - used)
        except Exception:
            quota_left = 0

        print(f"[fixture_submit] {email} : {submitted} en attente, {skipped} ignoree(s), "
              f"{deferred} differee(s)")
        return https_fn.Response(
            json.dumps({"ok": True, "submitted": submitted, "skipped": skipped,
                        "deferred": deferred, "quota_left": quota_left,
                        "errors": errors}),
            status=200, headers={"Content-Type": "application/json"})

    except Exception as exc:
        print(f"[fixture_submit] ERREUR: {exc}")
        return https_fn.Response(
            json.dumps({"ok": False, "error": str(exc)}),
            status=500, headers={"Content-Type": "application/json"})


# ===========================================================================
# CLOUD FUNCTION: controller_submit (profil de controleur MIDI -> moderation)
# ===========================================================================

# Quota journalier. Bien plus bas que celui des fixtures : un regisseur possede
# deux ou trois controleurs, pas vingt. Un compte qui en propose dix dans la
# journee n'alimente pas une bibliotheque, il la pollue.
_DAILY_CONTROLLER_QUOTA = 5

# Un profil 8x8 complet pese ~6 Ko. Au-dela de 64 Ko ce n'est plus un mapping.
_MAX_PROFILE_BYTES = 64 * 1024

_JSON = {"Content-Type": "application/json"}


def _controller_fingerprint(profile: dict) -> str:
    """
    Empreinte deterministe d'un MODELE de controleur : mots-cles de detection
    normalises + geometrie. Aveugle au contenu du mapping, pour que deux
    mappings differents du meme appareil entrent en collision.

    Doit rester identique a controller_share.controller_fingerprint cote app.
    """
    kws = sorted({
        str(k).strip().upper()
        for k in (profile.get("keywords") or [])
        if str(k).strip()
    })

    def _int(field):
        try:
            return int(profile.get(field) or 0)
        except (TypeError, ValueError):
            return 0

    geom = "{}x{}:{}:{}".format(
        _int("grid_rows"), _int("grid_cols"),
        _int("fader_count"), _int("effect_count"),
    )
    key = ("|".join(kws) + "::" + geom).encode("utf-8", "replace")
    return hashlib.sha1(key).hexdigest()[:32]


def _validate_controller_profile(data) -> tuple:
    """
    (ok, raison) - portage de controller_profile.validate_profile.

    Un profil accepte ici sera installe chez d'autres utilisateurs : un JSON
    malforme ne casserait pas l'installation mais la connexion du controleur,
    bien plus tard et sans rapport visible avec le fichier fautif.
    """
    if not isinstance(data, dict):
        return False, "le profil n'est pas un objet JSON"
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        return False, "champ « name » absent ou vide"
    if len(name) > 80:
        return False, "nom de profil trop long"
    keywords = data.get("keywords", [])
    if not isinstance(keywords, list) or not all(isinstance(k, str) for k in keywords):
        return False, "champ « keywords » invalide (liste de textes attendue)"
    if not keywords or not any(k.strip() for k in keywords):
        return False, "aucun mot-cle de detection : le controleur ne serait jamais reconnu"
    for section, field in (("pad_map", "note"), ("mute_map", "note"),
                           ("effect_map", "note"), ("fader_map", "cc")):
        entries = data.get(section, {})
        if not isinstance(entries, dict):
            return False, f"section « {section} » invalide"
        for key, entry in entries.items():
            if not isinstance(entry, dict) or not isinstance(entry.get(field), int):
                return False, f"section « {section} », entree « {key} » : « {field} » manquant"
            channel = entry.get("channel", 0)
            if not isinstance(channel, int) or not 0 <= channel <= 15:
                return False, f"section « {section} », entree « {key} » : canal hors 0-15"
    if not any(data.get(s) for s in ("pad_map", "mute_map", "effect_map", "fader_map")):
        return False, "profil vide : aucun pad, fader ni bouton mappe"
    return True, ""


def _consume_controller_quota(db, uid: str) -> bool:
    """Reserve une unite du quota journalier. False si le quota est epuise."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ref   = db.collection("controller_quota").document(uid)

    @firestore.transactional
    def _txn(transaction):
        snap = ref.get(transaction=transaction)
        data = snap.to_dict() if snap.exists else {}
        used = int(data.get("count", 0) or 0) if data.get("day") == today else 0
        if used >= _DAILY_CONTROLLER_QUOTA:
            return False
        transaction.set(ref, {
            "day":       today,
            "count":     used + 1,
            "updatedAt": time.time(),
        }, merge=True)
        return True

    return _txn(db.transaction())


def _refund_controller_quota(db, uid: str) -> None:
    """Rend l'unite reservee quand rien n'a ete depose (doublon)."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ref   = db.collection("controller_quota").document(uid)

    @firestore.transactional
    def _txn(transaction):
        snap = ref.get(transaction=transaction)
        data = snap.to_dict() if snap.exists else {}
        if data.get("day") != today:
            return
        used = int(data.get("count", 0) or 0)
        transaction.set(ref, {
            "day":       today,
            "count":     max(0, used - 1),
            "updatedAt": time.time(),
        }, merge=True)

    _txn(db.transaction())


@https_fn.on_request(max_instances=5, timeout_sec=60)
def controller_submit(req: https_fn.Request) -> https_fn.Response:
    """
    Endpoint HTTPS : POST /controller_submit

    Recoit un profil de controleur MIDI mappe par un utilisateur et le depose
    dans `controller_submissions` au statut "pending". Rien n'est publie ici :
    seule la validation d'un administrateur ecrit dans `controller_profiles`.

    Remplace l'ancien envoi par mailto:, qui tronquait le profil au-dela de
    ~2000 caracteres d'URL sous Windows.

    Body : {"fingerprint": str, "profile": {...}}
    Reponse : {"ok", "status": "pending"|"duplicate", "quota_left"}
    """
    _get_db()

    auth_header = req.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return https_fn.Response(
            json.dumps({"ok": False,
                        "error": "Connectez-vous pour partager un profil."}),
            status=403, headers=_JSON)
    try:
        decoded = auth.verify_id_token(auth_header[len("Bearer "):])
        uid   = decoded.get("uid", "")
        email = decoded.get("email", "")
    except Exception as e:
        print(f"[controller_submit] Token invalide : {e}")
        return https_fn.Response(
            json.dumps({"ok": False, "error": "Session expiree - reconnectez-vous."}),
            status=403, headers=_JSON)

    raw = req.get_data() or b"{}"
    if len(raw) > _MAX_PROFILE_BYTES * 2:
        return https_fn.Response(
            json.dumps({"ok": False, "error": "Profil trop volumineux."}),
            status=413, headers=_JSON)
    try:
        body = json.loads(raw)
    except Exception as e:
        return https_fn.Response(
            json.dumps({"ok": False, "error": f"JSON invalide : {e}"}),
            status=400, headers=_JSON)

    profile = body.get("profile") or {}
    ok, reason = _validate_controller_profile(profile)
    if not ok:
        return https_fn.Response(
            json.dumps({"ok": False, "error": f"Profil refuse : {reason}"}),
            status=400, headers=_JSON)

    profile_json = json.dumps(profile, ensure_ascii=False)
    if len(profile_json.encode("utf-8")) > _MAX_PROFILE_BYTES:
        return https_fn.Response(
            json.dumps({"ok": False, "error": "Profil trop volumineux."}),
            status=413, headers=_JSON)

    # L'empreinte est TOUJOURS recalculee : celle du client ne sert qu'a lui
    # permettre d'anticiper un doublon, elle ne decide pas de l'ID du document.
    fingerprint = _controller_fingerprint(profile)

    try:
        db = _get_db()

        if not _consume_controller_quota(db, uid):
            return https_fn.Response(
                json.dumps({"ok": False, "quota_left": 0,
                            "error": f"Quota atteint : {_DAILY_CONTROLLER_QUOTA} profils "
                                     f"par jour. Reessayez demain."}),
                status=429, headers=_JSON)

        ref  = db.collection("controller_submissions").document(fingerprint)
        snap = ref.get()
        if snap.exists and (snap.to_dict() or {}).get("status") in (
                "pending", "approved", "rejected"):
            # Ce modele est deja couvert : ne pas ecraser la decision prise, ni
            # le contributeur d'origine. Une entree canonique par modele.
            _refund_controller_quota(db, uid)
            print(f"[controller_submit] {email} : doublon {fingerprint}")
            return https_fn.Response(
                json.dumps({"ok": True, "status": "duplicate"}),
                status=200, headers=_JSON)

        ref.set({
            "status":          "pending",
            "fingerprint":     fingerprint,
            "name":            str(profile.get("name", "")).strip(),
            "keywords":        [str(k).strip() for k in profile.get("keywords", []) if str(k).strip()],
            "grid_rows":       int(profile.get("grid_rows") or 0),
            "grid_cols":       int(profile.get("grid_cols") or 0),
            "fader_count":     int(profile.get("fader_count") or 0),
            "effect_count":    int(profile.get("effect_count") or 0),
            "pad_count":       len(profile.get("pad_map") or {}),
            "profile_json":    profile_json,
            "contributor_uid": uid,
            "contributed_by":  email,
            "created_at":      time.time(),
        })
        print(f"[controller_submit] {email} : {profile.get('name')} en attente ({fingerprint})")

        try:
            snap_q = db.collection("controller_quota").document(uid).get()
            data_q = snap_q.to_dict() if snap_q.exists else {}
            today  = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            used   = int(data_q.get("count", 0) or 0) if data_q.get("day") == today else 0
            quota_left = max(0, _DAILY_CONTROLLER_QUOTA - used)
        except Exception:
            quota_left = 0

        return https_fn.Response(
            json.dumps({"ok": True, "status": "pending", "quota_left": quota_left}),
            status=200, headers=_JSON)

    except Exception as exc:
        print(f"[controller_submit] ERREUR: {exc}")
        return https_fn.Response(
            json.dumps({"ok": False, "error": str(exc)}),
            status=500, headers=_JSON)


# ===========================================================================
# ASSISTANT : demandes et erreurs remontées (avec l'accord de l'utilisateur)
# ===========================================================================

# L'app envoie par lots (toutes les ~5 min) : 40 lots par jour couvrent une
# journée de répétition, au-delà c'est une boucle ou un abus.
_DAILY_ASSISTANT_REPORTS = 40
_MAX_ASSISTANT_ITEMS     = 100
_MAX_ASSISTANT_BYTES     = 96 * 1024


def _clip(v, n: int) -> str:
    return str(v if v is not None else "")[:n]


def _clean_assistant_item(it) -> dict | None:
    """Garde seulement les champs attendus, tronqués : rien d'arbitraire en base."""
    if not isinstance(it, dict):
        return None
    kind = it.get("k")
    if kind not in ("req", "err"):
        return None
    out = {"k": kind, "ts": int(it.get("ts") or 0)}
    if kind == "req":
        out.update({
            "t":    _clip(it.get("t"), 500),
            "lang": _clip(it.get("lang"), 5),
            "src":  _clip(it.get("src"), 10),
            "did":  [_clip(a, 300) for a in (it.get("did") or [])][:12],
            "r":    [_clip(r, 400) for r in (it.get("r") or [])][:6],
        })
        if not out["t"].strip():
            return None
    else:
        out.update({"t": _clip(it.get("t"), 500), "err": _clip(it.get("err"), 4000)})
    return out


@https_fn.on_request(max_instances=5, timeout_sec=30)
def assistant_report(req: https_fn.Request) -> https_fn.Response:
    """
    Endpoint HTTPS : POST /assistant_report

    L'assistant intégré envoie, si l'utilisateur l'a accepté, ses demandes (ce
    qui a été dit, compris, répondu) et ses erreurs internes. Sert à corriger
    le vocabulaire et les bugs à partir des vraies phrases des clients.

    Body : {"items": [...], "app_version": str, "app_lang": str, "os": str}
    Réponse : {"ok": true, "n": nombre gardé}
    """
    _get_db()
    auth_header = req.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return https_fn.Response(json.dumps({"ok": False, "error": "auth"}),
                                 status=403, headers=_JSON)
    try:
        decoded = auth.verify_id_token(auth_header[len("Bearer "):])
        uid   = decoded.get("uid", "")
        email = decoded.get("email", "")
    except Exception as e:
        print(f"[assistant_report] Token invalide : {e}")
        return https_fn.Response(json.dumps({"ok": False, "error": "token"}),
                                 status=403, headers=_JSON)

    raw = req.get_data() or b"{}"
    if len(raw) > _MAX_ASSISTANT_BYTES:
        return https_fn.Response(json.dumps({"ok": False, "error": "trop gros"}),
                                 status=413, headers=_JSON)
    try:
        body = json.loads(raw)
    except Exception:
        return https_fn.Response(json.dumps({"ok": False, "error": "json"}),
                                 status=400, headers=_JSON)

    items = [c for c in (_clean_assistant_item(i) for i in
                         (body.get("items") or [])[:_MAX_ASSISTANT_ITEMS]) if c]
    if not items:
        return https_fn.Response(json.dumps({"ok": True, "n": 0}),
                                 status=200, headers=_JSON)
    try:
        db = _get_db()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        qref = db.collection("assistant_quota").document(uid)

        @firestore.transactional
        def _take(transaction):
            snap = qref.get(transaction=transaction)
            data = snap.to_dict() if snap.exists else {}
            used = int(data.get("count", 0) or 0) if data.get("day") == today else 0
            if used >= _DAILY_ASSISTANT_REPORTS:
                return False
            transaction.set(qref, {"day": today, "count": used + 1,
                                   "updatedAt": time.time()}, merge=True)
            return True

        if not _take(db.transaction()):
            return https_fn.Response(json.dumps({"ok": False, "error": "quota"}),
                                     status=429, headers=_JSON)

        db.collection("assistant_reports").add({
            "uid":         uid,
            "email":       email,
            "created_at":  time.time(),
            "app_version": _clip(body.get("app_version"), 20),
            "app_lang":    _clip(body.get("app_lang"), 5),
            "os":          _clip(body.get("os"), 40),
            "n_req":       sum(1 for i in items if i["k"] == "req"),
            "n_err":       sum(1 for i in items if i["k"] == "err"),
            "items":       items,
        })
        print(f"[assistant_report] {email} : {len(items)} élément(s)")
        return https_fn.Response(json.dumps({"ok": True, "n": len(items)}),
                                 status=200, headers=_JSON)
    except Exception as exc:
        print(f"[assistant_report] ERREUR: {exc}")
        return https_fn.Response(json.dumps({"ok": False, "error": str(exc)}),
                                 status=500, headers=_JSON)


# ===========================================================================
# STRIPE CLOUD FUNCTION ENTRY POINT
# ===========================================================================

def _claim_stripe_event(event_id: str, event_type: str) -> bool:
    """Réserve un événement Stripe. Retourne False si on l'a déjà traité.

    Stripe REJOUE un événement quand l'endpoint ne répond pas 200 assez vite,
    et `_on_checkout_completed` enchaîne compte Firebase + email SMTP + Brevo +
    trois appels Axonaut (dont un `GET /companies` qui rapatrie toute la base) :
    dépasser le délai n'a rien d'exceptionnel. Sans verrou, le rejeu refait
    TOUT - deux sociétés Axonaut et deux factures pour un seul encaissement.
    Constaté 4 fois entre mai et août 2026 : ANTHONY MACOINE (14/05), billoux
    (02/06), SCHMIT Amaury (20/06), martial bulard (24/08, rattrapé par un
    avoir).

    `create()` échoue si le document existe déjà, et cet échec est atomique
    côté Firestore : deux exécutions simultanées ne peuvent pas passer toutes
    les deux. Si Firestore est indisponible on laisse passer - un doublon se
    rattrape avec un avoir, un paiement jamais traité laisse un client sans
    licence.
    """
    try:
        _get_db().collection("stripe_events").document(event_id).create({
            "type":          event_type,
            "processed_utc": time.time(),
        })
        return True
    except Conflict:
        return False
    except Exception as e:
        print(f"[Webhook] Verrou anti-rejeu indisponible ({e}) - traitement poursuivi")
        return True


@https_fn.on_request(max_instances=10)
def stripe_webhook(req: https_fn.Request) -> https_fn.Response:
    """
    Endpoint HTTPS : POST /stripe_webhook
    URL à renseigner dans Stripe → Developers → Webhooks.
    """
    payload    = req.get_data()
    sig_header = req.headers.get("Stripe-Signature", "")

    if not _verify_stripe_signature(payload, sig_header):
        print("[Webhook] Signature invalide - requête rejetée")
        return https_fn.Response("Signature invalide", status=400)

    try:
        event = json.loads(payload)
    except Exception:
        return https_fn.Response("JSON invalide", status=400)

    event_type = event.get("type", "")
    data_obj   = event.get("data", {}).get("object", {})

    handler = _HANDLERS.get(event_type)
    if handler:
        # Verrou AVANT le handler : c'est le traitement lui-même qui n'est pas
        # rejouable (il crée société, facture et encaissement côté Axonaut).
        event_id = event.get("id", "")
        if event_id and not _claim_stripe_event(event_id, event_type):
            print(f"[Webhook] Événement {event_id} déjà traité - rejeu ignoré")
            return https_fn.Response("OK (rejeu ignore)", status=200)
        try:
            handler(data_obj)
        except Exception as exc:
            # Log complet pour Firebase Cloud Logging
            print(f"[Webhook] ERREUR handler '{event_type}' : {exc}")
            print(traceback.format_exc())
            # On retourne 200 quand même : Stripe ne doit pas re-tenter
            # en boucle sur des erreurs internes (données manquantes, etc.)
    else:
        print(f"[Webhook] Événement ignoré : {event_type}")

    return https_fn.Response("OK", status=200)


# ===========================================================================
# COMPTE CLIENT - create_portal_session & revoke_machine_web
# ===========================================================================

_CORS_HEADERS = {
    "Access-Control-Allow-Origin":  "https://mystrow.fr",
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
}


def _cors_preflight() -> https_fn.Response:
    return https_fn.Response("", status=204, headers=_CORS_HEADERS)


# Origines de l'app tablette (WebView Capacitor) : Android sert les pages en
# http://localhost (androidScheme « http »), iOS en capacitor://localhost.
# Seuls les endpoints que la tablette appelle les acceptent (oauth_login,
# send_reset_email) ; sans ça le navigateur de l'app bloquait la réponse.
_APP_ORIGINS = {"https://mystrow.fr", "http://localhost", "https://localhost",
                "capacitor://localhost"}


def _cors_app(req: https_fn.Request) -> dict:
    origin = req.headers.get("Origin", "")
    allow = origin if origin in _APP_ORIGINS else "https://mystrow.fr"
    return {**_CORS_HEADERS, "Access-Control-Allow-Origin": allow, "Vary": "Origin"}


def _verify_token(req: https_fn.Request) -> str | None:
    """Vérifie le Bearer token Firebase et retourne l'uid, ou None si invalide."""
    _ensure_init()
    ah = req.headers.get("Authorization", "")
    if not ah.startswith("Bearer "):
        return None
    try:
        decoded = auth.verify_id_token(ah[7:])
        return decoded["uid"]
    except Exception:
        return None


def _admin_emails() -> set:
    """Liste blanche d'emails admin (env ADMIN_EMAILS, séparés par des virgules)."""
    raw = os.environ.get("ADMIN_EMAILS", "")
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def _verify_admin(req: https_fn.Request) -> str | None:
    """Vérifie le Bearer token ET que l'email est dans ADMIN_EMAILS. Retourne l'email ou None."""
    _ensure_init()
    ah = req.headers.get("Authorization", "")
    if not ah.startswith("Bearer "):
        return None
    try:
        decoded = auth.verify_id_token(ah[7:])
    except Exception:
        return None
    email = (decoded.get("email") or "").lower()
    allow = _admin_emails()
    return email if (email and email in allow) else None


@https_fn.on_request()
def admin_cancel_subscription(req: https_fn.Request) -> https_fn.Response:
    """Annule un abonnement Stripe - RÉSERVÉ aux admins (ADMIN_EMAILS).
    POST - Authorization: Bearer <firebase_id_token> - Body: {"subscription_id": "sub_..."}
    Utilise la clé Stripe SERVEUR (compte MyStrow) : plus aucune clé Stripe dans l'app."""
    if req.method == "OPTIONS":
        return _cors_preflight()
    if not _verify_admin(req):
        return https_fn.Response(json.dumps({"error": "Accès réservé aux administrateurs"}),
                                 status=403, headers=_CORS_HEADERS)
    try:
        body = json.loads(req.data or b"{}")
    except Exception:
        body = {}
    sub_id = (body.get("subscription_id") or "").strip()
    if not sub_id:
        return https_fn.Response(json.dumps({"error": "subscription_id manquant"}),
                                 status=400, headers=_CORS_HEADERS)
    try:
        result = _stripe_post(f"/subscriptions/{sub_id}", {"cancel_at_period_end": "true"})
        return https_fn.Response(
            json.dumps({"ok": True, "cancel_at_period_end": bool(result.get("cancel_at_period_end"))}),
            status=200, headers={**_CORS_HEADERS, "Content-Type": "application/json"})
    except Exception as exc:
        print(f"[AdminCancel] Erreur Stripe : {exc}")
        return https_fn.Response(json.dumps({"error": "Erreur Stripe"}),
                                 status=500, headers=_CORS_HEADERS)


@https_fn.on_request()
def admin_boitier_retablir_abo(req: https_fn.Request) -> https_fn.Response:
    """« Retour boîtier » de admin_panel.py : rend à l'abonnement Stripe
    l'échéance qu'il avait avant l'activation (cf. _boitier_retablir_abo).
    RÉSERVÉ aux admins. POST {"uid": "..."} → {"ok": true}."""
    _H = {**_CORS_HEADERS, "Content-Type": "application/json"}
    if req.method == "OPTIONS":
        return _cors_preflight()
    if not _verify_admin(req):
        return https_fn.Response(json.dumps({"error": "Accès réservé aux administrateurs"}),
                                 status=403, headers=_H)
    try:
        uid = (json.loads(req.data or b"{}").get("uid") or "").strip()
    except Exception:
        uid = ""
    if not uid:
        return https_fn.Response(json.dumps({"error": "uid manquant"}),
                                 status=400, headers=_H)
    try:
        ref = _get_db().collection("licenses").document(uid)
        snap = ref.get()
        lic = (snap.to_dict() or {}) if snap.exists else {}
        _boitier_retablir_abo(lic)
        ref.set({f: firestore.DELETE_FIELD for f in _BOITIER_STRIPE_FIELDS},
                merge=True)
        return https_fn.Response(json.dumps({"ok": True}), status=200, headers=_H)
    except Exception as exc:
        print(f"[AdminRetablirAbo] {uid} : {exc}")
        return https_fn.Response(json.dumps({"error": f"Erreur Stripe : {exc}"}),
                                 status=500, headers=_H)


@https_fn.on_request()
def create_portal_session(req: https_fn.Request) -> https_fn.Response:
    """
    Crée une session Stripe Customer Portal pour l'utilisateur connecté.
    POST - Authorization: Bearer <firebase_id_token>
    Retourne : {"url": "https://billing.stripe.com/..."}
    """
    if req.method == "OPTIONS":
        return _cors_preflight()

    uid = _verify_token(req)
    if not uid:
        return https_fn.Response(
            json.dumps({"error": "Non autorisé"}), status=401, headers=_CORS_HEADERS
        )

    db = _get_db()
    doc = db.collection("licenses").document(uid).get()
    if not doc.exists:
        return https_fn.Response(
            json.dumps({"error": "Licence introuvable"}), status=404, headers=_CORS_HEADERS
        )

    customer_id = doc.to_dict().get("stripe_customer_id", "")
    if not customer_id:
        return https_fn.Response(
            json.dumps({"error": "Pas de compte Stripe associé"}), status=404, headers=_CORS_HEADERS
        )

    try:
        session = _stripe_post("/billing_portal/sessions", {
            "customer":   customer_id,
            "return_url": "https://mystrow.fr/compte",
        })
        return https_fn.Response(
            json.dumps({"url": session["url"]}),
            status=200,
            headers={**_CORS_HEADERS, "Content-Type": "application/json"},
        )
    except Exception as exc:
        print(f"[Portal] Erreur Stripe : {exc}")
        return https_fn.Response(
            json.dumps({"error": "Erreur Stripe"}), status=500, headers=_CORS_HEADERS
        )


@https_fn.on_request()
def revoke_machine_web(req: https_fn.Request) -> https_fn.Response:
    """
    Révoque une machine depuis l'espace client web.
    POST - Authorization: Bearer <firebase_id_token>
    Body JSON : {"machine_id": "..."}
    """
    if req.method == "OPTIONS":
        return _cors_preflight()

    uid = _verify_token(req)
    if not uid:
        return https_fn.Response(
            json.dumps({"error": "Non autorisé"}), status=401, headers=_CORS_HEADERS
        )

    try:
        body = req.get_json(silent=True) or {}
        machine_id = body.get("machine_id", "").strip()
        if not machine_id:
            return https_fn.Response(
                json.dumps({"error": "machine_id manquant"}), status=400, headers=_CORS_HEADERS
            )

        db = _get_db()
        ref = db.collection("licenses").document(uid)
        doc = ref.get()
        if not doc.exists:
            return https_fn.Response(
                json.dumps({"error": "Licence introuvable"}), status=404, headers=_CORS_HEADERS
            )

        machines = doc.to_dict().get("machines", [])
        new_machines = [m for m in machines if m.get("id") != machine_id]

        if len(new_machines) == len(machines):
            return https_fn.Response(
                json.dumps({"error": "Machine non trouvée"}), status=404, headers=_CORS_HEADERS
            )

        ref.update({"machines": new_machines})
        return https_fn.Response(
            json.dumps({"ok": True}),
            status=200,
            headers={**_CORS_HEADERS, "Content-Type": "application/json"},
        )
    except Exception as exc:
        print(f"[RevokeWeb] Erreur : {exc}")
        return https_fn.Response(
            json.dumps({"error": str(exc)}), status=500, headers=_CORS_HEADERS
        )


# ===========================================================================
# COMPTE CLIENT - update_billing_info (SIRET / TVA pour la facture électronique)
# ===========================================================================
#
# Pourquoi un champ SIRET et pas seulement la collecte TVA de Stripe : les
# micro-entrepreneurs en franchise (DJ, animateurs…) n'ont PAS de numéro de
# TVA, seulement un SIRET - et Stripe ne sait demander qu'un numéro de TVA.
# Or au 01/09/2027 le SIREN du client pro devient une mention obligatoire et
# c'est lui qui route la facture électronique.

_RECHERCHE_ENTREPRISES = "https://recherche-entreprises.api.gouv.fr/search"


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _siret_valid(siret: str) -> bool:
    """SIRET (14 chiffres) : clé de Luhn. Exception La Poste (SIREN 356000000),
    dont les établissements ont une somme des chiffres multiple de 5."""
    if len(siret) != 14 or not siret.isdigit():
        return False
    if siret.startswith("356000000"):
        return sum(int(c) for c in siret) % 5 == 0
    return _luhn_ok(siret)


def _lookup_entreprise(siret: str) -> dict | None:
    """Interroge l'annuaire public (sans clé) et renvoie la raison sociale et
    l'adresse de l'ÉTABLISSEMENT demandé - pas forcément le siège.
    None si introuvable ou annuaire injoignable."""
    url = f"{_RECHERCHE_ENTREPRISES}?q={siret}&page=1&per_page=1"
    try:
        with urllib.request.urlopen(url, timeout=8) as resp:
            data = json.loads(resp.read().decode())
    except Exception as e:
        print(f"[Billing] Annuaire injoignable : {e}")
        return None
    results = data.get("results") or []
    if not results or results[0].get("siren") != siret[:9]:
        return None
    r = results[0]
    etab = next((e for e in r.get("matching_etablissements") or []
                 if e.get("siret") == siret), None)
    if etab is None and (r.get("siege") or {}).get("siret") == siret:
        etab = r["siege"]
    if etab is None:
        return None
    cp, ville = etab.get("code_postal") or "", etab.get("libelle_commune") or ""
    adresse = etab.get("adresse") or ""
    # `adresse` = « RUE X 97180 SAINTE-ANNE » : la rue seule pour address_street
    rue = adresse
    suffix = f" {cp} {ville}".rstrip()
    if cp and rue.endswith(suffix):
        rue = rue[: -len(suffix)].strip()
    return {
        "siren":   r["siren"],
        "siret":   siret,
        "name":    r.get("nom_raison_sociale") or r.get("nom_complet") or "",
        "active":  etab.get("etat_administratif") == "A",
        "street":  rue,
        "zip":     cp,
        "city":    ville,
        "address": adresse,
    }


def _vat_normalize(vat: str) -> str:
    return "".join(ch for ch in (vat or "").upper() if ch.isalnum())


def _vat_format_ok(vat: str) -> bool:
    """Contrôle de forme minimal : 2 lettres pays + 2 à 13 caractères.
    Pour la France, la clé est vérifiée (FR + clé + SIREN)."""
    if len(vat) < 4 or not vat[:2].isalpha():
        return False
    if vat.startswith("FR"):
        siren = _siren_from_vat(vat)
        if not siren:
            return False
        key = vat[2:4]
        return (not key.isdigit()) or int(key) == (12 + 3 * (int(siren) % 97)) % 97
    return 2 <= len(vat) - 2 <= 13


def _axonaut_apply_billing(company_id: int, info: dict, vat: str) -> bool:
    """Pousse raison sociale, SIRET, adresse et TVA sur la fiche Axonaut, puis
    RELIT la fiche : Axonaut répond 200 même quand il ignore un champ."""
    payload: dict = {}
    if info.get("siret"):
        payload["siret"] = info["siret"]
        if info.get("name"):
            payload["name"] = info["name"]
        if info.get("street"):
            payload["address_street"] = info["street"]
        if info.get("zip"):
            payload["address_zip_code"] = info["zip"]
        if info.get("city"):
            payload["address_city"] = info["city"]
        payload["address_country"] = "FR"
    if vat:
        payload[AXONAUT_VAT_FIELD] = vat
    _axonaut("PATCH", f"/companies/{company_id}", payload)
    fresh = _axonaut("GET", f"/companies/{company_id}")
    if not isinstance(fresh, dict):
        return False
    ok = True
    if info.get("siret") and str(fresh.get("siret") or "").replace(" ", "") != info["siret"]:
        print(f"[Billing] ⚠️ SIRET non enregistré sur la société {company_id}")
        ok = False
    if vat and _vat_normalize(str(fresh.get(AXONAUT_VAT_FIELD) or "")) != vat:
        print(f"[Billing] ⚠️ TVA non enregistrée sur la société {company_id}")
        ok = False
    return ok


@https_fn.on_request()
def update_billing_info(req: https_fn.Request) -> https_fn.Response:
    """
    Enregistre le SIRET et/ou le n° de TVA d'un client pro (espace compte).
    POST - Authorization: Bearer <firebase_id_token>
    Body JSON : {"siret": "...", "vat_number": "...", "dry_run": bool}

    `dry_run` : vérifie le SIRET dans l'annuaire et renvoie la raison sociale
    SANS rien écrire - la page l'affiche pour que le client confirme avant.
    Sinon : Firestore (/licenses/{uid}) puis fiche Axonaut si elle existe déjà
    (axonaut_company_id). Sans fiche, la prochaine facture la créera avec le
    SIRET (_axonaut_get_or_create_company lit billing_siret).
    """
    _H = {**_CORS_HEADERS, "Content-Type": "application/json"}
    if req.method == "OPTIONS":
        return _cors_preflight()

    def _err(msg: str, status: int = 400):
        return https_fn.Response(json.dumps({"ok": False, "error": msg}),
                                 status=status, headers=_H)

    uid = _verify_token(req)
    if not uid:
        return _err("Session expirée, reconnectez-vous.", 401)

    body = req.get_json(silent=True) or {}
    siret = "".join(ch for ch in str(body.get("siret") or "") if ch.isdigit())
    vat = _vat_normalize(str(body.get("vat_number") or ""))
    dry_run = bool(body.get("dry_run"))

    if not siret and not vat:
        return _err("Renseignez votre SIRET (ou votre numéro de TVA si vous "
                    "êtes établi hors de France).")
    if siret and not _siret_valid(siret):
        return _err("Ce SIRET n'est pas valide : il doit compter 14 chiffres. "
                    "Vérifiez-le sur votre avis de situation INSEE ou votre Kbis.")
    if vat and not _vat_format_ok(vat):
        return _err("Ce numéro de TVA n'est pas valide (ex. : FR12345678901).")
    if siret and vat.startswith("FR") and _siren_from_vat(vat) != siret[:9]:
        return _err("Le numéro de TVA ne correspond pas au SIRET saisi.")

    info: dict = {}
    if siret:
        found = _lookup_entreprise(siret)
        if found is None:
            return _err("SIRET introuvable dans l'annuaire des entreprises. "
                        "Vérifiez le numéro, ou écrivez à nicolas@mystrow.fr.", 404)
        if not found["active"]:
            return _err("Cet établissement est fermé selon l'annuaire INSEE. "
                        "Indiquez le SIRET de votre établissement actuel.")
        info = found
    elif vat.startswith("FR"):
        return _err("Pour une entreprise française, indiquez votre SIRET.")

    if dry_run:
        return https_fn.Response(json.dumps({"ok": True, "company": info}),
                                 status=200, headers=_H)

    try:
        db = _get_db()
        ref = db.collection("licenses").document(uid)
        snap = ref.get()
        if not snap.exists:
            return _err("Licence introuvable", 404)
        lic = snap.to_dict() or {}

        update: dict = {"billing_updated_at": int(time.time())}
        if info:
            update.update({
                "billing_siret":        info["siret"],
                "siren":                info["siren"],
                "billing_company_name": info["name"],
                "billing_address":      info["address"],
                "billing_street":       info["street"],
                "billing_zip":          info["zip"],
                "billing_city":         info["city"],
            })
        if vat:
            update["vat_number"] = vat
            if not info and _siren_from_vat(vat):
                update["siren"] = _siren_from_vat(vat)
        ref.set(update, merge=True)

        company_id = lic.get("axonaut_company_id")
        axonaut = "pending"          # pas encore de fiche : créée à la prochaine facture
        if company_id:
            axonaut = "ok" if _axonaut_apply_billing(int(company_id), info, vat) else "error"
        print(f"[Billing] {uid} siret={info.get('siret', '')} vat={vat} axonaut={axonaut}")

        return https_fn.Response(
            json.dumps({"ok": True, "company": info, "axonaut": axonaut}),
            status=200, headers=_H,
        )
    except Exception as exc:
        print(f"[Billing] Erreur : {exc}")
        return _err("Enregistrement impossible, réessayez plus tard.", 500)


# ===========================================================================
# CLOUD FUNCTION: subscribe_newsletter
# ===========================================================================

_NL_CORS = {
    "Access-Control-Allow-Origin":  "https://mystrow.fr",
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
}


def _garder_en_attente(email: str, lang: str, motif: str) -> bool:
    """Filet de sécurité : conserve une inscription que Sender a refusée.

    Quand le compte Sender est en revue anti-spam, l'API rend 401 sur les
    abonnés. Sans ce filet, chaque personne qui s'inscrit pendant ce temps est
    perdue pour de bon : elle voit une erreur, ne recommence pas, et son adresse
    n'existe nulle part. Ici elle est ecrite dans Firestore, et on lui repond
    que tout va bien - ce qui est vrai de son point de vue, elle est inscrite.

    Les adresses en attente se rejouent ensuite avec :
        collection « newsletter_pending », champ `synced` a False.

    Rend True si l'adresse a bien ete conservee.
    """
    try:
        _get_db().collection("newsletter_pending").document(email).set({
            "email":   email,
            "lang":    lang,
            "motif":   motif,
            "synced":  False,
            "created": datetime.now(timezone.utc).isoformat(),
        })
        print(f"[subscribe_newsletter] {email} garde en attente ({motif})")
        return True
    except Exception as exc:
        print(f"[subscribe_newsletter] echec du filet Firestore: {exc}")
        return False


@https_fn.on_request(max_instances=5)
def subscribe_newsletter(req: https_fn.Request) -> https_fn.Response:
    """
    Endpoint HTTPS : POST /subscribe_newsletter
    Body: {"email": "user@example.com", "lang": "fr"}
    Abonne le contact au groupe newsletter de Sender.net.
    Secret : SENDER_API_TOKEN (firebase functions:secrets:set SENDER_API_TOKEN)

    Le jeton reste ICI, cote serveur : le site est statique, une cle posee
    dans son JavaScript serait lisible par n'importe quel visiteur.
    """
    if req.method == "OPTIONS":
        return https_fn.Response("", status=204, headers=_NL_CORS)

    if req.method != "POST":
        return https_fn.Response("Method not allowed", status=405, headers=_NL_CORS)

    try:
        body  = json.loads(req.get_data() or b"{}")
        email = (body.get("email") or "").strip().lower()
        lang  = (body.get("lang") or "fr").strip().lower()
        # Les CINQ langues de MyStrow, alignees sur i18n.py et sur les dossiers
        # du site (/de, /en, /es, /pt + la racine en francais).
        #
        # La liste s'arretait a ("fr", "en") : les 30 pages espagnoles,
        # allemandes et portugaises envoyaient bien leur langue, et elle etait
        # silencieusement ecrasee en « fr » ici. Tous ces inscrits etaient donc
        # enregistres comme francophones - invisible, puisque rien n'echoue.
        if lang not in ("fr", "en", "es", "de", "pt"):
            lang = "fr"
    except Exception:
        return https_fn.Response(
            json.dumps({"ok": False, "error": "JSON invalide"}),
            status=400, headers={"Content-Type": "application/json", **_NL_CORS},
        )

    if not email or "@" not in email or "." not in email.split("@")[-1]:
        return https_fn.Response(
            json.dumps({"ok": False, "error": "Adresse email invalide."}),
            status=400, headers={"Content-Type": "application/json", **_NL_CORS},
        )

    # ── Choix du prestataire ─────────────────────────────────────────────────
    # Brevo dès qu'il est configuré, Sender tant qu'il ne l'est pas. Cette
    # bascule automatique est ce qui rend le déploiement SANS ORDRE IMPOSÉ :
    # on peut livrer cette fonction avant d'avoir créé la liste Brevo sans que
    # la moindre inscription tombe dans le filet Firestore. Le jour où
    # BREVO_LIST_NEWSLETTER est renseigné, la bascule se fait toute seule.
    # À nettoyer - avec `_sender_token` et `SENDER_GROUP_NEWSLETTER` - une fois
    # les contacts historiques repris dans Brevo.
    brevo_token = _brevo_key()
    list_id     = _brevo_list_newsletter()
    sender_tok  = _sender_token()

    if brevo_token and list_id:
        fournisseur = "brevo"
        url = "https://api.brevo.com/v3/contacts"
        payload = json.dumps({
            "email":      email,
            "listIds":    [list_id],
            "attributes": {"LANG": lang.upper()},
            # Une adresse déjà connue est mise à jour et rattachée à la liste
            # au lieu de renvoyer une erreur « duplicate_parameter ». Se
            # réinscrire depuis une autre page du site est un geste normal, ce
            # n'est pas un échec à afficher au visiteur.
            "updateEnabled": True,
        }).encode()
        entetes = {"api-key": brevo_token}
    elif sender_tok:
        fournisseur = "sender"
        url = "https://api.sender.net/v2/subscribers"
        payload = json.dumps({
            "email":  email,
            "groups": [SENDER_GROUP_NEWSLETTER],
            "fields": {"lang": lang},
        }).encode()
        entetes = {"Authorization": "Bearer " + sender_tok}
    else:
        print("[subscribe_newsletter] aucun prestataire configuré")
        # Filet Firestore plutôt qu'une erreur sèche : une inscription perdue
        # ne se rattrape pas, le visiteur ne revient pas une deuxième fois.
        if _garder_en_attente(email, lang, "config-absente"):
            return https_fn.Response(
                json.dumps({"ok": True}),
                status=200, headers={"Content-Type": "application/json", **_NL_CORS},
            )
        return https_fn.Response(
            json.dumps({"ok": False, "error": "Service indisponible."}),
            status=503, headers={"Content-Type": "application/json", **_NL_CORS},
        )

    try:
        import ssl as _ssl
        req_brevo = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Accept":       "application/json",
                "Content-Type": "application/json",
                # Indispensable pour Sender : sans User-Agent explicite, son
                # pare-feu répond une page HTML « Access blocked » en 403, ce
                # qui se lit à tort comme un jeton invalide.
                "User-Agent":   "MyStrow-Site/1.0 (+https://mystrow.fr)",
                **entetes,
            },
            method="POST",
        )
        ctx = _ssl.create_default_context()
        with urllib.request.urlopen(req_brevo, timeout=8, context=ctx):
            pass

        print(f"[subscribe_newsletter] {email} ({lang}) ajouté à {fournisseur}")
        return https_fn.Response(
            json.dumps({"ok": True}),
            status=200, headers={"Content-Type": "application/json", **_NL_CORS},
        )

    except urllib.error.HTTPError as e:
        if e.code in (204, 201):
            return https_fn.Response(
                json.dumps({"ok": True}),
                status=200, headers={"Content-Type": "application/json", **_NL_CORS},
            )
        print(f"[subscribe_newsletter] {fournisseur} error {e.code}: {e.read().decode()[:500]}")
        if _garder_en_attente(email, lang, f"{fournisseur}-{e.code}"):
            return https_fn.Response(
                json.dumps({"ok": True}),
                status=200, headers={"Content-Type": "application/json", **_NL_CORS},
            )
        return https_fn.Response(
            json.dumps({"ok": False, "error": "Erreur lors de l'abonnement."}),
            status=502, headers={"Content-Type": "application/json", **_NL_CORS},
        )
    except Exception as exc:
        print(f"[subscribe_newsletter] Exception: {exc}")
        if _garder_en_attente(email, lang, "exception"):
            return https_fn.Response(
                json.dumps({"ok": True}),
                status=200, headers={"Content-Type": "application/json", **_NL_CORS},
            )
        return https_fn.Response(
            json.dumps({"ok": False, "error": "Erreur serveur."}),
            status=500, headers={"Content-Type": "application/json", **_NL_CORS},
        )


# ===========================================================================
# DOWNLOAD REDIRECT - compteur de téléchargements
# ===========================================================================

_DOWNLOAD_URLS = {
    "win":       "https://github.com/nprieto-ext/MAESTRO/releases/latest/download/MyStrow_Setup.exe",
    "mac":       "https://github.com/nprieto-ext/MAESTRO/releases/latest/download/MyStrow_arm64.dmg",
    "mac_intel": "https://github.com/nprieto-ext/MAESTRO/releases/latest/download/MyStrow_intel.dmg",
}

_DL_CORS = {"Access-Control-Allow-Origin": "*"}


@https_fn.on_request(max_instances=10)
def download_redirect(req: https_fn.Request) -> https_fn.Response:
    """Redirige vers le téléchargement GitHub et logue date/heure/lieu dans Firestore."""
    platform = req.args.get("p", "win")
    redirect_url = _DOWNLOAD_URLS.get(platform, _DOWNLOAD_URLS["win"])

    # IP réelle (derrière proxy/CDN)
    ip = (req.headers.get("X-Forwarded-For", "") or "").split(",")[0].strip()
    if not ip:
        ip = getattr(req, "remote_addr", None) or "unknown"

    # Géolocalisation via ip-api.com (gratuit, sans clé)
    geo: dict = {}
    try:
        geo_url = f"http://ip-api.com/json/{ip}?fields=status,country,countryCode,city,regionName&lang=fr"
        geo_req = urllib.request.Request(geo_url, headers={"User-Agent": "MyStrow/1.0"})
        with urllib.request.urlopen(geo_req, timeout=3) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") == "success":
                geo = data
    except Exception as e:
        print(f"[download_redirect] géoloc échouée pour {ip}: {e}")

    # Log dans Firestore
    try:
        _get_db().collection("downloads").add({
            "ts":          datetime.now(timezone.utc),
            "platform":    platform,
            "ip":          ip,
            "country":     geo.get("country", "?"),
            "countryCode": geo.get("countryCode", "?"),
            "city":        geo.get("city", "?"),
            "region":      geo.get("regionName", "?"),
        })
    except Exception as e:
        print(f"[download_redirect] Firestore write error: {e}")

    return https_fn.Response("", status=302, headers={"Location": redirect_url, **_DL_CORS})


# ---------------------------------------------------------------------------
# GA4 - visites du site par jour (réservé aux admins)
# ---------------------------------------------------------------------------

_GA4_PROPERTY_ID  = "530160506"
_GA4_ADMIN_EMAILS = {"nicop421@gmail.com"}
_GA4_CORS = {
    "Access-Control-Allow-Origin":  "*",
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization, Content-Type",
}


def _ga4_is_admin(req) -> bool:
    """Vérifie le jeton Firebase de l'appelant et qu'il fait partie des admins."""
    authz = req.headers.get("Authorization", "") or ""
    if not authz.startswith("Bearer "):
        return False
    token = authz.split(" ", 1)[1].strip()
    try:
        _ensure_init()
        decoded = auth.verify_id_token(token)
    except Exception as e:
        print(f"[ga4_visits] jeton invalide : {e}")
        return False
    return (decoded.get("email") or "").lower() in _GA4_ADMIN_EMAILS


@https_fn.on_request(max_instances=3)
def ga4_visits(req: https_fn.Request) -> https_fn.Response:
    """Visites du site par jour via l'API GA4 Data. Réservé aux admins.
    Query params : days (défaut 90), metric (sessions|activeUsers, défaut sessions)."""
    if req.method == "OPTIONS":
        return https_fn.Response("", status=204, headers=_GA4_CORS)

    if not _ga4_is_admin(req):
        return https_fn.Response(
            json.dumps({"error": "unauthorized"}),
            status=401, headers={"Content-Type": "application/json", **_GA4_CORS})

    try:
        days = int(req.args.get("days", "90"))
    except (TypeError, ValueError):
        days = 90
    days = max(1, min(days, 365))
    metric = req.args.get("metric", "sessions")
    if metric not in ("sessions", "activeUsers", "totalUsers", "screenPageViews"):
        metric = "sessions"

    try:
        from google.analytics.data_v1beta import BetaAnalyticsDataClient
        from google.analytics.data_v1beta.types import (
            DateRange, Dimension, Metric, RunReportRequest,
        )
        client = BetaAnalyticsDataClient()
        request = RunReportRequest(
            property=f"properties/{_GA4_PROPERTY_ID}",
            dimensions=[Dimension(name="date")],
            metrics=[Metric(name=metric)],
            date_ranges=[DateRange(start_date=f"{days}daysAgo", end_date="today")],
        )
        resp = client.run_report(request)
        out = []
        for row in resp.rows:
            d = row.dimension_values[0].value  # "YYYYMMDD"
            try:
                v = int(row.metric_values[0].value or 0)
            except (TypeError, ValueError):
                v = 0
            if len(d) == 8 and d.isdigit():
                out.append({"date": f"{d[:4]}-{d[4:6]}-{d[6:8]}", "visits": v})
        out.sort(key=lambda r: r["date"])
        return https_fn.Response(
            json.dumps(out),
            status=200, headers={"Content-Type": "application/json", **_GA4_CORS})
    except Exception as e:
        print(f"[ga4_visits] erreur : {e}")
        return https_fn.Response(
            json.dumps({"error": str(e)}),
            status=500, headers={"Content-Type": "application/json", **_GA4_CORS})


# ---------------------------------------------------------------------------
# Vues publiques des tutoriels (page /blog du site) : GA4 12 mois + YouTube
# ---------------------------------------------------------------------------
# Public en lecture seule : ne renvoie QUE les compteurs des chemins / vidéos
# demandés. Cache Firestore 6 h (doc cache/tuto_views) pour ne pas solliciter
# GA4 ni YouTube à chaque visite de la page.

_TUTO_CACHE_TTL = 6 * 3600
_TUTO_CORS = {
    "Access-Control-Allow-Origin":  "*",
    "Access-Control-Allow-Methods": "GET, OPTIONS",
}


def _tuto_norm_path(p: str) -> str:
    p = (p or "").split("?", 1)[0].split("#", 1)[0].strip().lower()
    p = p.strip("/")
    if p.endswith(".html"):
        p = p[:-5]
    return p


_TUTO_LANGS = ("en", "de", "es", "pt", "it")


def _tuto_all_langs(pages: dict, p: str) -> int:
    """Vues d'une page additionnées sur toutes ses versions linguistiques."""
    slug = p.split("/", 1)[1] if p.split("/", 1)[0] in _TUTO_LANGS and "/" in p else p
    return int(pages.get(slug, 0)) + sum(int(pages.get(f"{l}/{slug}", 0)) for l in _TUTO_LANGS)


def _tuto_ga4_views() -> dict:
    """{chemin normalisé: vues} sur les 365 derniers jours (screenPageViews)."""
    from google.analytics.data_v1beta import BetaAnalyticsDataClient
    from google.analytics.data_v1beta.types import (
        DateRange, Dimension, Metric, RunReportRequest,
    )
    client = BetaAnalyticsDataClient()
    resp = client.run_report(RunReportRequest(
        property=f"properties/{_GA4_PROPERTY_ID}",
        dimensions=[Dimension(name="pagePath")],
        metrics=[Metric(name="screenPageViews")],
        date_ranges=[DateRange(start_date="2020-01-01", end_date="today")],  # depuis toujours
        limit=5000,
    ))
    out = {}
    for row in resp.rows:
        k = _tuto_norm_path(row.dimension_values[0].value)
        if not k:
            continue
        try:
            v = int(row.metric_values[0].value or 0)
        except (TypeError, ValueError):
            v = 0
        out[k] = out.get(k, 0) + v
    return out


def _tuto_youtube_views(ids: list) -> dict:
    """{id vidéo: vues}. Clé YOUTUBE_API_KEY si définie, sinon le compte de
    service de la fonction (API « YouTube Data API v3 » activée sur le projet)."""
    if not ids:
        return {}
    params = {"part": "statistics", "id": ",".join(ids[:50])}
    headers = {}
    key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    if key:
        params["key"] = key
    else:
        import google.auth
        import google.auth.transport.requests
        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/youtube.readonly"])
        creds.refresh(google.auth.transport.requests.Request())
        headers["Authorization"] = f"Bearer {creds.token}"
    url = "https://www.googleapis.com/youtube/v3/videos?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=10) as r:
        data = json.loads(r.read().decode("utf-8"))
    out = {}
    for it in data.get("items", []):
        try:
            out[it["id"]] = int(it.get("statistics", {}).get("viewCount", 0))
        except (TypeError, ValueError, KeyError):
            pass
    return out


@https_fn.on_request(max_instances=3)
def tuto_views(req: https_fn.Request) -> https_fn.Response:
    """GET ?paths=slug1,slug2&yt=id1,id2 → {"pages": {slug: vues}, "youtube": {id: vues}}."""
    if req.method == "OPTIONS":
        return https_fn.Response("", status=204, headers=_TUTO_CORS)

    paths = [_tuto_norm_path(p) for p in (req.args.get("paths", "") or "").split(",")]
    paths = [p for p in paths if p and re.fullmatch(r"[a-z0-9/_-]{1,120}", p)][:100]
    yt = [i.strip() for i in (req.args.get("yt", "") or "").split(",")]
    yt = [i for i in yt if re.fullmatch(r"[A-Za-z0-9_-]{11}", i)][:50]

    ref = _get_db().collection("cache").document("tuto_views")
    now = time.time()
    cache = {}
    try:
        snap = ref.get()
        cache = (snap.to_dict() or {}) if snap.exists else {}
    except Exception as e:
        print(f"[tuto_views] lecture cache : {e}")

    pages = cache.get("pages") or {}
    if (not pages or cache.get("pages_v") != 2
            or now - float(cache.get("pages_ts", 0)) > _TUTO_CACHE_TTL):
        try:
            pages = _tuto_ga4_views()
            cache["pages"], cache["pages_ts"], cache["pages_v"] = pages, now, 2
            cache["_dirty"] = True
        except Exception as e:
            print(f"[tuto_views] GA4 : {e}")

    ytc = cache.get("youtube") or {}
    stale = [i for i in yt if i not in ytc
             or now - float(cache.get("youtube_ts", 0)) > _TUTO_CACHE_TTL]
    if stale:
        try:
            ytc.update(_tuto_youtube_views(sorted(set(yt))))
            cache["youtube"], cache["youtube_ts"] = ytc, now
            cache["_dirty"] = True
        except Exception as e:
            print(f"[tuto_views] YouTube : {e}")

    if cache.pop("_dirty", False):
        try:
            ref.set(cache)
        except Exception as e:
            print(f"[tuto_views] écriture cache : {e}")

    body = {
        # Toutes langues additionnées : /slug + /en/slug + /de/slug… (les articles
        # gardent le même slug dans chaque langue).
        "pages":   {p: _tuto_all_langs(pages, p) for p in paths},
        "youtube": {i: int(ytc[i]) for i in yt if i in ytc},
        "periode": "depuis toujours, toutes langues",
    }
    return https_fn.Response(
        json.dumps(body), status=200,
        headers={"Content-Type": "application/json",
                 "Cache-Control": "public, max-age=1800", **_TUTO_CORS})


# Liens de paiement Stripe → offre. Même table que STRIPE_OFFRES dans
# mystrow_site/cookie-consent.js : à compléter des deux côtés à chaque nouveau lien.
_STRIPE_OFFRES = {
    "08g03": "pro_mensuel", "08g05": "pro_annuel", "08g09": "lifetime",
    "08g0a": "pack_2m", "08g0b": "pack_1a", "08g0c": "pack_vie", "08g0d": "boitier",
}


def _stripe_offre(url: str) -> str:
    m = re.search(r"buy\.stripe\.com/[A-Za-z0-9]*?(08g[0-9a-z]{2})(?:[?#]|$)", url or "")
    return _STRIPE_OFFRES.get(m.group(1), "autre") if m else "autre"


def _ga4_shop_report(run) -> dict:
    """Bloc « Shop » de ga4_insights : audience des pages boutique (toutes langues),
    interactions sur ces pages, clics de paiement par offre, clics Amazon.
    Les clics de paiement sont reclassés depuis link_url, donc valables aussi pour
    l'historique (avant le 26/10/2026 le paramètre `plan` disait « pro » à tort)."""
    from google.analytics.data_v1beta.types import Filter, FilterExpression

    def _f(field, value, match="EXACT"):
        return FilterExpression(filter=Filter(field_name=field, string_filter=Filter.StringFilter(
            value=value, match_type=getattr(Filter.StringFilter.MatchType, match))))

    shop_pages = _f("pagePath", "shop", "CONTAINS")

    audience = {"visiteurs": 0, "vues": 0}
    r = run([], ["activeUsers", "screenPageViews"], dimension_filter=shop_pages)
    if r.rows:
        audience["visiteurs"] = int(r.rows[0].metric_values[0].value or 0)
        audience["vues"]      = int(r.rows[0].metric_values[1].value or 0)

    # Événements déclenchés sur les pages boutique (select_item, gallery_open, faq_open…)
    events = {}
    for row in run(["eventName"], ["eventCount", "totalUsers"], dimension_filter=shop_pages).rows:
        events[row.dimension_values[0].value] = {
            "nb": int(row.metric_values[0].value or 0),
            "visiteurs": int(row.metric_values[1].value or 0),
        }

    # Clics de paiement par offre (tout le site, reclassés depuis l'URL du lien)
    checkout = {}
    for row in run(["linkUrl"], ["eventCount"],
                   dimension_filter=_f("eventName", "begin_checkout")).rows:
        offre = _stripe_offre(row.dimension_values[0].value)
        checkout[offre] = checkout.get(offre, 0) + int(row.metric_values[0].value or 0)

    # Offres choisies dans le sélecteur du Pack (select_item, depuis le 26/10/2026)
    selection = {}
    try:
        for row in run(["itemId"], ["itemListClickEvents"]).rows:
            n = int(row.metric_values[0].value or 0)
            if n:
                selection[row.dimension_values[0].value] = n
    except Exception as e:
        print(f"[ga4_insights] sélection : {e}")

    amazon = {}
    for row in run(["linkUrl"], ["eventCount"], order="eventCount", limit=20,
                   dimension_filter=_f("eventName", "amazon_click")).rows:
        amazon[row.dimension_values[0].value] = int(row.metric_values[0].value or 0)

    return {"audience": audience, "events": events, "checkout_par_offre": checkout,
            "selection": selection, "amazon": amazon}


@https_fn.on_request(max_instances=3)
def ga4_insights(req: https_fn.Request) -> https_fn.Response:
    """Comportement des visiteurs (GA4) : pages les plus vues, sources de trafic,
    tunnel de conversion. Réservé aux admins. Query param : days (défaut 90)."""
    if req.method == "OPTIONS":
        return https_fn.Response("", status=204, headers=_GA4_CORS)

    if not _ga4_is_admin(req):
        return https_fn.Response(
            json.dumps({"error": "unauthorized"}),
            status=401, headers={"Content-Type": "application/json", **_GA4_CORS})

    try:
        days = int(req.args.get("days", "90"))
    except (TypeError, ValueError):
        days = 90
    days = max(1, min(days, 365))

    try:
        from google.analytics.data_v1beta import BetaAnalyticsDataClient
        from google.analytics.data_v1beta.types import (
            DateRange, Dimension, Metric, RunReportRequest, OrderBy,
        )
        client = BetaAnalyticsDataClient()
        dr   = DateRange(start_date=f"{days}daysAgo", end_date="today")
        prop = f"properties/{_GA4_PROPERTY_ID}"

        def _run(dims, mets, order=None, limit=None, dimension_filter=None):
            kw = dict(
                property=prop, date_ranges=[dr],
                dimensions=[Dimension(name=d) for d in dims],
                metrics=[Metric(name=m) for m in mets],
            )
            if dimension_filter is not None:
                kw["dimension_filter"] = dimension_filter
            if order:
                kw["order_bys"] = [OrderBy(
                    metric=OrderBy.MetricOrderBy(metric_name=order), desc=True)]
            if limit:
                kw["limit"] = limit
            return client.run_report(RunReportRequest(**kw))

        # Pages les plus vues
        top_pages = []
        for row in _run(["pagePath"], ["screenPageViews", "activeUsers"],
                        order="screenPageViews", limit=15).rows:
            top_pages.append({
                "page":  row.dimension_values[0].value,
                "views": int(row.metric_values[0].value or 0),
                "users": int(row.metric_values[1].value or 0),
            })

        # Sources de trafic
        sources = []
        for row in _run(["sessionDefaultChannelGroup"], ["sessions"],
                        order="sessions", limit=10).rows:
            sources.append({
                "channel":  row.dimension_values[0].value,
                "sessions": int(row.metric_values[0].value or 0),
            })

        # Événements (pour le tunnel)
        events = {}
        for row in _run(["eventName"], ["eventCount"]).rows:
            events[row.dimension_values[0].value] = int(row.metric_values[0].value or 0)

        # Totaux
        totals = {"sessions": 0, "activeUsers": 0}
        tr = _run([], ["sessions", "activeUsers"])
        if tr.rows:
            totals["sessions"]    = int(tr.rows[0].metric_values[0].value or 0)
            totals["activeUsers"] = int(tr.rows[0].metric_values[1].value or 0)

        funnel = {
            "visiteurs":      totals["activeUsers"],
            "sessions":       totals["sessions"],
            "download_click": events.get("download_click", 0),
            "begin_checkout": events.get("begin_checkout", 0),
            "contact_click":  events.get("contact_click", 0),
        }

        try:
            shop = _ga4_shop_report(_run)
        except Exception as e:
            print(f"[ga4_insights] bloc shop : {e}")
            shop = {"error": str(e)}

        return https_fn.Response(
            json.dumps({"top_pages": top_pages, "sources": sources, "funnel": funnel,
                        "shop": shop}),
            status=200, headers={"Content-Type": "application/json", **_GA4_CORS})
    except Exception as e:
        print(f"[ga4_insights] erreur : {e}")
        return https_fn.Response(
            json.dumps({"error": str(e)}),
            status=500, headers={"Content-Type": "application/json", **_GA4_CORS})


# ===========================================================================
# ACTIVATION BOÎTIER USB-DMX - mystrow.fr/activate
# ===========================================================================
#
# Deux secrets, deux endroits, et il faut les deux :
#   - le CODE est sur l'étiquette collée au dos de la carte, dans la boîte ;
#   - le NUMÉRO DE SÉRIE est sur l'autocollant sous le boîtier.
# Une carte photographiée dans un déballage filmé ne suffit donc pas, et un
# numéro de série lu sur un boîtier en vitrine non plus.
#
# Le code n'est jamais déduit du numéro de série : les deux listes sont tirées
# au sort séparément (tools/generate_activation_codes.py) et poussées ici.

_ACT_ALPHABET  = "023456789ABCDEFGHJKMNPQRSTVWXYZ"   # sans 1 I L O U
_ACT_BODY_LEN  = 11                                   # + 1 caractère de contrôle
_ACT_MAX_TRIES = 8                                    # tentatives par IP...
_ACT_WINDOW    = 900                                  # ...par quart d'heure


def _act_check_char(body: str) -> str:
    """Même calcul que le générateur : somme pondérée des positions, mod 31."""
    total = sum((i + 1) * _ACT_ALPHABET.index(c) for i, c in enumerate(body))
    return _ACT_ALPHABET[total % len(_ACT_ALPHABET)]


def _act_normalize_code(raw: str) -> str:
    """Saisie humaine -> code canonique.

    Tirets, espaces et minuscules sont sans importance. Un O tapé est
    forcément un 0 mal lu : aucun code n'en contient.
    """
    up = (raw or "").strip().upper().replace("O", "0")
    return "".join(c for c in up if c in _ACT_ALPHABET)


def _act_code_wellformed(code: str) -> bool:
    """Contrôle hors-ligne : longueur, alphabet, caractère de contrôle.

    Écarte les fautes de frappe sans consulter la base - donc sans qu'une
    erreur de saisie consomme une tentative de la limite de débit.
    """
    return (len(code) == _ACT_BODY_LEN + 1
            and all(c in _ACT_ALPHABET for c in code)
            and code[-1] == _act_check_char(code[:-1]))


# Boîtier maison (MS-DMY-XXXX-XXXX) : numéro GRAVÉ sous le boîtier, sans carte
# ni code. Le numéro seul active la licence, UNE fois (cf. activate_code) :
# 8 caractères tirés au sort sur 33 symboles, la limite de débit rend le
# balayage illusoire. Ni I, ni O, ni 0 (Numeros_de_Serie_MyStrow_DMY_30ex.xlsx).
_DMY_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def _act_normalize_serial(raw: str) -> str:
    """'0001 b9er', 'msdmx0001b9er', 'MS-DMX-0001-B9ER' -> 'MS-DMX-0001-B9ER'.
    'msdmy9jqfy7zy' -> 'MS-DMY-9JQF-Y7ZY' (le préfixe est obligatoire)."""
    up = "".join(c for c in (raw or "").upper() if c.isalnum())
    if up.startswith("MSDMY"):
        up = up[5:]
        if len(up) != 8 or not all(c in _DMY_ALPHABET for c in up):
            return ""
        return f"MS-DMY-{up[:4]}-{up[4:]}"
    if up.startswith("MSDMX"):
        up = up[5:]
    if len(up) != 8 or not up[:4].isdigit() or not up[4:].isalnum():
        return ""
    return f"MS-DMX-{up[:4]}-{up[4:]}"


def _act_throttle_ok(ip: str) -> bool:
    """Limite de débit par IP.

    En cas de panne Firestore on laisse passer : bloquer une activation
    légitime coûte plus cher qu'un essai de trop.
    """
    if not ip:
        return True
    key = hashlib.sha256(ip.encode()).hexdigest()[:32]
    ref = _get_db().collection("activation_throttle").document(key)
    now = time.time()
    try:
        doc   = ref.get()
        data  = (doc.to_dict() or {}) if doc.exists else {}
        start = float(data.get("start", 0) or 0)
        count = int(data.get("count", 0) or 0)
        if now - start > _ACT_WINDOW:
            ref.set({"start": now, "count": 1})
            return True
        if count >= _ACT_MAX_TRIES:
            return False
        ref.set({"start": start, "count": count + 1})
        return True
    except Exception as e:
        print(f"[activate] limite de débit indisponible : {e}")
        return True


# Boîte qui change de mains. Le couple n° de série + code n'existe que dans la
# boîte : quelqu'un qui arrive avec les deux, sur un autre compte, a la boîte
# en main. Cas type : retour Amazon remis en vente par le FBA, où la boîte
# repart vers un nouvel acheteur avec la carte déjà utilisée. La licence suit
# alors la boîte, et l'ancien détenteur perd la sienne.
#
# Un seul transfert par code : celui qui a renvoyé la boîte connaît toujours
# les deux secrets, il ne doit pas pouvoir la reprendre au nouvel acheteur.
# Au-delà, c'est le support qui tranche.
_ACT_MAX_TRANSFERS = 1


def _stripe_period_end(sub_id: str) -> float:
    """Fin de la période payée d'un abonnement encore vivant (0 sinon).

    Depuis l'API Stripe 2025-03-31, `current_period_end` a quitté la racine
    de l'abonnement pour ses lignes : on lit les deux."""
    try:
        sub = _stripe_get(f"/subscriptions/{sub_id}")
    except Exception as e:
        print(f"[boitier] abonnement {sub_id} illisible : {e}")
        return -1.0     # inconnu : l'appelant ne doit rien couper
    if sub.get("status") not in ("active", "trialing", "past_due"):
        return 0.0
    ends = [sub.get("current_period_end")]
    ends += [it.get("current_period_end")
             for it in ((sub.get("items") or {}).get("data") or [])]
    ends = [float(e) for e in ends if e]
    return max(ends) if ends else -1.0


# Stripe refuse un essai de plus de 730 jours : marge d'un jour.
_STRIPE_TRIAL_MAX_S = 729 * 86400


def _boitier_suspendre_abo(lic_data: dict, until: float) -> dict:
    """Abonné Stripe qui active un boîtier : plus aucun prélèvement avant la
    fin de l'année offerte. Sans ça, il paierait son abonnement pour rien
    pendant 12 mois (la facture ne raccourcit pas la licence, mais ne
    l'allonge plus non plus : cf. _boitier_floor).

    On repousse la prochaine échéance (`trial_end`) plutôt que de suspendre
    la collecte (`pause_collection`) : avec une pause, le cycle continue de
    tourner et la reprise d'un annuel tomberait des mois après la fin de
    l'année offerte, licence coupée entre-temps. Ici le 1er prélèvement tombe
    PILE à la fin de l'année boîtier, et son invoice.paid prolonge la licence.

    → champs à poser sur la licence ({} si rien n'a été touché)."""
    sub_id = lic_data.get("stripe_subscription_id") or ""
    if not sub_id or lic_data.get("plan_type") == "lifetime":
        return {}
    sub = _stripe_get(f"/subscriptions/{sub_id}")
    if sub.get("status") not in ("active", "trialing"):
        return {}
    if sub.get("cancel_at_period_end") or sub.get("cancel_at"):
        return {}       # déjà résilié : il n'y a plus rien à prélever
    ends = [sub.get("current_period_end"), sub.get("trial_end")]
    ends += [it.get("current_period_end")
             for it in ((sub.get("items") or {}).get("data") or [])]
    prev_end = max([float(e) for e in ends if e] or [0.0])

    now = time.time()
    target = int(min(until, now + _STRIPE_TRIAL_MAX_S))
    if target <= prev_end + 3600:
        return {}       # l'échéance actuelle couvre déjà l'année offerte
    _stripe_post(f"/subscriptions/{sub_id}",
                 {"trial_end": str(target), "proration_behavior": "none"})
    print(f"[boitier] abonnement {sub_id} : prochain prélèvement repoussé du "
          f"{_fmt_date(prev_end)} au {_fmt_date(target)}")
    return {"boitier_stripe_sub":      sub_id,
            "boitier_stripe_prev_end": prev_end,
            "boitier_stripe_until":    float(target)}


def _boitier_retablir_abo(lic: dict) -> None:
    """Boîtier repris (retour, revente) : l'abonnement retrouve l'échéance
    qu'il avait avant l'activation - ou prélève tout de suite si elle est
    passée. Lève une exception si Stripe refuse : l'appelant décide."""
    sub_id = lic.get("boitier_stripe_sub") or ""
    if not sub_id or sub_id != (lic.get("stripe_subscription_id") or ""):
        return          # abonnement résilié ou remplacé depuis : rien à rendre
    sub = _stripe_get(f"/subscriptions/{sub_id}")
    if sub.get("status") != "trialing":
        return
    prev_end = float(lic.get("boitier_stripe_prev_end") or 0)
    target = str(int(prev_end)) if prev_end > time.time() + 3600 else "now"
    _stripe_post(f"/subscriptions/{sub_id}",
                 {"trial_end": target, "proration_behavior": "none"})
    print(f"[boitier] abonnement {sub_id} rétabli (échéance : {target})")


_BOITIER_STRIPE_FIELDS = ("boitier_stripe_sub", "boitier_stripe_prev_end",
                          "boitier_stripe_until")


def _boitier_reprendre(uid: str, serial: str, new_email: str, mail: bool = True) -> bool:
    """Retire à `uid` la licence apportée par le boîtier `serial`.

    Même résultat que le bouton « Retour boîtier » d'admin_panel.py : la
    licence revient exactement à son état d'avant l'activation, grâce aux
    champs `boitier_prev_*`. Deux garde-fous en plus, faute d'un humain pour
    juger :
      - un abonné Stripe garde au moins la période qu'il a payée ;
      - une licence à vie n'est pas touchée.
    Renvoie False si la licence ne porte plus ce boîtier (déjà reprise, ou
    remplacée par un autre boîtier) : rien à faire.
    """
    ref  = _get_db().collection("licenses").document(uid)
    snap = ref.get()
    lic  = (snap.to_dict() or {}) if snap.exists else {}
    if lic.get("boitier_serial") != serial:
        return False

    now       = time.time()
    email     = lic.get("email", "")
    plan_type = lic.get("boitier_prev_plan_type") or lic.get("plan_type", "")
    sub_id    = lic.get("stripe_subscription_id", "")
    lang      = lic.get("lang") or "fr"

    if lic.get("plan_type") == "lifetime":
        new_exp  = float(lic.get("expiry_utc", 0) or 0)
        new_plan = lic.get("plan", "license")
        plan_type = "lifetime"
    else:
        if "boitier_prev_expiry_utc" in lic:
            new_exp = float(lic.get("boitier_prev_expiry_utc") or 0)
        else:
            # Activation antérieure au suivi de l'état précédent.
            months  = int(lic.get("boitier_months") or 12)
            new_exp = float(lic.get("expiry_utc", 0) or 0) - int(months * 30.5) * 86400
        if sub_id:
            # Sans ça, la période « payée » lue ci-dessous serait la fin de
            # l'année offerte (trial_end) : l'ancien détenteur la garderait.
            try:
                _boitier_retablir_abo(lic)
            except Exception as e:
                print(f"[boitier] ⚠ abonnement {sub_id} NON rétabli : {e}")
            paid = _stripe_period_end(sub_id)
            if paid < 0:
                # Stripe muet : on ne coupe pas un abonné sur un doute, sa
                # prochaine facture recalera l'échéance.
                paid = float(lic.get("expiry_utc", 0) or 0)
            new_exp = max(new_exp, paid)
        new_plan = (lic.get("boitier_prev_plan") or "license") if new_exp > now else "expired"
        if new_plan == "expired":
            new_exp = max(new_exp, 0.0)

    update = {
        "expiry_utc":            new_exp,
        "plan":                  new_plan,
        "boitier_repris_utc":    now,
        "boitier_repris_serial": serial,
        "boitier_repris_par":    new_email,
    }
    if plan_type:
        update["plan_type"] = plan_type
    for f in ("boitier_until_utc", "boitier_months", "boitier_serial",
              "boitier_code", "boitier_utc", "boitier_prev_expiry_utc",
              "boitier_prev_plan", "boitier_prev_plan_type", "boitier_usb_id",
              "boitier_relances", "boitier_relances_until",
              *_BOITIER_STRIPE_FIELDS):
        update[f] = firestore.DELETE_FIELD
    ref.update(update)

    print(f"[boitier] {serial} repris à {email or uid} "
          f"(nouveau détenteur {new_email}) - {new_plan}, {_fmt_date(new_exp)}")

    try:
        _brevo_sync_client(email, uid, plan_type, new_exp, lang, sub_id)
    except Exception as e:
        print(f"[boitier] Brevo : {e}")
    try:
        if email and mail:
            _email_boitier_transfere(email, serial, new_exp, new_plan, lang)
    except Exception as e:
        print(f"[boitier] email de transfert non parti pour {email} : {e}")
    return True


def _email_boitier_transfere(email: str, serial: str, expiry_ts: float,
                             plan: str, lang: str = "fr") -> None:
    date = _fmt_date(expiry_ts, lang)
    if lang == "en":
        subject = "MyStrow - Your interface license has been transferred"
        reste = (f"Your license remains active until <b>{date}</b>."
                 if plan != "expired" else
                 "Your account no longer has an active license.")
        content = f"""
<h2>Your interface license has been transferred</h2>
<p>The license included with the MyStrow USB-DMX interface <b>{serial}</b> has
just been activated on another account, using the serial number and the code
from the card in the box.</p>
<p>This usually means the interface was returned or resold. The license
follows the interface, so it has been removed from your account.</p>
<div class="box">{reste}</div>
<p>If you still have this interface and did not give it away, reply to this
email: we will sort it out.</p>
"""
    else:
        subject = "MyStrow - La licence de votre boîtier a été transférée"
        reste = (f"Votre licence reste active jusqu'au <b>{date}</b>."
                 if plan != "expired" else
                 "Votre compte n'a plus de licence active.")
        content = f"""
<h2>La licence de votre boîtier a été transférée</h2>
<p>La licence livrée avec le boîtier USB-DMX MyStrow <b>{serial}</b> vient
d'être activée sur un autre compte, avec le numéro de série et le code de la
carte fournie dans la boîte.</p>
<p>C'est en général le signe que le boîtier a été retourné ou revendu. La
licence suit le boîtier : elle a donc été retirée de votre compte.</p>
<div class="box">{reste}</div>
<p>Si vous avez toujours ce boîtier et ne l'avez cédé à personne, répondez à
ce mail : nous réglerons la situation.</p>
"""
    _send_email(email, subject, content, lang=lang)


@https_fn.on_request(max_instances=5)
def activate_code(req: https_fn.Request) -> https_fn.Response:
    """Active la licence d'un code carte + un numéro de série (MS-DMX), ou
    d'un numéro de série seul (boîtier maison MS-DMY, gravé, sans carte).

    La durée est portée par le code (`months` : 12 pour le lot B1, 2 pour
    l'offre Amazon à 99 €) ou, pour un MS-DMY, par le document du boîtier
    (posé par tools/push_boitier_serials.py --months) ; jamais supposée ici.

    MS-DMY : une seule activation par boîtier, PAS de transfert automatique -
    le numéro est lisible sur le boîtier, le premier venu ne doit pas pouvoir
    reprendre la licence à son détenteur. Après un « Retour boîtier » à
    l'admin (activated_uid vidé), le boîtier revendu s'active de nouveau."""
    _H = {**_CORS_HEADERS, "Content-Type": "application/json"}

    if req.method == "OPTIONS":
        return _cors_preflight()
    if req.method != "POST":
        return https_fn.Response("Method not allowed", status=405,
                                 headers=_CORS_HEADERS)

    def _ko(code: str, message: str, status: int = 400) -> https_fn.Response:
        return https_fn.Response(
            json.dumps({"ok": False, "error": code, "message": message}),
            status=status, headers=_H)

    ip = (req.headers.get("X-Forwarded-For", "") or "").split(",")[0].strip()
    if not _act_throttle_ok(ip):
        return _ko("throttled",
                   "Trop de tentatives. Réessayez dans un quart d'heure.", 429)

    try:
        body = json.loads(req.get_data() or b"{}")
    except Exception:
        return _ko("bad_json", "Requête invalide.")

    email  = (body.get("email") or "").strip().lower()
    code   = _act_normalize_code(body.get("code"))
    serial = _act_normalize_serial(body.get("serial"))
    lang   = _detect_lang(locales=[body.get("lang") or ""])

    if "@" not in email or "." not in email.rsplit("@", 1)[-1]:
        return _ko("bad_email", "Cette adresse email n'est pas valide.")
    if not serial:
        return _ko("bad_serial", "Ce numéro de série est incorrect. Il est "
                                 "sous le boîtier et commence par MS-DMX "
                                 "ou MS-DMY.")
    is_dmy = serial.startswith("MS-DMY-")
    if is_dmy:
        code = ""       # boîtier maison : pas de carte, pas de code
    elif not _act_code_wellformed(code):
        return _ko("bad_code", "Ce code d'activation est incorrect. "
                               "Vérifiez la saisie sur votre carte.")

    try:
        db = _get_db()

        ser_ref  = db.collection("boitiers").document(serial)
        ser_snap = ser_ref.get()
        if not ser_snap.exists:
            return _ko("unknown_serial",
                       "Ce numéro de série ne correspond à aucun boîtier "
                       "MyStrow.", 404)
        ser_data = ser_snap.to_dict() or {}
        # Numéro gravé du lot DMY1, retiré le 29/10/2026 : ces boîtiers sont
        # réinitialisés avec un numéro créé par tools/initialiser_boitier.py et
        # s'activent seuls dans l'app (boitier_detect). Laisser le numéro gravé
        # actif donnerait deux licences par boîtier.
        if ser_data.get("retired"):
            return _ko("serial_auto",
                       "Ce boîtier s'active automatiquement : branchez-le et "
                       "ouvrez MyStrow, l'application vous proposera "
                       "d'activer votre licence." if lang == "fr" else
                       "This interface activates automatically: plug it in "
                       "and open MyStrow, the app will offer to activate "
                       "your license.", 409)
        # Détenteur actuel du boîtier ("" après un retour saisi à l'admin).
        holder = ser_data.get("activated_uid") or ""

        try:
            known_uid = auth.get_user_by_email(email).uid
        except auth.UserNotFoundError:
            known_uid = None

        code_ref, code_data = None, {}
        transfer_from = ""
        if is_dmy:
            if holder:
                if known_uid and holder == known_uid:
                    return _ko("already_yours",
                               "Ce boîtier est déjà activé sur ce compte : "
                               "votre licence est en place, rien à refaire.", 409)
                return _ko("serial_used",
                           "Ce boîtier est déjà activé sur un autre compte. "
                           "Contactez-nous avec son numéro de série : nous "
                           "activerons votre licence.", 409)
        else:
            code_ref  = db.collection("activation_codes").document(code)
            code_snap = code_ref.get()
            if not code_snap.exists:
                return _ko("unknown_code", "Ce code d'activation n'existe pas.", 404)
            code_data = code_snap.to_dict() or {}

        # Code déjà utilisé AVEC CE BOÎTIER, par un autre compte : la boîte a
        # changé de mains (cf. _ACT_MAX_TRANSFERS), la licence la suit.
        prev_by = code_data.get("used_by") or ""
        if is_dmy:
            pass
        elif (code_data.get("status") == "used"
                and code_data.get("used_serial") == serial and prev_by):
            if known_uid == prev_by:
                return _ko("already_yours",
                           "Ce boîtier est déjà activé sur ce compte : votre "
                           "licence est en place, rien à refaire.", 409)
            if int(code_data.get("transfers") or 0) >= _ACT_MAX_TRANSFERS:
                return _ko("code_used",
                           "Ce code a déjà été utilisé. Contactez-nous avec "
                           "le numéro de série de votre boîtier : nous "
                           "activerons votre licence.", 409)
            transfer_from = prev_by
        elif code_data.get("status") != "unused":
            quand = (f" le {_fmt_date(float(code_data['used_utc']), lang)}"
                     if code_data.get("used_utc") else "")
            return _ko("code_used",
                       f"Ce code a déjà été utilisé{quand}. "
                       "Si ce n'est pas vous, contactez-nous.", 409)

        # Licence à vie déjà en place : on refuse AVANT de consommer le code,
        # sinon le client perdrait son année pour rien.
        if known_uid:
            lic = db.collection("licenses").document(known_uid).get()
            if lic.exists and (lic.to_dict() or {}).get("plan_type") == "lifetime":
                return _ko("already_lifetime",
                           "Ce compte dispose déjà d'une licence à vie. "
                           "Votre code n'a pas été consommé - gardez-le.", 409)

        # Interface vendue seule (MyStrowFan, offre « sans licence ») : le
        # boîtier est connu mais n'apporte aucun mois. Sans ce garde, le
        # « or 12 » ci-dessous offrirait un an.
        if is_dmy and "months" in ser_data and not int(ser_data.get("months") or 0):
            return _ko("no_license",
                       "Ce boîtier est vendu sans licence : il fonctionne avec "
                       "un abonnement MyStrow (mystrow.fr/tarifs)." if lang == "fr" else
                       "This interface comes without a license: it works with "
                       "a MyStrow subscription (mystrow.fr/en/#pricing).", 409)

        # Consommation atomique : deux envois simultanés du même code ne
        # peuvent pas donner deux licences.
        months = int((ser_data if is_dmy else code_data).get("months") or 12)
        now    = time.time()

        # Ce qu'il faut remettre si la suite échoue : le code neuf redevient
        # neuf, le code transféré retrouve son ancien détenteur, le boîtier
        # maison redevient libre.
        if is_dmy:
            rollback = {"activated_uid": "", "activated_email": "",
                        "activated_utc": 0}
        elif transfer_from:
            rollback = {k: code_data.get(k, "") for k in
                        ("used_email", "used_utc", "used_ip", "used_by")}
            rollback["transfers"] = int(code_data.get("transfers") or 0)
        else:
            rollback = {"status": "unused", "used_email": "", "used_serial": "",
                        "used_utc": 0, "used_ip": ""}

        @firestore.transactional
        def _claim_dmy(tx) -> bool:
            # Réserve le boîtier maison : deux activations simultanées du même
            # numéro ne peuvent pas donner deux licences. L'uid réel remplace
            # la réservation une fois le compte créé.
            cur = ser_ref.get(transaction=tx).to_dict() or {}
            if cur.get("activated_uid"):
                return False
            tx.update(ser_ref, {"activated_uid":   "pending:" + email,
                                "activated_email": email,
                                "activated_utc":   now})
            return True

        @firestore.transactional
        def _consume(tx) -> bool:
            snap = code_ref.get(transaction=tx)
            cur  = snap.to_dict() or {}
            if transfer_from:
                # Deux nouveaux acheteurs simultanés : un seul transfert passe.
                if (cur.get("status") != "used"
                        or cur.get("used_by") != transfer_from
                        or int(cur.get("transfers") or 0) >= _ACT_MAX_TRANSFERS):
                    return False
                tx.update(code_ref, {
                    "used_email": email,
                    "used_utc":   now,
                    "used_ip":    ip,
                    "transfers":  int(cur.get("transfers") or 0) + 1,
                })
                return True
            if cur.get("status") != "unused":
                return False
            tx.update(code_ref, {
                "status":      "used",
                "used_email":  email,
                "used_serial": serial,
                "used_utc":    now,
                "used_ip":     ip,
            })
            return True

        if is_dmy:
            if not _claim_dmy(db.transaction()):
                return _ko("serial_used", "Ce boîtier vient d'être activé.", 409)
        elif not _consume(db.transaction()):
            return _ko("code_used", "Ce code vient d'être utilisé.", 409)

        try:
            temp_pwd    = _generate_password()
            uid, is_new = _get_or_create_user(email, temp_pwd)

            lic_ref  = db.collection("licenses").document(uid)
            lic_doc  = lic_ref.get()
            lic_data = (lic_doc.to_dict() or {}) if lic_doc.exists else {}
            current  = float(lic_data.get("expiry_utc", 0) or 0)

            # On PROLONGE, on ne remplace pas : un client déjà abonné qui
            # active son boîtier gagne 12 mois par-dessus son échéance.
            expiry = max(current, now) + int(months * 30.5) * 86400

            # Un abonné Stripe garde son plan (et son renouvellement auto) :
            # écrire "annual" par-dessus un "monthly" mentirait à la fenêtre
            # de licence de l'app. Sans abonnement, le plan devient annuel.
            plan_type = lic_data.get("plan_type") or "annual"
            _set_license(uid, email, plan_type, expiry, lang=lang)
            # L'etat d'AVANT est conserve pour qu'un retour produit (Amazon,
            # retractation) puisse etre annule exactement, et non reconstitue
            # a la louche : un client deja abonne doit retrouver son echeance
            # au jour pres, pas une soustraction de 12 mois.
            lic_ref.set({
                "boitier_until_utc":       expiry,
                "boitier_months":          months,
                "boitier_serial":          serial,
                "boitier_code":            code,
                "boitier_utc":             now,
                "boitier_prev_expiry_utc": current,
                "boitier_prev_plan":       lic_data.get("plan", ""),
                "boitier_prev_plan_type":  lic_data.get("plan_type", ""),
                # Identité USB du boîtier : l'app lève la limite de jours
                # hors-ligne quand CE boîtier est branché (license_manager).
                "boitier_usb_id": (ser_data.get("usb_id") or "") if is_dmy else "",
            }, merge=True)

            if code_ref is not None:
                code_upd = {"used_by": uid}
                if transfer_from:
                    code_upd["transfer_history"] = firestore.ArrayUnion([{
                        "from_uid":   transfer_from,
                        "from_email": code_data.get("used_email", ""),
                        "utc":        now,
                    }])
                code_ref.update(code_upd)
            ser_ref.set({
                "activated_uid":   uid,
                "activated_email": email,
                "activated_utc":   now,
                "activation_code": code,
            }, merge=True)
        except Exception:
            # Le code (ou le boîtier maison) est déjà marqué consommé : on le
            # rend, sinon un incident côté Firebase brûle définitivement la
            # carte - ou le boîtier - d'un client.
            try:
                (ser_ref if is_dmy else code_ref).update(rollback)
            except Exception:
                print(f"[activate] IMPOSSIBLE de rendre {code or serial}")
            raise

        # Le nouveau détenteur a sa licence : on la retire à l'ancien. Un
        # boîtier re-carté (code neuf sur un boîtier déjà activé ailleurs)
        # change de mains lui aussi. Après coup, et sans faire échouer
        # l'activation : un échec ici laisse deux licences, pas zéro.
        for old_uid in {transfer_from, holder} - {"", uid}:
            try:
                _boitier_reprendre(old_uid, serial, email)
            except Exception as e:
                traceback.print_exc()
                print(f"[activate] ⚠ REPRISE ÉCHOUÉE {serial} chez {old_uid} : {e}")

        # Abonné Stripe : pas de prélèvement pendant l'année offerte. Après
        # coup : un Stripe en panne ne doit pas faire échouer l'activation.
        stripe_until = 0.0
        try:
            pause = _boitier_suspendre_abo(lic_data, expiry)
            if pause:
                lic_ref.set(pause, merge=True)
                stripe_until = pause["boitier_stripe_until"]
        except Exception as e:
            traceback.print_exc()
            print(f"[activate] ⚠ ABONNEMENT NON SUSPENDU pour {email} "
                  f"({lic_data.get('stripe_subscription_id')}) : {e}")

        # À partir d'ici la licence est acquise : un email ou un Brevo en
        # panne ne doit plus faire échouer l'activation.
        try:
            if is_new:
                lic_ref.set({"password": temp_pwd}, merge=True)
                _email_welcome(email, temp_pwd, expiry, "annual", lang,
                               plan_label=_boitier_label(months, lang))
            else:
                _email_renewal(email, expiry, lang)
        except Exception as e:
            print(f"[activate] email non parti pour {email} : {e}")
        try:
            _brevo_sync_client(email, uid, plan_type, expiry, lang, "")
        except Exception as e:
            print(f"[activate] Brevo : {e}")

        print(f"[activate] {email} - {serial} - code {code or '(boîtier maison)'} - "
              f"expire {_fmt_date(expiry)}"
              + (f" - TRANSFERT depuis {code_data.get('used_email', '?')}"
                 if transfer_from else ""))

        return https_fn.Response(json.dumps({
            "ok":           True,
            "email":        email,
            "is_new":       is_new,
            "expiry":       expiry,
            "expiry_label": _fmt_date(expiry, lang),
            "billing_resumes_label": (_fmt_date(stripe_until, lang)
                                      if stripe_until else ""),
        }), status=200, headers=_H)

    except Exception as e:
        traceback.print_exc()
        print(f"[activate] erreur : {e}")
        return _ko("server", "Une erreur est survenue. Votre code n'a pas été "
                             "consommé, réessayez dans un instant.", 500)


# Identifiant USB d'un boîtier maison : les 12 chiffres hexadécimaux que le
# firmware publie comme numéro de série USB (usb_desc.c, dérivé de l'UID de la
# puce, gravé en usine). Associé au numéro gravé par tools/initialiser_boitier.py.
_USB_ID_RE = re.compile(r"^[0-9A-F]{12}$")


@https_fn.on_request(max_instances=5)
def boitier_detect(req: https_fn.Request) -> https_fn.Response:
    """L'app a vu un boîtier MyStrow branché : à qui est-il, que contient-il ?

    POST - Body : {"usb_id": "E3FC85C0BDF0"}
           Authorization: Bearer <id_token> FACULTATIF (sans lui, le statut
           ne peut pas distinguer « à vous » de « à un autre »).

    Réponse : {"ok": true, "known": false} pour un identifiant inconnu (puce
    WCH d'un autre fabricant, boîtier pas encore appairé), sinon
    {"ok": true, "known": true, "status": ..., "months": N[, "serial": ...]}
    avec status :
      - "free"     : jamais activé - l'app propose l'activation ;
      - "yours"    : déjà activé sur le compte du jeton ;
      - "other"    : activé ailleurs - le numéro n'est PAS renvoyé ;
      - "lifetime" : libre, mais le compte du jeton est à vie : rien à offrir.

    Seule l'IDENTITÉ vient du boîtier ; l'offre (durée) est lue ici, dans
    /boitiers. Un périphérique USB peut déclarer n'importe quoi : l'app ne
    doit jamais croire un boîtier sur parole.

    L'activation elle-même passe par `activate_code` avec le numéro renvoyé :
    même chemin, mêmes garde-fous que la page /activate.
    """
    _H = {**_CORS_HEADERS, "Content-Type": "application/json"}

    if req.method == "OPTIONS":
        return _cors_preflight()
    if req.method != "POST":
        return https_fn.Response("Method not allowed", status=405,
                                 headers=_CORS_HEADERS)

    def _rep(payload: dict, status: int = 200) -> https_fn.Response:
        return https_fn.Response(json.dumps(payload), status=status, headers=_H)

    try:
        body = json.loads(req.get_data() or b"{}")
    except Exception:
        return _rep({"ok": False, "error": "bad_json"}, 400)
    usb_id = "".join(c for c in str(body.get("usb_id") or "").upper()
                     if c.isalnum())
    if not _USB_ID_RE.match(usb_id):
        return _rep({"ok": False, "error": "bad_usb_id"}, 400)

    # Même limite que /activate : 48 bits ne se balaient pas à 8 essais par
    # quart d'heure.
    ip = (req.headers.get("X-Forwarded-For", "") or "").split(",")[0].strip()
    if not _act_throttle_ok(ip):
        return _rep({"ok": False, "error": "throttled"}, 429)

    uid = ""
    ah = req.headers.get("Authorization", "")
    if ah.startswith("Bearer "):
        try:
            uid = auth.verify_id_token(ah[7:])["uid"]
        except Exception:
            uid = ""        # jeton périmé : on répond quand même, sans compte

    try:
        db = _get_db()
        found = (db.collection("boitiers")
                 .where("usb_id", "==", usb_id).limit(1).get())
        if not found:
            return _rep({"ok": True, "known": False})
        data   = found[0].to_dict() or {}
        serial = data.get("serial") or found[0].id
        months = int(data.get("months") or 0)
        holder = data.get("activated_uid") or ""

        if holder:
            status = "yours" if uid and holder == uid else "other"
        else:
            status = "free"
            if uid:
                lic = db.collection("licenses").document(uid).get()
                if lic.exists and (lic.to_dict() or {}).get("plan_type") == "lifetime":
                    status = "lifetime"

        # « Dans la nature » : la seule trace d'une interface vendue sans
        # licence (elle ne s'active jamais). Première vue figée, dernière vue
        # rafraîchie au plus une fois par jour pour ne pas écrire à chaque scan.
        now = time.time()
        if now - float(data.get("seen_last_utc") or 0) > 86400:
            vu = {"seen_last_utc": now,
                  "seen_count": firestore.Increment(1)}
            if not data.get("seen_first_utc"):
                vu["seen_first_utc"] = now
            try:
                found[0].reference.set(vu, merge=True)
            except Exception as e:
                print(f"[boitier_detect] suivi non écrit : {e}")

        out = {"ok": True, "known": True, "status": status, "months": months}
        if status != "other":
            out["serial"] = serial
        print(f"[boitier_detect] {usb_id} → {serial} {status}"
              + (f" (uid {uid[:8]})" if uid else ""))
        return _rep(out)
    except Exception as e:
        traceback.print_exc()
        print(f"[boitier_detect] erreur : {e}")
        return _rep({"ok": False, "error": "server"}, 500)


# ===========================================================================
# MYSTROWFAN - enregistrement des boîtiers depuis le poste de conditionnement
# ===========================================================================
#
# MyStrowFan.exe tourne chez la personne qui prépare les colis : il ne doit
# PAS porter le compte de service (accès total à la base). Il passe ici, avec
# une clé de poste. Une clé ne sait faire que trois choses : lire l'état d'un
# boîtier par son identifiant USB, en enregistrer un nouveau (numéro créé ici,
# offre 0 / 2 / 12 mois), et ajouter un événement à son historique.
#
# Clés : `postes_boitiers/{sha256(clé)}` {nom, actif, created_utc}. La clé en
# clair n'est stockée nulle part côté serveur ; tools/creer_poste_boitiers.py
# la crée et l'affiche une fois. Révoquer = `actif: false`.
#
# Risque assumé : une clé valide permet de créer des boîtiers à 12 mois, donc
# des licences. D'où le plafond quotidien et le nom du poste dans l'historique.

_FAN_OFFRES = (0, 2, 12)
_FAN_MAX_PAR_JOUR = 300


def _fan_poste(key: str):
    """(référence, données) du poste actif portant cette clé, sinon (None, {})."""
    key = (key or "").strip()
    if len(key) < 24:
        return None, {}
    h = hashlib.sha256(key.encode()).hexdigest()
    ref = _get_db().collection("postes_boitiers").document(h)
    snap = ref.get()
    data = (snap.to_dict() or {}) if snap.exists else {}
    if not data.get("actif"):
        return None, {}
    return ref, data


def _fan_vue(serial: str, data: dict) -> dict:
    """Ce que le poste a le droit de voir d'un boîtier (jamais le client)."""
    return {"known": True, "serial": serial,
            "months": int(data.get("months") or 0),
            "batch": data.get("batch", ""),
            "firmware": data.get("firmware", ""),
            "flashed_utc": float(data.get("flashed_utc") or 0),
            "initialized_utc": float(data.get("initialized_utc") or 0),
            "activated": bool(data.get("activated_uid")),
            "seen": bool(data.get("seen_first_utc"))}


@https_fn.on_request(max_instances=3)
def boitier_enregistrer(req: https_fn.Request) -> https_fn.Response:
    """POST {"action": "lookup"|"register"|"event", "usb_id": ..., ...}
    En-tête X-Poste-Key obligatoire.

    register : {"months": 0|2|12, "firmware", "firmware_sha", "flashed_utc",
                "test": "ok"} → crée MS-DMY-XXXX-XXXX ; un usb_id déjà connu
                renvoie le boîtier existant (created: false), sans rien changer.
    event    : {"evt": "maj firmware"|"test dmx"|..., "firmware", ...} →
                ajouté à `history` d'un boîtier connu.
    reoffre  : {"months": 0|2|12} → change l'offre d'un boîtier connu PAS
                encore activé (409 "activated" sinon) et bouge le stock.
    """
    _H = {"Content-Type": "application/json"}

    def _rep(payload: dict, status: int = 200) -> https_fn.Response:
        return https_fn.Response(json.dumps(payload), status=status, headers=_H)

    if req.method != "POST":
        return _rep({"ok": False, "error": "method"}, 405)

    ip = (req.headers.get("X-Forwarded-For", "") or "").split(",")[0].strip()
    poste_ref, poste = _fan_poste(req.headers.get("X-Poste-Key", ""))
    if poste_ref is None:
        # Même limite de débit que /activate pour qui essaie des clés.
        _act_throttle_ok(ip)
        return _rep({"ok": False, "error": "bad_key"}, 401)

    try:
        body = json.loads(req.get_data() or b"{}")
    except Exception:
        return _rep({"ok": False, "error": "bad_json"}, 400)
    action = body.get("action") or ""
    usb_id = "".join(c for c in str(body.get("usb_id") or "").upper() if c.isalnum())
    if not _USB_ID_RE.match(usb_id):
        return _rep({"ok": False, "error": "bad_usb_id"}, 400)

    nom_poste = str(poste.get("nom") or "poste")[:40]
    fw = str(body.get("firmware") or "")[:16]
    fw_sha = str(body.get("firmware_sha") or "")[:16]
    now = time.time()

    def _evt(evt: str, utc: float) -> dict:
        return {"evt": evt[:40], "utc": utc, "usb_id": usb_id, "firmware": fw,
                "firmware_sha": fw_sha, "poste": f"MyStrowFan · {nom_poste}"}

    try:
        db = _get_db()
        boitiers = db.collection("boitiers")
        found = boitiers.where("usb_id", "==", usb_id).limit(1).get()
        existant = found[0] if found else None

        if action == "lookup":
            if not existant:
                return _rep({"ok": True, "known": False})
            return _rep({"ok": True, **_fan_vue(existant.id, existant.to_dict() or {})})

        if action == "event":
            if not existant:
                return _rep({"ok": False, "error": "unknown"}, 404)
            maj = {"history": firestore.ArrayUnion([_evt(str(body.get("evt") or "?"), now)])}
            if body.get("evt") == "maj firmware" and fw:
                maj.update({"firmware": fw, "firmware_sha": fw_sha,
                            "flashed_utc": float(body.get("flashed_utc") or now)})
            existant.reference.set(maj, merge=True)
            return _rep({"ok": True})

        if action == "reoffre":
            # Boîtier préparé dans la mauvaise offre (1 an au lieu de sans
            # licence, ou l'inverse) : tant qu'aucun client ne l'a activé, la
            # licence n'est lue qu'à l'activation, on peut donc la changer.
            if not existant:
                return _rep({"ok": False, "error": "unknown"}, 404)
            try:
                months = int(body.get("months"))
            except (TypeError, ValueError):
                months = -1
            if months not in _FAN_OFFRES:
                return _rep({"ok": False, "error": "bad_months"}, 400)
            d = existant.to_dict() or {}
            if d.get("activated_uid"):
                return _rep({"ok": False, "error": "activated"}, 409)
            avant = int(d.get("months") or 0)
            if avant != months:
                lib = lambda m: "sans licence" if m == 0 else ("1 an" if m == 12 else f"{m} mois")
                existant.reference.set({
                    "months": months, "batch": f"DMY-{months}M",
                    "history": firestore.ArrayUnion(
                        [_evt(f"offre {lib(avant)} → {lib(months)}", now)])}, merge=True)
                _stock_fanny_bouger(db, **{_STOCK_PILE_OFFRE[avant]: -1,
                                           _STOCK_PILE_OFFRE[months]: 1})
                print(f"[boitier_enregistrer] {nom_poste} : {existant.id} "
                      f"{lib(avant)} → {lib(months)}")
                d.update({"months": months, "batch": f"DMY-{months}M"})
            return _rep({"ok": True, **_fan_vue(existant.id, d)})

        if action != "register":
            return _rep({"ok": False, "error": "bad_action"}, 400)

        if existant:
            return _rep({"ok": True, "created": False,
                         **_fan_vue(existant.id, existant.to_dict() or {})})

        try:
            months = int(body.get("months"))
        except (TypeError, ValueError):
            months = -1
        if months not in _FAN_OFFRES:
            return _rep({"ok": False, "error": "bad_months"}, 400)

        # Plafond quotidien par poste : une clé qui fuit ne fabrique pas
        # mille licences dans la nuit.
        jour = time.strftime("%Y-%m-%d", time.gmtime(now))
        compte = poste.get("jours", {}).get(jour, 0) if isinstance(poste.get("jours"), dict) else 0
        if int(compte) >= _FAN_MAX_PAR_JOUR:
            return _rep({"ok": False, "error": "daily_cap"}, 429)

        # Verrou sur l'identifiant USB : deux enregistrements simultanés du
        # même boîtier (double clic, deux postes) n'en créent qu'un.
        try:
            db.collection("boitiers_usb").document(usb_id).create(
                {"utc": now, "poste": nom_poste})
        except Conflict:
            time.sleep(1.5)
            again = boitiers.where("usb_id", "==", usb_id).limit(1).get()
            if again:
                return _rep({"ok": True, "created": False,
                             **_fan_vue(again[0].id, again[0].to_dict() or {})})
            return _rep({"ok": False, "error": "busy"}, 409)

        import secrets as _secrets
        while True:
            c = "".join(_secrets.choice(_DMY_ALPHABET) for _ in range(8))
            serial = f"MS-DMY-{c[:4]}-{c[4:]}"
            if not boitiers.document(serial).get().exists:
                break

        flashed = float(body.get("flashed_utc") or 0)
        history = []
        if flashed:
            history.append(_evt("flash", flashed))
        if body.get("test") == "ok":
            history.append(_evt("test dmx OK", now))
        libelle = "sans licence" if months == 0 else ("1 an" if months == 12 else f"{months} mois")
        history.append(_evt(f"init {libelle}", now))
        doc = {"serial": serial, "batch": f"DMY-{months}M", "months": months,
               "usb_id": usb_id, "usb_id_utc": now, "initialized_utc": now,
               "created_utc": now, "firmware": fw, "firmware_sha": fw_sha,
               "poste": nom_poste, "history": history}
        if flashed:
            doc["flashed_utc"] = flashed
        boitiers.document(serial).set(doc)
        poste_ref.set({"jours": {jour: firestore.Increment(1)},
                       "dernier_utc": now, "total": firestore.Increment(1)}, merge=True)
        cible = _STOCK_PILE_OFFRE[months]
        if flashed:
            # Carte neuve flashée : elle quitte « à monter / flasher ».
            _stock_fanny_bouger(db, cartes=-1, **{cible: 1})
        elif months in (2, 12):
            # Interface vierge déjà prête qui reçoit une licence.
            _stock_fanny_bouger(db, boitier=-1, **{cible: 1})
        print(f"[boitier_enregistrer] {nom_poste} : {serial} {libelle} carte {usb_id}")
        return _rep({"ok": True, "created": True, **_fan_vue(serial, doc)})
    except Exception as e:
        traceback.print_exc()
        print(f"[boitier_enregistrer] erreur : {e}")
        return _rep({"ok": False, "error": "server"}, 500)


# --- MyStrowFan : onglet Retours ---------------------------------------------
#
# Un boîtier revenu chez Fanny (retour Amazon, rétractation) : elle le branche
# (MS-DMY, reconnu par son identifiant USB) ou tape le numéro de l'autocollant
# (anciens MS-DMX à carte). « info » dit seulement s'il a été activé et quand,
# jamais par qui. « retour » fait la même chose que le bouton « Retour boîtier »
# de l'admin : la licence du client revient à son état d'avant l'activation
# (_boitier_reprendre, abonné Stripe et licence à vie protégés), le boîtier
# redevient activable, le code de la carte est révoqué. Pas de mail au client,
# comme depuis l'admin : il a renvoyé le boîtier et a été remboursé.

@https_fn.on_request(max_instances=3)
def boitier_retour(req: https_fn.Request) -> https_fn.Response:
    """POST {"action": "info"|"retour", "usb_id": ... ou "serial": ...}
    En-tête X-Poste-Key obligatoire."""
    _H = {"Content-Type": "application/json"}

    def _rep(payload: dict, status: int = 200) -> https_fn.Response:
        return https_fn.Response(json.dumps(payload), status=status, headers=_H)

    if req.method != "POST":
        return _rep({"ok": False, "error": "method"}, 405)
    ip = (req.headers.get("X-Forwarded-For", "") or "").split(",")[0].strip()
    poste_ref, poste = _fan_poste(req.headers.get("X-Poste-Key", ""))
    if poste_ref is None:
        _act_throttle_ok(ip)
        return _rep({"ok": False, "error": "bad_key"}, 401)
    try:
        body = json.loads(req.get_data() or b"{}")
    except Exception:
        return _rep({"ok": False, "error": "bad_json"}, 400)

    action = body.get("action") or ""
    if action not in ("info", "retour"):
        return _rep({"ok": False, "error": "bad_action"}, 400)
    nom_poste = str(poste.get("nom") or "poste")[:40]
    usb_id = "".join(c for c in str(body.get("usb_id") or "").upper() if c.isalnum())
    serial_saisi = _act_normalize_serial(str(body.get("serial") or ""))
    now = time.time()

    try:
        db = _get_db()
        boitiers = db.collection("boitiers")
        snap = None
        if usb_id:
            if not _USB_ID_RE.match(usb_id):
                return _rep({"ok": False, "error": "bad_usb_id"}, 400)
            found = boitiers.where("usb_id", "==", usb_id).limit(1).get()
            snap = found[0] if found else None
        elif serial_saisi:
            s = boitiers.document(serial_saisi).get()
            snap = s if s.exists else None
        else:
            return _rep({"ok": False, "error": "bad_serial"}, 400)
        if snap is None:
            return _rep({"ok": False, "error": "unknown"}, 404)

        serial = snap.id
        d = snap.to_dict() or {}
        holder = str(d.get("activated_uid") or "")
        months = int(d.get("months") or 0) if serial.startswith("MS-DMY") else 0
        vue = {"serial": serial, "months": months,
               "activated": bool(holder),
               "activated_utc": float(d.get("activated_utc") or 0),
               "returned_utc": float(d.get("returned_utc") or 0),
               "dmy": serial.startswith("MS-DMY")}

        if action == "info":
            return _rep({"ok": True, **vue})

        if holder.startswith("pending:"):
            # Activation en cours à l'instant : on ne se croise pas avec elle.
            return _rep({"ok": False, "error": "busy"}, 409)
        if vue["returned_utc"] and now - vue["returned_utc"] < 3600:
            # Double clic, ou deux postes : le stock ne prend pas +2.
            return _rep({"ok": False, "error": "deja_retourne", **vue}, 409)
        if not holder:
            # Jamais activé : rien à reprendre, il rentre juste en stock.
            snap.reference.set({
                "returned_utc": now,
                "history": firestore.ArrayUnion([{
                    "evt": "retour client (jamais activé)", "utc": now,
                    "usb_id": str(d.get("usb_id") or ""),
                    "poste": f"MyStrowFan · {nom_poste}"}]),
            }, merge=True)
            if vue["dmy"]:
                _stock_fanny_bouger(db, **{_STOCK_PILE_OFFRE.get(months, "boitier"): 1})
            print(f"[boitier_retour] {nom_poste} : {serial} rentré, jamais activé")
            vue.update({"returned_utc": now, "code_revoque": False, "carte_neuve": False})
            return _rep({"ok": True, **vue})

        lic_snap = db.collection("licenses").document(holder).get()
        lic = (lic_snap.to_dict() or {}) if lic_snap.exists else {}
        code = str(lic.get("boitier_code") or d.get("activation_code") or "")
        email = str(d.get("activated_email") or lic.get("email") or "")

        repris = _boitier_reprendre(holder, serial, f"retour MyStrowFan · {nom_poste}",
                                    mail=False)
        snap.reference.set({
            "activated_uid": "", "activated_email": "",
            "returned_utc": now, "returned_email": email,
            "history": firestore.ArrayUnion([{
                "evt": "retour client" + ("" if repris else " (licence déjà reprise)"),
                "utc": now, "usb_id": str(d.get("usb_id") or ""),
                "poste": f"MyStrowFan · {nom_poste}"}]),
        }, merge=True)
        if code:
            db.collection("activation_codes").document(code).set({
                "status": "revoked", "revoked_utc": now, "revoked_email": email,
            }, merge=True)
        if vue["dmy"]:
            # Le boîtier est de nouveau sur l'étagère de Fanny, dans son offre.
            _stock_fanny_bouger(db, **{_STOCK_PILE_OFFRE.get(months, "boitier"): 1})
        print(f"[boitier_retour] {nom_poste} : {serial} repris à {email or holder}"
              f" (licence {'reprise' if repris else 'déjà sans ce boîtier'})"
              + (f", code {code} révoqué" if code else ""))
        vue.update({"activated": False, "returned_utc": now,
                    "code_revoque": bool(code), "carte_neuve": not vue["dmy"]})
        return _rep({"ok": True, **vue})
    except Exception as e:
        traceback.print_exc()
        print(f"[boitier_retour] erreur : {e}")
        return _rep({"ok": False, "error": "server"}, 500)


# --- MyStrowFan : onglet Expéditions (interfaces seules) --------------------
#
# Même clé de poste que l'enregistrement. Elle donne en plus accès aux
# adresses des acheteurs, d'où un périmètre volontairement étroit : seulement
# les interfaces seules (plan « boitier », celles que le poste expédie), et
# seulement celles à expédier ou expédiées depuis moins de 30 jours. Jamais
# l'e-mail, le montant ni la session Stripe. Une commande déjà expédiée ne se
# corrige pas d'ici (même règle que la page du mail) : correction = admin.

_FAN_EXPE_JOURS = 30
# Dernière version de MyStrowFan (écrite par publier_mystrowfan.py) :
# {version, url (Firebase Storage + jeton), sha256, taille, notes}.
_FAN_MAJ = ("meta", "mystrowfan")


def _fan_vue_commande(order_id: str, d: dict) -> dict:
    a = d.get("address") or {}
    return {
        "id":          order_id,
        "ref":         order_id.replace("MS-", "")[:8],
        # Expédiée SANS n° de suivi (passée à la main) = encore à traiter :
        # Fanny doit pouvoir saisir le numéro.
        "status":      "shipped" if _suivi_enregistre(d) else "a_expedier",
        # Pour le champ e-mail du destinataire sur l'étiquette Colissimo : sans
        # lui, les avis « disponible en point relais » partent chez l'expéditeur.
        "email":       str(d.get("email") or ""),
        "quantity":    int(d.get("quantity") or 1),
        "plan":        str(d.get("plan") or "boitier"),
        "libelle":     _STOCK_FANNY_QUOI.get(d.get("plan") or "boitier", "interface"),
        "created_utc": float(d.get("created_utc") or 0),
        "shipped_utc": float(d.get("shipped_utc") or 0),
        "shipped_by":  str(d.get("shipped_by") or ""),
        "remu_fanny":  float(d.get("remu_fanny") or 0),
        "address":     {k: str(a.get(k) or "") for k in
                        ("name", "line1", "line2", "postal_code", "city", "country", "phone")},
        "packages":    [{"carrier": p.get("carrier", ""), "tracking": p.get("tracking", ""),
                         "url": p.get("url", "")} for p in (d.get("packages") or [])],
    }


@https_fn.on_request(max_instances=3)
def boitier_expeditions(req: https_fn.Request) -> https_fn.Response:
    """POST, en-tête X-Poste-Key.
    {"action": "liste"} → {"ok", "commandes": [...], "stock", "transporteurs"}
    {"action": "expedier", "order_id", "transporteur", "suivi"} → mail de
        suivi au client (même chemin que le lien du mail, `_enregistrer_suivi`).
    """
    _H = {"Content-Type": "application/json"}

    def _rep(payload: dict, status: int = 200) -> https_fn.Response:
        return https_fn.Response(json.dumps(payload), status=status, headers=_H)

    if req.method != "POST":
        return _rep({"ok": False, "error": "method"}, 405)
    ip = (req.headers.get("X-Forwarded-For", "") or "").split(",")[0].strip()
    poste_ref, poste = _fan_poste(req.headers.get("X-Poste-Key", ""))
    if poste_ref is None:
        _act_throttle_ok(ip)
        return _rep({"ok": False, "error": "bad_key"}, 401)
    try:
        body = json.loads(req.get_data() or b"{}")
    except Exception:
        return _rep({"ok": False, "error": "bad_json"}, 400)
    nom_poste = str(poste.get("nom") or "poste")[:40]
    action = body.get("action") or ""

    try:
        db = _get_db()
        if action == "liste":
            limite = time.time() - _FAN_EXPE_JOURS * 86400
            commandes = []
            col = db.collection("boitier_commandes")
            vus = set()
            snaps = list(col.where("plan", "==", "boitier").stream()) + \
                list(col.where("expediteur", "==", "fanny").stream())
            for snap in snaps:
                if snap.id in vus:
                    continue
                vus.add(snap.id)
                d = snap.to_dict() or {}
                if _suivi_enregistre(d):
                    if float(d.get("shipped_utc") or d.get("corrected_utc") or 0) < limite:
                        continue
                elif d.get("status") not in ("a_expedier", "paid", "shipped"):
                    continue
                commandes.append(_fan_vue_commande(snap.id, d))
            commandes.sort(key=lambda c: c["created_utc"])
            stock, stocks = None, None
            s = db.collection(_STOCK_FANNY[0]).document(_STOCK_FANNY[1]).get()
            if s.exists:
                sd = s.to_dict() or {}
                stock = int(sd.get("boitier", 0))
                stocks = [{"cle": k, "nom": nom, "n": int(sd.get(k, 0))}
                          for k, nom in _STOCK_FANNY_CLES]
            maj = None
            m = db.collection(_FAN_MAJ[0]).document(_FAN_MAJ[1]).get()
            if m.exists:
                md = m.to_dict() or {}
                maj = {k: md.get(k) for k in ("version", "url", "sha256", "taille", "notes")}
            try:
                remu = _remu_fanny_etat(db, detail=True)
                remu["versements"] = [{"utc": v.get("utc"), "montant": v.get("montant")}
                                      for v in remu.get("versements") or []]
            except Exception as e:
                print(f"[boitier_expeditions] rémunération : {e}")
                remu = None
            return _rep({"ok": True, "commandes": commandes, "stock": stock, "remu": remu,
                         "stocks": stocks, "maj": maj,
                         "transporteurs": [[k, v[0]] for k, v in _TRANSPORTEURS.items()]})

        if action == "stock":
            # Correction à la main par Fanny : valeurs absolues de son étagère.
            valeurs = body.get("stocks") or {}
            maj_stock = {}
            for k, _nom in _STOCK_FANNY_CLES:
                if k in valeurs:
                    try:
                        n = int(valeurs[k])
                    except (TypeError, ValueError):
                        return _rep({"ok": False, "error": "bad_stock"}, 400)
                    if not 0 <= n <= 9999:
                        return _rep({"ok": False, "error": "bad_stock"}, 400)
                    maj_stock[k] = n
            if not maj_stock:
                return _rep({"ok": False, "error": "bad_stock"}, 400)
            ref = db.collection(_STOCK_FANNY[0]).document(_STOCK_FANNY[1])
            ref.set({**maj_stock, "modifie_utc": time.time(),
                     "modifie_par": f"MyStrowFan · {nom_poste}"}, merge=True)
            print(f"[boitier_expeditions] {nom_poste} : stock corrigé {maj_stock}")
            sd = ref.get().to_dict() or {}
            return _rep({"ok": True, "stock": int(sd.get("boitier", 0)),
                         "stocks": [{"cle": k, "nom": nom, "n": int(sd.get(k, 0))}
                                    for k, nom in _STOCK_FANNY_CLES]})

        if action == "expedier":
            order_id = str(body.get("order_id") or "").strip()
            # Tirets permis : les commandes créées à la main (MS-DEMO-MSC-…) en ont.
            if not re.fullmatch(r"MS-[A-Za-z0-9-]{4,40}", order_id):
                return _rep({"ok": False, "error": "bad_order"}, 400)
            ref = db.collection("boitier_commandes").document(order_id)
            cmd = ref.get().to_dict() or {}
            if not _expediee_par_fanny(cmd):
                return _rep({"ok": False, "error": "not_found"}, 404)
            if _suivi_enregistre(cmd):
                return _rep({"ok": False, "error": "already_shipped",
                             "commande": _fan_vue_commande(order_id, cmd)}, 409)
            colis = _enregistrer_suivi(ref, cmd, order_id,
                                       str(body.get("transporteur") or ""),
                                       str(body.get("suivi") or ""),
                                       f"MyStrowFan · {nom_poste}")
            if not colis:
                return _rep({"ok": False, "error": "bad_tracking"}, 400)
            print(f"[boitier_expeditions] {nom_poste} : {order_id} → {colis['tracking']}")
            return _rep({"ok": True, "commande":
                         _fan_vue_commande(order_id, ref.get().to_dict() or {})})

        return _rep({"ok": False, "error": "bad_action"}, 400)
    except Exception as e:
        traceback.print_exc()
        print(f"[boitier_expeditions] erreur : {e}")
        return _rep({"ok": False, "error": "server"}, 500)


# ===========================================================================
# RELANCE DE FIN DE LICENCE BOÎTIER - tâche planifiée quotidienne
# ===========================================================================
#
# La licence livrée avec un boîtier (12 mois, ou 2 mois pour l'offre Amazon à
# 99 €) a une VRAIE fin : aucun prélèvement ne la prolonge. Sans relance, le
# client la découvre le soir où l'app se bloque - souvent en pleine presta.
#
# Ne sont relancés que les clients dont c'est encore l'échéance réelle :
#   - pas d'abonnement Stripe actif ni de licence à vie (même règle que
#     `_brevo_statut` et `license_manager._is_auto_renew` : relancer un abonné
#     dont tout se renouvelle seul est le message qui déclenche une résiliation) ;
#   - `expiry_utc` toujours calée sur `boitier_until_utc` : une licence
#     prolongée par un autre biais n'a plus rien à voir avec ce message.
# Un retour produit efface les champs `boitier_*` : plus aucune relance.

# Paliers de relance, en jours avant la fin. Un seul mail par palier, et un
# palier manqué (tâche en panne, activation tardive) n'envoie que le plus urgent.
_BOITIER_RELANCES_COURTE = (10, 2)     # licence de 2 mois
_BOITIER_RELANCES_LONGUE = (30, 7)     # licence de 12 mois

_TARIFS_URL = {
    "fr": "https://mystrow.fr/shop#formules",
    "en": "https://mystrow.fr/en/#pricing",
}


def _boitier_label(months: int, lang: str = "fr") -> str:
    if lang == "en":
        return f"MyStrow License - {months} months (USB-DMX interface)"
    return f"Licence MyStrow - {months} mois (boîtier USB-DMX)"


def _boitier_paliers(months: int) -> tuple:
    return _BOITIER_RELANCES_COURTE if months <= 3 else _BOITIER_RELANCES_LONGUE


def _boitier_months_of(lic: dict) -> int:
    """Durée de la licence boîtier. Les activations d'avant le lot à 2 mois
    n'ont pas `boitier_months` : on relit alors le code consommé."""
    months = lic.get("boitier_months")
    if not months and lic.get("boitier_code"):
        try:
            snap = (_get_db().collection("activation_codes")
                    .document(lic["boitier_code"]).get())
            months = (snap.to_dict() or {}).get("months") if snap.exists else None
        except Exception as e:
            print(f"[relance] code {lic.get('boitier_code')} illisible : {e}")
    return int(months or 12)


def _boitier_relance_due(lic: dict, months: int, now: float) -> tuple[int, int] | None:
    """(palier à envoyer, jours restants), ou None si rien à envoyer."""
    until  = float(lic.get("boitier_until_utc") or 0)
    expiry = float(lic.get("expiry_utc") or 0)
    if not lic.get("boitier_serial") or not lic.get("email") or until <= now:
        return None
    if lic.get("plan") == "expired":
        return None
    if _brevo_statut(lic.get("plan_type") or "",
                     lic.get("stripe_subscription_id") or "") != "echeance_fixe":
        return None
    if abs(expiry - until) > 86400:
        return None

    days_left = -int(-(until - now) // 86400)          # arrondi supérieur
    atteints = [p for p in _boitier_paliers(months) if days_left <= p]
    if not atteints:
        return None
    palier = min(atteints)

    # Le suivi est rattaché à l'échéance : un deuxième boîtier activé plus tard
    # repart d'une ardoise vierge.
    envoyes = {}
    if float(lic.get("boitier_relances_until") or 0) == until:
        envoyes = lic.get("boitier_relances") or {}
    if str(palier) in envoyes:
        return None
    return palier, days_left


def _email_boitier_relance(email: str, expiry_ts: float, days_left: int,
                           months: int, dernier: bool, lang: str = "fr",
                           uid: str = "") -> None:
    date = _fmt_date(expiry_ts, lang)
    # Les UTM AVANT l'ancre : après un `#`, ils feraient partie du fragment
    # (GA4 ne les voit pas, et l'ancre `#formules` ne correspond plus).
    base, _, ancre = _TARIFS_URL.get(lang, _TARIFS_URL["fr"]).partition("#")
    url  = (f"{base}?utm_source=mystrow&utm_medium=email"
            f"&utm_campaign=relance_boitier_{months}m"
            f"{'#' + ancre if ancre else ''}")
    # Passerelle mise en avant (04/12/2026) : 12 mois → à vie 199 € ;
    # 1-2 mois → abonnement annuel. La page des formules reste en lien
    # secondaire (`url_alt`).
    vie = months > 3
    url_alt = url
    url = _lien_passerelle(_URL_PASSAGE_VIE if vie else _URL_ABO_ANNUEL, email, uid,
                           utm=f"relance_boitier_{months}m_{'vie' if vie else 'annuel'}")
    en = lang == "en"
    if en:
        quand = "tomorrow" if days_left <= 1 else f"in {days_left} days"
        if dernier:
            subject = f"🚨 Last reminder: your MyStrow license ends {quand}"
            titre   = f"Your license ends {quand}"
        elif months > 3:
            subject = f"⏳ Your year of MyStrow ends on {date}"
            titre   = "Your year of MyStrow is coming to an end"
        else:
            subject = f"⏳ {days_left} days left on your MyStrow license"
            titre   = "Keep the show going"
        intro = ("It has been almost a year since you started using MyStrow with "
                 "your USB-DMX interface. " if months > 3 else "")
        t = {
            "pre":    f"Your MyStrow license ends on {date}. Two minutes to keep going.",
            "tag":    "Last reminder" if dernier else "License reminder",
            "unite":  "day left" if days_left <= 1 else "days left",
            "fin":    f"Ends on {date}",
            "texte":  (f"{intro}The license included with your interface ends on "
                       f"<b style=\"color:#f4f1e8\">{date}</b>. "
                       + ("Offer for 1-year licenses: switch to a <b style=\"color:#E2CE16\">"
                          "lifetime license for only 199 €</b>, paid once, no subscription, "
                          "updates included." if vie else
                          "Switch to the <b style=\"color:#E2CE16\">yearly plan</b> before that "
                          "date and your license carries on with no interruption.")),
            "formules": ("Monthly", "Yearly", "Lifetime"),
            "cta":    "Go lifetime for 199 €" if vie else "Switch to yearly",
            "alt":    "Or see all plans",
            "mail_t": "Pay with the same email address",
            "mail_d": ("That is what links your payment to your account. With "
                       "another address, a new account would be created."),
            "rassure": ("Your shows stay on your computer",
                        "Your interface keeps working",
                        "Two minutes online, that's all"),
            "aide":   "A question? Everything is on",
            "auto":   "This email is sent automatically, please do not reply.",
            "slogan": "Professional lighting control software",
        }
    else:
        quand = "demain" if days_left <= 1 else f"dans {days_left} jours"
        if dernier:
            subject = f"🚨 Dernier rappel : votre licence MyStrow se termine {quand}"
            titre   = f"Votre licence se termine {quand}"
        elif months > 3:
            subject = f"⏳ Votre année MyStrow se termine le {date}"
            titre   = "Votre année MyStrow touche à sa fin"
        else:
            subject = f"⏳ Plus que {days_left} jours de licence MyStrow"
            titre   = "Le show continue ?"
        intro = ("Voilà bientôt un an que vous utilisez MyStrow avec votre "
                 "boîtier USB-DMX. " if months > 3 else "")
        t = {
            "pre":    f"Votre licence MyStrow se termine le {date}. Deux minutes pour continuer.",
            "tag":    "Dernier rappel" if dernier else "Rappel licence",
            "unite":  "jour restant" if days_left <= 1 else "jours restants",
            "fin":    f"Fin le {date}",
            "texte":  (f"{intro}La licence livrée avec votre boîtier se termine le "
                       f"<b style=\"color:#f4f1e8\">{date}</b>. "
                       + ("Offre réservée aux licences 1 an : passez à la <b style=\"color:#E2CE16\">"
                          "licence à vie pour seulement 199 €</b>, payée une fois, sans abonnement, "
                          "mises à jour incluses." if vie else
                          "Passez à l'<b style=\"color:#E2CE16\">abonnement annuel</b> avant cette "
                          "date : votre licence continue, sans aucune coupure.")),
            "formules": ("Mensuelle", "Annuelle", "À vie"),
            "cta":    "Passer à vie pour 199 €" if vie else "Passer à l'année",
            "alt":    "Ou voir toutes les formules",
            "mail_t": "Payez avec la même adresse email",
            "mail_d": ("C'est elle qui relie le paiement à votre compte. Avec une "
                       "autre adresse, un nouveau compte serait créé."),
            "rassure": ("Vos shows restent sur votre ordinateur",
                        "Votre boîtier continue de fonctionner",
                        "Deux minutes en ligne, c'est tout"),
            "aide":   "Une question ? Tout est sur",
            "auto":   "Cet email est envoyé automatiquement, merci de ne pas y répondre.",
            "slogan": "Logiciel de contrôle lumière professionnel",
        }
    t["url_alt"] = url_alt
    html = _relance_boitier_html(t, titre, days_left, email, url, dernier, lang)
    _send_email(email, subject, html, lang=lang, raise_on_error=True,
                full_html=True)


def _relance_boitier_html(t: dict, titre: str, days_left: int, email: str,
                          url: str, dernier: bool, lang: str) -> str:
    """Mail de relance aux couleurs du site (noir #080807, jaune #E2CE16).

    Tableaux + styles en ligne : Gmail et Outlook ignorent une bonne partie du
    CSS en <style>. Les polices du site (Bebas Neue, Barlow Condensed) ne
    s'affichent que dans Apple Mail / iOS ; ailleurs, repli sur Impact / Arial."""
    Y, BG, CARD, TXT, MUT, LINE = ("#E2CE16", "#080807", "#121210",
                                   "#f4f1e8", "#8a857e", "#2a2824")
    alerte  = "#ff5555" if dernier else Y
    display = "'Bebas Neue',Impact,'Arial Narrow Bold',sans-serif"
    cond    = "'Barlow Condensed','Arial Narrow',Arial,sans-serif"
    body    = "Inter,'Segoe UI',Arial,sans-serif"
    chips = "".join(
        f'<td style="padding:0 4px"><span style="display:inline-block;'
        f'background-color:{CARD};border:1px solid {LINE};border-radius:999px;padding:6px 14px;'
        f'font:600 13px {cond};letter-spacing:1px;text-transform:uppercase;'
        f'color:{TXT}">{f}</span></td>' for f in t["formules"])
    rassure = "".join(
        f'<tr><td style="padding:5px 0;font:14px {body};color:{TXT}">'
        f'<span style="color:{Y};font-weight:bold">✓</span>&nbsp;&nbsp;{r}</td></tr>'
        for r in t["rassure"])
    return f"""<!DOCTYPE html><html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark"><meta name="supported-color-schemes" content="dark">
<link href="https://fonts.googleapis.com/css2?family=Bebas+Neue&family=Barlow+Condensed:wght@600;700&display=swap" rel="stylesheet">
</head><body bgcolor="{BG}" style="margin:0;padding:0;background-color:{BG}">
<div style="display:none;max-height:0;overflow:hidden;opacity:0">{t["pre"]}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="{BG}" style="background-color:{BG}">
<tr><td align="center" style="padding:28px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px">

<tr><td style="padding:0 4px 18px">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
    <td style="font:32px/1 {display};letter-spacing:3px;color:{TXT}">MY<span style="color:{Y}">STROW</span></td>
    <td align="right"><table role="presentation" cellpadding="0" cellspacing="0" align="right"><tr>
      <td bgcolor="{alerte}" style="background-color:{alerte};border-radius:4px;padding:5px 10px;
      font:700 12px {cond};letter-spacing:1.5px;text-transform:uppercase;color:{BG}">{t["tag"]}</td>
    </tr></table></td>
  </tr></table>
</td></tr>

<tr><td bgcolor="{CARD}" style="background-color:{CARD};border:1px solid {LINE};border-top:4px solid {Y};border-radius:14px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="{CARD}" style="background-color:{CARD};border-radius:14px">

<tr><td align="center" style="padding:36px 28px 8px">
  <div style="font:120px/0.9 {display};color:{alerte};letter-spacing:2px">{days_left}</div>
  <div style="font:700 18px {cond};color:{TXT};letter-spacing:4px;text-transform:uppercase;padding-top:6px">{t["unite"]}</div>
  <div style="font:14px {body};color:{MUT};padding-top:6px">{t["fin"]}</div>
</td></tr>

<tr><td style="padding:22px 32px 0">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td height="1" bgcolor="{LINE}"
    style="background-color:{LINE};height:1px;line-height:1px;font-size:0">&nbsp;</td></tr></table>
</td></tr>

<tr><td style="padding:24px 32px 0">
  <h1 style="margin:0 0 12px;font:34px/1.05 {display};letter-spacing:1px;color:{TXT}">{titre}</h1>
  <p style="margin:0;font:15px/1.65 {body};color:#c9c4ba">{t["texte"]}</p>
</td></tr>

<tr><td align="center" style="padding:22px 28px 0">
  <table role="presentation" cellpadding="0" cellspacing="0"><tr>{chips}</tr></table>
</td></tr>

<tr><td align="center" style="padding:24px 28px 4px">
  <table role="presentation" cellpadding="0" cellspacing="0"><tr>
    <td align="center" bgcolor="{Y}" style="background-color:{Y};border-radius:8px">
      <a href="{url}" style="display:inline-block;padding:16px 38px;font:700 18px {cond};
        letter-spacing:2px;text-transform:uppercase;color:{BG};text-decoration:none">{t["cta"]} &rarr;</a>
    </td></tr></table>
  {f'<div style="padding-top:12px;font:14px {body}"><a href="{t["url_alt"]}" style="color:{MUT};text-decoration:underline">{t["alt"]}</a></div>' if t.get("url_alt") else ""}
</td></tr>

<tr><td style="padding:24px 32px 0">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="#1b1a16"
    style="background-color:#1b1a16;border-left:3px solid {Y};border-radius:6px"><tr>
    <td style="padding:14px 18px;font:14px/1.55 {body};color:#c9c4ba">
      <span style="font:700 15px {cond};letter-spacing:1px;text-transform:uppercase;color:{TXT}">⚠️&nbsp; {t["mail_t"]}</span><br>
      <a href="mailto:{email}" style="color:{Y};text-decoration:none;font-weight:bold">{email}</a><br>{t["mail_d"]}
    </td></tr></table>
</td></tr>

<tr><td style="padding:22px 32px 30px">
  <table role="presentation" cellpadding="0" cellspacing="0">{rassure}</table>
</td></tr>

</table>
</td></tr>

<tr><td align="center" style="padding:22px 16px 0;font:12px/1.7 {body};color:{MUT}">
  {t["aide"]} <a href="https://mystrow.fr/{'en/' if lang == 'en' else ''}aide" style="color:{Y};text-decoration:none">mystrow.fr/aide</a><br>
  <span style="font:600 12px {cond};letter-spacing:2px;text-transform:uppercase;color:{TXT}">MyStrow</span>
  &nbsp;·&nbsp; {t["slogan"]}<br>{t["auto"]}
</td></tr>

</table>
</td></tr></table>
</body></html>"""


def _run_boitier_relances(now: float | None = None, dry_run: bool = False) -> list[dict]:
    """Envoie les relances dues. `dry_run` liste sans rien envoyer ni écrire."""
    now = time.time() if now is None else now
    horizon = now + (max(_BOITIER_RELANCES_LONGUE) + 1) * 86400
    docs = (_get_db().collection("licenses")
            .where("boitier_until_utc", ">", now)
            .where("boitier_until_utc", "<=", horizon)
            .stream())

    faits = []
    for doc in docs:
        lic = doc.to_dict() or {}
        months = _boitier_months_of(lic)
        due = _boitier_relance_due(lic, months, now)
        if not due:
            continue
        palier, days_left = due
        paliers = _boitier_paliers(months)
        email, lang = lic["email"], (lic.get("lang") or "fr")
        until = float(lic["boitier_until_utc"])
        ligne = {"uid": doc.id, "email": email, "months": months,
                 "palier": palier, "days_left": days_left}
        faits.append(ligne)
        if dry_run:
            continue
        try:
            _email_boitier_relance(email, until, days_left, months,
                                   palier == min(paliers), lang, uid=doc.id)
        except Exception as e:
            print(f"[relance] ÉCHEC {email} (J-{palier}) : {e}")
            ligne["erreur"] = str(e)
            continue
        envoyes = {}
        if float(lic.get("boitier_relances_until") or 0) == until:
            envoyes = dict(lic.get("boitier_relances") or {})
        # Un palier envoyé solde aussi les paliers plus lointains : pas de
        # « J-30 » qui arriverait après le « J-7 ».
        for p in paliers:
            if p >= palier:
                envoyes.setdefault(str(p), now)
        doc.reference.update({"boitier_relances": envoyes,
                              "boitier_relances_until": until})
        print(f"[relance] {email} - {months} mois - J-{palier} "
              f"({days_left} j restants)")
    return faits


# Tous les jours à 8 h UTC (9 h ou 10 h à Paris). Pas de `timezone=` : il
# exige la base tzdata, absente de Python sous Windows - là où tourne
# `firebase deploy`, qui charge ce module pour lire la liste des fonctions.
@scheduler_fn.on_schedule(schedule="0 8 * * *", max_instances=1)
def boitier_relances(event: scheduler_fn.ScheduledEvent) -> None:
    faits = _run_boitier_relances()
    print(f"[relance] {len(faits)} relance(s) traitée(s)")


# Toutes les 2 h : récupère le numéro de suivi des packs expédiés par Amazon.
@scheduler_fn.on_schedule(schedule="0 */2 * * *", max_instances=1)
def mcf_suivi(event: scheduler_fn.ScheduledEvent) -> None:
    print(f"[MCF suivi] {_run_mcf_suivi()} pack(s) expédié(s) notifié(s)")


# Toutes les 30 min : un mail à l'admin pour chaque vente Amazon.fr.
@scheduler_fn.on_schedule(schedule="*/30 * * * *", max_instances=1)
def ventes_amazon(event: scheduler_fn.ScheduledEvent) -> None:
    print(f"[Ventes Amazon] {_run_ventes_amazon()} nouvelle(s) vente(s)")


# Tous les jours à 15 h UTC : demande d'avis Amazon sur les commandes éligibles.
@scheduler_fn.on_schedule(schedule="0 15 * * *", max_instances=1)
def avis_amazon(event: scheduler_fn.ScheduledEvent) -> None:
    print(f"[Avis Amazon] demandes envoyées : {_run_avis_amazon()}")


def _run_purge_downloads(mois: int = 13) -> int:
    """Efface le journal `downloads` (IP + géoloc) au-delà de `mois` mois.

    La politique de confidentialité annonce « 13 mois au plus » : sans cette
    purge, l'IP de chaque téléchargement était gardée indéfiniment.
    """
    from datetime import timedelta
    db     = _get_db()
    limite = datetime.now(timezone.utc) - timedelta(days=round(mois * 30.44))
    total  = 0
    while True:
        docs = list(db.collection("downloads").where("ts", "<", limite).limit(400).stream())
        if not docs:
            return total
        batch = db.batch()
        for d in docs:
            batch.delete(d.reference)
        batch.commit()
        total += len(docs)


def _run_purge_assistant(mois: int = 12, collection: str = "assistant_reports") -> int:
    """Efface les documents de `collection` (demandes de l'assistant, demandes de
    fixture) au-delà de `mois` mois : la politique de confidentialité annonce
    « 12 mois au plus »."""
    db     = _get_db()
    limite = time.time() - mois * 30.44 * 86400
    total  = 0
    while True:
        docs = list(db.collection(collection).where("created_at", "<", limite).limit(400).stream())
        if not docs:
            return total
        batch = db.batch()
        for d in docs:
            batch.delete(d.reference)
        batch.commit()
        total += len(docs)


# Tous les jours à 3 h UTC : purge du journal des téléchargements (RGPD).
# ── Déclaration URSSAF mensuelle ──────────────────────────────────────────

# Google Sheet « URSSAF - Déclarations mensuelles (auto) » (Drive de Nicolas),
# partagé en écriture avec le compte de service des fonctions
# (880317301045-compute@developer.gserviceaccount.com). API Sheets activée
# sur mystrow-907be le 02/11/2026.
DECLARATION_SHEET_ID = "1fIqF3_FZeZlAZ_nFVv_35D1_0AACvWtUBUj7P8dEltM"


def _axonaut_get_page(path: str, page: int):
    """GET Axonaut avec l'en-tête `page` (que `_axonaut` n'envoie pas)."""
    req = urllib.request.Request(f"{AXONAUT_BASE}{path}", headers={
        "userApiKey": _axonaut_key(), "page": str(page)})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def _run_declaration(now: datetime | None = None, force: bool = False) -> dict:
    """Recalcule tous les mois écoulés de l'année, met à jour Firestore et le
    Sheet, envoie le mail du mois précédent (`force` = le renvoyer même s'il
    est déjà parti). Retourne le résultat du mois précédent.

    Idempotent : un mois déjà envoyé (`declarations/{AAAA-MM}.mail_envoye`)
    n'est pas renvoyé si la tâche est relancée.
    """
    now = now or datetime.now(timezone.utc)
    # Mois à déclarer = mois précédent. En janvier : décembre de l'an passé.
    y, m = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
    db  = _get_db()
    col = db.collection("declarations")
    known = {d.id: d.to_dict() or {} for d in db.get_all(
        [col.document(f"{y:04d}-{mm:02d}") for mm in range(1, 13)]) if d.exists}

    # Toute l'année est recalculée à chaque passage (une seule lecture
    # Axonaut) : un avoir ou un paiement saisi après coup est pris en compte,
    # et chaque onglet mensuel du Sheet est réécrit.
    todo = [(y, mm) for mm in range(1, m + 1)]

    computed = []
    stamp = now.strftime("%Y-%m-%d %H:%M UTC")
    # Une seule lecture Axonaut pour tous les mois à calculer : factures émises
    # depuis 12 mois avant le plus ancien, jusqu'à la fin du mois déclaré.
    inv = (declaration.fetch_month_invoices(
        _axonaut_get_page, y, m, lookback_months=12 + m - min(mm for _, mm in todo))
        if todo else [])
    for yy, mm in todo:
        res = declaration.compute_month(
            inv, yy, mm, AXONAUT_PRODUCT_INTERFACE, INTERFACE_PRIX_TTC, _PACK_PRIX_TTC)
        res["calcule_le"] = stamp
        computed.append(res)
        doc = {k: v for k, v in res.items() if k != "rows"}
        col.document(res["mois"]).set(doc, merge=True)
        known[res["mois"]] = {**known.get(res["mois"], {}), **doc}
        print(f"[Déclaration] {res['mois']} : service {res['service_ht']} € HT, "
              f"achat-revente {res['revente_ht']} € HT ({res['nb_factures']} factures)")

    sheet_url = f"https://docs.google.com/spreadsheets/d/{DECLARATION_SHEET_ID}/edit"
    try:
        # Tous les mois connus pour le récap ; seuls ceux calculés à l'instant
        # portent leurs lignes de détail (les autres onglets restent tels quels).
        fresh = {c["mois"]: c for c in computed}
        declaration.write_sheet(declaration.Sheet(DECLARATION_SHEET_ID),
                                [fresh.get(k, known[k]) for k in sorted(known)])
    except Exception as e:
        print(f"[Déclaration] ⚠️ Écriture du Sheet impossible : {e}")
        _alert_admin("⚠️ Déclaration URSSAF - tableau non mis à jour",
                     f"<p>Le Google Sheet n'a pas pu être écrit :</p><pre>{html_escape(str(e)[:800])}</pre>"
                     "<p>Les montants du mail restent justes (Firestore).</p>")

    key = f"{y:04d}-{m:02d}"
    cur = known.get(key, {})
    if cur.get("mail_envoye") and not force:
        print(f"[Déclaration] {key} déjà envoyée - pas de second mail")
        return cur
    year_docs = [v for k, v in known.items() if k.startswith(f"{y:04d}-")]
    cumul_s = round(sum(float(v.get("service_ht") or 0) for v in year_docs), 2)
    cumul_r = round(sum(float(v.get("revente_ht") or 0) for v in year_docs), 2)
    _alert_admin(
        f"📋 URSSAF {declaration.mois_label(y, m)} - service "
        f"{declaration._eur(cur.get('service_ht', 0))} · achat-revente "
        f"{declaration._eur(cur.get('revente_ht', 0))}",
        declaration.mail_html(cur, cumul_s, cumul_r, sheet_url))
    col.document(key).set({"mail_envoye": stamp}, merge=True)
    return cur


@scheduler_fn.on_schedule(schedule="0 8 1 * *", timezone="America/Guadeloupe",  # chaîne : ZoneInfo plante sous Windows (pas de tzdata) au déploiement
                          max_instances=1, timeout_sec=300)
def declaration_mensuelle(event: scheduler_fn.ScheduledEvent) -> None:
    res = _run_declaration()
    print(f"[Déclaration] terminé : {res.get('mois')} {res.get('total_ht')} € HT")


@scheduler_fn.on_schedule(schedule="0 3 * * *", max_instances=1)
def purge_journaux(event: scheduler_fn.ScheduledEvent) -> None:
    print(f"[Purge] {_run_purge_downloads()} téléchargement(s) de plus de 13 mois effacé(s)")
    print(f"[Purge] {_run_purge_assistant()} remontée(s) de l'assistant de plus de 12 mois effacée(s)")
    print(f"[Purge] {_run_purge_assistant(collection='fixture_requests')} demande(s) de fixture de plus de 12 mois effacée(s)")
    print(f"[Purge] {_run_purge_assistant(collection='crash_reports')} rapport(s) de plantage de plus de 12 mois effacé(s)")


# ── Plantages de l'appli : réception des rapports + bilan par mail (1er et 15) ──
import crash_rapport_http  # noqa: E402

crash_report, bilan_plantages = crash_rapport_http.creer(_get_db, _alert_admin)


# ── MyStrow Light : surveillance du relais live.mystrow.fr ──────────────────────
# Toutes les 5 min : /health du relais (Hetzner). Mail à l'admin après 2 échecs
# DE SUITE (≈ 10 min : un redémarrage du service ou un raté réseau ne réveille
# personne), puis un mail « rétabli » quand il répond de nouveau. État gardé
# dans monitoring/mystrow_up pour ne pas renvoyer l'alerte toutes les 5 min.
UP_HEALTH_URL = "https://live.mystrow.fr/health"
UP_ECHECS_AVANT_ALERTE = 2


def _up_sonder() -> tuple[bool, str]:
    import urllib.request
    dernier = ""
    for _ in range(2):                       # 2 essais rapprochés par passage
        try:
            with urllib.request.urlopen(UP_HEALTH_URL, timeout=10) as r:
                info = json.loads(r.read().decode() or "{}")
            if r.status == 200 and info.get("ok"):
                return True, f"{info.get('sessions', 0)} session(s), {info.get('telephones', 0)} téléphone(s)"
            dernier = f"réponse inattendue : HTTP {r.status} {info}"
        except Exception as e:
            dernier = f"{type(e).__name__} : {e}"
        time.sleep(3)
    return False, dernier[:300]


def _run_up_surveillance() -> str:
    ok, detail = _up_sonder()
    ref = _get_db().collection("monitoring").document("mystrow_up")
    etat = (ref.get().to_dict() or {})
    echecs = 0 if ok else int(etat.get("echecs", 0)) + 1
    alerte = bool(etat.get("alerte"))
    maj = {"echecs": echecs, "dernier": detail, "verifie_le": time.time()}
    if not ok and echecs >= UP_ECHECS_AVANT_ALERTE and not alerte:
        _alert_admin(
            "⚠ MyStrow Light : serveur live.mystrow.fr injoignable",
            f"<p>Le relais MyStrow Light ne répond plus depuis environ {echecs * 5} min.</p>"
            f"<p>Dernière erreur : {html_escape(detail)}</p>"
            "<p>Vérifier : <code>ssh -i ~/.ssh/mystrow_live root@37.27.153.144</code> puis "
            "<code>systemctl status mystrow-live caddy</code>. Console Hetzner si la machine elle-même ne répond pas.</p>")
        maj["alerte"], maj["depuis"] = True, time.time() - echecs * 300
    elif ok and alerte:
        duree = int((time.time() - float(etat.get("depuis") or time.time())) / 60)
        _alert_admin("✅ MyStrow Light : serveur rétabli",
                     f"<p>live.mystrow.fr répond de nouveau ({html_escape(detail)}). "
                     f"Panne d'environ {duree} min.</p>")
        maj["alerte"] = False
    ref.set(maj, merge=True)
    return ("OK " if ok else f"ÉCHEC n°{echecs} ") + detail


@scheduler_fn.on_schedule(schedule="*/5 * * * *", max_instances=1)
def up_surveillance(event: scheduler_fn.ScheduledEvent) -> None:
    print(f"[Up surveillance] {_run_up_surveillance()}")


# ── App Store : notifications serveur (V2) ───────────────────────────────────
# Apple POSTe {"signedPayload": "<JWS>"} à chaque événement (achat, remboursement…).
# Le JWS porte sa chaîne de certificats (x5c) : on exige que la racine soit
# EXACTEMENT « Apple Root CA - G3 » (empreinte épinglée), que chaque maillon soit
# signé par le suivant, puis on vérifie la signature ES256 avec la feuille.
# Sans ça, n'importe qui pourrait nous faire croire à une vente.
_APPLE_ROOT_G3_SHA256 = "63343abfb89a6a03ebb57e9b3f5fa7be7c4f5c756f3017b3a8c488c3653e9179"
_APPLE_BUNDLE_ID = "com.happlysas.mystrow"


def _apple_jws_decode(token: str) -> dict:
    import base64
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    import jwt as pyjwt

    header = pyjwt.get_unverified_header(token)
    if header.get("alg") != "ES256":
        raise ValueError(f"alg inattendu : {header.get('alg')}")
    chain = [x509.load_der_x509_certificate(base64.b64decode(c))
             for c in header.get("x5c") or []]
    if len(chain) != 3:
        raise ValueError("chaîne x5c incomplète")
    leaf, inter, root = chain
    if root.fingerprint(hashes.SHA256()).hex() != _APPLE_ROOT_G3_SHA256:
        raise ValueError("racine différente d'Apple Root CA - G3")
    now = datetime.now(timezone.utc)
    for cert, issuer in ((leaf, inter), (inter, root)):
        issuer.public_key().verify(cert.signature, cert.tbs_certificate_bytes,
                                   ec.ECDSA(cert.signature_hash_algorithm))
        if not (cert.not_valid_before_utc <= now <= cert.not_valid_after_utc):
            raise ValueError("certificat expiré")
    return pyjwt.decode(token, leaf.public_key(), algorithms=["ES256"],
                        options={"verify_aud": False})


_APPLE_TYPES = {
    "ONE_TIME_CHARGE": ("💶", "Nouvelle vente App Store"),
    "REFUND":          ("↩️", "Remboursement App Store"),
    "REFUND_REVERSED": ("💶", "Remboursement annulé (vente rétablie)"),
    "CONSUMPTION_REQUEST": ("❓", "Apple demande des infos sur une demande de remboursement"),
    "TEST":            ("🧪", "Notification de test App Store"),
}


@https_fn.on_request(max_instances=3, timeout_sec=30)
def appstore_notifications(req: https_fn.Request) -> https_fn.Response:
    """URL à déclarer dans App Store Connect › Informations sur l'app ›
    Notifications du serveur App Store (Production ET Sandbox, version 2)."""
    if req.method != "POST":
        return https_fn.Response("POST only", status=405)
    try:
        body = req.get_json(silent=True) or {}
        payload = _apple_jws_decode(body.get("signedPayload", ""))
    except Exception as e:
        print(f"[AppStore] Notification rejetée : {e}")
        return https_fn.Response("invalid", status=400)

    ntype = payload.get("notificationType", "")
    sous_type = payload.get("subtype") or ""
    uuid = payload.get("notificationUUID", "")
    data = payload.get("data") or {}
    env = data.get("environment", "")
    if data.get("bundleId") not in (None, _APPLE_BUNDLE_ID):
        print(f"[AppStore] bundleId inattendu : {data.get('bundleId')}")
        return https_fn.Response("ok")

    # Apple renvoie la même notification tant qu'on ne répond pas 200 :
    # une seule alerte par notificationUUID.
    if uuid:
        try:
            _get_db().collection("ventes_appstore").document(uuid).create({
                "type": ntype, "subtype": sous_type, "env": env, "recu_utc": time.time()})
        except Conflict:
            return https_fn.Response("ok")

    tx = {}
    if data.get("signedTransactionInfo"):
        try:
            tx = _apple_jws_decode(data["signedTransactionInfo"])
        except Exception as e:
            print(f"[AppStore] Transaction illisible : {e}")
    if uuid and tx:
        _get_db().collection("ventes_appstore").document(uuid).set({
            "produit": tx.get("productId", ""), "prix_milli": tx.get("price"),
            "devise": tx.get("currency", ""), "pays": tx.get("storefront", ""),
            "transaction": tx.get("transactionId", ""),
        }, merge=True)

    print(f"[AppStore] {ntype}/{sous_type} env={env} produit={tx.get('productId')} "
          f"prix={tx.get('price')} {tx.get('currency')} pays={tx.get('storefront')}")

    # Les autres types (renouvellements d'abonnement…) ne nous concernent pas.
    if ntype not in _APPLE_TYPES:
        return https_fn.Response("ok")
    emoji, titre = _APPLE_TYPES[ntype]
    bac = " [SANDBOX]" if env == "Sandbox" else ""
    prix = ""
    if tx.get("price") is not None:
        prix = f"{tx['price'] / 1000:.2f} {tx.get('currency', '')}".strip()
    quand = ""
    if tx.get("purchaseDate"):
        quand = datetime.fromtimestamp(tx["purchaseDate"] / 1000, timezone.utc).strftime("%d/%m/%Y %H:%M UTC")
    _alert_admin(
        f"{emoji} MyStrow - {titre}{bac}" + (f" ({prix}, {tx.get('storefront', '')})" if prix else ""),
        f"""
<h2>{titre}{bac}</h2>
<div class="box">Produit : <b>{html_escape(tx.get('productId', '-'))}</b><br>
Prix payé : <b>{html_escape(prix or '-')}</b> (TTC, avant commission Apple)<br>
Pays : {html_escape(tx.get('storefront', '-'))}<br>
Date : {html_escape(quand or '-')}<br>
Transaction : {html_escape(str(tx.get('transactionId', '-')))}</div>
<p>Type Apple : {html_escape(ntype)}{(' / ' + html_escape(sous_type)) if sous_type else ''}</p>""")
    return https_fn.Response("ok")


# ── MyStrow Light : ticket de session (téléphones du public) ────────────────────
# Le relais live.mystrow.fr ne connaît pas Firestore : MyStrow vient chercher ici
# un ticket signé (HMAC, secret partagé UP_TICKET_SECRET) qui dit combien de
# téléphones la session a le droit d'accueillir. Licence payée active → 50 ;
# compte en essai actif → 1 (aperçu, pas de show possible) ; sinon refus. Le relais REFUSE toute session
# sans ticket : pas de compte = pas de MyStrow Light.
_UP_CAP_LICENCE = 50
_UP_CAP_ESSAI = 1        # essai = aperçu sur 1 téléphone (25/11/2026 : réservé aux licences)
_UP_TICKET_S = 8 * 3600


def _up_ticket_signe(data: dict) -> str:
    import base64
    corps = base64.urlsafe_b64encode(
        json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")
    sig = hmac.new(_cfg("UP_TICKET_SECRET").encode(), corps.encode(),
                   hashlib.sha256).hexdigest()
    return f"{corps}.{sig}"


@https_fn.on_request(max_instances=5, timeout_sec=15)
def up_ticket(req: https_fn.Request) -> https_fn.Response:
    if req.method != "POST":
        return https_fn.Response("POST only", status=405)
    if not _cfg("UP_TICKET_SECRET"):
        return https_fn.Response(json.dumps({"error": "not_configured"}), status=503,
                                 content_type="application/json")
    # Jeton dans le CORPS (comme create_portal_session) : l'en-tête Authorization
    # n'arrive pas intact derrière Cloud Run (401 alors que le jeton est valide).
    _ensure_init()
    body = req.get_json(silent=True) or {}
    jeton = str(body.get("id_token") or "")
    if not jeton and req.headers.get("Authorization", "").startswith("Bearer "):
        jeton = req.headers["Authorization"][7:]
    try:
        _tok = auth.verify_id_token(jeton)
        uid, adresse_compte = _tok["uid"], str(_tok.get("email") or "")
    except Exception as e:
        print(f"[Up] jeton refusé : {type(e).__name__} {str(e)[:150]}")
        return https_fn.Response(json.dumps({"error": "unauthorized"}), status=401,
                                 content_type="application/json")
    # Licence payée active → 50 ; essai en cours → 1 (aperçu) ; sinon (essai ou licence
    # expirés, pas de document) → refusé : pas de session MyStrow Light.
    cap, plan = 0, ""
    try:
        snap = _get_db().collection("licenses").document(uid).get()
        lic = snap.to_dict() if snap.exists else {}
        actif = float(lic.get("expiry_utc") or 0) > time.time()
        if lic.get("plan") == "license" and actif:
            cap, plan = _UP_CAP_LICENCE, "license"
        elif lic.get("plan") == "trial" and actif:
            cap, plan = _UP_CAP_ESSAI, "trial"
    except Exception as e:
        print(f"[Up] lecture licence {uid} : {e}")
        return https_fn.Response(json.dumps({"error": "unavailable"}), status=503,
                                 content_type="application/json")
    # Pass événement : 500 ou 1000 téléphones pendant 24 h, même sans licence. Il ne
    # démarre qu'au lancement réel d'une session (« demarrage »), jamais à la
    # simple ouverture de la fenêtre MyStrow Light.
    pass_info = {"etat": "", "fin": 0, "cap": 0}
    try:
        pass_info = _pass_light_du_compte(uid, adresse_compte, bool(body.get("demarrage")))
    except Exception as e:
        print(f"[Up] lecture pass {uid} : {e}")
    if pass_info["etat"] == "actif":
        cap = max(cap, int(pass_info.get("cap") or _PASS_LIGHT_CAP))
        plan = plan or "pass"
    elif pass_info["etat"] == "dispo" and not cap:
        # Pass acheté sans licence, pas encore démarré : on laisse lancer la
        # session (le pass démarre à ce moment-là, cf. « demarrage »).
        cap, plan = _UP_CAP_ESSAI, "pass_dispo"
    if not cap:
        print(f"[Up] refus {uid} : ni licence ni essai actifs")
        return https_fn.Response(json.dumps({"error": "no_licence"}), status=403,
                                 content_type="application/json")
    exp = int(time.time()) + _UP_TICKET_S
    data = {"uid": uid, "cap": cap, "exp": exp}
    # Licence payée : QR PERMANENT (imprimable à l'avance). Le code est dérivé
    # du uid par HMAC : stable, impossible à deviner, et c'est le ticket signé
    # qui autorise ce compte - et lui seul - à ouvrir la session de ce code.
    sid_fixe = _up_sid_fixe(uid) if plan == "license" else ""
    if sid_fixe:
        data["sid"] = sid_fixe
    ticket = _up_ticket_signe(data)
    print(f"[Up] ticket {uid} plan={plan} cap={cap} fixe={bool(sid_fixe)}")
    return https_fn.Response(json.dumps({"ticket": ticket, "cap": cap, "plan": plan, "exp": exp,
                                         "sid": sid_fixe, "pass": pass_info}),
                             content_type="application/json")


def _up_sid_fixe(uid: str) -> str:
    """10 caractères sans ambiguïté (pas de 0/O/1/l). Les sessions d'essai ont
    8 caractères : les deux familles ne peuvent pas se télescoper."""
    alpha = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    h = int.from_bytes(hmac.new(_cfg("UP_TICKET_SECRET").encode(), f"sid:{uid}".encode(),
                                hashlib.sha256).digest(), "big")
    out = ""
    for _ in range(10):
        h, r = divmod(h, len(alpha))
        out += alpha[r]
    return out
