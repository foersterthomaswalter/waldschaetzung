import os
from functools import partial
import processing
from qgis.PyQt import sip
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction, QMessageBox
from qgis.core import QgsApplication


class ForstAnalysePlugin:
    # =========================================================================
    # 1. INITIALISIERUNG & PLUGIN-LEBENSZYKLUS
    # =========================================================================
    def __init__(self, iface):
        self.iface = iface
        self.provider = None
        self.actions = []
        self.toolbar = None
        self._active_dlg = None
        self._active_alg = None
        self._return_bestand = None
        self._dialog_token = None
        self._bestand_dlg = None
        self._bestand_alg = None
        self._bestand_token = None
        self._unloading = False
        self.menu_name = 'Waldschätzung'
        self.plugin_dir = os.path.dirname(__file__)

    def initProcessing(self):
        if self.provider is None:
            try:
                from .provider import ForstAnalyseProvider
            except ImportError as exc:
                raise RuntimeError(
                    'Waldschätzung: Python-Abhängigkeit fehlt oder ist inkompatibel. '
                    'Bitte GDAL, NumPy und SciPy in der QGIS-Python-Umgebung prüfen. '
                    f'Details: {exc}') from exc
            self.provider = ForstAnalyseProvider()
            QgsApplication.processingRegistry().addProvider(self.provider)

    def initGui(self):
        self._unloading = False
        # 1. Processing-Provider registrieren
        self.initProcessing()

        # 2. Eigene Werkzeugleiste im Bedienfeld anlegen
        self.toolbar = self.iface.addToolBar('Waldschätzung')
        self.toolbar.setObjectName('WaldschaetzungToolbar')

        # 3. Werkzeuge definieren (Algorithmus-ID, Titel, Icon-Dateiname)
        # Workflow order, not alphabetical. Segmentation is an optional
        # step inside Bestand and remains callable by its original algorithm ID.
        tools = [
            ('waldschaetzung:forsttreetopsvoronoi',
             '1 · Bestand: Einzelbäume, Kronen & Baumarten (optional)', 'bestand.svg'),
            ('waldschaetzung:forsthangneigunganalyse',
             '2 · Bringung: Bringungsgrenzen', 'bringung.svg'),
            ('waldschaetzung:forstunterabteilunganalyse',
             '3 · Unterabteilung: Forstliche Einheiten & Operat', 'unterabteilung.svg'),
        ]

        # 4. Actions für Menü "Erweiterungen" und Toolbar erstellen
        for alg_id, title, icon_file in tools:
            icon_path = os.path.join(self.plugin_dir, icon_file)
            action = QAction(QIcon(icon_path), title, self.iface.mainWindow())
            action.setToolTip(title)
            action.setStatusTip(title)
            action.triggered.connect(partial(self.run_algorithm, alg_id))

            self.iface.addPluginToMenu(self.menu_name, action)
            self.toolbar.addAction(action)
            self.actions.append(action)

    @staticmethod
    def _alive(obj):
        return obj is not None and not sip.isdeleted(obj)

    def _clear_dialog(self, token):
        if self._dialog_token is token:
            self._active_dlg = None
            self._active_alg = None
            self._dialog_token = None
            previous=self._return_bestand
            self._return_bestand=None
            if not self._unloading and self._alive(previous):
                QTimer.singleShot(0,partial(self._restore_bestand,previous))

    def _restore_bestand(self,dialog):
        if not self._unloading and self._alive(dialog):
            dialog.resume_from_species()

    def _clear_bestand(self, token):
        if self._bestand_token is token:
            self._bestand_dlg = self._bestand_alg = self._bestand_token = None

    def unload(self):
        self._unloading = True
        self._return_bestand=None
        bestand = self._bestand_dlg
        self._bestand_dlg = self._bestand_alg = self._bestand_token = None
        if self._alive(bestand):
            try:
                if getattr(bestand,'_running',False):
                    bestand.request_dispose()
                else:
                    bestand.close()
                    if self._alive(bestand):
                        bestand.deleteLater()
            except RuntimeError:
                pass
        # A QGIS-owned dialog can already be deleted on C++ side even when
        # the Python attribute is not None. Clear references BEFORE closing.
        dlg = self._active_dlg
        self._active_dlg = self._active_alg = self._dialog_token = None
        if self._alive(dlg):
            try:
                if getattr(dlg, '_running', False):
                    # DialogFeedback processes Qt events in a synchronous run.
                    # Defer destruction until the algorithm unwinds.
                    dlg.request_dispose()
                else:
                    dlg.close()
                    if self._alive(dlg):
                        dlg.deleteLater()
            except RuntimeError:
                # The underlying C++ dialog might have been destroyed by Qt.
                pass
        for action in self.actions:
            if self._alive(action):
                try:
                    self.iface.removePluginMenu(self.menu_name, action)
                    if self._alive(self.toolbar):
                        self.toolbar.removeAction(action)
                    action.deleteLater()
                except RuntimeError:
                    pass
        self.actions.clear()
        if self._alive(self.toolbar):
            self.toolbar.deleteLater()
        self.toolbar = None
        provider = self.provider
        self.provider = None
        if self._alive(provider):
            QgsApplication.processingRegistry().removeProvider(provider)

    # =========================================================================
    # 2. DIALOG-AUFRUF
    # =========================================================================
    def open_species(self, payload=None, return_to=None):
        if self._unloading or not self._alive(self.provider):
            return False
        if self._alive(self._active_dlg):
            dlg=self._active_dlg
            if payload is None or getattr(dlg,'_running',False):
                if return_to is not None:
                    self._return_bestand=return_to
                    dlg.btn_back.show()
                dlg.show();dlg.raise_();dlg.activateWindow()
                if payload is not None:
                    self.iface.messageBar().pushWarning('Waldschätzung',
                        'Die vorherige Segmentierung läuft noch. Der neue Bestand ist gespeichert.')
                return True
            if QMessageBox.question(self.iface.mainWindow(),'Baumartensegmentierung',
                    'Die bisherige Segmentierung schließen und den neuen Bestandeslauf öffnen? '
                    'Nicht gespeicherte Trainingsauswahlen gehen dabei verloren.',
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
                return False
            dlg.close()
            if self._alive(dlg): dlg.deleteLater()
        self._active_dlg = self._active_alg = self._dialog_token = None
        alg = QgsApplication.processingRegistry().createAlgorithmById('waldschaetzung:baumart')
        if alg is None: return False
        dlg=alg.createCustomParametersWidget(self.iface.mainWindow())
        if payload is not None:
            try:
                dlg.bind_bestand_result(payload)
            except Exception as e:
                dlg.close();dlg.deleteLater()
                self.iface.messageBar().pushWarning('Waldschätzung',str(e))
                return False
        token=object()
        self._active_alg,self._active_dlg,self._dialog_token=alg,dlg,token
        self._return_bestand=return_to
        dlg.btn_back.setVisible(return_to is not None)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose,True)
        dlg.destroyed.connect(lambda *args,t=token:self._clear_dialog(t))
        dlg.show()
        return True

    def run_algorithm(self, alg_id, checked=False):
        if self._unloading: return
        if alg_id=='waldschaetzung:baumart':
            self.open_species()
            return
        if alg_id=='waldschaetzung:forsttreetopsvoronoi':
            if self._alive(self._bestand_dlg):
                if self._return_bestand is self._bestand_dlg and self._alive(self._active_dlg):
                    if getattr(self._active_dlg,'_running',False):
                        self._active_dlg.show();self._active_dlg.raise_()
                    else:
                        self._active_dlg.close()
                    return
                if getattr(self._bestand_dlg,'_picking',False):
                    self._bestand_dlg.stop_picking()
                else:
                    self._bestand_dlg.show();self._bestand_dlg.raise_();self._bestand_dlg.activateWindow()
                return
            self._bestand_dlg=self._bestand_alg=self._bestand_token=None
            alg=QgsApplication.processingRegistry().createAlgorithmById(alg_id)
            if alg is None: return
            from .workflow import BestandWorkflowDialog
            dlg=BestandWorkflowDialog(alg,parent=self.iface.mainWindow(),opener=self.open_species,iface=self.iface)
            token=object()
            self._bestand_alg,self._bestand_dlg,self._bestand_token=alg,dlg,token
            dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose,True)
            dlg.destroyed.connect(lambda *args,t=token:self._clear_bestand(t))
            dlg.show()
            return
        processing.execAlgorithmDialog(alg_id,{})

def classFactory(iface):
    return ForstAnalysePlugin(iface)
