// The signed-out landing page (templates/home.html).
// 1. Every link or form marked data-gate asks for a free account first. The
//    sign-in button carries ?next= so the visitor lands where they were going.
//    Without JavaScript, or a browser without <dialog>, the links just work.
// 2. The big logo at the bottom plays its animation each time it comes into
//    view, and resets once it has left the screen.
(function () {
  const pop = document.getElementById('gatepop');
  const login = document.getElementById('gateLogin');

  // Where the link or form would have gone, as a path on this site.
  function target(el) {
    let u;
    if (el.tagName === 'FORM') {
      u = new URL(el.getAttribute('action') || '/', location.href);
      for (const [k, v] of new FormData(el)) {
        if (typeof v === 'string' && v.trim()) u.searchParams.set(k, v.trim());
      }
    } else {
      u = new URL(el.getAttribute('href') || '/', location.href);
    }
    if (u.origin !== location.origin) return '/';
    return u.pathname + u.search + u.hash;
  }

  function gate(e, el) {
    if (!pop || typeof pop.showModal !== 'function' || !login) return; // let it go
    e.preventDefault();
    login.href = '/login?next=' + encodeURIComponent(target(el));
    if (!pop.open) pop.showModal();
  }

  document.addEventListener('click', (e) => {
    // A script on the map may already have handled the click (the state picker).
    if (e.defaultPrevented) return;
    const a = e.target.closest('a[data-gate], #states .indiamap a[href]');
    if (a) gate(e, a);
  });
  document.addEventListener('submit', (e) => {
    const f = e.target.closest('form[data-gate]');
    if (f) gate(e, f);
  });
  if (pop) pop.addEventListener('click', (e) => { if (e.target === pop) pop.close('close'); });

  // The logo animation.
  const mark = document.getElementById('lpmark');
  if (!mark) return;
  const still = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (still || typeof IntersectionObserver === 'undefined') {
    mark.classList.add('lpon');
    return;
  }
  mark.classList.add('lpready');      // hidden until it plays; without JS it simply shows
  new IntersectionObserver((entries) => {
    for (const en of entries) {
      if (en.isIntersecting && en.intersectionRatio >= 0.35) mark.classList.add('lpon');
      else if (!en.isIntersecting) mark.classList.remove('lpon');
    }
  }, { threshold: [0, 0.35] }).observe(mark);
})();
