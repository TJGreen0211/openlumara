/*
 * Lays an element out at its real size once, then hands it back to
 * content-visibility: auto. Use as x-init="layoutOnce($el)" on an element
 * that has the cv-measure class (css/base/content_visibility.css).
 *
 * A reply that has never been on screen counts as 400px tall. Older turns
 * appear above the view at that estimated height, and their real heights only
 * arrive a frame later as they near the viewport. Browsers without scroll
 * anchoring (Safari) then throw the view up or down. With one real layout first,
 * contain-intrinsic-size: auto remembers the true height, so a reply keeps it
 * while it is skipped.
 */
function layoutOnce(el) {
    const observer = new ResizeObserver((entries) => {
        // a hidden chat has no layout box yet: wait until it really has a size
        if (!entries.some(entry => entry.contentRect.height > 0)) { return; }
        observer.disconnect();
        // the remembered size is recorded alongside this frame's resize
        // observations; drop the class in the next frame, once it is stored
        requestAnimationFrame(() => el.classList.remove('cv-measure'));
    });
    observer.observe(el);
}
