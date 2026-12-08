# Huntflow — production integration

Seven Group is connected; API tokens are encrypted in the private integration workspace row, never returned, exported, logged or stored in source. Keep AUTH_PEPPER unchanged. Token refresh persists the new pair. All recruiters share one source account, so attribution uses 23 owner-approved remote/local vacancy links. Dasha and other unlinked funnels stay unassigned. Never automatically change mappings or create profiles.

## Reports

The active interface replaces the manual diary with «Этапы по дням» and tracks every Huntflow stage in team efficiency, individual profiles, Critical reports and CSV export. The first all-stage production import on 2026-11-05 saved 15 source transitions and a dictionary of 17 stages, with readback verified through the native private plugin. Source history begins 2026-11-04. Legacy diary data remains preserved for backups and compatibility; resume views and diary-based scoring are excluded from active efficiency.

STATUS events and vacancy additions without an equivalent initial STATUS are tracked once by stable source event ID. Repeated transitions with different IDs count as activity; candidate totals deduplicate by candidate ID. Days and timestamps use Europe/Moscow. The dictionary refreshes at each prepare; unknown or removed stages appearing in events remain available. Events record candidate name and ID only, local job and the mapped recruiter at first import. Contacts, resumes and notes from source are excluded. Attribution is retained after reassignment. Recruiter API responses filter source events to that recruiter; ordinary state mutations cannot write imported history.

Per-stage targets are optional administrator settings.stageTargets, expressed as transitions per recruiter working day. No old resume-view target is transferred. Plans start at the later of period, employment and imported-history dates. A vacancy-filtered report does not compare its subset with a whole-recruiter plan. All-stage transition counts are activity, not cohort conversion, stage occupancy, or hours worked.

## Manual decisions

Offer acceptance does not confirm employment. Actual employment needs the explicit actual-start stage and a valid date. Ambiguous candidate matches and missing dates go to attention instead of fabricated values. Manual probation results, decision dates, paid bonuses, local notes, priorities and SLA remain protected. The source stage «ИС пройден» is an activity event only and never sets trialResult, quality or bonus outcomes. Old operational records are retained.

## Updates

Reads are resumable and bounded, cached privately. A lease prevents concurrent steps and the main workspace update checks its version. The first import was explicitly approved; autoApplyApproved is true. A repeated apply of the same completed job is idempotent. Failed or conflicting imports do not partially overwrite main. First full all-stage writer use and saved history were independently verified via native Seven Group tools.

The Site-linked cloud automation Automation_bc0a1e41aa388191847816de236bfa3d is saved and enabled: daily 10:00 Europe/Moscow, starting 2026-11-05. Its saved prompt uses the connected «Seven Group — Рекрутинг» plugin: sync_status → prepare_sync → sync_step until ready → preview_update → apply_update only with approval and no warnings → sync_status persisted readback. No browser or local computer is needed. Runs do not republish the site. Notifications are limited to errors and new manual-action needs; normal updates stay quiet. HUNTFLOW_SCHEDULE_ID stores only the actual native automation ID and is applied by deploying a saved version after environment changes. Read get_site.automations before any schedule change; do not create a duplicate. Follow native task controls if paused or timing is changed.

The native /mcp endpoint uses Sites verified identity, active admin checks, and the owner identity bound during setup. Browser actions use the custom email session and CSRF-protected admin API. Do not send browser requests to the OAuth MCP gateway or weaken either authentication path.

Site: appgprj_6aeafbb598c88191b9e3a22719fe97b0, https://recruiting-pulse-f7-1104.hummingash.chatgpt.site. Private plugin: plugin_asdk_app_sites_70914f8b727081919803efacf029d07d. No new Huntflow credentials or mapping approvals are needed.

Primary references: https://api.huntflow.ru/v2/docs and https://github.com/huntflow/huntflow-api-client-python.


## Historical stage backfill

Administrators can choose inclusive months in «Загрузить историю». The owner requested 2026-07-01 through today on 2026-11-05. /api/huntflow/sync/history starts a resumable history job; the existing native step, preview and apply tools can continue it. Historical jobs use their own readSince, mode and cache hash. They write source stage history only: no diary, offer, employment, bonus, payment, note or daily syncInfo mutations. The original daily cutoff sync.since remains 2026-11-04 and the saved 10:00 Moscow schedule is unchanged. An active job is resumed; another range cannot replace it in progress.

The imported intervals are persisted in stageTracking.ranges and merged only when overlapping or contiguous. The latest history cutoff does not regress after importing an older month. KPI plans count working days only in the imported intervals and employment period. Resume-view norms are unused. Events before a mapped employee's start or after their end are stored with an empty owner and attribution outside-employment; admins can filter «Без рекрутера», and such events are excluded from recruiter responses and personal KPIs. Other source ownership follows the confirmed vacancy mapping, with the shared-login limitation still stated in the report. Only retained source history on confirmed mapped vacancies can be retrieved; deleted candidates or events cannot be reconstructed.
