/*
 * tiny IndexedDB store for meeting audio fragments (modelled on audio.js).
 *
 * one record per meeting: { id, codec, title, createdAt, lastSavedAt, fragments: [] }
 * where every fragment is a { tsMs, blob } pair - a raw MediaRecorder chunk
 * (timeslice ~15s). fragments append in insertion order so they can be played /
 * re-downloaded as parts. blobs are structured-cloneable, so the recorder chunks
 * land here verbatim. saved incrementally ondataavailable, so the audio survives
 * a crash mid-meeting even though the *transcript* (in memory) does not.
 */
const RecordingStore = {
    DB_NAME: "openlumara-meetings",
    STORE: "recordings",
    VERSION: 2,

    _dbPromise: null,

    // lazy single open; cached so repeated fragment saves reuse the connection. a
    // failed open is not cached (the next call tries again), and a connection that
    // closes or is asked to make way for a newer version is dropped and reopened
    _open() {
        if (this._dbPromise) {
            return this._dbPromise;
        }
        const opening = new Promise((resolve, reject) => {
            if (typeof indexedDB === "undefined") {
                reject(new Error("IndexedDB is not available in this browser."));
                return;
            }
            const req = indexedDB.open(this.DB_NAME, this.VERSION);
            req.onupgradeneeded = (e) => {
                const db = e.target.result;
                const store = db.objectStoreNames.contains(this.STORE)
                    ? e.target.transaction.objectStore(this.STORE)
                    : db.createObjectStore(this.STORE, { keyPath: "id" });
                // key cursors on this index let retention find old recordings
                // without deserializing their audio fragments
                if (!store.indexNames.contains("lastSavedAt")) {
                    store.createIndex("lastSavedAt", "lastSavedAt");
                }
            };
            req.onsuccess = (e) => {
                const db = e.target.result;
                const drop = () => {
                    if (this._dbPromise === opening) {
                        this._dbPromise = null;
                    }
                };
                db.onversionchange = () => {
                    try { db.close(); } catch (err) {}
                    drop();
                };
                db.onclose = drop;
                resolve(db);
            };
            req.onerror = (e) => reject(e.target.error || new Error("failed to open meeting db"));
            // blocked = another tab holds an older version open; the open completes
            // (onsuccess) once that tab closes it, so just keep waiting
            req.onblocked = () => console.warn("opening the meeting db is waiting for another tab");
        });
        this._dbPromise = opening;
        opening.catch(() => {
            if (this._dbPromise === opening) {
                this._dbPromise = null;
            }
        });
        return opening;
    },

    // upsert the meeting's record and append one fragment, preserving order. resolves
    // once the transaction commits, so a quota failure at commit time rejects too
    async saveFragment(meetingId, frag) {
        const db = await this._open();
        return new Promise((resolve, reject) => {
            const tx = db.transaction([this.STORE], "readwrite");
            const store = tx.objectStore(this.STORE);
            let saved = null;
            tx.oncomplete = () => resolve(saved);
            tx.onabort = () => reject(tx.error || new Error("saving the meeting audio was aborted"));
            const getReq = store.get(meetingId);
            getReq.onsuccess = (e) => {
                const rec = e.target.result || { id: meetingId, fragments: [], createdAt: Date.now() };
                rec.codec = frag.codec || rec.codec;
                rec.title = frag.title || rec.title;
                rec.lastSavedAt = frag.tsMs || Date.now();
                if (!Array.isArray(rec.fragments)) {
                    rec.fragments = [];
                }
                rec.fragments.push(frag);
                store.put(rec).onsuccess = () => {
                    saved = rec;
                };
            };
        });
    },

    // retention: keeps the `keep` most recently saved meetings and deletes the rest
    async pruneMeetings(keep) {
        const db = await this._open();
        return new Promise((resolve, reject) => {
            const tx = db.transaction([this.STORE], "readwrite");
            const store = tx.objectStore(this.STORE);
            let removed = 0;
            const cutoff = Math.max(0, keep);
            tx.oncomplete = () => resolve(removed);
            tx.onabort = () => reject(tx.error || new Error("pruning meeting recordings was aborted"));
            // newest first; a key cursor returns primary keys only, never blobs
            const req = store.index("lastSavedAt").openKeyCursor(null, "prev");
            let seen = 0;
            req.onsuccess = () => {
                const cursor = req.result;
                if (cursor) {
                    seen++;
                    if (seen > cutoff) {
                        store.delete(cursor.primaryKey);
                        removed++;
                    }
                    cursor.continue();
                }
            };
        });
    },

    // whole meeting record (with its fragments) or null
    async getMeeting(meetingId) {
        const db = await this._open();
        return new Promise((resolve) => {
            const tx = db.transaction([this.STORE], "readonly");
            const req = tx.objectStore(this.STORE).get(meetingId);
            req.onsuccess = () => resolve(req.result || null);
            req.onerror = () => resolve(null);
        });
    },

    async deleteMeeting(meetingId) {
        const db = await this._open();
        return new Promise((resolve) => {
            const tx = db.transaction([this.STORE], "readwrite");
            const req = tx.objectStore(this.STORE).delete(meetingId);
            req.onsuccess = () => resolve(true);
            req.onerror = () => resolve(false);
        });
    }
};
