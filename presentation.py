"""Consistent, persistent cartography and readable result tables.

Numeric precision is a presentation/reporting setting; the stored inventory
values are never rounded again, preserving the later stand/UA calculations.
"""
import math
from qgis.PyQt.QtCore import QVariant
from qgis.PyQt.QtGui import QColor,QFont
from qgis.core import (Qgis,QgsExpression,QgsProperty,QgsSymbolLayer,QgsSymbol,
                       QgsMarkerSymbol,QgsGraduatedSymbolRenderer,QgsRendererRange,
                       QgsWkbTypes,QgsPalLayerSettings,QgsTextFormat,QgsTextBufferSettings,
                       QgsVectorLayerSimpleLabeling,QgsEditorWidgetSetup,QgsAttributeTableConfig,
                       QgsMapLayer,QgsVariantUtils,QgsRendererCategory,QgsCategorizedSymbolRenderer,
                       QgsEffectStack,QgsDropShadowEffect,QgsDrawSourceEffect)

HEIGHT_CLASSES=[
 (0.,2.,'0–2 m','#ffffff'),(2.,5.,'2–5 m','#e5f5e0'),
 (5.,10.,'5–10 m','#c7e9c0'),(10.,15.,'10–15 m','#a1d99b'),
 (15.,20.,'15–20 m','#74c476'),(20.,25.,'20–25 m','#41ab5d'),
 (25.,30.,'25–30 m','#238b45'),(30.,35.,'30–35 m','#005a32'),
 (35.,40.,'35–40 m','#2171b5'),(40.,50.,'40–50 m','#08306b'),
 (50.,60.,'50–60 m','#54278f'),(60.,9999.,'> 60 m','#e31a1c')]
STAND_CLASSES=[
 ('1: Blöße / Kahlfläche (unbestockt)','#ffffff'),
 ('2: Jungwuchs / Kultur (bis 2 m)','#ffe600'),
 ('3: Dickung (2 - 10 m)','#e31a1c'),
 ('4: Stangenholz (10 - 20 m)','#33a02c'),
 ('5: Baumholz (20 - 30 m)','#1f78b4'),
 ('6: Starkes Baumholz / Altholz (> 30 m)','#8c510a'),
 ('7: Plenterartig / Ungleichaltrig','#756bb1')]
# Normalized names, optional synonyms, consistent shapes and abbreviations.
SPECIES=[
 (('fichte','fi'),'Fi','triangle'),
 (('tanne','ta','weisstanne','weißtanne'),'Ta','diamond'),
 (('buche','bu','rotbuche'),'Bu','hexagon'),
 (('lärche','laerche','lä','lae'),'Lä','pentagon'),
 (('kiefer','ki','föhre','foehre'),'Ki','square'),
 (('bergahorn','ahorn','bah'),'BAh','star'),
 (('esche','es'),'Es','trapezoid'),
 (('eiche','ei'),'Ei','octagon'),
 (('birke','bi'),'Bi','shield'),
 (('erle','er'),'Er','cross_fill'),
 (('sonstiges laubholz','laubholz','slh','lh'),'sLh','semi_circle'),
 (('totholz','th'),'Th','cross2'),
 (('sonstiges nadelholz','nadelholz','snh','nh'),'sNh','arrow'),
]
UNKNOWN=('', 'nicht klassifiziert','unbekannt','null','nicht zugeordnet')
EXTRA_SHAPES=('heart','quarter_circle','third_circle','equilateral_triangle',
              'left_half_triangle','right_half_triangle','cross','arrowhead')
ALIASES={
 'fid':'Interne Objekt-ID','id':'Objekt-ID','baum_id':'Baum-ID','lauf_id':'Berechnungslauf-ID',
 'GST':'Grundstück','Bestand_ID':'Bestand-ID','baumart':'Baumart','Baumart':'Baumart',
 'Baumhoehe':'Baumhöhe (m)','hoehe_m':'Baumhöhe (m)','BHD':'BHD (cm)','bhd_cm':'BHD (cm)',
 'VFM':'Vorratsfestmeter (Vfm)','EFM':'Erntefestmeter (Efm)','vorrat_vfm':'Vorratsfestmeter (Vfm)',
 'vorrat_efm':'Erntefestmeter (Efm)','kronen_m2':'Kronenfläche (m²)',
 'kronen_gesamt_m2':'Gesamte Kronenfläche (m²)','kronen_methode':'Kronenverfahren',
 'rgb_krone_m2':'RGB-Auswertungsfläche (m²)','krone_m2':'RGB-Auswertungsfläche (m²)',
 'form_kompakt':'Kronenkompaktheit (Modell)','form_kegel':'Kronenform (Modell)',
 'referenz':'Trainingsbaum','konfidenz_pct':'Klassifikationskonfidenz (%)','zuordnung':'Zuordnungsstatus',
 'Bestandesklasse':'Bestandesklasse','klasse':'Bringungsklasse (Nr.)','betriebsklasse':'Betriebsklasse (Bringung)',
 'Flaeche_ha':'Fläche (ha)','flaeche_ha':'Fläche (ha)','Flaeche_m2':'Fläche (m²)','flaeche_m2':'Fläche (m²)',
 'Stammzahl':'Stammzahl','VFM_count':'Stammzahl','Stammzahl_pro_ha':'Stammzahl je ha',
 'mittlere_Bestandeshoehe':'Mittlere Baumhöhe (m)','mittlere_Hoehe_m':'Mittlere Baumhöhe (m)',
 'Baumhoehe_mean':'Mittlere Baumhöhe (m)','VFM_gesamt':'Vorratsfestmeter gesamt (Vfm)',
 'VFM_sum':'Vorratsfestmeter gesamt (Vfm)','VFM_pro_ha':'Vorratsfestmeter je ha (Vfm/ha)',
 'EFM_gesamt':'Erntefestmeter gesamt (Efm)','EFM_sum':'Erntefestmeter gesamt (Efm)',
 'EFM_pro_ha':'Erntefestmeter je ha (Efm/ha)','Grundflaeche_m2':'Grundfläche (m²)',
 'Grundflaeche_m2_ha':'Grundfläche je ha (m²/ha)','dg_cm':'Quadratischer Mitteldurchmesser (cm)',
 'BHD_mittel_cm':'Mittlerer BHD (cm)','Oberhoehe_h100_m':'Oberhöhe h100 (m)',
 'HD_mittel':'Mittleres H/D-Verhältnis','Hoehe_Std_m':'Höhen-Standardabweichung (m)',
 'BHD_CV_pct':'BHD-Variationskoeffizient (%)','Anzahl_BHD':'Anzahl Bäume mit BHD',
 'Anzahl_Hoehe':'Anzahl Bäume mit Höhe','Anzahl_VFM':'Anzahl Bäume mit Vorrat',
 'Anzahl_EFM':'Anzahl Bäume mit Erntevolumen','Kronendeckung_m2':'Kronendeckung (m²)',
 'Kronendeckung_pct':'Kronendeckung (%)','Ueberschirmung_pct':'Überschirmung (%)',
 'Kronenverfahren':'Kronenverfahren','Baumarten_VFM':'Baumarten nach Vfm (%)',
 'Baumarten_Stammzahl':'Baumarten nach Stammzahl (%)','Baumarten_EFM':'Baumarten nach Efm (%)',
 'Klassifiziert_pct':'Klassifizierte Bäume (%)','Unterabteilung':'Unterabteilung',
 'abt_nr':'Abteilungs-Nr.','Bestandesanteile':'Bestandesanteile (%)','Bestandes_Dominanz_pct':'Dominante Bestandesklasse (%)',
 'Bloesse_Anteil_pct':'Blößenanteil (%)','Bringungsanteile':'Bringungsanteile (%)',
 'Betriebsklassen_Anteile':'Betriebsklassenanteile (%)','Bringung_unbekannt_pct':'Unbekannte Bringung (%)',
 'Mindestfl_Status':'Mindestflächenstatus','Breiten_Status':'Mindestbreitenstatus',
 'Kompaktheit':'Kompaktheit','Teilflaechen':'Anzahl Teilflächen','Strukturhinweis':'Strukturhinweis',
 'Qualitaet':'Qualitätshinweis','Bringungs_EZG':'Bringungseinheit','Bringungsname':'Bringungsname',
 'Bringungskategorie':'Bringungskategorie','Bringungsstatus':'Weg-Erreichbarkeit (Modell)','Laenge_m':'Länge (m)','Wegbreite_m':'Angenommene Wegbreite (m)','QuerKontrast_pct':'Querneigungskontrast (Prozentpunkte)','DGM_Pixel_m':'DGM-Auflösung (m)','Pruefstatus':'Prüfstatus','weg_id':'Weg-ID','Stammzahl_pct':'Stammzahlanteil (%)',
 'VFM_pct':'Vorratsanteil (%)','EFM_pct':'Erntefestmeteranteil (%)','Grundflaeche_pct':'Grundflächenanteil (%)',
 'Kronenflaeche_m2':'Kronenfläche (m²)','Kronenflaeche_pct':'Kronenflächenanteil (%)',
 'Anteil_pct':'Flächenanteil (%)','ref_id':'Referenz-ID','ref_art':'Referenz-Baumart',
 'pred_art':'Ermittelte Baumart','status':'Prüfstatus','korrekt':'Korrekt (0/1)',
 'Referenz_n':'Anzahl Referenzen','Vorhersage_n':'Anzahl Vorhersagen','Precision':'Präzision',
 'Recall':'Sensitivität','F1':'F1-Wert'
}
ALIASES.update({
 'ua_id':'Unterabteilungs-ID (dauerhaft)','UA_ID_Status':'ID-Status',
 'BHD_Klasse':'BHD-Klasse (cm)','HD_gt80_pct':'H/D > 80 (%)','HD_gt100_pct':'H/D > 100 (%)',
 'Baumarten_Anzahl':'Erkannte Baumartenklassen (Anzahl)','Hauptbaumart':'Haupt-Baumartenklasse (Stammzahl)',
 'Hauptbaumart_pct':'Hauptbaumart (% aller Modellbäume)','Inventurhinweis':'Inventur-/Stabilitätshinweis',
 'Aufnahmedatum':'Aufnahmedatum','Datenquelle':'Datengrundlage','nDOM_Pixel_m':'nDOM Pixelgröße (m)',
 'Modellversion':'Pluginversion','Modellparameter':'Modellparameter (JSON)','Kalibriermodell':'Kalibriermodell (JSON)',
 'basis_lauf_id':'Ursprüngliche Berechnungslauf-ID','BHD_original':'BHD original (cm)',
 'VFM_original':'Vorratsfestmeter original (Vfm)','EFM_original':'Erntefestmeter original (Efm)',
 'Kalibrierverfahren':'Kalibrierverfahren','BHD_Faktor':'BHD-Korrekturfaktor','Formzahl':'Formzahl',
 'Distanz_m':'Distanz (m)','Hoehendifferenz_m':'Höhendifferenz zum Weg (m)',
 'Vergleich_ID':'Vergleichsflächen-ID','Gemeinsam_pct':'Gemeinsame Vergleichsfläche (%)',
 'Datum_alt':'Aufnahme alt','Datum_neu':'Aufnahme neu','Vergleichshinweis':'Vergleichshinweis',
 'Modellflaeche_ha':'Modellfläche (ha)','Erreichbar_pct':'Route innerhalb Distanzgrenze (%)',
 'Ueber_Distanz_pct':'Route über Distanzgrenze (%)','Keine_Route_pct':'Keine Bodenroute im Modell (%)',
 'Sperrflaeche_pct':'Sperrfläche (%)','NoData_pct':'Keine DGM-Daten (%)',
 'Distanz_mittel_m':'Mittlere Geländedistanz (m)','Distanz_P90_m':'Geländedistanz P90 (m)',
 'Distanz_max_m':'Max. Geländedistanz (m)','Bergauf_pct':'Weg höher (% Routenfläche)',
 'Bergab_pct':'Weg tiefer (% Routenfläche)','Hoehengleich_pct':'Weg etwa gleich hoch (% Routenfläche)',
 'Trassentyp':'Trassentyp','Start_ID':'Startpunkt-ID','Stammzahl_Ratio_pct':'Stammzahl Modell / Referenz (%)',
 'Pruefstatus':'Prüfstatus','Stammzahl_modell':'Stammzahl Modell','n_BHD':'Anzahl BHD-Referenzen','n_Formzahl':'Anzahl Volumenreferenzen'})
ALIASES.update({
 'Bringungs_ID':'Bringungsfläche','Grenztypen':'Grenztypen der Bringungsfläche','Grenztyp':'Grenztyp','Grenzgrund':'Begründung / Herkunft','Gebiet_A':'Bringungsfläche A','Gebiet_B':'Bringungsfläche B','Gelaende_ID':'Geländeeinheit (DGM)','Talraum_ID':'Tiefenlinien-Einheit','Ruecken_ID':'Rücken-Einheit','Gelaendeklasse':'Geländeklasse','Klasse_Anteil_pct':'Flächenanteil dominante Hangklasse (%)',
 'Seehoehe_m':'Mittlere Seehöhe (m)','Exposition':'Exposition','Bringungsrichtung':'Bringungsrichtung',
 'Mindestbreite_m':'Mindestbreite (m, Zielgröße)','Mindestflaeche_m2':'Mindestfläche (m², Zielgröße)','Generalisierung_m':'Generalisierung (m)',
 'Umfeld_m':'Umfeldbetrachtung (m)','Hanggrenzen_pct':'Modell-Hangklassengrenzen (%)',
 'Modellzellen':'Rasterzellen im Polygon','Weg_erreichbar_pct':'Modellierte Wegerreichbarkeit (%)','Wegzuordnung_pct':'Rasteranteil passender Wegzuordnung (%)',
 'Distanz_innerhalb_pct':'Innerhalb Planungsdistanz (%)','Distanzklasse':'Bringungsdistanzklasse',
 'Bringungsrichtung_deg':'Mittlere Richtung zum Weg (°, Nord = 0)',
 'Hangneigung_mittel_pct':'Mittlere Hangneigung (%)','Hangneigung_P90_pct':'Hangneigung P90 (%)',
 'Rauigkeit_m':'Lokale Geländerauigkeit (m)','TPI_m':'Reliefposition / TPI (m)',
 'Exposition_deg':'Exposition (°, Nord = 0)','TWI_mittel':'Topografischer Feuchteindex (TWI)',
 'TWI_hoch_pct':'Relativ hoher TWI (%)','Gelaendeform':'Dominante Geländeform (Modell)',
 'Schlepper_Pruef_pct':'Schlepper-Prüfanteil (%)','Vollmech_Pruef_pct':'Vollmechanisiert-Prüfanteil (%)',
 'Winde_Pruef_pct':'Windenunterstützung-Prüfanteil (%)','Seil_Pruef_pct':'Seilbringung-Prüfanteil (%)',
 'Seil_Luftlinie_m':'Luftlinie zum Weg (Seil-Prüfhinweis, m)',
 'Verfahren_Pruefhinweis':'Holzernte-Prüfhinweis','Reliefscore':'Reliefscore (Heuristik, 0–100)',
 'Profilrichtung_pct':'Übereinstimmende Profilrichtung (%)','Lokale_Geradheit':'Lokale Geradheit (0–1)',
 'Hanginsel_m2':'Hanginseln: Mindestprüfgröße (m²)','Karto_Radius_m':'Kartografische Beruhigung (m)',
 'Laenge_3D_m':'Modellierte 3D-Länge (m)','Wegneigung_mittel_pct':'Mittlere Weglängsneigung (%)',
 'Wegneigung_P90_pct':'Weglängsneigung P90 (%)','Wegneigung_max_pct':'Max. Stichproben-Weglängsneigung (%)',
 'Kurvenradius_P10_m':'Kurvenradius P10 (m, Modell)','DGM_Abdeckung_pct':'DGM-Abdeckung des Wegprofils (%)',
 'Netzkomponente':'Netzkomponente','Verbindungsstatus':'Übergeordneter Anschluss (Modell)',
 'Weglaenge_m':'Weglänge in Fläche (m)','Wegdichte_m_ha':'Wegdichte (lfm/ha)',
 'GST_Wegdichte_m_ha':'Wegdichte Grundstück (lfm/ha)','Bringung_Kennzahlen_Bezug':'Bezugsart Bringungskennzahlen',
 'Erschliessungsstufe':'Erschließungsstufe (aus Kategorie)','EZG_Mindeststatus':'Mindestflächenstatus Einzugsgebiet','Route_Modell':'Wegzuordnungsmodell','Planungsdistanz_m':'Planungsdistanz Boden (m)','Seil_Pruefdistanz_m':'Planungs-Prüfdistanz Seil (m)','TWI_Schwelle':'Relativer TWI-Schwellenwert (P80)'
})
for lo,hi in [(0,10),(10,20),(20,30),(30,40),(40,50),(50,60),(60,70),(70,None)]:
    ALIASES['BHD_K'+str(lo)]=f'BHD {lo}–<{hi} cm (Stämme)' if hi else 'BHD ≥ 70 cm (Stämme)'
for lo,hi in [(0,5),(5,15),(15,25),(25,None)]:
    ALIASES['Hoehenklasse_'+str(lo)]=f'Höhe {lo}–<{hi} m (Stämme)' if hi else 'Höhe ≥ 25 m (Stämme)'
for key,label,unit in [('Stammzahl','Stammzahl',''),('VFM','Vorratsfestmeter',' (Vfm)'),('EFM','Erntefestmeter',' (Efm)'),('Hoehe','Höhe',' (m)'),('BHD','BHD',' (cm)'),('Kronendeckung','Kronendeckung',' (%)')]:
    for suf,txt in [('alt','alt'),('neu','neu'),('delta','Differenz'),('ref','Referenz'),('kalibriert','kalibriert')]:
        ALIASES.setdefault(key+'_'+suf,label+' '+txt+unit)
INTEGER_COLUMNS={'bhd','bhd_cm','bhd_mittel_cm','dg_cm','stammzahl','stammzahl_pro_ha',
                 'vfm_count','anzahl','teilflaechen','referenz_n','vorhersage_n','richtig','korrekt'}

def alias(name):
    return ALIASES.get(name,name.replace('_',' '))

def decimals(name):
    n=name.casefold()
    integer = (n in INTEGER_COLUMNS or n.endswith('_count') or
        (n.startswith(('anzahl_','stammzahl_','bhd_k','hoehenklasse_','n_')) and not n.endswith('pct')) or
        n in ('bhd_original','bhd_alt','bhd_neu','bhd_delta','bhd_ref','bhd_kalibriert','baumarten_anzahl'))
    return 0 if integer else 2

def report_headers(columns):
    names=[alias(c) for c in columns]
    # Avoid accidental duplicate headers when legacy fields are present.
    return [f'{n} [{c}]' if names.count(n)>1 else n for c,n in zip(columns,names)]

def csv_value(name,value):
    """Report values with at most requested decimal places; other values untouched."""
    if isinstance(value,bool) or not isinstance(value,(int,float)):return value
    if isinstance(value,int):return value
    if not math.isfinite(value):return None
    d=decimals(name)
    if d==0:return format(value,'.0f')
    result=format(value,'.2f').rstrip('0').rstrip('.')
    return '0' if result=='-0' else result

# Common semantic order across tools and tabular reports. Legacy raw
# synonyms remain accepted and get the identical displayed column title.
POINT_ORDER=['GST','baum_id','baumart','Baumart','Baumhoehe','hoehe_m','BHD','bhd_cm',
             'VFM','vorrat_vfm','EFM','vorrat_efm','kronen_m2','kronen_gesamt_m2','kronen_methode',
             'konfidenz_pct','referenz','rgb_krone_m2','krone_m2','form_kompakt','form_kegel','zuordnung',
             'Kalibrierverfahren','BHD_original','VFM_original','EFM_original','BHD_Faktor','Formzahl','Aufnahmedatum','Datenquelle','nDOM_Pixel_m','Modellversion']
AREA_ORDER=['GST','Unterabteilung','ua_id','UA_ID_Status','Bestand_ID','Bestandesklasse',
    'Flaeche_ha','flaeche_ha','Flaeche_m2','flaeche_m2',
    'Stammzahl','VFM_count','Stammzahl_pct','Stammzahl_pro_ha',
    'mittlere_Bestandeshoehe','mittlere_Hoehe_m','Baumhoehe_mean',
    'BHD_mittel_cm','dg_cm','Oberhoehe_h100_m','HD_mittel','HD_gt80_pct','HD_gt100_pct',
    'VFM_gesamt','VFM_sum','VFM','VFM_pct','VFM_pro_ha',
    'EFM_gesamt','EFM_sum','EFM','EFM_pct','EFM_pro_ha',
    'Grundflaeche_m2','Grundflaeche_pct','Grundflaeche_m2_ha',
    'Ueberschirmung_pct','Kronendeckung_pct','Kronendeckung_m2','Kronenflaeche_m2','Kronenflaeche_pct','Kronenverfahren',
    'Baumarten_Stammzahl','Baumarten_VFM','Baumarten_EFM','Klassifiziert_pct','Baumarten_Anzahl','Hauptbaumart','Hauptbaumart_pct',
    'BHD_K0','BHD_K10','BHD_K20','BHD_K30','BHD_K40','BHD_K50','BHD_K60','BHD_K70','Hoehenklasse_0','Hoehenklasse_5','Hoehenklasse_15','Hoehenklasse_25','Inventurhinweis',
    'Bestandesanteile','Bestandes_Dominanz_pct','Bloesse_Anteil_pct',
    'betriebsklasse','Bringungs_EZG','Bringungsname','Bringungskategorie','Bringungsstatus',
    'Weg_erreichbar_pct','Distanz_mittel_m','Distanz_P90_m','Distanz_max_m','Distanz_innerhalb_pct','Distanzklasse','Hoehendifferenz_m','Bergauf_pct','Bergab_pct','Hoehengleich_pct','Bringungsrichtung_deg',
    'Hangneigung_mittel_pct','Hangneigung_P90_pct','Rauigkeit_m','TPI_m','Exposition_deg','TWI_mittel','TWI_hoch_pct','Gelaendeform','Verfahren_Pruefhinweis','Bringung_Kennzahlen_Bezug',
    'Bringungsanteile','Betriebsklassen_Anteile','Bringung_unbekannt_pct',
    'Anteil_pct','Strukturhinweis','Hoehe_Std_m','BHD_CV_pct','Anzahl_BHD','Anzahl_Hoehe','Anzahl_VFM','Anzahl_EFM',
    'Qualitaet','Mindestfl_Status','Breiten_Status','Kompaktheit','Teilflaechen','klasse','Aufnahmedatum','Datenquelle','nDOM_Pixel_m','Modellversion','Modellparameter','Kalibriermodell']
SPECIES_ORDER=['GST','Unterabteilung','ua_id','Bestand_ID','Baumart','Flaeche_ha','Stammzahl',
    'Stammzahl_pct','VFM','VFM_pct','EFM','EFM_pct','Grundflaeche_m2','Grundflaeche_pct',
    'Kronenflaeche_m2','Kronenflaeche_pct','Kronenverfahren']
BRING_ORDER=['GST','Bringungs_EZG','Bringungsname','Bringungskategorie','Bringungsstatus','betriebsklasse',
    'Flaeche_ha','flaeche_ha','Flaeche_m2','flaeche_m2','Weg_erreichbar_pct','Distanz_mittel_m','Distanz_P90_m','Distanz_max_m','Distanz_innerhalb_pct','Distanzklasse','Hoehendifferenz_m','Bergauf_pct','Bergab_pct','Hoehengleich_pct','Bringungsrichtung_deg','Hangneigung_mittel_pct','Rauigkeit_m','Gelaendeform','Verfahren_Pruefhinweis','Anteil_pct','klasse']
QUALITY_ORDER=['ref_id','baum_id','ref_art','pred_art','status','korrekt',
               'Baumart','Referenz_n','Vorhersage_n','Richtig','Precision','Recall','F1']
TECHNICAL=['id','fid','lauf_id','abt_nr','weg_id']

# User-facing forestry views. Raw fields are retained for downstream calculations,
# reproducibility, expressions, and optional detailed analyses.
TREE_VIEW=['GST','baum_id',('baumart','Baumart'),('Baumhoehe','hoehe_m'),('BHD','bhd_cm'),
           ('VFM','vorrat_vfm'),('EFM','vorrat_efm'),'kronen_m2','konfidenz_pct']
STAND_METRICS=[('Flaeche_ha','flaeche_ha'),'Baumarten_VFM','Klassifiziert_pct',
               ('Stammzahl','VFM_count'),'Stammzahl_pro_ha','BHD_mittel_cm',
               ('mittlere_Bestandeshoehe','mittlere_Hoehe_m','Baumhoehe_mean'),
               'Oberhoehe_h100_m','Grundflaeche_m2_ha','Ueberschirmung_pct','Kronendeckung_pct',
               ('VFM_gesamt','VFM_sum'),'VFM_pro_ha',('EFM_gesamt','EFM_sum'),'EFM_pro_ha']
VIEWS={
    'tree':TREE_VIEW,
    'stand':['GST','Bestand_ID','Bestandesklasse']+STAND_METRICS,
    'ua':['GST','Unterabteilung','Bestandesklasse']+STAND_METRICS+
         ['betriebsklasse','Bringungsname','Bringungsstatus','Distanz_mittel_m','Hangneigung_mittel_pct','Qualitaet'],
    'bring':['GST','Bringungs_ID',('Flaeche_ha','flaeche_ha'),'Gelaendeklasse',
             'Hangneigung_mittel_pct','Seehoehe_m','Exposition','Bringungsname','Bringungsstatus',
             'Distanz_mittel_m','Bringungsrichtung','Hoehendifferenz_m','Weg_erreichbar_pct',
             'Grenztypen','Verfahren_Pruefhinweis'],
}

def result_profile(columns):
    fields=set(columns)
    # Detailed species/diameter reports are not overview layers.
    if 'BHD_Klasse' in fields or 'Vergleich_ID' in fields or 'Kennzahl' in fields:
        return None
    if {'Unterabteilung','Bestandesklasse'}.issubset(fields):
        return 'ua'
    if 'baum_id' in fields and fields & {'BHD','bhd_cm','Baumhoehe','hoehe_m'}:
        return 'tree'
    if 'Bestandesklasse' in fields and fields & {'Stammzahl','VFM_count','VFM_gesamt','VFM_sum'}:
        return 'stand'
    if 'Bringungs_ID' in fields and 'Gelaendeklasse' in fields:
        return 'bring'
    return None

def compact_columns(columns,kind=None):
    names=list(columns);fields=set(names)
    profile=kind or result_profile(names)
    if profile not in VIEWS:return names
    out=[]
    for entry in VIEWS[profile]:
        candidates=(entry,) if isinstance(entry,str) else entry
        chosen=next((n for n in candidates if n in fields),None)
        if chosen is not None:out.append(chosen)
    return out

def ordered_columns(columns):
    names=list(columns);fields=set(names)
    profile=result_profile(names)
    if profile:
        primary=compact_columns(names,profile)
        return primary+[n for n in names if n not in primary]
    if 'BHD_Klasse' in fields: return sorted(names,key=lambda n: (['GST','Unterabteilung','ua_id','BHD_Klasse','Stammzahl','Stammzahl_pro_ha','VFM_gesamt','EFM_gesamt','Grundflaeche_m2'].index(n) if n in ['GST','Unterabteilung','ua_id','BHD_Klasse','Stammzahl','Stammzahl_pro_ha','VFM_gesamt','EFM_gesamt','Grundflaeche_m2'] else len(names)))
    if 'Vergleich_ID' in fields and ('Datum_alt' in fields or 'Erreichbar_pct' in fields):return names
    if 'Kennzahl' in fields or {'Referenz','Vorhersage'}.issubset(fields):
        return names
    if {'ref_art','pred_art'}.issubset(fields) or 'Referenz_n' in fields:preferred=QUALITY_ORDER
    elif 'baum_id' in fields and (fields & {'BHD','bhd_cm','Baumhoehe','hoehe_m'}):preferred=POINT_ORDER
    elif {'Baumart','Stammzahl','VFM'}.issubset(fields):preferred=SPECIES_ORDER
    elif (fields & {'Bringungs_EZG','betriebsklasse','klasse'}) and not (fields & {'Stammzahl','VFM_gesamt','VFM_sum','Unterabteilung'}):preferred=BRING_ORDER
    else:preferred=AREA_ORDER
    rank={n:i for i,n in enumerate(preferred+TECHNICAL)}
    return sorted(names,key=lambda n:(n not in rank,rank.get(n,len(rank)),names.index(n)))

def configure_table(layer):
    if not layer or not layer.isValid():return
    fields=layer.fields()
    for i,field in enumerate(fields):
        name=field.name()
        layer.setFieldAlias(i,alias(name))
        # Integer fields already have integer precision. Floating fields use
        # QGIS's Range field formatter, which respects Precision in the table.
        if field.isNumeric() and (field.type()==QVariant.Double or decimals(name)==0):
            p=0 if field.type()!=QVariant.Double else decimals(name)
            # Avoid Qt integer spin box overflow for 32/64-bit identifiers.
            if field.type()==QVariant.Double:
                cfg={'Style':'SpinBox','Min':-1e15,'Max':1e15,'Step':1 if p==0 else .01,
                     'Precision':p,'AllowNull':True}
                layer.setEditorWidgetSetup(i,QgsEditorWidgetSetup('Range',cfg))
    cfg=layer.attributeTableConfig()
    cfg.update(fields)
    cols=cfg.columns()
    names=fields.names()
    order={n:i for i,n in enumerate(ordered_columns(names))}
    cols.sort(key=lambda c:order.get(c.name,len(names)))
    profile=result_profile(names)
    visible=set(compact_columns(names,profile)) if profile else None
    for col in cols:
        if visible is not None and col.name in names:
            col.hidden=col.name not in visible
        # Keep IDs available to joins/expressions.
        if col.name in ('fid','lauf_id','basis_lauf_id','abt_nr','weg_id','Modellparameter','Kalibriermodell') or (col.name=='klasse' and 'betriebsklasse' in names):
            col.hidden=True
        elif col.name in names:
            # Standard widths keep units and headers legible while avoiding
            # very wide automatically expanded description columns.
            col.width=min(270,max(95,8*len(alias(col.name))+24))
    cfg.setColumns(cols)
    layer.setAttributeTableConfig(cfg)

def save_default_style(layer,feedback=None):
    """Persistent QGIS metadata, not an extra result feature layer/file."""
    if layer.providerType()!='ogr' or not layer.source().split('|',1)[0].lower().endswith('.gpkg'):
        return False
    try:
        error=layer.saveStyleToDatabase('Waldschaetzung','Waldschätzung: Darstellung, Feldalias und Tabellenformat',True,'')
        if error:
            if feedback:feedback.pushWarning('Standardstil für '+layer.name()+' konnte nicht im GeoPackage gespeichert werden: '+error)
            return False
        return True
    except Exception as e:
        if feedback:feedback.pushWarning('Standardstil für '+layer.name()+' konnte nicht gespeichert werden: '+str(e))
        return False

def species_expression(layer,kind):
    """Fixed species styles, with compact expression and custom-class support."""
    field='lower(trim(coalesce("baumart",\'\')))'
    q=QgsExpression.quotedString
    mapping={}
    known=set(UNKNOWN)
    for names,abbr,shape in SPECIES:
        known.update(names)
        for n in names:mapping[n]=shape if kind=='shape' else abbr
    for n in UNKNOWN:mapping[n]='circle' if kind=='shape' else ''
    if 'baumart' in layer.fields().names():
        vals=sorted({str(v).strip().lower() for v in layer.uniqueValues(layer.fields().indexOf('baumart')) if not QgsVariantUtils.isNull(v)}-known)
        used={abbr.lower() for _,abbr,_ in SPECIES}
        for i,name in enumerate(vals):
            if kind=='shape':out=EXTRA_SHAPES[i%len(EXTRA_SHAPES)]
            else:
                out=name[:2].capitalize()
                for j in range(2,min(len(name),5)+1):
                    out=name[:j].capitalize()
                    if out.lower() not in used:break
                used.add(out.lower())
            mapping[name]=out
    pairs=','.join(q(k)+','+q(v) for k,v in mapping.items())
    fallback="'circle'" if kind=='shape' else 'title(left('+field+',2))'
    return 'coalesce(map_get(map('+pairs+'),'+field+'),'+fallback+')'

def polygon_labels(layer,expression,size,stand=False):
    settings=QgsPalLayerSettings()
    settings.fieldName=expression
    settings.isExpression=True
    settings.placement=Qgis.LabelPlacement.Horizontal if stand else Qgis.LabelPlacement.AroundPoint
    if not stand:
        settings.dist=1.4
        settings.distUnits=Qgis.RenderUnit.Millimeters
    # Scale-dependent labeling: skip the entire expensive crown labeling
    # process when zoomed out. QGIS uses the larger denominator for minScale.
    settings.scaleVisibility=True
    settings.minimumScale=25000 if stand else 2500
    settings.maximumScale=0
    settings.minFeatureSize=2.0 if stand else 1.5
    settings.limitNumLabels=True
    settings.maxNumLabels=300 if stand else 500
    settings.obstacle=False
    settings.setPolygonPlacementFlags(Qgis.LabelPolygonPlacementFlag.AllowPlacementInsideOfPolygon)
    settings.fitInPolygonOnly=True
    settings.centroidInside=True
    settings.labelPerPart=False
    settings.displayAll=False
    format=QgsTextFormat()
    font=QFont('Arial')
    font.setBold(False)
    format.setFont(font)
    format.setSize(size)
    format.setSizeUnit(Qgis.RenderUnit.Points)
    format.setColor(QColor('#34423a'))
    format.setOpacity(.84 if stand else .78)
    buffer=QgsTextBufferSettings()
    buffer.setEnabled(True);buffer.setSize(.34 if stand else .22)
    buffer.setSizeUnit(Qgis.RenderUnit.Millimeters)
    buffer.setColor(QColor('#ffffff'));buffer.setOpacity(.80)
    format.setBuffer(buffer)
    settings.setFormat(format)
    layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
    layer.setLabelsEnabled(True)

def apply_height_style(layer,is_point):
    height='Baumhoehe' if 'Baumhoehe' in layer.fields().names() else 'hoehe_m'
    dbh='BHD' if 'BHD' in layer.fields().names() else 'bhd_cm'
    idx=layer.fields().indexOf(dbh)
    # A fixed, comparable diameter scale, rather than normalizing each
    # inventory to its own maximum: 5 cm = 1.1 mm, 100 cm = 4.8 mm.
    size_expr=f'scale_linear(clamp(5, coalesce("{dbh}", 5), 100), 5, 100, 1.1, 4.8)'
    shape_expr=species_expression(layer,'shape') if 'baumart' in layer.fields().names() else "'circle'"
    ranges=[]
    geom_type=QgsWkbTypes.GeometryType.PointGeometry if is_point else QgsWkbTypes.GeometryType.PolygonGeometry
    for low,high,label,color in HEIGHT_CLASSES:
        if is_point:
            symbol=QgsMarkerSymbol.createSimple({'name':'circle','color':color,'outline_color':'#24302a','outline_width':'0.22'})
            symbol.symbolLayer(0).setDataDefinedProperty(QgsSymbolLayer.Property.PropertyName,QgsProperty.fromExpression(shape_expr))
            if idx!=-1:symbol.setDataDefinedSize(QgsProperty.fromExpression(size_expr))
        else:
            symbol=QgsSymbol.defaultSymbol(geom_type)
            symbol.setColor(QColor(color));symbol.setOpacity(.50)
        ranges.append(QgsRendererRange(low,high,symbol,label))
    renderer=QgsGraduatedSymbolRenderer(height,ranges)
    # No layer-wide drop shadow and no separate point obstacle registration:
    # these were costly for thousands of stems. Crisp outlines ensure contrast.
    layer.setRenderer(renderer)
    if is_point:
        layer.setLabelsEnabled(False)
        layer.setLabeling(None)
    elif 'baumart' in layer.fields().names():
        polygon_labels(layer,species_expression(layer,'label'),6.5)
    layer.triggerRepaint()

def apply_stand_style(layer):
    cats=[]
    for label,color in STAND_CLASSES:
        sym=QgsSymbol.defaultSymbol(QgsWkbTypes.GeometryType.PolygonGeometry)
        sym.setColor(QColor(color));sym.setOpacity(.70)
        cats.append(QgsRendererCategory(label,sym,label))
    layer.setRenderer(QgsCategorizedSymbolRenderer('Bestandesklasse',cats))
    roman='CASE '+' '.join(f'WHEN left("Bestandesklasse",1) = \'{i}\' THEN \'{r}\'' for i,r in enumerate(('I','II','III','IV','V','VI','VII'),1))+" ELSE '' END"
    area='coalesce("Flaeche_ha",area($geometry)/10000)'
    expr="("+roman+") || '\\n' || CASE WHEN "+area+" > 0 AND "+area+" < 0.005 THEN '<0,01 ha' ELSE format_number("+area+",2,'de_AT') || ' ha' END"
    polygon_labels(layer,expr,8,stand=True)
    layer.triggerRepaint()

def style_inventory(layer,kind,feedback=None,persist=True):
    if kind=='Bestandesklassen':apply_stand_style(layer)
    else:apply_height_style(layer,kind=='Baumkataster')
    configure_table(layer)
    if kind=='Baumkataster':
        h='Baumhoehe' if 'Baumhoehe' in layer.fields().names() else 'hoehe_m'
        b='BHD' if 'BHD' in layer.fields().names() else 'bhd_cm'
        v='VFM' if 'VFM' in layer.fields().names() else 'vorrat_vfm'
        e='EFM' if 'EFM' in layer.fields().names() else 'vorrat_efm'
        layer.setDisplayExpression(f'coalesce("baumart",\'Nicht klassifiziert\') || \' · H: \' || coalesce(format_number("{h}",2,\'de_AT\'),\'-\') || \' m · BHD: \' || coalesce(format_number("{b}",0,\'de_AT\'),\'-\') || \' cm · Vfm: \' || coalesce(format_number("{v}",2,\'de_AT\'),\'-\') || \' · Efm: \' || coalesce(format_number("{e}",2,\'de_AT\'),\'-\')')
    if persist:save_default_style(layer,feedback)
