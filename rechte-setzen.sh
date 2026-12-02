#!/bin/sh
# Die Rechte auf dokumente/ richtigstellen - EIN Durchgang.
#
#   Genau deshalb darf dieses Skript im Takt laufen: Steht alles richtig,
#   fasst es nichts an und keine Uhr bewegt sich.
#
# Aufruf:  rechte-setzen.sh [zielordner]
# Umgebung: KI4KI_GID (Gruppe des Server-Nutzers), KI4KI_UID_ANLAGE (1000)
set -u

ZIEL="${1:-/files/dokumente}"
U="${KI4KI_UID_ANLAGE:-1000}"
G="${KI4KI_GID:-1000}"

mkdir -p "$ZIEL" || exit 1

find "$ZIEL" ! -user  "$U" -exec chown "$U" {} +
find "$ZIEL" ! -group "$G" -exec chgrp "$G" {} +
find "$ZIEL" -type d ! -perm 2775 -exec chmod 2775 {} +
find "$ZIEL" -type f ! -perm 664  -exec chmod 664  {} +
