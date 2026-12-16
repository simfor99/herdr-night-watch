# Herdr Night Watch

A small Windows tray app, live Herdr dashboard, magnetic AI budget limits dock with pacing radar, lightweight Windows system monitor, and media-session companion for the existing fail-closed Herdr night watcher.

The app controls the robust WSL background watcher; it does not replace it.

This repository contains the Rust tray app, the Python watcher, Windows scripts, tests, documentation, and a tested Windows executable.

## Why this tool exists

We often let Herdr run overnight because Compound Engineering plans can become very large. Once such a plan starts, several agents may continue working autonomously for hours. The computer does not need to stay on all night, though: when all work is complete, Windows should reliably enter sleep mode or shut down.

That handoff between “Herdr is finished” and “Windows may go to sleep” was not reliably solved before. Herdr Night Watch closes that gap: it monitors the agents fail-closed, makes the current state visible, and performs the selected power action only after a configurable warning period. The same compact window is also a useful “what is my computer doing right now?” surface: it shows the Herdr workload, real-time AI quota budgets (GLM, AGY, Codex) with dynamic pacing radar, CPU/RAM/GPU/VRAM and GPU power telemetry, weather for a chosen place, and the music that Windows currently considers active.

The interface supports Deutsch and English. Change the language from the tray right-click menu under “Sprache / Language”. The live window also provides an attachable magnetic satellite dock for AI rate limits, bidirectional scaling with live size preview, and a compact system monitor for CPU, RAM, GPU, occupied VRAM, and separate CPU and NVIDIA GPU power readings.

## Agent support and setup

Herdr Night Watch is not tied to one coding agent. It works with Codex, Claude Code, or any other agent that Herdr can report. The only required integration is Herdr itself.

## How the pieces fit together

Codex and Claude Code do the work. Herdr is the shared terminal runtime that knows whether their agents are still working, waiting, or finished. Herdr Night Watch does not read prompts, source code, or terminal output. It only asks Herdr for the current agent states and uses that answer to decide whether Windows may sleep.

```text
Codex / Claude Code / other coding agents
                    |
                    v
        Herdr terminal runtime in WSL
                    |
                    v
  herdr-night-watch.py checks agent states
                    |
                    +-- work remains -> keep watching
                    +-- status uncertain -> do nothing (fail-closed)
                    +-- all work complete -> visible warning period
                                             |
                                             v
                                  Windows sleep or shutdown

Windows tray app = configuration, live status, start/stop, and cancellation
```

The tray app never launches, stops, or controls Codex or Claude Code. It only watches the state Herdr reports. This is why one Night Watch installation can support mixed Herdr sessions, for example Codex and Claude Code working in parallel.

Open **Open setup** from the tray right-click menu to set:

- the name of your WSL distribution, for example `Ubuntu`;
- the WSL path to `herdr-night-watch.py`.

For a checkout of this repository, the path normally looks like `/home/your-name/projects/herdr-night-watch/watcher/herdr-night-watch.py`. The setup is stored locally in the Windows user registry and is never committed to Git.

## Requirements

- Windows with WSL installed;
- a WSL distribution with Python 3 and the Herdr CLI available;
- Codex, Claude Code, or another agent running inside Herdr when there is work to monitor;
- the Herdr Night Watch tray app running while a night run is active.

## Live status

![Herdr Night Watch live status in German](https://github.com/simfor99/herdr-night-watch/releases/download/v0.1.40/live-status-de.png)
<br>
![Herdr Night Watch live status in English](https://github.com/simfor99/herdr-night-watch/releases/download/v0.1.40/live-status-en.png)

The live window keeps Herdr counts and night-mode controls in the main panel. The system monitor footer shows CPU and GPU utilization, RAM usage marked **R**, and video memory usage marked **V**. CPU watts come from the Windows Energy Meter for package 0. NVIDIA GPU watts come separately from `nvidia-smi`. Missing readings appear as `—` or are omitted from the compact display.

| Reading | Color thresholds |
| --- | --- |
| Utilization | Green below 40%, pastel yellow from 40%, pastel red from 75% |
| Temperature | Green below 80 °C, pastel yellow from 80 °C, pastel red from 90 °C |
| CPU and GPU watts | Green below 50 W, blue from 50 W, pastel yellow from 100 W, pastel red from 200 W |

On x86_64, CPU temperature is optional. Night Watch reads an existing session mapping with read-only access and expires readings after 30 seconds. The retired CPU helper stays disabled. If the mapping has no fresh reading, HWiNFO can display the temperature separately. Night Watch does not query HWiNFO directly.

The AI limits dock reads quota snapshots through the persistent WSL status channel. The channel refreshes the samples in the background so status requests can continue. Older status helpers that explicitly report the quota operation as unsupported trigger the legacy quota queries.

When the AI limits dock is expanded, its titlebar shows a compact `WSL <percent>%` disk pill beside the date and time (`<percent>%` in tighter layouts, `WSL –` or `–` when unavailable, and hidden when collapsed or if space is too narrow). Thresholds are green up to 70% disk usage, pastel yellow above 70%, and pastel red above 80% (neutral gray when unavailable). Hovering shows WSL disk usage (`GiB free / GiB total`), WSL RAM usage, free contiguous memory blocks of at least 512 KiB (marked critical below 8), status-channel round-trip latency in ms, and whether `buddyinfo-defrag-guard.timer` has a recent confirmed run. Missing or invalid readings appear as unknown/unavailable without blocking status, cached WSL disk and health samples expire after 90 seconds, and all readings piggyback on the existing persistent status channel without opening a new WSL connection.

The small upper-right control hood opens the last 30 completion actions and cycles the window between normal, always-on-top, and always-in-background modes. Its glass surfaces use a subtle top reflection to keep the dashboard calm but tactile. The tray menu lets you choose window opacity from 100% down to 10%.

### Optional CPU temperature

The live window can show CPU utilization and temperature together, for example
`CPU 59% · 91°`. It prefers Ryzen Tctl/Tdie or Intel CPU Package. Temperature
readings are for display only. They never influence a power action.

The EXE in `dist/` predates the local sensor. To include the CPU-only
LibreHardwareMonitorLib helper, [build the Windows x64 app](docs/04-entwicklung-und-test.md)
with the .NET 10 SDK and the default Cargo features. From WSL, run
`cargo build --locked --release --target x86_64-pc-windows-gnu` and copy
`target/x86_64-pc-windows-gnu/release/herdr-night-watch.exe` to Windows.

On Windows, install the [.NET 10 x64 runtime](https://dotnet.microsoft.com/download/dotnet/10.0).
Open a regular 64-bit Windows PowerShell. For a new
installation, append `-InstallCpuSensor -TrayPath 'C:\Apps\Herdr-Nachtwaechter.exe'`
to your usual `windows\Install-HerdrNightWatch.ps1` command, substituting your
actual EXE path. For an existing installation use these separate steps instead.

```powershell
.\windows\Install-PawnIO.ps1
.\windows\Install-CpuSensor.ps1 -TrayPath 'C:\Apps\Herdr-Nachtwaechter.exe'
```

The driver step also works alone via `-InstallCpuDriver`. It skips a running
PawnIO 2.2.0 or later. For a fresh install it checks SHA-256 and Authenticode on
the [official installer](https://github.com/namazso/PawnIO.Setup/releases/tag/2.2.0)
before requesting Windows elevation. For offline setup pass `-InstallerPath`
to the driver script. No automatic reboot or driver upgrade occurs.

Sensor setup asks for Windows elevation for the same account. Only the sensor
task runs elevated. It starts a native launcher in `%ProgramFiles%\HerdrNightWatchCpu`.
The launcher starts the adjacent sensor with a clean environment and waits for
it to exit. The sensor uses the system-wide .NET installation.

The normal live window starts the task on demand. No logon trigger, extra Windows
service or monitoring GUI is needed. About every ten seconds the helper writes a
timestamp and temperature to eight bytes of session-local shared memory. It stops
when the window closes or Windows locks. Data expires after 30 seconds. A running
local LibreHardwareMonitor web server remains an optional fallback.

If you installed an earlier sensor, close the live window, wait 12 seconds and
repeat the sensor setup with the new EXE and script. This updates the task
and both binaries. Replacing the tray EXE alone leaves the old task in place.
To remove the task, launcher and sensor, close the
window, wait 12 seconds and run `.\windows\Install-CpuSensor.ps1 -Uninstall`.
This leaves the shared PawnIO driver and night watcher untouched.

### Spotify, Tidal and other media players

When Windows exposes an active media session, the footer shows the current artist and title in compact color-coded pills. Spotify is a supported example, as are Tidal and other players that publish playback through Windows' Global System Media Transport Controls. Night Watch does not log in to Spotify, call the Spotify API, read playlists, or access account data. Windows provides the currently active media metadata, and Night Watch reads only that local session snapshot.

The dotted timeline gives an immediate playback overview. Hovering previews the position that would be selected; clicking seeks there when the media session allows playback-position changes. The played dots transition softly from the artist color toward the title color, while the unplayed track remains subdued. This makes the current song readable at a glance without adding a full music player, album art, volume controls, or playback buttons. The media strip is informational and independent of the Herdr watcher: music can continue while Herdr works, and Herdr monitoring continues when no media session exists.

The moon also shows the current temperature and the real current lunar phase for the selected weather location. Open-Meteo supplies the daily phase value, so the icon shifts between crescent, quarter, gibbous, full, and new moon; the temperature stays centered, with a background-blue outline only on the lit sickle so the digits stay readable. Leipzig is used initially; the small weather control at the lower-right appears on hover and opens a searchable city selector. Weather and moon data are informational only, are refreshed in the background, and fall back to the last value or a local phase estimate when the network is unavailable.

### AI budget limits, dual telemetry, and pacing forecast

A dedicated magnetic satellite dock can be opened directly below the live status dashboard (toggled via the compact `⚡` button in the footer or via the context menu). It displays real-time quotas for the active AI engines (GLM, AGY, Codex, Claude) without overloading the main display:

- **Dual Telemetry Gauges**: 5-hour rolling burst limit and weekly cycle budget with color-coded utilization bars and bold high-contrast percentages.
- **Pacing & Concrete Exhaustion Radar**: Dual-window dynamic forecast replacing vague estimates with exact surplus/deficit offsets relative to reset time, rendered with independent green/red line coloring. For the **5-hour burst window**, it reports the exact delta and clock time (e.g. `+5 Stunden (20:34)` / `+5 hours (20:34)` in green when lasting beyond reset, `+>24 Stunden` when consumption is minimal, or `-1 Stunde (14:05)` / `-1 hour (14:05)` in red during rapid depletion). For the **weekly/monthly cycle**, it reports day delta and date (e.g. `+2 Tage (27.09.)` / `+2 days (27.09.)` in green when safe, or `-3 Tage (20.09.)` / `-3 days (20.09.)` in red when burning too fast). Micro-LED status beacons and dynamic alert chips (`OK`, `WARN`, `HALT`) flag health instantly.
- **In-Dock Configurator & Settings Panel**: Clicking the gear (`⚙`) icon in the satellite dock expands the window into an integrated 3-tab settings hub:
  - **⚡ Limits**: Toggle individual AI providers (GLM, AGY, Codex, Claude) on/off and customize brand badge pastel colors via interactive 9-color swatches.
  - **⊞ Fenster**: Configure window corner radius presets (0px square to 18px), window opacity (100% to 70%), window level (Normal, On Top, In Background), taskbar visibility, and magnetic docking mode.
  - **⚙ System**: Control Windows autostart, startup window opening, analog clock & second hand visibility, telemetry refresh cadence (250ms, 500ms, 1000ms), language switch (Deutsch / English), and direct dialog shortcuts (Location, Log, Setup).
- **Pixel-Perfect Borderless Chrome**: Completely eliminates non-client border artifacts and white 1px lines via custom `WM_NCCALCSIZE` subclassing and GPU mesh gradient background.
- **Seamless Magnetic Docking**: Snaps automatically to the bottom edge with a 0-pixel gap. Pulling the satellite away undocks it into a freely floating companion window; dragging it back within range re-engages magnetic lock.
- **Synchronized Proportional Resizing**: Interactive tactile resize grips in the bottom-right corners of both windows allow continuous scaling up and down with instant size synchronization across both surfaces.
- **Bilingual Interface**: Full German and English localization for all statuses, tooltips, and pacing badges.

Claude's 5-hour and weekly quota values come from the `rate_limits` data in Claude Code's configured status-line input. This is available for Claude.ai Pro and Max accounts in Claude Code 2.1.251 or later, after the session's first API response. The capture helper stores only percentages and reset times locally; missing or stale data is shown as unavailable, never as unlimited.

Weekly pacing uses the reset date and clock time when both are available. It divides the percentage consumed by the elapsed cycle time and projects the remaining budget at that average rate; it is an estimate, not a measured recent consumption trend. Date-only resets retain day-level estimates.

## Usage

- **Start night mode**: continuously monitors all agents currently reported by Herdr and only shuts down Windows after the configured quiet period.
- **Prevent idle sleep while the tray runs**: for its entire lifetime, the tray app tells Windows that the system is still required, even when night mode is off. The display may still turn off. The guard is released only when the tray app exits; deliberate sleep or shutdown actions by the user or watcher are still allowed.
- **Observe only**: runs the same monitoring flow without performing a shutdown.
- **Stop and cancel shutdown**: ends the run and removes only the watcher's own warning; Windows is not asked to shut down until the warning has completed.
- **Demo: simulate completion**: shows the quiet period and shutdown warning within a few seconds. It can never shut down Windows.
- **Open live status**: opens a freely movable status window that can be closed at any time. Left-clicking the tray icon opens it; right-clicking shows the menu.
- **AI budget limits and pacing forecast**: click the `⚡` lightning toggle in the live-status footer or right-click to attach/detach the AI limits satellite dock. It displays real-time 5-hour burst limits and weekly cycle usage for GLM, AGY, and Codex, with concrete velocity-based delta forecasts (`+5 Stunden (HH:MM)`, `+2 Tage (DD.MM.)`) and rich interactive hover tooltips.
- **Synchronized live resize preview**: dragging the tactile grip on either window smoothly displays a translucent blue preview rectangle with real-time scaling percentage and exact dimensions (`{scale}% · {W} × {H} px`), keeping both windows perfectly in sync.
- **Reliable live window**: opening the live status again restores and focuses the existing window instead of creating a duplicate. Its last desktop position is stored locally and reused after the next start.
- **Proportional live-window scaling**: drag the subtle handle in the lower-right corner to enlarge or shrink the complete live window freely. Text, moon, KPI cards, metrics, media pills, and timeline stay proportional. The selected scale is stored locally; right-click an empty area and choose **Reset to 100%** whenever you want to return to the default size.
- **Finished-agent glow**: when Herdr reports completed work, the finished count turns green with the previous warm yellow halo. The light contour around the digit stays one screen pixel thick, even when the live window is scaled up.
- **Open live window at startup**: double-clicking the app opens the live status window together with the tray. If the tray is already running, a second double-click just brings that window back. Windows logon can still skip the window if you turn the tray option off.
- **Completion log**: the live window's upper-right log button opens a read-only view of the last 30 requested sleep and shutdown actions plus detected unclean tray exits. An unclean exit is recorded when the tray starts again without finding a clean session marker.
- **Weather location**: hover the small weather control at the lower-right of the live window to search and select a city or postal code. The selected location is stored locally in the Windows user registry.
- **Window settings**: choose opacity from 100% (opaque) to 10% in 10-point steps, cycle the live window between normal, always-on-top, and always-in-background placement, and choose whether the live window appears in the Windows taskbar. These settings are stored locally and can be changed while the live window is open; hiding the taskbar entry does not hide the desktop window.
- The live-status footer gives a compact, informational view of CPU, RAM, GPU, occupied VRAM, and an available GPU power reading. Pastel yellow and red indicate medium and high utilization. Unsupported values show `—` and never affect the watcher.
- **Start with Windows**: starts only the tray app when you log in. It does not automatically arm a night run.

For maintainers, `windows/Test-HerdrNightWatchPowerGuard.ps1` is a non-destructive Windows smoke test for this protection. Run it from an elevated PowerShell; it verifies activation and release with `powercfg /requests` and never sleeps or shuts down the computer.

If a live-window start ever fails, the tray reports the failure and records a
diagnostic line in the local `logs/ui-errors.log` file. This file is runtime
data and is never part of the repository.

Weather data uses [Open-Meteo's geocoding](https://open-meteo.com/en/docs/geocoding-api) and [forecast](https://open-meteo.com/en/docs) services. The location, temperature, and moon phase are never used by the safety-critical watcher.

### Licensing and weather service

The Herdr Night Watch source code is MIT-licensed. The weather feature is a
runtime service integration and has separate provider terms. Open-Meteo's free
API is limited to open-source and non-commercial use, is rate-limited, and
requires attribution. The Forecast API data used for temperature and the
`moon_phase` value are provided under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
The Geocoding API data used for the searchable location picker are provided
under [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/).
For commercial deployments, use an appropriate Open-Meteo commercial/customer
plan or replace the weather provider. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
for the exact notices and links. The core Herdr watcher remains usable under
the MIT license without the weather feature.

The Python watcher lives at `watcher/herdr-night-watch.py`; its safety contract remains authoritative.

## Installation

1. Set up WSL with a working Herdr CLI and an Ubuntu distribution.
2. Choose a WSL path for `watcher/herdr-night-watch.py`.
3. Start `dist/Herdr-Nachtwaechter.exe` and open **Open setup** from its tray menu.
4. Enter the WSL distribution and watcher path, then start a night mode from the tray app.

The EXE is a convenience artifact for Windows. For other architectures or after source changes, rebuild it from `src/`.

The tooltip and live status window show the current Herdr count for information only. If Herdr cannot be read, the app never invents a number and the shutdown decision remains fail-closed.

An armed night run never survives a Windows or WSL restart. The watcher compares a composite WSL and Windows boot marker, uses a 30-second cache for ordinary status display, and forces a fresh comparison at safety-critical transitions. A changed marker clears any stale warning, records the reset, and returns to the safe inactive state. A new night run must always be started deliberately.

In a real night run, five seconds of confirmed inactivity starts the configured watcher-internal warning period, which defaults to 300 seconds and can be saved between 10 and 3,600 seconds. The tray and live window show that warning and can cancel it without touching unrelated Windows power actions.

## Maintenance documentation

The complete technical documentation for future changes starts at [docs/INDEX.md](docs/INDEX.md). It covers states, the Windows/WSL boundary, builds and delivery, and safe troubleshooting. Runtime data, logs, and personal state files do not belong in Git.

## Icon

The tray icon is based on Google’s official Material `bedtime` icon and is licensed under Apache-2.0. Its color changes by state: gray, green, blue, yellow, or red.
