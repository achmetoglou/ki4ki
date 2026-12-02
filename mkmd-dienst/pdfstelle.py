#!/usr/bin/env python3
"""
Die Fundstelle im ORIGINAL-PDF - Seite und Markierung.

Warum das noetig ist: Doclings Seitenmarken [Seite N] sind eine gute
Schaetzung, aber keine Wahrheit. Gemessen an 12 Arbeiten stimmten 7, zwei
lagen eine Seite daneben, drei zwei Seiten. Ursache duerften Seiten sein,
die beim Einlesen keine Marke erzeugen.

Eine falsche Seitenangabe ist schlimmer als keine. Also wird das Zitat im
PDF selbst gesucht - das PDF ist die Instanz, nicht unsere Marke. Dieselbe
Suche liefert nebenbei die Koordinaten fuer die gelbe Markierung.

Gebraucht werden nur poppler (pdftotext, pdftoppm) und PIL, beides ist da.
Keine zusaetzlichen Pakete.
"""
import contextlib
import hashlib
import html
import os
import re
import subprocess
import tempfile
import time
import unicodedata
import threading

import schluessel as _schl

EINGANG = (os.environ.get("KI4KI_PDFS")
           or os.path.expanduser("~/ki4ki/dokumente"))

# Seitentexte je PDF, damit nicht bei jeder Frage neu ausgelesen wird
_SEITEN = {}
_STAENDE = {}
_SPERRE = threading.Lock()

SEITENSPEICHER = os.environ.get("KI4KI_SEITENSPEICHER") or ""

# Stamm -> voller Pfad. Wird beim ersten Zugriff aufgebaut.
_PFADE = {}
# Derselbe Bestand, aber unter dem Namen, den AnythingLLM vergibt.
_UMGEFORMT = {}
# Drittes Verzeichnis nach ABDRUCK. Es ist das einzige, das traegt, wenn der
# Name unterwegs umgeschrieben wurde - AnythingLLM macht aus '&' ein 'and'.
_ABDRUECKE = {}
_OFFICE_ORIGINAL = (".docx", ".doc", ".odt", ".rtf", ".pptx", ".ppt", ".odp")
_PFADSPERRE = threading.Lock()


def _index_bauen():
    """Alle PDFs unter EINGANG erfassen - auch in Unterordnern.

    Die Abteilungen liegen als eigene Ordner im Eingang (inbox/auw/ ...).
    Wer nur die oberste Ebene durchsucht, findet ihre Dokumente nie - und
    der Beleg-Klick bleibt fuer eine ganze Abteilung stumm, ohne dass
    irgendwo ein Fehler steht.

    os.walk statt glob auch deshalb, weil glob eckige Klammern im
    Dateinamen als Zeichenklasse liest - Namen wie "[Ehr06] ..." kommen
    in Fachliteratur staendig vor.
    """
    neu, umgeformt, abdruecke, mehrdeutig = {}, {}, {}, set()
    for wurzel, _, dateien in os.walk(EINGANG):
        for d in dateien:
            if not d.lower().endswith(".pdf"):
                continue
            stamm = d[:-4]
            voll = os.path.join(wurzel, d)
            traeger = os.path.relpath(voll, EINGANG).replace(os.sep, "/")
            for e in _OFFICE_ORIGINAL:
                if os.path.exists(os.path.join(wurzel, stamm + e)):
                    traeger = os.path.relpath(
                        os.path.join(wurzel, stamm + e),
                        EINGANG).replace(os.sep, "/")
                    break
            teile = traeger.split("/", 1)
            if len(teile) == 2:
                try:
                    sl = _schl.schluessel(teile[0], teile[1])
                    # Der Abdruck kommt AUS DEM KENNPFAD. Im Schluessel
                    #   steht dahinter noch die Endung - die letzten zehn
                    #   Zeichen sind dort nicht der Abdruck.
                    ab = _schl.fingerabdruck(_schl.kennpfad(teile[0], teile[1]))
                except ValueError:
                    sl = ab = None
                if sl:
                    neu[sl] = voll
                    abdruecke[ab] = voll
            # UEBERGANGSSTUETZE bis zum Ende des Neu-Einlesens: nackter
            #   Name und AnythingLLM-Grundform bleiben aufloesbar. Beide
            #   fallen weg, sobald kein Dokument mehr ohne Abdruck im
            #   Bestand liegt (siehe nur_ueber_altweg im Proxy).
            neu.setdefault(stamm, voll)
            k = _wie_anythingllm(stamm)
            if k in umgeformt and umgeformt[k] != voll:
                mehrdeutig.add(k)
            umgeformt.setdefault(k, voll)
    # Was nicht eindeutig ist, fliegt raus: lieber kein Sprung als ein
    # Sprung in das falsche Dokument.
    for k in mehrdeutig:
        umgeformt.pop(k, None)
    return neu, umgeformt, abdruecke


def _wie_anythingllm(stamm):
    """Einen Namen auf die Grundform bringen, die beide Seiten teilen.

    AnythingLLM schreibt Dateinamen um, bevor es sie ablegt - und zwar
    mehrfach: Leerzeichen und Kommas werden zu Bindestrichen, Klammern
    fallen weg, Umlaute verlieren die Punkte, Doppel-Bindestriche werden
    zusammengezogen.

        [Ehr06] Faserverbund...   ->  Ehr06-Faserverbund...
        LE Ultraschallprüfung     ->  LE-Ultraschallprufung
        S-00000 .pdf              ->  S-00000-

    Der Beleg in einer Antwort traegt deshalb den umgeformten Namen, der
    Dateiindex aber den echten. Diese Funktion baut die Umformung NICHT
    nach - das waere ein Spiel, das der naechste Dateiname gewinnt -,
    sondern bringt beide Seiten auf dieselbe Grundform. Was danach gleich
    ist, ist dasselbe Dokument.
    """
    n = unicodedata.normalize("NFKD", stamm)
    n = "".join(c for c in n if not unicodedata.combining(c))   # ü -> u
    n = n.replace("ß", "ss")
    n = re.sub(r"[^A-Za-z0-9]+", "-", n)
    return n.strip("-").lower()


def pdf_pfad(stamm):
    """Vollen Pfad zu einem Dokument finden, egal in welchem Ordner.

    Fehlt der Stamm in beiden, wird einmal neu gesucht: So sind frisch
    hochgeladene Dokumente sofort anklickbar, ohne Neustart.
    """
    global _PFADE, _UMGEFORMT, _ABDRUECKE

    def nachsehen():
        p = _PFADE.get(stamm)
        if p and os.path.exists(p):
            return p
        # Der ABDRUCK vor der Grundform: Er ueberlebt, was AnythingLLM mit
        #   Namen macht; die Grundform tut es nicht ('&' -> 'and').
        treffer = _schl.abdruck_finden(stamm, _ABDRUECKE)
        if treffer:
            p = _ABDRUECKE.get(treffer)
            if p and os.path.exists(p):
                return p
        p = _UMGEFORMT.get(_wie_anythingllm(stamm))
        return p if p and os.path.exists(p) else None

    with _PFADSPERRE:
        if not _PFADE:
            _PFADE, _UMGEFORMT, _ABDRUECKE = _index_bauen()
        pfad = nachsehen()
        if pfad:
            return pfad
        _PFADE, _UMGEFORMT, _ABDRUECKE = _index_bauen()
        return nachsehen()


def _glatt(s):
    return re.sub(r"\s+", " ", s).strip().lower()


# Marken, die die Belegpruefung SELBST in das Zitat schreibt. Sie stehen in
# keinem PDF - werden sie mitgesucht, findet die Suche nichts.
_MARKEN = re.compile(r"\[nicht wiedergefunden:[^\]]*\]|\[\s*(?:…|\.\.\.)\s*\]")


def ohne_pruefmarken(zitat):
    """Das Zitat ohne die Marken der eigenen Belegpruefung.
    """
    return re.sub(r"\s+", " ", _MARKEN.sub(" ", zitat or "")).strip()


# Erste Zeile jedes Eintrags: der Quellpfad. Ohne ihn liesse sich spaeter
# nicht mehr sagen, wem ein Eintrag gehoert - der Dateiname ist ein Hash.
# Ein Eintrag ohne passenden Kopf (leer, abgeschnitten, fremd) gilt nicht.
_KOPF = "#ki4ki-seitenspeicher\t"
_ZULETZT_AUFGERAEUMT = [0.0]


def _stand(pfad):
    """(Groesse, Aenderungszeit) einer Datei - oder None, wenn sie fehlt."""
    try:
        st = os.stat(pfad)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns)


def _speicherdatei(pfad, stand=None):
    """Wo die Seitentexte dieses PDFs auf der Platte liegen - oder None.

    Der Name haengt an Pfad, Groesse und Aenderungszeit: Wird eine Datei
    ersetzt, passt der alte Eintrag nicht mehr und sie wird neu gelesen.
    """
    if not SEITENSPEICHER:
        return None
    stand = stand or _stand(pfad)
    if stand is None:
        return None
    kennung = "%s|%d|%d" % (pfad, stand[0], stand[1])
    return os.path.join(SEITENSPEICHER,
                        hashlib.sha256(kennung.encode("utf-8")).hexdigest() + ".txt")


def _zerlegen(aus):
    seiten = aus.split("\f")
    # Der letzte Seitenvorschub erzeugt einen leeren Rest - der ist
    # keine Seite, sonst zaehlt das Dokument eine zu viel.
    if seiten and not seiten[-1].strip():
        seiten.pop()
    return seiten


def _von_platte(pfad):
    datei = _speicherdatei(pfad)
    if not datei:
        return None
    try:
        # newline="": byte-genau, sonst wird aus \r\n beim Lesen \n
        with open(datei, encoding="utf-8", newline="") as fh:
            if fh.readline() != _KOPF + pfad + "\n":
                return None
            seiten = _zerlegen(fh.read())
    except (OSError, UnicodeDecodeError):
        return None
    return seiten or None


def _auf_platte(pfad, aus, stand):
    """Erst in eine Nebendatei, dann umbenennen: Ein Abbruch mitten im
    Schreiben hinterlaesst nie einen halben Eintrag, der als ganzer gilt.
    stand ist der Stand der Datei VOR dem Auslesen - der Text gehoert zu
    ihm, nicht zu dem, was danach auf der Platte liegt."""
    datei = _speicherdatei(pfad, stand)
    if not datei or "\n" in pfad:
        return
    tmp = None
    try:
        os.makedirs(SEITENSPEICHER, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=SEITENSPEICHER, suffix=".teil")
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(_KOPF + pfad + "\n" + aus)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, datei)
    except OSError:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def aufraeumen(sofort=False, abstand=600):
    """Eintraege entfernen, deren Quelle fehlt oder sich geaendert hat."""
    if not SEITENSPEICHER:
        return 0
    jetzt = time.time()
    if not sofort and jetzt - _ZULETZT_AUFGERAEUMT[0] < abstand:
        return 0
    _ZULETZT_AUFGERAEUMT[0] = jetzt
    try:
        namen = os.listdir(SEITENSPEICHER)
    except OSError:
        return 0
    weg = 0
    for d in namen:
        datei = os.path.join(SEITENSPEICHER, d)
        try:
            if d.endswith(".teil"):
                # Ein frischer .teil wird womoeglich gerade geschrieben.
                if jetzt - os.path.getmtime(datei) > 3600:
                    os.remove(datei)
                    weg += 1
                continue
            if not d.endswith(".txt"):
                continue
            with open(datei, encoding="utf-8", newline="") as fh:
                kopf = fh.readline()
            quelle = kopf[len(_KOPF):-1] if (kopf.startswith(_KOPF)
                                             and kopf.endswith("\n")) else ""
            if not quelle or _speicherdatei(quelle) != datei:
                os.remove(datei)
                weg += 1
        except (OSError, UnicodeDecodeError):
            continue
    return weg


def _im_ram(stamm):
    """Die Seiten aus dem Arbeitsspeicher - aber nur, solange die Datei
    noch so daliegt wie beim Lesen. Sonst None, und der Eintrag ist weg."""
    with _SPERRE:
        if stamm not in _SEITEN:
            return None
        seiten, merk = _SEITEN[stamm], _STAENDE.get(stamm)
    if merk is None or _stand(merk[0]) == merk[1]:
        return seiten
    with _SPERRE:
        _SEITEN.pop(stamm, None)
        _STAENDE.pop(stamm, None)
    return None


def _merken(stamm, seiten, pfad, stand):
    with _SPERRE:
        _SEITEN[stamm] = seiten
        _STAENDE[stamm] = (pfad, stand)


def _aus_speicher(stamm, pfad):
    if _im_ram(stamm) is not None:
        return True
    stand = _stand(pfad)
    seiten = _von_platte(pfad)
    if seiten is None:
        return False
    _merken(stamm, seiten, pfad, stand)
    return True


def aus_speicher(stamm):
    """Seitentexte von der Platte in den Arbeitsspeicher holen, OHNE
    pdftotext. True, wenn sie danach im Arbeitsspeicher stehen.

    Fuer das Vorwaermen nach einem Neustart: Was schon einmal gelesen wurde,
    kostet Millisekunden und braucht keine Drosselung."""
    if _im_ram(stamm) is not None:
        return True
    pfad = pdf_pfad(stamm) or os.path.join(EINGANG, stamm + ".pdf")
    return _aus_speicher(stamm, pfad)


class Zeitablauf(Exception):
    """Die Lesegrenze (Restzeit der Frage) reicht nicht fuer pdftotext.
    """


# Darunter lohnt kein pdftotext-Start (wie frist.MIN_PDF; pdfstelle kennt
# frist.py nicht - die Kopie in mkmd-dienst hat es nicht).
MIN_PDF = 5.0
_GRENZE = threading.local()


@contextlib.contextmanager
def lesegrenze(rest):
    """Im Block bekommt pdftotext hoechstens `rest()` Sekunden (Funktion,
    damit die Zeit waehrend des Blocks weiterlaeuft; None = keine Zeit mehr).
    Je Faden (threading.local), verschachtelbar."""
    alt = getattr(_GRENZE, "fn", None)
    _GRENZE.fn = rest
    try:
        yield
    finally:
        _GRENZE.fn = alt


def _restzeit():
    """Restsekunden der aktuellen Lesegrenze; None = keine Grenze."""
    fn = getattr(_GRENZE, "fn", None)
    if fn is None:
        return None
    try:
        r = fn()
    except Exception:
        r = None
    return 0.0 if r is None else max(0.0, float(r))


def seitentexte(stamm):
    """Alle Seiten eines PDFs als Liste. Ein einziger Aufruf je Dokument.

    pdftotext trennt Seiten mit dem Seitenvorschub \\f - damit laesst sich
    die Seitenzahl abzaehlen, ohne je Seite einen eigenen Aufruf zu starten.

    Unter einer Lesegrenze (lesegrenze()) wirft es Zeitablauf, statt zu
    warten - und merkt sich dann NICHTS. Arbeits- und Plattenspeicher
    kommen davor und kosten keine Zeit.
    """
    seiten = _im_ram(stamm)
    if seiten is not None:
        return seiten
    pfad = pdf_pfad(stamm) or os.path.join(EINGANG, stamm + ".pdf")
    if _aus_speicher(stamm, pfad):
        return _im_ram(stamm) or []
    rest = _restzeit()
    if rest is not None and rest < MIN_PDF:
        raise Zeitablauf("Restzeit %.1f s" % rest)
    seiten = []
    stand = _stand(pfad)
    if stand is not None:
        try:
            lauf = subprocess.run(["pdftotext", "-layout", pfad, "-"],
                                  capture_output=True,
                                  timeout=300 if rest is None else min(300.0, rest))
            aus = lauf.stdout.decode("utf-8", "replace")
            seiten = _zerlegen(aus)
            # Festgeschrieben wird nur ein vollstaendiger Lauf an einer Datei,
            # die sich dabei nicht geaendert hat. Ein leeres Ergebnis kann ein
            # voruebergehendes Versagen sein und soll es wieder versuchen.
            if seiten and lauf.returncode == 0 and _stand(pfad) == stand:
                _auf_platte(pfad, aus, stand)
        except subprocess.TimeoutExpired:
            # Unter Lesegrenze: weder [] merken noch festschreiben - das
            #   Dokument ist nicht leer, nur die Zeit war um.
            if rest is not None:
                raise Zeitablauf("pdftotext nach %.1f s abgebrochen" % rest)
            seiten = []
        except Exception:
            seiten = []
    # Auch [] bekommt seinen Stand: Wird die Datei repariert oder taucht sie
    # auf, passt er nicht mehr, und sie wird ohne Neustart neu gelesen.
    _merken(stamm, seiten, pfad, stand)
    return seiten


def hat_textlayer(stamm):
    """Laesst sich in diesem PDF ueberhaupt nach Text suchen?

    Manche Dokumente im Bestand sind gescannt oder als Bild abgelegt. Ihr
    Inhalt steht dann nur im Markdown, das Docling erzeugt hat - im PDF
    selbst gibt es keinen Text, in dem sich eine Belegstelle finden liesse.
    Gemessen: "Testfragen DVS 2290" traegt auf allen sieben
    Seiten nur die Fusszeile "Seite N von 7", und
    "DVS_2213-1_Teil 1_10_2025-WZ" auf 192 Seiten im Schnitt 27 Zeichen.

    Ohne diese Unterscheidung meldet die Fundstellen-Ansicht "Auf dieser
    Seite steht die belegte Stelle nicht" - und das ist dort schlicht
    falsch. Sie steht da, nur nicht maschinenlesbar. Der Leser haelt den
    Beleg fuer erfunden, obwohl er stimmt.

    Schwelle 20 Zeichen je Seite im Schnitt: Eine Seite, die nur eine
    Fusszeile traegt, liegt darunter; jede Seite mit einem einzigen
    Absatz liegt deutlich darueber.
    """
    seiten = [s for s in seitentexte(stamm) if s.strip()]
    if not seiten:
        return False
    return sum(len(s.strip()) for s in seiten) / len(seiten) >= 20


def finde_seite(stamm, zitat, vermutung=None):
    """Auf welcher PDF-Seite steht das Zitat wirklich?

    Gesucht wird mit einem markanten Ausschnitt. Liegt eine Vermutung aus
    der Seitenmarke vor, wird zuerst in ihrer Naehe gesehen - das trifft
    fast immer und spart die Suche ueber das ganze Dokument.

    Liefert (Seitenzahl, gefundener_Ausschnitt) oder (None, None).
    """
    seiten = seitentexte(stamm)
    if not seiten:
        return None, None

    nadel = _glatt(ohne_pruefmarken(zitat))
    if len(nadel) < 20:
        return None, None
    # ein Stueck aus der Mitte ist robuster als der Anfang: Zitatanfaenge
    # werden vom Modell gern veraendert
    kern = nadel[:90] if len(nadel) < 160 else nadel[20:130]

    reihe = range(len(seiten))
    if vermutung:
        nah = [i for i in range(max(0, vermutung - 4), min(len(seiten), vermutung + 4))]
        reihe = nah + [i for i in range(len(seiten)) if i not in set(nah)]

    for i in reihe:
        if kern in _glatt(seiten[i]):
            return i + 1, kern
    # zweiter Anlauf mit einem kuerzeren Stueck
    kurz = kern[:45]
    if len(kurz) >= 20:
        for i in reihe:
            if kurz in _glatt(seiten[i]):
                return i + 1, kurz
    return None, None


def _woerter(pfad, seite):
    """Wortkoordinaten einer Seite (in Punkt), plus Seitengroesse."""
    try:
        xml = subprocess.run(
            ["pdftotext", "-bbox-layout", "-f", str(seite), "-l", str(seite),
             pfad, "-"], capture_output=True, text=True, timeout=120).stdout
    except Exception:
        return [], (612.0, 792.0)
    m = re.search(r'<page width="([\d.]+)" height="([\d.]+)"', xml)
    groesse = (float(m.group(1)), float(m.group(2))) if m else (612.0, 792.0)
    woerter = []
    for w in re.finditer(
            r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" '
            r'yMax="([\d.]+)">(.*?)</word>', xml, re.S):
        woerter.append((float(w.group(1)), float(w.group(2)),
                        float(w.group(3)), float(w.group(4)),
                        html.unescape(w.group(5))))
    return woerter, groesse


def _wortkern(wort):
    """Ein Wort ohne Satzzeichen und Markdown an den Raendern."""
    return re.sub(r"^[\W_]+|[\W_]+$", "", wort)


# So viele Woerter muessen am Stueck passen, sonst gilt die Stelle als nicht gefunden.
_MIN_FOLGE = 3
# Eine Folge braucht mindestens ein Wort dieser Laenge, Fuellwoerter allein zaehlen nicht.
_FACHWORT = 6


def _beste_folge(seite, ziel):
    """(von, bis) der Seitenwoerter, die am laengsten am Stueck zum Zitat passen.

    Kleine Abweichungen werden uebersprungen. None, wenn keine Folge
    von _MIN_FOLGE Woertern (bei kurzem Zitat: alle) mit einem Wort ab
    _FACHWORT Zeichen passt; ein einzelnes Wort geht in den Stichwort-Rueckfall.
    """
    if len(ziel) < 2:
        return None
    beste, bereich = 0, None
    for i, w in enumerate(seite):
        for j, z in enumerate(ziel):
            if w != z or (i and j and seite[i - 1] == ziel[j - 1]):
                continue
            n, a, b, fehl, letzt = 1, i + 1, j + 1, 0, i
            fach = len(w) >= _FACHWORT
            while a < len(seite) and b < len(ziel) and fehl <= 3:
                if seite[a] == ziel[b]:
                    b += 1
                elif seite[a] in ziel[b + 1:b + 3]:
                    b = ziel.index(seite[a], b + 1, b + 3) + 1
                else:
                    a += 1; fehl += 1
                    continue
                fach = fach or len(seite[a]) >= _FACHWORT
                n += 1; letzt = a; a += 1; fehl = 0
            if fach and n > beste:
                beste, bereich = n, (i, letzt)
    return bereich if beste >= min(_MIN_FOLGE, len(ziel)) else None


def kaesten(stamm, seite, zitat):
    """Rechtecke, die das Zitat auf der Seite umschliessen (in Punkt).

    Gesucht wird die laengste Folge von Woertern der Seite, die zum Zitat
    passt. Je Textzeile ein Rechteck - so folgt die Markierung dem Umbruch
    statt einen Block ueber den halben Absatz zu ziehen.
    """
    pfad = pdf_pfad(stamm) or os.path.join(EINGANG, stamm + ".pdf")
    if not os.path.exists(pfad):
        return [], (612.0, 792.0)
    woerter, groesse = _woerter(pfad, seite)
    if not woerter:
        return [], groesse

    ziel = [w for w in (_wortkern(t) for t in
                        _glatt(ohne_pruefmarken(zitat)).split()) if w]
    if not ziel:
        return [], groesse
    seitenwoerter = [_wortkern(_glatt(w[4])) for w in woerter]

    bereich = _beste_folge(seitenwoerter, ziel)
    if bereich is None:
        # STICHWORT-RUECKFALL: Keine Wortfolge gefunden - die
        #   Aussage ist paraphrasiert (das Modell zitiert nicht woertlich).
        #   Dann die markanten Fachbegriffe (ab 6 Zeichen) EINZELN markieren,
        #   wo sie auf der Seite stehen - je Wort eine Box, nicht zeilenweise
        #   (sonst wuerde die halbe Zeile gelb). So leuchtet die relevante
        #   Stelle auf, auch ohne woertliches Zitat. Zitiert das Modell nicht
        #   woertlich, entstehen sonst gar keine gelben Stellen.
        marken = {w for w in ziel if len(w) >= 6}
        boxen = [list(woerter[i][:4]) for i, sw in enumerate(seitenwoerter)
                 if sw in marken][:30]
        if not boxen:
            return [], groesse
        return sorted(boxen, key=lambda r: r[1]), groesse

    treffer = woerter[bereich[0]:bereich[1] + 1]

    # je Zeile ein Rechteck (gleiche Hoehe = gleiche Zeile)
    zeilen = {}
    for x0, y0, x1, y1, _ in treffer:
        schluessel = round(y0, 1)
        naechste = min(zeilen, key=lambda k: abs(k - schluessel), default=None)
        if naechste is not None and abs(naechste - schluessel) < 4:
            schluessel = naechste
        a = zeilen.setdefault(schluessel, [x0, y0, x1, y1])
        a[0] = min(a[0], x0); a[1] = min(a[1], y0)
        a[2] = max(a[2], x1); a[3] = max(a[3], y1)
    return sorted(zeilen.values(), key=lambda r: r[1]), groesse


def seitenbild(stamm, seite, zitat=None, dpi=150):
    """Die Seite als PNG, das Zitat gelb hinterlegt. Liefert Bytes."""
    from PIL import Image, ImageDraw
    import io
    pfad = pdf_pfad(stamm) or os.path.join(EINGANG, stamm + ".pdf")
    if not os.path.exists(pfad):
        return None
    # pdftoppm schreibt mit -singlefile NICHT auf die Standardausgabe,
    # sondern nur in eine Datei. Also ueber eine Zwischendatei.
    import tempfile
    with tempfile.TemporaryDirectory() as ordner:
        ziel = os.path.join(ordner, "seite")
        try:
            subprocess.run(
                ["pdftoppm", "-f", str(seite), "-l", str(seite), "-r", str(dpi),
                 "-png", "-singlefile", pfad, ziel],
                capture_output=True, timeout=300)
        except Exception:
            return None
        if not os.path.exists(ziel + ".png"):
            return None
        bild = Image.open(ziel + ".png").convert("RGB")
        bild.load()

    if zitat:
        rechtecke, (bw, bh) = kaesten(stamm, seite, zitat)
        if rechtecke:
            if bw and bh and (bild.width > bild.height) != (bw > bh):
                bw, bh = bh, bw
            # Punkt -> Bildpunkt. pdftoppm rendert die Seite auf dpi/72.
            sx = bild.width / bw if bw else dpi / 72.0
            sy = bild.height / bh if bh else dpi / 72.0
            schicht = Image.new("RGBA", bild.size, (0, 0, 0, 0))
            stift = ImageDraw.Draw(schicht)
            for x0, y0, x1, y1 in rechtecke:
                stift.rectangle([x0 * sx - 2, y0 * sy - 2, x1 * sx + 2, y1 * sy + 2],
                                fill=(255, 235, 59, 110),
                                outline=(240, 180, 0, 220), width=2)
            bild = Image.alpha_composite(bild.convert("RGBA"), schicht).convert("RGB")

    aus = io.BytesIO()
    bild.save(aus, format="PNG", optimize=True)
    return aus.getvalue()


def seitenzahl(stamm):
    seiten = seitentexte(stamm)
    return len(seiten) if seiten else 0
