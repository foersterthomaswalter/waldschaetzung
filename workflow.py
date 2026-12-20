"""Native Bestand dialog with pre-calculation, CRS-aware point training."""
import os
import json
from collections import Counter
from functools import partial
from qgis.PyQt.QtCore import QTimer, Qt, pyqtSignal
from qgis.PyQt.QtGui import QIcon, QColor
from qgis.PyQt.QtWidgets import (QCheckBox, QGroupBox, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QListWidget, QDoubleSpinBox, QFileDialog, QMessageBox, QWidget)
from qgis.core import QgsProject, QgsVectorLayer, QgsRasterLayer, QgsMapLayerProxyModel, QgsPointXY, QgsProcessingException, QgsMessageLog, Qgis
from qgis.gui import QgsMapLayerComboBox, QgsMapTool, QgsVertexMarker
from processing.gui.AlgorithmDialog import AlgorithmDialog

RESULT_KEYS = ('OUTPUT_TREETOPS', 'OUTPUT_CROWNS', 'OUTPUT_PARCELS', 'OUTPUT_STANDS')

def normalized_path(path):
    return os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(path).split('|', 1)[0])))

def result_layer(path, name):
    """Reuse the actual file of this run, never select by a generic layer name."""
    if not path or not os.path.isfile(path.split('|',1)[0]):
        raise ValueError(f'Ergebnisdatei fehlt: {path}')
    from .result_storage import verify_permanent
    expected = normalized_path(path)
    project = QgsProject.instance()
    for lyr in project.mapLayers().values():
        if isinstance(lyr, QgsVectorLayer) and lyr.isValid():
            if normalized_path(lyr.source()) == expected and lyr.source().split('|',1)[1:]==path.split('|',1)[1:]:
                verify_permanent(lyr)
                return lyr
    lyr = QgsVectorLayer(path, name, 'ogr')
    if not lyr.isValid():
        raise ValueError(f'Ergebnis konnte nicht geladen werden: {path}')
    verify_permanent(lyr)
    project.addMapLayer(lyr)
    return lyr

def raster_descriptor(layer):
    if layer is not None and layer.isValid():
        return (layer.id(), layer.source(), layer.name(), layer.providerType())
    return None

def resolve_raster(descriptor):
    if not descriptor:
        return None
    project = QgsProject.instance()
    identifier, source, name, provider = descriptor
    layer = project.mapLayer(identifier)
    if isinstance(layer,QgsRasterLayer) and layer.isValid():
        return layer
    layer = QgsRasterLayer(source,name,provider)
    if layer.isValid():
        project.addMapLayer(layer)
        return layer
    return None

def unique_gpkg(folder, base):
    path=os.path.join(folder,base+'.gpkg')
    i=1
    while os.path.exists(path):
        path=os.path.join(folder,f'{base}_{i:03d}.gpkg')
        i+=1
    return path

def default_opener(payload, return_to=None):
    """Toolbox entry uses the same plugin-controlled dialog as the toolbar."""
    import qgis.utils
    plugin=qgis.utils.plugins.get('waldschaetzung')
    if plugin is not None:
        return plugin.open_species(payload,return_to=return_to)
    elif qgis.utils.iface is not None:
        qgis.utils.iface.messageBar().pushWarning(
            'Waldschätzung','Bitte Waldschätzung aktivieren, um die Baumartensegmentierung fortzusetzen.')


class TrainingPointMapTool(QgsMapTool):
    pointSelected=pyqtSignal(float,float)
    finished=pyqtSignal()

    def canvasReleaseEvent(self,event):
        if event.button()==Qt.MouseButton.RightButton:
            self.finished.emit()
        elif event.button()==Qt.MouseButton.LeftButton:
            point=self.toMapCoordinates(event.pos())
            self.pointSelected.emit(point.x(),point.y())

    def keyPressEvent(self,event):
        if event.key()==Qt.Key.Key_Escape: self.finished.emit()
        else: super().keyPressEvent(event)

class BestandWorkflowDialog(AlgorithmDialog):
    def __init__(self, alg, parent=None, opener=None, iface=None):
        super().__init__(alg, parent=parent)
        self._opener=opener or default_opener
        self._running=False
        self._dispose_requested=False
        self._picking=False
        self._previous_tool=None
        self._markers=[]
        self.training_rows=[]
        if iface is None:
            import qgis.utils
            iface=qgis.utils.iface
        self._iface=iface
        self.canvas=iface.mapCanvas() if iface is not None else None
        self.map_tool=TrainingPointMapTool(self.canvas) if self.canvas else None
        if self.map_tool:
            self.map_tool.setParent(self)
            self.map_tool.pointSelected.connect(self._point_selected)
            self.map_tool.finished.connect(self.stop_picking)
            self.map_tool.deactivated.connect(self._external_tool_change)
            self.canvas.destinationCrsChanged.connect(self._redraw_markers)
        self.setWindowTitle('1 · Bestand und Baumartensegmentierung')
        group=QGroupBox('Optionale Baumartensegmentierung')
        layout=QVBoxLayout(group)
        self.chk_species=QCheckBox('Baumarten im selben Berechnungslauf ermitteln')
        self.chk_species.setChecked(False)
        layout.addWidget(self.chk_species)
        self.species_panel=QWidget()
        inner=QVBoxLayout(self.species_panel);inner.setContentsMargins(0,0,0,0)
        note=QLabel('Trainingspunkte direkt im Orthofoto markieren. Die Zuordnung zu den später berechneten Kronen erfolgt automatisch.')
        note.setWordWrap(True);inner.addWidget(note)
        row=QHBoxLayout();row.addWidget(QLabel('RGB-Orthofoto:'))
        self.cb_uav=QgsMapLayerComboBox()
        self.cb_uav.setFilters(QgsMapLayerProxyModel.Filter.RasterLayer)
        self.cb_uav.setAllowEmptyLayer(True);self.cb_uav.setLayer(None)
        row.addWidget(self.cb_uav,1)
        self.btn_load_rgb=QPushButton('Bild laden …');self.btn_load_rgb.clicked.connect(self._load_rgb)
        row.addWidget(self.btn_load_rgb);inner.addLayout(row)
        row=QHBoxLayout();row.addWidget(QLabel('Baumart:'))
        self.cb_species=QComboBox();self.cb_species.setEditable(True)
        self.cb_species.addItems(['Fichte','Tanne','Buche','Lärche','Kiefer','Bergahorn','Esche','Eiche','Birke','Erle','Sonstiges Laubholz','Totholz'])
        row.addWidget(self.cb_species,1)
        self.btn_pick=QPushButton('In Karte anklicken')
        self.btn_pick.clicked.connect(self.start_picking);row.addWidget(self.btn_pick)
        inner.addLayout(row)
        self.training_info=QLabel('0 Trainingspunkte')
        inner.addWidget(self.training_info)
        self.list_training=QListWidget();self.list_training.setMinimumHeight(75);self.list_training.setMaximumHeight(150)
        inner.addWidget(self.list_training)
        row=QHBoxLayout()
        for attr,title,slot in [('btn_change','Art ändern',self._change_selected),('btn_delete','Punkt löschen',self._delete_selected),('btn_undo','Letzter Punkt',self._undo_last),('btn_clear','Alle löschen',self._clear_points)]:
            btn=QPushButton(title);setattr(self,attr,btn);btn.clicked.connect(slot);row.addWidget(btn)
        inner.addLayout(row)
        row=QHBoxLayout()
        self.btn_load_training=QPushButton('Punkte laden …');self.btn_load_training.clicked.connect(self._load_training)
        self.btn_save_training=QPushButton('Punkte speichern …');self.btn_save_training.clicked.connect(self._save_training)
        row.addWidget(self.btn_load_training);row.addWidget(self.btn_save_training)
        inner.addLayout(row)
        row=QHBoxLayout();row.addWidget(QLabel('Mindesthöhe für RGB-Auswertung (m):'))
        self.spin_min_species=QDoubleSpinBox();self.spin_min_species.setRange(0,100);self.spin_min_species.setDecimals(1);self.spin_min_species.setValue(2.)
        row.addWidget(self.spin_min_species);row.addStretch(1);inner.addLayout(row)
        self.chk_clip_rgb=QCheckBox('RGB-Vegetationsmaske für Baumartenmerkmale verwenden')
        self.chk_clip_rgb.setChecked(False);self.chk_clip_rgb.setToolTip('Die RGB-Maske dient der Klassifikation; gespeicherte Kronen und Vorratswerte bleiben unverändert.')
        inner.addWidget(self.chk_clip_rgb)
        label=QLabel('Mindestens zwei unterschiedliche Arten trainieren; mehrere Referenzbäume je Art empfohlen. Rechtsklick oder Esc beendet die Kartenauswahl.')
        label.setWordWrap(True);inner.addWidget(label)
        layout.addWidget(self.species_panel)
        self.species_panel.setVisible(False)
        self.chk_species.toggled.connect(self.species_panel.setVisible)
        self.chk_species.toggled.connect(lambda _:self._redraw_markers())
        self.btn_existing=QPushButton('Vorhandenen Bestand separat klassifizieren …')
        self.btn_existing.setIcon(QIcon(os.path.join(os.path.dirname(__file__),'baumart.webp')))
        self.btn_existing.setToolTip('Nur für bereits berechnete Bestände; nicht notwendig für diesen integrierten Ablauf.')
        self.btn_existing.clicked.connect(self.open_existing)
        layout.addWidget(self.btn_existing)
        self.btn_rescue=QPushButton('Vorhandenen Bestand dauerhaft speichern …')
        self.btn_rescue.setToolTip('Noch vorhandenes temporäres Bestandes-GeoPackage in einen dauerhaften Ordner kopieren; Projektlayer umstellen.')
        self.btn_rescue.clicked.connect(self.rescue_existing)
        layout.addWidget(self.btn_rescue)
        self.mainWidget().addExtraWidget(group)
        self._workflow_group=group
        self._update_list()

    def setParameters(self, parameters):
        """Keep Processing history / programmatic dialog preselection usable."""
        super().setParameters(parameters)
        if not hasattr(self,'chk_species'):return
        if 'SPECIES_ENABLED' in parameters:
            self.chk_species.setChecked(bool(parameters['SPECIES_ENABLED']))
        if parameters.get('SPECIES_RGB'):
            try:
                lyr=self.algorithm().parameterAsRasterLayer(parameters,'SPECIES_RGB',self.mainWidget().processing_context)
                if lyr and lyr.isValid():
                    project=QgsProject.instance()
                    if project.mapLayer(lyr.id()) is None:
                        # Keep a project-owned clone of external/temporary input.
                        lyr=QgsRasterLayer(lyr.source(),lyr.name(),lyr.providerType())
                        if lyr.isValid():project.addMapLayer(lyr)
                    if lyr.isValid():self.cb_uav.setLayer(lyr)
            except Exception as exc:
                QgsMessageLog.logMessage(
                    'RGB-Orthofoto konnte nicht vorausgewählt werden: '+str(exc),
                    'Waldschätzung', Qgis.MessageLevel.Warning)
        if parameters.get('SPECIES_TRAINING'):
            from .training_points import parse_training
            self.training_rows=parse_training(parameters['SPECIES_TRAINING']);self._update_list();self._redraw_markers()
        if 'SPECIES_MIN_HEIGHT' in parameters:self.spin_min_species.setValue(float(parameters['SPECIES_MIN_HEIGHT']))
        if 'SPECIES_CLIP_RGB' in parameters:self.chk_clip_rgb.setChecked(bool(parameters['SPECIES_CLIP_RGB']))

    def _load_rgb(self):
        path,_=QFileDialog.getOpenFileName(self,'RGB-Orthofoto wählen','','Raster (*.tif *.tiff *.ecw *.jp2 *.vrt *.img);;Alle Dateien (*.*)')
        if not path:return
        lyr=QgsRasterLayer(path,os.path.basename(path))
        if not lyr.isValid() or lyr.bandCount()<3:
            QMessageBox.warning(self,'RGB-Orthofoto','Bitte ein gültiges Raster mit mindestens drei Bändern wählen.');return
        QgsProject.instance().addMapLayer(lyr);self.cb_uav.setLayer(lyr)

    def _selected_species(self):
        species=self.cb_species.currentText().strip()
        if not species or species.casefold()=='nicht klassifiziert':
            QMessageBox.warning(self,'Baumart fehlt','Bitte eine Baumart auswählen oder eingeben.');return None
        return species

    def start_picking(self):
        if self._running or self._dispose_requested or self._picking:return
        if not self.canvas or not self.map_tool:
            QMessageBox.warning(self,'Kartenauswahl','Bitte dieses Werkzeug über die Waldschätzung-Werkzeugleiste starten.');return
        if self.isModal():
            QMessageBox.information(self,'Kartenauswahl','Für die interaktive Punkterfassung bitte Bestand über die Waldschätzung-Werkzeugleiste öffnen.');return
        if not self._selected_species():return
        self._previous_tool=self.canvas.mapTool()
        self._picking=True
        self.hide()
        self.canvas.setMapTool(self.map_tool)
        self.canvas.setFocus()
        self._iface.messageBar().pushMessage('Waldschätzung',
            f'Trainingspunkte für {self.cb_species.currentText()}: Linksklick = Punkt; Rechtsklick / Esc = zurück.',
            level=0,duration=8)

    def _point_selected(self,x,y):
        if not self._picking or not self.canvas:return
        from .training_points import crs_text
        species=self.cb_species.currentText().strip()
        crs=self.canvas.mapSettings().destinationCrs()
        if not crs.isValid() or not species:return
        self.training_rows.append({'species':species,'x':float(x),'y':float(y),'crs':crs_text(crs)})
        self._update_list();self._redraw_markers()

    def stop_picking(self, show=True):
        if not self._picking:return
        self._picking=False
        from qgis.PyQt import sip
        if self.canvas and self.canvas.mapTool()==self.map_tool:
            prev=self._previous_tool
            if prev is not None and not sip.isdeleted(prev):
                self.canvas.setMapTool(prev)
            else:
                self.canvas.unsetMapTool(self.map_tool)
        self._previous_tool=None
        if show and not self._dispose_requested:
            self.show();self.raise_();self.activateWindow()

    def _external_tool_change(self):
        if self._picking:
            # The user selected another map tool. Do not steal it back.
            self._picking=False;self._previous_tool=None
            if not self._dispose_requested:
                self.show();self.raise_();self.activateWindow()

    def _clear_markers(self):
        if self.canvas:
            from qgis.PyQt import sip
            if not sip.isdeleted(self.canvas):
                for marker in self._markers:
                    try:self.canvas.scene().removeItem(marker)
                    except RuntimeError:pass
        self._markers=[]

    def _redraw_markers(self):
        self._clear_markers()
        if not self.canvas or not self.chk_species.isChecked():return
        from .training_points import transform_point
        from .bestand_baumart import get_species_color
        target=self.canvas.mapSettings().destinationCrs()
        for row in self.training_rows:
            try:point=transform_point(row,target,QgsProject.instance().transformContext())
            except Exception as exc:
                QgsMessageLog.logMessage(
                    'Trainingspunkt konnte nicht dargestellt werden: '+str(exc),
                    'Waldschätzung', Qgis.MessageLevel.Warning)
                continue
            marker=QgsVertexMarker(self.canvas)
            marker.setCenter(point);marker.setColor(QColor('#ffffff'))
            marker.setFillColor(QColor(get_species_color(row['species'])))
            marker.setIconType(QgsVertexMarker.IconType.ICON_CIRCLE);marker.setIconSize(10);marker.setPenWidth(2)
            self._markers.append(marker)

    def _update_list(self):
        self.list_training.clear()
        counts=Counter(r['species'] for r in self.training_rows)
        from .bestand_baumart import get_species_color
        for i,r in enumerate(self.training_rows,1):
            self.list_training.addItem(f"{i:03d}  {r['species']}  ·  {r['x']:.2f} / {r['y']:.2f}")
            self.list_training.item(i-1).setForeground(QColor(get_species_color(r['species'])))
        summary='  |  '.join(f'{sp}: {n}' for sp,n in sorted(counts.items()))
        self.training_info.setText(f'{len(self.training_rows)} Trainingspunkte · {len(counts)} Baumarten'+('  |  '+summary if summary else ''))
        self.training_info.setWordWrap(True)

    def _change_selected(self):
        i=self.list_training.currentRow()
        if 0<=i<len(self.training_rows):
            species=self._selected_species()
            if species:
                self.training_rows[i]['species']=species;self._update_list();self.list_training.setCurrentRow(i);self._redraw_markers()

    def _delete_selected(self):
        i=self.list_training.currentRow()
        if 0<=i<len(self.training_rows):
            self.training_rows.pop(i);self._update_list();self._redraw_markers()

    def _undo_last(self):
        if self.training_rows:self.training_rows.pop();self._update_list();self._redraw_markers()

    def _clear_points(self):
        if not self.training_rows:return
        if QMessageBox.question(self,'Trainingspunkte','Alle erfassten Trainingspunkte löschen?',
                               QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)==QMessageBox.StandardButton.Yes:
            self.training_rows=[];self._update_list();self._redraw_markers()

    def _load_training(self):
        path,_=QFileDialog.getOpenFileName(self,'Trainingspunkte laden','','Trainingsdaten (*.json);;Alle Dateien (*.*)')
        if not path:return
        from .training_points import parse_training
        try:
            with open(path,encoding='utf-8-sig') as fh: rows=parse_training(json.load(fh))
        except Exception as e:
            QMessageBox.warning(self,'Trainingsdaten',str(e));return
        # Append rather than silently erase already captured points.
        self.training_rows.extend(rows);self._update_list();self._redraw_markers()

    def _save_training(self):
        path,_=QFileDialog.getSaveFileName(self,'Trainingspunkte speichern','Trainingspunkte.json','JSON (*.json)')
        if not path:return
        if not path.lower().endswith('.json'):path+='.json'
        try:
            with open(path,'w',encoding='utf-8') as fh:
                json.dump({'version':1,'samples':self.training_rows},fh,ensure_ascii=False,indent=2)
        except Exception as e: QMessageBox.warning(self,'Trainingspunkte',str(e))

    def resume_from_species(self):
        if self._dispose_requested:return
        self.show();self.raise_();self.activateWindow();self._redraw_markers()

    def rescue_existing(self):
        if self._running or self._dispose_requested:return
        from qgis.PyQt.QtWidgets import QInputDialog
        from qgis.core import QgsProcessingContext,QgsProcessingFeedback
        from .inventory_package import read_package,copy_inventory
        from .result_storage import path_only,default_folder,is_temporary_path
        project=QgsProject.instance()
        candidates=[]
        for layer in project.mapLayers().values():
            if not isinstance(layer,QgsVectorLayer) or layer.providerType()!='ogr':continue
            path=path_only(layer.source())
            if path in candidates or not path.lower().endswith('.gpkg') or not os.path.isfile(path):continue
            if 'layername=Baumkataster' not in layer.source().split('|')[1:]:continue
            try:
                read_package(path);candidates.append(path)
            except Exception as exc:
                QgsMessageLog.logMessage(
                    'GeoPackage ist kein vollständiger Bestand und wird übersprungen: '+str(exc),
                    'Waldschätzung', Qgis.MessageLevel.Info)
                continue
        if candidates:
            candidates.sort(key=lambda p:(not is_temporary_path(p),p))
            chosen,ok=QInputDialog.getItem(self,'Bestand dauerhaft speichern','Vorhandenes Bestandes-GeoPackage:',candidates,0,False)
            if not ok:return
        else:
            chosen,_=QFileDialog.getOpenFileName(self,'Vorhandenes Bestandes-GeoPackage auswählen','','GeoPackage (*.gpkg)')
            if not chosen:return
        folder=QFileDialog.getExistingDirectory(self,'Dauerhaften Zielordner wählen',default_folder(project))
        if not folder:return
        context=QgsProcessingContext();context.setProject(project)
        if is_temporary_path(folder,context):
            QMessageBox.warning(self,'Zielordner','Bitte einen Ordner außerhalb des temporären Verzeichnisses wählen.');return
        if QMessageBox.question(self,'Bestand dauerhaft speichern',
              'Alle drei Layer als neues GeoPackage speichern und die zugehörigen Projektlayer auf die neue Datei umstellen? Die Originaldatei bleibt unverändert.',
              QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        try:
            path=copy_inventory(chosen,folder,context,QgsProcessingFeedback(),replace_project=True)
            QMessageBox.information(self,'Gespeichert','Bestand dauerhaft gespeichert:\n'+path)
        except Exception as e:
            QMessageBox.warning(self,'Bestand konnte nicht gespeichert werden',str(e))

    def open_existing(self):
        if self._running or self._dispose_requested:return
        self.stop_picking(show=False);self._clear_markers()
        self.hide()
        try:
            if not self._opener(None,return_to=self):self.resume_from_species()
        except Exception as e:
            self.resume_from_species()
            QMessageBox.warning(self,'Baumartensegmentierung',str(e))

    def runAlgorithm(self):
        if self._running or self._dispose_requested:return
        if self._picking:self.stop_picking()
        panel=self.mainWidget()
        enabled=self.chk_species.isChecked()
        if enabled:
            rgb=self.cb_uav.currentLayer()
            if not rgb or rgb.bandCount()<3 or len({r['species'].casefold() for r in self.training_rows})<2:
                QMessageBox.warning(self,'Baumartensegmentierung','RGB-Orthofoto und Trainingspunkte aus mindestens zwei unterschiedlichen Baumarten auswählen.')
                return
            panel.extra_parameters.update({
                'SPECIES_ENABLED':True,'SPECIES_RGB':rgb.id(),
                'SPECIES_TRAINING':json.dumps({'version':1,'samples':self.training_rows},ensure_ascii=False),
                'SPECIES_MIN_HEIGHT':self.spin_min_species.value(),'SPECIES_CLIP_RGB':self.chk_clip_rgb.isChecked()})
        else:
            panel.extra_parameters.update({'SPECIES_ENABLED':False,'SPECIES_RGB':None,'SPECIES_TRAINING':''})
        self._running=True
        self._workflow_group.setEnabled(False)
        try:
            super().runAlgorithm()
        finally:
            self._running=False
            from qgis.PyQt import sip
            if not sip.isdeleted(self):
                self._workflow_group.setEnabled(True)
                if self._dispose_requested:self.close()

    def request_dispose(self):
        self._dispose_requested=True
        self.stop_picking(show=False)
        if self.feedback is not None:self.feedback.cancel()

    def _dialog_finished(self,*args):
        self.stop_picking(show=False);self._clear_markers()
        if self.canvas:
            try:self.canvas.destinationCrsChanged.disconnect(self._redraw_markers)
            except (TypeError,RuntimeError):pass

    def reject(self):
        if not self._running:self._dialog_finished()
        super().reject()

    def closeEvent(self,event):
        super().closeEvent(event)
        if event.isAccepted():self._dialog_finished()
