/*
 * suggestions for slash commands, shown above the composer while one is typed.
 * the list (only the commands this user may run) comes from /api/commands, the
 * first time the user types the command prefix.
 *
 * keys while it's open: Up/Down pick, Tab or Enter fill in the picked command,
 * Escape closes it until the text changes. a command that's already typed in
 * full is sent by Enter as usual.
 */
const MAX_COMMAND_SUGGESTIONS = 8;

const COMMANDS_STORE = {
    prefix: '/',
    // [{ usage: "/chat rename <name>", name: "chat", description, group }]
    list: [],
    loaded: false,
    _loading: null,

    open: false,
    matches: [],
    selected: 0,
    // the text Escape closed the list on: it stays closed until the text changes
    _dismissedFor: null,

    async _load() {
        if (this.loaded) return;
        if (!this._loading) {
            this._loading = simpleApiFetch('/api/commands')
                .then((result) => {
                    if (result && Array.isArray(result.commands)) {
                        this.list = result.commands;
                        if (typeof result.prefix === 'string' && result.prefix) this.prefix = result.prefix;
                        this.loaded = true;
                    }
                })
                .catch((e) => console.warn('command suggestions: failed to load commands', e))
                .finally(() => { this._loading = null; });
        }
        await this._loading;
    },

    // what a suggestion puts in the composer: the usage up to its first placeholder
    // ("/chat rename <name>" -> "/chat rename "), with a space when arguments follow
    completion(cmd) {
        const cut = cmd.usage.search(/\s[<[]/);
        return cut === -1 ? cmd.usage : `${cmd.usage.slice(0, cut)} `;
    },

    update(text) {
        // runs on every change to the composer's text
        const value = text ?? '';
        if (!value.startsWith(this.prefix) || value.includes('\n') || value === this._dismissedFor) {
            if (value !== this._dismissedFor) this._dismissedFor = null;
            this.close();
            return;
        }
        this._dismissedFor = null;
        if (!this.loaded) {
            // fill in once the list arrives, if the user is still typing a command
            this._load().then(() => {
                if (this.loaded && Alpine.store('chat').user_input === value) this.update(value);
            });
            return;
        }

        const typed = value.toLowerCase();
        const word = typed.slice(this.prefix.length);
        const starts = [];
        const contains = [];
        for (const cmd of this.list) {
            if (cmd.usage.toLowerCase().startsWith(typed)) {
                starts.push(cmd);
            } else if (word && !word.includes(' ') && cmd.name.toLowerCase().includes(word)) {
                contains.push(cmd);
            }
        }
        const matches = [...starts, ...contains].slice(0, MAX_COMMAND_SUGGESTIONS);

        // nothing left to suggest once the text is exactly a command
        if (!matches.length || (matches.length === 1 && this.completion(matches[0]).trimEnd() === value.trimEnd())) {
            this.close();
            return;
        }
        const keep = matches.findIndex(cmd => cmd === this.matches[this.selected]);
        this.matches = matches;
        this.selected = keep === -1 ? 0 : keep;
        this.open = true;
    },

    close() {
        this.open = false;
        this.matches = [];
        this.selected = 0;
    },

    choose(index, textarea) {
        const cmd = this.matches[index];
        if (!cmd) return;
        const text = this.completion(cmd);
        Alpine.store('chat').user_input = text;
        this.close();
        if (textarea) {
            textarea.focus();
            // after Alpine writes the new value into the field
            requestAnimationFrame(() => textarea.setSelectionRange(text.length, text.length));
        }
    },

    takesEnter(event) {
        // whether Enter fills in the picked command instead of sending
        if (!this.open || event.shiftKey || event.isComposing) return false;
        const text = this.completion(this.matches[this.selected]);
        return text.trimEnd() !== (Alpine.store('chat').user_input || '').trimEnd();
    },

    onKeydown(event, textarea) {
        // keys the list takes over while it's open; returns true when it used the key
        if (!this.open || event.isComposing) return false;
        const count = this.matches.length;
        switch (event.key) {
            case 'ArrowDown':
                this.selected = (this.selected + 1) % count;
                break;
            case 'ArrowUp':
                this.selected = (this.selected - 1 + count) % count;
                break;
            case 'Tab':
                this.choose(this.selected, textarea);
                break;
            case 'Enter':
                // a command already typed in full goes out as usual
                if (!this.takesEnter(event)) return false;
                this.choose(this.selected, textarea);
                break;
            case 'Escape':
                this._dismissedFor = Alpine.store('chat').user_input;
                this.close();
                break;
            default:
                return false;
        }
        event.preventDefault();
        event.stopPropagation();
        return true;
    },
};
