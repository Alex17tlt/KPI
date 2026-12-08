import { createHash, createCipheriv, createDecipheriv, randomBytes } from 'node:crypto';
import { check, AppError } from './domain.mjs';
const ID='integration:huntflow',AAD=Buffer.from('seven/huntflow/v1');
const HOSTS={ru:'https://api.huntflow.ru/v2',ai:'https://api.huntflow.ai/v2'};
const key=pepper=>{check(typeof pepper==='string'&&pepper.length>=32,'Хранилище подключения ещё не настроено',503);return createHash('sha256').update('huntflow:'+pepper).digest();};
export function seal(value,pepper){const iv=randomBytes(12),cipher=createCipheriv('aes-256-gcm',key(pepper),iv);cipher.setAAD(AAD);const bytes=Buffer.concat([cipher.update(JSON.stringify(value),'utf8'),cipher.final()]);return JSON.stringify({v:1,iv:iv.toString('base64'),data:bytes.toString('base64'),tag:cipher.getAuthTag().toString('base64')});}
export function unseal(value,pepper){const p=JSON.parse(value);check(p.v===1,'Неизвестная версия подключения',500);const decipher=createDecipheriv('aes-256-gcm',key(pepper),Buffer.from(p.iv,'base64'));decipher.setAAD(AAD);decipher.setAuthTag(Buffer.from(p.tag,'base64'));return JSON.parse(Buffer.concat([decipher.update(Buffer.from(p.data,'base64')),decipher.final()]).toString('utf8'));}
async function load(db,pepper){const row=await db.prepare('SELECT payload,version FROM workspace WHERE id=?').bind(ID).first();return row?{config:unseal(row.payload,pepper),version:row.version}:{config:null,version:0};}
async function save(db,pepper,record){const payload=seal(record.config,pepper),now=Date.now();const result=record.version?await db.prepare('UPDATE workspace SET payload=?,version=version+1,updated_at=? WHERE id=? AND version=?').bind(payload,now,ID,record.version).run():await db.prepare('INSERT OR IGNORE INTO workspace (id,payload,version,updated_at) VALUES (?,?,1,?)').bind(ID,payload,now).run();check(result.meta.changes===1,'Подключение изменилось. Откройте его заново.',409);record.version++;}
const token=value=>typeof value==='string'&&value.length>=10&&value.length<=8192&&!/[\s\x00-\x1f]/.test(value);
async function raw(config,path,method='GET',body){
 check(HOSTS[config.region],'Выберите регион Хантфлоу',400);
 let response;try{response=await fetch(HOSTS[config.region]+path,{method,redirect:'manual',signal:AbortSignal.timeout(12000),headers:{Accept:'application/json','User-Agent':'SevenGroupRecruiting/1.0','Authorization':'Bearer '+config.accessToken,...(body?{'Content-Type':'application/json'}:{})},body:body?JSON.stringify(body):undefined});}catch(error){
  let message=String(error?.message||'');for(const value of [config.accessToken,config.refreshToken])if(value)message=message.replaceAll(value,'[redacted]');
  console.error('Huntflow transport failure',String(error?.name||'Error').slice(0,80),message.slice(0,300));
  throw new AppError(502,'Хантфлоу не ответил. Попробуйте позже.');
 }
 if(response.status===401)return {unauthorized:true};
 check(response.ok,response.status===403?'Хантфлоу не разрешает чтение этих данных':response.status===429?'Хантфлоу ограничил частоту запросов. Повторите позже.':'Не удалось прочитать данные Хантфлоу',response.status===403?403:502);
 const text=await response.text();check(text.length<=3000000,'Ответ Хантфлоу слишком большой',502);try{return JSON.parse(text);}catch{throw new AppError(502,'Хантфлоу вернул неподдерживаемый ответ');}
}
async function request(db,pepper,record,path){let result=await raw(record.config,path);if(!result.unauthorized)return result;
 check(record.config.refreshToken,'Доступ истёк. Добавьте новую пару токенов Хантфлоу.',401);
 const refreshed=await raw(record.config,'/token/refresh','POST',{refresh_token:record.config.refreshToken});check(token(refreshed.access_token)&&token(refreshed.refresh_token),'Токены Хантфлоу устарели. Подключите аккаунт заново.',401);
 record.config.accessToken=refreshed.access_token;record.config.refreshToken=refreshed.refresh_token;await save(db,pepper,record);
 result=await raw(record.config,path);check(!result.unauthorized,'Подключите Хантфлоу заново.',401);return result;
}
const normalize=value=>String(value||'').normalize('NFKC').toLocaleLowerCase('ru').replace(/ё/g,'е').replace(/[^\p{L}\p{N}]+/gu,' ').trim();
export function detectOwner(title,team){const aliases={'Ольга':['Оля'],'Юрий':['Юра'],'Фёдор':['Федор','Федя']},text=' '+normalize(title)+' ';const matches=team.filter(t=>[t.name,...aliases[t.name]||[]].some(name=>name&&text.includes(' '+normalize(name)+' '))).map(t=>t.name);return {owner:matches.length===1?matches[0]:'',matches};}
export async function readHuntflowVacancies(db,pepper,record){
 const rows=[],seen=new Set();for(let page=1;page<=30;page++){
  const result=await request(db,pepper,record,`/accounts/${record.config.accountId}/vacancies?count=30&page=${page}`);check(Array.isArray(result.items),'Не удалось прочитать вакансии Хантфлоу',502);
  for(const item of result.items){check(Number.isSafeInteger(item.id)&&item.id>0&&!seen.has(item.id),'Не удалось проверить страницы вакансий Хантфлоу',502);seen.add(item.id);rows.push({id:item.id,title:String(item.position||item.title||'').slice(0,500),state:String(item.state||'').slice(0,50)});}
  if(result.items.length<30)return rows;
 }throw new AppError(502,'Слишком много вакансий для одной проверки');
}
export async function inspectHuntflow(db,pepper,vacancyId){
 const record=await load(db,pepper);check(record.config,'Сначала подключите Хантфлоу',400);
 const selected=vacancyId||record.config.preview?.find(v=>v.state==='OPEN')?.id;
 check(Number.isSafeInteger(selected)&&record.config.preview?.some(v=>v.id===selected),'Выберите вакансию из проверенного списка',400);
 const prefix='/accounts/'+record.config.accountId;
 const statuses=await request(db,pepper,record,prefix+'/vacancies/statuses');
 const vacancy=await request(db,pepper,record,prefix+'/vacancies/'+selected);
 const page=await request(db,pepper,record,prefix+'/applicants?vacancy='+selected+'&count=1&page=1');
 const item=page.items?.[0];let logs=[];
 if(item?.id){const response=await request(db,pepper,record,prefix+'/applicants/'+item.id+'/logs?vacancy='+selected+'&count=10&page=1');logs=(response.items||[]).map(l=>({id:l.id,type:l.type,created:l.created,status:l.status,vacancy:l.vacancy,employment_date:l.employment_date,calendar_event:l.calendar_event?{event_type:l.calendar_event.event_type,start:l.calendar_event.start,end:l.calendar_event.end}:null}));}
 return {account:record.config.accountName,statuses:statuses.items||statuses,vacancy:{id:vacancy.id,position:vacancy.position,state:vacancy.state,created:vacancy.created,updated:vacancy.updated,statusGroup:vacancy.account_vacancy_status_group},candidateCount:page.total_items??null,totalPages:page.total_pages??null,sample:item?{id:item.id,created:item.created,fields:Object.keys(item),links:item.links}:null,logs};
}
export async function huntflowServiceStatus(db,pepper,scheduleId){return publicStatus(await load(db,pepper),scheduleId);}
export { load as loadHuntflow, save as saveHuntflow, request as requestHuntflow };
function publicStatus(record,scheduleId){const c=record.config;return {connected:!!c,region:c?.region||'ru',accountId:c?.accountId||'',accountName:c?.accountName||'',checkedAt:c?.checkedAt||null,hasRefresh:!!c?.refreshToken,mappings:c?.mappings||[],syncConfigured:!!c?.sync?.rules,lastSuccessAt:c?.sync?.lastSuccessAt||null,lastDailyThrough:c?.sync?.lastDailyThrough||null,lastSummary:c?.sync?.lastSummary||null,schedule:{requested:true,time:'10:00',timezone:'Europe/Moscow',dataPeriod:'previous-day',enabled:!!scheduleId,status:scheduleId?'Расписание настроено':'Расписание ещё не активировано'},manualTrial:true};}
export async function huntflowRoute(path,input,method,db,pepper,state,scheduleId){
 const record=await load(db,pepper);
 if(path==='/api/huntflow/status'&&method==='GET')return publicStatus(record,scheduleId);
 if(path==='/api/huntflow/connect'&&method==='POST'){
  check(HOSTS[input.region]&&token(input.accessToken)&&token(input.refreshToken),'Введите регион, access token и refresh token из Хантфлоу',400);
  const config={region:input.region,accessToken:input.accessToken,refreshToken:input.refreshToken};const result=await raw(config,'/accounts');check(!result.unauthorized,'Хантфлоу не принял токен. Проверьте его и выбранный регион.',401);
  check(Array.isArray(result.items),'Не удалось прочитать список организаций Хантфлоу',502);
  const accounts=result.items.filter(a=>Number.isSafeInteger(a.id)&&a.id>0),wanted=String(input.accountId||'').trim();const account=wanted?accounts.find(a=>String(a.id)===wanted):accounts.length===1?accounts[0]:null;
  check(account,accounts.length>1?'Доступно несколько организаций. Укажите нужный ID организации.':'Нет доступной организации Хантфлоу.',400);
  const same=record.config?.accountId===account.id&&record.config?.region===config.region;
  record.config={...(same?record.config:{}),...config,accountId:account.id,accountName:String(account.name||account.title||account.id).slice(0,200),checkedAt:new Date().toISOString(),mappings:same?record.config.mappings||[]:[],preview:same?record.config.preview||[]:[]};await save(db,pepper,record);return publicStatus(record,scheduleId);
 }
 check(record.config,'Сначала подключите Хантфлоу',400);
 if(path==='/api/huntflow/inspect'&&method==='POST')return inspectHuntflow(db,pepper,input.vacancyId);
 if(path==='/api/huntflow/preview'&&method==='POST'){
  const vacancies=[],seen=new Set();let truncated=false;
  for(let page=1;page<=30;page++){
   const result=await request(db,pepper,record,`/accounts/${record.config.accountId}/vacancies?count=30&page=${page}`);check(Array.isArray(result.items),'Не удалось прочитать вакансии Хантфлоу',502);
   for(const item of result.items){check(Number.isSafeInteger(item.id)&&item.id>0&&!seen.has(item.id),'Не удалось проверить страницы вакансий Хантфлоу',502);seen.add(item.id);vacancies.push({id:item.id,title:String(item.position||item.title||'').slice(0,500),state:String(item.state||'').slice(0,50)});}
   if(result.items.length<30)break;if(page===30)truncated=true;
  }
  const rows=vacancies.map(v=>{const saved=record.config.mappings.find(m=>m.remoteId===v.id),detected=detectOwner(v.title,state.settings.team);const idMatch=state.jobs.filter(j=>new RegExp('(^|[^A-Za-z0-9])'+j.id+'($|[^A-Za-z0-9])','i').test(v.title));const titleMatch=state.jobs.filter(j=>normalize(j.title)===normalize(v.title));const jobs=idMatch.length?idMatch:titleMatch;return {...v,owner:saved?.owner||detected.owner,matches:detected.matches,localId:saved?.localId||(jobs.length===1?jobs[0].id:''),saved:!!saved};});
  record.config.preview=vacancies;record.config.checkedAt=new Date().toISOString();await save(db,pepper,record);return {...publicStatus(record,scheduleId),vacancies:rows,truncated};
 }
 if(path==='/api/huntflow/mappings'&&method==='POST'){
  check(Array.isArray(input.mappings)&&input.mappings.length<=900,'Проверьте соответствия вакансий',400);const ids=new Set(),locals=new Set();
  for(const m of input.mappings){check(Number.isSafeInteger(m.remoteId)&&record.config.preview?.some(v=>v.id===m.remoteId)&&state.settings.team.some(t=>t.name===m.owner)&&state.jobs.some(j=>j.id===m.localId),'Выберите рекрутера и существующую вакансию для каждой связи',400);check(!ids.has(m.remoteId)&&!locals.has(m.localId),'Одна вакансия не может быть привязана дважды',400);ids.add(m.remoteId);locals.add(m.localId);}
  record.config.mappings=input.mappings.map(m=>({remoteId:m.remoteId,owner:m.owner,localId:m.localId}));await save(db,pepper,record);return publicStatus(record,scheduleId);
 }
 throw new AppError(404,'Маршрут не найден');
}
