// The save buttons on the signed-in home page (templates/home_signed_in.html).
// Optimistic like the tender page's heart: it fills at once and goes back if
// the request fails. Without this file each card still has its Open link.
document.addEventListener('click', async e => {
  const b = e.target.closest('[data-save]');
  if(!b || b.disabled) return;
  const on = b.getAttribute('aria-pressed') === 'true';
  const paint = v => {
    b.setAttribute('aria-pressed', v ? 'true' : 'false');
    b.setAttribute('aria-label', v ? 'Saved. Press to remove' : 'Save tender');
    b.title = v ? 'Saved' : 'Save tender';
  };
  paint(!on);
  b.disabled = true;
  try{
    const r = await fetch('/wishlist/' + encodeURIComponent(b.dataset.save), {method: on ? 'DELETE' : 'POST'});
    if(!r.ok){
      paint(on);
      flash(r.status === 401 ? 'Sign in to save tenders.' : 'Could not save that just now. Try again.', 'warn');
    }
  }catch(err){
    paint(on);
    flash('Could not reach the server.', 'warn');
  }finally{
    b.disabled = false;
  }
});
