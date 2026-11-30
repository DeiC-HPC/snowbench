// Landing page: machine cards with maps/distances, overview map and test data table.
(function () {
  const STORAGE = window.SNOW_STORAGE;
  const MACHINES = window.SNOW_MACHINES || [];
  const distanceKm = window.snowDistanceKm;

  const COLOR_MACHINE = '#2563eb';
  const COLOR_STORAGE = '#dc2626';

  function versionKey(v) {
    const m = String(v || '').match(/(\d+)\.(\d+)\.(\d+)/);
    return m ? [+m[1], +m[2], +m[3]] : [-1, -1, -1];
  }

  function newestVersion(versions) {
    return [...versions].sort((a, b) => {
      const A = versionKey(a), B = versionKey(b);
      for (let i = 0; i < 3; i++) if (A[i] !== B[i]) return B[i] - A[i];
      return 0;
    })[0];
  }

  function resultsUrl(machineId, version) {
    const p = new URLSearchParams({ machine: machineId });
    if (version) p.set('version', version);
    return 'benchmarks.html?' + p.toString();
  }

  function formatDistance(km) {
    if (km < 5) return 'Same site (< 5 km)';
    return `≈ ${Math.round(km / 10) * 10} km`;
  }

  function el(tag, attrs = {}, children = []) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === 'class') e.className = v;
      else if (k === 'text') e.textContent = v;
      else e.setAttribute(k, v);
    }
    for (const c of children) e.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
    return e;
  }

  function addTiles(map) {
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 18,
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
    }).addTo(map);
  }

  function dot(latlng, color, label) {
    return L.circleMarker(latlng, {
      radius: 7, color: '#fff', weight: 2, fillColor: color, fillOpacity: 1,
    }).bindTooltip(label, { direction: 'top', offset: [0, -6] });
  }

  function drawMachineMap(container, m) {
    if (typeof L === 'undefined') { container.textContent = 'Map unavailable'; return null; }
    const map = L.map(container, {
      zoomControl: false, dragging: false, scrollWheelZoom: false, doubleClickZoom: false,
      boxZoom: false, keyboard: false, touchZoom: false, attributionControl: true,
    });
    addTiles(map);
    const a = [m.lat, m.lon], b = [STORAGE.lat, STORAGE.lon];
    const km = distanceKm(m, STORAGE);
    if (km < 5) {
      map.setView(a, 6);
      dot(a, COLOR_MACHINE, `${m.name} + ${STORAGE.name}`).addTo(map);
    } else {
      L.polyline([a, b], { color: '#111827', weight: 2, dashArray: '6 6' }).addTo(map);
      dot(b, COLOR_STORAGE, STORAGE.name).addTo(map);
      dot(a, COLOR_MACHINE, m.name).addTo(map);
      map.fitBounds([a, b], { padding: [24, 24] });
    }
    return map;
  }

  function drawOverviewMap(container, machines) {
    if (typeof L === 'undefined') { container.textContent = 'Map unavailable'; return; }
    const map = L.map(container, { scrollWheelZoom: false });
    addTiles(map);
    const s = [STORAGE.lat, STORAGE.lon];
    const pts = [s];
    for (const m of machines) {
      const p = [m.lat, m.lon];
      pts.push(p);
      const km = distanceKm(m, STORAGE);
      if (km >= 5) L.polyline([p, s], { color: '#111827', weight: 1.5, dashArray: '5 6', opacity: 0.7 }).addTo(map);
      const mk = dot(p, COLOR_MACHINE, `${m.name} · ${formatDistance(km)}`).addTo(map);
      if (m.href) mk.on('click', () => { window.location.href = m.href; });
    }
    dot(s, COLOR_STORAGE, `${STORAGE.name} (${STORAGE.place})`).addTo(map);
    map.fitBounds(pts, { padding: [30, 30] });
  }

  function renderMachines(data) {
    const grid = document.getElementById('machine_cards');
    const series = data.series || [];
    const known = new Set(MACHINES.map(m => m.id));
    const inData = new Set(series.map(s => s.machine));
    // Machines present in the data but not described yet still get a (map-less) card
    const all = [
      ...MACHINES.filter(m => inData.has(m.id)),
      ...[...inData].filter(id => !known.has(id)).sort().map(id => ({ id, name: id, place: 'Location not described yet', specs: [] })),
      ...MACHINES.filter(m => !inData.has(m.id)),
    ];

    const maps = [];
    for (const m of all) {
      const versions = new Set(series.filter(s => s.machine === m.id && s.tool === 'snowcopy').map(s => s.version));
      const newest = versions.size ? newestVersion(versions) : null;
      const hasData = inData.has(m.id);
      m.href = hasData ? resultsUrl(m.id, newest) : null;
      const hasCoords = typeof m.lat === 'number' && typeof m.lon === 'number';
      const km = hasCoords ? distanceKm(m, STORAGE) : null;

      const card = el('article', { class: 'machine-card' + (hasData ? ' clickable' : '') });
      const title = hasData
        ? el('a', { href: m.href, class: 'machine-name' }, [m.name])
        : el('span', { class: 'machine-name' }, [m.name]);
      card.appendChild(el('div', { class: 'machine-head' }, [
        title,
        el('span', { class: 'muted' }, [m.place]),
      ]));

      if (hasCoords) {
        const mapDiv = el('div', { class: 'machine-map', 'aria-label': `Map of ${m.name} and ${STORAGE.name}` });
        card.appendChild(mapDiv);
        maps.push(() => drawMachineMap(mapDiv, m));
        card.appendChild(el('div', { class: 'distance' }, [
          el('strong', { text: formatDistance(km) }),
          ` straight-line distance to ${STORAGE.name}`,
        ]));
      }

      if (m.specs && m.specs.length) {
        const dl = el('dl', { class: 'specs' });
        for (const [k, v] of m.specs) {
          dl.appendChild(el('dt', { text: k }));
          dl.appendChild(el('dd', { text: v }));
        }
        card.appendChild(dl);
      }
      if (m.note) card.appendChild(el('p', { class: 'muted note', text: m.note }));

      if (hasData) {
        card.appendChild(el('a', { href: m.href, class: 'button' }, [`View results${newest ? ' · ' + newest : ''} →`]));
        // The whole card is clickable; inner links keep working normally
        card.addEventListener('click', ev => {
          if (ev.target.closest('a')) return;
          window.location.href = m.href;
        });
      } else {
        card.appendChild(el('p', { class: 'muted', text: 'No results published yet.' }));
      }
      grid.appendChild(card);
    }
    // Create maps after cards are in the DOM so Leaflet can measure them
    for (const draw of maps) draw();
    const overview = document.getElementById('overview_map');
    if (overview) drawOverviewMap(overview, all.filter(m => typeof m.lat === 'number'));
  }

  // How each dataset is built by TestHelper.java (keyed by normalised dataset name)
  const DATASET_INFO = {
    bigfile1: { source: 'testData2/BigFile-1.bin', contents: 'One 10,000 MiB file: the largest file in testdata2' },
    testdata1: { source: 'java TestHelper 1', contents: '1 × 1,000 MiB · 100 × 10–199 MiB · 1,100 × 1–10 MiB (100 in a subfolder)' },
    testdata2: { source: 'java TestHelper 2', contents: '6 big files (10,000 / 8,000 / 6,000 / 3 × 4,000 MiB) · 100 × 50–499 MiB · 1,000 × 1–10 MiB · 1,000 × 1–100 KiB' },
    testdata2x3: { source: 'testdata2 × 3', contents: 'Three copies of testdata2, next to each other in the same folder' },
    testdata3: { source: 'java TestHelper 3', contents: '50,000 × 1–100 KiB' },
  };

  function renderDatasets(data) {
    const body = document.getElementById('dataset_rows');
    if (!body) return;
    // Upload (s3_*) and download (download_*) variants describe the same data; show each once
    const byKey = new Map();
    for (const [name, info] of Object.entries(data.datasets || {})) {
      const key = name.replace(/^(s3_|download_)/, '').replace(/[-_]/g, '').toLowerCase();
      if (!byKey.has(key)) byKey.set(key, { label: name.replace(/^(s3_|download_)/, ''), desc: DATASET_INFO[key], ...info });
    }
    const rows = [...byKey.values()].sort((a, b) => a.size_gib - b.size_gib);
    for (const r of rows) {
      const avgMiB = r.file_count ? (r.size_gib * 1024) / r.file_count : null;
      body.appendChild(el('tr', {}, [
        el('td', { text: r.label }),
        el('td', { class: 'num', text: `${r.size_gib} GiB` }),
        el('td', { class: 'num', text: Number(r.file_count).toLocaleString('en') }),
        el('td', { class: 'num', text: avgMiB == null ? '–' : avgMiB >= 1024 ? `${(avgMiB / 1024).toFixed(1)} GiB` : avgMiB >= 1 ? `${avgMiB.toFixed(1)} MiB` : `${(avgMiB * 1024).toFixed(0)} KiB` }),
        el('td', { text: r.desc ? r.desc.contents : '–' }),
        el('td', {}, [r.desc ? el('code', { text: r.desc.source }) : document.createTextNode('–')]),
      ]));
    }
  }

  function renderTools(data) {
    const target = document.getElementById('tool_versions');
    if (!target) return;
    const byTool = new Map();
    for (const s of data.series || []) {
      if (!byTool.has(s.tool)) byTool.set(s.tool, new Set());
      byTool.get(s.tool).add(s.version);
    }
    target.textContent = [...byTool.entries()].sort()
      .map(([t, vs]) => `${t}: ${[...vs].join(', ')}`).join(' · ');
  }

  async function init() {
    let data = { series: [], datasets: {} };
    try {
      const resp = await fetch('benchmarks.json', { cache: 'no-store' });
      if (resp.ok) data = await resp.json();
    } catch (e) {
      console.error(e);
    }
    renderMachines(data);
    renderDatasets(data);
    renderTools(data);
  }

  init();
})();
