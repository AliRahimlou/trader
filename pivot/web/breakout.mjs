// Same-Day Breakout card: display only. It renders snapshot.breakout (GET /api/breakout);
// nothing here can place, change or cancel an order.
import {money, escape as esc} from './model.mjs';

const PHASES={idle:'Watching',entry_pending:'Buying',holding:'Holding',exit_pending:'Selling',
  done_for_day:'Done for today',market_closed:'Market closed',adopted:'Managing a position found at the broker'};
const BLOCKERS={live_off:'Live money is Off',account_identity_mismatch:'A different Alpaca account is connected',
  account_mode:'The account is not the live account',account_not_ready:'The account is not ready to trade',
  pattern_day_trader_flag:'Alpaca flags this account as a pattern day trader',shorts_disabled:'Short side (SQQQ) is turned off',
  trade_active:'A trade is already open',account_not_flat:'The account holds another position',
  foreign_exposure:'The account holds something this app did not buy',reconciliation_mismatch:'Broker and app records disagree',
  incident_today:'An incident today stops new entries until tomorrow',daily_loss_stop:'Down 8% today: no more entries',
  market_closed:'Market closed',after_entry_cutoff:'Past the last entry time',clock_unavailable:'Market clock unavailable',
  decision_stale:'Decision too old to act on',entry_hold:'App update in progress'};
const ACTIONS={enter_long:'buy TQQQ (QQQ is breaking up)',enter_short:'buy SQQQ (QQQ is breaking down)',exit:'sell',
  flip_to_long:'switch to TQQQ',flip_to_short:'switch to SQQQ',hold:'keep holding',none:'stay out',skip:'no decision'};
const REASONS={signal_exit:'back inside the range',signal_flip:'broke out the other way',flatten_1555:'sold at end of day',
  catastrophic_stop:'8% safety stop'};
const plainReason=code=>code?REASONS[code]||String(code).replace(/_/g,' '):'';
// The engine saves {result, blockers, trade_id, …}; only the result and blockers are for reading.
const outcomeText=outcome=>{
  if(!outcome||typeof outcome!=='object')return typeof outcome==='string'?outcome.replace(/_/g,' '):'';
  if(outcome.result==='blocked')return `not bought: ${(outcome.blockers||[]).map(blockerText).join('; ')||'blocked'}`;
  return {submitted:'order sent',exit_requested:'sell order sent'}[outcome.result]||plainReason(outcome.result);
};
const num=value=>value===null||value===undefined||value===''?null:Number(value);
const fixed=(value,digits=2)=>Number.isFinite(num(value))?num(value).toFixed(digits):'—';
const signed=value=>{const n=num(value);if(!Number.isFinite(n))return '—';return (n<0?'−':'+')+money(Math.abs(n));};
const etTime=iso=>{const at=Date.parse(iso);if(!Number.isFinite(at))return null;
  return new Intl.DateTimeFormat('en-US',{timeZone:'America/New_York',hour:'numeric',minute:'2-digit'}).format(at)+' ET';};
const dayText=day=>{const at=Date.parse(`${day}T12:00:00Z`);
  return Number.isFinite(at)?new Intl.DateTimeFormat('en-US',{timeZone:'UTC',weekday:'short',month:'short',day:'numeric'}).format(at):String(day);};
export const blockerText=code=>BLOCKERS[String(code).split(':')[0]]||String(code).replace(/_/g,' ');

export function goalView(goal) {
  const target=num(goal?.target)||1000,equity=num(goal?.equity);
  const pct=Number.isFinite(num(goal?.progress_pct))?Math.max(0,Math.min(100,num(goal.progress_pct))):Number.isFinite(equity)?Math.max(0,Math.min(100,equity/target*100)):0;
  const deposits=num(goal?.net_deposits_since_start);
  return {label:`${Number.isFinite(equity)?money(equity):'—'} of ${money(target).replace(/\.00$/,'')}`,pct,
    pctText:`${pct.toFixed(1)}%`,trading:signed(goal?.trading_pnl_since_start),
    deposits:Number.isFinite(deposits)?money(deposits):'unknown',known:Number.isFinite(equity)};
}

export function breakoutView(b) {
  if(!b||typeof b!=='object')return null;
  const latest=b.levels?.latest||{},position=b.position,decision=b.last_decision;
  const side=s=>s==='long'?'Long via TQQQ':s==='short'?'Short via SQQQ':'Flat';
  return {
    phase:PHASES[b.phase]||String(b.phase||'Checking'),live:b.live===true,message:b.message||b.last_error||'',
    lastBrokerFailure:etTime(b.last_broker_read_failure_at),
    times:(b.decision_times_et||[]).join(' · '),next:etTime(b.next_decision_at),
    shorts:b.config?.shorts_enabled!==false,schedule:b.config?.schedule||'reference',
    levels:b.levels?{ub:fixed(latest.ub),lb:fixed(latest.lb),vwap:fixed(latest.vwap),close:fixed(latest.close),
      open:fixed(b.levels.open),prevClose:fixed(b.levels.prev_close),sigma:Number.isFinite(num(latest.sigma))?`${(num(latest.sigma)*100).toFixed(2)}%`:'—'}:null,
    position:position?{symbol:position.symbol,qty:position.qty,value:money(position.market_value),pnl:signed(position.unrealized_pl),
      stop:b.trade?.entry_price?money(num(b.trade.entry_price)*0.92):null,side:side(b.trade?.side)}:null,
    decision:decision?{at:(b.day&&decision.day&&decision.day!==b.day?`${dayText(decision.day)}, `:'')+(etTime(decision.decided_at)||''),action:decision.action||'',reason:decision.reason||'',
      text:ACTIONS[decision.action]||String(decision.action||'').replace(/_/g,' '),outcome:outcomeText(decision.outcome)}:null,
    nextLevels:b.next_levels?{at:etTime(b.next_levels.at),ub:fixed(b.next_levels.ub),lb:fixed(b.next_levels.lb)}:null,
    trades:(b.trades_today||[]).map(t=>({symbol:t.symbol,side:side(t.side),stage:t.stage,pnl:t.realized_pl==null?'open':signed(t.realized_pl),
      reason:plainReason(t.reason)})),
    pnlToday:signed(b.pnl_today?.realized),
    blockers:(b.entries_blocked_by||[]).map(blockerText),
    incidents:(b.incidents_today||[]).map(i=>i.kind+(i.detail?.message||i.detail?.reason?`: ${i.detail.message||i.detail.reason}`:'')),
    goal:goalView(b.goal),
  };
}

// The one-line status under the account, about the engine that trades. The engine checks in
// every few seconds; two silent minutes mean entries and exits are not being watched.
export const ENGINE_SILENT_SECONDS=120;
export function breakoutStatus(b,{now=Date.now(),liveOn=false}={}) {
  const v=breakoutView(b);if(!v)return null;
  const tick=Date.parse(b.last_tick_at),silent=!Number.isFinite(tick)||now-tick>ENGINE_SILENT_SECONDS*1000;
  if(silent)return {ok:false,title:'The trading engine is not checking in',text:'Nothing is being bought or sold by the app right now. Check Alpaca if a trade is open.',at:b.last_tick_at};
  if(b.last_error)return {ok:false,title:'The trading engine needs attention',text:String(b.last_error),at:b.last_tick_at};
  return {ok:liveOn,title:`Live money ${liveOn?'on':'off'} · Same-Day Breakout`,at:b.last_tick_at,
    text:v.blockers.length?`New entries blocked: ${v.blockers.join('; ')}.`:liveOn?'It buys and sells by itself at the check times above.':'Turn Live money on to allow new trades. An open trade keeps its exits.'};
}

export function breakoutMarkup(b) {
  const v=breakoutView(b);if(!v)return '<p class="muted">Waiting for the Same-Day Breakout engine…</p>';
  const row=(label,value)=>`<div><span class="muted">${esc(label)}</span><strong>${esc(value)}</strong></div>`;
  return `<div class="section-heading"><h2 id="breakout-title">Same-Day Breakout</h2><span class="pill ${v.live?'green':'amber'}">${v.live?'Live':'Live off'} · ${esc(v.phase)}</span></div>
<p class="help">QQQ 5-minute signal · TQQQ long${v.shorts?' / SQQQ short':''} · decisions ${esc(v.times||'—')}${v.next?` · next ${esc(v.next)}`:''} · flat by 3:55 PM ET.</p>
${v.message?`<p class="help" role="status">${esc(v.message)}</p>`:''}
${v.lastBrokerFailure?`<p class="muted">Last broker read failure ${esc(v.lastBrokerFailure)}</p>`:''}
<div class="breakout-goal"><div class="section-heading"><strong>${esc(v.goal.label)}</strong><span class="muted">${esc(v.goal.pctText)}</span></div>
<div class="goal-bar" role="progressbar" aria-label="Progress toward $1,000" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${v.goal.pct.toFixed(1)}"><span style="width:${v.goal.pct.toFixed(1)}%"></span></div>
<p class="muted">Trading P&amp;L since start ${esc(v.goal.trading)} · net deposits ${esc(v.goal.deposits)} · display only</p></div>
${v.levels?`<div class="breakout-levels">${row('QQQ close',v.levels.close)}${row('Upper band',v.levels.ub)}${row('Lower band',v.levels.lb)}${row('VWAP',v.levels.vwap)}${row('Open',v.levels.open)}${row('Prev close',v.levels.prevClose)}${row('Sigma',v.levels.sigma)}</div>`:'<p class="muted">Levels appear after the first completed bar of a full session.</p>'}
${v.nextLevels&&!v.position?`<p class="help">At ${esc(v.nextLevels.at)}: above ${esc(v.nextLevels.ub)} buys TQQQ, below ${esc(v.nextLevels.lb)} buys SQQQ, in between stays out.</p>`:''}
${v.position?`<p class="help"><strong>${esc(v.position.side)}:</strong> ${esc(v.position.qty)} ${esc(v.position.symbol)} · ${esc(v.position.value)} · ${esc(v.position.pnl)}${v.position.stop?` · safety stop ${esc(v.position.stop)}`:''}</p>`:'<p class="help">No position.</p>'}
${v.decision?`<p class="help">Last decision ${esc(v.decision.at)}: ${esc(v.decision.text)}${v.decision.reason&&v.decision.reason!=='no change'?` (${esc(v.decision.reason)})`:''}${v.decision.outcome?` · ${esc(v.decision.outcome)}`:''}</p>`:''}
<p class="help">Today: ${v.trades.length} trade${v.trades.length===1?'':'s'} · realized ${esc(v.pnlToday)}</p>
${v.trades.map(t=>`<p class="muted">${esc(t.side)} ${esc(t.symbol)} · ${esc(t.stage)} · ${esc(t.pnl)}${t.reason?` · ${esc(t.reason)}`:''}</p>`).join('')}
${v.blockers.length?`<p class="notice warning">New entries blocked: ${v.blockers.map(esc).join('; ')}</p>`:''}
${v.incidents.map(i=>`<p class="notice warning">Incident: ${esc(i)}</p>`).join('')}`;
}
