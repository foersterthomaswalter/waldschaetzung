"""Terrain-only planning indicators. Neither routing nor suitability is an authorization."""
import math,heapq
import numpy as np
from scipy import ndimage
from osgeo import gdal,ogr,osr
from qgis.core import (QgsFeature,QgsField,QgsGeometry,QgsPointXY,QgsSpatialIndex,QgsVectorLayer,
                       QgsCoordinateTransform,QgsProcessingException,QgsWkbTypes)
from qgis.PyQt.QtCore import QVariant
from .bringung_model import NEIGHBORS,legal,cancel,BLOCKED,UNREACHABLE,NODATA,mem_raster
from .forest_metrics import key,num,poly

def local_mean(z,valid,sigma):
    n=ndimage.gaussian_filter(np.where(valid,z,0.),sigma,mode='constant',cval=0.)
    d=ndimage.gaussian_filter(valid.astype(float),sigma,mode='constant',cval=0.)
    return np.divide(n,d,out=np.full_like(n,np.nan),where=d>.01)

def relief_metrics(z,valid,slope,pixel,feedback,advanced=True):
    smooth=local_mean(z,valid,max(.5,3./pixel))
    residual=np.where(valid,z-smooth,0.)
    rough=np.sqrt(np.maximum(0,local_mean(residual**2,valid,max(.5,3./pixel))))
    rough[~valid]=np.nan
    if not advanced:return {'rough':rough}
    feedback.pushInfo('Geländekennzahlen: lokales Relief, Rauigkeit, Exposition und relativer Feuchteindex...')
    tpi=z-local_mean(z,valid,max(.5,15./pixel))
    # Derivative on normalized local surface; missing cells masked in outputs.
    if min(z.shape)>1:
        dy,dx=np.gradient(smooth,pixel,pixel)
        # downslope vector = east -dx, north +dy (north-up raster).
        aspect=(np.degrees(np.arctan2(-dx,dy))+360)%360
        aspect[(np.hypot(dx,dy)<.005)|~valid]=np.nan
    else:aspect=np.full(z.shape,np.nan)
    form=np.where(tpi>.75,3,np.where(tpi<-.75,1,2))
    form=np.where((slope<5)&(np.abs(tpi)<=.75),0,form)
    form=np.where(valid,form,-1).astype(np.int8)
    # D8 flow accumulation for water, NOT the operational rock barriers.
    # Raised priority flood provides strictly decreasing receivers.
    nr,nc=z.shape
    filled=np.where(valid,z,np.inf)
    visited=~valid.copy()
    edge=valid&~ndimage.binary_erosion(valid,structure=np.ones((3,3),bool),border_value=0)
    rr,cc=np.where(edge);visited[rr,cc]=True
    pq=[(float(filled[r,c]),int(r),int(c)) for r,c in zip(rr,cc)];heapq.heapify(pq)
    count=0
    while pq:
        h,r,c=heapq.heappop(pq);count+=1
        if count%8192==0:cancel(feedback)
        for dr,dc in NEIGHBORS:
            y,x=r+dr,c+dc
            if 0<=y<nr and 0<=x<nc and not visited[y,x]:
                visited[y,x]=True
                if filled[y,x]<=h:filled[y,x]=h+1e-5
                heapq.heappush(pq,(float(filled[y,x]),y,x))
    rec=np.arange(nr*nc,dtype=np.int32).reshape(z.shape)
    best=np.zeros(z.shape)
    for dr,dc in NEIGHBORS:
        r0,r1=max(0,-dr),min(nr,nr-dr);c0,c1=max(0,-dc),min(nc,nc-dc)
        a=(slice(r0,r1),slice(c0,c1));b=(slice(r0+dr,r1+dr),slice(c0+dc,c1+dc))
        ok=valid[a]&valid[b];diff=np.zeros(ok.shape)
        np.subtract(filled[a],filled[b],out=diff,where=ok);diff/=math.hypot(dr,dc)
        better=diff>best[a];best[a][better]=diff[better]
        ids=np.arange(r0+dr,r1+dr)[:,None]*nc+np.arange(c0+dc,c1+dc)[None,:]
        rec[a][better]=ids[better]
    cells=np.flatnonzero(valid.ravel())
    order=cells[np.argsort(filled.ravel()[cells],kind='stable')[::-1]]
    acc=np.zeros(z.size,dtype=np.int64);acc[cells]=1;receiver=rec.ravel()
    for i,u in enumerate(order):
        if i%8192==0:cancel(feedback)
        v=receiver[u]
        if v!=u:acc[v]+=acc[u]
    twi=np.where(valid,np.log(np.maximum(acc.reshape(z.shape)*pixel,1e-6)/np.maximum(slope/100.,.01)),np.nan)
    finite=twi[np.isfinite(twi)]
    wet_threshold=float(np.percentile(finite,80)) if finite.size else np.nan
    # Strictly above the local 80th percentile; this is a relative indicator, not soil moisture.
    wet=np.isfinite(twi)&(twi>wet_threshold)
    return dict(rough=rough,tpi=tpi,aspect=aspect,form=form,twi=twi,wet=wet,wet_threshold=wet_threshold)

def terrain_routes(z,classes,slope,rough,roads,pixel,weighted,feedback):
    """Multi-source Dijkstra; path lengths track physical 3D length,
    separate from the dimensionless penalty-weighted search cost."""
    allowed=(classes>=1)&(classes<=4)
    seeds=np.where(allowed,roads,0).astype(np.int32)
    shape=z.shape;nr,nc=shape
    owner=np.zeros(shape,dtype=np.int32);target=np.full(shape,-1,dtype=np.int64)
    cost=np.full(shape,np.inf);dist=np.full(shape,np.nan)
    rr,cc=np.where(seeds>0)
    owner[rr,cc]=seeds[rr,cc];target[rr,cc]=rr*nc+cc;cost[rr,cc]=0.;dist[rr,cc]=0.
    pq=[(0.,int(seeds[r,c]),int(r),int(c)) for r,c in zip(rr,cc)];heapq.heapify(pq)
    factor=np.ones(shape,dtype=np.float32)
    if weighted:factor+=.75*np.clip(np.where(np.isfinite(slope),slope/100.,0.),0.,1.5)+.5*np.clip(np.nan_to_num(rough,nan=0.)/2.,0.,1.)
    steps=[(dr,dc,pixel*math.hypot(dr,dc)) for dr,dc in NEIGHBORS]
    n=0
    while pq:
        d,rid,r,c=heapq.heappop(pq)
        if d!=cost[r,c] or rid!=owner[r,c]:continue
        n+=1
        if n%8192==0:cancel(feedback)
        for dr,dc,step in steps:
            y,x=r+dr,c+dc
            if not (0<=y<nr and 0<=x<nc and legal(allowed,r,c,y,x)):continue
            length=math.hypot(step,z[y,x]-z[r,c])
            val=d+length*float((factor[r,c]+factor[y,x])/2)
            if val<cost[y,x] or (val==cost[y,x] and rid<owner[y,x]):
                cost[y,x]=val;owner[y,x]=rid;target[y,x]=target[r,c]
                dist[y,x]=dist[r,c]+length
                heapq.heappush(pq,(val,rid,y,x))
    zones=np.full(shape,NODATA,dtype=np.int32);zones[classes==5]=BLOCKED;zones[allowed]=UNREACHABLE
    reach=owner>0;zones[reach]=owner[reach]
    delta=np.full(shape,np.nan);direction=np.full(shape,np.nan)
    r,c=np.where(reach);t=target[r,c];tr=t//nc;tc=t%nc
    delta[r,c]=z[tr,tc]-z[r,c]
    direction[r,c]=np.where((tr==r)&(tc==c),np.nan,(np.degrees(np.arctan2(tc-c,r-tr))+360)%360)
    cost[~reach]=np.nan
    return zones,dict(dist=dist,cost=cost,delta=delta,direction=direction,seeds=seeds)

def empty_routes(shape):
    return {n:np.full(shape,np.nan,dtype=float) for n in ('dist','cost','delta','direction')}|{'seeds':np.zeros(shape,np.int32)}

def procedure_indicators(classes,route,rough,metrics,pixel,ground_limit,cable_limit):
    reach=np.isfinite(route['dist']);near=reach&(route['dist']<=ground_limit)
    wet=metrics.get('wet',np.zeros(classes.shape,bool))
    # These are intentionally independent screening hints, not machine limits.
    # Terrain 1: both ground systems for evaluation; terrain 2: consider
    # winch assistance; terrain 3-4 or beyond ground distance: cable review.
    gentle=(classes==1)&near
    tractor=gentle&(rough<=.5)&~wet
    mechanized=gentle&(rough<=.35)&~wet
    winch=(classes==2)&near&~wet
    if np.any(route['seeds']>0):
        cable=ndimage.distance_transform_edt(route['seeds']==0,sampling=pixel)
        cable=np.where((classes>=1)&(classes<=4),cable,np.nan)
    else:cable=np.full(classes.shape,np.nan)
    cable_review=np.isfinite(cable)&(cable<=cable_limit)&((classes>=3)|~near|wet|(rough>.5))
    return dict(tractor=tractor,mech=mechanized,winch=winch,cable_review=cable_review,cabledist=cable,
                none=~(tractor|mechanized|winch|cable_review)&(classes>=1)&(classes<=4))

def raster_feature_ids(features,shape,gt,wkt):
    ds=mem_raster(np.zeros(shape,dtype=np.int32),gt,wkt)
    v=ogr.GetDriverByName('Memory').CreateDataSource('')
    sr=osr.SpatialReference();sr.ImportFromWkt(wkt)
    ogr_layer=v.CreateLayer('area',srs=sr,geom_type=ogr.wkbMultiPolygon)
    ogr_layer.CreateField(ogr.FieldDefn('cell_id',ogr.OFTInteger))
    for j,f in enumerate(features,1):
        g=ogr.CreateGeometryFromWkb(bytes(f.geometry().asWkb()))
        if g is None:continue
        of=ogr.Feature(ogr_layer.GetLayerDefn());of.SetField('cell_id',j);of.SetGeometry(g)
        if ogr_layer.CreateFeature(of)!=0:raise QgsProcessingException('Rasterzuordnung der Bringungsflächen fehlgeschlagen.')
    if gdal.RasterizeLayer(ds,[1],ogr_layer,options=['ATTRIBUTE=cell_id'])!=0:raise QgsProcessingException('Rasterzuordnung fehlgeschlagen.')
    return ds.ReadAsArray()

ROUTE_FIELDS=['Modellzellen','Weg_erreichbar_pct','Wegzuordnung_pct','Distanz_mittel_m','Distanz_P90_m','Distanz_max_m',
              'Distanz_innerhalb_pct','Hoehendifferenz_m','Bergauf_pct','Bergab_pct','Hoehengleich_pct','Bringungsrichtung_deg']
TERRAIN_FIELDS=['Hangneigung_mittel_pct','Hangneigung_P90_pct','Rauigkeit_m','TPI_m','Exposition_deg','TWI_mittel','TWI_hoch_pct','Gelaendeform']
PROCEDURE_FIELDS=['Schlepper_Pruef_pct','Vollmech_Pruef_pct','Winde_Pruef_pct','Seil_Pruef_pct','Seil_Luftlinie_m','Verfahren_Pruefhinweis']
TREE_FIELDS=['Stammzahl','BHD_mittel_cm','Baumhoehe_mean','VFM_gesamt','EFM_gesamt','Anzahl_VFM','Anzahl_EFM']
WEIGHTED_FIELDS=['Weg_erreichbar_pct','Wegzuordnung_pct','Distanz_mittel_m','Distanz_innerhalb_pct','Hoehendifferenz_m','Bergauf_pct','Bergab_pct','Hoehengleich_pct',
                 'Hangneigung_mittel_pct','Rauigkeit_m','TPI_m','TWI_mittel','TWI_hoch_pct',
                 'Schlepper_Pruef_pct','Vollmech_Pruef_pct','Winde_Pruef_pct','Seil_Pruef_pct']

def mean(a):
    x=a[np.isfinite(a)]
    return float(x.mean()) if x.size else None
def percentile(a,p):
    x=a[np.isfinite(a)]
    return float(np.percentile(x,p)) if x.size else None
def circular(a):
    x=a[np.isfinite(a)]
    if not x.size:return None
    s=np.sin(np.radians(x)).mean();c=np.cos(np.radians(x)).mean()
    return float((np.degrees(np.arctan2(s,c))+360)%360) if math.hypot(s,c)>.1 else None
def pct(mask,n):return 100.*int(mask.sum())/n if n else None

def add_fields(layer,names):
    integer={'Modellzellen','Stammzahl','Anzahl_VFM','Anzahl_EFM','Netzkomponente'}
    strings={'Gelaendeform','Verfahren_Pruefhinweis','Distanzklasse','Verbindungsstatus'}
    fields=[QgsField(n,QVariant.Int if n in integer else QVariant.String if n in strings else QVariant.Double) for n in names]
    if not layer.dataProvider().addAttributes(fields):raise QgsProcessingException('Bringungsattribute konnten nicht angelegt werden.')
    layer.updateFields()

def zone_id(f):
    v=key(f,'Bringungs_EZG') or ''
    if v.startswith('Weg-EZG '):
        try:return int(v.split()[-1])
        except ValueError:return None
    return {'Felsband':BLOCKED,'Kein erreichbarer Weg':UNREACHABLE,'Keine DGM-Daten':NODATA}.get(v)

def add_grid_stats(layer,classes,zones,slope,route,terrain,procedures,gt,wkt,limit,feedback,route_fields=True):
    fs=list(layer.getFeatures())
    names=(ROUTE_FIELDS+['Distanzklasse'] if route_fields else [])+(TERRAIN_FIELDS if 'tpi' in terrain else [])+(PROCEDURE_FIELDS if procedures is not None and route_fields else [])
    if not names or not fs:return
    add_fields(layer,names)
    ids=raster_feature_ids(fs,classes.shape,gt,wkt).ravel()
    cells=np.flatnonzero(ids);order=cells[np.argsort(ids[cells],kind='stable')]
    count=np.bincount(ids[cells],minlength=len(fs)+1)
    offsets=np.cumsum(count)
    # flat views, for moderate memory and grouping proportional to cells only
    def flat(array):
        return array.ravel()
    changes={}
    has_seeds=bool(np.any(route['seeds']>0))
    for i,f in enumerate(fs,1):
        if i%128==0:cancel(feedback)
        ix=order[offsets[i-1]:offsets[i]]
        n=ix.size;res={}
        valid=ix[flat(classes)[ix]>0]
        if route_fields:
            zid=zone_id(f)
            ri=ix if zid is None else ix[flat(zones)[ix]==zid]
            d=flat(route['dist'])[ri];dgood=np.isfinite(d);rd=d[dgood];dr=flat(route['delta'])[ri][dgood]
            all_d=flat(route['dist'])[ix];all_good=np.isfinite(all_d)
            avg=mean(rd)
            res.update(Modellzellen=int(n),Weg_erreichbar_pct=pct(all_good,n),Wegzuordnung_pct=pct(dgood,n),
                Distanz_mittel_m=avg,Distanz_P90_m=percentile(rd,90),Distanz_max_m=float(rd.max()) if rd.size else None,
                Distanz_innerhalb_pct=pct(all_good&(all_d<=limit),n),Hoehendifferenz_m=mean(dr),
                Bergauf_pct=pct(dr>1,dr.size),Bergab_pct=pct(dr< -1,dr.size),Hoehengleich_pct=pct(np.abs(dr)<=1,dr.size),
                Bringungsrichtung_deg=circular(flat(route['direction'])[ri][dgood]),
                Distanzklasse=None if avg is None else 'Kurz' if avg<=limit/3 else 'Mittel' if avg<=2*limit/3 else 'Lang' if avg<=limit else 'Über Planungsgrenze')
            if zid==NODATA:
                res.update(Weg_erreichbar_pct=None,Wegzuordnung_pct=None,Distanz_innerhalb_pct=None)
            # Where no confirmed road model exists, reachability is unknown,
            # not measured zero; special gaps retain their own status.
            if not has_seeds and key(f,'Bringungsstatus')=='Ohne Wegenetz – hydrologisch':
                res.update(Weg_erreichbar_pct=None,Wegzuordnung_pct=None,Distanz_innerhalb_pct=None)
        if 'tpi' in terrain:
            forma=flat(terrain['form'])[valid]
            mode=int(np.bincount(forma[forma>=0]).argmax()) if np.any(forma>=0) else None
            res.update(Hangneigung_mittel_pct=mean(flat(slope)[valid]),Hangneigung_P90_pct=percentile(flat(slope)[valid],90),
                Rauigkeit_m=mean(flat(terrain['rough'])[valid]),TPI_m=mean(flat(terrain['tpi'])[valid]),
                Exposition_deg=circular(flat(terrain['aspect'])[valid]),TWI_mittel=mean(flat(terrain['twi'])[valid]),
                TWI_hoch_pct=pct(flat(terrain['wet'])[valid],len(valid)),
                Gelaendeform={0:'Flach',1:'Mulde / Graben',2:'Hangfläche',3:'Rücken / Kuppe'}.get(mode))
        if procedures is not None and route_fields:
            # Uses model grid and matching road region, not smoothed edges.
            den=len(ix)
            mapping=(('Schlepper_Pruef_pct','tractor','Schlepper'),('Vollmech_Pruef_pct','mech','Harvester/Forwarder'),
                     ('Winde_Pruef_pct','winch','Windenunterstützung'),('Seil_Pruef_pct','cable_review','Seilbringung'))
            for field,k,_ in mapping:res[field]=pct(flat(procedures[k])[ri],den)
            qualified=[(res[field] or 0,txt) for field,_,txt in mapping if (res[field] or 0)>0]
            text='; '.join(t+' prüfen' for _,t in sorted(qualified,reverse=True))
            res['Verfahren_Pruefhinweis']=text or ('Keine ausreichende Modellgrundlage' if not n or not has_seeds else 'Gesondert prüfen')
            res['Seil_Luftlinie_m']=mean(flat(procedures['cabledist'])[ri])
        changes[f.id()]={layer.fields().indexFromName(k):v for k,v in res.items()}
    if not layer.dataProvider().changeAttributeValues(changes):raise QgsProcessingException('Geländestatistik konnte nicht geschrieben werden.')

def add_tree_stats(layer,source,target_crs,context,feedback):
    """One deterministic polygon assignment per input tree, no volume estimation."""
    if source is None:return
    fields=source.fields().names()
    if not {'BHD','Baumhoehe','VFM'}.issubset(fields):
        raise QgsProcessingException('Baumkataster benötigt BHD, Baumhoehe und VFM.')
    add_fields(layer,TREE_FIELDS)
    fs={f.id():f for f in layer.getFeatures()};ix=QgsSpatialIndex(layer.getFeatures());stats={i:[0,[],[],[],[]] for i in fs}
    tr=QgsCoordinateTransform(source.sourceCrs(),target_crs,context.transformContext())
    seen=set();outside=0;total=0
    for j,f in enumerate(source.getFeatures()):
        if j%1024==0:cancel(feedback)
        if not f.hasGeometry():continue
        g=QgsGeometry(f.geometry())
        if g.isEmpty() or g.isMultipart():raise QgsProcessingException('Baumkataster muss je Objekt einen einzelnen Baumpunkt enthalten.')
        if source.sourceCrs()!=target_crs:g.transform(tr)
        bid=key(f,'baum_id');run=key(f,'lauf_id')
        if bid is not None:
            token=(run,bid)
            if token in seen:raise QgsProcessingException('Doppelte Baum-ID im Baumkataster.')
            seen.add(token)
        total+=1
        matches=[i for i in ix.intersects(g.boundingBox()) if fs[i].geometry().intersects(g)]
        if not matches:outside+=1;continue
        i=min(matches,key=lambda i:(not fs[i].geometry().contains(g),i))
        a=stats[i];a[0]+=1
        for k,name in enumerate(('BHD','Baumhoehe','VFM','EFM'),1):
            v=num(f,name)
            if v is not None:a[k].append(v)
    changes={}
    for i,a in stats.items():
        n,b,h,v,e=a
        vals=[n,float(np.mean(b)) if b else None,float(np.mean(h)) if h else None,
              sum(v) if v or n==0 else None,sum(e) if e or n==0 else None,len(v),len(e)]
        changes[i]={layer.fields().indexFromName(k):x for k,x in zip(TREE_FIELDS,vals)}
    if not layer.dataProvider().changeAttributeValues(changes):raise QgsProcessingException('Baumstatistik konnte nicht geschrieben werden.')
    feedback.pushInfo(f'Baumkataster: {total-outside} von {total} Bäumen den Bringungseinheiten zugeordnet; {outside} außerhalb.')
