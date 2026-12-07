'use strict';
// Consumer-unit proof uses the concrete client contract examples, actual page code and
// deferred client callbacks. It does not qualify the separate HTTP/client integration.
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const {ownerFixture,ownerStartupChecks}=require('./officer_document_fixture_process.js');
const html=fs.readFileSync(path.join(__dirname,'../src/web/index.html'),'utf8').replace(/\r\n?/g,'\n');
const region=html.split('/* Workspace live Officer documents: separate asynchronous owner-resource consumer. */')[1].split('/* end Workspace live Officer documents */')[0];
function source(name){const a=html.indexOf('function '+name+'('),b=html.indexOf('\nfunction ',a+10);return html.slice(a,b);}
const leaf=['workspaceAttachmentsText','workspaceAttachmentsElement','workspaceAttachmentsButton','workspaceAttachmentsIcon','workspaceAttachmentsBytes','workspaceAttachmentsCreateName','workspaceAttachmentsManagementIcon'].map(source).join('\n');
const copy=v=>JSON.parse(JSON.stringify(v)),defer=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {promise,resolve,reject}},tick=async()=>{for(let i=0;i<8;i++)await Promise.resolve()};
const ids={draft:'1'.repeat(32),file:'2'.repeat(32),message:'3'.repeat(32),request:'4'.repeat(32),answer:'5'.repeat(32),conversation:'6'.repeat(32)};
function file(retained=false){return {...(retained?{admissionRequestId:null}:{}),id:ids.file,name:'fictional.pdf',mediaType:'application/pdf',bytes:40,state:retained?null:'ready',error:null,sourceGeneration:retained?null:1,preparationKind:'officer_direct',available:retained,retainedAt:retained?102:null,messageId:retained?ids.message:null,reason:null,officerDelivery:retained?{state:'confirmed',requestId:ids.request}:null,previewHandle:retained?'current-file-handle':null,progress:null};}
function request(){return {requestId:ids.request,draftId:null,canAbandon:false,abandoned:false,state:'answered',failure:null,notAskedReason:null,officerDelivery:{state:'confirmed',requestId:ids.request},answerId:ids.answer,question:'What does this fictional document say?',createdAt:103,analysisOnly:true};}
function answer(){return {answeredAt:105,priorAnswerWindow:null,suppliedFileIds:[ids.file],id:ids.answer,requestId:ids.request,state:'available',text:'A fictional answer without a citation.',model:{id:'claude-haiku-5-5',label:'Haiku 5.5'},analysisOnly:true,sourceValidation:'current',citations:[]};}
function snapshot(documents=true){return {pendingMatch:null,usableFileCount:documents?1:0,schemaVersion:1,fixture:false,revision:0,complete:true,context:{scopeId:'room',modelId:'claude-haiku-5-5'},routing:documents?'documents':'ordinary',available:true,reason:null,conversation:documents?{id:ids.conversation,scopeId:'room'}:null,limits:{fileBytes:300000,draftBytes:300000,fileCount:5,officerTextCharacters:4000,documentEncodedBytes:524288},formats:['application/pdf','image/png'],busy:false,uncertain:false,error:null,draft:null,savedDrafts:[],uploads:[],lastSend:null,files:documents?[file(true)]:[],requests:documents?[request()]:[],answers:documents?[answer()]:[],preview:null,documentsEnabled:true,management:{available:documents,complete:documents,page:documents?1:0,files:documents?[managementFile()]:[],firstHandle:documents?'first-page':null,previousHandle:null,nextHandle:null},deletions:[],deletion:null};}
function managementFile(){return {id:ids.file,name:'fictional.pdf',mediaType:'application/pdf',bytes:40,available:true,hasUnresolvedQuestion:false,managementGeneration:0,deletionId:null,canDelete:true,operationHandle:null};}
function removal(state='confirm'){return {id:'7'.repeat(32),fileId:ids.file,conversationId:ids.conversation,scopeId:'room',name:'fictional.pdf',bytes:40,revision:1,state,releasedBytes:state==='deleted'?40:0,sourceUnavailable:state!=='confirm',hasUnresolvedQuestion:false,removedAt:state==='deleted'?1700000000:null,reason:state==='partial_failure'?'identity_changed':state==='unknown'?'removal_unconfirmed':null,canConfirm:state==='confirm',operationHandle:'operation-one',uncertain:false};}
function withRemoval(s,state='confirm',uncertain=false,handle=state==='confirm'?'confirm-one':null){const op={...removal(state),scopeId:s.context.scopeId,conversationId:s.conversation.id,uncertain};s.deletions=[op];s.deletion={...op,confirmationHandle:handle,confirmation:{copyCount:1,scope:'watch_original',retained:['original_file','provider_copies','conversation_messages']}};Object.assign(s.management.files[0],{deletionId:op.id,operationHandle:op.operationHandle,managementGeneration:1,available:!op.sourceUnavailable,canDelete:false});return s;}
function draft(){return {id:ids.draft,text:'Read this fictional document.',state:'active',revision:4,writerGeneration:1,readOnly:false,files:[file()],createdAt:100,updatedAt:101};}
class Node{
 constructor(doc,tag='div'){this.doc=doc;this.tagName=tag.toUpperCase();this.childNodes=[];this.parentNode=null;this.attributes={};this.className='';this.style={};this._text='';this.value='';this.hidden=false;this.disabled=false;this.readOnly=false;this.maxLength=4000;this.selectionStart=this.selectionEnd=0;this.selectionDirection='none';this.handlers=new Map();this.scrollHeight=600;this.clientHeight=300;this.scrollTop=300;this.open=false;this.classList={add:n=>{if(!this.classList.contains(n))this.className+=' '+n},remove:n=>{this.className=this.className.split(' ').filter(x=>x!==n).join(' ')},contains:n=>this.className.split(' ').includes(n)};}
 get isConnected(){return this===this.doc.documentElement||!!this.parentNode?.isConnected}get children(){return this.childNodes}get lastElementChild(){return this.childNodes.at(-1)||null}get parentElement(){return this.parentNode}get nextSibling(){return this.parentNode?.childNodes[this.parentNode.childNodes.indexOf(this)+1]||null}
 append(...nodes){for(const n of nodes){n.remove();this.childNodes.push(n);n.parentNode=this;}}insertBefore(n,next){n.remove();const i=this.childNodes.indexOf(next);this.childNodes.splice(i<0?this.childNodes.length:i,0,n);n.parentNode=this;}remove(){if(this.parentNode){this.parentNode.childNodes=this.parentNode.childNodes.filter(n=>n!==this);this.parentNode=null;}}replaceChildren(...nodes){for(const n of [...this.childNodes])n.remove();this._text='';this.append(...nodes);}
 set textContent(v){this.replaceChildren();this._text=String(v)}get textContent(){return this._text+this.childNodes.map(n=>n.textContent).join('')}setAttribute(k,v){this.attributes[k]=String(v)}getAttribute(k){return this.attributes[k]??null}removeAttribute(k){delete this.attributes[k]}
 contains(n){return n===this||this.childNodes.some(c=>c.contains(n))}all(){return this.childNodes.flatMap(n=>[n,...n.all()])}querySelectorAll(q){return this.all().filter(n=>q==='button'?n.tagName==='BUTTON':q.startsWith('.')?n.classList.contains(q.slice(1)):false)}querySelector(q){return this.querySelectorAll(q)[0]||null}closest(q){for(let n=this;n;n=n.parentNode)if(q.split(',').some(s=>n.tagName===s.toUpperCase()||s.startsWith('.')&&n.classList.contains(s.slice(1))))return n;return null}
 addEventListener(t,f){const a=this.handlers.get(t)||[];a.push(f);this.handlers.set(t,a)}removeEventListener(t,f){this.handlers.set(t,(this.handlers.get(t)||[]).filter(x=>x!==f))}event(t,extra={}){const e={target:this,preventDefault(){this.prevented=true},stopPropagation(){},stopImmediatePropagation(){},...extra};for(const f of this.handlers.get(t)||[])f(e);return e}click(){if(!this.disabled)this.onclick?.({target:this})}focus(){this.doc.activeElement=this}setSelectionRange(a,b,d){this.selectionStart=a;this.selectionEnd=b;this.selectionDirection=d}getClientRects(){return this.isConnected&&!this.hidden?[{}]:[]}getBoundingClientRect(){return {top:0,bottom:300,left:0,right:400,width:400,height:300}}showModal(){this.open=true}close(){this.open=false}
}
function harness({state=snapshot(),pendingState=null,pendingFailure=null,captureReceipt=true,gate={schemaVersion:1,selected_model:'claude-haiku-5-5',selection_available:true,attachments_enabled:true,documents_enabled:true},gateWait=null,gateFetch=null,clientConnectWait=null,runtime=null,mutate=x=>x}={}){
 const doc={hidden:false,activeElement:null,createElement(t){return new Node(this,t)},createElementNS(_,t){return this.createElement(t)},createTextNode(t){const n=this.createElement('text');n.textContent=t;return n}};const events=new Node(doc);doc.addEventListener=events.addEventListener.bind(events);doc.removeEventListener=events.removeEventListener.bind(events);doc.event=events.event.bind(events);doc.documentElement=new Node(doc,'html');doc.body=new Node(doc,'body');doc.documentElement.append(doc.body);
 const log=new Node(doc),row=new Node(doc),compose=new Node(doc),input=new Node(doc,'textarea'),send=new Node(doc,'button');input.value='ordinary draft';input.selectionStart=3;input.selectionEnd=7;doc.body.append(log,row);row.append(compose,send);compose.append(input);const native=new Node(doc);native.textContent='Native approval';log.append(native);
 const scope=new Node(doc);doc.body.append(scope);
 let receipt=pendingState,journalCallbacks=null;
 const stateOfReceipt=()=>({status:pendingFailure?'unavailable':'ready',receipt,error:pendingFailure});
 const publishReceipt=r=>{receipt=r;journalCallbacks?.changed(stateOfReceipt());return receipt;};
 const journal={
  sync:async()=>{publishReceipt(receipt);return stateOfReceipt();},snapshot:stateOfReceipt,dispose(){},invalidate(){},
  async capture(payload){return publishReceipt({...payload,scopeId:env.scopeId,route:'files',phase:'captured',requestId:null});},
  async markPrepare(id,conversationId){assert.equal(receipt.id,id);return publishReceipt({...receipt,conversationId,phase:'prepare_may_have_started'});},
  async recordPrepared(id,requestId){assert.equal(receipt.id,id);return publishReceipt({...receipt,requestId});},
  async markExecute(id,requestId){assert.equal(receipt.id,id);return publishReceipt({...receipt,requestId,phase:'execute_may_have_started'});},
  async settle(id){assert.equal(receipt.id,id);return publishReceipt(null);}
 };
 const placement={};const env={workspace:true,demo:false,key:runtime?.key||'fictional-owner',locked:false,claiming:false,recipient:'watch',scopeId:'room',hidden:false,history:false,modelBusy:false,surface:'room'},calls=[],clients=[],frames=new Map();let frame=0,time=0,timerSerial=0;const timers=new Map();
 const context={console,document:doc,URLSearchParams,AbortController,Date,WORKSPACE:true,DEMO:false,KEY:env.key,locked:false,claiming:false,OFUI:{recipient:'watch',scope:'room'},OFE:{eraseEpoch:0},OF:{turns:[],busy:false},CU:{drafts:new Map()},ofIn:input,ofLog:log,ofEl:doc.body,OFM:{records:new Map()},A:{},CU_NATIVE:0,ofCurrent:()=>({history:{scope:'room'},context:{scope:'room'}}),ofSnapshot:(scope)=>({history:{scope},context:{scope}}),ofDay(){calls.push('ofDay')},ofAdd(){calls.push('ofAdd')},ofAttributed:(_,v)=>v,ofContextPaint(){calls.push('nativePaint')},ofProgressPaint(){},ofStatus(){},ofRequestHistory:v=>v,ofSave(){calls.push('ofSave')},ofMessageSave(){calls.push('ofMessageSave')},ofReplyNotice(){},ofSt:{textContent:''},cuTarget:()=>null,cuTurnMeta:()=>({ts:1}),cuDraftKey:()=>env.scopeId,post(p,data){calls.push(['nativePost',p,data]);return Promise.resolve({ok:false,status:418,text:async()=>''})},crypto:runtime?.crypto||{randomUUID:()=> 'fictional'},setTimeout,clearTimeout};
 vm.createContext(context);vm.runInContext(html.split('\n').filter(line=>line.startsWith('const str=')||line.startsWith('const esc=')).join('\n')+'\n'+leaf+'\n'+mutate(region)+';this.api={merge:workspaceLiveDocumentsMergeRows,validate:workspaceLiveDocumentsSnapshot,bytes:workspaceLiveDocumentsBytes,outcome:workspaceLiveDocumentsOutcome,refusal:workspaceLiveDocumentsRefusal,sizeIssue:workspaceLiveDocumentsSizeIssue,sizeBlock:workspaceLiveDocumentsSizeBlock,create:createWorkspaceOfficerDocumentsController};',context);
 function factory(options){let value=copy(state),revision=0;const waits=new Map();const c={options,waits,emit(next=value){value=copy(next);value.revision=++revision;value.usableFileCount=value.complete&&value.documentsEnabled&&value.context?.modelId!=null?value.files.filter(f=>f.available).length:null;options.changed(copy(value));return copy(value)},snapshot:()=>copy(value),invalidate(){calls.push('invalidate');},dispose(){calls.push('dispose')},connect(selection){calls.push(['connect',selection]);value.context={scopeId:selection.scopeId,modelId:selection.modelId};if(typeof selection.documentsEnabled==='boolean')value.documentsEnabled=selection.documentsEnabled;if(!value.documentsEnabled||selection.modelId===null){value.available=false;value.limits=null;value.formats=[];value.files=[];value.requests=[];value.answers=[];value.draft=null;value.savedDrafts=[];value.complete=false;value.preview=null;}if(value.conversation)value.conversation.scopeId=selection.scopeId;return clientConnectWait?clientConnectWait.promise.then(()=>c.emit(value)):Promise.resolve(c.emit(value));}};
 for(const name of ['addFiles','addRefused','remove','removeUpload','editText','resume','send','abandon','refresh','preview','closePreview','managementPage','prepareDeletion','confirmDeletion','openDeletion'])c[name]=(...args)=>{calls.push([name,...args]);const d=defer();waits.set(name,d);if(['prepareDeletion','openDeletion','managementPage','confirmDeletion'].includes(name)){value.busy=true;if(name==='confirmDeletion'){value.complete=false;value.answers=[];value.preview=null;value.files.forEach(f=>f.previewHandle=null);if(value.deletion)value.deletion.confirmationHandle=null;}c.emit(value);}if(name==='send'){
  const [question,hooks]=args;
  if(captureReceipt&&hooks?.canCapture()){
   const captured=publishReceipt({id:'4b1bd3d4-7eb6-48cd-8daa-12bb9c44495a',conversationId:value.conversation?.id||null,draftId:value.draft?.id||null,scopeId:env.scopeId,question,files:[...(hooks.keptFiles||[]),...(value.draft?.files||[])].map(({id,name})=>({id,name})),phase:'captured',requestId:null,submittedAt:107});
   assert.equal(hooks.onCaptured(captured),true);
  }
  value.busy=true;value.lastSend={text:question,requestId:null,retained:false};c.emit(value);
 }if(name==='refresh'){value.busy=true;value.complete=false;value.answers=[];value.files.forEach(f=>f.previewHandle=null);value.preview=null;c.emit(value);}return d.promise;};c.closeDeletion=()=>{calls.push(['closeDeletion']);value.deletion=null;return Promise.resolve(c.emit(value));};clients.push(c);return c;}
 const controller=context.api.create({placement:()=>placement,scope:()=>scope,askOrdinarySuggestion:text=>context.ofSendOrdinary(text),
 journalFactory:callbacks=>{
   journalCallbacks=callbacks;
   if(!runtime)return journal;
   const storage=new Map();
   const {createOfficerDocumentPending}=require('../src/web/officer-document-pending.js');
   return createOfficerDocumentPending({...callbacks,crypto:runtime.crypto,
    storage:{getItem:key=>storage.get(key)??null,setItem:(key,value)=>storage.set(key,value),removeItem:key=>storage.delete(key)},
    locks:{request:async(key,options,fn)=>fn({name:key})}});
 },
 environment:()=>env,document:doc,input,log,row,compose,send,fetch:async(p,options)=>{calls.push(['fetch',p,options]);if(runtime)return runtime.fetch(p,options);if(gateFetch)return gateFetch(p,options);if(gateWait)await gateWait.promise;return {ok:true,json:async()=>copy(gate)}},clientFactory:()=>runtime?(options=>{const c=runtime.create({...options,changed:value=>{options.changed(value);runtime.changed(value)}});clients.push(c);return c}):factory,crypto:context.crypto,AbortController,now:()=>time,setTimeout:(f,ms)=>{timers.set(++timerSerial,{f,at:time+ms});return timerSerial},clearTimeout:id=>timers.delete(id),frame:f=>{frames.set(++frame,f);return frame},cancelFrame:id=>frames.delete(id),fixtureActive:()=>false});
 context.workspaceLiveDocumentsController.current=controller;
 // These are the actual native entry handlers, not a surrogate dispatch path.
 const nativeSource=html.slice(html.indexOf('async function cuSend(){'),html.indexOf('/* officer evidence acceptance:'));
 vm.runInContext(source('cuVisible')+'\n'+source('cuDraftSave')+'\n'+source('cuDraftRestore')+'\n'+nativeSource,context);
 return {doc,env,input,send,log,native,row,compose,placement,calls,clients,controller,publishReceipt,journal,context,api:context.api,buttons:()=>doc.body.all().filter(n=>n.tagName==='BUTTON'),find:label=>{const modal=doc.body.all().find(n=>n.tagName==='DIALOG'&&n.open);return (modal?.all().find(n=>n.getAttribute('aria-label')===label))||doc.body.all().find(n=>n.getAttribute('aria-label')===label)},async mount(){controller.sync();await tick();return this;},async emit(value){clients.at(-1).emit(value);await tick();},async resolve(name,value){const c=clients.at(-1);c.waits.get(name).resolve(c.emit(value));await tick();},advance(ms){time+=ms;for(const [id,t] of [...timers])if(t.at<=time&&timers.delete(id))t.f();},frames,flush(){const pending=[...frames.values()];frames.clear();for(const f of pending)f();}};
}
let groups=0,mutants=0;async function test(name,fn){await fn();groups++;console.log('live page: '+name)}
async function kills(name,edit,proof){assert.notEqual(edit(region),region,'mutant target exists: '+name);await assert.rejects(async()=>proof(edit));mutants++;console.log('live page mutant: '+name)}
// Native Windows runs the VM proofs. The real HTTP cases use private POSIX storage.
const vmOnly = process.env.MOTET_PAGE_VM_ONLY === '1';
const privateHttpTest = vmOnly || process.platform === 'win32' ? async () => {} : test;
const privateHttpKills = vmOnly || process.platform === 'win32' ? async () => {} : kills;
if (vmOnly) console.log('Officer document page: VM-only requested; HTTP cases skipped.');
if (process.platform === 'win32') console.log('Officer document page: VM checks only on native Windows.');
(async()=>{
 await ownerStartupChecks();
 await test('Reply pauses the actual document controller without saving or restoring over either draft',async()=>{
  const s=snapshot();s.draft=draft();
  const h=await harness({state:s}).mount();
  assert.equal(h.controller.routing,'documents');
  const original=copy(h.clients[0].snapshot().draft);
  h.input.value=original.text;h.input.setSelectionRange(3,7,'backward');
  const parked={value:h.input.value,start:h.input.selectionStart,end:h.input.selectionEnd,direction:h.input.selectionDirection};
  h.context.CU.drafts.set('room',parked.value);
  h.context.workspaceSelfReplyActive=()=>h.env.selfReply===true;
  const before=h.calls.length;
  h.env.selfReply=true;h.input.value='yes, please add';h.input.setSelectionRange(1,5,'forward');
  h.input.event('input');h.input.event('compositionstart');h.input.event('compositionend');h.input.event('input');
  h.context.cuDraftSave();
  h.controller.sync();
  // A queued sync observes the pause even if the outer page has already begun
  // changing context; it must not release/reconnect the document composer here.
  h.env.scopeId='station:fictional-ada';h.controller.sync();
  h.env.scopeId='room';h.controller.sync();await tick();
  assert.equal(h.input.value,'yes, please add');
  assert.deepEqual([h.input.selectionStart,h.input.selectionEnd,h.input.selectionDirection],[1,5,'forward']);
  assert.equal(h.calls.length,before,'Reply triggered document work or a saved-draft operation');
  assert.deepEqual(copy(h.controller.state.draft),original);
  assert.deepEqual(h.clients[0].snapshot().draft,original);
  assert.equal(h.context.CU.drafts.get('room'),parked.value);
  // The Reply controller restores its parked ordinary value/caret before
  // releasing the pause. The document controller then resumes that same draft.
  h.input.value=parked.value;h.input.setSelectionRange(parked.start,parked.end,parked.direction);
  h.env.selfReply=false;h.controller.sync();await tick();
  assert.equal(h.input.value,parked.value);
  assert.deepEqual([h.input.selectionStart,h.input.selectionEnd,h.input.selectionDirection],[3,7,'backward']);
  assert.deepEqual(copy(h.controller.state.draft),original);
  assert.deepEqual(h.clients[0].snapshot().draft,original);
  assert.equal(h.calls.some(call=>Array.isArray(call)&&call[0]==='editText'),false);
  assert.equal(h.context.CU.drafts.get('room'),parked.value);
  h.input.value='A new ordinary file question after Reply.';h.input.event('input');await tick();
  const edits=h.calls.filter(call=>Array.isArray(call)&&call[0]==='editText');
  assert.deepEqual(edits,[['editText','A new ordinary file question after Reply.']]);
  const resumed=h.clients[0].snapshot();resumed.draft.text=h.input.value;
  await h.resolve('editText',resumed);
  assert.equal(h.controller.state.draft.text,'A new ordinary file question after Reply.');
 });
 await test('cold document reads finishing during Reply resume with a fresh read after cancellation',async()=>{
  for(const phase of ['capability','conversation']){
   const wait=defer(),gate={schemaVersion:1,selected_model:'claude-haiku-5-5',selection_available:true,attachments_enabled:true,documents_enabled:true};
   const state=snapshot();state.draft=draft();let fetches=0;
   const h=harness({state,clientConnectWait:phase==='conversation'?wait:null,gateFetch:async()=>{
    fetches++;if(phase==='capability'&&fetches===1)await wait.promise;
    return {ok:true,json:async()=>copy(gate)};
   }});
   h.input.value=state.draft.text;h.input.setSelectionRange(2,8,'backward');
   const saved={value:h.input.value,start:h.input.selectionStart,end:h.input.selectionEnd,direction:h.input.selectionDirection};
   h.context.CU.drafts.set('room',saved.value);h.context.workspaceSelfReplyActive=()=>h.env.selfReply===true;
   h.controller.sync();await tick();assert.equal(fetches,1);assert.equal(h.controller.state,null);
   h.env.selfReply=true;h.input.value='yes, please add';h.input.setSelectionRange(1,5,'forward');
   h.input.event('input');h.context.cuDraftSave();
   wait.resolve();await tick();
   assert.equal(h.input.value,'yes, please add');assert.deepEqual([h.input.selectionStart,h.input.selectionEnd],[1,5]);
   assert.equal(h.calls.some(call=>Array.isArray(call)&&['editText','send'].includes(call[0])),false);
   h.input.value=saved.value;h.input.setSelectionRange(saved.start,saved.end,saved.direction);
   h.env.selfReply=false;h.controller.sync();await tick();await tick();
   assert.equal(fetches,2,phase+' read did not re-arm after Reply');
   assert.equal(h.controller.state.complete,true);assert.equal(h.controller.routing,'documents');
   assert.deepEqual(copy(h.controller.state.draft),state.draft);
   assert.equal(h.find('Files').disabled,false);
   assert.equal(h.input.value,saved.value);assert.deepEqual([h.input.selectionStart,h.input.selectionEnd,h.input.selectionDirection],[2,8,'backward']);
   assert.equal(h.context.CU.drafts.get('room'),saved.value);
   assert.equal(h.calls.some(call=>Array.isArray(call)&&['editText','send'].includes(call[0])),false);
  }
 });
 await test('contract examples and malformed closed records',async()=>{const h=harness();assert.equal(h.api.validate(snapshot()),true);for(const change of [s=>s.secret='x',s=>s.context.extra=true,s=>s.files[0].capability='x',s=>s.requests[0].requestId='wrong',s=>s.answers[0].requestId='foreign',s=>s.answers[0].text=null,s=>s.files[0].progress=20,s=>s.requests[0].notAskedReason='no_question']){const s=snapshot();change(s);assert.equal(h.api.validate(s),false);}const s=snapshot();s.answers[0]={...s.answers[0],state:'source_unavailable',text:null,sourceValidation:'invalid',citations:[],suppliedFileIds:[]};assert.equal(h.api.validate(s),true);});
 async function routingProof(mutate=x=>x){
  const wait=defer(),h=harness({gateWait:wait,mutate});h.controller.sync();
  h.input.value='Ordinary while files are checked';h.context.cuDraftSave();await h.context.cuSend();
  assert.equal(h.context.OF.turns.length,1);
  assert.deepEqual(h.calls.filter(c=>Array.isArray(c)&&c[0]==='nativePost').map(c=>c[1]),['/ask']);
  assert.equal(h.calls.some(c=>Array.isArray(c)&&c[0]==='send'),false);
  wait.resolve();await tick();assert.ok(h.find('Answer from the files kept here · 1'));
  assert.match(h.log.textContent,/fictional answer/);assert.equal(h.controller.routing,'ordinary');
 }
 await test('ordinary Send works during cold checks and retained history stays visible',()=>routingProof());
 await kills('a retained conversation cannot select the file route',s=>s.replace('fileChoice||hasStaged()','fileChoice||hasStaged()||!!snapshot?.conversation'),routingProof);
 await test('last staged removal restores the earlier explicit choice',async()=>{
  for(const selected of [false,true]){
   const h=await harness().mount();if(selected)assert.ok(h.controller.chooseFiles(true));
   const staged=h.clients[0].snapshot();staged.draft=draft();await h.emit(staged);
   assert.equal(h.controller.routing,'documents');assert.equal(h.find('Answer from the files kept here · 1').disabled,true);
   h.find('Remove fictional.pdf').click();
   staged.draft.files=[];await h.resolve('remove',staged);
   assert.equal(h.controller.routing,selected?'documents':'ordinary');
   assert.equal(h.find('Answer from the files kept here · 1').disabled,false);
  }
 });
 await test('disabled new scope releases ordinary native Motet path',async()=>{const h=await harness({gate:{schemaVersion:1,selected_model:'@automatic',selection_available:true,attachments_enabled:false,documents_enabled:false}}).mount();assert.equal(h.controller.routing,'ordinary');h.input.value='ordinary question';h.context.cuDraftSave();assert.equal(h.context.CU.drafts.get('room'),'ordinary question');void h.context.ofSend();await tick();assert.deepEqual(h.calls.filter(c=>Array.isArray(c)&&c[0]==='nativePost').map(c=>c[1]),['/ask']);assert.equal(h.context.OF.turns.length,1);});
 function selectRetained(h){
  h.find('Files').click();
  const b=h.doc.body.all().find(el=>el.getAttribute?.('aria-label')?.startsWith('Use in next question'));
  assert.ok(b,'an eligible kept file has a question action');b.click();
  const dialog=h.doc.body.all().find(n=>n.tagName==='DIALOG');
  dialog.querySelectorAll('button').find(node=>node.getAttribute('aria-label')==='Close').click();
 }
 await test('kept-file changes, mixed tray, and a withdrawn answer keep exact selection',async()=>{
  const s=snapshot();
  const extra={...s.files[0],id:'c'.repeat(32),name:'other-kept.png',mediaType:'image/png',previewHandle:'preview-other'};
  const unrelated={...s.files[0],id:'d'.repeat(32),name:'unrelated.pdf',previewHandle:'preview-unrelated'};
  s.files.push(extra,unrelated);
  for(const file of [extra,unrelated])s.management.files.push({...s.management.files[0],id:file.id,name:file.name,mediaType:file.mediaType});
  s.requests[0].questionFileIds=[ids.file,extra.id];s.requests[0].draftFileIds=[];
  s.answers[0].suppliedFileIds=[ids.file,extra.id];
  const h=await harness({state:s}).mount();
  h.find('Ask a follow-up from your files').click();
  const tray=()=>h.doc.body.querySelector('.workspace-attachments-tray').textContent;
  assert.match(tray(),/Only these files go with this question.*fictional\.pdf.*other-kept\.png/s);
  assert.doesNotMatch(tray(),/unrelated/);
  h.find('Take fictional.pdf out of this question. It stays kept').click();
  assert.doesNotMatch(tray(),/fictional\.pdf/);
  h.find('Files').click();
  h.find('Use in next question — unrelated.pdf').click();
  assert.ok(h.find('Take out — unrelated.pdf'));
  h.find('Take out — unrelated.pdf').click();
  assert.ok(h.find('Use in next question — unrelated.pdf'));
  h.find('Close').click();
  const mixed=h.clients[0].snapshot();mixed.draft=draft();Object.assign(mixed.draft.files[0],{name:'new-upload.pdf',id:'e'.repeat(32)});
  await h.emit(mixed);
  assert.match(tray(),/other-kept\.png.*new-upload\.pdf/s);
  h.input.value='Read these exact files.';h.controller.send();
  assert.deepEqual(Array.from(h.calls.find(x=>Array.isArray(x)&&x[0]==='send')[2].keptFiles,f=>f.id),[extra.id]);
  const withdrawn=copy(s);withdrawn.files[0].available=false;withdrawn.files[0].previewHandle=null;
  withdrawn.management.files[0].available=false;withdrawn.management.files[0].canDelete=false;
  Object.assign(withdrawn.answers[0],{state:'source_unavailable',sourceValidation:'invalid',text:null,citations:[],suppliedFileIds:[]});
  const fresh=await harness({state:withdrawn}).mount();
  const survivor=fresh.find('other-kept.png, Given to the model');survivor.click();
  await fresh.resolve('preview',{...fresh.clients[0].snapshot(),preview:{...preview(),fileId:extra.id,
    name:extra.name,mediaType:extra.mediaType,officerState:'supplied'}});
  assert.match(fresh.doc.body.all().find(n=>n.tagName==='DIALOG').textContent,/This file was supplied to the model as it is/);
  fresh.find('Close').click();
  await fresh.resolve('closePreview',{...fresh.clients[0].snapshot(),preview:null});
  fresh.find('Ask a follow-up from your files').click();
  const next=fresh.doc.body.querySelector('.workspace-attachments-tray').textContent;
  assert.match(next,/other-kept\.png/);assert.doesNotMatch(next,/fictional\.pdf|unrelated/);
 });
 await test('a deleted chip is taken out without losing the question',async()=>{
  const h=await harness().mount();selectRetained(h);
  h.input.value='Keep this fictional question';h.input.event('input');
  assert.equal(h.send.disabled,false);
  const updated=h.clients[0].snapshot();
  updated.files[0].available=false;updated.files[0].previewHandle=null;
  updated.management.files[0].available=false;updated.management.files[0].canDelete=false;
  Object.assign(updated.answers[0],{state:'source_unavailable',sourceValidation:'invalid',text:null,citations:[],suppliedFileIds:[]});
  await h.emit(updated);
  assert.equal(h.send.disabled,true);
  assert.match(h.doc.body.textContent,/fictional\.pdf is no longer available and was taken out of this question/);
  h.controller.send();
  assert.equal(h.calls.some(c=>Array.isArray(c)&&c[0]==='send'),false);
  assert.equal(h.find('Take fictional.pdf out of this question. It stays kept'),undefined);
  assert.equal(h.input.value,'Keep this fictional question');
  assert.match(h.doc.body.textContent,/No files in this question yet/);
 });
 async function choiceProof(mutate=x=>x){
  const h=await harness({mutate}).mount();
  const choice=h.find('Answer from the files kept here · 1');assert.ok(choice);
  assert.equal(h.controller.routing,'ordinary');choice.click();assert.equal(h.controller.routing,'documents');
  assert.equal(h.input.placeholder,'Ask about the files in this question');
  const unknown=h.clients[0].snapshot();unknown.complete=false;unknown.available=false;unknown.answers=[];
  await h.emit(unknown);
  assert.equal(h.controller.routing,'documents','unproved eligibility preserves explicit intent');
  assert.equal(h.find('Answer from the files kept here · 1'),undefined);
  assert.ok(h.find('Answer from the files kept here'));
  assert.equal(h.controller.send(),true);
  assert.equal(h.calls.some(c=>Array.isArray(c)&&c[0]==='send'),false);
  const empty=snapshot(false);await h.emit(empty);
  assert.equal(h.controller.routing,'documents','an empty tray keeps explicit files mode');
  assert.match(h.doc.body.textContent,/No files in this question yet/);
  assert.equal(h.send.disabled,true);
  assert.ok(h.find('Answer from the files kept here'));
 }
 await test('files mode holds Send off when history is unknown or the tray is empty',()=>choiceProof());
 await kills('empty files mode requires an explicit selection',s=>s.replace('if(fileRoute&&!count)','if(false)'),choiceProof);
 await test('an unqualified model keeps ordinary questions available',async()=>{
  const state=snapshot();state.available=false;
  const h=await harness({state,gate:{schemaVersion:1,selected_model:'fictional-model',selection_available:true,attachments_enabled:true,documents_enabled:true}}).mount();
  assert.equal(h.controller.state.usableFileCount,1);
  assert.equal(h.find('Answer from the files kept here · 1'),undefined);
  h.input.value='Ordinary question';await h.context.ofSend();
  assert.equal(h.context.OF.turns.length,1);
 });
 await test('explicit uncited supplied source renders only its proved answer card',async()=>{const h=await harness().mount();assert.match(h.log.textContent,/fictional answer without a citation/);assert.match(h.log.textContent,/Given to the model/);assert.doesNotMatch(h.log.textContent,/Used in this answer/);assert.equal(h.log.querySelectorAll('.workspace-attachments-sent-card').length,1);assert.equal(h.native.parentNode,h.log);assert.equal(h.context.OF.turns.length,0);});
 await test('generic failed and explicit provider rejection remain different',async()=>{const h=harness(),r=request();r.state='failed';r.answerId=null;r.officerDelivery.state='unknown';assert.match(h.api.outcome(r).body,/no reason on record/);assert.doesNotMatch(h.api.outcome(r).title,/rejected/);r.failure='provider_rejected';assert.match(h.api.outcome(r).title,/rejected/);r.failure=null;r.officerDelivery.state='confirmed';assert.match(h.api.outcome(r).title,/cannot be shown/);r.state='retained_local';r.officerDelivery.state='retained_local';r.notAskedReason='context_too_large';assert.match(h.api.outcome(r).body,/Take some files out of the next question, then ask again/);assert.doesNotMatch(h.api.outcome(r).body,/Nothing was sent/);});
 async function retentionProof(mutate=x=>x){
  const s=snapshot();s.draft=draft();const h=await harness({state:s,mutate}).mount();
  h.input.value='Submitted fictional question';h.input.event('compositionstart');assert.equal(h.controller.send(),true);
  assert.equal(h.calls.some(c=>Array.isArray(c)&&c[0]==='send'),false);
  h.input.event('compositionend');h.controller.send();
  assert.equal(h.input.value,'');assert.equal(h.controller.routing,'ordinary');
  assert.match(h.log.textContent,/Submitted fictional question.*Attached to this question/s);
  assert.doesNotMatch(h.log.textContent,/may have been charged/);
  await h.context.ofSend();assert.equal(h.context.OF.turns.length,0,'unchanged second send does not replay the attempt');
  h.input.value='Submitted fictional question';h.input.event('input');
  const done=h.clients[0].snapshot();done.lastSend={text:h.input.value,requestId:ids.request,retained:true};done.busy=false;
  await h.resolve('send',done);assert.equal(h.input.value,'Submitted fictional question','late result cannot clear even identical new text');
  await h.context.ofSend();assert.equal(h.context.OF.turns.length,1);assert.equal(h.calls.filter(c=>Array.isArray(c)&&c[0]==='send').length,1);
 }
 await test('IME and second Send cannot replay the submitted file attempt',()=>retentionProof());
 await test('a storage failure leaves the unsubmitted staged text in the composer',async()=>{
  const s=snapshot();s.draft=draft();const h=await harness({state:s,pendingFailure:'pending_storage_unavailable'}).mount();
  h.input.value='Keep this private draft';assert.equal(h.controller.send(),true);
  assert.equal(h.input.value,'Keep this private draft');
  assert.equal(h.calls.some(c=>Array.isArray(c)&&c[0]==='send'),false);
  assert.match(h.doc.body.textContent,/cannot save file question status/);
 });
 async function ownerProof(mutate=x=>x){const h=await harness({mutate}).mount(),old=h.clients[0];h.env.key='another-fictional-owner';h.controller.sync();const stale=old.snapshot();stale.answers[0].text='STALE OWNER PROSE';old.emit(stale);await tick();assert.doesNotMatch(h.doc.body.textContent,/STALE OWNER PROSE/);}
 await test('old client cannot publish across owner changes',()=>ownerProof());
 await test('scope switch clears body while same room desk move preserves client',async()=>{const h=await harness().mount(),first=h.clients[0];h.env.surface='officer';h.controller.sync();await tick();assert.equal(h.clients.length,1);assert.equal(h.clients[0],first);h.env.scopeId='station:fictional-agent';h.controller.sync();assert.doesNotMatch(h.log.textContent,/fictional answer/);await tick();assert.equal(h.clients.length,2);});
 await test('ordinary suggestions preserve staged drafts and use room context',async()=>{
  const h=await harness({state:{...snapshot(),draft:draft()}}).mount();
  h.input.value='Fictional private draft';h.env.scopeId='station:c:ffffffff';h.controller.sync();await tick();
  h.context.ofCurrent=()=>({history:{scope:'station',agent:'c:ffffffff'},context:{scope:'station',agent:'c:ffffffff'}});
  assert.equal(h.controller.suggest('What did I miss?'),true);await tick();
  assert.equal(h.input.value,'Fictional private draft');assert.equal(h.controller.routing,'documents');
  assert.match(h.doc.body.textContent,/Private until you press Send/);
  assert.equal(h.calls.filter(c=>Array.isArray(c)&&c[0]==='nativePost').length,1);
  assert.equal(h.context.OF.turns[0].context.scope,'room');
  assert.equal(h.calls.some(c=>Array.isArray(c)&&['send','editText'].includes(c[0])),false);
 });
 await test('hidden and recorded history retire prose and reconnect only by reads',async()=>{const h=await harness().mount();h.env.hidden=true;h.controller.sync();assert.doesNotMatch(h.doc.body.textContent,/fictional answer/);h.env.hidden=false;h.controller.sync();await tick();h.env.history=true;h.controller.sync();assert.doesNotMatch(h.doc.body.textContent,/fictional answer/);h.env.history=false;h.controller.sync();await tick();assert.equal(h.calls.filter(c=>Array.isArray(c)&&['send','addFiles','resume'].includes(c[0])).length,0);});
 await test('a previously mapped document scope never blocks ordinary Send when the attachment gate turns off',async()=>{
  const gate={schemaVersion:1,selected_model:'claude-haiku-5-5',selection_available:true,attachments_enabled:true,documents_enabled:true};
  const h=await harness({gate}).mount();gate.documents_enabled=false;gate.attachments_enabled=false;h.controller.reset();await tick();
  assert.equal(h.controller.routing,'ordinary');h.input.value='Ordinary with the file gate off';await h.context.ofSend();assert.equal(h.context.OF.turns.length,1);
 });
 await test('a gate turned off by its host says why on the file route, with no Look again, and ordinary Send stays',async()=>{
  const reason='Sending files is not available on Windows yet. Ordinary messages still work.';
  const gate={schemaVersion:1,selected_model:'claude-haiku-5-5',selection_available:true,attachments_enabled:true,documents_enabled:true,attachments_reason:null};
  const h=await harness({gate}).mount();assert.ok(h.controller.chooseFiles(true));
  Object.assign(gate,{attachments_enabled:false,documents_enabled:false,attachments_reason:reason});h.controller.reset();await tick();
  const note=h.doc.body.all().find(n=>n.classList.contains('workspace-attachments-recipient-note'));
  assert.ok(note,'the existing recipient note carries the reason');assert.equal(note.textContent,reason);
  assert.equal(note.classList.contains('workspace-live-document-read-recovery'),false);
  assert.equal(note.querySelectorAll('button').length,0,'nothing to look at again');
  assert.equal(h.calls.filter(c=>Array.isArray(c)&&['addFiles','send','refresh'].includes(c[0])).length,0);
  assert.equal(h.controller.chooseFiles(false),true);await tick();
  assert.equal(h.controller.routing,'ordinary');assert.equal(h.doc.body.all().some(n=>n.classList.contains('workspace-attachments-recipient-note')),false);
  h.input.value='Ordinary with files off on this host';await h.context.ofSend();assert.equal(h.context.OF.turns.length,1);
 });
 await test('a gate reason is refused while attachments are on, or when it is not plain bounded text',async()=>{
  for(const extra of [{attachments_enabled:true,attachments_reason:'Files are off.'},{attachments_enabled:false,documents_enabled:false,attachments_reason:7},
    {attachments_enabled:false,documents_enabled:false,attachments_reason:'  '},{attachments_enabled:false,documents_enabled:false,attachments_reason:'x'.repeat(241)}]){
   const gate={schemaVersion:1,selected_model:'claude-haiku-5-5',selection_available:true,attachments_enabled:true,documents_enabled:true,...extra};
   const h=await harness({gate}).mount();await tick();
   assert.ok(h.calls.some(c=>Array.isArray(c)&&c[0]==='fetch'&&c[1]==='/officer/model-selection'));
   assert.equal(h.clients.length,0,'a refused gate opens no file client');assert.equal(h.controller.attachmentsActive(),false);
  }
  const valid=await harness({gate:{schemaVersion:1,selected_model:'claude-haiku-5-5',selection_available:true,attachments_enabled:true,documents_enabled:true,attachments_reason:null}}).mount();await tick();
  assert.equal(valid.clients.length,1);assert.equal(valid.controller.attachmentsActive(),true);
  const off=await harness({gate:{schemaVersion:1,selected_model:'@automatic',selection_available:true,attachments_enabled:false,documents_enabled:false,attachments_reason:null}}).mount();await tick();
  assert.equal(off.controller.routing,'ordinary');assert.equal(off.clients.length,0);assert.equal(off.controller.chooseFiles(true),false);
 });
 await test('partial upload local Remove calls client, preserves ready siblings',async()=>{const s=snapshot();s.draft=draft();s.uploads=[{id:'local-one',name:'fictional.pdf',mediaType:'application/pdf',bytes:40,state:'ready',fileId:ids.file,error:null,progress:null},{id:'local-two',name:'failed.png',mediaType:'image/png',bytes:10,state:'failed',fileId:null,error:{code:'upload_failed',message:'Not confirmed uploaded.'},progress:null}];const h=await harness({state:s}).mount();h.find('Remove failed.png').click();assert.deepEqual(h.calls.find(c=>Array.isArray(c)&&c[0]==='removeUpload'),['removeUpload','local-two']);assert.match(h.doc.body.textContent,/failed.png/);const after=h.clients[0].snapshot();after.uploads=after.uploads.slice(0,1);await h.resolve('removeUpload',after);assert.doesNotMatch(h.doc.body.textContent,/failed.png/);assert.match(h.doc.body.textContent,/fictional.pdf/);});
 await test('explicit Resume does not happen on connect and preserves intervening input',async()=>{const s=snapshot();s.savedDrafts=[{id:ids.draft,state:'active',revision:4,writerGeneration:1,createdAt:100,updatedAt:101,fileCount:1,totalBytes:40,readOnly:true}];const h=await harness({state:s}).mount();assert.equal(h.calls.some(c=>Array.isArray(c)&&c[0]==='resume'),false);h.find('Resume draft').click();h.input.value='new local text';h.input.event('input');const after=h.clients[0].snapshot();after.draft=draft();await h.resolve('resume',after);assert.equal(h.input.value,'new local text');});
 await test('an uncertain prepared request holds new file questions and leaves ordinary Send enabled',async()=>{
  const s=snapshot();s.requests[0]={...request(),state:'prepared',answerId:null,officerDelivery:{state:'not_sent',requestId:null}};s.answers=[];s.uncertain=true;
  const h=await harness({state:s}).mount();assert.equal(h.send.disabled,false);assert.equal(h.controller.chooseFiles(true),true);
  h.input.value='Do not duplicate';assert.equal(h.controller.send(),true);
  assert.equal(h.calls.some(c=>Array.isArray(c)&&c[0]==='send'),false);assert.equal(h.send.disabled,true);
  h.find('Look again').click();assert.equal(h.calls.filter(c=>Array.isArray(c)&&c[0]==='refresh').length,1);
 });
 async function refreshProof(mutate=x=>x){const h=await harness({mutate}).mount();h.controller.lookAgain();assert.doesNotMatch(h.log.textContent,/fictional answer/);const stale=h.buttons().find(b=>b.getAttribute('aria-label')==='Open fictional.pdf');stale?.click();assert.equal(h.calls.some(c=>Array.isArray(c)&&c[0]==='preview'),false);}
 await test('refresh retires governed prose and opening handles before await',()=>refreshProof());
 await test('private selection is real File boundary; room drop remains untouched',async()=>{const s=snapshot(false),h=await harness({state:s}).mount(),file={name:'chosen.pdf',type:'application/pdf',size:40};const picker=h.doc.body.all().find(n=>n.type==='file');h.find('Attach files').click();picker.files=[file];picker.event('change');assert.equal(h.calls.find(c=>Array.isArray(c)&&c[0]==='addFiles')[1][0],file);const roomDrop=h.doc.event('drop',{target:h.compose,dataTransfer:{types:['Files'],files:[file]}});assert.equal(roomDrop.prevented,undefined);assert.equal(h.calls.filter(c=>Array.isArray(c)&&c[0]==='addFiles').length,1);});
 await test('disposed controller removes owned DOM and ignores late callback',async()=>{const h=await harness().mount(),old=h.clients[0];h.controller.dispose();old.emit();assert.doesNotMatch(h.doc.body.textContent,/fictional answer/);assert.equal(h.native.parentNode,h.log);assert.equal(h.input.value,'ordinary draft');});
 async function scrollProof(mutate=x=>x){const h=await harness({mutate}).mount();h.flush();h.log.event('pointerdown',{clientX:399});h.advance(1000);h.log.scrollTop=0;h.log.event('scroll');h.doc.event('pointerup');const s=h.clients[0].snapshot();s.requests[0].question+=' updated';await h.emit(s);h.log.lastElementChild.lastElementChild.getBoundingClientRect=()=>({top:400,bottom:650});h.flush();assert.equal(h.log.scrollTop,0,'held scrollbar movement suppresses follow');h.advance(300);h.log.scrollTop=300;h.log.event('scroll');s.requests[0].question+=' again';await h.emit(s);h.flush();assert.equal(h.log.scrollTop,300,'late programmatic movement does not restore intent');h.log.event('wheel');h.log.scrollTop=200;h.log.event('scroll');h.log.scrollTop=300;h.log.event('scroll');h.log.lastElementChild.lastElementChild.getBoundingClientRect=()=>({top:400,bottom:650});h.flush();assert.ok(h.log.scrollTop>300,'fresh user return to bottom restores follow');}
 await test('held scrollbar drag, idle settlement and fresh reader return',()=>scrollProof());
 await test('no-movement scrollbar click does not suppress following',async()=>{const h=await harness().mount();h.flush();h.log.event('pointerdown',{clientX:399});h.advance(1000);h.doc.event('pointerup');const s=h.clients[0].snapshot();s.requests[0].question+=' new';await h.emit(s);h.log.lastElementChild.lastElementChild.getBoundingClientRect=()=>({top:400,bottom:650});h.flush();assert.ok(h.log.scrollTop>300);});
 async function pickerProof(mutate=x=>x){const h=await harness({state:snapshot(false),mutate}).mount();h.find('Attach files').click();const old=h.doc.body.all().find(n=>n.type==='file');h.env.scopeId='station:other';h.controller.sync();await tick();old.files=[{name:'stale.pdf',type:'application/pdf',size:40}];old.event('change');assert.equal(h.calls.filter(c=>Array.isArray(c)&&c[0]==='addFiles').length,0);}
 await test('native picker opening identity rejects selection after scope retirement',()=>pickerProof());
 await test('native picker rejects intervening edit while current drop remains fresh',async()=>{const h=await harness({state:snapshot(false)}).mount();h.find('Attach files').click();const picker=h.doc.body.all().find(n=>n.type==='file');h.input.value='later';h.input.event('input');picker.files=[{name:'stale.pdf',type:'application/pdf',size:40}];picker.event('change');assert.equal(h.calls.filter(c=>Array.isArray(c)&&c[0]==='addFiles').length,0);h.env.surface='officer';const files=[{name:'fresh.pdf',type:'application/pdf',size:40}],e=h.doc.event('drop',{target:h.compose,dataTransfer:{types:['Files'],files}});assert.equal(e.prevented,true);assert.equal(h.calls.filter(c=>Array.isArray(c)&&c[0]==='addFiles').length,1);});
 function cited(){const s=snapshot(),pdf={id:'cite-one',kind:'upload',fileId:ids.file,label:'PDF page 2',location:{page:2},available:true,previewHandle:'citation-one'};s.answers[0].citations=[pdf];return s;}
 function preview(){return {kind:'fallback',available:false,fileId:ids.file,name:'fictional.pdf',mediaType:'application/pdf',bytes:40,officerState:'cited_page',officerPriorDelivery:null,payload:{noticeParts:{title:'No preview for this kind of file yet',body:'Motet cited page 2 of this file. Motet cannot show the page.'},footer:'Nothing was checked or drawn.'}};}
 async function usedProof(mutate=x=>x){const s=cited(),f={...file(true),id:'7'.repeat(32),name:'fictional.pdf',mediaType:'image/png',previewHandle:'second-file-handle',officerDelivery:{state:'confirmed',requestId:'8'.repeat(32)}};s.files.push(f,{...f,id:'9'.repeat(32),name:'uncited.png',previewHandle:'third-file-handle'});s.requests.push({...request(),requestId:'8'.repeat(32),answerId:'a'.repeat(32),question:'A later question',createdAt:104,officerDelivery:{state:'confirmed',requestId:'8'.repeat(32)}});s.answers.push({...answer(),id:'a'.repeat(32),requestId:'8'.repeat(32),suppliedFileIds:[f.id],text:'Second answer',citations:[{id:'cite-two',kind:'upload',fileId:f.id,label:'Whole second image',location:{image:true},available:true,previewHandle:'citation-two'}]});const h=await harness({state:s,mutate}).mount(),articles=h.log.all().filter(n=>n.classList.contains('workspace-attachments-message')),replies=h.log.querySelectorAll('.workspace-attachments-answer');assert.equal(articles.length,2);assert.equal(replies.length,2);for(const n of articles)assert.equal(n.querySelectorAll('.workspace-attachments-sent-card').length,1);assert.equal(h.log.querySelectorAll('.workspace-attachments-sent-card').length,2);assert.match(articles[0].textContent,/Used in this answer/);assert.doesNotMatch(articles[0].textContent,/Second answer/);assert.match(replies[0].textContent,/fictional.pdf · p. 2/);assert.doesNotMatch(replies[1].textContent,/p. 2/);assert.match(replies[1].textContent,/fictional.pdf · whole image/);assert.doesNotMatch(h.log.textContent,/uncited.png/);assert.equal(h.calls.length>0,true);}
 await test('two disjoint cited answers do not attribute global retained cards',()=>usedProof());
 await test('preview closes to exact citation and later root opener replaces it',async()=>{const h=await harness({state:cited()}).mount(),first=h.find('fictional.pdf · p. 2');first.click();await h.resolve('preview',{...h.clients[0].snapshot(),preview:preview()});assert.equal(h.controller.foreground,true);const oldClose=h.find('Close');oldClose.click();assert.ok(h.doc.activeElement===first,'Close returns to original citation');await h.resolve('closePreview',{...h.clients[0].snapshot(),preview:null});const second=h.find('fictional.pdf, Used in this answer');second.click();await h.resolve('preview',{...h.clients[0].snapshot(),preview:{...preview(),officerState:'supplied'}});oldClose.onclick();assert.equal(h.controller.foreground,true,'retired Close cannot close new root');h.controller.escape({key:'Escape',preventDefault(){},stopImmediatePropagation(){}});assert.ok(h.doc.activeElement===second,'Escape returns to latest root opener');});
 await test('preview source and citation state mismatch show no returned body',async()=>{for(const change of [p=>p.fileId='foreign',p=>p.officerState='supplied']){const h=await harness({state:cited()}).mount();h.find('fictional.pdf · p. 2').click();const p=preview();p.payload.noticeParts.body='WRONG SOURCE BODY';change(p);await h.resolve('preview',{...h.clients[0].snapshot(),preview:p});assert.doesNotMatch(h.doc.body.textContent,/WRONG SOURCE BODY/);assert.equal(h.controller.foreground,true);assert.match(h.doc.body.textContent,/Motet could not open this file.s details just now/);}});
 await test('Files nested preview Escape returns to current file without navigation',async()=>{const h=await harness().mount();h.find('Files').click();const dialog=h.doc.body.all().find(n=>n.tagName==='DIALOG'),fileButton=dialog.querySelectorAll('button').find(b=>b.getAttribute('aria-label')==='Open fictional.pdf');fileButton.click();await h.resolve('preview',{...h.clients[0].snapshot(),preview:{...preview(),officerState:'supplied'}});h.controller.escape({key:'Escape',preventDefault(){},stopImmediatePropagation(){}});await h.resolve('closePreview',{...h.clients[0].snapshot(),preview:null});assert.equal(h.controller.foreground,true);assert.equal(h.doc.activeElement.getAttribute('aria-label'),'Open fictional.pdf');assert.match(h.doc.body.textContent,/Expiry dates are not available yet in this version\./);});
 await test('stale completion during each action cannot restore a retired scope',async()=>{for(const action of ['editText','send','refresh','preview','removeUpload','resume']){const s=cited();s.draft=draft();s.uploads=[{id:'failed-local',name:'failed.pdf',mediaType:'application/pdf',bytes:1,state:'failed',fileId:null,error:{code:'selection_not_uploaded',message:'Not uploaded.'},progress:null}];if(action==='send')s.uploads=[];if(action==='resume'){s.draft=null;s.savedDrafts=[{id:ids.draft,state:'active',revision:1,writerGeneration:1,createdAt:100,updatedAt:100,fileCount:1,totalBytes:40,readOnly:true}];}const h=await harness({state:s}).mount();if(action==='editText'){h.input.value='edited';h.input.event('input');}else if(action==='send'){h.input.value='question';h.controller.send();}else if(action==='refresh')h.controller.lookAgain();else if(action==='preview')h.find('fictional.pdf · p. 2').click();else if(action==='removeUpload')h.find('Remove failed.pdf').click();else h.find('Resume draft').click();const old=h.clients[0],d=old.waits.get(action);assert.ok(d,action+' began');h.env.scopeId='station:next';h.controller.sync();const stale=old.snapshot();stale.answers=[{...answer(),text:'STALE PHASE '+action}];d.resolve(old.emit(stale));await tick();assert.doesNotMatch(h.doc.body.textContent,/STALE PHASE/);}});
 function prepared(){const s=snapshot();s.requests[0]={...request(),draftId:ids.draft,canAbandon:true,state:'prepared',answerId:null,officerDelivery:{state:'not_sent',requestId:null}};s.answers=[];s.files=[];s.uncertain=true;return s;}
 await test('explicit abandonment works while unqualified and uncertain; no automatic resume',async()=>{const s=prepared();s.available=false;s.reason='Wrong model';const h=await harness({state:s}).mount();assert.match(h.log.textContent,/This question has not started/);h.find('Cancel unstarted request').click();assert.equal(h.calls.filter(c=>Array.isArray(c)&&c[0]==='abandon').length,1);const done=h.clients[0].snapshot();done.requests[0]={...done.requests[0],state:'failed',canAbandon:false,abandoned:true};done.uncertain=false;await h.resolve('abandon',done);assert.match(h.log.textContent,/Canceled before starting/);assert.equal(h.find('Cancel unstarted request'),undefined);assert.equal(h.calls.filter(c=>Array.isArray(c)&&['send','resume'].includes(c[0])).length,0);});
 await test('lost abandonment offers only read until exact reconciliation',async()=>{const h=await harness({state:prepared()}).mount();h.find('Cancel unstarted request').click();const lost=h.clients[0].snapshot();lost.error={code:'transport_unavailable',message:'Use status refresh.'};await h.resolve('abandon',lost);assert.equal(h.find('Cancel unstarted request'),undefined);assert.match(h.log.textContent,/could not confirm the cancel/);h.find('Look again').click();const restored=h.clients[0].snapshot();restored.complete=true;restored.busy=false;restored.error=null;await h.resolve('refresh',restored);assert.ok(h.find('Cancel unstarted request'));assert.equal(h.calls.filter(c=>Array.isArray(c)&&c[0]==='abandon').length,1);});

 async function reconnectProof(mutate=x=>x){const h=await harness({mutate}).mount(),c=h.clients[0];selectRetained(h);h.input.value='in flight';h.controller.send();const pending=c.waits.get('send');h.env.hidden=true;h.controller.sync();assert.doesNotMatch(h.log.textContent,/fictional answer/);const held=prepared();held.busy=false;c.emit(held);h.env.hidden=false;h.controller.sync();await tick();assert.equal(h.clients.length,1,'pause reuses exact client');assert.equal(h.calls.filter(x=>x==='dispose').length,0);assert.equal(h.controller.state.uncertain,true);h.controller.send();assert.equal(h.calls.filter(x=>Array.isArray(x)&&x[0]==='send').length,1);const stale=snapshot();stale.revision=999;stale.answers[0].text='STALE PRE-PAUSE CALLBACK';pending.resolve(stale);c.options.changed(stale);await tick();assert.doesNotMatch(h.log.textContent,/STALE PRE-PAUSE CALLBACK/);assert.equal(h.controller.state.uncertain,true,'stale callback cannot release hold');const terminal=snapshot();terminal.answers[0].text='Current reconciled answer';c.emit(terminal);await tick();assert.match(h.log.textContent,/Current reconciled answer/);c.options.changed({...stale,unexpected:true});await tick();assert.match(h.log.textContent,/Current reconciled answer/,'retired malformed callback cannot clear newer content');assert.equal(h.clients.length,1);}
 await test('pause reuses client and rejects pre-pause callback even after reconnect',()=>reconnectProof());
 async function savedHoldProof(mutate=x=>x){const s=snapshot();s.draft=draft();const h=await harness({state:s,mutate}).mount(),c=h.clients[0];h.input.value='Unsent local question';h.env.history=true;h.controller.sync();const paused=snapshot();paused.draft=null;paused.savedDrafts=[{id:ids.draft,state:'active',revision:4,writerGeneration:1,createdAt:100,updatedAt:101,fileCount:1,totalBytes:40,readOnly:true}];c.emit(paused);h.env.history=false;h.controller.sync();await tick();assert.equal(h.input.value,'Unsent local question');assert.match(h.doc.body.textContent,/You have a saved draft/);assert.equal(h.send.disabled,false);h.controller.send();assert.equal(h.calls.some(x=>Array.isArray(x)&&x[0]==='send'),false);assert.equal(h.calls.some(x=>Array.isArray(x)&&x[0]==='resume'),false);h.find('Resume draft').click();const restored=c.snapshot();restored.draft=draft();await h.resolve('resume',restored);assert.equal(h.input.value,'Unsent local question','explicit writer recovery preserves unsent input');assert.equal(h.send.disabled,false);}
 await test('formerly owned private files require exact explicit Resume and keep local text',()=>savedHoldProof());
 await test('private chip details use exact metadata, unknown progress and no preview claim',async()=>{const s=snapshot();s.draft=draft();s.draft.files[0].state='uploading';s.uploads=[{id:'upload-one',name:'long fictional selected picture.png',mediaType:'image/png',bytes:40,state:'uploading',fileId:ids.file,error:null,progress:null}];s.busy=true;const h=await harness({state:s}).mount();assert.equal(h.api.validate(s),true);assert.equal(h.doc.body.querySelectorAll('.workspace-attachments-chips').length,1);const bar=h.doc.body.all().find(n=>n.getAttribute('role')==='progressbar');assert.ok(bar);assert.equal(bar.getAttribute('aria-valuenow'),null);const open=h.buttons().find(b=>/Show details$/.test(b.getAttribute('aria-label')||''));open.click();assert.match(h.doc.body.textContent,/PNG · 40 B · Uploading/);assert.equal(h.find('Remove long fictional selected picture.png').disabled,true);assert.equal(h.calls.some(x=>Array.isArray(x)&&x[0]==='preview'),false);h.controller.escape({key:'Escape',preventDefault(){},stopImmediatePropagation(){}});assert.equal(h.doc.body.querySelectorAll('.workspace-attachments-details').length,0);});
 await test('budget copy offers no unsupported setting or retry advice',async()=>{const h=harness(),r=request();Object.assign(r,{state:'retained_local',answerId:null,notAskedReason:'budget_exhausted',officerDelivery:{state:'retained_local',requestId:r.requestId}});assert.equal(h.api.outcome(r).body,'Your file is kept in this conversation. The limit is set on this computer. Changing it needs a separate setup update.');});
 await test('abandon rights and terminal outcome contradictions fail closed',async()=>{for(const change of [r=>r.canAbandon=true,r=>r.abandoned=true,r=>{r.state='prepared';r.answerId=null;r.canAbandon=true;r.officerDelivery.state='unknown'}]){const s=snapshot();change(s.requests[0]);assert.equal(harness().api.validate(s),false);}const s=prepared();s.busy=true;const h=await harness({state:s}).mount();assert.equal(h.find('Cancel unstarted request').disabled,true);h.find('Cancel unstarted request').click();assert.equal(h.calls.some(x=>Array.isArray(x)&&x[0]==='abandon'),false);});

 async function localRecoveryProof(mutate=x=>x){const h=await harness({state:snapshot(false),mutate}).mount(),picker=h.doc.body.all().find(n=>n.type==='file');h.find('Attach files').click();picker.files=[{name:'failed.pdf',type:'application/pdf',size:9}];picker.event('change');const failed=h.clients[0].snapshot();failed.routing='blocked';failed.uploads=[{id:'failed-local',name:'failed.pdf',mediaType:'application/pdf',bytes:9,state:'failed',fileId:null,error:{code:'file_read_failed',message:'The selected file could not be read.'},progress:null}];failed.error={code:'file_read_failed',message:'The selected file could not be read.'};await h.resolve('addFiles',failed);assert.equal(h.controller.routing,'documents');h.find('Remove failed.pdf').click();const removed=h.clients[0].snapshot();removed.uploads=[];removed.error=null;removed.routing='ordinary';await h.resolve('removeUpload',removed);assert.equal(h.controller.routing,'ordinary','explicit current local removal releases only unmapped selection ownership');h.input.value='ordinary again';h.context.cuDraftSave();assert.equal(h.context.CU.drafts.get('room'),'ordinary again');}
 await test('one-file size refusal names the file and the published limit, blocks Send, and Remove restores ordinary',async()=>{const h=await harness({state:snapshot(false)}).mount(),picker=h.doc.body.all().find(n=>n.type==='file');h.find('Attach files').click();picker.files=[{name:'delivery-plan-draft.pdf',type:'application/pdf',size:1100000}];picker.event('change');const refused=h.clients[0].snapshot();refused.routing='blocked';refused.uploads=[{id:'refused-local',name:'delivery-plan-draft.pdf',mediaType:'application/pdf',bytes:1100000,state:'failed',fileId:null,error:{code:'file_too_large',message:'A generic message, never parsed.'},progress:null}];refused.error={code:'file_too_large',message:'A generic message, never parsed.'};await h.resolve('addFiles',refused);
   const text=h.doc.body.textContent;assert.match(text,/Too large for Motet/);assert.doesNotMatch(text,/Those files were not added|was not added|never parsed/);
   const issue=h.doc.body.querySelector('.workspace-attachments-issue');assert.equal(issue.all().find(n=>n.tagName==='B').textContent,'delivery-plan-draft.pdf');assert.match(issue.textContent,/delivery-plan-draft\.pdf is larger than Motet takes \(300 KB for one file\)\. Send it to an agent, or remove it\./);
   const block=h.doc.body.querySelector('.workspace-attachments-block');assert.equal(block.all().find(n=>n.tagName==='B').textContent,'Send is off');assert.equal(block.textContent,'Send is off until this file is fixed or removed. To send the text alone, remove it first.');
   assert.equal(h.send.disabled,true);const remove=h.find('Remove delivery-plan-draft.pdf from this message');assert.equal(remove.textContent,'Remove');remove.click();const removed=h.clients[0].snapshot();removed.uploads=[];removed.error=null;removed.routing='ordinary';await h.resolve('removeUpload',removed);assert.equal(h.controller.routing,'ordinary');assert.doesNotMatch(h.doc.body.textContent,/Too large/);});
 await test('draft-total refusal names the added file, the draft limit, and says either file can go only when that is true',async()=>{for(const third of [false,true]){const s=snapshot();s.draft=draft();s.draft.files[0]={...s.draft.files[0],name:'delivery-brief.pdf',bytes:212000};if(third)s.draft.files.push({...s.draft.files[0],id:'8'.repeat(32),name:'notes.pdf',bytes:40000});s.uploads=[{id:'refused-local',name:'orchard-label.png',mediaType:'image/png',bytes:180000,state:'failed',fileId:null,error:{code:'draft_too_large',message:'Generic.'},progress:null}];const h=await harness({state:s}).mount();
   const text=h.doc.body.textContent;assert.match(text,/Too large together/);assert.match(text,/orchard-label\.png takes these files past what Motet takes in one message \(300 KB for all files\)\. Remove a file, or send it to an agent\./);
   assert.equal(h.doc.body.querySelector('.workspace-attachments-block').textContent,'Send is off until a file is removed.'+(third?'':' Either file can go; the other then fits.'));assert.equal(h.send.disabled,true);}
   const h=harness();assert.equal(h.api.sizeIssue('file_too_large',null).text,'is too large for Motet to process with the current limit. Reduce it or remove it.');assert.equal(h.api.sizeIssue('draft_too_large',null).chip,'Too large together');assert.equal(h.api.sizeIssue('file_read_failed',{fileBytes:1}),null);assert.equal(h.api.sizeBlock('draft_too_large',null,[1,1]),'until a file is removed.');assert.equal(h.api.sizeBlock('draft_too_large',{draftBytes:300000},[100000,350000]),'until a file is removed.');assert.match(h.api.sizeIssue('file_too_large',{fileBytes:200000}).text,/\(200 KB for one file\)/);});
 await test('after the accepted sibling is removed, a refused file that now fits offers one explicit Add it and starts nothing itself',async()=>{const s=snapshot();s.draft={...draft(),files:[]};s.uploads=[{id:'refused-local',name:'orchard-label.png',mediaType:'image/png',bytes:180000,state:'failed',fileId:null,error:{code:'draft_too_large',message:'Generic.'},progress:null}];const h=await harness({state:s}).mount();
   const text=h.doc.body.textContent;assert.match(text,/Not added/);assert.doesNotMatch(text,/Too large together|Either file can go|was not added/);
   const issue=h.doc.body.querySelector('.workspace-attachments-issue');assert.equal(issue.all().find(n=>n.tagName==='B').textContent,'orchard-label.png');assert.match(issue.textContent,/orchard-label\.png now fits\./);
   const block=h.doc.body.querySelector('.workspace-attachments-block');assert.equal(block.textContent,'Send is off until this file is added or removed.');assert.equal(block.all().find(n=>n.tagName==='B').textContent,'Send is off');assert.equal(h.send.disabled,true);
   assert.equal(h.calls.some(c=>Array.isArray(c)&&['addFiles','addRefused','send'].includes(c[0])),false,'nothing is added or sent by itself');
   const add=h.find('Add orchard-label.png to this message');assert.equal(add.textContent,'Add it');assert.ok(h.find('Remove orchard-label.png from this message'));add.click();assert.deepEqual(h.calls.filter(c=>Array.isArray(c)&&c[0]==='addRefused'),[['addRefused','refused-local']]);
   const still=snapshot();still.draft={...draft()};still.draft.files[0]={...still.draft.files[0],bytes:212000};still.uploads=s.uploads;const h2=await harness({state:still}).mount();assert.match(h2.doc.body.textContent,/Too large together/);assert.equal(h2.find('Add orchard-label.png to this message'),undefined,'no Add it while it still does not fit');
   const old=snapshot();old.draft={...draft(),files:[]};old.uploads=s.uploads;const h3=await harness({state:old}).mount();delete h3.clients[0].addRefused;await h3.emit({...h3.clients[0].snapshot(),revision:h3.clients[0].snapshot().revision+1});assert.match(h3.doc.body.textContent,/orchard-label\.png was not added\. Remove it and attach it again\./,'without Add it the existing wording is used');assert.equal(h3.find('Add orchard-label.png to this message'),undefined);});
 await test('failed local file reading followed by exact Remove restores unmapped ordinary lane',()=>localRecoveryProof());
 await test('local selection release requires explicit current complete empty proof',async()=>{for(const variation of ['callback-only','stale-return','absent-return','malformed-return','uncertain','sibling','incomplete']){const h=await harness({state:snapshot(false)}).mount(),picker=h.doc.body.all().find(n=>n.type==='file');h.find('Attach files').click();picker.files=[{name:'failed.pdf',type:'application/pdf',size:9}];picker.event('change');const failed=h.clients[0].snapshot();failed.routing='blocked';failed.uploads=[{id:'failed-local',name:'failed.pdf',mediaType:'application/pdf',bytes:9,state:'failed',fileId:null,error:{code:'file_read_failed',message:'Not read.'},progress:null}];await h.resolve('addFiles',failed);const empty=h.clients[0].snapshot();empty.uploads=[];empty.routing='ordinary';if(variation==='callback-only'){await h.emit(empty);}else{h.find('Remove failed.pdf').click();if(['stale-return','absent-return','malformed-return'].includes(variation)){h.clients[0].emit(empty);h.clients[0].waits.get('removeUpload').resolve(variation==='absent-return'?null:variation==='malformed-return'?{...h.clients[0].snapshot(),extra:true}:failed);await tick();}else{if(variation==='uncertain'){empty.uncertain=true;empty.routing='blocked';}if(variation==='sibling'){empty.uploads=failed.uploads;empty.routing='blocked';}if(variation==='incomplete')empty.complete=false;await h.resolve('removeUpload',empty);}}assert.equal(h.controller.routing,'documents',variation+' retains local hold');if(['callback-only','stale-return'].includes(variation)){h.controller.lookAgain();const proof=h.clients[0].snapshot();proof.complete=true;proof.busy=false;await h.resolve('refresh',proof);assert.equal(h.controller.routing,'ordinary','explicit current refresh releases local hold');}}});
 await test('a known mapping or failed read never changes an ordinary question',async()=>{
  const h=await harness().mount();h.controller.lookAgain();
  const unavailable={...snapshot(false),complete:false,available:false,error:{code:'read_unavailable',message:'Private transport error'}};
  await h.resolve('refresh',unavailable);assert.equal(h.controller.routing,'ordinary');
  h.input.value='An ordinary question';await h.context.ofSend();
  assert.equal(h.calls.filter(c=>Array.isArray(c)&&c[0]==='nativePost').length,1);
  assert.doesNotMatch(h.log.textContent,/Private transport error|fictional answer/);
 });
 await kills('explicit local removal can release pending selection',s=>s.replace("['remove','removeUpload','refresh'].includes(name)&&currentReturn", "name==='refresh'&&currentReturn"),localRecoveryProof);
 await kills('current client snapshot equality after reconnect',s=>s.replace('||JSON.stringify(value)!==JSON.stringify(c.snapshot())',''),reconnectProof);
 await kills('held scrollbar gesture',s=>s.replace('readerStart(true);','void 0;'),scrollProof);
 await kills('picker opening identity',s=>s.replace("opened&&controls?.picker===picker&&picker.isConnected&&opened.view===view&&opened.edit===editGeneration&&current(opened)&&",''),pickerProof);
 await kills('exact per-answer card membership',s=>s.replace('supplied?a.suppliedFileIds:', 'supplied?snapshot.files.map(f=>f.id):'),usedProof);
 await kills('closed snapshot fields',s=>s.replace("names.length===keys.length&&names.every", "names.every").replace("&&keys.includes(k)",''),async mutate=>{const h=harness({mutate}),s=snapshot();s.extra=true;assert.equal(h.api.validate(s),false)});
 await kills('answer exact request association',s=>s.replace("||!s.requests.some(r=>r.requestId===a.requestId&&r.answerId===a.id)",''),async mutate=>{const h=harness({mutate}),s=snapshot();s.answers[0].requestId='foreign';assert.equal(h.api.validate(s),false)});
 function managed(){const s=snapshot();s.documentsEnabled=false;s.context.modelId=null;s.available=false;s.usableFileCount=null;s.limits=null;s.formats=[];s.files=[];s.requests=[];s.answers=[];s.complete=false;return s;}
 const managementGate=()=>({schemaVersion:1,selected_model:'@automatic',selection_available:false,attachments_enabled:true,documents_enabled:false});
 const events=h=>h.calls.filter(Array.isArray),mutations=h=>events(h).filter(x=>['prepareDeletion','confirmDeletion','send'].includes(x[0]));
 async function preparedDialog(h){h.find('Files').click();h.find('Delete fictional.pdf').click();const next=withRemoval(h.clients[0].snapshot());next.busy=false;await h.resolve('prepareDeletion',next);return next;}
 await test('closed management records admit initial First recovery and off-page operations',async()=>{const h=harness();const initial=snapshot(false);initial.complete=false;initial.context=null;initial.available=false;initial.usableFileCount=null;initial.limits=null;assert.equal(h.api.validate(initial),true);const partial=managed();Object.assign(partial.management,{available:false,complete:false,page:0,files:[],firstHandle:'recover-first'});assert.equal(h.api.validate(partial),true);const off=withRemoval(managed(),'unknown');off.deletion=null;off.management.files=[];assert.equal(h.api.validate(off),true);for(const change of [s=>s.management.secret='x',s=>s.management.files[0].canDelete='yes',s=>s.management.files[0].managementGeneration=-1,s=>s.deletions[0].uncertain='yes',s=>s.deletions[0].scopeId='foreign',s=>s.deletions[0].removedAt=1,s=>s.deletion.confirmation.retained[0]='project_files',s=>s.deletion.confirmation.copyCount=2,s=>s.deletion.confirmationHandle='foreign-shape',s=>s.deletion.bytes=99]){const s=withRemoval(managed(),'unknown');change(s);assert.equal(h.api.validate(s),false);}const sparse=managed();sparse.management.files.length=2;assert.equal(h.api.validate(sparse),false);});
 async function cleanupProof(mutate=x=>x){const s=managed();s.uncertain=true;const h=await harness({state:s,gate:managementGate(),mutate}).mount();assert.equal(h.clients.length,1);assert.equal(h.clients[0].options.documentsEnabled,false);assert.equal(h.controller.state.context.modelId,null);assert.equal(h.send.disabled,false);assert.equal(h.find('Attach files').hidden,false);assert.equal(h.find('Attach files').disabled,true);h.input.value='retained local text';h.controller.send();assert.equal(h.input.value,'retained local text');assert.equal(mutations(h).length,0);h.find('Files').click();assert.doesNotMatch(h.doc.body.all().find(n=>n.tagName==='DIALOG').textContent,/Open/);assert.equal(h.find('Delete fictional.pdf').disabled,false);h.find('Delete fictional.pdf').click();assert.equal(mutations(h).filter(x=>x[0]==='prepareDeletion').length,1);}
 await test('independent cleanup works without reading model, history or provider certainty',()=>cleanupProof());
 await test('reading refusal with valid published history keeps actual answers',async()=>{const s=snapshot();s.available=false;const h=await harness({state:s}).mount();assert.match(h.log.textContent,/fictional answer/);assert.doesNotMatch(h.log.textContent,/Earlier answers are not shown/);h.find('Files').click();assert.ok(h.buttons().some(b=>b.textContent==='Open'));});
 await test('management-only mode keeps ordinary Send and truthful file-history absence',async()=>{
  const h=await harness({state:managed(),gate:managementGate()}).mount();
  assert.match(h.log.textContent,/Earlier answers are not shown while Motet cannot take files here/);
  assert.equal(h.find('Attach files').disabled,true);assert.equal(h.find('Files').disabled,false);
  h.input.value='Ordinary with document reading unavailable';await h.context.ofSend();
  assert.equal(h.context.OF.turns.length,1);assert.equal(h.calls.some(c=>Array.isArray(c)&&c[0]==='send'),false);
 });
 async function firstProof(mutate=x=>x){const s=managed();Object.assign(s.management,{available:false,complete:false,page:0,files:[],firstHandle:'recover-first'});const h=await harness({state:s,gate:managementGate(),mutate}).mount();h.find('Files').click();assert.match(h.doc.body.textContent,/The files kept here could not be listed/);assert.equal(h.find('Look again').disabled,false);h.find('Look again').click();assert.deepEqual(events(h).find(x=>x[0]==='managementPage'),['managementPage','recover-first']);const next=managed();next.busy=false;await h.resolve('managementPage',next);assert.ok(h.find('Delete fictional.pdf'));assert.equal(mutations(h).length,0);}
 await test('explicit First escapes unreadable page without complete management',()=>firstProof());
 await test('real page labels and stale pagination controls have no implicit navigation',async()=>{const s=managed();s.management.page=2;s.management.previousHandle='previous';s.management.nextHandle='next';const h=await harness({state:s,gate:managementGate()}).mount();h.find('Files').click();assert.match(h.doc.body.textContent,/Files · page 2/);assert.doesNotMatch(h.doc.body.textContent,/ of /);const stale=h.find('Next files');stale.click();assert.equal(events(h).filter(x=>x[0]==='managementPage').length,1);const next=managed();next.management.page=3;next.management.previousHandle='new-previous';await h.resolve('managementPage',next);stale.onclick();assert.equal(events(h).filter(x=>x[0]==='managementPage').length,1);assert.equal(h.find('Next files'),undefined);});
 await test('initial confirmation exact one-copy lists and source-bound warning',async()=>{for(const pending of [false,true]){const h=await harness().mount();h.find('Files').click();h.find('Delete fictional.pdf').click();const next=withRemoval(h.clients[0].snapshot());next.busy=false;next.deletion.hasUnresolvedQuestion=pending;next.deletions[0].hasUnresolvedQuestion=pending;await h.resolve('prepareDeletion',next);const text=h.doc.body.all().find(n=>n.tagName==='DIALOG').textContent;assert.match(text,/Your own original, wherever you keep it/);assert.match(text,/Anything already sent to the model provider/);assert.ok(h.find('Keep the file'));assert.equal(/no result yet/.test(text),pending);assert.equal(events(h).filter(x=>x[0]==='confirmDeletion').length,0);}});
 await test('Keep closes only view, returns exact row, and invalidates old confirmation control',async()=>{const h=await harness().mount();await preparedDialog(h);const confirm=h.find('Delete file');h.find('Keep the file').click();await tick();assert.equal(h.doc.activeElement.liveReturnKey,'delete:'+ids.file);confirm.onclick();assert.equal(events(h).filter(x=>x[0]==='confirmDeletion').length,0);assert.equal(events(h).filter(x=>x[0]==='closeDeletion').length,1);});
 async function dismissalProof(mutate=x=>x){for(const name of ['prepareDeletion','confirmDeletion','openDeletion']){const s=name==='openDeletion'?withRemoval(snapshot(),'unknown'):snapshot(),h=await harness({state:s,mutate}).mount();h.find('Files').click();if(name==='openDeletion')h.find('Removal not confirmed for fictional.pdf').click();else{h.find('Delete fictional.pdf').click();if(name==='confirmDeletion'){const next=withRemoval(h.clients[0].snapshot());next.busy=false;await h.resolve('prepareDeletion',next);h.find('Delete file').click();}}assert.equal(h.find('Close').disabled,false);h.find('Close').click();await tick();const late=withRemoval(h.clients[0].snapshot(),name==='confirmDeletion'?'deleted':'confirm');late.busy=false;await h.resolve(name,late);assert.match(h.doc.body.all().find(n=>n.tagName==='DIALOG').textContent,/Files you shared with Motet/);assert.equal(h.find('Delete file'),undefined,'late response must not reopen dismissed view');assert.equal(events(h).filter(x=>x[0]==='confirmDeletion').length,name==='confirmDeletion'?1:0);}}
 await test('Close during preparation, confirmation and read-open never reopens or retries',()=>dismissalProof());
 async function confirmationProof(mutate=x=>x){const h=await harness({mutate}).mount();await preparedDialog(h);const old=h.find('Delete file');old.click();old.onclick();assert.equal(events(h).filter(x=>x[0]==='confirmDeletion').length,1);assert.doesNotMatch(h.log.textContent,/fictional answer/);assert.equal(h.controller.state.files[0].previewHandle,null);const after=withRemoval(h.clients[0].snapshot(),'unknown',true,null);after.busy=false;await h.resolve('confirmDeletion',after);assert.match(h.doc.body.textContent,/The removal could not be confirmed/);assert.equal(h.find('Delete file'),undefined);assert.equal(h.find('Keep the file'),undefined);assert.ok(h.find('Look again'));h.controller.escape({key:'Escape',preventDefault(){},stopImmediatePropagation(){}});await tick();assert.ok(h.find('Removal not confirmed for fictional.pdf'));}
 await test('one confirmation immediately withdraws prose and unknown never retries',()=>confirmationProof());
 async function exactHandleProof(mutate=x=>x){const h=await harness({mutate}).mount();await preparedDialog(h);const stale=h.find('Delete file'),current=h.clients[0].snapshot();current.deletion.confirmationHandle='replacement-current';await h.emit(current);stale.onclick();assert.equal(events(h).filter(x=>x[0]==='confirmDeletion').length,0);h.find('Delete file').click();assert.deepEqual(events(h).find(x=>x[0]==='confirmDeletion'),['confirmDeletion','replacement-current']);}
 await test('replaced current confirmation handles never upgrade stale callbacks',()=>exactHandleProof());
 async function modalReadProof(mutate=x=>x){const h=await harness({mutate}).mount();await preparedDialog(h);h.find('Delete file').click();const lost=withRemoval(h.clients[0].snapshot(),'confirm',true,null);lost.busy=false;await h.resolve('confirmDeletion',lost);const again=h.find('Look again');again.focus();again.click();again.onclick();assert.deepEqual(events(h).filter(x=>x[0]==='openDeletion'),[['openDeletion','operation-one']]);assert.equal(events(h).filter(x=>x[0]==='refresh').length,0);assert.equal(events(h).filter(x=>x[0]==='confirmDeletion').length,1);assert.equal(h.find('Close').disabled,false);const fresh=withRemoval(h.clients[0].snapshot(),'confirm',true,'fresh-modal-confirm');fresh.busy=false;await h.resolve('openDeletion',fresh);assert.equal(h.find('Delete file').disabled,false);assert.equal(h.find('Keep the file'),undefined);assert.equal(events(h).filter(x=>x[0]==='confirmDeletion').length,1,'read does not confirm');again.onclick();assert.equal(events(h).filter(x=>x[0]==='openDeletion').length,1,'detached read cannot act');h.find('Delete file').click();assert.deepEqual(events(h).filter(x=>x[0]==='confirmDeletion')[1],['confirmDeletion','fresh-modal-confirm']);const done=withRemoval(h.clients[0].snapshot(),'deleted');done.busy=false;await h.resolve('confirmDeletion',done);h.find('Close').click();await tick();assert.equal(h.doc.activeElement.liveReturnKey,'operation:'+ids.file,'original Files-row return survives modal read');}
 await test('modal Look again reads exact deletion and only separate click confirms fresh handle',()=>modalReadProof());
 await test('modal read remains Closeable and dismissed or retired returns never reopen',async()=>{for(const retire of ['close','escape','scope','owner']){const h=await harness().mount();await preparedDialog(h);h.find('Delete file').click();const lost=withRemoval(h.clients[0].snapshot(),'confirm',true,null);lost.busy=false;await h.resolve('confirmDeletion',lost);const stale=h.find('Look again');stale.click();const old=h.clients[0];assert.equal(h.find('Close').disabled,false);if(retire==='close')h.find('Close').click();else if(retire==='escape')h.controller.escape({key:'Escape',preventDefault(){},stopImmediatePropagation(){}});else{if(retire==='scope')h.env.scopeId='station:changed';else h.env.key='different-owner';h.controller.sync();}await tick();stale.onclick();assert.equal(events(h).filter(x=>x[0]==='openDeletion').length,1);const late=withRemoval(old.snapshot(),'confirm',true,'late-confirm');late.busy=false;old.waits.get('openDeletion').resolve(old.emit(late));await tick();assert.equal(h.find('Delete file'),undefined);assert.equal(events(h).filter(x=>x[0]==='confirmDeletion').length,1);}}
 );
 async function absentModalProof(mutate=x=>x){for(const mode of ['exact','foreign','lower','missing']){const s=withRemoval(snapshot(),'unknown');s.deletions[0].revision=s.deletion.revision=2;const h=await harness({state:s,mutate}).mount();h.find('Files').click();h.find('Removal not confirmed for fictional.pdf').click();await h.resolve('openDeletion',s);const empty=h.clients[0].snapshot();empty.deletion=null;empty.busy=false;if(mode==='foreign'){empty.deletions[0].id='9'.repeat(32);empty.management.files[0].deletionId=empty.deletions[0].id;}if(mode==='lower')empty.deletions[0].revision=1;if(mode==='missing'){empty.deletions=[];empty.management.files[0].deletionId=null;empty.management.files[0].operationHandle=null;}await h.emit(empty);const before=events(h).length;h.find('Look again').click();const calls=events(h).slice(before);assert.equal(calls.filter(x=>x[0]==='openDeletion').length,mode==='exact'?1:0);assert.equal(calls.filter(x=>x[0]==='refresh').length,mode==='exact'?0:1);assert.equal(calls.filter(x=>['prepareDeletion','confirmDeletion','send'].includes(x[0])).length,0);h.controller.dispose();}}
 await test('absent dialog reads only exact current known operation or explicit generic discovery',()=>absentModalProof());
 await test('modal read rejects wrong target and lower revision, physical unknown remains read only',async()=>{for(const variant of ['wrong-source','wrong-operation','lower','unknown']){const s=withRemoval(snapshot(),'unknown');s.deletions[0].revision=s.deletion.revision=2;const h=await harness({state:s}).mount();h.find('Files').click();h.find('Removal not confirmed for fictional.pdf').click();await h.resolve('openDeletion',s);h.find('Look again').click();const next=h.clients[0].snapshot();next.busy=false;for(const v of [next.deletions[0],next.deletion]){if(variant==='wrong-source')v.fileId='8'.repeat(32);if(variant==='wrong-operation')v.id='9'.repeat(32);if(variant==='lower')v.revision=1;}if(variant==='wrong-source')next.management.files[0].id='8'.repeat(32);if(variant==='wrong-operation')next.management.files[0].deletionId='9'.repeat(32);await h.resolve('openDeletion',next);assert.equal(h.find('Delete file'),undefined);if(variant==='unknown'){assert.ok(h.find('Look again'));assert.equal(h.controller.foreground,true);}else assert.equal(h.doc.body.all().find(n=>n.id==='workspaceLiveDocumentsModalTitle')?.textContent,'Files you shared with Motet');assert.equal(events(h).filter(x=>['prepareDeletion','confirmDeletion','send'].includes(x[0])).length,0);}}
 );
 async function recoveryProof(mutate=x=>x){const s=withRemoval(managed(),'confirm',true,'fresh-confirm');s.uncertain=true;const h=await harness({state:s,gate:managementGate(),mutate}).mount();h.find('Files').click();assert.ok(h.find('Look again for fictional.pdf'));h.find('Look again for fictional.pdf').click();const read=copy(s);read.busy=false;await h.resolve('openDeletion',read);assert.match(h.doc.body.textContent,/Motet did not hear whether your delete went through/);assert.equal(h.find('Keep the file'),undefined);assert.equal(h.find('Delete file').disabled,false);assert.equal(events(h).filter(x=>x[0]==='prepareDeletion'||x[0]==='confirmDeletion').length,0);h.find('Delete file').click();assert.deepEqual(events(h).find(x=>x[0]==='confirmDeletion'),['confirmDeletion','fresh-confirm']);}
 await test('explicit uncertain fresh-handle recovery uses Close and same selection',()=>recoveryProof());
 await kills('modal recovery must read-open rather than generic refresh',s=>s.replace("recovery?()=>void action('openDeletion',[recovery.operationHandle]):lookAgain",'lookAgain'),modalReadProof);
 await kills('absent dialog recovery cannot borrow a different current operation',s=>s.replace("removalTarget?.operationId===x.id&&",''),absentModalProof);
 await kills('absent dialog recovery cannot regress the retained operation revision',s=>s.replace("&&x.revision>=removalTarget.revision",''),absentModalProof);
 await test('consumed handle remains read-only even when server canConfirm is true',async()=>{const s=withRemoval(snapshot(),'confirm',true,null),h=await harness({state:s}).mount();h.find('Files').click();h.find('Look again for fictional.pdf').click();await h.resolve('openDeletion',s);assert.equal(h.find('Delete file'),undefined);assert.equal(h.find('Keep the file'),undefined);assert.match(h.doc.body.textContent,/may still be on this computer/);});
 await test('unrelated provider uncertainty cannot mark a deletion row uncertain',async()=>{const s=withRemoval(snapshot(),'confirm');s.uncertain=true;s.deletion=null;const h=await harness({state:s}).mount();h.find('Files').click();assert.equal(h.find('Removal not confirmed for fictional.pdf'),undefined);assert.equal(h.find('View removal result for fictional.pdf'),undefined);});
 await test('verified deleted date comes only from operation, partial and unknown stay honest',async()=>{for(const state of ['deleted','partial_failure','unknown']){const s=withRemoval(managed(),state),h=await harness({state:s,gate:managementGate()}).mount();h.find('Files').click();assert.equal(/Deleted by you on/.test(h.doc.body.textContent),state==='deleted');const label=state==='unknown'?'Removal not confirmed for fictional.pdf':'View removal result for fictional.pdf';h.find(label).click();await h.resolve('openDeletion',s);const text=h.doc.body.all().find(n=>n.tagName==='DIALOG').textContent;if(state==='deleted'){assert.match(text,/File deleted/);assert.match(text,/was removed from this conversation/);}else if(state==='partial_failure'){assert.match(text,/not removed by Motet/);assert.match(text,/could not verify the kept copy/);assert.doesNotMatch(text,/left in place|refunded|Deleted by you on/);}else assert.match(text,/may still be on this computer/);assert.equal(mutations(h).length,0);}});
 async function modeProof(mutate=x=>x){const gate={schemaVersion:1,selected_model:'claude-haiku-5-5',selection_available:true,attachments_enabled:true,documents_enabled:true},s=withRemoval(snapshot(),'confirm',true,null),h=await harness({state:s,gate,mutate}).mount(),first=h.clients[0];gate.documents_enabled=false;h.controller.reset();await tick();assert.equal(h.clients.length,1,'mode switch reuses cleanup carry owner');assert.equal(events(h).at(-1)[0],'connect');assert.equal(h.controller.state.documentsEnabled,false);gate.selected_model='another-selected-model';h.controller.reset();await tick();assert.equal(h.clients[0],first);assert.equal(h.clients.length,1);assert.equal(h.controller.state.context.modelId,'another-selected-model');assert.equal(mutations(h).length,0);h.env.key='different-owner';h.controller.sync();await tick();assert.equal(h.clients.length,2);assert.ok(h.calls.includes('dispose'));}
 await test('reading mode and model changes reuse client while true owner change disposes',()=>modeProof());
 await test('old cleanup completions cannot publish or focus after scope retirement',async()=>{for(const name of ['prepareDeletion','confirmDeletion','openDeletion']){const s=name==='openDeletion'?withRemoval(snapshot(),'unknown'):snapshot(),h=await harness({state:s}).mount();h.find('Files').click();if(name==='openDeletion')h.find('Removal not confirmed for fictional.pdf').click();else{h.find('Delete fictional.pdf').click();if(name==='confirmDeletion'){const next=withRemoval(h.clients[0].snapshot());next.busy=false;await h.resolve('prepareDeletion',next);h.find('Delete file').click();}}const old=h.clients[0];h.env.scopeId='station:other';h.controller.sync();await tick();old.waits.get(name).resolve(old.emit(withRemoval(old.snapshot(),'deleted')));await tick();assert.equal(h.controller.foreground,false);assert.doesNotMatch(h.doc.body.textContent,/was removed from this conversation/);}});
 await kills('cleanup rights independent of reading capability',s=>s.replace("function canManage(){return filesReadable()", "function canManage(){return snapshot.available&&filesReadable()"),cleanupProof);
 await kills('First recovery does not require complete page',s=>s.replace("(m.available||!!m.firstHandle)","m.available&&m.complete"),firstProof);
 await kills('same-client model cleanup carry',s=>s.replace("reset(){invalidate('model');sync();}","reset(){retire();sync();}"),modeProof);
 await kills('fresh uncertain confirmation is not stranded',s=>s.replace("const uncertain=d&&(d.state", "const uncertain=d&&(d.state").replace("confirm=d?.state==='confirm'&&d.canConfirm", "confirm=!d?.uncertain&&d?.state==='confirm'&&d.canConfirm"),recoveryProof);
 async function targetProof(mutate=x=>x){const h=await harness({mutate}).mount();h.find('Files').click();h.find('Delete fictional.pdf').click();const wrong=withRemoval(h.clients[0].snapshot());wrong.busy=false;wrong.deletion.fileId='8'.repeat(32);wrong.deletion.name='another.pdf';wrong.deletions[0].fileId=wrong.deletion.fileId;wrong.deletions[0].name=wrong.deletion.name;Object.assign(wrong.management.files[0],{id:wrong.deletion.fileId,name:wrong.deletion.name});assert.equal(h.api.validate(wrong),true,'internally coherent other source is not the requested source');await h.resolve('prepareDeletion',wrong);assert.ok(h.find('Delete file')===undefined,'no delete button for a different source');assert.doesNotMatch(h.doc.body.all().filter(n=>n.tagName==='DIALOG').map(n=>n.textContent).join(''),/Delete another.pdf from/);}
 await test('coherent returned dialog for another source cannot become confirmation',()=>targetProof());
 await test('same-named row return uses exact source identity, not label lookup',async()=>{const s=withRemoval(snapshot(),'unknown');s.management.files.push({...managementFile(),id:'8'.repeat(32),deletionId:'9'.repeat(32),operationHandle:'operation-two',canDelete:false,available:false});s.deletions.push({...removal('unknown'),id:'9'.repeat(32),fileId:'8'.repeat(32),operationHandle:'operation-two'});s.deletion=null;const h=await harness({state:s}).mount();h.find('Files').click();const second=h.buttons().find(b=>b.liveReturnKey==='operation:'+'8'.repeat(32));second.click();const next=h.clients[0].snapshot();next.busy=false;next.deletion={...next.deletions[1],confirmationHandle:null,confirmation:{copyCount:1,scope:'watch_original',retained:['original_file','provider_copies','conversation_messages']}};await h.resolve('openDeletion',next);h.find('Close').click();await tick();assert.equal(h.doc.activeElement.liveReturnKey,'operation:'+'8'.repeat(32));});
 await test('deleting is displayed only from actual operation and has no page driver',async()=>{const s=withRemoval(snapshot(),'deleting'),h=await harness({state:s}).mount();h.find('Files').click();h.find('View removal result for fictional.pdf').click();await h.resolve('openDeletion',s);assert.match(h.doc.body.textContent,/Removing fictional.pdf…/);assert.ok(h.doc.body.all().find(n=>n.getAttribute('role')==='status'&&/Removing/.test(n.textContent)));h.advance(60000);h.flush();assert.equal(mutations(h).length,0);assert.equal(events(h).filter(x=>x[0]==='openDeletion').length,1);});
 await kills('returned deletion binds initiating exact source',s=>s.replace("d.fileId!==removalTarget.fileId||d.name!==removalTarget.name||d.bytes!==removalTarget.bytes||",''),targetProof);
 await kills('dialog shares exact operation projection',s=>s.replace("if(!row||operationKeys.some(k=>row[k]!==d[k]))return false;",''),async mutate=>{const h=harness({mutate}),s=withRemoval(snapshot());s.deletion.bytes++;assert.equal(h.api.validate(s),false)});
 async function absenceProof(mutate=x=>x){const s=snapshot();s.available=false;s.requests=[];s.answers=[];const h=await harness({state:s,mutate}).mount();assert.equal(h.controller.state.complete,true);assert.doesNotMatch(h.log.textContent,/Earlier answers are not shown/,'unsupported selection with valid empty history proves no lost publication');}
 await test('cold refused model with valid empty history does not claim unavailable earlier answers',()=>absenceProof());
 await test('earlier-answer notice requires explicit mode or null model and settled read',async()=>{for(const type of ['mode','null-model','busy','refresh']){const s=managed(),gate=managementGate();if(type==='null-model'){s.documentsEnabled=true;gate.documents_enabled=true;}if(type==='busy')s.busy=true;const h=await harness({state:s,gate}).mount();if(type==='refresh')h.controller.lookAgain();assert.equal(/Earlier answers are not shown/.test(h.log.textContent),['mode','null-model'].includes(type),type);}});
 async function recipientProof(mutate=x=>x){const h=harness({mutate}),station='station:fictional-agent';h.env.scopeId=station;h.env.surface='desk';h.context.OFUI.scope='station';h.context.cuTarget=()=> 'fictional-agent';Object.defineProperty(h.env,'recipient',{get:()=>h.context.OFUI.recipient,set:v=>{h.context.OFUI.recipient=v},configurable:true});const suggestions=h.doc.createElement('details');h.context.$=selector=>{assert.equal(selector,'#ofSuggestions');return suggestions};vm.runInContext(source('cuDraftKey')+'\n'+source('cuSelectRecipient'),h.context);const agentKey=h.context.cuDraftKey('fictional-agent','agent','station');h.context.CU.drafts.set(agentKey,'saved native agent draft');await h.mount();h.input.value='unsent Motet composer';h.input.setSelectionRange(2,8,'forward');await preparedDialog(h);const retired=h.find('Delete file');retired.click();const c=h.clients[0],pending=c.snapshot();h.context.cuSelectRecipient('agent');await tick();assert.equal(h.clients.length,1);assert.equal(h.calls.includes('dispose'),false,'recipient pause must keep cleanup carry client');assert.equal(h.controller.routing,'ordinary');assert.equal(h.controller.send(),false);assert.equal(h.input.value,'saved native agent draft');assert.equal(h.controller.foreground,false);assert.doesNotMatch(h.log.textContent,/fictional answer/);retired.onclick();assert.equal(events(h).filter(x=>x[0]==='confirmDeletion').length,1);const stale=copy(pending);stale.answers=[answer()];stale.complete=true;c.options.changed(stale);await tick();assert.doesNotMatch(h.log.textContent,/fictional answer/);const barrier=copy(pending);barrier.busy=false;barrier.uncertain=true;barrier.complete=false;barrier.answers=[];barrier.deletion=null;barrier.deletions[0].uncertain=true;c.emit(barrier);h.input.value='edited native agent draft';h.input.setSelectionRange(3,7,'backward');h.context.cuSelectRecipient('watch');await tick();assert.equal(h.clients.length,1);assert.equal(h.clients[0],c);assert.equal(events(h).filter(x=>x[0]==='connect').length,2,'return requires fresh connect/read');assert.equal(h.input.value,'unsent Motet composer');assert.equal(h.input.selectionStart,2);assert.equal(h.input.selectionEnd,8);assert.equal(h.context.CU.drafts.get(agentKey),'edited native agent draft');assert.equal(h.controller.state.uncertain,true);assert.doesNotMatch(h.log.textContent,/fictional answer/);assert.equal(h.send.disabled,false);c.options.changed(stale);c.waits.get('confirmDeletion').resolve(stale);await tick();assert.doesNotMatch(h.log.textContent,/fictional answer/);assert.equal(h.controller.foreground,false);assert.equal(events(h).filter(x=>x[0]==='confirmDeletion').length,1);h.context.cuSelectRecipient('agent');await tick();assert.equal(h.input.value,'edited native agent draft');assert.equal(h.input.selectionStart,3);assert.equal(h.input.selectionEnd,7);h.env.scopeId='station:different';h.controller.sync();await tick();assert.ok(h.calls.includes('dispose'),'genuine scope change retires former carry');}
 await test('actual recipient and native draft handlers preserve cleanup carry, composer and caret',()=>recipientProof());
 await kills('absence requires positive publication-mode facts',s=>s.replace("const absent=!!snapshot?.conversation&&(snapshot.documentsEnabled===false||snapshot.context?.modelId===null)","const absent=!!snapshot?.conversation"),absenceProof);
 await kills('recipient-only navigation is not semantic retirement',s=>s.replace("next=JSON.stringify([e.key,e.scopeId]);","next=JSON.stringify([e.key,e.recipient,e.scopeId]);"),recipientProof);
 function nativeModels(h,transport=async()=>{throw Error('No catalogue expected')}){const nodes=new Map();for(const id of ['ofModelPicker','ofModelMenu','ofModelButton','ofModelStatus','ofModelRetry','ofModelOptions']){const n=h.doc.createElement(id==='ofModelButton'?'button':'div');n.dataset={};n.hidden=id==='ofModelMenu';nodes.set('#'+id,n);h.doc.body.append(n);}h.context.$=id=>nodes.get(id);h.context.txt=(n,value)=>{n.textContent=value};h.context.AbortSignal=AbortSignal;h.context.OFUI.docked=true;h.context.OFUI.epoch=1;h.context.OMODEL={signature:'',key:'',token:0,attempted:false,loading:false,saving:false,available:false,complete:false,models:[],selected:'',name:'',error:''};h.context.fetch=transport;h.context.workspaceSettingsModelOwned=()=>true;Object.defineProperty(h.env,'modelBusy',{get:()=>h.context.OMODEL.saving,configurable:true});vm.runInContext(['officerModelVisible','officerModelContext','officerModelDisplayName','officerModelApply','officerModelPaint','officerModelValue','officerModelEnsure','officerModelSave'].map(name=>{const at=html.indexOf('function '+name+'('),start=html.slice(at-6,at)==='async '?at-6:at,next=/\n(?:async )?function /.exec(html.slice(at+10));return html.slice(start,next?at+10+next.index:undefined)}).join('\n'),h.context);return nodes;}
 function modelReply(selected='claude-haiku-5-5'){return {available:true,complete:true,selected_model:selected,selected_name:selected==='@automatic'?'Auto':'Haiku 5.5',models:[{id:'claude-haiku-5-5',display_name:'Haiku 5.5'},{id:'@automatic',display_name:'Auto'}]};}
 const response=value=>({ok:true,json:async()=>copy(value)});
 // The document gate supplies the API automatic identity for either plan; the actual engine picker stays put.
 for(const plan of ['claude','codex']){
  await test(plan+' plan file questions use the automatic context and keep the selected plan',async()=>{
   const gate={schemaVersion:1,selected_model:'@automatic',selection_available:true,attachments_enabled:true,documents_enabled:true};
   const state=snapshot();state.draft=draft();
   const h=await harness({state,gate}).mount();
   const nodes=nativeModels(h,async()=>response(modelReply('claude-haiku-5-5')));
   const choice={source:plan,model:'fictional-plan-model',effort:'high'};
   h.context.OENGINE={key:h.env.key,view:{choice:copy(choice)}};
   h.context.officerEngineSelected=()=>({name:'Fictional plan model'});
   h.context.officerModelPaint();
   assert.equal(h.controller.state.context.modelId,'@automatic');
   assert.equal(nodes.get('#ofModelButton').textContent,'Fictional plan model');
   assert.equal(h.controller.routing,'documents');assert.equal(h.send.disabled,false);
   assert.match(h.doc.body.textContent,/by Haiku 5\.5 on the API/);
   assert.doesNotMatch(h.doc.body.textContent,/Choose Auto or Haiku/);
   const invalidations=h.calls.filter(x=>x==='invalidate').length;
   await h.context.officerModelEnsure(true);
   assert.equal(h.calls.filter(x=>x==='invalidate').length,invalidations,'underlying API catalogue cannot retire a plan file question');
   h.input.value='Read the attached fictional file';assert.equal(h.controller.send(),true);
   assert.equal(h.calls.filter(x=>Array.isArray(x)&&x[0]==='send').length,1);
   assert.equal(h.calls.filter(x=>Array.isArray(x)&&x[0]==='nativePost').length,0,'file questions never also post to the ordinary cue/plan path');
   assert.deepEqual(h.context.OENGINE.view.choice,choice,'file routing never saves a different picker choice');
   const done=snapshot();done.context.modelId='@automatic';await h.resolve('send',done);
   assert.match(h.log.textContent,/Files read on the API/);
   assert.equal(nodes.get('#ofModelButton').textContent,'Fictional plan model');
  });
 }
 await test('plan and API Auto choice changes retire in-flight callbacks even with the same file identity',async()=>{
  for(const [previous,next] of [[{source:'claude',model:'fictional-first-plan',effort:'high'},{source:'codex',model:'fictional-second-plan',effort:'high'}],[{source:'claude',model:'fictional-first-plan',effort:'high'},{source:'api',model:'@automatic',effort:null}],[{source:'api',model:'@automatic',effort:null},{source:'claude',model:'fictional-first-plan',effort:'high'}]]){
   const gate={schemaVersion:1,selected_model:'@automatic',selection_available:true,attachments_enabled:true,documents_enabled:true},state=snapshot();state.draft=draft();
   const h=await harness({state,gate}).mount();nativeModels(h);
   h.context.OENGINE={key:h.env.key,view:{choice:previous}};
   h.context.officerEngineSelected=()=>({name:'Fictional picked model'});
   vm.runInContext(source('officerEngineApply'),h.context);
   h.input.value='Frozen file question';h.controller.send();
   const c=h.clients[0],pending=c.waits.get('send'),before=h.calls.filter(x=>x==='invalidate').length;
   h.context.officerEngineApply({choice:next});
   assert(h.calls.filter(x=>x==='invalidate').length>before,'published engine choice always retires the previous file operation');
   const stale=copy(c.snapshot());stale.complete=true;stale.busy=false;stale.answers[0].text='STALE PLAN FILE ANSWER';
   pending.resolve(stale);c.options.changed(stale);await tick();
   assert.doesNotMatch(h.log.textContent,/STALE PLAN FILE ANSWER/);
   h.controller.sync();await tick();
   assert.equal(h.calls.filter(x=>Array.isArray(x)&&x[0]==='send').length,1,'choice changes do not resend');
   const retained=snapshot();retained.context.modelId='@automatic';await h.emit(retained);
   assert.match(h.log.textContent,/fictional answer/);assert.match(h.log.textContent,/Files read on the API/);
   gate.selected_model='claude-haiku-5-5';h.context.officerEngineApply({choice:{source:'api',model:'claude-haiku-5-5',effort:null}});h.controller.sync();await tick();
   assert.match(h.log.textContent,/fictional answer/,'retained file history remains readable after returning to an API model');
   assert.match(h.log.textContent,/Files read on the API/);
  }
 });
 await test('an explicitly unsupported API model still refuses a staged file question',async()=>{
  for(const model of ['claude-sonnet-4-6','claude-opus-4-7']){
   const state=snapshot();state.draft=draft();state.available=false;state.reason='Choose Auto or Haiku 5.5 to ask from files.';
   const gate={schemaVersion:1,selected_model:model,selection_available:true,attachments_enabled:true,documents_enabled:true};
   const h=await harness({state,gate}).mount();
   assert.equal(h.controller.state.context.modelId,model);assert.equal(h.controller.routing,'documents');
   assert.equal(h.send.disabled,true);assert.match(h.doc.body.textContent,/Motet cannot take a file question with the current setting/);
   h.input.value='Read the fictional file';h.controller.send();
   assert.equal(h.calls.filter(x=>Array.isArray(x)&&['send','nativePost'].includes(x[0])).length,0);
  }
 });
 async function coldCaptionProof(mutate=x=>x){const gate={schemaVersion:1,selected_model:'@automatic',selection_available:true,attachments_enabled:true,documents_enabled:true},h=await harness({gate,mutate}).mount(),nodes=nativeModels(h);h.context.officerModelPaint();assert.equal(nodes.get('#ofModelButton').textContent,'Auto');assert.equal(h.context.OMODEL.name,'','display fact does not fabricate native catalogue state');assert.equal(h.calls.filter(x=>Array.isArray(x)&&x[0]==='fetch').length,1);assert.equal(h.context.officerModelDisplayName(),'Auto');h.env.key='another-owner';h.context.officerModelPaint();assert.equal(nodes.get('#ofModelButton').textContent,'Choose model');}
 await test('actual model trigger uses current cold Auto without catalogue or capability changes',()=>coldCaptionProof());
 await test('cold selected label obeys unavailable and exact unknown-ID facts',async()=>{for(const [selected,available,label]of [['fictional-model-id',true,'fictional-model-id'],['@automatic',false,'Choose model']]){const h=await harness({gate:{schemaVersion:1,selected_model:selected,selection_available:available,attachments_enabled:true,documents_enabled:true}}).mount(),nodes=nativeModels(h);h.context.officerModelPaint();assert.equal(nodes.get('#ofModelButton').textContent,label);}});
 async function sameModelProof(mutate=x=>x){const s=withRemoval(snapshot(),'confirm',true,null);s.draft=draft();s.uncertain=true;const h=await harness({state:s,mutate}).mount(),wait=defer();nativeModels(h,()=>wait.promise);const c=h.clients[0],before=h.controller.state.draft.id,load=h.context.officerModelEnsure(true);h.input.value='private local words';wait.resolve(response(modelReply()));await load;assert.equal(h.clients[0],c);assert.ok(h.controller.state,'same model publication must not invalidate');assert.equal(h.controller.state.draft.id,before);assert.equal(h.controller.state.deletions[0].uncertain,true);assert.equal(h.input.value,'private local words');assert.equal(h.calls.includes('invalidate'),false);assert.equal(events(h).filter(x=>['send','confirmDeletion','resume'].includes(x[0])).length,0);}
 await test('delayed actual same-model catalogue publication preserves private draft and cleanup hold',()=>sameModelProof());
 await test('different-model publication invalidates while failed and stale native responses do not',async()=>{for(const mode of ['different','failed','owner','scope']){const h=await harness().mount(),wait=defer();nativeModels(h,()=>wait.promise);const load=h.context.officerModelEnsure(true);if(mode==='owner'){h.env.key='new-owner';h.context.KEY='new-owner';}if(mode==='scope'){h.env.scopeId='station:other';h.context.OFUI.epoch++;}wait.resolve({...response(modelReply('@automatic')),ok:mode!=='failed'});await load;if(mode==='different'){assert.equal(h.controller.state,null);assert.ok(h.calls.includes('invalidate'));}else{assert.equal(h.calls.includes('invalidate'),false);if(mode==='failed')assert.equal(h.context.officerModelDisplayName(),'Haiku 5.5');}}});
 async function staleColdProof(mutate=x=>x){const waits=[],h=harness({mutate,gateFetch:()=>{const d=defer();waits.push(d);return d.promise;}});nativeModels(h,async()=>response(modelReply('@automatic')));h.context.officerModelContext();Object.assign(h.context.OMODEL,{available:true,models:modelReply().models});h.controller.sync();await tick();assert.equal(waits.length,1);await h.context.officerModelSave('@automatic');await tick();assert.equal(waits.length,2);waits[1].resolve(response({schemaVersion:1,selected_model:'@automatic',selection_available:true,attachments_enabled:true,documents_enabled:true}));await tick();assert.equal(h.controller.state.context.modelId,'@automatic');assert.equal(h.context.officerModelDisplayName(),'Auto');waits[0].resolve(response({schemaVersion:1,selected_model:'claude-haiku-5-5',selection_available:true,attachments_enabled:true,documents_enabled:true}));await tick();assert.equal(h.controller.state.context.modelId,'@automatic');assert.equal(h.context.officerModelDisplayName(),'Auto');}
 await test('actual manual save retires stale cold selection response and display',()=>staleColdProof());
 await kills('cold display uses verified live selection',s=>s.replace("return {selected,label:({'@automatic':file?'Haiku 5.5':'Auto','claude-haiku-5-5':'Haiku 5.5'})[selected]||selected,file};","return {label:''};"),coldCaptionProof);
 await kills('same live model publication preserves current writer',s=>s.replace("if(!choiceChanged&&modelGateGeneration===identity&&gate?.selection_available&&context?.modelId===selected&&!needsRead&&!gatePending)return;",''),sameModelProof);
 async function friendlyLabelProof(mutate=x=>x){const id='fictional-supported-model',label='Fictional friendly model',gate={schemaVersion:1,selected_model:id,selection_available:true,attachments_enabled:true,documents_enabled:true},h=await harness({gate,mutate}).mount(),wait=defer(),nodes=nativeModels(h,()=>wait.promise);assert.equal(h.context.officerModelDisplayName(),id);const load=h.context.officerModelEnsure(true);const value={available:true,complete:true,selected_model:id,selected_name:label,models:[{id,display_name:label}]};wait.resolve(response(value));await load;assert.equal(h.context.officerModelDisplayName(),label);assert.equal(nodes.get('#ofModelButton').textContent,label);assert.equal(h.controller.state.available,true);assert.equal(h.calls.includes('invalidate'),false);return {h,gate,id,label,value};}
 await test('successful current exact third-model catalogue retains friendly native label',()=>friendlyLabelProof());
 await test('failed, mismatched, stale-owner and stale-scope catalogues cannot supply a label',async()=>{for(const kind of ['failed','mismatched','owner','scope']){const {h,gate,id,label,value}=await friendlyLabelProof();const wait=defer();h.context.fetch=()=>wait.promise;const pending=h.context.officerModelEnsure(true);if(kind==='owner'){h.env.key='new-display-owner';h.context.KEY='new-display-owner';h.controller.sync();await tick();}if(kind==='scope'){h.env.scopeId='station:fictional-other';h.context.OFUI.scope='station';h.context.OFUI.epoch++;h.context.cuTarget=()=> 'fictional-other';h.controller.sync();await tick();}const wrong={...value,selected_name:'UNTRUSTED LABEL',models:[{id:kind==='mismatched'?'other-model':id,display_name:'UNTRUSTED LABEL'}]};if(kind==='mismatched')wrong.selected_model='other-model';wait.resolve({...response(wrong),ok:kind!=='failed'});await pending;if(kind==='mismatched'){h.controller.sync();await tick();}assert.equal(h.context.officerModelDisplayName(),kind==='failed'?label:id);assert.doesNotMatch(h.context.officerModelDisplayName(),/UNTRUSTED/);}});
 await test('actual manual third-model save retains successful friendly name after cold reconnect',async()=>{const gate={schemaVersion:1,selected_model:'claude-haiku-5-5',selection_available:true,attachments_enabled:true,documents_enabled:true},h=await harness({gate}).mount(),id='fictional-manual-model',label='Fictional manual choice',value={available:true,complete:true,selected_model:id,selected_name:label,models:[{id,display_name:label}]};nativeModels(h,async()=>{gate.selected_model=id;return response(value)});h.context.officerModelContext();Object.assign(h.context.OMODEL,{available:true,models:value.models});await h.context.officerModelSave(id);await tick();assert.equal(h.controller.state.context.modelId,id);assert.equal(h.context.officerModelDisplayName(),label);assert.equal(h.clients.length,1);});
 // This mutant changes the actual native display leaf, not the live snapshot schema.
 await test('actual native exact-ID friendly-label predicate rejects a mismatched success',async()=>{const {h,id,label}=await friendlyLabelProof();h.context.OMODEL.displayProof.selected='other-model';assert.equal(h.context.officerModelDisplayName(),id);const changed=source('officerModelDisplayName').replace('&&proof.selected===live.selected','');assert.notEqual(changed,source('officerModelDisplayName'));vm.runInContext(changed,h.context);assert.equal(h.context.officerModelDisplayName(),label,'removing exact-ID binding wrongly adopts another selection label');mutants++;});
 async function presentationProof(mutate=x=>x){const h=await harness({state:cited(),mutate}).mount(),message=h.log.querySelector('.workspace-attachments-message'),reply=h.log.querySelector('.workspace-attachments-answer'),card=message.querySelector('.workspace-attachments-sent-card');assert.equal(message.contains(reply),false);assert.ok(reply.parentNode===message.parentNode);assert.equal(card.getAttribute('aria-label'),'fictional.pdf, Used in this answer');assert.match(reply.textContent,/From your files · 1/);assert.equal(reply.querySelector('.workspace-attachments-answer-byline').textContent,'Motet · Haiku 5.5 · Files read on the API · from your files only · Ask a follow-up from your files');assert.match(message.querySelector('.workspace-attachments-message-meta').textContent,/^You to Motet · /);assert.doesNotMatch(message.querySelector('.workspace-attachments-message-meta').textContent,/1970|,|:00:/);assert.equal(h.find('Look again'),undefined,'healthy conversation has no generic refresh row');assert.equal(h.compose.querySelector('.workspace-live-document-recovery'),null);}
 await test('approved answer leaves are separate from question and exact cited cards',()=>presentationProof());
 await test('files-only request has no empty bubble or invented admission cards',async()=>{const s=snapshot();s.requests[0]={...request(),question:'',state:'retained_local',notAskedReason:'no_question',answerId:null,officerDelivery:{state:'retained_local',requestId:ids.request}};s.answers=[];const h=await harness({state:s}).mount();assert.equal(h.log.querySelector('.workspace-attachments-message-bubble'),null);assert.equal(h.log.querySelector('.workspace-attachments-sent-card'),null);assert.match(h.log.textContent,/Kept in this conversation · Motet was not asked this time/);h.find('Files').click();assert.match(h.doc.body.textContent,/fictional.pdf/);});
 await test('recorded-time order and nonmarker prose remain literal client facts',async()=>{const s=cited();s.answers[0].text='A canonical answer.\nLiteral unchanged line.';const next={...request(),requestId:'8'.repeat(32),answerId:null,state:'retained_local',question:'Later question',createdAt:104,officerDelivery:{state:'retained_local',requestId:'8'.repeat(32)}};s.requests.push(next);const h=await harness({state:s}).mount(),messages=h.log.querySelectorAll('.workspace-attachments-message');assert.match(messages[0].textContent,/What does/);assert.match(messages[1].textContent,/Later question/);assert.match(h.log.textContent,/Literal unchanged line/);const bad=h.clients[0].snapshot();bad.answers[0].text='IMAGE_SOURCE: image-1';await h.emit(bad);assert.doesNotMatch(h.log.textContent,/IMAGE_SOURCE|canonical answer/,'B rejects leaked protocol instead of masking it');});
 await test('ready tray counts exact deduplicated selection and chip overlay has ARIA only',async()=>{const s=snapshot();s.draft=draft();s.uploads=[{id:'ready-local',name:'fictional.pdf',mediaType:'application/pdf',bytes:40,state:'ready',fileId:ids.file,error:null,progress:null}];const h=await harness({state:s}).mount(),header=h.doc.body.querySelector('.workspace-attachments-header'),chip=h.doc.body.querySelector('.workspace-attachments-chip'),overlay=chip.querySelector('.workspace-attachments-open');assert.equal(header.textContent,'For Motet · whole stagePrivate until you press Send1 of 5 files · 40 B');assert.equal(h.doc.body.querySelectorAll('.workspace-attachments-chip').length,1);assert.equal(overlay.textContent,'');assert.match(overlay.getAttribute('aria-label'),/fictional.pdf.*Show details/);assert.doesNotMatch(h.doc.body.textContent,/Motet has not opened/);overlay.click();assert.match(h.doc.body.querySelector('.workspace-attachments-details').textContent,/Private until you press Send/);});
 await test('owned controls follow real native placement without moving recipient model or input',async()=>{const h=harness(),recipient=new Node(h.doc),model=new Node(h.doc),sentinel=new Node(h.doc);h.env.surface='officer';h.row.insertBefore(recipient,h.send);recipient.append(sentinel,model);h.placement.recipient=recipient;h.placement.model=model;h.placement.scopeLabel='Fictional station';await h.mount();const plus=h.find('Attach files'),files=h.find('Files');assert.ok(h.row.childNodes.indexOf(plus)<h.row.childNodes.indexOf(recipient));assert.deepEqual(recipient.childNodes,[sentinel,files,model]);assert.equal(h.input.parentNode,h.compose);const clicks=()=>{};model.onclick=clicks;h.controller.sync();assert.equal(h.placement.model,model);assert.equal(model.onclick,clicks);h.env.surface='room';h.row.insertBefore(model,h.send);h.controller.sync();assert.equal(plus.nextSibling,h.compose);assert.equal(files.nextSibling,model);assert.equal(h.input.parentNode,h.compose);h.controller.dispose();assert.equal(plus.isConnected,false);assert.equal(files.isConnected,false);assert.equal(model.isConnected,true);});
 await test('neutral saved-draft notice is outside composer with one explicit primary Resume',async()=>{const s=snapshot();s.savedDrafts=[{id:ids.draft,state:'active',revision:4,writerGeneration:1,createdAt:100,updatedAt:101,fileCount:1,totalBytes:40,readOnly:true}];const h=await harness({state:s}).mount(),note=h.doc.body.querySelector('.workspace-attachments-draft-notice');assert.ok(note);assert.equal(h.compose.contains(note),false);assert.match(note.textContent,/You have a saved draft1 file · 40 B\. Nothing in it has been sent\. Resuming brings its files back into the message box\./);assert.doesNotMatch(note.textContent,/window|Create new/);assert.equal(note.querySelectorAll('button').length,1);assert.ok(h.find('Resume draft').classList.contains('workspace-attachments-lifecycle-primary'));assert.equal(events(h).some(x=>x[0]==='resume'),false);});
 await test('reading off does not claim that ordinary Send is held',async()=>{
  const h=await harness({state:managed(),gate:managementGate()}).mount();
  assert.equal(h.doc.body.querySelector('.workspace-attachments-recipient-note'),null);
  assert.equal(h.send.disabled,false);
  assert.ok(h.find('Files'));
 });
 await test('flat Files has approved rows, exact Open name and no untouched result link',async()=>{const h=await harness().mount();h.find('Files').click();const dialog=h.doc.body.all().find(n=>n.tagName==='DIALOG');assert.match(dialog.textContent,/Files you shared with MotetFiles kept in this conversation\. Kept by Motet on this computer\./);assert.equal(dialog.querySelectorAll('.workspace-attachments-file-row').length,1);assert.equal(dialog.querySelectorAll('.workspace-attachments-history-entry').length,0);assert.equal(h.find('Open fictional.pdf').textContent,'Open');assert.equal(h.find('View removal result for fictional.pdf'),undefined);assert.equal(dialog.querySelector('.workspace-live-document-files-foot').textContent,'Expiry dates are not available yet in this version.');h.find('Delete fictional.pdf').click();const next=withRemoval(h.clients[0].snapshot());next.busy=false;await h.resolve('prepareDeletion',next);h.find('Keep the file').click();await tick();assert.ok(h.find('Delete fictional.pdf'));assert.equal(h.find('View removal result for fictional.pdf'),undefined);h.find('Delete fictional.pdf').click();assert.equal(events(h).filter(x=>x[0]==='prepareDeletion').length,1);assert.equal(events(h).filter(x=>x[0]==='openDeletion').length,1);});
 async function availabilityProof(mutate=x=>x){for(const kind of ['deleting','partial_failure','unknown','deleted','confirm']){const s=withRemoval(managed(),kind,kind==='confirm'),h=await harness({state:s,gate:managementGate(),mutate}).mount();h.find('Files').click();const line=h.doc.body.querySelector('.workspace-attachments-file-row'),status=line.querySelector('.workspace-attachments-file-availability').textContent;assert.equal(line.classList.contains('workspace-attachments-file-gone'),kind!=='confirm');if(kind==='unknown'||kind==='partial_failure')assert.equal(status,'Not available to Motet');if(kind==='deleting')assert.equal(status,'Being removed');if(kind==='confirm'){assert.equal(status,'Delete not confirmed');assert.ok(h.find('Look again for fictional.pdf'));assert.equal(h.find('Delete fictional.pdf'),undefined);}if(kind==='deleted'){const local=new Date(s.deletions[0].removedAt*1000).toLocaleDateString('en-GB',{day:'numeric',month:'short'}).replace(/ /g,'\u00a0');assert.equal(status,'Deleted by you on '+local+'.');assert.doesNotMatch(status,/2023/);}}}
 await test('exact correlated removal states drive Files availability independently of history',()=>availabilityProof());
 await test('metadata fallback uses safe approved header stage and footer leaves',async()=>{const h=await harness({state:cited()}).mount();h.find('fictional.pdf · p. 2').click();await h.resolve('preview',{...h.clients[0].snapshot(),preview:preview()});const dialog=h.doc.body.all().find(n=>n.tagName==='DIALOG'),head=dialog.querySelector('.workspace-attachments-modal-head');assert.equal(head.querySelector('.workspace-attachments-preview-meta').textContent,'PDF · 40 B');assert.ok(head.querySelector('.workspace-attachments-preview-nav').contains(h.find('Close')));assert.match(dialog.querySelector('.workspace-attachments-preview-fallback').textContent,/fictional.pdf$/);assert.equal(dialog.querySelector('.workspace-attachments-preview-footer').textContent,'Nothing was checked or drawn.');assert.equal(dialog.all().some(n=>['IMG','IFRAME','SCRIPT','OBJECT','CANVAS'].includes(n.tagName)),false);});
 async function headingProof(mutate=x=>x){const h=await harness({mutate}).mount();h.find('Files').click();h.find('Delete fictional.pdf').click();const pending=h.doc.activeElement;assert.equal(pending.id,'workspaceLiveDocumentsModalTitle');assert.equal(pending.tabIndex,-1);const next=withRemoval(h.clients[0].snapshot());next.busy=false;await h.resolve('prepareDeletion',next);assert.equal(h.doc.activeElement.id,'workspaceLiveDocumentsModalTitle');assert.equal(h.doc.activeElement.tabIndex,-1);const outside=h.input;outside.focus();await h.emit(h.clients[0].snapshot());assert.equal(h.doc.activeElement,outside,'outside focus stays outside on repaint');const keep=h.find('Keep the file');keep.focus();await h.emit(h.clients[0].snapshot());assert.equal(h.doc.activeElement.getAttribute('aria-label'),'Keep the file','button focus does not become heading focus');}
 await test('temporary confirmation heading stays focusable without stealing later button focus',()=>headingProof());
 await test('deletion footer variants spinner semantics and partial result name use approved leaves',async()=>{for(const kind of ['deleting','deleted','partial_failure','unknown']){const s=withRemoval(managed(),kind),h=await harness({state:s,gate:managementGate()}).mount();h.find('Files').click();h.find((kind==='unknown'?'Removal not confirmed':'View removal result')+' for fictional.pdf').click();await h.resolve('openDeletion',s);const dialog=h.doc.body.all().find(n=>n.tagName==='DIALOG'),foot=dialog.querySelector('.workspace-attachments-modal-foot'),buttons=foot.querySelectorAll('button');assert.equal(buttons[0].classList.contains('workspace-attachments-keep'),kind==='unknown');if(kind==='unknown')assert.equal(buttons[1].classList.contains('workspace-attachments-keep'),false);if(kind==='deleting'){const working=dialog.all().find(n=>(n.getAttribute('class')||'').split(' ').includes('workspace-attachments-working'));assert.equal(working.getAttribute('aria-label'),'working');assert.equal(working.getAttribute('aria-hidden'),null);}if(kind==='partial_failure'){const line=dialog.querySelector('.workspace-attachments-copy-result');assert.ok(line.querySelector('.workspace-attachments-name'));assert.equal(line.childNodes.at(-1).textContent,'Kept copy · not removed by Motet');}}});
 async function refusalProof(mutate=x=>x,variation='valid'){const s=snapshot();s.draft=draft();const h=await harness({state:s,mutate}).mount();h.find('Attach files').click();const picker=h.doc.body.all().find(n=>n.type==='file');picker.files=[{name:'unavailable.bin',type:'application/octet-stream',size:40}];picker.event('change');const before=copy(h.clients[0].snapshot()),started=copy(before);started.busy=true;started.error=null;if(variation!=='no-start')await h.emit(started);if(variation==='processing'){const processing=copy(started);processing.uploads.push({id:'processing',name:'unavailable.bin',mediaType:'application/octet-stream',bytes:40,state:'reading',fileId:null,error:null,progress:null});await h.emit(processing);}const done=copy(before);done.busy=false;done.error={code:'file_unavailable',message:'A generic error, never parsed.'};await h.resolve('addFiles',done);assert.equal(/Those files were not added/.test(h.doc.body.textContent),variation==='valid');assert.deepEqual(h.controller.state.draft,before.draft);if(variation==='valid'){assert.match(h.doc.body.textContent,/Motet takes PDF and PNG files of up to/);assert.equal(h.doc.body.querySelector('.workspace-attachments-issue').querySelectorAll('button').length,0);h.input.value='explicit';h.controller.send();assert.doesNotMatch(h.doc.body.textContent,/Those files were not added/);}}
 await test('whole-selection copy needs current started preflight and unchanged rows throughout',async()=>{await refusalProof();await refusalProof(x=>x,'no-start');await refusalProof(x=>x,'processing');});
 await test('historical global error and nonselection failures never acquire selection wording',async()=>{const s=snapshot();s.error={code:'file_unavailable',message:'A different operation failed.'};const h=await harness({state:s}).mount();assert.doesNotMatch(h.doc.body.textContent,/Those files were not added/);h.controller.lookAgain();const next=h.clients[0].snapshot();next.error=s.error;next.busy=false;await h.resolve('refresh',next);assert.doesNotMatch(h.doc.body.textContent,/Those files were not added/);});
 await test('defensive missing-limit copy and lower published count are pure formatting only',async()=>{const h=harness();assert.equal(h.api.refusal('file_unavailable',null),'Those files were not added. Motet takes PDF and PNG files.');assert.equal(h.api.refusal('file_limit',null),'Those files were not added. There are too many, or they are too large together.');assert.match(h.api.refusal('file_limit',{fileCount:2,fileBytes:10,draftBytes:20}),/up to 2 files.*20 B together/);assert.equal(h.api.refusal('transport_unavailable',null),'');});
 await kills('current unknown removal is unavailable not a failure claim',s=>s.replace("if(op&&['partial_failure','unknown'].includes(op.state))return {text:'Not available to Motet'","if(op&&['partial_failure','unknown'].includes(op.state))return {text:'Removal not confirmed'"),availabilityProof);
 await kills('replacement confirmation heading remains focusable',s=>s.replace("title.id='workspaceLiveDocumentsModalTitle';title.tabIndex=-1;", "title.id='workspaceLiveDocumentsModalTitle';"),headingProof);
 await kills('selection refusal requires observed current start',s=>s.replace('&&proof.started&&!proof.changed','&&!proof.changed'),m=>refusalProof(m,'no-start'));
 await kills('selection refusal rejects any intervening processing row',s=>s.replace('&&proof.started&&!proof.changed','&&proof.started'),m=>refusalProof(m,'processing'));
 async function readRecoveryProof(){
  let reads=0;
  const gate={schemaVersion:1,selected_model:'claude-haiku-5-5',selection_available:true,attachments_enabled:true,documents_enabled:true};
  const h=await harness({state:snapshot(false),gateFetch:async()=>{
   if(++reads===1)throw Error('offline');
   return response(gate);
  }}).mount();
  assert.equal(h.doc.body.querySelector('.workspace-live-document-read-recovery'),null);
  h.input.value='Ordinary before files recover';await h.context.ofSend();
  assert.equal(h.context.OF.turns.length,1);
  assert.equal(h.send.disabled,false);
  h.controller.lookAgain();await tick();await tick();
  assert.equal(reads,2);
  assert.equal(h.find('Attach files').disabled,false);
  assert.equal(mutations(h).length,0);
 }
 await test('cold document capability failure leaves ordinary questions available',()=>readRecoveryProof());
 await test('failed file history read holds only an explicitly selected file question',async()=>{
  const h=await harness().mount();assert.ok(h.controller.chooseFiles(true));
  h.controller.lookAgain();const fail=h.clients[0].snapshot();fail.complete=false;fail.busy=false;
  fail.error={code:'history_unavailable',message:'History could not be read.'};await h.resolve('refresh',fail);
  assert.ok(h.doc.body.querySelector('.workspace-live-document-read-recovery'));
  assert.equal(h.send.disabled,true);assert.equal(h.find('Attach files').disabled,true);
  assert.equal(h.find('Files').disabled,false);
  assert.ok(h.find('Answer from the files kept here'));h.find('Answer from the files kept here').click();
  assert.equal(h.controller.routing,'ordinary');assert.equal(h.send.disabled,false);
  assert.equal(h.doc.body.querySelector('.workspace-live-document-read-recovery'),null);
  assert.equal(mutations(h).length,0);
 });
 await test('a pending request keeps its own explicit read action in the ordinary transcript',async()=>{
  const s=prepared();s.requests[0].canAbandon=false;const h=await harness({state:s}).mount();
  const shown=h.log.querySelector('.workspace-attachments-message');
  assert.ok(shown.contains(h.find('Look again')));
  assert.doesNotMatch(shown.textContent,/Outcome unknown|did not get/);
  h.find('Look again').click();
  assert.equal(events(h).filter(x=>x[0]==='refresh').length,1);
  assert.equal(mutations(h).length,0);
 });
 function admitted(state='retained_local',reason=null){const s=snapshot();s.answers=[];s.requests[0]={...request(),draftId:ids.draft,state,answerId:null,question:'A nonempty retained question',notAskedReason:reason,failure:state==='failed'?'provider_rejected':null,officerDelivery:{state:state==='retained_local'?'retained_local':'unknown',requestId:ids.request}};s.files[0].admissionRequestId=ids.request;return s;}
 async function originGuardProof(mutate=x=>x){const h=harness({mutate});assert.equal(h.api.validate(admitted()),true);for(const change of [s=>delete s.files[0].admissionRequestId,s=>s.files[0].admissionRequestId=undefined,s=>s.files[0].admissionRequestId='NOT-AN-ID',s=>s.files[0].admissionRequestId='9'.repeat(32),s=>s.requests[0].draftId=null,s=>s.requests[0].state='prepared',s=>s.requests[0].canAbandon=true,s=>s.requests[0].abandoned=true,s=>s.requests[0].officerDelivery={state:'not_sent',requestId:null},s=>s.files[0].extra=true]){const s=admitted();change(s);assert.equal(h.api.validate(s),false,'invalid original admission must refuse');}const s=snapshot();s.draft=draft();s.draft.files[0].admissionRequestId=null;assert.equal(h.api.validate(s),false,'retained extension is not a draft-file field');const m=snapshot();m.management.files[0].admissionRequestId=null;assert.equal(h.api.validate(m),false);const t=admitted();t.complete=false;t.usableFileCount=null;t.answers=[];assert.equal(h.api.validate(t),true,'withdrawal accepts checked prior association without publishing');}
 await test('mandatory original-admission closed shape and exact consumed request join',()=>originGuardProof());
 async function rosterGuardProof(mutate=x=>x){const h=harness({mutate});assert.equal(h.api.validate(cited()),true);for(const change of [s=>delete s.answers[0].suppliedFileIds,s=>s.answers[0].suppliedFileIds=undefined,s=>s.answers[0].suppliedFileIds=[],s=>s.answers[0].suppliedFileIds=[ids.file,ids.file],s=>s.answers[0].suppliedFileIds=['9'.repeat(32)],s=>s.answers[0].suppliedFileIds='not-array',s=>s.answers[0].suppliedFileIds=new Array(1),s=>s.answers[0].suppliedFileIds=['x'],s=>s.answers[0].suppliedFileIds=Array.from({length:51},(_,i)=>i.toString(16).padStart(32,'0')),s=>{s.files[0].available=false;s.files[0].previewHandle=null;s.usableFileCount=0},s=>s.answers[0].citations[0].fileId='9'.repeat(32)]){const s=cited();change(s);assert.equal(h.api.validate(s),false,'invalid exact supplied source must refuse');}const extra=cited();extra.files.push({...file(true),id:'9'.repeat(32),previewHandle:'unrelated'});extra.answers[0].citations[0].fileId='9'.repeat(32);assert.equal(h.api.validate(extra),false,'an available file outside this answer is not a citation source');const accessor=snapshot();Object.defineProperty(accessor.answers[0].suppliedFileIds,'0',{get(){throw Error('must not read accessor')},enumerable:true});assert.equal(h.api.validate(accessor),false);const revoked=snapshot();Object.assign(revoked.answers[0],{state:'source_unavailable',sourceValidation:'invalid',text:null,citations:[],suppliedFileIds:[]});assert.equal(h.api.validate(revoked),true);for(const change of [s=>s.answers[0].suppliedFileIds=[ids.file],s=>s.answers[0].text='',s=>s.answers[0].citations=cited().answers[0].citations]){const bad=copy(revoked);change(bad);assert.equal(h.api.validate(bad),false);}}
 await test('mandatory answer roster, source availability and citation membership are closed',()=>rosterGuardProof());
 async function admissionCardProof(mutate=x=>x){for(const [state,reason] of [['retained_local',null],['retained_local','budget_exhausted'],['retained_local','context_too_large'],['retained_local','reading_unavailable'],['failed',null],['unknown',null],['preparing',null]]){const s=admitted(state,reason),later='8'.repeat(32);s.requests.push({...request(),requestId:later,answerId:null,question:'Later confirmed attempt',createdAt:104,officerDelivery:{state:'confirmed',requestId:later}});s.files[0].officerDelivery={state:'confirmed',requestId:later};s.files.push({...file(true),id:'9'.repeat(32),previewHandle:'other-same-name',officerDelivery:{state:'confirmed',requestId:later}});const h=await harness({state:s,mutate}).mount(),rows=h.log.querySelectorAll('.workspace-attachments-message');assert.equal(rows.length,2);assert.equal(rows[0].querySelectorAll('.workspace-attachments-sent-card').length,1);assert.equal(rows[0].querySelector('.workspace-attachments-sent-card').getAttribute('aria-label'),'fictional.pdf, Kept in this conversation');assert.equal(rows[1].querySelectorAll('.workspace-attachments-sent-card').length,0);assert.doesNotMatch(h.log.textContent,/Given to the model|Used in this answer|Model receipt not confirmed/);const next=h.clients[0].snapshot();next.files[0].available=false;next.files[0].previewHandle=null;await h.emit(next);const card=h.log.querySelector('.workspace-attachments-sent-card');assert.equal(card.tagName,'DIV');assert.equal(card.getAttribute('aria-label'),'fictional.pdf, Not available to Motet');h.controller.dispose();}}
 await test('all admitted no-answer outcomes stay Kept despite a later confirmation',()=>admissionCardProof());
 async function frozenRosterProof(mutate=x=>x){const s=cited(),r2='8'.repeat(32),f2='9'.repeat(32),a2='a'.repeat(32);s.files.push({...file(true),id:f2,name:'fictional.pdf',previewHandle:'second-file',admissionRequestId:r2,officerDelivery:{state:'confirmed',requestId:r2}});s.requests.push({...request(),requestId:r2,draftId:'b'.repeat(32),answerId:a2,question:'Later new same-name file',createdAt:104,officerDelivery:{state:'confirmed',requestId:r2}});s.answers.push({...answer(),id:a2,requestId:r2,text:'Later answer',suppliedFileIds:[f2,ids.file],citations:[{...s.answers[0].citations[0],id:'later-cite',previewHandle:'later-citation'}]});const h=await harness({state:s,mutate}).mount(),rows=h.log.querySelectorAll('.workspace-attachments-message');assert.equal(rows[0].querySelectorAll('.workspace-attachments-sent-card').length,1,'later source cannot rewrite older frozen list');assert.deepEqual(rows[1].querySelectorAll('.workspace-attachments-sent-card').map(n=>n.getAttribute('aria-label')),['fictional.pdf, Given to the model','fictional.pdf, Used in this answer']);const next=h.clients[0].snapshot();next.answers[1].suppliedFileIds.reverse();await h.emit(next);assert.deepEqual(h.log.querySelectorAll('.workspace-attachments-message')[1].querySelectorAll('.workspace-attachments-sent-card').map(n=>n.getAttribute('aria-label')),['fictional.pdf, Used in this answer','fictional.pdf, Given to the model'],'roster-only change repaints in exact order');next.files[0].available=false;next.files[0].previewHandle=null;for(const a of next.answers)Object.assign(a,{state:'source_unavailable',sourceValidation:'invalid',text:null,citations:[],suppliedFileIds:[]});await h.emit(next);const revoked=h.log.querySelectorAll('.workspace-attachments-message');assert.equal(revoked[0].querySelectorAll('.workspace-attachments-sent-card').length,0,'unjoined original source is not recovered from old roster');assert.deepEqual(revoked[1].querySelectorAll('.workspace-attachments-sent-card').map(n=>n.getAttribute('aria-label')),['fictional.pdf, Kept in this conversation'],'positive original f2 remains available without supplying old roster');assert.doesNotMatch(h.log.textContent,/Used in this answer|Given to the model|Later answer/);next.files[1].available=false;next.files[1].previewHandle=null;await h.emit(next);assert.equal(h.log.querySelector('.workspace-attachments-sent-card').getAttribute('aria-label'),'fictional.pdf, Not available to Motet');next.files[1].admissionRequestId=null;await h.emit(next);assert.equal(h.log.querySelectorAll('.workspace-attachments-sent-card').length,0,'origin-only invalidation removes association');}
 await test('older subset stays frozen, ordered full roster and revoked original metadata remain distinct',()=>frozenRosterProof());
 function imageAnswer(value=''){const s=snapshot();s.files[0].mediaType='image/png';s.answers[0].text=value;s.answers[0].citations=[{id:'whole-image',kind:'upload',fileId:ids.file,label:'Whole fictional image',location:{image:true},available:true,previewHandle:'whole-image-handle'}];return s;}
 async function emptyProof(mutate=x=>x){for(const value of ['', ' \t\n']){const s=imageAnswer(value),h=await harness({state:s,mutate}).mount(),reply=h.log.querySelector('.workspace-attachments-answer');assert.ok(reply);assert.equal(reply.querySelectorAll('.workspace-attachments-answer-paragraph').length,0);assert.equal(reply.querySelector('.workspace-attachments-answer-unavailable').textContent,"Motet's answer had no text.");assert.equal(reply.querySelector('.workspace-attachments-answer-unavailable').getAttribute('role'),'status');assert.match(reply.textContent,/From your files · 1/);assert.match(reply.textContent,/Motet · Haiku 5.5/);assert.equal(h.controller.state.answers[0].text,value,'classification does not mutate canonical display');for(const citations of [[],cited().answers[0].citations]){const bad=copy(s);bad.answers[0].citations=citations;assert.equal(h.api.validate(bad),false,'no-text requires whole-image, not PDF/zero citations');}const mixed=copy(s);mixed.files.push({...file(true),id:'9'.repeat(32),previewHandle:'mixed-pdf'});mixed.usableFileCount=2;mixed.answers[0].suppliedFileIds.push('9'.repeat(32));mixed.answers[0].citations.push({...cited().answers[0].citations[0],fileId:'9'.repeat(32)});assert.equal(h.api.validate(mixed),true);const invalid=h.clients[0].snapshot();invalid.answers[0].citations=[];await h.emit(invalid);assert.equal(h.log.querySelector('.workspace-attachments-answer'),null,'invalid replacement withdraws old citation-only answer');}}
 await test('exact empty and whitespace image answers have quiet page status and no invented prose',()=>emptyProof());
 await test('nonblank display stays verbatim and protocol leakage fails closed',async()=>{const s=snapshot();s.answers[0].text='  Literal first line.\n\nSecond line.  ';const h=await harness({state:s}).mount();assert.deepEqual(h.log.querySelectorAll('.workspace-attachments-answer-paragraph').map(n=>n.textContent),['  Literal first line.','Second line.  ']);assert.equal(h.log.querySelector('.workspace-attachments-source-gone'),null);const bad=h.clients[0].snapshot();bad.answers[0].text='IMAGE_SOURCE: not display';await h.emit(bad);assert.doesNotMatch(h.log.textContent,/Literal|IMAGE_SOURCE/);});
 await kills('original admission must resolve a consumed draft request',s=>s.replace("r.draftId===null||r.state==='prepared'||",''),originGuardProof);
 await kills('unknown origin cannot borrow a request delivery identity',s=>s.replace('s.requests.find(r=>r.requestId===f.admissionRequestId)','s.requests[0]'),originGuardProof);
 await kills('supplied source must still be available',s=>s.replace('f=>f.id===id&&f.available','f=>f.id===id'),rosterGuardProof);
 await kills('citation membership is answer-specific',s=>s.replace('||!a.suppliedFileIds.includes(c.fileId)',''),rosterGuardProof);
 await kills('required roster cannot be inferred from current files',s=>s.replace("const available=a.state==='available',window=a.priorAnswerWindow;", "if(!Object.hasOwn(a,'suppliedFileIds'))a.suppliedFileIds=s.files.map(f=>f.id);const available=a.state==='available',window=a.priorAnswerWindow;").replace("'citations','suppliedFileIds','answeredAt','priorAnswerWindow'])","'citations','answeredAt','priorAnswerWindow',...(Object.hasOwn(a,'suppliedFileIds')?['suppliedFileIds']:[])])"),rosterGuardProof);
 await kills('admitted card cannot borrow later global confirmed delivery',s=>s.replace('return {text:disposition,unavailable:false,op};',"return {text:f.officerDelivery?.state==='confirmed'?'Given to the model':disposition,unavailable:false,op};"),admissionCardProof);
 await kills('no-answer cards require exact original admission identity',s=>s.replace('snapshot.files.filter(f=>f.admissionRequestId===r.requestId)','snapshot.files'),admissionCardProof);
 await kills('older answer cannot acquire current files outside its frozen roster',s=>s.replace('supplied?a.suppliedFileIds:', 'supplied?snapshot.files.map(f=>f.id):'),frozenRosterProof);
 await kills('whitespace display must satisfy the same image guard as exact empty',s=>s.replace("a.text.trim()!==''||a.citations.some", "a.text!==''||a.citations.some"),emptyProof);
 await kills('no-text requirement cannot be dropped for PDF-only answers',s=>s.replace("&&(!available||a.text.trim()!==''||a.citations.some(c=>c.location.image===true))",''),emptyProof);
 async function actualHistoryRecoveryProof(mutate=x=>x){
  const {webcrypto}=require('node:crypto'),{createOfficerDocumentsClient}=require('../src/web/officer-documents-client.js');
  let h;return ownerFixture(async origin=>{
  try{
    const ready=defer(),admitted=defer(),failed=defer(),recovered=defer(),requests=[];let failNext=false,phase='setup';const runtime={key:'fictional-officer-browser-fixture-key',crypto:webcrypto,create:createOfficerDocumentsClient,fetch:(p,opts)=>{requests.push([p,opts?.method||'GET']);if(failNext&&p.startsWith('/api/attachments/conversations/current')&&(opts?.method||'GET')==='GET'){failNext=false;return Promise.reject(Error('One fictional transport loss'));}return fetch(origin+p,opts)},changed:s=>{if(s.complete&&s.available&&!s.busy&&!s.error)ready.resolve();if(s.complete&&!s.busy&&s.requests.some(r=>r.state==='retained_local'))admitted.resolve();if(!s.busy&&s.error&&phase==='fail')failed.resolve();if(s.complete&&!s.busy&&!s.error&&phase==='recover')recovered.resolve();}};
    h=harness({runtime,mutate});h.controller.sync();await ready.promise;await tick();await tick();await h.clients[0].addFiles([new File(['%PDF-1.4\nFictional offline document.\n%%EOF'],'fictional.pdf',{type:'application/pdf'})]);await tick();h.input.value='';h.controller.send();await admitted.promise;await tick();await tick();assert.ok(h.controller.state.requests.length);assert.ok(h.log.querySelector('.workspace-attachments-message'));const beforePosts=requests.filter(x=>x[1]!=='GET').length;
    assert.ok(h.controller.chooseFiles(true));h.input.value='Unsent text stays here';phase='fail';failNext=true;h.controller.lookAgain();await failed.promise;await tick();await tick();assert.equal(h.controller.state.complete,false);assert.equal(h.controller.state.available,false);assert.ok(h.controller.state.requests.length,'actual incomplete client retains old request records');assert.equal(h.log.querySelector('.workspace-attachments-message'),null,'unvalidated history stays withdrawn');assert.ok(h.find('Look again'),'invisible old rows cannot hide read recovery');assert.match(h.doc.body.querySelector('.workspace-live-document-read-recovery').textContent,/Motet could not read this conversation.s files, so nothing is being sent yet/);assert.doesNotMatch(h.doc.body.textContent,/cannot take files on this computer right now/);assert.equal(h.find('Files').disabled,false);assert.equal(h.send.disabled,true);assert.equal(h.find('Attach files').disabled,true);assert.equal(requests.filter(x=>x[1]!=='GET').length,beforePosts);
    phase='recover';h.find('Look again').click();await recovered.promise;await tick();await tick();assert.equal(h.doc.body.querySelector('.workspace-live-document-read-recovery'),null);assert.ok(h.log.querySelector('.workspace-attachments-message'));assert.equal(h.input.value,'Unsent text stays here');assert.equal(requests.filter(x=>x[1]!=='GET').length,beforePosts,'explicit recovery performs only GET');assert.equal(h.calls.filter(x=>Array.isArray(x)&&x[0]==='nativePost').length,0);const stats=await (await fetch(origin+'/fixture/metadata',{headers:{'X-Live-Room-Key':runtime.key}})).json();assert.equal(stats.fakeProviderCalls,0);assert.equal(stats.ordinaryAskBlocked,0);assert.equal(stats.outboundBlocked,0);
  }finally{h?.controller.dispose();}
  },[]);
 }
 await privateHttpTest('actual module and HTTP: retained stale history cannot hide explicit failed-read recovery',()=>actualHistoryRecoveryProof());
 await privateHttpKills('incomplete read is not positive reading-off evidence',s=>s.replace("(snapshot.documentsEnabled===false||snapshot.context?.modelId===null||snapshot.complete&&snapshot.error===null&&!snapshot.busy&&!operation)","(!snapshot.busy&&!operation)"),actualHistoryRecoveryProof);
 await privateHttpKills('withdrawn request rows cannot serve as visible read recovery anchors',s=>s.replace("if(readRecovery)return {text:","if(readRecovery&&!snapshot?.requests.length)return {text:"),actualHistoryRecoveryProof);
 async function actualFirstRefusalProof(mutate=x=>x){
  const {webcrypto}=require('node:crypto'),{createOfficerDocumentsClient}=require('../src/web/officer-documents-client.js');
  let h;return ownerFixture(async origin=>{
  try{
    const ready=defer(),refused=defer(),requests=[],runtime={key:'fictional-officer-browser-fixture-key',crypto:webcrypto,create:createOfficerDocumentsClient,fetch:(p,opts)=>{requests.push([p,opts?.method||'GET']);return fetch(origin+p,opts)},changed:s=>{if(s.complete&&s.available&&!s.busy&&!s.error)ready.resolve();if(!s.busy&&s.error?.code==='file_unavailable')refused.resolve();}};
    h=harness({runtime,mutate});h.controller.sync();await ready.promise;await tick();await tick();assert.equal(h.controller.routing,'ordinary');assert.equal(h.controller.state.conversation,null);const before=JSON.stringify([h.controller.state.conversation,h.controller.state.draft,h.controller.state.uploads]);const requestCount=requests.length;
    h.find('Attach files').click();const picker=h.doc.body.all().find(n=>n.type==='file');picker.files=[new File(['fictional plain text'],'fictional.txt',{type:'text/plain'})];picker.event('change');await refused.promise;await tick();await tick();assert.equal(requests.length,requestCount,'real preflight makes zero HTTP requests');assert.equal(JSON.stringify([h.controller.state.conversation,h.controller.state.draft,h.controller.state.uploads]),before,'actual client makes no draft/row/allocation');assert.match(h.doc.body.textContent,/Those files were not added/);assert.equal(h.controller.routing,'ordinary','current proven empty preflight restores ordinary route');assert.equal(h.find('Attach files').disabled,false);assert.equal(h.send.disabled,false);h.input.value='ordinary text remains allowed';h.context.cuDraftSave();assert.equal(h.context.CU.drafts.get('room'),'ordinary text remains allowed');void h.context.ofSend();await tick();assert.equal(h.calls.filter(x=>Array.isArray(x)&&x[0]==='nativePost'&&x[1]==='/ask').length,1,'actual native handler receives the ordinary send');assert.equal(requests.length,requestCount,'no document/model HTTP send');assert.doesNotMatch(h.doc.body.textContent,/Those files were not added|Motet could not send that here just now/,'ordinary Send clears only the completed selection presentation, with no stale generic replacement');assert.equal(h.controller.routing,'ordinary');assert.equal(h.controller.state.conversation,null);assert.equal(h.controller.state.uncertain,false);
  }finally{h?.controller.dispose();}
  },[]);
 }
 await privateHttpTest('actual module and disposable HTTP: first refused selection releases only proven empty local hold',()=>actualFirstRefusalProof());

 async function actualModalReadProof(mutate=x=>x){
  const {webcrypto}=require('node:crypto'),{createOfficerDocumentsClient}=require('../src/web/officer-documents-client.js');
  let h,waiter;return ownerFixture(async origin=>{
  try{
    const ready=defer(),requests=[],invalid=[];let drop=true,callbacks=0;const runtime={key:'fictional-officer-browser-fixture-key',crypto:webcrypto,create:createOfficerDocumentsClient,fetch:(p,opts)=>{const method=opts?.method||'GET',entry={p,method,delivered:true};requests.push(entry);if(drop&&method==='POST'&&/\/deletions\/[^/]+\/confirm$/.test(p)){drop=false;entry.delivered=false;return Promise.reject(Error('Fictional confirmation lost before send'));}return fetch(origin+p,opts)},changed:s=>{callbacks++;if(!h.api.validate(s))invalid.push(copy(s));if(s.complete&&s.management.complete&&!s.busy&&!s.error)ready.resolve();if(waiter&&!s.busy){const w=waiter;waiter=null;w.resolve();}}};
    async function settle(click){const done=defer();waiter=done;let timer;try{click();await Promise.race([done.promise,new Promise((_,reject)=>{timer=setTimeout(()=>reject(Error('Modal operation did not settle')),10000)})]);await tick();await tick();}finally{clearTimeout(timer);waiter=null;}}
    h=harness({runtime,mutate});h.controller.sync();await ready.promise;await tick();await tick();h.input.value='Unsent composer text';h.find('Files').click();const file=h.controller.state.management.files[0];await settle(()=>h.find('Delete '+file.name).click());const first=h.controller.state.deletion.confirmationHandle,operationId=h.controller.state.deletion.id;assert.ok(first);await settle(()=>h.find('Delete file').click());assert.equal(h.controller.state.deletion.confirmationHandle,null);assert.equal(h.controller.state.deletion.uncertain,true);assert.equal(h.controller.state.complete,false);assert.equal(h.controller.state.answers.length,0);assert.equal(h.find('Delete file'),undefined);const beforeRead=requests.length,oldLook=h.find('Look again');await settle(()=>oldLook.click());const reads=requests.slice(beforeRead);assert.equal(reads.length,1,'modal recovery reads only its exact operation');assert.equal(reads[0].method,'GET');assert.match(reads[0].p,new RegExp('/deletions/'+operationId+'$'));const recovered=h.controller.state.deletion;assert.equal(recovered.id,operationId);assert.equal(recovered.state,'confirm');assert.equal(recovered.uncertain,true,'read does not deny the already issued command');assert.ok(recovered.confirmationHandle);assert.notEqual(recovered.confirmationHandle,first);assert.equal(h.controller.state.complete,false,'issued confirmation publication barrier stays held');assert.equal(h.controller.state.answers.length,0);assert.equal(h.find('Delete file').disabled,false);assert.equal(h.find('Keep the file'),undefined);assert.equal(requests.filter(x=>x.method==='POST'&&/\/confirm$/.test(x.p)).length,1,'read never repeats confirmation');oldLook.onclick();await tick();assert.equal(requests.length,beforeRead+1,'detached old read callback cannot repeat');await settle(()=>h.find('Delete file').click());assert.equal(h.controller.state.deletion.state,'deleted');assert.equal(h.controller.state.deletion.releasedBytes,file.bytes);assert.equal(requests.filter(x=>x.method==='POST'&&/\/confirm$/.test(x.p)).length,2,'only the two explicit confirmations attempted');assert.equal(requests.filter(x=>x.delivered&&x.method==='POST'&&/\/confirm$/.test(x.p)).length,1,'one actual HTTP confirmation reached server');h.find('Close').click();await tick();await tick();assert.equal(h.doc.activeElement.liveReturnKey,'operation:'+file.id);assert.equal(h.input.value,'Unsent composer text');assert.deepEqual(invalid,[],'all actual intermediate and final callbacks use the closed validator');assert.ok(callbacks>8);const stats=await(await fetch(origin+'/fixture/metadata',{headers:{'X-Live-Room-Key':runtime.key}})).json();assert.equal(stats.fakeProviderCalls,0);assert.equal(stats.ordinaryAskBlocked,0);assert.equal(stats.outboundBlocked,0);
  }finally{h?.controller.dispose();}
  },['--seed-file']);
 }
 await privateHttpTest('actual client HTTP lost-before-send modal read creates fresh handle without retrying',()=>actualModalReadProof());
 await privateHttpKills('actual HTTP modal generic refresh cannot mint the fresh confirmation',s=>s.replace("recovery?()=>void action('openDeletion',[recovery.operationHandle]):lookAgain",'lookAgain'),actualModalReadProof);
 await test('Files reading-unavailable sentence requires complete current restoration',async()=>{for(const off of [true,false]){const s=off?managed():snapshot();s.available=false;const h=await harness({state:s,...(off?{gate:managementGate()}:{})}).mount();const current=h.clients[0].snapshot();current.complete=true;current.available=false;await h.emit(current);h.find('Files').click();const dialog=()=>h.doc.body.all().find(n=>n.tagName==='DIALOG');assert.match(dialog().textContent,/Motet cannot take files on this computer right now\. You can still delete files kept here\./,'complete management-only or unqualified outcome stays honest');assert.equal(h.find('Delete fictional.pdf').disabled,false);current.complete=false;await h.emit(current);assert.doesNotMatch(dialog().textContent,/Motet cannot take files/);assert.equal(h.find('Open fictional.pdf'),undefined);assert.equal(h.find('Delete fictional.pdf').disabled,false,'management rights remain independent of history completeness');assert.equal(h.send.disabled,false);assert.equal(h.find('Attach files').disabled,true);assert.equal(mutations(h).length,0);}}
 );
 async function actualFilesReadNoticeProof(mutate=x=>x){
  const {webcrypto}=require('node:crypto'),{createOfficerDocumentsClient}=require('../src/web/officer-documents-client.js');
  let h,waiter;return ownerFixture(async origin=>{
  try{
    const failed=defer(),requests=[],invalid=[];let callbacks=0;const runtime={key:'fictional-officer-browser-fixture-key',crypto:webcrypto,create:createOfficerDocumentsClient,fetch:(p,opts)=>{requests.push({p,method:opts?.method||'GET'});return fetch(origin+p,opts)},changed:s=>{callbacks++;if(!h.api.validate(s))invalid.push(copy(s));if(!s.busy&&s.error&&s.management.firstHandle)failed.resolve();if(waiter&&!s.busy){const w=waiter;waiter=null;w.resolve();}}};
    async function settle(click){const done=defer();waiter=done;let timer;try{click();await Promise.race([done.promise,new Promise((_,reject)=>{timer=setTimeout(()=>reject(Error('Files read did not settle')),10000)})]);await tick();await tick();}finally{clearTimeout(timer);waiter=null;}}
    h=harness({runtime,mutate});h.controller.sync();await failed.promise;await tick();await tick();h.input.value='Keep these unsent words';assert.equal(h.controller.state.complete,false);assert.equal(h.controller.state.available,false);assert.equal(h.controller.state.management.complete,false);h.find('Files').click();const dialog=()=>h.doc.body.all().find(n=>n.tagName==='DIALOG');assert.match(dialog().textContent,/The files kept here could not be listed/);assert.doesNotMatch(dialog().textContent,/Motet cannot take files on this computer right now/);assert.equal(dialog().querySelectorAll('button').find(b=>b.getAttribute('aria-label')==='Look again').disabled,false);assert.equal(h.find('Attach files').disabled,true);assert.equal(h.send.disabled,false);const beforeFirst=requests.length;await settle(()=>dialog().querySelectorAll('button').find(b=>b.getAttribute('aria-label')==='Look again').click());assert.ok(requests.slice(beforeFirst).every(r=>r.method==='GET'));assert.equal(h.controller.state.management.complete,true);assert.equal(h.controller.state.complete,false,'First does not establish complete reading');assert.equal(h.controller.state.available,false);assert.doesNotMatch(dialog().textContent,/Motet cannot take files on this computer right now/);const f=h.controller.state.management.files[0];assert.equal(h.find('Open '+f.name),undefined);assert.equal(h.find('Delete '+f.name).disabled,false);assert.equal(h.find('Attach files').disabled,true);assert.equal(h.send.disabled,false);assert.equal(h.doc.body.querySelector('.workspace-live-document-read-recovery'),null);const beforeFull=requests.length;await settle(()=>h.find('Look again').click());assert.ok(requests.slice(beforeFull).every(r=>r.method==='GET'));assert.equal(h.controller.state.complete,true);assert.equal(h.controller.state.available,true);assert.equal(h.doc.body.querySelector('.workspace-live-document-read-recovery'),null);assert.equal(h.find('Attach files').disabled,false);assert.equal(h.send.disabled,false);h.find('Files').click();assert.ok(h.find('Open '+f.name));assert.doesNotMatch(dialog().textContent,/Motet cannot take files on this computer right now/);assert.equal(h.input.value,'Keep these unsent words');assert.equal(requests.filter(r=>r.method!=='GET').length,0,'all page recovery is read-only, no prepare/confirm/question');assert.deepEqual(invalid,[]);assert.ok(callbacks>5);const stats=await(await fetch(origin+'/fixture/metadata',{headers:{'X-Live-Room-Key':runtime.key}})).json();assert.equal(stats.fakeProviderCalls,0);assert.equal(stats.ordinaryAskBlocked,0);assert.equal(stats.outboundBlocked,0);
  }finally{h?.controller.dispose();}
  },['--seed-file','--management-fault','unreadable-once']);
 }
 await privateHttpTest('actual unreadable-once Files and First do not claim reading-off before full restoration',()=>actualFilesReadNoticeProof());
 await privateHttpKills('actual incomplete Files read is not reading-off evidence',s=>s.replace("if(!snapshot.available&&snapshot.complete)body.append(", "if(!snapshot.available)body.append("),actualFilesReadNoticeProof);
 async function localQuestionProof(mutate=x=>x){
  const s=snapshot();
  s.draft=draft();
  const h=await harness({state:s,mutate}).mount();
  h.input.value='A fictional follow-up';h.controller.send();
  const captured=h.journal.snapshot().receipt;
  const preparedId='b'.repeat(32);
  await h.journal.markPrepare(captured.id,ids.conversation);
  const lost=h.clients[0].snapshot();lost.busy=false;lost.uncertain=true;
  lost.error={code:'future_transport_code',message:'PRIVATE_RAW_SENTINEL'};
  await h.resolve('send',lost);
  assert.match(h.log.textContent,/did not hear whether this question was recorded/);
  assert.doesNotMatch(h.log.textContent,/PRIVATE_RAW_SENTINEL|may be charged/);
  assert.equal(h.send.disabled,false);
  assert.equal(h.input.value,'');
  const reload=await harness({state:lost,pendingState:h.journal.snapshot().receipt,mutate}).mount();
  assert.match(reload.log.textContent,/A fictional follow-up.*Attached to this question/s);
  assert.equal(reload.input.value,'ordinary draft');
  reload.find('Look again').click();
  const read=reload.clients[0].snapshot();read.complete=true;read.busy=false;read.error=null;
  read.requests.push({...request(),requestId:preparedId,draftId:ids.draft,answerId:null,state:'prepared',canAbandon:true,question:captured.question,createdAt:101,officerDelivery:{state:'not_sent',requestId:null}});
  await reload.resolve('refresh',read);
  assert.match(reload.log.textContent,/did not hear whether this question was recorded/,'same text or draft does not settle the pending receipt');
  await reload.journal.recordPrepared(captured.id,preparedId);
  await reload.emit({...read,pendingMatch:{id:'6ea2fa40-0287-4cf1-b64c-c5d30ff497a9',requestId:preparedId}});
  assert.match(reload.log.textContent,/did not hear whether this question was recorded/,'another local attempt cannot adopt the request');
  const exact={...read,pendingMatch:{id:captured.id,requestId:preparedId}};
  await reload.emit(exact);
  assert.doesNotMatch(reload.log.textContent,/did not hear whether this question was recorded/);
  assert.equal(reload.log.textContent.split(captured.question).length,2,'exact match replaces the receipt once');
  assert.match(reload.log.textContent,/Attached to this question.*Not started/s);
  assert.ok(reload.find('Cancel unstarted request'));
  const rows=reload.controller.conversationRows(),matched=rows.find(r=>r.id.endsWith(captured.id));
  assert.equal(matched.orderAt,captured.submittedAt);assert.match(matched.el.querySelector('.workspace-attachments-message-meta').title,/Time sent in this browser/);
  assert.equal(events(reload).filter(x=>x[0]==='send').length,0);
 }
 await test('pending receipt restores without replay and only exact digest match replaces it',()=>localQuestionProof());
 await kills('page cannot replace a pending question on another receipt’s match',s=>s.replace("match?.id!==receipt.id||",''),localQuestionProof);
 // The page's real Thinking line, fed by this controller's own send state.
 function thinkingShown(h){
  const p={hidden:true,_text:'',nextElementSibling:null,classList:{contains:()=>false}},log={children:[p],insertBefore(){throw Error('Already placed progress must stay connected')}},ctx={$:()=>p,OF:{busy:false,pending:null},OFUI:{recipient:'watch'},cuVisible:()=>true,ofCurrent:()=>({context:{scope:'room'}}),cuTarget:()=>null,cuScrollSnapshot:()=>({near:false}),txt:(n,v)=>{n._text=v},ofLog:log,ofScrollToLatest(){},workspaceLiveDocumentsSending:()=>h.controller.fileSending()};p.parentNode=log;
  vm.createContext(ctx);vm.runInContext(source('ofProgressPaint')+'\nofProgressPaint();',ctx);return !p.hidden&&p._text==='Thinking';
 }
 async function inFlightQuestionProof(mutate=x=>x){
  const s=snapshot();
  s.draft=draft();
  const h=await harness({state:s,mutate}).mount();
  const failures=log=>log.querySelectorAll('.workspace-attachments-send-failure');
  h.input.value='A fictional question in flight';h.controller.send();await tick();
  assert.match(h.log.textContent,/A fictional question in flight.*Attached to this question.*You to Motet/s);
  assert.equal(failures(h.log).length,0,'no failure card while this tab is still sending');
  assert.doesNotMatch(h.log.textContent,/did not hear whether this question was recorded|Not confirmed/);
  assert.equal(h.controller.fileSending(),true,'the Thinking line shows while the send runs');
  assert.equal(thinkingShown(h),true,'the real Thinking line is shown');
  const lost=h.clients[0].snapshot();lost.busy=false;lost.uncertain=true;
  await h.resolve('send',lost);
  assert.equal(h.controller.fileSending(),false);
  assert.equal(thinkingShown(h),false,'the real Thinking line goes when the send ends');
  assert.equal(failures(h.log).length,1,'a send that ends uncertain still shows the card');
  assert.match(h.log.textContent,/Not confirmed.*did not hear whether this question was recorded/s);
  const reload=await harness({state:lost,pendingState:h.journal.snapshot().receipt,mutate}).mount();
  assert.equal(reload.controller.fileSending(),false);
  assert.equal(failures(reload.log).length,1,'a reload with an unmatched receipt still shows the card');
 }
 await test('a file question still sending waits with the Thinking line and no failure card',()=>inFlightQuestionProof());
 async function otherTabReceiptProof(mutate=x=>x){
  const s=snapshot();
  s.draft=draft();
  const h=await harness({state:s,captureReceipt:false,mutate}).mount();
  const failures=log=>log.querySelectorAll('.workspace-attachments-send-failure');
  h.input.value='This tab’s fictional question';h.controller.send();await tick();
  // Another tab's receipt lands in the shared journal while this tab's own send has not captured one.
  h.publishReceipt({id:'0c6b9a51-2f1e-4d8e-9b7a-3e5f1c2d4a6b',conversationId:s.conversation?.id||null,draftId:null,scopeId:h.env.scopeId,question:'Another tab’s fictional question',files:[],phase:'captured',requestId:null,submittedAt:108});
  await tick();
  assert.equal(h.controller.fileSending(),false,'this tab does not claim a receipt its send did not capture');
  assert.equal(thinkingShown(h),false);
  assert.doesNotMatch(h.log.textContent,/Another tab’s fictional question/,'an unclaimed receipt waits until this tab’s send ends');
  assert.equal(failures(h.log).length,0);
  const lost=h.clients[0].snapshot();lost.busy=false;lost.uncertain=true;
  await h.resolve('send',lost);
  assert.match(h.log.textContent,/Another tab’s fictional question/);
  assert.equal(failures(h.log).length,1,'once this tab’s send ends, the unmatched receipt shows the recovery card');
 }
 await test('a receipt this tab’s send did not capture is never drawn as this tab’s waiting question',()=>otherTabReceiptProof());
 async function clearedMidSendProof(mutate=x=>x){
  const s=snapshot();
  s.draft=draft();
  const h=await harness({state:s,mutate}).mount();
  const failures=log=>log.querySelectorAll('.workspace-attachments-send-failure');
  h.input.value='A fictional question settled elsewhere';h.controller.send();await tick();
  const captured=h.journal.snapshot().receipt;
  // Another tab confirms this receipt and clears it from the shared journal before this send returns.
  h.publishReceipt(null);await tick();
  assert.match(h.log.textContent,/A fictional question settled elsewhere/,'the question stays while its own send runs');
  assert.equal(h.controller.fileSending(),true,'Thinking stays too');
  assert.equal(thinkingShown(h),true);
  assert.equal(failures(h.log).length,0);
  // Once its request is listed, the request row takes over and the question is shown once.
  const preparedId='c'.repeat(32);
  h.publishReceipt({...captured,phase:'prepare_may_have_started',requestId:preparedId});h.publishReceipt(null);await tick();
  const listed=h.clients[0].snapshot();listed.complete=true;
  listed.requests.push({...request(),requestId:preparedId,draftId:captured.draftId,answerId:null,state:'preparing',canAbandon:false,question:captured.question,createdAt:110,officerDelivery:{state:'not_sent',requestId:null}});
  await h.emit(listed);
  assert.equal(h.log.textContent.split(captured.question).length,2,'the listed request replaces the kept question');
  assert.match(h.log.textContent,/A fictional question settled elsewhere.*Waiting for Motet/s,'the shown copy is the listed request');
  const done=h.clients[0].snapshot();done.busy=false;
  await h.resolve('send',done);
  assert.equal(h.controller.fileSending(),false);
  assert.equal(failures(h.log).length,0,'nothing unmatched is left for a recovery card');
 }
 await test('a receipt cleared by another tab mid-send keeps this tab’s question until its request is listed',()=>clearedMidSendProof());
 await kills('the question vanishes when another tab clears its receipt mid-send',s=>s.replace(':keptAttempt();',':null;'),clearedMidSendProof);
 await kills('page claims any receipt seen during its own send',s=>s.replace("ownSend={stamp:operation.stamp,id:record.id,receipt:record};","").replace("unclaimed={stamp:operation.stamp,id:pendingAttempt.id};","ownSend={stamp:operation.stamp,id:pendingAttempt.id,receipt:pendingAttempt};"),otherTabReceiptProof);
 await kills('page shows the failure card while its own send is running',s=>s.replace('if(sendingOwn()&&r.id===ownSend.id)add(','if(false)add('),inFlightQuestionProof);
 // Memory probes. Each reduces one check to "this field is still held", so the page shows whether that field was let go:
 // sendingOwn() to ownSend (Thinking stays on), receiptUnclaimed() to unclaimed (the question stays hidden).
 const holdsOwn=s=>s.replace("function sendingOwn(){return !!(operation?.name==='send'&&ownSend?.stamp===operation.stamp)}","function sendingOwn(){return !!ownSend}");
 const holdsUnclaimed=s=>s.replace("function receiptUnclaimed(){return !!(pendingAttempt&&operation?.name==='send'&&ownSend?.id!==pendingAttempt.id&&unclaimed?.stamp===operation.stamp&&unclaimed.id===pendingAttempt.id)}","function receiptUnclaimed(){return !!(pendingAttempt&&unclaimed)}");
 async function releasedReceiptProof(mutate=x=>x){
  const question='A fictional question to let go of';
  const start=async probe=>{const s=snapshot();s.draft=draft();const h=await harness({state:s,mutate:code=>mutate(probe(code))}).mount();h.input.value=question;h.controller.send();await tick();return h;};
  const lost=async h=>{const done=h.clients[0].snapshot();done.busy=false;done.uncertain=true;await h.resolve('send',done);};
  let h=await start(holdsOwn);assert.equal(h.controller.fileSending(),true);await lost(h);
  assert.equal(h.controller.fileSending(),false,'ownSend is let go when the send ends');
  h=await start(holdsOwn);h.controller.invalidate('view');
  assert.equal(h.controller.fileSending(),false,'ownSend is let go when the view is reset');
  h=await start(holdsUnclaimed);await lost(h);
  assert.match(h.log.textContent,new RegExp(question),'unclaimed is let go when the send ends');
  h=await start(holdsUnclaimed);h.controller.invalidate('view');h.controller.sync();await tick();await lost(h);
  assert.match(h.log.textContent,new RegExp(question),'unclaimed is let go when the view is reset');
 }
 await test('a captured file question is not kept after its send ends or the view is reset',()=>releasedReceiptProof());
 await kills('ownSend is kept after the send ends',s=>s.replace("if(operation?.stamp===stamp&&operation.name==='send'){ownSend=null;unclaimed=null;}","if(operation?.stamp===stamp&&operation.name==='send'){unclaimed=null;}"),releasedReceiptProof);
 await kills('unclaimed is kept after the send ends',s=>s.replace("if(operation?.stamp===stamp&&operation.name==='send'){ownSend=null;unclaimed=null;}","if(operation?.stamp===stamp&&operation.name==='send'){ownSend=null;}"),releasedReceiptProof);
 await kills('ownSend is kept after the view is reset',s=>s.replace('function invalidateView(resetRevision=true){view++;ownSend=null;unclaimed=null;','function invalidateView(resetRevision=true){view++;unclaimed=null;'),releasedReceiptProof);
 await kills('unclaimed is kept after the view is reset',s=>s.replace('function invalidateView(resetRevision=true){view++;ownSend=null;unclaimed=null;','function invalidateView(resetRevision=true){view++;ownSend=null;'),releasedReceiptProof);
 await test('verified no-dispatch outcome keeps a local question outside the editable draft',async()=>{
  const h=await harness().mount();selectRetained(h);
  h.input.value='A fictional question whose earlier answers changed';h.controller.send();
  const r=h.journal.snapshot().receipt,hooks=events(h).find(x=>x[0]==='send')[2];
  assert.equal(hooks.onNotAsked({id:r.id,reason:'prior_window_changed'}),false,'capture alone proves nothing');
  await h.journal.markPrepare(r.id,ids.conversation);
  assert.equal(hooks.onNotAsked({id:'6ea2fa40-0287-4cf1-b64c-c5d30ff497a9',reason:'prior_window_changed'}),false);
  assert.equal(hooks.onNotAsked({id:r.id,reason:'prior_window_changed'}),true);
  await h.journal.settle(r.id);
  const finished=h.clients[0].snapshot();finished.busy=false;await h.resolve('send',finished);
  assert.match(h.log.textContent,/Motet was not asked.*Earlier answers changed.*Nothing was sent/s);
  assert.doesNotMatch(h.log.textContent,/could not.*recorded|may be charged/);
  assert.equal(h.input.value,'');assert.equal(h.controller.routing,'ordinary');
  h.input.value='An independent question';await h.context.ofSend();
  assert.doesNotMatch(JSON.stringify(h.context.OF.turns),/earlier answers changed/);
 });
 await test('possible-charge language follows the exact execution phase',async()=>{
  const held={id:'6ea2fa40-0287-4cf1-b64c-c5d30ff497a9',question:'File attempt',conversationId:ids.conversation,draftId:null,files:[],phase:'execute_may_have_started',requestId:ids.request,scopeId:'room',submittedAt:107};
  const h=await harness({pendingState:held}).mount();
  assert.match(h.log.textContent,/may have reached Motet, and it may be charged/);
  h.input.value='An independent ordinary question';await h.context.ofSend();
  assert.doesNotMatch(JSON.stringify(events(h).find(x=>x[0]==='nativePost')),/File attempt|fictional answer|fictional.pdf/);
  h.env.locked=true;h.controller.sync();assert.doesNotMatch(h.log.textContent,/File attempt/);
 });
 await test('live sizes use decimal units without changing bytes or DTOs',async()=>{const h=harness();for(const [bytes,label]of [[0,'0 B'],[999,'999 B'],[1000,'1 KB'],[300000,'300 KB'],[1200000000,'1.2 GB']])assert.equal(h.api.bytes(bytes),label);assert.match(h.api.refusal('file_unavailable',{fileBytes:300000}),/300 KB each/);});
 await test('an Add it upload that starts and then fails reads Upload stopped, like a fresh pick',async()=>{const s=snapshot();s.draft={...draft(),files:[]};s.uploads=[{id:'refused-local',name:'orchard-label.png',mediaType:'image/png',bytes:180000,state:'failed',fileId:null,error:{code:'draft_too_large',message:'Generic.'},progress:null}];const h=await harness({state:s}).mount();h.find('Add orchard-label.png to this message').click();
   const going=h.clients[0].snapshot();going.busy=true;going.uploads=[{id:'added-one',name:'orchard-label.png',mediaType:'image/png',bytes:180000,state:'uploading',fileId:ids.file,error:null,progress:null}];going.draft={...draft()};going.draft.files[0]={...going.draft.files[0],name:'orchard-label.png',mediaType:'image/png',bytes:180000,state:'uploading'};await h.emit(going);
   const failed=copy(going);failed.busy=false;failed.uploads[0].state='failed';failed.uploads[0].error={code:'upload_unavailable',message:'RAW_ADD_SENTINEL'};failed.error={code:'upload_unavailable',message:'RAW_ADD_SENTINEL'};await h.resolve('addRefused',failed);
   assert.match(h.doc.body.textContent,/Upload stopped/);assert.match(h.doc.body.textContent,/orchard-label\.png did not finish uploading/);assert.doesNotMatch(h.doc.body.textContent,/Not added|now fits|RAW_ADD_SENTINEL/);assert.equal(h.send.disabled,true);});
 async function failureRowsProof(mutate=x=>x){
  const h=await harness({state:snapshot(false),mutate}).mount();h.find('Attach files').click();const picker=h.doc.body.all().find(n=>n.type==='file');picker.files=[{name:'fictional.pdf',type:'application/pdf',size:40}];picker.event('change');const s=h.clients[0].snapshot();s.routing='documents';s.conversation=snapshot().conversation;s.draft=draft();s.uploads=[{id:'observed-one',fileId:ids.file,name:'fictional.pdf',mediaType:'application/pdf',bytes:40,state:'uploading',progress:null,error:null}];s.busy=true;await h.emit(s);const failed=copy(s);failed.busy=false;failed.uploads[0].state='failed';failed.uploads[0].error={code:'future_upload_code',message:'RAW_UPLOAD_SENTINEL'};failed.uploads.push({...failed.uploads[0],id:'skipped-two',fileId:null,name:'skipped.png',mediaType:'image/png',error:{code:'selection_not_uploaded',message:'RAW_SKIPPED_SENTINEL'}});await h.resolve('addFiles',failed);
  assert.match(h.doc.body.textContent,/Upload stopped/);assert.match(h.doc.body.textContent,/fictional.pdf did not finish uploading/);assert.match(h.doc.body.textContent,/skipped.png was not added/);assert.match(h.doc.body.textContent,/Send is off until these files are removed/);assert.equal(h.send.disabled,true);assert.doesNotMatch(h.doc.body.textContent,/RAW_.*SENTINEL/);
  const refresh=h.clients[0].snapshot();refresh.error=null;h.controller.lookAgain();await h.resolve('refresh',refresh);assert.match(h.doc.body.textContent,/fictional.pdf did not finish uploading/,'own row evidence persists through read');const cold=await harness({state:refresh,mutate}).mount();assert.doesNotMatch(cold.doc.body.textContent,/Upload stopped|did not finish uploading/);assert.match(cold.doc.body.textContent,/fictional.pdf was not added/);assert.equal(cold.send.disabled,true);
  h.find('Remove skipped.png').click();const next=h.clients[0].snapshot();next.uploads=next.uploads.filter(u=>u.id!=='skipped-two');await h.resolve('removeUpload',next);assert.match(h.doc.body.textContent,/Send is off until this file is removed/);assert.equal(events(h).filter(x=>x[0]==='addFiles').length,1);
 }
 await test('upload stopped requires exact observed add row; skipped and cold failures stay Not added',()=>failureRowsProof());
 await kills('unobserved failed row cannot borrow upload-stopped wording',s=>s.replace("stopped=u.state==='failed'&&seen?.stopped&&current(seen)&&seen.source===JSON.stringify([u.name,u.mediaType,u.bytes,u.fileId])","stopped=u.state==='failed'"),failureRowsProof);
 async function contextualPreviewProof(mutate=x=>x){
  for(const kind of ['answer','admission','files']){const s=kind==='admission'?admitted('failed'):snapshot(),h=await harness({state:s,mutate}).mount();if(kind==='files'){h.find('Files').click();h.find('Open fictional.pdf').click();}else h.log.querySelector('.workspace-attachments-sent-card').click();const p={...preview(),officerState:'retained_local',officerPriorDelivery:'none'};p.payload.noticeParts.body='Validated original delivery sentence.';await h.resolve('preview',{...h.clients[0].snapshot(),preview:p});const modal=h.doc.body.all().find(n=>n.tagName==='DIALOG');assert.match(modal.textContent,kind==='answer'?/This file was supplied to the model as it is\./:kind==='admission'?/This file is kept in this Motet conversation\. Motet has not opened it\./:/This file was supplied to the model as it is\./);assert.equal(h.controller.state.preview.payload.noticeParts.body,'Validated original delivery sentence.','presentation must not mutate DTO');if(kind==='answer'){const gone=h.clients[0].snapshot();Object.assign(gone.answers[0],{state:'source_unavailable',sourceValidation:'invalid',text:null,citations:[],suppliedFileIds:[]});await h.emit(gone);assert.doesNotMatch(h.doc.body.textContent,/This file was supplied to the model as it is/);assert.match(h.doc.body.textContent,/Motet could not open this file.s details just now/);const count=events(h).filter(x=>x[0]==='preview').length;h.find('Look again').click();assert.equal(events(h).filter(x=>x[0]==='preview').length,count);}}
 }
 await test('card and Files view context is proved afresh without mutating original delivery',()=>contextualPreviewProof());
 await kills('available answer roster is required for contextual supply sentence',s=>s.replace("if(!a)return null;return 'This file was supplied", "return 'This file was supplied"),contextualPreviewProof);
 async function filesBusyProof(mutate=x=>x){const s=snapshot();s.busy=true;const h=await harness({state:s,mutate}).mount();assert.equal(h.find('Files').disabled,false);h.find('Files').click();assert.ok(h.doc.body.all().some(n=>n.tagName==='DIALOG'));assert.equal(h.find('Delete fictional.pdf').disabled,true);assert.equal(h.find('Open fictional.pdf').disabled,true);assert.equal(mutations(h).length,0);const empty=await harness({state:snapshot(false)}).mount();assert.equal(empty.find('Files, none kept in this conversation yet').disabled,true);assert.equal(empty.find('Files, none kept in this conversation yet').hidden,false);}
 await test('Files local read view stays reachable during upload busy without mutation rights',()=>filesBusyProof());
 await kills('readable Files cannot be blanket disabled by busy',s=>s.replace('controls.files.disabled=!filesReadable();','controls.files.disabled=!filesReadable()||snapshot.busy;'),filesBusyProof);
 await test('Resume hides only the acknowledged writable saved draft notice',async()=>{const s=snapshot();s.savedDrafts=[{id:ids.draft,state:'active',revision:4,writerGeneration:1,createdAt:100,updatedAt:101,fileCount:1,totalBytes:40,readOnly:true}];const h=await harness({state:s}).mount();h.find('Resume draft').click();const next=h.clients[0].snapshot();next.draft=draft();await h.resolve('resume',next);assert.equal(h.find('Resume draft'),undefined);assert.equal(h.controller.state.savedDrafts.length,1);next.draft.readOnly=true;await h.emit(next);assert.ok(h.find('Resume draft'));});
 await test('later failed page uses owned navigation ordinal and exact current First',async()=>{const s=snapshot();s.management.nextHandle='page-two';const h=await harness({state:s}).mount();h.find('Files').click();h.find('Next files').click();const failed=h.clients[0].snapshot();failed.busy=false;failed.management.complete=false;failed.management.files=[];failed.management.nextHandle=null;failed.error={code:'management_unavailable',message:'RAW_PAGE_FAILURE'};await h.resolve('managementPage',failed);assert.match(h.doc.body.textContent,/This page of files could not be read/);assert.ok(h.find('Back to the first page'));h.find('Back to the first page').click();assert.deepEqual(events(h).filter(x=>x[0]==='managementPage').at(-1),['managementPage','first-page']);assert.doesNotMatch(h.doc.body.textContent,/RAW_PAGE_FAILURE/);});
 await test('file drag stays quiet in the room and clears on leave or lock',async()=>{
  const h=await harness({state:snapshot(false)}).mount();const dataTransfer={types:['Files'],files:[]};
  const caption=()=>h.doc.body.querySelector('.workspace-attachments-drop-caption');
  const over=()=>h.doc.event('dragover',{dataTransfer,target:h.compose});
  assert.equal(over().prevented,undefined);assert.equal(caption(),null);
  h.env.surface='officer';h.controller.sync();over();assert.match(caption().textContent,/Drop to attach for MotetPDF or PNG/);
  h.doc.event('dragleave',{relatedTarget:null});assert.equal(caption(),null);
  over();h.env.locked=true;h.controller.sync();assert.equal(caption(),null);
  assert.equal(events(h).filter(x=>x[0]==='addFiles').length,0);
 });
 async function actualPresentation(run,{mutate=x=>x,args=[],intercept=null,observe=null}={}){
  const {webcrypto}=require('node:crypto'),{createOfficerDocumentsClient}=require('../src/web/officer-documents-client.js');
  let h,waiting;return ownerFixture(async origin=>{
  try{
   const requests=[],invalid=[],ready=defer();let callbacks=0;const runtime={key:'fictional-officer-browser-fixture-key',crypto:webcrypto,create:createOfficerDocumentsClient,fetch:async(p,opts)=>{const entry={p,method:opts?.method||'GET',forwarded:false};requests.push(entry);const forward=()=>{entry.forwarded=true;return fetch(origin+p,opts)};return intercept?intercept(entry,forward):forward()},changed:s=>{callbacks++;if(h&&!h.api.validate(s))invalid.push(copy(s));if(h&&observe)observe(s,h);if(!s.busy){if(s.complete&&s.available)ready.resolve();if(waiting?.accept(s)){const w=waiting;waiting=null;w.result.resolve();}}}};
   async function settle(fn,accept=()=>true){const result=defer(),wait={result,accept};waiting=wait;const timer=setTimeout(()=>result.reject(Error('Fictional operation did not settle: '+String(fn).slice(0,120))),10000);try{fn();await result.promise;await tick();await tick();}finally{clearTimeout(timer);if(waiting===wait)waiting=null;}}
   h=harness({runtime,mutate});h.controller.sync();await ready.promise;await tick();await tick();await run({h,settle,requests,runtime,origin});assert.deepEqual(invalid,[],'every real client callback stays closed/valid');assert.ok(callbacks>2);const stats=await(await fetch(origin+'/fixture/metadata',{headers:{'X-Live-Room-Key':runtime.key}})).json();assert.equal(stats.ordinaryAskBlocked,0);assert.equal(stats.outboundBlocked,0);return stats;
  }finally{h?.controller.dispose();}
  },args);
 }
 async function realQuestionProof(){
  for(const boundary of ['before','after','before-execution']){
   let dropped=false;
   const stats=await actualPresentation(async({h,settle,requests})=>{
    selectRetained(h);
    h.input.value='A fictional interrupted follow-up';
    await settle(()=>h.controller.send());
    const note=/Motet did not hear whether this question was recorded/;
    assert.match(h.log.textContent,note,boundary);
    assert.equal(/it may be charged/.test(h.log.textContent),boundary==='before-execution',boundary);
    assert.equal(h.input.value,'');
    assert.equal(h.controller.routing,'ordinary');
    assert.equal(h.send.disabled,false);
    const attachPaused=h.find('Attach files. Paused until the earlier file question is resolved.');
    assert.equal(attachPaused.disabled,true);
    assert.equal(attachPaused.title,attachPaused.getAttribute('aria-label'));
    assert.ok(h.controller.state.uncertain);
    const mutations=requests.filter(x=>x.method!=='GET').length;
    await settle(()=>h.controller.lookAgain());
    assert.equal(requests.filter(x=>x.method!=='GET').length,mutations);
    assert.ok(requests.some(x=>x.method==='GET'&&x.p.includes('/requests/by-prepare?')));
    assert.equal(h.send.disabled,false);
    if(boundary==='before'){
     assert.match(h.log.textContent,note);
     assert.equal(h.find('Cancel unstarted request'),undefined);
     assert.equal(h.controller.state.pendingMatch,null);
    }else{
     assert.doesNotMatch(h.log.textContent,note);
     assert.ok(h.controller.state.pendingMatch);
     assert.ok(h.find('Cancel unstarted request'));
     await settle(()=>h.find('Cancel unstarted request').click());
     assert.match(h.log.textContent,/Canceled before starting/);
     assert.equal(h.controller.state.uncertain,false);
    }
   },{args:['--seed-file'],intercept:async(entry,forward)=>{
    const match=boundary==='before-execution'?/\/requests\/[^/]+\/ask$/.test(entry.p):entry.p.endsWith('/question-intent');
    if(!dropped&&entry.method==='POST'&&match){
     dropped=true;
     if(boundary==='after')await forward();
     throw Error('Fictional lost response');
    }
    return forward();
   }});
   assert.equal(stats.fakeProviderCalls,0);
  }
 }
 await privateHttpTest('actual HTTP question losses recover by reads and never stop ordinary Send',()=>realQuestionProof());
 async function realJournalLockProof(mutate=x=>x){
  let prepares=0;
  const stats=await actualPresentation(async({h,settle,requests})=>{
   async function relock({held=null}={}){
    const first=h.clients[0],before=requests.length;
    // The real lock handler invalidates before changing the auth view so the
    // client can preserve same-owner private holds; this is not an owner change.
    h.controller.invalidate('lock');h.env.locked=true;h.controller.sync();
    assert.equal(h.controller.state,null);
    if(held)assert.doesNotMatch(h.log.textContent,/File question awaiting exact recovery/);
    assert.equal(requests.length,before);
    h.env.locked=false;
    await settle(()=>h.controller.sync(),s=>s.complete&&s.available);
    assert.equal(h.clients[0],first);
    assert.equal(h.clients.length,1,'keep the same owner client and its private holds');
    assert.equal(h.input.value,'An unsent ordinary draft');
    assert.ok(requests.slice(before).length);
    assert.ok(requests.slice(before).every(r=>r.method==='GET'),'unlock must never replay a write');
    if(held){
     assert.equal(h.controller.state.pendingMatch?.id,held.id);
     assert.equal(h.controller.state.pendingMatch?.requestId,h.controller.state.requests.find(r=>r.question===held.question)?.requestId);
     assert.ok(h.find('Cancel unstarted request'));
     assert.equal(h.log.textContent.split(held.question).length,2,'one message across lock, disk read and exact match');
    }
   }
   h.input.value='An unsent ordinary draft';
   await relock();
   assert.equal(h.find('Attach files').disabled,false);
   selectRetained(h);
   h.input.value='A file question after unlocking';
   await settle(()=>h.controller.send());
   assert.ok(h.controller.state.answers.some(a=>a.state==='available'),'new file question can use the unlocked journal');
   assert.equal(requests.filter(r=>r.method==='POST'&&/\/requests\/[^/]+\/ask$/.test(r.p)).length,1);
   selectRetained(h);
   h.input.value='File question awaiting exact recovery';
   await settle(()=>h.controller.send());
   assert.match(h.log.textContent,/did not hear whether this question was recorded/);
   const row=h.controller.conversationRows().find(r=>r.el.textContent.includes('File question awaiting exact recovery'));
   assert.ok(row);
   const held={id:row.id.split(':').at(-1),question:'File question awaiting exact recovery'};
   h.input.value='An unsent ordinary draft';
   await relock({held});
   assert.equal(h.controller.routing,'ordinary');
   assert.equal(h.send.disabled,false);
   assert.equal(h.find('Attach files. Paused until the earlier file question is resolved.').disabled,true);
   await h.context.ofSend();
   assert.match(JSON.stringify(h.context.OF.turns),/An unsent ordinary draft/);
   assert.doesNotMatch(JSON.stringify(h.context.OF.turns),/File question awaiting exact recovery/);
   assert.equal(requests.filter(r=>r.method==='POST'&&/\/requests\/[^/]+\/ask$/.test(r.p)).length,1);
  },{mutate,args:['--seed-file'],intercept:async(entry,forward)=>{
   if(entry.method==='POST'&&entry.p.endsWith('/question-intent')&&++prepares===2){
    await forward();throw Error('Fictional lost prepare response');
   }
   return forward();
  }});
  assert.equal(prepares,2);assert.equal(stats.fakeProviderCalls,1);
 }
 await privateHttpTest('actual lock and unlock keep the journal usable and recover exact pending text without writes',()=>realJournalLockProof());
 await privateHttpKills('disposing the journal on lock strands the retained client',s=>s.replace('journal?.invalidate();','journal?.dispose();'),realJournalLockProof);
 async function realUploadPresentation(mutate=x=>x){for(const receiver of [false,true]){let dropped=false;const stats=await actualPresentation(async({h,settle,requests})=>{
   const chosen=[new File(['%PDF-1.4\nFictional bounded document.\n%%EOF'],'fictional.pdf',{type:'application/pdf'}),new File(['%PDF-1.4\nFictional skipped document.\n%%EOF'],'skipped.pdf',{type:'application/pdf'})];h.find('Attach files').click();const picker=h.doc.body.all().find(n=>n.type==='file');picker.files=chosen;await settle(()=>picker.event('change'));assert.match(h.doc.body.textContent,/fictional.pdf did not finish uploading/);assert.match(h.doc.body.textContent,/skipped.pdf was not added/);assert.match(h.doc.body.textContent,/Send is off until these files are removed/);assert.equal(h.send.disabled,true);const count=requests.length;h.find('Remove fictional.pdf').click();assert.equal(requests.length,count,'mapped removal disabled before read');await settle(()=>h.controller.lookAgain());assert.match(h.doc.body.textContent,/fictional.pdf did not finish uploading/);assert.equal(h.find('Remove fictional.pdf').disabled,false);const before=requests.length;await settle(()=>h.find('Remove fictional.pdf').click());assert.equal(requests.slice(before).filter(x=>x.method==='DELETE').length,1);assert.equal(requests.filter(x=>x.method==='PUT').length,1);assert.match(h.doc.body.textContent,/skipped.pdf was not added/);const local=requests.length;await settle(()=>h.find('Remove skipped.pdf').click());assert.equal(requests.length,local,'unmapped skipped row removal is local');assert.equal(h.controller.state.uploads.length,0);
  },{mutate,args:receiver?['--upload-fault','interrupted-once']:[],intercept:(entry,forward)=>{if(!receiver&&!dropped&&entry.method==='PUT'){dropped=true;throw Error('Fictional pre-forward PUT loss')}return forward()}});assert.equal(stats.fakeProviderCalls,0);}}
 await privateHttpTest('actual client failed PUT and skipped sibling keep mapped read-before-remove rights',()=>realUploadPresentation());
 async function realContextualPreview(mutate=x=>x){const stats=await actualPresentation(async({h,settle,requests})=>{
   h.find('Attach files').click();const picker=h.doc.body.all().find(n=>n.type==='file');picker.files=[new File(['%PDF-1.4\nFictional preview context.\n%%EOF'],'fictional.pdf',{type:'application/pdf'})];await settle(()=>picker.event('change'));h.input.value='';await settle(()=>h.controller.send());const original=h.controller.state.files[0],first=h.controller.state.requests[0].requestId;assert.equal(original.admissionRequestId,first);selectRetained(h);h.input.value='Summarize this fictional document';await settle(()=>h.controller.send());assert.ok(h.controller.state.answers.some(a=>a.state==='available'));const rows=h.log.querySelectorAll('.workspace-attachments-message');const oldCard=rows[0].querySelector('.workspace-attachments-sent-card'),newCard=rows.at(-1).querySelector('.workspace-attachments-sent-card');await settle(()=>newCard.click());assert.equal(h.controller.state.preview.officerState,'retained_local','actual generic capability describes original admission');assert.match(h.doc.body.all().find(n=>n.tagName==='DIALOG').textContent,/This file was supplied to the model as it is/);h.find('Close').click();await tick();await tick();await settle(()=>oldCard.click());assert.match(h.doc.body.all().find(n=>n.tagName==='DIALOG').textContent,/This file is kept in this Motet conversation\. Motet has not opened it/);h.find('Close').click();await tick();await tick();h.find('Files').click();await settle(()=>h.find('Open fictional.pdf').click());assert.equal(h.controller.state.preview.officerState,'retained_local');assert.equal(h.controller.state.files[0].officerDelivery.state,'confirmed');assert.match(h.doc.body.all().find(n=>n.tagName==='DIALOG').textContent,/This file was supplied to the model as it is/);h.find('Close').click();await tick();await tick();h.find('Close').click();await tick();await tick();const available=h.controller.state.answers.find(a=>a.state==='available');assert.ok(available);assert.equal(available.citations.length,1,'real fictional PDF answer must publish its one citation');const canonical=copy(available.citations[0]);assert.equal(canonical.fileId,original.id);assert.deepEqual(canonical.location,{page:2});const rendered=h.log.querySelectorAll('.workspace-attachments-citation');assert.equal(rendered.length,available.citations.length,'every canonical citation must have a current rendered control');const citation=rendered[0];assert.ok(citation,'canonical citation preview proof is mandatory');await settle(()=>citation.click());const typed=copy(h.controller.state.preview);assert.equal(typed.fileId,canonical.fileId);assert.equal(typed.officerState,'cited_page');assert.equal(typed.mediaType,'application/pdf');assert.deepEqual(h.controller.state.answers.find(a=>a.id===available.id).citations[0],canonical,'opening does not mutate citation/source binding');assert.ok(h.doc.body.all().find(n=>n.tagName==='DIALOG').textContent.includes(typed.payload.noticeParts.body),'typed canonical sentence is rendered verbatim');assert.deepEqual(h.controller.state.preview,typed);assert.equal(requests.filter(x=>x.method==='PUT').length,1);
  },{mutate});assert.equal(stats.fakeProviderCalls,1);}
 await privateHttpTest('actual blank keep then follow-up preserves contextual card and typed citation view facts',()=>realContextualPreview());
 async function realResumeProof(rejectPeerForAudit=false){const stats=await actualPresentation(async({h,settle,runtime})=>{
  const peerInvalid=[],peerResults=[];let peerCallbacks=0;const audit=s=>{try{if(rejectPeerForAudit||!h.api.validate(s))peerInvalid.push(copy(s));}catch(_){peerInvalid.push('validator threw');}};
  const peer=runtime.create({enabled:true,documentsEnabled:true,demo:false,auth:()=>runtime.key,crypto:runtime.crypto,AbortController,fetch:runtime.fetch,changed:s=>{peerCallbacks++;audit(s)}});
  try{peerResults.push(await peer.connect({scopeId:'room',modelId:'claude-haiku-5-5'}));peerResults.push(await peer.addFiles([new File(['%PDF-1.4\nFictional shared draft.\n%%EOF'],'shared.pdf',{type:'application/pdf'})]));const id=peer.snapshot().draft.id;await settle(()=>h.controller.lookAgain());assert.equal(h.controller.state.draft,null);assert.ok(h.controller.state.savedDrafts.some(d=>d.id===id));assert.ok(h.find('Resume draft'));h.input.value='New local text';await settle(()=>h.find('Resume draft').click());assert.equal(h.controller.state.draft.id,id);assert.equal(h.controller.state.draft.readOnly,false);assert.equal(h.find('Resume draft'),undefined);assert.ok(h.controller.state.savedDrafts.some(d=>d.id===id),'canonical metadata remains unchanged');assert.equal(h.input.value,'New local text');const stale=await peer.editText('Old writer must not replace current text');peerResults.push(stale);assert.ok(stale.error);assert.notEqual(h.controller.state.draft.text,'Old writer must not replace current text');assert.equal(h.controller.state.requests.length,0);assert.equal(h.controller.state.answers.length,0);}finally{peer.dispose();}peerResults.push(peer.snapshot());for(const result of peerResults)audit(result);assert.ok(peerCallbacks>2,'audit observes actual peer intermediate emissions');assert.deepEqual(peerInvalid,[],'peer callback and final snapshot validation failures must escape subscriber exception swallowing');
 });assert.equal(stats.fakeProviderCalls,0);}
 await privateHttpTest('actual two-client saved draft Resume hides only the newly owned notice',()=>realResumeProof());
 await privateHttpTest('peer audit rejection is asserted outside client callback swallowing',async()=>{await assert.rejects(()=>realResumeProof(true),/peer callback and final snapshot validation failures/);mutants++;});
 await privateHttpKills('actual canonical citation preview cannot pass without rendered citation controls',s=>s.replace('for(const c of a.citations){','for(const c of []){'),realContextualPreview);
 async function contextualErrorProof(mutate=x=>x){
  for(const [code,line] of [
    ['future_backend_code','Motet could not send that here just now.'],
    ['already_attempted','This message was already sent once and is not being sent again.'],
    ['text_limit','This question is too long to send with files. Shorten it.']
  ]){
    const h=await harness({mutate,captureReceipt:false}).mount();
    selectRetained(h);
    h.input.value='Current question';h.controller.send();
    const done=h.clients[0].snapshot();done.busy=false;done.uncertain=false;
    done.error={code,message:'PRIVATE_BACKEND_SENTINEL'};done.reason='PRIVATE_REASON_SENTINEL';
    await h.resolve('send',done);
    assert.ok(h.doc.body.textContent.includes(line),code);
    assert.doesNotMatch(h.doc.body.textContent,/PRIVATE_.*SENTINEL/);
    assert.equal(h.input.value,'Current question');
    assert.equal(h.calls.filter(x=>Array.isArray(x)&&x[0]==='send').length,1);
  }
 }
 await test('current-operation future refusals use contextual fallback without raw prose or policy change',()=>contextualErrorProof());
 await kills('global backend prose must not become visible fallback',s=>s.replace("text:'Motet could not send that here just now.'","text:snapshot.error.message"),contextualErrorProof);

 // DIFF-R1 F1/F2: presentation-only fixes, independent from earlier plan findings.
 async function preparationCountProof(mutate=x=>x){
  for(const state of ['pending','reserved','receiving','uploading']){const s=snapshot();s.draft=draft();s.draft.files[0].state=state;s.busy=true;const h=await harness({state:s,mutate}).mount();assert.equal(h.api.validate(s),true);const preparing=['pending','reserved'].includes(state);assert.equal(/still uploading/.test(h.doc.body.textContent),!preparing);assert.equal(/Preparing upload/.test(h.doc.body.textContent),preparing);assert.equal(h.send.disabled,true);assert.equal(mutations(h).length,0);}
  const s=snapshot();s.busy=true;s.uploads=[{id:'reading-one',name:'reading.pdf',mediaType:'application/pdf',bytes:40,state:'reading',fileId:null,error:null,progress:null},{id:'uploading-two',name:'uploading.pdf',mediaType:'application/pdf',bytes:40,state:'uploading',fileId:ids.file,error:null,progress:null}];const h=await harness({state:s,mutate}).mount();assert.match(h.doc.body.textContent,/Send is off while 1 file is still uploading/);assert.doesNotMatch(h.doc.body.textContent,/2 files are still uploading/);assert.match(h.doc.body.textContent,/Preparing upload/);
 }
 await test('DIFF-F1 pending reserved and mixed reading rows do not inflate actual uploading count',()=>preparationCountProof());
 await kills('DIFF-F1 broad busy upload counter is false progress',s=>s.replace("if(u.state==='uploading')uploading++;","if(['reading','uploading'].includes(u.state))uploading++;").replace("if(['uploading','receiving'].includes(f.state))uploading++;","if(['pending','reserved','uploading','receiving'].includes(f.state))uploading++;"),preparationCountProof);
 await kills('DIFF-F1 reserved preparation cannot be labelled Uploading',s=>s.replace("['pending','reserved'].includes(f.state)?'Preparing upload':",''),preparationCountProof);
 async function delayedFileReadProof(mutate=x=>x){let mixed=null;const stats=await actualPresentation(async({h,settle,requests})=>{
  const file=new File(['%PDF-1.4\nFictional delayed local read.\n%%EOF'],'delayed.pdf',{type:'application/pdf'}),original=file.arrayBuffer.bind(file),entered=defer(),release=defer();file.arrayBuffer=()=>{entered.resolve();return release.promise.then(original)};h.find('Attach files').click();const picker=h.doc.body.all().find(n=>n.type==='file');picker.files=[file,new File(['%PDF-1.4\nFictional second selection.\n%%EOF'],'second.pdf',{type:'application/pdf'})];const before=requests.length,pending=settle(()=>picker.event('change'));await entered.promise;await tick();const whileReading={text:h.doc.body.textContent,state:h.controller.state.uploads[0].state,requests:requests.length,disabled:h.send.disabled};release.resolve();await pending;assert.equal(whileReading.state,'reading');assert.match(whileReading.text,/Preparing upload/);assert.doesNotMatch(whileReading.text,/still uploading/);assert.match(whileReading.text,/Motet is still reading this conversation.s files/);assert.equal(whileReading.requests,before,'local read has not reserved or PUT anything');assert.equal(whileReading.disabled,true);assert.equal(h.controller.state.uploads[0].state,'ready');assert.equal(requests.filter(x=>x.method==='PUT').length,2);assert.ok(mixed,'actual sequential client has uploading first selection and reading sibling');assert.match(mixed,/Send is off while 1 file is still uploading/);assert.doesNotMatch(mixed,/2 files are still uploading/);assert.doesNotMatch(mixed,/Motet is still reading this conversation.s files/,'visible upload block owns this active-upload explanation');
 },{mutate,observe:(s,h)=>{if(s.uploads.some(u=>u.state==='reading')&&s.uploads.some(u=>u.state==='uploading'))mixed=h.doc.body.textContent;}});assert.equal(stats.fakeProviderCalls,0);}
 await privateHttpTest('DIFF-F1 actual delayed File.arrayBuffer is preparation rather than upload progress',()=>delayedFileReadProof());
 await privateHttpKills('DIFF-F1 actual local File read cannot count as uploading',s=>s.replace("if(u.state==='uploading')uploading++;","if(['reading','uploading'].includes(u.state))uploading++;"),delayedFileReadProof);
 await privateHttpKills('DIFF-F2 ordinary native Send clears completed preflight presentation',s=>s.replace("if(selectionRefusal){selectionRefusal=null;if(actionError?.name==='addFiles')actionError=null;paint();}",''),actualFirstRefusalProof);

 // CHANGE231: typed presentation corrections; no new operation or authority.
 async function filesDeliveryProof(mutate=x=>x){
  for(const [delivery,state,prior,expected]of [
   ['confirmed','retained_local','unknown','This file was supplied to the model as it is.'],
   ['unknown','retained_local','none','Motet could not confirm that the model received this file.'],
   ['retained_local','unknown',null,'Motet could not confirm that the model received this file.'],
   ['retained_local','retained_local','unknown','Motet could not confirm that the model received this file.'],
   ['retained_local','retained_local','none','This file is kept in this Motet conversation. Motet has not opened it.'],
   ['retained_local','supplied',null,'This file was supplied to the model as it is.'],
   ['retained_local','retained_local','confirmed','This file was supplied to the model as it is.']]){
   const s=admitted('failed');s.files[0].officerDelivery={state:delivery,requestId:ids.request};const h=await harness({state:s,mutate}).mount();assert.equal(h.api.validate(s),true);h.find('Files').click();const open=h.find('Open fictional.pdf');open.click();const p={...preview(),officerState:state,officerPriorDelivery:prior};p.payload.noticeParts.body='Original admission sentence remains typed.';const result={...h.clients[0].snapshot(),preview:p};assert.equal(h.api.validate(result),true);await h.resolve('preview',result);assert.ok(h.doc.body.all().find(n=>n.tagName==='DIALOG').textContent.includes(expected));assert.deepEqual(h.controller.state.preview,p,'Files presentation never rewrites canonical Preview');
   const gone=h.clients[0].snapshot();gone.files[0].previewHandle='replacement-handle';await h.emit(gone);assert.doesNotMatch(h.doc.body.textContent,new RegExp(expected.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')));assert.match(h.doc.body.textContent,/Motet could not open this file.s details/);const count=events(h).filter(x=>x[0]==='preview').length;open.onclick();assert.equal(events(h).filter(x=>x[0]==='preview').length,count,'retired Files callback does not reuse stale source');
  }
 }
 async function filesMetadataProof(mutate=x=>x){for(const key of ['name','mediaType','bytes']){const h=await harness({mutate}).mount();h.find('Files').click();h.find('Open fictional.pdf').click();const p={...preview(),officerState:'supplied'};p[key]=key==='name'?'same-id-other.pdf':key==='mediaType'?'image/png':41;const result={...h.clients[0].snapshot(),preview:p};assert.equal(h.api.validate(result),true,'closed shape alone is insufficient for source binding');await h.resolve('preview',result);assert.match(h.doc.body.textContent,/Motet could not open this file.s details/);assert.doesNotMatch(h.doc.body.textContent,/This file was supplied to the model as it is/);}}
 await test('231 Files returned preview must match exact current source metadata',()=>filesMetadataProof());
 await kills('231 Files source metadata comparison is causal',s=>s.replace('if(f.name!==p.name||f.mediaType!==p.mediaType||f.bytes!==p.bytes)return null;',''),filesMetadataProof);
 await test('231 Files uses exact current strongest delivery and never turns unknown into not-sent',()=>filesDeliveryProof());
 await kills('231 Files cannot reuse original-admission preview body',s=>s.replace("if(x.kind==='plain')return", "if(x.kind==='plain'||x.kind==='files')return"),filesDeliveryProof);
 await kills('231 explicit prior unknown must remain uncertain in Files',s=>s.replace("||p.officerPriorDelivery==='unknown'",''),filesDeliveryProof);
 async function chronologyProof(mutate=x=>x){
  const s=snapshot(),second={...request(),requestId:'b'.repeat(32),answerId:'a'.repeat(32),createdAt:102,question:'Earlier file question'};
  second.officerDelivery.requestId=second.requestId;
  s.requests.push(second);
  s.answers[0]={...s.answers[0],answeredAt:1,priorAnswerWindow:{policy:'recent_available_8',includedCount:8,omittedOlder:true}};
  s.answers.push({...answer(),id:second.answerId,requestId:second.requestId,text:'Earlier question answered much later',answeredAt:86504});
  const h=await harness({state:s,mutate}).mount();
  assert.equal(h.api.validate(s),true,'both request rows carry their own exact delivery identity');
  const ordinary={id:'ordinary-103',ts:103,el:h.native};
  const ordered=Array.from(h.api.merge([ordinary],h.controller.conversationRows()));
  assert.deepEqual(ordered.map(row=>row.ts),[102,102,103,103,103]);
  assert.equal(ordered[2],ordinary);
  assert.match(ordered[0].el.textContent,/Earlier file question/);
  assert.match(ordered[1].el.textContent,/Earlier question answered much later/);
  assert.match(ordered[3].el.textContent,/What does this fictional document say/);
  assert.match(ordered[4].el.title,/Answer recorded by Motet at /);
  assert.match(ordered[4].el.textContent,/with 8 earlier answers using these files/);
  const byline=ordered[4].el.querySelector('.workspace-attachments-answer-byline');
  assert.equal(byline.querySelector('button').textContent,'Ask a follow-up from your files');
  assert.match(byline.textContent,/ · Ask a follow-up from your files$/);
  const tied=copy(s);tied.requests[0].createdAt=102;await h.emit(tied);
  assert.deepEqual(Array.from(h.controller.conversationRows(),row=>row.orderGroup).sort(),[
   'room:'+ids.request,'room:'+ids.request,'room:'+second.requestId,'room:'+second.requestId
  ]);
  const orderedTies=Array.from(h.api.merge([],h.controller.conversationRows()));
  assert.deepEqual(orderedTies.map(row=>row.orderPart),[0,1,0,1],'ties never interleave two file exchanges');
  const revoked=copy(s);Object.assign(revoked.answers[0],{state:'source_unavailable',text:null,sourceValidation:'invalid',suppliedFileIds:[],citations:[],priorAnswerWindow:null});
  await h.emit(revoked);
  assert.doesNotMatch(h.log.textContent,/fictional answer without a citation|most recent earlier answers/);
  const legacy=copy(s);legacy.answers[0].answeredAt=null;
  await h.emit(legacy);
  assert.match(h.log.textContent,/Reply time not recorded/);
  assert.equal(h.controller.conversationRows().filter(row=>row.ts===103).length,2);
  assert.equal(h.controller.conversationRows().some(row=>row.ts===86504),false);
 }
 await test('mixed display keeps file exchanges together across skew, day boundaries and ties',()=>chronologyProof());
 await kills('ordering a file answer by its completion time separates it from its question',s=>s.replace("add('answer',a.id,shownAt,reply,answerProof,questionId)","add('answer',a.id,a.answeredAt,reply,answerProof,questionId)"),chronologyProof);
 await kills('omission disclosure comes from the stored answer metadata',s=>s.replace('a.priorAnswerWindow?.omittedOlder?', 'false?'),chronologyProof);
 async function dropCleanupProof(mutate=x=>x){
  const h=await harness({state:snapshot(false),mutate}).mount();h.env.surface='officer';h.controller.sync();
  const drag={dataTransfer:{types:['Files'],files:[]}};
  const caption=()=>h.doc.body.querySelector('.workspace-attachments-drop-caption');
  const over=(target=h.input)=>h.doc.event('dragover',{...drag,target});
  for(const [type,extra]of [['dragend',{}],['pointerup',{}],['pointercancel',{}],['pointermove',{buttons:0}]]){
   over(h.log);assert.ok(caption().nextSibling===h.compose.parentNode,'the drag caption is just above the composer');
   assert.ok(h.log.querySelector('.workspace-attachments-drop-target'));
   assert.equal(h.compose.querySelector('.workspace-attachments-drop-target'),null);
   const focus=h.doc.activeElement,e=h.doc.event(type,extra);
   assert.ok(caption()===null,type+' removes the drag visuals');assert.ok(h.doc.activeElement===focus,'the drag leaves focus unchanged');assert.equal(e.prevented,undefined);
  }
  over();h.doc.event('dragleave',{relatedTarget:h.log});assert.ok(caption(),'moving from the box to the thread keeps the highlight');
  h.controller.dragKey({key:'ArrowLeft'});assert.ok(caption());
  const file={name:'fictional.png',type:'image/png'},drop=target=>h.doc.event('drop',{target,dataTransfer:{types:['Files'],files:[file]}});
  const outside=drop(h.doc.body);assert.equal(outside.prevented,undefined);assert.equal(events(h).filter(x=>x[0]==='addFiles').length,0);
  over(h.log);assert.equal(drop(h.log).prevented,true);
  assert.deepEqual(events(h).filter(x=>x[0]==='addFiles').map(x=>Array.from(x[1])),[[file]]);
  assert.equal(caption(),null);h.controller.dispose();h.doc.event('dragend');
 }
 await test('drag target belongs to the thread, accepts its file drop and clears on cancellation',()=>dropCleanupProof());
 await kills('external drag end must clear owned caption',s=>s.replace("['dragend','pointerup'", "['pointerup'"),dropCleanupProof);
 async function dragEscapeProof(mutate=x=>x){
  const h=await harness({state:snapshot(false),mutate}).mount();h.env.surface='officer';h.controller.sync();
  h.input.value='Keep this fictional draft';h.input.focus();
  let panelOpen=true;const key=(repeat=false)=>{
   const event={key:'Escape',repeat,preventDefault(){this.prevented=true},stopImmediatePropagation(){this.stopped=true}};
   h.controller.dragKey(event);
   if(!event.stopped){panelOpen=false;h.env.surface='room';h.doc.activeElement=h.doc.body;}
   return event;
  };
  h.doc.event('dragover',{target:h.input,dataTransfer:{types:['Files'],files:[]}});
  h.doc.event('dragleave',{relatedTarget:null}); // Native cancellation may deliver this first.
  h.doc.event('pointermove',{buttons:0});
  const e=key();assert.equal(e.prevented,true);assert.equal(panelOpen,true);assert.equal(h.env.surface,'officer');
  assert.equal(h.input.value,'Keep this fictional draft');assert.equal(h.doc.activeElement,h.input);
  assert.equal(key(true).stopped,true);
  // Starting another drag must work even if Chrome did not deliver Escape keyup.
  h.doc.event('dragover',{target:h.input,dataTransfer:{types:['Files'],files:[]}});
  assert.ok(h.doc.body.querySelector('.workspace-attachments-drop-caption'));
  h.doc.event('dragleave',{relatedTarget:null});
  h.advance(200); // A drag released outside the browser must not consume a later key.
  assert.equal(key().stopped,undefined);assert.equal(panelOpen,false);assert.equal(h.env.surface,'room');
  h.env.surface='officer';assert.equal(key(true).stopped,undefined);
 }
 await test('drag Escape preserves page, panel, draft and focus; the next Escape works',()=>dragEscapeProof());
 await kills('drag Escape must prevent later page shortcuts',s=>s.replace('dragEscapeHeld=true;\n    endFileDrag();\n    e.preventDefault();\n    e.stopImmediatePropagation();','dragEscapeHeld=true;endFileDrag();'),dragEscapeProof);
 await test('231 complete empty Files uses kept-conversation wording and file recovery remains inline focusable',async()=>{const s=snapshot();s.files=[];s.answers=[];s.management.files=[];const h=await harness({state:s}).mount();h.find('Files').click();assert.match(h.doc.body.textContent,/No files are kept in this conversation yet\./);h.find('Close').click();await h.emit(snapshot());assert.equal(h.controller.chooseFiles(true),true);const held=h.clients[0].snapshot();held.uncertain=true;await h.emit(held);assert.equal(h.controller.routing,'documents');const note=h.doc.body.querySelector('.workspace-live-document-read-recovery');assert.ok(note);assert.equal(note.children[1].textContent,' ');assert.equal(note.children[2].tagName,'BUTTON');assert.equal(note.children[2].getAttribute('aria-label'),'Look again');note.children[2].focus();assert.equal(h.doc.activeElement,note.children[2]);});
 async function heldPutProof(mutate=x=>x){const entered=defer(),release=defer();let inspected;const stats=await actualPresentation(async({h,settle,requests})=>{h.find('Attach files').click();const picker=h.doc.body.all().find(n=>n.type==='file');picker.files=[new File(['%PDF-1.4\nFictional held upload.\n%%EOF'],'held.pdf',{type:'application/pdf'})];const pending=settle(()=>picker.event('change'));await entered.promise;await tick();inspected={text:h.doc.body.textContent,note:h.doc.body.querySelector('.workspace-attachments-recipient-note')?.textContent||'',upload:h.controller.state.uploads[0].state,disabled:h.send.disabled};release.resolve();await pending;assert.equal(inspected.upload,'uploading');assert.match(inspected.text,/Send is off while 1 file is still uploading/);assert.match(inspected.note,/^Answered only from the files in this question, by Haiku 5\.5 on the API\./,'the route explanation stays while the tray owns upload progress');assert.doesNotMatch(inspected.note,/still reading|uploading/);assert.equal(inspected.disabled,true);assert.equal(requests.filter(x=>x.method==='PUT').length,1);assert.equal(h.controller.state.uploads[0].state,'ready');},{mutate,intercept:(entry,forward)=>{if(entry.method==='PUT'){entered.resolve();return release.promise.then(forward)}return forward()}});assert.equal(stats.fakeProviderCalls,0);}
 await privateHttpTest('231 actual held PUT shows upload tray without duplicate reading sentence',()=>heldPutProof());
 await privateHttpKills('231 active visible upload must not duplicate generic reading hold',s=>s.replace("['addFiles','addRefused'].includes(operation?.name)&&uploadingCount()", "false&&uploadingCount()"),delayedFileReadProof);
 console.log('Motet document page consumer: '+groups+' groups; '+mutants+' causal mutants. No browser or production HTTP qualification.');
})().catch(error=>{console.error(error.stack);process.exitCode=1});
