"""Cloud Functions des rapports de plantage. Dans main.py :

    import crash_rapport_http
    crash_report, bilan_plantages = crash_rapport_http.creer(_get_db, _alert_admin)
"""
import json
import time
from datetime import datetime, timezone

from firebase_admin import auth, firestore
from firebase_functions import https_fn, scheduler_fn

import crash_rapport

_H = {"Content-Type": "application/json"}


def _rep(code, **corps):
    return https_fn.Response(json.dumps(corps), status=code, headers=_H)


def creer(get_db, alerter):

    @https_fn.on_request(max_instances=5, timeout_sec=30)
    def crash_report(req: https_fn.Request) -> https_fn.Response:
        """POST - un rapport préparé par crash_report.py (app), avec le jeton du
        compte. 400 / 413 : l'app jette le rapport ; tout autre échec : elle le
        garde pour le lancement suivant."""
        if req.method != "POST":
            return _rep(405, ok=False, error="methode")
        db = get_db()
        entete = req.headers.get("Authorization", "")
        try:
            compte = auth.verify_id_token(entete[7:] if entete.startswith("Bearer ") else "")
            uid = compte["uid"]
        except Exception:
            return _rep(403, ok=False, error="token")
        brut = req.get_data() or b""
        if len(brut) > crash_rapport.MAX_OCTETS:
            return _rep(413, ok=False, error="trop gros")
        try:
            rapport = crash_rapport.nettoyer(json.loads(brut))
        except ValueError:
            rapport = None
        if rapport is None:
            return _rep(400, ok=False, error="rapport")
        try:
            jour = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            qref = db.collection("crash_quota").document(uid)

            @firestore.transactional
            def _prendre(transaction):
                q = qref.get(transaction=transaction).to_dict() or {}
                deja = int(q.get("count", 0) or 0) if q.get("day") == jour else 0
                if deja >= crash_rapport.PAR_JOUR:
                    return False
                transaction.set(qref, {"day": jour, "count": deja + 1})
                return True

            if not _prendre(db.transaction()):
                return _rep(429, ok=False, error="quota")
            db.collection("crash_reports").add({
                **rapport, "uid": uid, "email": compte.get("email", ""),
                "created_at": time.time()})
            print(f"[crash_report] {rapport['genre']} {rapport['sig']} v{rapport['version']}")
            return _rep(200, ok=True)
        except Exception as exc:
            print(f"[crash_report] ERREUR: {exc}")
            return _rep(500, ok=False, error="serveur")

    @scheduler_fn.on_schedule(schedule="0 8 1,15 * *", timezone="America/Guadeloupe",
                              max_instances=1, timeout_sec=120)
    def bilan_plantages(event: scheduler_fn.ScheduledEvent) -> None:
        """Le 1er et le 15 : bilan depuis le mail précédent, même sans plantage
        (un silence voudrait dire que la remontée est cassée)."""
        faire_bilan(get_db(), alerter)

    return crash_report, bilan_plantages


def faire_bilan(db, alerter, maintenant=None) -> str:
    maintenant = maintenant or time.time()
    etat = db.collection("monitoring").document("crash_bilan")
    depuis = float((etat.get().to_dict() or {}).get("fait") or maintenant - 16 * 86400)
    docs = (db.collection("crash_reports").where("created_at", ">=", depuis)
            .order_by("created_at", direction=firestore.Query.DESCENDING).limit(1000).stream())
    sujet, html = crash_rapport.bilan(
        [d.to_dict() for d in docs],
        datetime.fromtimestamp(depuis, timezone.utc).strftime("%d/%m/%Y"))
    alerter(sujet, html)
    etat.set({"fait": maintenant})    # après l'envoi : un échec est repris au bilan suivant
    print(f"[bilan_plantages] {sujet}")
    return sujet
