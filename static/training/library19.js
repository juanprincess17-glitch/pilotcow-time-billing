(()=>{
  const grid=document.querySelector('#training-grid');
  const form=document.querySelector('#order-form');
  if(!form){
    const controls=document.querySelectorAll('[data-view]');
    function show(view){
      document.querySelectorAll('.training-grid').forEach(g=>g.classList.toggle('as-list',view==='list'));
      controls.forEach(el=>el.setAttribute('aria-pressed',el.dataset.view===view));
      try{localStorage.setItem('pilot-training-layout',view)}catch{}
    }
    let view;
    try{view=localStorage.getItem('pilot-training-layout')}catch{}
    show(view==='list'?'list':'grid');
    controls.forEach(el=>el.onclick=()=>show(el.dataset.view));
    const filter=document.querySelector('.library-filters');
    const category=filter.querySelector('.categories [aria-pressed=true]');
    filter.addEventListener('submit',event=>{
      if(event.submitter?.name!=='category' && category) {
        const input=document.createElement('input');
        input.type='hidden';input.name='category';input.value=category.value;filter.append(input);
      }
    });
    filter.querySelectorAll('select').forEach(select=>select.onchange=()=>filter.requestSubmit());
    return;
  }
  let dragged;
  function update(){
    grid.querySelectorAll('article').forEach((card,i)=>{
      card.querySelector('.tile-number').textContent=String(i+1).padStart(2,'0');
      card.querySelector('[data-shift="-1"]').disabled=!card.previousElementSibling;
      card.querySelector('[data-shift="1"]').disabled=!card.nextElementSibling;
      card.classList.remove('drop-target');
    });
  }
  grid.querySelectorAll('article').forEach(card=>{
    card.querySelectorAll('[data-shift]').forEach(button=>button.onclick=()=>{
      if(button.dataset.shift==='1')card.nextElementSibling?.after(card);
      else card.previousElementSibling?.before(card);
      update();card.scrollIntoView({block:'nearest'});
    });
    card.ondragstart=e=>{dragged=card;e.dataTransfer.setData('text/plain',card.querySelector('input').value)};
    card.ondragover=e=>{if(dragged && dragged!==card){e.preventDefault();card.classList.add('drop-target')}};
    card.ondragleave=()=>card.classList.remove('drop-target');
    card.ondrop=e=>{
      e.preventDefault();
      if(!dragged||dragged===card)return;
      if(dragged.compareDocumentPosition(card)&Node.DOCUMENT_POSITION_FOLLOWING)card.after(dragged);
      else card.before(dragged);
      update();
    };
    card.ondragend=()=>{dragged=null;update()};
  });
  update();
})();
