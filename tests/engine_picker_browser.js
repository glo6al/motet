#!/usr/bin/env node
'use strict';
/* Offline Chromium check using the real page markup, cascade and picker code.
   CHROME_BIN can point to a local Chromium. No Motet server or listening port. */
const assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path'),{spawnSync}=require('node:child_process');
const {html,block,bindings,catalog,apiCatalog}=require('./test_engine_picker.js');
const chrome=process.env.CHROME_BIN||'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
if(!fs.existsSync(chrome))throw Error('Set CHROME_BIN to an installed Chromium; this test never downloads one.');
const dir=fs.mkdtempSync(path.join(os.tmpdir(),'motet-picker-browser-'));
const fixture=html.replace(/<script\b[^>]*>[\s\S]*?<\/script>/g,'').replace(/<link\b[^>]*>/g,'').replace('<head>','<head><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src \'unsafe-inline\'; style-src \'unsafe-inline\'; img-src data:">');
const scenarios=[['desktop',1440,900,'neutral',''],['desktop-effort',1440,900,'neutral','effort'],['desktop-more',1440,900,'neutral','more'],['desktop-api',1440,900,'neutral','api'],['desktop-stopped',1440,900,'neutral','stopped'],['desktop-starting',1440,900,'neutral','starting'],['desktop-gone',1440,900,'neutral','gone'],['phone',390,844,'neutral',''],['phone-stopped',390,844,'neutral','stopped'],['phone-effort',360,800,'neutral','effort'],['dark',1440,900,'original','effort']];
let count=0;
for(const [name,width,height,theme,mode]of scenarios){
 const value=catalog();if(mode==='stopped')Object.assign(value.sources.north,{state:'cant_run',reason:'out of allowance until 3:00 PM'});if(mode==='starting')value.sources.north.state='starting';
 if(mode==='gone'){value.sources.north.models.shift();value.sources.north.state='no_longer_offered';value.choice.effort_label='Deep';}
 const setup=`
 const $=s=>document.querySelector(s),txt=(n,v)=>n.textContent=v,WORKSPACE=true,DEMO=false,KEY='fictional-owner',locked=false,claiming=false,OFUI={recipient:'watch',epoch:1,docked:false,scope:'room'},WSO={active:false},ofEl=$('#officer');
 function cuTarget(){return null}function cuChooserClose(){}function ofContextPaint(){}function ofSnapshot(){return {history:{scope:'room'},context:{scope:'room'}}}function ofSave(){}function ofShow(){}function ofAdd(){}function cuTurnMeta(){return {}}const OF={turns:[]},OFE={eraseEpoch:0};
 window.fetch=()=>{throw Error('Offline fixture: no requests')};
 ${block}
 ${bindings}
 const report=value=>{const doc=parent.document,out=doc.createElement('pre');out.id='picker-test-result';out.textContent=JSON.stringify(value);out.hidden=true;doc.body.append(out)};
 try{
 document.documentElement.className='workspace';document.documentElement.dataset.theme=${JSON.stringify(theme)};
 ofEl.classList.remove('fold');ofEl.dataset.workspaceComposer=innerWidth<600?'narrow':'desktop';
 Object.assign(ofEl.style,{position:'fixed',left:'50%',transform:'translateX(-50%)',bottom:'20px',width:'min(720px, calc(100vw - 24px))',maxWidth:'none'});
 $('#ofRow').insertBefore($('#ofModelPicker'),$('#ofSend'));$('#ofB').style.display='none';$('#ofTools').style.display='none';$('#ofContext').style.display='none';$('#ofAddress').style.display='none';$('#ofIn').placeholder='Ask Motet about the stage…';
 officerModelContext();officerModelApply(${JSON.stringify(apiCatalog())});OENGINE.attempted=true;OENGINE.view=${JSON.stringify(value)};
 $('#ofModelMenu').hidden=false;officerModelPaint();if(${JSON.stringify(mode)}==='stopped'){$('#ofIn').placeholder='Motet has stopped';$('#ofSend').disabled=true;ofEl.dataset.engineStopped='true';}
 const mode=${JSON.stringify(mode)};
 if(['effort','api','more'].includes(mode)){
   const branch=$('[data-picker-key="'+mode+'"]');
   for(const type of ['pointerdown','pointerup'])branch.dispatchEvent(new PointerEvent(type,{bubbles:true,pointerType:'mouse'}));
   branch.dispatchEvent(new MouseEvent('click',{bubbles:true,cancelable:true,detail:1}));
   if($('#ofModelMenu').hidden||OENGINE.submenu!==mode)throw Error('The submenu did not open');
 }
 clearTimeout(OENGINE.timer);
 const box=n=>{const r=n.getBoundingClientRect();return {left:r.left,right:r.right,top:r.top,bottom:r.bottom,width:r.width,height:r.height}},menu=$('#ofModelMenu'),fly=$('#ofModelFlyout'),row=menu.querySelector('.of-model-row'),style=getComputedStyle(row),picked=menu.querySelector('[aria-pressed=true]');
 const data={width:innerWidth,height:innerHeight,menu:box(menu),fly:fly.hidden?null:box(fly),row:box(row),color:style.color,background:getComputedStyle(menu).backgroundColor,font:style.fontSize,padding:style.padding,selectedBackground:picked?getComputedStyle(picked).backgroundColor:null,phoneBack:!!menu.querySelector('.of-model-back'),reason:menu.querySelector('.of-model-reason')?box(menu.querySelector('.of-model-reason')):null,reasonScroll:menu.querySelector('.of-model-reason')?.scrollWidth,button:$('#ofModelButton').textContent,overflow:menu.scrollWidth>menu.clientWidth+1&&fly.hidden};
 const dot=$('#ofModelButton .of-model-dot'),retry=menu.querySelector('.of-model-retry'),back=menu.querySelector('.of-model-back .of-model-key');
 if(dot)data.dot={width:box(dot).width,gap:getComputedStyle(dot).marginRight};
 if(retry)data.underline=getComputedStyle(retry).textDecorationColor;
 if(back)data.backColor=getComputedStyle(back).color;
 data.effort=menu.querySelector('[data-picker-key="effort"] .of-model-value')?.textContent;
 report(data);
 }catch(e){report({error:e.stack});}
 `;
 const file=path.join(dir,name+'.html'),shot=path.join(dir,name+'.png'),page=fixture.replace('</body>','<script>'+setup+'</script></body>');
 // Chromium clamps top-level windows to 500px. A fixed-width frame gives both
 // JavaScript and CSS the exact phone viewport, including media queries.
 const framed=page.replaceAll('&','&amp;').replaceAll('"','&quot;').replaceAll('<','&lt;').replaceAll('>','&gt;');
 fs.writeFileSync(file,width<600?`<!doctype html><body style="margin:0"><iframe style="display:block;border:0;width:${width}px;height:${height}px" srcdoc="${framed}"></iframe></body>`:page);
 const args=['--headless','--no-sandbox','--disable-gpu','--disable-crash-reporter','--disable-breakpad','--no-first-run','--no-default-browser-check','--disable-background-networking','--disable-component-update','--disable-sync','--disable-extensions','--disable-domain-reliability','--host-resolver-rules=MAP * ~NOTFOUND','--disable-features=MediaRouter,OptimizationHints','--user-data-dir='+path.join(dir,'profile-'+name),'--window-size='+Math.max(500,width)+','+height,'--force-device-scale-factor=1','--screenshot='+shot,'--dump-dom','file://'+file];
 const result=spawnSync(chrome,args,{encoding:'utf8',timeout:25000,maxBuffer:5*1024*1024});if(result.error)throw result.error;if(result.status!==0)console.error('Offline fixture: '+file);assert.equal(result.status,0,'Chromium stopped: '+result.signal+' '+result.stderr.slice(-1000));const raw=result.stdout.match(/<pre id="picker-test-result"[^>]*>(.*?)<\/pre>/s)?.[1];assert(raw,'browser result missing: '+result.stderr.slice(-1000));const data=JSON.parse(raw.replaceAll('&quot;','"').replaceAll('&amp;','&').replaceAll('&lt;','<').replaceAll('&gt;','>'));assert(!data.error,data.error);
 assert.equal(data.width,width,name+' viewport width');assert.equal(data.menu.width,280,name+' menu width');assert(data.menu.left>=20&&data.menu.right<=data.width-20,name+' fits horizontally '+JSON.stringify(data));assert(data.menu.top>=0&&data.menu.bottom<=data.height,name+' fits vertically');assert.equal(data.row.height,34,name+' measured row');assert.equal(data.font,'14px');assert.equal(data.padding,'7px 10px');assert.equal(data.selectedBackground,mode==='gone'?null:'rgba(0, 0, 0, 0)');assert.equal(data.overflow,false);
 if(data.fly){assert(data.fly.left>=0&&data.fly.right<=data.width,name+' flyout fits');assert.equal(data.fly.width,176);}if(name==='phone-effort')assert(data.phoneBack);if(data.reason)assert(data.reasonScroll<=data.reason.width+1,name+' reason fits');if(theme==='original'){assert.equal(data.background,'rgb(27, 31, 39)');assert.equal(data.color,'rgb(232, 233, 236)');}else assert.equal(data.color,'rgb(28, 27, 25)');
 if(mode==='stopped'||mode==='gone')assert.deepEqual(data.dot,{width:7,gap:'7px'});
 if(mode==='stopped'){assert.equal(data.button,'Orbit can’t run');assert.equal(data.underline,'rgb(201, 198, 190)');}
 if(mode==='gone'){assert.equal(data.button,'Orbit no longer offered');assert.equal(data.effort,'Deep');}
 if(name==='phone-effort')assert.equal(data.backColor,'rgb(102, 99, 93)');
 count++;console.log('ok browser '+name+' '+JSON.stringify(data));
}
console.log(`Engine picker browser: ${count} scenarios passed. Screenshots: ${dir}`);
