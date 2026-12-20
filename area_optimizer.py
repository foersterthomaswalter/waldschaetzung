"""Topology-preserving parcel mosaics and area-based classification."""
import math
from collections import Counter
from qgis.core import (QgsFeature, QgsField, QgsGeometry, QgsSpatialIndex,
    QgsVectorLayer, QgsProcessingException, QgsWkbTypes, QgsVariantUtils)
from qgis.PyQt.QtCore import QVariant
from .forest_metrics import poly, key, num, species

EPS = 1e-8
CHECK = 0.01

def parts(g):
    g = poly(g)
    if g.isEmpty():
        return []
    return [p for p in g.asGeometryCollection() if p.area() > EPS]

def union(gs):
    gs = list(gs)
    return QgsGeometry.unaryUnion(gs) if gs else QgsGeometry()

def check_cancel(feedback):
    if feedback.isCanceled():
        raise QgsProcessingException('Berechnung abgebrochen.')

def validate(gs, expected, what):
    gs = list(gs)
    if not gs or any(g.isEmpty() or not g.isGeosValid() or g.area() <= EPS for g in gs):
        raise QgsProcessingException(f'{what}: ungültige oder leere Flächen.')
    u = union(gs)
    if (sum(g.area() for g in gs)-u.area() > CHECK or
            u.symDifference(expected).area() > CHECK):
        raise QgsProcessingException(f'{what}: Flächenbilanz oder Topologie fehlerhaft (Lücken/Überlappungen).')
    return u

def width_ok(g, width):
    # A polygon must have an interior core of roughly the requested diameter.
    # This is not a guarantee of minimum width at every neck/parcel edge.
    return width <= 0 or not g.buffer(-width/2, 5).isEmpty()

def compactness(g):
    p=g.length()
    return min(1.0,4*math.pi*g.area()/p**2) if p else 0.0

def classnum(s):
    try: return int(str(s).split(':')[0])
    except (ValueError,TypeError): return 0

def records_index(records):
    ix=QgsSpatialIndex()
    for i,r in records.items():
        f=QgsFeature(i);f.setGeometry(r['g']);ix.addFeature(f)
    return ix

def attach_trees(records, points, feedback):
    ix=records_index(records)
    for r in records.values():
        r['h_sum']=0.;r['h_n']=0;r['species']=Counter()
    for j,f in enumerate(points):
        if j%1024==0: check_cancel(feedback)
        g=f.geometry()
        if g.isEmpty(): continue
        ids=[i for i in ix.intersects(g.boundingBox()) if records[i]['g'].intersects(g)]
        if not ids: continue
        i=min(ids,key=lambda i:(not records[i]['g'].contains(g),i))
        h=num(f,'Baumhoehe')
        if h is not None: records[i]['h_sum']+=h;records[i]['h_n']+=1
        sp=species(f)
        if sp!='Nicht klassifiziert': records[i]['species'][sp]+=1

def merge_small(records, minimum, width, feedback, preserve_stand=False, small_fraction=0.0, protect_clearing=False):
    """Iterative adjacent-only merges. Never discards area. Records for ONE parcel."""
    records=dict(records)
    if not records: return records
    needs_cache={}
    def needs(r):
        ident=id(r)
        if ident not in needs_cache:
            needs_cache[ident] = r['g'].area()+EPS < minimum or not width_ok(r['g'],width) or (
                small_fraction>0 and r['g'].area()+EPS < small_fraction*r.get('stand_area',0))
        return needs_cache[ident]
    def fit(a,b):
        x,y=classnum(a.get('stand')),classnum(b.get('stand'))
        # Prefer similar development classes; protect true clearing if alternatives exist.
        s=4.0 if a.get('stand')==b.get('stand') else (-5.0 if 1 in (x,y) else -0.5*abs(x-y))
        if a.get('bring')==b.get('bring'): s+=1.0
        if a.get('h_n',0) and b.get('h_n',0):
            s-=min(3,abs(a['h_sum']/a['h_n']-b['h_sum']/b['h_n'])/6)
        sa,sb=a.get('species',Counter()),b.get('species',Counter())
        if sa and sb and sa.most_common(1)[0][0]==sb.most_common(1)[0][0]: s+=1.5
        return s
    ix=records_index(records)
    blocked=set()
    count=0
    while True:
        check_cancel(feedback)
        todo=[i for i,r in records.items() if i not in blocked and needs(r)]
        if not todo: break
        i=min(todo,key=lambda i:(records[i]['g'].area(),i)); a=records[i];ga=a['g']
        candidates=[]
        ga_area,ga_len=ga.area(),ga.length()
        # Shared boundary intersection is cheaper than a full polygon overlay.
        boundary_a=QgsGeometry(ga.constGet().boundary())
        for j in ix.intersects(ga.boundingBox()):
            if i==j or j not in records: continue
            b=records[j];gb=b['g']
            if preserve_stand and a.get('abt')!=b.get('abt'): continue
            if protect_clearing and classnum(a.get('stand'))!=1 and classnum(b.get('stand'))==1: continue
            if not ga.intersects(gb): continue
            shared=boundary_a.intersection(QgsGeometry(gb.constGet().boundary())).length()
            if shared<=EPS: continue
            # For a non-overlapping mosaic perimeter of union = summed perimeter
            # minus twice the shared edge. Avoid constructing every candidate.
            peri=max(EPS,ga_len+gb.length()-2*shared)
            comp=min(1.,4*math.pi*(ga_area+gb.area())/peri**2)
            score=(fit(a,b)+2.5*min(1,shared/max(ga_len,EPS)*2)
                   +2*comp+(1 if not needs(b) else 0))
            candidates.append(((score,shared,gb.area(),-j),j))
        best=None
        for rank,j in sorted(candidates,reverse=True):
            gb=records[j]['g']
            combined=poly(ga.combine(gb))
            pp=parts(combined)
            if len(pp)!=1 or abs(combined.area()-ga_area-gb.area())>CHECK: continue
            best=(rank,j,combined)
            break
        if best is None:
            blocked.add(i);continue
        _,j,g=best;b=records[j]
        for k,r in [(i,a),(j,b)]:
            f=QgsFeature(k);f.setGeometry(r['g']);ix.deleteFeature(f)
        # Keep attributes of the larger contributor, but compute actual area shares later.
        major=a if ga.area()>b['g'].area() else b
        r=dict(major);r['g']=g
        r['merged']=a.get('merged',1)+b.get('merged',1)
        r['h_sum']=a.get('h_sum',0)+b.get('h_sum',0)
        r['h_n']=a.get('h_n',0)+b.get('h_n',0)
        r['species']=a.get('species',Counter())+b.get('species',Counter())
        needs_cache.pop(id(a),None);needs_cache.pop(id(b),None)
        del records[i];records[j]=r
        f=QgsFeature(j);f.setGeometry(g);ix.addFeature(f)
        count+=1;blocked.difference_update(ix.intersects(g.boundingBox()))
    if count: feedback.pushInfo(f'  {count} benachbarte Teilflächen zusammengeführt.')
    return records

def simplify(records, expected, crs, tolerance, run_alg, context, feedback):
    if tolerance<=0 or len(records)<2: return records
    from qgis.core import QgsApplication,QgsProcessingUtils
    if not QgsApplication.processingRegistry().algorithmById('native:coveragesimplify'):
        feedback.pushWarning('Coverage-Vereinfachung nicht verfügbar; Grenzen unverändert.')
        return records
    layer=QgsVectorLayer('MultiPolygon','coverage','memory');layer.setCrs(crs)
    layer.dataProvider().addAttributes([QgsField('optim_id',QVariant.Int)]);layer.updateFields()
    fs=[]
    for i,r in records.items():
        f=QgsFeature(layer.fields());f.setAttributes([i]);f.setGeometry(poly(r['g']));fs.append(f)
    layer.dataProvider().addFeatures(fs);layer.updateExtents()
    try:
        out=run_alg('native:coveragesimplify',{'INPUT':layer,'TOLERANCE':tolerance,'PRESERVE_BOUNDARY':True,'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
        ol=QgsProcessingUtils.mapLayerFromString(out,context) if isinstance(out,str) else out
        result={}
        for f in ol.getFeatures():
            i=f['optim_id'];g=poly(f.geometry())
            if i in result or len(parts(g))!=1: raise ValueError('Mehrteilige oder doppelte Fläche')
            result[i]=dict(records[i],g=g)
        if set(result)!=set(records): raise ValueError('Flächenanzahl verändert')
        validate([r['g'] for r in result.values()],expected,'Generalisierung')
        return result
    except Exception as e:
        check_cancel(feedback)
        feedback.pushWarning(f'Generalisierung verworfen, Ausgangsgrenzen bleiben erhalten: {e}')
        return records

def prepared_engine(g):
    engine=QgsGeometry.createGeometryEngine(g.constGet())
    engine.prepareGeometry()
    return engine

def clipped(g, other, engine=None):
    """Fast exact clipping when a feature is entirely inside or outside."""
    if engine is None: engine=prepared_engine(g)
    if other.isEmpty() or not engine.intersects(other.constGet()):
        return QgsGeometry()
    if engine.contains(other.constGet()):
        return QgsGeometry(other)
    return g.intersection(other)

def area_shares(g, features, ix, fields):
    """Area by attribute tuple, not count; unknown coverage explicitly reported."""
    sums=Counter()
    engine=prepared_engine(g)
    for i in ix.intersects(g.boundingBox()):
        f=features[i]
        a=clipped(g,f.geometry(),engine).area()
        if a>EPS:
            sums[tuple(key(f,n) for n in fields)]+=a
    known=sum(sums.values())
    if known>g.area()+CHECK:
        raise QgsProcessingException('Überlappende Eingabeflächen: Flächenanteile nicht eindeutig.')
    missing=max(0,g.area()-known)
    if missing>EPS: sums[(None,)*len(fields)]+=missing
    return sums

def shares_text(sums, area, label_index=0):
    grouped=Counter()
    for k,a in sums.items(): grouped[k[label_index] or 'Unbekannt']+=a
    return '; '.join(f'{k}: {100*a/area:.1f}%' for k,a in sorted(grouped.items(),key=lambda x:(-x[1],x[0])) if a>CHECK)

def feature_index(layer):
    fs={f.id():f for f in layer.getFeatures()}
    return fs,QgsSpatialIndex(layer.getFeatures())
