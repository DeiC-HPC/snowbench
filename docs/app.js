const COLORS = {
  rclone: "#4C78A8",
  s5cmd: "#F58518",
  snowcopy: "#54A24B",
};

// --- Plotly sizing helpers to avoid first-render overlap/hidden plots ---
let __plotlyResizeTimer = null;
function resizeAllPlots() {
  const plots = document.querySelectorAll('.js-plotly-plot');
  plots.forEach((el) => {
    try { Plotly.Plots.resize(el); } catch (_) { /* noop */ }
  });
}
function scheduleResizeAll(delay = 50) {
  if (__plotlyResizeTimer) clearTimeout(__plotlyResizeTimer);
  __plotlyResizeTimer = setTimeout(resizeAllPlots, delay);
}

function jitter(n, std = 0.04) {
  // Box-Muller
  const out = [];
  for (let i = 0; i < n; i++) {
    let u = 1 - Math.random();
    let v = 1 - Math.random();
    let z = Math.sqrt(-2.0 * Math.log(u)) * Math.cos(2.0 * Math.PI * v);
    out.push(z * std);
  }
  return out;
}

async function loadData() {
  const resp = await fetch("benchmarks.json", { cache: "no-store" });
  if (!resp.ok) throw new Error("Failed to load benchmarks.json");
  return await resp.json();
}

function buildUiMachines(machines) {
  const machSel = document.getElementById('machine');
  machSel.innerHTML = '';
  // Special option: aggregate view across all machines (per-machine mean datapoints)
  const ALL_MACHINES_KEY = '__all_machines_means__';
  const optAll = document.createElement('option');
  optAll.value = ALL_MACHINES_KEY;
  optAll.textContent = 'All machines (per-machine means)';
  machSel.appendChild(optAll);
  for (const m of machines) {
    const opt = document.createElement('option');
    opt.value = m;
    opt.textContent = m;
    machSel.appendChild(opt);
  }
}

function buildUiDatasets(datasets, includeAll = true) {
  const datasetSel = document.getElementById('dataset');
  datasetSel.innerHTML = '';
  if (includeAll) {
    const optAll = document.createElement('option');
    optAll.value = '__all__';
    optAll.textContent = 'All datasets';
    datasetSel.appendChild(optAll);
  }
  for (const name of datasets) {
    const opt = document.createElement('option');
    opt.value = name;
    opt.textContent = name;
    datasetSel.appendChild(opt);
  }
}

function buildUiVersions(versions) {
  const versionSel = document.getElementById('version');
  if (!versionSel) return;
  // Helper: parse semver like vMAJOR.MINOR.PATCH or MAJOR.MINOR.PATCH
  function parseSemver(v) {
    if (!v) return { M: -1, m: -1, p: -1, rest: v };
    let s = String(v).trim();
    if (s.startsWith('v') || s.startsWith('V')) s = s.slice(1);
    const m = s.match(/^(\d+)\.(\d+)\.(\d+)(.*)?$/);
    if (!m) return { M: -1, m: -1, p: -1, rest: v };
    return { M: parseInt(m[1], 10), m: parseInt(m[2], 10), p: parseInt(m[3], 10), rest: m[4] || '' };
  }
  // Sort newest first: higher major/minor/patch first; prerelease (rest non-empty) after final
  const sorted = [...versions].sort((a, b) => {
    const A = parseSemver(a);
    const B = parseSemver(b);
    if (A.M !== B.M) return B.M - A.M;
    if (A.m !== B.m) return B.m - A.m;
    if (A.p !== B.p) return B.p - A.p;
    const Afinal = A.rest === '' ? 1 : 0;
    const Bfinal = B.rest === '' ? 1 : 0;
    return Bfinal - Afinal; // prefer finals (1) over prerelease (0)
  });

  // Rebuild select, no "All versions" option
  const prev = versionSel.value;
  versionSel.innerHTML = '';
  for (const v of sorted) {
    const opt = document.createElement('option');
    opt.value = v;
    opt.textContent = v;
    versionSel.appendChild(opt);
  }
  // Preserve previous selection if still present; otherwise select newest (index 0)
  const idx = sorted.indexOf(prev);
  versionSel.selectedIndex = idx >= 0 ? idx : (sorted.length > 0 ? 0 : -1);
}

// Helper: produce a readable base label for a tool/version pair.
// For s5cmd, the recorded version string omits the tool name, so prefix it.
function baseLabelFor(tool, version) {
  if (tool === 's5cmd' && version) return `s5cmd ${version}`;
  return version || tool;
}

function seriesByDataset(data) {
  const map = new Map();
  for (const s of data.series) {
    if (!map.has(s.dataset)) map.set(s.dataset, []);
    map.get(s.dataset).push(s);
  }
  return map;
}

function makeCard(title) {
  const card = document.createElement("div");
  card.className = "card";
  const h = document.createElement("div");
  h.style.margin = "4px 0 8px 0";
  h.textContent = title;
  card.appendChild(h);
  const div = document.createElement("div");
  const id = "plot_" + Math.random().toString(36).slice(2);
  div.id = id;
  div.style.height = "340px";
  card.appendChild(div);
  return { card, id };
}

function formatParams(params) {
  const keys = Object.keys(params || {}).sort();
  if (keys.length === 0) return "default params";
  return keys.map(k => `${k}=${params[k]}`).join(", ");
}

// Extract only performance-tuning parameters from a full command string.
// We intentionally ignore paths, configs, sources/destinations.
function extractPerfParams(tool, commandStr) {
  const cmd = String(commandStr || "");
  const out = [];

  // Helper to capture flag with optional value
  function cap(re, formatFn) {
    const m = cmd.match(re);
    if (m) out.push(formatFn ? formatFn(m) : m[0]);
  }

  if (tool === 'rclone') {
    // Common rclone throughput/latency tuning flags
    cap(/--transfers\s+\d+/i);
    cap(/--checkers\s+\d+/i);
    cap(/--multi-thread-streams\s+\d+/i);
    cap(/--s3-upload-concurrency\s+\d+/i);
    cap(/--s3-chunk-size\s+\S+/i);
    cap(/--buffer-size\s+\S+/i);
    cap(/--bwlimit\s+\S+/i);
    cap(/--s3-disable-http2\b/i, (m) => m[0].toLowerCase());
    cap(/--s3-disable-checksum\b/i, (m) => m[0].toLowerCase());
    cap(/--no-traverse\b/i, (m) => m[0].toLowerCase());
    cap(/--fast-list\b/i, (m) => m[0].toLowerCase());
  } else if (tool === 's5cmd') {
    cap(/--concurrency\s+\d+/i);
    // Future: add --part-size, --max-retries etc. if present in data
  } else if (tool === 'snowcopy') {
    cap(/--concurrency\s+\d+/i);
  }

  // Deduplicate while preserving order
  const seen = new Set();
  const uniq = out.filter((x) => {
    const k = x.toLowerCase();
    if (seen.has(k)) return false;
    seen.add(k);
    return true;
  });

  // Present flags exactly as they would be passed on the CLI: space-separated, no commas
  return uniq.length ? uniq.join(' ') : 'default params';
}

// Infer transfer direction (upload/download) from a tool command string.
// Heuristics per tool: we try to extract SRC and DST from a `copy`/`cp` invocation
// and decide based on whether S3/remote appears on SRC or DST.
function inferDirection(tool, commandStr) {
  const cmd = String(commandStr || "");
  // Helpers
  const stripQuotes = (s) => String(s || "").trim().replace(/^"(.*)"$/, '$1');
  const hasRemote = (p) => /^(?:\s*"?)\s*(s3:\/\/|[a-zA-Z0-9_-]+:)/.test(String(p || "")); // allow optional leading quote

  // Tokenize preserving quoted substrings
  const tokenize = (s) => {
    const out = [];
    const re = /\s*("[^"]*"|\S+)/g;
    let m;
    while ((m = re.exec(s)) !== null) {
      if (m[1]) out.push(m[1]);
    }
    return out;
  };

  // Extract SRC/DST from the tail after a keyword (e.g., 'cp' or 'copy').
  // Strategy: scan left-to-right and collect the first two non-flag tokens,
  // skipping flags that start with '-' and also skipping their immediate value
  // token when present (e.g., "--transfers 50"). This handles tools like rclone
  // that may place flags after DST as well as before.
  function srcDstAfter(regex) {
    const m = cmd.match(regex);
    if (!m) return null;
    const tail = m[1] || '';
    const toks = tokenize(tail).filter(Boolean);
    const args = [];
    for (let i = 0; i < toks.length && args.length < 2; i++) {
      const t = toks[i];
      if (/^-/.test(stripQuotes(t))) {
        // skip flag and its value (if next token is not another flag)
        if (i + 1 < toks.length && !/^-/.test(stripQuotes(toks[i + 1]))) {
          i += 1;
        }
        continue;
      }
      args.push(stripQuotes(t));
    }
    if (args.length >= 2) return { src: args[0], dst: args[1] };
    return null;
  }

  // Try s5cmd: cp SRC DST (flags typically before SRC/DST)
  let pair = srcDstAfter(/\bcp\b(.*)$/i);
  if (pair) {
    const { src, dst } = pair;
    const srcIsRemote = hasRemote(src);
    const dstIsRemote = hasRemote(dst);
    if (dstIsRemote && !srcIsRemote) return 'upload';
    if (srcIsRemote && !dstIsRemote) return 'download';
  }

  // Try rclone/snowcopy: 'copy SRC DST' — also fall back to last two tokens after 'copy'
  pair = srcDstAfter(/\bcopy\b(.*)$/i);
  if (pair) {
    const { src, dst } = pair;
    const srcIsRemote = hasRemote(src);
    const dstIsRemote = hasRemote(dst);
    if (dstIsRemote && !srcIsRemote) return 'upload';
    if (srcIsRemote && !dstIsRemote) return 'download';
  }

  // Fallback heuristic: if any remote/bucket appears, assume upload to avoid dropping plots
  if (/s3:\/\//i.test(cmd) || /\b[a-zA-Z0-9_-]+:\b/.test(cmd)) return 'upload';
  return 'unknown';
}

// Build a stable config index per (tool, version) for all unique params in the view
function buildConfigIndex(seriesList) {
  // Goal: Assign config indices PER (tool,version) based on UNIQUE FLAG SETS, not params_key.
  // Return map keyed by tool|version|params_key -> { idx, total }, where idx corresponds
  // to the position of that series' flag-set among unique flags for the tool+version.

  // First, bucket all series per tool|version by their flag string.
  const byToolVerFlags = new Map(); // tv -> Map(flagsKey -> { flagsStr, samples: [] })
  for (const s of seriesList) {
    const tv = `${s.tool}|${s.version}`;
    const cmd = (s.parameters && s.parameters.command) || '';
    const flagsStr = extractPerfParams(s.tool, cmd) || 'default params';
    const flagsKey = flagsStr.toLowerCase();
    if (!byToolVerFlags.has(tv)) byToolVerFlags.set(tv, new Map());
    const inner = byToolVerFlags.get(tv);
    if (!inner.has(flagsKey)) inner.set(flagsKey, { flagsStr, samples: [] });
    inner.get(flagsKey).samples.push(s);
  }

  // Now, for each tool|version, sort unique flag sets and assign indices.
  const indexMap = new Map(); // key (tool|version|params_key) -> {idx, total}
  for (const [tv, flagGroups] of byToolVerFlags) {
    const groups = Array.from(flagGroups.values());
    groups.sort((a, b) => {
      const fa = (a.flagsStr || '').toLowerCase();
      const fb = (b.flagsStr || '').toLowerCase();
      if (fa < fb) return -1; if (fa > fb) return 1;
      return 0;
    });
    const total = groups.length;
    groups.forEach((g, i) => {
      const idx = i + 1;
      for (const s of g.samples) {
        const key = `${s.tool}|${s.version}|${s.params_key}`;
        indexMap.set(key, { idx, total });
      }
    });
  }
  return indexMap;
}

function renderLegendFromGroups(groups) {
  // groups: array of {label, color}
  const uniq = new Map();
  for (const g of groups) {
    if (!uniq.has(g.label)) uniq.set(g.label, g.color);
  }
  const legend = document.getElementById('legend');
  legend.innerHTML = Array.from(uniq.entries())
    .map(([label, color]) => `<span class="legend-swatch" style="background:${color || '#999'}"></span>${label}`)
    .join(' &nbsp; ');
}

function renderDatasetCard(datasetName, datasetMeta, series, mode, aggregate) {
  const container = document.getElementById("plots");
  container.innerHTML = "";

  // Build config index for this view
  const cfgIndex = buildConfigIndex(series);

  // Group series by tool/version/FLAGS when aggregate is on; otherwise keep separate
  const groups = new Map();
  for (const s of series) {
    const cmd = (s.parameters && s.parameters.command) || '';
    const flagsKey = (extractPerfParams(s.tool, cmd) || 'default params').toLowerCase();
    const baseKey = `${s.tool}__${s.version}__${flagsKey}`;
    const gk = aggregate ? baseKey : `${baseKey}__${Math.random()}`;
    if (!groups.has(gk)) groups.set(gk, []);
    groups.get(gk).push(s);
  }

  // For each group, consolidate runs (across multiple files with same meta)
  const consolidated = [];
  for (const [gk, arr] of groups) {
    const base = arr[0];
    const values = [];
    for (const s of arr) {
      values.push(...(mode === "throughput" ? s.throughput_gib_per_s : s.runs_seconds));
    }
    const key = `${base.tool}|${base.version}|${base.params_key}`;
    const ci = cfgIndex.get(key) || { idx: 1, total: 1 };
    const baseLabel = baseLabelFor(base.tool, base.version);
    const label = ci.total > 1 ? `${baseLabel} • config ${ci.idx}` : `${baseLabel}`;
    consolidated.push({
      label,
      color: COLORS[base.tool] || "#999",
      values,
      mean: values.reduce((a, b) => a + b, 0) / values.length,
      meta: base,
      configIndex: ci,
    });
  }

  // Build one card with combined violins like the reference example
  const ylabel = mode === "throughput" ? "Transfer throughput (GiB/s)" : "Runtime (seconds)";
  const title = `${datasetName}  •  ${datasetMeta.size_gib} GiB • ${datasetMeta.file_count} files`;
  const { card, id } = makeCard(title);
  container.appendChild(card);

  // Violin traces
  const traces = consolidated.map((c, idx) => ({
    type: 'violin',
    y: c.values,
    x: Array(c.values.length).fill(c.label),
    name: c.label,
    legendgroup: c.label,
    scalegroup: 'one',
    points: 'none',
    box: { visible: false },
    meanline: { visible: false },
    opacity: 0.18,
    line: { color: c.color },
    fillcolor: c.color,
    hoverinfo: 'skip',
  }));

  // Jittered scatter of individual runs
  const scatter = consolidated.map((c) => ({
    type: 'scatter',
    mode: 'markers',
    y: c.values,
    x: c.values.map(() => c.label),
    marker: { color: c.color, size: 6, opacity: 0.75 },
    name: c.label + ' runs',
    legendgroup: c.label,
    hoverinfo: 'skip',
  }));

  // Mean diamond per tool
  const means = consolidated.map((c) => ({
    type: 'scatter',
    mode: 'markers+text',
    y: [c.mean],
    x: [c.label],
    marker: { color: 'red', size: 10, symbol: 'diamond-wide' },
    text: [c.mean.toFixed(2)],
    textposition: 'top center',
    name: c.label + ' mean',
    legendgroup: c.label,
    hovertemplate: `${ylabel.split('(')[0].trim()}: %{y}<br>%{x} mean<extra></extra>`,
  }));

  // Enable hover on each individual run point instead of min/median/max markers
  // Update scatter traces to show readable hover text per point
  scatter.forEach((t) => {
    t.hoverinfo = undefined;
    t.hovertemplate = `${ylabel.split('(')[0].trim()}: %{y}<br>%{x}<extra></extra>`;
  });

  const layout = {
    title: `${mode === 'throughput' ? 'Throughput' : 'Runtime'} — ${datasetName}`,
    yaxis: { title: ylabel, rangemode: 'tozero' },
    xaxis: { type: 'category' },
    showlegend: false,
    margin: { t: 36, r: 12, b: 40, l: 60 },
  };

  // Render mean markers last so they are on top and hoverable
  Plotly.newPlot(id, [...traces, ...scatter, ...means], layout, { responsive: true });
  // Ensure correct sizing after the DOM settles
  requestAnimationFrame(() => scheduleResizeAll());

  // Subtitle includes parameters and versions of tools present
  const subtitle = document.getElementById('subtitle');
  const metaRows = consolidated.map(c => {
    const tool = c.meta.tool;
    const ver = c.meta.version;
    const cmd = (c.meta.parameters && c.meta.parameters.command) || '';
    const flags = extractPerfParams(tool, cmd);
    const ci = c.configIndex || { idx: 1, total: 1 };
    const cfgTxt = ci.total > 1 ? ` • config ${ci.idx}` : '';
    const text = `${tool} ${ver ? `(${ver})` : ''}${cfgTxt} — ${flags}`.trim();
    return { text, color: c.color };
  });
  subtitle.textContent = metaRows.map(r => r.text).join('  •  ');

  // Also render parameters after the graphs as requested
  const paramsDiv = document.getElementById('params');
  if (paramsDiv) {
    const title = '<div style="font-weight:600; margin-bottom:6px;">Parameters used in this view</div>';
    const body = metaRows.length
      ? metaRows.map((r) => `<div style="margin:2px 0;">
            <span class="legend-swatch" style="background:${r.color || '#999'}"></span>${r.text}
          </div>`).join('')
      : '<div class="muted">default params</div>';
    paramsDiv.innerHTML = title + body;
  }

  // Legend: show per tool+config labels with their colors
  renderLegendFromGroups(consolidated.map(c => ({ label: c.label, color: c.color })));
}

function renderPageForMachine(machine, data, mode, aggregate, datasetFilter = '__all__', versionFilter = '__all__') {
  const containerUp = document.getElementById('plots');
  const containerDown = document.getElementById('plots_download');
  if (containerUp) containerUp.innerHTML = '';
  if (containerDown) containerDown.innerHTML = '';

  // Filter series by machine
  let seriesOnMachine = (data.series || []).filter(s => s.machine === machine);
  // Apply version filter only to snowcopy when specified
  if (versionFilter && versionFilter !== '__all__') {
    seriesOnMachine = seriesOnMachine.filter(s => {
      if (s.tool === 'snowcopy') return s.version === versionFilter;
      return true; // keep other tools
    });
  }
  // When a specific snowcopy version is selected, only consider datasets that
  // still have at least one snowcopy series after the filter above
  let datasetsWithSnowcopy = null;
  if (versionFilter && versionFilter !== '__all__') {
    datasetsWithSnowcopy = new Set(
      seriesOnMachine
        .filter(s => s.tool === 'snowcopy')
        .map(s => s.dataset)
    );
  }

  // Group by dataset
  const byDs = new Map();
  for (const s of seriesOnMachine) {
    if (datasetFilter !== '__all__' && s.dataset !== datasetFilter) continue;
    // If a specific snowcopy version is selected, skip datasets that have no
    // snowcopy entries (i.e., would only show other tools)
    if (datasetsWithSnowcopy && !datasetsWithSnowcopy.has(s.dataset)) continue;
    if (!byDs.has(s.dataset)) byDs.set(s.dataset, []);
    byDs.get(s.dataset).push(s);
  }

  // Build legend and config index from all series that will be rendered
  const allSeries = Array.from(byDs.values()).flat();
  const cfgIndexAll = buildConfigIndex(allSeries);

  // Prepare rendering blocks: first collect all uploads for all datasets, then downloads
  const blocksUp = [];
  const blocksDown = [];
  for (const [ds, series] of byDs) {
    const meta = data.datasets[ds] || { size_gib: 0, file_count: 0 };
    // Split series by inferred direction and render in order: upload first (top), then download (under)
    const uploadSeries = [];
    const downloadSeries = [];
    const unknownSeries = [];
    for (const s of series) {
      const dir = inferDirection(s.tool, (s.parameters && s.parameters.command) || '');
      if (dir === 'upload') uploadSeries.push(s);
      else if (dir === 'download') downloadSeries.push(s);
      else unknownSeries.push(s);
    }
    if (uploadSeries.length) blocksUp.push({ ds, meta, dir: 'upload', arr: uploadSeries });
    if (downloadSeries.length) blocksDown.push({ ds, meta, dir: 'download', arr: downloadSeries });
    if (!uploadSeries.length && !downloadSeries.length && unknownSeries.length) {
      blocksUp.push({ ds, meta, dir: 'upload', arr: unknownSeries }); // fallback single block treated as upload section
    }
  }

  function renderBlock(intoEl, ds, meta, arr, dirLabel) {
    // Group series by tool/version/FLAGS when aggregate is on; otherwise keep separate
    const groups = new Map();
    for (const s of arr) {
      const cmd = (s.parameters && s.parameters.command) || '';
      const flagsKey = (extractPerfParams(s.tool, cmd) || 'default params').toLowerCase();
      const baseKey = `${s.tool}__${s.version}__${flagsKey}`;
      const gk = aggregate ? baseKey : `${baseKey}__${Math.random()}`;
      if (!groups.has(gk)) groups.set(gk, []);
      groups.get(gk).push(s);
    }
    const consolidated = [];
    for (const [gk, arr2] of groups) {
      const base = arr2[0];
      const values = [];
      for (const s of arr2) {
        values.push(...(mode === 'throughput' ? s.throughput_gib_per_s : s.runs_seconds));
      }
      const key = `${base.tool}|${base.version}|${base.params_key}`;
      const ci = cfgIndexAll.get(key) || { idx: 1, total: 1 };
      const baseLabel = baseLabelFor(base.tool, base.version);
      const label = ci.total > 1 ? `${baseLabel} • config ${ci.idx}` : `${baseLabel}`;
      consolidated.push({
        label,
        color: COLORS[base.tool] || '#999',
        values,
        mean: values.reduce((a, b) => a + b, 0) / values.length,
        meta: base,
        configIndex: ci,
      });
    }
    const ylabel = mode === 'throughput' ? 'Transfer throughput (GiB/s)' : 'Runtime (seconds)';
    const dirSuffix = dirLabel ? ` — ${dirLabel[0].toUpperCase()}${dirLabel.slice(1)}` : '';
    const title = `${ds}  •  ${meta.size_gib} GiB • ${meta.file_count} files`;
    const { card, id } = makeCard(title);
    if (dirLabel) card.firstChild.textContent = `${title}${dirSuffix}`;
    intoEl.appendChild(card);
    const traces = consolidated.map((c) => ({
      type: 'violin', y: c.values, x: Array(c.values.length).fill(c.label), name: c.label,
      legendgroup: c.label, scalegroup: 'one', points: 'none', box: { visible: false },
      meanline: { visible: false }, opacity: 0.18, line: { color: c.color }, fillcolor: c.color,
      hoverinfo: 'skip',
    }));
    const scatter = consolidated.map((c) => ({
      type: 'scatter', mode: 'markers', y: c.values, x: c.values.map(() => c.label),
      marker: { color: c.color, size: 6, opacity: 0.75 }, name: c.label + ' runs', legendgroup: c.label,
      hovertemplate: `${ylabel.split('(')[0].trim()}: %{y}<br>%{x}<extra></extra>`,
    }));
    const means = consolidated.map((c) => ({
      type: 'scatter', mode: 'markers+text', y: [c.mean], x: [c.label],
      marker: { color: 'red', size: 10, symbol: 'diamond-wide' }, text: [c.mean.toFixed(2)],
      textposition: 'top center', name: c.label + ' mean', legendgroup: c.label,
      hovertemplate: `${ylabel.split('(')[0].trim()}: %{y}<br>%{x} mean<extra></extra>`,
    }));
    const layout = {
      title: `${mode === 'throughput' ? 'Throughput' : 'Runtime'} — ${ds}${dirSuffix}`,
      yaxis: { title: ylabel, rangemode: 'tozero' }, xaxis: { type: 'category' }, showlegend: false,
      margin: { t: 36, r: 12, b: 40, l: 60 },
    };
    Plotly.newPlot(id, [...traces, ...scatter, ...means], layout, { responsive: true });
    requestAnimationFrame(() => scheduleResizeAll());
  }

  // First render all uploads into the top container
  for (const blk of blocksUp) {
    renderBlock(containerUp, blk.ds, blk.meta, blk.arr, blk.dir);
  }

  // Subtitle + Parameters: build consolidated list of unique (tool, version, FLAGS)
  const uniqMap = new Map();
  for (const s of allSeries) {
    const cmd = (s.parameters && s.parameters.command) || '';
    const flagsKey = (extractPerfParams(s.tool, cmd) || 'default params').toLowerCase();
    const key = `${s.tool}|${s.version}|${flagsKey}`;
    if (!uniqMap.has(key)) uniqMap.set(key, s);
  }
  const metaRows = Array.from(uniqMap.values()).map((s) => {
    const cmd = (s.parameters && s.parameters.command) || '';
    const flags = extractPerfParams(s.tool, cmd);
    const ci = cfgIndexAll.get(`${s.tool}|${s.version}|${s.params_key}`) || { idx: 1, total: 1 };
    const cfgTxt = ci.total > 1 ? ` • config ${ci.idx}` : '';
    const text = `${s.tool} ${s.version ? `(${s.version})` : ''}${cfgTxt} — ${flags}`.trim();
    const color = COLORS[s.tool] || '#999';
    return { text, color };
  });

  const subtitle = document.getElementById('subtitle');
  const ctx = `Machine: ${machine} — ${datasetFilter === '__all__' ? 'All datasets' : 'Dataset: ' + datasetFilter}`;
  subtitle.textContent = ctx;

  const paramsDiv = document.getElementById('params');
  if (paramsDiv) {
    const title = '<div style="font-weight:600; margin-bottom:6px;">Parameters used in this view</div>';
    const body = metaRows.length
      ? metaRows.map((r) => `<div style="margin:2px 0;">
            <span class="legend-swatch" style="background:${r.color || '#999'}"></span>${r.text}
          </div>`).join('')
      : '<div class="muted">default params</div>';
    paramsDiv.innerHTML = title + body;
  }

  // Legend for multi-card (per-machine) view based on all series/configs
  const legendGroups = Array.from(uniqMap.values()).map((s) => {
    const key = `${s.tool}|${s.version}|${s.params_key}`;
    const ci = cfgIndexAll.get(key) || { idx: 1, total: 1 };
    const baseLabel = s.version || s.tool;
    const label = ci.total > 1 ? `${baseLabel} • config ${ci.idx}` : `${baseLabel}`;
    return { label, color: COLORS[s.tool] || '#999' };
  });
  renderLegendFromGroups(legendGroups);
}

// --- Aggregate across all machines: each datapoint = per-machine mean ---
function renderPageForAllMachines(data, mode, aggregate, datasetFilter = '__all__', versionFilter = '__all__') {
  const containerUp = document.getElementById('plots');
  const containerDown = document.getElementById('plots_download');
  if (containerUp) containerUp.innerHTML = '';
  if (containerDown) containerDown.innerHTML = '';

  // Filter series by optional dataset and version (snowcopy only)
  let all = (data.series || []).slice();
  if (datasetFilter !== '__all__') {
    all = all.filter(s => s.dataset === datasetFilter);
  }
  if (versionFilter && versionFilter !== '__all__') {
    all = all.filter(s => (s.tool !== 'snowcopy') || (s.version === versionFilter));
  }

  // If a specific snowcopy version is selected, only include datasets that still
  // have at least one snowcopy series after filtering (to avoid showing only other tools)
  let datasetsWithSnowcopy = null;
  if (versionFilter && versionFilter !== '__all__') {
    datasetsWithSnowcopy = new Set(all.filter(s => s.tool === 'snowcopy').map(s => s.dataset));
  }

  // Group remaining series by dataset
  const byDs = new Map();
  for (const s of all) {
    if (datasetsWithSnowcopy && !datasetsWithSnowcopy.has(s.dataset)) continue;
    if (!byDs.has(s.dataset)) byDs.set(s.dataset, []);
    byDs.get(s.dataset).push(s);
  }

  // Build legend and config index from all series that will be rendered
  const allSeries = Array.from(byDs.values()).flat();
  const cfgIndexAll = buildConfigIndex(allSeries);

  // Prepare blocks per dataset, but render uploads first globally, then downloads after params
  const blocksUp = [];
  const blocksDown = [];
  for (const [ds, series] of byDs) {
    const meta = data.datasets[ds] || { size_gib: 0, file_count: 0 };
    // Split by direction: upload first, then download
    const uploadSeries = [];
    const downloadSeries = [];
    const unknownSeries = [];
    for (const s of series) {
      const dir = inferDirection(s.tool, (s.parameters && s.parameters.command) || '');
      if (dir === 'upload') uploadSeries.push(s);
      else if (dir === 'download') downloadSeries.push(s);
      else unknownSeries.push(s);
    }
    if (uploadSeries.length) blocksUp.push({ ds, meta, dir: 'upload', arr: uploadSeries });
    if (downloadSeries.length) blocksDown.push({ ds, meta, dir: 'download', arr: downloadSeries });
    if (!uploadSeries.length && !downloadSeries.length && unknownSeries.length) {
      blocksUp.push({ ds, meta, dir: 'upload', arr: unknownSeries });
    }
  }

  function renderBlock(intoEl, blk) {
    // Group series by tool/version/FLAGS (optionally aggregate duplicates)
    const groups = new Map();
    for (const s of blk.arr) {
      const cmd = (s.parameters && s.parameters.command) || '';
      const flagsKey = (extractPerfParams(s.tool, cmd) || 'default params').toLowerCase();
      const baseKey = `${s.tool}__${s.version}__${flagsKey}`;
      const gk = aggregate ? baseKey : `${baseKey}__${Math.random()}`;
      if (!groups.has(gk)) groups.set(gk, []);
      groups.get(gk).push(s);
    }

    // For each group, compute values as per-machine means
    const consolidated = [];
    for (const [gk, arr] of groups) {
      const base = arr[0];
      const perMachine = new Map();
      for (const s of arr) {
        const vals = (mode === 'throughput') ? (s.throughput_gib_per_s || []) : (s.runs_seconds || []);
        if (!perMachine.has(s.machine)) perMachine.set(s.machine, []);
        perMachine.get(s.machine).push(...vals);
      }
      const values = [];
      for (const [mach, vals] of perMachine) {
        if (!vals.length) continue;
        const mean = vals.reduce((a, b) => a + b, 0) / vals.length;
        values.push(mean);
      }
      const key = `${base.tool}|${base.version}|${base.params_key}`;
      const ci = cfgIndexAll.get(key) || { idx: 1, total: 1 };
      const baseLabel = baseLabelFor(base.tool, base.version);
      const label = ci.total > 1 ? `${baseLabel} • config ${ci.idx}` : `${baseLabel}`;
      consolidated.push({
        label,
        color: COLORS[base.tool] || '#999',
        values,
        mean: values.length ? values.reduce((a, b) => a + b, 0) / values.length : NaN,
        meta: base,
        configIndex: ci,
      });
    }

    const ylabel = mode === 'throughput' ? 'Transfer throughput (GiB/s)' : 'Runtime (seconds)';
    const dirSuffix = blk.dir ? ` — ${blk.dir[0].toUpperCase()}${blk.dir.slice(1)}` : '';
    const title = `${blk.ds}  •  ${blk.meta.size_gib} GiB • ${blk.meta.file_count} files`;
    const { card, id } = makeCard(title);
    if (blk.dir) card.firstChild.textContent = `${title}${dirSuffix}`;
    intoEl.appendChild(card);

    const traces = consolidated.map((c) => ({
      type: 'violin', y: c.values, x: Array(c.values.length).fill(c.label), name: c.label,
      legendgroup: c.label, scalegroup: 'one', points: 'none', box: { visible: false },
      meanline: { visible: false }, opacity: 0.18, line: { color: c.color }, fillcolor: c.color,
      hoverinfo: 'skip',
    }));
    const scatter = consolidated.map((c) => ({
      type: 'scatter', mode: 'markers', y: c.values, x: c.values.map(() => c.label),
      marker: { color: c.color, size: 7, opacity: 0.9 }, name: c.label + ' per-machine mean', legendgroup: c.label,
      hovertemplate: `${ylabel.split('(')[0].trim()}: %{y}<br>%{x}<extra></extra>`,
    }));
    const means = consolidated.map((c) => ({
      type: 'scatter', mode: 'markers+text', y: [c.mean], x: [c.label],
      marker: { color: 'red', size: 10, symbol: 'diamond-wide' }, text: [isFinite(c.mean) ? c.mean.toFixed(2) : '–'],
      textposition: 'top center', name: c.label + ' overall mean', legendgroup: c.label,
      hovertemplate: `${ylabel.split('(')[0].trim()}: %{y}<br>%{x} mean<extra></extra>`,
    }));
    const layout = {
      title: `${mode === 'throughput' ? 'Throughput' : 'Runtime'} — ${blk.ds} (per-machine means)${dirSuffix}`,
      yaxis: { title: ylabel, rangemode: 'tozero' }, xaxis: { type: 'category' }, showlegend: false,
      margin: { t: 36, r: 12, b: 40, l: 60 },
    };
    Plotly.newPlot(id, [...traces, ...scatter, ...means], layout, { responsive: true });
    requestAnimationFrame(() => scheduleResizeAll());
  }

  // Render uploads at the top
  for (const blk of blocksUp) renderBlock(containerUp, blk);

  // Subtitle
  const subtitle = document.getElementById('subtitle');
  subtitle.textContent = `Machine: All machines (per-machine means) — ${datasetFilter === '__all__' ? 'All datasets' : 'Dataset: ' + datasetFilter}`;

  // Parameters box (per unique tool/version/FLAGS in current view)
  const uniqMap = new Map();
  for (const s of allSeries) {
    const cmd = (s.parameters && s.parameters.command) || '';
    const flagsKey = (extractPerfParams(s.tool, cmd) || 'default params').toLowerCase();
    const key = `${s.tool}|${s.version}|${flagsKey}`;
    if (!uniqMap.has(key)) uniqMap.set(key, s);
  }
  const metaRowsAll = Array.from(uniqMap.values()).map((s) => {
    const cmd = (s.parameters && s.parameters.command) || '';
    const flags = extractPerfParams(s.tool, cmd);
    const ci = cfgIndexAll.get(`${s.tool}|${s.version}|${s.params_key}`) || { idx: 1, total: 1 };
    const cfgTxt = ci.total > 1 ? ` • config ${ci.idx}` : '';
    const text = `${s.tool} ${s.version ? `(${s.version})` : ''}${cfgTxt} — ${flags}`.trim();
    const color = COLORS[s.tool] || '#999';
    return { text, color };
  });
  const paramsDiv = document.getElementById('params');
  if (paramsDiv) {
    const title = '<div style="font-weight:600; margin-bottom:6px;">Parameters used in this view</div>';
    const body = metaRowsAll.length
      ? metaRowsAll.map((r) => `<div style="margin:2px 0;">
            <span class="legend-swatch" style="background:${r.color || '#999'}"></span>${r.text}
          </div>`).join('')
      : '<div class="muted">default params</div>';
    paramsDiv.innerHTML = title + body;
  }

  // Render downloads under the parameters
  for (const blk of blocksDown) renderBlock(containerDown, blk);

  // Legend for all-machines view
  const legendGroups = Array.from(uniqMap.values()).map((s) => {
    const key = `${s.tool}|${s.version}|${s.params_key}`;
    const ci = cfgIndexAll.get(key) || { idx: 1, total: 1 };
    const baseLabel = baseLabelFor(s.tool, s.version);
    const label = ci.total > 1 ? `${baseLabel} • config ${ci.idx}` : `${baseLabel}`;
    return { label, color: COLORS[s.tool] || '#999' };
  });
  renderLegendFromGroups(legendGroups);
}

async function init() {
  const data = await loadData();
  // Build machine list from series
  const machines = Array.from(new Set((data.series || []).map(s => s.machine || 'unknown'))).sort();
  buildUiMachines(machines);

  // Initially populate datasets for the first machine
  const machineSel = document.getElementById('machine');
  const modeSel = document.getElementById('mode');
  const aggChk = document.getElementById('aggregate');
  const datasetSel = document.getElementById('dataset');
  const versionSel = document.getElementById('version');

  function refreshDatasetsForMachine() {
    const m = machineSel.value;
    let dsSet;
    if (m === '__all_machines_means__') {
      dsSet = new Set((data.series || []).map(s => s.dataset));
    } else {
      dsSet = new Set((data.series || []).filter(s => s.machine === m).map(s => s.dataset));
    }
    const list = Array.from(dsSet).sort();
    buildUiDatasets(list, true);
  }

  function refreshVersions() {
    if (!versionSel) return;
    const m = machineSel.value;
    const ds = (datasetSel && datasetSel.value) || '__all__';
    // Collect snowcopy versions for selection (+ dataset if selected)
    let series = (data.series || []).filter(s => s.tool === 'snowcopy');
    if (m !== '__all_machines_means__') {
      series = series.filter(s => s.machine === m);
    }
    const filtered = ds === '__all__' ? series : series.filter(s => s.dataset === ds);
    const versions = Array.from(new Set(filtered.map(s => s.version)));
    buildUiVersions(versions);
  }

  function refresh() {
    const m = machineSel.value;
    const ds = datasetSel.value || '__all__';
    const mode = modeSel.value;
    const aggregate = aggChk.checked;
    const ver = versionSel ? versionSel.value : undefined;
    if (m === '__all_machines_means__') {
      renderPageForAllMachines(data, mode, aggregate, ds, ver);
    } else {
      renderPageForMachine(m, data, mode, aggregate, ds, ver);
    }
    // After rendering multiple cards, run a debounced global resize
    scheduleResizeAll();
  }
  machineSel.addEventListener('change', () => { refreshDatasetsForMachine(); refreshVersions(); refresh(); });
  datasetSel.addEventListener('change', () => { refreshVersions(); refresh(); });
  modeSel.addEventListener('change', refresh);
  aggChk.addEventListener('change', refresh);
  if (versionSel) versionSel.addEventListener('change', refresh);

  if (machines.length > 0) {
    machineSel.selectedIndex = 0;
    refreshDatasetsForMachine();
    datasetSel.selectedIndex = 0; // All datasets by default
    refreshVersions();
    refresh();
  }
}

init().catch(err => {
  console.error(err);
  alert('Failed to initialize: ' + err.message);
});

// Global listeners to keep plots sized correctly
window.addEventListener('load', () => scheduleResizeAll(100));
window.addEventListener('resize', () => scheduleResizeAll(50));

// Observe layout changes of the grid container to trigger resizes when new cards are added or reflowed
const plotsContainer = document.getElementById('plots');
const plotsContainerDown = document.getElementById('plots_download');
if ('ResizeObserver' in window) {
  if (plotsContainer) {
    const ro1 = new ResizeObserver(() => scheduleResizeAll(50));
    ro1.observe(plotsContainer);
  }
  if (plotsContainerDown) {
    const ro2 = new ResizeObserver(() => scheduleResizeAll(50));
    ro2.observe(plotsContainerDown);
  }
}
