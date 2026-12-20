"""Planar forest statistics (projected metric CRS), one top per reporting unit."""
import os
import math
import csv
from collections import defaultdict, Counter
from osgeo import ogr
from qgis.PyQt.QtCore import QVariant
from qgis.core import (
    QgsFeature, QgsField, QgsFields, QgsVectorLayer, QgsSpatialIndex, QgsGeometry,
    QgsWkbTypes, QgsProcessingException, QgsProcessingUtils, QgsCoordinateTransform,
    QgsVariantUtils
)

from .inventory_extensions import STRUCTURE_FIELDS, structure, diameter_records

UNKNOWN = 'Nicht klassifiziert'
EXTRA_FIELDS = [
    ('Stammzahl_pro_ha', QVariant.Double),
    ('Grundflaeche_m2', QVariant.Double), ('Grundflaeche_m2_ha', QVariant.Double),
    ('dg_cm', QVariant.Double), ('BHD_mittel_cm', QVariant.Double),
    ('Oberhoehe_h100_m', QVariant.Double), ('HD_mittel', QVariant.Double),
    ('Hoehe_Std_m', QVariant.Double), ('BHD_CV_pct', QVariant.Double),
    ('Anzahl_BHD', QVariant.Int), ('Anzahl_Hoehe', QVariant.Int),
    ('Anzahl_VFM', QVariant.Int), ('Anzahl_EFM', QVariant.Int),
    ('Kronendeckung_m2', QVariant.Double), ('Kronendeckung_pct', QVariant.Double),
    ('Ueberschirmung_pct', QVariant.Double), ('Kronenverfahren', QVariant.String),
    ('Baumarten_VFM', QVariant.String), ('Klassifiziert_pct', QVariant.Double),
    ('Baumarten_Stammzahl', QVariant.String), ('Baumarten_EFM', QVariant.String),
]
EXTRA_FIELDS += STRUCTURE_FIELDS
CORE_FIELDS = [('VFM_count', QVariant.Int), ('VFM_sum', QVariant.Double),
               ('EFM_sum', QVariant.Double), ('Baumhoehe_mean', QVariant.Double)]

def val(f, name):
    if name not in f.fields().names():
        return None
    v = f[name]
    return None if QgsVariantUtils.isNull(v) else v

def num(f, name):
    v = val(f,name)
    try:
        v = float(v)
        return v if math.isfinite(v) and v >= 0 else None
    except (ValueError,TypeError):
        return None

def key(f,name):
    v = val(f,name)
    return str(v) if v is not None else None

def species(f):
    v=val(f,'baumart')
    return str(v).strip() if v is not None and str(v).strip() else UNKNOWN

def known_sum(vals, n):
    return sum(vals) if vals or n==0 else None

def percentage(x,y):
    return 100*x/y if x is not None and y is not None and y>0 else None

def rounded(x,d=3):
    return round(x,d) if x is not None else None

def get_layer(value, context):
    return QgsProcessingUtils.mapLayerFromString(value, context) if isinstance(value,str) else value

def poly(geometry):
    g=QgsGeometry(geometry)
    if g.isNull() or g.isEmpty():
        return QgsGeometry()
    if not g.isGeosValid():
        g=g.makeValid()
    if g.type()==QgsWkbTypes.GeometryType.PolygonGeometry:
        g.convertToMultiType()
        return g
    if g.isMultipart():
        pieces=[p for p in g.asGeometryCollection() if p.type()==QgsWkbTypes.GeometryType.PolygonGeometry]
        if pieces:
            g=QgsGeometry.collectGeometry(pieces); g.convertToMultiType(); return g
    return QgsGeometry()

def union_area(geoms):
    if not geoms:
        return 0.0
    g=QgsGeometry.unaryUnion(geoms) if len(geoms)>1 else geoms[0]
    if g.isNull() or g.isEmpty():
        raise QgsProcessingException('Kronenvereinigung fehlgeschlagen.')
    return g.area()

def summarize_points(points, area_ha):
    n=len(points)
    dbh=[x for f in points if (x:=num(f,'BHD')) is not None and x>0]
    heights=[x for f in points if (x:=num(f,'Baumhoehe')) is not None and x>0]
    pairs=[(b,h) for f in points if (b:=num(f,'BHD')) is not None and b>0
           and (h:=num(f,'Baumhoehe')) is not None and h>0]
    vfm=[x for f in points if (x:=num(f,'VFM')) is not None]
    efm=[x for f in points if (x:=num(f,'EFM')) is not None]
    ndbh, nh=len(dbh),len(heights)
    g=sum(math.pi/4*(d/100)**2 for d in dbh) if dbh or n==0 else None
    mean_d=sum(dbh)/ndbh if ndbh else None
    mean_h=sum(heights)/nh if nh else None
    dg=math.sqrt(sum(d*d for d in dbh)/ndbh) if ndbh else None
    # Mean height of the ~100 thickest stems per hectare (minimum 1 stem).
    n100=min(len(pairs),max(1,int(math.floor(area_ha*100+0.5)))) if area_ha>0 else 0
    dominant=sorted(pairs,reverse=True)[:n100]
    h100=sum(h for _,h in dominant)/len(dominant) if dominant else None
    hd=sum(h*100/b for b,h in pairs)/len(pairs) if pairs else None
    std_h=math.sqrt(sum((h-mean_h)**2 for h in heights)/nh) if nh else None
    cv=100*math.sqrt(sum((d-mean_d)**2 for d in dbh)/ndbh)/mean_d if mean_d else None
    return {
        **structure(points,dbh,heights,pairs),
        'VFM_count':n, 'VFM_sum':known_sum(vfm,n), 'EFM_sum':known_sum(efm,n),
        'Baumhoehe_mean':mean_h,
        'Stammzahl_pro_ha':n/area_ha if area_ha>0 else None,
        'Grundflaeche_m2':g, 'Grundflaeche_m2_ha':g/area_ha if g is not None and area_ha>0 else None,
        'dg_cm':dg,'BHD_mittel_cm':mean_d,'Oberhoehe_h100_m':h100,
        'HD_mittel':hd,'Hoehe_Std_m':std_h,'BHD_CV_pct':cv,
        'Anzahl_BHD':ndbh,'Anzahl_Hoehe':nh,'Anzahl_VFM':len(vfm),'Anzahl_EFM':len(efm)
    }

def enrich_areas(areas, tops, crowns, crs, context, feedback, method_hint=None, species_details=False, diameter_rows=None):
    """Return enriched polygon layer and long-format species statistics.
    Crown intersections are independent of top allocation; coverage is a union,
    never a sum of intersecting polygons. All stems assigned at most once.
    """
    areas=get_layer(areas,context); tops=get_layer(tops,context); crowns=get_layer(crowns,context)
    if areas is None or tops is None:
        raise QgsProcessingException('Bestandesflächen oder Baumpunkte fehlen.')
    if tops.crs()!=crs or areas.crs()!=crs:
        raise QgsProcessingException('Bestandesflächen und Baumpunkte müssen vor der Statistik im selben CRS liegen.')
    features={f.id():f for f in areas.getFeatures()}
    geometries={i:poly(f.geometry()) for i,f in features.items()}
    ix=QgsSpatialIndex(areas.getFeatures())
    assigned=defaultdict(list)
    by_tree={}
    point_run=set()
    missing=0
    for j,f in enumerate(tops.getFeatures()):
        if j%2048==0 and feedback.isCanceled():
            raise QgsProcessingException('Berechnung abgebrochen.')
        ident=key(f,'baum_id'); run=key(f,'lauf_id')
        if run: point_run.add(run)
        if ident is not None:
            if ident in by_tree:
                raise QgsProcessingException('Doppelte baum_id im Baumpunkt-Layer: '+ident)
            by_tree[ident]=(species(f),run,f.geometry())
        g=f.geometry()
        if g.isEmpty() or g.isNull():
            missing+=1; continue
        ids=[i for i in ix.intersects(g.boundingBox())
             if ('GST' not in areas.fields().names() or key(f,'GST') is None or key(features[i],'GST')==key(f,'GST')) and geometries[i].intersects(g)]
        if not ids:
            missing+=1; continue
        ids.sort(key=lambda i:(not geometries[i].contains(g),i))
        assigned[ids[0]].append(f)
    if missing:
        feedback.pushWarning(f'{missing} Baumpunkte außerhalb der Auswertungsflächen oder ohne passende GST; nicht bilanziert.')
    if len(point_run)>1:
        raise QgsProcessingException('Baumpunkt-Layer enthält mehrere Bestandesläufe.')
    coverage=defaultdict(list); cover_by_species=defaultdict(lambda:defaultdict(list))
    method=method_hint
    if crowns is not None:
        methods=set(); crown_runs=set()
        transform=QgsCoordinateTransform(crowns.crs(),crs,context.transformContext()) if crowns.crs()!=crs else None
        has_crown_id='baum_id' in crowns.fields().names()
        for j,c in enumerate(crowns.getFeatures()):
            if j%512==0 and feedback.isCanceled():
                raise QgsProcessingException('Berechnung abgebrochen.')
            r=key(c,'lauf_id')
            if r: crown_runs.add(r)
            m=key(c,'kronen_methode')
            if m: methods.add(m)
            g=poly(c.geometry())
            if g.isEmpty(): continue
            if transform: g.transform(transform)
            ident=key(c,'baum_id')
            record=by_tree.get(ident) if has_crown_id else None
            sp=record[0] if record and (not r or not record[1] or r==record[1]) and g.intersects(record[2]) else UNKNOWN
            # For crowns without classified/in-scope stem, use explicit unclassified category.
            for i in ix.intersects(g.boundingBox()):
                if not geometries[i].intersects(g): continue
                clipped=poly(g.intersection(geometries[i]))
                if clipped.isEmpty() or clipped.area()<=0: continue
                coverage[i].append(clipped)
                if species_details: cover_by_species[i][sp].append(clipped)
        if len(crown_runs)>1 or (point_run and crown_runs and point_run!=crown_runs):
            raise QgsProcessingException('Kronen und Baumpunkte stammen nicht aus demselben Bestandeslauf.')
        if not (point_run and crown_runs) and crowns.featureCount()>0:
            feedback.pushWarning('Mindestens ein Kronen-/Baumpunktlayer ohne Lauf-ID; korrespondierende Daten prüfen.')
        if len(methods)==1: method=next(iter(methods))
        elif len(methods)>1: method='Gemischt'
        if not method: method='Unbekannt'
    else:
        method=None
    fields=QgsFields(areas.fields())
    for name,ft in CORE_FIELDS+EXTRA_FIELDS:
        if fields.indexFromName(name)<0: fields.append(QgsField(name,ft))
    result=QgsVectorLayer('MultiPolygon','forstkennzahlen','memory')
    result.setCrs(crs); result.dataProvider().addAttributes(list(fields)); result.updateFields()
    rows=[]; out=[]; overlap_count=0; invalid_known=0
    for j,(i,f) in enumerate(features.items()):
        if j%128==0 and feedback.isCanceled(): raise QgsProcessingException('Berechnung abgebrochen.')
        g=geometries[i]
        area_m2=g.area(); ha=area_m2/10000
        pts=assigned[i]
        stats=summarize_points(pts,ha)
        if diameter_rows is not None:diameter_rows.extend(diameter_records(f,pts,ha))
        if stats['Anzahl_VFM']<len(pts) or stats['Anzahl_EFM']<len(pts): invalid_known+=1
        cov=union_area(coverage[i]) if crowns is not None else None
        cov_pct=percentage(cov,area_m2)
        if cov_pct is not None: cov_pct=min(100,max(0,cov_pct))
        stats.update({'Kronendeckung_m2':cov,'Kronendeckung_pct':cov_pct,
                      'Ueberschirmung_pct':cov_pct if method and method.casefold()=='ndom' else None,
                      'Kronenverfahren':method})
        by_species=defaultdict(list)
        for t in pts: by_species[species(t)].append(t)
        known=len(pts)-len(by_species.get(UNKNOWN,[]))
        stats['Klassifiziert_pct']=percentage(known,len(pts))
        names=sorted(set(by_species)|set(cover_by_species[i]))
        scov={sp:union_area(cover_by_species[i][sp]) for sp in names} if crowns is not None and species_details else {}
        overlapping=cov is not None and bool(scov) and sum(scov.values())>cov+max(0.01,cov*1e-8)
        if overlapping: overlap_count+=1
        labels=[]; stem_labels=[]; efm_labels=[]
        for sp in names:
            spstats=summarize_points(by_species[sp],ha)
            vshare=percentage(spstats['VFM_sum'],stats['VFM_sum'])
            if vshare is not None: labels.append(f'{sp}: {vshare:.1f} %')
            nshare=percentage(spstats['VFM_count'],len(pts)); eshare=percentage(spstats['EFM_sum'],stats['EFM_sum'])
            if nshare is not None: stem_labels.append(f'{sp}: {nshare:.1f} %')
            if eshare is not None: efm_labels.append(f'{sp}: {eshare:.1f} %')
            if species_details:
                rows.append({'GST':key(f,'GST'),'Unterabteilung':key(f,'Unterabteilung'),
                    'Bestand_ID':key(f,'Bestand_ID'),'ua_id':key(f,'ua_id'),'Bestandesklasse':key(f,'Bestandesklasse'),
                    'Baumart':sp,'Flaeche_ha':ha,'Stammzahl':spstats['VFM_count'],
                    'Stammzahl_pct':percentage(spstats['VFM_count'],len(pts)),
                    'VFM':spstats['VFM_sum'],'VFM_pct':vshare,
                    'EFM':spstats['EFM_sum'],'EFM_pct':percentage(spstats['EFM_sum'],stats['EFM_sum']),
                    'Grundflaeche_m2':spstats['Grundflaeche_m2'],
                    'Grundflaeche_pct':percentage(spstats['Grundflaeche_m2'],stats['Grundflaeche_m2']),
                    'Kronenflaeche_m2':scov.get(sp),
                    'Kronenflaeche_pct':None if overlapping else percentage(scov.get(sp),cov),
                    'Kronenverfahren':method})
        stats['Baumarten_VFM']='; '.join(labels) if labels else None
        stats['Baumarten_Stammzahl']='; '.join(stem_labels) if stem_labels else None
        stats['Baumarten_EFM']='; '.join(efm_labels) if efm_labels else None
        nf=QgsFeature(result.fields()); nf.setGeometry(g)
        nf.setAttributes([stats[n] if n in stats else val(f,n) for n in result.fields().names()])
        out.append(nf)
    ok,_=result.dataProvider().addFeatures(out)
    if not ok: raise QgsProcessingException('Kennzahlen konnten nicht geschrieben werden.')
    result.updateExtents()
    if overlap_count: feedback.pushWarning(f'{overlap_count} Flächen mit artübergreifend überlappenden Kronen: Kronenanteile (%) nicht ausgewiesen.')
    if invalid_known: feedback.pushWarning(f'{invalid_known} Flächen mit fehlenden VFM/EFM-Werten; Summen enthalten nur vorhandene Werte. Anzahl-Felder prüfen.')
    return result,rows

SPECIES_COLUMNS=['GST','Unterabteilung','ua_id','Baumart','Flaeche_ha','Stammzahl','Stammzahl_pct',
                 'VFM','VFM_pct','EFM','EFM_pct','Grundflaeche_m2','Grundflaeche_pct',
                 'Kronenflaeche_m2','Kronenflaeche_pct','Kronenverfahren']

def table_rows(layer, columns=None):
    columns=columns or [n for n in layer.fields().names() if n!='fid']
    return columns,[{n:val(f,n) for n in columns} for f in layer.getFeatures()]

def write_csv(path,columns,rows):
    from .presentation import report_headers,csv_value,ordered_columns
    columns=ordered_columns(columns)
    with open(path,'w',encoding='utf-8-sig',newline='') as fh:
        writer=csv.writer(fh,delimiter=';')
        writer.writerow(report_headers(columns))
        def safe_cell(column,value):
            # Spreadsheet programs may interpret imported text as formulas.
            # Only protect text, never change actual numbers or GeoPackage values.
            if isinstance(value,str) and value.lstrip().startswith(('=','+','-','@')):
                return "'"+value
            return csv_value(column,value)
        for row in rows:writer.writerow([safe_cell(c,row.get(c)) for c in columns])

def write_xlsx(path, sheets):
    """Dependency-free, multi-sheet Office Open XML with typed numeric cells.
    Avoids the optional GDAL XLSX writer and external Python dependencies.
    """
    from .presentation import report_headers,decimals,csv_value,ordered_columns
    sheets=[(n,ordered_columns(c),r) for n,c,r in sheets]
    import zipfile
    import re
    import tempfile
    from html import escape
    from qgis.PyQt.QtCore import QByteArray, QXmlStreamReader
    NS='http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    REL='http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    PKG='http://schemas.openxmlformats.org/package/2006/relationships'
    CT='http://schemas.openxmlformats.org/package/2006/content-types'
    def colname(n):
        result=''
        while n:
            n,rem=divmod(n-1,26); result=chr(65+rem)+result
        return result
    def clean(s):
        # XML 1.0 excludes these code points. Preserve legitimate text.
        return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]', '', str(s))[:32767]
    def quoteattr(value):
        # XML attribute value: quote and preserve XML whitespace normalization.
        return '"' + escape(clean(value), quote=True).replace('\t','&#9;').replace('\n','&#10;').replace('\r','&#13;') + '"'
    def validate_generated_xml(data, member):
        # Only the XML written by this exporter is accepted. No DTD or entity
        # declarations, no resolver, no external XML or network input.
        if not data.startswith(b'<?xml version="1.0" encoding="UTF-8"') or b'<!DOCTYPE' in data or b'<!ENTITY' in data:
            raise RuntimeError('Unsichere oder unerwartete XML-Struktur: '+member)
        reader=QXmlStreamReader(QByteArray(data))
        while not reader.atEnd():
            reader.readNext()
            if reader.isDTD() or reader.isEntityReference():
                raise RuntimeError('DTD oder nicht aufgelöste Entität in Excel-XML: '+member)
        if reader.hasError():
            raise RuntimeError('Ungültige Excel-XML-Struktur: '+member+' – '+reader.errorString())
    def cell(address,value,header=False,column=None):
        if value is None: return ''
        if isinstance(value,bool): return f'<c r="{address}" t="b"><v>{int(value)}</v></c>'
        if isinstance(value,(int,float)) and math.isfinite(value):
            style=' s="3"' if isinstance(value,int) or (column is not None and decimals(column)==0) else ' s="2"'
            return f'<c r="{address}"{style}><v>{value}</v></c>'
        st=' s="1"' if header else ''
        return f'<c r="{address}" t="inlineStr"{st}><is><t xml:space="preserve">{escape(clean(value))}</t></is></c>'
    fd,temp=tempfile.mkstemp(prefix='.waldschaetzung_',suffix='.xlsx',dir=os.path.dirname(os.path.abspath(path)))
    os.close(fd)
    try:
        with zipfile.ZipFile(temp,'w',compression=zipfile.ZIP_DEFLATED) as z:
            decl='<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            types=decl+f'<Types xmlns="{CT}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            types+=''.join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(1,len(sheets)+1))+'</Types>'
            z.writestr('[Content_Types].xml',types)
            z.writestr('_rels/.rels',decl+f'<Relationships xmlns="{PKG}"><Relationship Id="rId1" Type="{REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
            w=decl+f'<workbook xmlns="{NS}" xmlns:r="{REL}"><sheets>'
            rel=decl+f'<Relationships xmlns="{PKG}">'
            for i,(name,columns,rows) in enumerate(sheets,1):
                if len(rows)+1>1048576: raise RuntimeError(f'Excel-Zeilenlimit in {name} überschritten.')
                w+=f'<sheet name={quoteattr(name[:31])} sheetId="{i}" r:id="rId{i}"/>'
                rel+=f'<Relationship Id="rId{i}" Type="{REL}/worksheet" Target="worksheets/sheet{i}.xml"/>'
                last=colname(len(columns))
                with z.open(f'xl/worksheets/sheet{i}.xml','w') as stream:
                    def put(v): stream.write(v.encode('utf-8'))
                    put(decl+f'<worksheet xmlns="{NS}"><dimension ref="A1:{last}{len(rows)+1}"/>')
                    put('<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><sheetFormatPr defaultRowHeight="15"/><cols>')
                    for j,c in enumerate(columns,1):
                        sample=[r.get(c) for r in rows[:500] if r.get(c) is not None]
                        width=min(55,max(12,len(report_headers(columns)[j-1])+2,max((len(str(csv_value(c,v)))+1 for v in sample),default=0)))
                        put(f'<col min="{j}" max="{j}" width="{width}" customWidth="1"/>')
                    put('</cols><sheetData><row r="1">')
                    put(''.join(cell(colname(j)+'1',c,True) for j,c in enumerate(report_headers(columns),1)))
                    put('</row>')
                    for ri,row in enumerate(rows,2):
                        put(f'<row r="{ri}">'+''.join(cell(colname(j)+str(ri),row.get(c),column=c) for j,c in enumerate(columns,1))+'</row>')
                    put(f'</sheetData><autoFilter ref="A1:{last}{len(rows)+1}"/></worksheet>')
            z.writestr('xl/workbook.xml',w+'</sheets></workbook>')
            z.writestr('xl/_rels/workbook.xml.rels',rel+f'<Relationship Id="rId{len(sheets)+1}" Type="{REL}/styles" Target="styles.xml"/></Relationships>')
            z.writestr('xl/styles.xml',decl+f'<styleSheet xmlns="{NS}"><fonts count="2"><font><sz val="11"/><name val="Arial"/></font><font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Arial"/></font></fonts><fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF245B39"/><bgColor indexed="64"/></patternFill></fill></fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="4"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/><xf numFmtId="2" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/><xf numFmtId="1" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
        with zipfile.ZipFile(temp) as check:
            if check.testzip() is not None: raise RuntimeError('Beschädigte Excel-ZIP-Struktur.')
            for member in check.namelist():
                if member.endswith(('.xml','.rels')): validate_generated_xml(check.read(member),member)
        os.replace(temp,path)
    finally:
        if os.path.exists(temp): os.remove(temp)
