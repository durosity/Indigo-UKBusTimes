# UK Bus Times for Indigo

Next departures at any bus stop in Great Britain, from the Department for Transport's
[Bus Open Data Service](https://data.bus-data.dft.gov.uk) (BODS). Timetables come from
BODS's regional GTFS files; live times are worked out from the vehicle positions every
operator in England is required to publish.

## Setup

1. Register for a free BODS account and copy your API key (Account settings → API key).
   Without a key the plugin still works, using timetable times only.
2. In the plugin configuration, paste the key and choose your timetable region.
   The first download is 50–150 MB and takes a minute or two to process.
3. Create a **Bus Stop** device. Pick a stop near your Indigo location, search by name,
   or enter the stop's ATCO or SMS code (shown on bustimes.org stop pages).
   Optionally limit it to certain lines.

## Device states

For the next three departures (`dep1_` … `dep3_`): line, destination, operator,
scheduled and expected time, minutes away, whether it's live, minutes late, vehicle
and a display string. Live departures show minutes ("62 Haymarket · 4 min");
timetable-only ones show the clock time ("62 Haymarket · 14:32").

Also: `displayStatus`, `departureCount`, `liveCount`, `lastBusTime`, `lastBusLine`,
`lastBusMinutes`, `liveStatus` and `lastUpdate`. Minutes states are -1 when there's
no departure.

## Triggers

* **Bus due within N minutes**: once per bus, optionally limited to certain lines or
  to live buses only.
* **Last bus of the day approaching**: once per day.

## How live times work

BODS gives positions, not predictions. Each vehicle is matched to its scheduled trip,
by the journey's origin departure time where the operator sends it, otherwise by
where the bus is on the route against the timetable. Its lateness at that point is
carried forward to your stop. **Plugins → UK Bus Times → Log Live Feed Diagnostics**
shows what your local operators send and how well it matches.

## Licence

MIT
