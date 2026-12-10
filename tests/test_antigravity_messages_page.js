#!/usr/bin/env node
'use strict';
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),assert=require('node:assert/strict');
const {test}=require('node:test');
const html=fs.readFileSync(path.join(__dirname,'../src/web/index.html'),'utf8');
const start=html.indexOf('/* Antigravity messaging:'),end=html.indexOf('/* end Antigravity messaging state */',start);
assert(start>=0&&end>start);
const source=html.slice(start,end);
const direct=html.slice(html.indexOf('function cuDirectReason('),html.indexOf('function cuDraftKey('));
const ready=html.slice(html.indexOf('function cuQueueReady('),html.indexOf('function cuMeta('));
const reason=html.slice(html.indexOf('function cuSendReason('),html.indexOf('/* Officer model picker:'));
const agent='a:11111111-2222-4333-8444-555555555555';
function fixture(){
  const nodes=new Map(),requests=[],intervals=[];let now=Date.now();
  class Clock extends Date{static now(){return now;}}
  const ctx={KEY:'fictional-owner',DEMO:false,locked:false,claiming:false,connected:true,focus:agent,
    A:{[agent]:{id:agent,runtime:'Antigravity'}},CU:{capability:null},OFUI:{epoch:1},Date:Clock,dialogOpen:true,
    document:{hidden:false},AbortSignal:{timeout:()=>null},ofContextPaint(){},
    agDialogForeground:()=>ctx.dialogOpen,txt:(node,text)=>{node.textContent=text;},
    setInterval:(fn,ms)=>intervals.push({fn,ms,next:now+ms}),
    $:id=>{if(!nodes.has(id))nodes.set(id,{hidden:false,disabled:false,textContent:''});return nodes.get(id);},
    fetch:(url,options)=>{const request={url,options};requests.push(request);return new Promise((resolve,reject)=>Object.assign(request,{resolve,reject}));}};
  vm.createContext(ctx);
  const api=vm.runInContext(source+'\n'+direct+'\n'+ready+'\n'+reason+';({AGMESSAGES,agMessagesContext,agMessagesValue,agMessagesPaint,agMessagesRefresh,agMessagesEnable,agMessagesSync,cuDirectReason,cuSendReason})',ctx);
  const answer=(request,value,status=200)=>request.resolve({ok:status===200,json:async()=>value});
  const advance=ms=>{const until=now+ms;while(intervals.some(t=>t.next<=until)){now=Math.min(...intervals.map(t=>t.next));for(const t of intervals)if(t.next===now){t.next+=t.ms;t.fn();}}now=until;};
  return {ctx,api,nodes,requests,answer,advance};
}
test('the single messaging action is independent of Navigation and validates status strictly',async()=>{
  const f=fixture();
  f.api.agMessagesPaint();
  assert.equal(f.nodes.get('#agMessagesEnable').hidden,false);
  assert.equal(f.nodes.get('#agMessagesState').textContent,'Messaging is off in Antigravity');
  for(const value of [{installed:true,ready:true,token:'private'}, {installed:false,ready:true}, {installed:1,ready:false},null])assert.throws(()=>f.api.agMessagesValue(value));
  const setup=f.api.agMessagesEnable();
  assert.equal(f.nodes.get('#agMessagesEnable').textContent,'Turning on…');
  assert.equal(f.nodes.get('#agMessagesEnable').disabled,true);
  assert.equal(f.nodes.get('#agMessagesEnable').hidden,false);
  assert.equal(f.requests.length,1);
  assert.equal(f.requests[0].url,'/antigravity-messages/setup');
  assert.equal(f.requests[0].options.method,'POST');
  assert.equal(f.requests[0].options.headers['X-Live-Room-Key'],'fictional-owner');
  assert.equal(f.requests[0].options.body,'{}');
  await f.api.agMessagesEnable();await f.api.agMessagesRefresh(true);
  assert.equal(f.requests.length,1,'pending setup cannot duplicate an installation or race a read');
  f.answer(f.requests[0],{installed:true,ready:false});await setup;
  assert.equal(f.nodes.get('#agMessagesState').textContent,"Switch on Motet Messages in Antigravity's Customizations → Installed.");
  assert.equal(f.nodes.get('#agMessagesState').hidden,false);
  assert.equal(f.nodes.get('#agMessagesEnable').hidden,true);
  const read=f.api.agMessagesRefresh(true);f.answer(f.requests[1],{installed:true,ready:true});await read;
  assert.equal(f.nodes.get('#agMessagesState').hidden,false);
  assert.equal(f.nodes.get('#agMessagesState').textContent,'Messaging is on');
  assert.equal(f.nodes.get('#agMessagesEnable').hidden,true);
  assert.equal(f.requests.some(r=>r.url.startsWith('/antigravity-open/')),false,'messaging never changes Navigation');
});
test('not-installed status stays off and setup failures keep the approved retry state',async()=>{
  const failures=[
    request=>request.resolve({ok:false,json:async()=>({})}),
    request=>request.resolve({ok:true,json:async()=>{throw SyntaxError('fictional private JSON detail');}}),
    request=>request.reject(Error('fictional timeout detail')),
    request=>request.resolve({ok:true,json:async()=>({installed:false,ready:true})}),
  ];
  for(const fail of failures){
    const f=fixture(),initial=f.api.agMessagesRefresh(true);
    f.answer(f.requests.at(-1),{installed:false,ready:false});await initial;
    assert.equal(f.nodes.get('#agMessagesState').textContent,'Messaging is off in Antigravity');
    assert.equal(f.nodes.get('#agMessagesEnable').hidden,false);
    const setup=f.api.agMessagesEnable();fail(f.requests.at(-1));await setup;
    assert.equal(f.nodes.get('#agMessagesState').textContent,"Messaging couldn't be turned on.");
    assert.equal(f.nodes.get('#agMessagesState').hidden,false);
    assert.equal(f.nodes.get('#agMessagesEnable').textContent,'Turn on messaging');
    assert.equal(f.nodes.get('#agMessagesEnable').disabled,false);
    assert.equal(f.nodes.get('#agMessagesEnable').hidden,false);
    const read=f.api.agMessagesRefresh(true);f.requests.at(-1).reject(Error('fictional read detail'));await read;
    assert.equal(f.nodes.get('#agMessagesState').textContent,"Messaging couldn't be turned on.");
    const retry=f.api.agMessagesEnable();
    assert.equal(f.nodes.get('#agMessagesState').textContent,'Messaging is off in Antigravity');
    assert.equal(f.nodes.get('#agMessagesEnable').textContent,'Turning on…');
    fail(f.requests.at(-1));await retry;
    const success=f.api.agMessagesRefresh(true);f.answer(f.requests.at(-1),{installed:false,ready:false});await success;
    assert.equal(f.nodes.get('#agMessagesState').textContent,'Messaging is off in Antigravity');
  }
});
test('the existing render timer refreshes an open idle connection window until ready',async()=>{
  const f=fixture();
  Object.assign(f.ctx,{STEADY:false,STEPPING:true,AGOPEN:{value:null,until:0},nativeSync(){},agOpenContext(){},agOpenApply(){},agDialogPaint(){},agOpenRefresh(){}});
  f.ctx.focus=null;f.ctx.A={};
  const sync=html.slice(html.indexOf('function agOpenSync(){'),html.indexOf('async function agConnectionAction('));
  const renderStart=html.indexOf('function render(){'),render=html.slice(renderStart,html.indexOf('  const now=',renderStart))+'}';
  const timer=html.split('\n').find(line=>line==='setInterval(render,STEADY?1000:250);');assert(timer);
  vm.runInContext(sync+'\n'+render+'\n'+timer,f.ctx);
  f.advance(250);assert.equal(f.requests.length,1);
  f.answer(f.requests[0],{installed:true,ready:false});await new Promise(resolve=>setImmediate(resolve));
  assert.equal(f.nodes.get('#agMessagesState').textContent,"Switch on Motet Messages in Antigravity's Customizations → Installed.");
  f.advance(3750);assert.equal(f.requests.length,1,'the normal four-second throttle remains');
  f.advance(250);assert.equal(f.requests.length,2,'no click or external event is needed');
  f.answer(f.requests[1],{installed:true,ready:true});await new Promise(resolve=>setImmediate(resolve));
  assert.equal(f.nodes.get('#agMessagesState').textContent,'Messaging is on');
  assert.equal(f.nodes.get('#agMessagesState').hidden,false);
  assert.equal(f.nodes.get('#agMessagesEnable').hidden,true);
  f.ctx.dialogOpen=false;f.advance(8000);
  assert.equal(f.requests.length,2,'a closed window with no active desk makes no messaging reads');
});
test('demo, locked and changing-owner pages neither install nor retain old readiness',async()=>{
  for(const gate of ['DEMO','locked','claiming']){
    const f=fixture();f.ctx[gate]=true;
    await f.api.agMessagesEnable();await f.api.agMessagesRefresh(true);
    assert.equal(f.requests.length,0,gate);
    f.api.agMessagesPaint();assert.equal(f.nodes.get('#agMessagesEnable').disabled,true);
  }
  for(const method of ['agMessagesRefresh','agMessagesEnable']){
    const f=fixture(),pending=f.api[method](true);
    f.ctx.KEY='other-owner';f.api.agMessagesContext();
    f.answer(f.requests[0],{installed:true,ready:true});await pending;
    assert.equal(f.api.AGMESSAGES.value,null,method+' ignores a previous owner response');
  }
});
test('a newer setup wins over an older status read and failure reveals no transport text',async()=>{
  const f=fixture(),old=f.api.agMessagesRefresh(true),setup=f.api.agMessagesEnable();
  assert.equal(f.requests.length,2);
  f.answer(f.requests[1],{installed:true,ready:false});await setup;
  f.answer(f.requests[0],{installed:true,ready:true});await old;
  assert.equal(f.api.AGMESSAGES.value.ready,false);
  const read=f.api.agMessagesRefresh(true);f.requests.at(-1).reject(Error('fictional private transport detail'));await read;
  assert.equal(f.api.AGMESSAGES.value,null);
  assert.equal(f.nodes.get('#agMessagesState').textContent,'Messaging is off in Antigravity');
});
test('helper readiness alone cannot enable the composer and queue proof is owner-bound',async()=>{
  const f=fixture();
  assert.equal(f.api.cuDirectReason(agent,f.ctx.A[agent]),'');
  for(const item of [{runtime:'Codex'},{runtime:'Antigravity',observed:true},{runtime:'Antigravity',sub:true}])assert.notEqual(f.api.cuDirectReason(agent,item),'');
  const read=f.api.agMessagesRefresh(true);f.answer(f.requests[0],{installed:true,ready:true});await read;
  assert.equal(f.ctx.CU.capability,null);
  assert.equal(f.api.cuSendReason(agent),'Checking messaging availability…');
  f.ctx.CU.capability={agent,key:f.ctx.KEY,epoch:1,expires:Date.now()+10000,status:'ready',queue:{available:false,reason:'Messaging is off in Antigravity'}};
  assert.equal(f.api.cuSendReason(agent),'Messaging is off in Antigravity');
  f.ctx.CU.capability.queue.available=true;
  assert.equal(f.api.cuSendReason(agent),'');
  f.ctx.KEY='other-owner';assert.notEqual(f.api.cuSendReason(agent),'');
  assert.equal((html.match(/id="agMessagesEnable"/g)||[]).length,1);
  assert.match(html,/<button type="button" id="agMessagesEnable">Turn on messaging<\/button>/);
});
test('raw reply rows hide only for this agent while open or exactly captured',()=>{
  const code=html.slice(html.indexOf('function cuEnvelopeMatch('),html.indexOf('function cuDirectReason('));
  const match=vm.runInNewContext(code+';cuEnvelopeMatch'),id='11111111-2222-4333-8444-555555555555';
  for(const prefix of ['a:','x:','c:']){
    const target=prefix+id,record={request_id:id,agent:target,state:'queued',reply:'Fictional reply.'},records=new Map([[id,record]]);
    const row={t:'say',text:'WATCH_REPLY '+id+'\nFictional reply.'};
    for(const state of ['sending','queued','awaiting_reply','answered']){
      record.state=state;assert.equal(match(row,target,records),true,state);
    }
    assert.equal(match({...row,text:row.text+' extra'},target,records),false,'answered hiding remains exact');
    for(const state of ['unknown','failed','expired','stopped','not_sent']){
      record.state=state;assert.equal(match(row,target,records),false,state+' returns the native row');
    }
    record.state='queued';
    assert.equal(match(row,target,new Map()),false,'unknown ids remain visible');
    assert.equal(match(row,'a:another-fictional-chat',records),false,'another chat cannot hide this row');
  }
});
test('the existing Thinking row follows delivered records for the selected agent only',()=>{
  const source=html.slice(html.indexOf('function ofProgressPaint('),html.indexOf('function ofStatus('));
  const progress={hidden:true,textContent:'',classList:{contains:()=>false},nextElementSibling:null},question={classList:{contains:()=>false}};
  const log={children:[question],insertBefore(node,at){assert.equal(at,null);this.children=this.children.filter(n=>n!==node);this.children.push(node);node.parentNode=this;}};
  const record={agent,state:'queued'},ctx={OF:{busy:false},OFUI:{recipient:'agent'},OFM:{records:new Map([['fictional-request',record]])},ofLog:log,
    cuTarget:()=>agent,cuScrollSnapshot:()=>({near:false}),txt:(node,text)=>node.textContent=text,$:()=>progress,
    cuVisible:()=>true,ofCurrent:()=>({context:{scope:'room'}}),ofScrollToLatest(){}};
  const paint=vm.runInNewContext(source+';ofProgressPaint',ctx);
  for(const state of ['sending','queued','answered','unknown','failed','expired','stopped']){
    record.state=state;paint();assert.equal(progress.hidden,true,state);
  }
  record.state='awaiting_reply';paint();
  assert.equal(progress.hidden,false);assert.equal(progress.textContent,'Thinking');
  assert.equal(log.children.at(-1),progress);assert.equal(log.children.at(-2),question);
  record.agent='c:another-fictional-chat';paint();assert.equal(progress.hidden,true);
  ctx.OFUI.recipient='watch';ctx.OF.busy=true;paint();assert.equal(progress.hidden,false,'Motet thinking is unchanged');
  ctx.OF.busy=false;paint();assert.equal(progress.hidden,true);
  ctx.workspaceLiveDocumentsSending=()=>true;paint();assert.equal(progress.hidden,false,'Motet file sending is unchanged');
});
