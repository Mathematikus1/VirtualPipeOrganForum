/**
 * Virtual Pipe Organ — App Shell Controller
 * - Soft SPA navigation keeping the bottom audio player uninterrupted
 * - Optimistic curated reaction toggle ([data-reaction-btn])
 * - Inline nested reply form toggles ([data-reply-toggle])
 * - Mobile navbar toggle and ALTCHA / Player re-sync on navigation
 */
(function () {
  "use strict";

  const NON_BOOST_PREFIXES = [
    "/admin/",
    "/accounts/logout/",
    "/media-static/",
    "/static/",
    "/media-pipeline/",
  ];

  let activeFetchController = null;

  function getCookie(name) {
    const cookies = document.cookie ? document.cookie.split(";") : [];
    for (let i = 0; i < cookies.length; i++) {
      const part = cookies[i].trim();
      if (part.startsWith(name + "=")) {
        return decodeURIComponent(part.slice(name.length + 1));
      }
    }
    return "";
  }

  function isBoostableLink(link) {
    if (!link || !link.href) return false;
    if (link.hasAttribute("download")) return false;
    if (link.dataset.noBoost === "true" || link.dataset.boost === "false") return false;
    if (link.target && link.target !== "_self") return false;

    let url;
    try {
      url = new URL(link.href, window.location.origin);
    } catch (_err) {
      return false;
    }

    if (url.origin !== window.location.origin) return false;
    if (url.pathname === window.location.pathname && url.search === window.location.search && url.hash) {
      return false;
    }
    for (let i = 0; i < NON_BOOST_PREFIXES.length; i++) {
      if (url.pathname.startsWith(NON_BOOST_PREFIXES[i])) return false;
    }
    return true;
  }

  function updateActiveNavLinks(pathname) {
    const navLinks = document.querySelectorAll(".vpo-nav-links .vpo-nav-link");
    navLinks.forEach(function (a) {
      try {
        const linkPath = new URL(a.href, window.location.origin).pathname;
        const active =
          linkPath === "/"
            ? pathname === "/"
            : pathname === linkPath || pathname.startsWith(linkPath);
        a.classList.toggle("is-active", active);
      } catch (_err) {
        // Ignore malformed href
      }
    });
  }

  async function navigateSoft(url, pushHistory) {
    if (activeFetchController) {
      activeFetchController.abort();
    }
    activeFetchController = new AbortController();

    const main = document.getElementById("app-content");
    if (!main) {
      window.location.href = url;
      return;
    }

    main.style.opacity = "0.65";

    try {
      const resp = await fetch(url, {
        credentials: "same-origin",
        signal: activeFetchController.signal,
        headers: {
          "X-Requested-With": "VPO-Boost",
          Accept: "text/html",
        },
      });

      const finalUrl = resp.url || url;
      let parsedUrl;
      try {
        parsedUrl = new URL(finalUrl, window.location.origin);
      } catch (_err) {
        window.location.href = url;
        return;
      }
      if (parsedUrl.origin !== window.location.origin) {
        window.location.href = finalUrl;
        return;
      }

      const contentType = resp.headers.get("Content-Type") || "";
      if (!contentType.includes("text/html")) {
        window.location.href = finalUrl;
        return;
      }

      const html = await resp.text();
      const parser = new DOMParser();
      const doc = parser.parseFromString(html, "text/html");
      const nextMain = doc.getElementById("app-content");

      if (!nextMain) {
        window.location.href = finalUrl;
        return;
      }

      main.innerHTML = nextMain.innerHTML;
      main.style.opacity = "";

      if (doc.title) {
        document.title = doc.title;
      }

      if (pushHistory) {
        window.history.pushState({ vpoBoost: true, url: finalUrl }, "", finalUrl);
      }

      updateActiveNavLinks(parsedUrl.pathname);

      // Close mobile nav if open
      const navCollapse = document.getElementById("vpo-nav-collapse");
      const navToggle = document.getElementById("vpo-nav-toggle");
      if (navCollapse && navCollapse.classList.contains("is-open")) {
        navCollapse.classList.remove("is-open");
        if (navToggle) navToggle.setAttribute("aria-expanded", "false");
      }

      if (parsedUrl.hash && parsedUrl.hash.length > 1) {
        let hashId = parsedUrl.hash.slice(1);
        try {
          hashId = decodeURIComponent(hashId);
        } catch (_err) {
          // Keep raw fragment if percent-decoding fails
        }
        const hashTarget = document.getElementById(hashId);
        if (hashTarget) {
          hashTarget.scrollIntoView();
        } else {
          window.scrollTo(0, 0);
        }
      } else {
        window.scrollTo(0, 0);
      }

      if (window.VPOAltcha && typeof window.VPOAltcha.initAll === "function") {
        window.VPOAltcha.initAll(main);
      }
      if (window.VPOPlayer && typeof window.VPOPlayer.syncButtons === "function") {
        window.VPOPlayer.syncButtons();
      }

      document.dispatchEvent(new CustomEvent("vpo:navigate", { detail: { url: finalUrl } }));
    } catch (err) {
      main.style.opacity = "";
      if (err && err.name === "AbortError") return;
      window.location.href = url;
    }
  }

  async function handleReactionClick(btn) {
    if (btn.dataset.busy === "1") return;
    btn.dataset.busy = "1";

    const countEl = btn.querySelector(".vpo-reaction-count");
    const wasActive = btn.classList.contains("active");
    const prevCount = countEl ? parseInt(countEl.textContent, 10) || 0 : 0;

    // Optimistic UI update
    const optimisticActive = !wasActive;
    const optimisticCount = Math.max(0, prevCount + (optimisticActive ? 1 : -1));
    btn.classList.toggle("active", optimisticActive);
    btn.setAttribute("aria-pressed", optimisticActive ? "true" : "false");
    if (countEl) countEl.textContent = String(optimisticCount);

    const endpoint = btn.dataset.url || "/interactions/react/";
    const payload = {
      target_type: btn.dataset.targetType || "",
      target_id: btn.dataset.targetId || "",
      reaction: btn.dataset.reaction || btn.dataset.reactionType || "",
    };

    try {
      const resp = await fetch(endpoint, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": getCookie("csrftoken"),
          "X-Requested-With": "XMLHttpRequest",
          Accept: "application/json",
        },
        body: JSON.stringify(payload),
      });

      if (resp.status === 401 || resp.status === 403) {
        throw new Error("Auth required");
      }
      if (!resp.ok) {
        throw new Error("HTTP " + resp.status);
      }

      const data = await resp.json().catch(function () {
        return null;
      });
      if (data && typeof data === "object") {
        if (typeof data.active === "boolean") {
          btn.classList.toggle("active", data.active);
          btn.setAttribute("aria-pressed", data.active ? "true" : "false");
        }
        if (countEl && typeof data.count === "number") {
          countEl.textContent = String(data.count);
        }
      }
    } catch (_err) {
      // Revert optimistic toggle on failure
      btn.classList.toggle("active", wasActive);
      btn.setAttribute("aria-pressed", wasActive ? "true" : "false");
      if (countEl) countEl.textContent = String(prevCount);
    } finally {
      btn.dataset.busy = "0";
    }
  }

  function handleReplyToggle(btn) {
    const targetRef = btn.dataset.replyToggle;
    if (!targetRef) return;
    const target = targetRef.startsWith("#")
      ? document.querySelector(targetRef)
      : document.getElementById(targetRef);
    if (!target) return;

    const nowHidden = target.classList.toggle("is-hidden");
    btn.setAttribute("aria-expanded", nowHidden ? "false" : "true");

    if (!nowHidden) {
      const field = target.querySelector("textarea, input[type='text']");
      if (field) field.focus();
      if (window.VPOAltcha && typeof window.VPOAltcha.initAll === "function") {
        window.VPOAltcha.initAll(target);
      }
    }
  }

  function init() {
    // Mobile navbar menu
    const navToggle = document.getElementById("vpo-nav-toggle");
    const navCollapse = document.getElementById("vpo-nav-collapse");
    if (navToggle && navCollapse) {
      navToggle.addEventListener("click", function () {
        const open = navCollapse.classList.toggle("is-open");
        navToggle.setAttribute("aria-expanded", open ? "true" : "false");
      });
    }

    // Delegated click handler for soft navigation, reactions, and inline reply forms
    document.addEventListener("click", function (e) {
      const reactionBtn = e.target.closest("[data-reaction-btn]");
      if (reactionBtn) {
        e.preventDefault();
        handleReactionClick(reactionBtn);
        return;
      }

      const replyToggle = e.target.closest("[data-reply-toggle]");
      if (replyToggle) {
        e.preventDefault();
        handleReplyToggle(replyToggle);
        return;
      }

      // Soft SPA navigation for internal links
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) {
        return;
      }
      const link = e.target.closest("a[href]");
      if (!link || !isBoostableLink(link)) return;

      e.preventDefault();
      navigateSoft(link.href, true);
    });

    window.addEventListener("popstate", function () {
      navigateSoft(window.location.href, false);
    });
  }

  window.VPOApp = {
    navigateSoft: navigateSoft,
    getCookie: getCookie,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
