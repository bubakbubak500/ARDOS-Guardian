"""Shared surfaces and controls for Dispatch, including detached tools."""
from dataclasses import replace
from functools import lru_cache

from PySide6.QtWidgets import QApplication

from ..assets.glyphs import chevron_path, stylesheet_url


def is_dispatch():
    return bool(QApplication.instance().property("guardianDispatch"))


def space_dialog(layout):
    if is_dispatch():
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)


@lru_cache(maxsize=2)
def dispatch_tokens(base, dark):
    return replace(
        base,
        application_background="#0e1620" if dark else "#eff3f7",
        surface_1="#182432" if dark else "#ffffff",
        surface_2="#111c29" if dark else "#f6f9fc",
        surface_3="#223245" if dark else "#e8eff5",
        panel_border="#304155" if dark else "#d5dfe9",
        divider="#2b3c4e" if dark else "#e2e9f0",
        text_secondary="#b6c8d9" if dark else "#405970",
        text_muted="#98adbf" if dark else "#546e84",
        disabled="#8498ac" if dark else "#667c8e",
        accent="#5ae3ce" if dark else "#00756d",
        accent_hover="#83efdd" if dark else "#00645c",
        accent_pressed="#32c3ae" if dark else "#00534e",
        selected="#164348" if dark else "#dcf4ef",
        hovered="#213a48" if dark else "#eaf6f6",
        focused="#5ae3ce" if dark else "#00756d",
        radius_small=6, radius_medium=11,
        ui_font_px=13, heading_font_px=16, metadata_font_px=12,
    )


def dispatch_styles(t):
    surface, edge, accent, wash = t.surface_1, t.panel_border, t.accent, t.selected
    down = stylesheet_url(chevron_path(t.text_secondary))
    up = stylesheet_url(chevron_path(t.text_secondary, up=True))
    return f"""
    QWidget#AppShell, QWizard {{ background: {t.application_background}; }}
    QLabel, QStackedWidget, QScrollArea, QScrollArea > QWidget > QWidget,
    QScrollArea > QWidget#qt_scrollarea_viewport, QDialog#EmbeddedRadio {{
        background: transparent; border: none;
    }}
    QFrame#DispatchNav, QWidget#DispatchMail, QWidget#DispatchLog, QWidget#DispatchTransfer,
    QFrame#SecondRadio, QFrame#AttentionCard, QWidget#DispatchReader,
    QWidget#DependencyList, QListWidget#Sections, QTabWidget::pane {{
        background: {surface}; border: 1px solid {edge}; border-radius: 11px;
    }}
    QFrame#AttentionCard {{ border-color: {t.warning}; }}
    QFrame#SpectrumValueCard {{ background: #102337; border-color: #264359; }}
    QFrame#SpectrumValueCard QLabel#Metadata {{ color: #b6cee2; }}
    QPlainTextEdit#DiagnosticData {{ font-family: Consolas, monospace; }}
    QProgressBar#Sweep {{ min-height: 0; border-radius: 1px; }}
    QProgressBar#Sweep::chunk {{ background: {accent}; border-radius: 1px; }}
    QLabel[step] {{ background: {t.surface_3}; color: {t.text_secondary};
        padding: 4px; border-radius: 5px; }}
    QLabel[step="done"] {{ background: #087c62; color: white; }}
    QLabel[step="active"] {{ background: #2069b3; color: white; }}
    QPushButton#AcknowledgeButton {{ padding: 5px 16px; font-weight: 600; }}
    QLabel#Brand {{ font-weight: 700; font-size: 19px; padding-right: 9px; }}
    QLabel#DispatchTitle, QLabel#SettingsHeading {{ font-weight: 700; font-size: 21px; }}
    QLabel#Clock, QLabel#Identity {{ font-family: Consolas, monospace; font-weight: 600; }}
    QLabel#Clock {{ color: {t.text_secondary}; }}
    QLabel#Identity {{ background: {t.surface_3}; padding: 5px 10px; border-radius: 6px; }}
    QLabel#SectionLabel {{ font-size: 14px; color: {t.text_primary}; }}
    QDialog QLabel#PanelHeader {{ font-size: 18px; font-weight: 600; }}
    QPushButton, QToolButton, QPushButton#primaryAction {{
        border-radius: 7px; padding: 4px 10px; min-height: 23px;
    }}
    QPushButton#Nav {{ background: transparent; border: 1px solid transparent; font-weight: 600; }}
    QPushButton#Nav:hover, QPushButton#Nav:checked, QPushButton:checked {{
        background: {wash}; color: {accent};
    }}
    QPushButton:pressed, QToolButton:pressed {{ background: {t.surface_3}; }}
    QPushButton#Nav:focus, QPushButton:focus {{ border: 1px solid {accent}; }}
    QPushButton#primaryAction:focus {{ border: 1px solid {t.text_primary}; }}
    QPushButton:disabled, QPushButton#primaryAction:disabled, QToolButton:disabled {{
        color: {t.disabled}; background: {t.surface_2}; border-color: {t.divider};
    }}
    QToolButton::menu-indicator {{ image: none; }}
    QMenu {{ padding: 5px; }}
    QMenu::item {{ padding: 7px 28px; border-radius: 5px; }}
    QMenu::item:disabled, QCheckBox:disabled {{ color: {t.disabled}; }}
    QMenu::separator {{ height: 1px; background: {edge}; margin: 4px 8px; }}
    QLineEdit, QComboBox, QAbstractSpinBox {{
        min-height: 23px; padding: 4px 9px; border: 1px solid {edge};
        border-radius: 7px; background: {t.surface_2}; selection-background-color: {wash};
        selection-color: {t.text_primary};
    }}
    QComboBox, QAbstractSpinBox {{ padding-right: 29px; }}
    QLineEdit:hover, QAbstractSpinBox:hover {{ border-color: {t.control_border}; }}
    QLineEdit:focus, QComboBox:focus, QAbstractSpinBox:focus,
    QPlainTextEdit:focus, QTextEdit:focus {{ border-color: {accent}; }}
    QLineEdit:disabled, QComboBox:disabled, QAbstractSpinBox:disabled {{
        color: {t.disabled}; background: {t.application_background}; border-color: {t.divider};
    }}
    QAbstractSpinBox QLineEdit, QComboBox QLineEdit {{
        background: transparent; padding: 0; border: none; min-height: 0;
    }}
    QComboBox::drop-down, QAbstractSpinBox::up-button, QAbstractSpinBox::down-button {{
        width: 26px; border: none; background: transparent; subcontrol-origin: border;
    }}
    QAbstractSpinBox::up-button {{ subcontrol-position: top right; }}
    QAbstractSpinBox::down-button {{ subcontrol-position: bottom right; }}
    QComboBox::down-arrow, QAbstractSpinBox::down-arrow {{ image: {down}; width: 13px; height: 13px; }}
    QAbstractSpinBox::up-arrow {{ image: {up}; width: 13px; height: 13px; }}
    QComboBox QAbstractItemView {{
        border: 1px solid {edge}; padding: 4px; background: {surface}; outline: none;
        selection-background-color: {wash}; selection-color: {accent};
    }}
    QComboBox QAbstractItemView::item {{ min-height: 25px; }}
    QCheckBox {{ padding: 3px 0; }}
    QCheckBox::indicator {{ border-radius: 4px; }}
    QGroupBox {{
        background: {surface}; border: 1px solid {edge}; border-radius: 10px;
        margin-top: 0; padding: 23px 4px 3px; font-weight: 600;
    }}
    QGroupBox::title {{ subcontrol-origin: padding; subcontrol-position: top left;
        padding: 7px 13px; color: {t.text_secondary}; }}
    QProgressBar {{ border: none; background: {t.surface_3}; text-align: center;
        border-radius: 6px; min-height: 20px; font-weight: 600; }}
    QProgressBar::chunk {{ background: {wash}; border-radius: 6px; }}
    QPlainTextEdit, QTextEdit, QListWidget, QTableView, QTreeWidget {{
        border: 1px solid {edge}; border-radius: 8px; background: {surface};
        selection-color: {t.text_primary}; selection-background-color: {wash}; outline: 0;
    }}
    QPlainTextEdit, QTextEdit {{ padding: 9px; }}
    QTextBrowser {{ padding: 14px; }}
    QTableView, QTreeWidget {{ padding: 3px; }}
    QHeaderView, QTableCornerButton::section {{ background: {t.surface_3}; border: none; }}
    QHeaderView::section {{ border: none; padding: 7px 8px; }}
    QTableView::item {{ border: none; padding: 3px 7px; }}
    QTableView::item:hover, QListWidget::item:hover {{ background: {t.hovered}; }}
    QListWidget {{ padding: 6px; }}
    QListWidget::item {{ padding: 6px; border-radius: 6px; }}
    QListWidget#Sections {{ padding: 9px; }}
    QListWidget#Sections::item {{ padding: 10px 8px; margin-bottom: 3px; }}
    QListWidget::item:selected, QListWidget#Sections::item:selected {{
        background: {wash}; color: {accent}; font-weight: 600;
    }}
    QTabWidget::pane {{ top: 0; }}
    QTabWidget#EmbeddedTabs::pane {{ border: none; background: transparent; }}
    QTabBar {{ background: transparent; }}
    QTabBar::tear {{ image: none; border: 0; width: 0; }}
    QTabWidget QTabBar QToolButton {{ margin: 0 0 8px 0; }}
    QTabBar QToolButton {{ padding: 0; min-width: 14px; border-radius: 4px; }}
    QTabBar::tab {{
        background: transparent; border: none; min-width: 26px; padding: 8px 10px;
        margin: 0 3px 8px 0; border-radius: 7px;
    }}
    QTabBar#Folders::tab {{ margin-bottom: 0; padding: 8px; }}
    QTabBar::tab:selected {{ border: none; background: {wash}; color: {accent}; font-weight: 600; }}
    QSplitter::handle {{ background: transparent; width: 12px; height: 12px; }}
    QSplitter::handle:hover {{ background: {edge}; border-radius: 5px; }}
    QScrollBar {{ background: transparent; border: none; margin: 0; }}
    QScrollBar:vertical {{ width: 12px; }}
    QScrollBar:horizontal {{ height: 12px; }}
    QScrollBar::handle {{ background: {t.text_muted}; border-radius: 3px; }}
    QScrollBar::handle:vertical {{ margin: 3px; min-height: 28px; }}
    QScrollBar::handle:horizontal {{ margin: 3px; min-width: 28px; }}
    QScrollBar::handle:hover {{ background: {accent}; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
    QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
    QStatusBar {{ border: none; background: {t.application_background}; color: {t.text_secondary};
        font-size: 12px; padding-left: 10px; }}
    QFrame#RadioCard, QFrame#DispatchScope {{
        background: #102337; border-radius: 10px; border: 1px solid #264359;
    }}
    QPushButton#RouteNode {{
        background: {surface}; color: {t.text_primary}; border: 1px solid {edge};
        padding: 1px 3px; min-height: 20px; font-size: 12px; font-weight: 600;
    }}
    QPushButton#RouteNode:hover {{ border-color: {accent}; }}
    QPushButton#RouteNode:checked {{ background: {wash}; color: {accent}; border-color: {accent}; }}
    QListWidget#Recent {{ border: none; background: {surface}; padding: 0; }}
    QListWidget#Recent::item {{ padding: 7px; border-radius: 0; border-bottom: 1px solid {edge}; }}
    QListWidget#Recent::item:hover, QListWidget#Recent::item:selected {{ background: {wash}; color: {accent}; }}
    QLabel#Device {{ color: #b6cee2; font-size: 12px; }}
    QLabel#Dial {{ font: bold 19px "Consolas"; color: #f3f8ff; }}
    QLabel#RxBadge {{ background: #243f57; color: #dae7f8; padding: 5px 7px; border-radius: 6px; font-weight: 600; }}
    QLabel#RxBadge[signal="rx"] {{ background: #144b4c; color: #76f1d8; }}
    QLabel#RxBadge[signal="tx"] {{ background: #852d36; color: #ffffff; }}
    QPushButton#RadioAction, QFrame#DispatchScope QPushButton {{
        color: #eff8ff; background: #20394f; border: 1px solid #476076; padding: 4px 9px;
    }}
    QPushButton#RadioAction:hover, QFrame#DispatchScope QPushButton:hover {{ background: #305274; }}
    QFrame#DispatchScope QComboBox {{
        color: #eff8ff; background: #20394f; border-color: #476076;
    }}
    QFrame#DispatchScope QComboBox::down-arrow {{ image: {stylesheet_url(chevron_path("#b6cee2"))}; }}
    QFrame#DispatchScope QPushButton:checked {{ background: #144b4c; color: #76f1d8; }}
    QFrame#ActivityPanel QPlainTextEdit {{ background: {surface}; border: none; padding: 0;
        font-family: "Segoe UI", "Noto Sans", sans-serif; }}
    QFrame#ReadinessPanel QTreeWidget::item {{ min-height: 24px; padding: 2px; }}
    QWidget#DispatchReader QLabel#PanelHeader {{ font-size: 18px; }}
    QWidget#DispatchReader QLabel#LetterDetails {{
        color: {t.text_secondary}; font-size: 12px; padding-bottom: 10px;
        border-bottom: 1px solid {t.divider};
    }}
    QWidget#DispatchMail QPlainTextEdit {{ background: {surface}; font-size: 14px; padding: 5px 0; border: none; }}
    """
