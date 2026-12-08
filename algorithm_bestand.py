import os
import time
import numpy as np
from scipy.ndimage import maximum_filter
from osgeo import gdal
from qgis.PyQt.QtCore import QCoreApplication, QVariant
from qgis.PyQt.QtGui import QColor, QIcon
from qgis.core import (
    QgsProcessing,
    QgsProcessingAlgorithm,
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

    WALDTYP = 'WALDTYP'
    HOEHENSTUFE = 'HOEHENSTUFE'
    WUECHSIGKEIT = 'WUECHSIGKEIT'
    USE_CROWN_BHD = 'USE_CROWN_BHD'
    ERNTEVERLUST_PCT = 'ERNTEVERLUST_PCT'

    MIN_BESTAND_M2 = 'MIN_BESTAND_M2'
    PLENTER_RADIUS = 'PLENTER_RADIUS'
    PLENTER_MIN_CLASSES = 'PLENTER_MIN_CLASSES'

    OUTPUT_FOLDER = 'OUTPUT_FOLDER'

    WALDTYP_LISTE = ['Nadelwald', 'Laubwald', 'Mischwald']
    HOEHENSTUFE_LISTE = ['Flachland / Tallage', 'Gebirge / Hochlage']
    WUECHSIGKEIT_LISTE = ['Gut (wüchsig)', 'Mittel (standard)', 'Schlecht (geringwüchsig)']

    # =========================================================================
    # 2. METADATEN & UI-BESCHREIBUNG
    # =========================================================================
    def tr(self, string):
        return QCoreApplication.translate('Processing', string)

    def createInstance(self):
        return ForstTreeTopsVoronoi()

    def name(self):
        return 'forsttreetopsvoronoi'

    def displayName(self):
        return self.tr('Bestand: Stammzahl, Baumkrone und Bestandesklasse')

    def icon(self):
        icon_path = os.path.join(os.path.dirname(__file__), 'bestand.png')
        return QIcon(icon_path)

    def group(self):
        return ''

    def groupId(self):
        return ''

    def shortHelpString(self):
        return self.tr(
            'Erkennt Baumwipfel (Tree Tops) über ein gleitendes Suchfenster, '
            'berechnet Voronoi-Kronenflächen, BHD (inkl. Kronenflächen-Allometrie), '
            'VFM/EFM (nach Pollanschütz ÖWI) und scheidet Bestandesklassen aus.'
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
            self.INPUT_NDOM,
            self.tr('3. Normalhöhen-Raster (nDOM)')
        ))

        self.addParameter(QgsProcessingParameterFolderDestination(
            self.OUTPUT_FOLDER,
            self.tr('4. Zielordner für Ergebnisse')
        ))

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

    def get_safe_gpkg_path(self, folder, base_name):
        """Erzeugt einen eindeutigen GeoPackage-Dateipfad (falls Datei gesperrt ist, mit Zeitstempel)."""
        path = os.path.join(folder, f'{base_name}.gpkg')
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                stamp = time.strftime('%H%M%S')
                path = os.path.join(folder, f'{base_name}_{stamp}.gpkg')
        return path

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
        out_folder = self.parameterAsString(parameters, self.OUTPUT_FOLDER, context)
        os.makedirs(out_folder, exist_ok=True)

        if snap_dist_m > (win_size_m / 2.0):
            snap_dist_m = win_size_m / 2.0
            feedback.pushInfo(f'Hinweis: Snap Distance wurde automatisch auf {snap_dist_m:.2f} m begrenzt.')

        treetops_path = self.get_safe_gpkg_path(out_folder, '01_Tree_Tops_Punkte')
        voronoi_path = self.get_safe_gpkg_path(out_folder, '02_Voronoi_Kronenflaechen')
        bestandes_path = self.get_safe_gpkg_path(out_folder, '03_Bestandesklassen')
        target_crs = ndom_layer.crs()

        # ---------------------------------------------------------------------
        # 5.2 AOI reparieren & nDOM-Ausschnitt zuschneiden
        # ---------------------------------------------------------------------
        feedback.pushInfo('0. Schneide nDOM-Ausschnitt exakt auf AOI zu (Schnellmodus)...')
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

        ndom_subset = self.run_alg('native:rastercalc', {
            'EXPRESSION': f'"{ndom_layer.name()}@1"',
            'LAYERS': [ndom_layer],
            'EXTENT': aoi_buffered,
            'CELLSIZE': ndom_layer.rasterUnitsPerPixelX(),
            'CRS': target_crs,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        feedback.pushInfo('1. Maskiere nDOM auf AOI-Grenze...')
        ndom_clipped = self.run_alg('gdal:cliprasterbymasklayer', {
            'INPUT': ndom_subset,
            'MASK': aoi_buffered,
            'SOURCE_CRS': target_crs,
            'TARGET_CRS': target_crs,
            'CROP_TO_CUTLINE': True,
            'KEEP_RESOLUTION': True,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        # ---------------------------------------------------------------------
        # 5.3 Baumwipfel über gleitendes Suchfenster (Sliding Window) erkennen
        # ---------------------------------------------------------------------
        feedback.pushInfo(f'2. Berechne lokale Maxima (Sliding Window: {win_size_m} m, Snap: {snap_dist_m} m)...')
        ds = gdal.Open(ndom_clipped)
        band = ds.GetRasterBand(1)
        nodata = band.GetNoDataValue()
        arr = band.ReadAsArray().astype(np.float32)
        gt = ds.GetGeoTransform()
        ds = None

        pixel_size = abs(gt[1])
        win_px = max(3, int(round(win_size_m / pixel_size)))
        if win_px % 2 == 0:
            win_px += 1

        radius_px = win_px // 2
        y_idx, x_idx = np.ogrid[-radius_px:radius_px + 1, -radius_px:radius_px + 1]
        circle_mask = (x_idx**2 + y_idx**2) <= (radius_px**2)

        valid_mask = np.ones(arr.shape, dtype=bool)
        if nodata is not None:
            valid_mask &= ~np.isclose(arr, nodata)
        valid_mask &= ~np.isnan(arr)

        arr_clean = np.where(valid_mask, arr, -9999.0)
        local_max = maximum_filter(arr_clean, footprint=circle_mask, mode='constant', cval=-9999.0)

        is_peak = (arr_clean == local_max) & (arr_clean >= min_height) & valid_mask
        rows, cols = np.where(is_peak)

        raw_pts_layer = QgsVectorLayer(f'Point?crs={target_crs.authid()}', 'raw_peaks', 'memory')
        prov = raw_pts_layer.dataProvider()
        prov.addAttributes([QgsField('hoehe_m', QVariant.Double)])
        raw_pts_layer.updateFields()

        feats = list()
        for r, c in zip(rows, cols):
            x = gt[0] + (c + 0.5) * gt[1] + (r + 0.5) * gt[2]
            y = gt[3] + (c + 0.5) * gt[4] + (r + 0.5) * gt[5]
            h_val = round(float(arr_clean[r, c]), 2)
            feat = QgsFeature()
            feat.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(x, y)))
            feat.setAttributes([h_val])
            feats.append(feat)

        prov.addFeatures(feats)
        raw_pts_layer.updateExtents()

        # ---------------------------------------------------------------------
        # 5.4 Doppelwipfel verschmelzen (DBSCAN Snap) & Voronoi-Kronenflächen berechnen
        # ---------------------------------------------------------------------
        feedback.pushInfo(f'3. Verschmelze nahe Punkte innerhalb {snap_dist_m} m...')
        clustered = self.run_alg('native:dbscanclustering', {
            'INPUT': raw_pts_layer,
            'MIN_SIZE': 1,
            'EPS': snap_dist_m,
            'DBSCAN*': False,
            'FIELD_NAME': 'CLUSTER_ID',
            'SIZE_FIELD_NAME': 'CLUSTER_SIZE',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        dissolved_pts = self.run_alg('native:dissolve', {
            'INPUT': clustered,
            'FIELD': ['CLUSTER_ID'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        snapped_pts = self.run_alg('native:centroids', {
            'INPUT': dissolved_pts,
            'ALL_PARTS': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        sampled_pts = self.run_alg('native:rastersampling', {
            'INPUT': snapped_pts,
            'RASTERCOPY': ndom_clipped,
            'COLUMN_PREFIX': 'ndom_',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        tops_with_id = self.run_alg('native:fieldcalculator', {
            'INPUT': sampled_pts,
            'FIELD_NAME': 'baum_id',
            'FIELD_TYPE': 1,
            'FIELD_LENGTH': 10,
            'FORMULA': '$id',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        tops_clean = self.run_alg('native:fieldcalculator', {
            'INPUT': tops_with_id,
            'FIELD_NAME': 'Baumhoehe',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 8,
            'FIELD_PRECISION': 1,
            'FORMULA': 'round(coalesce("ndom_1", "hoehe_m") * 2.0, 0) / 2.0',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(tops_clean, context, feedback)

        feedback.pushInfo('4. Berechne Voronoi-Polygone für die Kronenabgrenzung...')
        voronoi_raw = self.run_alg('native:voronoipolygons', {
            'INPUT': tops_clean,
            'BUFFER': 10.0,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(voronoi_raw, context, feedback)

        max_crown_buf = self.run_alg('native:buffer', {
            'INPUT': tops_clean,
            'DISTANCE': max_radius,
            'SEGMENTS': 8,
            'END_CAP_STYLE': 0,
            'JOIN_STYLE': 0,
            'MITER_LIMIT': 2.0,
            'DISSOLVE': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(max_crown_buf, context, feedback)

        voronoi_limited = self.run_alg('native:clip', {
            'INPUT': voronoi_raw,
            'OVERLAY': max_crown_buf,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(voronoi_limited, context, feedback)

        voronoi_aoi = self.run_alg('native:clip', {
            'INPUT': voronoi_limited,
            'OVERLAY': aoi_fixed,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        voronoi_with_area = self.run_alg('native:fieldcalculator', {
            'INPUT': voronoi_aoi,
            'FIELD_NAME': 'kronen_m2',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 10,
            'FIELD_PRECISION': 2,
            'FORMULA': 'round(area($geometry), 2)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(voronoi_with_area, context, feedback)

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
            'FIELDS_TO_COPY': ['kronen_m2'],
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

        tops_final_fields = self.run_alg('native:deletecolumn', {
            'INPUT': tops_with_efm,
            'COLUMN': ['hoehe_m', 'CLUSTER_ID', 'CLUSTER_SIZE', 'ndom_1'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(tops_final_fields, context, feedback)

        tops_with_gst = self.run_alg('native:intersection', {
            'INPUT': tops_final_fields,
            'OVERLAY': aoi_with_gst,
            'INPUT_FIELDS': ['baum_id', 'Baumhoehe', 'kronen_m2', 'BHD', 'VFM', 'EFM'],
            'OVERLAY_FIELDS': ['GST'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        self.run_alg('native:retainfields', {
            'INPUT': tops_with_gst,
            'FIELDS': ['GST', 'baum_id', 'Baumhoehe', 'kronen_m2', 'BHD', 'VFM', 'EFM'],
            'OUTPUT': treetops_path
        }, context, feedback)

        voronoi_enriched = self.run_alg('native:joinattributestable', {
            'INPUT': voronoi_with_area,
            'FIELD': 'baum_id',
            'INPUT_2': tops_with_gst,
            'FIELD_2': 'baum_id',
            'FIELDS_TO_COPY': ['GST', 'BHD', 'VFM', 'EFM'],
            'METHOD': 1,
            'DISCARD_NONMATCHING': False,
            'PREFIX': '',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        self.run_alg('native:retainfields', {
            'INPUT': voronoi_enriched,
            'FIELDS': ['GST', 'baum_id', 'Baumhoehe', 'kronen_m2', 'BHD', 'VFM', 'EFM'],
            'OUTPUT': voronoi_path
        }, context, feedback)

        # ---------------------------------------------------------------------
        # 5.6 Bestandesklassen ableiten & mit Grundstücken verschneiden
        # ---------------------------------------------------------------------
        feedback.pushInfo('6. Leite 03_Bestandesklassen aus den Voronoi-Flächen ab...')
        vor_klasse = self.run_alg('native:fieldcalculator', {
            'INPUT': voronoi_aoi,
            'FIELD_NAME': 'klasse',
            'FIELD_TYPE': 1,
            'FIELD_LENGTH': 5,
            'FORMULA': (
                'CASE '
                'WHEN "Baumhoehe" <= 2.0 THEN 2 '
                'WHEN "Baumhoehe" <= 10.0 THEN 3 '
                'WHEN "Baumhoehe" <= 20.0 THEN 4 '
                'WHEN "Baumhoehe" <= 30.0 THEN 5 '
                'ELSE 6 '
                'END'
            ),
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        vor_base = self.run_alg('native:retainfields', {
            'INPUT': vor_klasse,
            'FIELDS': ['klasse'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(vor_base, context, feedback)

        # Unbestockte Zwischenräume (Blößen) als Klasse 1 ergänzen
        aoi_union = self.run_alg('native:dissolve', {
            'INPUT': aoi_fixed,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(aoi_union, context, feedback)

        bloesse_diff = self.run_alg('native:difference', {
            'INPUT': aoi_union,
            'OVERLAY': vor_base,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        bloesse_single = self.run_alg('native:multiparttosingleparts', {
            'INPUT': bloesse_diff,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        bloesse_cls = self.run_alg('native:fieldcalculator', {
            'INPUT': bloesse_single,
            'FIELD_NAME': 'klasse',
            'FIELD_TYPE': 1,
            'FIELD_LENGTH': 5,
            'FORMULA': '1',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        bloesse_base = self.run_alg('native:retainfields', {
            'INPUT': bloesse_cls,
            'FIELDS': ['klasse'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(bloesse_base, context, feedback)

        mosaic_vec = self.run_alg('native:mergevectorlayers', {
            'LAYERS': [vor_base, bloesse_base],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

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

        # Alle Kleinstflächen und Blößen-Schnipsel unter min_bestand_m2 verschmelzen
        if min_bestand_m2 > 0:
            feedback.pushInfo(f'   -> Verschmelze alle Kleinstflächen und Blößen-Schnipsel unter {min_bestand_m2} m²...')
            for _ in range(25):
                mem_lyr = QgsProcessingUtils.mapLayerFromString(current_vec, context)
                if not mem_lyr or mem_lyr.featureCount() <= 1:
                    break

                small_ids = [
                    f.id() for f in mem_lyr.getFeatures()
                    if f.geometry().area() < min_bestand_m2
                ]
                if not small_ids:
                    break

                mem_lyr.selectByIds(small_ids)
                elim = self.run_alg('qgis:eliminateselectedpolygons', {
                    'INPUT': mem_lyr,
                    'MODE': 2,
                    'OUTPUT': 'TEMPORARY_OUTPUT'
                }, context, feedback)

                diss = self.run_alg('native:dissolve', {
                    'INPUT': elim,
                    'FIELD': ['klasse'],
                    'OUTPUT': 'TEMPORARY_OUTPUT'
                }, context, feedback)

                current_vec = self.run_alg('native:multiparttosingleparts', {
                    'INPUT': diss,
                    'OUTPUT': 'TEMPORARY_OUTPUT'
                }, context, feedback)

        # Konturen glätten & mit Grundstücken (GST) verschneiden
        feedback.pushInfo('   -> Verschneide Bestandesklassen mit einzelnen Grundstücken (GST)...')
        wuchs_smooth = self.run_alg('native:smoothgeometry', {
            'INPUT': current_vec,
            'ITERATIONS': 1,
            'OFFSET': 0.20,
            'MAX_ANGLE': 180.0,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        wuchs_fixed = self.run_alg('native:fixgeometries', {
            'INPUT': wuchs_smooth,
            'METHOD': 1,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(wuchs_fixed, context, feedback)

        wuchs_intersect = self.run_alg('native:intersection', {
            'INPUT': wuchs_fixed,
            'OVERLAY': aoi_with_gst,
            'INPUT_FIELDS': ['klasse'],
            'OVERLAY_FIELDS': ['GST'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        wuchs_grouped = self.run_alg('native:dissolve', {
            'INPUT': wuchs_intersect,
            'FIELD': ['GST', 'klasse'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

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
        wuchs_stats = self.run_alg('native:joinbylocationsummary', {
            'INPUT': wuchs_sorted,
            'PREDICATE': list((0,)),
            'JOIN': tops_final_fields,
            'JOIN_FIELDS': ['VFM', 'EFM', 'Baumhoehe'],
            'SUMMARIES': list((0, 5, 6)),  # 0=count, 5=sum, 6=mean
            'DISCARD_NONMATCHING': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step1 = self.run_alg('native:fieldcalculator', {
            'INPUT': wuchs_stats,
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
            'FORMULA': 'round(coalesce("Baumhoehe_mean", 0) * 2.0, 0) / 2.0',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step5 = self.run_alg('native:fieldcalculator', {
            'INPUT': step4,
            'FIELD_NAME': 'VFM_gesamt',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 2,
            'FORMULA': 'round(coalesce("VFM_sum", 0), 2)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step6 = self.run_alg('native:fieldcalculator', {
            'INPUT': step5,
            'FIELD_NAME': 'VFM_pro_ha',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 1,
            'FORMULA': 'CASE WHEN area($geometry) > 0 THEN round(coalesce("VFM_sum", 0) / (area($geometry) / 10000.0), 1) ELSE 0 END',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step7 = self.run_alg('native:fieldcalculator', {
            'INPUT': step6,
            'FIELD_NAME': 'EFM_gesamt',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 2,
            'FORMULA': 'round(coalesce("EFM_sum", 0), 2)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        step8 = self.run_alg('native:fieldcalculator', {
            'INPUT': step7,
            'FIELD_NAME': 'EFM_pro_ha',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 1,
            'FORMULA': 'CASE WHEN area($geometry) > 0 THEN round(coalesce("EFM_sum", 0) / (area($geometry) / 10000.0), 1) ELSE 0 END',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        self.run_alg('native:retainfields', {
            'INPUT': step8,
            'FIELDS': [
                'GST',
                'Bestandesklasse',
                'Flaeche_ha',
                'Stammzahl',
                'mittlere_Bestandeshoehe',
                'VFM_gesamt',
                'VFM_pro_ha',
                'EFM_gesamt',
                'EFM_pro_ha'
            ],
            'OUTPUT': bestandes_path
        }, context, feedback)

        # ---------------------------------------------------------------------
        # 5.8 Ergebnis-Layer ins QGIS-Projekt laden & einfärben
        # ---------------------------------------------------------------------
        bestandes_layer = QgsVectorLayer(bestandes_path, '03_Bestandesklassen', 'ogr')
        self.apply_wuchsklassen_style(bestandes_layer)

        voronoi_layer = QgsVectorLayer(voronoi_path, '02_Voronoi_Kronenflaechen', 'ogr')
        self.apply_height_style(voronoi_layer, is_point=False)

        tops_layer = QgsVectorLayer(treetops_path, '01_Tree_Tops_Punkte', 'ogr')
        tops_layer.setDisplayExpression(
            "'H:' || COALESCE(\"Baumhoehe\", '<NULL>') || 'm; Krone:' || "
            "COALESCE(\"kronen_m2\", '<NULL>') || 'm²; BHD:' || "
            "COALESCE(\"BHD\", '<NULL>') || 'cm; VFM:' || "
            "COALESCE(\"VFM\", '<NULL>') || 'm³; EFM:' || "
            "COALESCE(\"EFM\", '<NULL>') || 'm³'"
        )
        self.apply_height_style(tops_layer, is_point=True)

        QgsProject.instance().addMapLayer(bestandes_layer)
        QgsProject.instance().addMapLayer(voronoi_layer)
        QgsProject.instance().addMapLayer(tops_layer)

        return {self.OUTPUT_FOLDER: out_folder}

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
        for label, color_hex in stufen:
            symbol = QgsSymbol.defaultSymbol(QgsWkbTypes.GeometryType.PolygonGeometry)
            symbol.setColor(QColor(color_hex))
            symbol.setOpacity(0.70)
            categories.append(QgsRendererCategory(label, symbol, label))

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
            if val is not None and float(val) > 1.0:
                max_bhd = float(val)

        bhd_size_expr = f'scale_linear(clamp(1, "BHD", {max_bhd}), 1, {max_bhd}, 0.1, 2.0)'

        ranges = list()
        geom_type = QgsWkbTypes.GeometryType.PointGeometry if is_point else QgsWkbTypes.GeometryType.PolygonGeometry

        for low, high, label, color_hex in classes:
            symbol = QgsSymbol.defaultSymbol(geom_type)
            symbol.setColor(QColor(color_hex))

            if is_point:
                sym_layer = symbol.symbolLayer(0)
                if sym_layer:
                    sym_layer.setStrokeWidth(0.1)
                symbol.setDataDefinedSize(QgsProperty.fromExpression(bhd_size_expr))
            else:
                symbol.setOpacity(0.50)

            ranges.append(QgsRendererRange(low, high, symbol, label))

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