'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {create} = require('../src/web/motet-fix-client.js');
const copy = value => JSON.parse(JSON.stringify(value));
const S = 'a'.repeat(40), NEXT = 'b'.repeat(40), ID = '1234abcd', OTHER = '5678abcd';
const FOLDER = 'c'.repeat(64), REVISION = 'd'.repeat(64), SECOND = 'e'.repeat(64);
const deferred = () => { let resolve, reject; const promise = new Promise((yes,no) => {resolve=yes;reject=no;}); return {promise,resolve,reject}; };
const flush = async () => { for(let n=0;n<12;n++) await Promise.resolve(); };
function row(state='open', id=ID, commit=S) {
  return {id,kind:'F1',what:'A fictional fault.',evidence:{exception:'KeyError'},count:1,
    first_seen:10,last_seen:10,other_faults_since:0,state,fix:state==='open'?{}:{S:commit,round:1},
    actions:state==='open'?['fix','dismiss']:state==='ready'?['merge','dismiss']
      :['merging','dismissed'].includes(state)?[]:['dismiss']};
}
const selection = id => id===null?null:{folderId:id,folderRevision:REVISION,label:'Example'};
function fixture(initial=[row()]) {
  let key='fictional-owner', desk='room', serial=0, rows=copy(initial), selected=selection(FOLDER);
  const calls=[], changes=[];
  const folders=[{id:FOLDER,revision:REVISION,label:'Example',displayPath:'fictional/example'},
    {id:SECOND,revision:REVISION,label:'Second',displayPath:'fictional/second'}];
  const packet = () => ({schemaVersion:1,reports:copy(rows),code_folder:{selection:copy(selected),folders:copy(folders),error:null}});
  let transport=async(path,body)=>{
    if(path==='/officer/fixes')return packet();
    if(path==='/officer/fixes/folder') {selected=selection(body.folderId);return packet();}
    if(body.action==='dismiss'){rows=rows.filter(r=>r.id!==body.id);return {schemaVersion:1,dismissed:true};}
    const current=rows.find(r=>r.id===body.id);current.state=body.action==='fix'?'starting':'merging';current.actions=current.state==='merging'?[]:['dismiss'];
    return {schemaVersion:1,report:copy(current)};
  };
  const client=create({owner:()=>key,context:()=>desk,newOpId:()=>`00000000-0000-4000-8000-${String(++serial).padStart(12,'0')}`,
    request:(path,body)=>{calls.push({path,body:copy(body===undefined?null:body)});return transport(path,body);},onChange:s=>changes.push(s)});
  client.accept(packet());
  return {client,calls,changes,packet,get key(){return key;},set key(value){key=value;},set desk(value){desk=value;},
    rows(value){rows=copy(value);},select(value){selected=selection(value);},respond(fn){transport=fn;}};
}
const posts = f => f.calls.filter(c=>c.path!=='/officer/fixes');

test('no checked owner means no read, mutation or accepted records',async()=>{
 const f=fixture();f.key='';f.client.sync();f.client.accept(f.packet());
 await f.client.refresh();await f.client.fix(ID);await f.client.merge(ID,S);await f.client.dismiss(ID);await f.client.chooseFolder(null);
 assert.deepEqual(f.calls,[]);assert.deepEqual(f.client.snapshot().reports,[]);assert.equal(f.client.snapshot().code_folder,null);
});
test('scope and desk changes preserve owner-global reports',()=>{
 const f=fixture();f.desk='a-fictional-desk';f.client.sync();assert.equal(f.client.snapshot().reports[0].id,ID);
 f.desk='room';f.client.sync();assert.equal(f.client.snapshot().reports[0].id,ID);assert.equal(f.calls.length,0);
});
test('owner reset fences an earlier refresh even when its key later returns',async()=>{
 const f=fixture(),wait=deferred();f.respond(()=>wait.promise);const work=f.client.refresh();
 f.key='';f.client.sync();f.key='fictional-owner';f.client.sync();wait.resolve(f.packet());await work;
 assert.equal(f.client.snapshot().reports.length,0);assert.equal(f.client.snapshot().code_folder,null);
});
test('all server states remain data and cause no write',()=>{
 const states=['open','starting','fixing','reviewing','ready','merging','merge_unknown','message_unknown','merged','stopped'];
 const f=fixture(states.map((state,n)=>row(state,String(n+1).padStart(8,'0'))));
 assert.deepEqual(f.client.snapshot().reports.map(r=>r.state),states);assert.equal(f.calls.length,0);
});
test('invalid report identity, state or duplicate packet never erases confirmed data',()=>{
 const f=fixture();for(const reports of [[{...row(),id:'bad'}],[{...row(),state:'unknown'}],[row(),row()]]){
  f.client.accept({...f.packet(),reports});assert.equal(f.client.snapshot().reports.length,1);assert.equal(f.client.snapshot().reports[0].id,ID);
 }
});
test('snapshots cannot alter the current commit or action authority',async()=>{
 const f=fixture([row('ready')]),snapshot=f.client.snapshot();snapshot.reports[0].fix.S=NEXT;snapshot.reports[0].actions=[];
 await f.client.merge(ID,NEXT);assert.equal(posts(f).length,0);await f.client.merge(ID,S);assert.equal(posts(f)[0].body.commit,S);
});
test('report content remains literal data for the view',()=>{
 const value='<img src=x onerror="throw 1">';const f=fixture([{...row(),what:value,evidence:{steps:value}}]);
 assert.equal(f.client.snapshot().reports[0].what,value);assert.equal(f.calls.length,0);
});
test('newer refresh wins and old responses cannot overwrite it',async()=>{
 const f=fixture(),a=deferred(),b=deferred();let n=0;f.respond(()=>++n===1?a.promise:b.promise);
 const first=f.client.refresh(),second=f.client.refresh();b.resolve({...f.packet(),reports:[row('fixing')]});await second;
 a.resolve(f.packet());await first;assert.equal(f.client.snapshot().reports[0].state,'fixing');
});
test('background errors preserve confirmed records without any transport wording',async()=>{
 const f=fixture([row('fixing')]);for(const message of ['Failed to fetch','Load failed','timed out']){
  f.respond(async()=>{throw Error(message);});await f.client.refresh();assert.equal(f.client.snapshot().reports[0].state,'fixing');
  assert(!JSON.stringify(f.client.snapshot()).includes(message));
 }
});
test('Fix it sends one bound UUID operation and accepts only the server state',async()=>{
 const f=fixture();await f.client.fix(ID);assert.deepEqual(posts(f)[0],{path:'/officer/fixes/action',body:{action:'fix',id:ID,op_id:'00000000-0000-4000-8000-000000000001'}});
 assert.equal(f.client.snapshot().reports[0].state,'starting');assert.deepEqual(f.client.snapshot().pending,[]);
});
test('a pre-click refresh cannot restore the open report after Fix it',async()=>{
 const f=fixture(),wait=deferred();f.respond((path)=>path==='/officer/fixes'?wait.promise:Promise.resolve({schemaVersion:1,report:row('starting')}));
 const refresh=f.client.refresh();await f.client.fix(ID);wait.resolve(f.packet());await refresh;
 assert.equal(f.client.snapshot().reports[0].state,'starting');
});
test('only a current ready row with server Merge action may send its exact S',async()=>{
 for(const state of ['open','starting','fixing','reviewing','merging','merge_unknown','message_unknown','stopped','merged']){
  const f=fixture([{...row(state),actions:['merge','dismiss']}]);await f.client.merge(ID,S);assert.equal(posts(f).length,0,state);
 }
 const f=fixture([row('ready')]);await f.client.merge(ID,S);assert.equal(posts(f)[0].body.commit,S);assert.equal(f.client.snapshot().reports[0].state,'merging');
});
test('a stale commit closure refreshes but never posts Merge for another S',async()=>{
 const f=fixture([row('ready',ID,NEXT)]);await f.client.merge(ID,S);await flush();
 assert.equal(posts(f).length,0);assert.equal(f.calls[0].path,'/officer/fixes');assert.equal(f.client.snapshot().reports[0].fix.S,NEXT);
});
test('duplicate clicks share one in-flight request',async()=>{
 const f=fixture(),wait=deferred();f.respond(()=>wait.promise);
 const a=f.client.fix(ID),b=f.client.fix(ID);assert.equal(a,b);await flush();assert.equal(posts(f).length,1);assert.deepEqual(f.client.snapshot().pending,[ID]);
 wait.resolve({schemaVersion:1,report:row('starting')});await a;assert.equal(f.client.snapshot().reports[0].busy,false);
});
test('a poll confirming Starting enables Dismiss while the Fix response is lost',async()=>{
 const f=fixture(),wait=deferred();f.respond((path,body)=>{
  if(path==='/officer/fixes')return Promise.resolve(f.packet());
  if(body.action==='fix')return wait.promise;
  f.rows([]);return Promise.resolve({schemaVersion:1,dismissed:true});
 });
 const starting=f.client.fix(ID);await flush();f.rows([row('starting')]);await f.client.refresh();
 assert.deepEqual(f.client.snapshot().pending,[]);await f.client.dismiss(ID);assert.equal(f.client.snapshot().reports.length,0);
 wait.resolve({schemaVersion:1,report:row('starting')});await starting;await flush();
 assert.equal(f.client.snapshot().reports.length,0);assert.deepEqual(posts(f).map(c=>c.body.action),['fix','dismiss']);
});
test('a later confirmed state cannot regress to an earlier action response',async()=>{
 const f=fixture(),wait=deferred();f.respond(path=>path==='/officer/fixes'?Promise.resolve(f.packet()):wait.promise);
 const work=f.client.fix(ID);await flush();f.rows([row('fixing')]);await f.client.refresh();
 wait.resolve({schemaVersion:1,report:row('starting')});await work;await flush();assert.equal(f.client.snapshot().reports[0].state,'fixing');
});
test('network uncertainty allows only an explicit retry with the retained operation',async()=>{
 const f=fixture();let fail=true;f.respond(async()=>{if(fail)throw Error('Load failed');return {schemaVersion:1,report:row('starting')};});
 await f.client.fix(ID);assert.equal(posts(f).length,1);assert.equal(f.client.snapshot().reports[0].notice,'');assert.equal(f.client.snapshot().reports[0].busy,false);
 assert.deepEqual(f.client.snapshot().uncertain,[ID]);fail=false;await f.client.fix(ID);
 assert.equal(posts(f).length,2);assert.equal(posts(f)[0].body.op_id,posts(f)[1].body.op_id);assert.deepEqual(f.client.snapshot().uncertain,[]);
});
test('only a structured server refusal appears, only on its report, until the next action',async()=>{
 const f=fixture([row(),row('open',OTHER)]);let fail=true;
 f.respond(async(path)=>{if(path==='/officer/fixes')return f.packet();if(fail)throw Object.assign(Error('Four chats run by Motet are busy.'),{status:409,code:'capacity'});return {schemaVersion:1,report:row('starting')};});
 await f.client.fix(ID);assert.equal(f.client.snapshot().reports[0].notice,'Four chats run by Motet are busy.');assert.equal(f.client.snapshot().reports[1].notice,'');
 await f.client.refresh();assert.equal(f.client.snapshot().reports[0].notice,'Four chats run by Motet are busy.');fail=false;await f.client.fix(ID);
 assert.equal(f.client.snapshot().reports.find(r=>r.id===ID).notice,'');assert.notEqual(posts(f)[0].body.op_id,posts(f)[1].body.op_id);
});
test('HTTP status alone cannot turn raw transport text into a refusal',async()=>{
 const f=fixture();f.respond(async()=>{throw Object.assign(Error('Load failed'),{status:503});});await f.client.fix(ID);
 assert.equal(f.client.snapshot().reports[0].notice,'');assert.deepEqual(f.client.snapshot().uncertain,[ID]);
});
test('a 503 structured refusal retains the exact operation for explicit retry',async()=>{
 const f=fixture();let n=0;f.respond(async()=>{if(++n===1)throw Object.assign(Error('Self fixes are unavailable.'),{status:503,code:'unavailable'});return {schemaVersion:1,report:row('starting')};});
 await f.client.fix(ID);assert.equal(f.client.snapshot().reports[0].notice,'Self fixes are unavailable.');await f.client.fix(ID);
 assert.equal(posts(f)[0].body.op_id,posts(f)[1].body.op_id);
});
test('malformed or foreign acknowledgements retain uncertainty without adding a report',async()=>{
 for(const ack of [{},{schemaVersion:2,report:row('starting')},{schemaVersion:1,report:row('starting',OTHER)}]){
  const f=fixture();let n=0;f.respond(async(path)=>path==='/officer/fixes'?f.packet():++n===1?ack:{schemaVersion:1,report:row('starting')});
  await f.client.fix(ID);await flush();assert.equal(f.client.snapshot().reports.length,1);assert.equal(f.client.snapshot().reports[0].id,ID);
  await f.client.fix(ID);assert.equal(posts(f)[0].body.op_id,posts(f)[1].body.op_id);
 }
});
test('owner retirement prevents a late action result or refusal entering a new owner view',async()=>{
 for(const failure of [false,true]){
  const f=fixture(),wait=deferred();f.respond(()=>wait.promise);const work=f.client.fix(ID);await flush();
  f.key='fictional-other-owner';f.client.sync();f.client.accept({...f.packet(),reports:[row('open',OTHER)]});
  if(failure)wait.reject(Object.assign(Error('Another fix is running.'),{status:409,code:'report_changed'}));else wait.resolve({schemaVersion:1,report:row('starting')});
  await work;assert.deepEqual(f.client.snapshot().reports.map(r=>r.id),[OTHER]);assert.equal(f.client.snapshot().reports[0].notice,'');
 }
});
test('a new commit requires a new explicit Merge, even after the old response arrives',async()=>{
 const f=fixture([row('ready')]),wait=deferred();let n=0;
 f.respond(async(path)=>path==='/officer/fixes'?f.packet():++n===1?wait.promise:{schemaVersion:1,report:row('merging',ID,NEXT)});
 const old=f.client.merge(ID,S);await flush();f.rows([row('ready',ID,NEXT)]);await f.client.refresh();
 assert.equal(posts(f).length,1);await f.client.merge(ID,NEXT);assert.equal(posts(f).length,2);
 wait.resolve({schemaVersion:1,report:row('merging')});await old;assert.equal(f.client.snapshot().reports[0].fix.S,NEXT);
 assert.deepEqual(posts(f).map(c=>c.body.commit),[S,NEXT]);
});
test('Dismiss is unavailable while merging and a stale read cannot restore a dismissed report',async()=>{
 const blocked=fixture([row('merging')]);await blocked.client.dismiss(ID);assert.equal(posts(blocked).length,0);
 const f=fixture(),wait=deferred();f.respond(path=>path==='/officer/fixes'?wait.promise:Promise.resolve({schemaVersion:1,dismissed:true}));
 const old=f.client.refresh();await f.client.dismiss(ID);wait.resolve(f.packet());await old;assert.equal(f.client.snapshot().reports.length,0);
});
test('settings chooses only verified identities or None, never a caller path',async()=>{
 const f=fixture();await f.client.chooseFolder('fictional/path',REVISION);await f.client.chooseFolder(FOLDER,'bad');assert.equal(posts(f).length,0);
 await f.client.chooseFolder(FOLDER,REVISION);assert.deepEqual(posts(f)[0].body,{folderId:FOLDER,folderRevision:REVISION});
 await f.client.chooseFolder(null);assert.deepEqual(posts(f)[1].body,{folderId:null});
});
test('settings is unavailable until its server row exists',async()=>{
 const f=fixture();f.client.reset();await f.client.chooseFolder(null);assert.equal(posts(f).length,0);assert.equal(f.client.snapshot().code_folder,null);
});
test('settings serializes clicks and ignores a response belonging to the previous owner',async()=>{
 const f=fixture(),wait=deferred();f.respond(()=>wait.promise);const a=f.client.chooseFolder(SECOND,REVISION),b=f.client.chooseFolder(null);assert.equal(a,b);await flush();assert.equal(posts(f).length,1);assert.equal(f.client.snapshot().folderBusy,true);
 f.key='fictional-new-owner';f.client.sync();wait.resolve(f.packet());await a;assert.equal(f.client.snapshot().code_folder,null);assert.equal(f.client.snapshot().folderBusy,false);
});
test('settings action errors show only server copy and background failure cannot replace it',async()=>{
 const f=fixture();f.respond(async()=>{throw Object.assign(Error("Couldn't reach its origin."),{status:503,code:'origin_unreachable'});});
 await f.client.chooseFolder(SECOND,REVISION);assert.equal(f.client.snapshot().code_folder.error.message,"Couldn't reach its origin.");
 f.respond(async()=>{throw Error('Failed to fetch');});await f.client.refresh();assert.equal(f.client.snapshot().code_folder.error.message,"Couldn't reach its origin.");
});
test('a settings response cannot overwrite a newer server observation',async()=>{
 const f=fixture(),wait=deferred();f.respond(path=>path==='/officer/fixes'?Promise.resolve(f.packet()):wait.promise);
 const old=f.client.chooseFolder(SECOND,REVISION);await flush();f.select(FOLDER);await f.client.refresh();
 wait.resolve({...f.packet(),code_folder:{...f.packet().code_folder,selection:selection(SECOND)}});await old;await flush();
 assert.equal(f.client.snapshot().code_folder.selection.folderId,FOLDER);
});
test('a late settings refusal cannot overwrite a newer confirmed folder status',async()=>{
 const f=fixture(),wait=deferred();f.respond(path=>path==='/officer/fixes'?Promise.resolve(f.packet()):wait.promise);
 const old=f.client.chooseFolder(SECOND,REVISION);await flush();f.select(FOLDER);await f.client.refresh();
 wait.reject(Object.assign(Error("Couldn't reach its origin."),{status:503,code:'origin_unreachable'}));
 await old;await flush();const state=f.client.snapshot();
 assert.equal(state.code_folder.selection.folderId,FOLDER);assert.equal(state.code_folder.error,null);assert.equal(state.folderBusy,false);
});

test('a reentrant observation retiring the action before dispatch still releases pending',async()=>{
 const calls=[],changes=[];let armed=false,client;
 client=create({owner:()=> 'fictional-owner',newOpId:()=> '00000000-0000-4000-8000-000000000001',
  request:(...args)=>{calls.push(args);return Promise.resolve({});},onChange:state=>{
   changes.push(state);
   if(armed&&state.pending.includes(ID)){
    armed=false;client.accept({schemaVersion:1,reports:[{...row(),actions:['dismiss']}],code_folder:null});
   }
  }});
 client.accept({schemaVersion:1,reports:[row()],code_folder:null});armed=true;await client.fix(ID);
 assert.deepEqual(calls,[]);assert.deepEqual(client.snapshot().pending,[]);assert.equal(client.snapshot().reports[0].busy,false);
 assert.deepEqual(changes.at(-1).pending,[]);assert.deepEqual(client.snapshot().reports[0].actions,['dismiss']);
});

test('owner retirement before the request microtask prevents dispatch altogether',async()=>{
 const f=fixture();const action=f.client.fix(ID);f.key='';await action;
 assert.deepEqual(f.calls,[]);assert.deepEqual(f.client.snapshot().reports,[]);assert.deepEqual(f.client.snapshot().pending,[]);
});
test('an invalid generated operation ID never reaches the writer route',async()=>{
 for(const operation of ['fictional-operation','AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA','00000000-0000-4000-8000-000000000001\n']){
  const calls=[];const client=create({owner:()=> 'fictional-owner',newOpId:()=>operation,request:(...args)=>calls.push(args)});
  client.accept({schemaVersion:1,reports:[row()],code_folder:null});await client.fix(ID);assert.deepEqual(calls,[],operation);
 }
});
