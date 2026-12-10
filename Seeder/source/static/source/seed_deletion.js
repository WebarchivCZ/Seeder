(function ($) {
    'use strict';

    var trigger = document.getElementById('seed-delete-trigger');
    var dialog = $('#seedDeleteModal');
    var cancel = document.getElementById('seed-delete-cancel');
    var confirm = document.getElementById('seed-delete-confirm');
    var form = document.getElementById('seed-delete-form');

    trigger.addEventListener('click', function () {
        dialog.modal('show');
    });

    dialog.on('shown.bs.modal', function () {
        cancel.focus();
    });

    dialog.on('hidden.bs.modal', function () {
        trigger.focus();
    });

    dialog.on('keydown', function (event) {
        if (event.which !== 9) {
            return;
        }

        // The confirmation has two interactive controls. Keep Tab inside them.
        event.preventDefault();
        if (document.activeElement === cancel ||
                (document.activeElement !== confirm && event.shiftKey)) {
            confirm.focus();
        } else {
            cancel.focus();
        }
    });

    form.addEventListener('submit', function (event) {
        if (confirm.getAttribute('aria-disabled') === 'true') {
            event.preventDefault();
            return;
        }
        confirm.setAttribute('aria-disabled', 'true');
    });

    window.addEventListener('pageshow', function () {
        confirm.removeAttribute('aria-disabled');
    });
}(window.jQuery));
