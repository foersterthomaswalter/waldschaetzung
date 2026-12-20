from .result_storage import default_folder
import os
import time
import heapq
import uuid
import math
import json
from collections import defaultdict
import numpy as np
from scipy.ndimage import maximum_filter, label, maximum_position, distance_transform_edt, uniform_filter
from osgeo import gdal, ogr, osr
from qgis.PyQt.QtCore import QCoreApplication, QVariant
from qgis.PyQt.QtGui import QColor, QIcon
from qgis.core import (
    QgsProcessing,
    QgsFeatureSource,
    QgsProcessingException,
    QgsSpatialIndex,
    QgsRectangle,
    QgsUnitTypes,
    QgsExpression,
    NULL,
    QgsProcessingAlgorithm,
    QgsProcessingOutputVectorLayer,
    QgsProcessingOutputString,
    QgsProcessingOutputFile,
    QgsProcessingParameterString,
    QgsProcessingParameterDefinition,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterField,
    QgsProcessingParameterRasterLayer,
    QgsProcessingParameterNumber,
    QgsProcessingParameterEnum,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterFolderDestination,
    QgsProcessingUtils,
    QgsVectorLayer,
    QgsFeature,
    QgsGeometry,
    QgsPointXY,
    QgsField,
    QgsSymbol,
    QgsProperty,
    QgsProject,
    QgsRendererRange,
    QgsGraduatedSymbolRenderer,
    QgsRendererCategory,
    QgsCategorizedSymbolRenderer,
    QgsWkbTypes,
    QgsEffectStack,
    QgsDrawSourceEffect,
    QgsDropShadowEffect
)
import processing
from .forest_metrics import enrich_areas, EXTRA_FIELDS, key, val
from .inventory_package import path_for, uri, species_layers, save_package, read_package, publish_inventory

class ForstTreeTopsVoronoi(QgsProcessingAlgorithm):
    # =========================================================================
    # 1. PARAMETER-KONSTANTEN
    # =========================================================================
    INPUT_AOI = 'INPUT_AOI'
    GST_FIELD = 'GST_FIELD'
    INPUT_NDOM = 'INPUT_NDOM'

    MIN_TREE_HEIGHT = 'MIN_TREE_HEIGHT'
    WINDOW_SIZE_M = 'WINDOW_SIZE_M'
    SNAP_DIST_M = 'SNAP_DIST_M'
    MAX_CROWN_RADIUS = 'MAX_CROWN_RADIUS'
    CROWN_METHOD = 'CROWN_METHOD'
    CROWN_MIN_HEIGHT = 'CROWN_MIN_HEIGHT'
    CROWN_REL_HEIGHT = 'CROWN_REL_HEIGHT'

    WALDTYP = 'WALDTYP'
    HOEHENSTUFE = 'HOEHENSTUFE'
    WUECHSIGKEIT = 'WUECHSIGKEIT'
    USE_CROWN_BHD = 'USE_CROWN_BHD'
    ERNTEVERLUST_PCT = 'ERNTEVERLUST_PCT'

    MIN_BESTAND_M2 = 'MIN_BESTAND_M2'
    GAP_MIN_M2 = 'GAP_MIN_M2'
    GAP_MAX_HEIGHT = 'GAP_MAX_HEIGHT'
    GAP_MAX_COVER = 'GAP_MAX_COVER'
    GAP_MIN_WIDTH = 'GAP_MIN_WIDTH'
    PLENTER_RADIUS = 'PLENTER_RADIUS'
    PLENTER_MIN_CLASSES = 'PLENTER_MIN_CLASSES'

    OUTPUT_FOLDER = 'OUTPUT_FOLDER'
    SPECIES_ENABLED = 'SPECIES_ENABLED'
    SPECIES_RGB = 'SPECIES_RGB'
    SPECIES_TRAINING = 'SPECIES_TRAINING'
    SPECIES_MIN_HEIGHT = 'SPECIES_MIN_HEIGHT'
    SPECIES_CLIP_RGB = 'SPECIES_CLIP_RGB'

    WALDTYP_LISTE = ['Nadelwald', 'Laubwald', 'Mischwald']
    HOEHENSTUFE_LISTE = ['Flachland / Tallage', 'Gebirge / Hochlage']
    WUECHSIGKEIT_LISTE = ['Gut (wüchsig)', 'Mittel (standard)', 'Schlecht (geringwüchsig)']

    # =========================================================================
    # 2. METADATEN & UI-BESCHREIBUNG
    # =========================================================================
    def tr(self, string):
        return QCoreApplication.translate('Processing', string)

    def flags(self):
        return super().flags() | QgsProcessingAlgorithm.Flag.FlagNoThreading

    def createInstance(self):
        return ForstTreeTopsVoronoi()

    def name(self):
        return 'forsttreetopsvoronoi'

    def displayName(self):
        return self.tr('1 · Bestand: Einzelbäume, Kronen & Bestandesklassen')

    def icon(self):
        icon_path = os.path.join(os.path.dirname(__file__), 'bestand.svg')
        return QIcon(icon_path)

    def group(self):
        return ''

    def groupId(self):
        return ''

    def createCustomParametersWidget(self, parent=None):
        # Native Processing parameters plus pre-run training point capture.
        from .workflow import BestandWorkflowDialog
        return BestandWorkflowDialog(self,parent=parent)

    def shortHelpString(self):
        return self.tr(
            'Erkennt Baumwipfel (Tree Tops) über ein gleitendes Suchfenster, '
            'berechnet wahlweise Voronoi-Kronenflächen oder aus dem nDOM segmentierte Kronenflächen. '
            'Die nDOM-Methode folgt Kronenhöhen und lässt Lücken frei; die Kronen sind modellierte, nicht gemessene Grenzen. '
            'BHD (inkl. Kronenflächen-Allometrie), '
            'Vorratsfestmeter (Vfm) / Erntefestmeter (Efm) (modellbasiert) und scheidet Bestandesklassen aus. Blößen werden unabhängig von Kronenlücken anhand des nDOM geprüft. '
            'Optional: Trainingspunkte vorab setzen, automatisch den neuen Kronen zuordnen und Baumarten sowie Bestandesanteile im selben Lauf berechnen. Ausgabe: ein GeoPackage mit Baumkataster, Baumkronen und Bestandesklassen.'
        )

    # =========================================================================
    # 3. EINGABEPARAMETER & DIALOG-ANORDNUNG
    # =========================================================================
    def add_advanced_param(self, param, decimals=2):
        """Markiert einen Parameter als erweiterte Einstellung und setzt die Nachkommastellen."""
        param.setFlags(param.flags() | QgsProcessingParameterDefinition.Flag.FlagAdvanced)
        if isinstance(param, QgsProcessingParameterNumber) and param.dataType() == QgsProcessingParameterNumber.Type.Double:
            param.setMetadata({'widget_wrapper': {'decimals': decimals}})
        self.addParameter(param)

    def initAlgorithm(self, config=None):
        self.addOutput(QgsProcessingOutputVectorLayer('OUTPUT_TREETOPS', 'Baumkataster', QgsProcessing.SourceType.TypeVectorPoint))
        self.addOutput(QgsProcessingOutputVectorLayer('OUTPUT_CROWNS', 'Baumkronen', QgsProcessing.SourceType.TypeVectorPolygon))
        self.addOutput(QgsProcessingOutputVectorLayer('OUTPUT_STANDS', 'Bestandesklassen', QgsProcessing.SourceType.TypeVectorPolygon))
        self.addOutput(QgsProcessingOutputFile('OUTPUT_GPKG','GeoPackage Waldschätzung'))
        self.addOutput(QgsProcessingOutputString('SEGMENTATION_STATUS','Status Baumartensegmentierung'))
        # Custom dialog controls these optional inputs; programmatic use remains possible.
        for p in [
            QgsProcessingParameterBoolean(self.SPECIES_ENABLED,'Baumartensegmentierung ausführen',defaultValue=False),
            QgsProcessingParameterRasterLayer(self.SPECIES_RGB,'RGB-Orthofoto',optional=True),
            QgsProcessingParameterString(self.SPECIES_TRAINING,'Trainingspunkte JSON (mit CRS)',defaultValue='',optional=True),
            QgsProcessingParameterNumber(self.SPECIES_MIN_HEIGHT,'Baumarten: Mindesthöhe RGB-Auswertung (m)',type=QgsProcessingParameterNumber.Type.Double,defaultValue=2.,minValue=0.),
            QgsProcessingParameterBoolean(self.SPECIES_CLIP_RGB,'RGB-Vegetationsmaske für Baumartenmerkmale verwenden',defaultValue=False)
        ]:
            p.setFlags(p.flags() | QgsProcessingParameterDefinition.Flag.FlagHidden)
            self.addParameter(p)
        # --- 3.1 Haupt-Eingaben (immer sichtbar) ---
        self.addParameter(QgsProcessingParameterFeatureSource(
            self.INPUT_AOI,
            self.tr('1. AOI / Grundstücke Layer'),
            [QgsProcessing.SourceType.TypeVectorPolygon]
        ))

        self.addParameter(QgsProcessingParameterField(
            self.GST_FIELD,
            self.tr('2. Feld für Grundstücksnummer/Bezeichnung'),
            parentLayerParameterName=self.INPUT_AOI,
            type=QgsProcessingParameterField.DataType.Any,
            optional=True
        ))

        self.addParameter(QgsProcessingParameterRasterLayer(
            self.INPUT_NDOM,
            self.tr('3. Normalhöhen-Raster (nDOM)')
        ))

        self.addParameter(QgsProcessingParameterEnum(
            self.CROWN_METHOD,
            self.tr('4. Methode der Kronenabgrenzung'),
            options=['Voronoi-Kronenflächen (geometrische Näherung)',
                     'Tatsächliche Kronenflächen (nDOM-Segmentierung)'],
            defaultValue=0
        ))

        self.addParameter(QgsProcessingParameterFolderDestination(
            self.OUTPUT_FOLDER,
            self.tr('5. Dauerhafter Zielordner (GeoPackage)'), defaultValue=default_folder()
        ))

        self.add_advanced_param(QgsProcessingParameterString('AUFNAHMEDATUM','Aufnahmedatum nDOM (JJJJ-MM-TT, optional)',defaultValue='',optional=True))
        self.add_advanced_param(QgsProcessingParameterString('DATENQUELLE','Datengrundlage / Befliegung (optional)',defaultValue='',optional=True))
        # --- 3.2 Erweiterte Parameter: Baumwipfel & Krone ---
        self.add_advanced_param(QgsProcessingParameterNumber(
            self.MIN_TREE_HEIGHT,
            self.tr('── [Wipfel & Krone] Mindesthöhe für Baumwipfel (m)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=2.0,
            minValue=0.1
        ))

        self.add_advanced_param(QgsProcessingParameterNumber(
            self.WINDOW_SIZE_M,
            self.tr('── [Wipfel & Krone] Suchfenster-Durchmesser / Sliding Window (m)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=5.5,
            minValue=1.0
        ))

        self.add_advanced_param(QgsProcessingParameterNumber(
            self.SNAP_DIST_M,
            self.tr('── [Wipfel & Krone] Snap Distance für Doppelwipfel (m, max. halbes Suchfenster)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=2.5,
            minValue=0.1
        ))

        self.add_advanced_param(QgsProcessingParameterNumber(
            self.MAX_CROWN_RADIUS,
            self.tr('── [Wipfel & Krone] Maximaler Kronenradius auf Blößen (m)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=8.0,
            minValue=1.0
        ))

        self.add_advanced_param(QgsProcessingParameterNumber(
            self.CROWN_MIN_HEIGHT,
            self.tr('── [Nur nDOM-Kronen] Mindesthöhe Kronenrand (m)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=1.0, minValue=0.0
        ))
        self.add_advanced_param(QgsProcessingParameterNumber(
            self.CROWN_REL_HEIGHT,
            self.tr('── [Nur nDOM-Kronen] Mindesthöhe Kronenrand (% der Wipfelhöhe)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=35.0, minValue=0.0, maxValue=100.0
        ), decimals=0)

        # --- 3.3 Erweiterte Parameter: Standort, BHD & Vorrat (VFM / EFM) ---
        self.add_advanced_param(QgsProcessingParameterEnum(
            self.WALDTYP,
            self.tr('── [Standort & Vorrat] Waldtyp (steuert Allometrie & Pollanschütz-Formzahl)'),
            options=self.WALDTYP_LISTE,
            defaultValue=0
        ))

        self.add_advanced_param(QgsProcessingParameterEnum(
            self.HOEHENSTUFE,
            self.tr('── [Standort & Vorrat] Lage / Höhenstufe'),
            options=self.HOEHENSTUFE_LISTE,
            defaultValue=1
        ))

        self.add_advanced_param(QgsProcessingParameterEnum(
            self.WUECHSIGKEIT,
            self.tr('── [Standort & Vorrat] Wüchsigkeit / Bonität'),
            options=self.WUECHSIGKEIT_LISTE,
            defaultValue=1
        ))

        self.add_advanced_param(QgsProcessingParameterBoolean(
            self.USE_CROWN_BHD,
            self.tr('── [Standort & Vorrat] Kronenfläche (kronen_m2) bei BHD einbeziehen (Freistand vs. Dichtstand)'),
            defaultValue=True
        ))

        self.add_advanced_param(QgsProcessingParameterNumber(
            self.ERNTEVERLUST_PCT,
            self.tr('── [Standort & Vorrat] Ernteverlust für EFM in % (Rinde, Stock, Zopf)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=15.0,
            minValue=0.0,
            maxValue=50.0
        ))

        # --- 3.4 Erweiterte Parameter: Bestandesklassen & Plenterwald ---
        self.add_advanced_param(QgsProcessingParameterNumber(
            self.MIN_BESTAND_M2,
            self.tr('── [Bestandesklassen] Mindestfläche je Bestandesklasse (m²)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=1000.0,
            minValue=0.0
        ), decimals=0)

        for name, title, default, upper in [
            (self.GAP_MIN_M2, 'Blöße: Mindestfläche (m²)', 1000., 10000000.),
            (self.GAP_MAX_HEIGHT, 'Blöße: maximale Vegetationshöhe (m)', 2., 20.),
            (self.GAP_MAX_COVER, 'Blöße: maximale lokale Vegetationsdeckung (%)', 15., 100.),
            (self.GAP_MIN_WIDTH, 'Blöße: Mindestbreite / Prüf-Fenster (m)', 10., 100.)]:
            self.add_advanced_param(QgsProcessingParameterNumber(name, self.tr(title),
                type=QgsProcessingParameterNumber.Type.Double, defaultValue=default,
                minValue=0., maxValue=upper), decimals=1)

        self.add_advanced_param(QgsProcessingParameterNumber(
            self.PLENTER_RADIUS,
            self.tr('── [Bestandesklassen] Plenter-Suchradius für Durchmischung (m)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=14.0,
            minValue=2.0
        ))

        self.add_advanced_param(QgsProcessingParameterNumber(
            self.PLENTER_MIN_CLASSES,
            self.tr('── [Bestandesklassen] Mindestanzahl Wuchsklassen für "Plenterartig"'),
            type=QgsProcessingParameterNumber.Type.Integer,
            defaultValue=3,
            minValue=2,
            maxValue=6
        ))

    # =========================================================================
    # 4. HILFSMETHODEN
    # =========================================================================
    def load_result_layer(self, context, layer):
        from .result_storage import add_permanent
        add_permanent(layer,context)

    def run_alg(self, alg_id, params, context, feedback):
        """Kurzform für processing.run als Child-Algorithmus."""
        self.check_cancel(feedback)
        from .spatial_index import prepare_operands
        prepare_operands(alg_id,params,context,feedback)
        return processing.run(
            alg_id,
            params,
            context=context,
            feedback=feedback,
            is_child_algorithm=True
        ).get('OUTPUT')

    def add_spatial_index(self, layer_path, context, feedback):
        from .spatial_index import ensure_index
        return ensure_index(layer_path,context,feedback)

    def get_safe_gpkg_path(self, folder, base_name):
        """Erzeugt einen neuen Dateipfad, ohne vorhandene Ausgaben zu löschen."""
        path = os.path.join(folder, f'{base_name}.gpkg')
        i = 1
        while os.path.exists(path):
            path = os.path.join(folder, f'{base_name}_{i:03d}.gpkg')
            i += 1
        return path

    @staticmethod
    def check_cancel(feedback):
        if feedback.isCanceled():
            raise QgsProcessingException('Berechnung abgebrochen.')

    @staticmethod
    def make_memory(geometry, crs, name, fields):
        layer = QgsVectorLayer(geometry, name, 'memory')
        layer.setCrs(crs)
        layer.dataProvider().addAttributes(list(fields))
        layer.updateFields()
        return layer

    @staticmethod
    def make_feature(layer, geometry, attributes):
        f = QgsFeature(layer.fields())
        f.setGeometry(geometry)
        f.setAttributes(attributes)
        return f

    @staticmethod
    def polygon_only(geometry):
        if geometry.isNull() or geometry.isEmpty():
            return QgsGeometry()
        if not geometry.isGeosValid():
            geometry = geometry.makeValid()
        if geometry.type() == QgsWkbTypes.GeometryType.PolygonGeometry:
            geometry.convertToMultiType()
            return geometry
        if geometry.isMultipart():
            parts = [g for g in geometry.asGeometryCollection()
                     if g.type() == QgsWkbTypes.GeometryType.PolygonGeometry and not g.isEmpty()]
            if parts:
                result = QgsGeometry.collectGeometry(parts)
                result.convertToMultiType()
                return result
        return QgsGeometry()

    @staticmethod
    def rasterize_geometry(geometry, shape, gt, projection):
        rows, cols = shape
        raster = gdal.GetDriverByName('MEM').Create('', cols, rows, 1, gdal.GDT_Byte)
        raster.SetGeoTransform(gt)
        raster.SetProjection(projection)
        source = ogr.GetDriverByName('Memory').CreateDataSource('aoi')
        srs = osr.SpatialReference()
        srs.ImportFromWkt(projection)
        layer = source.CreateLayer('aoi', srs, ogr.wkbUnknown)
        f = ogr.Feature(layer.GetLayerDefn())
        f.SetGeometry(ogr.CreateGeometryFromWkt(geometry.asWkt()))
        layer.CreateFeature(f)
        gdal.RasterizeLayer(raster, [1], layer, burn_values=[1])
        return raster.GetRasterBand(1).ReadAsArray().astype(bool)

    def detect_peaks(self, arr, valid, px, py, window, snap, minimum, feedback):
        # Elliptisches Pixel-Fenster ergibt einen Kreis in Kartenmetern.
        ry = max(1, int(math.ceil(window / 2 / py)))
        rx = max(1, int(math.ceil(window / 2 / px)))
        yy, xx = np.ogrid[-ry:ry+1, -rx:rx+1]
        footprint = (yy * py)**2 + (xx * px)**2 <= (window / 2)**2
        clean = np.where(valid, arr, -np.inf)
        local = maximum_filter(clean, footprint=footprint, mode='constant', cval=-np.inf)
        peaks = valid & (clean >= minimum) & (clean == local)
        # Gleich hohe, zusammenhängende Maxima (Plateaus) ergeben einen Wipfel.
        components, count = label(peaks, structure=np.ones((3, 3), dtype=np.uint8))
        if not count:
            return []
        positions = maximum_position(clean, labels=components, index=np.arange(1, count+1))
        candidates = sorted(((int(r), int(c), float(arr[r, c])) for r, c in positions),
                            key=lambda x: (-x[2], x[0], x[1]))
        # Kein DBSCAN-Zentroid: behalte den höchsten echten Rasterwipfel.
        buckets = defaultdict(list)
        seeds = []
        snap2 = snap*snap
        for n, (r, c, h) in enumerate(candidates):
            if n % 4096 == 0:
                self.check_cancel(feedback)
            x, y = c*px, r*py
            bx, by = math.floor(x/snap), math.floor(y/snap)
            if any((x-xx)**2 + (y-yy)**2 <= snap2
                   for a in range(bx-1, bx+2) for b in range(by-1, by+2)
                   for xx, yy in buckets.get((a,b), ())):
                continue
            buckets[bx,by].append((x,y))
            seeds.append((r,c,h))
        return seeds

    def voronoi_crowns(self, seed_points, radius, feedback):
        if not seed_points:
            return {}
        points = list(seed_points.values())
        extent = QgsRectangle(min(p.x() for p in points)-radius, min(p.y() for p in points)-radius,
                              max(p.x() for p in points)+radius, max(p.y() for p in points)+radius)
        diagram = QgsGeometry.fromMultiPointXY(points).voronoiDiagram(QgsGeometry.fromRect(extent))
        if diagram.isEmpty():
            raise QgsProcessingException('Voronoi-Diagramm konnte nicht erzeugt werden.')
        index = QgsSpatialIndex()
        for i, point in seed_points.items():
            f = QgsFeature(i)
            f.setGeometry(QgsGeometry.fromPointXY(point))
            index.addFeature(f)
        crowns = {}
        for j, cell in enumerate(diagram.asGeometryCollection()):
            if j % 500 == 0:
                self.check_cancel(feedback)
            ids = [i for i in index.intersects(cell.boundingBox())
                   if cell.intersects(QgsGeometry.fromPointXY(seed_points[i]))]
            if len(ids) != 1:
                raise QgsProcessingException('Voronoi-Zelle konnte keinem eindeutigen Wipfel zugeordnet werden.')
            i = ids[0]
            crowns[i] = cell.intersection(QgsGeometry.fromPointXY(seed_points[i]).buffer(radius, 12))
        if len(crowns) != len(seed_points):
            raise QgsProcessingException('Nicht alle Wipfel erhielten eine Voronoi-Fläche.')
        return crowns

    def segment_crowns(self, arr, valid, seeds, px, py, radius, min_height, ratio, feedback):
        """Markergesteuertes, höhengeführtes Region Growing (4-Nachbarschaft).
        Wachse vom Wipfel entlang des nDOM. Tiefe Sättel, NoData, absolute und
        relative Höhenlimits und der individuelle Radius begrenzen die Krone.
        """
        rows, cols = arr.shape
        labels = np.zeros((rows, cols), dtype=np.int32)
        queue = []
        radius2 = radius * radius
        thresholds = [max(min_height, h*ratio) for _,_,h in seeds]
        # Alle Marker sichern, bevor Nachbarpixel in die Warteschlange kommen.
        for i, (r,c,h) in enumerate(seeds, 1):
            labels[r,c] = i
        def offer(r, c, i, level, distance):
            sr, sc, h = seeds[i-1]
            threshold = thresholds[i-1]
            for dr, dc, step in ((-1,0,py),(1,0,py),(0,-1,px),(0,1,px)):
                nr, nc = r+dr, c+dc
                if not (0 <= nr < rows and 0 <= nc < cols):
                    continue
                if labels[nr,nc] or not valid[nr,nc] or arr[nr,nc] < threshold:
                    continue
                if ((nr-sr)*py)**2 + ((nc-sc)*px)**2 > radius2:
                    continue
                heapq.heappush(queue, (max(level, -float(arr[nr,nc])), distance+step, i, nr, nc))
        for i, (r,c,h) in enumerate(seeds, 1):
            offer(r,c,i,-h,0.0)
        n = 0
        while queue:
            level, distance, i, r, c = heapq.heappop(queue)
            if labels[r,c]:
                continue
            labels[r,c] = i
            offer(r,c,i,level,distance)
            n += 1
            if n % 20000 == 0:
                self.check_cancel(feedback)
        return labels

    def polygonize_crowns(self, labels, gt, projection, feedback):
        rows, cols = labels.shape
        ds = gdal.GetDriverByName('MEM').Create('', cols, rows, 1, gdal.GDT_Int32)
        ds.SetGeoTransform(gt)
        ds.SetProjection(projection)
        band = ds.GetRasterBand(1)
        band.WriteArray(labels)
        mask_ds = gdal.GetDriverByName('MEM').Create('', cols, rows, 1, gdal.GDT_Byte)
        mask_ds.GetRasterBand(1).WriteArray((labels > 0).astype(np.uint8))
        source = ogr.GetDriverByName('Memory').CreateDataSource('crowns')
        srs = osr.SpatialReference()
        srs.ImportFromWkt(projection)
        layer = source.CreateLayer('crowns', srs, ogr.wkbPolygon)
        layer.CreateField(ogr.FieldDefn('baum_id', ogr.OFTInteger))
        result = gdal.Polygonize(band, mask_ds.GetRasterBand(1), layer, 0, [],
                                callback=lambda *args: 0 if feedback.isCanceled() else 1)
        self.check_cancel(feedback)
        if result != 0:
            raise QgsProcessingException('Kronenraster konnte nicht polygonisiert werden.')
        parts = defaultdict(list)
        for f in layer:
            i = f.GetFieldAsInteger(0)
            g = QgsGeometry()
            g.fromWkb(bytes(f.GetGeometryRef().ExportToWkb()))
            if i > 0:
                parts[i].append(g)
        return {i: QgsGeometry.unaryUnion(gs) if len(gs)>1 else gs[0] for i,gs in parts.items()}

    def stand_statistics(self, stands, tops, crs, context, feedback, crowns=None, method_hint=None):
        layer, _ = enrich_areas(stands, tops, crowns, crs, context, feedback, method_hint=method_hint)
        return layer

    def build_bhd_vfm_formulas(self, waldtyp_idx, hoehenstufe_idx, wuechsigkeit_idx, use_crown, ernteverlust_pct):
        """Berechnet BHD, VFM (Pollanschütz ÖWI) und EFM anhand von Waldtyp, Lage und Wüchsigkeit."""
        waldtyp_params = {
            0: (1.42, 1.02, (0.46818, -0.013919, -28.213, 0.37474, -0.28875, 28.279, 0.0)),          # Nadelwald (Fi/Ta)
            1: (1.70, 1.03, (0.686253, -0.0371508, -31.0674, -0.386321, 0.219462, 49.6136, -22.3719)), # Laubwald (Buche)
            2: (1.52, 1.02, (0.55071, -0.02393, -26.161, 0.11326, -0.10965, 31.458, -6.2076)),        # Mischwald
        }
        base_a, b_val, coeffs = waldtyp_params.get(waldtyp_idx, waldtyp_params[0])

        lage_faktor = 0.96 if hoehenstufe_idx == 0 else 1.08
        bonitaet_faktoren = {0: 0.93, 1: 1.00, 2: 1.10}
        bonitaet_faktor = bonitaet_faktoren.get(wuechsigkeit_idx, 1.00)

        a_val = round(base_a * lage_faktor * bonitaet_faktor, 4)

        if use_crown:
            bhd_expr = (
                f'round({a_val} * ("Baumhoehe" ^ {b_val}) * '
                f'(clamp(0.4, coalesce("kronen_m2", 0.038 * ("Baumhoehe" ^ 2)) / '
                f'max(1.0, 0.038 * ("Baumhoehe" ^ 2)), 2.5) ^ 0.18), 0)'
            )
        else:
            bhd_expr = f'round({a_val} * ("Baumhoehe" ^ {b_val}), 0)'

        b1, b2, b3, b4, b5, b6, b7 = coeffs
        poll_expr = (
            f'({b1} + ({b2} * (ln(max(1.05, "BHD" / 10.0)) ^ 2)) + '
            f'({b3} / ("Baumhoehe" * 10.0)) + ({b4} / ("BHD" / 10.0)) + '
            f'({b5} / (("BHD" / 10.0) ^ 2)) + ({b6} / (("BHD" / 10.0) * ("Baumhoehe" * 10.0))) + '
            f'({b7} / ((("BHD" / 10.0) ^ 2) * ("Baumhoehe" * 10.0))))'
        )
        formzahl_expr = f'CASE WHEN "BHD" <= 10 THEN 0.50 ELSE clamp(0.32, {poll_expr}, 0.65) END'

        vfm_expr = f'round((pi() / 4.0) * (("BHD" / 100.0) ^ 2) * "Baumhoehe" * ({formzahl_expr}), 2)'
        efm_faktor = max(0.0, 1.0 - (ernteverlust_pct / 100.0))
        efm_expr = f'round("VFM" * {efm_faktor}, 2)'

        return bhd_expr, vfm_expr, efm_expr

    # =========================================================================
    # 5. HAUPTPROZESS (VERARBEITUNG)
    # =========================================================================
    def processAlgorithm(self, parameters, context, feedback):
        # ---------------------------------------------------------------------
        # 5.1 Eingabeparameter einlesen & Pfade vorbereiten
        # ---------------------------------------------------------------------
        ndom_layer = self.parameterAsRasterLayer(parameters, self.INPUT_NDOM, context)
        if not ndom_layer or not ndom_layer.isValid():
            raise QgsProcessingException('Bitte ein gültiges Normalhöhenmodell auswählen.')
        if ndom_layer.crs().isGeographic() or ndom_layer.crs().mapUnits() != QgsUnitTypes.DistanceUnit.DistanceMeters:
            raise QgsProcessingException('Das nDOM muss in einem projizierten CRS mit Metern vorliegen (z. B. EPSG:25832 oder EPSG:31254).')
        species_enabled=self.parameterAsBool(parameters,self.SPECIES_ENABLED,context)
        species_rgb=None;training_rows=[]
        species_status='Deaktiviert'
        if species_enabled:
            from .training_points import parse_training
            species_rgb=self.parameterAsRasterLayer(parameters,self.SPECIES_RGB,context)
            if not species_rgb or not species_rgb.isValid() or species_rgb.bandCount()<3:
                raise QgsProcessingException('Für Baumarten bitte ein gültiges RGB-Orthofoto mit mindestens drei Bändern wählen.')
            if species_rgb.crs().isGeographic() or species_rgb.crs().mapUnits()!=QgsUnitTypes.DistanceUnit.DistanceMeters:
                raise QgsProcessingException('Das RGB-Orthofoto benötigt ein projiziertes CRS mit Metern.')
            training_rows=parse_training(self.parameterAsString(parameters,self.SPECIES_TRAINING,context))
            if len({r['species'].casefold() for r in training_rows})<2:
                raise QgsProcessingException('Bitte Trainingspunkte für mindestens zwei unterschiedliche Baumarten erfassen.')
            feedback.pushInfo(f'Option Baumarten: {len(training_rows)} Trainingspunkte vor Berechnung erfasst.')
        method = self.parameterAsEnum(parameters, self.CROWN_METHOD, context)
        crown_min = self.parameterAsDouble(parameters, self.CROWN_MIN_HEIGHT, context)
        crown_rel = self.parameterAsDouble(parameters, self.CROWN_REL_HEIGHT, context) / 100.0
        if method == 1 and crown_min > self.parameterAsDouble(parameters, self.MIN_TREE_HEIGHT, context):
            raise QgsProcessingException('Die Mindesthöhe des Kronenrands darf nicht größer als die Mindesthöhe der Wipfel sein.')
        method_name = 'nDOM' if method == 1 else 'Voronoi'
        lauf_id = str(uuid.uuid4())
        feedback.pushInfo('Kronenabgrenzung: ' + method_name)
        gst_fields = self.parameterAsFields(parameters, self.GST_FIELD, context)
        gst_field = gst_fields[0] if gst_fields else ''
        min_height = self.parameterAsDouble(parameters, self.MIN_TREE_HEIGHT, context)
        win_size_m = self.parameterAsDouble(parameters, self.WINDOW_SIZE_M, context)
        snap_dist_m = self.parameterAsDouble(parameters, self.SNAP_DIST_M, context)
        max_radius = self.parameterAsDouble(parameters, self.MAX_CROWN_RADIUS, context)

        waldtyp_idx = self.parameterAsEnum(parameters, self.WALDTYP, context)
        hoehenstufe_idx = self.parameterAsEnum(parameters, self.HOEHENSTUFE, context)
        wuechsigkeit_idx = self.parameterAsEnum(parameters, self.WUECHSIGKEIT, context)
        use_crown_bhd = self.parameterAsBool(parameters, self.USE_CROWN_BHD, context)
        ernteverlust_pct = self.parameterAsDouble(parameters, self.ERNTEVERLUST_PCT, context)

        min_bestand_m2 = self.parameterAsDouble(parameters, self.MIN_BESTAND_M2, context)
        plenter_radius = self.parameterAsDouble(parameters, self.PLENTER_RADIUS, context)
        plenter_min_cls = self.parameterAsInt(parameters, self.PLENTER_MIN_CLASSES, context)
        from .result_storage import permanent_folder
        out_folder = permanent_folder(self.parameterAsString(parameters, self.OUTPUT_FOLDER, context),context,feedback)

        if snap_dist_m > (win_size_m / 2.0):
            snap_dist_m = win_size_m / 2.0
            feedback.pushInfo(f'Hinweis: Snap Distance wurde automatisch auf {snap_dist_m:.2f} m begrenzt.')

        package_path=path_for(out_folder)
        treetops_path=QgsProcessingUtils.generateTempFilename('Baumpunkte_original.gpkg')
        voronoi_path=QgsProcessingUtils.generateTempFilename('Baumkronen_original.gpkg')
        target_crs = ndom_layer.crs()

        # ---------------------------------------------------------------------
        # 5.2 AOI reparieren & nDOM-Ausschnitt zuschneiden
        # ---------------------------------------------------------------------
        feedback.pushInfo('0. Schneide nDOM-Ausschnitt exakt auf AOI zu (Schnellmodus)...')
        from .processing_inputs import calculation_input
        aoi_extracted = self.run_alg('native:fixgeometries', {
            'INPUT': calculation_input(self,parameters,self.INPUT_AOI,context,feedback),
            'METHOD': 1,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        aoi_reprojected = self.run_alg('native:reprojectlayer', {
            'INPUT': aoi_extracted,
            'TARGET_CRS': target_crs,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        aoi_fixed = self.run_alg('native:fixgeometries', {
            'INPUT': aoi_reprojected,
            'METHOD': 1,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(aoi_fixed, context, feedback)
        aoi_check = QgsProcessingUtils.mapLayerFromString(aoi_fixed, context)
        if not aoi_check or aoi_check.featureCount() == 0:
            raise QgsProcessingException("Keine gültigen Untersuchungsflächen vorhanden.")

        # Grundstücksnummer/-bezeichnung ermitteln
        aoi_source = self.parameterAsSource(parameters, self.INPUT_AOI, context)
        avail_fields = [f.name() for f in aoi_source.fields()] if aoi_source else list()

        chosen_col = ''
        if gst_field and gst_field in avail_fields:
            chosen_col = gst_field
        elif 'GST' in avail_fields:
            chosen_col = 'GST'
        elif 'GNR' in avail_fields:
            chosen_col = 'GNR'
        elif 'GSTNR' in avail_fields:
            chosen_col = 'GSTNR'

        gst_expr = f'to_string({QgsExpression.quotedColumnRef(chosen_col)})' if chosen_col else 'to_string($id)'

        temp_gst = '__wald_gst'
        while temp_gst in avail_fields:
            temp_gst += '_'
        aoi_tmp = self.run_alg('native:fieldcalculator', {
            'INPUT': aoi_fixed, 'FIELD_NAME': temp_gst, 'FIELD_TYPE': 2,
            'FIELD_LENGTH': 80, 'FORMULA': gst_expr, 'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        aoi_tmp = self.run_alg('native:retainfields', {
            'INPUT': aoi_tmp, 'FIELDS': [temp_gst], 'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        aoi_with_gst = self.run_alg('native:renametablefield', {
            'INPUT': aoi_tmp, 'FIELD': temp_gst, 'NEW_NAME': 'GST', 'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(aoi_with_gst, context, feedback)

        aoi_buffered = self.run_alg('native:buffer', {
            'INPUT': aoi_fixed,
            'DISTANCE': max_radius + win_size_m,
            'SEGMENTS': 5,
            'END_CAP_STYLE': 0,
            'JOIN_STYLE': 0,
            'MITER_LIMIT': 2.0,
            'DISSOLVE': True,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        feedback.pushInfo('1. Maskiere nDOM auf gepufferte AOI-Grenze...')
        ndom_clipped = self.run_alg('gdal:cliprasterbymasklayer', {
            'INPUT': ndom_layer,
            'MASK': aoi_buffered,
            'CROP_TO_CUTLINE': True,
            'KEEP_RESOLUTION': True,
            'NODATA': -9999.0,
            'DATA_TYPE': 6,  # Float32
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        # ---------------------------------------------------------------------
        # 5.3 Baumwipfel über gleitendes Suchfenster (Sliding Window) erkennen
        # ---------------------------------------------------------------------
        feedback.pushInfo(f'2. Berechne lokale Maxima (Sliding Window: {win_size_m} m, Snap: {snap_dist_m} m)...')
        ds = gdal.Open(ndom_clipped)
        if ds is None:
            raise QgsProcessingException('nDOM-Ausschnitt konnte nicht gelesen werden.')
        if ds.RasterXSize * ds.RasterYSize > 10000000:
            feedback.pushWarning('Großer nDOM-Ausschnitt: hoher Speicher- und Rechenbedarf. Bei Bedarf kleinere AOI-Teilgebiete rechnen.')
        band = ds.GetRasterBand(1)
        nodata = band.GetNoDataValue()
        arr = band.ReadAsArray().astype(np.float32)
        gt = ds.GetGeoTransform()
        proj_wkt = ds.GetProjection()
        ds = None
        if abs(gt[2]) > 1e-8 or abs(gt[4]) > 1e-8:
            raise QgsProcessingException('Gedrehte Raster werden nicht unterstützt.')
        px, py = abs(gt[1]), abs(gt[5])
        valid = np.isfinite(arr)
        if nodata is not None:
            valid &= arr != nodata
        if not np.any(valid):
            raise QgsProcessingException('Im nDOM-Ausschnitt sind keine gültigen Höhenwerte vorhanden.')
        aoi_lyr = QgsProcessingUtils.mapLayerFromString(aoi_fixed, context)
        aoi_geom = QgsGeometry.unaryUnion([f.geometry() for f in aoi_lyr.getFeatures()])
        if aoi_geom.isEmpty():
            raise QgsProcessingException('Das Untersuchungsgebiet enthält keine gültige Fläche.')
        if sum(f.geometry().area() for f in aoi_lyr.getFeatures()) - aoi_geom.area() > 0.01:
            raise QgsProcessingException("Die AOI-Grundstücke überlappen sich. Bitte zuerst die Grundstückstopologie korrigieren.")
        aoi_mask = self.rasterize_geometry(aoi_geom, arr.shape, gt, proj_wkt)
        if not np.any(valid & aoi_mask):
            raise QgsProcessingException('Keine gültigen nDOM-Pixel innerhalb der AOI.')
        if np.any(aoi_mask & ~valid):
            raise QgsProcessingException('Die AOI enthält nDOM-NoData. Bitte AOI auf den gültigen Rasterbereich begrenzen oder fehlende nDOM-Daten ergänzen. NoData darf nicht als Blöße bewertet werden.')
        seeds = self.detect_peaks(arr, valid, px, py, win_size_m, snap_dist_m, min_height, feedback)
        feedback.pushInfo(f'   -> {len(seeds)} Wipfel im gepufferten Untersuchungsgebiet.')
        tops_clean = self.make_memory('Point', target_crs, 'tops_clean', [
            QgsField('baum_id', QVariant.Int), QgsField('Baumhoehe', QVariant.Double),
            QgsField('lauf_id', QVariant.String, len=36)])
        top_features = []
        seed_points = {}
        for i, (r, c, height) in enumerate(seeds, 1):
            point = QgsPointXY(*gdal.ApplyGeoTransform(gt, c + 0.5, r + 0.5))
            seed_points[i] = point
            top_features.append(self.make_feature(tops_clean, QgsGeometry.fromPointXY(point), [i, float(height), lauf_id]))
        tops_clean.dataProvider().addFeatures(top_features)
        tops_clean.updateExtents()
        self.check_cancel(feedback)

        if method == 0:
            feedback.pushInfo('4. Berechne Voronoi-Flächen mit individuellem Kronenradius...')
            full_geoms = self.voronoi_crowns(seed_points, max_radius, feedback)
        else:
            feedback.pushInfo('4. Segmentiere Kronen aus dem nDOM (höhengeführtes Region Growing)...')
            labels = self.segment_crowns(arr, valid, seeds, px, py, max_radius, crown_min, crown_rel, feedback)
            full_geoms = self.polygonize_crowns(labels, gt, proj_wkt, feedback)
        self.check_cancel(feedback)
        crown_fields = [
            QgsField('baum_id', QVariant.Int), QgsField('Baumhoehe', QVariant.Double),
            QgsField('kronen_m2', QVariant.Double), QgsField('kronen_gesamt_m2', QVariant.Double),
            QgsField('kronen_methode', QVariant.String), QgsField('lauf_id', QVariant.String, len=36)]
        full_crowns = self.make_memory('MultiPolygon', target_crs, 'full_crowns', crown_fields)
        crowns_aoi = self.make_memory('MultiPolygon', target_crs, 'crowns_aoi', crown_fields)
        f_full, f_clip = [], []
        for i, geom in full_geoms.items():
            geom = self.polygon_only(geom)
            if geom.isEmpty():
                continue
            h = float(seeds[i-1][2])
            full_area = round(geom.area(), 2)
            f_full.append(self.make_feature(full_crowns, geom, [i, h, full_area, full_area, method_name, lauf_id]))
            clipped = self.polygon_only(geom.intersection(aoi_geom))
            if not clipped.isEmpty() and clipped.area() > 0:
                f_clip.append(self.make_feature(crowns_aoi, clipped,
                    [i, h, round(clipped.area(), 2), full_area, method_name, lauf_id]))
        full_crowns.dataProvider().addFeatures(f_full)
        crowns_aoi.dataProvider().addFeatures(f_clip)
        full_crowns.updateExtents()
        crowns_aoi.updateExtents()
        voronoi_with_area = full_crowns
        voronoi_aoi = crowns_aoi
        feedback.pushInfo(f'   -> {len(f_clip)} Kronenflächen schneiden die AOI.')

        # ---------------------------------------------------------------------
        # 5.5 BHD (inkl. Kronenfläche), VFM (Pollanschütz) & EFM berechnen
        # ---------------------------------------------------------------------
        feedback.pushInfo(
            f'5. Berechne BHD, VFM & EFM ({self.WALDTYP_LISTE[waldtyp_idx]}, '
            f'{self.HOEHENSTUFE_LISTE[hoehenstufe_idx]}, {self.WUECHSIGKEIT_LISTE[wuechsigkeit_idx]})...'
        )
        bhd_expr, vfm_expr, efm_expr = self.build_bhd_vfm_formulas(
            waldtyp_idx, hoehenstufe_idx, wuechsigkeit_idx, use_crown_bhd, ernteverlust_pct
        )

        tops_with_crown = self.run_alg('native:joinattributestable', {
            'INPUT': tops_clean,
            'FIELD': 'baum_id',
            'INPUT_2': voronoi_with_area,
            'FIELD_2': 'baum_id',
            'FIELDS_TO_COPY': ['kronen_m2', 'kronen_gesamt_m2', 'kronen_methode'],
            'METHOD': 1,
            'DISCARD_NONMATCHING': False,
            'PREFIX': '',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        tops_with_bhd = self.run_alg('native:fieldcalculator', {
            'INPUT': tops_with_crown,
            'FIELD_NAME': 'BHD',
            'FIELD_TYPE': 1,
            'FIELD_LENGTH': 8,
            'FORMULA': bhd_expr,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        tops_with_vfm = self.run_alg('native:fieldcalculator', {
            'INPUT': tops_with_bhd,
            'FIELD_NAME': 'VFM',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 10,
            'FIELD_PRECISION': 2,
            'FORMULA': vfm_expr,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        tops_with_efm = self.run_alg('native:fieldcalculator', {
            'INPUT': tops_with_vfm,
            'FIELD_NAME': 'EFM',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 10,
            'FIELD_PRECISION': 2,
            'FORMULA': efm_expr,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        tops_final_fields = tops_with_efm
        # Jeder Wipfel wird genau einem Grundstück zugeordnet (auch bei Grenzpunkten).
        tops_with_gst = self.run_alg('native:joinattributesbylocation', {
            'INPUT': tops_final_fields, 'JOIN': aoi_with_gst,
            'PREDICATE': [0], 'JOIN_FIELDS': ['GST'], 'METHOD': 1,
            'DISCARD_NONMATCHING': True, 'PREFIX': '',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        fields_out = ['GST', 'baum_id', 'lauf_id', 'Baumhoehe', 'kronen_m2', 'kronen_gesamt_m2',
                      'kronen_methode', 'BHD', 'VFM', 'EFM']
        self.run_alg('native:retainfields', {
            'INPUT': tops_with_gst, 'FIELDS': fields_out, 'OUTPUT': treetops_path
        }, context, feedback)

        voronoi_enriched = self.run_alg('native:joinattributestable', {
            'INPUT': crowns_aoi, 'FIELD': 'baum_id',
            'INPUT_2': tops_with_gst, 'FIELD_2': 'baum_id',
            'FIELDS_TO_COPY': ['GST', 'BHD', 'VFM', 'EFM'],
            'METHOD': 1, 'DISCARD_NONMATCHING': False, 'PREFIX': '',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.run_alg('native:retainfields', {
            'INPUT': voronoi_enriched, 'FIELDS': fields_out, 'OUTPUT': voronoi_path
        }, context, feedback)

        # Optional classification is part of this algorithm, before final
        # stand and parcel statistics. The existing original points/crowns
        # remain untouched and are the only source of inventory values.
        original_tops=QgsVectorLayer(treetops_path,'Originalbaumpunkte','ogr')
        original_crowns=QgsVectorLayer(voronoi_path,'Originalkronen','ogr')
        if not original_tops.isValid() or not original_crowns.isValid():
            raise QgsProcessingException('Neue Kronen oder Baumpunkte konnten nicht geöffnet werden.')
        classified_tops=classified_crowns=None
        if species_enabled:
            from .training_points import assign_training, validate_classified_points
            feedback.pushInfo('5b. Ordne Trainingspunkte automatisch den neu berechneten Kronen zu ...')
            matched,audits=assign_training(training_rows,original_crowns,original_tops,context,feedback,lauf_id)
            species_status='Nicht ausgeführt: zu wenige eindeutige Trainingskronen'
            if len({r['species'].casefold() for r in matched})>=2:
                classified_path=QgsProcessingUtils.generateTempFilename('Klassifikation_Baumpunkte.gpkg')
                classified_crown_path=QgsProcessingUtils.generateTempFilename('Klassifikation_Kronen.gpkg')
                try:
                    feedback.pushInfo('5c. Klassifiziere Baumarten aus RGB-Merkmalen der zugeordneten Kronen ...')
                    # Crowns and points are already clipped to the selected AOI.
                    # Do not filter them a second time in a different CRS.
                    processing.run('waldschaetzung:baumart',{
                        'INPUT_CROWNS':original_crowns,'INPUT_TREETOPS':original_tops,
                        'INPUT_UAV':species_rgb,'INPUT_NDOM':ndom_layer,
                        'MIN_HEIGHT':self.parameterAsDouble(parameters,self.SPECIES_MIN_HEIGHT,context),
                        'CLIP_TO_REAL_CROWN':self.parameterAsBool(parameters,self.SPECIES_CLIP_RGB,context),
                        'SAMPLES_JSON':json.dumps(matched,ensure_ascii=False),
                        'PROJECT_CRS':target_crs.authid() or target_crs.toWkt(),
                        'OUTPUT_CROWNS':classified_crown_path,'OUTPUT_TREETOPS':classified_path
                    },context=context,feedback=feedback,is_child_algorithm=True)
                    self.check_cancel(feedback)
                    classified_tops=QgsVectorLayer(classified_path,'01_Baumpunkte_Baumarten','ogr')
                    classified_crowns=QgsVectorLayer(classified_crown_path,'02_Baumarten_Kronen','ogr')
                    if not classified_tops.isValid() or not classified_crowns.isValid():
                        raise QgsProcessingException('Baumarten-Ergebnisse konnten nicht geöffnet werden.')
                    new_by_id=validate_classified_points(original_tops,classified_tops,feedback)
                    for a in audits:
                        if a['status']!='Zuordnung eindeutig':continue
                        f=new_by_id.get(a['baum_id'])
                        if f and val(f,'referenz')=='Ja' and str(val(f,'baumart')).casefold()==a['species'].casefold():
                            a['status']='Als Trainingskrone verwendet'
                        else:
                            a['status']='Nicht als RGB-Trainingskrone verwendet'
                    used=sum(a['status']=='Als Trainingskrone verwendet' for a in audits)
                    if used<2 or len({a['species'].casefold() for a in audits if a['status']=='Als Trainingskrone verwendet'})<2:
                        raise QgsProcessingException('Weniger als zwei unterschiedliche Arten als RGB-Referenzen verwendet.')
                    known=sum(val(f,'baumart') not in (None,'Nicht klassifiziert') for f in new_by_id.values())
                    species_status=f'Erfolgreich: {known} von {len(new_by_id)} Baumpunkten klassifiziert'
                except Exception as e:
                    self.check_cancel(feedback)
                    classified_tops=classified_crowns=None
                    species_status='Nicht erfolgreich: '+str(e)
                    for a in audits:
                        if a['status'] in ('Zuordnung eindeutig','Als Trainingskrone verwendet'):
                            a['status']='Zuordnung eindeutig; Klassifikation fehlgeschlagen'
                    feedback.pushWarning('Baumartensegmentierung konnte nicht abgeschlossen werden. Bestand wird ohne Baumarten fertiggestellt: '+str(e))
            else:
                for a in audits:
                    if a['status']=='Zuordnung eindeutig':a['status']='Zuordnung eindeutig; zu wenige Baumarten'
                feedback.pushWarning('Weniger als zwei Baumarten eindeutig zugeordnet. Bestand wird ohne Baumarten fertiggestellt; Zuordnungs-Prüflayer kontrollieren.')
            for a in audits:
                feedback.pushInfo(f"Trainingspunkt {a['nr']} ({a['species']}): {a['status']}; Baum-ID {a['baum_id'] or '-'}; Koordinaten {a['x_orig']:.3f}, {a['y_orig']:.3f} ({a['crs_orig']})")
            feedback.pushInfo('Baumartenstatus: '+species_status)
        stats_tops,final_crowns=species_layers(original_tops,original_crowns,
                classified_tops,classified_crowns,species_status,feedback)

        # ---------------------------------------------------------------------
        # 5.6 Bestandesklassen ableiten & mit Grundstücken verschneiden
        # ---------------------------------------------------------------------
        feedback.pushInfo('6. Bestandesklassen aus Wipfelhöhen und nDOM; Kronenzwischenräume bleiben im Bestand.')
        gap_area = self.parameterAsDouble(parameters, self.GAP_MIN_M2, context)
        gap_height = self.parameterAsDouble(parameters, self.GAP_MAX_HEIGHT, context)
        gap_cover = self.parameterAsDouble(parameters, self.GAP_MAX_COVER, context)
        gap_width = self.parameterAsDouble(parameters, self.GAP_MIN_WIDTH, context)
        # Crown-independent nearest tree development class. Use full rectangle so
        # vector clipping later exactly preserves the parcel edge.
        classes = np.zeros(arr.shape, dtype=np.int16)
        for r,c,h in seeds:
            classes[r,c] = 2 if h<=2 else 3 if h<=10 else 4 if h<=20 else 5 if h<=30 else 6
        if seeds:
            nearest = distance_transform_edt(classes==0, sampling=(py,px),
                                             return_distances=False, return_indices=True)
            classes = classes[tuple(nearest)]
            del nearest
        else:
            classes = np.select([arr<=2,arr<=10,arr<=20,arr<=30],[2,3,4,5],default=6).astype(np.int16)
            classes[~valid] = 2
        # Independent low vegetation and local height-derived cover; narrow gaps
        # are suppressed by opening, not by changing the individual crown layer.
        win = (max(1,int(round(gap_width/py))|1),max(1,int(round(gap_width/px))|1))
        tall = valid & (arr>gap_height)
        cover = uniform_filter(tall.astype(np.float32),size=win,mode='constant',cval=0)
        denom = uniform_filter(valid.astype(np.float32),size=win,mode='constant',cval=0)
        low = valid & (arr<=gap_height)
        if gap_width>0 and np.any(low):
            # Pad false to handle the outer raster edge correctly.
            core = distance_transform_edt(np.pad(low,1),sampling=(py,px))[1:-1,1:-1] >= gap_width/2
            if np.any(core):
                low &= distance_transform_edt(~core,sampling=(py,px)) <= gap_width/2
            else:
                low[:] = False
        cc,nc = label(low)
        # Test average local height-derived cover over the whole connected
        # low-vegetation patch, instead of eroding its edge by the cover window.
        rr=cc[aoi_mask].ravel()
        counts=np.bincount(rr,minlength=nc+1)
        local_cover=np.divide(cover,denom,out=np.zeros_like(cover),where=denom>0)
        cover_sums=np.bincount(rr,weights=local_cover[aoi_mask].ravel(),minlength=nc+1)
        average=np.divide(cover_sums,counts,out=np.ones(nc+1),where=counts>0)
        keep=(counts*px*py>=gap_area) & (average<=gap_cover/100.0+1e-7)
        keep[0]=False
        del rr,counts,local_cover,cover_sums,average
        clearing = keep[cc] & low
        # A detected tree never becomes a clearing pixel even at the threshold.
        for r,c,h in seeds:
            clearing[r,c]=False
        classes[clearing]=1
        feedback.pushInfo(f'   -> nDOM-Blößenkandidaten (nur Pixel in AOI): {np.count_nonzero(clearing & aoi_mask)*px*py:.1f} m².')
        del cc, low, cover, denom, tall, clearing
        stand_geoms = self.polygonize_crowns(classes, gt, proj_wkt, feedback)
        mosaic_vec=self.make_memory('MultiPolygon',target_crs,'stand_mosaic',[QgsField('klasse',QVariant.Int)])
        feats=[]
        for cls,g in stand_geoms.items():
            clipped=self.polygon_only(g.intersection(aoi_geom))
            if not clipped.isEmpty() and clipped.area()>0:
                feats.append(self.make_feature(mosaic_vec,clipped,[int(cls)]))
        mosaic_vec.dataProvider().addFeatures(feats)
        mosaic_vec.updateExtents()
        self.add_spatial_index(mosaic_vec,context,feedback)

        # Zusammenhängende Flächen gleicher Klasse bilden & eindeutige patch_id vergeben
        diss_pre = self.run_alg('native:dissolve', {
            'INPUT': mosaic_vec,
            'FIELD': ['klasse'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        patches_single = self.run_alg('native:multiparttosingleparts', {
            'INPUT': diss_pre,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        patches_pre = self.run_alg('native:fieldcalculator', {
            'INPUT': patches_single,
            'FIELD_NAME': 'patch_id',
            'FIELD_TYPE': 1,
            'FIELD_LENGTH': 10,
            'FORMULA': '$id',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(patches_pre, context, feedback)

        # Plenter-Prüfung: kleinflächige Patches (< min_bestand_m2) im Suchradius prüfen
        feedback.pushInfo(
            f'   -> Prüfe kleinräumige Durchmischung (< {min_bestand_m2} m² im Radius {plenter_radius} m) für Plenterwald...'
        )
        small_tree_patches = self.run_alg('native:extractbyexpression', {
            'INPUT': patches_pre,
            'EXPRESSION': f'"klasse" >= 2 AND "klasse" <= 6 AND area($geometry) < {min_bestand_m2}',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(small_tree_patches, context, feedback)

        small_buf = self.run_alg('native:buffer', {
            'INPUT': small_tree_patches,
            'DISTANCE': plenter_radius,
            'SEGMENTS': 5,
            'END_CAP_STYLE': 0,
            'JOIN_STYLE': 0,
            'MITER_LIMIT': 2.0,
            'DISSOLVE': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(small_buf, context, feedback)

        plenter_summary = self.run_alg('native:joinbylocationsummary', {
            'INPUT': small_buf,
            'PREDICATE': list((0,)),
            'JOIN': small_tree_patches,
            'JOIN_FIELDS': ['klasse'],
            'SUMMARIES': list((1,)),
            'DISCARD_NONMATCHING': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        patches_plenter_joined = self.run_alg('native:joinattributestable', {
            'INPUT': patches_pre,
            'FIELD': 'patch_id',
            'INPUT_2': plenter_summary,
            'FIELD_2': 'patch_id',
            'FIELDS_TO_COPY': ['klasse_unique'],
            'METHOD': 1,
            'DISCARD_NONMATCHING': False,
            'PREFIX': 'pl_',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        patches_classified = self.run_alg('native:fieldcalculator', {
            'INPUT': patches_plenter_joined,
            'FIELD_NAME': 'klasse_final',
            'FIELD_TYPE': 1,
            'FIELD_LENGTH': 5,
            'FORMULA': (
                'CASE '
                f'WHEN "klasse" >= 2 AND "klasse" <= 6 AND area($geometry) < {min_bestand_m2} '
                f'AND coalesce("pl_klasse_unique", 0) >= {plenter_min_cls} THEN 7 '
                'ELSE "klasse" '
                'END'
            ),
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        patches_clean = self.run_alg('native:renametablefield', {
            'INPUT': self.run_alg('native:retainfields', {
                'INPUT': patches_classified,
                'FIELDS': ['klasse_final'],
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback),
            'FIELD': 'klasse_final',
            'NEW_NAME': 'klasse',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        diss_vec = self.run_alg('native:dissolve', {
            'INPUT': patches_clean,
            'FIELD': ['klasse'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        current_vec = self.run_alg('native:multiparttosingleparts', {
            'INPUT': diss_vec,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        # Konturen glätten & mit Grundstücken (GST) verschneiden
        feedback.pushInfo('   -> Verschneide Bestandesklassen mit einzelnen Grundstücken (GST)...')
        # Keine unabhängige Glättung: gemeinsame Grenzen bleiben deckungsgleich.
        wuchs_smooth = current_vec
        wuchs_fixed = self.run_alg('native:fixgeometries', {
            'INPUT': wuchs_smooth,
            'METHOD': 1,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(wuchs_fixed, context, feedback)

        parcel_key = self.run_alg('native:fieldcalculator', {
            'INPUT': aoi_with_gst, 'FIELD_NAME':'wald_parcel_id','FIELD_TYPE':1,'FORMULA':'$id',
            'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
        wuchs_intersect = self.run_alg('native:intersection', {
            'INPUT': wuchs_fixed,
            'OVERLAY': parcel_key,
            'INPUT_FIELDS': ['klasse'],
            'OVERLAY_FIELDS': ['GST','wald_parcel_id'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        # Minimum density patches after clipping; do not merge across GST.
        from .area_optimizer import parts, merge_small, validate, union
        stand_layer=QgsProcessingUtils.mapLayerFromString(wuchs_intersect,context)
        by_gst=defaultdict(dict)
        for f in stand_layer.getFeatures():
            for g in parts(f.geometry()):
                d=by_gst[(str(f['GST']),f['wald_parcel_id'])]
                d[len(d)]={'g':g,'stand':str(f['klasse']),'abt':0,'bring':None}
        opt=self.make_memory('MultiPolygon',target_crs,'stand_optimized',
                             [QgsField('GST',QVariant.String),QgsField('klasse',QVariant.Int)])
        out=[]
        for (gst,_),rs in by_gst.items():
            expected=union(r['g'] for r in rs.values())
            rs=merge_small(rs,min_bestand_m2,0,feedback,protect_clearing=True)
            validate([r['g'] for r in rs.values()],expected,'Bestandesklassen '+gst)
            for r in rs.values():
                out.append(self.make_feature(opt,self.polygon_only(r['g']),[gst,int(r['stand'])]))
        opt.dataProvider().addFeatures(out);opt.updateExtents()
        wuchs_grouped=opt
        wuchs_sorted = self.run_alg('native:orderbyexpression', {
            'INPUT': wuchs_grouped,
            'EXPRESSION': '"GST" || \'_\' || to_string("klasse")',
            'ASCENDING': True,
            'NULLS_FIRST': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(wuchs_sorted, context, feedback)

        # ---------------------------------------------------------------------
        # 5.7 Kennzahlen (Stammzahl, Mittelhöhe, VFM & EFM) berechnen & speichern
        # ---------------------------------------------------------------------
        feedback.pushInfo('   -> Berechne Stammzahl, mittlere Bestandeshöhe, VFM und EFM pro Grundstück & Klasse...')
        step1 = self.run_alg('native:fieldcalculator', {
            'INPUT': wuchs_sorted,
            'FIELD_NAME': 'Bestandesklasse',
            'FIELD_TYPE': 2,
            'FIELD_LENGTH': 60,
            'FORMULA': (
                "CASE "
                "WHEN \"klasse\" = 1 THEN '1: Blöße / Kahlfläche (unbestockt)' "
                "WHEN \"klasse\" = 2 THEN '2: Jungwuchs / Kultur (bis 2 m)' "
                "WHEN \"klasse\" = 3 THEN '3: Dickung (2 - 10 m)' "
                "WHEN \"klasse\" = 4 THEN '4: Stangenholz (10 - 20 m)' "
                "WHEN \"klasse\" = 5 THEN '5: Baumholz (20 - 30 m)' "
                "WHEN \"klasse\" = 6 THEN '6: Starkes Baumholz / Altholz (> 30 m)' "
                "ELSE '7: Plenterartig / Ungleichaltrig' "
                "END"
            ),
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step1=self.run_alg('native:fieldcalculator',{
            'INPUT':step1,'FIELD_NAME':'Bestand_ID','FIELD_TYPE':1,'FORMULA':'$id + 1',
            'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
        step1,stand_species=enrich_areas(step1,stats_tops,crowns_aoi,target_crs,context,feedback,
                    method_hint=method_name,species_details=False)

        step2 = self.run_alg('native:fieldcalculator', {
            'INPUT': step1,
            'FIELD_NAME': 'Flaeche_ha',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 4,
            'FORMULA': 'round(area($geometry) / 10000.0, 4)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step3 = self.run_alg('native:fieldcalculator', {
            'INPUT': step2,
            'FIELD_NAME': 'Stammzahl',
            'FIELD_TYPE': 1,
            'FIELD_LENGTH': 10,
            'FORMULA': 'coalesce("VFM_count", 0)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step4 = self.run_alg('native:fieldcalculator', {
            'INPUT': step3,
            'FIELD_NAME': 'mittlere_Bestandeshoehe',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 8,
            'FIELD_PRECISION': 1,
            'FORMULA': 'round("Baumhoehe_mean" * 2.0, 0) / 2.0',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step5 = self.run_alg('native:fieldcalculator', {
            'INPUT': step4,
            'FIELD_NAME': 'VFM_gesamt',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 2,
            'FORMULA': 'round("VFM_sum", 2)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step6 = self.run_alg('native:fieldcalculator', {
            'INPUT': step5,
            'FIELD_NAME': 'VFM_pro_ha',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 1,
            'FORMULA': 'CASE WHEN area($geometry) > 0 THEN round("VFM_sum" / (area($geometry) / 10000.0), 1) ELSE 0 END',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step7 = self.run_alg('native:fieldcalculator', {
            'INPUT': step6,
            'FIELD_NAME': 'EFM_gesamt',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 2,
            'FORMULA': 'round("EFM_sum", 2)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step8 = self.run_alg('native:fieldcalculator', {
            'INPUT': step7,
            'FIELD_NAME': 'EFM_pro_ha',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 1,
            'FORMULA': 'CASE WHEN area($geometry) > 0 THEN round("EFM_sum" / (area($geometry) / 10000.0), 1) ELSE 0 END',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step8 = self.run_alg('native:fieldcalculator', {
            'INPUT': step8, 'FIELD_NAME': 'lauf_id', 'FIELD_TYPE': 2, 'FIELD_LENGTH': 36,
            'FORMULA': QgsExpression.quotedString(lauf_id), 'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        stand_result=self.run_alg('native:retainfields', {
            'INPUT': step8,
            'FIELDS': [
                'GST',
                'Bestand_ID',
                'Bestandesklasse',
                'Flaeche_ha',
                'Stammzahl',
                'mittlere_Bestandeshoehe',
                'VFM_gesamt',
                'VFM_pro_ha',
                'EFM_gesamt',
                'EFM_pro_ha', 'lauf_id'
            ] + [name for name, _ in EXTRA_FIELDS],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        # Only the three authoritative layers are saved. No duplicate classification,
        # parcel, CSV or training point files; training audit is in the Processing log.
        stand_result=QgsProcessingUtils.mapLayerFromString(stand_result,context) if isinstance(stand_result,str) else stand_result
        from .layer_helpers import memory,add
        from datetime import date
        dt=self.parameterAsString(parameters,'AUFNAHMEDATUM',context).strip()
        if dt:
            try:dt=date.fromisoformat(dt).isoformat()
            except ValueError:raise QgsProcessingException('Aufnahmedatum bitte als JJJJ-MM-TT angeben.')
        provenance={'Aufnahmedatum':dt or None,'Datenquelle':self.parameterAsString(parameters,'DATENQUELLE',context).strip() or ndom_layer.name(),
                    'nDOM_Pixel_m':max(abs(ndom_layer.rasterUnitsPerPixelX()),abs(ndom_layer.rasterUnitsPerPixelY())),
                    'Modellversion':'2.3.6'}
        pjson=json.dumps({'Kronenverfahren':method_name,'Mindesthoehe_m':min_height,'Suchfenster_m':win_size_m,
            'Snap_m':snap_dist_m,'Kronenradius_m':max_radius,'Kronenrand_m':crown_min,'Kronenrelativ':crown_rel,
            'Waldtyp':waldtyp_idx,'Hoehenstufe':hoehenstufe_idx,'Wuechsigkeit':wuechsigkeit_idx,'Kronen_BHD':use_crown_bhd,
            'Ernteverlust_pct':ernteverlust_pct,'Baumarten':species_status,'Mindestbestand_m2':min_bestand_m2,
            'Plenter_Radius_m':plenter_radius,'Plenter_Klassen':plenter_min_cls},ensure_ascii=False)
        def provenance_layer(src,stand=False):
            fields=[f for f in src.fields() if f.name()!='fid']+[QgsField(n,QVariant.Double if n=='nDOM_Pixel_m' else QVariant.String) for n in provenance]
            if stand:fields.append(QgsField('Modellparameter',QVariant.String))
            result=memory(src.name(),src.wkbType(),src.crs(),fields)
            batch=[]
            for j,f in enumerate(src.getFeatures()):
                if j%1024==0:self.check_cancel(feedback)
                attrs={n:val(f,n) for n in src.fields().names()}
                attrs.update(provenance)
                if stand:attrs['Modellparameter']=pjson
                batch.append((f.geometry(),attrs))
                if len(batch)>=2048:add(result,batch);batch=[]
            add(result,batch);return result
        tops_layer,crown_layer,bestandes_layer=save_package(package_path,
                        (provenance_layer(stats_tops),provenance_layer(final_crowns),provenance_layer(stand_result,True)),context,feedback)
        from .presentation import style_inventory,save_default_style
        for layer,kind in ((tops_layer,'Baumkataster'),(crown_layer,'Baumkronen'),
                           (bestandes_layer,'Bestandesklassen')):
            style_inventory(layer,kind,feedback,persist=False)
        saved=[save_default_style(layer,feedback) for layer in (bestandes_layer,crown_layer,tops_layer)]
        # Reopen the three new layers after adding style metadata, before
        # attaching them to a live canvas. Avoid stale OGR read handles.
        if all(saved):
            del layer,tops_layer,crown_layer,bestandes_layer
            tops_layer,crown_layer,bestandes_layer=read_package(package_path)
        publish_inventory((tops_layer,crown_layer,bestandes_layer),context,feedback)
        feedback.pushInfo('GeoPackage mit Baumkataster, Baumkronen und Bestandesklassen: '+package_path)
        return {self.OUTPUT_FOLDER:out_folder,'OUTPUT_GPKG':package_path,
                'OUTPUT_TREETOPS':uri(package_path,'Baumkataster'),
                'OUTPUT_CROWNS':uri(package_path,'Baumkronen'),
                'OUTPUT_STANDS':uri(package_path,'Bestandesklassen'),
                'SEGMENTATION_STATUS':species_status}

    # =========================================================================
    # 6. KARTENDARSTELLUNG / STYLING
    # =========================================================================
    def apply_wuchsklassen_style(self, layer):
        stufen = [
            ('1: Blöße / Kahlfläche (unbestockt)', '#ffffff'),
            ('2: Jungwuchs / Kultur (bis 2 m)', '#ffe600'),
            ('3: Dickung (2 - 10 m)', '#e31a1c'),
            ('4: Stangenholz (10 - 20 m)', '#33a02c'),
            ('5: Baumholz (20 - 30 m)', '#1f78b4'),
            ('6: Starkes Baumholz / Altholz (> 30 m)', '#8c510a'),
            ('7: Plenterartig / Ungleichaltrig', '#756bb1')
        ]
        categories = list()
        for class_label, color_hex in stufen:
            symbol = QgsSymbol.defaultSymbol(QgsWkbTypes.GeometryType.PolygonGeometry)
            symbol.setColor(QColor(color_hex))
            symbol.setOpacity(0.70)
            categories.append(QgsRendererCategory(class_label, symbol, class_label))

        renderer = QgsCategorizedSymbolRenderer('Bestandesklasse', categories)
        layer.setRenderer(renderer)

    def apply_height_style(self, layer, is_point):
        classes = [
            (0.0, 2.0, '0.0 - 2.0 m', '#ffffff'),
            (2.0, 5.0, '2 - 5 m', '#e5f5e0'),
            (5.0, 10.0, '5 - 10 m', '#c7e9c0'),
            (10.0, 15.0, '10 - 15 m', '#a1d99b'),
            (15.0, 20.0, '15 - 20 m', '#74c476'),
            (20.0, 25.0, '20 - 25 m', '#41ab5d'),
            (25.0, 30.0, '25 - 30 m', '#238b45'),
            (30.0, 35.0, '30 - 35 m', '#005a32'),
            (35.0, 40.0, '35 - 40 m', '#2171b5'),
            (40.0, 50.0, '40 - 50 m', '#08306b'),
            (50.0, 60.0, '50 - 60 m', '#54278f'),
            (60.0, 9999.0, '> 60 m', '#e31a1c')
        ]

        max_bhd = 80.0
        bhd_idx = layer.fields().indexOf('BHD')
        if is_point and bhd_idx != -1:
            val = layer.maximumValue(bhd_idx)
            if val is not None and val != NULL and float(val) > 1.0:
                max_bhd = float(val)

        bhd_size_expr = f'scale_linear(clamp(1, "BHD", {max_bhd}), 1, {max_bhd}, 0.1, 2.0)'

        ranges = list()
        geom_type = QgsWkbTypes.GeometryType.PointGeometry if is_point else QgsWkbTypes.GeometryType.PolygonGeometry

        for low, high, range_label, color_hex in classes:
            symbol = QgsSymbol.defaultSymbol(geom_type)
            symbol.setColor(QColor(color_hex))

            if is_point:
                sym_layer = symbol.symbolLayer(0)
                if sym_layer:
                    sym_layer.setStrokeWidth(0.1)
                symbol.setDataDefinedSize(QgsProperty.fromExpression(bhd_size_expr))
            else:
                symbol.setOpacity(0.50)

            ranges.append(QgsRendererRange(low, high, symbol, range_label))

        renderer = QgsGraduatedSymbolRenderer('Baumhoehe', ranges)

        if is_point:
            effect_stack = QgsEffectStack()

            drop_shadow = QgsDropShadowEffect()
            drop_shadow.setEnabled(True)
            effect_stack.appendEffect(drop_shadow)

            source_effect = QgsDrawSourceEffect()
            source_effect.setEnabled(True)
            effect_stack.appendEffect(source_effect)

            effect_stack.setEnabled(True)
            renderer.setPaintEffect(effect_stack)

        layer.setRenderer(renderer)