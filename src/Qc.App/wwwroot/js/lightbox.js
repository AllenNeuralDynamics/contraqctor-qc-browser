// The session report's image lightbox. A click on a result's image (.artifact .a-zoom, from ArtifactView) opens it in a
// modal <dialog> over the page, scaled to fit, with its name and its check; Left/Right (and the on-screen buttons) step
// through the other images of the same check, Esc, the close button or a click on the dimmed backdrop closes it, and focus
// goes back to the image that opened it. A modified or middle click on a linked image still opens the file in a new tab,
// and "Open original" does the same from the dialog. SVG images have no link (opened on their own they could run script on
// the data origin), so the dialog offers none for them either.
(function () {
    let dialog, img, nameEl, checkEl, countEl, openLink, prev, next, items = [], index = 0, opener = null;

    function build() {
        dialog = document.createElement('dialog');
        dialog.className = 'lightbox';
        dialog.setAttribute('aria-labelledby', 'lightbox-title');
        dialog.innerHTML =
            '<div class="lb-bar">' +
            '<p class="lb-title" id="lightbox-title"><span class="lb-name"></span><span class="lb-check"></span></p>' +
            '<span class="lb-count" aria-live="polite"></span>' +
            '<a class="lb-open" target="_blank" rel="noopener noreferrer">Open original</a>' +
            '<button type="button" class="lb-close" aria-label="Close">Close <span aria-hidden="true">✕</span></button>' +
            '</div>' +
            '<div class="lb-stage"><img alt="" /></div>' +
            '<button type="button" class="lb-step lb-prev" aria-label="Previous image"><span aria-hidden="true">‹</span></button>' +
            '<button type="button" class="lb-step lb-next" aria-label="Next image"><span aria-hidden="true">›</span></button>';
        document.body.appendChild(dialog);
        img = dialog.querySelector('.lb-stage img');
        nameEl = dialog.querySelector('.lb-name');
        checkEl = dialog.querySelector('.lb-check');
        countEl = dialog.querySelector('.lb-count');
        openLink = dialog.querySelector('.lb-open');
        prev = dialog.querySelector('.lb-prev');
        next = dialog.querySelector('.lb-next');

        dialog.querySelector('.lb-close').addEventListener('click', () => dialog.close());
        prev.addEventListener('click', () => step(-1));
        next.addEventListener('click', () => step(1));
        // the dialog fills the viewport: a click on it, or on the stage around the image, is a click on the backdrop
        dialog.addEventListener('click', e => {
            if (e.target === dialog || e.target.classList.contains('lb-stage')) dialog.close();
        });
        dialog.addEventListener('keydown', e => {
            if (e.altKey || e.ctrlKey || e.metaKey) return;
            if (e.key === 'ArrowLeft') { e.preventDefault(); step(-1); }
            else if (e.key === 'ArrowRight') { e.preventDefault(); step(1); }
        });
        dialog.addEventListener('close', () => {
            img.removeAttribute('src');
            const back = opener;
            opener = null;
            if (back && back.isConnected) back.focus();
        });
        img.addEventListener('error', () => { if (img.getAttribute('src')) dialog.classList.add('lb-broken'); });
        img.addEventListener('load', () => { dialog.classList.remove('lb-broken'); fit(); });
        window.addEventListener('resize', () => { if (dialog.open) fit(); });
        // leaving the page (Back) leaves the dialog behind otherwise
        window.addEventListener('popstate', () => { if (dialog.open) dialog.close(); });
    }

    /**
     * Scales the image to fill the stage (up as well as down), keeping its proportions. An image without a size of its
     * own (an SVG without width and height) fills the stage with object-fit: contain instead.
     */
    function fit() {
        const stage = img.parentElement, style = getComputedStyle(stage);
        const width = stage.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
        const height = stage.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
        if (!img.naturalWidth || !img.naturalHeight || width <= 0 || height <= 0) {
            img.style.width = img.style.height = '100%';
            return;
        }
        const scale = Math.min(width / img.naturalWidth, height / img.naturalHeight);
        img.style.width = Math.floor(img.naturalWidth * scale) + 'px';
        img.style.height = Math.floor(img.naturalHeight * scale) + 'px';
    }

    /** The image openers of the check that holds `zoom` (its innermost result card), in page order. */
    function group(zoom) {
        const card = zoom.closest('details.result') || zoom.closest('.artifacts') || zoom.parentElement;
        return [...card.querySelectorAll('.artifact .a-zoom')].filter(z => z.closest('details.result') === zoom.closest('details.result'));
    }

    function item(zoom) {
        const figure = zoom.closest('.artifact');
        const card = zoom.closest('details.result');
        const test = card && card.querySelector(':scope > summary .test');
        const inner = zoom.querySelector('img');
        return {
            zoom,
            src: inner ? (inner.currentSrc || inner.src) : '',
            name: (figure && figure.dataset.name) || (inner && inner.alt) || '',
            check: test ? test.textContent.trim() : '',
            href: zoom.tagName === 'A' ? zoom.href : null,
        };
    }

    function show(i) {
        index = (i + items.length) % items.length;
        const it = items[index];
        dialog.classList.remove('lb-broken');
        img.style.width = img.style.height = '';
        img.src = it.src;
        if (img.complete && img.naturalWidth) requestAnimationFrame(fit);
        img.alt = it.name;
        nameEl.textContent = it.name;
        checkEl.textContent = it.check;
        countEl.textContent = items.length > 1 ? `${index + 1} / ${items.length}` : '';
        if (it.href) { openLink.href = it.href; openLink.hidden = false; }
        else { openLink.removeAttribute('href'); openLink.hidden = true; }
        prev.hidden = next.hidden = items.length < 2;
    }

    function step(by) {
        if (items.length > 1) show(index + by);
    }

    function open(zoom) {
        if (!dialog) build();
        items = group(zoom).map(item);
        const at = items.findIndex(it => it.zoom === zoom);
        opener = zoom;
        show(at < 0 ? 0 : at);
        if (!dialog.open) dialog.showModal();
        dialog.querySelector('.lb-close').focus();
    }

    document.addEventListener('click', e => {
        const zoom = e.target.closest && e.target.closest('.artifact .a-zoom');
        if (!zoom || e.button !== 0) return;
        // a modified click on a link keeps its usual meaning (a new tab or window)
        if (zoom.tagName === 'A' && (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey)) return;
        e.preventDefault();
        open(zoom);
    });

    window.qcLightbox = { open };
})();
