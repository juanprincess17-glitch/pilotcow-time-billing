(() => {
  if (!window.Quill) return;
  for (const wrap of document.querySelectorAll('.write')) {
    const field = wrap.querySelector('textarea');
    const doc = wrap.querySelector('.doc');
    const expand = wrap.querySelector('.expand');
    const editor = new Quill(doc, {
      theme: 'snow',
      bounds: wrap,
      placeholder: 'Start writing here…',
      formats: ['header','size','bold','italic','underline','strike','color','background',
        'align','list','indent','blockquote','link','script'],
      modules: {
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
    function sync(){
      field.editorText = editor.getText().trim();
      field.value = field.editorText ? '<!--pilotcow-rich-v1-->' + editor.root.innerHTML : '';
    }
    sync();
    field.hidden = true;
    field.form.addEventListener('submit',sync);
    editor.on('text-change',() => {sync(); field.dispatchEvent(new Event('input'));});
    expand.onclick = () => {
      const open = wrap.classList.toggle('expanded');
      expand.setAttribute('aria-expanded',String(open));
      expand.textContent = open ? 'Shrink' : 'Expand';
      editor.focus();
    };
  }
})();
