(() => {
  const box=document.getElementById('series-editor');
  const list=document.getElementById('clips');
  const kind=document.getElementById('id_kind');
  const count=document.getElementById('id_clips-TOTAL_FORMS');
  const field=(card,name)=>card.querySelector('[name$="-'+name+'"]');
  const cards=()=>Array.from(list.children).filter(card=>!card.hidden);
  function refresh(){
    const active=cards();
    let total=0, ready=true;
    active.forEach((card,i)=>{
      field(card,'ORDER').value=i+1;
      card.querySelector('.clip-title').textContent='Video '+(i+1);
      card.querySelector('[data-step="-1"]').disabled=!i;
      card.querySelector('[data-step="1"]').disabled=i===active.length-1;
      card.querySelector('[data-remove]').disabled=active.length===1;
      const time=field(card,'runtime').value.trim();
      if(!/^(?:\d{1,3}:)?\d{1,3}:[0-5]\d$/.test(time))ready=false;
      else total+=time.split(':').reduce((a,n)=>a*60+Number(n),0);
    });
    const h=Math.floor(total/3600),m=Math.floor(total%3600/60),s=total%60;
    document.getElementById('series-total').textContent=active.length+' video'+(active.length===1?'':'s')+
      (ready?' · '+(h?h+'h ':'')+(m?m+'min ':'')+(s?s+'s':''):' · Enter durations');
  }
  let api;
  function youtubeAPI(){
    if(window.YT?.Player)return Promise.resolve();
    if(!api)api=new Promise(resolve=>{
      const prior=window.onYouTubeIframeAPIReady;
      window.onYouTubeIframeAPIReady=()=>{resolve();prior?.()};
      const script=document.createElement('script');
      script.src='https://www.youtube.com/iframe_api';
      document.head.appendChild(script);
    });
    return api;
  }
  function setup(card){
    const source=field(card,'source'),url=field(card,'url'),file=field(card,'upload'),time=field(card,'runtime');
    const note=card.querySelector('.duration-note');
    let generation=0;
    function toggle(){
      const local=source.value==='MP4';
      card.querySelector('.remote').hidden=local;
      card.querySelector('.local').hidden=!local;
      url.disabled=local;file.disabled=!local;
      note.textContent=source.value==='ClickUp'?'Opens in ClickUp. Enter the duration manually.':'If detection is unavailable, enter the duration manually.';
    }
    toggle();
    time.oninput=()=>{generation++;refresh()};
    source.onchange=()=>{toggle();time.value='';generation++;refresh()};
    function measure(){
      const token=++generation;
      time.value='';refresh();
      return seconds=>{
        if(token!==generation||!Number.isFinite(seconds)||seconds<=0)return;
        const n=Math.round(seconds);
        time.value=Math.floor(n/60)+':'+String(n%60).padStart(2,'0');refresh();
      };
    }
    file.onchange=()=>{
      if(!file.files.length)return;
      const set=measure(),video=document.createElement('video');
      video.preload='metadata';
      video.onloadedmetadata=()=>{set(video.duration);URL.revokeObjectURL(video.src)};
      video.onerror=()=>URL.revokeObjectURL(video.src);
      video.src=URL.createObjectURL(file.files[0]);
    };
    url.onchange=async()=>{
      if(source.value!=='YouTube')return;
      const set=measure(),token=generation;
      const id=url.value.match(/(?:youtu\.be\/|[?&]v=|embed\/|shorts\/|live\/)([\w-]{11})/);
      if(!id)return;
      await youtubeAPI();
      if(token!==generation)return;
      const target=document.createElement('div');
      card.querySelector('.probe').replaceChildren(target);
      const player=new YT.Player(target,{videoId:id[1]});
      let tries=0;
      const timer=setInterval(()=>{
        const seconds=player.getDuration?.();
        if(seconds||token!==generation||++tries>20){
          clearInterval(timer);set(seconds);player.destroy();
        }
      },500);
    };
    card.querySelectorAll('[data-step]').forEach(button=>button.onclick=()=>{
      const rows=cards(),step=Number(button.dataset.step),other=rows[rows.indexOf(card)+step];
      if(other)step<0?other.before(card):other.after(card);
      refresh();
    });
    card.querySelector('[data-remove]').onclick=()=>{
      if(!confirm('Remove this video and its individual checks when the lesson is saved?'))return;
      field(card,'DELETE').value='on';
      card.hidden=true;generation++;
      card.querySelectorAll('input:not([type=hidden]),textarea,select').forEach(el=>el.disabled=true);
      refresh();
    };
    card.hidden=field(card,'DELETE').value==='True';
  }
  document.getElementById('add-clip').onclick=()=>{
    if(cards().length>=60)return alert('Up to 60 videos per lesson.');
    const index=Number(count.value);
    list.insertAdjacentHTML('beforeend',document.getElementById('video-template').innerHTML.replaceAll('__prefix__',index));
    count.value=index+1;
    setup(list.lastElementChild);refresh();
    field(list.lastElementChild,'title').focus();
  };
  function toggleSeries(){
    const active=kind.value==='Series';
    box.hidden=!active;
    if(active)document.getElementById("intro-help").textContent="Add a short introduction above the videos. Use the video cards below to arrange the series.";
    else document.getElementById("intro-help").textContent="This text appears below the image or video in My Trainings.";
    box.querySelectorAll('fieldset').forEach(el=>el.disabled=!active);
    document.getElementById('single-duration').hidden=active;
    refresh();
  }
  Array.from(list.children).forEach(setup);
  kind.addEventListener('change',toggleSeries);
  toggleSeries();
})();
