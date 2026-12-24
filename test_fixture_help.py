"""Formulaire « Je n'arrive pas à créer ma fixture » : app et contrôle serveur."""
import base64
import importlib.util
import os
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QMessageBox

_app = QApplication.instance() or QApplication([])
import fixture_help as fh
import firebase_client as fc
import license_manager as lm

_p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "functions", "fixture_request.py")
_s = importlib.util.spec_from_file_location("srv_fixture_request", _p)
srv = importlib.util.module_from_spec(_s)
_s.loader.exec_module(srv)

fh._account_mail = lambda: "test"
TABLE = "CH1 0-255 Pan\nCH2 0-255 Tilt"


def _refus(body):
    try:
        srv.clean(body)
    except srv.Refus as e:
        return e.code
    return ""


def _body(**kw):
    return {"manufacturer": "Marque", "model": "Spot", "channels": 14, "table": TABLE, **kw}


def _img():
    p = os.path.join(tempfile.mkdtemp(), "notice.png")
    i = QImage(3000, 200, QImage.Format_ARGB32)
    i.fill(0)
    assert i.save(p)
    return p


def _rempli():
    d = fh.FixtureHelpDialog()
    d._mfr.setText("Marque")
    d._model.setText("Spot")
    d._channels.setValue(14)
    return d


def test_envoyer_grise_sans_tableau():
    d = _rempli()
    assert not d._btn_send.isEnabled()
    d._table.setPlainText(TABLE)
    assert d._btn_send.isEnabled()
    d._table.clear()
    d.add_paths([_img()])
    assert d._btn_send.isEnabled()
    d._remove()
    assert not d._btn_send.isEnabled()


def test_fichiers():
    f = fh.prepare_file(_img())
    img = QImage.fromData(f["data"])
    assert f["name"] == "notice.jpg" and img.width() == 2400
    assert img.pixelColor(5, 5).red() > 250          # transparence sur fond blanc
    faux = os.path.join(tempfile.mkdtemp(), "a.pdf")
    with open(faux, "wb") as h:
        h.write(b"MZ")
    d = _rempli()
    d.add_paths([faux])
    assert not d._files and d._status.text()
    d.add_paths([_img() for _ in range(4)])
    assert len(d._files) == 3


def _envoi(reponse):
    vus, infos = [], []
    old = fc.send_fixture_request, lm._get_fresh_token, QMessageBox.information
    fc.send_fixture_request = lambda p, t: (vus.append(p), reponse)[1]
    lm._get_fresh_token = lambda: "jeton"
    QMessageBox.information = lambda *a: infos.append(a)
    try:
        d = _rempli()
        d.add_paths([_img()])
        d._send()
        assert not d._btn_send.isEnabled()
        d.reject()                                    # sans effet pendant l'envoi
        loop = QEventLoop()
        t = QTimer()
        t.timeout.connect(lambda: d._sender is None and loop.quit())
        t.start(10)
        QTimer.singleShot(5000, loop.quit)
        loop.exec()
        t.stop()
        assert d._sender is None
        return d, vus, infos
    finally:
        fc.send_fixture_request, lm._get_fresh_token, QMessageBox.information = old


def test_envoi_reussi_accepte_par_le_serveur():
    d, vus, infos = _envoi("")
    assert infos and d.result() == 1
    propre, fichiers = srv.clean(vus[0])
    assert propre["channels"] == 14 and fichiers[0]["name"] == "notice.jpg"


def test_echec_garde_le_formulaire():
    d, _, infos = _envoi("quota")
    assert not infos and d._mfr.text() == "Marque" and len(d._files) == 1
    assert d._status.text() == fh.tr("fh_err_quota")


def test_serveur_refuse():
    def b64(b):
        return base64.b64encode(b).decode()
    assert _refus(_body()) == ""
    assert _refus(_body(table="")) == "no_table"
    assert _refus(_body(model="")) == "missing"
    assert _refus(_body(channels=600)) == "missing"
    assert _refus([]) == "json"
    assert _refus(_body(files=[{"name": "a.pdf", "data": b64(b"MZ")}])) == "files"
    gros = b64(b"%PDF-" + b"0" * srv.MAX_FILES_BYTES)
    assert _refus(_body(files=[{"name": "a", "data": gros}])) == "too_big"
    assert srv.clean(_body(link="javascript:x"))[0]["link"] == ""


def test_mail_echappe_et_quota():
    d, _ = srv.clean(_body(model="<script>\nBcc: x", comment="<b>"))
    sujet, html = srv.build_email(d, "test")
    assert "\n" not in sujet and "<script>" not in html and "&lt;b&gt;" in html
    t = []
    for i in range(3):
        t = srv.take_quota(t, 1000 + i)
    assert srv.take_quota(t, 1010) is None
    assert srv.take_quota(t, 1010 + srv.WEEK) == [1010 + srv.WEEK]


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
            print("OK", n)
