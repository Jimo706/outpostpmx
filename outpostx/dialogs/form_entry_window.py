# dialogs/form_entry_window.py

from __future__ import annotations

# import json   # #64, used for test only

from PySide6 import QtCore, QtGui, QtWidgets

from services.form_definition_loader import FormDefinition
from dialogs.form_lookup_dialog import FormLookupDialog
from services.form_lookup import FormLookupError, resolve_lookup_source
from services.form_actions.form_actions import run_action
from services.form_definition_loader import FormRegistry
from services.form_pdf_renderer import (            # #164
    FormPdfError,
    render_form_pdf,
    render_form_grid,                              # #191
)

from services.desktop_services import open_file, DesktopOpenError  # #196


class FormEntryWindow(QtWidgets.QDialog):
    """
    Generic OPXFORM data-entry window.

    Builds its UI entirely from FormDefinition.input["fields"].

    Step 4 responsibilities:
    - Create widgets from field type
    - Apply hints
    - Resolve simple system defaults
    - Validate required fields
    - Return a dictionary keyed by field "id"

    This class contains NO ICS-213-specific logic.
    """

    messageRequested = QtCore.Signal(object, object)    # #164


    def __init__(
        self,
        form: FormDefinition,
        values: dict[str, object] | None = None,
        read_only: bool = False,
        substitutions: dict[str, str] | None = None,
        submit_label: str = "Create Message",          # #194, 260919
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.form = form
        self._initial_values = values or {}
        self._read_only = read_only
        self._substitutions = substitutions or {}       # #190, 260915
        self._submit_label = submit_label               # #194, 260919
        self._widgets: dict[str, QtWidgets.QWidget] = {}
        self._checked_message: str | None = None

        self.setWindowTitle(form.name)
        self.setMinimumWidth(650)
        self.resize(700, 700)

        self._build_ui()
        self._load_initial_values()
        self._apply_read_only()

        # #203, 261122: Initialize required-field highlighting.
        self._update_all_required_highlights()



    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        input_def = self.form.input
        title = str(input_def.get("title") or self.form.name)

        lbl_title = QtWidgets.QLabel(title)
        title_font = lbl_title.font()
        title_font.setBold(True)
        title_font.setPointSize(title_font.pointSize() + 2)
        lbl_title.setFont(title_font)
        root.addWidget(lbl_title)

        # --------------------------------------------------------------
        # 164, 260827
        # Scrollable form field area
        # --------------------------------------------------------------
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)

        # Forms should scroll vertically as needed, but should continue
        # fitting themselves to the available window width.
        scroll.setHorizontalScrollBarPolicy(
            QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        scroll.setVerticalScrollBarPolicy(
            QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )

        form_widget = QtWidgets.QWidget()

        form_layout = QtWidgets.QFormLayout(form_widget)
        form_layout.setFieldGrowthPolicy(
            QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )
        form_layout.setVerticalSpacing(8)

        fields = input_def.get("fields", []) or []

        for field in fields:
            field_type = str(field.get("type", "text")).strip().lower()

            # ----------------------------------------------------------
            # 164, 260827
            # Presentation-only section heading
            # ----------------------------------------------------------
            if field_type == "section":
                section_text = str(field.get("label", "") or "").strip()

                if section_text:
                    section_widget = QtWidgets.QWidget()
                    section_layout = QtWidgets.QVBoxLayout(section_widget)
                    section_layout.setContentsMargins(0, 6, 0, 2)
                    section_layout.setSpacing(2)

                    # Add separator except above the first section.
                    if form_layout.rowCount() > 0:
                        line = QtWidgets.QFrame()
                        line.setFrameShape(QtWidgets.QFrame.Shape.HLine)
                        line.setFrameShadow(QtWidgets.QFrame.Shadow.Sunken)
                        section_layout.addWidget(line)

                    section_label = QtWidgets.QLabel(section_text)

                    font = section_label.font()
                    font.setBold(True)
                    font.setPointSize(font.pointSize() + 1)
                    section_label.setFont(font)

                    section_layout.addWidget(section_label)

                    form_layout.addRow(section_widget)

                continue


            # ----------------------------------------------------------
            # Form action button (presentation-only; no field ID)
            # ----------------------------------------------------------
            if field_type == "button":
                form_layout.addRow(self._create_widget(field))
                continue

            # ----------------------------------------------------------
            # Normal data-entry field
            # ----------------------------------------------------------
            field_id = str(field.get("id", "")).strip()
            if not field_id:
                continue

            widget = self._create_widget(field)

            self._widgets[field_id] = widget

            # #203, 261122: Monitor required fields for changes.
            if bool(field.get("required", False)):
                self._connect_required_field_signal(field_id, widget)

            label_text = self._field_label(field)

            if bool(field.get("required", False)):
                label_text += " *"

            form_layout.addRow(label_text + ":", widget)


        scroll.setWidget(form_widget)

        # Give the scroll area all remaining expandable vertical space.
        root.addWidget(scroll, 1)

        root.addSpacing(8)

        note = QtWidgets.QLabel("* Required field")
        note.setStyleSheet("font-style: italic;")
        root.addWidget(note)

        # Buttons
        buttons = QtWidgets.QHBoxLayout()
        buttons.addStretch(1)

        self.btnReload = QtWidgets.QPushButton("Reload Definition")
        self.btnPdf = QtWidgets.QPushButton("Show in PDF")  # #164
        self.btnPdfGrid = QtWidgets.QPushButton("Show PDF Grid")  # #191
        self.btnCreate = QtWidgets.QPushButton(self._submit_label)
        self.btnClose = QtWidgets.QPushButton("Close")

        # PDF rendering is optional. Forms such as NTS may have no
        # PDF representation at all.
        self.btnPdf.setVisible(self.form.supports_pdf)
        self.btnPdfGrid.setVisible(self.form.supports_pdf)  # #191        

        buttons.addWidget(self.btnReload)                   # #164
        buttons.addWidget(self.btnPdf)                      # #164
        buttons.addWidget(self.btnPdfGrid)                  # #191
        buttons.addWidget(self.btnCreate)
        buttons.addWidget(self.btnClose)

        root.addLayout(buttons)

        self.btnReload.clicked.connect(self._on_reload_definition)
        self.btnPdf.clicked.connect(self._on_show_pdf)      # #164
        self.btnPdfGrid.clicked.connect(self._on_show_pdf_grid)  # #191        
        self.btnCreate.clicked.connect(self._on_create)     # #194, 260919
        self.btnClose.clicked.connect(self.reject)


    def _load_initial_values(self) -> None:
        """
        Populate the generated widgets with existing OPXFORM values.

        Used when repatriating a received form.
        """
        for field_id, value in self._initial_values.items():
            widget = self._widgets.get(field_id)

            if widget is None:
                continue

            if hasattr(widget, "_opx_action_button"):
                continue

            if hasattr(widget, "_opx_lookup_values"):
                if isinstance(value, list):
                    widget._opx_lookup_values = [
                        {"code": str(item.get("code", "")),
                         "parameters": dict(item.get("parameters") or {})}
                        for item in value if isinstance(item, dict)
                    ]
                else:
                    widget._opx_lookup_values = []
                self._update_lookup_display(widget)

            elif isinstance(widget, QtWidgets.QLineEdit):
                widget.setText(
                    "" if value is None else str(value)
                )

            elif isinstance(widget, QtWidgets.QPlainTextEdit):
                widget.setPlainText(
                    "" if value is None else str(value)
                )

            elif isinstance(widget, QtWidgets.QCheckBox):
                widget.setChecked(bool(value))


            elif isinstance(widget, QtWidgets.QComboBox):
                text = "" if value is None else str(value)

                index = widget.findData(text)

                if index >= 0:
                    widget.setCurrentIndex(index)
                else:
                    widget.setCurrentIndex(0)


            elif hasattr(widget, "_opx_button_group"):
                text = "" if value is None else str(value)

                button_group = widget._opx_button_group

                for button in button_group.buttons():
                    button.setChecked(
                        button.property("opx_value") == text
                    )


            elif isinstance(widget, QtWidgets.QDateEdit):
                text = "" if value is None else str(value)

                locale = QtCore.QLocale.system()

                date = locale.toDate(
                    text,
                    QtCore.QLocale.FormatType.ShortFormat,
                )

                if date.isValid():
                    widget.setDate(date)

            elif isinstance(widget, QtWidgets.QTimeEdit):
                text = "" if value is None else str(value)

                # Current wire representation is HHmm.
                time = QtCore.QTime.fromString(text, "HHmm")

                # Be forgiving if a future form sends HH:mm.
                if not time.isValid():
                    time = QtCore.QTime.fromString(text, "HH:mm")

                if time.isValid():
                    widget.setTime(time)


    def _apply_read_only(self) -> None:
        """
        Change the generic Form Entry window into a received-form viewer.
        """
        if not self._read_only:
            return

        for widget in self._widgets.values():

            if hasattr(widget, "_opx_action_button"):
                widget._opx_action_button.setEnabled(False)

            elif hasattr(widget, "_opx_lookup_values"):
                widget._opx_lookup_button.setEnabled(False)
                if widget._opx_lookup_clear_button is not None:
                    widget._opx_lookup_clear_button.setEnabled(False)

            elif isinstance(widget, QtWidgets.QLineEdit):
                widget.setReadOnly(True)

            elif isinstance(widget, QtWidgets.QPlainTextEdit):
                widget.setReadOnly(True)

            elif isinstance(widget, QtWidgets.QDateEdit):
                widget.setReadOnly(True)
                widget.setButtonSymbols(
                    QtWidgets.QAbstractSpinBox.ButtonSymbols.NoButtons
                )

            elif isinstance(widget, QtWidgets.QTimeEdit):
                widget.setReadOnly(True)
                widget.setButtonSymbols(
                    QtWidgets.QAbstractSpinBox.ButtonSymbols.NoButtons
                )

            elif isinstance(widget, QtWidgets.QCheckBox):
                widget.setEnabled(False)

            elif isinstance(widget, QtWidgets.QComboBox):
                widget.setEnabled(False)

            elif hasattr(widget, "_opx_button_group"):
                button_group = widget._opx_button_group

                for button in button_group.buttons():
                    button.setEnabled(False)


        # Received forms cannot create another packet message.
        self.btnCreate.setVisible(False)

        self.btnClose.setText("Close")


    def _field_label(self, field: dict) -> str:
        """
        Determine the human-facing input label.

        Preferred:
            label
            wire_label
            id
        """
        return str(
            field.get("label")
            or field.get("wire_label")
            or field.get("id")
            or ""
        ).strip()


    # ------------------------------------------------------------------
    # #203, 261122: Required field highlighting
    # ------------------------------------------------------------------
    def _update_required_highlight(self, field_id: str) -> None:
        """
        Highlight an empty required field.

        Required fields with no value receive a light red background
        and darker red border. Highlighting is removed when the field
        contains a value.

        Read-only forms are never highlighted.
        """
        widget = self._widgets.get(field_id)

        if widget is None:
            return

        # No highlighting when viewing a received form.
        if self._read_only:
            return

        # Find the corresponding field definition.
        field = next(
            (
                f for f in self.form.input.get("fields", [])
                if str(f.get("id", "")).strip() == field_id
            ),
            None,
        )

        if field is None:
            return

        # Optional fields are never highlighted.
        if not bool(field.get("required", False)):
            return

        # Use the same field-value rules as required-field validation.
        value = self.values().get(field_id)

        if isinstance(value, bool):
            missing = False
        else:
            missing = (
                value is None
                or value == []
                or not str(value).strip()
            )

        # Lookup fields contain a composite widget.
        # Highlight the display field rather than the entire row.
        target = (
            widget._opx_lookup_display
            if hasattr(widget, "_opx_lookup_display")
            else widget
        )

        if missing:
            target.setStyleSheet(
                "background-color: #FFE6E6;"
                "border: 2px solid #D9534F;"
            )
        else:
            target.setStyleSheet("")


    def _update_all_required_highlights(self) -> None:
        """
        Refresh highlighting for every required field.

        Called after loading initial values or rebuilding the form.
        """
        if self._read_only:
            return

        for field in self.form.input.get("fields", []) or []:
            if bool(field.get("required", False)):
                field_id = str(field.get("id", "")).strip()

                if field_id:
                    self._update_required_highlight(field_id)


    # ------------------------------------------------------------------
    # #203, 261122: Connect required-field change signals
    # ------------------------------------------------------------------
    def _connect_required_field_signal(
        self,
        field_id: str,
        widget: QtWidgets.QWidget,
    ) -> None:
        """
        Update required-field highlighting whenever the operator
        changes a field value.
        """
        refresh = lambda *args, fid=field_id: (
            self._update_required_highlight(fid)
        )

        # Lookup fields use a composite widget.
        # Selection and Clear update the display QLineEdit.
        if hasattr(widget, "_opx_lookup_display"):
            widget._opx_lookup_display.textChanged.connect(refresh)

        elif isinstance(widget, QtWidgets.QLineEdit):
            widget.textChanged.connect(refresh)

        elif isinstance(widget, QtWidgets.QPlainTextEdit):
            widget.textChanged.connect(refresh)

        elif isinstance(widget, QtWidgets.QComboBox):
            widget.currentIndexChanged.connect(refresh)

        elif isinstance(widget, QtWidgets.QCheckBox):
            widget.toggled.connect(refresh)

        elif isinstance(widget, QtWidgets.QDateEdit):
            widget.dateChanged.connect(refresh)

        elif isinstance(widget, QtWidgets.QTimeEdit):
            widget.timeChanged.connect(refresh)

        elif hasattr(widget, "_opx_button_group"):
            widget._opx_button_group.buttonToggled.connect(
                lambda button, checked, fid=field_id:
                    self._update_required_highlight(fid)
                    if checked else None
            )


    # ------------------------------------------------------------------
    # Widget factory
    # ------------------------------------------------------------------
    def _create_widget(self, field: dict) -> QtWidgets.QWidget:
        field_type = str(field.get("type", "text")).strip().lower()
        hint = str(field.get("hint", "") or "")
        default = field.get("default")

        if field_type == "button":
            widget = QtWidgets.QWidget()
            layout = QtWidgets.QHBoxLayout(widget)
            layout.setContentsMargins(0, 0, 0, 0)
            button = QtWidgets.QPushButton(str(field.get("label") or "Run"))
            widget._opx_action_button = button
            button.clicked.connect(lambda _checked=False, action=field["action"]:
                                   self._on_form_action(action))
            layout.addWidget(button)
            layout.addStretch(1)
            return widget

        if field_type == "text":
            widget = QtWidgets.QLineEdit()

            if hint:
                widget.setPlaceholderText(hint)

            if default is not None:
                widget.setText(self._resolve_default(default))

            if field.get("read_only", False):
                widget.setReadOnly(True)

            return widget


        if field_type == "multiline":
            widget = QtWidgets.QPlainTextEdit()

            if hint:
                widget.setPlaceholderText(hint)

            rows = field.get("rows", 5)

            try:
                rows = max(2, int(rows))
            except (TypeError, ValueError):
                rows = 5

            metrics = widget.fontMetrics()
            widget.setMinimumHeight(
                metrics.lineSpacing() * rows + 20
            )

            if default is not None:
                widget.setPlainText(self._resolve_default(default))

            return widget


        if field_type == "date":
            widget = QtWidgets.QDateEdit()
            widget.setCalendarPopup(True)

            default = self._resolve_default(field.get("default"))

            if default:
                date = QtCore.QDate.fromString(
                    default,
                    "yyyy-MM-dd",
                )

                if date.isValid():
                    widget.setDate(date)
                else:
                    widget.setDate(QtCore.QDate.currentDate())
            else:
                widget.setDate(QtCore.QDate.currentDate())

            return widget


        if field_type == "time":
            widget = QtWidgets.QTimeEdit()

            default = self._resolve_default(field.get("default"))

            if default:
                time = QtCore.QTime.fromString(
                    default,
                    "HH:mm",
                )

                if time.isValid():
                    widget.setTime(time)
                else:
                    widget.setTime(QtCore.QTime.currentTime())
            else:
                widget.setTime(QtCore.QTime.currentTime())

            return widget


        if field_type == "checkbox":
            widget = QtWidgets.QCheckBox()

            if isinstance(default, bool):
                widget.setChecked(default)

            return widget


        if field_type == "select":
            widget = QtWidgets.QComboBox()

            # Blank entry means "no selection".
            widget.addItem("", "")

            for option in field.get("options", []) or []:
                label = str(option.get("label", "") or "").strip()
                value = str(option.get("value", "") or "").strip()

                widget.addItem(label, value)

            if default is not None:
                default_value = self._resolve_default(default)

                if default_value:
                    index = widget.findData(default_value)

                    if index >= 0:
                        widget.setCurrentIndex(index)

            return widget


        if field_type == "lookup":
            widget = QtWidgets.QWidget()
            layout = QtWidgets.QHBoxLayout(widget)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(6)

            display = QtWidgets.QLineEdit()
            display.setReadOnly(True)
            display.setPlaceholderText("No selection")
            button = QtWidgets.QPushButton("Select...")
            layout.addWidget(display, 1)
            clear_button = None
            if field.get("clearable", False):
                clear_button = QtWidgets.QPushButton("Clear")
                layout.addWidget(clear_button)
            layout.addWidget(button)

            widget._opx_lookup_values = []
            widget._opx_lookup_display = display
            widget._opx_lookup_button = button
            widget._opx_lookup_clear_button = clear_button
            if clear_button is not None:
                clear_button.clicked.connect(
                    lambda _checked=False, w=widget: self._on_lookup_clear(w)
                )
            button.clicked.connect(
                lambda _checked=False, w=widget, f=field: self._on_lookup_select(w, f)
            )
            return widget

        if field_type == "radio":
            widget = QtWidgets.QWidget()

            layout = QtWidgets.QHBoxLayout(widget)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(16)

            button_group = QtWidgets.QButtonGroup(widget)
            button_group.setExclusive(True)

            for option in field.get("options", []) or []:
                label = str(option.get("label", "") or "").strip()
                value = str(option.get("value", "") or "").strip()

                button = QtWidgets.QRadioButton(label)

                # Store the OPXFORM value on the button.
                button.setProperty("opx_value", value)

                button_group.addButton(button)
                layout.addWidget(button)

            layout.addStretch(1)

            # Keep the QButtonGroup alive and make it available later.
            # widget.setProperty("opx_button_group", button_group)
            widget._opx_button_group = button_group

            if default is not None:
                default_value = self._resolve_default(default)

                if default_value:
                    for button in button_group.buttons():
                        if button.property("opx_value") == default_value:
                            button.setChecked(True)
                            break

            return widget


        # The loader should eventually prevent unsupported types,
        # but remain defensive here.
        raise ValueError(
            f"Unsupported OPXFORM field type: {field_type}"
        )




    @staticmethod
    def _update_lookup_display(widget: QtWidgets.QWidget) -> None:
        parts = []
        for item in widget._opx_lookup_values:
            code = str(item.get("code", ""))
            params = item.get("parameters") or {}
            suffix = " ".join(str(v) for v in params.values())
            parts.append(code + (suffix if code.startswith("HX") else
                                 (" " + suffix if suffix else "")))
        widget._opx_lookup_display.setText("  ".join(parts))

    def _on_form_action(self, action: str) -> None:
        try:
            result = run_action(action, self.values())
            for field_id, value in result["updates"].items():
                widget = self._widgets.get(field_id)
                if isinstance(widget, QtWidgets.QLineEdit):
                    widget.setText(str(value))
                elif isinstance(widget, QtWidgets.QPlainTextEdit):
                    widget.setPlainText(str(value))
            if action == "nts_check":
                self._checked_message = str(self.values().get("message", ""))
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "Form Action", str(exc))

    def _on_lookup_select(self, widget: QtWidgets.QWidget, field: dict) -> None:
        try:
            path = resolve_lookup_source(
                str(field.get("source", "")), form_path=self.form.source_path
            )
            dialog = FormLookupDialog(
                path,
                multiple=bool(field.get("multiple", False)),
                selected=widget._opx_lookup_values,
                parent=self,
            )
        except (FormLookupError, ValueError, OSError) as exc:
            QtWidgets.QMessageBox.warning(self, "Lookup", str(exc))
            return

        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            selected = dialog.selected_values()
            widget._opx_lookup_values = selected
            self._update_lookup_display(widget)

            # Optional generic lookup-to-text insertion. The lookup field
            # remains populated; Clear affects only the lookup selection.
            target_id = str(field.get("insert_into") or "").strip()
            if target_id and selected:
                target = self._widgets.get(target_id)
                suffix = str(field.get("insert_suffix") or "")
                pieces = []
                for item in selected:
                    code = str(item.get("code") or "").strip()
                    params = item.get("parameters") or {}
                    if params:
                        code += " " + " ".join(str(v) for v in params.values())
                    if code:
                        pieces.append(code + suffix)
                addition = " ".join(pieces)
                if addition:
                    if isinstance(target, QtWidgets.QPlainTextEdit):
                        existing = target.toPlainText()
                        separator = " " if existing and not existing[-1].isspace() else ""
                        target.setPlainText(existing + separator + addition + " ")
                    elif isinstance(target, QtWidgets.QLineEdit):
                        existing = target.text()
                        separator = " " if existing and not existing[-1].isspace() else ""
                        target.setText(existing + separator + addition + " ")
                    else:
                        QtWidgets.QMessageBox.warning(
                            self, "Lookup", f"Insert target '{target_id}' is not a text field."
                        )
                        return
                    self._invalidate_check()

    def _on_lookup_clear(self, widget: QtWidgets.QWidget) -> None:
        """Clear the lookup selection without altering any inserted text."""
        widget._opx_lookup_values = []
        self._update_lookup_display(widget)

    def _invalidate_check(self) -> None:
        """Invalidate an NTS CHECK when message text is changed by a lookup."""
        self._checked_message = None
        check = self._widgets.get("check")
        if isinstance(check, QtWidgets.QLineEdit):
            check.clear()

    # ------------------------------------------------------------------
    # Defaults
    # ------------------------------------------------------------------
    def _resolve_default(self, value) -> str:
        """
        # #190, 260915
        Resolve an OPXFORM field default.

        Runtime substitution variables are supplied by the dialog owner.
        Unknown substitution variables resolve to blank.
        """
        if value is None:
            return ""

        value = str(value)

        if value.startswith("$"):
            return str(
                self._substitutions.get(value, "") or ""
            )

        return value

    # ------------------------------------------------------------------
    # Data extraction
    # ------------------------------------------------------------------
    def values(self) -> dict[str, object]:
        """
        Return current form contents keyed by OPXFORM field id.
        """
        result: dict[str, object] = {}

        fields = self.form.input.get("fields", []) or []

        for field in fields:
            field_id = str(field.get("id", "")).strip()

            if not field_id:
                continue

            widget = self._widgets.get(field_id)

            if widget is None:
                continue

            if hasattr(widget, "_opx_action_button"):
                continue

            if hasattr(widget, "_opx_lookup_values"):
                value = [
                    {"code": item["code"], "parameters": dict(item["parameters"])}
                    for item in widget._opx_lookup_values
                ]

            elif isinstance(widget, QtWidgets.QLineEdit):
                value = widget.text().strip()

            elif isinstance(widget, QtWidgets.QPlainTextEdit):
                value = widget.toPlainText().strip()

            elif isinstance(widget, QtWidgets.QDateEdit):
                # Store what the operator sees.
                locale = QtCore.QLocale.system()
                value = locale.toString(
                    widget.date(),
                    QtCore.QLocale.FormatType.ShortFormat,
                )

            elif isinstance(widget, QtWidgets.QTimeEdit):
                # Compact 24-hour representation.
                value = widget.time().toString("HHmm")

            elif isinstance(widget, QtWidgets.QCheckBox):
                value = widget.isChecked()


            elif isinstance(widget, QtWidgets.QComboBox):
                value = widget.currentData()

                if value is None:
                    value = ""

                value = str(value).strip()


            elif hasattr(widget, "_opx_button_group"):
                button_group = widget._opx_button_group
                checked = button_group.checkedButton()

                if checked is None:
                    value = ""
                else:
                    value = str(
                        checked.property("opx_value") or ""
                    ).strip()

            else:
                value = ""

            result[field_id] = value

        return result


    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------
    def _validate_required(self) -> list[str]:
        missing: list[str] = []
        values = self.values()

        fields = self.form.input.get("fields", []) or []

        for field in fields:
            if not bool(field.get("required", False)):
                continue

            field_id = str(field.get("id", "")).strip()
            value = values.get(field_id)

            # False is a legitimate checkbox value.
            if isinstance(value, bool):
                continue

            if value is None or value == [] or not str(value).strip():
                missing.append(self._field_label(field))

        return missing


    # ------------------------------------------------------------------
    # Step-4, -7B/C
    # ------------------------------------------------------------------
    def _on_reload_definition(self) -> None:
        """
        Reload this form's .opxform definition from disk while preserving
        the operator's current field values.
        """
        current_values = self.values()

        try:
            registry = FormRegistry(self.form.source_path.parent)
            registry.reload()

            reloaded = registry.get(self.form.form_id)

            if reloaded is None:
                QtWidgets.QMessageBox.warning(
                    self,
                    "Reload Definition",
                    "The form definition could not be reloaded.\n\n"
                    f"Form ID: {self.form.form_id}",
                )
                return

            if reloaded.form_version != self.form.form_version:
                QtWidgets.QMessageBox.warning(
                    self,
                    "Reload Definition",
                    "The form definition version has changed.\n\n"
                    f"Current version: {self.form.form_version}\n"
                    f"Reloaded version: {reloaded.form_version}",
                )
                return

        except Exception as exc:
            QtWidgets.QMessageBox.warning(
                self,
                "Reload Definition",
                f"Unable to reload the form definition:\n\n{exc}",
            )
            return

        self.form = reloaded

        # Rebuild the generated form from the new definition.
        self._rebuild_form_ui(current_values)


    def _on_show_pdf(self) -> None:
        """
        Render the current form values onto the configured PDF template
        and open the resulting preview with the system PDF viewer.
        """

        # When composing a new form, don't preview an incomplete form.
        #
        # A received/repatriated form is allowed to contain incomplete
        # data, so read-only mode does not enforce current validation rules.
        if not self._read_only:
             missing = self._validate_required()

             if missing:
                QtWidgets.QMessageBox.warning(
                    self,
                    "Required Fields",
                    "Please complete the following required fields:\n\n"
                    + "\n".join(f"• {name}" for name in missing),
                )
                return

        values = self.values()
        ### DEBUG: print("PDF VALUES:", self.values())

        try:
            pdf_path = render_form_pdf(
                self.form,
                values,
            )

        except FormPdfError as exc:
            QtWidgets.QMessageBox.warning(
                self,
                "Show in PDF",
                str(exc),
            )
            return

        except Exception as exc:
            QtWidgets.QMessageBox.warning(
                self,
                "Show in PDF",
                f"Unexpected error creating PDF preview:\n\n{exc}",
            )
            return

        # #196, 261123: Open PDF using a clean system environment.
        try:
            open_file(pdf_path)

        except DesktopOpenError as exc:
            QtWidgets.QMessageBox.warning(
                self,
                "Show in PDF",
                "The PDF preview was created successfully, "
                "but OutpostX could not open it.\n\n"
                f"{exc}",
            )


    # #191 - Display the PDF template with a coordinate grid.
    def _on_show_pdf_grid(self) -> None:
        """
        Generate and display a coordinate-grid copy of the
        current form's PDF template.
        """

        try:
            pdf_path = render_form_grid(self.form)

        except FormPdfError as exc:
            QtWidgets.QMessageBox.warning(
                self,
                "Show PDF Grid",
                str(exc),
            )
            return

        except Exception as exc:
            QtWidgets.QMessageBox.warning(
                self,
                "Show PDF Grid",
                f"Unexpected error creating PDF grid:\n\n{exc}",
            )
            return

        opened = QtGui.QDesktopServices.openUrl(
            QtCore.QUrl.fromLocalFile(
                str(pdf_path)
            )
        )

        if not opened:
            QtWidgets.QMessageBox.warning(
                self,
                "Show PDF Grid",
                "The PDF grid was created successfully, "
                "but OutpostX could not open it.\n\n"
                f"{pdf_path}",
            )


    def _on_create(self) -> None:
        missing = self._validate_required()

        if missing:
            QtWidgets.QMessageBox.warning(
                self,
                "Required Fields",
                "Please complete the following required fields:\n\n"
                + "\n".join(f"• {name}" for name in missing),
            )
            return

        values = self.values()
        # CHECK is a deliberate operator action. Do not submit stale CHECK data.
        if any(f.get("action") == "nts_check" for f in self.form.input.get("fields", [])):
            if self._checked_message != str(values.get("message", "")):
                self._on_form_action("nts_check")
                QtWidgets.QMessageBox.information(
                    self, "CHECK Updated",
                    "Message text and CHECK have been updated. Please review and press Create Message again.")
                return
            values = self.values()

        self.messageRequested.emit(self.form, values)
        self.accept()

        # STEP 4 TEST ONLY:
        # Show exactly what the generic Forms Engine collected.
        ## dlg = QtWidgets.QMessageBox(self)
        ## dlg.setWindowTitle("OPXFORM Data")
        ## dlg.setIcon(QtWidgets.QMessageBox.Icon.Information)
        ## dlg.setText("Form data collected successfully.")

        ## dlg.setDetailedText(
        ##     json.dumps(values, indent=2, ensure_ascii=False)
        ## )

        ## dlg.exec()

    def _rebuild_form_ui(
        self,
        values: dict[str, object],
    ) -> None:
        """
        Rebuild the FormEntryWindow using the current FormDefinition,
        preserving existing field values wherever field IDs still match.
        """
        old_layout = self.layout()

        if old_layout is not None:
            while old_layout.count():
                item = old_layout.takeAt(0)

                widget = item.widget()
                if widget is not None:
                    widget.deleteLater()
                    continue

                child_layout = item.layout()
                if child_layout is not None:
                    self._clear_layout(child_layout)

            QtWidgets.QWidget().setLayout(old_layout)

        self._widgets = {}
        self._checked_message = None
        self._initial_values = values

        self._build_ui()
        self._load_initial_values()
        self._apply_read_only()

        # #203, 261122: Initialize required-field highlighting.
        self._update_all_required_highlights()

    def _clear_layout(
        self,
        layout: QtWidgets.QLayout,
    ) -> None:
        while layout.count():
            item = layout.takeAt(0)

            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
                continue

            child_layout = item.layout()
            if child_layout is not None:
                self._clear_layout(child_layout)