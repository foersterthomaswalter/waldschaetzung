"""Round shared polygon edges once, reconstruct and validate the partition.

External outlines (incl. holes around rock, NoData and isolated zones)
are immutable. No independent polygon smoothing is used.
"""
import math
from qgis.core import QgsGeometry,QgsFeature,QgsSpatialIndex,QgsPointXY,QgsWkbTypes
from .area_optimizer import union,validate,parts
from .forest_metrics import poly

def boundary(g):
    return QgsGeometry(g.constGet().boundary())

def line_parts(g):
    if g.isEmpty():return []
    if g.isMultipart():
        return [p for p in g.asGeometryCollection() if p.type()==QgsWkbTypes.GeometryType.LineGeometry]
    return [g] if g.type()==QgsWkbTypes.GeometryType.LineGeometry else []

def round_line(line, radius):
    pts=line.asPolyline()
    if len(pts)<3 or radius<=0:return line
    closed=pts[0]==pts[-1]
    core=pts[:-1] if closed else pts
    if len(core)<3:return line
    def trim(p,q):
        d=p.distance(q)
        if d<1e-10:return p
        frac=min(.30,radius/d)
        return QgsPointXY(p.x()+(q.x()-p.x())*frac,p.y()+(q.y()-p.y())*frac)
    out=[] if closed else [core[0]]
    indices=range(len(core)) if closed else range(1,len(core)-1)
    for i in indices:
        p=core[i];a=trim(p,core[(i-1)%len(core)]);b=trim(p,core[(i+1)%len(core)])
        if a==p or b==p:out.append(p);continue
        # A quadratic arc with P as control retains tangency to both
        # incoming straight sections and limits displacement by radius.
        out.append(a)
        for t in (.25,.5,.75):
            k=1-t;out.append(QgsPointXY(k*k*a.x()+2*k*t*p.x()+t*t*b.x(), k*k*a.y()+2*k*t*p.y()+t*t*b.y()))
        out.append(b)
    if closed:out.append(out[0])
    else:out.append(core[-1])
    return QgsGeometry.fromPolylineXY(out)

def round_coverage(records,radius,feedback):
    """dict id->polygon, return dict with exact footprint or raise."""
    if len(records)<2 or radius<=0:return records
    expected=union(records.values())
    outer=boundary(expected)
    # Node every shared boundary. Subtract the fixed exterior once,
    # then merge line chains, leaving crossings and T-junctions as ends.
    edges=QgsGeometry.unaryUnion([boundary(g) for g in records.values()])
    internal=edges.difference(outer)
    if internal.isEmpty():return records
    merged=internal.mergeLines() if internal.isMultipart() else internal
    chains=line_parts(merged)
    if not chains:return records
    lines=[outer]
    for chain in chains:
        if feedback.isCanceled():raise RuntimeError('Abgebrochen')
        lines.append(round_line(chain,radius))
    network=QgsGeometry.unaryUnion(lines)
    faces=QgsGeometry.polygonize(line_parts(network))
    if faces.isEmpty():raise ValueError('Grenznetz erzeugte keine Flächen')
    # Hole polygons are rejected by their point on surface. No new or
    # collapsed faces may be assigned; maximum-overlap pairs must be unique.
    ix=QgsSpatialIndex()
    for i,g in records.items():
        f=QgsFeature(i);f.setGeometry(g);ix.addFeature(f)
    result={}
    for face in faces.asGeometryCollection():
        if not expected.contains(face.pointOnSurface()):continue
        g=poly(face)
        if g.isEmpty() or not g.isGeosValid():raise ValueError('Ungültige rekonstruierte Teilfläche')
        options=[]
        for i in ix.intersects(g.boundingBox()):
            a=records[i].intersection(g).area()
            if a>1e-8:options.append((a,i))
        if not options:raise ValueError('Neue Teilfläche ohne Vorgänger')
        overlap,i=max(options)
        if i in result or overlap<0.5*max(g.area(),records[i].area()):
            raise ValueError('Teilflächenzuordnung nicht eindeutig')
        result[i]=g
    if set(result)!=set(records):raise ValueError('Anzahl der Teilflächen hat sich verändert')
    validate(result.values(),expected,'Gemeinsame Grenzglättung')
    # The outline is checked by exact area difference above plus geometry
    # identity of the protected complement. No role for raster reallocation.
    return result
