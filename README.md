# Waldschätzung – QGIS plugin 2.3.6

**Forest inventory, harvesting boundaries and forest subcompartments** — by Thomas Walter.
German-language interface; QGIS 3.40–3.99. Distributed with the included GNU GPL v3 license.

## Release 2.3.6

Security and code-quality maintenance: safe Excel XML generation/validation, explicit diagnostic logging, descriptive variable names and scoped Qt/QGIS enum names. QGIS 4 support is not declared. No change to calculation logic or output field schemas.

Cleaned distribution: only the three active tools and their shared support modules. Optional species classification is part of Bestand. No change to calculation logic or output field schemas.

## Quick start (English)

Install the ZIP via **Plugins → Manage and Install Plugins → Install from ZIP**.
Use the three tools in the Waldschätzung toolbar or the Processing toolbox:

1. **Bestand (inventory)**: area polygons and a canopy height model (nDOM); choose Voronoi or height-based crown delineation. Optionally add RGB imagery and species training points before processing. Outputs: three layers in `Bestand.gpkg`, grouped as Bestand. DBH and timber volumes are model estimates, not measured inventory.
2. **Bringung (harvesting boundaries)**: area polygons and a digital terrain model (DGM), optionally existing forest road lines and surveyed natural boundaries. Terrain ridges/depressions, slope classes and barrier-aware road catchments are combined into one permanent polygon result, `Bringung.gpkg`.
3. **Unterabteilung (subcompartments)**: area, stand classes, tree register, crowns and optionally the Bringung layer. Outputs: polygons, overview CSV, Excel forest report and printable stand profiles.

Use a projected CRS with metre units and height rasters in metres. Choose a permanent writable output directory. Original inputs are not overwritten. New result names are collision-safe. The reduced attribute views retain all underlying fields, available via QGIS's Organize columns.

Dependencies: QGIS Processing (native and GDAL providers), QGIS Python, GDAL/OGR, NumPy and SciPy. Optional scikit-learn enables Random Forest; otherwise the nearest-neighbour classifier is used. Do not install system Python packages into an unrelated Python environment.

Results require professional validation: estimated tree counts, species, DBH and timber volumes are not a full field survey; modeled terrain barriers, road catchments and harvesting suggestions are not an operational safety approval. No external service or network transfer is used by these tools.

## Kurzanleitung (Deutsch)

ZIP über **Erweiterungen → Erweiterungen verwalten und installieren → Aus ZIP installieren** laden. Reihenfolge: Bestand → optional Bringung → Unterabteilung.

- **Bestand:** Untersuchungsgebiet und nDOM; Kronenverfahren auswählen, bei Bedarf RGB-Bild und Baumarten-Trainingspunkte erfassen. Vorratsfestmeter (Vfm), Erntefestmeter (Efm), BHD und Baumhöhe sind Schätzwerte. Drei Layer im gemeinsamen GeoPackage `Bestand.gpkg` und in der Projektgruppe Bestand.
- **Bringung:** Untersuchungsgebiet + Gelände­modell; optional bekannte Forstwege und natürliche Grenzen. Eine Polygon-Ausgabe `Bringung.gpkg` als Layer Bringung ohne zusätzliche aktive Gruppe. Geländeklasse V und NoData werden im Routenmodell als Sperren behandelt.
- **Unterabteilung:** Bestandesklassen, Baumpunkte, Kronen und gegebenenfalls Bringung zu forstlichen Flächen und Operatsberichten kombinieren. Mindestfläche und Mindestbreite sind Zielgrößen; Ausnahmen bleiben dokumentiert.

Attributtabellen zeigen die Kernkennzahlen. Die vollständigen Felder sind über „Spalten organisieren“ weiterhin verfügbar. Styles liegen im GeoPackage, Rohwerte werden nicht durch Anzeigenrundung verändert. Die fachliche Validierung mit repräsentativen Referenzdaten ist notwendig.

## Test / Prüfung

For a local test, use a small representative study area and run the three tools in order. Verify tree counts, Vfm/Efm totals, valid polygon coverage, and the persisted GeoPackage styles. Optionally compare the crown and height estimates and road-based catchments with surveyed reference data. 

Bei einer Veröffentlichung müssen die Quellcodedateien im öffentlichen Repository mit dem ZIP-Paket übereinstimmen. Lizenz, Fehlertracker und Kontaktdaten beibehalten. Die Berechnungsergebnisse sind fachlich vor der praktischen Nutzung zu prüfen.
