import os
import subprocess
import sys
from pathlib import Path
from typing import Callable

from PySide6.QtCore import Qt, QThreadPool, QTimer
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QMainWindow,
    QMessageBox, QPushButton, QSplitter, QTableView, QTabWidget, QVBoxLayout, QWidget,
)

from .. import branding, i18n
from ..models.report import Report
from ..report.json_export import export_json
from ..report.md_export import export_markdown
from ..rules.scoring import virtualization_state
from ..scan import ScanService
from ..settings import THEMES, Settings
from ..updater import AppUpdater, UpdateInfo, UpdateResult
from . import viewmodel as vm
from .detail_panel import DetailPanel
from .device_table import DeviceTableModel
from .sysinfo_panel import SystemInfoPanel
from .tasks import BackgroundTask
from .theme import apply_theme

LANGUAGE_NAMES = {"en": "English", "ru": "Русский"}


def resolve_export_path(path: str, selected_filter: str) -> str:
    """Ensure the saved path extension matches the chosen filter when none (or the opposite default) was typed."""
    if not path:
        return ""
    lower = path.lower()
    if "*.md" in selected_filter:
        if not lower.endswith(".md"):
            return str(Path(path).with_suffix(".md")) if lower.endswith(".json") else path + ".md"
        return path
    if "*.json" in selected_filter and not lower.endswith((".json", ".md")):
        return path + ".json"
    return path


class MainWindow(QMainWindow):
    def __init__(
        self,
        service: ScanService | None = None,
        choose_export_path: Callable[[], str] | None = None,
        sysinfo_source=None,
        app_updater: AppUpdater | None = None,
        confirm_update: Callable[[UpdateInfo], bool] | None = None,
        restart_handler: Callable[[UpdateResult], None] | None = None,
    ):
        super().__init__()
        self.service = service or ScanService()
        self._choose_export_path = choose_export_path or self._default_chooser
        self._explicit_updater = app_updater is not None
        self.app_updater = app_updater or AppUpdater()
        self._confirm_update = confirm_update or self._default_confirm_update
        self._restart_handler = restart_handler or self._default_restart
        self.report: Report | None = None
        self._rows: list[vm.DeviceRow] = []
        self._task: BackgroundTask | None = None
        self._update_task: BackgroundTask | None = None
        self._update_state: str = "idle"  # "idle" | "checking" | "installing"
        self._update_silent: bool = False
        self._pending_update: UpdateInfo | None = None
        self._closing: bool = False
        self._status: tuple[str, dict] = ("ui.status.ready", {})

        self.setWindowTitle(f"{branding.APP_NAME} — {branding.TAGLINE}")
        self.resize(1100, 700)

        self.scan_button = QPushButton()
        self.export_button = QPushButton()
        self.serials_check = QCheckBox()
        self.only_findings_check = QCheckBox()
        self.auto_updates_check = QCheckBox()
        self.update_button = QPushButton()
        self.language_label = QLabel()
        self.language_combo = QComboBox()
        for code in i18n.SUPPORTED_LANGUAGES:
            self.language_combo.addItem(LANGUAGE_NAMES.get(code, code), code)
        self.theme_label = QLabel()
        self.theme_combo = QComboBox()
        for name in THEMES:
            self.theme_combo.addItem("", name)  # labels are set in _retranslate

        bar = QHBoxLayout()
        for w in (self.scan_button, self.export_button, self.serials_check, self.only_findings_check):
            bar.addWidget(w)
        bar.addStretch(1)
        bar.addWidget(self.auto_updates_check)
        bar.addWidget(self.update_button)

        self.table_model = DeviceTableModel()
        self.table = QTableView()
        self.table.setModel(self.table_model)
        self.table.setSelectionBehavior(QTableView.SelectRows)
        self.table.setSelectionMode(QTableView.SingleSelection)
        self.table.setEditTriggers(QTableView.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.setSortingEnabled(True)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.detail = DetailPanel()

        split = QSplitter(Qt.Vertical)
        split.addWidget(self.table)
        split.addWidget(self.detail)
        split.setSizes([360, 280])

        check_page = QWidget()
        layout = QVBoxLayout(check_page)
        layout.addLayout(bar)
        layout.addWidget(split)
        self.sysinfo = SystemInfoPanel(sysinfo_source)

        language = QWidget()  # shared by both tabs, so it sits in the tab bar corner
        lang_layout = QHBoxLayout(language)
        lang_layout.setContentsMargins(0, 0, 4, 0)
        lang_layout.addWidget(self.theme_label)
        lang_layout.addWidget(self.theme_combo)
        lang_layout.addSpacing(8)
        lang_layout.addWidget(self.language_label)
        lang_layout.addWidget(self.language_combo)

        self.tabs = QTabWidget()
        self.tabs.addTab(check_page, "")
        self.tabs.addTab(self.sysinfo, "")
        self.tabs.setCornerWidget(language, Qt.TopRightCorner)
        self.setCentralWidget(self.tabs)
        self.status_label = QLabel()
        self.statusBar().addPermanentWidget(self.status_label)

        settings = Settings.load()
        i18n.set_language(settings.language)
        self.language_combo.blockSignals(True)
        self.language_combo.setCurrentIndex(self.language_combo.findData(settings.language))
        self.language_combo.blockSignals(False)
        apply_theme(settings.theme)
        self.theme_combo.blockSignals(True)
        self.theme_combo.setCurrentIndex(self.theme_combo.findData(settings.theme))
        self.theme_combo.blockSignals(False)
        self.auto_updates_check.blockSignals(True)
        self.auto_updates_check.setChecked(settings.auto_check_updates)
        self.auto_updates_check.blockSignals(False)

        self.scan_button.clicked.connect(self.start_scan)
        self.export_button.clicked.connect(self.export_report)
        self.only_findings_check.toggled.connect(lambda _: self._refresh_rows())
        self.auto_updates_check.toggled.connect(self._auto_updates_toggled)
        self.update_button.clicked.connect(lambda: self.check_for_updates(silent=False))
        self.language_combo.currentIndexChanged.connect(self._language_changed)
        self.theme_combo.currentIndexChanged.connect(self._theme_changed)
        self.table.selectionModel().selectionChanged.connect(self._selection_changed)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.sysinfo.copied.connect(lambda: self._show_status("ui.sys.copied"))

        self._retranslate()
        self.export_button.setEnabled(False)
        self._show_status("ui.status.ready")
        if settings.auto_check_updates and (
            self._explicit_updater or os.environ.get("FAKEHW_NO_AUTO_UPDATE") != "1"
        ):
            QTimer.singleShot(0, lambda: self.check_for_updates(silent=True))

    def closeEvent(self, event) -> None:
        self._closing = True
        super().closeEvent(event)

    # ---- texts ----

    def _retranslate(self) -> None:
        t = i18n.t
        self.scan_button.setText(t("ui.scanning") if self._task else t("ui.scan"))
        self.export_button.setText(t("ui.export"))
        self.serials_check.setText(t("ui.include_serials"))
        self.only_findings_check.setText(t("ui.only_findings"))
        self.auto_updates_check.setText(t("ui.update.auto"))
        self._update_button_text()
        self.language_label.setText(t("ui.language"))
        self.theme_label.setText(t("ui.theme"))
        for i in range(self.theme_combo.count()):
            self.theme_combo.setItemText(i, t(f"ui.theme.{self.theme_combo.itemData(i)}"))
        self.tabs.setTabText(0, t("ui.tab.check"))
        self.tabs.setTabText(1, t("ui.tab.sysinfo"))
        self.table_model.refresh()
        self.detail.retranslate()
        self.sysinfo.retranslate()
        self.statusBar().showMessage(i18n.t(self._status[0], **self._status[1]))
        self._update_status()

    def _show_status(self, key: str, **kw) -> None:
        self._status = (key, kw)
        self.statusBar().showMessage(i18n.t(key, **kw))

    def _update_status(self) -> None:
        if not self.report:
            self.status_label.setText("")
            return
        kb = self.report.kb_versions
        virt = vm.virtualization_text(virtualization_state(self.report.devices))
        self.status_label.setText(
            i18n.t("ui.status.kb", pci=kb.get("pci", "?"), usb=kb.get("usb", "?")) + " | "
            + i18n.t("ui.status.virtualization", state=virt))

    # ---- scanning ----

    def start_scan(self) -> None:
        if self._task is not None:
            return
        include_serials, lang = self.serials_check.isChecked(), i18n.get_language()
        self._task = BackgroundTask(lambda: self.service.scan(include_serials, lang))
        self._task.signals.done.connect(self._scan_done)
        self._task.signals.failed.connect(self._scan_failed)
        self.scan_button.setEnabled(False)
        self.scan_button.setText(i18n.t("ui.scanning"))
        QThreadPool.globalInstance().start(self._task)

    def _finish_task(self) -> None:
        self._task = None
        self.scan_button.setEnabled(True)
        self.scan_button.setText(i18n.t("ui.scan"))

    def _scan_done(self, report: Report) -> None:
        if self._closing:
            return
        self._finish_task()
        self.report = report
        self.export_button.setEnabled(True)
        self._refresh_rows()
        with_findings = sum(1 for r in self._rows if r.has_findings)
        self._show_status("ui.status.done", n=len(self._rows), m=with_findings)
        self._update_status()

    def _scan_failed(self, message: str) -> None:
        if self._closing:
            return
        self._finish_task()
        self._show_status("ui.status.error", error=message)

    def _refresh_rows(self) -> None:
        self._rows = vm.build_rows(self.report) if self.report else []
        self.table_model.set_rows(vm.filter_rows(self._rows, self.only_findings_check.isChecked()))
        self.table.sortByColumn(0, Qt.DescendingOrder)  # most serious devices first
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setStretchLastSection(True)
        self.detail.show_row(None)

    def _selection_changed(self, *_args) -> None:
        indexes = self.table.selectionModel().selectedRows()
        self.detail.show_row(self.table_model.rows[indexes[0].row()] if indexes else None)

    def _tab_changed(self, _index: int) -> None:
        if self.tabs.currentWidget() is self.sysinfo:
            self.sysinfo.ensure_loaded()  # queried on first view only, so start-up stays fast

    # ---- language ----

    def _language_changed(self) -> None:
        lang = self.language_combo.currentData()
        i18n.set_language(lang)
        Settings.update(language=lang)
        if self.report:
            self.report = self.service.reassess(self.report, lang)  # regenerate finding texts, no new scan
            self._refresh_rows()
        self._retranslate()

    # ---- theme ----

    def _theme_changed(self) -> None:
        theme = self.theme_combo.currentData()
        apply_theme(theme)
        Settings.update(theme=theme)

    # ---- updates ----

    def _update_button_text(self) -> None:
        key = {
            "checking": "ui.update.checking",
            "installing": "ui.update.installing",
        }.get(self._update_state, "ui.update.button")
        self.update_button.setText(i18n.t(key))

    def _auto_updates_toggled(self, checked: bool) -> None:
        Settings.update(auto_check_updates=bool(checked))

    def check_for_updates(self, silent: bool = False) -> None:
        if self._closing or self._update_task is not None:
            return
        self._update_silent = silent
        self._update_state = "checking"
        self.update_button.setEnabled(False)
        self._update_button_text()
        self._update_task = BackgroundTask(self.app_updater.check)
        self._update_task.signals.done.connect(self._update_check_done)
        self._update_task.signals.failed.connect(self._update_check_failed)
        QThreadPool.globalInstance().start(self._update_task)

    def _finish_update_task(self) -> None:
        self._update_task = None
        self._update_state = "idle"
        self.update_button.setEnabled(True)
        self._update_button_text()

    def _default_confirm_update(self, info: UpdateInfo) -> bool:
        t = i18n.t
        lines = [t("ui.update.prompt", current=info.current_version, latest=info.latest_version)]
        if info.mode == "git" and info.commits_behind:
            lines.append("")
            lines.append(t("ui.update.commits", n=info.commits_behind))
            if info.dirty:
                lines.append(t("ui.update.dirty_warning"))
        if info.summary:
            lines.append("")
            lines.append(info.summary)
        box = QMessageBox(self)
        box.setWindowTitle(t("ui.update.title"))
        box.setIcon(QMessageBox.Question)
        box.setText("\n".join(lines))
        yes_btn = box.addButton(t("ui.update.now"), QMessageBox.AcceptRole)
        box.addButton(t("ui.update.later"), QMessageBox.RejectRole)
        box.setDefaultButton(yes_btn)
        box.exec()
        return box.clickedButton() is yes_btn

    def _update_check_done(self, info: UpdateInfo) -> None:
        if self._closing:
            return
        silent = self._update_silent
        self._finish_update_task()
        if not info.available:
            if not silent:
                self._show_status("ui.update.up_to_date", version=info.current_version)
            return
        if self._confirm_update(info):
            self._start_update_apply(info)
        else:
            self._show_status("ui.update.available_status", latest=info.latest_version)

    def _update_check_failed(self, message: str) -> None:
        if self._closing:
            return
        silent = self._update_silent
        self._finish_update_task()
        if not silent:
            self._show_status("ui.update.check_error", error=message)

    def _start_update_apply(self, info: UpdateInfo) -> None:
        self._pending_update = info
        self._update_state = "installing"
        self.update_button.setEnabled(False)
        self._update_button_text()
        self._update_task = BackgroundTask(lambda: self.app_updater.apply(info, relaunch_gui=True))
        self._update_task.signals.done.connect(self._update_apply_done)
        self._update_task.signals.failed.connect(self._update_apply_failed)
        QThreadPool.globalInstance().start(self._update_task)

    def _update_apply_done(self, result: UpdateResult) -> None:
        if self._closing:
            return
        info = self._pending_update
        self._pending_update = None
        self._finish_update_task()
        latest = info.latest_version if info else ""
        self._show_status("ui.update.applied", latest=latest)
        if result.applied and (result.exit_to_finish or result.restart_required):
            self._restart_handler(result)

    def _update_apply_failed(self, message: str) -> None:
        if self._closing:
            return
        self._pending_update = None
        self._finish_update_task()
        self._show_status("ui.update.error", error=message)

    def _default_restart(self, result: UpdateResult) -> None:
        if not result.exit_to_finish and result.restart_required and not getattr(sys, "frozen", False):
            subprocess.Popen([sys.executable, "-m", "fakehw", "gui"], close_fds=True)
        app = QApplication.instance()
        if app is not None:
            app.quit()

    # ---- export ----

    def _default_chooser(self) -> str:
        path, selected = QFileDialog.getSaveFileName(
            self, i18n.t("ui.export.title"), "fakehw-report", i18n.t("ui.export.filter"))
        return resolve_export_path(path, selected)

    def export_report(self) -> None:
        if not self.report:
            return
        path = self._choose_export_path()
        if not path:
            return
        try:
            if str(path).lower().endswith(".md"):
                export_markdown(self.report, path, i18n.get_language())
            else:
                export_json(self.report, path)
        except OSError as e:
            self._show_status("ui.export.error", error=str(e))
            return
        self._show_status("ui.export.saved", path=path)
