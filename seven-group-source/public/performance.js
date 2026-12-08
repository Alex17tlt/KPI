// Plans use the business calendar. Recorded activity remains separate from reporting coverage.
function controlWorkdays(from,to){let n=0;if(!from||!to||from>to)return 0;for(let d=from;d<=to;d=addDays(d,1))if(workday(d))n++;return n;}
function controlPeriod(member){
 const history=[...db.diary.map(d=>d.date),...db.jobs.map(j=>j.opened),...db.offers.map(o=>o.sent)].filter(Boolean).sort();
 let from=month==='all'?(member.start||history[0]||TODAY):month+'-01';
 if(member.start&&member.start>from)from=member.start;if(db.stageTracking?.since&&db.stageTracking.since>from)from=db.stageTracking.since;
 const fullEnd=month==='all'?TODAY:addDays(addMonths(month+'-01',1),-1);
 const end=member.end&&member.end<fullEnd?member.end:fullEnd,to=end<TODAY?end:TODAY;
 return {from,to,end,elapsed:(()=>{let n=0;for(let d=from;d<=to;d=addDays(d,1))if(workday(d)&&stageCovered(d))n++;return n;})(),total:controlWorkdays(from,end)};
}
function controlData(name){
 const member=db.settings.team.find(t=>t.name===name);if(!member)return null;
 const period=controlPeriod(member),rows=db.diary.filter(d=>d.owner===name&&d.date>=period.from&&d.date<=period.to);
 const facts=[0,1,2,3,4].map(i=>sum(rows,d=>d.values[i]));
 facts.push(db.offers.filter(o=>o.owner===name&&o.joined==='Да'&&o.start&&o.start>=period.from&&o.start<=period.to).length);
 const observed=[0,1,2,3,4].map(i=>new Set(rows.filter(d=>d.values[i]!=null&&workday(d.date)).map(d=>d.date)).size);
 const plans=db.settings.norms.map(n=>n*period.elapsed),targets=db.settings.norms.map(n=>n*period.total);
 const jobs=db.jobs.filter(j=>j.owner===name),active=jobs.filter(isActive);
 const closures=jobs.filter(j=>jobState(j)==='closed'&&inPeriod(vacancyClosedAt(j)));
 const known=closures.filter(j=>j.planned&&vacancyClosedAt(j)>=j.opened),onTime=known.filter(j=>vacancyClosedAt(j)<=j.planned);
 return {member,period,rows,facts,observed,plans,targets,jobs,active,closures,known,onTime,late:active.filter(overdue),paused:jobs.filter(j=>jobState(j)==='paused')};
}
const controlNumber=n=>Number(n.toFixed(2)).toLocaleString('ru-RU');
function controlProgress(fact,plan){
 const ratio=plan>0?fact/plan:null;
 return `<div class="control-progress"><b>${ratio==null?'—':Math.round(ratio*100)+'%'}</b><span class="control-track" aria-hidden="true"><i style="width:${ratio==null?0:Math.max(0,Math.min(100,ratio*100))}%"></i></span></div>`;
}
function recruiterKpi(r){return controlPanel([r.member.name]);}
function syncCoverage(names,critical=false){if(!db.syncInfo)return '';const jobs=db.jobs.filter(j=>names.includes(j.owner)&&isActive(j)&&(!critical||j.priority==='Critical')),linked=jobs.filter(j=>db.syncInfo.linkedJobIds.includes(j.id));return `<p class="section-note">Хантфлоу связан с ${linked.length} из ${jobs.length} ${critical?'Critical-':''}вакансий в работе. Остальные ведутся вручную. Просмотры резюме и итоги ИС — вручную. Данные импорта: ${fmt(db.syncInfo.date)}.</p>`;}
function controlPanel(names,includeStages=true){
 const data=names.map(controlData).filter(Boolean),normed=data.filter(r=>isRecruitingMember(r.member));
 const facts=[0,1,2,3,4,5].map(i=>sum(normed,r=>r.facts[i])),plans=[0,1,2,3,4,5].map(i=>sum(normed,r=>r.plans[i])),targets=[0,1,2,3,4,5].map(i=>sum(normed,r=>r.targets[i]));
 const elapsed=sum(normed,r=>r.period.elapsed),known=data.flatMap(r=>r.known),onTime=data.flatMap(r=>r.onTime),active=data.flatMap(r=>r.active),late=data.flatMap(r=>r.late);
 const single=data.length===1;
 const summary=stats([{label:'Закрытия в срок SLA',value:pct(onTime.length,known.length),icon:'target',note:onTime.length+' из '+known.length+' закрытых заявок с датами'},{label:'Просрочено сейчас',value:late.length,icon:'alert',note:'из '+active.length+' вакансий в работе'},{label:'Critical в работе',value:active.filter(j=>j.priority==='Critical').length,icon:'briefcase',note:late.filter(j=>j.priority==='Critical').length+' с просроченным SLA'},{label:'Рабочих дней для плана',value:elapsed,icon:'calendar',note:single?'с начала периода по сегодня':'сумма по рекрутерам с учётом дат работы'}]);
 const kpi=includeStages?stageTable(names):'';
 const slaJobs=[...active,...data.flatMap(r=>r.closures)].sort((a,b)=>Number(overdue(b))-Number(overdue(a))||(a.planned||'9999').localeCompare(b.planned||'9999'));
 const sla=panel('SLA · сроки вакансий','Текущие заявки и закрытия выбранного периода',`<div class="table-wrap"><table><thead><tr><th>Вакансия / рекрутер</th><th>Приоритет</th><th>План</th><th>Факт закрытия</th><th>Соблюдение срока</th></tr></thead><tbody>${slaJobs.map(j=>{const closed=jobState(j)==='closed',at=closed?vacancyClosedAt(j):'',lateDays=j.planned?Math.max(0,days(j.planned,at||TODAY)):0;return `<tr><td><button class="table-name-button" data-job="${esc(j.id)}"><span class="job-name">${esc(j.title)}</span><span class="job-meta">${esc(j.id)} · ${esc(j.owner)}</span></button></td><td>${pill(j.priority,j.priority==='Critical'?'danger':'neutral')}</td><td>${fmt(j.planned)}<span class="job-meta">${j.sla} раб. дней</span></td><td>${closed?fmt(at):'В работе'}</td><td>${!j.planned||closed&&!at?pill('Не хватает дат','neutral'):lateDays?pill((closed?'Закрыта позже на ':'Просрочено на ')+lateDays+' кал. дн.','danger'):pill(closed?'Закрыта в срок':'Срок не наступил',closed?'green':'neutral')}</td></tr>`}).join('')}</tbody></table>${!slaJobs.length?empty('В этом срезе нет заявок'):''}</div><div class="panel-foot">Срок — плановая дата в карточке, рассчитанная по рабочим дням или уточнённая администратором. Закрытие — выход на последнее нужное место. На стопе: ${sum(data,r=>r.paused.length)}; эти заявки не считаются текущей просрочкой. SLA отдельных этапов требует истории переходов кандидатов.</div>`);
 return `<section class="control-section" aria-label="Контроль KPI и SLA">${summary}${kpi}<div class="recruiter-section">${sla}</div></section>`;
}
function effortValue(rows){return sum(rows,d=>sum(d.values,(v,i)=>v==null?0:v/db.settings.norms[i]*db.settings.weights[i]));}
function criticalData(name){
 const r=controlData(name);if(!r)return null;
 const linked=r.rows.filter(d=>jobBy(d.jobId)),criticalRows=linked.filter(d=>jobBy(d.jobId).priority==='Critical');
 const totalEffort=effortValue(linked),criticalEffort=effortValue(criticalRows),weight=sum(r.active,j=>db.settings.priorities[j.priority]||0),criticalWeight=sum(r.active.filter(j=>j.priority==='Critical'),j=>db.settings.priorities[j.priority]||0);
 const ids=new Set(criticalRows.map(d=>d.jobId));r.active.filter(j=>j.priority==='Critical').forEach(j=>ids.add(j.id));
 // Include historical results owned by this recruiter even when the vacancy was reassigned.
 const offers=db.offers.filter(o=>o.owner===name&&jobBy(o.jobId)?.priority==='Critical');
 offers.filter(o=>inPeriod(o.sent)||o.joined==='Да'&&o.start<=TODAY&&inPeriod(o.start)).forEach(o=>ids.add(o.jobId));
 const jobs=[...ids].map(jobBy).filter(Boolean).map(j=>{
  const rows=criticalRows.filter(d=>d.jobId===j.id),ofs=offers.filter(o=>o.jobId===j.id);
  const lastDates=[...db.diary.filter(d=>d.owner===name&&d.jobId===j.id&&d.date<=TODAY&&d.values.some(v=>v>0)).map(d=>d.date),...ofs.flatMap(o=>[o.sent,o.response,o.joined==='Да'?o.start:'']).filter(d=>d&&d<=TODAY)].sort();
  const last=lastDates.at(-1)||'';
  return {job:j,rows,effort:effortValue(rows),facts:[0,1,2,3,4].map(i=>sum(rows,d=>d.values[i])),offers:ofs.filter(o=>inPeriod(o.sent)),hires:ofs.filter(o=>o.joined==='Да'&&o.start&&o.start<=TODAY&&inPeriod(o.start)),last,idle:last?controlWorkdays(addDays(last,1),TODAY):null};
 }).sort((a,b)=>Number(overdue(b.job))-Number(overdue(a.job))||a.effort-b.effort);
 return {...r,jobs,totalEffort,criticalEffort,actual:totalEffort?criticalEffort/totalEffort:null,target:weight?criticalWeight/weight:null,unlinked:r.rows.filter(d=>!jobBy(d.jobId)).length};
}
function recruiterCritical(r){return criticalPanel([r.member.name]);}
function criticalPanel(names){
 const all=stageEvents(names),events=all.filter(e=>jobBy(e.jobId)?.priority==='Critical'),active=db.jobs.filter(j=>names.includes(j.owner)&&j.priority==='Critical'&&isActive(j)),ids=new Set([...active.map(j=>j.id),...events.map(e=>e.jobId)]),jobs=[...ids].map(jobBy).filter(Boolean);
 return `<section class="control-section">${stats([{label:'Critical в работе',value:active.length,icon:'briefcase',note:active.filter(overdue).length+' просрочены'},{label:'Переходов на Critical',value:events.length,icon:'chart',note:'по всем этапам Хантфлоу'},{label:'Доля переходов Critical',value:pct(events.length,all.length),icon:'target',note:'доля активности, не часы работы'},{label:'Кандидатов Critical',value:stageUnique(events),icon:'users',note:'уникальные люди периода'}])}${panel('Critical · работа по позициям','Все этапы Хантфлоу · приоритет по текущей карточке',`<div class="table-wrap"><table><thead><tr><th>Вакансия / рекрутер</th><th>План SLA</th><th>Переходов</th><th>Кандидатов</th><th>Последнее действие</th></tr></thead><tbody>${jobs.map(j=>{const rows=events.filter(e=>e.jobId===j.id),last=(db.stageTracking?.events||[]).filter(e=>names.includes(e.owner)&&e.jobId===j.id&&e.date<=TODAY).sort((a,b)=>Date.parse(b.at)-Date.parse(a.at))[0];return `<tr><td><button class="table-name-button" data-job="${esc(j.id)}">${esc(j.title)}</button><span class="job-meta">${esc(j.id)} · ${esc(j.owner)}</span></td><td>${fmt(j.planned)}${overdue(j)?pill('Просрочено','danger'):''}</td><td>${rows.length}</td><td>${stageUnique(rows)}</td><td>${last?fmt(last.date)+' · '+esc(stageName(last.stageId)):'Нет событий в доступной истории'}</td></tr>`}).join('')}</tbody></table>${!jobs.length?empty('Нет Critical-позиций в этом срезе'):''}</div><div class="panel-foot">Переходы не измеряют трудозатраты в часах. Ноль означает отсутствие импортированных событий в выбранном периоде. Несвязанные вакансии не входят в подсчёт.</div>`)}</section>`;
}
