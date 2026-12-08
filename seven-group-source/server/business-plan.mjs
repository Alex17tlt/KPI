import {randomUUID} from 'node:crypto';
import {check,validDate} from './domain.mjs';
import {moscowDay} from './huntflow-sync.mjs';
const statuses=['planned','inProgress','waiting','done','canceled'];
const monthValid=value=>typeof value==='string'&&/^\d{4}-(0[1-9]|1[0-2])$/.test(value)&&validDate(value+'-01');
const text=(value,max)=>{check(typeof value==='string'&&value.trim().length<=max,'Проверьте текст задачи',400);return value.trim();};
export function businessMetrics(board,month,today=moscowDay(Date.now())){
 check(monthValid(month),'Выберите месяц',400);const tasks=(board.initiatives||[]).filter(t=>t.month===month&&t.status!=='canceled'),done=tasks.filter(t=>t.status==='done'),steps=tasks.flatMap(t=>t.steps),finished=steps.filter(s=>s.done),known=done.filter(t=>t.deadline&&t.doneDay),onTime=known.filter(t=>t.doneDay<=t.deadline);
 return {month,total:tasks.length,done:done.length,completion:tasks.length?done.length/tasks.length*100:null,overdue:tasks.filter(t=>t.status!=='done'&&t.deadline<today).length,steps:steps.length,stepsDone:finished.length,onTime:onTime.length,onTimeTotal:known.length,onTimeRate:known.length?onTime.length/known.length*100:null};
}
export function changeBusinessPlan(board,action,value,now=new Date().toISOString()){
 const next=structuredClone(board);next.initiatives||=[];const old=next.initiatives.find(t=>t.id===value.id),today=moscowDay(now);
 if(action==='initiative'){
  check(!value.id||old,'Задача не найдена',404);const task={id:old?.id||randomUUID(),title:text(value.title,180),month:value.month,deadline:value.deadline,status:value.status||'planned',priority:value.priority||'P2',description:text(value.description||'',6000),progressNote:old?.progressNote||'',assignedBy:old?.assignedBy||value.assignedBy,createdAt:old?.createdAt||now,updatedAt:now,steps:[]};
  check(task.title&&monthValid(task.month)&&task.deadline&&validDate(task.deadline)&&statuses.includes(task.status)&&['P1','P2','P3','P4'].includes(task.priority),'Укажите название, месяц, дедлайн и статус',400);check(Array.isArray(value.steps)&&value.steps.length<=50,'Не больше 50 этапов в задаче',400);
  const seen=new Set();for(const input of value.steps){const previous=old?.steps.find(s=>s.id===input.id);check(!input.id||previous,'Этап не найден',400);const step={id:previous?.id||randomUUID(),title:text(input.title,180),deadline:input.deadline||'',done:previous?.done||false,doneAt:previous?.doneAt||null};check(step.title&&validDate(step.deadline)&&(!step.deadline||step.deadline<=task.deadline)&&!seen.has(step.id),'Проверьте название и срок этапа: он не позже срока задачи',400);seen.add(step.id);task.steps.push(step);}
  check(task.status!=='done'||task.steps.every(s=>s.done),'Перед завершением задачи отметьте все этапы',400);if(task.status==='done'){task.doneAt=old?.status==='done'?old.doneAt:now;task.doneDay=old?.status==='done'?old.doneDay:today;}else{task.doneAt=null;task.doneDay='';}
  if(old){task.history=[...(old.history||[]),{at:now,title:old.title,month:old.month,deadline:old.deadline,status:old.status,steps:old.steps}].slice(-30);next.initiatives[next.initiatives.indexOf(old)]=task;}else{check(next.initiatives.length<1000,'Слишком много задач в плане',400);next.initiatives.push(task);}
 }else if(action==='initiativeStep'){
  check(old,'Задача не найдена',404);check(old.status!=='canceled','Отменённая задача не меняется',400);const step=old.steps.find(s=>s.id===value.stepId);check(step,'Этап не найден',404);check(typeof value.done==='boolean','Проверьте отметку этапа',400);step.done=value.done;step.doneAt=value.done?(step.doneAt||now):null;
  if(old.steps.every(s=>s.done)){old.status='done';old.doneAt=old.doneAt||now;old.doneDay=old.doneDay||today;}else if(old.status==='done'){old.status='inProgress';old.doneAt=null;old.doneDay='';}else if(old.status==='planned'&&value.done)old.status='inProgress';old.updatedAt=now;
 }else if(action==='initiativeProgress'){
  check(old,'Задача не найдена',404);check(['planned','inProgress','waiting','done'].includes(value.status)&&old.status!=='canceled','Проверьте статус',400);check(value.status!=='done'||old.steps.every(s=>s.done),'Сначала выполните все этапы',400);old.progressNote=text(value.progressNote||'',6000);old.status=value.status;old.updatedAt=now;old.doneAt=value.status==='done'?(old.doneAt||now):null;old.doneDay=value.status==='done'?(old.doneDay||today):'';
 }else check(false,'Неизвестное действие',400);
 return next;
}
