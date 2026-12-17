/* The organizer's session page is split into tabs (templates/speakers/
 * session_detail.html), and so are the speaker's own session page, a
 * proposal's page and its edit page. Links into the page (#checklist,
 * #files, #add-file, #presenters, #details, ...) predate the tabs and are
 * used by redirects,
 * the strip's tiles and the quick actions, so a hash that points inside a
 * hidden tab pane opens that pane first, then scrolls. A hash that names
 * a whole pane (#co-presenters after an invitation is sent) only opens it:
 * the page moves just enough to show the tabs, so the title and the tabs
 * are not scrolled away. Choosing a tab writes its anchor into the URL, so
 * a reload comes back to the same tab.
 */
(function () {
    "use strict";

    function paneTrigger(pane) {
        return document.querySelector('[data-bs-target="#' + pane.id + '"]');
    }

    /* The pane itself, or the element that wraps all it holds. */
    function isWholePane(target, pane) {
        return target === pane ||
            (target.parentElement === pane && pane.children.length === 1);
    }

    /* On arrival the page stays at its top when the tabs show from there,
     * and otherwise moves just enough to show them. */
    function keepTabsInView(pane, arriving) {
        var strip = paneTrigger(pane).closest(".nav-tabs");
        var box = strip.getBoundingClientRect();
        if (arriving && box.bottom + window.scrollY <= window.innerHeight) {
            window.scrollTo(0, 0);
        } else if (box.top < 0 || box.bottom > window.innerHeight) {
            strip.scrollIntoView({block: "start"});
        }
    }

    function showFor(hash, arriving) {
        if (!hash || hash.length < 2) { return; }
        var target;
        try { target = document.querySelector(hash); } catch (e) { return; }
        if (!target) { return; }
        var pane = target.closest(".tab-pane");
        if (pane && window.bootstrap) {
            var trigger = paneTrigger(pane);
            if (trigger && !trigger.classList.contains("active")) {
                window.bootstrap.Tab.getOrCreateInstance(trigger).show();
            }
        }
        window.setTimeout(function () {
            if (pane && isWholePane(target, pane)) {
                keepTabsInView(pane, arriving);
            } else {
                target.scrollIntoView({block: "start", behavior: "smooth"});
            }
        }, 60);
    }

    document.addEventListener("DOMContentLoaded", function () {
        var tabs = document.getElementById("session-tabs");
        if (!tabs) { return; }
        tabs.addEventListener("shown.bs.tab", function (event) {
            var anchor = event.target.dataset.anchor;
            if (anchor && window.history.replaceState) {
                window.history.replaceState(null, "", "#" + anchor);
            }
        });
        // A pane's own anchor (#checklist, #files, #details, #overview) or
        // anything inside one.
        showFor(window.location.hash, true);
    });
    // The browser scrolls to the hash itself once the page has loaded,
    // which is after the pane was opened above: put the tabs back.
    window.addEventListener("load", function () {
        showFor(window.location.hash, true);
    });
    window.addEventListener("hashchange", function () {
        showFor(window.location.hash);
    });
})();
