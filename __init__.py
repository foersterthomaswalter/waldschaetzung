import os
from functools import partial
import processing
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction
from qgis.core import QgsApplication
from .provider import ForstAnalyseProvider


class ForstAnalysePlugin:
    # =========================================================================
    # 1. INITIALISIERUNG & PLUGIN-LEBENSZYKLUS
    # =========================================================================
    def __init__(self, iface):
        self.iface = iface
        self.provider = None
        self.actions = []
        self.toolbar = None
        self.menu_name = 'Waldschätzung'
        self.plugin_dir = os.path.dirname(__file__)

    def initProcessing(self):
        self.provider = ForstAnalyseProvider()
        QgsApplication.processingRegistry().addProvider(self.provider)

    def initGui(self):
        # 1. Processing-Provider registrieren
        self.initProcessing()

        # 2. Eigene Werkzeugleiste im Bedienfeld anlegen
        self.toolbar = self.iface.addToolBar('Waldschätzung')
        self.toolbar.setObjectName('WaldschaetzungToolbar')

        # 3. Werkzeuge definieren (Algorithmus-ID, Titel, Icon-Dateiname)
        tools = [
            (
                'waldschaetzung:forsttreetopsvoronoi',
                'Bestand: Stammzahl, Baumkrone und Bestandesklasse',
                'bestand.png'
            ),
            (
                'waldschaetzung:forsthangneigunganalyse',
                'Bringung: Hangneigung & Weg-Einzugsgebiete',
                'bringung.png'
            ),
            (
                'waldschaetzung:forstunterabteilunganalyse',
                'Unterabteilung: Forstliche Einheiten & Operat',
                'unterabteilung.png'
            )
        ]

        # 4. Actions für Menü "Erweiterungen" und Toolbar erstellen
        for alg_id, title, icon_file in tools:
            icon_path = os.path.join(self.plugin_dir, icon_file)
            action = QAction(QIcon(icon_path), title, self.iface.mainWindow())
            action.triggered.connect(partial(self.run_algorithm, alg_id))

            self.iface.addPluginToMenu(self.menu_name, action)
            self.toolbar.addAction(action)
            self.actions.append(action)

    def unload(self):
        # Menüeinträge und Toolbar-Icons entfernen
        for action in self.actions:
            self.iface.removePluginMenu(self.menu_name, action)
            if self.toolbar:
                self.toolbar.removeAction(action)

        # Toolbar selbst entfernen
        if self.toolbar:
            del self.toolbar
            self.toolbar = None

        # Processing-Provider entfernen
        if self.provider:
            QgsApplication.processingRegistry().removeProvider(self.provider)

    # =========================================================================
    # 2. DIALOG-AUFRUF
    # =========================================================================
    def run_algorithm(self, alg_id):
        """Öffnet den Standard-QGIS-Dialog für den gewählten Algorithmus."""
        processing.execAlgorithmDialog(alg_id, {})


def classFactory(iface):
    return ForstAnalysePlugin(iface)
