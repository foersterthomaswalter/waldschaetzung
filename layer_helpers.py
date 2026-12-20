"""Shared QGIS memory layer helpers for inventory calculations."""
from qgis.core import QgsProcessingException,QgsVectorLayer,QgsFeature,QgsWkbTypes

def memory(name,wkb,crs,fields):
    l=QgsVectorLayer(QgsWkbTypes.displayString(wkb),name,'memory');l.setCrs(crs)
    l.dataProvider().addAttributes(list(fields));l.updateFields();return l

def add(layer,rows):
    fs=[]
    for g,attrs in rows:
        f=QgsFeature(layer.fields())
        if g is not None:f.setGeometry(g)
        f.setAttributes([attrs.get(n) for n in layer.fields().names()]);fs.append(f)
    if fs and not layer.dataProvider().addFeatures(fs)[0]:raise QgsProcessingException('Ergebnisdaten konnten nicht geschrieben werden.')
    layer.updateExtents()

