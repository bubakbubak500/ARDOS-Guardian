"""Station map: where this station is, and where the ones it hears are.

Drawn with QPainter on an equirectangular projection. That is a deliberate
choice over embedding a web map: Leaflet in QtWebEngine would add roughly
150 MB to a 41 MB installer for a picture we can draw ourselves, and it would
want a network the whole point of ARDOS is to survive without.

The map is useful with **no map data at all** -- a graticule, the stations,
and the bearing and distance to each is most of what an operator wants from
it. An offline raster background is a layer to add later, never a thing the
window depends on.
"""

from __future__ import annotations

import math
from collections import deque
from pathlib import Path
import time

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontMetricsF,
    QPainter,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QLineEdit,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..i18n import dual, tr
from .dispatch_theme import is_dispatch, space_dialog
from ..location import LocationFailure, LocationFix, LocationSource
from ..message import Folder, Status
from .alerts import alert_headline
from .mail_workspace import ComposeDialog
from .location import IcomGpsRequest, WindowsLocationRequest
from .map_tiles import (
    SOURCES,
    TILE_PIXELS,
    TileCache,
    TileSource,
    application_maps_directory,
    discover_local_tile_source,
    tile_for,
    tiles_for_bounds,
)
from .map_tools import destination_point, locator_cells
from .window_geometry import fit_dialog_to_screen
from ..radio.icom_gps import same_serial_port
from ..radio.usb_serial import list_serial_ports, port_device
from ..routing import (
    MAX_LOCATOR_CHARS,
    distance_bearing,
    from_locator,
    is_locator,
    locator_bounds,
    to_locator,
)

MIN_DEGREES_ACROSS = 0.02       # ~2 km wide; finer than any locator square
MAX_DEGREES_ACROSS = 360.0
DEFAULT_DEGREES_ACROSS = 8.0    # a comfortable regional view
# A lone station has no span to fit, and framing it at the old floor gave a
# view 57 km wide -- technically correct and useless. Show it some country.
MIN_FIT_DEGREES = 2.0
MERCATOR_LIMIT = 85.05112878     # where the projection runs to infinity
MAX_TILES_PER_DRAW = 400         # a zoomed-out view must not ask for thousands
MAX_TILES_IN_FLIGHT = 8          # polite to a service given away for free
MAX_PREFETCH_IN_FLIGHT = 4
MAX_PREFETCH_TILES = 750
PREFETCH_PACE_MS = 150
# An alert stops pulsing on the map after this long; the banner and the log
# keep the history. Matches what the notifier considers worth interrupting for.
ALERT_MAP_WINDOW = 900.0
PULSE_INTERVAL_MS = 200


class MapCanvas(QWidget):
    """Pans, zooms, and reports where the operator clicked."""

    picked = Signal(float, float)          # latitude, longitude
    station_picked = Signal(str)           # callsign
    measurement_changed = Signal(str)
    prefetch_progress = Signal(int, int)
    prefetch_finished = Signal(bool, int)  # cancelled, errors

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        # The map is useful in a compact splitter as well as a full dialog.
        # Keep a small readable canvas floor; the top-level window decides how
        # much of the available work area it can use.
        self.setMinimumSize(260, 180)
        self.setMouseTracking(True)
        self.grabGesture(Qt.GestureType.PinchGesture)
        self._pinch_total = 1.0
        self.center = (49.8, 15.5)          # lat, lon
        self.degrees_across = DEFAULT_DEGREES_ACROSS
        self.picking = False
        self.own_grid = ""
        self.preview_grid = ""
        self.stations: list[tuple[str, str, float]] = []   # call, grid, age
        self.station_states: dict[str, str] = {}
        self.selected_callsign = ""
        self.locator_grid_chars = 0
        self.range_rings = False
        self.status_colours = True
        self.measuring = False
        self.measure_start: tuple[float, float] | None = None
        self.measure_end: tuple[float, float] | None = None
        self.links: list[tuple[str, str, str]] = []  # call, grid, mail activity
        # Relay paths mail actually travelled: each chain is the mapped grids
        # of consecutive hops, origin first, this station last.
        self.chains: list[tuple[str, ...]] = []
        # Grids of stations that originated an alert still worth interrupting
        # for; painted as a pulsing ring, so the geography of the emergency is
        # one glance, not a callsign lookup.
        self.alert_grids: list[str] = []
        self._drag_from: QPointF | None = None
        self._dragged = False
        self.source: TileSource | None = None
        self._source_generation = 0
        self._cache: TileCache | None = None
        self._pixmaps: dict[tuple[int, int, int], QPixmap] = {}
        self._pending: set[tuple[int, int, int]] = set()
        self._missing: set[tuple[int, int, int]] = set()
        self._network = QNetworkAccessManager(self)
        self._network.finished.connect(self._tile_arrived)
        self._prefetch_network = QNetworkAccessManager(self)
        self._prefetch_network.finished.connect(self._prefetch_arrived)
        self._prefetch_queue: deque[tuple[int, int, int]] = deque()
        self._prefetch_pending: set[tuple[int, int, int]] = set()
        self._prefetch_total = 0
        self._prefetch_done = 0
        self._prefetch_errors = 0
        self._prefetch_cancelled = False
        self._prefetch_active = False

    # --- tiles ------------------------------------------------------------ #
    def set_source(self, source: TileSource | None) -> None:
        self.cancel_prefetch()
        self._source_generation += 1
        for reply in self._network.findChildren(QNetworkReply):
            if reply.isRunning():
                reply.abort()
        self._pending.clear()
        if self._cache is not None:
            self._cache.close()
            self._cache = None
        self.source = source
        self._pixmaps.clear()
        self._missing.clear()
        if source is not None and not source.is_local:
            self._cache = TileCache(source)
        self.update()

    @property
    def cache(self) -> TileCache | None:
        return self._cache

    def tile_zoom(self) -> int:
        """The tile level whose pixels come closest to the screen's."""
        if self.source is None:
            return 0
        scale = self.pixels_per_world()
        zoom = int(round(math.log2(max(scale, 1.0) / TILE_PIXELS)))
        return max(0, min(zoom, self.source.max_zoom))

    def _draw_tiles(self, painter: QPainter) -> None:
        if self.source is None:
            return
        zoom = self.tile_zoom()
        count = 2 ** zoom
        scale = self.pixels_per_world()
        size = scale / count                    # on-screen size of one tile
        if size <= 0:
            return
        north_west = self.to_position(QPointF(0, 0))
        south_east = self.to_position(QPointF(self.width(), self.height()))
        first_x, first_y = tile_for(north_west[0], north_west[1], zoom)
        last_x, last_y = tile_for(south_east[0], south_east[1], zoom)
        # A view wider than the world would otherwise ask for thousands.
        if (last_x - first_x + 1) * (last_y - first_y + 1) > MAX_TILES_PER_DRAW:
            return
        origin_x = self.world_x(self.center[1]) * scale - self.width() / 2
        origin_y = self.world_y(self.center[0]) * scale - self.height() / 2
        for x in range(first_x, last_x + 1):
            for y in range(first_y, last_y + 1):
                pixmap = self._tile(zoom, x, y)
                if pixmap is None:
                    continue
                painter.drawPixmap(
                    QRectF(x * size - origin_x, y * size - origin_y, size, size),
                    pixmap,
                    QRectF(0, 0, pixmap.width(), pixmap.height()),
                )

    def _tile(self, zoom: int, x: int, y: int) -> QPixmap | None:
        key = (zoom, x, y)
        if key in self._pixmaps:
            return self._pixmaps[key]
        if key in self._missing or self.source is None:
            return None
        if self.source.is_local:
            path = self.source.tile_path(zoom, x, y)
            pixmap = (
                QPixmap(str(path))
                if path is not None and path.is_file()
                else QPixmap()
            )
            if pixmap.isNull():
                self._missing.add(key)
                return None
            self._pixmaps[key] = pixmap
            return pixmap
        if self._cache is None:
            return None
        data = self._cache.get(zoom, x, y)
        if data is not None:
            pixmap = QPixmap()
            if pixmap.loadFromData(data):
                self._pixmaps[key] = pixmap
                return pixmap
            self._missing.add(key)
            return None
        self._request(key)
        return None

    def _request(self, key: tuple[int, int, int]) -> None:
        """Ask for one tile, on demand only.

        The automatic path only asks for what is on screen. Deliberate offline
        saving is a separate, bounded path restricted to the visible ČÚZK area.
        """
        if key in self._pending or len(self._pending) >= MAX_TILES_IN_FLIGHT:
            return
        if self.source is None:
            return
        if self.source.is_local:
            return
        zoom, x, y = key
        request = QNetworkRequest(QUrl(self.source.tile_url(zoom, x, y)))
        request.setHeader(
            QNetworkRequest.KnownHeaders.UserAgentHeader,
            f"Guardian/{__version__} (ARDOS emergency messaging)",
        )
        request.setAttribute(
            QNetworkRequest.Attribute.User,
            f"{self._source_generation}/{zoom}/{x}/{y}",
        )
        self._pending.add(key)
        self._network.get(request)

    def _tile_arrived(self, reply) -> None:
        try:
            coordinates = reply.request().attribute(QNetworkRequest.Attribute.User)
            generation, zoom, x, y = (
                int(part) for part in str(coordinates).split("/")
            )
            key = (zoom, x, y)
            self._pending.discard(key)
            if generation != self._source_generation:
                return
            if reply.error() != reply.error().NoError:
                self._missing.add(key)
                return
            data = bytes(reply.readAll())
            pixmap = QPixmap()
            if not data or not pixmap.loadFromData(data):
                self._missing.add(key)
                return
            if self._cache is not None:
                self._cache.put(zoom, x, y, data)
            self._pixmaps[key] = pixmap
            self.update()
        finally:
            reply.deleteLater()

    def visible_bounds(self) -> tuple[float, float, float, float]:
        north, west = self.to_position(QPointF(0, 0))
        south, east = self.to_position(QPointF(self.width(), self.height()))
        return south, west, north, east

    def offline_plan(
        self, minimum_zoom: int, maximum_zoom: int
    ) -> list[tuple[int, int, int]]:
        if self.source is None:
            return []
        south, west, north, east = self.visible_bounds()
        return tiles_for_bounds(
            south,
            west,
            north,
            east,
            minimum_zoom,
            maximum_zoom,
            source=self.source,
            limit=MAX_PREFETCH_TILES,
        )

    def missing_tiles(
        self, keys: list[tuple[int, int, int]]
    ) -> list[tuple[int, int, int]]:
        if self._cache is None:
            return []
        return [key for key in keys if not self._cache.contains(*key)]

    def start_prefetch(self, keys: list[tuple[int, int, int]]) -> None:
        if self.source is None or self._cache is None or self._prefetch_active:
            return
        self._prefetch_queue = deque(self.missing_tiles(keys))
        self._prefetch_total = len(self._prefetch_queue)
        self._prefetch_done = 0
        self._prefetch_errors = 0
        self._prefetch_cancelled = False
        self._prefetch_active = True
        self.prefetch_progress.emit(0, self._prefetch_total)
        if not self._prefetch_queue:
            self._finish_prefetch()
            return
        self._pump_prefetch()

    def _pump_prefetch(self) -> None:
        if not self._prefetch_active or self._prefetch_cancelled:
            return
        while (
            self._prefetch_queue
            and len(self._prefetch_pending) < MAX_PREFETCH_IN_FLIGHT
        ):
            key = self._prefetch_queue.popleft()
            zoom, x, y = key
            request = QNetworkRequest(QUrl(self.source.tile_url(zoom, x, y)))
            request.setHeader(
                QNetworkRequest.KnownHeaders.UserAgentHeader,
                f"Guardian/{__version__} (ARDOS offline field map)",
            )
            request.setAttribute(
                QNetworkRequest.Attribute.User, f"{zoom}/{x}/{y}"
            )
            self._prefetch_pending.add(key)
            self._prefetch_network.get(request)

    def _prefetch_arrived(self, reply) -> None:
        try:
            coordinates = reply.request().attribute(QNetworkRequest.Attribute.User)
            zoom, x, y = (int(part) for part in str(coordinates).split("/"))
            key = (zoom, x, y)
            self._prefetch_pending.discard(key)
            if not self._prefetch_cancelled:
                if reply.error() == QNetworkReply.NetworkError.NoError:
                    data = bytes(reply.readAll())
                    pixmap = QPixmap()
                    if data and pixmap.loadFromData(data) and self._cache is not None:
                        if self._cache.put(zoom, x, y, data):
                            self._pixmaps[key] = pixmap
                        else:
                            self._prefetch_errors += 1
                    else:
                        self._prefetch_errors += 1
                else:
                    self._prefetch_errors += 1
                self._prefetch_done += 1
                self.prefetch_progress.emit(
                    self._prefetch_done, self._prefetch_total
                )
        finally:
            reply.deleteLater()
        if self._prefetch_cancelled and not self._prefetch_pending:
            self._finish_prefetch()
        elif not self._prefetch_queue and not self._prefetch_pending:
            self._finish_prefetch()
        else:
            QTimer.singleShot(PREFETCH_PACE_MS, self._pump_prefetch)

    def cancel_prefetch(self) -> None:
        if not self._prefetch_active:
            return
        self._prefetch_cancelled = True
        self._prefetch_queue.clear()
        for reply in self._prefetch_network.findChildren(QNetworkReply):
            if reply.isRunning():
                reply.abort()
        if not self._prefetch_pending:
            self._finish_prefetch()

    def _finish_prefetch(self) -> None:
        if not self._prefetch_active:
            return
        cancelled = self._prefetch_cancelled
        errors = self._prefetch_errors
        self._prefetch_active = False
        self._prefetch_queue.clear()
        self._prefetch_pending.clear()
        self.update()
        self.prefetch_finished.emit(cancelled, errors)

    # --- projection ---------------------------------------------------- #
    # Web Mercator, in the slippy-map convention where the whole world is a
    # unit square. Not a cosmetic choice: the raster background is served in
    # exactly this projection, and drawing it under stations plotted in any
    # other would put the two out of register -- on a map used to find people,
    # an unacceptable kind of wrong.
    @staticmethod
    def world_x(longitude: float) -> float:
        return (longitude + 180.0) / 360.0

    @staticmethod
    def world_y(latitude: float) -> float:
        latitude = min(max(latitude, -MERCATOR_LIMIT), MERCATOR_LIMIT)
        return (
            1.0 - math.asinh(math.tan(math.radians(latitude))) / math.pi
        ) / 2.0

    @staticmethod
    def longitude_at(world_x: float) -> float:
        return world_x * 360.0 - 180.0

    @staticmethod
    def latitude_at(world_y: float) -> float:
        return math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * world_y))))

    def pixels_per_world(self) -> float:
        """Pixels the whole world would span at the current zoom."""
        return self.width() * 360.0 / max(self.degrees_across, MIN_DEGREES_ACROSS)

    def to_screen(self, latitude: float, longitude: float) -> QPointF:
        scale = self.pixels_per_world()
        return QPointF(
            self.width() / 2
            + (self.world_x(longitude) - self.world_x(self.center[1])) * scale,
            self.height() / 2
            + (self.world_y(latitude) - self.world_y(self.center[0])) * scale,
        )

    def to_position(self, point: QPointF) -> tuple[float, float]:
        scale = self.pixels_per_world()
        world_x = self.world_x(self.center[1]) + (point.x() - self.width() / 2) / scale
        world_y = self.world_y(self.center[0]) + (point.y() - self.height() / 2) / scale
        return (
            self.latitude_at(min(max(world_y, 0.0), 1.0)),
            (self.longitude_at(world_x) + 180.0) % 360.0 - 180.0,
        )

    # --- interaction ---------------------------------------------------- #
    def mousePressEvent(self, event) -> None:
        self._drag_from = QPointF(event.position())
        self._dragged = False

    def mouseMoveEvent(self, event) -> None:
        if self._drag_from is None:
            return
        delta = QPointF(event.position()) - self._drag_from
        if abs(delta.x()) + abs(delta.y()) < 3 and not self._dragged:
            return
        self._dragged = True
        scale = self.pixels_per_world()
        world_x = self.world_x(self.center[1]) - delta.x() / scale
        world_y = min(max(self.world_y(self.center[0]) - delta.y() / scale, 0.0), 1.0)
        self.center = (self.latitude_at(world_y), self.longitude_at(world_x))
        self._drag_from = QPointF(event.position())
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        # A click is a press that did not become a drag; otherwise panning the
        # map would keep moving the operator's own station around with it.
        if self.measuring and event.button() == Qt.MouseButton.RightButton:
            self.clear_measurement()
        elif self.measuring and not self._dragged:
            position = self.to_position(QPointF(event.position()))
            if self.measure_start is None or self.measure_end is not None:
                self.measure_start = position
                self.measure_end = None
                self.measurement_changed.emit(tr("map.measure_second"))
            else:
                self.measure_end = position
                distance, bearing = distance_bearing(
                    self.measure_start[0],
                    self.measure_start[1],
                    position[0],
                    position[1],
                )
                self.measurement_changed.emit(
                    tr(
                        "map.measure_result",
                        distance=f"{distance:.1f}",
                        bearing=f"{bearing:.0f}",
                    )
                )
            self.update()
        elif self.picking and not self._dragged:
            latitude, longitude = self.to_position(QPointF(event.position()))
            self.picked.emit(latitude, longitude)
        elif not self._dragged:
            callsign = self.station_at(QPointF(event.position()))
            if callsign:
                self.station_picked.emit(callsign)
        self._drag_from = None

    def set_measurement_active(self, enabled: bool) -> None:
        self.measuring = enabled
        self.setFocusPolicy(
            Qt.FocusPolicy.StrongFocus if enabled else Qt.FocusPolicy.NoFocus
        )
        if enabled:
            self.setFocus()
            self.measurement_changed.emit(tr("map.measure_first"))
        else:
            self.clear_measurement(announce=False)

    def clear_measurement(self, *, announce: bool = True) -> None:
        self.measure_start = None
        self.measure_end = None
        if announce and self.measuring:
            self.measurement_changed.emit(tr("map.measure_first"))
        self.update()

    def keyPressEvent(self, event) -> None:
        if self.measuring and event.key() == Qt.Key.Key_Escape:
            self.clear_measurement()
            return
        super().keyPressEvent(event)

    def station_at(self, point: QPointF, radius: float = 16.0) -> str:
        """Return the nearest plotted peer under a click, if there is one."""
        nearest = ""
        nearest_distance = radius
        for callsign, grid, _age in self.stations:
            try:
                latitude, longitude = from_locator(grid)
            except ValueError:
                continue
            centre = self.to_screen(latitude, longitude)
            distance = math.hypot(point.x() - centre.x(), point.y() - centre.y())
            if distance <= nearest_distance:
                nearest = callsign
                nearest_distance = distance
        return nearest

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta().y()
        steps = delta / 120.0 if delta else event.pixelDelta().y() / 120.0
        if not steps:
            event.ignore()
            return
        self.zoom_by(1.25 ** max(-20.0, min(20.0, steps)), event.position())
        event.accept()

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.NativeGesture:
            if event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
                self.zoom_by(1.0 + event.value(), event.position())
                event.accept()
                return True
        elif event.type() == QEvent.Type.Gesture:
            pinch = event.gesture(Qt.GestureType.PinchGesture)
            if pinch is not None:
                if pinch.state() == Qt.GestureState.GestureStarted:
                    self._pinch_total = 1.0
                total = pinch.totalScaleFactor()
                if total > 0:
                    anchor = self.mapFromGlobal(pinch.hotSpot()) if pinch.hasHotSpot() else None
                    self.zoom_by(total / self._pinch_total, anchor)
                    self._pinch_total = total
                if pinch.state() in (Qt.GestureState.GestureFinished, Qt.GestureState.GestureCanceled):
                    self._pinch_total = 1.0
                event.accept(pinch)
                return True
        return super().event(event)

    def zoom_by(self, factor: float, anchor: QPointF | None = None) -> None:
        """Zoom around a gesture/cursor position, with common bounds."""
        if not math.isfinite(factor) or factor <= 0:
            return
        point = QPointF(anchor) if anchor is not None else QPointF(self.width() / 2, self.height() / 2)
        before = self.pixels_per_world()
        dx, dy = point.x() - self.width() / 2, point.y() - self.height() / 2
        world_x = self.world_x(self.center[1]) + dx / before
        world_y = self.world_y(self.center[0]) + dy / before
        self.degrees_across = min(
            MAX_DEGREES_ACROSS, max(MIN_DEGREES_ACROSS, self.degrees_across / factor)
        )
        after = self.pixels_per_world()
        self.center = (
            self.latitude_at(min(1.0, max(0.0, world_y - dy / after))),
            (self.longitude_at(world_x - dx / after) + 180.0) % 360.0 - 180.0,
        )
        self.update()

    def fit(self, points: list[tuple[float, float]], margin: float = 1.25) -> None:
        """Frame every point, allowing for the shape of the window.

        The width is what `degrees_across` measures, but a north-south spread
        is limited by the *height* -- and latitude degrees are stretched by
        1/cos(lat) on top of that. Fitting to the larger of the two spans
        alone dropped Vienna and Berlin off a Prague-centred view: 4.33
        degrees of latitude asked for, 3.49 shown.
        """
        if not points:
            self.look_at(20.0, 0.0, 340.0)
            return
        # In world units both axes are directly comparable, so "does it fit"
        # is one division per axis instead of trigonometry that forgets the
        # window is wider than it is tall.
        xs = [self.world_x(point[1]) for point in points]
        ys = [self.world_y(point[0]) for point in points]
        span_x = max(max(xs) - min(xs), 1e-9)
        span_y = max(max(ys) - min(ys), 1e-9)
        scale = min(self.width() / span_x, self.height() / span_y) / margin
        across = min(
            MAX_DEGREES_ACROSS,
            max(self.width() * 360.0 / scale, MIN_FIT_DEGREES),
        )
        self.look_at(
            self.latitude_at((min(ys) + max(ys)) / 2),
            self.longitude_at((min(xs) + max(xs)) / 2),
            across,
        )

    def look_at(self, latitude: float, longitude: float, degrees: float | None = None) -> None:
        self.center = (latitude, longitude)
        if degrees is not None:
            self.degrees_across = min(
                MAX_DEGREES_ACROSS, max(MIN_DEGREES_ACROSS, degrees)
            )
        self.update()

    # --- painting -------------------------------------------------------- #
    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor("#101418"))
        self._draw_tiles(painter)
        self._draw_graticule(painter)
        self._draw_locator_grid(painter)
        self._draw_range_rings(painter)
        self._draw_measurement(painter)
        for chain in self.chains:
            self._draw_chain(painter, chain)
        for callsign, grid, activity in self.links:
            self._draw_link(painter, callsign, grid, activity)
        for callsign, grid, age in self.stations:
            self._draw_station(
                painter,
                callsign,
                grid,
                age,
                own=False,
                state=self.station_states.get(callsign, "stale"),
                selected=callsign == self.selected_callsign,
            )
        if self.own_grid:
            self._draw_station(painter, tr("map.you"), self.own_grid, 0.0, own=True)
        if self.preview_grid and self.preview_grid != self.own_grid:
            self._draw_station(
                painter,
                tr("map.detected_marker"),
                self.preview_grid,
                0.0,
                own=False,
                preview=True,
            )
        for grid in self.alert_grids:
            self._draw_alert_ring(painter, grid)
        self._draw_status_legend(painter)
        painter.end()

    def _graticule_step(self) -> float:
        """A round step giving roughly six lines across the view."""
        for step in (30.0, 10.0, 5.0, 2.0, 1.0, 0.5, 0.2, 0.1, 0.05, 0.02, 0.01):
            if self.degrees_across / step >= 4:
                return step
        return 0.01

    def _draw_graticule(self, painter: QPainter) -> None:
        step = self._graticule_step()
        painter.setPen(QPen(QColor("#243040"), 1))
        font = QFont(painter.font())
        font.setPointSizeF(max(7.0, font.pointSizeF() - 1))
        painter.setFont(font)
        south, west = self.to_position(QPointF(0, self.height()))
        north, east = self.to_position(QPointF(self.width(), 0))
        line = math.floor(west / step) * step
        while line <= east:
            x = self.to_screen(0, line).x()
            painter.drawLine(QPointF(x, 0), QPointF(x, self.height()))
            painter.drawText(QPointF(x + 3, self.height() - 4), f"{line:g}°")
            line += step
        line = math.floor(south / step) * step
        while line <= north:
            y = self.to_screen(line, 0).y()
            painter.drawLine(QPointF(0, y), QPointF(self.width(), y))
            painter.drawText(QPointF(3, y - 3), f"{line:g}°")
            line += step

    def _draw_locator_grid(self, painter: QPainter) -> None:
        if self.locator_grid_chars not in (4, 6):
            return
        south, west, north, east = self.visible_bounds()
        cells = locator_cells(
            south, west, north, east, self.locator_grid_chars, max_cells=400
        )
        if not cells:
            return
        painter.save()
        line_colour = QColor(74, 222, 255, 145)
        painter.setPen(QPen(QColor(0, 0, 0, 170), 3))
        for _locator, (cell_south, cell_west, cell_north, cell_east) in cells:
            painter.drawRect(
                QRectF(
                    self.to_screen(cell_north, cell_west),
                    self.to_screen(cell_south, cell_east),
                )
            )
        painter.setPen(QPen(line_colour, 1))
        font = QFont(painter.font())
        font.setBold(True)
        font.setPointSizeF(max(7.0, font.pointSizeF() - 1.0))
        painter.setFont(font)
        for locator, (cell_south, cell_west, cell_north, cell_east) in cells:
            rectangle = QRectF(
                self.to_screen(cell_north, cell_west),
                self.to_screen(cell_south, cell_east),
            )
            painter.drawRect(rectangle)
            if rectangle.width() < 38 or rectangle.height() < 22:
                continue
            text_bounds = QFontMetricsF(font).boundingRect(locator).adjusted(-3, -2, 3, 2)
            text_bounds.moveTopLeft(rectangle.topLeft() + QPointF(3, 3))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(0, 0, 0, 155))
            painter.drawRoundedRect(text_bounds, 3, 3)
            painter.setPen(QPen(QColor("#bff6ff"), 1))
            painter.drawText(text_bounds, Qt.AlignmentFlag.AlignCenter, locator)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(line_colour, 1))
        painter.restore()

    def _draw_range_rings(self, painter: QPainter) -> None:
        if not self.range_rings or not is_locator(self.own_grid):
            return
        latitude, longitude = from_locator(self.own_grid)
        painter.save()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        font = QFont(painter.font())
        font.setBold(True)
        painter.setFont(font)
        for distance in (50, 100, 200):
            points = QPolygonF(
                [
                    self.to_screen(*destination_point(latitude, longitude, distance, bearing))
                    for bearing in range(0, 361, 5)
                ]
            )
            painter.setPen(QPen(QColor(0, 0, 0, 180), 4, Qt.PenStyle.DashLine))
            painter.drawPolyline(points)
            painter.setPen(QPen(QColor(255, 212, 64, 190), 2, Qt.PenStyle.DashLine))
            painter.drawPolyline(points)
            label_position = self.to_screen(
                *destination_point(latitude, longitude, distance, 90)
            )
            painter.drawText(label_position + QPointF(4, -4), f"{distance} km")
        painter.restore()

    def _draw_measurement(self, painter: QPainter) -> None:
        if self.measure_start is None:
            return
        start = self.to_screen(*self.measure_start)
        end = self.to_screen(*(self.measure_end or self.measure_start))
        painter.save()
        painter.setPen(QPen(QColor(0, 0, 0, 210), 6))
        painter.drawLine(start, end)
        painter.setPen(QPen(QColor("#ffcf33"), 3))
        painter.drawLine(start, end)
        painter.setBrush(QColor("#ffcf33"))
        painter.drawEllipse(start, 5, 5)
        if self.measure_end is not None:
            painter.drawEllipse(end, 5, 5)
            distance, bearing = distance_bearing(
                self.measure_start[0],
                self.measure_start[1],
                self.measure_end[0],
                self.measure_end[1],
            )
            text = f"{distance:.1f} km · {bearing:.0f}°"
            font = QFont(painter.font())
            font.setBold(True)
            painter.setFont(font)
            bounds = QFontMetricsF(font).boundingRect(text).adjusted(-6, -4, 6, 4)
            bounds.moveCenter((start + end) / 2 + QPointF(0, -14))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(0, 0, 0, 205))
            painter.drawRoundedRect(bounds, 4, 4)
            painter.setPen(QPen(QColor("#ffffff"), 1))
            painter.drawText(bounds, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()

    def _draw_station(
        self,
        painter: QPainter,
        label: str,
        grid: str,
        age: float,
        *,
        own: bool,
        preview: bool = False,
        state: str = "direct",
        selected: bool = False,
    ) -> None:
        try:
            south, west, north, east = locator_bounds(grid)
        except ValueError:
            return
        if preview:
            colour = QColor("#ffb000")
        elif own:
            colour = QColor("#1683ff")
        elif self.status_colours:
            colour = {
                "direct": QColor("#25d366"),
                "relay": QColor("#00c8ff"),
                "unknown": QColor("#ffb000"),
                "stale": QColor("#8a949e"),
            }.get(state, QColor("#ffb000"))
        else:
            colour = QColor("#14a83b")
            if age > 600:
                colour = QColor("#66717c")
        top_left = self.to_screen(north, west)
        bottom_right = self.to_screen(south, east)
        square = QRectF(top_left, bottom_right)
        painter.save()
        # A dark under-stroke preserves the vector outline over white roads,
        # yellow fields, and other high-contrast raster detail.
        painter.setPen(QPen(QColor(0, 0, 0, 190), 5, Qt.PenStyle.DashLine))
        # Below a few pixels the square is a smudge; the dot is the honest
        # rendering of "somewhere in here" at that zoom.
        if square.width() >= 6 and square.height() >= 6:
            painter.drawRect(square)
            painter.setPen(QPen(colour, 3, Qt.PenStyle.DashLine))
            painter.drawRect(square)
        centre = square.center()
        painter.setPen(QPen(QColor(0, 0, 0, 210), 2))
        painter.setBrush(QColor(0, 0, 0, 210))
        painter.drawEllipse(centre, 9, 9)
        painter.setPen(QPen(colour, 2))
        painter.setBrush(colour)
        painter.drawEllipse(centre, 6, 6)
        if selected:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor("#ffffff"), 3))
            painter.drawEllipse(centre, 12, 12)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        font = QFont(painter.font())
        font.setBold(True)
        painter.setFont(font)
        text = f"{label}  {grid}"
        metrics = QFontMetricsF(font)
        bounds = metrics.boundingRect(text).adjusted(-5, -3, 5, 3)
        bounds.moveTopLeft(centre + QPointF(10, -bounds.height() / 2))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 185))
        painter.drawRoundedRect(bounds, 4, 4)
        painter.setPen(QPen(QColor("#ffffff"), 1))
        painter.drawText(
            bounds,
            Qt.AlignmentFlag.AlignCenter,
            text,
        )
        painter.restore()

    def _draw_status_legend(self, painter: QPainter) -> None:
        if not self.status_colours:
            return
        entries = [
            (QColor("#25d366"), tr("map.legend_direct")),
            (QColor("#00c8ff"), tr("map.legend_relay")),
            (QColor("#ffb000"), tr("map.legend_unknown")),
            (QColor("#8a949e"), tr("map.legend_stale")),
        ]
        font = QFont(painter.font())
        font.setPointSizeF(max(7.0, font.pointSizeF() - 1.0))
        metrics = QFontMetricsF(font)
        width = max(metrics.horizontalAdvance(text) for _colour, text in entries) + 34
        height = len(entries) * 20 + 10
        box = QRectF(self.width() - width - 10, 10, width, height)
        painter.save()
        painter.setPen(QPen(QColor(255, 255, 255, 60), 1))
        painter.setBrush(QColor(0, 0, 0, 190))
        painter.drawRoundedRect(box, 5, 5)
        painter.setFont(font)
        for index, (colour, text) in enumerate(entries):
            y = box.top() + 15 + index * 20
            painter.setPen(QPen(QColor(0, 0, 0, 220), 2))
            painter.setBrush(colour)
            painter.drawEllipse(QPointF(box.left() + 13, y), 5, 5)
            painter.setPen(QPen(QColor("#ffffff"), 1))
            painter.drawText(QPointF(box.left() + 24, y + 4), text)
        painter.restore()

    def export_png(self, path: str) -> bool:
        """Save exactly the rendered map plus provenance visible to a briefer."""
        pixmap = self.grab()
        painter = QPainter(pixmap)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        source = self.source.attribution if self.source is not None else tr("map.offline")
        text = f"Guardian {__version__} · {stamp} · {source}"
        font = QFont(painter.font())
        font.setPointSizeF(max(7.0, font.pointSizeF() - 1.0))
        painter.setFont(font)
        bounds = QFontMetricsF(font).boundingRect(text).adjusted(-6, -3, 6, 3)
        bounds.moveBottomLeft(QPointF(8, pixmap.height() - 8))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 205))
        painter.drawRoundedRect(bounds, 4, 4)
        painter.setPen(QPen(QColor("#ffffff"), 1))
        painter.drawText(bounds, Qt.AlignmentFlag.AlignCenter, text)
        painter.end()
        return pixmap.save(path, "PNG")

    def _grid_centre(self, grid: str) -> QPointF | None:
        try:
            south, west, north, east = locator_bounds(grid)
        except ValueError:
            return None
        return QRectF(
            self.to_screen(north, west), self.to_screen(south, east)
        ).center()

    def _draw_chain(self, painter: QPainter, grids: tuple[str, ...]) -> None:
        """The path a message actually took, hop by hop.

        Dashed and in a different voice than the orange correspondent links:
        those say who the operator talked to, this says who carried it.
        """
        points = [self._grid_centre(grid) for grid in grids]
        if any(point is None for point in points) or len(points) < 2:
            return
        colour = QColor("#00c8ff")
        painter.save()
        for start, end in zip(points, points[1:]):
            painter.setPen(QPen(QColor(0, 0, 0, 190), 5, Qt.PenStyle.DashLine))
            painter.drawLine(start, end)
            painter.setPen(QPen(colour, 3, Qt.PenStyle.DashLine))
            painter.drawLine(start, end)
            # A small arrowhead at the middle of each segment, pointing the
            # way the message travelled -- toward this station.
            dx, dy = end.x() - start.x(), end.y() - start.y()
            length = math.hypot(dx, dy)
            if length > 30:
                ux, uy = dx / length, dy / length
                mid = (start + end) / 2
                painter.drawLine(
                    mid, mid + QPointF(-ux * 10 - uy * 6, -uy * 10 + ux * 6)
                )
                painter.drawLine(
                    mid, mid + QPointF(-ux * 10 + uy * 6, -uy * 10 - ux * 6)
                )
        painter.restore()

    def _draw_alert_ring(self, painter: QPainter, grid: str) -> None:
        """Pulse where an alert came from; repainted by the owner's timer."""
        centre = self._grid_centre(grid)
        if centre is None:
            return
        phase = (time.monotonic() % 1.6) / 1.6
        painter.save()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(
            QPen(QColor(255, 59, 48, max(0, int(230 * (1.0 - phase)))), 4)
        )
        radius = 12.0 + 30.0 * phase
        painter.drawEllipse(centre, radius, radius)
        painter.setPen(QPen(QColor(255, 59, 48, 220), 3))
        painter.drawEllipse(centre, 11, 11)
        painter.restore()

    def _draw_link(
        self, painter: QPainter, callsign: str, grid: str, _activity: str
    ) -> None:
        """Draw an operator-visible path to a station with mail activity."""
        if not self.own_grid:
            return
        try:
            own_lat, own_lon = from_locator(self.own_grid)
            other_lat, other_lon = from_locator(grid)
        except ValueError:
            return
        start = self.to_screen(own_lat, own_lon)
        end = self.to_screen(other_lat, other_lon)
        distance, bearing = distance_bearing(
            own_lat, own_lon, other_lat, other_lon
        )
        painter.save()
        painter.setPen(QPen(QColor(0, 0, 0, 205), 7, Qt.PenStyle.SolidLine))
        painter.drawLine(start, end)
        colour = QColor("#ff7a00")
        painter.setPen(QPen(colour, 4, Qt.PenStyle.SolidLine))
        painter.drawLine(start, end)

        # Arrowhead points toward the correspondent, not merely between the
        # two markers, so the direction remains obvious in a busy map.
        dx, dy = end.x() - start.x(), end.y() - start.y()
        length = math.hypot(dx, dy)
        if length > 20:
            ux, uy = dx / length, dy / length
            arrow = 13.0
            wing = 7.0
            base = end - QPointF(ux * 11, uy * 11)
            left = (
                base
                - QPointF(ux * arrow, uy * arrow)
                + QPointF(-uy * wing, ux * wing)
            )
            right = (
                base
                - QPointF(ux * arrow, uy * arrow)
                - QPointF(-uy * wing, ux * wing)
            )
            painter.drawLine(base, left)
            painter.drawLine(base, right)

        text = f"{callsign}  {distance:.0f} km  {bearing:.0f}°"
        font = QFont(painter.font())
        font.setBold(True)
        painter.setFont(font)
        metrics = QFontMetricsF(font)
        bounds = metrics.boundingRect(text).adjusted(-6, -4, 6, 4)
        midpoint = (start + end) / 2
        bounds.moveCenter(midpoint + QPointF(0, -12))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 205))
        painter.drawRoundedRect(bounds, 5, 5)
        painter.setPen(QPen(QColor("#ffffff"), 1))
        painter.drawText(bounds, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()


class OfflineAreaDialog(QDialog):
    """Bounded zoom selection and honest size preview for field-map caching."""

    def __init__(self, canvas: MapCanvas, parent=None) -> None:
        super().__init__(parent)
        self.canvas = canvas
        self._plan: list[tuple[int, int, int]] = []
        self.setWindowTitle(tr("map.offline_title"))
        layout = QVBoxLayout(self)
        space_dialog(layout)
        if is_dispatch():
            self.setMinimumWidth(390)
            title = QLabel(self.windowTitle())
            title.setObjectName("PanelHeader")
            layout.addWidget(title)
        intro = QLabel(tr("map.offline_intro", limit=MAX_PREFETCH_TILES))
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = QFormLayout()
        current = canvas.tile_zoom()
        maximum = canvas.source.max_zoom if canvas.source is not None else current
        self.minimum_zoom = QSpinBox()
        self.minimum_zoom.setRange(0, maximum)
        self.minimum_zoom.setValue(current)
        self.maximum_zoom = QSpinBox()
        self.maximum_zoom.setRange(0, maximum)
        self.maximum_zoom.setValue(min(current + 2, maximum))
        form.addRow(tr("map.offline_min_zoom"), self.minimum_zoom)
        form.addRow(tr("map.offline_max_zoom"), self.maximum_zoom)
        layout.addLayout(form)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(
            tr("map.offline_download")
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            tr("common.cancel")
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.minimum_zoom.valueChanged.connect(self._update_summary)
        self.maximum_zoom.valueChanged.connect(self._update_summary)
        self._update_summary()

    @property
    def plan(self) -> list[tuple[int, int, int]]:
        return list(self._plan)

    def _update_summary(self) -> None:
        minimum = self.minimum_zoom.value()
        maximum = self.maximum_zoom.value()
        button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        if minimum > maximum:
            self._plan = []
            self.summary.setText(tr("map.offline_bad_zoom"))
            button.setEnabled(False)
            return
        try:
            self._plan = self.canvas.offline_plan(minimum, maximum)
        except ValueError:
            self._plan = []
            self.summary.setText(tr("map.offline_too_many", limit=MAX_PREFETCH_TILES))
            button.setEnabled(False)
            return
        missing = self.canvas.missing_tiles(self._plan)
        cache = self.canvas.cache
        average_bytes = 35_000.0
        if cache is not None and cache.count():
            average_bytes = cache.megabytes() * 1_048_576 / cache.count()
        estimate = len(missing) * average_bytes / 1_048_576
        cache_size = cache.megabytes() if cache is not None else 0.0
        cache_limit = cache.max_megabytes if cache is not None else 0.0
        self.summary.setText(
            tr(
                "map.offline_summary",
                total=len(self._plan),
                cached=len(self._plan) - len(missing),
                missing=len(missing),
                megabytes=f"{estimate:.1f}",
                cache=f"{cache_size:.1f}",
                limit=f"{cache_limit:.0f}",
            )
        )
        fits = cache is not None and cache_size + estimate <= cache_limit
        if self._plan and not fits:
            self.summary.setText(
                self.summary.text() + " " + tr("map.offline_cache_limit")
            )
        button.setEnabled(bool(self._plan) and fits)


class MapWindow(QDialog):
    """The map, the operator's own position, and what it will transmit."""

    _compose_requested = Signal(str)

    def __init__(
        self,
        runtime,
        parent=None,
        *,
        location_request_factory=None,
        location_consent=None,
        gps_request_factory=None,
        maps_directory=None,
        local_map_consent=None,
    ) -> None:
        super().__init__(parent)
        self._compose_requested.connect(
            self._open_compose,
            Qt.ConnectionType.QueuedConnection,
        )
        self.runtime = runtime
        self._location_request_factory = (
            location_request_factory or WindowsLocationRequest
        )
        self._location_consent = location_consent or self._ask_location_consent
        self._gps_request_factory = gps_request_factory or IcomGpsRequest
        self._maps_directory = (
            application_maps_directory()
            if maps_directory is None
            else Path(maps_directory)
        )
        self._local_map_consent = local_map_consent or self._ask_local_map_consent
        self._local_source = discover_local_tile_source(self._maps_directory)
        if self.runtime.config.map_local_tiles and self._local_source is None:
            self.runtime.config.map_local_tiles = False
            self.runtime.config.save()
        self._location_request = None
        self._location_mode = "windows"
        self._gps_resolution_error = ""
        self._detected_grid = ""
        self._prefetch_dialog: QProgressDialog | None = None
        self.setWindowTitle(tr("map.title"))
        # A dialog gets no maximise box by default, and the map is the one view
        # an operator genuinely wants full-screen.
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)

        dialog_layout = QVBoxLayout(self)
        space_dialog(dialog_layout)
        content = QWidget()
        outer = QVBoxLayout(content)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12 if is_dispatch() else 6)
        outer.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self.content_scroll = QScrollArea()
        self.content_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setWidget(content)
        dialog_layout.addWidget(self.content_scroll, 1)
        intro = QLabel(tr("map.intro"))
        intro.setObjectName("Metadata")
        intro.setWordWrap(True)
        outer.addWidget(intro)

        # Where the last alert came from, one line above the map. The pulsing
        # ring says "there"; this says what and who.
        self.alert_chip = QLabel()
        self.alert_chip.setProperty("statusRole", "danger")
        self.alert_chip.setWordWrap(True)
        self.alert_chip.hide()
        outer.addWidget(self.alert_chip)

        self.canvas = MapCanvas()
        self.canvas.picked.connect(self._picked)
        self.canvas.station_picked.connect(self._compose_to)
        self.canvas.measurement_changed.connect(self._measurement_changed)
        self.canvas.prefetch_progress.connect(self._prefetch_progress)
        self.canvas.prefetch_finished.connect(self._prefetch_finished)
        self.canvas.locator_grid_chars = (
            self.runtime.config.map_locator_grid
            if self.runtime.config.map_locator_grid in (0, 4, 6)
            else 0
        )
        self.canvas.range_rings = bool(self.runtime.config.map_range_rings)
        self.canvas.status_colours = bool(self.runtime.config.map_status_colours)

        # The situational panel: every heard station with the numbers an
        # operator wants at a glance, whether or not it sent a position yet.
        self.panel = QTableWidget(0, 8)
        self.panel.setHorizontalHeaderLabels(
            [
                tr("map.col_station"),
                tr("map.col_grid"),
                tr("map.col_distance"),
                tr("map.col_bearing"),
                tr("map.col_snr"),
                tr("map.col_age"),
                tr("map.col_channel"),
                tr("map.col_reaches"),
            ]
        )
        self.panel.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.panel.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.panel.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.panel.verticalHeader().setVisible(False)
        header = self.panel.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(True)
        self.panel.cellClicked.connect(self._panel_clicked)
        self.panel.cellDoubleClicked.connect(self._panel_double_clicked)
        self._panel_calls: list[str] = []

        split = QSplitter(Qt.Orientation.Horizontal)
        split.addWidget(self.canvas)
        split.addWidget(self.panel)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        split.setSizes([760, 380])
        outer.addWidget(split, 1)

        # Repaint while an alert ring is pulsing; a no-op otherwise, so the
        # ordinary once-a-second poll stays the only refresh the map needs.
        self._pulse = QTimer(self)
        self._pulse.setInterval(PULSE_INTERVAL_MS)
        self._pulse.timeout.connect(self._pulse_tick)
        self._pulse.start()

        position_group = QGroupBox(tr("map.position_group"))
        position_layout = QVBoxLayout(position_group)
        position_layout.setContentsMargins(10, 6, 10, 6)
        position_layout.setSpacing(6)
        controls = QHBoxLayout()
        self.detect_button = QPushButton(tr("map.detect"))
        self.detect_button.setToolTip(tr("map.detect_hint"))
        self.detect_button.clicked.connect(self._detect_location)
        controls.addWidget(self.detect_button)
        self.detect_cancel = QPushButton(tr("map.detect_cancel"))
        self.detect_cancel.clicked.connect(self._cancel_location)
        self.detect_cancel.hide()
        controls.addWidget(self.detect_cancel)
        self.pick_button = QPushButton(tr("map.pick"))
        self.pick_button.setCheckable(True)
        self.pick_button.toggled.connect(self._pick_toggled)
        controls.addWidget(self.pick_button)
        controls.addStretch(1)
        position_layout.addLayout(controls)

        gps_controls = QHBoxLayout()
        self.gps_button = QPushButton(
            dual("Load GPS", "Načíst GPS")
        )
        self.gps_button.setToolTip(
            dual(
                "Load one recent NMEA fix from the IC-705 USB(B) GPS Out port. "
                "Guardian identifies that port automatically and never opens "
                "the configured CAT/PTT port.",
                "Načte jeden aktuální NMEA fix z portu USB(B) GPS Out IC-705. "
                "Guardian port rozpozná automaticky a nikdy neotevře nastavený "
                "port CAT/PTT.",
            )
        )
        self.gps_button.clicked.connect(self._detect_icom_gps)
        gps_controls.addWidget(self.gps_button)
        gps_controls.addStretch(1)
        position_layout.addLayout(gps_controls)

        locator_controls = QHBoxLayout()
        locator_controls.addWidget(QLabel(tr("map.locator")))
        self.locator_edit = QLineEdit(self.runtime.config.station_grid)
        self.locator_edit.setMaxLength(MAX_LOCATOR_CHARS)
        self.locator_edit.setPlaceholderText("JN89HE12AB")
        self.locator_edit.setFixedWidth(140)
        self.locator_edit.editingFinished.connect(self._typed)
        locator_controls.addWidget(self.locator_edit)
        self.transmit = QCheckBox(tr("map.transmit"))
        self.transmit.setChecked(self.runtime.config.beacon_position)
        self.transmit.setToolTip(tr("map.transmit_hint"))
        self.transmit.toggled.connect(self._transmit_toggled)
        locator_controls.addWidget(self.transmit)
        locator_controls.addStretch(1)
        position_layout.addLayout(locator_controls)

        self.location_status = QLabel()
        self.location_status.setObjectName("Metadata")
        self.location_status.setWordWrap(True)
        self.location_status.hide()
        position_layout.addWidget(self.location_status)

        self.detected_panel = QFrame()
        self.detected_panel.setFrameShape(QFrame.Shape.StyledPanel)
        detected_layout = QHBoxLayout(self.detected_panel)
        self.detected_text = QLabel()
        self.detected_text.setWordWrap(True)
        detected_layout.addWidget(self.detected_text, 1)
        self.use_detected = QPushButton(tr("map.detect_use"))
        self.use_detected.setObjectName("primaryAction")
        self.use_detected.clicked.connect(self._use_detected)
        detected_layout.addWidget(self.use_detected)
        discard = QPushButton(tr("map.detect_discard"))
        discard.clicked.connect(self._discard_detected)
        detected_layout.addWidget(discard)
        self.detected_panel.hide()
        position_layout.addWidget(self.detected_panel)

        self.location_settings = QPushButton(tr("map.location_settings"))
        self.location_settings.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl("ms-settings:privacy-location"))
        )
        self.location_settings.hide()
        position_layout.addWidget(self.location_settings, 0, Qt.AlignmentFlag.AlignLeft)
        outer.addWidget(position_group)

        # Every map tool in one block. What used to be three separate strips --
        # overlays, actions, and a stray background/centre row below the group
        # -- cost three lines of the window for nine controls.
        tools_group = QGroupBox(tr("map.tools_group"))
        tools_layout = QVBoxLayout(tools_group)
        tools_layout.setContentsMargins(10, 6, 10, 6)
        tools_layout.setSpacing(6)
        overlay_controls = QHBoxLayout()
        overlay_controls.setSpacing(8)
        overlay_controls.addWidget(QLabel(tr("map.locator_grid")))
        self.grid_combo = QComboBox()
        self.grid_combo.addItem(tr("map.overlay_off"), 0)
        self.grid_combo.addItem(tr("map.locator_grid_4"), 4)
        self.grid_combo.addItem(tr("map.locator_grid_6"), 6)
        index = self.grid_combo.findData(self.canvas.locator_grid_chars)
        self.grid_combo.setCurrentIndex(max(0, index))
        self.grid_combo.currentIndexChanged.connect(self._locator_grid_changed)
        overlay_controls.addWidget(self.grid_combo)
        self.rings = QCheckBox(tr("map.range_rings"))
        self.rings.setChecked(self.canvas.range_rings)
        self.rings.toggled.connect(self._range_rings_toggled)
        overlay_controls.addWidget(self.rings)
        self.status_colours = QCheckBox(tr("map.status_colours"))
        self.status_colours.setChecked(self.canvas.status_colours)
        self.status_colours.toggled.connect(self._status_colours_toggled)
        overlay_controls.addWidget(self.status_colours)
        overlay_controls.addStretch(1)
        tools_layout.addLayout(overlay_controls)

        background_controls = QHBoxLayout()
        background_controls.setSpacing(8)
        self.background = QCheckBox(tr("map.background"))
        self.background.setChecked(self.runtime.config.map_background)
        self.background.setToolTip(tr("map.background_hint"))
        self.background.toggled.connect(self._background_toggled)
        background_controls.addWidget(self.background)
        self.local_map = QCheckBox(tr("map.local_background"))
        self.local_map.setChecked(
            bool(self.runtime.config.map_local_tiles and self._local_source)
        )
        self.local_map.setEnabled(
            bool(self.background.isChecked() and self._local_source)
        )
        self.local_map.setToolTip(
            tr(
                "map.local_background_hint"
                if self._local_source
                else "map.local_background_missing",
                path=str(self._maps_directory),
            )
        )
        self.local_map.toggled.connect(self._local_map_toggled)
        background_controls.addWidget(self.local_map)
        background_controls.addStretch(1)
        tools_layout.addLayout(background_controls)

        action_controls = QHBoxLayout()
        action_controls.setSpacing(8)
        self.measure_button = QPushButton(tr("map.measure"))
        self.measure_button.setCheckable(True)
        self.measure_button.toggled.connect(self._measure_toggled)
        action_controls.addWidget(self.measure_button)
        self.offline_button = QPushButton(tr("map.offline_area"))
        self.offline_button.clicked.connect(self._offline_area)
        action_controls.addWidget(self.offline_button)
        self.export_button = QPushButton(tr("map.export_png"))
        self.export_button.clicked.connect(self._export_png)
        action_controls.addWidget(self.export_button)
        home = QPushButton(tr("map.centre"))
        home.clicked.connect(self._centre)
        action_controls.addWidget(home)
        action_controls.addStretch(1)
        tools_layout.addLayout(action_controls)
        self.tool_status = QLabel()
        self.tool_status.setObjectName("Metadata")
        self.tool_status.setWordWrap(True)
        self.tool_status.hide()
        tools_layout.addWidget(self.tool_status)
        outer.addWidget(tools_group)

        self.status = QLabel()
        self.status.setObjectName("Metadata")
        self.status.setWordWrap(True)
        outer.addWidget(self.status)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText(
            tr("common.close")
        )
        buttons.rejected.connect(self.reject)

        # The tile attribution is a footnote, so it shares the button row
        # rather than claiming a line under it.
        footer = QHBoxLayout()
        self.attribution = QLabel()
        self.attribution.setObjectName("Metadata")
        self.attribution.setWordWrap(True)
        footer.addWidget(self.attribution, 1)
        self.zoom_in_button = QPushButton("+")
        self.zoom_out_button = QPushButton("−")
        for button, factor, key in (
            (self.zoom_in_button, 1.25, "map.zoom_in"),
            (self.zoom_out_button, 0.8, "map.zoom_out"),
        ):
            button.setFixedWidth(34)
            button.setToolTip(tr(key))
            button.setAccessibleName(tr(key))
            button.clicked.connect(lambda checked=False, factor=factor: self.canvas.zoom_by(factor))
            footer.addWidget(button)
        footer.addWidget(buttons)
        dialog_layout.addLayout(footer)

        self._framed = False
        self._background_toggled(self.background.isChecked())
        self.refresh()
        self._centre()
        fit_dialog_to_screen(
            self,
            preferred_size=(760, 560),
            minimum_size=(640, 440),
        )

    # --- data ------------------------------------------------------------ #
    def stations(self) -> list[tuple[str, str, float]]:
        """All retained stations that have told us where they are."""
        now = time.monotonic()
        return [
            (station.callsign, station.grid, station.age(now))
            for station in self.runtime.heard.known()
            if is_locator(station.grid)
        ]

    def station_states(self) -> dict[str, str]:
        """Map each plotted station to direct, relay, unknown, or stale evidence."""
        now = time.monotonic()
        direct = {station.callsign for station in self.runtime.heard.active(now)}
        relay_destinations: set[str] = set()
        for station in self.runtime.heard.active(now):
            relay_destinations.update(station.reaches)
        for route in self.runtime.routes:
            if route.preferred and route.preferred != route.destination:
                relay_destinations.add(route.destination)
        learned = getattr(getattr(self.runtime.operations, "net", None), "learned_paths", {})
        relay_destinations.update(
            destination
            for destination, next_hop in learned.items()
            if next_hop and next_hop != destination
        )
        return {
            callsign: (
                "direct"
                if callsign in direct
                else "relay"
                if callsign in relay_destinations
                else "unknown"
                if age <= self.runtime.heard.max_age * 2
                else "stale"
            )
            for callsign, _grid, age in self.canvas.stations
        }

    def refresh(self) -> None:
        self._sync_gps_button()
        self.canvas.own_grid = (self.runtime.config.station_grid or "").upper()
        self.canvas.stations = self.stations()
        self.canvas.station_states = self.station_states()
        self.canvas.links = self.interactions()
        self.canvas.chains = self.hop_chains()
        self.canvas.alert_grids = self._alert_grids()
        self._refresh_alert_chip()
        self._refresh_panel()
        self.canvas.update()
        self._describe()
        self._describe_background()

    def active_alerts(self) -> list:
        """Alerts recent enough to still mark the map, newest first."""
        now = time.time()
        return [
            record
            for record in getattr(self.runtime.operations, "alerts", [])
            if not record.mine and now - record.received <= ALERT_MAP_WINDOW
        ]

    def _alert_grids(self) -> list[str]:
        positions = {
            callsign.upper(): grid
            for callsign, grid, _age in self.canvas.stations
        }
        return sorted(
            {
                positions[record.source]
                for record in self.active_alerts()
                if record.source in positions
            }
        )

    def _refresh_alert_chip(self) -> None:
        alerts = self.active_alerts()
        if not alerts:
            self.alert_chip.hide()
            return
        newest = alerts[0]
        minutes = max(0, int((time.time() - newest.received) // 60))
        note = f" — {newest.note}" if newest.note else ""
        self.alert_chip.setText(
            f"⚠ {alert_headline(newest)}{note} · {newest.source} · "
            + tr("map.alert_age", minutes=minutes)
        )
        self.alert_chip.show()

    def _pulse_tick(self) -> None:
        if self.canvas.alert_grids and self.isVisible():
            self.canvas.update()

    def hop_chains(self) -> list[tuple[str, ...]]:
        """Relay paths mail actually took, as runs of mapped hop positions.

        Direct exchanges stay with the orange links; a chain is only worth
        drawing when at least one relay carried the message. Unmapped hops
        split a chain rather than invent a position for it -- every drawn
        segment really was one hop.
        """
        positions = {
            callsign.upper(): grid
            for callsign, grid, _age in self.canvas.stations
        }
        mine = (self.runtime.config.callsign or "").strip().upper()
        own = (self.runtime.config.station_grid or "").upper()
        if mine and is_locator(own):
            positions[mine] = own
        chains: set[tuple[str, ...]] = set()
        for meta in self.runtime.mailstore.list():
            hops = [str(hop).strip().upper() for hop in meta.get("hops") or []]
            if (
                meta.get("folder") in (Folder.INBOX, Folder.TRANSIT)
                and mine
                and mine not in hops
            ):
                hops.append(mine)
            if len(hops) < 3:
                continue
            run: list[str] = []
            for hop in hops:
                grid = positions.get(hop, "")
                if grid:
                    run.append(grid)
                else:
                    if len(run) >= 2:
                        chains.add(tuple(run))
                    run = []
            if len(run) >= 2:
                chains.add(tuple(run))
        return sorted(chains)

    # --- situational panel ------------------------------------------------ #
    @staticmethod
    def _age_text(age: float) -> str:
        if age < 60:
            return f"{age:.0f} s"
        return f"{age / 60:.0f} min"

    def panel_rows(self) -> list[tuple[str, ...]]:
        """One row per heard station: the numbers, already formatted."""
        now = time.monotonic()
        own = (self.runtime.config.station_grid or "").upper()
        own_position = from_locator(own) if is_locator(own) else None
        rows: list[tuple[str, ...]] = []
        for station in self.runtime.heard.active(now):
            distance_text = bearing_text = ""
            if own_position is not None and is_locator(station.grid):
                latitude, longitude = from_locator(station.grid)
                distance, bearing = distance_bearing(
                    own_position[0], own_position[1], latitude, longitude
                )
                distance_text = f"{distance:.0f}"
                bearing_text = f"{bearing:.0f}°"
            rows.append(
                (
                    station.callsign,
                    station.grid or "—",
                    distance_text,
                    bearing_text,
                    f"{station.last_snr:+.1f}" if station.last_snr is not None else "",
                    self._age_text(station.age(now)),
                    f"{station.last_freq_hz / 1_000_000:.4f}"
                    if station.last_freq_hz
                    else "",
                    ", ".join(sorted(station.reaches)),
                )
            )
        return rows

    def _refresh_panel(self) -> None:
        rows = self.panel_rows()
        calls = [row[0] for row in rows]
        if calls == self._panel_calls:
            # Same stations in the same order: update the numbers in place so
            # the selection and scroll position survive the 1 Hz poll.
            for index, row in enumerate(rows):
                for column, value in enumerate(row):
                    item = self.panel.item(index, column)
                    if item is not None and item.text() != value:
                        item.setText(value)
            return
        selected = ""
        picked = self.panel.selectedItems()
        if picked:
            selected = self.panel.item(picked[0].row(), 0).text()
        self.panel.setRowCount(len(rows))
        for index, row in enumerate(rows):
            for column, value in enumerate(row):
                self.panel.setItem(index, column, QTableWidgetItem(value))
        self._panel_calls = calls
        if selected in calls:
            self.panel.selectRow(calls.index(selected))

    def _panel_clicked(self, row: int, _column: int) -> None:
        """A click brings the station into view; it must never transmit."""
        callsign = self.panel.item(row, 0)
        self.canvas.selected_callsign = callsign.text() if callsign is not None else ""
        item = self.panel.item(row, 1)
        grid = item.text() if item is not None else ""
        if is_locator(grid):
            latitude, longitude = from_locator(grid)
            self.canvas.look_at(latitude, longitude)
        self.canvas.update()

    def _panel_double_clicked(self, row: int, _column: int) -> None:
        item = self.panel.item(row, 0)
        if item is not None and item.text():
            self._compose_to(item.text())

    def interactions(self) -> list[tuple[str, str, str]]:
        """Mapped peers involved in sending, sent, or received mail."""
        positions = {
            callsign.upper(): grid
            for callsign, grid, _age in self.canvas.stations
        }
        mine = (self.runtime.config.callsign or "").strip().upper()
        activity: dict[str, str] = {}
        for meta in self.runtime.mailstore.list():
            folder = meta.get("folder")
            status = meta.get("status")
            callsign = ""
            kind = ""
            if folder == Folder.INBOX and status == Status.RECEIVED:
                callsign = str(meta.get("source") or "").strip().upper()
                kind = "received"
            elif folder == Folder.SENT and status == Status.DELIVERED:
                callsign = str(meta.get("final_dest") or "").strip().upper()
                kind = "sent"
            elif folder == Folder.OUTBOX and status == Status.SENDING:
                callsign = str(meta.get("final_dest") or "").strip().upper()
                kind = "sending"
            if callsign and callsign != mine and callsign in positions:
                # Active transfer wins if a peer also has older history.
                if kind == "sending" or callsign not in activity:
                    activity[callsign] = kind
        return [
            (callsign, positions[callsign], kind)
            for callsign, kind in sorted(activity.items())
        ]

    def _describe(self) -> None:
        own = self.canvas.own_grid
        stations = self.canvas.stations
        if not own:
            self.status.setText(tr("map.no_position"))
            return
        latitude, longitude = from_locator(own)
        parts = [
            tr(
                "map.own_position",
                locator=own,
                latitude=f"{latitude:.4f}",
                longitude=f"{longitude:.4f}",
            )
        ]
        for callsign, grid, _age in sorted(stations):
            other_lat, other_lon = from_locator(grid)
            distance, bearing = distance_bearing(
                latitude, longitude, other_lat, other_lon
            )
            parts.append(f"{callsign} {grid}  {distance:.0f} km  {bearing:.0f}°")
        self.status.setText("   ·   ".join(parts))

    # --- interaction ------------------------------------------------------ #
    @staticmethod
    def _looks_like_ic705_usb_b(label: str) -> bool:
        """Return whether a serial label explicitly identifies IC-705 USB(B).

        Typical Icom Windows driver descriptions include ``IC-705 Serial Port
        A (CI-V)`` and ``IC-705 Serial Port B``.  The USB(B) marker is also
        accepted when it appears alongside an Icom model label.  A bare COM
        number is deliberately not enough evidence: opening an arbitrary
        second serial device could steal an AIOC/PTT or another radio's port.
        """
        text = " ".join(str(label or "").casefold().split())
        usb_b = any(
            marker in text
            for marker in (
                "serial port b",
                "usb(b)",
                "usb (b)",
                "usb b",
            )
        )
        if not usb_b:
            return False
        return "ic-705" in text or "ic705" in text

    def _resolve_ic705_gps_port(self) -> tuple[str, str]:
        """Resolve one explicit IC-705 USB(B) port without guessing.

        ``list_serial_ports`` only returns labels, so the resolver requires the
        Icom model and USB(B) role in the driver description.  If there is no
        such label, or more than one survives the CAT/PTT exclusion, returning
        no port is safer than trying each serial device in turn.
        """
        cat_port = str(getattr(self.runtime.config, "cat_port", "") or "")
        try:
            labels = list_serial_ports()
        except Exception:  # noqa: BLE001 - enumeration backends vary by OS
            return "", dual(
                "Guardian could not inspect serial devices safely. Enable the "
                "IC-705 USB(B) GPS Out port and try again; no serial port was opened.",
                "Guardian nemohl bezpečně prohledat sériová zařízení. Povolte "
                "GPS Out na USB(B) IC-705 a zkuste to znovu; žádný port nebyl otevřen.",
            )

        candidates: list[str] = []
        for label in labels:
            label = str(label or "").strip()
            port = port_device(label)
            if (
                not port
                or same_serial_port(port, cat_port)
                or not self._looks_like_ic705_usb_b(label)
            ):
                continue
            if not any(same_serial_port(port, known) for known in candidates):
                candidates.append(port)

        if len(candidates) == 1:
            return candidates[0], ""
        if len(candidates) > 1:
            return "", dual(
                "Several IC-705 USB(B) GPS ports were found. Guardian will not "
                "guess which radio to use; check that one IC-705 is connected "
                "and try again.",
                "Bylo nalezeno několik portů GPS USB(B) IC-705. Guardian nebude "
                "hádat, které rádio použít; zkontrolujte připojení jednoho "
                "IC-705 a zkuste to znovu.",
            )
        if any(
            self._looks_like_ic705_usb_b(str(label or ""))
            and same_serial_port(port_device(str(label or "")), cat_port)
            for label in labels
        ):
            return "", dual(
                "The detected IC-705 USB(B) GPS port is also the configured "
                "CAT/PTT port. Guardian left it untouched; configure separate "
                "USB(A) CAT and USB(B) GPS interfaces.",
                "Zjištěný port GPS USB(B) IC-705 je zároveň nastaveným portem "
                "CAT/PTT. Guardian ho nechal nedotčený; nastavte oddělená "
                "rozhraní CAT USB(A) a GPS USB(B).",
            )
        return "", dual(
            "Guardian could not identify an IC-705 USB(B) GPS Out port. Enable "
            "GPS Out on the radio and try again; no unrelated serial device "
            "will be guessed.",
            "Guardian nerozpoznal port GPS Out USB(B) IC-705. Povolte GPS Out "
            "na rádiu a zkuste to znovu; jiné sériové zařízení nebude hádáno.",
        )

    def _selected_gps_port(self) -> str:
        """Return the freshly identified USB(B) port, or an empty value."""
        port, detail = self._resolve_ic705_gps_port()
        self._gps_resolution_error = detail
        return port

    def _is_ic705_connected(self) -> bool:
        config = self.runtime.config
        model = str(getattr(config, "radio", "") or "").casefold()
        try:
            rig_model = int(getattr(config, "rig_model", 0) or 0)
        except (TypeError, ValueError):
            rig_model = 0
        selected = (
            ("ic-705" in model or "ic705" in model)
            if model
            else rig_model == 3085
        )
        snapshots = getattr(self.runtime, "snapshots", None)
        snapshot = snapshots.read() if snapshots is not None else None
        radio = getattr(snapshot, "radio", None)
        return bool(selected and getattr(radio, "connected", False))

    def _sync_gps_button(self) -> None:
        """Expose GPS only for a connected IC-705 profile."""
        available = self._is_ic705_connected()
        self.gps_button.setVisible(available)
        if not available:
            self.gps_button.setEnabled(False)
        elif self._location_request is None:
            self.gps_button.setEnabled(True)

    def _start_location_request(self, request, *, mode: str) -> None:
        self._location_mode = mode
        self._location_request = request
        request.state_changed.connect(self._location_state_changed)
        request.fix_ready.connect(self._location_ready)
        request.failed.connect(self._location_failed)
        self.detect_button.setEnabled(False)
        self.gps_button.setEnabled(False)
        self.detect_cancel.show()
        request.start()

    def _detect_location(self) -> None:
        if self._location_request is not None:
            return
        if not self._location_consent():
            self.location_status.setText(tr("map.location_failure_cancelled"))
            self.location_status.show()
            return
        self._discard_detected()
        self.location_settings.hide()
        request = self._location_request_factory(self)
        self._start_location_request(request, mode="windows")

    def _detect_icom_gps(self) -> None:
        """Start one IC-705 USB(B) GPS Out read after the button click."""
        if self._location_request is not None:
            return
        if not self._is_ic705_connected():
            return
        self._discard_detected()
        self.location_settings.hide()
        self._location_mode = "gps"
        port = self._selected_gps_port()
        cat_port = str(getattr(self.runtime.config, "cat_port", "") or "")
        if not port:
            self._location_failed(
                LocationFailure.UNAVAILABLE,
                self._gps_resolution_error
                or "IC-705 USB(B) GPS Out port could not be resolved safely.",
            )
            return
        if same_serial_port(port, cat_port):
            self._location_failed(
                LocationFailure.UNAVAILABLE,
                "GPS port is also the configured CAT/PTT port.",
            )
            return
        factory = self._gps_request_factory
        if factory is IcomGpsRequest:
            request = factory(port, self, cat_port=cat_port)
        else:
            try:
                request = factory(port, self, cat_port=cat_port)
            except TypeError:
                # Small test doubles and integrations may expose the simpler
                # (port, parent) factory while the built-in request also
                # accepts the explicit CAT guard.
                request = factory(port, self)
        self._start_location_request(request, mode="gps")

    def _ask_location_consent(self) -> bool:
        answer = QMessageBox.question(
            self,
            tr("map.location_consent_title"),
            tr("map.location_consent_body"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _cancel_location(self) -> None:
        if self._location_request is not None:
            self._location_request.cancel()

    def _location_state_changed(self, state: str) -> None:
        if self._location_mode == "gps":
            self.location_status.setText(
                dual(
                    "Reading one GPS fix from the IC-705…",
                    "Načítám jeden GPS fix z IC-705…",
                )
            )
            self.location_status.show()
            return
        key = {"locating": "map.location_locating"}.get(
            state, "map.location_locating"
        )
        self.location_status.setText(tr(key))
        self.location_status.show()

    def _location_ready(self, fix: LocationFix) -> None:
        self._location_request = None
        self.detect_button.setEnabled(True)
        self.gps_button.setEnabled(True)
        self.detect_cancel.hide()
        self.location_settings.hide()
        grid = to_locator(fix.latitude, fix.longitude, MAX_LOCATOR_CHARS)
        self._detected_grid = grid
        self.canvas.preview_grid = grid
        self.canvas.look_at(fix.latitude, fix.longitude, 0.08)
        accuracy = self._accuracy_text(fix.accuracy_m)
        source = self._location_source_text(fix.source)
        warning = " " + tr("map.location_approximate") if fix.is_approximate else ""
        self.detected_text.setText(
            tr(
                "map.location_result",
                locator=grid,
                accuracy=accuracy,
                source=source,
            ) + warning
        )
        self.location_status.setText(tr("map.location_review"))
        self.location_status.show()
        self.detected_panel.show()
        self.canvas.update()
        self._sync_gps_button()

    def _location_failed(self, failure: LocationFailure, _detail: str) -> None:
        mode = self._location_mode
        self._location_request = None
        self.detect_button.setEnabled(True)
        self.gps_button.setEnabled(True)
        self.detect_cancel.hide()
        if mode == "gps":
            self.location_status.setText(
                self._gps_resolution_error
                if failure == LocationFailure.UNAVAILABLE
                and self._gps_resolution_error
                else self._gps_failure_text(failure)
            )
        else:
            self.location_status.setText(tr(f"map.location_failure_{failure.value}"))
        self.location_status.show()
        self.location_settings.setVisible(
            mode != "gps"
            and failure in (LocationFailure.DENIED, LocationFailure.DISABLED)
        )
        self.runtime.events.publish(
            dual(
                (
                    f"IC-705 GPS location failed: {failure.value}."
                    if mode == "gps"
                    else f"Device location failed: {failure.value}."
                ),
                (
                    f"Zjištění GPS polohy IC-705 selhalo: {failure.value}."
                    if mode == "gps"
                    else f"Zjištění polohy zařízení selhalo: {failure.value}."
                ),
            ),
            source="gps" if mode == "gps" else "location",
        )
        self._sync_gps_button()

    @staticmethod
    def _location_source_text(source: LocationSource) -> str:
        if source == LocationSource.GPS:
            return dual("IC-705 GPS", "GPS IC-705")
        return tr(f"map.location_source_{source.value}")

    @staticmethod
    def _gps_failure_text(failure: LocationFailure) -> str:
        return {
            LocationFailure.DENIED: dual(
                "Access to the IC-705 GPS port was denied. You can enter a locator manually.",
                "Přístup k portu GPS IC-705 byl zamítnut. Lokátor můžete zadat ručně.",
            ),
            LocationFailure.UNAVAILABLE: dual(
                "The IC-705 GPS port is unavailable or is the configured CAT/PTT port.",
                "Port GPS IC-705 není dostupný nebo jde o nastavený port CAT/PTT.",
            ),
            LocationFailure.TIMEOUT: dual(
                "The IC-705 GPS read timed out. Check GPS Out and try again.",
                "Čtení GPS IC-705 vypršelo. Zkontrolujte GPS Out a zkuste to znovu.",
            ),
            LocationFailure.CANCELLED: dual(
                "IC-705 GPS reading was cancelled.",
                "Čtení GPS IC-705 bylo zrušeno.",
            ),
            LocationFailure.NO_DATA: dual(
                "The IC-705 provided no recent valid GPS fix. Check GPS Out and reception.",
                "IC-705 neposlal platný aktuální GPS fix. Zkontrolujte GPS Out a příjem.",
            ),
        }.get(
            failure,
            dual(
                "Reading the IC-705 GPS failed. You can enter a locator manually.",
                "Čtení GPS IC-705 selhalo. Lokátor můžete zadat ručně.",
            ),
        )

    @staticmethod
    def _accuracy_text(accuracy_m: float | None) -> str:
        if accuracy_m is None:
            return dual("unknown", "neznámá")
        return (
            f"±{accuracy_m:.0f} m"
            if accuracy_m < 1_000
            else f"±{accuracy_m / 1_000:.1f} km"
        )

    def _use_detected(self) -> None:
        if self._detected_grid:
            grid = self._detected_grid
            self._discard_detected(clear_status=False)
            self._apply(grid)

    def _discard_detected(self, *, clear_status: bool = True) -> None:
        self._detected_grid = ""
        self.canvas.preview_grid = ""
        self.detected_panel.hide()
        if clear_status:
            self.location_status.hide()
        self.canvas.update()

    def _pick_toggled(self, enabled: bool) -> None:
        if enabled and self.measure_button.isChecked():
            self.measure_button.setChecked(False)
        self.canvas.picking = enabled
        self.canvas.setCursor(
            Qt.CursorShape.CrossCursor if enabled else Qt.CursorShape.ArrowCursor
        )

    def _locator_grid_changed(self, _index: int) -> None:
        value = int(self.grid_combo.currentData() or 0)
        self.canvas.locator_grid_chars = value
        self.runtime.config.map_locator_grid = value
        self.runtime.config.save()
        self.canvas.update()

    def _range_rings_toggled(self, enabled: bool) -> None:
        self.canvas.range_rings = enabled
        self.runtime.config.map_range_rings = enabled
        self.runtime.config.save()
        self.canvas.update()

    def _status_colours_toggled(self, enabled: bool) -> None:
        self.canvas.status_colours = enabled
        self.runtime.config.map_status_colours = enabled
        self.runtime.config.save()
        self.canvas.update()

    def _measure_toggled(self, enabled: bool) -> None:
        if enabled and self.pick_button.isChecked():
            self.pick_button.setChecked(False)
        self.canvas.set_measurement_active(enabled)
        self.canvas.setCursor(
            Qt.CursorShape.CrossCursor if enabled else Qt.CursorShape.ArrowCursor
        )
        if not enabled:
            self.tool_status.hide()

    def _measurement_changed(self, text: str) -> None:
        self.tool_status.setText(text)
        self.tool_status.show()

    def _offline_area(self) -> None:
        if self.canvas.source is None or self.canvas.cache is None:
            self.tool_status.setText(tr("map.offline_needs_background"))
            self.tool_status.show()
            return
        chooser = OfflineAreaDialog(self.canvas, self)
        if chooser.exec() != QDialog.DialogCode.Accepted:
            return
        missing = self.canvas.missing_tiles(chooser.plan)
        if not missing:
            self.tool_status.setText(tr("map.offline_already_cached"))
            self.tool_status.show()
            return
        progress = QProgressDialog(
            tr("map.offline_progress"),
            tr("common.cancel"),
            0,
            len(missing),
            self,
        )
        progress.setWindowTitle(tr("map.offline_title"))
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.canceled.connect(self.canvas.cancel_prefetch)
        self._prefetch_dialog = progress
        progress.show()
        self.offline_button.setEnabled(False)
        self.canvas.start_prefetch(missing)

    def _prefetch_progress(self, done: int, total: int) -> None:
        if self._prefetch_dialog is not None:
            self._prefetch_dialog.setMaximum(total)
            self._prefetch_dialog.setValue(done)

    def _prefetch_finished(self, cancelled: bool, errors: int) -> None:
        if self._prefetch_dialog is not None:
            self._prefetch_dialog.close()
            self._prefetch_dialog.deleteLater()
            self._prefetch_dialog = None
        self.offline_button.setEnabled(
            bool(self.canvas.source is not None and not self.canvas.source.is_local)
        )
        if cancelled:
            text = tr("map.offline_cancelled")
        elif errors:
            text = tr("map.offline_finished_errors", errors=errors)
        else:
            text = tr("map.offline_finished")
        self.tool_status.setText(text)
        self.tool_status.show()
        self._describe_background()

    def _export_png(self) -> None:
        suggested = f"Guardian-map-{time.strftime('%Y%m%d-%H%M%S')}.png"
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            tr("map.export_title"),
            suggested,
            tr("map.export_filter"),
        )
        if not chosen:
            return
        if not chosen.lower().endswith(".png"):
            chosen += ".png"
        if self.canvas.export_png(chosen):
            self.tool_status.setText(tr("map.export_done", path=chosen))
        else:
            self.tool_status.setText(tr("map.export_failed", path=chosen))
        self.tool_status.show()

    def _compose_to(self, callsign: str) -> None:
        """Clicking a heard marker starts a message addressed to that peer.

        Opened from the idle event loop, not from the click itself. This
        arrives from the canvas mouse-release handler, and running a modal
        dialog there parks its event loop inside a mouse event the canvas has
        not finished -- the implicit mouse grab is still held for as long as
        the dialog lives. On some Windows machines that grab outlives the
        dialog: the message queues, the dialog is told to close, and the
        window stays on screen. Letting the click finish first costs nothing
        and leaves the dialog an ordinary top-level modal window.
        """
        self._compose_requested.emit(callsign)

    def _open_compose(self, callsign: str) -> None:
        dialog = ComposeDialog(self.runtime, self, destination=callsign)
        dialog.exec()

    def _picked(self, latitude: float, longitude: float) -> None:
        # Always store the finest locator: the beacon can carry all ten
        # characters beside any callsign, and a coarse square can be derived
        # from a fine one but never the other way round.
        self._apply(to_locator(latitude, longitude, MAX_LOCATOR_CHARS))
        self.pick_button.setChecked(False)

    def _typed(self) -> None:
        text = self.locator_edit.text().strip().upper()
        if text and not is_locator(text):
            self.status.setText(tr("map.bad_locator", locator=text))
            self.locator_edit.setText(self.runtime.config.station_grid)
            return
        self._apply(text)

    def _apply(self, locator: str) -> None:
        self._discard_detected(clear_status=False)
        self.runtime.config.station_grid = locator
        self.runtime.config.save()
        self.locator_edit.setText(locator)
        self.runtime.events.publish(
            dual(
                f"Station position set to {locator}." if locator
                else "Station position cleared.",
                f"Poloha stanice nastavena na {locator}." if locator
                else "Poloha stanice byla zrušena.",
            ),
            source="map",
        )
        self.refresh()

    def closeEvent(self, event) -> None:
        self.canvas.cancel_prefetch()
        if self._location_request is not None:
            self._location_request.cancel()
            self._location_request = None
        super().closeEvent(event)

    def _transmit_toggled(self, enabled: bool) -> None:
        self.runtime.config.beacon_position = enabled
        self.runtime.config.save()

    def _background_toggled(self, enabled: bool) -> None:
        self.runtime.config.map_background = enabled
        self.runtime.config.save()
        self.local_map.setEnabled(bool(enabled and self._local_source))
        self._apply_background_source()
        self._describe_background()

    def _ask_local_map_consent(self, path: Path) -> bool:
        answer = QMessageBox.question(
            self,
            tr("map.local_confirm_title"),
            tr("map.local_confirm_body", path=str(path)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _local_map_toggled(self, enabled: bool) -> None:
        if enabled and (
            self._local_source is None
            or not self._local_map_consent(self._maps_directory)
        ):
            self.local_map.blockSignals(True)
            self.local_map.setChecked(False)
            self.local_map.blockSignals(False)
            enabled = False
        self.runtime.config.map_local_tiles = bool(enabled)
        self.runtime.config.save()
        self._apply_background_source()
        self._describe_background()

    def _apply_background_source(self) -> None:
        if not self.background.isChecked():
            source = None
        elif self.local_map.isChecked() and self._local_source is not None:
            source = self._local_source
        else:
            source = SOURCES[0]
        self.canvas.set_source(source)
        self.offline_button.setEnabled(
            bool(source is not None and not source.is_local)
        )

    def _refresh_local_source(self) -> None:
        discovered = discover_local_tile_source(self._maps_directory)
        if discovered == self._local_source:
            return
        self._local_source = discovered
        self.local_map.setToolTip(
            tr(
                "map.local_background_hint"
                if discovered
                else "map.local_background_missing",
                path=str(self._maps_directory),
            )
        )
        self.local_map.setEnabled(bool(self.background.isChecked() and discovered))
        if discovered is None and self.local_map.isChecked():
            self.local_map.blockSignals(True)
            self.local_map.setChecked(False)
            self.local_map.blockSignals(False)
            self.runtime.config.map_local_tiles = False
            self.runtime.config.save()
        self._apply_background_source()
        self._describe_background()

    def _describe_background(self) -> None:
        """Credit the source, and say how much of it is already on disk."""
        source = self.canvas.source
        if source is None:
            self.attribution.setText(tr("map.background_off"))
            return
        if source.is_local:
            self.attribution.setText(
                tr(
                    "map.local_attribution",
                    path=str(self._maps_directory / "tiles"),
                    zoom=source.max_zoom,
                )
            )
            return
        cache = self.canvas.cache
        self.attribution.setText(
            tr(
                "map.attribution",
                source=source.label,
                credit=source.attribution,
                tiles=cache.count() if cache else 0,
                megabytes=f"{cache.megabytes():.1f}" if cache else "0.0",
            )
        )

    def showEvent(self, event) -> None:
        # A widget has no real geometry until it is shown, and the fit is
        # computed from the window's shape -- framing it in __init__ used the
        # size hint and then never corrected itself.
        super().showEvent(event)
        fit_dialog_to_screen(
            self,
            preferred_size=self.size(),
            minimum_size=(640, 440),
            center=False,
        )
        self._refresh_local_source()
        if not self._framed:
            self._framed = True
            self._centre()

    def _centre(self) -> None:
        """Frame what there is: us, or whoever we can hear, or the world."""
        self.canvas.fit(
            [
                from_locator(grid)
                for grid in [self.canvas.own_grid]
                + [station[1] for station in self.canvas.stations]
                if is_locator(grid)
            ]
        )
