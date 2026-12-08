export const ADMIN_EMAIL = 'ainna.ceo@gmail.com';
export const COLLECTIONS = ['jobs','offers','diary'];
export class AppError extends Error { constructor(status,message){super(message);this.status=status;} }
export function check(condition,message='Недостаточно прав',status=403){if(!condition)throw new AppError(status,message);}
export const safeUser=u=>({id:u.id,email:u.email,name:u.name,role:u.role,status:u.status,recruiter:u.recruiter||''});
const jobFields=['id','title','places','owner','priority','position','grade','direction','dept','manager','type','stage','opened','sla','planned','importAge','bonus','canceled','note','pauseStart','pausedDays'];
const offerFields=['id','sent','name','jobId','jobTitle','owner','source','salary','expect','response','status','reason','start','joined','trialMonths','trialEnd','trialResult','trialAt','note','trialNote','replacement','paid','bonusPayments'];
const diaryFields=['id','date','jobId','owner','values','note'];
const fields={jobs:jobFields,offers:offerFields,diary:diaryFields};
const isNumber=(x,min=0,max=100000)=>typeof x==='number'&&Number.isFinite(x)&&x>=min&&x<=max;
export function validDate(v){return v===''||typeof v==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(v)&&Number.isFinite(Date.parse(v+'T12:00:00Z'))&&new Date(v+'T12:00:00Z').toISOString().slice(0,10)===v;}
function validateBonusPayments(payments, paid) {
 check(Array.isArray(payments)&&payments.length<=200,'Проверьте список выплат',400);
 const today=new Intl.DateTimeFormat('sv-SE',{timeZone:'Europe/Moscow',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());
 const ids=new Set();
 let total=0;
 const entries=payments.map(entry=>{
  check(entry&&typeof entry.id==='string'&&/^[A-Za-z0-9_-]{1,90}$/.test(entry.id)&&!ids.has(entry.id),'Повтор или неверный номер выплаты',400);
  check(entry.date&&validDate(entry.date)&&entry.date>='1900-01-01'&&entry.date<=today,'Укажите фактическую дату выплаты',400);
  check(Number.isInteger(entry.cents)&&entry.cents>0&&entry.cents<=10000000,'Проверьте сумму выплаты',400);
  ids.add(entry.id);
  total+=entry.cents;
  return {id:entry.id,date:entry.date,cents:entry.cents};
 });
 check(total<=Math.round(paid*100),'Общая сумма выплат меньше суммы записей в реестре',400);
 return entries;
}
export function validateRecord(kind,value){
 check(value&&typeof value==='object'&&!Array.isArray(value),'Некорректная запись',400);
 const out=Object.fromEntries(fields[kind].filter(k=>Object.hasOwn(value,k)).map(k=>[k,value[k]]));
 check(typeof out.id==='string'&&/^[A-Za-z0-9_.-]{1,90}$/.test(out.id),'Некорректный ID',400);
 check(typeof out.owner==='string'&&out.owner.length>0&&out.owner.length<100,'Укажите рекрутера',400);
 for(const [k,v]of Object.entries(out))if(typeof v==='string')check(v.length<5000,'Слишком длинный текст',400);
 if(kind==='jobs'){
  check(typeof out.title==='string'&&out.title.trim().length>0&&out.title.length<=150,'Укажите название вакансии',400);
  check(Number.isInteger(out.places)&&out.places>0&&out.places<=500&&isNumber(out.sla,1,500),'Проверьте места и SLA',400);
  check(['Critical','High','Medium','Low'].includes(out.priority),'Некорректный приоритет',400);
  for(const k of ['opened','planned','canceled','pauseStart'])check(validDate(out[k]||''),'Некорректная дата',400);
  check(out.opened&&out.planned&&out.planned>=out.opened,'Проверьте даты вакансии',400);
  check(isNumber(out.pausedDays||0,0,10000)&&isNumber(out.bonus||0,0,100000),'Некорректные параметры',400);
 }else if(kind==='offers'){
  check(typeof out.name==='string'&&out.name.trim().length>0&&typeof out.jobId==='string','Укажите кандидата и вакансию',400);
  check(['В ожидании ответа','Принят','Отклонён','Отозван компанией'].includes(out.status),'Некорректный статус оффера',400);
  check(['','Да','Нет'].includes(out.joined)&&['','Пройден','Не пройден'].includes(out.trialResult),'Некорректный статус выхода или ИС',400);
  check(isNumber(out.paid)&&Number.isInteger(out.trialMonths)&&out.trialMonths>=1&&out.trialMonths<=12,'Проверьте бонус и длительность ИС',400);
  if(Object.hasOwn(out,'bonusPayments'))out.bonusPayments=validateBonusPayments(out.bonusPayments,out.paid);
  for(const k of ['sent','response','start','trialEnd','trialAt'])check(validDate(out[k]||''),'Некорректная дата',400);
  check(out.sent,'Укажите дату оффера',400);
 }else{
  check(out.date&&validDate(out.date)&&typeof out.jobId==='string','Проверьте дату и вакансию',400);
  check(Array.isArray(out.values)&&out.values.length===5&&out.values.every(v=>v===null||Number.isInteger(v)&&isNumber(v)),'Показатели должны быть неотрицательными целыми числами',400);
 }
 return out;
}
export function validateSettings(s){
 check(s?.stageTargets==null||typeof s.stageTargets==='object'&&!Array.isArray(s.stageTargets)&&Object.keys(s.stageTargets).length<=200&&Object.entries(s.stageTargets).every(([k,v])=>/^\d+$/.test(k)&&isNumber(v,0,100000)),'Проверьте нормы этапов Хантфлоу',400);
 check(s?.qualityTarget==null||isNumber(s.qualityTarget,0,100),'Цель качества ИС должна быть от 0 до 100%',400);
 check(s&&Array.isArray(s.team)&&s.team.length<100&&Array.isArray(s.positions)&&s.positions.length>0&&s.positions.length<100&&Array.isArray(s.matrix)&&s.matrix.length>0,'Некорректные настройки',400);
 check(s.team.every(t=>typeof t.name==='string'&&t.name.length>0&&t.name.length<100&&['Рекрутер','Руководитель','Агентство','HR PP','HR BP'].includes(t.role)&&typeof t.bonus==='boolean'&&validDate(t.start||'')&&validDate(t.end||'')),'Проверьте команду',400);
 check(s.team.every(t=>(t.archived===undefined||typeof t.archived==='boolean')&&validDate(t.archivedOn||'')&&(!t.archived||t.archivedOn&&t.end===t.archivedOn&&(!t.start||t.end>=t.start))&&(t.membershipHistory===undefined||Array.isArray(t.membershipHistory)&&t.membershipHistory.length<=200&&t.membershipHistory.every(h=>h&&['archive','restore'].includes(h.action)&&h.date&&validDate(h.date)&&['start','end','archivedOn'].every(k=>validDate(h[k]||''))))),'Проверьте даты и историю архива сотрудника',400);
 check(new Set(s.team.map(t=>t.name)).size===s.team.length,'Имена участников повторяются',400);
 check(s.positions.every(p=>typeof p.name==='string'&&isNumber(p.sla,1,500))&&s.matrix.every(m=>typeof m.grade==='string'&&isNumber(m.infra)&&(isNumber(m.buying)||m.grade==='C-level'&&m.buying===null)),'Проверьте SLA и бонусы',400);
 check(Array.isArray(s.norms)&&s.norms.length===6&&s.norms.every(n=>isNumber(n,.0001))&&Array.isArray(s.weights)&&s.weights.length===6&&s.weights.every(n=>isNumber(n,0,1))&&Math.abs(s.weights.reduce((a,b)=>a+b,0)-1)<.001,'Проверьте нормативы и веса',400);
 check(Array.isArray(s.holidays)&&s.holidays.length<1000&&s.holidays.every(validDate)&&isNumber(s.part1,0,1)&&isNumber(s.part2,0,1)&&Math.abs(s.part1+s.part2-1)<.001&&validDate(s.bonusStart),'Проверьте календарь и бонусы',400);
 check(s.priorities&&['Critical','High','Medium','Low'].every(p=>isNumber(s.priorities[p],.01,100)),'Проверьте приоритеты',400);
 return structuredClone(s);
}
export function scopeState(full,user){
 if(user.role==='admin')return structuredClone(full);
 if(['hrpp','hrbp'].includes(user.role)&&!user.recruiter){check(user.status==='active');return {version:full.version,source:{title:full.source.title,asOf:full.source.asOf},settings:{...full.settings,team:[]},jobs:[],offers:[],diary:[],stageTracking:null,syncInfo:null,updatedAt:full.updatedAt};}
 const name=user.recruiter;
 check(name&&user.status==='active');
 const ownedJobs=new Set(full.jobs.filter(j=>j.owner===name).map(j=>j.id));
 const offers=full.offers.filter(o=>o.owner===name||ownedJobs.has(o.jobId)).map(o=>{
  if(o.owner===name)return o;
  const {bonusPayments,...offer}=o;
  return offer;
 });
 const referenced=new Set(offers.filter(o=>o.owner===name).map(o=>o.jobId));
 const jobs=full.jobs.filter(j=>ownedJobs.has(j.id)||referenced.has(j.id)).map(j=>ownedJobs.has(j.id)?j:{...j,note:'',manager:''});
 const syncInfo=full.syncInfo?{provider:full.syncInfo.provider,since:full.syncInfo.since,date:full.syncInfo.date,linkedJobIds:full.syncInfo.linkedJobIds.filter(id=>ownedJobs.has(id)),manualResumeViews:true,manualTrial:true}:null;
 const stageTracking=full.stageTracking?{...full.stageTracking,events:full.stageTracking.events.filter(e=>e.owner===name)}:null;
 return {version:full.version,source:{title:full.source.title,asOf:full.source.asOf},settings:{...full.settings,team:full.settings.team.filter(t=>t.name===name)},jobs,offers,diary:full.diary.filter(d=>d.owner===name),syncInfo,stageTracking,updatedAt:full.updatedAt};
}
export function applyOperations(full,user,operations){
 check(!['hrpp','hrbp'].includes(user.role)||user.recruiter,'У сотрудника HR нет привязанного профиля подбора');
 check(Array.isArray(operations)&&operations.length>0&&operations.length<=10000,'Некорректный список изменений',400);
 const next=structuredClone(full),admin=user.role==='admin';
 for(const op of operations){
  check(op&&[...COLLECTIONS,'settings','source'].includes(op.collection),'Неизвестный раздел',400);
  if(op.collection==='settings'){check(admin);next.settings=validateSettings(op.value);continue;}
  if(op.collection==='source'){check(admin);check(op.value&&validDate(op.value.asOf)&&typeof op.value.title==='string','Некорректный источник',400);next.source={title:op.value.title.slice(0,200),asOf:op.value.asOf,url:full.source.url||''};continue;}
  const kind=op.collection,list=next[kind],idx=list.findIndex(x=>x.id===op.id),old=idx>=0?list[idx]:null;
  if(op.delete){check(admin);check(old,'Запись не найдена',404);list.splice(idx,1);continue;}
  const record=validateRecord(kind,op.value);check(record.id===op.id,'ID не совпадает',400);
  if(!admin&&kind==='offers'&&!Object.hasOwn(record,'bonusPayments')&&old?.bonusPayments)record.bonusPayments=validateBonusPayments(old.bonusPayments,record.paid);
  if(!admin){
   check(record.owner===user.recruiter&&(!old||old.owner===user.recruiter));
   if(kind==='jobs'&&old)check(['id','owner','grade','direction','bonus','places','sla','opened','planned','canceled','pauseStart','pausedDays','importAge'].every(k=>JSON.stringify(old[k])===JSON.stringify(record[k])),'Условия заявки и назначение меняет администратор');
   if(kind==='jobs'&&!old)throw new AppError(403,'Новые заявки создаёт администратор');
   if(kind!=='jobs')check(next.jobs.some(j=>j.id===record.jobId&&(j.owner===user.recruiter||old?.owner===user.recruiter&&old.jobId===record.jobId)),'Нет доступа к вакансии');
   if(kind==='offers')check(record.paid===(old?.paid||0)&&JSON.stringify(record.bonusPayments||[])===JSON.stringify(old?.bonusPayments||[]),'Выплаты отмечает администратор');
  }
  if(kind!=='jobs')check(next.jobs.some(j=>j.id===record.jobId)||old&&old.jobId===record.jobId,'Вакансия не найдена',400);
  if(kind==='offers'){
   const changed=k=>!old||old[k]!==record[k],today=new Date().toISOString().slice(0,10);
   check(record.joined!=='Да'||record.status==='Принят'&&record.start&&record.start<=today,'Для выхода нужны принятый оффер и фактическая дата',400);
   check(!record.response||record.response>=record.sent||!changed('response')&&!changed('sent'),'Ответ раньше оффера',400);
   check(!record.start||record.start>=record.sent||!changed('start')&&!changed('sent'),'Выход раньше оффера',400);
   if(record.trialResult&&(changed('trialResult')||changed('trialAt')))check(record.joined==='Да'&&record.trialAt,'Укажите дату итога ИС и подтвердите выход',400);
   check(!record.trialEnd||!record.start||record.trialEnd>=record.start||!changed('trialEnd')&&!changed('start'),'ИС заканчивается раньше выхода',400);
   check(!record.replacement||record.replacement!==record.id&&next.offers.some(o=>o.id===record.replacement&&o.trialResult==='Не пройден'),'Проверьте исходный оффер замены',400);
  }
  if(kind==='diary')check(!list.some(d=>d.id!==record.id&&d.date===record.date&&d.jobId===record.jobId&&d.owner===record.owner),'Запись за этот день уже существует. Обновите страницу.',409);
  if(old)list[idx]=record;else list.push(record);
 }
 next.updatedAt=new Date().toISOString();
 return next;
}
