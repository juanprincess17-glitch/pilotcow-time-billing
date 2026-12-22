(()=>{
 const note=document.querySelector('#learning-note'), tab=crypto.randomUUID?.() || String(Math.random());
 const media=new Set(), frames=document.querySelectorAll('iframe[src*="youtube-nocookie.com/embed/"]');
 let last=Date.now(), previous='', away=false;
 function pulse(force=false){
   const state=away||document.hidden?'Away':media.size?'Watching':Date.now()-last>90000?'Idle':
     note.dataset.kind==='Reading'?'Reading':note.dataset.kind==='ClickUp'?'Viewing':'Paused';
   if(state===previous && (!force||state==='Away'))return;
   previous=state;
   fetch('/learning-activity/',{method:'POST',keepalive:true,headers:{'X-CSRFToken':note.dataset.token},
     body:new URLSearchParams({tab,state,lesson:note.dataset.id})}).catch(()=>{});
 }
 function playing(el,on){
   if(on)media.add(el);else media.delete(el);
   last=Date.now();pulse();
 }
 document.querySelectorAll('.learn video').forEach(v=>{
   v.addEventListener('playing',()=>playing(v,true));
   for(const event of ['pause','ended','waiting','seeking','error'])v.addEventListener(event,()=>playing(v,false));
 });
 if(frames.length){
   const init=()=>frames.forEach(f=>new YT.Player(f,{events:{
     onStateChange:e=>playing(f,e.data===1),onError:()=>playing(f,false)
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
   last=Date.now();pulse();
 },{passive:true,capture:true});
 document.addEventListener('visibilitychange',()=>{last=Date.now();pulse()});
 window.addEventListener('pagehide',()=>{away=true;pulse()});
 window.addEventListener('pageshow',()=>{away=false;pulse()});
 pulse();setInterval(()=>pulse(true),10000);
})();
