#!/usr/bin/env node
'use strict';
/* Offline Chromium check using the real page markup, cascade and picker code.
   CHROME_BIN can point to a local Chromium. No Motet server or listening port. */
const assert=require('node:assert/strict'),fs=require('node:fs'),os=require('node:os'),path=require('node:path'),{spawn,spawnSync}=require('node:child_process');
const {html,block,bindings,catalog,apiCatalog}=require('./test_engine_picker.js');
const chrome=process.env.CHROME_BIN||'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
if(!fs.existsSync(chrome))throw Error('Set CHROME_BIN to an installed Chromium; this test never downloads one.');
const dir=fs.mkdtempSync(path.join(os.tmpdir(),'motet-picker-browser-'));
const fixture=html.replace(/<script\b[^>]*>[\s\S]*?<\/script>/g,'').replace(/<link\b[^>]*>/g,'').replace('<head>','<head><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src \'unsafe-inline\'; style-src \'unsafe-inline\'; img-src data:">');
const scenarios=[['desktop',1440,900,'neutral',''],['desktop-effort',1440,900,'neutral','effort'],['desktop-more',1440,900,'neutral','more'],['desktop-api',1440,900,'neutral','api'],['desktop-stopped',1440,900,'neutral','stopped'],['desktop-starting',1440,900,'neutral','starting'],['desktop-gone',1440,900,'neutral','gone'],['phone',390,844,'neutral',''],['phone-stopped',390,844,'neutral','stopped'],['phone-effort',360,800,'neutral','effort'],['dark',1440,900,'original','effort']];
let count=0,interactiveFixture;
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
 if(name==='desktop')interactiveFixture=args;
 const result=spawnSync(chrome,args,{encoding:'utf8',timeout:25000,maxBuffer:5*1024*1024});if(result.error)throw result.error;if(result.status!==0)console.error('Offline fixture: '+file);assert.equal(result.status,0,'Chromium stopped: '+result.signal+' '+result.stderr.slice(-1000));const raw=result.stdout.match(/<pre id="picker-test-result"[^>]*>(.*?)<\/pre>/s)?.[1];assert(raw,'browser result missing: '+result.stderr.slice(-1000));const data=JSON.parse(raw.replaceAll('&quot;','"').replaceAll('&amp;','&').replaceAll('&lt;','<').replaceAll('&gt;','>'));assert(!data.error,data.error);
 assert.equal(data.width,width,name+' viewport width');assert.equal(data.menu.width,280,name+' menu width');assert(data.menu.left>=20&&data.menu.right<=data.width-20,name+' fits horizontally '+JSON.stringify(data));assert(data.menu.top>=0&&data.menu.bottom<=data.height,name+' fits vertically');assert.equal(data.row.height,34,name+' measured row');assert.equal(data.font,'14px');assert.equal(data.padding,'7px 10px');assert.equal(data.selectedBackground,mode==='gone'?null:'rgba(0, 0, 0, 0)');assert.equal(data.overflow,false);
 if(data.fly){assert(data.fly.left>=0&&data.fly.right<=data.width,name+' flyout fits');assert.equal(data.fly.width,176);}if(name==='phone-effort')assert(data.phoneBack);if(data.reason)assert(data.reasonScroll<=data.reason.width+1,name+' reason fits');if(theme==='original'){assert.equal(data.background,'rgb(27, 31, 39)');assert.equal(data.color,'rgb(232, 233, 236)');}else assert.equal(data.color,'rgb(28, 27, 25)');
 if(mode==='stopped'||mode==='gone')assert.deepEqual(data.dot,{width:7,gap:'7px'});
 if(mode==='stopped'){assert.equal(data.button,'Orbit can’t run');assert.equal(data.underline,'rgb(201, 198, 190)');}
 if(mode==='gone'){assert.equal(data.button,'Orbit no longer offered');assert.equal(data.effort,'Deep');}
 if(name==='phone-effort')assert.equal(data.backColor,'rgb(102, 99, 93)');
 count++;console.log('ok browser '+name+' '+JSON.stringify(data));
}
{
 // Page load in Workspace: #officer keeps fold while the composer shows Motet, and nobody opens the menu.
 // The real startup caller, ofContextPaint(), makes the read; its unrelated page helpers are fictional stubs.
 const contextPaint=html.slice(html.indexOf('function ofContextPaint(){'),html.indexOf('\nfunction cuSelectRecipient('));
 const init=html.split('\n').find(line=>line.startsWith('function ofInit('));
 const name='desktop-load',setup=`
 const $=s=>document.querySelector(s),txt=(n,v)=>n.textContent=v,WORKSPACE=true,DEMO=false,KEY='fictional-owner',keyChecked='fictional-owner',locked=false,claiming=false,OFUI={recipient:'watch',epoch:1,docked:false,scope:'room'},WSO={active:true},ofEl=$('#officer'),requests=[],labels=[];
 function cuTarget(){return null}function cuChooserClose(){}function ofSnapshot(){return {history:{scope:'room'},context:{scope:'room'}}}function ofSave(){}function ofShow(){}function ofAdd(){}function cuTurnMeta(){return {}}const OF={turns:[],busy:false,loaded:false},OFE={eraseEpoch:0},restored=[];
 function ofLoad(){restored.push('ofLoad')}function ofMessageLoad(){restored.push('ofMessageLoad')}
 ${init}
 function cuCapabilityRefresh(){}function cuSources(){}function cuClaudeSetupPaint(){}function cuChooserPaint(){}function ofProgressPaint(){}function cuPaint(){}function ofCurrent(){return {history:{scope:'room'}}}function cuSendReason(){return ''}function ofLabel(){return ''}const A={},CU={busy:new Set()},ofIn=$('#ofIn'),focus=null;
 ${contextPaint}
 function workspaceLiveDocumentsModelDisplay(){return {selected:'@automatic',label:'Auto',file:false}}
 window.fetch=url=>{requests.push(url);if(url!=='/officer/engines')return Promise.reject(Error('Offline fixture: no other requests'));return Promise.resolve(new Response(JSON.stringify(${JSON.stringify(catalog())})))};
 ${block}
 ${bindings}
 const report=value=>{const out=document.createElement('pre');out.id='picker-test-result';out.textContent=JSON.stringify(value);out.hidden=true;document.body.append(out)};
 (async()=>{try{
 document.documentElement.className='workspace';ofEl.classList.add('fold');ofEl.dataset.workspaceComposer='desktop';
 officerModelContext();officerModelPaint();labels.push($('#ofModelButton').textContent);
 ofContextPaint();for(let i=0;i<50&&(OENGINE.loading||!OENGINE.view);i++)await new Promise(r=>setTimeout(r,0));labels.push($('#ofModelButton').textContent);
 ofContextPaint();await new Promise(r=>setTimeout(r,0));
 report({labels,requests,menuHidden:$('#ofModelMenu').hidden,folded:ofEl.classList.contains('fold'),attempted:OENGINE.attempted,polling:OENGINE.timer!==null,restored});
 }catch(e){report({error:e.stack});}})();
 `;
 const file=path.join(dir,name+'.html');fs.writeFileSync(file,fixture.replace('</body>','<script>'+setup+'</script></body>'));
 const args=['--headless','--no-sandbox','--disable-gpu','--disable-crash-reporter','--disable-breakpad','--no-first-run','--no-default-browser-check','--disable-background-networking','--disable-component-update','--disable-sync','--disable-extensions','--disable-domain-reliability','--host-resolver-rules=MAP * ~NOTFOUND','--disable-features=MediaRouter,OptimizationHints','--user-data-dir='+path.join(dir,'profile-'+name),'--window-size=1440,900','--force-device-scale-factor=1','--virtual-time-budget=2000','--dump-dom','file://'+file];
 const result=spawnSync(chrome,args,{encoding:'utf8',timeout:25000,maxBuffer:5*1024*1024});if(result.error)throw result.error;assert.equal(result.status,0,'Chromium stopped: '+result.signal+' '+result.stderr.slice(-1000));
 const raw=result.stdout.match(/<pre id="picker-test-result"[^>]*>(.*?)<\/pre>/s)?.[1];assert(raw,'browser load result missing: '+result.stderr.slice(-1000));const data=JSON.parse(raw.replaceAll('&quot;','"').replaceAll('&amp;','&').replaceAll('&lt;','<').replaceAll('&gt;','>'));assert(!data.error,data.error);
 assert.notEqual(data.labels[0],'Auto','the API name never stands in before the saved choice is read');
 assert.deepEqual(data.requests,['/officer/engines'],'the load path reads the saved choice once, without a click, as the docked box does');
 assert.equal(data.labels[1],'Orbit Deep','the button reads the picked plan model');
 assert.equal(data.menuHidden,true);assert.equal(data.folded,true);assert.equal(data.attempted,true);assert.equal(data.polling,false,'a running plan schedules no polling, as in the docked box');assert.deepEqual(data.restored,['ofLoad','ofMessageLoad'],'startup goes through ofInit once, as the docked box does');
 count++;console.log('ok browser '+name+' '+JSON.stringify(data));
}
const wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function realPointer(args){
 const browser=spawn(chrome,[...args.filter(arg=>!arg.startsWith('--screenshot')&&arg!=='--dump-dom'),
   '--remote-debugging-pipe','--blink-settings=primaryPointerType=4,availablePointerTypes=4,primaryHoverType=2,availableHoverTypes=2'
 ],{stdio:['ignore','ignore','pipe','pipe','pipe']});
 let serial=0,buffer='',stderr='';
 const pending=new Map(),timeout=setTimeout(()=>browser.kill(),20000);
 browser.stderr.on('data',chunk=>{stderr+=chunk});
 browser.on('error',error=>{for(const job of pending.values())job.reject(error);pending.clear()});
 const closed=new Promise(resolve=>browser.once('close',()=>{
   for(const job of pending.values())job.reject(Error('Chromium closed: '+stderr.slice(-1000)));
   pending.clear();resolve();
 }));
 browser.stdio[3].on('error',()=>{}); // A failed launch also closes the command pipe.
 browser.stdio[4].setEncoding('utf8').on('data',chunk=>{
   buffer+=chunk;
   const messages=buffer.split('\0');buffer=messages.pop();
   for(const raw of messages){
     const {id,result,error}=JSON.parse(raw),job=pending.get(id);
     if(!job)continue;
     pending.delete(id);
     if(error)job.reject(Error(error.message));else job.resolve(result);
   }
 });
 const send=(method,params={},sessionId)=>new Promise((resolve,reject)=>{
   const id=++serial;
   pending.set(id,{resolve,reject});
   browser.stdio[3].write(JSON.stringify({id,method,params,sessionId})+'\0');
 });
 try{
   let target;
   for(let i=0;i<100&&!target;i++){
     const {targetInfos}=await send('Target.getTargets');
     target=targetInfos.find(info=>info.type==='page');
     if(!target)await wait(30);
   }
   assert(target,'Chromium launched an existing page');
   const {sessionId}=await send('Target.attachToTarget',{targetId:target.targetId,flatten:true});
   const page=(method,params)=>send(method,params,sessionId);
   await page('Page.bringToFront');
   await page('Emulation.setTouchEmulationEnabled',{enabled:false});
   await page('Emulation.setEmulatedMedia',{features:[
     {name:'pointer',value:'fine'},{name:'hover',value:'hover'}
   ]});
   const read=async expression=>{
     const r=await page('Runtime.evaluate',{expression,returnByValue:true});
     assert(!r.exceptionDetails,r.exceptionDetails?.exception?.description);
     return r.result.value;
   };
   const find=key=>'document.querySelector('+JSON.stringify('[data-picker-key="'+key+'"]')+')';
   const move=(x,y)=>page('Input.dispatchMouseEvent',{type:'mouseMoved',pointerType:'mouse',x,y});
   const box=async key=>read(`(()=>{const r=${find(key)}.getBoundingClientRect();return {left:r.left,top:r.top,right:r.right,bottom:r.bottom}})()`);
   const point=async key=>{const {left,right,top,bottom}=await box(key);return [(left+right)/2,(top+bottom)/2]};
   const key=async (name,code)=>{
     // Enter must carry its text, as a real key press does, or Chrome never activates the focused button.
     await page('Input.dispatchKeyEvent',name==='Enter'
       ?{type:'keyDown',key:name,code:name,windowsVirtualKeyCode:code,text:'\r',unmodifiedText:'\r'}
       :{type:'rawKeyDown',key:name,code:name,windowsVirtualKeyCode:code});
     await page('Input.dispatchKeyEvent',{type:'keyUp',key:name,code:name,windowsVirtualKeyCode:code});
   };
   const sub=()=>read('OENGINE.submenu');
   const flyVisible="(()=>{const fly=document.querySelector('#ofModelFlyout');return !fly.hidden&&fly.getBoundingClientRect().height>0&&getComputedStyle(fly).visibility==='visible'})()";
   const visible=()=>read(flyVisible);
   const hit=(x,y)=>read(`document.elementFromPoint(${x},${y})?.closest('[data-picker-key]')?.dataset.pickerKey`);
   const click=async ([x,y])=>{
     for(const type of ['mousePressed','mouseReleased']){
       await page('Input.dispatchMouseEvent',{type,pointerType:'mouse',x,y,button:'left',clickCount:1});
     }
   };
   const ready="!!document.getElementById('picker-test-result')";
   for(let i=0;i<100&&!await read(ready);i++)await wait(30);
   assert(await read(ready),'the existing page loaded the picker fixture');
   assert(await read("matchMedia('(pointer: fine) and (hover: hover)').matches"),'Chrome exposes a fine hovering pointer');
   await move(5,5);
   let previous='';
   for(const branch of ['effort','more','api']){
     const position=await point(branch);
     assert.equal(await hit(...position),branch,'pointer coordinates hit '+branch);
     await move(...position);
     assert.equal(await sub(),previous,'hover waits before opening or switching');
     for(let i=0;i<20&&await sub()!==branch;i++)await wait(25);
     assert.equal(await sub(),branch,'resting the mouse opens '+branch);
     assert(await visible(),branch+' is visible');
     assert(await read("!document.querySelector('#ofModelPicker button:focus-visible')"));
     previous=branch;
   }
   const api=await point('api');
   await read(`window.pickerClickSamples=[];window.pickerClickFrame=requestAnimationFrame(function sample(){
     window.pickerClickSamples.push(${flyVisible}&&OENGINE.submenu==='api');
     window.pickerClickFrame=requestAnimationFrame(sample);
   });true`);
   await click(api);
   await wait(300);
   const samples=await read('cancelAnimationFrame(window.pickerClickFrame);window.pickerClickSamples');
   assert(samples.length>=5&&samples.every(Boolean),'clicking the hover-open row keeps its side list visible on every sampled frame');
   const menu=await read("document.querySelector('#ofModelMenu').getBoundingClientRect().toJSON()");
   const fly=await read("document.querySelector('#ofModelFlyout').getBoundingClientRect().toJSON()");
   const edge=fly.left>menu.right?menu.right:menu.left;
   const gap=fly.left>menu.right?fly.left-menu.right:menu.left-fly.right;
   assert(Math.abs(gap-5)<=1,'flyout retains the 5 px offset');
   await move(edge+(fly.left>menu.right?2:-2),fly.bottom-12);
   await wait(50);
   assert.equal(await sub(),'api','leaving the menu starts a grace period');
   await move(...await point('api:api2'));
   await wait(230);
   assert.equal(await sub(),'api','the flyout survives crossing the gap');
   await move(5,5);
   await wait(230);
   assert.equal(await sub(),'','leaving both menus closes the side list');
   await move(...await point('more'));
   await wait(230);
   assert.equal(await sub(),'more');
   const moreFly=await read("document.querySelector('#ofModelFlyout').getBoundingClientRect().toJSON()");
   const towardsFly=moreFly.left>menu.right?1:-1;
   const gutter=(towardsFly===1?menu.right:menu.left)-towardsFly*3;
   const [,moreY]=await point('more'),[plainX,plainY]=await point('south:s2');
   const [firstX,firstY]=await point('north:n3');
   await move(gutter,moreY);
   await move(gutter,plainY);
   assert.equal(await hit(plainX,plainY),'south:s2');
   await move(plainX,plainY);
   for(let step=1;step<=12;step++){
     const t=step/12;
     await move(plainX+(gutter-plainX)*t,plainY+(firstY-plainY)*t);
     await wait(110);
     assert(await visible(),'a slow diagonal across plain lines keeps More models visible');
     assert.equal(await sub(),'more');
   }
   assert.equal(await hit(firstX,firstY),'north:n3');
   await move(firstX,firstY);
   await wait(230);
   assert.equal(await sub(),'more','the pointer reaches the first More models line');
   await move(5,5);
   await wait(230);
   await key('Tab',9);
   const assertFocus=async row=>{
     const state=await read(`(()=>{const row=${find(row)},style=getComputedStyle(row);return {
       active:row===document.activeElement&&row.matches(':focus-visible'),background:style.backgroundColor,outline:style.outlineStyle
     }})()`);
     assert.deepEqual(state,{active:true,background:'rgb(241, 239, 234)',outline:'none'},row+' uses the hover treatment for keyboard focus');
   };
   await read(`${find('north:n1')}.focus()`);
   await assertFocus('north:n1');
   await read(`${find('effort')}.focus()`);
   await assertFocus('effort');
   await move(...await point('more'));
   await wait(230);
   assert.equal(await sub(),'more');
   assert.equal(await read('document.activeElement.dataset.pickerKey'),'effort','hover repaint preserves keyboard focus');
   await key('ArrowRight',39);
   assert.equal(await sub(),'effort');
   await assertFocus('effort:gentle');
   await key('ArrowLeft',37);
   assert.equal(await sub(),'');
   await key('Enter',13);
   assert.equal(await sub(),'effort');
   await key('Escape',27);
   assert.equal(await sub(),'');
   await key('Enter',13);
   await read(`window.fetch=(url,options)=>{
     if(url!=='/officer/engines/choice')return Promise.reject(Error('Offline fixture: no readback'));
     return new Promise(resolve=>{window.acceptPickerChoice=()=>{
       const value=structuredClone(OENGINE.view);
       value.choice.effort=JSON.parse(options.body).effort;
       resolve(new Response(JSON.stringify(value)));
     }});
   }; true`);
   const option=await point('effort:gentle');
   await move(...option);
   await click(option);
   const menusClosed="document.querySelector('#ofModelMenu').hidden && document.querySelector('#ofModelFlyout').hidden";
   assert.equal(await read(menusClosed),false,'a pending pick keeps the menus open');
   assert(await read('typeof window.acceptPickerChoice==="function"'),'the pointer submitted the pick');
   await read('window.acceptPickerChoice()');
   for(let i=0;i<50&&!await read(menusClosed);i++)await wait(20);
   assert(await read(menusClosed),'accepting the pick closes both menus');
 }finally{
   browser.kill();await closed;clearTimeout(timeout);
 }
}
realPointer(interactiveFixture).then(()=>{
 count++;
 console.log('ok browser desktop native pointer and keyboard');
 console.log(`Engine picker browser: ${count} scenarios passed. Screenshots: ${dir}`);
}).catch(error=>{console.error(error);process.exitCode=1});
