(() => {
  for (const doc of document.querySelectorAll('.formatted.ql-editor')) {
    for(const table of doc.querySelectorAll('table')){
      const box=document.createElement('div');
      box.className='table-scroll';
      box.tabIndex=0;
      table.before(box);
      box.append(table);
    }
    for(const prompt of doc.querySelectorAll('.ql-panel-prompt')){
      const button=document.createElement('button');
      button.type='button';
      button.textContent='Copy prompt';
      button.className='copy-prompt';
      button.onclick=async()=>{
        const text=prompt.innerText.trim().replace(/^“([\s\S]*)”$/,'$1');
        try{
          await navigator.clipboard.writeText(text);
          button.textContent='Copied ✓';
          setTimeout(()=>button.textContent='Copy prompt',2000);
        }catch{
          const range=document.createRange();
          range.selectNodeContents(prompt);
          const selection=getSelection();
          selection.removeAllRanges();
          selection.addRange(range);
          button.textContent='Selected — copy with Ctrl+C or ⌘C';
        }
      };
      prompt.after(button);
    }
    const headings=Array.from(doc.querySelectorAll('h1,h2,h3'));
    for(const h of headings.filter(el=>el.tagName==='H2')){
      const group=document.createElement('details');
      group.className='chapter';
      group.open=true;
      const title=document.createElement('summary');
      h.before(group);
      group.append(title);
      title.append(h);
      while(group.nextSibling && !group.nextSibling.matches?.('h1,h2')){
        group.append(group.nextSibling);
      }
    }
    if(headings.length<2)continue;
    const menu=document.createElement('details');
    menu.className='contents';
    const heading=document.createElement('summary');
    heading.textContent='Contents';
    menu.append(heading);
    for(const h of headings){
      const button=document.createElement('button');
      button.type='button';
      button.textContent=h.textContent;
      button.style.paddingLeft=h.tagName==='H3'?'26px':'8px';
      button.onclick=()=>{
        const group=h.closest('.chapter');
        if(group)group.open=true;
        menu.open=false;
        h.scrollIntoView({block:'start'});
      };
      menu.append(button);
    }
    doc.prepend(menu);
  }
})();
