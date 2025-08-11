#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LogoBatchGUI.py — GUI en PySide6 para pegar un logo en lote con ubicación exacta.

Funciones clave:
- Cargar logo (PNG/WebP/JPG con transparencia opcional)
- Elegir imágenes o carpeta completa (arrastrar/soltar soportado)
- Coordenadas X/Y en px o % (porcentaje relativo al tamaño de cada imagen)
- Escala del logo en px o % (respecto al ancho de cada imagen)
- Opacidad 0–100%
- Opción de preformatear a relación 4:5 (cover/contain) y tamaño de salida
- Color de fondo para "contain"
- Sufijo de nombre, calidad JPG, carpeta de salida
- Progreso en barra + consola integrada
- No bloquea la UI (uso de QThread)

Requisitos:
    pip install PySide6 Pillow

Ejecución:
    python LogoBatchGUI.py
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple, Optional

from PIL import Image, ImageOps

from PySide6.QtCore import Qt, QThread, Signal, QMimeData
from PySide6.QtGui import QAction, QColor, QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QFileDialog, QMessageBox, QGridLayout,
    QLabel, QLineEdit, QPushButton, QHBoxLayout, QVBoxLayout, QListWidget,
    QListWidgetItem, QSpinBox, QDoubleSpinBox, QComboBox, QCheckBox, QProgressBar,
    QTextEdit, QColorDialog
)

# --------------------------- Utilidades de imagen --------------------------- #

def load_image_rgba(path: Path) -> Image.Image:
    img = Image.open(path)
    img = ImageOps.exif_transpose(img)
    return img.convert("RGBA")


def parse_len(value: str) -> Tuple[float, str]:
    """Convierte '200px' -> (200, 'px'), '20%' -> (20, 'pct'). Números sin sufijo => px."""
    s = (value or "").strip().lower()
    if not s:
        raise ValueError("Valor vacío")
    if s.endswith("px"):
        return float(s[:-2]), "px"
    if s.endswith("%"):
        return float(s[:-1]), "pct"
    # número puro => px
    return float(s), "px"


def to_pixels(val: Tuple[float, str], ref: int) -> int:
    n, unit = val
    if unit == "px":
        return max(0, int(round(n)))
    if unit == "pct":
        return max(0, int(round((n / 100.0) * ref)))
    raise ValueError("Unidad no soportada")


def scale_logo(logo: Image.Image, base_w: int, desired: Optional[Tuple[float, str]]) -> Image.Image:
    if desired is None:
        return logo
    amount, unit = desired
    if unit == "px":
        target_w = max(1, int(round(amount)))
    elif unit == "pct":
        target_w = max(1, int(round((amount / 100.0) * base_w)))
    else:
        raise ValueError("Unidad de escala no válida")
    w, h = logo.size
    ratio = h / max(1, w)
    target_h = max(1, int(round(target_w * ratio)))
    return logo.resize((target_w, target_h), Image.LANCZOS)


def apply_opacity(logo_rgba: Image.Image, opacity01: float) -> Image.Image:
    opacity01 = min(1.0, max(0.0, float(opacity01)))
    if opacity01 >= 0.999:
        return logo_rgba
    r, g, b, a = logo_rgba.split()
    a = a.point(lambda p: int(round(p * opacity01)))
    return Image.merge("RGBA", (r, g, b, a))


def draw_fit(base: Image.Image, target_w: int, target_h: int, mode: str, bg_rgb: Tuple[int, int, int]) -> Image.Image:
    """Devuelve una nueva imagen RGBA ajustada a 4:5 con cover/contain."""
    img = base
    base_ratio = img.width / img.height
    tgt_ratio = target_w / target_h

    canvas = Image.new("RGBA", (target_w, target_h), bg_rgb + (255,))

    if mode == "none":
        # redimensiona directamente a tamaño objetivo (manteniendo proporción por altura o anchura?)
        # Aquí mantenemos proporción: usamos contain por defecto si llega a none, pero sin relleno de color se verá con bg
        mode = "contain"

    if mode == "contain":
        if base_ratio > tgt_ratio:
            draw_w = target_w
            draw_h = int(round(draw_w / base_ratio))
            off_x, off_y = 0, (target_h - draw_h) // 2
        else:
            draw_h = target_h
            draw_w = int(round(draw_h * base_ratio))
            off_x, off_y = (target_w - draw_w) // 2, 0
        resized = img.resize((draw_w, draw_h), Image.LANCZOS).convert("RGBA")
        canvas.paste(resized, (off_x, off_y), resized)
        return canvas

    if mode == "cover":
        if base_ratio > tgt_ratio:
            # imagen más ancha -> ajustar por alto
            draw_h = target_h
            draw_w = int(round(base_ratio * draw_h))
            off_x, off_y = (target_w - draw_w) // 2, 0
        else:
            draw_w = target_w
            draw_h = int(round(draw_w / base_ratio))
            off_x, off_y = 0, (target_h - draw_h) // 2
        resized = img.resize((draw_w, draw_h), Image.LANCZOS).convert("RGBA")
        # recorte centrado al canvas
        canvas.paste(resized, (off_x, off_y))
        return canvas

    raise ValueError("Modo de ajuste desconocido")


# ------------------------------ Worker en hilo ------------------------------ #

@dataclass
class JobParams:
    logo_path: Path
    out_dir: Path
    suffix: str
    jpg_quality: int
    x_str: str
    y_str: str
    scale_str: str
    opacity_pct: int
    fit_mode: str  # 'none' | 'contain' | 'cover'
    target_size: Tuple[int, int]  # (w, h)
    bg_color: Tuple[int, int, int]  # (r, g, b)
    inputs: List[Path]


class Worker(QThread):
    progress = Signal(int)          # 0..100
    log = Signal(str)
    finished = Signal(int, int)     # ok, bad

    def __init__(self, params: JobParams):
        super().__init__()
        self.p = params

    def run(self):
        ok = 0
        bad = 0
        try:
            logo = load_image_rgba(self.p.logo_path)
        except Exception as e:
            self.log.emit(f"❌ No se pudo cargar el logo: {e}")
            self.finished.emit(0, len(self.p.inputs))
            return

        # Preparse de campos
        try:
            x_val = parse_len(self.p.x_str)
            y_val = parse_len(self.p.y_str)
            scale_val = parse_len(self.p.scale_str) if self.p.scale_str.strip() else None
        except Exception as e:
            self.log.emit(f"❌ Error en parámetros X/Y/scale: {e}")
            self.finished.emit(0, len(self.p.inputs))
            return

        n = max(1, len(self.p.inputs))
        for i, img_path in enumerate(self.p.inputs, start=1):
            try:
                base = load_image_rgba(img_path)
                W, H = base.size

                # Ajuste a 4:5 si corresponde
                if self.p.fit_mode in ("contain", "cover"):
                    w_out, h_out = self.p.target_size
                    fitted = draw_fit(base, w_out, h_out, self.p.fit_mode, self.p.bg_color)
                else:
                    fitted = base
                    w_out, h_out = W, H

                # Escalado logo según ancho de salida
                scaled = scale_logo(logo, w_out, scale_val)
                scaled = apply_opacity(scaled, self.p.opacity_pct / 100.0)

                # Coordenadas en la imagen de salida
                x_px = to_pixels(x_val, w_out)
                y_px = to_pixels(y_val, h_out)

                # Componer
                composed = fitted.copy()
                composed.alpha_composite(scaled, dest=(x_px, y_px))

                # Guardado
                self.p.out_dir.mkdir(parents=True, exist_ok=True)
                stem, ext = img_path.stem, img_path.suffix.lower()
                # Mantener extensión cuando sea posible; si RGBA y se pide JPG, convertir a RGB
                out_ext = ext if ext in (".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff") else ".png"
                out_name = f"{stem}{self.p.suffix}{out_ext}"
                out_path = self.p.out_dir / out_name

                if out_path.suffix.lower() in (".jpg", ".jpeg"):
                    composed.convert("RGB").save(out_path, quality=max(1, min(self.p.jpg_quality, 95)))
                else:
                    composed.save(out_path)

                ok += 1
                self.log.emit(f"✅ {img_path} -> {out_path}")
            except Exception as e:
                bad += 1
                self.log.emit(f"❌ Error con {img_path}: {e}")

            self.progress.emit(int(round(i / n * 100)))

        self.finished.emit(ok, bad)


# ----------------------------------- UI ------------------------------------ #

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Pegar logo en lote · 4:5 opcional")
        self.setAcceptDrops(True)
        cw = QWidget()
        self.setCentralWidget(cw)

        grid = QGridLayout(cw)
        row = 0

        # Logo
        self.logo_edit = QLineEdit()
        btn_logo = QPushButton("Elegir logo…")
        btn_logo.clicked.connect(self.pick_logo)
        grid.addWidget(QLabel("Logo (PNG con transparencia recomendado)"), row, 0)
        grid.addWidget(self.logo_edit, row, 1)
        grid.addWidget(btn_logo, row, 2)
        row += 1

        # Imágenes
        self.list_in = QListWidget()
        self.list_in.setSelectionMode(QListWidget.ExtendedSelection)
        btn_imgs = QPushButton("Añadir imágenes…")
        btn_imgs.clicked.connect(self.pick_images)
        btn_dir = QPushButton("Añadir carpeta…")
        btn_dir.clicked.connect(self.pick_dir)
        grid.addWidget(QLabel("Entradas (arrastra/ suelta archivos o carpetas)"), row, 0)
        grid.addWidget(self.list_in, row, 1)
        lay_btns = QHBoxLayout(); lay_btns.addWidget(btn_imgs); lay_btns.addWidget(btn_dir)
        grid.addLayout(lay_btns, row, 2)
        row += 1

        # Coordenadas / escala / opacidad
        self.x_edit = QLineEdit("60px")
        self.y_edit = QLineEdit("60px")
        self.scale_edit = QLineEdit("20%")
        self.opacity_spin = QSpinBox(); self.opacity_spin.setRange(0, 100); self.opacity_spin.setValue(100)

        grid.addWidget(QLabel("X (px o %)"), row, 0)
        grid.addWidget(self.x_edit, row, 1)
        grid.addWidget(QLabel("Opacidad %"), row, 2)
        grid.addWidget(self.opacity_spin, row, 3)
        row += 1
        grid.addWidget(QLabel("Y (px o %)"), row, 0)
        grid.addWidget(self.y_edit, row, 1)
        grid.addWidget(QLabel("Escala del logo (ancho: px o %)"), row, 2)
        grid.addWidget(self.scale_edit, row, 3)
        row += 1

        # Formateo 4:5 opcional
        self.fit_mode = QComboBox(); self.fit_mode.addItems(["none", "contain", "cover"])
        self.size_combo = QComboBox(); self.size_combo.addItems(["1080x1350", "1200x1500", "1440x1800", "Original"])
        self.bg_btn = QPushButton("Fondo…")
        self.bg_color = QColor("white")
        self.bg_btn.clicked.connect(self.pick_bg)

        grid.addWidget(QLabel("Ajuste salida (4:5)"), row, 0)
        grid.addWidget(self.fit_mode, row, 1)
        grid.addWidget(QLabel("Tamaño salida"), row, 2)
        grid.addWidget(self.size_combo, row, 3)
        row += 1
        grid.addWidget(QLabel("Color de fondo (para contain)"), row, 0)
        grid.addWidget(self.bg_btn, row, 1)
        row += 1

        # Salida
        self.out_dir_edit = QLineEdit(str(Path.cwd() / "salida"))
        btn_out = QPushButton("Elegir…"); btn_out.clicked.connect(self.pick_outdir)
        self.suffix_edit = QLineEdit("_logo")
        self.quality_spin = QSpinBox(); self.quality_spin.setRange(1, 95); self.quality_spin.setValue(92)

        grid.addWidget(QLabel("Carpeta de salida"), row, 0)
        grid.addWidget(self.out_dir_edit, row, 1)
        grid.addWidget(btn_out, row, 2)
        row += 1
        grid.addWidget(QLabel("Sufijo nombre"), row, 0)
        grid.addWidget(self.suffix_edit, row, 1)
        grid.addWidget(QLabel("Calidad JPG"), row, 2)
        grid.addWidget(self.quality_spin, row, 3)
        row += 1

        # Proceso
        self.btn_run = QPushButton("Procesar")
        self.btn_run.clicked.connect(self.run_job)
        self.bar = QProgressBar(); self.bar.setRange(0, 100); self.bar.setValue(0)
        grid.addWidget(self.btn_run, row, 0)
        grid.addWidget(self.bar, row, 1, 1, 3)
        row += 1

        # Log
        self.log = QTextEdit(); self.log.setReadOnly(True)
        grid.addWidget(QLabel("Registro"), row, 0)
        grid.addWidget(self.log, row, 1, 1, 3)
        row += 1

        # Menú simple
        about = QAction("Acerca de", self)
        about.triggered.connect(lambda: QMessageBox.information(self, "Acerca de",
            "Pegar logo en lote\n\nCoordenadas en px/% • 4:5 opcional (contain/cover)\n© 2025"))
        self.menuBar().addAction(about)

    # --- Handlers de UI --- #
    def pick_logo(self):
        fn, _ = QFileDialog.getOpenFileName(self, "Elegir logo", str(Path.cwd()), "Imágenes (*.png *.jpg *.jpeg *.webp *.tif *.tiff)")
        if fn:
            self.logo_edit.setText(fn)

    def pick_images(self):
        fns, _ = QFileDialog.getOpenFileNames(self, "Elegir imágenes", str(Path.cwd()), "Imágenes (*.png *.jpg *.jpeg *.webp *.tif *.tiff)")
        for fn in fns:
            self.list_in.addItem(fn)

    def pick_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Elegir carpeta")
        if d:
            for ext in ("*.png","*.jpg","*.jpeg","*.webp","*.tif","*.tiff"):
                for p in Path(d).rglob(ext):
                    self.list_in.addItem(str(p))

    def pick_outdir(self):
        d = QFileDialog.getExistingDirectory(self, "Elegir carpeta de salida")
        if d:
            self.out_dir_edit.setText(d)

    def pick_bg(self):
        c = QColorDialog.getColor(self.bg_color, self, "Elegir color de fondo")
        if c.isValid():
            self.bg_color = c
            self.bg_btn.setStyleSheet(f"background: {c.name()};")

    # Drag & Drop
    def dragEnterEvent(self, e: QDragEnterEvent):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()
        else:
            e.ignore()

    def dropEvent(self, e: QDropEvent):
        md: QMimeData = e.mimeData()
        if not md.hasUrls():
            return
        for url in md.urls():
            p = Path(url.toLocalFile())
            if p.is_dir():
                for ext in ("*.png","*.jpg","*.jpeg","*.webp","*.tif","*.tiff"):
                    for fp in p.rglob(ext):
                        self.list_in.addItem(str(fp))
            else:
                self.list_in.addItem(str(p))

    def run_job(self):
        logo_path = Path(self.logo_edit.text().strip())
        if not logo_path.exists():
            QMessageBox.warning(self, "Logo", "Selecciona un archivo de logo válido.")
            return

        items = [self.list_in.item(i).text() for i in range(self.list_in.count())]
        inputs = [Path(x) for x in items if Path(x).exists()]
        if not inputs:
            QMessageBox.warning(self, "Entradas", "Añade al menos una imagen/carpeta.")
            return

        out_dir = Path(self.out_dir_edit.text().strip())
        if not out_dir:
            QMessageBox.warning(self, "Salida", "Define una carpeta de salida.")
            return

        suffix = self.suffix_edit.text().strip() or "_logo"
        quality = int(self.quality_spin.value())

        x_str = self.x_edit.text().strip()
        y_str = self.y_edit.text().strip()
        scale_str = self.scale_edit.text().strip()
        opacity_pct = int(self.opacity_spin.value())

        fit_mode = self.fit_mode.currentText()
        size_txt = self.size_combo.currentText()
        if size_txt == "Original":
            target_size = (0, 0)
            fit_mode = "none"
        else:
            w, h = map(int, size_txt.split("x"))
            target_size = (w, h)

        bg = (self.bg_color.red(), self.bg_color.green(), self.bg_color.blue())

        params = JobParams(
            logo_path=logo_path,
            out_dir=out_dir,
            suffix=suffix,
            jpg_quality=quality,
            x_str=x_str,
            y_str=y_str,
            scale_str=scale_str,
            opacity_pct=opacity_pct,
            fit_mode=fit_mode,
            target_size=target_size if target_size != (0, 0) else (0, 0),
            bg_color=bg,
            inputs=inputs,
        )

        # Arranca worker
        self.btn_run.setEnabled(False)
        self.bar.setValue(0)
        self.log.clear()
        self.worker = Worker(params)
        self.worker.progress.connect(self.bar.setValue)
        self.worker.log.connect(self.log.append)
        self.worker.finished.connect(self.on_finished)
        self.worker.start()

    def on_finished(self, ok: int, bad: int):
        self.btn_run.setEnabled(True)
        self.log.append(f"\nTerminado. Éxitos: {ok} | Errores/Omitidos: {bad}")


def main():
    app = QApplication(sys.argv)
    w = MainWindow()
    w.resize(980, 680)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
