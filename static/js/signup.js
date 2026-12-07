// The "Create account" tab of templates/auth.html. Makes the account (email and
// password), then opens /profile, where the questions about the company are
// asked once. The session cookie is set by /auth/signup itself.
function message(detail) {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail) && detail.length && detail[0].msg) return detail[0].msg;
  return 'Could not create the account. Please check the details and try again.';
}

function go(e) {
  e.preventDefault();
  const f = e.target;
  // The Create button, not the eye in the password box (also a button).
  const btn = f.querySelector('button[type=submit]');
  const err = document.getElementById('err');
  err.textContent = '';
  btn.disabled = true;
  btn.textContent = 'Creating your account…';
  fetch('/auth/signup', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email: f.email.value.trim(), password: f.password.value }),
  })
    .then((r) => r.json().then((d) => {
      if (r.ok) return location.assign('/profile');
      err.textContent = message(d.detail);
      btn.disabled = false;
      btn.textContent = 'Create free account';
    }))
    .catch(() => {
      err.textContent = 'Could not reach the server. Please try again.';
      btn.disabled = false;
      btn.textContent = 'Create free account';
    });
}
document.getElementById('f').addEventListener('submit', go);

// The eye in the password box: shows the password while pressed in, hides it again.
const pwBtn = document.querySelector('[data-pw]');
if (pwBtn) pwBtn.addEventListener('click', () => {
  const pw = document.getElementById('pw');
  const show = pw.type === 'password';
  pw.type = show ? 'text' : 'password';
  pwBtn.setAttribute('aria-pressed', String(show));
  pwBtn.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
});
