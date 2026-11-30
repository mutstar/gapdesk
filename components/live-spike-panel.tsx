'use client';
import {useEffect,useMemo,useState} from 'react';
import {ArrowDownRight,ArrowUpRight,Radio,RefreshCw} from 'lucide-react';
import {formatPercentValue} from '../lib/format-percent.mjs';
import {networks} from '../lib/dex-venues.mjs';
import {parseSwapSpikeMeta} from '../lib/spike-cex-gap.mjs';
import {ContractCopy} from './contract-copy';

type Row=Record<string,any>;
type Props={auto:boolean,now:number,tick:number,observations:Row|null,snapshot:Row|null};

const WINDOWS=[
  {sec:0,label:'전체'},
  {sec:30,label:'30초'},
  {sec:60,label:'1분'},
  {sec:300,label:'5분'},
  {sec:900,label:'15분'},
  {sec:1800,label:'30분'},
  {sec:3600,label:'1시간'},
];

const fmtPrice=(n:number)=>Number(n).toLocaleString('en-US',{maximumSignificantDigits:7});
const windowLabel=(sec:number,isSwap:boolean)=>isSwap?'스왑 1분':sec<60?sec+'초':sec<3600?(sec/60)+'분':(sec/3600)+'시간';
function ageText(at:number,now:number){
  const sec=Math.max(0,Math.floor((now-at)/1000));
  if(sec<10)return '방금';
  if(sec<60)return sec+'초 전';
  if(sec<3600)return Math.floor(sec/60)+'분 전';
  return Math.floor(sec/3600)+'시간 전';
}

export function LiveSpikePanel({auto,now,tick,observations,snapshot}:Props){
  const [items,setItems]=useState<Row[]>([]);
  const [asOf,setAsOf]=useState<number|null>(null);
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState(false);
  const [side,setSide]=useState<'all'|'down'|'up'>('all');
  const [windowSec,setWindowSec]=useState<number>(0);
  const [minPct,setMinPct]=useState('10');
  const [dexOnly,setDexOnly]=useState(false);
  const [cexGapOnly,setCexGapOnly]=useState(false);
  const [query,setQuery]=useState('');

  useEffect(()=>{
    let active=true,timer:ReturnType<typeof setTimeout>;
    const abort=new AbortController();
    async function poll(){
      const start=Date.now();
      setBusy(true);
      try{
        const r=await fetch('/api/signals?kind=spikes&hours=1&limit=100',{cache:'no-store',signal:abort.signal});
        if(!r.ok)throw Error();
        const data=await r.json() as {items:Row[],asOf:number|null};
        if(active){setItems(data.items||[]);setAsOf(data.asOf??Date.now());setError(false)}
      }catch{
        if(active)setError(true);
      }finally{
        if(active){
          setBusy(false);
          if(auto)timer=setTimeout(poll,Math.max(1500,start+5000-Date.now()));
        }
      }
    }
    void poll();
    return ()=>{active=false;abort.abort();clearTimeout(timer)};
  },[auto,tick]);

  // Index live DEX–CEX gaps from observations/snapshot by symbol for instant cross-reference.
  const liveCexGaps=useMemo(()=>{
    const map=new Map<string,Row>();
    const sources=[...(observations?.frame?.spotGaps||[]),...(snapshot?.spotGaps||[])];
    for(const g of sources){
      const mixed=(g.buy?.kind==='DEX'&&g.sell?.kind==='CEX')||(g.buy?.kind==='CEX'&&g.sell?.kind==='DEX');
      if(!mixed||!g.symbol)continue;
      const sym=String(g.symbol).toUpperCase();
      const prev=map.get(sym);
      if(!prev||g.gap>prev.gap)map.set(sym,g);
    }
    return map;
  },[observations?.frame?.spotGaps,snapshot?.spotGaps]);

  const floor=Math.max(0,Number(minPct)||0);
  const q=query.trim().toUpperCase();

  const filtered=useMemo(()=>{
    return items.filter(r=>{
      const isSwap=typeof r.marketId==='string'&&r.marketId.startsWith('swap/');
      if(dexOnly&&!isSwap&&!String(r.venue||'').includes(' · '))return false;
      if(side!=='all'&&r.side!==side)return false;
      if(windowSec>0&&r.windowSec!==windowSec)return false;
      if(Math.abs(Number(r.changePct)||0)<floor)return false;
      if(q&&!String(r.symbol||'').toUpperCase().includes(q)&&!String(r.venue||'').toUpperCase().includes(q))return false;
      if(cexGapOnly){
        const meta=parseSwapSpikeMeta(r.marketId);
        const live=liveCexGaps.get(String(r.symbol||'').toUpperCase());
        if(!meta?.cex&&!live)return false;
      }
      return true;
    });
  },[items,dexOnly,side,windowSec,floor,q,cexGapOnly,liveCexGaps]);

  return <aside className="spikePane" aria-label="실시간 DEX 급락·급등 및 CEX 갭">
    <div className="spikePaneHead">
      <div>
        <h2><Radio size={17}/> 실시간 급락·급등 &amp; CEX 갭</h2>
        <small className="spikeStatus">
          <i className={error?'greyDot':'greenDot'}/>
          {error?'수신 지연':auto?'5초 실시간 감시 중':'일시정지'}
          {asOf?' · '+ageText(asOf,now):''}
        </small>
      </div>
      <span className="count">{filtered.length}건{busy&&<RefreshCw size={12} className="spin" style={{marginLeft:5}}/>}</span>
    </div>

    <div className="spikeFilterBar">
      <div className="spikeChipRow" role="group" aria-label="방향 필터">
        {([['all','전체'],['down','급락 (Buy Drop)'],['up','급등 (Sell Rise)']] as const).map(([v,label])=>
          <button key={v} type="button" aria-pressed={side===v} className={v==='down'?'chipDrop':v==='up'?'chipRise':''} onClick={()=>setSide(v)}>{label}</button>
        )}
      </div>
      <div className="spikeChipRow" role="group" aria-label="관측 구간">
        {WINDOWS.map(w=>
          <button key={w.sec} type="button" aria-pressed={windowSec===w.sec} onClick={()=>setWindowSec(w.sec)}>{w.label}</button>
        )}
      </div>
      <div className="spikeInputRow">
        <label>최소 %<input type="number" min="0" step="5" value={minPct} onChange={e=>setMinPct(e.target.value)}/></label>
        <label>토큰/거래소<input type="search" placeholder="예: ACE, BSC" value={query} onChange={e=>setQuery(e.target.value)}/></label>
      </div>
      <div className="spikeToggleRow">
        <label><input type="checkbox" checked={dexOnly} onChange={e=>setDexOnly(e.target.checked)}/> DEX 스왑만</label>
        <label><input type="checkbox" checked={cexGapOnly} onChange={e=>setCexGapOnly(e.target.checked)}/> CEX 갭 매칭만</label>
      </div>
    </div>

    <div className="spikeList">
      {error&&!filtered.length&&<p className="signalEmpty">실시간 급등락 피드를 불러오지 못했어요.</p>}
      {!error&&!filtered.length&&<p className="signalEmpty">최근 1시간 내 조건에 맞는 급락·급등이 없어요.</p>}
      {filtered.slice(0,40).map(r=>{
        const meta=parseSwapSpikeMeta(r.marketId);
        const unitMatch=/:(bbo|last):([^:]+)$/.exec(r.marketId||'');
        const unit=meta?(meta.unit||'지수'):unitMatch?decodeURIComponent(unitMatch[2]):'USDC';
        const up=r.side==='up';
        const liveGap=liveCexGaps.get(String(r.symbol||'').toUpperCase());
        const cex=meta?.cex;
        const freshCard=now-r.at<300000;
        const chainId=meta?((networks as Record<string,number|string>)[meta.chain]??meta.chain):null;
        return <article key={r.id} className={'liveSpikeCard'+(freshCard?' freshSpike':'')}>
          <div className="liveSpikeTop">
            <strong>{r.symbol}</strong>
            <span className={'spikeMove '+(up?'rise':'drop')}>
              {up?<ArrowUpRight size={14}/>:<ArrowDownRight size={14}/>}
              {up?'급등 +':'급락 '}{formatPercentValue(r.changePct)}%
            </span>
            <span className="spikeWinChip">{windowLabel(r.windowSec,!!meta)}</span>
            <time>{ageText(r.at,now)}</time>
          </div>
          <div className="liveSpikeVenue">{r.venue}</div>
          <div className="liveSpikePrices">
            <span>기준 <b>{fmtPrice(r.baselinePrice)}</b></span>
            <span>→</span>
            <span>감지 <b>{fmtPrice(r.price)} {unit}</b></span>
          </div>
          {cex&&<div className={'spikeCexBox '+(cex.gapPct>=0?'positive':'neutral')}>
            <strong>{cex.symbolOnly?'CEX 심볼 대조':'CEX CA 대조'} · {cex.venue}</strong>
            <span>{up?'매수가':'매도가'} {fmtPrice(cex.price)} USDC</span>
            <b>갭 {cex.gapPct>=0?'+':''}{formatPercentValue(cex.gapPct)}%</b>
            {up
              ?(cex.withdrawOpen===true?<em className="dwOk">출금 가능</em>:cex.withdrawOpen===false?<em className="dwNo">출금 중단</em>:null)
              :(cex.depositOpen===true?<em className="dwOk">입금 가능</em>:cex.depositOpen===false?<em className="dwNo">입금 중단</em>:null)}
          </div>}
          {!cex&&liveGap&&<div className="spikeCexBox positive">
            <strong>현재 CEX 갭 · {liveGap.buy.name} → {liveGap.sell.name}</strong>
            <b>+{formatPercentValue(liveGap.gap)}%</b>
          </div>}
          {meta&&<div className="liveSpikeMeta">
            {meta.target&&chainId!=null&&<ContractCopy item={{chain:chainId,token:meta.target}} compact/>}
            <code title={meta.pool}>풀 {meta.pool.slice(0,6)}…{meta.pool.slice(-4)}</code>
          </div>}
        </article>;
      })}
    </div>
  </aside>;
}
