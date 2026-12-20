"""R-tree preparation for the plugin's own intermediate spatial layers."""
from qgis.core import (QgsFeatureSource,QgsProcessingException,
                       QgsProcessingUtils,QgsVectorLayer)

# All operands of these native algorithms in Waldschätzung are freshly
# created memory layers or plugin-owned output files, never user originals.
SPATIAL_OPERANDS={
    'native:joinattributesbylocation':('INPUT','JOIN'),
    'native:joinbylocationsummary':('INPUT','JOIN'),
    'native:intersection':('INPUT','OVERLAY'),
    'native:clip':('INPUT','OVERLAY'),
}

def ensure_index(value,context,feedback):
    if value is None:return value
    if feedback.isCanceled():raise QgsProcessingException('Berechnung abgebrochen.')
    layer=QgsProcessingUtils.mapLayerFromString(value,context) if isinstance(value,str) else value
    if not isinstance(layer,QgsVectorLayer) or not layer.isValid() or not layer.isSpatial():
        return value
    if layer.hasSpatialIndex()==QgsFeatureSource.SpatialIndexPresence.SpatialIndexPresent:return value
    # The memory provider also supports creating its R-tree after insertion.
    try:
        ok=layer.dataProvider().createSpatialIndex()
    except Exception as e:
        raise QgsProcessingException(f'Räumlicher Index für {layer.name()} konnte nicht erstellt werden: {e}')
    if not ok and layer.hasSpatialIndex()!=QgsFeatureSource.SpatialIndexPresence.SpatialIndexPresent:
        raise QgsProcessingException(f'Räumlicher Index für {layer.name()} konnte nicht erstellt werden.')
    if layer.hasSpatialIndex()==QgsFeatureSource.SpatialIndexPresence.SpatialIndexNotPresent:
        raise QgsProcessingException(f'Räumlicher Index für {layer.name()} ist nach Erstellung nicht verfügbar.')
    return value

def prepare_operands(alg_id,params,context,feedback):
    for k in SPATIAL_OPERANDS.get(alg_id,()):
        ensure_index(params.get(k),context,feedback)
