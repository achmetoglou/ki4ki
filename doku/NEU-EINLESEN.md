# Vorhandene Dokumente neu einlesen

Werkzeug: `bau/neu_einlesen.py`, gestartet über `bau/neu_einlesen.sh`
(kopiert es in `ki4ki-pruef-proxy` und führt es dort aus).

## 1 · Zusagen

| Zusage | Wie sie gehalten wird |
|---|---|
| Keine Lücke | Die neue Fassung wird **neben** der alten hochgeladen und eingebettet. Erst wenn AnythingLLM sie im Arbeitsbereich meldet, wird die alte ausgetragen. |
| Archiv-Original bleibt | Das Werkzeug **liest** das Archiv nur. Es schreibt nie in `dokumente/<bereich>/`. |
| Katalog bleibt | `bestandsindex.json` wird nicht angefasst. Titel, Verfasser, Jahr, Kategorie bleiben stehen. Kein Modell liest das Deckblatt neu. |
| Metadaten bleiben | `metadaten.json` wird nicht angefasst. Der Dokumentname (Pfadschlüssel) ist vorher und nachher derselbe, also greifen Rechte und Warnungen weiter. |
| Kopf bleibt | Dokumenttyp, Sprache, Tags, Keywords, Vorgabe-Kategorie werden aus dem Kopf der **alten** Fassung gelesen und unverändert an den mkmd-Dienst gegeben. Keine neue Verschlagwortung durch das Modell. |
| Bildbeschreibungen gekennzeichnet | Wie im n8n-Weg („Docling-Antwort auspacken“): nach Docling und vor mkmd rahmt `bildmarke.markieren` jede Beschreibung aus dem Docling-JSON ein (`<!-- bildbeschreibung -->`); den Hinweis „Maschinell erzeugte Bildbeschreibung.“ setzt mk_md. Lässt sich nicht einrahmen, bleibt die alte Fassung. Fragt Ablaufplan 2 kein JSON ab, bricht das Werkzeug ab. Nicht wiedergefundene Beschreibungen zählt es (Zustand und Bericht). |
| Unterbrechbar | Jeder Schritt steht sofort in einer Zustandsdatei. Ein neuer Aufruf macht dort weiter, wo der alte stand. |

## 2 · Gewählter Weg und warum

**Gewählt: eigenes Werkzeug, das die Dienste der Aufnahme direkt aufruft**
(Docling → mkmd-Dienst → AnythingLLM-Upload → Einbetten → alte Fassung
austragen). Die n8n-Abläufe bleiben unverändert.

**Verworfen: der vorhandene „neue Fassung“-Weg mit Erzwingen-Markierung.**
Ihn gibt es (`pruef_proxy._liegengebliebene_einraeumen`), aber er bricht
drei der Zusagen:

1. Er schiebt die **alte Archivdatei nach `loeschen/`**. Die Lösch-Wache
   entfernt dann Textfassung, Vektoren, **Katalogeintrag** und
   **Archiv-Original** – bevor die neue Fassung überhaupt gewandelt ist.
   Das ist genau die Lücke, die nicht sein darf.
2. Der Katalogeintrag wird danach vom Modell neu gelesen.
3. Er müsste zusätzlich in Ablaufplan 1 eingreifen (Dublettenfilter,
   Ablage mit `mv -n` auf eine vorhandene Archivdatei, Einräumen nach einer
   Stunde, Claim-Garantie nach 3 h). Aktive Abläufe übernehmen
   `import:workflow` erfahrungsgemäß nicht zuverlässig.

**Eine Wahrheit, nicht zwei:** Die Docling-Einstellungen liest das Werkzeug
aus `n8n-workflows/2_Dateien-in-JSON-umwandeln.json`, Baustein „Docling
PDF-Extraktion“. Nur zwei Ausdrücke ersetzt es: `do_picture_description`
wird `true`, `do_formula_enrichment` wird `false` (wie die Vorgabe
`KI4KI_FORMELN=aus`; `--formeln` schaltet sie an). Taucht dort ein weiterer
n8n-Ausdruck auf, bricht das Werkzeug ab, statt zu raten. Die Markdown-Datei
baut derselbe mkmd-Dienst wie in Ablaufplan 3.

## 3 · Ablauf je Dokument

```
offen ──► Docling (mit Bildern) ──► Rahmen (bildmarke) ──► mkmd (alter Kopf) ──► Upload
                                                            │
                                                     [hochgeladen]
                                                            │
                                     update-embeddings adds:[neu]
                                     neu im Arbeitsbereich? ── nein ──► neu wieder entfernen, [fehler]
                                                            │ ja
                                                     [eingebettet]
                                                            │
                          update-embeddings deletes:[alt…] + remove-documents [alt…]
                                                            │
                                    Markdown-Spiegel (/daten/mdablage) erneuern
                                                            │
                                                        [fertig]
```

- **alt** = alle Textfassungen im Ablageordner des Bereichs mit demselben
  Abdruck, außer der neuen. Damit verschwinden auch ältere Doppel und
  Reste eines abgebrochenen Laufs.
- Zwischen „eingebettet“ und „fertig“ stehen beide Fassungen im
  Arbeitsbereich. Eine Suche kann dann für kurze Zeit beide liefern. Das ist
  der Preis für „keine Lücke“.

### Prüfungen vor dem Tausch (sonst bleibt die alte Fassung)

| Prüfung | Grund |
|---|---|
| Docling-Status `success` und Text nicht leer | Kein Tausch gegen eine kaputte Wandlung |
| Neuer Inhalt mindestens 90 % so lang wie der alte (`--mindestanteil`) | Fängt Teilausfälle ab; mit Bildbeschreibungen wird der Text länger, nie deutlich kürzer |
| Kopf der alten Fassung lesbar (`## Inhalt` vorhanden) | Ohne Kopf keine unveränderte Verschlagwortung |
| Alte Fassung in keinem anderen Arbeitsbereich eingebettet | `remove-documents` wirkt systemweit; ein fremder Bereich bekäme sonst eine Lücke |

## 4 · Welche Dokumente

- Grundlage ist das Archiv des Bereichs. Ein Dokument kommt in Frage, wenn
  es eine Textfassung im Bestand hat **und** über Docling läuft:
  - PDF → die PDF selbst.
  - Word/PowerPoint (`.docx .doc .odt .rtf .pptx .ppt .odp`) → die daneben
    abgelegte Archiv-PDF, genau die, die Ablaufplan 2 an Docling gibt. Fehlt
    sie, wird das Dokument übersprungen (Grund im Bericht).
  - Excel, CSV, Text, HTML, Markdown → übersprungen, sie haben keinen
    Bildweg.
- Eine PDF neben ihrem Office-Original ist kein eigenes Dokument
  (Office-Regel wie in `belegquelle.py`).
- Auswahl: alles, `--probe N` (über die Größenspanne verteilt, wie bei
  `bilder_nachholen.py`), oder `--dokument X` / `--liste DATEI` (Schlüssel,
  Abdruck oder Pfad unterhalb von `archiv/`).

## 5 · Zustand, Fortsetzen, Sperre

- Zustandsdatei: `/daten/pruefung/neu-einlesen/<bereich>.json` (Volume
  `pruefdaten`, überlebt Neustarts). Je Abdruck: Phase, neue und alte
  Textfassung, Fehlergrund, Sekunden.
- `fertig` wird übersprungen. `fehler` nur mit `--fehler-wiederholen`.
  `hochgeladen` und `eingebettet` werden fortgesetzt, ohne erneut zu wandeln
  oder hochzuladen. Vor dem erneuten Einbetten wird nachgesehen, ob die neue
  Fassung schon im Arbeitsbereich steht.
- Sperre: `flock` auf `<bereich>.lock`. Ein zweiter Aufruf für denselben
  Bereich bricht sofort ab; nach einem Absturz ist die Sperre von selbst frei.
- Liegt in irgendeinem `input/` eine Datei, bricht das Werkzeug ab
  (Docling und Grafikkarte wären doppelt belegt). `--trotz-eingang`
  übergeht das.

## 6 · Danach

- Proxy-Änderung in `veredeln.Bestand` (gehört zu diesem Stand): Zwei
  Textfassungen **desselben** Schlüssels im **selben** Ablageordner gelten
  nicht als „doppelt“. Vorher blieb die neue Fassung nach einem Tausch bis
  zum nächsten Neustart des Proxys auf der Doppelliste, und ihre Zitate
  galten als ungedeckt. Verschwindet die alte Datei, zieht der Bestand auf
  die neue um und vergisst den Doppel-Vermerk.
- Nicht angefasst: `bilder-nachholen.txt`. Die Liste trägt nur Dateinamen
  ohne Ordner und ist seit `KI4KI_BILDBESCHREIBUNG=aus` ohnehin für jedes
  Dokument gefüllt. Wer sie leeren will, tut das nach dem Volllauf von Hand.

## 7 · Fehlerfälle

| Fall | Folge |
|---|---|
| Docling/mkmd scheitert | `fehler`, alte Fassung unverändert, nichts hochgeladen |
| Upload scheitert | `fehler`, alte Fassung unverändert |
| Einbetten scheitert | neue Textfassung wird wieder entfernt, `fehler`, alte unverändert |
| Austragen der alten scheitert | bleibt `eingebettet`, beide Fassungen suchbar; nächster Aufruf versucht es erneut |
| Abbruch (Strg-C, Neustart des Containers) | Zustand steht bis zum letzten Schritt; nächster Aufruf setzt fort |
| Sicherung der alten Fassung scheitert | bleibt `eingebettet`, nichts entfernt; nächster Aufruf versucht es erneut |
| Rahmen der Bildbeschreibungen nicht paarweise geschlossen | `fehler`, nichts hochgeladen, alte Fassung unverändert |
| Abbruch zwischen Upload und Zustandseintrag | verwaiste neue Textfassung, nicht eingebettet; der nächste Tausch dieses Dokuments räumt sie als „alt“ mit ab |

## 8 · Vor dem ersten Lauf am Server

- [ ] Der Proxy läuft mit diesem Stand (`./aktualisiere.sh` nach dem
      Zusammenführen). Sonst fehlt die Änderung in `veredeln.Bestand`;
      Notbehelf wäre ein Neustart des Proxys nach dem Lauf.
- [ ] Alle `input/` leer, keine Aufnahme läuft (n8n, Port 5678).
- [ ] Sicherung des Volumes `anythingllm-daten` ist frisch. Die alten
      Textfassungen werden entfernt, nicht verschoben.
- [ ] Grafikkarte: Docling beschreibt die Bilder mit `gemma4:12b` über
      `nothink-proxy`, derselben Karte, auf der der Chat läuft. Lauf in
      eine ruhige Zeit legen, vorher `nvidia-smi` ansehen.
- `KI4KI_CLAIM_MINUTEN` spielt keine Rolle, das Werkzeug benutzt `input/` nicht.

## 9 · Laufzeit

Je Dokument: Docling mit Bildern, ein kurzer Docling-Lauf im mkmd-Dienst
(echte Seitenzahlen), Upload und Einbetten. Keine Verschlagwortung.

| Teil | Wert | Quelle |
|---|---|---|

Rechnung: `Dokumente × (73…106 s + Bilder je Dokument × 6 s)`. Die Zahl der
Bilder je Dokument kennt vorher niemand; mit Schwelle 0.01 werden es mehr
als mit der früheren 0.08. Die Probe misst die echte Zeit, das Werkzeug
rechnet sie auf die offenen Dokumente hoch.

## 10 · Probe, Sicherung und Rückweg

1. `--trocken` zeigt Kandidaten, Übersprungene mit Grund und prüft den Kopf
   jeder alten Fassung. Schreibt nichts, ruft nur lesende Schnittstellen.
2. `--probe 2`, dann `--probe 20`, dann ohne Probe. Jeder Lauf meldet
   Sekunden je Dokument und eine Hochrechnung.
3. **Sicherung:** Bevor eine Textfassung entfernt wird, kopiert das
   Werkzeug ihr JSON nach
   `/daten/pruefung/neueinlesen-sicherung/<datum>/<bereich>/` (Volume
   `pruefdaten`, `--sicherung` ändert den Ort). Daneben steht
   `sicherung.jsonl` mit docpath, Abdruck, ob sie eingebettet war und wodurch
   sie ersetzt wurde. Scheitert die Sicherung, wird nichts entfernt; das
   Dokument bleibt `eingebettet` (beide Fassungen suchbar).
   Der Ordner wird von nichts mitgelesen: Wortverzeichnis und Proxy-Bestand
   lesen den AnythingLLM-Bestand, die Aufnahme `dokumente/`, und unter
   `/daten/pruefung` liest der Proxy nur einzelne Unterordner
   (`protokoll`, `seitenspeicher`, `zusammenfassungen`). Liegt die Sicherung
   im Bestand, unter `dokumente/` oder im Markdown-Spiegel, bricht das
   Werkzeug ab.
   **Platz:** etwa so viel wie die alten Textfassungen; der Trockenlauf
   nennt die Summe und den Wert je Dokument. Aufräumen von Hand, wenn die
   neuen Fassungen abgenommen sind (Ordner eines Tages löschen).
4. **Rückweg je Dokument:**
   `bau/neu_einlesen.sh --bereich <name> --zurueck <dokument>` (Schlüssel,
   Abdruck oder Pfad unter `archiv/`, mehrfach möglich). Das Werkzeug lädt die
   zuletzt gesicherte Fassung wieder hoch (bevorzugt eine, die eingebettet
   war), bettet sie ein und trägt erst danach die aktuelle aus. Es gelten
   dieselben Schutzprüfungen wie beim Tausch: keine Lücke, Rückbau, wenn
   das Einbetten scheitert, kein Rückweg, wenn die aktuelle Fassung auch in
   einem anderen Bereich steht, und der Rahmen muss vollständig sein. Die
   ausgetragene Fassung wird ihrerseits gesichert. Ein zweites `--zurueck`
   holt deshalb wieder die zuletzt gesicherte Fassung, also die neu
   eingelesene. **Achtung nach mehreren Läufen:** `--zurueck` nimmt immer die
   jüngste Sicherung, das ist dann Fassung 1, nicht das Original. Das
   Original holt `--zurueck <dokument> --zurueck-auf JJJJ-MM-TT` mit dem Tag
   des ersten Laufs: Es nimmt die früheste Sicherung dieses Tages (bevorzugt
   eine eingebettete), also die Fassung, die zu Beginn des Tages im Bestand
   stand. Die Tage stehen als Ordnernamen unter dem Sicherungsordner. Gibt es
   von diesem Tag keine Sicherung, bleibt das Dokument unverändert und steht
   als Fehler im Bericht. Zurückgeholte Dokumente stehen im Zustand als `zurueck`;
   ein Volllauf liest sie nicht wieder ein, nur `--dokument` tut das. Mit
   `--trocken --zurueck …` wird nur nachgesehen, ob eine Sicherung da ist.
   Die Einbettung (Vektoren) wird beim Zurückholen neu berechnet, sie lässt
   sich nicht sichern.
5. **Rückweg Werkzeug:** Es ändert keine Abläufe und keine Einstellungen.
   Nicht mehr aufrufen genügt. Die Proxy-Änderung ist ein eigener Commit.
