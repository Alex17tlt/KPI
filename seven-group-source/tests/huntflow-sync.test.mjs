import assert from 'node:assert/strict';
import {normalizeCandidate,planSync,moscowDay,rulesFromStatuses,previousMoscowDayEnd} from '../server/huntflow-sync.mjs';
let n=0;const eq=(a,b)=>{assert.deepEqual(a,b);n++;};
const rules={touch:2,hr:3,customer:4,offered:5,accepted:6,actual:7,rejected:8,manualTrial:true};
const mapping={remoteId:101,localId:'J',owner:'A'},until='2026-11-04T20:00:00Z';
const state={settings:{team:[{name:'A',start:'2026-11-01',end:'',role:'Рекрутер'}],trial:3,holidays:[]},jobs:[{id:'J',owner:'A',title:'Job',opened:'2026-11-01'}],offers:[],diary:[{id:'D',date:'2026-11-04',jobId:'J',owner:'A',values:[11,null,7,null,null],note:'Ручная заметка'}]};
const config={accountId:77,mappings:[mapping],sync:{since:'2026-11-04',rules,managedCells:{},managedOffers:{},job:{hash:'fixture',until,mappings:[mapping]}}};
let id=0;const event=(status,created,extra={})=>({id:++id,type:'STATUS',vacancy:101,status,created,...extra});
const logs=[event(1,'2026-11-04T09:00:00+03:00',{type:'VACANCY-ADD'}),event(1,'2026-11-04T09:00:00+03:00'),event(2,'2026-11-04T10:00:00+03:00'),event(3,'2026-11-04T11:00:00+03:00'),event(4,'2026-11-04T12:00:00+03:00'),event(5,'2026-11-04T13:00:00+03:00'),event(6,'2026-11-04T14:00:00+03:00',{employment_date:'2026-11-07'}),event(3,'2026-11-05T10:00:00+03:00'),event(7,'2026-11-07T10:00:00+03:00',{employment_date:'2026-11-07'})];
logs.push(logs[2]);
const cache={...normalizeCandidate({id:123,first_name:'Иван',last_name:'Петров',created:'2026-11-04T09:00:00+03:00',links:[{vacancy:101,updated:'2026-11-07T10:00:00+03:00'}]},logs,rules,'2026-11-04'),hash:'fixture'};
eq(moscowDay('2026-11-03T22:30:00Z'),'2026-11-04');
eq(previousMoscowDayEnd('2026-11-05T07:00:00Z'),'2026-11-04T20:59:59.999Z');
eq(previousMoscowDayEnd('2026-11-04T21:00:00Z'),'2026-11-04T20:59:59.999Z');
eq(previousMoscowDayEnd('2026-11-04T20:59:59Z'),'2026-11-03T20:59:59.999Z');
eq(previousMoscowDayEnd('2027-01-01T07:00:00Z'),'2026-12-31T20:59:59.999Z');
eq(previousMoscowDayEnd('2028-03-01T07:00:00Z'),'2028-02-29T20:59:59.999Z');
eq(cache.events.filter(e=>e.id===logs[2].id).length,1);
let plan=planSync(state,config,[cache]);
eq(plan.summary.newOffers,1);eq(plan.summary.updatedDiary,1);eq(plan.summary.manualCellsKept,1);
const diary=plan.operations.find(o=>o.collection==='diary').value,offer=plan.operations.find(o=>o.collection==='offers').value;
eq(diary.values,[11,1,7,1,1]);eq(diary.note,'Ручная заметка');eq(offer.joined,'');eq(offer.status,'Принят');eq(offer.start,'2026-11-07');eq(offer.trialResult,'');eq(offer.paid,0);
const after=structuredClone(state);after.diary=[diary];after.offers=[offer];const next=structuredClone(config);next.sync.managedCells=plan.managedCells;next.sync.managedOffers=plan.managedOffers;
eq(planSync(after,next,[cache]).operations.length,0); // Replaying the same source never adds duplicates.
next.sync.job.until='2026-11-07T20:00:00Z';plan=planSync(after,next,[cache]);
eq(plan.operations.find(o=>o.collection==='offers').value.joined,'Да');eq(plan.operations.find(o=>o.collection==='diary'&&o.value.date==='2026-11-05').value.values[3],1);
const manual=structuredClone(after);manual.offers[0].joined='Да';manual.offers[0].start='2026-11-07';manual.offers[0].trialResult='Не пройден';manual.offers[0].trialAt='2026-11-07';manual.offers[0].paid=50;manual.offers[0].note='Ручная пометка';manual.diary[0].values[1]=9;
plan=planSync(manual,next,[cache]);const changed=plan.operations.find(o=>o.collection==='offers')?.value||manual.offers[0];
eq(changed.trialResult,'Не пройден');eq(changed.trialAt,'2026-11-07');eq(changed.paid,50);eq(changed.note,'Ручная пометка');eq(plan.operations.some(o=>o.collection==='diary'&&o.id==='D'&&o.value.values[1]!==9),false);
const oldContact=structuredClone(cache);oldContact.events.push(event(2,'2026-11-03T10:00:00+03:00'));const clean=structuredClone(state);clean.diary=[];
plan=planSync(clean,config,[oldContact]);eq(plan.operations.find(o=>o.collection==='diary').value.values[2],0); // First contact is counted once, not every repeated email stage.
const other=structuredClone(cache);other.firstAddition.vacancy=999;plan=planSync(clean,config,[other]);eq(plan.operations.find(o=>o.collection==='diary').value.values[1],0); // An unassigned shared funnel does not create someone's personal KPI.
const noDate=structuredClone(cache);noDate.events=[event(5,'2026-11-04T12:00:00+03:00'),event(7,'2026-11-04T13:00:00+03:00')];plan=planSync(clean,config,[noDate]);eq(plan.summary.missingStartDates,1);eq(plan.operations.find(o=>o.collection==='offers').value.joined,'');
const removed=structuredClone(cache);removed.hash='other-mapping';eq(planSync(clean,config,[removed]).operations.length,0);
const historical=structuredClone(cache);historical.events=[event(5,'2026-11-03T12:00:00+03:00'),event(7,'2026-11-04T13:00:00+03:00',{employment_date:'2026-11-04'})];
plan=planSync(clean,config,[historical]);eq(plan.summary.newOffers,0);eq(plan.summary.ambiguousCandidates,1); // An old offer missing from the snapshot needs a manual link, not a duplicate.
const withMiddle=structuredClone(cache);withMiddle.name='Петров Иван Сергеевич';const oldName=structuredClone(after);oldName.offers[0].id='MANUAL-O';oldName.offers[0].name='Иван Петров';
plan=planSync(oldName,config,[withMiddle]);eq(plan.summary.newOffers,0);eq(plan.managedOffers['MANUAL-O']._sourceKey,'HF-O-77-123-101');
const namesake=structuredClone(withMiddle);namesake.id=124;namesake.name='Петров Иван Петрович';plan=planSync(oldName,config,[withMiddle,namesake]);eq(plan.summary.newOffers,0);eq(plan.summary.updatedOffers,0);eq(plan.summary.ambiguousCandidates,2);
const statuses=['Отправлено письмо','Интервью с HR','Оценка заказчиком','Выставлен оффер','Оффер принят','Вышел на работу','Отказ'].map((name,i)=>({id:i+1,name,type:name==='Оффер принят'?'hired':'user'}));
eq(rulesFromStatuses(statuses).accepted,5);eq(rulesFromStatuses(statuses).actual,6); // The provider's hired type is deliberately ignored.
console.log(n+' source event, Moscow date, deduplication, manual-field protection and actual-start checks passed.');
