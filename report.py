#!/usr/bin/env python3
"""
TwiceDead Report Generator — Offline Kernel Crash-Consistency Incident Report.
Reads a single-engine or multi-engine TwiceDead DAG JSON and emits a standalone HTML report.
"""
import argparse
import html
import json
from pathlib import Path


def normalize_runs(dag: dict) -> list[dict]:
    if isinstance(dag.get("engine_runs"), list) and dag["engine_runs"]:
        return dag["engine_runs"]
    return [
        {
            "target_engine": "sqlite",
            "sync_mode": "NORMAL",
            "gen0_wal_bytes_live": dag.get("gen0_wal_bytes_live", 0),
            "gen0_modified_sectors": dag.get("gen0_modified_sectors", 0),
            "total_real_kernel_clones": dag.get("total_real_kernel_clones", 0),
            "avg_point_clone_ms": dag.get("avg_point_clone_ms", 0.0),
            "gen1_avg_plug_ms": dag.get("gen1_avg_plug_ms", 0.0),
            "gen2_avg_plug_ms": dag.get("gen2_avg_plug_ms", 0.0),
            "gen1_wall_sec": dag.get("gen1_wall_sec", 0.0),
            "gen2_wall_sec": dag.get("gen2_wall_sec", 0.0),
            "engine_wall_sec": dag.get("total_wall_sec", 0.0),
            "gen1_results": dag.get("gen1_results", []),
            "gen2_results": dag.get("gen2_results", []),
            "ddmin_report": dag.get("ddmin_report"),
        }
    ]


def summarize_engine(run: dict) -> dict:
    g1 = run.get("gen1_results", [])
    g2 = run.get("gen2_results", [])
    dd = run.get("ddmin_report")
    amber_parents = [r for r in g1 if r.get("status") == "AMBER"]
    red_g2 = [r for r in g2 if r.get("status") == "RED"]
    corrupt_g2 = [
        r for r in red_g2
        if r.get("failure_class") in ("ENGINE_CORRUPT", "EXT4_CORRUPT")
        or (r.get("engine_integrity") or r.get("sqlite_integrity") or "ok") != "ok"
    ]
    # Align witness 1-to-1 with ddmin target when ddmin ran
    dd_target = None
    if dd and dd.get("target_gen2_idx") is not None:
        dd_target = next((r for r in g2 if r.get("worker_idx") == dd["target_gen2_idx"]), None)
    witness_g2 = dd_target or (corrupt_g2[0] if corrupt_g2 else (red_g2[0] if red_g2 else (g2[0] if g2 else None)))
    matched_parent = None
    if witness_g2 and witness_g2.get("parent_gen1_idx") is not None:
        matched_parent = next((r for r in g1 if r.get("worker_idx") == witness_g2["parent_gen1_idx"]), None)
    parent_g1 = matched_parent or (amber_parents[0] if amber_parents else (g1[0] if g1 else None))

    if not g2:
        verdict = "GEN-2 NOT RUN (0 PARENT)"
        verdict_cls = "amber"
    elif red_g2:
        verdict = f"RECOVERY-TEAR FAILURE ({len(red_g2)}/{len(g2)})"
        verdict_cls = "red"
    else:
        verdict = f"IDEMPOTENT ({len(g2)}/{len(g2)})"
        verdict_cls = "green"

    if witness_g2:
        fcls = witness_g2.get("failure_class") or (witness_g2.get("engine_integrity") or witness_g2.get("sqlite_integrity") or "unknown")
        witness_label = (
            f"#{witness_g2['worker_idx']:02d} {fcls} "
            f"{witness_g2.get('observed_rows', 0)}/{witness_g2.get('expected_rows', 0)}"
        )
    else:
        witness_label = "N/A (0 Gen-2 clones)"

    if dd and dd.get("minimal_sectors"):
        secs = dd["minimal_sectors"]
        offs = dd.get("minimal_byte_offsets") or [s * 512 for s in secs]
        sector_label = f"[{', '.join(str(s) for s in secs)}] @ 0x{offs[0]:X}"
    else:
        sector_label = "UNAVAILABLE"

    return {
        "engine": run.get("target_engine", "sqlite"),
        "sync_mode": run.get("sync_mode", "NORMAL"),
        "verdict": verdict,
        "verdict_cls": verdict_cls,
        "witness_label": witness_label,
        "sector_label": sector_label,
        "amber_count": len(amber_parents),
        "red_g2_count": len(red_g2),
        "parent_g1": parent_g1,
        "witness_g2": witness_g2,
        "dd": dd,
        "run": run,
    }


def render_html(dag: dict) -> str:
    runs = normalize_runs(dag)
    summaries = [summarize_engine(r) for r in runs]
    payload_json = json.dumps(
        {
            "run_id": dag.get("run_id", 0),
            "virtax_version": dag.get("virtax_version", "unknown"),
            "guest_kernel": dag.get("guest_kernel", "unknown"),
            "p0_capture_ms": dag.get("p0_capture_ms", 0.0),
            "avg_point_clone_ms": dag.get("avg_point_clone_ms", 0.0),
            "total_real_kernel_clones": dag.get("total_real_kernel_clones", 0),
            "total_wall_sec": dag.get("total_wall_sec", 0.0),
            "summaries": summaries,
        },
        ensure_ascii=False,
    ).replace("</", "<\\/")

    rows_html = []
    for idx, s in enumerate(summaries):
        active_attr = 'aria-pressed="true" data-active="true"' if idx == 0 else 'aria-pressed="false" data-active="false"'
        badge_txt = "ACTIVE" if idx == 0 else "VIEW"
        rows_html.append(
            f"""
            <button type="button" class="engine-row" data-idx="{idx}" {active_attr}>
              <span class="cell cell-engine">
                <strong>{html.escape(s['engine'])}</strong>
                <span class="sub">sync={html.escape(s['sync_mode'])}</span>
              </span>
              <span class="cell cell-verdict">
                <span class="tag tag-{s['verdict_cls']}">{html.escape(s['verdict'])}</span>
              </span>
              <span class="cell cell-witness mono">{html.escape(s['witness_label'])}</span>
              <span class="cell cell-sector mono">{html.escape(s['sector_label'])}</span>
              <span class="cell cell-state"><span class="active-pill">{badge_txt}</span></span>
            </button>"""
        )

    ddmin_probes = dag.get("total_ddmin_probes", 0)
    probe_note = f" + {ddmin_probes} ddmin probes" if ddmin_probes else ""
    title_meta = (
        f"Run {dag.get('run_id', '')} · {dag.get('guest_kernel', 'Linux')} · "
        f"{dag.get('total_real_kernel_clones', 0)} DAG clones{probe_note} · "
        f"P0 {dag.get('p0_capture_ms', 0)} ms · avg clone {dag.get('avg_point_clone_ms', 0)} ms"
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TwiceDead — Kernel Crash-During-Recovery Report (Run {html.escape(str(dag.get('run_id', '')))})</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Hanken+Grotesk:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&family=Source+Serif+4:opsz,wght@8..60,600;8..60,700&display=swap" rel="stylesheet">
<style>
  :root {{
    --bg: #F8F9FA;
    --surface: #FFFFFF;
    --ink: #111827;
    --muted: #374151;
    --border: #D1D5DB;
    --border-strong: #111827;
    --red-fg: #991B1B;
    --red-bg: #FEF2F2;
    --amber-fg: #92400E;
    --amber-bg: #FFFBEB;
    --green-fg: #166534;
    --green-bg: #F0FDF4;
    --font-heading: 'Source Serif 4', Georgia, serif;
    --font-body: 'Hanken Grotesk', system-ui, -apple-system, sans-serif;
    --font-mono: 'JetBrains Mono', ui-monospace, SFMono-Regular, monospace;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--ink);
    font-family: var(--font-body);
    font-size: 15px;
    line-height: 1.5;
    font-variant-numeric: tabular-nums;
  }}
  .wrap {{
    max-width: 1040px;
    margin: 0 auto;
    padding: 24px 16px 48px;
  }}
  header {{
    border-bottom: 2px solid var(--border-strong);
    padding-bottom: 14px;
    margin-bottom: 20px;
  }}
  .eyebrow {{
    font-family: var(--font-mono);
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--muted);
    margin: 0 0 6px;
  }}
  h1 {{
    font-family: var(--font-heading);
    font-size: clamp(1.65rem, 2.6vw, 2.15rem);
    letter-spacing: -0.02em;
    line-height: 1.15;
    margin: 0 0 8px;
    text-wrap: balance;
  }}
  .meta {{
    font-family: var(--font-mono);
    font-size: 13px;
    color: var(--muted);
    margin: 0;
  }}
  h2 {{
    font-family: var(--font-heading);
    font-size: 1.15rem;
    letter-spacing: -0.015em;
    margin: 0 0 10px;
    text-wrap: balance;
  }}
  .section-label {{
    font-family: var(--font-mono);
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    color: var(--muted);
    margin: 0 0 8px;
  }}
  .mono {{
    font-family: var(--font-mono);
    font-variant-numeric: tabular-nums;
  }}
  /* Permanent multi-engine comparison table */
  .compare-panel {{
    background: var(--surface);
    border: 1px solid var(--border);
    margin-bottom: 20px;
  }}
  .compare-head {{
    display: grid;
    grid-template-columns: 1.1fr 1.45fr 1.35fr 1.25fr 0.65fr;
    gap: 10px;
    padding: 9px 14px;
    border-bottom: 1px solid var(--border-strong);
    font-family: var(--font-mono);
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--muted);
    background: #F3F4F6;
  }}
  .engine-row {{
    width: 100%;
    text-align: left;
    background: var(--surface);
    color: var(--ink);
    border: 0;
    border-bottom: 1px solid var(--border);
    padding: 12px 14px;
    display: grid;
    grid-template-columns: 1.1fr 1.45fr 1.35fr 1.25fr 0.65fr;
    gap: 10px;
    align-items: center;
    cursor: pointer;
    font: inherit;
  }}
  .engine-row:last-child {{ border-bottom: 0; }}
  .engine-row:hover {{ background: #F3F4F6; }}
  .engine-row[data-active="true"] {{
    background: #EEF2F6;
    box-shadow: inset 4px 0 0 var(--border-strong);
  }}
  .engine-row:focus,
  .engine-row:focus-visible,
  .filter-btn:focus,
  .filter-btn:focus-visible,
  summary:focus,
  summary:focus-visible {{
    outline: 2px solid var(--border-strong);
    outline-offset: 2px;
  }}
  .cell-engine strong {{ display: block; font-size: 15px; }}
  .cell-engine .sub {{ font-family: var(--font-mono); font-size: 12px; color: var(--muted); }}
  .tag {{
    display: inline-block;
    font-family: var(--font-mono);
    font-size: 12px;
    font-weight: 600;
    padding: 2px 7px;
    border: 1px solid currentColor;
  }}
  .tag-red {{ color: var(--red-fg); background: var(--red-bg); }}
  .tag-amber {{ color: var(--amber-fg); background: var(--amber-bg); }}
  .tag-green {{ color: var(--green-fg); background: var(--green-bg); }}
  .active-pill {{
    font-family: var(--font-mono);
    font-size: 11px;
    font-weight: 600;
    padding: 2px 6px;
    border: 1px solid var(--border-strong);
  }}
  .engine-row[data-active="true"] .active-pill {{
    background: var(--border-strong);
    color: #FFFFFF;
  }}
  /* 5-line Active Causal Proof Block */
  .proof-box {{
    background: var(--surface);
    border: 1px solid var(--border-strong);
    padding: 18px 18px 14px;
    margin-bottom: 18px;
  }}
  .proof-head {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: baseline;
    gap: 8px;
    border-bottom: 1px solid var(--border);
    padding-bottom: 10px;
    margin-bottom: 12px;
  }}
  .rule-note {{
    font-family: var(--font-mono);
    font-size: 12px;
    color: var(--muted);
  }}
  .chain {{
    list-style: none;
    margin: 0;
    padding: 0;
  }}
  .chain li {{
    display: grid;
    grid-template-columns: 165px 1fr;
    gap: 12px;
    padding: 9px 0;
    border-bottom: 1px solid var(--border);
    align-items: baseline;
  }}
  .chain li:last-child {{ border-bottom: 0; }}
  .chain .step-k {{
    font-family: var(--font-mono);
    font-size: 12px;
    font-weight: 600;
    color: var(--muted);
    text-transform: uppercase;
  }}
  .chain .step-v {{
    font-size: 14.5px;
    overflow-wrap: anywhere;
  }}
  /* Native expandable audit drawers */
  details {{
    background: var(--surface);
    border: 1px solid var(--border);
    margin-bottom: 12px;
  }}
  summary {{
    padding: 12px 14px;
    cursor: pointer;
    font-weight: 600;
    font-family: var(--font-mono);
    font-size: 13px;
    background: #F3F4F6;
  }}
  .drawer-body {{
    padding: 14px;
    border-top: 1px solid var(--border);
  }}
  .filter-bar {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin-bottom: 12px;
  }}
  .filter-btn {{
    font-family: var(--font-mono);
    font-size: 12px;
    padding: 5px 10px;
    background: var(--surface);
    color: var(--ink);
    border: 1px solid var(--border-strong);
    cursor: pointer;
  }}
  .filter-btn[aria-pressed="true"] {{
    background: var(--border-strong);
    color: #FFFFFF;
  }}
  .table-scroll {{ width: 100%; max-width: 100%; }}
  table.audit {{
    width: 100%;
    table-layout: fixed;
    border-collapse: collapse;
    font-family: var(--font-mono);
    font-size: 12px;
  }}
  table.audit th, table.audit td {{
    text-align: left;
    padding: 6px 5px;
    border-bottom: 1px solid var(--border);
    overflow-wrap: anywhere;
    white-space: normal;
  }}
  table.audit th {{
    background: #F3F4F6;
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.05em;
  }}
  .ddmin-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
    gap: 10px;
    font-family: var(--font-mono);
    font-size: 13px;
  }}
  .ddmin-cell {{
    border: 1px solid var(--border);
    padding: 8px 10px;
    background: var(--bg);
  }}
  .ddmin-cell span {{
    display: block;
    font-size: 11px;
    color: var(--muted);
    text-transform: uppercase;
    margin-bottom: 3px;
  }}
  @media (max-width: 640px) {{
    .compare-head {{ display: none; }}
    .engine-row {{
      grid-template-columns: 1fr auto;
      gap: 6px 10px;
    }}
    .cell-engine {{ grid-column: 1; }}
    .cell-state {{ grid-column: 2; justify-self: end; }}
    .cell-verdict {{ grid-column: 1 / -1; }}
    .cell-witness, .cell-sector {{ grid-column: 1 / -1; font-size: 13px; }}
    .chain li {{
      grid-template-columns: 1fr;
      gap: 3px;
    }}
  }}
</style>
</head>
<body>
<main class="wrap">
  <header>
    <p class="eyebrow">TwiceDead · Virtax Recursive Crash-During-Recovery Incident Report</p>
    <h1>Double-Power-Cut Causal Proof</h1>
    <p class="meta">{html.escape(title_meta)}</p>
  </header>

  <section aria-label="Engine comparison">
    <p class="section-label">1 · Multi-engine verdict (select a row to switch active proof)</p>
    <div class="compare-panel">
      <div class="compare-head" aria-hidden="true">
        <span>Engine</span>
        <span>Gen-2 Verdict</span>
        <span>Witness Clone</span>
        <span>Minimal 512B Sector</span>
        <span>View</span>
      </div>
      {''.join(rows_html)}
    </div>
  </section>

  <section class="proof-box" aria-live="polite" id="active-proof">
    <div class="proof-head">
      <h2 id="proof-title">Active Proof</h2>
      <span class="rule-note">Fault model: post-journal unordered 512 B sector replay · Gen-1 loss = expected · Gen-2 = recovery-tear failure</span>
    </div>
    <ol class="chain" id="proof-chain"></ol>
  </section>

  <details id="drawer-ddmin">
    <summary id="summary-ddmin">Inspect ddmin sector bisection trace</summary>
    <div class="drawer-body" id="ddmin-body"></div>
  </details>

  <details id="drawer-clones">
    <summary id="summary-clones">Inspect all clones (Gen-1 &amp; Gen-2)</summary>
    <div class="drawer-body">
      <div class="filter-bar" id="filter-bar" role="group" aria-label="Filter clones by status"></div>
      <div class="table-scroll">
        <table class="audit">
          <thead>
            <tr>
              <th>Gen</th>
              <th>Clone</th>
              <th>Status</th>
              <th>Mode</th>
              <th>Frac</th>
              <th>Rows</th>
              <th>Integrity</th>
              <th>Rec. Writes</th>
              <th>Clone ms</th>
              <th>Plug ms</th>
            </tr>
          </thead>
          <tbody id="clones-tbody"></tbody>
        </table>
      </div>
    </div>
  </details>
</main>

<script id="twicedead-data" type="application/json">{payload_json}</script>
<script>
(() => {{
  const data = JSON.parse(document.getElementById('twicedead-data').textContent);
  let activeIdx = 0;
  let activeFilter = 'ALL';

  function esc(v) {{
    return String(v ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
  }}

  function renderActive() {{
    const s = data.summaries[activeIdx];
    const run = s.run;
    const g1 = run.gen1_results || [];
    const g2 = run.gen2_results || [];
    const dd = s.dd;

    document.getElementById('proof-title').textContent =
      `Active Proof — ${{s.engine}} (sync=${{s.sync_mode}})`;

    const p1 = s.parent_g1;
    const w2 = s.witness_g2;
    const l1 = `${{data.guest_kernel}} · ${{data.virtax_version.split(',')[0]}} · Point P0 ${{data.p0_capture_ms}} ms · avg clone ${{run.avg_point_clone_ms}} ms`;
    const l2 = `${{run.gen0_wal_bytes_live}} B live dirty state -> ${{run.gen0_modified_sectors}} modified 512 B sectors after hard vx machine stop`;
    const l3 = p1 && p1.status === 'AMBER'
      ? `Gen-1 #${{esc(String(p1.worker_idx).padStart(2,'0'))}} (${{esc(g1.length)}} clones, ${{esc(g1.length - 1)}} hidden) = ${{esc(p1.observed_rows)}}/${{esc(p1.expected_rows)}} rows, ${{esc(p1.recovery_wrote_sectors)}} recovery writes, fsck=${{esc(p1.fsck_rc ?? 0)}} <span class="tag tag-amber">EXPECTED / NON-BUG</span>`
      : `0/${{esc(g1.length)}} Gen-1 clones survived with clean fsck and recovery writes <span class="tag tag-amber">0 ELIGIBLE PARENT</span>`;

    let l4;
    if (!g2.length) {{
      l4 = `Gen-2 NOT EXECUTED (0 eligible Gen-1 parent) <span class="tag tag-amber">NO GEN-2 PROOF</span>`;
    }} else if (w2 && w2.status === 'RED') {{
      const integ = w2.engine_integrity || w2.sqlite_integrity || 'ok';
      const fcls = w2.failure_class || integ;
      l4 = `Gen-2 #${{esc(String(w2.worker_idx).padStart(2,'0'))}} (<- Gen-1 #${{esc(String(w2.parent_gen1_idx).padStart(2,'0'))}}, ${{esc(s.red_g2_count)}}/${{esc(g2.length)}} RED) = ${{esc(w2.observed_rows)}}/${{esc(w2.expected_rows)}} rows, <strong class="mono">${{esc(fcls)}}</strong> (integrity=${{esc(integ)}}, fsck=${{esc(w2.fsck_rc ?? -1)}}), idempotent=False <span class="tag tag-red">RECOVERY-TEAR FAILURE</span>`;
    }} else {{
      l4 = `All ${{esc(g2.length)}} Gen-2 clones passed idempotence check <span class="tag tag-green">CONFORMANT</span>`;
    }}

    let l5;
    if (dd && dd.minimal_sectors && dd.minimal_sectors.length) {{
      const offs = (dd.minimal_byte_offsets || dd.minimal_sectors.map(x => Number(x) * 512)).map(o => `0x${{Number(o).toString(16).toUpperCase()}} (${{Number(o)}} B)`).join(', ');
      const provenTxt = dd.minimality_proven === false ? 'truncated' : 'proven';
      const attrMap = dd.sector_attribution || {{}};
      const attrStr = dd.minimal_sectors.map(sec => attrMap[String(sec)]).filter(Boolean).join(' ; ');
      const attrHtml = attrStr ? ` · <span class="mono">${{esc(attrStr)}}</span>` : '';
      const minCls = dd.minimal_failure_class
        ? `, ${{esc(dd.minimal_failure_class)}} integrity=${{esc(dd.minimal_integrity ?? 'ok')}} rows=${{esc(dd.minimal_observed_rows ?? 0)}} fsck=${{esc(dd.minimal_fsck_rc ?? -1)}}`
        : '';
      l5 = `Shrunk Gen-2 #${{esc(String(dd.target_gen2_idx).padStart(2,'0'))}} from <strong>${{esc(dd.initial_sector_count)}} -> ${{esc(dd.minimal_sector_count)}}</strong> atomic 512 B sector(s): <strong class="mono">[${{esc(dd.minimal_sectors.join(', '))}}]</strong> @ <span class="mono">${{esc(offs)}}</span> in ${{esc(dd.ddmin_probes)}} probes (${{esc(provenTxt)}}${{minCls}}, ${{esc(dd.ddmin_wall_sec)}} s)${{attrHtml}}`;
    }} else {{
      l5 = `ddmin NOT EXECUTED or no minimal failing subset isolated`;
    }}

    document.getElementById('proof-chain').innerHTML = `
      <li><span class="step-k">L1 · Environment</span><span class="step-v mono">${{esc(l1)}}</span></li>
      <li><span class="step-k">L2 · Gen-0 Cut</span><span class="step-v">${{esc(l2)}}</span></li>
      <li><span class="step-k">L3 · Gen-1 Parent</span><span class="step-v">${{l3}}</span></li>
      <li><span class="step-k">L4 · Gen-2 Crash</span><span class="step-v">${{l4}}</span></li>
      <li><span class="step-k">L5 · ddmin Sector</span><span class="step-v">${{l5}}</span></li>
    `;

    // Drawer 1: ddmin
    document.getElementById('summary-ddmin').textContent =
      `Inspect ddmin trace — ${{s.engine}} (${{s.sector_label}})`;
    if (dd) {{
      const offs = (dd.minimal_byte_offsets || []).map(o => `0x${{Number(o).toString(16).toUpperCase()}} (${{Number(o)}} B)`).join(', ');
      const attrMap = dd.sector_attribution || {{}};
      const attrTxt = (dd.minimal_sectors || []).map(sec => attrMap[String(sec)]).filter(Boolean).join(' ; ') || 'N/A';
      document.getElementById('ddmin-body').innerHTML = `
        <div class="ddmin-grid">
          <div class="ddmin-cell"><span>Target Clone</span>Gen-2 #${{esc(String(dd.target_gen2_idx).padStart(2,'0'))}} (<- G1 #${{esc(String(dd.parent_gen1_idx).padStart(2,'0'))}})</div>
          <div class="ddmin-cell"><span>Minimal Failure</span>${{esc(dd.minimal_failure_class || dd.target_failure_class || 'N/A')}} · integrity=${{esc(dd.minimal_integrity ?? dd.target_integrity ?? 'ok')}} · rows=${{esc(dd.minimal_observed_rows ?? 0)}} · fsck=${{esc(dd.minimal_fsck_rc ?? dd.target_fsck_rc ?? -1)}}</div>
          <div class="ddmin-cell"><span>Reduction</span>${{esc(dd.initial_sector_count)}} -> ${{esc(dd.minimal_sector_count)}} sector(s)</div>
          <div class="ddmin-cell"><span>Minimal Sector(s)</span>[${{esc((dd.minimal_sectors || []).join(', '))}}]</div>
          <div class="ddmin-cell"><span>Byte Offset(s)</span>${{esc(offs)}}</div>
          <div class="ddmin-cell"><span>On-Disk Attribution</span>${{esc(attrTxt)}}</div>
          <div class="ddmin-cell"><span>Probes / Proven</span>${{esc(dd.ddmin_probes)}} probes · proven=${{esc(dd.minimality_proven !== false)}} · ${{esc(dd.ddmin_wall_sec)}} s</div>
        </div>`;
    }} else {{
      document.getElementById('ddmin-body').innerHTML = `<p class="mono">No ddmin bisection recorded for ${{esc(s.engine)}}.</p>`;
    }}

    // Drawer 2: all clones
    document.getElementById('summary-clones').textContent =
      `Inspect all ${{g1.length + g2.length}} clones — ${{s.engine}} (${{g1.length}} Gen-1, ${{g2.length}} Gen-2)`;

    const rows = [
      ...g1.map(r => ({{ ...r, _genLabel: 'Gen-1', _idLabel: `#${{String(r.worker_idx).padStart(2,'0')}}` }})),
      ...g2.map(r => ({{ ...r, _genLabel: 'Gen-2', _idLabel: `#${{String(r.worker_idx).padStart(2,'0')}} <- G1#${{String(r.parent_gen1_idx).padStart(2,'0')}}` }}))
    ].filter(r => activeFilter === 'ALL' || r.status === activeFilter);

    document.getElementById('clones-tbody').innerHTML = rows.map(r => {{
      const cls = r.status === 'RED' ? 'red' : (r.status === 'AMBER' ? 'amber' : 'green');
      const integ = r.engine_integrity || r.sqlite_integrity || 'ok';
      const fcls = r.failure_class || integ;
      const recW = r.recovery_wrote_sectors == null ? '—' : r.recovery_wrote_sectors;
      return `<tr>
        <td>${{esc(r._genLabel)}}</td>
        <td>${{esc(r._idLabel)}}</td>
        <td><span class="tag tag-${{cls}}">${{esc(r.status)}}</span></td>
        <td>${{esc(r.mode)}}</td>
        <td>${{esc(Number(r.frac).toFixed(2))}}</td>
        <td>${{esc(r.observed_rows)}}/${{esc(r.expected_rows)}}</td>
        <td>${{esc(fcls)}} (fsck=${{esc(r.fsck_rc ?? -1)}})</td>
        <td>${{esc(recW)}}</td>
        <td>${{esc(Number(r.clone_ms).toFixed(1))}}</td>
        <td>${{esc(Number(r.plug_ms).toFixed(1))}}</td>
      </tr>`;
    }}).join('') || `<tr><td colspan="10">No clones match filter ${{esc(activeFilter)}}.</td></tr>`;

    document.querySelectorAll('.engine-row').forEach((btn, i) => {{
      const on = i === activeIdx;
      btn.setAttribute('aria-pressed', String(on));
      btn.setAttribute('data-active', String(on));
      btn.querySelector('.active-pill').textContent = on ? 'ACTIVE' : 'VIEW';
    }});
  }}

  document.querySelectorAll('.engine-row').forEach(btn => {{
    btn.addEventListener('click', () => {{
      activeIdx = Number(btn.dataset.idx);
      renderActive();
    }});
  }});

  const clonesDrawer = document.getElementById('drawer-clones');
  const filterBar = document.getElementById('filter-bar');

  function renderFilterBar() {{
    if (!clonesDrawer.open) {{
      filterBar.innerHTML = '';
      return;
    }}
    filterBar.innerHTML = ['ALL', 'RED', 'AMBER', 'GREEN'].map(f =>
      `<button type="button" class="filter-btn" data-filter="${{f}}" aria-label="Filter clones: ${{f}}" aria-pressed="${{activeFilter === f}}">${{f}}</button>`
    ).join('');
    filterBar.querySelectorAll('.filter-btn').forEach(btn => {{
      btn.addEventListener('click', () => {{
        activeFilter = btn.dataset.filter;
        renderFilterBar();
        renderActive();
      }});
    }});
  }}

  clonesDrawer.addEventListener('toggle', renderFilterBar);
  renderActive();
}})();
</script>
</body>
</html>
"""


def main():
    parser = argparse.ArgumentParser(description="Generate standalone HTML report from TwiceDead DAG JSON")
    parser.add_argument("input_json", help="Path to twicedead-dag.json or twicedead-suite.json")
    parser.add_argument("--out", default="./twicedead-report.html", help="Output standalone HTML path")
    args = parser.parse_args()

    dag = json.loads(Path(args.input_json).read_text(encoding="utf-8"))
    out_path = Path(args.out)
    out_path.write_text(render_html(dag), encoding="utf-8")
    print(f"Report written -> {out_path} ({len(normalize_runs(dag))} engine(s))")


if __name__ == "__main__":
    main()
