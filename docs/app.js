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

// Fill one direction's parameters box with the unique (tool, version, FLAGS) used
// by the given series, and show/hide that direction's section accordingly.
function renderDirectionParams(sectionId, paramsId, seriesList, cfgIndex) {
  const section = document.getElementById(sectionId);
  const paramsDiv = document.getElementById(paramsId);
  if (section) section.hidden = seriesList.length === 0;
  if (!paramsDiv) return;
  const uniqMap = new Map();
  for (const s of seriesList) {
    const cmd = (s.parameters && s.parameters.command) || '';
    const flagsKey = (extractPerfParams(s.tool, cmd) || 'default params').toLowerCase();
    const key = `${s.tool}|${s.version}|${flagsKey}`;
    if (!uniqMap.has(key)) uniqMap.set(key, s);
  }
  const rows = Array.from(uniqMap.values()).map((s) => {
    const cmd = (s.parameters && s.parameters.command) || '';
    const flags = extractPerfParams(s.tool, cmd);
    const ci = cfgIndex.get(`${s.tool}|${s.version}|${s.params_key}`) || { idx: 1, total: 1 };
    const cfgTxt = ci.total > 1 ? ` • config ${ci.idx}` : '';
    const text = `${s.tool} ${s.version ? `(${s.version})` : ''}${cfgTxt} — ${flags}`.trim();
    return { text, color: COLORS[s.tool] || '#999' };
  });
  const title = '<div style="font-weight:600; margin-bottom:6px;">Parameters used</div>';
  const body = rows.length
    ? rows.map((r) => `<div style="margin:2px 0;">
          <span class="legend-swatch" style="background:${r.color}"></span>${r.text}
        </div>`).join('')
    : '<div class="muted">default params</div>';
  paramsDiv.innerHTML = title + body;
}

// --- Sessions: one session = one benchmark execution (timestamped folder) ---
// Marker symbols per session within a card; glyphs mirror them in the card key.
// 'diamond' is avoided because the red diamond marks the mean.
const SESSION_SYMBOLS = ['circle', 'triangle-up', 'square', 'x', 'star', 'pentagon', 'hexagon', 'cross'];
const SESSION_GLYPHS = ['●', '▲', '■', '✖', '★', '⬟', '⬢', '✚'];
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

function parseSession(ts) {
  const m = /^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})$/.exec(String(ts || ''));
  if (!m) return null;
  return { y: +m[1], mo: +m[2] - 1, d: +m[3], hh: m[4], mm: m[5] };
}

// "20261127_085450" -> "27 Nov 08:54"
function formatSession(ts) {
  const p = parseSession(ts);
  if (!p) return String(ts || 'unknown');
  return `${p.d} ${MONTHS[p.mo]} ${p.hh}:${p.mm}`;
}

// Sorted session list -> "20 Nov", "20–27 Nov", "28 Nov – 3 Dec", "28 Dec 2026 – 3 Jan 2027"
function formatSessionRange(sessions) {
  const ps = sessions.map(parseSession).filter(Boolean);
  if (!ps.length) return '';
  const a = ps[0], b = ps[ps.length - 1];
  if (a.y !== b.y) return `${a.d} ${MONTHS[a.mo]} ${a.y} – ${b.d} ${MONTHS[b.mo]} ${b.y}`;
  if (a.mo !== b.mo) return `${a.d} ${MONTHS[a.mo]} – ${b.d} ${MONTHS[b.mo]}`;
  if (a.d !== b.d) return `${a.d}–${b.d} ${MONTHS[a.mo]}`;
  return `${a.d} ${MONTHS[a.mo]}`;
}

// Session per run, aligned with runs_seconds (falls back for datasets built before sessions existed)
function runSessionsOf(s) {
  const n = (s.runs_seconds || []).length;
  return Array.isArray(s.run_sessions) && s.run_sessions.length === n
    ? s.run_sessions
    : Array(n).fill('unknown');
}

// Keep only the runs whose session passes `keep`; returns a new series or null if empty.
function filterSeriesRuns(s, keep) {
  const sess = runSessionsOf(s);
  return keepRuns(s, sess.map((x, i) => i).filter((i) => keep(sess[i])));
}

// Drop the slowest `fraction` of runs (longest runtime = lowest throughput) from each series.
// Rounds down, so at most `fraction` is removed (10 runs -> 2 dropped, 20 runs -> 5 dropped).
const TRIM_FRACTION = 0.25;
function excludeSlowestRuns(seriesList, fraction = TRIM_FRACTION) {
  return seriesList
    .map((s) => {
      const t = s.runs_seconds || [];
      const drop = Math.floor(t.length * fraction);
      if (!drop) return s;
      const fastestFirst = t.map((x, i) => i).sort((a, b) => t[a] - t[b]);
      return keepRuns(s, fastestFirst.slice(0, t.length - drop).sort((a, b) => a - b));
    })
    .filter(Boolean);
}

// New series containing only the runs at the given indices (null if none).
function keepRuns(s, idx) {
  const sess = runSessionsOf(s);
  if (!idx.length) return null;
  const runSessions = idx.map((i) => sess[i]);
  return {
    ...s,
    runs_seconds: idx.map((i) => s.runs_seconds[i]),
    throughput_gib_per_s: idx.map((i) => (s.throughput_gib_per_s || [])[i]),
    run_sessions: runSessions,
    sessions: Array.from(new Set(runSessions)).sort(),
  };
}

// Apply the Sessions control:
//  - combine: unchanged
//  - latest:  per machine+dataset, keep only the newest session (so tools are compared
//             within the same execution)
//  - split:   one series per session, tagged with `splitSession` so it gets its own violin
function applySessionMode(seriesList, sessionMode) {
  if (sessionMode === 'latest') {
    const latest = new Map();
    for (const s of seriesList) {
      const k = `${s.machine}|${s.dataset}`;
      for (const x of runSessionsOf(s)) {
        if (!latest.has(k) || x > latest.get(k)) latest.set(k, x);
      }
    }
    return seriesList
      .map((s) => filterSeriesRuns(s, (x) => x === latest.get(`${s.machine}|${s.dataset}`)))
      .filter(Boolean);
  }
  if (sessionMode === 'split') {
    const out = [];
    for (const s of seriesList) {
      for (const sess of Array.from(new Set(runSessionsOf(s))).sort()) {
        const part = filterSeriesRuns(s, (x) => x === sess);
        if (part) out.push({ ...part, splitSession: sess });
      }
    }
    return out;
  }
  return seriesList;
}

// Card header: title + session badge, plus an optional symbol key line.
// badge = { text, multi }, keySessions = sorted sessions to list with their marker glyphs.
function setCardHeader(card, titleText, badge, keySessions) {
  const h = card.firstChild;
  h.className = 'card-title';
  h.textContent = titleText;
  if (badge) {
    const b = document.createElement('span');
    b.className = 'session-badge' + (badge.multi ? ' multi' : '');
    b.textContent = badge.text;
    if (badge.tooltip) b.title = badge.tooltip;
    h.appendChild(b);
  }
  if (keySessions && keySessions.length > 1) {
    const key = document.createElement('div');
    key.className = 'session-key';
    key.innerHTML = keySessions
      .map((x, i) => `<span>${SESSION_GLYPHS[i % SESSION_GLYPHS.length]} ${formatSession(x)}</span>`)
      .join('');
    h.appendChild(key);
  }
}

// Y axis that always leaves room above the highest value for the mean label.
// Keeps autorange (so violins are still fully included) but forces the range
// to reach at least 15% above the largest data point.
function yAxisWithHeadroom(title, consolidated) {
  let maxY = 0;
  for (const c of consolidated) {
    for (const v of c.values) if (isFinite(v) && v > maxY) maxY = v;
  }
  const axis = { title, rangemode: 'tozero' };
  if (maxY > 0) axis.autorangeoptions = { include: [0, maxY * 1.15] };
  return axis;
}

function renderPageForMachine(machine, data, mode, datasetFilter = '__all__', versionFilter = '__all__', sessionMode = 'combine', trimSlowest = false) {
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
  // Combine / latest-only / split runs by session (benchmark execution)
  seriesOnMachine = applySessionMode(seriesOnMachine, sessionMode);
  // Optionally drop each tool's slowest runs (after session selection, so it applies per plotted series)
  if (trimSlowest) seriesOnMachine = excludeSlowestRuns(seriesOnMachine);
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

  // All series that will be rendered (used for the legend)
  const allSeries = Array.from(byDs.values()).flat();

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

  // Config numbering is per direction: "config 1/2" only distinguishes differing
  // parameters within the same section (upload or download).
  const cfgIndexByDir = {
    upload: buildConfigIndex(blocksUp.flatMap(b => b.arr)),
    download: buildConfigIndex(blocksDown.flatMap(b => b.arr)),
  };

  function renderBlock(intoEl, ds, meta, arr, dirLabel) {
    // Group series by tool/version/FLAGS (+ session in split mode)
    const groups = new Map();
    for (const s of arr) {
      const cmd = (s.parameters && s.parameters.command) || '';
      const flagsKey = (extractPerfParams(s.tool, cmd) || 'default params').toLowerCase();
      const baseKey = `${s.tool}__${s.version}__${flagsKey}__${s.splitSession || ''}`;
      const gk = baseKey;
      if (!groups.has(gk)) groups.set(gk, []);
      groups.get(gk).push(s);
    }
    const consolidated = [];
    for (const [gk, arr2] of groups) {
      const base = arr2[0];
      const values = [];
      const sessions = [];
      for (const s of arr2) {
        values.push(...(mode === 'throughput' ? s.throughput_gib_per_s : s.runs_seconds));
        sessions.push(...runSessionsOf(s));
      }
      const key = `${base.tool}|${base.version}|${base.params_key}`;
      const ci = cfgIndexByDir[dirLabel].get(key) || { idx: 1, total: 1 };
      const baseLabel = baseLabelFor(base.tool, base.version);
      let label = ci.total > 1 ? `${baseLabel} • config ${ci.idx}` : `${baseLabel}`;
      if (base.splitSession) label += ` • ${formatSession(base.splitSession)}`;
      consolidated.push({
        label,
        color: COLORS[base.tool] || '#999',
        values,
        sessions,
        mean: values.reduce((a, b) => a + b, 0) / values.length,
        meta: base,
        configIndex: ci,
      });
    }
    const ylabel = mode === 'throughput' ? 'Transfer throughput (GiB/s)' : 'Runtime (seconds)';
    const dirSuffix = dirLabel ? ` — ${dirLabel[0].toUpperCase()}${dirLabel.slice(1)}` : '';
    const title = `${ds}  •  ${meta.size_gib} GiB • ${meta.file_count} files`;
    const { card, id } = makeCard(title);

    // Sessions in this card: badge always says which/how many; marker symbols tell them apart
    const cardSessions = Array.from(new Set(consolidated.flatMap((c) => c.sessions))).sort();
    const symbolOf = (x) => SESSION_SYMBOLS[cardSessions.indexOf(x) % SESSION_SYMBOLS.length];
    // Runs per plotted group (per tool; per tool+session in split mode): "n=20" or "n=18–20" if uneven
    const counts = consolidated.map((c) => c.values.length);
    const nMin = Math.min(...counts), nMax = Math.max(...counts);
    const nText = `n=${nMin === nMax ? nMin : `${nMin}–${nMax}`} per ${sessionMode === 'split' ? 'session' : 'tool'}`
      + (trimSlowest ? ` · slowest ${TRIM_FRACTION * 100}% excluded` : '');
    const multi = cardSessions.length > 1;
    const badge = {
      text: multi
        ? `${cardSessions.length} sessions ${sessionMode === 'split' ? 'side by side' : 'combined'} · ${formatSessionRange(cardSessions)} · ${nText}`
        : `1 session · ${formatSession(cardSessions[0])} · ${nText}`,
      multi: multi && sessionMode !== 'split',
      tooltip: multi
        ? 'This plot contains runs from several benchmark executions:\n' + cardSessions.map(formatSession).join('\n')
        : '',
    };
    setCardHeader(card, `${title}${dirSuffix}`, badge, cardSessions);
    intoEl.appendChild(card);
    const traces = consolidated.map((c) => ({
      type: 'violin', y: c.values, x: Array(c.values.length).fill(c.label), name: c.label,
      legendgroup: c.label, scalegroup: 'one', points: 'none', box: { visible: false },
      meanline: { visible: false }, opacity: 0.18, line: { color: c.color }, fillcolor: c.color,
      hoverinfo: 'skip',
    }));
    const scatter = consolidated.map((c) => ({
      type: 'scatter', mode: 'markers', y: c.values, x: c.values.map(() => c.label),
      marker: { color: c.color, size: 7, opacity: 0.75, symbol: c.sessions.map(symbolOf) },
      customdata: c.sessions.map(formatSession),
      name: c.label + ' runs', legendgroup: c.label,
      hovertemplate: `${ylabel.split('(')[0].trim()}: %{y}<br>%{x}<br>Session: %{customdata}<extra></extra>`,
    }));
    const means = consolidated.map((c) => ({
      type: 'scatter', mode: 'markers+text', y: [c.mean], x: [c.label],
      marker: { color: 'red', size: 10, symbol: 'diamond-wide' }, text: [c.mean.toFixed(2)],
      textposition: 'top center', cliponaxis: false, name: c.label + ' mean', legendgroup: c.label,
      hovertemplate: `${ylabel.split('(')[0].trim()}: %{y}<br>%{x} mean of ${c.values.length} runs<extra></extra>`,
    }));
    const layout = {
      title: `${mode === 'throughput' ? 'Throughput' : 'Runtime'} — ${ds}${dirSuffix}`,
      yaxis: yAxisWithHeadroom(ylabel, consolidated), xaxis: { type: 'category' }, showlegend: false,
      margin: { t: 36, r: 12, b: 40, l: 60 },
    };
    Plotly.newPlot(id, [...traces, ...scatter, ...means], layout, { responsive: true });
    requestAnimationFrame(() => scheduleResizeAll());
  }

  // Subtitle + Parameters: build consolidated list of unique (tool, version, FLAGS)
  const uniqMap = new Map();
  for (const s of allSeries) {
    const cmd = (s.parameters && s.parameters.command) || '';
    const flagsKey = (extractPerfParams(s.tool, cmd) || 'default params').toLowerCase();
    const key = `${s.tool}|${s.version}|${flagsKey}`;
    if (!uniqMap.has(key)) uniqMap.set(key, s);
  }
  const subtitle = document.getElementById('subtitle');
  const ctx = `Machine: ${machine} — ${datasetFilter === '__all__' ? 'All datasets' : 'Dataset: ' + datasetFilter}`;
  subtitle.textContent = ctx;

  renderDirectionParams('section_upload', 'params_upload', blocksUp.flatMap(b => b.arr), cfgIndexByDir.upload);
  renderDirectionParams('section_download', 'params_download', blocksDown.flatMap(b => b.arr), cfgIndexByDir.download);

  // Render plots after sections are shown/hidden so Plotly sizes them correctly
  for (const blk of blocksUp) {
    renderBlock(containerUp, blk.ds, blk.meta, blk.arr, blk.dir);
  }
  for (const blk of blocksDown) {
    renderBlock(containerDown, blk.ds, blk.meta, blk.arr, blk.dir);
  }

  // Legend for multi-card (per-machine) view based on all series/configs
  // Legend shows tool/version only; config numbers are explained per section
  const legendGroups = Array.from(uniqMap.values()).map((s) => ({
    label: baseLabelFor(s.tool, s.version),
    color: COLORS[s.tool] || '#999',
  }));
  renderLegendFromGroups(legendGroups);
}

// --- Aggregate across all machines: each datapoint = per-machine mean ---
function renderPageForAllMachines(data, mode, datasetFilter = '__all__', versionFilter = '__all__', sessionMode = 'combine', trimSlowest = false) {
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
  // 'Side by side' is not offered here (points are per-machine means); latest-only applies per machine
  all = applySessionMode(all, sessionMode === 'latest' ? 'latest' : 'combine');
  // Optionally drop each tool's slowest runs per machine, before per-machine means are taken
  if (trimSlowest) all = excludeSlowestRuns(all);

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

  // All series that will be rendered (used for the legend)
  const allSeries = Array.from(byDs.values()).flat();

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

  // Config numbering is per direction: "config 1/2" only distinguishes differing
  // parameters within the same section (upload or download).
  const cfgIndexByDir = {
    upload: buildConfigIndex(blocksUp.flatMap(b => b.arr)),
    download: buildConfigIndex(blocksDown.flatMap(b => b.arr)),
  };

  function renderBlock(intoEl, blk) {
    // Group series by tool/version/FLAGS
    const groups = new Map();
    for (const s of blk.arr) {
      const cmd = (s.parameters && s.parameters.command) || '';
      const flagsKey = (extractPerfParams(s.tool, cmd) || 'default params').toLowerCase();
      const baseKey = `${s.tool}__${s.version}__${flagsKey}`;
      const gk = baseKey;
      if (!groups.has(gk)) groups.set(gk, []);
      groups.get(gk).push(s);
    }

    // For each group, compute values as per-machine means
    const consolidated = [];
    const machineSessions = new Map(); // machine -> Set(sessions) across this card
    for (const [gk, arr] of groups) {
      const base = arr[0];
      const perMachine = new Map();
      const perMachineSessions = new Map();
      for (const s of arr) {
        const vals = (mode === 'throughput') ? (s.throughput_gib_per_s || []) : (s.runs_seconds || []);
        if (!perMachine.has(s.machine)) perMachine.set(s.machine, []);
        perMachine.get(s.machine).push(...vals);
        if (!perMachineSessions.has(s.machine)) perMachineSessions.set(s.machine, new Set());
        runSessionsOf(s).forEach((x) => perMachineSessions.get(s.machine).add(x));
      }
      const values = [];
      const hoverInfo = [];
      for (const [mach, vals] of perMachine) {
        if (!vals.length) continue;
        const mean = vals.reduce((a, b) => a + b, 0) / vals.length;
        values.push(mean);
        const sess = Array.from(perMachineSessions.get(mach)).sort();
        hoverInfo.push(`${mach} · mean of ${vals.length} runs from ${sess.length} session${sess.length > 1 ? 's' : ''} (${sess.map(formatSession).join(', ')})`);
        machineSessions.set(mach, new Set([...(machineSessions.get(mach) || []), ...sess]));
      }
      const key = `${base.tool}|${base.version}|${base.params_key}`;
      const ci = cfgIndexByDir[blk.dir].get(key) || { idx: 1, total: 1 };
      const baseLabel = baseLabelFor(base.tool, base.version);
      const label = ci.total > 1 ? `${baseLabel} • config ${ci.idx}` : `${baseLabel}`;
      consolidated.push({
        label,
        color: COLORS[base.tool] || '#999',
        values,
        hoverInfo,
        mean: values.length ? values.reduce((a, b) => a + b, 0) / values.length : NaN,
        meta: base,
        configIndex: ci,
      });
    }

    const ylabel = mode === 'throughput' ? 'Transfer throughput (GiB/s)' : 'Runtime (seconds)';
    const dirSuffix = blk.dir ? ` — ${blk.dir[0].toUpperCase()}${blk.dir.slice(1)}` : '';
    const title = `${blk.ds}  •  ${blk.meta.size_gib} GiB • ${blk.meta.file_count} files`;
    const { card, id } = makeCard(title);

    // Badge: how many sessions feed this card, and whether any machine's mean pools several
    const allSess = Array.from(new Set([...machineSessions.values()].flatMap((x) => [...x]))).sort();
    const pooled = [...machineSessions.entries()].filter(([, x]) => x.size > 1).map(([m]) => m);
    const nMach = machineSessions.size;
    const badge = {
      text: `${allSess.length} session${allSess.length > 1 ? 's' : ''} on ${nMach} machine${nMach > 1 ? 's' : ''} · ${formatSessionRange(allSess)}`
        + (pooled.length ? ` · combined on ${pooled.join(', ')}` : '')
        + (trimSlowest ? ` · slowest ${TRIM_FRACTION * 100}% excluded` : ''),
      multi: pooled.length > 0,
      tooltip: [...machineSessions.entries()]
        .map(([m, x]) => `${m}: ${[...x].sort().map(formatSession).join(', ')}`).join('\n'),
    };
    setCardHeader(card, `${title}${dirSuffix}`, badge, null);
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
      customdata: c.hoverInfo,
      hovertemplate: `${ylabel.split('(')[0].trim()}: %{y}<br>%{x}<br>%{customdata}<extra></extra>`,
    }));
    const means = consolidated.map((c) => ({
      type: 'scatter', mode: 'markers+text', y: [c.mean], x: [c.label],
      marker: { color: 'red', size: 10, symbol: 'diamond-wide' }, text: [isFinite(c.mean) ? c.mean.toFixed(2) : '–'],
      textposition: 'top center', cliponaxis: false, name: c.label + ' overall mean', legendgroup: c.label,
      hovertemplate: `${ylabel.split('(')[0].trim()}: %{y}<br>%{x} mean<extra></extra>`,
    }));
    const layout = {
      title: `${mode === 'throughput' ? 'Throughput' : 'Runtime'} — ${blk.ds} (per-machine means)${dirSuffix}`,
      yaxis: yAxisWithHeadroom(ylabel, consolidated), xaxis: { type: 'category' }, showlegend: false,
      margin: { t: 36, r: 12, b: 40, l: 60 },
    };
    Plotly.newPlot(id, [...traces, ...scatter, ...means], layout, { responsive: true });
    requestAnimationFrame(() => scheduleResizeAll());
  }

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
  renderDirectionParams('section_upload', 'params_upload', blocksUp.flatMap(b => b.arr), cfgIndexByDir.upload);
  renderDirectionParams('section_download', 'params_download', blocksDown.flatMap(b => b.arr), cfgIndexByDir.download);

  // Render plots after sections are shown/hidden so Plotly sizes them correctly
  for (const blk of blocksUp) renderBlock(containerUp, blk);
  for (const blk of blocksDown) renderBlock(containerDown, blk);

  // Legend for all-machines view
  // Legend shows tool/version only; config numbers are explained per section
  const legendGroups = Array.from(uniqMap.values()).map((s) => ({
    label: baseLabelFor(s.tool, s.version),
    color: COLORS[s.tool] || '#999',
  }));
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
  const datasetSel = document.getElementById('dataset');
  const versionSel = document.getElementById('version');
  const sessionsSel = document.getElementById('sessions');
  const trimChk = document.getElementById('trim_slowest');
  // Always start with all runs shown; browsers may otherwise restore the last state on reload
  if (trimChk) trimChk.checked = false;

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
    const ver = versionSel ? versionSel.value : undefined;
    // 'Side by side' only makes sense per machine (all-machines points are per-machine means)
    const allMachines = m === '__all_machines_means__';
    let sessionMode = sessionsSel ? sessionsSel.value : 'combine';
    if (sessionsSel) {
      const splitOpt = sessionsSel.querySelector('option[value="split"]');
      if (splitOpt) splitOpt.disabled = allMachines;
      if (allMachines && sessionMode === 'split') {
        sessionsSel.value = 'combine';
        sessionMode = 'combine';
      }
    }
    const trimSlowest = !!(trimChk && trimChk.checked);
    if (allMachines) {
      renderPageForAllMachines(data, mode, ds, ver, sessionMode, trimSlowest);
    } else {
      renderPageForMachine(m, data, mode, ds, ver, sessionMode, trimSlowest);
    }
    // After rendering multiple cards, run a debounced global resize
    scheduleResizeAll();
  }
  machineSel.addEventListener('change', () => { refreshDatasetsForMachine(); refreshVersions(); refresh(); });
  datasetSel.addEventListener('change', () => { refreshVersions(); refresh(); });
  modeSel.addEventListener('change', refresh);
  if (versionSel) versionSel.addEventListener('change', refresh);
  if (sessionsSel) sessionsSel.addEventListener('change', refresh);
  if (trimChk) trimChk.addEventListener('change', refresh);

  // Keep the URL in sync so views can be linked to (e.g. from the landing page)
  function syncUrl() {
    const p = new URLSearchParams();
    p.set('machine', machineSel.value);
    if (versionSel && versionSel.value) p.set('version', versionSel.value);
    history.replaceState(null, '', `${location.pathname}?${p.toString()}${location.hash}`);
  }
  for (const sel of [machineSel, datasetSel, versionSel]) {
    if (sel) sel.addEventListener('change', syncUrl);
  }

  if (machines.length > 0) {
    // Optional deep link: ?machine=<id>&version=<snowcopy version>
    const params = new URLSearchParams(location.search);
    const wantMachine = params.get('machine');
    const wantVersion = params.get('version');
    const machineOpts = Array.from(machineSel.options).map(o => o.value);
    machineSel.selectedIndex = Math.max(0, machineOpts.indexOf(wantMachine));
    refreshDatasetsForMachine();
    datasetSel.selectedIndex = 0; // All datasets by default
    refreshVersions();
    if (versionSel && wantVersion && Array.from(versionSel.options).some(o => o.value === wantVersion)) {
      versionSel.value = wantVersion;
    }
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
