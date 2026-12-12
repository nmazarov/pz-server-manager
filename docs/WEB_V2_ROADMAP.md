# Web 2.0 roadmap

Approved visual direction: dark graphite, olive accents, atmospheric Knox County artwork, consistent sidebar, responsive layout, Russian and English. Concept screens are design targets, not implemented features.

## Implementation
- [ ] Shared shell, accessible navigation, page headers and consistent icons.
- [ ] Login: preserve current authentication until secure account/session migration; no fake recovery or HTTPS indicators.
- [ ] Overview: real server status, resource metrics, lifecycle controls, event history and quick actions.
- [ ] Console and players: bounded rendering, reconnect lifecycle, moderation and whitelist.
- [ ] Workshop: search, installed mods, collections, dependencies, update status.
- [ ] Settings: INI and SandboxVars, validation and restart requirements.
- [ ] Map: real supported layers, player markers, lazy loading.
- [ ] Backups and wipe: validated archives, offline restore, rollback and explicit confirmation.
- [ ] Installation: Debian/Ubuntu, Docker Compose, systemd, setup wizard, HTTPS, upgrade and rollback.
- [ ] Scheduler, notifications, multi-server support, roles and audit trail.

## Performance and release gates
- [ ] Record baseline on a documented 2-vCPU test environment; distinguish panel usage from game usage.
- [ ] Measure idle and active RSS, CPU, request rate, API p95 and browser long tasks before and after changes.
- [ ] Verify no duplicate polling after repeated login/logout, bounded console DOM and reconnect behavior.
- [ ] Browser tests at 360, 768 and 1440 px; keyboard navigation and contrast checks.
- [ ] No fabricated metrics or controls without implemented backend behavior.
- [ ] Regression tests for existing API, desktop compatibility, backup/restore and authentication.
- [ ] CI passes and fresh installation/upgrade/rollback verified on supported platforms.

Keep changes on develop; do not merge main automatically. No destructive tests on live data. All checkboxes require evidence before completion.
