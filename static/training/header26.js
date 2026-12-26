(()=>{
 const el = id => document.getElementById(id);
 const tray=el("logos26"),preview=el("preview26"),msg=el("msg26"),form=el("course");
 const cat=form.elements.category, gradient=form.elements.gradient;
 const icons=JSON.parse(el("categoryIcons26").textContent);
 function update(){
   const selected=[...tray.querySelectorAll("input:checked")];
   tray.querySelectorAll("input").forEach(x=>x.disabled=!x.checked && selected.length>=4);
   preview.querySelector(".art26").dataset.tone=gradient.value||preview.dataset.auto;
   preview.querySelector(".tile-category").textContent=cat.value?cat.selectedOptions[0].text:"Category";
   const chips=preview.querySelector(".chips26");
   chips.replaceChildren();
   for(const input of selected){
     const span=document.createElement("span");
     span.append(input.nextElementSibling.cloneNode());chips.append(span);
   }
   if(!selected.length){
     const span=document.createElement("span");span.textContent=icons[cat.value]||"✦";chips.append(span);
   }
 }
 form.addEventListener("change",update);update();
 el("upload26").onclick=async function(){
   const data=new FormData(), file=el("file26").files[0];
   if(!file||!el("brand26").value.trim()||file.size>2097152){msg.textContent="Choose an image up to 2 MB and enter its name.";return;}
   data.append("logo",file);data.append("name",el("brand26").value);
   data.append("csrfmiddlewaretoken",form.elements.csrfmiddlewaretoken.value);
   this.disabled=true;msg.textContent="Uploading…";
   try{
     const res=await fetch("/?page=Library&add_logo=1",{method:"POST",body:data});
     const logo=await res.json();
     if(!res.ok){msg.textContent=logo.error;return;}
     const label=document.createElement("label"),input=document.createElement("input"),img=new Image();
     input.type="checkbox";input.name="logo_ids";input.value=logo.key;
     input.checked=tray.querySelectorAll("input:checked").length<4;
     img.src=logo.src;img.alt="";
     label.append(input,img,logo.name);tray.append(label);
     el("brand26").value="";el("file26").value="";update();
     msg.textContent=input.checked?"Logo added and selected.":"Logo saved. Deselect another logo to use it.";
   }catch{msg.textContent="Unable to upload the logo. Check your connection and try again."}
   finally{this.disabled=false}
 };
})();
