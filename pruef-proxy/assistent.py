#!/usr/bin/env python3
"""Macht aus der Suchmaschine einen Assistenten.

Ausgangslage: AnythingLLM sucht im Modus "query" mit dem ROHEN Fragetext
(nur die Slash-Befehl-Auswertung, keine Umschreibung des Verlaufs).
Der Gespraechsverlauf geht zwar ans Modell, aber erst NACHDEM gesucht
wurde. Jede Frage, die ihren Gegenstand nicht selbst benennt, findet
deshalb nichts.

Beispiel: "Kannst du mir eine Zusammenfassung machen?" fand nichts, weil
das Wort "Zusammenfassung" in keinem Dokument steht - die Suche fand nichts
Passendes und das Modell lehnte korrekt ab. Kein Fehler, sondern eine Grenze
des Modus. Genau solche Faelle reichert dieses Modul an.

Dieses Modul sitzt VOR der Weiterleitung an AnythingLLM und ordnet jede
Frage ein. Fuenf Faelle:

  bestand        "Welche Dokumente habt ihr?"    -> selbst beantworten
  folgefrage     "Fasse das zusammen"            -> Gegenstand ergaenzen
  zusammenfassung "Worum geht es in DVS 2213-1?" -> Volltext heranziehen
  vergleich      "Unterschied zwischen A und B?" -> beide Seiten suchen
  normal         alles andere                     -> unveraendert weiter

GRUNDREGEL: Im Zweifel nichts tun. Eine falsch angereicherte Frage sucht
am Thema vorbei und ist schlimmer als eine gar nicht angereicherte. Jede
Erkennung hier ist deshalb absichtlich streng - lieber ein Fall zu wenig
als einer zu viel.

Das Modul ist bewusst ohne Abhaengigkeit zum Proxy geschrieben, damit es
sich einzeln pruefen laesst, ohne den laufenden Dienst anzufassen:
"""
import json
import ollamaruf
import os
import re
import threading
import time

# Wie viele Gespraechsschritte je Unterhaltung behalten werden. Mehr
# braucht es nicht: Anreichern stuetzt sich auf die letzte inhaltliche
# Frage, nicht auf den ganzen Verlauf.
SCHRITTE = 24

# Nach dieser Zeit ohne Frage gilt eine Unterhaltung als beendet. Wer nach
# einer Stunde "und dazu?" schreibt, meint fast nie das Thema von vorhin.
VERGESSEN = 3600

# Laenger als das ist keine Folgefrage mehr, sondern eine eigene Frage.
KURZ = 90


# ---------------------------------------------------------------- Verlauf

# Wo das Faden-Gedaechtnis liegt. Im Container per Umgebungsvariable ins
# Daten-Volume - sonst ist es beim naechsten Neubau weg.
GEDAECHTNIS_DATEI = (os.environ.get("KI4KI_FADEN_GEDAECHTNIS")
                     or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     ".faden-gedaechtnis.json"))
# Mehr Faeden als das werden nicht aufgehoben - die aeltesten fallen weg.
HOECHSTENS_FAEDEN = 5000
# So viel von der letzten Antwort bleibt (ihr ENDE) - letzte_antwort.
LETZTE_ANTWORT_ZEICHEN = 8000


# ---- Verlauf: EINE Stelle, die kuerzt -------------------------------------
VERLAUF_KOPF = 1200
VERLAUF_SCHLUSS = 500
_TABELLE_AB = 8            # ab so vielen Datenzeilen wird eine Tabelle zur Kurzfassung
_TRENNZEILE = re.compile(r"^\s*\|[\s:|-]*\|\s*$")


def _zellen(zeile):
    return [c.strip() for c in zeile.strip().strip("|").split("|")]


def _ist_bestandsliste(kopfzeile):
    """Katalog-/Bestandsliste: Kopf mit "Titel" und Kennung/Jahr/Art/Datei/Verfasser."""
    kopf = {re.sub(r"[*_`\s]", "", c).lower() for c in _zellen(kopfzeile)}
    return "titel" in kopf and bool(kopf & {"kennung", "jahr", "art", "datei", "verfasser"})


def _tabellen_kurz(text):
    """Grosse Bestandslisten durch eine Kurzfassung ersetzen.

    Aus 80 Zeilen wird "[Tabelle mit 80 Zeilen gekürzt – Jahre: 2011 (27),
    ...; nicht abschreiben ...]". Kleine und andere Tabellen (Messwerte)
    bleiben: auf sie bezieht sich eine Folgefrage, bestand liefert sie nicht.
    """
    zeilen = text.split("\n")
    aus, i = [], 0
    while i < len(zeilen):
        if not zeilen[i].lstrip().startswith("|"):
            aus.append(zeilen[i])
            i += 1
            continue
        j = i
        while j < len(zeilen) and zeilen[j].lstrip().startswith("|"):
            j += 1
        block = zeilen[i:j]
        daten = [z for z in block[1:] if not _TRENNZEILE.match(z)]
        if len(daten) < _TABELLE_AB or not _ist_bestandsliste(block[0]):
            aus.extend(block)
        else:
            kopf = [c.lower() for c in _zellen(block[0])]
            jahre = {}
            if "jahr" in kopf:
                sp = kopf.index("jahr")
                for z in daten:
                    zz = _zellen(z)
                    if sp < len(zz) and re.fullmatch(r"(?:19|20)\d\d", zz[sp]):
                        jahre[zz[sp]] = jahre.get(zz[sp], 0) + 1
            zusatz = (" – Jahre: " + ", ".join("%s (%d)" % (k, jahre[k]) for k in sorted(jahre))
                      if jahre else "")
            aus.append("[Tabelle mit %d Zeilen gekürzt%s; nicht abschreiben – für die Liste "
                       "bestand neu aufrufen.]" % (len(daten), zusatz))
        i = j
    return "\n".join(aus)


def _schnitt_vorn(text, grenze):
    """Wo der Kopf endet: am letzten Zeilenende vor der Grenze, sonst am Satzende."""
    i = text.rfind("\n", 0, grenze)
    if i >= grenze // 2:
        return i
    satz = [m.end() for m in re.finditer(r"[.!?](?=\s)", text[:grenze])]
    if satz and satz[-1] >= grenze // 2:
        return satz[-1]
    i = text.rfind(" ", 0, grenze)
    return i if i > 0 else grenze


def _schnitt_hinten(text, ab, vorn=0):
    """Wo der Schluss beginnt: am naechsten Zeilenanfang hinter `ab`.

    Sonst der vorige Zeilenanfang, wenn er deutlich hinter dem Kopf-Ende `vorn`
    liegt; nur ganz ohne Zeilenende am Satzende.
    """
    rest = len(text) - ab
    i = text.find("\n", ab)
    if 0 <= i <= ab + rest // 2:
        return i + 1
    j = text.rfind("\n", 0, ab)
    if j >= 0 and j + 1 > vorn + 100:
        return j + 1
    if i >= 0:
        return i + 1
    m = re.search(r"[.!?]\s+", text[ab:])
    if m and m.end() <= rest // 2:
        return ab + m.end()
    i = text.find(" ", ab)
    return i + 1 if 0 <= i else ab


_GEKUERZT = re.compile(r"\n\[… \d+ Zeichen gekürzt …\]\n")


def verlauf_kuerzen(text, kopf=VERLAUF_KOPF, schluss=VERLAUF_SCHLUSS):
    """Kopf + "[… N Zeichen gekürzt …]" + Schluss - nie mitten in einer Zeile.

    Der Schluss bleibt, weil dort das Angebot steht, auf das ein "ja" antwortet.
    Kurzes bleibt unveraendert; zweimal angewandt aendert sich nichts.
    """
    text = text or ""
    if len(text) <= kopf + schluss + 100 or _GEKUERZT.search(text):
        return text
    a = _schnitt_vorn(text, kopf)
    b = _schnitt_hinten(text, len(text) - schluss, a)
    if b <= a:
        return text
    return "%s\n[… %d Zeichen gekürzt …]\n%s" % (text[:a].rstrip(), b - a, text[b:].lstrip("\n"))


def verlauf_fassung(text):
    """So steht eine Antwort im Verlauf: ohne Pruef-Auszeichnung, grosse
    Tabellen als Kurzfassung, gekuerzt am Zeilenende. EINE Stelle fuer merken,
    verlauf_kurz und gespraech.nachrichten."""
    if not text:
        return ""
    text = str(text)
    try:
        import fadenfrage            # spaet: fadenfrage importiert assistent
        text = fadenfrage.ohne_pruefauszeichnung(text)
    except Exception:
        pass
    return verlauf_kuerzen(_tabellen_kurz(text))


# ---- Keine Kopie der vorigen Antwort ---------------------------------------
KOPIE_TEXT = ("Dazu habe ich nichts Neues gefunden. Meinst du einen bestimmten Punkt aus meiner "
              "vorigen Antwort, ein anderes Dokument oder eine neue Liste?")
# Nur "wiederhole/n/st/t" als Wort oder "nochmal" mit einem Verb des Sagens -
# nicht "Wiederholbarkeit" oder "noch einmal nachsehen".
_WIEDERHOL_WORT = re.compile(r"\bwiederhol(?:e|en|st|t)\b", re.I)
_NOCHMAL = re.compile(r"\b(?:nochmal|noch\s+(?:ein)?mal)\b", re.I)
_NOCHMAL_NACHSEHEN = re.compile(r"\b(?:nochmal|noch\s+(?:ein)?mal)\s+nach(?:sehen|schauen|pr(?:ü|ue)fen|suchen)\b", re.I)
_SAGEN = re.compile(r"\b(?:sag(?:e|en|st)?|zeig(?:e|en|st)?|schreib(?:e|en|st)?|gib(?:st)?|geben|nenn(?:e|en|st)?|"
                    r"erkl(?:ä|ae)r(?:e|en|st)?|antwort(?:e|en|est)|wiederhol(?:e|en|st)?)\b", re.I)


def will_wiederholung(frage):
    """Bittet die Eingabe ausdruecklich um eine Wiederholung?"""
    f = frage or ""
    if _WIEDERHOL_WORT.search(f):
        return True
    if _NOCHMAL_NACHSEHEN.search(f):
        return False
    return bool(_NOCHMAL.search(f) and _SAGEN.search(f))


# Anhaenge der Anlage (abgeschnitten, Allgemeinwissen, Katalog, Kurzantwort) - kein Modelltext.
# Die Fusszeilen ohne Symbol (Allgemeinwissen, Katalog, Kurzantwort) zaehlen genauso.
_ANLAGE_ANHANG = re.compile(r"\n\n---\n\*(?:⚠|🧠|📇|Allgemeinwissen\b|Aus dem Katalog zusammengestellt\b"
                            r"|Kurzantwort von )")
_FUSS_AM_ENDE = re.compile(r"(?:\n\n\*[^\n]*\*[ \t]*)+\s*$")


def _kopie_fassung(text):
    """Volltext fuer den Kopie-Vergleich: ohne Pruef-Auszeichnung, ohne
    Anhaenge und Fuss der Anlage, Leerraum zusammengezogen, klein."""
    t = str(text or "")
    try:
        import fadenfrage            # spaet: fadenfrage importiert assistent
        t = fadenfrage.ohne_pruefauszeichnung(t)
    except Exception:
        pass
    t = _FUSS_AM_ENDE.sub("", _ANLAGE_ANHANG.split(t)[0])
    return re.sub(r"\s+", " ", t).strip().lower()


def ist_kopie(neu, vorige):
    """Ist `neu` im Kern die vorige Antwort? Wortfolgen zu 90 % gleich UND
    etwa gleich lang (neu/vorige 0,85 bis 1,18). Kurze Antworten ("Ja.")
    zaehlen nie als Kopie. `vorige` sollte der Volltext sein, nicht die
    Verlaufsfassung (dort gleichen sich verschiedene gekuerzte Tabellen)."""
    import difflib
    a, b = _kopie_fassung(neu), _kopie_fassung(vorige)
    if len(a) < 80 or len(b) < 80:
        return False
    if not 0.85 <= len(a) / float(len(b)) <= 1.18:
        return False
    return difflib.SequenceMatcher(None, a.split(), b.split(), autojunk=False).ratio() >= 0.9


# ---- "ja" auf ein Angebot -------------------------------------------------
_ANGEBOT = (
    re.compile(r"(?:^|(?<=[.!?]\s))(Soll(?:te)? ich\b[^?\n]{3,200}\?)", re.I),
    re.compile(r"(?:^|(?<=[.!?]\s))((?:Möchtest|Moechtest|Willst) du\b[^?\n]{3,200}\?)", re.I),
    re.compile(r"(?:^|(?<=[.!?]\s))(Wenn du\b[^.!?\n]{3,200}?\b(?:brauchst|möchtest|moechtest|willst|"
               r"wünschst|wuenschst)\b[^.!?\n]{0,20}?,\s*kann ich\b[^.!?\n]{3,200}[.!?])", re.I),
)
# "ok", "okay" und "klar" allein quittieren nur; "Ja, klar" ist Zustimmung.
_ZUSTIMMUNG = re.compile(r"^\s*(?:ja|jo|jep|jap|gerne?|bitte|unbedingt|mach\s+(?:das|mal)|"
                         r"ja\s*,?\s*(?:bitte|gerne?|mach\s+das|klar|unbedingt))\s*[.!]*\s*$", re.I)
_ANGEBOT_RAHMEN = re.compile(
    r"^(?:Soll(?:te)?\s+ich\s+(?:(?:dir|euch|Ihnen)\s+)?|(?:Möchtest|Moechtest|Willst)\s+du\s*(?:,\s*dass\s+ich\s+)?|"
    r"Wenn\s+du\b[^,]*,\s*kann\s+ich\s+(?:(?:dir|euch|Ihnen)\s+)?)", re.I)


def _angebot_kern(satz):
    """'Soll ich dir die Lagerbedingungen genauer aufschlagen?' -> 'Die
    Lagerbedingungen genauer aufschlagen.' - Rahmen und Fragezeichen weg."""
    kern = _ANGEBOT_RAHMEN.sub("", satz.strip(), count=1).strip().rstrip("?.!").strip()
    return (kern[0].upper() + kern[1:] + ".") if kern else satz


def angebot_aus(text):
    """Das Angebot im LETZTEN Absatz einer Antwort - {"satz", "frage"} oder None.

    Nur der letzte Absatz; "frage" ist der KERN des Angebots, also das, was
    ein "ja" darauf bedeutet. Entweder-oder-Fragen ("2014 oder 2016?") und
    Bedingungsfragen ("Willst du X? Dann gilt ...") zaehlen nicht.
    """
    absaetze = [a.strip() for a in re.split(r"\n\s*\n", text or "") if a.strip()]
    if not absaetze:
        return None
    letzter = absaetze[-1].strip("*_ ")
    for muster in _ANGEBOT:
        for m in muster.finditer(letzter):
            satz = m.group(1).strip()
            if " oder " in satz or "Dann " in letzter[m.end():]:
                continue
            return {"satz": satz, "frage": _angebot_kern(satz)}
    return None


def ist_zustimmung(frage):
    """'ja', 'gerne', 'ja, bitte', 'mach das' - eine REINE Zustimmung ohne Zusatz."""
    return bool(_ZUSTIMMUNG.match(frage or ""))


_ZUSAGE_JA = frozenset("ja jo jep jap gern gerne bitte unbedingt los".split())
_ZUSAGE_TUN = frozenset("lies lese lesen les zeig zeige zeigen mach mache machen tu tue fass fasse zusammenfassen "
                        "oeffne oeffnen schau sieh".split())
_ZUSAGE_SONST = frozenset("ok okay gut klar dann doch jetzt mal einfach nun na es das sie ihn dies dir mir uns "
                          "den die inhalt dokument text datei nach rein durch an zusammen ruhig".split())


def ist_zusage(frage):
    """'ja', 'ja dann lies', 'mach', 'ok, zeig', 'bitte', 'gerne, lies es' - stimmt zu oder fordert auf,
    ohne selbst etwas zu nennen. Kein Suchbegriff: der Faden geht mit der vorigen Frage weiter."""
    f = entkleiden(frage or "").lower().replace("ö", "oe")
    if not f or len(f) > 60 or re.search(r"[^a-zäüß\s,.!]", f):
        return False
    woerter = re.findall(r"[a-zäüß]+", f)
    if not woerter or len(woerter) > 8 or not all(w in _ZUSAGE_JA | _ZUSAGE_TUN | _ZUSAGE_SONST for w in woerter):
        return False
    if "zusammen" in woerter and not {"fass", "fasse"} & set(woerter):
        return False
    return bool(set(woerter) & (_ZUSAGE_JA | _ZUSAGE_TUN))


_ZEIGE_SEHEN = frozenset("sehen ansehen anschauen angucken zeig zeige zeigen her".split())
_ZEIGE_SONST = frozenset("ich will möchte moechte würde wuerde gern gerne seite seiten folie folien bild bilder abbildung "
                         "abbildungen foto fotos aufnahme aufnahmen sie die den das mir mal bitte ja jo ok okay gut klar "
                         "dann doch jetzt einfach direkt gleich schon".split())


def ist_zeigezusage(frage):
    """'ja ich will die seite sehen', 'ja, zeig mal', 'zeig her' - nur bei offenem Zeigeangebot gefragt."""
    f = entkleiden(frage or "").lower()
    if not f or len(f) > 60 or re.search(r"[^a-zäöüß\s,.!]", f):
        return False
    woerter = re.findall(r"[a-zäöüß]+", f)
    return bool(woerter) and all(w in _ZEIGE_SEHEN | _ZEIGE_SONST for w in woerter) \
        and bool(set(woerter) & (_ZEIGE_SEHEN | {"ja", "jo", "gern", "gerne", "bitte"}))


_EINSPRUCH_FUELL = r"(?:ähm*|äh+m*|hm+|na|also|und|aber|doch|ja|nun|jetzt|denn|eigentlich|mal|bitte|einfach|endlich|" \
                   r"schon|halt|eben|nochmal|los|hallo)"
_EF = r"(?:\s+%s)*" % _EINSPRUCH_FUELL
_PRONOMEN = r"(?:es|das|sie|ihn|dies|den\s+inhalt|das\s+dokument)"
_TUN_INF = r"(?:zusammenfassen|lesen|durchlesen|nachlesen|zeigen|machen|tun|ausführen|ausfuehren)"
_TUN_PART = r"(?:zusammengefasst|gelesen|gezeigt|gemacht|getan|ausgeführt|ausgefuehrt)"
_EINSPRUCH_OBJEKT = r"(?:%s|(?:die|den|das)\s+(?:präsentation|praesentation|bericht|dokument|datei|unterlagen?|folien?|pdf|" \
                    r"zusammenfassung))" % _PRONOMEN
# Nebensatz der Mahnung: "dass du das zusammenfassen sollst", "dass du es liest", "das durchzulesen".
_EINSPRUCH_NEBENSATZ = (r"(?:(?:dass|das)\s+du(?:\s+%(o)s)?%(m)s\s+(?:%(inf)s\s+(?:sollst|solltest|wolltest)|"
                        r"liest|liesst|zusammenfasst|zeigst|machst)|%(o)s\s+zu\s+%(inf)s)"
                        % {"o": _EINSPRUCH_OBJEKT, "m": _EF, "inf": _TUN_INF})
_EINSPRUCH = re.compile(
    r"(?:%(f)s\s+)*(?:"
    r"du\s+(?:solltest|sollst|wolltest)(?:\s+(?:dir|mir))?%(m)s(?:\s+%(o)s)?%(m)s\s+%(inf)s|"
    r"(?:das|dies)\s+war%(m)s\s+(?:die\s+|der\s+|deine?\s+|meine?\s+)?(?:aufgabe|frage|bitte|auftrag|befehl|wunsch)|"
    r"(?:dein|deine|mein|meine)\s+(?:befehl|auftrag|wunsch|frage|bitte|aufgabe)\s+war%(m)s(?:\s+%(neben)s)?|"
    r"%(neben)s|"
    r"mach(?:\s+(?:es|das))?|"
    r"(?:(?:das|es|dies)\s+hast\s+du|du\s+hast(?:\s+%(p)s)?)%(m)s\s+(?:noch\s+)?nicht%(m)s\s+%(part)s|"
    r"(?:warum|wieso|weshalb)\s+(?:hast|machst|tust|liest|zeigst)\s+du(?:\s+%(p)s)?%(m)s\s+nicht(?:%(m)s\s+%(part)s)?|"
    r"ich\s+(?:hatte|habe|hab)(?:\s+dich)?%(m)s(?:\s+(?:darum|danach))?\s+(?:gebeten|gefragt)|"
    r"(?:fass|fasse|lies|zeig|zeige)(?:\s+%(p)s)?%(m)s\s+endlich(?:\s+zusammen)?|"
    r"(?:fass|fasse)(?:\s+%(p)s)?%(m)s\s+zusammen|"
    r"du\s+(?:hast|hattest)\s+(?:doch|ja)\s+(?:gesagt|angekündigt|angekuendigt|angeboten|versprochen)"
    r"(?:\s+du\s+(?:liest|liesst|fasst|zeigst|machst)(?:\s+%(p)s)?(?:\s+zusammen)?"
    r"|\s+dass\s+du(?:\s+%(p)s)?\s+(?:liest|liesst|lesen\s+wirst|zusammenfasst|zeigst|machst))?|"
    r"wo\s+bleibt(?:\s+denn)?\s+(?:die|das|der)\s+(?:zusammenfassung|ergebnis|antwort)"
    r")%(m)s" % {"f": _EINSPRUCH_FUELL, "m": _EF, "p": _PRONOMEN, "o": _EINSPRUCH_OBJEKT, "inf": _TUN_INF,
                 "part": _TUN_PART, "neben": _EINSPRUCH_NEBENSATZ})


def ist_ausfuehrungs_einspruch(frage):
    # Ein Widerspruch ("falsch", "stimmt nicht", Zahlen) passt nie ganz in die Muster - eigener Filter unnoetig.
    f = entkleiden(frage or "").lower()
    if not f or len(f) > 120:
        return False
    f = re.sub(r"[^\wäöüß]+", " ", f).strip()
    # Getrennt geschrieben: "zusammen fassen", "durch zu lesen" -> "zusammenfassen", "zu durchlesen".
    f = re.sub(r"\b(zusammen|durch|nach)\s+zu\s+(fassen|lesen)\b", r"zu \1\2", f)
    f = re.sub(r"\b(zusammen|durch|nach)\s+(fassen|lesen)\b", r"\1\2", f)
    return bool(_EINSPRUCH.fullmatch(f))


# "mach weiter" nach einem Tag meint nicht mehr die damals ausgefallene Frage.
OFFEN_HOECHSTENS = 24 * 3600


class Verlauf:
    """Merkt sich je Unterhaltung, worum es gerade geht.

    Warum selbst merken und nicht AnythingLLM fragen: Der Proxy sieht
    ohnehin jede Frage und jede Antwort, und eine Abfrage an AnythingLLM
    waere ein zusaetzlicher Umweg mitten in der Antwortzeit. Ausserdem
    braucht es hier nur einen Bruchteil dessen, was dort gespeichert ist.
    """

    def __init__(self, datei=None):
        self._gespraeche = {}
        self._sperre = threading.Lock()
        self._datei = GEDAECHTNIS_DATEI if datei is None else datei
        self._gemeckert = False
        self._laden()

    @staticmethod
    def kennung(pfad, kopfzeilen=None):
        """Was eine Unterhaltung von einer anderen unterscheidet.

        Mit Faden: "bereich|faden" - der Faden ist weltweit eindeutig und
        bleibt es ueber Anmeldungen hinweg. Ohne Faden: "bereich|-|sitzung",
        damit sich zwei Leute im selben Bereich nicht denselben Verlauf
        teilen - sonst bekaeme ein Nutzer den Gegenstand aus der letzten
        Frage eines anderen untergeschoben.
        """
        m = re.match(r"^/api/(?:v1/)?workspace/([^/]+)(?:/thread/([^/]+))?",
                     pfad or "")
        bereich = m.group(1) if m else "?"
        faden = (m.group(2) if m else None) or ""
        if faden.startswith("api:"):
            faden = "_" + faden          # ein Browser-Faden trifft nie eine API-Sitzung
        # sessionId nur im JSON-Weg, in eigenem Namensraum: sonst sperrte oder teilte sie einen Browser-Faden.
        if not faden and kopfzeilen and (pfad or "").startswith("/api/v1/"):
            try:
                sitzung = re.sub(r"[^A-Za-z0-9_.:-]", "_", (kopfzeilen.get("X-KI4KI-Faden") or "").strip())[:80]
            except Exception:
                sitzung = ""
            if sitzung:
                faden = "api:" + sitzung
        if faden:
            return "%s|%s" % (bereich, faden)
        sitzung = ""
        if kopfzeilen:
            roh = (kopfzeilen.get("Authorization")
                   or kopfzeilen.get("Cookie") or "")
            if roh:
                import hashlib
                sitzung = hashlib.sha1(roh.encode()).hexdigest()[:12]
        if (pfad or "").startswith("/api/v1/"):
            sitzung = "api:" + sitzung   # API ohne sessionId teilt nichts mit dem Browser-Standardchat
        return "%s|-|%s" % (bereich, sitzung)

    @staticmethod
    def _dauerhaft(kennung):
        return len((kennung or "").split("|")) == 2

    def _hol(self, kennung):
        """Der Eintrag - oder None, wenn es ihn nicht gibt oder er (ohne
        Faden) verfallen ist."""
        eintrag = self._gespraeche.get(kennung)
        if not eintrag:
            return None
        if not self._dauerhaft(kennung) and \
                time.time() - eintrag.get("zuletzt", 0) > VERGESSEN:
            return None
        return eintrag

    def _neu(self, kennung):
        return self._gespraeche.setdefault(
            kennung, {"schritte": [], "zuletzt": 0})

    # ---- Platte ---------------------------------------------------------

    def _laden(self):
        try:
            with open(self._datei, encoding="utf-8") as fh:
                roh = json.load(fh) or {}
        except Exception:
            return
        if isinstance(roh, dict):
            for k, v in roh.items():
                if self._dauerhaft(k) and isinstance(v, dict) and \
                        isinstance(v.get("schritte"), list):
                    v.setdefault("zuletzt", 0)
                    self._gespraeche[k] = v

    def _sichern(self):
        """Nur die dauerhaften (Faden-)Eintraege - atomar. Mit gehaltener
        Sperre aufrufen."""
        if not self._datei:
            return
        try:
            dauer = {k: v for k, v in self._gespraeche.items()
                     if self._dauerhaft(k)}
            ordner = os.path.dirname(self._datei)
            if ordner:
                os.makedirs(ordner, exist_ok=True)
            tmp = self._datei + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(dauer, fh, ensure_ascii=False)
            os.replace(tmp, self._datei)
        except Exception as e:
            if not self._gemeckert:
                self._gemeckert = True
                import sys
                print("[Gedaechtnis] nicht speicherbar (%s): %s"
                      % (self._datei, str(e)[:120]), file=sys.stderr,
                      flush=True)

    # ---- Schreiben ------------------------------------------------------

    def merken(self, kennung, frage, art, quellen=None, antwort=None, pruefungsschritt=False, offen=False):
        """offen=True: die Antwort ist ausgefallen - "mach weiter" stellt die Frage neu."""
        with self._sperre:
            eintrag = self._neu(kennung)
            schritt = {
                "frage": frage,
                "art": art,
                "quellen": [q.get("title") or "" for q in (quellen or [])][:9],
                "antwort": verlauf_fassung(antwort),
                "wann": time.time(),
            }
            if offen:
                schritt["notiz"] = "offen"
            eintrag["schritte"].append(schritt)
            eintrag["schritte"] = eintrag["schritte"][-SCHRITTE:]
            # Ein Angebot gilt nur fuer die Antwort, die es macht.
            (eintrag.get("notizen") or {}).pop("angebot", None)
            # Ein Schritt ausserhalb der Pruefung beendet sie; pruefungsschritt
            # meldet der Gespraechszug, wenn er noch zur Pruefung gehoert.
            if art != "pruefung" and not pruefungsschritt:
                (eintrag.get("notizen") or {}).pop("pruefung", None)
            eintrag["zuletzt"] = time.time()
            self._aufraeumen()
            self._sichern()

    def wahl_merken(self, kennung, kandidaten):
        """Festhalten, welche Dokumente wir gerade zur Wahl gestellt haben.

        Ohne das ist die Rueckfrage eine Sackgasse: Fragt die Anlage
        "Dazu passen mehrere Dokumente. Welches meinst du?" und zaehlt
        fuenf auf, muss sie die Antwort ("DVS 2213-1_neu") auch verstehen -
        sonst laeuft die naechste Frage als gewoehnliche Suche ins Leere.
        """
        with self._sperre:
            eintrag = self._neu(kennung)
            eintrag["wahl"] = list(kandidaten or [])
            eintrag["zuletzt"] = time.time()
            self._aufraeumen()
            self._sichern()

    def wahl_vergessen(self, kennung):
        """Die Wahl ist getroffen - sie darf die naechste Frage nicht mehr
        an sich ziehen."""
        with self._sperre:
            eintrag = self._gespraeche.get(kennung)
            if eintrag and eintrag.pop("wahl", None) is not None:
                self._sichern()

    def antwort_merken(self, kennung, text):
        """Die letzte Antwort (gekuerzt) - fuer "exportiere das als CSV"."""
        if not text:
            return
        with self._sperre:
            eintrag = self._neu(kennung)
            eintrag["antwort"] = str(text)[-LETZTE_ANTWORT_ZEICHEN:]
            eintrag["zuletzt"] = time.time()
            self._sichern()

    def letzte_antwort(self, kennung):
        eintrag = self._hol(kennung)
        return (eintrag.get("antwort") or "") if eintrag else ""

    def notiz_setzen(self, kennung, name, wert):
        """Ein benannter Zustand je Faden (z.B. die offene Pruefungsfrage).
        wert=None loescht die Notiz."""
        with self._sperre:
            eintrag = self._neu(kennung)
            notizen = eintrag.setdefault("notizen", {})
            if wert is None:
                notizen.pop(name, None)
            else:
                notizen[name] = wert
            eintrag["zuletzt"] = time.time()
            self._sichern()

    def notiz(self, kennung, name):
        eintrag = self._hol(kennung)
        return (eintrag.get("notizen") or {}).get(name) if eintrag else None

    def dokument_vergessen(self, kennung):
        """'Tu das Dokument raus' - der Faden haengt nicht mehr an einem Dokument."""
        with self._sperre:
            eintrag = self._gespraeche.get(kennung)
            if eintrag and eintrag.pop("dokument", None) is not None:
                eintrag["zuletzt"] = time.time()
                self._sichern()
                return True
        return False

    def dokument_merken(self, kennung, name):
        """Welches Dokument in diesem Faden gerade Thema ist.
        """
        if not name:
            return
        with self._sperre:
            eintrag = self._neu(kennung)
            eintrag["dokument"] = name
            eintrag["zuletzt"] = time.time()
            self._sichern()

    def _aufraeumen(self):
        """Verfallene Sitzungs-Gespraeche wegwerfen; von den dauerhaften
        Faeden hoechstens HOECHSTENS_FAEDEN behalten (die aeltesten gehen)."""
        grenze = time.time() - VERGESSEN
        for k in [k for k, v in self._gespraeche.items()
                  if not self._dauerhaft(k) and v.get("zuletzt", 0) < grenze]:
            self._gespraeche.pop(k, None)
        dauer = [k for k in self._gespraeche if self._dauerhaft(k)]
        if len(dauer) > HOECHSTENS_FAEDEN:
            dauer.sort(key=lambda k: self._gespraeche[k].get("zuletzt", 0))
            for k in dauer[:len(dauer) - HOECHSTENS_FAEDEN]:
                self._gespraeche.pop(k, None)

    # ---- Lesen ----------------------------------------------------------

    def offene_wahl(self, kennung):
        """Die Dokumente aus der letzten Rueckfrage - oder []."""
        eintrag = self._hol(kennung)
        return list(eintrag.get("wahl") or []) if eintrag else []

    def letzter_gegenstand(self, kennung):
        """Die letzte Frage, die einen eigenen Gegenstand hatte.

        Wichtig ist das "eigene": Bei drei Folgefragen hintereinander
        ("fasse zusammen" -> "kuerzer" -> "und die Quelle?") muss die
        Ergaenzung immer auf die letzte INHALTLICHE Frage zurueckgreifen,
        nicht auf die vorige Folgefrage. Sonst verduennt sich der
        Gegenstand mit jedem Schritt, bis nichts mehr da ist.
        """
        eintrag = self._hol(kennung)
        if not eintrag:
            return None
        for schritt in reversed(eintrag["schritte"]):
            if schritt["art"] in ("normal", "zusammenfassung", "vergleich"):
                return schritt["frage"]
        return None

    def letzte_bestand(self, kennung):
        """Die letzten Bestandsfragen in diesem Faden (neueste zuerst) -
        fuer Folgefrage-Verfeinerungen (Thema von vorher erben)."""
        eintrag = self._hol(kennung)
        if not eintrag:
            return []
        return [s["frage"] for s in reversed(eintrag["schritte"])
                if s["art"] == "bestand"][:4]

    def letztes_dokument(self, kennung):
        eintrag = self._hol(kennung)
        return eintrag.get("dokument") if eintrag else None

    def letzte_art(self, kennung):
        """Die Art des UNMITTELBAR vorigen Schritts - oder None."""
        eintrag = self._hol(kennung)
        if not eintrag or not eintrag["schritte"]:
            return None
        return eintrag["schritte"][-1]["art"]

    def verlauf_kurz(self, kennung, hoechstens=6):
        """[(frage, art, antwortanfang)] der letzten Schritte - fuer das
        Absichts-Modell. Die Antworten selbst sind nur als letzte gemerkt;
        aeltere Schritte tragen nur Frage und Art."""
        eintrag = self._hol(kennung)
        if not eintrag:
            return []
        schritte = eintrag["schritte"][-hoechstens:]
        aus = []
        for i, s in enumerate(schritte):
            ant = s.get("antwort") or (eintrag.get("antwort", "") if i == len(schritte) - 1 else "")
            aus.append((s.get("frage", ""), s.get("art", ""), verlauf_fassung(ant)))
        return aus

    def letzte_frage(self, kennung):
        """(Frage, Art) des letzten inhaltlichen Schritts - fuer die
        Reparatur nach einer Beschwerde. None, wenn es keinen gibt."""
        eintrag = self._hol(kennung)
        if not eintrag:
            return None
        for s in reversed(eintrag["schritte"]):
            if s["art"] not in ("beschwerde", "bestand"):
                return (s["frage"], s["art"])
        return None

    def offene_frage(self, kennung):
        """Die Frage des letzten Schritts, wenn dessen Antwort ausgefallen ist
        und das hoechstens OFFEN_HOECHSTENS her ist - sonst None."""
        eintrag = self._hol(kennung)
        if not eintrag or not eintrag["schritte"]:
            return None
        s = eintrag["schritte"][-1]
        if s.get("notiz") != "offen" or time.time() - (s.get("wann") or 0) > OFFEN_HOECHSTENS:
            return None
        return s.get("frage")

    def letzte_quellen(self, kennung):
        eintrag = self._hol(kennung)
        if not eintrag:
            return []
        for schritt in reversed(eintrag["schritte"]):
            if schritt["quellen"]:
                return schritt["quellen"]
        return []


# ------------------------------------------------------- Fragen einordnen

# Woerter, die auf etwas Vorheriges zeigen, ohne es zu benennen.
_RUECKVERWEIS = re.compile(
    r"\b(das|dazu|davon|dessen|deren|dabei|dafuer|dafür|darueber|darüber|"
    r"daraus|hierzu|dies(?:e|es|em|en)?|es|sie|ihn|ihm|jene[nrs]?)\b",
    re.I)

# Formulierungen, die fast immer eine Folgefrage einleiten.
_FOLGE_START = re.compile(
    r"^\s*(und|aber|okay|ok|ja|nein|gut|ach|also|nochmal|noch\s+mal)\b", re.I)

# Wuensche, die sich auf die vorige Antwort beziehen, ohne Gegenstand.
_BEZUG_AUF_ANTWORT = re.compile(
    r"\b(fass(?:e|t)?\s+(?:mir\s+)?(?:das|es|die[sn]e?s?)?\s*zusammen|"
    r"zusammenfassung|kuerzer|kürzer|ausfuehrlicher|ausführlicher|"
    r"genauer|einfacher|erklaer|erklär|nochmal|anders\s+formuliert|"
    r"in\s+stichpunkten|als\s+liste|uebersetze|übersetze)\b", re.I)

# Fragen nach dem Bestand selbst - nicht nach seinem Inhalt.
# Die Unterscheidung ist heikel: "Welche Dokumente nennen Pruefverfahren?"
# ist eine INHALTS-Frage, keine Bestandsfrage. Deshalb muss ein Wort aus
# _BESITZ dabeistehen ("habt ihr", "gibt es", "liegen vor") und die Frage
# darf keinen weiteren Fachgegenstand tragen.
_BESTAND_OBJEKT = re.compile(
    r"\b(dokument(?:e|en)?|unterlagen|dateien|quellen|literatur|"
    r"arbeiten|normen|richtlinien|lerneinheiten|bestand|best(?:ä|ae)nde|bestandsliste|"
    r"projekte?|auftr(?:ä|ae)ge|vorg(?:ä|ae)nge|"
    r"pr(?:ü|ue)fungskataloge?|fragenkataloge?|handb(?:ü|ue)cher|anleitungen|leitf(?:ä|ae)den|verordnungen|"
    r"datenbl(?:ä|ae)tter|pr(?:ä|ae)sentationen|fachb(?:ü|ue)cher|lehrunterlagen|protokolle|forschungsberichte)\b", re.I)
# "Inhalte" gehoert BEWUSST nicht hierher: Wer nach dem INHALT fragt
# ("Stichwortliste der wesentlichen Inhalte"), stellt keine Bestandsfrage.
_BESITZ = re.compile(
    r"\b(habt\s+ihr|hast\s+du|haben\s+wir|gibt\s+es|liegen\s+vor|"
    r"sind\s+(?:denn\s+)?(?:alles\s+)?(?:hier|drin|vorhanden|hinterlegt)|"
    r"verfuegbar|verfügbar|vorhanden|kennst\s+du|kennt\s+ihr|"
    r"enthaelt|enthält|umfasst|steht\s+(?:hier|dir)\s+zur\s+verfuegung)\b",
    re.I)
_SATZTEIL_GRENZE = re.compile(r"\b(?:und|oder|sowie|bzw)\b", re.I)
_PARTIZIP = re.compile(
    r"^(?:(?:ab|an|auf|aus|bei|durch|ein|fest|her|hin|mit|nach|vor|weg|zu|zur(?:ü|ue)ck|zusammen|um|dar|"
    r"weiter|frei|statt|teil)?ge[a-zäöüß]{2,}(?:t|en)|(?:be|ver|er|ent|zer|emp|miss)[a-zäöüß]{2,}(?:t|en)|"
    r"[a-zäöüß]{3,}iert)$")
_KEIN_PARTIZIP = {"gesamt", "gelten", "gerecht", "geeignet", "bekannt", "bereit", "verfügbar", "verfuegbar"}
# Partizipien, die Besitz ausdruecken: "Haben wir Datenblaetter zu PA6 bekommen?" fragt nach dem Bestand.
_BESITZ_PARTIZIP = {"bekommen", "erhalten", "abgelegt", "hinterlegt", "gespeichert", "abgespeichert", "gesammelt",
                    "archiviert", "vorgelegen", "eingegangen", "vorliegen"}
# Davor steht ein Nomen, kein Partizip ("zum Thema Verkleben", "zum Gerät").
_VOR_NOMEN = {"der", "die", "das", "dem", "den", "des", "ein", "eine", "einem", "einen", "einer", "eines",
              "zu", "zum", "zur", "im", "ins", "vom", "beim", "am", "an", "auf", "aus", "bei", "mit", "von",
              "nach", "für", "fuer", "über", "ueber", "unter", "thema", "themen", "laut",
              "unser", "unsere", "unserem", "unseren", "unserer", "euer", "eure", "eurem", "euren", "eurer"}
_PERFEKT_HILFSVERB = re.compile(r"\b(?:haben\s+wir|habt\s+ihr|hast\s+du|hatten\s+wir|hattet\s+ihr|hattest\s+du)\b",
                                re.I)
_ABLAUF_PERFEKT = re.compile(
    r"^\s*(?:ok(?:ay)?\.?\s*|gut\.?\s*|und\s+)?(?:wie|wann|warum|wieso|weshalb|weswegen|wer|wem|wen|wo|womit|"
    r"wodurch|wozu|woran|wobei|wof(?:ü|ue)r|woher|wohin|worauf|woraus|worin)\s+"
    r"(?:haben|hatten|habt|hattet|hast|hattest|hat|hatte)\b", re.I)


# Gedankenstrich, Klammer, Doppelpunkt trennen wie das Komma ("vergeben – an wen?"); "ISO-Normen" nicht.
_SATZ_GRENZE = re.compile(r"[,;:?!.()\[\]\u2013\u2014]|\s-+\s")


def _partizip_am_ende(rest, irgendwo=False, ohne_besitz=False):
    """Endet ein Satzteil im ersten Satz von rest auf ein Partizip II ("... geprueft", "... kalkuliert")?
    irgendwo: das Partizip darf auch mitten im Satz stehen ("vergeben an Firma X") - nur, wenn
    Fragewort und Hilfsverb das Perfekt schon anzeigen.
    ohne_besitz: "bekommen", "abgelegt" ... zaehlen nicht; ein Ablauf-Partizip daneben schon
    ("erhalten und geprueft")."""
    satz = _SATZ_GRENZE.split(rest or "", maxsplit=1)[0]
    for teil in _SATZTEIL_GRENZE.split(satz):
        roh = re.findall(r"[0-9A-Za-zÄÖÜäöüß]+", teil)
        for i in (range(len(roh)) if irgendwo else (len(roh) - 1,)):
            if i < 0 or roh[i][:1].isupper():
                continue
            w = roh[i].lower()
            davor = roh[i - 1].lower() if i else ""       # "... und ausgewertet": davor steht "und"
            if _PARTIZIP.match(w) and w not in _KEIN_PARTIZIP and davor not in _VOR_NOMEN \
                    and not (ohne_besitz and w in _BESITZ_PARTIZIP):
                return True
    return False


def ist_ablauf_im_perfekt(frage):
    """"Wie haben wir das Angebot kalkuliert?", "Wann habt ihr die Proben geprueft?": Fragewort und
    Perfekt fragen nach dem Ablauf, nicht nach dem Bestand - auch mit "welche Unterlagen" dahinter."""
    t = entkleiden(frage)
    m = _ABLAUF_PERFEKT.match(t)
    return bool(m) and _partizip_am_ende(t[m.end():], irgendwo=True)


def _besitz(text):
    """_BESITZ, aber "haben wir ... geprueft" zaehlt nicht."""
    for m in _BESITZ.finditer(text or ""):
        if not (_PERFEKT_HILFSVERB.fullmatch(m.group(0)) and _partizip_am_ende(text[m.end():], ohne_besitz=True)):
            return True
    return False


_BESTAND_DIREKT = re.compile(
    r"^\s*(was|welche|wie\s+viele?|wieviel)\b.{0,80}?\b("
    r"dokument(?:e|en)?|unterlagen|dateien|quellen|literatur|bestand)\b", re.I)

# Bestandsfragen, die gar kein Objektwort nennen: "Was steht dir alles zur
# Verfuegung?", "Was hast du denn so?", "Was ist hier alles drin?". Ohne
# diese Zeile fallen sie durch, weil _BESTAND_OBJEKT nichts findet - und
# genau so fragen Leute, die die Anlage zum ersten Mal sehen.
# Ausloeser-Woerter, die eine Frage zur BESTANDSFRAGE machen -
#   unabhaengig davon, WORUEBER gefragt wird. Die Art ("Dissertationen")
#   ist nur der Filter, nie der Ausloeser: "Hol mir die Dissertation von
#   Max Mustermann" ist eine Inhaltsfrage, keine Bestandsliste.
_BESTAND_SIGNAL = re.compile(
    r"\bbestand(?:s(?:liste|uebersicht|übersicht|aufnahme))?\b|"
    r"was\s+haben\s+wir\s+(?:alles\s+|so\s+)?(?:an|f[üu]r|im|in)\b|"
    r"was\s+habt\s+ihr\s+(?:alles\s+|so\s+)?(?:an|f[üu]r|im|in)?\b|"
    r"(?:eine\s+)?(?:liste|uebersicht|übersicht|aufstellung)\s+"
    r"(?:aller|alle|der|des|von|zu|ueber|über)\b|"
    r"wie\s+viele?\b.{0,50}?\b(?:gibt\s+es|habt\s+ihr|haben\s+wir|"
    r"liegen\s+(?:vor|hier)|sind\s+(?:es|vorhanden|hinterlegt))|"
    r"welche\b.{0,50}?\b(?:habt\s+ihr|haben\s+wir|gibt\s+es|"
    r"liegen\s+(?:vor|hier)|sind\s+(?:vorhanden|hinterlegt|da))",
    re.I)

_BESTAND_THEMA = re.compile(
    r"^\s*(?:was|welche)\s+(?:habt\s+ihr|gibt\s*'?s|gibt\s+es|"
    r"haben\s+wir|liegt\s+(?:vor|hier)|ist\s+(?:vorhanden|da|hinterlegt))\b",
    re.I)

_BESTAND_OHNE_OBJEKT = re.compile(
    r"^\s*(was|worueber|worüber)\b.{0,60}?\b("
    r"zur\s+verfuegung|zur\s+verfügung|"
    r"(?:hast|kennst)\s+du\s+(?:denn\s+)?(?:so\s+|alles\s+)|"
    r"(?:ist|steht)\s+(?:denn\s+)?(?:hier|da|drin)\s+alles|"
    r"alles\s+(?:drin|da|vorhanden|hinterlegt|gespeichert)|"
    r"weisst\s+du|weißt\s+du)", re.I)

# "Worum geht es in X" / "Fasse X zusammen" - MIT genanntem Gegenstand.
#
# Grosszuegig, und das ist Absicht: Der Volltext-Weg wird ohnehin nur
# genommen, wenn sich ein Dokument zuordnen laesst (_zusammenfassung() im
# Proxy prueft das). Wer "Was ist das Fazit?" ohne Gegenstand fragt,
# landet weiterhin auf dem normalen Weg. Die Zuordnung haelt dagegen -
# die Erkennung darf deshalb weit sein.
#
# Gemessen: Von 15 alltaeglichen Fragen trafen nur 5 diesen Weg.
# Fazit, Ergebnis, Erkenntnisse, Schluesse, "erklaer mir" fehlten alle -
# also ausgerechnet die Formulierungen, mit denen man nach dem Kern einer
# Arbeit fragt. Daher der Eindruck duenner Antworten: Sie kamen aus neun
# Schnipseln, wo der Volltext gebraucht wurde.
_ZUSAMMENFASSUNG = re.compile(
    r"(worum\s+geht\s+(?:es|s)\s+(?:in|bei)|"
    r"was\s+steht\s+in|inhalt\s+von|"
    r"fass(?:e|t)?\s+(?:mir\s+)?(?!.*\b(?:das|es|dies)\b\s*zusammen)|"
    r"zusammenfassung\s+(?:von|zu|des|der)|"
    r"ueberblick\s+ueber|überblick\s+über|"
    r"kurzfassung\s+(?:von|zu)|"
    # Nach dem Kern einer Arbeit gefragt - dasselbe Beduerfnis, andere Worte:
    r"\bfazit\b|"
    r"\bergebnis(?:se)?\s+(?:von|der|des|aus)|"
    r"\b(?:wichtigste[nrs]?\s+)?erkenntnis(?:se)?\b|"
    r"\bschluss?folgerung(?:en)?\b|"
    r"welche\s+schl(?:ue|ü)sse\s+(?:zieht|werden)|"
    r"\bkernaussage(?:n)?\b|"
    r"\bhauptaussage(?:n)?\b|"
    # Bis zu zwei Fuellwoerter ueberspringen, bevor auf warum/wieso/weshalb
    # geprueft wird - "erklaer mir BITTE warum" ist dasselbe wie "erklaer
    # mir warum": eine Fachfrage, keine Zusammenfassung.
    r"erkl(?:ae|ä)r(?:e|st)?\s+(?:du\s+)?(?:mir\s+)?"
    r"(?!(?:\w+\s+){0,2}(?:warum|wieso|weshalb|wodurch|weswegen)\b)|"
    r"worum\s+handelt\s+es\s+sich|"
    r"was\s+ist\s+das\s+(?:thema|anliegen|ziel)\s+(?:von|der|des))", re.I)

# DOKUMENT-AUFTRAG: Aus einem GANZEN Dokument etwas Neues bauen -
#   Praesentation, Gliederung, Handout, Stichpunkte, Vortrag, Lernkarten.
#   Dasselbe Beduerfnis wie die Zusammenfassung (das ganze Dokument lesen,
#   nicht neun Schnipsel), nur mit anderem Ziel. Laeuft ueber denselben
#   Volltext-Weg; die Frage selbst wird zur Aufgabe fuers Modell.
_DOK_AUFTRAG = re.compile(
    r"\b(?:pr(?:ae|ä)sentation\w*|powerpoint|ppt|pptx|folien(?:satz)?|"
    r"vortrag\w*|gliederung|handout|stichpunkt\w*|stichworte|"
    r"lernkarte\w*|karteikarte\w*|skript|expos(?:e|é)|abstract|"
    r"kurzfassung|management\s*summary|zusammenfassung|"
    r"aufbereit\w*|bereite\w*\s+(?:\w+\s+){0,4}?(?:vor|auf))\b", re.I)


def ist_dokument_auftrag(frage):
    """Will jemand aus einem Dokument etwas ERARBEITET haben (Praesentation,
    Gliederung, Handout ...)? Dann gilt der Volltext-Weg mit der Frage als
    Aufgabe. Eine Sachfrage, in der 'Vortrag' nur als Thema vorkommt
    ("Was sagt der Vortrag zu X?"), zaehlt nicht - es braucht ein
    Erstell-Verb oder eine Form-Angabe."""
    f = frage or ""
    if not _DOK_AUFTRAG.search(f):
        return False
    return bool(re.search(
        r"\b(?:erstell\w*|mach\w*|bau\w*|bereite\w*|schreib\w*|entwirf\w*|"
        r"entwerf\w*|formulier\w*|generier\w*|leite\w*\s+ab|fass\w*|"
        r"zusammenfass\w*|aufbereit\w*|gib\s+mir|brauche|will|m(?:oe|ö)chte|"
        r"kannst\s+du|k(?:oe|ö)nntest\s+du|f(?:ue|ü)r\s+(?:eine|einen|ein|meine|"
        r"meinen|mein)\s+(?:pr(?:ae|ä)sentation|vortrag|powerpoint|handout|"
        r"folien))\b", f, re.I))


# Vergleichsfragen. Das Trennwort wird gleich mitgenommen, damit sich die
# beiden Seiten hinterher zerlegen lassen.
_VERGLEICH = re.compile(
    r"(unterschied(?:e)?\s+zwischen|"
    r"vergleich(?:e|en)?\s+(?:von|zwischen)?|"
    r"\bunterscheide[nt]?\s+sich|"
    r"was\s+ist\s+besser|welche[rs]?\s+(?:ist|sind)\s+(?:besser|geeigneter)|"
    r"\bgegenueber\b|\bgegenüber\b|\bversus\b|\bvs\.?\b)", re.I)


# --- Auffangnetz: kleines Modell fuer die Fall-Einordnung -------------------
# Schalter. Standardmaessig AUS: ohne KI4KI_AUFFANGNETZ=1 verhaelt sich
# einordnen() exakt wie vorher - kein Modellaufruf, kein Risiko. Der Wert
# wird beim Start gelesen; Umstellen braucht einen Proxy-Neustart.
NETZ_AN = os.environ.get("KI4KI_AUFFANGNETZ", "") == "1"
NETZ_MODELL = os.environ.get("KI4KI_NETZ_MODELL") or "gemma4:e2b"
NETZ_URL = os.environ.get("KI4KI_NETZ_URL") or "http://ollama:11434/api/chat"
NETZ_TIMEOUT = float(os.environ.get("KI4KI_NETZ_TIMEOUT") or "8")

# In dieser Reihenfolge geprueft; nur diese Faelle darf das Netz vergeben.
# "folgefrage" braucht den Gespraechsverlauf und bleibt bei den Regeln.
_NETZ_ORDNUNG = ["bestand", "negativfrage", "vergleich", "zusammenfassung", "verfahren"]

# Merkt sich je Anfrage-Thread, ob die LETZTE Einordnung ueber das kleine
# Modell lief (Fall, Modell, Sekunden) - fuer den sichtbaren Hinweis.
_NETZ_INFO = threading.local()


def netz_info():
    return getattr(_NETZ_INFO, "wert", None)

_NETZ_ANWEISUNG = """Ordne die folgende Nutzerfrage an eine Wissensdatenbank in GENAU EINE Kategorie ein. Antworte NUR mit dem Kategorie-Wort, sonst nichts.
- bestand: fragt, WELCHE oder WIE VIELE Dokumente/Arbeiten VORHANDEN sind - auch umschrieben: was habt ihr, was liegt vor, gib einen Ueberblick was ihr zum Thema habt, nenne alles zu, Liste, Bestand.
- negativfrage: fragt nach dem, was NICHT zutrifft (keine, nicht, ausser).
- vergleich: vergleicht zwei genannte Dinge.
- zusammenfassung: will den INHALT eines bestimmten Dokuments oder Themas zusammengefasst bekommen (fasse X zusammen, worum geht es in Y, gib den Inhalt wieder).
- verfahren: fragt, WIE etwas gemacht oder eingestellt wird.
- normal: eine gewoehnliche inhaltliche Sachfrage."""


def _netz_frageart(frage):
    """Fragt das kleine Modell nach der Kategorie. Gibt einen Fall aus
    _NETZ_ORDNUNG zurueck oder None. Wirft NIE - jeder Fehler (Modell weg,
    Zeitgrenze, unbekannte Antwort) fuehrt zu None, dann bleibt es normal."""
    try:
        leib = json.dumps({
            "model": NETZ_MODELL,
            "messages": [{"role": "user",
                          "content": _NETZ_ANWEISUNG + chr(10) + "Frage: " + frage + chr(10) + "Kategorie:"}],
            "think": False,
            "stream": False,
            "options": {"temperature": 0},
            "keep_alive": "24h",
        }).encode("utf-8")
        # siehe ollamaruf.py
        antwort = ollamaruf.fragen(NETZ_URL, leib, NETZ_TIMEOUT)
        inhalt = ((antwort.get("message") or {}).get("content") or "").lower()
        for f in _NETZ_ORDNUNG:
            if f in inhalt:
                return f
        return None
    except Exception:
        return None


_NETZ_BILD_ANWEISUNG = (
    "Will der Nutzer mit der folgenden Eingabe ein BILD, DIAGRAMM, eine "
    "GRAFIK oder ABBILDUNG angezeigt bekommen (auch bei Tippfehlern oder "
    "schlechtem Deutsch)? Antworte NUR mit JA oder NEIN. NEIN bei Sachfragen, "
    "in denen ein Diagramm nur als Thema vorkommt (z.B. 'Welche Typen zeigt "
    "das Diagramm?').")


def netz_bildwunsch(frage):
    """Kleines Modell als Ja/Nein-Instanz fuer Bildwuensche mit Tippfehlern
    oder fremder Wortwahl. None = kein Netz / kein Ergebnis. Wirft nie."""
    if not NETZ_AN or not (frage or "").strip():
        return None
    try:
        leib = json.dumps({
            "model": NETZ_MODELL,
            "messages": [{"role": "user",
                          "content": _NETZ_BILD_ANWEISUNG + chr(10) + "Eingabe: "
                                     + frage + chr(10) + "Antwort:"}],
            "think": False, "stream": False, "options": {"temperature": 0},
        }).encode("utf-8")
        # siehe ollamaruf.py
        inhalt = ((ollamaruf.fragen(NETZ_URL, leib, NETZ_TIMEOUT)
                   .get("message") or {}).get("content")
                  or "").strip().upper()
        if inhalt.startswith("JA"):
            return True
        if inhalt.startswith("NEIN"):
            return False
        return None
    except Exception:
        return None


def _netz_protokoll(frage, fall):
    """Haelt fest, dass das Netz gegriffen hat - fuer Nachvollziehbarkeit
    (auf welchem Weg entstand die Antwort) und fuer die Auswertung im Test."""
    try:
        print("AUFFANGNETZ: -> " + fall, flush=True)
    except Exception:
        pass


def einordnen(frage, hat_verlauf=False):
    """Welcher der sieben Faelle liegt vor?

    Die Reihenfolge ist Absicht: Bestandsfragen zuerst, weil sie sich
    eindeutig erkennen lassen; Folgefragen zuletzt, weil ihre Erkennung
    die unschaerfste ist und nur greifen soll, wenn nichts Besseres passt.
    """
    text = (frage or "").strip()
    try:
        _NETZ_INFO.wert = None
    except Exception:
        pass
    if not text:
        return "normal"

    if _ist_bestandsfrage(text):
        return "bestand"

    # Negativfragen aus dem Pruefungskatalog. Sie muessen VOR allem
    # anderen greifen, weil ihre Suche umgedreht werden muss: Gesucht wird
    # nach dem, was zutrifft, geantwortet wird auf das, was nicht
    # zutrifft. Gescheitert war "Was ist keine Aufgabe des
    # Extruders?" vollstaendig - die Anlage suchte nach dem Fragetext und
    # fand nichts, weil "keine Aufgabe" in keinem Dokument steht.
    if ist_negativfrage(text):
        return "negativfrage"

    if _VERGLEICH.search(text):
        if vergleichsteile(text):
            return "vergleich"
        # Vergleichsform ohne genannte Seiten - "Was ist besser?" meint
        # etwas aus dem Gespraech davor. Ohne Verlauf bleibt es eine
        # gewoehnliche Frage, dann lehnt die Anlage ehrlich ab.
        if hat_verlauf:
            return "folgefrage"

    if _ZUSAMMENFASSUNG.search(text) or ist_dokument_auftrag(text):
        return "zusammenfassung"

    if hat_verlauf and _ist_folgefrage(text):
        return "folgefrage"

    # Verfahrensfragen zuletzt: Sie gehen den gewoehnlichen Weg, nur mit
    # verdichteter Suchanfrage. An einer Verfahrensfrage nach der
    # Anspringtemperatur belegt - dieselbe Information, einmal gefunden und
    # einmal nicht, nur wegen der Formulierung.
    if ist_verfahrensfrage(text) and such_verdichten(text):
        return "verfahren"

    # AUFFANGNETZ (KI4KI_AUFFANGNETZ=1): Die Regeln haben nichts erkannt.
    # Bevor die Frage als "normal" durchgeht, fragt ein kleines Modell nach
    # der Bedeutung - faengt umformulierte Faelle ab, die die Wortliste
    # verpasst. Faellt es aus oder ist unsicher, bleibt es "normal".
    if NETZ_AN:
        import time as _t
        _start = _t.time()
        fall = _netz_frageart(text)
        _dt = round(_t.time() - _start, 1)
        if fall:
            _netz_protokoll(text, fall)
            try:
                _NETZ_INFO.wert = {"fall": fall,
                                   "modell": NETZ_MODELL,
                                   "sekunden": _dt}
            except Exception:
                pass
            return fall
    return "normal"



def _bestand_signal():
    """Das Ausloeser-Muster - aus wortlisten.txt, mit Rueckfall.

    Wird bei JEDER Frage geholt. wortlisten.laden() sieht dabei nur auf
      den Zeitstempel der Datei; hat sie sich nicht geaendert, kostet es
      nichts. Dafuer wirkt eine Aenderung SOFORT - ohne Neustart, ohne
      zwei Minuten Ausfall. Das war der ganze Punkt der Uebung.
    """
    try:
        import wortlisten
        m = wortlisten.ausloeser_muster()
        if m:
            return m
    except Exception:
        pass
    return _BESTAND_SIGNAL


_AUFTRAGSFRAGE = re.compile(
    r"^\s*(?i:(?:welche|was\s+f(?:ü|ue)r|wie\s*viele)\s+(?:auftr(?:ä|ae)ge|projekte|vorg(?:ä|ae)nge)\b"
    r"(?:\s+(?:hatten|haben|hattet|habt|gab|gibt|hat|hatte)\b(?:\s+(?:wir|ihr|es))?)?"
    r"\s+(?:f(?:ü|ue)r|mit|bei|von)\s+(?:(?:die|den|der|das)\s+)?)"
    r"(?P<kunde>[A-ZÄÖÜ][^?,]*?)"
    r"(?i:\s*,?\s+und\s+(?:worum|was)\b[^?]*)?\s*[?.!]*\s*$")
_AUFTRAGSNUMMER = re.compile(r"(?<!\d)(\d{6})(?!\d)")

_KUERZEL_ENDE = re.compile(r"-([a-z0-9]{10})$")
_BEREICHSSCHEMA = re.compile(r"[a-z][a-z0-9_]*-.+?[-_]\d{6}(?!\d)")


def kuerzel_von(name):
    t = re.sub(r"\.[A-Za-z]{2,4}$", "", _titel_saubern(str(name or "")))
    m = _KUERZEL_ENDE.search(t)
    if not m:
        return ""
    if "--" in t or re.search(r"\d", m.group(1)) or _BEREICHSSCHEMA.match(t[:m.start()]):
        return m.group(1)
    return ""


def ohne_kuerzel(name):
    """Der Name ohne Endung und ohne Kuerzel - gleich fuer '...-Bericht-ab12cd34ef' und '...-Bericht--ab12cd34ef'."""
    t = re.sub(r"\.[A-Za-z]{2,4}$", "", _titel_saubern(str(name or "")))
    k = kuerzel_von(t)
    return t[:len(t) - len(k)].rstrip("-") if k else t


def kunde_der_auftragsfrage(frage, namen):
    m = _AUFTRAGSFRAGE.match(entkleiden(frage))
    if not m or not namen:
        return None
    kunde = _entitaet_aus("fuer " + m.group("kunde"), streng=True)
    if not kunde:
        return None
    for n in namen:
        trifft, nr = _kunde_im_titel(kunde, _titel_saubern(n))
        if trifft and nr:
            return kunde
    return None


def _woerter(text):
    return [w for w in re.split(r"[^0-9a-z]+", _flach_mit_fugen(text)) if w]


def _folge_ab(folge, woerter, ab=None):
    """Steht `folge` als zusammenhaengende Wortfolge in `woerter` (bei `ab`:
    genau an diesen Stellen)?"""
    n = len(folge)
    stellen = ab if ab is not None else range(len(woerter) - n + 1)
    return bool(n) and any(woerter[i:i + n] == folge for i in stellen)


def _kunde_im_titel(kunde, titel):
    folge = _woerter(kunde)
    t = ohne_kuerzel(titel)
    t = t.rsplit("--", 1)[0] if "--" in t else t
    m = _AUFTRAGSNUMMER.search(t)
    if m:
        return _folge_ab(folge, _woerter(t[:m.start()])), m.group(1)
    return _folge_ab(folge, _woerter(t), ab=(0, 1)), ""


def _auftraege_des_kunden(kunde, namen, bereich=None, zusatz=None):
    """Die Dokumente eines Kunden, nach Auftragsnummer gruppiert, je Auftrag
    mit den Kategorien - oder None, wenn kein Dateiname den Kunden traegt."""
    je_auftrag = {}
    for n in namen:
        t = _titel_saubern(n)
        trifft, nr = _kunde_im_titel(kunde, t)
        if trifft:
            je_auftrag.setdefault(nr, []).append(t)
    if not je_auftrag:
        return None
    try:
        import bestand as _b
    except Exception:
        _b = None
    import collections as _c
    alle = [t for ts in je_auftrag.values() for t in ts]
    je_titel = _c.Counter(alle)
    teile = ["**%s zu „%s“ %s**" % (_dokumente(len(alle)), kunde,
                                     "in diesem Arbeitsbereich" if bereich else "im Bestand")
             + _titelfaltung(len(alle), sorted(je_titel), je_titel)]
    legende = ""
    for nr in sorted(je_auftrag, key=lambda x: (x == "", x)):
        titel = sorted(set(je_auftrag[nr]))
        kats = []
        for t in titel:
            a = (_b.angaben(t) if _b else None) or {}
            k = a.get("kategorie") or a.get("art")
            if k and k not in kats:
                kats.append(k)
        kopf = ("**Auftrag %s**" % nr) if nr else "**Ohne Auftragsnummer**"
        tabelle, _, leg = _liste(titel, zusatz).partition("\n\n*° =")
        legende = legende or (("*° =" + leg) if leg else "")
        teile.append(kopf + ((" — " + ", ".join(kats)) if kats else "") + "\n\n" + tabelle)
    return "\n\n".join(teile + ([legende] if legende else [])) + _fussnote(len(namen))


def _ist_bestandsfrage(text):
    # Ein ZUSAMMENFASSUNGS-Auftrag ist NIE eine Bestandsfrage - auch nicht
    #   mit genannter Art. Gemessen: "Fasse mir die Dissertation von Malte
    #   zusammen" lieferte eine Bestandstabelle statt der Zusammenfassung,
    #   weil "Dissertation" (Art) die Fasse-Ausnahme unten aushebelte. Wer
    #   "fasse ... zusammen" oder "worum geht es" sagt, will Inhalt.
    if re.search(r"\bfass(?:e|t)?\b.*\bzusammen\b|\bzusammenfass\w*|"
                 r"\bzusammenfassung\b|\bworum\s+geht", text or "", re.I):
        return False
    if ist_dokument_auftrag(text) or ist_frage_an_ein_dokument(text) or ist_ablauf_im_perfekt(text):
        return False
    # Ein klarer ERZEUGE/EXTRAHIERE/FASSE-Auftrag OHNE genannte Dokument-Art
    #   ist eine Inhalts-Aufgabe (mach etwas MIT Inhalt), keine Bestandsfrage.
    #   Mit Art ("erstelle eine Liste aller Dissertationen") bleibt es Bestand -
    #   das faengt die Art-Pruefung weiter unten ab.
    try:
        import bestand as _b
        _hat_art = bool(_b.gefragte_art(text)[1])
    except Exception:
        _hat_art = False
    if not _hat_art and re.search(
            r"\b(erzeug\w*|erstell\w*|schreib\w*|formulier\w*|extrahier\w*|"
            r"generier\w*|zusammenfass\w*|fass(?:e|t)?)\b", text, re.I):
        return False
    # Ausloeser + Art: "Welche Dissertationen haben wir im Bestand?"
    #   Ohne Ausloeser bleibt es eine Inhaltsfrage, auch wenn eine Art
    #   vorkommt - genau das ist die Bedingung.
    if _bestand_signal().search(text):
        try:
            import bestand
            if bestand.gefragte_art(text)[1]:
                return True
        except Exception:
            pass
        if _BESTAND_OBJEKT.search(text):
            return True
        # "Was habt ihr zum Thema X?" - Ausloeser + Thema, aber
        #   KEIN inhaltszielendes Verb -> Bestandsliste zu X (so wird es erwartet).
        if _stichwort_aus(text) and not re.search(
                r"\b(nennen|nennt|beschreiben|beschreibt|erwaehnen|erwähnen|"
                r"behandeln|behandelt|sagen|sagt|empfehlen|empfiehlt|fordern|"
                r"fordert|gefunden|steht|erklaeren|erklären|funktioniert|"
                r"bedeutet)\b", text, re.I):
            return True

    # "Was habt ihr / was gibt es zu(m Thema) X?" - klare Frage
    #   danach, was zu einem Thema VORLIEGT (Bestandsliste, nicht Inhalt);
    #   ohne inhaltszielendes Verb.
    if _BESTAND_THEMA.search(text) and _stichwort_aus(text) and not re.search(
            r"\b(nennen|nennt|beschreiben|beschreibt|erwaehnen|erwähnen|"
            r"behandeln|behandelt|sagen|sagt|empfehlen|empfiehlt|fordern|"
            r"fordert|gefunden|erklaeren|erklären|funktioniert|bedeutet)\b",
            text, re.I):
        return True
    if _BESTAND_OHNE_OBJEKT.search(text):
        return True
    if not _BESTAND_OBJEKT.search(text):
        return False
    # "Welche Dokumente nennen Pruefverfahren?" darf NICHT hier landen -
    # das ist eine Inhaltsfrage. Verraeterisch ist ein Verb, das auf den
    # Inhalt zielt.
    if re.search(r"\b(nennen|nennt|beschreiben|beschreibt|erwaehnen|"
                 r"erwähnen|behandeln|behandelt|sagen|sagt|empfehlen|"
                 r"empfiehlt|fordern|fordert)\b", text, re.I):
        return False
    return bool(_besitz(text) or _BESTAND_DIREKT.search(text))


_BESTAND_KERNWOERTER = ("bestand", "dokumente", "dokumenten", "unterlagen", "dateien", "arbeiten", "literatur")
_FADEN_RAUS = re.compile(r"\bvergiss\w*\s+(?:das|die|den|dieses|dieser|jenes)?\s*(?:dokument|faden|arbeit|dissertation)|"
                         r"\b(?:tu|tue|nimm|mach|nehm|lass|schmeiss|schmeiß|hau)\w*\s+(?:das|die|es|ihn|sie|den)?\s*(?:dokument\w*|faden|arbeit|dissertation)?\s*(?:mal\s+|bitte\s+|doch\s+)*(?:raus|weg)\b|"
                         r"\b(?:kein|ohne)\s+faden(?:-?dokument)?\b|faden\s+(?:zur(?:ü|ue)cksetzen|l(?:ö|oe)schen)|"
                         r"\bneues\s+thema\b|\bnicht\s+mehr\s+(?:in|aus)\s+(?:dem|der)\s+dokument", re.I)


_LISTENFRAGE = re.compile(
    r"^\s*(?:welche[rsn]?|zeig\w*|liste\w*|alle|gibt\s+es|was\s+(?:haben|habt|gibt)|wie\s*viele?|nenn\w*)\b"
    r"[^?]{0,30}?\b(?:dokumente?|unterlagen|arbeit(?:en)?|dissertation(?:en)?|doktorarbeit(?:en)?|norm(?:en)?|richtlinien?|quellen?|"
    r"papers?|berichte?|handb(?:ü|ue)ch(?:er)?|katalog(?:e)?|pr(?:ü|ue)fungskatalog(?:e)?|titel|schriften?|literatur|b(?:ü|ue)ch(?:er)?|datei(?:en)?|pdfs?)\b", re.I)
_INHALTSFRAGE = re.compile(
    r"\b(?:nutzt|verwendet|benutzt|beschreibt|untersucht|erkl(?:ä|ae)rt|entwickelt|misst|berechnet|"
    r"simuliert|vergleicht|warum|wieso|weshalb|wozu|funktioniert|vorteil\w*|nachteil\w*|alternativ\w*|unterschied\w*|"
    r"sagt|steht|schreibt|fordert|verlangt|empfiehlt|regelt|definiert|nennt|herausgefunden|ergebnis\w*|erkenntnis\w*|"
    r"was\s+ist|was\s+sind|wie\s+wird|wie\s+werden|wie\s+hat|wie\s+kann|wie\s+viele?\s+(?:seiten|abbildungen|bilder|tabellen|kapitel|formeln)|"
    r"brauchte[n]?|ben(?:ö|oe)tigte[n]?|musste[n]?|wie\s+(?:lief|liefen|verlief|verliefen)|was\s+stand(?:en)?)\b", re.I)
# Eingeschraenkt auf einen Auftrag, ein Projekt oder einen Kunden - und keine ausdrueckliche Liste.
_AUFTRAGSBEZUG = re.compile(r"\b\d{5,6}\b|\b\w*auftrag\w*\b|\bprojekt\w*\b|\bkunden?\b", re.I)
_LISTENWORT = re.compile(r"\b(?:gibt\s+es|haben\s+wir|habt\s+ihr|hast\s+du|liegen|liegt|existier\w*|"
                         r"liste\w*|zeig\w*|alle|wie\s*viele?|(?:ü|ue)bersicht)\b", re.I)


def art_mit_auftragsbezug(frage):
    t = frage or ""
    if not _AUFTRAGSBEZUG.search(t) or _LISTENWORT.search(t) or not _INHALTSFRAGE.search(t):
        return False
    try:
        import bestand as _b
        return bool(_b.gefragte_art(t)[1])
    except Exception:
        return False


def ist_bildwunsch(frage):
    return bool(re.search(r"\b(?:diagramm|abbildung|abb\.|bild(?!ung)|grafik|graphik|grafi\b|foto|schaubild)\w*\b",
                          (frage or ""), re.I))


_EIN_DOKUMENT_KOPF = re.compile(
    r"^\s*(?:ok(?:ay)?\.?\s*|gut\.?\s*|und\s+)?(welche[rsnm]?|was\s+f(?:ü|ue)r|was|wie\s*viele?)\s+(.*)$", re.I | re.S)
# Artikel, Demonstrativ, Besitzwort, "laut": davor steht das EINE Dokument ("im Datenblatt", "die Norm").
_EIN_DOKUMENT_ARTIKEL = {"der", "die", "das", "dem", "den", "des", "im", "ins", "vom", "laut", "gemäß", "gemaess",
                         "dieser", "diese", "dieses", "diesem", "diesen", "seiner", "seinem", "seine", "seines",
                         "ihrer", "ihrem", "ihre", "ihres", "unserer", "unserem", "unsere", "unseres"}
# Ort im Dativ: "im Datenblatt", "in der Norm", "auf dem Laufzettel" - nicht "auf die Norm", "nach der Norm".
_EIN_DOKUMENT_ORT = {"in", "aus", "auf"}
_EIN_DOKUMENT_DATIV = {"dem", "der", "diesem", "dieser", "seinem", "seiner", "ihrem", "ihrer", "unserem", "unserer"}
_EIN_DOKUMENT_ALLGEMEIN = ("dokument", "datei", "arbeit", "unterlage", "quelle", "studie", "pdf")
# Wer so fragt, will wissen, was VORLIEGT - auch mit "der Norm" im Satz.
_LISTE_IM_SATZ = re.compile(r"\b(?:gibt\s*(?:es|'?s)|gibts|gab\s*(?:es|'?s)|gabs|haben\s+wir|habt\s+ihr|hast\s+du|"
                            r"existier\w*|vorhanden|hinterlegt|verf(?:ü|ue)gbar|bestand|"
                            r"bestandsliste|katalog|davon|von\s+(?:denen|ihnen))\b|\blieg(?:en|t)\b.*\bvor\b", re.I)
# Woerter, die wie ein Verb enden, aber keins sind.
_KEIN_VERB = {"mit", "seit", "laut", "nicht", "jetzt", "etwa", "meist", "erst", "zuerst", "zwischen", "neben", "gegen",
              "wegen", "entgegen", "binnen", "oben", "unten", "innen", "außen", "aussen", "hinten", "eigentlich",
              "insgesamt", "zuletzt", "gut", "fast", "oft", "direkt", "exakt", "knapp", "bereits", "genau",
              "zunächst", "zunaechst", "längst", "laengst", "selbst", "sonst", "samt", "zusammen"}
# Direkt hinter Artikel oder Praeposition steht nie das finite Verb ("seit gut", "zum produkt der").
_VOR_KEIN_VERB = {"der", "die", "das", "dem", "den", "des", "ein", "eine", "einem", "einen", "einer", "eines",
                  "seit", "von", "vom", "vor", "nach", "mit", "bei", "beim", "aus", "zu", "zum", "zur", "für", "fuer",
                  "über", "ueber", "unter", "an", "am", "auf", "in", "im", "ab", "bis", "um", "ohne", "gegen",
                  "durch", "laut", "gemäß", "gemaess", "binnen", "wegen", "während", "waehrend", "innerhalb",
                  "außerhalb", "ausserhalb", "entgegen", "zwischen", "neben", "hinter", "samt", "etwa", "rund",
                  "ca", "circa"}
# Einzahl, die immer als Verb gilt: Modalverben, starkes Praeteritum, hat/ist.
_VERB_EINZAHL = {"hat", "ist", "gab", "stand", "war", "wurde", "wird", "beschrieb", "enthielt", "ergab", "fand", "lag", "galt",
                 "bot", "nahm", "schrieb", "empfahl", "hielt", "wies", "muss", "soll", "kann", "darf", "will", "mag"}
# Was hinter dem finiten Verb steht: Artikel, Praeposition, Fuerwort ("stehen im", "zitieren die").
_NACH_VERB = (_EIN_DOKUMENT_ARTIKEL - {"laut", "gemäß", "gemaess"}) | {"in", "aus", "auf", "nach", "von", "zu", "zum", "zur", "für", "fuer", "mit",
                                      "bei", "beim", "an", "am", "über", "ueber", "unter", "es", "wir", "ihr", "sie",
                                      "er", "man", "sich", "ein", "eine", "einen", "einem", "einer", "eines", "da",
                                      "dort", "hier", "darin", "denn", "genau", "alle", "noch", "auch", "nicht"}


# Verben, die nach "welche" ohne Gefragtes einen Anschluss bilden ("Welche stehen im Datenblatt?").
_ANSCHLUSS_VERB = {"stehen", "steht", "sind", "ist", "liegen", "liegt", "kommen", "kommt", "finden", "findet",
                   "tauchen", "taucht", "erscheinen", "erscheint", "gelten", "gilt", "gehören", "gehoeren",
                   "gehört", "gehoert", "fehlen", "fehlt", "stecken", "steckt", "waren", "war", "standen", "stand"}


def _verbzahl(wort):
    """Nach der Endung: 'einzahl' ("-t", "-te"), 'mehrzahl' ("-en") oder None.
    Die Endungen tragen auch Nomen ("datenblatt", "normen", "berichte") - der
    Aufrufer verlangt deshalb ein passendes Wort dahinter."""
    if not wort or wort in _KEIN_VERB:
        return None
    if wort in ("sind", "waren") or wort.endswith("en"):
        return "mehrzahl"
    if wort.endswith("t") or wort.endswith("te"):
        return "einzahl"
    return None


def ist_frage_an_ein_dokument(frage):
    t = entkleiden(frage)
    m = _EIN_DOKUMENT_KOPF.match(t)
    if not m or _LISTE_IM_SATZ.search(m.group(2)):
        return False
    try:
        import kategorie as _kat
    except Exception:
        return False

    def einzahl(w):
        return _kat.ist_einzahl(w) or any(
            w.endswith(e) and (len(w) == len(e) or len(w) - len(e) >= 3) for e in _EIN_DOKUMENT_ALLGEMEIN)

    def dokumentwort(w):
        teil = w.rsplit("-", 1)[-1]      # "iso-normen" wie "normen"
        return einzahl(w) or bool(_kat._FRAGE_MUSTER.fullmatch(teil) or _BESTAND_OBJEKT.fullmatch(teil))

    def beiwort(w):
        return bool(re.search(r"[a-zäöüß]{2}(?:e|en|er|es|em)$", w)) and not dokumentwort(w)

    # Woerter mit Strich bleiben ganz: "ISO-Normen" ist ein Wort, kein Verb auf "-en".
    roh = re.findall(r"[0-9A-Za-zÄÖÜäöüß]+(?:-[0-9A-Za-zÄÖÜäöüß]+)*", m.group(2))
    woerter = [w.lower() for w in roh]
    gross = [w[:1].isupper() for w in roh]

    def verbstelle(i):
        """Steht an Stelle i das finite Verb? 'einzahl', 'mehrzahl' oder None.
        Nach der Endung nur, wenn ein Artikel, eine Praeposition oder ein
        Fuerwort folgt ("nennt das", "stehen im") - "datenblatt", "normen",
        "berichte" klein geschrieben sind Nomen."""
        if i >= len(woerter) or gross[i] or (i > 0 and woerter[i - 1] in _VOR_KEIN_VERB):
            return None
        if woerter[i] in _VERB_EINZAHL:
            return "einzahl"
        if i + 1 < len(woerter) and woerter[i + 1] in _NACH_VERB:
            return _verbzahl(woerter[i])
        # "gelten laut Datenblatt", "zitiert Musterfrau in der Dissertation": Ort hinter dem Verb,
        # davor hoechstens zwei grossgeschriebene Woerter (Name).
        k = i + 1
        while k < len(woerter) and k <= i + 2 and gross[k]:
            k += 1
        if k < len(woerter) and (k > i + 1 or woerter[k] == "laut") and ort_dokument(k):
            return _verbzahl(woerter[i])
        return None

    def ort_dokument(p):
        """"im Datenblatt", "laut Laufzettel", "in der Norm" ab Stelle p."""
        if woerter[p] == "laut" and p + 1 < len(woerter) and woerter[p + 1] in _EIN_DOKUMENT_DATIV:
            k = p + 2
        elif woerter[p] in ("im", "laut"):
            k = p + 1
        elif woerter[p] in _EIN_DOKUMENT_ORT and p + 1 < len(woerter) and woerter[p + 1] in _EIN_DOKUMENT_DATIV:
            k = p + 2
        else:
            return False
        for w in woerter[k:k + 3]:
            if einzahl(w):
                return True
            if not beiwort(w):
                return False
        return False

    was = m.group(1).lower() == "was"
    if not was:
        # Der Ort direkt hinter dem Gefragten: "Welche Kennwerte im Datenblatt?", auch ohne Verb.
        # Mit Dokumentart vorn ("Welche Normen im Handbuch?") oder einem Verb statt des Gefragten
        # ("Welche stehen im Datenblatt?") kann es ein Anschluss an eine Liste sein.
        for p in (1, 2):
            if p < len(woerter) and woerter[p] in ("im", "laut") + tuple(_EIN_DOKUMENT_ORT):
                if not dokumentwort(woerter[p - 1]) and woerter[p - 1] not in _ANSCHLUSS_VERB \
                        and ort_dokument(p):
                    return True
                break
    v = zahl = None
    # "Was enthaelt ...", "Welche [aktuellen] Normen nennt ...", "Welche Werte entgegen der Norm nennt ..."
    for i in ((0,) if was else range(1, 7)):
        zahl = verbstelle(i)
        if zahl:
            v = i
            break
    if v is None:
        return False
    if not was:
        kopf = ""                        # das Gefragte: bis zur ersten Praeposition, zum ersten Artikel
        for w in woerter[:v]:
            if w in _NACH_VERB or w in _KEIN_VERB:
                break
            kopf = w
        if einzahl(kopf) and kopf not in _kat.EINZAHL_WIE_MEHRZAHL:
            return False                 # "Welche Norm regelt ...": gefragt ist die Norm selbst
    for i in range(v + 1, len(woerter)):
        if not einzahl(woerter[i]):
            continue
        j = i - 1                        # "im aktuellen Datenblatt": bis zu zwei Beiwoerter zurueck
        while j > i - 3 and j > v and woerter[j] not in _EIN_DOKUMENT_ARTIKEL and beiwort(woerter[j]):
            j -= 1
        davor = woerter[j] if j > v else ""
        if davor not in _EIN_DOKUMENT_ARTIKEL:
            continue
        if zahl == "einzahl" or davor in ("im", "laut") or (
                davor in _EIN_DOKUMENT_DATIV and j - 1 > v and woerter[j - 1] in _EIN_DOKUMENT_ORT | {"laut"}):
            return True
    return False


def ist_inhaltsfrage(frage):
    """Inhaltsfrage trotz Bestandswort ("Was sagt die DVS 2213 zu ...",
    "Wie viele Seiten hat die Arbeit") - gehoert ans Dokument, nie in den Index."""
    t = (frage or "").strip()
    if re.search(r"\bwie\s*viele?\s+(?:seiten|abbildungen|bilder|tabellen|kapitel|formeln)\b", t, re.I):
        return True                      # Zaehlfrage ans Dokument, auch wenn "die Arbeit" dahinter steht
    if ist_frage_an_ein_dokument(t) or ist_ablauf_im_perfekt(t):
        return True
    return bool(_INHALTSFRAGE.search(t)) and not _LISTENFRAGE.match(t)


# Alles, was Leute um eine Frage herum setzen, wenn sie sie zitieren.
_HUELLE = "\"'`\u00b4\u201e\u201c\u201d\u00bb\u00ab\u201a\u2018\u2019"


def abgerissenes_ende_heilen(text, an_grenze=True):
    """Einen mitten im Verweis abgebrochenen Text sauber beenden.

    Bewusst eng: Nur wenn hinter der LETZTEN offenen eckigen Klammer
    kein Zeilenumbruch mehr steht und der Verweis dort wirklich
    angefangen, aber nicht geschlossen wurde. "Siehe den [Anhang] am
    Ende." bleibt unberuehrt.
    """
    if not text:
        return text
    i = text.rfind("[")
    if i < 0:
        return text
    schwanz = text[i:]
    if "\n" in schwanz:
        return text
    j = schwanz.find("]")
    if j < 0:
        offen = True                      # "[Betawerk, S. 1" - kein ]
    elif schwanz[j + 1:j + 2] == "(":
        offen = ")" not in schwanz[j + 1:]  # "[…](… " - keine )
    else:
        offen = False                     # "[Anhang] am Ende." - zu
    if not offen:
        return text
    if not an_grenze:
        # Ohne Laengengrenze war die Antwort nicht "zu lang", sie brach im Verweis ab.
        return (text[:i].rstrip() + " …\n\n*Die Antwort brach an dieser Stelle "
                "mitten in einem Verweis ab.*")
    return (text[:i].rstrip() + " …\n\n*Hier wurde die Antwort abgeschnitten, "
            "sie war zu lang. Frag gezielter nach dem fehlenden Teil.*")


def entkleiden(frage):
    """Anfuehrungszeichen und Leerraum um eine Frage herum abstreifen.

    Mehrfach, damit auch '"„Frage“"' sauber wird; hoechstens dreimal,
    damit kein Sonderfall eine Schleife dreht.
    """
    t = (frage or "").strip()
    for _ in range(3):
        neu = t.strip().strip(_HUELLE).strip()
        if neu == t:
            break
        t = neu
    return t


_GANZ_VOR = r"(?:ganze[nr]?|gesamte[nr]?|komplette[nr]?|vollst(?:ä|ae)ndige[nr]?)"
_GANZ_NACH = r"(?:alle|alles|ganz|gesamt|komplett|vollst(?:ä|ae)ndig)"
# Kurze Wuensche nach dem Bestand selbst, ohne Fragewort am Anfang oder ohne Objektwort.
_BESTAND_KURZWUNSCH = re.compile(
    r"^\s*(?:(?:(?:ich\s+(?:wollte|will|m(?:ö|oe)chte)\s+)?(?:nur\s+)?(?:bitte\s+)?(?:eine?|die|den)\s+)?"
    r"(?:" + _GANZ_VOR + r"\s+)?(?:bestandslisten?|bestands(?:ü|ue)bersicht(?:en)?|katalog)"
    r"|was\s+(?:haben\s+wir|habt\s+ihr|hast\s+du|gibt\s+es|ist|liegt)\s+(?:(?:denn|so|alles|eigentlich)\s+){0,3}"
    r"(?:im|in\s+(?:dem|unserem|eurem|deinem))\s+katalog)"
    r"(?:\s*,?\s*(?:bitte|" + _GANZ_NACH + r"))*\s*[?.!]*\s*$", re.I)
# "die ganze Liste" nennt keinen Bestand - nur direkt nach einer Bestandsliste ein Bestandswunsch.
_GANZE_LISTE = re.compile(r"^\s*(?:bitte\s+)?(?:die\s+)?" + _GANZ_VOR + r"\s+(?:liste|(?:ü|ue)bersicht)"
                          r"(?:\s*,?\s*bitte)?\s*[?.!]*\s*$", re.I)


def ist_bestand_kurzwunsch(frage):
    """"Bestandslisten bitte", "Katalog", "Was haben wir im Katalog?" - die Uebersicht, kein Dokument."""
    return bool(_BESTAND_KURZWUNSCH.match(entkleiden(frage)))


def ist_ganze_liste(frage):
    return bool(_GANZE_LISTE.match(entkleiden(frage)))


def will_ganzen_bestand(frage):
    """"alle", "ganze", "komplett" im kurzen Wunsch: die ungefilterte Uebersicht, nicht die vorige Auswahl."""
    return bool(re.search(r"\b(?:" + _GANZ_VOR + "|" + _GANZ_NACH + r")\b", entkleiden(frage), re.I))


# "zum Thema X", "Thema X", "und zu X" - nur als Anschluss an eine Bestandsliste ein Themenwunsch.
_THEMEN_ANSCHLUSS = re.compile(
    r"^\s*(?:und\s+)?(?:(?:zu[mr]?|(?:ü|ue)ber)\s+)?(?:(?:dem|das)\s+)?thema\s+(\S.*)$"
    r"|^\s*(?:und|oder)\s+(?:zu[mr]?|(?:ü|ue)ber)\s+(?:(?:den|dem|der)\s+)?(\S.*)$", re.I)
# Wer so anfaengt, nennt kein Thema ("das Thema ist ...", "Thema verfehlt", "Thema der Arbeit", "zu dem Dokument von ...").
_KEIN_THEMA_ANFANG = {"ist", "war", "sind", "waren", "wird", "passt", "stimmt", "verfehlt", "nicht",
                      "der", "die", "das", "des", "dem", "den", "ein", "eine", "einer", "einem", "eines",
                      "dieser", "diese", "dieses", "diesem", "diesen", "von", "vom", "thema", "themen"}
# Besitzwoerter zeigen auf das Gespraech, nicht auf ein Thema ("und zu meinen Fragen", "und zu deiner Antwort").
_BESITZWORT = re.compile(r"^(?:mein|dein|sein|ihr|unser|eue?r)(?:e[mnrs]?)?$")
# Teile eines Dokuments sind kein Thema ("und zu Seite 5", "und zur Zusammenfassung").
_DOKUMENTTEIL = {"seite", "seiten", "s", "bild", "bilder", "abbildung", "abbildungen", "abb",
                 "zusammenfassung", "tabelle", "kapitel", "abschnitt", "anhang", "dokument", "dokuments",
                 "datei", "arbeit", "diagramm", "grafik", "foto", "bildern", "tabellen", "kapiteln",
                 "abschnitte", "abschnitten", "diagramme", "diagrammen", "grafiken", "fotos"}


def ist_themen_anschluss(frage):
    f = _thema_doppelpunkt(entkleiden(frage))
    m = _THEMEN_ANSCHLUSS.match(f)
    if len(f.split()) > 6 or not m or not _stichwort_aus(f):
        return False
    woerter = [w.lower() for w in re.findall(r"[\wÄÖÜäöüß-]+", m.group(1) or m.group(2) or "")]
    return bool(woerter) and woerter[0] not in _KEIN_THEMA_ANFANG and not _BESITZWORT.match(woerter[0]) \
        and bool(re.search(r"[^\W\d_]", woerter[0])) and not (set(woerter) & _DOKUMENTTEIL)


def _thema_doppelpunkt(frage):
    """"Thema: Kosten" wie "Thema Kosten"."""
    return re.sub(r"\b(thema)\s*:\s*", r"\1 ", frage or "", flags=re.I)


def hat_bestandsfilter(frage):
    """Grenzt die Bestandsfrage ein - nach Art, Kategorie, Thema oder Name?"""
    try:
        import bestand as _b
        if _b.gefragte_art(frage)[0]:
            return True
    except Exception:
        pass
    try:
        import kategorie as _kat
        if _kat.gefragte(frage)[0]:
            return True
    except Exception:
        pass
    return bool(_stichwort_aus(frage) or _entitaet_aus(frage))


def ist_bestandsfrage_unscharf(text):
    t = entkleiden(text)
    text = t          # auch die Pruefungen weiter unten sehen die blanke Frage
    if _BESTAND_KURZWUNSCH.match(t):
        return True
    if ist_inhaltsfrage(t) or art_mit_auftragsbezug(t):
        return False
    if ist_bildwunsch(t):
        return False
    if re.match(r"^\s*(?:ok(?:ay)?\.?\s*|gut\.?\s*|und\s+)?(?:was|welche\w*)\s+(?:gibt\s+es|habt\s+ihr|haben\s+wir|hast\s+du|liegt|liegen|existier\w+)\b",
                t, re.I) and (_stichwort_aus(t)
                              or _entitaet_aus(t, streng=True)):
        return True           # "Was gibt es zum Thema X" = Liste zum Thema (README-Zusage)
    if _ist_bestandsfrage(text):
        return True
    if not re.match(r"^\s*(?:was|welche[rsn]?|wie\s*viele?|zeig|liste|gibt|alle|nenn)\w*\b", t, re.I):
        return False
    # "Zeig mir alle Pruefungskataloge" / "alle Normen" - Kategorie gefragt = Index
    try:
        import kategorie as _kat
        if _kat.gefragte(t)[0] and not re.search(r"\b(?:zum\s+thema|was\s+(?:steht|sagt|ist))\b", t, re.I):
            return True
    except Exception:
        pass
    if re.search(r"\bzum\s+thema\b|\b(?:ü|ue)ber\s+\w{4,}", t, re.I):
        return False          # Themenfrage - kein Index
    import difflib
    for w in re.findall(r"[A-Za-zÄÖÜäöüß]{5,}", t):
        wl = w.lower()
        for k in _BESTAND_KERNWOERTER:
            if difflib.SequenceMatcher(None, wl, k).ratio() >= 0.7 and abs(len(wl) - len(k)) <= 2:
                return True
    return False


def ist_faden_raus(text):
    return bool(_FADEN_RAUS.search(text or ""))


def _ist_folgefrage(text):
    """Streng: kurz UND ohne eigenen Gegenstand.

    Die Laengengrenze allein reicht nicht - "Was ist Pultrusion?" ist kurz
    und trotzdem vollstaendig. Umgekehrt reicht ein Rueckverweis allein
    auch nicht: "Welche Normen gelten dafuer bei Klebeverbindungen?" traegt
    seinen Gegenstand mit. Deshalb beides zusammen.
    """
    if len(text) > KURZ:
        return False
    if _BEZUG_AUF_ANTWORT.search(text):
        return True
    if not (_RUECKVERWEIS.search(text) or _FOLGE_START.match(text)):
        return False
    # Traegt die Frage einen eigenen Gegenstand? Ein grosser Anteil
    # Grosschreibung deutet auf Fachbegriffe (Deutsch schreibt Substantive
    # gross). Bei zwei oder mehr eigenstaendigen Substantiven gehen wir von
    # einer vollstaendigen Frage aus.
    woerter = re.findall(r"\b[A-ZÄÖÜ][a-zäöüß]{3,}", text)
    unspezifisch = {"Dokument", "Dokumente", "Unterlagen", "Quelle",
                    "Quellen", "Antwort", "Frage", "Thema", "Beispiel",
                    "Stelle", "Seite", "Zusammenfassung", "Kannst", "Kann",
                    "Was", "Wie", "Welche", "Warum", "Woher", "Gibt"}
    eigene = [w for w in woerter if w not in unspezifisch]
    return len(eigene) < 2


def vergleichsteile(text):
    """Die beiden Seiten eines Vergleichs herausloesen.

    Nur wenn sich sauber zwei Seiten ergeben, wird der Fall als Vergleich
    behandelt. "Was ist besser?" ohne genannte Seiten ist keiner.
    """
    m = re.search(
        r"(?:unterschied(?:e)?\s+zwischen|vergleich(?:e|en)?\s+(?:von|zwischen))"
        r"\s+(.{2,70}?)\s+(?:und|oder|gegenueber|gegenüber|vs\.?|versus)\s+(.{2,70}?)"
        r"\s*[\?\.,;]?\s*$", text, re.I)
    if m:
        return _saubern(m.group(1)), _saubern(m.group(2))
    m = re.search(r"^(.{2,70}?)\s+(?:gegenueber|gegenüber|versus|vs\.?)\s+(.{2,70}?)"
                  r"\s*[\?\.,;]?\s*$", text, re.I)
    if m:
        return _saubern(m.group(1)), _saubern(m.group(2))
    m = re.search(r"vergleich(?:e|en|t)?\s+(?:mir\s+)?(?:bitte\s+)?(?:die\s+|den\s+|das\s+)?"
                  r"(.{2,70}?)\s+(?:und|mit)\s+(.{2,70}?)\s*[\?\.,;]?\s*$", text, re.I)
    if m:
        return _saubern(m.group(1)), _saubern(m.group(2))
    return None


def _saubern(teil):
    teil = re.sub(r"^\s*(dem|der|des|den|das|die|einem|einer|eines|von)\s+",
                  "", teil.strip(), flags=re.I)
    return teil.strip(" ?.,;:")


# ----------------------------------------------------------- Anreicherung

# Wortgeruest, das bei der Suche nur stoert. Es traegt keine Fachbedeutung,
# zieht die Suche aber in Richtung Methodik-Fliesstext.
_GERUEST = re.compile(
    r"\b(wie|was|welche[rsnm]?|warum|wieso|weshalb|wann|wo|wer|womit|wodurch|"
    r"vergleicht?|vergleiche[nt]?|verhaelt|verhält|unterscheide[nt]?|"
    r"unterschied(?:e)?|kannst|kann|koennen|können|du|mir|man|sich|ist|sind|"
    r"wird|werden|hat|haben|denn|eigentlich|bitte|mal|zwischen|"
    r"erklaer(?:e|st)?|erklär(?:e|st)?|nenne?|sage?|zeige?|gib|"
    r"der|die|das|dem|den|des|ein|eine|einer|einem|eines|"
    r"und|oder|mit|von|vom|zum|zur|bei|fuer|für|auf|in|im|an|als|"
    r"bezug|hinsicht|hinsichtlich|bezueglich|bezüglich)\b", re.I)


def such_verdichten(frage):
    """Das Fragegeruest abwerfen und die Fachbegriffe uebriglassen.

    Aus "wie vergleicht man die Haertungstemperatur bei der Warmhaertung
    mit der Anspringtemperatur?" wird "Haertungstemperatur Warmhaertung
    Anspringtemperatur".

    Rueckgabe: der verdichtete Text - oder None, wenn zu wenig uebrig
    bleibt. Lieber die Originalfrage als eine Suche nach zwei Wortresten.
    """
    if not frage:
        return None
    ohne = _GERUEST.sub(" ", frage)
    ohne = re.sub(r"[?!.,;:()\[\]\"'„“]", " ", ohne)
    woerter = [w for w in ohne.split() if len(w) >= 4]
    # Reihenfolge erhalten, Doppelte entfernen
    gesehen, kern = set(), []
    for w in woerter:
        if w.lower() not in gesehen:
            gesehen.add(w.lower())
            kern.append(w)
    if len(kern) < 2:
        return None
    verdichtet = " ".join(kern)
    # Wenn kaum etwas wegfaellt, bringt das Verdichten nichts.
    if len(verdichtet) > 0.8 * len(frage):
        return None
    return verdichtet


def ist_verfahrensfrage(frage):
    """Fragt sie nach einem Verhaeltnis statt nach einem Fakt?

    Diese Formulierungen zielen auf Methodik ("wie vergleicht man",
    "wie verhaelt sich X zu Y") und finden dadurch Fliesstext statt der
    Tabelle, in der die Antwort steht.
    """
    t = (frage or "").lower()
    return bool(re.search(
        r"(wie\s+(?:vergleicht|verhaelt|verhält|unterscheide[nt]|"
        r"berechnet|ermittelt|bestimmt|misst|prueft|prüft)\s+man|"
        r"wie\s+(?:verhaelt|verhält)\s+sich|"
        r"in\s+welchem\s+verhaeltnis|in\s+welchem\s+verhältnis|"
        r"wie\s+haengt|wie\s+hängt|"
        r"welchen\s+(?:einfluss|zusammenhang)|"
        r"wie\s+wirkt\s+sich)", t))


def anreichern(frage, gegenstand):
    """Aus "Fasse das zusammen" wird eine Frage, die etwas findet.

    Angezeigt bekommt der Nutzer weiterhin seine eigene Frage - nur die
    SUCHE bekommt den ergaenzten Text. Deshalb darf hier ruhig etwas
    stehen, das sich sperrig liest.
    """
    if not gegenstand:
        return frage
    gegenstand = gegenstand.strip().rstrip("?.! ")
    # Fragewoerter aus dem Gegenstand entfernen - gesucht wird nach dem
    # Thema, nicht nach der Frageform.
    kern = re.sub(r"^\s*(was|wie|welche[rsnm]?|warum|wieso|weshalb|wann|wo|"
                  r"wer|womit|wodurch|kannst\s+du|kannst\s+du\s+mir|"
                  r"koennen\s+sie|können\s+sie|gib\s+mir|nenne?\s+mir|"
                  r"erklaer(?:e|st)?\s+mir|erklär(?:e|st)?\s+mir)\b\s*",
                  "", gegenstand, flags=re.I).strip()
    kern = re.sub(r"^\s*(ist|sind|gibt\s+es|bedeutet|heisst|heißt)\b\s*",
                  "", kern, flags=re.I).strip()
    if not kern:
        kern = gegenstand
    return "%s (Zusammenhang: %s)" % (frage.strip(), kern)


# ------------------------------------------------------ Bestandsauskunft

def bestandsauskunft(frage, titel, bereich=None, vorher=None, zusatz=None):
    """Auskunft ueber den eigenen Bestand - ohne Umweg ueber das Modell.

    Das ist keine KI-Aufgabe, sondern eine Abfrage. Fuer jeden neuen
    Nutzer ist es aber die allererste Frage, und heute kann die Anlage sie
    nicht beantworten: Sie kennt nur den Inhalt einzelner Textstellen,
    nicht ihren eigenen Bestand.

    Rueckgabe: fertiger Antworttext (Markdown) oder None, wenn sich nichts
    Sinnvolles sagen laesst.
    """
    if not titel:
        return None
    import collections as _c
    namen_alle = [t for t in titel if t]
    je_titel = _c.Counter(_titel_saubern(t) for t in namen_alle)
    sauber = sorted(je_titel)
    if not sauber:
        return None
    anzahl = len(namen_alle)
    kunde = kunde_der_auftragsfrage(frage, namen_alle)
    if kunde:
        antwort = _auftraege_des_kunden(kunde, namen_alle, bereich, zusatz)
        if antwort:
            return antwort

    # Folgefrage-Verfeinerung + Art/Thema kombinieren:
    #   "Nur Dissertationen" nach "... ueber Spritzgiessen" meint
    #   Dissertationen ZUM Thema Spritzgiessen. Fehlende Art/Thema aus der
    #   vorigen Bestandsfrage uebernehmen und BEIDES kombinieren, statt dass
    #   die Art allein die ganze Liste zurueckgibt.
    # Zwei Herkuenfte, die verschieden ernst zu nehmen sind: Ein
    #   Stichwort aus "zum Thema X" hat jemand so gemeint. Ein Eigenname
    #   aus "von/mit/bei X" ist GERATEN - "von Februar", "mit Bildern",
    #   "von Becker". Trifft ein geratener nichts, darf daraus kein
    #   "nichts" werden. Einmal hier bestimmt, zweimal gebraucht.
    stichwort = _stichwort_aus(frage)
    geraten = None if stichwort else _entitaet_aus(frage)
    stichwort = stichwort or geraten
    try:
        import bestand as _b
        _art = _b.gefragte_art(frage)[0]
        _stich = stichwort
        _stich_geraten = bool(geraten)
        if vorher:
            for _vf in ([vorher] if isinstance(vorher, str) else vorher):
                if not _art:
                    _art = _b.gefragte_art(_vf)[0]
                if not _stich:
                    _stich = _stichwort_aus(_vf)
                    if not _stich:
                        _stich = _entitaet_aus(_vf)
                        _stich_geraten = bool(_stich)
                if _art and _stich:
                    break
        if _art and _stich:
            _kombi = _treffer_im_katalog(_stich, _b.nach_art(sauber, _art),
                                         bereich, gattung=_b.ARTEN[_art],
                                         je_titel=je_titel, zusatz=zusatz)
            if _kombi:
                return _kombi
            if not _stich_geraten:
                return ("Ich finde %s keine **%s** zum Thema **%s**. Frag "
                        "nach allen %s oder mit einem anderen Stichwort."
                        % ("in diesem Arbeitsbereich" if bereich
                           else "im Bestand", _b.ARTEN[_art][1], _stich,
                           _b.ARTEN[_art][1]))
            _nur_art = _liste_nach_art(frage, sauber, bereich, zusatz,
                                       None, je_titel=je_titel)
            if _nur_art:
                if "| [" in _nur_art:
                    return ("Zu **%s** passt kein Titel und kein Thema — "
                            "deshalb stehen hier alle **%s**.\n\n%s"
                            % (_stich, _b.ARTEN[_art][1], _nur_art))
                # Gibt es die Art hier gar nicht, wird aus beiden Saetzen einer.
                _vorn = ("Ich finde %s keine **%s**."
                         % ("in diesem Arbeitsbereich" if bereich
                            else "im Bestand", _b.ARTEN[_art][1]))
                if _nur_art.startswith(_vorn):
                    return (_vorn[:-1] + ", also auch keine zu **%s**."
                            % _stich + _nur_art[len(_vorn):])
                return ("Zu **%s** finde ich nichts. %s"
                        % (_stich, _nur_art))
    except Exception:
        pass

    # Fragt jemand nach einer ART? Dann die Liste danach filtern und mit
    #   Titeln beantworten - aus dem Verzeichnis, nicht aus Textstellen.
    #   z.B. auf die Bitte "nenne mir alle Namen und deren Titel auf".
    antwort = _liste_nach_art(frage, sauber, bereich, zusatz, stichwort,
                              je_titel=je_titel)
    if antwort:
        return antwort

    # Sucht die Frage nach einem Stichwort? Dann nur passende Titel zeigen.
    if stichwort:
        # Erst im Katalog suchen - Titel UND Schlagworte, deutsch wie
        #   englisch. Vorher wurden nur die DATEINAMEN durchsucht, und bei
        #   Namen wie "DS-00-000" oder "0000000" findet das nie etwas.
        aus_katalog = _treffer_im_katalog(stichwort, sauber, bereich,
                                          je_titel=je_titel, zusatz=zusatz)
        if aus_katalog:
            return aus_katalog
        _gruppen = _stichwort_gruppen(stichwort)
        _st = [[_wortstamm(x) or x for x in g] for g in _gruppen]
        passend = [t for t in sauber if _gruppe_trifft(_gruppen, _st, t)]
        if passend:
            _dok = sum(je_titel.get(x, 0) for x in passend)
            kopf = (("**%s zu „%s“ %s**"
                     % (_dokumente(_dok), stichwort,
                        "in diesem Arbeitsbereich" if bereich else "im Bestand"))
                    + _titelfaltung(_dok, passend, je_titel))
            return (kopf + "\n\n" + _liste(passend, zusatz)
                    + "\n\n*Gefunden über die Kennung.*" + _fussnote(anzahl))
        if not geraten:
            _vt = _volltext_zusatz(stichwort, sauber)
            if not _vt:
                # Den leeren Volltext nur nennen, wenn wirklich gesucht wurde.
                _vt = ((" Auch im Volltext kommt das Wort nicht vor." if _vt == "" else "")
                       + " Eine inhaltliche Frage mit einem verwandten Fachbegriff "
                         "kann trotzdem Stellen finden.")
            return ("Zu **%s** passt%s kein Titel, keine Kennung und kein Thema.%s"
                    % (stichwort, " in diesem Arbeitsbereich" if bereich else "", _vt))
        vorspann = ("Zu **%s** passt kein Titel und kein Thema — deshalb "
                    "folgt die ganze Liste%s.\n\n"
                    % (stichwort, " dieses Arbeitsbereichs" if bereich else ""))
    else:
        vorspann = ""

    kopf = vorspann + ("%s **%s**." % (
        ("Im Arbeitsbereich" if bereich else "Im ganzen Bestand")
        + (" liegt" if anzahl == 1 else " liegen"), _dokumente(anzahl)))
    kopf += _titelfaltung(anzahl, sauber, je_titel)
    # Gruppen erst zeigen, wenn die blosse Liste unuebersichtlich wird -
    # bei neun Dokumenten steht die Aufteilung sonst direkt ueber einer
    # Liste, die sie ohnehin zeigt.
    gruppen = _gruppieren(sauber, je_titel) if len(sauber) >= 15 else []
    if gruppen:
        zeilen = ["- **%s** — %d" % (name, n) for name, n in gruppen]
        kopf += "\n\n" + "\n".join(zeilen)
    if len(sauber) <= 60:
        try:
            import bestand as _bst
            _bst.nachtragen(sauber)
        except Exception:
            pass
        return kopf + "\n\n" + _liste(sauber, zusatz)
    # Bei grossen Bestaenden hilft eine angeschnittene Liste niemandem: Die
    # ersten vierzig Titel der Fremdliteratur heissen "0000000" und sagen
    # gar nichts. Dann lieber nur die Aufteilung zeigen und nach einem
    # Stichwort fragen.
    return (kopf + "\n\nFür eine vollständige Liste sind es zu viele. "
            "Frag nach einem Stichwort, etwa *„Welche Dokumente haben wir "
            "zum Thema Kleben?“*")


def _dokumente(n):
    """'1 Dokument', '5 Dokumente'."""
    return "%d Dokument%s" % (n, "" if n == 1 else "e")



def _wie_kategorie(kat, name):
    """Traegt der Dateiname selbst den Kategoriebegriff?

    Verglichen wird ueber den gemeinsamen Wortanfang, weil die
    Kategorie laenger ist als das Wort im Namen
    ("Geheimhaltungsvereinbarung" gegen "Geheimhaltung"). Kurze
    Kategoriewoerter (unter fuenf Zeichen) bleiben aussen vor - "Norm"
    traefe sonst jedes "normal".
    """
    teile = [_flach(x) for x in re.split(r"[/\s]+", kat or "") if x]
    teile = [x for x in teile if len(x) >= 5]
    if not teile:
        return False
    worte = [w for w in re.split(r"[^0-9a-z]+", _flach_mit_fugen(name)) if w]
    for k in teile:
        for w in worte:
            if len(w) < 5:
                continue
            kurz, lang = (w, k) if len(w) <= len(k) else (k, w)
            if lang.startswith(kurz):
                return True
    return False


def _liste_nach_art(frage, namen, bereich=None, zusatz=None,
                    eingrenzung=None, je_titel=None):
    """Bestandsliste einer Art - mit Titel, Verfasser und Jahr.

    Gibt None zurueck, wenn keine Art gefragt ist; dann greift die
    allgemeine Auskunft weiter unten.

    Kennt der Katalog mehr, als HIER liegt, sagt die Antwort das - sonst
      haelt jemand die Liste fuer den ganzen Bestand.
    """
    try:
        import bestand
    except Exception:
        return None
    kennzeichen, wort = bestand.gefragte_art(frage or "")
    wo = "in diesem Arbeitsbereich" if bereich else "im Bestand"

    def _enger(liste):
        if not eingrenzung:
            return liste
        g = _stichwort_gruppen(eingrenzung)
        st = [[_wortstamm(x) or x for x in gr] for gr in g]
        enger = [n for n in liste if _gruppe_trifft(g, st, n)]
        if enger:
            return enger
        try:
            aus_kat = [n for n, _a, _g in _katalog_treffer(eingrenzung, liste)]
        except Exception:
            return []
        return aus_kat if 0 < len(aus_kat) < len(liste) else []

    def _zu():
        return (" zu „%s“" % eingrenzung) if eingrenzung else ""

    def _dok(liste):
        """Dokumente, nicht Titel - siehe _titelfaltung."""
        return (sum(je_titel.get(x, 0) for x in liste)
                if je_titel else len(liste))

    def _faltung(liste):
        return (_titelfaltung(_dok(liste), liste, je_titel)
                if je_titel else "")
    if not kennzeichen:
        # Kategorie aus der Aufnahme (Norm/Richtlinie, Pruefungskatalog, Handbuch ...)
        try:
            import kategorie as _kat
            kat, kwort = _kat.gefragte(frage or "")
        except Exception:
            kat = None
        if not kat:
            return None
        try:
            bestand.nachtragen(list(namen)[:60])
        except Exception:
            pass
        _eingeordnet = set(bestand.nach_kategorie(namen, kat))
        _ueber_titel = sorted(n for n in namen
                              if n not in _eingeordnet
                              and _wie_kategorie(kat, n))
        _alle_kat = sorted(_eingeordnet | set(_ueber_titel))
        passend = _enger(_alle_kat)
        _beiseite = ""
        _ueber_titel_satz = ""

        def _titelhinweis(liste):
            n = len([x for x in liste if x in set(_ueber_titel)])
            return ("\n\n*%d davon stehen im Katalog unter einer anderen "
                    "Kategorie und wurden über die Kennung gefunden.*"
                    % n) if n else ""

        if _ueber_titel and passend:
            _ueber_titel_satz = _titelhinweis(passend)
        if not passend and eingrenzung and len(_alle_kat) > 60:
            return ("Zu „%s“ finde ich %s nichts in der Kategorie **%s**. "
                    "Sie umfasst **%d** Dokumente — versuch ein anderes "
                    "Stichwort."
                    % (eingrenzung, wo, kat, _dok(_alle_kat)))
        if not passend and eingrenzung and _alle_kat:
            _beiseite = ("\n\nZu „%s“ finde ich in dieser Liste nichts — "
                         "deshalb steht sie hier vollständig." % eingrenzung)
            passend = _alle_kat
            eingrenzung = None
            _ueber_titel_satz = _titelhinweis(passend)
        if not passend:
            vorhanden = {}
            for n in namen:
                k = (bestand.angaben(n) or {}).get("kategorie")
                if k:
                    vorhanden[k] = vorhanden.get(k, 0) + 1
            return ("Ich finde %s nichts in der Kategorie **%s**. Vorhandene Kategorien: %s."
                    % (wo, kat, ", ".join("%s (%d)" % kv for kv in sorted(vorhanden.items(), key=lambda x: -x[1])) or "noch keine erfasst"))
        return ("**%s — %s %s%s**%s%s%s\n\n%s"
                % (kat, _dokumente(_dok(passend)), wo, _zu(),
                   _faltung(passend), _ueber_titel_satz, _beiseite,
                   _liste(passend, zusatz)))

    _alle_art = sorted(bestand.nach_art(namen, kennzeichen))
    passend = _enger(_alle_art)
    einzahl, mehrzahl = bestand.ARTEN[kennzeichen]
    _beiseite = ""
    if not passend and eingrenzung and len(_alle_art) > 60:
        return ("Zu „%s“ finde ich %s keine **%s**. Insgesamt sind es "
                "**%d** %s — versuch ein anderes Stichwort."
                % (eingrenzung, wo, mehrzahl, _dok(_alle_art), mehrzahl))
    if not passend and eingrenzung and _alle_art:
        _beiseite = ("\n\nZu „%s“ finde ich in dieser Liste nichts — "
                     "deshalb steht sie hier vollständig." % eingrenzung)
        passend = _alle_art
        eingrenzung = None
    if not passend:
        _k = bestand.wie_viele_im_katalog(kennzeichen)
        return ("Ich finde %s keine **%s**.%s"
                % (wo, mehrzahl,
                   (" Im Katalog stehen %d, hier liegt aber keine davon als "
                    "Datei vor." % _k) if _k else ""))

    im_katalog = bestand.wie_viele_im_katalog(kennzeichen)
    _n = _dok(passend)
    kopf = ("**%d %s %s%s**%s%s"
            % (_n, einzahl if _n == 1 else mehrzahl, wo, _zu(),
               _faltung(passend), _beiseite))
    if im_katalog and im_katalog > len(passend):
        kopf += ("\n\n*Der Katalog nennt insgesamt **%d** %s; nicht alle "
                 "liegen hier als Datei vor.*" % (im_katalog, mehrzahl))

    # Katalog vor Modell - aber Leerstellen fuellt das Modell: Fehlt der
    #   Eintrag (frische Anlage ohne Katalog, Fremddokument), liest das
    #   kleine Modell Titel/Verfasser/Jahr vom Deckblatt und traegt sie ein.
    try:
        bestand.nachtragen(passend)
    except Exception:
        pass
    # Dieselbe Indextabelle wie ueberall, samt Legende fuer °, — und *.
    fuss = ""
    if any((bestand.angaben(n) or {}).get("band") for n in passend):
        fuss += ("\n\n*Die Reihenangabe (Band, Heft, Nummer) stammt vom Deckblatt "
                 "oder aus dem Impressum.*")
    return kopf + "\n\n" + _liste(passend, zusatz) + fuss


def _wortstamm(t):
    """'Spritzgiessen' -> 'spritzgiess', 'Kleben' -> 'kleb' (fuer Katalog und Wortverzeichnis)."""
    t = (t or "").lower().replace("ß", "ss")
    t = re.sub(r"(verfahren|prozesse?s?|techniken?|technik|ungen|ung|ens?|es|er|en|e|s)$", "", t)
    return t if len(t) >= 4 else ""


def _volltext_zusatz(stichwort, namen, ausser=()):
    raus = {_titel_saubern(a).lower() for a in ausser}
    gefunden = _volltext_treffer(stichwort, namen)
    if gefunden is None:
        return None
    treffer = [n for n in gefunden if n.lower() not in raus]
    if not treffer:
        return ""
    from urllib.parse import quote
    liste = ", ".join("[%s](/pdf/%s)" % (n, quote(n, safe="")) for n in treffer[:12])
    if len(treffer) > 12:
        liste += " … (%d weitere)" % (len(treffer) - 12)
    return ("\n\n*Im Volltext von %d weiteren Dokument%s steht „%s“: %s. "
            "Stell eine inhaltliche Frage dazu, dann zeige ich die Stellen.*"
            % (len(treffer), "" if len(treffer) == 1 else "en", stichwort, liste))


def _entitaet_aus(frage, streng=False):
    """Den Eigennamen aus "... fuer Gammawerk" / "... mit Deltawerk" ziehen.

    Bewusst eng: nur grossgeschriebene Woerter am SATZENDE, hoechstens
    vier, danach hoechstens zwei kleingeschriebene ("... mit Deltawerk
    gemacht"). Eine Zahl beendet den Treffer - "im Angebot fuer Auftrag
    999999" ist eine Inhaltsfrage und gehoert nicht hierher. Diese
    Funktion wird deshalb NICHT in einordnen() benutzt, sondern nur in
    der Bestandsauskunft: sie darf die Einordnung einer Frage nicht
    verschieben.
    """
    frage = entkleiden(frage)
    nachlauf = "" if streng else r"(?:\s+[a-zäöüß]+){0,2}"
    m = re.search(r"\b(?:f(?:ü|ue)r|mit|bei|von)\s+"
                  r"((?:[A-ZÄÖÜ][\wÄÖÜäöüß&.\-]*)"
                  r"(?:[\s\-]+[A-ZÄÖÜ][\wÄÖÜäöüß&.\-]*){0,3})"
                  + nachlauf + r"\s*[\?\.!,;]?\s*$",
                  frage or "")
    if not m:
        return None
    wort = re.sub(r"\s+", " ", m.group(1)).strip(" .,;")
    return wort if len(wort) >= 3 else None


_FRAGE_FUELLWORT = frozenset("""
auftrag auftrags auftraege auftraegen auftragsnummer
vorgang vorgangs vorgaenge vorgaengen vorgangsnummer nummer nr
projekt projekts projekte projekten
unterlage unterlagen dokument dokumente dokumenten akte akten
datei dateien bei fuer mit von vom dem der die das den des
und oder im in zum zur zu alle allen aller unsere unserer unser
""".split())


def _stichwort_gruppen(stichwort):
    """Ein Stichwort in UND-Gruppen zerlegen.

    Die Trennung bleibt zweistufig, damit die bisherige Bedeutung
    erhalten bleibt: "oder", "und", Komma und Schraegstrich trennen
    weiterhin ODER-Gruppen; NEU ist, dass Leerzeichen innerhalb einer
    Gruppe UND bedeuten. "470117 Betawerk" trifft nur noch,
    wenn alle drei vorkommen - "Kleben oder Schweissen" weiterhin,
    wenn eines vorkommt.

    Fuellwoerter fliegen raus, sonst scheitert jede Gruppe an "bei"
    oder "Auftrag". Bleibt dabei nichts uebrig, gilt der Teil als
    Ganzes - lieber zu grob als gar kein Treffer.
    """
    w = (stichwort or "").strip().lower()
    if not w:
        return []
    gruppen = []
    for teil in re.split(r"\s+oder\s+|\s+und\s+|\s*[,/]\s*", w):
        teil = teil.strip()
        if len(teil) < 3:
            continue
        kern = [x for x in teil.split()
                if _flach(x) not in _FRAGE_FUELLWORT
                and (len(x) >= 2 or x.isdigit())]
        gruppen.append(kern or [teil])
    return gruppen or [[w]]


def _flach_mit_fugen(text):
    """Wie _flach, aber die Trennzeichen bleiben - fuer die Wortliste."""
    t = (text or "").lower()
    for alt, neu in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        t = t.replace(alt, neu)
    return t


def _gruppe_trifft(gruppen, staemme, text):
    """Trifft eine der UND-Gruppen diesen Text?
    """
    return _gruppe_trifft_vor(gruppen, staemme, _flach(text), _worte_von(text))


def _worte_von(text):
    return [w for w in re.split(r"[^0-9a-z]+", _flach_mit_fugen(text)) if w]


def _gruppe_trifft_vor(gruppen, staemme, flach, worte):
    """_gruppe_trifft mit vorab gefaltetem Text (katalog_punkte faltet je Feld einmal)."""
    def _eins(x):
        xf = _flach(x)
        if not xf:
            return False
        if len(xf) <= 4:
            return any(w == xf or w.startswith(xf) for w in worte)
        return xf in flach

    for satz in (gruppen, staemme):
        for g in satz:
            if g and all(_eins(x) for x in g):
                return True
    return False


def _katalog_treffer(stichwort, namen):
    """[(name, angaben, grund)] fuer ein Stichwort - Titel, Themen, Methoden,
    Gebiet, Kurzfassung; wortgenau oder ueber den Wortstamm."""
    try:
        import bestand
    except Exception:
        return []
    w = (stichwort or "").strip().lower()
    if len(w) < 3:
        return []
    gruppen = _stichwort_gruppen(w)
    if not gruppen:
        return []
    staemme = [[_wortstamm(x) or x for x in g] for g in gruppen]

    def _trifft(text):
        return _gruppe_trifft(gruppen, staemme, text)
    treffer = []
    for n in namen:
        a = bestand.angaben(n) or {}
        grund = None
        if a.get("titel") and _trifft(a["titel"]):
            grund = "Titel"
        elif _trifft(n):
            grund = "Kennung"
        elif not a:
            continue
        else:
            passende = [s for s in (a.get("schlagworte") or []) + (a.get("themen") or []) + (a.get("methoden") or [])
                        + [x for x in (a.get("teilgebiet"), a.get("gebiet")) if x]
                        if _trifft(s)]
            if passende:
                grund = "Thema: " + ", ".join(passende[:3])
            elif _trifft(a.get("kurzfassung")):
                grund = "Kurzfassung"
        if grund:
            treffer.append((n, a, grund))
    return treffer


def _volltext_treffer(stichwort, namen):
    """Dokumente mit dem Wort (oder seinem Stamm) im Volltext; None, wenn nicht gesucht werden konnte."""
    try:
        import wortverzeichnis as _wv
    except Exception:
        return None
    gefunden, gesucht = set(), False
    for w in {stichwort, _wortstamm(stichwort)}:
        if not w or len(w) < 4:
            continue
        try:
            r = _wv.arbeiten_mit(w)
        except Exception:
            r = None
        if r is not None:
            gesucht = True
        for x in (r or []):
            gefunden.add(_titel_saubern(str(x)).lower())
    if not gesucht:
        return None
    return sorted(n for n in {_titel_saubern(x) for x in namen} if n.lower() in gefunden)


def _volltext_namen(stichwort, namen):
    return _volltext_treffer(stichwort, namen) or []


_ZWEIFEL_BESTAND = re.compile(
    r"^\s*(?:nur\b[^?.!]{0,40}\bwirklich|wirklich|sicher|echt|tats(?:ä|ae)chlich|stimmt\s+das|mehr\s+nicht|"
    r"das\s+kann\s+nicht\s+sein|bist\s+du\s+(?:dir\s+)?sicher|ist\s+das\s+alles|nicht\s+mehr|so\s+wenige?|"
    r"nur\s+(?:der|die|das|den|einer|eine|eines|zwei|drei)\b)", re.I)


def ist_bestand_zweifel(frage):
    """"nur den einen wirklich?", "Sicher?", "mehr nicht?" nach einer
    Themen-Auskunft - ein Zweifel an der Antwort, keine neue Frage."""
    erster = re.split(r"[?.!]", (frage or "").strip(), maxsplit=1)[0].strip()
    return bool(erster) and len(erster) <= 80 and bool(_ZWEIFEL_BESTAND.match(erster))


def ohne_zweifel(frage):
    """Der Rest hinter dem Zweifel ("... ? Welche Dokumente haben wir im Bestand?")."""
    teile = re.split(r"[?.!]", (frage or "").strip(), maxsplit=1)
    return teile[1].strip() if len(teile) > 1 else ""


def themen_gegenpruefung(thema, namen, bereich=True):
    """Antwort auf einen Zweifel: Katalog UND Volltext, Rest ausdruecklich benannt."""
    from urllib.parse import quote
    def _link(n):
        return "[%s](/pdf/%s)" % (n, quote(n, safe=""))
    kat = [(_titel_saubern(n), a, g) for n, a, g in _katalog_treffer(thema, namen)]
    kat_namen = [n for n, _, _ in sorted(kat)]
    vt = [n for n in _volltext_namen(thema, namen) if n not in kat_namen]
    alle = {_titel_saubern(n) for n in namen}
    rest = sorted(alle - set(kat_namen) - set(vt))
    # Gezaehlt werden Dokumente wie im Kopf der Bestandsauskunft, nicht Titel.
    _anzahl = len([n for n in namen if n])
    _menge = {0: "", 1: "1 Dokument "}.get(_anzahl, "allen %d Dokumenten " % _anzahl)
    _ort = "in diesem Arbeitsbereich" if bereich else "im Bestand"
    zeilen = ["Gegengeprüft: **%s** %s%s" % (thema, ("in " + _menge) if _menge else "", _ort), ""]
    zeilen.append("- **Katalog** (Titel, Kennung, Themen, Kurzfassung): %s" % (", ".join("%s (%s)" % (_link(n), g) for n, _, g in sorted(kat)) or "kein Dokument"))
    zeilen.append("- **Volltext:** %s" % (
        (", ".join(_link(n) for n in vt[:12]) + (" … (%d weitere)" % (len(vt) - 12) if len(vt) > 12 else "")) if vt else "kein weiteres Dokument enthält das Wort"))
    if rest:
        _rest = set(rest)
        zeilen.append("- **Ohne Treffer:** die übrigen **%d** — %s" % (sum(1 for n in namen if n and _titel_saubern(n) in _rest), ", ".join(rest[:12]) + (" …" if len(rest) > 12 else "")))
    zeilen.append("")
    zeilen.append("Mehr gibt es zu **%s** hier nicht. Stell eine inhaltliche Frage dazu, dann zeige ich die Stellen im Text." % thema)
    return "\n".join(zeilen)


def _treffer_im_katalog(stichwort, namen, bereich=None, gattung=None,
                        je_titel=None, zusatz=None):
    """Arbeiten zu einem Stichwort - ueber Titel und Schlagworte.

    Gibt None zurueck, wenn der Katalog fehlt oder nichts trifft; dann
    greift die alte Namenssuche weiter.

    Es wird gesagt, WARUM eine Arbeit getroffen wurde. Ein Treffer,
      dessen Grund man nicht sieht, laesst sich nicht beurteilen.
    """
    try:
        import bestand
    except Exception:
        return None
    treffer = _katalog_treffer(stichwort, namen)
    if not treffer:
        return None

    wo = "in diesem Arbeitsbereich" if bereich else "im Bestand"
    _sortiert = sorted(treffer)
    _gezeigt = _sortiert[:60]
    _namen = [n for n, _a, _g in _sortiert]
    _dok_gezeigt = (sum(je_titel.get(n, 0) for n, _a, _g in _gezeigt)
                    if je_titel else len(_gezeigt))
    _dok_gesamt = (sum(je_titel.get(n, 0) for n in _namen)
                   if je_titel else len(_sortiert))
    weitere = max(0, _dok_gesamt - _dok_gezeigt)
    _dok = _dok_gesamt
    # gattung: (Einzahl, Mehrzahl) einer Art, sonst zaehlen Dokumente.
    if isinstance(gattung, (tuple, list)):
        _wort = gattung[0] if _dok == 1 else gattung[1]
    else:
        _wort = gattung or ("Dokument" if _dok == 1 else "Dokumente")
    kopf = "**%d %s zu „%s“ %s**" % (_dok, _wort, stichwort, wo)
    if je_titel and not weitere:
        kopf += _titelfaltung(_dok, _namen, je_titel)
    zeilen = [_liste([n for n, _a, _g in _gezeigt], zusatz)]
    if weitere:
        zeilen.append("")
        if _dok_gezeigt > len(_gezeigt):
            zeilen.append("Die Liste zeigt %d von %d Dokumenten. Grenze "
                          "die Frage ein, etwa mit „Welche Normen …“ oder "
                          "einem zweiten Stichwort."
                          % (_dok_gezeigt, _dok_gesamt))
        else:
            zeilen.append("Gezeigt sind die ersten **%d**, **%d weitere** "
                          "fehlen. Grenze die Frage ein, etwa mit „Welche "
                          "Normen …“ oder einem zweiten Stichwort."
                          % (len(_gezeigt), weitere))
    _gruende = {}
    for _n, _a, _g in _gezeigt:
        _k = (_g or "").split(":")[0]
        _gruende[_k] = _gruende.get(_k, 0) + 1
    _warum = ", ".join("%s (%d)" % kv for kv in sorted(_gruende.items(),
                                                       key=lambda x: -x[1]))
    _gesamt = (sum(je_titel.get(n, 0) for n in namen)
               if je_titel else len(namen))
    fuss = ("\n\n*Gefunden über %s.*" % (_warum or "den Katalog")
            + (_fussnote(_gesamt) if (_gesamt > _dok and not gattung) else "")
            + (_volltext_zusatz(stichwort, namen, ausser=_namen) or ""))
    return kopf + "\n\n" + "\n".join(zeilen) + fuss


def _titelfaltung(dokumente, titel, je_titel):
    """Offenlegen, dass die Liste weniger Zeilen hat als es Dokumente gibt.

    Drei Groessen, die man leicht verwechselt - im Bereich kap sind das
    51 mehrfach belegte Titel, 122 beteiligte Dokumente und 71 fehlende
    Zeilen. Wer die Differenz (71) als "Dokumente, die sich einen Titel
    teilen" ausgibt, erfindet eine Zahl.

    "dokumente" und "titel" beziehen sich auf denselben Ausschnitt: fuer
    den ganzen Bestand ist das alles, im Stichwortzweig nur die Treffer.
    """
    if dokumente <= len(titel):
        return ""
    mehrfach = sum(1 for x in titel if je_titel.get(x, 0) > 1)
    fehlend = dokumente - len(titel)
    return (" Sie stehen unter %s — %s mehrere Dokumente, die Liste hat"
            " deshalb %d Zeile%s weniger, als es Dokumente gibt."
            % ("**einem einzigen Titel**" if len(titel) == 1
               else "**%d verschiedenen Titeln**" % len(titel),
               ("1 Titel trägt" if mehrfach == 1
                else "%d Titel tragen" % mehrfach),
               fehlend, "" if fehlend == 1 else "n"))


def _titel_saubern(t):
    t = re.sub(r"\.(md|pdf|docx?|xlsx?|pptx?)$", "", t.strip(), flags=re.I)
    return re.sub(r"\s+", " ", t)


def _liste(titel, zusatz=None):
    """zusatz = {kennung: "Dissertation · PDF · 131 S."} vom Proxy (Art,
    Dateiart, Seiten, Pruefungskatalog) - hier nicht ermittelbar."""
    try:
        import bestand
    except Exception:
        bestand = None
    from urllib.parse import quote
    angaben = [(t, bestand.angaben(t) if bestand else None) for t in titel]
    zusatz = zusatz or {}

    def _zelle(x):
        return (x or "").replace("|", "\\|").replace("\n", " ").strip()

    # Bandnummer nur als Spalte, wenn im Bestand ueberhaupt eine vorkommt.
    mit_band = any(a and a.get("band") for _t, a in angaben)
    _kopf = ["Kennung"] + (["Reihe"] if mit_band else []) \
        + ["Titel", "Verfasser", "Jahr", "Kategorie", "Themen", "Datei"]
    zeilen = ["| " + " | ".join(_kopf) + " |",
              "|" + "---|" * len(_kopf)]
    ungelesen = False
    for t, a in angaben:
        verweis = "[%s](/pdf/%s)" % (_zelle(t), quote(t, safe=""))
        datei = zusatz.get(t) or ""
        # "—" steht nur fuer "noch nicht gelesen"; was fehlt, bleibt leer.
        kat = ((a.get("kategorie") or a.get("art")) if a else "") or ""
        if kat and a.get("kategorie_quelle") == "mensch":
            kat += "*"
        them = ", ".join((a.get("themen") or [])[:5]) if a else ""
        spalten = [verweis]
        if mit_band:
            spalten.append(_zelle((a or {}).get("band") or ""))
        if a and a.get("titel"):
            marke = "°" if a.get("quelle") == "modell" else ""
            spalten += [_zelle(a["titel"]) + marke, _zelle(a.get("verfasser")),
                        _zelle(str(a.get("jahr") or ""))]
        else:
            ungelesen = True
            spalten += ["—", "—", "—"]
        spalten += [_zelle(kat), _zelle(them), _zelle(datei)]
        zeilen.append("| " + " | ".join(spalten) + " |")
    if ungelesen or any(a and (a.get("quelle") == "modell"
                               or (a.get("kategorie_quelle") == "mensch"
                                   and (a.get("kategorie") or a.get("art"))))
                        for _, a in angaben):
        zeilen.append("")
        zeilen.append("*° = automatisch vom Deckblatt gelesen · — = noch nicht gelesen · \\* = Kategorie von Hand festgelegt*")
    return "\n".join(zeilen)


def _fussnote(gesamt):
    return "\n\n*(von insgesamt %d Dokumenten)*" % gesamt


def _gruppieren(titel, je_titel=None):
    """Nach KATEGORIE gruppieren (Dissertation, Norm/Richtlinie, ...), sobald der
    Katalog Kategorien kennt - sonst nach dem Kuerzel am Anfang (BS-, DS-, DVS).
    Wer 3 000 Dokumente ueberblicken will, braucht Gruppen, keine Liste.

    Ausgewaehlt wird nach Titeln, gezaehlt werden Dokumente (je_titel) -
    sonst passt die Summe nicht zur Zahl im Kopf."""
    def _gewicht(t):
        return (je_titel.get(t, 1) or 1) if je_titel else 1
    try:
        import bestand as _b
        kats, kats_dok = {}, {}
        for t in titel:
            a = _b.angaben(t) or {}
            k = a.get("kategorie")
            if k:
                kats[k] = kats.get(k, 0) + 1
                kats_dok[k] = kats_dok.get(k, 0) + _gewicht(t)
        if sum(kats.values()) >= max(3, len(titel) // 2):
            return sorted(kats_dok.items(), key=lambda x: -x[1])[:12]
    except Exception:
        pass
    try:
        import bestand as _b
        arten, kennung = _b.ARTEN, _b.kennung
    except Exception:
        arten, kennung = {}, (lambda t: None)
    zaehler, zaehler_dok, fremd = {}, {}, set()
    for t in titel:
        m = re.match(r"^([A-Za-zÄÖÜ]{1,4})[\s\-_]", t)
        if m:
            k = m.group(1).upper()
            zaehler[k] = zaehler.get(k, 0) + 1
            zaehler_dok[k] = zaehler_dok.get(k, 0) + _gewicht(t)
            if kennung(t) != k:
                fremd.add(k)
    gross = [(k, zaehler_dok[k]) for k, v in zaehler.items() if v >= 3]
    if len(gross) < 2:
        return []
    # Ausgeschrieben wird nur, wo jeder Titel eine echte Kennung dieser Art traegt.
    return [("%s (%s)" % (arten[k][1], k) if k in arten and k not in fremd else k, v)
            for k, v in sorted(gross, key=lambda x: -x[1])[:8]]


def _stichwort_aus(frage):
    """Das Thema aus einer Bestandsfrage ziehen ("... zum Thema Kleben")."""
    frage = re.sub(r"[#\s]+$", "", _thema_doppelpunkt(entkleiden(frage)))   # Tipp-Reste wie "#" dulden
    m = re.search(r"\b(?:zu(?:m|r)?|ueber|über|betreffend|bezueglich|"
                  r"bezüglich|thema|hinsichtlich|in\s+bezug\s+auf|"
                  r"(?:im|in\s+dem|aus\s+dem|zum|f(?:ü|ue)r\s+den|f(?:ü|ue)r\s+das)\s+(?:bereich|gebiet|feld|fach|themenbereich|themenfeld)|"
                  r"die\s+sich\s+mit|(?:befasst|besch(?:ä|ae)ftigt|besch(?:ä|ae)ftigen|befassen)\s+sich\s+mit|handel[nt]\s+von|geht\s+es\s+um|behandel[nt])\s+(?:das\s+|die\s+|der\s+|"
                  r"dem\s+|den\s+|thema\s+)?([A-Za-zÄÖÜäöüß0-9\-\s]{3,40}?)"
                  r"\s*(?:besch(?:ä|ae)ftigen|befassen)?\s*[\?\.,;]?\s*$", frage, re.I)
    if not m:
        m = re.match(r"^\s*(?:und|oder)\s+(?:zu[mr]?\s+|im\s+bereich\s+|(?:ü|ue)ber\s+)?([A-Za-zÄÖÜäöüß0-9][\w\- ]{2,40}?)\s*\??\s*$", frage, re.I)
    if not m:
        return None
    wort = m.group(1).strip()
    if re.fullmatch(r"(verfuegung|verfügung|thema|themen)", wort, re.I):
        return None
    return wort if len(wort) >= 3 else None


_LISTENWUNSCH = re.compile(
    r"^\s*(?:als|in|nur|bitte|ich\s+meinte|meinte\s+ich|gemeint\s+war|lieber)?\s*(?:die\s+|eine\s+|der\s+|das\s+)?"
    r"(?:katalog(?:liste)?|liste|tabelle|tabellenform|listenform|index|bestandsliste|(?:ü|ue)bersicht)\b", re.I)


def ist_listenwunsch(frage):
    f = (frage or "").strip()
    if not f or len(f) > 60 or _INHALTSFRAGE.search(f):
        return False
    return bool(_LISTENWUNSCH.match(f)) or bool(re.search(r"\bals\s+(?:katalog(?:liste)?|liste|tabelle)\b", f, re.I))


_VERTIEFUNG = re.compile(r"^\s*(?:bitte\s+)?(?:genauer|mehr\s+dazu|mehr\s+details|ausf(?:ü|ue)hrlicher|erkl(?:ä|ae)r\w*\s+(?:das\s+)?genauer|"
                         r"kannst\s+du\s+das\s+genauer|(?:und\s+)?weiter|details|mehr)\b", re.I)
_WEITER = r"(?:mach(?:e|t)?\s+(?:(?:bitte|doch|mal|einfach)\s+)*weiter|weiter(?:\s*machen)?|fortfahren|fahr(?:e)?\s+fort)"
_NOCHMAL_KURZ = (r"(?:nochmal|noch\s+(?:ein)?mal|(?:versuch|probier)(?:e|s|'s)?\s+(?:(?:es|bitte|doch|mal)\s+)*"
                 r"(?:nochmal|noch\s+(?:ein)?mal|erneut))")
_HUELLWORT = r"(?:bitte|ok(?:ay)?|ja|dann|doch|jetzt|mal|gerne?)"
_FORTSETZUNG = re.compile(r"^\s*(?:%s\s*,?\s*)*(?:%s|%s)(?:\s*,?\s*%s)*\s*[.!?]*\s*$"
                          % (_HUELLWORT, _WEITER, _NOCHMAL_KURZ, _HUELLWORT), re.I)
_WEITER_GANZ = re.compile(r"^\s*(?:%s\s*,?\s*)*%s(?:\s*,?\s*%s)*\s*[.!?]*\s*$"
                          % (_HUELLWORT, _WEITER, _HUELLWORT), re.I)


def ist_fortsetzung(frage):
    """"mach weiter", "weiter", "nochmal", "versuch es nochmal", "fortfahren" -
    ohne eigenen Gegenstand."""
    return bool(_FORTSETZUNG.match(entkleiden(frage)))


def ist_vertiefung(frage):
    """"genauer bitte", "mehr dazu", "ausfuehrlicher", "mach weiter" - die
    vorige Frage noch einmal, tiefer. Ohne Umschreibung sucht das Modell nach
    dem Wort 'genauer'."""
    f = (frage or "").strip()
    return bool(f) and len(f) <= 40 and bool(_VERTIEFUNG.match(f) or _WEITER_GANZ.match(f))


_WO_STEHT_DAS = re.compile(r"^\s*(?:wo\s+steht\s+das|wo\s+genau|wo\s+steht\s+(?:das|es)\s+geschrieben|quelle\??|belege?\??|"
                           r"woher\s+(?:weißt|weisst)\s+du\s+das|auf\s+welcher\s+seite|welche\s+seite|fundstelle\??)\s*[?.!]*\s*$", re.I)


def ist_fundstellenfrage(frage):
    return bool(_WO_STEHT_DAS.match((frage or "").strip()))


# Dasselbe Muster wie gespraech._BELEG und selbstcheck.BELEG - eine Form,
#   drei Leser. Es MUSS mit einer Ziffer beginnen duerfen: seit der Umstellung
#   auf das Kuerzel schreibt das Modell die zehn Zeichen nach dem letzten
#   doppelten Bindestrich, und die kommen aus schluessel.ALPHABET, das mit
#   '0123456789' endet. Das Beispiel aus dem Systemtext selbst,
#   "(3hifpjz74w, S. 125)", fiel durch das alte "[A-Za-z]..." durch.
#   Ebenso muss die Laenge reichen: ohne Kuerzel schreibt das Modell laut
#   Regel 2 den VOLLSTAENDIGEN Namen, und der ist laenger als 41 Zeichen.
#   Weiter als das Haus-Muster wird hier NICHT geoeffnet: Klammer und Komma
#   bleiben ausgeschlossen, sonst frisst es Fliesstext.
_KLAMMERBELEG = re.compile(
    r"\(\s*([A-Za-z0-9ÄÖÜäöüß][^(),\n]{1,90}?(?:\s\(\d{1,2}\))?)\s*,\s*S\.?\s*(\d{1,4})\s*\)")


def fundstellen_aus(antwort):
    """[(Kennung, Seite, Link)] aus einer Antwort - Links zuerst, dann Klammerbelege."""
    aus, gesehen = [], set()
    try:
        import fadenfrage            # spaet: fadenfrage importiert assistent
        antwort = fadenfrage.lang_beschriften(antwort or "")
        antwort = fadenfrage.ohne_vermerke(antwort)
    except Exception:
        pass
    for m in re.finditer(r"\[([^\]\n]+?),\s*S\.\s*(\d+)\]\((/stelle[^)\s]*)\)", antwort or ""):
        k = (m.group(1).strip(), int(m.group(2)))
        if k not in gesehen:
            gesehen.add(k); aus.append((k[0], k[1], m.group(3)))
    for m in _KLAMMERBELEG.finditer(antwort or ""):
        k = (m.group(1).strip(), int(m.group(2)))
        if k not in gesehen:
            gesehen.add(k); aus.append((k[0], k[1], "/stelle?dok=%s&seite=%d" % (k[0], k[1])))
    return aus


_STELLE_LINK = re.compile(r"\[(?:([^\[\]\n]+?),\s*)?(?:S\.|Seite)\s*(\d{1,4})\]\((/stelle\?[^)\s]*)\)")


def bestaetigte_fundstellen(antwort):
    legende = {}
    try:
        import fadenfrage            # spaet: fadenfrage importiert assistent
        text = fadenfrage.ohne_vermerke(antwort or "")
        legende = fadenfrage._legende(antwort or "")
    except Exception:
        text = antwort or ""
    aus, gesehen, name_je_dok = [], set(), {}
    for m in _STELLE_LINK.finditer(text):
        link = m.group(3)
        q = dict(x.split("=", 1) for x in link.split("?", 1)[-1].split("&") if "=" in x)
        dok, seite = q.get("dok") or link, int(m.group(2))
        name = (m.group(1) or "").strip() or name_je_dok.get(dok)
        if not name:
            kurz = [k for k in (legende.get(q.get("kurz") or "") or {}) if k]
            name = kurz[0] if len(kurz) == 1 else ""
        if name:
            name_je_dok.setdefault(dok, name)
        if (dok, seite) in gesehen:
            continue
        gesehen.add((dok, seite))
        aus.append((name, seite, link))
    return aus


def kennung_kandidaten(frage, titel):
    """Normkennung im Satz -> Titel, die damit beginnen. Mehr als einer = Rueckfrage noetig."""
    for m in re.finditer(r"\b([A-Z]{2,5}(?:\s+[A-Z]{2,3})?)[\s\-]?(\d{3,5}(?:[\-\.]\d+)*)", frage or ""):
        kz = _flach(m.group(1) + m.group(2))
        if len(kz) >= 5:
            anf = [t for t in titel if _flach(t).startswith(kz)]
            if anf:
                return m.group(0).strip(), anf
    return None, []


def ist_bestand_verfeinerung(frage):
    """Anschluss-Verfeinerung einer vorigen Bestandsfrage? ("Nur
    Dissertationen", "und ueber Kleben"). Nennt eine Art ODER ein Thema -
    nur dann darf die vorige Bestandsfrage den Kontext liefern, sonst wuerde
    jede kurze Frage in den Katalog-Weg gezogen."""
    try:
        import bestand as _b
    except Exception:
        return False
    f = (frage or "").strip()
    if not f or len(f) > 80:
        return False
    if ist_beschwerde(f) or "!!" in f or \
            re.match(r"^\s*(?:das|dies|es)\s+(?:ist|war)\b", f, re.I):
        return False
    if _b.gefragte_art(f)[0]:
        return True
    try:
        import kategorie as _kat
        if _kat.gefragte(f)[0]:
            return True          # "nur die Normen", "und die Pruefungskataloge?" - Kategorie statt Art
    except Exception:
        pass
    if _stichwort_aus(f):
        return True
    # "und 3D Druck?" - nacktes Thema hinter "und/oder" (nur als Anschluss sinnvoll,
    # der Aufrufer prueft, dass davor eine Bestandsantwort kam)
    if re.match(r"^\s*(?:und|oder)\s+(?:zu[mr]?\s+|im\s+bereich\s+|(?:ü|ue)ber\s+)?[A-Za-zÄÖÜäöüß0-9][\w\- ]{2,40}\s*\??\s*$", f, re.I):
        return True
    return False


# ------------------------------------------------- Rueckfrage bei Zweifel

def mehrdeutig(quellen, schwelle=0.55):
    """Streuen die Fundstellen ueber sehr verschiedene Werke?

    Wenn neun Fundstellen aus neun verschiedenen Arbeiten stammen und
    keine deutlich besser passt als die anderen, hat die Suche das Thema
    nicht getroffen - sie hat gestreut. Dann ist eine Rueckfrage ehrlicher
    als eine Antwort, die so tut, als sei die Sache klar.

    Rueckgabe: Hinweistext oder None.
    """
    if not quellen or len(quellen) < 4:
        return None
    werke = {}
    for q in quellen:
        name = _titel_saubern(q.get("title") or "")
        wert = q.get("score")
        if not name or wert is None:
            continue
        werke[name] = max(werke.get(name, 0), float(wert))
    if len(werke) < 4:
        return None
    beste = sorted(werke.values(), reverse=True)
    # Liegt der beste Treffer kaum ueber dem viertbesten, ist nichts
    # herausgestochen.
    if beste[0] - beste[3] > 0.06:
        return None
    if beste[0] > schwelle + 0.12:
        return None
    namen = sorted(werke, key=lambda k: -werke[k])[:4]
    return ("*Mehrere Dokumente passen ähnlich gut: %s. "
            "Nenne eines davon, dann wird die Antwort genauer.*"
            % ", ".join(namen))


# --------------------------------------------------------- Zusammenfassung

# Diese Woerter sagen nichts darueber, WELCHES Dokument gemeint ist.
# "Lerneinheit" steht in keinem Dateinamen - die heissen "LE ...".
_FUELLWORT = {
    "der", "die", "das", "dem", "den", "des", "ein", "eine", "einer",
    "und", "oder", "von", "vom", "zum", "zur", "fuer", "mit", "auf",
    "teil", "dokument", "dokumente", "datei", "unterlage", "unterlagen",
    "lerneinheit", "lerneinheiten", "norm", "richtlinie", "kapitel",
    "abschnitt", "papier", "arbeit", "text",
}


def _flach(text):
    """Auf Vergleichbares reduzieren.

    Der Bestand traegt Dateinamen ohne Umlaute ("LE Klangpruefung"), Leute
    schreiben aber mit ("Klangpruefung" vs. "Klangprüfung"). Ohne diese
    Angleichung findet die Zuordnung genau die Dokumente nicht, nach denen
    am ehesten gefragt wird.
    """
    t = (text or "").lower()
    for alt, neu in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        t = t.replace(alt, neu)
    return re.sub(r"[^a-z0-9]", "", t)


# Wonach jemand fragt, ohne einen Namen zu nennen. Die Kennungs-Praefixe
# entsprechen den Arten aus dem Katalog (DS=Dissertation usw.); None heisst
# "irgendein Dokument".
_ART_WORTE = {
    "dissertation": "DS", "doktorarbeit": "DS", "promotion": "DS",
    "masterarbeit": "M", "bachelorarbeit": "BS", "studienarbeit": "S",
    "diplomarbeit": "D", "projektarbeit": "PA",
    "dokument": None, "arbeit": None, "werk": None, "datei": None,
    "unterlage": None, "pdf": None, "buch": None,
}


def _generisch_gemeint(frage, titel):
    """'Fasse die Dissertation zusammen' - ohne Namen, aber eindeutig?

    Auf einer kleinen Anlage (ein Partner faengt mit EINEM Dokument an)
    ist "das Dokument" oder "die Dissertation" voellig klar - die
    Titelwort-Suche findet aber nichts, weil kein Titelwort in der Frage
    steht, und die Zusammenfassung fiel still auf Schnipsel zurueck.

    Gewaehlt wird NUR bei Eindeutigkeit: genau ein Dokument insgesamt,
    oder genau eines der genannten Art (Kennungs-Praefix wie DS-...).
    Bei mehreren bleibt es bei None - raten waere schlimmer.
    """
    f = (frage or "").lower()
    getroffen = [(w, art) for w, art in _ART_WORTE.items() if w in f]
    if not getroffen:
        return None
    if len(titel) == 1:
        return titel[0]
    arten = {art for _, art in getroffen if art}
    if len(arten) == 1:
        art = arten.pop()
        passend = [t for t in titel
                   if re.match(r"%s-?\d" % art, (t or "").strip(), re.I)]
        if len(passend) == 1:
            return passend[0]
    return None


# Woerter, die kein Dokument benennen - Fragewoerter, Auftraege, Gattungen,
# Bausteine eines Dokuments. Alles andere Grossgeschriebene gilt als
# eigener Gegenstand (Name, Fachbegriff, Titelwort).
_UNSPEZIFISCH = set("""
kannst koenntest könntest kann koennen können bitte danke mach mache machen
erstelle erstell erstellen gib gibt zeig zeige zeigen schreib schreibe
schreiben fasse fass fasst fassen erklaer erklär erklaere erkläre nenne nenn
was wie welche welcher welches welchen warum wieso weshalb wo wann wer und
aber okay ok ja nein nochmal noch dann jetzt hier auch nur sehr mehr alle
alles ich du mir mich dir ihr sie wir uns der die das ein eine einen einem
einer dieser diese dieses diesem gesamt gesamte gesamten komplett komplette
ganz ganze ganzen kurz kurze kurzen lang lange langen ausfuehrlich
ausführlich ausfuehrliche ausführliche deutsch englisch
dokument dokumente arbeit arbeiten dissertation dissertationen doktorarbeit
masterarbeit bachelorarbeit studie paper text werk quelle quellen pdf datei
dateien unterlagen datenbank bestand thema themen
zusammenfassung zusammenfassungen kernaussage kernaussagen kernfakten
ergebnis ergebnisse fazit methodik methode ziel ziele aufbau gliederung
praesentation präsentation handout stichpunkte stichworte vortrag folien
ueberblick überblick inhalt inhalte einleitung schluss abstract kurzfassung
kapitel abschnitt seite seiten tabelle tabellen bild bilder abbildung
abbildungen grafik grafiken diagramm diagramme diagram figur figure
saetze sätze satz woerter wörter wort punkte punkt antwort frage
""".split())


def bezieht_sich_auf_vorheriges(frage):
    """Nennt die Frage KEIN eigenes Dokument (keinen Namen, kein Titelwort)?

    "Schreib mir eine gesamte Zusammenfassung", "ein Diagramm aus der
    Arbeit", "und die Kernaussagen?" - alles ohne Gegenstand; gemeint ist,
    worueber gerade gesprochen wird. "Fasse die Dissertation von Mueller
    zusammen" dagegen traegt einen Namen und darf NICHT auf das vorige
    Dokument umgebogen werden - lieber ehrlich nachfragen.
    """
    f = (frage or "").strip()
    if not f:
        return False
    woerter = re.findall(r"\b[A-ZÄÖÜ][A-Za-zäöüßÄÖÜ]{2,}", f)
    eigene = [w for w in woerter
              if w.lower() not in _UNSPEZIFISCH
              and w.lower() not in _ART_WORTE
              and w.lower() not in _FUELLWORT]
    return not eigene


_BESCHWERDE = re.compile(
    r"^\s*(?:h[äa]+h?\b|was\s+soll\s+das|nein\b|falsch\b|quatsch\b|"
    r"unsinn\b|bl[oö]dsinn\b)|"
    r"\b(?:das|dies|es)\s+(?:ist|war)\s+(?:nicht|kein|keine|falsch|"
    r"ein(?:e|em|en)?\s+ander)|"
    r"\bich\s+hab(?:e|te)?\s+(?:doch\s+)?nicht\s+(?:nach|danach|das|so|"
    r"gefragt|gemeint|gewollt|verlangt)|"
    r"\bnicht\s+(?:danach\s+)?gefragt\b|"
    r"\baus\s+einer\s+anderen\b|"
    r"\bfalsche[nsmr]?\s+(?:dokument|arbeit|dissertation|datei|quelle|"
    r"antwort|bild|diagramm|tabelle)|"
    r"\b(?:nicht|kein)\s+(?:das|die|der)\s+(?:richtige|gesuchte|gemeinte)|"
    r"\bstimmt\s+(?:so\s+)?nicht\b|"
    r"\b(?:schei(?:ss|ß)e?|mist|kacke)\b", re.I)


def ist_beschwerde(frage):
    f = (frage or "").strip()
    if not f or len(f) > 160:
        return False
    return bool(_BESCHWERDE.search(f))


def beschwerde_antwort(letztes_dokument=None):
    teile = ["Entschuldige, das passte nicht."]
    if letztes_dokument:
        teile.append("Zuletzt ging es um **%s**; die nächste Frage beziehe "
                     "ich darauf." % _titel_saubern(letztes_dokument))
    teile.append("Meinst du ein bestimmtes Dokument, nenn die Kennung "
                 "(z. B. DS-24-005) oder den Verfasser, dann antworte ich "
                 "nur daraus.")
    return " ".join(teile)


def dokument_zeile(name):
    """Eine Zeile fuer Listen und Rueckfragen: Kennung — Verfasser (Jahr): Titel."""
    kurz = _titel_saubern(name)
    try:
        import bestand as _b
        ang = _b.angaben(name) or {}
    except Exception:
        ang = {}
    zeile = kurz
    wer = (ang.get("verfasser") or "").strip()
    jahr = (ang.get("jahr") or "").strip()
    if wer:
        zeile += " — %s%s" % (wer, " (%s)" % jahr if jahr else "")
    t = (ang.get("titel") or "").strip()
    if t:
        zeile += ": %s" % (t[:90] + ("…" if len(t) > 90 else ""))
    return zeile


# --------------------------------------------- Rueckmeldungen und Anlage-Fragen

_ZWEIFEL = re.compile(
    r"^\s*(?:(?:bist\s+du\s+(?:dir\s+)?(?:da\s+)?)?(?:ganz\s+)?sicher|wirklich|echt|"
    r"stimmt\s+das|ist\s+das\s+(?:so\s+)?(?:richtig|korrekt|sicher)|"
    r"sicher,?\s+dass\s+(?:das|es)\s+(?:so\s+)?(?:ist|stimmt)|"
    r"kann\s+das\s+(?:so\s+)?(?:sein|stimmen)|bist\s+du\s+dir\s+da\s+sicher)"
    r"[\s?!.]*$", re.I)


# Korrekturen, die weder Beschwerde noch Zweifel sind, sondern sich auf die
# vorige Antwort beziehen ("in einem vorigen Output", "du solltest ...").
_KORREKTUR = re.compile(
    r"\b(?:(?:in\s+(?:einem|deinem|dem)\s+)?vorige[nmr]?\s+(?:output|antwort|ausgabe|liste)|"
    r"du\s+(?:solltest|sollst|hattest|hast\s+(?:doch|aber|vergessen|uebersehen|übersehen|weggelassen))|"
    r"das\s+(?:sind|waren?)\s+(?:aber|doch|nur|nicht)\b|nimm\s+(?:nur|stattdessen|lieber))", re.I)


def ist_korrektur(frage):
    """Bezieht sich die Eingabe korrigierend auf die vorige Antwort?"""
    return bool(_KORREKTUR.search(frage or "")) or ist_beschwerde(frage) or ist_zweifel(frage)


def ist_zweifel(frage):
    f = (frage or "").strip()
    return bool(f) and len(f) <= 60 and bool(_ZWEIFEL.match(f))


_DIESES_DOKUMENT = re.compile(
    r"\b(?:diese[rsm]?|dieses|das|der|die|jene[rsm]?)\s+"
    r"(?:arbeit|dissertation|doktorarbeit|dokument|studie|paper|werk|datei|pdf|quelle)\b(?!en)",
    re.I)
_MEHRERE = re.compile(
    r"\b(?:andere[nrs]?|weitere[nrs]?|alle[nrs]?|sonstige[nrs]?|mehrere|"
    r"arbeiten|dissertationen|dokumente|studien|quellen|werke)\b", re.I)


def meint_dieses_dokument(frage):
    f = frage or ""
    return bool(_DIESES_DOKUMENT.search(f)) and not _MEHRERE.search(f)


_THEMA_BEZUG = re.compile(
    r"\b(?:zum\s+|zu\s+dem\s+|über\s+das\s+|ueber\s+das\s+)?(?:selben|gleichen|"
    r"(?:ae|ä)hnlichen?|diesem|dem\s+gleichen)\s+(?:thema|gebiet|bereich|feld)\b|"
    r"\b(?:ae|ä)hnliche[rsn]?\s+(?:arbeiten|dissertationen|dokumente|themen)\b|"
    r"\bdazu\s+(?:noch\s+|auch\s+)?(?:andere|weitere|mehr)\b|\bvergleichbare[rsn]?\b", re.I)


def ist_thema_bezug(frage):
    return bool(_THEMA_BEZUG.search(frage or ""))


_STAMM_STOPP = set("""untersuchung untersuchungen analyse analysen entwicklung
einfluss einflusses methode methoden methodik verfahren beitrag bewertung
verhalten eigenschaften herstellung anwendung einsatz auslegung
kunststoff kunststoffe kunststoffen polymer polymere polymeren werkstoff
werkstoffe bauteil bauteile bauteilen prozess prozesse mittels unter beim
einer eines eine einem einen durch fuer für ueber über zwischen anhand
geometrie modell modelle""".split())


def _titelgramme(text):
    """Wortstuecke (8 Zeichen) je Titelwort - damit Komposita zueinander
    finden: "glasfaserverstaerkten" und "endlosfaserverstaerkten" teilen
    "faserver", "erverst" ... Rueckgabe {gramm: wort}."""
    gramme = {}
    for w in re.findall(r"[A-Za-zÄÖÜäöüß\-]{6,}", text or ""):
        f = _flach(w)
        if len(f) < 8 or f in _STAMM_STOPP:
            continue
        for i in range(0, len(f) - 7):
            gramme.setdefault(f[i:i + 8], f)
    return gramme


def aehnliche_titel(name, namen, hoechstens=6):
    """Dokumente, deren Katalog-Titel Wortbestandteile mit dem Titel von
    `name` teilen - [(name, [gemeinsame Woerter])], bester zuerst."""
    try:
        import bestand as _b
        eig = _b.angaben(name) or {}
    except Exception:
        return []
    basis = _titelgramme(eig.get("titel") or "")
    if not basis:
        return []
    treffer = []
    for n in namen:
        if n == name:
            continue
        try:
            ang = _b.angaben(n) or {}
        except Exception:
            continue
        andere = _titelgramme(ang.get("titel") or "")
        gemeinsam = sorted({basis[g] for g in basis if g in andere})
        if gemeinsam:
            treffer.append((n, gemeinsam))
    treffer.sort(key=lambda x: -len(x[1]))
    return treffer[:hoechstens]


_ZIELFRAGE = re.compile(
    r"^\s*(?:was|wie|welche[rsn]?|worin|wof(?:ue|ü)r|wozu|warum|wieso|weshalb)\b"
    r".{0,60}?\b(?:ziel|ziele|zielsetzung|thema|anliegen|fragestellung|"
    r"forschungsfrage|hypothese|motivation|methodik|vorgehen|aufbau|"
    r"ergebnis|ergebnisse|fazit|kernaussage|kernaussagen|erkenntnis|"
    r"erkenntnisse|schlussfolgerung|schlussfolgerungen|neuheit|beitrag)\b", re.I)


def ist_zielfrage(frage):
    return bool(_ZIELFRAGE.match((frage or "").strip()))


_FAKTEN = (
    ("seiten", re.compile(r"\bwie\s*viele?\s+seiten\b|\bseitenzahl\b|\bwie\s+lang\s+ist\b", re.I)),
    ("abbildungen", re.compile(r"\bwie\s*viele?\s+(?:abbildungen|bilder|diagramme|grafiken|figuren|abb)\b", re.I)),
    ("tabellen", re.compile(r"\bwie\s*viele?\s+tabellen\b", re.I)),
    ("verfasser", re.compile(r"\b(?:wer\s+(?:ist|war)\s+der\s+(?:verfasser|autor)|von\s+wem\s+(?:ist|stammt)|wer\s+hat\s+(?:die|das|diese|dieses)\s+\w+\s+(?:geschrieben|verfasst))\b", re.I)),
    ("jahr", re.compile(r"\b(?:aus\s+welchem\s+jahr|wann\s+(?:ist|wurde)\s+.{0,30}(?:erschienen|veröffentlicht|veroeffentlicht|geschrieben|eingereicht)|welches\s+jahr)\b", re.I)),
    ("titel", re.compile(r"\bwie\s+(?:heisst|heißt|lautet)\s+(?:der\s+titel|die\s+arbeit|das\s+dokument|die\s+dissertation)\b", re.I)),
)


def dokument_fakten_frage(frage):
    """Welche ZAEHLBARE Eigenschaft eines Dokuments ist gefragt - oder None.
    Seiten, Abbildungen, Tabellen, Verfasser, Jahr, Titel braucht kein
    Sprachmodell; das steht im PDF und im Katalog."""
    for art, muster in _FAKTEN:
        if muster.search(frage or ""):
            return art
    return None


_ANLAGE_FRAGE = re.compile(
    r"\b(?:angedockt|ausdocken|andocken|eingestellt\s+auf|festgelegt\s+auf|"
    r"nur\s+(?:noch\s+)?(?:diese[sr]?|dieses|die\s+eine|auf\s+diese)\s+(?:eine\s+)?"
    r"(?:dissertation|arbeit|dokument|datei)|"
    r"(?:welche[sr]?|welches)\s+(?:dokument|arbeit|dissertation)\s+(?:nutzt|benutzt|verwendest|hast)\s+du|"
    r"worauf\s+(?:bist|beziehst)\s+du|"
    r"(?:kannst|k(?:oe|ö)nntest)\s+du\s+(?:das\s+)?(?:wechseln|umschalten|ausdocken|eine\s+andere\s+nehmen)|"
    r"(?:andere|anderes)\s+(?:dissertation|dokument|arbeit)\s+(?:nehmen|laden|w(?:ae|ä)hlen)|"
    r"wie\s+wechsle\s+ich|wie\s+komme\s+ich\s+(?:zu|an)\s+(?:andere|alle))\b", re.I)


def ist_anlagefrage(frage):
    f = (frage or "").strip()
    return bool(f) and len(f) <= 220 and bool(_ANLAGE_FRAGE.search(f))


def anlage_antwort(dokument=None, anzahl=None):
    teile = []
    if dokument:
        teile.append("Dieses Gespräch bezieht sich gerade auf **%s**: "
                     "Folgefragen, Zusammenfassungen und Abbildungen kommen "
                     "nur aus diesem Dokument." % dokument_zeile(dokument))
    else:
        teile.append("Dieses Gespräch bezieht sich auf **kein** bestimmtes "
                     "Dokument — ich suche in allen Dokumenten dieses "
                     "Arbeitsbereichs.")
    teile.append("So steuerst du das:\n"
                 "- **Wechseln:** ein anderes Dokument nennen — Kennung (z. B. DS-24-005) "
                 "oder Verfasser („die Arbeit von Mustermann“).\n"
                 "- **Alles durchsuchen:** die Frage mit „im ganzen Bestand:“ beginnen.\n"
                 "- **Übersicht:** „Welche Dokumente haben wir?“%s\n"
                 "- **Neu anfangen:** ein neues Gespräch öffnen."
                 % (" (%d im Arbeitsbereich)" % anzahl if anzahl else ""))
    k = kontakt_zeile()
    if k:
        teile.append("*%s*" % k)
    return "\n\n".join(teile)


def zweifel_antwort_ohne():
    return ("Welche Aussage meinst du? Zitiere sie oder nenne ein Stichwort, "
            "dann prüfe ich genau diese Stelle am Original.")


def rueckfrage_welche_aussage(dokument):
    return ("Die letzte Antwort bezog sich auf **%s**. **Welche Aussage "
            "meinst du?** Zitiere sie oder nenne ein Stichwort, dann prüfe "
            "ich genau diese Stelle am Original, mit wörtlichen Belegen."
            % _titel_saubern(dokument))


# ------------------------------------------ Vergleich, Kennwerte, Abkuerzungen

_WIDERSPRUCH = re.compile(
    r"widerspr(?:e|i|u|ü)ch|widersprechen|(?:stimmen|passen)\s+.{0,20}(?:überein|ueberein|zusammen)|"
    r"\beinig\b|\buneinig\b|\bgegens(?:ae|ä)tz", re.I)


def ist_widerspruchsfrage(frage):
    return bool(_WIDERSPRUCH.search(frage or ""))


def vergleichs_dokumente(frage, namen):
    """Zwei Dokumente aus einer Vergleichsfrage - (dokA, dokB, aspekt) oder
    None. "Vergleiche die Methodik von Becker und Mueller" -> Becker, Mueller,
    "Methodik". Nur wenn BEIDE Seiten ein Dokument sind."""
    teile = vergleichsteile(frage)
    if not teile:
        return None
    a, b = teile
    da, _ = dokument_gemeint(a, namen)
    db, _ = dokument_gemeint(b, namen)
    if not da or not db or da == db:
        return None
    # Aspekt = die Inhaltswoerter der Frage ohne die Namen der Dokumente
    # und ohne Fuellwoerter ("Methodik" aus "Vergleiche die Methodik von
    # Becker und Mueller").
    namen_flach = set()
    try:
        import bestand as _b
        for d in (da, db):
            ang = _b.angaben(d) or {}
            namen_flach |= {_flach(x) for x in re.findall(r"[A-Za-zÄÖÜäöüß\-]{2,}", ang.get("verfasser") or "")}
            namen_flach.add(_flach(_titel_saubern(d)))
    except Exception:
        pass
    fueller = {"vergleiche", "vergleich", "vergleichen", "vergleicht", "unterschied", "unterschiede",
               "zwischen", "von", "und", "mit", "mir", "bitte", "die", "der", "das", "den", "dem",
               "des", "was", "ist", "sind", "wie", "sich", "unterscheiden", "unterscheidet",
               "arbeit", "arbeiten", "dissertation", "dissertationen", "dokument", "dokumente",
               "bei", "beim", "in", "im", "zu", "zur", "zum", "widersprechen", "widerspricht",
               "gegenüber", "gegenueber", "versus", "vs", "einig", "uneinig", "beide", "beiden"}
    woerter = []
    for w in re.findall(r"[A-Za-zÄÖÜäöüß0-9\-]{2,}", frage):
        f = _flach(w)
        if w.lower() in fueller or f in namen_flach or f in _FUELLWORT:
            continue
        if any(f in n or n in f for n in namen_flach if len(n) >= 4):
            continue
        woerter.append(w)
    aspekt = " ".join(woerter).strip()
    return da, db, aspekt


_KENNWERT = re.compile(
    r"\b(?:kennwert\w*|messwert\w*|zahlenwert\w*|werte?\b|wie\s+(?:hoch|gro(?:ss|ß)|viel|schnell|schwer|dick|lang)\b|"
    r"modul\b|e-modul|festigkeit\w*|viskosit(?:ae|ä)t\w*|temperatur\w*|dichte|"
    r"dehnung\w*|spannung\w*|druck\b|kraft\b|zyklen|lebensdauer|"
    r"\d+\s*(?:mpa|gpa|°c|k\b|mm|µm|%|pa·s|n\b|kn))", re.I)


def ist_kennwertfrage(frage):
    """Fragen nach Zahlen: Antwort als Tabelle Wert | Einheit | Bedingung |
    Seite - und "Bedingung fehlt" statt stillschweigend (GESPRAECH-
    ANFORDERUNGEN §2.18: nur 9 % der Tabellen nennen Messbedingungen)."""
    return bool(_KENNWERT.search(frage or ""))


_ABKUERZUNG = re.compile(
    r"(?:\b(?:was\s+(?:heisst|heißt|bedeutet|ist)|wof(?:ue|ü)r\s+steht|"
    r"was\s+ist\s+(?:die\s+)?abk(?:ue|ü)rzung)\s+(?:die\s+abk(?:ue|ü)rzung\s+)?"
    r"([A-ZÄÖÜ][A-Za-z0-9ÄÖÜäöü\-]{1,9})\b|^\s*([A-ZÄÖÜ]{2,8})\s*\??\s*$)", re.I)


def abkuerzungs_frage(frage):
    """"Wofuer steht GFK?" / "Was heisst FVK?" / "GFK?" -> "GFK", sonst None.
    Aufgeloest wird aus DIESEM Dokument (SciAD: 732 mehrdeutige Akronyme)."""
    m = _ABKUERZUNG.search((frage or "").strip())
    if not m:
        return None
    k = m.group(1) or m.group(2)
    if not k or k.lower() in _UNSPEZIFISCH or k.lower() in _FUELLWORT:
        return None
    # Eine Abkuerzung hat mindestens zwei Grossbuchstaben ("GFK", "E-Modul"
    # nicht) - "Was ist Mastizieren" oder "kleben?" sind keine.
    if sum(1 for c in k if c.isupper()) < 2:
        return None
    return k


def abkuerzung_aufloesen(kurz, seiten):
    """[(seite, ausgeschrieben, zeile)] - Stellen, an denen die Abkuerzung
    eingefuehrt wird: "glasfaserverstaerkter Kunststoff (GFK)" oder
    "GFK (glasfaserverstaerkter Kunststoff)"."""
    k = re.escape(kurz)
    m1 = re.compile(r"((?:[A-Za-zÄÖÜäöüß\-]+\s+){1,6}[A-Za-zÄÖÜäöüß\-]+)\s*\(\s*%s\s*\)" % k)
    m2 = re.compile(r"\b%s\s*[\(:=–\-]\s*([A-Za-zÄÖÜäöüß][^)\n]{4,90})" % k)
    treffer = []
    for i, s in enumerate(seiten or [], 1):
        for m in m1.finditer(s or ""):
            lang = re.sub(r"\s+", " ", m.group(1)).strip()
            # Nur die Woerter, deren Anfangsbuchstaben zur Abkuerzung passen
            woerter = lang.split(" ")
            if len(woerter) > len(kurz) + 2:
                woerter = woerter[-(len(kurz) + 2):]
            treffer.append((i, " ".join(woerter), m.group(0)))
        for m in m2.finditer(s or ""):
            treffer.append((i, re.sub(r"\s+", " ", m.group(1)).strip(" )"), m.group(0)))
        if len(treffer) >= 3:
            break
    return treffer


# ------------------------------------------------------------- Export

_EXPORT = re.compile(r"\b(?:export\w*|als\s+(?:csv|bibtex|ris|excel|tabelle\s+zum\s+download)|"
                     r"(?:csv|bibtex|ris)[\s\-]?(?:datei|format|export)?)\b", re.I)


def export_frage(frage):
    """'bibtex' | 'csv' | None."""
    f = (frage or "")
    if not _EXPORT.search(f):
        return None
    if re.search(r"bibtex|ris\b|literatur|zitier|zotero|citavi", f, re.I):
        return "bibtex"
    return "csv"


def bibtex_eintraege(namen):
    try:
        import bestand as _b
    except Exception:
        return ""
    aus = []
    for n in namen:
        ang = _b.angaben(n) or {}
        kurz = _titel_saubern(n)
        wer = (ang.get("verfasser") or "").strip()
        nach = wer.split()[-1] if wer else kurz
        schl = re.sub(r"[^A-Za-z0-9]", "", _flach(nach)) + str(ang.get("jahr") or "")
        art = (ang.get("art") or "").lower()
        typ = "phdthesis" if "dissertation" in art else "mastersthesis" if "arbeit" in art else "misc"
        felder = ["  title = {%s}" % (ang.get("titel") or kurz)]
        if wer:
            felder.append("  author = {%s}" % wer)
        if ang.get("jahr"):
            felder.append("  year = {%s}" % ang["jahr"])
        felder.append("  note = {%s}" % kurz)
        aus.append("@%s{%s,\n%s\n}" % (typ, schl or kurz, ",\n".join(felder)))
    return "\n\n".join(aus)


def tabelle_zu_csv(markdown):
    """Die erste Markdown-Tabelle im Text als CSV (Semikolon) - oder ""."""
    zeilen = [z for z in (markdown or "").split("\n") if z.strip().startswith("|")]
    if len(zeilen) < 2:
        return ""
    aus = []
    for z in zeilen:
        if re.match(r"^\s*\|?\s*:?-{2,}", z):
            continue
        zellen = [re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", c).replace("**", "").strip()
                  for c in z.strip().strip("|").split("|")]
        aus.append(";".join('"%s"' % c.replace('"', '""') if (";" in c or '"' in c) else c
                            for c in zellen))
    return "\n".join(aus)


def kontakt_zeile():
    k = (os.environ.get("KI4KI_KONTAKT") or "").strip()
    return ("Ansprechpartner: %s" % k) if k else ""


def naechste_schritte(art, dokument=None, abbildung=None):
    """Zwei, drei konkrete Anschlussfragen - Laien wissen sonst nicht, was
    die Anlage noch kann (NN/g G4).

    abbildung: eine Abbildungsnummer, die im Dokument wirklich vorkommt;
    ohne sie entfaellt der Vorschlag, eine bestimmte Abbildung zu zeigen."""
    if dokument:
        d = _titel_saubern(dokument)
        if art == "zusammenfassung":
            v = ["„Was ist das Ziel der Arbeit?“", "„Zeig mir ein Diagramm“", "„Welche Kennwerte werden genannt?“"]
        elif art == "bild":
            v = ((["„Zeig mir Abbildung %s“" % abbildung] if abbildung else [])
                 + ["„Wie viele Abbildungen hat die Arbeit?“", "„Was zeigt das Diagramm?“"])
        elif art == "fakten":
            v = ["„Fasse die Arbeit zusammen“", "„Zeig mir ein Diagramm“"]
        else:
            v = ["„Fasse %s zusammen“" % d, "„Zeig mir ein Diagramm“", "„Vergleiche %s mit …“" % d]
        return "*Weiter: %s · Anderes Dokument: Kennung oder Verfasser nennen.*" % " · ".join(v)
    return "*Weiter: „Welche Dokumente haben wir?“ · „Fasse DS-24-005 zusammen“*"


def _aus_katalog(frage, titel):
    """Dokument ueber den Katalog finden: Verfasser oder Titelwoerter.
    """
    try:
        import bestand as _b
    except Exception:
        return None, []
    f = frage or ""
    namen = [w for w in re.findall(r"\b[A-ZÄÖÜ][A-Za-zäöüßÄÖÜ\-]{2,}", f)
             if w.lower() not in _UNSPEZIFISCH
             and w.lower() not in _ART_WORTE
             and w.lower() not in _FUELLWORT]
    titelwoerter = [w for w in re.findall(r"[A-Za-zÄÖÜäöüß0-9\-]{5,}", f)
                    if w.lower() not in _UNSPEZIFISCH
                    and w.lower() not in _FUELLWORT
                    and w.lower() not in _ART_WORTE
                    and not _allerweltswort(w)]
    if not namen and not titelwoerter:
        return None, []
    punkte = {}
    for t in titel:
        try:
            ang = _b.angaben(t)
        except Exception:
            ang = None
        if not ang:
            continue
        p = 0
        verfasser = {_flach(x) for x in
                     re.findall(r"[A-Za-zÄÖÜäöüß\-]{2,}", ang.get("verfasser") or "")}
        for n in namen:
            fn = _flach(n)
            if fn in verfasser:
                p += 10
            elif len(fn) >= 5:
                # Tippfehler dulden: "Beker", "Mueler" - Aehnlichkeit >= 0,85
                import difflib
                if any(difflib.SequenceMatcher(None, fn, v).ratio() >= 0.85
                       for v in verfasser if len(v) >= 5):
                    p += 8
        ft = _flach(ang.get("titel") or "")
        if ft:
            getroffen = [w for w in titelwoerter if _flach(w) in ft]
            if len(getroffen) >= 2:
                p += sum(len(_flach(w)) for w in getroffen)
        if p:
            punkte[t] = p
    if not punkte:
        return None, []
    sortiert = sorted(punkte.items(), key=lambda x: -x[1])
    beste = [t for t, p in sortiert if p == sortiert[0][1]]
    if sortiert[0][1] < 8:
        return None, []
    if len(beste) == 1:
        return beste[0], beste
    return None, beste


_NORMTEIL = re.compile(r"\b(?:DIN|EN|ISO|IEC|VDI|DVS|ASTM|VDA)(?:[\s\-]+(?:EN|ISO|IEC))*[\s\-]*"
                       r"(\d{2,5})\s*[\-–]\s*(\d{1,2})(?![\d.])")


def _teil_muster(nummer, teil=None):
    """Nummer samt Teil: '527-2', '527_2' (Dateiname), 'VDI 2230 Blatt 1', 'ISO 527 Part 2'."""
    return r"(?<!\d)%s(?:\s*[\-–_]\s*|[\s\-_]*(?i:teil|blatt|part)[\s\-_]*)(%s)(?!\d)" % (
        re.escape(nummer), re.escape(teil) if teil else r"\d{1,2}")


def _teilnummer(nummer, text):
    """Die erste Teilnummer zu `nummer` im Text ('11359-2' -> '2') oder None."""
    m = re.search(_teil_muster(nummer), text or "")
    return m.group(1) if m else None


# Ausgabe direkt hinter dem Teil: vierstellig ('527-2_2021', 'ISO 527-2:2012-06', '527-2 (12/2019)') vor
# zweistellig - das nur direkt per Strich oder Doppelpunkt und nicht vor Einheit ('527-4-97-Zug', '527-1-12';
# nicht '527-2-25-Grad', '527-2 50 mm/min', '527-2 10 Proben').
_AUSGABE_4 = r"[\s\-_:]*\(?(?:\d{1,2}[/.])?((?:19|20)\d{2})(?:[\-/.](?:0?[1-9]|1[0-2]))?(?![\dA-Za-z])"
_AUSGABE_2 = (r"[\-:](\d{2})(?![\dA-Za-z])(?![\s\-_]*(?:°|%|(?i:grad|mm|cm|m|µm|kg|g|h|min|s|c|k|n|kn|mpa|gpa|proben?|"
              r"stueck|stück|tage?|wochen?|bar|kv|v|hz|j)(?![A-Za-z])))")
_AUSGABE = "(?:%s|%s)" % (_AUSGABE_4, _AUSGABE_2)


def _ausgabe(nummer, teil, text):
    """Das Ausgabejahr hinter dem Normteil (vierstellig) oder 0."""
    if not teil:
        return 0
    for muster in (_AUSGABE_4, _AUSGABE_2):
        m = re.search(_teil_muster(nummer, teil) + muster, text or "")
        if m:
            j = int(m.group(2))
            return j if j >= 100 else (1900 + j if j >= 50 else 2000 + j)
    return 0


_NORMKURZ = r"\b(?:DIN|EN|ISO|IEC|VDI|DVS|ASTM|VDA)(?:[\s\-]+(?:EN|ISO|IEC))*[\s\-]*"
_TEILENDE = r"(?![^\W_]|[.,]\d)"          # "11359-2_2021": der Unterstrich trennt (Dateiname)
_NORMTEILE = re.compile(
    r"(?P<norm>" + _NORMKURZ + r"(?P<nr>\d{2,5})(?:\s*[\-–]\s*(?P<tl>\d{1,2}))?" + _TEILENDE + r")"
    r"|(?P<nackt>(?<![\w.\-/])(?P<nnr>\d{3,5})\s*[\-–]\s*(?P<ntl>\d{1,2})" + _TEILENDE + r")"
    r"|(?P<anh>(?:/|,|&|\b(?:und|sowie|oder|bzw)\b\.?)\s*[\-–]\s*(?P<atl>\d{1,2})" + _TEILENDE + r")"
    # "ISO 4711-1 und 2", "-1, 2 und 3" - ob es Teile sind, entscheidet _ANZ_KETTE.
    r"|(?P<anz>(?:,|&|\b(?:und|sowie|oder|bzw)\b\.?)\s*(?P<ztl>\d{1,2})" + _TEILENDE + r")"
    r"|(?P<schraeg>/\s*(?P<stl>\d{1,2})" + _TEILENDE + r")"
    # "Blatt 2 mm dick nach ISO ...": eine Masszahl, kein Blatt der Norm.
    r"|(?P<teil>\b(?i:teile?|bl(?:a|ae|ä)tt(?:er)?|parts?)\s+(?P<ttl>\d{1,2})" + _TEILENDE +
    r"(?!\s*(?:mm|cm|m|µm|kg|g|%)(?!\w))" +
    r"(?P<mehr>(?:\s*(?:,|/|&|\b(?i:und|sowie|oder|bzw|bis)\b\.?)\s*(?:(?i:teil|blatt|part)\s+)?\d{1,2}"
    + _TEILENDE + r")*))")
_ANZ_KETTE = re.compile(r"(?:\s*(?:,|&|\b(?:und|sowie|oder|bzw|bis)\b\.?)\s*\d{1,2}" + _TEILENDE + r")+")
_ANZ_ENDE = re.compile(r"\s*(?:$|[?!.;:),]|(?!(?:mm|cm|m|kg|g|h|min|s|mal|x|je|pro|jeweils|weitere\w*|andere\w*)\b)"
                       r"[a-zäöüß])")
# "Teil 2 des Berichts", "im Teil 3 dieses Dokuments": ein Teil von etwas anderem, kein Normteil.
_TEIL_BEZUG = re.compile(r"\s+(?:des|der|dieses|dieser|eines|einer|vom|von|aus|unseres|unserer)\s+"
                         r"(?!(?:Norm|DIN|EN|ISO|IEC|VDI|DVS|ASTM|VDA)\b)\S", re.I)
_TEIL_FOLGE = re.compile(r"(?i)(,|/|&|und|sowie|oder|bzw|bis)\.?\s*(?:(?:teil|blatt|part)\s+)?(\d{1,2})")


def normteile_der_frage(frage):
    f = frage or ""
    ueber = {}
    try:
        import fusszeile
        for v in fusszeile.DECKBLATT_TEIL.finditer(frage or ""):
            # Die Norm im NAMEN direkt vor dem Vermerk: kein Leerraum dazwischen.
            anfang = f.rfind("\n", 0, v.start()) + 1
            davor = f[anfang:v.start()]
            m = [x for x in _NORMTEIL.finditer(davor) if not re.search(r"\s", davor[x.end():])]
            if m:
                ueber[anfang + m[-1].end()] = v.group(1)
            f = f[:v.start()] + " " * (v.end() - v.start()) + f[v.end():]
    except Exception:
        pass
    teile, offen = [], []
    letzte, ende, mit_teil = None, -1, False

    def dazu(nr, tl):
        if (nr, tl) not in teile:
            teile.append((nr, tl))
    for m in _NORMTEILE.finditer(f):
        nah = ende >= 0 and not f[ende:m.start()].strip()
        if m.group("norm"):
            nr, tl = m.group("nr"), m.group("tl")
            if tl:
                dazu(nr, ueber.get(m.end(), tl))
            elif len(nr) >= 3:
                for t in offen:          # "Teil 1 der ISO 4711"
                    dazu(nr, t)
                offen = []
            else:
                continue
            letzte, ende, mit_teil = nr, m.end(), bool(tl)
        elif m.group("nackt"):
            if m.group("nnr") in {n for n, _t in teile} | {letzte}:
                dazu(m.group("nnr"), m.group("ntl"))
                letzte, ende, mit_teil = m.group("nnr"), m.end(), True
        elif m.group("anh") or m.group("schraeg") or m.group("anz"):
            if m.group("anz"):
                kette = _ANZ_KETTE.match(f, m.start())
                if re.search(r"\bbis\b", kette.group(0)) or not _ANZ_ENDE.match(f, kette.end()):
                    continue
            if nah and letzte and mit_teil:
                dazu(letzte, m.group("atl") or m.group("stl") or m.group("ztl"))
                ende = m.end()
        elif _TEIL_BEZUG.match(f, m.end()):
            continue
        else:
            nummern = [int(m.group("ttl"))]
            for trenner, n in _TEIL_FOLGE.findall(m.group("mehr")):
                if trenner.lower() == "bis" and nummern[-1] < int(n) <= nummern[-1] + 9:
                    nummern += range(nummern[-1] + 1, int(n) + 1)
                else:
                    nummern.append(int(n))
            if letzte:
                for n in nummern:
                    dazu(letzte, str(n))
                ende, mit_teil = m.end(), True
            else:
                offen += [str(n) for n in nummern]
    return teile


def _normteil_der_frage(frage):
    """(Nummer, Teil) der Norm, nach der die Frage fragt - oder None (der erste Teil)."""
    teile = normteile_der_frage(frage)
    return teile[0] if teile else None


def normziele(frage):
    """Die Normen der Frage als [(Nummer, Teil)]: alle genannten Teile, ohne Teil die erste Norm (Teil None)."""
    teile = normteile_der_frage(frage)
    if teile:
        return teile
    m = _NORM_OHNE_TEIL.search(frage or "")
    return [(m.group(1), None)] if m else []


def _abdruck_von(name):
    """Das bekannte Kuerzel eines Dokuments - oder None."""
    try:
        import bestand as _b
        import schluessel
        stamm = re.sub(r"\.(md|pdf|docx?|xlsx?|pptx?)$", "", str(name or ""), flags=re.I)
        return schluessel.abdruck_finden(schluessel.ohne_uuid(stamm), _b._ABDRUECKE or {})
    except Exception:
        return None


def _datei_genannt(frage, name):
    """Steht der Dateiname MIT Kuerzel in der Frage ("...-ISO-11359-1--k9x2m4p7q1.pdf")?"""
    a = _abdruck_von(name)
    return bool(a) and re.search(r"\w-{1,2}%s(?![A-Za-z0-9])" % re.escape(a), frage or "", re.I) is not None


def _datei_in_frage(frage, titel):
    treffer = [t for t in (titel or []) if _datei_genannt(frage, t)]
    return treffer[0] if len(treffer) == 1 else None


def _teil_dokumente(nummer, teil, titel, kandidaten=()):
    pool = list(dict.fromkeys(list(kandidaten) + [t for t in titel if nummer in _flach(t)]))
    passend = []
    for t in pool:
        a = _katalogtitel(t)
        gefunden = _teilnummer(nummer, a.get("titel") or "") or _teilnummer(nummer, _titel_saubern(t))
        if gefunden == teil:
            passend.append(t)
    return passend


_KATALOG_GEMELDET = set()


def _katalogtitel(name):
    """Katalogangaben eines Dokuments, {} ohne Katalog. Ein Fehler wird einmal je Art gemeldet."""
    try:
        import bestand as _b
        return _b.angaben(name) or {}
    except Exception as e:
        if type(e).__name__ not in _KATALOG_GEMELDET:
            _KATALOG_GEMELDET.add(type(e).__name__)
            import sys
            print("[Assistent] Katalog fuer Normteile nicht lesbar, nur Dateinamen: %r" % e,
                  file=sys.stderr, flush=True)
        return {}


def kopie_gelesen(nummer, teil, kennung, gelesene):
    """Ist eine Kopie derselben Norm wie `kennung` schon gelesen (`gelesene`)?"""
    return any(g != kennung and _kopien(nummer, teil, kennung, g) for g in gelesene)


_JAHR_MIT_MONAT = r"(?<!\d)(?:19|20)\d{2}(?:[\-/.](?:0?[1-9]|1[0-2])(?!\d))?(?!\d)"


def _kopie_kern(nummer, teil, name):
    """(Titel, Name) ab dem Normteil, ohne Ausgabe (Jahr, Monat) und Kuerzel - gleich bei Kopien und
    Ausgaben derselben Norm; welche Ausgabe gilt, entscheidet _teil_wahl.
    Titel ohne den Teil: der ganze Titel; Name ohne den Teil: None; kein Titel: ''."""
    def hinter(text):
        m = re.search(_teil_muster(nummer, teil) + "(?:%s)?" % _AUSGABE, text)
        return (text[m.end():] if m else None), m is not None
    titel = _katalogtitel(name).get("titel") or ""
    rest, _ = hinter(titel)
    t = _flach(re.sub(_JAHR_MIT_MONAT, " ", titel if rest is None else rest))
    stamm = re.sub(r"(?:--[A-Za-z0-9]{6,}|-(?=[a-z0-9]*\d)[a-z0-9]{10})$", "", _titel_saubern(name))
    rest, da = hinter(stamm)
    return t, (_flach(re.sub(_JAHR_MIT_MONAT, " ", rest)) if da else None)


def _kopien(nummer, teil, a, b):
    """Sind a und b dieselbe Norm (gleicher Deckblatt-Titel, sonst gleicher Name ab dem Teil)?"""
    ta, na = _kopie_kern(nummer, teil, a)
    tb, nb = _kopie_kern(nummer, teil, b)
    if ta and tb:
        return ta == tb
    return na is not None and na == nb


def _kopie_rang(nummer, teil, name):
    """Reihenfolge unter den Dokumenten eines Normteils: die Norm selbst vor dem Bericht
    (_norm_staerke), vom Deckblatt bestaetigt vor nur ueber den Namen, Norm vorn im Namen, zuletzt
    der Name selbst - fest, unabhaengig von der Reihenfolge. Die Ausgabe waehlt _teil_wahl."""
    angabe = _katalogtitel(name)
    titel = angabe.get("titel") or ""
    name_t = _titel_saubern(name)
    return (-_norm_staerke(nummer, titel, name_t, angabe),
            -int(bool(teil) and _teilnummer(nummer, titel) == teil),
            -_norm_staerke(nummer, "", name_t, {}),
            name_t.lower())


def kopien_ordnen(nummer, teil, namen):
    """Die Dokumente eines Normteils in der Reihenfolge von _kopie_rang."""
    return sorted(namen, key=lambda n: _kopie_rang(nummer, teil, n))


_KURZ_DAVOR = r"(?:(?:DIN|EN|ISO|IEC|VDI|DVS|ASTM|VDA)[\s\-]*)+$"
_ALT_NEU = (r"(?P<aeltest>(?:ä|ae|a)ltest\w*|erst\w*)|(?P<alt>alt\w*|(?:ä|ae)lter\w*|fr(?:ü|ue)her\w*|vorig\w*|"
            r"vorherig\w*|abgel(?:ö|oe)st\w*|zur(?:ü|ue)ckgezogen\w*)|(?P<neu>neu\w*|aktuell\w*|g(?:ü|ue)ltig\w*|"
            r"j(?:ü|ue)ngst\w*)")


def gefragte_ausgabe(frage, nummer, teil):
    f = frage or ""
    for m in re.finditer(_teil_muster(nummer, teil) + _TEILENDE, f):
        rest = f[m.end():]
        j = (re.match(_AUSGABE_4, rest)
             or re.match(r"\s*,?\s*(?i:von|vom|aus|ausgabe|fassung|version|stand)\s+(?i:dem\s+jahr\s+)?\(?"
                         r"(?:\d{1,2}[/.])?((?:19|20)\d{2})(?!\d)", rest)
             or re.match(_AUSGABE_2, rest))
        if j:
            n = int(j.group(1))
            return n if n >= 100 else (1900 + n if n >= 50 else 2000 + n)
        davor = re.search(r"\b(?i:%s)\s+(?i:(?:ausgabe|fassung|version)\s+(?:der|von)\s+)?%s"
                          % (_ALT_NEU, _KURZ_DAVOR), f[:m.start()])
        danach = re.match(r"\s*(?:\(|,|\s(?i:in|nach)\s+(?:der|ihrer)?)?\s*\b(?i:%s)\s+(?i:ausgabe|fassung|version)"
                          % _ALT_NEU, rest)
        for w in (davor, danach):
            if w:
                return next(k for k in ("aeltest", "alt", "neu") if w.group(k))
    return None


def _jahr(nummer, teil, name):
    """Ausgabejahr eines Dokuments: aus dem Namen, sonst aus dem Deckblatt-Titel; 0 = unbekannt."""
    return _ausgabe(nummer, teil, _titel_saubern(name)) or _ausgabe(nummer, teil, _katalogtitel(name).get("titel") or "")


def _staerke(nummer, name):
    return -_kopie_rang(nummer, None, name)[0]


def _teil_wahl(nummer, teil, passend, wunsch=None):
    if not passend:
        return None, []
    reihe = kopien_ordnen(nummer, teil, passend)
    beste = _kopie_rang(nummer, teil, reihe[0])[0]
    spitze = [d for d in reihe if _kopie_rang(nummer, teil, d)[0] == beste]
    if not all(_kopien(nummer, teil, spitze[0], d) for d in spitze[1:]):
        return None, spitze
    jahre = {d: _jahr(nummer, teil, d) for d in spitze}
    datiert = sorted({j for j in jahre.values() if j})
    if not datiert:
        ziel = 0 if wunsch is None else None          # alle ohne Jahr: eine Ausgabe nicht pruefbar - fragen
    elif not all(jahre.values()):
        ziel = None                                   # datiert neben undatiert: die undatierte ist oft die aktuelle
    elif wunsch in (None, "neu"):
        ziel = datiert[-1]
    elif wunsch == "alt":
        ziel = datiert[0] if len(datiert) == 2 else None
    elif wunsch == "aeltest":
        ziel = datiert[0] if len(datiert) >= 2 else None
    else:
        ziel = wunsch
    wahl = [d for d in spitze if ziel is not None and jahre[d] == ziel]
    return (wahl[0], spitze) if wahl else (None, spitze)


def _teil_normen(nummer, teil, titel, kandidaten=()):
    return [d for d in _teil_dokumente(nummer, teil, titel, kandidaten) if _staerke(nummer, d) >= 1]


def ausgabe_dokumente(frage, nummer, teil, namen):
    """Die Dokumente der gemeinten Ausgabe eines Normteils unter `namen`, in der Reihenfolge von
    _kopie_rang - fuer die Waechter: nachgelesen wird nur in der Ausgabe der Antwort. Spielen keine
    Ausgaben mit, alle wie bisher; ist die Ausgabe unklar oder fehlt sie: []."""
    namen = list(namen)
    wunsch = gefragte_ausgabe(frage, nummer, teil)
    jahre = {d: _jahr(nummer, teil, d) for d in namen}
    if not wunsch and not any(jahre.values()):
        return kopien_ordnen(nummer, teil, namen)
    wahl, _ = _teil_wahl(nummer, teil, namen, wunsch)
    if not wahl:
        return []
    return [d for d in kopien_ordnen(nummer, teil, namen) if jahre[d] == jahre[wahl] and _kopien(nummer, teil, wahl, d)]


def ausgabe_fehlt(frage, namen):
    """Bleibt bei einem Normteil die Ausgabe offen (genanntes Jahr fehlt, datiert neben undatiert,
    "alt" bei drei Ausgaben): (Bezeichnung aus der Frage, vorhandene Normen) fuer die Rueckfrage -
    sonst (None, [])."""
    teile = normteile_der_frage(frage)
    if len(teile) != 1:
        return None, []
    nummer, teil = teile[0]
    wunsch = gefragte_ausgabe(frage, nummer, teil)
    normen = _teil_normen(nummer, teil, namen or [])
    if not normen or not (wunsch or any(_jahr(nummer, teil, d) for d in normen)):
        return None, []
    wahl, vorhanden = _teil_wahl(nummer, teil, normen, wunsch)
    if wahl:
        return None, []
    m = re.search(_NORMKURZ + _teil_muster(nummer, teil), frage or "")
    return (m.group(0).strip() if m else "%s-%s" % (nummer, teil)), vorhanden


def _nach_normteil(frage, titel, treffer, kandidaten):
    teile = normteile_der_frage(frage)
    if len(teile) != 1:
        return None
    nummer, teil = teile[0]
    if treffer or kandidaten:
        passend = _teil_dokumente(nummer, teil, titel, kandidaten or [treffer])
    else:
        passend = _teil_normen(nummer, teil, titel)
    wunsch = gefragte_ausgabe(frage, nummer, teil)
    if len(passend) > 1 and treffer in passend and not wunsch:
        return None
    wahl, spitze = _teil_wahl(nummer, teil, passend, wunsch)
    # Ein anderes Dokument genannt: nur eine Norm (ggf. mehrfach abgelegt) setzt sich durch.
    if wahl and (treffer is None or treffer in passend or all(_kopien(nummer, teil, wahl, d) for d in passend)):
        return wahl, [wahl]
    if spitze and (treffer is None or treffer in passend):
        return None, spitze
    return None


def nur_kopien(frage, namen):
    """Nennt die Frage genau einen Normteil, tragen ihn alle `namen`, und waehlt _teil_wahl darunter still?"""
    teile = normteile_der_frage(frage)
    if len(teile) != 1 or len(namen) < 2:
        return False
    nummer, teil = teile[0]
    if len(_teil_dokumente(nummer, teil, [], namen)) != len(namen):
        return False
    return _teil_wahl(nummer, teil, list(namen), gefragte_ausgabe(frage, nummer, teil))[0] is not None


def normteil_dokumente(frage, titel):
    """Nennt die Frage mehrere Normteile: je Teil das eine Dokument (Deckblatt vor Dateiname), in
    Fragereihenfolge - nur Normen, nur wenn _teil_wahl still waehlen darf. Sonst bleibt der Teil
    offen (Bestandssuche), nie eine falsche Ausgabe. Ein Teil allein oder keiner: []."""
    teile = normteile_der_frage(frage)
    if len(teile) < 2:
        return []
    aus = []
    for nummer, teil in teile:
        d = _teil_wahl(nummer, teil, _teil_normen(nummer, teil, titel or []),
                       gefragte_ausgabe(frage, nummer, teil))[0]
        if d and d not in aus:
            aus.append(d)
    return aus


_NORM_OHNE_TEIL = re.compile(r"\b(?:DIN|EN|ISO|IEC|VDI|DVS|ASTM|VDA)(?:[\s\-]+(?:EN|ISO|IEC))*[\s\-]*(\d{3,5})(?![\d\-])")


_NORMKOPF = r"(?:DIN|EN|ISO|IEC|VDI|DVS|ASTM|VDA)(?:[\s\-_]+(?:EN|ISO|IEC))*[\s\-_]*%s(?!\d)"


def _norm_staerke(nummer, titel, name, angabe):
    kopf = _NORMKOPF % re.escape(nummer)
    stamm = re.sub(r"^[a-z][a-z0-9_]*-", "", name)
    # Ganzer Name UND Stamm: "iso-527-2.pdf" sieht aus wie ein Bereichsvorsatz.
    if re.match(r"\s*" + kopf, titel or "", re.I) or re.match(kopf, name, re.I) or re.match(kopf, stamm, re.I):
        return 3
    if re.search(r"(?:^|[\-_\s])Normen?[\-_\s]+" + kopf, name, re.I):
        return 2
    typ = str(angabe.get("dokumenttyp") or "").lower()
    von_hand = angabe.get("kategorie_quelle") == "mensch" and "norm" in str(angabe.get("kategorie") or "").lower()
    typ_norm = bool(re.match(r"\s*(?:norm|standard|technical standard|norm/richtlinie)\b", typ)) \
        and not re.search(r"operating procedure|pruef|prüf", typ)
    if (von_hand or typ_norm) and re.search(
            r"(?<!\d)%s(?!\d)" % re.escape(nummer), (titel or "") + " " + name):
        return 1
    return 0


def norm_genannt(frage, name):
    """Nennt die Frage die Norm, die dieses Dokument ist? Teilnummer wie in
    _nach_normteil: erst der Deckblatt-Titel im Katalog, ohne ihn der Name."""
    return norm_staerke(frage, name) > 0


def norm_staerke(frage, name):
    return max([norm_staerke_teil(frage, name, nummer, teil) for nummer, teil in normziele(frage)] or [0])


def norm_staerke_teil(frage, name, nummer, teil):
    """Wie norm_staerke, fuer eine bestimmte Norm (Nummer, Teil oder None)."""
    if teil and _datei_genannt(frage, name):
        teil = None
    try:
        import bestand as _b
        angabe = _b.angaben(name) or {}
    except Exception:
        angabe = {}
    titel = angabe.get("titel") or ""
    name_t = _titel_saubern(name)
    staerke = _norm_staerke(nummer, titel, name_t, angabe)
    if not staerke:
        return 0
    if teil and (_teilnummer(nummer, titel) or _teilnummer(nummer, name_t)) != teil:
        return 0
    return staerke


def bindende_namensteile(frage, namen, quer=None):
    teile = [(w, k) for w, k in namensteile(frage, namen) if not (k and ausgeschlossen(frage, w))]
    kunden = [w for w, kunde in teile if kunde]
    if quer is None:
        quer = fragt_quer(frage, namen)
    return _kundennamen_buendeln(kunden or ([] if quer else [w for w, _k in teile]), namen)


def _kundennamen_buendeln(teile, namen):
    if len(teile) < 2:
        return teile
    muster = {t: re.compile(r"(?:^|[-_ .])%s(?=$|[-_ .])" % re.escape(_flach_mit_fugen(t))) for t in teile}
    gruppen = set()
    for n in namen or []:
        kunde = _flach_mit_fugen(_kunde_von(n) or "")
        g = frozenset(t for t in teile if kunde and muster[t].search(kunde))
        if len(g) >= 2:
            gruppen.add(g)
    gruppen = [g for g in gruppen if not any(g < h for h in gruppen)]
    aus = []
    for t in teile:
        drin = sorted((g for g in gruppen if t in g), key=lambda g: [teile.index(x) for x in teile if x in g])
        for g in drin:
            b = tuple(x for x in teile if x in g)
            if b not in aus:
                aus.append(b)
        if not drin:
            aus.append(t)
    return aus


def dokument_gemeint(frage, titel, streng=False):
    """Welches Dokument meint "Worum geht es in DVS 2213-1"?

    Nur bei einem eindeutigen Treffer wird zusammengefasst. Bei mehreren
    gleich guten Titeln ist eine Rueckfrage besser als eine Wahl auf gut
    Glueck - eine Zusammenfassung des falschen Dokuments faellt niemandem
    auf, weil sie ja plausibel klingt.
    """
    datei = _datei_in_frage(frage, titel)
    if datei:
        return datei, [datei]
    stark = _starkes_kennzeichen(frage, titel)
    if stark:
        return stark
    if len(normteile_der_frage(frage)) >= 2:
        return None, normteil_dokumente(frage, titel)
    treffer, kandidaten = _dokument_gemeint(frage, titel, streng)
    teile = normteile_der_frage(frage)
    if len(teile) == 1 and (treffer or kandidaten):
        rest = re.sub(_NORMKURZ + _teil_muster(*teile[0]) + "(?:%s)?" % _AUSGABE, " ", frage or "")
        if not any(_dokument_gemeint(rest, titel, streng)):
            treffer, kandidaten = None, []
    # Auch ohne Worttreffer: "Was sagt ISO 527-2 Ausgabe 1996 zu 1A?" nennt den Teil eindeutig.
    nach_teil = _nach_normteil(frage, titel or [], treffer, kandidaten)
    if nach_teil:
        return nach_teil
    return treffer, kandidaten


_ALLERWELT_DOKWORT = re.compile(
    r"^(?:seiten?|folien?|bild(?:er|ern|es)?|fotos?|abbildung(?:en)?|tabellen?|dokument(?:e|en|es|s)?|"
    r"dateien|datei|bericht(?:e|en|es|s)?|anh(?:ae|ä)nge(?:n)?|anhang(?:s|es)?|"
    # Kunde und Auftrag stehen in jedem Dateinamen <Bereich>-<Kunde>-<Auftrag>-...
    r"kunden?|auftrag(?:s|es)?|auftr(?:ae|ä)ge(?:n)?)$", re.I)


_VERBTEIL = re.compile(r"^(?:zusammen|zusammenfassen|zusammenfasse|zusammengefasst|zusammenfassung|fass|fasse|fasst|"
                       r"lies|lese|lesen|zeig|zeige|zeigen|gib|beschreib|beschreibe|erklaer|erklaere|nenn|nenne)$", re.I)


def _allerweltswort(wort):
    return bool(_ALLERWELT_DOKWORT.match(_flach(wort or ""))) or bool(_VERBTEIL.match(_flach(wort or "")))


# Titel in Anfuehrungszeichen: „...“, "...", “...”, »...«.
_ZITIERTER_TITEL = re.compile(r"[„“\"»«]([^„“”\"»«\n]{2,80})[“”\"«»]")


def _starkes_kennzeichen(frage, titel):
    """(Dokument, [Dokument]) oder (None, [mehrere]) bei einem Titel in Anfuehrungszeichen - mit Auftragsnummer
    nur unter den Dokumenten dieses Auftrags; sonst None (die Wortsuche entscheidet)."""
    woerter = [w for z in _ZITIERTER_TITEL.findall(frage or "") for w in re.findall(r"[A-Za-zÄÖÜäöüß0-9]+", z)
               if w.lower() not in _FUELLWORT]
    if not woerter or not titel:
        return None
    nummern = re.findall(r"(?<!\d)\d{5,6}(?!\d)", re.sub(r"[„“\"»«][^„“”\"»«\n]*[“”\"«»]", " ", frage or ""))

    def traegt(t, w):
        teile = [x for x in re.split(r"[^0-9a-z]+", _flach_mit_fugen(t)) if x]
        f = _flach(w)
        return f in teile or (len(f) >= 4 and f in _flach(t))
    pool = [t for t in titel if all(re.search(r"(?<!\d)%s(?!\d)" % n, t) for n in nummern)] if nummern else list(titel)
    treffer = [t for t in pool if all(traegt(t, w) for w in woerter)]
    if len(treffer) == 1:
        return treffer[0], treffer
    if treffer:
        return None, treffer
    return None


def _ortszahlen(text):
    return {m.group(2) for m in re.finditer(r"([A-Za-zÄÖÜäöüß]+)\s*(\d{1,4})(?!\d)", text or "")
            if _allerweltswort(m.group(1))}


def _unterscheidet(wort, ortszahlen):
    """Unterscheidet das Wort ein Dokument? Kein Allerweltswort, keine Ortszahl, kein Zweibuchstaben-Rest."""
    if _allerweltswort(wort):
        return False
    if wort.isdigit():
        return wort not in ortszahlen
    return len(wort) >= 3


_MENGENFRAGE = re.compile(r"\b(?:welche[rsnm]?|gibt\s+es|gab\s+es|alle[nmrs]?|wie\s*viele?|wem|wer)\b", re.I)


def _beugung_erlaubt(frage):
    return not (_MENGENFRAGE.search(frage or "") or _ist_bestandsfrage(frage or ""))


def _im_titel(wort, flach_titel, beugung=True):
    """Wort im Dateinamen - mit beugung auch im Dativ Plural: "Messwerten" trifft "Tabelle-Messwerte".
    Nur das End-n nach e; eine breitere Stammbildung ("Pruefungen" -> "Pruefung", "angeboten" ->
    "Angebot") machte Querfragen zu Fragen an ein Dokument (quertest)."""
    w = _flach(wort)
    if w in flach_titel:
        return True
    return beugung and len(w) >= 7 and w.endswith("en") and w[:-1] in flach_titel


def _dokument_gemeint(frage, titel, streng=False):
    if not titel:
        return None, []
    # Erst der Katalog (Verfasser, Titel) - der weiss mehr als Dateinamen.
    try:
        k_hit, k_kand = _aus_katalog(frage, titel)
    except Exception:
        k_hit, k_kand = None, []
    if k_hit:
        return k_hit, [k_hit]
    if len(k_kand) > 1:
        return None, k_kand
    for m in re.finditer(r"\b([A-Z]{2,5}(?:\s+[A-Z]{2,3})?)[\s\-]?(\d{3,5}(?:[\-\.]\d+)*)", frage or ""):
        kz = _flach(m.group(1) + m.group(2))
        if len(kz) < 5:
            continue
        anf = [t for t in titel if _flach(t).startswith(kz)]
        if len(anf) == 1:
            return anf[0], anf
        if len(anf) > 1:
            return None, anf
    kern = re.sub(r"^.*?(?:in|von|zu|ueber|über|des|der)\s+", "",
                  frage.strip(), flags=re.I)
    kern = kern.strip(" ?.,;:\"'„“")
    if len(kern) < 3:
        return None, []

    flach_kern = _flach(kern)
    _orte = _ortszahlen(frage)
    _beugung = _beugung_erlaubt(frage)
    _nur_allerwelt = all(_allerweltswort(w) or w.lower() in _FUELLWORT or w.lower() in _UNSPEZIFISCH or w in _orte
                         for w in re.findall(r"[A-Za-zÄÖÜäöüß0-9]+", kern))
    treffer = [t for t in titel
               if flach_kern and not _nur_allerwelt and (flach_kern in _flach(t)
                                                         or _flach(t) in flach_kern)]
    if len(treffer) == 1:
        return treffer[0], treffer
    if treffer:
        return None, treffer

    # Zweiter Versuch mit Punkten statt alles-oder-nichts: Wie viele der
    # aussagekraeftigen Woerter stecken im Titel? Der beste Titel gewinnt,
    # aber nur wenn er allein vorn liegt.
    woerter = [w for w in re.findall(r"[A-Za-zÄÖÜäöüß0-9]{2,}", kern)
               if w.lower() not in _FUELLWORT]
    if not woerter:
        g = _generisch_gemeint(frage, titel)
        return (g, [g]) if g else (None, [])
    punkte = {}
    for t in titel:
        flach_titel = _flach(t)
        if streng:
            teile = [x for x in re.split(r"[^0-9a-z]+", _flach_mit_fugen(t)) if x]
            getroffen = [w for w in woerter
                         if (any(x.startswith(_flach(w)) for x in teile) if len(_flach(w)) <= 4
                             else _im_titel(w, flach_titel, _beugung))]
        else:
            getroffen = [w for w in woerter if _im_titel(w, flach_titel, _beugung)]
        if not any(_unterscheidet(w, _orte) for w in getroffen):
            continue
        # Lange Woerter wiegen schwerer: "Klangpruefung" sagt mehr als "1".
        punkte[t] = sum(len(_flach(w)) for w in getroffen)
    if not punkte:
        # Kein Titelwort in der Frage - der haeufigste Fall auf einer
        # kleinen Anlage: "Fasse mir die Dissertation zusammen" nennt
        # keinen Namen, meint aber offensichtlich das einzige Dokument.
        g = _generisch_gemeint(frage, titel)
        return (g, [g]) if g else (None, [])
    sortiert = sorted(punkte.items(), key=lambda x: -x[1])
    beste = [t for t, p in sortiert if p == sortiert[0][1]]
    # Mindestens ein Wort mit Substanz muss getroffen sein - sonst reicht
    # schon ein gemeinsames "2213", um das falsche Dokument zu waehlen.
    if sortiert[0][1] < 5:
        return None, list(punkte)
    if len(beste) == 1 and streng and _kunststoff_widerspruch(frage, beste[0]):
        return None, beste
    if len(beste) == 1:
        return beste[0], beste
    return None, beste


# Kunststoff-Kurzzeichen (DIN EN ISO 1043-1, Auswahl)
_KUNSTSTOFFE = frozenset("""
pa pp pe ps pc pet pbt pom pvc abs pmma peek pps pur tpe tpu ppa psu pes pei lcp hdpe ldpe pla san asa ppe
""".split())


# Auch Alltagswoerter ("am PC", "pur", "Abs. 3"): nur mit Kontext.
_KUNSTSTOFFE_MEHRDEUTIG = frozenset("pc abs pur ps pes san pla".split())


def _kunststoffe(text):
    """Kurzzeichen, die als Kunststoff gemeint sind: eigenstaendig in Grossbuchstaben
    oder mit Kontext (Ziffer, "-GF", "PC/ABS"). "Abs. 3": mehrdeutig, ohne Kontext."""
    t = text or ""
    gefunden = set()
    for m in re.finditer(r"(?<![A-Za-z])([A-Za-z]{2,4})(?![A-Za-z])", t):
        w, kl = m.group(1), m.group(1).lower()
        nach = t[m.end():m.end() + 4]
        if kl not in _KUNSTSTOFFE:
            continue
        kontext = (re.match(r"\s?\d|-(?:GF|GK|CF|MD)|/[A-Za-z]{2,4}", nach)
                   or t[max(0, m.start() - 1):m.start()] == "/")
        if kontext or (w.isupper() and kl not in _KUNSTSTOFFE_MEHRDEUTIG):
            gefunden.add(kl)
    return gefunden


def kunststoffe_dokument(name):
    """Kunststoffe laut Dateiname und Katalog (Titel, Themen, Schlagworte) - ohne Volltext."""
    aus = _kunststoffe(_titel_saubern(name).rsplit("--", 1)[0])
    try:
        import bestand as _b
        a = _b.angaben(name) or {}
    except Exception:
        a = {}
    for feld in [a.get("titel")] + list(a.get("themen") or []) + list(a.get("schlagworte") or []):
        aus |= _kunststoffe(str(feld or ""))
    return aus


_FUELLSTOFF = re.compile(r"(?:gf|gk|cf|md)\d*|\d+")


def ohne_werkstoff(wort, werkstoffe):
    """Das Wort ohne die gefragten Kunststoff-Kurzzeichen und ihre Fuellstoffe: 'PP-GF30-Proben' ->
    'Proben', ' pp gf' -> ''. Steht kein gefragter Kunststoff darin, bleibt es, wie es ist."""
    teile = [t for t in re.split(r"[\s\-/|]+", wort or "") if t]
    rest = [t for t in teile if not (t.lower().rstrip("0123456789") in (werkstoffe or ())
                                     or _FUELLSTOFF.fullmatch(t.lower()))]
    if len(rest) == len(teile) or not any(t.lower().rstrip("0123456789") in (werkstoffe or ()) for t in teile):
        return wort
    return "-".join(rest)


def _kunststoff_widerspruch(frage, titel):
    gefragt = _kunststoffe(frage)
    if not gefragt:
        return False
    im_dok = kunststoffe_dokument(titel)
    return bool(im_dok and not gefragt & im_dok)


_BINDET_NIE = frozenset("""
kunde kunden kundin firma firmen auftrag auftrags auftraege auftraegen auftraggeber auftraggebers auftraggebern
auftraggeberin werk werke werks werken unternehmen projekt projekte projekts projekten
""".split())


def namensteile(frage, namen, anteil=0.25, eng=False):
    """Woerter der Frage, die als Teil von Dateinamen vorkommen, aber in hoechstens
    `anteil` der Namen (Kunde, Auftragsnummer, Bauteil) - [(wort, kunde)]. kunde: steht
    in einem Namen direkt hinter dem Bereich (Kundenstelle) oder, in den meisten seiner
    Namen, vor der Auftragsnummer ("Firma-GmbH-Ort-470001": auch der Ort). eng: nur die Kundenstelle."""
    bewerte = _namensteil_bewerter(namen, anteil, eng)
    klein = _klein_geschrieben(frage)
    aus = []
    for w in re.findall(_WORT_MIT_STRICH, frage or ""):
        kunde = bewerte(w, klein)
        if kunde is not None:
            aus.append((w, kunde))
        else:
            aus += [(v, True) for v in _kundenvorsatz(w, bewerte, klein)]
    return aus


_WORT_MIT_STRICH = r"[A-Za-zÄÖÜäöüß0-9]+(?:-[A-Za-zÄÖÜäöüß0-9]+)*"


def _klein_geschrieben(text):
    """Schreibt der Text klein ("wie lief der musterwerk-auftrag?")? Dann sagt die Schreibung nichts, ein
    Kundenname kann klein stehen. Steht nach dem ersten Wort ein grosses Wort, ist ein kleines Verb oder
    Adjektiv ("Welche technische Daten ..."), kein Kundenname."""
    return not any(re.match(r"[A-ZÄÖÜ][a-zäöüß]", w) for w in re.findall(_WORT_MIT_STRICH, text or "")[1:])


def _namensteil_bewerter(namen, anteil=0.25, eng=False):
    """wort -> None (kein Namensteil) oder kunde (True/False), wie in namensteile beschrieben."""
    namen = list(namen or [])
    import wortsuche
    flach = [_flach_mit_fugen(re.sub(r"\.(md|pdf|docx?|xlsx?)$", "", n, flags=re.I)) for n in namen]
    vor_auftrag = {}
    for f in flach:
        m = _KUNDE_AUFTRAG.match(f)
        vor_auftrag[f] = m.group(1) if m else ""

    def kundenstelle(f):
        m = re.match(r"[a-z][a-z0-9_]*-([^-_ .]+)", vor_auftrag[f])
        return m.group(1) if m else None

    def einem_kunden(treffer, rx):
        """Die Kundenstelle, zu der das Wort gehoert: steht es in >= 80 % seiner Namen vor der Auftragsnummer
        und tragen diese an der Kundenstelle zu >= 80 % dasselbe Wort, von hoechstens einem weiteren Kunden
        gestoert ("Hans-Musterwerk-GmbH": Musterwerk gehoert zu Hans, GmbH zu vielen). Sonst None."""
        stellen = [kundenstelle(f) for f in treffer if rx.search(vor_auftrag[f])]
        if len(stellen) < 0.8 * len(treffer):
            return None
        haeufig = max(set(stellen), key=stellen.count)
        if not haeufig or stellen.count(haeufig) < 0.8 * len(treffer) or len(set(stellen)) > 2:
            return None
        return haeufig

    def lage(w):
        rx = re.compile(r"(?:^|[-_ .])%s(?=$|[-_ .])" % re.escape(_flach_mit_fugen(w)))
        treffer = [f for f in flach if rx.search(f)]
        an_kundenstelle = sum(1 for f in treffer
                              if re.match(r"[a-z][a-z0-9_]*-%s(?=$|[-_ .])" % re.escape(_flach_mit_fugen(w)), f))
        return treffer, rx, an_kundenstelle

    def bewerte(w, klein=False):
        """klein: die Frage schreibt klein (_klein_geschrieben) - dann bindet auch ein kleines Wort ab vier
        Zeichen, aber nur als Name genau eines Kunden."""
        kl = w.lower()
        gross = w[0].isupper() or w[0].isdigit()
        if len(w) < 3 or not (gross or (klein and len(w) >= 4)) or kl in _FUELLWORT or kl in _UNSPEZIFISCH \
                or kl in _ART_WORTE or kl in _KUNSTSTOFFE or kl in wortsuche.HAEUFIG or _flach(w) in _BINDET_NIE:
            return None
        treffer, rx, an_kundenstelle = lage(w)
        if not treffer:
            return None
        if not gross:
            return True if einem_kunden(treffer, rx) and (an_kundenstelle > 0 or not eng) else None
        # Ein grosser Kunde traegt viele Namen, steht dort aber an der Kundenstelle - oder, bei mehrteiligem
        # Namen, dahinter in den Namen genau dieses Kunden ("Hans-Musterwerk": gefragt wird nach Musterwerk).
        if len(treffer) <= max(1, anteil * len(namen)) or an_kundenstelle >= 0.8 * len(treffer) \
                or einem_kunden(treffer, rx):
            im_kundennamen = sum(1 for f in treffer if rx.search(vor_auftrag[f]))
            return an_kundenstelle > 0 or (not eng and im_kundennamen >= 0.8 * len(treffer))
        return None

    def auftragsnamen(teile):
        """Wie viele Namen "Bereich-<teile[0]>-...-<Auftragsnummer>" tragen alle Teile vor der Nummer?
        Beim grossen Kunden mit mehrteiligem Namen zaehlt auch "Bereich-<Kundenstelle>-<teile[0]>-..."."""
        rx = [re.compile(r"(?:^|[-_ .])%s(?=$|[-_ .])" % re.escape(_flach_mit_fugen(t))) for t in teile]
        vorn = re.compile(r"[a-z][a-z0-9_]*-%s(?=$|[-_ .])" % re.escape(_flach_mit_fugen(teile[0])))
        treffer, rx0, _k = lage(teile[0])
        stelle = einem_kunden(treffer, rx0) if len(treffer) > max(1, anteil * len(namen)) else None
        return sum(1 for f in flach if vor_auftrag[f] and (vorn.match(vor_auftrag[f]) or
                                                          (stelle and kundenstelle(f) == stelle))
                   and all(r.search(vor_auftrag[f]) for r in rx))
    bewerte.auftragsnamen = auftragsnamen
    return bewerte


def _kundenvorsatz(wort, bewerte, klein=False):
    teile = wort.split("-")
    aus, i = [], 0

    def kunde(vorn):
        return bewerte(vorn, klein) is True and bewerte.auftragsnamen(aus + [vorn]) >= (1 if aus else 2)
    while i < len(teile) - 1:
        j = next((j for j in range(len(teile) - 1, i, -1) if kunde("-".join(teile[i:j]))), None)
        if j is None:
            break
        aus.append("-".join(teile[i:j]))
        i = j
    if aus and not re.match(r"[A-Za-zÄÖÜäöüß]{3}|\d", teile[i]):
        return []
    return aus


def kundenvorsatz_loesen(text, namen):
    """Der Text mit getrenntem Kundenvorsatz ("Firma-Pumpengehaeuse" -> "Firma Pumpengehaeuse"):
    Suchwoerter und Wortverzeichnis sehen dann Kunde und Grundwort einzeln, wie bei "von Firma"."""
    bewerte = _namensteil_bewerter(namen)
    klein = _klein_geschrieben(text)

    def trenne(m):
        w = m.group(0)
        if "-" not in w or bewerte(w, klein) is not None:
            return w
        vorn = _kundenvorsatz(w, bewerte, klein)
        return " ".join(vorn + [w[len("-".join(vorn)) + 1:]]) if vorn else w
    return re.sub(_WORT_MIT_STRICH, trenne, text or "") if namen else (text or "")


def traegt_namensteil(name, teile):
    """Traegt der Name einen der Teile? Ein Tupel (Kundenname mit Standort) zaehlt nur ganz."""
    f = _flach_mit_fugen(name or "")

    def traegt(t):
        return re.search(r"(?:^|[-_ .])%s(?=$|[-_ .])" % re.escape(_flach_mit_fugen(t)), f)
    return any(all(traegt(x) for x in t) if isinstance(t, tuple) else traegt(t) for t in teile)


# Bezug auf Bestand, Kunden, Auftraege, Dokumente, einen Einzelfall oder den Gespraechsverlauf.
_BESTANDSBEZUG = re.compile(
    r"\b(?:bei\s+uns|unser\w*|wir|uns|ihr|euch|eure?\w*|bestand\w*|hinterlegt\w*|vorliegend\w*"
    r"|dokument\w*|unterlage\w*|bericht\w*|datenbl(?:ä|ae)tt\w*|angebot\w*|auftr(?:a|ä|ae)g\w*|rechnung\w*"
    r"|kunde\w*|projekt\w*|charge\w*|probe(?!k(?:ö|oe)rper)\w*|lieferant\w*|laut|norm|normen|richtlinie\w*|dissertation\w*"
    r"|arbeit|lehrgang\w*|katalog\w*|pr(?:ü|ue)fungsfrage\w*"
    r"|dazu|davon|dessen|deren|dabei|daraus|darin|dort|hierzu|hier|diese[rsmn]?|jene[rsmn]?|oben|vorhin|zuvor"
    r"|wurden?|war(?:en)?|hatten?|festgestellt|untersucht|geliefert"
    r"|schaden\w*|schadhaft\w*|st(?:ö|oe)rung\w*|st(?:ö|oe)rfall\w*|fehlercode\w*|abhilfe|was\s+tun"
    r"|hochlad\w*|lade\s+ich|anlage|ki4ki|bild\w*|abbildung\w*|grafik\w*|seite\w*|export\w*"
    r"|zusammenfass\w*|fasse"
    r"|technikum\w*|labor\w*|institut\w*|hersteller\w*|empfiehlt|empfohlen\w*|gilt\s+(?:bei|im)"
    r"|[\w-]*messungen)\b", re.I)
_FRAGEFORM = re.compile(r"\?|^\s*(?:erkl(?:ä|ae)r\w*|beschreib\w*|nenn\w*)\b"
                        r"|\b(?:wer|was|wann|wo|wie|welch\w*|warum|wieso|weshalb|gibt\s+es)\b", re.I)
# Bezeichnung mit Ziffern, die kein Kunststoff-Kurzzeichen ist ("A3K", "1140L4"): ein Handelsprodukt.
_PRODUKTCODE = re.compile(r"(?<![\w-])(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{2,}")
# Normbezeichnung samt Nummer, Teil und Ausgabe ("DIN EN ISO 527-5", "UL 94", "ASTM D638", "VDI 2006 Blatt 1").
_NORMBEZEICHNUNG = re.compile(
    r"(?:\b[Nn]orm\s+)?\b(?:DIN|EN|ISO|IEC|VDI|VDE|DVS|DVGW|ASTM|VDA|UL|SAE|ANSI|JIS|BS|NF|IPC)"
    r"(?:[\s\-/]+(?:EN|ISO|IEC|TS|TR|PAS))*[\s\-]*[A-Z]?\d{1,5}(?:\s*[\-–.]\s*\d{1,4})*"
    r"(?:\s*(?:Teil|Blatt|Part)\s*\d{1,2})?(?:\s*:\s*\d{4})?(?!\w)")
# "Was kommt in Teil 2 dazu?": hinzukommen, kein Rueckverweis.
_HINZU = re.compile(r"\bkomm\w*\s+\S[^.?!]{0,60}?\s+dazu\b", re.I)
_KUERZEL = re.compile(r"[A-Z]{2,4}")
# Dateiname einer Norm: Abschnitt "Norm(en)" ("...-Normen-DIN-53756-Lagerung-...").
_NORMDOKUMENT = re.compile(r"(?:^|[-_ .])normen?(?=$|[-_ .])")
_ERGEBNISWORT = re.compile(
    r"\b(?:ergibt|ergeben|ergebnis\w*|pr(?:ü|ue)fergebnis\w*|messwert\w*|erf(?:ü|ue)ll\w*|zul(?:ä|ae)ssig\w*"
    r"|konform\w*|eingehalten|einhalten|(?:ü|ue)berschritten|unterschritten"
    r"|riss|risse[sn]?|bruch|bruchs|br(?:ü|ue)che|ursache\w*|befund\w*)\b"
    r"|\bin\s+ordnung\b|(?<!\w)n?\.?\s?i\.\s?o\.|\bh(?:ä|ae)lt\b[^.?!]{0,60}?\bein\b"
    r"|\b(?:kommt|kommen)\b[^.?!]{0,60}?\bheraus\b|\bpass(?:t|en)\b[^.?!]{0,40}?\bzu[rm]?\b", re.I)
# Ergebnis in der Vergangenheit: ein bestimmter Vorgang ("Was ergab die TMA?", "Was ist schiefgelaufen?").
_ERGEBNIS_VORBEI = re.compile(r"\b(?:ergab|ergaben|herausgekommen|schiefgelaufen|schiefgegangen)\b"
                              r"|\b(?:kam|kamen)\b[^.?!]{0,60}?\bheraus\b", re.I)
_SCHADEN_VORBEI = re.compile(r"\b(?:gerissen|gebrochen|zerbrochen|ausgefallen|gescheitert|verzogen)\b"
                             r"|\b(?:hat|haben|hatte|hatten)\b[^.?!]{0,60}?\bversagt\b"
                             r"|\b(?:hat|haben|hatte|hatten|ist|sind|war|waren)\b[^.?!]{0,60}?\bverf(?:ä|ae)rbt\b", re.I)
_BESTIMMTES_STUECK = re.compile(r"\b(?:der|die|das|dem|den|des|im|am|beim|vom|zum)\s+[A-Za-zÄÖÜäöüß]", re.I)
# Lehrbuchformen: "ergibt sich", der Bedingungssatz ("wenn ... ueberschritten wird") und "man".
_ERGEBNIS_REFLEXIV = re.compile(r"\b(?:ergibt|ergeben)\s+sich\b", re.I)
_BEDINGUNGSSATZ = re.compile(r"\b(?:wenn|falls|sobald)\b[^,.?!;]*", re.I)
_MAN = re.compile(r"\bman\b", re.I)
_MESSNOMEN_BESTIMMT = re.compile(r"\b(?:das|die|der|dem|den|des|im|beim|vom|zum)\s+(?:pr(?:ü|ue)f)?"
                                 r"(?:ergebnis\w*|messung\w*|messwert\w*|kurve\w*)\b", re.I)
# ... ein bestimmtes Pruefstueck ("das Bauteil", "beim Muster", "das Teil") ...
_PRUEFSTUECK = re.compile(r"\b(?:das|die|der|dem|den|des|beim|im|am|vom|zum|diese[rsmn]?)\s+"
                          r"(?:bauteil\w*|muster|mustern)\b|\bdas\s+teil\b", re.I)
# ... oder ein Verfahrenskuerzel mit bestimmtem Artikel ("die TMA", "der DSC").
_KUERZEL_BESTIMMT = re.compile(r"\b(?i:der|die|das|dem|den|des|beim|im|vom|zur|zum|diese[rsmn]?)\s+"
                               r"([A-Z]{2,4})(?![\wÄÖÜäöüß])")
_DEMONSTRATIV = re.compile(r"\b(?:diese[rsmn]?|unser\w*|eure?\w*)\b", re.I)


def _bestimmter_bezug(f):
    return bool(_DEMONSTRATIV.search(f) or _MESSNOMEN_BESTIMMT.search(f) or _PRUEFSTUECK.search(f)
                or any(not _kunststoffe(m.group(1)) for m in _KUERZEL_BESTIMMT.finditer(f)) or rueckverweis(f))


def ergebnisbezug(frage):
    """Fragt die Frage nach dem Ergebnis einer bestimmten Pruefung oder ob ein bestimmtes Stueck eine Norm
    erfuellt? Das Ergebniswort zaehlt nur mit bestimmtem Bezug und nicht in Lehrbuchformen ("man",
    "ergibt sich", "wenn ..."); ein Pruefstueck nur zusammen mit Ergebnis- oder Normwort."""
    f = frage or ""
    if _ERGEBNIS_VORBEI.search(f):
        return True
    rest = _BEDINGUNGSSATZ.sub(" ", _ERGEBNIS_REFLEXIV.sub(" ", f))
    if _ERGEBNISWORT.search(rest) and not _MAN.search(rest) and _bestimmter_bezug(rest):
        return True
    if _SCHADEN_VORBEI.search(rest) and not _MAN.search(rest) and _BESTIMMTES_STUECK.search(rest):
        return True
    return bool(_PRUEFSTUECK.search(f) and nennt_norm(f))


# Rueckverweis "das/es/dies" als Pronomen: danach Satzende, Partikel, Praeposition oder (bei Grossschreibung) ein
# klein geschriebenes Verb oder Adverb. Vor einem Nomen ist "das" Artikel.
_PRONOMEN_VOR = frozenset("""auch so genau denn eigentlich noch dann jetzt hier da ueberhaupt überhaupt schon immer
    nicht wirklich konkret nun bitte nur eher mal gemeint fuer für auf bei beim mit nach zu zur zum im in an am aus
    von vom ueber über unter gegen ohne durch vor bis um""".split())
_EXPLETIV = re.compile(r"\b(?:kommt|kam|kommen|gibt|gab|geht|ging|handelt|lohnt)\s+es\b|\bes\s+(?:gibt|gab)\b",
                       re.I)


def rueckverweis(frage):
    """"Wie funktioniert das genau?", "Gilt das auch fuer PP?": "das/es/dies" verweist auf etwas davor.
    Unabhaengig von der Grossschreibung; schreibt der Mensch alles klein, gilt nur Satzende, Partikel
    oder Praeposition danach ("wie funktioniert das spritzgiessen?" bleibt ein Artikel)."""
    f = entkleiden(frage)
    if not f:
        return False
    klein = f[:1].islower()
    expletiv = [m.span() for m in _EXPLETIV.finditer(f)]
    for m in re.finditer(r"\b(das|es|dies)\b", f, re.I):
        if any(a <= m.start() < b for a, b in expletiv):
            continue
        folge = re.findall(r"[A-Za-zÄÖÜäöüß0-9][\w-]*|[?.!,;:]", f[m.end():])[:2]
        nach = folge[0] if folge else "?"
        if not nach[0].isalnum() or nach.lower() in _PRONOMEN_VOR or m.group(1).lower() == "es":
            return True
        if klein or nach[0].isupper() or nach[0].isdigit():
            continue
        # klein geschrieben: Verb oder Adverb - ausser einem Adjektiv vor einem Nomen ("das neue Verfahren")
        if not (len(folge) > 1 and folge[1][0].isupper()):
            return True
    return False


_GEMESSEN = re.compile(r"\bgemessen\b", re.I)
_PRAESENS_PASSIV = re.compile(r"\b(?:wird|werden)\b", re.I)


def nennt_norm(frage):
    return bool(_NORMBEZEICHNUNG.search(frage or ""))


def fremde_norm(frage, faden_dok):
    f = frage or ""
    return bool(faden_dok and _NORMBEZEICHNUNG.search(f)) and \
        not any(norm_staerke(m.group(0), faden_dok) for m in _NORMBEZEICHNUNG.finditer(f))


def allgemeine_fachfrage(frage, namen, faden_dok=None):
    f = entkleiden(frage)
    if fremde_norm(f, faden_dok):
        faden_dok = None
    if not f or faden_dok or not _FRAGEFORM.search(f) or len(f) > 300:
        return False
    if nennt_kunde_oder_auftrag(f, namen):
        return False
    if ergebnisbezug(f):
        return False
    if _GEMESSEN.search(f) and not _PRAESENS_PASSIV.search(f):
        return False
    ohne = _HINZU.sub(" ", _NORMBEZEICHNUNG.sub(" ", f))
    if (_FOLGE_START.match(ohne) or _BESTANDSBEZUG.search(ohne) or _AUFTRAGSNUMMER.search(ohne)
            or _NORM_OHNE_TEIL.search(ohne) or _NORMTEIL.search(ohne) or len(optionen_finden(f)) >= 2):
        return False
    if any(not _kunststoffe(w) for w in _PRODUKTCODE.findall(ohne)):
        return False
    # Kunststoff- und Verfahrenskuerzel ("PA6", "TMA") stehen auch in Dateinamen, machen die Frage aber
    # nicht speziell; Kunden sind oben schon ausgeschlossen. Ebenso Titelwoerter von Normen ("Druckversuch").
    teile = [w for w, _k in namensteile(ohne, namen) if not _kunststoffe(w) and not _KUERZEL.fullmatch(w)]
    if teile:
        normen = [n for n in namen if _NORMDOKUMENT.search(_flach_mit_fugen(n))
                  or any(norm_staerke(m.group(0), n) for m in _NORMBEZEICHNUNG.finditer(f))]
        teile = [w for w in teile
                 if not all(n in normen for n in namen if traegt_namensteil(n, [w]))]
    return not teile


_FELDER = {"katalog": None, "je_name": {}}


def _katalog_felder(name, bestand):
    geladen = bestand.laden()
    if _FELDER["katalog"] is not geladen:
        _FELDER["katalog"], _FELDER["je_name"] = geladen, {}
    f = _FELDER["je_name"].get(name)
    if f is None:
        a = bestand.angaben(name) or {}
        f = [(_flach(x), " " + " ".join(_worte_von(x))) for x in
             ([a.get("titel"), name] + list(a.get("schlagworte") or []) + list(a.get("themen") or [])
              + list(a.get("methoden") or []) + [a.get("teilgebiet"), a.get("gebiet"), a.get("kurzfassung")]) if x]
        _FELDER["je_name"][name] = f
    return f


def katalog_punkte(woerter, namen):
    """{name: Zahl der Woerter, die Titel, Name, Themen oder Kurzfassung treffen} -
    dieselbe Pruefung wie _katalog_treffer, aber ein Durchgang fuer alle Woerter."""
    try:
        import bestand
    except Exception:
        return {}
    pruefer = []
    for w in dict.fromkeys((x or "").strip().lower() for x in woerter):
        gruppen = _stichwort_gruppen(w) if len(w) >= 3 else None
        if gruppen:
            # Wie _gruppe_trifft_vor, die Gruppenwoerter einmal gefaltet; ein leeres trifft nie.
            alle = [[_flach(x) for x in g] for g in gruppen] + \
                   [[_flach(_wortstamm(x) or x) for x in g] for g in gruppen]
            alle = [g for g in alle if g and all(g)]
            if alle:
                pruefer.append(alle)
    punkte = {}
    if not pruefer:
        return punkte

    def trifft(xf, flach, worte):
        return (" " + xf) in worte if len(xf) <= 4 else xf in flach
    for n in namen:
        felder = _katalog_felder(n, bestand)
        p = sum(1 for alle in pruefer
                if any(all(trifft(xf, fl, wo) for xf in g) for g in alle for fl, wo in felder))
        if p:
            punkte[n] = p
    return punkte


_ERGEBNISFRAGE = re.compile(r"ursache|verursach|ergebnis|befund|\bmesswerte?n?\b|resultat|herausgefunden|"
                            r"herausgekommen|festgestellt|gemessen|\bergab\b|\bergeben\b|\bworan\b", re.I)
_ANGEBOTSFRAGE = re.compile(r"angebot|\bpreis|\w*kost", re.I)
_ERGEBNIS_PARTIZIP = re.compile(r"\b(?:bestimmt|ermittelt|gepr(?:ü|ue)ft)\b", re.I)
_HILFSVERB_VERGANGEN = re.compile(r"\b(?:habe|hast|hat|haben|habt|hatten?|wurden?|worden)\b", re.I)
_VERFAHRENSFRAGE = re.compile(
    r"(?:^|[,;:]\s*|\bund\s+)(?:wie|womit|auf\s+welche\s+(?:art|weise))\b"
    r"(?!\s+(?:hoch|gro(?:ß|ss)|viel|lang|stark|weit|oft|schwer|dick|breit|tief|gut|schlecht)\b)"
    r"|\b(?:nach|mit|unter|bei|in|auf)\s+welche[nmrs]?\s+(?:\w+\s+)?(?:norm\w*|ger(?:ä|ae)t\w*|bedingung\w*"
    r"|methode\w*|verfahren\w*|vorschrift\w*|richtlinie\w*|parameter\w*|einstellung\w*|temperatur\w*"
    r"|geschwindigkeit\w*|maschine\w*|anlage\w*|pr(?:ü|ue)f\w*|klima\w*|last\w*)", re.I)
_ERGEBNIS_WENDUNG = re.compile(r"\bkam(?:en)?\b[^.?!]{0,80}\bheraus\b"
                               r"|\bwoher\s+(?:kam(?:en)?|kommt|kommen|r(?:ü|ue)hr(?:t|en|te|ten))\b", re.I)
_ERGEBNIS_KATEGORIE = {"Protokoll/Bericht", "Forschungsbericht"}
_ERGEBNIS_TYP = {"test report/protocol", "research report", "report", "bericht", "kurzbericht"}
_VERWALTUNG_TYP = {"quotation/offer", "invoice", "order confirmation", "purchase order", "order", "delivery note",
                   "request for quotation", "reminder/dunning notice", "contract/agreement", "routing slip",
                   "angebot", "rechnung", "bestellung", "lieferschein", "auftrag"}
_VERWALTUNG_TITEL = re.compile(r"angebot|rechnung|auftragsbest|bestellung|lieferschein|laufzettel|mahnung|"
                               r"preisanfrage|kostenvoranschlag|kalkulation")
_ERGEBNIS_TITEL = re.compile(r"ergebnis|bericht|resultat|messung|messwert")
_VERWALTUNG_TEIL = ("verwaltung", "angebot", "anschreiben", "rechnung", "auftragsbest", "bestellung",
                    "bestelllung", "lieferschein", "mahnung", "preisanfrage", "kostenvoranschlag", "preisangebot",
                    "kalkulation")
_ERGEBNIS_TEIL = ("ergebnis", "zwischenergebnis", "messung", "resultat")
_MESSVERFAHREN = {"dsc", "tga", "gpc", "oit"}
_KUNDE_AUFTRAG = re.compile(r"(.+?)[-_ ](\d{6})(?!\d)")


def fragt_nach_ergebnis(frage):
    """Will die Frage Ursache, Ergebnis, Befund oder Messwerte - und nicht das Angebot?"""
    f = frage or ""
    ergebnis = (_ERGEBNISFRAGE.search(f) or _ERGEBNIS_WENDUNG.search(f)
                or (_ERGEBNIS_PARTIZIP.search(f) and _HILFSVERB_VERGANGEN.search(f)
                    and not _VERFAHRENSFRAGE.search(f)))
    return bool(ergebnis) and not _ANGEBOTSFRAGE.search(f)


def dokument_rolle(name):
    try:
        import bestand
        a = bestand.angaben(name) or {}
    except Exception:
        a = {}
    try:
        import kategorie
        geschaeftlich = kategorie.GESCHAEFTLICH
    except Exception:
        geschaeftlich = set()
    kat = a.get("kategorie") or ""
    typ = str(a.get("dokumenttyp") or "").strip().lower()
    titel = _flach_mit_fugen(str(a.get("titel") or "")).strip()
    # Kategorie und Typ sagen Bericht: ein Titel wie "Vorab-Bericht / Lieferschein" bleibt Ergebnis.
    bericht = kat in _ERGEBNIS_KATEGORIE and typ in _ERGEBNIS_TYP
    if kat in geschaeftlich or typ in _VERWALTUNG_TYP or (
            _VERWALTUNG_TITEL.search(titel) and not (bericht and _ERGEBNIS_TITEL.search(titel))):
        return "verwaltung"
    if kat in _ERGEBNIS_KATEGORIE or typ in _ERGEBNIS_TYP or _ERGEBNIS_TITEL.search(titel):
        return "ergebnis"
    teile = [t.lstrip("0123456789") for t in re.split(r"[-_ .]+", _flach_mit_fugen(_nach_auftrag(name))) if t]
    if any(t.startswith(_VERWALTUNG_TEIL) or "laufzettel" in t for t in teile):
        return "verwaltung"
    if any(t.startswith(_ERGEBNIS_TEIL) or "bericht" in t or t in _MESSVERFAHREN for t in teile):
        return "ergebnis"
    return None


# "Bei welchen Kunden ...?", "Bei wem ...?", "Fuer welche Firmen ...?" - die Antwort ist eine Liste von Kunden.
_UEBER_KUNDEN = re.compile(r"\b(?:bei|f(?:ü|ue)r|von|mit)\s+wem\b|\bf(?:ü|ue)r\s+wen\b"
                           r"|\bwelche[nmrs]?\s+(?:\w+\s+){0,2}?(?:kunden|firmen|auftraggeber\w*|unternehmen)\b", re.I)


# "In welchen Auftraegen ...?", "Wo haben wir schon ...?" - die Antwort ist eine Liste von Auftraegen.
_UEBER_AUFTRAEGE = re.compile(r"\b(?:in|bei|f(?:ü|ue)r)\s+welche[nmr]?\s+(?:\w+\s+){0,2}?(?:auftr(?:ä|ae)ge\w*|projekte\w*)\b"
                              r"|\bwo\s+haben\s+wir\s+schon\b", re.I)


def fragt_ueber_kunden(frage):
    return bool(_UEBER_KUNDEN.search(frage or ""))


def fragt_ueber_auftraege(frage):
    return bool(_UEBER_AUFTRAEGE.search(frage or ""))


# Mehrzahl von Angebot, Auftrag, Bericht, Projekt ("die Angebote", "beide Auftraege", "in den Berichten").
_AUFTRAEGE_MEHRZAHL = re.compile(r"\b(?:angebote|auftr(?:ä|ae)ge|berichte|projekte)n?\b", re.I)


def meint_mehrere_auftraege(frage):
    f = frage or ""
    return bool(len(set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", f))) >= 2 or _AUFTRAEGE_MEHRZAHL.search(f)
                or fragt_ueber_auftraege(f))


# Kunden in der MEHRZAHL: "welche Kunden", "bei welchen Firmen", "Welchen Kunden haben wir ...". Die Einzahl
# ("welches Unternehmen", "welcher Auftraggeber", "fuer welchen Kunden", "welche Firma") fragt nach einem.
_QUER_MEHRZAHL = re.compile(
    r"\bwelche\s+(?:\w+\s+){0,2}?(?:kunden|firmen|auftraggeber|unternehmen)\b"
    r"|\b(?:bei|mit|von|zu|aus|unter)\s+welchen\s+(?:\w+\s+){0,2}?(?:kunden|firmen|auftraggebern|unternehmen)\b"
    r"|^\W*welchen\s+(?:kunden|firmen|auftraggebern|unternehmen)\b(?=.*\bwir\b)", re.I)
# Nach wem, ohne Mehrzahl: "Wem haben wir ...", "Fuer wen ...", "Bei wem ...".
_QUER_WEM = re.compile(r"^\W*wem\b|\b(?:bei|f(?:ü|ue)r|von|mit)\s+wem\b|\bf(?:ü|ue)r\s+wen\b", re.I)
_QUER_SCHON = re.compile(r"\b(?:bisher|schon|bereits|jemals|je|überhaupt|ueberhaupt|alle[nms]?|insgesamt)\b", re.I)
_QUER_WIR = re.compile(r"\bwir\b", re.I)
_BESTIMMT = re.compile(r"\b(?:der|die|das|dem|den|des|im|vom|zum|zur|diese[rsmn]?)\s+([\w\-]+)(?:\s+([\w\-]+))?", re.I)
_BESTIMMT_VORSCHAU = re.compile(r"(?=\b(?:der|die|das|dem|den|des|im|vom|zum|zur|diese[rsmn]?)\s+([\w\-]+)"
                                r"(?:\s+([\w\-]+))?)", re.I)


def _ist_dokumentwort(w):
    """Einzahl einer Dokumentart ("bericht", "werkstoffdatenblatt") oder ein allgemeines Dokumentwort - auch im
    Genitiv ("des Berichts", "des Dokuments", "des Datenblatts")."""
    w = (w or "").lower()
    try:
        import kategorie as _kat
    except Exception:
        return False
    for f in (w, w[:-2] if w.endswith("es") else None, w[:-1] if w.endswith("s") else None):
        if f and (_kat.ist_einzahl(f) or f.endswith(_EIN_DOKUMENT_ALLGEMEIN)):
            return True
    return False


def _ein_dokument_genannt(text):
    """Steht ein bestimmter Artikel oder ein Demonstrativ vor einem Dokumentwort ("im Bericht", "des Dokuments")?"""
    return any(_ist_dokumentwort(w) for m in _BESTIMMT_VORSCHAU.finditer(text or "") for w in m.groups() if w)
_RUECKVERWEIS = re.compile(
    r"\b(?:dafür|dafuer|dazu|hierzu|hierfür|hierfuer|darin|davon|hiervon|damit|dabei|hierbei|darauf|daran"
    r"|darüber|darueber|daraus)\b|\bdiese[rsmn]?\s+\w+"
    r"|\b(?:das|dies)\b(?=\s+(?:schon|bisher|bereits|auch|noch|so|je|jemals|überhaupt|ueberhaupt)\b|\s*[?.!,]|\s*$)",
    re.I)


def _querart(frage):
    f = frage or ""
    vorn = re.split(r",|\bund\b|\boder\b", f, maxsplit=1)[0]
    try:
        import kategorie as _kat
        ein_dok = any(_kat.ist_einzahl(w) or w.endswith(_EIN_DOKUMENT_ALLGEMEIN)
                      for m in _BESTIMMT.finditer(vorn) for w in (x.lower() for x in m.groups() if x))
    except Exception:
        ein_dok = False
    if ein_dok:
        return None
    zurueck = bool(_RUECKVERWEIS.search(vorn))    # "..., und worum ging es dabei?" verweist nur nach vorn
    if _QUER_MEHRZAHL.search(f) or fragt_ueber_auftraege(f):
        return "klar" if (_QUER_WIR.search(f) or _QUER_SCHON.search(f)) and not zurueck else "vage"
    if _QUER_WEM.search(f):
        if _QUER_SCHON.search(f):
            return "vage" if zurueck else "klar"
        return None if _BESTIMMT.search(vorn) else "vage"
    return None


def fragt_quer(frage, namen, faden_dok=None):
    art = _querart(frage)
    if not art or nennt_kunde_oder_auftrag(frage, namen) or ist_frage_an_ein_dokument(frage):
        return False
    if art == "klar":
        return True
    if faden_dok:
        return False
    # "Kunden" im Dateinamen ("...-Kunden-Info") macht kein Dokument zum gemeinten.
    rest = " ".join(w for w in re.findall(r"\S+", frage or "") if _flach(w) not in _BINDET_NIE)
    try:
        return not dokument_gemeint(rest, namen, streng=True)[0]
    except Exception:
        return False


_DATENBLATT = re.compile(
    r"(?<![a-zäöüß])(?:produkt|sicherheits|werkstoff|material|technische[sn]?\s?)?datenbl(?:a|ä|ae)tt(?![a-zäöüß])"
    r"(?!\s*(?:erstellung|vergleich|pr(?:ü|ue)fung|auswertung|vorlage|entwurf|analyse))"
    r"|technische[sn]?\s+merkbl(?:a|ä|ae)tt|\btds\b|data\s*sheet", re.I)


def ist_herstellerdatenblatt(name):
    a = _katalogangaben(name)
    stoff = " ".join((re.sub(r"[-_.]+", " ", _titel_saubern(str(name or ""))), str(a.get("titel") or "")))
    kat = str(a.get("kategorie") or "").lower()
    if kat:
        if "datenblatt" not in kat:
            return False
        if a.get("kategorie_quelle") == "mensch" or not re.search(r"(?:mess|pr(?:ü|ue)f)datenbl", stoff, re.I):
            return True
    if _DATENBLATT.search(str(a.get("dokumenttyp") or "")):
        return True
    return bool(_DATENBLATT.search(stoff))


_UNGEBUNDEN_BERICHT = re.compile(r"\b(?:dem|den|des|im|vom|zum|der)\s+(?:[a-zäöüß]+\s+)?\w*berichts?\b", re.I)
_UNGEBUNDEN_DOKUMENT = re.compile(r"\b(?:das|dem|des|im|vom|zum)\s+(?:[a-zäöüß]+\s+)?dokuments?\b"
                                  r"|(?<!\bin\s)\b(?:die|den)\s+(?:[a-zäöüß]+\s+)?unterlagen\b", re.I)


def ungebundener_dokumentbezug(frage, namen):
    """'bericht' oder 'dokument', wenn eine Zusammenfassung oder Ergebnisfrage "den/dem Bericht", "das Dokument" oder
    "die Unterlagen" meint, ohne dass die Frage einen Namen, eine Nummer, einen Kunden oder eine Norm nennt - sonst
    None. Den Faden prueft der Aufrufer (mit Faden-Dokument ist der Bezug klar)."""
    f = frage or ""
    if not f.strip() or re.search(r"\d", f):
        return None
    if not (_ZUSAMMENFASSUNG.search(f) or re.search(r"zusammenfass|kernaussage", f, re.I) or fragt_nach_ergebnis(f)):
        return None
    art = "bericht" if _UNGEBUNDEN_BERICHT.search(f) else "dokument" if _UNGEBUNDEN_DOKUMENT.search(f) else None
    if not art or ist_bestandsfrage_unscharf(f) or nennt_norm(f) or nennt_kunde_oder_auftrag(f, namen):
        return None
    try:
        if dokument_gemeint(f, namen, streng=True)[0]:
            return None
    except Exception:
        return None
    return art


def ungebundene_kandidaten(art, namen):
    """Zur Wahl in der Rueckfrage: bei "dem Bericht" die Ergebnisdokumente (dokument_rolle), sonst alle - sortiert."""
    namen = sorted(namen or [])
    if art == "bericht":
        berichte = [n for n in namen if dokument_rolle(n) == "ergebnis"]
        if berichte:
            return berichte
    return namen


_UEBERGREIFEND_WELCH = re.compile(
    r"\b(?:in|bei|f(?:ü|ue)r|aus|von)\s+welche[mnrs]?\s+(?:\w+\s+){0,2}?"
    r"(?:auftr(?:a|ä|ae)g\w*|projekt\w*|kunde\w*|firm(?:a|en)|auftraggeber\w*|unternehmen|bericht\w*|"
    r"dokument\w*|unterlagen)\b", re.I)
_UEBERGREIFEND_GEMESSEN = re.compile(
    r"\bhaben\s+wir\b[^.?!\n]{0,80}?\b(?:gemessen|gepr(?:ü|ue)ft|untersucht|getestet)\b"
    r"|\b(?:gemessen|gepr(?:ü|ue)ft|untersucht|getestet)\s+haben\s+wir\b", re.I)
_UEBERGREIFEND_WO_NOCH = re.compile(r"\bwo\b[^.?!\n]{0,60}?\b(?:noch|sonst|außerdem|ausserdem)\b", re.I)
# Schlussreview 4: Zeichen, dass ueber den Faden hinaus gefragt wird ("schon", "bisher", "jemals" ...).
_UEBERGREIFEND_MARKE = re.compile(r"\b(?:schon|bereits|bisher|jemals|je|(?:ü|ue)berhaupt|irgendwo|einmal|mal|sonst|"
                                  r"au(?:ß|ss)erdem|noch)\b", re.I)


def fragt_dokumentuebergreifend(frage):
    f = frage or ""
    if not f.strip() or ist_frage_an_ein_dokument(f) or _ein_dokument_genannt(f) or nennt_norm(f):
        return False
    zurueck = bool(_RUECKVERWEIS.search(f))
    marke = bool(_UEBERGREIFEND_MARKE.search(f))
    if _UEBERGREIFEND_WO_NOCH.search(f):
        return not zurueck
    if _UEBERGREIFEND_WELCH.search(f):
        return marke or not zurueck
    return bool(_UEBERGREIFEND_GEMESSEN.search(f)) and marke


def nennt_kunde_oder_auftrag(frage, namen):
    """Nennt die Frage einen Kunden (Namensteil an der Kundenstelle) oder eine Auftragsnummer aus den Namen?"""
    auftraege = _auftraege(frage)
    if auftraege and any((_KUNDE_AUFTRAG.match(n or "") or [None] * 3)[2] in auftraege for n in namen or []):
        return True
    return any(kunde and not ausgeschlossen(frage, w) for w, kunde in namensteile(frage, namen))


_AUSSER = r"(?:au(?:ß|ss)er|ausgenommen|abgesehen\s+von|ohne)\s+(?:(?:bei|f(?:ü|ue)r|von|an|den|dem|der|die)\s+)?"


def ausgeschlossen(frage, wort):
    """Steht das Wort hinter "ausser", "ausgenommen", "abgesehen von" oder "ohne"?"""
    return bool(re.search(_AUSSER + re.escape(wort) + r"(?![\w-])", frage or "", re.I))


def gestreut(eintraege, dok=lambda e: e, je=2, nach_kunde=False):
    """Hoechstens `je` Eintraege je Auftrag (nach_kunde: je Kunde) vorn, die uebrigen in alter Reihenfolge
    dahinter - sie fuellen nur Plaetze, die sonst leer blieben. Namen ohne Auftragsnummer zaehlen einzeln."""
    vorn, hinten, zahl = [], [], {}
    for e in eintraege:
        m = _KUNDE_AUFTRAG.match(dok(e) or "")
        g = (m.group(1).lower(), None if nach_kunde else m.group(2)) if m else None
        if g is not None and zahl.get(g, 0) >= je:
            hinten.append(e)
            continue
        zahl[g] = zahl.get(g, 0) + 1
        vorn.append(e)
    return vorn + hinten


def nach_kunde_gruppiert(eintraege, dok=lambda e: e):
    """Dieselben Eintraege, je Kunde beisammen - die Kunden in der Reihenfolge ihres ersten Eintrags."""
    gruppen = {}
    for i, e in enumerate(eintraege):
        k = _kunde_von(dok(e)) or ("", i)
        gruppen.setdefault(k, []).append(e)
    return [e for g in gruppen.values() for e in g]


# Dokumente, die ein Hauptdokument begleiten (Kalkulation zum Angebot, Laufzettel, Anschreiben).
_HILFSDOKUMENT = ("kalkulation", "laufzettel", "anschreiben")
_ANGEBOT_TYP = {"quotation/offer", "angebot"}
_JAHR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def _katalogangaben(name):
    try:
        import bestand
        return bestand.angaben(name) or {}
    except Exception:
        return {}


def dokument_jahre(name):
    jahre = set(_JAHR.findall(str(_katalogangaben(name).get("jahr") or "")))
    if jahre:
        return jahre
    return {t for t in re.split(r"[-_ .]+", name or "") if re.fullmatch(r"(?:19|20)\d{2}", t)}


def hauptdokument_rang(name, frage=""):
    """0 Hauptdokument der gefragten Art, 1 sonst, 2 Begleitdokument - zum Sortieren innerhalb eines Auftrags.
    Begleitdokument: Kalkulation, Laufzettel, Anschreiben (Name nach der Auftragsnummer oder Katalogtitel), ausser
    die Frage nennt diese Art. Gefragte Art: "Angebot" in der Frage -> Angebote (Name, Katalogtitel oder -typ);
    eine andere Dokumentart der Frage (_art_genannt); eine Ergebnisfrage -> Berichte (art_rang)."""
    a = _katalogangaben(name)
    titel = _flach(str(a.get("titel") or ""))
    art = "%s %s" % (_flach(_nach_auftrag(name)), titel)
    f = _flach(frage)
    hilf = next((w for w in _HILFSDOKUMENT if w in art), None)
    if hilf and hilf not in f:
        return 2
    if "angebot" in f and ("angebot" in art or str(a.get("dokumenttyp") or "").strip().lower() in _ANGEBOT_TYP):
        return 0
    if _art_genannt(frage, name):
        return 0
    if fragt_nach_ergebnis(frage):
        return art_rang(name)
    return 1


def hauptdokumente_gestreut(eintraege, frage="", dok=lambda e: e, je=2):
    gruppen, rang, jahre_von = {}, {}, {}
    for i, e in enumerate(eintraege):
        d = dok(e) or ""
        m = _KUNDE_AUFTRAG.match(d)
        gruppen.setdefault((m.group(1).lower(), m.group(2)) if m else ("", i), []).append(i)
        if d not in rang:
            rang[d] = hauptdokument_rang(d, frage)
            jahre_von[d] = dokument_jahre(d)
    gefragt = list(dict.fromkeys(_JAHR.findall(frage or "")))

    def r(i):
        return rang[dok(eintraege[i]) or ""]
    # je Auftrag: Indizes nach Rang (stabil, sonst wie gefunden), Katalogjahre, Stelle des ersten Fundes
    reihen = [sorted(g, key=r) for g in gruppen.values()]
    jahre = [set().union(*(jahre_von[dok(eintraege[i]) or ""] for i in g)) for g in reihen]
    folge = sorted(range(len(reihen)), key=lambda k: (
        bool(gefragt) and not jahre[k] & set(gefragt), r(reihen[k][0]), min(reihen[k])))
    vorn = []
    for j in gefragt:
        k = next((k for k in folge if j in jahre[k] and k not in vorn), None)
        if k is not None:
            vorn.append(k)
    folge = vorn + [k for k in folge if k not in vorn]
    plaetze = [reihen[k][s] for s in range(je) for k in folge if len(reihen[k]) > s]
    belegt = set(plaetze)
    return [eintraege[i] for i in plaetze] + [e for i, e in enumerate(eintraege) if i not in belegt]


def art_rang(name):
    """0 Bericht/Protokoll/Ergebnis, 1 unbekannt, 2 Verwaltung - zum Sortieren."""
    return {"ergebnis": 0, "verwaltung": 2}.get(dokument_rolle(name), 1)


def _nach_auftrag(name):
    """Dateiname ohne Kuerzel und Endung, ab der Auftragsnummer ("Verwaltungs-GmbH" ist ein Kunde)."""
    stamm = re.sub(r"--[a-z0-9]{10}(?:\.[a-z]{2,4})?$|\.[a-z]{2,4}$", "", name or "", flags=re.I)
    m = _KUNDE_AUFTRAG.match(stamm)
    return stamm[m.end():] if m else stamm


_DOKUMENTART = ("laufzettel", "anschreiben", "rechnung", "lieferschein", "auftragsbest", "bestellung", "angebot",
                "kostenvoranschlag", "kalkulation", "mahnung", "preisanfrage", "vertrag", "vereinbarung",
                "geheimhaltung", "verwaltung")
_ART_IM_NAMEN = ("laufzettel", "anschreiben", "lieferschein", "rechnung", "angebot", "kalkulation")


def _art_genannt(frage, dok):
    try:
        import bestand
        kat = (bestand.angaben(dok) or {}).get("kategorie") or ""
    except Exception:
        kat = ""
    # Ganze Woerter: "Berechnung" ist keine Rechnung.
    gefragt = [_flach(x) for x in re.findall(r"[A-Za-zÄÖÜäöüß]+", frage or "")]
    art = [_flach(x) for x in re.findall(r"[A-Za-zÄÖÜäöüß]+", "%s %s" % (kat, _nach_auftrag(dok)))]
    if any(any(x.startswith(w) for x in gefragt) and any(y.startswith(w) or y.endswith(w) for y in art)
           for w in _DOKUMENTART):
        return True
    teile = [t for t in re.split(r"[-_ .]+", _flach_mit_fugen(_nach_auftrag(dok))) if t]
    im_namen = {"".join(teile[i:j]) for i in range(len(teile)) for j in range(i + 1, min(i + 3, len(teile)) + 1)}
    return any(w.endswith(_ART_IM_NAMEN) and w in im_namen for w in gefragt)


def kundenordner(name):
    m = _KUNDE_AUFTRAG.match(_titel_saubern(str(name or "")))
    if not m:
        return ""
    teile = re.split(r"[-_ ]", m.group(1), maxsplit=1)
    return teile[1].strip("-_ ") if len(teile) == 2 else ""


def _kunde_von(name):
    """'kap-Kunde-AG' aus 'kap-Kunde-AG-470001-...' - der Teil vor der ersten Auftragsnummer."""
    m = _KUNDE_AUFTRAG.match(name or "")
    return m.group(1).lower() if m else None


def _auftraege(text):
    return set(re.findall(r"(?<!\d)\d{6}(?!\d)", text or ""))


# Woerter, die in Firmennamen stehen, aber auch Fach- oder Allerweltswoerter sind ("das Labor",
# "welcher Kunststoff"). Als Kunde zaehlen sie nur mit Kennzeichen (faden_passt_nicht). Dazu jedes
# Wort mit Eintrag im Fachglossar.
_BRANCHENWORT = frozenset("""
labor labore kunststoff kunststoffe kunststofftechnik technik service polymer polymere werk werke material
materialien chemie analytik pruef pruefung prueftechnik messtechnik institut system systeme engineering
industrie plastics plastic metall guss form formen bau elektro consulting solutions gruppe holding
international europe deutschland zentrum center entwicklung produktion fertigung automotive medical
nord sued ost west
""".split())
_RECHTSFORM_WORT = frozenset("gmbh ag kg co se mbh ohg ug gbr ev kgaa inc ltd llc sa sas bv nv spa srl".split())
_KUNDENMARKE = frozenset("bei von vom fuer für kunde kunden kundin firma auftraggeber hersteller lieferant".split())
_ARTIKELWORT = frozenset("der die das dem den des".split())
_AUFTRAGSWORT = frozenset("auftrag auftrags auftraege projekt projekte bestellung".split())
_NORM_MIT_NUMMER = re.compile(r"\b(?:DIN|EN|ISO|IEC|VDI|VDE|DVS|DVGW|ASTM|VDA|UL|SAE)(?:[\s\-/]+(?:EN|ISO|IEC))*"
                              r"[\s\-]*\d+", re.I)


def _fachwort(w):
    if w in _BRANCHENWORT:
        return True
    try:
        import fachglossar
        return bool(fachglossar.formen(w))
    except Exception:
        return False


def faden_passt_nicht(frage, faden_dok, namen):
    """Nennt die Frage einen Auftrag oder Kunden, zu dem das Faden-Dokument nicht gehoert?"""
    if not faden_dok or not frage:
        return False
    nummern, kunden = set(), {}
    for n in namen or []:
        m = _KUNDE_AUFTRAG.match(n or "")
        if not m:
            continue
        nummern.add(m.group(2))
        for w in _woerter(m.group(1))[1:]:
            if len(w) >= 4 and w not in _RECHTSFORM_WORT:
                kunden.setdefault(w, set()).add(m.group(1).lower())
    gefragt = _auftraege(_NORM_MIT_NUMMER.sub(" ", frage)) & nummern
    if gefragt and not gefragt & _auftraege(faden_dok):
        return True
    token = [_woerter(t) for t in re.findall(r"[0-9A-Za-zÄÖÜäöüß]+(?:-[0-9A-Za-zÄÖÜäöüß]+)*", frage)]
    genannt = set()
    for i, teile_i in enumerate(token):
        for kunde in {k for x in teile_i for k in kunden.get(x, ())}:
            eigene = [w for w in _woerter(kunde)[1:] if w not in _RECHTSFORM_WORT]
            name = [x for x in teile_i if x not in _AUFTRAGSWORT and x not in _RECHTSFORM_WORT]
            if not name or any(x not in eigene for x in name):
                continue
            nachsatz = any(x in _AUFTRAGSWORT or x in _RECHTSFORM_WORT for x in teile_i)
            k = i + 1
            while k < len(token) and token[k] and all(x in eigene for x in token[k]):
                name += token[k]
                k += 1
            if k < len(token) and token[k] and token[k][0] in (_RECHTSFORM_WORT | _AUFTRAGSWORT):
                nachsatz = True
            vor = i - 1
            if vor >= 0 and token[vor] and token[vor][-1] in _ARTIKELWORT:
                vor -= 1
            marke = vor >= 0 and bool(token[vor]) and token[vor][-1] in _KUNDENMARKE
            ganz = set(name) >= set(eigene)
            if nachsatz or (marke and (ganz or name[0] == eigene[0])) \
                    or (ganz and len(eigene) >= 2 and not all(_fachwort(w) for w in eigene)):
                genannt.add(kunde)
    if not genannt:
        return False
    return _kunde_von(faden_dok) not in genannt


def hinter_ergebnisse(namen, frage=""):
    """Die Verwaltungsdokumente in `namen`, zu deren Kunden `namen` auch ein Ergebnisdokument traegt.
    Nennt die Frage eine Auftragsnummer, zaehlt nur ein Ergebnisdokument dieses Auftrags."""
    auftraege = _auftraege(frage)
    rolle = {n: dokument_rolle(n) for n in dict.fromkeys(namen or [])}
    kunden = set()
    for n, r in rolle.items():
        m = _KUNDE_AUFTRAG.match(n or "") if r == "ergebnis" else None
        if m and (not auftraege or m.group(2) in auftraege):
            kunden.add(m.group(1).lower())
    return {n for n, r in rolle.items() if r == "verwaltung" and _kunde_von(n) in kunden}


def ergebnis_anderswo(frage, dok, namen):
    """Die Frage will ein Ergebnis, `dok` ist ein Angebot o. ae., und zu dessen Kunden (bzw. zum
    genannten Auftrag) liegt ein Ergebnisdokument - dann ist `dok` nicht das Dokument, aus dem die
    Antwort kommt."""
    if not dok or not fragt_nach_ergebnis(frage) or dokument_rolle(dok) != "verwaltung" \
            or _art_genannt(frage, dok):
        return False
    kunde, auftraege = _kunde_von(dok), _auftraege(frage)
    if not kunde:
        return False
    for n in namen or []:
        m = _KUNDE_AUFTRAG.match(n or "") if n != dok else None
        if m and m.group(1).lower() == kunde and (not auftraege or m.group(2) in auftraege) \
                and dokument_rolle(n) == "ergebnis":
            return True
    return False


def ergebnis_vor_verwaltung(eintraege, frage="", dok=None, gruppe=None):
    dok = dok or (lambda e: e)
    docs = [dok(e) for e in eintraege]
    hinten = hinter_ergebnisse(docs, frage)
    aus = list(eintraege)
    if not hinten:
        return aus
    plaetze = {}
    for i, d in enumerate(docs):
        k = _kunde_von(d)
        if k:
            plaetze.setdefault((k, gruppe(eintraege[i]) if gruppe else None), []).append(i)
    for idx in plaetze.values():
        reihe = [i for i in idx if docs[i] not in hinten] + [i for i in idx if docs[i] in hinten]
        for ziel, quelle in zip(idx, reihe):
            aus[ziel] = eintraege[quelle]
    return aus


def ergebnis_in_leseplaetze(namen, frage="", plaetze=40):
    """Die ersten `plaetze` Namen, je Kunde Ergebnis vor Verwaltung. Liegt ein Ergebnisdokument dahinter,
    tauscht es mit dem letzten Verwaltungsplatz desselben Kunden davor; fremde Plaetze bleiben."""
    vorn, rest = list(namen[:plaetze]), list(namen[plaetze:])
    if rest:
        hinten, auftraege = hinter_ergebnisse(vorn + rest, frage), _auftraege(frage)
        for n in rest:
            m = _KUNDE_AUFTRAG.match(n or "")
            if not m or (auftraege and m.group(2) not in auftraege) or dokument_rolle(n) != "ergebnis":
                continue
            platz = [i for i, v in enumerate(vorn) if v in hinten and _kunde_von(v) == m.group(1).lower()]
            if platz:
                vorn[platz[-1]] = n
    return ergebnis_vor_verwaltung(vorn, frage)


def vergleich_gedeckt(seiten, quellen, _antwort=""):
    """Steckt bei einem Vergleich wirklich BEIDES in den Fundstellen?

    Das ist die gefaehrlichste Luecke der jetzigen Anlage: Bei "Unterschied
    zwischen A und B" findet die Suche haeufig nur A - und die Antwort
    liest sich trotzdem wie ein vollstaendiger Vergleich. Niemand merkt,
    dass die halbe Grundlage fehlt.

    Zwei getrennte Suchlaeufe waeren sauberer, verdoppeln aber die
    Antwortzeit. Deshalb hier der ehrliche Mittelweg: nachsehen, ob beide
    Seiten vorkommen, und sonst dazusagen, dass die Antwort einseitig ist.

    Rueckgabe: Hinweistext oder None.
    """
    if not seiten or len(seiten) != 2:
        return None
    # Nur die QUELLEN zaehlen, nicht die Antwort. Ob das Modell "DVS 2291"
    # erwaehnt, sagt nichts darueber, ob es dafuer eine Fundstelle gab -
    # im Gegenteil, genau das waere der Fall, den wir fangen wollen.
    heu = _flach(" ".join([(q.get("text") or "") + " " + (q.get("title") or "")
                           for q in (quellen or [])]))
    if not heu:
        return None
    fehlt = [s for s in seiten if not _kommt_vor(s, heu)]
    if not fehlt:
        return None
    if len(fehlt) == 2:
        return ("⚠ Weder zu *%s* noch zu *%s* finde ich Fundstellen. Der "
                "Vergleich oben ist deshalb nicht belegt — frag einzeln nach "
                "*%s* und nach *%s*."
                % (seiten[0], seiten[1], seiten[0], seiten[1]))
    return ("⚠ Zu **%s** finde ich Fundstellen, zu **%s** nicht. Der "
            "Vergleich ist deshalb einseitig — frag getrennt nach *%s*."
            % (seiten[0] if fehlt[0] == seiten[1] else seiten[1],
               fehlt[0], fehlt[0]))


def _kommt_vor(begriff, heuhaufen_flach):
    """Kommt der Begriff vor - auch wenn er anders geschrieben ist?

    Schreibweisen sollen egal sein ("DVS 2290" = "DVS-2290" = "DVS2290"),
    die Sache selbst aber nicht.

    Hier steckte ein Fehler, der die ganze Pruefung wertlos machte: Erst
    galt die Mehrheit der Wortteile als Beleg. Bei "DVS 2291" sind das
    "DVS" und "2291" - und "DVS" allein reichte, weil es in jedem zweiten
    Titel steht. Damit galt "DVS 2291" schon dann als gedeckt, wenn nur
    Unterlagen zu DVS 2290 gefunden waren. Genau der Fall, den die
    Pruefung fangen soll, rutschte durch.

    Deshalb jetzt: Nummern sind PFLICHT. Bei technischen Bezeichnungen
    traegt die Nummer die Unterscheidung, nicht das Kuerzel davor.
    """
    teile = [w for w in re.findall(r"[A-Za-zÄÖÜäöüß0-9]{2,}", begriff)
             if w.lower() not in _FUELLWORT]
    if not teile:
        return True
    zahlen = [w for w in teile if any(z.isdigit() for z in w)]
    if zahlen:
        # Jede Nummer muss vorkommen - eine fehlende macht aus 2290 die
        # 2291, und das ist ein anderes Regelwerk.
        return all(_flach(w) in heuhaufen_flach for w in zahlen)
    woerter = [w for w in teile if w not in zahlen]
    treffer = sum(1 for w in woerter if _flach(w) in heuhaufen_flach)
    # Ohne Nummer entscheidet die Mehrheit der Woerter - "praktischer
    # Leitfaden" muss nicht wortwoertlich dastehen.
    return treffer >= max(1, (len(woerter) + 1) // 2)


def zusammenfassungs_auftrag(volltext, titel, hoechstens=48000):
    """Den Auftrag bauen, mit dem das Modell ein Dokument zusammenfasst.

    Warum nicht einfach die Suche nutzen: Eine Zusammenfassung braucht das
    GANZE Dokument, die Suche liefert neun Ausschnitte. Fuer sehr lange
    Arbeiten wird gekuerzt - Anfang und Schluss tragen bei
    wissenschaftlichen Texten am meisten (Einleitung, Zusammenfassung).
    """
    text = volltext or ""
    gekuerzt = False
    if len(text) > hoechstens:
        kopf = int(hoechstens * 0.6)
        fuss = hoechstens - kopf
        text = (text[:kopf] + "\n\n[... Mittelteil ausgelassen ...]\n\n"
                + text[-fuss:])
        gekuerzt = True
    auftrag = (
        "Fasse das folgende Dokument auf Deutsch zusammen.\n\n"
        "Halte dich an diese Vorgaben:\n"
        "1. Beginne mit einem Satz, worum es insgesamt geht.\n"
        "2. Danach die wichtigsten Punkte als Aufzaehlung.\n"
        "3. Nenne nur, was im Text steht. Erfinde nichts und ergaenze "
        "kein Allgemeinwissen.\n"
        "4. Wenn dir der Text unvollstaendig vorkommt, sage das am Ende.\n\n"
        "Dokument: %s\n\n%s" % (_titel_saubern(titel), text))
    return auftrag, gekuerzt


# ============================================================================
#  Auswahlfragen und Negativfragen
#
#  Ein Anwendungsfall ist ein Fragenkatalog aus der Weiterbildung, der aus
#  Auswahlfragen besteht. Vier davon liegen unten als Pruefstueck vor, mit
#  ihren Tippfehlern ("Gram", "Schaniere", "C:" ohne Leerzeichen). Wer die
#  Erkennung an geglaetteten Beispielen baut, baut fuer ein Format, das
#  niemand eintippt.
#
#  Zwei Formate kommen vor:
#      A: Text, B: Text, C: Text        (eine Zeile, kommagetrennt)
#      A: Satz \n B: Satz \n C: Satz    (eigene Zeilen, bis D)
#
#  Bisher antwortete die Anlage bei "tex" inhaltlich richtig ("g/km"),
#  benannte aber den Buchstaben nicht - der Nutzer musste selbst erkennen,
#  dass das B ist. Bei einem Katalog mit hundert Fragen ist das die halbe
#  Arbeit.
# ============================================================================

# Optionen als eigene Zeile. Bis D, weil eine der Pruefstueck-Fragen vier hat.
_OPTION_ZEILE = re.compile(r"^\s*([A-Da-d])\s*[:)]\s*(.+?)\s*$", re.M)

_OPTION_REIHE = re.compile(
    r"\b([A-Da-d])\s*[:)]\s*(.+?)(?=\s*[,;.]?\s*\b[A-Da-d]\s*[:)]\s*\S|\s*$)")


def optionen_finden(frage):
    """Zieht die Auswahlmoeglichkeiten aus der Frage.

    Rueckgabe [(Buchstabe, Text), ...] oder [] wenn es keine Auswahlfrage
    ist. Verlangt mindestens zwei Optionen - ein einzelnes "A:" ist eher
    eine Aufzaehlung als eine Auswahl.
    """
    text = (frage or "")
    zeilen = _OPTION_ZEILE.findall(text)
    if len(zeilen) >= 2:
        raus = [(b.upper(), t.strip().rstrip(",;.")) for b, t in zeilen]
    else:
        # Nur die Zeilen absuchen, die ueberhaupt ein "A:" tragen - sonst
        # zerlegt der Ausdruck auch den Fragesatz.
        raus = []
        for zeile in text.splitlines():
            if not re.search(r"\b[A-Da-d]\s*[:)]\s*\S", zeile):
                continue
            for b, t in _OPTION_REIHE.findall(zeile):
                raus.append((b.upper(), t.strip().rstrip(",;.")))
        if len(raus) < 2:
            return []
    # Buchstaben muessen aufsteigend und ohne Wiederholung kommen. Sonst
    # ist es kein Katalog, sondern Zufall - etwa eine Formel "A: B" im Text.
    buchstaben = [b for b, _ in raus]
    if buchstaben != sorted(set(buchstaben)):
        return []
    if not all(t for _, t in raus):
        return []
    return raus


def frageteil(frage):
    """Der Fragesatz ohne die Optionen.

    Fuer die Suche ist "Was ist keine Aufgabe des Extruders" brauchbar,
    "A: Material aufschmelzen, B: ..." verwaessert sie nur.
    """
    text = (frage or "")
    ohne = _OPTION_ZEILE.sub("", text)
    zeilen = []
    for zeile in ohne.splitlines():
        if re.match(r"^\s*[A-D]\s*[:)]\s*\S", zeile):
            continue
        zeilen.append(zeile)
    return " ".join(" ".join(zeilen).split()).strip()


# Negation, die den Fragesatz selbst umdreht: Fragewort, Kopula, Negation.
#
# Die Falle steckt in einem echten Bestandsbeispiel: "Wie weist man NICHT
# SICHTBARE Fehlstellen in Bauteilen nach?" ist KEINE Negativfrage - dort
# beschreibt "nicht" ein Attribut des Gesuchten. Wer nur auf "nicht" prueft,
# dreht diese Frage um und sucht das Falsche. Deshalb muss die Negation
# direkt hinter dem Kopulaverb des Fragesatzes stehen.
_NEGATIV = re.compile(
    r"\b(?:was|welche[rsn]?|welches)\b\s+"
    r"(?:\w+\s+){0,2}?"
    r"\b(?:ist|sind|war|waren|gehoert|gehört|gehoeren|gehören|zaehlt|zählt|"
    r"zaehlen|zählen|trifft|treffen|gilt|gelten|stellt|darf|duerfen|dürfen|"
    r"kann|koennen|können|wird|werden)\b\s+"
    r"(?:\w+\s+){0,1}?"
    r"\b(?:nicht|kein|keine|keinen|keiner|keines|keinem|niemals|nie)\b",
    re.I)


def ist_negativfrage(frage):
    """Verlangt die Frage das, was NICHT zutrifft?

    Geprueft an vier echten Katalogfragen: nur "Was ist keine Aufgabe des
    Extruders?" schlaegt an, die drei anderen nicht - und die
    Fehlstellen-Frage mit ihrem attributiven "nicht sichtbare" ebenfalls
    nicht.
    """
    return bool(_NEGATIV.search(frageteil(frage) or ""))


def negativ_umdrehen(frage):
    """Aus der Negativfrage die positive Suchform machen.

    "Was ist keine Aufgabe des Extruders?" -> "Aufgabe des Extruders".
    Die Anlage kann nachschlagen, nicht schlussfolgern. Also schlaegt sie
    nach, was die Aufgaben SIND, und der Abgleich mit den Optionen
    erledigt den Rest.
    """
    text = frageteil(frage)
    ohne = _NEGATIV.sub(" ", text)
    ohne = re.sub(r"^\s*(?:was|welche[rsn]?|welches)\b", " ", ohne, flags=re.I)
    ohne = re.sub(r"\b(?:ist|sind|gehoert|gehört|zaehlt|zählt|trifft|gilt)\b",
                  " ", ohne, flags=re.I)
    ohne = ohne.replace("?", " ")
    woerter = [w for w in ohne.split() if _flach(w) not in _FUELLWORT]
    return " ".join(woerter).strip()


def optionen_belegt(optionen, quellen, mindestens=2):
    """Welche Optionen kommen in den Fundstellen vor, welche nicht?

    Rueckgabe (belegt, offen) - je Liste die Buchstaben.

    Gezaehlt werden die INHALTSWOERTER einer Option. "Material trocknen"
    gilt als belegt, wenn beide Woerter im Fundstellentext auftauchen; bei
    laengeren Optionen genuegt die Mehrheit, sonst scheitert jeder ganze
    Satz an einem einzigen Wort.
    """
    # Auch hier _wortflach: sonst gilt "Gram" als belegt, weil irgendwo
    # "Gramm" steht - und bei einer Negativfrage entscheidet genau das
    # ueber die Antwort.
    heu = _wortflach(" ".join(
        (q.get("text") or "") + " " + (q.get("title") or "")
        for q in (quellen or [])))
    if not heu.strip():
        return [], [b for b, _ in optionen]
    belegt, offen = [], []
    for b, t in optionen:
        woerter = [w for w in re.findall(r"\w{4,}", t)
                   if _flach(w) not in _FUELLWORT]
        if len(woerter) < 1:
            offen.append(b)
            continue
        treffer = sum(1 for w in woerter if _wort_drin(w, heu))
        # Kurze Optionen muessen ganz belegt sein, lange zur Haelfte.
        noetig = len(woerter) if len(woerter) <= mindestens \
            else max(mindestens, (len(woerter) + 1) // 2)
        (belegt if treffer >= noetig else offen).append(b)
    return belegt, offen


def negativ_schluss(optionen, quellen):
    """Der ehrliche Schluss bei einer Negativfrage.

    Wenn genau eine Option unbelegt bleibt, ist sie die gesuchte. Das ist
    ein Schluss aus dem Nichtfinden - und der wird ausdruecklich als
    solcher benannt. Nicht gefunden ist kein Beweis fuer nicht vorhanden,
    und die Anlage darf das nicht verwischen.
    """
    if not optionen:
        return ""
    belegt, offen = optionen_belegt(optionen, quellen)
    text = dict(optionen)

    if len(offen) == 1 and belegt:
        b = offen[0]
        return ("**Hinweis zur Auswahl.** Gesucht ist, was *nicht* "
                "zutrifft. Der Abgleich der Antwortmöglichkeiten mit den "
                "Fundstellen ergibt:\n\n"
                + "\n".join("- **%s** (%s) – belegt"
                            % (x, text.get(x, "")) for x in belegt)
                + "\n- **%s** (%s) – nicht belegt"
                  % (b, text.get(b, ""))
                + "\n\nOb **%s** die richtige Antwort ist, bleibt offen. "
                  "Eine fehlende Fundstelle beweist nicht, dass die Aussage "
                  "falsch ist. Prüfe die Antwortmöglichkeiten am Original."
                  % b)

    # Kein eindeutiges Bild: SCHWEIGEN. Ein "nicht eindeutig" unter einer
    # sauberen, belegten Antwort ist kein Hinweis, sondern ein Widerspruch
    # - genau das passierte bei der Extruder-Frage. Die Antwort
    # darueber war richtig und vierfach belegt; der Nachtrag stellte sie in
    # Frage, weil im Beleg "Einbringen" statt "Einarbeiten" stand.
    return ""


_ALLE = re.compile(r"^\W*(alle[sn]?|beide|jedes|samtliche|sämtliche|"
                   r"alle\s+(davon|zusammen)|alle\s+dokumente)\W*$", re.I)


def ist_alle_wahl(frage):
    """Antwortet jemand auf die Rueckfrage mit "alle" statt einem Titel?

    Beobachtet: Auf "Dazu passen mehrere Dokumente. Welches
    meinst du?" kam "alle" - und lief als gewoehnliche Suche, worauf das
    Modell zu Recht ratlos antwortete ("es wurde lediglich der Befehl
    'alle' uebermittelt").

    Bewusst NICHT geloest, indem alle Treffer zusammengefasst werden: Das
    waeren im gemessenen Fall fuenf Dokumente mit zusammen ueber 600
    Seiten in einem Durchgang. Was dabei herauskaeme, waere kuerzer als
    jede Einzelfassung und ungenauer als alle zusammen.
    """
    return bool(_ALLE.match((frage or "").strip()))


def alle_nicht_moeglich(kandidaten):
    """Die Antwort auf "alle" - mit den Titeln, damit der naechste Schritt
    ohne Zurueckblaettern moeglich ist."""
    liste = "\n".join("- %s" % _titel_saubern(k) for k in (kandidaten or [])[:10])
    return ("Ich fasse immer nur ein Dokument zusammen. Welches davon?"
            "\n\n%s\n\nSuchst du einen bestimmten Punkt in allen, frag "
            "direkt danach — dann suche ich in allen und belege jede "
            "Fundstelle." % liste)


def negativ_ohne_optionen(frage, abgelehnt=False):
    """Der Hinweis fuer eine Verneinung OHNE vorgegebene Antwortmoeglichkeiten.

    "Was ist keine Aufgabe des Extruders?" wurde als
    Negativfrage erkannt und die Suche richtig umgedreht - aber der ganze
    Nachtrags-Zweig hing an `optionen`, und die gibt es hier nicht.

    Deshalb erscheint der Hinweis in BEIDEN Faellen. Bei der Ablehnung ist
    er sogar der wichtigere: "Keine belastbare Information" ist dort
    sachlich richtig, aber ohne Begruendung sieht es nach einer Wissens-
    luecke aus - dabei liegt es an der Form der Frage.

    Was hier ausdruecklich NICHT passiert: das Modell aufzufordern,
    Gegenbeispiele zu formulieren. Es gibt unendlich viele Dinge, die
    keine Aufgabe des Extruders sind; jede solche Aufzaehlung waere
    unbelegt und stuende gegen die Grundregel der ganzen Anlage.
    """
    if abgelehnt:
        return ("**Hinweis zur Verneinung.** Was *nicht* zutrifft, lässt "
                "sich aus den Dokumenten nicht belegen — sie beschreiben "
                "nur, was zutrifft. Frag nach dem, was zutrifft, oder gib "
                "die Antwortmöglichkeiten aus dem Fragenkatalog mit an, "
                "dann prüfe ich jede einzeln.")
    return ("**Hinweis zur Verneinung.** Oben steht, was die Dokumente "
            "belegen. Dass etwas dort fehlt, beweist nicht, dass es nicht "
            "zutrifft. Stammt die Frage aus einem Fragenkatalog, gib die "
            "Antwortmöglichkeiten mit an, dann prüfe ich jede einzeln.")


def auswahl_nachtrag(optionen, buchstaben, begruendung=""):
    """Die Zeile, die die zutreffenden Buchstaben benennt.

    Nimmt einen Buchstaben oder eine Liste. Getrennt vom Rest, damit im
    Fragenkatalog auf einen Blick steht, was anzukreuzen ist.

    Mehrfachauswahl ist der Regelfall, nicht die Ausnahme: Bei einer Frage
    aus dem Katalog trafen B und C zu, genannt wurde nur B.
    """
    if isinstance(buchstaben, str):
        buchstaben = [buchstaben] if buchstaben else []
    buchstaben = [b.upper() for b in buchstaben if b]
    if not buchstaben:
        return ("**Zur Auswahl.** Ich konnte keine der Antwortmöglichkeiten "
                "eindeutig zuordnen. Bitte die Antwort oben selbst mit den "
                "Möglichkeiten abgleichen.")
    text = dict(optionen)
    if len(buchstaben) == 1:
        b = buchstaben[0]
        zeile = "**Antwort: %s**" % b
        if text.get(b):
            zeile += " — %s" % text[b]
    else:
        zeile = "**Antwort: %s**" % " und ".join(buchstaben)
        teile = ["**%s** %s" % (b, text.get(b, "")) for b in buchstaben
                 if text.get(b)]
        if teile:
            zeile += "\n\n" + "\n".join("- " + t for t in teile)
    if begruendung:
        zeile += "\n\n%s" % begruendung
    return zeile


# ============================================================================
#  Ablehnung mit offenen Karten
#
#  Bisher endete eine erfolglose Suche bei "Dazu finde ich keine belastbare
#  Information." Das ist ehrlich, aber eine Sackgasse: Der Nutzer erfaehrt
#  nicht, ob die Anlage am Thema vorbeigesucht hat oder ob im Bestand
#  wirklich nichts steht. Beides sieht gleich aus, verlangt aber
#  Verschiedenes - anders formulieren oder aufhoeren.
# ============================================================================

_ABLEHNUNG = re.compile(
    r"(keine\s+belastbare\s+information|"
    r"finde\s+ich\s+(?:dazu\s+)?(?:leider\s+)?nichts|"
    r"liegen\s+(?:mir\s+)?keine\s+(?:informationen|angaben|unterlagen)|"
    r"lie(?:ss|ß)\s+sich\s+nichts\s+finden|"
    r"in\s+den\s+(?:vorliegenden\s+)?unterlagen\s+nicht)", re.I)


def ist_ablehnung(antwort):
    """Hat die Anlage abgelehnt? Nur der Anfang zaehlt.

    Eine ausfuehrliche Antwort, die am Ende eine Einzelheit offenlaesst
    ("zur Nachbehandlung liegen keine Angaben vor"), ist keine Ablehnung.
    Deshalb wird nur der erste Abschnitt geprueft.
    """
    text = (antwort or "").strip()
    if not text:
        return False
    # Nur der ERSTE Satz. Ein Vorbehalt am Ende einer richtigen Antwort
    # ("zur Nachbehandlung liegen keine Angaben vor") ist kein Fehlschlag,
    # sondern gehoert zur Ehrlichkeit der Anlage - er darf nicht dazu
    # fuehren, dass unter eine belegte Antwort "hier stand sie nicht"
    # geschrieben wird.
    ende = len(text)
    for zeichen in (". ", ".\n", "!\n", "?\n", "\n\n"):
        stelle = text.find(zeichen)
        if 0 < stelle < ende:
            ende = stelle + 1
    erster = text[:ende]
    if not _ABLEHNUNG.search(erster):
        return False
    # Steht nach der Ablehnung noch viel Text, hat die Anlage doch etwas
    # geliefert - etwa eine Rueckfrage mit Vorschlaegen. Dann ist der
    # Hinweis auf die Fundstellen ueberfluessig.
    return len(text) - len(erster) < 600


def trotzdem_gefunden(antwort, quellen, hoechstens=5):
    """Zeigt bei einer Ablehnung, wo die Anlage nachgesehen hat.

    Damit wird aus der Sackgasse ein naechster Schritt: Der Nutzer sieht,
    ob die Suche im richtigen Umfeld war, und kann mit einem Fachbegriff
    aus den gefundenen Titeln nachfassen.
    """
    if not ist_ablehnung(antwort):
        return ""
    titel = []
    for q in (quellen or []):
        t = _titel_saubern(q.get("title") or q.get("docSource") or "")
        if t and t not in titel:
            titel.append(t)
    if not titel:
        return ("**Keine Fundstelle.** Zu dieser Frage hat die Suche nichts "
                "gefunden. Versuch einen anderen Fachbegriff.")
    rest = len(titel) - hoechstens
    liste = "\n".join("- %s" % t for t in titel[:hoechstens])
    if rest > 0:
        liste += "\n- … und %d weitere" % rest
    # Gekuerzt: Die Belehrung, wie man eine Frage besser stellt,
    #   ist weg - der Hinweis, WO gesucht wurde, bleibt. Der ist die
    #   eigentliche Auskunft.
    return ("**Durchsucht wurden unter anderem:**\n\n%s\n\n"
            "*Ein Fachbegriff aus diesen Titeln führt meist weiter.*"
            % liste)


def negativ_suchtext(frage):
    """Womit bei einer Negativfrage gesucht wird.

    Die positive Fragefform allein reicht nicht. "Aufgabe Extruders"
    findet die Aufgaben im Allgemeinen, aber der Abgleich braucht
    Fundstellen zu JEDER einzelnen Option - sonst gilt eine Option als
    unbelegt, nur weil die Suche sie nie angesehen hat. Genau dieser
    Fehler wuerde die falsche Antwort erzeugen und dabei ueberzeugt
    aussehen.

    Deshalb wandern die Optionstexte in die Suchanfrage.
    """
    teile = []
    kern = negativ_umdrehen(frage)
    if kern:
        teile.append(kern)
    for _, t in optionen_finden(frage):
        teile.append(t)
    return " ".join(" ".join(teile).split())[:400]


def option_zur_antwort(optionen, antwort):
    """Welche Option deckt sich mit der belegten Antwort?

    Rueckgabe (Buchstabe, sicher). "sicher" ist False, wenn zwei Optionen
    gleich gut passen oder keine ueberzeugt - dann lohnt die Rueckfrage
    beim Sprachmodell.

    Der Abgleich zaehlt Inhaltswoerter. Bei "tex" antwortet die Anlage
    "Gramm pro Kilometer Garn" und Option B lautet genauso - das findet
    die Regel. Steht in der Antwort dagegen nur "g/km", findet sie nichts,
    und das Modell wird gefragt. Einheiten in Kurzform sind der Grund,
    warum es den zweiten Weg ueberhaupt gibt.
    """
    # _wortflach, nicht _flach: fuer Wortvergleiche braucht es Grenzen.
    heu = _wortflach(antwort or "")
    if not heu.strip() or not optionen:
        return "", False
    punkte = []
    for b, t in optionen:
        woerter = [w for w in re.findall(r"\w{4,}", t)
                   if _flach(w) not in _FUELLWORT]
        if not woerter:
            punkte.append((0.0, b))
            continue
        # An Wortgrenzen, nicht als Teilstring. Sonst zaehlt "Gram"
        # (Tippfehler in Option A) als Treffer in "Gramm" aus Option B,
        # beide Optionen kommen sich nahe und die Zuordnung scheitert an
        # einem fremden Schreibfehler.
        treffer = sum(1 for w in woerter if _wort_drin(w, heu))
        punkte.append((treffer / float(len(woerter)), b))
    punkte.sort(reverse=True)
    beste, zweite = punkte[0], (punkte[1] if len(punkte) > 1 else (0.0, ""))
    # Mindestens zwei Drittel der Woerter muessen vorkommen, und die
    # zweitbeste Option muss deutlich zurueckliegen. Ein knappes Rennen
    # zwischen zwei Optionen ist kein Ergebnis, sondern ein Zufall.
    if beste[0] >= 0.66 and beste[0] - zweite[0] >= 0.34:
        return beste[1], True
    return "", False


def auswahl_auftrag(frage, antwort, optionen):
    """Der Auftrag ans Sprachmodell, wenn die Regel nicht ausreicht.

    Bewusst eng gefuehrt: Das Modell soll NICHT die Frage beantworten -
    das ist schon geschehen, mit Belegen. Es soll nur zuordnen, welche der
    vorgegebenen Moeglichkeiten der belegten Antwort entspricht. Damit
    kann es auch nichts hinzuerfinden.
    """
    liste = "\n".join("%s: %s" % (b, t) for b, t in optionen)
    return ("Unten steht eine belegte Fachantwort und darunter mehrere "
            "vorgegebene Moeglichkeiten.\n\n"
            "Deine einzige Aufgabe: Sage, welche Moeglichkeiten der "
            "Antwort entsprechen.\n\n"
            "Es koennen mehrere zutreffen. Antworte NUR mit den "
            "Buchstaben, durch Komma getrennt (Beispiel: B, C). Passt "
            "keine, antworte KEINE. Schreibe nichts weiter - keine "
            "Begruendung, keinen Satz.\n\n"
            "FRAGE:\n%s\n\nBELEGTE ANTWORT:\n%s\n\n"
            "MOEGLICHKEITEN:\n%s\n\nBuchstabe:"
            % (frageteil(frage)[:300], (antwort or "")[:2500], liste))


def buchstaben_lesen(modellantwort, optionen):
    """Zieht ALLE genannten Buchstaben aus der Modellantwort.

    Rueckgabe eine Liste in der Reihenfolge der Optionen, oder [].

    Mehrfachauswahl kommt im Pruefungskatalog regelmaessig vor: Bei
    "Welche sind kunststoffspezifische Features?" trafen B und C zu,
    genannt wurde nur B - weil die Auswertung nur einen
    Buchstaben kannte.

    Gelesen wird nur der Anfang der Modellantwort, und nur Buchstaben, die
    es in dieser Frage wirklich gibt.
    """
    erlaubt = [b for b, _ in optionen]
    kopf = (modellantwort or "").strip()[:120].upper()
    if re.match(r"^(KEINE|NONE|KEIN)\b", kopf):
        return []
    gefunden = {m.group(1) for m in re.finditer(r"\b([A-D])\b", kopf)}
    # Reihenfolge der Frage beibehalten, nicht die der Nennung
    return [b for b in erlaubt if b in gefunden]


def buchstabe_lesen(modellantwort, optionen):
    """Nur der erste Buchstabe - fuer Aufrufer, die einen einzelnen wollen."""
    raus = buchstaben_lesen(modellantwort, optionen)
    return raus[0] if raus else ""


def _wortflach(text):
    """Wie _flach, aber Wortgrenzen bleiben erhalten.

    _flach loescht jedes Trennzeichen und macht aus "Gramm pro Kilometer"
    ein "grammprokilometer". Das ist fuer Titelvergleiche gewollt, macht
    aber jeden Wortvergleich unmoeglich: "Gram" steckt dann in "Gramm",
    "Garn" in "Garnitur".

    Hier werden Trennzeichen zu Leerzeichen. Vorn und hinten steht je
    eines, damit sich ein Wort mit " wort " suchen laesst - das ist eine
    Wortgrenzenpruefung, die keinen regulaeren Ausdruck braucht.
    """
    t = (text or "").lower()
    for alt, neu in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        t = t.replace(alt, neu)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " " + " ".join(t.split()) + " "


def _wort_drin(wort, heuhaufen_wortflach):
    """Kommt das Wort als eigenes Wort vor?"""
    w = _wortflach(wort).strip()
    return bool(w) and (" %s " % w) in heuhaufen_wortflach


def negativ_auftrag(frage, antwort, optionen):
    """Der Auftrag ans Modell bei einer Negativfrage.

    Die Frage ist zu diesem Zeitpunkt schon beantwortet, mit Fundstellen
    und Belegen. Das Modell soll nur noch sagen, welche Moeglichkeit die
    Antwort als NICHT zutreffend ausweist.

    Warum nicht selbst rechnen: Bei der Extruder-Frage stand im Beleg "das
    Einbringen von Additiven", in der Option aber "Einarbeiten von
    Additiven". Eine Wortzaehlung haelt das fuer unbelegt, ein Leser nicht.
    """
    liste = "\n".join("%s: %s" % (b, t) for b, t in optionen)
    return ("Unten steht eine belegte Fachantwort auf eine Frage, die nach "
            "dem Nichtzutreffenden verlangt.\n\n"
            "Deine einzige Aufgabe: Sage, welche der Moeglichkeiten die "
            "Antwort als NICHT zutreffend ausweist.\n\n"
            "Antworte mit GENAU EINEM Buchstaben. Geht das aus der Antwort "
            "nicht hervor, antworte KEINE. Schreibe nichts weiter.\n\n"
            "FRAGE:\n%s\n\nBELEGTE ANTWORT:\n%s\n\n"
            "MOEGLICHKEITEN:\n%s\n\nBuchstabe:"
            % (frageteil(frage)[:300], (antwort or "")[:3000], liste))


# ============================================================================
#  Widerspruchspruefung: sagt der Fliesstext das Gegenteil seines Belegs?
#
#  Gemeldet wurde eine Antwort, die im Fliesstext
#  behauptete:
#
#      "... dass bei diesen Werkstoffen die ERHOEHUNG der Materialkosten
#       der Matrixwerkstoffe nur bedingt zur Senkung der Gesamtkosten
#       beitraegt"
#
#  Im Beleg darunter stand, woertlich und korrekt geprueft:
#
#      "Eine VERRINGERUNG der Materialkosten der Matrixwerkstoffe traegt
#       daher nur bedingt zur Senkung der Gesamtkosten bei."
#
#  Am Original nachgelesen: Der Beleg hat recht, der Fliesstext hatte die
#  Aussage umgedreht.
#
#  DIE LUECKE IST SYSTEMATISCH: Die Belegpruefung schlaegt ZITATE im
#  Quelldokument nach. Was der Fliesstext um die Zitate herum behauptet,
#  wurde nie gegen sie gehalten. Die Anlage versprach damit mehr, als sie
#  prueft - und der Fehler sieht besonders vertrauenswuerdig aus, weil
#  direkt darunter "woertlich im Original gefunden" steht.
#
#  Diese Pruefung KORRIGIERT NICHT. Sie warnt und stellt beide Saetze
#  nebeneinander. Ein Automat, der Fachaussagen umschreibt, waere
#  gefaehrlicher als der Fehler, den er behebt.
#
#  Und sie muss LEISE sein, wenn sie unsicher ist. Eine Warnung unter
#  einer richtigen Antwort ist schaedlicher als keine - das war schon
#  einmal der Fall, als eine Wortzaehlung eine vierfach belegte
#  Antwort in Zweifel zog.
# ============================================================================

# Gegensatzpaare, wie sie in Verarbeitungstexten vorkommen. Links die
# Richtung "mehr", rechts "weniger" - die Zuordnung ist gleichgueltig,
# geprueft wird nur, ob beide Seiten aufeinandertreffen.
_GEGENSAETZE = [
    ({"erhoehung", "erhoehen", "erhoeht", "steigerung", "steigern",
      "steigert", "zunahme", "zunehmend", "zunimmt", "anstieg", "steigt",
      "steigen", "hoeher", "groesser", "mehr", "verlaengerung",
      "verlaengert"},
     {"verringerung", "verringern", "verringert", "senkung", "senken",
      "senkt", "reduzierung", "reduzieren", "reduziert", "minderung",
      "absenkung", "abnahme", "abnehmend", "abnimmt", "sinkt", "sinken",
      "niedriger", "geringer", "kleiner", "weniger", "verkuerzung",
      "verkuerzt"}),
    ({"vorteil", "vorteile", "vorteilhaft", "guenstig", "geeignet",
      "zulaessig", "erlaubt", "moeglich"},
     {"nachteil", "nachteile", "nachteilig", "unguenstig", "ungeeignet",
      "unzulaessig", "verboten", "untersagt", "unmoeglich"}),
    ({"verbessert", "verbesserung", "verbessern"},
     {"verschlechtert", "verschlechterung", "verschlechtern"}),
    ({"schneller", "beschleunigt", "beschleunigung"},
     {"langsamer", "verzoegert", "verzoegerung"}),
    ({"weich", "weicher", "elastisch", "duktil"},
     {"hart", "harter", "sproede", "steif"}),
]


def _worte(text):
    """Inhaltswoerter in Vergleichsform, Reihenfolge erhalten."""
    flach = _wortflach(text)
    return [w for w in flach.split() if w]


# Woerter, die zwischen dem Richtungswort und seinem Bezug stehen duerfen.
_BINDEWORT = {"der", "die", "das", "des", "dem", "den", "von", "vom",
              "eines", "einer", "zur", "zum", "bei", "in", "im", "an",
              "auf", "aus"}


def _bezugswoerter(worte, stelle, weite=3):
    """Worauf bezieht sich das Wort an dieser Stelle?

    Ein breites Umfeld taugt dafuer nicht. Der erste Entwurf nahm alle
    laengeren Woerter im Umkreis von sieben - damit teilten "Erhoehung der
    Materialkosten" und "zur Senkung der Gesamtkosten" die Woerter
    "bedingt" und "senkung", und die Pruefung entwarnte sich selbst.
    Umgekehrt fanden zwei voellig verschiedene Saetze zufaellig ein
    gemeinsames Wort und loesten Fehlalarm aus.

    Deutsche Fachsprache stellt diese Woerter fast immer in eine
    Nominalgruppe: ERHOEHUNG der MATERIALKOSTEN, SENKUNG der GESAMTKOSTEN.
    Bezug ist deshalb das naechste laengere Wort dahinter, ueber
    Bindewoerter hinweg. Bei Verben zaehlt auch das Wort davor - "die
    Temperatur steigt".
    """
    raus = set()
    # Nach vorn bis zu ZWEI Inhaltswoerter. Eines genuegt nicht: In
    # "Vorteil der hohen Festigkeit" ist das erste ein Adjektiv, und
    # "hohen" gegen "geringen" hat nichts gemeinsam - gemeint ist beide
    # Mal die Festigkeit.
    genommen = 0
    i = stelle + 1
    schritte = 0
    while i < len(worte) and schritte < weite + 2 and genommen < 2:
        w = worte[i]
        i += 1
        schritte += 1
        if w in _BINDEWORT or len(w) < 5 or w in _FUELLWORT:
            continue
        raus.add(w)
        genommen += 1
    # Nach hinten eines - das Subjekt eines Verbs ("die Temperatur steigt")
    j = stelle - 1
    schritte = 0
    while j >= 0 and schritte < weite:
        w = worte[j]
        j -= 1
        schritte += 1
        if w in _BINDEWORT or len(w) < 5 or w in _FUELLWORT:
            continue
        raus.add(w)
        break
    return raus


def _satz_um(text, wort):
    """Der Satz, in dem ein Wort steht - fuer die Anzeige."""
    flach = _wortflach(text)
    stelle = flach.find(" %s " % wort)
    if stelle < 0:
        return ""
    # Im Originaltext die entsprechende Stelle grob wiederfinden
    anteil = stelle / max(1, len(flach))
    mitte = int(anteil * len(text))
    anfang = max(0, text.rfind(".", 0, mitte) + 1)
    ende = text.find(".", mitte)
    if ende < 0:
        ende = min(len(text), mitte + 220)
    return " ".join(text[anfang:ende + 1].split())[:260]


def widersprueche(fliesstext, pruefungen):
    """Wo widerspricht der Fliesstext einem geprueften Beleg?

    Rueckgabe Liste von (wort_im_text, wort_im_beleg, satz_text,
    satz_beleg). Leer, wenn nichts Eindeutiges gefunden wird.

    Bedingungen, alle drei muessen zutreffen - sonst wird geschwiegen:
      1. Ein Gegensatzpaar trifft aufeinander: eine Seite im Fliesstext,
         die andere im Beleg.
      2. Beide Stellen teilen mindestens ein laengeres Inhaltswort im
         Umfeld. Ohne diesen Bezug waeren "die Temperatur steigt" und "die
         Kosten sinken" ein Widerspruch, obwohl sie von Verschiedenem
         reden.
      3. Das Gegenwort steht NICHT ebenfalls im Fliesstext. Nennt der Text
         beide Richtungen, referiert er den Beleg vollstaendig.
    """
    if not fliesstext or not pruefungen:
        return []
    t_worte = _worte(fliesstext)
    raus, gesehen = [], set()

    def vorkommen(worte, menge):
        """Jedes Vorkommen eines Wortes aus der Menge, mit seinem Umfeld."""
        return [(w, _bezugswoerter(worte, i))
                for i, w in enumerate(worte) if w in menge]

    for p in pruefungen:
        if p.get("urteil") not in ("woertlich", "geglaettet", "teilweise"):
            continue
        beleg = p.get("original") or ""
        if not beleg:
            continue
        b_worte = _worte(beleg)

        for links, rechts in _GEGENSAETZE:
            for seite_t, seite_b in ((links, rechts), (rechts, links)):
                # Der BEZUG entscheidet, nicht das blosse Vorkommen. Im
                # echten Fall stand "Erhoehung der Materialkosten" im Text
                # und "zur Senkung der Gesamtkosten" ebenfalls - eine
                # Pruefung auf "steht das Gegenwort irgendwo im Text"
                # schwieg deshalb und liess den Widerspruch durch.
                for wt, bezug_t in vorkommen(t_worte, seite_t):
                    if not bezug_t:
                        continue
                    for wb, bezug_b in vorkommen(b_worte, seite_b):
                        gemeinsam = bezug_t & bezug_b
                        if not gemeinsam:
                            continue
                        # Entwarnung nur bei GLEICHEM Bezug: Nennt der Text
                        # die andere Richtung fuer dieselbe Sache, gibt er
                        # den Beleg vollstaendig wieder.
                        entwarnt = False
                        for _, bezug_gegen in vorkommen(t_worte, seite_b):
                            if bezug_gegen & gemeinsam:
                                entwarnt = True
                                break
                        if entwarnt:
                            continue
                        marke = (wt, wb, tuple(sorted(gemeinsam))[:2])
                        if marke in gesehen:
                            continue
                        gesehen.add(marke)
                        raus.append((wt, wb,
                                     _satz_um(fliesstext, wt),
                                     " ".join(beleg.split())[:260]))
    return raus


def widerspruchshinweis(fliesstext, pruefungen):
    """Der Hinweis, der unter die Antwort gehoert. Leer, wenn alles passt."""
    gefunden = widersprueche(fliesstext, pruefungen)
    if not gefunden:
        return ""
    # Vorsichtig formuliert, mit Absicht: Die Pruefung erkennt
    # gegenlaeufige Richtungen bei gleichem Gegenstand. Meistens ist das ein
    # echter Fehler ("Erhoehung" statt "Verringerung"), es
    # koennen aber zwei verschiedene Vorgaenge gemeint sein. Ein Hinweis,
    # der um einen Blick bittet, ist in beiden Faellen richtig - eine
    # Fehlerbehauptung waere es nur im ersten.
    teile = ["**⚠ Möglicher Widerspruch zwischen Antwort und Beleg.**"]
    for wt, wb, satz_t, satz_b in gefunden[:3]:
        teile.append("")
        teile.append("- Im Text steht **%s**, im Beleg **%s**."
                     % (_wort_wie_geschrieben(wt, satz_t or fliesstext),
                        _wort_wie_geschrieben(wb, satz_b)))
        if satz_t:
            teile.append("  - Text: „%s“" % satz_t)
        if satz_b:
            teile.append("  - Beleg: „%s“" % satz_b)
    teile.append("")
    teile.append("Prüfe den Zusammenhang am Original. Die abweichenden Wörter "
                 "allein beweisen noch keinen inhaltlichen Widerspruch.")
    return "\n".join(teile)


def _wort_wie_geschrieben(flachwort, text):
    """Das Wort so, wie es im Satz steht ("Erhöhung" statt "erhoehung")."""
    for w in re.findall(r"[^\W_]+", text or ""):
        if _wortflach(w).strip() == flachwort:
            return w
    return flachwort


# Eine Quellenangabe des Modells, z. B. "(Quelle: Abschnitt 5.4)".
_QUELLENANGABE = re.compile(r"\(Quelle:[^)]{0,120}\)")
# Die Fussnotenmarke, die eine GEPRUEFTE Fundstelle anzeigt.
_MARKE_NACH = re.compile(r"^[ \t]*(?:⚠️|⚠)?[ \t]*\[\d{1,2}\]")
# Irgendwo in der Zeile - siehe unbelegte_aussagen().
_IRGENDEINE_MARKE = re.compile(r"\[\d{1,2}\]")


def unbelegte_aussagen(fliesstext):
    """Aussagen, die eine Quelle nennen, aber kein Zitat mitbringen.

    Erkennbar daran, dass hinter der Quellenangabe KEINE Fussnotenmarke
    steht: Die Marke setzt die Belegpruefung nur dort, wo sie ein Zitat
    im Original nachgeschlagen hat.

    Zurueck kommt der Satz, in dem die Angabe steht - gekuerzt, damit der
    Hinweis lesbar bleibt.
    """
    raus, gesehen = [], set()
    for m in _QUELLENANGABE.finditer(fliesstext or ""):
        anfang = fliesstext.rfind("\n", 0, m.start()) + 1
        ende = fliesstext.find("\n", m.end())
        zeile = fliesstext[anfang:ende if ende > 0 else len(fliesstext)]

        # Traegt die Zeile IRGENDWO eine Fussnotenmarke, ist die Aussage
        # belegt - auch wenn hinter DIESER Klammer keine steht. Eine
        # Aufzaehlung wie "(Quelle: A) [3] (Quelle: B) [4] (Quelle: C)"
        # gehoert zu einer einzigen, zweifach belegten Aussage.
        if _IRGENDEINE_MARKE.search(zeile):
            continue

        satz = fliesstext[anfang:m.start()]
        # Auszeichnung und Aufzaehlungszeichen weg - gelesen wird der Satz,
        # nicht das Markdown.
        satz = satz.replace("**", "").replace("*", "")
        satz = re.sub(r"^\s*(?:\d{1,2}[.)]|[-•])\s*", "", satz)
        satz = " ".join(satz.split()).strip(" :–-")
        if len(satz) < 12 or satz in gesehen:
            continue
        gesehen.add(satz)
        raus.append(satz[:150])
    return raus


def unbelegt_hinweis(fliesstext):
    """Der Hinweis, der unter die Antwort gehoert. Leer, wenn alles belegt."""
    offen = unbelegte_aussagen(fliesstext)
    if not offen:
        return ""
    # Bewusst zurueckhaltend formuliert: Die Aussage kann richtig sein. Was
    # fehlt, ist der Nachweis - und genau das steht hier, nicht mehr.
    # Gekuerzt: Die Aufzaehlung der Aussagen im Wortlaut ist weg.
    #   Sie stehen bereits oben in der Antwort - sie ein zweites Mal zu
    #   zitieren verdoppelte den Text und erklaerte nichts. Die ZAHL bleibt,
    #   denn sie ist die Warnung.
    # GANZ ENTFERNT. Die blosse Zahl ("Welche 5 Aussagen denn?") ist nicht
    #   handhabbar; MIT den Aussagen im Wortlaut war es zu lang. Beides
    #   falsch, also keins von beidem: "Antworten koennen Fehler enthalten"
    #   deckt es ab, und jede Aussage ohne Zitat traegt ohnehin keine
    #   Fundstelle.
    #   Die Funktion bleibt - unbelegte_aussagen() wird im Protokoll noch
    #   gebraucht.
    return ""
