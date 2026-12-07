// Company documents page: upload a file as the raw request body, and save the
// details the user checked. No HTML is built here; errors go in via textContent.
(function () {
  function show(el, msg) { if (el) el.textContent = msg || ""; }

  async function failure(res) {
    try { return (await res.json()).detail || "Something went wrong."; }
    catch (e) { return "Something went wrong."; }
  }

  var up = document.getElementById("docupload");
  if (up) up.addEventListener("submit", async function (ev) {
    ev.preventDefault();
    var err = document.getElementById("docerr"), file = up.file.files[0];
    show(err, "");
    if (!file) return;
    if (file.size > Number(up.dataset.max)) return show(err, "That file is too big.");
    var btn = up.querySelector("button");
    btn.disabled = true;
    try {
      var res = await fetch("/profile/documents", {
        method: "POST",
        headers: {
          "Content-Type": file.type,
          "X-Doc-Type": up.doc_type.value,
          "X-Filename": encodeURIComponent(file.name)
        },
        body: file
      });
      if (res.ok) return location.reload();
      show(err, await failure(res));
    } catch (e) { show(err, "Could not upload. Check your connection."); }
    btn.disabled = false;
  });

  document.querySelectorAll(".docform").forEach(function (form) {
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var err = form.querySelector(".docerr"), fields = {}, body = {};
      show(err, "");
      Array.prototype.forEach.call(form.elements, function (el) {
        if (!el.name) return;
        if (el.name === "issued_on" || el.name === "expires_on") body[el.name] = el.value || null;
        else if (el.value !== "") fields[el.name] = el.type === "number" ? Number(el.value) : el.value;
      });
      body.fields = fields;
      try {
        var res = await fetch("/profile/documents/" + form.dataset.id, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body)
        });
        if (res.ok) return location.reload();
        show(err, await failure(res));
      } catch (e) { show(err, "Could not save. Check your connection."); }
    });
  });
})();
