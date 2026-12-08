/* Keep the author's working position across authoring actions.
 *
 * Candidate actions and guide-editor actions can be handled by HTMX or by a
 * plain full-page form submission. Remember the page identity and scroll
 * offset, then restore only when the response still belongs to that page.
 *
 * The guide editor additionally receives `data-editor-focus` from the server
 * (the section or publication controls the action touched, derived from the
 * route rather than submitted by the client). Focus moves there without
 * changing the restored scroll, and the target is only revealed when it falls
 * outside the viewport. This is not a generic scroll-restoration script
 * (UX-003 §6, F-01).
 *
 * The candidate page receives the same `data-editor-focus` for the outcome of
 * a save, and remembers which of its disclosures (`data-disclosure-id`) were
 * open, so a save returns the author to the same working context instead of a
 * collapsed section (UX-003 F-13).
 */
(() => {
  "use strict";

  const candidateKey = "fablit-authoring-candidate-scroll";
  const candidateDisclosureKey = "fablit-authoring-candidate-disclosures";
  const guideKey = "fablit-authoring-guide-scroll";

  const candidateId = (path) =>
    path.match(/^\/authoring\/candidates\/([^/]+)(?:\/.*)?\/?$/)?.[1] ?? null;

  /* The guide editor and its action URLs, never its preview or the list.
   * Boosted saves keep the editor URL, but a JavaScript-free submission lands
   * on the action URL and should restore the same working position. */
  const guideEditorId = (path) => {
    const match = path.match(
      /^\/authoring\/guides\/([0-9a-fA-F-]{36})(\/.*)?\/?$/,
    );
    if (!match) return null;
    if ((match[2] || "").startsWith("/preview")) return null;
    return match[1];
  };

  function remember(key, payload) {
    try {
      window.sessionStorage.setItem(key, JSON.stringify(payload));
    } catch (_error) {
      // Scroll restoration is a convenience; blocked storage must not break actions.
    }
  }

  function take(key) {
    try {
      const raw = window.sessionStorage.getItem(key);
      if (raw === null) return null;
      window.sessionStorage.removeItem(key);
      return JSON.parse(raw);
    } catch (_error) {
      // Ignore malformed or unavailable session storage.
      return null;
    }
  }

  function scrollToSaved(saved, identity, field) {
    if (!saved || !Number.isFinite(saved.scrollY)) return;
    if (identity && saved[field] !== identity) return;
    window.requestAnimationFrame(() => {
      window.scrollTo({ top: saved.scrollY, left: 0, behavior: "auto" });
    });
  }

  function rememberCandidatePosition() {
    const id = candidateId(window.location.pathname);
    if (!id) return;
    remember(candidateKey, { candidateId: id, scrollY: window.scrollY });
  }

  function rememberCandidateDisclosures() {
    const id = candidateId(window.location.pathname);
    if (!id) return;
    const open = Array.from(
      document.querySelectorAll("details[data-disclosure-id][open]"),
    ).map((element) => element.getAttribute("data-disclosure-id"));
    remember(candidateDisclosureKey, { candidateId: id, open });
  }

  function restoreCandidateDisclosures(id) {
    const saved = take(candidateDisclosureKey);
    if (!saved || saved.candidateId !== id || !Array.isArray(saved.open)) return;
    for (const name of saved.open) {
      const element = document.querySelector(
        `details[data-disclosure-id="${name}"]`,
      );
      if (element instanceof HTMLDetailsElement) element.open = true;
    }
  }

  function restoreCandidatePosition() {
    const id = candidateId(window.location.pathname);
    if (!id) return;
    restoreCandidateDisclosures(id);
    scrollToSaved(take(candidateKey), id, "candidateId");
    focusStoredTarget();
  }

  function rememberGuidePosition() {
    const id = guideEditorId(window.location.pathname);
    if (!id) return;
    remember(guideKey, { guideId: id, scrollY: window.scrollY });
  }

  function focusTarget(element) {
    if (!(element instanceof HTMLElement)) return;
    const native =
      "a[href], button, input, select, textarea, summary, [tabindex]";
    const addedTabIndex = !element.matches(native);
    if (addedTabIndex) element.setAttribute("tabindex", "-1");
    element.addEventListener(
      "blur",
      () => {
        if (addedTabIndex && element.getAttribute("tabindex") === "-1") {
          element.removeAttribute("tabindex");
        }
      },
      { once: true },
    );
    try {
      element.focus({ preventScroll: true });
    } catch (_error) {
      element.focus();
    }
  }

  function revealTarget(element) {
    const box = element.getBoundingClientRect();
    const height = window.innerHeight || document.documentElement.clientHeight;
    if (box.bottom < 0 || box.top > height) {
      try {
        element.scrollIntoView({ block: "nearest", inline: "nearest" });
      } catch (_error) {
        element.scrollIntoView();
      }
    }
  }

  function focusStoredTarget() {
    const root = document.querySelector("[data-editor-focus]");
    const targetId = root ? root.getAttribute("data-editor-focus") : "";
    const target = targetId ? document.getElementById(targetId) : null;
    if (!target) return;

    window.requestAnimationFrame(() => {
      focusTarget(target);
      revealTarget(target);
    });
  }

  function restoreGuidePosition() {
    const id = guideEditorId(window.location.pathname);
    if (!id) return;

    scrollToSaved(take(guideKey), id, "guideId");
    focusStoredTarget();
  }

  function restoreAll() {
    restoreCandidatePosition();
    restoreGuidePosition();
  }

  document.addEventListener(
    "submit",
    (event) => {
      if (!(event.target instanceof HTMLFormElement)) return;
      rememberCandidatePosition();
      rememberCandidateDisclosures();
      rememberGuidePosition();
    },
    true,
  );

  document.addEventListener("htmx:beforeRequest", (event) => {
    const source = event.detail && event.detail.elt;
    if (source instanceof Element) {
      // Guide-editor HTMX requests swap one fragment; they must not record a
      // page position that a later full-page load would restore.
      rememberCandidatePosition();
    }
  });

  document.addEventListener("htmx:afterSettle", restoreAll);
  window.addEventListener("pageshow", restoreAll);
  document.addEventListener("DOMContentLoaded", restoreAll);
})();
