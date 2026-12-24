// The page a sign-in link opens (hass/owner_dashboard/signin.py). In the page itself, allowed by its hash. The secret of the link stands behind the #:
// a browser never sends that part, so no server on the way sees it. This takes it out of the address and puts it in the form; it talks to nobody.
(function () {
  "use strict";
  var form = document.getElementById("link"), note = document.getElementById("link-note");
  function take() {
    var secret = location.hash.slice(1), good = /^[A-Za-z0-9_-]{43}$/.test(secret);
    if (location.hash) history.replaceState(null, "", location.pathname);
    form.elements.t.value = good ? secret : "";
    form.hidden = !good;
    note.hidden = good;
  }
  window.addEventListener("hashchange", function () { if (location.hash) take(); });   // a newer link, tapped while this page is still open
  take();
}());
