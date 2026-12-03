#!/usr/bin/env python3
"""
Render a site's fail.csv as a grouped HTML fail-case table (<data>/viewer/fail.html).

Rows are grouped by device: same serial_number is merged into one block (a
device that failed more than once shows every event under one serial cell).
Weeks (builds) are the outer group, picked from a left sidebar grouped by family
(PVT / DVT / Week), most-recent build first. Columns:

    serial_number | result | pass bin | bin (reason) | stage | workload
    | elapsed_s | card_temp | hbm_temp | inlet_temp

The stage cell folds in the iteration for the iteration stage (``iteration(10/15)``),
and ``workload`` is the running workload's filename. ``elapsed_s`` is how long the
workload had been running when it failed (fail_at - workload_start_at, straight from
fail.csv — for the iteration stage that is time inside THAT iteration, which the stage
cell names). ``hbm_temp`` is the MAX over the four chiplets' HBM temps (fail.csv keeps
them per chiplet as hbm_cl0..cl3_temp). ``elapsed_s``/``card_temp``/``hbm_temp`` are
expand-only columns (see EXPAND_ONLY_KEYS): the collapsed view stays on the identity
of the fail and keeps the card's thermal condition to the server-side inlet temp; when
the toggle is on, how far into the workload it died and the per-card temps join it.

Each device is rendered as two row sets toggled by a page-level control (top
right, 펼치기/접기):
  * collapsed (default) — the earliest round's fails (round 1 if present, else the
    round-2-only fallback), with the ``enhanced_stress`` fail dropped when a later
    ``subsequent`` fail exists in that round (so the meaningful fail shows, not the
    graded-away enhanced one).
  * expanded — every fail event: round 1 AND round 2 (retest), enhanced AND
    subsequent, plus the elapsed_s / card_temp / hbm_temp columns. Retest-round events carry
    a small ``2nd`` badge. A device that was retested and PASSED gets one extra slim
    ``PASS`` row holding only inlet_temp: the passing run leaves no fail event, so its
    thermal condition is otherwise invisible — the value is the MAX inlet over that
    run's workload at the test unit of the device's most recent fail (same workload,
    so the two are comparable). Its device temps stay blank: the card's slot in the
    pass run is unknown here, so the per-slot npu log cannot be picked safely.

``result`` is the device's FINAL retest-aware verdict (Pass green / Fail red) and
``pass bin`` its graded pass bin as ``2RB4(C1)`` — both from collect_srt_result, so
they agree with summary.html. The bin (reason) cell shows the reason (e.g. ERR_HBM)
prominently, and under it the bin code with its fail_detail as ``f31 (HBM UE Fail)``.

The data dir comes from the site (common.SITES); main(site).

Run:
    python build_fail_html.py                 # default site (pega)
    python build_fail_html.py --site rtower
"""

from __future__ import annotations

import argparse
import csv
import html
import re
from collections import Counter
from pathlib import Path

import build_fail_data as bfd
import build_fail_timing as bft
import collect_srt_result as csr
import common

# (csv key, header label) for the per-event columns (fail_detail is shown inline
# in the bin cell, not as its own column; week/serial handled apart). The stage
# cell folds in the iteration as ``iteration(N/M)`` (see stage_label).
EVENT_COLUMNS = [
    ("stage", "stage"),
    ("filename", "workload"),
    ("elapsed_s", "elapsed_s"),
    ("card_temp", "card_temp"),
    ("hbm_temp", "hbm_temp"),
    ("inlet_temp", "inlet_temp"),
]
NUM_KEYS = {"elapsed_s", "card_temp", "hbm_temp", "inlet_temp"}  # right-aligned numerics
# elapsed_s + the per-card device temps: kept out of the collapsed view, shown when
# 펼치기 is on (CSS hides/shows the ``xcol`` cells; see col_class and the .xcol rules).
EXPAND_ONLY_KEYS = {"elapsed_s", "card_temp", "hbm_temp"}
ENHANCED_STAGE = "enhanced_stress"  # the graded-away stress fail; hidden when a subsequent fail exists
TOP_FAIL_TYPES = 15
TEST_UNIT_REASON_RE = re.compile(r"^ERR_TEST_UNIT_\d+$")

# Build sidebar + collapse/expand toggle, shared by fail.html and result.html (plain
# string). The sidebar buttons set the Build From / To range (FAIL_FILTER_JS); a hidden
# checkbox expands. On a wide viewport the sidebar hangs in the left gutter so the table
# keeps the full 1240px measure.
FAIL_LAYOUT_CSS = """
  .failwrap > input[type="checkbox"] { position: absolute; opacity: 0; width: 0; height: 0; }
  .fail-layout { display: flex; gap: 20px; align-items: flex-start; }
  @media (min-width: 1540px) { .fail-layout { margin-left: -124px; } }
  .sidebar { flex: none; width: 104px; position: sticky; top: var(--sidebar-top, 16px);
    max-height: calc(100vh - var(--sidebar-top, 16px) - 16px); overflow-y: auto; }
  .sgroup + .sgroup { margin-top: 14px; }
  .sgroup-title { font-size: 11px; font-weight: 700; letter-spacing: .06em; color: var(--muted);
    padding: 0 10px 4px; }
  .sidebar .sbtn { display: block; width: 100%; text-align: left; padding: 5px 10px; cursor: pointer;
    font: inherit; font-size: 13px; font-weight: 600; color: var(--secondary); white-space: nowrap;
    font-variant-numeric: tabular-nums; background: none; border: 0; border-left: 2px solid transparent;
    border-radius: 0 6px 6px 0; }
  .sidebar .sbtn:hover { color: var(--text); }
  .sidebar .sbtn.on { color: var(--text); background: var(--head-bg); border-left-color: var(--text); }
  .sidebar .sbtn:focus-visible { outline: 2px solid var(--group-border); outline-offset: -2px; }
  .fail-main { flex: 1; min-width: 0; position: relative; }
  .panel { margin-bottom: 26px; }
  .panel.out, .panel.zero { display: none; }
  .panel-head { font-size: 16px; font-weight: 700; line-height: 30px; margin: 0 0 10px; }
  .expand-btn { position: absolute; top: 0; right: 0; cursor: pointer; user-select: none;
    white-space: nowrap; font-size: 12px; font-weight: 600; color: var(--secondary);
    padding: 5px 12px; border: 1px solid var(--grid); border-radius: 8px; }
  .expand-btn:hover { color: var(--text); }
  .expand-btn::after { content: "펼치기  +"; }
  #expand:checked ~ .fail-layout .expand-btn::after { content: "접기  \\2212"; }
  #expand:checked ~ .fail-layout .expand-btn { color: var(--text); background: var(--head-bg); }
  .failwrap tr.eview { display: none; }
  #expand:checked ~ .fail-layout tr.cview { display: none; }
  #expand:checked ~ .fail-layout tr.eview { display: table-row; }
  .failwrap th.xcol, .failwrap td.xcol { display: none; }
  #expand:checked ~ .fail-layout th.xcol,
  #expand:checked ~ .fail-layout td.xcol { display: table-cell; }
  .fc-filters { display: flex; flex-wrap: wrap; align-items: end; gap: 8px 14px; margin: 0 0 16px;
    padding: 10px 12px; border: 1px solid var(--grid); border-radius: 10px; background: var(--surface); }
  .fc-filters label { display: grid; gap: 3px; font-size: 11px; font-weight: 600; color: var(--muted); }
  .fc-filters select, .fc-filters input[type="search"], .fc-filters button { font: inherit; font-size: 13px;
    color: var(--text); background: var(--surface); border: 1px solid var(--grid); border-radius: 6px;
    padding: 4px 8px; color-scheme: light dark; }
  .fc-filters input[type="search"] { width: 15rem; max-width: 100%; }
  .fc-filters button { cursor: pointer; color: var(--secondary); font-weight: 600; }
  .fc-filters button:hover { color: var(--text); border-color: var(--group-border); }
  .fc-count { margin-left: auto; font-size: 12px; color: var(--secondary); font-variant-numeric: tabular-nums;
    padding-bottom: 5px; }
  .sidebar .sbtn .lc { float: right; font-weight: 400; font-size: 11px; color: var(--muted); }
  .sidebar .sbtn.zero { opacity: .45; }
  .sgroup-all { margin-bottom: 14px; }
  .panel-head .pcount { font-size: 12px; font-weight: 600; color: var(--muted); margin-left: 8px; }
  .fc-empty { color: var(--muted); font-size: 13px; margin: 0 0 12px; line-height: 30px; }
  .failwrap tbody[hidden] { display: none; }
  .failwrap tr.nomatch > td:not([rowspan]) { opacity: .38; }
  @media (max-width: 720px) {
    .fail-layout { flex-direction: column; gap: 12px; }
    .sidebar { position: static; width: 100%; max-height: none; display: flex; gap: 12px;
      overflow-x: auto; }
    .sgroup { display: flex; align-items: center; }
    .sgroup + .sgroup { margin-top: 0; }
    .sgroup-title { padding: 0 4px 0 0; }
    .sgroup-all { margin-bottom: 0; }
    .sidebar .sbtn { width: auto; border-left: 0; border-radius: 6px; }
    .sidebar .sbtn .lc { float: none; margin-left: 4px; }
  }
"""

FAIL_FILTER_JS = """
(function () {
  var wrap = document.querySelector(".failwrap");
  var from = document.getElementById("fc-from");
  if (!wrap || !from) return;
  var to = document.getElementById("fc-to"), kind = document.getElementById("fc-kind"),
      vec = document.getElementById("fc-vec"), q = document.getElementById("fc-q"),
      out = document.getElementById("fc-count"), empty = document.getElementById("fc-empty");
  var panels = Array.prototype.slice.call(wrap.querySelectorAll(".panel[data-b]"));
  var btns = Array.prototype.slice.call(wrap.querySelectorAll(".sidebar .sbtn"));
  var listed = {};
  Array.prototype.forEach.call(kind.options, function (o) { if (o.value && o.value !== "__other") listed[o.value] = true; });
  function kindOk(tr, k) {
    if (!k) return true;
    var t = tr.getAttribute("data-k");
    return k === "__other" ? !listed[t] : t === k;
  }
  function apply() {
    var lo = parseInt(from.value, 10), hi = parseInt(to.value, 10);
    if (lo > hi) { var t = lo; lo = hi; hi = t; }
    var k = kind.value, v = vec.value, text = q.value.trim().toLowerCase(), active = !!(k || v || text);
    var nDev = 0, nEv = 0, total = 0, perB = {};
    panels.forEach(function (p) {
      var b = parseInt(p.getAttribute("data-b"), 10), inRange = b >= lo && b <= hi, shown = 0;
      Array.prototype.forEach.call(p.querySelectorAll("tbody.dev"), function (tb) {
        var any = false;
        Array.prototype.forEach.call(tb.querySelectorAll("tr[data-k]"), function (tr) {
          var ok = kindOk(tr, k) &&
                   (!v || tr.getAttribute("data-v") === v) &&
                   (!text || tr.getAttribute("data-q").indexOf(text) >= 0);
          tr.classList.toggle("nomatch", active && !ok);
          if (ok) { any = true; if (inRange && tr.classList.contains("eview")) nEv++; }
        });
        tb.hidden = !any;
        if (any) shown++;
      });
      p.classList.toggle("out", !inRange);
      p.classList.toggle("zero", shown === 0);
      var pc = p.querySelector(".pcount");
      if (pc) pc.textContent = shown + " devices";
      if (inRange) nDev += shown;
      perB[b] = shown;
      total += shown;
    });
    var full = from.selectedIndex === 0 && to.selectedIndex === to.options.length - 1;
    btns.forEach(function (bt) {
      var key = bt.getAttribute("data-b");
      var c = key === "all" ? total : (perB[parseInt(key, 10)] || 0);
      bt.classList.toggle("zero", c === 0);
      bt.classList.toggle("on", key === "all" ? full : (from.value === key && to.value === key));
      var lc = bt.querySelector(".lc");
      if (lc) lc.textContent = c;
    });
    if (empty) empty.hidden = nDev > 0;
    out.textContent = nDev + " devices · " + nEv + " events";
  }
  btns.forEach(function (bt) {
    bt.addEventListener("click", function () {
      var key = bt.getAttribute("data-b");
      if (key === "all") {
        from.selectedIndex = 0;
        to.selectedIndex = to.options.length - 1;
      } else {
        from.value = key;
        to.value = key;
      }
      apply();
    });
  });
  [from, to, kind, vec].forEach(function (el) { el.addEventListener("change", apply); });
  q.addEventListener("input", apply);
  document.getElementById("fc-reset").addEventListener("click", function () {
    from.selectedIndex = 0;
    to.selectedIndex = to.options.length - 1;
    kind.value = "";
    vec.value = "";
    q.value = "";
    apply();
  });
  apply();
})();
"""


def cell(value: str) -> str:
    """Escaped cell content, with a muted dash for blanks."""
    value = (value or "").strip()
    return html.escape(value) if value else '<span class="empty">&ndash;</span>'


def col_class(key: str) -> str:
    """Classes for one event column's cells (and its header): ``num`` right-aligns
    the numeric ones, ``xcol`` marks the columns only the expanded view shows."""
    cls = ["num"] if key in NUM_KEYS else []
    if key in EXPAND_ONLY_KEYS:
        cls.append("xcol")
    return " ".join(cls)


def stage_label(ev: dict) -> str:
    """Stage name, with the iteration folded in for the iteration stage:
    ``iteration(10/15)`` (or ``iteration(10)`` when the total is unknown)."""
    stage = (ev.get("stage") or "").strip()
    if stage != "iteration":
        return stage
    n = (ev.get("iteration") or "").strip()
    m = (ev.get("iteration_total") or "").strip()
    if n and m:
        return f"iteration({n}/{m})"
    return f"iteration({n})" if n else stage


def vector_key(ev: dict) -> str:
    """Vector filter key: ``stage|test unit``, or ``-`` outside any workload."""
    unit = (ev.get("test_unit_no") or "").strip()
    return f'{(ev.get("stage") or "").strip()}|{unit}' if unit.isdigit() else "-"


def vector_label(ev: dict) -> str:
    """``TU42 · gpt-oss-120b_b1_rsd4_0`` (slot workload, else the .bin actually run)."""
    unit = (ev.get("test_unit_no") or "").strip()
    if not unit.isdigit():
        return bft.file_of(ev)
    name = bft.SLOT.get(((ev.get("stage") or "").strip(), int(unit))) or bft.file_of(ev)
    return f"TU{unit} · {name}" if name else f"TU{unit}"


def fail_type(ev: dict) -> str:
    """Fail type: f31 / f22 by bin, else fail_detail, else reason (ERR_TEST_UNIT_N merged)."""
    binc = (ev.get("bin") or "").strip()
    if binc in bft.DOT_BINS:
        return bft.DOT_BINS[binc]
    detail = (ev.get("fail_detail") or "").strip()
    if detail:
        return detail
    reason = (ev.get("reason") or "").strip()
    if TEST_UNIT_REASON_RE.match(reason):
        return "ERR_TEST_UNIT_xx (상세 없음)"
    return reason or "(reason 없음)"


def event_attrs(ev: dict) -> str:
    """Filter keys of one event row: fail type, vector and lower-cased search text."""
    text = " ".join((ev.get(k) or "").strip() for k in ("serial_number", "reason", "bin")).lower()
    return (f' data-k="{html.escape(fail_type(ev), quote=True)}"'
            f' data-v="{html.escape(vector_key(ev), quote=True)}"'
            f' data-q="{html.escape(text, quote=True)}"')


def group_rows(rows: list[dict]) -> list[tuple[str, list[tuple[str, list[dict]]]]]:
    """Group rows by week, then by serial_number, preserving first-seen order."""
    weeks: dict[str, dict[str, list[dict]]] = {}
    for r in rows:
        weeks.setdefault(r.get("week", ""), {}).setdefault(
            r.get("serial_number", ""), []
        ).append(r)
    return [(wk, list(devs.items())) for wk, devs in weeks.items()]


def week_sort_key(devices: list[tuple[str, list[dict]]]) -> int:
    """Numeric manufacturing week of a group (from any serial), for recency sort;
    -1 when unknown so odd groups sink to the bottom."""
    serial = devices[0][0] if devices else ""
    return common.build_order(serial)


def order_events(events: list[dict]) -> list[dict]:
    """Round 1 before round 2, then chronological by fail_at."""
    return sorted(events, key=lambda e: (e.get("round", "1st") == "2nd", e.get("fail_at", "")))


def split_events(events: list[dict]) -> tuple[list[dict], list[dict]]:
    """(collapsed, expanded) event sets for one device.

    expanded  — every fail event (round 1 + round 2, enhanced + subsequent).
    collapsed — the earliest round that has events (round 1 if present, else the
                round-2-only fallback), with the enhanced_stress event dropped when
                a non-enhanced ("subsequent") fail also exists in that round."""
    expanded = order_events(events)
    r1 = [e for e in expanded if e.get("round", "1st") != "2nd"]
    base = r1 if r1 else expanded  # round-1 only; fall back to round-2-only devices
    subsequent = [e for e in base if (e.get("stage") or "").strip() != ENHANCED_STAGE]
    collapsed = subsequent if subsequent else base
    return collapsed, expanded


def pass_bin_label(stat: dict) -> str:
    """Pass bin as ``bin(grade)`` (e.g. 2RB4(C1)); blank if the device never passed."""
    pb, grade = stat.get("pass_bin", ""), stat.get("grade", "")
    if pb and grade:
        return f"{pb}({grade})"
    return pb or ""


def bin_cell(ev: dict) -> str:
    """The bin (reason) cell: reason prominent, bin code + fail_detail beneath it,
    and a small ``2nd`` badge on retest-round events."""
    bin_code = html.escape((ev.get("bin") or "").strip())
    reason = html.escape((ev.get("reason") or "").strip())
    detail = html.escape((ev.get("fail_detail") or "").strip())
    detail_html = f' <span class="fail-detail">({detail})</span>' if detail else ""
    badge = '<span class="round-badge">2nd</span>' if (ev.get("round") or "").strip() == "2nd" else ""
    return (
        f'<td class="bin">{badge}<span class="reason">{reason}</span>'
        f'<span class="bin-code"><span class="bin-val">{bin_code}</span>'
        f"{detail_html}</span></td>"
    )


def event_value(ev: dict, key: str) -> str:
    """One event column's value: straight from the fail.csv row, except ``stage``
    (folds in the iteration) and ``hbm_temp`` (MAX over the four chiplets' HBM
    temps, which fail.csv keeps as separate hbm_cl0..cl3 columns)."""
    if key == "stage":
        return stage_label(ev)
    if key == "hbm_temp":
        return bfd.hbm_temp_max(ev)
    return ev.get(key, "")


def event_cells(ev: dict) -> str:
    """The per-event cells: bin (reason) + stage / workload / temps (all from the
    fail.csv row; the temp columns are the fail-window MAX)."""
    tds = [bin_cell(ev)]
    for key, _ in EVENT_COLUMNS:
        tds.append(f'<td class="{col_class(key)}">{cell(event_value(ev, key))}</td>')
    return "".join(tds)


def pass_cells(events: list[dict], stat: dict) -> str:
    """Extra row for a device that was retested and PASSED: the passing run leaves
    no fail event, so its thermal condition is invisible here. Fill just the inlet
    temp — the MAX over the passing run's workload that the device most recently
    failed at (same test unit), so the pass run can be compared with the fail.
    '' when the device never passed, was not retested, or the log has no such unit."""
    run_dir = stat.get("pass_run_dir") or ""
    if stat.get("result") != "Pass" or not run_dir:
        return ""
    try:
        if int(stat.get("test_count") or 0) < 2:
            return ""
    except (TypeError, ValueError):
        return ""
    ref = next((e for e in reversed(order_events(events))
                if (e.get("test_unit_no") or "").strip()), None)
    if ref is None:
        return ""
    temp = bfd.unit_inlet_temp(Path(run_dir), (ref.get("test_unit_no") or "").strip())
    if not temp:
        return ""
    wl = (ref.get("filename") or "").strip()
    tip = html.escape(
        f'pass run {stat.get("pass_run", "")} · test_unit_{ref.get("test_unit_no")}'
        + (f" ({wl})" if wl else "") + " 구간 MAX",
        quote=True,
    )
    temp_td = f'<span title="{tip}">{html.escape(temp)}</span>'
    tds = ['<td class="bin"><span class="pass-badge">PASS</span></td>']
    for key, _ in EVENT_COLUMNS:
        inner = temp_td if key == "inlet_temp" else '<span class="empty">&ndash;</span>'
        tds.append(f'<td class="{col_class(key)}">{inner}</td>')
    return "".join(tds)


def render_row_set(serial: str, events: list[dict], stat: dict, view_cls: str,
                   extra_cells: str = "") -> str:
    """Rows for one device's event set (``cview`` collapsed / ``eview`` expanded).
    serial/result/pass-bin span the set via rowspan, so each set is internally
    consistent and the two sets can be toggled by showing/hiding whole <tr>s.
    ``extra_cells`` appends one trailing row (the pass-run inlet temp)."""
    if not events:
        return ""
    result = stat.get("result", "Fail")  # in fail.csv but unseen -> treat as Fail
    rcls = "result-pass" if result == "Pass" else "result-fail"
    body = [(view_cls, event_cells(ev), event_attrs(ev)) for ev in events]
    if extra_cells:
        body.append((f"{view_cls} pass-row", extra_cells, ""))
    n = len(body)
    out: list[str] = []
    for i, (cls, cells, attrs) in enumerate(body):
        tds = [f'<tr class="{cls} group-start"{attrs}>' if i == 0 else f'<tr class="{cls}"{attrs}>']
        if i == 0:
            tds.append(f'<td class="serial" rowspan="{n}">{html.escape(serial)}</td>')
            tds.append(f'<td class="result {rcls}" rowspan="{n}">{html.escape(result)}</td>')
            tds.append(f'<td class="tests" rowspan="{n}">{cell(str(stat.get("test_count", "")))}</td>')
            tds.append(f'<td class="pass-bin" rowspan="{n}">{cell(pass_bin_label(stat))}</td>')
        tds.append(cells)
        tds.append("</tr>")
        out.append("".join(tds))
    return "\n".join(out)


def render_week_rows(devices, stats: dict[str, dict]) -> str:
    """Table body for one week's devices: each device emits a collapsed row set
    (``cview``, shown by default) and an expanded row set (``eview``, shown when the
    page-level toggle is on)."""
    out: list[str] = []
    for serial, events in devices:
        stat = stats.get(serial, {})
        collapsed, expanded = split_events(events)
        rows = [render_row_set(serial, collapsed, stat, "cview"),
                # the pass-run inlet temp row only exists in the expanded view
                render_row_set(serial, expanded, stat, "eview", pass_cells(events, stat))]
        out.append('<tbody class="dev">\n' + "\n".join(r for r in rows if r) + "\n</tbody>")
    return "\n".join(out)


def render_filters(rows: list[dict], grouped: list) -> str:
    """Filter bar over the Fail Cases panels: Build From / To, fail type, vector, search."""
    builds = sorted({(week_sort_key(devs), wk) for wk, devs in grouped})

    def esc(s) -> str:
        return html.escape(str(s), quote=True)

    def build_opts(pick: int) -> str:
        return "".join(f'<option value="{o}"{" selected" if i == pick else ""}>{esc(wk)}</option>'
                       for i, (o, wk) in enumerate(builds))

    types = sorted(Counter(fail_type(r) for r in rows).items(), key=lambda x: (-x[1], x[0]))
    cut = types[TOP_FAIL_TYPES - 1][1] if len(types) > TOP_FAIL_TYPES else 0
    top = [(t, n) for t, n in types if n >= cut]
    rest = [(t, n) for t, n in types if n < cut]
    kind_opts = "".join(f'<option value="{esc(t)}">{esc(t)} ({n})</option>' for t, n in top)
    if rest:
        kind_opts += (f'<option value="__other">그 외 {len(rest)}종 ({sum(n for _, n in rest)})</option>')
    vectors: dict[str, tuple[str, int, str]] = {}
    for r in rows:
        key = vector_key(r)
        if key != "-":
            stage = (r.get("stage") or "").strip()
            vectors.setdefault(key, (stage, int((r.get("test_unit_no") or "0").strip()), vector_label(r)))
    vec_count = Counter(vector_key(r) for r in rows)
    stage_rank = {s: i for i, s in enumerate(bft.STAGE_ORDER)}
    by_stage: dict[str, list[tuple[int, str, str]]] = {}
    for key, (stage, unit, label) in vectors.items():
        by_stage.setdefault(stage, []).append((unit, key, label))
    vec_opts = "".join(
        f'<optgroup label="{esc(stage)}">'
        + "".join(f'<option value="{esc(key)}">{esc(label)} ({vec_count[key]})</option>'
                  for unit, key, label in sorted(items))
        + "</optgroup>"
        for stage, items in sorted(by_stage.items(), key=lambda x: stage_rank.get(x[0], 99)))
    if vec_count.get("-"):
        vec_opts += f'<option value="-">workload 밖 (installation · finalize 등) ({vec_count["-"]})</option>'
    return (
        '<div class="fc-filters" role="group" aria-label="Fail Cases 필터">'
        f'<label for="fc-from">Build From<select id="fc-from">{build_opts(0)}</select></label>'
        f'<label for="fc-to">Build To<select id="fc-to">{build_opts(len(builds) - 1)}</select></label>'
        f'<label for="fc-kind">Fail 유형<select id="fc-kind"><option value="">전체</option>{kind_opts}</select></label>'
        f'<label for="fc-vec">Vector<select id="fc-vec"><option value="">전체</option>{vec_opts}</select></label>'
        '<label for="fc-q">검색<input type="search" id="fc-q" placeholder="card serial · reason · bin"></label>'
        '<button type="button" id="fc-reset">초기화</button>'
        '<span class="fc-count" id="fc-count" aria-live="polite"></span>'
        "</div>"
    )


def build_family(week: str) -> str:
    """Sidebar group of a build label: ``MP`` / ``PVT`` / ``DVT`` by prefix, else ``Week``."""
    for prefix in ("MP", "PVT", "DVT"):
        if week.upper().startswith(prefix):
            return prefix
    return "Week"


def render_fail_tabs(rows: list[dict], stats: dict[str, dict]) -> tuple[str, str]:
    """(markup, dynamic_css) for the fail table with a left build sidebar and the
    collapse/expand toggle. Builds are ordered most-recent first and grouped by
    family (PVT / DVT / Week) in the sidebar; the sidebar buttons are quick picks for
    the Build From / To filter, and the panels shown are the builds in that range.
    dynamic_css is empty now (kept so callers can still place it in ``<style>``)."""
    grouped = sorted(group_rows(rows), key=lambda x: week_sort_key(x[1]), reverse=True)

    # the device columns carry col_class too, so the expand-only ones (xcol) hide and
    # show together with their cells
    head_html = "".join(
        f"<th>{html.escape(h)}</th>"
        for h in ["serial_number", "result", "test_count", "pass bin", "bin (reason)"]
    ) + "".join(
        f'<th class="{col_class(key)}">{html.escape(label)}</th>'
        for key, label in EVENT_COLUMNS
    )

    # one sidebar button + panel per build, plus "전체"; the buttons only set the
    # Build From / To range, and the panels shown are always the builds in that range.
    panels: list[str] = []
    families: dict[str, list[str]] = {}
    for wk, devices in grouped:
        order = week_sort_key(devices)
        families.setdefault(build_family(wk), []).append(
            f'<button type="button" class="sbtn" data-b="{order}">{html.escape(wk)}<span class="lc"></span></button>'
        )
        panels.append(
            f'<div class="panel" data-b="{order}">'
            f'<div class="panel-head">{html.escape(wk)}<span class="pcount"></span></div>'
            f'<div class="scroll"><table>'
            f'<thead><tr>{head_html}</tr></thead>\n{render_week_rows(devices, stats)}\n'
            f"</table></div></div>"
        )
    sidebar = ('<div class="sgroup sgroup-all"><button type="button" class="sbtn on" data-b="all">'
               '전체<span class="lc"></span></button></div>') + "".join(
        f'<div class="sgroup"><div class="sgroup-title">{html.escape(fam)}</div>{"".join(btns)}</div>'
        for fam, btns in families.items()
    )
    tabs_html = (
        '<input type="checkbox" id="expand">'
        + render_filters(rows, grouped)
        + '<div class="fail-layout">'
        + f'<nav class="sidebar" aria-label="Build 범위 빠른 선택">{sidebar}</nav>'
        + '<div class="fail-main">'
        + '<label for="expand" class="expand-btn"></label>'
        + '<p class="fc-empty" id="fc-empty" hidden>조건에 맞는 fail이 없습니다.</p>'
        + f'<div class="panels">{"".join(panels)}</div>'
        + "</div></div>"
    )
    markup = f'<div class="failwrap">\n{tabs_html}\n    </div>\n<script>{FAIL_FILTER_JS}</script>'
    return markup, ""


def render_html(rows: list[dict], stats: dict[str, dict]) -> str:
    n_events = len(rows)
    n_devices = len({r.get("serial_number", "") for r in rows})
    n_weeks = len(group_rows(rows))
    tabs_html, dynamic_css = render_fail_tabs(rows, stats)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SRT Fail Cases</title>
<style>
  :root {{
    color-scheme: light;
    --page: #f9f9f7;
    --surface: #fcfcfb;
    --text: #0b0b0b;
    --secondary: #52514e;
    --muted: #898781;
    --grid: #e1e0d9;
    --group-border: #c3c2b7;
    --head-bg: #f2f1ec;
    --pass: #1a7f37;
    --fail: #c0362c;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      color-scheme: dark;
      --page: #0d0d0d;
      --surface: #1a1a19;
      --text: #ffffff;
      --secondary: #c3c2b7;
      --muted: #898781;
      --grid: #2c2c2a;
      --group-border: #4a4a47;
      --head-bg: #232321;
      --pass: #3fb950;
      --fail: #f85149;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 32px 24px 56px;
    background: var(--page);
    color: var(--text);
    font-family: system-ui, -apple-system, "Segoe UI", sans-serif;
    font-size: 14px;
    line-height: 1.5;
  }}
  /* 1240px is what the EXPANDED table needs to show its last column (inlet_temp)
     without a horizontal scroll; same measure as result.html / fail_timing.html. */
  .wrap {{ max-width: 1240px; margin: 0 auto; }}
  h1 {{ font-size: 20px; margin: 0 0 4px; }}
  .summary {{ color: var(--secondary); margin: 0 0 20px; font-size: 13px; }}
  .summary b {{ color: var(--text); font-variant-numeric: tabular-nums; }}
  {FAIL_LAYOUT_CSS}
  {dynamic_css}
  .scroll {{ overflow-x: auto; border: 1px solid var(--grid); border-radius: 10px; }}
  table {{
    border-collapse: collapse;
    width: 100%;
    background: var(--surface);
    font-variant-numeric: tabular-nums;
  }}
  thead th {{
    position: sticky; top: 0;
    background: var(--head-bg);
    text-align: left;
    font-size: 12px;
    font-weight: 600;
    color: var(--secondary);
    padding: 10px 12px;
    white-space: nowrap;
    border-bottom: 1px solid var(--group-border);
  }}
  td {{
    padding: 9px 12px;
    border-top: 1px solid var(--grid);
    vertical-align: top;
  }}
  tr.group-start > td {{ border-top: 2px solid var(--group-border); }}
  td.serial {{
    font-weight: 600;
    vertical-align: middle;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }}
  td.result {{
    font-weight: 700;
    vertical-align: middle;
    white-space: nowrap;
  }}
  .result-pass {{ color: var(--pass); }}
  .result-fail {{ color: var(--fail); }}
  td.pass-bin {{
    vertical-align: middle;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }}
  td.bin {{ white-space: nowrap; }}
  .round-badge {{ display: inline-block; font-size: 10px; font-weight: 700; color: var(--fail);
    border: 1px solid var(--fail); border-radius: 4px; padding: 0 4px; margin-right: 6px;
    vertical-align: middle; }}
  /* retest-passed device: one slim row carrying only the pass run's inlet temp */
  tr.pass-row > td {{ padding: 3px 12px; font-size: 12px; color: var(--secondary);
    background: color-mix(in srgb, var(--pass) 7%, transparent); }}
  .pass-badge {{ display: inline-block; font-size: 10px; font-weight: 700; color: var(--pass);
    border: 1px solid var(--pass); border-radius: 4px; padding: 0 4px; vertical-align: middle; }}
  .reason {{ font-weight: 600; font-size: 14px; }}
  .bin-code {{ display: block; font-size: 11px; }}
  .bin-val {{ font-weight: 700; color: var(--secondary); }}
  .fail-detail {{ color: var(--muted); }}
  td.num {{ text-align: right; white-space: nowrap; }}
  .empty {{ color: var(--muted); }}
</style>
</head>
<body>
  <div class="wrap">
    <h1>SRT Fail Cases</h1>
    <p class="summary">
      <b>{n_events}</b> fail events &middot;
      <b>{n_devices}</b> devices &middot;
      <b>{n_weeks}</b> builds &middot; grouped by serial number
    </p>
    {tabs_html}
  </div>
</body>
</html>
"""


def main(site: str = common.DEFAULT_SITE) -> int:
    src, data_dir = common.site_paths(site)
    csv_path = data_dir / "fail.csv"
    if not csv_path.is_file():
        print(f"fail.csv not found for site '{site}': {csv_path}")
        return 1
    with open(csv_path, newline="", encoding="utf-8") as fh:
        # kept + retest runs (the toggle shows/hides round 2); source=excluded rows
        # are for fail_timing.html only
        rows = [r for r in csv.DictReader(fh) if r.get("source") != "excluded"]
    if not rows:
        print("fail.csv has no rows.")
        return 1

    # Final per-device result + pass bin (retest-aware) from the same authority
    # collect_srt_result / summary.html uses.
    stats = {d["serial"]: d for d in csr.device_stats(src, csv_path)}

    out_path = data_dir / "viewer" / "fail.html"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_html(rows, stats), encoding="utf-8")
    print(f"Wrote {len(rows)} fail rows to {out_path}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Render a site's fail.csv as an HTML table.")
    parser.add_argument(
        "--site",
        choices=sorted(common.SITES),
        default=common.DEFAULT_SITE,
        help=f"Which dataset/site to render (default: {common.DEFAULT_SITE}).",
    )
    raise SystemExit(main(parser.parse_args().site))
