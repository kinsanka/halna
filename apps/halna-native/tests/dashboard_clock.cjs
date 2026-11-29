// Verify that local clock animation does not generate HTTP requests and hidden
// tabs stop synchronization. A small DOM stand-in keeps this test offline.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const source = fs.readFileSync(process.argv[2], 'utf8').split('<script>')[1].split('</script>')[0];
const elements = new Map();
const element = id => {
  if (!elements.has(id)) elements.set(id, {value:'',textContent:'',innerHTML:'',style:{},classList:{contains:()=>false,add(){},remove(){}}});
  return elements.get(id);
};
let elapsed=0, requests=0, timer=null, interval=null, visibility,nextHeader;
const snapshot = {
  time:{local:'2026-10-13T12:00:00+08:00',pending:false},
  current:{name:'读书',location:'书房',start:'2026-10-13T11:50:00+08:00',end:'2026-10-13T12:10:00+08:00',progress:.5,holding:['书'],surroundings:['桌子'],items:['书']},
  last_meal:null,clothing:{outfit:'家居服',laundry:'已收好'},baby:{},conversation:{topic_state:'未判定'},condition:null,interfaces:{hermes_connected:true}
};
nextHeader=snapshot.current.end;
const document={hidden:false,getElementById:element,querySelectorAll:()=>[],addEventListener:(name,fn)=>{visibility=fn;}};
const sandbox={document,Date,Intl,JSON,String,Math,Number,Error,performance:{now:()=>elapsed},
  fetch:async()=>{requests++;return {ok:true,headers:{get:()=>nextHeader},json:async()=>structuredClone(snapshot)};},
  setTimeout:(fn,ms)=>{timer={fn,ms};return timer;},clearTimeout:()=>{timer=null;},setInterval:fn=>{interval=fn;return fn;},clearInterval:()=>{interval=null;}};
vm.runInNewContext(source,sandbox);
(async()=>{
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(requests,1,'initial view needs only one snapshot request');
  assert.equal(timer.ms,300000,'maximum clock check is five minutes');
  for(let i=0;i<120;i++){elapsed+=1000;interval();}
  assert.equal(requests,1,'clock animation must not request backend data');
  const context=JSON.parse(element('context').textContent);
  assert.equal(context.time,'2026-10-13T12:02:00.000+08:00');
  assert.equal(context.progress,.6);
  document.hidden=true;visibility();assert.equal(timer,null);
  elapsed+=60000;assert.equal(interval,null);assert.equal(requests,1);
  document.hidden=false;visibility();await new Promise(resolve=>setImmediate(resolve));
  assert.equal(requests,2,'returning to a visible tab resynchronizes once');
  nextHeader=null;visibility();await new Promise(resolve=>setImmediate(resolve));
  assert.equal(timer.ms,5000,'old Python backend retains compatible polling');
  console.log(JSON.stringify({local_clock_frames:120,http_requests_during_animation:0,hidden_tab_sync_paused:true}));
})().catch(e=>{console.error(e);process.exitCode=1;});
