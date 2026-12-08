# Changelog

## v1.00.3 — 2026-12-09

- Buses that report a journey not serving your stops (such as the other direction) are no longer matched by position, which could attach them to the wrong trip and show a bus as very late
- Live Feed Diagnostics lists each reporting bus on your lines with its journey and how it was matched

## v1.00.2 — 2026-12-08

- Brief live feed failures (such as a DNS blip) are retried quietly; a warning is logged only after 3 consecutive failures, then retries back off

## v1.00.1 — 2026-12-08

- Fixed live feed requests failing with HTTP 406 (BODS serves text/xml and rejected the application/xml Accept header)
- Live Feed Diagnostics now lists the lines serving your stops and how many of their buses are reporting

## v1.00.0 — 2026-12-08

First public release.

- Bus Stop device: pick a stop near your Indigo location, search by name, or enter its ATCO or SMS code; optional line filter and look-ahead window
- Next three departures with line, destination, operator, scheduled and expected times, minutes away, live flag, minutes late and vehicle
- Timetables from the BODS regional GTFS files (all English regions, Scotland and Wales), cached locally for only the stops in use and refreshed on a schedule
- Live times from BODS SIRI-VM vehicle positions: matched by journey where the operator sends it, otherwise by position along the route, one bus per trip
- Triggers: Bus Due Within N Minutes and Last Bus of the Day Approaching
- Live Feed Diagnostics menu item showing which fields local operators send and how well they match
- Live feed errors fall back to timetable times quietly, with exponential backoff
- Standard library only: no third-party packages
