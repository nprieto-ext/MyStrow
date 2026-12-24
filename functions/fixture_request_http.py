"""
Cloud Function `fixture_request` : POST /fixture_request (compte requis).

Contrôle le formulaire, l'envoie par mail avec ses pièces jointes, puis en garde
le texte dans `fixture_requests`. Destinataire : variable FIXTURE_REQUEST_TO,
à défaut l'adresse d'expédition (SMTP_FROM).

Pour l'activer, une ligne dans main.py, avec les autres imports :
    from fixture_request_http import fixture_request
"""
import json
import os
import time
from email.utils import parseaddr

import firebase_admin
from firebase_admin import auth, firestore
from firebase_functions import https_fn

import fixture_request as fr


def _rep(code: str, status: int) -> https_fn.Response:
    corps = {"ok": False, "error": code} if code else {"ok": True}
    return https_fn.Response(json.dumps(corps), status=status,
                             headers={"Content-Type": "application/json"})


@https_fn.on_request(max_instances=3, timeout_sec=60, memory=512)
def fixture_request(req: https_fn.Request) -> https_fn.Response:
    if req.method != "POST":
        return _rep("method", 405)
    if not firebase_admin._apps:
        firebase_admin.initialize_app()
    bearer = req.headers.get("Authorization", "")
    if not bearer.startswith("Bearer "):
        return _rep("auth", 403)
    try:
        decoded = auth.verify_id_token(bearer[len("Bearer "):])
        uid, email = decoded["uid"], decoded.get("email", "")
    except Exception as e:
        print(f"[fixture_request] Token invalide : {e}")
        return _rep("auth", 403)

    if (req.content_length or 0) > fr.MAX_BODY_BYTES:
        return _rep("too_big", 413)
    raw = req.get_data() or b"{}"
    if len(raw) > fr.MAX_BODY_BYTES:
        return _rep("too_big", 413)
    try:
        demande, fichiers = fr.clean(json.loads(raw))
    except fr.Refus as e:
        return _rep(e.code, e.status)
    except ValueError:
        return _rep("json", 400)

    now = time.time()
    try:
        db = firestore.client()
        qref = db.collection("fixture_request_quota").document(uid)

        @firestore.transactional
        def _take(transaction):
            snap = qref.get(transaction=transaction)
            times = fr.take_quota((snap.to_dict() or {}).get("times")
                                  if snap.exists else [], now)
            if times is None:
                return False
            transaction.set(qref, {"times": times})
            return True

        if not _take(db.transaction()):
            return _rep("quota", 429)
        try:
            expediteur = os.environ.get("SMTP_FROM", "")
            fr.send(os.environ.get("BREVO_API_KEY", "").strip(), expediteur,
                    os.environ.get("FIXTURE_REQUEST_TO", "").strip()
                    or parseaddr(expediteur)[1],
                    email, demande, fichiers)
        except Exception:
            # Rien n'est parti : ne pas décompter cette demande.
            qref.update({"times": firestore.ArrayRemove([now])})
            raise
    except Exception as exc:
        print(f"[fixture_request] ERREUR: {exc}")
        return _rep("send", 502)

    # Le mail est parti : un raté ici ne doit pas faire renvoyer la demande.
    try:
        db.collection("fixture_requests").add(
            {**demande, "uid": uid, "email": email, "created_at": now, "status": "todo"})
    except Exception as exc:
        print(f"[fixture_request] non archivée : {exc}")
    return _rep("", 200)
