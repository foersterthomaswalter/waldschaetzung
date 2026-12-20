from .result_storage import default_folder
import os
import time
from collections import Counter
from .forest_metrics import enrich_areas, EXTRA_FIELDS, SPECIES_COLUMNS, table_rows, write_csv, write_xlsx, get_layer, key
from qgis.PyQt.QtCore import QCoreApplication, QVariant
from qgis.PyQt.QtGui import QColor, QIcon
from qgis.core import (
    QgsProcessing,
    QgsFeatureSource,
    QgsProcessingException,
    QgsApplication,
    QgsGeometry,
    QgsUnitTypes,
    QgsExpression,
    NULL,
    QgsProcessingAlgorithm,
    QgsProcessingParameterDefinition,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterField,
    QgsProcessingParameterNumber,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFolderDestination,
    QgsProcessingOutputFile, QgsProcessingOutputVectorLayer,
    QgsProcessingUtils,
    QgsVectorLayer,
    QgsFeature,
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
    INPUT_CROWNS = 'INPUT_CROWNS'
    MIN_UA_M2 = 'MIN_UA_M2'
    MIN_WIDTH = 'MIN_WIDTH'
    BRING_MODE = 'BRING_MODE'
    BRING_MIN_SHARE = 'BRING_MIN_SHARE'
    PRIORITY = 'PRIORITY'
    INPUT_MANUAL_UA = 'INPUT_MANUAL_UA'
    SIMPLIFY_TOLERANCE = 'SIMPLIFY_TOLERANCE'
    OUTPUT_FOLDER = 'OUTPUT_FOLDER'

    # =========================================================================
    # 2. METADATEN & UI-BESCHREIBUNG
    # =========================================================================
    def tr(self, string):
        return QCoreApplication.translate('Processing', string)

    def flags(self):
        return super().flags() | QgsProcessingAlgorithm.Flag.FlagNoThreading

    def createInstance(self):
        return ForstUnterabteilungAnalyse()

    def name(self):
        return 'forstunterabteilunganalyse'

    def displayName(self):
        return self.tr('3 · Unterabteilung: Forstliche Einheiten & Operat')

    def group(self):
        return ''

    def groupId(self):
        return ''

    def icon(self):
        icon_path = os.path.join(os.path.dirname(__file__), 'unterabteilung.svg')
        return QIcon(icon_path)

    def shortHelpString(self):
        return self.tr(
            'Optimiert zusammenhängende Unterabteilungen innerhalb jeder Grundstücksfläche. '
            'Mindestfläche, Breite, Bringungsanteile und bestandesübergreifende Zusammenführung sind einstellbar. '
            'Manuell korrigierte Unterabteilungen können ohne geometrische Änderungen neu ausgewertet werden.'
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
        self.addOutput(QgsProcessingOutputFile('OUTPUT_GPKG','GeoPackage Unterabteilungen'))
        self.addOutput(QgsProcessingOutputVectorLayer('OUTPUT_UNTERABTEILUNGEN','Unterabteilungen',QgsProcessing.SourceType.TypeVectorPolygon))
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
            self.tr('3. Bestandesklassen'),
            [QgsProcessing.SourceType.TypeVectorPolygon]
        ))

        self.addParameter(QgsProcessingParameterFeatureSource(
            self.INPUT_BRINGUNG,
            self.tr('4. Bringungsflächen (oder bisherige Bringungseinheiten)'),
            [QgsProcessing.SourceType.TypeVectorPolygon]
        ))

        self.addParameter(QgsProcessingParameterFeatureSource(
            self.INPUT_TREETOPS,
            self.tr('5. Einzelbaum-Layer (Original oder klassifizierte Baumpunkte)'),
            [QgsProcessing.SourceType.TypeVectorPoint]
        ))

        self.addParameter(QgsProcessingParameterFeatureSource(
            self.INPUT_CROWNS, self.tr('6. Kronenlayer aus Bestand (optional für Überschirmung/Kronenanteile)'),
            [QgsProcessing.SourceType.TypeVectorPolygon], optional=True
        ))
        self.addParameter(QgsProcessingParameterFolderDestination(
            self.OUTPUT_FOLDER,
            self.tr('7. Dauerhafter Zielordner (GeoPackage)'), defaultValue=default_folder()
        ))

        self.addParameter(QgsProcessingParameterFeatureSource(
            self.INPUT_MANUAL_UA, self.tr('8. Manuell korrigierte Unterabteilungen (optional: nur Kennzahlen neu berechnen)'),
            [QgsProcessing.SourceType.TypeVectorPolygon], optional=True))
        self.addParameter(QgsProcessingParameterFeatureSource('INPUT_PREVIOUS_UA','Vorherige Unterabteilungen mit ua_id (optional: ID-Übernahme bei beiderseits ≥ 80 % Überlappung)',[QgsProcessing.SourceType.TypeVectorPolygon],optional=True))
        self.addParameter(QgsProcessingParameterEnum(self.BRING_MODE,
            self.tr('9. Bringung berücksichtigen'),
            options=['Flächenanteile / kleine Bringungsteile zusammenführen','Bringung räumlich trennen (Mindestgröße kann Grenzen verändern)'],defaultValue=0))
        self.addParameter(QgsProcessingParameterEnum(self.PRIORITY,
            self.tr('10. Priorität der Flächenbildung'),
            options=['Mindestfläche priorisieren (innerhalb Grundstück)','Bestandesgrenzen erhalten'],defaultValue=0))
        self.add_advanced_param(QgsProcessingParameterNumber(self.MIN_WIDTH,
            self.tr('Mindestbreite / Mindestdurchmesser des Innenkerns (m, 0 = aus)'),
            type=QgsProcessingParameterNumber.Type.Double,defaultValue=10.,minValue=0.,maxValue=100.),decimals=1)
        self.add_advanced_param(QgsProcessingParameterNumber(self.BRING_MIN_SHARE,
            self.tr('Bringung: Mindestanteil eines separaten Teilstücks am Bestand (%)'),
            type=QgsProcessingParameterNumber.Type.Double,defaultValue=20.,minValue=0.,maxValue=50.),decimals=1)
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
            defaultValue=5.0,
            minValue=0.0,
            maxValue=25.0
        ), decimals=1)

    # =========================================================================
    # 4. HILFSMETHODEN
    # =========================================================================
    def load_result_layer(self, context, layer):
        if layer.isValid():
            from .presentation import configure_table,save_default_style
            configure_table(layer);save_default_style(layer)
            if context.project() is not None:context.project().addMapLayer(layer)

    def run_alg(self, alg_id, params, context, feedback):
        """Kurzform für processing.run als Child-Algorithmus."""
        if feedback.isCanceled():
            raise QgsProcessingException('Berechnung abgebrochen.')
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

    def get_safe_path(self, folder, filename):
        """Erzeugt einen eindeutigen Dateipfad (falls Datei gesperrt ist, mit Zeitstempel)."""
        path = os.path.join(folder, filename)
        stem, ext = os.path.splitext(filename)
        i = 1
        while os.path.exists(path):
            path = os.path.join(folder, f'{stem}_{i:03d}{ext}')
            i += 1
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
        from .result_storage import permanent_folder
        out_folder = permanent_folder(self.parameterAsString(parameters, self.OUTPUT_FOLDER, context),context,feedback)

        from .result_storage import save_named_package,unique_path,uri,add_permanent,read_named_package
        ua_gpkg_path = unique_path(out_folder,'Unterabteilungen')
        ua_csv_path = self.get_safe_path(out_folder, 'Unterabteilungen.csv')
        species_csv_path = self.get_safe_path(out_folder, 'Baumarten_je_Unterabteilung.csv')
        bring_csv_path = self.get_safe_path(out_folder, 'Bringungsanteile_je_Unterabteilung.csv')
        stand_csv_path = self.get_safe_path(out_folder, 'Bestandesanteile_je_Unterabteilung.csv')
        xlsx_path = self.get_safe_path(out_folder, 'Forstoperat.xlsx')

        gst_source = self.parameterAsSource(parameters, self.INPUT_GST, context)
        if not gst_source:
            raise QgsProcessingException('Bitte einen gültigen Grundstückslayer auswählen.')
        target_crs = gst_source.sourceCrs()
        if target_crs.isGeographic() or target_crs.mapUnits() != QgsUnitTypes.DistanceUnit.DistanceMeters:
            raise QgsProcessingException('Der Grundstückslayer muss ein projiziertes CRS mit Metern besitzen.')

        # 5.2 Prepare the original inputs, then work on each individual parcel.
        from .area_optimizer import (parts, union, validate, merge_small, simplify,
             attach_trees, area_shares, shares_text, feature_index, width_ok, compactness,
             EPS, CHECK, check_cancel, prepared_engine, clipped)
        from .forest_metrics import poly, num, val
        min_width = self.parameterAsDouble(parameters,self.MIN_WIDTH,context)
        share_mode = self.parameterAsEnum(parameters,self.BRING_MODE,context)==0
        preserve = self.parameterAsEnum(parameters,self.PRIORITY,context)==1
        fraction = self.parameterAsDouble(parameters,self.BRING_MIN_SHARE,context)/100.0

        from .processing_inputs import calculation_input
        def prepared(param):
            raw=calculation_input(self,parameters,param,context,feedback)
            a=self.run_alg('native:fixgeometries',{'INPUT':raw,'METHOD':1,'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
            a=self.run_alg('native:reprojectlayer',{'INPUT':a,'TARGET_CRS':target_crs,'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
            return get_layer(self.run_alg('native:fixgeometries',{'INPUT':a,'METHOD':1,'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback),context)

        gst_layer=prepared(self.INPUT_GST)
        st_layer=prepared(self.INPUT_BESTAND)
        br_layer=prepared(self.INPUT_BRINGUNG)
        if 'Bestandesklasse' not in st_layer.fields().names():
            raise QgsProcessingException('Bestandesklassen-Layer benötigt Bestandesklasse.')
        bring_fields=['klasse','betriebsklasse']
        has_weg_ezg='Bringungs_EZG' in br_layer.fields().names()
        if has_weg_ezg:
            bring_fields+=['Bringungs_EZG','Bringungsname','Bringungskategorie']
            for n in ('Bringungsstatus','Verbindungsstatus','Erschliessungsstufe','Bringungs_ID'):
                if n in br_layer.fields().names():bring_fields.append(n)
        from .terrain_planning import WEIGHTED_FIELDS
        bring_metrics=[n for n in WEIGHTED_FIELDS if n in br_layer.fields().names()]
        stfs,stix=feature_index(st_layer)
        brfs,brix=feature_index(br_layer)
        avail_fields=gst_layer.fields().names()
        chosen_col=gst_field if gst_field in avail_fields else next((n for n in ('GST','GNR','GSTNR') if n in avail_fields),None)
        parcels=[]
        for f in gst_layer.getFeatures():
            gst=key(f,chosen_col) if chosen_col else str(f.id())
            if gst is None: gst=str(f.id())
            for g in parts(f.geometry()):
                parcels.append((gst,g))
        if not parcels: raise QgsProcessingException('Keine gültigen Grundstücke.')
        expected_all=union(g for _,g in parcels)
        validate([g for _,g in parcels],expected_all,'Grundstücke')
        # Point data for merge scoring and later inventory; no volume re-estimation.
        tops_source=self.parameterAsSource(parameters,self.INPUT_TREETOPS,context)
        tops_avail=tops_source.fields().names() if tops_source else []
        if not {'Baumhoehe','BHD','VFM'}.issubset(tops_avail):
            raise QgsProcessingException('Baumpunkt-Layer benötigt Baumhoehe, BHD und VFM.')
        has_efm='EFM' in tops_avail
        tops_raw=calculation_input(self,parameters,self.INPUT_TREETOPS,context,feedback,tops_source)
        # Reuse the clean private memory copy if it already has the desired
        # CRS. Otherwise reproject directly (no unnecessary savefeatures file).
        if isinstance(tops_raw,QgsVectorLayer) and tops_raw is not parameters[self.INPUT_TREETOPS] and tops_raw.crs()==target_crs:
            tops_rep=tops_raw
        else:
            tops_rep=self.run_alg('native:reprojectlayer',{'INPUT':tops_raw,'TARGET_CRS':target_crs,'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
        ptfs,ptix=feature_index(get_layer(tops_rep,context))
        self.add_spatial_index(tops_rep,context,feedback)

        manual_source=self.parameterAsSource(parameters,self.INPUT_MANUAL_UA,context)
        manual_layer=prepared(self.INPUT_MANUAL_UA) if manual_source else None
        if manual_layer is not None:
            if 'Unterabteilung' not in manual_layer.fields().names():
                raise QgsProcessingException('Korrigierte Unterabteilungen benötigen das Feld Unterabteilung.')
            mfs,mix=feature_index(manual_layer)
            manual_geoms=[f.geometry() for f in mfs.values()]
            validate(manual_geoms,expected_all,'Manuell korrigierte Unterabteilungen')
            if any(len(parts(g))!=1 for g in manual_geoms):
                raise QgsProcessingException('Manuelle Unterabteilungen müssen jeweils zusammenhängend sein.')
        fields=[QgsField('abt_nr',QVariant.Int),QgsField('GST',QVariant.String),
                QgsField('Bestandesklasse',QVariant.String),QgsField('klasse',QVariant.Int),
                QgsField('betriebsklasse',QVariant.String)]
        if has_weg_ezg: fields += [QgsField(n,QVariant.String) for n in bring_fields[2:]]
        fields += [QgsField('Unterabteilung',QVariant.String),QgsField('Bestandesanteile',QVariant.String),
                   QgsField('Bestandes_Dominanz_pct',QVariant.Double),
                   QgsField('Bloesse_Anteil_pct',QVariant.Double),
                   QgsField('Bringungsanteile',QVariant.String),QgsField('Betriebsklassen_Anteile',QVariant.String),
                   QgsField('Bringung_unbekannt_pct',QVariant.Double),QgsField('Mindestfl_Status',QVariant.String),
                   QgsField('Breiten_Status',QVariant.String),QgsField('Kompaktheit',QVariant.Double),
                   QgsField('Teilflaechen',QVariant.Int)]
        if bring_metrics:fields += [QgsField(n,QVariant.Double) for n in bring_metrics]+[QgsField('Bringung_Kennzahlen_Bezug',QVariant.String)]
        mem_named=QgsVectorLayer('MultiPolygon','ua_named','memory');mem_named.setCrs(target_crs)
        mem_named.dataProvider().addAttributes(fields);mem_named.updateFields()
        all_rows=[]; abt_counter=0; raw_count=0; small_count=0; narrow_count=0
        manual_seen=set()
        for gi,(gst,pg) in enumerate(parcels,1):
            check_cancel(feedback)
            feedback.pushInfo(f'Grundstück {gi}/{len(parcels)}: {gst} ({pg.area():.1f} m²)')
            feedback.setProgress(10+65*(gi-1)/len(parcels))
            records={}
            pengine=prepared_engine(pg)
            if manual_layer is not None:
                for i in mix.intersects(pg.boundingBox()):
                    f=mfs[i];g=f.geometry()
                    if clipped(pg,g,pengine).area()<=EPS: continue
                    if g.difference(pg).area()>CHECK or i in manual_seen:
                        raise QgsProcessingException('Manuelle Unterabteilung überschreitet eine Grundstücksgrenze.')
                    manual_seen.add(i);abt_counter+=1
                    name=key(f,'Unterabteilung')
                    if not name: raise QgsProcessingException('Manuelle Unterabteilung ohne Bezeichnung.')
                    records[len(records)]={'g':g,'abt':abt_counter,'manual':name,'merged':1}
            else:
                stand_parts=[]
                for i in stix.intersects(pg.boundingBox()):
                    f=stfs[i]
                    for g in parts(clipped(pg,f.geometry(),pengine)):
                        stand_parts.append((g,key(f,'Bestandesklasse') or '0: Unbekannt'))
                covered=union(g for g,_ in stand_parts)
                if stand_parts and sum(g.area() for g,_ in stand_parts)-covered.area()>CHECK:
                    raise QgsProcessingException(f'Überlappende Bestandesflächen bei GST {gst}.')
                missing=pg.difference(covered) if stand_parts else pg
                for g in parts(missing):
                    stand_parts.append((g,'0: Unbekannt'))
                    if g.area()>CHECK: feedback.pushWarning(f'GST {gst}: {g.area():.2f} m² ohne Bestandesdaten.')
                # Dissolve same neighboring stand classes within this parcel; retain single parts.
                by_class={}
                for g,s in stand_parts: by_class.setdefault(s,[]).append(g)
                stand_parts=[(g,s) for s,gs in sorted(by_class.items()) for g in parts(union(gs))]
                validate([g for g,_ in stand_parts],pg,f'Bestand GST {gst}')
                stand_parts.sort(key=lambda t:(-t[0].centroid().asPoint().y(),t[0].centroid().asPoint().x()))
                for sg,stand in stand_parts:
                    abt_counter+=1
                    bs={}
                    sengine=prepared_engine(sg)
                    for i in brix.intersects(sg.boundingBox()):
                        f=brfs[i];g=clipped(sg,f.geometry(),sengine)
                        if g.area()<=EPS: continue
                        k=tuple(key(f,n) for n in bring_fields)
                        bs.setdefault(k,[]).append(g)
                    bs={k:union(gs) for k,gs in bs.items()}
                    cover=union(bs.values())
                    if bs and sum(g.area() for g in bs.values())-cover.area()>CHECK:
                        raise QgsProcessingException(f'Überlappende Bringungsflächen bei GST {gst}.')
                    rest=sg.difference(cover) if bs else sg
                    unknown=(None,)*len(bring_fields)
                    if rest.area()>EPS: bs[unknown]=union([bs[unknown],rest]) if unknown in bs else rest
                    for k,g in bs.items():
                        for part in parts(g):
                            records[len(records)]={'g':part,'stand':stand,'bring':k,'abt':abt_counter,
                                                   'stand_area':sg.area(),'merged':1}
                validate([r['g'] for r in records.values()],pg,f'Verschnitt GST {gst}')
                raw_count+=len(records)
                attach_trees(records,(ptfs[i] for i in ptix.intersects(pg.boundingBox())),feedback)
                # First discard minor bringing divisions within the original stand.
                if share_mode:
                    records=merge_small(records,min_ua_m2,min_width,feedback,True,fraction)
                # Then allow cross-stand merges within this single parcel if selected.
                records=merge_small(records,min_ua_m2,min_width,feedback,preserve)
                validate([r['g'] for r in records.values()],pg,f'Optimierung GST {gst}')
                # In preserve mode smooth only within each original main compartment.
                if preserve:
                    by_abt={}
                    for i,r in records.items(): by_abt.setdefault(r['abt'],{})[i]=r
                    records={}
                    for rs in by_abt.values():
                        records.update(simplify(rs,union(r['g'] for r in rs.values()),target_crs,simplify_tol,self.run_alg,context,feedback))
                else:
                    records=simplify(records,pg,target_crs,simplify_tol,self.run_alg,context,feedback)
                # Generalization may reduce an area below minimum; check again.
                records=merge_small(records,min_ua_m2,min_width,feedback,preserve)
            validate([r['g'] for r in records.values()],pg,f'Endkontrolle GST {gst}')
            for r in records.values():
                g=r['g'];area=g.area()
                sa=area_shares(g,stfs,stix,['Bestandesklasse'])
                ba=area_shares(g,brfs,brix,bring_fields)
                dominant=max(sa,key=sa.get) if sa else (None,)
                bd=max(ba,key=ba.get) if ba else (None,)*len(bring_fields)
                cls=dominant[0] or '0: Unbekannt'
                try: bklasse=int(bd[0]) if bd[0] is not None else 0
                except (ValueError,TypeError): bklasse=0
                bname=bd[1] or ('Hangklasse unbekannt' if has_weg_ezg and bd[2] else 'Keine Bringungsdaten' if bd[0] is None else 'Unbekannt')
                areaok=area+EPS>=min_ua_m2
                widthok=width_ok(g,min_width)
                if not areaok: small_count+=1
                if not widthok: narrow_count+=1
                status='OK' if areaok else ('Manuell: unter Minimum' if manual_layer is not None else
                     'Grundstück kleiner' if pg.area()+EPS<min_ua_m2 else
                     'Bestandesgrenze erhalten' if preserve else 'Kein verschmelzbarer Kantennachbar')
                bn=Counter()
                for k,v in ba.items():
                    label=(k[2] or k[1] or 'Unbekannt') if has_weg_ezg else (k[1] or 'Unbekannt')
                    if has_weg_ezg and k[3]: label+=' – '+k[3]
                    if 'Bringungs_ID' in bring_fields and k[bring_fields.index('Bringungs_ID')]:label=k[bring_fields.index('Bringungs_ID')]+' · '+label
                    bn[(label,)]+=v
                unknown_area=sum(v for k,v in ba.items() if k[0] in (None,'0') and (not has_weg_ezg or not k[2] or (len(k)>5 and k[5]=='Keine DGM-Daten')))
                attrs=[r['abt'],gst,cls,bklasse,bname]+(list(bd[2:]) if has_weg_ezg else [])
                attrs += [None,shares_text(sa,area),round(100*sa.get(dominant,0)/area,2),
                          round(100*sum(v for k,v in sa.items() if str(k[0]).startswith('1:'))/area,2),
                          shares_text(bn,area),shares_text(ba,area,1),round(100*unknown_area/area,2),
                          status,'OK (Innenkern)' if widthok else 'Unter Mindestbreite',
                          round(compactness(g),4),r.get('merged',1)]
                if bring_metrics:
                    # Approximate means from exact intersected source polygons.
                    # Conditional travel means are weighted by modeled reachable area.
                    import math
                    sums={n:0. for n in bring_metrics};weights={n:0. for n in bring_metrics}
                    eg=prepared_engine(g)
                    conditional={'Distanz_mittel_m','Hoehendifferenz_m','Bergauf_pct','Bergab_pct','Hoehengleich_pct'}
                    for idx in brix.intersects(g.boundingBox()):
                        bf=brfs[idx];over=clipped(g,bf.geometry(),eg)
                        if over.isEmpty():continue
                        aa=over.area()
                        if aa<=EPS:continue
                        reach=num(bf,'Wegzuordnung_pct') if 'Wegzuordnung_pct' in bf.fields().names() else num(bf,'Weg_erreichbar_pct')
                        for n in bring_metrics:
                            try:v=float(val(bf,n))
                            except (ValueError,TypeError):continue
                            if not math.isfinite(v):continue
                            wt=aa*(max(0.,min(100.,reach))/100.) if n in conditional and reach is not None else aa
                            if wt>0:sums[n]+=v*wt;weights[n]+=wt
                    attrs += [sums[n]/weights[n] if weights[n]>0 else None for n in bring_metrics]
                    attrs += ['Flächengewichtet aus Bringungseinheiten']
                r['_stand_share']=sa;r['_bring_share']=ba
                all_rows.append((r,attrs))
        if manual_layer is not None and len(manual_seen)!=len(mfs):
            raise QgsProcessingException('Manuelle Unterabteilungen liegen teilweise außerhalb der Grundstücke.')
        all_rows.sort(key=lambda t:(t[0]['abt'],-t[0]['g'].centroid().asPoint().y(),t[0]['g'].centroid().asPoint().x()))
        counts=Counter(r['abt'] for r,_ in all_rows);running=Counter();seen_names=set();named=[]
        name_idx=mem_named.fields().indexFromName('Unterabteilung')
        # Compact numbering of surviving main compartments; manual IDs unchanged.
        abt_numbers={a:j+1 for j,a in enumerate(sorted(counts))}
        stand_rows=[];bring_rows=[]
        stand_cols=['GST','Unterabteilung','Bestandesklasse','Flaeche_m2','Anteil_pct']
        bring_cols=['GST','Unterabteilung']+bring_fields+['Flaeche_m2','Anteil_pct']
        for r,attrs in all_rows:
            abt=r['abt'];n=abt_numbers[abt]
            code=r.get('manual') or (str(n)+self.index_to_letters(running[abt]) if counts[abt]>1 else str(n))
            running[abt]+=1
            if (attrs[1],code) in seen_names: raise QgsProcessingException('Doppelte Unterabteilungsnummer im Grundstück.')
            seen_names.add((attrs[1],code));attrs[0]=n;attrs[name_idx]=code
            f=QgsFeature(mem_named.fields());f.setGeometry(poly(r['g']));f.setAttributes(attrs);named.append(f)
            for k,a in sorted(r['_stand_share'].items(),key=lambda x:-x[1]):
                stand_rows.append(dict(zip(stand_cols,[attrs[1],code,k[0] or '0: Unbekannt',round(a,4),round(100*a/r['g'].area(),4)])))
            for k,a in sorted(r['_bring_share'].items(),key=lambda x:-x[1]):
                bring_rows.append(dict(zip(bring_cols,[attrs[1],code]+list(k)+[round(a,4),round(100*a/r['g'].area(),4)])))
        mem_named.dataProvider().addFeatures(named);mem_named.updateExtents()
        from .inventory_extensions import compartment_ids, DIAMETER_COLUMNS, profiles
        prev_source=self.parameterAsSource(parameters,'INPUT_PREVIOUS_UA',context)
        previous=prepared('INPUT_PREVIOUS_UA') if prev_source else manual_layer
        compartment_ids(mem_named,previous,context,feedback,manual=not bool(prev_source))
        comp_ids={(key(f,'GST'),key(f,'Unterabteilung')):key(f,'ua_id') for f in mem_named.getFeatures()}
        for rows,cols in ((stand_rows,stand_cols),(bring_rows,bring_cols)):
            cols.insert(2,'ua_id')
            for row in rows:row['ua_id']=comp_ids[(row['GST'],row['Unterabteilung'])]
        self.add_spatial_index(mem_named,context,feedback)
        validate([f.geometry() for f in mem_named.getFeatures()],expected_all,'Gesamtergebnis')
        feedback.pushInfo(f'Flächenbilanz: {expected_all.area():.2f} m²; {raw_count} Verschnittteile → {len(named)} Unterabteilungen.')
        if small_count: feedback.pushWarning(f'{small_count} Unterabteilungen unter {min_ua_m2:g} m²: Ausnahme im Feld Mindestfl_Status dokumentiert.')
        else: feedback.pushInfo('Mindestfläche: alle Unterabteilungen erfüllen den Grenzwert.')
        if narrow_count: feedback.pushWarning(f'{narrow_count} Flächen ohne ausreichenden Innenkern: siehe Breiten_Status.')

        crown_source = self.parameterAsSource(parameters, self.INPUT_CROWNS, context)
        crown_layer = None
        if crown_source is not None:
            crown_layer = self.run_alg('native:fixgeometries', {
                'INPUT': calculation_input(self,parameters,self.INPUT_CROWNS,context,feedback,crown_source), 'METHOD': 1, 'OUTPUT': 'TEMPORARY_OUTPUT'
            }, context, feedback)
        else:
            feedback.pushWarning('Kein Kronenlayer: Überschirmung und Kronenanteile bleiben leer.')
        if 'baumart' not in tops_avail:
            feedback.pushWarning('Einzelbäume ohne Baumart: Baumartenstatistik weist Nicht klassifiziert aus.')
        if not has_efm:
            feedback.pushWarning('Einzelbaumpunkte ohne EFM: keine erneute Schätzung, EFM bleibt leer.')
        if not {'Baumhoehe','BHD','VFM'}.issubset(tops_avail):
            raise QgsProcessingException('Baumpunkt-Layer benötigt Baumhoehe, BHD und VFM.')
        # Compare run IDs if available in the original stand and point inputs.
        stand_source = st_layer
        tp = get_layer(tops_rep, context)
        stand_runs = {r for f in stand_source.getFeatures() if (r:=key(f,'lauf_id')) is not None} if stand_source else set()
        point_runs = {r for f in tp.getFeatures() if (r:=key(f,'lauf_id')) is not None}
        if len(stand_runs)>1 or len(point_runs)>1 or (stand_runs and point_runs and stand_runs!=point_runs):
            raise QgsProcessingException('Bestandesklassen und Baumpunkte stammen nicht aus demselben Bestandeslauf.')
        diameter_rows=[]
        ua_stats, species_rows = enrich_areas(mem_named, tops_rep, crown_layer, target_crs, context, feedback,
                                              species_details=True,diameter_rows=diameter_rows)
        # Exact point assignment between final units and the parcel reference.
        ua_layer_stats=get_layer(ua_stats,context)
        stats_features=list(ua_layer_stats.getFeatures())
        ua_total=sum(f['VFM_count'] for f in stats_features)
        engine=QgsGeometry.createGeometryEngine(expected_all.constGet());engine.prepareGeometry()
        inside=[f for f in ptfs.values() if not f.geometry().isEmpty() and engine.intersects(f.geometry().constGet())]
        if ua_total!=len(inside):
            raise QgsProcessingException(f'Baumpunktbilanz fehlerhaft: {ua_total} von {len(inside)} Punkten innerhalb der AOI zugeordnet. GST-Werte und Eingabe-Layer prüfen.')
        for name in ('VFM','EFM'):
            expected=sum(num(f,name) or 0 for f in inside)
            actual=sum(num(f,name+'_sum') or 0 for f in stats_features)
            if abs(expected-actual)>max(1e-6,abs(expected)*1e-9):
                raise QgsProcessingException(f'{name}-Bilanz fehlerhaft: {actual:.6f} statt {expected:.6f}.')
        feedback.pushInfo(f'Baumpunkt- und Volumenbilanz: {ua_total} von {len(inside)} Punkten innerhalb der AOI, VFM/EFM unverändert.')
        if len(inside)!=len(ptfs):
            feedback.pushWarning(f'{len(ptfs)-len(inside)} Eingabebaumpunkte liegen außerhalb der AOI oder ohne Geometrie.')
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

        f3 = f2

        f4 = self.run_alg('native:fieldcalculator', {
            'INPUT': f3,
            'FIELD_NAME': 'mittlere_Hoehe_m',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 8,
            'FIELD_PRECISION': 1,
            'FORMULA': 'round("Baumhoehe_mean" * 2.0, 0) / 2.0',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        f5 = self.run_alg('native:fieldcalculator', {
            'INPUT': f4,
            'FIELD_NAME': 'VFM_gesamt',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 2,
            'FORMULA': 'round("VFM_sum", 2)',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        f6 = self.run_alg('native:fieldcalculator', {
            'INPUT': f5,
            'FIELD_NAME': 'VFM_pro_ha',
            'FIELD_TYPE': 0,
            'FIELD_LENGTH': 12,
            'FIELD_PRECISION': 1,
            'FORMULA': 'CASE WHEN area($geometry) > 0 THEN round("VFM_sum" / (area($geometry) / 10000.0), 1) ELSE 0 END',
            'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)

        efm_sum_expr = 'round("EFM_sum", 2)'
        efm_ha_expr = 'CASE WHEN area($geometry) > 0 THEN round("EFM_sum" / (area($geometry) / 10000.0), 1) END'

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

        f8=self.run_alg('native:fieldcalculator',{
            'INPUT':f8,'FIELD_NAME':'Strukturhinweis','FIELD_TYPE':2,'FIELD_LENGTH':80,
            'FORMULA':"CASE WHEN coalesce(\"Stammzahl\",0) < 3 THEN 'Zu wenig Baumpunkte' WHEN \"Hoehe_Std_m\" >= 5 THEN 'Heterogene Baumhöhen' ELSE 'Relativ homogene Baumhöhen' END",
            'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
        f8=self.run_alg('native:fieldcalculator',{
            'INPUT':f8,'FIELD_NAME':'Qualitaet','FIELD_TYPE':2,'FIELD_LENGTH':120,
            'FORMULA':"CASE WHEN \"Bestandesklasse\" LIKE '1:%' AND coalesce(\"Stammzahl\",0)>0 THEN 'Blößenkandidat mit Baumpunkten prüfen' WHEN \"Mindestfl_Status\" <> 'OK' THEN 'Mindestfläche prüfen' WHEN \"Breiten_Status\" <> 'OK (Innenkern)' THEN 'Breite prüfen' WHEN \"Bringung_unbekannt_pct\" > 1 THEN 'Bringungsdaten unvollständig' WHEN \"Kompaktheit\" < 0.15 THEN 'Flächenform prüfen' ELSE 'OK' END",
            'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
        final_fields = ['Unterabteilung', 'GST', 'ua_id','UA_ID_Status', 'Bestandesklasse', 'klasse', 'betriebsklasse']
        if has_weg_ezg:
            final_fields.extend(bring_fields[2:])
        if bring_metrics:final_fields.extend(bring_metrics+['Bringung_Kennzahlen_Bezug'])
        final_fields.extend(['Bestandesanteile','Bestandes_Dominanz_pct','Bloesse_Anteil_pct',
            'Bringungsanteile','Betriebsklassen_Anteile','Bringung_unbekannt_pct','Mindestfl_Status',
            'Breiten_Status','Kompaktheit','Teilflaechen','Strukturhinweis','Qualitaet'])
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
        final_fields.extend(name for name,_ in EXTRA_FIELDS if name not in final_fields)
        run_id = next(iter(point_runs or stand_runs), None)
        if run_id:
            f8 = self.run_alg('native:fieldcalculator', {
                'INPUT':f8,'FIELD_NAME':'lauf_id','FIELD_TYPE':2,'FIELD_LENGTH':36,
                'FORMULA':QgsExpression.quotedString(run_id),'OUTPUT':'TEMPORARY_OUTPUT'
            },context,feedback)
            final_fields.append('lauf_id')

        # Provenance travels with the inventoried data, including calibrated source.
        from .forest_metrics import val
        provenance_fields=('Aufnahmedatum','Datenquelle','nDOM_Pixel_m','Modellversion','Modellparameter','Kalibriermodell','basis_lauf_id')
        provenance={}
        if stand_source:
            for n in provenance_fields:
                if n in stand_source.fields().names():
                    vals={val(f,n) for f in stand_source.getFeatures()}-{None,''}
                    if len(vals)==1:provenance[n]=next(iter(vals))
                    elif len(vals)>1:feedback.pushWarning(f'Mehrere Herkunftswerte bei {n}; nicht als einheitliche Angabe übernommen.')
        for n,value in provenance.items():
            f8=self.run_alg('native:fieldcalculator',{'INPUT':f8,'FIELD_NAME':n,'FIELD_TYPE':0 if n=='nDOM_Pixel_m' else 2,
                'FIELD_LENGTH':0,'FORMULA':str(value) if n=='nDOM_Pixel_m' else QgsExpression.quotedString(str(value)),
                'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
            final_fields.append(n)
        ua_work=self.run_alg('native:retainfields', {
            'INPUT':f8,'FIELDS':final_fields,'OUTPUT':'TEMPORARY_OUTPUT'
        },context,feedback)
        ua_layer_for_export=save_named_package(ua_gpkg_path,('Unterabteilungen',),
            (get_layer(ua_work,context),),context,feedback)[0]

        # Long-format species table and a true Excel workbook with recalculated
        # parcel-level statistics (not averages of per-hectare values).
        write_csv(species_csv_path, SPECIES_COLUMNS, species_rows)
        write_csv(stand_csv_path,stand_cols,stand_rows)
        write_csv(bring_csv_path,bring_cols,bring_rows)
        gst_group = self.run_alg('native:dissolve', {
            'INPUT': mem_named, 'FIELD': ['GST'], 'OUTPUT': 'TEMPORARY_OUTPUT'
        }, context, feedback)
        gst_stats, gst_species = enrich_areas(gst_group, tops_rep, crown_layer, target_crs, context, feedback,
                                              species_details=True)
        gst_stats=self.run_alg('native:fieldcalculator',{
            'INPUT':gst_stats, 'FIELD_NAME':'Flaeche_ha','FIELD_TYPE':0,
            'FORMULA':'area($geometry)/10000.0','OUTPUT':'TEMPORARY_OUTPUT'
        },context,feedback)
        gst_layer=get_layer(gst_stats,context)
        from .presentation import compact_columns
        ua_cols,ua_rows=table_rows(ua_layer_for_export)
        ua_cols=compact_columns(ua_cols,'ua')
        write_csv(ua_csv_path,ua_cols,ua_rows)
        write_csv(self.get_safe_path(out_folder,'BHD_Klassen_je_Unterabteilung.csv'),DIAMETER_COLUMNS,diameter_rows)
        profiles(self.get_safe_path(out_folder,'Bestandessteckbriefe.html'),ua_rows)
        gst_cols,gst_rows=table_rows(gst_layer,['GST','Flaeche_ha','VFM_count','VFM_sum','EFM_sum','Baumhoehe_mean']+
                                     [name for name,_ in EXTRA_FIELDS])
        gst_cols=compact_columns(gst_cols,'stand')
        method_rows=[
            {'Kennzahl':'Mindestfläche','Definition':f'{min_ua_m2:g} m²; Ausnahmen im Feld Mindestfl_Status. Keine Zusammenführung über Grundstücksgrenzen.'},
            {'Kennzahl':'Mindestbreite','Definition':f'{min_width:g} m Durchmesser eines Innenkerns; keine Garantie für jede Engstelle.'},
            {'Kennzahl':'Bringungsanteile','Definition':'Flächenanteil der ursprünglichen Bringungseinheiten innerhalb der finalen Geometrie, inklusive unbekannter Fläche.'},
            {'Kennzahl':'Bringungskennzahlen','Definition':'Wenn vorhanden, flächengewichtete Näherungswerte der verschnittenen Bringungseinheiten; Routenmittel nach erreichbarem Flächenanteil gewichtet. Keine erneute Rasterroutenberechnung und keine Eignungsfreigabe.'},
            {'Kennzahl':'Bestandesanteile','Definition':'Flächenanteil der ursprünglichen Bestandesklassen; Hauptlabel ist flächenmäßig dominant.'},
            {'Kennzahl':'Strukturhinweis','Definition':'Heuristik der Baumhöhen-Standardabweichung (5 m); kein Nachweis von Alter oder Schichtung.'},
            {'Kennzahl':'Blöße','Definition':'nDOM-Kandidat; bei Baumpunkten prüfen, Jungwuchs und Kahlfläche können nicht sicher unterschieden werden.'},
            {'Kennzahl':'Überschirmung (%)','Definition':'Vereinigte nDOM-Kronenprojektion / Polygonfläche x 100. Voronoi nur Kronendeckung.'},
            {'Kennzahl':'Grundfläche','Definition':'Summe pi/4 x (BHD cm / 100)^2; je ha geteilt durch Polygonfläche in ha.'},
            {'Kennzahl':'dg_cm','Definition':'Quadratischer Mittelwert der gültigen BHD.'},
            {'Kennzahl':'h100','Definition':'Mittlere Höhe der ca. 100 dicksten erkannten Bäume je ha; mindestens ein Baum.'},
            {'Kennzahl':'HD','Definition':'Arithmetisches Mittel von 100 x Baumhöhe (m) / BHD (cm).'},
            {'Kennzahl':'Struktur','Definition':'Populations-Standardabweichung der Höhe; Variationskoeffizient des BHD.'},
            {'Kennzahl':'Baumartenanteile','Definition':'Anteil an bekannten Summen der zugeordneten Punkte; unbekannte Baumarten separat. Kronenanteile aus vereinigten Zuschnitten je Art.'},
            {'Kennzahl':'Fehlende Werte','Definition':'NULL = nicht verfügbar. Teilweise bekannte Vorratswerte werden summiert; Anzahl-Felder prüfen.'},
            {'Kennzahl':'BHD-Klassen und Höhenschichten','Definition':'Absolute Klassen der erkannten Modellbäume (halboffene Grenzen); unbekannte BHD separat in BHD-Tabelle. Keine Aussage über verdeckte Verjüngung.'},
            {'Kennzahl':'H/D-Schwellen','Definition':'Anteil gültiger Bäume mit H/D > 80 bzw. > 100. Deskriptive Prüfindikatoren, keine Stabilitäts- oder Gefährdungsklasse.'},
            {'Kennzahl':'ua_id','Definition':'UUID je Unterabteilung; bei erneuter Auswertung mit vorherigem Layer nur eindeutige beiderseitige Überlappung >= 80 % innerhalb GST übernommen.'},
            {'Kennzahl':'Datengrundlage','Definition':'Modellierte Wipfel/Kronen; keine Inventur oder rechtsverbindliche forstliche Bewertung.'},
        ]
        try:
            write_xlsx(xlsx_path,[
                ('Unterabteilungen',ua_cols,ua_rows),('Baumarten_UA',SPECIES_COLUMNS,species_rows),
                ('Grundstuecke',gst_cols,gst_rows),('Baumarten_GST',SPECIES_COLUMNS,gst_species),
                ('Bestandesanteile',stand_cols,stand_rows),('Bringungsanteile',bring_cols,bring_rows),
                ('BHD_Klassen_UA',DIAMETER_COLUMNS,diameter_rows),
                ('Methodik',['Kennzahl','Definition'],method_rows)])
            feedback.pushInfo('Forstoperat (Excel): '+xlsx_path)
        except Exception as e:
            feedback.pushWarning(f'Excel-Ausgabe nicht erstellt ({e}); GeoPackage und CSV stehen zur Verfügung.')

        # ---------------------------------------------------------------------
        # 5.6 Ergebnis-Layer ins QGIS-Projekt laden & einfärben
        # ---------------------------------------------------------------------
        ua_layer=ua_layer_for_export
        ua_layer.setDisplayExpression(
            '"Unterabteilung" || \' (GST \' || COALESCE("GST", \'\') || \'): \' || '
            'COALESCE("Bestandesklasse", \'\') || \' | \' || COALESCE("Flaeche_ha", 0) || \' ha | \' || '
            'COALESCE("EFM_gesamt", 0) || \' EFM\''
        )
        self.apply_ua_style(ua_layer)
        from .presentation import configure_table,save_default_style
        configure_table(ua_layer)
        if save_default_style(ua_layer,feedback):
            del ua_layer,ua_layer_for_export
            ua_layer=read_named_package(ua_gpkg_path,('Unterabteilungen',))[0]
        add_permanent(ua_layer,context,feedback)
        feedback.pushInfo('GeoPackage Unterabteilungen: '+ua_gpkg_path)
        return {self.OUTPUT_FOLDER:out_folder,'OUTPUT_GPKG':ua_gpkg_path,
                'OUTPUT_UNTERABTEILUNGEN':uri(ua_gpkg_path,'Unterabteilungen')}

    # =========================================================================
    # 6. KARTENDARSTELLUNG / STYLING & BESCHRIFTUNG
    # =========================================================================
    def apply_ua_style(self, layer):
        stufen = [
            ('0: Unbekannt', '#a8a8a8'),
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

        # Same fast, interior-only Arial labeling as the other polygons.
        from .presentation import polygon_labels
        polygon_labels(layer,'"Unterabteilung"',9,stand=True)
