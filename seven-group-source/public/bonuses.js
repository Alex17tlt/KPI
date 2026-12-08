let bonusOwner = '';
let bonusSearch = '';
let bonusView = 'due';
let bonusPaidMonth = '';

const bonusCents = amount => Math.round((Number(amount) || 0) * 100);
const bonusToday = () => new Intl.DateTimeFormat('sv-SE', {
 timeZone: 'Europe/Moscow', year: 'numeric', month: '2-digit', day: '2-digit',
}).format(new Date());
const paidWithoutDate = offer => Math.max(0, bonusCents(offer.paid) - sum(offer.bonusPayments || [], p => p.cents));

function nextBonusEvent(offer, calculation) {
 if (calculation.pendingRate) return {label: 'Ставка по согласованию', date: ''};
 if (calculation.held > 0) return {label: 'После успешного ИС замены', date: '', amount: calculation.held};
 const base = baseBonus(offer);
 if (base <= 0 || offer.status !== 'Принят') return null;
 if (offer.joined === '' && offer.start) {
  return {label: 'После подтверждения выхода', date: offer.start, amount: offer.replacement ? 0 : base * db.settings.part1};
 }
 if (offer.joined === 'Да' && !offer.trialResult) {
  const date = offer.trialEnd || addMonths(offer.start, offer.trialMonths);
  return {label: 'После успешного ИС', date, amount: base * db.settings.part2};
 }
 return null;
}

function bonusRegisterRows() {
 const query = bonusSearch.trim().toLocaleLowerCase('ru-RU');
 return db.offers
  .filter(o => (isAdmin() || o.owner === currentUser.recruiter) && (!bonusOwner || o.owner === bonusOwner))
  .map(offer => {
   const calculation = bonus(offer);
   return {offer, calculation, next: nextBonusEvent(offer, calculation), vacancy: jobBy(offer.jobId)?.title || offer.jobTitle || ''};
  })
  .filter(({offer, calculation, next, vacancy}) =>
   (calculation.total > 0 || offer.paid > 0 || next) &&
   [offer.name, vacancy, offer.id].some(value => value.toLocaleLowerCase('ru-RU').includes(query))
  );
}

function bonusCandidate(offer, vacancy) {
 return `<button class="table-name-button" data-offer="${esc(offer.id)}"><span class="job-name">${esc(offer.name)}</span></button><span class="job-meta">${esc(vacancy)} · ${esc(offer.id)}</span>`;
}

function bonusRegisterTable(rows) {
 const visible = rows.filter(({calculation, next}) =>
  bonusView === 'all' || bonusView === 'due' && bonusCents(calculation.due) > 0 || bonusView === 'expected' && next);
 return `<div class="table-wrap"><table class="bonus-register"><thead><tr>
  <th>Кандидат и вакансия</th><th>Рекрутер</th><th>За выход</th><th>После ИС</th>
  <th>Выплачено</th><th>К выплате</th><th>Следующее начисление</th>${isAdmin() ? '<th>Действие</th>' : ''}
 </tr></thead><tbody>${visible.map(({offer, calculation: b, next, vacancy}) => `<tr>
  <td>${bonusCandidate(offer, vacancy)}</td><td>${person(offer.owner)}</td>
  <td>${b.first ? money(b.first) + '<span class="job-meta">' + fmt(offer.start) + '</span>' : '—'}</td>
  <td>${b.second ? money(b.second) + '<span class="job-meta">' + fmt(offer.trialAt) + '</span>' : '—'}</td>
  <td>${money(offer.paid)}</td><td><strong>${money(bonusCents(b.due) / 100)}</strong></td>
  <td>${next ? (next.amount ? '<strong>' + money(next.amount) + '</strong><br>' : '') + esc(next.label) + (next.date ? '<span class="job-meta">План ' + fmt(next.date) + '</span>' : '') : '—'}</td>
  ${isAdmin() ? `<td>${bonusCents(b.due) > 0 ? `<button class="secondary" data-bonus-pay="${esc(offer.id)}">Отметить выплату</button>` : '—'}</td>` : ''}
 </tr>`).join('')}</tbody></table></div>${visible.length ? '' : empty('По этим условиям записей нет')}`;
}

function bonusPaymentTable(rows) {
 const allPayments = rows.flatMap(({offer, vacancy}) => [
  ...(offer.bonusPayments || []).map(payment => ({offer, vacancy, ...payment})),
  ...(paidWithoutDate(offer) ? [{offer, vacancy, id: '', date: '', cents: paidWithoutDate(offer)}] : []),
 ]).sort((a, b) => b.date.localeCompare(a.date));
 const months = [...new Set(allPayments.filter(p => p.date).map(p => p.date.slice(0, 7)))];
 const periods = [...months.map(m => [m, date(m + '-01').toLocaleDateString('ru-RU', {month:'long', year:'numeric'})]), ['undated','Без даты']];
 const payments = allPayments.filter(p => !bonusPaidMonth || (bonusPaidMonth === 'undated' ? !p.date : p.date.startsWith(bonusPaidMonth)));
 return `<div class="toolbar bonus-history-filter"><label class="filter-wrap"><select id="bonusPaidMonth" aria-label="Период выплат">${opts(periods, bonusPaidMonth, 'За всё время')}</select></label><strong>Выплачено по фильтрам · ${money(sum(payments, p => p.cents) / 100)}</strong></div><div class="table-wrap"><table class="bonus-register"><thead><tr>
  <th>Дата выплаты</th><th>Кандидат и вакансия</th><th>Рекрутер</th><th>Сумма</th>${isAdmin() ? '<th>Действие</th>' : ''}
 </tr></thead><tbody>${payments.map(p => `<tr>
  <td>${p.date ? fmt(p.date) : 'Дата не указана'}</td><td>${bonusCandidate(p.offer, p.vacancy)}</td>
  <td>${person(p.offer.owner)}</td><td><strong>${money(p.cents / 100)}</strong></td>
  ${isAdmin() ? `<td><button class="secondary" data-bonus-pay="${esc(p.offer.id)}" ${p.id ? `data-bonus-entry="${esc(p.id)}"` : 'data-bonus-legacy'}>${p.id ? 'Исправить' : 'Указать дату'}</button></td>` : ''}
 </tr>`).join('')}</tbody></table></div>${payments.length ? '' : empty('Выплат пока нет')}`;
}

function bonusesPage() {
 const rows = bonusRegisterRows();
 const names = [...new Set(db.offers.map(o => o.owner))].sort((a, b) => a.localeCompare(b, 'ru'));
 const views = [['due','К выплате'],['expected','Ожидаются'],['paid','Выплаты'],['all','Все начисления']];
 return heading('РЕКРУТИНГ', 'Реестр бонусов', 'Начисления, остатки и фактические выплаты по кандидатам.') +
  `<div class="toolbar wide-toolbar bonus-filters">
   <label class="search">${icon('search')}<input id="bonusSearch" aria-label="Поиск по кандидату или вакансии" placeholder="Кандидат, вакансия или ID" value="${esc(bonusSearch)}"></label>
   ${isAdmin() ? `<label class="filter-wrap">${icon('users')}<select id="bonusOwner" aria-label="Рекрутер">${opts(names, bonusOwner, 'Все рекрутеры')}</select></label>` : ''}
  </div>` +
  stats([
   {label:'К выплате', value:money(sum(rows, r => bonusCents(r.calculation.due)) / 100), icon:'money', note:'начисленный остаток'},
   {label:'Выплачено', value:money(sum(rows, r => bonusCents(r.offer.paid)) / 100), icon:'check', note:'за всё время'},
   {label:'Начислено', value:money(sum(rows, r => bonusCents(r.calculation.total)) / 100), icon:'chart', note:'за выходы и успешный ИС'},
   {label:'Отложено', value:money(sum(rows, r => bonusCents(r.calculation.held)) / 100), icon:'clock', note:'до успешного ИС замены'},
  ]) +
  `<nav class="recruiter-tabs bonus-tabs" aria-label="Виды бонусов">${views.map(([key, label]) => `<button class="${key === bonusView ? 'active' : ''}" data-bonus-view="${key}" ${key === bonusView ? 'aria-current="page"' : ''}>${label}</button>`).join('')}</nav>` +
  (bonusView === 'paid'
   ? panel('История выплат', 'Фактическая дата и сумма в долларах США', bonusPaymentTable(rows))
   : panel(views.find(([key]) => key === bonusView)[1], 'Даты выхода и итога ИС определяют момент начисления', bonusRegisterTable(rows)));
}

function bonusPaymentForm(offerId, entryId, legacy) {
 if (!isAdmin()) return;
 const offer = db.offers.find(o => o.id === offerId);
 if (!offer) return;
 const entry = (offer.bonusPayments || []).find(p => p.id === entryId);
 if (entryId && !entry) return;
 const max = legacy ? paidWithoutDate(offer) : Math.min(
  bonusCents(bonus(offer).due) + (entry?.cents || 0), 10000000 - bonusCents(offer.paid) + (entry?.cents || 0)
 );
 if (max <= 0) return toast('По этой записи нет суммы для выплаты');
 const title = legacy ? 'Указать дату прежней выплаты' : entry ? 'Исправить запись о выплате' : 'Отметить выплату';
 modal(title, esc(offer.name) + ' · ' + esc(offer.owner),
  `<input type="hidden" name="offerId" value="${esc(offer.id)}">
   <input type="hidden" name="entryId" value="${esc(entry?.id || '')}">
   <input type="hidden" name="legacy" value="${legacy ? 'yes' : ''}">
   <div class="form-grid">
    ${field('Фактическая дата выплаты *','paymentDate',entry?.date || (legacy ? '' : bonusToday()),'date',`required min="1900-01-01" max="${bonusToday()}"`)}
    ${field('Сумма выплаты, $ *','amount',(entry?.cents || max) / 100,'number',`required min="0.01" max="${max / 100}" step="0.01"`)}
   </div>
   <p class="metric-help">${legacy ? 'Укажите, какая часть ранее учтённой суммы выплачена в этот день.' : 'В реестр вносится фактически выплаченная сумма.'}</p>
   <div id="formError" class="form-error" role="alert"></div>`,
  formActions('bonusPaymentForm','Сохранить выплату'), 'bonusPaymentForm'
 );
}

document.addEventListener('click', event => {
 const button = event.target.closest('button');
 if (!button) return;
 if (button.dataset.bonusView) {
  bonusView = button.dataset.bonusView;
  render();
 }
 if (button.dataset.bonusPay) bonusPaymentForm(button.dataset.bonusPay, button.dataset.bonusEntry, button.hasAttribute('data-bonus-legacy'));
});
document.addEventListener('change', event => {
 if (event.target.id === 'bonusOwner') bonusOwner = event.target.value;
 else if (event.target.id === 'bonusPaidMonth') bonusPaidMonth = event.target.value;
 else return;
 render();
});
document.addEventListener('input', event => {
 if (event.target.id !== 'bonusSearch') return;
 bonusSearch = event.target.value;
 const cursor = event.target.selectionStart;
 render();
 const search = document.getElementById('bonusSearch');
 search.focus();
 search.setSelectionRange(cursor, cursor);
});
document.addEventListener('submit', async event => {
 if (event.target.getAttribute('id') !== 'bonusPaymentForm') return;
 event.preventDefault();
 if (!isAdmin() || saving) return;
 const form = Object.fromEntries(new FormData(event.target));
 const offer = db.offers.find(o => o.id === form.offerId);
 if (!offer) return setFormError('Оффер не найден');
 const history = offer.bonusPayments || [];
 const entry = history.find(p => p.id === form.entryId);
 if (form.entryId && !entry) return setFormError('Запись изменилась. Откройте форму заново.');
 const cents = bonusCents(form.amount);
 const legacy = form.legacy === 'yes';
 const available = legacy ? paidWithoutDate(offer) : bonusCents(bonus(offer).due) + (entry?.cents || 0);
 if (!validISO(form.paymentDate) || form.paymentDate < '1900-01-01' || form.paymentDate > bonusToday()) {
  return setFormError('Укажите корректную фактическую дату выплаты.');
 }
 if (cents <= 0 || cents > available) return setFormError('Проверьте сумму выплаты и текущий остаток.');
 const payment = {id: entry?.id || crypto.randomUUID(), date: form.paymentDate, cents};
 offer.bonusPayments = entry ? history.map(p => p.id === entry.id ? payment : p) : [...history, payment];
 if (!legacy) offer.paid = (bonusCents(offer.paid) + cents - (entry?.cents || 0)) / 100;
 if (await save()) {
  closeModal();
  render();
  toast('Выплата сохранена');
 } else {
  render();
 }
});
