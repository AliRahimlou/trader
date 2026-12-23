// Daily scorecard card: display only. It words the saved comparison from GET /api/scorecard
// (pivot/scorecard.py): what the bot did each day against what its rules called for.
import {money, escape as esc} from './model.mjs';

const GRADES={good:['green','On plan'],check:['amber','Look closer'],problem:['red','Problem'],off:['amber','Live was off'],
  closed:['','Half day'],no_data:['','Not scored']};
const num=value=>typeof value==='number'&&Number.isFinite(value)?value:null;
const signed=value=>{const n=num(value);if(n===null)return '—';const r=Math.round(n*100)/100;return (r<0?'−':r>0?'+':'')+money(Math.abs(r));};
const percent=(value,digits=0)=>num(value)===null?'—':`${(value*100).toFixed(digits)}%`;
const plural=(n,word)=>`${n} ${word}${n===1?'':'s'}`;
const dayText=day=>{const at=Date.parse(`${day}T12:00:00Z`);
  return Number.isFinite(at)?new Intl.DateTimeFormat('en-US',{timeZone:'UTC',weekday:'short',month:'short',day:'numeric'}).format(at):String(day);};
const timeText=clock=>{const [h,m]=String(clock||'').split(':').map(Number);
  return Number.isInteger(h)&&Number.isInteger(m)?`${h%12||12}:${String(m).padStart(2,'0')} ${h<12?'AM':'PM'}`:'';};

export function slipText(value) {
  const n=num(value);if(n===null)return 'not enough fills yet';
  const size=Math.abs(n*100).toFixed(2);
  return size==='0.00'?'even with the expected price':`${size}% ${n>0?'worse':'better'} than expected`;
}

export function verdict(summary) {
  const grades=summary?.grades||{},days=num(summary?.days)||0;
  if(!days)return {tone:'',text:'No full trading day has been scored yet.'};
  if(grades.problem)return {tone:'red',text:`${plural(grades.problem,'day')} had a problem. The notes below say what happened.`};
  if(grades.check||grades.off)return {tone:'amber',text:'The bot is working, but some days differed from the rules. See the notes below.'};
  return {tone:'green',text:'The bot is doing what its rules say. Every scored day matched.'};
}

export function scorecardView(card) {
  if(!card||typeof card!=='object')return null;
  const s=card.summary||{},trades=num(s.trades)||0;
  return {
    waiting:card.status!=='available',unavailable:card.status==='unavailable',error:typeof card.error==='string'?card.error:'',
    verdict:verdict(s),days:num(s.days)||0,since:s.from?dayText(s.from):'',
    live:signed(s.live_pnl),expected:signed(s.expected_pnl),
    wins:trades?`${s.wins} of ${trades}`:'0 of 0',expectedWins:percent(s.expected_win_rate),
    decisions:`${num(s.decisions_agree)??0} of ${num(s.decisions_expected)??0}`,slip:slipText(s.average_slip),
    sample:s.enough_trades?'':`${plural(trades,'trade')} so far. Below about ${num(s.judge_after_trades)??30} trades, profit or loss is mostly luck; this card shows whether the bot works, not yet whether the strategy does.`,
    rows:(Array.isArray(card.days)?card.days:[]).map(day=>{
      const [tone,label]=GRADES[day.grade]||['',String(day.grade||'')];
      return {day:dayText(day.day),tone,label,live:signed(day.live_pnl),expected:signed(day.expected_pnl),
        notes:(Array.isArray(day.notes)?day.notes:[]).filter(note=>typeof note==='string'),
        trades:(Array.isArray(day.trades)?day.trades:[]).map(t=>`${t.symbol||'Trade'}${t.time?` ${timeText(t.time)}`:''}${t.status==='missed'?' (missed)':t.status==='extra'?' (not in the rules)':''}`)};
    }),
  };
}

export function scorecardMarkup(card) {
  const v=scorecardView(card),title='<h2 id="scorecard-title">Daily scorecard</h2>';
  if(!v)return `${title}<p class="help">Waiting for the scorecard.</p>`;
  const error=v.error?`<p class="help">${esc(v.error)}</p>`:'';
  if(v.unavailable)return `${title}${error}`;
  if(v.waiting)return `${title}<p class="help">The first score appears about 20 minutes after the next market close.</p>${error}`;
  const cell=(label,value,note)=>`<div><span class="muted">${esc(label)}</span><strong>${esc(value)}</strong><small class="muted">${esc(note)}</small></div>`;
  return `<div class="section-heading">${title}<span class="muted">${esc(plural(v.days,'trading day'))}${v.since?` since ${esc(v.since)}`:''}</span></div>
<p class="scorecard-verdict" data-tone="${v.verdict.tone}">${esc(v.verdict.text)}</p>
<div class="scorecard-numbers">${cell('Real result',v.live,'from Alpaca fills')}${cell('Rules on paper',v.expected,'same trades at market prices')}${cell('Winning trades',v.wins,`about ${v.expectedWins} is normal`)}${cell('Decisions matching',v.decisions,'against full-market prices')}</div>
<p class="help">Fills were ${esc(v.slip)}, on average.</p>
${v.sample?`<p class="help">${esc(v.sample)}</p>`:''}${error}
<details class="evidence"><summary>Day by day</summary><div class="scorecard-days">${v.rows.map(row=>`<article><div class="section-heading"><strong>${esc(row.day)}</strong><span class="pill ${row.tone}">${esc(row.label)}</span></div>
<p>Real ${esc(row.live)} · rules ${esc(row.expected)}${row.trades.length?` · ${row.trades.map(esc).join(', ')}`:' · no trade'}</p>
${row.notes.map(note=>`<p class="muted">${esc(note)}</p>`).join('')}</article>`).join('')}</div></details>
<p class="help">Before fees. Scored once a day after the close. It cannot place or change a trade.</p>`;
}
