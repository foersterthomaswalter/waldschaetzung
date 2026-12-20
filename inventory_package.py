"""One authoritative inventory: three layers in one collision-safe GeoPackage."""
import os
import uuid
from osgeo import ogr
from qgis.PyQt.QtCore import QVariant
from qgis.core import (QgsFeature,QgsField,QgsFields,QgsVectorLayer,QgsVectorFileWriter,
                       QgsProcessingException,QgsWkbTypes)
from .forest_metrics import key,val,enrich_areas,UNKNOWN

NAMES=('Baumkataster','Baumkronen','Bestandesklassen')
CLASS_FIELDS=(('baumart',QVariant.String),('referenz',QVariant.String),
              ('konfidenz_pct',QVariant.Double),('zuordnung',QVariant.String),
              ('rgb_krone_m2',QVariant.Double),('form_kompakt',QVariant.Double),
              ('form_kegel',QVariant.Double))
STAND_FIELDS=('Baumarten_VFM','Baumarten_Stammzahl','Baumarten_EFM','Klassifiziert_pct')

from .result_storage import unique_path,uri,read_named_package,save_named_package

def path_for(folder):
    return unique_path(folder,'Bestand')

def read_package(path):
    return read_named_package(path,NAMES)

def species_layers(tops,crowns,classified_tops=None,classified_crowns=None,status='Deaktiviert',feedback=None):
    """Enrich original features without changing IDs, geometries or inventory values."""
    by_tree={}
    if classified_tops is not None:
        for f in classified_tops.getFeatures():
            ident=key(f,'baum_id')
            by_tree[ident]={n:val(f,n) for n,_ in CLASS_FIELDS[:4]}
    if classified_crowns is not None:
        for f in classified_crowns.getFeatures():
            ident=key(f,'baum_id')
            if ident in by_tree and by_tree[ident].get('baumart')==val(f,'baumart'):
                by_tree[ident].update({'rgb_krone_m2':val(f,'krone_m2'),
                   'form_kompakt':val(f,'form_kompakt'),'form_kegel':val(f,'form_kegel')})
    def build(src,name):
        layer=QgsVectorLayer(QgsWkbTypes.displayString(src.wkbType()),name,'memory')
        layer.setCrs(src.crs())
        fields=QgsFields(src.fields())
        for n,t in CLASS_FIELDS:
            if fields.indexFromName(n)<0:fields.append(QgsField(n,t))
        layer.dataProvider().addAttributes(list(fields));layer.updateFields()
        batch=[]
        for i,old in enumerate(src.getFeatures()):
            if feedback and i%1024==0 and feedback.isCanceled():raise QgsProcessingException('Berechnung abgebrochen.')
            attrs={n:val(old,n) for n in src.fields().names()}
            attrs.update({n:None for n,_ in CLASS_FIELDS})
            attrs['baumart']=UNKNOWN;attrs['zuordnung']=status
            match=by_tree.get(key(old,'baum_id'))
            if match:attrs.update(match)
            f=QgsFeature(layer.fields());f.setGeometry(old.geometry())
            f.setAttributes([attrs.get(n) for n in layer.fields().names()])
            batch.append(f)
            if len(batch)>=2048:
                if not layer.dataProvider().addFeatures(batch)[0]:raise QgsProcessingException('Baumdaten konnten nicht kopiert werden.')
                batch=[]
        if batch and not layer.dataProvider().addFeatures(batch)[0]:raise QgsProcessingException('Baumdaten konnten nicht kopiert werden.')
        layer.updateExtents()
        return layer
    return build(tops,NAMES[0]),build(crowns,NAMES[1])

def save_package(path,layers,context,feedback):
    return save_named_package(path,NAMES,layers,context,feedback)

def publish_inventory(layers,context,feedback):
    """Show the current, complete inventory under one group, without duplicates.
    Previous plugin-owned result groups are archived, never deleted from disk.
    """
    from .result_storage import verify_permanent,path_only
    layers=list(layers)
    for layer in layers:verify_permanent(layer,context)
    project=context.project()
    if project is None:return layers
    root=project.layerTreeRoot()
    def source_key(layer):
        source=layer.source()
        return (os.path.normcase(path_only(source)),tuple(source.split('|')[1:]))
    path=os.path.normcase(path_only(layers[0].source()))
    groups=[g for g in root.children() if hasattr(g,'findGroups') and g.customProperty('waldschaetzung/bestand',False)]
    group=next((g for g in groups if g.customProperty('waldschaetzung/bestand_path','')==path),None)
    old=[g for g in groups if g is not group]
    if old:
        archive=next((g for g in root.children() if hasattr(g,'findGroups') and g.customProperty('waldschaetzung/bestand_archive',False)),None)
        if archive is None:
            archive=root.insertGroup(0,'Frühere Bestandsergebnisse')
            archive.setCustomProperty('waldschaetzung/bestand_archive',True)
        for g in old:
            clone=g.clone();archive.addChildNode(clone);root.removeChildNode(g)
            clone.setExpanded(False);clone.setItemVisibilityChecked(False)
        archive.setExpanded(False);archive.setItemVisibilityChecked(False)
    if group is None:
        group=root.insertGroup(0,'Bestand')
        group.setCustomProperty('waldschaetzung/bestand',True)
        group.setCustomProperty('waldschaetzung/bestand_path',path)
    published=[]
    for fresh,kind in zip(layers,NAMES):
        wanted=source_key(fresh)
        existing=next((item_layer for item_layer in project.mapLayers().values()
                       if isinstance(item_layer,QgsVectorLayer) and item_layer.providerType()=='ogr' and source_key(item_layer)==wanted),None)
        layer=existing if existing is not None else fresh
        layer.setName(kind)
        if existing is None:project.addMapLayer(layer,False)
        node=root.findLayer(layer.id())
        if node is None:
            node=group.addLayer(layer)
        else:
            clone=node.clone();group.addChildNode(clone);node.parent().removeChildNode(node)
            node=clone
        node.setItemVisibilityChecked(True);node.setExpanded(False)
        published.append(layer)
    group.setItemVisibilityChecked(True);group.setExpanded(True)
    return published

def copy_inventory(source,folder,context,feedback,replace_project=False):
    """Rescue an existing complete inventory without a new calculation.
    Only repoint explicitly requested project layers after the full new
    GeoPackage is verified. Never overwrite/delete the old source.
    """
    from .result_storage import permanent_folder,path_only,verify_permanent,add_permanent
    from .presentation import style_inventory,save_default_style
    oldpath=path_only(source)
    old=read_package(oldpath)
    project=context.project()
    active=[]
    if project and replace_project:
        for item_layer in project.mapLayers().values():
            if isinstance(item_layer,QgsVectorLayer) and item_layer.providerType()=='ogr' and path_only(item_layer.source())==oldpath:
                name=next((n for n in NAMES if 'layername='+n in item_layer.source().split('|')[1:]),None)
                if name:
                    if item_layer.isEditable() or item_layer.subsetString():
                        raise QgsProcessingException('Bitte Bearbeitung beenden und Layerfilter entfernen, bevor das gesamte GeoPackage gespeichert wird.')
                    active.append((item_layer,name,item_layer.source(),item_layer.name()))
    dest=path_for(permanent_folder(folder,context,feedback))
    new=save_package(dest,old,context,feedback)
    for item_layer,name in zip(new,NAMES):
        verify_permanent(item_layer,context)
        style_inventory(item_layer,name,feedback,persist=False)
    for item_layer in reversed(new):save_default_style(item_layer,feedback)
    del item_layer,new
    new=read_package(dest)
    if replace_project and project:
        changed=[]
        try:
            from qgis.core import QgsDataProvider
            for item_layer,name,original,oldname in active:
                changed.append((item_layer,original,oldname))
                item_layer.setDataSource(uri(dest,name),name,'ogr',QgsDataProvider.ProviderOptions(),True)
                verify_permanent(item_layer,context)
                item_layer.triggerRepaint()
        except Exception:
            # restore project links if repointing a loaded layer failed;
            # completed copy remains available on disk for manual loading.
            for item_layer,original,oldname in reversed(changed):
                item_layer.setDataSource(original,oldname,'ogr',QgsDataProvider.ProviderOptions(),True)
            raise
        publish_inventory(new,context,feedback)
    return dest

def package_for(tops,crowns):
    """Only our named, complete package can be updated in place."""
    if not tops or not crowns or not tops.isValid() or not crowns.isValid():return None
    def source(layer):
        p,*opts=layer.source().split('|')
        return os.path.realpath(p),opts
    p,t=source(tops);q,c=source(crowns)
    if os.path.normcase(p)!=os.path.normcase(q) or not p.lower().endswith('.gpkg'):return None
    if 'layername=Baumkataster' not in t or 'layername=Baumkronen' not in c:return None
    if not os.path.isfile(p):return None
    try:
        layers=read_package(p)
        if not all(set(n for n,_ in CLASS_FIELDS).issubset(item_layer.fields().names()) for item_layer in layers[:2]):return None
        if not set(STAND_FIELDS+('Bestand_ID','lauf_id')).issubset(layers[2].fields().names()):return None
        return p
    except Exception:return None

def update_package(path,classified_tops,classified_crowns,context,feedback):
    """Update only classification attributes. OGR transaction covers all tables."""
    from .training_points import validate_classified_points
    old_tops,old_crowns,old_stands=read_package(path)
    if 'Kalibrierverfahren' in old_tops.fields().names():
        raise QgsProcessingException('Bitte den unkalibrierten Ausgangsbestand klassifizieren und anschließend erneut kalibrieren.')
    validate_classified_points(old_tops,classified_tops,feedback)
    new_tops,new_crowns=species_layers(old_tops,old_crowns,classified_tops,classified_crowns,
                                      'Nicht klassifiziert',feedback)
    known=sum(key(f,'baumart') not in (None,UNKNOWN) for f in new_tops.getFeatures())
    if not known:raise QgsProcessingException('Keine klassifizierten Bäume; Bestand bleibt unverändert.')
    new_stands,_=enrich_areas(old_stands,new_tops,new_crowns,old_stands.crs(),context,feedback)
    specs=((old_tops,new_tops,'baum_id',tuple(n for n,_ in CLASS_FIELDS)),
           (old_crowns,new_crowns,'fid',tuple(n for n,_ in CLASS_FIELDS)),
           (old_stands,new_stands,'Bestand_ID',STAND_FIELDS+tuple(n for n in ('Baumarten_Anzahl','Hauptbaumart','Hauptbaumart_pct') if n in old_stands.fields().names())))
    changes=[]
    for name,(old,new,id_field,fields) in zip(NAMES,specs):
        #(Crown fid is preserved as an attribute in our copied original layer.)
        values={}
        for f in new.getFeatures():
            k=key(f,id_field)
            if k is None or k in values:raise QgsProcessingException(f'{name}: ID ist nicht eindeutig.')
            values[k]=tuple(val(f,n) for n in fields)
        rows=[]
        for f in old.getFeatures():
            k=key(f,id_field)
            if k not in values:raise QgsProcessingException(f'{name}: Bestandesdaten stimmen nicht überein.')
            rows.append((f.id(),values.pop(k)))
        if values:raise QgsProcessingException(f'{name}: Bestandesdaten stimmen nicht überein.')
        changes.append((name,fields,rows))
    # Close our read layers before writing (Windows file locks).
    del old_tops,old_crowns,old_stands,new_tops,new_crowns,new_stands,specs,old,new
    ds=ogr.Open(path,1)
    if ds is None:raise QgsProcessingException('GeoPackage ist nicht beschreibbar. Bitte Schreibrechte/Layerbearbeitung prüfen.')
    if ds.StartTransaction()!=ogr.OGRERR_NONE:raise QgsProcessingException('GeoPackage-Transaktion konnte nicht gestartet werden.')
    try:
        for name,fields,rows in changes:
            lyr=ds.GetLayerByName(name)
            for i,(fid,values) in enumerate(rows):
                if i%1024==0 and feedback.isCanceled():raise QgsProcessingException('Berechnung abgebrochen.')
                f=lyr.GetFeature(fid)
                if f is None:raise QgsProcessingException('Baum-/Bestandes-ID nicht mehr vorhanden.')
                for n,v in zip(fields,values):
                    if v is None:f.SetFieldNull(f.GetFieldIndex(n))
                    else:f.SetField(n,v)
                if lyr.SetFeature(f)!=ogr.OGRERR_NONE:raise QgsProcessingException('Aktualisierung fehlgeschlagen: '+name)
        if ds.CommitTransaction()!=ogr.OGRERR_NONE:raise QgsProcessingException('GeoPackage konnte nicht aktualisiert werden.')
    except Exception:
        ds.RollbackTransaction()
        raise
    finally:
        lyr=None;ds=None
    feedback.pushInfo(f'Baumarten in allen drei Bestandeslayern aktualisiert; {known} Bäume klassifiziert.')
