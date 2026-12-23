// The passkey button of the owners' sign-in (hass/owner_dashboard/signin.py). In the page itself, allowed by its hash. It asks the phone,
// puts the answer in the form and sends the form; it talks to nobody else and keeps nothing.
(function () {
  "use strict";
  var form = document.getElementById("passkey"), note = document.getElementById("passkey-note");
  if (!form) return;
  if (!window.PublicKeyCredential) { form.hidden = true; return; }
  function bytes(text) {
    return Uint8Array.from(atob(text.replace(/-/g, "+").replace(/_/g, "/")), function (c) { return c.charCodeAt(0); });
  }
  function put(name, buffer) {
    var raw = String.fromCharCode.apply(null, new Uint8Array(buffer));
    form.elements[name].value = btoa(raw).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  form.addEventListener("submit", function (event) {
    var d = form.dataset, making = "person" in d, ask = { challenge: bytes(d.challenge), timeout: 240000, userVerification: "required" };
    event.preventDefault();
    note.hidden = true;
    if (making) {
      ask = {
        challenge: ask.challenge, timeout: ask.timeout, attestation: "none", rp: { name: "Avocado Shack" },
        user: { id: bytes(d.person), name: d.name, displayName: d.name }, pubKeyCredParams: [{ type: "public-key", alg: -7 }],
        excludeCredentials: d.has.split(" ").filter(Boolean).map(function (id) { return { type: "public-key", id: bytes(id) }; }),
        authenticatorSelection: { residentKey: "required", requireResidentKey: true, userVerification: "required" }
      };
    }
    (making ? navigator.credentials.create({ publicKey: ask }) : navigator.credentials.get({ publicKey: ask })).then(function (made) {
      put("client", made.response.clientDataJSON);
      put("data", making ? made.response.getAuthenticatorData() : made.response.authenticatorData);
      if (!making) { put("id", made.rawId); put("signature", made.response.signature); }
      form.submit();
    }).catch(function () { note.hidden = false; });
  });
}());
