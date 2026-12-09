"""Enregistre un n° de suivi comme MyStrowFan (même CF, même clé de poste).

    python suivi_fanny.py                       # liste les commandes à expédier
    python suivi_fanny.py MS-XXXX 5Y00609735822 [colissimo]

Passe par boitier_expeditions/expedier : mail au client, stock et 15 € de
Fanny exactement comme si elle l'avait saisi dans l'app.
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

URL = "https://us-central1-mystrow-907be.cloudfunctions.net/boitier_expeditions"
CFG = Path(os.environ.get("APPDATA", Path.home())) / "MyStrowFan" / "config.json"


def appel(**body):
    cle = json.loads(CFG.read_text(encoding="utf-8"))["cle"]
    req = urllib.request.Request(URL, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "X-Poste-Key": cle})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read() or b"{}")


def main():
    if len(sys.argv) < 3:
        rep = appel(action="liste")
        if not rep.get("ok"):
            sys.exit(f"Erreur : {rep}")
        for c in rep.get("commandes") or []:
            if not c.get("packages"):
                print(c["id"], "|", (c.get("adresse") or {}).get("name") or c.get("email"))
        return
    order_id, suivi = sys.argv[1], re.sub(r"[^A-Z0-9]", "", sys.argv[2].upper())
    transp = sys.argv[3] if len(sys.argv) > 3 else "colissimo"
    rep = appel(action="expedier", order_id=order_id, transporteur=transp, suivi=suivi)
    print("OK" if rep.get("ok") else "Erreur", "→", order_id, transp, suivi,
          "" if rep.get("ok") else rep.get("error"))


if __name__ == "__main__":
    main()
