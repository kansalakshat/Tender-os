// The printable synopsis (/tenders/<id>/synopsis): "Save as PDF / Print" opens the
// browser's own print dialog, where "Save as PDF" is one of the printers. The
// button itself is not printed (synopsis.css).
(function () {
  var b = document.querySelector('[data-print]');
  if (b) b.addEventListener('click', function () { window.print(); });
})();
