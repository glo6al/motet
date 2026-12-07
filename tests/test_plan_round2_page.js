#!/usr/bin/env node
'use strict';
// Page-only regressions; optional HTML argument supports exact historical fixtures.
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const html=fs.readFileSync((require.main===module&&process.argv[2])||path.join(__dirname,'../src/web/index.html'),'utf8').replace(/\r\n?/g,'\n');
const line=name=>html.split('\n').find(l=>l.startsWith('function '+name+'('));
let passed=0,failed=0;
function test(name,fn){try{fn();passed++;console.log('PASS '+name)}catch(e){failed++;console.error('FAIL '+name+': '+e.message.split('\n')[0])}}
test('a: a second stopped question preserves the original held request, with or without an API key',()=>{
 for(const api_key_loaded of [false,true]){
  const original={dispatchId:'fictional-first',history:{scope:'station',agent:'fictional-chat'}},next={dispatchId:'fictional-second',history:{scope:'room'}},ctx={OENGINE:{pending:original,view:{api_key_loaded,choice:{source:'claude'},sources:{claude:{state:'running'}}}},officerEngineContext(){},officerModelPaint(){},officerEngineRead(){}};
  const held=vm.runInNewContext(line('officerEngineHeld')+';officerEngineHeld',ctx);
  held({engine_state:{state:'cant_run'}},next);assert.equal(ctx.OENGINE.pending,original);assert.equal(ctx.OENGINE.view.sources.claude.state,'cant_run');
  const same={...original};held({engine_state:{state:'cant_run'}},same);assert.equal(ctx.OENGINE.pending,same,'same request may refresh its page identity');
  ctx.OENGINE.pending=null;held({engine_state:{state:'cant_run'}},next);assert.equal(ctx.OENGINE.pending,next,'first held request remains recorded');
 }
});
test('c: empty docked context has an unconditional hide rule independent of progress location',()=>{
 assert.match(html,/html\.workspace #officer\.docked #ofContext\s*\{display:none\}/);
 assert.doesNotMatch(html,/#ofContext:has\(#ofProgress\[hidden\]\)/);
});
test('c: compact context hides when its scope controls are hidden',()=>{
 assert.match(html,/#compactDesk #ofContext:has\(#ofScope\[hidden\]\)\s*\{display:none\}/);
});
test('d: stage layout never moves progress out of the conversation',()=>{
 const moves=[],nodes=new Map(),node=q=>{if(!nodes.has(q))nodes.set(q,{id:q,querySelector:()=>null});return nodes.get(q)};
 const moveLine=html.split('\n').find(l=>l.trim().startsWith("workspaceOfficerMove($('#ofB'),header,trigger);"));assert(moveLine);
 vm.runInNewContext(moveLine,{workspaceOfficerMove:(n,...rest)=>moves.push(n.id),$:node,header:{},trigger:{},popover:{append(){}},document:{createElement:()=>({})},workspaceOfficerPaint(){}});
 assert(moves.includes('#ofB'),'actual stage movement path executed');assert(!moves.includes('#ofProgress'),'status stays inside log with no restoration anchor');
});
test('f: stopped plan advertises cues only with a positively loaded API key',()=>{
 const nodes=new Map(),node=q=>{if(!nodes.has(q))nodes.set(q,{textContent:'',dataset:{},setAttribute(){},querySelectorAll:()=>[]});return nodes.get(q)};
 const ctx={$:node,txt:(n,t)=>n.textContent=t,ofIn:node('#ofIn'),ofEl:node('#officer'),OF:{busy:false,loaded:true},OFUI:{recipient:'watch',docked:true},OENGINE:{view:{}},A:{},CU:{busy:new Set()},focus:null,cuTarget:()=>null,ofCurrent:()=>({history:{scope:'room'}}),cuSendReason:()=>'',ofLabel:()=>'',officerEngineStopped:()=>true,officerEngineBlocksAsk:()=>false};
 for(const n of ['cuCapabilityRefresh','cuClaudeSetupPaint','cuChooserPaint','ofProgressPaint','cuPaint'])ctx[n]=()=>{};
 const code=html.slice(html.indexOf('function ofContextPaint(){'),html.indexOf('function cuSelectRecipient(')),paint=vm.runInNewContext(code+';ofContextPaint',ctx);
 for(const loaded of [undefined,false,true]){ctx.OENGINE.view.api_key_loaded=loaded;paint();assert.equal(ctx.ofIn.placeholder,loaded===true?'Ask Motet to cue an agent…':'Motet has stopped');assert.equal(node('#ofSend').disabled,false,'typed requests remain allowed; placeholder is not a send gate');}
 ctx.officerEngineBlocksAsk=()=>true;paint();assert.equal(ctx.ofIn.placeholder,'Motet has stopped');assert.equal(node('#ofSend').disabled,true,'stopped API behavior unchanged');
});
test('g: repeated progress paints neither append nor rewrite the status already last',()=>{
 let appends=0,writes=0;const p={hidden:true,nextElementSibling:null,classList:{contains:()=>false},set textContent(v){writes++;this.value=v}},log={children:[],insertBefore(n,at){assert.equal(at,null);appends++;this.children=[n];n.parentNode=this}},ctx={ofLog:log,$:()=>p,OF:{busy:true,pending:{history:{scope:'room'}}},OFUI:{recipient:'watch'},cuVisible:()=>true,ofCurrent:()=>({context:{scope:'room'}}),cuTarget:()=>null,cuScrollSnapshot:()=>({near:false}),ofScrollToLatest(){}};
 vm.createContext(ctx);vm.runInContext(html.split('\n').find(l=>l.startsWith('const txt='))+'\n'+html.slice(html.indexOf('function ofProgressPaint('),html.indexOf('function ofStatus(')),ctx);
 ctx.ofProgressPaint();assert.equal(appends,1);assert.equal(writes,1);for(let n=0;n<5;n++)ctx.ofProgressPaint();assert.equal(appends,1);assert.equal(writes,1);assert.equal(p.value,'Thinking');assert.match(html,/id="ofProgress" role="status"/);
});
console.log(`Round 2 page: ${passed} passed, ${failed} failed.`);if(failed)process.exitCode=1;
