#!/usr/bin/env python3
"""Eine Zeile Zahlen je Frage - fuer den Vergleich alter Weg / Trichter.
"""
import json
import os
import re
import sys
import threading
import time

DATEI = os.environ.get("KI4KI_MESSUNG") or ""

ZAHLEN = ("dokumente", "werkzeuge", "modellaufrufe", "runden",
          "ms_vorwissen", "ms_werkzeuge", "ms_modell", "ms_beleg", "ms_gesamt", "ms_vorlauf",
          "ollama_ms_total", "ollama_ms_load", "ollama_ms_prompt", "ollama_ms_eval",
          "prompt_tok", "antwort_tok", "parallel",
          "belege_ok", "belege_offen", "belege_nein",
          # Mischweg (doku/MISCHWEG.md): Dauer der Vektorsuche, ihre Treffer, davon im Ergebnis gelandet.
          "vektor_ms", "vektor_treffer", "vektor_genutzt",
          "schluss_rueckfall")
WAHR = ("abgeschnitten", "hintergrund", "zeitgrenze", "modell_aufrufe_gekuerzt")
WORTE = {"weg": ("schleife", "trichter", "fundstellen", "rueckfall", "bestand", "hinweis"),
         "modus": ("abfrage", "chat", "fachfrage"),
         "done_reason": ("stop", "length", "load", "unload"),
         "fehler": ("zeit", "status", "leer", "netz", "modell"),
         "abschluss": ("zeit", "deckel", "aus", "leer"),
         # Mischweg an/aus und warum die Vektorsuche nichts brachte - der Zug laeuft dann mit der Wortsuche.
         "vektor": ("an", "aus"),
         "vektor_fehler": ("zeit", "status", "leer", "netz")}
TEILE = ("vorlauf_teile", "bestand_teile")
TEIL_AB_MS = 50
_BEZEICHNER = re.compile(r"^[a-z][a-z_]{0,39}$")
BELEGLESER_GRUENDE = ("ungeprueft", "veto_name", "veto_kennung", "veto_fehler", "modell_nein", "modell_teilweise",
                      "zeile_fehlt", "einheiten_teil", "einheiten_keine", "wache", "woerter", "modell_fehler", "sonst")
RUNDEN = {"belegrunde": ("lief", "saetze", "ersetzt", "gestrichen", "behalten", "uebernommen", "ms"),
          "belegleser": ("lief", "saetze", "hoch", "runter", "fehler", "ms", "vermerkt_ungeprueft",
                         "aufrufe_reserviert", "aufrufe_genutzt", "gruende")}
# Felder einer Runde, die selbst feste Zahlenfelder sind (statt einer Zahl).
RUNDEN_TEILE = {("belegleser", "gruende"): BELEGLESER_GRUENDE}
VERMERK_WEGE = ("klammer", "tabellenzeile", "wertsatz", "zitat")
FESTE_ZAEHLER = {"vermerk_wege": VERMERK_WEGE}
AUFRUFE = ("modell_aufrufe",)
AUFRUF_ARTEN = ("runde", "waechter", "schluss", "zweitversuch", "nachgang", "belegrunde", "belegleser")
AUFRUF_ZAHLEN = ("werkzeuge", "prompt_tok", "ms_prompt", "ms_eval", "antwort_tok", "ms_load", "ms_ollama", "ms",
                 "fehler")
AUFRUFE_HOECHSTENS = 24
FELDER = ZAHLEN + WAHR + tuple(WORTE) + TEILE + tuple(RUNDEN) + AUFRUFE + tuple(FESTE_ZAEHLER)
_SCHREIBEN = threading.Lock()


def fehler_code(text):
    """Fehlertext -> Code. Der Text selbst kommt nie in die Zeile."""
    if not text:
        return None
    t = str(text).lower()
    if "timed out" in t or "timeout" in t or "zeitbudget" in t:
        return "zeit"
    if "status" in t:
        return "status"
    if "leer" in t:
        return "leer"
    if any(w in t for w in ("connection", "refused", "errno", "unreachable", "name resolution")):
        return "netz"
    return "modell" if t.startswith("modell") else "sonst"


def _feste_zahlen(v, schluessel):
    if not isinstance(v, dict):
        return None
    aus = {}
    for s in schluessel:
        try:
            aus[s] = int(v.get(s) or 0)
        except (TypeError, ValueError):
            aus[s] = 0
    return aus


def _ein_aufruf(x):
    """Ein Eintrag von modell_aufrufe: nur die festen Felder, Zahlen als int (fehlend 0), Art aus der festen Liste."""
    x = x if isinstance(x, dict) else {}
    aus = {"art": x.get("art") if x.get("art") in AUFRUF_ARTEN else "sonst"}
    for s in AUFRUF_ZAHLEN:
        try:
            aus[s] = int(x.get(s) or 0)
        except (TypeError, ValueError):
            aus[s] = 0
    return aus


class Messung(object):
    def __init__(self, eingang=None, uhr=time.monotonic):
        self._uhr = uhr
        self._start = uhr() if eingang is None else eingang
        self._zeit = time.strftime("%Y-%m-%dT%H:%M")
        self._werte = {}

    def setze(self, **werte):
        for k, v in werte.items():
            if k not in FELDER:
                raise KeyError("Messzeile kennt kein Feld %r" % k)
            if v is None:
                continue
            if k in ZAHLEN:
                self._werte[k] = int(v)
            elif k in WAHR:
                self._werte[k] = bool(v)
            elif k in TEILE:
                teile = {}
                for schritt, ms in dict(v).items():
                    s = schritt if _BEZEICHNER.match(str(schritt)) else "sonst"
                    teile[s] = teile.get(s, 0) + int(ms)
                teile = {s: ms for s, ms in teile.items() if ms >= TEIL_AB_MS}
                if teile:
                    self._werte[k] = teile
                else:
                    self._werte.pop(k, None)
            elif k in AUFRUFE:
                if isinstance(v, (list, tuple)):
                    self._werte[k] = [_ein_aufruf(x) for x in list(v)[:AUFRUFE_HOECHSTENS]]
                    if len(v) > AUFRUFE_HOECHSTENS:
                        self._werte["modell_aufrufe_gekuerzt"] = True
                    else:
                        self._werte.pop("modell_aufrufe_gekuerzt", None)
                else:
                    self._werte.pop(k, None)
            elif k in RUNDEN:
                if isinstance(v, dict):
                    self._werte[k] = {s: (_feste_zahlen(v.get(s), RUNDEN_TEILE[(k, s)]) if (k, s) in RUNDEN_TEILE
                                          else int(v.get(s) or 0)) for s in RUNDEN[k]
                                      if (k, s) not in RUNDEN_TEILE or isinstance(v.get(s), dict)}
                else:
                    self._werte.pop(k, None)
            elif k in FESTE_ZAEHLER:
                z = _feste_zahlen(v, FESTE_ZAEHLER[k])
                if z is None:
                    self._werte.pop(k, None)
                else:
                    self._werte[k] = z
            else:
                self._werte[k] = v if v in WORTE[k] else "sonst"

    def aus_ergebnis(self, e):
        """Zahlen aus dem Ergebnis von gespraech.fuehren uebernehmen."""
        e = e or {}
        n = e.get("nutzung") or {}
        self.setze(werkzeuge=e.get("werkzeuge"), modellaufrufe=e.get("modellaufrufe"),
                   ms_werkzeuge=e.get("ms_werkzeuge"), ms_modell=e.get("ms_modell"),
                   prompt_tok=n.get("prompt"), antwort_tok=n.get("antwort"),
                   ollama_ms_total=n.get("dauer_ms"), ollama_ms_load=n.get("ms_load"),
                   ollama_ms_prompt=n.get("ms_prompt"), ollama_ms_eval=n.get("ms_eval"),
                   abgeschnitten=bool(n.get("abgeschnitten")),
                   runden=e.get("runden"), abschluss=e.get("abschluss") or None,
                   done_reason=e.get("done_reason") or None,
                   fehler=fehler_code(e.get("fehler")), belegrunde=e.get("belegrunde"),
                   modell_aufrufe=e.get("aufrufe_modell"), schluss_rueckfall=e.get("schluss_rueckfall"))

    def hat(self, feld):
        return feld in self._werte

    def seit_eingang_ms(self):
        return max(0, int((self._uhr() - self._start) * 1000))

    def zeile(self):
        z = {"zeit": self._zeit}
        for k in FELDER:
            z[k] = self._werte.get(k)
        return z

    def schreiben(self, datei=None):
        ziel = DATEI if datei is None else datei
        if not ziel:
            return False
        try:
            zeile = json.dumps(self.zeile(), ensure_ascii=True, sort_keys=True)
            with _SCHREIBEN:
                with open(ziel, "a", encoding="utf-8") as fh:
                    fh.write(zeile + "\n")
            return True
        except Exception as e:
            print("[Messung] nicht geschrieben: %s" % type(e).__name__,
                  file=sys.stderr, flush=True)
            return False
