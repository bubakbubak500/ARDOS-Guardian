"""Exercise the real Qt shell with isolated settings, no transmit or device opens."""
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtGui import QFontDatabase
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QScrollArea

from guardian.config import StationConfig
from guardian.i18n import language, set_language
from guardian.message import Attachment, Folder, MailMessage, MessageStore, Status
from guardian.modem.audio import AudioControlTransport
from guardian.qt.appearance import CLASSIC, DISPATCH, LAYOUT_KEY, LayoutChooser, choose_once
from guardian.qt.mail_workspace import ComposeDialog
from guardian.qt.runtime import ShellRuntime
from guardian.qt.settings_dialog import SettingsDialog
from guardian.qt.shell import GuardianMainWindow
from guardian.qt.theme import ThemePreference
from guardian.routing import Route


@pytest.fixture
def app():
    instance = QApplication.instance() or QApplication([])
    for name in ("segoeui", "segoeuib", "seguisb", "seguisym", "consola", "consolab"):
        font = Path(f"C:/Windows/Fonts/{name}.ttf")
        if font.exists() and name == "segoeui" and "Segoe UI" in QFontDatabase.families():
            break
        if font.exists():
            QFontDatabase.addApplicationFont(str(font))
    previous = language()
    yield instance
    set_language(previous)
    instance.processEvents()


@pytest.fixture
def settings(tmp_path):
    return QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)


@pytest.mark.parametrize("layout", [DISPATCH, CLASSIC])
def test_first_choice_once_and_cancel(app, settings, layout, monkeypatch):
    QTimer.singleShot(0, lambda: app.activeModalWidget().reject())
    assert not choose_once(settings)
    assert not settings.contains(LAYOUT_KEY)
    QTimer.singleShot(0, lambda: app.activeModalWidget().findChild(QPushButton, layout).click())
    assert choose_once(settings)
    saved = QSettings(settings.fileName(), QSettings.Format.IniFormat)
    assert saved.value(LAYOUT_KEY) == layout
    monkeypatch.setattr(LayoutChooser, "exec", lambda self: pytest.fail("repeated prompt"))
    assert choose_once(saved)


@pytest.fixture
def window(app, tmp_path, settings, monkeypatch):
    set_language("cs")
    settings.setValue("ui/language", "cs")
    settings.setValue("ui/theme", "light")
    settings.setValue(LAYOUT_KEY, DISPATCH)
    config = StationConfig(callsign="OK7PS", radio_backend="none", payload_backend="ofdm_vhf",
                           audio_output="AIOC")
    monkeypatch.setattr(StationConfig, "load", lambda: config)
    monkeypatch.setattr(StationConfig, "save", lambda self: None)
    monkeypatch.setattr("guardian.qt.runtime.MessageStore", lambda: MessageStore(tmp_path / "mail"))
    runtime = ShellRuntime()
    w = GuardianMainWindow(runtime, settings)
    w.protocol_timer.stop()
    w.refresh_timer.stop()
    w.show()
    w._refresh()
    app.processEvents()
    yield w
    w.close()
    runtime.close()
    w.deleteLater()


def test_dispatch_navigation_and_radio(app, window, monkeypatch):
    w = window
    b = w.dispatch_bar
    assert b.logo.pixmap().toImage() == w.windowIcon().pixmap(32, 32).toImage()
    assert not w.menuBar().isVisible()
    assert b.menu_button.menu().actions() == w.menuBar().actions()
    assert w.workspace_stack.currentWidget() is w.workspace_names["mail"]
    for key, action in w.workspace_actions.items():
        (b.links[key].click if key in b.links else action.trigger)()
        app.processEvents()
        assert w.workspace_stack.currentWidget() is w.workspace_names[key]
        assert action.isChecked()
    assert "6.3%" in w.workspace_names["station_lab"].drive.text()
    b.links["mail"].click()
    b.details.click()
    assert w.operational_header.isVisible() and w.metric_strip.isVisible()
    b.details.click()
    assert not w.operational_header.isVisible()
    b.theme.click()
    assert w.theme_controller.preference == ThemePreference.DARK
    b.theme.click()
    assert w.theme_controller.preference == ThemePreference.LIGHT
    runtime = w.runtime
    runtime.config.radio_backend = "vox"
    runtime.config.dual_radio_enabled = True
    runtime.config.second_radio = dict(radio_backend="vox", manual_frequency_hz=7100000)
    runtime.configure_second_radio()
    connected = []
    for index, ops in enumerate(runtime.radio_coordinator.radios):
        monkeypatch.setattr(ops, "connect_radio", lambda i=index: connected.append(i))
    w._refresh()
    assert b.second.isVisible()
    b.first.action.click()
    b.second.action.click()
    assert connected == [0, 1]
    for width, height in [(1920, 1080), (720, 440), (1024, 600), (1366, 768)]:
        w.resize(width, height)
        for _ in range(4):
            app.processEvents()
        assert b.logo.isVisible() and b.compose.isVisible() and b.menu_button.isVisible()
        assert not b.first.geometry().intersects(b.second.geometry())
        assert w.shell_scroll.horizontalScrollBar().maximum() == 0
        assert w.activity_panel.isVisible() == (width >= w.COMPACT_WIDTH)
    w.activateWindow()
    app.processEvents()
    for expected in [True, False]:
        QTest.keyClick(w, Qt.Key.Key_F11)
        app.processEvents()
        assert w.isFullScreen() == expected


def test_dispatch_mail_settings_round_trip(app, window, settings, monkeypatch):
    w = window
    m = w.workspace_names["mail"]
    w.runtime.mailstore.add(MailMessage(
        71, "OK1ABC", "OK7PS", "Subject", "Body", folder=Folder.INBOX, status=Status.RECEIVED,
        attachments=[Attachment("map.txt", b"test")], read=False,
    ))
    m.refresh()
    assert w.runtime.mailstore.unread(Folder.INBOX) == 1
    m.messages.selectRow(0)
    assert m.reader_heading.text() == "Subject" and m.reader.toPlainText() == "Body"
    assert m.attachment_bar.isVisible() and m.save_attachment_button.isEnabled()
    calls = []
    monkeypatch.setattr(ComposeDialog, "exec", lambda self: calls.append(self))
    for button in (w.dispatch_bar.compose, m.reply_button, m.forward_button):
        button.click()
    assert len(calls) == 3
    for table in (True, False):
        m.table_toggle.click()
        assert m.messages.horizontalHeader().isVisible() == table
        assert m.selected_id == 71
    for i, (_, folder) in enumerate(m.FOLDER_KEYS):
        m.folder_tabs.setCurrentIndex(i)
        assert m.folder == folder
        assert m.send_button.isVisible() == (folder in (Folder.OUTBOX, Folder.TRANSIT))
        assert m.leave_button.isVisible() == (folder == Folder.OUTBOX)
    m.folder_tabs.setCurrentIndex(0)
    m.messages.selectRow(0)
    ops = w.runtime.operations
    for target, lang in [(CLASSIC, "en"), (DISPATCH, "cs")]:
        def apply(dialog):
            dialog.workspace_layout.setCurrentIndex(dialog.workspace_layout.findData(target))
            dialog.language.setCurrentIndex(dialog.language.findData(lang))
            assert dialog.apply(), dialog.error.text()
        monkeypatch.setattr(SettingsDialog, "exec", apply)
        w._show_settings()
        app.processEvents()
        assert settings.value(LAYOUT_KEY) == target and language().value == lang
        assert w.menuBar().isVisible() == (target == CLASSIC)
        assert w.runtime.operations is ops
        assert w.workspace_stack.currentWidget() is w.workspace_names["mail"]
        assert w.workspace_names["mail"].selected_id == 71
        assert "Body" in w.workspace_names["mail"].reader.toPlainText()
    assert w.dispatch_bar.links["home"].text() == "Provoz"
    w.activateWindow()
    app.processEvents()
    QTest.keyClick(w, Qt.Key.Key_F11)
    app.processEvents()
    assert w.isFullScreen()
    QTest.keyClick(w, Qt.Key.Key_F11)
    app.processEvents()
    assert not w.isFullScreen()


@pytest.mark.parametrize("lang", ["cs", "en"])
def test_classic_actions_reachable_in_dispatch(app, window, lang):
    def inventory(menu, path=()):
        for action in menu.actions():
            if action.isSeparator():
                continue
            name = (*path, action.text())
            if action.menu():
                yield from inventory(action.menu(), name)
            else:
                yield name, action.shortcut().toString(), action.isEnabled()

    w = window
    set_language(lang)
    w.settings.setValue("ui/language", lang)
    for layout in (CLASSIC, DISPATCH):
        w.settings.setValue(LAYOUT_KEY, layout)
        w._rebuild_translated_ui()
        w._refresh()
        w.resize(1366, 768)
        app.processEvents()
        if layout == CLASSIC:
            baseline = list(inventory(w.menuBar()))
            assert baseline
            original = set(w.workspace_names)
        else:
            assert set(w.workspace_names) == original
            assert list(inventory(w.dispatch_bar.menu_button.menu())) == baseline
            w.dispatch_bar.details.click()
            app.processEvents()
            for control in (w.radio_button, w.control_button, w.vara_button, w.metric_strip):
                assert control.isVisible()
            w.dispatch_bar.details.click()
            w.resize(720, 440)
            w.activateWindow()
            app.processEvents()
            # The spectrum starts with no selected device and must not open audio.
            w.spectrum_window.auto_start_audio = False
            QTest.keyClick(w, Qt.Key.Key_W,
                           Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
            app.processEvents()
            assert w.spectrum_window.isVisible()
            w.spectrum_window.hide()
            for key, action in w.workspace_actions.items():
                action.trigger()
                app.processEvents()
                assert w.workspace_names[key].isVisible()
                assert w.dispatch_bar.menu_button.isVisible()
                assert w.dispatch_bar.logo.isVisible()
                if key == "network":
                    assert w.shell_scroll.horizontalScrollBar().maximum() == 0


def test_dispatch_overview_uses_live_messages_and_routes(app, window, monkeypatch):
    w = window
    r = w.runtime
    r.routes.add(Route("OK2MOR", "OK2KLD"))
    r.routes.add(Route("OK1ABC", ""))
    r.mailstore.add(MailMessage(51, "OK1ABC", "OK7PS", "First", "Body", read=False,
                                 folder=Folder.INBOX, status=Status.RECEIVED))
    r.mailstore.add(MailMessage(52, "OK7PS", "OK1ABC", "Second", "Reply",
                                 folder=Folder.OUTBOX, status=Status.QUEUED))
    w.resize(1366, 768)
    w._refresh()
    w.dispatch_bar.links["home"].click()
    app.processEvents()
    overview = w.workspace_names["home"]
    assert r.mailstore.unread(Folder.INBOX) == 1
    overview.check.click()
    assert w.readiness.isVisible()
    overview.check.click()
    assert overview.diagram.isVisible()
    overview.diagram.nodes["OK2MOR"].click()
    network = w.workspace_names["network"]
    page = network.diagram_page
    assert page.isVisible()
    assert "OK7PS  →  OK2KLD  →  OK2MOR" in page.path.text()
    addresses = []
    monkeypatch.setattr(ComposeDialog, "exec", lambda self: addresses.append(self.destination.text()))
    page.write.click()
    assert addresses == ["OK2MOR"]
    page.table.click()
    assert network.routes_table.isVisible()
    assert network._selected_route_row().destination == "OK2MOR"
    w.dispatch_bar.links["home"].click()
    overview.read(overview.letters.item(0))
    mail = w.workspace_names["mail"]
    assert mail.isVisible() and mail.selected_id == 51
    assert w.queue_link.isVisible()
    w.queue_link.click()
    assert mail.folder == Folder.OUTBOX
    app.processEvents()
    view = mail.messages
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton,
                     pos=view.visualItemRect(view.item(0, 0)).center())
    assert mail.selected_id == 52
    mail.refresh()
    assert mail.leave_button.isEnabled() and mail.send_button.isEnabled()


def test_dispatch_settings_responsive_and_generic_aioc(app, window, settings):
    w = window
    dialog = SettingsDialog(w.runtime.config, ThemePreference.LIGHT, w,
                            settings=settings, operations=w.runtime.operations)
    try:
        dialog.show()
        app.processEvents()
        dialog.resize(1080, 680)
        app.processEvents()
        assert dialog.sections.isVisible() and not dialog.tabs.tabBar().isVisible()
        assert dialog.sections.count() == dialog.tabs.count()
        for index in range(dialog.tabs.count()):
            dialog.sections.setCurrentRow(index)
            assert dialog.tabs.currentIndex() == index
        dialog.resize(720, 480)
        app.processEvents()
        assert not dialog.sections.isVisible() and dialog.tabs.tabBar().isVisible()
        dialog.tabs.setCurrentIndex(2)
        assert dialog.audio_aioc.isVisible()
        dialog.audio_output.setEditText("USB Audio Device")
        dialog.audio_aioc.setChecked(True)
        assert dialog.apply(), dialog.error.text()
        assert w.runtime.config.uses_aioc_audio()
        assert not w.runtime.config.second_radio_config().audio_aioc
    finally:
        dialog.close()


def test_draft_edit_and_queue_without_transmission(app, window, monkeypatch):
    w = window
    r = w.runtime
    mail = w.workspace_names["mail"]
    editor = ComposeDialog(r, mail)
    editor.subject.setText("Initial")
    editor.body.setPlainText("Local text")
    editor.attachments.append(Attachment("local.txt", b"test"))
    editor.save_draft.click()
    assert not r.mailstore.list(Folder.OUTBOX)
    draft, = r.mailstore.list(Folder.DRAFT)
    w.open_folder(Folder.DRAFT, draft["msg_id"])
    assert mail.edit_draft.isVisible() and mail.edit_draft.isEnabled()

    def finish(dialog):
        assert dialog.subject.text() == "Initial"
        assert dialog.body.toPlainText() == "Local text"
        assert dialog.attachments[0].data == b"test"
        dialog.destination.setText("OK1ABC")
        dialog.subject.setText("Final")
        dialog._queue()
    monkeypatch.setattr(ComposeDialog, "exec", finish)
    mail.edit_draft.click()
    assert not r.mailstore.list(Folder.DRAFT)
    queued, = r.mailstore.list(Folder.OUTBOX)
    assert queued["subject"] == "Final" and queued["status"] == Status.QUEUED
    assert queued["msg_id"] == draft["msg_id"]
    assert r.operations.audio_transport is None


@pytest.mark.parametrize("theme", [ThemePreference.DARK, ThemePreference.LIGHT])
def test_dispatch_surfaces_and_radio_editor(app, window, settings, theme):
    """Wrapper backgrounds should not paint rectangles inside the cards."""
    if theme == ThemePreference.LIGHT:
        set_language("en")
    window.theme_controller.set_preference(theme)
    window.resize(1366, 800)
    window._show_workspace("mail")
    app.processEvents()
    mail = window.workspace_names["mail"]
    reader = mail.content.widget(1)
    app.processEvents()
    image = mail.grab().toImage()
    gap = reader.mapTo(mail, reader.rect().center())
    gap.setX(reader.mapTo(mail, reader.rect().topLeft()).x() - mail.content.handleWidth() // 2)
    scale = image.devicePixelRatio()
    assert image.pixelColor(round(gap.x() * scale), round(gap.y() * scale)).name() == (
        window.theme_controller.tokens.surface_1
    )
    assert mail.layout().contentsMargins().left() >= 10
    assert mail.layout().spacing() >= 10
    dialog = SettingsDialog(window.runtime.config, theme, window, settings=settings,
                            operations=window.runtime.operations,
                            guard_mesh_panel=window.guard_mesh_panel)
    try:
        dialog.show()
        dialog.dual_radio_enabled.setChecked(True)
        dialog.tabs.setCurrentIndex(8)
        for size in [(1040, 680), (720, 450)]:
            dialog.resize(*size)
            app.processEvents()
            if dialog.sections.isVisible():
                assert dialog.sections.horizontalScrollBar().maximum() == 0
            page = dialog.tabs.currentWidget()
            areas = [a for a in page.findChildren(QScrollArea) if a.isVisible()]
            assert len(areas) == 1
            assert areas[0].viewport().height() >= 70
            assert dialog.buttons.isVisible()
        dialog.tabs.setCurrentIndex(9)
        app.processEvents()
        assert window.guard_mesh_panel.scan_button.isVisible()
        assert dialog.guard_mesh_scroll.widget() is window.guard_mesh_panel
    finally:
        dialog.guard_mesh_scroll.takeWidget()
        window.guard_mesh_panel.setParent(window)
        window.guard_mesh_panel.hide()
        dialog.reject()


def test_switch_all_compose_templates_without_overlapping_fields(app, window):
    editor = ComposeDialog(window.runtime, window.workspace_names["mail"])
    editor.show()
    app.processEvents()
    try:
        for index in [*range(1, editor.template.count()), 0]:
            previous = tuple(editor.field_widgets.values())
            editor.template.setCurrentIndex(index)
            # Deferred QObject disposal may not run until the next event loop.
            assert all(widget.isHidden() for widget in previous)
            assert editor.form_layout.rowCount() == len(editor.field_widgets)
            app.processEvents()
            assert all(field.isVisible() for field in editor.field_widgets.values())
    finally:
        editor.reject()


def test_dispatch_audio_callback_isolated_between_radios(app, window):
    w = window
    runtime = w.runtime
    runtime.config.dual_radio_enabled = True
    runtime.config.second_radio = dict(vara_mode="HF")
    runtime.configure_second_radio()
    first, second = runtime.radio_coordinator.radios
    a, b = AudioControlTransport(), AudioControlTransport()
    first.audio_transport, second.audio_transport = a, b
    recorded = []
    a.on_audio = recorded.append
    try:
        w._show_workspace("home")
        panel = w.dispatch_scope
        panel.tick()
        tone = np.sin(2 * np.pi * 1200 * np.arange(4800) / a.fs).astype("float32")
        a._rx_callback(tone[:, None], len(tone), None, None)
        assert len(recorded) == 1
        panel.tick()
        assert "přebuzení" in panel.status.text()
        panel.analyzer._future.result(timeout=3)
        panel.tick()
        db = panel.scope._db
        assert abs(db.argmax() * panel.scope.max_frequency / len(db) - 1200) < 70
        old = a.spectrum_sink
        panel.selector.setCurrentIndex(1)
        panel.tick()
        assert a.spectrum_sink is None and b.spectrum_sink is not None
        old.append(tone)
        assert not panel.blocks and panel.scope._db.max() == -100
        assert panel.scope.max_frequency == 3000
        panel.pause.click()
        b._rx_callback(tone[:, None], len(tone), None, None)
        panel.tick()
        assert len(panel.blocks) == 1
        panel.pause.click()
        panel.tick()
        assert not panel.blocks
        w._show_workspace("mail")
        assert b.spectrum_sink is None and not panel.timer.isActive()
    finally:
        first.audio_transport = second.audio_transport = None
