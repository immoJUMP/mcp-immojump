# Changelog

All notable changes to this project will be documented in this file.

The format is based on Keep a Changelog and this project follows Semantic Versioning.

## [Unreleased]
### Added
- `immobilien_stand_get` (`immobilie_id`) liest den „Stand der Dinge“ eines
  Objekts: gespeicherte Zusammenfassung mit Kernsatz, Punkten, Ereignissen,
  offenen Zusagen und Quellen. Nur lesend, setzt „Neu seit deinem letzten
  Besuch“ nicht zurück. Gibt es nichts zu lesen, sagt `hinweis` neben `result`
  warum (nicht verfügbar, wird gerade erstellt, noch zu wenig Stoff). In allen
  Servern mit Immobilien-Werkzeugen (Standard 97, Profi 141, Full 182,
  Properties 49).
- Links am Objekt: `immobilien_links_list`, `immobilien_links_add`
  (`immobilie_id`, `url`, `title`, optional `notes`) und
  `immobilien_links_delete` (`link_id`) für Inserats-Link, Datenraum,
  Drive-Ordner. Vorher gab es kein Werkzeug dafür; der Agent eines Kunden
  schrieb den Inserats-Link ins Notizfeld. Für den Inserats-Link `title`
  „Inserat“ verwenden, nur `http`/`https`. In allen Servern mit
  Immobilien-Werkzeugen (Standard 96, Profi 140, Full 181, Properties 48).
  `link_id` muss eine UUID, `immobilie_id` eine schlichte ID sein: Sonst
  ginge kein Request raus (httpx faltet `..` im Pfad zusammen, ein
  „Link löschen“ träfe sonst eine andere Route).
- `immobilien_create` fordert den Agenten auf, den Inserats- bzw. Quell-Link
  direkt nach dem Anlegen ungefragt über `immobilien_links_add` abzulegen;
  `immobilien_patch` leitet eine für die Notiz gedachte Adresse dorthin um.
- `immobilien_get`, `immobilien_create` und `immobilien_patch` sagen ausdrücklich, dass Links und
  die Inserats-URL nicht ins Notizfeld und nicht in `daten` gehören, sondern
  über die Link-Werkzeuge laufen; `immobilien_get` nennt das Feld
  `resource_links`.
- `units_create`/`units_update` nennen `bad_erneuert` und `boden_erneuert`:
  Jahr der letzten Erneuerung von Bad bzw. Böden der Einheit als ganze Zahl
  (1800 bis laufendes Jahr); `null` oder `""` leert, sonst HTTP 400.
- `units_create`/`units_update` nennen das Einheitenfeld `floor` (Etage):
  `UG`, `EG`, `1. OG` … `30. OG`, `DG`; übliche Schreibweisen wie
  „Erdgeschoss“, „1.OG“, „Souterrain“ normalisiert das Backend, `null` leert.
- `activity_template_create`/`activity_template_update` beschreiben
  `assignee_mode` (`fixed`, `role`, `actor` = „wer den Status ändert“) samt
  Ausweichregel; `assigned_to_id` ist eine Nutzer-ID (Zahl), keine UUID.

### Fixed
- OAuth: `/oauth/token` gibt einen `refresh_token` aus und akzeptiert
  `grant_type=refresh_token`. Vorher meldete der Server `expires_in` 24 h ohne
  Refresh-Grant; ChatGPT musste sich täglich neu anmelden, geplante Aufgaben
  scheiterten mit „Token abgelaufen“. Braucht `IMMOJUMP_MCP_OAUTH_SECRET`.
- OAuth: Codes und Client-Registrierungen überleben Neustarts und Rolling
  Updates (versiegelt statt im Speicher).
- Abgelaufene OAuth-Access-Tokens bekommen `401 invalid_token`, damit der
  Client refresht.

### Changed
- Access- und Refresh-Tokens sind verschlüsselt; der API-Schlüssel steht nicht
  mehr im Klartext (base64) im Token. Alte Tokens gelten weiter.
- Anmeldeseite erklärt, dass Anlegen/Ändern einen Zugang „Lesen und ändern“
  braucht, warnt vor `ijr_`-Schlüsseln und nennt die Rücksprung-Domain.
- `403 READ_ONLY_TOKEN` im Tool-Ergebnis sagt, wie man einen Schreib-Zugang
  anlegt und die App neu verbindet.

## [0.1.0] - 2026-02-26
### Added
- Initial MCP server implementation for ImmoJUMP contacts orchestration.
- Tool surface:
  - `connection_test`
  - `contacts_import_preview`
  - `contacts_import_start`
  - `contacts_job_status`
  - `contacts_job_resume`
  - `contacts_job_cancel`
  - `contacts_duplicates_preview`
  - `contacts_merge_apply`
- Credential validation with base URL allowlist.
- HTTP client wrappers for unified import and merge endpoints.
- Basic unit tests for credential validation and request payload flow.
- CI workflow for linting and tests.
