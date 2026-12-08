import assert from 'node:assert/strict';import {DatabaseSync} from 'node:sqlite';import fs from 'node:fs';
import seed from '../seed/state.json' with {type:'json'};
import {seal} from '../server/huntflow.mjs';
import {handleMcp} from '../server/mcp.mjs';
import {scopeState} from '../server/domain.mjs';
import {configureSync,prepareSync,stepSync,previewSync,applySync} from '../server/huntflow-sync.mjs';
class D1{constructor(){this.raw=new DatabaseSync(':memory:');for(const f of fs.readdirSync(new URL('../drizzle/',import.meta.url)).filter(f=>f.endsWith('.sql')))this.raw.exec(fs.readFileSync(new URL('../drizzle/'+f,import.meta.url),'utf8'));}prepare(sql){const db=this;let args=[];return{bind(...values){args=values;return this;},async first(){return db.raw.prepare(sql).get(...args)||null;},async all(){return{results:db.raw.prepare(sql).all(...args)};},async run(){if(db.failMain&&sql.startsWith('UPDATE workspace SET payload=?,version=version+1')&&args[2]==='main'){db.failMain=false;return{meta:{changes:0}};}const r=db.raw.prepare(sql).run(...args);return{meta:{changes:Number(r.changes)}};}};}}
const db=new D1(),pepper='disposable-integration-pepper-123456789012',user={id:'administrator'};
db.raw.prepare('INSERT INTO accounts (id,email,name,role,status,password_hash,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)').run('administrator','admin@example.test','Admin','admin','active','fixture-only',1,1);
db.raw.prepare('INSERT INTO workspace (id,payload,version,updated_at) VALUES (?,?,?,?)').run('main',JSON.stringify(seed),1,1);
const config={region:'ru',accountId:77,accountName:'Fixture',accessToken:'disposable-access-token',refreshToken:'disposable-refresh-token',mappings:[{remoteId:101,localId:'VAC-007',owner:'Фёдор'}],preview:[{id:101,state:'OPEN'}]};
db.raw.prepare('INSERT INTO workspace (id,payload,version,updated_at) VALUES (?,?,?,?)').run('integration:huntflow',seal(config,pepper),1,1);
let n=0;const eq=(a,b)=>{assert.deepEqual(a,b);n++;};
const names=['Отправлено письмо','Интервью с HR','Оценка заказчиком','Выставлен оффер','Оффер принят','Вышел на работу','Отказ'];
let changed=false;
const candidate={id:999000111,first_name:'API',last_name:'Тестовый',created:'2026-11-04T09:00:00+03:00',links:[{vacancy:101,updated:'2026-11-04T15:00:00+03:00'}]};
const logs=[{id:10,type:'VACANCY-ADD',vacancy:101,status:100,created:candidate.created},...names.slice(0,6).map((_,i)=>({id:11+i,type:'STATUS',vacancy:101,status:i+1,created:'2026-11-04T'+String(10+i).padStart(2,'0')+':00:00+03:00',employment_date:i>=4?'2026-11-04':null}))];
const oldFetch=globalThis.fetch;
globalThis.fetch=async(url)=>{
 if(/\/vacancies\?/.test(url))return Response.json({items:[{id:101,position:'Fixture Фёдор',state:'OPEN'}]});
 if(url.endsWith('/vacancies/statuses'))return Response.json({items:names.map((name,i)=>({id:i+1,name,type:i===4?'hired':'user'}))});
 if(url.includes('/applicants?'))return Response.json({page:1,total_pages:1,items:[{...candidate,links:[{...candidate.links[0],updated:changed?'2026-11-04T16:00:00+03:00':candidate.links[0].updated}]}]});
 if(url.includes('/logs?'))return Response.json({total_pages:1,items:changed?[...logs,{id:20,type:'STATUS',vacancy:101,status:2,created:'2026-11-04T16:00:00+03:00'}]:logs});
 throw Error('Unexpected fixture URL');
};
const snapshot=()=>{const r=db.raw.prepare('SELECT payload,version FROM workspace WHERE id=?').get('main');return{data:JSON.parse(r.payload),version:r.version};};
try{
 const configured=await configureSync(db,pepper,user,{since:'2026-11-04',includeHr:true},{id:'cloud-owner',email:'owner@example.test'});eq(configured.configured,true);
 const mcp=async(identity,tool,args={})=>{const r=await handleMcp(new Request('https://seven.test/mcp',{method:'POST',headers:{'Content-Type':'application/json','oai-authenticated-user-id':identity,'oai-authenticated-user-email':'owner@example.test'},body:JSON.stringify({jsonrpc:'2.0',id:1,method:'tools/call',params:{name:tool,arguments:args}})}),{DB:db,AUTH_PEPPER:pepper});return r.json();};
 eq((await mcp('stranger','huntflow_sync_status')).result.isError,true);eq((await mcp('cloud-owner','huntflow_sync_status')).result.isError,false);
 let run=await prepareSync(db,pepper);eq(run.job.status,'running');const duplicate=await prepareSync(db,pepper);eq(duplicate.job.id,run.job.id);
 for(let i=0;run.job.status==='running'&&i<5;i++)run=await stepSync(db,pepper,run.job.id);eq(run.job.status,'ready');
 const preview=await previewSync(db,pepper,run.job.id);eq(preview.summary.newOffers,1);eq(preview.summary.newDiary,1);eq(snapshot().version,1);
 await assert.rejects(applySync(db,pepper,user,run.job.id,false),e=>e.status===403);n++;eq(snapshot().version,1);
 const applied=await applySync(db,pepper,user,run.job.id,true);eq(applied.autoApplyApproved,true);eq(applied.job.status,'done');eq(snapshot().version,2);
 const stored=snapshot().data,offer=stored.offers.find(o=>o.id.startsWith('HF-O-'));eq(offer.joined,'Да');eq(offer.trialResult,'');eq(stored.stageTracking.events.length,7);eq(scopeState(stored,{role:'recruiter',status:'active',recruiter:'Ольга'}).stageTracking.events.length,0);eq(offer.paid,0);eq(stored.diary.find(d=>d.id.startsWith('HF-D-')).values,[null,1,1,1,1]);
 eq(scopeState(stored,{role:'recruiter',status:'active',recruiter:'Ольга'}).syncInfo.linkedJobIds,[]);eq(scopeState(stored,{role:'recruiter',status:'active',recruiter:'Фёдор'}).syncInfo.linkedJobIds,['VAC-007']);
 await applySync(db,pepper,user,run.job.id,true);eq(snapshot().version,2);eq((await mcp('cloud-owner','huntflow_apply_update',{job_id:run.job.id})).result.isError,false);
 run=await prepareSync(db,pepper);while(run.job.status==='running')run=await stepSync(db,pepper,run.job.id);
 eq((await previewSync(db,pepper,run.job.id)).summary.updatedDiary,0);await applySync(db,pepper,user,run.job.id,false);const secondVersion=snapshot().version;eq(snapshot().data.stageTracking.events.length,7);
 changed=true;run=await prepareSync(db,pepper);while(run.job.status==='running')run=await stepSync(db,pepper,run.job.id);
 eq((await previewSync(db,pepper,run.job.id)).summary.updatedDiary,1);db.failMain=true;
 await assert.rejects(applySync(db,pepper,user,run.job.id,false),e=>e.status===409);n++;eq(snapshot().version,secondVersion);
 await applySync(db,pepper,user,run.job.id,false);eq(snapshot().version,secondVersion+1);eq(snapshot().data.diary.find(d=>d.id.startsWith('HF-D-')).values[3],2);
 eq(snapshot().data.offers.length,seed.offers.length+1);eq(snapshot().data.diary.length,seed.diary.length+1);
}finally{globalThis.fetch=oldFetch;}
console.log(n+' resumable sync, initial approval, atomic version check and repeat-run checks passed.');
