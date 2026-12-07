/* Move reading focus to the section a reader jumps to (SPEC-046 §7.6 / #213).
 *
 * Native fragment navigation already scrolls to the section, and HTMX leaves
 * `href="#..."` links alone. What it does not do is continue the reader's
 * position for keyboard and screen-reader users: focus stays on the table of
 * contents, so the next Tab returns to the outline rather than reading on.
 *
 * This is deliberately narrow. It only handles links to guide sections on the
 * page being read, and it never scrolls the page itself — the browser keeps
 * its own anchor behaviour and scroll policy (SPEC-046 §7, UX-003 §5.1). It is
 * not a generic scroll-restoration script.
 */
(() => {
  "use strict";

  const SECTION_LINK = 'a[href^="#section-"]';

  function focusSection(id) {
    if (!id || !id.startsWith("section-")) return;
    const section = document.getElementById(id);
    if (!(section instanceof HTMLElement)) return;

    // The heading carries the section's readable name; focus it rather than
    // the whole section so assistive technology announces the heading instead
    // of every paragraph inside it.
    const heading = section.querySelector("h2[id]") || section;
    if (!(heading instanceof HTMLElement)) return;
    if (!heading.hasAttribute("tabindex")) {
      heading.setAttribute("tabindex", "-1");
    }

    try {
      heading.focus({ preventScroll: true });
    } catch (_error) {
      heading.focus();
    }
  }

  function sectionIdFromHash(hash) {
    return (hash || "").replace(/^#/, "");
  }

  document.addEventListener("click", (event) => {
    const source = event.target instanceof Element ? event.target : null;
    const link = source ? source.closest(SECTION_LINK) : null;
    if (!(link instanceof HTMLAnchorElement)) return;

    // Same-document section links only: a link to another guide keeps its own
    // navigation and the destination page places its own focus.
    const destination = new URL(link.href, window.location.href);
    if (destination.pathname !== window.location.pathname) return;

    focusSection(sectionIdFromHash(destination.hash));
  });

  window.addEventListener("hashchange", () => {
    focusSection(sectionIdFromHash(window.location.hash));
  });

  if (window.location.hash) {
    focusSection(sectionIdFromHash(window.location.hash));
  }
})();
