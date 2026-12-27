import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {balanceView,positionView,positionMarkup,performanceView,performanceMarkup,recentTrades} from './overview.mjs';

const holding={
  account:{equity:'250.00',last_equity:'240.00',cash:'10.00',buying_power:'10.00',mode:'live'},
  breakout:{
    position:{symbol:'TQQQ',qty:'4',avg_entry_price:'50.00',market_value:'210.00',unrealized_pl:'10.00',unrealized_plpc:'0.05'},
    trade:{side:'long',entry_price:'50.00'},
    trades_today:[{symbol:'SQQQ',side:'short',stage:'done',filled_qty:'2',entry_price:'20.00',exit_price:'19.00',realized_pl:'2.00',completed_at:'2026-04-15T16:00:00-04:00'}],
    pnl_today:{realized:'2.00',unrealized:'10.00'},
    goal:{trading_pnl_since_start:'-6.59'},
  },
};

test('balance reads equity and today\'s dollar and percent change',()=>{
  const view=balanceView(holding);
  assert.equal(view.equity,'$250.00');
  assert.equal(view.change,'+$10.00 today');
  assert.equal(view.pct,'+4.17%');
  assert.equal(view.tone,'up');
  assert.equal(balanceView({}).equity,'—');
});

test('an open breakout position is the current holding, with live P&L',()=>{
  const view=positionView(holding);
  assert.equal(view.open,true);assert.equal(view.symbol,'TQQQ');assert.equal(view.side,'Long');
  assert.equal(view.entry,50);assert.equal(view.pnl,10);assert.equal(view.pct,5);
  const html=positionMarkup(view);
  for(const words of ['TQQQ','4 shares','$210.00','$50.00','+$10.00','+5.00%'])assert.ok(html.includes(words),words);
});

test('a flat account shows the calm cash state',()=>{
  const view=positionView({account:{equity:'93.41'},breakout:{position:null},positions:[]});
  assert.equal(view.open,false);
  assert.match(positionMarkup(view),/In cash — no open trade/);
});

test('performance summarizes total P&L and recent closed trades',()=>{
  const view=performanceView({...holding,trade_results:[{symbol:'QQQ',gross_pnl:'0.07',status:'verified_gross',completed_at:'2026-12-08T17:42:00Z'}]});
  assert.equal(view.total,'−$6.59');assert.equal(view.today,'+$12.00');
  assert.match(view.breakout,/1 closed trade today/);
  const html=performanceMarkup(view);
  for(const words of ['Total P&amp;L','−$6.59','+$12.00','SQQQ','+$2.00','QQQ','+$0.07'])assert.ok(html.includes(words),words);
  assert.equal(recentTrades({}).length,0);
  assert.match(performanceMarkup(performanceView({})),/No closed trades yet/);
  const fallback=performanceView({account:{equity:'92.14',last_equity:'91.80'},trade_results:[
    {symbol:'QQQ',gross_pnl:'0.07',status:'verified_gross',completed_at:'2026-12-08T17:42:00Z'}]});
  assert.equal(fallback.today,'+$0.34');assert.equal(fallback.total,'+$0.07');assert.equal(fallback.breakout,'');
});

test('overview helpers escape symbols and never invent a profit figure',()=>{
  const html=positionMarkup(positionView({breakout:{position:{symbol:'<TQQQ>',qty:'1',market_value:'10',unrealized_pl:null},trade:{side:'long',entry_price:'10'}}}));
  assert.match(html,/&lt;TQQQ&gt;/);assert.doesNotMatch(html,/<TQQQ>/);
  assert.match(html,/Live P&amp;L<\/span><b class="overview-pnl">—/);
});

test('the page wires the overview cards and keeps Live confirmation',async()=>{
  const html=await readFile(new URL('./index.html',import.meta.url),'utf8');
  const app=await readFile(new URL('./app.js',import.meta.url),'utf8');
  assert.match(html,/id="overview-balance"/);assert.match(html,/id="overview-position"/);assert.match(html,/id="overview-performance"/);
  assert.match(html,/id="live-dialog"/);assert.match(html,/id="confirm-live"/);
  assert.match(app,/positionMarkup\(positionView/);assert.match(app,/performanceMarkup\(performanceView/);
  assert.match(app,/new URL\('live',api\)/);
});
