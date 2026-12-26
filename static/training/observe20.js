(()=>{
 const note=document.querySelector('#learning-note'), tab=crypto.randomUUID?.() || String(Math.random());
 const media=new Set(), frames=document.querySelectorAll('iframe[src*="youtube-nocookie.com/embed/"]');
 let last=Date.now(), previous='', away=false;
 const players=new Map();
 let current=null,position=0;
 const pos=el=>Number(el?.currentTime??players.get(el)?.getCurrentTime?.()??0);
 function pulse(force=false,ended=null){
   const active=[...media].at(-1);
   const progress=current && pos(current)>position && previous==='Watching'?'1':'0';
   const state=away||document.hidden?'Away':media.size?'Watching':Date.now()-last>90000?'Idle':
     note.dataset.kind==='Reading'?'Reading':note.dataset.kind==='ClickUp'?'Viewing':'Paused';
   if(state===previous && (!force||state==='Away'))return;
   const el=ended||active||current;
   const clip=el?.closest('.video-part')?.id.slice(5)||'0';
   current=active;position=pos(active);
   previous=state;
   fetch('/learning-activity/',{method:'POST',keepalive:true,headers:{'X-CSRFToken':note.dataset.token},
     body:new URLSearchParams({tab,state,clip,progress,ended:ended?"1":"0",lesson:note.dataset.id})}).catch(()=>{});
 }
 function playing(el,on,end=false){
   if(on)media.add(el);else media.delete(el);
   last=Date.now();pulse(true,end?el:null);
 }
 document.querySelectorAll('.learn video').forEach(v=>{
   v.addEventListener('playing',()=>playing(v,true));
   for(const event of ['pause','ended','waiting','seeking','error'])v.addEventListener(event,()=>playing(v,false,event==='ended'));
 });
 document.querySelectorAll('.video-part').forEach(part=>part.addEventListener('toggle',()=>{
   if(!part.open){part.querySelector('video')?.pause();players.get(part.querySelector('iframe'))?.pauseVideo?.()}
 }));
 if(frames.length){
   const init=()=>frames.forEach(f=>new YT.Player(f,{events:{
     onReady:e=>players.set(f,e.target),onStateChange:e=>playing(f,e.data===1,e.data===0),onError:()=>playing(f,false)
   }}));
   if(window.YT?.Player)init();
   else{
     window.onYouTubeIframeAPIReady=init;
     const s=document.createElement('script');s.src='https://www.youtube.com/iframe_api';document.head.append(s);
   }
   document.querySelectorAll('.video-part').forEach(part=>part.addEventListener('toggle',()=>{
     if(!part.open)playing(part.querySelector('iframe'),false);
   }));
 }
 for(const event of ['pointerdown','keydown','scroll','touchstart'])window.addEventListener(event,()=>{
   last=Date.now();pulse(true,end?el:null);
 },{passive:true,capture:true});
 document.addEventListener('visibilitychange',()=>{last=Date.now();pulse()});
 window.addEventListener('pagehide',()=>{away=true;pulse()});
 window.addEventListener('pageshow',()=>{away=false;pulse()});
 pulse();setInterval(()=>pulse(true),10000);
})();
