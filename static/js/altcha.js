/**
 * Self-hosted ALTCHA Proof-of-Work solver using WebCrypto SHA-256.
 * Zero external dependencies. Re-initializable after soft SPA navigation.
 */
(function () {
  "use strict";

  const encoder = new TextEncoder();

  function toHex(buffer) {
    const bytes = new Uint8Array(buffer);
    let out = "";
    for (let i = 0; i < bytes.length; i++) {
      out += bytes[i].toString(16).padStart(2, "0");
    }
    return out;
  }

  async function sha256Hex(str) {
    const digest = await crypto.subtle.digest("SHA-256", encoder.encode(str));
    return toHex(digest);
  }

  async function solveChallenge(challengeData) {
    const salt = String(challengeData.salt || "");
    const target = String(challengeData.challenge || "").toLowerCase();
    const maxnumber = Math.max(1, Number(challengeData.maxnumber || 25000));
    const batchSize = 250;

    for (let n = 0; n <= maxnumber; n++) {
      const hash = await sha256Hex(salt + String(n));
      if (hash === target) {
        return n;
      }
      if (n > 0 && n % batchSize === 0) {
        await new Promise((resolve) => setTimeout(resolve, 0));
      }
    }
    return null;
  }

  function encodePayloadBase64(obj) {
    const json = JSON.stringify(obj);
    return btoa(unescape(encodeURIComponent(json)));
  }

  async function initWidget(widget) {
    if (!widget || widget.dataset.altchaState === "loading" || widget.dataset.altchaState === "verified") {
      return;
    }

    const input = widget.querySelector('input[name="altcha"]');
    const statusEl = widget.querySelector(".vpo-altcha-status");
    const challengeUrl = widget.dataset.challengeUrl || "/core/altcha/challenge/";

    if (!input) return;

    widget.dataset.altchaState = "loading";
    widget.classList.remove("is-verified", "is-error");
    if (statusEl) statusEl.textContent = "Verifying browser…";

    if (!window.crypto || !window.crypto.subtle) {
      widget.dataset.altchaState = "error";
      widget.classList.add("is-error");
      if (statusEl) statusEl.textContent = "WebCrypto unavailable (use HTTPS or localhost)";
      return;
    }

    try {
      const resp = await fetch(challengeUrl, {
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      });
      if (!resp.ok) {
        throw new Error("Challenge HTTP " + resp.status);
      }
      const data = await resp.json();
      const number = await solveChallenge(data);
      if (number === null) {
        throw new Error("No solution found");
      }

      const payload = {
        algorithm: data.algorithm || "SHA-256",
        challenge: data.challenge,
        number: number,
        salt: data.salt,
        signature: data.signature,
      };
      input.value = encodePayloadBase64(payload);
      widget.dataset.altchaState = "verified";
      widget.classList.add("is-verified");
      if (statusEl) statusEl.textContent = "Verified";
    } catch (err) {
      widget.dataset.altchaState = "error";
      widget.classList.add("is-error");
      if (statusEl) statusEl.textContent = "Verification failed — click to retry";
      widget.onclick = function () {
        widget.onclick = null;
        widget.dataset.altchaState = "";
        initWidget(widget);
      };
    }
  }

  function initAll(root) {
    const scope = root || document;
    const widgets = scope.querySelectorAll("[data-altcha-widget]");
    widgets.forEach(initWidget);
  }

  window.VPOAltcha = {
    initAll: initAll,
    initWidget: initWidget,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      initAll(document);
    });
  } else {
    initAll(document);
  }
})();
