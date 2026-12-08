import assert from 'node:assert/strict';import {DatabaseSync} from 'node:sqlite';import fs from 'node:fs';
import seed from '../seed/state.json' with {type:'json'};
import {seal,loadHuntflow} from '../server/huntflow.mjs';
import {planSync,historyRange,prepareHistory,prepareSync,stepSync,previewSync,applySync,syncStatus} from '../server/huntflow-sync.mjs';
import {scopeState} from '../server/domain.mjs';
class D1{constructor(){this.raw=new DatabaseSync(':memory:');for(const f of fs.readdirSync(new URL('../drizzle/',import.meta.url)).filter(f=>f.endsWith('.sql')))this.raw.exec(fs.readFileSync(new URL('../drizzle/'+f,import.meta.url),'utf8'));}prepare(sql){const db=this;let args=[];return{bind(...v){args=v;return this;},async first(){return db.raw.prepare(sql).get(...args)||null;},async all(){return{results:db.raw.prepare(sql).all(...args)};},async run(){const r=db.raw.prepare(sql).run(...args);return{meta:{changes:Number(r.changes)}};}};}}
let n=0;const eq=(a,b)=>{assert.deepEqual(a,b);n++;};
eq(historyRange('2026-07','2026-10').rangeEnd,'2026-10-31');eq(historyRange('2024-02','2024-02').rangeEnd,'2024-02-29');
for(const args of [['2026-13','2026-10'],['2026-10','2026-07'],['2099-01','2099-02']]){assert.throws(()=>historyRange(...args),e=>e.status===400);n++;}
const db=new D1(),pepper='disposable-history-fixture-key-1234567890',user={id:'administrator'};
db.raw.prepare('INSERT INTO accounts (id,email,name,role,status,password_hash,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)').run(user.id,'admin@example.test','Admin','admin','active','fixture-only',1,1);
const state=structuredClone(seed),mapping={remoteId:101,localId:'VAC-007',owner:'Фёдор'};
state.syncInfo={date:'2026-11-04',linkedJobIds:['VAC-007']};state.stageTracking={provider:'Хантфлоу',since:'2026-11-04',until:'2026-11-04T20:00:00Z',stages:[],events:[{id:'HF-E-77-50',sourceId:50,candidateId:123,candidate:'Fixture',jobId:'VAC-007',owner:'Фёдор',date:'2026-11-04',at:'2026-11-04T10:00:00+03:00',stageId:2,fromStageId:1,type:'STATUS'}]};
const originals=JSON.stringify({offers:state.offers,diary:state.diary,jobs:state.jobs,syncInfo:state.syncInfo});
db.raw.prepare('INSERT INTO workspace (id,payload,version,updated_at) VALUES (?,?,?,?)').run('main',JSON.stringify(state),1,1);
const names=['Отправлено письмо','Интервью с HR','Оценка заказчиком','Выставлен оффер','Оффер принят','Вышел на работу','Отказ'];
const rules={touch:1,hr:2,customer:3,offered:4,accepted:5,actual:6,rejected:7,manualTrial:true};
db.raw.prepare('INSERT INTO workspace (id,payload,version,updated_at) VALUES (?,?,?,?)').run('integration:huntflow',seal({accountId:77,region:'ru',accountName:'Fixture',accessToken:'disposable',refreshToken:'disposable',mappings:[mapping],preview:[{id:101}],sync:{rules,since:'2026-11-04',autoApplyApproved:true,managedCells:{},managedOffers:{}}},pepper),1,1);
const events=[{id:1,type:'VACANCY-ADD',vacancy:101,status:1,created:'2026-07-01T09:00:00+03:00'},{id:2,type:'STATUS',vacancy:101,status:1,created:'2026-07-01T09:00:00+03:00'},{id:3,type:'STATUS',vacancy:101,status:2,created:'2026-09-01T09:00:00+03:00'},{id:4,type:'STATUS',vacancy:101,status:4,created:'2026-10-01T09:00:00+03:00'},{id:5,type:'STATUS',vacancy:101,status:6,created:'2026-10-02T09:00:00+03:00',employment_date:'2026-10-02'},{id:50,type:'STATUS',vacancy:101,status:2,created:'2026-11-04T10:00:00+03:00'}];
const oldFetch=globalThis.fetch;globalThis.fetch=async url=>{
 if(url.includes('/vacancies?'))return Response.json({items:[{id:101,position:'Fixture Фёдор',state:'OPEN'}]});
 if(url.endsWith('/vacancies/statuses'))return Response.json({items:names.map((name,i)=>({id:i+1,name,type:'user'}))});
 if(url.includes('/applicants?'))return Response.json({total_pages:1,items:[{id:123,last_name:'Fixture',created:'2026-07-01T09:00:00+03:00',links:[{vacancy:101,updated:'2026-11-04T10:00:00+03:00'}]}]});
 if(url.includes('/logs?'))return Response.json({total_pages:1,items:events});throw Error('Unexpected URL');
};
const snapshot=()=>JSON.parse(db.raw.prepare('SELECT payload FROM workspace WHERE id=?').get('main').payload);
try{
 let job=await prepareHistory(db,pepper,{fromMonth:'2026-07',toMonth:'2026-10'});eq(job.job.mode,'history');eq(job.since,'2026-11-04');
 const repeated=await prepareHistory(db,pepper,{fromMonth:'2026-07',toMonth:'2026-10'});eq(repeated.job.id,job.job.id);
 await assert.rejects(prepareHistory(db,pepper,{fromMonth:'2026-08',toMonth:'2026-10'}),e=>e.status===409);n++;
 while(job.job.status==='running')job=await stepSync(db,pepper,job.job.id);
 const preview=await previewSync(db,pepper,job.job.id);eq(preview.summary.historyOnly,true);eq(preview.summary.newStageEvents,4);eq(preview.summary.unattributed,1);eq(preview.summary.newOffers,0);eq(preview.summary.updatedOffers,0);eq(preview.summary.newDiary,0);
 await applySync(db,pepper,user,job.job.id,false);const stored=snapshot();
 eq(JSON.stringify({offers:stored.offers,diary:stored.diary,jobs:stored.jobs,syncInfo:stored.syncInfo}),originals);
 eq(stored.stageTracking.events.length,5);eq(stored.stageTracking.events.find(e=>e.sourceId===2).owner,'');eq(stored.stageTracking.events.find(e=>e.sourceId===3).owner,'Фёдор');eq(stored.stageTracking.until,state.stageTracking.until);eq(stored.stageTracking.ranges.length,2);
 eq(scopeState(stored,{role:'recruiter',status:'active',recruiter:'Фёдор'}).stageTracking.events.some(e=>!e.owner),false);
 await applySync(db,pepper,user,job.job.id,false);eq(snapshot().stageTracking.events.length,5);eq((await syncStatus(db,pepper)).stageHistory.since,'2026-07-01');
 const beforeChange=await loadHuntflow(db,pepper),changedOwner=structuredClone(stored);changedOwner.jobs.find(j=>j.id==='VAC-007').owner='Ольга';eq(planSync(changedOwner,beforeChange.config,[]).warnings.length,1);eq(beforeChange.config.sync.since,'2026-11-04');const daily=await prepareSync(db,pepper);eq(daily.job.mode,'daily');eq(daily.job.readSince,'2026-11-04');
}finally{globalThis.fetch=oldFetch;}
console.log(n+' history-only writes, date ranges, replay, unknown attribution and daily-sync preservation checks passed.');
