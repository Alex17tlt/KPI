import { DatabaseSync } from 'node:sqlite';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import assert from 'node:assert/strict';
import { handleApi } from '../server/api.mjs';
import { scopeState } from '../server/domain.mjs';
import initial from '../seed/state.json' with {type:'json'};

class D1 {
 constructor(){this.raw=new DatabaseSync(':memory:');for(const f of fs.readdirSync(new URL('../drizzle/',import.meta.url)).filter(f=>f.endsWith('.sql')).sort())this.raw.exec(fs.readFileSync(new URL('../drizzle/'+f,import.meta.url),'utf8'));}
 prepare(sql){const d=this;let args=[];return{bind(...values){args=values;return this},async first(){return d.raw.prepare(sql).get(...args)||null},async all(){return{results:d.raw.prepare(sql).all(...args)}},async run(){const r=d.raw.prepare(sql).run(...args);return{meta:{changes:Number(r.changes)}}}}}
 async batch(statements){this.raw.exec('BEGIN');try{const results=[];for(const s of statements)results.push(await s.run());this.raw.exec('COMMIT');return results}catch(error){this.raw.exec('ROLLBACK');throw error}}
}
const db=new D1(),token='a'.repeat(64),hash=x=>createHash('sha256').update(x).digest('hex');
const env={DB:db,AUTH_PEPPER:'disposable-test-pepper-only-1234567890',ADMIN_SETUP_TOKEN_HASH:hash(token),ADMIN_SETUP_EXPIRES:String(Date.now()+3600000)};
let checks=0;
async function call(path,body,session){const req=new Request('https://seven.test'+path,{method:body===undefined?'GET':'POST',headers:{...(body===undefined?{}:{'content-type':'application/json',origin:'https://seven.test'}),...(session?{cookie:session.cookie,'x-csrf-token':session.csrf}:{})},body:body===undefined?undefined:JSON.stringify(body)});const response=await handleApi(req,env),data=await response.json();return{response,status:response.status,data,session:{cookie:response.headers.get('set-cookie')?.split(';')[0],csrf:data.csrf}}}
const equal=(a,b)=>{assert.deepEqual(a,b);checks++};
equal((await call('/api/state')).status,401);
equal((await call('/api/accounts')).status,401);
equal((await call('/api/auth/setup-info',{token:'b'.repeat(64)})).status,403);
equal((await call('/api/auth/setup-info',{token})).data.email,'ainna.ceo@gmail.com');
const admin=await call('/api/auth/setup',{token,password:'Local Admin QA phrase 827'});
equal(admin.status,200);equal(admin.data.user.role,'admin');
assert.match(admin.response.headers.get('set-cookie'),/HttpOnly; SameSite=Strict; Path=\//);checks++;
assert.match(admin.response.headers.get('set-cookie'),/; Secure/);checks++;
equal((await call('/api/auth/setup',{token,password:'Another test phrase 827'})).status,409);
const state=await call('/api/state',undefined,admin.session);
equal(state.data.data.jobs.length,43);equal(state.data.data.offers.length,48);
const registration=await call('/api/auth/register',{name:'Тестовый рекрутер',email:'qa.recruiter@example.test',password:'Local Recruiter QA phrase 827',role:'admin',recruiter:'Фёдор'});
equal(registration.status,200);equal(registration.data.user.status,'pending');equal(registration.data.user.role,'recruiter');equal(registration.data.user.recruiter,'');
equal((await call('/api/state',undefined,registration.session)).status,403);
equal((await call('/api/accounts',undefined,registration.session)).status,403);
const account=registration.data.user.id;
equal((await call('/api/accounts/update',{id:account,role:'recruiter',status:'active',recruiter:'Фёдор'},registration.session)).status,403);
equal((await call('/api/accounts/update',{id:account,role:'recruiter',status:'active',recruiter:'Фёдор'},admin.session)).status,200);
const scoped=await call('/api/state',undefined,registration.session);
equal(scoped.status,200);equal(scoped.data.user.recruiter,'Фёдор');
equal(scoped.data.data.settings.team.map(t=>t.name),['Фёдор']);
equal(scoped.data.data.diary.every(d=>d.owner==='Фёдор'),true);
equal(scoped.data.data.offers.every(o=>o.owner==='Фёдор'||initial.jobs.some(j=>j.id===o.jobId&&j.owner==='Фёдор')),true);
equal(scoped.data.data.jobs.some(j=>j.owner==='Юрий'&&!scoped.data.data.offers.some(o=>o.owner==='Фёдор'&&o.jobId===j.id)),false);
const foreign=initial.jobs.find(j=>j.owner==='Юрий');
equal((await call('/api/state',{revision:scoped.data.revision,operations:[{collection:'jobs',id:foreign.id,value:{...foreign,title:'Чужая запись'}}]},registration.session)).status,403);
equal((await call('/api/state',{revision:scoped.data.revision,operations:[{collection:'settings',value:initial.settings}]},registration.session)).status,403);
equal((await call('/api/source',undefined,registration.session)).status,403);
equal((await call('/api/accounts',undefined,registration.session)).status,403);
equal((await call('/api/state',{revision:scoped.data.revision,operations:[{collection:'jobs',id:scoped.data.data.jobs.find(j=>j.owner==='Фёдор').id,delete:true}]},registration.session)).status,403);
const diary=scoped.data.data.diary.find(d=>d.values[0]!==null),updated={...diary,note:'QA сохранение'};
const write=await call('/api/state',{revision:scoped.data.revision,operations:[{collection:'diary',id:diary.id,value:updated}]},registration.session);
equal(write.status,200);equal(write.data.revision,scoped.data.revision+1);
equal((await call('/api/state',undefined,admin.session)).data.data.diary.find(d=>d.id===diary.id).note,'QA сохранение');
equal((await call('/api/state',{revision:scoped.data.revision,operations:[{collection:'diary',id:diary.id,value:updated}]},registration.session)).status,409);
const badCsrf={...registration.session,csrf:'wrong'};
equal((await call('/api/state',{revision:write.data.revision,operations:[{collection:'diary',id:diary.id,value:updated}]},badCsrf)).status,403);
const cross=await handleApi(new Request('https://seven.test/api/auth/login',{method:'POST',headers:{'content-type':'application/json',origin:'https://evil.test'},body:JSON.stringify({email:'a@b.c',password:'x'})}),env);
equal(cross.status,403);
equal((await call('/api/auth/login',{email:'qa.recruiter@example.test',password:'wrong'})).status,401);
equal((await call('/api/auth/login',{email:'qa.recruiter@example.test',password:'Local Recruiter QA phrase 827'})).status,200);
const reset=await call('/api/accounts/reset-link',{id:account},admin.session);equal(reset.status,200);
const resetToken=new URLSearchParams(new URL(reset.data.url).hash.slice(1)).get('reset');
equal((await call('/api/auth/reset',{token:resetToken,password:'New Local Recruiter phrase 827'})).status,200);
equal((await call('/api/auth/reset',{token:resetToken,password:'New Local Recruiter phrase 827'})).status,403);
equal((await call('/api/state',undefined,registration.session)).status,401);
const login=await call('/api/auth/login',{email:'qa.recruiter@example.test',password:'New Local Recruiter phrase 827'});equal(login.status,200);
equal((await call('/api/accounts/update',{id:account,role:'recruiter',status:'disabled',recruiter:'Фёдор'},admin.session)).status,200);
equal((await call('/api/state',undefined,login.session)).status,401);
equal((await call('/api/accounts/update',{id:'administrator',role:'recruiter',status:'disabled',recruiter:'Фёдор'},admin.session)).status,400);
const stored=db.raw.prepare('SELECT password_hash FROM accounts WHERE id=?').get(account).password_hash;
equal(stored.includes('Local'),false);assert.match(stored,/^scrypt\$32768\$8\$3\$/);checks++;
equal(db.raw.prepare('SELECT COUNT(*) n FROM audit_log').get().n>4,true);
equal(scopeState(initial,{role:'recruiter',recruiter:'Русалина',status:'active'}).diary.every(d=>d.owner==='Русалина'),true);
console.log(`${checks} authentication, access, data isolation, persistence and concurrency checks passed.`);

const beforeArchive=await call('/api/state',undefined,admin.session),archiveSettings=structuredClone(beforeArchive.data.data.settings),fedorMember=archiveSettings.team.find(t=>t.name==='Фёдор');
Object.assign(fedorMember,{archived:true,archivedOn:'2026-11-05',end:'2026-11-05',membershipHistory:[{action:'archive',date:'2026-11-05',start:fedorMember.start,end:fedorMember.end,archivedOn:''}]});
const archiveWrite=await call('/api/state',{revision:beforeArchive.data.revision,operations:[{collection:'settings',value:archiveSettings}]},admin.session);equal(archiveWrite.status,200);
const afterArchive=await call('/api/state',undefined,admin.session);equal(afterArchive.data.data.settings.team.find(t=>t.name==='Фёдор').archived,true);for(const collection of ['jobs','offers','diary'])equal(afterArchive.data.data[collection],beforeArchive.data.data[collection]);
equal((await call('/api/state',{revision:beforeArchive.data.revision,operations:[{collection:'settings',value:archiveSettings}]},admin.session)).status,409);
const invalidArchive=structuredClone(archiveSettings);invalidArchive.team.find(t=>t.name==='Фёдор').archived='yes';equal((await call('/api/state',{revision:afterArchive.data.revision,operations:[{collection:'settings',value:invalidArchive}]},admin.session)).status,400);
const restoredSettings=structuredClone(archiveSettings);Object.assign(restoredSettings.team.find(t=>t.name==='Фёдор'),{archived:false,end:''});delete restoredSettings.team.find(t=>t.name==='Фёдор').archivedOn;equal((await call('/api/state',{revision:afterArchive.data.revision,operations:[{collection:'settings',value:restoredSettings}]},admin.session)).status,200);
console.log('Archive settings persist without changing recruiting records; invalid metadata and stale writes rejected.');

const migratedState = (await call('/api/state', undefined, admin.session)).data;
const oldRatesState = structuredClone(migratedState.data);
oldRatesState.settings.matrix = initial.settings.matrix;
delete oldRatesState.settings.bonusRatesVersion;
oldRatesState.offers[0].paid = 12.5;
oldRatesState.offers[0].bonusPayments = [{id:'old-payment',date:'2026-10-01',cents:1250}];
db.raw.prepare('UPDATE workspace SET payload=? WHERE id=?').run(JSON.stringify(oldRatesState), 'main');

const recalculated = (await call('/api/state', undefined, admin.session)).data;
equal(recalculated.revision, migratedState.revision + 1);
equal(recalculated.data.settings.matrix.map(({infra,buying})=>[infra,buying]), [[20,50],[50,200],[100,250],[200,500],[300,1000],[500,null]]);
equal(recalculated.data.offers, oldRatesState.offers);
equal(recalculated.data.jobs, oldRatesState.jobs);
equal(recalculated.data.diary, oldRatesState.diary);
equal((await call('/api/state', undefined, admin.session)).data.revision, recalculated.revision);
console.log('The bonus grid migrates once and preserves historical offers and dated payments.');
