/* Shared upload utilities for admin.html and edit.html.
 * Loaded as a classic script; exposes global helpers. */

function fmtSize(b){
  if(b<1024)return b+'B';
  if(b<1048576)return (b/1024).toFixed(0)+'KB';
  return (b/1048576).toFixed(1)+'MB';
}

function show(t,c){
  const m=document.getElementById('msg');
  m.textContent=t;m.className='msg '+c;m.style.display='block';
  setTimeout(()=>m.style.display='none',5000);
}

/* ---- client-side image compression ---- */

function processImage(file){
  const name=file.name.toLowerCase();
  if(name.endsWith('.heic')||name.endsWith('.heif'))return compressHEIC(file);
  if(file.type.startsWith('image/'))return compressImage(file);
  return Promise.resolve(file);
}

function compressHEIC(file){
  return new Promise((resolve,reject)=>{
    const r=new FileReader();r.onerror=reject;
    r.onload=e=>{const img=new Image();img.onerror=reject;
      img.onload=()=>resolve(canvasToFile(img,file.name.replace(/\.[^.]+$/i,'.jpg')));
      img.src=e.target.result;};
    r.readAsDataURL(file);
  });
}

function compressImage(file){
  return new Promise((resolve,reject)=>{
    const r=new FileReader();r.onerror=reject;
    r.onload=e=>{const img=new Image();img.onerror=reject;
      img.onload=()=>resolve(canvasToFile(img,file.name.replace(/\.[^.]+$/,'.jpg')));
      img.src=e.target.result;};
    r.readAsDataURL(file);
  });
}

function canvasToFile(img,name){
  const MAX=2048;let w=img.width,h=img.height;
  if(w>MAX||h>MAX){const r=Math.min(MAX/w,MAX/h);w=Math.round(w*r);h=Math.round(h*r);}
  const c=document.createElement('canvas');c.width=w;c.height=h;
  c.getContext('2d').drawImage(img,0,0,w,h);
  return new Promise(resolve=>{c.toBlob(b=>{
    if(b)resolve(new File([b],name,{type:'image/jpeg'}));
    else resolve(new File([img.src],name,{type:'image/jpeg'}));
  },'image/jpeg',0.82);});
}

/* ---- file queue: selection, compression, preview ---- */

function createFileQueue(opts){
  opts=opts||{};
  const pv=document.getElementById(opts.previewId||'preview');
  const st=document.getElementById(opts.statusId||'status');
  const queue={files:[],processing:false};

  queue.addAll=async function(fList){
    if(queue.processing)return;
    queue.processing=true;
    const total=fList.length;let done=0;
    if(opts.beforeAdd)await opts.beforeAdd(Array.from(fList));
    for(const f of fList){
      done++;
      if(f.type.startsWith('video/')&&f.size>100*1024*1024){
        show('视频 '+f.name+' 太大('+fmtSize(f.size)+')，最大 100MB','err');continue;
      }
      if(f.type.startsWith('image/')){
        st.textContent='压缩图片 '+done+'/'+total+'...';
        const processed=await processImage(f).catch(()=>f);
        queue.files.push(processed);
      }else{
        queue.files.push(f);
      }
    }
    st.textContent='';
    queue.processing=false;
    queue.render();
  };

  queue.render=function(){
    pv.innerHTML='';
    queue.files.forEach((f,i)=>{
      const d=document.createElement('div');d.className='preview-item';
      if(f.type.startsWith('video/')||f.name.endsWith('.webm')){
        d.innerHTML='<div class="vid"><span>🎬</span><span>'+fmtSize(f.size)+'</span></div>';
      }else{
        const img=document.createElement('img');img.src=URL.createObjectURL(f);d.appendChild(img);
      }
      const rb=document.createElement('button');rb.className='rm';rb.textContent='\u00d7';
      rb.onclick=e=>{e.stopPropagation();queue.files.splice(i,1);queue.render()};
      d.appendChild(rb);pv.appendChild(d);
    });
  };

  return queue;
}

function initDropZone(queue){
  const fi=document.getElementById('fileInput'),dz=document.getElementById('dropZone');
  dz.addEventListener('click',()=>fi.click());
  dz.addEventListener('dragover',e=>{e.preventDefault();dz.classList.add('dragover')});
  dz.addEventListener('dragleave',()=>dz.classList.remove('dragover'));
  dz.addEventListener('drop',e=>{e.preventDefault();dz.classList.remove('dragover');queue.addAll(e.dataTransfer.files)});
  fi.addEventListener('change',()=>queue.addAll(fi.files));
}

/* ---- XHR upload with progress ---- */

function uploadWithProgress(url,fd,onProgress){
  return new Promise((resolve,reject)=>{
    const xhr=new XMLHttpRequest();
    xhr.open('POST',url);
    xhr.upload.onprogress=e=>{if(e.lengthComputable&&onProgress)onProgress(e)};
    xhr.onload=()=>resolve(xhr);
    xhr.onerror=()=>reject(new Error('网络错误，请检查连接'));
    xhr.ontimeout=()=>reject(new Error('上传超时'));
    xhr.timeout=600000;
    xhr.send(fd);
  });
}