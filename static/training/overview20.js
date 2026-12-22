(()=>{
 const root=document.querySelector('#learn20'), $=s=>root.querySelector(s);
 const form=$('form'), panel=$('details'), notice=$('[role=status]'), expanded=new Set();
 const colors=['#7430b1','#cb206e','#008471','#2564b7','#aa6200','#626075'];
 const duration=n=>n<60?n+'s':Math.floor(n/3600)+'h '+String(Math.floor(n/60)%60).padStart(2,'0')+'min';
 const sum=(rows,key)=>rows.reduce((a,r)=>a+r[key],0);
 function add(parent,tag,text='',cls=''){
   const el=document.createElement(tag);el.textContent=text;el.className=cls;parent.append(el);return el;
 }
 let period='today',request=0,latest,custom,initialized=false;
 function graphs(){
   if(!latest||!panel.open)return;
   const {days,rows}=latest,box=$('.graphs20');
   box.replaceChildren();
   const pretty=d=>new Date(d+'T12:00:00').toLocaleDateString('en-US',{month:'short',day:'numeric'});
   for(const bars of [false,true]){
     const fig=add(box,'figure');
     add(fig,'figcaption',bars?'Trainings completed':'Daily training hours');
     add(fig,'small',pretty(days[0])+' – '+pretty(days.at(-1)));
     const c=add(fig,'canvas'),w=c.clientWidth,h=170,ctx=c.getContext('2d');
     c.width=w*2;c.height=h*2;ctx.scale(2,2);ctx.font='11px system-ui';
     const totals=days.map((_,i)=>rows.reduce((a,r)=>a+r.counts[i],0));
     const top=bars?Math.max(4,...totals):Math.max(1,...rows.map(r=>Math.ceil(Math.max(...r.hours)/3600)));
     const step=(w-46)/days.length,x=i=>35+step*(i+.5),y=v=>138-v/top*121;
     ctx.fillStyle='#657087';ctx.textAlign='right';
     const levels=bars?Math.min(4,top):4;
     for(let j=0;j<=levels;j++){
       const t=bars?Math.round(j*top/levels):j*top/levels;
       ctx.fillText(t+(bars?'':'h'),30,y(t)+4);
       ctx.fillStyle='#ebe6f2';ctx.fillRect(35,y(t),w-42,1);ctx.fillStyle='#657087';
     }
     ctx.textAlign='center';
     days.forEach((d,i)=>{
       if(i%Math.ceil(days.length/Math.max(1,Math.floor(w/60)))===0)
         ctx.fillText(days.length>31?d.slice(5):d.slice(-2),x(i),157);
     });
     if(bars){
       ctx.fillStyle='#7737ae';
       const width=Math.min(32,step*.61);
       totals.forEach((v,i)=>ctx.fillRect(x(i)-width/2,y(v),width,138-y(v)));
     }else rows.forEach((r,k)=>{
       const color=colors[k%colors.length];
       ctx.lineWidth=2.4;ctx.strokeStyle=ctx.fillStyle=color;ctx.beginPath();
       r.hours.forEach((s,i)=>ctx.lineTo(x(i),y(s/3600)));ctx.stroke();
       if(days.length<45)r.hours.forEach((s,i)=>{ctx.beginPath();ctx.arc(x(i),y(s/3600),3.2,0,Math.PI*2);ctx.fill()});
       add(fig,'span','● '+r.name.split(' ')[0]).style.color=color;
     });
     const output=add(fig,'output');
     let index=days.length-1;
     function show(i){
       index=Math.max(0,Math.min(days.length-1,i));
       output.textContent=pretty(days[index])+' · '+(bars?totals[index]+' completed':rows.map(r=>r.name.split(' ')[0]+' '+duration(r.hours[index])).join(' · '));
     }
     c.tabIndex=0;c.setAttribute('aria-label','Use left and right arrows to inspect daily values');
     c.onpointermove=e=>show(Math.floor((e.offsetX-35)/step));
     c.onkeydown=e=>{if(['ArrowLeft','ArrowRight'].includes(e.key)){e.preventDefault();show(index+(e.key==='ArrowLeft'?-1:1))}};
     show(index);
   }
 }
 function render(data){
   const {rows}=data,active=rows.filter(r=>['Watching','Reading'].includes(r.state)).length;
   $('#live20').textContent='● '+active+' learning now';
   const cards=$('.totals20'),body=$('tbody');
   cards.replaceChildren();body.replaceChildren();
   for(const [label,value] of [['Learning now',active],['Trainings completed',sum(rows,'trainings')],['Lessons completed',sum(rows,'lessons')],['Training time',duration(sum(rows,'seconds'))]])
     add(add(cards,'div',label),'b',value);
   for(const r of rows){
     const row=add(body,'tr'),button=add(add(row,'td'),'button','','who20');
     add(row,'td',r.lesson).title=r.course;
     add(add(row,'td'),'span','● '+r.state,'state20 '+r.state);
     for(const n of [r.trainings,r.lessons,duration(r.seconds)])add(row,'td',n);
     const extra=add(body,'tr'),cell=add(extra,'td');cell.colSpan=6;
     if(!r.details.length)cell.textContent='No completions in this period.';
     for(const entry of r.details)add(cell,'div',entry.join(' · '));
     function toggle(){
       extra.hidden=!expanded.has(r.id);button.setAttribute('aria-expanded',!extra.hidden);
       button.textContent=(extra.hidden?'› ':'⌄ ')+r.name;
     }
     button.onclick=()=>{expanded.has(r.id)?expanded.delete(r.id):expanded.add(r.id);toggle()};toggle();
   }
   if(!rows.length)add(add(body,'tr'),'td','No active employees').colSpan=6;
   $('#report20').hidden=false;graphs();
 }
 async function refresh(){
   if(!panel.open||document.hidden)return;
   const id=++request,q=new URLSearchParams({period,employee:form.employee.value,category:form.category.value});
   if(period==='custom'&&custom){q.set('start',custom[0]);q.set('end',custom[1])}
   try{
     const res=await fetch('/learning-activity/?'+q,{cache:'no-store'});
     if(!res.ok)throw Error(res.status);
     const data=await res.json();if(id!==request)return;
     if(!initialized){
       for(const [el,items] of [[form.employee,data.people],[form.category,data.categories]])
         for(const [key,label] of items)el.add(new Option(label,key));
       form.start.value=form.end.value=data.today;initialized=true;
     }
     form.start.max=form.end.max=data.today;
     latest=data;notice.hidden=true;render(data);
   }catch(e){
     if(id!==request)return;
     $('#live20').textContent='Unavailable';$('#report20').hidden=true;notice.hidden=false;
     notice.textContent=e.message==='400'?'Choose up to 366 days ending today or earlier.':'Could not refresh activity. Retrying shortly.';
   }
 }
 form.querySelectorAll('[data-period]').forEach(btn=>btn.onclick=()=>{
   period=btn.dataset.period;
   form.querySelectorAll('[data-period]').forEach(b=>b.setAttribute('aria-pressed',b===btn));
   $('#dates20').hidden=period!=='custom';
   if(period==='custom')custom=[form.start.value,form.end.value];
   refresh();
 });
 form.onsubmit=e=>{e.preventDefault();custom=[form.start.value,form.end.value];refresh()};
 form.employee.onchange=form.category.onchange=refresh;
 try{panel.open=localStorage.getItem('training-panel')!=='closed'}catch{}
 panel.ontoggle=()=>{try{localStorage.setItem('training-panel',panel.open?'open':'closed')}catch{}refresh()};
 window.addEventListener('resize',graphs);
 document.addEventListener('visibilitychange',refresh);
 refresh();setInterval(refresh,15000);
})();
