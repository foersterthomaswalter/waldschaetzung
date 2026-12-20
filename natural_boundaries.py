"""Coarse topographic drainage/divide regions and actual shared polygon boundaries.

Natural features from DGM are model suggestions, not mapped streams or barriers.
Only pronounced, sufficiently supported drainage/ridge axes generate half-basins.
"""
from collections import defaultdict
import heapq,math
import numpy as np
from scipy import ndimage
from osgeo import gdal
from qgis.PyQt.QtCore import QVariant
from qgis.core import (QgsFeature,QgsField,QgsGeometry,QgsVectorLayer,QgsSpatialIndex,
    QgsCoordinateTransform,QgsFeatureRequest,QgsWkbTypes,QgsProcessingException,QgsPointXY,
    QgsLineSymbol,QgsSimpleLineSymbolLayer,QgsRendererCategory,QgsCategorizedSymbolRenderer)
from .bringung_model import NEIGHBORS,legal,cancel,mem_raster,BLOCKED,NODATA
from .terrain_planning import local_mean
from .area_optimizer import union,parts,validate,EPS
from .forest_metrics import poly,get_layer

def d8(surface,valid,feedback):
    """Priority-flood + steepest D8, restricted to valid connected terrain."""
    nr,nc=surface.shape
    filled=np.where(valid,surface,np.inf).astype(np.float64)
    visited=~valid.copy()
    edge=valid&~ndimage.binary_erosion(valid,structure=np.ones((3,3),bool),border_value=0)
    rr,cc=np.where(edge);visited[rr,cc]=True
    heap=[(float(filled[r,c]),int(r),int(c)) for r,c in zip(rr,cc)];heapq.heapify(heap)
    n=0
    while heap:
        h,r,c=heapq.heappop(heap);n+=1
        if n%8192==0:cancel(feedback)
        for dr,dc in NEIGHBORS:
            y,x=r+dr,c+dc
            if 0<=y<nr and 0<=x<nc and not visited[y,x] and legal(valid,r,c,y,x):
                visited[y,x]=True
                if filled[y,x]<=h:filled[y,x]=h+1e-5
                heapq.heappush(heap,(float(filled[y,x]),y,x))
    receivers=np.arange(nr*nc,dtype=np.int32).reshape(surface.shape)
    best=np.zeros(surface.shape,np.float32)
    for dr,dc in NEIGHBORS:
        r0,r1=max(0,-dr),min(nr,nr-dr);c0,c1=max(0,-dc),min(nc,nc-dc)
        a=(slice(r0,r1),slice(c0,c1));b=(slice(r0+dr,r1+dr),slice(c0+dc,c1+dc))
        ok=valid[a]&valid[b]
        if dr and dc:ok &= valid[r0:r1,c0+dc:c1+dc]&valid[r0+dr:r1+dr,c0:c1]
        grade=np.zeros(ok.shape,np.float64)
        np.subtract(filled[a],filled[b],out=grade,where=ok);grade/=math.hypot(dr,dc)
        better=ok&(grade>best[a]);best[a][better]=grade[better]
        dest=np.arange(r0+dr,r1+dr,dtype=np.int32)[:,None]*nc+np.arange(c0+dc,c1+dc,dtype=np.int32)[None,:]
        receivers[a][better]=dest[better]
    cells=np.flatnonzero(valid.ravel())
    order=cells[np.argsort(filled.ravel()[cells],kind='stable')[::-1]]
    receiver=receivers.ravel()
    acc=np.zeros(surface.size,np.int32);acc[cells]=1
    for i,u in enumerate(order):
        if i%16384==0:cancel(feedback)
        v=receiver[u]
        if v!=u:acc[v]+=acc[u]
    return receiver,order,acc

def half_basins(surface,valid,pixel,area,feedback):
    """Identify supported channels, then divide their contributing areas
    by side of axis. Background without pronounced axes remains unsplit."""
    if not valid.any():return np.zeros(surface.shape,np.int32),0
    nr,nc=surface.shape
    receiver,order,acc=d8(surface,valid,feedback)
    # Valley concavity at a terrain scale instead of class threshold edges:
    # a plane has no local relief contrast in its interior.
    tpi=surface-local_mean(surface,valid,max(1.,12./pixel))
    interior=ndimage.distance_transform_edt(np.pad(valid,1,constant_values=False),sampling=pixel)[1:-1,1:-1]>24.
    core=(tpi<-.35)&interior
    # Verify a cross-valley profile as well. A slope at the edge of a
    # clipped raster can exhibit a spurious residual despite being planar.
    # Both transverse shoulders must rise above the axis; on the inverted
    # DGM this requires both sides to fall away from the mapped ridge.
    rr,cc=np.where(core)
    idx=rr*nc+cc;dest=receiver[idx]
    dr=dest//nc-rr;dc=dest%nc-cc
    norm=np.hypot(dr,dc)
    nrml_r=np.divide(-dc,norm,out=np.zeros_like(norm),where=norm>0)
    nrml_c=np.divide(dr,norm,out=np.zeros_like(norm),where=norm>0)
    center=surface[rr,cc]
    supported=np.zeros(rr.shape,bool)
    for width in (max(5.,pixel*2),max(9.,pixel*3)):
        step=width/pixel
        a=ndimage.map_coordinates(surface,[rr+nrml_r*step,cc+nrml_c*step],order=1,mode='constant',cval=np.nan,prefilter=False)
        b=ndimage.map_coordinates(surface,[rr-nrml_r*step,cc-nrml_c*step],order=1,mode='constant',cval=np.nan,prefilter=False)
        supported |= (norm>0)&((a-center)>.10)&((b-center)>.10)&((a+b)*.5-center>.25)
    core[rr,cc]=supported
    profile=core.ravel()
    stream=profile&(acc>=max(5,int(math.ceil(area/(pixel*pixel)))))
    # Accumulation is a confirmation of a major feature, not the location
    # where a ridge/valley begins. Extend its axis along the verified profile
    # upstream and downstream; otherwise a watershed would abruptly turn
    # sideways at the artificial accumulation threshold.
    parents=np.full(surface.size,-1,np.int32)
    for u0 in np.flatnonzero(profile):
        u=int(u0);v=int(receiver[u])
        if u!=v and profile[v] and (parents[v]<0 or acc[u]>acc[parents[v]]):
            parents[v]=u
    for i,u0 in enumerate(order):
        if i%16384==0:cancel(feedback)
        u=int(u0);v=int(receiver[u])
        if stream[u] and profile[v]:stream[v]=True
    for i,v0 in enumerate(order[::-1]):
        if i%16384==0:cancel(feedback)
        v=int(v0);u=int(parents[v])
        if stream[v] and u>=0:stream[u]=True
    sid=np.zeros(surface.size,np.int32)
    upstream=np.zeros(surface.size,np.int16)
    cells=np.flatnonzero(stream)
    for u in cells:
        v=receiver[u]
        if u!=v and stream[v]:upstream[v]+=1
    # Trace continuous reaches between confluences. Discard short signatures.
    minlen=max(15.,min(40.,math.sqrt(area)*.2))
    examined=np.zeros(surface.size,bool);rid=0
    for u0 in order:
        if not stream[u0] or examined[u0]:continue
        u=int(u0);path=[];length=0.
        while stream[u] and not examined[u]:
            examined[u]=True;path.append(u)
            v=int(receiver[u])
            if v==u or not stream[v] or upstream[v]>1:break
            length+=pixel*math.hypot(v//nc-u//nc,v%nc-u%nc);u=v
        if length>=minlen and len(path)>=3:
            rid+=1;sid[path]=rid
    # For reliable local direction use the downstream flow vector of the
    # channel contact. Incoming raster cell side defines its half-basin.
    labels=np.zeros(surface.size,np.int32);labels[valid.ravel()]=1
    ss=np.flatnonzero(sid)
    labels[ss]=sid[ss]*2+2
    for i,u0 in enumerate(order[::-1]):
        if i%16384==0:cancel(feedback)
        u=int(u0);v=int(receiver[u])
        if sid[u] or v==u:continue
        if sid[v]:
            w=int(receiver[v])
            # cross product using row/column coordinates is only a side
            # identifier; no geographic claim about left/right bank.
            dy=w//nc-v//nc;dx=w%nc-v%nc
            cy=u//nc-v//nc;cx=u%nc-v%nc
            labels[u]=sid[v]*2+2+int(dx*cy-dy*cx<0)
        else:labels[u]=labels[v]
    return labels.reshape(surface.shape),rid

def natural_units(dem,valid,raw,pixel,area,gt,wkt,feedback):
    """Valley basins in original relief, ridge half-basins in inverted relief.
    Coarsen composite units; never use hydrological basins as road reachability."""
    valid=valid&(raw>=1)&(raw<=4)
    if not valid.any():
        return np.zeros(dem.shape,np.int32),{0:(0,0)}
    smooth=local_mean(dem,valid,max(.5,2.5/pixel))
    valley,nval=half_basins(smooth,valid,pixel,area,feedback)
    ridge,nridge=half_basins(-smooth,valid,pixel,area,feedback)
    pairs,inv=np.unique(np.stack((valley.ravel(),ridge.ravel()),axis=1),axis=0,return_inverse=True)
    codes=(inv.reshape(dem.shape)+1).astype(np.int32)
    lookup={i+1:(int(v),int(r)) for i,(v,r) in enumerate(pairs)}
    # Half-basin mosaic is pared down at the terrain scale, not every cell.
    minpix=max(1,int(area/(pixel**2)*.35))
    mask=mem_raster(valid.astype(np.uint8),gt,wkt,gdal.GDT_Byte)
    src=mem_raster(codes,gt,wkt);dst=mem_raster(codes,gt,wkt)
    if gdal.SieveFilter(src.GetRasterBand(1),mask.GetRasterBand(1),dst.GetRasterBand(1),minpix,4)!=0:
        raise QgsProcessingException('Geländeeinheiten konnten nicht bereinigt werden.')
    out=dst.ReadAsArray().astype(np.int32);out[~valid]=0;lookup[0]=(0,0)
    # Never reassign a valid cell to the masked no-data code.
    bad=valid&np.isin(out,[k for k,v in lookup.items() if v==(0,0)])
    out[bad]=codes[bad]
    feedback.pushInfo(f'Natürliche Geländeformen: {nval} ausgeprägte Tiefenlinienabschnitte, {nridge} Rückenabschnitte; {len(np.unique(out[valid]))} Geländecodes nach Beruhigung.')
    return out,lookup

def smooth_road_divides(records,expected,crs,tolerance,run_alg,context,feedback):
    """Generalize common internal reachable-zone boundaries, never the outer
    reachable boundary, barriers, or AOI. Model grid and original routes stay
    unchanged; statistics later use only cells assigned to the matching road."""
    if tolerance<=0:return records
    from .area_optimizer import simplify
    from .shared_smoothing import round_coverage
    from .coverage_topology import normalize
    grouped=defaultdict(dict)
    for i,r in enumerate(records):
        if r['zone']>0:grouped[r['parcel']][i]=r
    result=list(records)
    for group in grouped.values():
        cancel(feedback)
        if len({r['zone'] for r in group.values()})<2:continue
        footprint=union(r['g'] for r in group.values())
        original={i:r['g'] for i,r in group.items()}
        try:
            fixed=normalize(original,footprint,feedback,'Weg-Einzugsgebiete')
            group={i:dict(group[i],g=g) for i,g in fixed.items()}
        except QgsProcessingException as e:
            cancel(feedback);feedback.pushInfo(f'Weg-Einzugsgebiete: gemeinsame Kanten bleiben erhalten ({e}).')
        accepted=None
        for frac in (1.,.5,.25):
            tol=tolerance*frac
            candidate=simplify(group,footprint,crs,tol,run_alg,context,feedback)
            for radius in (min(tol,10.), min(tol,10.)*.5):
                try:
                    rounded=round_coverage({i:r['g'] for i,r in candidate.items()},radius,feedback)
                    validate(rounded.values(),footprint,'Weg-Einzugsgebietsgrenzen')
                    if any(len(parts(g))!=1 for g in rounded.values()):raise ValueError('Mehrteilige Fläche')
                    candidate={i:dict(candidate[i],g=g) for i,g in rounded.items()}
                    break
                except Exception:
                    cancel(feedback)
            if not any(original[i].symDifference(r['g']).area()>max(25.,original[i].area()*.12) for i,r in candidate.items()):
                accepted=candidate;break
        if accepted is None:
            feedback.pushInfo('Wegzonengrenzen: zu starke Flächenverschiebung – ursprüngliche Grenzen erhalten.')
            continue
        candidate=accepted
        for i,r in candidate.items():result[i]=r
    validate([r['g'] for r in result],expected,'Bringungsflächen nach gemeinsamer Wegzonen-Generalisierung')
    return result

def input_lines(layers,crs,context,extent,feedback):
    """Transform existing mapped natural lines exactly, without rasterization."""
    geoms=[]
    if not layers:return QgsGeometry()
    for layer in layers:
        tr1=QgsCoordinateTransform(crs,layer.crs(),context.transformContext())
        tr2=QgsCoordinateTransform(layer.crs(),crs,context.transformContext())
        r=tr1.transformBoundingBox(extent)
        for i,f in enumerate(layer.getFeatures(QgsFeatureRequest().setFilterRect(r))):
            if i%1024==0:cancel(feedback)
            if not f.hasGeometry():continue
            g=QgsGeometry(f.geometry())
            if not g.isGeosValid():g=g.makeValid()
            if g.isEmpty():continue
            if g.transform(tr2)!=0:raise QgsProcessingException('Natürliche Grenzlinie konnte nicht transformiert werden.')
            for p in line_parts(g):
                if p.length()>EPS:geoms.append(p)
    return union(geoms)

def line_parts(g):
    if g.isNull() or g.isEmpty():return []
    if g.type()==QgsWkbTypes.GeometryType.LineGeometry and not g.isMultipart():return [g]
    out=[]
    for p in g.asGeometryCollection():
        if p.type()==QgsWkbTypes.GeometryType.LineGeometry:
            if p.isMultipart():out.extend(line_parts(p))
            elif p.length()>EPS:out.append(p)
    return out

def split_exact(records,natural,roads,crs,context,feedback,run_alg,expected):
    """Split at real mapped lines AFTER cleanup. No forced extensions;
    open/dangling lines which do not divide a polygon create no new unit."""
    # Polygonize fully noded linework per existing area. Unlike sequential
    # split-with-lines, this also handles intersecting/branching input axes
    # whose fragments meet at junctions. Dangles cannot form a new polygon.
    segments=line_parts(natural)+line_parts(roads)
    if not segments:return records
    index=QgsSpatialIndex()
    for i,g in enumerate(segments):
        f=QgsFeature(i);f.setGeometry(g);index.addFeature(f)
    result=[]
    for i,r in enumerate(records):
        if i%64==0:cancel(feedback)
        g=r['g']
        if r['zone'] in (BLOCKED,NODATA):
            result.append(r);continue
        clipped=[]
        for j in index.intersects(g.boundingBox()):
            if g.intersects(segments[j]):clipped.extend(line_parts(g.intersection(segments[j])))
        if not clipped:
            result.append(r);continue
        linework=union([QgsGeometry(g.constGet().boundary())]+clipped)
        faces=QgsGeometry.polygonize(line_parts(linework))
        # Polygonization can also generate a face filling a polygon's hole;
        # use point-on-surface membership, then verify the exact original area.
        pp=[p for p in parts(faces) if g.contains(p.pointOnSurface())]
        if not pp:
            raise QgsProcessingException('Vorhandene Trennlinien konnten nicht topologisch eingebunden werden.')
        validate(pp,g,'Vorhandene Trennlinien in Bringungsfläche')
        result.extend(dict(r,g=p) for p in pp)
    validate([r['g'] for r in result],expected,'Exakte Trennlinien')
    feedback.pushInfo(f'Genau übernommene Forstwege/natürliche Grenzlinien: {len(result)-len(records)} zusätzliche zusammenhängende Flächen.')
    return result

TYPES=[
 ('Natürliche Grenze – Eingabe','#166b54','solid',.62),
 ('Forstweg – Trennlinie','#875d3b','solid',.54),
 ('Weg-Einzugsgebietsgrenze','#246298','solid',.65),
 ('Geländerücken – DGM','#50683e','solid',.57),
 ('Tiefenlinie – DGM','#297f83','dash',.54),
 ('Natürliche Geländegrenze – DGM','#50683e','dash',.54),
 ('Felsband / Sperre','#855087','solid',.74),
 ('Erreichbarkeitsgrenze','#aa6350','dash',.55),
 ('DGM-Datengrenze','#888888','dash',.42),
 ('Grundstücksgrenze','#888888','dot',.40),
 ('Untersuchungsgrenze','#777777','dash',.32)]
def boundary_layer(areas,expected,natural,roads,crs,feedback,parcel_boundaries=True):
    """Every internal shared edge once, with explicit provenance and adjacent IDs.
    No invented detached lines. Polygon and line outputs match geometrically."""
    fs={f.id():f for f in areas.getFeatures()}
    from .coverage_topology import check_edges,segment
    geoms={i:f.geometry() for i,f in fs.items()}
    try:
        edges=check_edges(geoms,expected,feedback)
    except ValueError as e:
        raise QgsProcessingException(f'Grenzlinienprüfung: {e}')
    nat_buffer=natural.buffer(.05,3) if not natural.isNull() and not natural.isEmpty() else QgsGeometry()
    road_buffer=roads.buffer(.05,3) if not roads.isNull() and not roads.isEmpty() else QgsGeometry()
    nat_engine=QgsGeometry.createGeometryEngine(nat_buffer.constGet()) if not nat_buffer.isEmpty() else None
    road_engine=QgsGeometry.createGeometryEngine(road_buffer.constGet()) if not road_buffer.isEmpty() else None
    for engine in (nat_engine,road_engine):
        if engine:engine.prepareGeometry()
    result=QgsVectorLayer('MultiLineString','Bringungsgrenzen','memory');result.setCrs(crs)
    result.dataProvider().addAttributes([QgsField('Grenztyp',QVariant.String),QgsField('Grenzgrund',QVariant.String),
        QgsField('Gebiet_A',QVariant.String),QgsField('Gebiet_B',QVariant.String),QgsField('Laenge_m',QVariant.Double)])
    result.updateFields();batch=[];grouped=defaultdict(list)
    def reason(a,b):
        x,y=str(a['Bringungs_EZG']),str(b['Bringungs_EZG'])
        v1,v2=int(a['Talraum_ID']),int(b['Talraum_ID'])
        r1,r2=int(a['Ruecken_ID']),int(b['Ruecken_ID'])
        if 'Felsband' in (x,y):return 'Felsband / Sperre','Grenze einer festen Sperrfläche im Auswerteraster'
        if 'Keine DGM-Daten' in (x,y):return 'DGM-Datengrenze','Grenze fehlender DGM-Daten'
        if 'Kein erreichbarer Weg' in (x,y) and x!=y:return 'Erreichbarkeitsgrenze','Grenze erreichbarer und nicht erreichbarer Modellflächen'
        if x!=y:return 'Weg-Einzugsgebietsgrenze','Unterschiedliche zugeordnete Eingabewege'
        if r1!=r2 and r1>=4 and r2>=4 and r1//2==r2//2:return 'Geländerücken – DGM','Beidseitige Geländeeinheiten eines modellierten Rückens'
        if v1!=v2 and v1>=4 and v2>=4 and v1//2==v2//2:return 'Tiefenlinie – DGM','Beidseitige Geländeeinheiten einer modellierten Tiefenlinie'
        if int(a['Gelaende_ID'])!=int(b['Gelaende_ID']):return 'Natürliche Geländegrenze – DGM','Grenze unterschiedlicher großräumiger Gelände-/Einzugseinheiten'
        if parcel_boundaries and str(a['GST'])!=str(b['GST']):return 'Grundstücksgrenze','Zusätzlich beibehaltene Grundstücksgrenze'
        return 'Natürliche Geländegrenze – DGM','Grenze getrennter Gelände- oder Wegteilflächen'
    # Build linework directly from the ring edges of the normalized
    # polygons. Each undirected edge exists once, with one or two owners.
    # Do not intersect separate floating-point lines or cut at buffers:
    # these operations can introduce small inconsistent line fragments.
    for k,(edge,owners) in enumerate(edges.items()):
        if k%1024==0:cancel(feedback)
        ids=sorted(owners);a=fs[ids[0]]
        if len(ids)==1:
            typ='Untersuchungsgrenze';why='Außengrenze des Untersuchungsgebiets';b=None
        else:
            b=fs[ids[1]]
            typ,why=reason(a,b)
            if typ not in ('Felsband / Sperre','DGM-Datengrenze'):
                g=segment(edge)
                for engine,t,w in ((nat_engine,'Natürliche Grenze – Eingabe','Übernommene vorhandene natürliche Trennlinie'),
                    (road_engine,'Forstweg – Trennlinie','Tatsächlicher Eingabeweg trennt Flächen')):
                    if engine and engine.contains(g.constGet()):
                        why=w+('; zusätzlich '+why if typ=='Weg-Einzugsgebietsgrenze' else '')
                        typ=t;break
        grouped[(typ,why,a['Bringungs_ID'],b['Bringungs_ID'] if b is not None else None)].append(edge)
    total=0.
    for (typ,why,a,b),ee in grouped.items():
        ll=QgsGeometry.fromMultiPolylineXY([[QgsPointXY(*p) for p in e] for e in ee])
        merged=ll.mergeLines()
        if merged.isEmpty():merged=ll
        if not merged.isMultipart():merged.convertToMultiType()
        if not merged.isGeosValid() or abs(merged.length()-ll.length())>.00001:
            # MergeLines is cosmetic. Fall back only to the same exact edges.
            merged=ll
        f=QgsFeature(result.fields());f.setGeometry(merged)
        f.setAttributes([typ,why,a,b,merged.length()]);batch.append(f)
        total+=merged.length()
    if not result.dataProvider().addFeatures(batch)[0]:raise QgsProcessingException('Bringungsgrenzen konnten nicht angelegt werden.')
    result.updateExtents()
    original=sum(math.hypot(e[0][0]-e[1][0],e[0][1]-e[1][1]) for e in edges)
    # Verify both unique edge length and exported geometries. This is a true
    # completeness test independent of pairwise floating-point intersection.
    if abs(total-original)>.005:
        raise QgsProcessingException(f'Grenzlinienprüfung: Längendifferenz {abs(total-original):.6f} m.')
    exported=union(f.geometry() for f in result.getFeatures())
    want=union(QgsGeometry(g.constGet().boundary()) for g in geoms.values())
    if abs(exported.length()-want.length())>.005 or abs(total-exported.length())>.005:
        raise QgsProcessingException('Grenzlinienprüfung: gemeinsame Kanten sind nicht vollständig oder doppelt.')
    feedback.pushInfo(f'{result.featureCount()} Bringungsgrenzen aus den tatsächlichen Flächenkanten abgeleitet.')
    return result

def style_boundaries(layer,feedback):
    from .presentation import configure_table,save_default_style
    configure_table(layer)
    categories=[]
    for typ,color,style,width in TYPES:
        s=QgsLineSymbol.createSimple({'line_color':'#f6f3eb','line_width':str(width+.35),'line_style':style,'capstyle':'round','joinstyle':'round'})
        s.appendSymbolLayer(QgsSimpleLineSymbolLayer.create({'line_color':color,'line_width':str(width),'line_style':style,'capstyle':'round','joinstyle':'round'}))
        if typ=='Untersuchungsgrenze':s.setOpacity(.64)
        categories.append(QgsRendererCategory(typ,s,typ))
    layer.setRenderer(QgsCategorizedSymbolRenderer('Grenztyp',categories))
    layer.setDisplayExpression('"Grenztyp" || \' – \' || "Grenzgrund"')
    save_default_style(layer,feedback)
