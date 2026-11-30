function globalSearch() {
    return {
        query: '',
        results: [],
        loading: false,
        searchInContent: true,
        activeIndex: -1,
        debounceTimer: null,

        init() {
            this.query = '';
            this.results = [];
            this.activeIndex = -1;
            this.loading = false;
            this.searchInContent = true;
            setTimeout(() => {
                document.getElementById("global-search-input").focus();
            }, 50);
        },

        highlightQuery(text, query) {
            // Rendered via x-html, and titles/snippets are raw chat and tool text:
            // split on the raw query, then escape every piece (matches included),
            // so neither the text nor the query can inject markup
            const raw = text == null ? '' : String(text);
            const q = String(query || '').trim();
            if (!q || !raw) return escapeHtml(raw);
            const pattern = q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
            // a capture group makes split() keep the matches at the odd indexes
            return raw.split(new RegExp(`(${pattern})`, 'gi'))
                .map((part, i) => i % 2
                    ? `<strong class="search-highlight">${escapeHtml(part)}</strong>`
                    : escapeHtml(part))
                .join('');
        },

        async search() {
            clearTimeout(this.debounceTimer);
            const q = this.query.trim();

            if (!q) {
                this.results = [];
                return;
            }

            this.loading = true;
            this.debounceTimer = setTimeout(async () => {
                this.results = await Alpine.store('chat').searchGlobal(q, this.searchInContent);
                this.loading = false;
                this.activeIndex = -1;
            }, 150);
        },

        selectResult(chatId) {
            Alpine.store('chat').loadChatFromSearch(chatId);
        },

        navigateResults(direction) {
            if (this.results.length === 0) return;
            this.activeIndex = Math.max(0, Math.min(
                this.activeIndex + direction,
                this.results.length - 1
            ));

            // Scroll the active result into view
            this.$nextTick(() => {
                const activeEl = this.$el.querySelector('.global-search-result.active');
                if (activeEl) {
                    activeEl.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
                }
            });
        },

        async enterResult() {
            if (this.results.length === 0) return;
            const idx = this.activeIndex >= 0 ? this.activeIndex : 0;
            // results are chat dicts themselves, like the click handler uses
            await this.selectResult(this.results[idx]?.id);
        }
    }
}
