"""Separate presentation metadata from native Processing's temporary inputs.

QGIS cannot transfer field aliases/comments to scratch layers and emits two
warnings per affected field. Do not suppress QGIS feedback or touch user
sources: make a clean, context-owned copy only if display metadata exists.
"""
from qgis.core import (
    QgsFeature, QgsField, QgsFields, QgsFeatureRequest, QgsFeatureSink,
    QgsMemoryProviderUtils, QgsProcessingException, QgsProcessingFeatureSource,
)

def calculation_fields(source_fields):
    """Copy physical field schema, leaving presentation metadata out of sinks."""
    fields=QgsFields()
    for f in source_fields:
        field=QgsField(f)
        field.setAlias('')
        field.setComment('')
        if not fields.append(field):
            raise QgsProcessingException(f'Feld {field.name()} konnte nicht für die Berechnung übernommen werden.')
    return fields

def calculation_input(algorithm, parameters, name, context, feedback, source=None):
    """Return original parameter or alias/comment-free memory layer.

    Resolve with parameterAsSource to honor selected features, feature limits,
    subset filters and Processing filter expressions. Preserve all physical
    field names, value types, attribute values and geometries. In particular,
    do not drop invalid geometry in this initial copy: native:fixgeometries
    should repair it and report genuine errors in the usual way.
    """
    if source is None:
        source=algorithm.parameterAsSource(parameters,name,context)
    if source is None:
        raise QgsProcessingException(f'Ungültiger Eingabelayer: {name}')
    if not any(f.alias() or f.comment() for f in source.fields()):
        return parameters[name]
    if feedback.isCanceled():
        raise QgsProcessingException('Berechnung abgebrochen.')
    fields=calculation_fields(source.fields())
    layer=QgsMemoryProviderUtils.createMemoryLayer(
        'Arbeitskopie '+source.sourceName(),fields,source.wkbType(),source.sourceCrs(),False)
    if layer is None or not layer.isValid() or layer.fields().names()!=fields.names():
        raise QgsProcessingException('Temporäre Arbeitskopie konnte nicht angelegt werden.')
    provider=layer.dataProvider()
    count=0
    batch=[]
    def insert(features):
        if features and not provider.addFeatures(features,QgsFeatureSink.Flag.FastInsert)[0]:
            raise QgsProcessingException('Objekte konnten nicht in die temporäre Arbeitskopie übernommen werden.')
    for f in source.getFeatures(QgsFeatureRequest(),QgsProcessingFeatureSource.Flag.FlagSkipGeometryValidityChecks):
        if count%2048==0 and feedback.isCanceled():
            raise QgsProcessingException('Berechnung abgebrochen.')
        nf=QgsFeature(layer.fields())
        if f.hasGeometry():
            nf.setGeometry(f.geometry())
        nf.setAttributes(f.attributes())
        batch.append(nf)
        count+=1
        if len(batch)>=2048:
            insert(batch)
            batch=[]
    insert(batch)
    layer.updateExtents()
    if layer.featureCount()!=count or any(f.alias() or f.comment() for f in layer.fields()):
        raise QgsProcessingException('Überprüfung der temporären Arbeitskopie fehlgeschlagen.')
    context.temporaryLayerStore().addMapLayer(layer)
    return layer
