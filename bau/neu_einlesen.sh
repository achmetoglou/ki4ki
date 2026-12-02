#!/bin/bash
# Vorhandene Dokumente eines Bereichs neu einlesen - mit Bildbeschreibung.
# Entwurf und Ablauf: doku/NEU-EINLESEN.md
#
# Aufruf aus dem Projektordner (~/ki4ki):
#   bau/neu_einlesen.sh --bereich <name> --trocken
#   bau/neu_einlesen.sh --bereich <name> --probe 2
#   bau/neu_einlesen.sh --bereich <name>
#
# Das Werkzeug laeuft im Container ki4ki-pruef-proxy: nur der hat Docling,
# mkmd-Dienst, AnythingLLM und den API-Schluessel beisammen. Kopiert werden
# bei JEDEM Aufruf das Werkzeug, sein Hilfsmodul und Ablaufplan 2 (daraus
# kommen die Docling-Einstellungen) - nach einem Neustart des Containers ist
# /tmp leer. Der Zustand liegt in /daten/pruefung und ueberlebt das.
set -eu
cd "$(dirname "$0")/.."
C=ki4ki-pruef-proxy
docker cp bau/neu_einlesen.py "$C":/tmp/neu_einlesen.py
docker cp bau/bilder_nachholen.py "$C":/tmp/bilder_nachholen.py
docker cp pruef-proxy/bildmarke.py "$C":/tmp/bildmarke.py
docker cp mkmd-dienst/bildbeschreibung.py "$C":/tmp/bildbeschreibung.py
docker cp n8n-workflows/2_Dateien-in-JSON-umwandeln.json "$C":/tmp/ablaufplan2.json
# -t nur am Terminal: Mit nohup oder im Hintergrund gibt es keines.
T=""
if [ -t 0 ] && [ -t 1 ]; then T="-t"; fi
exec docker exec -i $T "$C" python3 /tmp/neu_einlesen.py \
     --ablaufplan /tmp/ablaufplan2.json "$@"
