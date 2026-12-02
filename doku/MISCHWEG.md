# Mischweg: Vektorsuche als zweite Quelle der Bestandssuche

## Ziel

Die Bestandssuche von KI4KI (Weg B) findet über das Wortverzeichnis oft zu schmal: falsche oder fehlende Wortstämme,
englische Dokumente, Bilder statt Text. Die Vektorsuche (Weg A) findet breiter, belegt aber schlechter.
Der Mischweg nimmt die Treffer der Vektorsuche als zusätzliche Kandidaten in die Bestandssuche auf. Das Modell
sieht dabei weiter die echte Seite aus dem Seitenspeicher, nie das Vektorstück; Belegprüfung, Links und
„Quelle korrigiert“ bleiben unverändert.

## Ablauf

2. Treffer filtern:
   - nur Dokumente aus `namen` (Bereich) und mit Recht (`dokument_erlaubt`);
   - bei kundengebundenen Fragen nur Dokumente mit dem Namensteil (`bindende_namensteile`, `traegt_namensteil`);
     die Bindung kommt aus der Frage; nur bei echten Folgefragen (Anschluss mit „Und …“, Rückverweis, kurz
     ohne eigenen Gegenstand, Frage an ein bestimmtes Dokument) aus dem Kunden des Faden-Dokuments oder der
     vorigen Frage; Norm-, Fach- und Querfragen erben nichts; als Kunde zählt nur der Kundenteil eines Namens
     mit Auftragsnummer, Normbezeichnungen binden nie;
     „außer <Kunde>“ und klare Querfragen binden nicht;
   - bei kundenübergreifenden Fragen gilt die bestehende Streuung.
3. Seite bestimmen: das Stück im Seitentext suchen (Lage → Seite, mehrere kurze Proben, Trennungen
   normalisiert). Nur bei Seiten aus der Aufnahme (ohne PDF-Schlüssel) dürfen die `[Seite N]`-Marken im Stück
   die Seite schätzen (Seite plus Folgeseite); bei pdftotext-Seiten sind die Marken gedruckte Seitenzahlen.
   Ohne Seite: Treffer verwerfen. Fragt die Frage einen Normteil oder eine Ausgabe, nur passende Seiten.
4. Einreihen: Wortsuche und Vektorsuche im Reißverschluss, Vektorplätze höchstens `KI4KI_VEKTOR_PLAETZE`
   (Vorgabe 4) von `hoechstens`. Doppelte über (Dokument, Seite) entfernen.
5. Rückfall: Liefert die Wortsuche keine Kandidaten, füllt die Vektorsuche alle Plätze.
6. Fehler oder Zeitüberschreitung der Vektorsuche: still weiter mit der Wortsuche; Messzeile vermerkt es.

## Schalter

| Schalter | Vorgabe | Wirkung |
|---|---|---|
| `KI4KI_VEKTOR_PLAETZE` | 4 | Vektorplätze je Bestandssuche |
| `KI4KI_VEKTOR_TOPN` | 12 | Treffer der Vektorsuche |
| `KI4KI_VEKTOR_SCHWELLE` | 0.25 | Mindestähnlichkeit |

Die Einstellungen des Bereichs in AnythingLLM bleiben unverändert.

## Grenzen

- Der Aufruf zählt nicht zum Werkzeug-Deckel, steht aber unter der Frist (`fuer_werkzeug()`).
- Werkzeugtext je Treffer wie heute (`=== Titel, Seite N ===`, höchstens 2.500 Zeichen).
- Keine neuen Nutzertexte. Ein Hinweis ans Modell, falls nötig, geht über den Prompt Engineer.

- Neues, ungesehenes Set 6; Wege A, B, BV; drei Blindprüfer (Fachlichkeit, Belege, Nutzen).
- Erfolg, vorher festgelegt:
  - BV gegen A: mindestens 19 von 36 Platz-1-Stimmen;
  - BV vor B;
  - „nicht belegt“ nicht höher, verlinkte Belege mindestens wie bei B;
  - kein fremder Kunde in Antworten auf kundengebundene Fragen;
  - Median höchstens 50 s, keine zusätzliche Zeitgrenze.
