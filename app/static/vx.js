// Card-view helpers, modern pickers, SVG chart tooltips, and fast partial navigation.
(function () {
  var MONTHS_NOM = ['Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь',
                    'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь'];
  var MONTHS_SHORT = ['Янв', 'Фев', 'Мар', 'Апр', 'Май', 'Июн',
                      'Июл', 'Авг', 'Сен', 'Окт', 'Ноя', 'Дек'];
  var DOW = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'];
  var SVG_NS = 'http://www.w3.org/2000/svg';

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function svgEl(tag, attrs) {
    var node = document.createElementNS(SVG_NS, tag);
    Object.keys(attrs || {}).forEach(function (k) { node.setAttribute(k, attrs[k]); });
    return node;
  }

  function calIcon() {
    var s = svgEl('svg', { viewBox: '0 0 16 16', fill: 'none', stroke: 'currentColor', 'stroke-width': '1.5',
      'stroke-linecap': 'round', 'stroke-linejoin': 'round', class: 'pk-ico', 'aria-hidden': 'true' });
    s.appendChild(svgEl('rect', { x: '2', y: '3', width: '12', height: '11', rx: '2' }));
    s.appendChild(svgEl('path', { d: 'M2 6.5h12M5.5 1.5v3M10.5 1.5v3' }));
    return s;
  }

  function chevIcon() {
    var s = svgEl('svg', { viewBox: '0 0 12 8', fill: 'none', stroke: 'currentColor', 'stroke-width': '1.6',
      'stroke-linecap': 'round', 'stroke-linejoin': 'round', class: 'pk-chev', 'aria-hidden': 'true' });
    s.appendChild(svgEl('path', { d: 'M1 1.5 6 6.5 11 1.5' }));
    return s;
  }

  function pad2(n) { return (n < 10 ? '0' : '') + n; }
  function fmtDateISO(y, m, d) { return y + '-' + pad2(m + 1) + '-' + pad2(d); }
  function fmtMonthISO(y, m) { return y + '-' + pad2(m + 1); }
  function fmtDateRU(iso) {
    var parts = (iso || '').split('-');
    return parts.length === 3 ? parts[2] + '.' + parts[1] + '.' + parts[0] : '';
  }
  function fmtMonthRU(iso) {
    var parts = (iso || '').split('-');
    var m = parseInt(parts[1], 10);
    return (parts.length >= 2 && m >= 1 && m <= 12) ? MONTHS_NOM[m - 1] + ' ' + parts[0] : '';
  }

  // ── auto-growing textareas & card-list filters ─────────────────────────────
  function grow(t) {
    t.style.height = 'auto';
    t.style.height = t.scrollHeight + 'px';
  }
  document.addEventListener('input', function (e) {
    if (e.target.matches && e.target.matches('textarea.vauto')) grow(e.target);
  });
  document.addEventListener('toggle', function (e) {
    var d = e.target;
    if (d.open && d.querySelectorAll) d.querySelectorAll('textarea.vauto').forEach(grow);
  }, true);

  function initList(root) {
    if (root.dataset.vlistInit) return;
    root.dataset.vlistInit = '1';
    var items = Array.prototype.slice.call(root.querySelectorAll('.vitem'));
    var status = '', q = '';
    var scope = root.parentNode;
    var empty = root.querySelector('[data-vempty]');
    var search = scope.querySelector('[data-vsearch]');
    var chips = scope.querySelectorAll('[data-vfilter]');

    function apply() {
      var matched = 0;
      items.forEach(function (it) {
        var ok = (!status || it.dataset.status === status) && (!q || (it.dataset.text || '').indexOf(q) > -1);
        if (ok) matched++;
        it.hidden = !ok;
      });
      if (empty) empty.hidden = matched !== 0 || !items.length;
    }
    if (search) search.addEventListener('input', function () { q = search.value.trim().toLowerCase(); apply(); });
    chips.forEach(function (c) {
      c.addEventListener('click', function () {
        chips.forEach(function (x) { x.classList.toggle('on', x === c); });
        status = c.dataset.vfilter; apply();
      });
    });
    apply();
  }

  function syncKpi(box) {
    var form = box.form || (box.closest && box.closest('form'));
    if (!form) return;
    form.querySelectorAll('[data-kpi-fields]').forEach(function (el) { el.hidden = !box.checked; });
  }
  document.addEventListener('change', function (e) {
    if (e.target && e.target.matches && e.target.matches('[data-kpi-toggle]')) syncKpi(e.target);
  });

  // ── popover coordinator ────────────────────────────────────────────────────
  function closeAllPopovers(except) {
    document.querySelectorAll('.pk-wrap.is-open').forEach(function (w) {
      if (w === except) return;
      w.classList.remove('is-open');
      var m = w.querySelector('.pk-menu');
      if (m) m.hidden = true;
      var t = w.querySelector('.pk-trigger');
      if (t) t.setAttribute('aria-expanded', 'false');
    });
    document.querySelectorAll('details.pk-month-dd[open]').forEach(function (d) {
      if (d !== except) d.open = false;
    });
  }

  function positionMenu(wrap, menu) {
    menu.classList.remove('pk-menu-right', 'pk-menu-up');
    var wr = wrap.getBoundingClientRect();
    var mr = menu.getBoundingClientRect();
    if (wr.left + mr.width > window.innerWidth - 12 && wr.right - mr.width >= 12) {
      menu.classList.add('pk-menu-right');
    }
    if (wr.bottom + mr.height + 12 > window.innerHeight && wr.top - mr.height >= 12) {
      menu.classList.add('pk-menu-up');
    }
  }

  document.addEventListener('click', function (e) {
    if (!e.target.closest('.pk-wrap') && !e.target.closest('.pk-month-dd')) closeAllPopovers(null);
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') {
      var openWrap = document.querySelector('.pk-wrap.is-open');
      var openDd = document.querySelector('details.pk-month-dd[open]');
      closeAllPopovers(null);
      if (openWrap) {
        var trig = openWrap.querySelector('.pk-trigger');
        if (trig) trig.focus();
      } else if (openDd) {
        var sum = openDd.querySelector('summary');
        if (sum) sum.focus();
      }
    }
  });

  // ── modern custom <select> ─────────────────────────────────────────────────
  function enhanceSelect(select) {
    if (select.disabled || select.multiple || select.dataset.pkInit || select.dataset.noPk !== undefined || select.closest('.pk-wrap')) return;
    select.dataset.pkInit = '1';

    var wrap = el('div', 'pk-wrap');
    select.parentNode.insertBefore(wrap, select);
    wrap.appendChild(select);
    select.classList.add('pk-native');

    var trigger = el('button', 'pk-trigger');
    trigger.type = 'button';
    trigger.setAttribute('aria-haspopup', 'listbox');
    trigger.setAttribute('aria-expanded', 'false');
    if (select.getAttribute('aria-label')) trigger.setAttribute('aria-label', select.getAttribute('aria-label'));
    var main = el('span', 'pk-trigger-main');
    var labelSpan = el('span', 'pk-trigger-text');
    main.appendChild(labelSpan);
    trigger.appendChild(main);
    trigger.appendChild(chevIcon());

    var menu = el('div', 'pk-menu');
    menu.setAttribute('role', 'listbox');
    menu.hidden = true;

    function syncLabel() {
      var opt = select.options[select.selectedIndex];
      labelSpan.textContent = opt ? opt.text : 'Выбрать';
      trigger.classList.toggle('is-placeholder', !opt || opt.value === '');
    }

    function buildOptions() {
      while (menu.firstChild) menu.removeChild(menu.firstChild);
      Array.prototype.slice.call(select.options).forEach(function (opt) {
        var btn = el('button', 'pk-opt' + (opt.selected ? ' is-selected' : ''));
        btn.type = 'button';
        btn.disabled = opt.disabled;
        btn.setAttribute('role', 'option');
        btn.setAttribute('aria-selected', String(opt.selected));
        btn.appendChild(el('span', 'pk-opt-label', opt.text));
        btn.appendChild(el('span', 'pk-opt-check', '✓'));
        btn.addEventListener('click', function () {
          if (select.value !== opt.value) {
            select.value = opt.value;
            syncLabel();
            select.dispatchEvent(new Event('change', { bubbles: true }));
          }
          closeAllPopovers(null);
          trigger.focus();
        });
        menu.appendChild(btn);
      });
    }

    trigger.addEventListener('click', function () {
      var opening = menu.hidden;
      closeAllPopovers(wrap);
      if (opening) {
        buildOptions();
        menu.hidden = false;
        wrap.classList.add('is-open');
        trigger.setAttribute('aria-expanded', 'true');
        positionMenu(wrap, menu);
        var active = menu.querySelector('.is-selected');
        if (active && active.scrollIntoView) active.scrollIntoView({ block: 'nearest' });
      }
    });

    select.addEventListener('change', syncLabel);
    syncLabel();
    wrap.appendChild(trigger);
    wrap.appendChild(menu);
  }

  // ── modern custom <input type="date"> & <input type="month"> ───────────────
  function enhanceDateInput(input) {
    if (input.disabled || input.readOnly || input.dataset.pkInit || input.closest('.pk-wrap')) return;
    var isMonth = input.type === 'month';
    input.dataset.pkInit = '1';

    var wrap = el('div', 'pk-wrap');
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);
    input.classList.add('pk-native');

    var trigger = el('button', 'pk-trigger');
    trigger.type = 'button';
    trigger.setAttribute('aria-haspopup', 'dialog');
    trigger.setAttribute('aria-expanded', 'false');
    if (input.getAttribute('aria-label')) trigger.setAttribute('aria-label', input.getAttribute('aria-label'));
    var main = el('span', 'pk-trigger-main');
    main.appendChild(calIcon());
    var textSpan = el('span', 'pk-trigger-text');
    main.appendChild(textSpan);
    trigger.appendChild(main);
    trigger.appendChild(chevIcon());

    var menu = el('div', 'pk-menu pk-cal');
    menu.setAttribute('role', 'dialog');
    menu.hidden = true;

    var now = new Date();
    var viewYear = now.getFullYear();
    var viewMonth = now.getMonth();

    function syncLabel() {
      var v = input.value;
      var formatted = isMonth ? fmtMonthRU(v) : fmtDateRU(v);
      textSpan.textContent = formatted || (isMonth ? 'Выбрать месяц' : 'Выбрать дату');
      trigger.classList.toggle('is-placeholder', !formatted);
    }

    function commit(val) {
      if (input.value !== val) {
        input.value = val;
        syncLabel();
        input.dispatchEvent(new Event('input', { bubbles: true }));
        input.dispatchEvent(new Event('change', { bubbles: true }));
      }
      closeAllPopovers(null);
      trigger.focus();
    }

    function renderMonthGrid() {
      while (menu.firstChild) menu.removeChild(menu.firstChild);
      var head = el('div', 'pk-cal-head');
      var prev = el('button', 'pk-cal-nav', '‹'); prev.type = 'button'; prev.setAttribute('aria-label', 'Предыдущий год');
      var title = el('span', 'pk-cal-title', String(viewYear));
      var next = el('button', 'pk-cal-nav', '›'); next.type = 'button'; next.setAttribute('aria-label', 'Следующий год');
      prev.addEventListener('click', function () { viewYear--; renderMonthGrid(); });
      next.addEventListener('click', function () { viewYear++; renderMonthGrid(); });
      head.appendChild(prev); head.appendChild(title); head.appendChild(next);
      menu.appendChild(head);

      var grid = el('div', 'pk-month-grid');
      var minV = input.min || '', maxV = input.max || '';
      var curMonth = fmtMonthISO(now.getFullYear(), now.getMonth());
      MONTHS_SHORT.forEach(function (label, mIdx) {
        var val = fmtMonthISO(viewYear, mIdx);
        var cls = 'pk-cell';
        if (val === input.value) cls += ' is-selected';
        else if (val === curMonth) cls += ' is-today';
        var btn = el('button', cls, label);
        btn.type = 'button';
        btn.disabled = Boolean((minV && val < minV) || (maxV && val > maxV));
        btn.addEventListener('click', function () { commit(val); });
        grid.appendChild(btn);
      });
      menu.appendChild(grid);

      var foot = el('div', 'pk-cal-foot');
      var todayBtn = el('button', 'pk-cal-link', 'Этот месяц'); todayBtn.type = 'button';
      todayBtn.addEventListener('click', function () { commit(curMonth); });
      foot.appendChild(todayBtn);
      if (!input.required) {
        var clr = el('button', 'pk-cal-link is-clear', 'Очистить'); clr.type = 'button';
        clr.addEventListener('click', function () { commit(''); });
        foot.appendChild(clr);
      }
      menu.appendChild(foot);
    }

    function renderDayGrid() {
      while (menu.firstChild) menu.removeChild(menu.firstChild);
      var head = el('div', 'pk-cal-head');
      var prev = el('button', 'pk-cal-nav', '‹'); prev.type = 'button'; prev.setAttribute('aria-label', 'Предыдущий месяц');
      var title = el('span', 'pk-cal-title', MONTHS_NOM[viewMonth] + ' ' + viewYear);
      var next = el('button', 'pk-cal-nav', '›'); next.type = 'button'; next.setAttribute('aria-label', 'Следующий месяц');
      prev.addEventListener('click', function () {
        viewMonth--; if (viewMonth < 0) { viewMonth = 11; viewYear--; }
        renderDayGrid();
      });
      next.addEventListener('click', function () {
        viewMonth++; if (viewMonth > 11) { viewMonth = 0; viewYear++; }
        renderDayGrid();
      });
      head.appendChild(prev); head.appendChild(title); head.appendChild(next);
      menu.appendChild(head);

      var dowRow = el('div', 'pk-cal-dow');
      DOW.forEach(function (d) { dowRow.appendChild(el('span', null, d)); });
      menu.appendChild(dowRow);

      var grid = el('div', 'pk-cal-grid');
      var first = new Date(viewYear, viewMonth, 1);
      var lead = (first.getDay() + 6) % 7; // Monday first
      var daysInMonth = new Date(viewYear, viewMonth + 1, 0).getDate();
      var prevMonthDays = new Date(viewYear, viewMonth, 0).getDate();
      var todayISO = fmtDateISO(now.getFullYear(), now.getMonth(), now.getDate());
      var minV = input.min || '', maxV = input.max || '';

      function addDay(y, m, d, muted) {
        var val = fmtDateISO(y, m, d);
        var cls = 'pk-cell';
        if (muted) cls += ' is-muted';
        if (val === input.value) cls += ' is-selected';
        else if (val === todayISO) cls += ' is-today';
        var btn = el('button', cls, String(d));
        btn.type = 'button';
        btn.disabled = Boolean((minV && val < minV) || (maxV && val > maxV));
        btn.addEventListener('click', function () { commit(val); });
        grid.appendChild(btn);
      }

      var pm = viewMonth === 0 ? 11 : viewMonth - 1;
      var py = viewMonth === 0 ? viewYear - 1 : viewYear;
      for (var i = lead - 1; i >= 0; i--) addDay(py, pm, prevMonthDays - i, true);
      for (var d = 1; d <= daysInMonth; d++) addDay(viewYear, viewMonth, d, false);
      var total = lead + daysInMonth;
      var trail = (7 - (total % 7)) % 7;
      var nm = viewMonth === 11 ? 0 : viewMonth + 1;
      var ny = viewMonth === 11 ? viewYear + 1 : viewYear;
      for (var t = 1; t <= trail; t++) addDay(ny, nm, t, true);
      menu.appendChild(grid);

      var foot = el('div', 'pk-cal-foot');
      var todayBtn = el('button', 'pk-cal-link', 'Сегодня'); todayBtn.type = 'button';
      todayBtn.addEventListener('click', function () {
        if ((!minV || todayISO >= minV) && (!maxV || todayISO <= maxV)) commit(todayISO);
      });
      foot.appendChild(todayBtn);
      if (!input.required) {
        var clr = el('button', 'pk-cal-link is-clear', 'Очистить'); clr.type = 'button';
        clr.addEventListener('click', function () { commit(''); });
        foot.appendChild(clr);
      }
      menu.appendChild(foot);
    }

    trigger.addEventListener('click', function () {
      var opening = menu.hidden;
      closeAllPopovers(wrap);
      if (opening) {
        if (input.value) {
          var p = input.value.split('-');
          viewYear = parseInt(p[0], 10) || now.getFullYear();
          viewMonth = (parseInt(p[1], 10) - 1);
          if (isNaN(viewMonth) || viewMonth < 0 || viewMonth > 11) viewMonth = now.getMonth();
        } else {
          viewYear = now.getFullYear();
          viewMonth = now.getMonth();
        }
        if (isMonth) renderMonthGrid(); else renderDayGrid();
        menu.hidden = false;
        wrap.classList.add('is-open');
        trigger.setAttribute('aria-expanded', 'true');
        positionMenu(wrap, menu);
      }
    });

    input.addEventListener('change', syncLabel);
    syncLabel();
    wrap.appendChild(trigger);
    wrap.appendChild(menu);
  }

  function isoFromDate(d) {
    return fmtDateISO(d.getFullYear(), d.getMonth(), d.getDate());
  }

  function parseISO(iso) {
    var p = (iso || '').split('-');
    if (p.length !== 3) return null;
    var d = new Date(+p[0], +p[1] - 1, +p[2]);
    return isNaN(d.getTime()) ? null : d;
  }

  function addDaysISO(iso, days) {
    var d = parseISO(iso);
    if (!d) return iso;
    d.setDate(d.getDate() + days);
    return isoFromDate(d);
  }

  function mondayISO(iso) {
    var d = parseISO(iso);
    if (!d) return iso;
    var wd = (d.getDay() + 6) % 7;
    d.setDate(d.getDate() - wd);
    return isoFromDate(d);
  }

  function monthStartISO(iso) {
    var p = (iso || '').split('-');
    return p.length >= 2 ? p[0] + '-' + p[1] + '-01' : iso;
  }

  function monthEndISO(iso) {
    var d = parseISO(monthStartISO(iso));
    if (!d) return iso;
    d.setMonth(d.getMonth() + 1);
    d.setDate(0);
    return isoFromDate(d);
  }

  function fmtRangeRU(from, to) {
    if (!from) return 'Выбрать период';
    if (!to || from === to) return fmtDateRU(from);
    if (from === monthStartISO(from) && to === monthEndISO(from) && from.slice(0, 7) === to.slice(0, 7)) {
      return fmtMonthRU(from);
    }
    return fmtDateRU(from) + ' — ' + fmtDateRU(to);
  }

  function enhanceRangePicker(rootEl) {
    if (!rootEl || rootEl.dataset.pkInit) return;
    rootEl.dataset.pkInit = '1';
    var wrap = rootEl.classList.contains('pk-wrap') ? rootEl : rootEl.querySelector('.pk-wrap');
    if (!wrap) return;
    var fromInput = wrap.querySelector('input[name="req_from"]');
    var toInput = wrap.querySelector('input[name="req_to"]');
    var trigger = wrap.querySelector('.pk-trigger');
    var menu = wrap.querySelector('.pk-menu');
    var textSpan = wrap.querySelector('.pk-trigger-text');
    if (!fromInput || !toInput || !trigger || !menu || !textSpan) return;

    var now = new Date();
    var todayISO = isoFromDate(now);
    var viewYear = now.getFullYear();
    var viewMonth = now.getMonth();
    var mode = 'day';
    var pendingStart = '';
    var hoverISO = '';

    function currentFrom() { return fromInput.value || todayISO; }
    function currentTo() { return toInput.value || currentFrom(); }

    function syncLabel() {
      textSpan.textContent = fmtRangeRU(fromInput.value, toInput.value);
    }

    function commit(from, to) {
      if (from > to) { var tmp = from; from = to; to = tmp; }
      fromInput.value = from;
      toInput.value = to;
      pendingStart = '';
      hoverISO = '';
      syncLabel();
      closeAllPopovers(null);
      trigger.focus();
      if (rootEl.dataset.rangeNav === 'page') {
        var action = rootEl.dataset.rangeAction || location.pathname;
        var url = action + '?month=' + encodeURIComponent(from.slice(0, 7)) +
          '&req_from=' + encodeURIComponent(from) + '&req_to=' + encodeURIComponent(to);
        if (typeof loadPageFast === 'function') loadPageFast(url, true);
        else location.href = url;
      } else {
        fromInput.dispatchEvent(new Event('change', { bubbles: true }));
      }
    }

    function rangeEnds() {
      if (pendingStart) {
        var other = hoverISO || pendingStart;
        return pendingStart < other ? [pendingStart, other] : [other, pendingStart];
      }
      return [currentFrom(), currentTo()];
    }

    function paintRange() {
      var ends = rangeEnds();
      menu.querySelectorAll('.pk-cal-grid .pk-cell').forEach(function (btn) {
        var val = btn.dataset.iso;
        btn.classList.toggle('is-selected', val === ends[0] || val === ends[1]);
        btn.classList.toggle('is-in-range', val > ends[0] && val < ends[1]);
        btn.classList.toggle('is-today', val === todayISO && val !== ends[0] && val !== ends[1] && !(val > ends[0] && val < ends[1]));
      });
      var hint = menu.querySelector('.pk-cal-hint');
      if (hint) hint.textContent = pendingStart ? 'Выберите конечную дату' : 'Выберите начало и конец периода';
    }

    function renderMonthJump() {
      while (menu.firstChild) menu.removeChild(menu.firstChild);
      var head = el('div', 'pk-cal-head');
      var prev = el('button', 'pk-cal-nav', '‹'); prev.type = 'button'; prev.setAttribute('aria-label', 'Предыдущий год');
      var title = el('button', 'pk-cal-title pk-cal-title-btn', String(viewYear)); title.type = 'button';
      var next = el('button', 'pk-cal-nav', '›'); next.type = 'button'; next.setAttribute('aria-label', 'Следующий год');
      prev.addEventListener('click', function () { viewYear--; renderMonthJump(); });
      next.addEventListener('click', function () { viewYear++; renderMonthJump(); });
      title.addEventListener('click', function () { mode = 'day'; renderDayGrid(); });
      head.appendChild(prev); head.appendChild(title); head.appendChild(next);
      menu.appendChild(head);

      var grid = el('div', 'pk-month-grid');
      MONTHS_SHORT.forEach(function (label, mIdx) {
        var cls = 'pk-cell';
        if (viewYear === now.getFullYear() && mIdx === now.getMonth()) cls += ' is-today';
        var btn = el('button', cls, label);
        btn.type = 'button';
        btn.addEventListener('click', function () {
          viewMonth = mIdx;
          mode = 'day';
          renderDayGrid();
        });
        grid.appendChild(btn);
      });
      menu.appendChild(grid);
    }

    function renderDayGrid() {
      while (menu.firstChild) menu.removeChild(menu.firstChild);
      var head = el('div', 'pk-cal-head');
      var prev = el('button', 'pk-cal-nav', '‹'); prev.type = 'button'; prev.setAttribute('aria-label', 'Предыдущий месяц');
      var title = el('button', 'pk-cal-title pk-cal-title-btn', MONTHS_NOM[viewMonth] + ' ' + viewYear);
      title.type = 'button';
      title.setAttribute('aria-label', 'Выбрать месяц и год');
      var next = el('button', 'pk-cal-nav', '›'); next.type = 'button'; next.setAttribute('aria-label', 'Следующий месяц');
      prev.addEventListener('click', function () {
        viewMonth--; if (viewMonth < 0) { viewMonth = 11; viewYear--; }
        renderDayGrid();
      });
      next.addEventListener('click', function () {
        viewMonth++; if (viewMonth > 11) { viewMonth = 0; viewYear++; }
        renderDayGrid();
      });
      title.addEventListener('click', function () { mode = 'month'; renderMonthJump(); });
      head.appendChild(prev); head.appendChild(title); head.appendChild(next);
      menu.appendChild(head);

      var hint = el('div', 'pk-cal-hint', pendingStart ? 'Выберите конечную дату' : 'Выберите начало и конец периода');
      menu.appendChild(hint);

      var dowRow = el('div', 'pk-cal-dow');
      DOW.forEach(function (d) { dowRow.appendChild(el('span', null, d)); });
      menu.appendChild(dowRow);

      var grid = el('div', 'pk-cal-grid');
      var first = new Date(viewYear, viewMonth, 1);
      var lead = (first.getDay() + 6) % 7;
      var daysInMonth = new Date(viewYear, viewMonth + 1, 0).getDate();
      var prevMonthDays = new Date(viewYear, viewMonth, 0).getDate();

      function addDay(y, m, d, muted) {
        var val = fmtDateISO(y, m, d);
        var cls = 'pk-cell';
        if (muted) cls += ' is-muted';
        var btn = el('button', cls, String(d));
        btn.type = 'button';
        btn.dataset.iso = val;
        btn.addEventListener('mouseenter', function () {
          if (!pendingStart) return;
          hoverISO = val;
          paintRange();
        });
        btn.addEventListener('click', function () {
          if (!pendingStart) {
            pendingStart = val;
            hoverISO = val;
            paintRange();
            return;
          }
          commit(pendingStart, val);
        });
        grid.appendChild(btn);
      }

      var pm = viewMonth === 0 ? 11 : viewMonth - 1;
      var py = viewMonth === 0 ? viewYear - 1 : viewYear;
      for (var i = lead - 1; i >= 0; i--) addDay(py, pm, prevMonthDays - i, true);
      for (var d = 1; d <= daysInMonth; d++) addDay(viewYear, viewMonth, d, false);
      var total = lead + daysInMonth;
      var trail = (7 - (total % 7)) % 7;
      var nm = viewMonth === 11 ? 0 : viewMonth + 1;
      var ny = viewMonth === 11 ? viewYear + 1 : viewYear;
      for (var t = 1; t <= trail; t++) addDay(ny, nm, t, true);
      menu.appendChild(grid);
      paintRange();

      var foot = el('div', 'pk-cal-foot pk-cal-foot-range');
      [['Сегодня', todayISO, todayISO],
       ['Неделя', mondayISO(todayISO), addDaysISO(mondayISO(todayISO), 6)],
       ['Месяц', monthStartISO(todayISO), monthEndISO(todayISO)]].forEach(function (item) {
        var btn = el('button', 'pk-cal-link', item[0]);
        btn.type = 'button';
        btn.addEventListener('click', function () { commit(item[1], item[2]); });
        foot.appendChild(btn);
      });
      menu.appendChild(foot);
    }

    trigger.addEventListener('click', function () {
      var opening = menu.hidden;
      closeAllPopovers(wrap);
      if (!opening) return;
      var anchor = parseISO(currentFrom()) || now;
      viewYear = anchor.getFullYear();
      viewMonth = anchor.getMonth();
      pendingStart = '';
      hoverISO = '';
      mode = 'day';
      renderDayGrid();
      menu.hidden = false;
      wrap.classList.add('is-open');
      trigger.setAttribute('aria-expanded', 'true');
      positionMenu(wrap, menu);
    });

    syncLabel();
  }

  function initPickers(root) {
    (root || document).querySelectorAll('select').forEach(enhanceSelect);
    (root || document).querySelectorAll('input[type="date"], input[type="month"]').forEach(enhanceDateInput);
    (root || document).querySelectorAll('[data-range-picker]').forEach(enhanceRangePicker);
  }

  // ── SVG bar chart tooltips ─────────────────────────────────────────────────
  function initReqCharts(root) {
    (root || document).querySelectorAll('[data-req-chart]').forEach(function (wrap) {
      if (wrap.dataset.bound) return;
      wrap.dataset.bound = '1';
      var tip = wrap.querySelector('.req-tooltip');
      if (!tip) return;

      function fill(group) {
        while (tip.firstChild) tip.removeChild(tip.firstChild);
        tip.appendChild(el('div', 'req-tip-title', group.dataset.tipTitle || ''));
        var row = el('div', 'req-tip-val');
        row.appendChild(el('span', 'req-tip-key'));
        row.appendChild(el('strong', null, group.dataset.tipVal || ''));
        tip.appendChild(row);
        if (group.dataset.tipSub) tip.appendChild(el('div', 'req-tip-sub', group.dataset.tipSub));
      }

      function place(clientX, clientY) {
        var rect = wrap.getBoundingClientRect();
        var x = clientX - rect.left + 12;
        var y = clientY - rect.top - tip.offsetHeight - 10;
        if (x + tip.offsetWidth > rect.width - 8) x = Math.max(8, clientX - rect.left - tip.offsetWidth - 12);
        if (y < 4) y = Math.min(rect.height - tip.offsetHeight - 4, clientY - rect.top + 14);
        tip.style.left = x + 'px';
        tip.style.top = Math.max(4, y) + 'px';
      }

      wrap.querySelectorAll('.req-bar-group').forEach(function (g) {
        g.addEventListener('pointerenter', function (e) {
          g.classList.add('is-hover'); fill(g); tip.hidden = false; place(e.clientX, e.clientY);
        });
        g.addEventListener('pointermove', function (e) { if (!tip.hidden) place(e.clientX, e.clientY); });
        g.addEventListener('pointerleave', function () { g.classList.remove('is-hover'); tip.hidden = true; });
        g.addEventListener('focus', function () {
          g.classList.add('is-hover'); fill(g); tip.hidden = false;
          var gr = g.getBoundingClientRect(); place(gr.left + gr.width / 2, gr.top + 12);
        });
        g.addEventListener('blur', function () { g.classList.remove('is-hover'); tip.hidden = true; });
      });
    });
  }

  // ── fast requests panel loader (30s client cache, no full page reload) ────
  var reqCache = new Map();
  var REQ_TTL = 30000;
  var reqSeq = 0;

  function fetchTextCached(cache, url, ttl) {
    var hit = cache.get(url);
    if (hit && Date.now() - hit.at < ttl) return Promise.resolve(hit.html);
    return fetch(url, { headers: { 'X-Requested-With': 'fetch' } }).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.text();
    }).then(function (html) {
      cache.set(url, { html: html, at: Date.now() });
      return html;
    });
  }

  function loadRequestsPanel(panel, pageUrl) {
    var panelId = panel.id || 'buying-requests';
    var base = panel.dataset.reqBase || '/requests';
    var month = panel.dataset.reqMonth || '';
    var tab = panel.dataset.reqTab || (panelId === 'farm-requests-requests' ? 'farm' : '');
    var endpoint = panel.dataset.reqPanelUrl || '/requests/panel';
    var u = new URL(pageUrl, location.origin);
    var params = new URLSearchParams(u.search);
    if (endpoint === '/requests/panel') {
      params.set('req_base', base);
      if (month) params.set('req_month', month);
      if (tab) params.set('req_tab', tab);
    }
    var apiUrl = endpoint + '?' + params.toString();

    var openIds = {};
    var panelWasOpen = panel.open;
    panel.querySelectorAll('details[id][open]').forEach(function (d) { openIds[d.id] = true; });

    var mySeq = ++reqSeq;
    panel.classList.add('is-loading');

    fetchTextCached(reqCache, apiUrl, REQ_TTL).then(function (html) {
      if (mySeq !== reqSeq) return;
      var doc = new DOMParser().parseFromString(html, 'text/html');
      var next = doc.getElementById(panelId);
      if (!next) { location.href = pageUrl; return; }
      if (panelWasOpen) next.open = true;
      Object.keys(openIds).forEach(function (id) {
        var target = next.querySelector('#' + CSS.escape(id));
        if (target) target.open = true;
      });
      panel.replaceWith(next);
      initPickers(next);
      initReqCharts(next);
      initFarmClamps(next);
      initStickyTables();
      if (history && history.replaceState) history.replaceState(null, '', u.pathname + u.search + location.hash);
      if (panelId === 'buying-requests') refreshRequestsAnalysis(u.search);
    }).catch(function () {
      if (mySeq === reqSeq) {
        panel.classList.remove('is-loading');
        location.href = pageUrl;
      }
    });
  }

  document.addEventListener('click', function (e) {
    var link = e.target.closest && e.target.closest(
      '#buying-requests .req-range-shortcuts a, #buying-requests .req-step, ' +
      '#farm-requests-requests .req-range-shortcuts a, #farm-requests-requests .req-step'
    );
    if (!link || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
    var panel = link.closest('#buying-requests, #farm-requests-requests');
    if (!panel) return;
    e.preventDefault();
    loadRequestsPanel(panel, link.href);
  });

  document.addEventListener('change', function (e) {
    var form = e.target && e.target.closest && e.target.closest(
      '#buying-requests .req-filters, #farm-requests-requests .req-filters'
    );
    if (!form || form.classList.contains('req-share-form') || (form.getAttribute('method') || 'get').toLowerCase() !== 'get') return;
    var panel = form.closest('#buying-requests, #farm-requests-requests');
    if (!panel) return;
    e.stopPropagation();
    var fd = new FormData(form);
    var qs = new URLSearchParams();
    fd.forEach(function (v, k) { if (v !== '') qs.set(k, String(v)); });
    loadRequestsPanel(panel, form.getAttribute('action') + '?' + qs.toString());
  }, true);

  // ── fast top-level month navigation (15s cache, preserves active tab) ──────
  var pageCache = new Map();
  var PAGE_TTL = 15000;
  var pageSeq = 0;

  function activePaneName() {
    var on = document.querySelector('.tab-pane.on');
    return on ? on.dataset.pane : null;
  }

  function applyPane(name) {
    var panes = document.querySelectorAll('.tab-pane');
    if (!panes.length) return;
    var target = Array.prototype.some.call(panes, function (p) { return p.dataset.pane === name; })
      ? name : (document.querySelector('main').dataset.defaultPane || 'tasks');
    panes.forEach(function (p) { p.classList.toggle('on', p.dataset.pane === target); });
    document.querySelectorAll('[data-tab]').forEach(function (t) {
      var sel = t.dataset.tab === target;
      t.classList.toggle('on', sel);
      if (t.getAttribute('role') === 'tab') t.setAttribute('aria-selected', String(sel));
      else if (sel) t.setAttribute('aria-current', 'location');
      else t.removeAttribute('aria-current');
    });
  }

  function loadPageFast(url, push) {
    var main = document.querySelector('main');
    if (!main) { location.href = url; return; }
    var keepPane = activePaneName();
    var mySeq = ++pageSeq;
    closeAllPopovers(null);
    main.classList.add('is-loading');

    fetchTextCached(pageCache, url, PAGE_TTL).then(function (html) {
      if (mySeq !== pageSeq) return;
      var doc = new DOMParser().parseFromString(html, 'text/html');
      var nextMain = doc.querySelector('main');
      if (!nextMain) { location.href = url; return; }
      if (doc.title) document.title = doc.title;
      main.dataset.defaultPane = nextMain.dataset.defaultPane || 'tasks';
      main.replaceChildren.apply(main, Array.prototype.slice.call(nextMain.childNodes));
      main.classList.remove('is-loading');
      if (push && history && history.pushState) history.pushState(null, '', url);
      lastPageUrl = location.pathname + location.search;
      applyPane(keepPane);
      initAll(main);
    }).catch(function () {
      if (mySeq === pageSeq) {
        main.classList.remove('is-loading');
        location.href = url;
      }
    });
  }

  document.addEventListener('click', function (e) {
    var link = e.target.closest && e.target.closest('a[data-fast-month], a[data-fast-range]');
    if (!link || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
    e.preventDefault();
    loadPageFast(link.href, true);
  });

  var lastPageUrl = location.pathname + location.search;
  window.addEventListener('popstate', function () {
    var now = location.pathname + location.search;
    if (now === lastPageUrl) return;
    lastPageUrl = now;
    if (document.querySelector('[data-fast-month], [data-fast-range]')) loadPageFast(location.href, false);
  });

  function initAll(root) {
    var scope = root || document;
    scope.querySelectorAll('[data-vlist]').forEach(initList);
    scope.querySelectorAll('[data-kpi-toggle]').forEach(syncKpi);
    initPickers(scope);
    initReqCharts(scope);
    initFarmClamps(scope);
    initStickyTables();
  }

  function analysisSection() {
    return document.getElementById('requests-analysis');
  }

  function setAnalysisLoading(section, loading) {
    if (!section) return;
    section.classList.toggle('is-loading', loading);
    var status = section.querySelector('.req-analysis-status');
    if (status) status.hidden = !loading;
    var button = section.querySelector('.req-analysis-form button');
    if (button) {
      button.disabled = loading;
      if (loading) button.textContent = 'Анализируем…';
    }
  }

  function replaceAnalysisSection(html) {
    var current = analysisSection();
    if (!current) return;
    var doc = new DOMParser().parseFromString(html, 'text/html');
    var next = doc.getElementById('requests-analysis');
    if (!next) return;
    current.replaceWith(next);
  }

  function refreshRequestsAnalysis(search) {
    if (!analysisSection()) return;
    var qs = search || location.search || '';
    fetch('/requests/analysis' + qs, { headers: { 'X-Requested-With': 'fetch' }, credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.text() : Promise.reject(); })
      .then(replaceAnalysisSection)
      .catch(function () {});
  }

  document.addEventListener('submit', function (e) {
    var form = e.target && e.target.closest && e.target.closest('.req-analysis-form');
    if (!form) return;
    e.preventDefault();
    var section = form.closest('#requests-analysis');
    if (!section || section.classList.contains('is-loading')) return;
    setAnalysisLoading(section, true);
    fetch(form.getAttribute('action') || '/requests/analyze', {
      method: 'POST',
      body: new FormData(form),
      headers: { 'X-Requested-With': 'fetch' },
      credentials: 'same-origin'
    }).then(function (r) {
      return r.text().then(function (html) { return { ok: r.ok, html: html }; });
    }).then(function (res) {
      replaceAnalysisSection(res.html);
      if (!res.ok && analysisSection()) {
        var err = analysisSection().querySelector('.req-analysis-error');
        if (!err) {
          var note = document.createElement('p');
          note.className = 'flash error req-analysis-error';
          note.textContent = 'Не удалось выполнить анализ.';
          analysisSection().appendChild(note);
        }
      }
    }).catch(function () {
      setAnalysisLoading(section, false);
      var note = section.querySelector('.req-analysis-error');
      if (!note) {
        note = document.createElement('p');
        note.className = 'flash error req-analysis-error';
        section.appendChild(note);
      }
      note.textContent = 'Не удалось выполнить анализ.';
    });
  });

  // ── inline card number edit toggle in farm ad accounts table ──────────────
  function setCardEditing(cell, editing) {
    var view = cell.querySelector('.req-card-view');
    var form = cell.querySelector('.req-card-form');
    if (!view || !form) return;
    var input = form.querySelector('input[name="card_number"]');
    view.hidden = editing;
    form.hidden = !editing;
    if (editing && input) {
      input.focus();
      input.select();
    } else if (!editing) {
      if (input && input.dataset.orig !== undefined) input.value = input.dataset.orig;
      var editBtn = view.querySelector('.req-card-edit-btn');
      if (editBtn) editBtn.focus();
    }
  }

  document.addEventListener('click', function (e) {
    var editBtn = e.target.closest && e.target.closest('.req-card-edit-btn');
    if (editBtn) {
      var cell = editBtn.closest('[data-card-cell]');
      if (cell) setCardEditing(cell, true);
      return;
    }
    var cancelBtn = e.target.closest && e.target.closest('.req-card-cancel-btn');
    if (cancelBtn) {
      var cell2 = cancelBtn.closest('[data-card-cell]');
      if (cell2) setCardEditing(cell2, false);
    }
  });

  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    var form = e.target && e.target.closest && e.target.closest('.req-card-form');
    if (!form || form.hidden) return;
    var cell = form.closest('[data-card-cell]');
    if (cell) setCardEditing(cell, false);
  });

  // ── inline cost edit (AJAX, no full page reload) in farm requests table ───
  var farmStatsSeq = 0;

  function setCostEditing(cell, editing, options) {
    var opts = options || {};
    var view = cell.querySelector('.req-cost-view');
    var form = cell.querySelector('.req-cost-form');
    var err = cell.querySelector('.req-cost-err');
    if (!view || !form) return;
    var input = form.querySelector('input[name="cost"]');
    if (err && !opts.keepError) {
      err.hidden = true;
      err.textContent = '';
    }
    view.hidden = editing;
    form.hidden = !editing;
    if (editing && input) {
      input.focus();
      input.select();
    } else if (!editing) {
      if (input && input.dataset.orig !== undefined) input.value = input.dataset.orig;
      if (!opts.skipFocus) {
        var editBtn = view.querySelector('.req-cost-edit-btn');
        if (editBtn) editBtn.focus();
      }
    }
  }

  function refreshFarmStatsInPlace(panel) {
    if (!panel) return;
    var base = panel.dataset.reqBase || '/requests';
    var month = panel.dataset.reqMonth || '';
    var tab = panel.dataset.reqTab || 'farm';
    var endpoint = panel.dataset.reqPanelUrl || '/requests/panel';
    var filterForm = panel.querySelector('.req-panel-body > form.req-filters');
    var params = new URLSearchParams();
    if (filterForm) {
      new FormData(filterForm).forEach(function (val, key) {
        if (val !== '' && key !== 'tab' && key !== 'month') params.set(key, String(val));
      });
    } else {
      new URLSearchParams(location.search).forEach(function (val, key) {
        params.set(key, val);
      });
    }
    if (endpoint === '/requests/panel') {
      params.set('req_base', base);
      if (month) params.set('req_month', month);
      if (tab) params.set('req_tab', tab);
    }
    var mySeq = ++farmStatsSeq;
    fetch(endpoint + '?' + params.toString(), {
      headers: { 'X-Requested-With': 'fetch' },
      credentials: 'same-origin'
    }).then(function (r) {
      return r.ok ? r.text() : Promise.reject();
    }).then(function (html) {
      if (mySeq !== farmStatsSeq) return;
      var doc = new DOMParser().parseFromString(html, 'text/html');
      var nextPanel = doc.getElementById(panel.id || 'farm-requests-requests');
      if (!nextPanel) return;
      var curStats = panel.querySelector('.req-panel-body > .req-stats');
      var nextStats = nextPanel.querySelector('.req-panel-body > .req-stats');
      if (curStats && nextStats) curStats.replaceWith(nextStats);
      var curBreak = panel.querySelector('.req-panel-body > .req-breakdowns');
      var nextBreak = nextPanel.querySelector('.req-panel-body > .req-breakdowns');
      if (curBreak && nextBreak) curBreak.replaceWith(nextBreak);
    }).catch(function () {});
  }

  document.addEventListener('click', function (e) {
    var editBtn = e.target.closest && e.target.closest('.req-cost-edit-btn');
    if (editBtn) {
      var cell = editBtn.closest('[data-cost-cell]');
      if (cell) setCostEditing(cell, true);
      return;
    }
    var cancelBtn = e.target.closest && e.target.closest('.req-cost-cancel-btn');
    if (cancelBtn) {
      var cell2 = cancelBtn.closest('[data-cost-cell]');
      if (cell2) setCostEditing(cell2, false);
    }
  });

  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    var form = e.target && e.target.closest && e.target.closest('.req-cost-form');
    if (!form || form.hidden) return;
    var cell = form.closest('[data-cost-cell]');
    if (cell) setCostEditing(cell, false);
  });

  document.addEventListener('submit', function (e) {
    var form = e.target && e.target.closest && e.target.closest('.req-cost-form');
    if (!form) return;
    e.preventDefault();
    var cell = form.closest('[data-cost-cell]');
    if (!cell || cell.classList.contains('is-saving')) return;
    var input = form.querySelector('input[name="cost"]');
    var err = cell.querySelector('.req-cost-err');
    var valEl = cell.querySelector('.req-cost-val');
    var saveBtn = form.querySelector('button[type="submit"]');
    var panel = cell.closest('#farm-requests-requests');

    if (err) {
      err.hidden = true;
      err.textContent = '';
    }
    cell.classList.add('is-saving');
    if (saveBtn) saveBtn.disabled = true;

    fetch(form.getAttribute('action'), {
      method: 'POST',
      body: new FormData(form),
      headers: {
        'X-Requested-With': 'fetch',
        'Accept': 'application/json'
      },
      credentials: 'same-origin'
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        return { ok: r.ok, data: data };
      });
    }).then(function (res) {
      cell.classList.remove('is-saving');
      if (saveBtn) saveBtn.disabled = false;
      if (!res.ok || !res.data || !res.data.ok) {
        if (err) {
          err.textContent = (res.data && res.data.error) || 'Не удалось сохранить Cost.';
          err.hidden = false;
        }
        if (input) input.focus();
        return;
      }
      if (valEl) {
        valEl.textContent = res.data.cost_label;
        valEl.classList.remove('muted');
      }
      if (input) {
        input.value = res.data.cost_input;
        input.dataset.orig = res.data.cost_input;
      }
      setCostEditing(cell, false);
      cell.classList.remove('is-saved');
      void cell.offsetWidth;
      cell.classList.add('is-saved');
      setTimeout(function () { cell.classList.remove('is-saved'); }, 1200);
      reqCache.clear();
      pageCache.clear();
      refreshFarmStatsInPlace(panel);
    }).catch(function () {
      cell.classList.remove('is-saving');
      if (saveBtn) saveBtn.disabled = false;
      if (err) {
        err.textContent = 'Ошибка сети. Попробуйте ещё раз.';
        err.hidden = false;
      }
      if (input) input.focus();
    });
  });

  // ── viewport-sticky table headers for horizontally scrollable farm tables ─
  var stickyBar = null;
  var stickyTarget = null;
  var stickyRaf = 0;

  function ensureStickyBar() {
    if (stickyBar) return stickyBar;
    stickyBar = el('div', 'req-sticky-head');
    stickyBar.setAttribute('aria-hidden', 'true');
    stickyBar.hidden = true;
    document.body.appendChild(stickyBar);
    return stickyBar;
  }

  function topHeaderBottom() {
    var top = document.querySelector('.top');
    if (!top) return 0;
    var rect = top.getBoundingClientRect();
    return Math.max(0, Math.round(rect.bottom));
  }

  function syncStickyMirror(wrap) {
    var bar = ensureStickyBar();
    var table = wrap.querySelector('table');
    var thead = table && table.querySelector('thead');
    if (!table || !thead) { bar.hidden = true; stickyTarget = null; return; }

    var wrapRect = wrap.getBoundingClientRect();
    var tableRect = table.getBoundingClientRect();
    var srcThs = Array.prototype.slice.call(thead.querySelectorAll('tr th'));
    if (!srcThs.length) { bar.hidden = true; stickyTarget = null; return; }

    var mirrorTable = document.createElement('table');
    mirrorTable.style.width = tableRect.width + 'px';
    var mirrorHead = document.createElement('thead');
    var mirrorRow = document.createElement('tr');
    srcThs.forEach(function (th) {
      var mth = document.createElement('th');
      if (th.classList.contains('num')) mth.className = 'num';
      if (th.classList.contains('req-col-sticky')) mth.classList.add('req-col-sticky');
      mth.textContent = th.textContent;
      mth.style.width = th.getBoundingClientRect().width + 'px';
      mirrorRow.appendChild(mth);
    });
    mirrorHead.appendChild(mirrorRow);
    mirrorTable.appendChild(mirrorHead);

    bar.replaceChildren(mirrorTable);
    bar.style.left = wrapRect.left + 'px';
    bar.style.width = wrapRect.width + 'px';
    bar.scrollLeft = wrap.scrollLeft;
    stickyTarget = wrap;
  }

  function updateStickyHeaders() {
    stickyRaf = 0;
    var bar = ensureStickyBar();
    var headerBottom = topHeaderBottom();
    var wraps = Array.prototype.slice.call(document.querySelectorAll('[data-sticky-table]'));
    var active = null;

    for (var i = 0; i < wraps.length; i++) {
      var wrap = wraps[i];
      if (!wrap.offsetParent) continue;
      var table = wrap.querySelector('table');
      var thead = table && table.querySelector('thead');
      if (!table || !thead) continue;
      var theadRect = thead.getBoundingClientRect();
      var tableRect = table.getBoundingClientRect();
      if (theadRect.top < headerBottom && tableRect.bottom > headerBottom + theadRect.height + 16) {
        active = wrap;
        break;
      }
    }

    if (!active) {
      bar.hidden = true;
      stickyTarget = null;
      return;
    }

    if (stickyTarget !== active) {
      syncStickyMirror(active);
    } else {
      var wRect = active.getBoundingClientRect();
      var tbl = active.querySelector('table');
      var tRect = tbl ? tbl.getBoundingClientRect() : null;
      var mTbl = bar.querySelector('table');
      if (mTbl && tRect && Math.abs(parseFloat(mTbl.style.width || '0') - tRect.width) > 1) {
        syncStickyMirror(active);
      } else {
        bar.style.left = wRect.left + 'px';
        bar.style.width = wRect.width + 'px';
        bar.scrollLeft = active.scrollLeft;
      }
    }
    bar.style.top = headerBottom + 'px';
    bar.hidden = false;
  }

  function scheduleStickyUpdate() {
    if (stickyRaf) return;
    stickyRaf = requestAnimationFrame(updateStickyHeaders);
  }

  function initStickyTables() {
    document.querySelectorAll('[data-sticky-table]').forEach(function (wrap) {
      if (wrap.dataset.stickyBound) return;
      wrap.dataset.stickyBound = '1';
      wrap.addEventListener('scroll', function () {
        if (stickyTarget === wrap && stickyBar && !stickyBar.hidden) {
          stickyBar.scrollLeft = wrap.scrollLeft;
        }
      }, { passive: true });
    });
    stickyTarget = null;
    scheduleStickyUpdate();
  }

  // ── Excel-style cell height clamp with expand/collapse toggle ─────────────
  function setClampExpanded(box, expanded) {
    box.classList.toggle('is-expanded', expanded);
    var btn = box.parentNode && box.parentNode.querySelector('.farm-clamp-toggle');
    if (btn) {
      btn.textContent = expanded ? 'Свернуть ▴' : 'Ещё ▾';
      btn.setAttribute('aria-expanded', String(expanded));
      btn.title = expanded ? 'Свернуть ячейку' : 'Показать полностью';
    }
    stickyTarget = null;
    scheduleStickyUpdate();
  }

  function initFarmClamps(root) {
    (root || document).querySelectorAll('[data-farm-clamp]').forEach(function (box) {
      if (!box.offsetParent) return;
      var wasExpanded = box.classList.contains('is-expanded');
      if (wasExpanded) box.classList.remove('is-expanded');
      var overflows = box.scrollHeight > box.clientHeight + 2;
      if (wasExpanded && overflows) box.classList.add('is-expanded');

      var existingBtn = box.parentNode && box.parentNode.querySelector('.farm-clamp-toggle');
      if (!overflows) {
        box.classList.remove('is-overflow', 'is-expanded');
        box.removeAttribute('title');
        if (existingBtn) existingBtn.remove();
        return;
      }

      box.classList.add('is-overflow');
      if (!existingBtn) {
        var btn = el('button', 'farm-clamp-toggle', wasExpanded ? 'Свернуть ▴' : 'Ещё ▾');
        btn.type = 'button';
        btn.setAttribute('aria-expanded', String(wasExpanded));
        btn.title = wasExpanded ? 'Свернуть ячейку' : 'Показать полностью';
        btn.addEventListener('click', function () {
          setClampExpanded(box, !box.classList.contains('is-expanded'));
        });
        box.parentNode.appendChild(btn);
      }
      if (!box.dataset.clampBound) {
        box.dataset.clampBound = '1';
        box.addEventListener('click', function (e) {
          if (box.classList.contains('is-expanded')) return;
          if (e.target.closest && e.target.closest('a, button, input, select, form')) return;
          setClampExpanded(box, true);
        });
      }
    });
  }

  window.addEventListener('scroll', scheduleStickyUpdate, { passive: true });
  window.addEventListener('resize', function () {
    initFarmClamps(document);
    stickyTarget = null;
    scheduleStickyUpdate();
  }, { passive: true });
  document.addEventListener('toggle', function () {
    initFarmClamps(document);
    stickyTarget = null;
    scheduleStickyUpdate();
  }, true);

  // ── manual entry modal for farm requests / ad accounts / social accounts ──
  var QTY_LABELS = {
    standard: 'Кол-во рабочих аккаунтов',
    issue_setup: 'Кол-во кабинетов',
    issue_soc: 'Кол-во соцов',
    issue_bm: 'Кол-во БМ',
    issue_account: 'Кол-во кабинетов',
    issue_fan_page: 'Кол-во фан пейджей'
  };

  function getFarmDialog() {
    return document.getElementById('farm-create-dialog');
  }

  function showModalError(dialog, msg) {
    var box = dialog && dialog.querySelector('[data-modal-err]');
    if (!box) return;
    if (!msg) {
      box.hidden = true;
      box.textContent = '';
    } else {
      box.textContent = msg;
      box.hidden = false;
      box.scrollIntoView({ block: 'nearest' });
    }
  }

  function setModalTab(dialog, tab) {
    if (!dialog) return;
    showModalError(dialog, '');
    dialog.querySelectorAll('[data-modal-tab]').forEach(function (btn) {
      var on = btn.dataset.modalTab === tab;
      btn.classList.toggle('on', on);
      btn.setAttribute('aria-selected', String(on));
    });
    dialog.querySelectorAll('[data-modal-pane]').forEach(function (pane) {
      pane.hidden = pane.dataset.modalPane !== tab;
    });
  }

  function syncRequestModalFields(dialog) {
    var form = dialog && dialog.querySelector('[data-modal-pane="request"]');
    if (!form) return;
    var kindInput = form.querySelector('input[name="request_kind"]:checked');
    var kind = kindInput ? kindInput.value : 'standard';
    var statusInput = form.querySelector('input[name="initial_status"]:checked');
    var status = statusInput ? statusInput.value : 'new';

    form.querySelectorAll('[data-show-kind]').forEach(function (grp) {
      var allowed = (grp.dataset.showKind || '').split(/\s+/);
      var show = allowed.indexOf(kind) !== -1;
      grp.hidden = !show;
      grp.querySelectorAll('input, select, textarea').forEach(function (el) {
        if (!el.matches('[data-std-new-soc], [data-std-new-bm]')) {
          el.disabled = !show;
        } else {
          el.disabled = !show;
        }
      });
    });

    // Re-apply new-soc / new-bm disable state when standard is visible
    if (kind === 'standard') {
      var newSoc = form.querySelector('[data-std-new-soc]');
      var socIn = form.querySelector('[data-std-soc-input]');
      if (newSoc && socIn) socIn.disabled = Boolean(newSoc.checked);
      var newBm = form.querySelector('[data-std-new-bm]');
      var bmIn = form.querySelector('[data-std-bm-input]');
      if (newBm && bmIn) bmIn.disabled = Boolean(newBm.checked);
    }

    var qtyLbl = form.querySelector('[data-qty-label]');
    if (qtyLbl) {
      qtyLbl.textContent = (QTY_LABELS[kind] || 'Кол-во') + ' ';
      var star = el('span', 'farm-req', '*');
      qtyLbl.appendChild(star);
    }

    var doneBox = form.querySelector('[data-done-section]');
    if (doneBox) {
      var isDone = status === 'done';
      doneBox.hidden = !isDone;
      doneBox.querySelectorAll('[data-done-kind]').forEach(function (el) {
        var allowed = (el.dataset.doneKind || '').split(/\s+/);
        var show = isDone && allowed.indexOf(kind) !== -1;
        el.hidden = !show;
        el.querySelectorAll('input, select, textarea').forEach(function (inp) {
          inp.disabled = !show;
        });
      });
    }
  }

  function addCardPairRow(list) {
    var row = el('div', 'farm-card-pair');
    row.setAttribute('data-card-pair', '');
    var idIn = document.createElement('input');
    idIn.type = 'text';
    idIn.placeholder = 'ID кабинета';
    idIn.setAttribute('data-pair-id', '');
    var cardIn = document.createElement('input');
    cardIn.type = 'text';
    cardIn.placeholder = 'Номер карты (13–19 цифр)';
    cardIn.inputMode = 'numeric';
    cardIn.setAttribute('data-pair-card', '');
    var delBtn = el('button', 'farm-pair-del', '×');
    delBtn.type = 'button';
    delBtn.title = 'Удалить строку';
    delBtn.setAttribute('aria-label', 'Удалить строку');
    delBtn.setAttribute('data-remove-card-row', '');
    row.appendChild(idIn);
    row.appendChild(cardIn);
    row.appendChild(delBtn);
    list.appendChild(row);
    idIn.focus();
  }

  function showFarmBanner(msg) {
    var banner = document.getElementById('farm-action-msg');
    if (!banner) return;
    banner.textContent = msg;
    banner.hidden = false;
    banner.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }

  function refreshFarmPanelAfterCreate(openFoldId, msg) {
    reqCache.clear();
    pageCache.clear();
    var panel = document.getElementById('farm-requests-requests');
    if (!panel) { location.reload(); return; }
    var base = panel.dataset.reqBase || '/requests';
    var month = panel.dataset.reqMonth || '';
    var tab = panel.dataset.reqTab || 'farm';
    var endpoint = panel.dataset.reqPanelUrl || '/requests/panel';
    var filterForm = panel.querySelector('.req-panel-body > form.req-filters');
    var params = new URLSearchParams();
    if (filterForm) {
      new FormData(filterForm).forEach(function (val, key) {
        if (val !== '' && key !== 'tab' && key !== 'month') params.set(key, String(val));
      });
    }
    if (endpoint === '/requests/panel') {
      params.set('req_base', base);
      if (month) params.set('req_month', month);
      if (tab) params.set('req_tab', tab);
    }
    var openIds = {};
    panel.querySelectorAll('details[id][open]').forEach(function (d) { openIds[d.id] = true; });
    if (openFoldId) openIds[openFoldId] = true;

    fetch(endpoint + '?' + params.toString(), {
      headers: { 'X-Requested-With': 'fetch' },
      credentials: 'same-origin'
    }).then(function (r) {
      return r.ok ? r.text() : Promise.reject();
    }).then(function (html) {
      var doc = new DOMParser().parseFromString(html, 'text/html');
      var next = doc.getElementById('farm-requests-requests');
      if (!next) { location.reload(); return; }
      next.open = true;
      Object.keys(openIds).forEach(function (id) {
        var t = next.querySelector('#' + CSS.escape(id));
        if (t) t.open = true;
      });
      panel.replaceWith(next);
      initPickers(next);
      initReqCharts(next);
      initFarmClamps(next);
      initStickyTables();
      showFarmBanner(msg);
      if (openFoldId) {
        var fold = next.querySelector('#' + CSS.escape(openFoldId));
        if (fold && fold.scrollIntoView) fold.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      }
    }).catch(function () {
      location.reload();
    });
  }

  document.addEventListener('click', function (e) {
    var opener = e.target.closest && e.target.closest('[data-open-farm-modal]');
    if (opener) {
      var dialog = getFarmDialog();
      if (!dialog) return;
      var targetTab = opener.dataset.openFarmModal || 'request';
      setModalTab(dialog, targetTab);
      syncRequestModalFields(dialog);
      if (typeof dialog.showModal === 'function') dialog.showModal();
      else dialog.setAttribute('open', '');
      return;
    }

    var closer = e.target.closest && e.target.closest('[data-modal-close]');
    if (closer) {
      var dlg = closer.closest('dialog');
      if (dlg) {
        if (typeof dlg.close === 'function') dlg.close();
        else dlg.removeAttribute('open');
      }
      return;
    }

    var tabBtn = e.target.closest && e.target.closest('[data-modal-tab]');
    if (tabBtn) {
      setModalTab(tabBtn.closest('dialog'), tabBtn.dataset.modalTab);
      return;
    }

    var addRowBtn = e.target.closest && e.target.closest('[data-add-card-row]');
    if (addRowBtn) {
      var list = addRowBtn.closest('[data-done-kind]').querySelector('[data-cards-list]');
      if (list) addCardPairRow(list);
      return;
    }

    var delRowBtn = e.target.closest && e.target.closest('[data-remove-card-row]');
    if (delRowBtn) {
      var list2 = delRowBtn.closest('[data-cards-list]');
      var row = delRowBtn.closest('[data-card-pair]');
      if (list2 && row) {
        if (list2.querySelectorAll('[data-card-pair]').length > 1) {
          row.remove();
        } else {
          row.querySelectorAll('input').forEach(function (inp) { inp.value = ''; });
        }
      }
      return;
    }

    // Close modal when clicking directly on backdrop
    var clickedDlg = e.target && e.target.id === 'farm-create-dialog' ? e.target : null;
    if (clickedDlg) {
      var rect = clickedDlg.getBoundingClientRect();
      var outside = e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom;
      if (outside && typeof clickedDlg.close === 'function') clickedDlg.close();
    }
  });

  document.addEventListener('change', function (e) {
    var t = e.target;
    if (!t || !t.closest) return;
    var dialog = t.closest('#farm-create-dialog');
    if (!dialog) return;

    if (t.matches('input[name="request_kind"], input[name="initial_status"], [data-std-new-soc], [data-std-new-bm]')) {
      // Auto-pick suggested farmer when switching kind if no farmer manually picked
      if (t.matches('input[name="request_kind"]')) {
        var opSel = dialog.querySelector('[data-req-op-select]');
        if (opSel && !opSel.dataset.userTouched) {
          var suggested = t.dataset.sashaOp || t.dataset.egorOp || '';
          if (suggested) opSel.value = suggested;
        }
      }
      syncRequestModalFields(dialog);
      return;
    }

    if (t.matches('[data-req-op-select]')) {
      t.dataset.userTouched = '1';
      return;
    }

    if (t.matches('[data-req-buyer-select]')) {
      var opt = t.options[t.selectedIndex];
      if (opt && opt.value) {
        var tagIn = dialog.querySelector('[data-req-tag-input]');
        var nameIn = dialog.querySelector('[data-req-name-input]');
        if (tagIn && opt.dataset.tag) tagIn.value = opt.dataset.tag;
        if (nameIn && opt.dataset.name) nameIn.value = opt.dataset.name;
      }
      return;
    }

    if (t.matches('[data-acct-buyer-select]')) {
      var opt2 = t.options[t.selectedIndex];
      if (opt2 && opt2.value) {
        var tagIn2 = dialog.querySelector('[data-acct-tag-input]');
        var nameIn2 = dialog.querySelector('[data-acct-name-input]');
        if (tagIn2 && opt2.dataset.tag) tagIn2.value = opt2.dataset.tag;
        if (nameIn2 && opt2.dataset.name) nameIn2.value = opt2.dataset.name;
      }
      return;
    }

    if (t.matches('[data-soc-buyer-select]')) {
      var opt3 = t.options[t.selectedIndex];
      if (opt3 && opt3.value) {
        var tagIn3 = dialog.querySelector('[data-soc-tag-input]');
        if (tagIn3 && opt3.dataset.tag) tagIn3.value = opt3.dataset.tag;
      }
      return;
    }

    if (t.matches('[data-soc-pick]')) {
      var sOpt = t.options[t.selectedIndex];
      var sName = dialog.querySelector('[data-soc-manual-input]');
      var sBm = dialog.querySelector('[data-soc-bm-input]');
      if (sOpt && sOpt.value) {
        if (sName) sName.value = sOpt.dataset.name || '';
        if (sBm && sOpt.dataset.bm) sBm.value = sOpt.dataset.bm;
      }
      return;
    }

    if (t.matches('[data-acct-soc-pick]')) {
      var aOpt = t.options[t.selectedIndex];
      var aName = dialog.querySelector('[data-acct-soc-name]');
      var aBm = dialog.querySelector('[data-acct-bm-id]');
      if (aOpt && aOpt.value) {
        if (aName) aName.value = aOpt.dataset.name || '';
        if (aBm && aOpt.dataset.bm) aBm.value = aOpt.dataset.bm;
      }
    }
  });

  document.addEventListener('submit', function (e) {
    var form = e.target && e.target.closest && e.target.closest('[data-farm-create-form]');
    if (!form) return;
    e.preventDefault();
    var dialog = form.closest('#farm-create-dialog');
    var submitBtn = form.querySelector('[data-modal-submit]');
    showModalError(dialog, '');

    // Serialize dynamic ad account / card pairs when present
    var cardsHidden = form.querySelector('[data-cards-json]');
    if (cardsHidden) {
      var pairs = [];
      form.querySelectorAll('[data-card-pair]').forEach(function (row) {
        var aid = (row.querySelector('[data-pair-id]').value || '').trim();
        var card = (row.querySelector('[data-pair-card]').value || '').trim();
        if (aid || card) pairs.push({ account_id: aid, card_number: card });
      });
      cardsHidden.value = JSON.stringify(pairs);
    }

    var origText = submitBtn ? submitBtn.textContent : '';
    if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = 'Сохранение…'; }

    fetch(form.getAttribute('action'), {
      method: 'POST',
      body: new FormData(form),
      headers: {
        'X-Requested-With': 'fetch',
        'Accept': 'application/json'
      },
      credentials: 'same-origin'
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        return { ok: r.ok, data: data };
      });
    }).then(function (res) {
      if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = origText; }
      if (!res.ok || !res.data || !res.data.ok) {
        showModalError(dialog, (res.data && res.data.error) || 'Не удалось сохранить запись.');
        return;
      }
      var pane = form.dataset.modalPane;
      var statusVal = '';
      var stRadio = form.querySelector('input[name="initial_status"]:checked');
      if (stRadio) statusVal = stRadio.value;
      var openFoldId = 'farm-requests-recent-requests';
      if (pane === 'ad_account') openFoldId = 'farm-ad-accounts-ledger';
      else if (pane === 'request' && (statusVal === 'new' || statusVal === 'in_progress')) openFoldId = 'farm-requests-unresolved-requests';
      if (dialog && typeof dialog.close === 'function') dialog.close();
      refreshFarmPanelAfterCreate(openFoldId, res.data.message || 'Запись сохранена.');
    }).catch(function () {
      if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = origText; }
      showModalError(dialog, 'Ошибка сети. Попробуйте ещё раз.');
    });
  });

  initAll(document);
})();
