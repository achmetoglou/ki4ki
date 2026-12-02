#!/usr/bin/env python3
"""Zusammenfassung in mehreren Durchgaengen - damit wirklich ALLES gelesen wird.

ZIEL: Das Dokument soll vollstaendig gelesen werden, nicht nur ein kleiner
Anteil (frueher rund 7 %). Fuer die Wissensdatenbank eines
Forschungsinstituts ist Teil-Lektuere zu wenig.

Gemessen am Bestand:
    kleinstes 628 | Median 151.117 | groesstes 1.370.571 Zeichen
    Bei 110.000 je Durchgang passen rund ein Drittel der Dokumente ganz
    hinein. Der Rest braucht zwei bis dreizehn Durchgaenge.

DER WEG ZU 100 %: Das Dokument wird in Stuecke geteilt, die je fuer sich
hineinpassen. Jedes Stueck wird zusammengefasst, und aus diesen
Teilzusammenfassungen entsteht die endgueltige. Nichts wird ausgelassen.

DER PREIS: Ein Dokument von 668.000 Zeichen braucht sieben Durchgaenge
plus einen zum Zusammenfuehren. Bei rund vier Minuten je Durchgang sind
das gut eine halbe Stunde - niemand wartet das im Chat ab.

DESHALB GEHOERT DAS ERGEBNIS IN DEN BESTAND, nicht in die Frage: Die
Zusammenfassung wird EINMAL erzeugt und gemerkt. Die erste Frage nach
einem grossen Dokument dauert; jede weitere ist sofort da. Auf Dauer
gehoert sie in die naechtliche Aufnahme - dann ist sie schon fertig,
bevor jemand fragt.

Dieses Modul liefert die Bausteine; eingehaengt wird es im naechsten
Schritt.
"""
import hashlib
import json
import os
import re

import fusszeile
import ollamaruf

# Wie viel Text in EINEN Durchgang geht. Bewusst unter dem rechnerischen
# Maximum: Anweisung, Antwort und die Ungenauigkeit der Schaetzung
# brauchen Luft. Ueber die Umgebung aenderbar, ohne den Code anzufassen.
JE_DURCHGANG = int(os.environ.get("KI4KI_ZUSAMMENFASSUNG_STUECK") or 110000)

# Wo die fertigen Zusammenfassungen liegen. Eine Datei je Dokument, damit
# ein beschaedigter Eintrag nicht alle anderen mitnimmt.
# NEBEN DAS MODUL, nicht ins Heimatverzeichnis: Im Container gibt es fuer
# die Kennung 1001 keines, "~" loest dort nicht auf das Heimatverzeichnis
# des Entwicklers auf. Der
# Pfad zeigte ins Nirgendwo, das Anlegen scheiterte, und weil merken()
# jeden Fehler still schluckt, fiel es nicht auf - der zweite Aufruf
# rechnete acht Minuten lang alles neu.
# Dieselbe Falle ist bekannt; deshalb setzt die Compose auch
# KI4KI_GEDAECHTNIS=/app/.geprueft.json ausdruecklich.
SPEICHER = os.environ.get("KI4KI_ZUSAMMENFASSUNGEN") or \
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 ".zusammenfassungen")


class ZeitAus(Exception):
    """Die Frist der Frage erlaubt keinen weiteren Modellaufruf (Spec 1.3).

    frage_modell darf sie werfen - dieses Modul kennt keine Uhr. Dann wird
    abgebrochen, ehrlich als Teilfassung gemeldet und NIE gemerkt.
    """


def _kennung(titel, text):
    """Kennung aus Titel UND Inhalt.

    Der Inhalt gehoert hinein: Wird ein Dokument neu eingelesen - etwa nach
    einem Bilddurchlauf -, aendert sich der Text, und die alte
    Zusammenfassung waere falsch. Ueber die Kennung faellt sie von selbst
    weg, statt still weiterbenutzt zu werden.
    """
    h = hashlib.sha1()
    h.update((titel or "").encode("utf-8", "replace"))
    h.update(b"\x00")
    h.update((text or "").encode("utf-8", "replace"))
    sauber = re.sub(r"[^A-Za-z0-9_.-]+", "-", titel or "unbenannt")[:60]
    return "%s.%s.json" % (sauber, h.hexdigest()[:16])


def gemerkt(titel, text):
    """Die fertige Zusammenfassung, falls sie schon einmal erzeugt wurde."""
    p = os.path.join(SPEICHER, _kennung(titel, text))
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def brauchbar(ergebnis):
    t = (ergebnis or {}).get("text") or ""
    if len(t) < 1200:
        return False
    if re.search(r"nicht lesbar|unlesbar", t, re.I) and len(t) < 2500:
        return False
    return True


def merken(titel, text, ergebnis):
    """Die Zusammenfassung ablegen. Fehler hier duerfen nichts kosten."""
    if not brauchbar(ergebnis):
        return False
    try:
        os.makedirs(SPEICHER, exist_ok=True)
        p = os.path.join(SPEICHER, _kennung(titel, text))
        # Erst daneben schreiben, dann umbenennen: Ein Abbruch mitten im
        # Schreiben hinterlaesst sonst eine halbe Datei, die beim naechsten
        # Mal als gueltig gelesen wird.
        vor = p + ".teil"
        with open(vor, "w", encoding="utf-8") as f:
            json.dump(ergebnis, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(vor, p)
        return True
    except Exception:
        return False


def stuecke(text, je=None):
    """Den Text in Stuecke teilen, die einzeln hineinpassen.

    Getrennt wird an Absatzgrenzen, nicht mitten im Satz: Ein Stueck, das
    mit einem halben Satz beginnt, liefert eine Zusammenfassung, die mit
    einem halben Gedanken beginnt.
    """
    je = je or JE_DURCHGANG
    text = text or ""
    if len(text) <= je:
        return [text] if text else []
    raus, rest = [], text
    while len(rest) > je:
        schnitt = rest.rfind("\n\n", int(je * 0.6), je)
        if schnitt < 0:
            schnitt = rest.rfind("\n", int(je * 0.6), je)
        if schnitt < 0:
            schnitt = je
        raus.append(rest[:schnitt])
        rest = rest[schnitt:].lstrip("\n")
    if rest:
        raus.append(rest)
    return raus


def teil_auftrag(stueck, titel, nr, gesamt):
    """Auftrag fuer EIN Stueck. Bewusst sachlich, nicht schon verdichtet."""
    return (
        "Das folgende ist Teil %d von %d des Dokuments „%s“.\n\n"
        "Fasse NUR diesen Teil zusammen, auf Deutsch:\n"
        "1. Welche Themen und Ergebnisse kommen darin vor?\n"
        "2. Nenne Zahlen, Verfahren und Bezeichnungen, die im Text stehen.\n"
        "3. Erfinde nichts und ergaenze kein Allgemeinwissen.\n"
        "4. Schreibe sachlich und knapp - dieser Text wird spaeter mit den "
        "uebrigen Teilen zu einer Gesamtzusammenfassung verbunden.\n"
        "5. Wirkt der Teil unlesbar oder abgeschnitten, sage das in einem "
        "Satz.\n\n%s" % (nr, gesamt, titel, stueck))


AUFTRAG_REGEL = (
    "Stuetze dich AUSSCHLIESSLICH auf das Dokument und erfinde keine "
    "Inhalte. Du DARFST den vorhandenen Inhalt aber frei aufbereiten, "
    "gliedern und in die gewuenschte Form bringen (z.B. Praesentations-"
    "Gliederung mit Folientiteln und Stichpunkten je Folie, Handout, "
    "Tabelle, Lernkarten). Antworte auf Deutsch.")


def auftrag_direkt(text, titel, auftrag):
    """Ein Dokument, das in einen Durchgang passt, mit der Aufgabe des
    Nutzers bearbeiten."""
    return ("%s\n\nAUFGABE: %s\n\nDOKUMENT „%s“:\n%s"
            % (AUFTRAG_REGEL, auftrag, titel, text))


def gesamt_auftrag(teile, titel, auftrag=None):
    """Aus den Teilzusammenfassungen die endgueltige bauen - oder, wenn
    eine AUFGABE gestellt ist, diese aus ALLEN Teilen erfuellen."""
    zusammen = "\n\n".join("--- Teil %d ---\n%s" % (i, t)
                           for i, t in enumerate(teile, 1))
    fehlen = [i for i, t in enumerate(teile, 1) if str(t).startswith("[Teil ")]
    if fehlen:
        menge = "der"
        stand = ("Teil %s fehlt - nicht gelesen. Sag am Ende genau, welche Teile "
                 "fehlen; ergaenze nichts dazu." % ", ".join(str(i) for i in fehlen))
        # Sonst erklaert das Modell fehlende Teile mit dem Formelhinweis aus Regel 5.
        ausnahme = (" Ein Teil mit der Marke '[Teil …]' ist keine unlesbare Stelle, "
                    "sondern fehlt; ihn erklaert dieser Hinweis nicht.")
    else:
        menge = "ALLER"
        stand = "es wurde vollstaendig gelesen."
        ausnahme = ""
    if auftrag:
        return (
            "Unten stehen Zusammenfassungen %s %d Teile des Dokuments "
            "„%s“ - %s %s\n\n"
            "AUFGABE: %s\n\n%s" % (menge, len(teile), titel, stand, AUFTRAG_REGEL,
                                    auftrag, zusammen))
    return (
        "Unten stehen die Zusammenfassungen %s %d Teile des Dokuments "
        "„%s“ - %s Verbinde sie zu EINER "
        "strukturierten Zusammenfassung auf Deutsch:\n\n"
        "1. Ein Satz: worum es geht und was das zentrale Ergebnis ist.\n"
        "2. Dann 4-6 Abschnitte mit Zwischenueberschrift (z.B. Fragestellung, "
        "Methodik, Ergebnisse, Empfehlungen), je 2-4 Stichpunkte, in der "
        "Reihenfolge des Dokuments.\n"
        "3. Zum Schluss eine kleine Tabelle 'Wichtige Kennzahlen' (Groesse | "
        "Wert | Einheit), nur mit Werten, die in den Teilen stehen.\n"
        "4. Nenne nur, was in den Teilen steht. Erfinde nichts. Wiederhole "
        "dich nicht.\n"
        "5. Melden Teile unlesbare Stellen, schreibe am Ende genau: "
        "'Hinweis: Einige Formel- oder Tabellenseiten ließen sich nicht als "
        "Text lesen und fehlen in der Zusammenfassung.' - sonst nichts dazu.%s\n\n%s"
        % (menge, len(teile), titel, stand, ausnahme, zusammen))


def _anzeige(titel):
    """Lesbarer Titel fuer die Statuszeile."""
    try:
        import assistent
        return assistent._titel_saubern(str(titel or ""))
    except Exception:
        return str(titel or "")


def zusammenfassen(volltext, titel, frage_modell, melden=None, auftrag=None):
    """Ein Dokument vollstaendig zusammenfassen - ueber so viele Durchgaenge
    wie noetig.

    frage_modell(auftrag) -> Text. Wird von aussen gereicht, damit dieses
    Modul nichts ueber Ollama, Zeitgrenzen oder den Proxy wissen muss.
    melden(text) darf None sein; sonst wird der Fortschritt gemeldet -
    wer eine halbe Stunde wartet, will wissen, dass etwas passiert.

    Liefert ein dict: text, teile, zeichen, vollstaendig.
    """
    volltext = volltext or ""
    # Der Speicher kennt nur ZUSAMMENFASSUNGEN. Eine Praesentations-
    # Gliederung ist etwas anderes - die wird immer frisch gebaut.
    alt = None if auftrag else gemerkt(titel, volltext)
    if alt:
        return dict(alt, aus_dem_speicher=True)

    st = stuecke(volltext)
    if not st:
        return {"text": "", "teile": 0, "zeichen": 0, "vollstaendig": False,
                "aus_dem_speicher": False}

    if len(st) == 1:
        if melden:
            melden("Lese *%s* (%s Zeichen) …" % (_anzeige(titel), fusszeile.zahl(len(volltext))))
        try:
            text = frage_modell(auftrag_direkt(st[0], titel, auftrag) if auftrag
                                else teil_auftrag(st[0], titel, 1, 1))
        except ZeitAus:
            return {"text": "", "teile": 1, "zeichen": 0, "vollstaendig": False,
                    "fehlende_teile": 1, "zeit_aus": True, "aus_dem_speicher": False}
        ergebnis = {"text": text or "", "teile": 1, "zeichen": len(volltext),
                    "vollstaendig": bool(text)}
        if text and not auftrag:
            merken(titel, volltext, ergebnis)
        return dict(ergebnis, aus_dem_speicher=False)

    teile = []
    zeit_aus = False
    for i, s in enumerate(st, 1):
        if zeit_aus:
            teile.append("[Teil %d nicht gelesen – Zeitgrenze erreicht.]" % i)
            continue
        if melden:
            melden("Lese *%s*, Teil %d von %d (%s Zeichen) …"
                   % (_anzeige(titel), i, len(st), fusszeile.zahl(len(s))))
        try:
            t = frage_modell(teil_auftrag(s, titel, i, len(st)))
        except ollamaruf.ModellFehler:
            t = ""
        except ZeitAus:
            zeit_aus = True
            teile.append("[Teil %d nicht gelesen – Zeitgrenze erreicht.]" % i)
            continue
        if not t:
            # Ein ausgefallener Teil macht die Zusammenfassung
            # unvollstaendig. Das wird gesagt, nicht verschwiegen - sonst
            # ist es wieder eine Zusammenfassung, die mehr verspricht als
            # sie gelesen hat.
            teile.append("[Teil %d konnte nicht gelesen werden.]" % i)
        else:
            teile.append(t)

    fehlend = sum(1 for t in teile if t.startswith("[Teil "))
    if fehlend == len(st):
        return {"text": "", "teile": len(st), "zeichen": 0,
                "vollstaendig": False, "fehlende_teile": fehlend,
                "zeit_aus": zeit_aus, "aus_dem_speicher": False}
    gelesen = sum(len(s) for s, t in zip(st, teile) if not t.startswith("[Teil "))

    def _teilfassung():
        # Keine Zeit mehr zum Verbinden: die gelesenen Teile, unverbunden und
        # als Teilfassung gekennzeichnet - sofort zurueck, nie merken (K5).
        gelesene = [t for t in teile if not t.startswith("[Teil ")]
        return {"text": ("[Nur Teilzusammenfassungen – für die Gesamtzusammenfassung "
                         "war die Zeitgrenze erreicht.]\n\n" + "\n\n".join(gelesene)),
                "teile": len(st), "zeichen": gelesen, "vollstaendig": False,
                "fehlende_teile": fehlend, "zeit_aus": True, "aus_dem_speicher": False}
    if zeit_aus:
        return _teilfassung()      # die Frist ist um - kein Verbinde-Aufruf mehr
    if melden:
        # Erst hier: Die Zeile zaehlt nur gelesene Teile und kommt nur, wenn der Aufruf folgt.
        n = len(st) - fehlend
        melden(("Erstelle das Ergebnis aus %d gelesenen %s …" if auftrag
                else "Verbinde %d %s zur Gesamtzusammenfassung …")
               % (n, "Teil" if n == 1 else ("Teilen" if auftrag else "Teile")))
    try:
        text = frage_modell(gesamt_auftrag(teile, titel, auftrag))
    except ZeitAus:
        return _teilfassung()
    ergebnis = {"text": text or "", "teile": len(st),
                "zeichen": gelesen if fehlend else len(volltext),
                "vollstaendig": bool(text) and fehlend == 0,
                "fehlende_teile": fehlend}
    if text and fehlend == 0 and not auftrag and not zeit_aus:
        merken(titel, volltext, ergebnis)
    return dict(ergebnis, zeit_aus=zeit_aus, aus_dem_speicher=False)
