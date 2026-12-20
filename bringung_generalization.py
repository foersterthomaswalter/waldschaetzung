"""Cartographic cleanup of the validated coverage, not of the routing raster."""
from collections import defaultdict, Counter
import math
import numpy as np
from qgis.core import QgsFeature,QgsGeometry,QgsPointXY,QgsSpatialIndex,QgsProcessingException
from .area_optimizer import union,parts,validate,CHECK,EPS
from .coverage_topology import normalize,normalize_records,polygon_edges,check_edges
from .bringung_model import BLOCKED,NODATA,UNREACHABLE,cancel
from .forest_metrics import poly
from .shared_smoothing import round_line
from .terrain_planning import raster_feature_ids

def shape_width(g):
    # A long narrow rectangle has effective width close to its true width.
    return 2*g.area()/max(g.length(),EPS)

def is_narrow(g,width):
    if width<=0:return False
    if shape_width(g) < .57*width:return True
    # Inward buffer distinguishes long bands from compact polygons.
    return g.buffer(-width*.5,5).isEmpty()

def compatible(a,b):
    if a['parcel']!=b['parcel']:return False
    za,zb=a['zone'],b['zone']
    if za in (BLOCKED,NODATA) or zb in (BLOCKED,NODATA):return False
    return za==zb or (za>0 and zb>0)

def merge_ribbons(records,expected,known,minimum,width,feedback):
    """Merge small/narrow non-rock pieces along model boundaries, never mapped
    linear dividers, parcel boundaries, reachability boundaries or barriers.
    Crossing two reachable model catchments is limited to narrow fragments.
    Input routing and actual zone-cell statistics are never altered.
    """
    if width<=0 and minimum<=0:return records
    records=normalize_records(records,expected,feedback,'Teilflächenbereinigung')
    rr={i:dict(r,natural_area=Counter({r.get('natural_id',0):r['g'].area()}),class_area=Counter({r['cls']:r['g'].area()})) for i,r in enumerate(records)};ix=QgsSpatialIndex()
    def f(i,g):
        t=QgsFeature(i);t.setGeometry(g);return t
    for i,r in rr.items():ix.addFeature(f(i,r['g']))
    protected=known.buffer(.05,3) if not known.isEmpty() else QgsGeometry()
    count=0;cross=0
    # Retry only in a changing neighborhood. No deletion of features without
    # a valid positive-length adjacent merge; no multipart bridge at a point.
    blocked=set();width_cache={}
    while True:
        cancel(feedback)
        todo=[]
        for i,r in rr.items():
            if i in blocked or r['zone'] in (BLOCKED,NODATA):continue
            g=r['g']
            if i not in width_cache:width_cache[i]=is_narrow(g,width)
            narrow=width_cache[i]
            if narrow or g.area()+EPS<minimum:todo.append((g.area(),i,narrow))
        if not todo:break
        area,i,narrow=min(todo);a=rr[i];ga=a['g'];ba=QgsGeometry(ga.constGet().boundary())
        opts=[]
        for j in ix.intersects(ga.boundingBox()):
            if j==i or j not in rr:continue
            b=rr[j];gb=b['g']
            if not compatible(a,b):continue
            same=a['zone']==b['zone']
            # Real slivers only across model catchment boundaries, never
            # wholesale reassignment of a sizeable legitimate catchment.
            if not same and (not narrow or gb.area()<max(2*area,minimum) or area>max(minimum,gb.area()*.12)):continue
            bg=QgsGeometry(gb.constGet().boundary());edge=ba.intersection(bg)
            shared=edge.length()
            if shared<=EPS:continue
            if not protected.isEmpty() and edge.intersection(protected).length()>.25:continue
            g=poly(ga.combine(gb))
            if len(parts(g))!=1 or not g.isGeosValid() or abs(g.area()-area-gb.area())>CHECK:continue
            # A very short attachment should not turn a compact neighboring
            # unit into a long thin appendage.
            if shared<min(width*.5,ga.length()*.10) and narrow:continue
            # Prefer long common border, same road, same terrain and compact result.
            # Cross-zone merges limited by size above; the recipient must improve shape.
            compact=4*math.pi*g.area()/max(g.length()**2,EPS)
            improvement=(ga.length()+gb.length()-g.length())/max(ga.length(),EPS)
            if narrow and not same and shape_width(g)<shape_width(gb)*.80:continue
            score=4*shared/max(ga.length(),EPS)+1.2*same+.5*(a.get('natural_id')==b.get('natural_id'))+compact+improvement
            opts.append((int(same),score,shared,gb.area(),-j,j,g))
        if not opts:
            blocked.add(i);continue
        *_,j,g=max(opts,key=lambda x:x[:5]);b=rr[j]
        affected=set(ix.intersects(ga.boundingBox()))|set(ix.intersects(b['g'].boundingBox()))
        ix.deleteFeature(f(i,ga));ix.deleteFeature(f(j,b['g']))
        natur=a.get('natural_area',Counter())+b.get('natural_area',Counter())
        # Preserve dominant existing terrain ID and recipient zone.
        if a['zone']!=b['zone']:cross+=1
        nat=max(natur,key=lambda k:(natur[k],-k)) if natur else b.get('natural_id',0)
        classes=a['class_area']+b['class_area']
        cls=max(classes,key=lambda k:(classes[k],k))
        rr[j]=dict(b,g=g,natural_id=nat,natural_area=natur,class_area=classes,cls=cls,merged=a['merged']+b['merged'])
        del rr[i];ix.addFeature(f(j,g));blocked.difference_update(affected|{j});width_cache.pop(i,None);width_cache.pop(j,None);count+=1
    result=list(rr.values())
    validate([r['g'] for r in result],expected,'Bereinigte Bringungsflächen')
    if count:feedback.pushInfo(f'Formbereinigung: {count} kleine/schmale Teilflächen zusammengeführt (davon {cross} über kleinräumige modellierte Wegegrenzen).')
    return result

def _chains(edges):
    """Trace edges by owner pair; all junctions in the full graph are fixed."""
    at=defaultdict(list)
    for e in edges:
        for p in e:at[p].append(e)
    visited=set()
    for e in edges:
        if e in visited:continue
        owner=edges[e]
        # Extend both ways through degree-two vertices where ownership agrees.
        visited.add(e);chain=[e[0],e[1]]
        for end in (1,0):
            if end==0:chain.reverse()
            while chain[0]!=chain[-1]:
                p=chain[-1]
                if len(at[p])!=2:break
                nxt=next((x for x in at[p] if x not in visited and edges[x]==owner),None)
                if nxt is None:break
                visited.add(nxt);chain.append(nxt[1] if nxt[0]==p else nxt[0])
        yield owner,chain

def _rebuild(original,network,expected,feedback):
    """Unique one-to-one assignment, exact AOI and no new/deleted polygons."""
    n=union(network)
    if n.isEmpty():raise ValueError('Leeres Grenznetz')
    ff=QgsGeometry.polygonize(n.asGeometryCollection() if n.isMultipart() else [n])
    if ff.isEmpty():raise ValueError('Keine Flächen aus Grenznetz')
    ix=QgsSpatialIndex()
    for i,g in original.items():
        f=QgsFeature(i);f.setGeometry(g);ix.addFeature(f)
    result={}
    for k,g in enumerate(ff.asGeometryCollection()):
        if k%128==0:cancel(feedback)
        if g.area()<=EPS or not expected.contains(g.pointOnSurface()):continue
        matches=[]
        for i in ix.intersects(g.boundingBox()):
            ov=g.intersection(original[i]).area()
            if ov>EPS:matches.append((ov,i))
        if not matches:raise ValueError('Keine ursprüngliche Fläche')
        overlap,i=max(matches)
        if i in result or overlap<.5*max(original[i].area(),g.area()):
            raise ValueError('Flächenzuordnung nicht eindeutig')
        result[i]=g
    if set(result)!=set(original):raise ValueError('Flächenzahl verändert')
    validate(result.values(),expected,'Felsgrenzen')
    if any(len(parts(g))!=1 for g in result.values()):raise ValueError('Mehrteilige Flächen')
    return normalize(result,expected,feedback,'Felsgrenzen')

def _rock_grid(geoms,ids,shape,gt,wkt):
    feats=[]
    for i in ids:
        f=QgsFeature();f.setGeometry(poly(geoms[i]));feats.append(f)
    return raster_feature_ids(feats,shape,gt,wkt)>0

def smooth_rock_edges(records,expected,tolerance,pixel,shape,gt,wkt,feedback):
    """Smooth only shared rock edges, retain every original rock-cell centre,
    and keep NoData, parcel and AOI margins fixed. Bounded geometry change.
    The original routing mask and routes are not changed.
    """
    if tolerance<=0 or not any(r['zone']==BLOCKED for r in records):return records
    records=normalize_records(records,expected,feedback,'Felsgrenzen vor Glättung')
    orig={i:r['g'] for i,r in enumerate(records)}
    rockids=[i for i,r in enumerate(records) if r['zone']==BLOCKED]
    original_mask=_rock_grid(orig,rockids,shape,gt,wkt)
    chains=list(_chains(polygon_edges(orig,feedback)))
    # Compose shared edges, keep all graph junctions, use small radius and
    # retry without simplification if the discrete rock mask could change.
    eligible=[]
    for owners,points in chains:
        ids=sorted(owners)
        ok=len(ids)==2 and len(points)>2
        if ok:
            a,b=(records[i] for i in ids)
            ok=(a['parcel']==b['parcel'] and NODATA not in (a['zone'],b['zone'])
                and ((a['zone']==BLOCKED)!=(b['zone']==BLOCKED)))
        eligible.append((ok,points))
    if not any(x[0] for x in eligible):return records
    limit=min(tolerance,pixel*.48)
    last=None
    for frac,reduce in ((1.,True),(.65,True),(1.,False),(.5,False),(.25,False)):
        cancel(feedback)
        try:
            network=[];changed=0
            for ok,points in eligible:
                line=QgsGeometry.fromPolylineXY([QgsPointXY(*p) for p in points])
                if ok:
                    candidate=line
                    if reduce and len(points)>4:
                        simp=line.simplify(limit*frac)
                        pp=simp.asPolyline()
                        if len(pp)>=3 and pp[0]==QgsPointXY(*points[0]) and pp[-1]==QgsPointXY(*points[-1]):
                            candidate=simp
                    rounded=round_line(candidate,limit*frac)
                    if not rounded.isEmpty() and rounded.isGeosValid():
                        changed+=int(not rounded.equals(line));line=rounded
                network.append(line)
            if not changed:return records
            result=_rebuild(orig,network,expected,feedback)
            # A quarter-/half-cell cartographic displacement must not erase
            # a rock cell or create a new model rock cell at its centre.
            if not np.array_equal(_rock_grid(result,rockids,shape,gt,wkt),original_mask):
                raise ValueError('Sperrzellenmittelpunkte würden verändert')
            if any(orig[i].symDifference(result[i]).area()>max(pixel*pixel,orig[i].area()*.22) for i in rockids):
                raise ValueError('Felsfläche würde zu stark verändert')
            feedback.pushInfo(f'Felsgrenzen: {changed} gemeinsame Grenzabschnitte geglättet; alle Sperrzellen im Raster unverändert.')
            return [dict(r,g=result[i]) for i,r in enumerate(records)]
        except Exception as e:
            cancel(feedback);last=e
    feedback.pushInfo(f'Felsgrenzen: exakte Sperrflächen bleiben erhalten ({last}).')
    return records
