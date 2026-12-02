# Spark tracking plan

Mac and Windows send through the monorepo's shared desktop engine at
`packages/engine/src/account/events.ts`. App UI senders use `usage.event`. Windows packages that engine and
sets `EVE_APP_VERSION` in `apps/windows/app/main/paths.ts`. The engine adds the runtime platform. iOS posts
directly through `apps/ios/src/core/events.ts`.

`POST /os/event` uses the [backend allow-list](../core/observability/spark_events.py). It validates
`installId`, `appVersion`, `osVersion`, and `platform` as `install_id`, `app_version`, `os_version`,
and `platform` (`mac`, `windows`, `ios`), and adds `product: spark` and the environment. Authenticated events
use the Clerk user ID. The backend can merge earlier events from the random per-install ID into that person's
history. Unknown events return 204. Production drops usage events without a valid release version. The engine checks
the complete property shape. The backend keeps individually valid properties, allowing fields omitted by older
senders. The usage-data setting controls collection. App event properties use bounded values only.

The dashboard numbers below refer to [Spark metrics](../core/services/ops/spark_metrics.py).
“None” indicates that the dashboard currently has no count for that event. The `first_tidy` sender existed
in Spark 2.1.6 source and was gone by 2.1.7. If a retained build still sends it, the backend returns
204 and skips capture. Public distribution and active use of that build are unverified.

## App events

| Event | Sender and trigger | Properties | Dashboard use |
| --- | --- | --- | --- |
| `analytics_optout_set` | Desktop engine or iOS changes usage-data collection | `on` (boolean, true enables collection) | None. Updates the backend setting. |
| `app_first_launch` | Desktop engine or iOS first launches on an install | None | Install cohorts, funnel and time to first task |
| `app_opened` | Desktop engine launches or iOS opens its sign-in and usage collection gate | None | Opens and recent active installs. The backend deduplicates this event per install and UTC day across platforms. |
| `signin_started` | Mac starts a Clerk sign-in. The Windows hosted Clerk flow currently reports completion only. | `method` (`apple`, `google`, `email`) | None. The install funnel uses account identity. |
| `signin_completed` | Mac and Windows observe a completed Clerk sign-in. iOS attempts to emit after sign-in, subject to its usage-data gate. | Desktop sends `method` and `is_new_account`; iOS attempts `method: email`. | None. The install funnel uses account identity. |
| `signin_failed` | Mac: a Clerk sign-in step ends with no session (the person may try again, so one sign-in can send several). | `method` (same enum), `reason` (`cancelled`: the browser step was closed; `replaced`: a new press took over a browser step left open; `offline`; `clerk`: Clerk refused; `no_session`: it came back with neither a session nor a next step; `other`), `code` (Clerk's error code, or the app's token for an OS or SDK error, `none` without one; `[a-z0-9_]{1,64}`), `seconds` (from the press to the end) | People timeline. Why a sign-in did not finish. |
| `brain_signin_started` | Desktop engine starts brain sign-in | `provider` (`chatgpt`, `claude`), `needed_download` (boolean) | None |
| `brain_chosen` | Desktop engine changes the selected brain | `provider` (same enum) | Install funnel and legacy Usage brain breakdown |
| `brain_signin_failed` | Desktop engine's brain sign-in fails | `provider`, `reason` (`signin`, `timeout`, `download`, `offline`, `space`, `no_plan`) | Setup brain sign-in failures |
| `permission_prompted` | Mac requests a permission or Windows prompts for microphone access | `permission` (`microphone`, `accessibility`, `screen_recording`) | Setup permission prompts |
| `permission_granted` | Desktop engine observes a transition to granted | `permission` (same enum) | Accessibility grant in the install funnel |
| `permission_denied` | Desktop engine observes a denial after prompting | `permission` (same enum) | Setup permission denials |
| `onboarding_step` | Mac or Windows first run shows, completes or skips a step | `step` (`sign_in`, `brain`, `permissions`, `say_hi`), `action` (`shown`, `completed`, `skipped`) | Setup step counts and install permission step |
| `heard_from_answered` | Mac or Windows first run records the attribution answer or skip | `choice` (fixed acquisition-source enum in the allow-list) | Install cohort heard-from counts via the `spark_heard_from` person property |
| `full_access_set` | Desktop engine changes full access | `on` (boolean) | None. Settings adoption uses `voice_session_ended.full_access`. |
| `onboarding_completed` | Mac or Windows completes first run | `skipped_sign_in` (boolean), `seconds_total` (integer 0–86,400) | Install funnel |
| `first_conversation` | Desktop engine observes its first qualifying conversation on an install, or iOS first goes live | None | None. Conversation metrics use voice-session ends and typed task starts. |
| `task_started` | Desktop engine starts a delegation | `task_id` (engine delegation ID), `source` (`voice`, `typed`, `automation`), `talk_kind` (`hold`, `handsFree`, `typed`, `wakeWord`, `none`) | Typed conversations, task stop rate and tasks left hanging |
| `task_completed` | Desktop engine completes a delegation | `task_id`, `source`, `provider` when known (`claude`, `chatgpt`), `seconds_bucket` (`lt10`, `lt30`, `lt120`, `lt600`, `gte600`) | Task success, doers, activation, retention, time to first task, active invitees and tasks left hanging |
| `task_failed` | Desktop engine fails a delegation | `task_id`, `source`, `provider` when known (`claude`, `chatgpt`), `reason` (`auth`, `quota`, `rate`, `unreachable`, `signed_out`, `brain_timeout`, `other`) | Task success, failure reasons and tasks left hanging |
| `task_stopped` | Desktop engine stops a delegation | `task_id`, `how` (`pressed`, `said`, `other`) | Stop rate by method and tasks left hanging |
| `problem_raised` | Desktop engine raises a problem, once per kind per run | `kind` (protocol `ProblemKind`, constrained by the allow-list) | Problems by kind, installs with brain unavailable and crash signals |
| `upgrade_clicked` | Desktop engine handles `account.open` for checkout | None | Trial upgrade clicks |
| `manage_subscription_clicked` | Desktop engine handles `account.open` for the billing portal | None | None |
| `referral_link_copied` | Mac or Windows account UI copies an invite | None | Invite link copies |
| `update_installed` | Desktop engine first runs after a version change | `from_version`, `to_version` (release version strings) | Update signals and versions in use |
| `automation_fired` | Desktop engine records an automation run | `ok`, `brain` (booleans, with `brain` indicating a wake-brain action) | Automation run signals |
| `feature_used` | Desktop engine first uses the feature that UTC day | `feature` (`automation_created`, `dictation`, `marks`) | Feature signals |
| `suggestion_outcome` | Mac and Windows autocomplete close a displayed suggestion | `accepted` (boolean), `kind` (`grey`, `reply`), `source` (`message`, `thread`, `screen`, `clipboard`, `mind`, `memory`, `flow`, `work`, `none`) | None |
| `phone_paired` | iOS `apps/ios/src/app/pair.tsx` after pairing succeeds | None | None |
| `conversation_started` | iOS `apps/ios/src/core/events.ts` each time a conversation goes live | Optional `mode` (`extension`, `voice_only`). The current sender omits it. | None |
| `answer_sent` | iOS `apps/ios/src/app/index.tsx` or `apps/ios/src/remote/appAlerts.ts` when an answer is sent to the Mac | Optional `from` (`app`, `island`, `alert`). The current senders omit it. | None |

## Website and server events

`apps/frontend/src/lib/analytics.ts` defines the website product event. The backend emits its own events
through `spark_events.server_event` when account, billing, referral or voice state changes.

| Event | Sender and trigger | Properties | Dashboard use |
| --- | --- | --- | --- |
| `spark_download_clicked` | Website download links call `trackSparkDownload` in `SparkDownload.tsx` | `source` (placement), `has_referral` (true for a syntactically valid invite code, absent otherwise) | Downloads by placement. The browser supplies `environment` and `$host` for filtering. |
| `account_created` | Account router creates the Spark account | None | Money and trial cohorts |
| `account_deleted` | Account router deletes a Spark account | None (personless) | None |
| `trial_started` | Account router starts the trial clock | `days` (trial length) | Trial conversion and engagement |
| `trial_ended` | Billing records trial exhaustion | `by` (end reason) | Trial end reasons |
| `subscription_started` | Stripe subscription webhook observes a newly live subscription | None | Subscriber counts, install and trial conversion, invitee conversion |
| `subscription_updated` | Stripe subscription webhook observes a status change | `status_from`, `status_to` (subscription statuses) | Money and trial subscription state |
| `subscription_cancelled` | Stripe subscription webhook observes a cancellation | Optional `reason` and `feedback` (Stripe enums) | Money |
| `payment_succeeded` | Stripe webhook records a paid Spark invoice | `amount_usd` (nonnegative), `interval` (`month`) | None. Billing event for monetization analysis. |
| `payment_failed` | Stripe webhook records a failed Spark invoice payment | `amount_usd` (nonnegative) | None. Billing event for monetization analysis. |
| `refund_issued` | Stripe webhook records a Spark refund | `amount_usd` (nonnegative) | None. Billing event for monetization analysis. |
| `voice_session_ended` | Voice service records the end of a session | `seconds`, `kind`, `ended_reason`, `cost_usd`, `priced` (`usage`, `estimate`), and client metadata when available (`brain`, `platform`, `full_access`, `model`, `app_version`) | Voice conversations, usage, cost, adoption signals and trial engagement |
| `referral_applied` | Referral router processes a referral credit | `to` (`referrer`, `friend`, `capped`) | Invite days credited |
| `referred_by_applied` | Referral router applies the invite to the friend | Person properties `spark_channel: referral`, `spark_referrer` written once | Invitee counts and install attribution |
| `channel_applied` | Channel router validates a campaign code | Person property `spark_channel` written once | Install attribution |

## Check parity

From `apps/backend`, point the test at the desktop engine checkout that will ship.

```sh
SPARK_ENGINE_EVENTS_TS=/path/to/lightbulb-os/packages/engine/src/account/events.ts \
  uv run --locked pytest --no-cov -q tests/unit/observability/test_spark_event_parity.py
```

The test skips with instructions if the variable is unset. The only iOS-specific names excluded from the
comparison are `phone_paired`, `conversation_started`, and `answer_sent`, whose senders are listed above.
The router and engine suites also check property shapes. Deploy backend acceptance before adding an event
to a released app.
