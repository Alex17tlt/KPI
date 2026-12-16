// Card-view helpers: auto-growing comment boxes, and search / status filter for card lists.
(function () {
  function grow(t) {
    t.style.height = 'auto';
    t.style.height = t.scrollHeight + 'px';
  }
  document.addEventListener('input', function (e) {
    if (e.target.matches && e.target.matches('textarea.vauto')) grow(e.target);
  });
  // textareas inside a collapsed <details> have no height yet: size them when the section opens
  document.addEventListener('toggle', function (e) {
    var d = e.target;
    if (d.open && d.querySelectorAll) d.querySelectorAll('textarea.vauto').forEach(grow);
  }, true);

  function initList(root) {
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
  document.querySelectorAll('[data-vlist]').forEach(initList);

  function syncKpi(box) {
    var form = box.form || (box.closest && box.closest('form'));
    if (!form) return;
    form.querySelectorAll('[data-kpi-fields]').forEach(function (el) { el.hidden = !box.checked; });
  }
  document.addEventListener('change', function (e) {
    if (e.target && e.target.matches && e.target.matches('[data-kpi-toggle]')) syncKpi(e.target);
  });
  document.querySelectorAll('[data-kpi-toggle]').forEach(syncKpi);
})();
