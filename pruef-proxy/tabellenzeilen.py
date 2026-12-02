#!/usr/bin/env python3
import re
from functools import lru_cache

MIN_DATENZEILEN = 3
MAX_FORTSETZUNG = 3

# Eine Zelle: Woerter mit hoechstens einem Leerzeichen dazwischen.
_ZELLE = re.compile(r"\S+(?: \S+)*")
_TRENNZEILE = re.compile(r"^\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?$")
_WERT_ANFANG = re.compile(r"^[<>≤≥±~≈=+\-−]?\s*\d")
_BUCHSTABE_ANFANG = re.compile(r"^[^\W\d_]")


class Zeile(object):
    """Eine Datenzeile: zellen = [[spalte, text], ...]; mehrere Stuecke einer Zelle durch "\\n" getrennt (damit
    keine Tausendergruppe ueber zwei Stuecke entsteht). davor = Stuecke direkt ueber der Zeile, die an der
    vorigen Zeile haengen. nr = Zeilennummer auf der Seite. merk = was die Pruefung je Zeile einmal ausrechnet."""
    __slots__ = ("zellen", "davor", "nr", "daten", "merk")

    def __init__(self, zellen, nr, daten):
        self.zellen, self.davor, self.nr, self.daten = zellen, [], nr, daten
        self.merk = {}           # Ablage der Pruefung je Zeile (pruef_proxy._zeile_merk)

    @property
    def bezeichnung(self):
        return self.zellen[0][1] if self.zellen else ""

    def text(self, trenner=" | "):
        """Die Zeile als Text. Stuecke einer Zelle mit Leerzeichen verbunden - zwischen zwei Ziffern mit zweien,
        damit keine Tausendergruppe entsteht ("2" / "100" ist nicht 2 100)."""
        return trenner.join(re.sub(r"\s*\n\s*", " ", re.sub(r"(?<=\d)[ \t]*\n\s*(?=\d)", "  ", t))
                            for _s, t in self.zellen)


def _zellen(zeile):
    """[(spalte, text)] einer Textzeile - None fuer eine Markdown-Trennzeile."""
    roh = zeile.replace("\t", "    ").rstrip()
    s = roh.strip()
    if s.startswith("|"):
        if _TRENNZEILE.match(s):
            return None
        aus, pos = [], roh.index("|")
        for teil in s.strip("|").split("|"):
            pos = roh.find(teil, pos) if teil else pos
            if teil.strip():
                aus.append([max(pos, 0) + len(teil) - len(teil.lstrip()), teil.strip()])
            pos += len(teil) + 1
        return aus
    return [[m.start(), m.group(0)] for m in _ZELLE.finditer(roh)]


MAX_BEZEICHNUNG_WOERTER = 7
_SATZZEICHEN = re.compile(r"[;:](?:\s|$)|[^\W\d_]{5,}[.!?](?:\s|$)"
                          r"|,\s+(?:die|der|das|dem|den|wie|wenn|weil|dass|ob|und|sowie|aber|wobei|which|that|where|who"
                          r"|and|but)(?![^\W\d_])")


def _ist_bezeichnung(text):
    return len(text.split()) <= MAX_BEZEICHNUNG_WOERTER and not _SATZZEICHEN.search(text)


def _ist_daten(zellen):
    return (len(zellen) >= 2 and bool(_BUCHSTABE_ANFANG.match(zellen[0][1])) and _ist_bezeichnung(zellen[0][1])
            and any(_WERT_ANFANG.match(t) for _s, t in zellen[1:]))


def _anhaengen(zelle, stueck):
    if zelle[1].endswith("-") and stueck[:1].islower() and len(zelle[1]) > 1 and zelle[1][-2].isalpha():
        zelle[1] = zelle[1][:-1] + stueck
    else:
        zelle[1] = zelle[1] + "\n" + stueck


@lru_cache(maxsize=1024)
def zerlegen(seite):
    """Die Seite in Reihenfolge: [("zeile", Zeile) | ("text", Zeile ohne Tabellenzeile) | ("leer", "")].

    Kopfzeilen (mehrere Zellen ohne Wert) und Fliesstext sind "text". Das Ergebnis ist zwischengespeichert -
    Aufrufer aendern es nicht."""
    teile = []
    letzte = None            # die Datenzeile, an die Fortsetzungen haengen
    fortsetzungen = []       # Stuecke unter `letzte` (fuer davor der naechsten Zeile)
    n_fort = 0
    for nr, roh in enumerate((seite or "").splitlines()):
        if not roh.strip():
            teile.append(("leer", ""))
            letzte, fortsetzungen, n_fort = None, [], 0
            continue
        zellen = _zellen(roh)
        if zellen is None:
            continue
        if letzte is not None and not roh.lstrip().startswith("|") and zellen:
            erste = zellen[0][0]
            spalte2 = letzte.zellen[1][0] if len(letzte.zellen) > 1 else None
            if (len(zellen) == 1 and erste <= letzte.zellen[0][0] + 2 and letzte.bezeichnung.endswith("-")
                    and not re.search(r"\d", zellen[0][1]) and n_fort < MAX_FORTSETZUNG):
                _anhaengen(letzte.zellen[0], zellen[0][1])
                n_fort += 1
                continue
            if spalte2 is not None and erste >= spalte2 - 1 and n_fort < MAX_FORTSETZUNG:
                for start, stueck in zellen:
                    ziel = max((z for z in letzte.zellen if z[0] <= start + 2), key=lambda z: z[0],
                               default=letzte.zellen[-1])
                    _anhaengen(ziel, stueck)
                    fortsetzungen.append(stueck)
                n_fort += 1
                continue
        daten = _ist_daten(zellen)
        if daten:
            z = Zeile([list(c) for c in zellen], nr, True)
            if letzte is not None:
                z.davor = list(fortsetzungen)
            teile.append(("zeile", z))
            letzte, fortsetzungen, n_fort = z, [], 0
        else:
            teile.append(("text", roh.rstrip()))
            letzte, fortsetzungen, n_fort = None, [], 0
    return tuple(teile)


def datenzeilen(seite):
    return [z for art, z in zerlegen(seite) if art == "zeile"]


def ist_tabellenseite(seite):
    return len(datenzeilen(seite)) >= MIN_DATENZEILEN


def textzeilen(seite):
    """Die Zeilen, die keine Datenzeile und keine Fortsetzung sind (Fliesstext, Kopfzeilen)."""
    return [z for art, z in zerlegen(seite) if art == "text"]


def zeilentext(seite):
    """Die Seite fuers Modell und fuer den Zitatvergleich: auf einer Tabellenseite jede Datenzeile als EINE Zeile
    "Bezeichnung | Wert | Einheit | ...", umgebrochene Zellen zusammengefuegt; Fliesstext unveraendert, Zeilen
    bleiben Zeilen. Keine Tabellenseite: der Text, wie er ist."""
    if not ist_tabellenseite(seite):
        return seite
    aus = []
    for art, z in zerlegen(seite):
        if art == "zeile":
            aus.append(z.text())
        elif art == "text":
            aus.append(z)
        elif aus and aus[-1] != "":
            aus.append("")
    return "\n".join(aus).strip("\n")


def stellen(seite):
    aus, absatz = [], []
    feldzeile = re.compile(r"^\s*([^:\n]{2,40}):\s+(\S.*)$")

    def absatz_fertig():
        if absatz:
            aus.extend(("satz", "", s) for s in re.split(r"(?<=[.!?])\s+(?=[^\W_a-zäöü]|\d)", " ".join(absatz))
                       if s.strip())
            del absatz[:]
    for art, z in zerlegen(seite):
        m = feldzeile.match(z) if art == "text" else None
        if art == "zeile":
            absatz_fertig()
            aus.append(("zeile", z.bezeichnung, z.text(" ")))
        elif m:
            absatz_fertig()
            aus.append(("feld", m.group(1).strip(), re.sub(r"\s{2,}", " ", m.group(2).strip())))
        elif art == "text":
            absatz.append(re.sub(r"\s{2,}", " ", z.strip()))
        else:
            absatz_fertig()
    absatz_fertig()
    return aus


KOMPAKT_EINZUG = 4           # tiefer Einzug (rechte Spalte, Kopf rechts oben) wird auf vier Zeichen gekappt
_SPALTENLUECKE = re.compile(r"[ \t]*\t[ \t]*| {3,}")
# Ein Wert in einer Zelle: beginnt mit einer Zahl ("2900 MPa", "-30 °C") oder ist kurz und traegt eine Ziffer
#   ("ISO 178", "H 358/30").
_KURZ_MIT_ZIFFER = re.compile(r"\d")


def _wertartig(zelle):
    return bool(_WERT_ANFANG.match(zelle)) or (len(zelle.split()) <= 3 and bool(_KURZ_MIT_ZIFFER.search(zelle)))


def _tabellenartig(zellen):
    if len(zellen) < 2 or any(_SATZZEICHEN.search(z) for z in zellen):
        return False
    if not (_ist_bezeichnung(zellen[0]) or _WERT_ANFANG.match(zellen[0])):
        return False
    rest = zellen[1:]
    werte = sum(1 for z in rest if _wertartig(z))
    if not werte and not _wertartig(zellen[0]):
        return False
    return werte * 2 > len(rest) or (len(zellen) >= 3 and all(len(z.split()) <= 3 for z in zellen))


def kompakt(seite):
    """Eine pdftotext-Layoutseite ohne Leerzeichenlaeufe - es gehen nur Leerzeichen verloren, nie ein anderes Zeichen:
    - in einer Tabellenzeile (_tabellenartig) werden drei und mehr Leerzeichen oder ein Tabulator zu " | "
      (Spaltengrenze); in jeder anderen Zeile (Blocksatz, Kopfzeilen ohne Wert) zu einem Leerzeichen;
      genau zwei bleiben zwei ("2  100" wird nie "2 100");
    - der Einzug bleibt bis KOMPAKT_EINZUG Zeichen (Gruppenzeile "  Flexural Modulus" ueber "    73°F ...");
    - Leerzeichen am Zeilenende fallen weg, mehrere Leerzeilen werden eine; ein Wagenruecklauf ("\\r", Dateien
      aus alten Systemen) zaehlt als Zeilenende.
    Fliesstext mit einfachen Leerzeichen und Markdown-Tabellen bleiben, wie sie sind."""
    aus = []
    for zeile in (seite or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        zeile = zeile.rstrip()
        if not zeile:
            if aus and aus[-1] == "":
                continue
            aus.append("")
            continue
        rumpf = zeile.lstrip(" \t")
        einzug = zeile[:len(zeile) - len(rumpf)].replace("\t", "    ")
        zellen = _SPALTENLUECKE.split(rumpf)
        aus.append(einzug[:KOMPAKT_EINZUG] + (" | " if _tabellenartig(zellen) else " ").join(zellen))
    return "\n".join(aus)


def weicher_schnitt(text, grenze):
    text = text or ""
    if len(text) <= grenze:
        return len(text)
    g = max(int(grenze), 1)
    nl = text.rfind("\n", 0, g)
    if nl + 1 > g // 2:
        return nl + 1
    ws = max(text.rfind(" ", 0, g), text.rfind("\t", 0, g))
    if ws + 1 > g // 2:
        return ws + 1
    beste = max(nl, ws)
    return beste + 1 if beste >= 0 else g
