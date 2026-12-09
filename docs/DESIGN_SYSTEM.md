# NEXUS console design system ("Switchyard")

The console is the control room of a routing gateway. The design idea comes from the rail
switchyard the router is named after: requests are trains, models are tracks, constraints are
signals. The identity uses that vocabulary, sparingly, instead of generic dashboard decoration.

References studied (2026-12-09, in a browser): Linear (restraint, one accent, dense lists),
Vercel (monochrome surfaces, hairline structure, typographic KPIs), Stripe (number formatting,
chart tooltips), Langfuse and Portkey (LLM-observability vocabulary: traces, latency
percentiles, cost per model). NEXUS borrows the discipline, not the look.

## Principles

1. **Evidence first.** Every number comes from the admin API. Missing data renders as "—",
   never 0. Synthetic data is always labelled (violet ◇ marker).
2. **Colour is reserved for meaning.** Cobalt is the one interactive and "chosen route"
   colour; green, amber and red are only status, always with a shape and a word.
3. **Hierarchy by type, not boxes.** Large tabular KPI figures, quiet labels, hairline rules;
   panels only where content is a unit.
4. **Dense but calm.** 14 px base, 4 px spacing grid, 8 px radius on panels, 6 px on controls.
5. **One signature element per page:** the constraint funnel's tracks, the regression gate
   verdict, the route's version rail.

## Tokens

| Role | Light | Dark |
|---|---|---|
| canvas (`paper`) | `#f5f6f8` | `#0d1117` |
| surface (`sheet`) | `#ffffff` | `#141a22` |
| raised (`raised`) | `#fafbfc` | `#1a212b` |
| ink | `#101828` | `#e6eaf0` |
| muted (`graphite`) | `#5a6475` | `#97a1b1` |
| line (`rule`) | `#e2e6ec` | `#252e3a` |
| strong line (`rule-strong`) | `#cbd2dc` | `#334051` |
| accent (`signal`) | `#2f54d6` cobalt | `#8ba3ff` |
| pass / hold / stop | `#127a4b` / `#9a5a00` / `#b42318` | `#4cc38a` / `#e5a54b` / `#f3857c` |
| synthetic | `#6a4cc0` | `#b7a3f2` |

Chart series use the validated categorical order from the dataviz reference palette
(blue, orange, aqua, yellow, magenta, green, violet, red), assigned per model in a fixed order,
never by rank; single-series charts use the accent.

## Type

Instrument Sans (UI) and IBM Plex Mono (identifiers only: request ids, model aliases, hashes).
Scale: 12 / 13 / 14 / 16 / 19 / 23 / 28 / 34. KPI figures are 28 px semibold with tabular
numerals and -0.02em tracking.

## Components

Shell (sidebar with icon + label per item, cobalt rail on the active item, tooltips on the
collapsed rail), theme switch (System / Light / Dark, instant, persisted in a cookie read on the
server so the first paint is right, OS changes followed in System mode by CSS), KPI tiles with
sparklines and period deltas, interactive SVG charts (crosshair + tooltip, keyboard-focusable
columns, a table view for each), status badges (shape + word), meters for budgets, segmented
range control (7 / 14 / 30 / 90 days), empty, loading and error states with a next step.
