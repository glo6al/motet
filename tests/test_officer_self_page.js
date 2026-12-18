'use strict';
// Execute the actual composer entry points with the real in-memory controller.
// These fixtures contain no live server, provider, storage or microphone.
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),assert=require('node:assert/strict');
const {test}=require('node:test');
const client=require('../src/web/officer-self-client.js');
const html=fs.readFileSync(path.join(__dirname,'../src/web/index.html'),'utf8').replace(/\r\n?/g,'\n');
const between=(a,b)=>{assert(html.includes(a)&&html.includes(b));return html.slice(html.indexOf(a),html.indexOf(b,html.indexOf(a)));};
const drafts=between('function cuDraftSave(){','function cuTurnMeta(){');
const send=between('async function ofSendOrdinary(','/* officer evidence acceptance:');
const entry=between('async function cuSend(){','async function ofSendOrdinary(');
const self=between('/* Owner self-change page:','if(typeof addEventListener===\'function\'){\n  addEventListener(\'pagehide\',()=>workspaceSelfEndReply');
const card=()=>({id:'a'.repeat(32),sha256:'b'.repeat(64),file:'RULES.md',status:'open',base_text:'Keep facts.\n',base_available:true,text:'Keep facts.\nAsk before a restart.\n',reason:'Fictional rule.',conflicts:[]});
const change=(generation=2,kind='apply')=>({generation,kind,files:['RULES.md'],undo_available:true,durable:true});
function harness(){
  const input={value:'  Ordinary 😀 draft\nkeep trailing  ',selectionStart:3,selectionEnd:13,selectionDirection:'backward',readOnly:false,setSelectionRange(start,end,direction){Object.assign(this,{selectionStart:start,selectionEnd:end,selectionDirection:direction});},focus(){}};
  const calls=[],nodes=new Map(),classes=new Set(),ofEl={classList:{contains:k=>classes.has(k)},querySelector:()=>chipVisible?chip:null},chip={isConnected:true,getClientRects:()=>chipVisible?[{}]:[]};let chipVisible=true;
  const c={console,OfficerSelfClient:client,MotetSelfView:require('../src/web/officer-self-view.js'),crypto:require('node:crypto').webcrypto,AbortSignal,DEMO:false,KEY:'fictional-owner',keyChecked:'fictional-owner',locked:false,claiming:false,document:{hidden:false},ofIn:input,ofEl,CU:{drafts:new Map(),nodes,serial:0},OFUI:{recipient:'watch',scope:'room',epoch:1},OF:{turns:[],busy:false},OFE:{eraseEpoch:0},OMODEL:{saving:false},ofSt:{textContent:''},A:{},cuVisible:()=>true,cuTarget:()=>c.target||null,cuDraftKey:(target,recipient,scope)=>JSON.stringify([target,recipient,scope]),ofCurrent:()=>({context:{scope:c.OFUI.scope,agent:c.target},history:{scope:c.OFUI.scope,agent:c.target},epoch:c.OFUI.epoch}),cuTurnMeta:()=>({id:'turn:'+calls.length,ts:100}),ofDay(){},ofAdd:(...args)=>{calls.push(['row',...args]);return {};},ofContextPaint(){},ofProgressPaint(){},ofStatus(){},ofSave(){},ofReplyNotice(){},ofRequestHistory:turns=>turns,esc:s=>s,ofAttributed:(_,s)=>s,ofAcceptEvidence:async r=>r,ofReceipt:()=>null,ofVerification:()=>null,ofWarnings:()=>[],ofShow:(r)=>calls.push(['answer',r]),workspaceDictationBeforeSend:()=>calls.push(['dictation-stop']),workspaceDictationContextChanging:()=>calls.push(['dictation-retire']),workspaceDictationRefresh(){},workspaceLiveDocumentsController:Object.assign(()=>null,{current:null}),workspaceAttachmentsInstall:Object.assign(()=>null,{current:null}),workspaceLiveDocumentsOwnsInput:()=>false,workspaceLiveDocumentsRestore:()=>false,workspaceAttachmentsOwnsInput:()=>false,workspaceAttachmentsDraftRestore:()=>false,ofToggle(){},$:(id)=>({}),fetch:async()=>({ok:true,json:async()=>({cards:[],unseen:[],writable:true,notice:''})}),post:async(route,body)=>{calls.push(['post',route,body]);return {ok:true,json:async()=>({text:'Fictional answer.'})};}};
  vm.createContext(c);vm.runInContext(self+'\n'+drafts+'\n'+entry+'\n'+send+'\nworkspaceSelfPaint=()=>{};',c);
  const api=c.workspaceSelfClient();api.accept({cards:[card()],writable:true});
  c.cuDraftSave();const original={value:input.value,start:input.selectionStart,end:input.selectionEnd,direction:input.selectionDirection};
  return {c,input,calls,api,original,begin(){c.workspaceSelfBeginReply(card());},hideChip(){chipVisible=false;},payload(){return calls.find(x=>x[0]==='post')?.[2];}};
}
const plain=v=>JSON.parse(JSON.stringify(v));
test('actual save hook never writes a Reply draft, including file-owner hooks',()=>{
  const h=harness();h.begin();h.input.value='PRIVATE REPLY';let fileReads=0;h.c.workspaceLiveDocumentsOwnsInput=()=>{fileReads++;return true;};h.c.cuDraftSave();assert.equal(fileReads,0);assert.deepEqual([...h.c.CU.drafts.values()],[h.original.value]);h.c.workspaceSelfEndReply('cancel');assert.equal(h.input.value,h.original.value);assert.deepEqual([h.input.selectionStart,h.input.selectionEnd,h.input.selectionDirection],[3,13,'backward']);
});
test('actual restore retires Reply before file draft owner reads the input',()=>{
  const h=harness();h.begin();h.input.value='PRIVATE REPLY';h.c.workspaceLiveDocumentsRestore=()=>{assert.equal(h.api.isReply(),false);assert.equal(h.input.value,h.original.value);h.input.value='restored file draft';return true;};h.c.cuDraftRestore();assert.equal(h.input.value,'restored file draft');assert.equal(h.c.workspaceSelfTakeApproval(),null);
});
test('scope and recipient restoration preserve both ordinary drafts and never carry binding',()=>{
  for(const recipient of ['watch','agent']){const h=harness();const dest=JSON.stringify(['fictional-agent',recipient,'station']);h.c.CU.drafts.set(dest,'Destination 😀 draft');h.begin();h.input.value='PRIVATE REPLY';h.c.cuDraftSave();h.c.target='fictional-agent';h.c.OFUI.recipient=recipient;h.c.OFUI.scope='station';h.c.cuDraftRestore();assert.equal(h.input.value,'Destination 😀 draft');assert.equal(h.api.isReply(),false);assert(![...h.c.CU.drafts.values()].includes('PRIVATE REPLY'));assert([...h.c.CU.drafts.values()].includes(h.original.value));}
});
test('actual ordinary yes sends no approve and clears only the ordinary draft',async()=>{
  const h=harness();h.input.value='yes';await h.c.ofSendOrdinary();assert.equal(h.payload().approve,undefined);assert.equal(h.input.value,'');
});
test('actual bound Send captures reply words, restores ordinary bytes/caret, and routes no files',async()=>{
  const h=harness();h.begin();h.input.value='yes, please add';let fileSends=0;h.c.workspaceLiveDocumentsSend=()=>{fileSends++;return true;};h.c.post=async(route,body)=>{h.calls.push(['post',route,body]);return {ok:true,json:async()=>({self_change:change()})};};await h.c.cuSend();assert.equal(fileSends,0);assert.deepEqual(plain(h.payload().approve),{card_id:card().id,sha256:card().sha256});assert.equal(h.payload().turns.at(-1).content,'yes, please add');assert.equal(h.input.value,h.original.value);assert.deepEqual([h.input.selectionStart,h.input.selectionEnd,h.input.selectionDirection],[3,13,'backward']);assert.equal(h.api.snapshot().cards.length,0);assert.equal(h.api.snapshot().changes.length,1);assert.equal(h.calls.filter(x=>x[0]==='answer').length,0,'Apply is a change line, never an empty answer');assert(![...h.c.CU.drafts.values()].includes('yes, please add'));
});
test('a non-yes Reply is an ordinary model answer, with the card still open',async()=>{
  const h=harness();h.begin();h.input.value='Why this rule?';await h.c.ofSendOrdinary();assert(h.payload().approve);assert.equal(h.api.snapshot().cards[0].status,'open');assert.equal(h.calls.filter(x=>x[0]==='answer').length,1);assert.equal(h.input.value,h.original.value);
});
test('hidden chip aborts Send without losing the parked ordinary draft',async()=>{
  const h=harness();h.begin();h.input.value='yes';h.hideChip();await h.c.ofSendOrdinary();assert.equal(h.payload(),undefined);assert.equal(h.api.isReply(),false);assert.equal(h.input.value,h.original.value);assert.deepEqual([h.input.selectionStart,h.input.selectionEnd,h.input.selectionDirection],[3,13,'backward']);assert.deepEqual([...h.c.CU.drafts.values()],[h.original.value]);
});
test('typed stale refusal uses the exact sentence, never raw JSON or an Apply POST',async()=>{
  const h=harness();h.begin();h.input.value='yes';h.c.post=async(route,body)=>{h.calls.push(['post',route,body]);return {ok:false,status:409,text:async()=>JSON.stringify({error:client.CHANGED||'That suggestion has changed; look at it again.'})};};await h.c.ofSendOrdinary();assert.equal(h.api.snapshot().cards[0].status,'stale');assert.equal(h.input.value,h.original.value);assert(h.calls.some(x=>x[0]==='row'&&x[2].includes('That suggestion has changed; look at it again.')));assert(!h.calls.some(x=>x[0]==='row'&&x[2].includes('{"error"')));assert.equal(h.calls.filter(x=>x[0]==='post').length,1);
});
test('typed uncertain and lost responses disable the same card and preserve ordinary draft',async()=>{
  for(const network of [false,true]){const h=harness();h.begin();h.input.value='yes';h.c.post=async()=>{if(network)throw Error('fictional lost response');return {ok:false,status:503,text:async()=>JSON.stringify({error:"The change's outcome isn't confirmed yet; Motet will settle it before the next answer."})};};await h.c.ofSendOrdinary();assert.equal(h.api.snapshot().cards[0].status,'applying');assert.equal(h.input.value,h.original.value);assert.equal(h.api.snapshot().changes.length,0);}
});
test('typed unconfirmed success retains the disabled card rather than inventing a settled line',async()=>{
  const h=harness();h.begin();h.input.value='apply';h.c.post=async()=>({ok:true,json:async()=>({self_change:{...change(),durable:false}})});await h.c.ofSendOrdinary();assert.equal(h.api.snapshot().cards[0].status,'applying');assert.equal(h.api.snapshot().changes.length,0);assert.equal(h.calls.filter(x=>x[0]==='answer').length,0);
});
test('a response after owner change cannot change the new owner page',async()=>{
  const h=harness();let finish;h.begin();h.input.value='yes';h.c.post=()=>new Promise(r=>finish=r);const sent=h.c.ofSendOrdinary();h.c.KEY='another-fictional-owner';finish({ok:true,json:async()=>({self_change:change()})});await sent;assert.equal(h.api.snapshot().changes.length,0);assert.equal(h.calls.filter(x=>x[0]==='answer').length,0);
});

test('both outer Send entries abort a latent context change before sending the restored draft',async()=>{
  for(const entry of ['cuSend','ofSend']){const h=harness();h.begin();h.input.value='private reply';h.c.target='changed-fictional-station';h.c.OFUI.scope='station';await h.c[entry]();assert.equal(h.payload(),undefined);assert.equal(h.input.value,h.original.value);assert.deepEqual([h.input.selectionStart,h.input.selectionEnd,h.input.selectionDirection],[3,13,'backward']);assert(![...h.c.CU.drafts.values()].includes('private reply'));}
});

test('inline refusal and uncertainty messages are not repeated as global notices',()=>{
 const h=harness(),message="The change's outcome isn't confirmed yet; Motet will settle it before the next answer.";assert.equal(h.c.workspaceSelfNotice({notice:message,cards:[{status:'applying',notice:message}],changes:[]}), '');const saved="Saved, but the disk didn't confirm it. Restart Motet; check shows which version is in use.";assert.equal(h.c.workspaceSelfNotice({notice:saved,cards:[{status:'applying',notice:saved}],changes:[]}),saved);assert.equal(h.c.workspaceSelfNotice({notice:'That change has moved; nothing was undone.',cards:[],changes:[{notice:'That change has moved; nothing was undone.'}]}), '');assert.equal(h.c.workspaceSelfNotice({notice:'An unfinished change by Motet was left out.',cards:[],changes:[]}), 'An unfinished change by Motet was left out.');
});

test('Reply outer entries check the engine and model save before entering the ordinary path',async()=>{
 for(const entry of ['cuSend','ofSend'])for(const blocked of ['engine','saving']){
  const h=harness();h.begin();h.input.value='Why this rule?';const order=[];
  h.c.officerEngineBlocksAsk=()=>{order.push('engine');return blocked==='engine';};h.c.OMODEL.saving=blocked==='saving';
  h.c.ofSendOrdinary=()=>{order.push('ordinary');};
  await h.c[entry]();assert.deepEqual(order,['engine']);assert.equal(h.api.isReply(),true);assert.equal(h.input.value,'Why this rule?');assert.equal(h.payload(),undefined);
 }
 for(const entry of ['cuSend','ofSend']){
  const h=harness();h.begin();const order=[];h.c.officerEngineBlocksAsk=()=>{order.push('engine');return false;};h.c.ofSendOrdinary=()=>{order.push('ordinary');};
  h.c.workspaceLiveDocumentsSend=()=>{throw Error('Reply was routed to files');};await h.c[entry]();assert.deepEqual(order,['engine','ordinary']);
 }
});

test('ordinary historical answers retain the existing remove and save path during owner retirement',async()=>{
 for(const reason of ['key','lock','claim']){
  const h=harness();h.input.value='An ordinary question';let finish,saves=0;h.c.ofSave=()=>saves++;h.c.post=()=>new Promise(r=>finish=r);
  const sent=h.c.ofSendOrdinary();if(reason==='key')h.c.KEY='another-fictional-owner';else if(reason==='lock')h.c.locked=true;else h.c.claiming=true;
  finish({ok:true,json:async()=>({historical:true,text:'Earlier retained answer.'})});await sent;
  assert.equal(h.c.OF.turns.length,0,'The existing ordinary historical path must remove the user turn');assert(saves>0,'The existing path saves that removal');
 }
});

test('self action parse and transport failures use the existing server sentence',async()=>{
 for(const phase of ['transport','json','missing-error']){
  const h=harness();h.c.fetch=async()=>{
   if(phase==='transport')throw new TypeError('Failed to fetch');
   return {ok:false,status:503,json:async()=>{if(phase==='json')throw Error('Load failed');return {};}};
  };
  await h.api.apply(card().id);assert.equal(h.api.snapshot().notice,'The self change could not be confirmed.');assert.equal(h.input.value,h.original.value);
 }
 assert(!html.includes('Unlock the stage before changing a suggestion.'));assert(!html.includes('The self-change outcome could not be confirmed.'));
});

test('a Reply failure without a server JSON error never renders raw transport text',async()=>{
 const h=harness();h.begin();h.input.value='apply';h.c.post=async()=>({ok:false,status:503,text:async()=>'<html>Load failed</html>'});
 await h.c.ofSendOrdinary();assert.equal(h.api.snapshot().notice,'The self change could not be confirmed.');assert(h.calls.some(x=>x[0]==='row'&&x[2].includes('The self change could not be confirmed.')));assert(!h.calls.some(x=>x[0]==='row'&&x[2].includes('Load failed')));
});

test('background page reads never create a transport notice and can retry',async()=>{
 for(const message of ['Failed to fetch','Load failed','signal timed out']){
  const h=harness();let reads=0;h.c.fetch=async()=>{reads++;throw Error(message);};await h.c.workspaceSelfRefresh();await h.c.workspaceSelfRefresh();assert.equal(reads,2);assert.equal(h.api.snapshot().notice,'');assert.equal(h.c.workspaceSelfState().view.notice,'');
 }
});

function visibilityHarness(){
 const h=harness(),frames=[],requests=[],row={hidden:false,isConnected:true,getClientRects:()=>[{}],getBoundingClientRect:()=>({top:100,bottom:120,left:10,right:400})};
 const c=h.c;c.innerHeight=900;c.innerWidth=1440;c.requestAnimationFrame=fn=>frames.push(fn);c.getComputedStyle=()=>({visibility:'visible',display:'block',opacity:'1'});
 c.ofLog={insertBefore(){},getClientRects:()=>[{}],getBoundingClientRect:()=>({top:80,bottom:300,left:0,right:700})};c.WSO={active:false,historyOpen:false};
 c.fetch=async(url,options)=>{requests.push([url,options?.body&&JSON.parse(options.body)]);return {ok:true,json:async()=>({seen:true})};};
 h.api.accept({unseen:[change()]});c.workspaceSelfState().lines.set(2,{el:row});
 return {...h,row,frames,requests,async frame(){for(const fn of frames.splice(0))fn();for(let n=0;n<12;n++)await Promise.resolve();}};
}
test('closed change waits without seen; opening actually visible history acknowledges once',async()=>{
 for(const wide of [false,true]){
  const h=visibilityHarness();let folded=!wide;h.c.ofEl.classList.contains=name=>name==='fold'&&folded;h.c.WSO={active:wide,historyOpen:false};
  h.c.workspaceSelfPaintRows();await h.frame();assert.equal(h.requests.length,0);assert.equal(h.api.snapshot().changes[0].unseen,true);
  folded=false;h.c.WSO.historyOpen=true;h.c.workspaceSelfPaintRows();h.c.workspaceSelfPaintRows();await h.frame();
  assert.deepEqual(h.requests.map(([url,body])=>[url,body.generation]),[['/officer/self/seen',2]]);assert.equal(h.api.snapshot().changes[0].unseen,false);
  h.c.workspaceSelfPaintRows();await h.frame();assert.equal(h.requests.length,1);
 }
});
test('queued seen rechecks closing, owner, visibility and scroll before posting',async()=>{
 for(const retire of ['closed','owner','hidden','scrolled','motion','transparent']){
  const h=visibilityHarness();h.c.workspaceSelfPaintRows();assert.equal(h.frames.length,1);
  if(retire==='closed')h.c.WSO={active:true,historyOpen:false};
  if(retire==='owner'){h.c.KEY='another-fictional-owner';h.c.keyChecked=h.c.KEY;}
  if(retire==='hidden')h.c.document.hidden=true;
  if(retire==='scrolled')h.row.getBoundingClientRect=()=>({top:310,bottom:330,left:10,right:400});
  if(retire==='motion')h.c.workspaceOfficerMotionBefore={current:{}};
  if(retire==='transparent')h.c.getComputedStyle=()=>({visibility:'visible',display:'block',opacity:'0'});
  await h.frame();assert.equal(h.requests.length,0,retire);assert.equal(h.c.workspaceSelfState().seen.has(2),false,retire);
 }
});
test('using Undo in a closed box acknowledges the original without waiting for opening',async()=>{
 const h=visibilityHarness();h.c.ofEl.classList.contains=name=>name==='fold';let undone=null;h.c.workspaceSelfState().client.undo=async g=>{undone=g;};
 h.c.workspaceSelfUndo(2);await h.frame();assert.equal(undone,2);assert.deepEqual(h.requests.map(([url,body])=>[url,body.generation]),[['/officer/self/seen',2]]);
});
test('Undo promotes a queued visibility check even if the box closes before its frame',async()=>{
 const h=visibilityHarness();h.c.workspaceSelfPaintRows();assert.equal(h.frames.length,1);h.c.ofEl.classList.contains=name=>name==='fold';h.c.workspaceSelfState().client.undo=async()=>{};
 h.c.workspaceSelfUndo(2);await h.frame();assert.deepEqual(h.requests.map(([url,body])=>[url,body.generation]),[['/officer/self/seen',2]]);assert.equal(h.api.snapshot().changes[0].unseen,false);
});
test('sending a new ordinary question clears the page-owned stale Reply notice',async()=>{
 const h=harness();h.begin();h.api.accept({cards:[],notice:''});assert.equal(h.api.snapshot().notice,client.CHANGED);h.input.value='A new ordinary question';await h.c.ofSendOrdinary();assert.equal(h.api.snapshot().notice,'');assert.equal(h.payload().approve,undefined);
});

const savedHistory=between('function ofSave(){','function ofSavedSources(');
const historyLine=html.split('\n').find(line=>line.startsWith('function ofHistory('));
const requestHistoryLine=html.split('\n').find(line=>line.startsWith('function ofRequestHistory('));
const historyId='11111111-1111-4111-8111-111111111111';
function reloadHarness(saved,descriptor={...change(2,'change'),request_id:historyId}){
 const h=harness(),cache=new Map(),c=h.c,posts=[];let finish;
 c.ofLog={};c.store={getItem:key=>cache.get(key),setItem:(key,value)=>cache.set(key,value)};c.OF.day=new Date().toDateString();c.cuMeta=value=>value;c.ofContextValid=value=>value;c.ofReceipt=value=>value;c.ofVerification=value=>value;c.ofWarnings=value=>value||[];c.nearEnd=()=>true;c.OF_SCROLL_TOLERANCE=8;c.ofScrollToLatest=()=>{};c.ofSavedSources=()=>{};c.ofParas=value=>value;c.ofWarningMarkup=()=>'';c.clock=String;
 c.ofAdd=(role,body,meta={})=>{const row={el:{},context:meta.context,ts:meta.ts};c.CU.nodes.set(meta.id,row);h.calls.push(['loaded',role,body,meta]);return row.el;};
 c.fetch=async(url,options)=>{posts.push([url,options?.body&&JSON.parse(options.body)]);if(url==='/officer/self/history')return new Promise(resolve=>{finish=()=>resolve({ok:true,json:async()=>({entries:descriptor?[{request_id:historyId,self_change:descriptor}]:[]})});});return {ok:true,json:async()=>({seen:true})};};
 vm.runInContext(historyLine+'\n'+requestHistoryLine+'\n'+savedHistory,c);
 cache.set('liveRoomShift',JSON.stringify(saved||{day:c.OF.day,turns:[{role:'assistant',content:'An earlier fictional answer',context:{scope:'room'},self_request_id:historyId}],ui:[{id:'turn:saved-answer',ts:42}]}));
 return {...h,cache,posts,finish:()=>finish(),async settle(){for(let n=0;n<16;n++)await Promise.resolve();}};
}
test('save and real reload restore the authoritative change under its original answer',async()=>{
 const h=reloadHarness();h.c.ofLoad();await h.settle();assert.deepEqual(h.posts.map(([url,body])=>[url,plain(body)]),[['/officer/self/history',{request_ids:[historyId]}]]);assert.equal(h.api.snapshot().changes.length,0,'cached claims never paint an action before the record read');h.finish();await h.settle();
 assert.equal(h.api.snapshot().changes[0].generation,2);assert.equal(h.api.snapshot().changes[0].undo_available,true);assert.deepEqual(plain(h.c.workspaceSelfState().placement.get(2)),{context:{scope:'room'},ts:42.00001});assert.equal(h.posts.filter(([url])=>url.endsWith('/seen')).length,0,'restoring is not seeing');
 h.c.ofSave();const saved=JSON.parse(h.cache.get('liveRoomShift'));assert.equal(saved.turns[0].self_request_id,historyId);assert.equal(saved.turns[0].self_change,undefined);
 h.c.workspaceSelfUndo(2);await h.settle();assert(h.posts.some(([url,body])=>url==='/officer/self/undo'&&body.generation===2));
});
test('old receipt request IDs restore safely, while refs stay out of ordinary model turns',()=>{
 const h=reloadHarness();const source=[{role:'assistant',content:'Earlier answer',receipt:{payload:{evidence:{history_request_id:historyId}}}},{role:'user',content:'Question',self_request_id:historyId},{role:'assistant',content:'Invalid reference',self_request_id:'not-an-id',self_change:change()}];
 const saved=h.c.ofHistory(source);assert.equal(saved[0].self_request_id,historyId);assert.equal(saved[1].self_request_id,undefined);assert.equal(saved[2].self_request_id,undefined);assert.equal(saved[2].self_change,undefined);assert(!JSON.stringify(h.c.ofRequestHistory(source)).includes('self_request_id'));
});
test('restored Undone is retained and an unreadable record adds no line',async()=>{
 for(const descriptor of [{...change(2,'change'),request_id:historyId,undone:true,undo_available:false},null]){
  const h=reloadHarness(undefined,descriptor);h.c.ofLoad();await h.settle();h.finish();await h.settle();
  if(descriptor){assert.equal(h.api.snapshot().changes[0].undone,true);assert.equal(h.api.snapshot().changes[0].undo_available,false);}else assert.equal(h.api.snapshot().changes.length,0);
 }
});
test('history restore ignores a late response after owner change or answer removal',async()=>{
 for(const retired of ['owner','answer']){const h=reloadHarness();h.c.ofLoad();await h.settle();if(retired==='owner'){h.c.KEY='another-fictional-owner';h.c.keyChecked=h.c.KEY;}else h.c.OF.turns=[];h.finish();await h.settle();assert.equal(h.api.snapshot().changes.length,0,retired);}
});
test('live change binds its request ID only to the exact saved assistant row',()=>{
 const h=harness(),ui={id:'turn:answer',ts:75},turn={role:'assistant',content:'Fictional answer',ui};h.c.OF.turns.push(turn);h.c.workspaceSelfAccept({self_change:{...change(2,'change'),request_id:historyId}},{dispatchId:historyId,replyUI:ui,history:{scope:'room'}});assert.equal(turn.self_request_id,historyId);
});

test('a foreign unseen change cannot bind or move from its own answer to a later card answer',async()=>{
 const h=reloadHarness(),uiA={id:'turn:answer-a',ts:10},uiB={id:'turn:answer-b',ts:20},other='22222222-2222-4222-8222-222222222222';
 const a={role:'assistant',content:'Answer A',context:{scope:'room'},ui:uiA},b={role:'assistant',content:'Answer B proposes a card',context:{scope:'room'},ui:uiB};h.c.OF.turns=[a,b];
 h.c.workspaceSelfAccept({self_change:{...change(2,'change'),request_id:historyId}},{dispatchId:historyId,replyUI:uiA,history:a.context});
 h.c.workspaceSelfAccept({self_change:{...change(2,'change'),request_id:historyId},self_proposals:[card()]},{dispatchId:other,replyUI:uiB,history:b.context});
 assert.equal(a.self_request_id,historyId);assert.equal(b.self_request_id,undefined);assert.equal(h.c.workspaceSelfState().placement.get(2).ts,10.00001);
 h.c.ofSave();const saved=JSON.parse(h.cache.get('liveRoomShift')),again=reloadHarness(saved);again.c.ofLoad();await again.settle();assert.deepEqual(plain(again.posts[0][1]),{request_ids:[historyId]});again.finish();await again.settle();assert.equal(again.c.workspaceSelfState().placement.get(2).ts,10.00001);
 h.c.OF.turns=[b];h.c.ofSave();const alone=reloadHarness(JSON.parse(h.cache.get('liveRoomShift')));alone.c.ofLoad();await alone.settle();assert.equal(alone.posts.length,0,'an evicted original must not make a foreign line appear under B');
});
test('a matching own receipt binds a change, and repairs an older conflicting saved reference',()=>{
 const h=reloadHarness(),own='22222222-2222-4222-8222-222222222222',ui={id:'turn:receipt-answer',ts:12},receipt={payload:{evidence:{history_request_id:own}}},turn={role:'assistant',content:'Own answer',ui,receipt};h.c.OF.turns=[turn];
 h.c.workspaceSelfAccept({self_change:{...change(3,'change'),request_id:own},receipt},{replyUI:ui,history:{scope:'room'}});assert.equal(turn.self_request_id,own);
 const sanitized=h.c.ofHistory([{...turn,self_request_id:historyId}]);assert.equal(sanitized[0].self_request_id,own);
});
function restoredApplies(saved,descriptors){
 const h=reloadHarness(saved);h.c.fetch=async(url,options)=>{const body=options?.body&&JSON.parse(options.body);h.posts.push([url,body]);return {ok:true,json:async()=>url==='/officer/self/history'?{entries:descriptors.filter(change=>body.request_ids.includes(change.request_id)).map(self_change=>({request_id:self_change.request_id,self_change}))}:url==='/officer/self/undo'?{self_change:{...change(20,'undo'),request_id:body.op_id}}:{seen:true}};};return h;
}
test('two confirmed button Applies survive save/reload at their original line positions and retain Undo',async()=>{
 const h=reloadHarness(),ui={id:'turn:proposal',ts:10};h.c.OF.turns=[{role:'assistant',content:'A fictional proposal',ui,context:{scope:'room'}}];const confirmed=[];
 h.c.fetch=async(url,options)=>{const body=JSON.parse(options.body);h.posts.push([url,body]);const descriptor={...change(5+confirmed.length,'apply'),request_id:body.op_id};confirmed.push(descriptor);return {ok:true,json:async()=>({self_change:descriptor})};};
 await h.api.apply(card().id);h.api.accept({cards:[card()]});await h.api.apply(card().id);
 const saved=JSON.parse(h.cache.get('liveRoomShift'));assert.equal(saved.self_changes.length,2);assert.equal(saved.turns[0].self_request_id,undefined);assert(saved.self_changes.every(ref=>Object.keys(ref).sort().join(',')==='context,request_id,ts'));
 const again=restoredApplies(saved,confirmed);again.c.ofLoad();await again.settle();assert.deepEqual(again.api.snapshot().changes.map(x=>x.generation),[5,6]);
 for(const descriptor of confirmed){const ref=saved.self_changes.find(x=>x.request_id===descriptor.request_id);assert.deepEqual(plain(again.c.workspaceSelfState().placement.get(descriptor.generation)),{context:ref.context,ts:ref.ts});}
 again.c.workspaceSelfUndo(5);await again.settle();assert(again.posts.some(([url,body])=>url==='/officer/self/undo'&&body.generation===5));again.c.ofSave();assert.equal(JSON.parse(again.cache.get('liveRoomShift')).self_changes.length,2,'Undo creates no persisted second line');
});
test('typed yes saves its confirmed Apply without inventing an assistant turn or losing the ordinary draft',async()=>{
 const h=reloadHarness();h.begin();h.input.value='yes, please add';let confirmed;
 h.c.post=async(route,body)=>{h.calls.push(['post',route,body]);confirmed={...change(5,'apply'),request_id:body.request_id};return {ok:true,json:async()=>({self_change:confirmed})};};
 await h.c.ofSendOrdinary();const saved=JSON.parse(h.cache.get('liveRoomShift'));assert.equal(saved.self_changes.length,1);assert.equal(saved.self_changes[0].request_id,confirmed.request_id);assert(h.c.OF.turns.every(turn=>turn.role==='user'));assert.equal(h.input.value,h.original.value);assert.deepEqual([h.input.selectionStart,h.input.selectionEnd,h.input.selectionDirection],[3,13,'backward']);
 const again=restoredApplies(saved,[confirmed]);again.c.ofLoad();await again.settle();assert.equal(again.api.snapshot().changes[0].undo_available,true);assert.equal(again.c.workspaceSelfState().placement.get(5).ts,saved.self_changes[0].ts);
 const undone=restoredApplies(saved,[{...confirmed,undone:true,undo_available:false}]);undone.c.ofLoad();await undone.settle();assert.equal(undone.api.snapshot().changes[0].undone,true);assert.equal(undone.api.snapshot().changes[0].undo_available,false);
});
test('uncertain or lost button Apply responses do not save a confirmed reference',async()=>{
 for(const phase of ['lost','unconfirmed','foreign']){const h=reloadHarness();h.c.fetch=async(url,options)=>{if(phase==='lost')throw Error('Fictional lost response');const body=JSON.parse(options.body);return {ok:true,json:async()=>({self_change:{...change(5,'apply'),request_id:phase==='foreign'?historyId:body.op_id,durable:phase!=='unconfirmed'}})};};await h.api.apply(card().id);h.c.ofSave();assert(!JSON.parse(h.cache.get('liveRoomShift')).self_changes?.length,phase);}
});
test('saved Apply refs are bounded and contain no cached descriptor authority',()=>{
 const h=reloadHarness();for(let n=1;n<=45;n++)h.c.workspaceSelfConfirmedApply({...change(n,'apply'),request_id:'33333333-3333-4333-8333-'+String(n).padStart(12,'0')},{source:'reply',placement:{context:{scope:'room'},ts:n}});
 const saved=JSON.parse(h.cache.get('liveRoomShift'));assert.equal(saved.self_changes.length,40);assert.equal(saved.self_changes[0].ts,6);assert(saved.self_changes.every(ref=>Object.keys(ref).sort().join(',')==='context,request_id,ts'));
 h.c.workspaceSelfConfirmedApply({...change(45,'apply'),request_id:saved.self_changes.at(-1).request_id},{source:'reply',placement:{context:{scope:'room'},ts:1000}});h.c.ofSave();assert.equal(JSON.parse(h.cache.get('liveRoomShift')).self_changes.at(-1).ts,45,'a replay preserves its first placement');
});
test('a confirmed button response after navigation is saved without reviving retired view or draft',async()=>{
 const h=reloadHarness();let finish;h.c.fetch=async(url,options)=>new Promise(resolve=>{const body=JSON.parse(options.body);finish=()=>resolve({ok:true,json:async()=>({self_change:{...change(5,'apply'),request_id:body.op_id}})});});
 const applying=h.api.apply(card().id);await h.settle();h.c.OFUI.scope='station';h.c.target='fictional-other-desk';h.api.snapshot();const draft=h.input.value;finish();await applying;
 assert.equal(h.api.snapshot().changes.length,0);assert.equal(h.input.value,draft);assert.equal(JSON.parse(h.cache.get('liveRoomShift')).self_changes.length,1);
});

test('button Apply after midnight uses the existing new-day transition and restores its confirmed line',async()=>{
 const h=reloadHarness();h.c.OF.day='Earlier fictional day';h.c.OF.turns=[{role:'assistant',content:'Yesterday',ui:{id:'turn:yesterday',ts:1}}];
 vm.runInContext(html.split('\n').find(line=>line.startsWith('function ofDay(){')),h.c);
 let confirmed;h.c.fetch=async(url,options)=>{const body=JSON.parse(options.body);confirmed={...change(5,'apply'),request_id:body.op_id};return {ok:true,json:async()=>({self_change:confirmed})};};
 await h.api.apply(card().id);const saved=JSON.parse(h.cache.get('liveRoomShift'));assert.equal(saved.day,new Date().toDateString());assert.equal(saved.turns.length,0);assert.equal(saved.self_changes.length,1);
 const again=restoredApplies(saved,[confirmed]);again.c.ofLoad();await again.settle();assert.equal(again.api.snapshot().changes[0].generation,5);
});
test('a new checked owner cannot serialize the previous owner\'s Apply references',()=>{
 const h=reloadHarness();h.c.workspaceSelfConfirmedApply({...change(5,'apply'),request_id:historyId},{source:'reply',placement:{context:{scope:'room'},ts:10}});assert.equal(JSON.parse(h.cache.get('liveRoomShift')).self_changes.length,1);
 h.c.KEY='another-fictional-owner';h.c.keyChecked=h.c.KEY;h.c.ofSave();assert(!JSON.parse(h.cache.get('liveRoomShift')).self_changes?.length);
});
test('authoritative placement updates the rendered CU row even when its change metadata is unchanged',()=>{
 const h=harness(),c=h.c,node=()=>({remove(){},replaceWith(){},contains(){return false;}});c.document.createElement=node;c.ofEl.querySelector=()=>null;c.cuPaint=()=>{};c.MotetSelfView={...c.MotetSelfView,change:node};
 vm.runInContext(between('function workspaceSelfPaint(){','function workspaceSelfLineVisible('),c);
 h.api.accept({cards:[],unseen:[{...change(2,'change'),request_id:historyId}]});const row=c.CU.nodes.get('self:change:2'),el=row.el;
 const placement={context:{scope:'station',agent:'c:11111111-1111-4111-8111-111111111111'},ts:12};c.workspaceSelfState().placement.set(2,placement);c.workspaceSelfPaint();
 assert.equal(c.CU.nodes.get('self:change:2').el,el,'updating placement keeps the existing line node');assert.equal(row.ts,12);assert.deepEqual(plain(row.context),placement.context);
 c.workspaceSelfPaint();assert.equal(row.ts,12,'a later poll does not move the line again');
});


test('ordinary error immediately merges server receipts while preserving error and held handoff',async()=>{
 for(const held of [false,true]){
  const h=harness(),messages=[{request_id:'fictional-message',state:'queued'}],controls=[{request_id:'fictional-control',state:'acknowledged'}];
  let handoffs=0;h.c.officerEngineHeld=(answer)=>{handoffs++;assert.equal(!!answer.engine_state,held);};
  h.c.ofMessageMerge=rows=>h.calls.push(['messages',rows]);h.c.ofControlMerge=rows=>h.calls.push(['controls',rows]);
  h.c.post=async(route,body)=>{h.calls.push(['post',route,body]);return {ok:true,json:async()=>({error:'Fictional answer failed.',messages,controls,...(held?{engine_state:{state:'held'}}:{})})};};
  h.input.value='Ask Atlas.';await h.c.ofSendOrdinary();
  assert.equal(handoffs,1);assert.equal(h.calls.filter(row=>row[0]==='post').length,1);
  assert.deepEqual(h.calls.find(row=>row[0]==='messages')[1],messages);assert.deepEqual(h.calls.find(row=>row[0]==='controls')[1],controls);
  assert(h.calls.some(row=>row[0]==='row'&&row[2].includes('Fictional answer failed.')));
  assert.equal(h.calls.filter(row=>row[0]==='answer').length,0,'No invented successful answer replaces the error.');
 }
});

test('automatic engine error immediately merges receipts and refuses stale owner projection',async()=>{
 for(const stale of [false,true]){
  const h=harness(),request={dispatchId:'fictional-answer',history:{scope:'room'},evidenceEpoch:0};
  h.c.OENGINE={pending:request};h.c.ofMessageMerge=rows=>h.calls.push(['messages',rows]);h.c.ofControlMerge=rows=>h.calls.push(['controls',rows]);
  vm.runInContext(between('async function officerEngineAnswer(','function officerEngineHeld('),h.c);
  const messages=[{request_id:'fictional-message',state:'queued'}],controls=[{request_id:'fictional-control',state:'acknowledged'}];
  await h.c.officerEngineAnswer({request_id:'fictional-answer',error:'Fictional engine failed.',messages,controls},stale?'another-owner':h.c.KEY);
  assert.equal(h.calls.filter(row=>row[0]==='messages').length,stale?0:1);assert.equal(h.calls.filter(row=>row[0]==='controls').length,stale?0:1);
  if(!stale){assert.deepEqual(h.calls.find(row=>row[0]==='messages')[1],messages);assert.deepEqual(h.calls.find(row=>row[0]==='controls')[1],controls);}
  assert(h.calls.some(row=>row[0]==='row'&&row[2].includes('Fictional engine failed.')));
  assert.equal(h.calls.filter(row=>row[0]==='post').length,0);assert.equal(h.c.OENGINE.pending,null);
 }
});
