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
  const nodes=new Map(),requests=[];
  const ctx={KEY:'fictional-owner',DEMO:false,locked:false,claiming:false,connected:true,focus:agent,
    A:{[agent]:{id:agent,runtime:'Antigravity'}},CU:{capability:null},OFUI:{epoch:1},Date,
    document:{hidden:false},AbortSignal:{timeout:()=>null},ofContextPaint(){},
    agDialogForeground:()=>true,txt:(node,text)=>{node.textContent=text;},
    $:id=>{if(!nodes.has(id))nodes.set(id,{hidden:false,disabled:false,textContent:''});return nodes.get(id);},
    fetch:(url,options)=>{const request={url,options};requests.push(request);return new Promise((resolve,reject)=>Object.assign(request,{resolve,reject}));}};
  vm.createContext(ctx);
  const api=vm.runInContext(source+'\n'+direct+'\n'+ready+'\n'+reason+';({AGMESSAGES,agMessagesContext,agMessagesValue,agMessagesPaint,agMessagesRefresh,agMessagesEnable,agMessagesSync,cuDirectReason,cuSendReason})',ctx);
  const answer=(request,value,status=200)=>request.resolve({ok:status===200,json:async()=>value});
  return {ctx,api,nodes,requests,answer};
}
test('the single messaging action is independent of Navigation and validates status strictly',async()=>{
  const f=fixture();
  f.api.agMessagesPaint();
  assert.equal(f.nodes.get('#agMessagesEnable').hidden,false);
  assert.equal(f.nodes.get('#agMessagesState').textContent,'Messaging is off in Antigravity');
  for(const value of [{installed:true,ready:true,token:'private'}, {installed:false,ready:true}, {installed:1,ready:false},null])assert.throws(()=>f.api.agMessagesValue(value));
  const setup=f.api.agMessagesEnable();
  assert.equal(f.requests.length,1);
  assert.equal(f.requests[0].url,'/antigravity-messages/setup');
  assert.equal(f.requests[0].options.method,'POST');
  assert.equal(f.requests[0].options.headers['X-Live-Room-Key'],'fictional-owner');
  assert.equal(f.requests[0].options.body,'{}');
  await f.api.agMessagesEnable();await f.api.agMessagesRefresh(true);
  assert.equal(f.requests.length,1,'pending setup cannot duplicate an installation or race a read');
  f.answer(f.requests[0],{installed:true,ready:false});await setup;
  assert.equal(f.nodes.get('#agMessagesState').textContent,'Messaging is off in Antigravity');
  const read=f.api.agMessagesRefresh(true);f.answer(f.requests[1],{installed:true,ready:true});await read;
  assert.equal(f.nodes.get('#agMessagesState').hidden,true);
  assert.equal(f.nodes.get('#agMessagesEnable').hidden,true);
  assert.equal(f.requests.some(r=>r.url.startsWith('/antigravity-open/')),false,'messaging never changes Navigation');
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
