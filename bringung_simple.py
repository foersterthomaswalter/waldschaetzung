"""One-layer harvesting planning: constrained polygon merging, zonal stats and styles."""
from collections import defaultdict, Counter
import heapq
import math
import os
import re
import numpy as np
from qgis.PyQt.QtCore import QVariant
from qgis.PyQt.QtGui import QColor
from qgis.core import (QgsFeature,QgsField,QgsGeometry,QgsVectorLayer,QgsSpatialIndex,
    QgsProcessingException,QgsFillSymbol,QgsRendererCategory,QgsCategorizedSymbolRenderer,
    QgsMapLayerStyle,QgsVariantUtils,QgsSimpleFillSymbolLayer)
from .area_optimizer import parts,union,validate,EPS,CHECK
from .forest_metrics import poly
from .bringung_model import BLOCKED,UNREACHABLE,NODATA,cancel
from .terrain_planning import raster_feature_ids,mean,percentile,circular,pct,local_mean

NO_ROADS=-4
STATUS={NO_ROADS:'Ohne Wegenetz – nur Gelände',UNREACHABLE:'Kein Weg erreichbar',
        BLOCKED:'Gesperrt – Felsband',NODATA:'Keine DGM-Daten'}
ROMAN={0:'–',1:'I',2:'II',3:'III',4:'IV',5:'V'}
COLORS={0:'#c6c6c6',1:'#77a678',2:'#b2c28a',3:'#dfbf7d',4:'#c17b60',5:'#806482'}

def zone_attributes(zone,roads):
    if zone>0:
        if zone not in roads:raise QgsProcessingException('Wegzuordnung ohne zugehörigen Eingabeweg.')
        name,category=roads[zone]
        return f'Weg-EZG {zone}',name,category,'Weg zugeordnet (Modell)'
    return {NO_ROADS:'Ohne Wegenetz',UNREACHABLE:'Kein erreichbarer Weg',
            BLOCKED:'Felsband',NODATA:'Keine DGM-Daten'}[zone],None,None,STATUS[zone]

def merge_zone(records,minimum,feedback):
    """Merge contiguous class 1–4 pieces inside ONE parcel and ONE road zone.
    Priority: same/similar terrain, long common boundary, compact shape.
    Protected zones are never passed to this function. Area is conserved."""
    if minimum<=0 or len(records)<2:return records
    records=dict(records)
    ix=QgsSpatialIndex()
    def ft(i,r):
        f=QgsFeature(i);f.setGeometry(r['g']);return f
    for i,r in records.items():ix.addFeature(ft(i,r))
    heap=[]
    def queue(i):
        if records[i]['g'].area()+EPS<minimum:heapq.heappush(heap,(records[i]['g'].area(),i))
    for i in records:queue(i)
    count=0;iteration=0
    while heap:
        area,i=heapq.heappop(heap);iteration+=1
        if iteration%128==0:cancel(feedback)
        if i not in records:continue
        a=records[i];ga=a['g']
        if abs(ga.area()-area)>1e-7 or ga.area()+EPS>=minimum:continue
        boundary=QgsGeometry(ga.constGet().boundary());perim=ga.length()
        candidates=[]
        for j in ix.intersects(ga.boundingBox()):
            if j==i or j not in records:continue
            b=records[j];gb=b['g']
            shared=boundary.intersection(QgsGeometry(gb.constGet().boundary())).length()
            if shared<=EPS:continue
            new_perim=max(EPS,perim+gb.length()-2*shared)
            compact=min(1.,4*math.pi*(area+gb.area())/new_perim**2)
            score=(3./(1+abs(a['cls']-b['cls']))+2.*(a.get('natural_id')==b.get('natural_id'))+3.*shared/max(perim,EPS)+compact
                   +(.5 if area+gb.area()>=minimum else 0))
            candidates.append(((score,shared,gb.area(),-j),j))
        for _,j in sorted(candidates,reverse=True):
            b=records[j];gb=b['g'];g=poly(ga.combine(gb))
            if len(parts(g))!=1 or not g.isGeosValid() or abs(g.area()-area-gb.area())>CHECK:continue
            affected=set(ix.intersects(ga.boundingBox()))|set(ix.intersects(gb.boundingBox()))
            ix.deleteFeature(ft(i,a));ix.deleteFeature(ft(j,b))
            totals=a['class_area']+b['class_area']
            cls=max(totals,key=lambda k:(totals[k],k))
            del records[i]
            natural=a.get('natural_area',Counter())+b.get('natural_area',Counter())
            nat=max(natural,key=lambda k:(natural[k],-k)) if natural else 0
            records[j]=dict(b,g=g,cls=cls,class_area=totals,merged=a['merged']+b['merged'],natural_area=natural,natural_id=nat)
            ix.addFeature(ft(j,records[j]))
            # A formerly isolated small piece may acquire a viable new neighbor.
            for k in affected|{j}:
                if k in records:queue(k)
            count+=1
            break
    if count:feedback.pushDebugInfo(f'{count} benachbarte Hangflächen zusammengeführt.')
    return records

def build_coverage(records,expected,crs,minimum,tolerance,run_alg,context,feedback):
    """After exact parcel clipping, simplify only inside fixed parcel/road zones."""
    grouped=defaultdict(dict)
    for i,r in enumerate(records):
        grouped[(r['parcel'],r['zone'])][i]=r
    result=[]
    protected=0;merges=0
    from .area_optimizer import simplify
    from .shared_smoothing import round_coverage
    from .coverage_topology import normalize
    for k,group in grouped.items():
        cancel(feedback)
        zone=k[1]
        if zone in (BLOCKED,NODATA):
            result.extend(group.values());protected+=len(group);continue
        # First merge small pieces to prevent unnecessary intricacy.
        before=len(group)
        group=merge_zone(group,minimum,feedback)
        merges+=before-len(group)
        footprint=union(r['g'] for r in group.values())
        if tolerance>0 and len(group)>1:
            try:
                fixed=normalize({i:r['g'] for i,r in group.items()},footprint,feedback,'Bringungszone')
                group={i:dict(group[i],g=g) for i,g in fixed.items()}
            except QgsProcessingException as e:
                cancel(feedback);feedback.pushInfo(f'Bringungszone: gemeinsame Kanten bleiben erhalten ({e}).')
            candidate=simplify(group,footprint,crs,tolerance,run_alg,context,feedback)
            # area_optimizer.simplify rejects coverage or multipart failures.
            # Its output keys match input; keep per-zone footprint fixed.
            if set(candidate)==set(group):
                if all(len(parts(r['g']))==1 for r in candidate.values()):
                    group=candidate
            # A second shared rounding step improves the residual angular edges.
            for radius in (min(tolerance,10.), min(tolerance,10.)*.5):
                try:
                    rounded=round_coverage({i:r['g'] for i,r in group.items()},radius,feedback)
                    validate(rounded.values(),footprint,'Gemeinsame Grenzen')
                    if any(len(parts(g))!=1 for g in rounded.values()):raise ValueError('Teilflächen')
                    for i,g in rounded.items():group[i]['g']=g
                    break
                except Exception:
                    cancel(feedback)
            # If rounding reduced one piece below the threshold, retry merging.
            count=len(group);group=merge_zone(group,minimum,feedback);merges+=count-len(group)
        validate([r['g'] for r in group.values()],footprint,'Bringungszone')
        result.extend(group.values())
    validate([r['g'] for r in result],expected,'Bringungsflächen')
    feedback.pushInfo(f'Flächenbildung: {merges} Kleinflächen zusammengeführt; {protected} Sperr-/NoData-Flächen unverändert; {len(result)} Ergebnisflächen.')
    return result

def attach_aoi_names(records,source_aoi,feedback):
    """Retain chosen input AOI values without imposing cadastral boundaries."""
    from .area_optimizer import prepared_engine,clipped
    fs={f.id():f for f in source_aoi.getFeatures()}
    names={str(f['GST']) for f in fs.values()}
    if len(names)==1:
        value=next(iter(names))
        for r in records:r['gst']=value
        return
    index=QgsSpatialIndex(source_aoi.getFeatures())
    for i,r in enumerate(records):
        if i%128==0:cancel(feedback)
        g=r['g'];engine=prepared_engine(g);hits=set()
        # Shared boundary alone is not an intersection with positive area.
        for j in index.intersects(g.boundingBox()):
            f=fs[j]
            if clipped(g,f.geometry(),engine).area()>1e-6:hits.add(str(f['GST']))
        if hits:r['gst']='; '.join(sorted(hits))


def attach_boundary_types(layer,lines,feedback):
    """Transfer the verified shared-edge provenance to polygon attributes.
    Only the polygon layer will be published or saved.
    """
    categories=defaultdict(set)
    for i,f in enumerate(lines.getFeatures()):
        if i%1024==0:cancel(feedback)
        for field in ('Gebiet_A','Gebiet_B'):
            v=f[field]
            if not QgsVariantUtils.isNull(v):categories[str(v)].add(str(f['Grenztyp']))
    if not layer.dataProvider().addAttributes([QgsField('Grenztypen',QVariant.String)]):
        raise QgsProcessingException('Grenztypen konnten nicht hinzugefügt werden.')
    layer.updateFields();idx=layer.fields().indexFromName('Grenztypen')
    changes={}
    for f in layer.getFeatures():
        bid=str(f['Bringungs_ID'])
        if bid not in categories:raise QgsProcessingException('Bringungsfläche ohne geprüfte Grenzkante: '+bid)
        changes[f.id()]={idx:'; '.join(sorted(categories[bid]))}
    if not layer.dataProvider().changeAttributeValues(changes):
        raise QgsProcessingException('Grenztypen konnten nicht gespeichert werden.')


def cardinal(deg):
    if deg is None:return None
    return ('N','NO','O','SO','S','SW','W','NW')[int((deg+22.5)//45)%8]

def procedure(cls,zone,dominance,avg,limit):
    if cls==0:return 'Keine Geländedaten'
    if cls==5:return 'Sperrfläche – gesondert prüfen'
    if zone==NO_ROADS:return 'Wegenetz fehlt – Verfahren offen'
    if zone==UNREACHABLE:return 'Keine Modellroute – gesondert prüfen'
    if avg is None:return 'Keine ausreichenden Rasterdaten'
    if dominance is not None and dominance<60:return 'Uneinheitliches Gelände – Verfahren gesondert prüfen'
    if cls==4:return 'Extremes Gelände – gesonderte Prüfung'
    if cls==3 or avg>limit:return 'Seilbringung gesondert prüfen'
    if cls==2:return 'Windenunterstützung / Seilbringung prüfen'
    return 'Bodengebundene Verfahren prüfen'

def to_result(records,crs,raw,slope,dem,valid,zones,route,pixel,gt,wkt,roads,labels,minimum,limit,tolerance,buffer,thresholds,natural_lookup,feedback,minwidth=10.):
    from .bringung_generalization import is_narrow
    # Sort spatially within parcel for a legible, reproducible run-local ID.
    records=sorted(records,key=lambda r:(str(r['gst']),r['parcel'],-r['g'].boundingBox().yMaximum(),r['g'].boundingBox().xMinimum(),r['zone'],r['cls']))
    layer=QgsVectorLayer('MultiPolygon','Bringungsflächen','memory');layer.setCrs(crs)
    # Compatibility with Unterabteilung: keep physical core field names.
    schema=[
        ('Bringungs_ID',QVariant.String),('GST',QVariant.String),('flaeche_ha',QVariant.Double),
        ('Gelaende_ID',QVariant.Int),('Talraum_ID',QVariant.Int),('Ruecken_ID',QVariant.Int),
        ('klasse',QVariant.Int),('betriebsklasse',QVariant.String),('Gelaendeklasse',QVariant.String),('Klasse_Anteil_pct',QVariant.Double),
        ('Hangneigung_mittel_pct',QVariant.Double),('Seehoehe_m',QVariant.Double),('Exposition',QVariant.String),
        ('Bringungs_EZG',QVariant.String),('Bringungsname',QVariant.String),('Bringungskategorie',QVariant.String),
        ('Bringungsstatus',QVariant.String),('Distanz_mittel_m',QVariant.Double),('Distanz_max_m',QVariant.Double),
        ('Bringungsrichtung',QVariant.String),('Hoehendifferenz_m',QVariant.Double),
        ('Weg_erreichbar_pct',QVariant.Double),('Wegzuordnung_pct',QVariant.Double),
        ('Distanz_innerhalb_pct',QVariant.Double),('Distanzklasse',QVariant.String),
        ('Verfahren_Pruefhinweis',QVariant.String),('Mindestfl_Status',QVariant.String),('Breiten_Status',QVariant.String),
        ('flaeche_m2',QVariant.Double),('Bergauf_pct',QVariant.Double),('Bergab_pct',QVariant.Double),
        ('Hoehengleich_pct',QVariant.Double),('Exposition_deg',QVariant.Double),('Modellzellen',QVariant.Int),
        ('DGM_Pixel_m',QVariant.Double),('Planungsdistanz_m',QVariant.Double),('Mindestflaeche_m2',QVariant.Double),
        ('Mindestbreite_m',QVariant.Double),('Route_Modell',QVariant.String),('Generalisierung_m',QVariant.Double),('Umfeld_m',QVariant.Double),
        ('Hanggrenzen_pct',QVariant.String),('Modellversion',QVariant.String)]
    layer.dataProvider().addAttributes([QgsField(n,t) for n,t in schema]);layer.updateFields()
    fs=[]
    for j,r in enumerate(records):
        f=QgsFeature(layer.fields());f.setGeometry(poly(r['g']));fs.append(f)
    # One rasterization, no per-feature repeated raster scanning.
    ids=raster_feature_ids(fs,raw.shape,gt,wkt).ravel()
    cells=np.flatnonzero(ids);order=cells[np.argsort(ids[cells],kind='stable')]
    count=np.bincount(ids[cells],minlength=len(fs)+1)
    offsets=np.cumsum(count)
    # Exposition derived from normalized locally smoothed terrain, no runoff calculation.
    smooth=local_mean(dem,valid,max(.5,2./pixel))
    if min(dem.shape)>1:
        dy,dx=np.gradient(smooth,pixel,pixel)
        aspect=(np.degrees(np.arctan2(-dx,dy))+360)%360
        aspect[(np.hypot(dx,dy)<.005)|~valid]=np.nan
    else:aspect=np.full(dem.shape,np.nan)
    rawf=raw.ravel();zflat=zones.ravel();sflat=slope.ravel();dflat=dem.ravel();aflat=aspect.ravel()
    dist=route['dist'].ravel();delta=route['delta'].ravel()
    small=0;narrow_count=0
    for j,(f,r) in enumerate(zip(fs,records),1):
        if j%128==0:cancel(feedback)
        zone=r['zone'];cls=r['cls'];area=r['g'].area()
        ix=order[offsets[j-1]:offsets[j]];n=ix.size
        # Terrain class/height describes the whole polygon; route metrics
        # still apply only to centres with its assigned original route.
        ri=ix[zflat[ix]==zone]
        if zone==BLOCKED:vi=ix[rawf[ix]==5]
        elif zone==NODATA:vi=ix[:0]
        else:vi=ix[(rawf[ix]>=1)&(rawf[ix]<=4)]
        if cls in (1,2,3,4) and vi.size:
            hist=np.bincount(rawf[vi],minlength=6);hist[0]=hist[5]=0
            if hist.max()>0:cls=max(range(1,5),key=lambda q:(hist[q],q))
        dom=pct(rawf[vi]==cls,len(vi)) if cls!=0 else None
        dr=dist[ri];good=np.isfinite(dr);rd=dr[good];dd=delta[ri][good]
        avg=mean(rd);maxd=float(rd.max()) if rd.size else None
        berg=pct(dd>1.,len(dd));tal=pct(dd< -1.,len(dd));eben=pct(np.abs(dd)<=1.,len(dd))
        direction=None
        if len(dd):
            # A mixed direction is retained rather than classifying an almost
            # equal uphill/downhill mix from the mean elevation difference.
            direction='Bergauf' if berg>=60 else 'Bergab' if tal>=60 else 'Höhengleich' if eben>=60 else 'Gemischt'
        e=zone_attributes(zone,roads)
        distclass=('Kurz' if avg<=limit/3 else 'Mittel' if avg<=2*limit/3 else 'Lang' if avg<=limit else 'Über Planungsdistanz') if avg is not None else e[3]
        reach=pct(np.isfinite(dist[ix]),n) if zone not in (NODATA,NO_ROADS) else None
        within=pct(np.isfinite(dist[ix])&(dist[ix]<=limit),n) if zone not in (NODATA,NO_ROADS) else None
        match=pct(good,n) if zone>0 else None
        ex=circular(aflat[vi])
        if area+EPS<minimum:
            small+=1
            minstatus='Geschützt – Sperre / NoData' if zone in (BLOCKED,NODATA) else 'Unter Mindestfläche – Grenzverlauf erhalten'
        else:minstatus='OK'
        if minwidth<=0:widthstatus='Nicht geprüft'
        elif zone in (BLOCKED,NODATA):widthstatus='Geschützt – Sperre / NoData'
        elif is_narrow(r['g'],minwidth):
            widthstatus='Unter Mindestbreite – Grenzverlauf erhalten';narrow_count+=1
        else:widthstatus='OK'
        f.setAttributes([
            f'BF-{j:04d}',r['gst'],area/10000.,r.get('natural_id',0),*natural_lookup.get(r.get('natural_id',0),(0,0)),cls,labels[cls],(ROMAN[cls]+' · '+labels[cls].split(': ',1)[1]) if cls else 'Keine DGM-Daten',dom,
            mean(sflat[vi]),mean(dflat[vi]),cardinal(ex),*e,avg,maxd,direction,mean(dd),
            reach,match,within,distclass,procedure(cls,zone,dom,avg,limit),minstatus,widthstatus,area,
            berg,tal,eben,ex,int(n),pixel,limit,minimum,minwidth,
            'Nur Gelände' if zone==NO_ROADS else 'Geländegewichtete 3D-Gitterroute' if roads or zone==UNREACHABLE else 'Keine Route',tolerance,buffer,' / '.join(f'{v:g}' for v in thresholds),'2.3.6'])
    if not layer.dataProvider().addFeatures(fs)[0]:raise QgsProcessingException('Bringungsflächen konnten nicht angelegt werden.')
    layer.updateExtents()
    if small:feedback.pushInfo(f'{small} Flächen unter {minimum:g} m² bleiben wegen Geländelinien, Wegzonen, Grundstücks- oder Sperrgrenzen erhalten (Mindestflächenstatus).')
    if narrow_count:feedback.pushInfo(f'{narrow_count} schmale Bringungsflächen bleiben wegen geschützter Grenzen oder fehlender geeigneter Nachbarn erhalten (Breitenstatus).')
    return layer

def symbol(color,outline=None,opacity=.71):
    opts={'color':color,'outline_style':'no'} if outline is None else {'color':color,'outline_color':outline,'outline_width':'0.12','joinstyle':'round'}
    s=QgsFillSymbol.createSimple(opts);s.setOpacity(opacity);return s

def renderer(field,values,outline=None):
    return QgsCategorizedSymbolRenderer(field,[QgsRendererCategory(v,symbol(c,outline),label) for v,label,c in values])

def style_layer(layer,labels,limit,feedback):
    from .presentation import configure_table
    configure_table(layer)
    layer.setDisplayExpression('"Bringungs_ID" || \' – \' || "Gelaendeklasse"')
    # Core columns stay visible; detailed directional fractions, model
    # parameters and technical join keys remain available but not dominant.
    config=layer.attributeTableConfig();cols=config.columns()
    hidden={'Bringungs_EZG','Gelaende_ID','Talraum_ID','Ruecken_ID','betriebsklasse','flaeche_m2','Exposition_deg','Modellzellen','DGM_Pixel_m',
            'Planungsdistanz_m','Mindestflaeche_m2','Mindestbreite_m','Route_Modell','Generalisierung_m','Umfeld_m','Hanggrenzen_pct','Modellversion','Bergauf_pct','Bergab_pct','Hoehengleich_pct',
            'Wegzuordnung_pct','Distanz_innerhalb_pct','Distanzklasse'}
    for col in cols:
        if col.name in hidden:col.hidden=True
    config.setColumns(cols);layer.setAttributeTableConfig(config)
    manager=layer.styleManager()
    current=manager.currentStyle()
    manager.renameStyle(current,'Geländeklassen')
    groups={
        'Wegerreichbarkeit':renderer('Bringungsstatus',[
            ('Weg zugeordnet (Modell)','Weg zugeordnet','#79a487'),
            (STATUS[UNREACHABLE],'Kein Weg erreichbar','#cb947b'),
            (STATUS[NO_ROADS],'Ohne Wegenetz','#b7b7ae'),
            (STATUS[BLOCKED],'Felsband / Sperre',COLORS[5]),
            (STATUS[NODATA],'Keine DGM-Daten',COLORS[0])]),
        'Bringungsdistanz':renderer('Distanzklasse',[
            ('Kurz',f'Bis {limit/3:g} m','#8ab79b'),('Mittel',f'Bis {2*limit/3:g} m','#b6c68b'),
            ('Lang',f'Bis {limit:g} m','#dfbe7c'),('Über Planungsdistanz',f'Über {limit:g} m','#c17b60'),
            (STATUS[NO_ROADS],'Ohne Wegenetz','#b7b7ae'),(STATUS[UNREACHABLE],'Kein Weg erreichbar','#d6a5a0'),
            (STATUS[BLOCKED],'Felsband / Sperre',COLORS[5]),(STATUS[NODATA],'Keine DGM-Daten',COLORS[0]),
            ('Weg zugeordnet (Modell)','Ohne Rasterdistanz','#b7b7ae')]),
        'Bringungsrichtung':renderer("coalesce(\"Bringungsrichtung\", \"Bringungsstatus\")",[
            ('Bergauf','Bergauf','#c78966'),('Bergab','Bergab','#719bb7'),('Höhengleich','Höhengleich','#85ad83'),
            ('Gemischt','Gemischt','#dfc88d'),(STATUS[NO_ROADS],'Ohne Wegenetz','#b7b7ae'),
            (STATUS[UNREACHABLE],'Kein Weg erreichbar','#d6a5a0'),(STATUS[BLOCKED],'Felsband / Sperre',COLORS[5]),
            (STATUS[NODATA],'Keine DGM-Daten',COLORS[0]),('Weg zugeordnet (Modell)','Ohne Rasterrichtung','#b7b7ae')])
    }
    # Stable, muted colors per actual road ID, not per polygon.
    palette=('#7b9d91','#91a3bd','#c7aa77','#a6b27f','#b58f99','#859caa','#bcae8c','#9e9ab5')
    way_values={}
    for f in layer.getFeatures():
        v=str(f['Bringungs_EZG'])
        if v.startswith('Weg-EZG '):
            n=int(v.split()[-1]);name=f['Bringungsname']
            way_values[v]=(v,f'{name} ({n})' if not QgsVariantUtils.isNull(name) else f'Weg {n}',palette[(n-1)%len(palette)])
        else:
            c={'Felsband':COLORS[5],'Keine DGM-Daten':COLORS[0],'Kein erreichbarer Weg':'#d6a5a0','Ohne Wegenetz':'#b7b7ae'}[v]
            way_values[v]=(v,v,c)
    groups['Wegzuordnung']=renderer('Bringungs_EZG',list(way_values.values()),'#6c716a')
    # Primary polygon result: subtle fill plus readable real shared boundary.
    # One polygon layer is sufficient even over a dark orthophoto.
    def planning_symbol(color,opacity=.55):
        fill=QColor(color);fill.setAlphaF(opacity)
        s=QgsFillSymbol.createSimple({'color':fill.name(QColor.NameFormat.HexArgb),'outline_color':'#40534c','outline_width':'0.30','joinstyle':'round'})
        s.symbolLayer(0).setColor(fill)
        s.appendSymbolLayer(QgsSimpleFillSymbolLayer.create({'style':'no','outline_color':'#f1efe6','outline_width':'0.10','joinstyle':'round'}))
        return s
    groups['Geländeklassen']=QgsCategorizedSymbolRenderer('klasse',[
        QgsRendererCategory(i,planning_symbol(COLORS[i],.67 if i==5 else .50),labels[i]) for i in (1,2,3,4,5,0)])
    units=[]
    for f in layer.getFeatures():
        bid=str(f['Bringungs_ID'])
        status=str(f['Bringungsstatus'])
        color='#806482' if status==STATUS[BLOCKED] else '#c6c6c6' if status==STATUS[NODATA] else palette[(len(units))%len(palette)]
        units.append(QgsRendererCategory(bid,planning_symbol(color,.38),bid))
    groups['Bringungsgebiete']=QgsCategorizedSymbolRenderer('Bringungs_ID',units)
    # QGIS's style manager persists styles within the project, and the same
    # named styles are saved to the GeoPackage layer_styles metadata table.
    for name,r in groups.items():
        if name=='Geländeklassen':continue
        layer.setRenderer(r)
        style=QgsMapLayerStyle();style.readFromLayer(layer)
        if not manager.addStyle(name,style):feedback.pushWarning(f'Projektstil {name} konnte nicht angelegt werden.')
        err=layer.saveStyleToDatabase(name,'Waldschätzung: '+name,False,'')
        if err:feedback.pushWarning(f'Stil {name} konnte nicht im GeoPackage gespeichert werden: {err}')
    layer.setRenderer(groups['Geländeklassen'])
    err=layer.saveStyleToDatabase('Geländeklassen','Waldschätzung: Standardkarte und alternative Stile',True,'')
    if err:feedback.pushWarning('Standardstil konnte nicht gespeichert werden: '+str(err))
    # Retain clean XML snapshots so the result provider can be reopened
    # after SQLite style writes (older GDAL/OGR handles can be stale).
    return {name:manager.style(name).xmlData() for name in manager.styles()}

def restore_styles(layer,styles):
    manager=layer.styleManager()
    manager.renameStyle(manager.currentStyle(),'Geländeklassen')
    for name,xml in styles.items():
        style=QgsMapLayerStyle(xml)
        if name=='Geländeklassen':
            if not style.isValid():raise QgsProcessingException('Standardkartenstil ungültig.')
            style.writeToLayer(layer);continue
        if not style.isValid() or not manager.addStyle(name,style):
            raise QgsProcessingException('Gespeicherter Kartenstil konnte nicht wiederhergestellt werden: '+name)

def publish(layer,context,feedback):
    from .result_storage import verify_permanent,path_only
    verify_permanent(layer,context);project=context.project()
    if project is None:return
    root=project.layerTreeRoot()
    names={'Bringungsgrenzen','Bringungsflächen','Bringungseinheiten','Hangneigungsklassen','Wege-Einzugsgebiete','Wegenetzanalyse','Wegkandidaten','Wegsuchbereiche','Lagerplatzkandidaten'}
    def older(n):
        previous_layer=n.layer()
        if not previous_layer or previous_layer.providerType()!='ogr':return False
        src=previous_layer.source();table=src.split('|layername=',1)[-1].split('|',1)[0] if '|layername=' in src else ''
        return table in names and re.fullmatch(r'Bringung(?:_\d+)?\.gpkg',os.path.basename(path_only(src)),re.I) is not None
    roots=[n for n in root.findLayers() if older(n) and n.parent()==root]
    groups=[g for g in root.children() if hasattr(g,'findGroups') and g.customProperty('waldschaetzung/bringung',False)]
    if roots or groups:
        archive=next((g for g in root.children() if hasattr(g,'findGroups') and g.customProperty('waldschaetzung/bringung_archive',False)),None)
        if archive is None:
            archive=root.insertGroup(0,'Frühere Bringungsergebnisse')
            archive.setCustomProperty('waldschaetzung/bringung_archive',True)
        for node in groups+roots:
            clone=node.clone();archive.addChildNode(clone);root.removeChildNode(node)
            clone.setItemVisibilityChecked(False);clone.setExpanded(False)
        archive.setItemVisibilityChecked(False);archive.setExpanded(False)
    for n in root.findLayers():
        if older(n):n.setItemVisibilityChecked(False)
    layer.setName('Bringung')
    project.addMapLayer(layer,False)
    node=root.insertLayer(0,layer)
    node.setItemVisibilityChecked(True);node.setExpanded(False)
