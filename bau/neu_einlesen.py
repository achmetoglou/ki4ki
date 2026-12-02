#!/usr/bin/env python3
"""Vorhandene Dokumente eines Bereichs neu einlesen - diesmal MIT Bildern.

Entwurf, Begruendung und Fehlerfaelle: doku/NEU-EINLESEN.md.

NICHT UEBER input/. Der vorhandene "neue Fassung"-Weg
  (pruef_proxy._liegengebliebene_einraeumen) schiebt die alte Archivdatei
  nach loeschen/ - die Loesch-Wache entfernt dann Textfassung, Vektoren,
  Katalogeintrag und Archiv-Original, BEVOR die neue Fassung existiert.

WO DAS LAEUFT: im Container ki4ki-pruef-proxy (Netz zu Docling, mkmd,
  AnythingLLM; API-Schluessel in KI4KI_API_KEY; Bestand lesbar unter
  /daten/bestand). Gestartet ueber bau/neu_einlesen.sh.

      bau/neu_einlesen.sh --bereich kap --trocken
      bau/neu_einlesen.sh --bereich kap --probe 2
"""
import argparse
import fcntl
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import uuid

HIER = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, "/app")          # im Container ki4ki-pruef-proxy
sys.path.insert(0, HIER)
sys.path.insert(0, os.path.join(os.path.dirname(HIER), "pruef-proxy"))
# mkmd-dienst HINTEN anhaengen: dort liegen eigene schluessel.py/pdfstelle.py,
# die die Fassungen des Proxys nicht verdecken sollen.
sys.path.append(os.path.join(os.path.dirname(HIER), "mkmd-dienst"))
import schluessel                    # noqa: E402
import bilder_nachholen              # noqa: E402  (probe_waehlen, besitz_angleichen)
import bildmarke                     # noqa: E402  (Rahmen um Bildbeschreibungen)
import bildbeschreibung              # noqa: E402  (Beschreibungen aus dem Docling-JSON)

DOCLING_KNOTEN = "Docling PDF-Extraktion"
# Der Ausdruck in Ablaufplan 2, wortgleich: JSON nur bei eingeschalteter
# Bildbeschreibung. Jeder andere Ausdruck in to_formats bricht ab.
_JSON_NUR_MIT_BILDERN = ("={{ ((($env.KI4KI_BILDBESCHREIBUNG || 'aus') === 'aus') "
                         "? 'text' : 'json') }}")
PLAN_DATEI = "2_Dateien-in-JSON-umwandeln.json"

# Wortgleich mit belegquelle.OFFICE_ORIGINAL und pruef_proxy._OFFICE_ORIGINAL.
OFFICE_ORIGINAL = (".docx", ".doc", ".odt", ".rtf", ".pptx", ".ppt", ".odp")

# Die neue Fassung muss mindestens so viel Inhalt tragen. Mit
# Bildbeschreibungen wird der Text laenger, nie deutlich kuerzer - ist er
# es doch, hat Docling etwas verloren, und dann bleibt die alte Fassung.
MINDESTANTEIL = 0.9

# Nach so vielen Docling-Aufrufen gibt das Werkzeug die Grafikkarte frei -
# wie "Grafikkarte freigeben" nach einem Durchgang zu 25 Dateien.
GRAFIK_ALLE = 25

PHASEN_ANGEFANGEN = ("hochgeladen", "eingebettet")


class Abbruch(Exception):
    """Der ganze Lauf hoert auf, bevor etwas angefasst wird."""


class Uebersprungen(Exception):
    """Dieses eine Dokument wird nicht getauscht; die alte Fassung bleibt."""


# ---------------------------------------------------------------- Docling
def docling_felder(plan, formeln=False):
    """Die Formularfelder fuer Docling - aus Ablaufplan 2, nicht nachgebaut.

    Eine Wahrheit: Wer die Schwelle oder den Auftrag im Ablaufplan
      aendert, aendert sie hier mit. Ersetzt werden nur die zwei
      n8n-Ausdruecke, die an Schaltern haengen: die Bildbeschreibung wird
      erzwungen (dafuer gibt es das Werkzeug), die Formeln folgen der
      Vorgabe "aus" oder --formeln.
    Jeder ANDERE Ausdruck bricht ab. Ihn zu raten hiesse, still etwas
      anderes an Docling zu schicken als die Aufnahme.
    """
    if isinstance(plan, str):
        try:
            with open(plan, encoding="utf-8") as fh:
                plan = json.load(fh)
        except (OSError, ValueError) as ex:
            raise Abbruch("Ablaufplan 2 nicht lesbar (%s): %s" % (plan, str(ex)[:80]))
    knoten = [k for k in (plan or {}).get("nodes") or []
              if k.get("name") == DOCLING_KNOTEN]
    if len(knoten) != 1:
        raise Abbruch("Ablaufplan 2: Baustein '%s' nicht eindeutig gefunden "
                      "(%d Treffer)" % (DOCLING_KNOTEN, len(knoten)))
    teile = ((knoten[0].get("parameters") or {}).get("bodyParameters")
             or {}).get("parameters") or []
    aus = []
    for t in teile:
        if t.get("parameterType") == "formBinaryData":
            continue
        name = str(t.get("name") or "")
        wert = str(t.get("value") if t.get("value") is not None else "")
        if name == "do_picture_description":
            wert = "true"
        elif name == "to_formats" and wert == _JSON_NUR_MIT_BILDERN:
            # Im Plan haengt das JSON am Schalter (aus -> 'text'). Hier ist die
            # Bildbeschreibung erzwungen, also immer json (Kennzeichnung).
            wert = "json"
        elif name == "do_formula_enrichment":
            wert = "true" if formeln else "false"
        elif wert.startswith("="):
            raise Abbruch("Ablaufplan 2: Feld '%s' ist ein n8n-Ausdruck, den "
                          "das Werkzeug nicht kennt (%s) - nicht geraten"
                          % (name, wert[:60]))
        aus.append((name, wert))
    namen = [n for n, _w in aus]
    for pflicht in ("do_picture_description", "picture_description_area_threshold"):
        if pflicht not in namen:
            raise Abbruch("Ablaufplan 2: Feld '%s' fehlt" % pflicht)
    # Ohne JSON keine Kennzeichnung: Einzeln steht jede Bildbeschreibung
    #   nur dort, im Markdown ist sie Fliesstext. Dann kaemen genau die neu
    #   eingelesenen Beschreibungen UNGERAHMT in den Bestand.
    if ("to_formats", "json") not in aus or ("to_formats", "md") not in aus:
        raise Abbruch("Ablaufplan 2 fragt nicht md UND json ab - ohne JSON "
                      "lassen sich die Bildbeschreibungen nicht kennzeichnen")
    return aus


def docling_text(antwort):
    """Den Markdown-Text aus der Docling-Antwort - oder Uebersprungen."""
    j = antwort or {}
    doc = j.get("document") or {}
    md = doc.get("md_content") or doc.get("text_content") or ""
    status = str(j.get("status") or "")
    if status != "success":
        gruende = "; ".join(str(e.get("error_message") or e)[:80]
                            for e in (j.get("errors") or [])[:3])
        raise Uebersprungen("Docling-Status %r%s" % (status or "ohne",
                                                     (": " + gruende) if gruende else ""))
    if not md.strip():
        raise Uebersprungen("Docling lieferte keinen Text")
    return md


def kennzeichnen(antwort, md):
    """(md, gerahmt, ungerahmt) - Bildbeschreibungen als maschinell erzeugt rahmen.

    Dieselbe Stelle der Kette wie im n8n-Weg ("Docling-Antwort
      auspacken", Abschnitt BILDBESCHREIBUNG KENNZEICHNEN): nach Docling,
      VOR mkmd. Den sichtbaren Hinweis setzt danach mk_md.baue_markdown.
      Gerechnet wird mit den Python-Fassungen, die auch der Handweg nutzt:
      bildbeschreibung.rahmenangaben (JSON lesen) und bildmarke.markieren.
    Anders als der n8n-Weg geht es bei einem Fehler NICHT ungerahmt
      weiter: Dann bleibt die alte Fassung, die hat gar keine
      Beschreibungen. ungerahmt zaehlt wie dort, was nicht wiederzufinden war.
    """
    try:
        # Mit Nummer und Seite aus dem JSON - wie im n8n-Weg und im Handweg.
        return bildmarke.markieren(md, bildbeschreibung.rahmenangaben(antwort or {}))
    except Exception as ex:
        raise Uebersprungen("Bildbeschreibungen nicht einrahmbar (%s)" % str(ex)[:80])


# ---------------------------------------------------------------- Kopf
_MERKMALE = (("Dokumenttyp", "document_type"), ("Sprache", "language"),
             ("Domain", "domain"), ("Subdomain", "subdomain"),
             ("Kategorie (Vorgabe)", "kategorie_vorgabe"),
             ("Themen (Vorgabe)", "themen_vorgabe"))
_LISTEN = (("Tags", "tags"), ("Keywords", "keywords"), ("Methoden", "methods"))
_KURZ = "Kurzfassung (Aufnahme)"
_INHALT = "\n## Inhalt\n"


def kopf_lesen(text):
    """(tagging, inhalt) aus einer Markdown-Datei, die mk_md gebaut hat.

    Die genaue Umkehrung von mk_md.baue_markdown(): Was dort aus dem
    tagging-dict geschrieben wird, kommt hier wortgleich zurueck. Damit
    bekommt die neue Fassung DENSELBEN Kopf - ohne dass ein Modell das
    Dokument neu verschlagwortet.

    Getrennt wird an der ERSTEN Zeile '## Inhalt'. Der Kopf steht immer
      davor; eine gleichlautende Ueberschrift im Dokument selbst steht
      dahinter und gehoert zum Inhalt.
    """
    t = str(text or "")
    i = t.find(_INHALT)
    if i < 0:
        raise Uebersprungen("Kopf der alten Fassung nicht lesbar (kein '## Inhalt')")
    kopf, inhalt = t[:i], t[i + len(_INHALT):]
    if inhalt.startswith("\n"):
        inhalt = inhalt[1:]
    tagging = {}
    abschnitte = kopf.split("\n## ")
    for zeile in abschnitte[0].split("\n"):
        for wort, schl in _MERKMALE:
            if zeile.startswith(wort + ": "):
                tagging[schl] = zeile[len(wort) + 2:]
    for ab in abschnitte[1:]:
        titel, _, rumpf = ab.partition("\n")
        titel = titel.strip()
        for wort, schl in _LISTEN:
            if titel == wort:
                tagging[schl] = [z[2:] for z in rumpf.split("\n")
                                 if z.startswith("- ")]
        if titel == _KURZ:
            tagging["summary"] = rumpf.strip("\n")
    return tagging, inhalt


# ---------------------------------------------------------------- Bestand
def _ablage(wurzel, bereich):
    """Der AnythingLLM-Ordner des Bereichs - dieselbe Regel wie in
    Ablaufplan 1 ("Bereiche einlesen"): 'ablage' aus bereich.json, sonst
    der Bereichsname."""
    try:
        with open(os.path.join(wurzel, bereich, "bereich.json"),
                  encoding="utf-8") as fh:
            return (json.load(fh) or {}).get("ablage") or bereich
    except Exception:
        return bereich


def _fassungen(bestand, ablage, abdruck):
    """Alle Textfassungen dieses Abdrucks im Ablageordner, als docpath."""
    ordner = os.path.join(bestand, ablage)
    try:
        namen = sorted(os.listdir(ordner))
    except OSError:
        return []
    return ["%s/%s" % (ablage, d) for d in namen
            if d.endswith(".json") and schluessel.abdruck_finden(
                schluessel.ohne_uuid(d), {abdruck: 1}) == abdruck]


def kandidaten(wurzel, bereich, bestand, ablage):
    """Welche Dokumente neu eingelesen werden koennen - und welche nicht.

    Liefert (dokumente, uebersprungen). Ein Dokument kommt in Frage, wenn
    es im Archiv liegt, ueber Docling laeuft und eine Textfassung im
    Bestand hat.

    Office-Regel wie belegquelle.original_zu: Liegt neben einer PDF das
      gleichnamige Word-/PowerPoint-Original, ist die PDF kein eigenes
      Dokument. Sie ist aber genau die Datei, die Ablaufplan 2 an Docling
      gab (office-dienst schreibt sie mit X-Ziel ins Archiv) - also geht
      SIE an Docling, und Schluessel und Abdruck kommen vom Original.
    """
    archiv = os.path.join(wurzel, bereich, "archiv")
    gefunden = []
    for ordner, unter, dateien in os.walk(archiv):
        unter[:] = sorted(u for u in unter if not u.startswith("."))
        for d in sorted(dateien):
            if d.startswith(".") or d.startswith("~$"):
                continue
            gefunden.append(os.path.relpath(os.path.join(ordner, d), archiv)
                            .replace(os.sep, "/"))
    doks, weg = [], []
    for rest in gefunden:
        voll = os.path.join(archiv, rest)
        stamm, endung = os.path.splitext(rest)
        e = endung.lower()
        if e == ".pdf":
            if any(os.path.isfile(os.path.join(archiv, rest[:-4] + o))
                   for o in OFFICE_ORIGINAL):
                continue                       # Belegquelle eines Originals
            quelle = voll
        elif e in OFFICE_ORIGINAL:
            quelle = os.path.join(archiv, stamm + ".pdf")
            if not os.path.isfile(quelle):
                weg.append((rest, "keine Archiv-PDF zum Office-Original"))
                continue
        else:
            weg.append((rest, "ohne Bildweg (%s)" % (e or "ohne Endung")))
            continue
        try:
            sl = schluessel.schluessel(bereich, rest)
            abd = schluessel.fingerabdruck(schluessel.kennpfad(bereich, rest))
        except ValueError as ex:
            weg.append((rest, "kein Schluessel (%s)" % str(ex)[:60]))
            continue
        doks.append({"rest": rest, "schluessel": sl, "abdruck": abd,
                     "quelle": quelle,
                     "quelle_bytes": os.path.getsize(quelle)})
    # Textfassungen je Abdruck - EIN Durchgang durch den Ablageordner.
    index = {d["abdruck"]: d for d in doks}
    im_bestand = {}
    try:
        namen = sorted(os.listdir(os.path.join(bestand, ablage)))
    except OSError:
        namen = []
    for n in namen:
        if not n.endswith(".json"):
            continue
        a = schluessel.abdruck_finden(schluessel.ohne_uuid(n), index)
        if a:
            im_bestand.setdefault(a, []).append("%s/%s" % (ablage, n))
    raus = []
    for d in doks:
        alt = im_bestand.get(d["abdruck"]) or []
        if not alt:
            weg.append((d["rest"], "nicht im Bestand"))
            continue
        d["alt"] = alt
        raus.append(d)
    return raus, weg


def _text_von(bestand, docpath):
    with open(os.path.join(bestand, docpath), encoding="utf-8") as fh:
        return (json.load(fh) or {}).get("pageContent") or ""


# ---------------------------------------------------------------- Zustand
class Zustand:
    """Die Zustandsdatei eines Bereichs - nach JEDEM Schritt geschrieben."""

    def __init__(self, ordner, bereich, schreiben=True):
        self.datei = os.path.join(ordner, bereich + ".json")
        self.schreiben = schreiben
        self.daten = {"bereich": bereich, "dokumente": {}}
        try:
            with open(self.datei, encoding="utf-8") as fh:
                self.daten = json.load(fh)
        except FileNotFoundError:
            pass
        self.daten.setdefault("dokumente", {})

    def von(self, abdruck):
        return self.daten["dokumente"].get(abdruck) or {}

    def setzen(self, abdruck, **werte):
        e = self.daten["dokumente"].setdefault(abdruck, {})
        e.update(werte)
        e["zeit"] = time.strftime("%Y-%m-%d %H:%M:%S")
        if not self.schreiben:
            return
        os.makedirs(os.path.dirname(self.datei), exist_ok=True)
        tmp = self.datei + ".neu"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.daten, fh, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, self.datei)


# ---------------------------------------------------------------- Tausch
def _im_eingang(wurzel):
    """Gibt es irgendwo eine sichtbare Datei in <bereich>/input/?
    Dieselbe Sicht wie die Aufnahme: versteckte Dateien und Ordner zaehlen
    nicht."""
    try:
        bereiche = sorted(os.listdir(wurzel))
    except OSError:
        return None
    for b in bereiche:
        eingang = os.path.join(wurzel, b, "input")
        for ordner, unter, dateien in os.walk(eingang):
            unter[:] = [u for u in unter if not u.startswith(".")]
            for d in dateien:
                if not d.startswith("."):
                    return os.path.join(ordner, d)
    return None


def _spiegeln(md_ablage, dateiname, text, besitzer_von):
    """Die Markdown-Fassung neben der Aufnahme (Ablaufplan 1, "Markdown
    speichern") erneuern. Fehlt der Ordner, gibt es den Spiegel nicht."""
    if not md_ablage or not os.path.isdir(md_ablage):
        return False
    ziel = os.path.join(md_ablage, dateiname)
    tmp = ziel + ".neu"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, ziel)
    bilder_nachholen.besitz_angleichen(ziel, besitzer_von)
    return True


def rahmen_vollstaendig(text):
    """Stehen die Rahmen der Bildbeschreibungen paarweise und geschlossen?
    """
    offen = False
    text = text or ""
    for m in re.finditer(re.escape(bildmarke.KOPF) + "|" + re.escape(bildmarke.ENDE), text):
        if m.group(0) == bildmarke.KOPF:
            if offen or not bildmarke.ANFANG_MUSTER.match(text, m.start()):
                return False
            offen = True
        else:
            if not offen:
                return False
            offen = False
    return not offen


def _sicherung_pruefen(sicherung, gelesen):
    """Die Sicherung darf in keinem Ordner liegen, den jemand mitliest.

    Bestand (Wortverzeichnis, Proxy-Bestand), Dokumente (Aufnahme,
      Einraeumen, Loesch-Wache) und Markdown-Spiegel werden rekursiv
      gelesen. Eine gesicherte alte Fassung dort waere ein zweites Dokument.
    """
    s = os.path.realpath(sicherung)
    for g in gelesen:
        if not g:
            continue
        r = os.path.realpath(g)
        if s == r or s.startswith(r + os.sep):
            raise Abbruch("Sicherungsordner %s liegt in einem gelesenen Ordner (%s)"
                          % (sicherung, g))


def _sichern(ctx, dok, docpaths, ersetzt_durch):
    """Die alten Textfassungen kopieren, BEVOR sie entfernt werden.

    Ziel: <sicherung>/<datum>/<bereich>/<datei>.json plus eine Zeile je
    Fassung in sicherung.jsonl (docpath, Abdruck, Bereich, ob eingebettet,
    wodurch ersetzt). Ein zweiter Versuch am selben Tag schreibt nichts
    doppelt. Scheitert etwas, wird geworfen - dann wird nichts entfernt.
    """
    ordner = os.path.join(ctx["sicherung"], time.strftime("%Y-%m-%d"), ctx["bereich"])
    os.makedirs(ordner, exist_ok=True)
    meta = os.path.join(ordner, "sicherung.jsonl")
    schon = set()
    if os.path.exists(meta):
        with open(meta, encoding="utf-8") as fh:
            schon = {json.loads(z).get("docpath") for z in fh if z.strip()}
    raus = []
    for dp in docpaths:
        quelle = os.path.join(ctx["bestand"], dp)
        ziel = os.path.join(ordner, os.path.basename(dp))
        with open(quelle, "rb") as fh:
            roh = fh.read()
        vorhanden = b""
        if os.path.exists(ziel):
            with open(ziel, "rb") as fh:
                vorhanden = fh.read()
        if vorhanden != roh:
            with open(ziel + ".neu", "wb") as fh:
                fh.write(roh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(ziel + ".neu", ziel)
        if dp not in schon:
            with open(meta, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "docpath": dp, "datei": ziel, "abdruck": dok["abdruck"],
                    "schluessel": dok["schluessel"], "bereich": ctx["bereich"],
                    "eingebettet": dp in ctx["im_bereich"],
                    "ersetzt_durch": ersetzt_durch, "bytes": len(roh),
                    "zeit": time.strftime("%Y-%m-%d %H:%M:%S")},
                    ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        raus.append(ziel)
    _ordner_sync(ordner)
    return raus


def _ordner_sync(ordner):
    fd = os.open(ordner, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sicherung_finden(sicherung, bereich, abdruck, tag=None):
    """Die zuletzt gesicherte Fassung dieses Dokuments - bevorzugt eine,
    die eingebettet war. None, wenn es keine gibt.

    tag (JJJJ-MM-TT, --zurueck-auf): nur Sicherungen dieses Tages, und davon
    die FRUEHESTE (bevorzugt eingebettet) - also die Fassung, die zu Beginn
    dieses Tages im Bestand stand. Ohne tag holte ein zweites --zurueck nach
    zwei Laeufen Fassung 1 statt des Originals (Code-Pruefer H3)."""
    treffer = []
    try:
        tage = sorted(os.listdir(sicherung))
    except OSError:
        return None
    if tag is not None:
        tage = [t for t in tage if t == tag]
    for tagordner in tage:
        meta = os.path.join(sicherung, tagordner, bereich, "sicherung.jsonl")
        if not os.path.exists(meta):
            continue
        with open(meta, encoding="utf-8") as fh:
            for z in fh:
                if not z.strip():
                    continue
                m = json.loads(z)
                if m.get("abdruck") == abdruck and os.path.exists(m.get("datei") or ""):
                    treffer.append(m)
    if not treffer:
        return None
    if tag is not None:
        treffer.sort(key=lambda m: (not m.get("eingebettet"), m.get("zeit") or ""))
        return treffer[0]
    treffer.sort(key=lambda m: (bool(m.get("eingebettet")), m.get("zeit") or ""))
    return treffer[-1]


def tauschen(dok, dienste, zustand, ctx):
    """Ein Dokument von seiner aktuellen Phase bis 'fertig' bringen.

    Phasen: (offen|fehler) -> hochgeladen -> eingebettet -> fertig.
    Jede Phase steht in der Zustandsdatei, BEVOR die naechste beginnt.
    """
    abd = dok["abdruck"]
    slug, bestand, ablage = ctx["slug"], ctx["bestand"], ctx["ablage"]
    e = zustand.von(abd)
    phase = e.get("phase")

    if phase not in PHASEN_ANGEFANGEN:
        alt = _fassungen(bestand, ablage, abd)
        if not alt:
            raise Uebersprungen("keine Textfassung mehr im Bestand")
        fremd = sorted({s for a in alt for s in ctx["fremd"].get(a, ())})
        if fremd:
            raise Uebersprungen("alte Fassung auch in Bereich %s eingebettet"
                                % ", ".join(fremd))
        eingebettet = [a for a in alt if a in ctx["im_bereich"]]
        lesen = eingebettet[0] if eingebettet else alt[0]
        tagging, inhalt_alt = kopf_lesen(_text_von(bestand, lesen))
        with open(dok["quelle"], "rb") as fh:
            roh = fh.read()
        ctx["docling_aufrufe"] += 1
        antwort = dienste.docling(roh, os.path.basename(dok["quelle"]), ctx["felder"])
        md, gerahmt, ungerahmt = kennzeichnen(antwort, docling_text(antwort))
        basis = dok["schluessel"].rsplit(".", 1)[0]
        fertig_md = dienste.markdown(md, basis, tagging)
        text = fertig_md.get("markdown") or ""
        dateiname = fertig_md.get("dateiname") or (basis + ".md")
        _t, inhalt_neu = kopf_lesen(text)
        if len(inhalt_neu.strip()) < ctx["mindestanteil"] * len(inhalt_alt.strip()):
            raise Uebersprungen(
                "neue Fassung kuerzer als die alte (%d statt %d Zeichen Inhalt)"
                % (len(inhalt_neu.strip()), len(inhalt_alt.strip())))
        if not rahmen_vollstaendig(text):
            raise Uebersprungen("Rahmen der Bildbeschreibungen nicht paarweise "
                                "geschlossen - bildmarke.entfernen verschluckte "
                                "sonst den Rest des Textes")
        neu = dienste.hochladen(ablage, dateiname, text)
        if not neu:
            raise Uebersprungen("Upload lieferte keine Textfassung")
        zustand.setzen(abd, phase="hochgeladen", neu=neu, dateiname=dateiname,
                       alt=alt, grund="", art="neu", bilder_gerahmt=gerahmt,
                       bilder_ungerahmt=ungerahmt)
        e = zustand.von(abd)
        phase = "hochgeladen"

    neu = e["neu"]
    if phase == "hochgeladen":
        if neu not in dienste.bereich_dokumente(slug):
            if not os.path.exists(os.path.join(bestand, neu)):
                zustand.setzen(abd, phase="fehler",
                               grund="neue Textfassung fehlt im Bestand")
                raise Uebersprungen("neue Textfassung fehlt im Bestand")
            docs = dienste.einbetten(slug, adds=[neu])
            if neu not in docs:
                # Rueckbau: die neue wieder weg, die alte steht unveraendert.
                dienste.entfernen([neu])
                if os.path.exists(os.path.join(bestand, neu)):
                    zustand.setzen(abd, grund="nicht eingebettet, Rueckbau "
                                   "gescheitert - naechster Lauf versucht es erneut")
                    raise RuntimeError("nicht eingebettet, Rueckbau gescheitert")
                zustand.setzen(abd, phase="fehler", neu=None,
                               grund="AnythingLLM hat die neue Fassung nicht "
                               "eingebettet - zurueckgebaut, alte bleibt")
                raise Uebersprungen("nicht eingebettet - zurueckgebaut")
        zustand.setzen(abd, phase="eingebettet", grund="")
        phase = "eingebettet"

    # phase == "eingebettet": erst JETZT die alte(n) austragen.
    alt = [a for a in _fassungen(bestand, ablage, abd) if a != neu]
    fremd = sorted({s for a in alt for s in ctx["fremd"].get(a, ())})
    if fremd:
        zustand.setzen(abd, grund="alte Fassung auch in Bereich %s eingebettet "
                       "- nicht ausgetragen" % ", ".join(fremd))
        raise RuntimeError("alte Fassung auch in %s" % ", ".join(fremd))
    if alt:
        gesichert = _sichern(ctx, dok, alt, neu)
        zustand.setzen(abd, sicherung=sorted(set((e.get("sicherung") or []) + gesichert)))
        docs = dienste.einbetten(slug, deletes=alt)
        haengt = [a for a in alt if a in docs]
        if haengt:
            raise RuntimeError("alte Fassung nicht ausgetragen: %s" % haengt[0])
        dienste.entfernen(alt)
        geblieben = [a for a in alt if os.path.exists(os.path.join(bestand, a))]
        if geblieben:
            raise RuntimeError("AnythingLLM hat %d alte Textfassung(en) nicht "
                               "entfernt" % len(geblieben))
    try:
        _spiegeln(ctx["md_ablage"], e.get("dateiname") or "",
                  _text_von(bestand, neu), ctx["md_ablage"])
    except Exception as ex:
        print("  Hinweis: Markdown-Spiegel nicht erneuert (%s)" % str(ex)[:80],
              file=sys.stderr, flush=True)
    zustand.setzen(abd, phase="zurueck" if e.get("art") == "zurueck" else "fertig",
                   grund="")


def zurueckholen(dok, dienste, zustand, ctx):
    """--zurueck: die gesicherte Fassung wieder hochladen, einbetten, die
    aktuelle austragen. Dieselben Schutzpruefungen wie beim Tausch - die
    aktuelle Fassung wird dabei selbst gesichert."""
    abd = dok["abdruck"]
    e = zustand.von(abd)
    if e.get("phase") in PHASEN_ANGEFANGEN:
        return tauschen(dok, dienste, zustand, ctx)
    tag = ctx.get("zurueck_auf")
    m = sicherung_finden(ctx["sicherung"], ctx["bereich"], abd, tag=tag)
    if not m:
        raise Uebersprungen("keine Sicherung zu diesem Dokument"
                            + (" vom %s" % tag if tag else ""))
    aktuell = _fassungen(ctx["bestand"], ctx["ablage"], abd)
    fremd = sorted({s for a in aktuell for s in ctx["fremd"].get(a, ())})
    if fremd:
        raise Uebersprungen("aktuelle Fassung auch in Bereich %s eingebettet"
                            % ", ".join(fremd))
    with open(m["datei"], encoding="utf-8") as fh:
        text = (json.load(fh) or {}).get("pageContent") or ""
    if not text.strip():
        raise Uebersprungen("die Sicherung enthaelt keinen Text")
    if not rahmen_vollstaendig(text):
        raise Uebersprungen("Rahmen in der Sicherung nicht paarweise geschlossen")
    dateiname = e.get("dateiname") or (dok["schluessel"].rsplit(".", 1)[0] + ".md")
    neu = dienste.hochladen(ctx["ablage"], dateiname, text)
    if not neu:
        raise Uebersprungen("Upload lieferte keine Textfassung")
    zustand.setzen(abd, phase="hochgeladen", art="zurueck", neu=neu,
                   dateiname=dateiname, alt=aktuell, grund="",
                   zurueck_aus=m["datei"])
    return tauschen(dok, dienste, zustand, ctx)


# ---------------------------------------------------------------- Auswahl
def _aufloesen(doks, dokumente):
    """--zurueck: Schluessel, Abdruck oder Pfad -> Kandidat (wie --dokument)."""
    index = {d["abdruck"]: d for d in doks}
    gewaehlt = []
    for roh in dokumente:
        t = str(roh).strip()
        if t.startswith("archiv/"):
            t = t[len("archiv/"):]
        treffer = [d for d in doks if t in (d["rest"], d["schluessel"],
                                            d["schluessel"].rsplit(".", 1)[0])]
        if not treffer:
            a = schluessel.abdruck_finden(t, index)
            treffer = [index[a]] if a else []
        if not treffer:
            raise Abbruch("Dokument nicht unter den Kandidaten: %r" % roh)
        for d in treffer:
            if d not in gewaehlt:
                gewaehlt.append(d)
    return gewaehlt


def _waehlen(doks, zustand, probe, dokumente, fehler_wiederholen):
    if dokumente:
        index = {d["abdruck"]: d for d in doks}
        gewaehlt = []
        for roh in dokumente:
            t = str(roh).strip()
            if t.startswith("archiv/"):
                t = t[len("archiv/"):]
            treffer = [d for d in doks if t in (d["rest"], d["schluessel"],
                                                d["schluessel"].rsplit(".", 1)[0])]
            if not treffer:
                a = schluessel.abdruck_finden(t, index)
                treffer = [index[a]] if a else []
            if not treffer:
                raise Abbruch("Dokument nicht unter den Kandidaten: %r" % roh)
            for d in treffer:
                if d not in gewaehlt:
                    gewaehlt.append(d)
        return [d for d in gewaehlt if zustand.von(d["abdruck"]).get("phase") != "fertig"]
    angefangen = [d for d in doks
                  if zustand.von(d["abdruck"]).get("phase") in PHASEN_ANGEFANGEN]
    offen = []
    for d in doks:
        ph = zustand.von(d["abdruck"]).get("phase")
        if ph in PHASEN_ANGEFANGEN or ph in ("fertig", "zurueck"):
            continue
        if ph == "fehler" and not fehler_wiederholen:
            continue
        offen.append(d)
    if probe:
        nach_pfad = {d["quelle"]: d for d in offen}
        offen = [nach_pfad[p] for p in
                 bilder_nachholen.probe_waehlen(list(nach_pfad), probe)]
    return angefangen + offen


def _wortverzeichnis_bauen():
    import wortverzeichnis           # /app im Container
    wortverzeichnis.bauen()


# ---------------------------------------------------------------- Lauf
def lauf(wurzel, bereich, bestand, zustand_ordner, dienste, plan,
         md_ablage=None, probe=0, dokumente=None, trocken=False,
         fehler_wiederholen=False, mindestanteil=MINDESTANTEIL, formeln=False,
         trotz_eingang=False, wortverzeichnis=None, laut=True,
         sicherung_ordner=None, zurueck=None, zurueck_auf=None):
    """Der Lauf. Gibt einen Bericht als dict zurueck; Abbruch vor jedem Eingriff."""
    if zurueck_auf is not None:
        if not zurueck:
            raise Abbruch("--zurueck-auf nur zusammen mit --zurueck")
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(zurueck_auf)):
            raise Abbruch("--zurueck-auf erwartet JJJJ-MM-TT (ist %r)" % zurueck_auf)
    def sag(text):
        if laut:
            print(text, flush=True)

    felder = docling_felder(plan, formeln=formeln)
    sicherung_ordner = sicherung_ordner or os.path.join(
        os.path.dirname(os.path.abspath(zustand_ordner)), "neueinlesen-sicherung")
    _sicherung_pruefen(sicherung_ordner, (bestand, wurzel, md_ablage))
    if not os.path.isdir(os.path.join(wurzel, bereich, "archiv")):
        raise Abbruch("Bereich %r hat kein archiv/ unter %s" % (bereich, wurzel))
    belegt = _im_eingang(wurzel)
    if belegt and not trotz_eingang:
        raise Abbruch("Im Eingang liegt eine Datei (%s). Erst die Aufnahme "
                      "durchlaufen lassen - oder --trotz-eingang."
                      % os.path.relpath(belegt, wurzel))

    sperre = None
    if not trocken:
        os.makedirs(zustand_ordner, exist_ok=True)
        sperre = open(os.path.join(zustand_ordner, bereich + ".lock"), "w")
        try:
            fcntl.flock(sperre, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sperre.close()
            raise Abbruch("Fuer Bereich %r laeuft schon ein Neu-Einlesen" % bereich)
    try:
        return _lauf_gesperrt(wurzel, bereich, bestand, zustand_ordner, dienste,
                              felder, md_ablage, probe, dokumente, trocken,
                              fehler_wiederholen, mindestanteil, wortverzeichnis,
                              sag, sicherung_ordner, zurueck or [], zurueck_auf)
    finally:
        if sperre is not None:
            fcntl.flock(sperre, fcntl.LOCK_UN)
            sperre.close()


def _lauf_gesperrt(wurzel, bereich, bestand, zustand_ordner, dienste, felder,
                   md_ablage, probe, dokumente, trocken, fehler_wiederholen,
                   mindestanteil, wortverzeichnis, sag, sicherung_ordner,
                   zurueck, zurueck_auf=None):
    ablage = _ablage(wurzel, bereich)
    slug = bereich
    doks, weg = kandidaten(wurzel, bereich, bestand, ablage)
    im_bereich = set(dienste.bereich_dokumente(slug))
    fremd = {}
    for s in dienste.bereiche():
        if s == slug:
            continue
        for dp in dienste.bereich_dokumente(s):
            fremd.setdefault(dp, set()).add(s)
    zustand = Zustand(zustand_ordner, bereich, schreiben=not trocken)
    if zurueck:
        auswahl = _aufloesen(doks, zurueck)
    else:
        auswahl = _waehlen(doks, zustand, probe, dokumente, fehler_wiederholen)
    schwelle = dict(felder).get("picture_description_area_threshold")
    bericht = {"kandidaten": len(doks), "ausgewaehlt": len(auswahl),
               "uebersprungen": weg, "fertig": 0, "fehler": 0,
               "fehlerliste": [], "sekunden": 0.0, "ohne_kopf": 0,
               "schwelle": schwelle, "ablage": ablage,
               "bilder_gerahmt": 0, "bilder_ungerahmt": 0, "zurueck": 0,
               "sicherung_bytes": sum(os.path.getsize(os.path.join(bestand, a))
                                      for d in auswahl for a in d.get("alt") or []
                                      if os.path.exists(os.path.join(bestand, a)))}
    sag("Bereich %s (Ablage %s): %d Kandidaten, %d ausgewaehlt, %d uebersprungen. "
        "Bildschwelle %s." % (bereich, ablage, len(doks), len(auswahl),
                              len(weg), schwelle))

    if trocken and zurueck:
        for d in auswahl:
            if not sicherung_finden(sicherung_ordner, bereich, d["abdruck"], tag=zurueck_auf):
                bericht["fehlerliste"].append((d["schluessel"], "keine Sicherung"))
        sag("Trockenlauf: nichts zurueckgeholt.")
        return bericht
    if trocken:
        for d in auswahl:
            try:
                alt = d.get("alt") or []
                kopf_lesen(_text_von(bestand, alt[0]))
            except Exception as ex:
                bericht["ohne_kopf"] += 1
                bericht["fehlerliste"].append((d["schluessel"], str(ex)[:120]))
        sag("Trockenlauf: nichts gewandelt, nichts hochgeladen, nichts geschrieben.")
        return bericht

    ctx = {"slug": slug, "bestand": bestand, "ablage": ablage,
           "felder": felder, "mindestanteil": mindestanteil,
           "md_ablage": md_ablage, "im_bereich": im_bereich, "fremd": fremd,
           "docling_aufrufe": 0, "sicherung": sicherung_ordner,
           "bereich": bereich, "zurueck_auf": zurueck_auf}
    try:
        for nr, d in enumerate(auswahl, 1):
            begonnen = time.time()
            try:
                (zurueckholen if zurueck else tauschen)(d, dienste, zustand, ctx)
                dauer = time.time() - begonnen
                if zustand.von(d["abdruck"]).get("phase") == "zurueck":
                    bericht["zurueck"] += 1
                    sag("  [%d/%d] zurueckgeholt  %s" % (nr, len(auswahl), d["schluessel"]))
                    continue
                bericht["fertig"] += 1
                bericht["sekunden"] += dauer
                ez = zustand.von(d["abdruck"])
                bericht["bilder_gerahmt"] += int(ez.get("bilder_gerahmt") or 0)
                bericht["bilder_ungerahmt"] += int(ez.get("bilder_ungerahmt") or 0)
                zustand.setzen(d["abdruck"], sekunden=round(dauer, 1),
                               rest=d["rest"], schluessel=d["schluessel"],
                               quelle_bytes=d["quelle_bytes"])
                sag("  [%d/%d] fertig   %.0f s  %d Bilder gerahmt%s  %s"
                    % (nr, len(auswahl), dauer, int(ez.get("bilder_gerahmt") or 0),
                       (", %d NICHT wiedergefunden" % ez["bilder_ungerahmt"])
                       if ez.get("bilder_ungerahmt") else "", d["schluessel"]))
            except Uebersprungen as ex:
                bericht["fehler"] += 1
                bericht["fehlerliste"].append((d["schluessel"], str(ex)))
                ph = zustand.von(d["abdruck"]).get("phase")
                zustand.setzen(d["abdruck"],
                               phase="fehler" if ph not in PHASEN_ANGEFANGEN else ph,
                               grund=str(ex)[:300], rest=d["rest"],
                               schluessel=d["schluessel"],
                               quelle_bytes=d["quelle_bytes"])
                sag("  [%d/%d] alte Fassung bleibt: %s  %s"
                    % (nr, len(auswahl), ex, d["schluessel"]))
            except Exception as ex:
                # Nach dem Upload: Phase bleibt, der naechste Lauf setzt fort.
                bericht["fehler"] += 1
                bericht["fehlerliste"].append((d["schluessel"], str(ex)[:200]))
                ph = zustand.von(d["abdruck"]).get("phase")
                zustand.setzen(d["abdruck"],
                               phase=ph if ph in PHASEN_ANGEFANGEN else "fehler",
                               grund=str(ex)[:300], rest=d["rest"],
                               schluessel=d["schluessel"],
                               quelle_bytes=d["quelle_bytes"])
                sag("  [%d/%d] FEHLER (%s): %s  %s"
                    % (nr, len(auswahl), ph or "offen", str(ex)[:160],
                       d["schluessel"]))
            if ctx["docling_aufrufe"] and ctx["docling_aufrufe"] % GRAFIK_ALLE == 0:
                _grafik_frei(dienste)
    finally:
        if ctx["docling_aufrufe"]:
            _grafik_frei(dienste)
        if bericht["fertig"] or bericht["zurueck"]:
            try:
                (wortverzeichnis or _wortverzeichnis_bauen)()
                bericht["wortverzeichnis"] = True
            except Exception as ex:
                bericht["wortverzeichnis"] = False
                print("  Wortverzeichnis nicht neu gebaut (%s) - von Hand: "
                      "python3 /app/wortverzeichnis.py bauen" % str(ex)[:80],
                      file=sys.stderr, flush=True)
    bericht["offen"] = sum(1 for d in doks
                           if zustand.von(d["abdruck"]).get("phase")
                           not in ("fertig", "zurueck"))
    return bericht


def _grafik_frei(dienste):
    try:
        dienste.grafik_frei()
    except Exception:
        pass


# ---------------------------------------------------------------- Netz
def _mehrteilig(felder, dateifeld, dateiname, inhalt, art):
    grenze = "----ki4kiNeuEinlesen%s" % uuid.uuid4().hex
    teile = []
    for name, wert in felder:
        teile.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n"
                      % (grenze, name)).encode() + str(wert).encode("utf-8") + b"\r\n")
    teile.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; "
                  "filename=\"%s\"\r\nContent-Type: %s\r\n\r\n"
                  % (grenze, dateifeld, dateiname.replace('"', "_"), art))
                 .encode("utf-8"))
    teile.append(inhalt)
    teile.append(("\r\n--%s--\r\n" % grenze).encode())
    return b"".join(teile), "multipart/form-data; boundary=%s" % grenze


class Netz:
    """Die echten Dienste im Docker-Netz. Der API-Schluessel wird nie ausgegeben."""

    def __init__(self, ziel, api_schluessel, docling, mkmd):
        self.ziel = ziel.rstrip("/")
        self._schluessel = api_schluessel
        self.docling_url = docling.rstrip("/")
        self.mkmd = mkmd.rstrip("/")

    def _ruf(self, url, methode="GET", daten=None, roh=None, art=None,
             mit_schluessel=True, zeitgrenze=120):
        if daten is not None:
            roh = json.dumps(daten).encode("utf-8")
            art = "application/json"
        req = urllib.request.Request(url, data=roh, method=methode)
        if art:
            req.add_header("Content-Type", art)
        if mit_schluessel:
            req.add_header("Authorization", "Bearer " + self._schluessel)
        with urllib.request.urlopen(req, timeout=zeitgrenze) as r:
            leib = r.read()
        return json.loads(leib) if leib else {}

    def docling(self, roh, dateiname, felder):
        leib, art = _mehrteilig(felder, "files", dateiname, roh, "application/pdf")
        return self._ruf(self.docling_url + "/v1/convert/file", "POST", roh=leib,
                         art=art, mit_schluessel=False, zeitgrenze=3600)

    def grafik_frei(self):
        self._ruf(self.docling_url + "/v1/clear/converters", mit_schluessel=False)

    def markdown(self, rohtext, basisname, tagging):
        return self._ruf(self.mkmd + "/markdown", "POST",
                         daten={"rohtext": rohtext, "basisname": basisname,
                                "tagging": tagging},
                         mit_schluessel=False, zeitgrenze=300)

    def hochladen(self, ablage, dateiname, text):
        leib, art = _mehrteilig([], "file", dateiname, text.encode("utf-8"),
                                "text/markdown")
        a = self._ruf(self.ziel + "/api/v1/document/upload/"
                      + urllib.parse.quote(ablage, safe=""), "POST",
                      roh=leib, art=art, zeitgrenze=1800)
        docs = a.get("documents") or []
        if not a.get("success") or not docs:
            raise Uebersprungen("Upload abgelehnt: %s" % str(a.get("error"))[:120])
        return docs[0].get("location")

    @staticmethod
    def _docpaths(antwort):
        w = (antwort or {}).get("workspace")
        w = (w[0] if isinstance(w, list) and w else w) or {}
        if "documents" not in w:
            return None
        return [d.get("docpath") for d in (w.get("documents") or []) if d.get("docpath")]

    def einbetten(self, slug, adds=(), deletes=()):
        a = self._ruf(self.ziel + "/api/v1/workspace/%s/update-embeddings"
                      % urllib.parse.quote(slug, safe=""), "POST",
                      daten={"adds": list(adds), "deletes": list(deletes)},
                      zeitgrenze=1800)
        docs = self._docpaths(a)
        return docs if docs is not None else self.bereich_dokumente(slug)

    def bereich_dokumente(self, slug):
        docs = self._docpaths(self._ruf(self.ziel + "/api/v1/workspace/%s"
                                        % urllib.parse.quote(slug, safe=""),
                                        zeitgrenze=60))
        if docs is None:
            raise Abbruch("Arbeitsbereich %r nicht lesbar" % slug)
        return docs

    def bereiche(self):
        a = self._ruf(self.ziel + "/api/v1/workspaces", zeitgrenze=60)
        return [w.get("slug") for w in (a.get("workspaces") or []) if w.get("slug")]

    def entfernen(self, namen):
        self._ruf(self.ziel + "/api/v1/system/remove-documents", "DELETE",
                  daten={"names": list(namen)}, zeitgrenze=600)


# ---------------------------------------------------------------- Aufruf
def haupt(argumente=None):
    p = argparse.ArgumentParser(
        description="Vorhandene Dokumente eines Bereichs mit Bildbeschreibung "
                    "neu einlesen. Ohne Luecke, Archiv/Katalog/Metadaten bleiben. "
                    "Doku: doku/NEU-EINLESEN.md")
    p.add_argument("--bereich", required=True)
    p.add_argument("--wurzel", default=os.environ.get("KI4KI_EINGANG") or "/daten/eingang")
    p.add_argument("--bestand", default=os.environ.get("KI4KI_BESTAND")
                   or "/daten/bestand/documents")
    p.add_argument("--zustand", default="/daten/pruefung/neu-einlesen")
    p.add_argument("--sicherung", default="/daten/pruefung/neueinlesen-sicherung",
                   help="hierhin kommen die alten Fassungen vor dem Entfernen")
    p.add_argument("--zurueck", action="append", default=[],
                   help="gesicherte Fassung dieses Dokuments zurueckholen (mehrfach)")
    p.add_argument("--zurueck-auf", metavar="JJJJ-MM-TT",
                   help="mit --zurueck: die Fassung, die zu Beginn dieses Tages im Bestand "
                        "stand (frueheste Sicherung des Tages), statt der juengsten")
    p.add_argument("--md-ablage", default=os.environ.get("KI4KI_MD_ABLAGE")
                   or "/daten/mdablage")
    vorgabe_plan = os.path.join(os.path.dirname(HIER), "n8n-workflows", PLAN_DATEI)
    p.add_argument("--ablaufplan", default=vorgabe_plan)
    p.add_argument("--probe", type=int, default=0,
                   help="nur so viele, ueber die Groessenspanne verteilt")
    p.add_argument("--dokument", action="append", default=[],
                   help="Schluessel, Abdruck oder Pfad unter archiv/ (mehrfach)")
    p.add_argument("--liste", help="Datei mit einem Dokument je Zeile")
    p.add_argument("--trocken", action="store_true")
    p.add_argument("--fehler-wiederholen", action="store_true")
    p.add_argument("--mindestanteil", type=float, default=MINDESTANTEIL)
    p.add_argument("--formeln", action="store_true")
    p.add_argument("--trotz-eingang", action="store_true")
    a = p.parse_args(argumente)

    dokumente = list(a.dokument)
    if a.liste:
        with open(a.liste, encoding="utf-8") as fh:
            dokumente += [z.strip() for z in fh
                          if z.strip() and not z.strip().startswith("#")]
    api = (os.environ.get("KI4KI_API_KEY") or "").strip()
    if not api:
        print("KI4KI_API_KEY fehlt - im Container ki4ki-pruef-proxy starten "
              "(bau/neu_einlesen.sh).", file=sys.stderr)
        return 2
    dienste = Netz(os.environ.get("KI4KI_ZIEL") or "http://anythingllm:3001", api,
                   os.environ.get("KI4KI_DOCLING") or "http://docling:5001",
                   os.environ.get("KI4KI_MKMD") or "http://mkmd-dienst:5055")
    begonnen = time.time()
    try:
        b = lauf(a.wurzel, a.bereich, a.bestand, a.zustand, dienste, a.ablaufplan,
                 md_ablage=a.md_ablage, probe=a.probe, dokumente=dokumente,
                 trocken=a.trocken, fehler_wiederholen=a.fehler_wiederholen,
                 mindestanteil=a.mindestanteil, formeln=a.formeln,
                 trotz_eingang=a.trotz_eingang, sicherung_ordner=a.sicherung,
                 zurueck=a.zurueck, zurueck_auf=a.zurueck_auf)
    except Abbruch as ex:
        print("ABBRUCH: %s" % ex, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nUnterbrochen. Der Zustand steht in %s; derselbe Befehl setzt fort."
              % os.path.join(a.zustand, a.bereich + ".json"), file=sys.stderr)
        return 130
    print("\n--- Bericht ---")
    print("Kandidaten      %d" % b["kandidaten"])
    print("ausgewaehlt     %d" % b["ausgewaehlt"])
    print("getauscht       %d" % b["fertig"])
    if a.zurueck:
        print("zurueckgeholt   %d" % b["zurueck"])
    print("Fehler          %d" % b["fehler"])
    for sl, grund in b["fehlerliste"][:20]:
        print("    %s: %s" % (sl, grund))
    gruende = {}
    for _r, g in b["uebersprungen"]:
        k = g.split(" (")[0]
        gruende[k] = gruende.get(k, 0) + 1
    for g, n in sorted(gruende.items()):
        print("uebersprungen   %5d  %s" % (n, g))
    if a.trocken:
        print("ohne Kopf       %d" % b["ohne_kopf"])
        n = max(1, b["ausgewaehlt"])
        print("Sicherung       ~%.1f MB (je Dokument ~%.0f KB) unter %s"
              % (b["sicherung_bytes"] / 1048576.0, b["sicherung_bytes"] / 1024.0 / n,
                 a.sicherung))
    print("Bildschwelle    %s" % b["schwelle"])
    if not a.trocken:
        print("Bilder gerahmt  %d" % b["bilder_gerahmt"])
        print("nicht wiedergefunden %d  (Beschreibung im JSON, im Text nicht gefunden: ungerahmt)"
              % b["bilder_ungerahmt"])
    print("Dauer           %.0f s" % (time.time() - begonnen))
    if b["fertig"]:
        je = b["sekunden"] / b["fertig"]
        print("je Dokument     %.0f s" % je)
        print("Hochrechnung    %.1f h fuer die %d noch offenen"
              % (je * b.get("offen", 0) / 3600.0, b.get("offen", 0)))
        print("Wortverzeichnis %s" % ("neu gebaut" if b.get("wortverzeichnis")
                                      else "NICHT neu gebaut"))
    return 1 if b["fehler"] else 0


if __name__ == "__main__":
    sys.exit(haupt())
