"""Barrier-aware terrain allocation, protected class sieving and shared boundaries."""
import heapq
import math
import numpy as np
from osgeo import gdal, ogr
from scipy import ndimage
from qgis.core import (QgsApplication,QgsProcessingException,QgsProcessingUtils,
                       QgsVectorLayer,QgsGeometry,QgsFeature,QgsField)
from qgis.PyQt.QtCore import QVariant
from .area_optimizer import validate,union,parts
from .forest_metrics import poly

BLOCKED=-1
UNREACHABLE=-2
NODATA=-3
NEIGHBORS=((-1,-1),(-1,0),(-1,1),(0,-1),(0,1),(1,-1),(1,0),(1,1))

def cancel(feedback):
    if feedback.isCanceled():raise QgsProcessingException('Berechnung abgebrochen.')

def raster_data(path):
    ds=gdal.Open(path)
    if ds is None:raise QgsProcessingException('Arbeitsraster konnte nicht geöffnet werden: '+path)
    band=ds.GetRasterBand(1);a=band.ReadAsArray().astype(np.float64);nd=band.GetNoDataValue()
    valid=np.isfinite(a)
    if nd is not None:valid &= a!=nd
    gt,wkt=ds.GetGeoTransform(),ds.GetProjection()
    return a,valid,gt,wkt

def mem_raster(a,gt,wkt,typ=gdal.GDT_Int32):
    ds=gdal.GetDriverByName('MEM').Create('',a.shape[1],a.shape[0],1,typ)
    ds.SetGeoTransform(gt);ds.SetProjection(wkt);ds.GetRasterBand(1).WriteArray(a)
    return ds

def raster_roads(path,shape,gt,wkt):
    r=mem_raster(np.zeros(shape,dtype=np.int32),gt,wkt)
    if path:
        ds=ogr.Open(path)
        if not ds:raise QgsProcessingException('Wegenetz-Arbeitskopie konnte nicht gelesen werden.')
        lyr=ds.GetLayer(0)
        if lyr.GetFeatureCount() and gdal.RasterizeLayer(r,[1],lyr,options=['ATTRIBUTE=weg_id','ALL_TOUCHED=TRUE'])!=0:
            raise QgsProcessingException('Wegenetz konnte nicht rasterisiert werden.')
    return r.ReadAsArray().astype(np.int32)

def slope_classes(slope,valid,thresholds,min_pixels,gt,wkt):
    # Evaluate before cleaning; class 5 is never erased, enlarged or reassigned.
    raw=np.where(valid,np.searchsorted(thresholds,slope,side='left')+1,0).astype(np.uint8)
    barrier=raw==5
    if min_pixels<=1:return raw
    mask=mem_raster((valid&~barrier).astype(np.uint8),gt,wkt,gdal.GDT_Byte)
    src=mem_raster(raw,gt,wkt,gdal.GDT_Byte)
    dst=mem_raster(raw,gt,wkt,gdal.GDT_Byte)
    if gdal.SieveFilter(src.GetRasterBand(1),mask.GetRasterBand(1),dst.GetRasterBand(1),int(min_pixels),4)!=0:
        raise QgsProcessingException('Filterung der Hangneigungsklassen fehlgeschlagen.')
    clean=dst.ReadAsArray()
    clean[barrier]=5;clean[~valid]=0
    # Masked class-5 and no-data cells must never be copied into open terrain.
    changed=(valid&~barrier)&((clean<1)|(clean>4))
    clean[changed]=raw[changed]
    return clean

def calm_classes(classes,radius_m,pixel,feedback):
    """Strong local majority for class 1–4 only; leave barrier vicinity fixed.
    The original raw class grid remains available for procedure indicators."""
    if radius_m<=0 or radius_m<pixel:return classes.copy()
    radius=min(30,int(math.ceil(radius_m/pixel)))
    y,x=np.ogrid[-radius:radius+1,-radius:radius+1]
    disk=(x*x+y*y<=(radius_m/pixel)**2).astype(np.float32)
    if disk.sum()<5:return classes.copy()
    safe=(classes>=1)&(classes<=4)
    # Do not vote through even a one-cell rock strip or a NoData edge.
    interior=ndimage.binary_erosion(safe,structure=disk.astype(bool),border_value=0)
    out=classes.copy()
    best=np.zeros(classes.shape,np.float32)
    total=ndimage.convolve(safe.astype(np.float32),disk,mode='constant',cval=0.)
    for k in range(1,5):
        cancel(feedback)
        votes=ndimage.convolve((classes==k).astype(np.float32),disk,mode='constant',cval=0.)
        winner=interior&(votes>=.60*total)&(votes>best)
        out[winner]=k;best[winner]=votes[winner]
    return out

def legal(valid,r,c,nr,nc):
    return valid[nr,nc] and (r==nr or c==nc or (valid[r,nc] and valid[nr,c]))

def fallback_geodesic(dem,valid,roads,assignment,pixel,feedback):
    """Fill only residual D8 cells by shortest traversable 3D grid path.
    Diagonals require both orthogonal cells, so no crossing a rock corner.
    Distances from road cells, never distance to the straight-line nearest road."""
    pending=valid&(assignment==0)
    if not pending.any():return assignment
    # No graph/memory copies beyond dense distance/label arrays and sparse frontier.
    # Limit work by excluding disconnected terrain before shortest path.
    from scipy.ndimage import label
    comp,_=label(valid,structure=np.array([[0,1,0],[1,1,1],[0,1,0]],dtype=np.uint8))
    usable=roads>0
    domains=np.unique(comp[usable]);domains=domains[domains>0]
    reachable=valid&np.isin(comp,domains)
    pending &= reachable
    if not pending.any():return assignment
    nr,nc=dem.shape
    d=np.full(dem.shape,np.inf,dtype=np.float64)
    owner=np.zeros(dem.shape,np.int32)
    rr,cc=np.where(usable)
    d[rr,cc]=0.;owner[rr,cc]=roads[rr,cc]
    pq=[(0.,int(roads[r,c]),int(r),int(c)) for r,c in zip(rr,cc)]
    heapq.heapify(pq)
    left=int(pending.sum());iterations=0
    steps=[(dr,dc,pixel*math.hypot(dr,dc)) for dr,dc in NEIGHBORS]
    while pq and left:
        dist,rid,r,c=heapq.heappop(pq)
        if dist!=d[r,c] or rid!=owner[r,c]:continue
        iterations+=1
        if iterations%8192==0:cancel(feedback)
        if pending[r,c]:
            assignment[r,c]=rid;pending[r,c]=False;left-=1
        for dr,dc,step in steps:
            y,x=r+dr,c+dc
            if not (0<=y<nr and 0<=x<nc and legal(reachable,r,c,y,x)):continue
            val=dist+math.hypot(step,dem[y,x]-dem[r,c])
            if val<d[y,x] or (val==d[y,x] and rid<owner[y,x]):
                d[y,x]=val;owner[y,x]=rid;heapq.heappush(pq,(val,rid,y,x))
    return assignment

def allocate(dem,classes,road_grid,road_mode,pixel,min_basin_pixels,feedback):
    """D8-to-road model; residual cells use barrier-aware geodesic fallback.
    In no-road mode retain the hydrological fallback, marked separately."""
    valid=(classes>=1)&(classes<=4)
    rows,cols=dem.shape
    result=np.full(dem.shape,NODATA,dtype=np.int32)
    result[classes==5]=BLOCKED;result[valid]=UNREACHABLE
    roads=np.where(valid,road_grid,0).astype(np.int32)
    if not valid.any() or (road_mode and not np.any(roads)):return result
    # Priority flood, treating rock and missing data as closed for paths.
    # Edges adjacent to exclusions act as local outlet boundaries; D8 may
    # terminate there, but never cross them.
    filled=np.where(valid,dem,np.inf)
    visited=~valid.copy()
    edge=valid&~ndimage.binary_erosion(valid,structure=np.ones((3,3),bool),border_value=0)
    rr,cc=np.where(edge);visited[rr,cc]=True
    pq=[(float(filled[r,c]),int(r),int(c)) for r,c in zip(rr,cc)]
    heapq.heapify(pq);i=0
    while pq:
        z,r,c=heapq.heappop(pq);i+=1
        if i%8192==0:cancel(feedback)
        for dr,dc in NEIGHBORS:
            nr,nc=r+dr,c+dc
            if 0<=nr<rows and 0<=nc<cols and not visited[nr,nc] and legal(valid,r,c,nr,nc):
                visited[nr,nc]=True
                if filled[nr,nc]<=z:filled[nr,nc]=z+1e-5
                heapq.heappush(pq,(float(filled[nr,nc]),nr,nc))
    receiver=np.arange(rows*cols,dtype=np.int32).reshape(dem.shape)
    max_slope=np.zeros(dem.shape,dtype=np.float64)
    for dr,dc in NEIGHBORS:
        r0,r1=max(0,-dr),min(rows,rows-dr)
        c0,c1=max(0,-dc),min(cols,cols-dc)
        a=(slice(r0,r1),slice(c0,c1));b=(slice(r0+dr,r1+dr),slice(c0+dc,c1+dc))
        ok=valid[a]&valid[b]
        if dr and dc:ok &= valid[r0:r1,c0+dc:c1+dc]&valid[r0+dr:r1+dr,c0:c1]
        grade=np.full(ok.shape,-1.,dtype=np.float64)
        np.subtract(filled[a],filled[b],out=grade,where=ok)
        grade[ok]/=math.hypot(dr,dc)
        better=grade>max_slope[a]
        max_slope[a][better]=grade[better]
        ids=np.arange(r0+dr,r1+dr,dtype=np.int32)[:,None]*cols+np.arange(c0+dc,c1+dc,dtype=np.int32)[None,:]
        receiver[a][better]=ids[better]
    rec=receiver.ravel()
    # Strictly downhill: descending elevation order is a valid DAG order.
    cells=np.flatnonzero(valid.ravel())
    order=cells[np.argsort(filled.ravel()[cells],kind='stable')[::-1]]
    if road_mode:
        assigned=roads.ravel().copy()
        for i,u in enumerate(order[::-1]):
            if i%8192==0:cancel(feedback)
            if not assigned[u]:assigned[u]=assigned[rec[u]]
        assigned=assigned.reshape(dem.shape)
        assigned=fallback_geodesic(dem,valid,roads,assigned,pixel,feedback)
        result[valid&(assigned>0)]=assigned[valid&(assigned>0)]
    else:
        acc=np.zeros(rows*cols,np.int64);acc[cells]=1
        for i,u in enumerate(order):
            if i%8192==0:cancel(feedback)
            if rec[u]!=u:acc[rec[u]]+=acc[u]
        basin=np.zeros(rows*cols,np.int32);next_id=1
        for i,u in enumerate(order[::-1]):
            if i%8192==0:cancel(feedback)
            v=rec[u]
            if v==u or (acc[u]>=min_basin_pixels and acc[v]>=acc[u]*2.5):
                basin[u]=next_id;next_id+=1
            else:basin[u]=basin[v]
        result[valid]=basin.reshape(dem.shape)[valid]
    return result

def combined_raster(classes,zones,gt,wkt,path):
    # Compact integer code + lookup (zone,class) with no raster sampling
    # of polygon centroids, even if a common edge is generalized later.
    pair=np.stack((zones.ravel(),classes.ravel()),axis=1)
    pairs,inv=np.unique(pair,axis=0,return_inverse=True)
    coded=(inv.reshape(classes.shape)+1).astype(np.int32)
    ds=gdal.GetDriverByName('GTiff').Create(path,coded.shape[1],coded.shape[0],1,gdal.GDT_Int32,options=['COMPRESS=LZW'])
    if ds is None:raise QgsProcessingException('Bringungsraster konnte nicht gespeichert werden.')
    ds.SetGeoTransform(gt);ds.SetProjection(wkt);ds.GetRasterBand(1).WriteArray(coded);ds=None
    return {i+1:(int(z),int(c)) for i,(z,c) in enumerate(pairs)}

def generalized_joint(layer,lookup,crs,tol,run_alg,context,feedback,smooth_m=0.):
    """Simplify the common polygon coverage. Rock and NoData are fixed
    exterior boundaries of the open coverage; unreachable and reachable
    components are simplified separately so their common boundary is fixed.
    On a failed validation keep the whole original partition."""
    from .forest_metrics import get_layer
    records=[]
    for f in layer.getFeatures():
        ident=int(f['kombicode']);zone,cls=lookup[ident]
        for g in parts(f.geometry()):
            records.append((ident,zone,cls,g))
    if not records:raise QgsProcessingException('Keine Bringungsflächen im DGM-Ausschnitt.')
    if tol<=0 and smooth_m<=0:return records
    simplify_ok=QgsApplication.processingRegistry().algorithmById('native:coveragesimplify') is not None
    if tol>0 and not simplify_ok:feedback.pushWarning('Topologische Coverage-Vereinfachung nicht verfügbar; versuche gemeinsame Grenzglättung.')
    groups={}
    for i,rec in enumerate(records):
        ident,zone,cls,g=rec
        if cls in (0,5):continue
        # Keep the outline of each zone fixed if it is unreachable.
        # Reachable areas / hydrological zones share common movable edges.
        group='unreachable' if zone==UNREACHABLE else 'open'
        groups.setdefault(group,[]).append(i)
    new=list(records)
    for ids in groups.values():
        cancel(feedback)
        if len(ids)<2:continue
        mem=QgsVectorLayer('MultiPolygon','Bringung_Grenzen','memory');mem.setCrs(crs)
        mem.dataProvider().addAttributes([QgsField('optim_id',QVariant.Int)]);mem.updateFields()
        feats=[]
        for i in ids:
            f=QgsFeature(mem.fields());f.setAttributes([i]);f.setGeometry(poly(records[i][3]));feats.append(f)
        mem.dataProvider().addFeatures(feats);mem.updateExtents()
        original={i:records[i][3] for i in ids}
        candidate=original
        if tol>0 and simplify_ok:
            try:
                u=union(original.values())
                x=run_alg('native:coveragesimplify',{'INPUT':mem,'TOLERANCE':tol,'PRESERVE_BOUNDARY':True,'OUTPUT':'TEMPORARY_OUTPUT'},context,feedback)
                out=get_layer(x,context);proposed={}
                for f in out.getFeatures():
                    i=int(f['optim_id']);g=poly(f.geometry())
                    if i not in original or i in proposed or g.isEmpty() or not g.isGeosValid() or len(parts(g))!=1:
                        raise ValueError('Flächenteil entfernt, aufgeteilt oder ungültig')
                    proposed[i]=g
                if set(proposed)!=set(ids):raise ValueError('Flächenanzahl verändert')
                validate(proposed.values(),u,'Bringung: gemeinsame Grenzen')
                candidate=proposed
            except Exception as e:
                cancel(feedback);feedback.pushWarning('Coverage-Vereinfachung nicht möglich: '+str(e))
        if smooth_m>0:
            from .shared_smoothing import round_coverage
            for radius in (smooth_m,smooth_m*.5,smooth_m*.25):
                try:
                    candidate=round_coverage(candidate,radius,feedback)
                    feedback.pushInfo(f'Gemeinsame Grenzglättung: {len(ids)} Teilflächen, Radius bis {radius:g} m.')
                    break
                except Exception as e:
                    cancel(feedback)
            else:
                feedback.pushWarning('Grenzglättung in Teilbereich nicht topologisch sicher; vereinfachte oder ursprüngliche Grenzen bleiben erhalten.')
        for i,g in candidate.items():new[i]=(*records[i][:3],g)
    validate([r[3] for r in new],union(r[3] for r in records),'Bringung: Gesamtmosaik')
    return new
