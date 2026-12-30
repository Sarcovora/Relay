import {spawn} from 'node:child_process';
import {createInterface} from 'node:readline';
import {mkdtempSync,rmSync} from 'node:fs';
const dir=mkdtempSync(process.env.TMPDIR+'/relay31-');
const c=spawn('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',['--headless','--no-first-run','--disable-background-networking','--disable-extensions','--user-data-dir='+dir,'--remote-debugging-pipe','about:blank'],{stdio:['ignore','ignore','ignore','pipe','pipe']});
let id=0,sid,pending=new Map(),buf='';
c.stdio[4].setEncoding('utf8');c.stdio[4].on('data',data=>{
 buf+=data;
 while(true){
  const i=buf.indexOf('\0');
  if((i<0?buf.length:i)>1000000){
   c.stdio[4].destroy();c.kill();buf='';
   for(const rejectCall of pending.values())rejectCall({error:true});
   return;
  }
  if(i<0)return;
  const m=JSON.parse(buf.slice(0,i));buf=buf.slice(i+1);pending.get(m.id)?.(m);
 }
});
function call(method,params={}){return new Promise((resolve,reject)=>{let n=++id;let timer=setTimeout(()=>reject(Error('timeout')),18000);pending.set(n,m=>{clearTimeout(timer);pending.delete(n);if(m.error)reject(Error('cdp'));else resolve(m.result)});c.stdio[3].write(JSON.stringify({id:n,method,params,sessionId:sid})+'\0')})}
try{
 const {targetId}=await call('Target.createTarget',{url:'about:blank'});sid=(await call('Target.attachToTarget',{targetId,flatten:true})).sessionId;
 for await(const line of createInterface({input:process.stdin})){
 const [method,params]=JSON.parse(line);
 if(method==='Runtime.evaluate'){
  const {frameTree}=await call('Page.getFrameTree');
  const world=await call('Page.createIsolatedWorld',{frameId:frameTree.frame.id,worldName:'relay-local'});
  params.contextId=world.executionContextId;
 }
 let result=await call(method,params);if(result.exceptionDetails)throw Error('evaluation failed');console.log(JSON.stringify(result.result?.value??null));
 }
}finally{c.kill();await new Promise(r=>setTimeout(r,500));rmSync(dir,{recursive:true,force:true,maxRetries:3})}
