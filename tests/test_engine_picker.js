#!/usr/bin/env node
'use strict';
/* Actual page picker, synthetic catalogs and deferred fetches; no server or provider. */
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const html=fs.readFileSync(path.join(__dirname,'../src/web/index.html'),'utf8').replace(/\r\n?/g,'\n');
const block=html.slice(html.indexOf('/* Officer model picker:'),html.indexOf('/* end Officer model picker */'));
const bindings=html.slice(html.indexOf("$('#ofModelButton').onclick="),html.indexOf("$('#recipient').onkeydown="));
const copy=x=>JSON.parse(JSON.stringify(x)),tick=()=>new Promise(r=>setImmediate(r));
class Node{
 constructor(doc,tag='div'){this.doc=doc;this.tagName=tag.toUpperCase();this.children=[];this.dataset={};this.attrs={};this.hidden=false;this.disabled=false;this.style={setProperty(k,v){this[k]=v}};this._text='';this.className='';this.classList={contains:c=>this.className.split(' ').includes(c),add:c=>{this.className+=' '+c},remove:c=>{this.className=this.className.split(' ').filter(x=>x!==c).join(' ')}};this.rect={left:500,right:650,top:600,bottom:634,width:150,height:34};}
 set textContent(s){this._text=String(s);this.children=[]}get textContent(){return this._text+this.children.map(c=>c.textContent).join('')}
 set innerHTML(s){this._html=s;this.children=[]}get innerHTML(){return this._html||''}
 append(...nodes){for(const n of nodes){n.parentNode=this;this.children.push(n)}}appendChild(n){this.append(n);return n}prepend(n){n.parentNode=this;this.children.unshift(n)}replaceChildren(...nodes){this.children=[];this._text='';this.append(...nodes)}
 setAttribute(k,v){this.attrs[k]=String(v)}getAttribute(k){return this.attrs[k]??null}hasAttribute(k){return k in this.attrs}removeAttribute(k){delete this.attrs[k]}
 contains(n){return n===this||this.children.some(c=>c.contains(n))}all(){return this.children.flatMap(n=>[n,...n.all()])}
 querySelectorAll(q){return this.all().filter(n=>(q==='button'||q==='button:not(:disabled)'&&!n.disabled)?n.tagName==='BUTTON':q.startsWith('[data-picker-key=')?n.dataset.pickerKey===q.match(/"(.*?)"/)[1]:q.startsWith('.')?n.classList.contains(q.slice(1)):q.startsWith('#')?n.id===q.slice(1):false)}
 querySelector(q){if(q==='#ofModelFlyout button')return this.querySelector('#ofModelFlyout')?.querySelector('button');return this.querySelectorAll(q)[0]||null}
 dispatchEvent(event){return this['on'+event.type]?.(event)}
 focus(){this.doc.activeElement=this}matches(q){return q===':focus-visible'&&this.doc.activeElement===this}getBoundingClientRect(){return this.rect}addEventListener(){}closest(){return null}
}
function catalog(){
 const labels={gentle:'Gentle',steady:'Steady',deep:'Deep'};
 const row=(id,name)=>({id,display_name:name,efforts:Object.keys(labels),default_effort:'steady',effort_labels:labels});
 const source=(...models)=>({state:'running',reason_code:null,reason:'',error:null,read_at:1000,models});
 return {generation:4,pending_question:false,choice:{source:'north',model:'n1',display_name:'Orbit',effort:'deep',effort_order:['gentle','steady','deep'],notice:''},sources:{
  north:source(row('n1','Orbit'),row('n2','Lark'),row('n3','Willow'),row('n4','Juniper')),
  south:source(row('s1','Kestrel'),row('s2','Aspen'),row('s3','Cedar')),
  api:source(row('api1','Meadow'),row('api2','Brook'))
 }};
}
function apiCatalog(){return {available:true,complete:true,models:[{id:'api1',display_name:'Meadow'},{id:'api2',display_name:'Brook'},{id:'@automatic',display_name:'Auto'}],selected_model:'@automatic',selected_name:'Auto'};}
function harness({mutate=x=>x,search=''}={}){
 const doc={activeElement:null,hidden:false,createElement(t){return new Node(this,t)},addEventListener(){}};doc.body=doc.createElement('body');const nodes=new Map(),node=id=>{if(!nodes.has(id)){const n=doc.createElement(id==='#ofModelButton'?'button':'div');n.id=id.slice(1);nodes.set(id,n)}return nodes.get(id)};
 node('#ofModelPicker').append(node('#ofModelButton'),node('#ofModelMenu'));node('#ofModelMenu').append(node('#ofModelOptions'),node('#ofModelFlyout'));node('#ofModelMenu').hidden=true;node('#ofModelFlyout').hidden=true;
 const requests=[],timers=new Map(),events=[],frames=[],shown=[],added=[];let serial=0;
 const ctx={console,document:doc,innerWidth:1440,innerHeight:900,WORKSPACE:true,KEY:'fictional-owner',DEMO:false,locked:false,claiming:false,OFUI:{recipient:'watch',epoch:1,docked:true,scope:'room'},ofEl:node('#officer'),ofIn:node('#ofIn'),focus:null,A:{},OF:{turns:[],busy:false},OFE:{eraseEpoch:0},WSO:{active:false},$:node,txt:(n,v)=>n.textContent=v,AbortSignal,cuChooserClose(){},cuTarget:()=>null,ofContextPaint(){},ofSnapshot:(scope,agent,agents,epoch)=>({history:{scope,agent},context:{scope,agent},epoch}),ofAcceptEvidence:async r=>r,cuTurnMeta:()=>({id:'fictional-turn',ts:42}),ofReceipt:v=>v,ofVerification:v=>v,ofWarnings:v=>v||[],ofShow:(v,r)=>shown.push({v,r}),ofSave(){},ofAdd:(...args)=>added.push(args),ofAttributed:(_,s)=>s,esc:s=>s,
  matchMedia:()=>({matches:true}),requestAnimationFrame:f=>frames.push(f),setTimeout:(f,ms)=>{const id=++serial;timers.set(id,{f:()=>{timers.delete(id);f()},ms});return id},clearTimeout:id=>timers.delete(id),addEventListener:(name,fn,capture)=>events.push({name,fn,capture}),fetch:(url,options)=>new Promise((resolve,reject)=>requests.push({url,options,resolve,reject}))};
 ctx.location={search};vm.createContext(ctx);
 vm.runInContext(html.match(/^const DEMO=.*$/m)[0]+"\nif(DEMO)KEY='';\n"+mutate(block)+'\n'+bindings+';this.api={OMODEL,OENGINE,officerModelPaint,officerModelApply,officerModelSave,officerModelEnsure,officerModelContext,officerModelEscape,officerModelClose,officerEngineApply,officerEngineRead,officerEngineSave,officerEngineRetry,officerEngineSelected,officerEngineStopped,officerEngineSubmenu,officerEngineSchedule,officerEnginePlace,officerEngineValue,officerEngineHeld,officerEngineAnswer};',ctx);
 const api=ctx.api,answer=(r,value,ok=true,status=ok?200:503)=>r.resolve({ok,status,json:async()=>copy(value)});
 async function ready(value=catalog()){api.officerModelContext();api.officerModelApply(apiCatalog());api.OENGINE.attempted=true;await api.officerEngineApply(copy(value));node('#ofModelMenu').hidden=false;api.officerModelPaint();return h;}
 const buttons=()=>node('#ofModelMenu').querySelectorAll('button'),find=key=>buttons().find(b=>b.dataset.pickerKey===key),activate=key=>{
  const b=find(key);assert(b,'missing '+key);assert(!b.disabled,'disabled '+key);
  for(const type of ['pointerdown','pointerup'])b.dispatchEvent({type,pointerType:'mouse'});
  return b.dispatchEvent({type:'click',detail:1,stopPropagation(){}});
 };
 const reopen=()=>{node('#ofModelMenu').hidden=false;api.officerModelPaint()};
 const h={ctx,api,doc,node,requests,timers,events,frames,shown,added,answer,ready,buttons,find,activate,reopen};return h;
}
async function run(){let count=0;async function test(name,fn){await fn();count++;console.log('ok picker '+count+' - '+name)}
 await test('demo picker loads fictional models, selects and retries locally, and issues no requests',async()=>{
  const h=harness({search:'?demo'});h.node('#ofModelButton').onclick();
  assert.deepEqual(h.buttons().map(b=>b.textContent),['Pip','Quince','Skiff','Shoal','EffortSimmer','More models','API']);
  assert.equal(h.node('#ofModelButton').textContent,'Pip Simmer');
  h.activate('effort');assert.deepEqual(h.node('#ofModelFlyout').querySelectorAll('button').map(b=>b.textContent),['Glance','Simmer','Ponder']);
  await h.activate('effort:ponder');assert.equal(h.node('#ofModelButton').textContent,'Pip Ponder');
  assert(h.node('#ofModelMenu').hidden);h.reopen();
  h.activate('more');assert.deepEqual(h.node('#ofModelFlyout').querySelectorAll('button').map(b=>b.textContent),['Bosc','Narrows']);
  await h.activate('tidewater:skiff');assert.equal(h.node('#ofModelButton').textContent,"Skiff can’t run");
  h.reopen();h.activate('more');await h.activate('retry:tidewater');assert.equal(h.node('#ofModelButton').textContent,'Skiff Glance');
  h.activate('api');assert.deepEqual(h.node('#ofModelFlyout').querySelectorAll('button').map(b=>b.textContent),['Automatic by job','Wick','Glow','Beacon']);
  await h.activate('api:wick');assert.equal(h.node('#ofModelButton').textContent,'Wick');h.reopen();assert(h.find('effort').disabled);
  h.node('#ofModelButton').onclick();h.node('#ofModelButton').onclick();assert.equal(h.node('#ofModelButton').textContent,'Wick');
  await h.api.officerEngineRead(true);await h.api.officerModelEnsure(true);
  assert.deepEqual(h.requests,[]);assert.equal(h.timers.size,0);
 });
 await test('server-only main list, first two of each provider and separate remaining groups',async()=>{const h=await harness().ready();assert.deepEqual(h.buttons().map(b=>b.textContent),['Orbit','Lark','Kestrel','Aspen','EffortDeep','More models','API']);h.activate('more');assert.deepEqual(h.node('#ofModelFlyout').querySelectorAll('button').map(b=>b.textContent),['Willow','Juniper','Cedar']);assert.equal(h.node('#ofModelFlyout').querySelectorAll('.of-model-rule').length,1);assert.equal(h.find('north:n1').getAttribute('aria-pressed'),'true');});
 await test('new models arrive, removed rows and their tick disappear',async()=>{const h=await harness().ready(),v=catalog();v.sources.north.models[0]={...v.sources.north.models[0],id:'new',display_name:'New Finch'};await h.api.officerEngineApply(v);assert(h.find('north:new'));assert(!h.find('north:n1'));assert.equal(h.buttons().filter(b=>b.getAttribute('aria-pressed')==='true').length,0);assert.equal(h.node('#ofModelButton').textContent,'Orbit no longer offered');assert(h.api.officerEngineStopped());});
 await test('selected model outside first two is promoted, never duplicated in More',async()=>{const h=harness(),v=catalog();v.choice.model='n4';await h.ready(v);assert(h.find('north:n4'));h.activate('more');assert.equal(h.buttons().filter(b=>b.dataset.pickerKey==='north:n4').length,1);assert(h.find('north:n3'));});
 await test('effort exactly follows each model, including seven unfamiliar levels and none',async()=>{const h=harness(),v=catalog();v.sources.north.models[0].efforts=['a','b','c','d','e','f','g'];v.sources.north.models[0].default_effort='a';v.sources.north.models[0].effort_labels=Object.fromEntries(v.sources.north.models[0].efforts.map(level=>[level,level]));v.choice.effort='f';await h.ready(v);h.activate('effort');assert.deepEqual(h.node('#ofModelFlyout').querySelectorAll('button').map(b=>b.textContent),['a','b','c','d','e','f','g']);assert.equal(h.find('effort:f').getAttribute('aria-pressed'),'true');h.api.OENGINE.submenu='';v.sources.north.models[0].efforts=[];v.sources.north.models[0].default_effort=null;v.choice.effort=null;await h.api.officerEngineApply(v);assert(h.find('effort').disabled);});
 await test('stopped provider marks every row, only selected reason and Try again',async()=>{const h=harness(),v=catalog();Object.assign(v.sources.north,{state:'cant_run',reason:'Out of allowance until 3:00 PM'});await h.ready(v);assert.equal(h.node('#ofModelButton').textContent,"Orbit can’t run");assert.equal(h.node('#ofModelOptions').querySelectorAll('.of-model-dot').length,2);assert.equal(h.buttons().filter(b=>b.textContent==='Try again').length,1);h.activate('more');assert.equal(h.node('#ofModelFlyout').querySelectorAll('.of-model-dot').length,2);const dot=h.find('north:n2').querySelector('.of-model-dot');assert.equal(dot.title,"Can’t run: Out of allowance until 3:00 PM");assert.equal(dot.getAttribute('aria-label'),dot.title);});
 await test('unreadable source keeps last good server rows marked',async()=>{const h=harness(),v=catalog();Object.assign(v.sources.north,{state:'cant_run',error:'catalog_unreadable',reason:'Cannot read list'});await h.ready(v);assert(h.find('north:n1'));assert(h.find('north:n2').querySelector('.of-model-dot'));assert.equal(h.api.officerEngineSelected().state,'cant_run');});
 await test('retry uses exact source, preserves stopped state on Busy and may be clicked again',async()=>{const h=harness(),v=catalog();Object.assign(v.sources.north,{state:'cant_run',reason:'Signed out'});await h.ready(v);let save=h.activate('retry:north');assert.equal(h.requests[0].url,'/officer/engines/retry');assert.deepEqual(JSON.parse(h.requests[0].options.body),{source:'north'});h.answer(h.requests[0],{error:'Busy, try again in a moment.'},false);await save;assert.equal(h.node('#ofModelButton').textContent,"Orbit can’t run");assert(!h.find('retry:north').disabled);save=h.activate('retry:north');v.sources.north.state='starting';v.sources.north.reason='';h.answer(h.requests[1],v);await save;assert.equal(h.node('#ofModelButton').textContent,'Orbit starting…');});
 await test('switch is optimistic, tick and labelled blue spinner move; Busy rolls back',async()=>{const h=await harness().ready();let resets=0;h.ctx.workspaceLiveDocumentsModel=()=>resets++;const save=h.activate('south:s1');assert.equal(h.node('#ofModelButton').textContent,'Kestrel starting…');assert(!h.node('#ofModelMenu').hidden);assert.equal(h.find('south:s1').getAttribute('aria-pressed'),'true');const mark=h.find('south:s1').querySelector('.of-model-spinner');assert.equal(mark.title,'Starting');assert.equal(mark.getAttribute('aria-label'),'Starting');assert.deepEqual(JSON.parse(h.requests[0].options.body),{source:'south',model:'s1',effort:'deep',intent:'model'});h.answer(h.requests[0],{error:'Busy, try again in a moment.'},false,400);await save;assert.equal(h.node('#ofModelButton').textContent,'Orbit Deep');assert.equal(h.find('north:n1').getAttribute('aria-pressed'),'true');assert(!h.node('#ofModelMenu').hidden);assert.match(h.node('#ofModelMenu').querySelector('#ofModelStatus').textContent,/Busy/);assert.equal(resets,0,'busy does not reset document state');});
 await test('accepted switch uses server effort and starting state, then running',async()=>{const h=await harness().ready(),v=catalog(),save=h.activate('south:s1');v.choice={source:'south',model:'s1',effort:'steady'};v.sources.south.state='starting';h.answer(h.requests[0],v);await save;assert.equal(h.node('#ofModelButton').textContent,'Kestrel starting…');v.sources.south.state='running';await h.api.officerEngineApply(v);assert.equal(h.node('#ofModelButton').textContent,'Kestrel Steady');});
 await test('effort selection posts selected model and only the offered level',async()=>{const h=await harness().ready();h.activate('effort');const save=h.activate('effort:gentle');assert.deepEqual(JSON.parse(h.requests[0].options.body),{source:'north',model:'n1',effort:'gentle',intent:'effort'});const v=catalog();v.choice.effort='gentle';h.answer(h.requests[0],v);await save;assert.equal(h.node('#ofModelButton').textContent,'Orbit Gentle');assert(h.node('#ofModelMenu').hidden&&h.node('#ofModelFlyout').hidden);assert.equal(h.requests[1].url,'/officer/models');await h.api.officerEngineSave('north','n1','imaginary');assert.equal(h.requests.length,2);});
 await test('model switches send the current effort for server adjustment and leave the notice to Motet',async()=>{
  const h=await harness().ready(),v=catalog(),row=v.sources.south.models[0];
  row.efforts=['gentle','steady'];await h.api.officerEngineApply(v);
  const save=h.activate('south:s1');assert.equal(JSON.parse(h.requests[0].options.body).effort,'deep');
  v.choice={source:'south',model:'s1',display_name:'Kestrel',effort:'steady',effort_order:['gentle','steady','deep'],notice:"Motet used Steady because Kestrel doesn't offer deep."};
  h.answer(h.requests[0],v);await save;
  assert.equal(h.node('#ofModelButton').textContent,'Kestrel Steady');assert(!h.node('#ofModelMenu').textContent.includes('Motet used'));assert.equal(h.shown.length,0);
 });
 await test('passes incomparable effort and null to the server, and shows a refused choice',async()=>{
  const h=await harness().ready(),v=catalog(),row=v.sources.south.models[0];
  row.efforts=['unrelated','other'];row.default_effort='unrelated';await h.api.officerEngineApply(v);
  let save=h.activate('south:s1');assert.equal(JSON.parse(h.requests[0].options.body).effort,'deep');
  h.answer(h.requests[0],{error:'Choose an available model and effort.'},false,400);await save;
  assert(!h.node('#ofModelMenu').hidden);assert.match(h.node('#ofModelMenu').querySelector('#ofModelStatus').textContent,/Choose an available model and effort/);
  assert.equal(h.node('#ofModelButton').textContent,'Orbit Deep');
  v.choice.effort=null;await h.api.officerEngineApply(v);save=h.activate('south:s1');
  assert.equal(JSON.parse(h.requests[1].options.body).effort,null);h.answer(h.requests[1],{},false);await save;
 });
 await test('Automatic and API models use existing POST path; API line shows selected name',async()=>{const h=await harness().ready(),v=catalog();v.choice=null;await h.api.officerEngineApply(v);assert.equal(h.find('effort').textContent,'EffortAutomatic');h.activate('api');assert.equal(h.node('#ofModelFlyout').querySelectorAll('button')[0].textContent,'Automatic by job');const save=h.activate('api:api2');assert(!h.node('#ofModelMenu').hidden&&!h.node('#ofModelFlyout').hidden);assert.equal(h.requests[0].url,'/officer/model');assert.deepEqual(JSON.parse(h.requests[0].options.body),{model:'api2'});h.answer(h.requests[0],{...apiCatalog(),selected_model:'api2',selected_name:'Brook'});await save;assert(h.node('#ofModelMenu').hidden&&h.node('#ofModelFlyout').hidden);assert.equal(h.node('#ofModelButton').textContent,'Brook');h.node('#ofModelMenu').hidden=false;h.api.officerModelPaint();assert.equal(h.find('api').textContent,'APIBrook');assert.equal(h.api.OENGINE.view.choice,null);});
 await test('API refusal preserves selection and shows the error in the open side list',async()=>{const h=await harness().ready();h.activate('api');const save=h.activate('api:api2');h.answer(h.requests[0],{...apiCatalog(),error:'Rejected'},false,400);await save;assert.equal(h.node('#ofModelButton').textContent,'Orbit Deep');assert(!h.node('#ofModelMenu').hidden&&!h.node('#ofModelFlyout').hidden);assert.equal(h.node('#ofModelFlyout').querySelector('#ofModelStatus').textContent,'Rejected');});
 await test('desktop mouse delays hover, switches lists, crosses the gap and leaves focus alone',async()=>{
  const h=await harness().ready(),fly=h.node('#ofModelFlyout'),menu=h.node('#ofModelMenu');
  const enter=(name,pointerType='mouse')=>menu.onpointerover({pointerType,target:{closest:()=>h.find(name)}});
  const fire=()=>{const timer=[...h.timers.values()].find(t=>t.ms===150);assert(timer);timer.f()};
  const pointer={pointerType:'mouse'};
  enter('effort','touch');assert(![...h.timers.values()].some(t=>t.ms===150));
  enter('effort');assert.equal(h.api.OENGINE.submenu,'');fire();assert.equal(h.api.OENGINE.submenu,'effort');
  assert.equal(h.doc.activeElement,null);
  h.activate('effort');assert.equal(h.api.OENGINE.submenu,'effort');
  h.find('effort').focus();
  enter('more');fire();assert.equal(h.api.OENGINE.submenu,'more');
  assert.equal(h.doc.activeElement,h.find('effort'),'repaint restores the keyboard-focused row');
  enter('api');fire();assert.equal(h.api.OENGINE.submenu,'api');
  menu.onpointerleave(pointer);enter('flyout');
  assert(![...h.timers.values()].some(t=>t.ms===150));assert.equal(h.api.OENGINE.submenu,'api');
  enter('more');enter('north:n1');enter('south:s2');
  assert(![...h.timers.values()].some(t=>t.ms===150),'plain rows cancel pending switches without closing the list');
  assert.equal(h.api.OENGINE.submenu,'api');
  menu.onpointerleave(pointer);fire();assert.equal(h.api.OENGINE.submenu,'');
  h.ctx.innerWidth=390;enter('effort');assert(![...h.timers.values()].some(t=>t.ms===150));
  h.activate('effort');assert(h.find('back'));assert(fly.hidden);
 });
 await test('keyboard arrows open and close a side list and Enter moves focus inside',async()=>{
  const h=await harness().ready(),picker=h.node('#ofModelPicker');
  const key=(key,branch)=>{let handled=false;picker.onkeydown({
    key,target:{closest:()=>branch},stopPropagation(){},preventDefault(){handled=true}
  });assert(handled)};
  key('ArrowRight',h.find('effort'));
  assert.equal(h.doc.activeElement,h.find('effort:gentle'));
  key('ArrowLeft',null);assert.equal(h.doc.activeElement,h.find('effort'));
  h.find('effort').dispatchEvent({type:'click',detail:0,stopPropagation(){}});
  assert.equal(h.doc.activeElement,h.find('effort:gentle'));
 });
 await test('phone replaces main list with back row, Escape goes back then closes',async()=>{const h=await harness().ready();h.ctx.innerWidth=390;h.activate('effort');assert.deepEqual(h.node('#ofModelOptions').querySelectorAll('button').map(b=>b.textContent),['Effort','Gentle','Steady','Deep']);assert(h.node('#ofModelFlyout').hidden);const event={preventDefault(){},stopImmediatePropagation(){}};h.api.officerModelEscape(event);assert(h.find('north:n1'));assert(!h.node('#ofModelMenu').hidden);h.api.officerModelEscape(event);assert(h.node('#ofModelMenu').hidden);});
 await test('phone popup clamps both edges and desktop flyout can flip left',async()=>{const h=await harness().ready();h.ctx.innerWidth=390;h.node('#ofModelPicker').rect={top:700,bottom:734,left:80,right:170};h.api.officerEnginePlace();assert.equal(h.node('#ofModelMenu').style.right,'-130px');h.node('#ofModelPicker').rect.right=380;h.api.officerEnginePlace();assert.equal(h.node('#ofModelMenu').style.right,'10px');h.ctx.innerWidth=1000;h.node('#ofModelMenu').rect={right:960,bottom:600};h.activate('effort');assert.equal(h.node('#ofModelFlyout').style.right,'calc(100% + 5px)');});
 await test('gently polls only while open or starting/stopped, paint does not postpone timer',async()=>{const h=await harness().ready();assert.equal(h.timers.size,1);const id=[...h.timers.keys()][0];h.api.officerModelPaint();assert(h.timers.has(id));assert.equal(h.timers.get(id).ms,5000);h.api.officerModelClose();assert.equal(h.timers.size,0);const v=catalog();v.sources.north.state='starting';await h.api.officerEngineApply(v);assert.equal(h.timers.size,1);h.ctx.document.hidden=true;h.api.officerEngineSchedule();assert.equal(h.timers.size,0);});
 await test('switch resumes polling after cancelling the old timer, including a closed menu',async()=>{const h=await harness().ready(),old=[...h.timers.keys()][0],save=h.activate('south:s1');assert(!h.timers.has(old));assert.equal(h.timers.size,0);h.api.officerModelClose();const v=catalog();v.choice={source:'south',model:'s1',effort:'deep'};v.sources.south.state='starting';h.answer(h.requests[0],v);await save;assert.equal(h.timers.size,1);assert.notEqual([...h.timers.keys()][0],old);});
 await test('poll transport failure preserves last catalog and never invents a stop',async()=>{const h=await harness().ready(),read=h.api.officerEngineRead(true);h.requests[0].reject(Error('offline'));await read;assert.equal(h.node('#ofModelButton').textContent,'Orbit Deep');assert(h.find('north:n1'));assert.equal(h.timers.size,1);});
 await test('owner change retires reads, names, held answers and in-flight saves',async()=>{const h=await harness().ready(),save=h.activate('south:s1');h.ctx.KEY='other-fictional-owner';h.api.officerModelContext();assert.equal(h.api.OMODEL.saving,false);h.answer(h.requests[0],catalog());await save;assert.equal(h.api.OENGINE.view,null);assert.equal(h.api.OENGINE.pending,null);});
 await test('a stale poll delivers its answer during a pick without restoring the old choice',async()=>{
  const h=await harness().ready(),read=h.api.officerEngineRead(true),save=h.activate('south:s1'),v=catalog();
  v.choice={source:'south',model:'s1',effort:'steady'};
  const context={scope:'station',agent:'fictional-chat'},request_id='49d96f8a-1d21-47de-8398-4d839f529b05';
  h.api.OENGINE.pending={dispatchId:'another-request',history:{scope:'room'},context:{scope:'room'},epoch:1,evidenceEpoch:0};
  const older=catalog();older.answer={text:'Resumed answer.',cites:[],actions:[],receipt:{payload:'fictional'},verification:'supported',request_id,context};
  h.answer(h.requests[0],older);await read;
  assert.equal(h.node('#ofModelButton').textContent,'Kestrel starting…');
  assert.equal(h.shown.length,1);assert.equal(h.shown[0].r.dispatchId,request_id);
  assert.equal(h.ctx.OF.turns[0].context.agent,'fictional-chat');assert.equal(h.ctx.OF.turns[0].content,'Resumed answer.');
  assert.equal(h.api.OENGINE.pending.dispatchId,'another-request');
  h.answer(h.requests[1],v);await save;assert.equal(h.node('#ofModelButton').textContent,'Kestrel Steady');
 });
 await test('a pick response places its held answer using the matching local request',async()=>{
  const h=await harness().ready(),context={scope:'station',agent:'fictional-chat'},request_id='49d96f8a-1d21-47de-8398-4d839f529b05';
  const request={history:context,context,dispatchId:request_id,epoch:1,evidenceEpoch:0};h.api.OENGINE.pending=request;
  const save=h.activate('south:s1'),v=catalog();v.choice={source:'south',model:'s1',effort:'steady'};
  v.answer={text:'Resumed answer.',cites:[],actions:[],receipt:{payload:'fictional'},verification:'supported',request_id,context};
  h.answer(h.requests[0],v);await save;assert.equal(h.shown.length,1);assert.equal(h.shown[0].r,request);
  assert.equal(h.ctx.OF.turns[0].context.agent,'fictional-chat');assert.equal(h.api.OENGINE.pending,null);
 });
 await test('locked and claiming states cannot read, select or retry',async()=>{const h=await harness().ready();for(const flag of ['locked','claiming']){h.ctx[flag]=true;await h.api.officerEngineRead(true);await h.api.officerEngineSave('north','n1');await h.api.officerEngineRetry('north');await h.api.officerModelSave('api1');assert.equal(h.requests.length,0);h.ctx[flag]=false;}});
 await test('stale reads retain no previous-owner catalog or answer',async()=>{const h=await harness().ready(),read=h.api.officerEngineRead(true),v=catalog();v.answer={text:'Old owner answer',actions:[],cites:[]};h.ctx.KEY='new-fictional-owner';h.api.officerModelContext();h.answer(h.requests[0],v);await read;assert.equal(h.api.OENGINE.view,null);assert.equal(h.shown.length,0);});
 await test('a closed menu still accepts a background engine transition',async()=>{const h=await harness().ready(),read=h.api.officerEngineRead(true);h.api.officerModelClose();const v=catalog();v.sources.north.state='cant_run';v.sources.north.reason='Signed out';h.answer(h.requests[0],v);await read;assert.equal(h.node('#ofModelButton').textContent,"Orbit can’t run");assert(h.node('#ofModelMenu').hidden);assert.equal(h.timers.size,1);});
 await test('busy selection cannot overlap with another model or retry',async()=>{const h=await harness().ready(),save=h.activate('south:s1');await h.api.officerEngineSave('north','n2');await h.api.officerEngineRetry('north');await h.api.officerModelSave('api1');const start=html.indexOf('async function cuSend(){');vm.runInContext(html.slice(start,html.indexOf('\n}',start)+2),h.ctx);await h.ctx.cuSend();assert.equal(h.requests.length,1);h.answer(h.requests[0],{error:'Busy, try again in a moment.'},false);await save;});
 await test('API removed model drops off while its closed caption is stopped',async()=>{const h=await harness().ready(),v=catalog();v.choice=null;await h.api.officerEngineApply(v);h.api.officerModelApply({...apiCatalog(),selected_model:'retired-api',selected_name:'Retired Meadow'});h.api.officerModelPaint();h.activate('api');assert.equal(h.node('#ofModelButton').textContent,'Retired Meadow no longer offered');assert(!h.find('api:retired-api'));assert(h.api.officerEngineStopped());});
 await test('unconfigured engines leave the API choices usable',async()=>{const h=await harness().ready();h.api.OENGINE.view=null;const read=h.api.officerEngineRead(true);h.answer(h.requests[0],{error:'Engines are not configured.'},false);await read;h.activate('api');assert(h.find('api:api1'));assert(!h.find('api:api1').disabled);});
 await test('schema rejects malformed levels, duplicate ids and unknown source states',async()=>{const h=harness();for(const edit of [v=>v.sources.north.models[0].efforts=null,v=>v.sources.north.models.push(v.sources.north.models[0]),v=>v.sources.north.state='invented']){const v=catalog();edit(v);assert.throws(()=>h.api.officerEngineValue(v));}});
 await test('stopped plan composer allows typed cues and stopped API still disables Send',async()=>{
  const h=await harness().ready(),v=catalog();
  v.sources.north.state='cant_run';v.api_key_loaded=true;
  assert.equal(h.api.officerEngineValue(v).api_key_loaded,true,'engine response parser preserves the safe key-loaded fact');
  await h.api.officerEngineApply(v);
  Object.assign(h.ctx,{cuCapabilityRefresh(){},ofCurrent:()=>({history:{scope:'room'}}),cuSendReason:()=>'',ofLabel:()=>'',cuPaint(){},cuClaudeSetupPaint(){},cuChooserPaint(){},ofProgressPaint(){},cuSources(){},CU:{busy:new Set()}});
  h.node('#ofScope').querySelectorAll=()=>[];
  h.node('#recipient').querySelectorAll=()=>[];
  vm.runInContext(html.slice(html.indexOf('function ofContextPaint(){'),html.indexOf('function cuSelectRecipient(')),h.ctx);
  vm.runInContext(html.slice(html.indexOf('async function ofSend(){'),html.indexOf('/* officer evidence acceptance:')),h.ctx);
  h.ctx.ofContextPaint();
  assert.equal(h.node('#ofIn').placeholder,'Ask Motet to cue an agent…');
  assert(!h.node('#ofSend').disabled);
  await h.ctx.ofSendOrdinary('fictional question');
  assert.equal(h.requests.length,0);
  v.choice=null;
  v.sources.api.state='cant_run';
  h.api.OENGINE.view=v;
  h.ctx.ofContextPaint();
  assert.equal(h.node('#ofIn').placeholder,'Motet has stopped');
  assert(h.node('#ofSend').disabled);
  await h.ctx.ofSend();
  assert.equal(h.requests.length,0);
  h.ctx.OFUI.recipient='agent';
  h.ctx.ofContextPaint();
  assert(!h.node('#ofSend').disabled);
  assert.match(h.node('#ofIn').placeholder,/Message/);
 });
 await test('a cold reload uses the retained name and suppresses a removed model even in a stale catalog',async()=>{
  const h=harness(),v=catalog();v.choice.display_name='Retained Orbit';v.sources.north.state='no_longer_offered';v.sources.north.reason_code='model_removed';
  await h.ready(v);assert.equal(h.node('#ofModelButton').textContent,'Retained Orbit no longer offered');
  assert.equal(h.node('#ofModelButton').querySelector('.of-model-dot').getAttribute('aria-label'),'No longer offered');
  assert.equal(h.find('effort').textContent,'EffortDeep');
  assert(!h.find('north:n1'));assert(h.find('north:n2'));h.activate('more');assert(!h.find('north:n1'));
  v.sources.north.models.shift();v.choice.effort_label='Retained Deep';
  await h.api.officerEngineApply(v);assert.equal(h.find('effort').textContent,'EffortRetained Deep');assert(h.find('effort').disabled);
 });
 await test('a stopped choice without a reason still has a labelled dot on the bar',async()=>{
  const v=catalog();v.sources.north.state='cant_run';const h=await harness().ready(v);
  assert.equal(h.node('#ofModelButton').textContent,'Orbit can’t run');
  assert.equal(h.node('#ofModelButton').querySelector('.of-model-dot').getAttribute('aria-label'),'Can’t run');
 });
 await test('reselecting the current model or effort leaves the pending notice untouched',async()=>{
  const v=catalog();v.choice.notice='Fictional pending notice.';const h=await harness().ready(v);
  await h.activate('north:n1');assert(h.node('#ofModelMenu').hidden);
  h.reopen();h.activate('effort');await h.activate('effort:deep');
  assert.equal(h.api.OENGINE.view.choice.notice,v.choice.notice);assert.equal(h.requests.length,0);
 });
 await test('a running source with a catalog error shows neither a dot nor a retry',async()=>{
  const h=harness(),v=catalog();v.sources.north.error='catalog_unreadable';await h.ready(v);
  assert.equal(h.node('#ofModelButton').textContent,'Orbit Deep');
  assert.equal(h.node('#ofModelMenu').querySelectorAll('.of-model-dot').length,0);assert(!h.find('retry:north'));
 });
 await test('effort rows and caption use server labels and legacy API effort',async()=>{
  const h=harness(),v=catalog(),row=v.sources.north.models[0];
  row.efforts=['gentle','unlabelled','xhigh'];row.effort_labels={gentle:'Gentle',unlabelled:'unlabelled',xhigh:'Extra High'};row.default_effort='gentle';
  Object.assign(v.choice,{effort:'xhigh',effort_label:'xhigh'});
  await h.ready(v);assert.equal(h.node('#ofModelButton').textContent,'Orbit Extra High');
  h.activate('effort');assert.equal(h.find('effort:xhigh').textContent,'Extra High');assert.equal(h.find('effort:unlabelled').textContent,'unlabelled');
  h.activate('effort');
  Object.assign(v.sources.api.models[0],{efforts:['low'],effort_labels:{low:'Low'},default_effort:'low'});
  v.choice={source:'api',model:'api1',display_name:'Meadow',effort:'low',effort_label:'low',legacy:true};
  await h.api.officerEngineApply(v);assert.equal(h.node('#ofModelButton').textContent,'Meadow Low');assert.equal(h.find('effort').textContent,'EffortLow');
  const save=h.activate('north:n1');
  assert.deepEqual(JSON.parse(h.requests[0].options.body),{source:'north',model:'n1',effort:null,intent:'model'});
  h.answer(h.requests[0],{},false);await save;
  v.choice={...v.choice,effort:null,effort_label:null};
  await h.api.officerEngineApply(v);assert.equal(h.node('#ofModelButton').textContent,'Meadow');h.reopen();assert.equal(h.find('effort').textContent,'Effort');
 });
 await test('mouse opens a closed side list and leaves an open one alone, while Escape restores focus',async()=>{
  const h=await harness().ready();
  const escape={preventDefault(){},stopImmediatePropagation(){}};
  h.activate('more');assert.equal(h.api.OENGINE.submenu,'more');h.activate('more');assert.equal(h.api.OENGINE.submenu,'more');assert.equal(h.doc.activeElement,null);
  h.activate('api');h.api.officerModelEscape(escape);assert.equal(h.doc.activeElement,h.find('api'));
  h.doc.activeElement=null;h.ctx.innerWidth=390;h.activate('effort');h.activate('back');assert.equal(h.doc.activeElement,null);assert.equal(h.api.OENGINE.submenu,'');
 });
 await test('engine polls back off after a failed read, then stop when a closed picker is running',async()=>{
  const h=await harness().ready(),v=catalog();v.sources.north.state='starting';
  await h.api.officerEngineApply(v);h.api.officerModelClose();
  [...h.timers.values()][0].f();h.answer(h.requests[0],{},false);await tick();
  assert.deepEqual([...h.timers.values()].map(t=>t.ms),[10000]);
  [...h.timers.values()][0].f();v.sources.north.state='running';h.answer(h.requests[1],v);await tick();
  assert.equal(h.timers.size,0);assert.deepEqual(h.requests.map(r=>r.url),['/officer/engines','/officer/engines']);
 });
 await test('an open menu polls the engine view without refreshing the API list',async()=>{
  const h=await harness().ready();[...h.timers.values()][0].f();h.answer(h.requests[0],catalog());await tick();
  assert.deepEqual(h.requests.map(r=>r.url),['/officer/engines']);assert.equal([...h.timers.values()][0].ms,5000);
 });
 await test('capture-phase scroll ignores the menu and positions only once per frame',async()=>{
  const h=await harness().ready(),event=h.events.find(e=>e.name==='scroll');
  assert(event.capture);event.fn({target:h.find('north:n1')});assert.equal(h.frames.length,0);
  event.fn({target:h.doc});event.fn({target:h.doc});assert.equal(h.frames.length,1);
  h.frames.shift()();event.fn({target:h.doc});assert.equal(h.frames.length,1);
 });
 // Page load in Workspace: the composer shows Motet while #officer stays folded.
 const workspaceLoad=async(mutate)=>{const h=harness({mutate});Object.assign(h.ctx.OFUI,{docked:false});h.ctx.WSO.active=true;h.node('#officer').classList.add('fold');h.ctx.workspaceLiveDocumentsModelDisplay=()=>({selected:'@automatic',label:'Auto',file:false});
  h.api.officerModelPaint();assert.notEqual(h.node('#ofModelButton').textContent,'Auto','the API name never stands in before the saved choice is read');
  const read=h.api.officerEngineRead();assert.equal(h.requests.length,1,'the load path reads the saved choice without a click');assert.equal(h.requests[0].url,'/officer/engines?catalog=1','the load read never takes a held answer');
  h.answer(h.requests[0],catalog());await read;return h;};
 await test('a Workspace page load shows the picked plan without opening the menu',async()=>{const h=await workspaceLoad();assert(h.node('#ofModelMenu').hidden);assert.equal(h.node('#ofModelButton').textContent,'Orbit Deep');
  await h.api.officerEngineRead();assert.equal(h.requests.length,1,'no second read and no polling while the plan runs');assert.equal(h.timers.size,0);
  for(const edit of [s=>s.replace("OFUI.docked||typeof WSO!=='undefined'&&WSO.active||","OFUI.docked||"),s=>s.replace("if(typeof OENGINE!=='undefined'&&!officerEngineKnown())return '';","")]){assert.notEqual(edit(block),block);await assert.rejects(()=>workspaceLoad(edit));}});
 await test('a failed engine read never shows an API name or API choice in place of the saved one',async()=>{const h=harness();h.ctx.workspaceLiveDocumentsModelDisplay=()=>({selected:'@automatic',label:'Auto',file:false});const read=h.api.officerEngineRead();h.requests[0].resolve({ok:false,status:503,json:async()=>({})});await read;assert.equal(h.node('#ofModelButton').textContent,'Choose model');
  h.api.officerModelApply(apiCatalog());h.api.officerModelPaint();assert.equal(h.node('#ofModelButton').textContent,'Choose model','an API list that arrives first does not stand in for the saved choice');
  h.ctx.workspaceLiveDocumentsModelDisplay=()=>({selected:'@automatic',label:'Haiku 5.5',file:true});h.api.officerModelPaint();assert.equal(h.node('#ofModelButton').textContent,'Haiku 5.5','a file question still names the file model');});
 await test('a stopped plan read at Workspace load starts no polling until the menu opens',async()=>{const h=harness();Object.assign(h.ctx.OFUI,{docked:false});h.ctx.WSO.active=true;h.node('#officer').classList.add('fold');const v=catalog();v.sources.north.state='cant_run';v.sources.north.reason='out of allowance until 3:00 PM';
  const read=h.api.officerEngineRead();h.answer(h.requests[0],v);await read;assert.match(h.node('#ofModelButton').textContent,/^Orbit can’t run/);assert.equal(h.timers.size,0,'no polling from the load read');assert.equal(h.requests.length,1);
  assert.equal(h.requests[0].url,'/officer/engines?catalog=1');
  h.node('#ofModelButton').onclick();assert.equal(h.requests.filter(r=>r.url==='/officer/engines').length,1,'opening the menu reads again on the existing path, which still hands over answers');h.answer(h.requests.find(r=>r.url==='/officer/engines'),v);await tick();await tick();h.api.officerModelClose(false);h.api.officerEngineSchedule();assert(h.timers.size>0,'after a forced read the stopped plan polls as before');});
 await test('opening the menu during a slow load read still restores stopped-plan polling',async()=>{const h=harness();Object.assign(h.ctx.OFUI,{docked:false});h.ctx.WSO.active=true;h.node('#officer').classList.add('fold');const v=catalog();v.sources.north.state='cant_run';v.sources.north.reason='out of allowance until 3:00 PM';
  const read=h.api.officerEngineRead();assert.equal(h.requests.length,1);
  h.node('#ofModelButton').onclick();assert.equal(h.requests.filter(r=>r.url.startsWith('/officer/engines')).length,1,'the click waits for the read already running');
  h.answer(h.requests[0],v);await read;h.api.officerModelClose(false);h.api.officerEngineSchedule();assert(h.timers.size>0,'the click cleared the one-shot state, so polling continues after the menu closes');});
 await test('only the folded Workspace load read is catalog-only',async()=>{const h=harness();const read=h.api.officerEngineRead();assert.equal(h.requests[0].url,'/officer/engines','an expanded or docked box reads as before');h.answer(h.requests[0],catalog());await read;});
 await test('the first engine catalog is not reported as a model change',async()=>{const h=harness(),published=[];h.ctx.workspaceLiveDocumentsModelPublished=(...a)=>published.push(a);h.api.officerModelPaint();await h.api.officerEngineApply(catalog());assert.deepEqual(published,[],'a file send in flight is not retired by the first read');const v=catalog();v.choice={...v.choice,source:'south',model:'s1',display_name:'Kestrel'};await h.api.officerEngineApply(v);assert.deepEqual(published,[['s1',true]],'a real change is still reported');});
 await test('no model names or fixed effort lists are compiled into the picker',()=>{assert(!/Opus|Sonnet|Haiku|Fable|GPT-|\['low'|\['Low'|Extra high|xhigh|ultra/.test(block));assert(!/Applies to the next Motet question|Choose the model for Motet|subscription|ready badge/i.test(block));assert(html.includes('width:280px'));assert(html.includes('@media(max-width:599px)'));assert(html.includes('--model-spin:#2459d6'));assert(html.includes('--model-spin:#91b3ff'));});
 // Causal checks run altered source in a separate VM, never change the working page.
 await test('semantic mutations break selected promotion, stopped detection and phone replacement',async()=>{for(const [edit,proof]of [
  [s=>s.replace('if(chosen&&!first.includes(chosen))first.push(chosen);',''),async h=>{const v=catalog();v.choice.model='n4';await h.ready(v);assert(h.find('north:n4'));}],
  [s=>s.replace("return ['cant_run','no_longer_offered'].includes(officerEngineSelected().state);","return false;"),async h=>{const v=catalog();v.sources.north.state='cant_run';await h.ready(v);assert(h.api.officerEngineStopped());}],
  [s=>s.replace('phone=innerWidth<600','phone=false'),async h=>{await h.ready();h.ctx.innerWidth=390;h.activate('effort');assert(h.find('back'));}]
 ]){assert.notEqual(edit(block),block);await assert.rejects(()=>proof(harness({mutate:edit})));}});
 console.log(`Engine picker: ${count} tests passed (including 3 semantic mutation checks).`);return count;
}
module.exports={html,block,bindings,Node,harness,catalog,apiCatalog,run};
if(require.main===module){
 let finished=false;
 process.once('beforeExit',()=>{if(!finished){console.error('Engine picker tests did not finish.');process.exitCode=1;}});
 run().then(()=>{finished=true;},e=>{finished=true;console.error(e);process.exitCode=1;});
}
