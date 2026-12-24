"""
Demandes de fixture : « Je n'arrive pas à créer ma fixture » (Patch DMX).

Logique pure de la Cloud Function (cf. fixture_request_http.py), testable sans
Firebase : contrôle du formulaire, quota, mail.

Les fichiers (photo ou PDF de la notice) ne sont PAS gardés en base : ils partent
en pièce jointe du mail. Firestore ne garde que le texte de la demande.
"""
import base64
import binascii
import json
import re
import urllib.request
from email.utils import parseaddr
from html import escape

MAX_BODY_BYTES = 12 * 1024 * 1024     # base64 compris
MAX_FILES_BYTES = 8 * 1024 * 1024     # fichiers décodés, au total
MAX_FILES = 3
MIN_TABLE_CHARS = 20
WEEKLY_REQUESTS = 3
WEEK = 7 * 86400

# Le type est lu dans le CONTENU : l'extension annoncée ne prouve rien, et ces
# fichiers finissent dans une boîte mail où quelqu'un les ouvre.
_MAGIC = ((b"%PDF-", "pdf"), (b"\xff\xd8\xff", "jpg"),
          (b"\x89PNG\r\n\x1a\n", "png"))


class Refus(Exception):
    """Demande refusée : `code` est renvoyé à l'app, qui le traduit."""
    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code, self.status = code, status


def _txt(v, n: int, multiligne: bool = False) -> str:
    s = v.replace("\r\n", "\n") if isinstance(v, str) else ""
    if multiligne:
        s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", s)
    else:
        s = re.sub(r"[\x00-\x1f\x7f]+", " ", s)
    return s.strip()[:n]


def _files(raw) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_FILES:
        raise Refus("files")
    out, total = [], 0
    for i, f in enumerate(raw, start=1):
        if not isinstance(f, dict) or not isinstance(f.get("data"), str):
            raise Refus("files")
        try:
            data = base64.b64decode(f["data"], validate=True)
        except (binascii.Error, ValueError):
            raise Refus("files")
        ext = next((e for m, e in _MAGIC if data.startswith(m)), None)
        if ext is None:
            raise Refus("files")
        total += len(data)
        if total > MAX_FILES_BYTES:
            raise Refus("too_big", 413)
        base = str(f.get("name") or "").replace("\\", "/").rsplit("/", 1)[-1]
        base = re.sub(r"[^\w\- ]+", "_", base.rsplit(".", 1)[0]).strip()[:60]
        out.append({"name": f"{base or f'notice_{i}'}.{ext}", "data": data})
    return out


def clean(body) -> tuple:
    """(demande nettoyée, fichiers). Lève Refus si un champ obligatoire manque."""
    if not isinstance(body, dict):
        raise Refus("json")
    try:
        channels = int(body.get("channels") or 0)
    except (TypeError, ValueError):
        channels = 0
    link = _txt(body.get("link"), 500)
    if not re.match(r"https?://", link, re.I):
        link = ""
    d = {
        "manufacturer": _txt(body.get("manufacturer"), 80),
        "model":        _txt(body.get("model"), 120),
        "channels":     channels,
        "table":        _txt(body.get("table"), 20000, True),
        "link":         link,
        "comment":      _txt(body.get("comment"), 3000, True),
        "app_version":  _txt(body.get("app_version"), 20),
        "app_lang":     _txt(body.get("app_lang"), 5),
        "os":           _txt(body.get("os"), 40),
    }
    if not d["manufacturer"] or not d["model"] or not 1 <= channels <= 512:
        raise Refus("missing")
    files = _files(body.get("files"))
    # Le tableau des canaux est tout l'intérêt de la demande.
    if not files and len(d["table"]) < MIN_TABLE_CHARS:
        raise Refus("no_table")
    d["files"] = [f["name"] for f in files]
    return d, files


def take_quota(times, now: float):
    """Horodatages à enregistrer, ou None si le quota de la semaine est épuisé."""
    keep = [t for t in (times or []) if isinstance(t, (int, float)) and now - t < WEEK]
    return None if len(keep) >= WEEKLY_REQUESTS else keep + [now]


def build_email(d: dict, reply_to: str) -> tuple:
    """(sujet, HTML). Tout ce qui vient du formulaire est échappé."""
    def e(v):
        return escape(str(v))
    rows = [("Fixture", f"{d['manufacturer']} {d['model']}"),
            ("Mode", f"{d['channels']} canaux"),
            ("Compte", reply_to), ("Lien", d["link"] or "-"),
            ("Fichiers", ", ".join(d["files"]) or "-"),
            ("Version", f"{d['app_version']} · {d['app_lang']} · {d['os']}")]
    html = "<h2>Demande de fixture</h2><table cellpadding='6'>" + "".join(
        f"<tr><td><b>{e(k)}</b></td><td>{e(v)}</td></tr>" for k, v in rows) + "</table>"
    for titre, cle in (("Tableau des canaux", "table"), ("Ce qui ne va pas", "comment")):
        if d[cle]:
            html += f"<h3>{titre}</h3><pre style='white-space:pre-wrap'>{e(d[cle])}</pre>"
    return f"[Fixture] {d['manufacturer']} {d['model']} - {d['channels']}CH", html


def send(api_key: str, sender: str, to: str, reply_to: str, d: dict, files: list) -> None:
    """Mail par l'API Brevo, avec pièces jointes et réponse directe au demandeur.
    Lève une exception si le mail ne part pas : la demande ne doit pas se perdre."""
    if not api_key or not to:
        raise RuntimeError("envoi de mail non configuré")
    nom, adresse = parseaddr(sender)
    subject, html = build_email(d, reply_to)
    corps = {"sender": {"email": adresse, "name": nom or "Support"},
             "to": [{"email": to}], "subject": subject, "htmlContent": html}
    if reply_to:
        corps["replyTo"] = {"email": reply_to}
    if files:
        corps["attachment"] = [{"name": f["name"],
                                "content": base64.b64encode(f["data"]).decode()}
                               for f in files]
    req = urllib.request.Request(
        "https://api.brevo.com/v3/smtp/email",
        data=json.dumps(corps).encode("utf-8"), method="POST",
        headers={"api-key": api_key, "content-type": "application/json",
                 "accept": "application/json",
                 # L'agent par défaut de Python est refusé (Cloudflare, 1010).
                 "User-Agent": "Mozilla/5.0 (compatible)"})
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()
