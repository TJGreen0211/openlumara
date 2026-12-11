const UPLOAD_STORE = {
    // pending attachments per chat, like the per-chat composer draft: a file
    // attached in chat A must not be sent with a message typed in chat B
    byChat: {},
    dragCount: 0,

    _chatId() {
        return Alpine.store('chat').selectedChat || '_none';
    },

    // the visible chat's attachments (read-only view; mutate through the methods)
    get files() {
        return this.byChat[this._chatId()] || [];
    },

    filesFor(chatId) {
        return this.byChat[chatId] || [];
    },

    _list(chatId = this._chatId()) {
        if (!this.byChat[chatId]) {
            this.byChat[chatId] = [];
        }
        return this.byChat[chatId];
    },

    get isDragging() {
        return this.dragCount > 0;
    },

    // fork: a chat row dragged out of the sidebar (to pin it) is no upload: it must not
    // show the drop overlay. the chat window still cancels it, as it does every drag, so
    // a dropped link never navigates the page away
    _chatRowDrag() {
        return !!Alpine.store('chat')?.pinnedDrag?.id;
    },

    dragEnter(event) {
        if (this._chatRowDrag()) return;
        this.dragCount++;
    },

    dragLeave(event, el) {
        if (this._chatRowDrag()) return;
        if (event.relatedTarget && el.contains(event.relatedTarget)) return;
        this.dragCount = Math.max(0, this.dragCount - 1);
    },

    dragOver(event) {
        if (!event?.dataTransfer || this._chatRowDrag()) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = 'copy';
    },

    openPicker() {
        // used by the new-chat "Bring a file" shortcut; the hidden input lives
        // in the composer, so open it from here instead of duplicating markup
        document.getElementById('file-input')?.click();
    },

    handleDrop(event) {
        event.preventDefault();
        const droppedFiles = event.dataTransfer.files;
        if (droppedFiles && droppedFiles.length > 0) {
            this._list().push(...droppedFiles);
        }
        this.dragCount = 0;
    },

    addFile(event) {
        if (event.target.files?.length) {
            this._list().push(...event.target.files);
        }
        event.target.value = "";
    },

    removeFile(index) {
        this._list().splice(index, 1);
    },

    // put files back (a send the server rejected); keeps anything attached since
    restoreFiles(chatId, files) {
        if (!chatId || !files?.length) return;
        const list = this._list(chatId);
        for (const file of files) {
            if (!list.includes(file)) list.push(file);
        }
    },

    readFileAsBase64(file) {
        // rejects when the browser can't read the file (moved, deleted, no permission):
        // without onerror the promise never settled and the send hung for good
        return new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => {
                const url = reader.result;
                resolve(url.slice(url.indexOf(",") + 1));
            };
            reader.onerror = () => reject(reader.error || new Error(`couldn't read ${file.name}`));
            reader.onabort = () => reject(new Error(`reading ${file.name} was cancelled`));
            reader.readAsDataURL(file);
        });
    },

    /**
     * Handle pasted images from clipboard
     * @param {ClipboardEvent} event - The paste event
     */
    async pasteImage(event) {
        const items = event.clipboardData?.items;
        if (!items) return;

        const list = this._list();
        for (const item of items) {
            // Only handle image types
            if (item.type.startsWith('image/')) {
                const blob = item.getAsFile();
                if (blob) {
                    // Create a File object with a generated name, made unique
                    // because Date.now() collides when several images are
                    // pasted within the same millisecond
                    const timestamp = Date.now();
                    const ext = blob.type.split('/')[1] || 'png';
                    let name = `pasted-image-${timestamp}.${ext}`;
                    let n = 1;
                    while (list.some(f => f.name === name)) {
                        name = `pasted-image-${timestamp}-${n++}.${ext}`;
                    }
                    const file = new File([blob], name, {
                        type: blob.type
                    });
                    list.push(file);
                }
            }
        }
    },

    clear(chatId = this._chatId()) {
        delete this.byChat[chatId];
    }
};
