// Founder view helpers: auto-growing comment boxes, and search / filter / "show more" for card lists.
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
    var step = parseInt(root.dataset.page || '12', 10);
    var mode = root.dataset.mode;
    var shown = step, status = '', q = '';
    var scope = root.parentNode;
    var more = root.querySelector('[data-vmore]');
    var empty = root.querySelector('[data-vempty]');
    var search = scope.querySelector('[data-vsearch]');
    var chips = scope.querySelectorAll('[data-vfilter]');

    function apply() {
      var matched = 0;
      items.forEach(function (it) {
        var ok = (!status || it.dataset.status === status) && (!q || (it.dataset.text || '').indexOf(q) > -1);
        if (ok) matched++;
        it.hidden = !ok || (mode === 'more' && matched > shown);
      });
      if (empty) empty.hidden = matched !== 0 || !items.length;
      if (more) {
        var left = matched - shown;
        more.hidden = !(mode === 'more' && left > 0);
        more.textContent = 'Показать ещё ' + Math.min(step, Math.max(left, 0)) + ' из ' + Math.max(left, 0);
      }
    }
    if (search) search.addEventListener('input', function () { q = search.value.trim().toLowerCase(); shown = step; apply(); });
    chips.forEach(function (c) {
      c.addEventListener('click', function () {
        chips.forEach(function (x) { x.classList.toggle('on', x === c); });
        status = c.dataset.vfilter; shown = step; apply();
      });
    });
    if (more) more.addEventListener('click', function () { shown += step; apply(); });
    apply();
  }
  document.querySelectorAll('[data-vlist]').forEach(initList);
})();
