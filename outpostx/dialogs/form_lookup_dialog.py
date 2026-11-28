"""Reusable PySide6 selection dialog for JSON-backed OPXFORM lookup fields."""
from __future__ import annotations

from PySide6 import QtCore, QtWidgets

from services.form_lookup import load_lookup, placeholders


class FormLookupDialog(QtWidgets.QDialog):
    """Select one or more codes, supplying values for <placeholder> tokens.

    Call ``selected_values()`` after exec() returns Accepted. The result is a
    list of {"code": str, "parameters": {placeholder: value}} dictionaries.
    """

    def __init__(self, source, *, multiple: bool = False,
                 selected: list[dict] | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Select Reference Entry")
        self.resize(780, 520)
        self._entries = load_lookup(source)
        self._multiple = multiple
        self._selected = [dict(code=item["code"], parameters=dict(item.get("parameters", {})))
                          for item in (selected or [])]
        self._by_code = {entry["code"]: entry for entry in self._entries}

        layout = QtWidgets.QVBoxLayout(self)
        filters = QtWidgets.QHBoxLayout()
        self.category = QtWidgets.QComboBox()
        self.category.addItem("All categories")
        categories = sorted({entry["category"] for entry in self._entries if entry["category"]})
        for category in categories:
            self.category.addItem(category)
        if categories:
            filters.addWidget(QtWidgets.QLabel("Category:"))
            filters.addWidget(self.category)
        else:
            self.category.hide()
        self.search = QtWidgets.QLineEdit()
        self.search.setPlaceholderText("Search codes and descriptions...")
        filters.addWidget(self.search, 1)
        layout.addLayout(filters)

        self.table = QtWidgets.QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["Code", "Description"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table, 1)

        self.chosen = QtWidgets.QListWidget()
        if multiple:
            layout.addWidget(QtWidgets.QLabel("Selected entries (in output order):"))
            layout.addWidget(self.chosen)
            controls = QtWidgets.QHBoxLayout()
            self.add_button = QtWidgets.QPushButton("Add selected")
            self.remove_button = QtWidgets.QPushButton("Remove")
            self.up_button = QtWidgets.QPushButton("Move up")
            self.down_button = QtWidgets.QPushButton("Move down")
            for button in (self.add_button, self.remove_button, self.up_button, self.down_button):
                controls.addWidget(button)
            layout.addLayout(controls)
            self.add_button.clicked.connect(self._add)
            self.remove_button.clicked.connect(self._remove)
            self.up_button.clicked.connect(lambda: self._move(-1))
            self.down_button.clicked.connect(lambda: self._move(1))
        else:
            self.chosen.hide()

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok |
            QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._accept_selection)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.category.currentIndexChanged.connect(self._filter)
        self.search.textChanged.connect(self._filter)
        self.table.itemDoubleClicked.connect(lambda _item: self._add() if self._multiple
                                              else self._accept_selection())
        self._filter()
        self._refresh_chosen()
        self.table.itemSelectionChanged.connect(self._mark_selection_changed)
        self._selection_changed = False

    def _filter(self, *_args):
        category = self.category.currentText() if self.category.isVisible() else "All categories"
        query = self.search.text().casefold().strip()
        filtered = [entry for entry in self._entries
                    if (category == "All categories" or entry["category"] == category)
                    and (not query or query in (entry["code"] + " " + entry["description"]).casefold())]
        self.table.setRowCount(len(filtered))
        for row, entry in enumerate(filtered):
            code = QtWidgets.QTableWidgetItem(entry["code"])
            code.setData(QtCore.Qt.ItemDataRole.UserRole, entry["code"])
            self.table.setItem(row, 0, code)
            self.table.setItem(row, 1, QtWidgets.QTableWidgetItem(entry["description"]))
        self.table.resizeColumnToContents(0)
        if filtered:
            self.table.selectRow(0)

    def _mark_selection_changed(self):
        self._selection_changed = True

    def _current_code(self):
        row = self.table.currentRow()
        item = self.table.item(row, 0) if row >= 0 else None
        return item.data(QtCore.Qt.ItemDataRole.UserRole) if item else None

    def _prompt_parameters(self, entry, old=None):
        names = placeholders(entry["description"])
        if not names:
            return {}
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle("Parameters for " + entry["code"])
        layout = QtWidgets.QVBoxLayout(dialog)
        layout.addWidget(QtWidgets.QLabel(entry["description"]))
        form = QtWidgets.QFormLayout()
        edits = {}
        for name in names:
            edit = QtWidgets.QLineEdit(str((old or {}).get(name, "")))
            form.addRow(name + ":", edit)
            edits[name] = edit
        layout.addLayout(form)
        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok |
            QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        while dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            values = {name: edit.text().strip() for name, edit in edits.items()}
            if all(values.values()):
                return values
            QtWidgets.QMessageBox.warning(dialog, "Missing parameter", "Please fill in every parameter.")
        return None

    def _add(self):
        code = self._current_code()
        if not code:
            return False
        existing = next((item for item in self._selected if item["code"] == code), None)
        params = self._prompt_parameters(self._by_code[code], existing and existing["parameters"])
        if params is None:
            return False
        item = {"code": code, "parameters": params}
        if self._multiple:
            if existing:
                self._selected[self._selected.index(existing)] = item
            else:
                self._selected.append(item)
        else:
            self._selected = [item]
        self._refresh_chosen()
        return True

    def _refresh_chosen(self):
        self.chosen.clear()
        for item in self._selected:
            params = " ".join(str(value) for value in item["parameters"].values())
            self.chosen.addItem(item["code"] + (" " + params if params else ""))

    def _remove(self):
        row = self.chosen.currentRow()
        if row >= 0:
            self._selected.pop(row)
            self._refresh_chosen()

    def _move(self, direction):
        row = self.chosen.currentRow()
        target = row + direction
        if 0 <= row < len(self._selected) and 0 <= target < len(self._selected):
            self._selected[row], self._selected[target] = self._selected[target], self._selected[row]
            self._refresh_chosen()
            self.chosen.setCurrentRow(target)

    def _accept_selection(self):
        if not self._multiple:
            if self._selection_changed or not self._selected:
                if not self._add():
                    return
        self.accept()

    def selected_values(self):
        return [{"code": item["code"], "parameters": dict(item["parameters"])}
                for item in self._selected]
