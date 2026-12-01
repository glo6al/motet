'use strict';
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const html=fs.readFileSync(require('node:path').join(__dirname,'../src/web/index.html'),'utf8');
const show=html.slice(html.indexOf('function ofShow('),html.indexOf('function ofDemoAnswer('));
const suggestion=html.slice(html.indexOf('function ofSuggestion('),html.indexOf('function ofShow('));
let passed=0;
for(const active of [true,false])for(const kind of ['dismiss','go_to','filter'])for(const mark of [undefined,false,true,'true']){
  let applied=0;const buttons=[];
  const ctx={OFUI:{epoch:1,recipient:'watch'},ofEl:{classList:{contains:()=>false}},ofOwnsFocus:()=>active,ofMayAct:()=>active,
    A:{'c:carl':{name:'Carl'}},focus:null,esc:String,ofAttributed:(c,h)=>h,ofParas:String,ofWarningMarkup:()=>'',ofReplyNotice(){},
    ofAdd:(c,h)=>{const b={};if(h.includes('class="suggestion"'))buttons.push(b);return {querySelector:()=>b,querySelectorAll:()=>[]}},
    ofAct:()=>{applied++;return [true,'applied']}};
  vm.runInNewContext(suggestion+show+';ofShow('+JSON.stringify({text:'Answer',actions:[{do:kind,agent:'c:carl',project:'',asked_for:mark}]})+',{epoch:1})',ctx);
  assert.equal(applied,active&&mark===true?1:0);
  if(!applied){assert.equal(buttons.length,1);buttons[0].onclick();assert.equal(applied,1);buttons[0].onclick();assert.equal(applied,1)}
  passed++;
}
console.log(`${passed} passed, 0 failed`);
