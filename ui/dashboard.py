"""Desktop shell and history cards for PZ Manager."""
from pathlib import Path
from PyQt5.QtCore import Qt, QPointF
from PyQt5.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap, QLinearGradient
from PyQt5.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from core.translations import get_language

STATIC = Path(__file__).resolve().parents[1] / 'web' / 'static'


class Banner(QFrame):
    def __init__(self):
        super().__init__()
        self.image = QPixmap(str(STATIC / 'background.jpg'))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(0, 0, self.width(), self.height(), 13, 13)
        painter.setClipPath(path)
        if not self.image.isNull():
            pix = self.image.scaled(self.size(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            painter.drawPixmap((self.width()-pix.width())//2, (self.height()-pix.height())//2, pix)
        shade = QLinearGradient(0, 0, self.width(), 0)
        shade.setColorAt(0, QColor('#f2101d21'))
        shade.setColorAt(1, QColor('#77081014'))
        painter.fillPath(path, shade)


class Metric(QFrame):
    def __init__(self, title, color):
        super().__init__()
        self.setObjectName('metric')
        self.points = []
        self.color = QColor(color)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(15, 10, 15, 10)
        layout.setSpacing(4)
        layout.addWidget(QLabel(title))
        self.value = QLabel('—')
        self.value.setObjectName('reading')
        layout.addWidget(self.value)

    def record(self, text, number=None):
        self.value.setText(text)
        if number is not None:
            self.points = (self.points + [number])[-32:]
            self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        if len(self.points) < 2 or self.width() < 191:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(self.color, 2))
        top = max(1, max(self.points))
        points = [QPointF(self.width()-14-i*2, self.height()-13-v*26/top)
                  for i, v in enumerate(reversed(self.points))]
        for a, b in zip(points, points[1:]):
            p.drawLine(a, b)


def add_metrics(window, layout):
    row = QHBoxLayout()
    labels = ('Игроки', 'CPU · система', 'ОЗУ сервера', 'Время работы') if get_language() == 'ru' else (
        'Players', 'Host CPU', 'Server RAM', 'Uptime')
    window.readings = []
    for title, color in zip(labels, ('#55e5ae', '#79baff', '#b199ff', '#55e5ae')):
        card = Metric(title, color)
        row.addWidget(card, 1)
        window.readings.append(card)
    layout.addLayout(row)


def sidebar(window, heading):
    rail = QFrame()
    rail.setObjectName('rail')
    rail.setFixedWidth(182)
    col = QVBoxLayout(rail)
    col.setContentsMargins(10, 16, 10, 15)
    col.setSpacing(5)
    brand = QLabel('<b style="color:#55e5ae;font-size:23px"><i>PZ</i></b>  <b>Manager</b>  2.0.1')
    brand.setAlignment(Qt.AlignCenter)
    col.addWidget(brand)
    col.addSpacing(30)
    ru = get_language() == 'ru'
    labels = ['Обзор','Настройки','Песочница','Моды','Установка','Карта','Копии'] if ru else [
        'Overview','Settings','Sandbox','Mods','Installation','Map','Backups']
    icons = ['server','settings','sandbox','mods','install','map','backups']
    buttons = {}
    for i in [0, 1, 2, 3, 5, 6, 4]:
        if i == 6:
            col.addSpacing(23)
        b = QPushButton(QIcon(str(STATIC / (icons[i]+'.svg'))), '  '+labels[i])
        b.setCursor(Qt.PointingHandCursor)
        if i == 6:
            from ui.dialogs import DialogsMixin
            b.clicked.connect(lambda: DialogsMixin.open_backup_manager(window))
        else:
            b.setCheckable(True)
            b.clicked.connect(lambda checked, idx=i: window.tabs.setCurrentIndex(idx))
            buttons[i] = b
        col.addWidget(b)
    col.addStretch()
    col.addWidget(QLabel('  DESKTOP   /   2.0.1'))
    def sync(index):
        heading.setText(labels[index])
        for idx, button in buttons.items():
            button.setChecked(idx == index)
    window.tabs.currentChanged.connect(sync)
    for idx, button in buttons.items():
        button.clicked.connect(lambda checked: sync(window.tabs.currentIndex()))
    sync(window.tabs.currentIndex())
    return rail
