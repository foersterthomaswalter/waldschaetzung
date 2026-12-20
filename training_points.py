"""CRS-aware point training before crown creation, with auditable unambiguous matches."""
import json
import math
from collections import Counter, defaultdict
from qgis.PyQt.QtCore import QVariant
from qgis.core import (QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsGeometry,
                       QgsPointXY, QgsVectorLayer, QgsSpatialIndex, QgsFeature, QgsField,
                       QgsProcessingException)
from .forest_metrics import key, val

def crs_from_text(text):
    crs=QgsCoordinateReferenceSystem(str(text or ''))
    if not crs.isValid() and text:
        crs.createFromWkt(str(text))
    if not crs.isValid():
        raise QgsProcessingException('Trainingspunkte benötigen ein gültiges Koordinatensystem.')
    return crs

def crs_text(crs):
    return crs.authid() or crs.toWkt()

def parse_training(payload):
    """Support new point JSON and previous crown training JSON; never reuse old FIDs."""
    try:
        if isinstance(payload,str): payload=json.loads(payload)
        if not isinstance(payload,dict) or not isinstance(payload.get('samples'),list):
            raise ValueError('JSON benötigt samples-Liste')
        rows=[]; canonical={}
        for i,s in enumerate(payload['samples'],1):
            species=str(s.get('species') or '').strip()
            if not species or species.casefold()=='nicht klassifiziert':
                raise ValueError(f'Punkt {i}: gültige Baumart fehlt')
            species=canonical.setdefault(species.casefold(),species)
            x,y=float(s['x']),float(s['y'])
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ValueError(f'Punkt {i}: ungültige Koordinaten')
            crs=crs_from_text(s.get('crs') or payload.get('crs'))
            rows.append({'species':species,'x':x,'y':y,'crs':crs_text(crs)})
        return rows
    except QgsProcessingException:
        raise
    except Exception as e:
        raise QgsProcessingException('Ungültige Trainingsdaten: '+str(e))

def transform_point(row, target, transform_context):
    source=crs_from_text(row['crs'])
    p=QgsPointXY(row['x'],row['y'])
    if source!=target: p=QgsCoordinateTransform(source,target,transform_context).transform(p)
    if not (math.isfinite(p.x()) and math.isfinite(p.y())):
        raise QgsProcessingException('Trainingspunkt konnte nicht transformiert werden.')
    return p

def assign_training(rows, crowns, tops, context, feedback, lauf_id):
    """Return one sample per unequivocally assigned crown, plus audit of every point.

    No nearest-neighbor fallback: outside or shared-boundary points stay unassigned.
    Crowns with contradictory species labels are excluded entirely from training.
    """
    crs=crowns.crs()
    if tops.crs()!=crs:
        raise QgsProcessingException('Kronen und Baumpunkte müssen im gleichen CRS vorliegen.')
    tree_by_key={}
    for i,f in enumerate(tops.getFeatures()):
        if i%2048==0 and feedback.isCanceled(): raise QgsProcessingException('Berechnung abgebrochen.')
        ident=key(f,'baum_id')
        if ident is None or ident in tree_by_key:
            raise QgsProcessingException('Baumpunkt-ID fehlt oder ist nicht eindeutig.')
        tree_by_key[ident]=f
    crown_feats={}; index=QgsSpatialIndex()
    for i,f in enumerate(crowns.getFeatures()):
        if i%2048==0 and feedback.isCanceled(): raise QgsProcessingException('Berechnung abgebrochen.')
        if not f.geometry().isEmpty():
            crown_feats[f.id()]=f
            index.addFeature(f)
    audits=[]; claims=defaultdict(list)
    for i,row in enumerate(rows,1):
        if feedback.isCanceled(): raise QgsProcessingException('Berechnung abgebrochen.')
        try:
            point=transform_point(row,crs,context.transformContext())
            geom=QgsGeometry.fromPointXY(point)
        except Exception as e:
            # A bad coordinate transform is visible rather than silently discarded.
            audits.append({'nr':i,'species':row['species'],'geom':QgsGeometry(),
                           'baum_id':None,'fid':None,'status':'CRS-Transformation fehlgeschlagen',
                           'x_orig':row['x'],'y_orig':row['y'],'crs_orig':row['crs']})
            feedback.pushWarning(f'Trainingspunkt {i}: {e}')
            continue
        hits=[fid for fid in index.intersects(geom.boundingBox())
              if crown_feats[fid].geometry().intersects(geom)]
        audit={'nr':i,'species':row['species'],'geom':geom,'baum_id':None,'fid':None,
               'status':'','x_orig':row['x'],'y_orig':row['y'],'crs_orig':row['crs']}
        audits.append(audit)
        if not hits: audit['status']='Außerhalb aller Kronen';continue
        if len(hits)!=1: audit['status']='Mehrere Kronen / Grenze';continue
        f=crown_feats[hits[0]];ident=key(f,'baum_id')
        audit['baum_id']=ident;audit['fid']=f.id()
        tree=tree_by_key.get(ident)
        if tree is None or key(tree,'lauf_id')!=lauf_id or key(f,'lauf_id')!=lauf_id or not f.geometry().intersects(tree.geometry()):
            audit['status']='Keine eindeutige Baumpunktzuordnung';continue
        claims[f.id()].append(audit)
    samples=[]
    for fid,items in claims.items():
        labels={a['species'].casefold() for a in items}
        if len(labels)>1:
            for a in items:a['status']='Konflikt: unterschiedliche Baumarten'
            continue
        a=items[0];a['status']='Zuordnung eindeutig'
        for b in items[1:]:b['status']='Duplikat: gleiche Baumart'
        p=a['geom'].asPoint()
        samples.append({'fid':fid,'species':a['species'],'x':p.x(),'y':p.y()})
    counts=Counter(a['status'] for a in audits)
    feedback.pushInfo(f'Trainingspunkte: {len(rows)}, eindeutige Trainingskronen: {len(samples)}.')
    for status,count in sorted(counts.items()):
        if status=='Zuordnung eindeutig':continue
        feedback.pushWarning(f'{count} Trainingspunkte: {status}.')
    return samples,audits

def audit_layer(audits,crs,lauf_id):
    layer=QgsVectorLayer('Point','Trainingspunkte_Zuordnung','memory');layer.setCrs(crs)
    layer.dataProvider().addAttributes([
        QgsField('punkt_nr',QVariant.Int),QgsField('baumart',QVariant.String),
        QgsField('baum_id',QVariant.String),QgsField('kronen_fid',QVariant.LongLong),
        QgsField('status',QVariant.String),QgsField('lauf_id',QVariant.String),
        QgsField('x_original',QVariant.Double),QgsField('y_original',QVariant.Double),
        QgsField('crs_original',QVariant.String)])
    layer.updateFields()
    fs=[]
    for a in audits:
        f=QgsFeature(layer.fields());f.setGeometry(a['geom'])
        f.setAttributes([a['nr'],a['species'],a['baum_id'],a['fid'],a['status'],lauf_id,
                         a['x_orig'],a['y_orig'],a['crs_orig']])
        fs.append(f)
    ok,_=layer.dataProvider().addFeatures(fs)
    if not ok: raise QgsProcessingException('Prüflayer der Trainingspunkte konnte nicht erstellt werden.')
    layer.updateExtents()
    return layer

def validate_classified_points(original,classified,feedback):
    """Prove the classifier preserved every point, its position and volume attributes."""
    fields=('lauf_id','GST','Baumhoehe','BHD','VFM','EFM','kronen_m2','kronen_gesamt_m2','kronen_methode')
    old={key(f,'baum_id'):f for f in original.getFeatures()}
    new={}
    for i,f in enumerate(classified.getFeatures()):
        if i%2048==0 and feedback.isCanceled():raise QgsProcessingException('Berechnung abgebrochen.')
        ident=key(f,'baum_id')
        if ident in new:raise QgsProcessingException('Klassifikation enthält doppelte Baum-ID.')
        new[ident]=f
    if set(old)!=set(new) or None in new or len(old)!=original.featureCount():
        raise QgsProcessingException('Baumpunktbilanz der Klassifikation stimmt nicht.')
    for ident,f in old.items():
        g=new[ident]
        if f.geometry().distance(g.geometry())>1e-8 or any(val(f,n)!=val(g,n) for n in fields):
            raise QgsProcessingException(f'Originalwerte von Baum {ident} wurden verändert.')
    feedback.pushInfo(f'Baumpunkt-/Volumenprüfung: alle {len(old)} Originalbaumpunkte unverändert.')
    return new
