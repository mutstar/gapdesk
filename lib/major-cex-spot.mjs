// Native public spot BBO loaders for Binance, OKX, Bybit, MEXC, and Upbit.
// Observation-only (no API keys required); strict CA qualification remains in cex-catalog.mjs.

const AGE = 45000;
const cache = new Map();

function num(v) {
  if (v == null || v === '') return null;
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? n : null;
}
function fresh(t, now = Date.now()) {
  const age = now - t;
  return Number.isSafeInteger(t) && age >= -5000 && age < AGE;
}
async function fetchJson(url, ttl = 0) {
  const now = Date.now();
  const hit = ttl && cache.get(url);
  if (hit && now - hit.at < ttl) return hit;
  const res = await fetch(url, { headers: { accept: 'application/json' }, signal: AbortSignal.timeout(9000), cache: 'no-store' });
  if (!res.ok) throw Error('CEX HTTP ' + res.status);
  const received = Date.now();
  const date = Date.parse(res.headers.get('date') || '');
  const age = Number(res.headers.get('age') ?? 0);
  const time = Number.isFinite(date) && date <= received + 5000 && Number.isFinite(age) && age >= 0
    ? Math.min(received, date, received - age * 1000) : received;
  const data = await res.json();
  const rec = { data, time, at: received };
  if (ttl) cache.set(url, rec);
  return rec;
}

function makeRow({ id, venue, name, symbol, pair, quote, ask, bid, askSize, bidSize, time, step, tradeEnabled }) {
  const quoteReady = fresh(time) && ask > 0 && bid > 0;
  return {
    id, kind: 'CEX', venue, name, symbol, pair, quote,
    ask: quoteReady ? ask : null,
    bid: quoteReady ? bid : null,
    askSize: askSize ?? null,
    bidSize: bidSize ?? null,
    time, networks: [], networkTime: 0,
    tradeFee: null, step: step ?? null, min: null,
    tradeEnabled: !!tradeEnabled, quoteReady, observationOnly: true,
  };
}

export async function loadBinanceSpot() {
  const [infoRec, tickRec] = await Promise.all([
    fetchJson('https://data-api.binance.vision/api/v3/exchangeInfo', 120000),
    fetchJson('https://data-api.binance.vision/api/v3/ticker/bookTicker', 3500),
  ]);
  const time = tickRec.time;
  const symbols = infoRec.data?.symbols || [];
  const tickMap = new Map((Array.isArray(tickRec.data) ? tickRec.data : []).map(t => [t.symbol, t]));
  const fx = tickMap.get('USDCUSDT');
  const fxAsk = num(fx?.askPrice), fxBid = num(fx?.bidPrice);
  const fxOk = fxAsk > 0 && fxBid > 0;
  const out = [];
  for (const s of symbols) {
    if (s.status !== 'TRADING' || s.isSpotTradingAllowed === false) continue;
    if (!['USDT', 'USDC'].includes(s.quoteAsset) || !s.baseAsset || !s.symbol) continue;
    const t = tickMap.get(s.symbol);
    const a = num(t?.askPrice), b = num(t?.bidPrice);
    const ok = s.quoteAsset === 'USDC' || fxOk;
    const ask = ok && a > 0 ? a / (s.quoteAsset === 'USDT' ? fxBid : 1) : null;
    const bid = ok && b > 0 ? b / (s.quoteAsset === 'USDT' ? fxAsk : 1) : null;
    const lot = s.filters?.find(f => f.filterType === 'LOT_SIZE');
    out.push(makeRow({
      id: 'binance:' + s.symbol, venue: 'binance', name: 'Binance',
      symbol: s.baseAsset, pair: s.symbol, quote: s.quoteAsset,
      ask, bid, askSize: num(t?.askQty), bidSize: num(t?.bidQty),
      time, step: num(lot?.stepSize), tradeEnabled: true,
    }));
  }
  return out;
}

export async function loadOkxSpot() {
  const [instRec, tickRec] = await Promise.all([
    fetchJson('https://www.okx.com/api/v5/public/instruments?instType=SPOT', 120000),
    fetchJson('https://www.okx.com/api/v5/market/tickers?instType=SPOT', 3500),
  ]);
  const insts = instRec.data?.data || [];
  const ticks = tickRec.data?.data || [];
  const tickMap = new Map(ticks.map(t => [t.instId, t]));
  const fx = tickMap.get('USDC-USDT');
  const fxAsk = num(fx?.askPx), fxBid = num(fx?.bidPx), fxTime = Number(fx?.ts) || tickRec.time;
  const fxOk = fxAsk > 0 && fxBid > 0 && fresh(fxTime);
  const out = [];
  for (const s of insts) {
    if (s.state !== 'live' || !['USDT', 'USDC'].includes(s.quoteCcy) || !s.baseCcy || !s.instId) continue;
    const t = tickMap.get(s.instId);
    const ts = Number(t?.ts) || 0;
    const time = s.quoteCcy === 'USDT' ? Math.min(ts, fxTime) : ts;
    const a = num(t?.askPx), b = num(t?.bidPx);
    const ok = s.quoteCcy === 'USDC' || fxOk;
    const ask = ok && a > 0 ? a / (s.quoteCcy === 'USDT' ? fxBid : 1) : null;
    const bid = ok && b > 0 ? b / (s.quoteCcy === 'USDT' ? fxAsk : 1) : null;
    out.push(makeRow({
      id: 'okx:' + s.instId, venue: 'okx', name: 'OKX',
      symbol: s.baseCcy, pair: s.instId, quote: s.quoteCcy,
      ask, bid, askSize: num(t?.askSz), bidSize: num(t?.bidSz),
      time, step: num(s.lotSz), tradeEnabled: true,
    }));
  }
  return out;
}

export async function loadBybitSpot() {
  const [instRec, tickRec] = await Promise.all([
    fetchJson('https://api.bybit.com/v5/market/instruments-info?category=spot', 120000),
    fetchJson('https://api.bybit.com/v5/market/tickers?category=spot', 3500),
  ]);
  const time = Number(tickRec.data?.time) || tickRec.time;
  const insts = instRec.data?.result?.list || [];
  const ticks = tickRec.data?.result?.list || [];
  const tickMap = new Map(ticks.map(t => [t.symbol, t]));
  const fx = tickMap.get('USDCUSDT');
  const fxAsk = num(fx?.ask1Price), fxBid = num(fx?.bid1Price);
  const fxOk = fxAsk > 0 && fxBid > 0;
  const out = [];
  for (const s of insts) {
    if (s.status !== 'Trading' || !['USDT', 'USDC'].includes(s.quoteCoin) || !s.baseCoin || !s.symbol) continue;
    const t = tickMap.get(s.symbol);
    const a = num(t?.ask1Price), b = num(t?.bid1Price);
    const ok = s.quoteCoin === 'USDC' || fxOk;
    const ask = ok && a > 0 ? a / (s.quoteCoin === 'USDT' ? fxBid : 1) : null;
    const bid = ok && b > 0 ? b / (s.quoteCoin === 'USDT' ? fxAsk : 1) : null;
    out.push(makeRow({
      id: 'bybit:' + s.symbol, venue: 'bybit', name: 'Bybit',
      symbol: s.baseCoin, pair: s.symbol, quote: s.quoteCoin,
      ask, bid, askSize: num(t?.ask1Size), bidSize: num(t?.bid1Size),
      time, step: num(s.lotSizeFilter?.basePrecision), tradeEnabled: true,
    }));
  }
  return out;
}

export async function loadMexcSpot() {
  const [infoRec, tickRec] = await Promise.all([
    fetchJson('https://api.mexc.com/api/v3/exchangeInfo', 120000),
    fetchJson('https://api.mexc.com/api/v3/ticker/bookTicker', 3500),
  ]);
  const time = tickRec.time;
  const symbols = infoRec.data?.symbols || [];
  const tickMap = new Map((Array.isArray(tickRec.data) ? tickRec.data : []).map(t => [t.symbol, t]));
  const fx = tickMap.get('USDCUSDT');
  const fxAsk = num(fx?.askPrice), fxBid = num(fx?.bidPrice);
  const fxOk = fxAsk > 0 && fxBid > 0;
  const out = [];
  for (const s of symbols) {
    if (String(s.status) !== '1' || s.isSpotTradingAllowed === false) continue;
    if (!['USDT', 'USDC'].includes(s.quoteAsset) || !s.baseAsset || !s.symbol) continue;
    const t = tickMap.get(s.symbol);
    const a = num(t?.askPrice), b = num(t?.bidPrice);
    const ok = s.quoteAsset === 'USDC' || fxOk;
    const ask = ok && a > 0 ? a / (s.quoteAsset === 'USDT' ? fxBid : 1) : null;
    const bid = ok && b > 0 ? b / (s.quoteAsset === 'USDT' ? fxAsk : 1) : null;
    out.push(makeRow({
      id: 'mexc:' + s.symbol, venue: 'mexc', name: 'MEXC',
      symbol: s.baseAsset, pair: s.symbol, quote: s.quoteAsset,
      ask, bid, askSize: num(t?.askQty), bidSize: num(t?.bidQty),
      time, step: num(s.baseSizePrecision), tradeEnabled: true,
    }));
  }
  return out;
}

export async function loadUpbitSpot() {
  const marketsRec = await fetchJson('https://api.upbit.com/v1/market/all?isDetails=false', 120000);
  const all = (Array.isArray(marketsRec.data) ? marketsRec.data : [])
    .filter(m => typeof m?.market === 'string' && /^(KRW|USDT)-/.test(m.market));
  if (!all.length) return [];
  const books = [];
  for (let i = 0; i < all.length; i += 90) {
    const chunk = all.slice(i, i + 90).map(m => m.market).join(',');
    const rec = await fetchJson('https://api.upbit.com/v1/orderbook?markets=' + encodeURIComponent(chunk), 3500).catch(() => null);
    if (Array.isArray(rec?.data)) books.push(...rec.data);
  }
  const bookMap = new Map(books.map(b => [b.market, b]));
  const usdcKrw = bookMap.get('KRW-USDC') || bookMap.get('KRW-USDT');
  const fxAsk = num(usdcKrw?.orderbook_units?.[0]?.ask_price);
  const fxBid = num(usdcKrw?.orderbook_units?.[0]?.bid_price);
  const fxTime = Number(usdcKrw?.timestamp) || 0;
  const fxOk = fxAsk > 0 && fxBid > 0 && fresh(fxTime);
  const out = [];
  for (const b of books) {
    const [quote, symbol] = String(b.market || '').split('-');
    if (!symbol || !['KRW', 'USDT'].includes(quote)) continue;
    const unit = b.orderbook_units?.[0];
    const a = num(unit?.ask_price), bi = num(unit?.bid_price);
    const ts = Number(b.timestamp) || 0;
    const isKrw = quote === 'KRW';
    const time = isKrw ? Math.min(ts, fxTime) : ts;
    const ask = isKrw ? (fxOk && a > 0 ? a / fxBid : null) : a;
    const bid = isKrw ? (fxOk && bi > 0 ? bi / fxAsk : null) : bi;
    out.push(makeRow({
      id: 'upbit:' + b.market, venue: 'upbit', name: '업비트',
      symbol, pair: b.market, quote,
      ask, bid, askSize: num(unit?.ask_size), bidSize: num(unit?.bid_size),
      time, step: null, tradeEnabled: true,
    }));
  }
  return out;
}

export const majorCexLoaders = {
  binance: { name: 'Binance', load: loadBinanceSpot },
  okx: { name: 'OKX', load: loadOkxSpot },
  bybit: { name: 'Bybit', load: loadBybitSpot },
  mexc: { name: 'MEXC', load: loadMexcSpot },
  upbit: { name: '업비트', load: loadUpbitSpot },
};
