# ARQUILO

**Markdown-Aufgaben ausführen und Ergebnisse unabhängig reviewen.**

[English](README.md) · [Dokumentationsübersicht](docs/README.md)

ARQUILO bearbeitet Aufgaben aus einer Markdown-Liste in einem Projekt-Workspace. Auf Produktions- und Korrekturschritte folgt ein separater Review gegen den ursprünglichen Auftrag. Der Controller entscheidet über Abnahme, Korrektur, Zerlegung verbleibender Arbeit oder Stopp. Ergebnisdateien, Reviews und Ausführungsprotokolle bleiben nachvollziehbar. Ein Modell-PASS ist keine Garantie für inhaltliche Richtigkeit.

**Laufzeitversion: 0.10.0 — öffentliche Vorschau.** Die veröffentlichte Version ergänzt Claude Code als alternativen Unterbau, trennt fachliche Abnahme von Git-Veröffentlichung und enthält vier konsolidierte Handbücher. Codex bleibt der Standard. Siehe [Releasebasis und verbleibende Grenzen](docs/integration-status.md).

## Das passende Handbuch

| Anliegen | Anleitung |
| --- | --- |
| Installieren, erste Aufgabe ausführen und wichtige Optionen kennenlernen | [Benutzerhandbuch Deutsch](docs/guides/user-guide.de.md) oder [User Guide English](docs/guides/user-guide.en.md) |
| Modelle, Reasoning, Ressourcen, parallele Aufgaben und Wiederaufnahme konfigurieren; sämtliche CLI-Parameter nachschlagen | [Advanced / Operator Guide](docs/guides/operator-guide.en.md) |
| Architektur, Sicherheitsregeln, Tests und Paketbau verstehen | [Technical / Architecture Guide](docs/guides/technical-guide.en.md) |

Die Handbücher sind die maßgeblichen Anleitungen. Die [Dokumentationsübersicht](docs/README.md) führt außerdem zu Beispielen und zum separaten Review-JSON-Protokoll. Frühere Tutorials, Cookbook- und Konfigurationsseiten sind in die Handbücher eingearbeitet und bilden keinen zusätzlichen Lesepfad mehr.

## Voraussetzungen und erster Check

Der Kern benötigt Python 3.11+ mit Standardbibliothek und eine separat installierte, angemeldete Agenten-CLI. Zur Auswahl stehen `--backend codex` (Standard), `--backend claude-code` und `--backend freehand`. Die Wahl gilt für alle Phasen einschließlich Review und Decide. Trenne ARQUILO-Installation, Hostprogramme, Projekt-Workspace und privaten Steuerzustand. Agenten-/Git-Programme und ihre tatsächlichen ausführbaren Ziele müssen außerhalb der von Aufgaben beschreibbaren Workspaces liegen. Provider und Anmeldung bleiben bei der gewählten Laufzeit; Zugangsdaten gehören nicht in Aufgabenlisten. Git wird nur für Git-basierte Installation/Updates oder ausdrücklich aktivierte Veröffentlichung benötigt.

Aus einem vollständigen Checkout oder entpackten Runtime-ZIP kannst du ohne Modellaufruf Version und Hilfe anzeigen:

```sh
python3 -B arquilo.py --version
python3 -B arquilo.py tasklist run --help
```

Unter nativem Windows verwende deinen installierten Interpreter, beispielsweise `py -3.11 -B .\arquilo.py`. In WSL gelten Linux-Python und Linux-Pfade. Führe vor produktiver Arbeit die [erste sichere Vorschau](docs/guides/user-guide.de.md#preview) aus. Das Handbuch verwendet isolierte Beispieldaten und ein endliches Aufrufbudget. Echte Modellaufrufe können gemäß deiner Providervereinbarung Kosten verursachen.

### Microsoft Freehand

Installiere Freehand 0.1.2 unter macOS, Linux oder WSL2 und starte Docker lokal (Engine und CLI ab Version 25). Das Image stellt Bash und die Werkzeuge für Aufgaben und Reviews bereit. Ersetze in den letzten beiden Befehlen die Beispielpfade. Der Doctor prüft die Installation lokal. Der letzte Befehl bearbeitet und prüft die Aufgaben mit deinem konfigurierten Modell.

```sh
uv tool install freehand-ai==0.1.2
freehand login
docker pull python:3.11-slim
python3 -B arquilo.py doctor --backend freehand --workdir /path/to/project
python3 -B arquilo.py tasklist run --backend freehand --workdir /path/to/project --todo-file /path/to/project/tasks.md --max-calls 12
```

## Betriebsgrenzen

Review, Statusänderungen, gemeinsame Budgets und Stopps sind Controllerregeln, nicht nur Promptanweisungen. Workspaces und Rohlogs können vertrauliche Daten enthalten. Ein lesender Reviewer und deaktiviertes Shellnetzwerk bedeuten weder rein lokale Inferenz noch ausschließlich lesende externe Werkzeuge.

Git-Automatik ist standardmäßig aus. Mit `--git` werden ausgewählte Ergebnisse für Review und Veröffentlichung eingefroren; fachliche Abnahme und Veröffentlichung haben getrennte Ergebnisse. `--git-required` hält den Lauf bei offener Auslieferung an und erhält bereits abgenommene Arbeit. Lies vor dem Einschalten das [Git-Kapitel](docs/guides/operator-guide.en.md#git).

Der Claude-Adapter unterstützt keine benannten MCP-Server, keine Bash-Aufrufe im Review und keinen Backendwechsel innerhalb eines Laufs. Produktion unter Windows benötigt WSL2/Linux. Siehe [Backendwahl](docs/guides/operator-guide.en.md#backends) und [Claude-Qualifikation](docs/claude-code-backend.md). Teams, GUI, ein allgemeiner Pipeline-Runner und ein ARQUILO-MCP-Service sind in Version 0.10.0 nicht implementiert.

[Mitwirken](CONTRIBUTING.md) · [Sicherheit und Meldungen](SECURITY.md) · [Apache-2.0-Lizenz](LICENSE) · [NOTICE](NOTICE) · [Autoren](AUTHORS.md) · [Drittkomponenten](THIRD_PARTY.md) · [Änderungsverlauf](CHANGELOG.md)
