import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {isBuiltin} from 'node:module';
import {fileURLToPath} from 'node:url';
import {randomUUID} from 'node:crypto';
import {execFileSync,spawn} from 'node:child_process';
import {Client} from '@modelcontextprotocol/sdk/client/index.js';
import {StdioClientTransport} from '@modelcontextprotocol/sdk/client/stdio.js';

const here=path.dirname(fileURLToPath(import.meta.url)),repo=path.resolve(here,'..','..');
const oldEntry=path.join(repo,'integrations','claude','peer.mjs');
const missingLibraries='Connector libraries are missing. Run npm --prefix duplum/connector ci --ignore-scripts --no-audit --no-fund.\n';

async function importsStayInside(file,root){
 const source=await fs.readFile(file,'utf8'),specifiers=[];
 for(const match of source.matchAll(/^\s*(?:import\s*(?:[^'";]*?\bfrom\s*)?|export\s+[^'";]*?\bfrom\s*)['"]([^'"]+)['"]/gm))specifiers.push(match[1]);
 for(const match of source.matchAll(/\bimport\s*\(([^)]*)\)/g)){
  const literal=match[1].trim().match(/^(['"])([^'"\n]+)\1$/);
  assert.ok(literal,'Runtime dynamic imports must name a literal module');specifiers.push(literal[2]);
 }
 assert.doesNotMatch(source,/\brequire\s*\(/,'Runtime CommonJS imports need an explicit boundary check');
 const boundary=await fs.realpath(root);
 for(const specifier of specifiers){
  if(isBuiltin(specifier)||specifier.startsWith('@modelcontextprotocol/sdk/'))continue;
  assert.ok(specifier.startsWith('./')||specifier.startsWith('../'),'Unexpected connector import: '+specifier);
  const target=await fs.realpath(path.resolve(path.dirname(file),specifier)),relative=path.relative(boundary,target);
  assert.ok(relative!== '..'&&!relative.startsWith('..'+path.sep)&&!path.isAbsolute(relative),'Connector import leaves its folder: '+specifier);
 }
}

async function runtimeFiles(folder){
 const files=[];
 for(const entry of await fs.readdir(folder,{withFileTypes:true})){
  if(entry.name==='node_modules')continue;
  const file=path.join(folder,entry.name);
  if(entry.isDirectory())files.push(...await runtimeFiles(file));
  else if(entry.name.endsWith('.mjs')&&!entry.name.endsWith('.test.mjs'))files.push(file);
 }
 return files;
}

test('connector runtime imports resolve only to built-ins, the SDK or its own files',async()=>{
 const files=await runtimeFiles(here);assert.ok(files.includes(path.join(here,'peer.mjs')));
 for(const file of files)await importsStayInside(file,here);
});

test('the import boundary rejects relative escapes after resolving the target',async()=>{
 const root=await fs.mkdtemp(path.join(await fs.realpath(os.tmpdir()),'connector-boundary-'));
 try{
  const connector=path.join(root,'duplum','connector');await fs.mkdir(connector,{recursive:true});
  await fs.writeFile(path.join(root,'outside.mjs'),'export const value=1;\n');
  const file=path.join(connector,'peer.mjs');
  for(const source of ["import value from './../../outside.mjs';\n","import'./../../outside.mjs';\n","export {value} from './../../outside.mjs';\n","await import('./../../outside.mjs');\n"]){
   await fs.writeFile(file,source);await assert.rejects(importsStayInside(file,connector),/leaves its folder/);
  }
  await fs.writeFile(path.join(connector,'inside.mjs'),'export const value=1;\n');
  await fs.writeFile(file,"import {value} from './inside.mjs';\n");await importsStayInside(file,connector);
 }finally{await fs.rm(root,{recursive:true,force:true})}
});

test('the retained bridge capability file is byte-identical',async()=>{
 assert.deepEqual(await fs.readFile(path.join(here,'bridge-capabilities.json')),await fs.readFile(path.join(repo,'integrations','claude','bridge-capabilities.json')));
});

function python(){
 for(const command of [process.env.PYTHON,'python3','python'].filter(Boolean)){
  try{const found=execFileSync(command,['-c','import sys; print(sys.executable)'],{encoding:'utf8',windowsHide:true,stdio:['ignore','pipe','ignore']}).trim();if(path.isAbsolute(found))return found}catch{/* Try the next available interpreter. */}
 }
 throw new Error('Python is required for the private credential fixture');
}

function writeCredential(interpreter,state){
 const credential={version:2,credential_id:randomUUID(),secret:'d'.repeat(64)};
 const code=['import json, sys','sys.path.insert(0, sys.argv[1])','from duplum import peer_bridge','from duplum.cli import watch_peer',
  'peer_bridge.private_directory(sys.argv[2], True)','print(watch_peer.write_credential(sys.argv[2], json.loads(sys.argv[3]), 1))'].join('\n');
 return execFileSync(interpreter,['-c',code,path.join(repo,'duplum','src'),state,JSON.stringify(credential)],{encoding:'utf8',windowsHide:true}).trim();
}

test('the old entry point is a regular file and starts all four native tools',async()=>{
 const stat=await fs.lstat(oldEntry);assert.equal(stat.isFile(),true);assert.equal(stat.isSymbolicLink(),false);
 const root=await fs.mkdtemp(path.join(await fs.realpath(os.tmpdir()),'connector-entry-'));
 const interpreter=python(),client=new Client({name:'fixture connector host',version:'1'});let connected=false;
 try{
  const file=writeCredential(interpreter,path.join(root,'state'));
  const args=[oldEntry,'--credential',file,...(process.platform==='win32'?['--python',interpreter]:[])];
  await client.connect(new StdioClientTransport({command:process.execPath,args,cwd:root,stderr:'pipe'}));connected=true;
  assert.deepEqual((await client.listTools()).tools.map(tool=>tool.name).sort(),['get_reply','list_agents','list_requests','send_message']);
 }finally{if(connected)await client.close();await fs.rm(root,{recursive:true,force:true})}
});

function start(entry,args){
 return new Promise((resolve,reject)=>{
  const child=spawn(process.execPath,[entry,...args],{stdio:['ignore','pipe','pipe'],windowsHide:true});let stdout='',stderr='';
  child.stdout.on('data',data=>stdout+=data);child.stderr.on('data',data=>stderr+=data);child.on('error',reject);child.on('close',code=>resolve({code,stdout,stderr}));
 });
}

test('the old entry keeps the original refusal for unsafe arguments',async()=>{
 const result=await start(oldEntry,['--port','1']);
 assert.equal(result.code,1);assert.equal(result.stdout,'');assert.equal(result.stderr,'Motet shared bridge adapter could not start.\n');
});

test('the old entry gives the install command when connector libraries are absent',async()=>{
 const root=await fs.mkdtemp(path.join(await fs.realpath(os.tmpdir()),'connector-missing-'));
 try{
  const old=path.join(root,'integrations','claude'),connector=path.join(root,'duplum','connector');
  await fs.mkdir(old,{recursive:true});await fs.mkdir(connector,{recursive:true});
  await fs.copyFile(oldEntry,path.join(old,'peer.mjs'));
  for(const file of ['peer.mjs','inbox.mjs'])await fs.copyFile(path.join(here,file),path.join(connector,file));
  const result=await start(path.join(old,'peer.mjs'),[]);
  assert.equal(result.code,1);assert.equal(result.stdout,'');assert.equal(result.stderr,missingLibraries);
 }finally{await fs.rm(root,{recursive:true,force:true})}
});


test('other connector load failures keep the generic refusal',async()=>{
 const root=await fs.mkdtemp(path.join(await fs.realpath(os.tmpdir()),'connector-broken-'));
 try{
  const old=path.join(root,'integrations','claude'),connector=path.join(root,'duplum','connector');
  await fs.mkdir(old,{recursive:true});await fs.mkdir(connector,{recursive:true});
  await fs.copyFile(oldEntry,path.join(old,'peer.mjs'));
  const target=path.join(connector,'peer.mjs');
  for(const source of [null,'export async function start( {',"import './missing.mjs';"]){
   if(source!==null)await fs.writeFile(target,source);
   const result=await start(path.join(old,'peer.mjs'),[]);
   assert.equal(result.code,1);assert.equal(result.stdout,'');
   assert.equal(result.stderr,'Motet shared bridge adapter could not start.\n');
  }
 }finally{await fs.rm(root,{recursive:true,force:true})}
});
