# KI4KI — Betriebshandbuch

> **Kurz-Glossar:** **Terminal** = Text-Eingabefenster auf dem Server ·
> **Docker** = lässt die Bausteine als „Container" laufen · **Compose** = startet
> alle Container zusammen (`docker compose …`) · **Volume** = Daten-Topf, in dem
> Docker die Daten eines Containers dauerhaft ablegt · **Prüf-Proxy** = die
> Prüf-Tür vor der Oberfläche · **Ablaufplan** = automatischer Ablauf in n8n, der
> die Aufnahme steuert · **API-Schlüssel** = Passwort für Programme.

## 1 · Voraussetzungen

| | |
|---|---|
| Betriebssystem | Linux mit Docker und Docker Compose v2 (`start.sh` installiert Docker bei Bedarf selbst); außerdem `git`, `curl`, `python3`, `openssl` |
| Arbeitsspeicher | 32 GB, besser 64 GB |
| Festplatte | 100 GB frei, plus etwa das Doppelte der eigenen Dokumentenmenge |
| Grafikkarte | empfohlen: NVIDIA ab 16 GB. Einzige Voraussetzung ist der NVIDIA-Treiber (`nvidia-smi` zeigt die Karte); die Docker-GPU-Brücke richtet `start.sh` selbst ein. |

Ohne Grafikkarte läuft alles auf dem Prozessor, aus ~1,5 Minuten je Antwort werden
zehn und mehr. `start.sh` erkennt selbst, was da ist (NVIDIA → GPU, AMD → ROCm-Fassung,
auf echter AMD-Hardware noch ungetestet, sonst CPU).

**Windows Server:** derselbe Code, keine eigene Fassung — die Container sind
Linux-Container. Möglich per Linux-VM (Hyper-V, GPU-Durchreichung per DDA) oder
WSL2 mit Docker; beides mit diesem Paket noch nicht erprobt, die erste
Windows-Installation als begleiteten Test einplanen.

## 2 · Installation im Detail

### 2.1 Zugang zum Paket

Das Repository ist öffentlich lesbar — klonen geht ohne Schlüssel und ohne
GitHub-Konto. Wer kein Git auf dem Server will, lädt das Paket als ZIP
(GitHub → Code → Download ZIP) und entpackt es nach `~/ki4ki`; dann entfällt
später aber `./aktualisiere.sh` (Aktualisieren = neues ZIP drüber entpacken).

### 2.2 Start

```bash
git clone https://github.com/achmetoglou/ki4ki.git ~/ki4ki && cd ~/ki4ki && ./start.sh
```

`start.sh` prüft Docker und die GPU-Brücke, erzeugt einmalig die Zugangsschlüssel
(`.secrets.env`), baut die eigenen Dienste, startet alles, lädt die Modelle
(gemma4:12b, gemma4:e2b, bge-m3), legt das Admin-Konto an (fragt einmal nach einem
Passwort), erzeugt den API-Schlüssel, legt den ersten Bereich „Wissensdatenbank" an
und importiert und aktiviert die drei Ablaufpläne. Am Ende erscheint eine Liste der
Dienste, jeder mit Status `Up`.

- Oberfläche: `http://<server-ip>:3001` (`admin` + Passwort)
- Ablaufpläne (n8n): `http://<server-ip>:5678` (`admin@ki4ki.local` + dasselbe Passwort). Für den Alltag nicht nötig.
- **`.secrets.env` sofort sichern.** Sie hat `chmod 600` — nie in Git, nie in ein unverschlüsseltes Backup. Daneben liegt `.secrets.n8n.env` mit nur dem API-Schlüssel — die einzige Geheimnisdatei, die n8n und der Prüf-Proxy sehen.

### 2.3 Rückfall, falls `start.sh` eine -Meldung zeigt

| Meldung | Was tun |
|---|---|
| Automatische Einrichtung nicht möglich | Die Oberfläche fragt beim ersten Öffnen selbst nach einem Admin-Konto. |
| API-Schlüssel fehlt | Oberfläche → Einstellungen → Werkzeuge → API-Schlüssel → neuen erzeugen → in `.secrets.env` bei `KI4KI_API_KEY=` eintragen → `docker compose up -d`. Ohne Schlüssel nimmt die Anlage keine Dokumente auf. |
| Arbeitsbereich fehlt | `./arbeitsbereich_anlegen.sh <API-Schlüssel> <Name> <Fachgebiet> <Wer fragt> <Besonderes>` (Schlüssel aus `.secrets.env`, Zeile `KI4KI_API_KEY`) |
| Nicht alle Workflows aktiviert | In n8n die drei Dateien aus `n8n-workflows/` importieren und **alle drei** aktivieren — auch die zwei Unter-Abläufe. Inaktive Unter-Abläufe führen dazu, dass jedes Dokument ohne Fehlermeldung mit leerem Text aussortiert wird. |

**Läuft wirklich die neue Fassung?** `start.sh` und `aktualisiere.sh` importieren
mit `n8n import:workflow`, aktivieren mit `n8n update:workflow --active=true` und
starten n8n neu. Ob ein Import über einen schon **aktiven** Ablaufplan in n8n 2.31
die neue Fassung auch veröffentlicht (oder nur den Entwurf schreibt), ist nicht am
laufenden System geprüft. Nachsehen statt annehmen: Jeder Durchgang schreibt
`[Stand <commit>]` ins Protokoll (`docker logs ki4ki-n8n | grep Stand`). Steht dort
nicht der eingespielte Commit, den Ablaufplan in n8n einmal deaktivieren und wieder
aktivieren (bzw. veröffentlichen).

### 2.4 Eigener Name statt IP-Adresse (Reverse-Proxy)

Die meisten Betreiber wollen `https://ki4ki.firma.de` statt `http://<server-ip>:3001`.
Dafür setzt man einen Reverse-Proxy (Caddy, nginx, Traefik) davor.

**In der Anlage ist dafür nichts einzustellen.** Sie baut ausschließlich *relative*
Adressen — Beleglinks (`/stelle?dok=…`), Kennzahlen (`/kpi`), Dokumentaufrufe. Sie
funktionieren unter jedem Namen und jedem Pfad, ohne Änderung, ohne Neustart.

**Drei Einstellungen im Reverse-Proxy entscheiden aber, ob alles heil ankommt.**
Mit den Standardwerten der meisten Server geht zweimal etwas kaputt:

| Einstellung | Warum | Wert |
|---|---|---|
| **Größe des Uploads** | Voreinstellung bei nginx ist **1 MB** — jede Dissertation scheitert dann mit „413“, ohne dass die Anlage etwas davon mitbekommt. Die Anlage selbst erlaubt 200 MB (`KI4KI_MAX_UPLOAD`). | `client_max_body_size 200m;` |
| **Geduld bei langen Antworten** | Eine gründliche Antwort darf bis zu **300 s** dauern (`KI4KI_GESPRAECH_BUDGET`). nginx bricht nach 60 s mit „504“ ab — der Nutzer sieht einen Fehler, obwohl die Anlage noch arbeitet. | `proxy_read_timeout 360s;` (auch `proxy_send_timeout`) |
| **WebSocket durchlassen** | Der Agentenmodus eines Bereichs läuft über WebSocket. Ohne die Upgrade-Kopfzeilen bleibt er stumm. | `Upgrade`/`Connection`-Kopfzeilen weiterreichen |

**nginx — das Nötigste:**

```nginx
server {
  server_name ki4ki.firma.de;
  client_max_body_size 200m;
  location / {
    proxy_pass http://127.0.0.1:3001;
    proxy_read_timeout 360s;
    proxy_send_timeout 360s;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
  }
}
```

**Caddy** bringt TLS, WebSocket und großzügige Zeitgrenzen von selbst mit:

```
ki4ki.firma.de {
  reverse_proxy 127.0.0.1:3001
}
```

**Danach prüfen** (drei Handgriffe, die genau die drei Fallen treffen):

- [ ] Ein großes PDF (> 10 MB) über die Oberfläche hochladen — kommt es an?
- [ ] Eine Frage stellen, die lange braucht (z. B. „Fasse Dokument X vollständig zusammen") — kommt die Antwort, oder bricht es nach einer Minute ab?
- [ ] Einen Beleg in einer Antwort anklicken — öffnet sich die Seite im Original mit gelber Markierung?

### 2.5 Fertig-Prüfung

- [ ] Anmeldung an der Oberfläche funktioniert
- [ ] `curl -s http://localhost:3001/pruef-status` antwortet (z. B. `{"bestand": 0, "pdfs": 0}`)
- [ ] n8n zeigt drei aktive Ablaufpläne
- [ ] Probe-Upload über die Oberfläche → Dokument erscheint nach wenigen Minuten in `dokumente/wissensdatenbank/archiv/`

## 3 · Dienste

| Container | Aufgabe |
|---|---|
| `ki4ki-pruef-proxy` | Die einzige Tür für Nutzer (Port 3001). Bereitet Fragen vor, prüft jede Antwort gegen die Originale, setzt Beleglinks und Markierungen, prüft Rechte. |
| `ki4ki-anythingllm` | Oberfläche, Suche, Benutzerverwaltung. Unverändert; nur über den Proxy erreichbar. |
| `ki4ki-ollama` | Die Sprachmodelle (gemma4:12b für Antworten, gemma4:e2b für kleine Aufgaben, bge-m3 für die Ähnlichkeitssuche). |
| `ki4ki-nothink` | Kleiner Zwischendienst, der dem Modell das „laute Denken" abschaltet (~4× schneller). |
| `ki4ki-docling` | Liest PDFs: Layout, Tabellen, OCR auf der Grafikkarte (Deutsch/Englisch). |
| `ki4ki-office` | LibreOffice: wandelt Word und PowerPoint nach PDF. Nur im Docker-Netz. |
| `ki4ki-tika` | Rückfall für sonstige Dateiformate. |
| `ki4ki-mkmd` | Baut aus dem gelesenen Dokument die Textfassung mit Kopfdaten (Kategorie, Themen, Kurzfassung). |
| `ki4ki-n8n` | Die Ablaufpläne der Aufnahme (Port 5678). |
| `ki4ki-rechte-init` | Setzt beim Start die Ordnerrechte, endet dann. |

Alle neun Dauerdienste starten nach einem Server-Neustart von selbst
(`restart: unless-stopped`). `ki4ki-rechte-init` ist bewusst davon ausgenommen
(`restart: "no"`): Er setzt die Ordnerrechte und endet — ein beendeter
`rechte-init` in `docker compose ps` ist also kein Fehler.

## 4 · Ordner je Bereich

```
dokumente/<bereich>/
  input/          Eingang — hier hinein; Unterordner = Kategorie (tiefer = Themen)
  parkplatz/      Zwischenlager — die Aufnahme greift nie hinein (liest ihn aber
                  bei der Dublettenprüfung mit: was hier liegt, gilt als vorhanden).
  archiv/         fertig aufgenommene Originale (Word/PowerPoint zusätzlich als PDF)
  aussortiert/    was nicht aufgenommen werden konnte, mit aussortiert.log (Grund je Datei)
  loeschen/       Datei hineinlegen = vollständig löschen; Quittung in loeschen.log
  prompt.md       die Rolle des Bereichs (Fachgebiet, wer fragt, worauf achten)
  bereich.json    Einstellungen des Bereichs (Modus, Ablage, Rolle)
  kategorien.txt  die Kategorienliste des Bereichs (Zeile „Name: Stichwort, Stichwort")
  metadaten.json  optional: Freigabestatus, Owner, Version, Gültigkeit je Dokument
  bilder-nachholen.txt  Dokumente, deren Bildbeschreibungen später nachgereicht werden
```

Eine Ebene darüber, neben den Bereichsordnern:

```
dokumente/
  systemprompt.eigen.txt   optional: eigener Kern-Prompt statt der Paketfassung
                           (siehe Abschnitt 6 — Updates fassen ihn nicht an)
```

Ein neuer Bereich in der Oberfläche legt den Ordner automatisch an; fehlende Ordner
bestehender Bereiche ergänzt die Anlage alle 5 Minuten. Beim Löschen eines Bereichs
verschwindet sein Ordner nur, wenn er leer ist — sonst wird er unter
`curl localhost:3001/pruef-status` als `verwaiste_bereiche` gemeldet.

## 5 · Wie die Aufnahme läuft

> **Nach dem Hochladen ist nichts zu tun.** Die **Rechte-Wache**
> (`ki4ki-rechte-wache`) sieht jede Minute nach und stellt richtig, was
> falsch steht.
>
> Vorher stand hier die Regel „nach jedem Einspielen
> `docker compose up -d rechte-init`". Eine Regel, an die ein Mensch jedes
> Mal denken muss, ist keine Regel — sie wird vergessen, und der Schaden
> fällt niemandem auf. Deshalb macht es jetzt die Anlage.
>
> Von Hand geht es weiter mit `docker compose up -d rechte-init`; nötig ist
> es nicht mehr. `./aktualisiere.sh` führt es ohnehin mit aus.

1. Jede Minute sieht n8n in `dokumente/*/input/` nach (auch in Unterordnern).
3. Word/PowerPoint → PDF (office) → Docling; PDF → Docling (OCR nur bei Scans);
   Excel/CSV → Tabelle mit Klartext je Zeile; Rest → Tika.
4. Das Modell verschlagwortet (Dokumenttyp, Sprache, Tags, Keywords, Kurzfassung),
   `mkmd` baut die Textfassung, sie wird in den Bereich eingebettet.
5. Ablage: Original nach `archiv/`. Dateien, die schon im Bestand sind, räumt der
   Proxy nach einer Stunde ein (gleicher Inhalt → `aussortiert/`, PDF-Fassung → `archiv/`).

6. Was länger als 3 Stunden im Eingang liegt, wandert nach `aussortiert/` (`claim.log`).

**Wichtig:** n8n zeigt einen Durchgang auch dann als „succeeded", wenn einzelne
Dateien gescheitert sind. Die Wahrheit steht auf `http://<server>:3001/kpi` unten
(„Aufnahme") und in `aussortiert/aussortiert.log`. Aussortierte Dateien nach dem
Beheben einfach zurück nach `input/` legen.

Ein `./aktualisiere.sh` während eines Durchgangs bricht ihn ab; die betroffenen
Dateien bleiben im Eingang und werden beim nächsten Durchgang erneut genommen.
Für die Schleifenbremse (unten) ist das ein abgebrochener Durchgang: Seine Dateien
werden danach einzeln versucht, geparkt wird deshalb nichts.

### 5.1 Größenschranken, Schleifenbremse und Parkplatz

Seitdem gibt es fünf Riegel. **Keiner davon löscht etwas oder schiebt es nach
`aussortiert/`** — was geparkt wird, geht in den **Parkplatz** des Bereichs,
und zwar unter **demselben Unterpfad** wie unter `input/`
(`input/KundeA/Tabelle.xlsm` → `parkplatz/KundeA/Tabelle.xlsm`). Liegt dort schon
eine Datei gleichen Namens, wird nichts überschrieben: Die neue bekommt einen
**freien Namen** mit den ersten 8 Zeichen ihrer Kennung vor der Endung
(`Tabelle.k1a2b3c4.xlsm`, danach `-2`, `-3` …). Parken scheitert damit nicht mehr an
einem belegten Namen.

**Ein Office-Original und seine gleichnamige PDF** (die mitgelieferte Seitenquelle)
sind überall **eine Einheit**: Sie werden zusammen geparkt, zusammen in eine Charge
genommen, zusammen einzeln versucht und zusammen zurückgestellt. Eine Seitenquelle
kommt nur ins Archiv, wenn ihr Original dort liegt. Liegt das Original in
`aussortiert/`, geht sie ebenfalls dorthin (Grund „Original aussortiert", sie ist dann
ein eigenes Dokument). Liegt es im Parkplatz, wird sie mit geparkt; liegt es noch im
Eingang, bleibt sie liegen und kommt mit ihm. Ihr Text wird nie gebraucht: Der
Unterablauf ersetzt ihn durch einen Platzhalter (er zählt nicht ins Textbudget). Sagt
der Schlüssel-Dienst doch „eigenes Dokument" (das Original ist inzwischen weg), bleibt
sie in `input/` und wird im nächsten Durchgang voll gewandelt.

| Riegel | Schalter (Standard) | Was passiert |
|---|---|---|
| Größe der Quelldatei | `KI4KI_MAX_DATEI_MB` (40) | Größere Dateien werden gar nicht erst gewandelt, sondern vor der Laufsperre geparkt. Ein Word-/PowerPoint-Original nimmt seine gleichnamige PDF mit (im selben Befehl). |
| Paketbudget | `KI4KI_MAX_PAKET_MB` (150) | Eine Charge nimmt Einheiten, bis 25 Dateien voll sind **oder** die Summe der Quellgrößen das Budget erreicht. Mindestens eine Einheit geht immer. Der Rest kommt im nächsten Durchgang. |
| Größe des gewandelten Textes | `KI4KI_MAX_TEXT_MB` (20) | Der Unterablauf gibt statt des Textes eine kleine Marke zurück; die Datei wird nicht hochgeladen, sondern geparkt (mit ihrer Seitenquellen-PDF). Eine Seitenquelle selbst fällt nicht unter diese Schranke – ihr Text wird durch einen Platzhalter ersetzt. |
| Textbudget je Durchgang | `KI4KI_MAX_PAKET_TEXT_MB` (30) | Gerechnet im Unterablauf, **bevor** die Texte im Hauptablauf zusammenkommen (Summe je Durchgang in `/files/json/.textsumme-<Ausführung>`). Was nicht mehr passt, kommt als kleine Marke zurück und bleibt in `input/` für den nächsten Durchgang — **nicht geparkt, kein Fehlversuch**. Die erste Datei geht immer; die Seitenquelle wartet mit ihrem Original. Diese Dateien werden dann ein zweites Mal gewandelt. Restfall: Läuft ein Durchgang länger als 120 Minuten, hebt der Notnagel die Sperre auf; ein zweiter Durchgang räumt dann die Textsummen weg, und das Textbudget des ersten zählt von vorn (höchstens das doppelte Budget, nur in diesem Notnagel-Fall). |
| Schleifenbremse | `KI4KI_MAX_VERSUCHE` (2) | Neben der Laufsperre steht `/files/json/.lauf.paket` mit der Charge (Kennung je Datei = Pfad-Hash, **kein** Dateiname). Nach einer **vollständigen** Ablage wird er zu `.lauf.paket.fertig` abgehakt; scheiterte „Code", ging eine Datei unterwegs verloren oder kam ein hochzuladendes Element nicht mit Text durch den Upload-Filter, bleibt er liegen. Scheitert der Upload-Filter selbst, stoppt die Ausführung (nichts wird abgelegt, die Sperre löst der 120-Minuten-Notnagel). Liegt er beim nächsten Durchgang noch, ist der vorige abgebrochen: Seine Dateien kommen in `/files/json/.lauf.verdacht` und werden danach **einzeln** versucht, eine Einheit je Durchgang, vor allem Neuen. Geparkt wird nur, was **allein** 2-mal abbricht; danach ist sein Zähler weg. Scheitert das Parken selbst (`mv`, z. B. Rechte), bleibt die Datei im Eingang, ihr Zähler bleibt stehen, und das `parkplatz.log` meldet „Parken gescheitert" — **einmal je Datei**, nicht jede Minute (Marke `/files/json/.lauf.parkfehler`); bleibt danach nichts in der Charge, sagt die Abbruchmeldung „liessen sich nicht parken" — dann die Rechte im Parkplatz prüfen. Läuft es allein durch, wird es normal abgelegt und ist aus dem Verdacht. Zeilen für Dateien, die nicht mehr im Eingang liegen, fallen weg. Ein Abbruch durch einen Neustart parkt also nichts. Sind alle Dateien einer Charge geparkt, gibt der Durchgang die Sperre sofort frei. |

**Woran man es erkennt** (`docker logs ki4ki-n8n`, nur Zahlen, keine Namen):

- `[Groesse] N Datei(en) ueber 40 MB zum Parken vorgesehen …` (gezählt wird der Befehl; was wirklich umgezogen ist, steht im `parkplatz.log`)
- `[Groesse] Paket auf N Datei(en) begrenzt …`
- `[Groesse] N Datei(en) mit zu grossem umgewandeltem Text … in den Parkplatz gelegt`
- `[Groesse] N Datei(en) zurueckgestellt - das Textbudget des Durchgangs ist erreicht …`
- `[Abbruch] Der vorige Durchgang ist abgebrochen - seine N Datei(en) stehen unter Verdacht und werden einzeln versucht …`
- `[Abbruch] Einzeldurchgang: 1 Datei aus einem abgebrochenen Durchgang wird allein versucht, N weitere …`
- `[Abbruch] N Datei(en) nach KI4KI_MAX_VERSUCHE Einzelabbruechen … in den Parkplatz gelegt (Durchgang abgebrochen)`

**Parkgründe** stehen im Bereich in `parkplatz/parkplatz.log` — **eine Zeile je
Umzug**, geschrieben erst nachdem die Datei wirklich im Parkplatz liegt:

```
[2026-12-01 10:15:02] kap | k1a2b3c4d5e6f7 | Groesse: eine Datei ueber 40 MB …
```

Zeit, Bereich, **Kennung** (Pfad-Hash) und Grund — **kein Dateiname** (Kundennamen
gehören nicht in Protokolle). Welche Datei zu einer Kennung gehört, zeigt auf dem
Server:

```bash
cd ~/ki4ki && sh bau/parkplatz-liste.sh
```

Das Skript rechnet die Kennung jeder Datei im Parkplatz nach und druckt je Logzeile
Zeit, Kennung, **genau die geparkte Datei** und Grund — die Namen nur im eigenen
Terminal. Liegt unter dem Klarnamen eine ältere Datei und wurde die neue unter einem
freien Namen geparkt, zeigt es nur die neue. Es liest nur Namen und verändert nichts.

| Grund im `parkplatz.log` | Bedeutung |
|---|---|
| `Groesse: eine Datei ueber 40 MB …` | Quelldatei über `KI4KI_MAX_DATEI_MB` |
| `Groesse: Seitenquelle (PDF) eines Office-Originals …` | mit ihrem Original geparkt (Paarregel) |
| `Groesse: umgewandelter Text zu gross (… MB, Grenze 20 MB …)` | Text über `KI4KI_MAX_TEXT_MB` |
| `Seitenquelle (PDF): Original liegt im Parkplatz …` | Original liegt im Parkplatz, die PDF folgt ihm |
| `Durchgang abgebrochen: …` | Datei ist `KI4KI_MAX_VERSUCHE`-mal **allein** abgebrochen |
| `Texterkennung voruebergehend gestoert: …` | Docling/Tika `KI4KI_MAX_VERSUCHE`-mal vorübergehend gestört, mit letztem Merkmal (Abschnitt 5.2) |
| `Parken gescheitert (mv) …` | Datei liegt **noch in `input/`** — Rechte im Parkplatz prüfen (die Zeile steht nur einmal je Datei) |

`parkplatz.log` gilt als Buchhaltung der Anlage: Landet es versehentlich in `input/`,
räumt die Aufnahme es weg, statt es aufzunehmen.

**Zurückholen:**

1. `sh bau/parkplatz-liste.sh` zeigt, welche Datei wann warum geparkt wurde.
2. Ursache beheben oder die Schranke in der `.env` hochsetzen (z. B.
   `KI4KI_MAX_DATEI_MB=250`, danach `docker compose up -d`).
3. Die Datei — bei einem Paar **beide** Dateien — aus `parkplatz/<Unterpfad>` nach
   `input/<Unterpfad>` verschieben. Trägt sie einen freien Namen, den Zusatz
   `.<Kennung>` dabei wieder entfernen (`Tabelle.k1a2b3c4.xlsm` → `Tabelle.xlsm`).
   Sie bekommt dann denselben Schlüssel wie vorher.

Für sehr große Tabellen ist der bessere Weg meist, sie als kleinere Datei (oder als
PDF der relevanten Blätter) neu abzulegen.

Ein Durchgang, den ein Neustart von n8n abbricht (`./aktualisiere.sh`), zählt
ebenfalls als abgebrochen. Bei einer Charge heißt das nur: Ihre Dateien laufen danach
einzeln. Geparkt würde eine Datei erst, wenn zweimal genau ihr Einzeldurchgang durch
einen Neustart abbricht.

- **Jede einzelne Datenanfrage an den Task-Runner** („Code", „Nur Dokumente
  hochladen", „LLM Taggs" je Runde) enthält T einmal: ≤ 30 Mi Zeichen Text, als JSON
  typisch ≈ 32–33 Mi (Zeilenumbrüche und Anführungszeichen werden zu zwei Zeichen),
  rechnerisch höchstens ≈ 60 Mi, wenn jedes Zeichen escaped werden müsste.
- **Die ganze Ausführung**, die n8n am Ende als **einen** String speichert, enthält T
  mehrfach: Wandlung, Upload-Filter, Schleifenrunden, „LLM Taggs", „JSON-Datei",
  Schleifenende, Markdown (Unterablauf 3 und „Markdown speichern") — 8 Kopien,
  ≈ 240 Mi Zeichen, mit JSON-Escapes typisch ≈ 250–265 Mi, rechnerisch höchstens
  ≈ 480 Mi. Die Markdown-Binärdaten liegen auf der Platte
  (`N8N_DEFAULT_BINARY_DATA_MODE=filesystem`). Der Deckel liegt bei ≈ 512 Mi Zeichen.

### 5.2 Vorübergehende Störung der Texterkennung

Seitdem unterscheidet die Aufnahme **vorübergehende** von **dauerhaften** Fehlern der
Texterkennung (Baustein „Code", Abschnitt `FEHLERART`). Gelesen wird die ganze
Fehlerzeile, auch der Zweitversuch — aber nur der **Fehlerteil**: Dateiname, Pfade und
alles, was wie ein Dateiname aussieht, werden vorher entfernt (eine Datei
„Passwortrichtlinie.pdf" macht aus Speichermangel keinen dauerhaften Fehler):

| Merkmal | erkannt an | Folge |
|---|---|---|
| `speicher` | „out of memory", „OutOfMemoryError" | vorübergehend |
| `ergebnis-weg` | „Task result not found" (Docling hat das Ergebnis verloren) | vorübergehend |
| `dienst` | HTTP 5xx oder 429, „Service unavailable", „Bad gateway", „Gateway timed out", „The service failed to process your request", „Request failed with status code 5xx" | vorübergehend |
| `zeit` | „The connection timed out", „timeout of … ms exceeded", `ETIMEDOUT`, Doclings Zeitlimit je Dokument („Conversion timed out", `document_timeout`), Zeitlimit des Office-Dienstes | vorübergehend |
| `verbindung` | `ECONNREFUSED`, `ECONNRESET`, `ENOTFOUND`, `EHOSTDOWN`, `ENETUNREACH`, „socket hang up" | vorübergehend |
| `grafikkarte` | „CUDA error: operation not supported" (Zustand der Grafikkarte, nicht der Datei) | vorübergehend |
| — | alles andere: kein Text, beschädigt, Format, „Task execution timed out" (Task-Runner), „soffice konnte nicht wandeln" (Office-Dienst 422), unbekannt | **dauerhaft** (wie bisher) |
| — | „Passwort"/„encrypted"/„not supported" im Fehlerteil — auch neben einem der Merkmale oben | **dauerhaft** |

**Vorübergehend** heißt: Die Datei bleibt in `input/` — **nicht** nach
`aussortiert/`, nicht hochgeladen. Der Fehlversuch zählt in
`/files/json/.lauf.stoerung` (je Zeile `Kennung Zahl Merkmal`, **kein Dateiname**). Der
nächste Durchgang nimmt sie ganz normal wieder mit — die Liste macht niemanden
„verdächtig", es gibt dafür keine Einzeldurchgänge, und der Durchgang selbst gilt als
vollständig (kein Abbruch). Ein Office-Original wartet mit seiner PDF.
Hat die Datei `KI4KI_MAX_VERSUCHE` (2) Fehlversuche, legt „Sperre setzen" sie **vor**
der nächsten Wandlung in den Parkplatz, Grund „Texterkennung voruebergehend gestoert"
mit dem letzten Merkmal (die PDF des Originals geht mit). Liegt die Datei nicht mehr im
Eingang (abgelegt, geparkt, weggeräumt), fällt ihre Zeile weg — **ein späterer Erfolg
löscht den Zähler**.

**Pause:** Nach einem Durchgang mit vorübergehender Störung wartet die Aufnahme
`KI4KI_STOERUNG_PAUSE_MIN` Minuten (Vorgabe 5, `0` = aus, höchstens 60), bevor sie weitermacht
(Marke `/files/json/.lauf.stoerung.pause`). Sie setzt dabei **keine** Sperre und zählt
nichts als Abbruch; der Zeitplan fragt jede Minute wieder. Das hilft gegen kurze
Störungen (Docling startet nach einem Absturz neu, der Grafikspeicher ist einen Moment
voll). Gegen Speichermangel, der **bleibt**, hilft Warten nicht: Ollama hält seine
Modelle dauerhaft (`OLLAMA_KEEP_ALIVE=-1`, und die Aufrufer schicken selbst
`keep_alive` 24 h). Dann parkt die Zählung die Datei — siehe „Woran es liegt" unten.

**Dauerhaft** bleibt alles wie bisher: nach `aussortiert/`, Grund im `aussortiert.log`
(„Textextraktion gescheitert – …").

**Woran man es erkennt** (`docker logs ki4ki-n8n`, nur Zahlen und Merkmale, keine Namen):

- `[Stoerung] N Datei(en): Texterkennung voruebergehend gestoert (speicher 2, dienst 1) - sie bleiben in input/ …`
- `[Stoerung] N Datei(en) nach KI4KI_MAX_VERSUCHE voruebergehenden Fehlern der Texterkennung in den Parkplatz gelegt …`
- `[Sperre] KI4KI-ABBRUCH: Pause nach einer voruebergehenden Stoerung der Texterkennung …`

**Zurückholen** wie in 5.1 (`sh bau/parkplatz-liste.sh`, dann zurück nach `input/`) —
sinnvoll, sobald die Texterkennung wieder stabil läuft. Was in der ersten Nacht schon
mit diesen Gründen in `aussortiert/` gelandet ist, wird **nicht** automatisch
zurückgeholt: Diese Dateien von Hand aus `aussortiert/` nach `input/` legen.

**Zwei Fehler, die vorher gar nicht als Fehler galten:**

- Scheitert der Aufruf an **Tika** (Word-Altformate, RTF, Text), entstand bisher aus der
  Fehlermeldung ein „Text" (`| error | … [object Object]`) über dem Mindestmaß — die
  Datei wurde als Dokument hochgeladen. Jetzt ist es ein Fehler „Tika HTTP-Fehler: …"
  und wird wie oben eingeordnet.
- Scheitert der **Zweitversuch** von Docling am HTTP-Aufruf, nennt die Fehlerzeile jetzt
  den HTTP-Fehler statt nur „ohne Status: kein Text geliefert".

**Alte Zähler:** Liegt **nichts** im Eingang und läuft kein Durchgang, löscht „Sperre
setzen" die Störungsliste ganz — keine Datei braucht dann noch einen Zähler, und eine
später unter demselben Pfad abgelegte Datei beginnt bei null.

### 5.3 Grafikspeicher für die Texterkennung

**Was passiert:** Liegen beim Start eines Durchgangs mindestens `KI4KI_ENTLADEN_AB`
Dateien im Eingang (Standard 10, `0` = aus), nimmt der Baustein „Dateien zurueckholen"
das Chatmodell `KI4KI_CHATMODELL` aus der Grafikkarte — **vor** der Wandlung:

1. Er fragt Ollama, was geladen ist (`/api/ps`). Ist das Chatmodell nicht geladen,
   geschieht nichts weiter, auch keine Protokollzeile.
2. Ist es geladen, schickt er `/api/generate` mit `keep_alive: 0` und ohne Text — das
   entlädt, ohne zu rechnen. Im n8n-Protokoll steht dann
   `[GPU] Chatmodell entladen (N Dateien im Eingang)` — nur die Zahl, kein Name.
3. Scheitert eine der beiden Anfragen, steht dort `[GPU] Chatmodell nicht entladen (…) -
   der Durchgang laeuft weiter.` — der Durchgang läuft normal weiter.

Höchstens einmal je Durchgang. Die Anzahl stammt aus der Zählzeile von „Sperre setzen"
(`MASSENLAUF:`/`Normallauf: N Dateien im Eingang`).

**Nie entladen** werden die Modelle, die die Aufnahme selbst ruft
(`KI4KI_AUFNAHME_MODELLE`, Standard `gemma4:12b,gemma4:e2b,bge-m3:latest`:
Bildbeschreibung in Ablaufplan 2, Verschlagwortung in Ablaufplan 1, Einbettung). Ist
das Chatmodell eines davon, bleibt es geladen, und das Protokoll sagt
`[GPU] Chatmodell nicht entladen - es ist ein Modell der Aufnahme`.

**Der Preis:** Die nächste Chatfrage lädt das Modell wieder (einige Sekunden), und es
bleibt dann geladen, bis der nächste große Durchgang es wieder entlädt. Wer während
eines Massenlaufs ungestört chatten will, setzt `KI4KI_ENTLADEN_AB=0`.

**Wer ein anderes Chatmodell nutzt:** `KI4KI_CHATMODELL` ist standardmäßig
`OLLAMA_MODEL_PREF` von AnythingLLM (`qwen3.8:latest`). Wechselt das Modell der
Arbeitsbereiche, den Schalter mitziehen; ein Name ohne `:` gilt als `…:latest`. Leer =
nichts entladen.

## 6 · Schalter (`.env` im Projektordner, danach `docker compose up -d`)

Die `.env` enthält nur, was vom Standard abweicht — nach dem ersten Start sind das
drei Zeilen von `start.sh` (Compose-Datei, Benutzer- und Gruppen-Nummer). Jeder
Schalter, den man im Betrieb sinnvoll verstellt, steht mit Standardwert und
Erklärung in [`../.env.beispiel`](../.env.beispiel): Zeile in die `.env` kopieren,
`#` entfernen, Wert anpassen. (Darüber hinaus kennt der Quelltext interne Adressen
und Pfade — Container-Namen, Ablageorte —, die im Normalbetrieb niemand ändert;
sie stehen in der `docker-compose.yml`.)

| Schalter | Standard | Wirkung |
|---|---|---|
| `KI4KI_PROTOKOLL_EINSICHT` | `admin` | Konten (Komma-getrennt), die `/kpi`, `/rueckmeldungen`, `/protokoll`, `/selbstcheck` sehen dürfen — auch ohne Admin-Rolle. |
| `KI4KI_EINSICHT_ADMINS` | `1` | Jeder AnythingLLM-Administrator sieht diese Seiten automatisch. `0` = nur die Liste oben (strikte Trennung: der Betreiber sieht nicht, wer was gefragt hat). |
| `KI4KI_KONTAKT` | leer | Name/Mail des Ansprechpartners, den die Anlage bei Störfällen ohne Beleg nennt. |
| `KI4KI_GESPRAECH` | `1` | Gesprächsmodus (das Modell führt das Gespräch mit Werkzeugen des Proxys). `0` = alter Regel-Router. |
| `KI4KI_ABSICHT_MODELL` | `1` | Das Modell erkennt die Absicht einer Frage (Stufe 1). |
| `KI4KI_MODELLE_ERLAUBT` | leer | Modell je Bereich: Das in den Chat-Einstellungen eines Bereichs gewählte Sprachmodell gilt auch für die Antworten der Anlage in diesem Bereich. Erlaubt sind installierte Ollama-Modelle plus diese Liste. |
| `KI4KI_GESPRAECH_BUDGET` | `300` | Gesamtzeit je Frage in Sekunden; danach bricht die Anlage ehrlich ab (`KI4KI_GESPRAECH_TIMEOUT` = je Modellaufruf, `KI4KI_GESPRAECH_RUNDEN` = Werkzeug-Runden). |
| `KI4KI_MAX_UPLOAD` | `209715200` | Größte Datei beim Hochladen (200 MB). Steht ein Reverse-Proxy davor, muss dessen Grenze mitgezogen werden — siehe Abschnitt 2.4. |
| `KI4KI_BILDBESCHREIBUNG` | `aus` | Abbildungen bei der Aufnahme beschreiben lassen (~6 s je Bild). Bei `an` holt Docling zusätzlich das JSON; jede Beschreibung wird als maschinell erzeugt gerahmt, mit Bildnummer und Seite (`bildmarke.py`). |
| `KI4KI_FORMELN` | `aus` | Formeln als LaTeX erkennen (~6 min je Dissertation). |
| `KI4KI_MASSENLAUF_AB` | `6` | Ab so vielen Dateien im Eingang gilt ein Durchgang als Massenlauf: Formelerkennung aus, Dokumente auf `bilder-nachholen.txt`. Die Bildbeschreibung richtet sich nur nach `KI4KI_BILDBESCHREIBUNG`. |
| `KI4KI_MENGE_JE_LAUF` | `25` | Dateien je Durchgang. |
| `KI4KI_CLAIM_MINUTEN` | `180` | Nach so vielen Minuten gilt eine Datei in `input/` als von einem gescheiterten Durchgang liegengelassen und wandert nach `aussortiert/`. **Vor einem Massenlauf hochsetzen** — siehe Abschnitt direkt unter der Tabelle. Ein ungültiger Wert (leer, Buchstaben, `0`, negativ oder **mehr als sieben Stellen**) wird verworfen, dann gilt wieder 180; gültig ist 1 bis `9999999`. |
| `KI4KI_MAX_DATEI_MB` | `40` | Größere Quelldateien werden nicht gewandelt, sondern in den Parkplatz gelegt (Abschnitt 5.1). |
| `KI4KI_MAX_PAKET_MB` | `150` | Budget je Charge (Summe der Quellgrößen); mindestens eine Datei geht immer. |
| `KI4KI_MAX_TEXT_MB` | `20` | Gewandelter Text darüber: nicht hochladen, Datei in den Parkplatz. |
| `KI4KI_MAX_PAKET_TEXT_MB` | `30` | Summe der gewandelten Texte, die ein Durchgang hochlädt; der Rest bleibt in `input/` für den nächsten (mindestens eine Datei). |
| `KI4KI_MAX_VERSUCHE` | `2` | Schleifenbremse: Nach einem Abbruch werden die Dateien der Charge einzeln versucht; wer so oft **allein** abbricht, geht in den Parkplatz („Durchgang abgebrochen"). Dieselbe Zahl gilt für vorübergehende Störungen der Texterkennung („Texterkennung voruebergehend gestoert", Abschnitt 5.2). Gültig 1 bis 999 (höchstens drei Stellen), sonst gilt 2. Bei den vier MB-Schaltern fällt alles, was keine Zahl über 0 ist (leer, Buchstaben, `0`), auf den Standard zurück. |
| `KI4KI_STOERUNG_PAUSE_MIN` | `5` | Nach einem Durchgang mit vorübergehender Störung der Texterkennung so viele Minuten warten (ohne Sperre, Abschnitt 5.2). `0` = keine Pause; alles, was keine Zahl von 0 bis 60 ist, fällt auf 5 zurück. |
| `KI4KI_ENTLADEN_AB` | `10` | Ab so vielen Dateien im Eingang nimmt ein Durchgang das Chatmodell vor der Wandlung aus der Grafikkarte (Abschnitt 5.3). `0` = aus; keine ganze Zahl → 10. |
| `KI4KI_CHATMODELL` | `qwen3.8:latest` | Das Modell, das dabei entladen wird — wie `OLLAMA_MODEL_PREF` von AnythingLLM. Leer = nichts entladen. |
| `KI4KI_AUFNAHME_MODELLE` | `gemma4:12b,gemma4:e2b,bge-m3:latest` | Modelle der Aufnahme (Bildbeschreibung, Verschlagwortung, Einbettung); sie werden nie entladen. |
| `KI4KI_DOCLING_THREADS` | `12` | Prozessorkerne für Docling. |
| `KI4KI_GID` | `1000` | Gruppe, der die Dokumentordner gehören (für SFTP-Zugang). Eigentümer ist immer Benutzer-Nummer 1000. |
| `KI4KI_ROLLE_GLAETTEN` | `1` | Das Modell formuliert aus den drei Rollen-Feldern den Rollen-Absatz; `0` = die Vorlage gilt wörtlich. |

#### Vor einem Massenlauf: `KI4KI_CLAIM_MINUTEN` hochsetzen

Die Claim-Garantie ist ein Riegel gegen Endlosschleifen: Was länger als
`KI4KI_CLAIM_MINUTEN` in `input/` liegt, hat ein abgestürzter Durchgang
liegengelassen und wandert nach `aussortiert/` (mit Grund im `claim.log`).
Für den Alltag ist die Vorgabe 180 richtig — ein Durchgang dauert Minuten.

**Für einen Massenlauf ist sie zu knapp, und zwar rechnerisch, nicht
gefühlt.** Ein Durchgang nimmt höchstens `KI4KI_MENGE_JE_LAUF` (25) Dateien,
und es läuft ein Durchgang je Minute — allein daraus folgt für 6.151 Dateien
eine Untergrenze von 247 Minuten. Gemessen am `ctime`-Histogramm früherer
Läufe liegt der beste je erreichte Durchsatz bei **49 Dokumenten/h** (davor
34/h). Nach 180 Minuten sind also erst rund 100–150 Dateien durch. Weil alle
Dateien eines Massen-Einwurfs nahezu denselben `ctime` tragen, wandern die
übrigen Tausende dann **in einem Rutsch** nach `aussortiert/`.

**Richtwert:** `Dateien ÷ 34 Dok/h × 2` (Sicherheitsaufschlag), aufgerundet.

| Dateien | bei 34 Dok/h | Empfehlung `KI4KI_CLAIM_MINUTEN` |
|---|---|---|
| 500 | ~15 h | `1800` (30 h) |
| 1.785 | ~53 h | `6400` (~4,5 Tage) |
| 6.151 | ~181 h | `22000` (~15 Tage) |

Nach dem Lauf wieder auf `180` zurücksetzen — sonst bleibt der Riegel gegen
Endlosschleifen tagelang wirkungslos.

**Höchstens sieben Stellen: 1 bis `9999999`** (das sind 19 Jahre). Ein Wert
mit **acht oder mehr Stellen gilt als ungültig und fällt still auf 180 zurück** —
genau wie leer, `0`, negativ oder Buchstaben. Wer die Claim-Garantie
„abschalten“ will und `10000000` einträgt, bekommt deshalb **180 Minuten, also
das Gegenteil**; für „praktisch aus“ gehört `9999999` in die `.env`. Die
Warnzeile dazu erscheint nur in der n8n-Ausführung (Port 5678), nicht per Mail —
im Urlaub sieht sie niemand. Der Riegel bleibt bewusst so streng: unquotiert
wäre der Wert ein Einfallstor (`180 -delete` hinge ein zweites `find`-Argument
an, `abc` ließe die Claim-Garantie stillschweigend nie mehr greifen).

Weitere Schalter (`AUFFANGNETZ`, `E2B_ANTWORT`, `MODELL_ANZEIGE`, `NENNUNG_TILGEN`,
`BEREICH_HEILEN`, `LOESCHEN`, `PROTOKOLL_TAGE`) stehen mit Erklärung in `.env.beispiel`.
`KI4KI_POSITIVLISTE=sperren` (Fernverwaltung gesperrt) ist bewusst fest in der
`docker-compose.yml` und nicht per `.env` änderbar.

**Ohne Neustart änderbar:** `pruef-proxy/wortlisten.txt` (Auslöser-Wörter für
Bestandsfragen, Kennungen), die Rolle je Bereich (Oberfläche oder `prompt.md`,
wirkt binnen 5 Minuten), `kategorien.txt`, `metadaten.json`.

### Was ein Update überschreibt — und was nicht

`aktualisiere.sh` holt die neue Fassung, baut drei Container neu und startet alles
wieder. Es fasst **kein Volume** an: alles, was in der Oberfläche eingestellt wurde,
bleibt. Ersetzt wird, was zum Paket gehört.

**Bleibt (liegt im Volume `anythingllm-daten` oder in `dokumente/`):**

| | |
|---|---|
| Logo und Icon der Oberfläche | Datei in `storage/assets/` |
| Admin-Adresse, SMTP, Anzeigename der Anlage | `anythingllm.db` |
| Benutzer, Rollen, Zuweisungen | `anythingllm.db` |
| Bereiche mit Modus, **Sprachmodell**, Temperatur, topN | `anythingllm.db` |
| Gesprächsfäden und ihre Antworten | `anythingllm.db` |
| Dokumente, Archiv-PDFs, Katalog, `prompt.md`, `kategorien.txt` | `dokumente/`, `pruefdaten` |

**Wird ersetzt (gehört zum Paket):**

| | |
|---|---|
| **Die drei n8n-Ablaufpläne** | werden aus `n8n-workflows/*.json` neu importiert und aktiviert. Wer einen Ablaufplan in n8n ändert, verliert die Änderung — sie gehört in die Datei im Projektordner. |
| Der Kern-Prompt | kommt bei jedem Start aus `systemprompt.txt` (siehe unten) |
| Alle Dateien im Projektordner, die im Paket liegen | `git pull --ff-only`; lokale Änderungen lassen das Update abbrechen |

> Der Neustart von n8n bricht einen **laufenden Durchgang** ab. Das ist gewollt (sonst
> bliebe seine Sperre bis zu zwei Stunden verwaist), führt aber zu einer Fehlermeldung
> am abgebrochenen Baustein — etwa „The DNS server returned an error" bei
> `Bestand abfragen`. Kein Defekt: Der nächste Durchgang holt die Dateien nach.
> Wer es vermeiden will, aktualisiert bei leerem `input/`.

**Der Prompt eines Bereichs** besteht aus zwei Teilen, getrennt durch die Zeile
`## Rolle dieses Bereichs`. Wer das im Prompt-Feld der Oberfläche nicht beachtet,
verliert Arbeit:

| Geändert wird … | Überlebt `aktualisiere.sh`? |
|---|---|
| in der Oberfläche **unter** `## Rolle dieses Bereichs` | **ja** — beim Speichern nach `dokumente/<bereich>/prompt.md` geschrieben, ein Datenordner |
| `dokumente/<bereich>/prompt.md` direkt (Editor, SFTP) | **ja** |
| in der Oberfläche **über** der Zeile (der Kern) | **nein** — bei jedem Start aus `systemprompt.txt` neu gesetzt |
| `systemprompt.txt` im Projektordner | **nein** — die Datei gehört zum Paket, `git pull` setzt sie zurück |
| `dokumente/systemprompt.eigen.txt` | **ja** — siehe unten |

**Eigener Kern-Prompt:** Legt man `dokumente/systemprompt.eigen.txt` an, gilt
diese Datei statt der Fassung aus dem Paket. Sie liegt im Datenordner, also fasst
sie kein Update an. Beim Start steht dann im Protokoll `[Bereich] eigener
Kern-Prompt aus systemprompt.eigen.txt`. Ist die Datei leer oder fehlt sie, gilt
wieder die Paketfassung.

## 7 · Rechte

- **Rollen** kommen aus AnythingLLM: Administrator, Manager, Standard. Ein
  Standard-Benutzer sieht nur die Bereiche, die ihm ein Administrator zuweist
  („erst freigeben, dann sichtbar"); Administratoren sehen alle Bereiche, ohne dass
  sie in der Mitgliederliste eines Bereichs stehen.

  | Rolle | sieht | fragt | lädt hoch, löscht Dokumente |
  |---|---|---|---|
  | Administrator | alle Bereiche | ja | ja |
  | Manager | die zugewiesenen | ja | ja |
  | Standard | die zugewiesenen | ja | **nein** |

  Wer Dokumente einlegen soll, ohne die ganze Anlage verwalten zu dürfen, bekommt
  **Manager**. Die Oberfläche blendet den Hochladen-Button für Standard-Konten aus;
  der Prüf-Proxy weist einen Versuch zusätzlich mit HTTP 403 ab — sonst könnte ein
  Konto an der Oberfläche vorbei Dokumente einschleusen, und ein eingeschleustes
  Dokument ist in dieser Anlage ein gefälschter Beleg.
- **Bereichsgrenze:** Jede Anfrage antwortet nur aus den Dokumenten des Bereichs, in dem
  sie gestellt wird — nie aus anderen Bereichen, auch wenn das Konto sie sehen dürfte.
  Ein leerer Bereich bleibt leer (Chat-Modus: Allgemeinwissen; Abfrage-Modus: „nicht gefunden").
- **Durchsetzung:** Der Proxy bindet die Berechtigung an jede Anfrage und prüft sie
  an jedem Ausgabeweg (Antwort, Beleg-Link, Seitenbild, Abbildung, Bestandsliste,
  Export). `python3 pruef-proxy/wegabgleich.py` prüft das maschinell im Quelltext.
- **Einsicht in Protokoll und Kennzahlen** haben alle Administratoren sowie die Konten
  in `KI4KI_PROTOKOLL_EINSICHT`. Soll der Betreiber nicht sehen können, wer was gefragt
  hat (Zusage an eine Personalvertretung), `KI4KI_EINSICHT_ADMINS=0` setzen — dann gilt
  nur die Liste.
- **Rolle eines Bereichs ändern** dürfen Konten mit Einsichtsrecht.
- **Metadaten je Dokument** (`metadaten.json`): `freigabe` (entwurf/geprüft/freigegeben/archiviert),
  `owner`, `version`, `gueltig_bis`, `ki: nein` (für die KI ausschließen). In `bereich.json`:
  `"nur_freigegebene": true`, `"abgelaufene_ausschliessen": true`. Greift in jeder Zugriffsprüfung.
- Die externe Fernverwaltung von AnythingLLM (`/api/v1/admin`, `/api/v1/system`) ist
  gesperrt; Benutzerverwaltung über die Oberfläche funktioniert normal.

## 8 · Sichern und zurückspielen

**Was gesichert werden muss** — ein unvollständiges Backup lässt sich nicht wiederherstellen:

1. `.secrets.env` (ohne sie ist jeder ausgesperrt) — `.secrets.n8n.env` enthält nur den API-Schlüssel und wird aus ihr neu erzeugt
2. der Projektordner `~/ki4ki` (ohne `dokumente/`, das ist Punkt 4)
3. die Volumes `ki4ki_anythingllm-daten` (Wissensspeicher), `ki4ki_n8n-daten`
   (Ablaufpläne), `ki4ki_pruefdaten` (Protokoll, Katalog, Belege)
4. der Ordner `dokumente/`

Die Modell-Volumes (`ki4ki_modelle`, `ki4ki_docling-modelle`) laden sich bei Bedarf neu.

**Konsistent sichern** (die Dienste schreiben laufend, deshalb kurz anhalten):

```bash
cd ~/ki4ki && docker compose stop
for v in anythingllm-daten n8n-daten pruefdaten; do
  docker run --rm -v ki4ki_$v:/v -v "$PWD/backup":/b alpine tar czf /b/$v.tgz -C /v .
done
docker compose start
```

**Zurückspielen:** Volume anlegen, Archiv hineinentpacken, starten:

```bash
docker run --rm -v ki4ki_pruefdaten:/v -v "$PWD/backup":/b alpine tar xzf /b/pruefdaten.tgz -C /v
docker compose up -d
```

Regelmäßig sichern (nächtlicher `cron`) und die Wiederherstellung einmal geübt
haben — ein nie zurückgespieltes Backup ist kein Backup.

## 9 · Aktualisieren

```bash
cd ~/ki4ki && ./aktualisiere.sh
```

Holt die neue Fassung, baut die eigenen Dienste, spielt die Ablaufpläne ein und
startet neu. Daten, Gespräche, Belege, Protokoll und `.secrets.env` bleiben. Nicht
während eine Aufnahme läuft. Hat sich der Kern-Prompt geändert:
`./prompt_aktualisieren.sh` rollt ihn auf bestehende Bereiche aus;
`./bereiche_nachziehen.sh` bringt bestehende Bereiche auf die geprüften Einstellwerte
(die Anlage fasst bestehende Bereiche sonst nie an).

## 10 · Wenn etwas hakt

| Symptom | Nachsehen |
|---|---|
| Dokumente kommen nicht an | `http://<server>:3001/kpi` unten; `dokumente/<bereich>/aussortiert/aussortiert.log`; `docker compose logs -f n8n` bzw. `docling` |
| Läuft alles? | `docker compose ps` — Spalte Status/Health; `curl -s localhost:3001/pruef-status` |
| Antworten ohne Belege | Bereich prüfen: Modus „Abfrage", Prompt enthält den Kern (`./prompt_aktualisieren.sh`) |
| Alles plötzlich 10× langsamer | Grafikkarte: `curl -s localhost:3001/pruef-status` → `gpu.warnung`; im Log `[GPU] `. Der Proxy prüft alle 10 Minuten, ob die Modelle im Grafikspeicher liegen. |
| Modell antwortet nicht | `docker compose logs -f ollama` und `nothink-proxy` |
| **Platte voll — und die Aufnahme meldet „0 zu verarbeiten", obwohl der Eingang voll ist** | Fast immer die n8n-Ausführungshistorie. Siehe **10.1** darunter: erkennen, aufräumen, dauerhaft deckeln. |
| Aufnahme steht seit Stunden | Laufsperre `/files/json/.lauf.sperre` im n8n-Container; löst sich nach 120 Minuten selbst, `aktualisiere.sh` räumt sie nach dem Neustart weg |

### 10.1 · Platte voll durch die Ausführungshistorie von n8n

**Woran man es erkennt.** Zwei Zeichen, die zusammengehören:

1. Die Aufnahme meldet Durchgang für Durchgang **„0 zu verarbeiten"**, obwohl in
   `dokumente/<bereich>/input/` Dateien liegen — ein **Phantom-Durchgang**. Er sieht
   grün aus: Der Lade-Baustein scheitert, steht aber auf „bei Fehler weiterlaufen",
   und aus dem Fehler wird ein leeres Ergebnis.
2. Im Protokoll des Durchgangs steht
   **`ENOSPC: no space left on device, mkdir '.../executions/<nummer>'`**.

Nachsehen, in dieser Reihenfolge:

```bash
df -h                                   # steht /dev/sda3 auf 100 %?
docker system df
docker exec ki4ki-n8n du -sh /home/node/.n8n/storage
docker exec ki4ki-n8n du -sh /home/node/.n8n/storage/workflows/*
docker exec ki4ki-n8n sh -c 'ls /home/node/.n8n/storage/workflows/*/executions | wc -l'
```

- Der Ablaufplan las **erst alles, dann begrenzte er**. „Daten vom Server laden"
  holte jede Datei des Eingangs vollständig in den Speicher, und erst danach schnitt
  „Menge begrenzen" auf `KI4KI_MENGE_JE_LAUF` (25) zu. Mit
  `N8N_DEFAULT_BINARY_DATA_MODE=filesystem` landet alles Gelesene je Durchgang auf
  der Platte. Bei 5.837 Dateien (18 GB) im Eingang waren das **18 GB je Durchgang**,
  und ein Durchgang läuft jede Minute. Jetzt wird die **Liste** ohne Inhalte geholt
  (`find`), auf 25 begrenzt — und erst **hinter der Sperre** werden genau diese 25
  Dateien gelesen: rund **106 MB** statt 18 GB. Leerläufe lesen gar nichts mehr.
- Es war **kein Aufräumen eingestellt**. Ab Werk räumt n8n erst bei 10.000
  Ausführungen oder 336 Stunden auf — 8.355 Ordner lagen darunter, der Deckel hat
  also nie gegriffen. Jetzt stehen in der `docker-compose.yml` beim Dienst `n8n`:
  `EXECUTIONS_DATA_PRUNE`, `EXECUTIONS_DATA_MAX_AGE` (48 Stunden),
  `EXECUTIONS_DATA_PRUNE_MAX_COUNT` (200),
  `EXECUTIONS_DATA_PRUNE_SOFT_DELETE_INTERVAL` (15 Minuten) und
  `EXECUTIONS_DATA_PRUNE_HARD_DELETE_INTERVAL` (5 Minuten). Alle fünf sind über die
  `.env` verstellbar, Erklärung in [`../.env.beispiel`](../.env.beispiel).

### Das Mengengerüst — nachgemessen, nicht geschätzt

| | Dateien | Summe | Mittel |
|---|---:|---:|---:|
| Eingang `/files/dokumente/*/input` | 300 | 0,42 GB | **1,42 MB** |
| Gesamtbestand `/files/dokumente` | 6.798 | **28,67 GB** | **4,22 MB** |

Schwergewichte im Gesamtbestand: **69** Dateien über 50 MB (zusammen 11,64 GB),
**43** über 100 MB, **27** über 150 MB (nicht 14), größte **539 MB**.

**Die Rechnung für den Deckel.**

- Ein voller Durchgang liest 25 Dateien: im Mittel 25 × 4,22 MB = **rund 106 MB**.
- Frei auf `/dev/sda3` nach dem Aufräumen: **117 GB** von 251 GB. Für
  Ausführungsdaten geben wir höchstens ein Drittel her: **rund 39 GB**.
- 500 × 106 MB = **53 GB** → über dem Budget. 200 × 106 MB = **21 GB** → passt.
  Deshalb steht `EXECUTIONS_DATA_PRUNE_MAX_COUNT` jetzt auf **200**.

**`MAX_COUNT` ist kein Byte-Deckel.** Er zählt Durchgänge. Die **25 schwersten
Dateien des Bestands wiegen zusammen 7,71 GB** — so viel kann ein *einzelner*
Durchgang auf die Platte schreiben, das 73-fache des Mittels. 200 × 7,71 GB wären
1,5 TB; die gibt es nicht. Was die Bytes wirklich begrenzt, ist **`MAX_AGE`**: bei
den gemessenen 34–49 Dokumenten je Stunde passen in 48 Stunden höchstens
49 × 48 = **2.352 Dokumente**, und die 2.352 schwersten Dateien des Bestands wiegen
zusammen **27,3 GB** — ebenfalls unter den 39 GB. 2.352 / 25 = **95 volle
Durchgänge**, also greift `MAX_COUNT` = 200 im Alltag gar nicht; er ist der Notnagel
für einen Durchsatzsprung.

**Wenn der Bestand oder der Durchsatz wächst:** `MAX_AGE` senken (24 statt 48
halbiert das Fenster), nicht `MAX_COUNT`. Und einen einzelnen schweren Durchgang
deckelt nichts: mit der Schonfrist von einer Stunde und rund zwei vollen Durchgängen
je Stunde hängen höchstens drei davon gleichzeitig in der Schwebe — **rund 23 GB
Spitze**. Das passt heute; man muss es nur wissen.

**Wie man aufräumt**, wenn es schon passiert ist:

1. **Erst Platz schaffen, dann neu starten.** Ein n8n, das nicht schreiben kann,
   repariert sich nicht selbst.
   ```bash
   # 1) Was ist überhaupt da?
   docker exec ki4ki-n8n du -sh /home/node/.n8n/storage/workflows/*
   # 2) Die Ausführungsdaten des Aufnahme-Plans wegräumen.
   #    NUR den Unterordner "executions" - daneben liegen keine Nutzdaten,
   #      die Dokumente selbst stehen in dokumente/ und sind davon nicht berührt.
   docker exec ki4ki-n8n sh -c 'rm -rf /home/node/.n8n/storage/workflows/*/executions'
   df -h
   ```
2. **Deckel setzen und n8n neu starten.** Die Einträge in der Datenbank räumt n8n
   dann selbst weg — vormerken alle 15 Minuten, löschen alle 5:
   ```bash
   docker compose up -d n8n     # übernimmt die EXECUTIONS_*-Einstellungen
   docker compose logs -f n8n   # „Soft-deleted … executions" / „Hard-deleted …"
   ```
   Die Liste im Editor kann vorher kurz Durchgänge zeigen, deren Daten schon
   gelöscht sind. Das ist die Folge von Schritt 1 und erledigt sich mit dem
   Aufräumen; die Dokumente selbst sind davon nie betroffen.
3. **Schonfrist beachten:** `EXECUTIONS_DATA_HARD_DELETE_BUFFER` (ab Werk 1 Stunde)
   schützt alles, was jünger als eine Stunde ist — damit man einen frischen Fehler
   noch ansehen kann. Direkt nach dem Setzen der Deckel ist der Platz also nicht
   sofort vollständig zurück.
4. **Die Laufsperre prüfen.** Ein Durchgang, der an `ENOSPC` gescheitert ist, kann
   `/files/json/.lauf.sperre` liegengelassen haben. Sie löst sich nach 120 Minuten
   selbst; `./aktualisiere.sh` räumt sie nach dem Neustart weg.

> **Die Binärdaten bleiben bewusst auf der Platte** (`N8N_DEFAULT_BINARY_DATA_MODE=filesystem`),
> obwohl 25 Dateien auch in den Arbeitsspeicher passen würden. Ohne diesen Schalter
> legt n8n sie base64 **in** `database.sqlite`, und SQLite gibt gelöschten Platz ohne
> `VACUUM` nie an das Dateisystem zurück — das Aufräumen liefe dann ins Leere. Auf der
> Platte löscht es wirklich.

**Selbst-Check:** `docker exec ki4ki-pruef-proxy python3 /app/selbstcheck.py [<bereich> <anzahl>]`
stellt zufällige Fragen aus dem eigenen Bestand und prüft mechanisch, ob Belege
und Bestandslisten stimmen. Ampel-Bericht unter `http://<server>:3001/selbstcheck`.

## 11 · Kennzahlen und Protokoll

- `/kpi` — eine Seite: Anteil belegter Antworten, Trefferquote, Eskalationsquote,
  Zeit bis zur ersten Quelle, Störfälle, Rückmeldungen, Nutzung je Tag, Aufnahme je
  Bereich. `/kpi?format=json`, Zeitraum `/kpi?seit=2026-08-01&bis=2026-08-31`.
- `/rueckmeldungen` — alle Daumen und Meldungen mit Frage, Antwortauszug, Fundstellen.
- `/protokoll` — Rohdaten; `/protokoll/ausfuhr?format=csv` als Tabelle;
  `/protokoll/eigenes` zeigt jedem Angemeldeten nur die eigenen Vorgänge.
- Das Protokoll ist eine Hash-Kette (fälschungssicher, pseudonymisierte Konten),
  Aufbewahrung `KI4KI_PROTOKOLL_TAGE` (90).

> **„Nicht gefunden" auf `/kpi`? Das ist kein Fehler.** Diese Seiten verstecken sich
> absichtlich vor Konten ohne Einsichtsrecht — sonst verrät schon die Fehlermeldung,
> dass es sie gibt. Einsicht haben: alle Konten in `KI4KI_PROTOKOLL_EINSICHT` (Standard
> `admin`) **und** jeder AnythingLLM-Administrator (abschaltbar mit
> `KI4KI_EINSICHT_ADMINS=0`). Wer als gewöhnlicher Benutzer angemeldet ist — auch als
> Vorführ- oder Gastkonto — bekommt „Nicht gefunden". Abhilfe: mit einem Admin-Konto
> anmelden, nicht das Vorführkonto berechtigen. Der Proxy schreibt jede Abweisung mit
> dem Grund ins Protokoll (`docker logs ki4ki-pruef-proxy | grep Einsicht`).

## 12 · Sicherheit

1. **HTTPS davor:** ein Reverse-Proxy (Caddy/nginx) mit TLS vor Port 3001 — sonst
   laufen Passwörter und Antworten im Klartext übers Netz. Einrichtung und die
   drei kritischen Einstellungen: Abschnitt 2.4.
2. **Ports begrenzen:** 3001 (Nutzer) und 5678 (n8n) nur im LAN/VPN. n8n ist eine
   zweite Admin-Tür mit Dateizugriff und dem API-Schlüssel — stärker absichern.
3. **Kein Datenabfluss:** Nach dem ersten Start braucht kein Dienst Internet;
   ausgehenden Verkehr per Firewall sperren ist möglich. Telemetrie ist aus.
4. `.secrets.env` bleibt `chmod 600`, nie in Git oder Klartext-Backups.

Ausgehende Verbindungen nur beim ersten Start: Docker Hub, `ghcr.io` und
**`docker.n8n.io`** (Programm-Abbilder), `ollama.com` (Modelle), `huggingface.co`
(Docling-Modelle), `nvidia.github.io` (GPU-Brücke) sowie `github.com` für das Paket
selbst. Fehlt Docker auf dem Server, holt `start.sh` zusätzlich das offizielle
Installationsskript von `get.docker.com`. Wer Air-Gap braucht, spiegelt das vorab —
**alle sechs Ziele**, `docker.n8n.io` wird dabei gern übersehen.

## 13 · Datenschutz

Dokumente, Fragen und Antworten verlassen den Server nicht. Das Protokoll enthält
Frage, Antwort und Belege mit pseudonymisierter Konto-Kennung. Weil es eine
Hash-Kette ist, lassen sich einzelne Einträge nicht herauslöschen — für
Betroffenenrechte deshalb eine Aufbewahrungsfrist festlegen und die Kette
turnusmäßig verwerfen statt Zeilen zu löschen.

Für den Datenschutzbeauftragten üblich: Verzeichnis von Verarbeitungstätigkeiten,
TOM-Dokument (TLS, Zugriffsbeschränkung, Backup-Verschlüsselung), Datenflussdiagramm
inklusive der Erststart-Verbindungen; bei Fernzugriff für Support eine Klärung zur
Auftragsverarbeitung. Ferndiagnose läuft über VPN oder SSH mit benannten Konten —
die Anlage muss dafür nichts nach außen öffnen.

## 14 · Abnahme von null (Wipe-Test)

Die Lieferzusage ist: ein Partner wird mit dem Paket allein startklar. Vor einer
Weitergabe deshalb einmal alles wegwerfen und von vorn aufbauen.

**Wegwerfen** (als der Benutzer, dem `~/ki4ki` gehört):
```bash
cd ~/ki4ki && docker compose down -v     # Container und Datenvolumes; ki4ki_modelle darf bleiben (spart ~20 min)
docker volume ls | grep ki4ki
cd ~ && mv ki4ki ki4ki.alt-$(date +%F)    # Dokumente liegen darin unter dokumente/
```

**Aufbauen:** `git clone … ~/ki4ki && cd ~/ki4ki && ./start.sh`, ein Passwort.

**Prüfen, in dieser Reihenfolge:**
1. Anmeldung `admin`, Bereich „Wissensdatenbank" vorhanden, `dokumente/wissensdatenbank/` mit Unterordnern.
2. Bereich anlegen mit den drei Rollen-Feldern, Modus Abfrage → Chat-Einstellungen zeigen Modus und Prompt mit „Rolle dieses Bereichs".
3. Nach `input/` legen: drei PDFs (Norm, Scan, Leitfaden), eine Prüfungs-Excel, eine `.docx`, eine `.pptx`, eine PDF in `input/Normen/`. Nach 5–10 Minuten: alles in `archiv/`, `aussortiert.log` leer, `/kpi` zeigt „alles eingeräumt".
4. „Was haben wir im Bestand" → Tabelle mit Kategorie und Themen; die Datei aus `input/Normen/` als Norm/Richtlinie; Word/PowerPoint als „Word → PDF · n S.".
5. „Stell mir eine Prüfungsfrage" → Antwort → „weiter" → „warum?".
6. Fachfrage → belegte Antwort, Beleg-Link klicken, gelbe Markierung. „Zeig mir ein Diagramm aus …".
7. „Welche Normen haben wir?", „Was habt ihr zum Thema …?".
8. Daumen runter mit Grund → `/rueckmeldungen` zeigt den Eintrag; `/kpi` und `/protokoll` laden; `/selbstcheck` nach einem Selbst-Check-Lauf.
9. Bereich löschen → Ordner verschwindet; Datei nach `loeschen/` → verschwindet aus Bestand und Archiv.
10. `./aktualisiere.sh` läuft ohne Fehler durch, alle Container „Up".

## 15 · Support und Lizenzen

Support über den KI4KI-Ansprechpartner. Lizenzen der Bausteine: [`LIZENZEN.md`](../LIZENZEN.md)
— dort auch die Frage Docker Engine (frei) gegen Docker Desktop (lizenzpflichtig ab
Unternehmensgröße) und die n8n-Lizenz (interner Betrieb gedeckt; ein vermarktetes
Produkt mit fest verbautem n8n wäre vorher zu prüfen).
