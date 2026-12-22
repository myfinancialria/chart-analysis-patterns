"""HTML / CSS / JS for the dashboard's "Support & discount zones" view.

Kept apart from build_site.py's f-string template so the braces stay readable.
Data comes from docs/zones.json (written by build_site.py from zones.scan_zones).
"""

CSS = """
.views{margin:14px 0 4px;display:flex;flex-wrap:wrap;gap:6px;border-bottom:2px solid var(--line)}
.view{font:inherit;font-weight:700;font-size:14.5px;color:var(--mut);background:none;border:0;
  border-bottom:3px solid transparent;margin-bottom:-2px;padding:9px 12px;cursor:pointer}
.view[aria-selected=true]{color:var(--fg);border-bottom-color:var(--fg)}
.view b{margin-left:5px;color:#15803d}
body.zones .pv{display:none!important} body:not(.zones) .zv{display:none!important}
.zhelp{color:#374151;font-size:13px;max-width:900px;margin:10px 0 0}
.zchart{display:block;width:100%;height:auto;background:#fff}
.pill{display:inline-block;font-size:11px;font-weight:700;padding:2px 8px;border-radius:999px;
  white-space:nowrap;background:#eef2f7;color:#475569}
.pill.Discount{background:#dcfce7;color:#166534} .pill.Premium{background:#fee2e2;color:#991b1b}
.pill.sup{background:#166534;color:#fff} .pill.res{background:#991b1b;color:#fff}
.gauge{position:relative;height:8px;border-radius:4px;margin:12px 0 4px;
  background:linear-gradient(90deg,#86efac 0 45%,#e5e7eb 45% 55%,#fca5a5 55%)}
.gauge i{position:absolute;top:-3px;width:4px;height:14px;margin-left:-2px;background:#111827;border-radius:2px}
.gl{display:flex;justify-content:space-between;font-size:11px;color:var(--mut)}
.zr{display:flex;justify-content:space-between;gap:10px;font-size:12.5px;padding:3px 0;color:var(--mut)}
.zr b{color:var(--fg);font-variant-numeric:tabular-nums}
.zline{font-size:12px;color:var(--mut);margin-top:8px;padding-top:8px;border-top:1px solid var(--line)}
.zline b{color:var(--fg)}
.tw{overflow-x:auto;margin:14px 0;border:1px solid var(--line);border-radius:10px}
.zt{border-collapse:collapse;width:100%;font-size:13px}
.zt th,.zt td{padding:8px 11px;text-align:right;white-space:nowrap;border-bottom:1px solid var(--line);
  font-variant-numeric:tabular-nums}
.zt th{background:var(--soft);color:var(--mut);font-size:12px}
.zt th:first-child,.zt td:first-child{text-align:left}
.zt tr:last-child td{border-bottom:0} .zt small{color:var(--mut);display:block}
"""

HEADER = """
  <div class="views" role="tablist">
    <button class="view" role="tab" data-view="patterns" aria-selected="true">Chart patterns</button>
    <button class="view" role="tab" data-view="zones" aria-selected="false">Support &amp; discount zones<b id="zcount"></b></button>
  </div>
  <div class="zv">
    <p class="zhelp"><b>Strong zone</b>: a price band where the stock turned at least 4 separate
      times in the past year and, on average, bounced clearly. <b>Discount</b>: the close is in the lower 45% of its 6-month
      high–low range; <b>premium</b> is the upper 45%. Zones as of <b id="zasof">—</b>, updated
      after each trading day.</p>
    <div class="ftabs" id="ztabs"></div>
  </div>
"""

BODY = """
<div class="bar zv">
  <input id="zq" aria-label="Search symbol or sector" placeholder="Search symbol / sector…" style="flex:1;min-width:180px">
  <select id="zsort" aria-label="Sort zones">
    <option value="strength">Sort: strongest zone</option>
    <option value="pos">Sort: deepest discount</option>
    <option value="prem">Sort: highest premium</option>
    <option value="symbol">Sort: symbol</option>
  </select>
</div>
<div class="catwrap zv" id="zones"><p class="empty">Loading zones…</p></div>
"""

JS = r"""
(function(){
const $=id=>document.getElementById(id);
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const inr=v=>Number(v).toLocaleString('en-IN',{maximumFractionDigits:v>=1000?0:2});
const band=z=>z?`₹${inr(z.lo)} – ${inr(z.hi)}`:'—';
// distance from the close to the zone's near edge; 0 when price is inside it
const gap=(r,z)=>!z?'':(r.close>z.hi?`${((r.close-z.hi)/r.close*100).toFixed(1)}% below`
  :r.close<z.lo?`${((z.lo-r.close)/r.close*100).toFixed(1)}% above`:'price inside');
const isNew=(r,k)=>r[k]&&r[k]===Z.as_of;
let Z={as_of:'',rows:[]}, tab='both';
const TABS=[
  ['both','In support + discount',r=>r.in_support&&r.area==='Discount',true],
  ['sup','In support',r=>r.in_support,true],
  ['disc','In discount',r=>r.area==='Discount',false],
  ['res','At resistance',r=>r.in_resistance,true],
  ['prem','In premium',r=>r.area==='Premium',false],
  ['all','All stocks',()=>true,false]];

function chart(r){
  const W=580,H=250,L=6,R=58,T=10,B=22,bars=r.bars,n=bars.length;
  let lo=Math.min(...bars.map(b=>b[2])),hi=Math.max(...bars.map(b=>b[1]));
  // include the zone price is sitting at; other zones only if already in view
  const at=r.in_support?r.support:r.resistance;
  lo=Math.min(lo,at.lo);hi=Math.max(hi,at.hi);
  const pad=(hi-lo)*.05||1;lo-=pad;hi+=pad;
  const y=v=>T+(hi-v)/(hi-lo)*(H-T-B),x=i=>L+(i+.5)*(W-L-R)/n,w=Math.max(1.5,(W-L-R)/n*.62);
  let s='';
  const zone=(z,c)=>{ if(!z||z.hi<lo||z.lo>hi) return;
    const a=y(Math.min(z.hi,hi)),b=y(Math.max(z.lo,lo));
    s+=`<rect x="${L}" y="${a}" width="${W-L-R}" height="${Math.max(3,b-a)}" fill="${c}" opacity=".2"/>`
      +`<text x="${W-R+5}" y="${(a+b)/2+4}" font-size="11" fill="${c}">${inr((z.lo+z.hi)/2)}</text>`;};
  zone(r.support,'#15803d');zone(r.resistance,'#b91c1c');
  bars.forEach(([o,h,l,c],i)=>{const k=c>=o?'#16a34a':'#dc2626',X=x(i);
    s+=`<path d="M${X.toFixed(1)} ${y(h).toFixed(1)}V${y(l).toFixed(1)}" stroke="${k}"/>`
      +`<rect x="${(X-w/2).toFixed(1)}" y="${y(Math.max(o,c)).toFixed(1)}" width="${w.toFixed(1)}" height="${Math.max(1,Math.abs(y(o)-y(c))).toFixed(1)}" fill="${k}"/>`;});
  s+=`<text x="${L}" y="${H-6}" font-size="11" fill="#6b7280">${r.from}</text>`
    +`<text x="${W-R}" y="${H-6}" font-size="11" fill="#6b7280" text-anchor="end">${r.to}</text>`;
  return `<svg class="zchart" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(r.symbol)} daily candles with support and resistance zones">${s}</svg>`;
}
const pills=r=>(r.in_support?'<span class="pill sup">In support</span> ':'')
  +(r.in_resistance?'<span class="pill res">At resistance</span> ':'')
  +`<span class="pill ${r.area}">${r.area}</span>`;
const nm=r=>`<a class="sym symlink" href="https://www.screener.in/company/${encodeURIComponent(r.symbol)}/" target="_blank" rel="noopener">${esc(r.symbol)} ↗</a>`;
const fresh=r=>isNew(r,'support_since')||(tab==='disc'&&isNew(r,'discount_since'))
  ?' <span class="badge-new">NEW</span>':'';

function card(r){
  const z=r.in_support?r.support:r.resistance;
  const row=(t,z)=>`<div class="zr"><span>${t}${z?` · ${z.touches} touches`:''}</span><span><b>${band(z)}</b> ${gap(r,z)}</span></div>`;
  return `<div class="card">${chart(r)}<div class="meta">
    <div class="row1"><span>${nm(r)}${fresh(r)}</span><span>${pills(r)}</span></div>
    <div class="pat">₹<b>${inr(r.close)}</b> (${r.chg>0?'+':''}${r.chg}%) · <span class="dim">${esc(r.sector)}</span></div>
    ${row('Resistance',r.resistance)}${row('Support',r.support)}
    <div class="zr"><span>Zone strength</span><b>${z.strength}/100</b></div>
    <div class="gauge"><i style="left:${r.pos}%"></i></div>
    <div class="gl"><span>6m low ₹${inr(r.range_lo)}</span><span>${Math.round(r.pos)}% of range</span><span>6m high ₹${inr(r.range_hi)}</span></div>
  </div></div>`;
}
function table(rows){
  return `<div class="tw"><table class="zt"><thead><tr><th>Stock</th><th>Close</th><th>Position in 6m range</th>
    <th>Support zone</th><th>Resistance zone</th><th>Status</th></tr></thead><tbody>${rows.map(r=>`<tr>
    <td>${nm(r)}${fresh(r)}<small>${esc(r.sector)}</small></td>
    <td>₹${inr(r.close)}<small>${r.chg>0?'+':''}${r.chg}%</small></td><td>${Math.round(r.pos)}%</td>
    <td>${band(r.support)}<small>${gap(r,r.support)}</small></td>
    <td>${band(r.resistance)}<small>${gap(r,r.resistance)}</small></td><td>${pills(r)}</td></tr>`).join('')}</tbody></table></div>`;
}
function draw(){
  const [, ,test,cards]=TABS.find(t=>t[0]===tab),q=$('zq').value.trim().toLowerCase(),s=$('zsort').value;
  const str=r=>Math.max(r.in_support?r.support.strength:0,r.in_resistance?r.resistance.strength:0);
  const rows=Z.rows.filter(r=>test(r)&&(!q||r.symbol.toLowerCase().includes(q)||r.sector.toLowerCase().includes(q)));
  rows.sort((a,b)=>(s==='pos'?a.pos-b.pos:s==='prem'?b.pos-a.pos:s==='symbol'?0:str(b)-str(a))||a.symbol.localeCompare(b.symbol));
  $('zones').innerHTML=!rows.length?'<p class="empty">No stocks match here today.</p>'
    :cards?`<div class="grid">${rows.map(card).join('')}</div>`:table(rows);
}
function tabs(){
  $('ztabs').innerHTML=TABS.map(([k,t,f])=>`<button class="ftab ${k===tab?'active':''}" aria-pressed="${k===tab}" data-k="${k}">${t}<b>${Z.rows.filter(f).length}</b></button>`).join('');
}
$('ztabs').addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;
  tab=b.dataset.k;$('zsort').value=tab==='disc'?'pos':tab==='prem'?'prem':tab==='all'?'symbol':'strength';tabs();draw();});
$('zq').addEventListener('input',draw);$('zsort').addEventListener('input',draw);

function show(v){
  document.body.classList.toggle('zones',v==='zones');
  document.querySelectorAll('.view').forEach(b=>b.setAttribute('aria-selected',b.dataset.view===v));
}
document.querySelectorAll('.view').forEach(b=>b.addEventListener('click',()=>{
  history.replaceState(null,'',b.dataset.view==='zones'?'#zones':location.pathname+location.search);show(b.dataset.view);}));
const route=()=>show(location.hash==='#zones'?'zones':'patterns');
addEventListener('hashchange',route);route();

fetch('zones.json',{cache:'no-cache'}).then(r=>{if(!r.ok)throw 0;return r.json();}).then(j=>{
  Z=j;$('zasof').textContent=j.as_of;$('zcount').textContent=j.rows.filter(TABS[0][2]).length;tabs();draw();
}).catch(()=>{$('zones').innerHTML='<p class="empty">Zone data could not be loaded. Reload the page to try again.</p>';});
})();
"""

# used by the existing pattern cards (r.zone is absent in older history snapshots)
CARD_JS = r"""
const zBand = z => z ? '₹'+z.lo.toLocaleString('en-IN')+'–'+z.hi.toLocaleString('en-IN') : '—';
const zoneLine = r => r.zone ? `<div class="zline"><span class="pill ${r.zone.area}">${r.zone.area}</span>
  ${r.zone.in_support?'<span class="pill sup">In support</span>':''}${r.zone.in_resistance?'<span class="pill res">At resistance</span>':''}
  support <b>${zBand(r.zone.support)}</b> · resistance <b>${zBand(r.zone.resistance)}</b></div>` : '';
"""
