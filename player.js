window.relayDone=null;
void (async()=>{
 const v=document.querySelector('video'),url=location.href,src=v.currentSrc,duration=v.duration;
 if(v.mediaKeys)return {ok:false,why:'protected'};
 if(!(duration>0&&duration<=180))return {ok:false,why:'duration'};
 const login=()=>!!document.querySelector('input[type=password],form[action*="/accounts/login"]');
 if(login())return {ok:false,why:'login'};
 v.muted=true;v.loop=false;v.pause();v.currentTime=0;
 await new Promise(resolve=>setTimeout(resolve,600));
 if(v.seeking||v.currentTime>.5)return {ok:false};
 const s=v.captureStream(),tracks=s.getAudioTracks();
 try {
  if(tracks.length>1)return {ok:false,why:'audio'};
  const r=tracks.length?new MediaRecorder(new MediaStream(tracks),{mimeType:'audio/webm;codecs=opus',audioBitsPerSecond:64000}):null;
  const images=[],chunks=[],canvas=document.createElement('canvas');canvas.width=240;canvas.height=Math.round(240*v.videoHeight/v.videoWidth);
  if(!(canvas.height>0&&canvas.height<=640))return {ok:false};
  if(r)r.ondataavailable=e=>chunks.push(e.data);
  const done=r&&new Promise(res=>r.onstop=res);
  const valid=()=>location.href===url&&v.currentSrc===src&&document.querySelector('video')===v&&!v.mediaKeys&&document.querySelectorAll('video').length===1;
  if(login())return {ok:false,why:'login'};
  if(!valid())return {ok:false};
  r?.start();await v.play();
  while(!v.ended){
   if(login())return {ok:false,why:'login'};
   if(!valid()||tracks[0]?.muted||v.loop||v.playbackRate!==1)return {ok:false};
   if(v.currentTime>=(images.length+.25)*duration/12&&images.length<12){
    canvas.getContext('2d').drawImage(v,0,0,240,canvas.height);
    images.push(canvas.toDataURL('image/jpeg',.82).split(',')[1]);
   }
   await new Promise(resolve=>setTimeout(resolve,200));
  }
  if(login())return {ok:false,why:'login'};
  if(!valid())return {ok:false};
  if(!r)return {ok:true,duration,images,audio:null};
  if(r.state!=='inactive')r.stop();await done;
  const bytes=new Uint8Array(await new Blob(chunks).arrayBuffer());if(bytes.length>3500000)return {ok:false};
  let out='';for(let i=0;i<bytes.length;i+=8192)out+=String.fromCharCode(...bytes.subarray(i,i+8192));
  return {ok:true,duration,images,audio:btoa(out)};
 } finally {v.pause();s.getTracks().forEach(t=>t.stop())}
})().then(r=>window.relayDone=r).catch(e=>window.relayDone={ok:false,error:e.name});
