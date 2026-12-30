# Документация

Обзор проекта — в [README](../README.md). Краткие руководства доступны на пяти языках с переключением вверху каждой страницы:

- [Возможности и рабочие места](guide/features.ru.md).
- [Запуск, обновления и обслуживание](guide/setup.ru.md).
- [Архитектура и синхронизация](guide/architecture.ru.md).

Ниже — подробные технические регламенты и исторические материалы, преимущественно на русском.

Все четыре роли открываются из `RemCard.exe`. Для обновлений используется `RemCardUpdater.exe`.
[Интерактивная карта](codemap/codemap.html) показывает пути чтения, записи и передачи данных между рабочими местами.

## Где хранятся изменения

| Рабочее место | Как сохраняются данные | Подробнее |
| --- | --- | --- |
| Врач и медсестра в сети | Локальная реплика ускоряет чтение. Отдельный журнал принимает команды. Общая БД подтверждает запись в фоне. | [Синхронизация](source_of_truth_and_sync_contract.md) · [Выход и восстановление](exit_recovery.md) |
| Врач и медсестра в аварийном режиме | Работа идёт в локальной аварийной БД. Перенос в общую базу требует отдельного подтверждения. | [Аварийный режим](emergency_runbook.md) |
| Плановый и экстренный оперблок | Операцию ведут на этом ПК. После освобождения стола завершённый случай передаётся в общую БД в фоне. | [Хранение и отправка случаев](operblock-local-first.md) |

## Действующие регламенты

- [Приоритеты разработки](development_priorities.md) · [постановка задачи и передача этапов](../.agents/skills/issue-create/SKILL.md) · [исправление по Issue](../.agents/skills/issue-fix/SKILL.md).
- [Оформление PR](../.agents/skills/pr-create/SKILL.md) · [сверка документации по истории PR](../.agents/skills/docs-update/SKILL.md).
- [public_release_automation.md](public_release_automation.md) - автоматическое обновление сайта и README через подписанные PR после публикации GitHub Release; одноразовая настройка GitHub App.
- [windows_installer.md](windows_installer.md) - исходники WPF-установщика, сборка из принятого full ZIP и изолированная приёмка обоих языков.
- `versioning.md` - версия, changelog и full release-сборка.
- `auto_update.md` - full-update, безопасная публикация в локальный и сетевой `UPD`, правила updater.
- `how_to_build_and_update.md` - простая пошаговая инструкция сборки и публикации для владельца проекта.
- `release_update_regламент.md` - порядок обновления клиентов и блокировка старых версий.
- `updater_optimization_plan.md` - выполненные и оставшиеся шаги оптимизации full-only обновлений.
- `updater_optimization_report_2026-07-14.md` - итог реализованной оптимизации, эффект и оставшиеся ограничения.
- `updater_test_report_2026-07-14.md` - результаты regression, PyInstaller и compiled smoke.
- `updater_visible_chat_2026-07-14.md` - стенограмма видимой переписки и журнал решений по задаче.
- `settings_db.md` - центральная settings DB, release snapshot и legacy import настроек.
- [Безопасность БД](db_safety_contract.md) — правила записи, резервного копирования, миграций и восстановления.
- [testing.md](testing.md) - единый runner локальных проверок и CI, группы core/ui/quality/regression, изоляция и проверка полноты отчётов.
- [analytics_clinical_contract.md](analytics_clinical_contract.md) - периоды, источники, определения показателей, когорты и детализация аналитики РАО и оперблока.
- [analytics_implementation_matrix.md](analytics_implementation_matrix.md) - состав реализованной аналитики и результаты проверок на момент её внедрения.
- [Обслуживание общей папки](storage_maintenance.md) — обслуживание журналов в полночь, очистка PDF в 05:00 и ручная проверка.
- [Технические журналы](runtime_log_storage.md) — локальные файлы, сетевое зеркало аудита по месяцам и защита активных сегментов.
- [Аварийные отчёты](crash_reporting.md) — обработка входящих, месячные сводки и восстановление после сбоя.
- [Разбор инцидентов](incident_diagnostics.md) · [движение пациентов и реплика](movement_sync_troubleshooting.md) · [сборка мусора в Qt](gui_gc.md).
- [database_operation_diagnostics.md](database_operation_diagnostics.md) - диагностика чтения и записи SQLite, загрузки назначений и резервирования.
- [medical_audit_log.md](medical_audit_log.md) - отдельный аудит изменений медицинских таблиц и его ограничения.
- `metric_aggregation.md` - минутные сводки штатных метрик, сохранение аномалий, временная диагностика и независимый откат второго этапа.
- `compact_text_logging.md` - компактные текстовые INFO, breadcrumbs, повторные ошибки, hang-дампы и независимый откат третьего этапа.
- `architecture_guardrails.md` и `code_quality.md` - статические safety/quality gates.
- [Эксплуатационная приёмка](operational_acceptance.md) — проверки записи, восстановления после сбоя, аварийного режима и отправки случаев оперблока.
- `emergency_runbook.md` и `emergency_mode_smoke_checklist.md` - аварийный режим и ручной smoke.
- `backup_restore_drill.md`, `network_stress_test_plan.md`, `performance_a_baseline.md` - проверки эксплуатации и производительности.
- `operblock_ui_standards.md` - UI-стандарты оперблока.
- `burn_infusion_calculator.md` - периоды мониторинга, загрузка по запросу и расчётные ориентиры ожогового калькулятора.

Критичное правило release-процесса: вся приёмка выполняется на локальной/изолированной тестовой базе до сетевой production-публикации. После создания production `ready.ok` релиз доступен сразу всем клиентам этой базы; отдельного канареечного этапа внутри production нет.

## Исторические документы

Ход рефакторинга `rework`, контрольные коммиты и границы итоговой проверки:
[rework_stage6_guardrails.md](rework_stage6_guardrails.md).

- `journal_to_remcard_migration_plan.md` - исторический план миграции журнала в RemCard. Не использовать как текущий backlog без сверки с кодом и changelog.
- `local_first_sync_plan.md` - исторический план внедрения local-first; актуальный контракт и ограничения находятся в `source_of_truth_and_sync_contract.md` и текущем коде.
- `project_checkpoint/` - снимок архитектуры от 2026-05-12. Он полезен как карта системы, но line refs и статусные утверждения могут отставать от текущего кода. При расхождении приоритет: текущий код, действующие регламенты из списка выше и `CHANGELOG.md`.

## Legacy в коде

В проекте остается совместимость с legacy-данными: импорт старых JSON-настроек в settings DB, перенос старых фоновых файлов из `icon`, compatibility aliases для journal/remcard callers, legacy order/status migration paths. Это не "мертвый код" по одному только названию `legacy`; удалять такие места можно только после отдельной миграционной проверки и regression gates.

<!-- docs-update: through=2612c2eb78403bd7c07d9caecf73aa60ac36cc22 -->
