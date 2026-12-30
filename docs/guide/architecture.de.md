<p align="center">
  <a href="architecture.ru.md"><kbd>Русский</kbd></a>
  <a href="architecture.en.md"><kbd>English</kbd></a>
  <a href="architecture.zh-CN.md"><kbd>中文（简体）</kbd></a>
  <a href="architecture.ja.md"><kbd>日本語</kbd></a>
  <a href="architecture.de.md"><kbd><strong>Deutsch</strong> ✓</kbd></a>
</p>

<p align="center">
  <a href="../../README.de.md">← README</a> ·
  <a href="features.de.md">Funktionen</a> ·
  <a href="setup.de.md">Start</a>
</p>

# Architektur und Synchronisierung

## So funktioniert das gemeinsame System

<p align="center">
  <a href="https://donkiton.github.io/rem_card/codemap/codemap.html"><img src="../assets/readme/remcard-workflow.de.svg" width="100%" alt="Ärztlicher Arbeitsplatz, Pflege und OP nutzen einen gemeinsamen Datenordner mit medizinischer Datenbank, Einstellungen und Sicherungen"></a>
</p>

RemCard ist eine **PySide6**-Desktopanwendung mit einem gemeinsamen Datenordner. Die gemeinsame SQLite-Datenbank liegt im lokalen Netzwerk der Organisation. Für den regulären Betrieb der Arbeitsplätze wird kein separater Webserver benötigt. Die Anwendung gliedert sich in **Oberfläche → Dienste → DAO → SQLite**.

### Ärztlicher Dienst und Pflege im Netzwerkbetrieb

1. **Speichern.** RemCard erfasst den klinischen Auftrag zunächst in einem geschützten Journal auf dem eigenen PC und führt ihn im Hintergrund in der gemeinsamen Datenbank aus. Eine Transaktion speichert die Änderung und die Quittung mit der Auftrags-ID. Erst der erfolgreiche `COMMIT` bestätigt die Speicherung.
2. **Aktualisierung anderer Arbeitsplätze.** Trigger schreiben in derselben Transaktion Benachrichtigungen in `change_log`. `DataUpdateMonitor` erkennt Änderungen, `SyncCoordinator` verwirft veraltete Daten, und der Arbeitsplatz liest den benötigten Snapshot erneut ein. Cache-Dateien werden nicht zwischen Rechnern übertragen.
3. **Schneller Lesezugriff.** `ReadCoordinator`, Snapshots und ein lokaler Cache beschleunigen die Anzeige. Die erste lokale Replik entsteht über die SQLite Backup API; danach werden kleine Änderungen auf eine separate lokale Kandidatenkopie angewendet. Diese wird geprüft und ersetzt die bisherige Kopie atomar; bei Überschreitung von Grenzwerten oder Inkompatibilität erfolgt eine vollständige Kopie. Die Replik dient ausschließlich dem Lesen. Liegt ihre Version hinter dem erforderlichen Stand zurück, wird aus der zentralen Datenbank gelesen. Maßgeblich für klinische Daten bleibt der zentrale Datensatz nach `COMMIT`. Nach drei aufeinanderfolgenden Fehlern beim Aktualisieren der Replik zeigt RemCard eine Warnung an. Reguläre Aufschübe bei belegter Datenbank zählen nicht mit.
4. **Reaktionsfähigkeit.** Das Laden von Snapshots, Schreibvorgänge über das Netzwerk, Analysen und PDF-Erstellung nutzen Hintergrundaufgaben. Verspätete Ergebnisse werden geprüft, bevor sie auf den geöffneten Patienten oder den ausgewählten Zeitraum angewendet werden.
5. **Wiederherstellung.** Bei der nächsten Anmeldung gleicht RemCard offene Aufträge mit den Quittungen in der gemeinsamen Datenbank ab. Geht die Antwort nach dem Speichern verloren, verhindert die Quittung einen doppelten Eintrag. Siehe [Vorgehen bei Störungen](../exit_recovery.md) (auf Russisch).

Im [Notfallbetrieb der Intensivstation](../emergency_runbook.md) arbeiten Ärzte und Pflegekräfte mit einer eigenen lokalen Datenbank und bestätigen die Übertragung. Im [OP](../operblock-local-first.md) wird das Protokoll immer auf dem jeweiligen PC geführt. Nach Freigabe des OP-Tisches wird der abgeschlossene Fall im Hintergrund ins gemeinsame Archiv übertragen.

### Wo sich die Implementierung befindet

| Verzeichnis | Zuständigkeit |
| --- | --- |
| [`ui/`](../../ui/) | Ärztliche und pflegerische Arbeitsplätze, OP, Bereiche der Patientenkurve, Archiv, Eingriffe und Oberflächeneinstellungen. |
| [`services/`](../../services/) | Anwendungsoperationen, Berechnungen, Bilanz, Ernährung sowie Koordination von Lesezugriffen und Synchronisierung. |
| [`services/analytics/`](../../services/analytics/) | Kennzahlenregister, Abfragen, Kohorten, Vergleiche, Statistiken und Diagrammdaten. |
| [`data/`](../../data/) | DAO, Modelle, Stammdaten und separate Einstellungsdatenbank. |
| [`app/`](../../app/) | Start und Rollen, Pfade, SQLite-Infrastruktur, Replik, Sicherungen, Notfallmodi, Protokolle und Updates. |
| [`scripts/`](../../scripts/), [`tests/`](../../tests/) | Build und Veröffentlichung, CI, Qualitätsprüfungen, automatisierte Tests und Sicherheitsszenarien. |

Der ausführliche [Vertrag zur maßgeblichen Datenquelle und Synchronisierung](../source_of_truth_and_sync_contract.md) beschreibt Transaktionsgrenzen, Aktualität der Replik und Cache-Regeln.

## Interaktive Architekturkarte

<p align="center">
  <a href="https://donkiton.github.io/rem_card/codemap/codemap.html"><strong>Interaktive RemCard-Karte öffnen →</strong></a><br>
  <sub>26 Hauptmodule · 54 belegte Verbindungen · 8 durchgängige Abläufe</sub>
</p>

Wählen Sie einen Ablauf, um das Speichern von Anordnungen, eine Bestätigung durch die Pflege oder die Wiederherstellung nach einer Störung zu verfolgen. Weitere Abläufe zeigen die Aktualisierung auf einem zweiten PC und die Übertragung abgeschlossener OP-Fälle. Der Stand vom 23. September 2026 wurde anhand von Version 5.3.2 punktuell ergänzt. Ein Klick auf ein Modul zeigt Verbindungen, Quelldateien und Tests.

Die Karte läuft vollständig im Browser und sendet keine Daten an einen externen Server. Die überprüfbaren Ausgangsdaten stehen in [`codemap.json`](../codemap/codemap.json), die eigenständige HTML-Version in [`codemap.html`](../codemap/codemap.html).
