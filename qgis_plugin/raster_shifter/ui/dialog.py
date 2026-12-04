"""Native Qt5/Qt6 dialog for Raster Shifter inside QGIS."""

import os

from qgis.core import QgsApplication, QgsProject, QgsRasterLayer, QgsTask
from qgis.PyQt.QtCore import Qt, QTimer, QUrl, pyqtSignal
from qgis.PyQt.QtGui import QBrush, QColor, QDesktopServices, QDoubleValidator
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core import APP_NAME, __version__
from ..core.engine import DEFAULT_SUFFIX, ShiftRequest, plan_shift, run_batch
from ..core.inspect import SUPPORTED_EXT, inspect_raster
from ..core.units import DEFAULT_UNIT, UNITS

_UNIT_SHORT = {
    "metre": "m",
    "meter": "m",
    "degree": "°",
    "US survey foot": "ftUS",
    "foot": "ft",
}


def _unit_short(name):
    return _UNIT_SHORT.get(name, name or "?")


def _fmt_num(val, unit=None):
    if not isinstance(val, (int, float)):
        return str(val)
    decimals = 9 if unit == "degree" else 4
    return f"{val:.{decimals}f}"


def _fmt_size(nbytes):
    if not nbytes:
        return ""
    val = float(nbytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return ""


def _layer_file_path(layer):
    """Return local filesystem path for a file-backed GDAL QgsRasterLayer, or None."""
    if not isinstance(layer, QgsRasterLayer) or layer.providerType() != "gdal":
        return None
    src = layer.source().split("|")[0]
    if src and os.path.isfile(src):
        return os.path.normpath(os.path.abspath(src))
    return None


def _loaded_raster_paths():
    """Return list of (layer_name, file_path) for file-backed GDAL rasters in the active project."""
    seen = set()
    items = []
    for layer in QgsProject.instance().mapLayers().values():
        path = _layer_file_path(layer)
        if not path:
            continue
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        items.append((layer.name(), path))
    return items


def _folder_rasters(folder):
    return [
        os.path.normpath(os.path.join(folder, f))
        for f in sorted(os.listdir(folder))
        if f.lower().endswith(SUPPORTED_EXT) and "_shifted" not in f.lower()
    ]


class _LayerPickerDialog(QDialog):
    """Simple multi-select dialog to pick file-backed GDAL raster layers from QGIS."""

    def __init__(self, layers, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Add Loaded QGIS Raster Layers")
        self.resize(520, 340)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Select file-backed GDAL raster layers to add:"))

        self.list_widget = QListWidget()
        for name, path in layers:
            item = QListWidgetItem(f"{name}   ({os.path.basename(path)})")
            item.setToolTip(path)
            item.setData(Qt.ItemDataRole.UserRole, path)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            self.list_widget.addItem(item)
        layout.addWidget(self.list_widget)

        sel_row = QHBoxLayout()
        btn_all = QPushButton("Select all")
        btn_none = QPushButton("Select none")
        btn_all.clicked.connect(lambda: self._set_all(Qt.CheckState.Checked))
        btn_none.clicked.connect(lambda: self._set_all(Qt.CheckState.Unchecked))
        sel_row.addWidget(btn_all)
        sel_row.addWidget(btn_none)
        sel_row.addStretch()
        layout.addLayout(sel_row)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _set_all(self, state):
        for i in range(self.list_widget.count()):
            self.list_widget.item(i).setCheckState(state)

    def selected_paths(self):
        out = []
        for i in range(self.list_widget.count()):
            item = self.list_widget.item(i)
            if item.checkState() == Qt.CheckState.Checked:
                out.append(item.data(Qt.ItemDataRole.UserRole))
        return out


class ShiftBatchTask(QgsTask):
    """Background QgsTask executing a Raster Shifter batch without blocking QGIS."""

    statusMessage = pyqtSignal(str)
    batchFinished = pyqtSignal(bool, object, object, str)

    def __init__(self, paths, req, out_dir, suffix, overwrite, write_log):
        super().__init__(f"{APP_NAME} ({len(paths)} raster(s))", QgsTask.Flag.CanCancel)
        self.paths = list(paths)
        self.req = req
        self.out_dir = out_dir
        self.suffix = suffix
        self.overwrite = overwrite
        self.write_log = write_log
        self.results = []
        self.log_path = None
        self.error_msg = ""

    def run(self):
        def _progress(i, n, frac, msg):
            total = max(1, n)
            pct = max(0.0, min(100.0, ((i + frac) / total) * 100.0))
            self.setProgress(pct)
            self.statusMessage.emit(f"[{i + 1}/{total}] {msg}")

        try:
            self.results, self.log_path = run_batch(
                self.paths,
                self.req,
                out_dir=self.out_dir,
                suffix=self.suffix,
                overwrite=self.overwrite,
                progress=_progress,
                write_log=self.write_log,
                cancel_check=self.isCanceled,
            )
            self.setProgress(100.0)
            return True
        except Exception as exc:
            self.error_msg = str(exc)
            return False

    def finished(self, result):
        self.batchFinished.emit(bool(result), self.results, self.log_path, self.error_msg)


class RasterShifterDialog(QDialog):
    """Interactive batch dialog for shifting rasters in X/Y (lossless) and Z."""

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.setWindowTitle(f"{APP_NAME} v{__version__}")
        from ..plugin import plugin_icon
        self.setWindowIcon(plugin_icon())
        self.resize(1120, 720)
        self.setMinimumSize(860, 560)

        self._files = []       # ordered list of normalized paths
        self._infos = {}       # path -> {"ok": True, "info": ...} | {"ok": False, "error": ...}
        self._plans = []       # latest plan_shift() outputs
        self._out_dir = None
        self._last_output = None
        self._task = None

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(250)
        self._preview_timer.timeout.connect(self._refresh_preview)

        self._build_ui()
        self._wire_signals()

    # ------------------------------------------------------------------ UI setup

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setSpacing(8)

        # Header
        subtitle = QLabel(
            "Reposition rasters horizontally (losslessly for GeoTIFF & COG) or add a constant vertical offset (dZ) to single-band DEMs."
        )
        subtitle.setStyleSheet("color: palette(placeholderText);")
        root.addWidget(subtitle)

        # Top area: Left = Files, Right = Shift & Output settings
        top_splitter = QSplitter(Qt.Orientation.Horizontal)

        # --- Files group
        files_box = QGroupBox("Input Rasters")
        files_layout = QVBoxLayout(files_box)

        btn_row = QHBoxLayout()
        self.btn_add_layers = QPushButton("Add from QGIS…")
        self.btn_add_files = QPushButton("Add files…")
        self.btn_add_folder = QPushButton("Add folder…")
        self.btn_remove = QPushButton("Remove")
        self.btn_clear = QPushButton("Clear")
        self.btn_remove.setEnabled(False)
        self.btn_clear.setEnabled(False)
        for b in (self.btn_add_layers, self.btn_add_files, self.btn_add_folder, self.btn_remove, self.btn_clear):
            btn_row.addWidget(b)
        btn_row.addStretch()
        files_layout.addLayout(btn_row)

        self.file_table = QTableWidget(0, 5)
        self.file_table.setHorizontalHeaderLabels(["File", "CRS", "Size / Type", "Mode", "Status"])
        self.file_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.file_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.file_table.verticalHeader().setVisible(False)
        fh = self.file_table.horizontalHeader()
        fh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        fh.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        fh.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        fh.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        fh.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        files_layout.addWidget(self.file_table)

        top_splitter.addWidget(files_box)

        # --- Settings group
        settings_widget = QWidget()
        settings_layout = QVBoxLayout(settings_widget)
        settings_layout.setContentsMargins(0, 0, 0, 0)

        shift_box = QGroupBox("Shift Parameters")
        shift_form = QFormLayout(shift_box)

        num_val = QDoubleValidator(-1e12, 1e12, 9, self)
        num_val.setNotation(QDoubleValidator.Notation.StandardNotation)

        self.edit_dx = QLineEdit()
        self.edit_dx.setPlaceholderText("0  (east +)")
        self.edit_dx.setValidator(num_val)

        self.edit_dy = QLineEdit()
        self.edit_dy.setPlaceholderText("0  (north +)")
        self.edit_dy.setValidator(num_val)

        self.combo_unit = QComboBox()
        for uid, (label, _) in UNITS.items():
            self.combo_unit.addItem(f"{label} ({uid})", uid)
        default_idx = self.combo_unit.findData(DEFAULT_UNIT)
        if default_idx >= 0:
            self.combo_unit.setCurrentIndex(default_idx)

        self.edit_dz = QLineEdit()
        self.edit_dz.setPlaceholderText("0  (added as-is to valid pixels)")
        self.edit_dz.setValidator(num_val)

        shift_form.addRow("dX (east +):", self.edit_dx)
        shift_form.addRow("dY (north +):", self.edit_dy)
        shift_form.addRow("X/Y Unit:", self.combo_unit)
        shift_form.addRow("dZ (DEM values):", self.edit_dz)

        unit_hint = QLabel("X/Y is converted automatically to each raster's CRS units (metres, feet, or degrees).")
        unit_hint.setWordWrap(True)
        unit_hint.setStyleSheet("color: palette(placeholderText); font-size: 11px;")
        shift_form.addRow(unit_hint)

        settings_layout.addWidget(shift_box)

        out_box = QGroupBox("Output")
        out_form = QFormLayout(out_box)

        out_row = QHBoxLayout()
        self.lbl_out_dir = QLabel("Same folder as each input")
        self.lbl_out_dir.setStyleSheet("color: palette(placeholderText);")
        self.btn_out_pick = QPushButton("Choose…")
        self.btn_out_reset = QPushButton("Reset")
        self.btn_out_reset.setVisible(False)
        out_row.addWidget(self.lbl_out_dir, 1)
        out_row.addWidget(self.btn_out_pick)
        out_row.addWidget(self.btn_out_reset)
        out_form.addRow("Folder:", out_row)

        self.edit_suffix = QLineEdit(DEFAULT_SUFFIX)
        out_form.addRow("Name suffix:", self.edit_suffix)

        self.chk_overwrite = QCheckBox("Overwrite existing outputs")
        self.chk_add_to_map = QCheckBox("Add shifted rasters to QGIS map")
        self.chk_add_to_map.setChecked(True)
        self.chk_write_log = QCheckBox("Write JSON run log in output folder")
        self.chk_write_log.setChecked(True)
        out_form.addRow(self.chk_overwrite)
        out_form.addRow(self.chk_add_to_map)
        out_form.addRow(self.chk_write_log)

        settings_layout.addWidget(out_box)
        settings_layout.addStretch()

        top_splitter.addWidget(settings_widget)
        top_splitter.setStretchFactor(0, 3)
        top_splitter.setStretchFactor(1, 2)

        # Bottom area: Preview / Results table
        pv_box = QGroupBox("Preview")
        self.pv_box = pv_box
        pv_layout = QVBoxLayout(pv_box)

        pv_header = QHBoxLayout()
        self.lbl_pv_hint = QLabel("Add rasters and enter a non-zero shift to preview new coordinates.")
        self.lbl_pv_hint.setStyleSheet("color: palette(placeholderText);")
        self.btn_open_out = QPushButton("Open output folder")
        self.btn_open_out.setVisible(False)
        pv_header.addWidget(self.lbl_pv_hint, 1)
        pv_header.addWidget(self.btn_open_out)
        pv_layout.addLayout(pv_header)

        self.preview_table = QTableWidget(0, 6)
        self.preview_table.setHorizontalHeaderLabels(
            ["File → Output", "Upper-Left Corner (old → new)", "dX / dY (CRS)", "dZ", "Method", "Notes / Warnings"]
        )
        self.preview_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.preview_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.preview_table.verticalHeader().setVisible(False)
        self.preview_table.setWordWrap(True)
        ph = self.preview_table.horizontalHeader()
        ph.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        ph.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        ph.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        ph.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        ph.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        ph.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        pv_layout.addWidget(self.preview_table)

        main_splitter = QSplitter(Qt.Orientation.Vertical)
        main_splitter.addWidget(top_splitter)
        main_splitter.addWidget(pv_box)
        main_splitter.setStretchFactor(0, 3)
        main_splitter.setStretchFactor(1, 2)
        root.addWidget(main_splitter, 1)

        # Footer: Progress + Run / Cancel / Close
        footer = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setVisible(False)
        self.lbl_status = QLabel("")
        self.lbl_status.setStyleSheet("color: palette(placeholderText);")

        self.btn_run = QPushButton("Shift rasters")
        self.btn_run.setEnabled(False)
        self.btn_run.setMinimumWidth(140)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setVisible(False)
        self.btn_close = QPushButton("Close")

        footer.addWidget(self.progress_bar, 1)
        footer.addWidget(self.lbl_status, 2)
        footer.addStretch()
        footer.addWidget(self.btn_cancel)
        footer.addWidget(self.btn_run)
        footer.addWidget(self.btn_close)
        root.addLayout(footer)

    def _wire_signals(self):
        self.btn_add_layers.clicked.connect(self._on_add_layers)
        self.btn_add_files.clicked.connect(self._on_add_files)
        self.btn_add_folder.clicked.connect(self._on_add_folder)
        self.btn_remove.clicked.connect(self._on_remove_selected)
        self.btn_clear.clicked.connect(self._on_clear)
        self.file_table.itemSelectionChanged.connect(self._update_file_buttons)

        self.btn_out_pick.clicked.connect(self._on_pick_out_dir)
        self.btn_out_reset.clicked.connect(self._on_reset_out_dir)
        self.btn_open_out.clicked.connect(self._on_open_out_dir)

        for edit in (self.edit_dx, self.edit_dy, self.edit_dz, self.edit_suffix):
            edit.textChanged.connect(self._schedule_preview)
        self.combo_unit.currentIndexChanged.connect(self._schedule_preview)
        self.chk_overwrite.toggled.connect(self._schedule_preview)

        self.btn_run.clicked.connect(self._on_run)
        self.btn_cancel.clicked.connect(self._on_cancel)
        self.btn_close.clicked.connect(self.close)

    # ------------------------------------------------------------------ Files

    def _add_paths(self, paths):
        existing = {os.path.normcase(p) for p in self._files}
        fresh = []
        for p in paths:
            norm = os.path.normpath(os.path.abspath(p))
            key = os.path.normcase(norm)
            if key not in existing:
                existing.add(key)
                self._files.append(norm)
                fresh.append(norm)
        if not fresh:
            return
        for p in fresh:
            try:
                self._infos[p] = {"ok": True, "info": inspect_raster(p)}
            except Exception as exc:
                self._infos[p] = {"ok": False, "error": str(exc)}
        self._render_files()
        self._schedule_preview()

    def _on_add_layers(self):
        layers = _loaded_raster_paths()
        if not layers:
            QMessageBox.information(
                self,
                APP_NAME,
                "No file-backed GDAL raster layers are currently loaded in the QGIS project.",
            )
            return
        dlg = _LayerPickerDialog(layers, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._add_paths(dlg.selected_paths())

    def _on_add_files(self):
        patterns = " ".join("*" + ext for ext in SUPPORTED_EXT)
        filt = f"Rasters ({patterns});;All files (*.*)"
        paths, _ = QFileDialog.getOpenFileNames(self, "Add rasters", "", filt)
        if paths:
            self._add_paths(paths)

    def _on_add_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose folder of rasters")
        if not folder:
            return
        paths = _folder_rasters(folder)
        if not paths:
            QMessageBox.information(self, APP_NAME, "No supported raster files found in that folder.")
            return
        self._add_paths(paths)

    def _on_remove_selected(self):
        rows = sorted({idx.row() for idx in self.file_table.selectionModel().selectedRows()}, reverse=True)
        for row in rows:
            if 0 <= row < len(self._files):
                p = self._files.pop(row)
                self._infos.pop(p, None)
        self._render_files()
        self._schedule_preview()

    def _on_clear(self):
        self._files.clear()
        self._infos.clear()
        self._plans.clear()
        self._render_files()
        self._refresh_preview()

    def _update_file_buttons(self):
        running = self._task is not None
        has_files = bool(self._files)
        has_sel = bool(self.file_table.selectionModel().selectedRows())
        self.btn_remove.setEnabled(has_sel and not running)
        self.btn_clear.setEnabled(has_files and not running)

    def _render_files(self):
        self.file_table.setRowCount(len(self._files))
        for row, p in enumerate(self._files):
            entry = self._infos.get(p)
            name_item = QTableWidgetItem(os.path.basename(p))
            name_item.setToolTip(p)
            self.file_table.setItem(row, 0, name_item)

            if entry and entry["ok"]:
                info = entry["info"]
                crs_txt = f"{info['crs_name']} ({_unit_short(info['unit_name'])})" if info["crs"] else "No CRS"
                size_parts = [f"{info['width']}×{info['height']}"]
                if info["count"] > 1:
                    size_parts.append(f"{info['count']}b")
                size_parts.append(info["dtype"])
                if info["is_cog"]:
                    size_parts.append("COG")
                if info["size_bytes"]:
                    size_parts.append(_fmt_size(info["size_bytes"]))

                mode_txt = "Lossless XY" if info["patchable"] else "Rewrite"
                mode_item = QTableWidgetItem(mode_txt)
                if info["patchable"]:
                    mode_item.setForeground(QBrush(QColor("#15803d")))
                    mode_item.setToolTip("X/Y shift patches georeferencing bytes only.")
                else:
                    mode_item.setForeground(QBrush(QColor("#b45309")))
                    mode_item.setToolTip(info["patch_reason"])

                self.file_table.setItem(row, 1, QTableWidgetItem(crs_txt))
                self.file_table.setItem(row, 2, QTableWidgetItem(" · ".join(size_parts)))
                self.file_table.setItem(row, 3, mode_item)
                self.file_table.setItem(row, 4, QTableWidgetItem("Ready"))
            else:
                err = entry["error"] if entry else "Unreadable"
                err_item = QTableWidgetItem(err)
                err_item.setForeground(QBrush(QColor("#b91c1c")))
                self.file_table.setItem(row, 1, QTableWidgetItem("–"))
                self.file_table.setItem(row, 2, QTableWidgetItem("–"))
                self.file_table.setItem(row, 3, QTableWidgetItem("–"))
                self.file_table.setItem(row, 4, err_item)

        self._update_file_buttons()

    # ------------------------------------------------------------------ Output

    def _on_pick_out_dir(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose output folder", self._out_dir or "")
        if folder:
            self._out_dir = os.path.normpath(folder)
            self.lbl_out_dir.setText(self._out_dir)
            self.lbl_out_dir.setToolTip(self._out_dir)
            self.lbl_out_dir.setStyleSheet("")
            self.btn_out_reset.setVisible(True)
            self._schedule_preview()

    def _on_reset_out_dir(self):
        self._out_dir = None
        self.lbl_out_dir.setText("Same folder as each input")
        self.lbl_out_dir.setToolTip("")
        self.lbl_out_dir.setStyleSheet("color: palette(placeholderText);")
        self.btn_out_reset.setVisible(False)
        self._schedule_preview()

    def _on_open_out_dir(self):
        target = self._last_output or self._out_dir
        if target and os.path.isfile(target):
            target = os.path.dirname(target)
        if target and os.path.isdir(target):
            QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    # ------------------------------------------------------------------ Preview

    def _parse_float(self, widget):
        txt = widget.text().strip()
        if not txt:
            return 0.0
        return float(txt)

    def _build_request(self):
        dx = self._parse_float(self.edit_dx)
        dy = self._parse_float(self.edit_dy)
        dz = self._parse_float(self.edit_dz)
        unit = self.combo_unit.currentData() or DEFAULT_UNIT
        return ShiftRequest(dx=dx, dy=dy, unit=unit, dz=dz)

    def _schedule_preview(self):
        if self._task is None:
            self._preview_timer.start()

    def _refresh_preview(self):
        if self._task is not None:
            return
        self.pv_box.setTitle("Preview")
        self.btn_open_out.setVisible(False)
        self.preview_table.setRowCount(0)
        self._plans = []

        ready = [p for p in self._files if self._infos.get(p, {}).get("ok")]
        if not ready:
            self.lbl_pv_hint.setText("Add rasters and enter a non-zero shift to preview new coordinates.")
            self._update_run_button()
            return

        try:
            req = self._build_request()
            req.validate()
        except ValueError as exc:
            self.lbl_pv_hint.setText(str(exc))
            self._update_run_button()
            return

        suffix = self.edit_suffix.text() or DEFAULT_SUFFIX
        overwrite = self.chk_overwrite.isChecked()
        open_sources = {os.path.normcase(path) for _, path in _loaded_raster_paths()}

        plans = []
        for p in ready:
            try:
                plan = plan_shift(p, req, out_dir=self._out_dir, suffix=suffix, overwrite=overwrite)
                # Guard against Windows GDAL file locking when overwriting an open QGIS layer
                if overwrite and os.path.normcase(os.path.abspath(plan["output"])) in open_sources:
                    plan["errors"].append(
                        "Output file is currently loaded in QGIS; remove that layer or change suffix before overwriting."
                    )
                    plan["ok"] = False
                plans.append(plan)
            except Exception as exc:
                plans.append(
                    {
                        "ok": False,
                        "input": {"path": p, "name": os.path.basename(p)},
                        "errors": [str(exc)],
                        "warnings": [],
                    }
                )

        self._plans = plans
        self.preview_table.setRowCount(len(plans))
        for row, plan in enumerate(plans):
            info = plan.get("input", {})
            unit = info.get("unit_name")
            out_name = os.path.basename(plan.get("output", "")) if plan.get("output") else ""
            file_cell = f"{info.get('name', '')}\n→ {out_name}" if out_name else info.get("name", "")
            self.preview_table.setItem(row, 0, QTableWidgetItem(file_cell))

            if info.get("corners") and plan.get("new_corners"):
                ox, oy = info["corners"][0]
                nx, ny = plan["new_corners"][0]
                ul_txt = f"{_fmt_num(ox, unit)}, {_fmt_num(oy, unit)}\n→ {_fmt_num(nx, unit)}, {_fmt_num(ny, unit)}"
                dxy_txt = (
                    f"dX {_fmt_num(plan['dx_crs'], unit)} {_unit_short(unit)}\n"
                    f"dY {_fmt_num(plan['dy_crs'], unit)} {_unit_short(unit)}"
                )
                dz_txt = _fmt_num(plan["dz"]) if plan.get("dz") else "–"
                if plan.get("out_dtype") and plan["out_dtype"] != info.get("dtype"):
                    dz_txt += f"\n({info['dtype']}→{plan['out_dtype']})"
                method_txt = "lossless" if plan.get("method") == "patch" else "rewrite"
                m_item = QTableWidgetItem(method_txt)
                m_item.setForeground(
                    QBrush(QColor("#15803d") if plan.get("method") == "patch" else QColor("#b45309"))
                )
                self.preview_table.setItem(row, 1, QTableWidgetItem(ul_txt))
                self.preview_table.setItem(row, 2, QTableWidgetItem(dxy_txt))
                self.preview_table.setItem(row, 3, QTableWidgetItem(dz_txt))
                self.preview_table.setItem(row, 4, m_item)
            else:
                for c in range(1, 5):
                    self.preview_table.setItem(row, c, QTableWidgetItem("–"))

            msgs = [f"ERROR: {e}" for e in plan.get("errors", [])] + [
                f"WARN: {w}" for w in plan.get("warnings", [])
            ]
            msg_item = QTableWidgetItem("\n".join(msgs) if msgs else "OK")
            if plan.get("errors"):
                msg_item.setForeground(QBrush(QColor("#b91c1c")))
            elif plan.get("warnings"):
                msg_item.setForeground(QBrush(QColor("#b45309")))
            else:
                msg_item.setForeground(QBrush(QColor("#15803d")))
            self.preview_table.setItem(row, 5, msg_item)

        self.preview_table.resizeRowsToContents()
        ok_count = sum(1 for pl in plans if pl.get("ok"))
        self.lbl_pv_hint.setText(f"{ok_count} of {len(plans)} raster(s) ready to shift.")
        self._update_run_button()

    def _update_run_button(self):
        running = self._task is not None
        ok_count = sum(1 for pl in self._plans if pl.get("ok"))
        self.btn_run.setEnabled((not running) and ok_count > 0)
        if running:
            self.btn_run.setText("Working…")
        elif ok_count:
            self.btn_run.setText(f"Shift {ok_count} raster{'s' if ok_count != 1 else ''}")
        else:
            self.btn_run.setText("Shift rasters")

    # ------------------------------------------------------------------ Execution

    def _set_controls_enabled(self, enabled):
        for w in (
            self.btn_add_layers,
            self.btn_add_files,
            self.btn_add_folder,
            self.edit_dx,
            self.edit_dy,
            self.combo_unit,
            self.edit_dz,
            self.btn_out_pick,
            self.btn_out_reset,
            self.edit_suffix,
            self.chk_overwrite,
            self.chk_add_to_map,
            self.chk_write_log,
        ):
            w.setEnabled(enabled)
        self._update_file_buttons()
        self._update_run_button()

    def _on_run(self):
        valid_paths = [pl["input"]["path"] for pl in self._plans if pl.get("ok")]
        if not valid_paths:
            return
        try:
            req = self._build_request()
            req.validate()
        except ValueError as exc:
            QMessageBox.warning(self, APP_NAME, str(exc))
            return

        suffix = self.edit_suffix.text() or DEFAULT_SUFFIX
        overwrite = self.chk_overwrite.isChecked()
        write_log = self.chk_write_log.isChecked()

        self._task = ShiftBatchTask(valid_paths, req, self._out_dir, suffix, overwrite, write_log)
        self._task.progressChanged.connect(lambda p: self.progress_bar.setValue(int(p)))
        self._task.statusMessage.connect(self.lbl_status.setText)
        self._task.batchFinished.connect(self._on_batch_finished)

        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(True)
        self.btn_cancel.setVisible(True)
        self.btn_cancel.setEnabled(True)
        self.lbl_status.setText("Starting…")
        self._set_controls_enabled(False)

        QgsApplication.taskManager().addTask(self._task)

    def _on_cancel(self):
        if self._task is not None:
            self._task.cancel()
            self.btn_cancel.setEnabled(False)
            self.lbl_status.setText("Cancelling…")

    def _on_batch_finished(self, ok, results, log_path, error_msg):
        self._task = None
        self.btn_cancel.setVisible(False)
        self._set_controls_enabled(True)

        if not ok and error_msg:
            self.lbl_status.setText("Error")
            QMessageBox.critical(self, APP_NAME, f"Batch failed:\n{error_msg}")
            return

        results = results or []
        self.pv_box.setTitle("Results")
        self.preview_table.setRowCount(len(results))
        done_outputs = []

        for row, r in enumerate(results):
            in_name = os.path.basename(r.get("input", ""))
            status = r.get("status", "failed")
            if status == "done":
                out_path = r["output"]
                done_outputs.append(out_path)
                self._last_output = out_path
                self.preview_table.setItem(row, 0, QTableWidgetItem(f"{in_name}\n→ {os.path.basename(out_path)}"))
                self.preview_table.setItem(row, 1, QTableWidgetItem("Done"))
                self.preview_table.setItem(
                    row, 2, QTableWidgetItem(f"dX {r['dx_crs']:.6g}, dY {r['dy_crs']:.6g}")
                )
                self.preview_table.setItem(row, 3, QTableWidgetItem(str(r.get("dz") or "–")))
                m_txt = "lossless" if r.get("method") == "patch" else "rewritten"
                m_item = QTableWidgetItem(m_txt)
                m_item.setForeground(QBrush(QColor("#15803d")))
                self.preview_table.setItem(row, 4, m_item)

                notes = list(r.get("warnings", []))
                for key in ("promoted", "nodata_collisions"):
                    if r.get(key):
                        notes.append(r[key])
                note_item = QTableWidgetItem("\n".join(notes) if notes else "OK")
                if notes:
                    note_item.setForeground(QBrush(QColor("#b45309")))
                self.preview_table.setItem(row, 5, note_item)
            else:
                self.preview_table.setItem(row, 0, QTableWidgetItem(in_name))
                for c in (1, 2, 3):
                    self.preview_table.setItem(row, c, QTableWidgetItem("–"))
                st_item = QTableWidgetItem(status)
                st_item.setForeground(QBrush(QColor("#b91c1c")))
                self.preview_table.setItem(row, 4, st_item)
                err_item = QTableWidgetItem("; ".join(r.get("errors", [])))
                err_item.setForeground(QBrush(QColor("#b91c1c")))
                self.preview_table.setItem(row, 5, err_item)

        self.preview_table.resizeRowsToContents()
        done_count = len(done_outputs)
        summary = f"{done_count} of {len(results)} done"
        if log_path:
            summary += f"  ·  Log: {log_path}"
        self.lbl_pv_hint.setText(summary)
        self.lbl_status.setText(f"{done_count}/{len(results)} completed")
        self.btn_open_out.setVisible(bool(self._last_output))

        if self.chk_add_to_map.isChecked() and self.iface is not None:
            for out_path in done_outputs:
                layer_name = os.path.splitext(os.path.basename(out_path))[0]
                self.iface.addRasterLayer(out_path, layer_name)

    def closeEvent(self, event):
        if self._task is not None:
            reply = QMessageBox.question(
                self,
                APP_NAME,
                "A raster shift job is currently running. Cancel it and close?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._task.cancel()
        super().closeEvent(event)
