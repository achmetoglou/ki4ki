#!/usr/bin/env python3
"""Werte (Spec 1.3): 240 s statt der 150 s aus dem Entwurf - 150 war fuer
  den Trichter bemessen (ein Modellaufruf), nicht fuer die heutige Schleife,
  deren Antwort erst in der dritten Runde entsteht. Nachrechnen mit
  messvergleich.py: Schlusszug = 47 s + p95 Prefill, Frist = max(240, p90
  Gesamtzeit + 20).
"""
import os
import time

AN = (os.environ.get("KI4KI_FRIST_AN") or "1") == "1"
FRIST = float(os.environ.get("KI4KI_FRAGE_FRIST") or "240")
# Ein ganzes Dokument zusammenzufassen dauert laenger (mehrere Teile je
# rund 110.000 Zeichen); heute wird es fertig, nur langsam - das bleibt so.
FRIST_ZUSAMMENFASSUNG = float(os.environ.get("KI4KI_FRIST_ZUSAMMENFASSUNG") or "600")
# Zeit, die immer fuer Belegpruefung, Verlinkung und Senden bleibt.
RESERVE = float(os.environ.get("KI4KI_ABSCHLUSS_RESERVE") or "10")
# Zeit fuer den letzten Modellaufruf ohne Werkzeuge - vor Ablauf eingeplant.
SCHLUSSZUG = float(os.environ.get("KI4KI_SCHLUSSZUG") or "60")
JE_ANTWORT = int(os.environ.get("KI4KI_WERKZEUGE_JE_ANTWORT") or "3")
JE_FRAGE = int(os.environ.get("KI4KI_WERKZEUGE_JE_FRAGE") or "6")
# Darunter lohnt kein Modellaufruf / kein pdftotext-Start.
MIN_MODELL = 20.0
MIN_PDF = 5.0
# Laengste moegliche Frage - Mass fuer Sperrdauer und Hintergrundpause.
LAENGSTE = max(FRIST, FRIST_ZUSAMMENFASSUNG)


class Frist(object):
    def __init__(self, eingang=None, dauer=None, reserve=None, schlusszug=None,
                 uhr=time.monotonic):
        self._uhr = uhr
        self._start = uhr() if eingang is None else eingang
        self._dauer = float(FRIST if dauer is None else dauer)
        self._reserve = float(RESERVE if reserve is None else reserve)
        self._schlusszug = float(SCHLUSSZUG if schlusszug is None else schlusszug)

    @property
    def dauer(self):
        return self._dauer

    def rest(self):
        """Sekunden bis Ablauf, nie negativ."""
        return max(0.0, self._dauer - (self._uhr() - self._start))

    def fuer_werkzeug(self):
        """Restzeit fuer ein Werkzeug (Schlusszug und Reserve bleiben frei).
        None = kein Werkzeug mehr starten."""
        z = self.rest() - self._reserve - self._schlusszug
        return z if z > 0 else None

    def fuer_modell(self, hoechstens, schlusszug_frei=False):
        """Zeitgrenze fuer einen Modellaufruf: hoechstens `hoechstens`, nie
        mehr als die Restzeit ohne Reserve (und ohne Schlusszug, wenn er
        danach noch passen muss). None = unter MIN_MODELL, nicht starten."""
        z = self.rest() - self._reserve - (self._schlusszug if schlusszug_frei else 0.0)
        z = min(float(hoechstens), z)
        return z if z >= MIN_MODELL else None
