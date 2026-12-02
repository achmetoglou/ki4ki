"""K4 - Stoerfall-Kontext (Implementierungsleitfaden S. 115, UC 1
"KI-gestuetzte Stoerfallassistenz, Breakdown-to-Recovery").

Aus einer Eingabe werden die Kontextparameter gelesen - als Felder
("Anlage: SGM-3 · Fehlercode: E42 · Symptom: Duese tropft") oder aus dem
Satz ("an der SGM-3 kommt E42, die Duese tropft"). Damit wird die Suche
gezielt (Fehlerkataloge, Handbuecher, Berichte) und die Antwort bekommt die
Form Ursache · Massnahme · Quelle · Gueltigkeit - oder eine Eskalation,
wenn nichts belegt ist.
"""
import re

_FELD = re.compile(
    r"\b(anlage|maschine|linie|aggregat|fehlercode|fehler-?nr\.?|code|alarm|symptom|"
    r"rolle|material|bauteil)\s*[:=]\s*([^;,\n·|]{1,80})", re.I)
_CODE = re.compile(
    r"\b(?:fehler(?:code|nummer|nr\.?)?|alarm|error|störung|stoerung|code|meldung)\s*[:#]?\s*"
    r"([A-Z]{0,4}[-_ ]?\d{2,6}[A-Z]?)\b|\b([A-Z]{1,3}[-_]?\d{3,5})\b", re.I)
_STOERWORT = re.compile(
    r"\b(st(ö|oe)rung|st(ö|oe)rfall|fehler(?:code|meldung|bild)?|alarm|ausfall|defekt|"
    r"stillstand|blockiert|l(ä|ae)uft nicht|geht nicht|tropft|leckt|quietscht|"
    r"(ü|ue)berhitzt|vibriert|ausschuss|troubleshoot|fehlersuche|ursache|abhilfe|"
    r"ma(ß|ss)nahme|was tun|wie beheb)", re.I)
_SIGNAL = re.compile(_STOERWORT.pattern + r"|\b(?:anlage|maschine|linie|aggregat|meldung|warnung|steht still)", re.I)
_PRODUKTWORT = re.compile(r"\b(?:datenbl(?:a|ä|ae)tt\w*|typ(?:en)?|sorte\w*|werkstoff\w*|kennwert\w*|produkt\w*|"
                          r"grade|type|handelsname\w*)\b", re.I)
# "Was bedeutet E104?", "Wofuer steht W100?" - ausser Fragewort und Verb nur der Code.
_NUR_CODE_DAVOR = re.compile(r"^\s*(?:was|wof(?:ü|ue)r)\s+(?:bedeutet|hei(?:ß|ss)t|ist|steht|meint)\s+"
                             r"(?:(?:der|die|das|denn|eigentlich)\s+)*$", re.I)
_ANLAGE_IM_SATZ = re.compile(
    r"\b(?i:an|bei|auf)\s+(?:(?i:der|dem|den|die|unserer|unserem|einer|einem)\s+)?"
    r"((?:[A-ZÄÖÜ][\w\-]{1,20}\s?){1,3}\d{0,4}|[A-Z]{2,6}[- ]?\d{1,4})")
_ANLAGENWORT = re.compile(r"(?:anlage|maschine|linie|aggregat|extruder|presse|ofen|pumpe|roboter|mischer|"
                          r"m(?:ü|ue)hle|granulator|trockner|wickler|k(?:ü|ue)hlung|station|zelle)\b", re.I)
_KEINE_ANLAGE = re.compile(r"^(?:seiten?|folien?|bild(?:er|ern)?|abbildung(?:en)?|tabellen?|kapitel|abschnitt|"
                           r"anhang|absatz|teil|nummer|version|ausgabe|auftrag|angebot|probe[n]?)\b", re.I)


def _anlage(kandidat):
    """Der Kandidat aus dem Satz, wenn er wie eine Anlage aussieht - sonst ""."""
    k = (kandidat or "").strip()
    if not k or _KEINE_ANLAGE.match(k):
        return ""
    return k if (re.search(r"\d", k) or _ANLAGENWORT.search(k.split()[0])) else ""


def erkennen(frage):
    """{'anlage','fehlercode','symptom','rolle','material'} - leere Strings, wenn nichts."""
    f = frage or ""
    aus = {"anlage": "", "fehlercode": "", "symptom": "", "rolle": "", "material": ""}
    for m in _FELD.finditer(f):
        k, v = m.group(1).lower(), m.group(2).strip()
        if k in ("anlage", "maschine", "linie", "aggregat"):
            aus["anlage"] = aus["anlage"] or v
        elif k in ("fehlercode", "fehler-nr", "fehler-nr.", "fehlernr", "code", "alarm"):
            aus["fehlercode"] = aus["fehlercode"] or v
        elif k == "symptom":
            aus["symptom"] = aus["symptom"] or v
        elif k == "rolle":
            aus["rolle"] = v
        elif k in ("material", "bauteil"):
            aus["material"] = v
    if not aus["fehlercode"]:
        for m in _CODE.finditer(f):
            if m.group(1) or _nackter_code(f, m.start(2), m.end(2)):
                aus["fehlercode"] = (m.group(1) or m.group(2) or "").strip()
                break
    if not aus["anlage"]:
        for m in _ANLAGE_IM_SATZ.finditer(f):
            if not _STOERWORT.match(m.group(1)) and _anlage(m.group(1)):
                aus["anlage"] = _anlage(m.group(1))
                break
    if not aus["symptom"]:
        # Der Satzteil mit dem Stoerwort, ohne Feldangaben
        rest = _FELD.sub(" ", f)
        m = _STOERWORT.search(rest)
        if m:
            anfang = max(rest.rfind(",", 0, m.start()), rest.rfind(".", 0, m.start()), -1) + 1
            ende = min([x for x in (rest.find(".", m.end()), rest.find("?", m.end()), rest.find(",", m.end())) if x > 0] or [len(rest)])
            aus["symptom"] = rest[anfang:ende].strip(" .?!")[:120]
    return aus


def _nackter_code(frage, start, ende):
    import assistent
    davor, danach = frage[:start], frage[ende:]
    kennung = re.match(r"[A-Za-z]+", frage[start:ende])
    if kennung and kennung.group(0).lower() in assistent._KUNSTSTOFFE:
        return False                    # "PE100": Werkstoffklasse
    if not _SIGNAL.search(frage) and not (_NUR_CODE_DAVOR.match(davor) and re.fullmatch(r"[\s?!.]*", danach)):
        return False
    # Ein Stoerwort im selben Satzteil vor dem Code schlaegt das Produktwort ("Fehler bei Typ XY-100").
    teil = re.split(r"[,.;:!?]|\s[-–]\s", davor)[-1]
    if _PRODUKTWORT.search(frage) and not _STOERWORT.search(teil):
        return False
    if davor.endswith("/"):
        return False
    m = re.search(r"([A-Za-z]{2,4})[\s\-]*$", davor)
    return not (m and m.group(1).lower() in assistent._KUNSTSTOFFE)


def ist_stoerfall(frage):
    """Stoerfall-Eingabe? Ein Fehlercode oder ein Stoerwort mit Anlagenbezug."""
    k = erkennen(frage)
    if k["fehlercode"]:
        return True
    return bool(_STOERWORT.search(frage or "")) and bool(k["anlage"] or k["symptom"])


def suchbegriffe(kontext, frage=""):
    """Die Begriffe fuer die Suche in Fehlerkatalogen und Handbuechern."""
    aus = []
    for k in ("fehlercode", "anlage", "symptom", "material"):
        v = (kontext or {}).get(k) or ""
        if v:
            aus.append(v)
    if not aus and frage:
        aus.append(frage)
    return aus


def kontext_zeile(kontext):
    teile = [("%s: %s" % (k.capitalize(), v)) for k, v in (kontext or {}).items() if v]
    return " · ".join(teile)
