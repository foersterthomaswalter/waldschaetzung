import os
import time
from collections import Counter
from qgis.PyQt.QtCore import QCoreApplication, QVariant
from qgis.PyQt.QtGui import QColor, QIcon
from qgis.core import (
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingParameterDefinition,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterField,
    QgsProcessingParameterNumber,
    QgsProcessingParameterFolderDestination,
    QgsProcessingUtils,
    QgsVectorLayer,
    QgsField,
    QgsProject,
    QgsSymbol,
    QgsRendererCategory,
    QgsCategorizedSymbolRenderer,
    QgsWkbTypes,
    QgsPalLayerSettings,
    QgsTextFormat,
    QgsTextBufferSettings,
    QgsVectorLayerSimpleLabeling
)
import processing

class ForstUnterabteilungAnalyse(QgsProcessingAlgorithm):
    # =========================================================================
    # 1. PARAMETER-KONSTANTEN
    # =========================================================================
    INPUT_GST = 'INPUT_GST'
    GST_FIELD = 'GST_FIELD'
    INPUT_BESTAND = 'INPUT_BESTAND'
    INPUT_BRINGUNG = 'INPUT_BRINGUNG'
    INPUT_TREETOPS = 'INPUT_TREETOPS'
    MIN_UA_M2 = 'MIN_UA_M2'
    SIMPLIFY_TOLERANCE = 'SIMPLIFY_TOLERANCE'
    OUTPUT_FOLDER = 'OUTPUT_FOLDER'

    # =========================================================================
    # 2. METADATEN & UI-BESCHREIBUNG
    # =========================================================================
    def tr(self, string):
        return QCoreApplication.translate('Processing', string)

    def createInstance(self):
        return ForstUnterabteilungAnalyse()

    def name(self):
        return 'forstunterabteilunganalyse'

    def displayName(self):
        return self.tr('Unterabteilung: Forstliche Einheiten & Operat')

    def group(self):
        return ''

    def groupId(self):
        return ''

    def icon(self):
        icon_path = os.path.join(os.path.dirname(__file__), 'unterabteilung.png')
        return QIcon(icon_path)

    def shortHelpString(self):
        return self.tr(
            'Behält die Bestandesklassen (03_Bestandesklassen) als Hauptabteilungen (1, 2, 3, ...) '
            'unverändert bei, unterteilt diese nach Bringung (Wege & Hangneigung) in '
            'Unterabteilungen (1a, 1b, 1c, ...) und vereinfacht die Grenzlinien topologisch.'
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
            self.INPUT_GST,
            self.tr('1. Grundstücks- / Eigentümer-Layer (AOI)'),
            [QgsProcessing.SourceType.TypeVectorPolygon]
        ))

        self.addParameter(QgsProcessingParameterField(
            self.GST_FIELD,
            self.tr('2. Feld für Grundstücksnummer/Bezeichnung'),
            parentLayerParameterName=self.INPUT_GST,
            type=QgsProcessingParameterField.DataType.Any,
            optional=True
        ))

        self.addParameter(QgsProcessingParameterFeatureSource(
            self.INPUT_BESTAND,
            self.tr('3. Bestandesklassen-Layer (03_Bestandesklassen)'),
            [QgsProcessing.SourceType.TypeVectorPolygon]
        ))

        self.addParameter(QgsProcessingParameterFeatureSource(
            self.INPUT_BRINGUNG,
            self.tr('4. Bringungs-Layer (05_EZG_Betriebsklassen oder 04_EZG_Hangneigung)'),
            [QgsProcessing.SourceType.TypeVectorPolygon]
        ))

        self.addParameter(QgsProcessingParameterFeatureSource(
            self.INPUT_TREETOPS,
            self.tr('5. Einzelbaum-Layer (01_Tree_Tops_Punkte)'),
            [QgsProcessing.SourceType.TypeVectorPoint]
        ))

        self.addParameter(QgsProcessingParameterFolderDestination(
            self.OUTPUT_FOLDER,
            self.tr('6. Zielordner für Ergebnisse')
        ))

        # --- 3.2 Erweiterte Parameter: Mindestgröße & Grenz-Vereinfachung ---
        self.add_advanced_param(QgsProcessingParameterNumber(
            self.MIN_UA_M2,
            self.tr('── [Unterabteilung] Mindestfläche je Teilfläche (1a, 1b...) in m²'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=1500.0,
            minValue=0.0
        ), decimals=0)

        self.add_advanced_param(QgsProcessingParameterNumber(
            self.SIMPLIFY_TOLERANCE,
            self.tr('── [Unterabteilung] Grenz-Vereinfachung / Glättungsfaktor in Metern (0 = aus)'),
            type=QgsProcessingParameterNumber.Type.Double,
            defaultValue=1.5,
            minValue=0.0,
            maxValue=25.0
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

    def index_to_letters(self, idx):
        """Wandelt 0 -> 'a', 1 -> 'b', ..., 25 -> 'z', 26 -> 'aa' um."""
        letters = ''
        n = idx
        while True:
            letters = chr(ord('a') + (n % 26)) + letters
            n = n // 26 - 1
            if n < 0:
                break
        return letters

    # =========================================================================
    # 5. HAUPTPROZESS (VERARBEITUNG)
    # =========================================================================
    def processAlgorithm(self, parameters, context, feedback):
        # ---------------------------------------------------------------------
        # 5.1 Eingabeparameter einlesen & Pfade vorbereiten
        # ---------------------------------------------------------------------
        gst_fields = self.parameterAsFields(parameters, self.GST_FIELD, context)
        gst_field = gst_fields[0] if gst_fields else ''
        min_ua_m2 = self.parameterAsDouble(parameters, self.MIN_UA_M2, context)
        simplify_tol = self.parameterAsDouble(parameters, self.SIMPLIFY_TOLERANCE, context)
        out_folder = self.parameterAsString(parameters, self.OUTPUT_FOLDER, context)
        os.makedirs(out_folder, exist_ok=True)

        ua_gpkg_path = self.get_safe_path(out_folder, '04_Forstliche_Unterabteilungen.gpkg')
        ua_csv_path = self.get_safe_path(out_folder, '04_Forstliche_Unterabteilungen_Tabelle.csv')

        gst_source = self.parameterAsSource(parameters, self.INPUT_GST, context)
        target_crs = gst_source.sourceCrs()

        # ---------------------------------------------------------------------
        # 5.2 Hauptabteilungen (1, 2, 3...) aus GST + Bestandesklassen bilden
        # ---------------------------------------------------------------------
        feedback.pushInfo('1. Bilde unveränderte Hauptabteilungen (1, 2, 3...) aus Bestandesklassen & GST...')
        avail_fields = [f.name() for f in gst_source.fields()] if gst_source else list()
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

        gst_raw = self.run_alg('native:savefeatures', {
            'INPUT': parameters[self.INPUT_GST],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        gst_fixed = self.run_alg('native:fixgeometries', {
            'INPUT': gst_raw,
            'METHOD': 1,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        gst_prep = self.run_alg('native:fieldcalculator', {
            'INPUT': gst_fixed,
            'FIELD_NAME': 'GST',
            'FIELD_TYPE': 2,
            'FIELD_LENGTH': 50,
            'FORMULA': gst_expr,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        gst_clean = self.run_alg('native:retainfields', {
            'INPUT': gst_prep,
            'FIELDS': ['GST'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(gst_clean, context, feedback)

        bestand_raw = self.run_alg('native:savefeatures', {
            'INPUT': parameters[self.INPUT_BESTAND],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        bestand_rep = self.run_alg('native:reprojectlayer', {
            'INPUT': bestand_raw,
            'TARGET_CRS': target_crs,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        bestand_fixed = self.run_alg('native:fixgeometries', {
            'INPUT': bestand_rep,
            'METHOD': 1,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        bestand_clean = self.run_alg('native:retainfields', {
            'INPUT': bestand_fixed,
            'FIELDS': ['Bestandesklasse'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(bestand_clean, context, feedback)

        # Hauptabteilungen = GST + Bestandesklasse (einzelne zusammenhängende Flächen)
        abt_int = self.run_alg('native:intersection', {
            'INPUT': gst_clean,
            'OVERLAY': bestand_clean,
            'INPUT_FIELDS': ['GST'],
            'OVERLAY_FIELDS': ['Bestandesklasse'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        abt_diss = self.run_alg('native:dissolve', {
            'INPUT': abt_int,
            'FIELD': ['GST', 'Bestandesklasse'],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        abt_single = self.run_alg('native:multiparttosingleparts', {
            'INPUT': abt_diss,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        abt_sorted = self.run_alg('native:orderbyexpression', {
            'INPUT': abt_single,
            'EXPRESSION': '"GST" || \'_\' || to_string(round(y(centroid($geometry)) * -1, 0))',
            'ASCENDING': True,
            'NULLS_FIRST': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        abteilungen_layer = self.run_alg('native:fieldcalculator', {
            'INPUT': abt_sorted,
            'FIELD_NAME': 'abt_nr',
            'FIELD_TYPE': 1,
            'FIELD_LENGTH': 10,
            'FORMULA': '$id',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(abteilungen_layer, context, feedback)

        # ---------------------------------------------------------------------
        # 5.3 Bringungs-Layer aufbereiten & Hauptabteilungen in 1a, 1b, 1c unterteilen
        # ---------------------------------------------------------------------
        feedback.pushInfo('2. Unterteile Hauptabteilungen nach Bringung (Wege & Hangneigung) in 1a, 1b, 1c...')
        bring_source = self.parameterAsSource(parameters, self.INPUT_BRINGUNG, context)
        bring_avail = [f.name() for f in bring_source.fields()] if bring_source else list()
        has_weg_ezg = 'Bringungs_EZG' in bring_avail

        bring_keep_fields = ['klasse', 'betriebsklasse']
        if has_weg_ezg:
            bring_keep_fields.extend(['Bringungs_EZG', 'Bringungsname', 'Bringungskategorie'])

        bring_raw = self.run_alg('native:savefeatures', {
            'INPUT': parameters[self.INPUT_BRINGUNG],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        bring_rep = self.run_alg('native:reprojectlayer', {
            'INPUT': bring_raw,
            'TARGET_CRS': target_crs,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        bring_fixed = self.run_alg('native:fixgeometries', {
            'INPUT': bring_rep,
            'METHOD': 1,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        bring_clean = self.run_alg('native:retainfields', {
            'INPUT': bring_fixed,
            'FIELDS': bring_keep_fields,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(bring_clean, context, feedback)

        # Verschneidung der unveränderten Hauptabteilungen mit der Bringung
        ua_int = self.run_alg('native:intersection', {
            'INPUT': abteilungen_layer,
            'OVERLAY': bring_clean,
            'INPUT_FIELDS': ['abt_nr', 'GST', 'Bestandesklasse'],
            'OVERLAY_FIELDS': bring_keep_fields,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        ua_int_poly = self.run_alg('native:extractbyexpression', {
            'INPUT': ua_int,
            'EXPRESSION': "geometry_type($geometry) = 'Polygon' AND area($geometry) > 0.01",
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        group_fields = ['abt_nr', 'GST', 'Bestandesklasse'] + bring_keep_fields
        ua_diss = self.run_alg('native:dissolve', {
            'INPUT': ua_int_poly,
            'FIELD': group_fields,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        merged_all_ua = self.run_alg('native:multiparttosingleparts', {
            'INPUT': ua_diss,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        # 1. Topologische Grenz-Vereinfachung (falls > 0)
        if simplify_tol > 0:
            feedback.pushInfo(f'   -> Vereinfache Grenzlinien topologisch (Faktor: {simplify_tol:.1f} m)...')
            ua_lines = self.run_alg('native:polygonstolines', {
                'INPUT': merged_all_ua,
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            ua_lines_diss = self.run_alg('native:dissolve', {
                'INPUT': ua_lines,
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            ua_lines_simp = self.run_alg('native:simplifygeometries', {
                'INPUT': ua_lines_diss,
                'METHOD': 0,
                'TOLERANCE': simplify_tol,
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            ua_lines_smooth = self.run_alg('native:smoothgeometry', {
                'INPUT': ua_lines_simp,
                'ITERATIONS': 2,
                'OFFSET': 0.25,
                'MAX_ANGLE': 180.0,
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            gst_border = self.run_alg('native:polygonstolines', {
                'INPUT': gst_clean,
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            all_borders = self.run_alg('native:mergevectorlayers', {
                'LAYERS': [ua_lines_smooth, gst_border],
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            rebuilt_polys = self.run_alg('native:polygonize', {
                'INPUT': all_borders,
                'KEEP_FIELDS': False,
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)
            self.add_spatial_index(rebuilt_polys, context, feedback)

            rebuilt_clip_raw = self.run_alg('native:clip', {
                'INPUT': rebuilt_polys,
                'OVERLAY': gst_clean,
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            rebuilt_clip = self.run_alg('native:extractbyexpression', {
                'INPUT': rebuilt_clip_raw,
                'EXPRESSION': "geometry_type($geometry) = 'Polygon' AND area($geometry) > 0.01",
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            rebuilt_single = self.run_alg('native:multiparttosingleparts', {
                'INPUT': rebuilt_clip,
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            rebuilt_with_id = self.run_alg('native:fieldcalculator', {
                'INPUT': rebuilt_single,
                'FIELD_NAME': 'poly_id',
                'FIELD_TYPE': 1,
                'FIELD_LENGTH': 10,
                'FORMULA': '$id',
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            rebuilt_pts = self.run_alg('native:pointonsurface', {
                'INPUT': rebuilt_with_id,
                'ALL_PARTS': False,
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)
            self.add_spatial_index(rebuilt_pts, context, feedback)
            self.add_spatial_index(merged_all_ua, context, feedback)

            rebuilt_joined = self.run_alg('native:joinattributesbylocation', {
                'INPUT': rebuilt_pts,
                'PREDICATE': list((0,)),
                'JOIN': merged_all_ua,
                'JOIN_FIELDS': group_fields,
                'METHOD': 1,
                'DISCARD_NONMATCHING': False,
                'PREFIX': '',
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            merged_all_ua = self.run_alg('native:joinattributestable', {
                'INPUT': rebuilt_with_id,
                'FIELD': 'poly_id',
                'INPUT_2': rebuilt_joined,
                'FIELD_2': 'poly_id',
                'FIELDS_TO_COPY': group_fields,
                'METHOD': 1,
                'DISCARD_NONMATCHING': False,
                'PREFIX': '',
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

        # 2. Alle Kleinstflächen (< min_ua_m2) & Löcher innerhalb jeder Abteilung restlos verschmelzen!
        feedback.pushInfo(f'   -> Bereinige alle Teilflächen unter {min_ua_m2:.0f} m² und schließe alle Löcher...')
        ua_lyr = QgsProcessingUtils.mapLayerFromString(merged_all_ua, context)
        clean_parts = list()

        if ua_lyr:
            abt_ids = sorted(list(set(f['abt_nr'] for f in ua_lyr.getFeatures() if f['abt_nr'] is not None)))
            for abt_id in abt_ids:
                abt_sub = self.run_alg('native:extractbyexpression', {
                    'INPUT': merged_all_ua,
                    'EXPRESSION': f'"abt_nr" = {abt_id}',
                    'OUTPUT': 'TEMPORARY_OUTPUT'
                }, context, feedback)

                if min_ua_m2 > 0:
                    prev_count = -1
                    for _ in range(40):
                        sub_lyr = QgsProcessingUtils.mapLayerFromString(abt_sub, context)
                        if not sub_lyr or sub_lyr.featureCount() <= 1:
                            break
                        small_ids = [f.id() for f in sub_lyr.getFeatures() if f.geometry().area() < min_ua_m2]
                        if not small_ids:
                            break

                        # Wenn MODE 1 (längste Kante) wegen Punktberührung stockt -> MODE 2 (größte Fläche)
                        elim_mode = 2 if len(small_ids) == prev_count else 1
                        prev_count = len(small_ids)

                        sub_lyr.selectByIds(small_ids)
                        elim = self.run_alg('qgis:eliminateselectedpolygons', {
                            'INPUT': sub_lyr,
                            'MODE': elim_mode,
                            'OUTPUT': 'TEMPORARY_OUTPUT'
                        }, context, feedback)
                        elim_poly = self.run_alg('native:extractbyexpression', {
                            'INPUT': elim,
                            'EXPRESSION': "geometry_type($geometry) = 'Polygon' AND area($geometry) > 0.01",
                            'OUTPUT': 'TEMPORARY_OUTPUT'
                        }, context, feedback)
                        abt_sub = self.run_alg('native:multiparttosingleparts', {
                            'INPUT': elim_poly,
                            'OUTPUT': 'TEMPORARY_OUTPUT'
                        }, context, feedback)

                abt_no_holes = self.run_alg('native:deleteholes', {
                    'INPUT': abt_sub,
                    'MIN_AREA': 0.0,
                    'OUTPUT': 'TEMPORARY_OUTPUT'
                }, context, feedback)

                abt_final_sub = self.run_alg('native:multiparttosingleparts', {
                    'INPUT': abt_no_holes,
                    'OUTPUT': 'TEMPORARY_OUTPUT'
                }, context, feedback)
                clean_parts.append(abt_final_sub)

        merged_all_ua = self.run_alg('native:mergevectorlayers', {
            'LAYERS': clean_parts,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(merged_all_ua, context, feedback)

        # 3. Eventuelle Restlöcher zwischen Abteilungen innerhalb der AOI (gst_clean) lückenlos auffüllen
        gaps_raw = self.run_alg('native:difference', {
            'INPUT': gst_clean,
            'OVERLAY': merged_all_ua,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        gaps_poly = self.run_alg('native:extractbyexpression', {
            'INPUT': gaps_raw,
            'EXPRESSION': "geometry_type($geometry) = 'Polygon' AND area($geometry) > 0.05",
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        gaps_lyr = QgsProcessingUtils.mapLayerFromString(gaps_poly, context)
        if gaps_lyr and gaps_lyr.featureCount() > 0:
            gaps_single = self.run_alg('native:multiparttosingleparts', {
                'INPUT': gaps_poly,
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            merged_with_gaps = self.run_alg('native:mergevectorlayers', {
                'LAYERS': [merged_all_ua, gaps_single],
                'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)

            mg_lyr = QgsProcessingUtils.mapLayerFromString(merged_with_gaps, context)
            if mg_lyr:
                empty_ids = [f.id() for f in mg_lyr.getFeatures() if f['abt_nr'] is None]
                if empty_ids:
                    mg_lyr.selectByIds(empty_ids)
                    filled_raw = self.run_alg('qgis:eliminateselectedpolygons', {
                        'INPUT': mg_lyr,
                        'MODE': 2,
                        'OUTPUT': 'TEMPORARY_OUTPUT'
                    }, context, feedback)
                    filled_poly = self.run_alg('native:extractbyexpression', {
                        'INPUT': filled_raw,
                        'EXPRESSION': "geometry_type($geometry) = 'Polygon' AND area($geometry) > 0.01",
                        'OUTPUT': 'TEMPORARY_OUTPUT'
                    }, context, feedback)
                    merged_all_ua = self.run_alg('native:multiparttosingleparts', {
                        'INPUT': filled_poly,
                        'OUTPUT': 'TEMPORARY_OUTPUT'
                    }, context, feedback)

        # 4. Globaler Abschluss-Merge: Garantiert KEINE Unterabteilung unter min_ua_m2 übrig lassen!
        if min_ua_m2 > 0:
            feedback.pushInfo(f'   -> Ordne alle verbliebenen Teilflächen unter {min_ua_m2:.0f} m² Nachbar-Unterabteilungen zu...')
            prev_small = -1
            for _ in range(50):
                chk_lyr = QgsProcessingUtils.mapLayerFromString(merged_all_ua, context)
                if not chk_lyr or chk_lyr.featureCount() <= 1:
                    break

                small_ids = [f.id() for f in chk_lyr.getFeatures() if f.geometry().area() < min_ua_m2]
                if not small_ids:
                    break

                elim_mode = 2 if len(small_ids) == prev_small else 1
                prev_small = len(small_ids)

                chk_lyr.selectByIds(small_ids)
                elim_all = self.run_alg('qgis:eliminateselectedpolygons', {
                    'INPUT': chk_lyr,
                    'MODE': elim_mode,
                    'OUTPUT': 'TEMPORARY_OUTPUT'
                }, context, feedback)

                elim_all_poly = self.run_alg('native:extractbyexpression', {
                    'INPUT': elim_all,
                    'EXPRESSION': "geometry_type($geometry) = 'Polygon' AND area($geometry) > 0.01",
                    'OUTPUT': 'TEMPORARY_OUTPUT'
                }, context, feedback)

                merged_all_ua = self.run_alg('native:multiparttosingleparts', {
                    'INPUT': elim_all_poly,
                    'OUTPUT': 'TEMPORARY_OUTPUT'
                }, context, feedback)

        # ---------------------------------------------------------------------
        # 5.4 Unterabteilungen als 1a, 1b, 1c (bzw. 1 ohne Buchstabe bei nur 1 Teil) benennen
        # ---------------------------------------------------------------------
        feedback.pushInfo('3. Vergebe Unterabteilungs-Namen (1a, 1b, 1c, ...)...')
        merged_lyr = QgsProcessingUtils.mapLayerFromString(merged_all_ua, context)
        features_all = list(merged_lyr.getFeatures()) if merged_lyr else list()

        features_all.sort(key=lambda f: (
            int(f['abt_nr']) if f['abt_nr'] is not None else 999999,
            -f.geometry().centroid().asPoint().y(),
            f.geometry().centroid().asPoint().x()
        ))

        abt_counts = Counter(int(f['abt_nr']) for f in features_all if f['abt_nr'] is not None)
        abt_running = Counter()

        mem_named = QgsVectorLayer(f'MultiPolygon?crs={target_crs.authid()}', 'ua_named', 'memory')
        mem_prov = mem_named.dataProvider()
        mem_prov.addAttributes(merged_lyr.fields().toList())
        mem_prov.addAttributes([QgsField('Unterabteilung', QVariant.String, len=20)])
        mem_named.updateFields()

        named_feats = list()
        for feat in features_all:
            if feat['abt_nr'] is None:
                continue
            a_nr = int(feat['abt_nr'])
            sub_idx = abt_running[a_nr]
            abt_running[a_nr] += 1

            if abt_counts[a_nr] > 1:
                ua_code = f'{a_nr}{self.index_to_letters(sub_idx)}'
            else:
                ua_code = f'{a_nr}'

            attrs = feat.attributes() + [ua_code]
            feat.setAttributes(attrs)
            named_feats.append(feat)

        mem_prov.addFeatures(named_feats)
        mem_named.updateExtents()
        self.add_spatial_index(mem_named, context, feedback)

        # ---------------------------------------------------------------------
        # 5.5 Baum-Kennzahlen (Stammzahl, Mittelhöhe, VFM, EFM) summieren & speichern
        # ---------------------------------------------------------------------
        feedback.pushInfo('4. Berechne Stammzahl, Mittelhöhe, VFM und EFM je Unterabteilung...')
        tops_source = self.parameterAsSource(parameters, self.INPUT_TREETOPS, context)
        tops_avail = [f.name() for f in tops_source.fields()] if tops_source else list()
        has_efm = 'EFM' in tops_avail

        tops_raw = self.run_alg('native:savefeatures', {
            'INPUT': parameters[self.INPUT_TREETOPS],
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        tops_rep = self.run_alg('native:reprojectlayer', {
            'INPUT': tops_raw,
            'TARGET_CRS': target_crs,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        self.add_spatial_index(tops_rep, context, feedback)

        join_tree_fields = ['VFM', 'EFM', 'Baumhoehe'] if has_efm else ['VFM', 'Baumhoehe']

        ua_stats = self.run_alg('native:joinbylocationsummary', {
            'INPUT': mem_named,
            'PREDICATE': list((0,)),
            'JOIN': tops_rep,
            'JOIN_FIELDS': join_tree_fields,
            'SUMMARIES': list((0, 5, 6)),  # 0=count, 5=sum, 6=mean
            'DISCARD_NONMATCHING': False,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        feedback.pushInfo('5. Erstelle Attributtabelle für das Forstoperat (GeoPackage & CSV)...')
        f1 = self.run_alg('native:fieldcalculator', {
            'INPUT': ua_stats,
            'FIELD_NAME': 'Flaeche_ha',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 4,
            'FORMULA': 'round(area($geometry) / 10000.0, 4)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        f2 = self.run_alg('native:fieldcalculator', {
            'INPUT': f1,
            'FIELD_NAME': 'Stammzahl',
            'FIELD_TYPE': 1,
            'FIELD_LENGTH': 10,
            'FORMULA': 'coalesce("VFM_count", 0)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        f3 = self.run_alg('native:fieldcalculator', {
            'INPUT': f2,
            'FIELD_NAME': 'Stammzahl_pro_ha',
            'FIELD_TYPE': 1,
            'FIELD_LENGTH': 10,
            'FORMULA': 'CASE WHEN area($geometry) > 0 THEN round(coalesce("VFM_count", 0) / (area($geometry) / 10000.0), 0) ELSE 0 END',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        f4 = self.run_alg('native:fieldcalculator', {
            'INPUT': f3,
            'FIELD_NAME': 'mittlere_Hoehe_m',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 8,
            'FIELD_PRECISION': 1,
            'FORMULA': 'round(coalesce("Baumhoehe_mean", 0) * 2.0, 0) / 2.0',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        f5 = self.run_alg('native:fieldcalculator', {
            'INPUT': f4,
            'FIELD_NAME': 'VFM_gesamt',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 2,
            'FORMULA': 'round(coalesce("VFM_sum", 0), 2)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        f6 = self.run_alg('native:fieldcalculator', {
            'INPUT': f5,
            'FIELD_NAME': 'VFM_pro_ha',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 1,
            'FORMULA': 'CASE WHEN area($geometry) > 0 THEN round(coalesce("VFM_sum", 0) / (area($geometry) / 10000.0), 1) ELSE 0 END',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        efm_sum_expr = 'round(coalesce("EFM_sum", 0), 2)' if has_efm else 'round(coalesce("VFM_sum", 0) * 0.85, 2)'
        efm_ha_expr = (
            'CASE WHEN area($geometry) > 0 THEN round(coalesce("EFM_sum", 0) / (area($geometry) / 10000.0), 1) ELSE 0 END'
            if has_efm else
            'CASE WHEN area($geometry) > 0 THEN round((coalesce("VFM_sum", 0) * 0.85) / (area($geometry) / 10000.0), 1) ELSE 0 END'
        )

        f7 = self.run_alg('native:fieldcalculator', {
            'INPUT': f6,
            'FIELD_NAME': 'EFM_gesamt',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 2,
            'FORMULA': efm_sum_expr,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        f8 = self.run_alg('native:fieldcalculator', {
            'INPUT': f7,
            'FIELD_NAME': 'EFM_pro_ha',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 1,
            'FORMULA': efm_ha_expr,
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        final_fields = ['Unterabteilung', 'GST', 'Bestandesklasse', 'klasse', 'betriebsklasse']
        if has_weg_ezg:
            final_fields.extend(['Bringungs_EZG', 'Bringungsname', 'Bringungskategorie'])
        final_fields.extend([
            'Flaeche_ha',
            'Stammzahl',
            'Stammzahl_pro_ha',
            'mittlere_Hoehe_m',
            'VFM_gesamt',
            'VFM_pro_ha',
            'EFM_gesamt',
            'EFM_pro_ha'
        ])

        self.run_alg('native:retainfields', {
            'INPUT': f8,
            'FIELDS': final_fields,
            'OUTPUT': ua_gpkg_path
        }, context, feedback)

        self.run_alg('native:savefeatures', {
            'INPUT': ua_gpkg_path,
            'OUTPUT': ua_csv_path,
            'LAYER_OPTIONS': ['SEPARATOR=SEMICOLON', 'WRITE_BOM=YES']
        }, context, feedback)

        # ---------------------------------------------------------------------
        # 5.6 Ergebnis-Layer ins QGIS-Projekt laden & einfärben
        # ---------------------------------------------------------------------
        ua_layer = QgsVectorLayer(ua_gpkg_path, '04_Forstliche_Unterabteilungen', 'ogr')
        ua_layer.setDisplayExpression(
            '"Unterabteilung" || \' (GST \' || COALESCE("GST", \'\') || \'): \' || '
            'COALESCE("Bestandesklasse", \'\') || \' | \' || COALESCE("Flaeche_ha", 0) || \' ha | \' || '
            'COALESCE("EFM_gesamt", 0) || \' EFM\''
        )
        self.apply_ua_style(ua_layer)
        QgsProject.instance().addMapLayer(ua_layer)

        return {self.OUTPUT_FOLDER: out_folder}

    # =========================================================================
    # 6. KARTENDARSTELLUNG / STYLING & BESCHRIFTUNG
    # =========================================================================
    def apply_ua_style(self, layer):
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
            symbol.setOpacity(0.65)
            sym_lyr = symbol.symbolLayer(0)
            if sym_lyr:
                sym_lyr.setStrokeColor(QColor('#111111'))
                sym_lyr.setStrokeWidth(0.50)
            categories.append(QgsRendererCategory(label, symbol, label))

        renderer = QgsCategorizedSymbolRenderer('Bestandesklasse', categories)
        layer.setRenderer(renderer)

        # Direkte Kartenbeschriftung (1a, 1b, 1c, 2, 3a, ...)
        pal_settings = QgsPalLayerSettings()
        pal_settings.fieldName = 'Unterabteilung'
        pal_settings.enabled = True

        text_format = QgsTextFormat()
        text_format.setSize(10)
        text_format.setColor(QColor('#111111'))

        buffer_settings = QgsTextBufferSettings()
        buffer_settings.setEnabled(True)
        buffer_settings.setSize(1.2)
        buffer_settings.setColor(QColor('#ffffff'))
        text_format.setBuffer(buffer_settings)

        pal_settings.setFormat(text_format)
        layer.setLabeling(QgsVectorLayerSimpleLabeling(pal_settings))
        layer.setLabelsEnabled(True)
