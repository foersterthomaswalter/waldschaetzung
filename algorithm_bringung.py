import os
import time
import heapq
import numpy as np
from osgeo import gdal, ogr
from qgis.PyQt.QtCore import QCoreApplication, QVariant
from qgis.PyQt.QtGui import QColor, QIcon
from qgis.core import (
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsFeatureRequest,
    QgsProcessingParameterDefinition,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterField,
    QgsProcessingParameterMultipleLayers,
    QgsProcessingParameterRasterLayer,
    QgsProcessingParameterNumber,
    QgsProcessingParameterFolderDestination,
    QgsProcessingUtils,
    QgsVectorLayer,
    QgsFeature,
    QgsCoordinateTransform,
    QgsProject,
    QgsSymbol,
    QgsRendererCategory,
    QgsCategorizedSymbolRenderer,
    QgsWkbTypes,
    QgsField,
)
import processing

class ForstHangneigungAnalyse(QgsProcessingAlgorithm):
    # =========================================================================
    # 1. PARAMETER-KONSTANTEN
    # =========================================================================
    INPUT_AOI = 'INPUT_AOI'
    GST_FIELD = 'GST_FIELD'
    INPUT_DGM = 'INPUT_DGM'
    INPUT_ROADS = 'INPUT_ROADS'
    OUTPUT_FOLDER = 'OUTPUT_FOLDER'

    AOI_BUFFER_M = 'AOI_BUFFER_M'
    PIXEL_SIZE = 'PIXEL_SIZE'
    MIN_PIXELS = 'MIN_PIXELS'
    WATERSHED_THRESHOLD = 'WATERSHED_THRESHOLD'

    GRENZE_1 = 'GRENZE_1'
    GRENZE_2 = 'GRENZE_2'
    GRENZE_3 = 'GRENZE_3'
    GRENZE_4 = 'GRENZE_4'

    # =========================================================================
    # 2. METADATEN & UI-BESCHREIBUNG
    # =========================================================================
    def tr(self, string):
        return QCoreApplication.translate('Processing', string)

    def createInstance(self):
        return ForstHangneigungAnalyse()

    def name(self):
        return 'forsthangneigunganalyse'

    def displayName(self):
        return self.tr('Bringung: Hangneigung & Weg-Einzugsgebiete')

    def group(self):
        return ''

    def groupId(self):
        return ''

    def icon(self):
        icon_path = os.path.join(os.path.dirname(__file__), 'bringung.png')
        return QIcon(icon_path)

    def shortHelpString(self):
        return self.tr(
            'Zeichnet die hydrologischen Bringungs-Einzugsgebiete zu den bestehenden Wegen '
            '(Forstwege, Güterwege, Straßen im 100 m Umfeld) und gliedert die '
            '5 Hangneigungs-Betriebsklassen pro Grundstück (GST).'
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
            self.INPUT_DGM,
            self.tr('3. Geländemodell (DGM)')
        ))

        self.addParameter(QgsProcessingParameterMultipleLayers(
            self.INPUT_ROADS,
            self.tr('4. Bestehendes Wegenetz (Forstwege, Güterwege, Straßen – mehrfach wählbar)'),
            layerType=QgsProcessing.SourceType.TypeVectorLine,
            optional=True
        ))

        self.addParameter(QgsProcessingParameterFolderDestination(
            self.OUTPUT_FOLDER,
            self.tr('5. Zielordner für Ergebnisse')
        ))

        # --- 3.2 Erweiterte Parameter: Gelände, Umfeld-Puffer & Einzugsgebiete ---
        self.add_advanced_param(QgsProcessingParameterNumber(
            self.AOI_BUFFER_M,
            self.tr('── [Gelände & EZG] Umfeld-Betrachtung über AOI hinaus in Metern (Standard: 100 m)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=100.0,
            minValue=10.0
        ), decimals=0)

        self.add_advanced_param(QgsProcessingParameterNumber(
            self.PIXEL_SIZE,
            self.tr('── [Gelände & EZG] Ziel-Auflösung / Glättung des DGM (m)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=2.5,
            minValue=0.5
        ))

        self.add_advanced_param(QgsProcessingParameterNumber(
            self.MIN_PIXELS,
            self.tr('── [Gelände & EZG] Mindestgröße für Hangneigungs-Inseln (Pixel)'),
            type=QgsProcessingParameterNumber.Type.Integer,
            defaultValue=25,
            minValue=1
        ))

        self.add_advanced_param(QgsProcessingParameterNumber(
            self.WATERSHED_THRESHOLD,
            self.tr('── [Gelände & EZG] Fallback-Einzugsgebiet (ohne Wegenetz): Mindestgröße (Pixel)'),
            type=QgsProcessingParameterNumber.Type.Integer,
            defaultValue=500,
            minValue=20
        ))

        # --- 3.3 Erweiterte Parameter: Hangneigungs-Betriebsklassen ---
        self.add_advanced_param(QgsProcessingParameterNumber(
            self.GRENZE_1,
            self.tr('── [Betriebsklassen] Obergrenze Klasse 1: Schleppergelände (%)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=30.0,
            minValue=1.0
        ), decimals=1)

        self.add_advanced_param(QgsProcessingParameterNumber(
            self.GRENZE_2,
            self.tr('── [Betriebsklassen] Obergrenze Klasse 2: Übergangsgelände (%)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=50.0,
            minValue=1.0
        ), decimals=1)

        self.add_advanced_param(QgsProcessingParameterNumber(
            self.GRENZE_3,
            self.tr('── [Betriebsklassen] Obergrenze Klasse 3: Seilgelände (%)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=100.0,
            minValue=1.0
        ), decimals=1)

        self.add_advanced_param(QgsProcessingParameterNumber(
            self.GRENZE_4,
            self.tr('── [Betriebsklassen] Obergrenze Klasse 4: Extremes Gelände (%)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=150.0,
            minValue=1.0
        ), decimals=1)

    # =========================================================================
    # 4. HILFSMETHODEN
    # =========================================================================
    def run_alg(self, alg_id, params, context, feedback):
        """Kurzform für processing.run als Child-Algorithmus."""
        return processing.run(
            alg_id,
            params,
            context=context,
            feedback=feedback,
            is_child_algorithm=True
        ).get('OUTPUT')

    def add_spatial_index(self, layer_path, context, feedback):
        """Erstellt einen räumlichen Index für schnellere Verschneidungen ohne Warnmeldungen."""
        if layer_path:
            self.run_alg('native:createspatialindex', {'INPUT': layer_path}, context, feedback)
        return layer_path

    def get_safe_path(self, folder, filename):
        """Erzeugt einen eindeutigen Dateipfad (falls Datei gesperrt ist, mit Zeitstempel)."""
        path = os.path.join(folder, filename)
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                base, ext = os.path.splitext(filename)
                stamp = time.strftime('%H%M%S')
                path = os.path.join(folder, f'{base}_{stamp}{ext}')
        return path

    def find_road_fields(self, layer):
        """Sucht automatisch nach typischen Namens- und Kategorie-Feldern im Wegelayer."""
        field_names = [f.name() for f in layer.fields()]
        upper_map = {f.upper(): f for f in field_names}

        name_candidates = [
            'NAME', 'BEZEICHNUNG', 'BEZ', 'WEGNAME', 'STRASSENNAME',
            'STR_NAME', 'L_NAME', 'WEG_NAME', 'TITEL', 'OBJ_NAME'
        ]
        cat_candidates = [
            'KATEGORIE', 'KAT', 'TYP', 'ART', 'FUNKTION', 'KLASSE',
            'WEGTYP', 'WEG_TYP', 'STR_KAT', 'EDG_CAT', 'BELAG'
        ]

        found_name = next((upper_map[c] for c in name_candidates if c in upper_map), None)
        found_cat = next((upper_map[c] for c in cat_candidates if c in upper_map), None)
        return found_name, found_cat

    def compute_watersheds_numpy(self, dgm_path, out_basin_path, min_basin_pixels, roads_vector_path=None):
        """
        Berechnet Einzugsgebiete (D8) rein mit NumPy & GDAL.
        Wenn roads_vector_path übergeben wird, wird jedes Pixel dem Weg zugeordnet,
        zu dem es bergab entwässert bzw. am nächsten liegt (Bringungs-Einzugsgebiet).
        """
        ds = gdal.Open(dgm_path)
        band = ds.GetRasterBand(1)
        nodata = band.GetNoDataValue()
        dem = band.ReadAsArray().astype(np.float64)
        gt = ds.GetGeoTransform()
        proj = ds.GetProjection()
        ds = None

        rows, cols = dem.shape
        valid = np.ones((rows, cols), dtype=bool)
        if nodata is not None:
            valid &= ~np.isclose(dem, nodata)
        valid &= ~np.isnan(dem)

        # 1. Senken füllen (Priority-Flood) für sauberen Abfluss
        filled = np.where(valid, dem, np.inf)
        visited = ~valid.copy()
        pq = list()

        for r in range(rows):
            for c in range(cols):
                if valid[r, c] and (
                    r == 0 or r == rows - 1 or c == 0 or c == cols - 1 or
                    not np.all(valid[max(0, r - 1):min(rows, r + 2), max(0, c - 1):min(cols, c + 2)])
                ):
                    visited[r, c] = True
                    heapq.heappush(pq, (filled[r, c], r, c))

        neighbors = [
            (-1, -1, 1.4142), (-1, 0, 1.0), (-1, 1, 1.4142),
            (0, -1, 1.0),                    (0, 1, 1.0),
            (1, -1, 1.4142),  (1, 0, 1.0),  (1, 1, 1.4142)
        ]

        while pq:
            z, r, c = heapq.heappop(pq)
            for dr, dc, _ in neighbors:
                nr, nc = r + dr, c + dc
                if 0 <= nr < rows and 0 <= nc < cols and not visited[nr, nc]:
                    visited[nr, nc] = True
                    if filled[nr, nc] < z:
                        filled[nr, nc] = z + 1e-5
                    heapq.heappush(pq, (filled[nr, nc], nr, nc))

        # 2. D8-Steilster Abstieg pro Pixel bestimmen
        receiver = np.arange(rows * cols, dtype=np.int32).reshape((rows, cols))
        max_slope = np.zeros((rows, cols), dtype=np.float64)

        for dr, dc, dist in neighbors:
            r0, r1 = max(0, -dr), min(rows, rows - dr)
            c0, c1 = max(0, -dc), min(cols, cols - dc)
            sub_z = filled[r0:r1, c0:c1]
            nbr_z = filled[r0 + dr:r1 + dr, c0 + dc:c1 + dc]
            sub_valid = valid[r0:r1, c0:c1] & valid[r0 + dr:r1 + dr, c0 + dc:c1 + dc]

            slope = np.where(sub_valid, (sub_z - nbr_z) / dist, -1.0)
            better = slope > max_slope[r0:r1, c0:c1]
            max_slope[r0:r1, c0:c1] = np.where(better, slope, max_slope[r0:r1, c0:c1])

            nbr_ids = (np.arange(r0 + dr, r1 + dr)[:, None] * cols + np.arange(c0 + dc, c1 + dc)[None, :])
            receiver[r0:r1, c0:c1] = np.where(better, nbr_ids, receiver[r0:r1, c0:c1])

        flat_rec = receiver.ravel()
        in_degree = np.bincount(flat_rec, minlength=rows * cols)
        self_loops = flat_rec == np.arange(rows * cols)
        in_degree[self_loops] -= 1

        acc = np.where(valid.ravel(), 1, 0)
        order = list()
        queue = list(np.where((in_degree == 0) & valid.ravel())[0])
        head = 0
        while head < len(queue):
            u = queue[head]
            head += 1
            order.append(u)
            v = flat_rec[u]
            if v != u:
                acc[v] += acc[u]
                in_degree[v] -= 1
                if in_degree[v] == 0:
                    queue.append(v)

        # 3A. Wenn bestehende Wege vorhanden sind: Einzugsgebiete auf die Wege beziehen!
        has_burned_roads = False
        road_grid = np.zeros((rows, cols), dtype=np.int32)
        if roads_vector_path and os.path.exists(roads_vector_path):
            mem_drv = gdal.GetDriverByName('MEM')
            r_ds = mem_drv.Create('', cols, rows, 1, gdal.GDT_Int32)
            r_ds.SetGeoTransform(gt)
            r_ds.SetProjection(proj)
            r_band = r_ds.GetRasterBand(1)
            r_band.Fill(0)

            ogr_ds = ogr.Open(roads_vector_path)
            if ogr_ds:
                ogr_lyr = ogr_ds.GetLayer(0)
                if ogr_lyr and ogr_lyr.GetFeatureCount() > 0:
                    gdal.RasterizeLayer(r_ds, [1], ogr_lyr, options=['ATTRIBUTE=weg_id', 'ALL_TOUCHED=TRUE'])
                    road_grid = r_band.ReadAsArray()
                    if np.any(road_grid > 0):
                        has_burned_roads = True
            ogr_ds = None
            r_ds = None

        if has_burned_roads:
            flat_road = road_grid.ravel().copy()
            # 1. Abfluss-Vererbung: Wenn ein Pixel bergab auf einen Weg trifft, erbt es dessen weg_id
            for u in reversed(order):
                if flat_road[u] == 0:
                    v = flat_rec[u]
                    if flat_road[v] > 0:
                        flat_road[u] = flat_road[v]

            # 2. Restliche Pixel (unterhalb des tiefsten Weges / zum Talgrund abfließend):
            #    Nächstgelegenen Weg (euklidisch / Gegenhang-Vorlieferung) zuordnen
            unassigned = valid.ravel() & (flat_road == 0)
            if np.any(unassigned):
                from scipy.ndimage import distance_transform_edt
                _, nearest_idx = distance_transform_edt(road_grid == 0, return_indices=True)
                nearest_road_grid = road_grid[nearest_idx[0], nearest_idx[1]]
                flat_road = np.where(unassigned, nearest_road_grid.ravel(), flat_road)

            basin_arr = np.where(valid, flat_road.reshape((rows, cols)), 0).astype(np.int32)
        else:
            # 3B. Fallback ohne Wegenetz: klassische hydrologische Einzugsgebiete
            basin_id = np.zeros(rows * cols, dtype=np.int32)
            next_id = 1
            for u in reversed(order):
                v = flat_rec[u]
                if v == u or (acc[u] >= min_basin_pixels and acc[v] >= min_basin_pixels * 2 and basin_id[v] == 0):
                    basin_id[u] = next_id
                    next_id += 1
                elif basin_id[v] > 0 and acc[u] >= min_basin_pixels and acc[v] >= acc[u] * 2.5:
                    basin_id[u] = next_id
                    next_id += 1
                else:
                    basin_id[u] = basin_id[v] if basin_id[v] > 0 else next_id
                    if basin_id[v] == 0:
                        next_id += 1

            basin_arr = np.where(valid, basin_id.reshape((rows, cols)), 0).astype(np.int32)

        driver = gdal.GetDriverByName('GTiff')
        out_ds = driver.Create(out_basin_path, cols, rows, 1, gdal.GDT_Int32)
        out_ds.SetGeoTransform(gt)
        out_ds.SetProjection(proj)
        out_band = out_ds.GetRasterBand(1)
        out_band.SetNoDataValue(0)
        out_band.WriteArray(basin_arr)
        out_ds = None

    # =========================================================================
    # 5. HAUPTPROZESS (VERARBEITUNG)
    # =========================================================================
    def processAlgorithm(self, parameters, context, feedback):
        # ---------------------------------------------------------------------
        # 5.1 Eingabeparameter einlesen & Pfade vorbereiten
        # ---------------------------------------------------------------------
        gst_fields = self.parameterAsFields(parameters, self.GST_FIELD, context)
        gst_field = gst_fields[0] if gst_fields else ''
        dgm_layer = self.parameterAsRasterLayer(parameters, self.INPUT_DGM, context)
        road_layers = self.parameterAsLayerList(parameters, self.INPUT_ROADS, context)
        aoi_buffer_m = self.parameterAsDouble(parameters, self.AOI_BUFFER_M, context)
        pixel_size = self.parameterAsDouble(parameters, self.PIXEL_SIZE, context)
        min_pixels = self.parameterAsInt(parameters, self.MIN_PIXELS, context)
        ws_threshold = self.parameterAsInt(parameters, self.WATERSHED_THRESHOLD, context)
        g1 = self.parameterAsDouble(parameters, self.GRENZE_1, context)
        g2 = self.parameterAsDouble(parameters, self.GRENZE_2, context)
        g3 = self.parameterAsDouble(parameters, self.GRENZE_3, context)
        g4 = self.parameterAsDouble(parameters, self.GRENZE_4, context)
        out_folder = self.parameterAsString(parameters, self.OUTPUT_FOLDER, context)
        os.makedirs(out_folder, exist_ok=True)

        dgm_clip_path = self.get_safe_path(out_folder, '01_DGM_AOI_geglaettet.tif')
        slope_raster_path = self.get_safe_path(out_folder, '02_Hangneigung_Prozent.tif')
        ezg_out_path = self.get_safe_path(out_folder, '03_EZG_Wegenetz.gpkg')
        vector_out_path = self.get_safe_path(out_folder, '04_EZG_Hangneigung.gpkg')
        kombi_out_path = self.get_safe_path(out_folder, '05_EZG_Betriebsklassen.gpkg')
        target_crs = dgm_layer.crs()

        # ---------------------------------------------------------------------
        # 5.2 AOI reparieren, GST ermitteln & DGM (+100 m Umfeld) zuschneiden
        # ---------------------------------------------------------------------
        feedback.pushInfo(f'0. Lade DGM-Ausschnitt für AOI inkl. {aoi_buffer_m:.0f} m Umfeld...')
        aoi_extracted = self.run_alg('native:savefeatures', {
            'INPUT': parameters[self.INPUT_AOI],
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

        gst_expr = f'to_string("{chosen_col}")' if chosen_col else 'to_string($id)'

        aoi_with_gst = self.run_alg('native:fieldcalculator', {
            'INPUT': aoi_fixed,
            'FIELD_NAME': 'GST',
            'FIELD_TYPE': 2,
            'FIELD_LENGTH': 50,
            'FORMULA': gst_expr,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(aoi_with_gst, context, feedback)

        # Puffer (Standard 100 m) über AOI hinaus
        aoi_buffered = self.run_alg('native:buffer', {
            'INPUT': aoi_fixed,
            'DISTANCE': max(25.0, aoi_buffer_m),
            'SEGMENTS': 5,
            'END_CAP_STYLE': 0,
            'JOIN_STYLE': 0,
            'MITER_LIMIT': 2.0,
            'DISSOLVE': True,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(aoi_buffered, context, feedback)

        dgm_subset = self.run_alg('native:rastercalc', {
            'EXPRESSION': f'"{dgm_layer.name()}@1"',
            'LAYERS': [dgm_layer],
            'EXTENT': aoi_buffered,
            'CELLSIZE': dgm_layer.rasterUnitsPerPixelX(),
            'CRS': target_crs,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        feedback.pushInfo(f'1. Schneide DGM (+{aoi_buffer_m:.0f} m Umfeld) zu und glätte auf {pixel_size} m...')
        self.run_alg('gdal:cliprasterbymasklayer', {
            'INPUT': dgm_subset,
            'MASK': aoi_buffered,
            'SOURCE_CRS': target_crs,
            'TARGET_CRS': target_crs,
            'CROP_TO_CUTLINE': True,
            'KEEP_RESOLUTION': False,
            'SET_RESOLUTION': True,
            'X_RESOLUTION': pixel_size,
            'Y_RESOLUTION': pixel_size,
            'RESAMPLING': 5,  # Average
            'OUTPUT': dgm_clip_path
        }, context, feedback)

        # ---------------------------------------------------------------------
        # 5.3 Bestehendes Wegenetz im 100m-Umfeld aufbereiten & Weg-Einzugsgebiete zeichnen
        # ---------------------------------------------------------------------
        roads_gpkg_tmp = None
        roads_attr_layer = None
        if road_layers:
            feedback.pushInfo(f'2. Bereite bestehendes Wegenetz auf ({len(road_layers)} Layer)...')
            buf_lyr = QgsProcessingUtils.mapLayerFromString(aoi_buffered, context)
            buf_extent = buf_lyr.extent() if buf_lyr else None

            roads_mem = QgsVectorLayer(f'MultiLineString?crs={target_crs.authid()}', 'roads_clean', 'memory')
            roads_prov = roads_mem.dataProvider()
            roads_prov.addAttributes([
                QgsField('Bringungsname', QVariant.String, len=100),
                QgsField('Bringungskategorie', QVariant.String, len=80)
            ])
            roads_mem.updateFields()
            road_feats = list()

            for r_lyr in road_layers:
                if not r_lyr or not buf_extent:
                    continue

                name_col, cat_col = self.find_road_fields(r_lyr)
                tr_to_road = QgsCoordinateTransform(target_crs, r_lyr.crs(), QgsProject.instance())
                tr_to_target = QgsCoordinateTransform(r_lyr.crs(), target_crs, QgsProject.instance())
                road_rect = tr_to_road.transformBoundingBox(buf_extent)

                req = QgsFeatureRequest().setFilterRect(road_rect)
                for feat in r_lyr.getFeatures(req):
                    geom = feat.geometry()
                    if geom.isNull() or geom.isEmpty():
                        continue
                    if not geom.isGeosValid():
                        geom = geom.makeValid()
                    if geom.isNull() or geom.isEmpty():
                        continue
                    res = geom.transform(tr_to_target)
                    if res != 0 or geom.isNull() or geom.isEmpty():
                        feedback.pushDebugInfo('Überspringe nicht transformierbares Wegsegment.')
                        continue

                    val_name = str(feat[name_col]).strip() if (name_col and feat[name_col] not in (None, 'NULL')) else ''
                    val_cat = str(feat[cat_col]).strip() if (cat_col and feat[cat_col] not in (None, 'NULL')) else ''

                    new_feat = QgsFeature()
                    new_feat.setGeometry(geom)
                    new_feat.setAttributes([
                        val_name if val_name else None,
                        val_cat if val_cat else None
                    ])
                    road_feats.append(new_feat)

            if road_feats:
                roads_prov.addFeatures(road_feats)
                roads_mem.updateExtents()
                self.add_spatial_index(roads_mem, context, feedback)

                roads_clipped = self.run_alg('native:clip', {
                    'INPUT': roads_mem,
                    'OVERLAY': aoi_buffered,
                    'OUTPUT': 'TEMPORARY_OUTPUT'
                }, context, feedback)

                # Zusammenhängende Wegabschnitte mit gleichem Namen & gleicher Kategorie vereinigen
                roads_diss = self.run_alg('native:dissolve', {
                    'INPUT': roads_clipped,
                    'FIELD': ['Bringungsname', 'Bringungskategorie'],
                    'OUTPUT': 'TEMPORARY_OUTPUT'
                }, context, feedback)

                roads_single = self.run_alg('native:multiparttosingleparts', {
                    'INPUT': roads_diss,
                    'OUTPUT': 'TEMPORARY_OUTPUT'
                }, context, feedback)

                roads_gpkg_tmp = self.get_safe_path(out_folder, '_tmp_roads.gpkg')
                roads_attr_layer = self.run_alg('native:fieldcalculator', {
                    'INPUT': roads_single,
                    'FIELD_NAME': 'weg_id',
                    'FIELD_TYPE': 1,
                    'FIELD_LENGTH': 10,
                    'FORMULA': '$id',
                    'OUTPUT': roads_gpkg_tmp
                }, context, feedback)

        feedback.pushInfo(f'3. Berechne Bringungs-Einzugsgebiete zu den Wegen (im {aoi_buffer_m:.0f} m Umfeld)...')
        basin_raw_path = self.get_safe_path(out_folder, '_tmp_basin.tif')
        self.compute_watersheds_numpy(dgm_clip_path, basin_raw_path, ws_threshold, roads_gpkg_tmp)

        basin_mode = self.run_alg('gdal:sieve', {
            'INPUT': basin_raw_path,
            'THRESHOLD': max(20, int(1000.0 / (pixel_size ** 2))),
            'EIGHT_CONNECTEDNESS': True,
            'NO_MASK': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        basin_poly = self.run_alg('gdal:polygonize', {
            'INPUT': basin_mode,
            'BAND': 1,
            'FIELD': 'ezg_raw',
            'EIGHT_CONNECTEDNESS': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        basin_dissolved = self.run_alg('native:dissolve', {
            'INPUT': basin_poly,
            'FIELD': ['ezg_raw'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(basin_dissolved, context, feedback)

        basin_clipped = self.run_alg('native:clip', {
            'INPUT': basin_dissolved,
            'OVERLAY': aoi_fixed,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        basin_single = self.run_alg('native:multiparttosingleparts', {
            'INPUT': basin_clipped,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        # Kleinst-Splitter unter 1000 m² mit dem Nachbarn verschmelzen
        current_ezg = basin_single
        for _ in range(15):
            ezg_lyr = QgsProcessingUtils.mapLayerFromString(current_ezg, context)
            if not ezg_lyr or ezg_lyr.featureCount() <= 1:
                break

            small_ezg_ids = [f.id() for f in ezg_lyr.getFeatures() if f.geometry().area() < 1000.0]
            if not small_ezg_ids:
                break

            ezg_lyr.selectByIds(small_ezg_ids)
            elim_ezg = self.run_alg('qgis:eliminateselectedpolygons', {
                'INPUT': ezg_lyr,
                'MODE': 2,
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            diss_ezg = self.run_alg('native:dissolve', {
                'INPUT': elim_ezg,
                'FIELD': ['ezg_raw'],
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            current_ezg = self.run_alg('native:multiparttosingleparts', {
                'INPUT': diss_ezg,
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

        # Topologische Kantenglättung der Einzugsgebiete (0 Lücken, 0 Überlappungen)
        ezg_lines = self.run_alg('native:polygonstolines', {
            'INPUT': current_ezg,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        ezg_lines_diss = self.run_alg('native:dissolve', {
            'INPUT': ezg_lines,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        ezg_lines_simp = self.run_alg('native:simplifygeometries', {
            'INPUT': ezg_lines_diss,
            'METHOD': 0,
            'TOLERANCE': pixel_size * 1.8,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        ezg_lines_smooth = self.run_alg('native:smoothgeometry', {
            'INPUT': ezg_lines_simp,
            'ITERATIONS': 3,
            'OFFSET': 0.25,
            'MAX_ANGLE': 180.0,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        aoi_border = self.run_alg('native:polygonstolines', {
            'INPUT': aoi_fixed,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        all_borders = self.run_alg('native:mergevectorlayers', {
            'LAYERS': [ezg_lines_smooth, aoi_border],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        ezg_rebuilt = self.run_alg('native:polygonize', {
            'INPUT': all_borders,
            'KEEP_FIELDS': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(ezg_rebuilt, context, feedback)

        ezg_clipped_clean = self.run_alg('native:clip', {
            'INPUT': ezg_rebuilt,
            'OVERLAY': aoi_fixed,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        ezg_single_final = self.run_alg('native:multiparttosingleparts', {
            'INPUT': ezg_clipped_clean,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        for _ in range(10):
            ezg_lyr2 = QgsProcessingUtils.mapLayerFromString(ezg_single_final, context)
            if not ezg_lyr2 or ezg_lyr2.featureCount() <= 1:
                break
            small_ids2 = [f.id() for f in ezg_lyr2.getFeatures() if f.geometry().area() < 1000.0]
            if not small_ids2:
                break
            ezg_lyr2.selectByIds(small_ids2)
            ezg_single_final = self.run_alg('qgis:eliminateselectedpolygons', {
                'INPUT': ezg_lyr2,
                'MODE': 2,
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

        ezg_sorted = self.run_alg('native:orderbyexpression', {
            'INPUT': ezg_single_final,
            'EXPRESSION': 'y(centroid($geometry))',
            'ASCENDING': False,
            'NULLS_FIRST': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        ezg_named = self.run_alg('native:fieldcalculator', {
            'INPUT': ezg_sorted,
            'FIELD_NAME': 'Bringungs_EZG',
            'FIELD_TYPE': 2,
            'FIELD_LENGTH': 30,
            'FORMULA': "'Weg_EZG_' || lpad(to_string($id), 2, '0')",
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        ezg_area = self.run_alg('native:fieldcalculator', {
            'INPUT': ezg_named,
            'FIELD_NAME': 'flaeche_ha',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 4,
            'FORMULA': 'round(area($geometry) / 10000.0, 4)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        # Wegename (Bringungsname) und Kategorie (Bringungskategorie) über das Basin-Raster zuordnen
        ezg_pts = self.run_alg('native:pointonsurface', {
            'INPUT': ezg_area,
            'ALL_PARTS': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        ezg_sampled = self.run_alg('native:rastersampling', {
            'INPUT': ezg_pts,
            'RASTERCOPY': basin_raw_path,
            'COLUMN_PREFIX': 'w_',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        ezg_with_wegid = self.run_alg('native:joinattributestable', {
            'INPUT': ezg_area,
            'FIELD': 'Bringungs_EZG',
            'INPUT_2': ezg_sampled,
            'FIELD_2': 'Bringungs_EZG',
            'FIELDS_TO_COPY': ['w_1'],
            'METHOD': 1,
            'DISCARD_NONMATCHING': False,
            'PREFIX': '',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        if roads_attr_layer:
            ezg_with_road_attrs = self.run_alg('native:joinattributestable', {
                'INPUT': ezg_with_wegid,
                'FIELD': 'w_1',
                'INPUT_2': roads_attr_layer,
                'FIELD_2': 'weg_id',
                'FIELDS_TO_COPY': ['Bringungsname', 'Bringungskategorie'],
                'METHOD': 1,
                'DISCARD_NONMATCHING': False,
                'PREFIX': '',
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)
        else:
            ezg_tmp_name = self.run_alg('native:fieldcalculator', {
                'INPUT': ezg_with_wegid,
                'FIELD_NAME': 'Bringungsname',
                'FIELD_TYPE': 2,
                'FIELD_LENGTH': 100,
                'FORMULA': 'NULL',
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)
            ezg_with_road_attrs = self.run_alg('native:fieldcalculator', {
                'INPUT': ezg_tmp_name,
                'FIELD_NAME': 'Bringungskategorie',
                'FIELD_TYPE': 2,
                'FIELD_LENGTH': 80,
                'FORMULA': 'NULL',
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

        self.run_alg('native:retainfields', {
            'INPUT': ezg_with_road_attrs,
            'FIELDS': ['Bringungs_EZG', 'Bringungsname', 'Bringungskategorie', 'flaeche_ha'],
            'OUTPUT': ezg_out_path
        }, context, feedback)

        for tmp_f in (basin_raw_path, roads_gpkg_tmp):
            if tmp_f and os.path.exists(tmp_f):
                try:
                    os.remove(tmp_f)
                except OSError:
                    pass

        # ---------------------------------------------------------------------
        # 5.4 Hangneigung berechnen & 5 Betriebsklassen pro Grundstück (GST) erstellen
        # ---------------------------------------------------------------------
        feedback.pushInfo('4. Berechne Hangneigung in Prozent...')
        self.run_alg('gdal:slope', {
            'INPUT': dgm_clip_path,
            'BAND': 1,
            'SCALE': 1.0,
            'AS_PERCENT': True,
            'COMPUTE_EDGES': True,
            'OUTPUT': slope_raster_path
        }, context, feedback)

        feedback.pushInfo('5. Erstelle die 5 Hangneigungs-Betriebsklassen pro Grundstück (GST)...')
        slope_reclass = self.run_alg('native:reclassifybytable', {
            'INPUT_RASTER': slope_raster_path,
            'RASTER_BAND': 1,
            'TABLE': [
                -1, g1, 1,
                g1, g2, 2,
                g2, g3, 3,
                g3, g4, 4,
                g4, 99999, 5
            ],
            'NO_DATA': -9999,
            'RANGE_BOUNDARIES': 0,
            'NODATA_FOR_MISSING': True,
            'DATA_TYPE': 1,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        slope_sieved = self.run_alg('gdal:sieve', {
            'INPUT': slope_reclass,
            'THRESHOLD': min_pixels,
            'EIGHT_CONNECTEDNESS': True,
            'NO_MASK': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        slope_poly = self.run_alg('gdal:polygonize', {
            'INPUT': slope_sieved,
            'BAND': 1,
            'FIELD': 'klasse',
            'EIGHT_CONNECTEDNESS': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        slope_dissolved = self.run_alg('native:dissolve', {
            'INPUT': slope_poly,
            'FIELD': ['klasse'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        slope_smoothed = self.run_alg('native:smoothgeometry', {
            'INPUT': slope_dissolved,
            'ITERATIONS': 2,
            'OFFSET': 0.25,
            'MAX_ANGLE': 180.0,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        slope_fixed = self.run_alg('native:fixgeometries', {
            'INPUT': slope_smoothed,
            'METHOD': 1,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(slope_fixed, context, feedback)

        # Ausschließlich nach Grundstück (GST) und den 5 Betriebsklassen zusammenfassen
        slope_by_gst = self.run_alg('native:intersection', {
            'INPUT': slope_fixed,
            'OVERLAY': aoi_with_gst,
            'INPUT_FIELDS': ['klasse'],
            'OVERLAY_FIELDS': ['GST'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        slope_grouped = self.run_alg('native:dissolve', {
            'INPUT': slope_by_gst,
            'FIELD': ['GST', 'klasse'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        slope_sorted = self.run_alg('native:orderbyexpression', {
            'INPUT': slope_grouped,
            'EXPRESSION': '"GST" || \'_\' || to_string("klasse")',
            'ASCENDING': True,
            'NULLS_FIRST': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        label_1 = f'Klasse 1: Schleppergelände (0-{int(g1)}%)'
        label_2 = f'Klasse 2: Übergangsgelände ({int(g1)}-{int(g2)}%)'
        label_3 = f'Klasse 3: Seilgelände ({int(g2)}-{int(g3)}%)'
        label_4 = f'Klasse 4: Extremes Gelände ({int(g3)}-{int(g4)}%)'
        label_5 = f'Klasse 5: Felsband (>{int(g4)}%)'

        formula = (
            f"CASE "
            f"WHEN \"klasse\" = 1 THEN '{label_1}' "
            f"WHEN \"klasse\" = 2 THEN '{label_2}' "
            f"WHEN \"klasse\" = 3 THEN '{label_3}' "
            f"WHEN \"klasse\" = 4 THEN '{label_4}' "
            f"ELSE '{label_5}' "
            f"END"
        )

        step_label = self.run_alg('native:fieldcalculator', {
            'INPUT': slope_sorted,
            'FIELD_NAME': 'betriebsklasse',
            'FIELD_TYPE': 2,
            'FIELD_LENGTH': 80,
            'FORMULA': formula,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step_m2 = self.run_alg('native:fieldcalculator', {
            'INPUT': step_label,
            'FIELD_NAME': 'flaeche_m2',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 2,
            'FORMULA': 'round(area($geometry), 2)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step_ha = self.run_alg('native:fieldcalculator', {
            'INPUT': step_m2,
            'FIELD_NAME': 'flaeche_ha',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 4,
            'FORMULA': 'round(area($geometry) / 10000.0, 4)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        self.run_alg('native:retainfields', {
            'INPUT': step_ha,
            'FIELDS': ['GST', 'klasse', 'betriebsklasse', 'flaeche_m2', 'flaeche_ha'],
            'OUTPUT': vector_out_path
        }, context, feedback)

        # ---------------------------------------------------------------------
        # 5.5 Kombinierten Layer 05_EZG_Betriebsklassen (Wegenetz + Hangneigung) erstellen
        # ---------------------------------------------------------------------
        feedback.pushInfo('6. Erstelle kombinierten Layer 05_EZG_Betriebsklassen...')
        self.add_spatial_index(ezg_out_path, context, feedback)
        self.add_spatial_index(vector_out_path, context, feedback)

        kombi_intersect = self.run_alg('native:intersection', {
            'INPUT': vector_out_path,
            'OVERLAY': ezg_out_path,
            'INPUT_FIELDS': ['GST', 'klasse', 'betriebsklasse'],
            'OVERLAY_FIELDS': ['Bringungs_EZG', 'Bringungsname', 'Bringungskategorie'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        kombi_diss = self.run_alg('native:dissolve', {
            'INPUT': kombi_intersect,
            'FIELD': [
                'GST',
                'Bringungs_EZG',
                'Bringungsname',
                'Bringungskategorie',
                'klasse',
                'betriebsklasse'
            ],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        kombi_sorted = self.run_alg('native:orderbyexpression', {
            'INPUT': kombi_diss,
            'EXPRESSION': '"GST" || \'_\' || "Bringungs_EZG" || \'_\' || to_string("klasse")',
            'ASCENDING': True,
            'NULLS_FIRST': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        kombi_m2 = self.run_alg('native:fieldcalculator', {
            'INPUT': kombi_sorted,
            'FIELD_NAME': 'flaeche_m2',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 2,
            'FORMULA': 'round(area($geometry), 2)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        kombi_ha = self.run_alg('native:fieldcalculator', {
            'INPUT': kombi_m2,
            'FIELD_NAME': 'flaeche_ha',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 4,
            'FORMULA': 'round(area($geometry) / 10000.0, 4)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        self.run_alg('native:retainfields', {
            'INPUT': kombi_ha,
            'FIELDS': [
                'GST',
                'Bringungs_EZG',
                'Bringungsname',
                'Bringungskategorie',
                'klasse',
                'betriebsklasse',
                'flaeche_m2',
                'flaeche_ha'
            ],
            'OUTPUT': kombi_out_path
        }, context, feedback)

        # ---------------------------------------------------------------------
        # 5.6 Vektor-Ergebnis-Layer ins QGIS-Projekt laden & einfärben
        # ---------------------------------------------------------------------
        kombi_layer = QgsVectorLayer(kombi_out_path, '05_EZG_Betriebsklassen', 'ogr')
        kombi_layer.setRenderer(self.build_klasse_renderer(label_1, label_2, label_3, label_4, label_5))

        vec_layer = QgsVectorLayer(vector_out_path, '04_EZG_Hangneigung', 'ogr')
        vec_layer.setRenderer(self.build_klasse_renderer(label_1, label_2, label_3, label_4, label_5))

        ezg_layer = QgsVectorLayer(ezg_out_path, '03_EZG_Wegenetz', 'ogr')
        ezg_layer.setDisplayExpression(
            "COALESCE(\"Bringungs_EZG\", '') || "
            "CASE WHEN \"Bringungsname\" IS NOT NULL AND \"Bringungsname\" != '' "
            "THEN ' (' || \"Bringungsname\" || ')' ELSE '' END"
        )
        self.apply_ezg_style(ezg_layer)

        QgsProject.instance().addMapLayer(kombi_layer)
        QgsProject.instance().addMapLayer(vec_layer)
        QgsProject.instance().addMapLayer(ezg_layer)

        return {self.OUTPUT_FOLDER: out_folder}

    # =========================================================================
    # 6. KARTENDARSTELLUNG / STYLING
    # =========================================================================
    def create_category(self, val, label, color_hex):
        symbol = QgsSymbol.defaultSymbol(QgsWkbTypes.GeometryType.PolygonGeometry)
        symbol.setColor(QColor(color_hex))
        symbol.setOpacity(0.65)
        return QgsRendererCategory(val, symbol, label)

    def apply_ezg_style(self, layer):
        """Färbt die Bringungs-Einzugsgebiete der Wege mit kräftigen Umrandungen ein."""
        palette = [
            '#1f78b4', '#33a02c', '#e31a1c', '#ff7f00', '#6a3d9a',
            '#b15928', '#a6cee3', '#b2df8a', '#fb9a99', '#fdbf6f', '#cab2d6'
        ]
        categories = list()
        idx = layer.fields().indexOf('Bringungs_EZG')
        if idx != -1:
            unique_vals = sorted(list(layer.uniqueValues(idx)))
            for i, val in enumerate(unique_vals):
                symbol = QgsSymbol.defaultSymbol(QgsWkbTypes.GeometryType.PolygonGeometry)
                symbol.setColor(QColor(palette[i % len(palette)]))
                symbol.setOpacity(0.35)
                sym_lyr = symbol.symbolLayer(0)
                if sym_lyr:
                    sym_lyr.setStrokeColor(QColor('#222222'))
                    sym_lyr.setStrokeWidth(0.45)
                categories.append(QgsRendererCategory(val, symbol, str(val)))

        renderer = QgsCategorizedSymbolRenderer('Bringungs_EZG', categories)
        layer.setRenderer(renderer)

    def build_klasse_renderer(self, label_1, label_2, label_3, label_4, label_5):
        categories = [
            self.create_category(1, label_1, '#2b83ba'),
            self.create_category(2, label_2, '#abdda4'),
            self.create_category(3, label_3, '#fdae61'),
            self.create_category(4, label_4, '#d7191c'),
            self.create_category(5, label_5, '#542788')
        ]
        return QgsCategorizedSymbolRenderer('klasse', categories)

