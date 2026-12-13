/* "Add another" co-presenter row on the proposal form: clones the
   empty-form template with the next index, bumps the management form's
   TOTAL_FORMS, and hides the button at the edition's limit. */
(function () {
    var box = document.querySelector("[data-co-presenters]");
    if (!box) {
        return;
    }
    var rows = box.querySelector("[data-co-presenter-rows]");
    var template = box.querySelector("[data-co-presenter-empty]");
    var total = box.querySelector('input[name$="-TOTAL_FORMS"]');
    var max = parseInt(box.querySelector('input[name$="-MAX_NUM_FORMS"]').value, 10);
    var add = box.querySelector("[data-co-presenter-add]");
    function settle() {
        add.hidden = parseInt(total.value, 10) >= max;
    }
    add.addEventListener("click", function () {
        var index = parseInt(total.value, 10);
        var html = template.innerHTML.replace(/__prefix__/g, String(index));
        rows.insertAdjacentHTML("beforeend", html);
        total.value = String(index + 1);
        rows.lastElementChild.querySelector("input").focus();
        settle();
    });
    settle();
})();
