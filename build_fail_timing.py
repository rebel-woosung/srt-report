#!/usr/bin/env python3
"""
Render <data>/<site>/viewer/fail_timing.html — a dot-per-fail timeline of workload
retrace fails, split **first by stage** and then, inside each stage, one row per
**workload of the current pega SRT config** (WORKLOADS below; a fail is placed by
its (stage, test unit) slot, so a run of an older .bin still lands on the row that
slot owns and rows keep one name across revisions). Dots sit at the fail time as a % of that
workload's run span. Markers are neutral dots except the four kinds in DOT_LABELS
(f31 HBM / f22 HIGH_TEMP by bin, Golden mismatch by fail_detail, ERR_INVALID_CMD by
reason), which carry their own shape and are named in the legend.

The page carries the same chart as the gpt-oss review report (rb-common-report
palette): fail-kind toggles, a Build From / To range, and a hover/tap tooltip that
names the fail cause (fail_detail, else reason), bin, slot, time and card. The chart
draws only the workloads that actually failed (a row with no dot is noise), but the
TABLE under it lists every WORKLOADS slot — a 0-fail workload shows as a dimmed 0
row, so a missing name means "not in the config", never "no fail". Row, stage and
table counts follow the filters.

Span / position — the stage times are FIXED constants (STAGE_DURATION_S), not the
per-report CR13.json values, so every run is measured on one comparable scale:
  * prestress / poststress            -> span 1580s
  * enhanced_stress / baseline_stress -> span 7100s
  * iteration                         -> 180s x 15 = 2700s. Only this stage repeats,
    so its position is (iteration - 1) * 180 + elapsed_s: a fail in iteration 10/15
    lands at ~60-67%, not at "50% of 180s". Every other stage runs its workload once,
    and its position is simply elapsed_s.

Built from <data>/<site>/fail.csv (build_fail_data output); only rows that ran a
workload (test_unit_no set) with numeric elapsed_s and workload_duration_s>0 are
plotted, and only MODEL cards (fail.csv's model column) — the WORKLOADS/stage-time
scale below is the CR13 config, so a CR03 run measured on it would be meaningless.
Like the result page, the page keeps round-1 and retest runs and drops the
_excluded bucket (DROP_SOURCES). Run by main.py, or standalone:

    python build_fail_timing.py --site rtower
"""

from __future__ import annotations

import argparse
import csv
import html
import json
from collections import Counter, defaultdict
from pathlib import Path

import common

# The workload set every chart row is keyed to: the CURRENT pega SRT config
# (reports/pega/<newest run>/.../lib/config/workloads/CR13.json — the config stores
# the .bin names encrypted, these are the decoded ones the server.log prints).
# Stage order here is the run order; inside a stage the test unit id is the row order.
#
# A fail is placed by its (stage, test_unit_no) SLOT, not by the .bin it actually
# ran: an older run of the same slot (rtower's ucie_max_48 in iteration/1, say)
# lands on that slot so one row keeps one name across workload revisions. The .bin
# the run really used is in the dot tooltip. A (stage, unit) outside this table is
# not charted.
WORKLOADS: dict[str, list[tuple[int, str]]] = {
    "iteration": [
        (1, "ucie_max_evt1_v3"),
        (2, "hbm_max_lpudma_mix_1"),
    ],
    "prestress": [
        (11, "dcl_uciex2p3_max_evt1_v3"),
        (12, "dcl_hbmx2p3_max_evt1_fixed_v2"),
        (13, "dcl_max_evt1_fixed_v2"),
        (21, "resnet50_ss"),
        (22, "resnet50_ms"),
        (23, "retinanet"),
        (24, "bert_large"),
        (25, "qwen2-7b_b1_rsd4_0"),
        (26, "gpt-oss-120b_b4_rsd4_0"),
    ],
    "enhanced_stress": [
        (31, "tdp_mx2p2_max_cl1_3_evt1_v3"),
        (41, "llama3.3-70b-kv_b1_rsd4_0"),
        (42, "gpt-oss-120b_b1_rsd4_0"),
    ],
    "baseline_stress": [
        (51, "tdp_mx2p2_max_cl1_3_evt1_v3"),
        (61, "llama3.3-70b-kv_b1_rsd4_0"),
        (62, "gpt-oss-120b_b1_rsd4_0"),
    ],
    "poststress": [
        (71, "dcl_uciex2p3_max_evt1_v3"),
        (72, "dcl_hbmx2p3_max_evt1_fixed_v2"),
        (73, "dcl_max_evt1_fixed_v2"),
        (81, "resnet50_ss"),
        (82, "resnet50_ms"),
        (83, "retinanet"),
        (84, "bert_large"),
        (85, "qwen2-7b_b1_rsd4_0"),
        (86, "gpt-oss-120b_b4_rsd4_0"),
    ],
}
# (stage, test_unit_no) -> workload name, and the row order inside a stage.
SLOT = {(stage, unit): name for stage, wls in WORKLOADS.items() for unit, name in wls}
SLOT_ORDER = {(stage, unit): i for stage, wls in WORKLOADS.items()
              for i, (unit, _) in enumerate(wls)}
STAGE_ORDER = list(WORKLOADS)

# .bin names dropped before the slot lookup (name without the extension).
#   test_hbm_max: a one-off trial workload run in an iteration slot, not SRT's.
EXCLUDE_WORKLOADS = {"test_hbm_max"}

# Fail reasons that are NOT a fail while running the workload: the device never
# got into the workload (config apply / boot / card missing), so its "position"
# would be a meaningless 0%. This page counts in-workload fails only.
EXCLUDE_REASONS = {"ERR_FAIL_HW_CFG", "ERR_BOOT_FAIL", "ERR_CARD_NOT_PRESENT"}

# A run whose device ended at this bin was interrupted midway — its record is not a
# completed test, so its fails are not counted here.
INTERRUPTED_BIN = "f99-99"

# The only product charted, matched against fail.csv's model column (TEST_RESULT
# category / extra.model_name). Report dir names all say CR13, but some rtower runs
# actually ran CR03 cards — a different product whose workloads are not this WORKLOADS
# set, so its fails have no comparable position here. A row with an EMPTY model is
# kept: older reports predate the field. Only this page filters on the product;
# fail.csv and every other consumer keep CR03 rows.
MODEL = "RBLN-CR13"

# Fail kinds that get their own marker (everything else is the neutral dot). Two are
# keyed by the bin code; the other two have no bin of their own — Golden mismatch is
# binned per test unit (f171/f174/f192/…) and only fail_detail names it, and an
# invalid command is only named by its reason — so they are matched on those fields.
# All four are named in the legend, so the marker is never the only carrier.
DOT_BINS = {"f31": "f31 HBM", "f22": "f22 HIGH_TEMP"}
DOT_DETAILS = {"Golden mismatch": "golden"}
DOT_REASONS = {"ERR_INVALID_CMD": "invcmd"}
DOT_LABELS = {**DOT_BINS, "golden": "Golden mismatch", "invcmd": "ERR_INVALID_CMD"}
KIND_ORDER = ("f31", "f22", "golden", "invcmd", "other")
KIND_LABEL = {**DOT_LABELS, "other": "그 외 fail"}

DROP_SOURCES = {"excluded"}


def dot_kind(r: dict) -> str:
    """The marker class of one fail: its bin when that bin has its own marker, else
    the kind its fail_detail / reason names, else '' (the neutral dot)."""
    if (binc := (r.get("bin") or "").strip()) in DOT_BINS:
        return binc
    if kind := DOT_DETAILS.get((r.get("fail_detail") or "").strip()):
        return kind
    return DOT_REASONS.get((r.get("reason") or "").strip(), "")


def kind_of(r: dict) -> str:
    """dot_kind, with the neutral dot named 'other' (the filter / legend key)."""
    return dot_kind(r) or "other"


# FIXED per-stage workload time, in seconds — the basis every fail position is
# measured against. A given report's CR13.json may say something else (older runs
# were configured 400s / 1000s / 3550s), but a % is only comparable across runs if
# they all share one denominator, so the configured value is deliberately ignored.
# A stage not listed here falls back to the run's recorded workload_duration_s.
STAGE_DURATION_S = {
    "iteration": 180,
    "prestress": 1580,
    "poststress": 1580,
    "enhanced_stress": 7100,
    "baseline_stress": 7100,
}
ITERATION_REPEAT = 15  # iteration stage always spans 180s x 15 = 2700s

VB_W = 960
LBL_W = 118
X0, X1 = 330, 944
TOP = 30
ROW_H = 26
GROUP_GAP = 12
BAND = 7
DOT_R = 4.2


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def file_of(r: dict) -> str:
    """The .bin the run actually executed, without its extension ('' if the report
    had no filename block)."""
    return (r.get("filename") or "").strip().removesuffix(".bin")


def slot_of(r: dict) -> str | None:
    """The WORKLOADS row this fail belongs to, by its (stage, test_unit_no) slot.
    None when the pair is not in the current pega workload set."""
    unit = (r.get("test_unit_no") or "").strip()
    if not unit.isdigit():
        return None
    return SLOT.get(((r.get("stage") or "").strip(), int(unit)))


def load(fail_csv: Path) -> list[dict]:
    """Workload retrace fails with valid timing, tagged with _pct/_pos/_span/_src
    (plus _iter/_itot for iteration-stage fails, _wl for the WORKLOADS slot and
    _file for the .bin actually run). Skips fails whose reason is in
    EXCLUDE_REASONS (never entered the workload), whose run was interrupted
    (run_bin f99-99), whose workload .bin could not even be opened (wl_missing —
    a host/setup fail, not a device fail), whose card is another product (model set
    and != MODEL), whose .bin is in EXCLUDE_WORKLOADS or
    whose (stage, test unit) is not in WORKLOADS, and drops fails at position >=100% (elapsed >= the
    workload span) — a fail at/after the nominal end is a bad-timing artifact, not
    a real in-run position. Every surviving row is plotted as-is: one fail event
    read from two reports (a host that does not rotate server.log per run has the
    later report re-contain the earlier session's lines) stays two dots."""
    out: list[dict] = []
    dropped = skipped = unlisted = pre = aborted = nofile = 0
    other_model: Counter[str] = Counter()
    with open(fail_csv, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if not (r.get("test_unit_no") or "").strip():
                continue
            if (r.get("reason") or "").strip() in EXCLUDE_REASONS:
                pre += 1  # never entered the workload
                continue
            if (r.get("run_bin") or "").strip() == INTERRUPTED_BIN:
                aborted += 1  # run stopped midway -> not a completed test
                continue
            if (r.get("wl_missing") or "").strip() == "1":
                nofile += 1  # workload .bin could not be opened -> host/setup fail
                continue
            model = (r.get("model") or "").strip()
            if model and model != MODEL:
                other_model[model] += 1  # another product -> not this chart's scale
                continue
            if file_of(r) in EXCLUDE_WORKLOADS:
                skipped += 1
                continue
            slot = slot_of(r)
            if slot is None:
                unlisted += 1
                continue
            stage = (r.get("stage") or "").strip()
            e = _num(r.get("elapsed_s"))
            # fixed stage time (STAGE_DURATION_S); only an unlisted stage uses the
            # duration the run itself recorded
            d = STAGE_DURATION_S.get(stage) or _num(r.get("workload_duration_s"))
            if e is None or d is None or d <= 0:
                continue
            if stage == "iteration":
                # one workload run per iteration -> the span is all ITERATION_REPEAT of them
                it = int(min(max(_num(r.get("iteration")) or 1, 1), ITERATION_REPEAT))
                span, pos = d * ITERATION_REPEAT, (it - 1) * d + e
                r["_iter"], r["_itot"] = it, ITERATION_REPEAT
            else:
                span, pos = d, e
                r["_iter"] = r["_itot"] = None
            pct = 100.0 * pos / span
            if pct >= 100.0:
                dropped += 1
                continue
            r["_pct"] = max(0.0, pct)
            r["_pos"], r["_span"], r["_dur"] = int(pos), int(span), int(d)
            r["_wl"], r["_file"] = slot, file_of(r)
            r["_src"] = (r.get("source") or "1st").strip()  # tooltip only, not encoded
            out.append(r)
    if dropped:
        print(f"  dropped {dropped} fail(s) at position >=100% (bad timing)")
    if skipped:
        print(f"  skipped {skipped} fail(s) on excluded workloads "
              f"({', '.join(sorted(EXCLUDE_WORKLOADS))})")
    if unlisted:
        print(f"  skipped {unlisted} fail(s) on (stage, test unit) pairs outside WORKLOADS")
    if pre:
        print(f"  skipped {pre} pre-workload fail(s) ({', '.join(sorted(EXCLUDE_REASONS))})")
    if aborted:
        print(f"  skipped {aborted} fail(s) from interrupted runs (run_bin {INTERRUPTED_BIN})")
    if nofile:
        print(f"  skipped {nofile} fail(s) whose workload .bin could not be opened (wl_missing)")
    if other_model:
        detail = ", ".join(f"{m} {n}" for m, n in sorted(other_model.items()))
        print(f"  skipped {sum(other_model.values())} fail(s) on cards other than "
              f"{MODEL} ({detail})")
    return out


def x_of(pct: float) -> float:
    return X0 + pct / 100.0 * (X1 - X0)


def esc(s) -> str:
    return html.escape(str(s), quote=True)


def fmt_s(v) -> str:
    return "{:,}".format(int(v))


def build_of(r: dict) -> str:
    return common.build_label((r.get("serial_number") or "").strip())


def border_of(r: dict) -> int:
    return common.build_order((r.get("serial_number") or "").strip())


def marker(kind: str, cx: float, cy: float, r: float = DOT_R, attrs: str = "") -> str:
    """One fail marker, shaped by kind (see KIND_ORDER)."""
    a = f" {attrs}" if attrs else ""
    if kind in ("f31", "f22"):
        cls = "mk-fill" if kind == "f31" else "mk-hollow"
        return (f'<rect class="{cls}"{a} x="{cx - r:.1f}" y="{cy - r:.1f}" '
                f'width="{2 * r:.1f}" height="{2 * r:.1f}"/>')
    if kind == "golden":
        s = r * 1.35
        return (f'<polygon class="mk-hollow"{a} points="{cx:.1f},{cy - s:.1f} {cx + s:.1f},{cy:.1f} '
                f'{cx:.1f},{cy + s:.1f} {cx - s:.1f},{cy:.1f}"/>')
    if kind == "invcmd":
        s = r * 1.45
        return (f'<polygon class="mk-fill"{a} points="{cx:.1f},{cy - s:.1f} '
                f'{cx + s * 0.866:.1f},{cy + s * 0.5:.1f} {cx - s * 0.866:.1f},{cy + s * 0.5:.1f}"/>')
    return f'<circle class="mk-other"{a} cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}"/>'


def swatch(kind: str) -> str:
    return f'<svg viewBox="0 0 14 14" width="14" height="14" aria-hidden="true">{marker(kind, 7, 7)}</svg>'


def tip_of(r: dict) -> dict:
    """Tooltip fields of one fail: cause first (fail_detail, else reason)."""
    stage = (r.get("stage") or "").strip()
    unit = (r.get("test_unit_no") or "").strip()
    if r["_iter"]:
        t = (f'iter {r["_iter"]}/{r["_itot"]} · {fmt_s(_num(r.get("elapsed_s")) or 0)} s / '
             f'{r["_dur"]} s (그래프 {r["_pct"]:.0f}%)')
    else:
        t = f'{fmt_s(r["_pos"])} s / {fmt_s(r["_span"])} s ({r["_pct"]:.0f}%)'
    reason = (r.get("reason") or "").strip()
    detail = (r.get("fail_detail") or "").strip()
    return {
        "c": detail or reason, "rs": reason, "bin": (r.get("bin") or "").strip(),
        "rb": (r.get("run_bin") or "").strip(), "w": f"{stage} · TU{unit} · {r['_wl']}",
        "f": r["_file"] if r["_file"] and r["_file"] != r["_wl"] else "", "t": t,
        "s": (r.get("serial_number") or "").strip(), "b": build_of(r),
        "d": f'{(r.get("fail_at") or "")[:10]} · {r["_src"]}',
    }


def render_svg(groups: list[tuple[str, list[tuple[str, list[dict]]]]]) -> tuple[str, list[dict]]:
    """(svg, tooltip points) for one chart of every stage."""
    layout, glayout, y = [], [], float(TOP)
    for stage, items in groups:
        g_top = y
        for wl, rows in items:
            layout.append((stage, wl, rows, y))
            y += ROW_H
        glayout.append((stage, g_top, y, sum(len(rs) for _, rs in items)))
        y += GROUP_GAP
    bottom = y - GROUP_GAP
    vb_h = bottom + 54
    gidx = {stage: i for i, (stage, *_rest) in enumerate(glayout)}
    parts = [f'<svg class="chart" id="ov-svg" viewBox="0 0 {VB_W} {vb_h:.0f}" role="img" '
             f'aria-label="workload별 fail 발생 시점">']
    for p in (0, 25, 50, 75, 100):
        x = x_of(p)
        parts.append(f'<line class="grid" x1="{x:.1f}" y1="{TOP}" x2="{x:.1f}" y2="{bottom:.1f}"/>')
        parts.append(f'<text class="tick" x="{x:.1f}" y="{TOP - 10}" text-anchor="middle">{p}%</text>')
        parts.append(f'<text class="tick" x="{x:.1f}" y="{bottom + 18:.1f}" text-anchor="middle">{p}%</text>')
    parts.append(f'<text class="axis-title" x="{(X0 + X1) / 2:.1f}" y="{bottom + 42:.1f}" text-anchor="middle">'
                 f'워크로드 수행시간 대비 Fail 발생 시점 (%)</text>')
    for gi, (stage, gt, gb, n) in enumerate(glayout):
        if gi:
            ys = gt - GROUP_GAP / 2
            parts.append(f'<line class="sep" x1="0" y1="{ys:.1f}" x2="{VB_W}" y2="{ys:.1f}"/>')
        parts.append(f'<line class="stbar" x1="{LBL_W}" y1="{gt + 4:.1f}" x2="{LBL_W}" y2="{gb - 4:.1f}"/>')
        mid = (gt + gb) / 2
        parts.append(f'<text class="cat" x="0" y="{mid - 1:.1f}">{esc(stage)}</text>')
        parts.append(f'<text class="sub" x="0" y="{mid + 14:.1f}" data-grpcount="{gi}">{n} fails</text>')
    points: list[dict] = []
    for ri, (stage, wl, rows, yt) in enumerate(layout):
        cy = yt + ROW_H / 2
        parts.append(f'<line class="track" x1="{X0}" y1="{cy:.1f}" x2="{X1}" y2="{cy:.1f}"/>')
        if stage == "iteration":
            for k in range(1, ITERATION_REPEAT):
                x = x_of(100.0 * k / ITERATION_REPEAT)
                parts.append(f'<line class="itick" x1="{x:.1f}" y1="{cy - 9:.1f}" x2="{x:.1f}" y2="{cy + 9:.1f}"/>')
        parts.append(f'<text class="wl" x="{X0 - 40}" y="{cy + 4:.1f}" text-anchor="end" '
                     f'data-rowlabel="{ri}">{esc(wl)}</text>')
        parts.append(f'<text class="sub" x="{X0 - 12}" y="{cy + 4:.1f}" text-anchor="end" '
                     f'data-rowcount="{ri}">{len(rows)}</text>')
        for k, r in enumerate(rows):
            cx = x_of(r["_pct"])
            py = cy + (((k * 7) % 11) - 5) / 5.0 * BAND
            unit = (r.get("test_unit_no") or "").strip()
            attrs = (f'data-k="{kind_of(r)}" data-b="{border_of(r)}" data-r="{ri}" data-g="{gidx[stage]}" '
                     f'data-slot="{esc(stage)}|{esc(unit)}" data-p="{r["_pct"]:.2f}" '
                     f'data-i="{len(points)}" data-cx="{cx:.1f}" data-cy="{py:.1f}"')
            points.append(tip_of(r))
            parts.append(marker(kind_of(r), cx, py, attrs=attrs))
    parts.append("</svg>")
    return "".join(parts), points


def build_options(rows: list[dict], select_last: bool) -> str:
    """<option>s for a Build From / To select, oldest build first (common.build_order)."""
    builds = sorted({(border_of(r), build_of(r)) for r in rows})
    pick = len(builds) - 1 if select_last else 0
    return "".join(f'<option value="{o}"{" selected" if i == pick else ""}>{esc(name)}</option>'
                   for i, (o, name) in enumerate(builds))


def render_filters(rows: list[dict]) -> str:
    cnt = Counter(kind_of(r) for r in rows)
    chips = "".join(
        f'<label class="tg"><input type="checkbox" data-k="{k}" checked>{swatch(k)}'
        f'<span>{esc(KIND_LABEL[k])}</span><span class="c">{cnt[k]}</span></label>'
        for k in KIND_ORDER if cnt.get(k))
    return (
        '<div class="ovf" role="group" aria-label="그래프 필터">'
        f'<div class="types" id="ov-types"><span class="flabel">Fail 종류</span>{chips}</div>'
        '<div class="ovrow">'
        f'<label for="ov-from">Build From<select id="ov-from">{build_options(rows, False)}</select></label>'
        f'<label for="ov-to">Build To<select id="ov-to">{build_options(rows, True)}</select></label>'
        '<button type="button" id="ov-all">종류 모두 선택</button>'
        '<button type="button" id="ov-none">종류 모두 해제</button>'
        f'<span class="count" id="ov-count" aria-live="polite">{len(rows)} / {len(rows)}건 표시</span>'
        '</div></div>'
    )


def slot_span_text(stage: str) -> str:
    """The stage's fixed span, as the table shows it."""
    d = STAGE_DURATION_S.get(stage)
    if not d:
        return "–"
    if stage == "iteration":
        return f"{d * ITERATION_REPEAT}s ({d}s x {ITERATION_REPEAT})"
    return f"{d}s"


def render_table(rows: list[dict]) -> str:
    """Every WORKLOADS slot in config order; a 0-fail slot stays as a dimmed row."""
    by_slot: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for r in rows:
        by_slot[((r.get("stage") or "").strip(), int(r["test_unit_no"]))].append(r)
    out = []
    for stage, wls in WORKLOADS.items():
        for i, (unit, wl) in enumerate(wls):
            rs = by_slot.get((stage, unit), [])
            key = f"{stage}|{unit}"
            stage_td = (f'<td class="stg" rowspan="{len(wls)}">{esc(stage)}</td>') if i == 0 else ""
            cls = " ".join(c for c in ("group-start" if i == 0 else "", "" if rs else "zero") if c)
            latest = f'{round(max(r["_pct"] for r in rs))}%' if rs else "–"
            out.append(
                f'<tr class="{cls}" data-slotrow="{esc(key)}">{stage_td}'
                f'<td class="b">{esc(wl)}</td><td class="unit">TU{unit}</td>'
                f'<td class="num" data-slotcount="{esc(key)}">{len(rs)}</td>'
                f'<td class="num">{esc(slot_span_text(stage))}</td>'
                f'<td class="num hi" data-slotlatest="{esc(key)}">{latest}</td></tr>')
    return ('<table class="slots"><thead><tr><th>stage</th><th>workload</th><th>test unit</th>'
            '<th class="num">fails</th><th class="num">span</th><th class="num">latest</th>'
            '</tr></thead><tbody>' + "".join(out) + "</tbody></table>")


def group_rows(rows: list[dict]) -> list[tuple[str, list[tuple[str, list[dict]]]]]:
    """[(stage, [(workload, rows), ...]), ...] — stages and workloads in WORKLOADS
    order (run order / test unit id), so the chart always reads like the config.
    Slots with no fail are left out — the chart has nothing to draw for them
    (render_table lists them)."""
    by_stage: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        by_stage[(r.get("stage") or "").strip()][r["_wl"]].append(r)
    groups = []
    for s in STAGE_ORDER:
        by_wl = by_stage.get(s)
        if not by_wl:
            continue
        names = sorted(by_wl, key=lambda w: SLOT_ORDER.get((s, int(by_wl[w][0]["test_unit_no"])), 0))
        groups.append((s, [(w, by_wl[w]) for w in names]))
    return groups


PAGE_CSS = """
  :root {
    --bg: #FFFFFF; --ink: #1B1F23; --ink-2: #24292F; --muted: #808A96; --line: #D9E4ED;
    --soft: #F6F8FA; --accent: #52F756; --mk: #1B1F23; --mk-other: #808A96;
    --font-text: "Pretendard", "Apple SD Gothic Neo", "Malgun Gothic", "Noto Sans KR", system-ui, sans-serif;
    --font-label: "Space Mono", ui-monospace, "SFMono-Regular", Menlo, monospace;
    color-scheme: light;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #1B1F23; --ink: #F6F8FA; --ink-2: #D9E4ED; --muted: #A3AEBA; --line: #3A424B;
      --soft: #24292F; --mk: #F6F8FA; --mk-other: #A3AEBA; color-scheme: dark;
    }
  }
  * { box-sizing: border-box; }
  body { margin: 0; padding: 28px 24px 56px; background: var(--bg); color: var(--ink);
    font-family: var(--font-text); font-size: 15px; line-height: 1.6; }
  .wrap { max-width: 1240px; margin: 0 auto; display: grid; gap: 16px; }
  .wrap > * { min-width: 0; }
  .back { justify-self: start; text-decoration: none; font-size: 13px; font-weight: 600; color: var(--ink-2);
    border: 1px solid var(--line); padding: 5px 12px; }
  .back:hover { border-color: var(--ink-2); }
  h1 { margin: 0; font-size: 1.5rem; line-height: 1.3; font-weight: 700; display: flex; align-items: center; gap: 10px; }
  h1::before { content: ""; flex: none; width: 8px; height: 20px; background: var(--accent); }
  .kpis { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 26px; color: var(--muted); font-size: 0.95rem; }
  .kpis b { font: 700 1.9rem/1.1 var(--font-label); color: var(--ink); margin: 0 4px; font-variant-numeric: tabular-nums; }
  .kpis .q { font-size: 0.8rem; }
  .ovf { display: grid; gap: 10px; padding: 12px 14px; border: 1px solid var(--line); background: var(--soft); }
  .types { display: flex; flex-wrap: wrap; gap: 6px 8px; align-items: center; }
  .flabel { font-size: 0.78rem; color: var(--muted); margin-right: 4px; }
  label.tg { display: inline-flex; align-items: center; gap: 6px; padding: 3px 9px; border: 1px solid var(--line);
    background: var(--bg); font-size: 0.84rem; color: var(--ink-2); cursor: pointer; user-select: none; }
  label.tg input { margin: 0; accent-color: var(--ink-2); }
  label.tg .c { font: 400 11px var(--font-label); color: var(--muted); }
  label.tg:has(input:not(:checked)) { opacity: 0.45; }
  label.tg:focus-within { outline: 2px solid var(--accent); outline-offset: 1px; }
  .ovrow { display: flex; flex-wrap: wrap; gap: 8px 14px; align-items: end; }
  .ovrow label { display: grid; gap: 3px; font-size: 0.78rem; color: var(--muted); }
  .ovrow select, .ovrow button { font: inherit; font-size: 0.86rem; color: var(--ink); background: var(--bg);
    border: 1px solid var(--line); padding: 5px 8px; }
  .ovrow button { color: var(--ink-2); cursor: pointer; }
  .ovrow button:hover { border-color: var(--ink-2); }
  .ovrow select:focus-visible, .ovrow button:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
  .count { font: 400 12px var(--font-label); color: var(--muted); }
  .legend { display: flex; flex-wrap: wrap; gap: 8px 20px; font-size: 0.85rem; color: var(--ink-2); }
  .legend span { display: inline-flex; align-items: center; gap: 7px; }
  .scroll { overflow-x: auto; }
  .chart { display: block; width: 100%; min-width: 720px; height: auto; font-family: var(--font-text); cursor: crosshair; }
  .chart .grid, .chart .track, .chart .sep { stroke: var(--line); stroke-width: 1; }
  .chart .stbar { stroke: var(--ink-2); stroke-width: 3; stroke-linecap: round; }
  .chart .tick, .chart .sub { font: 400 11px var(--font-label); fill: var(--muted); }
  .chart .axis-title { font-size: 12.5px; fill: var(--muted); }
  .chart .cat { font: 700 12px var(--font-label); fill: var(--ink); }
  .chart .wl { font: 400 11.5px var(--font-label); fill: var(--ink-2); }
  .itick { stroke: var(--muted); stroke-width: 1; stroke-dasharray: 2 3; fill: none; }
  .mk-fill { fill: var(--mk); stroke: var(--bg); stroke-width: 0.8; }
  .mk-hollow { fill: var(--bg); stroke: var(--mk); stroke-width: 1.6; }
  .mk-other { fill: var(--mk-other); stroke: var(--bg); stroke-width: 0.8; }
  .chart .off { display: none; }
  .chart .dim { opacity: 0.35; }
  .chart .hot { stroke: var(--accent); stroke-width: 2.6; }
  .tip { position: fixed; z-index: 20; pointer-events: none; max-width: min(340px, calc(100vw - 24px));
    background: var(--bg); color: var(--ink); border: 1px solid var(--line); border-left: 4px solid var(--accent);
    box-shadow: 0 6px 18px rgba(27, 31, 35, 0.16); padding: 9px 12px; font-size: 0.82rem; line-height: 1.5;
    display: grid; gap: 2px; }
  .tip[hidden] { display: none; }
  .tip .cause { font-size: 0.95rem; font-weight: 700; }
  .tip .k { color: var(--muted); margin-right: 6px; }
  .tip .m { font-family: var(--font-label); font-size: 0.78rem; }
  .tip .more { color: var(--muted); font-size: 0.74rem; margin-top: 2px; }
  table.slots { border-collapse: collapse; width: 100%; min-width: 640px; font-size: 0.86rem;
    font-variant-numeric: tabular-nums; }
  table.slots thead th { background: var(--ink-2); color: var(--bg); font-weight: 700; text-align: left;
    padding: 8px 10px; white-space: nowrap; }
  table.slots td { padding: 7px 10px; border-bottom: 1px solid var(--line); }
  table.slots th.num, table.slots td.num { text-align: right; white-space: nowrap; }
  table.slots td.stg { font: 700 0.84rem var(--font-label); background: var(--soft); vertical-align: middle; white-space: nowrap; }
  table.slots td.b { font-family: var(--font-label); font-size: 0.84rem; }
  table.slots td.unit { color: var(--muted); font-size: 0.8rem; }
  table.slots td.hi { font-weight: 700; }
  table.slots tr.group-start > td { border-top: 2px solid var(--muted); }
  table.slots tr.zero > td:not(.stg) { opacity: 0.45; }
"""

PAGE_JS = """
(function () {
  var dataEl = document.getElementById("pt-data"), tip = document.getElementById("tip");
  var svg = document.getElementById("ov-svg");
  if (!svg) return;
  var PTS = [];
  try { PTS = JSON.parse(dataEl.textContent); } catch (err) { PTS = []; }
  var pts = Array.prototype.slice.call(svg.querySelectorAll("[data-k]"));
  var boxes = Array.prototype.slice.call(document.querySelectorAll("#ov-types input[type=checkbox]"));
  var from = document.getElementById("ov-from"), to = document.getElementById("ov-to");
  var out = document.getElementById("ov-count");
  var rowCounts = Array.prototype.slice.call(svg.querySelectorAll("[data-rowcount]"));
  var rowLabels = Array.prototype.slice.call(svg.querySelectorAll("[data-rowlabel]"));
  var grpCounts = Array.prototype.slice.call(svg.querySelectorAll("[data-grpcount]"));
  var slotCounts = Array.prototype.slice.call(document.querySelectorAll("[data-slotcount]"));
  var slotLatest = Array.prototype.slice.call(document.querySelectorAll("[data-slotlatest]"));
  var slotRows = Array.prototype.slice.call(document.querySelectorAll("[data-slotrow]"));
  function apply() {
    var on = {}, lo = parseInt(from.value, 10), hi = parseInt(to.value, 10);
    if (lo > hi) { var t = lo; lo = hi; hi = t; }
    var rowN = {}, grpN = {}, typeN = {}, slotN = {}, slotMax = {}, shown = 0;
    boxes.forEach(function (b) { on[b.getAttribute("data-k")] = b.checked; });
    pts.forEach(function (p) {
      var k = p.getAttribute("data-k"), b = parseInt(p.getAttribute("data-b"), 10);
      var bOk = b >= lo && b <= hi, ok = bOk && on[k];
      if (bOk) typeN[k] = (typeN[k] || 0) + 1;
      p.classList.toggle("off", !ok);
      if (!ok) return;
      shown++;
      var r = p.getAttribute("data-r"), g = p.getAttribute("data-g"), s = p.getAttribute("data-slot");
      var pct = parseFloat(p.getAttribute("data-p"));
      rowN[r] = (rowN[r] || 0) + 1;
      grpN[g] = (grpN[g] || 0) + 1;
      slotN[s] = (slotN[s] || 0) + 1;
      slotMax[s] = Math.max(slotMax[s] || 0, pct);
    });
    rowCounts.forEach(function (t) { t.textContent = rowN[t.getAttribute("data-rowcount")] || 0; });
    rowLabels.forEach(function (t) { t.classList.toggle("dim", !rowN[t.getAttribute("data-rowlabel")]); });
    grpCounts.forEach(function (t) { t.textContent = (grpN[t.getAttribute("data-grpcount")] || 0) + " fails"; });
    slotCounts.forEach(function (td) { td.textContent = slotN[td.getAttribute("data-slotcount")] || 0; });
    slotLatest.forEach(function (td) {
      var s = td.getAttribute("data-slotlatest");
      td.textContent = slotN[s] ? Math.round(slotMax[s]) + "%" : "\\u2013";
    });
    slotRows.forEach(function (tr) { tr.classList.toggle("zero", !slotN[tr.getAttribute("data-slotrow")]); });
    boxes.forEach(function (b) {
      var c = b.parentNode.querySelector(".c");
      if (c) c.textContent = typeN[b.getAttribute("data-k")] || 0;
    });
    out.textContent = shown + " / " + pts.length + "\\uac74 \\ud45c\\uc2dc";
    hide();
  }
  var hot = null;
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }
  function nearest(evt) {
    var m = svg.getScreenCTM();
    if (!m) return null;
    var pt = svg.createSVGPoint();
    pt.x = evt.clientX; pt.y = evt.clientY;
    var p = pt.matrixTransform(m.inverse()), lim = 14 / (m.a || 1), best = null, bd = Infinity, near = 0;
    pts.forEach(function (el) {
      if (el.classList.contains("off")) return;
      var dx = parseFloat(el.getAttribute("data-cx")) - p.x, dy = parseFloat(el.getAttribute("data-cy")) - p.y;
      var d = Math.sqrt(dx * dx + dy * dy);
      if (d <= lim) { near++; if (d < bd) { bd = d; best = el; } }
    });
    return best ? { el: best, near: near } : null;
  }
  function hide() {
    if (tip) tip.hidden = true;
    if (hot) { hot.classList.remove("hot"); hot = null; }
  }
  function show(hit, evt) {
    var d = PTS[parseInt(hit.el.getAttribute("data-i"), 10)];
    if (!d || !tip) { hide(); return; }
    tip.innerHTML =
      '<span class="cause">' + esc(d.c) + "</span>" +
      '<span><span class="k">reason</span><span class="m">' + esc(d.rs) + "</span></span>" +
      '<span><span class="k">bin</span><span class="m">' + esc(d.bin) + " \\u2192 \\ucd5c\\uc885 " + esc(d.rb) + "</span></span>" +
      '<span><span class="k">\\uc704\\uce58</span>' + esc(d.w) + (d.f ? ' <span class="m">[' + esc(d.f) + ".bin]</span>" : "") + "</span>" +
      '<span><span class="k">\\ubc1c\\uc0dd</span>' + esc(d.t) + "</span>" +
      '<span><span class="k">\\uce74\\ub4dc</span><span class="m">' + esc(d.s) + "</span> \\u00b7 " + esc(d.b) + " \\u00b7 " + esc(d.d) + "</span>" +
      (hit.near > 1 ? '<span class="more">\\uc774 \\uadfc\\ucc98\\uc5d0 ' + (hit.near - 1) + "\\uac74 \\ub354 \\uc788\\uc74c</span>" : "");
    tip.hidden = false;
    var pad = 14, w = tip.offsetWidth, h = tip.offsetHeight, vw = window.innerWidth, vh = window.innerHeight;
    var x = evt.clientX + pad, y = evt.clientY + pad;
    if (x + w > vw - 8) x = evt.clientX - w - pad;
    if (y + h > vh - 8) y = evt.clientY - h - pad;
    tip.style.left = Math.max(8, Math.min(x, vw - w - 8)) + "px";
    tip.style.top = Math.max(8, y) + "px";
    if (hot !== hit.el) {
      if (hot) hot.classList.remove("hot");
      hot = hit.el; hot.classList.add("hot");
    }
  }
  svg.addEventListener("pointermove", function (e) {
    if (e.pointerType !== "mouse") return;
    var h = nearest(e);
    if (h) show(h, e); else hide();
  });
  svg.addEventListener("pointerleave", function (e) { if (e.pointerType === "mouse") hide(); });
  svg.addEventListener("pointerdown", function (e) {
    var h = nearest(e);
    if (h) show(h, e); else hide();
  });
  document.addEventListener("pointerdown", function (e) {
    if (!(e.target.closest && e.target.closest("#ov-svg"))) hide();
  });
  window.addEventListener("scroll", hide, { passive: true });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") hide(); });
  boxes.forEach(function (b) { b.addEventListener("change", apply); });
  from.addEventListener("change", apply);
  to.addEventListener("change", apply);
  document.getElementById("ov-all").addEventListener("click", function () { boxes.forEach(function (b) { b.checked = true; }); apply(); });
  document.getElementById("ov-none").addEventListener("click", function () { boxes.forEach(function (b) { b.checked = false; }); apply(); });
  apply();
})();
"""


def render_html(site: str, rows: list[dict]) -> str:
    groups = group_rows(rows)
    svg, points = render_svg(groups) if groups else ("", [])
    src = Counter(r["_src"] for r in rows)
    n_unique = len({name for wls in WORKLOADS.values() for _, name in wls})
    n_failed = len({r["_wl"] for r in rows})
    kpis = (
        '<div class="kpis">'
        f'<span>workload 수행 중 발생한 <b>{len(rows)}</b>개 fail '
        f'<span class="q">1st {src.get("1st", 0)} · retest {src.get("retest", 0)}</span></span>'
        f'<span><b>{n_unique}</b> workloads <span class="q">fail 발생 {n_failed}종</span></span>'
        '</div>'
    )
    legend = ('<div class="legend"><span><svg viewBox="0 0 22 14" width="22" height="14" aria-hidden="true">'
              '<line class="itick" x1="11" y1="1" x2="11" y2="13"/></svg>iteration 경계</span></div>')
    chart = (f'<div class="scroll">{svg}</div>' if groups
             else "<p>표시할 워크로드 fail 데이터가 없습니다.</p>")
    pt_json = json.dumps(points, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    return (
        '<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f'<title>{esc(site)} · fail timing</title>\n'
        '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Space+Mono:wght@400;700&display=swap">\n'
        f"<style>{PAGE_CSS}</style></head><body>\n<div class=\"wrap\">\n"
        '<a class="back" href="result.html">&larr; SRT Result</a>\n'
        f'<h1>{esc(site)} — fail timing</h1>\n'
        f"{kpis}\n{render_filters(rows) if rows else ''}\n{legend}\n{chart}\n"
        f'<div class="scroll">{render_table(rows)}</div>\n'
        "</div>\n"
        '<div class="tip" id="tip" role="tooltip" hidden></div>\n'
        f'<script type="application/json" id="pt-data">{pt_json}</script>\n'
        f"<script>{PAGE_JS}</script>\n</body></html>\n"
    )


def main(site: str = common.DEFAULT_SITE) -> int:
    _, data_dir = common.site_paths(site)
    fail_csv = data_dir / "fail.csv"
    if not fail_csv.is_file():
        print(f"fail.csv not found for site '{site}': {fail_csv}")
        return 1
    loaded = load(fail_csv)
    rows = [r for r in loaded if r["_src"] not in DROP_SOURCES]
    if len(rows) != len(loaded):
        print(f"  dropped {len(loaded) - len(rows)} fail(s) from {', '.join(sorted(DROP_SOURCES))} runs")
    out_path = data_dir / "viewer" / "fail_timing.html"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_html(site, rows), encoding="utf-8")
    n_wl = len({r["_wl"] for r in rows})
    print(f"Wrote fail_timing [{len(rows)} workload fails, {n_wl} workloads] to {out_path}")
    return 0


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Render a site's workload fail-timing chart.")
    p.add_argument("--site", choices=sorted(common.SITES), default=common.DEFAULT_SITE)
    raise SystemExit(main(p.parse_args().site))
