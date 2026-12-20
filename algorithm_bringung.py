"""Waldschätzung 4: compact terrain/harvesting planning, one permanent result."""
import os
from collections import Counter
import numpy as np
from qgis.PyQt.QtCore import QVariant
from qgis.PyQt.QtGui import QIcon
from qgis.core import (
    QgsProcessing,QgsProcessingException,QgsProcessingAlgorithm,
    QgsProcessingParameterDefinition,QgsProcessingParameterFeatureSource,
    QgsProcessingParameterRasterLayer,QgsProcessingParameterMultipleLayers,
    QgsProcessingParameterField,QgsProcessingParameterFolderDestination,
    QgsProcessingParameterNumber,QgsProcessingParameterBoolean,QgsProcessingOutputFile,QgsProcessingOutputVectorLayer,
    QgsProcessingUtils,QgsVectorLayer,QgsFeature,QgsField,QgsGeometry,QgsFeatureRequest,
    QgsCoordinateTransform,QgsUnitTypes,QgsVariantUtils,QgsWkbTypes)
import processing
from .result_storage import default_folder

class ForstHangneigungAnalyse(QgsProcessingAlgorithm):
    INPUT_AOI='INPUT_AOI'
    INPUT_DGM='INPUT_DGM'
    INPUT_ROADS='INPUT_ROADS'
    GST_FIELD='GST_FIELD'
    OUTPUT_FOLDER='OUTPUT_FOLDER'
    def flags(self):return super().flags()|QgsProcessingAlgorithm.Flag.FlagNoThreading
    def createInstance(self):return ForstHangneigungAnalyse()
    def name(self):return 'forsthangneigunganalyse'
    def displayName(self):return '2 · Bringung: Bringungsgrenzen'
    def group(self):return ''
    def groupId(self):return ''
    def icon(self):return QIcon(os.path.join(os.path.dirname(__file__),'bringung.svg'))
    def shortHelpString(self):
        return ('Forstliche Bringungsgrenzen: bestehende Weg-Einzugsgebiete, '
                'großräumige natürliche Geländeeinheiten (modellierte Rücken und Tiefenlinien), '
                'Rücken und Gräben werden automatisch aus dem DGM abgeleitet. Vorhandene natürliche Linien können optional unter Erweitert ergänzt werden. Felsband/NoData bleiben berücksichtigt. '
                'Hangneigungsklassen sind Kennzahlen, keine eigenen Grenzflächen. '
                'Ohne Wege werden natürliche Geländegrenzen gebildet, keine Wegzuordnung. '
                'Geländegrenzen aus dem DGM sind Modelle, keine nachgewiesenen Gewässer oder '
                'Befahrbarkeitssperren. Nur Klasse V/NoData im Auswerteraster sperren die 3D-Route. '
                'Ergebnis: ein Polygonlayer Bringung mit den ausgewiesenen Grenztypen in einem dauerhaften GeoPackage.')
    def number(self,name,title,default,lo,hi,advanced=False):
        p=QgsProcessingParameterNumber(name,title,QgsProcessingParameterNumber.Type.Double,
                                        defaultValue=default,minValue=lo,maxValue=hi)
        p.setMetadata({'widget_wrapper':{'decimals':1}})
        if advanced:p.setFlags(p.flags()|QgsProcessingParameterDefinition.Flag.FlagAdvanced)
        self.addParameter(p)
    def initAlgorithm(self,config=None):
        self.addOutput(QgsProcessingOutputFile('OUTPUT_GPKG','GeoPackage Bringung'))
        self.addOutput(QgsProcessingOutputVectorLayer('OUTPUT_BRINGUNG','Bringung',QgsProcessing.SourceType.TypeVectorPolygon))
        self.addParameter(QgsProcessingParameterFeatureSource(self.INPUT_AOI,'Untersuchungsgebiet / Grundstücke',[QgsProcessing.SourceType.TypeVectorPolygon]))
        gst=QgsProcessingParameterField(self.GST_FIELD,'Attributwert Untersuchungsgebiet / Grundstück',parentLayerParameterName=self.INPUT_AOI,type=QgsProcessingParameterField.DataType.Any,optional=True)
        self.addParameter(gst)
        self.addParameter(QgsProcessingParameterRasterLayer(self.INPUT_DGM,'Geländemodell (DGM) – automatische Ermittlung von Geländerücken und Gräben'))
        self.addParameter(QgsProcessingParameterMultipleLayers(self.INPUT_ROADS,'Bestehendes Wegenetz (optional; mehrere Layer möglich)',layerType=QgsProcessing.SourceType.TypeVectorLine,optional=True))
        self.number('MIN_HANG_M2','Mindestfläche Bringungsflächen (m², Zielgröße)',1000,0,10000000)
        self.number('GENERALISIERUNG','Generalisierung der Innengrenzen (m; 0 = aus)',5,0,30)
        self.number('AOI_BUFFER_M','Umfeldbetrachtung über das Gebiet hinaus (m)',100,0,5000)
        self.addParameter(QgsProcessingParameterFolderDestination(self.OUTPUT_FOLDER,'Dauerhafter Zielordner (GeoPackage)',defaultValue=default_folder()))
        natural=QgsProcessingParameterMultipleLayers('INPUT_NATURAL','Zusätzliche bekannte natürliche Grenzlinien (optional; DGM-Erkennung erfolgt automatisch)',layerType=QgsProcessing.SourceType.TypeVectorLine,optional=True)
        natural.setFlags(natural.flags()|QgsProcessingParameterDefinition.Flag.FlagAdvanced);self.addParameter(natural)
        p=QgsProcessingParameterBoolean('PARCEL_BOUNDARIES','Grundstücksgrenzen zusätzlich als Bringungsgrenzen verwenden',defaultValue=False)
        p.setFlags(p.flags()|QgsProcessingParameterDefinition.Flag.FlagAdvanced);self.addParameter(p)
        self.number('MIN_BREITE_M','Mindestbreite für schmale Bringungsflächen (m; 0 = aus)',10,0,100,True)
        self.number('NATURAL_AREA_HA','Gelände-Untergliederung: Einzugsflächenschwelle (ha)',2.,.1,1000,True)
        self.number('PIXEL_SIZE','DGM-Auswerteraster (m)',2.5,.5,20,True)
        self.number('GRENZE_1','Klasse I – Schleppergelände: Obergrenze (%)',30,1,1000,True)
        self.number('GRENZE_2','Klasse II – Übergangsgelände: Obergrenze (%)',50,1,1000,True)
        self.number('GRENZE_3','Klasse III – Seilgelände: Obergrenze (%)',100,1,1000,True)
        self.number('GRENZE_4','Klasse IV – Extremes Gelände: Obergrenze (%)',150,1,1000,True)
        self.number('BODEN_DISTANZ','Planungsdistanz zur Einteilung der Bringungsdistanz (m)',300,1,10000,True)

    def run_alg(self,alg,params,context,feedback):
        from .bringung_model import cancel
        from .spatial_index import prepare_operands
        cancel(feedback);prepare_operands(alg,params,context,feedback)
        return processing.run(alg,params,context=context,feedback=feedback,is_child_algorithm=True)['OUTPUT']

    def prepare_parcels(self,parameters,context,feedback,crs):
        from .processing_inputs import calculation_input
        from .forest_metrics import get_layer,poly
        from .area_optimizer import parts,union,validate
        raw=calculation_input(self,parameters,self.INPUT_AOI,context,feedback)
        fixed=self.run_alg('native:fixgeometries',{'INPUT':raw,'METHOD':1,'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
        projected=self.run_alg('native:reprojectlayer',{'INPUT':fixed,'TARGET_CRS':crs,'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
        fixed=get_layer(self.run_alg('native:fixgeometries',{'INPUT':projected,'METHOD':1,'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback),context)
        fields=self.parameterAsFields(parameters,self.GST_FIELD,context)
        available=fixed.fields().names()
        chosen=fields[0] if fields and fields[0] in available else next((n for n in ('GST','GNR','GSTNR','GST_NR','Grundstueck','Grundstück') if n in available),None)
        layer=QgsVectorLayer('MultiPolygon','Untersuchungsgebiet','memory');layer.setCrs(crs)
        layer.dataProvider().addAttributes([QgsField('parcel_id',QVariant.Int),QgsField('GST',QVariant.String)])
        layer.updateFields();batch=[];geoms=[]
        for f in fixed.getFeatures():
            v=f[chosen] if chosen else None
            gst=str(v) if not QgsVariantUtils.isNull(v) and str(v).strip() else str(f.id())
            for g in parts(f.geometry()):
                item=QgsFeature(layer.fields());item.setGeometry(poly(g));item.setAttributes([len(batch)+1,gst])
                batch.append(item);geoms.append(g)
        if not batch:raise QgsProcessingException('Keine gültigen Untersuchungsflächen.')
        expected=union(geoms);validate(geoms,expected,'Untersuchungsgebiet')
        if not layer.dataProvider().addFeatures(batch)[0]:raise QgsProcessingException('Untersuchungsgebiet konnte nicht angelegt werden.')
        layer.updateExtents()
        return layer,expected

    def roads_for_grid(self,road_layers,buffered,crs,context,feedback):
        """Keep a single ID per named road (name/category/source), split unnamed
        lines by connected line sections. No detected or inferred roads."""
        from .forest_metrics import get_layer
        from .bringung_model import cancel
        from .area_optimizer import union
        if not road_layers:return None,{}
        buf=get_layer(buffered,context);extent=buf.extent()
        mask=union(f.geometry() for f in buf.getFeatures())
        grouped={};unnamed=[]
        def value(f,col):
            if not col:return None
            v=f[col]
            return None if QgsVariantUtils.isNull(v) or not str(v).strip() else str(v).strip()
        for layer in road_layers:
            cancel(feedback)
            names={f.name().upper():f.name() for f in layer.fields()}
            namecol=next((names[n] for n in ('BRINGUNGSNAME','NAME','BEZEICHNUNG','BEZ','WEGNAME','STRASSENNAME','STR_NAME','L_NAME','WEG_NAME','TITEL','OBJ_NAME') if n in names),None)
            catcol=next((names[n] for n in ('BRINGUNGSKATEGORIE','KATEGORIE','KAT','TYP','ART','FUNKTION','KLASSE','WEGTYP','WEG_TYP','STR_KAT','EDG_CAT','BELAG') if n in names),None)
            to_src=QgsCoordinateTransform(crs,layer.crs(),context.transformContext())
            to_dst=QgsCoordinateTransform(layer.crs(),crs,context.transformContext())
            rect=to_src.transformBoundingBox(extent)
            for i,f in enumerate(layer.getFeatures(QgsFeatureRequest().setFilterRect(rect))):
                if i%1024==0:cancel(feedback)
                if not f.hasGeometry():continue
                g=QgsGeometry(f.geometry())
                if not g.isGeosValid():g=g.makeValid()
                if g.isEmpty():continue
                if g.transform(to_dst)!=0:raise QgsProcessingException('Weggeometrie konnte nicht transformiert werden.')
                g=g.intersection(mask)
                if g.isEmpty():continue
                # Ignore point-only intersections, and extract line members.
                for part in g.asGeometryCollection() if g.isMultipart() or g.type()!=QgsWkbTypes.GeometryType.LineGeometry else [g]:
                    if part.type()!=QgsWkbTypes.GeometryType.LineGeometry or part.length()<=0:continue
                    name=value(f,namecol);category=value(f,catcol) or layer.name()
                    if name:grouped.setdefault((layer.id(),name,category),[]).append(part)
                    else:unnamed.append((layer.id(),category,part))
        road_records=[]
        for (_,name,cat),gs in grouped.items():
            road_records.append((name,cat,union(gs)))
        # Within each unnamed source/category combine connected lines at
        # degree-two nodes; different branches remain separate, not invented.
        ug={}
        for src,cat,g in unnamed:ug.setdefault((src,cat),[]).append(g)
        for (_,cat),gs in ug.items():
            g=union(gs)
            if g.isMultipart():g=g.mergeLines()
            for part in g.asGeometryCollection() if g.isMultipart() else [g]:
                if not part.isEmpty() and part.length()>0:road_records.append((None,cat,part))
        if not road_records:return None,{}
        # Stable ordering by road attributes and spatial envelope.
        road_records.sort(key=lambda t:(t[0] or '',t[1] or '',t[2].boundingBox().xMinimum(),t[2].boundingBox().yMinimum()))
        roads=QgsVectorLayer('MultiLineString','Bestandswege','memory');roads.setCrs(crs)
        roads.dataProvider().addAttributes([QgsField('weg_id',QVariant.Int)]);roads.updateFields()
        feats=[];attrs={}
        for rid,(name,cat,g) in enumerate(road_records,1):
            if not g.isMultipart():g.convertToMultiType()
            f=QgsFeature(roads.fields());f.setGeometry(g);f.setAttributes([rid]);feats.append(f)
            attrs[rid]=(name or f'Weg {rid} (ohne Namen)',cat)
        if not roads.dataProvider().addFeatures(feats)[0]:raise QgsProcessingException('Wegenetz konnte nicht aufbereitet werden.')
        roads.updateExtents()
        from .result_storage import save_named_package
        path=QgsProcessingUtils.generateTempFilename('Bestandswege.gpkg')
        save_named_package(path,['Bestandswege'],[roads],context,feedback,permanent=False)
        return path,attrs

    def processAlgorithm(self,parameters,context,feedback):
        from .bringung_model import raster_data,raster_roads,combined_raster,UNREACHABLE,BLOCKED,NODATA,cancel
        from .terrain_planning import relief_metrics,terrain_routes,empty_routes
        from .bringung_simple import NO_ROADS,build_coverage,to_result,style_layer,restore_styles,publish,attach_boundary_types,attach_aoi_names
        from .forest_metrics import get_layer
        from .area_optimizer import parts,union,validate
        from .natural_boundaries import natural_units,input_lines,split_exact,boundary_layer,smooth_road_divides
        from .coverage_topology import normalize_records
        from .bringung_generalization import merge_ribbons,smooth_rock_edges
        from .result_storage import permanent_folder,unique_path,save_named_package,read_named_package,uri
        dgm=self.parameterAsRasterLayer(parameters,self.INPUT_DGM,context)
        if not dgm or not dgm.isValid():raise QgsProcessingException('Bitte ein gültiges DGM auswählen.')
        crs=dgm.crs()
        if not crs.isValid() or crs.isGeographic() or crs.mapUnits()!=QgsUnitTypes.DistanceUnit.DistanceMeters:
            raise QgsProcessingException('Das DGM benötigt ein projiziertes Koordinatensystem in Metern.')
        minimum=self.parameterAsDouble(parameters,'MIN_HANG_M2',context)
        tolerance=self.parameterAsDouble(parameters,'GENERALISIERUNG',context)
        buffer=self.parameterAsDouble(parameters,'AOI_BUFFER_M',context)
        pixel=self.parameterAsDouble(parameters,'PIXEL_SIZE',context)
        limit=self.parameterAsDouble(parameters,'BODEN_DISTANZ',context)
        thresholds=tuple(self.parameterAsDouble(parameters,f'GRENZE_{k}',context) for k in range(1,5))
        if not thresholds[0]<thresholds[1]<thresholds[2]<thresholds[3]:
            raise QgsProcessingException('Hangneigungsgrenzen müssen streng aufsteigend sein.')
        folder=permanent_folder(self.parameterAsString(parameters,self.OUTPUT_FOLDER,context),context,feedback)
        path=unique_path(folder,'Bringung')
        input_roads=self.parameterAsLayerList(parameters,self.INPUT_ROADS,context)
        input_natural=self.parameterAsLayerList(parameters,'INPUT_NATURAL',context)
        natural_area=self.parameterAsDouble(parameters,'NATURAL_AREA_HA',context)*10000.
        preserve_parcels=self.parameterAsBoolean(parameters,'PARCEL_BOUNDARIES',context)
        minwidth=self.parameterAsDouble(parameters,'MIN_BREITE_M',context)
        feedback.setProgress(5);feedback.pushInfo('1/5 · Untersuchungsgebiet und Geländemodell aufbereiten')
        aoi,expected=self.prepare_parcels(parameters,context,feedback,crs)
        source_aoi=aoi
        if not preserve_parcels:
            # Operational/terrain divides do not end at internal cadastral lines.
            gst_values={str(f['GST']) for f in aoi.getFeatures()}
            dissolved=QgsVectorLayer('MultiPolygon','Untersuchungsgebiet vereint','memory');dissolved.setCrs(crs)
            dissolved.dataProvider().addAttributes([QgsField('parcel_id',QVariant.Int),QgsField('GST',QVariant.String)]);dissolved.updateFields()
            fts=[]
            from .forest_metrics import poly
            for i,g in enumerate(parts(expected),1):
                f=QgsFeature(dissolved.fields());f.setGeometry(poly(g));f.setAttributes([i,next(iter(gst_values)) if len(gst_values)==1 else 'Mehrere Grundstücke']);fts.append(f)
            if not dissolved.dataProvider().addFeatures(fts)[0]:raise QgsProcessingException('Untersuchungsgebiet konnte nicht vereinigt werden.')
            dissolved.updateExtents();aoi=dissolved
        buffered=self.run_alg('native:buffer',{'INPUT':aoi,'DISTANCE':buffer,'SEGMENTS':8,'END_CAP_STYLE':0,'JOIN_STYLE':0,'MITER_LIMIT':2.,'DISSOLVE':True,'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
        ext=get_layer(buffered,context).extent()
        cells=ext.width()*ext.height()/pixel**2
        if cells>4000000:raise QgsProcessingException(f'Auswerteraster zu groß ({cells:,.0f} Zellen). Bitte Gebiet aufteilen oder Auswerteraster vergrößern.')
        clip=QgsProcessingUtils.generateTempFilename('DGM_Auswertung.tif')
        slopepath=QgsProcessingUtils.generateTempFilename('Hangneigung_Prozent.tif')
        self.run_alg('gdal:cliprasterbymasklayer',{'INPUT':dgm,'MASK':buffered,'SOURCE_CRS':crs,'TARGET_CRS':crs,
            'CROP_TO_CUTLINE':True,'KEEP_RESOLUTION':False,'SET_RESOLUTION':True,'X_RESOLUTION':pixel,'Y_RESOLUTION':pixel,
            'EXTRA':'-r average','DATA_TYPE':6,'NODATA':-9999.,'OUTPUT':clip},context,feedback)
        self.run_alg('gdal:slope',{'INPUT':clip,'BAND':1,'SCALE':1.0,'AS_PERCENT':True,'COMPUTE_EDGES':True,'OUTPUT':slopepath},context,feedback)
        dem,valid,gt,wkt=raster_data(clip);slope,sv,sgt,_=raster_data(slopepath)
        if dem.shape!=slope.shape or gt!=sgt:raise QgsProcessingException('DGM und Hangneigung haben unterschiedliche Rastergitter.')
        valid &= sv
        raw=np.where(valid,np.searchsorted(thresholds,slope,side='left')+1,0).astype(np.uint8)
        feedback.setProgress(25);feedback.pushInfo('2/5 · Geländerücken, Gräben und Tiefenlinien automatisch aus DGM bestimmen')
        terrain_codes,natural_lookup=natural_units(dem,valid,raw,pixel,natural_area,gt,wkt,feedback)
        feedback.pushInfo(f'Felsband: {int((raw==5).sum())} Sperrzellen im Auswerteraster ({pixel:g} m); NoData ebenfalls gesperrt.')
        feedback.setProgress(40);feedback.pushInfo('3/5 · Wegzuordnung anhand des bestehenden Wegenetzes')
        road_path,roads=self.roads_for_grid(input_roads,buffered,crs,context,feedback)
        if input_roads:
            roadgrid=raster_roads(road_path,dem.shape,gt,wkt)
            if not np.any((roadgrid>0)&(raw>=1)&(raw<=4)):
                feedback.pushWarning('Kein nutzbarer Weg im DGM-Umfeld – offene Flächen erhalten den Status Kein Weg erreichbar.')
                zones=np.full(raw.shape,NODATA,np.int32);zones[raw==5]=BLOCKED;zones[(raw>=1)&(raw<=4)]=UNREACHABLE
                route=empty_routes(raw.shape)
            else:
                rough=relief_metrics(dem,valid,slope,pixel,feedback,False)['rough']
                zones,route=terrain_routes(dem,raw,slope,rough,roadgrid,pixel,True,feedback)
            feedback.pushInfo(f'{len(roads)} Weggruppen; {int((zones>0).sum())} zugeordnete Rasterzellen.')
        else:
            zones=np.full(raw.shape,NODATA,np.int32);zones[raw==5]=BLOCKED;zones[(raw>=1)&(raw<=4)]=NO_ROADS
            route=empty_routes(raw.shape)
            feedback.pushInfo('Kein Wegenetz gewählt – natürliche Geländeeinheiten ohne modellierte Wegzuordnung.')
        feedback.setProgress(60);feedback.pushInfo('4/5 · Zusammenhängende Flächen bilden und generalisieren')
        raster=QgsProcessingUtils.generateTempFilename('Bringungsmosaik.tif')
        lookup=combined_raster(terrain_codes,zones,gt,wkt,raster)
        pol=self.run_alg('gdal:polygonize',{'INPUT':raster,'BAND':1,'FIELD':'kombicode','EIGHT_CONNECTEDNESS':False,'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
        pol=self.run_alg('native:fixgeometries',{'INPUT':pol,'METHOD':1,'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
        clipped=get_layer(self.run_alg('native:intersection',{'INPUT':pol,'OVERLAY':aoi,'OVERLAY_FIELDS':['parcel_id','GST'],'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback),context)
        records=[]
        for f in clipped.getFeatures():
            cancel(feedback);zone,nat=lookup[int(f['kombicode'])];cls=5 if zone==BLOCKED else 0 if zone==NODATA else 1
            for g in parts(f.geometry()):
                records.append({'parcel':int(f['parcel_id']),'gst':str(f['GST']),'zone':zone,'cls':cls,'g':g,'class_area':Counter({cls:g.area()}),'natural_id':nat,'natural_area':Counter({nat:g.area()}),'merged':1})
        records=build_coverage(records,expected,crs,minimum,tolerance,self.run_alg,context,feedback)
        records=smooth_road_divides(records,expected,crs,tolerance,self.run_alg,context,feedback)
        records=smooth_rock_edges(records,expected,tolerance,pixel,raw.shape,gt,wkt,feedback)
        # Exact known features come last so generalization cannot move them.
        natural_lines=input_lines(input_natural,crs,context,ext,feedback)
        road_lines=QgsGeometry()
        if road_path:
            rlayer=QgsVectorLayer(road_path+'|layername=Bestandswege','Forstwege','ogr')
            if not rlayer.isValid():raise QgsProcessingException('Bestandswege konnten nicht gelesen werden.')
            road_lines=union(f.geometry() for f in rlayer.getFeatures())
        records=split_exact(records,natural_lines,road_lines,crs,context,feedback,self.run_alg,expected)
        known=union([g for g in (natural_lines,road_lines) if not g.isEmpty()])
        records=merge_ribbons(records,expected,known,minimum,minwidth,feedback)
        records=normalize_records(records,expected,feedback,'Bringungsflächen vor Speicherung')
        if not preserve_parcels:
            attach_aoi_names(records,source_aoi,feedback)
        g1,g2,g3,g4=thresholds
        labels={0:'0: Keine DGM-Daten',1:f'1: Schleppergelände (bis {g1:g} %)',2:f'2: Übergangsgelände ({g1:g}–{g2:g} %)',
                3:f'3: Seilgelände ({g2:g}–{g3:g} %)',4:f'4: Extremes Gelände ({g3:g}–{g4:g} %)',5:f'5: Felsband (über {g4:g} %)'}
        feedback.setProgress(80);feedback.pushInfo('5/5 · Bringungskennzahlen, Kartenstile und GeoPackage')
        layer=to_result(records,crs,raw,slope,dem,valid,zones,route,pixel,gt,wkt,roads,labels,minimum,limit,tolerance,buffer,thresholds,natural_lookup,feedback,minwidth=minwidth)
        # Keep numeric legacy prefix for Unterabteilung; roman numerals in
        # the map legend and visible class attribute (via separate alias).
        lines=boundary_layer(layer,expected,natural_lines,road_lines,crs,feedback,parcel_boundaries=preserve_parcels)
        attach_boundary_types(layer,lines,feedback)
        del lines
        result,=save_named_package(path,['Bringungsflächen'],[layer],context,feedback)
        legend={0:'Keine DGM-Daten',1:f'I · Schleppergelände (bis {g1:g} %)',2:f'II · Übergangsgelände ({g1:g}–{g2:g} %)',
                3:f'III · Seilgelände ({g2:g}–{g3:g} %)',4:f'IV · Extremes Gelände ({g3:g}–{g4:g} %)',5:f'V · Felsband (über {g4:g} %)'}
        result_count=result.featureCount()
        if result_count!=layer.featureCount():raise QgsProcessingException('Ergebnisprüfung nach Speicherung fehlgeschlagen.')
        style_xml=style_layer(result,legend,limit,feedback)
        del result
        result,=read_named_package(path,['Bringungsflächen'])
        if sum(1 for _ in result.getFeatures())!=result_count:
            raise QgsProcessingException('GeoPackage konnte nach Speicherung der Stile nicht vollständig gelesen werden.')
        restore_styles(result,style_xml)
        publish(result,context,feedback)
        feedback.setProgress(100);feedback.pushInfo(f'{result_count} Bringungsflächen (Polygone) gespeichert: {path}')
        return {self.OUTPUT_FOLDER:folder,'OUTPUT_GPKG':path,'OUTPUT_BRINGUNG':uri(path,'Bringungsflächen')}
