import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
const listeners={},calls=[],user={id:'fixture-owner',role:'hrpp'};
class FormDataFixture{constructor(form){this.entries=Object.entries(form.values);}*[Symbol.iterator](){yield* this.entries;}getAll(key){return this.entries.filter(([k])=>k===key).flatMap(([,v])=>v);}}
const context=vm.createContext({console,URLSearchParams,FormData:FormDataFixture,currentUser:user,TODAY:'2026-11-05',page:'hrpp',isAdmin:()=>false,document:{addEventListener:(event,fn)=>listeners[event]=fn,querySelectorAll:()=>[],getElementById:()=>({open:false})},api:async(url,data)=>{calls.push({url,data});return{owner:{id:user.id},revision:calls.length,board:{tasks:[]}};},closeModal(){},render(){},toast(message){throw Error(message);}});
vm.runInContext(fs.readFileSync(new URL('../public/hrpp.js',import.meta.url),'utf8'),context);
vm.runInContext('hrOwner=currentUser.id;hrDate=TODAY;hrData={revision:0};',context);
const submit=async(formId,values)=>{let prevented=false;await listeners.submit({target:{id:{name:'id',value:values.id||''},getAttribute:()=>formId,values},preventDefault(){prevented=true;}});assert.equal(prevented,true);return calls.at(-1).data;};
let value=await submit('hrTaskForm',{id:'',title:'Проверка онбординга',estimate:'60',date:'2026-11-05',unplanned:'yes'});assert.equal(value.action,'task');assert.equal(value.value.unplanned,true);assert.equal(value.ownerId,user.id);
value=await submit('hrMoveForm',{id:'task-1',date:'2026-11-06'});assert.equal(value.action,'move');assert.equal(value.value.id,'task-1');
value=await submit('hrRoutineForm',{id:'',title:'Сверка',minutes:'15',weekday:['1','5'],active:'yes'});assert.deepEqual(Array.from(value.value.weekdays),[1,5]);assert.equal(value.value.minutes,15);
value=await submit('hrTemplateForm',{id:'',title:'Шаблон',estimate:'90',active:'no'});assert.equal(value.value.estimate,90);assert.equal(value.value.active,false);
value=await submit('hrSettingsForm',{dayHours:'7.5',bufferMinutes:'60',start:'10:00'});assert.equal(value.value.dayMinutes,450);assert.equal(value.value.bufferMinutes,60);assert.equal(calls.length,5);
assert.ok(calls.every(c=>c.url.includes('ownerId=fixture-owner')));
user.role='hrbp';assert.equal(vm.runInContext('canHrpp()',context),true);assert.equal(vm.runInContext('roleLabel(currentUser.role)',context),'HR BP');assert.equal(vm.runInContext('hasRecruitment()',context),false);
console.log('HR PP task, move, routine, template and settings forms submit despite a named id field.');
