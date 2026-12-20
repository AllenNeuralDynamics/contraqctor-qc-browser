// Starts Blazor (index.html loads it with autostart="false"). If the runtime cannot be downloaded or started, the boot
// screen says so, with a Reload link, instead of showing "Loading" for ever. Once the app renders the boot screen is gone
// and nothing here shows again.
(function () {
    function failed(error) {
        console.error('contraqctor viewer could not start', error);
        const boot = document.querySelector('#app .boot');
        if (!boot) return;
        boot.classList.add('failed');
        boot.setAttribute('role', 'alert');
        boot.removeAttribute('aria-live');
        boot.setAttribute('aria-label', 'contraqctor viewer could not load');
        const message = document.createElement('p');
        message.className = 'boot-error';
        message.textContent = 'contraqctor viewer could not load. Check the connection and try again.';
        const reload = document.createElement('a');
        reload.href = '.';
        reload.className = 'boot-reload';
        reload.textContent = 'Reload';
        reload.addEventListener('click', e => { e.preventDefault(); location.reload(); });
        message.append(' ', reload);
        for (const part of boot.querySelectorAll('.boot-bar, .boot-text')) part.remove();
        boot.append(message);
    }

    if (!window.Blazor || typeof window.Blazor.start !== 'function') {
        failed(new Error('the Blazor script did not load'));
        return;
    }
    // A failed download of the runtime or of an assembly does not reject Blazor.start: the runtime reports it as an
    // unhandled rejection ("Failed to start platform", "download … failed") and stops. While the boot screen is up (the
    // app has not rendered), such a rejection means the app will not start.
    let reported = false;
    const report = error => {
        if (reported || !document.querySelector('#app .boot')) return;
        reported = true;
        failed(error);
    };
    window.addEventListener('unhandledrejection', e => {
        if (/failed to start platform|download|failed to fetch|\.wasm|\.dll/i.test(String(e.reason && (e.reason.message || e.reason)))) report(e.reason);
    });
    try {
        window.Blazor.start().catch(report);
    } catch (error) {
        report(error);
    }
})();
