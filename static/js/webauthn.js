/**
 * Virtual Pipe Organ — WebAuthn / FIDO2 Passkeys Controller
 * Vanilla JS with event delegation + support for soft SPA swaps (vpo:navigate / vpo:page-loaded).
 */
(function () {
  "use strict";

  if (window.__vpoWebAuthnBound) {
    return;
  }
  window.__vpoWebAuthnBound = true;

  function getCsrfToken(scopeEl) {
    if (scopeEl) {
      const input = scopeEl.querySelector('input[name="csrfmiddlewaretoken"]');
      if (input && input.value) {
        return input.value;
      }
    }
    const anyInput = document.querySelector('input[name="csrfmiddlewaretoken"]');
    if (anyInput && anyInput.value) {
      return anyInput.value;
    }
    const cookies = document.cookie ? document.cookie.split(";") : [];
    for (let i = 0; i < cookies.length; i++) {
      const part = cookies[i].trim();
      if (part.startsWith("csrftoken=")) {
        return decodeURIComponent(part.slice("csrftoken=".length));
      }
    }
    return "";
  }

  function base64UrlToUint8Array(base64url) {
    const padding = "=".repeat((4 - (base64url.length % 4)) % 4);
    const base64 = (base64url + padding).replace(/-/g, "+").replace(/_/g, "/");
    const raw = window.atob(base64);
    const bytes = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) {
      bytes[i] = raw.charCodeAt(i);
    }
    return bytes;
  }

  function arrayBufferToBase64Url(buffer) {
    const bytes = new Uint8Array(buffer);
    let binary = "";
    for (let i = 0; i < bytes.byteLength; i++) {
      binary += String.fromCharCode(bytes[i]);
    }
    return window
      .btoa(binary)
      .replace(/\+/g, "-")
      .replace(/\//g, "_")
      .replace(/=+$/g, "");
  }

  function isWebAuthnSupported() {
    return Boolean(
      window.PublicKeyCredential &&
        navigator.credentials &&
        typeof navigator.credentials.create === "function" &&
        typeof navigator.credentials.get === "function"
    );
  }

  function setStatus(el, message, isError) {
    if (!el) return;
    el.textContent = message || "";
    el.hidden = !message;
    el.classList.toggle("vpo-alert-danger", Boolean(isError));
    el.classList.toggle("vpo-alert-info", !isError && Boolean(message));
  }

  function syncWebAuthnUI() {
    const supported = isWebAuthnSupported();
    const loginBtn = document.getElementById("vpo-passkey-login-btn");
    if (loginBtn) {
      loginBtn.disabled = !supported;
      if (!supported) {
        const statusEl = document.getElementById("vpo-passkey-login-status");
        setStatus(
          statusEl,
          loginBtn.dataset.unsupportedMsg || "Passkeys are not supported in this browser.",
          false
        );
      }
    }

    const regForm = document.getElementById("vpo-passkey-register-form");
    if (regForm) {
      const submitBtn = regForm.querySelector('button[type="submit"]');
      if (submitBtn) {
        submitBtn.disabled = !supported;
      }
      if (!supported) {
        const statusEl = document.getElementById("vpo-passkey-register-status");
        setStatus(
          statusEl,
          regForm.dataset.unsupportedMsg || "Passkeys are not supported in this browser.",
          false
        );
      }
    }
  }

  function prepareCreationOptions(options) {
    const publicKey = Object.assign({}, options);
    publicKey.challenge = base64UrlToUint8Array(options.challenge);
    if (options.user && options.user.id) {
      publicKey.user = Object.assign({}, options.user, {
        id: base64UrlToUint8Array(options.user.id),
      });
    }
    if (Array.isArray(options.excludeCredentials)) {
      publicKey.excludeCredentials = options.excludeCredentials.map(function (cred) {
        return Object.assign({}, cred, {
          id: base64UrlToUint8Array(cred.id),
        });
      });
    }
    return publicKey;
  }

  function prepareRequestOptions(options) {
    const publicKey = Object.assign({}, options);
    publicKey.challenge = base64UrlToUint8Array(options.challenge);
    if (Array.isArray(options.allowCredentials)) {
      publicKey.allowCredentials = options.allowCredentials.map(function (cred) {
        return Object.assign({}, cred, {
          id: base64UrlToUint8Array(cred.id),
        });
      });
    }
    return publicKey;
  }

  function serializeRegistrationCredential(cred) {
    const transports =
      cred.response && typeof cred.response.getTransports === "function"
        ? cred.response.getTransports()
        : [];
    return {
      id: cred.id,
      rawId: arrayBufferToBase64Url(cred.rawId),
      type: cred.type,
      authenticatorAttachment: cred.authenticatorAttachment || null,
      clientExtensionResults:
        typeof cred.getClientExtensionResults === "function"
          ? cred.getClientExtensionResults()
          : {},
      response: {
        attestationObject: arrayBufferToBase64Url(cred.response.attestationObject),
        clientDataJSON: arrayBufferToBase64Url(cred.response.clientDataJSON),
        transports: transports,
      },
    };
  }

  function serializeAuthenticationCredential(cred) {
    return {
      id: cred.id,
      rawId: arrayBufferToBase64Url(cred.rawId),
      type: cred.type,
      authenticatorAttachment: cred.authenticatorAttachment || null,
      clientExtensionResults:
        typeof cred.getClientExtensionResults === "function"
          ? cred.getClientExtensionResults()
          : {},
      response: {
        authenticatorData: arrayBufferToBase64Url(cred.response.authenticatorData),
        clientDataJSON: arrayBufferToBase64Url(cred.response.clientDataJSON),
        signature: arrayBufferToBase64Url(cred.response.signature),
        userHandle: cred.response.userHandle
          ? arrayBufferToBase64Url(cred.response.userHandle)
          : null,
      },
    };
  }

  async function handlePasskeyLogin(btn) {
    if (btn.dataset.busy === "1") return;
    const statusEl = document.getElementById("vpo-passkey-login-status");

    if (!isWebAuthnSupported()) {
      setStatus(
        statusEl,
        btn.dataset.unsupportedMsg || "Passkeys are not supported in this browser.",
        true
      );
      return;
    }

    const optionsUrl = btn.dataset.optionsUrl || "/accounts/passkeys/login/options/";
    const verifyUrl = btn.dataset.verifyUrl || "/accounts/passkeys/login/verify/";
    const identifierInput = document.querySelector('input[name="identifier"]');
    const nextInput = document.querySelector('input[name="next"]');
    const csrfToken = getCsrfToken(document);

    btn.dataset.busy = "1";
    btn.disabled = true;
    setStatus(statusEl, btn.dataset.promptMsg || "Follow your device prompt to sign in...", false);

    try {
      const optResp = await fetch(optionsUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfToken,
          Accept: "application/json",
        },
        body: JSON.stringify({
          identifier: identifierInput ? identifierInput.value.trim() : "",
          next: nextInput ? nextInput.value : "",
        }),
      });
      const optionsData = await optResp.json();
      if (!optResp.ok) {
        throw new Error(optionsData.error || "Could not start passkey sign-in.");
      }

      const credential = await navigator.credentials.get({
        publicKey: prepareRequestOptions(optionsData),
      });
      if (!credential) {
        throw new Error(btn.dataset.cancelledMsg || "Passkey sign-in was cancelled.");
      }

      const verifyResp = await fetch(verifyUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfToken,
          Accept: "application/json",
        },
        body: JSON.stringify({
          credential: serializeAuthenticationCredential(credential),
        }),
      });
      const verifyData = await verifyResp.json();
      if (!verifyResp.ok || !verifyData.ok) {
        throw new Error(verifyData.error || "Passkey verification failed.");
      }

      window.location.assign(verifyData.redirect_url || "/");
    } catch (err) {
      const msg =
        err && err.name === "NotAllowedError"
          ? btn.dataset.cancelledMsg || "Passkey sign-in was cancelled or timed out."
          : (err && err.message) || "Passkey sign-in failed.";
      setStatus(statusEl, msg, true);
    } finally {
      btn.dataset.busy = "0";
      btn.disabled = !isWebAuthnSupported();
    }
  }

  async function handlePasskeyRegister(form) {
    if (form.dataset.busy === "1") return;
    const statusEl = document.getElementById("vpo-passkey-register-status");
    const submitBtn = form.querySelector('button[type="submit"]');

    if (!isWebAuthnSupported()) {
      setStatus(
        statusEl,
        form.dataset.unsupportedMsg || "Passkeys are not supported in this browser.",
        true
      );
      return;
    }

    const optionsUrl = form.dataset.optionsUrl || "/accounts/passkeys/register/options/";
    const verifyUrl = form.dataset.verifyUrl || "/accounts/passkeys/register/verify/";
    const nameInput = form.querySelector('input[name="passkey_name"]');
    const passkeyName = nameInput ? nameInput.value.trim() : "";
    const csrfToken = getCsrfToken(form);

    form.dataset.busy = "1";
    if (submitBtn) submitBtn.disabled = true;
    setStatus(
      statusEl,
      form.dataset.promptMsg || "Follow your device prompt to create a passkey...",
      false
    );

    try {
      const optResp = await fetch(optionsUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfToken,
          Accept: "application/json",
        },
        body: JSON.stringify({}),
      });
      const optionsData = await optResp.json();
      if (!optResp.ok) {
        throw new Error(optionsData.error || "Could not start passkey registration.");
      }

      const credential = await navigator.credentials.create({
        publicKey: prepareCreationOptions(optionsData),
      });
      if (!credential) {
        throw new Error(form.dataset.cancelledMsg || "Passkey creation was cancelled.");
      }

      const verifyResp = await fetch(verifyUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrfToken,
          Accept: "application/json",
        },
        body: JSON.stringify({
          name: passkeyName || "Passkey",
          credential: serializeRegistrationCredential(credential),
        }),
      });
      const verifyData = await verifyResp.json();
      if (!verifyResp.ok || !verifyData.ok) {
        throw new Error(verifyData.error || "Could not verify new passkey.");
      }

      window.location.reload();
    } catch (err) {
      const msg =
        err && err.name === "NotAllowedError"
          ? form.dataset.cancelledMsg || "Passkey registration was cancelled or timed out."
          : (err && err.message) || "Passkey registration failed.";
      setStatus(statusEl, msg, true);
    } finally {
      form.dataset.busy = "0";
      if (submitBtn) submitBtn.disabled = !isWebAuthnSupported();
    }
  }

  document.addEventListener("click", function (event) {
    const loginBtn = event.target.closest("#vpo-passkey-login-btn");
    if (loginBtn) {
      event.preventDefault();
      handlePasskeyLogin(loginBtn);
    }
  });

  document.addEventListener("submit", function (event) {
    const regForm = event.target.closest("#vpo-passkey-register-form");
    if (regForm) {
      event.preventDefault();
      handlePasskeyRegister(regForm);
    }
  });

  document.addEventListener("DOMContentLoaded", syncWebAuthnUI);
  document.addEventListener("vpo:navigate", syncWebAuthnUI);
  document.addEventListener("vpo:page-loaded", syncWebAuthnUI);
  if (document.readyState !== "loading") {
    syncWebAuthnUI();
  }
})();
