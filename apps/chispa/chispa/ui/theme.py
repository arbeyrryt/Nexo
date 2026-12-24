"""Paleta pastel pálida de Chispa."""
from ..config import app_root

ARROW = (app_root() / "assets" / "arrow.svg").as_posix()

C = {
    "bg": "#FBF8F4",        # crema
    "side": "#F4EEFA",      # lavanda muy clara
    "card": "#FFFFFF",
    "border": "#ECE4F3",
    "lav": "#D9C8EC",       # lavanda
    "lav_d": "#C3A9E3",
    "pink": "#FFD6E5",      # rosa
    "pink_d": "#FFB8D1",
    "blue": "#D3E9FF",      # celeste
    "mint": "#D2F2E3",      # menta
    "mint_d": "#A9E2C6",
    "peach": "#FFE3CC",     # melocotón
    "butter": "#FFF3C4",    # mantequilla
    "text": "#4A4458",
    "muted": "#8E8699",
}

QSS = f"""
* {{ font-family: 'Segoe UI', 'Segoe UI Emoji'; font-size: 10.5pt; color: {C['text']}; }}
QMainWindow, QWidget#page {{ background: {C['bg']}; }}
QWidget#sidebar {{ background: {C['side']}; border-right: 1px solid {C['border']}; }}
QLabel#logo {{ font-size: 22pt; font-weight: 800; color: #9B7FC8; padding: 18px 8px 0 8px; }}
QLabel#tagline {{ color: {C['muted']}; font-size: 9pt; padding: 0 8px 18px 10px; }}
QLabel#h1 {{ font-size: 18pt; font-weight: 700; }}
QLabel#sub {{ color: {C['muted']}; }}
QLabel#status {{ color: {C['muted']}; font-size: 9.5pt; }}
QPushButton#nav {{ text-align: left; padding: 11px 16px; border: none; border-radius: 12px; background: transparent; font-size: 11pt; }}
QPushButton#nav:hover {{ background: {C['lav']}; }}
QPushButton#nav:checked {{ background: {C['card']}; font-weight: 700; border: 1px solid {C['border']}; }}
QFrame#card {{ background: {C['card']}; border: 1px solid {C['border']}; border-radius: 18px; }}
QFrame#drop {{ background: {C['card']}; border: 2px dashed {C['lav_d']}; border-radius: 22px; }}
QFrame#drop[hover="true"] {{ background: {C['pink']}; border-color: {C['pink_d']}; }}
QPushButton {{ background: {C['lav']}; border: none; border-radius: 12px; padding: 9px 16px; font-weight: 600; }}
QPushButton:hover {{ background: {C['lav_d']}; }}
QPushButton:disabled {{ background: #EEEAF2; color: #B9B2C4; }}
QPushButton#primary {{ background: {C['pink_d']}; font-size: 12pt; padding: 13px 26px; border-radius: 16px; }}
QPushButton#primary:hover {{ background: #FF9EC2; }}
QPushButton#soft {{ background: {C['blue']}; }}
QPushButton#soft:hover {{ background: #B9DBFF; }}
QPushButton#like {{ background: {C['mint']}; }}
QPushButton#like:hover, QPushButton#like:checked {{ background: {C['mint_d']}; }}
QPushButton#dislike {{ background: {C['peach']}; }}
QPushButton#dislike:hover, QPushButton#dislike:checked {{ background: #FFC9A0; }}
QPushButton#seg {{ background: {C['card']}; border: 1px solid {C['border']}; border-radius: 14px; padding: 12px; text-align: left; }}
QPushButton#seg:checked {{ background: {C['butter']}; border: 2px solid #F2DC8A; }}
QComboBox, QSpinBox, QDoubleSpinBox, QLineEdit {{ background: {C['card']}; border: 1px solid {C['border']};
    border-radius: 10px; padding: 6px 10px; min-height: 22px; }}
QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QLineEdit:focus {{ border: 1px solid {C['lav_d']}; }}
QComboBox::drop-down {{ border: none; width: 28px; }}
QComboBox::down-arrow {{ image: url({ARROW}); width: 12px; height: 8px; }}
QComboBox QAbstractItemView {{ background: {C['card']}; border: 1px solid {C['border']}; selection-background-color: {C['lav']}; }}
QCheckBox::indicator {{ width: 18px; height: 18px; border-radius: 6px; border: 1px solid {C['lav_d']}; background: {C['card']}; }}
QCheckBox::indicator:checked {{ background: {C['lav_d']}; }}
QProgressBar {{ background: {C['side']}; border: none; border-radius: 9px; height: 18px; text-align: center; font-size: 9pt; }}
QProgressBar::chunk {{ border-radius: 9px; background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 {C['lav_d']}, stop:0.5 {C['pink_d']}, stop:1 #FFD3A8); }}
QPlainTextEdit, QListWidget {{ background: {C['card']}; border: 1px solid {C['border']}; border-radius: 14px; padding: 8px; }}
QListWidget::item {{ padding: 6px; border-radius: 8px; }}
QListWidget::item:selected {{ background: {C['lav']}; }}
QScrollArea {{ border: none; background: transparent; }}
QScrollBar:vertical {{ background: {C['side']}; width: 16px; margin: 2px; border-radius: 7px; }}
QScrollBar::handle:vertical {{ background: {C['lav_d']}; border-radius: 6px; min-height: 48px; margin: 1px; }}
QScrollBar::handle:vertical:hover {{ background: #A98BD6; }}
QScrollBar::handle:vertical:pressed {{ background: #9B7FC8; }}
QScrollBar:horizontal {{ background: {C['side']}; height: 16px; margin: 2px; border-radius: 7px; }}
QScrollBar::handle:horizontal {{ background: {C['lav_d']}; border-radius: 6px; min-width: 48px; margin: 1px; }}
QScrollBar::handle:horizontal:hover {{ background: #A98BD6; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QPushButton#grouphead {{ background: transparent; text-align: left; padding: 8px 10px; font-size: 11.5pt; font-weight: 700; }}
QPushButton#grouphead:hover {{ background: {C['side']}; }}
QLabel#chip {{ background: {C['blue']}; border-radius: 9px; padding: 2px 8px; font-size: 8.5pt; }}
QLabel#score {{ background: {C['butter']}; border-radius: 10px; padding: 3px 9px; font-weight: 700; }}
QToolTip {{ background: {C['card']}; border: 1px solid {C['border']}; padding: 6px; }}
QPushButton#pill {{ background: {C['card']}; border: 1px solid {C['border']}; border-radius: 12px; padding: 7px 12px; font-weight: 600; }}
QPushButton#pill:hover {{ background: {C['side']}; }}
QPushButton#pill:checked {{ background: {C['butter']}; border: 2px solid #F2DC8A; }}
QPushButton#danger {{ background: {C['peach']}; padding: 7px 12px; }}
QPushButton#danger:hover {{ background: #FFD0AE; }}
QPushButton#small {{ padding: 7px 12px; }}
QPlainTextEdit#term {{ background: #2E2838; color: #C9F2DE; border: 1px solid #3E3550; border-radius: 14px; padding: 10px;
    font-family: 'Cascadia Mono', 'Consolas', 'Segoe UI Emoji'; font-size: 9.5pt; }}
QLabel#vizimg {{ background: #2E2838; border-radius: 14px; color: #CDB8F0; }}
QLabel#vizhead {{ font-weight: 700; color: #9B7FC8; }}
QLabel#ideal {{ background: {C['mint']}; border-radius: 10px; padding: 6px 10px; font-weight: 600; }}
QTableWidget {{ background: {C['card']}; alternate-background-color: {C['bg']}; border: 1px solid {C['border']}; border-radius: 12px; gridline-color: {C['border']}; }}
QHeaderView::section {{ background: {C['side']}; border: none; border-bottom: 1px solid {C['border']}; padding: 6px 10px; font-weight: 700; }}
QFrame#row {{ background: {C['bg']}; border: 1px solid {C['border']}; border-radius: 12px; }}
"""
