import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {scorecardView,scorecardMarkup,slipText,verdict} from './scorecard.mjs';

// A /api/scorecard payload as pivot/scorecard.py sends it.
const card=(extra={},summary={})=>({status:'available',version:1,error:null,
  summary:{days:9,from:'2026-12-10',to:'2026-12-22',grades:{good:9},trades:6,wins:3,win_rate:.5,expected_win_rate:.45,live_pnl:2.40,expected_pnl:2.10,
    average_slip:-0.000256,cost_assumption:.0003,decisions_made:54,decisions_expected:54,decisions_agree:54,judge_after_trades:30,enough_trades:false,...summary},
  days:[{day:'2026-12-22',grade:'good',live_pnl:-1.1049,expected_pnl:-1.05,notes:['Every decision was made and every trade matched the rules.'],
    trades:[{status:'matched',symbol:'SQQQ',time:'12:30'}]}],...extra});

test('the card compares the real result with the rules and is honest about small samples',()=>{
  const html=scorecardMarkup(card());
  for(const words of ['9 trading days since Thu, Dec 10','Every scored day matched','+$2.40','+$2.10','3 of 6','about 45% is normal','54 of 54','0.03% better than expected',
    '6 trades so far','mostly luck','Tue, Dec 22','On plan','Real −$1.10','SQQQ 12:30 PM','cannot place or change a trade'])assert.ok(html.includes(words),words);
  assert.doesNotMatch(scorecardMarkup(card({},{enough_trades:true,trades:40})),/mostly luck/);
});

test('problems outrank everything else and are explained',()=>{
  assert.equal(verdict({days:3,grades:{good:1,check:1,problem:1}}).tone,'red');
  assert.equal(verdict({days:2,grades:{good:1,off:1}}).tone,'amber');assert.match(verdict({days:0}).text,/No full trading day/);
  const html=scorecardMarkup(card({days:[{day:'2026-12-23',grade:'problem',live_pnl:0,expected_pnl:2,notes:['No decision at <b>10:30</b> ET.'],
    trades:[{status:'missed',symbol:'TQQQ',time:'10:30'},{status:'extra',symbol:'SQQQ',time:null}]}]}));
  assert.match(html,/pill red">Problem/);assert.match(html,/TQQQ 10:30 AM \(missed\), SQQQ \(not in the rules\)/);
  assert.match(html,/&lt;b&gt;10:30/);
});

test('waiting, unavailable and odd payloads never throw or invent numbers',()=>{
  assert.match(scorecardMarkup(null),/Waiting/);
  assert.match(scorecardMarkup({status:'waiting',error:'Trying again soon.',summary:{},days:[]}),/20 minutes after[^]*Trying again soon/);
  assert.match(scorecardMarkup({status:'unavailable',error:'Not available.',summary:null,days:[]}),/Not available/);
  const view=scorecardView({status:'available',summary:{live_pnl:'x'},days:[{day:'bad'}]});
  assert.equal(view.live,'—');assert.equal(view.rows[0].notes.length,0);
  assert.equal(slipText(null),'not enough fills yet');assert.equal(slipText(0.002),'0.20% worse than expected');assert.equal(slipText(0.00001),'even with the expected price');
});

test('the card is on the page and only ever reads',async()=>{
  const html=await readFile(new URL('./index.html',import.meta.url),'utf8'),app=await readFile(new URL('./app.js',import.meta.url),'utf8');
  assert.ok(html.indexOf('id="breakout-card"')<html.indexOf('id="scorecard"')&&html.indexOf('id="scorecard"')<html.indexOf('id="socrates-readiness"'));
  const at=app.indexOf("new URL('scorecard',api)");assert.ok(at>0);
  assert.doesNotMatch(app.slice(at,at+120),/method|X-Pivot-Intent|body/);
});
