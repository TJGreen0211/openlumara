/*
 * --- formatting stuff
 */
function escapeHtml(str) {
    const div = document.createElement('div');
    div.textContent = str;
    return div.innerHTML;
}

const _rtfCache = new Intl.RelativeTimeFormat('en', { numeric: 'auto' });

function formatDate(dateString) {
    if (!dateString) return '';

    // Ensure UTC parsing by appending 'Z' if missing
    const cleanDate = dateString.endsWith('Z') || dateString.endsWith('+00:00')
        ? dateString
        : dateString + 'Z';

    const date = new Date(cleanDate);
    const now = new Date();
    const diffMs = date - now;

    if (Math.abs(diffMs) < 60000) return _rtfCache.format(0, 'second');
    if (Math.abs(diffMs) < 3600000) return _rtfCache.format(Math.round(diffMs / 60000), 'minute');
    if (Math.abs(diffMs) < 86400000) return _rtfCache.format(Math.round(diffMs / 3600000), 'hour');
    if (Math.abs(diffMs) < 604800000) return _rtfCache.format(Math.round(diffMs / 86400000), 'day');

    return date.toLocaleDateString();
}

function formatLabel(key) {
    if (typeof key !== 'string') return key;
    return key.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}


function _localDayKey(date) {
    return `${date.getFullYear()}-${date.getMonth()}-${date.getDate()}`;
}

function turnTimestamp(turn) {
    // epoch seconds stamped on each message by core/messages.py add(); a turn shows when
    // it started. messages from before timestamps existed have none
    const ts = turn?.messages?.[0]?._metadata?.timestamp;
    return ts ? new Date(ts * 1000) : null;
}

function formatTurnTimestamp(turn) {
    // "2:05 PM" today, "Yesterday 2:05 PM", "Dec 3, 2:05 PM" this year, else with the year
    // (the clock follows the browser's locale)
    const date = turnTimestamp(turn);
    if (!date || isNaN(date.getTime())) return '';
    const time = date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    const now = new Date();
    if (_localDayKey(date) === _localDayKey(now)) return time;
    const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
    if (_localDayKey(date) === _localDayKey(yesterday)) return `Yesterday ${time}`;
    const sameYear = date.getFullYear() === now.getFullYear();
    const day = date.toLocaleDateString([], sameYear
        ? { month: 'short', day: 'numeric' }
        : { year: 'numeric', month: 'short', day: 'numeric' });
    return `${day}, ${time}`;
}

function chatListGroup(updated) {
    // the heading a chat sits under in the sidebar, from when it was last updated (UTC,
    // like formatDate): Today, Yesterday, the other days of this week by name, Last Week,
    // then one per month. weeks start on Monday
    const stamp = updated && !/(Z|[+-]\d\d:\d\d)$/.test(updated) ? `${updated}Z` : updated;
    const date = stamp ? new Date(stamp) : null;
    if (!date || isNaN(date.getTime())) return { key: 'undated', label: 'Undated' };

    const now = new Date();
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    const day = new Date(date.getFullYear(), date.getMonth(), date.getDate());
    const daysAgo = Math.round((today - day) / 86400000);
    if (daysAgo <= 0) return { key: 'today', label: 'Today' };
    if (daysAgo === 1) return { key: 'yesterday', label: 'Yesterday' };

    const weekStart = new Date(today);
    weekStart.setDate(today.getDate() - ((today.getDay() + 6) % 7));
    if (day >= weekStart) {
        // keyed by the date, not days ago: a collapsed Wednesday stays Wednesday tomorrow
        return { key: `day-${_localDayKey(day)}`, label: date.toLocaleDateString([], { weekday: 'long' }) };
    }
    const lastWeekStart = new Date(weekStart);
    lastWeekStart.setDate(weekStart.getDate() - 7);
    if (day >= lastWeekStart) return { key: 'last-week', label: 'Last Week' };

    return {
        key: `${date.getFullYear()}-${date.getMonth()}`,
        label: date.toLocaleDateString([], { month: 'long', year: 'numeric' }),
    };
}
