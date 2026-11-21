'use strict';
(function () {
    const API = 'api/';
    // YouTube instructional videos: [title, url]
    const VIDEOS = [
        ['Learn to Windsurf — Sam Ross Coaching (YouTube playlist)',
         'https://www.youtube.com/watch?v=1WIFCGWLdFg&list=PLP7KGVZy0gFRsNAvGBMTiuG3g0ihYBnqI'],
    ];

    const $ = id => document.getElementById(id);
    const form = $('form');
    let waiver = null;
    let submissionUuid = null;

    function newUuid() {
        if (crypto.randomUUID) return crypto.randomUUID();
        const b = crypto.getRandomValues(new Uint8Array(16));
        b[6] = (b[6] & 0x0f) | 0x40; b[8] = (b[8] & 0x3f) | 0x80;
        const h = [...b].map(x => x.toString(16).padStart(2, '0')).join('');
        return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
    }

    function renderVideos() {
        if (!VIDEOS.length) return;
        const ul = $('videos');
        ul.textContent = '';
        for (const [title, url] of VIDEOS) {
            const li = document.createElement('li');
            const a = document.createElement('a');
            a.href = url; a.textContent = title; a.target = '_blank'; a.rel = 'noopener';
            li.appendChild(a);
            ul.appendChild(li);
        }
    }

    // waiver text format: "# title", "## heading", "N. clause", "   (a) sub-clause"
    function renderWaiver(text) {
        const box = $('waiverBox');
        box.textContent = '';
        for (const line of text.split('\n')) {
            if (!line.trim()) continue;
            let el;
            if (line.startsWith('## ')) { el = document.createElement('h4'); el.textContent = line.slice(3); }
            else if (line.startsWith('# ')) { el = document.createElement('h3'); el.textContent = line.slice(2); }
            else {
                el = document.createElement('p');
                el.textContent = line.trim();
                if (/^\s+\(/.test(line)) el.className = 'sub';
            }
            box.appendChild(el);
        }
    }

    async function loadWaiver() {
        waiver = null;  // never submit against a waiver we failed to refresh
        try {
            const r = await fetch(API + 'waiver', { cache: 'no-store' });
            if (!r.ok) throw new Error(r.status);
            const w = await r.json();
            if (typeof w.version !== 'string' || typeof w.sha256 !== 'string' ||
                typeof w.text !== 'string') throw new Error('bad waiver');
            renderWaiver(w.text);
            waiver = w;
        } catch (e) {
            $('waiverBox').textContent = 'Unable to load the waiver. Please reload the page to try again.';
        }
    }

    function isMinor() {
        const age = parseInt($('age').value, 10);
        return age > 0 && age < 18;
    }

    function updateMinor() {
        const minor = isMinor();
        $('guardian').hidden = !minor;
        $('swimText').textContent = minor
            ? 'I certify that the participant is a competent swimmer and can swim 50 m unaided.'
            : 'I certify that I am a competent swimmer and can swim 50 m unaided.';
        $('waiverAckText').textContent = minor
            ? 'I have read and agree to the waiver above, on behalf of myself and the participant.'
            : 'I have read and agree to the waiver above.';
        $('signerLabel').textContent = minor
            ? "Parent/guardian signature: type the parent/guardian's full name"
            : 'Signature: type your full name';
    }

    function clearErrors() {
        form.querySelectorAll('.invalid').forEach(el => el.classList.remove('invalid'));
        form.querySelectorAll('.field-error').forEach(el => el.remove());
        $('formError').textContent = '';
    }

    function showFieldError(field, message) {
        const el = $(field);
        if (el && !el.closest('[hidden]')) {
            el.classList.add('invalid');
            const msg = document.createElement('div');
            msg.className = 'field-error';
            msg.textContent = message;
            (el.type === 'checkbox' ? el.closest('label') : el).after(msg);
            el.focus();
        }
        $('formError').textContent = message;
    }

    function collect() {
        const v = id => $(id).value;
        const c = id => $(id).checked;
        const minor = isMinor();
        return {
            submission_uuid: submissionUuid,
            waiver_version: waiver && waiver.version,
            waiver_sha256: waiver && waiver.sha256,
            name: v('name'), email: v('email'), phone: v('phone'),
            age: v('age'), weight_kg: v('weight_kg'), height_cm: v('height_cm'),
            sailing_notes: v('sailing_notes'),
            windsurf_notes: v('windsurf_notes'),
            other_notes: v('other_notes'),
            emergency_name: v('emergency_name'), emergency_relationship: v('emergency_relationship'),
            emergency_phone: v('emergency_phone'),
            guardian_name: minor ? v('guardian_name') : '',
            guardian_relationship: minor ? v('guardian_relationship') : '',
            guardian_phone: minor ? v('guardian_phone') : '',
            guardian_email: minor ? v('guardian_email') : '',
            guardian_ack: minor && c('guardian_ack'),
            guardian_present_ack: minor && c('guardian_present_ack'),
            swim_ack: c('swim_ack'), waiver_ack: c('waiver_ack'), esign_ack: c('esign_ack'),
            signer_name: v('signer_name'),
            website: v('website'),
        };
    }

    // quick client-side checks; the server re-validates everything
    function precheck() {
        const required = ['name', 'email', 'phone', 'age', 'weight_kg', 'height_cm',
                          'sailing_notes', 'windsurf_notes', 'emergency_name',
                          'emergency_relationship', 'emergency_phone'];
        if (isMinor()) required.push('guardian_name', 'guardian_relationship', 'guardian_phone', 'guardian_email');
        for (const id of required) {
            if (!$(id).value.trim()) {
                const label = form.querySelector(`label[for=${id}]`);
                return [id, `${label ? label.textContent.replace(/\(.*\)/, '').trim() : id} is required`];
            }
        }
        if (isMinor()) {
            if (!$('guardian_ack').checked) return ['guardian_ack', 'Please confirm you are the parent or legal guardian'];
            if (!$('guardian_present_ack').checked) return ['guardian_present_ack', 'A parent or legal guardian must be present at every lesson'];
        }
        if (!$('swim_ack').checked) return ['swim_ack', 'Participants must be competent swimmers able to swim 50 m unaided'];
        if (!waiver) return ['waiverBox', 'The waiver has not loaded; please reload the page'];
        if (!$('waiver_ack').checked) return ['waiver_ack', 'Please read and agree to the waiver'];
        if (!$('signer_name').value.trim()) return ['signer_name', 'Please type your full name to sign'];
        if (!$('esign_ack').checked) return ['esign_ack', 'Please agree that your typed name is your signature'];
        return null;
    }

    async function submit(ev) {
        ev.preventDefault();
        clearErrors();
        const bad = precheck();
        if (bad) return showFieldError(...bad);
        const btn = $('submit');
        btn.disabled = true;
        btn.textContent = 'Submitting…';
        const data = collect();
        try {
            const r = await fetch(API + 'signup', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(data),
            });
            let res = {};
            try { res = await r.json(); } catch (e) { /* non-JSON error page */ }
            if (r.ok && res.ok) {
                form.style.display = 'none';
                $('receipt').textContent = res.receipt;
                $('doneEmail').textContent = isMinor() ? data.guardian_email : data.email;
                $('done').style.display = 'block';
                $('done').scrollIntoView({ behavior: 'smooth', block: 'start' });
                return;
            }
            if (res.field === 'waiver') { await loadWaiver(); $('waiver_ack').checked = false; }
            showFieldError(res.field || 'submit', res.error || `Sign-up failed (error ${r.status}). Please try again.`);
        } catch (e) {
            // network failure: keep the same submission id so a retry can't duplicate
            $('formError').textContent = 'Could not reach the server. Check your connection and try again.';
        }
        btn.disabled = false;
        btn.textContent = 'Sign and submit';
    }

    submissionUuid = newUuid();
    $('today').textContent = new Date().toLocaleDateString('en-AU',
        { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'Australia/Sydney' });
    $('age').addEventListener('input', updateMinor);
    form.addEventListener('submit', submit);
    renderVideos();
    loadWaiver();
})();
