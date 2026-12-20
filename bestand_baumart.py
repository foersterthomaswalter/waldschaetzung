import os
import json
import math
import hashlib
from collections import defaultdict, Counter
import numpy as np
from osgeo import gdal, ogr, osr
from scipy import ndimage

try:
    from sklearn.ensemble import RandomForestClassifier
    HAS_SKLEARN = True
except (ImportError, ValueError, OSError):
    # Optional extension may be absent or incompatible with QGIS NumPy.
    HAS_SKLEARN = False

from qgis.PyQt.QtCore import Qt, QCoreApplication, QVariant, pyqtSignal
from qgis.PyQt.QtGui import QColor, QIcon
from qgis.PyQt.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QLineEdit,
    QPushButton, QListWidget, QDoubleSpinBox, QCheckBox, QGroupBox,
    QMessageBox, QFileDialog, QSizePolicy
)
from qgis.core import (
    QgsProject,
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingParameterVectorLayer,
    QgsProcessingParameterRasterLayer,
    QgsProcessingParameterString,
    QgsProcessingParameterNumber,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterFeatureSink,
    QgsProcessingException,
    QgsProcessingFeedback,
    QgsProcessingContext,
    QgsVectorLayer,
    QgsRasterLayer,
    QgsVectorFileWriter,
    QgsMapLayerProxyModel,
    QgsCoordinateTransform,
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsPointXY,
    QgsWkbTypes,
    QgsFeatureSink,
    QgsUnitTypes,
    QgsFillSymbol,
    QgsMarkerSymbol,
    QgsSpatialIndex,
    QgsVariantUtils,
    QgsRendererCategory,
    QgsCategorizedSymbolRenderer
)
from qgis.gui import (
    QgsProcessingAlgorithmDialogBase,
    QgsPanelWidget,
    QgsMapLayerComboBox,
    QgsFileWidget,
    QgsMapTool,
    QgsRubberBand
)
from qgis.utils import iface
import processing

# =============================================================================
# 1. KONFIGURATION, FARBPALETTE & FORSTLICHE ALLOMETRIE
# =============================================================================

SPECIES_COLORS = {
    'Fichte': '#1b5e20',
    'Tanne': '#004d40',
    'Kiefer': '#00838f',
    'Laerche': '#fbc02d',
    'Laubholz': '#e65100',
    'Buche': '#d84315',
    'Totholz': '#616161'
}
FALLBACK_HEX = ['#8e24aa', '#1e88e5', '#7cb342', '#f4511e', '#00acc1', '#ffb300']

def get_species_color(name):
    clean = name.strip().lower()
    for key, col in SPECIES_COLORS.items():
        if key.lower() == clean:
            return col
    return FALLBACK_HEX[int(hashlib.sha256(clean.encode("utf-8")).hexdigest(), 16) % len(FALLBACK_HEX)]

def field_value(feature, field):
    if field not in feature.fields().names():
        return None
    val = feature[field]
    return None if QgsVariantUtils.isNull(val) else val


def numeric_value(feature, field):
    val = field_value(feature, field)
    if val is None:
        return None
    try:
        n = float(val)
        return n if math.isfinite(n) and n >= 0 else None
    except (ValueError, TypeError):
        return None


def key_value(feature, field):
    val = field_value(feature, field)
    return str(val).strip() if val is not None and str(val).strip() else None


def stats_sum(records, field):
    vals = [numeric_value(f, field) for f in records]
    vals = [v for v in vals if v is not None]
    return sum(vals) if vals else None


def fmt_volume(val):
    return 'n. v.' if val is None else f'{val:.2f}'


def apply_species_style(layer):
    if not layer or not layer.isValid():
        return
    from .presentation import style_inventory,configure_table
    configure_table(layer)
    if any(n in layer.fields().names() for n in ('Baumhoehe','hoehe_m')):
        style_inventory(layer,'Baumkataster' if layer.geometryType()==QgsWkbTypes.GeometryType.PointGeometry else 'Baumkronen')
        return
    idx = layer.fields().indexOf('baumart')
    unique_vals = sorted([str(v) for v in layer.uniqueValues(idx) if not QgsVariantUtils.isNull(v)]) if idx >= 0 else []
    categories = []
    for val in unique_vals:
        label = str(val)
        hex_col = '#9e9e9e' if label == 'Nicht klassifiziert' else get_species_color(label)
        c = QColor(hex_col)
        if layer.geometryType() == QgsWkbTypes.GeometryType.PointGeometry:
            sym = QgsMarkerSymbol.createSimple({
                'name': 'circle', 'color': hex_col, 'outline_color': '#333333',
                'outline_width': '0.15', 'size': '2.0'})
        else:
            sym = QgsFillSymbol.createSimple({
                'color': f'{c.red()},{c.green()},{c.blue()},140',
                'outline_color': hex_col,
                'outline_width': '0.35'
            })
        categories.append(QgsRendererCategory(label, sym, label))
    layer.setRenderer(QgsCategorizedSymbolRenderer('baumart', categories))
    layer.triggerRepaint()

# =============================================================================
# 2. BILDANALYSE, CIE-LAB FARBRAUM & MERKMALSEXTRAKTION
# =============================================================================

def rgb_to_cielab(r, g, b):
    """Wandelt sRGB (0..255) in den beleuchtungsunabhaengigen CIE-Lab Farbraum um."""
    rn, gn, bn = r / 255.0, g / 255.0, b / 255.0
    rn = np.where(rn > 0.04045, ((rn + 0.055) / 1.055) ** 2.4, rn / 12.92)
    gn = np.where(gn > 0.04045, ((gn + 0.055) / 1.055) ** 2.4, gn / 12.92)
    bn = np.where(bn > 0.04045, ((bn + 0.055) / 1.055) ** 2.4, bn / 12.92)

    x = (rn * 0.4124564 + gn * 0.3575761 + bn * 0.1804375) / 0.95047
    y = (rn * 0.2126729 + gn * 0.7151522 + bn * 0.0721750) / 1.00000
    z = (rn * 0.0193339 + gn * 0.1191920 + bn * 0.9503041) / 1.08883

    eps, kappa = 0.008856, 903.3
    fx = np.where(x > eps, np.cbrt(x), (kappa * x + 16.0) / 116.0)
    fy = np.where(y > eps, np.cbrt(y), (kappa * y + 16.0) / 116.0)
    fz = np.where(z > eps, np.cbrt(z), (kappa * z + 16.0) / 116.0)

    L = 116.0 * fy - 16.0
    a = 500.0 * (fx - fy)
    b_lab = 200.0 * (fy - fz)
    return L, a, b_lab

def extract_crown_features(r_win, g_win, b_win, mask, px_size_m, h_win=None):
    """Extrahiert 12 Merkmale aus 3D/2D-Form, Ast-Textur und CIE-Lab-Farbe."""
    px_count = int(np.sum(mask))
    area_m2 = px_count * (px_size_m ** 2)

    # 1. Umriss-Kompaktheit (4*pi*A / U^2)
    eroded = np.zeros_like(mask)
    if mask.shape[0] > 2 and mask.shape[1] > 2:
        eroded[1:-1, 1:-1] = (
            mask[1:-1, 1:-1] & mask[:-2, 1:-1] &
            mask[2:, 1:-1] & mask[1:-1, :-2] & mask[1:-1, 2:]
        )
    perim_px = max(1, int(np.sum(mask & ~eroded)))
    perim_m = perim_px * px_size_m
    compactness = min(1.0, (4.0 * math.pi * area_m2) / (perim_m ** 2 + 1e-5))
    crown_rad_eq = math.sqrt(area_m2 / math.pi)

    bright_win = (r_win + g_win + b_win) / 3.0

    # 2. 3D-Kegelprofil (nDOM) oder 2.5D-Helligkeitsgefaelle
    if h_win is not None and np.any(mask):
        h_vals = h_win[mask]
        h_max = float(np.percentile(h_vals, 98))
        h_mean = float(np.mean(h_vals))
        h_std = float(np.std(h_vals))
        cone_index = (h_max - h_mean) / (h_max + 1e-5)
        height_roughness = h_std / (h_mean + 1e-5)
    else:
        dist_map = ndimage.distance_transform_edt(mask)
        max_dist = float(np.max(dist_map))
        if max_dist > 1.5:
            core_m = mask & (dist_map >= max_dist * 0.55)
            edge_m = mask & (dist_map < max_dist * 0.55)
            c_br = float(np.mean(bright_win[core_m])) if np.any(core_m) else float(np.mean(bright_win[mask]))
            e_br = float(np.mean(bright_win[edge_m])) if np.any(edge_m) else c_br
            cone_index = (c_br - e_br) / (c_br + 1e-5)
        else:
            cone_index = 0.0
        height_roughness = float(np.std(bright_win[mask])) / (float(np.mean(bright_win[mask])) + 1e-5)

    # 3. Ast- & Kronenstruktur (geschuetzt gegen 1px schmale Ausschnitte)
    if bright_win.shape[0] >= 2 and bright_win.shape[1] >= 2:
        gy, gx = np.gradient(bright_win)
        grad_mag = np.hypot(gx, gy)
        edge_density = float(np.mean(grad_mag[mask])) / (float(np.mean(bright_win[mask])) + 1e-5)
    else:
        edge_density = 0.0

    br_vals = bright_win[mask]
    tex_std = float(np.std(br_vals)) / (float(np.mean(br_vals)) + 1e-5)

    # 4. Besonnte CIE-Lab Farbe (obere 60% der Krone)
    sunlit = br_vals >= np.percentile(br_vals, 40)
    if np.sum(sunlit) < 3:
        sunlit = np.ones_like(br_vals, dtype=bool)

    rs = r_win[mask][sunlit]
    gs = g_win[mask][sunlit]
    bs = b_win[mask][sunlit]

    _, a_arr, b_arr = rgb_to_cielab(rs, gs, bs)
    chroma = np.hypot(a_arr, b_arr)
    hue_angle = np.arctan2(b_arr, a_arr)

    denom = rs + gs + bs + 1e-5
    exg_norm = float(np.mean((2.0 * gs - rs - bs) / denom))
    blue_green = float(np.mean((bs - gs) / denom))

    return np.array([
        compactness,
        cone_index,
        height_roughness,
        edge_density,
        tex_std,
        crown_rad_eq / 5.0,
        float(np.median(a_arr)) / 50.0,
        float(np.median(b_arr)) / 50.0,
        float(np.mean(chroma)) / 50.0,
        float(np.median(hue_angle)),
        exg_norm,
        blue_green
    ], dtype=np.float32)

def mask_to_polygon(mask, sub_gt, proj_wkt, simplify_tol):
    """Wandelt eine zugeschnittene Kronenmaske in ein echtes QgsGeometry-Polygon um."""
    h, w = mask.shape
    mem_ds = gdal.GetDriverByName('MEM').Create('', w, h, 1, gdal.GDT_Byte)
    mem_ds.SetGeoTransform(sub_gt)
    mem_ds.SetProjection(proj_wkt)
    mem_ds.GetRasterBand(1).WriteArray(mask.astype(np.uint8))

    ogr_ds = ogr.GetDriverByName('Memory').CreateDataSource('m')
    srs = osr.SpatialReference()
    srs.ImportFromWkt(proj_wkt)
    lyr = ogr_ds.CreateLayer('m', srs=srs, geom_type=ogr.wkbPolygon)
    lyr.CreateField(ogr.FieldDefn('val', ogr.OFTInteger))
    gdal.Polygonize(mem_ds.GetRasterBand(1), mem_ds.GetRasterBand(1), lyr, 0)

    combined = None
    for feat in lyr:
        if feat.GetField('val') == 1:
            g = QgsGeometry.fromWkt(feat.GetGeometryRef().ExportToWkt())
            combined = combined.combine(g) if combined is not None else g

    if combined and not combined.isEmpty():
        return combined.simplify(simplify_tol)
    return None

# =============================================================================
# 3. KLASSIFIKATOR (RANDOM FOREST + FISHER-GEWICHTETES K-NN)
# =============================================================================

def compute_fisher_weights(X_train, y_train):
    classes = list(set(y_train))
    n_feat = X_train.shape[1]
    if len(classes) < 2:
        return np.ones(n_feat, dtype=np.float32)

    overall_mean = np.mean(X_train, axis=0)
    between_var = np.zeros(n_feat, dtype=np.float32)
    within_var = np.zeros(n_feat, dtype=np.float32)

    for c in classes:
        idx = [i for i, lbl in enumerate(y_train) if lbl == c]
        Xc = X_train[idx]
        nc = len(idx)
        c_mean = np.mean(Xc, axis=0)
        between_var += nc * ((c_mean - overall_mean) ** 2)
        if nc > 1:
            within_var += np.sum((Xc - c_mean) ** 2, axis=0)

    fisher = between_var / (within_var + 1e-3)
    if np.max(fisher) > 1e-5:
        return (0.5 + 2.5 * (fisher / np.max(fisher))).astype(np.float32)
    return np.ones(n_feat, dtype=np.float32)

def classify_crowns(X_all, train_indices, train_labels, external_train_vecs=None, external_train_labels=None):
    """
    Klassifiziert alle Kronen mit Random Forest (falls verfuegbar)
    und kombiniert ihn mit einem Fisher-gewichteten k-NN-Modell.
    """
    q25 = np.percentile(X_all, 25, axis=0)
    q75 = np.percentile(X_all, 75, axis=0)
    iqr = np.where((q75 - q25) > 1e-4, q75 - q25, np.std(X_all, axis=0) + 1e-5)
    med = np.median(X_all, axis=0)
    X_norm = (X_all - med) / iqr

    if len(train_indices) >= 2:
        X_train = X_norm[train_indices]
        y_train = train_labels
    elif external_train_vecs is not None and len(external_train_vecs) >= 2:
        X_train = (np.vstack(external_train_vecs) - med) / iqr
        y_train = external_train_labels
    else:
        raise QgsProcessingException('Zu wenige Trainingsbaeume fuer die Klassifikation.')

    fisher_w = compute_fisher_weights(X_train, y_train)
    X_train_w = X_train * fisher_w
    X_all_w = X_norm * fisher_w

    unique_classes = sorted(list(set(y_train)))
    if len(unique_classes) < 2:
        raise QgsProcessingException("Bitte Trainingskronen aus mindestens zwei unterschiedlichen Baumarten erfassen.")
    n_samples = X_all.shape[0]
    preds = []
    confs = []

    use_rf = HAS_SKLEARN and len(unique_classes) >= 2 and len(y_train) >= 6
    rf_probs = None
    rf_classes = []
    if use_rf:
        rf = RandomForestClassifier(
            n_estimators=150,
            max_depth=8,
            min_samples_leaf=1,
            class_weight='balanced',
            random_state=42
        )
        rf.fit(X_train_w, y_train)
        rf_probs = rf.predict_proba(X_all_w)
        rf_classes = list(rf.classes_)

    k = min(5, len(y_train))
    for i in range(n_samples):
        dists = np.linalg.norm(X_train_w - X_all_w[i], axis=1)
        nn = np.argsort(dists)[:k]
        weights = 1.0 / (dists[nn] + 1e-4)

        knn_votes = {c: 0.0 for c in unique_classes}
        for idx_nn, w_nn in zip(nn, weights):
            lbl = y_train[idx_nn]
            knn_votes[lbl] += float(w_nn)
        tot_w = sum(knn_votes.values()) + 1e-5
        knn_probs = {c: knn_votes[c] / tot_w for c in unique_classes}

        if use_rf and rf_probs is not None:
            combined_probs = {}
            for c in unique_classes:
                p_rf = rf_probs[i][rf_classes.index(c)] if c in rf_classes else 0.0
                combined_probs[c] = 0.65 * p_rf + 0.35 * knn_probs[c]
        else:
            combined_probs = knn_probs

        best_sp = max(combined_probs.items(), key=lambda x: x[1])[0]
        preds.append(best_sp)
        confs.append(combined_probs[best_sp] * 100.0)

    return preds, confs, use_rf

# =============================================================================
# 4. DIALOG-FEEDBACK & INTERAKTIVES KARTENWERKZEUG
# =============================================================================

class DialogFeedback(QgsProcessingFeedback):
    def __init__(self, dialog):
        super().__init__()
        self.dialog = dialog

    def setProgress(self, progress):
        super().setProgress(progress)
        self.dialog.setPercentage(progress)
        QCoreApplication.processEvents()

    def pushInfo(self, info):
        super().pushInfo(info)
        self.dialog.pushInfo(info)
        QCoreApplication.processEvents()

    def reportError(self, error, fatalError=False):
        super().reportError(error, fatalError)
        self.dialog.reportError(error, fatalError)
        QCoreApplication.processEvents()

class CrownClickMapTool(QgsMapTool):
    crownSelected = pyqtSignal(int, object, object)
    finishedPicking = pyqtSignal()

    def __init__(self, canvas, get_crown_layer_fn):
        super().__init__(canvas)
        self.canvas = canvas
        self.get_crown_layer = get_crown_layer_fn
        self.setCursor(Qt.CursorShape.CrossCursor)

    def canvasReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self.finishedPicking.emit()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return

        map_pt = self.toMapCoordinates(event.pos())
        crown_lyr = self.get_crown_layer()

        if crown_lyr and isinstance(crown_lyr, QgsVectorLayer):
            query_pt = QgsPointXY(map_pt)
            if self.canvas.mapSettings().destinationCrs() != crown_lyr.crs():
                tr = QgsCoordinateTransform(
                    self.canvas.mapSettings().destinationCrs(),
                    crown_lyr.crs(),
                    QgsProject.instance()
                )
                query_pt = tr.transform(query_pt)

            pt_geom = QgsGeometry.fromPointXY(query_pt)
            search_box = pt_geom.buffer(0.25, 4).boundingBox()
            for feat in crown_lyr.getFeatures(search_box):
                if feat.geometry().contains(pt_geom):
                    self.crownSelected.emit(feat.id(), QgsGeometry(feat.geometry()), map_pt)
                    return

        self.crownSelected.emit(-1, None, map_pt)

    def keyReleaseEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Escape):
            self.finishedPicking.emit()

# =============================================================================
# 5. BENUTZERDEFINIERTE EINGABEMASKE
# =============================================================================

class CustomTreeSpeciesDialog(QgsProcessingAlgorithmDialogBase):
    def __init__(self, algorithm, parent=None):
        super().__init__(parent, flags=Qt.WindowFlags())
        self.setAlgorithm(algorithm)
        self.setWindowTitle(algorithm.displayName())
        self.resize(760, 640)

        self.canvas = iface.mapCanvas()
        self.samples = []
        self._running = False
        self._dispose_requested = False
        self._active_feedback = None
        self.last_result_layer = None
        self.last_point_layer = None
        self._bound_layers = None
        self._package_update_path = None
        self._previous_map_tool = None

        self._build_custom_ui()
        self._preselect_default_layers()
        self.cb_treetops.layerChanged.connect(self._refresh_package_mode)
        self.cb_crowns.layerChanged.connect(self._refresh_package_mode)
        self._refresh_package_mode()

        self.map_tool = CrownClickMapTool(self.canvas, self.cb_crowns.currentLayer)
        self.map_tool.setParent(self)
        self.map_tool.crownSelected.connect(self._on_crown_selected)
        self.map_tool.finishedPicking.connect(self._stop_picking)

    def _build_custom_ui(self):
        container = QgsPanelWidget()
        container.setStyleSheet("""
            QGroupBox {
                font-weight: bold;
                border: 1px solid #c5c5c5;
                border-radius: 5px;
                margin-top: 8px;
                padding-top: 10px;
                background-color: #fafafa;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 4px;
                color: #1b5e20;
            }
        """)

        main_layout = QVBoxLayout(container)
        main_layout.setSpacing(7)
        main_layout.setContentsMargins(10, 8, 10, 8)

        self.btn_back=QPushButton("← Zurück zu Bestand")
        self.btn_back.clicked.connect(self.close)
        self.btn_back.hide()
        main_layout.addWidget(self.btn_back)

        # 1. UNTERSUCHUNGSGEBIET (AOI) & KRONENFLAECHEN-LAYER
        gb_crowns = QGroupBox("1. Untersuchungsgebiet, Kronenflächen und Baumpunkte")
        self.gb_crowns = gb_crowns
        gb_crowns.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        c_lay = QVBoxLayout(gb_crowns)
        c_lay.setSpacing(5)
        c_lay.setContentsMargins(8, 5, 8, 5)

        # Zeile A: AOI Polygon-Layer
        row_aoi = QHBoxLayout()
        lbl_aoi = QLabel("AOI / Gebiet (opt.):")
        lbl_aoi.setFixedWidth(130)
        row_aoi.addWidget(lbl_aoi)

        self.cb_aoi = QgsMapLayerComboBox()
        self.cb_aoi.setFilters(QgsMapLayerProxyModel.Filter.PolygonLayer)
        self.cb_aoi.setAllowEmptyLayer(True)
        row_aoi.addWidget(self.cb_aoi, stretch=1)

        btn_load_aoi = QPushButton("AOI laden...")
        btn_load_aoi.clicked.connect(self._load_aoi_file)
        row_aoi.addWidget(btn_load_aoi)
        c_lay.addLayout(row_aoi)

        # Zeile B: Kronenflaechen-Layer
        row_cr = QHBoxLayout()
        lbl_c = QLabel("Voronoi / Kronen:")
        lbl_c.setFixedWidth(130)
        row_cr.addWidget(lbl_c)

        self.cb_crowns = QgsMapLayerComboBox()
        self.cb_crowns.setFilters(QgsMapLayerProxyModel.Filter.PolygonLayer)
        self.cb_crowns.setAllowEmptyLayer(True)
        row_cr.addWidget(self.cb_crowns, stretch=1)

        btn_load_crowns = QPushButton("Datei laden...")
        btn_load_crowns.clicked.connect(self._load_crown_file)
        row_cr.addWidget(btn_load_crowns)
        c_lay.addLayout(row_cr)

        row_tops = QHBoxLayout()
        lbl_tops = QLabel("Baumpunkte:")
        lbl_tops.setFixedWidth(130)
        row_tops.addWidget(lbl_tops)
        self.cb_treetops = QgsMapLayerComboBox()
        self.cb_treetops.setFilters(QgsMapLayerProxyModel.Filter.PointLayer)
        self.cb_treetops.setAllowEmptyLayer(True)
        self.cb_treetops.setToolTip("Baumkataster aus demselben Bestandeslauf; Quelle für Höhe, BHD, VFM und EFM")
        row_tops.addWidget(self.cb_treetops, stretch=1)
        btn_load_tops = QPushButton("Datei laden...")
        btn_load_tops.clicked.connect(self._load_treetops_file)
        row_tops.addWidget(btn_load_tops)
        c_lay.addLayout(row_tops)
        link_note = QLabel("Vorrat wird ausschließlich aus Baumpunkten übernommen; ohne Baumpunkte nur Klassifikation.")
        self.link_note = link_note
        link_note.setWordWrap(True)
        c_lay.addWidget(link_note)
        main_layout.addWidget(gb_crowns)

        # 2. BAUMARTEN & INTERAKTIVES KLICKEN
        gb_train = QGroupBox("2. Baumarten-Training (Linksklick = Waehlen | Rechtsklick = Zurueck)")
        gb_train.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        t_lay = QVBoxLayout(gb_train)
        t_lay.setSpacing(5)
        t_lay.setContentsMargins(8, 5, 8, 5)

        row_input = QHBoxLayout()
        lbl_sp = QLabel("Aktuelle Baumart:")
        lbl_sp.setFixedWidth(130)
        row_input.addWidget(lbl_sp)

        self.txt_species = QLineEdit("Fichte")
        self.txt_species.setPlaceholderText("Baumart eingeben...")
        row_input.addWidget(self.txt_species, stretch=1)

        for sp in ["Fichte", "Tanne", "Kiefer", "Laerche", "Laubholz", "Totholz"]:
            b = QPushButton(sp)
            b.setFixedWidth(54)
            b.clicked.connect(lambda checked, s=sp: self.txt_species.setText(s))
            row_input.addWidget(b)

        self.btn_pick = QPushButton("In Karte anklicken")
        self.btn_pick.setStyleSheet(
            "background-color: #2e7d32; color: white; font-weight: bold; padding: 4px 10px; border-radius: 3px;"
        )
        self.btn_pick.clicked.connect(self._start_picking)
        row_input.addWidget(self.btn_pick)
        t_lay.addLayout(row_input)

        row_mid = QHBoxLayout()
        self.list_samples = QListWidget()
        self.list_samples.setFixedHeight(62)
        row_mid.addWidget(self.list_samples, stretch=1)

        grid_btns = QGridLayout()
        grid_btns.setSpacing(4)
        btn_undo = QPushButton("Letzten entfernen")
        btn_undo.clicked.connect(self._undo_last)
        btn_clear = QPushButton("Liste leeren")
        btn_clear.clicked.connect(self._clear_all)
        btn_save_tr = QPushButton("JSON speichern...")
        btn_save_tr.clicked.connect(self._save_training_json)
        btn_load_tr = QPushButton("JSON laden...")
        btn_load_tr.clicked.connect(self._load_training_json)

        grid_btns.addWidget(btn_undo, 0, 0)
        grid_btns.addWidget(btn_clear, 0, 1)
        grid_btns.addWidget(btn_save_tr, 1, 0)
        grid_btns.addWidget(btn_load_tr, 1, 1)
        row_mid.addLayout(grid_btns)
        t_lay.addLayout(row_mid)

        row_tr_out = QHBoxLayout()
        lbl_tr = QLabel("Trainings-Layer:")
        lbl_tr.setFixedWidth(130)
        row_tr_out.addWidget(lbl_tr)

        self.file_train_out = QgsFileWidget()
        self.file_train_out.setStorageMode(QgsFileWidget.StorageMode.SaveFile)
        self.file_train_out.setFilter("GeoPackage (*.gpkg)")
        self.file_train_out.lineEdit().setPlaceholderText("[Optional: Trainingskronen als GIS-Layer speichern]")
        row_tr_out.addWidget(self.file_train_out, stretch=1)

        self.btn_uncertain = QPushButton("Unsichere zeigen (<65%)")
        self.btn_uncertain.setEnabled(False)
        self.btn_uncertain.setToolTip("Waehlt nach einem Durchlauf alle Baeume mit niedriger Konfidenz aus")
        self.btn_uncertain.clicked.connect(self._highlight_uncertain_trees)
        row_tr_out.addWidget(self.btn_uncertain)
        t_lay.addLayout(row_tr_out)

        main_layout.addWidget(gb_train)

        # 3. UAV-BILD, HOEHENMODELL & ZUSCHNITT
        gb_uav = QGroupBox("3. UAV-Bild (RGB), Normalhoehenmodell & Kronenzuschnitt")
        gb_uav.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        u_lay = QVBoxLayout(gb_uav)
        u_lay.setSpacing(5)
        u_lay.setContentsMargins(8, 5, 8, 5)

        row_uav = QHBoxLayout()
        lbl_uav = QLabel("UAV-Orthomosaik:")
        lbl_uav.setFixedWidth(130)
        row_uav.addWidget(lbl_uav)

        self.cb_raster = QgsMapLayerComboBox()
        self.cb_raster.setFilters(QgsMapLayerProxyModel.Filter.RasterLayer)
        self.cb_raster.setAllowEmptyLayer(True)
        self.cb_raster.setLayer(None)
        row_uav.addWidget(self.cb_raster, stretch=1)

        btn_load_file = QPushButton("Bild laden...")
        btn_load_file.clicked.connect(self._load_uav_file)
        row_uav.addWidget(btn_load_file)
        u_lay.addLayout(row_uav)

        row_ndom = QHBoxLayout()
        lbl_ndom = QLabel("Normalhoehe (nDOM):")
        lbl_ndom.setFixedWidth(130)
        row_ndom.addWidget(lbl_ndom)

        self.cb_ndom = QgsMapLayerComboBox()
        self.cb_ndom.setFilters(QgsMapLayerProxyModel.Filter.RasterLayer)
        self.cb_ndom.setAllowEmptyLayer(True)
        row_ndom.addWidget(self.cb_ndom, stretch=1)

        row_ndom.addWidget(QLabel("Min. Hoehe (m):"))
        self.spin_min_h = QDoubleSpinBox()
        self.spin_min_h.setRange(1.0, 25.0)
        self.spin_min_h.setValue(4.0)
        self.spin_min_h.setSingleStep(0.5)
        self.spin_min_h.setFixedWidth(55)
        row_ndom.addWidget(self.spin_min_h)

        row_ndom.addWidget(QLabel("Radius (m):"))
        self.spin_radius = QDoubleSpinBox()
        self.spin_radius.setRange(0.8, 12.0)
        self.spin_radius.setValue(2.5)
        self.spin_radius.setSingleStep(0.3)
        self.spin_radius.setFixedWidth(55)
        row_ndom.addWidget(self.spin_radius)
        u_lay.addLayout(row_ndom)

        row_opts = QHBoxLayout()
        lbl_empty = QLabel("")
        lbl_empty.setFixedWidth(130)
        row_opts.addWidget(lbl_empty)
        self.chk_clip_crowns = QCheckBox("Kronenflächen zusätzlich anhand der RGB-Vegetationsmaske zuschneiden")
        self.chk_clip_crowns.setChecked(False)
        row_opts.addWidget(self.chk_clip_crowns)
        u_lay.addLayout(row_opts)

        main_layout.addWidget(gb_uav)

        # 4. ERGEBNISLAYER
        gb_out = QGroupBox("4. Ergebnislayer (wird nach 'Starte' geladen + Bestandes-Bilanz im Protokoll)")
        self.gb_out=gb_out
        gb_out.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        o_lay = QHBoxLayout(gb_out)
        o_lay.setContentsMargins(8, 5, 8, 5)

        lbl_out = QLabel("Speichern unter:")
        lbl_out.setFixedWidth(130)
        o_lay.addWidget(lbl_out)

        self.file_out = QgsFileWidget()
        self.file_out.setStorageMode(QgsFileWidget.StorageMode.SaveFile)
        self.file_out.setFilter("GeoPackage (*.gpkg)")
        self.file_out.lineEdit().setPlaceholderText("[Automatisch dauerhaft speichern]")
        o_lay.addWidget(self.file_out, stretch=1)
        main_layout.addWidget(gb_out)
        row_out_tops = QHBoxLayout()
        lbl_out_tops = QLabel("Baumpunkte-Ausgabe:")
        lbl_out_tops.setFixedWidth(130)
        row_out_tops.addWidget(lbl_out_tops)
        self.file_out_tops = QgsFileWidget()
        self.file_out_tops.setStorageMode(QgsFileWidget.StorageMode.SaveFile)
        self.file_out_tops.setFilter("GeoPackage (*.gpkg)")
        self.file_out_tops.lineEdit().setPlaceholderText("[Automatisch neben Kronenergebnis speichern]")
        row_out_tops.addWidget(self.file_out_tops, stretch=1)
        main_layout.addLayout(row_out_tops)

        self.package_note=QLabel('')
        self.package_note.setWordWrap(True)
        main_layout.addWidget(self.package_note)
        main_layout.addStretch(1)
        self.setMainWidget(container)

    def _refresh_package_mode(self,*args):
        from .inventory_package import package_for
        self._package_update_path=package_for(self.cb_treetops.currentLayer(),self.cb_crowns.currentLayer())
        update=bool(self._package_update_path)
        self.gb_out.setTitle('4. Bestehendes GeoPackage aktualisieren' if update else '4. Ergebnislayer speichern (ältere Bestände / Einzeldateien)')
        for widget in (self.file_out,self.file_out_tops):
            widget.setEnabled(not update)
        self.cb_aoi.setEnabled(not update and not self._bound_layers)
        self.chk_clip_crowns.setText('RGB-Vegetationsmaske für Baumartenmerkmale verwenden' if update else 'Kronenflächen zusätzlich anhand der RGB-Vegetationsmaske zuschneiden')
        self.package_note.setText('Baumkataster, Baumkronen und Bestandesklassen werden gemeinsam aktualisiert. '
           'Das gesamte GeoPackage wird klassifiziert; es entstehen keine weiteren Ausgabedateien.' if update
           else 'Bei einem Bestand ab Version 2.7.0 werden die drei Layer direkt im vorhandenen GeoPackage aktualisiert.')


    def bind_bestand_result(self, payload):
        """Lock this optional stage to the explicit files of the completed run."""
        from .workflow import result_layer, resolve_raster, unique_gpkg
        crowns=result_layer(payload['OUTPUT_CROWNS'],'Baumkronen')
        tops=result_layer(payload['OUTPUT_TREETOPS'],'Baumkataster')
        aoi=result_layer(payload['OUTPUT_PARCELS'],'Untersuchungsgebiet (Bestand)') if payload.get('OUTPUT_PARCELS') else None
        if not {'baum_id','Baumhoehe','BHD','VFM','EFM','lauf_id'}.issubset(tops.fields().names()):
            raise QgsProcessingException('Bestandes-Baumpunkte fehlen oder besitzen nicht alle erwarteten Kennzahlen.')
        if not {'baum_id','lauf_id'}.issubset(crowns.fields().names()):
            raise QgsProcessingException('Kronenflächen gehören nicht zu einem aktuellen Bestandeslauf.')
        if tops.featureCount()==0:
            raise QgsProcessingException('Der berechnete Bestand enthält keine Baumpunkte. Baumarten können nicht zugeordnet werden.')
        self._bound_layers={'aoi':aoi.id() if aoi else None,'crowns':crowns.id(),'tops':tops.id()}
        self.cb_aoi.setLayer(aoi)
        self.cb_crowns.setLayer(crowns)
        self.cb_treetops.setLayer(tops)
        # Exact source run, including the actual nDOM (if recoverable).
        ndom=resolve_raster(payload.get('ndom'))
        self.cb_ndom.setLayer(ndom)
        self.cb_raster.setLayer(resolve_raster(payload.get('uav')))
        self.gb_crowns.setTitle('1. Daten aus dem gerade berechneten Bestand (fest verknüpft)')
        self.link_note.setText('Kronen und Baumpunkte stammen aus diesem Bestandeslauf. '
          'BHD, Höhe, VFM und EFM werden aus den Originalbaumpunkten übernommen.')
        # Only the inputs in the first group are fixed. Training and RGB remain editable.
        for w in self.gb_crowns.findChildren(QPushButton): w.setEnabled(False)
        for combo in (self.cb_aoi,self.cb_crowns,self.cb_treetops): combo.setEnabled(False)
        folder=payload['OUTPUT_FOLDER']
        self.file_out.setFilePath(unique_gpkg(folder,'Baumkronen_Baumarten'))
        self.file_out_tops.setFilePath(unique_gpkg(folder,'Baumkataster'))
        self._refresh_package_mode()
        self.setWindowTitle('1b · Bestand: optionale Baumartensegmentierung')

    def _preselect_default_layers(self):
        self.cb_aoi.setLayer(None)
        self.cb_ndom.setLayer(None)
        self.cb_crowns.setLayer(None)
        self.cb_treetops.setLayer(None)
        crown_candidates = []
        point_candidates = []
        for lyr in QgsProject.instance().mapLayers().values():
            lname = lyr.name().lower()
            if isinstance(lyr, QgsVectorLayer):
                if lyr.geometryType() == QgsWkbTypes.GeometryType.PolygonGeometry and ('aoi' in lname or 'gebiet' in lname or 'grenze' in lname):
                    self.cb_aoi.setLayer(lyr)
                elif (lyr.geometryType() == QgsWkbTypes.GeometryType.PolygonGeometry and
                      ('voronoi' in lname or 'kronenflaechen' in lname or 'kronenflächen' in lname or 'baumkronen' in lname)):
                    crown_candidates.append(lyr)
                if (lyr.geometryType() == QgsWkbTypes.GeometryType.PointGeometry and
                    {'baum_id','Baumhoehe','BHD','VFM'}.issubset(lyr.fields().names())):
                    point_candidates.append(lyr)
            elif isinstance(lyr, QgsRasterLayer):
                if 'drohne' in lname or 'uav' in lname:
                    self.cb_raster.setLayer(lyr)
                elif 'normalhoehe' in lname or 'ndom' in lname or 'chm' in lname:
                    self.cb_ndom.setLayer(lyr)
        if len(crown_candidates) == 1:
            self.cb_crowns.setLayer(crown_candidates[0])
        if len(point_candidates) == 1:
            self.cb_treetops.setLayer(point_candidates[0])

    def _start_picking(self):
        species = self.txt_species.text().strip()
        if not species:
            QMessageBox.warning(self, "Hinweis", "Bitte zuerst eine Baumart eintippen.")
            return
        self._previous_map_tool=self.canvas.mapTool()
        self.hide()
        self.canvas.setMapTool(self.map_tool)
        iface.messageBar().pushMessage(
            "Baumarten-Auswahl",
            f"Linksklick auf '{species}'-Kronen -> Rechtsklick beendet Auswahl.",
            level=0,
            duration=5
        )

    def _on_crown_selected(self, fid, poly_geom, map_pt):
        species = self.txt_species.text().strip()
        crown_lyr = self.cb_crowns.currentLayer()
        col = QColor(get_species_color(species))

        if poly_geom is not None and crown_lyr is not None:
            self.samples = [s for s in self.samples if not (s['fid'] == fid and self._remove_rb(s))]
            rb = QgsRubberBand(self.canvas, QgsWkbTypes.GeometryType.PolygonGeometry)
            fill_col = QColor(col)
            fill_col.setAlpha(140)
            rb.setColor(fill_col)
            rb.setStrokeColor(QColor("#ffffff"))
            rb.setWidth(2)
            rb.setToGeometry(poly_geom, crown_lyr)
            wkt_str = poly_geom.asWkt()
        else:
            rb = QgsRubberBand(self.canvas, QgsWkbTypes.GeometryType.PointGeometry)
            rb.setColor(col)
            rb.setIcon(QgsRubberBand.IconType.ICON_CIRCLE)
            rb.setIconSize(12)
            rb.addPoint(map_pt, True)
            wkt_str = ""

        self.samples.append({
            'fid': fid,
            'species': species,
            'x': map_pt.x(),
            'y': map_pt.y(),
            'wkt': wkt_str,
            'rb': rb
        })
        self._update_list()

    def _remove_rb(self, sample):
        if sample.get('rb'):
            self.canvas.scene().removeItem(sample['rb'])
        return True

    def _restore_map_tool(self):
        from qgis.PyQt import sip
        if self.canvas.mapTool() == self.map_tool:
            if self._previous_map_tool is not None and not sip.isdeleted(self._previous_map_tool):
                self.canvas.setMapTool(self._previous_map_tool)
            else:
                self.canvas.unsetMapTool(self.map_tool)
        self._previous_map_tool=None

    def _stop_picking(self):
        self._restore_map_tool()
        self.show()
        self.raise_()
        self.activateWindow()

    def _undo_last(self):
        if self.samples:
            last = self.samples.pop()
            self._remove_rb(last)
            self._update_list()

    def _clear_all(self):
        for s in self.samples:
            self._remove_rb(s)
        self.samples.clear()
        self._update_list()

    def _update_list(self):
        self.list_samples.clear()
        counts = {}
        for s in self.samples:
            counts[s['species']] = counts.get(s['species'], 0) + 1
        for sp, cnt in sorted(counts.items()):
            self.list_samples.addItem(f"{sp}: {cnt} Kronen")

    def _highlight_uncertain_trees(self):
        if not self.last_result_layer or not self.last_result_layer.isValid():
            return
        self.last_result_layer.selectByExpression('"konfidenz_pct" < 65.0')
        cnt = self.last_result_layer.selectedFeatureCount()
        if cnt > 0:
            iface.setActiveLayer(self.last_result_layer)
            self.canvas.zoomToSelected(self.last_result_layer)
            QMessageBox.information(
                self, "Nachlernen",
                f"{cnt} Baeume mit Konfidenz < 65% wurden gelb markiert.\n"
                "Du kannst jetzt 2-3 davon anklicken und neu berechnen."
            )
        else:
            QMessageBox.information(self, "Top Ergebnis", "Alle Baeume haben eine Konfidenz >= 65%!")

    def _extract_sample_features_for_export(self):
        uav_lyr = self.cb_raster.currentLayer()
        crown_lyr = self.cb_crowns.currentLayer()
        proj_crs = QgsProject.instance().crs().authid()

        ds = gdal.Open(uav_lyr.source()) if (uav_lyr and uav_lyr.isValid()) else None
        gt = ds.GetGeoTransform() if ds else None
        inv_gt = gdal.InvGeoTransform(gt) if gt else None
        px_size_m = abs(gt[1]) if gt else 0.05
        tr = QgsCoordinateTransform(QgsCoordinateReferenceSystem(proj_crs), uav_lyr.crs(), QgsProject.instance()) if (ds and proj_crs != uav_lyr.crs().authid()) else None
        export_items = []
        for s in self.samples:
            f_vec = None
            if ds is not None and ds.RasterCount >= 3:
                pt = QgsPointXY(s['x'], s['y'])
                if tr:
                    pt = tr.transform(pt)
                px_f, py_f = gdal.ApplyGeoTransform(inv_gt, pt.x(), pt.y())
                px, py = int(round(px_f)), int(round(py_f))
                rad = max(4, int(round(self.spin_radius.value() / px_size_m)))
                if rad <= px < ds.RasterXSize - rad and rad <= py < ds.RasterYSize - rad:
                    win = 2 * rad + 1
                    r = ds.GetRasterBand(1).ReadAsArray(px - rad, py - rad, win, win).astype(np.float32)
                    g = ds.GetRasterBand(2).ReadAsArray(px - rad, py - rad, win, win).astype(np.float32)
                    b = ds.GetRasterBand(3).ReadAsArray(px - rad, py - rad, win, win).astype(np.float32)
                    yy, xx = np.ogrid[-rad:rad + 1, -rad:rad + 1]
                    cmask = (xx ** 2 + yy ** 2) <= (rad ** 2)
                    f_vec = extract_crown_features(r, g, b, cmask, px_size_m).tolist()

            export_items.append({
                'fid': s['fid'],
                'species': s['species'],
                'x': s['x'],
                'y': s['y'],
                'wkt': s['wkt'],
                'features': f_vec
            })
        ds = None
        return export_items, proj_crs, (crown_lyr.crs().authid() if crown_lyr else proj_crs)

    def _save_training_json(self):
        if not self.samples:
            QMessageBox.warning(self, "Hinweis", "Keine Trainingskronen vorhanden.")
            return
        path, _ = QFileDialog.getSaveFileName(self, "Trainingsdaten speichern", "baumarten_training.json", "JSON (*.json)")
        if not path:
            return
        items, proj_crs, crown_crs = self._extract_sample_features_for_export()
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'crs': proj_crs, 'crown_layer_crs': crown_crs, 'samples': items}, f, ensure_ascii=False, indent=2)
        QMessageBox.information(self, "Gespeichert", f"{len(items)} Trainingsbaeume gespeichert.")

    def _load_training_json(self):
        path, _ = QFileDialog.getOpenFileName(self, "Trainingsdaten laden", "", "JSON (*.json)")
        if not path or not os.path.exists(path):
            return
        with open(path, 'r', encoding='utf-8') as f:
            payload = json.load(f)

        self._clear_all()
        crown_lyr = self.cb_crowns.currentLayer()
        for item in payload.get('samples', []):
            sp = item['species']
            col = QColor(get_species_color(sp))
            wkt = item.get('wkt', '')
            rb = None
            if wkt and crown_lyr:
                geom = QgsGeometry.fromWkt(wkt)
                if not geom.isEmpty():
                    rb = QgsRubberBand(self.canvas, QgsWkbTypes.GeometryType.PolygonGeometry)
                    fc = QColor(col)
                    fc.setAlpha(140)
                    rb.setColor(fc)
                    rb.setStrokeColor(QColor("#ffffff"))
                    rb.setWidth(2)
                    rb.setToGeometry(geom, crown_lyr)
            self.samples.append({
                'fid': item.get('fid', -1),
                'species': sp,
                'x': item['x'],
                'y': item['y'],
                'wkt': wkt,
                'features': item.get('features', None),
                'rb': rb
            })
        self._update_list()
        QMessageBox.information(self, "Geladen", f"{len(self.samples)} Trainingsbaeume geladen!")

    def _save_training_vector_layer(self, train_out_path, feedback):
        if not train_out_path:
            return
        crown_lyr = self.cb_crowns.currentLayer()
        has_polys = bool(self.samples) and all(s.get('wkt') for s in self.samples)
        target_crs = crown_lyr.crs() if (has_polys and crown_lyr) else QgsProject.instance().crs()
        geom_type_str = "Polygon" if (has_polys and crown_lyr) else "Point"

        mem_tr = QgsVectorLayer(f"{geom_type_str}?crs={target_crs.authid()}", "Trainings_Baumarten", "memory")
        pr = mem_tr.dataProvider()
        pr.addAttributes([QgsField("id", QVariant.Int), QgsField("baumart", QVariant.String)])
        mem_tr.updateFields()

        feats = []
        for idx, s in enumerate(self.samples):
            f = QgsFeature(mem_tr.fields())
            if geom_type_str == "Polygon" and s.get('wkt'):
                f.setGeometry(QgsGeometry.fromWkt(s['wkt']))
            else:
                pt = QgsPointXY(s['x'], s['y'])
                if QgsProject.instance().crs() != target_crs:
                    tr = QgsCoordinateTransform(QgsProject.instance().crs(), target_crs, QgsProject.instance())
                    pt = tr.transform(pt)
                f.setGeometry(QgsGeometry.fromPointXY(pt))
            f.setAttributes([idx + 1, s['species']])
            feats.append(f)

        pr.addFeatures(feats)
        mem_tr.updateExtents()

        from .result_storage import save_named_package,add_permanent,path_only,is_temporary_path
        from .presentation import save_default_style
        if is_temporary_path(train_out_path) or not train_out_path.lower().endswith('.gpkg'):
            raise QgsProcessingException('Trainingsdaten bitte in einem dauerhaften GeoPackage speichern.')
        train_out_path=path_only(train_out_path)
        if os.path.exists(train_out_path):
            raise QgsProcessingException('Die Trainingsdatei existiert bereits: '+train_out_path)
        os.makedirs(os.path.dirname(train_out_path),exist_ok=True)
        context=QgsProcessingContext();context.setProject(QgsProject.instance())
        name='Trainingskronen' if geom_type_str=='Polygon' else 'Trainingspunkte'
        saved_lyr=save_named_package(train_out_path,[name],[mem_tr],context,feedback)[0]
        apply_species_style(saved_lyr)
        save_default_style(saved_lyr,feedback)
        add_permanent(saved_lyr,context,feedback)
        feedback.pushInfo(f"Trainings-Layer gespeichert & geladen: {train_out_path}")

    def _load_aoi_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "AOI-Gebiet laden", "", "Vektordateien (*.gpkg *.shp *.geojson);;Alle Dateien (*.*)")
        if path:
            vlyr = QgsVectorLayer(path, os.path.splitext(os.path.basename(path))[0], "ogr")
            if vlyr.isValid():
                QgsProject.instance().addMapLayer(vlyr)
                self.cb_aoi.setLayer(vlyr)

    def _load_crown_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Kronenflaechen-Layer laden", "", "Vektordateien (*.gpkg *.shp *.geojson);;Alle Dateien (*.*)")
        if path:
            vlyr = QgsVectorLayer(path, os.path.splitext(os.path.basename(path))[0], "ogr")
            if vlyr.isValid():
                QgsProject.instance().addMapLayer(vlyr)
                self.cb_crowns.setLayer(vlyr)

    def _load_treetops_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Baumpunkte (Bestand) laden", "", "Vektordateien (*.gpkg *.shp *.geojson);;Alle Dateien (*.*)")
        if path:
            lyr = QgsVectorLayer(path, os.path.splitext(os.path.basename(path))[0], "ogr")
            if lyr.isValid() and lyr.geometryType() == QgsWkbTypes.GeometryType.PointGeometry:
                QgsProject.instance().addMapLayer(lyr)
                self.cb_treetops.setLayer(lyr)
            else:
                QMessageBox.warning(self, "Ungültige Eingabe", "Bitte einen gültigen Baumpunkt-Layer auswählen.")

    def _load_uav_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "UAV Orthomosaik laden", "", "Rasterdateien (*.tif *.tiff *.ecw *.jp2 *.png *.jpg);;Alle Dateien (*.*)")
        if path:
            rlayer = QgsRasterLayer(path, os.path.splitext(os.path.basename(path))[0])
            if rlayer.isValid():
                QgsProject.instance().addMapLayer(rlayer)
                self.cb_raster.setLayer(rlayer)

    def getParameters(self):
        raster_lyr = self.cb_raster.currentLayer()
        if not raster_lyr:
            raise QgsProcessingException("Bitte zuerst in Schritt 3 ein UAV-Bild auswaehlen.")
        if len(self.samples) < 2:
            raise QgsProcessingException("Bitte markiere (oder lade) mindestens 2 Trainingsbaeume.")

        clean_samples = [
            {
                'fid': s['fid'],
                'species': s['species'],
                'x': s['x'],
                'y': s['y'],
                'wkt': s.get('wkt', ''),
                'features': s.get('features', None)
            }
            for s in self.samples
        ]

        out_path = self.file_out.filePath().strip()
        output_tops = self.file_out_tops.filePath().strip()
        aoi_lyr=self.cb_aoi.currentLayer();crown_lyr=self.cb_crowns.currentLayer()
        ndom_lyr=self.cb_ndom.currentLayer();tops_lyr=self.cb_treetops.currentLayer()
        if self._bound_layers:
            actual={'aoi':aoi_lyr.id() if aoi_lyr else None,
                    'crowns':crown_lyr.id() if crown_lyr else None,
                    'tops':tops_lyr.id() if tops_lyr else None}
            if actual!=self._bound_layers:
                raise QgsProcessingException('Ein verknüpfter Ergebnislayer fehlt.')
        self._refresh_package_mode()
        from .result_storage import default_folder,is_temporary_path,unique_path,path_only
        train_path=self.file_train_out.filePath().strip()
        if train_path and (is_temporary_path(train_path) or not train_path.lower().endswith('.gpkg') or os.path.exists(train_path)):
            raise QgsProcessingException('Bitte für die Trainingsdaten eine neue dauerhafte GeoPackage-Datei wählen.')
        if self._package_update_path:
            if is_temporary_path(self._package_update_path):
                raise QgsProcessingException('Dieser Bestand befindet sich im temporären Verzeichnis. Bitte zuerst im Bestand-Dialog „Vorhandenen Bestand dauerhaft speichern“ verwenden.')
            for lyr in QgsProject.instance().mapLayers().values():
                if isinstance(lyr,QgsVectorLayer) and os.path.normcase(path_only(lyr.source()))==os.path.normcase(self._package_update_path):
                    if lyr.isEditable() or lyr.subsetString():
                        raise QgsProcessingException('Bitte Bearbeitungsmodus beenden und Layerfilter entfernen, bevor das gesamte GeoPackage aktualisiert wird.')
            aoi_lyr=None
            # Private classification intermediates; only update persistent package.
            out_path=output_tops='TEMPORARY_OUTPUT'
        else:
            folder=default_folder()
            if not out_path:
                os.makedirs(folder,exist_ok=True)
                out_path=unique_path(folder,'Baumkronen_Baumarten')
            if tops_lyr and not output_tops:
                output_tops=unique_path(os.path.dirname(path_only(out_path)),'Baumkataster_Baumarten')
            for path in (out_path,output_tops if tops_lyr else ''):
                if not path:continue
                if is_temporary_path(path) or not path.lower().endswith('.gpkg'):
                    raise QgsProcessingException('Bitte eine dauerhafte GeoPackage-Datei außerhalb temporärer Ordner auswählen.')
                if os.path.exists(path):
                    raise QgsProcessingException('Die Ergebnisdatei existiert bereits: '+path)
                os.makedirs(os.path.dirname(path_only(path)),exist_ok=True)
            if output_tops and path_only(out_path)==path_only(output_tops):
                raise QgsProcessingException('Kronen- und Baumpunkt-Ausgabe müssen unterschiedliche Dateien sein.')

        return {
            'INPUT_AOI': aoi_lyr if aoi_lyr else None,
            'INPUT_CROWNS': crown_lyr if crown_lyr else None,
            'INPUT_TREETOPS': tops_lyr if tops_lyr else None,
            'INPUT_UAV': raster_lyr,
            'INPUT_NDOM': ndom_lyr if ndom_lyr else None,
            'MIN_HEIGHT': self.spin_min_h.value(),
            'CLIP_TO_REAL_CROWN': self.chk_clip_crowns.isChecked(),
            'SAMPLES_JSON': json.dumps(clean_samples),
            'PROJECT_CRS': QgsProject.instance().crs().authid(),
            'CROWN_RADIUS': self.spin_radius.value(),
            'OUTPUT_CROWNS': out_path,
            'OUTPUT_TREETOPS': output_tops if tops_lyr else None
        }

    def runAlgorithm(self):
        if self._running:
            return
        try:
            params = self.getParameters()
        except QgsProcessingException as e:
            QMessageBox.warning(self, "Fehlende Eingabe", str(e))
            return

        package_path=self._package_update_path
        if package_path and QMessageBox.question(self,'Baumarten aktualisieren',
              'Baumarten und Baumartenanteile in diesem bestehenden GeoPackage aktualisieren? Originalwerte und Geometrien bleiben erhalten.',
              QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        self._running = True
        self.btn_back.setEnabled(False)
        self.showLog()
        self.setPercentage(0)
        feedback = DialogFeedback(self)
        self._active_feedback = feedback
        context = QgsProcessingContext()
        context.setProject(QgsProject.instance())

        try:
            train_path = self.file_train_out.filePath().strip()
            if train_path:
                self._save_training_vector_layer(train_path, feedback)

            results = processing.run(self.algorithm(), params, context=context, feedback=feedback)
            if package_path:
                from .inventory_package import update_package,read_package,publish_inventory,NAMES
                from .forest_metrics import get_layer
                update_package(package_path,get_layer(results['OUTPUT_TREETOPS'],context),
                               get_layer(results['OUTPUT_CROWNS'],context),context,feedback)
                from .presentation import style_inventory,save_default_style
                styled=[]
                for layer,kind in zip(publish_inventory(read_package(package_path),context,feedback),NAMES):
                    layer.reload();layer.updateFields();layer.triggerRepaint()
                    style_inventory(layer,kind,feedback,persist=False);styled.append(layer)
                    if kind=='Baumkataster':self.last_point_layer=layer
                    elif kind=='Baumkronen':self.last_result_layer=layer
                for layer in styled:save_default_style(layer,feedback)
                for layer in styled:layer.reload();layer.triggerRepaint()
                self.btn_uncertain.setEnabled(True)
                return
            out_val = results.get('OUTPUT_CROWNS')
            if isinstance(out_val, QgsVectorLayer):
                out_lyr = out_val
            elif isinstance(out_val, str) and os.path.exists(out_val):
                out_lyr = QgsVectorLayer(out_val, os.path.splitext(os.path.basename(out_val))[0], "ogr")
            else:
                out_lyr = context.takeResultLayer(out_val)

            if out_lyr and out_lyr.isValid():
                from .result_storage import add_permanent
                out_lyr.setName('Baumkronen (Baumarten)')
                apply_species_style(out_lyr)
                add_permanent(out_lyr,context,feedback)
                self.last_result_layer = out_lyr
                self.btn_uncertain.setEnabled(True)
                feedback.pushInfo("Kronen-Ergebnis-Layer wurde in QGIS geladen.")
            pt_val = results.get('OUTPUT_TREETOPS')
            if pt_val:
                if isinstance(pt_val, QgsVectorLayer):
                    pt_layer = pt_val
                elif isinstance(pt_val, str) and os.path.exists(pt_val):
                    pt_layer = QgsVectorLayer(pt_val, os.path.splitext(os.path.basename(pt_val))[0], "ogr")
                else:
                    pt_layer = context.takeResultLayer(pt_val)
                if pt_layer and pt_layer.isValid():
                    from .result_storage import add_permanent
                    pt_layer.setName('Baumkataster (Baumarten)')
                    apply_species_style(pt_layer)
                    add_permanent(pt_layer,context,feedback)
                    self.last_point_layer=pt_layer
                    feedback.pushInfo("Baumpunkte mit Baumarten und unveränderten Bestandeskennzahlen wurden geladen.")
        except Exception as err:
            feedback.reportError(f"Fehler bei der Berechnung: {err}", True)
        finally:
            self._running = False
            self.btn_back.setEnabled(True)
            self._active_feedback = None
            if self._dispose_requested:
                self.close()
    
    def request_dispose(self):
        self._dispose_requested = True
        if self._active_feedback is not None:
            self._active_feedback.cancel()
    
    def closeEvent(self, event):
        if self._running:
            event.ignore()
            return
        self._restore_map_tool()
        self._clear_all()
        super().closeEvent(event)

    def reject(self):
        if self._running:return
        self._restore_map_tool()
        self._clear_all()
        super().reject()

# =============================================================================
# 6. HAUPTALGORITHMUS (VERARBEITUNG & BESTANDES-BILANZ)
# =============================================================================

class InteractiveForestInventoryAlgorithm(QgsProcessingAlgorithm):
    INPUT_AOI = 'INPUT_AOI'
    INPUT_CROWNS = 'INPUT_CROWNS'
    INPUT_TREETOPS = 'INPUT_TREETOPS'
    INPUT_UAV = 'INPUT_UAV'
    INPUT_NDOM = 'INPUT_NDOM'
    MIN_HEIGHT = 'MIN_HEIGHT'
    CLIP_TO_REAL_CROWN = 'CLIP_TO_REAL_CROWN'
    SAMPLES_JSON = 'SAMPLES_JSON'
    PROJECT_CRS = 'PROJECT_CRS'
    CROWN_RADIUS = 'CROWN_RADIUS'
    OUTPUT_CROWNS = 'OUTPUT_CROWNS'
    OUTPUT_TREETOPS = 'OUTPUT_TREETOPS'

    def tr(self, string):
        return QCoreApplication.translate('Processing', string)

    def createInstance(self):
        return InteractiveForestInventoryAlgorithm()

    def name(self):
        return 'baumart'

    def flags(self):
        return super().flags() | QgsProcessingAlgorithm.Flag.FlagHideFromToolbox | QgsProcessingAlgorithm.Flag.FlagHideFromModeler

    def displayName(self):
        return self.tr('1b · Baumarten (optional)')

    def group(self):
        return ''

    def groupId(self):
        return ''

    def icon(self):
        icon_path = os.path.join(os.path.dirname(__file__), 'baumart.webp')
        if os.path.exists(icon_path):
            return QIcon(icon_path)
        return super().icon()

    def shortHelpString(self):
        return self.tr('Klassifiziert Baumkronen anhand eines RGB-Orthomosaiks und Trainingskronen. '
                       'Wählen Sie den Kronenlayer und Baumkataster aus demselben Bestandeslauf. '
                       'VFM/EFM, BHD und Höhe werden ausschließlich aus den Baumpunkten übernommen; '
                       'nicht eindeutig zuordnungsfähige Kronen erhalten NULL statt eines geschätzten Vorrats.')

    def createCustomParametersWidget(self, parent=None):
        return CustomTreeSpeciesDialog(self, parent)

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterVectorLayer(self.INPUT_AOI, self.tr('Untersuchungsgebiet / AOI (optional)'), [QgsProcessing.SourceType.TypeVectorPolygon], optional=True))
        self.addParameter(QgsProcessingParameterVectorLayer(self.INPUT_CROWNS, self.tr('Kronenflaechen-Layer (optional)'), [QgsProcessing.SourceType.TypeVectorPolygon], optional=True))
        self.addParameter(QgsProcessingParameterVectorLayer(self.INPUT_TREETOPS, self.tr('Baumpunkte aus Bestandesberechnung (optional; Quelle für VFM/EFM)'), [QgsProcessing.SourceType.TypeVectorPoint], optional=True))
        self.addParameter(QgsProcessingParameterRasterLayer(self.INPUT_UAV, self.tr('UAV RGB Bild')))
        self.addParameter(QgsProcessingParameterRasterLayer(self.INPUT_NDOM, self.tr('Normalhoehenmodell (optional)'), optional=True))
        self.addParameter(QgsProcessingParameterNumber(self.MIN_HEIGHT, self.tr('Mindesthoehe Krone (m)'), type=QgsProcessingParameterNumber.Type.Double, defaultValue=4.0))
        self.addParameter(QgsProcessingParameterBoolean(self.CLIP_TO_REAL_CROWN, self.tr('Auf echte Kronen-Polygone zuschneiden'), defaultValue=True))
        self.addParameter(QgsProcessingParameterString(self.SAMPLES_JSON, self.tr('Trainingsdaten JSON'), defaultValue=''))
        self.addParameter(QgsProcessingParameterString(self.PROJECT_CRS, self.tr('Projekt CRS'), defaultValue='EPSG:4326'))
        self.addParameter(QgsProcessingParameterNumber(self.CROWN_RADIUS, self.tr('Kronenradius (m)'), type=QgsProcessingParameterNumber.Type.Double, defaultValue=2.5))
        self.addParameter(QgsProcessingParameterFeatureSink(self.OUTPUT_CROWNS, self.tr('Erkannte Baumarten & Vorrat'), type=QgsProcessing.SourceType.TypeVectorPolygon))
        self.addParameter(QgsProcessingParameterFeatureSink(self.OUTPUT_TREETOPS, self.tr('Baumpunkte mit Baumarten'), type=QgsProcessing.SourceType.TypeVectorPoint, optional=True, createByDefault=False))

    def check_run_ids(self, tops, crowns, feedback):
        """Prevent mixing results from different Bestand runs; old runs use geometry check."""
        def values(layer):
            if layer and 'lauf_id' in layer.fields().names():
                return {v for f in layer.getFeatures() if (v := key_value(f, 'lauf_id')) is not None}
            return set()
        tp = values(tops)
        cr = values(crowns)
        if len(tp) > 1 or len(cr) > 1:
            raise QgsProcessingException('Baumpunkte oder Kronen enthalten mehrere Bestandesläufe. Bitte einen gemeinsamen Lauf auswählen.')
        if tp and cr and tp != cr:
            raise QgsProcessingException('Baumpunkte und Kronen stammen aus unterschiedlichen Bestandesläufen (lauf_id). Bitte passende Ergebnisse auswählen.')
        if crowns and not (tp and cr):
            feedback.pushWarning('Mindestens ein Layer hat keine Lauf-ID (ältere Ausgabe). Zuordnung über baum_id und Lageprüfung; bitte die zusammengehörigen Layer wählen.')

    def match_tree_points(self, extracted, tops, out_crs, aoi_geom_uav, uav_crs, context, feedback):
        """Return full scoped point features and one-to-one crown matches, never infer volumes."""
        if tops is None:
            for item in extracted:
                item['match_fid'] = None
                item['match_status'] = 'Keine Baumpunkte'
            return {}
        aoi_tops = None
        if aoi_geom_uav is not None:
            aoi_tops = QgsGeometry(aoi_geom_uav)
            if uav_crs != tops.crs():
                aoi_tops.transform(QgsCoordinateTransform(uav_crs, tops.crs(), context.transformContext()))
        tr = QgsCoordinateTransform(tops.crs(), out_crs, context.transformContext()) if tops.crs() != out_crs else None
        all_keys = set()
        records = {}
        by_key = {}
        point_geoms = {}
        index = QgsSpatialIndex()
        for i, feat in enumerate(tops.getFeatures()):
            if i % 2000 == 0 and feedback.isCanceled():
                raise QgsProcessingException('Berechnung abgebrochen.')
            key = key_value(feat, 'baum_id')
            if key is None:
                raise QgsProcessingException('Ein Baumpunkt hat keine baum_id. Bitte eindeutige Baum-ID verwenden.')
            if key in all_keys:
                raise QgsProcessingException(f'Doppelte baum_id im Baumpunkt-Layer: {key}. Eine eindeutige Zuordnung ist nicht möglich.')
            all_keys.add(key)
            geom = feat.geometry()
            if geom.isNull() or geom.isEmpty() or geom.isMultipart():
                raise QgsProcessingException(f'Baumpunkt {key} besitzt keine einzelne gültige Punktgeometrie.')
            if aoi_tops is not None and not aoi_tops.intersects(geom):
                continue
            fid = feat.id()
            records[fid] = feat
            by_key[key] = fid
            mapped = QgsGeometry(geom)
            if tr:
                mapped.transform(tr)
            point_geoms[fid] = mapped
            ix = QgsFeature(fid)
            ix.setGeometry(mapped)
            index.addFeature(ix)

        # Original crown geometry before optional RGB clipping must enclose the top.
        # A tree can be assigned at most once.
        claims = defaultdict(list)
        for i, item in enumerate(extracted):
            if i % 2000 == 0 and feedback.isCanceled():
                raise QgsProcessingException('Berechnung abgebrochen.')
            item['match_fid'] = None
            g = item['match_geom']
            if g.isNull() or g.isEmpty():
                item['match_status'] = 'Keine Geometrie'
                continue
            if not g.isGeosValid():
                g = g.makeValid()
            if item.get('has_id'):
                key = item.get('baum_id')
                if key is None or key not in by_key:
                    item['match_status'] = 'Kein Baumpunkt zur ID'
                    continue
                fid = by_key[key]
                if not g.intersects(point_geoms[fid]):
                    item['match_status'] = 'ID passt räumlich nicht'
                    continue
                run = item.get('lauf_id')
                point_run = key_value(records[fid], 'lauf_id')
                if run and point_run and run != point_run:
                    item['match_status'] = 'Abweichende Lauf-ID'
                    continue
                item['match_status'] = 'Baum-ID + Lage'
            else:
                ids = [fid for fid in index.intersects(g.boundingBox()) if g.intersects(point_geoms[fid])]
                if len(ids) != 1:
                    item['match_status'] = 'Mehrere Baumpunkte' if ids else 'Kein Baumpunkt'
                    continue
                fid = ids[0]
                item['match_status'] = 'Eindeutige Lage'
            claims[fid].append(i)
            item['match_fid'] = fid
        for fid, iseq in claims.items():
            if len(iseq) > 1:
                for i in iseq:
                    extracted[i]['match_status'] = 'Baumpunkt mehrfach beansprucht'
                    extracted[i]['match_fid'] = None
        reasons = Counter(x['match_status'] for x in extracted if x['match_fid'] is None)
        for reason, count in sorted(reasons.items()):
            feedback.pushWarning(f'{count} Kronen ohne Vorratszuordnung: {reason}.')
        return records

    def write_classified_points(self, parameters, context, feedback, tops, records, classified):
        """Copy the authoritative points and enrich only classification attributes."""
        if tops is None:
            return None
        from .processing_inputs import calculation_fields
        fields = calculation_fields(tops.fields())
        extensions = [
            QgsField('baumart', QVariant.String, len=100),
            QgsField('referenz', QVariant.String, len=10),
            QgsField('konfidenz_pct', QVariant.Double),
            QgsField('zuordnung', QVariant.String, len=80),
        ]
        for fld in extensions:
            if fields.indexFromName(fld.name()) < 0:
                fields.append(fld)
        sink, dest = self.parameterAsSink(
            parameters, self.OUTPUT_TREETOPS, context, fields, tops.wkbType(), tops.crs())
        if sink is None:
            raise QgsProcessingException('Baumpunkte-Ergebnis konnte nicht angelegt werden.')
        for i, (fid, orig) in enumerate(records.items()):
            if i % 2000 == 0 and feedback.isCanceled():
                raise QgsProcessingException('Berechnung abgebrochen.')
            attrs = orig.attributes() + [None] * (len(fields) - len(orig.attributes()))
            values = classified.get(fid, ('Nicht klassifiziert', None, None, 'Keine eindeutige klassifizierte Krone'))
            for field, val in zip(('baumart', 'referenz', 'konfidenz_pct', 'zuordnung'), values):
                attrs[fields.indexFromName(field)] = val
            nf = QgsFeature(fields)
            nf.setGeometry(orig.geometry())
            nf.setAttributes(attrs)
            if not sink.addFeature(nf, QgsFeatureSink.Flag.FastInsert):
                raise QgsProcessingException('Klassifizierter Baumpunkt konnte nicht gespeichert werden.')
        del sink
        return dest

    def _rasterize_poly(self, geom_wkt, proj_wkt, x0, y0, win_w, win_h, gt):
        sub_gt = (gt[0] + x0 * gt[1], gt[1], 0.0, gt[3] + y0 * gt[5], 0.0, gt[5])
        mask_ds = gdal.GetDriverByName('MEM').Create('', win_w, win_h, 1, gdal.GDT_Byte)
        mask_ds.SetGeoTransform(sub_gt)
        mask_ds.SetProjection(proj_wkt)
        ogr_ds = ogr.GetDriverByName('Memory').CreateDataSource('p')
        srs = osr.SpatialReference()
        srs.ImportFromWkt(proj_wkt)
        lyr = ogr_ds.CreateLayer('p', srs=srs, geom_type=ogr.wkbPolygon)
        f = ogr.Feature(lyr.GetLayerDefn())
        f.SetGeometry(ogr.CreateGeometryFromWkt(geom_wkt))
        lyr.CreateFeature(f)
        gdal.RasterizeLayer(mask_ds, [1], lyr, burn_values=[1])
        return mask_ds.GetRasterBand(1).ReadAsArray().astype(bool)

    def processAlgorithm(self, parameters, context, feedback):
        aoi_lyr = self.parameterAsVectorLayer(parameters, self.INPUT_AOI, context)
        crown_lyr = self.parameterAsVectorLayer(parameters, self.INPUT_CROWNS, context)
        tops_lyr = self.parameterAsVectorLayer(parameters, self.INPUT_TREETOPS, context)
        uav_lyr = self.parameterAsRasterLayer(parameters, self.INPUT_UAV, context)
        ndom_lyr = self.parameterAsRasterLayer(parameters, self.INPUT_NDOM, context)
        min_h = self.parameterAsDouble(parameters, self.MIN_HEIGHT, context)
        clip_real = self.parameterAsBoolean(parameters, self.CLIP_TO_REAL_CROWN, context)
        samples = json.loads(self.parameterAsString(parameters, self.SAMPLES_JSON, context))
        proj_crs_id = self.parameterAsString(parameters, self.PROJECT_CRS, context)
        radius_m = self.parameterAsDouble(parameters, self.CROWN_RADIUS, context)

        if crown_lyr and crown_lyr.featureCount() == 0:
            raise QgsProcessingException('Der gewählte Kronenlayer enthält keine Kronen. Bitte Eingangsdaten prüfen.')
        if tops_lyr:
            missing = {'baum_id', 'Baumhoehe', 'BHD', 'VFM'} - set(tops_lyr.fields().names())
            if missing:
                raise QgsProcessingException('Im Baumpunkt-Layer fehlen erforderliche Felder: ' + ', '.join(sorted(missing)))
            if 'EFM' not in tops_lyr.fields().names():
                feedback.pushWarning('Baumpunkte enthalten kein EFM-Feld. EFM bleibt NULL (keine neue Schätzung).')
            self.check_run_ids(tops_lyr, crown_lyr, feedback)
            parameters = dict(parameters)
            if not parameters.get(self.OUTPUT_TREETOPS):
                parameters[self.OUTPUT_TREETOPS] = 'TEMPORARY_OUTPUT'
        else:
            feedback.pushWarning('Keine Baumpunkte gewählt: ausschließlich Baumarten-Klassifikation; BHD, VFM und EFM bleiben NULL.')
        # Avoid overwriting the input or placing both default-layer results in one file.
        outputs = [parameters.get(self.OUTPUT_CROWNS), parameters.get(self.OUTPUT_TREETOPS) if tops_lyr else None]
        input_paths = {os.path.normcase(os.path.abspath(lyr.source().split('|')[0]))
                       for lyr in (tops_lyr, crown_lyr, aoi_lyr) if lyr and lyr.providerType() == 'ogr'}
        paths = [os.path.normcase(os.path.abspath(o.split('|')[0])) for o in outputs
                 if isinstance(o,str) and os.path.splitext(o)[1].lower() in ('.gpkg','.shp','.geojson')]
        if len(paths) != len(set(paths)) or any(o in input_paths for o in paths):
            raise QgsProcessingException('Bitte getrennte Ergebnisdateien wählen und keine Eingabedatei überschreiben.')
        if not uav_lyr or not uav_lyr.isValid():
            raise QgsProcessingException('UAV-Bild ist ungueltig.')
        if uav_lyr.crs().isGeographic() or uav_lyr.crs().mapUnits() != QgsUnitTypes.DistanceUnit.DistanceMeters:
            raise QgsProcessingException('Das UAV-Bild muss in einem projizierten CRS mit Metern vorliegen.')
        if len(samples) < 2:
            raise QgsProcessingException('Bitte mindestens 2 Trainingsbaeume auswaehlen.')

        ds = gdal.Open(uav_lyr.source())
        if ds is None or ds.RasterCount < 3:
            raise QgsProcessingException('UAV-Bild benoetigt mindestens 3 RGB-Baender.')

        ds_ndom = gdal.Open(ndom_lyr.source()) if (ndom_lyr and ndom_lyr.isValid()) else None
        gt = ds.GetGeoTransform()
        inv_gt = gdal.InvGeoTransform(gt)
        w, h = ds.RasterXSize, ds.RasterYSize
        proj_wkt = ds.GetProjection()
        if abs(gt[2]) > 1e-8 or abs(gt[4]) > 1e-8:
            raise QgsProcessingException('Gedrehte RGB-Raster werden nicht unterstützt.')
        if abs(abs(gt[1])-abs(gt[5])) > 1e-6:
            raise QgsProcessingException('Das RGB-Raster muss quadratische Pixel besitzen.')
        px_size_m = abs(gt[1])
        px_area_m2 = abs(gt[1] * gt[5])

        # AOI vorbereiten (falls gewaehlt)
        aoi_geom_uav = None
        if aoi_lyr and aoi_lyr.isValid() and aoi_lyr.featureCount() > 0:
            geoms = [f.geometry() for f in aoi_lyr.getFeatures() if not f.geometry().isNull() and not f.geometry().isEmpty()]
            if geoms:
                aoi_geom_uav = QgsGeometry.unaryUnion(geoms)
                if aoi_lyr.crs() != uav_lyr.crs():
                    tr_aoi = QgsCoordinateTransform(aoi_lyr.crs(), uav_lyr.crs(), context.transformContext())
                    aoi_geom_uav.transform(tr_aoi)
                feedback.pushInfo(f'AOI-Filter aktiv: Untersuche nur Bereich innerhalb "{aoi_lyr.name()}".')

        extracted = []
        train_map = {s['fid']: s['species'] for s in samples if s.get('fid', -1) >= 0}

        # =====================================================================
        # FALL A: VORHANDENER KRONENFLAECHEN-LAYER (z. B. Voronoi)
        # =====================================================================
        if crown_lyr and crown_lyr.isValid() and crown_lyr.featureCount() > 0:
            total = crown_lyr.featureCount()
            feedback.pushInfo(f'Analysiere {total} Kronenflaechen (3D-Form, Textur & CIE-Lab)...')
            to_uav_crs = QgsCoordinateTransform(crown_lyr.crs(), uav_lyr.crs(), context.transformContext()) if crown_lyr.crs() != uav_lyr.crs() else None
            to_out_crs = QgsCoordinateTransform(uav_lyr.crs(), crown_lyr.crs(), context.transformContext()) if crown_lyr.crs() != uav_lyr.crs() else None

            for idx, feat in enumerate(crown_lyr.getFeatures()):
                if feedback.isCanceled():
                    raise QgsProcessingException('Berechnung abgebrochen.')
                geom = feat.geometry()
                if geom.isNull() or geom.isEmpty():
                    continue

                g_uav = QgsGeometry(geom)
                if to_uav_crs:
                    g_uav.transform(to_uav_crs)

                # AOI-Pruefung (Trainingsbaeume immer behalten, Rest auf AOI filtern)
                if aoi_geom_uav is not None and feat.id() not in train_map:
                    if not aoi_geom_uav.intersects(g_uav):
                        continue

                bbox = g_uav.boundingBox()
                px0, py0 = gdal.ApplyGeoTransform(inv_gt, bbox.xMinimum(), bbox.yMaximum())
                px1, py1 = gdal.ApplyGeoTransform(inv_gt, bbox.xMaximum(), bbox.yMinimum())
                x0, y0 = max(0, int(math.floor(min(px0, px1)))), max(0, int(math.floor(min(py0, py1))))
                x1, y1 = min(w, int(math.ceil(max(px0, px1))) + 1), min(h, int(math.ceil(max(py0, py1))) + 1)
                win_w, win_h = x1 - x0, y1 - y0
                if win_w < 3 or win_h < 3:
                    continue

                sub_gt = (gt[0] + x0 * gt[1], gt[1], 0.0, gt[3] + y0 * gt[5], 0.0, gt[5])
                poly_mask = self._rasterize_poly(g_uav.asWkt(), proj_wkt, x0, y0, win_w, win_h, gt)
                r = ds.GetRasterBand(1).ReadAsArray(x0, y0, win_w, win_h).astype(np.float32)
                g = ds.GetRasterBand(2).ReadAsArray(x0, y0, win_w, win_h).astype(np.float32)
                b = ds.GetRasterBand(3).ReadAsArray(x0, y0, win_w, win_h).astype(np.float32)

                h_max_val = 0.0
                if 'Baumhoehe' in feat.fields().names():
                    try:
                        h_max_val = float(feat['Baumhoehe'])
                    except (ValueError, TypeError):
                        pass
                if ds_ndom is not None and h_max_val <= 0.0:
                    center_pt = g_uav.centroid().asPoint()
                    if uav_lyr.crs() != ndom_lyr.crs():
                        tr_ndom = QgsCoordinateTransform(uav_lyr.crs(), ndom_lyr.crs(), context.transformContext())
                        center_pt = tr_ndom.transform(center_pt)

                    ndom_gt = ds_ndom.GetGeoTransform()
                    ndom_inv = gdal.InvGeoTransform(ndom_gt)
                    npx_f, npy_f = gdal.ApplyGeoTransform(ndom_inv, center_pt.x(), center_pt.y())
                    npx, npy = int(round(npx_f)), int(round(npy_f))

                    if 0 <= npx < ds_ndom.RasterXSize and 0 <= npy < ds_ndom.RasterYSize:
                        nx0, ny0 = max(0, npx - 1), max(0, npy - 1)
                        nx1, ny1 = min(ds_ndom.RasterXSize, npx + 2), min(ds_ndom.RasterYSize, npy + 2)
                        h_patch = ds_ndom.GetRasterBand(1).ReadAsArray(nx0, ny0, nx1 - nx0, ny1 - ny0).astype(np.float32)
                        ndom_nodata = ds_ndom.GetRasterBand(1).GetNoDataValue()
                        if ndom_nodata is not None:
                            h_patch = np.where(np.isclose(h_patch, ndom_nodata), np.nan, h_patch)
                        h_patch = np.where((h_patch < -5.0) | (h_patch > 100.0), np.nan, h_patch)

                        if not np.all(np.isnan(h_patch)):
                            h_max_val = float(np.nanmax(h_patch))
                            if h_max_val < min_h:
                                continue

                if h_max_val > 0 and h_max_val < min_h:
                    continue
                exg = 2.0 * g - r - b
                autumn = (r + g) * 0.5 - b
                bright = (r + g + b) / 3.0
                veg_mask = poly_mask & ((exg > 4.0) | (autumn > 12.0)) & (bright > 25.0)
                if np.sum(veg_mask) < 4:
                    veg_mask = poly_mask & (bright > 20.0)
                if np.sum(veg_mask) < 4:
                    continue

                out_geom = geom
                if clip_real:
                    real_poly = mask_to_polygon(veg_mask, sub_gt, proj_wkt, px_size_m * 1.1)
                    if real_poly is not None:
                        if to_out_crs:
                            real_poly.transform(to_out_crs)
                        real_poly = real_poly.intersection(geom)
                        if not real_poly.isEmpty() and real_poly.type() == QgsWkbTypes.GeometryType.PolygonGeometry:
                            out_geom = real_poly

                f_vec = extract_crown_features(r, g, b, veg_mask, px_size_m, h_win=None)
                extracted.append({
                    'id': feat.id(),
                    'geom': out_geom,
                    'match_geom': QgsGeometry(geom),
                    'has_id': 'baum_id' in feat.fields().names(),
                    'baum_id': key_value(feat, 'baum_id'),
                    'lauf_id': key_value(feat, 'lauf_id'),
                    'vec': f_vec,
                    'ref': train_map.get(feat.id(), None),
                    'area_m2': float(np.sum(veg_mask)) * px_area_m2,
                    'hoehe_m': h_max_val,
                    'kompakt': float(f_vec[0]),
                    'kegel': float(f_vec[1])
                })

                if idx % 200 == 0:
                    feedback.setProgress(int((idx / total) * 85))
            out_crs = crown_lyr.crs()

        # =====================================================================
        # FALL B: KEIN KRONEN-LAYER -> SPEICHERSCHONENDER RADIUS-MODUS
        # =====================================================================
        else:
            feedback.pushInfo('Segmentiere Baumkronen speicherschonend aus dem UAV-Bild (Radius-Modus)...')
            feedback.setProgress(10)

            src_crs = QgsCoordinateReferenceSystem(proj_crs_id)
            tr_to_uav = QgsCoordinateTransform(src_crs, uav_lyr.crs(), context.transformContext()) if src_crs != uav_lyr.crs() else None

            rad_px_orig = max(4, int(round(radius_m / px_size_m)))
            yy_t, xx_t = np.ogrid[-rad_px_orig:rad_px_orig + 1, -rad_px_orig:rad_px_orig + 1]
            circle_mask_orig = (xx_t ** 2 + yy_t ** 2) <= (rad_px_orig ** 2)

            direct_train_samples = []
            for s in samples:
                pt = QgsPointXY(s['x'], s['y'])
                if tr_to_uav:
                    pt = tr_to_uav.transform(pt)
                px_f, py_f = gdal.ApplyGeoTransform(inv_gt, pt.x(), pt.y())
                px, py = int(round(px_f)), int(round(py_f))

                if rad_px_orig <= px < w - rad_px_orig and rad_px_orig <= py < h - rad_px_orig:
                    win = 2 * rad_px_orig + 1
                    r_p = ds.GetRasterBand(1).ReadAsArray(px - rad_px_orig, py - rad_px_orig, win, win).astype(np.float32)
                    g_p = ds.GetRasterBand(2).ReadAsArray(px - rad_px_orig, py - rad_px_orig, win, win).astype(np.float32)
                    b_p = ds.GetRasterBand(3).ReadAsArray(px - rad_px_orig, py - rad_px_orig, win, win).astype(np.float32)

                    exg_p = 2.0 * g_p - r_p - b_p
                    aut_p = (r_p + g_p) * 0.5 - b_p
                    br_p = (r_p + g_p + b_p) / 3.0
                    vmask_p = circle_mask_orig & ((exg_p > 4.0) | (aut_p > 12.0)) & (br_p > 25.0)
                    if np.sum(vmask_p) < 6:
                        vmask_p = circle_mask_orig & (br_p > 20.0)

                    if np.sum(vmask_p) >= 6:
                        f_vec_p = extract_crown_features(r_p, g_p, b_p, vmask_p, px_size_m)
                        direct_train_samples.append((f_vec_p, s['species']))

            feedback.pushInfo(f'{len(direct_train_samples)} Trainingspunkte im Radius {radius_m:.1f} m ausgewertet.')
            feedback.setProgress(25)

            target_px_m = max(px_size_m, 0.15)
            scale = max(1, int(round(target_px_m / px_size_m)))
            if max(w // scale, h // scale) > 4500:
                scale = max(scale, int(math.ceil(max(w, h) / 4500.0)))

            ws, hs = w // scale, h // scale
            px_size_s = px_size_m * scale
            gt_s = (gt[0], gt[1] * w/ws, 0.0, gt[3], 0.0, gt[5] * h/hs)
            px_size_s = abs(gt_s[1])

            r_s = ds.GetRasterBand(1).ReadAsArray(0, 0, w, h, ws, hs).astype(np.float32)
            g_s = ds.GetRasterBand(2).ReadAsArray(0, 0, w, h, ws, hs).astype(np.float32)
            b_s = ds.GetRasterBand(3).ReadAsArray(0, 0, w, h, ws, hs).astype(np.float32)

            brightness = (r_s + g_s + b_s) / 3.0
            exg = 2.0 * g_s - r_s - b_s
            autumn_idx = (r_s + g_s) * 0.5 - b_s
            sat_full = np.maximum(np.maximum(r_s, g_s), b_s) - np.minimum(np.minimum(r_s, g_s), b_s)
            forest_mask = ((exg > 6.0) | ((autumn_idx > 15.0) & (sat_full > 18.0))) & (brightness > 25.0)

            # AOI-Maske anwenden (falls gewaehlt)
            if aoi_geom_uav is not None:
                aoi_mask_s = self._rasterize_poly(aoi_geom_uav.asWkt(), proj_wkt, 0, 0, ws, hs, gt_s)
                forest_mask = forest_mask & aoi_mask_s

            # Optionales nDOM auf Arbeitsaufloesung bringen
            h_s = None
            if ds_ndom is not None:
                mem_ndom_s = gdal.GetDriverByName('MEM').Create('', ws, hs, 1, gdal.GDT_Float32)
                mem_ndom_s.SetGeoTransform(gt_s)
                mem_ndom_s.SetProjection(proj_wkt)
                gdal.ReprojectImage(ds_ndom, mem_ndom_s, ds_ndom.GetProjection(), proj_wkt, gdal.GRA_Bilinear)
                h_s = mem_ndom_s.GetRasterBand(1).ReadAsArray()
                valid_h = (h_s > -5.0) & (h_s < 100.0)
                if np.any(valid_h):
                    forest_mask = forest_mask & (h_s >= min_h)

            min_dist_px = max(2, int(round(radius_m / px_size_s)))
            surf_base = h_s if (h_s is not None and np.any(forest_mask)) else (
                brightness * 0.75 + np.maximum(0, exg) * 0.15 + np.maximum(0, autumn_idx) * 0.10
            )
            smooth_surf = ndimage.gaussian_filter(surf_base.astype(np.float32), sigma=max(1.0, min_dist_px * 0.45))
            seeds_mask = (smooth_surf == ndimage.maximum_filter(smooth_surf, size=min_dist_px * 2 + 1)) & forest_mask

            markers, num_trees = ndimage.label(seeds_mask)
            if num_trees == 0:
                raise QgsProcessingException('Keine Baumkronen im Untersuchungsbereich erkannt. Bitte AOI, Min. Hoehe oder Radius pruefen.')

            feedback.pushInfo(f'Segmentiere {num_trees} erkannte Baumkronen...')
            feedback.setProgress(55)

            relief = np.max(smooth_surf) - smooth_surf
            relief_u16 = np.clip((relief / (np.max(relief) + 1e-5)) * 65534, 0, 65534).astype(np.uint16)
            labels = ndimage.watershed_ift(relief_u16, markers)
            labels[~forest_mask] = 0

            del relief, relief_u16, smooth_surf, seeds_mask

            mem_lbl = gdal.GetDriverByName('MEM').Create('', ws, hs, 1, gdal.GDT_Int32)
            mem_lbl.SetGeoTransform(gt_s)
            mem_lbl.SetProjection(proj_wkt)
            mem_lbl.GetRasterBand(1).WriteArray(labels)
            ogr_ds = ogr.GetDriverByName('Memory').CreateDataSource('c')
            srs = osr.SpatialReference()
            srs.ImportFromWkt(proj_wkt)
            ogr_lyr = ogr_ds.CreateLayer('c', srs=srs, geom_type=ogr.wkbPolygon)
            ogr_lyr.CreateField(ogr.FieldDefn('tid', ogr.OFTInteger))
            gdal.Polygonize(mem_lbl.GetRasterBand(1), mem_lbl.GetRasterBand(1), ogr_lyr, 0)

            geoms_by_id = {}
            for f in ogr_lyr:
                tid = f.GetField('tid')
                if tid > 0:
                    gq = QgsGeometry.fromWkt(f.GetGeometryRef().ExportToWkt())
                    geoms_by_id[tid] = geoms_by_id[tid].combine(gq) if tid in geoms_by_id else gq

            slices = ndimage.find_objects(labels)
            px_area_s = abs(gt_s[1] * gt_s[5])
            for tid in range(1, num_trees + 1):
                slc = slices[tid - 1] if (tid - 1) < len(slices) else None
                if slc is None or tid not in geoms_by_id:
                    continue
                mask = (labels[slc] == tid)
                if np.sum(mask) < 4:
                    continue
                h_sub = h_s[slc] if h_s is not None else None
                h_max_val = float(np.percentile(h_sub[mask], 98)) if (h_sub is not None and np.any(mask)) else 0.0
                f_vec = extract_crown_features(r_s[slc], g_s[slc], b_s[slc], mask, px_size_s, h_win=h_sub)
                extracted.append({
                    'id': tid,
                    'geom': geoms_by_id[tid].simplify(px_size_s * 1.1),
                    'match_geom': geoms_by_id[tid],
                    'has_id': False,
                    'baum_id': None, 'lauf_id': None,
                    'vec': f_vec,
                    'ref': None,
                    'area_m2': float(np.sum(mask)) * px_area_s,
                    'hoehe_m': h_max_val,
                    'kompakt': float(f_vec[0]),
                    'kegel': float(f_vec[1])
                })

            for f_vec_p, sp_p in direct_train_samples:
                samples.append({'fid': -1, 'species': sp_p, 'x': 0, 'y': 0, 'features': f_vec_p.tolist()})

            out_crs = uav_lyr.crs()

        if not extracted:
            raise QgsProcessingException('Keine gueltigen Baumkronen gefunden.')

        X_all = np.vstack([x['vec'] for x in extracted])
        tr_idx = [i for i, x in enumerate(extracted) if x['ref'] is not None]
        tr_labels = [extracted[i]['ref'] for i in tr_idx]

        ext_vecs = [s['features'] for s in samples if s.get('features') is not None and len(s['features']) == X_all.shape[1]]
        ext_labels = [s['species'] for s in samples if s.get('features') is not None and len(s['features']) == X_all.shape[1]]

        preds, confs, used_rf = classify_crowns(X_all, tr_idx, tr_labels, ext_vecs, ext_labels)
        model_info = "Random Forest + Fisher-kNN" if used_rf else "Fisher-gewichtetes k-NN"
        feedback.pushInfo(f'Klassifikationsmodell aktiv: {model_info}')

        # Classify first, then join authoritative point metrics using original crown geometry.
        records = self.match_tree_points(
            extracted, tops_lyr, out_crs, aoi_geom_uav, uav_lyr.crs(), context, feedback)

        out_fields = QgsFields()
        out_fields.append(QgsField('id', QVariant.LongLong))
        id_source = tops_lyr if tops_lyr else crown_lyr
        if id_source and 'baum_id' in id_source.fields().names():
            out_fields.append(QgsField(id_source.fields().field('baum_id')))
        else:
            out_fields.append(QgsField('baum_id', QVariant.String))
        out_fields.append(QgsField('lauf_id', QVariant.String, len=36))
        out_fields.append(QgsField('GST', QVariant.String, len=100))
        out_fields.append(QgsField('baumart', QVariant.String, len=100))
        out_fields.append(QgsField('referenz', QVariant.String))
        out_fields.append(QgsField('konfidenz_pct', QVariant.Double))
        out_fields.append(QgsField('zuordnung', QVariant.String, len=80))
        out_fields.append(QgsField('krone_m2', QVariant.Double))
        out_fields.append(QgsField('kronen_gesamt_m2', QVariant.Double))
        out_fields.append(QgsField('hoehe_m', QVariant.Double))
        out_fields.append(QgsField('bhd_cm', QVariant.Double))
        out_fields.append(QgsField('vorrat_vfm', QVariant.Double))
        out_fields.append(QgsField('vorrat_efm', QVariant.Double))
        out_fields.append(QgsField('form_kompakt', QVariant.Double))
        out_fields.append(QgsField('form_kegel', QVariant.Double))

        from .processing_inputs import calculation_fields
        out_fields=calculation_fields(out_fields)
        sink, dest_id = self.parameterAsSink(
            parameters, self.OUTPUT_CROWNS, context, out_fields,
            QgsWkbTypes.Type.MultiPolygon, out_crs)
        if sink is None:
            raise QgsProcessingException('Ergebnislayer konnte nicht angelegt werden.')

        classified = {}
        species_points = defaultdict(list)
        species_crown_counts = Counter()
        for i, item in enumerate(extracted):
            if feedback.isCanceled():
                raise QgsProcessingException('Berechnung abgebrochen.')
            if item['ref'] is not None:
                best_sp, conf, is_ref = item['ref'], 100.0, 'Ja'
            else:
                best_sp, conf, is_ref = preds[i], confs[i], 'Nein'

            species_crown_counts[best_sp] += 1
            feat = records.get(item['match_fid'])
            if feat is not None:
                classified[item['match_fid']] = (best_sp, is_ref, round(conf, 1), item['match_status'])
                species_points[best_sp].append(feat)
                tree_key = field_value(feat, 'baum_id')
                run_key = field_value(feat, 'lauf_id') or item.get('lauf_id')
                gst = field_value(feat, 'GST')
                crown_area = numeric_value(feat, 'kronen_gesamt_m2')
                if crown_area is None:
                    crown_area = numeric_value(feat, 'kronen_m2')
                height = numeric_value(feat, 'Baumhoehe')
                dbh = numeric_value(feat, 'BHD')
                vfm = numeric_value(feat, 'VFM')
                efm = numeric_value(feat, 'EFM')
            else:
                tree_key = item.get('baum_id')
                run_key = item.get('lauf_id')
                gst = crown_area = dbh = vfm = efm = None
                height = item['hoehe_m'] if item['hoehe_m'] > 0 else None

            nf = QgsFeature(out_fields)
            geom_out = QgsGeometry(item['geom'])
            if not geom_out.isGeosValid():
                geom_out = geom_out.makeValid()
            if geom_out.type() != QgsWkbTypes.GeometryType.PolygonGeometry or geom_out.isEmpty():
                raise QgsProcessingException('Ungültige Kronengeometrie bei Segment-ID ' + str(item['id']))
            geom_out.convertToMultiType()
            nf.setGeometry(geom_out)
            nf.setAttributes([
                item['id'], tree_key, run_key, str(gst) if gst is not None else None,
                best_sp, is_ref, round(conf, 1), item['match_status'],
                round(item['area_m2'], 2), crown_area, height, dbh, vfm, efm,
                round(item['kompakt'], 3), round(item['kegel'], 3)
            ])
            if not sink.addFeature(nf, QgsFeatureSink.Flag.FastInsert):
                raise QgsProcessingException('Kronengeometrie konnte nicht gespeichert werden.')
        del sink

        results = {self.OUTPUT_CROWNS: dest_id}
        if tops_lyr is not None:
            results[self.OUTPUT_TREETOPS] = self.write_classified_points(
                parameters, context, feedback, tops_lyr, records, classified)

        feedback.pushInfo('=================================================================')
        feedback.pushInfo(f'BAUMARTEN-ERGEBNIS: {len(extracted)} klassifizierte Kronen')
        if tops_lyr is None:
            feedback.pushInfo('Keine Vorratsbilanz: Es wurden keine berechneten Baumpunkte gewählt.')
            for sp, n in sorted(species_crown_counts.items()):
                feedback.pushInfo(f'  {sp}: {n} Kronen')
        else:
            all_points = list(records.values())
            linked = [records[fid] for fid in classified]
            unlinked = [f for fid, f in records.items() if fid not in classified]
            total = len(all_points)
            feedback.pushInfo(f'BAUMPUNKTE: {total} im Auswertungsgebiet, {len(linked)} zugeordnet, {len(unlinked)} nicht klassifiziert')
            if total:
                feedback.pushInfo(f'Zuordnungsquote: {100.0*len(linked)/total:.1f} %')
            total_vfm = stats_sum(all_points, 'VFM')
            total_efm = stats_sum(all_points, 'EFM')
            def volume_share(val, denom):
                return 'n. v.' if val is None or denom is None or denom <= 0 else f'{100*val/denom:.1f} %'
            for fld in ('VFM','EFM'):
                if any(numeric_value(f, fld) is None for f in all_points):
                    feedback.pushWarning(f'Mindestens ein Baumpunkt hat keinen gültigen {fld}-Wert: Summe und Anteile beziehen sich auf vorhandene Werte.')
            for sp in sorted(species_crown_counts):
                fs = species_points.get(sp, [])
                n = len(fs)
                pct = (100.0 * n / total) if total else 0.0
                sv, se = stats_sum(fs, 'VFM'), stats_sum(fs, 'EFM')
                feedback.pushInfo(f'  {sp}: {species_crown_counts[sp]} Kronen | {n} Baumpunkte ({pct:.1f} %) | '
                                  f'VFM {fmt_volume(sv)} ({volume_share(sv,total_vfm)}) | EFM {fmt_volume(se)} ({volume_share(se,total_efm)})')
            feedback.pushInfo(f'  Nicht klassifiziert: {len(unlinked)} Baumpunkte | '
                              f'VFM {fmt_volume(stats_sum(unlinked, "VFM"))} | EFM {fmt_volume(stats_sum(unlinked, "EFM"))}')
            feedback.pushInfo(f'  Gesamt (Originalpunkte): VFM {fmt_volume(stats_sum(all_points, "VFM"))} | '
                              f'EFM {fmt_volume(stats_sum(all_points, "EFM"))}')
            feedback.pushInfo('Anteile der Baumarten beziehen sich auf alle Baumpunkte bzw. die bekannten Gesamt-VFM/EFM im Auswertungsgebiet.')
            feedback.pushInfo('Nicht zugeordnete und fehlende Werte werden nicht zu 0 oder neu geschätzt.')
        feedback.pushInfo('=================================================================')

        feedback.setProgress(100)
        ds = None
        ds_ndom = None
        return results
