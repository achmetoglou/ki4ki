#!/bin/sh
# Welche Datei im Parkplatz gehoert zu welcher Zeile im parkplatz.log?
#
# Aufruf (auf dem Server, im Projektordner):
#     sh bau/parkplatz-liste.sh               # Ordner ./dokumente
#     sh bau/parkplatz-liste.sh /pfad/zu/dokumente
# Zurueckholen: die angezeigte Datei von parkplatz/<Unterpfad> nach
#   input/<Unterpfad> verschieben (bei einem freien Namen den Zusatz
#   .<Kennung> wieder entfernen) - siehe doku/BETRIEB.md, Abschnitt 5.1.
D="${1:-dokumente}"
if [ ! -d "$D" ]; then
  echo "Kein Ordner: $D" >&2
  exit 1
fi
exec python3 - "$D" <<'PY'
import os, re, sys

wurzel = sys.argv[1]

def kennung(pfad):
    # Dieselbe Rechnung wie kennungVon() in "Nur ein Bereich je Durchgang":
    # FNV-1a und djb2 ueber die Codepunkte, je 32 Bit, Basis 36, je 7 Stellen.
    h, g = 2166136261, 5381
    for c in pfad:
        cp = ord(c)
        h = ((h ^ cp) * 16777619) & 0xFFFFFFFF
        g = (g * 33 + cp) & 0xFFFFFFFF
    return basis36(h).rjust(7, "0") + basis36(g).rjust(7, "0")

def basis36(n):
    z = "0123456789abcdefghijklmnopqrstuvwxyz"
    s = ""
    while True:
        n, r = divmod(n, 36)
        s = z[r] + s
        if n == 0:
            return s

FREI = re.compile(r"^(?P<stamm>.+)\.(?P<h>[a-z0-9]{8})(?:-\d+)?(?P<endung>\.[^.]+)?$", re.S)
ZEILE = re.compile(r"^\[(?P<zeit>[^\]]*)\]\s*(?P<bereich>[^|]*?)\s*\|\s*(?P<k>[a-z0-9-]+)\s*\|\s*(?P<grund>.*)$")

for bereich in sorted(os.listdir(wurzel)):
    park = os.path.join(wurzel, bereich, "parkplatz")
    if not os.path.isdir(park):
        continue
    umbenannt = {}
    klar = {}
    for ordner, _, dateien in os.walk(park):
        for name in dateien:
            if name == "parkplatz.log":
                continue
            voll = os.path.join(ordner, name)
            rel = os.path.relpath(voll, park)
            unter = os.path.dirname(rel)
            k = kennung("/files/dokumente/%s/input/%s" % (bereich, rel.replace(os.sep, "/")))
            klar.setdefault(k, []).append(rel)
            m = FREI.match(name)
            if m:
                original = m.group("stamm") + (m.group("endung") or "")
                r = os.path.join(unter, original) if unter else original
                k2 = kennung("/files/dokumente/%s/input/%s" % (bereich, r.replace(os.sep, "/")))
                if k2[:8] == m.group("h"):
                    umbenannt.setdefault(k2, []).append(rel)
    log = os.path.join(park, "parkplatz.log")
    if not os.path.isfile(log):
        continue
    print("== %s" % bereich)
    with open(log, encoding="utf-8", errors="replace") as fh:
        for zeile in fh:
            m = ZEILE.match(zeile.rstrip("\n"))
            if not m:
                continue
            treffer = sorted(set(umbenannt.get(m.group("k")) or klar.get(m.group("k"), [])))
            ort = ", ".join("parkplatz/" + t for t in treffer) if treffer \
                else "(nicht mehr im Parkplatz - schon zurueckgelegt?)"
            print("%s  %s  %s  | %s" % (m.group("zeit"), m.group("k"), ort,
                                        m.group("grund")[:90]))
PY
