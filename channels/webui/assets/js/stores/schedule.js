/*
 * the user's scheduled reminders and tasks (core/scheduler.py), for the strip on a
 * repeating job's own chat (paused, run and deleted there), and the Check-ins welcome
 * chat. The scheduler module's Check-ins panel (modules/scheduler/webui/) lists and edits jobs
 */
const SCHEDULE_STORE = {
    jobs: [],
    loaded: false,
    loading: false,
    error: null,
    // job id -> true while a request for it is in flight
    busy: {},
    // the job whose delete is waiting for a second click
    confirmDelete: null,
    // the Check-ins welcome chat (the switch in the Check-ins panel)
    welcome: { available: false, enabled: true, chat_id: null },
    welcomeSaving: false,
    // fork: scheduled runs' requests for the user's OK (core/scheduler.py approval_view):
    // the waiting ones, then the last answered ones
    approvals: [],
    // request id -> true while its answer is being sent
    deciding: {},
    // request id -> the "always allow for this job" box (starts unticked)
    always: {},
    // request id -> why its answer didn't go through
    decisionErrors: {},

    // page load: the jobs, and the user's Check-ins welcome chat if they should have one
    async init() {
        await this.load();
        try {
            const data = await this._send('POST', '/api/schedule/welcome', {});
            this._apply(data);
            if (data.created) {
                const chat = Alpine.store('chat');
                await chat.reloadChats();
            }
        } catch (e) {
            console.warn('could not set up the Check-ins welcome chat:', e);
        }
    },

    _apply(data) {
        this.jobs = data.jobs || [];
        if (data.approvals) this.approvals = data.approvals;
        if (data.welcome) this.welcome = data.welcome;
    },

    // returns whether the switch changed; the caller puts the checkbox back if not
    async setWelcome(enabled) {
        if (this.welcomeSaving) return false;
        const chat = Alpine.store('chat');
        const removing = !enabled && this.welcome.chat_id;
        // fork: turning it off deletes the chat, so ask first like any chat delete
        if (removing && !window.confirm('Turn off the welcome chat? This deletes it.')) return false;
        this.welcomeSaving = true;
        this.error = null;
        const wasOpen = removing && chat.selectedChat === this.welcome.chat_id;
        try {
            this._apply(await this._send('POST', '/api/schedule/welcome', { enabled }));
            if (removing) CHAT_CACHE.delete(removing);
            // the backend moved off the deleted chat: follow it
            if (wasOpen) await chat.reloadCurrent();
            await chat.reloadChats();
            // the Check-ins panel lists the welcome chat under Earlier
            window.dispatchEvent(new CustomEvent('schedule-updated'));
            return true;
        } catch (e) {
            this.error = e.message;
            return false;
        } finally {
            this.welcomeSaving = false;
        }
    },

    // fork: deleting the welcome chat dismisses it for good. the server only records
    // that on the next welcome request: make it now, so the switch turns off and its
    // "open" link doesn't open a chat that's gone
    async chatDeleted(chatId) {
        if (!chatId || chatId !== this.welcome.chat_id) return;
        try {
            this._apply(await this._send('POST', '/api/schedule/welcome', {}));
        } catch (e) {
            this.welcome = { ...this.welcome, chat_id: null };
        }
    },

    async openWelcome() {
        if (this.welcome.chat_id) await this.openChat({ chat_id: this.welcome.chat_id });
    },

    async load() {
        this.loading = !this.loaded;
        try {
            const response = await fetch('/api/schedule');
            const data = await response.json().catch(() => ({}));
            if (!response.ok || !data.success) {
                throw new Error(data.data || 'Could not load your schedule');
            }
            this._apply(data.data);
            this.loaded = true;
            this.error = null;
        } catch (e) {
            this.error = e.message;
        } finally {
            this.loading = false;
        }
    },

    async _send(method, url, body = null) {
        const response = await fetch(url, {
            method,
            headers: {
                'Content-Type': 'application/json',
                'X-CSRF-Token': document.documentElement.getAttribute('data-csrf-token') || ''
            },
            body: body === null ? null : JSON.stringify(body)
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || !data.success) {
            throw new Error(data.data || 'Request failed');
        }
        return data.data;
    },

    async _act(job, method, url, body = null) {
        if (this.busy[job.id]) return;
        this.busy = { ...this.busy, [job.id]: true };
        this.error = null;
        try {
            this._apply(await this._send(method, url, body));
        } catch (e) {
            const message = e.message;
            this.error = message;
            // the job may have changed underneath us (ran, or was removed by the AI).
            // a successful reload clears the error: put the action's back
            await this.load();
            this.error = message;
        } finally {
            const { [job.id]: _, ...rest } = this.busy;
            this.busy = rest;
        }
    },

    async setPaused(job, paused) {
        await this._act(job, 'POST', `/api/schedule/${encodeURIComponent(job.id)}/pause`, { paused });
    },

    async runNow(job) {
        await this._act(job, 'POST', `/api/schedule/${encodeURIComponent(job.id)}/run`, {});
    },

    async remove(job) {
        if (this.confirmDelete !== job.id) {
            this.confirmDelete = job.id;
            setTimeout(() => { if (this.confirmDelete === job.id) this.confirmDelete = null; }, 4000);
            return;
        }
        this.confirmDelete = null;
        await this._act(job, 'DELETE', `/api/schedule/${encodeURIComponent(job.id)}`);
    },

    approvalById(id) {
        return id ? this.approvals.find(approval => approval.id === id) || null : null;
    },

    hasPendingApprovals() {
        return this.approvals.some(approval => approval.status === 'pending');
    },

    pendingForJob(jobId) {
        return this.approvals.find(approval => approval.status === 'pending' && approval.job_id === jobId) || null;
    },

    isWaiting(id) {
        return this.approvalById(id)?.status === 'pending';
    },

    // Allow / Deny. the call runs in a new run in the same chat, never here
    async decide(approval, decision) {
        if (!approval?.id || this.deciding[approval.id]) return;
        const id = approval.id;
        this.deciding = { ...this.deciding, [id]: true };
        const { [id]: _, ...errors } = this.decisionErrors;
        this.decisionErrors = errors;
        try {
            const always = decision === 'allow' && !!this.always[id];
            this._apply(await this._send('POST', `/api/schedule/approvals/${encodeURIComponent(id)}`,
                { decision, always }));
            window.dispatchEvent(new CustomEvent('schedule-updated'));
        } catch (e) {
            const message = e.message;
            // it may have expired or been answered on another tab meanwhile
            await this.load();
            this.decisionErrors = { ...this.decisionErrors, [id]: message };
        } finally {
            const { [id]: __, ...rest } = this.deciding;
            this.deciding = rest;
        }
    },

    // the pill on a call that asked: "needs your OK", or how it ended
    approvalStatusText(approval) {
        if (!approval) return 'asked for your OK';
        return {
            pending: 'needs your OK',
            approved: 'allowed',
            denied: 'declined',
            expired: 'expired',
            cancelled: 'cancelled',
        }[approval.status] || approval.status;
    },

    approvalOutcomeText(approval) {
        if (!approval) return '';
        switch (approval.status) {
            case 'approved':
                return approval.standing
                    ? `You allowed it, and always allow ${approval.standing} for this job.`
                    : 'You allowed it. It ran when the task carried on.';
            case 'denied':
                return "You declined it. It didn't run.";
            case 'expired':
                return "Nobody answered in time, so it didn't run.";
            case 'cancelled':
                return "The job was paused or deleted, so it didn't run.";
            default:
                return '';
        }
    },

    // the repeating job whose own chat this is (one-offs answer in a normal chat)
    jobForChat(chat) {
        if (!chat?.id) return null;
        const jobId = chat.metadata?.scheduled_job;
        return this.jobs.find(job => (jobId && job.id === jobId) || job.chat_id === chat.id && job.repeats) || null;
    },

    async openChat(job) {
        if (!job.chat_id) return;
        const chat = Alpine.store('chat');
        await chat.loadChatFromSearch(job.chat_id);
        // loading sets the chat's category; list that category's chats in the sidebar
        await chat.selectCategory(chat.selectedCategory);
    },

    kindLabel(job) {
        if (job.kind === 'reminder') return 'Reminder';
        if (job.kind === 'task') return 'Task';
        // a module's own job (eg. a calendar reminder): name the module
        return job.handler ? job.handler.charAt(0).toUpperCase() + job.handler.slice(1) : 'Job';
    },

    // "Next: tomorrow 07:30" / "Paused"
    status(job) {
        if (job.paused) return 'Paused';
        return job.next_run_text ? `Next: ${job.next_run_text}` : '';
    },
};
