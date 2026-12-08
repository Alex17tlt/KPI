let huntflowPreview=null;
let hfSyncReading=false,hfSyncJob='';
function huntflowSettingsPanel(){return `<div class="huntflow-setup">${panel('Хантфлоу · подключение','Общий аккаунт → рекрутер по имени в названии вакансии',`<div class="modal-content info-copy"><p>Подключите аккаунт, проверьте имена и свяжите вакансии с текущими карточками. Итоги испытательного срока и выплаты ведутся вручную здесь.</p><p>Время ежедневного обновления: <b>10:00 по Москве</b>, за предыдущий календарный день. Статус расписания и последнее успешное обновление показаны в параметрах подключения.</p><button class="secondary" data-action="huntflowOpen">${icon('settings')}Настроить подключение</button></div>`)}</div>`;}
function huntflowConnectionForm(status={}){
 modal('Подключение Хантфлоу','Доступ к общей организации для чтения вакансий',`<div class="huntflow-status">Шаг 1 из 3: подключить аккаунт → проверить вакансии и имена → настроить этапы и первое обновление. Статус расписания показан в параметрах подключения.</div><div class="form-grid">${selectField('Регион аккаунта','region',[['ru','Россия · huntflow.ru'],['ai','Международный · huntflow.ai']],status.region||'ru')}${field('ID организации, если доступно несколько','accountId',status.accountId||'','text','inputmode="numeric" maxlength="16"')}${field('Access token','accessToken','','password','required autocomplete="off" spellcheck="false" maxlength="8192"',true)}${field('Refresh token','refreshToken','','password','required autocomplete="off" spellcheck="false" maxlength="8192"',true)}</div><div class="form-error" id="formError" role="alert"></div><p class="metric-help">Получите пару токенов в настройках API Хантфлоу. Вводите их только в эту форму. Они сохраняются на сервере в зашифрованном виде и не попадают в резервную копию рабочей базы. Проверка читает список доступных организаций; данные кандидатов на этом шаге не переносятся.</p><p class="metric-help">После подключения потребуется проверить соответствие этапов дневнику. В отчёт входят все переходы на этапы по истории кандидатов. Итоги ИС и выплаты остаются ручными.</p>`,formActions('huntflowConnectForm','Проверить и сохранить'),'huntflowConnectForm');
}
function huntflowStatusModal(status){
 if(!status.connected)return huntflowConnectionForm(status);
 modal('Хантфлоу подключён',esc(status.accountName),`<div class="huntflow-status">Подключение проверено: ${esc(status.checkedAt?new Date(status.checkedAt).toLocaleString('ru-RU'):'—')}.<br>${status.schedule?.enabled?'Ежедневное обновление: 10:00 по Москве, за предыдущий календарный день.':'Ежедневное расписание ещё не активировано.'}${status.lastDailyThrough?'<br>Ежедневные данные по: '+fmt(status.lastDailyThrough):''}${status.lastSuccessAt?'<br>Последний перенос: '+esc(new Date(status.lastSuccessAt).toLocaleString('ru-RU')):''}</div><div class="info-copy"><p>Сохранено связей вакансий: <b>${status.mappings.length}</b>. Связи используют ID Хантфлоу и ID текущей карточки.</p><p>На следующем шаге проверим имена в названиях вакансий. Если имя не найдено или указано несколько имён, выберите сотрудника вручную.</p><p><b>Итоги ИС отмечаем вручную в этом инструменте.</b> Истечение срока не означает успешное прохождение.</p></div><div class="form-error" id="formError" role="alert"></div>`,`<button class="secondary" data-action="huntflowChange">Изменить подключение</button><button class="secondary" data-action="huntflowHistory">Загрузить историю</button><button class="secondary" data-action="huntflowSync">Обновить из Хантфлоу</button><button class="secondary" data-action="huntflowInspect">Проверить этапы</button><button class="primary" data-action="huntflowPreview">Проверить вакансии и имена</button>`);
}
async function huntflowOpen(){if(!isAdmin())return;try{huntflowStatusModal(await api('/api/huntflow/status'));}catch(error){toast(error.message);}}
function huntflowPreviewModal(result){
 huntflowPreview=result;
 const rows=result.vacancies;
 modal('Вакансии Хантфлоу · проверка связей',esc(result.accountName)+' · '+rows.length+' вакансий',`<div class="huntflow-status">Шаг 2 из 3. Выберите текущую карточку и рекрутера. Сохранение связей пока не переносит данные и не меняет доступ сотрудников.${result.truncated?'<br>Показаны первые 900 вакансий. Полный список ещё не прочитан.':''}</div><div class="table-wrap huntflow-mapping"><table><thead><tr><th>Вакансия Хантфлоу</th><th>Текущая карточка</th><th>Рекрутер</th></tr></thead><tbody>${rows.map(v=>`<tr data-hf-id="${v.id}"><td><span class="job-name">${esc(v.title)}</span><span class="job-meta">Хантфлоу #${v.id} · ${esc(v.state)}</span>${v.matches.length>1?pill('Несколько имён','warning'):!v.owner?pill('Имя не найдено','warning'):pill(v.saved?'Связь сохранена':'Имя распознано','neutral')}</td><td>${selectField('Карточка для #'+v.id,'job-'+v.id,db.jobs.map(j=>[j.id,j.id+' · '+j.title]),v.localId,'Пока не связывать')}</td><td>${selectField('Рекрутер для #'+v.id,'owner-'+v.id,db.settings.team.map(t=>t.name),v.owner,'Выберите рекрутера')}</td></tr>`).join('')}</tbody></table>${!rows.length?empty('В аккаунте нет доступных вакансий'):''}</div><div class="form-error" id="formError" role="alert"></div><p class="metric-help">Сохраняются строки, в которых выбраны и карточка, и рекрутер. Одну текущую карточку можно связать только с одной вакансией Хантфлоу. Ручные связи имеют приоритет перед именем в названии при последующих проверках.</p><p class="metric-help">После связей нужно сопоставить реальные этапы Хантфлоу с дневником и проверить первое обновление. Статус ежедневного расписания показан в параметрах подключения.</p>`,formActions('huntflowMappingsForm','Сохранить связи'),'huntflowMappingsForm');
}
document.addEventListener('click',async e=>{
 const button=e.target.closest('button[data-action]');if(!button)return;
 if(button.dataset.action==='close')hfSyncReading=false;
 if(button.dataset.action==='huntflowHistory')return openHuntflowHistory();
 if(button.dataset.action==='huntflowSync')return openHuntflowSync();
 if(button.dataset.action==='hfSyncRead')return readHuntflowSync();
 if(button.dataset.action==='hfSyncStop'){hfSyncReading=false;return;}
 if(button.dataset.action==='hfSyncApply')return applyHuntflowSync();
 if(button.dataset.action==='huntflowOpen')return huntflowOpen();
 if(button.dataset.action==='huntflowChange')return huntflowConnectionForm();
 if(button.dataset.action==='huntflowPreview'){button.disabled=true;try{huntflowPreviewModal(await api('/api/huntflow/preview',{}));}catch(error){setFormError(error.message);}finally{button.disabled=false;}}
 if(button.dataset.action==='huntflowInspect'){button.disabled=true;try{const result=await api('/api/huntflow/inspect',{});modal('Этапы Хантфлоу','Проверка истории перед синхронизацией',`<div class="info-copy"><p>Вакансия: <b>${esc(result.vacancy.position)}</b> · ${result.candidateCount??'—'} кандидатов</p><p>Проверка этапов не меняет рабочую базу. Итоги ИС остаются ручными.</p></div><div class="table-wrap"><table><thead><tr><th>ID</th><th>Этап</th><th>Тип</th></tr></thead><tbody>${result.statuses.map(s=>`<tr><td>${s.id}</td><td>${esc(s.name)}</td><td>${esc(s.type)}</td></tr>`).join('')}</tbody></table></div><details><summary>Структура истории кандидата</summary><pre class="info-copy" style="white-space:pre-wrap">${esc(JSON.stringify({sample:result.sample,logs:result.logs},null,2))}</pre></details>`);}catch(error){setFormError(error.message);}finally{button.disabled=false;}}
});
async function huntflowSyncAction(name,args={}){
 const actions={huntflow_prepare_sync:'prepare',huntflow_sync_step:'step',huntflow_preview_update:'preview'};
 if(!actions[name])throw new Error('Неизвестное действие');
 return api('/api/huntflow/sync/'+actions[name],args.job_id?{jobId:args.job_id}:{});
}
async function openHuntflowSync(){
 if(!isAdmin())return;try{
  const status=await api('/api/huntflow/sync/status');
  if(!status.configured)return modal('Импорт из Хантфлоу','Подтверждённые связи и правила дневника',`<div class="form-grid">${field('Начало переноса действий','since',db.source.asOf,'date',`required min="${db.source.asOf}" max="${TODAY}"`)}</div><div class="info-copy"><p>Используем сохранённые связи вакансий. Dasha и общие воронки без сотрудника исключены.</p><p><b>В базу:</b> кандидат впервые создан в Хантфлоу и в этот же день добавлен на связанную вакансию. Перенос старого кандидата на новую вакансию не считается добавлением в базу.</p><p><b>Первое касание:</b> первый переход в «Отправлено письмо». <b>HR-интервью:</b> переходы в «Интервью с HR». <b>Передан заказчику:</b> первый переход в «Оценка заказчиком».</p><p><b>Офферы и выходы:</b> отдельные этапы. Принятие оффера не подтверждает выход; нужна отметка «Вышел на работу» и дата.</p><p>Все этапы попадут в историю переходов. Ручные итоги ИС, выплаты и примечания сохраняются. Заполненные вручную ячейки дневника не заменяются; несовпадения покажем в проверке. Сначала прочитаем источник и покажем результат перед записью.</p></div><div class="form-error" id="formError" role="alert"></div>`,formActions('hfSyncConfigureForm','Сохранить правила'),'hfSyncConfigureForm');
  hfSyncJob=status.job?.id||'';
  modal('Обновление из Хантфлоу','Проверка данных перед записью',`<div class="huntflow-status">Начало переноса: ${fmt(status.job?.readSince||status.since)}.${status.job?.mode==='history'?'<br>Исторический перенос: только этапы, без изменения офферов и выплат.':''}${status.lastSuccessAt?'<br>Последнее успешное обновление: '+esc(new Date(status.lastSuccessAt).toLocaleString('ru-RU')):''}</div><p class="info-copy">Обычное обновление читает данные по конец предыдущего дня (МСК). Чтение выполняется по частям; его можно приостановить и продолжить. Ручные ИС и выплаты сохраняются. Все этапы загружаются из Хантфлоу.</p><div class="form-error" id="formError" role="alert"></div>`,`<button class="secondary" data-action="close">Закрыть</button><button class="primary" data-action="hfSyncRead">Прочитать и проверить</button>`);
 }catch(error){toast(error.message);}
}
async function readHuntflowSync(){
 if(hfSyncReading)return;hfSyncReading=true;
 try{
  let status=await huntflowSyncAction('huntflow_prepare_sync');hfSyncJob=status.job.id;
  for(let step=0;status.job.status==='running'&&step<300&&hfSyncReading;step++){
   modal('Читаем Хантфлоу','Рабочие записи пока не меняются',`<div class="huntflow-status">Проверено вакансий: ${status.job.vacanciesDone} / ${status.job.totalVacancies}<br>Прочитано кандидатов: ${status.job.candidatesSeen}<br>Историй обновлено: ${status.job.cacheUpdated}</div><p class="info-copy">Данные читаются только по подтверждённым связям. После чтения появится предварительный результат.</p><div class="form-error" id="formError" role="alert"></div>`,`<button class="secondary" data-action="hfSyncStop">Приостановить чтение</button>`);
   status=await huntflowSyncAction('huntflow_sync_step',{job_id:hfSyncJob});
  }
  if(status.job.status==='ready'){
   const preview=await huntflowSyncAction('huntflow_preview_update',{job_id:hfSyncJob}),s=preview.summary;
   modal('Данные готовы к переносу',fmt(preview.since)+' → '+new Date(preview.until).toLocaleDateString('ru-RU',{timeZone:'Europe/Moscow'}),`<div class="table-wrap"><table><tbody><tr><th>Новые переходы по этапам</th><td>${s.newStageEvents??0}</td></tr><tr><th>Этапов в отчёте</th><td>${s.stages??0}</td></tr><tr><th>Новые строки прежней активности</th><td>${s.newDiary}</td></tr><tr><th>Обновить строки прежней активности</th><td>${s.updatedDiary}</td></tr><tr><th>Новые офферы</th><td>${s.newOffers}</td></tr><tr><th>Обновить офферы / выходы</th><td>${s.updatedOffers}</td></tr><tr><th>Сохранить ручные ячейки без замены</th><td>${s.manualCellsKept}</td></tr><tr><th>Нужна дата оффера / выхода</th><td>${s.missingOfferDates} / ${s.missingStartDates}</td></tr><tr><th>Кандидаты на ручную привязку</th><td>${s.ambiguousCandidates}</td></tr></tbody></table></div><div class="info-copy"><p>${s.historyOnly?'Исторический перенос добавит только переходы. Офферы, выплаты, итоги ИС и прежняя активность не изменятся. Без подтверждённого рекрутера: '+(s.unattributed||0)+' новых событий.':'Итоги ИС, выплаты и ручные примечания сохраняются. История включает все этапы Хантфлоу.'} Недостающие даты и неоднозначные совпадения не заменяются предположениями.</p><p>После первого подтверждения обновления по этим правилам можно выполнять автоматически. Расписание на 10:00 подключается отдельно.</p>${(preview.attention||[]).map(a=>'<p>'+esc(a.candidate)+' · '+esc(a.jobId)+': '+esc(a.reason)+'</p>').join('')}${preview.warnings.map(w=>'<p>'+esc(w)+'</p>').join('')}</div><div class="form-error" id="formError" role="alert"></div>`,`<button class="secondary" data-action="close">Закрыть без переноса</button><button class="primary" data-action="hfSyncApply" ${preview.warnings.length?'disabled':''}>Перенести данные</button>`);
  }else if(status.job.status==='failed')throw new Error(status.job.error||'Ошибка чтения источника');
  else modal('Чтение приостановлено','Готовые шаги сохранены',`<p class="info-copy">Прочитано кандидатов: ${status.job.candidatesSeen}. Рабочие записи не изменены.</p>`,`<button class="secondary" data-action="close">Закрыть</button><button class="primary" data-action="hfSyncRead">Продолжить</button>`);
 }catch(error){setFormError(error.message);}finally{hfSyncReading=false;}
}
async function applyHuntflowSync(){
 const button=document.querySelector('[data-action="hfSyncApply"]');if(button)button.disabled=true;
 try{const status=await api('/api/huntflow/sync/apply',{jobId:hfSyncJob,initialApproval:true});await refreshState();render();const s=status.lastSummary;modal('Данные обновлены','Хантфлоу → Seven Group',`<div class="huntflow-status">Перенос завершён: ${esc(new Date(status.lastSuccessAt).toLocaleString('ru-RU'))}.</div><p class="info-copy">Этапы: ${s.newStageEvents??0} новых переходов · ${s.stages??0} этапов в отчёте. Офферы: ${s.newOffers} новых и ${s.updatedOffers} обновлённых.</p><p class="info-copy">Ручные итоги ИС и выплаты сохранены. Статус ежедневного расписания показан в параметрах подключения.</p>`);}
 catch(error){setFormError(error.message);if(button)button.disabled=false;}
}
document.addEventListener('submit',async e=>{
 if(e.target.id!=='hfSyncConfigureForm')return;e.preventDefault();if(!isAdmin())return;
 try{await api('/api/huntflow/sync/configure',{since:new FormData(e.target).get('since'),includeHr:true});await openHuntflowSync();}catch(error){setFormError(error.message);}
});
document.addEventListener('submit',async e=>{
 if(!['huntflowConnectForm','huntflowMappingsForm'].includes(e.target.id))return;e.preventDefault();if(!isAdmin())return;
 const form=e.target,id=form.id,data=Object.fromEntries(new FormData(form));document.querySelectorAll('.modal-actions button').forEach(b=>b.disabled=true);
 try{
  if(id==='huntflowConnectForm'){
   const result=await api('/api/huntflow/connect',data);form.reset();huntflowStatusModal(result);toast('Подключение проверено и сохранено');
  }else{
   const mappings=huntflowPreview.vacancies.filter(v=>data['job-'+v.id]&&data['owner-'+v.id]).map(v=>({remoteId:v.id,localId:data['job-'+v.id],owner:data['owner-'+v.id]}));
   const result=await api('/api/huntflow/mappings',{mappings});huntflowStatusModal(result);toast('Связи сохранены');
  }
 }catch(error){setFormError(error.message);}finally{document.querySelectorAll('.modal-actions button').forEach(b=>b.disabled=false);}
});

function openHuntflowHistory(){
 if(!isAdmin())return;
 const dates=[...db.offers.flatMap(o=>[o.sent,o.start]),...db.jobs.map(j=>j.opened)].filter(Boolean).sort(),from=(dates[0]||db.source.asOf).slice(0,7);
 modal('История Хантфлоу','Загрузка переходов за выбранные месяцы',`<div class="form-grid">${field('С месяца','fromMonth',from,'month',`required min="2000-01" max="${TODAY.slice(0,7)}"`)}${field('По месяц','toMonth',TODAY.slice(0,7),'month',`required min="2000-01" max="${TODAY.slice(0,7)}"`)}</div><div class="info-copy"><p>Прочитаем сохранённую историю по подтверждённым связям вакансий. Закрытые вакансии учитываются, если они связаны и доступны в Хантфлоу. Удалённые кандидаты и удалённые переходы не восстанавливаются.</p><p>Переносятся только этапы. Офферы, выплаты, ручные итоги ИС и прежняя активность сохраняются. Повторная загрузка не создаёт дубли.</p><p>События вне дат работы сотрудника остаются без подтверждённого рекрутера и не влияют на его личные KPI. Перед записью покажем результат.</p></div><div id="formError" class="form-error" role="alert"></div>`,formActions('hfHistoryForm','Прочитать историю'),'hfHistoryForm');
}
document.addEventListener('submit',async e=>{
 if(e.target.id!=='hfHistoryForm')return;e.preventDefault();if(!isAdmin())return;
 const f=new FormData(e.target),button=document.querySelector('[form="hfHistoryForm"][type="submit"]');if(button)button.disabled=true;
 try{const status=await api('/api/huntflow/sync/history',{fromMonth:f.get('fromMonth'),toMonth:f.get('toMonth')});hfSyncJob=status.job.id;await readHuntflowSync();}catch(error){setFormError(error.message);if(button)button.disabled=false;}
});
