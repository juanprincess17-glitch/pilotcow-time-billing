(()=>{
 const all=(e,s)=>Array.from(e.querySelectorAll(s)),id=s=>document.getElementById(s);
 const nav=id('adminNav');
 if(nav){
  const key='pc26-favorites-'+document.body.dataset.person;
  let favorites=[];
  try{const val=JSON.parse(localStorage.getItem(key));if(Array.isArray(val)) favorites=val}catch{}
  const pinned=document.createElement('div');pinned.id='pinned26';nav.firstElementChild.after(pinned);
  const links=all(nav,'a');
  function show(){
   pinned.replaceChildren();
   for(const a of links){
    const route=new URL(a.href).searchParams.get('page'),pin=a.nextElementSibling;
    pin.setAttribute('aria-pressed',favorites.includes(route));
    pin.title=(favorites.includes(route)?'Unpin ':'Pin ')+a.textContent.trim();
    pin.setAttribute('aria-label',pin.title);
    if(favorites.includes(route))pinned.append(a.cloneNode(true));
   }
  }
  for(const a of links){
   const wrap=document.createElement('div'),btn=document.createElement('button');
   wrap.className='navline26';a.before(wrap);wrap.append(a,btn);
   btn.className='pin26';btn.type='button';btn.innerHTML='<svg class="ico26" aria-hidden="true"><use href="/static/lucide26.svg#r26-pin"/></svg>';
   btn.onclick=()=>{const route=new URL(a.href).searchParams.get('page');
    favorites=favorites.includes(route)?favorites.filter(k=>k!==route):favorites.concat(route);
    try{localStorage.setItem(key,JSON.stringify(favorites))}catch{}show()};
  }
  show();
 }
 for(const menu of all(document,'.menu-launch'))menu.addEventListener('keydown',e=>{if(e.key==='Escape'&&menu.getAttribute('aria-expanded')==='true')menu.click()});
 for(const trigger of all(document,'[data-open26]')){
   const box=id(trigger.dataset.open26);if(!box)continue;
   trigger.addEventListener('click',()=>box.showModal());
 }
 for(const box of all(document,'dialog.box26')){
  if(!box.querySelector('.dismiss26')){
   const close=document.createElement('button');close.className='dismiss26';close.type='button';close.textContent='Close';close.onclick=()=>box.close();box.prepend(close);
  }
  if(box.hasAttribute('data-show'))box.showModal();
 }
 for(const root of all(document,'[data-list26]')){
  const rows=all(root,'[data-item26]'),search=root.querySelector('[data-search26]'),selects=all(root,'select[data-filter26]'),tabs=all(root,'[data-tab26]');
  const limit=Number(root.dataset.list26)||Infinity;
  let start=0,tab=tabs.find(t=>t.getAttribute('aria-pressed')==='true')||tabs[0],matched=[];
  for(const sel of selects)if(sel.options.length===1){
   const names=[...new Set(rows.map(r=>r.dataset[sel.dataset.filter26]).filter(Boolean))].sort();
   for(const name of names)sel.add(new Option(name,name));
  }
  const foot=document.createElement('div');foot.className='page26';root.append(foot);
  const info=document.createElement('small');info.setAttribute('role','status');foot.append(info);
  function button(label,action){
   const el=document.createElement('button');el.type='button';el.className='outline';el.textContent=label;el.onclick=action;foot.append(el);return el;
  }
  const back=button('Previous',()=>{start-=limit;draw()}),next=button('Next',()=>{start+=limit;draw()});
  function draw(){
   const word=search?.value.toLowerCase().trim()||'';
   const key=tab?.dataset.tab26;
   matched=rows.filter(r=>(!key||(r.dataset.tags||'').split(' ').includes(key))&&
    (!word||(r.dataset.name||r.textContent).toLowerCase().includes(word))&&selects.every(s=>!s.value||r.dataset[s.dataset.filter26]===s.value));
   if(start>=matched.length||start<0)start=0;
   const shown=new Set(matched.slice(start,start+limit));
   for(const r of rows)r.hidden=!shown.has(r);
   for(const block of all(root,'[data-group26]'))block.hidden=!block.querySelector('[data-item26]:not([hidden])');
   for(const t of tabs)t.setAttribute('aria-pressed',String(t===tab));
   back.hidden=next.hidden=matched.length<=limit;back.disabled=!start;next.disabled=start+limit>=matched.length;
   info.textContent=matched.length?(start+1)+'–'+Math.min(start+limit,matched.length)+' of '+matched.length:'No matches. Try different filters.';
   foot.hidden=!rows.length||matched.length===rows.length&&rows.length<=limit;
  }
  function reset(){start=0;draw()}
  search?.addEventListener('input',reset);
  for(const sel of selects)sel.addEventListener('change',reset);
  for(const t of tabs)t.onclick=()=>{tab=t;reset()};
  for(const th of all(root,'th[data-sort26]')){
   const col=th.cellIndex,btn=document.createElement('button');btn.type='button';btn.textContent=th.textContent;th.replaceChildren(btn);
   btn.onclick=()=>{const dir=th.getAttribute('aria-sort')==='ascending'?-1:1;
    for(const h of all(root,'[aria-sort]'))h.removeAttribute('aria-sort');
    th.setAttribute('aria-sort',dir>0?'ascending':'descending');
    const val=r=>r.cells[col].dataset.value||r.cells[col].textContent.trim();
    rows.sort((a,b)=>dir*(th.dataset.sort26==='number'?Number(val(a))-Number(val(b)):val(a).localeCompare(val(b),undefined,{numeric:true})));
    rows.forEach(r=>r.parentElement.append(r));reset()};
  }
  for(const exp of all(root,'[data-export26]'))exp.onclick=()=>{
    const table=root.querySelector('table');
    const cell=s=>{s=s.trim().replace(/\s+/g,' ');if(/^[=+@-]/.test(s)&&!/^-[\d.,]+$/.test(s))s="'"+s;return '"'+s.replaceAll('"','""')+'"'};
    const data=[table.rows[0],...matched].map(r=>Array.from(r.cells).filter(c=>!c.hasAttribute('data-skip')).map(c=>cell(c.dataset.csv??c.textContent.replace(' ↕',''))).join(',')).join('\r\n');
    const a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['\ufeff',data],{type:'text/csv;charset=utf-8'}));a.download=exp.dataset.export26+'.csv';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),2000);
  };
  draw();
 }
 for(const root of all(document,'[data-switch26]')){
  const group=root.dataset.switch26,links=all(root,'[data-view26]'),panels=all(document,'[data-panel26]').filter(e=>e.dataset.panel26.startsWith(group+'-'));
  function open(key){
   for(const link of links)link.setAttribute('aria-pressed',link.dataset.view26===key);
   for(const el of panels)el.hidden=key!=='all'&&!el.dataset.panel26.split(' ').includes(group+'-'+key);
  }
  for(const link of links)link.onclick=()=>open(link.dataset.view26);
  open((links.find(e=>e.hasAttribute('data-current'))||links[0]).dataset.view26);
 }
})();
