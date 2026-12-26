// Only for the console's signed-in pages. Keep no copy of the page or its data.
(function () {
  "use strict";
  const main = document.querySelector("main[data-owner-ms]");
  if (!main) return;
  const logout = main.querySelector('form[action="sign-out"]');
  const lifetime = Number(main.dataset.ownerMs);
  const began = Date.now() - performance.now();
  let channel, timer, cleared = false, ended = false, signingOut = false;

  function clear() {
    if (ended) return;
    cleared = true;
    document.title = "Avocado Shack";
    main.hidden = true;
    main.replaceChildren();
  }

  function finish() {
    if (ended) return;
    clear();
    ended = true;
    clearTimeout(timer);
    if (channel) channel.close();
    const link = document.createElement("a");
    link.href = "sign-in";
    link.textContent = "Sign in to see the shop";
    main.append(link);
    main.hidden = false;
  }

  function remaining() {
    return lifetime - Math.max(performance.now(), Date.now() - began);
  }

  function check() {
    const left = remaining();
    if (!(left > 0)) return finish();
    // A long session can exceed the browser's maximum timer interval.
    timer = setTimeout(check, Math.min(left, 2147483647));
  }

  function resume() {
    if (cleared && !ended && !document.hidden) {
      // Never resubmit an account form. A new GET has to pass the server gate again.
      if (logout) location.replace("account");
      else location.reload();
    }
  }

  window.addEventListener("pagehide", function () {
    // The normal form is navigating away after sign-out. Notify pages opened during the POST too.
    if (signingOut && !ended) channel.postMessage("close");
    clear();
  });
  window.addEventListener("pageshow", resume);
  document.addEventListener("visibilitychange", function () {
    // A device prompt can temporarily obscure the account form.
    if (document.hidden && !logout && !ended) clear();
    else resume();
  });
  try {
    channel = new BroadcastChannel("shop-sign-out");
    channel.onmessage = finish;
    if (logout) logout.addEventListener("submit", function () {
      signingOut = true;
      channel.postMessage("close");
    });
  } catch (_) {
    return finish();
  }
  check();
  if (cleared) return;
  if (document.hidden && !logout) return clear();

  // A sign-out before this script ran cannot be replayed by BroadcastChannel. Check after
  // subscribing, with a fresh request to the same console. A redirect is never approval.
  fetch("account", {
    method: "HEAD", mode: "same-origin", credentials: "same-origin",
    cache: "no-store", redirect: "manual", referrerPolicy: "no-referrer"
  }).then(function (response) {
    if (cleared) return;
    if (!(remaining() > 0) || response.status !== 200 || !main.dataset.ownerUntil ||
        response.headers.get("X-Owner-Until") !== main.dataset.ownerUntil) return finish();
    main.hidden = false;
  }).catch(finish);
}());
