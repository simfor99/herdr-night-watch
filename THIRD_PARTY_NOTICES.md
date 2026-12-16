# Third-party notices

Herdr Night Watch is released under the MIT License. The weather feature is a
separate runtime integration: it calls Open-Meteo over HTTPS and does not bundle
Open-Meteo source code or a copy of its service data.

## CPU temperature

The Windows x64 sensor helper uses the unmodified
[LibreHardwareMonitorLib 0.9.6](https://www.nuget.org/packages/LibreHardwareMonitorLib/0.9.6)
under the [Mozilla Public License 2.0](https://www.mozilla.org/MPL/2.0/).
The [corresponding source](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/tree/3d331e3370efb858411f19511373eff65a218701)
and [upstream notices](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/tree/v0.9.6/Licenses)
are available from LibreHardwareMonitor. The library includes PawnIO modules.
The [PawnIO driver](https://pawnio.eu/) is installed separately. Package versions
and integrity hashes are recorded in `windows/CpuSensor/packages.lock.json`.

The sensor also uses these dependencies through LibreHardwareMonitorLib.

- [BlackSharp.Core 1.0.7](https://github.com/Blacktempel/BlackSharp/tree/c70b735c6cec123ee8a046ac4a0bc6c606f52cf0),
  [DiskInfoToolkit 1.1.2](https://github.com/Blacktempel/DiskInfoToolkit/tree/25319eae5781e75bcf141e844ceab2afe94d40ea)
  and [RAMSPDToolkit-NDD 1.4.2](https://github.com/Blacktempel/RAMSPDToolkit/tree/3b47b960e0830fef344624ad5e389675d5f0a1ce)
  by Florian K. use the [Mozilla Public License 2.0](https://www.mozilla.org/MPL/2.0/).
  The links point to the source revisions recorded in the packages.
- [HidSharp 2.6.4](https://www.nuget.org/packages/HidSharp/2.6.4),
  copyright 2010-2025 James F. Bellinger, uses the [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0).
  The package includes the license in `LICENSE.txt`.
- [Mono.Posix.NETStandard 1.0.0](https://www.nuget.org/packages/Mono.Posix.NETStandard/1.0.0)
  is provided by Microsoft under its [published license](https://go.microsoft.com/fwlink/?linkid=869050).

## Open-Meteo weather and geocoding

The live window uses the following Open-Meteo services:

- [Forecast API](https://open-meteo.com/en/docs) for the current temperature and
  daily moon phase.
- [Geocoding API](https://open-meteo.com/en/docs/geocoding-api) for searching a
  city or postal code.

Please see the official [Open-Meteo terms](https://open-meteo.com/en/terms),
[license information](https://open-meteo.com/en/license), and the
[geocoding API license](https://github.com/open-meteo/geocoding-api#data-license)
before deploying this feature.

The free Open-Meteo endpoints are intended for open-source and non-commercial
use and are subject to fair-use limits. The Forecast API's temperature and
`moon_phase` response fields are covered by [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
The Geocoding API's location data are covered by
[CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/).
Attribution, a link to the applicable license, and an indication of changes
are required. The geocoding project specifically asks for a link next to
displayed location data.

Herdr Night Watch shows an Open-Meteo attribution in the weather-location
dialog and links to the official service documentation here. The application
does not use weather, location, or moon-phase data for the safety-critical
watcher. The moon phase is not copied from a separate astronomy database; it
is the `daily=moon_phase` field returned by the Forecast API.

The MIT license of this repository does not grant permission to use the free
Open-Meteo service commercially. A commercial deployment must use an
appropriate Open-Meteo commercial/customer plan or replace the provider with a
service whose terms cover that use. The core watcher and the rest of this
repository remain MIT-licensed.

## Russo One font

The analog clock's cardinal numerals embed Russo One Regular from the official
[Google Fonts repository](https://github.com/google/fonts/tree/main/ofl/russoone).
The font file is bundled as `assets/fonts/RussoOne-Regular.ttf`; its complete
SIL Open Font License 1.1 is included alongside it as
`assets/fonts/RussoOne-OFL.txt`.
