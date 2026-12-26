import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import {once} from 'node:events';
import {Readable} from 'node:stream';
import {randomUUID,createHash,createHmac} from 'node:crypto';
import {spawn} from 'node:child_process';
import {Client} from '@modelcontextprotocol/sdk/client/index.js';
import {StdioClientTransport} from '@modelcontextprotocol/sdk/client/stdio.js';
import {readCredential,validArgs,safeResult,validRequestId,instructions,nativeInstructions,platformRefusal,parseArgs,WINDOWS_PYTHON_REQUIRED} from './peer.mjs';
import {execFileSync} from 'node:child_process';
const here=path.dirname(new URL(import.meta.url).pathname),script=process.env.WATCH_PEER_TEST_SCRIPT||path.join(here,'peer.mjs');
const oldEntry=path.resolve(here,'../../integrations/claude/peer.mjs');
const {PeerClient}=await import(script===oldEntry?new URL('./peer.mjs',import.meta.url).href:new URL(script,'file://').href);
const hash=v=>createHash('sha256').update(v).digest('hex');
const hmac=(secret,lines)=>createHmac('sha256',Buffer.from(secret,'hex')).update(lines.join('\n')).digest('hex');
const startedAt='2024-02-29T23:59:59.123456+00:00',acceptedAt='2024-03-01T00:00:00+00:00';
function observedProgress(provider='codex'){
 return {version:1,provider,phase:'started',claim_issued_at:null,accepted_at:acceptedAt,started_at:startedAt,
   last_checked_at:provider==='codex'?acceptedAt:null,ended_at:null,summary:'Start observed. No end observed. Café 😀',held_reason:null};
}
const discoveryDiagnostic='Motet inbox discovery timed out. Only the four native peer tools are available for this connection.\n';
async function readRequestText(req){
 const chunks=[];for await(const chunk of req)chunks.push(Buffer.from(chunk));
 return Buffer.concat(chunks).toString('utf8');
}
test('fixture preserves UTF-8 across every request chunk boundary',async()=>{
 const text=JSON.stringify({message:'Fictional ASCII, café, Ω, 中文 and 😀.'}),bytes=Buffer.from(text),secret='a'.repeat(64);
 const signature=body=>hmac(secret,['fixture-request',hash(body)]);
 for(let cut=1;cut<bytes.length;cut++){
  const body=await readRequestText(Readable.from([bytes.subarray(0,cut),bytes.subarray(cut)]));
  assert.equal(body,text,'UTF-8 boundary '+cut);
  assert.equal(hash(body),hash(text),'body digest at '+cut);
  assert.equal(signature(body),signature(text),'request signature at '+cut);
 }
});
async function fixture(){
 const root=await fs.mkdtemp(path.join(await fs.realpath(os.tmpdir()),'watch-peer-'));await fs.chmod(root,0o700);
 const config=path.join(root,'peer-credentials');await fs.mkdir(config,{mode:0o700});
 const credential={version:2,credential_id:randomUUID(),secret:'a'.repeat(64),port:1};
 const file=path.join(config,credential.credential_id+'.json');
 const native=randomUUID(),agent='x:'+native,target={agent_id:agent,name:'Worker',provider:'codex',project_id:'c'.repeat(64),project_label:'Example / Project',identity_revision:'d'.repeat(64)};
 const busyRequestId=randomUUID();
 const busyReason=`Busy with request (${busyRequestId}). Start observed 5 hours ago, no end observed. The new request was not accepted.`;
 let mode='normal';const seen=[],run=randomUUID(),sockets=new Set();
 const server=http.createServer(async(req,res)=>{
  const raw=await readRequestText(req);seen.push({path:req.url,raw,headers:req.headers,socket:req.socket});
  if(mode==='hang')return;
  if(req.url==='/bridge/v2/challenge'){
   assert.equal(req.headers['x-watch-adapter'],undefined);
   const p=JSON.parse(raw);assert.deepEqual(Object.keys(p),['credential_id','nonce']);assert.equal(p.credential_id,credential.credential_id);assert.match(p.nonce,/^[a-f0-9]{64}$/);
   const body=JSON.stringify({run_id:run,proof:mode==='squatter'?'b'.repeat(64):hmac(credential.secret,['watch-bridge-server-v2',String(credential.port),credential.credential_id,p.nonce,run])});
   res.writeHead(200,{'Content-Length':Buffer.byteLength(body),...(mode==='close'?{Connection:'close'}:{})});res.end(body);return;
  }
  assert.equal(req.url,'/bridge/v2/rpc');const p=JSON.parse(raw),n=req.headers['x-watch-nonce'];
  assert.equal(req.headers['x-watch-adapter'],'1'); // The older fixture server ignores this unsigned hint.
  assert.equal(req.headers['x-watch-bridge'],credential.credential_id);assert.equal(req.headers['x-watch-run'],run);assert.equal(req.headers['x-watch-signature'],hmac(credential.secret,['watch-bridge-request-v2',String(credential.port),'POST','/bridge/v2/rpc',req.headers['x-watch-time'],n,run,hash(raw)]));
  if(mode==='hang-rpc')return;
  if(mode==='loss'){
   // A response cut short by a graceful close rejects from the socket's close
   // event. The client's close listener runs before the rejection continuation,
   // pinning closed=true without the discovery deadline firing.
   res.writeHead(200,{'Content-Length':128,Connection:'close'});
   res.end('{"result":');return;
  }
  const record={origin:'peer',request_id:mode==='mismatched'?randomUUID():p.params.request_id,agent_id:p.params.agent_id||agent,state:'queued',reply:'<untrusted>',error:'',created_at:Date.now()/1000,target:{...target,agent_id:p.params.agent_id||agent},duplicate:false,text_preview:'Please inspect',secret:'SHOULD NOT DISPLAY'};
  if(mode==='progress')record.progress={...observedProgress(),private_attempt:'SHOULD NOT DISPLAY',native:{secret:'SHOULD NOT DISPLAY'}};
  const result=p.method==='list_inboxes'?{inboxes:[]}:p.method==='list_agents'?{agents:[{...target,native_id:native,capability:'unavailable',reason:'No transport',last_seen:Date.now()/1000,supported_transport:'codex_queue',secret:'SHOULD NOT DISPLAY'}],next_cursor:null,directory:{complete:false,reasons:['Scan bounded'],refreshed_at:Date.now()/1000}}:p.method==='list_requests'?{requests:[{...record,request_id:randomUUID()}],next_cursor:null}:record;
  if(mode==='claude_mod'&&p.method==='list_agents')Object.assign(result.agents[0],{agent_id:'c:'+native,provider:'claude',capability:'reachable',reason:'',supported_transport:'claude_mod'});
  const unsupportedDiscovery=mode==='legacy-discovery'&&p.method==='list_inboxes';
  const status=mode==='reject401'?401:mode==='reject403'?403:unsupportedDiscovery||mode==='message-too-long'||mode==='reject400'?400:mode==='reject409'||mode==='reject-long'||mode==='reject-control'?409:['reject429','not-accepted','busy-progress'].includes(mode)?429:mode==='error500'?500:mode==='error503'?503:200;
  const reason=mode==='reject401'?'Sign-in could not be checked.':mode==='reject403'?'Agent receiving is off.':mode==='reject400'?'The selected chat identity changed.':unsupportedDiscovery?'Unsupported fixture method.':mode==='message-too-long'?'Message too long for this Claude plugin: 4500 envelope characters; maximum is 4000. Reload the updated Motet plugin or reduce the message. Nothing was sent.':mode==='not-accepted'?'Four peer deliveries are active. The new request was not accepted.':mode==='busy-progress'?busyReason:mode==='reject-long'?'x'.repeat(513):mode==='reject-control'?'Invalid\nreason':status===409?'Answer your incoming peer request first.':status===429?'Peer delivery capacity is full.':'Peer service failed.';
  const body=mode==='huge'?'x'.repeat(65537):JSON.stringify(status===200?{result}:{error:reason}),signature=hmac(credential.secret,['watch-bridge-response-v2',String(credential.port),run,n,String(status),hash(body)]);
  res.writeHead(status,{'Content-Length':Buffer.byteLength(body),'X-Watch-Signature':mode==='altered'?'b'.repeat(64):signature});res.end(body);
 });
 server.on('connection',s=>{sockets.add(s);s.on('close',()=>sockets.delete(s))});await new Promise(r=>server.listen(0,'127.0.0.1',r));credential.port=server.address().port;await fs.writeFile(file,JSON.stringify(credential),{mode:0o600});
 return {root,file,credential,seen,target,busyRequestId,busyReason,setMode(v){mode=v},async close(){for(const s of sockets)s.destroy();await new Promise(r=>server.close(r));await fs.rm(root,{recursive:true,force:true})}};
}
test('real signed HTTP authenticates before body on the same socket, filters output and never retries',async()=>{
 const f=await fixture();try{
  const c=new PeerClient(f.credential),params={agent_id:'x:'+randomUUID(),identity_revision:'d'.repeat(64),text:'Sensitive message',request_id:randomUUID()};
  const result=await c.call('send_message',params);assert.equal(result.origin,'peer');assert.equal(result.reply,'<untrusted>');assert.equal(result.secret,undefined);assert.equal(f.seen.length,2);assert.equal(f.seen[0].socket,f.seen[1].socket,'proof and sensitive request share TCP socket');assert.equal(f.seen[0].raw.includes(params.text),false);assert.equal(f.seen[0].raw.includes(f.credential.secret),false);assert.equal(JSON.stringify(f.seen.map(r=>r.headers)).includes(f.credential.secret),false);
  assert.equal((await c.call('send_message',{...params,text:'\u0001'.repeat(16000)})).state,'queued','valid maximum escaped message fits RPC bound');
  for(const mode of ['squatter','close','altered','huge','loss','mismatched']){
   f.setMode(mode);const before=f.seen.length;await assert.rejects(c.call('send_message',params),/No request was retried/);const calls=f.seen.slice(before);assert.equal(calls.filter(r=>r.path==='/bridge/v2/rpc').length,mode==='squatter'||mode==='close'?0:1,mode+' dispatch count');
  }
 }finally{await f.close()}
});
test('service credential is independent of cwd; private parent/file, links, legacy and field checks fail closed',async()=>{
 const f=await fixture();try{
  assert.deepEqual(await readCredential(f.file),f.credential);
  await assert.rejects(readCredential(path.dirname(f.file)+'/../'+path.basename(path.dirname(f.file))+'/'+path.basename(f.file)));
  await fs.chmod(f.file,0o644);await assert.rejects(readCredential(f.file));await fs.chmod(f.file,0o600);
  await fs.chmod(path.dirname(f.file),0o755);await assert.rejects(readCredential(f.file));await fs.chmod(path.dirname(f.file),0o700);
  await fs.chmod(f.root,0o755);await assert.rejects(readCredential(f.file));await fs.chmod(f.root,0o700);
  const link=path.join(path.dirname(f.file),'link');await fs.symlink(f.file,link);await assert.rejects(readCredential(link));await fs.unlink(link);await fs.link(f.file,link);await assert.rejects(readCredential(f.file));await fs.unlink(link);
  for(const d of [{...f.credential,port:true},{...f.credential,credential_id:[f.credential.credential_id]},{...f.credential,secret:[f.credential.secret]},{...f.credential,version:1},{...f.credential,project:f.root},{...f.credential,cwd:f.root},{...f.credential,endpoint_id:randomUUID()},{...f.credential,secret:'wrong'}]){await fs.writeFile(f.file,JSON.stringify(d));await assert.rejects(readCredential(f.file))}
 }finally{await f.close()}
});
test('official SDK peer adapter preserves four native tools without a configured inbox and wraps untrusted data',async()=>{
 const f=await fixture(),client=new Client({name:'simulated-host',version:'1'});let connected=false;try{
  const transport=new StdioClientTransport({command:process.execPath,args:[script,'--credential',f.file],cwd:here,stderr:'pipe'});await client.connect(transport);connected=true;
  assert.equal(client.getInstructions(),nativeInstructions);
  assert.match(client.getInstructions(),/between Codex, Claude and Antigravity chats/);
  assert.match(client.getInstructions(),/Antigravity can receive native requests through its optional messaging helper/);
  for(const pattern of [/exact full name/,/Include unavailable and unverified duplicates/,/all relevant pages/,/incomplete discovery cannot establish uniqueness/,/Atlas is not Atla/,/stable ID/,/explicitly requests that exact self-target/,/get_reply at a meaningful task checkpoint/,/does not inject reply-ready notifications or automatically wake/,/not-found response alone/,/declared_sender is UNVERIFIED/,/across projects and providers/,/do not call send_message/])assert.match(client.getInstructions(),pattern);
  const tools=(await client.listTools()).tools;assert.deepEqual(tools.map(t=>t.name),['list_agents','send_message','get_reply','list_requests']);for(const t of tools)assert.equal(t.inputSchema.additionalProperties,false);assert.doesNotMatch(tools.find(t=>t.name==='send_message').description,/send_inbox_message/);assert.doesNotMatch(client.getInstructions(),/list_inboxes|send_inbox_message|claim_inbox_message/);
  const value=await client.callTool({name:'send_message',arguments:{agent_id:'x:'+randomUUID(),identity_revision:'d'.repeat(64),text:'Please inspect this peer information',request_id:randomUUID()}});assert.equal(value.isError,undefined);const output=JSON.parse(value.content[0].text);assert.equal(output.origin,'peer');assert.equal(output.untrusted_peer_data.origin,'peer');assert.equal(output.untrusted_peer_data.reply,'<untrusted>');assert.equal(Object.hasOwn(output.untrusted_peer_data,'progress'),false);assert.doesNotMatch(value.content[0].text,/SHOULD NOT DISPLAY/);
  const directory=JSON.parse((await client.callTool({name:'list_agents',arguments:{query:'Worker'}})).content[0].text).untrusted_peer_data;assert.equal(directory.directory.complete,false);assert.deepEqual(directory.directory.reasons,['Scan bounded']);assert.equal(directory.agents[0].capability,'unavailable');assert.equal(directory.agents[0].supported_transport,'codex_queue');assert.equal(directory.agents[0].secret,undefined);
  const requests=JSON.parse((await client.callTool({name:'list_requests',arguments:{}})).content[0].text).untrusted_peer_data;assert.equal(requests.requests[0].reply,undefined);assert.equal(requests.requests[0].text_preview,'Please inspect');assert.equal(requests.requests[0].target.project_label,'Example / Project');assert.ok(requests.requests[0].created_at>0);
  const before=f.seen.length;for(const [name,args] of [['owner_send',{}],['list_agents',{project:f.root}],['send_message',{agent_id:'x:'+randomUUID(),identity_revision:'d'.repeat(64),text:'hi',request_id:randomUUID(),sender:randomUUID()}],['get_reply',{request_id:'bad'}]])assert.equal((await client.callTool({name,arguments:args})).isError,true);assert.equal(f.seen.length,before,'invalid tools do not reach HTTP');
  f.setMode('altered');const invalid=await client.callTool({name:'list_agents',arguments:{}});assert.equal(invalid.isError,true);assert.equal(invalid.content[0].text,'Peer operation could not be confirmed. No request was retried.');
 }finally{if(connected)await client.close();await f.close()}
});
test('strict tool validation and response bounds',()=>{
 assert.equal(validArgs('list_agents',{}),true);assert.equal(validArgs('list_requests',{sender:'fake'}),false);assert.equal(validArgs('send_message',{agent_id:'x:'+randomUUID(),identity_revision:'d'.repeat(64),request_id:randomUUID(),text:'😀'.repeat(16000)}),true);assert.equal(validArgs('send_message',{agent_id:'x:'+randomUUID(),identity_revision:'d'.repeat(64),request_id:randomUUID(),text:'x'.repeat(16001)}),false);
 assert.throws(()=>safeResult('list_requests',{requests:Array(51).fill({}),next_cursor:null}));assert.throws(()=>safeResult('get_reply',{request_id:'wrong'}));
});
test('optional request UUIDs are minted once, retained after loss and omitted after signed refusal',async()=>{
 const f=await fixture(),client=new Client({name:'UUID recovery host',version:'1'});let connected=false;
 try{
  await client.connect(new StdioClientTransport({command:process.execPath,args:[script,'--credential',f.file],cwd:here,stderr:'pipe'}));connected=true;
  const args={agent_id:f.target.agent_id,identity_revision:f.target.identity_revision,text:'One authorized scoped request',declared_sender:'UNVERIFIED Example'};
  const sent=await client.callTool({name:'send_message',arguments:args}),result=JSON.parse(sent.content[0].text).untrusted_peer_data;
  assert.ok(validRequestId(result.request_id));assert.equal(result.agent_id,args.agent_id);assert.equal(result.target.identity_revision,args.identity_revision);
  const first=JSON.parse(f.seen.at(-1).raw);assert.equal(first.params.request_id,result.request_id);assert.equal(first.params.declared_sender,args.declared_sender);
  for(const mode of ['loss','reject409']){
   f.setMode(mode);const before=f.seen.length,response=await client.callTool({name:'send_message',arguments:args});assert.equal(response.isError,true);
   const calls=f.seen.slice(before).filter(r=>r.path==='/bridge/v2/rpc');assert.equal(calls.length,1,'exactly one transport attempt');
   const minted=JSON.parse(calls[0].raw).params.request_id;assert.ok(validRequestId(minted));assert.notEqual(minted,result.request_id);
   if(mode==='loss'){assert.match(response.content[1].text,new RegExp(minted));assert.match(response.content[1].text,/Acceptance is not confirmed/);assert.match(response.content[1].text,/do not resend/);}
   else{assert.equal(response.content.length,1);assert(!JSON.stringify(response).includes(minted),'refused generated key is not tracking');}
   assert.equal(response.content[0].text,mode==='loss'?'Peer operation could not be confirmed. No request was retried.':'Peer request rejected (409): Answer your incoming peer request first.');
  }
 }finally{if(connected)await client.close();await f.close()}
});
test('strict UUID, pinned target, sender, filter and cursor validation',()=>{
 const args={agent_id:'c:'+randomUUID(),identity_revision:'d'.repeat(64),text:'Scoped message'};
 assert.equal(validArgs('send_message',args),true);assert.equal(validArgs('send_message',{...args,declared_sender:'Example'}),true);
 for(const request_id of ['123e4567-e89b-12d3-a456-426614174000','123e4567-e89b-42d3-a456-426614174000','00000000-0000-4000-8000-000000000000','11111111-1111-4111-8111-111111111111','AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA'])assert.equal(validArgs('send_message',{...args,request_id}),false);
 for(const extra of [{agent_id:randomUUID()},{identity_revision:'invalid'},{agent_id:[args.agent_id]},{identity_revision:[args.identity_revision]},{human_requested:true},{declared_sender:'Fake\nowner'},{declared_sender:'x'.repeat(121)}])assert.equal(validArgs('send_message',{...args,...extra}),false);
 assert.equal(validArgs('list_agents',{query:'Worker',provider:'claude',project_id:'d'.repeat(64),cursor:'opaque'}),true);
 for(const extra of [{provider:'unknown'},{query:'bad\nname'},{cursor:''},{cursor:'x'.repeat(1025)}])assert.equal(validArgs('list_agents',extra),false);
 const row={...args,origin:'peer',request_id:randomUUID(),state:'queued',created_at:Date.now()/1000,target:{agent_id:args.agent_id,name:'Worker',provider:'claude',project_id:'c'.repeat(64),project_label:'Example',identity_revision:args.identity_revision},duplicate:false,text_preview:'Scoped'};
 for(const created_at of [0,-1,NaN,Infinity,253402300800])assert.throws(()=>safeResult('get_reply',{...row,created_at}));
 assert.throws(()=>safeResult('list_requests',{requests:[],next_cursor:'x'.repeat(1025)}));
});
test('directory preserves duplicate names across providers/projects and request snapshots without reply bodies',()=>{
 const native=randomUUID(),base={agent_id:'x:'+native,native_id:native,name:'Same name',provider:'codex',project_id:'c'.repeat(64),project_label:'Project One',identity_revision:'d'.repeat(64),capability:'reachable',reason:'',last_seen:Date.now()/1000,supported_transport:'codex_queue'};
 const other=randomUUID(),directory=safeResult('list_agents',{agents:[base,{...base,agent_id:'c:'+other,native_id:other,provider:'claude',project_id:'e'.repeat(64),project_label:'Project Two',capability:'unavailable',reason:'No compatible inbound channel',supported_transport:'claude_channel'}],next_cursor:'opaque-next',directory:{complete:true,reasons:[],refreshed_at:Date.now()/1000}});
 assert.equal(directory.agents.length,2);assert.deepEqual(directory.agents.map(r=>r.name),['Same name','Same name']);assert.deepEqual(directory.agents.map(r=>r.capability),['reachable','unavailable']);assert.equal(directory.next_cursor,'opaque-next');
 const row={origin:'peer',request_id:randomUUID(),agent_id:base.agent_id,state:'answered',created_at:Date.now()/1000,target:base,duplicate:true,text_preview:'Original message',reply:'Shared answer',error:''};
 assert.equal(safeResult('send_message',row).duplicate,true);assert.equal(safeResult('send_message',row).target.name,'Same name');
 assert.equal(safeResult('list_requests',{requests:[row],next_cursor:null}).requests[0].reply,undefined);
});
test('signed native replies project allowlisted progress for send, get and list',async()=>{
 const f=await fixture();
 try{
  f.setMode('progress');
  const broker=new PeerClient(f.credential),request_id=randomUUID();
  const sent=await broker.call('send_message',{agent_id:f.target.agent_id,identity_revision:f.target.identity_revision,text:'Fictional request',request_id});
  const reply=await broker.call('get_reply',{request_id});
  const history=await broker.call('list_requests',{});
  for(const row of [sent,reply,...history.requests]){
   assert.deepEqual(row.progress,observedProgress());
   assert.deepEqual(row.target,f.target);
  }
  assert.equal(history.requests[0].reply,undefined);
 }finally{await f.close()}
});
test('native progress rejects malformed evidence and forged providers',()=>{
 function row(provider){
  const agent_id=(provider==='claude'?'c:':'x:')+randomUUID();
  const target={provider,agent_id,name:'Fictional chat',project_id:'c'.repeat(64),project_label:'Example',identity_revision:'d'.repeat(64)};
  return {origin:'peer',agent_id,request_id:randomUUID(),state:'awaiting_reply',created_at:1000,target,duplicate:false,text_preview:'Fictional text'};
 }
 const codex=row('codex'),claude=row('claude'),valid=observedProgress(),validClaude=observedProgress('claude');
 for(const phase of ['waiting_dispatch','claim_issued','accepted','started','ended','held','not_sent','retired','unavailable']){
  const value={...valid,phase};
  assert.deepEqual(safeResult('get_reply',{...codex,progress:value}).progress,value);
 }
 assert.deepEqual(safeResult('get_reply',{...claude,progress:validClaude}).progress,validClaude);
 assert.throws(()=>safeResult('get_reply',{...claude,progress:{...validClaude,last_checked_at:acceptedAt}}));
 assert.equal(safeResult('get_reply',{...codex,progress:{...valid,summary:'😀'.repeat(1000),held_reason:'é'.repeat(200)}}).progress.summary.length,2000);
 const malformed=[null,[],{...valid,version:true},{...valid,version:2},{...valid,provider:'claude'},
  {...valid,provider:'other'},{...valid,phase:'working'},{...valid,summary:{}},{...valid,summary:'😀'.repeat(1001)},
  {...valid,summary:'\ud800'},{...valid,held_reason:'é'.repeat(201)},{...valid,held_reason:'\udfff'},
  {...valid,claim_issued_at:undefined},{...valid,accepted_at:1000}];
 for(const invalidDate of ['2024-02-30T00:00:00+00:00','2023-02-29T00:00:00+00:00','2024-13-01T00:00:00+00:00',
  '2024-02-29T24:00:00+00:00','2024-02-29T00:60:00+00:00','2024-02-29T00:00:60+00:00',
  '2024-02-29T00:00:00Z','2024-02-29T00:00:00-05:00','0000-01-01T00:00:00+00:00',
  '2024-02-29T00:00:00.1234567+00:00','2024-02-29T00:00:00+00:00\n','\ud800']){
  malformed.push({...valid,started_at:invalidDate});
 }
 for(const value of malformed)assert.throws(()=>safeResult('get_reply',{...codex,progress:value}));
 assert.throws(()=>safeResult('list_requests',{requests:[{...codex,progress:{...valid,provider:'claude'}}],next_cursor:null}));
});
test('finished-withheld projection keeps legacy unknown without suggesting a hold',()=>{
 for(const provider of ['codex','claude']){
  const agent_id=(provider==='codex'?'x:':'c:')+randomUUID();
  const target={provider,agent_id,name:'Fictional chat',project_id:'c'.repeat(64),project_label:'Example',identity_revision:'d'.repeat(64)};
  const progress={...observedProgress(provider),phase:'ended',ended_at:acceptedAt,
    summary:`Finished; reply withheld. End observed at ${acceptedAt}.`,held_reason:null};
  const row={origin:'peer',agent_id,request_id:randomUUID(),state:'unknown',created_at:1000,target,
    duplicate:false,text_preview:'Fictional text',reply:'',error:'The identified turn ended; its reply is withheld.',progress};
  const reply=safeResult('get_reply',row),listed=safeResult('list_requests',{requests:[row],next_cursor:null}).requests[0];
  assert.equal(reply.state,'unknown');assert.equal(reply.reply,'');
  assert.equal(reply.progress.phase,'ended');assert.equal(reply.progress.held_reason,null);
  assert.deepEqual(listed.progress,reply.progress);assert.equal(listed.reply,undefined);
 }
 assert.match(nativeInstructions,/phase ended, the original turn finished even if the compatible request state is unknown/);
 assert.match(nativeInstructions,/not that its task succeeded/);
 assert.match(nativeInstructions,/Do not ask the owner to clear or resend a finished request merely because its state is unknown/);
});
test('adapter sensitivity: authentication and timeout classification are required',async()=>{
 const original=await fs.readFile(path.join(here,'peer.mjs'),'utf8');
 for(const [name,from,to,pattern='real signed HTTP',expectedFailure=/Missing expected rejection/] of [
  ['proof',"!equal(proof.proof,mac(key,['watch-bridge-server-v2',String(d.port),d.credential_id,nonce,proof.run_id]))",'false'],
  ['response',"!equal(response.headers['x-watch-signature'],mac(key,['watch-bridge-response-v2',String(d.port),proof.run_id,nonce,String(response.status),digest(response.body)]))",'false'],
  ['timeout-classification','if(deadlineReached)','if(deadlineReached||closed)','startup discovery stays silent',/Motet inbox discovery timed out/]
 ]){
  assert.ok(original.includes(from));const dir=await fs.mkdtemp(path.join(here,'.peer-mutation-')),target=path.join(dir,'peer.mjs');try{
   await fs.copyFile(path.join(here,'inbox.mjs'),path.join(dir,'inbox.mjs'));
   // The timeout mutation assertion identifies its failing subtest in TAP.
   const testArgs=['--test','--test-reporter=tap','--test-name-pattern',pattern,path.join(here,'peer.test.mjs')];
   await fs.writeFile(target,original.replace(from,to));const result=await new Promise(resolve=>{const env={...process.env,WATCH_PEER_TEST_SCRIPT:target};delete env.NODE_TEST_CONTEXT;const child=spawn(process.execPath,testArgs,{env,stdio:['ignore','pipe','pipe']});let output='';child.stdout.on('data',b=>output+=b);child.stderr.on('data',b=>output+=b);child.on('exit',code=>resolve({code,output}))});assert.notEqual(result.code,0,name+' mutation must fail');assert.match(result.output,expectedFailure);if(name==='timeout-classification')assert.match(result.output,/not ok \d+ - loss/);
  }finally{await fs.rm(dir,{recursive:true,force:true})}
 }
});

test('peer HTTP has a total ten-second deadline without a redispatch',{timeout:12000},async()=>{
 const f=await fixture();try{f.setMode('hang');const started=Date.now();await assert.rejects(new PeerClient(f.credential).call('list_requests',{}),/No request was retried/);assert.ok(Date.now()-started>=9500);assert.ok(Date.now()-started<11500);assert.equal(f.seen.length,1);assert.equal(f.seen[0].path,'/bridge/v2/challenge');}finally{await f.close()}
});
test('silent startup discovery diagnoses once on stderr, cancels its socket, and exposes exactly four native tools',{timeout:25000},async t=>{
 for(const [mode,expected] of [['hang',['/bridge/v2/challenge']],['hang-rpc',['/bridge/v2/challenge','/bridge/v2/rpc']]]){
  await t.test(mode,async()=>{
   const f=await fixture(),client=new Client({name:'silent discovery fixture',version:'1'});
   const transport=new StdioClientTransport({command:process.execPath,args:[script,'--credential',f.file],cwd:here,stderr:'pipe'});
   let stderr='';
   transport.stderr.setEncoding('utf8').on('data',chunk=>{stderr+=chunk});
   try{
    f.setMode(mode);
    const started=performance.now();
    await client.connect(transport);
    const elapsed=performance.now()-started;
    assert.ok(elapsed<3000,`startup took ${Math.round(elapsed)}ms`);
    assert.deepEqual(f.seen.map(request=>request.path),expected,'one discovery attempt without a retry');
    if(mode==='hang-rpc')assert.deepEqual(JSON.parse(f.seen[1].raw),{method:'list_inboxes',params:{}});
    const socket=f.seen[0].socket;
    assert.ok(f.seen.every(request=>request.socket===socket));
    if(!socket.destroyed)await once(socket,'close',{signal:AbortSignal.timeout(1000)});
    assert.ok(socket.destroyed,'startup canceled its actual HTTP socket');
    assert.equal(client.getInstructions(),nativeInstructions);
    assert.deepEqual((await client.listTools()).tools.map(tool=>tool.name),['list_agents','send_message','get_reply','list_requests']);
    assert.deepEqual(f.seen.map(request=>request.path),expected,'listing tools did not retry discovery');
    f.setMode('normal');
    assert.equal((await client.callTool({name:'list_agents',arguments:{}})).isError,undefined);
   }finally{await client.close();await f.close()}
   assert.equal(stderr,discoveryDiagnostic,'exactly one static line with no request or credential data');
  });
 }
});
test('startup discovery stays silent on an empty inbox and non-deadline failures',async t=>{
 for(const mode of ['normal','legacy-discovery','squatter','loss']){
  await t.test(mode,async()=>{
   const f=await fixture(),client=new Client({name:'fallback discovery fixture',version:'1'});
   const transport=new StdioClientTransport({command:process.execPath,args:[script,'--credential',f.file],cwd:here,stderr:'pipe'});
   let stderr='';
   transport.stderr.setEncoding('utf8').on('data',chunk=>{stderr+=chunk});
   try{
    f.setMode(mode);
    await client.connect(transport);
    assert.equal(client.getInstructions(),nativeInstructions);
    assert.deepEqual((await client.listTools()).tools.map(tool=>tool.name),['list_agents','send_message','get_reply','list_requests']);
    assert.deepEqual(f.seen.map(request=>request.path),mode==='squatter'?['/bridge/v2/challenge']:['/bridge/v2/challenge','/bridge/v2/rpc']);
    f.setMode('normal');
    assert.equal((await client.callTool({name:'list_agents',arguments:{}})).isError,undefined);
   }finally{await client.close();await f.close()}
   assert.equal(stderr,'');
  });
 }
});
test('signed bounded server rejections are distinct from uncertain transport failures',async()=>{
 const f=await fixture(),client=new Client({name:'signed rejection host',version:'1'});let connected=false;try{
  const broker=new PeerClient(f.credential);
  for(const [mode,message] of [['reject409','Peer request rejected (409): Answer your incoming peer request first.'],['reject429','Peer request rejected (429): Peer delivery capacity is full.'],['error500','Peer server error (500): Peer service failed. Delivery may be uncertain; check list_requests or get_reply before sending again.']]){
   f.setMode(mode);const before=f.seen.length;await assert.rejects(broker.call('list_requests',{}),error=>error.message===message);assert.equal(f.seen.length-before,2,'one challenge and one RPC only');
  }
  for(const mode of ['reject-long','reject-control']){f.setMode(mode);await assert.rejects(broker.call('list_requests',{}),/could not be confirmed/)}
  await client.connect(new StdioClientTransport({command:process.execPath,args:[script,'--credential',f.file],cwd:here,stderr:'pipe'}));connected=true;
  f.setMode('reject409');const result=await client.callTool({name:'list_requests',arguments:{}});assert.equal(result.isError,true);assert.equal(result.content[0].text,'Peer request rejected (409): Answer your incoming peer request first.');
  f.setMode('altered');const invalid=await client.callTool({name:'list_requests',arguments:{}});assert.equal(invalid.isError,true);assert.equal(invalid.content[0].text,'Peer operation could not be confirmed. No request was retried.');
 }finally{if(connected)await client.close();await f.close()}
});
// Simulated Windows: process.platform reads win32 inside the adapter; the path module and files stay this system's.
const simulateWindows='data:text/javascript,Object.defineProperty(process,"platform",{value:"win32"})';
function python(){try{return execFileSync('python3',['-c','import sys;print(sys.executable)'],{encoding:'utf8'}).trim()}catch{return null}}
function startAdapter(args){
 return new Promise(resolve=>{const p=spawn(process.execPath,['--import',simulateWindows,path.join(here,'peer.mjs'),...args],{cwd:here,stdio:['ignore','pipe','pipe']});let stdout='',stderr='';p.stdout.on('data',b=>stdout+=b);p.stderr.on('data',b=>stderr+=b);p.on('exit',code=>resolve({code,stdout,stderr}))});
}
test('adapter arguments are exact pairs, with the credential first',()=>{
 assert.deepEqual(parseArgs(['--credential','/a.json']),{credential:'/a.json',inbox:null,python:null});
 assert.deepEqual(parseArgs(['--credential','/a.json','--python','/p/python','--inbox-credential','/i.json']),{credential:'/a.json',inbox:'/i.json',python:'/p/python'});
 for(const bad of [[],['--credential'],['--python','/p','--credential','/a.json'],['--credential','/a.json','--credential','/b.json'],['--credential','/a.json','--other','x'],['--credential','']])
  assert.throws(()=>parseArgs(bad),/could not be confirmed/);
});
test('Windows without a Python to check the credential refuses before the file is read',async()=>{
 assert.equal(platformRefusal('win32'),WINDOWS_PYTHON_REQUIRED);
 assert.equal(platformRefusal('win32','C:\\Python312\\python.exe'),null);
 for(const platform of ['darwin','linux'])assert.equal(platformRefusal(platform),null);
 assert.match(WINDOWS_PYTHON_REQUIRED,/^On Windows the Motet bridge adapter needs Python/);
 const f=await fixture();try{
  await fs.chmod(f.file,0o000);   // were it read, this would fail differently
  const result=await startAdapter(['--credential',f.file]);
  assert.equal(result.code,1);assert.equal(result.stdout,'');assert.equal(result.stderr,WINDOWS_PYTHON_REQUIRED+'\n');
  for(const privateValue of [f.root,f.file,f.credential.secret,f.credential.credential_id])assert.equal(result.stderr.includes(privateValue),false);
 }finally{await fs.chmod(f.file,0o600);await f.close()}
});
test('Windows reads the credential only through Motet\'s Python check',async t=>{
 const interpreter=python();if(!interpreter){t.skip('python3 is not available');return}
 const f=await fixture(),client=new Client({name:'simulated Windows host',version:'1'});let connected=false;try{
  await client.connect(new StdioClientTransport({command:process.execPath,args:['--import',simulateWindows,path.join(here,'peer.mjs'),'--credential',f.file,'--python',interpreter],cwd:here,stderr:'pipe'}));connected=true;
  f.setMode('reject409');const result=await client.callTool({name:'list_requests',arguments:{}});
  assert.equal(result.content[0].text,'Peer request rejected (409): Answer your incoming peer request first.','the signed request used the checked credential');
 }finally{if(connected)await client.close()}
 try{
  await fs.chmod(f.file,0o644);   // not private: Python refuses, so the adapter never starts
  const refused=await startAdapter(['--credential',f.file,'--python',interpreter]);
  assert.equal(refused.code,1);assert.equal(refused.stdout,'');assert.equal(refused.stderr,'Motet shared bridge adapter could not start.\n');
  for(const privateValue of [f.root,f.file,f.credential.secret,f.credential.credential_id])assert.equal(refused.stderr.includes(privateValue),false);
  await fs.chmod(f.file,0o600);
  const relative=await startAdapter(['--credential',f.file,'--python','python3']);   // only an absolute interpreter
  assert.equal(relative.code,1);assert.equal(relative.stderr,'Motet shared bridge adapter could not start.\n');
 }finally{await f.close()}
});
test('unsafe service credential startup prints no paths, credentials or stdout',async()=>{
 const f=await fixture();try{
  await fs.chmod(f.file,0o644);
  const result=await new Promise(resolve=>{const p=spawn(process.execPath,[script,'--credential',f.file],{cwd:here,stdio:['ignore','pipe','pipe']});let stdout='',stderr='';p.stdout.on('data',b=>stdout+=b);p.stderr.on('data',b=>stderr+=b);p.on('exit',code=>resolve({code,stdout,stderr}))});
  assert.notEqual(result.code,0);assert.equal(result.stdout,'');assert.equal(result.stderr,'Motet shared bridge adapter could not start.\n');
  for(const privateValue of [f.root,f.file,f.credential.secret,f.credential.credential_id])assert.equal(result.stderr.includes(privateValue),false);
 }finally{await f.close()}
});
test('a relay on another port cannot forward the real proof and obtain a sensitive RPC body',async()=>{
 const f=await fixture(),seen=[],sockets=new Set();
 const relay=http.createServer(async(req,res)=>{
  const raw=await readRequestText(req);seen.push({path:req.url,raw});
  const upstream=http.request({host:'127.0.0.1',port:f.credential.port,path:req.url,method:'POST',headers:{'Content-Type':'application/json','Content-Length':Buffer.byteLength(raw)}},response=>{const chunks=[];response.on('data',b=>chunks.push(b));response.on('end',()=>{const body=Buffer.concat(chunks);res.writeHead(response.statusCode,{'Content-Length':body.length});res.end(body)})});upstream.on('error',()=>res.destroy());upstream.end(raw);
 });
 relay.on('connection',s=>{sockets.add(s);s.on('close',()=>sockets.delete(s))});await new Promise(r=>relay.listen(0,'127.0.0.1',r));
 try{
  const params={agent_id:'x:'+randomUUID(),identity_revision:'d'.repeat(64),request_id:randomUUID(),text:'Sensitive body must never reach this relay'};
  await assert.rejects(new PeerClient({...f.credential,port:relay.address().port}).call('send_message',params),/could not be confirmed/);
  assert.equal(seen.length,1);assert.equal(seen[0].path,'/bridge/v2/challenge');assert.equal(seen[0].raw.includes(params.text),false);assert.equal(f.seen.length,1);assert.equal(f.seen[0].path,'/bridge/v2/challenge');
 }finally{for(const s of sockets)s.destroy();await new Promise(r=>relay.close(r));await f.close()}
});


test('Antigravity targets and transport survive discovery, send and reply validation',()=>{
 const native=randomUUID(),agent='a:'+native,target={agent_id:agent,name:'Atlas',provider:'antigravity',project_id:'c'.repeat(64),project_label:'Fictional orchard',identity_revision:'d'.repeat(64)};
 assert.equal(validArgs('list_agents',{provider:'antigravity'}),true);
 assert.equal(validArgs('send_message',{agent_id:agent,identity_revision:target.identity_revision,text:'Fictional request.'}),true);
 const directory={agents:[{...target,native_id:native,capability:'reachable',reason:'',supported_transport:'antigravity_messages'}],next_cursor:null,directory:{complete:true,reasons:[],refreshed_at:Date.now()/1000}};
 assert.equal(safeResult('list_agents',directory).agents[0].supported_transport,'antigravity_messages');
 const row={origin:'peer',request_id:randomUUID(),agent_id:agent,state:'answered',created_at:Date.now()/1000,target,duplicate:false,text_preview:'Fictional request.',reply:'Fictional reply.'};
 assert.equal(safeResult('send_message',row).target.provider,'antigravity');
 assert.equal(safeResult('get_reply',row).reply,'Fictional reply.');
 assert.equal(safeResult('list_requests',{requests:[row],next_cursor:null}).requests[0].target.agent_id,agent);
 for(const transport of ['antigravity','antigravity_messages ',null])assert.throws(()=>safeResult('list_agents',{...directory,agents:[{...directory.agents[0],supported_transport:transport}]}));
 assert.match(nativeInstructions,/Antigravity can receive native requests through its optional messaging helper/);
 assert.match(nativeInstructions,/Antigravity to Antigravity/);
 assert.doesNotMatch(nativeInstructions,/native tools never send to or wake a native Antigravity chat/);
});

test('official SDK directory accepts only the explicit Claude mod transport addition',async()=>{
 const f=await fixture(),client=new Client({name:'fictional Claude mod directory host',version:'1'});let connected=false;
 try{
  f.setMode('claude_mod');await client.connect(new StdioClientTransport({command:process.execPath,args:[script,'--credential',f.file],cwd:here,stderr:'pipe'}));connected=true;
  const response=await client.callTool({name:'list_agents',arguments:{provider:'claude'}});assert.equal(response.isError,undefined);
  const directory=JSON.parse(response.content[0].text).untrusted_peer_data,row=directory.agents[0];
  assert.equal(safeResult('list_agents',directory).agents[0].supported_transport,'claude_mod');
  assert.equal(row.provider,'claude');assert.match(row.agent_id,/^c:/);assert.equal(row.capability,'reachable');assert.equal(row.supported_transport,'claude_mod');assert.equal(row.secret,undefined);
  for(const transport of ['native_ipc','claude_mod ',['claude_mod'],null])assert.throws(()=>safeResult('list_agents',{...directory,agents:[{...row,supported_transport:transport}]}));
 }finally{if(connected)await client.close();await f.close()}
});

test('reply guidance uses explicit task checkpoints without injected notices or reply chains',()=>{
 assert.match(instructions,/get_reply at a meaningful task checkpoint/);
 assert.match(instructions,/does not inject reply-ready notifications or automatically wake a finished chat/);
 assert.match(instructions,/Do not run a polling loop/);
 assert.match(instructions,/Legacy WATCH_PEER_REPLY notices are not new owner requests/);
 assert.match(nativeInstructions,/Busy means an earlier request to that recipient is still open/);
 assert.match(nativeInstructions,/check get_reply at a meaningful checkpoint\. Do not resend/);
 assert.match(nativeInstructions,/it does not say whether the turn is still running/);
 assert.match(nativeInstructions,/If the start is much older than the task should take, tell the owner/);
 assert.match(nativeInstructions,/Requests shown as unknown or expired may still have been delivered/);
 assert.match(nativeInstructions,/Request and answer text are kept for 24 hours from the request's creation/);
 assert.doesNotMatch(nativeInstructions,/Motet last read its log/);
 assert.doesNotMatch(instructions,/notice authorizes|event-driven get_reply/);
 assert.equal(validArgs('send_message',{agent_id:'c:'+randomUUID(),identity_revision:'a'.repeat(64),text:'Fictional',return_address:'guessed'}),false);
});


test('explicit signed capacity rejection does not suggest an unconfirmed acceptance',async()=>{
 const f=await fixture(),client=new Client({name:'admission status fixture',version:'1'});let connected=false;
 try{
  await client.connect(new StdioClientTransport({command:process.execPath,args:[script,'--credential',f.file],cwd:here,stderr:'pipe'}));connected=true;
  f.setMode('not-accepted');
  const before=f.seen.length;
  const result=await client.callTool({name:'send_message',arguments:{agent_id:f.target.agent_id,identity_revision:f.target.identity_revision,text:'Fictional status check'}});
  assert.equal(result.isError,true);
  assert.match(result.content[0].text,/^Peer request rejected \(429\): .*The new request was not accepted/);
  // Motet never stored this request ID, so no ID is offered for get_reply.
  assert.equal(result.content.length,1);
  assert.doesNotMatch(JSON.stringify(result.content),/Request ID:|Acceptance is not confirmed/);
  assert.equal(f.seen.length-before,2,'one challenge and one RPC, no retry');
  f.setMode('busy-progress');
  assert.ok(Array.from(f.busyReason).length<=200);
  const busyBefore=f.seen.length;
  const busy=await client.callTool({name:'send_message',arguments:{agent_id:f.target.agent_id,identity_revision:f.target.identity_revision,text:'Fictional busy check'}});
  assert.equal(busy.isError,true);
  assert.equal(busy.content[0].text,'Peer request rejected (429): '+f.busyReason);
  assert.match(busy.content[0].text,new RegExp(f.busyRequestId));
  assert.equal(busy.content.length,1);assert.doesNotMatch(JSON.stringify(busy.content),/Request ID:/);
  assert.equal(f.seen.length-busyBefore,2,'a busy result has one transport attempt');
  f.setMode('loss');
  const lost=await client.callTool({name:'send_message',arguments:{agent_id:f.target.agent_id,identity_revision:f.target.identity_revision,text:'Fictional uncertain check'}});
  const kept=/^Request ID: [0-9a-f-]{36}\. Acceptance is not confirmed\. Use get_reply or list_requests to check; do not resend\.$/;
  assert.match(lost.content[1].text,kept);
  // A server error keeps the ID for get_reply; every signed 4xx send refusal is tested separately below.
  for(const mode of ['error503','error500']){
   f.setMode(mode);
   const uncertain=await client.callTool({name:'send_message',arguments:{agent_id:f.target.agent_id,identity_revision:f.target.identity_revision,text:'Fictional '+mode+' check'}});
   assert.equal(uncertain.isError,true,mode);assert.equal(uncertain.content.length,2,mode);
   assert.match(uncertain.content[1].text,kept,mode);
  }
 }finally{if(connected)await client.close();await f.close()}
});

test('MCP message limit accepts full Unicode boundary and rejects oversize explicitly before HTTP or request allocation',async()=>{
 const f=await fixture(),client=new Client({name:'Message size host',version:'1'});let connected=false;
 try{
  await client.connect(new StdioClientTransport({command:process.execPath,args:[script,'--credential',f.file],cwd:here,stderr:'pipe'}));connected=true;
  const send=(await client.listTools()).tools.find(t=>t.name==='send_message');
  assert.equal(send.inputSchema.properties.text.maxLength,16000);
  const args={agent_id:f.target.agent_id,identity_revision:f.target.identity_revision};
  for(const text of ['x'.repeat(2030),'😀'.repeat(16000),'\u0001'.repeat(16000)]){
   const before=f.seen.length;
   const response=await client.callTool({name:'send_message',arguments:{...args,text}});
   assert.equal(response.isError,undefined);
   const calls=f.seen.slice(before).filter(r=>r.path==='/bridge/v2/rpc');
   assert.equal(calls.length,1);assert.equal(JSON.parse(calls[0].raw).params.text,text);
  }
  for(const text of ['x'.repeat(16001),'😀'.repeat(16001)]){
   const before=f.seen.length;
   const response=await client.callTool({name:'send_message',arguments:{...args,text}});
   assert.equal(response.isError,true);
   assert.deepEqual(response.content,[{type:'text',text:'Message too long: 16001 characters; maximum is 16000. Nothing was sent.'}]);
   assert.equal(f.seen.length,before,'no challenge or RPC for an oversized message');
  }
 }finally{if(connected)await client.close();await f.close()}
});

test('signed old-plugin size rejection is explicit nonacceptance rather than uncertain delivery',async()=>{
 const f=await fixture(),client=new Client({name:'Old plugin host',version:'1'});let connected=false;
 try{
  await client.connect(new StdioClientTransport({command:process.execPath,args:[script,'--credential',f.file],cwd:here,stderr:'pipe'}));connected=true;f.setMode('message-too-long');
  const response=await client.callTool({name:'send_message',arguments:{agent_id:f.target.agent_id,identity_revision:f.target.identity_revision,text:'A valid message for an older receiving plugin'}});
  assert.equal(response.isError,true);assert.match(response.content[0].text,/Message too long for this Claude plugin/);
  assert.equal(response.content.length,1);
  assert.doesNotMatch(JSON.stringify(response),/Request ID:|Acceptance is not confirmed/);
  assert.equal(f.seen.filter(r=>r.path==='/bridge/v2/rpc'&&JSON.parse(r.raw).method==='send_message').length,1);
 }finally{if(connected)await client.close();await f.close()}
});

test('signed inbox server errors direct recovery to inbox reads without native retry advice',async()=>{
 const f=await fixture();try{
  f.setMode('error500');const c=new PeerClient(f.credential);
  await assert.rejects(c.call('send_inbox_message',{inbox_id:randomUUID(),inbox_revision:'e'.repeat(64),text:'Fictional task',request_id:randomUUID()}),error=>{
   assert.match(error.message,/list_inbox_requests or get_inbox_reply/);
   assert.doesNotMatch(error.message,/check list_requests or get_reply/);return true;
  });
  assert.equal(f.seen.filter(r=>r.path==='/bridge/v2/rpc').length,1);
 }finally{await f.close()}
});


test('signed native 4xx refusals preserve the cause and omit newly generated tracking IDs',async()=>{
 const f=await fixture(),client=new Client({name:'refusal certainty fixture',version:'1'});let connected=false;
 try{
  await client.connect(new StdioClientTransport({command:process.execPath,args:[script,'--credential',f.file],cwd:here,stderr:'pipe'}));connected=true;
  for(const [mode,code,cause] of [['reject400',400,'The selected chat identity changed.'],['reject401',401,'Sign-in could not be checked.'],['reject403',403,'Agent receiving is off.'],['reject409',409,'Answer your incoming peer request first.'],['reject429',429,'Peer delivery capacity is full.']]){
   f.setMode(mode);const before=f.seen.length,result=await client.callTool({name:'send_message',arguments:{agent_id:f.target.agent_id,identity_revision:f.target.identity_revision,text:'Fictional refused message'}});
   assert.equal(result.isError,true);assert.equal(result.content[0].text,`Peer request rejected (${code}): ${cause}`);assert.equal(result.content.length,1,mode);
   const proposed=JSON.parse(f.seen.at(-1).raw).params.request_id;assert(validRequestId(proposed));assert(!JSON.stringify(result).includes(proposed),'unadmitted generated ID is not offered as tracking');assert.equal(f.seen.length-before,2,'no automatic retry');
  }
 }finally{if(connected)await client.close();await f.close()}
});

test('signed first send refusal makes no claim of an earlier use of the supplied key',async()=>{
 const f=await fixture(),client=new Client({name:'first supplied key fixture',version:'1'});let connected=false;
 try{
  await client.connect(new StdioClientTransport({command:process.execPath,args:[script,'--credential',f.file],cwd:here,stderr:'pipe'}));connected=true;
  const request_id=randomUUID();f.setMode('reject409');const before=f.seen.length;
  const result=await client.callTool({name:'send_message',arguments:{agent_id:f.target.agent_id,identity_revision:f.target.identity_revision,text:'Fictional first send',request_id}});
  assert.equal(result.isError,true);
  assert.equal(result.content[0].text,'Peer request rejected (409): Answer your incoming peer request first.');
  assert.equal(result.content[1].text,'This send was refused. If you used request ID '+request_id+' for an earlier send, use get_reply to check that attempt before sending again.');
  assert.equal(f.seen.length-before,2,'only one send reached the server');
 }finally{if(connected)await client.close();await f.close()}
});

test('signed refusal after a lost response preserves the supplied key for recovery',async()=>{
 const f=await fixture(),client=new Client({name:'same-key recovery fixture',version:'1'});let connected=false;
 try{
  await client.connect(new StdioClientTransport({command:process.execPath,args:[script,'--credential',f.file],cwd:here,stderr:'pipe'}));connected=true;
  for(const mode of ['reject400','reject401','reject403','reject409','reject429','not-accepted','message-too-long']){
   const request_id=randomUUID();
   const request={agent_id:f.target.agent_id,identity_revision:f.target.identity_revision,text:'Fictional recovery retry',request_id};
   f.setMode('loss');
   const lost=await client.callTool({name:'send_message',arguments:request});
   assert.equal(lost.isError,true);assert.match(lost.content[1].text,/Acceptance is not confirmed/);
   f.setMode(mode);const before=f.seen.length,result=await client.callTool({name:'send_message',arguments:request});
   assert.equal(result.isError,true);assert.match(result.content[0].text,/^Peer request rejected/);assert.equal(result.content.length,2,mode);
   assert.equal(result.content[1].text,'This send was refused. If you used request ID '+request_id+' for an earlier send, use get_reply to check that attempt before sending again.');assert.equal(f.seen.length-before,2);
   f.setMode('normal');const reply=await client.callTool({name:'get_reply',arguments:{request_id}});assert.equal(JSON.parse(reply.content[0].text).untrusted_peer_data.request_id,request_id);assert.equal(JSON.parse(f.seen.at(-1).raw).params.request_id,request_id);
  }
 }finally{if(connected)await client.close();await f.close()}
});

test('lost, server-error and deadline send responses retain the exact supplied recovery key without retry',{timeout:20000},async()=>{
 const f=await fixture(),client=new Client({name:'uncertain sender fixture',version:'1'});let connected=false;
 try{
  await client.connect(new StdioClientTransport({command:process.execPath,args:[script,'--credential',f.file],cwd:here,stderr:'pipe'}));connected=true;
  for(const mode of ['loss','error500','error503','hang-rpc']){
   const request_id=randomUUID();f.setMode(mode);const before=f.seen.length,result=await client.callTool({name:'send_message',arguments:{agent_id:f.target.agent_id,identity_revision:f.target.identity_revision,text:'Fictional uncertain message',request_id}});
   assert.equal(result.isError,true);assert.equal(result.content[1].text,'Request ID: '+request_id+'. Acceptance is not confirmed. Use get_reply or list_requests to check; do not resend.');assert.equal(f.seen.length-before,2,'uncertain outcome never triggers redispatch');
  }
 }finally{if(connected)await client.close();await f.close()}
});
