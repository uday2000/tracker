"""Local PySide6 PDF review and redaction interface."""

from __future__ import annotations

import sys
from pathlib import Path

import pymupdf as fitz
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFormLayout,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core import Redaction, inspect_pdf, redact_pdf


class PageView(QGraphicsView):
    def __init__(self, callback):
        super().__init__()
        self.callback = callback
        self.origin = None
        self.rubber: QGraphicsRectItem | None = None
        self.setScene(QGraphicsScene(self))
        self.setMinimumSize(600, 680)

    def show_pixmap(self, pixmap):
        self.scene().clear()
        self.scene().addPixmap(pixmap)
        self.scene().setSceneRect(QRectF(pixmap.rect()))
        self.fitInView(self.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.itemAt(event.position().toPoint()):
            self.origin = self.mapToScene(event.position().toPoint())
            self.rubber = self.scene().addRect(
                QRectF(self.origin, self.origin),
                QPen(QColor("#e11d48"), 2, Qt.PenStyle.DashLine),
            )
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.origin is not None and self.rubber is not None:
            self.rubber.setRect(
                QRectF(self.origin, self.mapToScene(event.position().toPoint())).normalized()
            )
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.origin is not None and self.rubber is not None:
            rect = self.rubber.rect().normalized()
            self.origin, self.rubber = None, None
            if rect.width() > 3 and rect.height() > 3:
                self.callback(rect)
            return
        super().mouseReleaseEvent(event)


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Chavanni PDF Anonymizer — local only")
        self.resize(1120, 820)
        self.source: Path | None = None
        self.suggestions = []
        self.redactions: list[Redaction] = []
        self.scale = 1.5

        root = QWidget()
        self.setCentralWidget(root)
        layout = QHBoxLayout(root)
        self.view = PageView(self.add_region)
        layout.addWidget(self.view, 3)
        panel = QVBoxLayout()
        layout.addLayout(panel, 2)

        self.status = QLabel("Open a PDF. All processing stays on this computer.")
        self.status.setWordWrap(True)
        panel.addWidget(self.status)
        open_button = QPushButton("Open PDF…")
        open_button.clicked.connect(self.open_pdf)
        panel.addWidget(open_button)

        nav = QHBoxLayout()
        nav.addWidget(QLabel("Page"))
        self.page = QSpinBox()
        self.page.setMinimum(1)
        self.page.valueChanged.connect(self.render_page)
        nav.addWidget(self.page)
        panel.addLayout(nav)

        panel.addWidget(QLabel("Suggested matches — review before selecting"))
        self.matches = QListWidget()
        panel.addWidget(self.matches, 2)
        panel.addWidget(QLabel("Queued regions — drag on the page to add"))
        self.queue = QListWidget()
        panel.addWidget(self.queue, 1)

        form = QFormLayout()
        self.replacement = QLineEdit()
        self.replacement.setPlaceholderText("Blank removes text; optional synthetic replacement")
        form.addRow("Replacement text", self.replacement)
        panel.addLayout(form)

        add = QPushButton("Add checked suggestions")
        add.clicked.connect(self.add_checked)
        panel.addWidget(add)
        remove = QPushButton("Remove selected queued region")
        remove.clicked.connect(self.remove_selected)
        panel.addWidget(remove)
        export = QPushButton("Permanently redact and export…")
        export.clicked.connect(self.export_pdf)
        panel.addWidget(export)
        check = QPushButton("Check parser compatibility…")
        check.clicked.connect(self.check_parser)
        panel.addWidget(check)
        panel.addWidget(QLabel(
            "Redactions remove underlying content; they are not overlays. "
            "Inspect every exported page before sharing."
        ))

    def open_pdf(self):
        name, _ = QFileDialog.getOpenFileName(self, "Open statement PDF", "", "PDF (*.pdf)")
        if not name:
            return
        try:
            self.source = Path(name)
            count, self.suggestions = inspect_pdf(self.source)
            self.page.blockSignals(True)
            self.page.setMaximum(max(1, count))
            self.page.setValue(1)
            self.page.blockSignals(False)
            self.matches.clear()
            for match in self.suggestions:
                item = QListWidgetItem(
                    f"Page {match.page_index + 1} · {match.label} · {match.text}"
                )
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Unchecked)
                item.setData(Qt.ItemDataRole.UserRole, match)
                self.matches.addItem(item)
            self.redactions.clear()
            self.queue.clear()
            self.status.setText(
                f"{self.source.name}: {count} pages, {len(self.suggestions)} suggestions. "
                "Detection is heuristic; manually review all pages."
            )
            self.render_page()
        except Exception as exc:
            QMessageBox.critical(self, "Open failed", str(exc))

    def render_page(self, *_):
        if self.source is None:
            return
        with fitz.open(self.source) as doc:
            page = doc[self.page.value() - 1]
            pix = page.get_pixmap(matrix=fitz.Matrix(self.scale, self.scale), alpha=False)
            image = QPixmap()
            image.loadFromData(pix.tobytes("png"))
            self.page_width, self.page_height = page.rect.width, page.rect.height
            self.pix_width, self.pix_height = pix.width, pix.height
        self.view.show_pixmap(image)
        self.draw_regions()

    def draw_regions(self):
        index = self.page.value() - 1
        sx, sy = self.pix_width / self.page_width, self.pix_height / self.page_height
        for match in self.suggestions:
            if match.page_index == index:
                r = match.rect
                self.view.scene().addRect(
                    QRectF(r.x0*sx, r.y0*sy, r.width*sx, r.height*sy),
                    QPen(QColor("#f59e0b"), 1, Qt.PenStyle.DashLine),
                )
        for item in self.redactions:
            if item.page_index == index:
                r = item.rect
                self.view.scene().addRect(
                    QRectF(r.x0*sx, r.y0*sy, r.width*sx, r.height*sy),
                    QPen(QColor("#e11d48"), 2),
                )

    def add_region(self, rect):
        sx, sy = self.page_width / self.pix_width, self.page_height / self.pix_height
        pdf_rect = fitz.Rect(rect.left()*sx, rect.top()*sy, rect.right()*sx, rect.bottom()*sy)
        self.redactions.append(Redaction(self.page.value()-1, pdf_rect, self.replacement.text()))
        self.queue.addItem(f"Page {self.page.value()} · manual region")
        self.render_page()

    def add_checked(self):
        count = 0
        for i in range(self.matches.count()):
            row = self.matches.item(i)
            if row.checkState() == Qt.CheckState.Checked:
                match = row.data(Qt.ItemDataRole.UserRole)
                self.redactions.append(
                    Redaction(match.page_index, match.rect, self.replacement.text())
                )
                self.queue.addItem(f"Page {match.page_index+1} · {match.label}")
                row.setCheckState(Qt.CheckState.Unchecked)
                count += 1
        self.status.setText(f"Queued {count} suggested region(s).")
        self.render_page()

    def remove_selected(self):
        row = self.queue.currentRow()
        if row >= 0:
            self.redactions.pop(row)
            self.queue.takeItem(row)
            self.render_page()

    def export_pdf(self):
        if self.source is None or not self.redactions:
            QMessageBox.information(self, "Nothing selected", "Open a PDF and queue regions first.")
            return
        target, _ = QFileDialog.getSaveFileName(
            self, "Export redacted PDF",
            str(self.source.with_name(self.source.stem + "-redacted.pdf")), "PDF (*.pdf)",
        )
        if not target:
            return
        try:
            removed = redact_pdf(self.source, target, self.redactions)
            QMessageBox.information(
                self, "Export complete",
                f"Saved: {target}\nVerified {len(removed)} text region(s) are no longer "
                "extractable. This is not a privacy certification.",
            )
        except Exception as exc:
            QMessageBox.critical(self, "Export failed", str(exc))

    def check_parser(self):
        target, _ = QFileDialog.getOpenFileName(
            self, "Select exported PDF", str(self.source.parent if self.source else Path.cwd()),
            "PDF (*.pdf)",
        )
        if not target:
            return
        try:
            from chavanni.core.ingest.parsers.cas_pdf import parse_cas_pdf

            parsed = parse_cas_pdf(Path(target).read_bytes())
            QMessageBox.information(
                self, "Parser compatibility",
                f"Parsed successfully.\nSource: {parsed.source_kind}\n"
                f"Accounts: {len(parsed.accounts)}\nTransactions: {len(parsed.events)}\n"
                f"Snapshots: {len(parsed.snapshots)}\n\n"
                "Parser success does not certify anonymisation.",
            )
        except Exception as exc:
            QMessageBox.warning(self, "Parser rejected PDF", str(exc))


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = Window()
    window.show()
    raise SystemExit(app.exec())
