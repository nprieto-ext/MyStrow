"""
Interface utilisateur pour le systeme de licence MyStrow (Firebase)
Widgets Qt : banniere, dialogue login/register, avertissement
"""

import time
import webbrowser

from i18n import tr
from PySide6.QtWidgets import (
    QWidget, QHBoxLayout, QVBoxLayout, QLabel, QPushButton,
    QDialog, QLineEdit, QProgressBar, QApplication, QStackedWidget,
    QFrame
)
from PySide6.QtCore import Qt, Signal, QTimer, QRectF, QPointF
from PySide6.QtGui import QFont, QCursor, QIcon, QPixmap, QPainter, QPen, QColor, QAction

from license_manager import (
    LicenseState, LicenseResult, TRIAL_DAYS,
    login_account, verify_license,
    deactivate_machine, get_license_info,
    OAuthLoginSession, login_with_refresh_token,
)


# ============================================================
# LIENS STRIPE
# ============================================================

# Doivent rester alignés avec mystrow.fr/shop (section Formules) (mêmes produits, mêmes prix).
STRIPE_LINKS = {
    "monthly":  "https://buy.stripe.com/5kQcMXeNn7FeaxabN208g03",
    "lifetime": "https://buy.stripe.com/9B6dR19t38JieNqaIY08g09",
    "annual":   "https://buy.stripe.com/dRm4greNn0cM48MbN208g05",
}

# Page d'inscription à la newsletter (gérée côté site, comme le menu Communauté)
NEWSLETTER_URL = "https://mystrow.fr/newsletter"

# Espace client du site : liste des ordinateurs actifs, avec retrait d'un poste
ACCOUNT_URL = "https://mystrow.fr/compte"


def _eye_icon(barre: bool) -> QIcon:
    """Oeil dessine (pas d'emoji : rendu inegal selon l'OS) ; barre = masque."""
    pm = QPixmap(40, 40)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(QColor("#00d4ff"), 3))
    p.drawEllipse(QRectF(5, 11, 30, 18))
    p.setBrush(QColor("#00d4ff"))
    p.drawEllipse(QRectF(15, 15, 10, 10))
    if barre:
        p.setPen(QPen(QColor("#00d4ff"), 3.5))
        p.drawLine(8, 34, 32, 6)
    p.end()
    return QIcon(pm)


def _mail_pixmap(size: int = 36) -> QPixmap:
    """Enveloppe dessinee dans une pastille (meme raison que l'oeil : pas d'emoji)."""
    scale = 2
    pm = QPixmap(size * scale, size * scale)
    pm.setDevicePixelRatio(scale)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(0, 212, 255, 40))
    p.drawEllipse(QRectF(0, 0, size, size))
    w, h = size * 0.5, size * 0.36
    x, y = (size - w) / 2, (size - h) / 2
    p.setPen(QPen(QColor("#00d4ff"), 1.8))
    p.setBrush(Qt.NoBrush)
    p.drawRoundedRect(QRectF(x, y, w, h), 2, 2)
    p.drawPolyline([QPointF(x + 1, y + 1), QPointF(x + w / 2, y + h * 0.58),
                    QPointF(x + w - 1, y + 1)])
    p.end()
    return pm


# ============================================================
# STYLE COMMUN
# ============================================================

_DIALOG_STYLE = """
    QDialog { background: #1a1a1a; }
    QLabel { color: white; border: none; }
    QLineEdit {
        background: #2a2a2a; color: white;
        border: 1px solid #3a3a3a; border-radius: 4px;
        padding: 8px; font-size: 12px;
    }
    QLineEdit:focus { border: 1px solid #00d4ff; }
    QCheckBox { color: #aaa; font-size: 10px; }
    QCheckBox::indicator { width: 14px; height: 14px; }
"""

_DIALOG_STYLE = """
    QDialog   { background: #111111; color: #e0e0e0; }
    QWidget   { background: #111111; color: #e0e0e0; }
    QLabel    { background: transparent; color: #e0e0e0; }
    QLineEdit {
        background: #1e1e1e; color: #ffffff; border: 1px solid #333;
        border-radius: 6px; padding: 8px 12px; font-size: 13px;
    }
    QLineEdit:focus { border-color: #00d4ff; }
"""


class ForgotPasswordDialog(QDialog):
    """Popup de réinitialisation de mot de passe."""

    def __init__(self, prefill_email: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("forgot_pwd_title"))
        self.setFixedSize(400, 280)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(_DIALOG_STYLE)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(32, 28, 32, 24)
        layout.setSpacing(14)

        # Icône + titre
        title = QLabel(tr("forgot_pwd_title"))
        title.setFont(QFont("Segoe UI", 15, QFont.Bold))
        title.setStyleSheet("color: #00d4ff;")
        layout.addWidget(title)

        desc = QLabel(tr("forgot_pwd_desc"))
        desc.setFont(QFont("Segoe UI", 9))
        desc.setStyleSheet("color: #666;")
        desc.setWordWrap(True)
        layout.addWidget(desc)

        # Champ email
        self._email = QLineEdit(prefill_email)
        self._email.setPlaceholderText(tr("email_placeholder"))
        self._email.setFixedHeight(42)
        layout.addWidget(self._email)

        # Statut
        self._status = QLabel()
        self._status.setFont(QFont("Segoe UI", 10))
        self._status.setWordWrap(True)
        self._status.setAlignment(Qt.AlignCenter)
        self._status.setFixedHeight(32)
        layout.addWidget(self._status)

        # Boutons
        btn_row = QHBoxLayout()
        btn_cancel = QPushButton(tr("btn_cancel"))
        btn_cancel.setFixedHeight(38)
        btn_cancel.setCursor(QCursor(Qt.PointingHandCursor))
        btn_cancel.setStyleSheet("""
            QPushButton { background:#1e1e1e; color:#aaa; border:1px solid #333;
                border-radius:6px; font-size:12px; }
            QPushButton:hover { background:#2a2a2a; color:#fff; }
        """)
        btn_cancel.clicked.connect(self.reject)

        self._btn_send = QPushButton(tr("btn_send_password"))
        self._btn_send.setFixedHeight(38)
        self._btn_send.setCursor(QCursor(Qt.PointingHandCursor))
        self._btn_send.setStyleSheet("""
            QPushButton { background:#00d4ff; color:#000; border:none;
                border-radius:6px; font-size:12px; font-weight:bold; }
            QPushButton:hover { background:#33e0ff; }
            QPushButton:disabled { background:#555; color:#888; }
        """)
        self._btn_send.clicked.connect(self._send)

        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(self._btn_send)
        layout.addLayout(btn_row)

        self._email.returnPressed.connect(self._send)

    def _send(self):
        email = self._email.text().strip()
        if not email or "@" not in email:
            self._status.setStyleSheet("color: #e67e22;")
            self._status.setText(tr("err_invalid_email"))
            return

        self._btn_send.setEnabled(False)
        self._btn_send.setText(tr("sending"))
        self._status.setStyleSheet("color: #888;")
        self._status.setText(tr("connecting"))
        QApplication.processEvents()

        try:
            import firebase_client as fc
            # Cloud Function d'abord : elle renvoie les identifiants ET remonte
            # les échecs d'envoi. Le `sendOobCode` natif de Firebase répond 200
            # quoi qu'il arrive, on annonçait donc « email envoyé » même quand
            # rien ne partait. Repli sur le natif seulement si la CF est
            # injoignable (réseau/déploiement), jamais si elle répond une erreur
            # - cette erreur-là est justement ce qu'on veut montrer.
            try:
                fc.send_credentials_email(email)
            except fc.CloudFunctionUnreachable:
                fc.send_password_reset(email)
            self._status.setStyleSheet("color: #27ae60;")
            self._status.setText(tr("email_sent", email=email) + "\n"
                                 + tr("forgot_pwd_check_spam"))
            self._status.setFixedHeight(52)
            self._btn_send.setText(tr("btn_sent"))
            QTimer.singleShot(6000, self.accept)
        except Exception as e:
            self._status.setStyleSheet("color: #e74c3c;")
            self._status.setText(f"❌  {e}")
            self._status.setFixedHeight(52)
            self._btn_send.setEnabled(True)
            self._btn_send.setText(tr("btn_send_short"))


_BTN_PRIMARY = """
    QPushButton {
        background: #00d4ff; color: #000; border: none;
        border-radius: 4px; font-weight: bold; font-size: 12px;
    }
    QPushButton:hover { background: #33e0ff; }
    QPushButton:disabled { background: #555; color: #888; }
"""

_BTN_SECONDARY = """
    QPushButton {
        background: #2a2a2a; color: #aaa; border: 1px solid #444;
        border-radius: 4px; font-size: 11px;
    }
    QPushButton:hover { background: #3a3a3a; color: white; }
    QPushButton:disabled { color: #555; }
"""

_BTN_GREEN = """
    QPushButton {
        background: #2d7a3a; color: white; border: none;
        border-radius: 4px; font-weight: bold; font-size: 12px;
    }
    QPushButton:hover { background: #3a9a4a; }
    QPushButton:disabled { background: #555; color: #888; }
"""


# ============================================================
# BANNIERE DE LICENCE (barre horizontale coloree)
# ============================================================

class LicenseBanner(QWidget):
    """
    Banniere licence sous les cartouches - design soigné avec icône et dégradé.
    """

    activate_clicked = Signal()
    dismissed        = Signal()

    # (bg_color, border_color, icon)
    THEMES = {
        "green":  ("#1a5c35", "#27ae60", "#27ae60", "✓"),
        "orange": ("#6b3a10", "#e67e22", "#e67e22", "⏳"),
        "red":    ("#6b1414", "#e74c3c", "#e74c3c", "⚠"),
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(38)
        self.setCursor(QCursor(Qt.PointingHandCursor))
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.hide()

        self._theme = "green"

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 0, 8, 0)
        layout.setSpacing(8)

        # Icône
        self._icon_lbl = QLabel()
        self._icon_lbl.setFixedWidth(18)
        self._icon_lbl.setAlignment(Qt.AlignCenter)
        self._icon_lbl.setStyleSheet("background: transparent; border: none;")
        self._icon_lbl.setFont(QFont("Segoe UI", 11))
        layout.addWidget(self._icon_lbl)

        # Séparateur vertical
        sep = QFrame()
        sep.setFrameShape(QFrame.VLine)
        sep.setFixedWidth(1)
        sep.setFixedHeight(20)
        self._sep = sep
        layout.addWidget(sep)

        # Texte principal
        self.label = QLabel()
        self.label.setFont(QFont("Segoe UI", 9, QFont.Bold))
        self.label.setStyleSheet("color: #fff; background: transparent; border: none;")
        self.label.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.label, 1)

        # Bouton action
        self.action_btn = QPushButton()
        self.action_btn.setFixedHeight(24)
        self.action_btn.setCursor(QCursor(Qt.PointingHandCursor))
        self.action_btn.hide()
        layout.addWidget(self.action_btn)

        # Bouton fermer
        self._close_btn = QPushButton("✕")
        self._close_btn.setFixedSize(22, 22)
        self._close_btn.setCursor(QCursor(Qt.PointingHandCursor))
        self._close_btn.setStyleSheet("""
            QPushButton {
                color: rgba(255,255,255,0.45); background: transparent;
                border: none; font-size: 11px; font-weight: bold;
            }
            QPushButton:hover { color: white; }
        """)
        self._close_btn.clicked.connect(self.dismissed)
        self._close_btn.hide()
        layout.addWidget(self._close_btn)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.activate_clicked.emit()

    def _refresh_style(self):
        bg, border, accent, _ = self.THEMES[self._theme]
        self.setStyleSheet(f"""
            LicenseBanner {{
                background: qlineargradient(
                    x1:0, y1:0, x2:1, y2:0,
                    stop:0 {bg}, stop:1 #1a1a1a
                );
                border: 1px solid {border};
                border-radius: 5px;
            }}
        """)
        self._sep.setStyleSheet(f"background: {accent}; border: none;")
        self.action_btn.setStyleSheet(f"""
            QPushButton {{
                color: #000; background: {accent};
                border: none; border-radius: 3px;
                padding: 2px 12px; font-size: 9px; font-weight: bold;
            }}
            QPushButton:hover {{ background: white; }}
        """)

    def apply_license(self, result: LicenseResult, dismissible: bool = True):
        state = result.state

        if state == LicenseState.TRIAL_ACTIVE and not result.show_warning:
            self._theme = "green"
        elif state in (LicenseState.TRIAL_ACTIVE, LicenseState.LICENSE_ACTIVE):
            self._theme = "orange"
        else:
            self._theme = "red"

        self._refresh_style()

        _, _, _, icon = self.THEMES[self._theme]
        self._icon_lbl.setText(icon)
        self.label.setText(result.message)

        if result.action_label:
            self.action_btn.setText(result.action_label)
            try:
                self.action_btn.clicked.disconnect()
            except RuntimeError:
                pass
            self.action_btn.clicked.connect(self.activate_clicked)
            self.action_btn.show()
        else:
            self.action_btn.hide()

        self._close_btn.setVisible(dismissible)


# ============================================================
# DIALOGUE LOGIN / COMPTE / ACHAT
# ============================================================

class ActivationDialog(QDialog):
    """
    Dialogue de connexion / gestion compte / achat MyStrow.

    Pages :
      0 - Formulaire login (email + mdp)
      1 - Succes connexion
      2 - Compte connecte
      3 - Acheter une licence (3 plans Stripe)
    """

    activation_success = Signal()

    def __init__(self, parent=None, license_result=None, start_purchase=False):
        super().__init__(parent)
        self.setWindowTitle(tr("dlg_login_title"))
        self.setFixedSize(420, 380)
        self.setStyleSheet(_DIALOG_STYLE)
        self.setWindowFlags(
            self.windowFlags()
            & ~Qt.WindowContextHelpButtonHint
            | Qt.WindowCloseButtonHint
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._stack = QStackedWidget()
        root.addWidget(self._stack)

        self._stack.addWidget(self._build_page_login())    # 0
        self._stack.addWidget(self._build_page_success())  # 1
        self._stack.addWidget(self._build_page_account())  # 2
        self._stack.addWidget(self._build_page_purchase()) # 3

        # Page compte uniquement si un vrai compte Firebase est connecté (email présent)
        _info = get_license_info()
        already_logged = (
            license_result is not None
            and license_result.state not in (LicenseState.NOT_ACTIVATED, LicenseState.INVALID,
                                             LicenseState.TRIAL_ACTIVE, LicenseState.TRIAL_EXPIRED)
            and bool(_info.get("email"))
        )

        if start_purchase:
            self._show_page(3)
        elif already_logged:
            self._refresh_account_page(license_result)
            self._show_page(2)
        else:
            self._show_page(0)

    # ----------------------------------------------------------
    # Navigation entre pages (titre + taille)
    # ----------------------------------------------------------

    # La page « Choisir un plan » aligne 3 cartes cote a cote : elle a besoin
    # de bien plus de place que le formulaire de connexion. Sans ca, ouvrir le
    # dialogue directement sur cette page laissait la fenetre a 420x380 et
    # ecrasait les cartes.
    _PAGE_SIZES = {0: (440, 650), 1: (420, 380), 2: (420, 380), 3: (940, 604)}
    _PAGE_TITLES = {
        0: "dlg_login_title",
        1: "dlg_login_title",
        2: "dlg_account_title",
        3: "dlg_choose_plan_title",
    }

    def _show_page(self, index: int):
        """Affiche une page du stack en adaptant le titre ET la taille."""
        was_visible = self.isVisible()
        self._stack.setCurrentIndex(index)
        self.setWindowTitle(tr(self._PAGE_TITLES.get(index, "dlg_login_title")))
        self.setFixedSize(*self._PAGE_SIZES.get(index, (420, 380)))

        # Recentrer : sinon la fenetre s'agrandit vers le bas / la droite et
        # peut sortir de l'ecran en passant du login (420) aux plans (940).
        # Differe d'un tour de boucle : sur Windows, deplacer la fenetre avant
        # que le redimensionnement soit applique fait rater la nouvelle taille.
        if was_visible:
            QTimer.singleShot(0, self._recenter)

    def hasHeightForWidth(self):
        # Le QStackedLayout mesure TOUTES les pages : les 3 cartes de la page
        # achat, repliees a 440 px de large, etiraient le login a ~760 px de
        # haut. La taille est fixee page par page dans _show_page.
        return False

    def _recenter(self):
        """Recentre le dialogue sur sa fenetre parente (ou sur l'ecran)."""
        parent = self.parentWidget()
        if parent is not None:
            ref = parent.frameGeometry().center()
        else:
            screen = self.screen() or QApplication.primaryScreen()
            if screen is None:
                return
            ref = screen.availableGeometry().center()
        geo = self.frameGeometry()
        geo.moveCenter(ref)
        self.move(geo.topLeft())

    # ----------------------------------------------------------
    # Constructeurs de pages
    # ----------------------------------------------------------

    def _page_frame(self, title_text, subtitle=""):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(30, 25, 30, 20)
        layout.setSpacing(12)

        title = QLabel(title_text)
        title.setFont(QFont("Segoe UI", 14, QFont.Bold))
        title.setStyleSheet("color: #00d4ff;")
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)

        if subtitle:
            sub = QLabel(subtitle)
            sub.setFont(QFont("Segoe UI", 10))
            sub.setStyleSheet("color: #aaa;")
            sub.setAlignment(Qt.AlignCenter)
            sub.setWordWrap(True)
            layout.addWidget(sub)

        return page, layout

    def _build_page_login(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(34, 26, 34, 20)
        layout.setSpacing(0)

        # -- En-tete : logo + titre ------------------------------------
        try:
            from core import resource_path
            logo = QPixmap(resource_path("logo.png"))
        except Exception:
            logo = QPixmap()
        if not logo.isNull():
            logo_lbl = QLabel()
            logo_lbl.setPixmap(logo.scaledToHeight(46, Qt.SmoothTransformation))
            logo_lbl.setAlignment(Qt.AlignCenter)
            layout.addWidget(logo_lbl)
            layout.addSpacing(10)

        title = QLabel(tr("page_login_heading"))
        title.setFont(QFont("Segoe UI", 18, QFont.Bold))
        title.setStyleSheet("color: #ffffff;")
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)
        layout.addSpacing(4)

        sub = QLabel(tr("page_login_subtitle"))
        sub.setFont(QFont("Segoe UI", 10))
        sub.setStyleSheet("color: #777;")
        sub.setAlignment(Qt.AlignCenter)
        sub.setWordWrap(True)
        layout.addWidget(sub)
        layout.addSpacing(18)

        # -- Encart « Vous venez de payer ? » ---------------------------
        # Le compte est cree par le paiement : sans ce rappel, des clients
        # deja payes cherchent a "creer un compte" et tombent sur l'achat
        paid_card = QFrame()
        paid_card.setObjectName("paidCard")
        paid_card.setStyleSheet("""
            QFrame#paidCard {
                background: #0d1d22;
                border: 1px solid rgba(0, 212, 255, 0.2);
                border-left: 3px solid #00d4ff;
                border-radius: 8px;
            }
        """)
        card_lay = QHBoxLayout(paid_card)
        card_lay.setContentsMargins(12, 11, 14, 11)
        card_lay.setSpacing(12)

        mail_icon = QLabel()
        mail_icon.setPixmap(_mail_pixmap(34))
        mail_icon.setFixedSize(34, 34)
        card_lay.addWidget(mail_icon, 0, Qt.AlignTop)

        card_txt = QVBoxLayout()
        card_txt.setSpacing(3)
        paid_title = QLabel(tr("login_paid_title"))
        paid_title.setFont(QFont("Segoe UI", 10, QFont.Bold))
        paid_title.setStyleSheet("color: #ffffff;")
        card_txt.addWidget(paid_title)
        paid_body = QLabel(tr("login_paid_body"))
        paid_body.setFont(QFont("Segoe UI", 9))
        paid_body.setStyleSheet("color: #9fb3b8;")
        paid_body.setWordWrap(True)
        # Sans largeur mini, le QLabel replie calcule sa hauteur mini sur une
        # colonne etroite et force la fenetre a ~790 px de haut
        paid_body.setMinimumWidth(290)
        # La fenetre ne suit pas heightForWidth (cf. hasHeightForWidth) : on
        # reserve la hauteur du texte replie, sinon un message d'erreur
        # sous le bouton ecrase l'encart
        paid_body.setMinimumHeight(paid_body.fontMetrics().boundingRect(
            0, 0, 290, 1000, Qt.TextWordWrap, paid_body.text()).height())
        card_txt.addWidget(paid_body)
        card_lay.addLayout(card_txt, 1)
        layout.addWidget(paid_card)
        layout.addSpacing(20)

        # -- Identifiants ----------------------------------------------
        field_style = """
            QLineEdit {
                background: #1b1b1b; color: #ffffff; border: 1px solid #2e2e2e;
                border-radius: 8px; padding: 0 14px; font-size: 13px;
            }
            QLineEdit:hover { border-color: #444; }
            QLineEdit:focus { border-color: #00d4ff; background: #1e1e1e; }
            QLineEdit:disabled { color: #666; }
        """
        self._email_edit = QLineEdit()
        self._email_edit.setPlaceholderText(tr("placeholder_email"))
        self._email_edit.setFixedHeight(42)
        self._email_edit.setStyleSheet(field_style)
        self._email_edit.returnPressed.connect(self._do_login)
        layout.addWidget(self._email_edit)
        layout.addSpacing(10)

        self._pwd_edit = QLineEdit()
        self._pwd_edit.setPlaceholderText(tr("placeholder_password"))
        self._pwd_edit.setEchoMode(QLineEdit.Password)
        self._pwd_edit.setFixedHeight(42)
        self._pwd_edit.setStyleSheet(field_style)
        self._pwd_edit.returnPressed.connect(self._do_login)
        # Oeil a droite du champ : afficher / masquer le mot de passe tape
        self._pwd_eye = QAction(_eye_icon(False), tr("tip_show_password"), self._pwd_edit)
        self._pwd_eye.triggered.connect(self._toggle_pwd_visible)
        self._pwd_edit.addAction(self._pwd_eye, QLineEdit.TrailingPosition)
        layout.addWidget(self._pwd_edit)
        layout.addSpacing(4)

        btn_forgot = QPushButton(tr("link_forgot_password"))
        btn_forgot.setCursor(QCursor(Qt.PointingHandCursor))
        btn_forgot.setStyleSheet("""
            QPushButton {
                background: transparent; color: rgba(0, 212, 255, 0.7);
                border: none; font-size: 11px; padding: 4px 0;
            }
            QPushButton:hover { color: #33e0ff; text-decoration: underline; }
        """)
        btn_forgot.clicked.connect(self._do_forgot_password)
        layout.addWidget(btn_forgot, alignment=Qt.AlignRight)
        layout.addSpacing(8)

        self._btn_login = QPushButton(tr("btn_login"))
        self._btn_login.setFixedHeight(42)
        self._btn_login.setCursor(QCursor(Qt.PointingHandCursor))
        self._btn_login.setStyleSheet("""
            QPushButton {
                background: #00d4ff; color: #000; border: none;
                border-radius: 8px; font-weight: bold; font-size: 13px;
            }
            QPushButton:hover { background: #33e0ff; }
            QPushButton:pressed { background: #00b8dd; }
            QPushButton:disabled { background: #2a3a3e; color: #6a7f84; }
        """)
        self._btn_login.clicked.connect(self._do_login)
        layout.addWidget(self._btn_login)

        self._login_progress = QProgressBar()
        self._login_progress.setRange(0, 0)
        self._login_progress.setFixedHeight(3)
        self._login_progress.setTextVisible(False)
        self._login_progress.setStyleSheet(
            "QProgressBar{background:#333;border:none;border-radius:1px;}"
            "QProgressBar::chunk{background:#00d4ff;border-radius:1px;}"
        )
        self._login_progress.hide()
        layout.addSpacing(6)
        layout.addWidget(self._login_progress)

        self._login_status = QLabel()
        self._login_status.setAlignment(Qt.AlignCenter)
        self._login_status.setFont(QFont("Segoe UI", 10))
        self._login_status.setWordWrap(True)
        layout.addWidget(self._login_status)

        self._btn_send_pwd = QPushButton(tr("btn_recv_password"))
        self._btn_send_pwd.setFixedHeight(34)
        self._btn_send_pwd.setCursor(QCursor(Qt.PointingHandCursor))
        self._btn_send_pwd.setStyleSheet("""
            QPushButton {
                background: #3a1a00; color: #ff9800;
                border: 1px solid rgba(255, 152, 0, 0.35); border-radius: 8px; font-size: 11px;
            }
            QPushButton:hover { background: #4a2500; color: #ffb74d; border-color: #ff9800; }
        """)
        self._btn_send_pwd.clicked.connect(self._do_forgot_password)
        self._btn_send_pwd.hide()
        layout.addWidget(self._btn_send_pwd)

        # Limite de 2 appareils atteinte : lien direct vers l'espace client,
        # ou l'on retire un ordinateur de la liste
        self._btn_manage_devices = QPushButton(tr("btn_manage_devices"))
        self._btn_manage_devices.setFixedHeight(34)
        self._btn_manage_devices.setCursor(QCursor(Qt.PointingHandCursor))
        self._btn_manage_devices.setStyleSheet("""
            QPushButton {
                background: #00303a; color: #00d4ff;
                border: 1px solid rgba(0, 212, 255, 0.35); border-radius: 8px; font-size: 11px;
            }
            QPushButton:hover { background: #004452; color: #33e0ff; border-color: #00d4ff; }
        """)
        self._btn_manage_devices.clicked.connect(lambda: webbrowser.open(ACCOUNT_URL))
        self._btn_manage_devices.hide()
        layout.addWidget(self._btn_manage_devices)
        layout.addSpacing(10)

        # -- Separateur « ou » -----------------------------------------
        or_row = QHBoxLayout()
        or_row.setSpacing(12)
        for _ in range(2):
            line = QFrame()
            line.setFrameShape(QFrame.HLine)
            line.setStyleSheet("background: #2a2a2a; border: none; max-height: 1px;")
            or_row.addWidget(line, 1)
            if _ == 0:
                or_lbl = QLabel(tr("oauth_or"))
                or_lbl.setStyleSheet("color: #666; font-size: 11px;")
                or_row.addWidget(or_lbl)
        layout.addLayout(or_row)
        layout.addSpacing(12)

        # Connexion Google / Apple : la connexion se fait dans le navigateur
        # (mystrow.fr/connexion-app), qui renvoie la session à l'app
        # (license_manager.OAuthLoginSession).
        oauth_row = QHBoxLayout()
        oauth_row.setSpacing(10)
        self._btn_google = QPushButton(tr("btn_oauth_google"))
        self._btn_google.setStyleSheet("""
            QPushButton { background: #ffffff; color: #1f1f1f; border: none;
                          border-radius: 8px; font-size: 11px; font-weight: 600; }
            QPushButton:hover { background: #e8e8e8; }
            QPushButton:disabled { background: #555; color: #999; }
        """)
        self._btn_apple = QPushButton(tr("btn_oauth_apple"))
        self._btn_apple.setStyleSheet("""
            QPushButton { background: #000000; color: #ffffff; border: 1px solid #444;
                          border-radius: 8px; font-size: 11px; font-weight: 600; }
            QPushButton:hover { border-color: #aaa; }
            QPushButton:disabled { color: #777; border-color: #333; }
        """)
        for btn, provider in ((self._btn_google, "google"), (self._btn_apple, "apple")):
            btn.setFixedHeight(38)
            btn.setCursor(QCursor(Qt.PointingHandCursor))
            btn.clicked.connect(lambda _=False, p=provider: self._do_oauth(p))
            oauth_row.addWidget(btn)
        layout.addLayout(oauth_row)

        self._btn_oauth_cancel = QPushButton(tr("oauth_cancel"))
        self._btn_oauth_cancel.setFixedHeight(30)
        self._btn_oauth_cancel.setCursor(QCursor(Qt.PointingHandCursor))
        self._btn_oauth_cancel.setStyleSheet(_BTN_SECONDARY)
        self._btn_oauth_cancel.clicked.connect(self._end_oauth)
        self._btn_oauth_cancel.hide()
        layout.addSpacing(6)
        layout.addWidget(self._btn_oauth_cancel)

        self._oauth = None
        self._oauth_timer = QTimer(self)
        self._oauth_timer.setInterval(300)
        self._oauth_timer.timeout.connect(self._poll_oauth)

        layout.addStretch()

        # -- Pied : achat ----------------------------------------------
        foot_sep = QFrame()
        foot_sep.setFrameShape(QFrame.HLine)
        foot_sep.setStyleSheet("background: #222; border: none; max-height: 1px;")
        layout.addWidget(foot_sep)
        layout.addSpacing(8)

        btn_buy = QPushButton(tr("btn_no_account"))
        btn_buy.setFixedHeight(28)
        btn_buy.setCursor(QCursor(Qt.PointingHandCursor))
        btn_buy.setStyleSheet("""
            QPushButton {
                background: transparent; color: #8a8a8a;
                border: none; font-size: 11px;
            }
            QPushButton:hover { color: #00d4ff; }
        """)
        btn_buy.clicked.connect(lambda: self._go_to_purchase())
        layout.addWidget(btn_buy, alignment=Qt.AlignCenter)

        return page

    def _build_page_success(self):
        page, layout = self._page_frame(tr("page_success_heading"))

        self._success_label = QLabel()
        self._success_label.setFont(QFont("Segoe UI", 11))
        self._success_label.setStyleSheet("color: #4CAF50;")
        self._success_label.setAlignment(Qt.AlignCenter)
        self._success_label.setWordWrap(True)
        layout.addWidget(self._success_label)

        layout.addStretch()

        btn_ok = QPushButton(tr("btn_start_mystrow"))
        btn_ok.setFixedHeight(36)
        btn_ok.setCursor(QCursor(Qt.PointingHandCursor))
        btn_ok.setStyleSheet(_BTN_PRIMARY)
        btn_ok.clicked.connect(self.accept)
        layout.addWidget(btn_ok)
        return page

    def _build_page_account(self):
        page, layout = self._page_frame(tr("page_account_heading"))

        self._acct_plan = QLabel()
        self._acct_plan.setFont(QFont("Segoe UI", 11))
        self._acct_plan.setAlignment(Qt.AlignCenter)
        self._acct_plan.setWordWrap(True)
        layout.addWidget(self._acct_plan)

        self._acct_machine_label = QLabel(tr("acct_label"))
        self._acct_machine_label.setFont(QFont("Segoe UI", 9))
        self._acct_machine_label.setStyleSheet("color: #666;")
        self._acct_machine_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(self._acct_machine_label)

        self._acct_machine = QLabel()
        self._acct_machine.setFont(QFont("Segoe UI", 10, QFont.Bold))
        self._acct_machine.setStyleSheet("color: #aaa;")
        self._acct_machine.setAlignment(Qt.AlignCenter)
        layout.addWidget(self._acct_machine)

        # ── Compteur PC activés ───────────────────────────────────────────
        layout.addSpacing(6)
        machines_row = QHBoxLayout()
        machines_row.setSpacing(10)

        self._acct_machines_bar = QWidget()
        self._acct_machines_bar.setFixedSize(120, 20)
        bar_lay = QHBoxLayout(self._acct_machines_bar)
        bar_lay.setContentsMargins(0, 0, 0, 0)
        bar_lay.setSpacing(4)
        self._machine_dots = []
        for _ in range(2):  # max_machines par défaut 2, on redimensionne dans refresh
            dot = QLabel("●")
            dot.setFixedSize(18, 18)
            dot.setAlignment(Qt.AlignCenter)
            dot.setFont(QFont("Segoe UI", 12))
            dot.setStyleSheet("color: #333; background: transparent; border: none;")
            bar_lay.addWidget(dot)
            self._machine_dots.append(dot)
        bar_lay.addStretch()

        self._acct_machines_lbl = QLabel("- / - PC")
        self._acct_machines_lbl.setFont(QFont("Segoe UI", 10, QFont.Bold))
        self._acct_machines_lbl.setStyleSheet("color: #aaa; background: transparent; border: none;")

        machines_row.addStretch()
        machines_row.addWidget(self._acct_machines_bar)
        machines_row.addWidget(self._acct_machines_lbl)
        machines_row.addStretch()
        layout.addLayout(machines_row)

        # Liste des noms de machines activées
        self._acct_machines_detail = QLabel("")
        self._acct_machines_detail.setAlignment(Qt.AlignCenter)
        self._acct_machines_detail.setFont(QFont("Segoe UI", 9))
        self._acct_machines_detail.setStyleSheet(
            "color: #666; background: transparent; border: none;"
        )
        self._acct_machines_detail.setWordWrap(True)
        layout.addSpacing(2)
        layout.addWidget(self._acct_machines_detail)

        # ── Newsletter ────────────────────────────────────────────────────
        layout.addSpacing(10)
        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setStyleSheet("background: #222; border: none; max-height: 1px;")
        layout.addWidget(sep)
        layout.addSpacing(6)

        # Lien vers la page newsletter du site (inscription gérée côté web,
        # comme le menu « Communauté → Newsletter »).
        self._newsletter_link = QLabel(
            tr("lu_f_newsletter", NEWSLETTER_URL=NEWSLETTER_URL, a0=tr('newsletter_subscribe'))
        )
        self._newsletter_link.setFont(QFont("Segoe UI", 10))
        self._newsletter_link.setStyleSheet("background: transparent;")
        self._newsletter_link.setOpenExternalLinks(True)
        self._newsletter_link.setCursor(QCursor(Qt.PointingHandCursor))
        layout.addWidget(self._newsletter_link)

        layout.addStretch()

        self._acct_logout_status = QLabel()
        self._acct_logout_status.setAlignment(Qt.AlignCenter)
        self._acct_logout_status.setFont(QFont("Segoe UI", 10))
        self._acct_logout_status.setWordWrap(True)
        layout.addWidget(self._acct_logout_status)

        # Boîtier MyStrow branché : reproposer son activation à la demande
        # (après « Ne plus me le proposer », c'est le seul chemin : les
        # boîtiers DMY n'ont pas de numéro gravé à taper sur /activate).
        try:
            from boitier_detect import _usb_ids
            boitier_branche = bool(_usb_ids())
        except Exception:
            boitier_branche = False
        win = self.parent()
        if boitier_branche and getattr(win, "_boitier_detector", None):
            btn_bx = QPushButton(tr("bx_btn_check"))
            btn_bx.setFixedHeight(34)
            btn_bx.setCursor(QCursor(Qt.PointingHandCursor))
            btn_bx.setStyleSheet("""
                QPushButton {
                    background: #2a2610; color: #FFD60A;
                    border: 1px solid #FFD60A55; border-radius: 6px;
                    font-size: 11px; font-weight: bold;
                }
                QPushButton:hover { background: #3a3414; border-color: #FFD60Aaa; }
            """)

            def _check_boitier():
                self.accept()   # la carte ne s'ouvre jamais par-dessus une modale
                QTimer.singleShot(300, win._boitier_detector.check_now)
            btn_bx.clicked.connect(_check_boitier)
            layout.addWidget(btn_bx)

        self._btn_renew = QPushButton(tr("btn_renew_plan"))
        self._btn_renew.setFixedHeight(34)
        self._btn_renew.setCursor(QCursor(Qt.PointingHandCursor))
        self._btn_renew.setStyleSheet(_BTN_GREEN)
        self._btn_renew.clicked.connect(self._go_to_purchase)
        self._btn_renew.hide()
        layout.addWidget(self._btn_renew)

        self._btn_portal = QPushButton(tr("btn_manage_sub"))
        self._btn_portal.setFixedHeight(34)
        self._btn_portal.setCursor(QCursor(Qt.PointingHandCursor))
        self._btn_portal.setStyleSheet("""
            QPushButton {
                background: #1a1a2e; color: #00d4ff;
                border: 1px solid #00d4ff44; border-radius: 6px;
                font-size: 11px; font-weight: bold;
            }
            QPushButton:hover { background: #0d0d1f; border-color: #00d4ff99; }
            QPushButton:disabled { color: #444; border-color: #333; }
        """)
        self._btn_portal.clicked.connect(self._do_open_portal)
        self._btn_portal.hide()
        layout.addWidget(self._btn_portal)

        btn_row = QHBoxLayout()

        btn_close = QPushButton(tr("btn_close"))
        btn_close.setFixedHeight(32)
        btn_close.setStyleSheet(_BTN_SECONDARY)
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)

        btn_logout = QPushButton(tr("btn_logout"))
        btn_logout.setFixedHeight(32)
        btn_logout.setStyleSheet("""
            QPushButton {
                background: #5a1a1a; color: #ff8888; border: 1px solid #8a3a3a;
                border-radius: 4px; font-size: 11px;
            }
            QPushButton:hover { background: #7a2a2a; color: white; }
        """)
        btn_logout.setCursor(QCursor(Qt.PointingHandCursor))
        btn_logout.clicked.connect(self._do_logout)
        self._btn_logout = btn_logout
        btn_row.addWidget(btn_logout)

        layout.addLayout(btn_row)
        return page

    def _build_page_purchase(self):
        page = QWidget()
        root = QVBoxLayout(page)
        root.setContentsMargins(34, 28, 34, 22)
        root.setSpacing(0)

        CARD_W    = 268
        SEP_STYLE = "background:#282828;border:none;max-height:1px;min-height:1px;"

        def _separator():
            sep = QFrame()
            sep.setFrameShape(QFrame.HLine)
            sep.setStyleSheet(SEP_STYLE)
            return sep

        def _feature_label(text, accent):
            f = QLabel(f'<span style="color:{accent};">\u2713</span>&nbsp;&nbsp;{text}')
            f.setFont(QFont("Segoe UI", 9))
            f.setStyleSheet("color:#9a9a9a;background:transparent;border:none;")
            f.setWordWrap(True)
            return f

        def _cta_style(accent):
            return f"""
                QPushButton {{
                    background:{accent};color:#0a0a0a;border:none;
                    border-radius:7px;font-size:12px;font-weight:bold;padding:0 12px;
                }}
                QPushButton:hover {{ background:#ffffff; }}
            """

        def _card_header(cl, icon, plan_title, badge, accent):
            h_row = QHBoxLayout()
            h_row.setSpacing(8)
            icon_lbl = QLabel(icon)
            icon_lbl.setFont(QFont("Segoe UI", 20))
            icon_lbl.setStyleSheet("background:transparent;border:none;")
            icon_lbl.setFixedWidth(30)
            h_row.addWidget(icon_lbl)
            name_lbl = QLabel(plan_title)
            name_lbl.setFont(QFont("Segoe UI", 14, QFont.Bold))
            name_lbl.setStyleSheet("color:#fff;background:transparent;border:none;")
            h_row.addWidget(name_lbl)
            h_row.addStretch()
            if badge:
                b = QLabel(badge)
                b.setFont(QFont("Segoe UI", 7, QFont.Bold))
                b.setStyleSheet(
                    f"color:#0a0a0a;background:{accent};border:none;"
                    "border-radius:4px;padding:3px 7px;"
                )
                h_row.addWidget(b)
            cl.addLayout(h_row)

        # -- Titre --------------------------------------------------------
        title = QLabel(tr("page_purchase_title"))
        title.setFont(QFont("Segoe UI", 19, QFont.Bold))
        title.setStyleSheet("color: #ffffff; background: transparent;")
        title.setAlignment(Qt.AlignCenter)
        root.addWidget(title)

        root.addSpacing(7)

        sub = QLabel(tr("page_purchase_sub"))
        sub.setFont(QFont("Segoe UI", 10))
        sub.setStyleSheet("color: #7a7a7a; background: transparent;")
        sub.setAlignment(Qt.AlignCenter)
        sub.setWordWrap(True)
        root.addWidget(sub)

        root.addSpacing(24)

        # -- Rangee 3 cartes cote a cote -----------------------------------
        cards_row = QHBoxLayout()
        cards_row.setSpacing(16)

        # -- Helper carte simple (Gratuit & Lifetime) ----------------------
        def _plan_card(icon, plan_title, price, billing, features, link_key, accent, badge=""):
            card = QFrame()
            card.setAttribute(Qt.WA_StyledBackground, True)
            card.setMinimumWidth(CARD_W)
            card.setStyleSheet(f"""
                QFrame {{
                    background: qlineargradient(x1:0,y1:0,x2:0,y2:1,
                        stop:0 #1c1c1c, stop:1 #151515);
                    border: 1px solid #2e2e2e;
                    border-top: 3px solid {accent};
                    border-radius: 12px;
                }}
                QFrame:hover {{
                    background: qlineargradient(x1:0,y1:0,x2:0,y2:1,
                        stop:0 #242424, stop:1 #1b1b1b);
                    border-color: {accent}66;
                    border-top-color: {accent};
                }}
            """)

            cl = QVBoxLayout(card)
            cl.setContentsMargins(22, 20, 22, 20)
            cl.setSpacing(0)

            _card_header(cl, icon, plan_title, badge, accent)
            cl.addSpacing(14)

            p_lbl = QLabel(price)
            p_lbl.setFont(QFont("Segoe UI", 28, QFont.Bold))
            p_lbl.setStyleSheet(f"color:{accent};background:transparent;border:none;")
            cl.addWidget(p_lbl)

            bl_lbl = QLabel(billing)
            bl_lbl.setFont(QFont("Segoe UI", 9))
            bl_lbl.setStyleSheet("color:#6a6a6a;background:transparent;border:none;")
            bl_lbl.setWordWrap(True)
            cl.addWidget(bl_lbl)

            cl.addSpacing(16)
            cl.addWidget(_separator())
            cl.addSpacing(14)

            for feat in features:
                cl.addWidget(_feature_label(feat, accent))
                cl.addSpacing(8)

            cl.addStretch()

            btn = QPushButton(tr("btn_choose") if link_key else tr("lu_start_free"))
            btn.setFixedHeight(38)
            btn.setCursor(QCursor(Qt.PointingHandCursor))
            btn.setStyleSheet(_cta_style(accent))
            if link_key:
                btn.clicked.connect(lambda checked=False, k=link_key: webbrowser.open(STRIPE_LINKS[k]))
                card.setCursor(QCursor(Qt.PointingHandCursor))
                card.mousePressEvent = lambda e, k=link_key: webbrowser.open(STRIPE_LINKS[k])
            else:
                btn.clicked.connect(self.reject)
            cl.addWidget(btn)
            return card

        # -- Carte Pro : toggle Mensuel / Annuel ---------------------------
        def _pro_card_widget():
            ACCENT = "#4a9eff"
            _annual = [False]

            card = QFrame()
            card.setAttribute(Qt.WA_StyledBackground, True)
            card.setMinimumWidth(CARD_W)
            card.setStyleSheet(f"""
                QFrame {{
                    background: qlineargradient(x1:0,y1:0,x2:0,y2:1,
                        stop:0 #1a2138, stop:1 #101725);
                    border: 1px solid {ACCENT}88;
                    border-top: 3px solid {ACCENT};
                    border-radius: 12px;
                }}
            """)

            cl = QVBoxLayout(card)
            cl.setContentsMargins(22, 20, 22, 20)
            cl.setSpacing(0)

            _card_header(cl, "\u26a1", "Pro", tr("lu_popular"), ACCENT)
            cl.addSpacing(12)

            # Toggle Mensuel / Annuel
            tog_row = QHBoxLayout()
            tog_row.setSpacing(0)
            btn_m = QPushButton(tr("lu_monthly"))
            btn_a = QPushButton(tr("lu_yearly"))
            for _b in (btn_m, btn_a):
                _b.setFixedHeight(26)
                _b.setCursor(QCursor(Qt.PointingHandCursor))
            _S_ON  = lambda r: f"QPushButton{{background:{ACCENT};color:#0a0a0a;border:1px solid {ACCENT};border-radius:{r};font-size:9px;font-weight:bold;padding:0 12px;}}"
            _S_OFF = lambda r: f"QPushButton{{background:#161c2c;color:#6a7386;border:1px solid #2c3446;border-radius:{r};font-size:9px;font-weight:bold;padding:0 12px;}}"
            btn_m.setStyleSheet(_S_ON("5px 0 0 5px"))
            btn_a.setStyleSheet(_S_OFF("0 5px 5px 0"))
            tog_row.addWidget(btn_m)
            tog_row.addWidget(btn_a)

            saving_badge = QLabel(" \u221250% ")
            saving_badge.setFont(QFont("Segoe UI", 7, QFont.Bold))
            saving_badge.setStyleSheet(
                "color:#0a0a0a;background:#22c55e;border:none;"
                "border-radius:4px;padding:2px 6px;margin-left:7px;"
            )
            saving_badge.hide()
            tog_row.addWidget(saving_badge)
            tog_row.addStretch()
            cl.addLayout(tog_row)

            cl.addSpacing(14)

            # Prix dynamique
            price_lbl = QLabel("19,99 \u20ac")
            price_lbl.setFont(QFont("Segoe UI", 28, QFont.Bold))
            price_lbl.setStyleSheet(f"color:{ACCENT};background:transparent;border:none;")
            cl.addWidget(price_lbl)

            billing_lbl = QLabel(tr("lu_excl_tax_month", ttc="23,99 \u20ac"))
            billing_lbl.setFont(QFont("Segoe UI", 9))
            billing_lbl.setStyleSheet("color:#6a6a6a;background:transparent;border:none;")
            billing_lbl.setWordWrap(True)
            cl.addWidget(billing_lbl)

            cl.addSpacing(16)
            cl.addWidget(_separator())
            cl.addSpacing(14)

            for feat in [tr("plan_monthly_f1"), tr("plan_monthly_f2"), tr("plan_monthly_f3")]:
                cl.addWidget(_feature_label(feat, ACCENT))
                cl.addSpacing(8)

            cl.addStretch()

            cta = QPushButton(tr("btn_choose"))
            cta.setFixedHeight(38)
            cta.setCursor(QCursor(Qt.PointingHandCursor))
            cta.setStyleSheet(_cta_style(ACCENT))
            cta.clicked.connect(lambda: webbrowser.open(
                STRIPE_LINKS["annual"] if _annual[0] else STRIPE_LINKS["monthly"]))
            cl.addWidget(cta)

            def _toggle(annual):
                _annual[0] = annual
                if annual:
                    price_lbl.setText("9,99 \u20ac")
                    # Le prix reste un litteral UNIQUE ici : le recopier dans les
                    # 3 langues du dictionnaire ferait 3 endroits de plus a tenir
                    # a jour a chaque changement de tarif.
                    # Montants HT (prix Stripe hors taxes), TTC = particulier en France.
                    billing_lbl.setText(tr("lu_billed_yearly", price="119,88 \u20ac",
                                           ttc="11,99 \u20ac"))
                    saving_badge.show()
                    btn_m.setStyleSheet(_S_OFF("5px 0 0 5px"))
                    btn_a.setStyleSheet(_S_ON("0 5px 5px 0"))
                else:
                    price_lbl.setText("19,99 \u20ac")
                    billing_lbl.setText(tr("lu_excl_tax_month", ttc="23,99 \u20ac"))
                    saving_badge.hide()
                    btn_m.setStyleSheet(_S_ON("5px 0 0 5px"))
                    btn_a.setStyleSheet(_S_OFF("0 5px 5px 0"))

            btn_m.clicked.connect(lambda: _toggle(False))
            btn_a.clicked.connect(lambda: _toggle(True))
            return card

        # -- Assembler les 3 cartes ----------------------------------------
        cards_row.addWidget(_plan_card(
            "\U0001f3a8", tr("plan_free_name"), "0 \u20ac", tr("plan_free_billing", days=TRIAL_DAYS),
            [tr("plan_free_f1", days=TRIAL_DAYS), tr("plan_free_f2"), tr("plan_free_f3")],
            link_key=None, accent="#6b7280",
        ), 1)
        cards_row.addWidget(_pro_card_widget(), 1)
        cards_row.addWidget(_plan_card(
            "\u267e\ufe0f", tr("plan_lifetime_name"), "299,99 \u20ac", tr("plan_lifetime_billing", ttc="359,99 \u20ac"),
            [tr("plan_monthly_f1"), tr("plan_lifetime_f2"), tr("plan_lifetime_f3")],
            "lifetime", accent="#a78bfa", badge=tr("lu_best_price"),
        ), 1)
        root.addLayout(cards_row, 1)

        root.addSpacing(18)

        # -- Badge Stripe ---------------------------------------------------
        stripe_lbl = QLabel(tr("stripe_secure"))
        stripe_lbl.setFont(QFont("Segoe UI", 9))
        stripe_lbl.setStyleSheet("color: #555; background: transparent;")
        stripe_lbl.setAlignment(Qt.AlignCenter)
        stripe_lbl.setWordWrap(True)
        root.addWidget(stripe_lbl)

        root.addSpacing(8)

        btn_paid = QPushButton(tr("btn_already_paid"))
        btn_paid.setFixedHeight(26)
        btn_paid.setCursor(QCursor(Qt.PointingHandCursor))
        btn_paid.setStyleSheet("""
            QPushButton {
                background: transparent; color: #4CAF50;
                border: none; font-size: 11px;
            }
            QPushButton:hover { color: #81c784; text-decoration: underline; }
        """)
        btn_paid.clicked.connect(lambda: self._show_page(0))
        root.addWidget(btn_paid, alignment=Qt.AlignCenter)

        root.addSpacing(8)

        # -- Boutons bas ----------------------------------------------------
        _BTN_PAGE = """
            QPushButton {
                background: #1b1b1b; color: #9a9a9a; border: 1px solid #303030;
                border-radius: 6px; font-size: 11px; padding: 0 18px;
            }
            QPushButton:hover { background: #242424; color: #fff; border-color: #4a4a4a; }
        """

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        btn_back = QPushButton(tr("btn_back_account"))
        btn_back.setFixedHeight(32)
        btn_back.setCursor(QCursor(Qt.PointingHandCursor))
        btn_back.setStyleSheet(_BTN_PAGE)
        btn_back.clicked.connect(lambda: self._show_page(0))
        btn_row.addWidget(btn_back)

        btn_row.addStretch()

        btn_close = QPushButton(tr("btn_close"))
        btn_close.setFixedHeight(32)
        btn_close.setMinimumWidth(110)
        btn_close.setCursor(QCursor(Qt.PointingHandCursor))
        btn_close.setStyleSheet(_BTN_PAGE)
        btn_close.clicked.connect(self.reject)
        btn_row.addWidget(btn_close)

        root.addLayout(btn_row)
        return page

    # ----------------------------------------------------------
    # Navigation
    # ----------------------------------------------------------

    def _go_to_purchase(self):
        self._show_page(3)

    # ----------------------------------------------------------
    # Logique compte
    # ----------------------------------------------------------

    def _refresh_account_page(self, license_result: LicenseResult):
        info = get_license_info()
        email = info.get("email", "-")

        if license_result.state == LicenseState.LICENSE_ACTIVE:
            if license_result.days_remaining:
                plan_text = tr("plan_active_days", days=license_result.days_remaining)
            else:
                plan_text = tr("plan_active")
            self._acct_plan.setStyleSheet("color: #4CAF50;")
            self._btn_renew.hide()
            self._btn_portal.show()
        elif license_result.state == LicenseState.TRIAL_ACTIVE:
            plan_text = tr("plan_trial", days=license_result.days_remaining)
            self._acct_plan.setStyleSheet("color: #c47f17;")
            self._btn_renew.show()
            self._btn_portal.hide()
        elif license_result.state == LicenseState.TRIAL_EXPIRED:
            plan_text = tr("plan_trial_expired")
            self._acct_plan.setStyleSheet("color: #ff5555;")
            self._btn_renew.show()
        elif license_result.state == LicenseState.LICENSE_EXPIRED:
            plan_text = tr("plan_license_expired")
            self._acct_plan.setStyleSheet("color: #ff5555;")
            self._btn_renew.show()
        else:
            plan_text = license_result.message or tr("plan_unknown")
            self._acct_plan.setStyleSheet("color: #aaa;")
            self._btn_renew.hide()

        self._acct_plan.setText(plan_text)
        self._acct_machine.setText(email)
        self._acct_logout_status.clear()

        # ── Mise à jour compteur PC ───────────────────────────────────────
        used = getattr(license_result, "machines_used", 0)
        maxm = getattr(license_result, "machines_max", 2)
        # Redimensionner les dots si max_machines a changé
        bar_lay = self._acct_machines_bar.layout()
        while len(self._machine_dots) < maxm:
            dot = QLabel("●")
            dot.setFixedSize(18, 18)
            dot.setAlignment(Qt.AlignCenter)
            from PySide6.QtGui import QFont as _QFont
            dot.setFont(_QFont("Segoe UI", 12))
            dot.setStyleSheet("color: #333; background: transparent; border: none;")
            bar_lay.insertWidget(bar_lay.count() - 1, dot)
            self._machine_dots.append(dot)
        while len(self._machine_dots) > maxm:
            dot = self._machine_dots.pop()
            bar_lay.removeWidget(dot)
            dot.deleteLater()
        # Colorier les dots
        full_color  = "#4CAF50" if used < maxm else "#f44336"
        empty_color = "#333"
        for i, dot in enumerate(self._machine_dots):
            dot.setStyleSheet(
                f"color: {full_color if i < used else empty_color};"
                " background: transparent; border: none;"
            )
        lbl_color = "#4CAF50" if used < maxm else "#f44336"
        self._acct_machines_lbl.setStyleSheet(
            f"color: {lbl_color}; background: transparent; border: none; font-weight: bold;"
        )
        pc_word = tr("pc_unit") if maxm <= 2 else tr("devices_unit")
        plural = "s" if used > 1 else ""
        self._acct_machines_lbl.setText(f"{used} / {maxm} {pc_word} {tr('pc_activated_label')}{plural}")

        # Noms des machines activées
        mlist = getattr(license_result, "machines_list", [])
        if mlist:
            names = [m.get("label") or m.get("id", "?")[:20] for m in mlist]
            self._acct_machines_detail.setText("  ·  ".join(names))
        else:
            self._acct_machines_detail.setText("")

    def _do_open_portal(self):
        """Ouvre le Stripe Customer Portal pour gérer l'abonnement."""
        webbrowser.open("https://billing.stripe.com/p/login/00w3cneNnbVudJm8AQ08g00")
        self._acct_logout_status.setStyleSheet("color: #4CAF50;")
        self._acct_logout_status.setText(tr("portal_opened"))

    def _do_logout(self):
        self._btn_logout.setEnabled(False)
        self._acct_logout_status.setStyleSheet("color: #aaa;")
        self._acct_logout_status.setText(tr("logging_out"))
        QApplication.processEvents()

        success, message = deactivate_machine()

        if success:
            self._acct_logout_status.setStyleSheet("color: #4CAF50;")
            self._acct_logout_status.setText(tr("logged_out_restart"))
            self._btn_logout.hide()
        else:
            self._acct_logout_status.setStyleSheet("color: #ff5555;")
            self._acct_logout_status.setText(message)
            self._btn_logout.setEnabled(True)

    # ----------------------------------------------------------
    # Logique login
    # ----------------------------------------------------------

    def _toggle_pwd_visible(self):
        visible = self._pwd_edit.echoMode() == QLineEdit.Password
        self._pwd_edit.setEchoMode(QLineEdit.Normal if visible else QLineEdit.Password)
        self._pwd_eye.setIcon(_eye_icon(visible))
        self._pwd_eye.setText(tr("tip_hide_password" if visible else "tip_show_password"))

    def _do_forgot_password(self):
        prefill = self._email_edit.text().strip()
        dlg = ForgotPasswordDialog(prefill_email=prefill, parent=self)
        dlg.exec()

    def _do_login(self):
        email = self._email_edit.text().strip()
        # Le mot de passe est nettoyé comme l'email : celui envoyé par mail se
        # colle presque toujours avec une espace parasite (il est en fin de
        # ligne dans le message, et ses caractères %#$ empêchent la sélection
        # au double-clic). Le champ étant masqué, cette espace est INVISIBLE et
        # Firebase compare des octets : l'utilisateur ne voit qu'un
        # « mot de passe incorrect » qu'il ne peut pas expliquer. Les mots de
        # passe générés ne contiennent jamais d'espace (_generate_password :
        # lettres, chiffres, !@#$%), le nettoyage ne peut donc rien casser.
        pwd   = self._pwd_edit.text().strip()

        if not email or "@" not in email:
            self._login_status.setStyleSheet("color: #ff5555;")
            self._login_status.setText(tr("err_login_email"))
            return
        if not pwd:
            self._login_status.setStyleSheet("color: #ff5555;")
            self._login_status.setText(tr("err_login_password"))
            return

        self._btn_login.setEnabled(False)
        self._login_progress.show()
        self._login_status.setStyleSheet("color: #aaa;")
        self._login_status.setText(tr("logging_in"))
        QApplication.processEvents()

        success, message = login_account(email, pwd)

        self._login_progress.hide()
        self._btn_login.setEnabled(True)
        self._login_done(success, message)

    # Délai laissé pour se connecter dans le navigateur (choix du compte,
    # double authentification Apple…)
    _OAUTH_TIMEOUT_S = 300

    def _do_oauth(self, provider: str):
        if self._oauth is not None:
            return
        self._login_status.setStyleSheet("color: #aaa;")
        self._login_status.setText(tr("oauth_waiting"))
        self._btn_send_pwd.hide()
        self._btn_manage_devices.hide()
        self._oauth = OAuthLoginSession(provider)
        try:
            self._oauth.start()
        except Exception as e:
            self._end_oauth()
            self._login_status.setStyleSheet("color: #ff5555;")
            self._login_status.setText(str(e))
            return
        self._oauth_deadline = time.monotonic() + self._OAUTH_TIMEOUT_S
        self._set_oauth_busy(True)
        self._oauth_timer.start()

    def _set_oauth_busy(self, busy: bool):
        for w in (self._btn_login, self._btn_google, self._btn_apple,
                  self._email_edit, self._pwd_edit):
            w.setEnabled(not busy)
        self._btn_oauth_cancel.setVisible(busy)
        self._login_progress.setVisible(busy)

    def _end_oauth(self):
        self._oauth_timer.stop()
        if self._oauth is not None:
            self._oauth.close()
            self._oauth = None
        self._set_oauth_busy(False)
        if self._login_status.text() == tr("oauth_waiting"):
            self._login_status.setText("")

    def _poll_oauth(self):
        s = self._oauth
        if s is None:
            return
        if s.result:
            result = s.result
            self._end_oauth()
            # Le navigateur est passé devant : on ramène MyStrow
            self.raise_()
            self.activateWindow()
            self._login_progress.show()
            self._login_status.setStyleSheet("color: #aaa;")
            self._login_status.setText(tr("logging_in"))
            QApplication.processEvents()
            success, message = login_with_refresh_token(result["refresh_token"], result["email"])
            self._login_progress.hide()
            self._login_done(success, message)
        elif s.error or time.monotonic() > self._oauth_deadline:
            message = s.error or tr("oauth_timeout")
            self._end_oauth()
            self._login_status.setStyleSheet("color: #ff5555;")
            self._login_status.setText(message)

    def done(self, r):
        # Fermeture pendant l'attente : libérer le port local
        if getattr(self, "_oauth", None) is not None:
            self._end_oauth()
        super().done(r)

    def _login_done(self, success: bool, message: str):
        if success:
            self._btn_send_pwd.hide()
            self._btn_manage_devices.hide()
            self._success_label.setText(tr("welcome_msg", message=message))
            self._show_page(1)
            self.activation_success.emit()
            QTimer.singleShot(2000, self.accept)
        else:
            self._login_status.setStyleSheet("color: #ff5555;")
            self._login_status.setText(message)
            # Afficher le bouton de réception par mail si mauvais mot de passe
            wrong_creds = any(w in message.lower() for w in
                              ("incorrect", "mot de passe", "invalid", "password"))
            # Limite d'appareils (message de firebase_client.add_machine,
            # traduit : on compare au texte de la langue courante)
            # (2e ligne seulement : la 1re contient le nombre de postes)
            trop_de_postes = (tr("fbc3_044").splitlines()[-1] in message
                              or "appareils maximum" in message)
            self._btn_send_pwd.setVisible(wrong_creds and not trop_de_postes)
            self._btn_manage_devices.setVisible(trop_de_postes)


# ============================================================
# DIALOGUE D'AVERTISSEMENT (expire bientot)
# ============================================================

class LicenseWarningDialog(QDialog):
    """
    Dialogue affiche au demarrage quand l'essai ou la licence
    arrive bientot a expiration.
    """

    def __init__(self, result: LicenseResult, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("dlg_account_ttl"))
        self.setFixedSize(380, 190)
        self.setWindowFlags(
            self.windowFlags()
            & ~Qt.WindowContextHelpButtonHint
            | Qt.WindowCloseButtonHint
        )

        self.setStyleSheet("""
            QDialog { background: #1a1a1a; }
            QLabel { color: white; border: none; }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(25, 20, 25, 20)
        layout.setSpacing(12)

        if result.state == LicenseState.TRIAL_ACTIVE:
            title_text = tr("warn_trial_soon")
            color = "#c47f17"
        else:
            title_text = tr("warn_lic_soon")
            color = "#c47f17"

        title = QLabel(title_text)
        title.setFont(QFont("Segoe UI", 13, QFont.Bold))
        title.setStyleSheet(f"color: {color};")
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)

        msg = QLabel(result.message)
        msg.setFont(QFont("Segoe UI", 11))
        msg.setAlignment(Qt.AlignCenter)
        msg.setWordWrap(True)
        layout.addWidget(msg)

        layout.addStretch()

        btn_layout = QHBoxLayout()

        btn_later = QPushButton(tr("btn_continue"))
        btn_later.setFixedHeight(32)
        btn_later.setCursor(QCursor(Qt.PointingHandCursor))
        btn_later.setStyleSheet(_BTN_SECONDARY)
        btn_later.clicked.connect(self.accept)
        btn_layout.addWidget(btn_later)

        btn_activate = QPushButton(result.action_label or tr("btn_my_account"))
        btn_activate.setFixedHeight(32)
        btn_activate.setCursor(QCursor(Qt.PointingHandCursor))
        btn_activate.setStyleSheet(_BTN_PRIMARY)
        btn_activate.clicked.connect(lambda: self.done(2))
        btn_layout.addWidget(btn_activate)

        layout.addLayout(btn_layout)


class LoginSuccessDialog(QDialog):
    """
    Popup affiche apres une reconnexion reussie.
    Propose d'activer la sortie DMX si la licence le permet.
    """

    ACTIVATE_DMX = 2

    def __init__(self, dmx_allowed: bool = False, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("dlg_account_ttl"))
        self.setFixedSize(340, 175 if dmx_allowed else 140)
        self.setWindowFlags(
            self.windowFlags()
            & ~Qt.WindowContextHelpButtonHint
            | Qt.WindowCloseButtonHint
        )
        self.setStyleSheet("QDialog { background: #1a1a1a; } QLabel { color: white; border: none; }")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(25, 20, 25, 20)
        layout.setSpacing(10)

        title = QLabel(tr("login_success_title"))
        title.setFont(QFont("Segoe UI", 13, QFont.Bold))
        title.setStyleSheet("color: #4caf50;")
        title.setAlignment(Qt.AlignCenter)
        layout.addWidget(title)

        sub = QLabel(tr("login_success_sub"))
        sub.setFont(QFont("Segoe UI", 10))
        sub.setAlignment(Qt.AlignCenter)
        layout.addWidget(sub)

        layout.addStretch()

        btn_row = QHBoxLayout()

        btn_close = QPushButton(tr("btn_continue"))
        btn_close.setFixedHeight(32)
        btn_close.setCursor(QCursor(Qt.PointingHandCursor))
        btn_close.setStyleSheet(_BTN_SECONDARY)
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)

        if dmx_allowed:
            btn_dmx = QPushButton(tr("btn_activate_dmx"))
            btn_dmx.setFixedHeight(32)
            btn_dmx.setCursor(QCursor(Qt.PointingHandCursor))
            btn_dmx.setStyleSheet(_BTN_PRIMARY)
            btn_dmx.clicked.connect(lambda: self.done(self.ACTIVATE_DMX))
            btn_row.addWidget(btn_dmx)

        layout.addLayout(btn_row)
