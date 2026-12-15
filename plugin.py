# SPDX-License-Identifier: GPL-2.0-or-later
"""QGIS UI and result layers for AddressX."""
from pathlib import Path
import re

from qgis.PyQt.QtCore import QEvent, QSettings, QTimer, Qt, QVariant
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import (
    QAction, QAbstractItemView, QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QWidget,
)
from qgis.core import (
    QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsFeature, QgsField, QgsGeometry, QgsMapLayerProxyModel,
    QgsCsException, QgsPointXY, QgsProject, QgsTask, QgsVariantUtils, QgsVectorLayer, QgsWkbTypes,
)
from qgis.gui import QgsFieldComboBox, QgsMapLayerComboBox, QgsProjectionSelectionWidget

from .api import (
    ACTIVITY, BATCH_METHODS, BATCH_STATUS, DETAIL_METHODS, NEAREST, SUGGEST,
    AddressXError, Client, SERVERS, coordinates, geocode_batch, reverse_geocode_layer,
)


OUTPUT_FIELDS = (
    "source_fid", "query", "status", "datamapid", "dcode", "address_print", "address_short",
    "settlement_code", "settlement_name", "DM_EKATTE", "DM_POSTCODE", "DM_QUARTER",
    "DM_QUARTER_ID", "DM_STREET", "DM_STREET_ID", "DM_NUMBER", "DM_BLOCK", "DM_ENTRANCE",
    "actual_code", "address_hint", "accuracy_level", "accuracy_m", "candidate_no", "candidate_count", "x", "y", "distance", "direction",
)
REVERSE_INPUT_FIELDS = ("input_x", "input_y", "coordinate_source")
FIELD_TYPES = {
    "input_x": QVariant.Double, "input_y": QVariant.Double,
    "actual_code": QVariant.Int, "accuracy_level": QVariant.Int, "accuracy_m": QVariant.Double,
    "distance": QVariant.Double, "candidate_no": QVariant.Int, "candidate_count": QVariant.Int, "x": QVariant.Double, "y": QVariant.Double,
}


def result_layer(name, additional_fields=()):
    layer = QgsVectorLayer("Point?crs=EPSG:4326", name, "memory")
    if not layer.isValid() or not layer.dataProvider().addAttributes([
        QgsField(field, FIELD_TYPES.get(field, QVariant.String)) for field in OUTPUT_FIELDS + additional_fields
    ]):
        raise AddressXError("Не може да се създаде резултатният слой.")
    layer.updateFields()
    return layer


def write_results(layer, rows):
    features = []
    field_names = layer.fields().names()
    for fid, query, status, data in rows:
        record = dict(data, source_fid=fid, query=query, status=status,
                      candidate_no=data.get("number"), candidate_count=data.get("count"))
        xy = coordinates(data)
        record["x"], record["y"] = xy if xy else (None, None)
        feature = QgsFeature(layer.fields())
        values = []
        for field in field_names:
            value = record.get(field)
            if value is not None:
                try:
                    kind = FIELD_TYPES.get(field)
                    value = int(value) if kind == QVariant.Int else float(value) if kind == QVariant.Double else str(value)
                except (TypeError, ValueError, OverflowError):
                    value = None
            values.append(value)
        feature.setAttributes(values)
        if xy:
            feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(*xy)))
        features.append(feature)
    if features and not layer.dataProvider().addFeatures(features)[0]:
        raise AddressXError("Резултатите не могат да се запишат в слоя.")
    layer.updateExtents()
    layer.triggerRepaint()


def as_wgs84(point, transform):
    if transform is None:
        return None
    try:
        transformed = transform.transform(point)
    except QgsCsException:
        return None
    return coordinates({"x": transformed.x(), "y": transformed.y()})


def feature_coordinates(feature, geometry_transform, x_field, y_field, fields_transform):
    geometry = feature.geometry()
    if geometry_transform is not None and not geometry.isEmpty() and geometry.type() == QgsWkbTypes.PointGeometry:
        points = geometry.asMultiPoint() if geometry.isMultipart() else [geometry.asPoint()]
        if len(points) == 1:
            xy = as_wgs84(points[0], geometry_transform)
            if xy is not None:
                return xy, "geometry"
    if fields_transform is not None:
        try:
            values = feature[x_field], feature[y_field]
            if any(QgsVariantUtils.isNull(value) or isinstance(value, bool) for value in values):
                return None, ""
            x, y = (float(str(value).strip().replace(",", ".")) for value in values)
            xy = as_wgs84(QgsPointXY(x, y), fields_transform)
            if xy is not None:
                return xy, "fields"
        except (TypeError, ValueError, OverflowError):
            pass
    return None, ""


class AddressXPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.dialog = None
        self.action = None

    def initGui(self):
        icon = QIcon(str(Path(__file__).with_name("icon.svg")))
        self.action = QAction(icon, "AddressX – адреси", self.iface.mainWindow())
        self.action.triggered.connect(self.open_dialog)
        self.iface.addPluginToMenu("AddressX", self.action)
        self.iface.addToolBarIcon(self.action)

    def open_dialog(self):
        if self.dialog is None:
            self.dialog = AddressDialog(self.iface)
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    def unload(self):
        if self.action is not None:
            self.iface.removePluginMenu("AddressX", self.action)
            self.iface.removeToolBarIcon(self.action)
            self.action.deleteLater()
        if self.dialog is not None:
            self.dialog.dispose()
            self.dialog = None


class AddressDialog(QDialog):
    def __init__(self, iface):
        super().__init__(iface.mainWindow())
        self.iface = iface
        self.task = None
        self.client = None
        self.closed = False
        self.pending_search = False
        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(500)
        self.search_timer.timeout.connect(self.search)
        self.single_layer_id = None
        self.record = None
        self.last_query = ""
        self.setWindowTitle("AddressX за QGIS")
        self.resize(690, 500)
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        self.connection_button = QPushButton("Връзка с AddressX")
        self.connection_button.setCheckable(True)
        self.connection_button.setChecked(True)
        header.addWidget(self.connection_button)
        header.addStretch()
        self.mode_button = QPushButton()
        self.mode_button.setCheckable(True)
        header.addWidget(self.mode_button)
        layout.addLayout(header)
        self.connection_panel = QWidget()
        connection = QFormLayout(self.connection_panel)
        connection.setContentsMargins(0, 0, 0, 0)
        self.server = QComboBox()
        self.server.addItems(SERVERS)
        self.server.setCurrentText(str(QSettings().value("AddressX/server", SERVERS[0])))
        self.user = QLineEdit()
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        connection.addRow("Сървър", self.server)
        connection.addRow("Потребител", self.user)
        connection.addRow("Парола", self.password)
        layout.addWidget(self.connection_panel)
        self.connection_button.toggled.connect(self.connection_panel.setVisible)
        self.tabs = QTabWidget()
        self.tabs.addTab(self.single_tab(), "Търсене на адрес")
        self.tabs.addTab(self.batch_tab(), "Пакетно геокодиране")
        self.tabs.addTab(self.reverse_tab(), "Обратно геокодиране")
        self.tabs.addTab(self.reverse_layer_tab(), "Обратно от слой")
        self.tabs.addTab(self.credits_tab(), "Кредити")
        layout.addWidget(self.tabs)
        self.advanced = QSettings().value("AddressX/advanced_mode", False, type=bool)
        self.mode_button.setChecked(self.advanced)
        self.mode_button.toggled.connect(self.set_mode)
        self.show_mode()
        self.status = QLabel("Въведете данните за достъп до AddressX.")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        layout.addWidget(self.status)
        footer = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.hide()
        self.cancel = QPushButton("Прекрати")
        self.cancel.setEnabled(False)
        self.cancel.clicked.connect(self.cancel_task)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        footer.addWidget(self.progress, 1)
        footer.addWidget(self.cancel)
        layout.addLayout(footer)
        self.server.currentIndexChanged.connect(self.reset_access)
        self.user.textChanged.connect(self.reset_access)
        self.password.textChanged.connect(self.reset_access)

    def set_mode(self, advanced):
        self.advanced = advanced
        QSettings().setValue("AddressX/advanced_mode", advanced)
        self.show_mode()
        if not advanced and self.query.isEnabled():
            self.query.setFocus()

    def show_mode(self):
        if not self.advanced:
            self.tabs.setTabEnabled(0, True)
            self.tabs.setCurrentIndex(0)
        for index in range(1, self.tabs.count()):
            self.tabs.setTabVisible(index, self.advanced)
        self.tabs.tabBar().setVisible(self.advanced)
        self.mode_button.setText("Само търсене на адрес" if self.advanced else "Разширени инструменти")
        self.update_access()

    def single_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        form = QFormLayout()
        self.query = QLineEdit()
        self.query.setPlaceholderText("София, жк Младост 1, бл. 79, вх. А")
        self.query.installEventFilter(self)
        self.query.textEdited.connect(self.schedule_search)
        self.query.returnPressed.connect(self.submit_query)
        self.settlement = QLineEdit()
        self.settlement.setPlaceholderText("по избор, напр. 68134")
        self.settlement.setMaxLength(5)
        self.actual = QCheckBox("Само актуални адреси")
        self.actual.setChecked(True)
        self.actual.toggled.connect(self.schedule_search)
        self.settlement.textEdited.connect(self.schedule_search)
        form.addRow("Адрес", self.query)
        layout.addLayout(form)
        self.suggestions = QListWidget()
        self.suggestions.itemSelectionChanged.connect(self.select_suggestion)
        self.suggestions.itemClicked.connect(self.apply_suggestion)
        self.suggestions.itemActivated.connect(self.apply_suggestion)
        layout.addWidget(self.suggestions, 1)
        self.details = QLabel()
        self.details.setTextFormat(Qt.PlainText)
        self.details.setWordWrap(True)
        layout.addWidget(self.details)
        self.add = QPushButton("Добави точка в картата")
        self.add.clicked.connect(self.add_point)
        self.add.setEnabled(False)
        layout.addWidget(self.add)
        self.options_button = QPushButton("Още опции")
        self.options_button.setCheckable(True)
        layout.addWidget(self.options_button, 0, Qt.AlignLeft)
        self.options_panel = QWidget()
        options = QFormLayout(self.options_panel)
        options.setContentsMargins(0, 0, 0, 0)
        options.addRow("ЕКАТТЕ", self.settlement)
        options.addRow("", self.actual)
        self.search_button = QPushButton("Покажи предложения")
        self.search_button.clicked.connect(self.search)
        options.addRow("", self.search_button)
        lookup = QHBoxLayout()
        self.address_id = QLineEdit()
        self.address_id.setPlaceholderText("DataMap ID")
        self.address_id.returnPressed.connect(self.lookup)
        self.address_id.textChanged.connect(self.reset_detail)
        lookup.addWidget(self.address_id, 1)
        self.lookup_button = QPushButton("Извлечи адрес и координати")
        self.lookup_button.clicked.connect(self.lookup)
        lookup.addWidget(self.lookup_button)
        options.addRow(lookup)
        layout.addWidget(self.options_panel)
        self.options_panel.hide()
        self.options_button.toggled.connect(self.options_panel.setVisible)
        return tab

    def batch_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        form = QFormLayout()
        self.input_layer = QgsMapLayerComboBox()
        self.input_layer.setFilters(QgsMapLayerProxyModel.VectorLayer)
        self.input_layer.setAllowEmptyLayer(True)
        self.column = QgsFieldComboBox()
        self.input_layer.layerChanged.connect(self.column.setLayer)
        self.column.setLayer(self.input_layer.currentLayer())
        self.only_selected = QCheckBox("Само избраните обекти")
        form.addRow("Входен слой или таблица", self.input_layer)
        form.addRow("Поле с пълния адрес", self.column)
        form.addRow("", self.only_selected)
        layout.addLayout(form)
        notes = QLabel("За CSV първо го добавете в QGIS като таблица с разделител „;“. "
                       "Резултатът запазва ID на входния обект и отделен ред за всеки намерен кандидат.")
        notes.setWordWrap(True)
        layout.addWidget(notes)
        run = QPushButton("Геокодирай адресите")
        run.clicked.connect(self.batch)
        layout.addWidget(run)
        layout.addStretch()
        return tab

    def reverse_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        form = QFormLayout()
        self.reverse_x = QLineEdit()
        self.reverse_y = QLineEdit()
        self.reverse_x.setPlaceholderText("Напр. 23.3708483")
        self.reverse_y.setPlaceholderText("Напр. 42.650235")
        for field in (self.reverse_x, self.reverse_y):
            field.textChanged.connect(self.reset_reverse)
            field.returnPressed.connect(self.reverse_search)
        form.addRow("X · географска дължина (WGS 84)", self.reverse_x)
        form.addRow("Y · географска ширина (WGS 84)", self.reverse_y)
        layout.addLayout(form)
        buttons = QHBoxLayout()
        use_center = QPushButton("Вземи центъра на картата")
        use_center.clicked.connect(self.reverse_center)
        buttons.addWidget(use_center)
        find = QPushButton("Намери най-близък адрес")
        find.clicked.connect(self.reverse_search)
        buttons.addWidget(find)
        layout.addLayout(buttons)
        self.reverse_details = QLabel()
        self.reverse_details.setTextFormat(Qt.PlainText)
        self.reverse_details.setWordWrap(True)
        layout.addWidget(self.reverse_details)
        self.reverse_add = QPushButton("Добави намерения адрес в картата")
        self.reverse_add.setEnabled(False)
        self.reverse_record = {}
        self.reverse_add.clicked.connect(self.add_reverse_point)
        layout.addWidget(self.reverse_add)
        layout.addStretch()
        return tab

    def reset_reverse(self):
        self.reverse_record = {}
        self.reverse_details.clear()
        self.reverse_add.setEnabled(False)

    def reverse_center(self):
        canvas = self.iface.mapCanvas()
        wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        try:
            transform = QgsCoordinateTransform(canvas.mapSettings().destinationCrs(), wgs84, QgsProject.instance())
            point = transform.transform(canvas.center())
        except Exception:
            self.status.setText("Центърът на картата не може да се преобразува до WGS 84.")
            return
        self.reverse_x.setText(f"{point.x():.8f}")
        self.reverse_y.setText(f"{point.y():.8f}")

    def reverse_search(self):
        xy = coordinates({"x": self.reverse_x.text().strip().replace(",", "."),
                          "y": self.reverse_y.text().strip().replace(",", ".")})
        if xy is None:
            self.status.setText("Въведете X (дължина) от −180 до 180 и Y (ширина) от −90 до 90.")
            return
        self.reset_reverse()

        def apply(data):
            if not data:
                self.status.setText("AddressX не намери адрес за тази точка.")
                return
            self.reverse_record = data
            address = data.get("address_print") or data.get("address_short") or data.get("datamapid") or "Намерен адрес"
            summary = [str(address)]
            point = coordinates(data)
            if point:
                summary.append(f"X {point[0]:.7f}   Y {point[1]:.7f}")
            if data.get("distance") is not None:
                summary.append(f"Разстояние: {data['distance']} м")
            if data.get("accuracy_level") is not None:
                summary.append(f"Ниво на точност: {data['accuracy_level']}")
            self.reverse_details.setText("\n".join(summary))
            self.reverse_add.setEnabled(point is not None)
            self.status.setText("Намерен е най-близкият адрес." if point else "Намереният адрес е без координати.")

        self.start("Обратно геокодиране…", lambda task, client: client.nearest(*xy), apply)

    def add_reverse_point(self):
        self.save_point(self.reverse_record, f"X={self.reverse_x.text()}, Y={self.reverse_y.text()}")

    def reverse_layer_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        form = QFormLayout()
        self.reverse_layer = QgsMapLayerComboBox()
        self.reverse_layer.setFilters(QgsMapLayerProxyModel.VectorLayer)
        self.reverse_layer.setAllowEmptyLayer(True)
        self.reverse_field_x = QgsFieldComboBox()
        self.reverse_field_y = QgsFieldComboBox()
        for field in (self.reverse_field_x, self.reverse_field_y):
            field.setAllowEmptyFieldName(True)
            self.reverse_layer.layerChanged.connect(field.setLayer)
            field.setLayer(self.reverse_layer.currentLayer())
        self.reverse_fields_crs = QgsProjectionSelectionWidget()
        self.reverse_fields_crs.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        self.reverse_layer_selected = QCheckBox("Само избраните обекти")
        form.addRow("Входен слой или таблица", self.reverse_layer)
        form.addRow("Резервно поле X · дължина / изток", self.reverse_field_x)
        form.addRow("Резервно поле Y · ширина / север", self.reverse_field_y)
        form.addRow("Координатна система на X и Y", self.reverse_fields_crs)
        form.addRow("", self.reverse_layer_selected)
        layout.addLayout(form)
        note = QLabel("Първо се използва точковата геометрия. За ред без използваема точка "
                      "можете да зададете две полета X и Y и тяхната координатна система.")
        note.setWordWrap(True)
        layout.addWidget(note)
        run = QPushButton("Намери адресите за слоя")
        run.clicked.connect(self.reverse_layer_search)
        layout.addWidget(run)
        layout.addStretch()
        return tab

    def reverse_layer_search(self):
        layer = self.reverse_layer.currentLayer()
        if layer is None:
            self.status.setText("Изберете входен слой или таблица.")
            return
        x_field = self.reverse_field_x.currentField()
        y_field = self.reverse_field_y.currentField()
        if (x_field or y_field) and (not x_field or not y_field or x_field == y_field):
            self.status.setText("Изберете две различни полета за X и Y.")
            return
        project = QgsProject.instance()
        wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        can_use_geometry = layer.geometryType() == QgsWkbTypes.PointGeometry and layer.crs().isValid()
        geometry_transform = QgsCoordinateTransform(layer.crs(), wgs84, project) if can_use_geometry else None
        fields_transform = None
        if x_field:
            fields_crs = self.reverse_fields_crs.crs()
            if not fields_crs.isValid():
                self.status.setText("Задайте координатната система на полетата X и Y.")
                return
            fields_transform = QgsCoordinateTransform(fields_crs, wgs84, project)
        elif not can_use_geometry:
            self.status.setText("Слоят няма точкова геометрия с валидна координатна система. Изберете полета X и Y.")
            return

        features = layer.getSelectedFeatures() if self.reverse_layer_selected.isChecked() else layer.getFeatures()
        rows = [(str(feature.id()), *feature_coordinates(
            feature, geometry_transform, x_field, y_field, fields_transform
        )) for feature in features]
        if not rows:
            self.status.setText("Няма входни редове за обработка.")
            return
        name = f"AddressX – обратно – {layer.name()}"

        def apply(outcome):
            result, error = outcome
            output = result_layer(name, REVERSE_INPUT_FIELDS)
            write_results(output, result)
            project.addMapLayer(output)
            found = sum(row[2] in ("OK", "NO_COORDINATES") for row in result)
            missing = sum(row[2] == "NO_INPUT_COORDINATES" for row in result)
            pending = sum(row[2] == "NOT_PROCESSED" for row in result)
            self.status.setText(f"Намерени адреси: {found} от {len(rows)}. Без входни координати: {missing}. "
                                f"Необработени: {pending}." + (f" {error}" if error else ""))

        self.start("Обратно геокодиране на слой…",
                   lambda task, client: reverse_geocode_layer(task, client, rows), apply, batch=True)

    def credits_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        row = QHBoxLayout()
        row.addWidget(QLabel("Отчетен период"))
        self.credit_period = QComboBox()
        self.credit_period.addItem("Текущ", "current")
        self.credit_period.addItem("Последен приключил", "last")
        self.credit_period.currentIndexChanged.connect(self.clear_credits)
        row.addWidget(self.credit_period)
        load = QPushButton("Провери кредитите")
        load.clicked.connect(self.load_credits)
        row.addWidget(load)
        row.addStretch()
        layout.addLayout(row)
        self.credit_fields = ("endpoint", "variant", "tokensAllowed", "tokensLeft",
                              "callCount", "itemCount", "startTime", "expireTime")
        self.credit_table = QTableWidget(0, len(self.credit_fields))
        self.credit_table.setHorizontalHeaderLabels([
            "Метод", "Набор данни", "Лимит", "Оставащи", "Заявки", "Елементи", "Начало", "Край",
        ])
        self.credit_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.credit_table.setAlternatingRowColors(True)
        layout.addWidget(self.credit_table, 1)
        self.credit_note = QLabel("Кредитите са по метод и набор от данни.")
        layout.addWidget(self.credit_note)
        return tab

    def clear_credits(self):
        self.credit_table.setRowCount(0)
        self.credit_note.setText("Кредитите са по метод и набор от данни.")

    def load_credits(self):
        period = self.credit_period.currentData()
        if self.credit_table.rowCount():
            self.credit_note.setText("Показани са данните от последната успешна проверка.")
        def apply(items):
            self.credit_table.setSortingEnabled(False)
            self.credit_table.setRowCount(len(items))
            for row, item in enumerate(items):
                for column, field in enumerate(self.credit_fields):
                    value = item.get(field)
                    cell = QTableWidgetItem()
                    if isinstance(value, int):
                        cell.setData(Qt.DisplayRole, value)
                    else:
                        cell.setText("—" if value is None else str(value))
                    self.credit_table.setItem(row, column, cell)
            self.credit_table.resizeColumnsToContents()
            self.credit_table.setSortingEnabled(True)
            self.credit_note.setText("„—“ означава, че няма върната стойност. Кредитите са по метод и набор от данни.")
            self.status.setText(f"Методи в справката: {len(items)}." if items else "Няма данни за избрания период.")

        self.start("Проверка на кредитите…", lambda task, client: client.activity(period), apply)

    def reset_access(self):
        if self.closed or self.client is None:
            return
        self.client = None
        self.search_timer.stop()
        self.pending_search = False
        self.suggestions.clear()
        self.address_id.clear()
        self.reset_detail()
        self.reset_reverse()
        self.clear_credits()
        self.update_access()
        self.status.setText("Достъпът ще се провери при първата заявка с новите настройки.")

    def update_access(self):
        def allowed(method):
            return self.client is None or self.client.allowed(method)

        suggest = allowed(SUGGEST)
        lookup = any(allowed(method) for method in DETAIL_METHODS)
        for widget in (self.query, self.settlement, self.actual, self.search_button):
            widget.setEnabled(suggest)
        for widget in (self.address_id, self.lookup_button):
            widget.setEnabled(lookup)
        states = (
            (suggest or lookup or not self.advanced, "Няма достъп до търсене по адрес и справка по DataMap ID."),
            (any(allowed(method) for method in BATCH_METHODS) and allowed(BATCH_STATUS),
             "Няма достъп до пакетното геокодиране или проверката на статуса."),
            (allowed(NEAREST), "Няма достъп до nearest-feature."),
            (allowed(NEAREST), "Няма достъп до nearest-feature."),
            (allowed(ACTIVITY), "Няма достъп до accounts/activity."),
        )
        for index, (enabled, reason) in enumerate(states):
            self.tabs.setTabEnabled(index, enabled)
            self.tabs.setTabToolTip(index, "" if enabled else reason)

    def connect_client(self):
        credentials = self.server.currentText(), self.user.text().strip(), self.password.text()
        if not all(credentials):
            raise AddressXError("Въведете потребител и парола за AddressX.")
        if self.client is None or credentials != (self.client.base, self.client.user, self.client.password):
            self.client = Client(*credentials)
        QSettings().setValue("AddressX/server", credentials[0])
        return self.client

    def start(self, title, action, callback, batch=False, suggesting=False, current=None):
        if self.task is not None:
            return
        try:
            client = self.connect_client()
        except AddressXError as exc:
            self.status.setText(str(exc))
            return

        def finished(error, result=None):
            if self.closed:
                return
            self.task = None
            self.set_busy(False)
            self.update_access()
            if self.pending_search:
                self.pending_search = False
                self.search_timer.start()
            if current is not None and not current():
                return
            if error is not None:
                self.status.setText(str(error) if isinstance(error, AddressXError) else "Възникна вътрешна грешка.")
            elif result is None:
                self.status.setText("Обработката е прекратена.")
            else:
                try:
                    callback(result)
                except AddressXError as exc:
                    self.status.setText(str(exc))

        self.task = QgsTask.fromFunction(title, action, on_finished=finished, client=client)
        self.task.progressChanged.connect(self.update_progress)
        self.status.setText(title)
        self.set_busy(True, batch, suggesting)
        QgsApplication.taskManager().addTask(self.task)

    def set_busy(self, busy, batch=False, suggesting=False):
        self.tabs.setEnabled(not busy or suggesting)
        self.tabs.tabBar().setEnabled(not busy)
        for widget in (self.server, self.user, self.password, self.mode_button, self.connection_button):
            widget.setEnabled(not busy)
        self.cancel.setEnabled(busy)
        self.progress.setVisible(busy)
        self.progress.setRange(0, 100 if batch else 0)
        self.progress.setValue(0)

    def update_progress(self, progress):
        if not self.closed:
            self.progress.setValue(int(progress))

    def cancel_task(self):
        self.search_timer.stop()
        self.pending_search = False
        if self.task is not None:
            self.task.cancel()
            self.cancel.setEnabled(False)
            self.status.setText("Прекратяване…")

    def search_parameters(self):
        return self.query.text().strip(), self.settlement.text().strip(), self.actual.isChecked()

    def schedule_search(self):
        self.pending_search = False
        self.search_timer.stop()
        self.suggestions.clear()
        self.address_id.clear()
        self.reset_detail()
        query, settlement, _ = self.search_parameters()
        if len(query) < 3 or (settlement and not re.fullmatch(r"[0-9]{5}", settlement)):
            self.status.setText("Въведете поне 3 знака за адреса и, по избор, 5 цифри за ЕКАТТЕ.")
        elif not self.user.text().strip() or not self.password.text():
            self.status.setText("Въведете потребител и парола за AddressX.")
        else:
            self.search_timer.start()

    def eventFilter(self, watched, event):
        if watched is self.query and event.type() == QEvent.KeyPress:
            key = event.key()
            if key in (Qt.Key_Down, Qt.Key_Up) and self.suggestions.count():
                step = 1 if key == Qt.Key_Down else -1
                row = self.suggestions.currentRow()
                self.suggestions.setCurrentRow(max(0, min(self.suggestions.count() - 1, row + step)))
                return True
        return super().eventFilter(watched, event)

    def submit_query(self):
        item = self.suggestions.currentItem()
        if item is not None:
            self.apply_suggestion(item)
        elif self.suggestions.count():
            self.apply_suggestion(self.suggestions.item(0))
        else:
            self.search()

    def apply_suggestion(self, item):
        if self.task is not None:
            return
        self.search_timer.stop()
        self.pending_search = False
        self.suggestions.setCurrentItem(item)
        self.address_id.setText(item.data(Qt.UserRole))
        if self.lookup_button.isEnabled():
            self.lookup()
        else:
            self.status.setText("Избрано е предложение. Акаунтът няма право за справка по DataMap ID.")

    def search(self):
        self.search_timer.stop()
        if self.tabs.currentIndex() != 0 or not self.query.isEnabled():
            return
        if self.task is not None:
            self.pending_search = True
            return
        params = self.search_parameters()
        query, settlement, actual = params
        if len(query) < 3 or (settlement and not re.fullmatch(r"[0-9]{5}", settlement)):
            self.status.setText("Въведете поне 3 знака за адреса и, по избор, 5 цифри за ЕКАТТЕ.")
            return
        self.suggestions.clear()
        self.address_id.clear()
        self.reset_detail()

        def apply(rows):
            for datamapid, address in rows:
                item = QListWidgetItem(address)
                item.setData(Qt.UserRole, datamapid)
                self.suggestions.addItem(item)
            self.status.setText(f"Предложения: {len(rows)}." if rows else "Няма предложения за този адрес.")

        self.start("Търсене в AddressX…", lambda task, client: client.suggest(query, actual, settlement),
                   apply, suggesting=True, current=lambda: self.search_parameters() == params)

    def select_suggestion(self):
        item = self.suggestions.currentItem()
        if item is not None:
            self.address_id.setText(item.data(Qt.UserRole))

    def reset_detail(self):
        self.record = None
        self.details.clear()
        self.add.setEnabled(False)

    def lookup(self):
        if self.task is not None:
            return
        self.search_timer.stop()
        datamapid = self.address_id.text().strip()
        if not re.fullmatch(r"[0-9]{1,20}", datamapid):
            self.status.setText("Изберете предложение или въведете DataMap ID.")
            return
        self.reset_detail()
        query = self.query.text().strip()

        def apply(data):
            self.record = dict(data)
            self.record.setdefault("datamapid", datamapid)
            self.last_query = query
            xy = coordinates(data)
            title = data.get("address_print") or data.get("address_short") or datamapid
            hint = data.get("address_hint")
            summary = [str(title)]
            if xy:
                summary.append(f"X {xy[0]:.7f}   Y {xy[1]:.7f}   |   Ниво: {data.get('accuracy_level', '—')}")
            if hint:
                summary.append(str(hint))
            self.details.setText("\n".join(summary))
            self.add.setEnabled(xy is not None)
            info = "Готово за добавяне в картата." if xy else "Върнатият адрес е без валидни координати."
            if not self.client.allowed(DETAIL_METHODS[0]):
                info += " Използван е address-data-xy."
            self.status.setText(info)

        self.start("Извличане на адрес…", lambda task, client: client.details(datamapid), apply)

    def add_point(self):
        self.save_point(self.record or {}, self.last_query)

    def save_point(self, record, query):
        xy = coordinates(record)
        if xy is None:
            return
        project = QgsProject.instance()
        layer = project.mapLayer(self.single_layer_id) if self.single_layer_id else None
        try:
            if layer is None:
                layer = result_layer("AddressX – намерени адреси")
                write_results(layer, [("", query, "OK", record)])
                project.addMapLayer(layer)
                self.single_layer_id = layer.id()
            else:
                write_results(layer, [("", query, "OK", record)])
        except AddressXError as exc:
            self.status.setText(str(exc))
            return
        canvas = self.iface.mapCanvas()
        try:
            transform = QgsCoordinateTransform(layer.crs(), canvas.mapSettings().destinationCrs(), project)
            canvas.setCenter(transform.transform(QgsPointXY(*xy)))
            canvas.zoomScale(3000)
            canvas.refresh()
            self.status.setText("Точката е добавена в слоя.")
        except Exception:
            self.status.setText("Точката е добавена. Центрирането на картата е неуспешно.")

    def batch(self):
        layer, field = self.input_layer.currentLayer(), self.column.currentField()
        if layer is None or not field:
            self.status.setText("Изберете входен слой и поле с адрес.")
            return
        features = layer.getSelectedFeatures() if self.only_selected.isChecked() else layer.getFeatures()
        rows = []
        for feature in features:
            value = feature[field]
            rows.append((str(feature.id()), "" if QgsVariantUtils.isNull(value) else str(value).strip()))
        if not rows:
            self.status.setText("Няма входни редове за обработка.")
            return
        name = f"AddressX – {layer.name()}"

        def apply(outcome):
            result, error = outcome
            output = result_layer(name)
            write_results(output, result)
            QgsProject.instance().addMapLayer(output)
            ok = sum(row[2] == "OK" for row in result)
            pending = sum(row[2] == "NOT_PROCESSED" for row in result)
            self.status.setText(f"Резултатни редове: {len(result)}. Точки: {ok}. Необработени: {pending}." +
                                (f" {error}" if error else
                                 " Използван е data-xy." if not self.client.allowed(BATCH_METHODS[0]) else ""))

        self.start("Пакетно геокодиране…", lambda task, client: geocode_batch(task, client, rows), apply, batch=True)

    def dispose(self):
        self.closed = True
        self.cancel_task()
        self.password.clear()
        self.client = None
        self.close()
        self.deleteLater()
