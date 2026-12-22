"""Native mailbox workspace backed by Guardian's existing MessageStore."""

from __future__ import annotations

import tempfile
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QItemSelectionModel, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QTabBar,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..callsigns import normalize_address
from ..i18n import dual, language, tr
from .dispatch_theme import is_dispatch, space_dialog
from .ardos_cz_panel import server_status
from ..message import (
    Attachment,
    Folder,
    MailMessage,
    Status,
    safe_attachment_name,
)
from ..message.forms import FORMS
from ..payload.vara_p2p import airtime_for
from ..protocol import Priority
from .alerts import AlertDialog
from .inputs import RowTable, UppercaseLineEdit
from .runtime import ShellRuntime
from .window_geometry import fit_dialog_to_screen


class _MailDateItem(QTableWidgetItem):
    """Date cell sorted by its local timestamp rather than its label."""

    _SORT_ROLE = Qt.ItemDataRole.UserRole + 1

    def __lt__(self, other) -> bool:
        try:
            left = float(self.data(self._SORT_ROLE))
            right = float(other.data(self._SORT_ROLE))
        except (TypeError, ValueError):
            return super().__lt__(other)
        return left < right


class ComposeDialog(QDialog):
    # object, not int: a message id is an unsigned 32-bit value, and Qt's int
    # is signed 32-bit. Half of all callsigns hash to a station prefix with
    # the top bit set, and those ids arrive at the slot silently truncated
    # into a negative number.
    queued = Signal(object)
    draft_saved = Signal(object)

    def __init__(
        self,
        runtime: ShellRuntime,
        parent=None,
        *,
        reply_to: MailMessage | None = None,
        forward_from: MailMessage | None = None,
        destination: str = "",
        draft: MailMessage | None = None,
    ) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self.attachments: list[Attachment] = []
        self.field_widgets: dict[str, QLineEdit | QPlainTextEdit] = {}
        self.setWindowTitle(tr("compose.title"))
        self.dispatch = getattr(parent, "dispatch", is_dispatch())
        self.draft = draft

        outer = QVBoxLayout(self)
        if self.dispatch:
            title = QLabel(tr("compose.title"))
            title.setObjectName("PanelHeader")
            outer.addWidget(title)
            outer.setContentsMargins(18, 14, 18, 14)
            outer.setSpacing(10)
        self.destination = UppercaseLineEdit()
        self.destination.setPlaceholderText("OK1AAA")
        self.template = QComboBox()
        self.template.addItem(tr("compose.template_plain"), "Plain")
        for code, message_form in FORMS.items():
            self.template.addItem(
                message_form.display_name(language().value),
                code,
            )
        self.template.currentIndexChanged.connect(self._render_template)
        self.priority = QComboBox()
        for priority in Priority:
            self.priority.addItem(
                tr(f"priority.{priority.name.lower()}"),
                int(priority),
            )
        if self.dispatch:
            header = QGridLayout()
            header.setHorizontalSpacing(12)
            for col, (text, widget) in enumerate((
                (tr("compose.to"), self.destination),
                (tr("compose.template"), self.template),
                (tr("compose.priority"), self.priority),
            )):
                if isinstance(widget, QComboBox):
                    widget.setMinimumContentsLength(8)
                    widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
                header.addWidget(QLabel(text), 0, col)
                header.addWidget(widget, 1, col)
                header.setColumnStretch(col, 2 if col == 1 else 1)
        else:
            header = QFormLayout()
            header.addRow(tr("compose.to"), self.destination)
            header.addRow(tr("compose.template"), self.template)
            header.addRow(tr("compose.priority"), self.priority)
        outer.addLayout(header)

        self.template_description = QLabel()
        self.template_description.setObjectName("Metadata")
        self.template_description.setWordWrap(True)
        outer.addWidget(self.template_description)

        self.form_scroll = QScrollArea()
        self.form_scroll.setWidgetResizable(True)
        self.form_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.form_host = QWidget()
        self.form_layout = QFormLayout(self.form_host)
        self.form_layout.setContentsMargins(2, 4, 2, 4)
        self.form_layout.setVerticalSpacing(8)
        if self.dispatch:
            self.form_layout.setHorizontalSpacing(16)
            self.form_layout.setVerticalSpacing(10)
            self.form_layout.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
            self.form_layout.setContentsMargins(0, 4, 8, 4)
        self.form_layout.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )
        self.form_scroll.setWidget(self.form_host)
        outer.addWidget(self.form_scroll, 1)

        attachment_bar = QHBoxLayout()
        self.attachment_summary = QLabel(tr("compose.no_attachments"))
        self.attachment_summary.setWordWrap(self.dispatch)
        self.attachment_summary.setObjectName("Metadata")
        attach = QPushButton(tr("compose.attach"))
        attach.clicked.connect(self._attach)
        attachment_bar.addWidget(self.attachment_summary, 1)
        attachment_bar.addWidget(attach)
        outer.addLayout(attachment_bar)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Save).setText(
            tr("compose.queue")
        )
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            tr("common.cancel")
        )
        buttons.accepted.connect(self._queue)
        buttons.rejected.connect(self.reject)
        if self.dispatch:
            buttons.button(QDialogButtonBox.StandardButton.Save).setObjectName("primaryAction")
            self.save_draft = buttons.addButton(
                dual("Save draft", "Uložit koncept"), QDialogButtonBox.ButtonRole.ActionRole
            )
            self.save_draft.clicked.connect(lambda: self._store(draft=True))
            hint = QLabel(dual(
                "Queueing does not transmit. Drafts keep the formatted text and attachments.",
                "Zařazením do fronty se nevysílá. Koncept uchová výsledný text i přílohy.",
            ))
            hint.setObjectName("Metadata")
            hint.setWordWrap(True)
            outer.addWidget(hint)
        outer.addWidget(buttons)

        self._render_template()
        self.subject = self.field_widgets["subject"]
        self.body = self.field_widgets["body"]
        if draft is not None and draft.folder == Folder.DRAFT:
            self.destination.setText(draft.final_dest)
            self.subject.setText(draft.subject)
            self.body.setPlainText(draft.body)
            self.attachments = list(draft.attachments)
            self.priority.setCurrentIndex(max(0, self.priority.findData(draft.priority)))
            self._update_attachment_summary()
        if destination:
            self.destination.setText(destination.strip().upper())
        if reply_to is not None:
            self.destination.setText(reply_to.source)
            subject = self.field_widgets["subject"]
            body = self.field_widgets["body"]
            assert isinstance(subject, QLineEdit)
            assert isinstance(body, QPlainTextEdit)
            subject.setText(f"Re: {reply_to.subject}")
            quoted = "\n".join(f"> {line}" for line in reply_to.body.splitlines())
            body.setPlainText(
                tr(
                    "compose.reply_quote",
                    source=reply_to.source,
                    quoted=quoted,
                )
            )
        if forward_from is not None:
            self.destination.clear()
            self.subject.setText(f"Fwd: {forward_from.subject}")
            self.body.setPlainText(tr(
                "compose.forward_quote", source=forward_from.source,
                destination=forward_from.final_dest, subject=forward_from.subject,
                body=forward_from.body,
            ))
            self.attachments = [Attachment(item.name, item.data) for item in forward_from.attachments]
            self.priority.setCurrentIndex(max(0, self.priority.findData(forward_from.priority)))
            self._update_attachment_summary()
        fit_dialog_to_screen(
            self,
            preferred_size=(720, 640),
            minimum_size=(540, 380),
        )

    def _clear_form(self) -> None:
        while self.form_layout.rowCount():
            row = self.form_layout.takeRow(0)
            for item in (row.labelItem, row.fieldItem):
                if item is not None and (widget := item.widget()) is not None:
                    widget.hide()
                    widget.deleteLater()
        self.field_widgets.clear()

    def _render_template(self) -> None:
        self._clear_form()
        code = self.template.currentData()
        if code == "Plain":
            self.template_description.setText(tr("compose.structured_hint"))
            subject = QLineEdit()
            body = QPlainTextEdit()
            body.setMinimumHeight(260)
            self.form_layout.addRow(tr("mail.subject"), subject)
            self.form_layout.addRow(tr("compose.message"), body)
            self.field_widgets["subject"] = subject
            self.field_widgets["body"] = body
            return

        message_form = FORMS[str(code)]
        self.template_description.setText(
            message_form.display_description(language().value)
            + "\n"
            + tr("compose.structured_hint")
        )
        for field in message_form.fields:
            if field.multiline:
                widget: QLineEdit | QPlainTextEdit = QPlainTextEdit()
                widget.setMinimumHeight(90)
            else:
                widget = QLineEdit()
            self.form_layout.addRow(
                field.display_label(language().value),
                widget,
            )
            self.field_widgets[field.key] = widget

    @staticmethod
    def _widget_value(widget: QLineEdit | QPlainTextEdit) -> str:
        if isinstance(widget, QPlainTextEdit):
            return widget.toPlainText().rstrip()
        return widget.text().strip()

    def _attach(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, tr("compose.attach"))
        for value in paths:
            path = Path(value)
            try:
                self.attachments.append(Attachment(path.name, path.read_bytes()))
            except OSError as exc:
                QMessageBox.warning(self, tr("compose.attach_error"), str(exc))
        self._update_attachment_summary()

    def _update_attachment_summary(self) -> None:
        total = sum(item.size for item in self.attachments)
        warning = tr("compose.large_rf") if total > 50_000 else ""
        self.attachment_summary.setText(
            tr(
                "compose.attachment_summary",
                count=len(self.attachments),
                size=total,
                warning=warning,
            )
        )

    # Attachments above this are worth a word before they occupy the channel
    # for minutes. It is a heads-up, not a limit: the operator decides.
    ATTACHMENT_WARN_BYTES = 200_000

    def _queue(self) -> None:
        self._store(draft=False)

    def _store(self, *, draft: bool) -> None:
        text = self.destination.text()
        destination = normalize_address(text, allow_group=True)
        if not draft and not destination:
            QMessageBox.warning(
                self,
                tr("compose.title"),
                tr("callsign.invalid" if text.strip() else "compose.destination_required"),
            )
            return
        attached = sum(item.size for item in self.attachments)
        if not draft and attached > self.ATTACHMENT_WARN_BYTES:
            answer = QMessageBox.question(
                self,
                tr("compose.large_attachments_title"),
                tr(
                    "compose.large_attachments",
                    size=round(attached / 1000),
                    minutes=max(1, round(airtime_for(attached) / 60)),
                ),
                QMessageBox.StandardButton.Ok
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Ok,
            )
            if answer != QMessageBox.StandardButton.Ok:
                return
        code = self.template.currentData()
        if code == "Plain":
            subject = self._widget_value(self.field_widgets["subject"])
            body = self._widget_value(self.field_widgets["body"])
        else:
            message_form = FORMS[str(code)]
            values = {
                key: self._widget_value(widget)
                for key, widget in self.field_widgets.items()
            }
            subject = message_form.subject(values) or message_form.display_name("en")
            body = message_form.render(values)
        if self.draft is not None:
            existing = self.runtime.mailstore.get(self.draft.msg_id)
            if existing is None or existing.folder != Folder.DRAFT:
                QMessageBox.warning(self, tr("compose.title"), tr("mail.not_found"))
                return
            message_id = self.draft.msg_id
        else:
            message_id = self.runtime.mailstore.next_id(self.runtime.config.callsign)
        message = MailMessage(
            msg_id=message_id,
            source=self.runtime.config.callsign,
            final_dest=text.strip() if draft else destination,
            subject=subject,
            body=body,
            attachments=list(self.attachments),
            priority=int(self.priority.currentData()),
            created=time.time(),
            hops=[self.runtime.config.callsign],
            folder=Folder.DRAFT if draft else Folder.OUTBOX,
            status=Status.DRAFT if draft else Status.QUEUED,
        )
        self.runtime.mailstore.add(message)
        # The message is on disk, so the operator's work is done and the
        # window has to go. Closing before the bookkeeping means no failure in
        # a refresh, a log line or a listener can leave a dialog standing over
        # a message that was in fact queued.
        self.accept()
        self.runtime.refresh()
        if draft:
            self.draft_saved.emit(message.msg_id)
            return
        self.runtime.events.publish(
            tr("event.mail_queued", id=message.msg_id, destination=destination),
            source="mail",
        )
        self.queued.emit(message.msg_id)


class MessageDialog(QDialog):
    """Read a received message in the same laid-out form used to write one."""

    def __init__(self, message: MailMessage, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(message.subject or tr("mail.no_subject"))

        outer = QVBoxLayout(self)
        header = QFormLayout()
        space_dialog(outer)
        if is_dispatch():
            header.setHorizontalSpacing(16)
            header.setVerticalSpacing(9)
        for label, value in (
            (tr("mail.peer"), f"{message.source} → {message.final_dest}"),
            (tr("mail.subject"), message.subject or tr("mail.no_subject")),
            (tr("mail.status"), tr(f"status.{message.status}")),
            (tr("mail.route"), " → ".join(message.hops) or "-"),
        ):
            field = QLineEdit(value)
            field.setReadOnly(True)
            header.addRow(label, field)
        outer.addLayout(header)

        if message.attachments:
            summary = QLabel(
                ", ".join(
                    f"{safe_attachment_name(a.name)} ({a.size} B)"
                    for a in message.attachments
                )
            )
            summary.setObjectName("Metadata")
            summary.setWordWrap(True)
            header.addRow(tr("mail.attachments"), summary)

        body = QPlainTextEdit(message.body)
        body.setReadOnly(True)
        outer.addWidget(body, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText(
            tr("common.close")
        )
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)
        fit_dialog_to_screen(
            self,
            preferred_size=(720, 640),
            minimum_size=(540, 380),
        )


class _LetterDelegate(QStyledItemDelegate):
    """Render the original row in one cell; IDs, sorting and selection stay native."""

    def paint(self, painter, option, index):
        palette = option.palette
        selected = option.state & QStyle.StateFlag.State_Selected
        rect = option.rect
        painter.save()
        painter.setClipRect(rect)
        painter.fillRect(rect, palette.base())
        if selected or option.state & QStyle.StateFlag.State_MouseOver:
            painter.setRenderHint(painter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(palette.highlight() if selected else palette.alternateBase())
            painter.drawRoundedRect(rect.adjusted(1, 2, -1, -2), 6, 6)
        ink = palette.highlightedText() if selected else palette.text()
        painter.setPen(ink.color())
        font = option.font
        font.setBold(True)
        painter.setFont(font)
        left, width = rect.left() + 12, max(5, rect.width() - 24)
        peer = str(index.data())
        time_text = str(index.siblingAtColumn(5).data() or "")
        stamp = time_text[-5:] if ":" in time_text else ""
        unread = bool(index.data(Qt.ItemDataRole.FontRole))
        if unread:
            painter.setRenderHint(painter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(palette.link())
            painter.drawEllipse(left, rect.top() + 11, 7, 7)
            painter.setPen(ink.color())
        metrics = painter.fontMetrics()
        indent = 14 if unread else 0
        painter.drawText(left + indent, rect.top() + 20,
                         metrics.elidedText(peer, Qt.TextElideMode.ElideRight, max(5, width - indent - 49)))
        font.setBold(False)
        font.setPixelSize(12)
        painter.setFont(font)
        painter.setPen(palette.link().color() if selected else palette.placeholderText().color())
        painter.drawText(left + width - painter.fontMetrics().horizontalAdvance(stamp),
                         rect.top() + 20, stamp)
        painter.setPen(ink.color())
        font.setPixelSize(13)
        font.setBold(unread)
        painter.setFont(font)
        for column, y in ((1, 41), (2, 60)):
            text = str(index.siblingAtColumn(column).data() or "")
            if column == 2:
                font.setBold(False)
                font.setPixelSize(12)
                painter.setFont(font)
                if not selected:
                    painter.setPen(palette.placeholderText().color())
                text += "   ·   " + str(index.siblingAtColumn(4).data() or "")
                count = index.siblingAtColumn(3).data()
                if count and count != "0":
                    text += "   ·   " + tr("mail.attachments") + " " + str(count)
            painter.drawText(left, rect.top() + y, painter.fontMetrics().elidedText(
                text, Qt.TextElideMode.ElideRight, width
            ))
        if not selected:
            painter.setPen(palette.mid().color())
            painter.drawLine(left, rect.bottom(), left + width, rect.bottom())
        painter.restore()


class MailWorkspace(QWidget):
    FOLDER_KEYS = (
        ("mail.inbox", Folder.INBOX),
        ("mail.outbox", Folder.OUTBOX),
        ("mail.sent", Folder.SENT),
        ("mail.transit", Folder.TRANSIT),
        ("mail.drafts", Folder.DRAFT),
    )

    def __init__(self, runtime: ShellRuntime, parent=None, *, dispatch=False) -> None:
        super().__init__(parent)
        self.dispatch = dispatch
        if dispatch:
            self.setObjectName("DispatchMail")
        self.runtime = runtime
        self.folder = Folder.INBOX
        # ``selected_id`` remains the primary row for the reader and for
        # compatibility with existing integrations. The set drives bulk
        # actions and survives table rebuilds.
        self.selected_ids: set[int] = set()
        self.selected_id: int | None = None
        self.current_id: int | None = None
        self._reader_signature: tuple | None = None
        self._row_fingerprints: dict[int, tuple] = {}
        self._attachments: list[Attachment] = []
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        if dispatch:
            outer.setContentsMargins(12, 12, 12, 12)
            outer.setSpacing(12)
        top = QHBoxLayout()
        self.title_label = QLabel()
        self.title_label.setObjectName("PanelHeader")
        self.compose_button = QPushButton()
        self.compose_button.setObjectName("primaryAction")
        self.compose_button.clicked.connect(self.compose)
        self.refresh_button = QPushButton()
        self.refresh_button.clicked.connect(self.refresh)
        # An alert is not mail, but this is where an operator goes to say
        # something to the net, so this is where the control belongs.
        self.alert_button = QPushButton()
        self.alert_button.clicked.connect(self.send_alert)
        if dispatch:
            self.title_label.setParent(self)
            self.title_label.hide()
            self.folder_tabs = QTabBar()
            self.folder_tabs.setObjectName("Folders")
            self.folder_tabs.setExpanding(False)
            self.folder_tabs.setUsesScrollButtons(True)
            self.folder_tabs.setElideMode(Qt.TextElideMode.ElideNone)
            for key, _folder in self.FOLDER_KEYS:
                self.folder_tabs.addTab(tr(key))
            self.folder_tabs.setDrawBase(False)
            top.addWidget(self.folder_tabs, 1)
            self.table_toggle = QPushButton(dual("Table view", "Tabulka"))
            self.table_toggle.setCheckable(True)
            top.addWidget(self.table_toggle)
        else:
            top.addWidget(self.title_label)
        if not dispatch:
            top.addStretch()
        top.addWidget(self.refresh_button)
        top.addWidget(self.alert_button)
        if dispatch:
            self.compose_button.setParent(self)
            self.compose_button.hide()
        else:
            top.addWidget(self.compose_button)
        outer.addLayout(top)

        self.folders = QListWidget()
        self.folders.setMaximumWidth(190)
        for _key, _folder in self.FOLDER_KEYS:
            self.folders.addItem("")
        self.folders.currentRowChanged.connect(self._select_folder)
        if dispatch:
            self.folders.setParent(self)
            self.folders.hide()
            self.folder_tabs.currentChanged.connect(self.folders.setCurrentRow)
            self.folders.currentRowChanged.connect(self.folder_tabs.setCurrentIndex)
        else:
            splitter = QSplitter(Qt.Orientation.Horizontal)
            splitter.addWidget(self.folders)

        content = QSplitter(Qt.Orientation.Vertical)
        self.content = content
        self.messages = RowTable(0, 6)
        self.messages.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.messages.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        header = self.messages.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(False)
        header.setMinimumSectionSize(70)
        for column, width in (
            (0, 130),
            (1, 250),
            (2, 105),
            (3, 90),
            (4, 100),
            (5, 145),
        ):
            header.resizeSection(column, width)
        self.messages.setSortingEnabled(True)
        self.messages.itemSelectionChanged.connect(self._open_selected)
        self.messages.doubleClicked.connect(self.open_in_window)
        self.delete_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Delete), self.messages)
        self.delete_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.delete_shortcut.setAutoRepeat(False)
        self.delete_shortcut.activated.connect(self.delete_selected)
        content.addWidget(self.messages)

        reader = QWidget()
        if dispatch:
            reader.setObjectName("DispatchReader")
            reader.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
            self.content.setHandleWidth(12)
        reader_layout = QVBoxLayout(reader)
        if dispatch:
            reader_layout.setContentsMargins(14, 14, 14, 14)
            reader_layout.setSpacing(9)
        else:
            reader_layout.setContentsMargins(0, 4, 0, 0)
        self.reader = QPlainTextEdit()
        self.reader.setReadOnly(True)
        if dispatch:
            self.reader_heading = QLabel()
            self.reader_heading.setTextFormat(Qt.TextFormat.PlainText)
            self.reader_heading.setWordWrap(True)
            self.reader_heading.setObjectName("PanelHeader")
            self.reader_heading.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            reader_layout.addWidget(self.reader_heading)
            self.reader_details = QLabel()
            self.reader_details.setTextFormat(Qt.TextFormat.PlainText)
            self.reader_details.setWordWrap(True)
            self.reader_details.setObjectName("LetterDetails")
            self.reader_details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            reader_layout.addWidget(self.reader_details)
        reader_layout.addWidget(self.reader, 1)

        self.attachment_bar = QWidget()
        attachment_row = QVBoxLayout(self.attachment_bar) if dispatch else QHBoxLayout(self.attachment_bar)
        attachment_row.setContentsMargins(0, 4, 0, 0)
        self.attachment_label = QLabel()
        self.attachment_label.setObjectName("Metadata")
        self.attachment_picker = QComboBox()
        self.attachment_picker.setMinimumWidth(220)
        self.open_attachment_button = QPushButton()
        self.open_attachment_button.clicked.connect(self.open_attachment)
        self.save_attachment_button = QPushButton()
        self.save_attachment_button.clicked.connect(self.save_attachment)
        self.save_all_button = QPushButton()
        self.save_all_button.clicked.connect(self.save_all_attachments)
        attachment_row.addWidget(self.attachment_label)
        attachment_row.addWidget(self.attachment_picker, 1)
        attachment_buttons = QHBoxLayout() if dispatch else attachment_row
        if dispatch:
            attachment_row.addLayout(attachment_buttons)
        attachment_buttons.addWidget(self.open_attachment_button)
        attachment_buttons.addWidget(self.save_attachment_button)
        attachment_buttons.addWidget(self.save_all_button)
        self.attachment_bar.setVisible(False)
        reader_layout.addWidget(self.attachment_bar)

        self.reply_button = QPushButton()
        self.reply_button.clicked.connect(self.reply)
        self.forward_button = QPushButton()
        self.forward_button.clicked.connect(self.forward_selected)
        self.send_button = QPushButton()
        self.send_button.setObjectName("primaryAction")
        self.send_button.clicked.connect(self.send_selected)
        self.delete_button = QPushButton()
        self.delete_button.clicked.connect(self.delete_selected)
        self.leave_button = QPushButton(dual("Leave a message", "Zanechat zprávu"))
        self.leave_button.clicked.connect(self.leave_selected)
        if dispatch:
            actions = QGridLayout()
            self.edit_draft = QPushButton(dual("Edit draft", "Upravit koncept"))
            self.edit_draft.setObjectName("primaryAction")
            self.edit_draft.clicked.connect(self._edit_draft)
            actions.addWidget(self.edit_draft, 0, 0)
            self.reply_button.setObjectName("primaryAction")
            actions.addWidget(self.reply_button, 0, 0)
            actions.addWidget(self.forward_button, 0, 1)
            actions.addWidget(self.delete_button, 0, 2)
            actions.addWidget(self.send_button, 1, 0, 1, 2)
            actions.addWidget(self.leave_button, 1, 2)
        else:
            actions = QHBoxLayout()
            actions.addWidget(self.reply_button)
            actions.addWidget(self.forward_button)
            actions.addWidget(self.send_button)
            actions.addWidget(self.leave_button)
            actions.addStretch()
            actions.addWidget(self.delete_button)
        reader_layout.addLayout(actions)
        content.addWidget(reader)
        content.setSizes([300, 280])
        if dispatch:
            content.setChildrenCollapsible(False)
            self.messages.setMinimumSize(204, 104)
            self.messages.setMouseTracking(True)
            self.messages.empty_text = dual("No messages here", "Žádné zprávy")
            self.reader.setMinimumHeight(84)
            self._letter_delegate = _LetterDelegate(self.messages)
            self.table_toggle.toggled.connect(self._display_mode)
            outer.addWidget(content, 1)
            self.messages.sortItems(5, Qt.SortOrder.DescendingOrder)
            self._display_mode(False)
        else:
            splitter.addWidget(content)
            splitter.setStretchFactor(1, 1)
            outer.addWidget(splitter, 1)
        self.retranslate_ui()
        self.folders.setCurrentRow(0)

    def _display_mode(self, table):
        view = self.messages
        view.setItemDelegateForColumn(0, None if table else self._letter_delegate)
        view.horizontalHeader().setVisible(table)
        view.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Interactive if table else QHeaderView.ResizeMode.Stretch
        )
        for index in range(1, view.columnCount()):
            view.setColumnHidden(index, not table)
        if table:
            view.setColumnWidth(0, 130)
        view.verticalHeader().setDefaultSectionSize(27 if table else 72)
        self.table_toggle.setText(dual("List view", "Seznam") if table else dual("Table view", "Tabulka"))
        self._arrange_reader()

    def _arrange_reader(self):
        vertical = self.table_toggle.isChecked() or self.width() < 660
        orientation = Qt.Orientation.Vertical if vertical else Qt.Orientation.Horizontal
        if self.content.orientation() != orientation:
            self.content.setOrientation(orientation)
            self.content.setSizes([200, 320] if vertical else [300, 490])

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.dispatch and hasattr(self, "content"):
            self._arrange_reader()

    def retranslate_ui(self) -> None:
        self.title_label.setText(tr("mail.title"))
        self.compose_button.setText(tr("mail.compose"))
        self.alert_button.setText(tr("alert.send"))
        self.refresh_button.setText(tr("mail.refresh"))
        self._set_message_headers()
        if not self.dispatch:
            self.reader.setPlaceholderText(tr("mail.select"))
        self.attachment_label.setText(tr("mail.attachments"))
        self.open_attachment_button.setText(tr("mail.attachment_open"))
        self.save_attachment_button.setText(tr("mail.attachment_save"))
        self.save_all_button.setText(tr("mail.attachment_save_all"))
        self.reply_button.setText(tr("mail.reply"))
        self.forward_button.setText(tr("mail.forward"))
        self.send_button.setText(tr("mail.send_queued"))
        self.leave_button.setText(dual("Leave a message", "Zanechat zprávu"))
        self.delete_button.setText(tr("mail.delete"))
        self._reader_signature = None
        self.refresh()

    def _select_folder(self, row: int) -> None:
        if 0 <= row < len(self.FOLDER_KEYS):
            self.folder = self.FOLDER_KEYS[row][1]
            if self.dispatch:
                self.send_button.setVisible(self.folder in (Folder.OUTBOX, Folder.TRANSIT))
                self.leave_button.setVisible(self.folder == Folder.OUTBOX)
                self.reply_button.setVisible(self.folder == Folder.INBOX)
                self.edit_draft.setVisible(self.folder == Folder.DRAFT)
            self._clear_selection()
            self.refresh()

    def _set_message_headers(self) -> None:
        if self.folder == Folder.INBOX:
            peer_key = "mail.from"
            date_key = "mail.received_at"
        elif self.folder == Folder.TRANSIT:
            peer_key = "mail.peer"
            date_key = "mail.received_at"
        elif self.folder == Folder.SENT:
            peer_key = "mail.to"
            date_key = "mail.sent_at"
        else:
            peer_key = "mail.to"
            date_key = "mail.created"
        self.messages.setHorizontalHeaderLabels(
            [
                tr(peer_key),
                tr("mail.subject"),
                tr("mail.status"),
                tr("mail.attachments"),
                tr("mail.size"),
                tr(date_key),
            ]
        )

    @staticmethod
    def _metadata_fingerprint(metadata: dict) -> tuple:
        """Fields that can change what the selected reader needs to show."""
        return (
            metadata.get("msg_id"),
            metadata.get("source"),
            metadata.get("final_dest"),
            metadata.get("subject"),
            metadata.get("status"),
            metadata.get("server_path", {}).get("state"),
            metadata.get("folder"),
            metadata.get("size"),
            metadata.get("att"),
            tuple(metadata.get("hops") or ()),
        )

    def _date_metadata_key(self) -> str:
        if self.folder in (Folder.INBOX, Folder.TRANSIT):
            return "received_at"
        if self.folder == Folder.SENT:
            return "sent_at"
        return "created"

    def _clear_selection(self) -> None:
        self.selected_ids.clear()
        self.selected_id = None
        self.current_id = None
        self._reader_signature = None
        self._row_fingerprints = {}
        self.messages.blockSignals(True)
        try:
            self.messages.clearSelection()
        finally:
            self.messages.blockSignals(False)
        self.reader.clear()
        if self.dispatch:
            empty = not self.messages.rowCount()
            self.reader_heading.setText(
                dual("This folder is empty", "Složka je prázdná") if empty else
                dual("Select a message", "Vyberte zprávu")
            )
            self.reader_details.setText(
                dual("Use New message to write to another station.",
                     "Pro napsání jiné stanici použijte tlačítko Nová zpráva.")
                if empty else dual("Double-click to open in a separate window.",
                                   "Dvojklikem otevřete zprávu v samostatném okně.")
            )
        self.reply_button.setEnabled(False)
        self.forward_button.setEnabled(False)
        self.send_button.setEnabled(False)
        if self.dispatch:
            self.leave_button.setEnabled(False)
            self.edit_draft.setEnabled(False)
        self.delete_button.setEnabled(False)
        self._show_attachments(None)

    # ---------------------------- attachments ------------------------- #
    # Attachment names arrive over the air from another station, so they are
    # never used as a path: only the bare filename is kept, and the operator
    # always picks the destination.
    RISKY_SUFFIXES = frozenset({
        ".bat", ".cmd", ".com", ".cpl", ".dll", ".exe", ".hta", ".inf", ".jar",
        ".js", ".jse", ".lnk", ".msc", ".msi", ".msp", ".pif", ".ps1", ".reg",
        ".scr", ".sct", ".vb", ".vbe", ".vbs", ".wsf", ".wsh",
    })

    _safe_name = staticmethod(safe_attachment_name)

    def _show_attachments(self, message: MailMessage | None) -> None:
        self._attachments = list(message.attachments) if message else []
        self.attachment_picker.clear()
        for item in self._attachments:
            self.attachment_picker.addItem(
                f"{self._safe_name(item.name)}  ({item.size} B)"
            )
        has_any = bool(self._attachments)
        self.attachment_bar.setVisible(has_any)
        self.open_attachment_button.setEnabled(has_any)
        self.save_attachment_button.setEnabled(has_any)
        self.save_all_button.setEnabled(len(self._attachments) > 1)

    def _current_attachment(self) -> Attachment | None:
        index = self.attachment_picker.currentIndex()
        if 0 <= index < len(self._attachments):
            return self._attachments[index]
        return None

    def open_attachment(self) -> None:
        attachment = self._current_attachment()
        if attachment is None:
            return
        name = self._safe_name(attachment.name)
        if Path(name).suffix.lower() in self.RISKY_SUFFIXES:
            source = "?"
            if self.selected_id is not None:
                message = self.runtime.mailstore.get(self.selected_id)
                source = message.source if message else "?"
            answer = QMessageBox.warning(
                self,
                tr("mail.attachment_risky_title"),
                tr("mail.attachment_risky", name=name, source=source),
                QMessageBox.StandardButton.Open
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Open:
                return
        target = Path(tempfile.mkdtemp(prefix="guardian-attachment-")) / name
        try:
            target.write_bytes(attachment.data)
        except OSError as exc:
            QMessageBox.warning(
                self,
                tr("mail.attachments"),
                tr("mail.attachment_save_error", name=name, error=str(exc)),
            )
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
            QMessageBox.information(
                self,
                tr("mail.attachments"),
                tr("mail.attachment_open_error", name=name),
            )

    def save_attachment(self) -> None:
        attachment = self._current_attachment()
        if attachment is None:
            return
        name = self._safe_name(attachment.name)
        chosen, _ = QFileDialog.getSaveFileName(
            self, tr("mail.attachment_save"), name
        )
        if not chosen:
            return
        try:
            Path(chosen).write_bytes(attachment.data)
        except OSError as exc:
            QMessageBox.warning(
                self,
                tr("mail.attachments"),
                tr("mail.attachment_save_error", name=name, error=str(exc)),
            )
            return
        self.runtime.events.publish(
            tr("mail.attachment_saved", name=name, path=chosen),
            source="mail",
        )

    def save_all_attachments(self) -> None:
        if not self._attachments:
            return
        folder = QFileDialog.getExistingDirectory(
            self, tr("mail.attachment_choose_folder")
        )
        if not folder:
            return
        saved = 0
        for attachment in self._attachments:
            name = self._safe_name(attachment.name)
            try:
                (Path(folder) / name).write_bytes(attachment.data)
            except OSError as exc:
                QMessageBox.warning(
                    self,
                    tr("mail.attachments"),
                    tr("mail.attachment_save_error", name=name, error=str(exc)),
                )
                continue
            saved += 1
        if saved:
            self.runtime.events.publish(
                tr("mail.attachment_saved_all", count=saved, path=folder),
                source="mail",
            )

    @staticmethod
    def _format_local_time(value) -> str:
        if value in (None, "", 0):
            return tr("mail.unknown_time")
        try:
            stamp = float(value)
            if stamp <= 0:
                return tr("mail.unknown_time")
            return datetime.fromtimestamp(stamp).astimezone().strftime(
                "%Y-%m-%d %H:%M"
            )
        except (OverflowError, OSError, TypeError, ValueError):
            return tr("mail.unknown_time")

    def refresh(self) -> None:
        counts = self.runtime.mailstore.counts()
        for index, (key, folder) in enumerate(self.FOLDER_KEYS):
            unread = self.runtime.mailstore.unread(folder)
            suffix = tr("mail.new_count", count=unread) if unread else ""
            self.folders.item(index).setText(
                f"{tr(key)} ({counts.get(folder, 0)}{suffix})"
            )
            if self.dispatch:
                text = f"{tr(key)}  {counts.get(folder, 0)}"
                if unread:
                    text += f"  ● {unread}"
                self.folder_tabs.setTabText(index, text)
                self.folder_tabs.setTabToolTip(index, self.folders.item(index).text())
        current_id = self.current_id
        current_index = self.messages.currentIndex()
        if current_index.isValid():
            current_item = self.messages.item(current_index.row(), 0)
            if current_item is not None:
                current_id = int(current_item.data(Qt.ItemDataRole.UserRole))
        rows = self.runtime.mailstore.list(self.folder)
        self._set_message_headers()
        self._row_fingerprints = {
            int(metadata["msg_id"]): self._metadata_fingerprint(metadata)
            for metadata in rows
        }
        row_ids = {int(metadata["msg_id"]) for metadata in rows}
        self.selected_ids.intersection_update(row_ids)
        if self.selected_id not in self.selected_ids:
            self.selected_id = next(
                (
                    int(metadata["msg_id"])
                    for metadata in rows
                    if int(metadata["msg_id"]) in self.selected_ids
                ),
                None,
            )
        if current_id not in self.selected_ids:
            current_id = self.selected_id
        self.current_id = current_id
        sorting_enabled = self.messages.isSortingEnabled()
        sort_column = self.messages.horizontalHeader().sortIndicatorSection()
        sort_order = self.messages.horizontalHeader().sortIndicatorOrder()
        self.messages.blockSignals(True)
        try:
            self.messages.setSortingEnabled(False)
            self.messages.clearSelection()
            self.messages.setRowCount(len(rows))
            for row, metadata in enumerate(rows):
                if self.folder == Folder.INBOX:
                    peer = metadata["source"]
                elif self.folder == Folder.TRANSIT:
                    peer = f"{metadata['source']} → {metadata['final_dest']}"
                else:
                    peer = metadata["final_dest"]
                timestamp_key = self._date_metadata_key()
                timestamp = metadata.get(timestamp_key)
                try:
                    sort_timestamp = float(timestamp) if timestamp else -1.0
                except (TypeError, ValueError):
                    sort_timestamp = -1.0
                values = (
                    peer,
                    metadata.get("subject") or tr("mail.no_subject"),
                    server_status(metadata.get("server_path", {})) or tr(f"status.{metadata.get('status', '')}"),
                    str(metadata.get("att", 0)),
                    f"{metadata.get('size', 0)} B",
                    self._format_local_time(timestamp),
                )
                for column, value in enumerate(values):
                    item = _MailDateItem(value) if column == 5 else QTableWidgetItem(value)
                    item.setData(Qt.ItemDataRole.UserRole, metadata["msg_id"])
                    if column == 5:
                        item.setData(
                            Qt.ItemDataRole.UserRole + 1,
                            sort_timestamp,
                        )
                    if not metadata.get("read", True):
                        font = item.font()
                        font.setBold(True)
                        item.setFont(font)
                    if column == 0:
                        item.setToolTip(
                            f"{metadata['source']} → {metadata['final_dest']}"
                        )
                    self.messages.setItem(row, column, item)
            self.messages.setSortingEnabled(sorting_enabled)
            if sorting_enabled and sort_column >= 0:
                self.messages.sortItems(sort_column, sort_order)
            # Sorting can move rows after they were populated; restore by
            # message id so refresh never changes the operator's choice.
            self.messages.clearSelection()
            selection = self.messages.selectionModel()
            flags = (
                QItemSelectionModel.SelectionFlag.Select
                | QItemSelectionModel.SelectionFlag.Rows
            )
            for row in range(self.messages.rowCount()):
                item = self.messages.item(row, 0)
                if item is not None and int(item.data(Qt.ItemDataRole.UserRole)) in self.selected_ids:
                    selection.select(self.messages.model().index(row, 0), flags)
            if self.current_id is not None:
                for row in range(self.messages.rowCount()):
                    item = self.messages.item(row, 0)
                    if item is not None and int(item.data(Qt.ItemDataRole.UserRole)) == self.current_id:
                        selection.setCurrentIndex(
                            self.messages.model().index(row, 0),
                            QItemSelectionModel.SelectionFlag.NoUpdate,
                        )
                        break
        finally:
            self.messages.setSortingEnabled(sorting_enabled)
            self.messages.blockSignals(False)
        if not self.selected_ids:
            self._clear_selection()
        else:
            self._render_selected(mark_read=False)

    def open_message(self, message_id: int) -> None:
        # A newly shown table may not have laid out its columns yet. Drive
        # the same selection state as a user click without relying on geometry.
        if message_id not in {row["msg_id"] for row in self.runtime.mailstore.list(self.folder)}:
            return
        self.selected_ids = {message_id}
        self.current_id = self.selected_id = message_id
        self._render_selected(mark_read=True)
        self.refresh()
        self.messages.scrollTo(self.messages.currentIndex())

    def _open_selected(self) -> None:
        selected_rows = self.messages.selectionModel().selectedRows()
        if not selected_rows:
            self._clear_selection()
            return
        self.selected_ids = {
            int(self.messages.item(index.row(), 0).data(Qt.ItemDataRole.UserRole))
            for index in selected_rows
        }
        current_item = self.messages.item(self.messages.currentRow(), 0)
        self.current_id = (
            int(current_item.data(Qt.ItemDataRole.UserRole))
            if current_item is not None
            else int(
                self.messages.item(selected_rows[0].row(), 0).data(
                    Qt.ItemDataRole.UserRole
                )
            )
        )
        self.selected_id = (
            self.current_id
            if self.current_id in self.selected_ids
            else int(
                self.messages.item(selected_rows[0].row(), 0).data(
                    Qt.ItemDataRole.UserRole
                )
            )
        )
        self._render_selected(mark_read=True)
        if len(self.selected_ids) != 1:
            return
        self.refresh()

    def _render_selected(self, *, mark_read: bool) -> None:
        if len(self.selected_ids) != 1:
            if self.dispatch:
                self.leave_button.setEnabled(False)
                self.edit_draft.setEnabled(False)
                self.reader_heading.clear()
                self.reader_details.clear()
            signature = ("multiple", tuple(sorted(self.selected_ids)), self.current_id)
            if signature == self._reader_signature:
                return
            self._reader_signature = signature
            self.reader.setPlainText(
                tr("mail.multiple_selected", count=len(self.selected_ids))
            )
            self.reply_button.setEnabled(False)
            self.forward_button.setEnabled(False)
            self.send_button.setEnabled(False)
            self.delete_button.setEnabled(True)
            self._show_attachments(None)
            return
        if self.selected_id is None:
            self._clear_selection()
            return
        if mark_read:
            self.runtime.mailstore.mark_read(self.selected_id)
        row_fingerprint = self._row_fingerprints.get(self.selected_id)
        signature = (
            "message",
            self.selected_id,
            row_fingerprint,
            language().value,
        )
        if signature == self._reader_signature:
            return
        message = self.runtime.mailstore.get(self.selected_id)
        if message is None:
            self._reader_signature = ("missing", self.selected_id, language().value)
            if self.dispatch:
                self.leave_button.setEnabled(False)
                self.edit_draft.setEnabled(False)
                self.reader_heading.clear()
                self.reader_details.clear()
            self.reader.setPlainText(tr("mail.not_found"))
            self.reply_button.setEnabled(False)
            self.forward_button.setEnabled(False)
            self.send_button.setEnabled(False)
            self.delete_button.setEnabled(True)
            self._show_attachments(None)
            return
        self._reader_signature = signature
        route = " -> ".join(message.hops) or "-"
        status = server_status(self.runtime.mailstore.server_path(message.msg_id)) or tr(f"status.{message.status}")
        attachments = "\n".join(
            f"  {item.name} ({item.size} B)" for item in message.attachments
        ) or f"  {tr('mail.none')}"
        if self.dispatch:
            self.reader_heading.setText(message.subject or tr("mail.no_subject"))
            details = f"{message.source}   →   {message.final_dest}    ·    {status}"
            if message.hops:
                details += "    ·    " + route
            self.reader_details.setText(details)
            self.reader.setPlainText(message.body)
        else:
            self.reader.setPlainText(tr(
                "mail.reader",
                source=message.source,
                dest=message.final_dest,
                subject=message.subject,
                status=status,
                route=route,
                attachments=attachments,
                line="-" * 52,
                body=message.body,
            ))
        self.reply_button.setEnabled(message.folder == Folder.INBOX)
        self.forward_button.setEnabled(True)
        if self.dispatch:
            self.leave_button.setEnabled(message.folder == Folder.OUTBOX)
            self.edit_draft.setEnabled(message.folder == Folder.DRAFT)
        self.send_button.setEnabled(
            message.folder in (Folder.OUTBOX, Folder.TRANSIT)
        )
        self.delete_button.setEnabled(True)
        self._show_attachments(message)

    def open_in_window(self, *_args) -> None:
        """Double-click: read the message in the roomier form layout."""
        if self.selected_id is None or len(self.selected_ids) != 1:
            return
        message = self.runtime.mailstore.get(self.selected_id)
        if message is None:
            return
        MessageDialog(message, self).exec()

    def _edit_draft(self):
        if self.folder != Folder.DRAFT or len(self.selected_ids) != 1:
            return
        draft = self.runtime.mailstore.get(self.selected_id)
        if draft and draft.folder == Folder.DRAFT:
            dialog = ComposeDialog(self.runtime, self, draft=draft)
            dialog.draft_saved.connect(lambda _: self.refresh())
            dialog.queued.connect(lambda _: self.refresh())
            dialog.exec()

    def compose(self, *, reply_to: MailMessage | None = None, forward_from: MailMessage | None = None) -> None:
        dialog = ComposeDialog(self.runtime, self, reply_to=reply_to, forward_from=forward_from)
        if self.dispatch:
            dialog.draft_saved.connect(lambda _: self.refresh())
        dialog.queued.connect(lambda _message_id: self.refresh())
        dialog.exec()

    def send_alert(self) -> None:
        AlertDialog(self.runtime, self).exec()

    def reply(self) -> None:
        if self.selected_id is None or len(self.selected_ids) != 1:
            return
        message = self.runtime.mailstore.get(self.selected_id)
        if message is not None:
            self.compose(reply_to=message)

    def forward_selected(self) -> None:
        if self.selected_id is None or len(self.selected_ids) != 1:
            return
        message = self.runtime.mailstore.get(self.selected_id)
        if message is not None:
            self.compose(forward_from=message)

    def delete_selected(self) -> None:
        message_ids = tuple(sorted(self.selected_ids))
        if not message_ids and self.selected_id is not None:
            message_ids = (self.selected_id,)
        if not message_ids:
            return
        answer = QMessageBox.question(
            self,
            tr("mail.delete"),
            tr("mail.delete_many_confirm", count=len(message_ids)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        folder = self.folder
        self._clear_selection()

        def completed(result) -> None:
            if result.error is not None:
                self.selected_ids.update(message_ids)
                self.selected_id = message_ids[0]
                QMessageBox.warning(self, tr("mail.delete"), str(result.error))
                self.refresh()
                return
            self.runtime.events.publish(
                tr("event.mail_deleted_many", count=int(result.value or 0)),
                source="mail",
            )
            self.runtime.refresh()
            self.refresh()

        if not self.runtime.workers.submit(
            "mail-delete-bulk",
            lambda: self.runtime.operations.delete_mail(message_ids, folder=folder),
            completed,
        ):
            self.selected_ids.update(message_ids)
            self.selected_id = message_ids[0]
            self.refresh()

    def send_selected(self) -> None:
        if self.selected_id is None or len(self.selected_ids) != 1:
            return
        server = getattr(self.runtime, "ardos_cz", None)
        if server is not None:
            result = server.send(self.selected_id)
            if result is not None:
                self.refresh()
                return
        # `send_queued()` can also return False because an operator cancelled
        # a required manual no-CAT QSY. Do not misreport that deliberate safety
        # stop as a missing control channel.
        coordinator = getattr(self.runtime.operations, "coordinator", None)
        radios = coordinator.radios if coordinator is not None else [self.runtime.operations]
        if not any(radio.audio_transport is not None for radio in radios):
            QMessageBox.information(
                self,
                tr("mail.send_queued"),
                tr("mail.send_requires_control"),
            )
            return
        if len(radios) == 1 and self.runtime.operations.scanner is not None:
            QMessageBox.information(
                self,
                tr("mail.send_queued"),
                tr("mail.stop_scanner"),
            )
            return
        if not self.runtime.operations.send_queued(self.selected_id):
            self.runtime.refresh()
            self.refresh()
            return
        self.runtime.refresh()
        self.refresh()

    def leave_selected(self) -> None:
        if self.selected_id is None or len(self.selected_ids) != 1:
            return
        answer = QMessageBox.question(self, "ARDOS CZ", dual(
            "Store this message on the server until the recipient imports it or retention expires? This is not immediate delivery.",
            "Uložit zprávu na server do vyzvednutí adresátem nebo do vypršení úložní doby? Nejde o okamžité doručení."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer == QMessageBox.StandardButton.Yes:
            server = getattr(self.runtime, "ardos_cz", None)
            if server is None or not server.send(self.selected_id, leave=True):
                QMessageBox.information(self, "ARDOS CZ", dual(
                    "Enable and register ARDOS CZ; select your own queued message and wait for the current operation.",
                    "Zapněte a registrujte ARDOS CZ; vyberte vlastní zprávu k odeslání a vyčkejte na dokončení operace."))
            self.refresh()
