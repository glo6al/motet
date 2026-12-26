#!/usr/bin/env node
import path from 'node:path';
import {fileURLToPath} from 'node:url';
async function start(){
  let connector;
  try{connector=await import('../../duplum/connector/peer.mjs')}
  catch{console.error('Connector libraries are missing. Run npm --prefix duplum/connector ci --ignore-scripts --no-audit --no-fund.');process.exitCode=1;return}
  await connector.start();
}
if(process.argv[1]&&path.resolve(process.argv[1])===fileURLToPath(import.meta.url))start();
