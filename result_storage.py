"""Permanent, named, verified user results (not Processing scratch outputs)."""
import os
import tempfile
import uuid
from qgis.PyQt.QtCore import QDir,QStandardPaths
from qgis.core import QgsProject,QgsProcessingException,QgsProcessingUtils,QgsVectorLayer,QgsVectorFileWriter

def path_only(value):
    return os.path.realpath(os.path.abspath(os.fspath(value).split('|',1)[0]))

def is_temporary_path(value,context=None):
    if not value or str(value).strip().upper()=='TEMPORARY_OUTPUT':return True
    p=os.path.normcase(path_only(value))
    roots={tempfile.gettempdir(),QDir.tempPath()}
    try:roots.add(QgsProcessingUtils.tempFolder(context))
    except (TypeError,AttributeError):roots.add(QgsProcessingUtils.tempFolder())
    for root in roots:
        if not root:continue
        r=os.path.normcase(path_only(root))
        try:
            if os.path.commonpath([p,r])==r:return True
        except ValueError:pass # different Windows drives
    return False

def default_folder(project=None,context=None):
    if project is None:project=QgsProject.instance()
    home=project.homePath() if project else ''
    if home and not is_temporary_path(home,context):
        return os.path.join(path_only(home),'Waldschaetzung')
    docs=QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation) or os.path.expanduser('~')
    result=os.path.join(path_only(docs),'Waldschaetzung')
    if is_temporary_path(result,context):
        raise QgsProcessingException('Bitte einen dauerhaften Zielordner außerhalb des temporären QGIS-Verzeichnisses auswählen.')
    return result

def permanent_folder(value,context,feedback):
    if is_temporary_path(value,context):
        dest=default_folder(context.project(),context)
        feedback.pushInfo('Temporärer Zielordner ersetzt. Dauerhafte Ergebnisse: '+dest)
    else:dest=path_only(value)
    try:os.makedirs(dest,exist_ok=True)
    except OSError as e:raise QgsProcessingException('Dauerhafter Zielordner konnte nicht angelegt werden: '+str(e))
    if is_temporary_path(dest,context):
        raise QgsProcessingException('Der Zielordner liegt im temporären Verzeichnis. Bitte einen dauerhaften Ordner wählen.')
    return dest

def unique_path(folder,base,ext='.gpkg'):
    path=os.path.join(folder,base+ext)
    i=1
    while os.path.exists(path):
        path=os.path.join(folder,f'{base}_{i:03d}'+ext);i+=1
    return path

def uri(path,name):
    return path+'|layername='+name

def read_named_package(path,names):
    layers=[QgsVectorLayer(uri(path,name),name,'ogr') for name in names]
    if not all(item_layer.isValid() for item_layer in layers):
        raise QgsProcessingException('GeoPackage unvollständig: '+path)
    return layers

def save_named_package(path,names,layers,context,feedback,permanent=True):
    """Atomic publication, explicit table names, spatial indices, no overwrites."""
    names=tuple(names);layers=tuple(layers)
    if len(names)!=len(layers) or len(set(names))!=len(names) or not layers:
        raise QgsProcessingException('Ungültige Ergebnislayer-Liste.')
    if permanent and is_temporary_path(path,context):
        raise QgsProcessingException('Ergebnisse dürfen nicht im temporären Ordner gespeichert werden.')
    stage=os.path.join(os.path.dirname(path),'.waldschaetzung_'+uuid.uuid4().hex+'.gpkg')
    try:
        for i,(name,layer) in enumerate(zip(names,layers)):
            if feedback.isCanceled():raise QgsProcessingException('Berechnung abgebrochen.')
            if not isinstance(layer,QgsVectorLayer) or not layer.isValid():
                raise QgsProcessingException('Ungültiger Ergebnislayer: '+name)
            opts=QgsVectorFileWriter.SaveVectorOptions()
            opts.driverName='GPKG';opts.layerName=name
            opts.layerOptions=['SPATIAL_INDEX=YES'] if layer.isSpatial() else []
            opts.actionOnExistingFile=(QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile if i==0 else QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer)
            ret=QgsVectorFileWriter.writeAsVectorFormatV3(layer,stage,context.transformContext(),opts)
            if ret[0]!=QgsVectorFileWriter.WriterError.NoError:
                raise QgsProcessingException('GeoPackage konnte nicht gespeichert werden: '+str(ret))
        staged=read_named_package(stage,names)
        if [item_layer.featureCount() for item_layer in staged]!=[item_layer.featureCount() for item_layer in layers]:
            raise QgsProcessingException('Vollständigkeitsprüfung des GeoPackage fehlgeschlagen.')
        del staged
        if os.path.exists(path):raise QgsProcessingException('Zieldatei existiert bereits: '+path)
        os.rename(stage,path)
    finally:
        if os.path.exists(stage):
            try:os.remove(stage)
            except OSError:pass
    return read_named_package(path,names)

def verify_permanent(layer,context=None):
    if not layer or not layer.isValid() or layer.providerType()!='ogr':
        raise QgsProcessingException('Ergebnislayer konnte nicht als GeoPackage geladen werden.')
    if not os.path.isfile(path_only(layer.source())) or not path_only(layer.source()).lower().endswith('.gpkg'):
        raise QgsProcessingException('Ergebnislayer ist keine gespeicherte GeoPackage-Datei: '+layer.name())
    if is_temporary_path(layer.source(),context) or layer.isTemporary():
        raise QgsProcessingException('Ergebnislayer liegt im temporären Verzeichnis: '+layer.name())

def add_permanent(layer,context,feedback=None):
    verify_permanent(layer,context)
    project=context.project()
    if project is None:return
    for old in project.mapLayers().values():
        if isinstance(old,QgsVectorLayer) and old.source()==layer.source():
            old.setName(layer.name());return old
    project.addMapLayer(layer)
    return layer

def save_styles(layers,feedback):
    from .presentation import configure_table,save_default_style
    for layer in layers:configure_table(layer)
    for layer in reversed(layers):save_default_style(layer,feedback)
