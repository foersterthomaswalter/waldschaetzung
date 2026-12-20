"""Shared QGIS memory layer helpers for inventory calculations."""
from qgis.core import QgsProcessingException,QgsVectorLayer,QgsFeature,QgsWkbTypes

def memory(name,wkb,crs,fields):
    memory_layer=QgsVectorLayer(QgsWkbTypes.displayString(wkb),name,'memory');memory_layer.setCrs(crs)
    memory_layer.dataProvider().addAttributes(list(fields));memory_layer.updateFields();return memory_layer

def add(layer,rows):
    fs=[]
    for g,attrs in rows:
        f=QgsFeature(layer.fields())
        if g is not None:f.setGeometry(g)
        f.setAttributes([attrs.get(n) for n in layer.fields().names()]);fs.append(f)
    if fs and not layer.dataProvider().addFeatures(fs)[0]:raise QgsProcessingException('Ergebnisdaten konnten nicht geschrieben werden.')
    layer.updateExtents()

