"""Crée la commande DÉMO Sonovente / MSC Distribution, expédiée par Fanny.

    python tools_demo_msc.py          # aperçu, n'écrit rien
    python tools_demo_msc.py --go     # crée la commande

Pack 1 an (Pack Pro), gratuit (amount_ttc 0, demo: True), statut a_expedier +
expediteur fanny ⇒ visible dans l'onglet Expéditions de MyStrowFan. Aucun mail
n'est envoyé à la création ; quand Fanny saisit le n° de suivi, Nikita reçoit
le mail « Votre pack a été expédié » (adresse aussi utile sur l'étiquette
Colissimo pour les avis de passage).
"""
import os
import sys
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

here = os.path.dirname(os.path.abspath(__file__))
for line in open(os.path.join(here, ".env"), encoding="utf-8"):
    if "=" in line and not line.lstrip().startswith("#"):
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"'))
sys.path.insert(0, here)

try:
    import firebase_functions  # noqa: F401
except ImportError:
    import types

    class _Coquille:
        def __getattr__(self, _nom):
            return _Coquille()

        def __call__(self, *a, **k):
            if len(a) == 1 and callable(a[0]) and not k:
                return a[0]
            return _Coquille()

    ff = types.ModuleType("firebase_functions")
    for sous in ("https_fn", "scheduler_fn", "firestore_fn", "options", "params",
                 "storage_fn", "pubsub_fn", "tasks_fn", "identity_fn"):
        setattr(ff, sous, _Coquille())
        sys.modules[f"firebase_functions.{sous}"] = getattr(ff, sous)
    sys.modules["firebase_functions"] = ff

import main  # noqa: E402

ORDER_ID = "MS-DEMO-MSC-" + time.strftime("%Y%m%d")
DOC = {
    "status":      "a_expedier",
    "expediteur":  "fanny",
    "plan":        "pack_1a",
    "quantity":    1,
    "amount_ttc":  0,
    "demo":        True,
    "motif":       "Démo revendeur Sonovente / MSC Distribution (gratuit)",
    "email":       "npleshak@msc-distribution.com",
    "lang":        "fr",
    "created_utc": time.time(),
    "address": {
        "name":        "MSC Distribution - à l'att. de Nikita Pleshak",
        "line1":       "7 avenue du 1er Mai",
        "line2":       "",
        "postal_code": "91120",
        "city":        "Palaiseau",
        "country":     "FR",
        "phone":       "+33662116421",
    },
}

ref = main._get_db().collection("boitier_commandes").document(ORDER_ID)
if ref.get().exists:
    sys.exit(f"{ORDER_ID} existe déjà : rien fait")
print(ORDER_ID)
for k, v in DOC.items():
    print(f"  {k}: {v}")
if "--go" not in sys.argv:
    sys.exit("\nAperçu seulement. Relancer avec --go pour créer la commande.")
ref.set(DOC)
print(f"\nOK : {ORDER_ID} créée, visible dans MyStrowFan › Expéditions")
