# Sol-Ark Cloud agent entry point

Canonical source: this repository (HACS content in root). Read the README, SECURITY.md, API, tests, and config flow before editing.

Binding Zenastra standards: [engineering](https://github.com/dev-slax/knowledge/blob/main/standards/ZENASTRA_ENGINEERING_STANDARD.md), [release stress](https://github.com/dev-slax/knowledge/blob/main/standards/ZENASTRA_RELEASE_STRESS_TEST.md), [handoff](https://github.com/dev-slax/knowledge/blob/main/standards/PROJECT_HANDOFF_STANDARD.md). Auth/data-integrity changes are R3 with owner review and recovery rehearsal; missing runtime evidence is NOT VERIFIED.

Keep MySolArk read-only, one HA coordinator and shared session. No cloud account credentials, actual plant IDs or readings in fixtures, logs or public discussions. No new provider calls, write controls, storage or dependencies without justified owner approval. Keep entity IDs/history and legacy config options stable. Provider claims require sanitized evidence; unknown is not zero.

Validation: `python -m unittest discover -s tests -v`; compile Python; validate JSON; GitHub CI/security scans; HA staging UAT in README (runtime/upgrade/rollback, timezone, units/flags, statistics). No standalone UI/build; HA owns UI and lifecycle. Follow SECURITY.md for private disclosure. GitHub is canonical after reviewed publication, never deploy or release an unreviewed R3 change.
