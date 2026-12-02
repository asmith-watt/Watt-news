/*
 * Live step tracker for native writing and fact-check runs.
 *
 * GET /api/workflow/<id>/status returns `progress` (see app/writing/progress.py):
 *   {kind, started, summary, items: [{id, label, step, detail, content_id, stopped_at}]}
 * RunProgress.render(listEl, progress) draws one row per item, each with its
 * chain of steps: done steps get a check, the current one a spinner, a failed
 * one a cross.
 */
window.RunProgress = (function () {
    const STEPS = {
        writing: [
            ['sources', 'Sources'],
            ['outline', 'Outline'],
            ['draft', 'Draft'],
            ['copy_check', 'Copy check'],
            ['saved', 'Saved'],
        ],
        // On-demand article with its first fact-check (WRITER_AUTO_AUDIT)
        article: [
            ['sources', 'Sources'],
            ['outline', 'Outline'],
            ['draft', 'Draft'],
            ['copy_check', 'Copy check'],
            ['fact_check', 'Fact-check'],
            ['patch', 'Patch'],
            ['saved', 'Saved'],
        ],
        audit: [
            ['sources', 'Sources'],
            ['audit', 'Fact-check'],
            ['patch', 'Patch'],
            ['saved', 'Saved'],
        ],
    };
    // Steps that sit between two chain steps without being one themselves
    const BETWEEN = {waiting: 'sources'};   // gathered, queued for a writer

    const GLYPH = {
        done: '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M2.5 6.2 5 8.5l4.5-5"/></svg>',
        current: '<span class="cd-spin" aria-hidden="true"></span>',
        failed: '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M3 3l6 6M9 3 3 9"/></svg>',
        todo: '<span class="cd-prog-dot" aria-hidden="true"></span>',
    };

    function esc(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, c => (
            {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
    }

    // Per chain step: 'done' | 'current' | 'failed' | 'todo'
    function stepStates(chain, item) {
        const keys = chain.map(s => s[0]);
        if (item.step === 'queued') return keys.map(() => 'todo');   // no worker yet
        const ended = item.step === 'failed' || item.step === 'skipped';
        let at = ended ? item.stopped_at : item.step;
        let waiting = false;
        if (BETWEEN[at]) { waiting = true; at = BETWEEN[at]; }
        let idx = keys.indexOf(at);
        if (idx < 0) idx = 0;
        return keys.map((k, i) => {
            if (item.step === 'saved') return 'done';
            if (i < idx) return 'done';
            if (i === idx) {
                if (ended) return 'failed';
                return waiting ? 'done' : 'current';
            }
            return 'todo';
        });
    }

    function itemState(item) {
        if (item.step === 'saved') return 'is-saved';
        if (item.step === 'failed') return 'is-failed';
        if (item.step === 'skipped') return 'is-skipped';
        if (item.step === 'waiting' || item.step === 'queued') return 'is-waiting';
        return 'is-active';
    }

    function render(listEl, progress, opts) {
        opts = opts || {};
        // Redraw only on change, so spinners don't restart on every poll
        const sig = JSON.stringify(progress.items || []);
        if (listEl.dataset.sig === sig) return;
        listEl.dataset.sig = sig;
        const chain = STEPS[progress.kind] || STEPS.writing;
        const labels = Object.fromEntries(chain);
        listEl.innerHTML = (progress.items || []).map(item => {
            const states = stepStates(chain, item);
            const steps = chain.map(([key, label], i) => {
                const st = states[i];
                return `<li class="is-${st}"${st === 'current' ? ' aria-current="step"' : ''}>` +
                       `${GLYPH[st]}<span>${esc(label)}</span></li>`;
            }).join('');

            let status;
            if (item.step === 'saved') status = 'Saved';
            else if (item.step === 'failed') status = 'Failed';
            else if (item.step === 'skipped') status = 'Skipped';
            else if (item.step === 'waiting') status = 'Waiting for a writer';
            else if (item.step === 'queued') status = 'Queued, waiting for a worker';
            else status = (labels[item.step] || item.step) + '…';
            const detail = item.detail ? ` <span class="cd-prog-detail">· ${esc(item.detail)}</span>` : '';
            const link = (item.content_id && opts.linkFor && item.step === 'saved')
                ? ` <a class="cd-prog-link" href="${esc(opts.linkFor(item))}">Open</a>` : '';

            return `<li class="cd-prog-item ${itemState(item)}">` +
                   `<div class="cd-prog-head"><span class="cd-prog-label">${esc(item.label)}</span>${link}</div>` +
                   `<ol class="cd-prog-steps" aria-label="Steps">${steps}</ol>` +
                   `<div class="cd-prog-status">${esc(status)}${detail}</div>` +
                   `</li>`;
        }).join('');
        listEl.classList.toggle('hidden', !(progress.items || []).length);
    }

    function elapsed(progress, until) {
        if (!progress || !progress.started) return '';
        const start = Date.parse(progress.started);
        const end = until ? Date.parse(until + (until.endsWith('Z') ? '' : 'Z')) : Date.now();
        const secs = Math.max(0, Math.round((end - start) / 1000));
        return `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, '0')}`;
    }

    return {render, elapsed};
})();
