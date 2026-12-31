"""
crash_ui.py - Question au client et envoi des rapports de plantage.

La question n'est posée qu'une fois, après un vrai plantage : « oui » vaut pour
les suivants, qui partent alors sans rien demander. Réglage dans le menu À propos.
"""
import time

from PySide6.QtCore import QObject, QThread, QTimer, Qt, Signal
from PySide6.QtWidgets import QApplication, QMessageBox

import crash_report as cr
from i18n import tr

_ATTENTE_LANCEMENT_S = 8


class _Travail(QThread):
    """Complète les rapports (journal système), puis les envoie si c'est permis."""
    plantage = Signal()              # un vrai plantage attend l'accord du client

    def run(self):
        try:
            lot = [(c, cr.completer(c, r)) for c, r in cr.rapports()]
            if not lot:
                return
            if cr.accord() is None:
                if any(cr.est_plantage(r) for _c, r in lot):
                    self.plantage.emit()
                return
            if cr.accord() is True:
                self._envoyer(lot)
        except Exception as exc:
            print(f"[Plantage] rapport reporté : {exc}")

    def _envoyer(self, lot):
        from license_manager import _get_fresh_token
        import firebase_client as fc
        from i18n import get_language
        token = _get_fresh_token()
        if not token:
            return                    # pas de compte ou pas de réseau : prochain lancement
        for chemin, r in lot:
            if cr.accord() is not True:
                return
            code = fc.send_crash_report({**r, "langue": get_language()}, token)
            if code in (200, 400, 413):   # reçu, ou refusé pour de bon
                cr.supprimer(chemin)
            else:
                print(f"[Plantage] envoi reporté : {code}")
                return


def _boite(parent=None) -> QMessageBox:
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Information)
    box.setWindowTitle("MyStrow")
    box.setText(tr("crash_titre"))
    box.setInformativeText(tr("crash_texte"))
    box._oui = box.addButton(tr("crash_oui"), QMessageBox.AcceptRole)
    box._non = box.addButton(tr("crash_non"), QMessageBox.RejectRole)
    box.setDefaultButton(box._oui)
    box.setEscapeButton(box._non)
    return box


def _attendre(app, travail, secondes):
    fin = time.monotonic() + secondes
    while travail.isRunning() and time.monotonic() < fin:
        app.processEvents()
        time.sleep(0.02)


def avant_chargement(app, splash):
    """MyStrow a planté pendant son lancement précédent : il risque de replanter
    avant d'afficher sa fenêtre. On demande et on envoie donc tout de suite."""
    try:
        if not any(r.get("phase") == "demarrage" and r.get("genre") != "erreur"
                   for _c, r in cr.rapports()) or cr.accord() is False:
            return
        app._crash_travail = travail = _Travail()
        demande = []
        travail.plantage.connect(lambda: demande.append(1))
        travail.start()
        _attendre(app, travail, _ATTENTE_LANCEMENT_S)
        app.processEvents()
        if demande and cr.accord() is None:
            splash.hide()
            box = _boite()
            box.exec()
            cr.definir_accord(box.clickedButton() is box._oui)
            splash.show()
            if cr.accord():
                travail.wait(1000)
                travail.start()
                _attendre(app, travail, _ATTENTE_LANCEMENT_S)
    except Exception as exc:
        print(f"[Plantage] {exc}")


class Suivi(QObject):
    """Une fois la fenêtre affichée : battement de cœur, question, envoi."""

    def __init__(self, fenetre):
        super().__init__(fenetre)
        self._fenetre = fenetre
        self._box = None
        # Gardé par l'application et non par la fenêtre : un QThread détruit
        # pendant qu'il tourne ferait… planter MyStrow à la fermeture.
        app = QApplication.instance()
        t = getattr(app, "_crash_travail", None)
        self._travail = app._crash_travail = t or _Travail()
        self._travail.plantage.connect(self._demander)
        app.aboutToQuit.connect(lambda: self._travail.wait(3000))
        self._coeur = QTimer(self)
        self._coeur.timeout.connect(cr.battement)
        self._coeur.start(30_000)
        QTimer.singleShot(5000, self.verifier)

    def verifier(self):
        if not self._travail.isRunning():
            self._travail.start()

    def _demander(self):
        if self._box is not None or cr.accord() is not None:
            return
        # Pas de fenêtre bloquante : après un plantage en plein show, le client
        # doit pouvoir relancer sa lumière sans répondre.
        self._box = _boite(self._fenetre)
        self._box.setWindowModality(Qt.NonModal)
        self._box.setAttribute(Qt.WA_ShowWithoutActivating)
        self._box.buttonClicked.connect(self._repondu)
        self._box.show()

    def _repondu(self, bouton):
        self.regler(bouton is self._box._oui)
        self._box.deleteLater()
        self._box = None

    def regler(self, oui: bool):
        cr.definir_accord(oui)
        action = getattr(self._fenetre, "_action_plantages", None)
        if action is not None:
            action.setChecked(oui)
        if oui:
            # Le thread qui vient de poser la question peut encore se terminer.
            QTimer.singleShot(300, self.verifier)


def demarrer(fenetre):
    if cr.actif():
        fenetre._crash_suivi = Suivi(fenetre)
    cr.pret()


def regler_depuis_menu(fenetre, oui: bool):
    suivi = getattr(fenetre, "_crash_suivi", None)
    if suivi is not None:
        suivi.regler(oui)
    else:
        cr.definir_accord(oui)
