/* A tab strip (.nav-tabs) stays on one row and scrolls sideways when its
 * tabs do not fit, with no scrollbar. So the open tab is never left out of
 * sight: it is brought into view when a page loads and when a tab opens.
 * Only the strip scrolls, never the page.
 */
(function () {
    "use strict";

    function reveal(tab) {
        var strip = tab.closest(".nav-tabs");
        if (!strip) { return; }
        var box = strip.getBoundingClientRect();
        var own = tab.getBoundingClientRect();
        if (own.left < box.left) {
            strip.scrollLeft -= box.left - own.left;
        } else if (own.right > box.right) {
            strip.scrollLeft += own.right - box.right;
        }
    }

    function revealAll() {
        document.querySelectorAll(".nav-tabs .nav-link.active").forEach(reveal);
    }

    document.addEventListener("DOMContentLoaded", revealAll);
    document.addEventListener("shown.bs.tab", function (event) {
        reveal(event.target);
    });
})();
