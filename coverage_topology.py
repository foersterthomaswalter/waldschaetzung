"""One common polygon/line topology for the harvesting workflow.

GEOS coverage simplification requires shared edges with identical vertices.
A zero-area gap test alone does not establish that condition. Re-node the
whole boundary graph, polygonize it, and retain the original area assignment.
Never independently snap or simplify the polygons.
"""
from collections import defaultdict
from qgis.core import (Qgis,QgsGeometry,QgsGeometryParameters,QgsFeature,
                       QgsSpatialIndex,QgsPointXY,QgsWkbTypes,QgsProcessingException)
from .area_optimizer import union,parts,validate,CHECK,EPS
from .bringung_model import cancel


def polygon_edges(geoms,feedback=None):
    """Undirected atomic edges with their actual polygon owners."""
    edges=defaultdict(set)
    for k,(i,g) in enumerate(geoms.items()):
        if feedback and k%128==0:cancel(feedback)
        polygons=g.asMultiPolygon() if g.isMultipart() else [g.asPolygon()]
        for polygon in polygons:
            for ring in polygon:
                for p,q in zip(ring,ring[1:]):
                    a=(p.x(),p.y());b=(q.x(),q.y())
                    if a!=b:edges[(a,b) if a<b else (b,a)].add(i)
    return edges


def segment(edge):
    return QgsGeometry.fromPolylineXY([QgsPointXY(*p) for p in edge])


def coverage_valid(geoms):
    # validateCoverage catches mismatched shared vertices (even if area sums
    # are identical). Its gap width is zero: actual holes are dealt with by
    # the separate comparison with the expected footprint.
    try:
        g=QgsGeometry.collectGeometry(list(geoms.values()))
        status,_=g.validateCoverage(0.)
        return status==Qgis.CoverageValidityResult.Valid
    except Exception:
        return False


def check_edges(geoms,expected,feedback=None):
    edges=polygon_edges(geoms,feedback)
    if not edges:raise ValueError('Leeres gemeinsames Grenznetz')
    if any(len(owners)>2 for owners in edges.values()):
        raise ValueError('Mehr als zwei Flächen an einer Kante')
    # A single-owner edge must be on the *actual* external footprint.
    # This avoids declaring an unmatched interior edge an AOI boundary.
    footprint=union(geoms.values())
    outer=QgsGeometry(footprint.constGet().boundary())
    singles=QgsGeometry.fromMultiPolylineXY([[QgsPointXY(*p) for p in e]
             for e,owners in edges.items() if len(owners)==1])
    if abs(singles.length()-outer.length())>.005:
        raise ValueError(f'Nicht deckungsgleiche Randkanten (Längendifferenz {abs(singles.length()-outer.length()):.6f} m)')
    # Tiny precision tolerance, not a way of accepting missing line segments.
    if singles.difference(outer.buffer(.00002,2)).length()>.005 or outer.difference(singles.buffer(.00002,2)).length()>.005:
        raise ValueError('Einseitige Innenkante oder fehlende Randkante')
    # Also compare to the intended AOI, not just the union of the tiles.
    # Otherwise a thin unintentional interior gap could masquerade as an
    # exterior boundary even though its area is below CHECK.
    intended=QgsGeometry(expected.constGet().boundary())
    if outer.difference(intended.buffer(.00002,2)).length()>.005 or intended.difference(outer.buffer(.00002,2)).length()>.005:
        raise ValueError('Rand des gemeinsamen Netzes weicht von der vorgesehenen Fläche ab')
    return edges


def normalize(geoms,expected,feedback,what):
    """Return original-id -> single polygon, covering original footprint.

    First use exact noding (no shift). Only if necessary use a common
    micrometre precision graph; check every original polygon and footprint.
    """
    geoms=dict(geoms)
    validate(geoms.values(),expected,what)
    if coverage_valid(geoms):
        try:
            check_edges(geoms,expected,feedback)
            return geoms
        except ValueError:
            pass
    index=QgsSpatialIndex()
    for i,g in geoms.items():
        f=QgsFeature(i);f.setGeometry(g);index.addFeature(f)
    boundaries=[QgsGeometry(g.constGet().boundary()) for g in geoms.values()]
    last=None
    for grid in (-1.,.0000001,.000001,.00001):
        cancel(feedback)
        try:
            params=QgsGeometryParameters();params.setGridSize(grid)
            network=QgsGeometry.unaryUnion(boundaries,params)
            if network.isEmpty():raise ValueError('Grenznetz leer')
            lines=network.asGeometryCollection() if network.isMultipart() else [network]
            faces=QgsGeometry.polygonize(lines)
            if faces.isEmpty():raise ValueError('Keine rekonstruierbaren Teilflächen')
            assigned=defaultdict(list)
            for k,face in enumerate(faces.asGeometryCollection()):
                if k%128==0:cancel(feedback)
                if face.area()<=EPS:continue
                center=face.pointOnSurface()
                if not expected.contains(center):
                    # An intentional hole/outside face does not belong to us.
                    continue
                options=[]
                for i in index.intersects(face.boundingBox()):
                    overlap=face.intersection(geoms[i]).area()
                    if overlap>EPS:options.append((overlap,i))
                if not options:
                    raise ValueError('Nicht zuordenbare Teilfläche im Untersuchungsgebiet')
                overlap,i=max(options)
                if overlap<.499999*face.area():raise ValueError('Teilflächenzuordnung nicht eindeutig')
                assigned[i].append(face)
            if set(assigned)!=set(geoms):raise ValueError('Teilfläche verschwunden')
            result={}
            for i,faces_i in assigned.items():
                g=faces_i[0] if len(faces_i)==1 else union(faces_i)
                if len(parts(g))!=1 or not g.isGeosValid():raise ValueError('Mehrteilige oder ungültige rekonstruierte Fläche')
                # Submillimetre rounding may alter tiny area; preserve each
                # zone including rock and gaps, not just the global total.
                delta=g.symDifference(geoms[i]).area()
                allowed=max(.00001,geoms[i].length()*max(grid,0.)*2.)
                if delta>allowed or delta>CHECK:
                    raise ValueError(f'Fläche {i}: Verschiebung {delta:.6f} m² über Präzisionstoleranz')
                result[i]=g
            validate(result.values(),expected,what)
            if not coverage_valid(result):raise ValueError('Kanten sind noch nicht deckungsgleich')
            check_edges(result,expected,feedback)
            feedback.pushInfo(f'{what}: gemeinsames Grenznetz rekonstruiert ({len(result)} Flächen; '+('ohne Koordinatenrundung' if grid<0 else f'Präzision {grid:g} m')+').')
            return result
        except Exception as e:
            cancel(feedback);last=e
    raise QgsProcessingException(f'{what}: gemeinsames Grenznetz konnte nicht eindeutig rekonstruiert werden: {last}')


def normalize_records(records,expected,feedback,what):
    rr={i:r for i,r in enumerate(records)}
    gg=normalize({i:r['g'] for i,r in rr.items()},expected,feedback,what)
    return [dict(rr[i],g=gg[i]) for i in rr]
