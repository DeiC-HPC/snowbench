// Static description of the test machines and the object storage target.
// `id` must match the machine id used in benchmarks.json (bucket suffix, lowercase).
// Coordinates are site/city level and only used for the maps and the straight-line
// distance estimate; the real network path is always longer.
window.SNOW_STORAGE = {
  name: 'LUMI-O object storage',
  place: 'Kajaani, Finland',
  lat: 64.2330,
  lon: 27.6900,
};

window.SNOW_MACHINES = [
  {
    id: 'lumi-login',
    name: 'LUMI login node',
    place: 'Kajaani, Finland',
    lat: 64.2330,
    lon: 27.6900,
    specs: [
      ['Network', '100 Gbit/s'],
      ['CPU', '256 cores'],
      ['Memory', '1 TB'],
      ['Storage', 'Lustre'],
    ],
    note: 'Shared login node that is often busy with other users, so expect more variation between runs.',
  },
  {
    id: 'karolina',
    name: 'Karolina',
    place: 'Ostrava, Czech Republic',
    lat: 49.8320,
    lon: 18.1620,
    specs: [
      ['Network', '100 Gbit/s'],
      ['CPU', '64 cores'],
      ['Memory', 'Unknown'],
      ['Storage', 'Lustre'],
    ],
  },
  {
    id: 'lyngby',
    name: 'Lyngby',
    place: 'Kongens Lyngby, Denmark',
    lat: 55.7860,
    lon: 12.5220,
    specs: [
      ['Network', '10 Gbit/s'],
      ['CPU', '32 cores'],
      ['Memory', '128 GB'],
      ['Storage', 'NVMe'],
    ],
  },
  {
    id: 'old-josva',
    name: 'Old Josva',
    place: 'Aalborg, Denmark',
    lat: 57.0488,
    lon: 9.9217,
    specs: [
      ['Network', '10 Gbit/s'],
      ['CPU', 'Intel Xeon D-1518 (4 cores, 10+ years old)'],
      ['Memory', '64 GB'],
      ['Storage', 'NVMe'],
    ],
  },
];

// Great-circle distance in km (haversine)
window.snowDistanceKm = function (a, b) {
  const R = 6371;
  const rad = d => d * Math.PI / 180;
  const dLat = rad(b.lat - a.lat);
  const dLon = rad(b.lon - a.lon);
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(rad(a.lat)) * Math.cos(rad(b.lat)) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.asin(Math.sqrt(h));
};
