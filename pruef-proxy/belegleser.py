#!/usr/bin/env python3
import re
import time

import gespraech
import tabellenzeilen

SEITE_ZEICHEN = 12000
GESAMT_SEKUNDEN = 45.0
# Unter so viel Restzeit beginnt kein Aufruf mehr.
MINDEST_SEKUNDEN = 5.0
FENSTER_ZEICHEN = 4000
HOECHSTENS_ZEILEN = 8

# ---- Seite mit Zeilennummern ----------------------------------------------------------------------------------------


def seitenzeilen(seite):
    """[(Nr, kompakte Zeile, Rohzeile)] der nicht leeren Zeilen, ab 1. kompakt ist zeilentreu: Zeile i ist genau die
    i-te nicht leere Rohzeile - die Rohzeile traegt den Wortlaut fuer die Markierung (/stelle)."""
    roh = [z for z in (seite or "").replace("\r\n", "\n").replace("\r", "\n").split("\n") if z.strip()]
    return [(i, tabellenzeilen.kompakt(z).strip(), z) for i, z in enumerate(roh, 1)]


def auftrag(zeilen, saetze):
    return "%s\n\n%s\n%s\n\n%s\n%s" % (
        gespraech.BELEGLESER_AUFTRAG, gespraech.BELEGLESER_SEITE_KOPF,
        "\n".join("L%d: %s" % (i, k) for i, k, _r in zeilen),
        gespraech.BELEGLESER_AUSSAGEN_KOPF,
        "\n".join("%d: %s" % (j, " ".join(str(s).split())) for j, s in enumerate(saetze, 1)))


def antwort_token(anzahl):
    return min(500, 24 + 30 * int(anzahl))


_WERT_ZELLE = re.compile(r"^[<>≤≥±~≈=+\-−]?\s*\d")
_PUNKTFUEHRUNG = re.compile(r"\.{4,}|(?:\. ){3,}|…{2,}")


def echte_tabellenseite(seite):
    n = 0
    for _i, k, r in seitenzeilen(seite):
        if _PUNKTFUEHRUNG.search(r) or " | " not in k:
            continue
        zellen = [z.strip() for z in k.split(" | ")]
        if sum(1 for z in zellen[1:] if _WERT_ZELLE.match(z)) >= 2:
            n += 1
    return n >= 3


# ---- Antwort lesen --------------------------------------------------------------------------------------------------
_WOERTER = {}


def _woerter():
    if not _WOERTER:
        for wort, art in ((gespraech.BELEGLESER_JA, "ja"), (gespraech.BELEGLESER_NEIN, "nein"),
                          (gespraech.BELEGLESER_TEILWEISE, "teilweise")):
            _WOERTER[wort.lower()] = art
    return _WOERTER


def _zeile_muster():
    w = "|".join(re.escape(x) for x in sorted(_woerter(), key=len, reverse=True))
    # "1: JA | L3", "**1:** ja - L3", "[1] NEIN", "1. TEILWEISE (L7-L9)", "- 2) JA: 4, 5"
    return re.compile(r"^(?:[-*•]\s+)?[*_]*\s*(?:\[(\d{1,2})\]|(\d{1,2}))\s*[:.)]?[*_]*\s*[*_]*(%s)(?![\w])[*_]*(.*)$"
                      % w, re.I)


_ZEILENNUMMERN = re.compile(r"(?<![\w.])([LZ]?)\s?(\d{1,4})(?:\s*[-–]\s*[LZ]?\s?(\d{1,4}))?(?!\w)", re.I)


def _nummern(rest):
    """Zeilennummern aus dem Rest einer Antwortzeile. Stehen Nummern mit "L" da, zaehlen nur die - "JA | L5 (72 MPa)"
    zitiert Zeile 5, nicht "Zeile 72"."""
    treffer = _ZEILENNUMMERN.findall(rest or "")
    if any(p for p, _a, _b in treffer):
        treffer = [t for t in treffer if t[0]]
    aus = []
    for _p, a, b in treffer:
        von, bis = int(a), int(b or a)
        if bis < von or bis - von > 20:
            bis = von
        aus.extend(range(von, bis + 1))
    return list(dict.fromkeys(aus))


def lesen(antwort, anzahl):
    muster = _zeile_muster()
    aus = {}
    for z in str(antwort or "").split("\n"):
        m = muster.match(z.strip())
        if not m:
            continue
        nr = int(m.group(1) or m.group(2))
        if not 1 <= nr <= anzahl:
            continue
        e = (_woerter()[m.group(3).lower()], _nummern(m.group(4)))
        if len(e[1]) > HOECHSTENS_ZEILEN:
            e = ("konflikt", [])
        if nr in aus and aus[nr] != e:
            aus[nr] = ("konflikt", [])
        else:
            aus.setdefault(nr, e)
    return aus or None


# ---- Harte Waechter -------------------------------------------------------------------------------------------------
_HOCH = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻", "0123456789-")
_HOCHZAHL = "⁻⁰¹²³⁴⁵⁶⁷⁸⁹"
_EXPONENT_MIT = re.compile(r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*[*·×xX]\s*10\s*(?:\^\s*([-−]?\d{1,2})|([%s]{1,3}))"
                           % _HOCHZAHL)
_EXPONENT_VERLOREN = re.compile(r"(?<![\d.,])([1-9])\s*[*·]\s*10([1-9])(?![\d.,])(?!\s*(?:[mµc]?m\b|[x×X*]))")
_EXPONENT_OHNE = re.compile(r"(?<![\d.,*·×^])\b10\s*(?:\^\s*([-−]?\d{1,2})|([%s]{1,3}))" % _HOCHZAHL)
_SEITENBEZUG = re.compile(r"\b(?:auf\s+)?(?:Seite|Seiten|S\.|Folie|Blatt)\s*\d{1,4}(?:\s*[-–‐‑‒−—]\s*\d{1,4})?",
                          re.I)
# Norm: nur die Bezeichnung (R13) - Organisation, Nummer, Teile "-2", ein Zusatz "/1eA", "/B50". Kein ":" oder "." mit
#   dem Wort dahinter ("ISO 178: 2900 MPa", "ISO 178. Weitere"), keine Jahreszahl.
_NORM = re.compile(r"\b(ISO|DIN|EN|ASTM|IEC|VDE|VDI|DVS|UL|SAE|ANSI|BS|JIS|NF|GB)\s?([A-Z]{0,2})\s?(\d{1,6})"
                   r"((?:-\d{1,3}(?![\d.,]\d))*)(/[0-9A-Za-z]{1,4})?(?![\w])")
_ORG = re.compile(r"\b(ISO|ASTM|DIN|IEC)\b")
_CODE = re.compile(r"(?<![\w-])(?=[\w-]*[A-Za-zÄÖÜäöü])(?=[\w-]*\d)[A-Za-zÄÖÜäöüß0-9]+(?:[-/][A-Za-z0-9]+)*(?![\w-])")
_EINHEIT_MIT_ZIFFER = re.compile(r"^(?:[kmcdµuμn]?m|mm|s|h|min|[km]?g|m?l|[km]?n|[kmg]?pa|k?j|[km]?w|[km]?v)[0-9]$",
                                 re.I)
_WORTTEIL = re.compile(r"[A-Za-zÄÖÜäöüß]{4,}")
_ADRESSE = re.compile(r"(?<![\w.@-])(?:(?:https?://)?www\.[\w-]+(?:\.[\w-]+)+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
                      r"|https?://[\w-]+(?:\.[\w-]+)+|[\w-]+(?:\.[\w-]+)*\.(?:com|de|net|org|eu|info|at|ch|io|biz))"
                      r"(?![\w@-])(?!\.\w)", re.I)
# "m2", "mm3" -> "m²", "mm³": die Ziffer einer Flaechen-/Raumeinheit ist keine Zahl der Aussage.
_EINHEIT_HOCH = re.compile(r"(?<![\w])([kmcdµu]?m)([23])(?![\w])")
# Vorzeichen (R12): ein Minus direkt vor der Ziffer, am Zeilenanfang oder nach Leerraum, "(", "=", ":", "/", "|".
#   "527-2" und "Probe-3" sind keine negativen Zahlen.
_NEGATIV = re.compile(r"(?:^|(?<=[\s(=:;/\[|]))[-−](\d+(?:[.,]\d+)*)")
_KETTE = re.compile(r"\d+(?:[.,]\d+)?(?:\s*[x×X*]\s*\d+(?:[.,]\d+)?)+")
_EINHEITEN = (("n/mm²", "mpa"), ("n/mm2", "mpa"), ("mpa", "mpa"), ("gpa", "gpa"), ("kpa", "kpa"), ("ksi", "ksi"),
              ("psi", "psi"), ("kj/m²", "kj/m²"), ("kj/m2", "kj/m²"), ("ft·lb/in²", "ft·lb/in²"),
              ("ft·lb/in", "ft·lb/in"), ("j/m", "j/m"), ("°c", "°c"), ("°f", "°f"), ("%", "%"), ("g/cm³", "g/cm³"),
              ("g/cm3", "g/cm³"), ("kg/m³", "kg/m³"), ("mm/min", "mm/min"), ("µm", "µm"), ("mm", "mm"), ("cm", "cm"),
              ("khz", "khz"), ("hz", "hz"), ("min", "min"), ("hr", "h"), ("h", "h"), ("tage", "tage"),
              ("kv/mm", "kv/mm"), ("v/mil", "v/mil"), ("kn", "kn"), ("n", "n"), ("€", "€"), ("eur", "€"))
_EINHEIT_KANON = dict(_EINHEITEN)

_STRICHE = "-‐‑‒–−­"
# Hinter einem Ein-Buchstaben-Kuerzel: keine Ziffer ("UL94 V-0", "V0") und keine Abkuerzung ("5 J. alt", "s. o.").
_EIN = r"(?![%s]?\d)(?!\.\s?(?-i:[a-zäöüß]))" % _STRICHE
_MASS_MUSTER = (
    # Anteile - "% (w/w)", "% by weight" vor "%"
    r"%\s?\(?\s?[wmv]\s?/\s?[wmv]\s?\)?", r"%\s?by\s?(?:weight|mass|wt|vol(?:ume)?)",
    r"(?:gew(?:ichts)?|wt|ma(?:ssen|sse)?|mass|m|vol(?:umen)?|mol|at(?:om)?)\s?\.?\s?[%s]?\s?%%" % _STRICHE,
    r"prozentpunkte?|%%\s?[%s]?\s?punkte?" % _STRICHE,
    r"(?:gew|wt|mass|vol)\s?\.?\s?[%s]?\s?ppm|ppm[wv]" % _STRICHE,
    r"(?:gewichts|massen|volumen|mol|atom)?prozent", r"percent", r"%", r"‰", r"promille", r"pp[mb]",
    # zusammengesetzt
    r"(?:g|cm³|ml)\s?/\s?10\s?min",
    r"k?n\s?/\s?mm²", r"n\s?/\s?m²",
    r"k?g\s?/\s?(?:cm³|ccm|ml|dm³|m³|m²|mol)",
    r"k?j\s?/\s?\(?\s?k?g\s?[·⋅*.]?\s?k\s?\)?",
    r"w\s?/\s?\(?\s?m\s?[·⋅*.]?\s?k\s?\)?",
    r"k?j\s?/\s?(?:kg|g|m²|m)",
    r"k?v\s?/\s?(?:mm|mil)",
    r"(?:°\s?c|k|mm|m)\s?/\s?(?:min|s|h)",
    r"ft\s?[·⋅*.-]?\s?lb\s?/\s?in²?",
    r"/\s?s",
    r"[mkhg]?pa(?:\s?[·⋅*]\s?s|\.s|\s?s)?(?!\d)",
    r"[kmg]?(?:[ΩΩ]|ohm)(?:\s?[·⋅*-]?\s?c?m)?",
    r"[km]?n\s?[·⋅*]\s?m",
    # Woerter
    r"(?:nano|mikro|micro|milli|zenti|centi|kilo)?meter(?:n|s)?", r"mikron|microns?",
    r"(?:milli|kilo)?gramm", r"tonnen?",
    r"sek(?:unden?)?|sec(?:onds?)?|seconds?", r"min(?:uten?|utes?)?",
    r"std(?!\.?\s?[%s]?\s?abw)(?!\.?\s*\d)|stunden?|hours?|hrs?" % _STRICHE,
    r"tage?n?|days?", r"kelvin", r"grad\s?c(?:elsius)?", r"deg\s?[cf]", r"euro?", r"usd|chf",
    # Kuerzel
    r"[kcdmµμn]?m[²³]", r"[kcdmµμn]m", r"ml", r"[mµμ]s", r"[mµμk]g", r"m?bar", r"[kp]si",
    r"°\s?[cf]", r"°\s?k", r"°(?!\s?[cfk])", r"℃|℉", r"[km]?w\s?h", r"[kmg]?hz", r"[km][vwjn]", r"€|\$",
    r"um(?!\s*\d)(?!\s+[A-Za-zÄÖÜäöüß])", r"u[gs]", r"[µμ]\s[mgs]",
    r"k(?![%s]\w)%s" % (_STRICHE, _EIN), r"[tgmsvdwj]" + _EIN, r"[hn]",
)
_MASS_SCHWANZ = r"(?:[/·⋅*]\(?[A-Za-zµμΩΩ°][A-Za-zµμΩΩ²³]*(?:[·⋅*/][A-Za-zµμΩΩ°][A-Za-zµμΩΩ²³]*)*\)?)?"
_MASS_ALT = "|".join(_MASS_MUSTER)
_MASS_TRENNER = re.compile(r"[%s\s.()·⋅*]" % _STRICHE)


def _mass_tabellen():
    """(_MASS_GENAU, _MASS_KLEIN): Schluessel (Schreibung ohne Trenner) -> kanonische Einheit."""
    genau = {"K": "k", "t": "t", "g": "g", "m": "m", "s": "s", "d": "d", "V": "v", "W": "w", "J": "j", "N": "n",
             "Pa": "pa", "Nm": "n·m", "um": "µm", "ug": "µg", "us": "µs"}
    klein = {"%": "%", "prozent": "%", "percent": "%", "‰": "‰", "promille": "‰", "ppm": "ppm", "ppb": "ppb",
             "prozentpunkt": "%-punkte", "prozentpunkte": "%-punkte", "%punkt": "%-punkte", "%punkte": "%-punkte",
             "gewppm": "ppm(w)", "wtppm": "ppm(w)", "massppm": "ppm(w)", "ppmw": "ppm(w)", "volppm": "ppm(v)",
             "ppmv": "ppm(v)",
             "%w/w": "gew.-%", "%m/m": "gew.-%", "%v/v": "vol.-%", "%byweight": "gew.-%", "%bymass": "gew.-%",
             "%bywt": "gew.-%", "%byvol": "vol.-%", "%byvolume": "vol.-%", "gewichtsprozent": "gew.-%",
             "massenprozent": "gew.-%", "volumenprozent": "vol.-%", "molprozent": "mol-%", "atomprozent": "at.-%",
             "hpa": "hpa", "kpa": "kpa", "gpa": "gpa", "n/mm²": "MPa", "kn/mm²": "gpa", "n/m²": "pa",
             "bar": "bar", "psi": "psi", "ksi": "ksi", "°": "°", "°k": "k",
             "pas": "pa·s", "kpas": "kpa·s", "w/m/k": "w/(m·k)",
             "n": "n", "kn": "kn", "knm": "kn·m",
             "µg": "µg", "kg": "kg", "gramm": "g", "milligramm": "mg", "kilogramm": "kg",
             "tonne": "t", "tonnen": "t",
             "µs": "µs", "min": "min", "h": "h", "°c": "°c", "°f": "°f", "℃": "°c", "℉": "°f",
             "kelvin": "k", "gradcelsius": "°c", "gradc": "°c", "degc": "°c", "degf": "°f",
             "g/10min": "g/10min", "cm³/10min": "cm³/10min", "ml/10min": "cm³/10min", "ml": "cm³",
             "w/mk": "w/(m·k)", "ftlb/in": "ft·lb/in", "ftlb/in²": "ft·lb/in²", "/s": "1/s",
             "kv": "kv", "kv/mm": "kv/mm", "v/mm": "v/mm", "v/mil": "v/mil", "kw": "kw", "kwh": "kwh", "wh": "wh",
             "kj": "kj", "hz": "hz", "khz": "khz", "ghz": "ghz", "€": "€", "eur": "€", "euro": "€", "$": "$",
             "usd": "$", "chf": "chf"}
    for teil, kanon in (("gew", "gew.-%"), ("gewichts", "gew.-%"), ("wt", "gew.-%"), ("ma", "gew.-%"),
                        ("masse", "gew.-%"), ("massen", "gew.-%"), ("mass", "gew.-%"), ("m", "gew.-%"),
                        ("vol", "vol.-%"), ("volumen", "vol.-%"), ("mol", "mol-%"), ("at", "at.-%"),
                        ("atom", "at.-%")):
        klein[teil + "%"] = kanon
    for vor, kanon in (("", "m"), ("nano", "nm"), ("mikro", "µm"), ("micro", "µm"), ("milli", "mm"),
                       ("zenti", "cm"), ("centi", "cm"), ("kilo", "km")):
        for nach in ("", "n", "s"):
            klein[vor + "meter" + nach] = kanon
    for wort in ("mikron", "micron", "microns"):
        klein[wort] = "µm"
    for vor in ("k", "c", "d", "µ", "n", ""):
        for hoch in ("²", "³"):
            klein[vor + "m" + hoch] = vor + "m" + hoch
        if vor:
            klein[vor + "m"] = vor + "m"
    for wort, kanon in (("sek", "s"), ("sekunde", "s"), ("sekunden", "s"), ("sec", "s"), ("second", "s"),
                        ("seconds", "s"), ("minute", "min"), ("minuten", "min"), ("minutes", "min"), ("std", "h"),
                        ("stunde", "h"), ("stunden", "h"), ("hour", "h"), ("hours", "h"), ("hr", "h"), ("hrs", "h"),
                        ("tag", "d"), ("tage", "d"), ("tagen", "d"), ("tagn", "d"), ("day", "d"), ("days", "d")):
        klein[wort] = kanon
    for t in ("°c", "k", "m"):        # "mm/min" ... ueber _PRAEFIXBAR
        for z in ("min", "s", "h"):
            klein[t + "/" + z] = t + "/" + z
    for vor in ("", "k"):
        for d, kanon in (("cm³", "cm³"), ("ccm", "cm³"), ("ml", "cm³"), ("dm³", "dm³"), ("m³", "m³"), ("m²", "m²"),
                         ("mol", "mol")):
            klein[vor + "g/" + d] = vor + "g/" + kanon
        for d in ("kg", "g", "m²", "m"):
            klein[vor + "j/" + d] = vor + "j/" + d
        for g in ("", "k"):
            klein[vor + "j/" + g + "gk"] = vor + "j/(" + g + "g·k)"
            klein[vor + "j/" + g + "g/k"] = vor + "j/(" + g + "g·k)"
    for vor in ("", "k", "g"):
        for om in ("ω", "ohm"):
            klein[vor + om] = vor + "ω"
            if not vor:
                klein[om + "m"] = "ω·m"
                klein[om + "cm"] = "ω·cm"
    return genau, klein


_MASS_GENAU, _MASS_KLEIN = _mass_tabellen()
_PRAEFIXBAR = {"pa": "Pa", "pas": "Pa·s", "m": "m", "m²": "m²", "m³": "m³", "m/min": "m/min", "m/s": "m/s",
               "m/h": "m/h", "s": "s", "g": "g", "bar": "bar", "n": "N", "j": "J", "w": "W", "wh": "Wh", "v": "V",
               "hz": "Hz", "ω": "Ω", "ohm": "Ω"}
_EINHEIT_NACH = re.compile(r"(\d+(?:[  ]\d{3}(?!\d))*(?:[.,]\d+)*)(?:\s{0,2}|[-‐‑])((?:%s)%s)"
                           r"(?![A-Za-zÄÖÜäöü²³])" % (_MASS_ALT, _MASS_SCHWANZ), re.I)
# Eine Masseinheit als eigenes Wort auf der Zeile ("Glasfasergehalt [Gew.-%]", "| MPa |", "in °C") - wo sie stehen
#   darf, prueft _freie_einheiten.
_EINHEIT_FREI = re.compile(r"(?:^|(?<=[\s(\[|;:,]))((?:%s)%s)(?=$|[\s)\]|;:,.])" % (_MASS_ALT, _MASS_SCHWANZ),
                           re.I)
_TOLERANZ_NACH = re.compile(r"(\d+(?:[.,]\d+)*)\s?\(\s?±\s?(\d+(?:[.,]\d+)*)\s?\)\s{0,2}((?:%s)%s)"
                            r"(?![A-Za-zÄÖÜäöü²³])" % (_MASS_ALT, _MASS_SCHWANZ), re.I)
# Anteile, die eine Aussage mit "%" (oder "ppm") auf der Seite nehmen darf.
_ANTEILE = {"gew.-%", "vol.-%", "mol-%", "at.-%"}
_PPM_ANTEILE = {"ppm(w)", "ppm(v)"}


def masseinheit(roh, woertlich=True):
    k = _MASS_TRENNER.sub("", (roh or "").replace("Ω", "Ω").replace("μ", "µ"))
    if not k:
        return None
    if k in _MASS_GENAU:
        return _MASS_GENAU[k]
    # I1: "m"/"M" vor einer Grundeinheit - die Schreibung des Vorsatzes entscheidet; alles gross ist mehrdeutig
    basis = _PRAEFIXBAR.get(k[1:].lower()) if len(k) > 1 and k[0] in "mM" else None
    if basis:
        if (k[0] == "M" and k[1:].isupper() and k[1:] != basis) or (basis in ("s", "m", "g") and k[1:] != basis):
            return "?" + k if woertlich else None
        return k[0] + basis
    if len(k) >= 2 and k[-1] in "SMG" and k[-2] in "µnkcd":
        return "?" + k if woertlich else None          # µS (Leitwert) ist nicht µs
    e = _MASS_KLEIN.get(k.lower())
    if e or not woertlich or len(k) < 2:
        return e
    return "?" + k


def _einheit_passt(soll, ist):
    """Zahlentreue: gleiche kanonische Einheit; eine Aussage mit "%" nimmt dazu einen Anteil (Gew.-% ...) der Seite."""
    return soll == ist or (soll == "%" and ist in _ANTEILE) or (soll == "ppm" and ist in _PPM_ANTEILE)
# Inhaltswoerter (R11): ab vier Buchstaben, Umlaute flach, ohne Funktionswoerter.
_FUELLWOERTER = {
    "eine", "einer", "eines", "einem", "einen", "sind", "wird", "werden", "wurde", "wurden", "dass", "auch", "oder",
    "nicht", "sich", "noch", "beim", "nach", "durch", "sowie", "diese", "dieser", "dieses", "diesem", "haben", "kann",
    "koennen", "ueber", "unter", "zwischen", "betraegt", "liegt", "steht", "gibt", "zeigt", "fuer", "aber", "bzw",
    "dort", "hier", "sein", "seine", "ihre", "ihren", "laut", "beide", "beiden", "jede", "jeder", "jedes", "alle",
    "mehr", "sehr", "seite", "dokument", "datenblatt", "bericht", "angebot", "with", "from", "this", "that", "which",
    "have", "been", "were", "also", "into", "than", "they", "their", "will", "shall", "under", "over"}


def _flach_wort(w):
    w = w.lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        w = w.replace(a, b)
    return w


def inhaltswoerter(text):
    return {w for w in (_flach_wort(x) for x in _WORTTEIL.findall(text or "")) if w not in _FUELLWOERTER}


def _zahlwert(mantisse, hoch):
    m = float(mantisse.replace(",", "."))
    v = m * (10 ** int(str(hoch).replace("−", "-")))
    return ("%d" % round(v)) if abs(v - round(v)) < 1e-9 and abs(v) >= 1 else ("%g" % v)


_SCHREIBWEISEN = (
    (re.compile(r"(?<=\d)(\s?)hrs?\b"), r"\1h"),
    (re.compile(r"(?<=\d)(\s?)(?:Minuten|Min\.)(?![A-Za-zÄÖÜäöü])"), r"\1min"),
    (re.compile(r"°\s+([CF])\b"), r"°\1"),
    (re.compile(r"(?<![\w/])s\s?(?:⁻¹|\^\s?[-−]1|[-−]\s?1|[-−]¹)(?![\d\w])"), "/s"),
    (re.compile(r"(?<![\w/.,])1\s?/\s?s(?![\w])"), "/s"),
    (re.compile("−"), "-"),
    (re.compile(r"(?:^|(?<=[\s(=:;/\[|]))(?<!\d\s)[–‐‑‒](?=\d)"), "-"),
)


def schreibweise(text):
    for rx, neu in _SCHREIBWEISEN:
        text = rx.sub(neu, text)
    return text


_MONAT = {"januar": 1, "jänner": 1, "jaenner": 1, "january": 1, "jan": 1, "februar": 2, "february": 2, "feb": 2,
          "märz": 3, "maerz": 3, "march": 3, "mär": 3, "maer": 3, "mrz": 3, "mar": 3, "april": 4, "apr": 4,
          "mai": 5, "may": 5, "juni": 6, "june": 6, "jun": 6, "juli": 7, "july": 7, "jul": 7, "august": 8, "aug": 8,
          "september": 9, "sept": 9, "sep": 9, "oktober": 10, "october": 10, "okt": 10, "oct": 10, "november": 11,
          "nov": 11, "dezember": 12, "december": 12, "dez": 12, "dec": 12}
_MONAT_ALT = "|".join(sorted(_MONAT, key=len, reverse=True))
_DATUM_WORT = re.compile(
    r"(?<![\w.,])(?:(\d{1,2})(?:st|nd|rd|th)?(?:\.\s?|\s)(%(m)s)(?![a-zäöüß])\.?,?\s(\d{4})"
    r"|(%(m)s)(?![a-zäöüß])\.?\s(\d{1,2})(?:st|nd|rd|th)?,?\s(\d{4}))(?![\d]|[.,]\d)" % {"m": _MONAT_ALT}, re.I)
_DATUM_ZIFFERN = re.compile(r"(?<![\d.,])(?:(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})|(\d{2})\.(\d{2})\.(\d{2}))"
                            r"(?![\d]|[.,]\d)")
# Ein Datum in der einen Form (nach normalisiert).
_DATUM_FORM = re.compile(r"(?<![\d.,])\d{2}\.\d{2}\.\d{4}(?![\d]|[.,]\d)")


def _datum(tag, monat, jahr):
    tag, monat, jahr = int(tag), int(monat), int(jahr)
    if jahr < 100:
        jahr += 2000 if jahr < 70 else 1900
    return "%02d.%02d.%04d" % (tag, monat, jahr) if 1 <= tag <= 31 and 1 <= monat <= 12 else None


def daten(text):
    def _wort(m):
        if m.group(1):
            d = _datum(m.group(1), _MONAT[m.group(2).lower()], m.group(3))
        else:
            d = _datum(m.group(5), _MONAT[m.group(4).lower()], m.group(6))
        return d or m.group(0)

    def _ziffern(m):
        d = _datum(m.group(1), m.group(2), m.group(3)) if m.group(1) else _datum(m.group(4), m.group(5), m.group(6))
        return d or m.group(0)
    return _DATUM_ZIFFERN.sub(_ziffern, _DATUM_WORT.sub(_wort, text or ""))


def normalisiert(text, mit_daten=True, polster=" "):
    text = schreibweise(_EINHEIT_HOCH.sub(lambda m: m.group(1) + {"2": "²", "3": "³"}[m.group(2)],
                                          daten(text) if mit_daten else (text or "")))

    def _mit(m):
        hoch = m.group(2) or (m.group(3) or "").translate(_HOCH)
        try:
            return polster + _zahlwert(m.group(1), hoch) + polster
        except (ValueError, OverflowError):
            return m.group(0)

    def _verloren(m):
        return polster + _zahlwert(m.group(1), m.group(2)) + polster

    def _ohne(m):
        hoch = m.group(1) or (m.group(2) or "").translate(_HOCH)
        try:
            return polster + _zahlwert("1", hoch) + polster
        except (ValueError, OverflowError):
            return m.group(0)
    text = _EXPONENT_MIT.sub(_mit, text)
    text = _EXPONENT_VERLOREN.sub(_verloren, text)
    return _EXPONENT_OHNE.sub(_ohne, text)


def _bindetext(text, mit_daten=True):
    t = normalisiert(text, mit_daten, polster="\ue000")
    return re.sub(r"(?<=\s)\ue000+|\ue000+(?=\s)|^\ue000+|\ue000+$", "", t, flags=re.M).replace("\ue000", " ")


def _flach(text):
    return re.sub(r"\s+", "", text or "").upper()


def _normen(text):
    """[(Organisation, Nummer, (Teile), Zusatz)] der Normbezeichnungen."""
    return [(m.group(1).upper(), (m.group(2) or "").upper() + m.group(3),
             tuple(x for x in (m.group(4) or "").split("-") if x), (m.group(5) or "").upper())
            for m in _NORM.finditer(text or "")]


def _norm_passt(soll, ist):
    """R13: gleiche Organisation und Nummer; die Teile der Aussage sind ein Anfang der Teile auf der Seite ("ISO 527"
    nimmt "ISO 527-2", "ISO 527-1" nicht "ISO 527-2"); ein Zusatz muss gleich sein, wenn die Aussage einen nennt."""
    return (soll[0] == ist[0] and soll[1] == ist[1] and ist[2][:len(soll[2])] == soll[2]
            and (not soll[3] or soll[3] == ist[3]))


def kennungen(satz):
    """Die Kennungen einer Aussage: ("norm", (Org, Nr, Teile, Zusatz)), ("code", "GF30"), ("adresse", "www.x.de").
    Seitenangaben zaehlen nicht."""
    s = _SEITENBEZUG.sub(" ", satz or "")
    aus, spannen = [], []
    for m in _ADRESSE.finditer(s):
        aus.append(("adresse", re.sub(r"^https?://", "", m.group(0).lower())))
        spannen.append(m.span())
    for m in _NORM.finditer(s):
        if any(a <= m.start() < b for a, b in spannen):
            continue
        aus.append(("norm", _normen(m.group(0))[0]))
        spannen.append(m.span())
    for m in _ORG.finditer(s):
        if not any(a <= m.start() < b for a, b in spannen):
            aus.append(("org", m.group(1).upper()))
            spannen.append(m.span())
    for m in _CODE.finditer(s):
        c = m.group(0)
        if any(a <= m.start() < b for a, b in spannen) or _EINHEIT_MIT_ZIFFER.match(c):
            continue
        if any(not t.isupper() for t in _WORTTEIL.findall(c)):
            continue            # "3-fach", "Prueffrequenz1": ein Wort mit Ziffer, kein Code
        aus.append(("code", _flach(c)))
    return list(dict.fromkeys(aus))


_CODEGLIED = r"[A-Za-z]{1,6}\s?-?\s?\d{1,4}"
_CODEKETTE = re.compile(r"(?<![\w/\-])%(g)s(?:(?:\s*[/\-]\s*)?%(g)s)*(?:(?:\s*[/\-]\s*)?[A-Za-z]{1,3})?(?![\w])"
                        % {"g": _CODEGLIED})


_GESPREIZT = re.compile(r"\s[/\-]|[/\-]\s")       # Leerzeichen an "/" oder "-": keine enge Kette


def _code_teile(code):
    """Die Glieder eines Codes ohne Leerzeichen, "/" und "-": "PA 6 / GF 30" -> ["PA6", "GF30"]; ein Kuerzel am Ende
    bleibt ein Glied ("PA66-GF30-FR" -> ["PA66", "GF30", "FR"])."""
    return re.findall(r"[A-ZÄÖÜ]+\d+(?![\d])|\d+[A-ZÄÖÜ]+|[A-ZÄÖÜ]+$",
                      re.sub(r"[\s/\-]+", "", code or "").upper())


def _kennung_in(kennung, text):
    art, k = kennung
    if art == "adresse":
        for m in _ADRESSE.finditer(text or ""):
            if re.sub(r"^https?://", "", m.group(0).lower()) == k:
                return True
        return False
    if art == "norm":
        return any(_norm_passt(k, n) for n in _normen(text))
    if art == "org":
        return any(n[0] == k for n in _normen(text)) or bool(re.search(r"\b%s\b" % k, text or ""))
    teile_k = _code_teile(k)
    for zeile in (text or "").split("\n"):
        ketten = [(m.span(), _code_teile(m.group(0)), not _GESPREIZT.search(m.group(0)))
                  for m in _CODEKETTE.finditer(zeile)]
        if teile_k and any(t == teile_k for _sp, t, _eng in ketten):
            return True
        # Code als ganzes Wort der Zeile - auch mit Leerzeichen geschrieben ("PA 66" = "PA66"); aber nicht als Stueck
        #   einer laengeren ENGEN Kette ("PA66-GF35", "PA66/GF35", "PA 66-GF 35"). Abschlussrunde (F1): eine Kette mit
        #   Leerzeichen um "/" oder "-" ("PA66 / UL94 V-0", "PA66 - die", "M12 - M16") zaehlt nur fuer die Gleichheit
        #   oben ("PA6-GF30" = "PA 6 / GF 30"); daneben bleibt der Code ein Wort der Zeile (wie BASE).
        woerter = [(w.span(), w.group(0).upper())
                   for w in re.finditer(r"[A-Za-zÄÖÜäöüß0-9]+(?:[-/][A-Za-z0-9]+)*", zeile)]
        kandidaten = [sp for sp, w in woerter if w == k]
        kandidaten += [(a[0][0], b[0][1]) for a, b in zip(woerter, woerter[1:]) if a[1] + b[1] == k]
        for a, b in kandidaten:
            if not any(eng and ka <= a and b <= kb and (kb - ka) > (b - a) and t != teile_k
                       for (ka, kb), t, eng in ketten):
                return True
    return False


def _vorzeichen(text, zahlen):
    """(ohne Minus, mit Minus): Zahlenmengen getrennt nach Vorzeichen (R12: -1 ist nicht 1, -30 °C nicht 30 °C)."""
    neg, rest = set(), text
    for m in _NEGATIV.finditer(text):
        neg |= zahlen(m.group(1))
    rest = _NEGATIV.sub(" ", text)
    return zahlen(rest), neg


def _ketten(text, zahlen):
    aus = set()
    for m in _KETTE.finditer(text):
        teile = re.split(r"\s*[x×X*]\s*", m.group(0))
        aus.add(tuple(next(iter(zahlen(t)), t) for t in teile))
    return aus


def _einheiten(text, zahlen, kopf=None):
    """{Zahl: {Einheit}} - die Masseinheiten einer Zahl, kanonisch (masseinheit), nach der Bindungsregel R1-R5 (unten).
    kopf: Kopfzeilen (ohne Zahl) zusaetzlich zu denen in text - nur sie geben eine Spalteneinheit (R2)."""
    koepfe = [z for z in (text or "").split("\n") if _kopfzeile(z)] + [k for k in (kopf or []) if _kopfzeile(k)]
    aus = {}
    for zeile in (text or "").split("\n"):
        if _kopfzeile(zeile):
            continue
        for z, einh in _zeileneinheiten(zeile, zahlen, koepfe).items():
            aus.setdefault(z, set()).update(einh)
    return aus


_ZAHL_FREI = re.compile(r"(?<![\w.,#])\d+(?:[ \u00a0]\d{3}(?!\d))*(?:[.,]\d+)*")
# (ein Vorzeichen vor der naechsten Zahl gehoert zur Zahl: "[MPa]: -35", "-30 bis -10 °C")
_KETTENGLIED = re.compile(r"\s*(?:,|/|x|×|\*|[-–—−‐‑‒]|\.\.|…|und|and|bis|to|bzw\.?|oder)\s*[-−+]?", re.I)
_ZELLGRENZE = re.compile(r"\s*\|\s*|\s*\t\s*|\s{2,}")
# Was in einer reinen Zahlenzelle neben Zahlen und angehaengten Einheiten stehen darf.
_ZAHLENZELLE_REST = re.compile(r"(?:[\s,;/xX×*().…+±~≈<>≤≥=—%s]|(?<![A-Za-zÄÖÜäöüß])(?:bis|to|und|and|bzw|oder|ca)"
                               r"(?![A-Za-zÄÖÜäöüß]))*" % re.escape(_STRICHE), re.I)
_EINHEIT_GANZ = re.compile(r"(?:%s)%s" % (_MASS_ALT, _MASS_SCHWANZ), re.I)
_TRENNER_VOR = re.compile(r"\.?[\s:\])]*[-−–+]?")       # R4: "[MPa]: 2300", "(s): 15", "MPa -35"
_TRENNER_NACH = re.compile(r"[\s\[(]*")                  # "2300 [MPa]": die Einheit gehoert der Zahl davor
_ZELLENDE = re.compile(r"\.?\s*[\])]?\s*:?\s*")             # hinter der Einheit am Ende einer Beschriftung
_NICHT_DAVOR = {"min", "std", "sec", "tag", "tage", "tagen", "euro", "mw"}       # MW = Mittelwert
_EINHEITSSPALTE = {"einheit", "einheiten", "einh", "unit", "units", "dimension"}
_NICHT_FREI = ("um", "ug", "us", "n")                    # nur direkt hinter einer Zahl eine Einheit (R1)


def _zellspannen(zeile):
    """[(Anfang, Ende)] der Zellen einer Zeile, ohne Rand-Leerraum; leere Randzellen ("| a | b |") fallen weg, leere
    Zellen dazwischen bleiben (sie zaehlen fuer die Spalte)."""
    aus, a = [], 0
    for m in _ZELLGRENZE.finditer(zeile):
        aus.append((a, m.start()))
        a = m.end()
    aus.append((a, len(zeile)))
    aus = [(x + len(zeile[x:y]) - len(zeile[x:y].lstrip()), y - len(zeile[x:y]) + len(zeile[x:y].rstrip()))
           for x, y in aus]
    aus = [(x, max(x, y)) for x, y in aus]
    while aus and aus[0][0] >= aus[0][1]:
        aus.pop(0)
    while aus and aus[-1][0] >= aus[-1][1]:
        aus.pop()
    return aus


def _einheitenzelle(text, spalte=False):
    """(kanonische Einheit, Schluessel, geklammert) wenn die Zelle nur eine Einheit ist ("MPa", "[Gew.-%]", "Std.") -
    sonst None. Ein Buchstabe ("s", "h") nur in Klammern oder in der Spalte "Einheit" (sonst Formelzeichen, I5)."""
    t = text.strip()
    klammer = t[:1] in ("[", "(") and t[-1:] in ("]", ")")
    if klammer:
        t = t[1:-1].strip()
    for roh in (t, t.rstrip(".:,;")):
        if roh and _EINHEIT_GANZ.fullmatch(roh) and roh not in _NICHT_FREI:
            e = masseinheit(roh)
            if not e:
                return None
            schluessel = _MASS_TRENNER.sub("", roh)
            if len(schluessel) == 1 and e in _EIN_BUCHSTABE and not (klammer or spalte):
                return None
            return e, schluessel.lower(), klammer
    return None


def _kopfspalten(koepfe, anzahl):
    """({Spalte: {Einheit}}, {Spalten "Einheit"}) aus den Kopfzeilen mit genau anzahl Zellen (R2)."""
    einh, spalten = {}, set()
    for k in koepfe:
        zellen = _zellspannen(k)
        if len(zellen) != anzahl:
            continue
        for j, (a, b) in enumerate(zellen):
            if k[a:b].strip().rstrip(".:").lower() in _EINHEITSSPALTE:
                spalten.add(j)
            e = _freie_einheiten(k[a:b])
            if e:
                einh.setdefault(j, set()).update(e)
    return einh, spalten


def _zeileneinheiten(zeile, zahlen, koepfe):
    """{Zahl: {Einheit}} einer Zeile nach R1-R5 (siehe oben)."""
    maske = _NORM.sub(lambda m: "#" * len(m.group(0)), zeile)
    zellen = _zellspannen(zeile)

    def _zelle(p):
        return next((j for j, (a, b) in enumerate(zellen) if a <= p < b), None)
    # R1: angehaengte Einheiten (der Treffer liegt ganz in einer Zelle)
    r1, gebunden = [], []
    for rx, g in ((_EINHEIT_NACH, 2), (_TOLERANZ_NACH, 3)):
        for m in rx.finditer(zeile):
            e = masseinheit(m.group(g))
            if not e or _zelle(m.start()) is None or _zelle(m.start()) != _zelle(m.end(g) - 1):
                continue
            gebunden.append(m.span(g))
            r1.append((m.start(), m.start(g), e, zahlen(m.group(1)) | (zahlen(m.group(2)) if g == 3 else set())))
    frei = [(m.span(1), masseinheit(m.group(1))) for m in _EINHEIT_FREI.finditer(zeile)]
    frei = [(sp, e) for sp, e in frei if e and not any(a <= sp[0] < b for a, b in gebunden)]
    # Zahlen - ohne die Ziffern in einer Einheit ("g/10 min")
    in_einheit = gebunden + [sp for sp, _e in frei]
    nums = [m.span() for m in _ZAHL_FREI.finditer(maske)
            if not any(a <= m.start() < b for a, b in in_einheit)]
    einheit = [set() for _n in nums]
    for a0, a1, e, _zs in r1:
        for i, (a, b) in enumerate(nums):
            if a >= a0 and b <= a1:
                einheit[i].add(e)
    zelle_n = [_zelle(a) for a, _b in nums]
    je_zelle = [[i for i, c in enumerate(zelle_n) if c == j] for j in range(len(zellen))]
    rein = []
    for j, (a, b) in enumerate(zellen):
        t = list(maske[a:b])
        for x, y in [nums[i] for i in je_zelle[j]] + [(p, q) for p, q in gebunden if a <= p < b]:
            t[x - a:y - a] = " " * (y - x)
        rest = "".join(t)
        rein.append(bool(je_zelle[j]) and "#" not in rest and bool(_ZAHLENZELLE_REST.fullmatch(rest)))
    kopf_e, e_spalten = _kopfspalten(koepfe, len(zellen))

    def _frei(j, kopf_ok=True):
        # eine reine Zahlenzelle ohne angehaengte Einheit (R1); kopf_ok=False: auch ohne Kopfeinheit
        return 0 <= j < len(zellen) and rein[j] and not any(einheit[i] for i in je_zelle[j]) \
            and (kopf_ok or not kopf_e.get(j))
    anspruch = {}
    for j, (a, b) in enumerate(zellen):
        ez = None if je_zelle[j] else _einheitenzelle(zeile[a:b], spalte=j in e_spalten)
        if ez:
            e, schluessel, klammer = ez
            if j > 0 and rein[j - 1]:
                k = j - 1
                while _frei(k, kopf_ok=(k == j - 1)):
                    anspruch.setdefault(k, set()).add(e)
                    if kopf_e.get(k):
                        break
                    k -= 1
            elif _frei(j + 1) and not e.startswith("?") \
                    and (klammer or j in e_spalten or schluessel not in _NICHT_DAVOR):
                anspruch.setdefault(j + 1, set()).add(e)
            continue
        # Beschriftung, die mit einer Einheit in Klammern oder hinter "in" endet: wie eine Einheitenzelle nach rechts
        if rein[j] or not _frei(j + 1):
            continue
        for (x, y), e in frei:
            if not (a <= x and y <= b) or e.startswith("?") or zeile[x:y] in _NICHT_FREI \
                    or not _ZELLENDE.fullmatch(zeile[y:b]):
                continue
            vor = zeile[a:x]
            klammer = vor.rstrip()[-1:] in ("[", "(") and bool(re.search(r"[\])]", zeile[y:b]))
            davor = [i for i in je_zelle[j] if nums[i][1] <= x]
            if (davor and _TRENNER_NACH.fullmatch(zeile[nums[davor[-1]][1]:x])) \
                    or not (klammer or _EINHEIT_DAVOR.search(vor)) \
                    or (not klammer and _MASS_TRENNER.sub("", zeile[x:y]).lower() in _NICHT_DAVOR):
                continue
            anspruch.setdefault(j + 1, set()).add(e)
    fest = [False] * len(zellen)
    nur_r1 = [False] * len(zellen)
    for j in range(len(zellen)):
        if not rein[j]:
            continue
        eigen = set().union(*[einheit[i] for i in je_zelle[j]]) if je_zelle[j] else set()
        if j in anspruch and not eigen:
            eigen = anspruch[j] if len(anspruch[j]) == 1 else {None}
        kopf = kopf_e.get(j, set())
        if kopf:
            fest[j] = True
            if not eigen:
                ergebnis = kopf if len(kopf) == 1 else set()
            elif eigen == kopf and len(eigen) > 1:
                nur_r1[j] = True        # jede Zahl behaelt ihre eigene Einheit (R1) - unten nicht ueberschrieben
                continue
            else:
                ergebnis = eigen if eigen == kopf else set()
        else:
            ergebnis = eigen - {None}
            if j in anspruch:
                fest[j] = True          # durch R3 entschieden (auch "keine" bei zwei Einheitenzellen)
        if fest[j]:
            for i in je_zelle[j]:
                einheit[i] = set(ergebnis)
    # R4: Einheit vor der Zahl in derselben Zelle (und "2300 [MPa]": die Einheit gehoert der Zahl davor)
    for (x, y), e in frei:
        j = _zelle(x)
        if j is None or zeile[x:y] in _NICHT_FREI or fest[j]:
            continue
        links = [i for i in je_zelle[j] if nums[i][1] <= x]
        if links and _TRENNER_NACH.fullmatch(zeile[nums[links[-1]][1]:x]):
            if not einheit[links[-1]]:
                einheit[links[-1]].add(e)
            continue
        rechts = [i for i in je_zelle[j] if nums[i][0] >= y]
        if not rechts or einheit[rechts[0]] or e.startswith("?") \
                or not _TRENNER_VOR.fullmatch(zeile[y:nums[rechts[0]][0]]):
            continue
        vor, n = zeile[zellen[j][0]:x], zeile[y:nums[rechts[0]][0]].lstrip()
        klammer = vor.rstrip()[-1:] in ("[", "(") and n.lstrip(".").lstrip()[:1] in ("]", ")")     # "[Std.]: 35"
        schluessel = _MASS_TRENNER.sub("", zeile[x:y])
        if len(schluessel) == 1 and e in _EIN_BUCHSTABE and not (klammer or _EINHEIT_DAVOR.search(vor)):
            continue
        if not klammer and schluessel.lower() in _NICHT_DAVOR:
            continue
        einheit[rechts[0]].add(e)
    # Ketten in derselben Zelle: erst nach links (die Einheit dahinter), dann nach rechts (die Einheit davor)
    glied = [zelle_n[i] is not None and zelle_n[i] == zelle_n[i + 1]
             and (not fest[zelle_n[i]] or nur_r1[zelle_n[i]])
             and bool(_KETTENGLIED.fullmatch(zeile[nums[i][1]:nums[i + 1][0]])) for i in range(len(nums) - 1)]
    for i in range(len(nums) - 2, -1, -1):
        if glied[i] and not einheit[i] and einheit[i + 1]:
            einheit[i] = set(einheit[i + 1])
    for i in range(1, len(nums)):
        if glied[i - 1] and not einheit[i] and einheit[i - 1]:
            einheit[i] = set(einheit[i - 1])
    aus = {}
    # R1 gilt auch fuer eine Zahl, die keine freie Zahl ist ("2,5e3 MPa": die 3) - nicht in einer Zelle mit Kopfeinheit
    #   (ausser nur_r1: dort gilt R1 je Zahl)
    for a0, _a1, e, zs in r1:
        if not fest[_zelle(a0)] or nur_r1[_zelle(a0)]:
            for z in zs:
                aus.setdefault(z, set()).add(e)
    for i, (a, b) in enumerate(nums):
        if einheit[i]:
            for z in zahlen(zeile[a:b]):
                aus.setdefault(z, set()).update(einheit[i])
    return aus


def _behauptete_einheiten(s, zahlen):
    aus = _einheiten(s, zahlen)
    for rx, g in ((_EINHEIT_NACH, 2), (_TOLERANZ_NACH, 3)):
        for m in rx.finditer(s or ""):
            e = masseinheit(m.group(g))
            if e:
                for z in zahlen(m.group(1)) | (zahlen(m.group(2)) if g == 3 else set()):
                    aus.setdefault(z, set()).add(e)
    return aus


_EINHEIT_DAVOR = re.compile(r"(?:\b(?:in|In|Einheit(?:en)?|unit|units|Unit|Units)\s*:?|\s/)\s*$")
_EIN_BUCHSTABE = {"k", "t", "g", "m", "s", "d", "v", "w", "j", "n", "h"}
_WAEHRUNG = {"€", "$", "chf"}      # steht auch vor der Zahl ("€ 5")


def _freie_einheiten(text):
    aus = set()
    for zeile in (text or "").split("\n"):
        for m in _EINHEIT_FREI.finditer(zeile):
            roh = m.group(1)
            e = masseinheit(roh)
            if not e or roh in ("um", "ug", "us", "n"):
                continue
            vor, nach = zeile[:m.start(1)], zeile[m.end(1):]
            v, n = vor.rstrip(" \t\u00a0\u202f\u2009"), nach.lstrip(" \t\u00a0\u202f\u2009")
            ein = e in _EIN_BUCHSTABE and len(_MASS_TRENNER.sub("", roh)) == 1
            if ein and n[:1] in ("=", "±", ":"):
                continue
            zu = n[1:].lstrip() if n[:1] == "." and not ein else n      # "[Std.]", "(Min.)"
            stelle = (re.search(r"\d$", v) or (v[-1:] in ("[", "(") and zu[:1] in ("]", ")"))
                      or _EINHEIT_DAVOR.search(vor) or (e in _WAEHRUNG and re.match(r"\d", n)))
            if not stelle and not ein:
                # eigene Zelle - oder (Spalte "Einheit" vor "Wert", kompakt zusammengezogen) direkt vor der Zahl
                stelle = (((not v or v.endswith("|") or re.search(r"\S\s{2,}$", vor))
                           and (not n or n.startswith("|") or re.match(r"\s{2,}\S", nach)))
                          or re.match(r"\d", n))
            if stelle:
                aus.add(e)
    return aus


_SEKUNDE_HOCH = re.compile(r"(?<=\d)s(?:⁻¹|\^\s?[-−]1|[-−]\s?1|[-−]¹)(?![\d\w])")
_GRAD_ERSATZ = re.compile(r"[º˚](?=\s?[CF](?![A-Za-z]))")
_HOCH_ERSATZ = re.compile(r"(?<=[A-Za-zµμ])\^\s?([23])(?![\d.,])")
_STRICH_ZIFFERN = re.compile(r"(?<=\d)[‐‑‒–−](?=\d)|(?<=\d\s)[‐‑‒](?=\s\d)")
_STRICH_LUECKE = re.compile(r"(?<=\d\s)[‐‑‒](?=\d)|(?<=\d)[‐‑‒](?=\s\d)")
_STRICH_WORT = re.compile(r"(?<=[^\W_])[‐‑‒](?=[^\W_])")


_NEG_HOCH = re.compile(r"(?<![A-Za-zµμΩΩ°])([A-Za-zµμΩΩ°][A-Za-zµμΩΩ°²³]*)(\s?[·⋅*]?\s?)([A-Za-zµμΩΩ]{1,3})"
                       r"(?:⁻\s?([¹²³])|\^\s?[-−]\s?([123])|[-−]([123]))(?![\d\w])")


def _negative_hochzahl(text):
    def _neu(m):
        x, y = m.group(1), m.group(3)
        n = (m.group(4) or m.group(5) or m.group(6) or "1").translate(str.maketrans("¹²³", "123"))
        if not masseinheit(x, woertlich=False) or not masseinheit(y, woertlich=False):
            return m.group(0)
        return "%s/%s%s" % (x, y, {"1": "", "2": "²", "3": "³"}[n])
    for _i in range(3):
        neu = _NEG_HOCH.sub(_neu, text)
        if neu == text:
            break
        text = neu
    return text


def striche(text):
    """Zahlentreue: typografische Striche in Zahlen, Normen und Codes als "-", Grad, Prozent, Hochzahl einer Einheit
    in der einen Form (siehe oben)."""
    text = _SEKUNDE_HOCH.sub("/s", _GRAD_ERSATZ.sub("°", (text or "").replace("％", "%")))
    text = _HOCH_ERSATZ.sub(lambda m: {"2": "²", "3": "³"}[m.group(1)], text)
    return _negative_hochzahl(_STRICH_WORT.sub("-", _STRICH_LUECKE.sub("-", _STRICH_ZIFFERN.sub("-", text))))


def _einheit_codes(satz):
    """Zahlentreue: die "Codes" der Aussage, die nur eine Zahl mit Masseinheit sind ("10min" in "35 g/10min", "10K")
    oder durch normalisiert zur Einheit werden ("s-1" -> "/s") - die Waechter pruefen sie als Zahl und Einheit, nicht
    als Werkstoffcode. Ein Code, der auch ohne die Zahlen mit Einheit dasteht ("3D", "GF30"), bleibt ein Code."""
    n = normalisiert(satz or "")
    t = list(n)
    for m in _EINHEIT_NACH.finditer(n):
        # nur eine Zahl fuer sich: "XY35 mm" bleibt der Code XY35 (die 35 haengt am Code)
        if masseinheit(m.group(2)) and not re.match(r"[\w.,]", n[m.start() - 1:m.start()]):
            t[m.start():m.end()] = " " * (m.end() - m.start())
    mit = set(kennungen(n))
    aus = mit - set(kennungen("".join(t)))
    for x in kennungen(satz):
        if x[0] == "code" and x not in mit and masseinheit(normalisiert(x[1].lower()).strip(), woertlich=False):
            aus.add(x)
    return {x for x in aus if x[0] == "code"}


_ZT = r"[-−+]?\d+(?:[ \u00a0]\d{3}(?!\d))*(?:[.,]\d+)?"
_EINHEIT_ALT = "|".join(re.escape(e) for e, _k in sorted(_EINHEITEN, key=lambda x: -len(x[0])))
_BEREICH_TRENNER = r"(?:[–—]|\.\.|…|-(?=\s*[-−+]?\d)|\s(?:bis|to)\s)"
# Zahlentreue: im Bereich der Waechter auch die Masseinheiten hinter der ersten Zahl ("20 Gew.-% - 30 Gew.-%").
_BEREICH = re.compile(r"(?<![\w.,])(?:zwischen\s+(%(z)s)(?:\s?(?:%(e)s))?\s+und\s+(%(z)s)"
                      r"|(%(z)s)(?:\s?(?:%(e)s))?\s*%(t)s\s*(%(z)s))(?![\d.,]\d)"
                      % {"z": _ZT, "e": _MASS_ALT, "t": _BEREICH_TRENNER}, re.I)


def _vz(t, zahlen):
    """Zahl mit Vorzeichen in der Form der Waechter: "-30", "120" ("+120" = "120")."""
    t = t.strip()
    neg = t[:1] in "-−"
    w = next(iter(zahlen(t.lstrip("-−+"))), t.lstrip("-−+"))
    return ("-" if neg else "") + w


def _bereiche(text, zahlen):
    aus = set()
    for m in _BEREICH.finditer(_NORM.sub(" ", text)):
        a, b = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        aus.add((_vz(a, zahlen), _vz(b, zahlen)))
    return aus


def traegt_wert(satz, zahlen):
    return bool(zahlen(normalisiert(_SEITENBEZUG.sub(" ", satz or "")))
                or any(x[0] != "org" for x in kennungen(satz)))


def _kanon(zahlen):
    if getattr(zahlen, "_kanon", False):
        return zahlen

    def _z(text):
        aus = set()
        for x in zahlen(text):
            if x.count(".") == 1 and not x.endswith("."):
                x = x.rstrip("0").rstrip(".")
            aus.add(x)
        return aus
    _z._kanon = True
    return _z


_MONATSJAHR = re.compile(r"(?<![\w.,/])(?:(%s)(?![a-zäöüß])\.?\s(\d{4})|(\d{1,2})/(\d{4}))(?![\d]|[.,/]\d)"
                         % _MONAT_ALT, re.I)
_KENNUNG_DAVOR = re.compile(r"(?:\b(?:Nr|No|Nummer)|#)\.?\s*$", re.I)
_VERGLEICH_DAVOR = re.compile(r"(?:<=|>=|≤|≥|<|>|=|≈|±|~|\b(?:bis|ab|über|ueber|unter|max|min|to|ca|etwa|von)\.?)\s*$",
                              re.I)
# Hinter einem Monat-Jahr: Satzzeichen oder ein Funktionswort - alles andere Kurze (Zeichen, Kuerzel bis 3 Buchstaben)
#   gilt als Einheit ("2021 g", "2021 St.", "2021 %").
_NACH_JAHR = re.compile(r"\s?([^\s\w]|[A-Za-zÄÖÜäöüßµ]{1,3}(?![A-Za-zÄÖÜäöüß]))")
_NACH_JAHR_FREI = {".", ",", ";", ":", "!", "?", ")", "\"", "“", "”", "'", "im", "in", "an", "am", "zu", "und", "bei",
                   "der", "die", "das", "den", "dem", "des", "mit", "vom", "auf", "aus", "ist", "war", "als", "wie",
                   "für", "the", "and", "on", "at", "of", "was", "is", "it", "er", "sie", "es", "wir"}


def _monatsjahre(text, ziffern=False):
    """[(Spanne, (Monat, Jahr))] der Monat-Jahr-Angaben (Monat 1-12) - mit Monatsnamen, mit ziffern auch "MM/JJJJ"."""
    aus = []
    for m in _MONATSJAHR.finditer(text or ""):
        if not m.group(1) and not ziffern:
            continue
        mo, j = (_MONAT[m.group(1).lower()], m.group(2)) if m.group(1) else (int(m.group(3)), m.group(4))
        if 1 <= mo <= 12:
            aus.append((m.span(), (mo, int(j))))
    return aus


def _monatsjahre_frei(s):
    """Die Monat-Jahr-Angaben der Aussage s (normalisiert), die allein stehen - [(Spanne, (Monat, Jahr))]. Siehe oben:
    nur diese duerfen ein volles Datum der Zeile fuer sich gelten lassen."""
    gleich = _NORM.sub(lambda m: " " * len(m.group(0)), s)
    fest = [m.span() for rx in (_KETTE, _BEREICH, _DATUM_FORM) for m in rx.finditer(gleich)]

    def _allein(a, b):
        if any(x < b and a < y for x, y in fest):
            return False
        if _KENNUNG_DAVOR.search(gleich[max(0, a - 12):a]) or _VERGLEICH_DAVOR.search(gleich[max(0, a - 8):a]):
            return False
        if _EINHEIT_DANACH.match(gleich, b):
            return False
        n = _NACH_JAHR.match(gleich, b)
        return not n or n.group(1).lower() in _NACH_JAHR_FREI
    return [(sp, x) for sp, x in _monatsjahre(gleich) if _allein(*sp)]


def wache(satz, zitiert, zahlen, kopf=None):
    ok, fehlt = _wache(satz, zitiert, zahlen, kopf=kopf)
    if ok:
        return ok, fehlt
    s = normalisiert(_SEITENBEZUG.sub(" ", satz or ""))
    if _DATUM_FORM.search(s) or _monatsjahre(s):
        return ok, fehlt
    return _wache(satz, zitiert, zahlen, mit_daten=False, kopf=kopf)


def _wache(satz, zitiert, zahlen, mit_daten=True, fx71d=True, kopf=None):
    zahlen = _kanon(zahlen)
    # Zahlentreue: typografische Striche in Zahlen, Normen, Codes wie "-" (striche) - auf Aussage und Zeilen gleich.
    satz = striche(satz)
    zitiert = [striche(z) for z in (zitiert or [])]
    mit_daten = mit_daten and fx71d
    s = normalisiert(_SEITENBEZUG.sub(" ", satz or ""), mit_daten)
    text = normalisiert("\n".join(zitiert or []), mit_daten)
    if not text.strip():
        return False, ["keine Zeile"]
    pos_s, neg_s = _vorzeichen(s, zahlen)
    pos_t, neg_t = _vorzeichen(text, zahlen)
    daten_t = {(int(d[3:5]), int(d[6:])) for d in _DATUM_FORM.findall(text)} if fx71d else set()
    mj_t = {x for _sp, x in _monatsjahre(text, ziffern=True)}
    fehlt = ["%02d/%d" % x for _sp, x in (_monatsjahre(s) if fx71d else []) if x not in mj_t and x not in daten_t]
    rest = list(s)
    gilt = set()
    for (a, b), x in (_monatsjahre_frei(s) if fx71d else []):
        if x in daten_t:
            gilt |= zahlen(s[a:b])
            rest[a:b] = " " * (b - a)
    # nur Zahlen, die in der Aussage AUSSCHLIESSLICH als solche Zeitangabe stehen
    gilt -= zahlen("".join(rest))
    fehlt += sorted(pos_s - pos_t - gilt) + sorted("-" + z for z in neg_s - neg_t)
    fehlt += ["x".join(k) for k in _ketten(s, zahlen) - _ketten(text, zahlen)]
    # Eine Zahl ausserhalb einer Masskette muss auch auf der Zeile ausserhalb stehen: "3 mm" ist nicht "3 × 100 mm".
    fehlt += sorted("%s (nur in Masskette)" % x for x in zahlen(_KETTE.sub(" ", s)) - zahlen(_KETTE.sub(" ", text))
                    if x in pos_t | neg_t)
    fehlt += ["%s bis %s" % b for b in _bereiche(s, zahlen) - _bereiche(text, zahlen)]
    if fx71d:
        fehlt += sorted(set(_DATUM_FORM.findall(s)) - set(_DATUM_FORM.findall(text)))
        ohne_datum_t = zahlen(_DATUM_FORM.sub(" ", text))
        fehlt += sorted("%s (nur in Datum)" % x for x in zahlen(_DATUM_FORM.sub(" ", s)) - ohne_datum_t
                        if x in pos_t | neg_t)
    # Ein Einzelwert muss auch auf der Zeile einzeln stehen: "210 °C" ist nicht "210 to 220 °C".
    frei_t = zahlen(_BEREICH.sub(" ", _NORM.sub(" ", text)))
    fehlt += sorted("%s (nur in Bereich)" % x for x in zahlen(_BEREICH.sub(" ", _NORM.sub(" ", s))) - frei_t
                    if x in pos_t | neg_t)
    e_t = _einheiten(_bindetext("\n".join(zitiert or []), mit_daten), zahlen,
                     kopf=[_bindetext(striche(k), mit_daten) for k in (kopf or [])])
    for z, einh in sorted(_behauptete_einheiten(_bindetext(_SEITENBEZUG.sub(" ", satz or ""), mit_daten),
                                                zahlen).items()):
        if z not in pos_t | neg_t:
            continue
        for e in sorted(einh):
            if not any(_einheit_passt(e, x) for x in e_t.get(z, ())):
                fehlt.append("%s %s" % (z, e))
    nur_einheit = _einheit_codes(satz)
    fehlt += [str(k) for _a, k in (x for x in kennungen(satz)
                                   if x not in nur_einheit and not _kennung_in(x, "\n".join(zitiert or [])))]
    op_t = _vergleiche(text, zahlen)
    for z, arten in sorted(_vergleiche(s, zahlen).items()):
        auf_zeile = op_t.get(z)
        if auf_zeile and "" not in auf_zeile and not (arten - {""}) <= auf_zeile:
            fehlt.append("%s %s" % ("/".join(sorted(arten - {""})), z))
    return not fehlt, fehlt


_VERGLEICH = re.compile(r"(<=|>=|≤|≥|<|>|=|≈)?\s*(?<![\w.,])([-−]?\d+(?:[.,]\d+)*)")
_VERGLEICH_ART = {"<=": "<", "≤": "<", "<": "<", ">=": ">", "≥": ">", ">": ">", "=": "=", "≈": "="}


def _vergleiche(text, zahlen):
    """{Zahl: {Art des Vergleichszeichens davor}} - "<", ">", "=" (auch ≈) oder "" ohne Zeichen."""
    aus = {}
    for m in _VERGLEICH.finditer(_NORM.sub(" ", text or "")):
        for z in zahlen(m.group(2).lstrip("-−")):
            aus.setdefault(z, set()).add(_VERGLEICH_ART.get(m.group(1) or "", ""))
    return aus


def _kopfzeile(text):
    """Eine Kopf-/Gruppenzeile: ohne Zahl ausser in Normbezeichnungen ("Flexural Modulus", "Tensile Creep Modulus |
    ISO 899-1", "Mechanical | Nominal Value (English) | ...")."""
    return not re.search(r"\d", _NORM.sub(" ", text or ""))


def _gruppenkoepfe(zeilen, nr):
    """Die Kopfzeilen der Gruppe von Zeile nr: aufwaerts ueber die Datenzeilen der Gruppe, dann die zusammenhaengenden
    Kopfzeilen darueber (hoechstens drei)."""
    je = {i: k for i, k, _r in zeilen}
    i, aus = nr - 1, []
    while i >= 1 and not _kopfzeile(je.get(i, "")):
        i -= 1
    while i >= 1 and _kopfzeile(je.get(i, "")) and len(aus) < 3:
        aus.append(i)
        i -= 1
    return aus


# Regel (bewusst einfach):
# - Zahlgruppe: Masskette, Bereich ("210–220", "2 bis 4"), Toleranz ("5 ± 1") oder ein Wert. Zahlen in Normen, Codes
#   und Adressen zaehlen nicht.
# - Bedingung statt eigener Wert: eine Zahlgruppe in Klammern ("(23 °C)", "(1 h)", "(ASTM D955, 24 h, 3,2 mm)"), nach
#   "bei/at" hinter einem anderen Wert desselben Satzteils ("80,0 MPa bei 3,5 % Dehnung"), oder mit Bedingungseinheit
#   (°C, °F, h, min, Tage), wenn der Satzteil auch einen Wert mit anderer Einheit hat ("bei -30 °C 9,0 kJ/m²"). Sind
#   alle Werte eines Satzteils Temperaturen/Zeiten ("210–220 °C ... Optimum 215 °C"), sind sie selbst die Werte.
# - Satzteil: in einer Antworttabellenzeile die Zelle, sonst Satz bis ";" oder Satzende.
# - Einheiten: Tabellenzeile - nur eine ZELLE mit zwei und mehr Werten wird geteilt; alle anderen Zellen (Bezeichnung,
#   Bedingung, gemeinsame Norm wie "| ISO 899-1 |") gelten fuer jede Einheit. Satz - ab zwei Werten je Wert ein Stueck
#   bis zum naechsten Wert; was vor dem ersten Wert steht, gilt fuer jede Einheit. Eine Norm/Bedingung in Klammern
#   oder hinter dem Wert gehoert nur ihm (keine Einheit leiht die Norm oder Bedingung einer anderen, E3).
_ZAHL_ROH = r"\d+(?:[ \u00a0]\d{3}(?!\d))*(?:[.,]\d+)*"
_ZAHLGRUPPE = re.compile(
    r"(?<![\w.,#])(?:%(z)s(?:\s*[x×X*]\s*%(z)s)+"
    r"|zwischen\s+[-−+]?%(z)s(?:\s?(?:%(e)s))?\s+und\s+[-−+]?%(z)s"
    r"|[-−+]?%(z)s(?:\s?(?:%(e)s))?\s*%(t)s\s*[-−+]?%(z)s"
    r"|[-−]?%(z)s\s*±\s*%(z)s"
    r"|[-−]?%(z)s)" % {"z": _ZAHL_ROH, "e": _EINHEIT_ALT, "t": _BEREICH_TRENNER}, re.I)
_BEDINGUNG_EINHEIT = {"°c", "°f", "h", "min", "tage"}
_EINHEIT_DANACH = re.compile(r"\s?(%s)(?![A-Za-zÄÖÜäöü²³])" % "|".join(
    re.escape(e) for e, _k in sorted(_EINHEITEN, key=lambda x: -len(x[0]))), re.I)


def _maskiert(text):
    """Normen, Adressen, Codes durch '#' gleicher Laenge ersetzt (ihre Ziffern sind keine Werte)."""
    t = list(text)
    for rx in (_NORM, _ADRESSE, _CODE):
        for m in rx.finditer(text):
            if rx is _CODE and (_EINHEIT_MIT_ZIFFER.match(m.group(0))
                                or any(not w.isupper() for w in _WORTTEIL.findall(m.group(0)))):
                continue
            for i in range(*m.span()):
                t[i] = "#"
    return "".join(t)


def _gruppen(text):
    """Die Zahlgruppen eines Texts: [{a, b, teil, haupt}] (Start, Ende, Satzteil-Nummer, Hauptwert?)."""
    m_text = _maskiert(text)
    tabelle = text.lstrip().startswith("|") or " | " in text
    grenzen = [m.start() for m in (re.finditer(r"\|", m_text) if tabelle
                                   else re.finditer(r";|\n|\.\s+(?=[A-ZÄÖÜ])", m_text))]
    aus = []
    for m in _ZAHLGRUPPE.finditer(m_text):
        a, b = m.span()
        vor = m_text[:a]
        e = _EINHEIT_DANACH.match(m_text, b)
        aus.append({"a": a, "b": b, "teil": sum(1 for g in grenzen if g < a),
                    "klammer": vor.count("(") > vor.count(")"),
                    "bei": bool(re.search(r"(?:\bbei|\bat|@)\s*$", vor, re.I)),
                    "bedingung": bool(e) and _EINHEIT_KANON.get(e.group(1).lower()) in _BEDINGUNG_EINHEIT})
    for teil in {g["teil"] for g in aus}:
        kand = [g for g in aus if g["teil"] == teil and not g["klammer"]]
        for i, g in enumerate(kand):
            g["bei"] = g["bei"] and i > 0
        werte = [g for g in kand if not g["bei"] and not g["bedingung"]]
        for g in kand:
            g["haupt"] = not g["bei"] and (not g["bedingung"] or not werte)
    for g in aus:
        g.setdefault("haupt", False)
    return aus, tabelle, grenzen


_EINHEIT_TRENNER = re.compile(r"[,;/]|\b(?:und|sowie|bzw|oder)\b", re.I)


def _einheiten_im_stueck(s, gruppen, von, bis, grenzen):
    """Die Werteinheiten im Stueck s[von:bis] (eine Tabellenzelle oder der Satz) - Liste (Text vorn, Text je Einheit).
    R4: eine vorangestellte Bedingung ("bei −30 °C 9,0 kJ/m²", nach einem Trenner hinter dem vorigen Wert) gehoert zum
    folgenden Wert; hat nur der letzte Wert eines Satzteils eine Norm/Bedingung hinter sich und keiner der anderen
    eine eigene, gilt sie fuer alle Werte dieses Satzteils."""
    hs = [g for g in gruppen if g["haupt"] and von <= g["a"] < bis]
    neben = [g for g in gruppen if not g["haupt"] and von <= g["a"] < bis]
    def _wert_ende(g):
        e = _EINHEIT_DANACH.match(s, g["b"])
        return e.end() if e else g["b"]
    starts, vorn_bed = [hs[0]["a"]], False
    for i in range(1, len(hs)):
        start = hs[i]["a"]
        for g in neben:
            if not g["klammer"] and hs[i - 1]["b"] <= g["a"] < hs[i]["a"] \
                    and _EINHEIT_TRENNER.search(s[_wert_ende(hs[i - 1]):g["a"]]):
                start = g["a"]
                vorn_bed = True
                break
        starts.append(start)
    enden = starts[1:] + [bis]

    def _satzteil_ende(pos):
        return min([g for g in grenzen if g >= pos] + [bis])

    def _anhang(i):
        """(Text, eigene Norm/Bedingung?) hinter dem Wert i bis zum Ende seines Stuecks bzw. Satzteils."""
        g = hs[i]
        ab = _wert_ende(g)
        bis_i = min(enden[i], _satzteil_ende(g["a"]))
        t = s[ab:bis_i] if ab < bis_i else ""
        eigen = any(ab <= x["a"] < bis_i for x in neben) or any(k[0] in ("norm", "org") for k in kennungen(t))
        return t, eigen
    vorn = s[von:hs[0]["a"]]
    vorn_ohne_bed = list(vorn)
    for g in neben:
        if von <= g["a"] < hs[0]["a"]:
            for j in range(g["a"] - von, min(_wert_ende(g), hs[0]["a"]) - von):
                vorn_ohne_bed[j] = " "
    vorn_ohne_bed = "".join(vorn_ohne_bed)
    vorn_hat_bed = vorn_ohne_bed != vorn
    stuecke = [s[starts[i]:enden[i]] for i in range(len(hs))]
    anh = [_anhang(i) for i in range(len(hs))]
    # nachgestellte Norm/Bedingung je Satzteil teilen
    for teil in {g["teil"] for g in hs}:
        idx = [i for i, g in enumerate(hs) if g["teil"] == teil]
        letzter = idx[-1]
        andere_eigen = any(anh[i][1] for i in idx[:-1]) or vorn_bed or (vorn_hat_bed and idx[0] == 0)
        if len(idx) > 1 and anh[letzter][1] and not andere_eigen:
            for i in idx[:-1]:
                stuecke[i] = stuecke[i] + " " + anh[letzter][0]
    texte = []
    for i, st in enumerate(stuecke):
        v = vorn if (i == 0 or not vorn_bed) else vorn_ohne_bed
        texte.append(v + st)
    return texte


_NORMLISTE_TRENNER = re.compile(r"\s*(?:[/,;]|und|sowie|bzw\.?|oder)\s*", re.I)


def _normen_teilen(einheit):
    normen = list(_NORM.finditer(einheit))
    if len(normen) < 2 or not any(g["haupt"] for g in _gruppen(normalisiert(einheit))[0]):
        return [einheit]
    if not all(_NORMLISTE_TRENNER.fullmatch(einheit[a.end():b.start()]) for a, b in zip(normen, normen[1:])):
        return [einheit]
    return [einheit[:normen[0].start()] + m.group(0) + einheit[normen[-1].end():] for m in normen]


def werteinheiten(satz):
    return [x for e in _werteinheiten(satz) for x in _normen_teilen(e)]


def _werteinheiten(satz):
    s = normalisiert(_SEITENBEZUG.sub(" ", satz or ""))
    gruppen, tabelle, grenzen = _gruppen(s)
    haupt = [g for g in gruppen if g["haupt"]]
    if tabelle:
        je_teil = {}
        for g in haupt:
            je_teil.setdefault(g["teil"], []).append(g)
        mehr = {t: gs for t, gs in je_teil.items() if len(gs) >= 2}
        if not mehr:
            return [satz]
        kanten = [-1] + grenzen + [len(s)]
        zelle = {t: (kanten[t] + 1, kanten[t + 1]) for t in range(len(kanten) - 1)}
        geteilt = " | ".join(s[zelle[t][0]:zelle[t][1]] for t in sorted(zelle) if t not in mehr)
        einheiten = []
        for t in sorted(mehr):
            von, bis = zelle[t]
            for x in _einheiten_im_stueck(s, gruppen, von, bis, []):
                einheiten.append(" ".join((geteilt + " | " + x).split()))
        return einheiten
    if len(haupt) < 2:
        return [satz]
    return [" ".join(x.split()) for x in _einheiten_im_stueck(s, gruppen, 0, len(s), grenzen)]


def anker(satz, zahlen):
    zahlen = _kanon(zahlen)
    s = normalisiert(_SEITENBEZUG.sub(" ", satz or ""))
    gruppen, _t, _g = _gruppen(s)
    haupt = [g for g in gruppen if g["haupt"]]
    mit_einheit = [g for g in haupt if _EINHEIT_DANACH.match(s, g["b"])]
    haupt = mit_einheit or haupt
    werte = [g for g in haupt if not g["bedingung"]] or haupt
    aus = set()
    for g in werte:
        aus |= zahlen(s[g["a"]:g["b"]])
    return aus


def _auf_einer_zeile(teil, nummern, je, zeilen, zahlen, lexikal=None):
    """Die zitierte Zeile (+ ihre mitzitierten Gruppenkoepfe), auf der die Waechter fuer `teil` halten - oder None."""
    for haupt in sorted(nummern, key=lambda n: _kopfzeile(je[n])):
        alle_koepfe = _gruppenkoepfe(zeilen, haupt) if not _kopfzeile(je[haupt]) else []
        koepfe = [n for n in nummern if n != haupt and n in alle_koepfe]
        # Zahlentreue: die Einheit einer Spalte steht oft nur im Gruppenkopf - er zaehlt dafuer auch unzitiert (nur fuer
        #   die Einheit einer Zahl, die auf der Zeile ohne Einheit steht; wache).
        ok, _fehlt = wache(teil, [je[haupt]] + [je[n] for n in koepfe], zahlen,
                           kopf=[je[n] for n in alle_koepfe if n in je])
        if ok and (lexikal is None or len(lexikal & inhaltswoerter(je[haupt])) >= 2):
            return [haupt] + koepfe
    return None


URTEIL_GRUENDE = ("modell_nein", "modell_teilweise", "zeile_fehlt", "einheiten_teil", "einheiten_keine", "wache",
                  "woerter", "modell_fehler")


def urteil(eintrag, satz, zeilen, zahlen, sichtbar=None):
    u, nummern, _grund = urteil_grund(eintrag, satz, zeilen, zahlen, sichtbar)
    return u, nummern


def urteil_grund(eintrag, satz, zeilen, zahlen, sichtbar=None):
    art, nummern = eintrag
    if art == "konflikt" or (art in ("ja", "teilweise") and not nummern):
        return "fehler", [], "modell_fehler"
    if art == "nein":
        return "nein", [], "modell_nein"
    if art == "teilweise":
        return "offen", [], "modell_teilweise"
    je = {i: k for i, k, _r in zeilen}
    if any(n not in je or (sichtbar is not None and n not in sichtbar) for n in nummern):
        return "nein", [], "zeile_fehlt"
    # Zahlentreue: die Werteinheiten mit "-" statt typografischer Striche (striche) - "ISO 527‑2" ist eine Norm, kein
    #   zweiter Wert "‑2". Nur hier im Urteil; das Fenster (werteinheiten ueber anker) sieht den Wortlaut wie BASE.
    einheiten = werteinheiten(striche(satz))
    if len(einheiten) > 1:
        gefunden = [_auf_einer_zeile(e, nummern, je, zeilen, zahlen) for e in einheiten]
        if all(gefunden):
            return "belegt", list(dict.fromkeys(n for z in gefunden for n in z)), None
        return ("offen", [], "einheiten_teil") if any(gefunden) else ("nein", [], "einheiten_keine")
    wert = traegt_wert(satz, zahlen)
    lexikal = None if wert else inhaltswoerter(_SEITENBEZUG.sub(" ", satz or ""))
    treffer = _auf_einer_zeile(satz, nummern, je, zeilen, zahlen, lexikal)
    if treffer:
        return "belegt", treffer, None
    if lexikal is not None and _auf_einer_zeile(satz, nummern, je, zeilen, zahlen):
        return "nein", [], "woerter"
    return "nein", [], "wache"


# pdfstelle (_beste_folge) verankert eine Markierung an einem Wort aus mindestens so vielen Buchstaben/Ziffern
#   (pdfstelle._FACHWORT) - eine Zeile ohne ein solches Wort ("Yield 73F | 21 % | 21 % | ISO 527") bliebe ungelb.
_ANKERWORT = re.compile(r"[^\W_]{6,}")


def zitat(zeilen, nummern, mindestens=20):
    """Der Wortlaut der Seite fuer die Markierung: die Hauptzeile (erste der Nummern), Leerraum zusammengezogen. Ist
    sie kuerzer als `mindestens` oder ohne Ankerwort (Final Minor 1), kommen die Rohzeilen direkt davor dazu
    (meist die Gruppenkopfzeile), hoechstens drei, bis Laenge und Ankerwort stimmen. Nur unmittelbar vorangehende
    Zeilen: /stelle sucht das Zitat als zusammenhaengendes Stueck der Seite (Leerraum zusammengezogen)."""
    je = {i: r for i, _k, r in zeilen}
    if not nummern:
        return ""
    haupt = nummern[0]
    t = " ".join(je.get(haupt, "").split())
    i = haupt - 1
    while (len(t) < mindestens or not _ANKERWORT.search(t)) and i in je and haupt - i <= 3:
        t = " ".join(je[i].split()) + " " + t
        i -= 1
    return t


# ---- Ein Lauf --------------------------------------------------------------------------------------------------------
def _fenster(zeilen, liste, zahlen):
    if sum(len(k) + 8 for _i, k, _r in zeilen) <= SEITE_ZEICHEN:
        return [(zeilen, liste)]

    def _treffer(satz):
        s = normalisiert(_SEITENBEZUG.sub(" ", satz))
        soll = zahlen(s)
        kenn = kennungen(satz)
        return [i for i, k, _r in zeilen
                if (soll and soll & zahlen(normalisiert(k))) or any(_kennung_in(x, k) for x in kenn)]
    je = {i: (i, k, r) for i, k, r in zeilen}
    nach_zeile = sorted(((_treffer(s) or [0])[0], schl, s) for schl, s in liste)
    aus = []
    for anker, schl, s in nach_zeile:
        if aus and aus[-1][2] <= anker <= aus[-1][3]:
            aus[-1][1].append((schl, s))
            continue
        von = max(1, anker - 12)
        bis, laenge = von, 0
        while bis in je and laenge + len(je[bis][1]) + 8 <= SEITE_ZEICHEN:
            laenge += len(je[bis][1]) + 8
            bis += 1
        aus.append(([je[i] for i in range(von, bis) if i in je], [(schl, s)], von, bis - 1))
    return [(z, l) for z, l, _v, _b in aus]


def _spaltenkopf(zeilen, nr):
    """Die Spaltenkopfzeile ueber Zeile nr ("Processing Information   Nominal Value (English)   Nominal Value (SI)"):
    die naechste Zeile darueber ohne Zahl, deren Rohform mindestens zwei Spaltenluecken hat - oder None."""
    je = {i: (k, r) for i, k, r in zeilen}
    for i in range(nr - 1, 0, -1):
        k, r = je.get(i, ("", ""))
        if _kopfzeile(k) and len(re.findall(r"\S {3,}(?=\S)", r.strip())) >= 2:
            return i
    return None


def _gekuerzt(k, anker_zahlen, zahlen, laenge):
    if len(k) <= laenge:
        return k
    pos = 0
    for m in _ZAHLGRUPPE.finditer(k):
        if zahlen(m.group(0)) & anker_zahlen:
            pos = m.start()
            break
    von = max(0, min(pos - laenge // 2, len(k) - laenge))
    return ("…" if von else "") + k[von:von + laenge] + ("…" if von + laenge < len(k) else "")


_ZITAT = re.compile(r"„([^“”\"\n]{8,600})[“”\"]|\"([^\"\n]{8,600})\"|“([^”\n]{8,600})”"
                    r"|»([^«\n]{8,600})«|«([^»\n]{8,600})»")
_KLAUSEL_TRENNER = re.compile(r";|\s[–—-]\s")
# Bloecke einer Rohzeile (pdftotext -layout): Text, getrennt durch mindestens drei Leerzeichen (wie _spaltenkopf).
_BLOCK = re.compile(r"\S+(?: {1,2}\S+)*")
# Mehrzeilige Zelle: ein Folgeblock darf so viele Zeichen links vor seiner Spalte beginnen (mittig gesetzte Zellen);
#   mehr als ZELLE_ZEILEN Folgezeilen sind eher eine Textspalte als eine Zelle - dann keine Zelle.
ZELLE_LUFT = 4
ZELLE_ZEILEN = 8


def _textstuecke(satz, zahlen):
    s = _SEITENBEZUG.sub(" ", satz or "")
    aus = [next(x for x in m.groups() if x) for m in _ZITAT.finditer(s)]
    aus += [k for k in _KLAUSEL_TRENNER.split(s) if k.strip() and not traegt_wert(k, zahlen)]
    return aus


def _bloecke(roh):
    return [m.span() for m in _BLOCK.finditer((roh or "").replace("\t", "        "))]


def _zellen(zeilen):
    aus = {}
    pos = 0
    while pos < len(zeilen):
        bl = _bloecke(zeilen[pos][2])
        if len(bl) < 2:
            pos += 1
            continue
        kopf_ende = bl[0][1]
        spalten = [list(b) for b in bl[1:]]
        j = pos + 1
        while j < len(zeilen):
            bj = _bloecke(zeilen[j][2])
            if not bj or bj[0][0] <= kopf_ende or len(bj) > len(spalten):
                break
            ok = True
            for a, b in bj:
                x = next((x for x, sp in enumerate(spalten)
                          if a >= sp[0] - ZELLE_LUFT and a < sp[1]
                          and (x + 1 >= len(spalten) or b < spalten[x + 1][0] - 1)), None)
                if x is None:
                    ok = False
                    break
                spalten[x] = [min(spalten[x][0], a), max(spalten[x][1], b)]
            if not ok:
                break
            j += 1
        if 1 < j - pos <= ZELLE_ZEILEN + 1:
            nummern = [zeilen[x][0] for x in range(pos, j)]
            for n in nummern:
                aus[n] = nummern
        pos = max(j, pos + 1)
    return aus


def _zelle(zeilen, nr):
    """Die Zeilennummern der mehrzeiligen Zelle mit Zeile nr - [nr], wenn sie in keiner steht."""
    return _zellen(zeilen).get(nr, [nr])


def _fensterzeilen(zeilen, saetze, zahlen):
    zahlen = _kanon(zahlen)
    je = {i: (i, k, r) for i, k, r in zeilen}
    zahl_je = {i: zahlen(normalisiert(_NORM.sub(" ", k))) for i, k, _r in zeilen}
    woerter_je = {}
    rang, noetig, alle_anker = {}, [], set()
    for satz in saetze:
        vorher = len(noetig)
        for einheit in werteinheiten(satz):
            a = anker(einheit, zahlen)
            kenn = [x for x in kennungen(einheit) if x[0] != "org"]
            alle_anker |= a
            werte = {}
            for i, k, _r in zeilen:
                treffer = len(a & zahl_je[i]) if a else 0
                if a and not treffer:
                    continue
                w = treffer + sum(1 for x in kenn if _kennung_in(x, k))
                if w:
                    werte[i] = w
                    rang[i] = max(rang.get(i, 0), w)
            if werte:
                best = max(werte.values())
                noetig += [i for i, w in werte.items() if w == best]
        if len(noetig) == vorher:
            continue
        for stueck in _textstuecke(satz, zahlen):
            w = inhaltswoerter(stueck)
            if len(w) < 2:
                continue
            for i, k, _r in zeilen:
                if i not in woerter_je:
                    woerter_je[i] = inhaltswoerter(k)
                if len(w & woerter_je[i]) >= 2:
                    noetig.append(i)
    if not noetig:
        return None
    zellen = _zellen(zeilen)
    noetig = list(dict.fromkeys(n for h in noetig for n in zellen.get(h, [h])))
    luft = FENSTER_ZEICHEN - 200

    def _text(i):
        return _gekuerzt(je[i][1], alle_anker, zahlen, luft)
    laenge = 0
    for i in noetig:
        laenge += len(_text(i)) + 8
        if laenge > FENSTER_ZEICHEN:
            return None
    pflicht = []
    for h in sorted(set(noetig)):
        pflicht += [h] + _gruppenkoepfe(zeilen, h) + [x for x in [_spaltenkopf(zeilen, h)] if x]
    pflicht = list(dict.fromkeys(pflicht))
    laenge = sum(len(_text(i)) + 8 for i in pflicht)
    if laenge > FENSTER_ZEICHEN:
        return None
    gewaehlt = set(pflicht)
    weitere = sorted((i for i in rang if i not in gewaehlt), key=lambda i: (-rang[i], i))
    rand = [h + d for h in sorted(set(noetig)) for d in (-1, 1, -2, 2) if h + d in je]
    for i in weitere + rand:
        if i in gewaehlt:
            continue
        n = len(_text(i)) + 8
        if laenge + n > FENSTER_ZEICHEN:
            continue
        gewaehlt.add(i)
        laenge += n
    return [(i, _text(i), je[i][2]) for i in sorted(gewaehlt)]


def _auftraege(zeilen, liste, zahlen, je_aufruf):
    """[(Zeilen, Aussagen)] je Aufruf: Aussagen mit Treffern im Fenster (zusammen, solange das Fenster unter
    FENSTER_ZEICHEN bleibt, hoechstens je_aufruf), Aussagen ohne Treffer mit der Seite wie bisher (_fenster)."""
    aus, ohne = [], []
    for schl, satz in liste:
        f = _fensterzeilen(zeilen, [satz], zahlen)
        if f is None:
            ohne.append((schl, satz))
            continue
        if aus and len(aus[-1][1]) < je_aufruf:
            zusammen = _fensterzeilen(zeilen, [x[1] for x in aus[-1][1]] + [satz], zahlen)
            if zusammen is not None and sum(len(k) + 8 for _i, k, _r in zusammen) <= FENSTER_ZEICHEN \
                    and {i for i, _k, _r in aus[-1][0]} | {i for i, _k, _r in f} <= {i for i, _k, _r in zusammen}:
                aus[-1] = (zusammen, aus[-1][1] + [(schl, satz)])
                continue
        aus.append((f, [(schl, satz)]))
    for fz, fl in (_fenster(zeilen, ohne, zahlen) if ohne else []):
        for i in range(0, len(fl), je_aufruf):
            aus.append((fz, fl[i:i + je_aufruf]))
    return aus


def lauf(faelle, seite_von, rufen, zeit, zahlen, hoechstens_aufrufe, je_aufruf, zaehler=None, schon=None,
         bis=None, vorrang=None, vorrang_hoechstens=None, halten=0, sekunden=None):
    zaehler = zaehler if zaehler is not None else {}
    aus = {}
    gruppen = {}
    for schl, dok, seite, satz in faelle:
        if schl in aus or (schon and schl in schon):
            continue
        gruppen.setdefault((dok, seite), [])
        if all(x[0] != schl for x in gruppen[(dok, seite)]):
            gruppen[(dok, seite)].append((schl, satz))
    budget = GESAMT_SEKUNDEN if sekunden is None else float(sekunden)
    verbraucht = [0.0]
    rest = [max(0, int(hoechstens_aufrufe))]
    seiten = {}

    def _zeilen(dok, seite):
        if (dok, seite) not in seiten:
            text = seite_von(dok, seite)
            seiten[(dok, seite)] = seitenzeilen(text) if text else None
        return seiten[(dok, seite)]

    def _rufen(fz, zeilen, teil):
        """Ein Aufruf, wenn Zeit bleibt - False: keine Zeit mehr (dann keiner mehr)."""
        grenze = zeit()
        uebrig = budget - verbraucht[0]
        if bis is not None:
            uebrig = min(uebrig, bis - time.time())
        if grenze is None or uebrig < MINDEST_SEKUNDEN:
            return False
        rest[0] -= 1
        ms = zaehler.get("ms", 0)
        aus.update(_ein_aufruf(fz, zeilen, teil, rufen, min(float(grenze), uebrig), zahlen, zaehler))
        verbraucht[0] += (zaehler.get("ms", 0) - ms) / 1000.0
        return True

    if vorrang is None:
        for (dok, seite), liste in gruppen.items():
            if rest[0] <= 0:
                break
            zeilen = _zeilen(dok, seite)
            if not zeilen:
                continue
            for fz, teil in _auftraege(zeilen, liste, zahlen, je_aufruf):
                if rest[0] <= 0:
                    break
                if not _rufen(fz, zeilen, teil):
                    return aus
        return aus
    # Stufe 1: Seiten mit Herabstufungs-Pruefungen; Aufrufe ohne eine solche Aussage warten auf Stufe 2.
    erste = 0
    deckel = rest[0] if vorrang_hoechstens is None else min(rest[0], max(0, int(vorrang_hoechstens)))
    for (dok, seite), liste in gruppen.items():
        if erste >= deckel:
            break
        if not any(schl in vorrang for schl, _s in liste):
            continue
        zeilen = _zeilen(dok, seite)
        if not zeilen:
            continue
        for fz, teil in _auftraege(zeilen, liste, zahlen, je_aufruf):
            if erste >= deckel:
                break
            if not any(schl in vorrang for schl, _s in teil):
                continue
            if not _rufen(fz, zeilen, teil):
                zaehler["vorrang_lief"] = zaehler.get("vorrang_lief", 0) + erste
                return aus
            erste += 1
    zaehler["vorrang_lief"] = zaehler.get("vorrang_lief", 0) + erste
    # Stufe 2: die markierten Aussagen, die noch kein Urteil haben.
    zweite = rest[0] - max(0, int(halten) - erste)
    for (dok, seite), liste in gruppen.items():
        if zweite <= 0:
            break
        offen = [(schl, s) for schl, s in liste if schl not in vorrang and schl not in aus]
        if not offen:
            continue
        zeilen = _zeilen(dok, seite)
        if not zeilen:
            continue
        for fz, teil in _auftraege(zeilen, offen, zahlen, je_aufruf):
            if zweite <= 0:
                break
            if not _rufen(fz, zeilen, teil):
                return aus
            zweite -= 1
            zaehler["aufrufe_genutzt"] = zaehler.get("aufrufe_genutzt", 0) + 1
    return aus


def _ein_aufruf(fz, zeilen, liste, rufen, grenze, zahlen, zaehler):
    aus = {}
    t0 = time.time()
    zaehler["lief"] = zaehler.get("lief", 0) + 1
    zaehler["saetze"] = zaehler.get("saetze", 0) + len(liste)
    try:
        antwort, abgeschnitten = rufen(auftrag(fz, [s for _k, s in liste]), antwort_token(len(liste)), grenze)
        gelesen = lesen(antwort, len(liste))
    except Exception:
        gelesen = None
        abgeschnitten = False
    zaehler["ms"] = zaehler.get("ms", 0) + int((time.time() - t0) * 1000)
    letzte = max(gelesen) if gelesen else 0
    sichtbar = {i for i, _k, _r in fz}
    for j, (schl, satz) in enumerate(liste, 1):
        e = (gelesen or {}).get(j)
        u, nummern, grund = ("fehler", [], "modell_fehler") if e is None or (abgeschnitten and j == letzte) else \
            urteil_grund((e[0], [n for n in e[1]]), satz, zeilen, zahlen, sichtbar)
        if u == "fehler":
            aus[schl] = ("fehler", None, grund)
            zaehler["fehler"] = zaehler.get("fehler", 0) + 1
            continue
        aus[schl] = (u, zitat(zeilen, nummern) if u == "belegt" else None, grund)
    return aus
