// Create tender pages (private_nit1-3.html). Every page works without this
// file; it only hides boxes that do not apply, adds BOQ rows, and uploads
// tender documents as a raw body. No HTML strings: elements are made with
// createElement and filled through textContent.
(function () {
  "use strict";

  function $(id) { return document.getElementById(id); }
  function say(el, msg) { if (el) el.textContent = msg || ""; }
  function each(list, fn) { Array.prototype.forEach.call(list, fn); }

  async function problem(res) {
    try { return (await res.json()).detail || "Something went wrong."; }
    catch (e) { return "Something went wrong."; }
  }

  // ---- page 1: invited list for Limited / Single, cover boxes by count -------
  var type = $("pvtype"), invite = $("pvinvite");
  if (type && invite) {
    var showInvite = function () { invite.hidden = type.value === "Open"; };
    type.addEventListener("change", showInvite);
    showInvite();
  }
  var covers = $("pvcovers");
  if (covers) {
    var showCovers = function () {
      var n = Number(covers.value) || 1;
      var boxes = Math.max(1, n - 1);       // the last cover is the BOQ
      each(document.querySelectorAll(".pvcdocs"), function (d) {
        d.hidden = Number(d.dataset.need) > boxes;
      });
      each(document.querySelectorAll(".pvcovers li"), function (li) {
        li.classList.toggle("on", Number(li.dataset.cover) === n);
      });
    };
    covers.addEventListener("change", showCovers);
    showCovers();
  }

  // ---- page 2: EMD fixed or %, districts follow the state, more BOQ rows ----
  var emdType = $("pvemdtype");
  if (emdType) {
    var showEmd = function () {
      each(document.querySelectorAll(".pvemd"), function (d) {
        d.hidden = d.dataset.emd !== (emdType.value || "Fixed");
      });
    };
    emdType.addEventListener("change", showEmd);
    showEmd();
  }
  var state = $("pvstate"), district = $("pvdistrict");
  if (state && district) {
    var narrow = function () {
      var st = state.value;
      each(district.querySelectorAll("optgroup"), function (g) {
        var on = !st || g.label === st;
        g.hidden = !on;
        g.disabled = !on;
      });
      var chosen = district.selectedOptions[0];
      if (chosen && chosen.parentElement.tagName === "OPTGROUP" && chosen.parentElement.disabled) {
        district.value = "";
      }
    };
    state.addEventListener("change", narrow);
    narrow();
  }
  var rows = $("pvboqrows"), add = $("pvaddrow");
  if (rows && add) {
    var MAXROWS = 50;
    var renumber = function (tr, i) {
      tr.cells[0].textContent = String(i);
      each(tr.querySelectorAll("input,select"), function (el) {
        el.name = el.name.replace(/_\d+$/, "_" + i);
        var label = el.getAttribute("aria-label") || "";
        el.setAttribute("aria-label", label.replace(/\d+$/, String(i)));
        el.value = "";
        el.removeAttribute("aria-invalid");
        el.removeAttribute("aria-describedby");
      });
      each(tr.querySelectorAll(".pverr"), function (e) { e.remove(); });
    };
    var sync = function () { add.hidden = rows.rows.length >= MAXROWS; };
    add.addEventListener("click", function () {
      if (rows.rows.length >= MAXROWS) return;
      var tr = rows.rows[rows.rows.length - 1].cloneNode(true);
      renumber(tr, rows.rows.length + 1);
      rows.appendChild(tr);
      tr.querySelector("input").focus();
      sync();
    });
    sync();
  }

  // ---- page 3: upload a tender document ---------------------------------------
  var up = $("pvup");
  if (!up) return;
  var file = $("pvdocfile"), kind = $("pvdockind"), stateEl = $("pvdocstate"), bar = $("pvdocbar");
  var MAX = 4000000;
  file.addEventListener("change", async function () {
    var f = file.files[0];
    if (!f) return;
    if (f.size > MAX) { say(stateEl, "Too big. The limit is 4 MB."); file.value = ""; return; }
    var okTypes = kind.value === "nit" ? ["application/pdf"] : ["application/pdf", "image/jpeg", "image/png"];
    if (okTypes.indexOf(f.type) < 0) {
      say(stateEl, kind.value === "nit" ? "The NIT must be a PDF." : "Upload a PDF, JPG or PNG file.");
      file.value = "";
      return;
    }
    say(stateEl, "Uploading " + f.name);
    bar.hidden = false;
    bar.removeAttribute("value");
    file.disabled = true;
    try {
      var res = await fetch("/private/" + up.dataset.pid + "/doc", {
        method: "POST",
        headers: { "Content-Type": f.type, "X-Doc-Kind": kind.value,
                   "X-Filename": encodeURIComponent(f.name) },
        body: f
      });
      if (!res.ok) throw new Error(await problem(res));
      var doc = await res.json();
      say(stateEl, "✓ " + doc.name + ". Choose another file to add more.");
      // The list and the to-do box change with each upload; the typed dates
      // must not be lost, so only a reload of what changed would do. A save
      // keeps everything, so ask for one instead of reloading.
      var hint = $("pvdocsaved");
      if (!hint) {
        hint = document.createElement("p");
        hint.id = "pvdocsaved";
        hint.className = "pvsub";
        up.appendChild(hint);
      }
      say(hint, "Uploaded. Press Save at the bottom to see it in the list.");
    } catch (e) {
      say(stateEl, e && e.message && e.message !== "Failed to fetch" ? e.message
                                                 : "Could not upload. Check your connection.");
    }
    bar.hidden = true;
    file.disabled = false;
    file.value = "";
  });
})();
