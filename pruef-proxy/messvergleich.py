#!/usr/bin/env python3
"""Messzeilen auswerten - gibt NUR Zahlen aus (kein Inhalt steht drin).

  docker exec -i ki4ki-pruef-proxy python3 - [JJJJ-MM-TT] < pruef-proxy/messvergleich.py

Je Weg: Anzahl, Median/p90/p95/Maximum der Gesamtzeit (s), die Aufteilung
(Mediane von Vorwissen, Werkzeugen, Modell in s; Modellaufrufe), die
Token-Raten von Ollama (Prefill und Schreiben, Token/s), Fragen mit Fehler,
abgeschnittene Antworten, Zeitgrenzen und den Anteil belegter Aussagen.
"""
import json
import math
import os
import statistics
import sys


def _perzentil(werte, q):
    """Nearest-Rank: der kleinste Wert, unter dem mindestens q der Werte liegen."""
    if not werte:
        return None
    s = sorted(werte)
    return s[max(0, int(math.ceil(q * len(s))) - 1)]


def _zahl(z, k):
    v = z.get(k)
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def auswerten(zeilen):
    wege = {}
    for z in zeilen:
        if not isinstance(z, dict) or not z.get("weg"):
            continue
        w = wege.setdefault(str(z["weg"]), {
            "zeiten": [], "vorwissen": [], "werkzeuge": [], "modell": [], "aufrufe": [],
            "fehler": 0, "ok": 0, "alle": 0, "abgeschnitten": 0, "zeitgrenze": 0,
            "p_tok": 0, "p_ms": 0, "e_tok": 0, "e_ms": 0})
        ms = _zahl(z, "ms_gesamt")
        if ms is not None:
            w["zeiten"].append(ms / 1000.0)
        for feld, ziel in (("ms_vorwissen", "vorwissen"), ("ms_werkzeuge", "werkzeuge"),
                           ("ms_modell", "modell")):
            v = _zahl(z, feld)
            if v is not None:
                w[ziel].append(v / 1000.0)
        if _zahl(z, "modellaufrufe") is not None:
            w["aufrufe"].append(z["modellaufrufe"])
        if z.get("fehler"):
            w["fehler"] += 1
        if z.get("abgeschnitten") is True:
            w["abgeschnitten"] += 1
        if z.get("zeitgrenze") is True:
            w["zeitgrenze"] += 1
        for tok, dauer, a, b in (("prompt_tok", "ollama_ms_prompt", "p_tok", "p_ms"),
                                 ("antwort_tok", "ollama_ms_eval", "e_tok", "e_ms")):
            if _zahl(z, tok) is not None and _zahl(z, dauer):
                w[a] += z[tok]
                w[b] += z[dauer]
        ok = z.get("belege_ok") if isinstance(z.get("belege_ok"), int) else 0
        sonst = sum(z.get(k) for k in ("belege_offen", "belege_nein") if isinstance(z.get(k), int))
        w["ok"] += ok
        w["alle"] += ok + sonst

    def _r(v):
        return round(v, 1) if v is not None else None

    aus = {}
    for weg, w in wege.items():
        t = w["zeiten"]
        aus[weg] = {"anzahl": len(t),
                    "median_s": _r(statistics.median(t)) if t else None,
                    "p90_s": _r(_perzentil(t, 0.90)),
                    "p95_s": _r(_perzentil(t, 0.95)),
                    "max_s": _r(max(t)) if t else None,
                    "vorwissen_s": _r(statistics.median(w["vorwissen"])) if w["vorwissen"] else None,
                    "werkzeuge_s": _r(statistics.median(w["werkzeuge"])) if w["werkzeuge"] else None,
                    "modell_s": _r(statistics.median(w["modell"])) if w["modell"] else None,
                    "modellaufrufe": statistics.median(w["aufrufe"]) if w["aufrufe"] else None,
                    "prefill_tok_s": int(round(1000.0 * w["p_tok"] / w["p_ms"])) if w["p_ms"] else None,
                    "schreib_tok_s": int(round(1000.0 * w["e_tok"] / w["e_ms"])) if w["e_ms"] else None,
                    "fehler": w["fehler"],
                    "abgeschnitten": w["abgeschnitten"],
                    "zeitgrenze": w["zeitgrenze"],
                    "belegt_prozent": int(round(100.0 * w["ok"] / w["alle"])) if w["alle"] else None}
    return aus


def main():
    datei = os.environ.get("KI4KI_MESSUNG") or "/daten/pruefung/messung.jsonl"
    seit = sys.argv[1] if len(sys.argv) > 1 else ""
    zeilen = []
    try:
        for roh in open(datei, encoding="utf-8"):
            try:
                z = json.loads(roh)
            except ValueError:
                continue
            if str(z.get("zeit") or "") >= seit:
                zeilen.append(z)
    except OSError:
        print("keine Messdatei")
        return 1
    erg = sorted(auswerten(zeilen).items())
    print("Gesamtzeit je Frage (Sekunden)")
    print("%-12s %6s %8s %7s %7s %7s %6s %8s %6s %8s"
          % ("weg", "fragen", "median", "p90", "p95", "max", "fehler", "abgeschn", "grenze", "belegt%"))
    for weg, a in erg:
        print("%-12s %6d %8s %7s %7s %7s %6d %8d %6d %8s"
              % (weg, a["anzahl"], a["median_s"], a["p90_s"], a["p95_s"], a["max_s"],
                 a["fehler"], a["abgeschnitten"], a["zeitgrenze"], a["belegt_prozent"]))
    print("")
    print("Aufteilung (Mediane, Sekunden) und Raten (Token/s)")
    print("%-12s %9s %9s %7s %8s %8s %8s"
          % ("weg", "vorwissen", "werkzeuge", "modell", "aufrufe", "prefill", "schreiben"))
    for weg, a in erg:
        print("%-12s %9s %9s %7s %8s %8s %8s"
              % (weg, a["vorwissen_s"], a["werkzeuge_s"], a["modell_s"], a["modellaufrufe"],
                 a["prefill_tok_s"], a["schreib_tok_s"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
