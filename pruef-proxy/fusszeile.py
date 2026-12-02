#!/usr/bin/env python3
"""Die Fusszeile unter einer Antwort - eine ruhige Zeile.

  Hinter jeder nicht bestaetigten Angabe steht im Text EIN Vermerk:
  "(Name, S. n – nicht bestätigt)". Die Pruefung unterscheidet weiter (nicht belegt,
  Seite nicht bestaetigt, zu kurz, Sammelbeleg, ohne Seiten, Frist, Zitat
  nicht woertlich) - nur der sichtbare Text ist derselbe (VERMERKE).
"""
import re


ALLGEMEIN_KOPF = "Allgemeinwissen – nicht aus den Unterlagen"
ALLGEMEIN_KOPF_FX67 = "Allgemeines Fachwissen – nicht aus den Unterlagen"
ALLGEMEIN_KOPF_ALT = "Allgemeines Fachwissen – nicht aus dem Bestand belegt"
# Alle Koepfe, die ein Leser (Rueckbau, Pruefprotokoll) erkennen muss.
ALLGEMEIN_KOEPFE = (ALLGEMEIN_KOPF, ALLGEMEIN_KOPF_FX67, ALLGEMEIN_KOPF_ALT)

NICHTS_GEFUNDEN = "In den Unterlagen nichts Passendes gefunden"
NICHTS_GEFUNDEN_ALT = "Im Bestand nichts Passendes gefunden"
NICHTS_GEFUNDEN_MUSTER = "(?:%s|%s)" % (re.escape(NICHTS_GEFUNDEN), re.escape(NICHTS_GEFUNDEN_ALT))
_BELEGZEILE_EINE = "Eine Angabe wurde im Dokument nicht gefunden – bitte dort selbst nachsehen."
_BELEGZEILE_REST = "%d Angaben wurden im Dokument nicht gefunden – bitte dort selbst nachsehen."
BELEGZEILE_ALLE = "Alle Angaben stammen aus den Unterlagen und sind dort nachgeprüft."
_BELEGZEILE_ALT = "%d von %d Angaben in den Quellen bestätigt"
_BELEGZEILE = _BELEGZEILE_ALT
BELEGZEILE_MUSTER = "(?:%s)" % "|".join(re.escape(z).replace("%d", r"\d+") for z in (
    _BELEGZEILE_ALT, _BELEGZEILE_EINE, _BELEGZEILE_REST, BELEGZEILE_ALLE))

# Pruefergebnis einer Belegklammer -> sichtbarer Vermerk (mit Strich davor).
#   nein       - Aussage steht so nicht auf der Seite
#   offen      - Teildeckung, keine Seite bestaetigt den Wortlaut
#   kalt       - wegen der Frist nicht gelesen
#   kurz       - zu kurz fuer ein Urteil
#   sammel     - eine Klammer unter einer ganzen Liste
#   unpruefbar - Dokument ohne Seiten (Tabelle, Textdatei)
#   zitat      - woertliches Zitat steht nicht auf der Seite
# Sichtbar ist fuer alle dasselbe; die Tests setzen je Art ein eigenes Wort,
# um zu pruefen, WELCHES Urteil eine Klammer bekam.
VERMERK_ARTEN = ("nein", "offen", "kalt", "kurz", "sammel", "unpruefbar", "zitat")
VERMERK_WORT = "nicht im Dokument gefunden"
VERMERK_WORT_ALT = "nicht bestätigt"
VERMERK_STRICH = "– " + VERMERK_WORT
VERMERK_OHNE_BELEG = "(%s)" % VERMERK_WORT
VERMERK_KLAMMER = (r"\(\s*\[?([^\[\](),\n]{1,90}?(?:\s\(\d{1,2}\))?),\s*S\.?\s*(\d{1,4})(?:\]\(/stelle\?[^)\s]*\))?"
                   r"\s*–\s*(?:%s|%s)\s*\)" % (re.escape(VERMERK_WORT), re.escape(VERMERK_WORT_ALT)))
VERMERKE = {a: VERMERK_STRICH for a in VERMERK_ARTEN}


def vermerk(name, seite, art, link=None):
    """'(Name, S. n – nicht im Dokument gefunden)'; ohne Namen '(S. n – ...)'."""
    beleg = "%sS. %d" % (("%s, " % name) if name else "", int(seite))
    if link:
        beleg = "[%s](%s)" % (beleg, link)
    return "(%s %s)" % (beleg, VERMERKE.get(art, VERMERK_STRICH))


def belegzaehlung(bestaetigt, zitat_nicht_gefunden=0, nicht_belegt=0, seite_offen=0, ungeprueft=0):
    """(geprueft, gesamt) fuer die Belegzeile.
    """
    geprueft = max(0, int(bestaetigt) - int(zitat_nicht_gefunden))
    gesamt = int(bestaetigt) + int(nicht_belegt) + int(seite_offen) + int(ungeprueft)
    return geprueft, max(gesamt, geprueft)


def belegzeile(geprueft, gesamt, ungeprueft=0, fehlanzeige=False):
    nicht = max(0, int(gesamt) - int(geprueft) - int(ungeprueft))
    if nicht:
        return _BELEGZEILE_EINE if nicht == 1 else _BELEGZEILE_REST % nicht
    return BELEGZEILE_ALLE if geprueft and not ungeprueft and not fehlanzeige else ""


# Die Anlage antwortet dort nicht mehr aus Lehrbuchwissen (zwei von sechs Fachfehlern der Blindpruefung kamen
# daher), sondern sagt, wo es Allgemeinwissen gibt. Kein Modellaufruf (R7).
ABFRAGE_OHNE_TREFFER = ("Zu dieser Frage steht nichts in den Unterlagen dieses Arbeitsbereichs. Hier antwortet KI4KI "
                        "nur aus den Unterlagen (Modus „Abfrage“).")
FACHWISSEN_BEREICH = ("Allgemeine Fragen ohne Unterlagen beantwortet der Arbeitsbereich „Allgemeinwissen“ "
                      "(Modus „Chat“).")
FACHWISSEN_FEHLT = "Für allgemeine Fragen ohne Unterlagen ist ein Arbeitsbereich im Modus „Chat“ nötig."


def abfrage_hinweis(fachwissen_da):
    """Der Hinweis - der letzte Satz je nachdem, ob es den Arbeitsbereich Fachwissen (Modus Chat) gibt."""
    return "%s %s" % (ABFRAGE_OHNE_TREFFER, FACHWISSEN_BEREICH if fachwissen_da else FACHWISSEN_FEHLT)

DECKBLATT_VERMERK = " – laut Deckblatt Teil %s"
DECKBLATT_MUSTER = re.compile(re.escape(DECKBLATT_VERMERK).replace("%s", r"\d{1,2}(?!\d)"))
# Dasselbe mit der Teilnummer als Gruppe - fuer eine Frage, in die der Leser den Vermerk kopiert hat.
DECKBLATT_TEIL = re.compile(re.escape(DECKBLATT_VERMERK).replace("%s", r"(\d{1,2})(?!\d)"))


def ohne_deckblatt_vermerk(text):
    """Der Text ohne den Vermerk - fuer alles, was Namen wieder zuordnet oder zaehlt."""
    return DECKBLATT_MUSTER.sub("", text or "") if text else text


def zahl(n):
    """Ganze Zahl mit Tausenderpunkt: 120000 -> '120.000'."""
    return "{:,}".format(int(n)).replace(",", ".")



def umfang(seiten, dokumente):
    """'3 Seiten aus 2 Dokumenten' / '1 Seite aus 1 Dokument'; '' ohne Seiten."""
    if not seiten:
        return ""
    return "%d Seite%s aus %d Dokument%s" % (
        seiten, "" if seiten == 1 else "n", dokumente, "" if dokumente == 1 else "en")


def grenze_zeile(art, seiten, dokumente, werkzeuge=6):
    """Fusszeile fuer art 'zeit' | 'deckel' (Antwort kam) oder 'aus' (keine).

    Bei 'aus' leer: Kopf und Liste der Fundstellenliste sagen es schon.
    """
    if art == "aus":
        return ""
    grund = ("Zeitgrenze erreicht" if art == "zeit"
             else "Suchgrenze nach %d Schritten erreicht" % werkzeuge)
    u = umfang(seiten, dokumente)
    return grund + (" · %s gelesen" % u if u else "")


HOECHSTENS_FUNDSTELLEN = 12


def fundstellenliste(gruppen, frist_s, gespeichert=False, leer=False):
    """Die Antwort OHNE Modell, wenn die Zeit nicht mehr reichte.
    """
    weiterfrage = ("Die Zusammenfassung ist gespeichert. Stell die Frage noch einmal, dann geht es schnell."
                   if gespeichert else
                   "Schneller geht es mit einer engeren Frage: Nenn ein Dokument oder einen Fachbegriff.")
    if not any(s for _, s, _ in gruppen) and not any(v for _, _, v in gruppen):
        return ("**Keine Antwort** – die Zeitgrenze von %d s war "
                "erreicht, bevor Seiten gelesen waren. %s" % (frist_s, weiterfrage))
    zeilen, gezeigt, rest = [], 0, 0
    for titel, seiten, vermerk in gruppen:
        teile = []
        for s, link in seiten:
            if gezeigt >= HOECHSTENS_FUNDSTELLEN:
                rest += 1
                continue
            teile.append(("[S. %d](%s)" % (s, link)) if link else ("S. %d" % s))
            gezeigt += 1
        if not teile and not vermerk:
            continue
        zeile = "- **%s**" % titel
        if teile:
            zeile += ": " + ", ".join(teile)
        if vermerk:
            zeile += " – " + vermerk
        zeilen.append(zeile)
    if rest:
        zeilen.append("- … und %d weitere Seite%s" % (rest, "" if rest == 1 else "n"))
    klick = "Ein Klick öffnet die Seite im Original. " if any(
        link for _, seiten, _ in gruppen for _, link in seiten) else ""
    if leer:
        return ("**Keine ausformulierte Antwort** – das Sprachmodell hat nicht geantwortet. "
                "Bis dahin gelesen:\n\n%s\n\n%sStell die Frage bitte noch einmal."
                % ("\n".join(zeilen), klick))
    return ("**Keine ausformulierte Antwort** – die Zeitgrenze von %d s war erreicht. "
            "Bis dahin gelesen:\n\n%s\n\n"
            "%s%s" % (frist_s, "\n".join(zeilen), klick, weiterfrage))
