/*
 * Send the CSRF token with this app's own state-changing fetch() calls.
 *
 * Flask-WTF's CSRFProtect checks every cookie-authenticated POST (see
 * app/__init__.py). HTML forms carry the token in a hidden field; page
 * scripts get it from <meta name="csrf-token"> as an X-CSRFToken header,
 * added here so each fetch() call doesn't have to. Cross-origin requests
 * never get the token.
 */
(function () {
    const meta = document.querySelector('meta[name="csrf-token"]');
    if (!meta || !window.fetch) return;
    const token = meta.getAttribute('content');
    const SAFE = new Set(['GET', 'HEAD', 'OPTIONS', 'TRACE']);
    const nativeFetch = window.fetch.bind(window);

    window.fetch = function (input, init) {
        init = init || {};
        const isRequest = typeof Request !== 'undefined' && input instanceof Request;
        const url = new URL(isRequest ? input.url : String(input), window.location.href);
        const method = (init.method || (isRequest ? input.method : 'GET')).toUpperCase();
        if (url.origin === window.location.origin && !SAFE.has(method)) {
            const headers = new Headers(init.headers || (isRequest ? input.headers : undefined));
            if (!headers.has('X-CSRFToken')) headers.set('X-CSRFToken', token);
            init = Object.assign({}, init, { headers: headers });
        }
        return nativeFetch(input, init);
    };
})();
