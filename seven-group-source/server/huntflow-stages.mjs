import {check} from './domain.mjs';
const dayFormat=new Intl.DateTimeFormat('en-CA',{timeZone:'Europe/Moscow',year:'numeric',month:'2-digit',day:'2-digit'});
export function mergeStageRanges(ranges){const sorted=ranges.filter(r=>r?.from&&r?.to&&r.from<=r.to).sort((a,b)=>a.from.localeCompare(b.from)),merged=[];for(const r of sorted){const last=merged.at(-1),next=last&&new Date(Date.parse(last.to+'T12:00:00Z')+86400000).toISOString().slice(0,10);if(last&&r.from<=next){if(r.to>last.to)last.to=r.to;}else merged.push({...r});}return merged;}
// Source activity is separate from confirmed employment and manual probation outcomes.
export function stageTracking(state,config,caches){
 const sync=config.sync,job=sync.job,existing=state.stageTracking||{},byId=new Map((existing.events||[]).map(e=>[e.id,e]));
 const stages=new Map((existing.stages||[]).map(s=>[s.id,s]));
 for(const s of sync.stages||[])stages.set(s.id,{id:s.id,name:s.name,type:s.type||'user',removed:!!s.removed});
 const mappings=new Map(job.mappings.map(m=>[m.remoteId,m]));let added=0,unattributed=0;
 const since=job.readSince||sync.since;
 for(const cache of caches){
  if(cache.hash!==job.hash)continue;
  const events=[...new Map(cache.events.filter(e=>Date.parse(e.created)<=Date.parse(job.until)).map(e=>[e.id,e])).values()].sort((a,b)=>Date.parse(a.created)-Date.parse(b.created)||a.id-b.id),previous=new Map();
  for(const e of events){
   if(!Number.isSafeInteger(e.status))continue;
   const m=mappings.get(e.vacancy),date=dayFormat.format(new Date(e.created)),from=previous.get(e.vacancy)??null;
   if(e.type==='STATUS')previous.set(e.vacancy,e.status);
   const duplicateAdd=e.type==='VACANCY-ADD'&&events.some(x=>x.type==='STATUS'&&x.vacancy===e.vacancy&&x.status===e.status&&x.created===e.created);
   if(!m||date<since||duplicateAdd||!['STATUS','VACANCY-ADD'].includes(e.type))continue;
   if(!stages.has(e.status))stages.set(e.status,{id:e.status,name:'Этап #'+e.status,type:'user',removed:true});
   const id='HF-E-'+config.accountId+'-'+e.id;
   // Preserve the owner/job recorded at first import even after reassignment.
   if(!byId.has(id)){const member=state.settings.team.find(t=>t.name===m.owner),confirmed=member&&(!member.start||date>=member.start)&&(!member.end||date<=member.end);byId.set(id,{id,sourceId:e.id,candidateId:cache.id,candidate:cache.name,jobId:m.localId,owner:confirmed?m.owner:'',attribution:confirmed?'vacancy-mapping':'outside-employment',stageId:e.status,fromStageId:e.type==='VACANCY-ADD'?null:from,date,at:e.created,type:e.type});added++;if(!confirmed)unattributed++;}
  }
 }
 check(byId.size<=50000,'История превысила лимит: требуется архивирование перед обновлением',409);
 const prior=existing.ranges||(existing.since&&existing.until?[{from:existing.since,to:dayFormat.format(new Date(existing.until))}]:[]),ranges=mergeStageRanges([...prior,{from:since,to:dayFormat.format(new Date(job.until))}]);
 const until=existing.until&&Date.parse(existing.until)>Date.parse(job.until)?existing.until:job.until;
 return {data:{provider:'Хантфлоу',since:ranges[0]?.from||since,until,ranges,lastDailyThrough:job.mode==='history'?existing.lastDailyThrough||null:dayFormat.format(new Date(job.until)),stages:[...stages.values()],events:[...byId.values()].sort((a,b)=>a.at.localeCompare(b.at)||a.sourceId-b.sourceId)},added,unattributed};
}
