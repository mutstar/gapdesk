// Parse optional real-time CEX gap metadata encoded in swap spike marketId.
// Format: swap/<chain>/<pool>/<target>/<unit>[/<json>]
export function parseSwapSpikeMeta(marketId) {
  if (typeof marketId !== 'string' || !marketId.startsWith('swap/')) return null;
  const parts = marketId.split('/').map(s => {
    try { return decodeURIComponent(s); } catch { return s; }
  });
  let cex = null;
  if (parts[5]) {
    try {
      const raw = JSON.parse(parts[5]);
      if (raw && typeof raw.v === 'string' && Number.isFinite(raw.p) && Number.isFinite(raw.g)) {
        cex = {
          venue: raw.v,
          price: raw.p,
          gapPct: raw.g,
          dexUsd: Number.isFinite(raw.d) ? raw.d : null,
          depositOpen: typeof raw.dep === 'boolean' ? raw.dep : null,
          withdrawOpen: typeof raw.wdr === 'boolean' ? raw.wdr : null,
          symbolOnly: !!raw.sym,
        };
      }
    } catch { /* Ignore malformed optional metadata. */ }
  }
  return {
    chain: parts[1] || '',
    pool: parts[2] || '',
    target: parts[3] || '',
    unit: parts[4] || '',
    cex,
  };
}
