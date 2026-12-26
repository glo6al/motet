#!/usr/bin/env node
import path from 'node:path';
import {fileURLToPath} from 'node:url';
async function start(){
  let connector;
  try{connector=await import('../../duplum/connector/peer.mjs')}
  catch(error){console.error(error?.code==='ERR_MODULE_NOT_FOUND'&&typeof error.message==='string'&&error.message.includes('Cannot find package')?'Connector libraries are missing. Run npm --prefix duplum/connector ci --ignore-scripts --no-audit --no-fund.':'Motet shared bridge adapter could not start.');process.exitCode=1;return}
  await connector.start();
}
if(process.argv[1]&&path.resolve(process.argv[1])===fileURLToPath(import.meta.url))start();
