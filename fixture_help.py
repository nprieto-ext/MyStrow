"""
« Je n'arrive pas à créer ma fixture » : formulaire d'aide du Patch DMX.

Le client donne la marque, le modèle, le nombre de canaux et surtout le TABLEAU
DES CANAUX (photo, PDF ou texte collé) : sans lui, personne ne peut créer la
fiche, d'où le bouton Envoyer grisé tant qu'il manque. La demande part par la
Cloud Function `fixture_request`, qui revérifie tout et nous l'envoie par mail.
"""
import base64
import os
import sys

from PySide6.QtCore import Qt, QThread, Signal, QBuffer, QByteArray, QIODevice
from PySide6.QtGui import QFont, QImage, QImageReader, QPainter
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QMessageBox, QPushButton, QSpinBox, QTextEdit, QVBoxLayout,
)

from i18n import tr, get_language

MAX_FILES = 3
MAX_FILES_BYTES = 8 * 1024 * 1024
MIN_TABLE_CHARS = 20
_MAX_SIDE = 2400          # largement lisible pour un tableau de notice
_EXTS = (".pdf", ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")


def _jpeg(img: QImage) -> bytes:
    if max(img.width(), img.height()) > _MAX_SIDE:
        img = img.scaled(_MAX_SIDE, _MAX_SIDE, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    if img.hasAlphaChannel():
        # Le JPEG n'a pas de transparence : une capture sortirait sur fond noir.
        fond = QImage(img.size(), QImage.Format_RGB32)
        fond.fill(Qt.white)
        p = QPainter(fond)
        p.drawImage(0, 0, img)
        p.end()
        img = fond
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "JPEG", 85)
    return bytes(ba.data())


def prepare_file(path: str) -> dict:
    """{name, data} prêt à partir. Lève ValueError (message traduit)."""
    name = os.path.basename(path)
    if path.lower().endswith(".pdf"):
        try:
            if os.path.getsize(path) > MAX_FILES_BYTES:
                raise ValueError(tr("fh_err_too_big"))
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            data = b""
        if not data.startswith(b"%PDF-"):
            raise ValueError(tr("fh_err_file", name=name))
        return {"name": name, "data": data}
    reader = QImageReader(path)
    reader.setDecideFormatFromContent(True)
    reader.setAutoTransform(True)      # photo de téléphone : garder le bon sens
    img = reader.read()
    if img.isNull():
        raise ValueError(tr("fh_err_file", name=name))
    return {"name": os.path.splitext(name)[0] + ".jpg", "data": _jpeg(img)}


def _account_mail() -> str:
    try:
        import license_manager as lm
        return (lm._load_account(lm.get_machine_id()) or {}).get("email", "") or ""
    except Exception:
        return ""


class _Sender(QThread):
    result = Signal(str)       # "" = envoyé, sinon code d'erreur

    def __init__(self, payload: dict):
        super().__init__()
        self._payload = payload

    def run(self):
        try:
            from license_manager import _get_fresh_token
            import firebase_client as fc
            token = _get_fresh_token()
            if not token:
                self.result.emit("auth")
                return
            files = [{"name": f["name"], "data": base64.b64encode(f["data"]).decode()}
                     for f in self._payload["files"]]
            self.result.emit(fc.send_fixture_request(
                {**self._payload, "files": files}, token))
        except Exception as e:
            print(f"[FIXTURE] demande non envoyée : {e}")
            self.result.emit("network")


class FixtureHelpDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        from admin_pack_editor import _STYLE_EDITOR, TEXT_DIM
        self._dim = TEXT_DIM
        self._files = []
        self._sender = None
        self.setWindowTitle(tr("fh_title"))
        self.setMinimumSize(600, 640)
        self.setStyleSheet(_STYLE_EDITOR)
        self.setAcceptDrops(True)
        self._build_ui()
        self._refresh()

    # ── Interface ─────────────────────────────────────────────────────────
    def _label(self, text, bold=False):
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        if bold:
            lbl.setFont(QFont("Segoe UI", 10, QFont.Bold))
        else:
            lbl.setStyleSheet(f"color:{self._dim}; font-size:11px;")
        return lbl

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(8)
        lay.addWidget(self._label(tr("fh_intro")))

        lay.addWidget(self._label(tr("fh_which"), True))
        row = QHBoxLayout()
        self._mfr = QLineEdit()
        self._mfr.setPlaceholderText(tr("fh_brand"))
        self._mfr.setMaxLength(80)
        self._model = QLineEdit()
        self._model.setPlaceholderText(tr("fh_model"))
        self._model.setMaxLength(120)
        self._channels = QSpinBox()
        self._channels.setRange(0, 512)
        self._channels.setSpecialValueText(tr("fh_channels_ph"))
        self._channels.setSuffix(" CH")
        self._channels.setMinimumWidth(150)
        row.addWidget(self._mfr, 2)
        row.addWidget(self._model, 3)
        row.addWidget(self._channels)
        lay.addLayout(row)

        lay.addWidget(self._label(tr("fh_table"), True))
        lay.addWidget(self._label(tr("fh_table_hint")))
        row = QHBoxLayout()
        self._btn_file = QPushButton(tr("fh_add_file"))
        self._btn_file.clicked.connect(self._pick)
        self._btn_paste = QPushButton(tr("fh_paste_img"))
        self._btn_paste.clicked.connect(self._paste_image)
        self._btn_del = QPushButton(tr("fh_remove"))
        self._btn_del.clicked.connect(self._remove)
        for b in (self._btn_file, self._btn_paste, self._btn_del):
            b.setAutoDefault(False)
            b.setFixedHeight(32)
            row.addWidget(b)
        row.addStretch()
        lay.addLayout(row)
        self._list = QListWidget()
        self._list.setFixedHeight(66)
        lay.addWidget(self._list)
        self._table = QTextEdit()
        self._table.setAcceptRichText(False)
        self._table.setAcceptDrops(False)     # un fichier lâché ici = pièce jointe
        # Qt n'affiche que la 1re ligne d'un texte d'exemple : tout sur une ligne.
        self._table.setPlaceholderText("  |  ".join(tr("fh_table_ph").split("\n")[:3]).replace(":  |  ", ": ").replace("：  |  ", "："))
        lay.addWidget(self._table, 2)

        lay.addWidget(self._label(tr("fh_more"), True))
        self._link = QLineEdit()
        self._link.setPlaceholderText(tr("fh_link"))
        self._link.setMaxLength(500)
        lay.addWidget(self._link)
        self._comment = QTextEdit()
        self._comment.setAcceptRichText(False)
        self._comment.setAcceptDrops(False)
        self._comment.setPlaceholderText(tr("fh_comment"))
        lay.addWidget(self._comment, 1)

        mail = _account_mail()
        lay.addWidget(self._label(
            tr("fh_sent_with", mail=mail) if mail else tr("fh_err_auth")))
        self._status = QLabel("")
        self._status.setWordWrap(True)
        self._status.setStyleSheet("color:#ffaa55; font-size:11px;")
        lay.addWidget(self._status)

        row = QHBoxLayout()
        row.addStretch()
        self._btn_cancel = QPushButton(tr("fai_cancel"))
        self._btn_cancel.setAutoDefault(False)
        self._btn_cancel.setFixedHeight(34)
        self._btn_cancel.clicked.connect(self.reject)
        self._btn_send = QPushButton(tr("fh_send"))
        self._btn_send.setAutoDefault(False)
        self._btn_send.setFixedHeight(34)
        self._btn_send.setStyleSheet(
            "QPushButton { background:#2d7a3a; color:#fff; border:none; border-radius:4px;"
            " font-weight:bold; font-size:12px; padding:0 20px; }"
            "QPushButton:hover { background:#379147; }"
            "QPushButton:disabled { background:#2a2a2a; color:#666; }")
        self._btn_send.clicked.connect(self._send)
        row.addWidget(self._btn_cancel)
        row.addWidget(self._btn_send)
        lay.addLayout(row)

        for w in (self._mfr, self._model, self._table):
            w.textChanged.connect(self._refresh)
        self._channels.valueChanged.connect(self._refresh)

    # ── État ──────────────────────────────────────────────────────────────
    def _missing(self) -> str:
        if not self._mfr.text().strip() or not self._model.text().strip():
            return tr("fh_need_model")
        if self._channels.value() < 1:
            return tr("fh_need_channels")
        if not self._files and len(self._table.toPlainText().strip()) < MIN_TABLE_CHARS:
            return tr("fh_need_table")
        return ""

    def _refresh(self, *_):
        busy = self._sender is not None
        manque = self._missing()
        self._status.setText(tr("fh_sending") if busy else manque)
        self._btn_send.setEnabled(not busy and not manque)
        self._btn_cancel.setEnabled(not busy)
        self._btn_del.setEnabled(not busy and bool(self._files))
        for b in (self._btn_file, self._btn_paste):
            b.setEnabled(not busy and len(self._files) < MAX_FILES)

    # ── Fichiers ──────────────────────────────────────────────────────────
    def _add(self, f: dict):
        if len(self._files) >= MAX_FILES:
            raise ValueError(tr("fh_err_max", n=MAX_FILES))
        if sum(len(x["data"]) for x in self._files) + len(f["data"]) > MAX_FILES_BYTES:
            raise ValueError(tr("fh_err_too_big"))
        self._files.append(f)
        self._list.addItem(f["name"])

    def add_paths(self, paths):
        err = ""
        for p in paths:
            try:
                self._add(prepare_file(p))
            except ValueError as e:
                err = str(e)
        self._refresh()
        if err:
            self._status.setText(err)

    def _pick(self):
        pat = " ".join("*" + e for e in _EXTS)
        paths, _ = QFileDialog.getOpenFileNames(self, tr("fh_add_file"), "", f"PDF, images ({pat})")
        self.add_paths(paths)

    def _paste_image(self):
        img = QApplication.clipboard().image()
        err = tr("fh_err_clip") if img.isNull() else ""
        if not err:
            try:
                self._add({"name": f"image_{len(self._files) + 1}.jpg", "data": _jpeg(img)})
            except ValueError as e:
                err = str(e)
        self._refresh()
        if err:
            self._status.setText(err)

    def _remove(self):
        i = self._list.currentRow()
        i = i if i >= 0 else len(self._files) - 1
        if 0 <= i < len(self._files):
            self._files.pop(i)
            self._list.takeItem(i)
        self._refresh()

    def dragEnterEvent(self, e):
        if self._sender is None and e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        self.add_paths([u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()])

    # ── Envoi ─────────────────────────────────────────────────────────────
    def payload(self) -> dict:
        from core import VERSION
        return {
            "manufacturer": self._mfr.text().strip(),
            "model": self._model.text().strip(),
            "channels": self._channels.value(),
            "table": self._table.toPlainText().strip()[:20000],
            "link": self._link.text().strip(),
            "comment": self._comment.toPlainText().strip()[:3000],
            "app_version": VERSION, "app_lang": get_language(), "os": sys.platform,
            "files": list(self._files),
        }

    def _send(self):
        if self._sender is not None or self._missing():
            return
        self._sender = _Sender(self.payload())
        self._sender.result.connect(self._on_result)
        self._refresh()
        self._sender.start()

    def _on_result(self, code: str):
        self._sender.wait()
        self._sender = None
        self._refresh()
        if not code:
            QMessageBox.information(self, tr("fh_title"), tr("fh_done"))
            self.accept()
            return
        # Le formulaire reste rempli : rien à ressaisir pour réessayer.
        key = {"auth": "fh_err_auth", "quota": "fh_err_quota",
               "too_big": "fh_err_too_big"}.get(code, "fh_err_send")
        self._status.setText(tr(key))

    def reject(self):
        # Fermer pendant l'envoi détruirait un QThread en marche.
        if self._sender is None:
            super().reject()

    def closeEvent(self, e):
        if self._sender is not None:
            e.ignore()
        else:
            super().closeEvent(e)
