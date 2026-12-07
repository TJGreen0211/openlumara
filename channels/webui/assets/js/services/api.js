/* 
 * --- useful functions for sending/receiving to/from the backend API and websockets
 */
// identifies this tab, so it can tell its own chat switches apart from another tab's
const CLIENT_ID = Math.random().toString(36).slice(2) + Date.now().toString(36);

async function simpleApiFetch(url, options = {}) {
    // fetches something from the API and returns the data extracted from the JSON response
    const raw_data = await(
        await fetch(url, options)
    ).json()

    if (!raw_data.success) {
        throw raw_data.data;
    }

    return raw_data.data;
}
async function simpleApiPost(url, content=null) {
    // posts something to the API and returns the data extracted from the JSON response
    const raw_data = await(
        await fetch(url, {
            method: "POST",
            // the token is checked by routes that need it (e.g. /api/ext/ writes)
            headers: {
                "Content-Type": "application/json",
                "X-CSRF-Token": document.documentElement.getAttribute('data-csrf-token') || '',
                // a chat change is broadcast to the user's other tabs with this as its
                // origin, so this tab can skip its own echo
                "X-Client-Id": CLIENT_ID
            },
            body: JSON.stringify(content)
        })
    ).json()

    console.log(raw_data.data);

    if (!raw_data.success) {
        throw raw_data.data;
    }

    return raw_data.data;
}

async function simpleSocketSend(data) {
    try {
        // the type only: the full payload can carry megabytes of base64 files
        console.log('ws send:', data.type);
        if (!window.socket || window.socket.readyState !== WebSocket.OPEN) {
            // the socket is gone or closing; send() would drop the payload
            // without raising, so report the failure instead of pretending success
            return false;
        }
        window.socket.send(JSON.stringify(data));
        return true;
    } catch (e) {
        return false
    }
}

async function reportDetectedTimezone() {
    // tell the backend this browser's IANA timezone so the AI's "current time"
    // reflects the user's zone instead of the server's. best-effort / non-fatal:
    // if it fails the server simply falls back to its own zone.
    try {
        const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
        if (!tz) return;
        await simpleApiPost('/api/settings/detected_timezone', { timezone: tz });
    } catch (e) {
        // ignore: detection is optional
    }
}
