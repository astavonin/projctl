# Observed Failures — 001-widget

widgetprobe ledger for the widget issue.

## 2026-12-18 Widget crash is pinned from a stale copy
**Observed in:** a run that reproduced it
**Root cause:** widgetprobe copies differ from the live record only in the status line.
**Status:** covered
