import {createHash,randomBytes} from 'node:crypto';
import {AppError,check,validDate,applyOperations} from './domain.mjs';
import {loadHuntflow,saveHuntflow,requestHuntflow,readHuntflowVacancies,detectOwner,seal,unseal} from './huntflow.mjs';
import {stageTracking} from './huntflow-stages.mjs';

const digest=v=>createHash('sha256').update(JSON.stringify(v)).digest('hex');
const dayFormat=new Intl.DateTimeFormat('en-CA',{timeZone:'Europe/Moscow',year:'numeric',month:'2-digit',day:'2-digit'});
export const moscowDay=value=>{const d=new Date(value);return Number.isFinite(d.getTime())?dayFormat.format(d):'';};
export const previousMoscowDayEnd=(value=Date.now())=>new Date(Date.parse(moscowDay(value)+'T00:00:00+03:00')-1).toISOString();
const norm=s=>String(s||'').normalize('NFKC').toLowerCase().replace(/ё/g,'е').replace(/[^\p{L}\p{N}]+/gu,' ').trim();
const sameName=(a,b)=>{const x=norm(a).split(' ').filter(Boolean),y=norm(b).split(' ').filter(Boolean);if([...x].sort().join(' ')===[...y].sort().join(' '))return true;const [short,long]=x.length<y.length?[x,y]:[y,x];return short.length>=2&&long.length-short.length===1&&short.every(t=>long.includes(t));};
const dateOnly=v=>typeof v==='string'&&v&&validDate(v)?v:'';
const tick=iso=>Date.parse(iso)||0;
const nextDay=d=>new Date(Date.parse(d+'T12:00:00Z')+86400000).toISOString().slice(0,10);
const workday=(d,state)=>![0,6].includes(new Date(d+'T12:00:00Z').getUTCDay())&&!state.settings.holidays.includes(d);
const inEmployment=(d,member)=>member&&(!member.start||d>=member.start)&&(!member.end||d<=member.end);
function addMonths(d,n){if(!d)return '';const t=new Date(d+'T12:00:00Z'),day=t.getUTCDate();t.setUTCDate(1);t.setUTCMonth(t.getUTCMonth()+n);t.setUTCDate(Math.min(day,new Date(Date.UTC(t.getUTCFullYear(),t.getUTCMonth()+1,0)).getUTCDate()));return t.toISOString().slice(0,10);}
const cachePrefix=account=>'hf-cache:'+account+':';
const mapHash=(c,job={})=>digest({mappings:c.mappings,rules:c.sync.rules,since:job.readSince||c.sync.since,...(job.mode==='history'?{mode:'history'}:{})});
async function stateRow(db){const row=await db.prepare('SELECT payload,version FROM workspace WHERE id=?').bind('main').first();check(row,'Рабочая база ещё не создана',400);return {data:JSON.parse(row.payload),version:row.version};}
async function locked(db,account,fn){
 const id='hf-lock:'+account,nonce=randomBytes(16).toString('hex'),now=Date.now();
 const result=await db.prepare('INSERT INTO workspace (id,payload,version,updated_at) VALUES (?,?,1,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at WHERE workspace.updated_at<?').bind(id,nonce,now+300000,now).run();
 check(result.meta.changes===1,'Обновление уже выполняется. Повторите шаг позже.',409);
 try{return await fn();}finally{await db.prepare('DELETE FROM workspace WHERE id=? AND payload=?').bind(id,nonce).run();}
}
function jobSummary(config){const s=config?.sync,j=s?.job;return {configured:!!s?.rules,autoApplyApproved:!!s?.autoApplyApproved,since:s?.since||null,lastSuccessAt:s?.lastSuccessAt||null,lastDailyThrough:s?.lastDailyThrough||null,lastSummary:s?.lastSummary||null,lastAttention:s?.lastAttention||[],schedule:s?.schedule||null,job:j?{id:j.id,status:j.status,mode:j.mode||'daily',until:j.until,through:moscowDay(j.until),readSince:j.readSince||s.since,rangeEnd:j.rangeEnd||null,startedAt:j.startedAt,vacanciesDone:j.mapIndex,totalVacancies:j.mappings.length,candidatesSeen:j.candidatesSeen,cacheUpdated:j.cacheUpdated,error:j.error||null}:null};}
export async function syncStatus(db,pepper,scheduleId){const {config}=await loadHuntflow(db,pepper),state=await stateRow(db),history=state.data.stageTracking;return {...jobSummary(config),stageHistory:history?{since:history.since,until:history.until,ranges:history.ranges||null,totalEvents:history.events.length,stages:history.stages.length}:null,schedule:{enabled:!!scheduleId,time:'10:00',timezone:'Europe/Moscow',dataPeriod:'previous-day'}};}
export function rulesFromStatuses(items,includeHr=true){
 const find=name=>{const options=items.filter(s=>!s.removed&&norm(s.name)===norm(name));check(options.length===1,'Не найден однозначный этап «'+name+'»',400);return options[0].id;};
 return {touch:find('Отправлено письмо'),hr:includeHr?find('Интервью с HR'):null,customer:find('Оценка заказчиком'),offered:find('Выставлен оффер'),accepted:find('Оффер принят'),actual:find('Вышел на работу'),rejected:find('Отказ'),manualTrial:true};
}
export async function configureSync(db,pepper,user,input,cloudIdentity){
 const record=await loadHuntflow(db,pepper);check(record.config,'Подключите Хантфлоу',400);
 return locked(db,record.config.accountId,async()=>{
  const state=(await stateRow(db)).data,c=record.config;
  check(c.mappings.length>0,'Сначала сохраните связи вакансий',400);
  const since=input.since||state.source.asOf;check(dateOnly(since)&&since>=state.source.asOf&&since<=moscowDay(Date.now()),'Начните перенос не раньше исходного снимка и не позже сегодня',400);
  const statuses=await requestHuntflow(db,pepper,record,'/accounts/'+c.accountId+'/vacancies/statuses');
  const rules=rulesFromStatuses(statuses.items,input.includeHr!==false),changed=c.sync&&(c.sync.since!==since||digest(c.sync.rules)!==digest(rules));
  check(!c.sync?.lastSuccessAt||!changed,'После первого импорта правила меняются отдельно, с проверкой истории',409);
  c.sync={...(c.sync||{}),since,rules,autoApplyApproved:c.sync?.autoApplyApproved||false,managedCells:c.sync?.managedCells||{},managedOffers:c.sync?.managedOffers||{}};
  if(cloudIdentity?.id&&cloudIdentity?.email)c.cloudOwner={id:cloudIdentity.id,email:cloudIdentity.email.toLowerCase(),accountId:user.id};
  await saveHuntflow(db,pepper,record);return jobSummary(c);
 });
}
export function historyRange(fromMonth,toMonth){
 check(typeof fromMonth==='string'&&/^20\d{2}-(0[1-9]|1[0-2])$/.test(fromMonth)&&typeof toMonth==='string'&&/^20\d{2}-(0[1-9]|1[0-2])$/.test(toMonth),'Выберите начальный и конечный месяц',400);
 const today=moscowDay(Date.now()),from=fromMonth+'-01',last=new Date(Date.UTC(Number(toMonth.slice(0,4)),Number(toMonth.slice(5)),0)).toISOString().slice(0,10),to=last<today?last:today;
 check(from<=to&&toMonth<=today.slice(0,7),'Проверьте период: будущие месяцы недоступны',400);
 return {mode:'history',readSince:from,rangeEnd:to,until:to===today?new Date().toISOString():to+'T23:59:59.999+03:00'};
}
export async function prepareHistory(db,pepper,input){return prepareSync(db,pepper,historyRange(input.fromMonth,input.toMonth));}
export async function prepareSync(db,pepper,options={}){
 const first=await loadHuntflow(db,pepper);check(first.config?.sync?.rules,'Сначала настройте этапы импорта',400);
 return locked(db,first.config.accountId,async()=>{
  const record=await loadHuntflow(db,pepper),c=record.config,s=c.sync;
  if(['running','ready'].includes(s.job?.status)){check(s.job.hash===mapHash(c,s.job),'Связи изменились. Отмените старый запуск и начните новый.',409);if(options.mode==='history')check(s.job.mode==='history'&&s.job.readSince===options.readSince&&s.job.rangeEnd===options.rangeEnd,'Сначала завершите текущее обновление',409);return jobSummary(c);}
  const state=(await stateRow(db)).data;
  for(const m of c.mappings)check(state.jobs.some(j=>j.id===m.localId&&j.owner===m.owner),'Ответственный вакансии изменился. Проверьте связи.',409);
  c.preview=await readHuntflowVacancies(db,pepper,record);c.checkedAt=new Date().toISOString();
  const dictionary=await requestHuntflow(db,pepper,record,'/accounts/'+c.accountId+'/vacancies/statuses');
  check(Array.isArray(dictionary.items),'Не удалось прочитать этапы Хантфлоу',502);
  s.stages=dictionary.items.filter(x=>Number.isSafeInteger(x.id)&&typeof x.name==='string').map(x=>({id:x.id,name:x.name.slice(0,160),type:x.type,removed:!!x.removed}));
  const mappingWarnings=[];for(const m of c.mappings){const remote=c.preview.find(v=>v.id===m.remoteId);check(remote,'Вакансия исчезла из Хантфлоу. Проверьте связь '+m.localId,409);const detected=detectOwner(remote.title,state.settings.team);if(detected.owner&&detected.owner!==m.owner)mappingWarnings.push('Имя в названии изменилось: '+remote.title+' → '+m.localId);}
  s.job={id:randomBytes(12).toString('hex'),status:'running',startedAt:new Date().toISOString(),until:options.until||previousMoscowDayEnd(),...options,hash:mapHash(c,options),mappings:structuredClone(c.mappings),mappingWarnings,mapIndex:0,page:1,totalPages:null,queue:[],queueIndex:0,candidatesSeen:0,cacheUpdated:0};
  await saveHuntflow(db,pepper,record);return jobSummary(c);
 });
}
export function normalizeCandidate(item,logs,rules,since){
 const clean=logs.filter(l=>Number.isSafeInteger(l.id)&&['STATUS','VACANCY-ADD'].includes(l.type)&&Number.isSafeInteger(l.vacancy)&&tick(l.created)).map(l=>({id:l.id,type:l.type,vacancy:l.vacancy,status:l.status,created:l.created,employment_date:dateOnly(l.employment_date)}));
 const unique=[...new Map(clean.map(l=>[l.id,l])).values()].sort((a,b)=>tick(a.created)-tick(b.created)||a.id-b.id);
 const additions=unique.filter(l=>l.type==='VACANCY-ADD'),context=[];
 for(const vacancy of new Set(unique.map(l=>l.vacancy))){
  const rows=unique.filter(l=>l.vacancy===vacancy&&l.type==='STATUS');
  for(const [key,id] of Object.entries(rules)){if(!Number.isSafeInteger(id))continue;const events=rows.filter(l=>l.status===id);if(events.length){context.push(key==='touch'||key==='customer'?events[0]:events.at(-1));}}
  const previous=rows.filter(l=>moscowDay(l.created)<since).at(-1);if(previous)context.push(previous);
 }
 const events=[...new Map([...unique.filter(l=>moscowDay(l.created)>=since),...context].map(l=>[l.id,l])).values()];
 return {id:item.id,name:[item.last_name,item.first_name,item.middle_name].filter(Boolean).join(' ').slice(0,150)||'Кандидат #'+item.id,created:item.created,seenUpdated:Math.max(tick(item.created),...(item.links||[]).map(l=>tick(l.updated))),links:(item.links||[]).map(l=>({vacancy:l.vacancy,status:l.status,changed:l.changed})),firstAddition:additions[0]||null,events};
}
export async function stepSync(db,pepper,jobId){
 const first=await loadHuntflow(db,pepper);check(first.config?.sync?.job,'Нет запущенного обновления',400);
 return locked(db,first.config.accountId,async()=>{
  const record=await loadHuntflow(db,pepper),c=record.config,s=c.sync,j=s.job;
  check(j.id===jobId,'Запуск изменился. Обновите статус.',409);if(j.status!=='running')return jobSummary(c);
  check(j.hash===mapHash(c,j),'Связи или правила изменились. Нужен новый запуск.',409);
  let handled=0,requests=0;
  try{
   while(j.mapIndex<j.mappings.length&&handled<120&&requests<12){
    const mapping=j.mappings[j.mapIndex];
    if(j.queueIndex>=j.queue.length){
     if(j.totalPages!=null&&j.page>j.totalPages){j.mapIndex++;j.page=1;j.totalPages=null;j.queue=[];j.queueIndex=0;continue;}
     const result=await requestHuntflow(db,pepper,record,`/accounts/${c.accountId}/applicants?vacancy=${mapping.remoteId}&count=30&page=${j.page}`);requests++;
     check(Array.isArray(result.items)&&Number.isInteger(result.total_pages)&&result.total_pages>=0&&result.total_pages<=10000,'Не удалось проверить страницы кандидатов',502);
     j.totalPages=result.total_pages;j.page++;j.queue=result.items.map(item=>({id:item.id,first_name:item.first_name,last_name:item.last_name,middle_name:item.middle_name,created:item.created,links:item.links}));j.queueIndex=0;
     if(!j.queue.length){j.mapIndex++;j.page=1;j.totalPages=null;continue;}
    }
    const item=j.queue[j.queueIndex];check(Number.isSafeInteger(item.id)&&item.id>0,'Некорректный ID кандидата',502);handled++;j.candidatesSeen++;
    const updated=Math.max(tick(item.created),...(item.links||[]).map(l=>tick(l.updated)));
    if(updated<Date.parse((j.readSince||s.since)+'T00:00:00+03:00')||j.mode==='history'&&tick(item.created)>tick(j.until)){j.queueIndex++;continue;}
    const key=cachePrefix(c.accountId)+item.id,oldRow=await db.prepare('SELECT payload FROM workspace WHERE id=?').bind(key).first();const old=oldRow?unseal(oldRow.payload,pepper):null;
    if(old?.hash===j.hash&&old.seenUpdated>=updated){j.queueIndex++;continue;}
    const logs=[];let total=1;
    for(let page=1;page<=total;page++){
     const result=await requestHuntflow(db,pepper,record,`/accounts/${c.accountId}/applicants/${item.id}/logs?count=100&page=${page}&type=STATUS&type=VACANCY-ADD`);requests++;
     check(Array.isArray(result.items)&&Number.isInteger(result.total_pages)&&result.total_pages<=8,'История кандидата слишком велика для одного шага. Нужна проверка.',502);total=result.total_pages;logs.push(...result.items);
    }
    const cache={...normalizeCandidate(item,logs,s.rules,j.readSince||s.since),hash:j.hash};
    await db.prepare('INSERT INTO workspace (id,payload,version,updated_at) VALUES (?,?,1,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,version=workspace.version+1,updated_at=excluded.updated_at').bind(key,seal(cache,pepper),Date.now()).run();
    j.cacheUpdated++;j.queueIndex++;
   }
   if(j.mapIndex>=j.mappings.length){j.status='ready';delete j.queue;delete j.queueIndex;}
   await saveHuntflow(db,pepper,record);return jobSummary(c);
  }catch(error){j.status='failed';j.error=error instanceof AppError?error.message:'Не удалось прочитать источник';try{await saveHuntflow(db,pepper,record);}catch{}throw error;}
 });
}
const offerDefaults=(id,name,job,owner,sent,trial)=>({id,sent,name,jobId:job.id,jobTitle:job.title,owner,source:'Хантфлоу',salary:'',expect:'',response:'',status:'В ожидании ответа',reason:'',start:'',joined:'',trialMonths:trial,trialEnd:'',trialResult:'',trialAt:'',note:'Импорт из Хантфлоу. Итог ИС и выплаты отмечаются вручную.',trialNote:'',replacement:'',paid:0});
export function planSync(state,config,caches){
 const s=config.sync,j=s.job,r=s.rules,until=j.until,untilDay=moscowDay(until),mappings=j.mappings,operations=[],managedCells=structuredClone(s.managedCells||{}),managedOffers=structuredClone(s.managedOffers||{}),counts=new Map(),warnings=[...(j.mappingWarnings||[])],attention=[];
 const review=(cache,mapping,reason)=>{if(attention.length<30)attention.push({candidate:cache.name,sourceId:cache.id,jobId:mapping.localId,reason});};
 const diaryByKey=new Map(state.diary.map(d=>[d.date+'|'+d.jobId+'|'+d.owner,d]));
 const summary={newDiary:0,updatedDiary:0,newOffers:0,updatedOffers:0,manualCellsKept:0,missingOfferDates:0,missingStartDates:0,ambiguousCandidates:0};
 if(j.mode==='history'){for(const m of j.mappings)if(!state.jobs.some(v=>v.id===m.localId&&v.owner===m.owner))warnings.push('Проверьте ответственного: '+m.localId);const tracking=stageTracking(state,config,caches);Object.assign(summary,{newStageEvents:tracking.added,totalStageEvents:tracking.data.events.length,stages:tracking.data.stages.length,unattributed:tracking.unattributed,historyOnly:true});return {operations:[],managedCells,managedOffers,summary,attention:[],stageTracking:tracking.data,warnings};}
 const mappingById=new Map(mappings.map(m=>[m.remoteId,m]));
 const allowed=(d,m)=>d>=s.since&&d<=untilDay&&d>=(state.jobs.find(v=>v.id===m.localId)?.opened||'')&&inEmployment(d,state.settings.team.find(t=>t.name===m.owner));
 const count=(d,m,i)=>{if(!allowed(d,m))return;const key=d+'|'+m.localId+'|'+m.owner;if(!counts.has(key))counts.set(key,[0,0,0,0,0]);counts.get(key)[i]++;};
 for(const cache of caches){
  if(cache.hash!==j.hash)continue;
  const events=cache.events.filter(e=>tick(e.created)<=tick(until));
  const first=cache.firstAddition,m=first&&mappingById.get(first.vacancy),created=moscowDay(cache.created);
  if(m&&moscowDay(first.created)===created&&tick(first.created)<=tick(until))count(created,m,1);
  for(const mapping of mappings){
   const rows=events.filter(e=>e.vacancy===mapping.remoteId&&e.type==='STATUS').sort((a,b)=>tick(a.created)-tick(b.created)||a.id-b.id);
   const touch=rows.find(e=>e.status===r.touch),customer=rows.find(e=>e.status===r.customer);
   if(touch)count(moscowDay(touch.created),mapping,2);if(customer)count(moscowDay(customer.created),mapping,4);
   if(r.hr)for(const e of rows.filter(e=>e.status===r.hr))count(moscowDay(e.created),mapping,3);
   const last=id=>rows.filter(e=>e.status===id).at(-1),offered=last(r.offered),accepted=last(r.accepted),actual=last(r.actual),rejected=last(r.rejected);
   if(!offered&&!actual&&!accepted)continue;
   if(![offered,accepted,actual,rejected].some(e=>e&&moscowDay(e.created)>=s.since))continue;
   const job=state.jobs.find(v=>v.id===mapping.localId);if(!job)continue;
   const stableId='HF-O-'+config.accountId+'-'+cache.id+'-'+mapping.remoteId;
   const linkedId=Object.keys(managedOffers).find(id=>managedOffers[id]._sourceKey===stableId);
   let old=state.offers.find(o=>o.id===(linkedId||stableId));
   if(!old){const same=state.offers.filter(o=>o.jobId===job.id&&sameName(o.name,cache.name));if(same.length===1){old=same[0];const candidates=caches.filter(other=>other.hash===j.hash&&sameName(other.name,old.name)&&(other.links?.some(l=>l.vacancy===mapping.remoteId)||other.events.some(e=>e.vacancy===mapping.remoteId)));if(candidates.length>1||managedOffers[old.id]?._sourceKey&&managedOffers[old.id]._sourceKey!==stableId){summary.ambiguousCandidates++;review(cache,mapping,'Несколько кандидатов могут совпасть с одной карточкой');continue;}}else if(same.length>1){summary.ambiguousCandidates++;review(cache,mapping,'Найдено несколько карточек с этим ФИО');continue;}else if(state.offers.some(o=>o.jobId===job.id&&norm(o.name).split(' ').length===1&&norm(cache.name).split(' ').includes(norm(o.name)))){summary.ambiguousCandidates++;review(cache,mapping,'Уточните полное ФИО в существующей карточке');continue;}}
   const sent=offered?moscowDay(offered.created):old?.sent;
   if(!sent){summary.missingOfferDates++;review(cache,mapping,'Нет даты выставления оффера');continue;}
   if(!old&&sent<s.since){summary.ambiguousCandidates++;review(cache,mapping,'Исторический оффер требует связи с карточкой исходного снимка');continue;}
   const record=old?structuredClone(old):offerDefaults(stableId,cache.name,job,mapping.owner,sent,state.settings.trial||3);
   const previous={...(managedOffers[record.id]||{}),_sourceKey:stableId},proposed={};
   if(offered)proposed.sent=sent;
   const acceptedAfter=accepted&&tick(accepted.created)>=(offered?tick(offered.created):0),actualAfter=actual&&tick(actual.created)>=(offered?tick(offered.created):0),rejectedAfter=rejected&&tick(rejected.created)>(accepted?tick(accepted.created):offered?tick(offered.created):0);
   proposed.status=actualAfter||acceptedAfter&&!rejectedAfter?'Принят':rejectedAfter?'Отклонён':'В ожидании ответа';
   if(acceptedAfter)proposed.response=moscowDay(accepted.created);
   const start=actualAfter?(actual.employment_date||accepted?.employment_date||''):accepted?.employment_date||'';
   if(start&&start>=sent&&(!job.opened||start>=job.opened)){if(record.joined!=='Да'||start<=untilDay)proposed.start=start;if(actualAfter&&start<=untilDay)proposed.joined='Да';if(actualAfter&&start>untilDay){summary.missingStartDates++;review(cache,mapping,'На этапе выхода указана будущая дата');}if(!record.trialEnd)proposed.trialEnd=addMonths(start,record.trialMonths);}
   else if(actualAfter){summary.missingStartDates++;review(cache,mapping,'Нужна корректная фактическая дата выхода');}
   for(const [key,value] of Object.entries(proposed)){
    const current=record[key],replacePlan=key==='start'&&old?.joined===''&&actualAfter,initialStatus=key==='status'&&old?.joined===''&&!Object.hasOwn(previous,key);
    if(!old||current===''||replacePlan||initialStatus||Object.hasOwn(previous,key)&&current===previous[key]){record[key]=value;previous[key]=value;}
   }
   if(record.response&&record.response<record.sent){warnings.push('Ответ раньше оффера: '+record.id);continue;}
   if(record.joined==='Да')record.status='Принят';
   managedOffers[record.id]=previous;
   if(!old||JSON.stringify(record)!==JSON.stringify(old)){operations.push({collection:'offers',id:record.id,value:record});summary[old?'updatedOffers':'newOffers']++;}
  }
 }
 for(const mapping of mappings){const job=state.jobs.find(v=>v.id===mapping.localId),member=state.settings.team.find(t=>t.name===mapping.owner);if(!job||job.owner!==mapping.owner){warnings.push('Проверьте ответственного: '+mapping.localId);continue;}
  const suffix='|'+mapping.localId+'|'+mapping.owner,dates=new Set([...counts.keys(),...Object.keys(managedCells),...diaryByKey.keys()].filter(key=>key.endsWith(suffix)).map(key=>key.slice(0,10)));
  for(const d of dates){
   if(!allowed(d,mapping))continue;const key=d+suffix,values=counts.get(key)||[0,0,0,0,0],old=diaryByKey.get(key),previous=managedCells[key];
   if(!counts.has(key)&&!old&&!previous)continue;
   const record=old?structuredClone(old):{id:'HF-D-'+digest(key).slice(0,24),date:d,jobId:mapping.localId,owner:mapping.owner,values:[null,null,null,null,null],note:'Хантфлоу: добавления, письма, переходы HR и оценка заказчиком. Просмотры резюме — вручную.'},tracked={...(previous||{}),values:[...(previous?.values||[null,null,null,null,null])]};
   for(const i of [1,2,3,4]){if(i===3&&!r.hr)continue;const current=record.values[i];if(current===null||previous?.values[i]!=null&&current===previous.values[i]){record.values[i]=values[i];tracked.values[i]=values[i];}else if(current!==values[i])summary.manualCellsKept++;}
   if(!old||JSON.stringify(old)!==JSON.stringify(record)){operations.push({collection:'diary',id:record.id,value:record});summary[old?'updatedDiary':'newDiary']++;managedCells[key]=tracked;}
  }
 }
 const tracking=stageTracking(state,config,caches);summary.newStageEvents=tracking.added;summary.totalStageEvents=tracking.data.events.length;summary.stages=tracking.data.stages.length;
 return {operations,managedCells,managedOffers,summary,attention,stageTracking:tracking.data,warnings:[...new Set(warnings)].slice(0,30)};
}
async function computePlan(db,pepper,config){const row=await stateRow(db),data=await db.prepare('SELECT payload FROM workspace WHERE id LIKE ? ORDER BY id LIMIT 5001').bind(cachePrefix(config.accountId)+'%').all();check(data.results.length<=5000,'Слишком много кандидатов для одного обновления',400);const caches=data.results.map(r=>unseal(r.payload,pepper));return {...planSync(row.data,config,caches),state:row};}
export async function previewSync(db,pepper,jobId){const {config:c}=await loadHuntflow(db,pepper);check(c?.sync?.job?.id===jobId&&['ready','done'].includes(c.sync.job.status),'Сначала дочитайте источник',409);check(c.sync.job.hash===mapHash(c,c.sync.job),'Связи изменились. Нужен новый запуск.',409);const plan=await computePlan(db,pepper,c);return {job:jobSummary(c).job,summary:plan.summary,attention:plan.attention,warnings:plan.warnings,autoApplyApproved:!!c.sync.autoApplyApproved,since:c.sync.job.readSince||c.sync.since,until:c.sync.job.until};}
export async function applySync(db,pepper,user,jobId,initialApproval=false){
 const first=await loadHuntflow(db,pepper);check(first.config?.sync?.job,'Нет готового обновления',400);
 return locked(db,first.config.accountId,async()=>{
  const record=await loadHuntflow(db,pepper),c=record.config,s=c.sync,j=s.job;
  check(j.id===jobId,'Запуск изменился',409);if(j.status==='done')return jobSummary(c);
  check(j.status==='ready'&&j.hash===mapHash(c,j),'Сначала дочитайте источник с текущими связями',409);check(s.autoApplyApproved||initialApproval,'Первый перенос должен подтвердить администратор',403);
  const plan=await computePlan(db,pepper,c);check(!plan.warnings.length,'Есть предупреждения. Проверьте предварительный результат.',409);
  const syncInfo=j.mode==='history'?plan.state.data.syncInfo:{provider:'Хантфлоу',since:s.since,date:moscowDay(j.until),linkedJobIds:[...new Set(j.mappings.map(m=>m.localId))].sort(),sourceVacancies:c.preview.length,unlinkedSource:c.preview.length-c.mappings.length,manualResumeViews:true,manualTrial:true};
  if(plan.operations.length||JSON.stringify(plan.state.data.syncInfo)!==JSON.stringify(syncInfo)||JSON.stringify(plan.state.data.stageTracking)!==JSON.stringify(plan.stageTracking)){const next=plan.operations.length?applyOperations(plan.state.data,{role:'admin',status:'active'},plan.operations):structuredClone(plan.state.data);next.syncInfo=syncInfo;next.stageTracking=plan.stageTracking;const result=await db.prepare('UPDATE workspace SET payload=?,version=version+1,updated_at=? WHERE id=? AND version=?').bind(JSON.stringify(next),Date.now(),'main',plan.state.version).run();check(result.meta.changes===1,'Данные изменились. Повторите применение — ручные правки будут учтены.',409);}
  s.managedCells=plan.managedCells;s.managedOffers=plan.managedOffers;s.autoApplyApproved=true;s.lastSuccessAt=new Date().toISOString();if(j.mode!=='history')s.lastDailyThrough=moscowDay(j.until);s.lastSummary=plan.summary;s.lastAttention=plan.attention;j.status='done';j.finishedAt=s.lastSuccessAt;
  await saveHuntflow(db,pepper,record);await db.prepare('INSERT INTO audit_log (id,account_id,action,resource,created_at) VALUES (?,?,?,?,?)').bind(randomBytes(16).toString('hex'),user.id,'huntflow_sync_applied',j.id,Date.now()).run();return jobSummary(c);
 });
}
