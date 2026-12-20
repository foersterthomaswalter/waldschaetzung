"""Descriptive forest metrics, stable compartment identifiers and printable profiles."""
import math, uuid, html
from collections import Counter, defaultdict
from qgis.core import QgsFeature, QgsSpatialIndex, QgsProcessingException, QgsField
from qgis.PyQt.QtCore import QVariant

DBH_CLASSES=[(0,10,'0–<10'),(10,20,'10–<20'),(20,30,'20–<30'),(30,40,'30–<40'),
             (40,50,'40–<50'),(50,60,'50–<60'),(60,70,'60–<70'),(70,float('inf'),'≥70')]
DBH_FIELDS=['BHD_K'+str(x[0]) for x in DBH_CLASSES]
HEIGHT_CLASSES=[(0,5),(5,15),(15,25),(25,float('inf'))]
HEIGHT_FIELDS=['Hoehenklasse_'+str(x[0]) for x in HEIGHT_CLASSES]
STRUCTURE_FIELDS=[(n,QVariant.Int) for n in DBH_FIELDS+HEIGHT_FIELDS]+[
 ('HD_gt80_pct',QVariant.Double),('HD_gt100_pct',QVariant.Double),
 ('Baumarten_Anzahl',QVariant.Int),('Hauptbaumart',QVariant.String),
 ('Hauptbaumart_pct',QVariant.Double),('Inventurhinweis',QVariant.String)]
DIAMETER_COLUMNS=['GST','Unterabteilung','ua_id','BHD_Klasse','Stammzahl','Stammzahl_pro_ha','VFM_gesamt','EFM_gesamt','Grundflaeche_m2']

def structure(points, dbh, heights, pairs):
    from .forest_metrics import species,UNKNOWN
    n=len(points)
    types=Counter(species(f) for f in points if species(f)!=UNKNOWN)
    main, count=sorted(types.items(),key=lambda x:(-x[1],x[0]))[0] if types else (None,0)
    out={name:sum(lo<=v<hi for v in dbh) for name,(lo,hi,_) in zip(DBH_FIELDS,DBH_CLASSES)}
    out.update({name:sum(lo<=v<hi for v in heights) for name,(lo,hi) in zip(HEIGHT_FIELDS,HEIGHT_CLASSES)})
    out.update({'HD_gt80_pct':100*sum(100*h/b>80 for b,h in pairs)/len(pairs) if pairs else None,
                'HD_gt100_pct':100*sum(100*h/b>100 for b,h in pairs)/len(pairs) if pairs else None,
                'Baumarten_Anzahl':len(types),'Hauptbaumart':main,
                'Hauptbaumart_pct':100*count/n if n and types else None,
                'Inventurhinweis':('Keine erkannten Bäume; Bodenprüfung' if n==0 else
                    'Wenige erkannte Bäume; Bodenprüfung' if n<3 else
                    'H/D > 80 bei ≥ 50 % der gültigen Bäume; vor Ort prüfen' if pairs and sum(100*h/b>80 for b,h in pairs)/len(pairs)>=.5 else
                    'Modellwerte; kein Nachweis der Bestandesstabilität')})
    return out

def diameter_records(area,points,ha):
    from .forest_metrics import key,num,known_sum
    groups=defaultdict(list)
    for f in points:
        d=num(f,'BHD')
        label=next((label for lo,hi,label in DBH_CLASSES if d is not None and d>0 and lo<=d<hi),'Unbekannt')
        groups[label].append(f)
    for label in [a[2] for a in DBH_CLASSES]+['Unbekannt']:
        fs=groups[label];n=len(fs)
        yield {'GST':key(area,'GST'),'Unterabteilung':key(area,'Unterabteilung'),'ua_id':key(area,'ua_id'),
               'BHD_Klasse':label,'Stammzahl':n,'Stammzahl_pro_ha':n/ha if ha else None,
               'VFM_gesamt':known_sum([v for f in fs if (v:=num(f,'VFM')) is not None],n),
               'EFM_gesamt':known_sum([v for f in fs if (v:=num(f,'EFM')) is not None],n),
               'Grundflaeche_m2':sum(math.pi/4*(d/100)**2 for f in fs if (d:=num(f,'BHD')) is not None and d>0) if label!='Unbekannt' or not n else None}

def compartment_ids(layer, previous, context, feedback, manual=False, threshold=.8):
    """Reuse IDs only for explicit manual IDs or mutual unique majority overlap.
    New/split/merged ambiguous units receive new IDs; no geometry hash pretend persistence."""
    from .forest_metrics import key,poly
    from qgis.core import QgsCoordinateTransform
    fs=list(layer.getFeatures())
    if previous is not None:
        if 'ua_id' not in previous.fields().names() or 'GST' not in previous.fields().names():
            if not manual:raise QgsProcessingException('Vorherige Unterabteilungen benötigen ua_id und GST.')
            previous=None
    old={}; ix=QgsSpatialIndex(); used=set()
    if previous is not None:
        tr=QgsCoordinateTransform(previous.crs(),layer.crs(),context.transformContext()) if previous.crs()!=layer.crs() else None
        for f in previous.getFeatures():
            ident=key(f,'ua_id')
            if not ident:
                if manual:continue
                raise QgsProcessingException('Vorherige Unterabteilung ohne ua_id.')
            if ident in used:raise QgsProcessingException('Vorherige ua_id mehrfach vorhanden.')
            used.add(ident)
            g=poly(f.geometry())
            if tr:g.transform(tr)
            if g.isEmpty():continue
            nf=QgsFeature(f);nf.setGeometry(g);ix.addFeature(nf);old[f.id()]=(ident,key(f,'GST'),key(f,'Unterabteilung'),g)
    forward=defaultdict(list);backward=defaultdict(list)
    for f in fs:
        g=f.geometry()
        if feedback.isCanceled():raise QgsProcessingException('Berechnung abgebrochen.')
        for i in ix.intersects(g.boundingBox()):
            ident,gst,name,og=old[i]
            if gst != key(f,'GST'):continue
            a=g.intersection(og).area()
            if a>0 and a>=threshold*g.area() and a>=threshold*og.area():
                forward[f.id()].append(i);backward[i].append(f.id())
    layer.dataProvider().addAttributes([QgsField('ua_id',QVariant.String,len=36),QgsField('UA_ID_Status',QVariant.String,len=40)])
    layer.updateFields(); id_i=layer.fields().indexOf('ua_id'); state_i=layer.fields().indexOf('UA_ID_Status')
    changes={}; retained=0
    for f in fs:
        candidates=forward[f.id()]
        if len(candidates)==1 and len(backward[candidates[0]])==1:
            ident=old[candidates[0]][0];status='Übernommen (Flächenabgleich)';retained+=1
        else:ident=str(uuid.uuid4());status='Neu'
        changes[f.id()]={id_i:ident,state_i:status}
    if not layer.dataProvider().changeAttributeValues(changes):raise QgsProcessingException('Unterabteilungs-IDs konnten nicht gespeichert werden.')
    feedback.pushInfo(f'Unterabteilungs-IDs: {retained} übernommen, {len(fs)-retained} neu.')

def profiles(path, rows):
    """Self-contained print view, no external browser calls or dependencies."""
    def esc(x):return html.escape(str(x)) if x is not None else '–'
    def fmt(x,d=2):return ('{:,.{}f}'.format(x,d).replace(',','_').replace('.',',').replace('_','.')) if isinstance(x,(int,float)) else esc(x)
    cards=[]
    for r in rows:
        counts=[r.get(n) or 0 for n in DBH_FIELDS];mx=max(counts+[1])
        bars=''.join(f'<div class="bar"><span>{esc(c[2])}</span><b style="width:{100*n/mx:.2f}%"></b><span>{n}</span></div>' for c,n in zip(DBH_CLASSES,counts))
        details=[('Fläche (ha)','Flaeche_ha',2),('Stammzahl','Stammzahl',0),('Stämme/ha','Stammzahl_pro_ha',0),
          ('Mittlere Höhe (m)','mittlere_Hoehe_m',2),('Mittlerer BHD (cm)','BHD_mittel_cm',0),
          ('Grundfläche (m²/ha)','Grundflaeche_m2_ha',2),('Vorratsfestmeter (Vfm/ha)','VFM_pro_ha',2),
          ('Erntefestmeter (Efm/ha)','EFM_pro_ha',2),('Überschirmung (%)','Ueberschirmung_pct',2),
          ('H/D > 80 (%)','HD_gt80_pct',2),('Hauptbaumart','Hauptbaumart',0),
          ('Bestandesklasse','Bestandesklasse',0),('Bringung','Bringungsanteile',0)]
        dl=''.join(f'<dt>{html.escape(label)}</dt><dd>{fmt(r.get(k),d)}</dd>' for label,k,d in details)
        cards.append(f'<section><h2>Grundstück {esc(r.get("GST"))} · Unterabteilung {esc(r.get("Unterabteilung"))}</h2><small>{esc(r.get("ua_id"))}</small><div class="cols"><dl>{dl}</dl><div><h3>BHD-Klassen (cm / Stämme)</h3>{bars}</div></div><p>{esc(r.get("Inventurhinweis"))}</p><small>Ausgewertete Modellbäume; nicht mit terrestrischer Vollinventur gleichzusetzen.</small></section>')
    with open(path,'w',encoding='utf-8') as f:
        f.write('''<!doctype html><html lang="de"><meta charset="utf-8"><title>Bestandessteckbriefe</title><style>
body{font:15px Arial,sans-serif;color:#20382b;margin:32px auto;max-width:950px;padding:0 18px}h1{font-size:28px}h2{font-size:20px;margin-top:0}section{border:1px solid #cad7cc;border-radius:8px;margin:18px 0;padding:24px;break-inside:avoid}small{color:#56665b}.cols{display:grid;grid-template-columns:1.2fr 1fr;gap:24px}dl{display:grid;grid-template-columns:1fr 1fr;gap:7px;margin:16px 0}dd{margin:0;text-align:right;font-weight:bold}.bar{display:grid;grid-template-columns:58px 1fr 35px;align-items:center;margin:8px 0;gap:8px}.bar b{background:#54875f;height:14px;min-width:0}.bar span:last-child{text-align:right}button{padding:10px 16px;border:0;background:#245b39;color:white;border-radius:5px}@media print{body{margin:0;padding:0}button{display:none}section{break-after:page;border:0;margin:0;padding:10px}}@media(max-width:600px){.cols{display:block}}</style><body><h1>Forstliche Bestandessteckbriefe</h1><p>Modellbasierte Auswertung je Unterabteilung · H/D-Schwellen sind beschreibende Prüfhilfen, keine Gefahrenklassifizierung.</p><button onclick="window.print()">Drucken / PDF speichern</button>'''+''.join(cards)+'</body></html>')
