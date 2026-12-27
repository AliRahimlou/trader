// Owner overview: the three default cards (balance, position, performance).
// Display only. Reads the existing snapshot and live-trade payloads; never
// places, changes or cancels an order.
import {money, escape as esc} from './model.mjs';

const num=value=>{
  if(value===null||value===undefined||value==='')return null;
  const n=Number(value);
  return Number.isFinite(n)?n:null;
};
const signed=value=>{
  const n=num(value);if(n===null)return '—';
  const rounded=Math.round(n*100)/100;
  return (rounded>0?'+':rounded<0?'−':'')+money(Math.abs(rounded));
};
const signedPct=value=>{
  const n=num(value);if(n===null)return '—';
  return (n>0?'+':n<0?'−':'')+Math.abs(n).toFixed(2)+'%';
};
const toneOf=value=>{
  const n=num(value);
  return n===null?'flat':n>0.004?'up':n<-0.004?'down':'flat';
};
const shares=value=>{
  const n=num(value);if(n===null)return '—';
  return n.toLocaleString('en-US',{maximumFractionDigits:6});
};
const price=value=>{
  const n=num(value);if(n===null||n<=0)return '—';
  return money(n);
};
const dayLabel=iso=>{
  const at=Date.parse(iso);if(!Number.isFinite(at))return '—';
  return new Intl.DateTimeFormat('en-US',{timeZone:'America/New_York',month:'short',day:'numeric'}).format(at);
};
const finished=stage=>['done','finished','closed','sold'].includes(String(stage||'').toLowerCase());

export function balanceView(snapshot) {
  const account=snapshot?.account,equity=num(account?.equity),last=num(account?.last_equity);
  const change=equity!==null&&last!==null?equity-last:null;
  const pct=change!==null&&last?change/last*100:null;
  return {
    equity:equity!==null?money(equity):'—',
    change:change===null?'Waiting for account data':`${signed(change)} today`,
    pct:pct===null?'':signedPct(pct),
    tone:toneOf(change),
    cash:account?`Cash ${money(account.cash)}`:'Cash —',
    buyingPower:account?`Buying power ${money(account.buying_power)}`:'Buying power —',
    mode:account?`${account.mode||''} account`.trim():'',
    ready:!!account,
  };
}

function breakoutPosition(snapshot) {
  const position=snapshot?.breakout?.position,trade=snapshot?.breakout?.trade;
  if(!position?.symbol)return null;
  const qty=num(position.qty),entry=num(trade?.entry_price)??num(position.avg_entry_price);
  const value=num(position.market_value),pnl=num(position.unrealized_pl);
  let pct=num(position.unrealized_plpc);
  if(pct!==null&&Math.abs(pct)<=1)pct*=100;
  if(pct===null&&pnl!==null&&entry!==null&&qty)pct=pnl/(entry*Math.abs(qty))*100;
  const side=trade?.side==='short'?'Short':trade?.side==='long'?'Long':(num(position.qty)<0?'Short':'Long');
  return {open:true,symbol:position.symbol,side,qty,value,entry,pnl,pct,source:'breakout'};
}

function livePosition(live) {
  if(!live||typeof live!=='object'||!live.symbol)return null;
  const entry=live.entry||{},pnl=live.pnl||{};
  const qty=num(entry.qty),cost=num(entry.cost),dollars=num(pnl.dollars);
  return {open:true,symbol:live.symbol,side:live.direction==='short'?'Short':'Long',qty,
    value:cost!==null&&dollars!==null?cost+dollars:cost,entry:num(entry.price),
    pnl:dollars,pct:num(pnl.percent),source:'socrates'};
}

function cryptoPosition(snapshot) {
  const trade=(Array.isArray(snapshot?.crypto_execution?.trades)?snapshot.crypto_execution.trades:[]).find(row=>row?.symbol);
  if(!trade)return null;
  return {open:true,symbol:trade.symbol,side:'Long',qty:num(trade.qty??trade.filled_qty),
    value:num(trade.amount??trade.market_value),entry:num(trade.entry_price),
    pnl:num(trade.unrealized_pl),pct:null,source:'crypto'};
}

function brokerPosition(snapshot) {
  const row=(Array.isArray(snapshot?.positions)?snapshot.positions:[]).find(item=>num(item?.qty));
  if(!row)return null;
  let pct=num(row.unrealized_plpc);
  if(pct!==null&&Math.abs(pct)<=1)pct*=100;
  return {open:true,symbol:row.symbol,side:row.side==='short'?'Short':'Long',qty:num(row.qty),
    value:num(row.market_value),entry:num(row.avg_entry_price),pnl:num(row.unrealized_pl),pct,source:'broker'};
}

export function positionView(snapshot,liveTrade=null) {
  return breakoutPosition(snapshot)||livePosition(liveTrade)||cryptoPosition(snapshot)||brokerPosition(snapshot)||{open:false};
}

function tradePct(pnl,entry,qty,exit) {
  const result=num(pnl),priceIn=num(entry),quantity=num(qty),priceOut=num(exit);
  if(result!==null&&priceIn&&quantity)return result/(priceIn*Math.abs(quantity))*100;
  if(priceIn&&priceOut)return (priceOut-priceIn)/priceIn*100;
  return null;
}

export function recentTrades(snapshot,{limit=8}={}) {
  const rows=[],seen=new Set();
  const push=row=>{
    if(!row?.symbol)return;
    const key=`${row.symbol}|${row.at||''}|${row.pnl??''}`;
    if(seen.has(key))return;seen.add(key);rows.push(row);
  };
  for(const trade of Array.isArray(snapshot?.breakout?.trades_today)?snapshot.breakout.trades_today:[]){
    if(trade?.realized_pl==null&&!finished(trade?.stage))continue;
    if(trade?.realized_pl==null&&!trade?.completed_at)continue;
    push({at:trade.completed_at||trade.created_at,symbol:trade.symbol,pnl:num(trade.realized_pl),
      pct:tradePct(trade.realized_pl,trade.entry_price,trade.filled_qty,trade.exit_price),source:'breakout'});
  }
  const last=snapshot?.last_trade;
  if(last?.symbol&&(last.gross_pnl!=null||last.completed_at))
    push({at:last.completed_at||last.entered_at,symbol:last.symbol,pnl:num(last.gross_pnl),
      pct:num(last.percent)??tradePct(last.gross_pnl,last.entry_price,last.quantity,last.exit_price),source:'socrates'});
  for(const trade of Array.isArray(snapshot?.trade_results)?snapshot.trade_results:[]){
    push({at:trade.completed_at,symbol:trade.symbol,pnl:trade.status==='verified_gross'?num(trade.gross_pnl):null,
      pct:null,source:'socrates'});
  }
  for(const trade of Array.isArray(snapshot?.crypto_execution?.history)?snapshot.crypto_execution.history:[]){
    if(!trade?.symbol)continue;
    push({at:trade.completed_at,symbol:trade.symbol,pnl:num(trade.realized_pl??trade.gross_pnl),pct:null,source:'crypto'});
  }
  rows.sort((a,b)=>(Date.parse(b.at)||0)-(Date.parse(a.at)||0));
  return rows.slice(0,limit);
}

export function performanceView(snapshot) {
  const goal=snapshot?.breakout?.goal||{},today=snapshot?.breakout?.pnl_today||{};
  const equity=num(snapshot?.account?.equity),last=num(snapshot?.account?.last_equity);
  const accountToday=equity!==null&&last!==null?equity-last:null;
  const trades=recentTrades(snapshot);
  let total=num(goal.trading_pnl_since_start);
  if(total===null){
    const known=trades.map(trade=>trade.pnl).filter(value=>value!==null);
    if(known.length)total=known.reduce((sum,value)=>sum+value,0);
  }
  const realized=num(today.realized),unrealized=num(today.unrealized);
  const todayPnl=realized!==null||unrealized!==null?(realized||0)+(unrealized||0):accountToday;
  const closedToday=(Array.isArray(snapshot?.breakout?.trades_today)?snapshot.breakout.trades_today:[])
    .filter(trade=>trade?.realized_pl!=null||finished(trade?.stage)).length;
  const hasBreakout=Array.isArray(snapshot?.breakout?.trades_today)||realized!==null;
  return {
    total:total===null?'—':signed(total),
    totalTone:toneOf(total),
    today:todayPnl===null?'—':signed(todayPnl),
    todayTone:toneOf(todayPnl),
    breakout:hasBreakout?`${closedToday} closed trade${closedToday===1?'':'s'} today · realized ${signed(realized)}`:'',
    trades,
  };
}

export function positionMarkup(view) {
  if(!view?.open)return `<p class="overview-flat">In cash — no open trade</p>`;
  const qty=view.qty===null?'—':`${shares(view.qty)} shares`;
  const value=view.value===null?'':` · ${money(view.value)}`;
  return `<div class="overview-position" data-tone="${toneOf(view.pnl)}">
    <p class="overview-symbol"><strong>${esc(view.symbol)}</strong>${view.side?` <span class="pill">${esc(view.side)}</span>`:''}</p>
    <p class="overview-size">${esc(qty)}${esc(value)}</p>
    <div class="overview-metrics">
      <div><span>Entry</span><b>${esc(price(view.entry))}</b></div>
      <div><span>Live P&amp;L</span><b class="overview-pnl">${esc(signed(view.pnl))}</b><em>${esc(signedPct(view.pct))}</em></div>
    </div>
  </div>`;
}

export function performanceMarkup(view) {
  const trades=view?.trades||[];
  const list=trades.length?`<ul class="overview-trades">${trades.map(trade=>`<li>
      <span class="overview-trade-date">${esc(dayLabel(trade.at))}</span>
      <strong>${esc(trade.symbol)}</strong>
      <span class="overview-trade-result" data-tone="${toneOf(trade.pnl)}">${esc(signed(trade.pnl))} <em>${esc(signedPct(trade.pct))}</em></span>
    </li>`).join('')}</ul>`:'<p class="overview-flat">No closed trades yet.</p>';
  return `<div class="overview-metrics">
      <div><span>Total P&amp;L</span><b class="overview-pnl" data-tone="${esc(view.totalTone)}">${esc(view.total)}</b></div>
      <div><span>Today</span><b data-tone="${esc(view.todayTone)}">${esc(view.today)}</b></div>
    </div>
    ${view.breakout?`<p class="help">${esc(view.breakout)}</p>`:''}
    <h3 class="overview-trades-title">Recent closed trades</h3>
    ${list}`;
}
