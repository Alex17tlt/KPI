import assert from 'node:assert/strict';import fs from 'node:fs';import {DatabaseSync} from 'node:sqlite';import {createHash} from 'node:crypto';
import {seal,unseal,detectOwner} from '../server/huntflow.mjs';import {handleApi} from '../server/api.mjs';
const pepper='disposable-pepper-abcdefghijklmnopqrstuvwxyz',secret={accessToken:'disposable-access-token',refreshToken:'disposable-refresh-token'};let count=0;const eq=(a,b)=>{assert.deepEqual(a,b);count++;};
const packed=seal(secret,pepper);eq(packed.includes(secret.accessToken),false);eq(unseal(packed,pepper),secret);assert.throws(()=>unseal(packed,pepper+'wrong'));count++;
const team=[{name:'Фёдор'},{name:'Ольга'},{name:'Анна'}];eq(detectOwner('Media Buyer / ФЕДОР',team).owner,'Фёдор');eq(detectOwner('HR (Ольга)',team).owner,'Ольга');eq(detectOwner('HR Ольгина',team).owner,'');eq(detectOwner('HR Анна / Ольга',team).owner,'');eq(detectOwner('Ольга — Федор',team).matches.length,2);
class D1{constructor(){this.raw=new DatabaseSync(':memory:');for(const f of fs.readdirSync(new URL('../drizzle/',import.meta.url)).filter(f=>f.endsWith('.sql')))this.raw.exec(fs.readFileSync(new URL('../drizzle/'+f,import.meta.url),'utf8'));}prepare(sql){let args=[];const raw=this.raw;return{bind(...v){args=v;return this;},async first(){return raw.prepare(sql).get(...args)||null;},async all(){return{results:raw.prepare(sql).all(...args)};},async run(){const r=raw.prepare(sql).run(...args);return{meta:{changes:Number(r.changes)}};}};}}
const db=new D1(),hash=x=>createHash('sha256').update(x).digest('hex'),session='a'.repeat(64),recruiter='b'.repeat(64),env={DB:db,AUTH_PEPPER:pepper};
for(const [id,role,tok]of [['admin','admin',session],['recruiter','recruiter',recruiter]]){db.raw.prepare('INSERT INTO accounts (id,email,name,role,status,recruiter,password_hash,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)').run(id,id+'@example.test',id,role,'active',role==='recruiter'?'Фёдор':null,'not-a-real-password',1,1);db.raw.prepare('INSERT INTO sessions (token_hash,account_id,csrf,expires,created_at) VALUES (?,?,?,?,?)').run(hash(tok),id,'test-csrf',Date.now()+3600000,1);}
async function call(path,body,tok=session,csrf='test-csrf'){const response=await handleApi(new Request('https://seven.test'+path,{method:body===undefined?'GET':'POST',headers:{...(tok?{cookie:'__Host-seven_session='+tok}:{}),...(body===undefined?{}:{'content-type':'application/json',origin:'https://seven.test','x-csrf-token':csrf})},body:body===undefined?undefined:JSON.stringify(body)}),env);return{status:response.status,data:await response.json()};}
eq((await call('/api/huntflow/status',undefined,null)).status,401);eq((await call('/api/huntflow/status',undefined,recruiter)).status,403);eq((await call('/api/huntflow/connect',{},session,'wrong')).status,403);eq((await call('/api/huntflow/status')).data.connected,false);
const originalFetch=globalThis.fetch;let calls=[];
globalThis.fetch=async(url,options)=>{calls.push({url,options});return Response.json(url.endsWith('/accounts')?{items:[{id:11,name:'Disposable QA org'}]}:{items:[{id:101,position:'VAC-007 · Фёдор',state:'OPEN'},{id:102,position:'Ольга / Анна',state:'OPEN'}]});};
try{
 eq((await call('/api/huntflow/connect',{region:'https://evil.test',...secret})).status,400);eq(calls.length,0);
 const connected=await call('/api/huntflow/connect',{region:'ru',...secret});eq(connected.status,200);eq(connected.data.connected,true);eq(connected.data.schedule.enabled,false);eq(JSON.stringify(connected.data).includes(secret.accessToken),false);
 const stored=db.raw.prepare('SELECT payload FROM workspace WHERE id=?').get('integration:huntflow').payload;eq(stored.includes(secret.accessToken),false);
 const preview=await call('/api/huntflow/preview',{});eq(preview.status,200);eq(preview.data.vacancies[0].owner,'Фёдор');eq(preview.data.vacancies[0].localId,'VAC-007');eq(preview.data.vacancies[1].owner,'');
 eq(calls.every(c=>c.url.startsWith('https://api.huntflow.ru/v2/')&&c.options.redirect==='manual'),true);
 eq((await call('/api/huntflow/mappings',{mappings:[{remoteId:101,localId:'VAC-007',owner:'Фёдор'}]})).status,200);
 eq((await call('/api/huntflow/mappings',{mappings:[{remoteId:999,localId:'VAC-007',owner:'Фёдор'}]})).status,400);
 eq((await call('/api/huntflow/mappings',{mappings:[{remoteId:101,localId:'VAC-007',owner:'Stranger'}]})).status,400);
 const state=await call('/api/state');eq(JSON.stringify(state.data).includes(secret.accessToken),false);eq(state.data.data.jobs.find(j=>j.id==='VAC-007').owner,'Фёдор');
 eq((await call('/api/huntflow/preview',{},recruiter)).status,403);
 let expired=true;const rotated={access_token:'rotated-disposable-access',refresh_token:'rotated-disposable-refresh'};
 globalThis.fetch=async(url,options)=>{if(url.endsWith('/token/refresh')){eq(JSON.parse(options.body).refresh_token,secret.refreshToken);return Response.json(rotated);}if(expired){expired=false;return new Response('',{status:401});}eq(options.headers.Authorization,'Bearer '+rotated.access_token);return Response.json({items:[]});};
 eq((await call('/api/huntflow/preview',{})).status,200);
 const encrypted=db.raw.prepare('SELECT payload FROM workspace WHERE id=?').get('integration:huntflow').payload;
 eq(unseal(encrypted,pepper).accessToken,rotated.access_token);eq(encrypted.includes(rotated.refresh_token),false);
}finally{globalThis.fetch=originalFetch;}
console.log(count+' Huntflow encryption, source mapping, admin authorization and secret isolation checks passed.');
