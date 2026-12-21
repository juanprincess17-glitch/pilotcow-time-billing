(() => {
  if (!window.Quill) return;
  const Parchment = Quill.import('parchment');
  Quill.register(new Parchment.ClassAttributor('panel','ql-panel',{
    scope:Parchment.Scope.BLOCK, whitelist:['prompt','tip','note','warning']
  }),true);
  const Delta = Quill.import('delta');
  // Keep row identifiers distinct even when several tables are pasted together.
  let serial = 0;
  function readTable(table) {
    const delta = new Delta();
    for (const row of table.rows) {
      const key = 'pc-' + (++serial);
      for (const cell of row.cells) {
        const text = cell.textContent.replace(/\s+/g,' ').trim();
        if(text) delta.insert(text,cell.querySelector('strong,b') ? {bold:true} : {});
        delta.insert('\n',{table:key});
      }
    }
    return delta;
  }
  for (const wrap of document.querySelectorAll('.write')) {
    const field = wrap.querySelector('textarea');
    const doc = wrap.querySelector('.doc');
    const expand = wrap.querySelector('.expand');
    const editor = new Quill(doc, {
      theme: 'snow',
      bounds: wrap,
      placeholder: 'Start writing here…',
      formats: ['header','size','bold','italic','underline','strike','color','background',
        'align','list','indent','blockquote','link','script','table','panel','image'],
      modules: {
        table:true,
        clipboard:{matchers:[
          ['TABLE',readTable],
          ['IMG',(node,delta)=> /^data:image\/(png|jpeg|webp);base64,/.test(node.getAttribute('src')||'') ? delta : new Delta()],
          ['PRE',node=>new Delta().insert(node.textContent.trim()).insert('\n',{panel:'prompt'})]
        ]},
        toolbar: [
          [{header:[1,2,3,false]}],
          ['bold','italic','underline','strike'],
          [{color:[]},{background:[]}],
          [{align:''},{align:'center'},{align:'right'},{align:'justify'}],
          [{list:'ordered'},{list:'bullet'},{indent:'-1'},{indent:'+1'}],
          ['blockquote','link','clean'],
          ['undo','redo']
        ],
        history: {userOnly:true}
      }
    });
    editor.root.setAttribute('aria-label',doc.dataset.caption);
    editor.root.setAttribute('role','textbox');
    editor.root.setAttribute('aria-multiline','true');
    const toolbar = wrap.querySelector('.ql-toolbar');
    toolbar.setAttribute('aria-label','Text formatting');
    const names = {bold:'Bold (Ctrl+B)',italic:'Italic (Ctrl+I)',underline:'Underline (Ctrl+U)',
      strike:'Strikethrough',color:'Text color',background:'Highlight',header:'Heading level',
      blockquote:'Quote',link:'Add or edit link',clean:'Clear formatting',undo:'Undo',redo:'Redo'};
    for (const button of toolbar.querySelectorAll('button')) {
      const key = button.classList[0].slice(3);
      let label = names[key];
      if (key === 'align') label = 'Align ' + (button.value || 'left');
      if (key === 'list') label = button.value === 'ordered' ? 'Numbered list' : 'Bulleted list';
      if (key === 'indent') label = button.value === '-1' ? 'Decrease indent' : 'Increase indent';
      if (key === 'undo' || key === 'redo') {
        button.textContent = key === 'undo' ? '↶' : '↷';
        button.onclick = () => editor.history[key]();
      }
      if (label) button.title = label;
    }
    toolbar.querySelectorAll('.ql-picker').forEach(el => {
      el.title = names[el.classList[0].slice(3)] || '';
    });
    const controls = document.createElement('div');
    controls.className = 'insert-tools';
    toolbar.after(controls);
    function action(label,fn){
      const button=document.createElement('button');
      button.type='button';
      button.textContent=label;
      button.onmousedown=e=>e.preventDefault();
      button.onclick=fn;
      controls.append(button);
      return button;
    }
    const tables=editor.getModule('table');
    const inTable=()=>!!tables.getTable()[0];
    action('＋ Table',()=>{
      editor.focus();
      if(inTable()) return alert('Place the cursor outside the current table first.');
      const rows=Number(prompt('Rows, including the heading row (1–100)','3'));
      if(!rows)return;
      const cols=Number(prompt('Columns (1–12)','3'));
      if(!cols)return;
      if(!Number.isInteger(rows)||!Number.isInteger(cols)||rows<1||cols<1||rows>100||cols>12)
        return alert('Use 1–100 rows and 1–12 columns.');
      tables.insertTable(rows,cols);
    });
    const operations=[
      ['＋ Row','insertRowBelow'],['− Row','deleteRow'],['＋ Column','insertColumnRight'],
      ['− Column','deleteColumn'],['Remove table','deleteTable']
    ].map(([label,method])=>action(label,()=>{
      editor.focus();
      if(inTable() && (method!=='deleteTable'||confirm('Remove this table?')))tables[method]();
      refresh();
    }));
    function refresh(){
      const show=editor.hasFocus() && inTable();
      operations.forEach(button=>button.hidden=!show);
    }
    editor.on('selection-change',refresh);
    editor.on('text-change',()=>queueMicrotask(refresh));
    refresh();
    for(const kind of ['Tip','Note','Warning','Prompt']){
      action(kind,()=>{
        const range=editor.getSelection(true);
        const key=kind.toLowerCase();
        if(!inTable()) editor.formatLine(range.index,range.length||1,'panel',
          editor.getFormat(range).panel===key?false:key,'user');
      });
    }
    const upload=document.createElement('input');
    upload.type='file';
    upload.accept='image/jpeg,image/png,image/webp';
    let position;
    action('＋ Image',()=>{position=editor.getSelection(true).index;upload.click()});
    upload.onchange=async()=>{
      try{
        const file=upload.files[0];
        if(!file)return;
        if(!['image/jpeg','image/png','image/webp'].includes(file.type)||file.size>10*1024*1024)
          return alert('Choose a PNG, JPEG or WebP up to 10 MB.');
        const bitmap=await createImageBitmap(file);
        const canvas=document.createElement('canvas');
        const ratio=Math.min(1,1200/Math.max(bitmap.width,bitmap.height));
        canvas.width=Math.max(1,Math.round(bitmap.width*ratio));
        canvas.height=Math.max(1,Math.round(bitmap.height*ratio));
        canvas.getContext('2d').drawImage(bitmap,0,0,canvas.width,canvas.height);
        bitmap.close();
        editor.insertEmbed(position,'image',canvas.toDataURL('image/webp',.82),'user');
        editor.setSelection(position+1,0);
      }catch{alert('Unable to read this image. Try a smaller PNG or JPEG.')}
      finally{upload.value=''}
    };
    const note=document.createElement('small');
    note.textContent='Headings create a contents menu. H2 sections can be collapsed. Select a paragraph and choose Prompt for a copy button.';
    wrap.append(note);
    field.form.addEventListener('submit',e=>{
      if(editor.root.innerHTML.length>900000){
        e.preventDefault();
        alert('This description is too large. Move some images to lesson resources before saving.');
      }
    });
    function sync(){
      field.editorText = editor.getText().trim();
      field.value = field.editorText || editor.root.querySelector('img') ? '<!--pilotcow-rich-v1-->' + editor.root.innerHTML : '';
    }
    sync();
    field.hidden = true;
    field.form.addEventListener('submit',sync);
    editor.on('text-change',() => {sync(); field.dispatchEvent(new Event('input'));});
    const copy = document.getElementById('copy-overview');
    if(copy && field.name==='content'){
      copy.hidden=false;
      copy.onclick=()=>{
        if(field.value && !confirm('Replace the lesson text in this editor with the saved training description? Review it before saving. The cover and resources will stay in place.'))return;
        const data=editor.clipboard.convert({html:document.getElementById('saved-overview').innerHTML});
        if(!data.length())return;
        editor.history.cutoff();
        editor.setContents(data,'user');
        editor.history.cutoff();
        editor.setSelection(0,0);
        editor.root.scrollTop=0;
        sync();
        document.getElementById('copied-info').textContent='Copied into this lesson. Review the text and estimated duration, then choose Save & view lesson. Undo restores the previous text before saving.';
      };
    }
    expand.onclick = () => {
      const open = wrap.classList.toggle('expanded');
      expand.setAttribute('aria-expanded',String(open));
      expand.textContent = open ? 'Shrink' : 'Expand';
      editor.focus();
    };
  }
})();
