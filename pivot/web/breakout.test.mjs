import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {breakoutView,breakoutMarkup,breakoutStatus,goalView,blockerText} from './breakout.mjs';

// A /api/breakout payload as pivot/breakout_engine.py sends it.
const payload=(extra={})=>({engine:'same-day-breakout',phase:'holding',live:true,message:'Holding TQQQ.',
  config:{schedule:'reference',shorts_enabled:true},decision_times_et:['10:30','11:30','12:30','13:30','14:30','15:30'],
  next_decision_at:'2026-04-15T12:30:00-04:00',
  levels:{open:400,prev_close:399,latest:{close:402.5,ub:401.6,lb:397.4,vwap:401.1,sigma:0.004},bars:24},
  last_decision:{id:'d1',decided_at:'2026-04-15T11:30:04-04:00',action:'enter_long',reason:null,outcome:{result:'submitted',trade_id:'t1',notional:'100.00',symbol:'TQQQ',at:'2026-04-15T11:30:05-04:00'}},
  position:{symbol:'TQQQ',qty:'19.999',market_value:'1010.00',unrealized_pl:'10.05'},
  trade:{side:'long',entry_price:'50.00'},
  trades_today:[{symbol:'TQQQ',side:'long',stage:'done',realized_pl:'-3.20',reason:'signal_exit'}],
  pnl_today:{realized:'-3.20'},entries_blocked_by:[],incidents_today:[],
  goal:{target:'1000.00',equity:'250.00',progress_pct:'25.0',net_deposits_since_start:'100.00',trading_pnl_since_start:'50.00'},...extra});

test('goal progress reads "$X of $1,000"',()=>{
  const goal=goalView(payload().goal);
  assert.equal(goal.label,'$250.00 of $1,000');assert.equal(goal.pct,25);assert.equal(goal.trading,'+$50.00');assert.equal(goal.deposits,'$100.00');
  assert.equal(goalView({target:'1000.00',equity:'1500',progress_pct:null,trading_pnl_since_start:'-5'}).pct,100);
  assert.equal(goalView({target:'1000.00',equity:null,net_deposits_since_start:null}).deposits,'unknown');
  const html=breakoutMarkup(payload());
  assert.match(html,/\$250\.00 of \$1,000/);
  assert.match(html,/role="progressbar"[^>]*aria-valuenow="25\.0"><span style="width:25\.0%">/);
});

test('the card shows schedule, levels, position, safety stop and today',()=>{
  const view=breakoutView(payload());
  assert.equal(view.phase,'Holding');assert.equal(view.times,'10:30 · 11:30 · 12:30 · 13:30 · 14:30 · 15:30');
  assert.equal(view.next,'12:30 PM ET');assert.equal(view.levels.ub,'401.60');assert.equal(view.levels.sigma,'0.40%');
  assert.equal(view.position.stop,'$46.00');assert.equal(view.position.side,'Long via TQQQ');
  assert.equal(view.decision.at,'11:30 AM ET');assert.equal(view.pnlToday,'−$3.20');
  const html=breakoutMarkup(payload());
  for(const words of ['Same-Day Breakout','TQQQ long / SQQQ short','safety stop $46.00','Upper band','Lower band','VWAP','1 trade','flat by 3:55 PM ET'])
    assert.ok(html.includes(words),words);
  assert.ok(!breakoutMarkup(payload({config:{shorts_enabled:false}})).includes('SQQQ short'));
});

test('decision outcomes and the next lines are worded, never printed as objects',()=>{
  const html=breakoutMarkup(payload());
  assert.match(html,/buy TQQQ \(QQQ is breaking up\) · order sent/);assert.doesNotMatch(html,/\[object|enter_long|signal_exit/);
  const decision=outcome=>breakoutView(payload({last_decision:{decided_at:'2026-04-15T11:30:04-04:00',action:'enter_short',outcome}})).decision.outcome;
  assert.equal(decision({result:'blocked',blockers:['live_off','daily_loss_stop']}),'not bought: Live money is Off; Down 8% today: no more entries');
  assert.equal(decision({result:'signal_exit'}),'back inside the range');assert.equal(decision(null),'');
  const flat=payload({position:null,next_levels:{at:'2026-04-15T12:30:00-04:00',ub:675.73,lb:661.72}});
  assert.match(breakoutMarkup(flat),/At 12:30 PM ET: above 675\.73 buys TQQQ, below 661\.72 buys SQQQ, in between stays out/);
  assert.doesNotMatch(breakoutMarkup({...flat,position:payload().position}),/in between stays out/);
});

test('the status line speaks for the engine and never hides a silent or failing one',()=>{
  const now=Date.parse('2026-04-15T16:00:00Z'),b=payload({last_tick_at:'2026-04-15T15:59:58Z'});
  assert.deepEqual(breakoutStatus(b,{now,liveOn:true}),{ok:true,title:'Live money on · Same-Day Breakout',text:'It buys and sells by itself at the check times above.',at:b.last_tick_at});
  assert.equal(breakoutStatus(b,{now,liveOn:false}).ok,false);
  assert.match(breakoutStatus({...b,entries_blocked_by:['incident_today']},{now,liveOn:true}).text,/^New entries blocked: An incident today/);
  assert.match(breakoutStatus(b,{now:now+121000,liveOn:true}).title,/not checking in/);
  assert.match(breakoutStatus({...b,last_tick_at:null},{now,liveOn:true}).title,/not checking in/);
  assert.equal(breakoutStatus({...b,last_error:'alpaca: HTTP 500'},{now,liveOn:true}).text,'alpaca: HTTP 500');
  assert.equal(breakoutStatus(null),null);
});

test('a decision from an earlier day carries its date',()=>{
  const old={day:'2026-04-14',decided_at:'2026-04-14T15:30:04-04:00',action:'none'};
  assert.equal(breakoutView(payload({day:'2026-04-15',last_decision:old})).decision.at,'Tue, Apr 14, 3:30 PM ET');
  assert.equal(breakoutView(payload({day:'2026-04-14',last_decision:old})).decision.at,'3:30 PM ET');
});

test('blockers and incidents are spelled out and escaped',()=>{
  const html=breakoutMarkup(payload({live:false,entries_blocked_by:['live_off','incident_today:partial_fill'],
    incidents_today:[{kind:'partial_fill',detail:{message:'<b>half</b>'}}]}));
  assert.match(html,/Live off/);assert.match(html,/Live money is Off; An incident today stops new entries/);
  assert.match(html,/Incident: partial_fill: &lt;b&gt;half&lt;\/b&gt;/);
  assert.equal(blockerText('something_new'),'something new');
});

test('missing data renders a waiting card, never throws',()=>{
  assert.match(breakoutMarkup(null),/Waiting for the Same-Day Breakout engine/);
  const html=breakoutMarkup({phase:'idle'});
  assert.match(html,/No position/);assert.match(html,/Levels appear after/);assert.match(html,/— of \$1,000/);
});

test('an active broker outage shows the retry banner and the failure time',()=>{
  const html=breakoutMarkup(payload({phase:'market_closed',
    message:'Broker unavailable; retrying. No orders are sent without fresh broker state.',
    last_error:'alpaca: connection unavailable',
    last_broker_read_failure_at:'2026-12-28T21:01:05+00:00'}));
  assert.match(html,/Broker unavailable; retrying/);
  assert.match(html,/Last broker read failure 4:01 PM ET/);
});

test('a recovered broker blip stays visible without the outage banner',()=>{
  const html=breakoutMarkup(payload({phase:'market_closed',live:true,
    message:'No open trade. Waiting for the next decision time.',
    last_error:null,last_broker_read_failure_at:'2026-12-28T21:01:05+00:00'}));
  assert.doesNotMatch(html,/Broker unavailable/);
  assert.match(html,/No open trade. Waiting for the next decision time/);
  assert.match(html,/Last broker read failure 4:01 PM ET/);
  assert.equal(breakoutView(payload()).lastBrokerFailure,null);
});

test('the card is on the page and wired to the snapshot',async()=>{
  const html=await readFile(new URL('./index.html',import.meta.url),'utf8');
  const app=await readFile(new URL('./app.js',import.meta.url),'utf8');
  assert.match(html,/<section id="breakout-card" class="card breakout-card" aria-labelledby="breakout-title"/);
  assert.ok(html.indexOf('id="breakout-card"')<html.indexOf('id="socrates-readiness"'),'the active engine comes first');
  assert.match(app,/breakoutMarkup\(s\.breakout\)/);
});
